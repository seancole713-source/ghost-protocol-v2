"""A12-08 guard: (1) a pass admitted at 11:59:59 Sunday cannot enter the trainer after noon / on Monday
(final fresh ET check after selection and a CONFIRMED claim, nothing blocking after it); (2) direction-model
counts are exact (1/4, 3/4 partial; 0/raise failed; all complete); (3) an unknown inventory, unreadable
cooldown or unconfirmed claim fails closed before training; (4) the claim is one atomic compare-and-set on the
existing ghost_state table, proven on a disposable unix-socket PostgreSQL with two connections.
Local fakes only: no trainer, provider, network, order path or production state."""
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

from core import weekly_retrain as WR

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[1]
MIN = 604800


def ts(y, mo, d, h=0, mi=0, s=0, fold=0):
    return int(datetime(y, mo, d, h, mi, s, fold=fold, tzinfo=ET).timestamp())


SUN_1159 = ts(2026, 12, 13, 11, 59, 59)
SUN_1200 = ts(2026, 12, 13, 12, 0, 0)
SAT = ts(2026, 12, 12, 10, 0)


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
    """Dependencies over a mutable fake clock; every call is recorded in order."""
    def __init__(self, *, now, last=0, syms=(("A", "stock"), ("B", "stock")), ratio=1.0, ok=True,
                 select_cost=0, claim_cost=0, read_cost=0, train_cost=0, models=None, claim=None,
                 read=None, release_fails=False):
        self.t = [now]
        self.last, self.events, self.trained = last, [], []
        self.log = Log(self.events)
        self.syms, self.ratio, self.ok = list(syms), ratio, ok
        self.costs = dict(select=select_cost, claim=claim_cost, read=read_cost, train=train_cost)
        self.models, self.claim_fn, self.read_fn, self.release_fails = models, claim, read, release_fails
        self.released, self.lock = [], threading.Lock()

    def deps(self, env=None):
        r = self

        def clock():
            r.events.append("clock")
            return r.t[0]

        def read():
            r.events.append("read")
            r.t[0] += r.costs["read"]
            if r.read_fn:
                return r.read_fn()
            return r.last

        def models():
            r.events.append("select")
            r.t[0] += r.costs["select"]
            if r.models:
                return r.models()
            return list(r.syms)

        def claim(now, last, mi):
            r.events.append("claim")
            r.t[0] += r.costs["claim"]
            if r.claim_fn:
                return r.claim_fn(now, last, mi)
            if r.last > now - mi:
                return False
            r.last = now
            return True

        def release(now, last):
            r.events.append("release")
            if r.release_fails:
                raise OSError("db")
            if r.last == now:
                r.last = last
                r.released.append((now, last))
                return True                   # matching row restored (and committed)
            return False

        def train(s):
            r.events.append("train")
            r.trained.append(list(s))
            r.t[0] += r.costs["train"]
            return None, r.ratio, r.ok

        def purge():
            r.events.append("purge")
            return "p"
        return WR.Deps(lock=r.lock, read_last_ts=read, claim=claim, models_needing=models, train=train,
                       purge=purge, log=r.log, env=env if env is not None else {}, release=release, clock=clock)

    def run(self, now=None):
        return WR.run(self.deps(), self.t[0] if now is None else now)


# ================================ 1. final fresh admission check ======================

def test_baseline_defect_a_poll_admitted_at_1159_reaches_the_trainer_after_noon_only_if_unchecked():
    """Negative control for the fix: the same slow selection WITHOUT crossing noon trains normally."""
    r = Rig(now=SUN_1159 - 120, select_cost=2)                       # 11:57:59 -> 11:58:01 at dispatch
    assert r.run()["status"] == "complete" and len(r.trained) == 1


