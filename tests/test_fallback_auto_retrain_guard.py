"""Run exact legacy fallback job definitions with only invented state."""
import ast
from contextlib import nullcontext
import logging
import os
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get(
    "GHOST_FALLBACK_RETRAIN_TEST_SOURCE", Path(__file__).resolve().parents[1] / "wolf_app.py"
))
FLAG = "GHOST_FALLBACK_LEGACY_AUTO_RETRAIN_ENABLED"


class FallbackAutoRetrainGuardTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.time = 1_000_000
        self.last = None
        self.models = [("SYNTHETIC", "stock")]
        self.lock = threading.Lock()
        self.ns = {
            "os": os, "time": types.SimpleNamespace(time=lambda: self.time),
            "LOGGER": logging.getLogger(__name__), "_RETRAIN_JOB_LOCK": self.lock,
            "_COVERAGE_RETRAIN_RUNNING": False, "_APP_BOOT_TS": 0,
            "ensure_ghost_state": lambda cur: self.calls.append("ensure"),
            "db_conn": lambda: nullcontext(self),
            "_models_needing_retrain": lambda: self.calls.append("inventory") or self.models,
            "_model_fleet_coverage": lambda: {"loadable_models": 1},
            "_watchlist_missing_symbol_pairs": lambda: self.models,
            "_tv": self.train, "_auto_purge_bad_models": lambda: self.calls.append("purge-legacy"),
            "_purge_v3_stale_or_weak": lambda: self.calls.append("purge-v3"),
            "_bump_cockpit_db_cache": lambda: self.calls.append("cache"),
        }
        names = {"_fallback_legacy_auto_retrain_enabled", "_coverage_maintenance_job", "_weekly_retrain"}
        selected = [n for n in ast.walk(ast.parse(SOURCE.read_text()))
                    if isinstance(n, ast.FunctionDef) and n.name in names]
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), self.ns)

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        action = "claim" if sql.startswith("INSERT") else "read"
        self.calls.append(action)

    def fetchone(self):
        return (str(self.last),) if self.last else None

    def train(self, symbols):
        self.calls.append(("train", symbols))
        return None, 1.0, True

    def run_jobs(self, env, *names):
        engine = types.ModuleType("core.signal_engine")
        engine.train_and_validate = self.train
        with patch.dict(os.environ, env, clear=True), patch.dict(
            sys.modules, {"core": types.ModuleType("core"), "core.signal_engine": engine}
        ):
            for name in names:
                self.ns[name]()
        self.assertFalse(self.lock.locked())

    def test_fallback_defaults_block_both_writers_before_even_reading_state(self):
        for env in ({}, {"WEEKLY_RETRAIN_MODE": "anytime", "AUTO_COVERAGE_RETRAIN_ENABLED": "1"},
                    {FLAG: "garbage", "WEEKLY_RETRAIN_MODE": "anytime"}):
            with self.subTest(env=env):
                self.calls.clear()
                self.run_jobs(env, "_weekly_retrain", "_coverage_maintenance_job")
                self.assertEqual(self.calls, [])

    def test_legacy_weekly_does_not_treat_release_window_or_off_as_anytime(self):
        for mode in ("", "window", "off", "undefined"):
            with self.subTest(mode=mode):
                self.calls.clear()
                self.run_jobs({FLAG: "yes", "WEEKLY_RETRAIN_MODE": mode}, "_weekly_retrain")
                self.assertEqual(self.calls, [])

    def test_explicit_weekly_anytime_preserves_due_list_and_cleanup(self):
        opts = {FLAG: " YES ", "WEEKLY_RETRAIN_MODE": "anytime"}
        self.last = self.time - 60
        self.run_jobs(opts, "_weekly_retrain")
        self.assertEqual(self.calls, ["ensure", "read"])
        self.calls.clear()
        self.last = self.time - 604_801
        self.run_jobs(opts, "_weekly_retrain")
        self.assertEqual(self.calls, ["ensure", "read", "claim", "inventory",
                                     ("train", self.models), "purge-legacy", "purge-v3"])

    def test_coverage_remains_independently_configured_after_fallback_opt_in(self):
        opts = {FLAG: "true", "WEEKLY_RETRAIN_MODE": "off", "AUTO_COVERAGE_RETRAIN_ENABLED": "0"}
        self.run_jobs(opts, "_coverage_maintenance_job")
        self.assertEqual(self.calls, [])
        opts["AUTO_COVERAGE_RETRAIN_ENABLED"] = "1"
        self.run_jobs(opts, "_coverage_maintenance_job")
        self.assertEqual(self.calls, ["ensure", "read", "read", "claim",
                                     ("train", self.models), "purge-legacy", "purge-v3",
                                     "cache", "claim"])
