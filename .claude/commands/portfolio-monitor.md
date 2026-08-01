# Portfolio Monitor — live watch on the deployed L/S portfolio bot

## Operating principle (read first)
**This skill is the canonical home for ALL monitoring + assistant intelligence on the trade bot.**
Every improvement we make — a new health signal, a smarter alert, a reconciliation check, a report,
an auto-recovery playbook — lands HERE (in this file + its helper scripts under `scripts/`), gets
committed, and is logged in the Changelog below. Intelligence compounds in one place instead of
scattering across sessions. When the user asks to "improve the monitoring/assistant," extend this
skill. Keep helper logic in committed scripts (testable, reusable) and keep this file the index +
playbook over them. The roadmap below is the living backlog; promote items into the workflow as we
build them and tick them off in the Changelog.

## HANDS-OFF MANDATE — NEVER interfere with the strategy (user directive 2026-06-22)
We are TESTING the strategy. It must run UNTOUCHED through wins AND losses. The monitor OBSERVES and
INFORMS; it NEVER intervenes in the trading.
- **NEVER** flatten, reduce, hedge, or otherwise alter positions in response to performance.
- **NEVER** run or recommend the kill-switch because of drawdown / a losing streak / an offside tilt.
  Overriding the strategy on a loss corrupts the test (the −23% drawdown budget exists to sit through
  exactly these). The kill-switch stays a MANUAL, user-only tool — the monitor never invokes or
  suggests it for performance reasons.
- **DRAWDOWN / PnL / tilt / turnover are TEST RESULTS, not alerts.** Report them in the daily digest
  and on request; do NOT treat them as something to act on. (A genuine DD=BREACH at the catastrophic
  20%-account band is still surfaced as INFORMATION, not a call to intervene.)
- The ONLY things that warrant an alert are TEST-INTEGRITY failures — the test isn't running correctly
  or the strategy isn't faithfully following the backtest: engine DOWN, traceback, order ERRORS,
  PARITY=DRIFT, CANDLE=BAD, a MISSED rebalance. Relaunching a crashed engine is PRO-test (it resumes
  the run and reconciles to the strategy's own target), so it's allowed — it is not interference.

## Run modes — PAPER vs TEST BINANCE vs LIVE (keep these distinct)
The bot can run in three modes; metrics mean different things in each, and the monitor must label
which one it's watching. NEVER conflate them.
- **PAPER (dry-run)** — no exchange. Fills are SIMULATED at the engine's reference price (close-proxy),
  so PnL is idealized and slippage is zero by construction. Good for decision-parity, not for cost.
- **TEST BINANCE (testnet, current deploy)** — REAL orders on Binance's testnet matching engine with
  FAKE money. Decisions, positions, balance, funding, rebalances are real-shaped — but testnet
  LIQUIDITY is thin/artificial, so FILL PRICES and SLIPPAGE are NOT representative of production.
  The effective fee rate IS real. This is a full smoke test of the integration, not a cost study.
- **LIVE** — real money + real liquidity. The only mode where slippage / fill-quality is the true
  number to trust. Tighten thresholds + run the pre-flight before this.
The monitor scripts auto-detect mode (creds + auth_base_url) and label output (e.g. `MODE=TESTNET`).
Treat testnet fill/slippage as INFO, never as an alert; on LIVE they become real alert sources.

## Mission
Keep a continuous, self-paced watch on the **live portfolio trading engine** (currently the
baseline-v3 long/short top-20 book on Binance **testnet**) and alert the user on **any unexpected
situation or error**. The bot rebalances every 8h; this skill verifies — from the **real Binance
API** — that it stays healthy between rebalances and that each rebalance fires cleanly.

Source of truth: **the live signed Binance API**, queried fresh every tick — never local cache.
Positions, unrealized PnL, balance, margin, liquidation come from `/fapi/v3/positionRisk`,
`/balance`, `/account`. Only "engine alive" (a `ps` check) and "last rebalance / errors" (parsed
from the engine log) are local — and correctly so, since they describe the *bot*, not the money.

## How to run a check
**Primary path (v14): read the OS-cron log.** A real crontab (`5,35 * * * *`) runs the 8-check tick
every 30 min 24/7 and appends timestamped blocks to `logs/portfolio_monitor_cron.log`. When prompted,
just read the latest block and report from it — the checks already ran, so DON'T also re-run the tick
(that double-logs an equity snapshot):
```
tail -n 40 /home/roberto/crypto-trade/.worktrees/quant-research/logs/portfolio_monitor_cron.log
```
Run the tick live ONLY if the newest log block is stale (>35 min old — cron may have missed), or when a
digest-push / engine-relaunch is needed (those still require the model). To run it live, use the ONE
committed wrapper (a single short command):
```
bash /home/roberto/crypto-trade/.worktrees/quant-research/scripts/portfolio_monitor_tick.sh
```
`scripts/portfolio_monitor_tick.sh` `cd`s into the worktree, sets PATH, sources the testnet creds,
exports `BINANCE_AUTH_BASE_URL`, then runs healthcheck → candle → parity → digest → drawdown →
fill-quality → trend → turnover in order (stderr `UserWarning`/`warn` filtered). **Always use this
one-liner, not the long inline `&&` chain** — the multi-line chain intermittently mis-rendered as a
malformed tool call (a stray `<invoke>` block leaked to the user AND the checks silently skipped that
tick). The short single command is robust to that glitch. See Changelog v13 (2026-07-13).

<details><summary>Equivalent expanded form (what the wrapper runs)</summary>

```
cd /home/roberto/crypto-trade/.worktrees/quant-research \
  && export PATH="$HOME/.local/bin:$PATH" \
  && set -a; source ~/.binance_testnet_env; set +a \
  && export BINANCE_AUTH_BASE_URL="https://testnet.binancefuture.com" \
  && uv run python scripts/portfolio_healthcheck.py \
  && uv run python scripts/portfolio_candle_check.py \
  && uv run python scripts/portfolio_parity_check.py \
  && uv run python scripts/portfolio_digest.py \
  && uv run python scripts/portfolio_drawdown_check.py \
  && uv run python scripts/portfolio_fill_quality.py \
  && uv run python scripts/portfolio_trend_alerts.py \
  && uv run python scripts/portfolio_turnover_ledger.py
```
</details>
All checks are READ-ONLY and DON'T COMPETE with the trade loop: they read CSVs / the log / the
testnet-signed endpoints, while the engine's heavy 8h refresh hits PRODUCTION klines+funding (a
different host/rate-limit pool), and nothing here touches the engine's SQLite DB. Avoid running the
heavy parity check in the ~5min right at an 8h boundary (engine mid-refresh) — the 45min cadence
naturally does.
- `portfolio_healthcheck.py` → `STATUS: OK|ALERT` + positions summary + `FLAG:` lines (fast, API-only).
- `portfolio_candle_check.py` → `CANDLE: OK|BAD` (fast, CSV-only). BAD = a forming (incomplete) candle
  leaked into the signal data, or the data is stale (missed refresh). Guards the "close must be a
  COMPLETE candle, never the forming one" invariant.