def test_a_slow_selection_that_crosses_noon_never_enters_the_trainer_and_gives_the_slot_back():
    r = Rig(now=SUN_1159, last=ts(2026, 12, 1), select_cost=2)      # 11:59:59 poll, selection ends 12:00:01
    out = r.run()
    assert out == {"status": "outside_window_at_dispatch", "mode": "window", "claim_released": True}
    assert r.trained == [] and "train" not in r.events and "purge" not in r.events
    assert r.last == ts(2026, 12, 1)                                  # the week's slot was restored, not burned
    assert "window closed during selection" in r.log.text()
    nxt = Rig(now=ts(2026, 12, 19, 8, 0), last=r.last)               # next Saturday still trains
    assert nxt.run()["status"] == "complete"


@pytest.mark.parametrize("which", ["read_cost", "select_cost", "claim_cost"])
def test_any_slow_step_before_the_final_check_is_covered(which):
    r = Rig(now=SUN_1159, **{which: 2})
    assert r.run()["status"] == "outside_window_at_dispatch" and r.trained == []


@pytest.mark.parametrize("cost,want", [(0, "complete"), (0.9, "complete"), (1, "outside_window_at_dispatch")])
def test_the_noon_second_is_exact(cost, want):
    r = Rig(now=SUN_1159, select_cost=cost)
    assert r.run()["status"] == want and len(r.trained) == (1 if want == "complete" else 0)


def test_a_late_job_start_after_a_monday_resume_cannot_train():
    """Poll admitted on Sunday, but the worker only reaches the final check on Monday morning."""
    for monday in (ts(2026, 12, 14, 0, 0), ts(2026, 12, 14, 4, 0), ts(2026, 12, 14, 9, 31)):
        r = Rig(now=SUN_1159, select_cost=monday - SUN_1159)
        assert r.run()["status"] == "outside_window_at_dispatch" and r.trained == []


def test_the_window_boundary_holds_across_both_dst_changes():
    # Sunday 2026-03-08 (spring forward) and Sunday 2026-11-01 (fall back) at 11:59:59 wall clock
    for sun in (ts(2026, 3, 8, 11, 59, 59), ts(2026, 11, 1, 11, 59, 59)):
        assert Rig(now=sun, select_cost=0).run()["status"] == "complete"
        assert Rig(now=sun, select_cost=1).run()["status"] == "outside_window_at_dispatch"
    # the repeated 01:30 fold on 2026-11-01 is inside the window either way
    for fold in (0, 1):
        assert Rig(now=ts(2026, 11, 1, 1, 30, fold=fold)).run()["status"] == "complete"


def test_nothing_runs_between_the_final_clock_read_and_the_trainer():
    r = Rig(now=SAT, select_cost=1, claim_cost=1)
    assert r.run()["status"] == "complete"
    ev = r.events
    i = ev.index("train")
    assert ev[i - 1] == "clock"                                       # no log, db, release or any call in between
    assert ev.index("claim") < i - 1 and ev.index("select") < ev.index("claim")
    assert ev.count("clock") == 1                                     # one fresh read, immediately before training


def test_the_order_is_state_then_inventory_then_confirmed_claim_then_fresh_check_then_train():
    r = Rig(now=SAT)
    r.run()
    assert [e for e in r.events if e in ("read", "select", "claim", "clock", "train")] == [
        "read", "select", "claim", "clock", "train"]


def test_an_admitted_pass_is_not_cancelled_and_may_finish_after_the_window():
    r = Rig(now=SUN_1159 - 3600, train_cost=6 * 3600)                # starts Sunday 10:59, runs 6 h past noon
    out = r.run()
    assert out["status"] == "complete" and r.t[0] > SUN_1200 + 3600 and len(r.trained) == 1
    assert "outside_window" not in r.log.text()


def test_a_failed_release_is_reported_and_the_slot_stays_used_conservatively():
    r = Rig(now=SUN_1159, select_cost=2, last=ts(2026, 12, 1), release_fails=True)
    out = r.run()
    assert out["status"] == "outside_window_at_dispatch" and out["claim_released"] is False
    assert r.last == SUN_1159 and r.trained == []


