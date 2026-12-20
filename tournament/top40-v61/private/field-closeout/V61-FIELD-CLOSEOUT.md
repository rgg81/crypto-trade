# V61 field closeout — sealed reveal (organizer-only)

Generated 2026-12-20T03:53:21Z. Evidence class:
participant submissions, engine-measured on the frozen release
`762097a42c461e27438f7f2765bd3e5b0f099d134e2e574d83fc19ba7be381c4` (design
`0d7b5c8930d49c64de2ae7154e3350cc474028e3ac5d047ceaebc747fbf5a874`), shared sealed generation
`3766c1c6…`. Costs: headline 1x taker + funding, 2x cost column shown; window starts are
exclusive; calendar = fixed cross-edition division (reuse disclosed at freeze). CPU 15,
single-thread numerics. No real orders, no capital, no launch authority.

## Ladder
- IS field: 36/36 rounds measured, **0/12 books passed** the IS ladder.
- Deep-dive (organizer signal test, pre-reveal selection): ablation **certified 1** (team-01
  trend r1, +20.35%/yr, CI floor +2.12e-05, 80% folds), 4 inconclusive, 7 evidence-against;
  no book passed the vol-matched pooled signal test. Stage-2 ensemble formation: not_formed
  (0 legs; family-diversity law unmet) — composite stayed a diagnostic, never sealed-measured.
- Holdout 2025-07-21 → 2026-07-20 (exclusive start), 364 days: **0/12 passed**.
- Catchup 2026-07-27 → 2026-11-24 (exclusive start): **0/12 passed**.
- Final V61 ladder: **0 qualified**. Criteria were frozen before launch and were NOT tuned
  after any reveal.

## Holdout table
| book | family | r | 1x Sh | 2x Sh | 1x ret | maxDD | beta | signal | failures (top 3) |
|---|---|---|---|---|---|---|---|---|---|
| team-02 | neutral_relative_value | 1 | +0.60 | +0.32 | +2.9% | +5.2% | -0.04 | evidence against | development; cost-2.0: crisis_fold_resilience, development |
| team-01 | trend | 1 | +0.01 | -0.16 | -0.1% | +7.7% | -0.02 | certified | all_fold_risk_activity_costs,crisis_fold_resilience,development |
| team-06 | trend | 2 | -0.29 | -0.27 | -1.8% | +5.9% | -0.02 | evidence against | all_fold_risk_activity_costs,crisis_fold_resilience,development |
| team-05 | convex_vol_breakout | 3 | -0.84 | -1.20 | -5.8% | +8.4% | -0.04 | evidence against | carried_account_drawdown,crisis_fold_resilience,development |
| team-12 | neutral_relative_value | 3 | -0.84 | -1.08 | -6.7% | +12.1% | +0.02 | evidence against | all_fold_risk_activity_costs,carried_account_drawdown,crisis_fold_resilience |
| team-08 | carry | 2 | -1.09 | -0.99 | -0.9% | +2.0% | -0.00 | evidence against | all_fold_risk_activity_costs,crisis_fold_resilience,development |
| team-11 | trend | 1 | -1.10 | -1.20 | -5.2% | +6.4% | -0.02 | inconclusive | all_fold_risk_activity_costs,crisis_fold_resilience,development |
| team-07 | neutral_relative_value | 3 | -1.59 | -1.46 | -2.0% | +2.4% | +0.00 | evidence against | account_survived,all_fold_risk_activity_costs,carried_account_drawdown |
| team-09 | regime_gated_mean_reve | 3 | -1.78 | -1.96 | -2.9% | +3.2% | +0.01 | inconclusive | carried_account_drawdown,development,drawdown |
| team-03 | carry | 3 | -2.03 | -1.81 | -3.7% | +4.2% | +0.01 | evidence against | account_survived,bear_fold_resilience,carried_account_drawdown |
| team-10 | convex_vol_breakout | 2 | -2.17 | -2.31 | -5.2% | +5.6% | -0.00 | inconclusive | bear_fold_resilience,crisis_fold_resilience,development |
| team-04 | regime_gated_mean_reve | 1 | -2.61 | -1.36 | -9.2% | +10.4% | +0.02 | evidence against | all_fold_risk_activity_costs,carried_account_drawdown,concentration |

