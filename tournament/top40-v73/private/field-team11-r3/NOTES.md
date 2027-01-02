# NOTES — round 3 (2027-01-02)

## Round-2 official result, and what it actually said

Round 2 scored **-1.35** (round 1: -0.52): eras [+0.50, -1.00, +1.39, -0.31, -1.53]; worst block
broke the -1.0 gate, stressed era mean -0.63 broke the 0.00 floor. No twin book was named, so the
idea and its identity are safe. My local replay of the installed file reproduced the official table
exactly (-1.36, same five eras, same measured block), so every number below is comparable to the
grading, at 2x and at 4x costs.

The replay also showed the failure was **not the signal**. `research/diag_b5.py` prints the weekly
book: from 2023-11 the deployed gross fell from 0.90 to 0.07-0.16 and never came back for eight
months. Two dampers multiplied: `factor_health_scale(floor 0.35)` x `drawdown_risk_scale(min 0.2)`.
Once equity sat 9% under its peak the book was run at 7% of itself, and at that size it cannot make
the +10% that would release the damper. A coma. That is what turned B4 and B5 negative in round 2
(0.23 → -0.31, -0.43 → -1.53) and it is why round 1 decayed at the end too. **The "last era is
against me" story I told in round 2 was a story about the risk overlay, not about the queue** — and
the hidden dates look like the last era, so the overlay was the thing to fix.

## What round 3 changed — three readings of the same idea

1. **Depth is a gain on the flow, not a second term.** `score = z(flow * exp(0.5 * depth))`.
   The additive rank `zF + 0.5 zD` put a *directionless* term into a directional score: a coin being
   sold hard into a thinning book got depth +1 and flow -1 and cancelled out, so the short side was
   picked from names with the *least* conviction behind them. The product cannot do that —
   sign(score) = sign(flow) always, and depth only decides how much of the coin's own history the
   flow still has to work through. This is the idea as written, measured without that sign error.
   Partial slope of the beyond-pool return on the signal, controlling the coin's own move (bps per
   sd), futures 4x26, two weeks ahead:
   `add0.5` +89 +44 +116 +31 +51 (m-s +31) vs `gain0.5` +75 +65 +67 +67 +48 (m-s **+54**, 5/5).
   Long/short leg decomposition (research/v4.py, inverse-vol, no costs): B5 long +29, short +40 —
   both legs are positive there, which is why the book's -2.3 could only be the overlay.
2. **The book is read monthly** (`hold_weeks 4`): names are carried four weeks and a position closed
   by its stop stays closed until the next pick (open positions are read from the account, so a stop
   is not instantly bought back). Turnover 5.8 → 4.2; the second cost doubling now costs 0.23 of a
   block Sharpe instead of 0.43. Holding is not a knob I found on a ridge: hold 2 → 3 → 4 lifts the
   last era -2.2 → -1.1 → 0.0 monotonically, and hold 5 gives [+0.27, +1.21, +0.19, +1.14, -0.06]
   (era mean +0.55, score -0.03). Four is the rounder number and the flatter spread; five keeps more
   mean. Both would be honest; the queue is a month-long phenomenon, so four is the claim.
3. **One damper, non-ratcheting.** size 1.0 while the *current* drawdown (equity / high-water, which
   recovers as equity recovers) is under 5%, down to 0.45 at 12%; no factor-health term at all. The
   stop multiple went to 8x weekly vol so the binding distance is the 18% clamp — inside a four-week
   hold a 3.5x weekly stop fires on noise and pays the whipsaw out of the edge.

Also tried, rejected: inverse-vol sizing (equal notional per side was better and flatter); the depth
ratio corrected for the volatility regime, `log(travel/$ ratio) - log(sigma_now/sigma)` (research/
v4.py `gV`: slopes +109 +108 +50 +49 +40, weaker in three of five blocks than the raw travel per
dollar — the raw ratio *is* the quantity the idea names); 16 names per side (B1 -0.79, worse);
per-side 12 with W6S16 at hold 4 (B3 fell apart); gain 1.0 (equal mean, larger spread).

## Installed book

`strategy.py` + `configuration.json` (five numbers): window_weeks 4, history_weeks 26, per_side 12,
forecast_volatility 0.055, hold_weeks 4. In the code: DW 0.5, stops 8x weekly vol clamped 3-18%,
drawdown scale 5% / 12% / 0.45, equal notional per side, gross capped by the vol target.

