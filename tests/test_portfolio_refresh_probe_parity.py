"""Exercise the exact scheduled price refresh with fake DB and provider only."""
import ast
from contextlib import nullcontext
import os
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.getenv("GHOST_REFRESH_TEST_SOURCE", ROOT / "core/portfolio_routes.py"))


class ScheduledPortfolioRefreshParity(unittest.TestCase):
    def test_existing_probe_filter_runs_before_any_provider_lookup_or_write(self):
        rows = [
            (1, "WOLF", "stock"), (2, "SOUN", None),
            (3, "ABZZ", "STOCK"), (4, "BTC", "crypto"), (5, "MYTEST", "stock"),
            (6, "  zzE2E123  ", "stock"), (7, "ZZ", "stock"), (8, "zzprobe", None),
            (9, "GhOsT", "stock"), (10, "GHOSTTEST", "stock"),
            (11, "TEST", "stock"), (12, "testfixture", "stock"),
            (13, " stock ghost example ", "stock"),
        ]
        requests, writes = [], []
        prices = ModuleType("core.prices")

        def quote(symbol):
            requests.append(symbol)
            return {"WOLF": 12.5, "SOUN": 7, "ABZZ": 0, "MYTEST": None}.get(symbol, 99)

        prices.get_stock_price = quote

        class Cursor:
            def cursor(self):
                return self

            def execute(self, sql, params=None):
                if sql == "SELECT id, symbol, asset_type FROM user_portfolio":
                    return
                if sql == "UPDATE user_portfolio SET manual_price=%s WHERE id=%s":
                    writes.append(params)
                    return
                self.fail_unexpected_sql(sql)

            @staticmethod
            def fail_unexpected_sql(sql):
                self.fail(sql)

            def fetchall(self):
                return rows

        names = {"_is_ghost_symbol", "auto_refresh_portfolio_prices"}
        selected = [n for n in ast.parse(SOURCE.read_text()).body if
                    isinstance(n, ast.FunctionDef) and n.name in names or
                    isinstance(n, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "_GHOST_SYMBOL_PATTERNS"
                        for t in n.targets
                    )]
        suppressed = []
        ns = {"db_conn": lambda: nullcontext(Cursor()), "note_suppressed": lambda: suppressed.append(True)}
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), ns)
        with patch.dict(sys.modules, {"core.prices": prices}):
            refreshed = ns["auto_refresh_portfolio_prices"]()

        self.assertEqual(requests, ["WOLF", "SOUN", "ABZZ", "MYTEST"])
        self.assertEqual(writes, [(12.5, 1), (7, 2)])
        self.assertEqual(refreshed, 2)
        self.assertEqual(suppressed, [])


if __name__ == "__main__":
    unittest.main()
