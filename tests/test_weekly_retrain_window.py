"""A12-08: the automatic weekly retrain may only START in a weekend window, never mid-session, and a failed
pass is never announced as complete. Simulated time and in-memory fakes only: no real training, network,
database, provider, order path or live job."""
from __future__ import annotations

import ast
import contextlib
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from core import weekly_retrain as WR

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]


def et(y, mo, d, h=0, mi=0, s=0, fold=0):
    return datetime(y, mo, d, h, mi, s, fold=fold, tzinfo=ET)


def ts(dt):
    return int(dt.timestamp())


# ------------------------------------------------------------ the window ----

@pytest.mark.parametrize("when,want", [
    (et(2026, 12, 12, 7, 59, 59), False), (et(2026, 12, 12, 8, 0, 0), True),     # Saturday open
    (et(2026, 12, 13, 11, 59, 59), True), (et(2026, 12, 13, 12, 0, 0), False),   # Sunday close
    (et(2026, 12, 14, 0, 0, 0), False), (et(2026, 12, 11, 23, 59, 59), False),
    (et(2026, 12, 7, 13, 0), False), (et(2026, 12, 9, 10, 0), False),            # the audit's Monday, a Wednesday
])
def test_window_boundaries_on_the_et_wall_clock(when, want):
    assert WR.in_window(ts(when)) is want
    assert WR.admission(ts(when), {}).allowed is want


def test_the_window_is_et_wall_clock_in_both_dst_regimes_not_a_fixed_utc_offset():
    # Saturday 08:00 ET is 13:00Z in winter and 12:00Z in summer.
    assert WR.in_window(ts(datetime(2026, 12, 12, 13, 0, tzinfo=UTC))) is True
    assert WR.in_window(ts(datetime(2026, 12, 12, 12, 59, 59, tzinfo=UTC))) is False
    assert WR.in_window(ts(datetime(2026, 7, 11, 12, 0, tzinfo=UTC))) is True
    assert WR.in_window(ts(datetime(2026, 7, 11, 11, 59, 59, tzinfo=UTC))) is False
    # Sunday 12:00 ET close: 17:00Z winter, 16:00Z summer
    assert WR.in_window(ts(datetime(2026, 12, 13, 16, 59, 59, tzinfo=UTC))) is True
    assert WR.in_window(ts(datetime(2026, 12, 13, 17, 0, tzinfo=UTC))) is False
    assert WR.in_window(ts(datetime(2026, 7, 12, 15, 59, 59, tzinfo=UTC))) is True
    assert WR.in_window(ts(datetime(2026, 7, 12, 16, 0, tzinfo=UTC))) is False


def test_dst_transition_weekends_keep_the_same_wall_clock_window():
    # spring forward Sun 2026-03-08 02:00 -> 03:00; fall back Sun 2026-11-01 02:00 -> 01:00 (01:xx twice)
    assert WR.in_window(ts(et(2026, 3, 7, 8, 0))) and not WR.in_window(ts(et(2026, 3, 7, 7, 59)))
    assert WR.in_window(ts(et(2026, 3, 8, 3, 0))) and WR.in_window(ts(et(2026, 3, 8, 11, 59, 59)))
    assert not WR.in_window(ts(et(2026, 3, 8, 12, 0)))
    assert WR.in_window(ts(et(2026, 11, 1, 1, 30, fold=0))) and WR.in_window(ts(et(2026, 11, 1, 1, 30, fold=1)))
    assert WR.in_window(ts(et(2026, 11, 1, 11, 59, 59))) and not WR.in_window(ts(et(2026, 11, 1, 12, 0)))
    assert not WR.in_window(ts(et(2026, 11, 2, 0, 0)))


@pytest.mark.parametrize("week_start", [et(2026, 11, 23), et(2026, 12, 7), et(2026, 3, 2), et(2026, 3, 9),
                                        et(2026, 10, 26), et(2026, 11, 2)])
