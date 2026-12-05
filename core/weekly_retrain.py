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

The durable cadence guard (`last_weekly_retrain_ts`, WEEKLY_RETRAIN_MIN_INTERVAL_SEC) is unchanged. Order per
poll: admission (poll time) -> lock -> read cooldown -> inventory -> CONFIRMED claim -> final FRESH ET
admission check -> trainer. Inventory, claim and the final check can take a long time, so the last check reads
the clock again; a pass admitted at 11:59:59 Sunday that reaches the trainer at/after noon (or on Monday) is
refused (`outside_window_at_dispatch`), the claim is handed back (best effort) and nothing blocking sits between
that check and the trainer call. A pass that HAS started is never cancelled and may run past the window.

Fail closed before training: an unreadable cooldown (`state_unreadable`), a failed inventory
(`inventory_failed` -- never reported as "nothing due"), or a claim that raised or was not confirmed
(`claim_uncertain` / `claim_lost`). The claim is ONE compare-and-set statement on the existing
ghost_state(key PRIMARY KEY, val) table, so replicas serialise on the row lock and only one wins; it never
changes other ghost_state keys. A failed pass still uses up the week's slot (documented trade-off).

Outcome counts are the real direction-model counts: train_and_validate returns passed/(symbols*2), recovered
exactly as `models_trained`. `complete` only if EVERY attempted model passed; `partial` (a warning) for any
other positive count (1/4 and 3/4 alike); zero, raised or an impossible ratio is `failed` and raises
`RetrainFailed` AFTER the existing purge step, so the scheduler stops reporting it as a healthy run.

Claim expiry and window ownership (A12-08 expiry): a claim belongs to the poll that took it. After ALL the
blocking work (cooldown read, inventory, claim) the one fresh clock reading must show that (1) in `window`
mode the clock is in the SAME weekend window as the poll (`window_id`; a claim taken in one weekend can never
dispatch in a later one), (2) the claim is younger than the cooldown in every mode, including the explicit
`anytime` override (from `claim_ts + cooldown` another replica may legitimately win the compare-and-set, so
this one must stand down) and (3) the clock itself was readable and finite (`clock_uncertain`). Any refusal
hands the claim back; `claim_released` is True only when the release reported that the matching row was
restored AND the transaction committed (`release_claim`), never merely because nothing raised.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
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


def window_id(ts: float) -> Optional[str]:
    """Identity of the weekend window containing `ts`: the ET date of its Saturday (ISO), None outside it.
    Saturday 08:00 .. Sunday 11:59:59 is one window; the next Saturday is a different one."""
    if not in_window(ts):
        return None
    t = datetime.fromtimestamp(ts, ET)
    return (t.date() - timedelta(days=t.weekday() - WINDOW_OPEN[0])).isoformat()


