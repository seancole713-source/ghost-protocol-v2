# Full audit of Ghost, 2026-12-04

This is a point-in-time audit of the whole system: what was built, what runs, what the
results say, what is broken and what to fix first. It is written for the next agent or
engineer who picks up the work, and assumes no knowledge of the chat it came from.

- **Audit date:** 2026-12-04, after the close (US Central evening).
- **Code audited:** `origin/main` at `9a632b3` (2026-11-06). That commit has been the live
  deployment since 2026-11-06 23:25 UTC. All file and line references are at that commit
  (`git show 9a632b3:<path>`).
- **Method:** six parallel read-only reviews (build history; documents and earlier audits;
  code health and tests; the paper-trading path; Ghost's own records through its connector;
  Railway operations), then a lead pass that re-checked the highest-impact claims against
  Ghost, Railway, GitHub and the code.
- **Nothing was changed** in production, the broker account or the database. No secret
  values were read.
- **Finding IDs** are `A12-nn` and are unique to this audit. Earlier audits reused `F` IDs
  for different things (see A12-42), so do not shorten these.
- **Evidence marks:** `[L]` means the lead re-checked the claim directly. `[S]` means one
  sub-review reported it and it was not independently re-checked; confirm before relying on
  an exact line number.
- **Priority:** P0 protects what already exists. P1 must be fixed before any real-money
  use. P2 is quality and housekeeping.
- **This repository is public.** This file therefore leaves out infrastructure identifiers
  and the list of specific web routes that need no login (A12-03). Those details were given
  to the operator directly.

## 1. Summary

Ghost runs reliably and measures itself honestly. What it has measured is that nothing it
trades has shown an edge yet.

1. **The main rule failed its own 20-trade test.** `docs/gap_and_go_v1.md` says to stop v1
   unless the win rate is at least 45% and P&L is above $0 at 20 filled trades. Trade 20
   was on 2026-11-23: 3 wins of 20, net -$130.15. The daily card kept running (A12-45).
2. **The production database has no backups** (A12-01).
3. **Nothing alerts anyone if the app hangs or dies**, and it does hang (A12-06, A12-07).
4. **The weekly retrain runs for about four hours inside the web process during Monday
   market hours and produces no usable model** (A12-08).
5. **The paper order path has gaps that would matter with real money**: positions can sit
   without a stop, nothing guarantees a flat book at the close, and the risk limits are not
   connected to order placement (A12-16 to A12-19).

## 2. What exists and how long it has run

### 2.1 Timeline

990 commits on `main` from 2026-03-22 to 2026-11-06; 251 pull requests (246 merged, 3
closed, 2 open). Commits per month: Mar 161, Apr 64, May 160, Jun 235, Jul 186, Aug 87,
Sep 64, Oct 22, Nov 11, and none after 2026-11-06. `[L]` for the counts, `[S]` for the
first-commit hashes below.