def test_every_minute_of_these_weeks_only_the_weekend_window_admits(week_start):
    """Exhaustive per-minute sweep (spans both DST changes). Never admitted on Mon-Fri, nor in any
    04:00-20:00 ET extended-session minute on a weekday."""
    base = ts(week_start)                                   # a Monday 00:00 ET
    admitted_minutes = 0
    for m in range(7 * 1440 + 180):                         # + 3h guard past the next Monday 00:00
        t = base + m * 60
        wall = datetime.fromtimestamp(t, ET)
        want = (wall.weekday() == 5 and wall.hour >= 8) or (wall.weekday() == 6 and wall.hour < 12)
        got = WR.admission(t, {}).allowed
        assert got is want, wall
        if wall.weekday() < 5:
            assert not got
        admitted_minutes += got
    assert 27 * 60 <= admitted_minutes <= 29 * 60           # ~28 h (DST weeks shift it by one hour)


# ------------------------------------------------------------ the modes -----

def test_modes_default_window_off_and_anytime_opt_in_and_unknown_is_conservative():
    mon = ts(et(2026, 12, 7, 13, 0))
    assert WR.mode({}) == "window" and WR.admission(mon, {}).allowed is False
    assert WR.admission(mon, {WR.MODE_ENV: " Off "}).allowed is False
    assert WR.admission(ts(et(2026, 12, 12, 10)), {WR.MODE_ENV: "off"}).reason == "disabled"
    adm = WR.admission(mon, {WR.MODE_ENV: "ANYTIME"})
    assert adm.allowed and adm.reason == "legacy_anytime_opt_in"
    for junk in ("", "yes", "weekly", "1", "window "):
        assert WR.mode({WR.MODE_ENV: junk}) == "window"
    assert WR.admission(mon, {WR.MODE_ENV: "garbage"}).allowed is False      # never widens admission


# ------------------------------------------------------------ run() harness --

class Log:
    def __init__(self):
        self.lines = []

    def info(self, m, *a):
        self.lines.append(("info", m % a if a else m))

    warning = info

    def debug(self, m, *a):
        self.lines.append(("debug", m % a if a else m))

    def text(self, level=None):
        return "\n".join(m for l, m in self.lines if level in (None, l))


class World:
    """Durable state + counters, shared across 'restarts' (fresh Deps objects)."""
    def __init__(self, last=0, train=None, syms=(("AAA", "stock"), ("BBB", "stock"), ("CCC", "stock"))):
        self.last, self.syms = last, list(syms)
        self.train_fn = train or (lambda s: (None, 1.0, True))
        self.trained_calls, self.reads, self.claims, self.purges = [], 0, [], 0
        self.attempted_claims = []
        self.lock = threading.Lock()
        self.now = None                        # the fresh clock; None = the default Saturday

    def deps(self, env=None, log=None):
        w = self

        def read():
            w.reads += 1
            return w.last

        def claim(t, last, min_interval):
            w.attempted_claims.append(t)
            if w.last > t - min_interval:                         # the compare-and-set the real SQL performs
                return False
            w.claims.append(t)
            w.last = t
            return True

        def train(s):
            w.trained_calls.append(list(s))
            return w.train_fn(s)

        def purge():
            w.purges += 1
            return "purged"
        return WR.Deps(lock=w.lock, read_last_ts=read, claim=claim, models_needing=lambda: list(w.syms),
                       train=train, purge=purge, log=log or Log(), env=env if env is not None else {},
                       clock=lambda: SAT if w.now is None else w.now)


def ok_all(s):                         # ratio such that round(ratio*len) == len  -> every symbol trained
    return None, 1.0, True


SAT = ts(et(2026, 12, 12, 10, 0))