## Catchup table
| book | family | r | 1x Sh | 2x Sh | 1x ret | maxDD | beta | signal | failures (top 3) |
|---|---|---|---|---|---|---|---|---|---|
| team-11 | trend | 1 | +2.03 | +2.03 | +4.0% | +2.6% | +0.02 | inconclusive | all_fold_risk_activity_costs,catchup,crisis_fold_resilience |
| team-10 | convex_vol_breakout | 2 | +1.44 | +1.41 | +1.6% | +1.8% | +0.03 | inconclusive | bear_fold_resilience,catchup,crisis_fold_resilience |
| team-05 | convex_vol_breakout | 3 | +1.31 | n/a | +3.8% | +4.3% | +0.02 | evidence against | carried_account_drawdown,catchup,crisis_fold_resilience |
| team-04 | regime_gated_mean_reve | 1 | +1.13 | -0.02 | +1.3% | +0.9% | +0.02 | evidence against | all_fold_risk_activity_costs,carried_account_drawdown,catchup |
| team-08 | carry | 2 | +0.97 | +0.81 | +0.2% | +0.6% | +0.00 | evidence against | all_fold_risk_activity_costs,catchup,crisis_fold_resilience |
| team-09 | regime_gated_mean_reve | 3 | +0.43 | +0.26 | +0.4% | +1.7% | +0.03 | inconclusive | carried_account_drawdown,catchup,development |
| team-06 | trend | 2 | +0.14 | +0.07 | +0.3% | +5.7% | +0.03 | evidence against | all_fold_risk_activity_costs,catchup,crisis_fold_resilience |
| team-01 | trend | 1 | +0.05 | -0.25 | +0.0% | +4.2% | +0.00 | certified | all_fold_risk_activity_costs,catchup,crisis_fold_resilience |
| team-12 | neutral_relative_value | 3 | -0.14 | -0.23 | -0.5% | +6.0% | +0.04 | evidence against | all_fold_risk_activity_costs,carried_account_drawdown,catchup |
| team-02 | neutral_relative_value | 1 | -1.29 | -1.54 | -2.5% | +5.1% | -0.03 | evidence against | catchup,development,cost-2.0: catchup |
| team-03 | carry | 3 | n/a | n/a | +0.0% | +0.0% | +0.00 | evidence against | account_survived,bear_fold_resilience,carried_account_drawdown |
| team-07 | neutral_relative_value | 3 | n/a | n/a | +0.0% | +0.0% | +0.00 | evidence against | account_survived,all_fold_risk_activity_costs,carried_account_drawdown |

## Reading (organizer notes, not participant-visible)
1. **The gates discriminate now.** V58's field died on IS legs structurally unsatisfiable
   (60/72 regime legs). V61's field met the IS law repeatedly (three books cleared all
   walk-forward legs; team-01 r3: 8/8 WF legs, dev Sh 0.80, Sh 1.64) and was rejected OOS.
   That is the design goal achieved: honest refusals instead of broken walls.
2. **Nothing generalizes through the 2025-H2/2026 regime break — third edition running.**
   Holdout was the worst OOS year yet for this family of books: best positive 1x return was
   team-02 NRV +2.9% (beta −0.02). Dominant blockers shifted to `sign_test 0/4` (alphas
   reversed in the crash year) and `vol_footprint_floor` (books de-risked into non-participation).
3. **Catchup's single rally window (2026-Q3) was uncaptured by every book**
   (`rally:capture_windows 0/1 < required 1`), even the profitable ones (team-11 +4.0% Sh 2.03).
   The aggregated rally law refuses "made money, missed the rally" — as published.
4. **Carry/defensive shapes survived, trend/NRV earned the only certified signal.** The one
   ablation-certified effect (team-01 trend r1) still went negative on holdout (sign_test 1/4):
   a real IS effect that is regime-conditional, not all-weather. Per V27 spine: this is
   evidence FOR the regime-research priority, not against the field.
5. Paper authority: none earned by any team. No V61 organizer-discretion desk is implied by
   this document.

## Burns
Holdout + catchup windows consumed (again) for V61 — already burned cross-edition; the fixed
calendar's reuse disclosure (added at V58 pass-5) covers it. V62+ inherits the same burned set.
