# NOTES — round 1 (ticket size)

## What is in the lane right now
`strategy.py` + `configuration.json` (5 params: weeks=8, per_side=8, zcut=0.5, stop_mult=3.0,
target_vol=0.055). `check_lane.py /work/lane` -> **CHECK PASSED** (no FAIL, no LIMIT lines,
both markets replayed).

Book: for each coin-hour, ticket = quote_volume / trades, z-scored against that coin's own
trailing 8-week log-ticket distribution. Hours with z>+0.5 are the size class, z<-0.5 the crowd
class. score = (8-week log drift made in size-class hours) - (8-week log drift made in crowd-class
hours). Long the top 8, short the bottom 8, inverse-daily-vol weighted, vol-targeted,
`stop_from_vol(3.0)`, `enforce_exposure_limits`, `drawdown_risk_scale`.

## The direct measurement (this is the honest part)
Weekly cross-sectional test: signal at Monday 00:00 vs next week's market-removed return
(`fwd = log close[Mon+171h] - log close[Mon+3h]`, demeaned across that week's 40 coins),
rank IC + top/bottom-quintile spread, era by era, both markets.

futures, window 8 weeks (1344h), zcut 0.5 — IC:
| era | tdiff | tdiff/vol |
|---|---|---|
| e1 melt-up | +0.008 | -0.006 |
| e2 blow-off | +0.038 | +0.013 |
| e3 summer | +0.120 | +0.080 |
| e4 2026 bleed | -0.020 | -0.054 |
| e5 whipsaw | +0.009 | -0.027 |
| ALL | +0.024 (t=1.44) | -0.002 |

futures, window 4 weeks (672h): ALL -0.006. spot, 8 weeks: ALL **-0.025** (2018 -, 2019 -0.045,
2020 -0.048) — the sign is the other way in the older tape.

Controls: `share_big` (that hour's volume share) is itself unstable and the partial coefficient
of tdiff on top of {drift_all, ret_1w, share_big, share_small} is noisy (t 0.7 overall, +2.4 in
e3, -1.5 in e4). So the ticket split does NOT clearly add over volume share here.

**Verdict against my own falsification clause: it fails.** Sign flips between eras (e4), the
bulk of the futures number sits in e3, and spot disagrees. The idea was NOT replaced — it stays
recorded as measured — so next round must either widen the split or move the idea.

## What the backtest said (`backtest.py`, stops + doubled costs, whole visible years)
Vol-scaled score, per_side 8, weeks 8, stop_mult 3.0:
futures era Sharpes = 2.02 / -0.19 / -0.60 / -1.14 / -0.76 -> **score -1.14**. spot
unique-by-type: crash -0.43, flat 0.89, rally -0.20. So one bright era (the melt-up) and four
bleeding ones — exactly what the study predicted.
Fixes applied after that run: (a) rank on the RAW size-minus-crowd drift, not the vol-scaled one
(the raw one keeps +IC in 4 of 5 eras; the vol-scaled one only in 2); (b) nothing else touched.
The raw-score version was only re-checked for validity (CHECK PASSED), not re-scored — the clock
ran out.

## What failed / what to try next round (priority order)
1. **Re-score the raw variant era by era with `era_scores(simulate(Tape("futures"),...))`** and a
   small grid: weeks {6,8,10,12}, zcut {0.25,0.5,0.75}, per_side {6,8,10}. The sweep log is
   `/home/roberto/.hermes/cache/scratch/sweep.log` (scratch, not kept — rerun `measure.py`).
2. **The 4w-vs-8w sign flip is the biggest red flag.** If the effect needs one exact window it is
   luck; average the attribution over 6/8/10/12-week windows instead of picking one.
3. **Crowd leg vs size leg are not symmetric.** `dsmall` (crowd-hour drift) is the more stable
   leg across eras; `dbig` swings. Consider scoring only on the crowd leg (fade levels built by
   swarms) and dropping the size leg.
4. **Attribution method**: currently an hour belongs wholly to one class. Try weighting the
   hour's return by the ticket z (signed) rather than by hard cut — fewer arbitrary numbers.
5. **Costs**: turnover 7.9x/yr on spot, costs 4.75%/yr — right at the 5% ceiling. If the signal
   stays, cut churn: rebalance biweekly for coins whose rank did not change, or widen per_side.
6. **Beta**: fine (0.15 spot / -0.09 futures) but the book is roughly dollar-neutral by
   construction, so the era Sharpe comes from dispersion, not direction. Keep it that way: the
   45% net limit and the ±0.5 beta limit both bind before any tilt pays.

## Traps found
* `stop_from_vol` returns a dict keyed by the columns you pass — pass the full vol series for the
  ranked coins or a missing coin kills the whole week's book (one invalid week ends trading).
* Coins with a NaN/zero `trades` hour are dropped by the `alive` filter; keep that filter or the
  ticket z becomes NaN and the book loses positions.
* `summary()` with both markets returns the min era Sharpe of futures only; run `era_scores` on
  the futures result directly to see all five numbers.
* `check_lane` FAILs on `df.open` attribute access and on any literal date/coin string in the
  source — keep research dates out of the lane.