def test_outside_the_window_nothing_is_touched_at_all():
    w = World(last=ts(et(2026, 11, 30)))
    for t in (ts(et(2026, 12, 7, 13, 0)), ts(et(2026, 12, 9, 10)), ts(et(2026, 12, 11, 23, 59)), ts(et(2026, 12, 14, 0, 0))):
        out = WR.run(w.deps(), t)
        assert out["status"] == "outside_window"
    assert (w.reads, w.claims, w.trained_calls, w.purges) == (0, [], [], 0)
    assert w.lock.acquire(blocking=False)                    # the lock was never even taken


def test_off_mode_never_trains_even_in_the_window():
    w = World(last=0, train=ok_all)
    assert WR.run(w.deps({WR.MODE_ENV: "off"}), SAT)["status"] == "disabled"
    assert (w.reads, w.trained_calls) == (0, [])


def test_control_inside_the_window_it_trains_and_claims_first():
    w = World(last=ts(et(2026, 12, 1)), train=ok_all)
    out = WR.run(w.deps(), SAT)
    assert out == {"status": "complete", "models_trained": 6, "models_attempted": 6, "symbols": 3}
    assert w.claims == [SAT] and len(w.trained_calls) == 1 and w.purges == 1


def test_anytime_opt_in_restores_the_legacy_midweek_start():
    w = World(last=ts(et(2026, 11, 20)), train=ok_all)
    assert WR.run(w.deps({WR.MODE_ENV: "anytime"}), ts(et(2026, 12, 7, 13, 0)))["status"] == "complete"


# --------------------------------------------- duplicate / restart protection --

def test_one_pass_per_window_across_polls_restarts_and_a_busy_lock():
    w = World(last=ts(et(2026, 12, 1)), train=ok_all)
    assert WR.run(w.deps(), SAT)["status"] == "complete"
    for k in range(1, 28):                                    # hourly polls through the rest of the window
        assert WR.run(w.deps(), SAT + k * 3600)["status"] in ("cooldown", "outside_window")
    assert len(w.trained_calls) == 1                          # restarts (fresh Deps each poll) did not re-run
    held = World(last=0, train=ok_all)
    held.lock.acquire()
    assert WR.run(held.deps(), SAT)["status"] == "lock_busy" and held.trained_calls == []


class Died(BaseException):
    """The process ends inside training (deploy/kill): nothing in the job may 'handle' it."""


def test_a_process_that_dies_mid_training_has_already_claimed_the_week_so_a_restart_does_not_rerun():
    w = World(last=ts(et(2026, 12, 1)), train=lambda s: (_ for _ in ()).throw(Died()))
    with pytest.raises(Died):
        WR.run(w.deps(), SAT)
    assert w.claims == [SAT]                                  # written BEFORE training began
    assert WR.run(w.deps(), SAT + 3600)["status"] == "cooldown" and len(w.trained_calls) == 1
    assert w.lock.acquire(blocking=False)                     # and the lock was released


def test_a_failed_pass_still_consumes_the_cooldown_documented_trade_off():
    w = World(last=0, train=lambda s: (_ for _ in ()).throw(RuntimeError("provider down")))
    with pytest.raises(WR.RetrainFailed):
        WR.run(w.deps(), SAT)
    assert WR.run(w.deps(), SAT + 3600)["status"] == "cooldown" and len(w.trained_calls) == 1


def test_26_weeks_of_hourly_polls_across_both_dst_changes_start_only_in_the_window_once_a_week():
    w = World(last=0, train=ok_all)
    start = ts(et(2026, 10, 19))
    starts = []
    for h in range(26 * 7 * 24):
        t = start + h * 3600
        before = len(w.trained_calls)
        w.now = t                                  # the clock follows the poll (no time passes in this world)
        WR.run(w.deps(), t)
        if len(w.trained_calls) > before:
            starts.append(t)
            assert WR.in_window(t), datetime.fromtimestamp(t, ET)
            assert datetime.fromtimestamp(t, ET).weekday() in (5, 6)
    assert 24 <= len(starts) <= 26
    assert all(b - a >= 604800 - 3600 for a, b in zip(starts, starts[1:]))        # never twice a week
    assert all(datetime.fromtimestamp(t, ET).weekday() not in range(0, 5) for t in starts)


