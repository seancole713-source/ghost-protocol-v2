"""Verify the admin symbol-universe read applies the portfolio's existing display filter."""
import ast
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import time
from types import ModuleType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP = Path(os.getenv("GHOST_SYMBOL_UNIVERSE_TEST_SOURCE", ROOT / "wolf_app.py"))


def source_nodes(path, names):
    return [
        node for node in ast.parse(path.read_text()).body
        if (isinstance(node, ast.FunctionDef) and node.name in names)
        or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in names for target in node.targets
        ))
    ]


class SymbolUniversePortfolioParity(unittest.TestCase):
    def test_read_matches_existing_portfolio_filter_and_writes_nothing(self):
        controls = [
            ("WOLF", 2, 3, "control"), ("SOUN", 4, 5, ""),
            ("ABZZ", 6, 7, "prefix is not at start"), ("MYTEST", 8, 9, ""),
        ]
        formerly_removed = [(s, 99, 99, "test") for s in (
            "  zzE2E123  ", "ZZ", "zzprobe", "GhOsT", "GHOSTTEST",
            "TEST", "testfixture", " stock ghost example ",
        )]
        queries = []

        class Cursor:
            def cursor(self):
                return self

            def execute(self, sql):
                assert sql.strip().startswith("SELECT "), sql
                queries.append(sql)

            def fetchall(self):
                return controls + formerly_removed if "FROM user_portfolio" in queries[-1] else []

        # Execute the exact shipped portfolio predicate, not a second implementation.
        portfolio = ModuleType("core.portfolio_routes")
        filter_source = ROOT / "core/portfolio_routes.py"
        nodes = source_nodes(filter_source, {"_GHOST_SYMBOL_PATTERNS", "_is_ghost_symbol"})
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(filter_source), "exec"),
             vars(portfolio))
        symbols = ModuleType("config.symbols")
        symbols.OFFICIAL_WATCHLIST = ["WOLF", "SOUN"]
        symbols.watchlist_symbol_pairs = lambda **_: [("WOLF", "stock")]
        signal = ModuleType("core.signal_engine")
        signal.get_model_status = lambda: {}
        ns = {"db_conn": lambda: nullcontext(Cursor()), "os": os, "time": time,
              "REAL_TRADE_WHERE": "TRUE", "_strip_model_direction_suffix": lambda s: s}
        target = source_nodes(APP, {"_build_symbol_universe_payload"})
        exec(compile(ast.Module(body=target, type_ignores=[]), str(APP), "exec"), ns)
        with patch.dict(sys.modules, {m.__name__: m for m in (portfolio, symbols, signal)}):
            actual = ns["_build_symbol_universe_payload"]()

        self.assertEqual(actual["portfolio"]["positions"], [
            {"symbol": s, "quantity": float(q), "buy_price": float(p), "notes": n}
            for s, q, p, n in controls
        ])
        self.assertEqual(actual["portfolio"]["symbols"], sorted(r[0] for r in controls))
        self.assertEqual(actual["portfolio"]["count"], 4)
        self.assertEqual(actual["summary"]["portfolio_symbols"], 4)
        self.assertEqual(actual["stock_symbols_env"]["scan_universe_symbols"], ["WOLF"])
        self.assertEqual(len(queries), 4)


if __name__ == "__main__":
    unittest.main()