def test_off_flipped_during_selection_also_refuses_at_dispatch():
    r = Rig(now=SAT, select_cost=0)
    env = {}
    d = r.deps(env)
    orig = d.models_needing
    d.models_needing = lambda: (env.__setitem__(WR.MODE_ENV, "off"), orig())[1]
    assert WR.run(d, SAT)["status"] == "outside_window_at_dispatch" and r.trained == []


# ================================ 2. exact direction-model counts ========================

@pytest.mark.parametrize("symbols,passed,want", [
    (2, 1, "partial"), (2, 2, "partial"), (2, 3, "partial"),         # 3/4 used to be reported complete
    (2, 4, "complete"), (2, 0, "failed"),
    (1, 1, "partial"), (1, 2, "complete"), (3, 5, "partial"), (3, 6, "complete"), (4, 7, "partial"),
])
def test_status_follows_the_actual_direction_model_count(symbols, passed, want):
    syms = [(f"S{i}", "stock") for i in range(symbols)]
    attempted = 2 * symbols
    r = Rig(now=SAT, syms=syms, ratio=passed / attempted, ok=passed > 0)
    if want == "failed":
        with pytest.raises(WR.RetrainFailed):
            r.run()
        assert f"FAILED: 0/{attempted} direction models trained" in r.log.text()
    else:
        out = r.run()
        assert (out["status"], out["models_trained"], out["models_attempted"]) == (want, passed, attempted)
        assert f"{passed}/{attempted} direction models trained" in r.log.text()
        assert ("complete" in r.log.text().lower()) == (want == "complete")


def test_the_count_is_recovered_exactly_for_every_possible_pass_count():
    for n in range(1, 121):
        for passed in range(0, 2 * n + 1):
            assert WR.models_trained(passed / (2 * n), 2 * n) == passed


@pytest.mark.parametrize("bad", [None, "x", float("nan"), -0.1, 1.2, True, 0.3333])
def test_an_impossible_or_uncertain_ratio_is_a_failure_not_a_guess(bad):
    attempted = 4
    assert WR.models_trained(bad, attempted) is None
    r = Rig(now=SAT, syms=[("A", "stock"), ("B", "stock")], ratio=bad, ok=True)
    with pytest.raises(WR.RetrainFailed):
        r.run()
    assert "complete" not in r.log.text().lower()


def test_a_raising_trainer_and_a_not_ok_result_are_failures_and_purge_still_runs():
    r = Rig(now=SAT)
    d = r.deps()
    d.train = lambda s: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(WR.RetrainFailed):
        WR.run(d, SAT)
    assert "FAILED: 0/4 direction models trained" in r.log.text() and "purge" in r.events
    r2 = Rig(now=SAT, ratio=0.5, ok=False)
    with pytest.raises(WR.RetrainFailed):
        r2.run()


def test_the_trainer_output_api_and_threshold_are_untouched():
    src = (ROOT / "core" / "signal_engine.py").read_text(encoding="utf-8")
    assert "return None, total_passed / max(len(symbols_and_types) * 2, 1), total_passed > 0" in src
    assert "direction-models passed" in src and WR.MODELS_PER_SYMBOL == 2


# ================================ 3. unknown state fails closed ===========================

def test_an_inventory_failure_is_not_reported_as_nothing_due_and_does_not_claim_or_train():
    r = Rig(now=SAT, models=lambda: (_ for _ in ()).throw(RuntimeError("watchlist down")))
    with pytest.raises(WR.RetrainFailed, match="inventory_failed"):
        r.run()
    assert "claim" not in r.events and r.trained == [] and r.last == 0     # the week's slot is not burned
    assert "model inventory failed" in r.log.text() and "every watchlist symbol" not in r.log.text()


def test_control_a_genuinely_empty_inventory_is_nothing_due_and_still_claims():
    r = Rig(now=SAT, syms=())
    assert r.run()["status"] == "nothing_due" and r.last == SAT and r.trained == []


