"""Scheduler timeout behavior for non-cancellable synchronous workers."""
import asyncio
import threading
import time

from core import scheduler
from core.scheduler import Task, _run_task


def test_sync_timeout_blocks_overlap_until_worker_really_finishes():
    def slow_job():
        time.sleep(0.05)

    task = Task(name="slow", fn=slow_job, interval_s=1, timeout_s=0.01)

    async def exercise():
        runner = asyncio.create_task(_run_task(task))
        await asyncio.sleep(0.02)
        assert task.running is True
        await runner

    asyncio.run(exercise())
    assert task.running is False
    assert task.timeout_count == 1
    assert task.run_count == 1


def test_register_delays_first_run_by_default(monkeypatch):
    now = time.time()
    monkeypatch.setattr(scheduler.time, "time", lambda: now)
    monkeypatch.setattr(scheduler, "_tasks", {})

    scheduler.register("delayed", lambda: None, interval_s=300)

    assert scheduler._tasks["delayed"].next_run_at == now + 300


def test_register_accepts_controlled_initial_delay(monkeypatch):
    now = time.time()
    monkeypatch.setattr(scheduler.time, "time", lambda: now)
    monkeypatch.setattr(scheduler, "_tasks", {})

    scheduler.register("early", lambda: None, interval_s=300, initial_delay_s=45)

    assert scheduler._tasks["early"].next_run_at == now + 45


def test_aligned_tasks_land_on_wall_clock_boundaries():
    """2026-10-09: the 5-min edge tick ran at :x4:20/:x9:20 (deploy phase), so the 09:45 ET radar
    window's first tick came at 09:49:20. Aligned, it lands at :x0:05/:x5:05 whatever the deploy time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from core import scheduler as S
    et = ZoneInfo("America/New_York")
    t = datetime(2026, 10, 9, 9, 44, 20, tzinfo=et).timestamp()
    nxt = S._next_aligned(t, 300, 5)
    assert datetime.fromtimestamp(nxt, tz=et).strftime("%H:%M:%S") == "09:45:05"
    assert S._next_aligned(nxt, 300, 5) - nxt == 300                      # strictly after a boundary
    task = S.Task(name="x", fn=lambda: None, interval_s=300, align_s=300, offset_s=5)
    assert datetime.fromtimestamp(S._next_due(task, t), tz=et).strftime("%H:%M:%S") == "09:45:05"
    plain = S.Task(name="y", fn=lambda: None, interval_s=300)
    assert S._next_due(plain, t) == t + 300                                 # unaligned tasks unchanged


def test_register_aligns_the_first_run(monkeypatch):
    from core import scheduler as S
    monkeypatch.setattr(S, "_tasks", {})
    monkeypatch.setattr(S.time, "time", lambda: 1_000_000_123.0)
    S.register("al", lambda: None, interval_s=300, initial_delay_s=60, align_s=300, offset_s=5)
    first = S._tasks["al"].next_run_at
    assert first >= 1_000_000_183.0 and (first - 5) % 300 == 0


def test_the_edge_tick_is_registered_on_the_clock():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "wolf_app.py").read_text()
    block = src[src.index("scheduler.register(\n            \"edge_shadow\""):][:800]
    assert "align_s=300" in block and "offset_s=5" in block


def test_stop_before_queued_runner_starts(monkeypatch):
    monkeypatch.setattr(scheduler, "_tasks", {})
    monkeypatch.setattr(scheduler, "_dispatch_gate", None)
    calls = []

    async def exercise():
        scheduler.register("queued", lambda: calls.append(1), 3600, initial_delay_s=0)
        scheduler.start()
        # The dispatcher has enqueued the runner; its first turn is still pending.
        await asyncio.sleep(0)
        assert len(scheduler._dispatched) == 1
        scheduler.stop()
        await scheduler.wait_stopped()

    asyncio.run(exercise())
    assert calls == []


def test_job_stays_due_if_leadership_changes_before_its_first_turn(monkeypatch):
    monkeypatch.setattr(scheduler, "_tasks", {})
    leader = True
    monkeypatch.setattr(scheduler, "_dispatch_gate", lambda: leader)
    real_sleep = asyncio.sleep

    async def exercise():
        nonlocal leader
        ticks = asyncio.Queue()
        ran = asyncio.Event()

        async def next_tick(_delay):
            await ticks.get()

        async def job():
            ran.set()

        monkeypatch.setattr(scheduler.asyncio, "sleep", next_tick)
        scheduler.register("due", job, 3600, initial_delay_s=0)
        task = scheduler._tasks["due"]
        due = task.next_run_at
        scheduler.start()
        try:
            await real_sleep(0)
            queued, = scheduler._dispatched
            leader = False
            await queued
            assert not ran.is_set()
            assert task.next_run_at == due
            leader = True
            ticks.put_nowait(None)
            await asyncio.wait_for(ran.wait(), 5)
        finally:
            scheduler.stop()
            await scheduler.wait_stopped()
        assert task.run_count == 1
        assert task.next_run_at > due

    asyncio.run(exercise())


def test_drain_survives_cancelled_waiter_and_wrapper(monkeypatch):
    monkeypatch.setattr(scheduler, "_tasks", {})
    monkeypatch.setattr(scheduler, "_dispatch_gate", None)
    finish = threading.Event()
    effects = []

    async def exercise():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def held_writer():
            loop.call_soon_threadsafe(started.set)
            assert finish.wait(5)
            effects.append("finished")

        scheduler.register("held", held_writer, 3600, timeout_s=0, initial_delay_s=0)
        scheduler.start()
        try:
            await asyncio.wait_for(started.wait(), 5)
            scheduler.stop()
            runner, = scheduler._dispatched
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            assert scheduler._tasks["held"].running
            interrupted = asyncio.create_task(scheduler.wait_stopped())
            await asyncio.sleep(0)
            assert not interrupted.done()
            interrupted.cancel()
            await asyncio.gather(interrupted, return_exceptions=True)
            retry = asyncio.create_task(scheduler.wait_stopped())
            await asyncio.sleep(0)
            assert not retry.done()
            assert effects == []
        finally:
            finish.set()
            scheduler.stop()
            await asyncio.wait_for(scheduler.wait_stopped(), 5)
        await retry
        assert not scheduler._tasks["held"].running

    asyncio.run(exercise())
    assert effects == ["finished"]