# ------------------------------------------------ truthful outcome ---------

def test_training_that_raises_is_failed_not_complete_and_still_purges():
    log = Log()
    w = World(last=0, train=lambda s: (_ for _ in ()).throw(RuntimeError("provider timeout")))
    with pytest.raises(WR.RetrainFailed):
        WR.run(w.deps(log=log), SAT)
    txt = log.text()
    assert "FAILED: 0/6 direction models trained (3 symbols) (training raised: provider timeout)" in txt
    assert "complete" not in txt.lower()
    assert w.purges == 1 and w.claims == [SAT]


@pytest.mark.parametrize("ret", [(None, 0.0, False), (None, 0.0, True), (None, 0.0, None), (None, None, True)])
def test_an_all_failed_return_is_failed_and_raises(ret):
    log = Log()
    w = World(last=0, train=lambda s: ret)
    with pytest.raises(WR.RetrainFailed):
        WR.run(w.deps(log=log), SAT)
    assert "complete" not in log.text().lower() and "FAILED: 0/6 direction models trained" in log.text()


def test_partial_is_a_warning_and_complete_only_when_every_direction_model_trained():
    log = Log()
    w = World(last=0, train=lambda s: (None, 4 / 6, True))
    out = WR.run(w.deps(log=log), SAT)
    assert out["status"] == "partial" and (out["models_trained"], out["models_attempted"]) == (4, 6)
    assert "PARTIAL: 4/6 direction models trained" in log.text() and "complete" not in log.text().lower()
    log2, w2 = Log(), World(last=0, train=ok_all)
    assert WR.run(w2.deps(log=log2), SAT)["status"] == "complete"
    assert "Weekly retrain complete: 6/6 direction models trained (3 symbols)" in log2.text()


def test_classify_truth_table():
    assert WR.classify(6, 6, True, False) == "complete"
    assert WR.classify(4, 6, True, False) == "partial"
    assert WR.classify(1, 6, True, False) == "partial"
    assert WR.classify(0, 6, True, False) == "failed"
    assert WR.classify(0, 6, False, False) == "failed"
    assert WR.classify(None, 6, True, False) == "failed"
    assert WR.classify(6, 6, True, True) == "failed"


def test_nothing_due_still_claims_the_week_and_does_not_train():
    w = World(last=0, syms=())
    assert WR.run(w.deps(), SAT)["status"] == "nothing_due" and w.trained_calls == [] and w.claims == [SAT]


def test_the_module_imports_nothing_that_can_train_reach_a_network_or_place_orders():
    tree = ast.parse((ROOT / "core" / "weekly_retrain.py").read_text(encoding="utf-8"))
    roots = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            roots |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            roots.add((n.module or "").split(".")[0])
    assert roots <= {"__future__", "os", "time", "dataclasses", "datetime", "typing", "zoneinfo"}, roots


# ---------------------------------- the real wiring in wolf_app (AST-extracted) ---