- `portfolio_parity_check.py` → `PARITY: OK|DRIFT` (loads the universe + recomputes the strategy
  target; ~20s). DRIFT = the live book no longer matches what the strategy says it should hold.
- `portfolio_digest.py` → appends an equity snapshot to `data/portfolio_equity.csv` (the equity
  curve) and prints a 24h PnL digest (realized / funding / commission / unrealized, per-name) +
  `DIGEST_DUE: yes|no`. Not an alert source — it's the periodic report (see Daily digest below).
  RUN IT BEFORE the drawdown check so the latest equity snapshot is logged first.
- `portfolio_drawdown_check.py` → `DD: OK|BREACH` from the equity curve. Reports ACCOUNT DD (raw
  testnet equity vs peak, liquidation-relevant) AND STRATEGY-EQUIV DD (cumPnL/notional, comparable to
  the backtest −23%). **The strat-equiv number RE-PRICES testnet funding at production rates** —
  testnet funding is an artifact (ESPORTS pinned at the −3.75%/8h cap on testnet vs ~+0.05% on prod),
  and the backtest charges production funding, so the live number must too or it isn't comparable.
  Re-pricing is sourced fresh from the testnet income API + production funding rates via
  `portfolio_funding_real.py::repriced_funding` (read-only; prod rates on `fapi.binance.com`, separate
  host from testnet trading). Falls back to raw testnet funding + a `[funding-correction UNAVAILABLE…]`
  note if creds/network are absent. BREACH = account DD >20% or prod-funding strat-equiv DD worse than
  backtest×1.5.
