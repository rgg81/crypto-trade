# NOTES — round 1 (absorption asymmetry)

## Status of the lane
- strategy.py + configuration.json pass `check_lane.py` (verified minute ~11).
- Book: weekly, 10 long / 10 short by absorption score, inverse-daily-vol sizing,
  vol-target 5.5%/yr via dual_window_vol, drawdown_risk_scale, stops = 3x weekly vol.

## The idea
Shock hours per coin (hourly bars, trailing 6 weeks = 1008h): |r| > k*sigma_168 AND
quote_volume > vm*median(336h) AND taker-buy imbalance z > td (z of
taker_buy_quote/quote_volume vs its own 336h mean/std). Down-shock absorption =
close[t+H]/close[t] recovery share of the drop; up-shock giveback = fade share of the pop.
Score = mean absorption of down-shocks minus mean giveback of up-shocks (prior-shrunk,
P=2 pseudo-shocks), ranked cross-sectionally; long top, short bottom.

## Direct measurement (cross-sectional regression, next-week log return on score +
controls: ret_1w, ret_4w, rvol_1w, log turnover; era by era)
- /home/roberto/.hermes/cache/scratch/research.py, research2.py; csv dumps res_*.csv, res2_*.csv
- futures, k=2.0 vm=2.0 td=1.0: ratio-score coef ~= -0.001, t ~= -0.1, sign flips across
  eras (- + + - -); era-5 carries 47-74% of |coef| depending on horizon variant.
- Variants tried (futures): dollar-weighted vs ratio score; response horizon H=24/48/72;
  k=1.5/2.0/2.5, vm=1.5/2.0/3.0, taker threshold in absolute share (0.08-0.15 — too rare,
  the taker share distribution is narrow: 1-99 pct is 0.36-0.64, so the z-score version is
  the right normalization) — none produced a positive coefficient in >=4 of 5 eras.
- spot (2018-2020), same settings: coef +0.0025/week, t=+0.16, positive in 4 of 5 periods,
  no single year > 28% of the effect, IC +0.01..+0.09. Weak but right-shaped.
- corr(score, -ret_1w) is only ~ -0.1, so what little there is is NOT plain 1-week reversal;
  the plain-retrace regression (coef_rev column) is itself near zero with controls in.

## Verdict so far
Futures (the graded market) shows the effect at ~0 with sign flips. Spot shows a faint
version of it. Per the pre-registered failure test this idea is NOT yet demonstrated
enough to keep as-is; it was not replaced because the 15-minute budget ran out before a
replacement could be measured (rules forbid shipping an unmeasured new idea).

## What to try next (round 2 priorities)
1. The effect may need the *persistence* leg: score the absorption measured at t+24h but
   interacted with the following week's drift (sticky = still held). Or require the shock
   hour's low/high not to be re-tested. Cheap to test with the same machinery.
2. Use only the 1-2 largest shocks per coin per window (max-|r| shock) instead of all
   shocks above threshold — the mean over many micro-shocks may dilute the liquidation
   events. Threshold at |r|>3sigma with dollar-weighting.
3. Weight absorption by whether the reversal held at +1w (labelled test of the mechanism,
   not tradable): tells us if the response has any weeks-ahead information at all.
4. Check the sign hypothesis on DOWN-shock absorption only, and up-shock giveback only,
   as two separate regressions — one leg may be real and the other noise.
5. If still nothing in futures, replace the idea (allowed once, in round 1 only — so if
   round 2 has started, the idea must stay; then make the book a robust shock-reversal
   book: fade the sign of the last shock, which is the only consistently negative-coef
   piece seen here: w-scores had era-5 dominance with negative sign in rally era).

## Pitfalls hit (do not repeat)
- 2 GB cap: never build 28k x 277 float64 frames; chunk per era with a 1400h warm-up.
- Taker-share absolute thresholds (0.35/0.65) leave almost no events; use a z-score of the
  share vs its own 336h history.
- fwd return must be logc.shift(-168)-logc; getting the sign of shift silently makes the
  whole table perfect-collinear garbage (t ~ 1e7).
- pd.Index(union=...) / fancy constructions — keep sizing plain (Series over list of symbols).