def _wrapper(env=None, now=None, train=None, needing=None, raise_in_db=False, log=None):
    """Extract wolf_app's `_weekly_retrain` closure verbatim and run it against fakes (no import of wolf_app)."""
    tree = ast.parse((ROOT / "wolf_app.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_weekly_retrain")
    code = compile(ast.Module([fn], []), "wolf_app._weekly_retrain", "exec")
    state = {"val": str(int(now) - 8 * 86400)}
    seen = {"db": 0, "train": [], "purge": 0}

    class Cur:
        row = None

        rowcount = 0

        def execute(self, sql, params=()):
            seen["db"] += 1
            if raise_in_db:
                raise OSError("db")
            if sql.startswith("SELECT"):
                Cur.row = (state["val"],)
            elif sql.startswith("INSERT"):                         # the CAS: take the slot iff last <= threshold
                if int(state["val"]) <= params[1]:
                    state["val"] = params[0]
                    Cur.row = (params[0],)
                else:
                    Cur.row = None
            elif sql.startswith("UPDATE"):
                Cur.rowcount = 1 if state["val"] == params[1] else 0
                if Cur.rowcount:
                    state["val"] = params[0]

        def fetchone(self):
            return Cur.row

    @contextlib.contextmanager
    def db_conn():
        class C:
            def cursor(self):
                return Cur()
        yield C()

    class T:
        @staticmethod
        def time():
            return now

    lg = log or Log()
    g = dict(os=os, time=T, db_conn=db_conn, ensure_ghost_state=lambda c: None, LOGGER=lg,
             _RETRAIN_JOB_LOCK=threading.Lock(),
             _models_needing_retrain_strict=needing or (lambda: [("AAA", "stock"), ("BBB", "stock")]),
             _tv=lambda s: (seen["train"].append(list(s)) or (train or ok_all)(s)),
             _auto_purge_bad_models=lambda: seen.__setitem__("purge", seen["purge"] + 1) or 0,
             _purge_v3_stale_or_weak=lambda: 0)
    exec(code, g)
    return g["_weekly_retrain"], seen, lg


def test_the_wired_job_does_not_start_mid_session_in_any_weekday_hour(monkeypatch):
    monkeypatch.delenv(WR.MODE_ENV, raising=False)
    for day in range(7, 12):                                  # Mon 2026-12-07 .. Fri 12-11, every hour incl. pre/post-market
        for hour in range(24):
            f, seen, lg = _wrapper(now=ts(et(2026, 12, day, hour, 30)))
            assert f() == {"status": "outside_window", "mode": "window"}
            assert seen["train"] == [] and seen["db"] == 0 and seen["purge"] == 0


def test_the_wired_job_runs_in_the_window_and_reports_failure_truthfully(monkeypatch):
    monkeypatch.delenv(WR.MODE_ENV, raising=False)
    f, seen, lg = _wrapper(now=SAT)
    assert f()["status"] == "complete" and seen["train"] == [[("AAA", "stock"), ("BBB", "stock")]]
    boom = lambda s: (_ for _ in ()).throw(RuntimeError("provider timeout"))   # noqa: E731
    f, seen, lg = _wrapper(now=SAT, train=boom)
    with pytest.raises(WR.RetrainFailed):
        f()
    assert "complete" not in lg.text().lower() and "FAILED" in lg.text() and seen["purge"] == 1
    f, seen, lg = _wrapper(now=SAT, train=lambda s: (None, 0.0, False))
    with pytest.raises(WR.RetrainFailed):
        f()


def test_the_wired_job_honours_off_and_anytime(monkeypatch):
    monkeypatch.setenv(WR.MODE_ENV, "off")
    f, seen, _ = _wrapper(now=SAT)
    assert f()["status"] == "disabled" and seen["train"] == []
    monkeypatch.setenv(WR.MODE_ENV, "anytime")
    f, seen, _ = _wrapper(now=ts(et(2026, 12, 7, 13, 0)))
    assert f()["status"] == "complete" and len(seen["train"]) == 1


def test_the_wired_job_keeps_the_outer_error_swallow_for_unexpected_failures(monkeypatch):
    monkeypatch.delenv(WR.MODE_ENV, raising=False)
    f, seen, lg = _wrapper(now=SAT, raise_in_db=True)           # db unreadable -> fail closed via RetrainFailed
    with pytest.raises(WR.RetrainFailed):
        f()
    assert seen["train"] == []


def test_the_scheduler_registration_is_unchanged():
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")
    assert '"weekly_retrain", _weekly_retrain,\n            interval_s=3600, timeout_s=retrain_timeout_s,' in src


def test_other_retrain_paths_are_not_touched():
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")
    assert "def _coverage_maintenance_job" in src and "def _startup_train" in src and "/api/v3/train" in src
