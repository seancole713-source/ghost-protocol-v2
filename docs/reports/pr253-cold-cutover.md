# Ghost PR #253 cold cutover

The legacy image `b6b3a50` releases its advisory-lock session while a timed-out
synchronous scheduler job can still write. Its web startup also initializes the
DB before election. On gaining leadership it runs boot maintenance that can
delete retained portfolio rows. The new image cannot fence an already running
copy of that code. Use a stop-before-start maintenance window for this cut.

| Stage | Required observation before proceeding |
| --- | --- |
| Before the window | Record the full reviewed Git SHA/tree, matching CI checkout and results, intended image, previous deployment IDs, actual replicas and service start commands. Check the market-hours freeze. Verify an operator can hold candidate startup, old restarts, automatic deploys and writer ingress throughout the cut, including private routes. Establish a compatible rollback image before taking service down. |
| Recovery point | Record the actual PostgreSQL backup ID, scope, completion time and recovery point. Verify restoration in isolation with all application writers and external integrations disabled. Compare protected rows against an independently obtained read-only snapshot at the same recovery point. A backup listing alone leaves recoverability unverified. Account for changes after the checkpoint. |
| Close old admission | Hold public/private write-capable requests, scheduled triggers and worker deliveries. Inventory the web leader and followers, monitors, startup/manual jobs, connected worker consumers and any enabled standalone Edge service. Allow already accepted work to settle where observable. The old scheduler lacks a general admission switch. Keep the candidate stopped throughout legacy shutdown. |
| Prove old exit | Record terminal instance IDs and times for **every** old writer, zero active old replicas, and absence of queued restarts or replacement deployments. Check that attributable DB sessions and transactions have ended. Resolve outstanding jobs and already accepted external effects before admitting another writer. A leader unlock, HTTP readiness change, cancelled coroutine, or quiet log cannot establish this. If identity, termination or outcome is ambiguous, keep both versions held. |
| Baseline and start | While quiescent, record counts and a stable digest of raw protected rows, ordered by primary key and covering all persisted columns, using private read-only access. Keep row values private. Before boot, verify that `GHOST_LEADER_STARTUP_CLEANUP_ENABLED` and `V3_STARTUP_AUTO_TRAIN_ENABLED` are off and scheduler leader election is enabled. Start one approved web instance only after the old-exit checkpoint. Keep worker intake and external ingress held. Record platform deployment/instance IDs, serving revision, readiness and scheduler leadership. Compare protected rows again. |
| Reopen | Complete the existing passive release checks against the exact deployed revision. Confirm the preserved-row comparison, inspect genuine errors and check worker identities before resuming their original routes. Record start and stop times, digest comparisons and the release decision. |

On a mismatch, keep ingress held. Fence and stop the candidate and its writers,
verify terminal instances and settled effects, and preserve the divergent state
for reconciliation. Rehearse the rollback image against an isolated recovery
copy with persisted markers. The old `b6b3a50` ignores the new cleanup opt-in
and can purge rows on its first leader boot. Do not boot it against live data
unless the specific retention and startup hazards have been independently
resolved. A database restore requires its own recovery decision covering valid
writes since the checkpoint. If a safe rollback image or external admission
control is unavailable, hold the cut before merge or any automatic deployment.

The candidate closes leader admission synchronously on graceful shutdown. It
stops scheduler dispatch, waits for job wrappers and the synchronous callables
the scheduler submitted to its executor, and retains its dedicated lock session
for process teardown. Work detached inside a job, monitors, external workers
and accepted outbound requests have independent
lifetimes. Forced termination or a dropped PostgreSQL session still requires the
external checks above. Local scheduler tests establish ordering within one
process. Live exclusivity and recovery require evidence from the release window.
