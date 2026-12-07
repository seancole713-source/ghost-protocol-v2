"""
core/scheduler.py - Single background task runner for Ghost Protocol v2.
One scheduler. All tasks registered here. No duplicates.

P2-2 (audit): per-task timeout via asyncio.wait_for prevents one slow task
from stalling all background jobs.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

LOGGER = logging.getLogger("ghost.scheduler")

@dataclass
class Task:
    name: str
    fn: Callable
    interval_s: int
    last_run: float = 0.0
    run_count: int = 0
    error_count: int = 0
    timeout_count: int = 0
    last_error: str = ""
    # P2-2: per-task timeout (env-tunable, default 120s)
    timeout_s: Optional[float] = None
    # PR #77: overlap guard — prevents scheduler from starting a new
    # instance while the previous one is still running.
    running: bool = field(default=False, init=False)
    skipped_overlap_count: int = field(default=0, init=False)
    next_run_at: float = field(default=0.0, init=False)
    # U04/U05: failures (errors + timeouts) since the last clean run, so health
    # can see a job that is failing NOW, not just a lifetime ratio.
    consecutive_failures: int = field(default=0, init=False)
    # Wall-clock alignment: when set, runs land on multiples of align_s (epoch seconds) plus
    # offset_s instead of drifting with the deploy time. 2026-10-09: the 5-min edge tick ran
    # at :x4:20/:x9:20, so the 09:45 ET radar window's first tick came at 09:49:20.
    align_s: Optional[int] = None
    offset_s: float = 0.0


def _next_aligned(t: float, align_s: int, offset_s: float) -> float:
    """The first wall-clock boundary (k * align_s + offset_s) strictly after t."""
    k = (t - offset_s) // align_s + 1
    return k * align_s + offset_s


def _next_due(task: "Task", now: float) -> float:
    if task.align_s:
        return _next_aligned(now, task.align_s, task.offset_s)
    return now + task.interval_s

_tasks: Dict[str, Task] = {}
_running = False
_dispatcher: Optional[asyncio.Task] = None
_dispatched: set[asyncio.Task] = set()
_workers: set[asyncio.Future] = set()
# Per-tick dispatch gate (leader election): when it returns False the loop keeps
# ticking but starts no task. None = always dispatch.
_dispatch_gate: Optional[Callable[[], bool]] = None
_last_tick_ts: float = 0.0
_gate_closed_ticks = 0


def set_dispatch_gate(gate: Optional[Callable[[], bool]]) -> None:
    """Install a cheap, non-blocking predicate consulted before every dispatch."""
    global _dispatch_gate
    _dispatch_gate = gate


def _gate_open() -> bool:
    gate = _dispatch_gate
    if gate is None:
        return True
    try:
        return bool(gate())
    except Exception as exc:  # fail closed: an unknown state starts no jobs
        LOGGER.warning("Scheduler dispatch gate errored: %s", str(exc)[:120])
        return False


def heartbeat() -> dict:
    """In-memory liveness for the public health probe (no I/O)."""
    now = time.time()
    return {
        "running": _running,
        "tasks": len(_tasks),
        "last_tick_ago_s": int(now - _last_tick_ts) if _last_tick_ts else None,
        "dispatching": _gate_open() if _running else False,
    }

# P2-2: default task timeout
_DEFAULT_TASK_TIMEOUT_S = float(
    __import__("os").getenv("SCHEDULER_TASK_TIMEOUT_S", "120")
)


def register(
    name: str,
    fn: Callable,
    interval_s: int,
    timeout_s: Optional[float] = None,
    initial_delay_s: Optional[float] = None,
    align_s: Optional[int] = None,
    offset_s: float = 0.0,
):
    """Register a task without launching the entire fleet simultaneously. With align_s, the
    task runs on wall-clock boundaries (first one after the initial delay), not now + interval."""
    task = Task(
        name=name, fn=fn, interval_s=interval_s,
        timeout_s=timeout_s if timeout_s is not None else _DEFAULT_TASK_TIMEOUT_S,
        align_s=align_s, offset_s=offset_s,
    )
    delay = interval_s if initial_delay_s is None else max(0.0, float(initial_delay_s))
    now = time.time()
    task.next_run_at = _next_aligned(now + delay - 1e-6, align_s, offset_s) if align_s else now + delay
    _tasks[name] = task
    LOGGER.info(
        "Task registered: %s every %ss timeout=%ss initial_delay=%ss",
        name, interval_s, task.timeout_s, round(delay, 1),
    )

def start():
    """Start the scheduler loop in a background asyncio task."""
    global _running, _dispatcher
    if _running:
        LOGGER.warning("Scheduler already running")
        return
    _running = True
    _dispatcher = asyncio.create_task(_loop())
    LOGGER.info(f"Scheduler started with {len(_tasks)} tasks")

async def _loop():
    """Main scheduler loop. Checks tasks every 10s."""
    global _last_tick_ts, _gate_closed_ticks
    while _running:
        now = time.time()
        _last_tick_ts = now
        if not _gate_open():
            # Not the leader (lock lost / never held): start nothing this tick.
            # Due tasks stay due and run once leadership returns.
            _gate_closed_ticks += 1
            if _gate_closed_ticks == 1 or _gate_closed_ticks % 60 == 0:
                LOGGER.warning("Scheduler paused: dispatch gate closed (not leader)")
            await asyncio.sleep(10)
            continue
        _gate_closed_ticks = 0
        for task in list(_tasks.values()):
            if now >= task.next_run_at:
                if task.running:
                    task.skipped_overlap_count += 1
                    # U05: an overlap means the previous run is still going
                    # past its interval (often a hung sync job whose thread
                    # cannot be cancelled). Visible at WARNING, rate-limited
                    # to the first skip and every 10th after it.
                    _log = (
                        LOGGER.warning
                        if task.skipped_overlap_count == 1 or task.skipped_overlap_count % 10 == 0
                        else LOGGER.debug
                    )
                    _log(
                        "Task %s skipped: previous run still in progress (overlap #%s, running %ss)",
                        task.name, task.skipped_overlap_count,
                        int(now - task.last_run) if task.last_run else None,
                    )
                    continue
                runner = asyncio.create_task(_run_if_open(task, now))
                _dispatched.add(runner)
                runner.add_done_callback(_dispatched.discard)
        await asyncio.sleep(10)

async def _run_if_open(task: Task, tick_time: float):
    # Shutdown or loss of leadership can precede a queued runner's first turn.
    if _running and _gate_open():
        task.next_run_at = _next_due(task, tick_time)
        await _run_task(task)

async def _run_task(task: Task):
    """Run a single task with timeout, catch errors, update metadata."""
    task.running = True
    is_async = asyncio.iscoroutinefunction(task.fn)
    executor_future = None
    try:
        task.last_run = time.time()
        if is_async:
            coro = task.fn()
        else:
            executor_future = asyncio.get_running_loop().run_in_executor(None, task.fn)
            # Cancelling an asyncio wrapper cannot stop a running thread.
            # Keep the underlying future observable through shutdown.
            _workers.add(executor_future)
            executor_future.add_done_callback(_workers.discard)
            coro = asyncio.shield(executor_future)
        timeout = task.timeout_s if task.timeout_s and task.timeout_s > 0 else None
        if timeout:
            # A thread-pool future cannot be cancelled once the function has
            # started. Shield it so a timeout remains an alert, while keeping
            # task.running true until the real worker exits. Otherwise the next
            # scheduler tick can overlap a still-running database writer.
            await asyncio.wait_for(coro, timeout=timeout)
        else:
            await coro
        task.run_count += 1
        task.consecutive_failures = 0
        LOGGER.debug(f"Task {task.name} completed (run #{task.run_count})")
    except asyncio.TimeoutError:
        task.timeout_count += 1
        task.consecutive_failures += 1
        task.last_error = f"timeout after {task.timeout_s}s"
        LOGGER.error(f"Task {task.name} TIMEOUT after {task.timeout_s}s (timeout #{task.timeout_count})")
        if executor_future is not None:
            try:
                await asyncio.shield(executor_future)
                task.run_count += 1
                LOGGER.warning(
                    "Task %s completed after timeout; overlap remained blocked",
                    task.name,
                )
            except Exception as exc:
                task.error_count += 1
                task.last_error = str(exc)[:200]
                LOGGER.error("Task %s failed after timeout: %s", task.name, exc)
    except Exception as e:
        task.error_count += 1
        task.consecutive_failures += 1
        task.last_error = str(e)[:200]
        LOGGER.error(f"Task {task.name} failed: {e}")
    finally:
        if executor_future is not None and not executor_future.done():
            # The wrapper was cancelled while its thread kept running.
            def worker_finished(future):
                task.running = False
                if not future.cancelled() and (error := future.exception()) is not None:
                    task.error_count += 1
                    task.last_error = str(error)[:200]
                    LOGGER.error("Detached scheduler worker %s failed: %s", task.name, error)

            executor_future.add_done_callback(worker_finished)
        else:
            task.running = False

def status() -> List[dict]:
    """Return status of all tasks for health check."""
    now = time.time()
    return [{
        "name": t.name,
        "interval_s": t.interval_s,
        "timeout_s": t.timeout_s,
        "last_run_ago_s": int(now - t.last_run) if t.last_run else None,
        "next_run_in_s": max(0, int(t.next_run_at - now)) if t.next_run_at else None,
        "run_count": t.run_count,
        "error_count": t.error_count,
        "timeout_count": t.timeout_count,
        "last_error": t.last_error or None,
        "consecutive_failures": t.consecutive_failures,
        "skipped_overlap_count": t.skipped_overlap_count,
        "running": t.running,
        "healthy": (t.error_count == 0 and t.timeout_count == 0) or t.run_count > (t.error_count + t.timeout_count),
    } for t in _tasks.values()]

def stop():
    global _running, _dispatcher
    _running = False
    if _dispatcher is not None:
        if not _dispatcher.done():
            _dispatcher.cancel()
        _dispatcher = None
    LOGGER.info("Scheduler dispatch stopped")


async def wait_stopped() -> None:
    """After stop(), drain admitted scheduler work without cancelling it."""
    if _running:
        raise RuntimeError("Stop scheduler dispatch before waiting for jobs")
    if _dispatched:
        await asyncio.wait(tuple(_dispatched))
    if _workers:
        await asyncio.wait(tuple(_workers))
