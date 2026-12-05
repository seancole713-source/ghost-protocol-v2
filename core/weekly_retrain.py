"""Weekly model retrain: admission window, cadence guard and truthful outcome (audit A12-08).

Before this module the hourly `weekly_retrain` poll started a full-fleet training pass on a scheduler
thread INSIDE the web process whenever 7 days had passed since the last start -- on any weekday, mid-session
(Mon 2026-11-30: 12:38-16:40 CT, 14,500 s, "0 trained, 105 failed"), and logged "complete" when training
raised or returned all-failed. Now:

  WEEKLY_RETRAIN_MODE   window (default) | off | anytime
    window    a pass may START only Saturday 08:00 ET through Sunday 11:59 ET (America/New_York wall
              clock, DST-safe). A pass that has started cannot be cancelled (threads), so the window ends
              ~16 h before the Monday 04:00 ET pre-market and a normal 4 h pass finishes on Sunday.
    off       the automatic job never trains (manual /api/v3/train and the other policies are unaffected).
    anytime   the legacy behaviour (any hour, any day). Explicit opt-in only; NOT recommended.
  An unknown value falls back to `window` (conservative: never widens admission, never silently disables).

The durable cadence guard (`last_weekly_retrain_ts`, WEEKLY_RETRAIN_MIN_INTERVAL_SEC) is unchanged and
still written BEFORE training (it is the restart/duplicate claim), so a failed pass also consumes the week's
slot -- documented trade-off, not changed here. The admission check runs first: outside the window the job
touches neither the retrain lock, the database nor the trainer.

Outcome is classified honestly: `failed` (training raised, or reported no success), `partial`, `complete`.
Only `complete` is logged as complete; `failed` additionally raises `RetrainFailed` AFTER the existing
purge step, so the scheduler's own status stops reporting a failed pass as a healthy run.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, List, Mapping, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MODE_ENV = "WEEKLY_RETRAIN_MODE"
MODES = ("window", "off", "anytime")
DEFAULT_MODE = "window"
# (weekday Mon=0, hour, minute) in ET: open inclusive, close exclusive
WINDOW_OPEN = (5, 8, 0)      # Saturday 08:00
WINDOW_CLOSE = (6, 12, 0)    # Sunday 12:00


class RetrainFailed(RuntimeError):
    """The automatic retrain pass did not succeed (raised, or nothing trained)."""


@dataclass(frozen=True)
class Admission:
    allowed: bool
    mode: str
    reason: str


def mode(env: Optional[Mapping[str, str]] = None) -> str:
    raw = ((env if env is not None else os.environ).get(MODE_ENV) or DEFAULT_MODE).strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


def in_window(ts: float) -> bool:
    """True when the ET wall clock at epoch `ts` is inside Saturday 08:00 .. Sunday 11:59:59."""
    t = datetime.fromtimestamp(ts, ET)
    cur = (t.weekday(), t.hour, t.minute)
    return WINDOW_OPEN <= cur < WINDOW_CLOSE


def admission(ts: float, env: Optional[Mapping[str, str]] = None) -> Admission:
    m = mode(env)
    if m == "off":
        return Admission(False, m, "disabled")
    if m == "anytime":
        return Admission(True, m, "legacy_anytime_opt_in")
    if in_window(ts):
        return Admission(True, m, "in_window")
    return Admission(False, m, "outside_window")


@dataclass
class Deps:
    lock: Any                                        # threading.Lock-like (acquire(blocking=False)/release())
    read_last_ts: Callable[[], int]                  # durable last-start timestamp (0 = never); may raise
    claim: Callable[[int], None]                     # durable write of the start timestamp; may raise
    models_needing: Callable[[], list]               # [(symbol, asset_type)] due for refresh
    train: Callable[[list], Any]                     # train_and_validate(syms) -> (model, ratio, ok)
    purge: Callable[[], Any]                         # existing post-run purge step
    log: Any                                         # logger-like: info/warning/debug
    env: Optional[Mapping[str, str]] = None


def classify(trained: int, total: int, ok: bool, raised: bool) -> str:
    if raised or not ok:
        return "failed"
    return "complete" if total and trained >= total else "partial"


def run(deps: Deps, now_ts: int) -> dict:
    """One poll of the weekly retrain. Returns a small status dict; raises RetrainFailed on a failed pass."""
    env = deps.env if deps.env is not None else os.environ
    adm = admission(now_ts, env)
    if not adm.allowed:
        deps.log.debug("Weekly retrain not admitted: %s (mode=%s)", adm.reason, adm.mode)
        return {"status": adm.reason, "mode": adm.mode}
    if not deps.lock.acquire(blocking=False):
        deps.log.info("Weekly retrain skipped: retrain lock busy")
        return {"status": "lock_busy"}
    try:
        min_interval_s = max(3600, int(env.get("WEEKLY_RETRAIN_MIN_INTERVAL_SEC", "604800")))
        last_ts = 0
        try:
            last_ts = int(deps.read_last_ts() or 0)
        except Exception as exc:  # noqa: BLE001
            deps.log.warning("Weekly retrain state read failed: %s", str(exc)[:80])
        if last_ts and (now_ts - last_ts) < min_interval_s:
            deps.log.info("Weekly retrain skipped: last run %ss ago (<%ss)", now_ts - last_ts, min_interval_s)
            return {"status": "cooldown"}
        try:
            deps.claim(now_ts)
        except Exception as exc:  # noqa: BLE001
            deps.log.warning("Weekly retrain state write failed: %s", str(exc)[:80])
        syms: List[Any] = deps.models_needing()
        if not syms:
            deps.log.info(
                "Weekly retrain: every watchlist symbol has a loadable model and none is near the "
                "14-day expiry — skipping so model_sha256 stays stable for skill evidence")
            return {"status": "nothing_due"}
        trained, ok, raised, err = 0, False, False, ""
        try:
            _, acc_ratio, ok = deps.train(syms)
            trained = int(round(acc_ratio * len(syms))) if syms else 0
            ok = bool(ok)
        except Exception as exc:  # noqa: BLE001
            raised, err = True, str(exc)[:80]
            deps.log.warning("Weekly retrain failed: " + err)
        failed = len(syms) - trained if not raised else len(syms)
        trained = 0 if raised else trained
        outcome = classify(trained, len(syms), ok, raised)
        if outcome == "complete":
            deps.log.info("Weekly retrain complete: " + str(trained) + " trained, " + str(failed) + " failed")
        elif outcome == "partial":
            deps.log.warning("Weekly retrain PARTIAL: " + str(trained) + " trained, " + str(failed) + " failed")
        else:
            deps.log.warning("Weekly retrain FAILED: " + str(trained) + " trained, " + str(failed)
                             + " failed" + (" (training raised: " + err + ")" if raised else ""))
        try:
            purged = deps.purge()
            deps.log.info("Weekly retrain purge: %s", purged)
        except Exception as exc:  # noqa: BLE001
            deps.log.warning("Weekly purge failed: " + str(exc)[:60])
        if outcome == "failed":
            raise RetrainFailed(f"weekly retrain failed: {trained} trained, {failed} failed")
        return {"status": outcome, "trained": trained, "failed": failed}
    finally:
        try:
            deps.lock.release()
        except Exception:  # noqa: BLE001
            pass