def dispatch_refusal(now_ts: float, late_ts: float, min_interval_s: int,
                     env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Pure final check, run on ONE fresh clock reading after all blocking work. None = may dispatch;
    otherwise the refusal status. `now_ts` is the poll time that took (and stamped) the claim."""
    late = admission(late_ts, env)
    if not late.allowed:
        return "outside_window_at_dispatch"
    if late.mode == "window":
        mine = window_id(now_ts)
        if mine is None or mine != window_id(late_ts):
            return "claim_expired_at_dispatch"          # a claim taken in another (or no) window
    if late_ts - now_ts >= min_interval_s:
        return "claim_expired_at_dispatch"              # another replica may now legitimately own the slot
    return None


def admission(ts: float, env: Optional[Mapping[str, str]] = None) -> Admission:
    m = mode(env)
    if m == "off":
        return Admission(False, m, "disabled")
    if m == "anytime":
        return Admission(True, m, "legacy_anytime_opt_in")
    if in_window(ts):
        return Admission(True, m, "in_window")
    return Admission(False, m, "outside_window")


MODELS_PER_SYMBOL = 2          # train_and_validate attempts a long and a short direction model per symbol
CLAIM_KEY = "last_weekly_retrain_ts"

# Compare-and-set on the existing ghost_state(key PRIMARY KEY, val TEXT) table: ONE statement, so the
# row lock taken by ON CONFLICT serialises replicas. It succeeds (returns a row) only if the stored start
# is absent or at least `min_interval_s` old -- exactly the cooldown rule -- and a competing replica that
# lost the race gets no row.
CLAIM_SQL = (
    "INSERT INTO ghost_state(key,val) VALUES('" + CLAIM_KEY + "',%s) "
    "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val "
    "WHERE (CASE WHEN ghost_state.val ~ '^[0-9]{1,12}$' THEN ghost_state.val::bigint ELSE 0 END) <= %s "
    "RETURNING val"
)
RELEASE_SQL = "UPDATE ghost_state SET val=%s WHERE key='" + CLAIM_KEY + "' AND val=%s"


def cas_claim(cur: Any, now_ts: int, min_interval_s: int) -> bool:
    """True only if THIS call durably took the week's slot (cursor of an open transaction; the caller commits)."""
    cur.execute(CLAIM_SQL, (str(int(now_ts)), int(now_ts) - int(min_interval_s)))
    return cur.fetchone() is not None


def cas_release(cur: Any, now_ts: int, prev_ts: int) -> bool:
    """Give the slot back (only if it is still ours) when the pass was refused before training began."""
    cur.execute(RELEASE_SQL, (str(int(prev_ts)), str(int(now_ts))))
    return bool(cur.rowcount)


def release_claim(conn_ctx: Callable[[], Any], now_ts: int, prev_ts: int) -> bool:
    """Hand the slot back in its own transaction. True ONLY if the matching row (still holding OUR value)
    was restored and the transaction committed: `conn_ctx` is db_conn-like (commit on a clean exit; a failed
    commit raises, which the caller reports as not released). A row someone else owns is left untouched."""
    with conn_ctx() as conn:
        restored = bool(cas_release(conn.cursor(), now_ts, prev_ts))
    return restored


@dataclass
class Deps:
    lock: Any                                        # threading.Lock-like (acquire(blocking=False)/release())
    read_last_ts: Callable[[], int]                  # durable last-start timestamp (0 = never); raising = unknown
    claim: Callable[[int, int, int], bool]           # (now_ts, last_ts, min_interval_s) -> True iff CONFIRMED taken
    models_needing: Callable[[], list]               # [(symbol, asset_type)] due; MUST raise if it cannot know
    train: Callable[[list], Any]                     # train_and_validate(syms) -> (model, ratio, ok)
    purge: Callable[[], Any]                         # existing post-run purge step
    log: Any                                         # logger-like: info/warning/debug
    env: Optional[Mapping[str, str]] = None
    release: Optional[Callable[[int, int], Any]] = None   # (now_ts, last_ts) -> True iff restored AND committed
    clock: Callable[[], float] = time.time           # the FRESH clock used for the final admission check


def models_trained(ratio: Any, attempted: int) -> Optional[int]:
    """Successful direction models recovered EXACTLY from train_and_validate's ratio
    (passed / (symbols * MODELS_PER_SYMBOL)); None when the value cannot be one (uncertain -> failed)."""
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        return None
    if isinstance(ratio, bool) or r != r or attempted <= 0 or not (0.0 <= r <= 1.0):
        return None
    n = round(r * attempted)
    return int(n) if abs(r * attempted - n) < 1e-6 else None


def classify(trained: Optional[int], attempted: int, ok: bool, raised: bool) -> str:
    """failed: raised / not ok / zero or unknown models; complete: EVERY attempted model; else partial."""
    if raised or not ok or not trained:
        return "failed"
    return "complete" if trained >= attempted else "partial"


def _fail(deps: "Deps", status: str, msg: str) -> "RetrainFailed":
    deps.log.warning("Weekly retrain " + msg)
    return RetrainFailed(f"weekly retrain {status}: {msg}")


def run(deps: Deps, now_ts: int) -> dict:
    """One poll of the weekly retrain. Returns a small status dict; raises RetrainFailed on a failed pass.

    Order: admission (poll time) -> lock -> read cooldown -> inventory -> CONFIRMED claim -> final FRESH
    admission check -> train. Anything unknown (unreadable state, failed inventory, unconfirmed claim) fails
    closed BEFORE training. Nothing but the clock read and one pure check sits between the last
    durable step and the trainer call; an admitted pass is NOT cancelled and may outlive the window."""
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
        try:
            last_ts = int(deps.read_last_ts() or 0)
        except Exception as exc:  # noqa: BLE001 - cooldown unknown: never guess "never ran"
            raise _fail(deps, "state_unreadable", "state read failed, not training: " + str(exc)[:80])
        if last_ts and (now_ts - last_ts) < min_interval_s:
            deps.log.info("Weekly retrain skipped: last run %ss ago (<%ss)", now_ts - last_ts, min_interval_s)
            return {"status": "cooldown"}
        try:
            syms: List[Any] = list(deps.models_needing())
        except Exception as exc:  # noqa: BLE001 - "cannot tell what is due" is not "nothing is due"
            raise _fail(deps, "inventory_failed", "model inventory failed, not training: " + str(exc)[:80])
        try:
            confirmed = bool(deps.claim(now_ts, last_ts, min_interval_s))
        except Exception as exc:  # noqa: BLE001 - an uncertain claim could double-train across replicas
            raise _fail(deps, "claim_uncertain", "state claim not confirmed, not training: " + str(exc)[:80])
        if not confirmed:
            deps.log.info("Weekly retrain skipped: another process holds this week's claim")
            return {"status": "claim_lost"}
        if not syms:
            deps.log.info(
                "Weekly retrain: every watchlist symbol has a loadable model and none is near the "
                "14-day expiry — skipping so model_sha256 stays stable for skill evidence")
            return {"status": "nothing_due"}
        # ---- final fresh check: selection and the claim may have taken a long time. ONE clock reading, then
        # pure checks only; NO blocking call and no log between it and the trainer.
        late_ts: Optional[float] = None
        refusal: Optional[str]
        try:
            late_ts = float(deps.clock())
        except Exception:  # noqa: BLE001 - an unreadable clock is uncertain ownership
            late_ts = None
        if late_ts is None or (late_ts - late_ts) != 0:          # None, NaN or infinite
            refusal, late_mode = "clock_uncertain", mode(env)
        else:
            refusal = dispatch_refusal(now_ts, late_ts, min_interval_s, env)
            late_mode = admission(late_ts, env).mode
        if refusal is not None:
            released = False
            if deps.release is not None:
                try:
                    released = deps.release(now_ts, last_ts) is True    # only an explicit "restored + committed"
                except Exception:  # noqa: BLE001 - the slot stays used: conservative
                    released = False
            why = {"outside_window_at_dispatch": "window closed during selection",
                   "claim_expired_at_dispatch": "claim expired or belongs to another window",
                   "clock_uncertain": "clock unreadable"}.get(refusal, refusal)
            deps.log.warning("Weekly retrain not started: %s (claim released: %s)", why, released)
            return {"status": refusal, "mode": late_mode, "claim_released": released}
        trained, ok, raised, err = None, False, False, ""
        try:
            _, ratio, ok = deps.train(syms)
            ok = bool(ok)
            trained = models_trained(ratio, MODELS_PER_SYMBOL * len(syms))
        except Exception as exc:  # noqa: BLE001
            raised, err = True, str(exc)[:80]
        attempted = MODELS_PER_SYMBOL * len(syms)
        outcome = classify(trained, attempted, ok, raised)
        n = trained or 0
        counts = f"{n}/{attempted} direction models trained ({len(syms)} symbols)"
        if outcome == "complete":
            deps.log.info("Weekly retrain complete: " + counts)
        elif outcome == "partial":
            deps.log.warning("Weekly retrain PARTIAL: " + counts)
        else:
            why = (" (training raised: " + err + ")") if raised else (" (result uncertain)" if trained is None and ok else "")
            deps.log.warning("Weekly retrain FAILED: " + counts + why)
        try:
            purged = deps.purge()
            deps.log.info("Weekly retrain purge: %s", purged)
        except Exception as exc:  # noqa: BLE001
            deps.log.warning("Weekly purge failed: " + str(exc)[:60])
        if outcome == "failed":
            raise RetrainFailed(f"weekly retrain failed: {counts}")
        return {"status": outcome, "models_trained": n, "models_attempted": attempted, "symbols": len(syms)}
    finally:
        try:
            deps.lock.release()
        except Exception:  # noqa: BLE001
            pass
