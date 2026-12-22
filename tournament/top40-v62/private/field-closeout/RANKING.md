# V62 master ranking — all periods (2026-12-22, UTC, exclusive ends per phase)

IS = development ladder, 1x costs (3 rounds/team). Qualified books then measured on sealed
holdout 2025-07-21 -> 2026-07-20. Catchup: no entrants (0 holdout passes). Paper: none.

| # | team | family | IS r1 | r2 | r3 | best IS | IS verdict | dev Sh | HOLDOUT Sh | decay | score | worst reg | mechanism | blockers / killed by |
|---|------|--------|-------|----|----|---------|------------|--------|------------|-------|-------|-----------|-----------|----------------------|
| 1 | team-09 | regime_gated_mean_reversion | +0.67 | +1.32 | +1.17 | **+1.32** | **PASS** | +0.71 | +0.14 | 0.57 | -0.52 | crash | failed | mechanism_consistency |
| 2 | team-03 | carry | -0.02 | +0.89 | +1.16 | **+1.16** | **PASS** | +0.88 | -1.03 | 1.91 | -2.98 | chop | failed | materiality; mechanism_consistency |
| 3 | team-02 | neutral_relative_value | +0.39 | +1.70 | +1.22 | **+1.70** | fail | — | — | — | — | — | — | cost-2.0: all_fold_risk_activity_costs |
| 4 | team-04 | regime_gated_mean_reversion | +1.39 | +0.90 | +0.88 | **+1.39** | fail | — | — | — | — | — | — | development |
| 5 | team-06 | trend | +0.60 | +1.27 | +0.68 | **+1.27** | fail | — | — | — | — | — | — | all_fold_risk_activity_costs |
| 6 | team-08 | carry | +1.16 | +0.80 | +0.73 | **+1.16** | fail | — | — | — | — | — | — | development |
| 7 | team-07 | neutral_relative_value | +1.13 | +0.76 | +0.83 | **+1.13** | fail | — | — | — | — | — | — | cost-2.0: all_fold_risk_activity_costs |
| 8 | team-10 | convex_vol_breakout | +0.67 | +0.98 | +1.07 | **+1.07** | fail | — | — | — | — | — | — | development |
| 9 | team-12 | neutral_relative_value | +0.94 | +0.40 | +0.74 | **+0.94** | fail | — | — | — | — | — | — | cost-2.0: development |
| 10 | team-11 | trend | +0.48 | +0.14 | +0.91 | **+0.91** | fail | — | — | — | — | — | — | all_fold_risk_activity_costs |
| 11 | team-05 | convex_vol_breakout | +0.45 | +0.50 | +0.77 | **+0.77** | fail | — | — | — | — | — | — | all_fold_risk_activity_costs |
| 12 | team-01 | trend | +0.41 | +0.06 | -0.58 | **+0.41** | fail | — | — | — | — | — | — | all_fold_risk_activity_costs |

Notes. team-02 posted the field-best +1.70 (r2) yet never qualified — top Sharpe alone is not
a pass. team-09 is the reference failure object: IS-passed, kept +0.14 unseen with beta ~0,
failed only mechanism_consistency; worst regime crash. team-03 carry flipped sign out of
sample (-1.03) — textbook regime reversal. score = composite vs 2.90 critical (22 DoF).
"waived_sleeve" = judged as capital-preservation sleeve entry, not standalone book.
Tables generated from closeout.json (record + field.json keys), never from console output.