def test_an_unreadable_cooldown_fails_closed_without_claiming():
    r = Rig(now=SAT, read=lambda: (_ for _ in ()).throw(OSError("db")))
    with pytest.raises(WR.RetrainFailed, match="state_unreadable"):
        r.run()
    assert "claim" not in r.events and r.trained == []


@pytest.mark.parametrize("claim", [lambda n, l, m: (_ for _ in ()).throw(OSError("commit failed")),
                                   lambda n, l, m: None, lambda n, l, m: 0])
def test_a_failed_or_unconfirmed_claim_never_reaches_the_trainer(claim):
    r = Rig(now=SAT, claim=claim)
    try:
        out = r.run()
        assert out["status"] == "claim_lost"
    except WR.RetrainFailed as exc:
        assert "claim_uncertain" in str(exc)
    assert r.trained == [] and "clock" not in r.events


def test_control_a_confirmed_claim_trains():
    r = Rig(now=SAT, claim=lambda n, l, m: True)
    assert r.run()["status"] == "complete"


def test_the_cooldown_boundary_matches_the_compare_and_set_rule():
    now = SAT
    for last, runs in ((now - MIN - 1, True), (now - MIN, True), (now - MIN + 1, False), (0, True)):
        r = Rig(now=now, last=last)
        out = r.run()
        assert (out["status"] == "complete") is runs, last


# ================================ 4. wiring in wolf_app ==================================

def test_wolf_app_inventory_strict_raises_while_the_lenient_form_keeps_its_old_contract(monkeypatch):
    import wolf_app
    monkeypatch.setattr(wolf_app, "_build_train_symbol_list", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        wolf_app._models_needing_retrain_strict()
    assert wolf_app._models_needing_retrain() == []                    # coverage maintenance etc. unchanged


def test_the_weekly_wrapper_uses_the_strict_inventory_and_the_atomic_claim():
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")
    a = src.index("def _weekly_retrain")
    body = src[a:src.index("# POLL hourly; the CADENCE", a)]
    assert "models_needing=_models_needing_retrain_strict" in body
    assert "_wr.cas_claim(" in body and "_wr.release_claim(db_conn" in body and "clock=time.time" in body
    assert "INSERT INTO ghost_state" not in body                       # the SQL lives, once, in the tested module


# ================================ 5. cross-replica atomicity ============================

def test_two_replicas_sharing_a_compare_and_set_state_train_once():
    shared = {"last": 0}
    guard, barrier = threading.Lock(), threading.Barrier(2)
    trained = []

    def mk():
        r = Rig(now=SAT)
        d = r.deps()

        def read():
            v = shared["last"]
            barrier.wait(5)                                           # both replicas see "never ran"
            return v

        def claim(now, last, mi):
            with guard:                                               # the atomic statement
                if shared["last"] > now - mi:
                    return False
                shared["last"] = now
                return True
        d.read_last_ts, d.claim = read, claim
        d.train = lambda s: (trained.append(1) or (None, 1.0, True))
        d.lock = threading.Lock()
        return d
    out = []
    th = [threading.Thread(target=lambda: out.append(WR.run(mk(), SAT)["status"])) for _ in range(2)]
    [t.start() for t in th]
    [t.join(10) for t in th]
    assert sorted(out) == ["claim_lost", "complete"] and len(trained) == 1


psycopg2 = pytest.importorskip("psycopg2")
PORT = 54331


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
    root = tempfile.mkdtemp(prefix="rtg", dir="/tmp")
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
        c = psycopg2.connect(host=root, port=PORT, dbname="postgres", user="rt", connect_timeout=5,
                             options="-c statement_timeout=15000 -c lock_timeout=15000")
        return c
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


def _claim(connect, now, mi=MIN, commit=True):
    c = connect()
    ok = WR.cas_claim(c.cursor(), now, mi)
    if commit:
        c.commit()
        c.close()
        return ok
    return ok, c


def _val(connect):
    c = connect()
    cur = c.cursor()
    cur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_retrain_ts'")
    row = cur.fetchone()
    c.close()
    return row[0] if row else None


def test_pg_first_claim_inserts_and_a_second_inside_the_week_is_refused(db):
    assert _claim(db, SAT) is True and _val(db) == str(SAT)
    assert _claim(db, SAT + 3600) is False and _val(db) == str(SAT)


def test_pg_two_connections_racing_exactly_one_wins_including_the_uncommitted_loser_wait(db):
    ok_a, ca = _claim(db, SAT, commit=False)                          # A holds the row lock, uncommitted
    assert ok_a is True
    box = {}

    def b():
        box["ok"] = _claim(db, SAT + 5)                               # B blocks on the row, then re-evaluates
    t = threading.Thread(target=b)
    t.start()
    t.join(1.0)
    assert t.is_alive(), "B should be waiting on A's row lock"
    ca.commit()
    ca.close()
    t.join(15)
    assert not t.is_alive() and box["ok"] is False and _val(db) == str(SAT)


def test_pg_many_concurrent_claimers_yield_one_winner(db):
    results, barrier = [], threading.Barrier(6)

    def go(i):
        barrier.wait(10)
        results.append(_claim(db, SAT + i))
    th = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in th]
    [t.join(20) for t in th]
    assert results.count(True) == 1 and len(results) == 6


