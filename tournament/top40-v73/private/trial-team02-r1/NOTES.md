# NOTES — round 1 (idea: "How many people it took to move a coin")

## Status
Book passes `/work/kit/check_lane.py` (both markets, no invalid weeks, no limits broken).
Idea kept, not replaced: the effect exists in the graded market after the required
stripping, but it is weak and its size differs by season.

## The factor (strategy.py)
Per coin, only against its own history, trailing up to Monday 00:00:
- `f = log( (quote_volume/trades)_recent / (quote_volume/trades)_base )` — dollars per trade
- `g = log( (trades per 1% hourly move)_recent / (trades per 1% move)_base )` — crowd per unit move
- raw score `= f - crowd_weight * g`, recent = 3 weeks, base = 26 weeks
- weekly cross-section: residualise the score on the coin's own past 1w/2w/4w log returns,
  its hourly vol and log dollar volume (the falsification clause), then long the top 8
  residuals and short the bottom 8, inverse-daily-vol within sides, equal sides,
  vol target 5.5%/yr (realised 6.7%), stops = 4 x weekly vol (clipped to the 18% max),
  `drawdown_risk_scale` applied.
Config has exactly the 5 allowed numbers. Extra switches exist in code as construction
details with fixed defaults: `base_weeks=26, buffer=1.0(off), health=0(off), smooth=0(off),
dispgate=0(off), window_spread=0(off)` — all swept, none kept (see below).

## Measurement (measure.py, diag.py, cand.py, fund.py; factors in factor_*.pkl)
Quintile spread of the NEXT week's market-neutral return, block by block, after stripping
own 1-4w return, vol, dollar volume:
- `resf - resg` (crowd weight 1): +1.16, +0.80, -0.24, +0.31, -0.37 %/wk, max block share 40%.
- `resf` alone: positive in 4/5 blocks but only ~0.3%/wk and 62% of it in block 1.
- `-resg` alone: unstable (2/5) — the crowd leg needs the dollars-per-trade leg, and vice versa.
- Factor moves INSIDE coins (week-to-week rank persistence moderate) → it is flow, not a
  fixed coin property, so the falsification clause is respected.
Conclusion: effect real but thin in the graded market; sign unstable in spot 2018-20
(no perps, no leveraged crowd) — consistent with the mechanism story, but it means the
edge is younger than the tape.

## Simulation, official-cost replay (backtest.py)
Chosen config `recent_weeks=3, crowd_weight=2, per_side=8, stop=4, target=0.055`:
- futures era Sharpes **[+1.18, +0.62, +0.16, -0.32, +0.51]**, mean 0.43, sd 0.52, score **-0.13**;
  vol 6.7%, drawdown 7.7%, turnover 7.7/yr, costs 2.6%/yr (already doubled), 641 stops,
  beta -0.001, breadth 15.1, 0 invalid weeks. By type: crash 0.26, flat 0.18, rally 1.19.
- spot 2018-20: Sharpe 0.09 (by type crash +0.15, flat +0.26, rally -0.71). Not graded
  by blocks, but a warning that the pre-perp crowd did not behave the same way.

## What was tried and did NOT survive (all futures era Sharpes)
- `recent_weeks=4` (previous round's book): [+1.38 +0.46 +0.72 -0.65 -0.27], score -0.48.
  The 3-week window is the single improvement kept: 4-week drifts toward momentum.
- `recent_weeks=2` [+1.27 +0.23 +0.37 -0.82 -0.61] and `=5`, `=6`: worse. Window is a
  broad optimum only in the 3-4 range; results move ±0.2 Sharpe per block → noise level.
- `crowd_weight=0` (dollars per trade only): [-0.57 -1.91 -0.62 -1.83 -0.51], score -1.80.
  The crowd leg IS the mechanism; `cw=1`: score -0.76, `cw=3`: -0.61. Keep 2.
- `buffer=1.6/1.75` (hysteresis, keep names inside a wider band): cuts turnover 7.7→5.5/yr
  but pushes block 4 to -1.0/-1.9. Rejected: stale names are exactly what the flow says to drop.
- `health=1` (`factor_health_scale` on the book's own marked-to-market weekly P&L): cuts
  vol to 4.9% and costs to 1.8%, but moves the loss to block 2 [-0.50]; score -0.60. Rejected
  as a lag that pays in the wrong season.
- `dispgate=1` (shrink when the cross-sectional spread of the residual is thin): -0.33/-0.41,
  roughly neutral, more turnover. Rejected.
- `smooth=0.4` (EMA of the residual across weeks): -0.70. Rejected.
- Multi-window averaging (windows 3/4/5 averaged): score -0.52 vs -0.13 single. Rejected.
- `stop_multiple` 1.5 / 2.5 / 6: **no effect** — `stop_from_vol(4x weekly vol)` is already
  clipped at the 18% maximum for these coins, so the stop is not really a chosen number here.
- `per_side` 6 / 10: -0.63 / -0.59. 8 kept (it was never retuned to the win).

## Open risks (round 2 priorities)
1. **Stress floor.** 2.6%/yr costs at the doubled schedule; doubling again costs about
   0.3-0.4 of Sharpe, and the mean is 0.43. This is the weakest point of the book. Nothing
   found so far cuts turnover without moving a block into loss — try a *signal*-level
   turnover cut (only rebalance a coin when its residual rank moves more than k places)
   instead of a name-level buffer.
2. Block 4 (2023 winter/range) is the only negative block now, and mildly. The story says
   a range should still pay (the crowd churns and pays). It does not, in a long-short book:
   measure the block on the *short side alone* and the *long side alone* — if the short side
   bleeds in a range, the asymmetry (fade crowds harder in trends, be flatter in a range)
   is the honest fix, and must be built from something the book can see, not from dates.
3. Block 1 carries ~35% of the total; watch that it does not become a 2021-mania story.
4. Effect size is close to friction: consider holding 15 coins per side and trading every
   other week in the low-dispersion regime only if measurement supports it.
5. Idea was NOT replaced. It survived the falsification clause in the graded market
   (present in 3/5 blocks, no block >60%, moves inside coins) and the book is positive
   in 4/5 blocks after costs.