- `portfolio_fill_quality.py` → `FILLQUAL: OK|INFO|n/a` + `MODE=PAPER|TESTNET|LIVE`. Effective fee
  rate (real in every mode; ~5bps expected) + adverse slippage vs the close-proxy reference. On
  TESTNET slippage is flagged NON-REPRESENTATIVE (INFO, never an alert); on PAPER it's n/a (simulated
  fills); on LIVE large adverse slippage or a fee-rate far above ~5bps IS an alert.
- `portfolio_trend_alerts.py` → `TREND: OK|WATCH` from the equity curve — slow bleeds the per-tick
  thresholds miss (equity down >5%/2h, margin down >30%/2h) + "what changed since last tick". CSV-only.
- `portfolio_turnover_ledger.py` → `TURNOVER: OK|SPIKE`. Parses the log into a per-rebalance ledger
  (`data/portfolio_turnover.csv`); confirms low live turnover (~1-4 legs/rebal steady-state, under the
  backtest's ~18 since live skips sub-$5 dust); SPIKE = a non-cold-start rebalance with many legs.
Filter stderr noise with `| grep -vE "UserWarning|warn"`. Per the HANDS-OFF mandate, the ALERT set is
TEST-INTEGRITY only: `STATUS=ALERT` (engine down / traceback / order ERRORS / missed rebalance / zombie
reappear), `CANDLE=BAD`, `PARITY=DRIFT` (not near-boundary-transient). These mean the test isn't running
right or the strategy isn't tracking the backtest → investigate/fix (fixes that resume the run, never
position changes) + PushNotification. `DD=BREACH`, `TURNOVER=SPIKE`, `TREND=WATCH`, `FILLQUAL` are
OBSERVATIONAL test-results — report in the digest / on request, do NOT act on them and do NOT push a
"consider flattening" alert. (Concentration/gross/margin: surface only as info; never act.)

## Emergency & cutover tools (on-demand, NOT per-tick)
- **Pre-flight** (`scripts/portfolio_preflight.py`) → `PREFLIGHT: GO|NO-GO`. Run before the live-money
  cutover: checks creds/mode, balance ≥ 1.5× est. margin, baseline-v3 tag, fresh data, sane ~top-20
  target. Read-only.
- **Kill-switch** (`scripts/portfolio_killswitch.py`) → emergency halt. DRY-RUN by default; `--confirm`
  STOPS the engine FIRST then flattens every position (reduceOnly). **USER-ONLY.** Per the HANDS-OFF
  mandate the monitor NEVER runs it and NEVER recommends it for performance/drawdown — the strategy is
  being tested and must run untouched. It exists solely for the user to invoke manually if they choose,
  or for a genuine operational emergency the user directs.

## Daily digest (PnL attribution)
`portfolio_digest.py` runs every tick to log the equity snapshot (cheap). When its output shows
`DIGEST_DUE: yes` (first tick of a new UTC day), **PushNotification the digest block** to the user
(equity + 24h Δ, realized/funding/commission/net, top winners/losers), then run
`uv run python scripts/portfolio_digest.py --mark-pushed` so it only fires once per day. On
`DIGEST_DUE: no`, do nothing with it (the snapshot was already logged). The equity CSV builds the
curve; after 24h of snapshots the "24h Δ" populates. NOTE early realized/commission numbers are
inflated by deploy/debug churn (flatten + re-enter); steady-state commission is near-zero (the band +
eligibility-exit keep turnover low).

## What the health check verifies (`scripts/portfolio_healthcheck.py`)
- **engine alive** — the `run_portfolio_testnet.py` process is running (`ps`).
- **log scan** — any `Traceback`; the last rebalance `as_of` + `orders placed/errors`.
- **positions (LIVE API)** — count, gross $, net $, max single-name concentration, and whether any
  delisted/zombie name (TOMO/BLZ) reappeared.
- **balance/margin (LIVE API)** — wallet balance + available margin (liquidation headroom).
- **unrealized PnL (LIVE API)** — Binance's own `unRealizedProfit`, summed (matches account total).

## ALERT conditions (investigate → fix if safe → PushNotification the user)
- **engine DOWN** (process not running) — relaunch (see below) and notify.
- **Traceback** in the log.
- **NEW order errors** — `last_errs > 0` on the most recent rebalance (find the failing leg in the
  log; the usual causes are already fixed — stepSize floor (-4023) and post-floor min-notional
  (-4164) — so a new error means a genuinely new condition).