def test_pg_boundary_matches_the_cooldown_rule_and_junk_values_do_not_block(db):
    for last, want in ((SAT - MIN - 1, True), (SAT - MIN, True), (SAT - MIN + 1, False)):
        c = db()
        c.cursor().execute("DELETE FROM ghost_state")
        c.cursor().execute("INSERT INTO ghost_state VALUES ('last_weekly_retrain_ts', %s)", (str(last),))
        c.commit()
        c.close()
        assert _claim(db, SAT) is want, last
    for junk in ("", "abc", "-5", "1e9", None):
        c = db()
        c.cursor().execute("DELETE FROM ghost_state")
        c.cursor().execute("INSERT INTO ghost_state VALUES ('last_weekly_retrain_ts', %s)", (junk,))
        c.commit()
        c.close()
        assert _claim(db, SAT) is True, junk


def test_pg_release_restores_only_our_own_claim_and_other_keys_are_untouched(db):
    c = db()
    c.cursor().execute("INSERT INTO ghost_state VALUES ('other_key','keep'), ('last_weekly_retrain_ts','5')")
    c.commit()
    c.close()
    assert _claim(db, SAT) is True
    c = db()
    assert WR.cas_release(c.cursor(), SAT, 5) is True
    c.commit()
    c.close()
    assert _val(db) == "5"
    c = db()
    assert WR.cas_release(c.cursor(), SAT, 5) is False                # no longer ours: nothing changes
    c.commit()
    c.close()
    c = db()
    cur = c.cursor()
    cur.execute("SELECT val FROM ghost_state WHERE key='other_key'")
    assert cur.fetchone()[0] == "keep"
    c.close()


def test_pg_the_whole_job_across_two_replica_runs_trains_once(db):
    """The real SQL behind run(): two Deps on separate connections, one trainer call in total."""
    trained, outs = [], []
    barrier = threading.Barrier(2)

    def replica():
        r = Rig(now=SAT)
        d = r.deps()

        def read():
            c = db()
            cur = c.cursor()
            cur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_retrain_ts'")
            row = cur.fetchone()
            c.close()
            barrier.wait(10)
            return int(row[0]) if row else 0

        def claim(now, last, mi):
            c = db()
            try:
                ok = WR.cas_claim(c.cursor(), now, mi)
                c.commit()
                return ok
            finally:
                c.close()
        d.read_last_ts, d.claim, d.lock = read, claim, threading.Lock()
        d.train = lambda s: (trained.append(1) or (None, 1.0, True))
        outs.append(WR.run(d, SAT)["status"])
    th = [threading.Thread(target=replica) for _ in range(2)]
    [t.start() for t in th]
    [t.join(30) for t in th]
    assert sorted(outs) == ["claim_lost", "complete"] and len(trained) == 1
