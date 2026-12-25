# V63 RANKING-FINAL — all periods (organizer evidence, wall geography)

Edition: Top-40 V63. Release 15e8d6d0… design b339c82e… data 3766c1c6….
Windows (UTC, exclusive end): visible/dev 2021-10-04..2023-06-26; HOLDOUT 2023-07-03..2025-06-30; CATCHUP 2025-07-07..2026-11-24. Costs 1x/2x taker. Paper authority only; no orders, no capital.

| team | family | IS best(rnd) devSh | minimax rank | holdout Sh/2x ret dd beta | catchup Sh/2x ret dd beta | unseen combined | integrity | ladder |
|---|---|---|---|---|---|---|---|---|
| team-02 | neutral_relative_value | +0.92 (r3) | 8 (-0.62) | +1.67/+1.54 +36.0% dd5.9% b-0.04 | +0.85/+0.70 +10.5% dd5.9% b-0.09 | +2.51 | +0.002 | died holdout |
| team-12 | neutral_relative_value | +1.75 (r3) | 2 (+0.97) | +1.50/+1.29 +23.8% dd4.9% b-0.01 | -0.45/-0.72 -4.1% dd5.6% b-0.02 | +1.04 | +0.000 | died catchup |
| team-08 | carry | +1.39 (r3) | 6 (+0.36) | +0.30/+0.11 +3.7% dd7.1% b-0.05 | +0.45/+0.30 +3.7% dd7.5% b-0.07 | +0.75 | +0.000 | died holdout |
| team-03 | carry | +1.14 (r2) | 5 (+0.51) | -0.05/-0.58 -1.4% dd7.6% b-0.03 | +0.19/+0.01 +1.5% dd3.6% b-0.05 | +0.14 | +0.000 | died holdout |
| team-09 | regime_gated_mean_reversion | +0.05 (r3) | 7 (-0.60) | +0.06/-0.00 -0.1% dd15.1% b+0.04 | -0.64/-0.68 -7.9% dd15.2% b-0.01 | -0.58 | +0.000 | died holdout |
| team-10 | convex_vol_breakout | +0.92 (r3) | 4 (+0.74) | +0.26/+0.15 +5.4% dd15.0% b+0.04 | -1.07/-1.11 -10.8% dd15.4% b+0.02 | -0.81 | +0.000 | died holdout |
| team-04 | regime_gated_mean_reversion | +1.69 (r3) | 1 (+1.77) | -0.29/-0.40 -4.2% dd8.2% b-0.00 | -0.70/-0.87 -4.8% dd11.5% b-0.01 | -0.98 | +0.000 | died holdout |
| team-07 | neutral_relative_value | +1.10 (r3) | 3 (+0.84) | -0.40/-0.69 -3.6% dd7.1% b+0.00 | -0.70/-1.20 -4.6% dd7.2% b-0.01 | -1.10 | +0.000 | died holdout |
| team-05 | convex_vol_breakout | +0.71 (r3) | 9 (-0.63) | -0.66/-0.69 -8.7% dd9.2% b+0.01 | -0.46/-0.64 -4.5% dd8.4% b-0.04 | -1.12 | +0.051 | died holdout |
| team-06 | trend | +0.32 (r3) | 10 (-0.69) | -0.42/-0.56 -5.5% dd12.1% b+0.01 |  n/a/ n/a +0.0% dd0.0% b+0.00 | -0.42 | +0.488 | died holdout |

Ladder law: paper qualification = IS-pass book (last passing round) clearing BOTH sealed phases with all binding checks. Fold-cadence checks (positive_fold_fraction, bear_fold_resilience) are advisory on the never-cross-wall visible slice and FULLY BINDING on sealed replays.
Notes: team-02 cleared phase gates on both sealed windows (+1.67/+0.85, 2x holds) but fails BINDING fold-cadence checks in holdout and catchup — formally not qualified. team-12 passed the entire 24-month holdout gate cleanly and died on catchup sign-test (3/6 < 0.60). team-06 catchup = invalid replay (hard-coded CYBERUSDT outside that week universe) + self-test integrity delta 0.488 (fabrication-channel flag); team-05 flagged borderline 0.05.
Stage-2 blind ensemble: NOT FORMED — all candidates rejected signal_not_certified by the pre-registered ablation/deflation law; zero holdout visibility entered selection.
Deep-dive (organizer, pre-gate): 10/10 stress-certified; all signal tests inconclusive; minimax-vs-legacy Spearman 0.915.
Verdict: formal paper-qualified books = 0/10. V63 ran the longest sealed gate to date (104 weeks) with a 10/12 IS qualification rate — generalization remains the binding constraint, not gate design.
