"""A12-08 expiry + inventory (follow-up to the guard):
HOLD 1  the weekly path must not treat an unreadable model-status result as "every model is missing"
        (that started the entire watchlist): a raising get_model_status OR its error-shaped result fails the
        pass as `inventory_failed` BEFORE the claim; a successful but empty inventory stays eligible; the
        lenient callers (coverage maintenance, fleet coverage) keep their contract.
HOLD 2  a claim taken in one weekend window can never dispatch in a later one: after all blocking work the
        fresh clock must be in the SAME window as the poll (window mode), the claim must be younger than the
        cooldown (another replica may legitimately win it after that; every mode), the clock itself must be
        readable; the claim is handed back and the report says released only if the matching row was restored
        AND the transaction committed.
Local fakes only: synthetic clock, fake trainer, disposable unix-socket PostgreSQL. No network, provider,
production state, order path, push or deploy."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import wolf_app
from core import weekly_retrain as WR

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[1]
MIN = 604800
HOUR, DAY = 3600, 86400


def ts(y, mo, d, h=0, mi=0, s=0, fold=0):
    return int(datetime(y, mo, d, h, mi, s, fold=fold, tzinfo=ET).timestamp())


SAT1 = ts(2026, 12, 12, 10, 0)           # Saturday inside weekend window #1
SAT2 = ts(2026, 12, 19, 10, 0)           # the NEXT weekend's Saturday
SUN1_1159 = ts(2026, 12, 13, 11, 59, 59)


class Log:
    def __init__(self, events=None):
        self.lines, self.events = [], events

    def _l(self, m, *a):
        self.lines.append(m % a if a else m)
        if self.events is not None:
            self.events.append("log")

    info = warning = _l

    def debug(self, m, *a):
        pass

    def text(self):
        return "\n".join(self.lines)


class Rig:
    """Dependencies over a mutable synthetic clock; `shared` is the durable claim row several rigs may share."""
    def __init__(self, *, now, shared=None, syms=(("A", "stock"), ("B", "stock")), ratio=1.0, ok=True,
                 read_cost=0, select_cost=0, claim_cost=0, release=None, clock=None, env=None, trained=None):
        self.t = [now]
        self.shared = shared if shared is not None else {"last": 0}
        self.events, self.syms, self.ratio, self.ok = [], list(syms), ratio, ok
        self.log = Log(self.events)
        self.cost = dict(read=read_cost, select=select_cost, claim=claim_cost)
        self.trained = trained if trained is not None else []
        self.release_fn, self.clock_fn, self.env = release, clock, env if env is not None else {}
        self.released, self.lock = [], threading.Lock()

    def deps(self):
        r = self

        def clock():
            r.events.append("clock")
            return r.clock_fn(r) if r.clock_fn else r.t[0]

        def read():
            r.events.append("read")
            r.t[0] += r.cost["read"]
            return r.shared["last"]

        def models():
            r.events.append("select")
            r.t[0] += r.cost["select"]
            return list(r.syms)

        def claim(now, last, mi):
            r.events.append("claim")
            r.t[0] += r.cost["claim"]
            if r.shared["last"] > now - mi:
                return False
            r.shared["last"] = now
            return True

        def release(now, last):
            r.events.append("release")
            if r.release_fn:
                return r.release_fn(r, now, last)
            if r.shared["last"] == now:
                r.shared["last"] = last
                r.released.append((now, last))
                return True
            return False

        def train(s):
            r.events.append("train")
            r.trained.append(list(s))
            return None, r.ratio, r.ok
        return WR.Deps(lock=r.lock, read_last_ts=read, claim=claim, models_needing=models, train=train,
                       purge=lambda: "p", log=r.log, env=r.env, release=release, clock=clock)

    def run(self, now=None):
        return WR.run(self.deps(), self.t[0] if now is None else now)


# ============================== HOLD 2 -- claim expiry / window ownership ==============================

def test_baseline_defect_a_claim_from_weekend_1_dispatches_in_weekend_2_after_a_second_worker_won():
    """The reported defect, with synthetic clocks and a fake trainer, WITHOUT any fix applied it trains twice.
    Worker A polls Sat 2026-12-12, then its inventory read blocks for 7 days; worker B polls the next
    Saturday and legitimately wins the compare-and-set; A resumes inside weekend 2 and reaches the trainer."""
    shared, trained = {"last": 0}, []
    a = Rig(now=SAT1, shared=shared, select_cost=7 * DAY, trained=trained)
    # A's claim is taken first; B then polls one week later (its own clock) and wins the CAS
    deps_a = a.deps()
    orig_claim = deps_a.claim

    def claim_then_b_runs(now, last, mi):
        got = orig_claim(now, last, mi)
        b = Rig(now=SAT2, shared=shared, trained=trained)       # next weekend, A is still blocked
        assert b.run()["status"] == "complete"                  # B trains legitimately
        return got
    deps_a.claim = claim_then_b_runs
    out = WR.run(deps_a, SAT1)
    assert out["status"] == "claim_expired_at_dispatch" and out["claim_released"] is False
    assert len(trained) == 1, "the same weekend must train exactly once"
    assert shared["last"] == SAT2, "the winner's claim row is untouched by the loser's refused release"


def test_other_week_by_window_identity_is_refused_even_when_the_cooldown_is_short():
    env = {"WEEKLY_RETRAIN_MIN_INTERVAL_SEC": str(60 * DAY)}      # cooldown alone would not catch a 7-day gap
    r = Rig(now=SAT1, select_cost=7 * DAY, env=env)
    assert r.run()["status"] == "claim_expired_at_dispatch" and r.trained == []


def test_same_window_is_valid_even_across_saturday_to_sunday_and_slow_steps():
    # poll Saturday 23:30, selection ends Sunday 10:30: still one window
    r = Rig(now=ts(2026, 12, 12, 23, 30), select_cost=11 * HOUR)
    assert r.run()["status"] == "complete" and len(r.trained) == 1
    # slow read + select + claim, all inside the Saturday->Sunday window
    r = Rig(now=ts(2026, 12, 12, 8, 0), read_cost=HOUR, select_cost=2 * HOUR, claim_cost=HOUR)
    assert r.run()["status"] == "complete"


def test_window_ownership_holds_across_both_dst_weekends():
    for sat in (ts(2026, 3, 7, 9, 0), ts(2026, 10, 31, 9, 0)):    # the weekend that contains the clock change
        assert Rig(now=sat, select_cost=20 * HOUR).run()["status"] == "complete"
        nxt = Rig(now=sat, select_cost=7 * DAY)
        assert nxt.run()["status"] == "claim_expired_at_dispatch"


def test_window_identity_function():
    assert WR.window_id(SAT1) == WR.window_id(SUN1_1159) == "2026-12-12"
    assert WR.window_id(SAT2) == "2026-12-19"
    assert WR.window_id(ts(2026, 12, 12, 7, 59)) is None and WR.window_id(ts(2026, 12, 13, 12, 0)) is None
    assert WR.window_id(ts(2026, 11, 1, 1, 30, fold=0)) == WR.window_id(ts(2026, 11, 1, 1, 30, fold=1)) == "2026-10-31"


@pytest.mark.parametrize("elapsed,want", [(MIN - 1, "complete"), (MIN, "claim_expired_at_dispatch"),
                                          (MIN + 1, "claim_expired_at_dispatch")])
def test_anytime_override_still_dispatches_across_hours_but_an_expired_claim_never_dispatches(elapsed, want):
    """anytime keeps the legacy 'any day, any hour' behaviour (no window ownership) but the claim still
    expires exactly when another replica could legitimately win it (stored <= now - cooldown)."""
    r = Rig(now=ts(2026, 12, 9, 14, 0), env={WR.MODE_ENV: "anytime"}, select_cost=elapsed)   # a Wednesday
    assert r.run()["status"] == want and len(r.trained) == (1 if want == "complete" else 0)


def test_anytime_crossing_into_and_out_of_the_window_is_not_blocked_by_window_rules():
    r = Rig(now=ts(2026, 12, 9, 14, 0), env={WR.MODE_ENV: "anytime"}, select_cost=2 * DAY)
    assert r.run()["status"] == "complete"


@pytest.mark.parametrize("interval,cost,want", [(HOUR, HOUR - 1, "complete"), (HOUR, HOUR, "claim_expired_at_dispatch")])
def test_a_short_configured_cooldown_expires_the_claim_inside_one_window(interval, cost, want):
    r = Rig(now=SAT1, select_cost=cost, env={"WEEKLY_RETRAIN_MIN_INTERVAL_SEC": str(interval)})
    assert r.run()["status"] == want


def test_mode_flipped_to_off_or_window_during_selection_is_refused_when_ownership_is_uncertain():
    env = {WR.MODE_ENV: "anytime"}
    r = Rig(now=ts(2026, 12, 9, 14, 0), env=env)                  # Wednesday, claim taken under the override
    d = r.deps()
    orig = d.models_needing
    d.models_needing = lambda: (env.__setitem__(WR.MODE_ENV, "window"), orig())[1]
    # clock lands inside a weekend window, but the claim was taken outside it: not this window's claim
    r.t[0] = SAT1
    out = WR.run(d, ts(2026, 12, 9, 14, 0))
    assert out["status"] == "claim_expired_at_dispatch" and r.trained == []
    env2 = {}
    r2 = Rig(now=SAT1, env=env2)
    d2 = r2.deps()
    o2 = d2.models_needing
    d2.models_needing = lambda: (env2.__setitem__(WR.MODE_ENV, "off"), o2())[1]
    assert WR.run(d2, SAT1)["status"] == "outside_window_at_dispatch" and r2.trained == []


@pytest.mark.parametrize("bad", [None, "x", float("nan"), float("inf"), -float("inf")])
def test_an_unreadable_or_non_finite_clock_fails_closed_and_hands_the_claim_back(bad):
    r = Rig(now=SAT1, clock=lambda rig: bad)
    out = r.run()
    assert out == {"status": "clock_uncertain", "mode": "window", "claim_released": True}
    assert r.trained == [] and r.shared["last"] == 0


def test_a_raising_clock_fails_closed():
    def boom(rig):
        raise OSError("clock")
    r = Rig(now=SAT1, clock=boom)
    assert r.run()["status"] == "clock_uncertain" and r.trained == []


def test_nothing_blocking_sits_between_the_final_clock_read_and_the_trainer_any_more_than_before():
    r = Rig(now=SAT1, select_cost=HOUR, claim_cost=HOUR)
    assert r.run()["status"] == "complete"
    ev = r.events
    i = ev.index("train")
    assert ev[i - 1] == "clock" and ev.count("clock") == 1


# ---------------------------------- release truthfulness ----------------------------------------

def test_release_true_only_when_the_matching_row_was_restored():
    shared = {"last": 111}
    r = Rig(now=SAT1, shared=shared, select_cost=7 * DAY)
    out = r.run()
    assert out["status"] == "claim_expired_at_dispatch" and out["claim_released"] is True
    assert shared["last"] == 111                                  # the previous value really was restored


@pytest.mark.parametrize("result", [False, None, 0, "ok", 1, "yes", [True]])
def test_release_is_reported_true_only_for_an_explicit_true(result):
    r = Rig(now=SAT1, select_cost=7 * DAY, release=lambda rig, n, l: result)
    out = r.run()
    assert out["claim_released"] is (result is True)


def test_release_raising_reports_false_and_nothing_trains():
    def boom(rig, n, l):
        raise OSError("commit failed")
    r = Rig(now=SAT1, select_cost=7 * DAY, release=boom)
    out = r.run()
    assert out["claim_released"] is False and r.trained == []


def test_release_when_a_second_worker_owns_the_row_is_false_and_leaves_their_claim():
    shared = {"last": 0}
    r = Rig(now=SAT1, shared=shared, select_cost=7 * DAY)
    d = r.deps()
    inner = d.claim

    def claim_then_other_wins(now, last, mi):
        ok = inner(now, last, mi)
        shared["last"] = SAT2                                     # the second worker's committed claim
        return ok
    d.claim = claim_then_other_wins
    out = WR.run(d, SAT1)
    assert out["status"] == "claim_expired_at_dispatch" and out["claim_released"] is False
    assert shared["last"] == SAT2 and r.trained == []


def test_no_release_dependency_means_not_released():
    r = Rig(now=SAT1, select_cost=7 * DAY)
    d = r.deps()
    d.release = None
    assert WR.run(d, SAT1)["claim_released"] is False


def test_valid_behaviour_preserved_ordinary_pass_cooldown_and_claim_lost():
    assert Rig(now=SAT1).run()["status"] == "complete"
    shared = {"last": SAT1 - 3600}
    assert Rig(now=SAT1, shared=shared).run()["status"] == "cooldown"
    shared = {"last": 0}
    a = Rig(now=SAT1, shared=shared)
    da = a.deps()
    other = da.claim
    da.claim = lambda n, l, m: (shared.__setitem__("last", SAT1), False)[1]
    assert WR.run(da, SAT1)["status"] == "claim_lost" and other is not None


# ============================== HOLD 1 -- inventory shape on the weekly path ==============================

WL = [("AAPL", "stock"), ("MSFT", "stock"), ("TSLA", "stock")]


@pytest.fixture
def inv(monkeypatch):
    import core.signal_engine as se
    box = {"status": None, "calls": 0}
    monkeypatch.setattr(wolf_app, "_build_train_symbol_list", lambda: list(WL))

    def status(*a, **k):
        box["calls"] += 1
        s = box["status"]
        if isinstance(s, BaseException):
            raise s
        return s
    monkeypatch.setattr(se, "get_model_status", status)
    return box


GOOD = {"stored_symbols": {"AAPL_up": {"serve_reject": "tier_unproven", "age_days": 1.0},
                           "MSFT_up": {"serve_reject": "tier_unproven", "age_days": 13.0}},
        "symbols": {}, "models": 0}


def _weekly(inv_fn=None, now=SAT1):
    """The real weekly engine with the REAL strict inventory, a fake trainer and an in-memory claim row."""
    box = {"claims": 0, "trained": []}

    def claim(n, l, m):
        box["claims"] += 1
        return True
    deps = WR.Deps(lock=threading.Lock(), read_last_ts=lambda: 0, claim=claim,
                   models_needing=inv_fn or wolf_app._models_needing_retrain_strict,
                   train=lambda s: (box["trained"].append(list(s)) or (None, 1.0, True)),
                   purge=lambda: "p", log=Log(), env={}, release=lambda n, l: True, clock=lambda: now)
    return box, deps


def test_baseline_defect_a_raising_status_made_the_strict_inventory_the_whole_watchlist(inv):
    """Negative control (documents the old behaviour that the lenient callers keep)."""
    inv["status"] = RuntimeError("db down")
    assert wolf_app._models_needing_retrain() == WL                       # lenient contract preserved
    assert wolf_app._watchlist_missing_symbol_pairs() == WL
    cov = wolf_app._model_fleet_coverage()
    assert cov["loadable_symbols"] == set() and cov["loadable_models"] == 0


@pytest.mark.parametrize("status", [
    RuntimeError("db down"),                                              # raises
    {"trained": False, "reason": "connection refused"},                   # get_model_status' own error shape
    {"trained": False, "reason": ""}, {"error": "x"}, {}, None, [], "boom", 3,
    {"stored_symbols": None}, {"stored_symbols": []}, {"stored_symbols": "x"},
    {"stored_symbols": {"AAPL_up": "not a dict"}}, {"stored_symbols": {"AAPL_up": None}},
    {"trained": False, "reason": "No models — run /api/v3/train", "stored_symbols": None},
    {"trained": True, "models": 2},                                        # the shape other tests fake: no inventory
])
def test_an_unreadable_status_fails_the_weekly_inventory_before_claim_and_training(inv, status):
    inv["status"] = status
    box, deps = _weekly()
    with pytest.raises(WR.RetrainFailed, match="inventory_failed"):
        WR.run(deps, SAT1)
    assert box["claims"] == 0 and box["trained"] == []                    # the week is not burned, nothing trains


def test_the_strict_inventory_raises_directly(inv):
    inv["status"] = {"trained": False, "reason": "connection refused"}
    with pytest.raises(Exception):
        wolf_app._models_needing_retrain_strict()


def test_the_error_text_of_the_status_is_not_echoed_into_the_failure_message(inv):
    inv["status"] = {"trained": False, "reason": "FATAL: password authentication failed for user x host=10.0.0.5"}
    box, deps = _weekly()
    with pytest.raises(WR.RetrainFailed) as e:
        WR.run(deps, SAT1)
    assert "password" not in str(e.value) and "10.0.0.5" not in str(e.value)


def test_a_successful_status_still_gives_the_due_list(inv):
    inv["status"] = GOOD
    # AAPL fresh and loadable -> not due; MSFT 13 d old (>= 14-3) -> due; TSLA missing -> due
    assert wolf_app._models_needing_retrain_strict() == [("MSFT", "stock"), ("TSLA", "stock")]
    box, deps = _weekly()
    assert WR.run(deps, SAT1)["status"] == "complete" and box["trained"] == [[("MSFT", "stock"), ("TSLA", "stock")]]


def test_a_successful_empty_stored_inventory_stays_eligible_for_the_whole_watchlist(inv):
    for ok_empty in ({"stored_symbols": {}, "symbols": {}, "models": 0},):
        inv["status"] = ok_empty
        assert wolf_app._models_needing_retrain_strict() == WL
        box, deps = _weekly()
        assert WR.run(deps, SAT1)["status"] == "complete" and box["trained"] == [WL]


def test_the_real_empty_store_result_of_get_model_status_stays_eligible_and_the_real_error_result_does_not(monkeypatch):
    """Ties the strict check to the REAL get_model_status (fake database, no network): an empty store returns
    {'trained': False, 'reason': 'No models ...'} (first-ever training must still run); a database failure
    returns {'trained': False, 'reason': <error>} (must not)."""
    import core.db as db
    import core.signal_engine as se

    class Cur:
        def __init__(self, rows):
            self.rows = rows

        def execute(self, *a, **k):
            pass

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return None

    class Conn:
        def __init__(self, rows):
            self.rows = rows

        def cursor(self):
            return Cur(self.rows)

    class Ctx:
        def __init__(self, rows, fail=False):
            self.rows, self.fail = rows, fail

        def __enter__(self):
            if self.fail:
                raise OSError("connection refused")
            return Conn(self.rows)

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(wolf_app, "_build_train_symbol_list", lambda: list(WL))
    monkeypatch.setattr(db, "db_conn", lambda: Ctx([]))
    empty = se.get_model_status()
    assert empty.get("trained") is False and "stored_symbols" not in empty
    assert empty["reason"] == wolf_app._NO_STORED_MODELS_REASON            # the pin that stops the sentinel drifting
    assert wolf_app._models_needing_retrain_strict() == WL
    monkeypatch.setattr(db, "db_conn", lambda: Ctx([], fail=True))
    err = se.get_model_status()
    assert err.get("trained") is False and "stored_symbols" not in err
    with pytest.raises(Exception):
        wolf_app._models_needing_retrain_strict()
    assert wolf_app._models_needing_retrain() == WL                        # lenient callers unchanged


def test_lenient_callers_keep_their_old_contract_for_every_unreadable_shape(inv):
    for bad in (RuntimeError("x"), {"trained": False, "reason": "x"}, None, {}, {"stored_symbols": None}):
        inv["status"] = bad
        assert wolf_app._models_needing_retrain() == WL
        assert wolf_app._watchlist_missing_symbol_pairs() == WL
        cov = wolf_app._model_fleet_coverage()
        assert cov == {"loadable_symbols": set(), "loadable_models": 0, "expiring_symbols": set(), "checked": 0}
    inv["status"] = GOOD
    cov = wolf_app._model_fleet_coverage()
    assert cov["loadable_symbols"] == {"AAPL", "MSFT"} and cov["expiring_symbols"] == {"MSFT"}


def test_inventory_wiring_is_pinned_in_the_weekly_wrapper_only():
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")
    a = src.index("def _weekly_retrain")
    body = src[a:src.index("# POLL hourly; the CADENCE", a)]
    assert "models_needing=_models_needing_retrain_strict" in body
    assert "_wr.release_claim(db_conn" in body
    cov = src[src.index("def _coverage_maintenance_job"):][:6000]
    assert "_model_fleet_coverage()" in cov and "_strict" not in cov      # coverage maintenance stays lenient


def _production_release_closure(db_conn):
    """The REAL `_release` closure from the scheduler wrapper in wolf_app.py (nested in the lifespan setup, so
    it is extracted from the source and compiled with a fake db_conn): the wiring is executed, not just grepped."""
    import ast
    import textwrap
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    outer = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_weekly_retrain")
    fn = next(n for n in ast.walk(outer) if isinstance(n, ast.FunctionDef) and n.name == "_release")
    ns = {"_wr": WR, "db_conn": db_conn}
    exec(compile(textwrap.dedent(ast.get_source_segment(src, fn)), "<_release>", "exec"), ns)
    return ns["_release"]


class FakeConn:
    def __init__(self, rowcount):
        self.rowcount, self.committed = rowcount, False
        self.sql = []

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def commit(self):
        self.committed = True


class FakeCtx:
    def __init__(self, rowcount, fail_commit=False):
        self.conn, self.fail_commit = FakeConn(rowcount), fail_commit

    def __call__(self):
        return self

    def __enter__(self):
        return self.conn

    def __exit__(self, et, *a):
        if not et:
            if self.fail_commit:
                raise OSError("commit failed")
            self.conn.commit()


def test_the_production_release_closure_reports_true_only_for_a_restored_and_committed_row():
    ok = FakeCtx(1)
    assert _production_release_closure(ok)(SAT1, 5) is True and ok.conn.committed
    assert ok.conn.sql[0][1] == (str(5), str(SAT1))                        # restores prev only where the value is OURS
    none = FakeCtx(0)
    assert _production_release_closure(none)(SAT1, 5) is False and none.conn.committed   # committed no-op, not restored
    with pytest.raises(OSError):
        _production_release_closure(FakeCtx(1, fail_commit=True))(SAT1, 5)
    r = Rig(now=SAT1, select_cost=7 * DAY, release=lambda rig, n, l: _production_release_closure(FakeCtx(1, True))(n, l))
    assert r.run()["claim_released"] is False                            # a failed commit is reported as not released


# ============================== disposable unix-socket PostgreSQL ==============================

psycopg2 = pytest.importorskip("psycopg2")
PORT = 54337


def _bindir():
    for d in ("/opt/homebrew/opt/postgresql@17/bin", "/opt/homebrew/opt/postgresql@16/bin",
              "/usr/local/opt/postgresql@17/bin", "/usr/lib/postgresql/17/bin", "/usr/lib/postgresql/16/bin"):
        if all((Path(d) / x).exists() for x in ("initdb", "postgres", "pg_ctl")):
            return d
    return None


@pytest.fixture(scope="module")
def pg(request):
    """Disposable cluster: private short dir, NO TCP (listen_addresses=''), trust over the unix socket only,
    bounded timeouts, stopped and deleted by the finalizer."""
    bindir = _bindir()
    if not bindir:
        pytest.skip("no local PostgreSQL binaries")
    root = tempfile.mkdtemp(prefix="rte", dir="/tmp")
    data = os.path.join(root, "data")
    env = {**os.environ, "LC_ALL": "C", "PGHOST": "", "PGPASSWORD": ""}

    def stop():
        subprocess.run([f"{bindir}/pg_ctl", "-D", data, "-m", "immediate", "-w", "-t", "20", "stop"],
                       env=env, capture_output=True, timeout=40)
        shutil.rmtree(root, ignore_errors=True)
    request.addfinalizer(stop)
    subprocess.run([f"{bindir}/initdb", "-D", data, "-A", "trust", "-U", "rt", "--no-sync", "-E", "UTF8"],
                   env=env, check=True, capture_output=True, timeout=90)
    opts = (f"-c listen_addresses='' -c unix_socket_directories={root} -c port={PORT} -c fsync=off "
            f"-c max_connections=20 -c log_min_messages=fatal")
    subprocess.run([f"{bindir}/pg_ctl", "-D", data, "-o", opts, "-w", "-t", "30", "-l", os.path.join(root, "log"),
                    "start"], env=env, check=True, capture_output=True, timeout=60)

    def connect():
        return psycopg2.connect(host=root, port=PORT, dbname="postgres", user="rt", connect_timeout=5,
                                options="-c statement_timeout=15000 -c lock_timeout=15000")
    c = connect()
    c.cursor().execute("CREATE TABLE IF NOT EXISTS ghost_state (key TEXT PRIMARY KEY, val TEXT)")
    c.commit()
    c.close()
    return connect


@pytest.fixture
def db(pg):
    c = pg()
    c.cursor().execute("DELETE FROM ghost_state")
    c.commit()
    c.close()
    return pg


class Conns:
    """db_conn look-alike over the disposable PG: commit on clean exit, rollback on error. `fail_commit`
    makes the COMMIT itself fail (the transaction is then rolled back by the server/driver)."""
    def __init__(self, connect, fail_commit=False):
        self.connect, self.fail_commit = connect, fail_commit

    def __call__(self):
        return self

    def __enter__(self):
        self.c = self.connect()
        return self.c

    def __exit__(self, et, *_):
        try:
            if et:
                self.c.rollback()
            elif self.fail_commit:
                self.c.rollback()
                raise OSError("commit failed")
            else:
                self.c.commit()
        finally:
            self.c.close()


def _val(connect):
    c = connect()
    cur = c.cursor()
    cur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_retrain_ts'")
    row = cur.fetchone()
    c.close()
    return row[0] if row else None


def _pg_deps(connect, rig, *, fail_release_commit=False):
    """A Rig whose read/claim/release run against the real ghost_state through the real module helpers."""
    d = rig.deps()

    def read():
        c = connect()
        cur = c.cursor()
        cur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_retrain_ts'")
        row = cur.fetchone()
        c.close()
        rig.t[0] += rig.cost["read"]
        return int(row[0]) if row else 0

    def claim(now, last, mi):
        with Conns(connect) as c:
            ok = WR.cas_claim(c.cursor(), now, mi)
        rig.t[0] += rig.cost["claim"]
        return bool(ok)

    def release(now, last):
        return WR.release_claim(Conns(connect, fail_commit=fail_release_commit), now, last)
    d.read_last_ts, d.claim, d.release = read, claim, release
    return d


def test_pg_other_week_a_stale_claim_cannot_dispatch_after_a_second_worker_won(db):
    trained = []
    a = Rig(now=SAT1, select_cost=7 * DAY, trained=trained)
    da = _pg_deps(db, a)
    inner = da.claim

    def claim_then_b(now, last, mi):
        got = inner(now, last, mi)
        b = Rig(now=SAT2, trained=trained)
        assert WR.run(_pg_deps(db, b), SAT2)["status"] == "complete"
        return got
    da.claim = claim_then_b
    out = WR.run(da, SAT1)
    assert out == {"status": "claim_expired_at_dispatch", "mode": "window", "claim_released": False}
    assert len(trained) == 1
    assert _val(db) == str(SAT2)                                          # B's committed claim is untouched


def test_pg_current_week_slow_steps_still_train_exactly_once_and_a_replica_loses(db):
    trained, outs = [], []
    barrier = threading.Barrier(2)

    def replica():
        r = Rig(now=SAT1, select_cost=3 * HOUR, trained=trained)
        d = _pg_deps(db, r)
        inner = d.read_last_ts

        def read():
            v = inner()
            barrier.wait(10)
            return v
        d.read_last_ts = read
        outs.append(WR.run(d, SAT1)["status"])
    th = [threading.Thread(target=replica) for _ in range(2)]
    [t.start() for t in th]
    [t.join(30) for t in th]
    assert sorted(outs) == ["claim_lost", "complete"] and len(trained) == 1 and _val(db) == str(SAT1)


def test_pg_release_after_a_late_refusal_restores_the_previous_row_and_is_committed(db):
    c = db()
    c.cursor().execute("INSERT INTO ghost_state VALUES ('last_weekly_retrain_ts', %s)", (str(SAT1 - 8 * DAY),))
    c.commit()
    c.close()
    r = Rig(now=SUN1_1159, select_cost=2)                                 # crosses noon
    out = WR.run(_pg_deps(db, r), SUN1_1159)
    assert out == {"status": "outside_window_at_dispatch", "mode": "window", "claim_released": True}
    assert _val(db) == str(SAT1 - 8 * DAY) and r.trained == []            # visible from ANOTHER connection = committed
    nxt = Rig(now=SAT2)
    assert WR.run(_pg_deps(db, nxt), SAT2)["status"] == "complete"        # the slot really was free


def test_pg_release_whose_commit_fails_is_reported_false_and_the_row_is_not_restored(db):
    r = Rig(now=SUN1_1159, select_cost=2)
    out = WR.run(_pg_deps(db, r, fail_release_commit=True), SUN1_1159)
    assert out["status"] == "outside_window_at_dispatch" and out["claim_released"] is False
    assert _val(db) == str(SUN1_1159)                                     # still the (uncommitted-away) claim: truthful


def test_pg_release_helper_returns_false_when_the_row_is_not_ours_and_true_when_restored(db):
    c = db()
    c.cursor().execute("INSERT INTO ghost_state VALUES ('last_weekly_retrain_ts', %s), ('other_key','keep')",
                       (str(SAT2),))
    c.commit()
    c.close()
    assert WR.release_claim(Conns(db), SAT1, 5) is False                  # someone else's value: nothing restored
    assert _val(db) == str(SAT2)
    assert WR.release_claim(Conns(db), SAT2, 5) is True and _val(db) == "5"
    assert WR.release_claim(Conns(db), SAT2, 5) is False                  # already restored: no matching row
    c = db()
    cur = c.cursor()
    cur.execute("SELECT val FROM ghost_state WHERE key='other_key'")
    assert cur.fetchone()[0] == "keep"
    c.close()
    with pytest.raises(OSError):
        WR.release_claim(Conns(db, fail_commit=True), 5, 0)               # a failed commit raises (run reports False)