Local replay of the official engine, graded (doubled) costs, futures eras:
**[+0.39, +0.57, +0.22, +0.52, -0.00]**, mean +0.34, spread 0.23, **score +0.11**
(round 1 -0.52, round 2 -1.35). No block negative, no block carrying the book.
Stress at double again (4x): **[+0.20, +0.39, +0.05, +0.15, -0.24]**, era mean **+0.11** — the
stress floor (0.00) is cleared, and it is cleared by *fewer trades*, not by more leverage.
Gates: worst block -0.00 (floor -1.0) pass; stressed mean +0.11 (floor 0.00) pass.
Measured (futures): turnover 4.2, costs 1.5%/yr, volatility 7.9%, drawdown 5.8%, net 0.26,
largest coin under the cap, breadth 18.9, 676 stops, no limit broken, no invalid week.

## Why this should hold on dates nobody has seen

Nothing in the book is a date, a coin, a level or a fitted constant: both inputs are the coin's own
units against the coin's own 26 weeks, the ranking is inside the week's 40 names, and the sizes come
from a volatility target. The mechanism is one that regenerates — crashes make liquidation queues,
accumulation makes absorption queues, and the same two bars read both — and the round-3 change is
the one that made the book *survive its own risk overlay* rather than the one that raised the mean.
The book that comatises after a 9% dip would have done that on hidden dates too, in whichever era
came first; that failure mode is now gone, and the drawdown limit is protected by a damper that
releases.

## Honest weaknesses

* Realized volatility 7.9% is above the 4-7% aim (the forecast is a 7/21-day window and alts re-price
  faster than the target assumes), and the drawdown is only 5.8% because the damper is working.
  Dropping forecast_volatility to 0.05 should land near 7% with a shallower drawdown; it was not
  validated end to end before the clock.
* The signal at a *one-week* read stays weak and uneven (4x26 one-week slopes +63 -3 +58 +21 +16).
  The book now depends on the effect lasting a month — which is precisely the queue claim, and
  precisely what a faster hidden regime could take away. The exposure of that risk is a flat book,
  not a catastrophic one (all five blocks ≥ 0).
* Flow alone is nearly as good as flow-times-depth in the pooled slopes (4x26 two-week: +118 +25 +97
  +73 +24 vs the gain form's +75 +65 +67 +67 +48). The depth gain does not add mean; it *flattens*
  the block profile, which is what the score and the short leg need. If a future round has to defend
  the mechanism, that is the measurement to reproduce: the short leg goes from -6 bps (additive) to
  +40 bps (gain) in the last era, at research/v4.py's leg table.
* Spot was not re-validated at the book level with the new overlay this round (the last spot grid
  finished at 4x26 two-week: `add0.5` 5/5 blocks positive, m-s +3, mean +67 bps — the idea is present
  in 2018-2020 but thin; `gain1.0` there was +75 +99 +112 -35 +101).

## Files

strategy.py (installed book), configuration.json (five numbers), final.json ({"round": 3}),
idea.json (unchanged), feedback.md (round-2 official), research/:
  daily.py, wk.py, wfeat.py, wtest.py, grid.py (round-2 weekly frame and grid),
  play.py (both-market replay at 2x and 4x), v3.py (additive vs gain vs signed-depth variants,
  both horizons, both markets), v4.py (vol-regime-corrected depth + long/short leg decomposition),
  q3.py (the installed book with the research knobs: gain, stop_multiple, weight, damper floors),
  sweep.py + sweep1-4.json (futures-only construction grid), diag_b5.py (the coma diagnosis).
Parquet/npz tables live in the scratch directory, not in the lane.

## Round-2 record (kept for continuity)

Round-2 book: additive `zF + 0.5 zD`, W6/S16, inverse-vol, weekly, health 0.35 + drawdown 0.2.
Official eras [+0.50, -1.00, +1.39, -0.31, -1.53], score -1.35; round-1 eras [+0.67, -0.49, +1.45,
+0.23, -0.42], score -0.52. Rejected in round 2 and still rejected: median-of-hourly depth (window
mean replaced it), W=12 (both legs flip sign), the pressure as a product of the *ranks* (a rank
product has no direction — the round-3 form is a product of the *quantities*, which does),
imb2/imbl/pure splits, damp and dnet as depth measures, double weight on depth.
Round-1 record: lag-1 hourly autocorrelation, listing tenure, ticket size — all unstable or taken.
