# Weekly retrain admission (A12-08)

`weekly_retrain` is polled hourly by the in-process scheduler (unchanged registration: `interval_s=3600`,
long timeout). Whether a poll may **start** a pass is decided by `core/weekly_retrain.py`:

| `WEEKLY_RETRAIN_MODE` | behaviour |
|---|---|
| `window` (default) | may start only Saturday 08:00 → Sunday 11:59 America/New_York wall clock (DST-safe) |
| `off` | the automatic job never trains (manual `/api/v3/train`, `coverage_maintenance`, startup paths unaffected) |
| `anytime` | legacy behaviour: any day/hour. Explicit opt-in; not recommended while the web process serves the session |

An unknown value falls back to `window`. Outside the window the job touches no lock, database or trainer.
The cadence guard (`last_weekly_retrain_ts`, `WEEKLY_RETRAIN_MIN_INTERVAL_SEC`, default 604800) is unchanged and is
still written before training (restart/duplicate claim), so a failed pass also uses up that week's slot.

**Start guard.** Order: admission → lock → read cooldown → inventory → confirmed claim → **final fresh ET check** →
trainer. A pass admitted at 11:59:59 Sunday that reaches the trainer at/after noon (or Monday) is refused
(`outside_window_at_dispatch`) and its claim is handed back; nothing blocking runs between that check and the trainer.
Unreadable cooldown, failed inventory (never "nothing due"), or an unconfirmed claim fail closed before training.
The claim is one atomic compare-and-set on the existing `ghost_state` table, so two replicas cannot both start.

**Outcome truth.** Counts are real direction models (`train_and_validate` attempts 2 per symbol). `complete` only when
every attempted model trained; any other positive count (1/4, 3/4) is `PARTIAL` (a warning); zero, a raise or an
impossible result is `FAILED`, logs `Weekly retrain FAILED`, still runs the existing purge, then raises `RetrainFailed`
so the scheduler's task status records a failure.

**Limits.** A pass that has started cannot be cancelled (a thread) and **may run past the window end**; the window closes ~16 h before the Monday
04:00 ET pre-market, enough for the observed 4 h pass. `coverage_maintenance` and the startup coverage-gap training can
still train at any hour (separate policies, not changed here).

**Rollback.** Set `WEEKLY_RETRAIN_MODE=anytime` to restore the previous timing, or revert the commit. Nothing is stored
by this change besides the existing `last_weekly_retrain_ts`.