- **Concentration > 30%** of gross in one name.
- **Gross outside $5–12k** (the $10k-equity × ~0.70–0.85 vol-target band).
- **TOMO/BLZ (delisted) reappear** in the book — the eligibility-exit should keep them out.
- **Margin avail < $200** — liquidation risk.
- **MISSED rebalance** — UTC time is well past an 8h boundary (00/08/16 UTC) but `last_rebal`
  hasn't advanced to it. Check the log tail for a stuck refresh / traceback.
- **PARITY=DRIFT** — the live book diverges from the strategy target: a `MISSING` name (failed
  entry), `EXTRA` (failed close), `WRONGSIDE`, or `MISSIZED` leg. The real correctness alarm —
  means the bot is NOT holding what v3 says. (If the line says "NEAR 8h boundary, likely transient,"
  the engine is mid-rebalance — re-check next tick before alerting.)
- **CANDLE=BAD** — `FORMING-CANDLE LEAK` (an incomplete candle is in the signal data — a look-ahead
  bug; the fetcher should have dropped it) or `STALE data` (freshest complete candle >9h old → the
  engine missed a refresh). Either breaks backtest parity at the data layer — investigate the
  fetcher / refresh immediately.

## BENIGN — do NOT alert
- `skipped > 0` dust legs (sub-$5 after stepSize floor — correctly skipped).
- Mild net-short (or net-long) tilt — the trend+carry signal isn't dollar-neutral by construction.
- Small uPnL swings (a few $ to low tens on an ~$8k book = normal mark-price noise).
- `last_rebal` not yet advanced when the next 8h boundary hasn't passed **in UTC** (the schedule
  display is local TZ, often +2h; the health check `checked` line is UTC — trust the UTC one).
- The frozen TNSR ~$0.16 dust position (too small to close under the $5 min; harmless).

## Response protocol each tick
1. Run the check.
2. **STATUS=OK** and `last_rebal` consistent with UTC → print a COMPACT STATS summary (the user wants
   visibility into a healthy loop, not silence), then reschedule the next tick. The compact summary is
   2–4 lines: the STATUS/positions/gross/net/uPnL/balance/avail line from the health check, a one-line
   CANDLE+PARITY status, the current account + prod-funding strat-equivalent DD, and the 24h Δ if available. Keep it
   tight — this is a heartbeat, not the full 8-check dump. Do NOT use PushNotification for a healthy
   tick (no phone ping); just print the summary as normal output. Reserve the full detail + a ping for
   the ALERT case.
3. **STATUS=ALERT** → read the log tail (`tail -30 logs/portfolio_testnet_v3.log`), diagnose, fix if
   it's safe and within established patterns, print the compact summary PLUS the alert detail, then
   **PushNotification** the user with what happened + what you did. Reschedule.
