# V62 sealed reveal — holdout (run 2026-12-22)

Field: 36/36 IS rounds measured, 2 IS-qualified (first passing field in the regime-scorecard era):
team-09 r3 (regime_gated_mean_reversion, dev 0.71) and team-03 r3 (carry, dev 0.88).

Holdout window 2025-07-21T00:00Z -> 2026-07-20T00:00Z (12 months, exclusive end), full frozen ladder,
1x/2x costs, stress suite, UTC period as filed. Costs & evidence class: sealed confirmation.

| team | r | dev Sh | holdout Sh | status | blockers |
|---|---|---|---|---|---|
| team-03 | 3 | +0.88 | **-1.03** | failed | materiality, mechanism_consistency |
| team-09 | 3 | +0.71 | **+0.14** | failed | mechanism_consistency (materiality waived_sleeve) |

Certification panel (22 DoF, critical 2.90): annualized excess team-03 -6.78%/yr, team-09 -4.38%/yr;
betas ~0 (-0.015/-0.062) => flat-to-negative alpha vs basket, not a direction problem.
forward_decay team-09 0.57 — over half the development edge evaporated unseen.
Catchup: no qualifiers advance (0/2). Stage-2 ensemble: not_formed (never sealed-measured, diagnostic).

Conclusion: even the strongest, best-regularized IS field to date did not generalize to the sealed
year. Both books were structurally sound, cost-honest and crisis-proof on development, and became
~flat/negative out-of-sample. The binding failure moved from gate-unsatisfiability (V58/V61) to
pure generalization collapse — the ladder is measuring the right thing; the models are the limit.
