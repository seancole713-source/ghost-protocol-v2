"""Exercise exact startup guard source without importing production services."""
import ast
import asyncio
import copy
from contextlib import nullcontext
import logging
import os
from pathlib import Path
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get(
    "GHOST_STARTUP_TEST_SOURCE", Path(__file__).resolve().parents[1] / "wolf_app.py"
))
TREE = ast.parse(SOURCE.read_text())
FLAG = "GHOST_LEADER_STARTUP_CLEANUP_ENABLED"


def definition(name):
    return next(n for n in ast.walk(TREE)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def load(nodes, sandbox):
    tree = ast.fix_missing_locations(ast.Module(body=copy.deepcopy(nodes), type_ignores=[]))
    exec(compile(tree, str(SOURCE), "exec"), sandbox)


class StartupCleanupGuardTest(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.calls = []
        self.sandbox = {
            "os": os,
            "time": time,
            "LOGGER": logging.getLogger(__name__),
            "_leader_boot_maintenance": lambda: self.calls.append("boot"),
            "_expire_open_picks_without_v3_model": lambda: self.calls.append("expiry"),
            "_auto_purge_bad_models": lambda: self.calls.append("legacy") or 1,
            "_purge_v3_stale_or_weak": lambda: self.calls.append("v3") or 1,
            "_RETRAIN_JOB_LOCK": threading.Lock(),
            "_record_v3_train_state": lambda **_: None,
            "_v3_train_collect_symbols": lambda: ["SYNTHETIC"],
        }
        guard = [n for n in TREE.body if isinstance(n, ast.FunctionDef)
                 and n.name == "_leader_startup_cleanup_enabled"]
        load(guard + [definition("_startup_auto_train_enabled")], self.sandbox)

    def leader_startup_segment(self):
        n = definition("_start_leader_runtime")
        # Execute precisely the boot mutation window, not scheduler or provider starts.
        nodes = [x for x in n.body if any(
            isinstance(d, ast.Name) and d.id in {
                "_leader_boot_maintenance", "_expire_open_picks_without_v3_model"
            } for d in ast.walk(x)
        )]
        self.assertTrue(nodes)
        f = ast.parse("async def startup_segment():\n    pass").body[0]
        f.body = nodes
        self.sandbox["_lr_aio"] = asyncio
        load([f], self.sandbox)
        asyncio.run(self.sandbox["startup_segment"]())

    def test_default_disabled_and_explicit_opt_in(self):
        for setting in (None, "", "false", "unexpected", " YES "):
            with self.subTest(setting=setting):
                self.calls.clear()
                os.environ.pop(FLAG, None)
                if setting is not None:
                    os.environ[FLAG] = setting
                self.leader_startup_segment()
                self.assertEqual(self.calls, ["boot", "expiry"] if setting == " YES " else [])

    def test_actual_legacy_cleanup_leaves_retained_fixture_rows_unchanged(self):
        # Use the exact legacy cleanup and expiry code with a strict fake DB.
        # The opted-in run proves the fixture would otherwise be modified.
        tables = {
            "portfolio": [(1, "WOLF"), (2, " ZZe2eRetained ")],
            "picks": [(3, "WOLF", None), (4, "MISSING", None)],
            "models": [("meta_WOLF_up", "retained")],
            "paper": [(5, "preserved", 100)],
        }
        before = copy.deepcopy(tables)
        unexpected = []

        class Cursor:
            def cursor(self):
                return self

            def execute(self, sql, args=()):
                if sql == "SELECT id, symbol FROM user_portfolio":
                    self.rows = tuple(tables["portfolio"])
                elif sql == "DELETE FROM user_portfolio WHERE id=%s":
                    tables["portfolio"] = [r for r in tables["portfolio"] if r[0] != args[0]]
                elif sql == "SELECT key FROM ghost_v3_model WHERE key LIKE 'meta_%'":
                    self.rows = tuple((r[0],) for r in tables["models"])
                elif sql.startswith("SELECT id, symbol FROM predictions"):
                    self.rows = tuple((pid, sym) for pid, sym, outcome in tables["picks"] if outcome is None)
                elif sql.startswith("UPDATE predictions SET outcome='ADMIN_VOID'"):
                    tables["picks"] = [
                        (pid, sym, "ADMIN_VOID" if pid == args[1] else outcome)
                        for pid, sym, outcome in tables["picks"]
                    ]
                    self.rowcount = 1
                else:
                    unexpected.append(sql)
                    raise AssertionError(sql)

            def fetchall(self):
                return self.rows

        assignments = [
            node for node in TREE.body if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "_GHOST_PORTFOLIO_PATTERNS"
                    for t in node.targets)
        ]
        self.sandbox["db_conn"] = lambda: nullcontext(Cursor())
        load(assignments + [definition(name) for name in (
            "_leader_boot_maintenance", "_expire_open_picks_without_v3_model",
            "_strip_model_direction_suffix",
        )], self.sandbox)
        self.leader_startup_segment()
        self.assertEqual(tables, before)
        os.environ[FLAG] = "yes"
        self.leader_startup_segment()
        self.assertEqual(tables["portfolio"], [(1, "WOLF")])
        self.assertEqual(tables["picks"], [(3, "WOLF", None), (4, "MISSING", "ADMIN_VOID")])
        self.assertEqual(tables["models"], before["models"])
        self.assertEqual(tables["paper"], before["paper"])
        self.assertEqual(unexpected, [])
        self.assertEqual(self.calls, ["legacy", "v3"])

    def test_training_diagnostics_compaction_is_also_opt_in(self):
        lifespan = definition("lifespan")
        nodes = [n for n in lifespan.body if any(
            isinstance(d, ast.Name) and d.id == "compact_persisted_training_state"
            for d in ast.walk(n)
        )]
        self.assertEqual(len(nodes), 1)
        f = ast.parse("def compact_segment():\n    pass").body[0]
        f.body = nodes
        load([f], self.sandbox)
        pkg = types.ModuleType("core")
        engine = types.ModuleType("core.signal_engine")
        engine.compact_persisted_training_state = lambda: self.calls.append("compaction") or {}
        with patch.dict(sys.modules, {"core": pkg, "core.signal_engine": engine}):
            self.sandbox["compact_segment"]()
            self.assertEqual(self.calls, [])
            os.environ[FLAG] = "ON"
            self.sandbox["compact_segment"]()
            self.assertEqual(self.calls, ["compaction"])

    def test_optional_startup_train_cannot_activate_cleanup_on_its_own(self):
        pkg = types.ModuleType("core")
        engine = types.ModuleType("core.signal_engine")
        engine.train_and_validate = lambda symbols: (
            self.calls.append(("train", symbols)), 0.75, True
        )
        load([definition("_startup_train")], self.sandbox)
        for loadable, missing in ((False, []), (True, []), (True, ["GAP"])):
            for cleanup in (False, True):
                with self.subTest(loadable=loadable, missing=missing, cleanup=cleanup):
                    self.calls.clear()
                    os.environ[FLAG] = "1" if cleanup else "0"
                    os.environ["V3_STARTUP_AUTO_TRAIN_ENABLED"] = "1"
                    self.assertTrue(self.sandbox["_startup_auto_train_enabled"]())
                    self.sandbox["_has_loadable_v3_model"] = lambda: loadable
                    self.sandbox["_watchlist_missing_symbol_pairs"] = lambda: missing
                    with patch.dict(sys.modules, {"core": pkg, "core.signal_engine": engine}):
                        self.sandbox["_startup_train"]()
                    expected = []
                    if loadable and cleanup:
                        expected += ["legacy", "v3"]
                    if not loadable or missing:
                        expected += [("train", missing if loadable else ["SYNTHETIC"])]
                        if cleanup:
                            expected += ["legacy", "v3"]
                    self.assertEqual(self.calls, expected)
                    self.assertFalse(self.sandbox["_RETRAIN_JOB_LOCK"].locked())


if __name__ == "__main__":
    unittest.main()