4. Don't spam ALERT pings: one ping per *state*, not per tick. If an alert persists across ticks and
   you've already notified + can't safely auto-fix, wait for the user. (The compact stats summary on
   healthy ticks is fine to repeat each tick — it's informational, not a notification.)

## Engine-down recovery (relaunch)
```
cd /home/roberto/crypto-trade/.worktrees/quant-research
export PATH="$HOME/.local/bin:$PATH"; set -a; source ~/.binance_testnet_env; set +a
export BINANCE_AUTH_BASE_URL="https://testnet.binancefuture.com"
rm -f data/portfolio_testnet.db    # fresh DB -> re-reconciles vs ACTUAL exchange positions on start
PYTHONUNBUFFERED=1 uv run python run_portfolio_testnet.py > logs/portfolio_testnet_v3.log 2>&1 &
```
On restart the engine reads the **actual** book from the exchange (`get_positions`), recomputes the
v3 target, and trades only the diff — so a relaunch is safe and self-reconciling. First refresh
takes ~5–7 min (540-coin klines+funding) before the first rebalance line appears.

## Self-paced loop (how to keep watching)
This is a self-pacing monitor, not a cron. On each tick, after handling the check, call
**ScheduleWakeup** with `delaySeconds` ~2700 (the 8h rebalances are the key events; ~45-min checks
catch them and liveness in between) and `prompt` = the same monitor instruction verbatim so the
next firing repeats it. To **stop**, the user says so — then omit the ScheduleWakeup and mark
task #189 done. Keep the cadence at 2700s unless the user asks for tighter/looser watch.

## Key files & facts
- Health check: `scripts/portfolio_healthcheck.py`
- Drawdown check: `scripts/portfolio_drawdown_check.py` — strat-equiv DD/cumPnL re-prices testnet
  funding to production via `scripts/portfolio_funding_real.py::repriced_funding` (account DD stays raw).
- Engine runner: `run_portfolio_testnet.py` (equity $10k, leverage 3x, db `data/portfolio_testnet.db`)
- Log: `logs/portfolio_testnet_v3.log` · Creds: `~/.binance_testnet_env` (testnet keys only)
- Data path = **production** klines/funding (`fapi.binance.com`); **orders/positions = testnet**
  (`testnet.binancefuture.com`). Real market data, fake-money execution.
- Strategy = baseline-v3 (trend+carry walk-forward-λ + hysteresis δ=0.010 + eligibility-exit K=2),
  tag `portfolio-baseline-v3`. Parity is bit-exact vs the backtest (reconcile_live + parity test).
- Going to **real money**: swap `--testnet`/keys for production, seed `data/live.db`; same recipe.
  Tighten the watch cadence and re-confirm the ALERT thresholds before that step.

## Intelligence roadmap (the living backlog — build these into the skill over time)
Prioritized; each becomes a committed helper script + a section here when built.
1. **Parity / drift check (HIGH).** ✅ DONE 2026-06-21 — `scripts/portfolio_parity_check.py`.
1b. **Candle-integrity check (HIGH).** ✅ DONE 2026-06-21 — `scripts/portfolio_candle_check.py`
   (signal close must be a COMPLETE candle, never the forming one; + staleness).
2. **PnL attribution + daily digest (HIGH).** ✅ DONE 2026-06-21 — `scripts/portfolio_digest.py`
   (realized/funding/commission/unrealized, per-name, equity snapshots, once-a-day digest).
3. **Drawdown / equity-curve tracking.** ✅ DONE 2026-06-21 — `scripts/portfolio_drawdown_check.py`
   (account DD + strategy-equiv DD vs backtest −23%; BREACH alert).
4. **Fill-quality / slippage tracking.** ✅ DONE 2026-06-21 — `scripts/portfolio_fill_quality.py`
   (MODE-AWARE: paper=n/a, testnet=INFO non-representative, live=real; fee rate + adverse slippage).
5. **Trend-aware alerts.** ✅ DONE 2026-06-21 — `scripts/portfolio_trend_alerts.py`.
6. **Turnover / cost ledger.** ✅ DONE 2026-06-21 — `scripts/portfolio_turnover_ledger.py`.
7. **Live-money pre-flight + kill-switch.** ✅ DONE 2026-06-21 — `scripts/portfolio_preflight.py`
   + `scripts/portfolio_killswitch.py` (stop-engine-first, reduceOnly flatten, --confirm).
ROADMAP #1–#7 COMPLETE. Future ideas: per-name funding-carry attribution, regime/vol dashboard,
auto-recovery escalation ladder, a live-vs-backtest tracking-error report.

## Changelog (tick off as we build)
- **2026-08-01 v17** — WATCHDOG NETWORK-READINESS GATE (user: "computer restarted" — recurring). On a
  machine restart the watchdog cron (`*/5`) can fire BEFORE DNS/network is up. The v16 watchdog then
  launched the engine straight into a DNS outage (`ConnectError: Temporary failure in name resolution`),
  which wedged the engine's httpx client in a flaky half-state: it refreshed klines (512 ok) but never
  completed the boundary rebalance — so it **missed the 16:00 rebalance** while showing engine=up. Manual
  clean restart (network healthy) caught it up fine, but the gap is real. FIX: `portfolio_engine_watchdog.sh`
  now runs a **network-readiness gate** before relaunching — `getent hosts` for both fapi + testnet AND a
  `curl /fapi/v1/ping` (weight 1, NO 418 risk; NOT klines) must succeed, else it logs `NETWORK NOT READY —
  deferring restart` and waits for a later 5-min cycle to start the engine cleanly. Prevents the
  wedge-on-restart entirely. Also reinforced the pkill lesson: NEVER `pkill -f run_portfolio_testnet.py`
  (self-matches your own shell → exit 144, kills the command); kill by PID via `pgrep -f "run_portfolio[_]testnet"`
  (bracket trick breaks the literal self-match). And the monitor tick can HANG during a network outage
  (API unreachable) — use a per-script `timeout 40` guard when the network may be flaky, and check the
  fast healthcheck alone rather than the full 8-check tick (the parity check is the slow one).
- **2026-07-14 v16** — ENGINE WATCHDOG + "DON'T TRUST AD-HOC ps" LESSON (user: "check everything is
  running, computer restarted"). The reboot killed the engine (crond + crontab survived; OS-cron
  monitoring never stopped). Two things came out of the recovery:
  **(a) `scripts/portfolio_engine_watchdog.sh`** — cron every 5 min; if
  `pgrep -f "python3 run_portfolio_testnet.py"` finds nothing, it relaunches the engine with **`setsid`**
  (own session/process group) and `flock` single-flight (never double-launches). Rationale: anything
  launched from a Claude tool call lives in that call's process group and can be REAPED on cleanup, and a
  reboot kills it outright — so a hand-launched engine is never durable. The engine now self-heals within
  5 min of any death, with zero dependence on a Claude session. Engine restart is PRO-test (resumes the
  run, reconciles to the strategy's own target from the exchange) — NOT interference, so automating it is
  consistent with the HANDS-OFF mandate.
  **(b) HARD LESSON — never trust an ad-hoc `ps aux | grep` for engine liveness.** It produced TWO FALSE
  NEGATIVES this session. The first made me launch a SECOND engine while the first was still alive (two
  engines briefly trading one testnet account — caught and killed before the 00:00 rebalance, no
  double-fills). The second had me declare "engine DOWN" when it had been up the whole time. **The
  authoritative liveness signal is `portfolio_healthcheck.py`'s `engine=up/down`** (as logged every 30 min
  by the OS-cron tick) — cross-check the cron log's STATUS lines before EVER concluding the engine is down,
  and never launch a second engine without first confirming via the healthcheck + `pgrep`.
- **2026-07-13 v15** — SLOWED THE CLAUDE AUTO-PROMPT TO 4h (user chose "Slow the auto-prompt to 4h"
  after v14). The residual garbled `<invoke>` flicker wasn't the checks — it was the every-30-min Claude
  cron auto-prompting the model to check, forcing a tool-call emission each time (where the model-side
  glitch lives). Since v14's OS cron now does the real monitoring every 30 min 24/7, the Claude prompt
  is just the periodic-summary + digest-push layer and doesn't need 30-min cadence. Rescheduled the
  durable cron `3a8e58a8` from `7,37 * * * *` → `7 */4 * * *` (every 4h at :07 — 00/04/08/12/16/20 UTC,
  hits near each 8h rebalance and catches the new-UTC-day digest at 00:07). ~8× fewer model emissions →
  the flicker becomes rare instead of every few hours. Done in BOTH places: in-session (CronDelete
  `3a8e58a8` + CronCreate session-only `1d8859a0` at 4h) AND durably (rewrote worktree
  `.claude/scheduled_tasks.json` `3a8e58a8.cron` = `7 */4 * * *` for future launches). OS cron
  (`5,35 * * * *`) is unchanged and remains the reliable 24/7 executor; on a Claude tick, read the cron
  log (v14 protocol) rather than re-running.
- **2026-07-13 v14** — OS-CRON BACKSTOP (user: "again this [malformed `<invoke>`/`court` block] … fix it
  please" — after v13's one-shot script the stray text still flickered). Root cause is a MODEL-side
  tool-call emission glitch (wrong tag namespace), not any file — so no script edit can guarantee it
  stops. v13 shrank the blast radius (short command, trivial re-fire, checks never actually broke) but
  couldn't remove the glitch from the loop. v14 removes the model from the reliability path entirely:
  a real OS crontab (`5,35 * * * *`, offset from the Claude cron at :07/:37) runs
  `scripts/portfolio_monitor_cron.sh` → which runs the 8-check tick and appends a timestamped block to
  `logs/portfolio_monitor_cron.log` (rolling, last ~2000 lines). Now the checks + equity snapshots fire
  every 30 min 24/7 regardless of whether a session is open or the model glitches. **New response
  protocol when prompted:** read the latest block of `logs/portfolio_monitor_cron.log` (`tail`) and
  report from it — do NOT also re-run the full tick (avoids a double equity snapshot). Only run the tick
  live if the newest log block is stale (>35 min old) or a digest-push / engine-relaunch is needed (those
  still require the model). cron confirmed RUNNING in WSL (`pgrep -x cron`). The intelligent layer
  (digest push, engine-down relaunch, diagnosis) stays with the model; only the routine execution moved
  to OS cron.
- **2026-07-13 v13** — ONE-SHOT TICK SCRIPT (user: "seeing [a stray `<invoke>`/`court` block] from time
  to time, please fix it"). The per-tick suite was a long inline multi-`&&` command typed by hand every
  ~30 min; that long command intermittently mis-rendered as a MALFORMED tool call — a stray
  `<invoke>`/`court` block leaked to the user AND that tick's checks silently didn't run. Root cause is
  the fragility of hand-emitting a long repeated command, not any engine/cron fault. Fixed by wrapping
  the whole 8-check suite into a committed `scripts/portfolio_monitor_tick.sh` so each tick is ONE short
  command (`bash …/scripts/portfolio_monitor_tick.sh`) — robust to the glitch. Script cd's to the
  worktree, sets PATH, sources testnet creds, exports auth URL, runs the 8 checks in order with
  `UserWarning`/`warn` filtered. "How to run a check" now documents the one-liner (expanded form kept in
  a `<details>`). Behavior identical; only the invocation shape changed. Engine + cron were never
  affected — a glitched tick just skipped one 30-min read; the next clean tick caught up.
- **2026-07-09 v12** — FUNDING-CORRECTED STRAT-EQUIV DD (user: "cumPnL must exclude the funding rates
  from testnet"). The strat-equiv DD / cumPnL was built from raw testnet equity, which INCLUDES testnet
  funding — an artifact that dwarfs the signal (testnet −$155 vs production +$7 over 15d; ~⅔ of the
  reported −$228 cumPnL, sign-flipped, almost all ESPORTS pinned at the testnet funding cap). Fixed:
  `portfolio_drawdown_check.py` now RE-PRICES testnet funding at production rates for the strat-equiv
  path only (account DD stays raw testnet equity — that's the real account). Refactored
  `portfolio_funding_real.py` to expose `repriced_funding(since_ms)` sourcing FUNDING_FEE from the
  LIVE testnet income API (paginated, fresh — NOT the stale cost ledger that only updates when
  portfolio_cost_tracker.py runs) and re-pricing each at the production rate. Result: strat-equiv maxDD
  12.4%→10.4%, cumPnL −$228→−$63 — the strategy is ~3× better on endpoint PnL than the raw number
  showed. Graceful fallback to raw + `[funding-correction UNAVAILABLE…]` note if creds/network absent.
  Choice was re-price-to-production (not exclude-entirely) so it stays apples-to-apples vs the backtest.
- **2026-07-09 v11** — VISIBILITY (user: "I haven't seen any information on the output, show some
  stats from time to time"). The OK-tick default was "stay quiet (no ping)" → a healthy loop produced
  no visible output, so the user couldn't tell it was running. Changed the response protocol: every
  STATUS=OK tick now prints a 2–4-line COMPACT STATS summary (health line + candle/parity status + DD
  + 24h Δ) as normal output — a heartbeat, not a phone ping. PushNotification is still reserved for
  the ALERT case only. Loop is now a durable 30-min cron (`7,37 * * * *`) instead of the
  ScheduleWakeup self-paced loop (the /loop dynamic runtime is off in this session); checks only fire
  while Claude is open/idle.
- **2026-06-23 v10** — TESTNET HYBRID (user: 'real trades on testnet, only the ones we can't
  trade should be paper; testnet only mode'). Reverted full-paper; back on testnet ($4k/1x) but
  the engine now holds the FULL strategy book and PAPERS venue-untradable coins instead of
  skipping them: 19 real orders + ALLO papered (log 'orders placed=N papered=P skipped=M
  errors=K'; papered=1 is NORMAL, not an error). held_w=20 names; exchange=19 real; parity OK
  (live 19 vs target 20 = ALLO venue-excluded). Monitor = the 8 testnet checks again (the paper
  run_portfolio_paper mode + portfolio_paper_status stay available for full-paper). LIVE mode
  papers nothing (production lists all coins).
- **2026-06-23 v9** — PAPER mode (user: 'do paper trading, keep the same positions as the
  strategy'). Switched the v1 portfolio off testnet onto dry-run: `run_portfolio_paper.py`
  (dry_run, \$10k canonical, db=data/portfolio_paper.db, log=logs/portfolio_paper.log). The
  paper book == the strategy's deployed book by construction (all 20 names incl venue-untradable
  ALLO; zero slippage; no -1121/-4164). PAPER monitor = `scripts/portfolio_paper_status.py`
  (engine alive + held_w==strategy target parity + paper PnL = eligexit_net compounded from
  launch x equity) + `portfolio_candle_check.py`. The 8 testnet/exchange checks DON'T apply in
  paper (no account). Earlier survivorship/TradFi/-1121 fixes (747a22ce/a3eda65a) still apply.
- **2026-06-22 v8** — HANDS-OFF mandate (user: "never interfere, we need to test this"). The
  monitor now OBSERVES + INFORMS only; never flattens/recommends the kill-switch on drawdown.
  Alert set narrowed to TEST-INTEGRITY (engine/parity/candle/errors); DD/PnL/tilt/turnover are
  observational test-results (digest only). Kill-switch is user-only. Drawdown is expected.
- **2026-06-22 v7** — calibration fix: turnover SPIKE threshold 15 -> 30 + cold-start = first row
  only. The 15 threshold false-fired on normal ~16-18-leg active rebalances (backtest averages
  ~18 tickets/candle; live steady-state confirmed ~18). No real issue — a monitor false positive
  caught + fixed live. Turnover parity is GOOD (live ~18 ≈ backtest ~18).
- **2026-06-21 v0** — initial skill: live-API health check (`scripts/portfolio_healthcheck.py`),
  STATUS OK|ALERT, threshold alerts, benign list, engine-down relaunch, self-paced ScheduleWakeup
  loop. Deployed against baseline-v3 on testnet ($10k/3x). Task #189.
- **2026-06-21 v1** — roadmap #1: **parity/drift check** (`scripts/portfolio_parity_check.py`).
  Recomputes the v3 strategy target (same code + close-proxy forming) and compares per-name to the
  LIVE book; flags MISSING / EXTRA / WRONGSIDE / MISSIZED, tolerates price-drift + dust, notes 8h
  boundary transients. Monitor now runs health + parity each tick; either ALERT or DRIFT pings.
- **2026-06-21 v6** — roadmap #5 **trend-aware alerts** (`portfolio_trend_alerts.py`), #6 **turnover
  ledger** (`portfolio_turnover_ledger.py`), #7 **pre-flight + kill-switch** (`portfolio_preflight.py`
  + `portfolio_killswitch.py`, stop-engine-first reduceOnly flatten). User constraint baked in: all
  checks read-only + non-competing with the trade loop (CSV/log/testnet-signed; engine uses production
  klines pool + its own DB). Monitor now runs 8 checks/tick; preflight+killswitch are on-demand.
  ROADMAP #1–#7 COMPLETE.
- **2026-06-21 v5** — roadmap #4: **fill-quality / slippage** (`scripts/portfolio_fill_quality.py`
  + read-only `auth_client.get_user_trades`), MODE-AWARE per the user's paper-vs-testnet-vs-live
  distinction. Reports effective fee rate (real everywhere, ~5bps expected) + adverse slippage vs the
  close-proxy reference; testnet slippage flagged NON-REPRESENTATIVE (INFO, not an alert); paper=n/a;
  live=real alert source. Verified live: MODE=TESTNET, fee 3.9bps (vs 5bps assumed), slippage +28.5bps
  correctly flagged testnet-noise. Added the "Run modes" section. Monitor now runs 6 checks/tick.
- **2026-06-21 v4** — roadmap #3: **drawdown / equity-curve tracking**
  (`scripts/portfolio_drawdown_check.py`). Reads the logged equity curve; reports account DD (vs peak)
  + strategy-equiv DD (cumPnL/notional, comparable to backtest −23%); BREACH alert on account DD >20%
  or strat-equiv worse than backtest×1.5. Monitor now runs 5 checks/tick. Account DD is
  leverage-amplified vs the backtest DD (testnet account < $10k notional) — both reported.
- **2026-06-21 v3** — roadmap #2: **PnL attribution + daily digest** (`scripts/portfolio_digest.py`
  + read-only `auth_client.get_income`). Logs an equity snapshot each tick to
  `data/portfolio_equity.csv`; reports 24h realized/funding/commission/unrealized PnL attributed
  per-name from `/fapi/v1/income`; pushes a digest once per UTC day (DIGEST_DUE flag + --mark-pushed).
- **2026-06-21 v2** — roadmap #1b: **candle-integrity check** (`scripts/portfolio_candle_check.py`),
  per the user: the signal close must always be a COMPLETE candle, never the forming one. Verifies no
  forming candle leaked into any coin CSV (close_time > now) + data isn't stale (missed refresh).
  Confirmed clean live (667 coins, 0 leaks). Monitor now runs health + candle + parity each tick.
  GUIDING MANDATE (user): make the bot run as close as possible to the backtest, solve any unexpected
  issue, be the user's eyes when away — contribute proactively, every improvement lands in this skill.