| When | What was built | First commit |
|---|---|---|
| 2026-03-22 | Prediction engine (XGBoost), scheduler, `wolf_app.py`; cockpit page next day | `e3685b8`, `43c970d`, `869e132`, `215f76d` |
| April | CI | `43cb4c9` |
| May | "WOLF-only" pivot; admin page | `d0be424`, `9fcec9f` |
| June | MCP connector; squeeze monitor; picks page and console | `3beab7e`, `3023b0a`, `a5af5da`, `537593c` |
| July | 70% accuracy contract; paper wallet; ledger entry "70% not reachable by building" | `48308cd`, `4fbc813`, `04be3f4` |
| August | Research platform; squeeze hunter; agent task workflow; Claude and Codex workers | `4c2fb28`, `3582434`, `706cf2f`, `216c36f`, `114deab` |
| 2026-09-22 | Frozen Gap-and-Go v1 rule (#206); `edge/` pipeline, catalyst_breakout, intraday_continuation (#207); Alpaca paper trading, gap_baseline, gap_and_go_verified, research worker (#209); scheduled-agent playbooks (#212) | `f7e525a`, `bfa7be8`, `4b8e099`, `9c8b2a5` |
| Late September | Control arm; core v3 made research-only; 55% contract | `7779439`, `49b2c8f`, `34cd2a6` |
| October | Audit batches (#229 to #232); sipref arm; assist and ORB arms; card moved to 09:00 ET (#248); evidence reliability repair | `9740dc0`, `66fa801`, `a6e3615`, `48b2a77` |
| 2026-11-04 to 11-06 | Broker evidence and paper accounting repair (#250) | `760883e` to `9a632b3` |

Who wrote it `[S]`: the five author names are an operator login used for merges and early
direct pushes (420 commits; 106 of its 121 squash merges came from `claude/*` branches), a
shared agent login (263), a workstation login carrying Cursor and later Codex trailers
(198), a Claude Code identity (100) and one unidentified name (9). Nothing in the history
is demonstrably hand-written. 584 non-merge commits bypassed pull requests, all but two
before September.

### 2.2 What is alive

| Subsystem | State on 2026-12-04 | Evidence |
|---|---|---|
| Edge shadow and paper pipeline | Alive since 2026-09-23; 51 sessions recorded | `ghost_edge_report` views `scorecard`, `paper` `[L]` |
| Scheduled agents (brief, report, miss review, watchdog, scientist) | Alive; 151 notes; no brief or report on 11 of 52 sessions | `notes` view `[S]` |
| Core shadow scoring and weekly retrain | Runs; no serveable model (0 of 253) | `ghost_symbol_universe` `[S]`; retrain log `[L]` |
| Core official picks | None since 2026-07-01; 12 wins, 12 losses (n=24, 2026-03-26 to 06-23) | `ghost_picks` `[L]` |
| Research contracts (Contract 70) | Falsified at current data (378/668 = 56.6%); artifact and prediction ledgers empty | `docs/reports/evidence_reliability_2026-10-30.md`; research views `[S]` |
| Squeeze arms (two short-ignition experiments) | 0 forecasts ever; borrow feed errors | `experiments`, `probe` views `[S]` |
| Agent task workflow | 2,190 completed, 1,417 expired, 11 dead letters, 54 quarantined | `ghost_agent_workflow_health` `[S]` |
| Claude worker | 160 tasks claimed, 134 completed, 26 failed on a 240 s read timeout (12-01 to 12-04) | worker logs `[S]` |
| Codex worker | Enabled since 2026-10-30 at 4 tasks a day; 20 completed in 7 days | `docs/CODEX_WORKER_CONTRACT.md:3`; worker logs `[S]` |

### 2.3 Production shape

One Railway service runs one uvicorn process that serves HTTP and runs the scheduler and
two monitor loops (`Procfile:1`). Postgres 17 holds 9.3 GB. The live deployment has run 28
days with no restart; memory is flat at about 3.7 GB; 73,794 requests in the last 7 days
returned no 5xx `[S]`. The pre-deploy step refuses deploys from 08:00 to 16:30 ET on
trading days (`scripts/deploy_freeze.py:26-28` `[L]`).

Eight scheduled tasks drive the agents, all bound to a single Claude Code session `[L]`:
miss investigator 7:20, independent picks 7:41, scoreboard card 7:52, premarket briefer
8:12, ops watchdog hourly 8:20 to 3:20, head-to-head grader 3:27, evening reporter 3:40
(all US Central, weekdays) and research scientist Saturday 9:00.

## 3. What the results say

Everything below is paper or simulation. Ghost has placed no real-money orders. The +5% /
-3% bracket breaks even at a 37.5% win rate before costs.

### 3.1 Forward record by experiment (2026-12-04, `experiments` view) `[S]`

| Experiment | Wins / filled | Win rate, 95% interval | Verdict as written |
|---|---|---|---|
| gap_and_go_auto@v1 (the main rule) | 6 / 23 | 26.1% [12.5 to 46.5] | too few trades |
| gap_baseline@v1 (same rule, no catalyst check) | 15 / 41 | 36.6% [23.6 to 51.9] | undecided |
| gap_and_go_verified@v1 | 9 / 22 | 40.9% [23.3 to 61.3] | too few trades |
| gap_and_go_sipref@v1 | 16 / 45 | 35.6% [23.2 to 50.2] | undecided |
| gap_and_go_assist@v1 | 16 / 47 | 34.0% [22.2 to 48.3] | undecided |
| gap_and_go_orb@v1 | 6 / 30 | 20.0% [9.5 to 37.3] | no edge; retire flag |
| catalyst_breakout@v1 | 9 / 42 | 21.4% [11.7 to 35.9] | no edge; retire flag |
| intraday_continuation@v1 / @v2 | 19 / 59 and 18 / 59 | 32.2% and 30.5% | undecided |

No arm meets its promotion gate. The main rule still needs 100 simulated trades (has 21),
30 paper fills (18), 40 sessions (16) and a Wilson lower bound above break-even (7.6%).

### 3.2 Backtests (`backtest` view) `[L]`

| Test | Window | Result |
|---|---|---|
| gap_and_go_auto@v1 | 2026-07-09 to 10-01, 60 sessions | 16 / 73 = 21.9% [14.0 to 32.7], -$7.97 a trade, "below break-even across the whole interval" |
| gap_baseline@v1 | same | 25 / 80 = 31.3% [22.2 to 42.1], -$2.07 a trade, undecided |
| second_day_open@v1 | 2024-10-07 to 2026-10-02 | 568 / 1,743 = 32.6%, -$3.28 a trade; gate FAIL |
| edgar_8k_breakout@v1 | 2024-10-07 to 2026-09-30 | 46 / 238 = 19.3%, -$3.19 a trade; gate FAIL |
| Model | 1,663 rows | not qualified; Brier skill -0.094 |

The catalyst filter has not been shown to help: the baseline without it scores higher both
forward and in backtest, with overlapping intervals. The frozen rule document already
records an earlier backtest as below break-even (`docs/gap_and_go_v1.md`, "What history
says").

The 8-K backtest also reports that its parser cross-check disagrees on 100% of 52,956
filing headers. Every example shows the cross-check side returning nothing, so the
cross-check itself looks broken rather than the parser. Unresolved.

### 3.3 Control arm v2 (`control` view) `[L]`

Among names the intraday radar detected, 38 sessions from 2026-10-12, same frozen levels:

| Variant | Approved by an intraday rule | Not approved | Difference, 95% interval |
|---|---|---|---|
| human_25bps (headline) | 17 / 107 = 15.9% | 289 / 961 = 30.1% | -14.2 points [-20.6 to -5.6] |
| auto_10bps | 26 / 102 = 25.5% | 307 / 989 = 31.0% | -5.6 points [-13.6 to +4.1] |

The view's decision is still TOO_FEW (107 of 150 approved fills needed). The direction so
far is against the approval rules, and both groups are below break-even.

### 3.4 AI scorecard `[S]`

- Keyword catalyst filter: 30.3% approved against 31.0% rejected; "no demonstrated
  difference yet".
- AI research: 10 / 24 approved (41.7%) against 9 / 38 rejected (23.7%); "not enough data"
  until 30 decided trades on each side. This is the only comparison leaning the right way.
- Base rate over all graded gappers: 32 / 104 = 30.8%.

### 3.5 Operator scoreboard `[L]`

54 cards from 2026-09-24 to 2026-12-04. 25 never filled and 5 could not be graded. Of the
24 filled: 6 wins, 11 losses, 7 time exits; 25.0% [12.0 to 44.9]; net +$31.05; worst
drawdown -$166.20. Average win +$46.29, average loss -$31.03, average time exit +$13.53.
No operator fills were ever recorded, so every grade is the rule graded from Ghost's
minute-bar simulation (47) or a day bar (2).

**The 20-trade decision.** The frozen text reads: win rate at least 45% and net P&L above
$0 means continue; "Otherwise -> stop v1. Write v2 from what the 20 trades showed". Trade
20 was ZS on 2026-11-23: 3 wins of 20 (15%), net -$130.15. Even if all five ungraded calls
(all before that date) had been wins, the rate at 20 trades could not exceed 35%. By its
own rule v1 should have stopped then. The evening reports from 11-23 to 12-04 described
the record as "undecided" because the interval straddled 37.5%. That is not the frozen
decision rule, and it was a reporting error.

### 3.6 Other measures

- **All paper arms together:** Ghost has no cumulative P&L view (A12-46). A tally kept
  from the daily reports gives about -$74 over 267 filled orders through 12-04; it was
  rebuilt after a data loss on 11-23 and is approximate. The 10-30 reliability report
  records -$187.63 gross over 78 completed orders for 10-16 to 10-29.
- **Core engine shadow scoring `[S]`:** 1,955 picks resolved in 30 days; 55.3% hit target
  but the average is -0.40% a pick, because the target is +2.0% and the stop -3.6%.
- **Missed movers `[S]`:** pooled recall 58 of 11,941 (0.49%). The denominator is inflated
  (A12-30).

## 4. Findings

Format: **ID (priority, owner). Finding.** Evidence. Fix size (S under a day, M days, L
weeks). Whether the fix touches a frozen spec.

### A. Data protection and security

- **A12-01 (P0, operator approval). The production database has no backups.** Railway's
  backup listing for the production Postgres returns no backups and no schedule `[L]`. The
  database holds every ledger, forecast, paper order and agent note. Fix S: enable a daily
  schedule; confirm whether point-in-time recovery exists.
- **A12-02 (P0, operator). The repository is public and `main` is unprotected** `[L]`. No
  CI job scans for secrets `[S]`. Commit `ea31f1e` (2026-07-04) records that a credential
  committed earlier was rotated `[L, commit message only]`. Decide whether the repository
  should be private; run a full-history secret scan either way.
- **A12-03 (P0, agent). Authentication is opt-in per handler.** There is no router-level
  auth dependency; each handler decides for itself, and a route-by-route review found many
  that make no auth call, a few of which are not read-only `[S; L for one instance]`. The
  list is not in this file because the repository is public; it went to the operator. To
  rebuild it, enumerate the route decorators and flag handlers that never call the cron or
  admin check. Fix M: a router-level dependency with an explicit public allowlist.
- **A12-04 (P0, operator). Two credential-hygiene items listed in
  `.claude/handoff/STATE.md` (2026-10-03) have no recorded completion** `[S]`.
- **A12-05 (P2, agent). The MCP token is accepted in the URL path**
  (`mcp/routes.py:73-75` `[L]`), so it can land in proxy and access logs. Fix S to M:
  header-only tokens once clients allow it.

### B. Operations and runtime

- **A12-06 (P0, operator approval). No alerting and no liveness check.** Railway has no
  monitor, webhook or automation, and the health check runs only at deploy time `[S]`. The
  app's own Telegram alerts die with the process. The only outside observer is the
  scheduled watchdog: weekdays, hourly, one chat session (A12-43). Fix S: an external
  uptime check on `/health` plus a "no card by 09:05 ET" check that does not run inside
  the app.
- **A12-07 (P1, agent). The app stalls instead of erroring.** Four stalls in 7 days,
  visible as client-closed requests: 2026-11-30 21:40:53 to 21:47:22 UTC (6.5 minutes),
  12-02 and 12-04 near 21:41 UTC (30 s or more), 12-05 01:57 UTC (45 s) `[S]`. Causes:
  one process for everything; 17 of 106 async handlers do blocking work on the event loop
  (`api/wolf_endpoints.py:161`, `wolf_app.py:4604`) `[S]`; the `experiments` view runs
  about 12 single-row queries per forecast with unindexed scans (`edge/readout.py:115-141`,
  `edge/ledger.py:378-423`, `463-474`) `[S]`. During the 11-30 stall the 30-second
  `edge_paper_guard` job timed out twice. Fix S to M: move blocking handlers to threads,
  add the two indexes, cache the readout.
- **A12-08 (P0, agent). The weekly retrain runs in market hours and yields nothing.** On
  Monday 2026-11-30 it ran 14,500 s, from 18:38 to 22:40 UTC (12:38 to 4:40pm Central),
  and logged "Weekly retrain complete: 0 trained, 105 failed" `[L]`. It starts when 7 days
  have passed since `last_weekly_retrain_ts`, checked hourly, so the start drifts later
  each week: 17:25, 17:58, 18:15, 18:38 UTC on the last four Mondays `[S]`. The job also
  logs "complete" when the training call raises (`wolf_app.py:2620-2628` `[L]`). The next
  run is due about 19:00 UTC on 2026-12-07. Fix S: pin it to a weekend window, or switch it
  off while the core engine is research-only.
- **A12-09 (P1, agent). The scheduler has no durable state, enforced timeouts or job
  leases.** Schedules live in memory (`core/scheduler.py:108-115` `[L]`); a timeout is only
  an alert because a started thread cannot be cancelled (`core/scheduler.py:181-188`
  `[L]`); only `edge_shadow` holds a lease (`wolf_app.py:2411` `[S]`). A deploy re-arms
  all 45 jobs and resumes nothing. Seven jobs never report failure to the scheduler,
  among them `weekly_retrain`, `market_scan` and `coverage_maintenance` `[S]`. Fix M.
- **A12-10 (P1, agent). A fix merged during the session never ships by itself.** The
  freeze blocks deploys 08:00 to 16:30 ET and blocked deployments are not retried: seven
  since 2026-10-02 `[S]`. `.claude/routines/watchdog.md` tells the watchdog it may merge
  except 8 to 9am and 2:20 to 2:50pm Central, which is looser than what the code allows.
  Fix S: align the playbook with the freeze and redeploy after 16:30 ET.
- **A12-11 (P1, agent). Builds are not reproducible.** 23 direct requirements are pinned
  but 63 transitive packages are not, and `nixpacks.toml` has 51 cache-busting edits
  `[S]`. Any redeploy can pull new versions; the 10-07 and 10-09 crashes were of this
  class. Fix S: a lock file with hashes.
- **A12-12 (P2, agent). Status reads DEGRADED permanently.** Any issue sets it, and price
  coverage below 0.95 is an issue the IEX feed can never clear
  (`edge/operations.py:42-52` `[L]`; 13.9% on 12-04). The same alert goes out daily and
  real faults are hidden at status level. Fix S: separate "known entitlement limit" from
  "fault".
- **A12-13 (P2, agent). Worker reliability.** 16% of Claude-worker tasks failed on a
  240 s read timeout this week; 39% of all workflow tasks ever created expired; 7 tasks
  sat unclaimed for 4.5 hours on 12-04 `[S]`.
- **A12-14 (P2, agent). Database hygiene.** 702 deadlocks (cumulative), 42% cache hit
  ratio, no `pg_stat_statements` `[S]`. Schema changes are spread across 43 files with no
  migration tool (`core/db.py:394` `[S]`).
- **A12-15 (P2, operator). Leftovers in the Railway project:** two sleeping public
  "hello world" services `[S]`.

### C. The paper-trading path

None of these has cost money: the account is paper. Each one is a blocker for real money.

- **A12-16 (P1, agent). A partial exit fill leaves shares unprotected.** At the entry
  deadline a fully filled entry is marked `protection="bracket"` and its legs are not read
  again before 15:30 ET (`edge/paper.py:266-270` `[L]`). Seen 2026-12-03: a target filled
  31 of 32 shares, the broker cancelled the stop, and one share had no stop for 13
  minutes. A partial entry also has no stop until its deadline. Fix M. Frozen spec: no.
- **A12-17 (P1, agent). The time exit has an unbounded no-stop window and no flat
  guarantee.** It cancels the legs and re-reads once; anything still pending waits for the
  next 5-minute tick (`edge/paper.py:524-555` `[L]`). The step runs only from 15:30 to
  15:55 ET (`edge/pipeline.py:1095` `[L]`; `TX_LAST_TRY`, `edge/paper.py:411`). After
  that nothing sells, re-checks or re-alerts, and earlier days' positions are never
  revisited `[S]`. Seen: about 5 minutes unprotected on 12-03, 3 to 5 seconds on 12-04.
  Fix S for the retry, M for an end-of-day flat check that reads the account.
- **A12-18 (P1, agent). Exit sells are sized from Ghost's own order records, not the
  account position** (`edge/paper.py:583-600` `[L]`; the position is read only on the
  last tick after a refused sell). After a manual close, which the alarms ask for, the
  15:30 sell still goes out and opens a short where shorting is allowed. Fix S.
- **A12-19 (P1, agent). The risk policy is not connected.** `edge/risk.py` (daily loss
  limit, per-trade risk, the -$300 pause line) is imported by no production module, only
  by two test files `[L]`. The health banner is display-only, and each arm places its own
  $1,000 order on the same symbol: four on one name on 12-04. Fix M. Frozen spec: no.
- **A12-20 (P1, agent). One problem alert per step per day**
  (`edge/pipeline.py:1171-1176` `[L]`). A second unprotected or not-flat incident the
  same day is silent. Fix S.
- **A12-21 (P1, agent). The simulator fills too easily, and promotion reads the
  simulator.** A touch of the limit fills in full; there is no queue, spread or latency
  (`edge/resolver.py:167-186` `[L]`). The promotion gate and the retire flag use the
  simulated record; paper contributes only a 30-fill minimum and positive expectancy
  (`edge/promotion.py:62-70`, `97-100` `[L]`). Notes flag simulated and broker outcomes
  differing on about 21 sessions. Fix M as `resolver_v3` (samples restart). Moving the
  gate to paper fills changes frozen promotion criteria.
- **A12-22 (P2, agent). Paper outcome labels follow the last exit fill**
  (`edge/fills.py:147-164` `[S]`): 31 shares at target plus 1 at the stop grades LOSS with
  a positive P&L, and broker rejections grade NO_FILL. Fix S.
- **A12-23 (P2, agent). Two grading paths can disagree.** `resolve_day` grades recorded
  forecasts into the ledger and is authoritative (`edge/pipeline.py:733-760`);
  `card_graded` re-issues every priced row at the main rule's levels and its tally ignores
  the limit (`edge/scorecard.py:65-113`) `[S]`. Fix S: label the second one as a
  counterfactual or drop its tally.
- **A12-24 (P1, agent). The catalyst classifier (`headlines_v5`) is looser than rule E4.**
  "Company-specific" means a keyword in a headline tagged with three tickers or fewer;
  `entity_match` (`edge/catalysts.py:279`) is defined and never called `[L]`. "Within 24
  hours" uses the article's `created_at`, not the event date. A price-target raise without
  an upgrade passes. Wire-style titles such as "Reports Third Quarter 2026 Results"
  classify as OTHER (`edge/catalysts.py:220-229`, `241`, `270-279`;
  `edge/setups.py:86-95`) `[S, reproduced offline]`. Notes flag classifier errors on about
  29 sessions. Fix M as `headlines_v6`, a new cohort. Frozen spec: no.
- **A12-25 (P1, agent). One news source, read once.** The card reads Alpaca news at
  09:00:05 ET and nothing else: no press wires, no EDGAR (`edge/pipeline.py:335`, `553`;
  `edge/providers/alpaca.py:230-283`) `[S]`. Pre-open company releases are missed
  repeatedly. Frozen spec: yes for the arms whose spec names the feed, so a second source
  is a new arm or version.
- **A12-26 (P2, agent). The catalyst-submission tool refuses date-only timestamps.**
  Values without a time zone are rejected and the 24 hours run from receipt
  (`edge/agent_catalysts.py:37-49`, `67-71` `[L]`), so a midnight stamp on a prior-day
  16:05 ET release reads as 32 hours old. Exact release times are accepted (2026-12-03).
  The tool text says 09:05; the code uses the 09:00:05 tick (`mcp/ghost_server.py:701`
  `[S]`). Fix S for the text. Accepting date-only values would change the assist arm's
  "published under 24h" wording, which is frozen.
- **A12-27 (P1, agent). The research reviewer is shown wrong times.** Timestamps without
  a zone are parsed in the server's zone and re-rendered in ET, so a 16:05 ET release
  reads as 11:05 and falls before the prior close; the reviewer answers "stale" and the
  claim is quarantined (`edge/research_worker.py:369-373`, `528`;
  `edge/research.py:150-151`) `[S; holds if the container clock is UTC]`. 156 such
  quarantines are recorded. Fix S.
- **A12-28 (not a bug). The two-a-day cap is part of the frozen spec**
  (`edge/contracts.py:171` `[L]`). Slots fill first-come in alphabetical order with no
  fall-through (`edge/intraday.py:45-50`, `432-441`, `474-476` `[S]`). It blocked eligible
  names on about 24 sessions. Changing it is a new version; notes propose an uncapped
  shadow arm.
- **A12-29 (operator decision). Retire flags are advice only**
  (`edge/promotion.py:97-100` `[L]`). `gap_and_go_orb` and `catalyst_breakout` are flagged
  and still trade paper. Stopping an arm means editing the spec tuples.
- **A12-30 (P2, agent). The miss review counts things it should not.** Its universe is
  any one-to-five letter ticker at $1 or more with $1M traded, so leveraged ETFs and
  reverse-split days count as missed movers; adjusted daily bars meet raw minute bars; the
  prior close is the first earlier weekday with data (`edge/pipeline.py:763-801`,
  `836-840`; `edge/miss_audit.py:180-213`) `[S]`. Fix S.
- **A12-31 (operator decision). Price coverage is an entitlement limit, not a bug.** The
  card needs an IEX trade from the current session no more than 30 minutes old; intraday
  needs an IEX minute bar from the last 5 minutes (`edge/pipeline.py:211-234`;
  `edge/intraday.py:390-395`; `edge/feeds.py:29-58`) `[S]`. Coverage was 5 of 36
  candidates on 12-04, and stale prices are flagged on about 40 of 51 sessions. A paid SIP
  feed is detected automatically, but it restarts every arm's sample, makes the sipref arm
  a duplicate of the main one, and contradicts spec text that names IEX. Plan the
  re-versioning before buying.
- **A12-32 (P1, agent). The code is looser than the frozen rule in two more places**
  `[S]`: no ex-dividend or split-day check (E5), and 20-day volume valued at the current
  price (E3). Card time, feed and classifier sit outside the spec hash.
- **A12-33 (not a bug). Identical orders filled at different times on 12-04.** Every arm
  uses one order builder and only `client_order_id` differs
  (`edge/broker_alpaca.py:65-78` `[S]`). The cause is the broker's paper simulation.
- **A12-34 (P2, agent). intraday_continuation@v2 shares v1's order and counts its fill.**
  The day's financial summary excludes shared results, but v2's own `actual` record counts
  them (`paper` view 12-04 `[L]`).

### D. Process, CI and repository

- **A12-35 (P1, operator and agent). CI on `main` has been red since 2026-09-26.** At
  `9a632b3` `test`, `integration` and `edge-alone` pass; `playwright-smoke` fails (the
  runner image cannot run the browser) and `release-gates` fails (expected commit not
  deployed; `CRON_SECRET` not available to the workflow) `[L]`. 153 of 610 pushes to
  `main` were green `[S]`. The release gates run after Railway has deployed, so they
  detect and cannot block (`.github/workflows/ci.yml:116-158` `[S]`). Railway does not
  wait for checks `[L]`.
- **A12-36 (P2, agent). No lint, type, dependency or secret-scan job.** The lint target
  covers `tests/` and five files, 1.4% of non-test lines; type-checking all production
  code gives 586 errors in 94 files `[S]`.
- **A12-37 (good, with gaps). Tests pass.** 3,556 passed, 0 failed, 71 skipped at
  `9a632b3` in 83 s; the isolated edge suite 734 passed `[L, from the run logs]`. The 71
  skips are database integration tests. Coverage is 70% overall and 47% for `wolf_app.py`;
  the startup function that wires every job runs 6 of its 671 statements under test `[S]`.
  Two test files try real calls to an outside site `[S]`.
- **A12-38 (P2, agent). 623 broad exception handlers outside tests swallow errors** `[S]`.
  The five worst: `wolf_app.py:1043`, `wolf_app.py:2626`, `core/portfolio_routes.py:374`,
  `core/degraded_mode.py:42` (degraded mode fails open) and `core/risk_discipline.py:299`
  (the daily-loss lock sees no trades on a database error).
- **A12-39 (P2, agent). Sprawl and dead code** `[S]`. `wolf_app.py` is 4,833 lines and its
  `lifespan` function 1,190. Modules with no production importer include
  `core/research_point_in_time.py`, `core/research_selector.py`,
  `core/research_promotion.py`, `config/settings.py`, `edge/risk.py` and `edge/cards.py`.
  `PROJECT_STATE.py` is a 279 KB log that nothing imports. 32 direct `yfinance` imports
  remain although `core/yfinance_client.py` bans them. Only 9 of 649 files ever added
  were deleted.
- **A12-40 (P2, agent). Unmerged work from September and November.** Open: #201
  (2026-09-16) and draft #251 (2026-11-06) `[L]`. Branches
  `codex/fix-browser-ci-runner-20261106` and `codex/browser-runner-20261106` each hold one
  unmerged commit aimed at the browser CI failure `[S]`.
- **A12-41 (note). Pull requests merge unreviewed.** Median open-to-merge is 2.7 minutes;
  15 sampled had no review `[S]`. This follows the operator's standing instruction; it
  means the `test` job is the only gate.
- **A12-42 (P2, agent). Stale and missing documents** `[S]`. `.claude/handoff/STATE.md`
  (2026-10-03) names an old live commit and says the Codex worker is disabled.
  `PROJECT_STATE.md` says Contract 70 is not falsified. The playbooks put the card at
  8:05 Central; the code issues it at 8:00. Three scheduled tasks (scoreboard card,
  independent picks, head-to-head grader) have no playbook file. The 2026-09-25 audit
  (`F01` to `F41`, `U01` to `U70`) has no report in the repository, 17 of its `U` findings
  are unfixed and unnamed, and three audits reuse `F` IDs.

### E. Records and scheduled agents

- **A12-43 (P1, operator and agent). Monitoring and reporting depend on one chat
  session.** All eight scheduled tasks fire into it `[L]`. Notes are missing for 11 of 52
  sessions (09-28 to 10-01, 10-06 to 10-08, 11-02 to 11-05) `[S]`.
- **A12-44 (P2, agent). The head-to-head and running scorecards live in an ephemeral
  folder.** It was wiped on 2026-11-23 and the per-day history before then is lost `[L]`.
  The comparison was never preregistered. Fix S: store them where the operator scoreboard
  is stored, or as notes.
- **A12-45 (P0, operator decision and agent). The 20-trade decision was not applied.** See
  3.5. `.claude/routines/reporter.md` step 3 asks for the win rate against 37.5% and the
  -$300 line but does not restate the frozen decision rule. Fix S: add the rule to the
  playbook. The operator decides whether v1 stops and v2 is written, or v1 continues as
  research only.
- **A12-46 (P2, agent). There is no cumulative paper P&L view** `[S]`. Fix S.
- **A12-47 (P2, agent). AI research spend exceeded the $4 daily cap on three days** `[S]`.
- **A12-48 (fixed here). The working branch used by the scheduled session was 14 commits
  behind `main`** `[L]`. It was restarted from `main` when this file was committed.

## 5. What worked and should be kept

- **The frozen rule and its discipline.** `core/gap_and_go.py` has one commit. Graders and
  classifiers are versioned, cohorts are kept apart, every rate carries an interval, and
  the control arm exists. The system reported unfavourable results without softening them.
- **Testing ideas on history first.** Two preregistered ideas failed their backtests and
  were never traded.
- **Pull-request-only flow since September** (74 direct pushes in August, 2 in September,
  none since) and an edge CI workflow that is green on 108 of 108 runs `[S]`.
- **The market-hours deploy freeze.** It blocked seven mid-session deploys as designed.
- **Careful order bookkeeping.** Client order IDs are stored before each post, a restart
  never doubles an order, partial entries are re-protected, and the last exit attempt
  never sells more than the account holds. On 12-04 all 13 broker orders reconciled.
- **Earlier audit fixes are real.** Eight high-severity fixes spot-checked at `9a632b3`
  were all present `[S]`.
- **Stability.** 28 days without a restart, no 5xx, flat memory.

## 6. Recurring issues

From the agents' notes, days flagged out of 51 sessions (one reviewer's count) `[S]`:

| Issue | Days | Status |
|---|---|---|
| Stale or missing IEX prices | about 40 | open; entitlement (A12-31) |
| Catalyst classifier errors | about 29 | open (A12-24) |
| Two-a-day cap blocking eligible names | about 24 | frozen (A12-28) |
| Simulated and broker outcomes differ | about 21 | open (A12-21) |
| Research budget, "stale" quarantines, reviewer auth | about 20 | partly fixed (A12-27, A12-47) |
| Connector re-authentication | 10 | resolved |
| v2 counting v1's fills | 8 | open (A12-34) |
| Routines late or restarted | 7 | open (A12-43) |

From the build history, 443 of 990 commits were fixes `[S]`. The largest themes: model
gates and thresholds 66, evidence and accounting 49, data feeds and rate limits 49, deploy
and runtime 39, user interface 38, scheduler timeouts 24, stale or mis-dated data 24, CI
and test isolation 23. The most reworked files: `wolf_app.py` (346 commits, 179 of them
fixes), `core/prediction.py`, `core/signal_engine.py`, `core/prices.py`,
`core/squeeze_monitor.py` and the five HTML pages. Within the edge system,
`edge/catalysts.py` took eleven corrective commits and `edge/paper.py` eight in 17 days.

Top reasons the miss reviews give for missed movers (41 notes) `[S]`: no-news or
reverse-split pumps, rightly rejected (41); liquidity floors (38, with real earnings
blocked in 14); stale IEX prices (37); short volume history (30); leveraged ETFs inflating
the count (29); catalyst lookup misses (20); the daily cap (17).

Agents wrote 18 research proposals. Two were backtested and failed. None of the other 16
has become an experiment.

## 7. Missing features and backlog

| Item | State | Blocker |
|---|---|---|
| Real-time full-market prices (SIP) | built, off | paid plan; needs arm re-versioning (A12-31) |
| Second news source (press wires, EDGAR) | not started | new arm or version (A12-25) |
| Risk gate on order placement; automatic pause | built, not connected | A12-19 |
| Automatic retirement of a failed arm | not started | operator decision (A12-29) |
| End-of-day flat check, uptime alert, backups | not started | A12-01, A12-06, A12-17 |
| Cumulative paper P&L view | not started | A12-46 |
| Borrow-fee and short-interest data | sources fail | no free source |
| Go-live gate as code (profit factor, drawdown) | partial | `promotion_v1` has neither test |
| A qualified model | none | model not qualified; core research-only |
| vwap_reclaim@v1 | not started | listed in the 10-03 handoff |
| Squeeze hunter calibration; squeeze ML v2 retrain | not started | needs 100 samples |
| Sentiment model, regime model, meta-labeler, options IV/GEX model | not started or partial | more data or paid history |
| Live broker path | not started | by design: live is never automatic |

Still open from earlier audits `[S]`: calibrated-confidence display (SE-2/SC-5), schema
migrations, CI as a deploy gate (`END_GAME.md:70-79`); confidence slope and the 15-minute
price cache from the June forensic audit (D-05, D-10); and the handoff items #57
(partial-fill paper test), #59 (missed-mover recall) and #63 (borrow-fee source).

## 8. Decisions that belong to the operator

1. Turn on database backups (A12-01).
2. The main rule after its failed 20-trade test: stop v1 and write v2, or continue as
   research only (A12-45).
3. Retire `gap_and_go_orb` and `catalyst_breakout` (A12-29).
4. Make the repository private (A12-02).
5. Buy the SIP feed, knowing every sample restarts (A12-31).
6. Add the `CRON_SECRET` repository secret so the release gates can run (A12-35).
7. Close the two credential items from October (A12-04).

## 9. Suggested order of work

1. **Protect:** A12-01, A12-02, A12-03, A12-06.
2. **Stop the self-inflicted load:** A12-08, then A12-07.
3. **Settle the main rule:** A12-45, A12-29.
4. **Close the exit and risk gaps:** A12-16, A12-17, A12-18, A12-19, A12-20.
5. **Fix what the experiments measure:** A12-24, A12-27, A12-21, A12-32, A12-34. Each of
   these starts a new cohort, so do them together.
6. **Process:** A12-10, A12-11, A12-35, A12-36, A12-40, A12-42, A12-44.

## 10. Limits of this audit

- The 71 database integration tests, the browser tests and the live release gates were
  not run.
- Secret values, and anything that needed a write to production, were out of bounds.
- Security findings are from reading code. None was exercised against the live site.
- Metrics cover 7 days; deployment logs older than 30 days had expired; deployments before
  2026-09-21 are only partly retrievable.
- Counts taken from the agents' notes are one reviewer's classification.
- Broker-side causes could not be determined (A12-33; the 12-03 differences in A12-21).
- Items marked `[S]` were not independently re-checked.

## 11. Re-running the main checks

- **Tests at the live commit:** `python -m pytest -q`, then
  `python -m pytest -q --noconftest tests/test_edge_*.py -k "not mcp_tool"`.
- **Risk module unused (A12-19):**
  `git grep -n -E "from edge import .*\brisk\b|edge\.risk\b|from \.risk\b" -- '*.py'`;
  only two files under `tests/` match.
- **`entity_match` unused (A12-24):** `git grep -n entity_match -- edge core`.
- **Frozen decision rule (A12-45):** `docs/gap_and_go_v1.md`, section "Decision at 20
  filled trades".
- **Backtest, control arm, experiments:** `ghost_edge_report` views `backtest`, `control`
  and `experiments`.
- **Backups (A12-01):** Railway's backup listing for the production database service.
- **Retrain timing (A12-08):** production logs filtered on `retrain` for the last Monday.
- **Repository visibility and CI:** the GitHub API for the repository, the `main` branch
  and the check runs on the head commit.
