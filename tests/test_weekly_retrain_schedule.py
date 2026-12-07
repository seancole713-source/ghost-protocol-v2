"""The weekly retrain could never fire.

Found 2026-09-03 while looking for a way to trigger a retrain.

core/scheduler.register() sets `next_run_at = time.time() + interval_s` and
that field is in-memory only — nothing persists it across process restarts. So
registering weekly_retrain at interval_s=604800 pushed its next run seven days
out on EVERY container start. Railway redeploys this service on every merge and
every env change; it went out eight times on 2026-09-03 alone. A job needing
seven uninterrupted days therefore never ran, and models only ever refreshed
when someone POSTed /api/v3/train by hand.

The job already had the right mechanism for cadence: it checks
last_weekly_retrain_ts in ghost_state against WEEKLY_RETRAIN_MIN_INTERVAL_SEC
(default 604800). That IS durable across restarts. The scheduler interval only
needs to be short enough to ask the question — so poll hourly and let the DB
gate decide.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import core.scheduler as sched


ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------- the scheduler premise --

def test_register_resets_the_next_run_to_a_full_interval(monkeypatch):
    """The behaviour that made a 7-day interval unreachable.

    Not a bug in the scheduler — it is why a long interval cannot be used as a
    cadence on a frequently-redeployed service.
    """
    sched._tasks.pop("probe", None)
    sched.register("probe", lambda: None, interval_s=604800)
    task = sched._tasks["probe"]

    import time
    assert task.next_run_at - time.time() > 604000, (
        "register no longer defers by a full interval — if it now persists or "
        "runs immediately, the weekly_retrain fix below can be revisited"
    )
    sched._tasks.pop("probe", None)


async def _probe_deadlines(boot):
    """Run in a fresh interpreter with a synthetic clock and one harmless job."""
    now = boot
    sched.time = SimpleNamespace(time=lambda: now)
    ran = asyncio.Event()

    async def job():
        ran.set()

    sched.register("weekly_retrain", job, interval_s=3600)
    task = sched._tasks["weekly_retrain"]
    registered = task.next_run_at
    now += 3607  # The dispatch tick arrives seven seconds after the deadline.
    sched.start()
    try:
        await asyncio.wait_for(ran.wait(), timeout=2)
    finally:
        sched.stop()
        await sched.wait_stopped()
    return registered, task.next_run_at


def test_next_run_at_is_not_persisted(tmp_path):
    """Nothing writes next_run_at anywhere durable, so a restart always
    restarts the clock. That is the whole reason a 7-day interval was
    unreachable, so if the scheduler ever gains persistence this analysis
    should be revisited."""
    src = (ROOT / "core" / "scheduler.py").read_text(encoding="utf-8")

    for token in ("ghost_state", "INSERT INTO", "pickle", "json.dump", "shelve"):
        assert token not in src, f"scheduler now persists state via {token}"

    # Reuse the job name and working directory. Only the process and clock
    # change, so persisted state would be available to the second registration.
    probe = (
        "import asyncio, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from tests.test_weekly_retrain_schedule import _probe_deadlines\n"
        "print(*asyncio.run(_probe_deadlines(int(sys.argv[2]))))"
    )
    for boot in (10_000, 30_000):
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", "-S", "-c", probe, str(ROOT), str(boot)],
            cwd=tmp_path, env={}, text=True, timeout=10,
        )
        registered, dispatched = map(float, output.split())
        assert registered == boot + 3600
        assert dispatched == boot + 3607 + 3600


# ------------------------------------------------------ the registration --

def test_weekly_retrain_polls_often_enough_to_actually_fire():
    """Regression: registered at 604800 it could never run on a service that
    redeploys more than weekly."""
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")

    match = re.search(
        r'scheduler\.register\(\s*\n?\s*"weekly_retrain",\s*_weekly_retrain,\s*\n?'
        r'\s*interval_s=(\d+)',
        src,
    )
    assert match, "weekly_retrain registration not found in the expected form"

    interval = int(match.group(1))
    assert interval <= 86400, (
        f"weekly_retrain polls every {interval}s; next_run_at resets on every "
        f"restart, so an interval longer than the deploy cadence means it "
        f"never fires"
    )


def test_weekly_retrain_carries_a_timeout_for_full_fleet_runs():
    """A five-year full-fleet run exceeded three hours (PR #169). The default
    task timeout would mark it failed while the shielded work kept going."""
    src = (ROOT / "wolf_app.py").read_text(encoding="utf-8")

    match = re.search(
        r'"weekly_retrain", _weekly_retrain,\s*\n?\s*interval_s=\d+,\s*'
        r'timeout_s=(\w+)',
        src,
    )
    assert match, "weekly_retrain must register an explicit timeout_s"
    assert match.group(1) != "None"


def test_cadence_is_still_enforced_by_the_durable_db_gate():
    """Polling hourly must not mean retraining hourly — the ghost_state
    timestamp check is what keeps it weekly, and it survives restarts."""
    # A12-08: the gate moved verbatim into core/weekly_retrain.py; the state key stays in wolf_app.py.
    src = (ROOT / "core" / "weekly_retrain.py").read_text(encoding="utf-8")
    assert "last_weekly_retrain_ts" in (ROOT / "wolf_app.py").read_text(encoding="utf-8")

    assert "WEEKLY_RETRAIN_MIN_INTERVAL_SEC" in src
    assert 'if last_ts and (now_ts - last_ts) < min_interval_s:' in src, (
        "the durable cadence gate is gone — with an hourly poll and no DB "
        "check this would retrain every hour"
    )
