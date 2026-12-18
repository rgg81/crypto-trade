# Top 40 V58 Final Tournament Report

generated: 2026-12-18T09:53:27Z

## Edition Contract

    release identity      c13f8c6fe8b20913b92034687587884fd2514bbae532eb88f8e3d609e41b3be7
    data generation       3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0
    implementation        88c9ad692dd32504ca8b8be0ae9ddf93d31990ae4634f1139a2a9c3b9a0459b5
    evidence class        retrospective_screening
    field models          alibaba/auto(max)
    training              2021-10-04T00:00:00Z -> 2024-07-08T00:00:00Z (exclusive)
    development           2024-07-15T00:00:00Z -> 2025-06-30T00:00:00Z (exclusive)
    holdout               2025-07-21T00:00:00Z -> 2026-07-20T00:00:00Z (exclusive)
    catchup               2026-07-27T00:00:00Z -> 2026-11-24T00:00:00Z (exclusive)
    cost multipliers      [1.0, 2.0] (5 bps fee + 2.5 bps slip base)
    max tunable params    8

## IS & Development Round Results (1x / 2x costs)

    team     model  family                      rnd   Sh1x   Sh2x  dev1x  dev2x    dd%   vol%  gross  folds  wfReg  verdict
    team-01  auto   trend                         1    n/a    n/a    n/a    n/a   0.00   0.00   0.00  0/8   F:cra  failed
    team-01  auto   trend                         2   1.24   1.02   1.16   0.89   7.60  11.94   0.30  5/8   F:ral  failed
    team-01  auto   trend                         3   1.11   0.95   1.12   0.99   7.98  10.30   0.28  6/8   F:ral  failed
    team-02  auto   neutral_relative_value        1   1.23   0.92   1.37   1.07   5.44   7.73   0.37  7/8   F:cho  failed
    team-02  auto   neutral_relative_value        2   0.80   0.56  -0.64  -0.97   8.41   8.63   0.38  6/8   F:cho  failed
    team-02  auto   neutral_relative_value        3   0.73   0.40   0.62   0.09   7.51   9.67   0.39  6/8   F:ral  failed
    team-03  auto   carry                         1   1.68   1.48   1.82   1.66   7.31   8.72   0.27  6/8   F:ral  failed
    team-03  auto   carry                         2   1.65   1.43   0.52   0.27   6.73   8.78   0.32  6/8   F:ral  failed
    team-03  auto   carry                         3   1.34   1.14   0.94   0.74   8.19  10.98   0.41  6/8   F:ral  failed
    team-04  auto   regime_gated_mean_reversion   1   0.51   0.33   0.19   0.08   5.89   5.24   0.22  5/8   F:ral  failed
    team-04  auto   regime_gated_mean_reversion   2   0.52   0.30   0.44   0.26   6.10   5.48   0.23  5/8   F:ral  failed
    team-04  auto   regime_gated_mean_reversion   3   1.13   0.99   0.40   0.26   5.02   6.31   0.27  6/8   F:cho  failed
    team-05  auto   convex_vol_breakout           1   0.76   0.57  -1.08  -1.30  10.35   8.23   0.23  6/8   F:cho  failed
    team-05  auto   convex_vol_breakout           2   0.59   0.38  -0.96  -1.66  14.59  10.23   0.36  5/8   F:cho  failed
    team-05  auto   convex_vol_breakout           3   1.06   0.94  -1.15  -1.38  10.40   8.68   0.24  8/8   F:ral  failed
    team-06  auto   trend                         1   1.14   0.93   1.11   0.84   8.62  10.42   0.46  4/8   F:ral  failed
    team-06  auto   trend                         2   1.60   1.44   1.74   1.56   7.48   9.62   0.39  4/8   F:ral  failed
    team-06  auto   trend                         3   1.69   1.53   1.24   1.08   5.14   5.50   0.23  7/8   F:ral  failed
    team-07  auto   neutral_relative_value        1   0.84   0.73  -0.88  -1.10   6.82   7.90   0.32  5/8   F:ral  failed
    team-07  auto   neutral_relative_value        2   0.48   0.34  -0.50  -0.71  10.38   9.44   0.34  4/8   F:ral  failed
    team-07  auto   neutral_relative_value        3   0.88   0.72   1.34   1.21  10.34  13.26   0.48  5/8   F:ral  failed
    team-08  auto   carry                         1   0.91   0.66   0.48   0.34   6.43   5.59   0.22  6/8   F:ral  failed
    team-08  auto   carry                         2   1.21   1.07   0.96   0.81   5.30   7.85   0.32  6/8   F:ral  failed
    team-08  auto   carry                         3   0.85   0.71   0.51   0.35   7.00   8.92   0.31  6/8   F:ral  failed
    team-09  auto   regime_gated_mean_reversion   1   0.79   0.57   0.05  -0.23   3.85   4.79   0.21  4/8   F:ral  failed
    team-09  auto   regime_gated_mean_reversion   2   1.08   0.88   1.41   1.21   5.81   4.83   0.25  5/8   F:cho  failed
    team-09  auto   regime_gated_mean_reversion   3   0.96   0.80   1.45   1.28   5.12   7.56   0.25  4/8   F:cra  failed
    team-10  auto   convex_vol_breakout           1   0.60   0.32  -0.13  -0.47   6.28   7.73   0.19  5/8   F:ral  failed
    team-10  auto   convex_vol_breakout           2   1.21   1.03   0.42   0.23  10.96   9.81   0.29  7/8   F:ral  failed
    team-10  auto   convex_vol_breakout           3   0.95   0.74   0.50   0.38   8.06   7.68   0.22  7/8   F:ral  failed
    team-11  auto   trend                         1   1.84   1.70   1.43   1.29   7.90  11.71   0.58  6/8   F:ral  failed
    team-11  auto   trend                         2   1.81   1.66   1.83   1.67   7.34   9.01   0.44  6/8   F:ral  failed
    team-11  auto   trend                         3   2.04   1.89   1.20   1.00   6.88   8.09   0.40  8/8   F:ral  failed
    team-12  auto   neutral_relative_value        1   0.91   0.71   1.52   1.27   8.68   8.06   0.30  5/8   F:ral  failed
    team-12  auto   neutral_relative_value        2   1.25   1.06   1.42   1.20   5.80   8.04   0.43  6/8   F:ral  failed
    team-12  auto   neutral_relative_value        3   0.92   0.80  -0.40  -0.53   8.33   6.95   0.33  6/8   F:ral  failed

## Why a round failed

    team-01 r1: activity, all_fold_risk_activity_costs, bear_fold_resilience, breadth, complete_account_survived, crisis_fold_resilience, development, full_account_safety, net_to_gross_ratio, positive_fold_fraction, cost-2.0: activity, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: breadth, cost-2.0: complete_account_survived, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_to_gross_ratio, cost-2.0: positive_fold_fraction
    team-01 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-01 r3: crisis_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-02 r1: crisis_fold_resilience, development, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-02 r2: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-02 r3: crisis_fold_resilience, development, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-03 r1: development, full_account_safety, net_exposure, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-03 r2: development, cost-2.0: development
    team-03 r3: crisis_fold_resilience, development, full_account_safety, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-04 r1: all_fold_risk_activity_costs, concentration, crisis_fold_resilience, development, full_account_safety, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: concentration, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety
    team-04 r2: all_fold_risk_activity_costs, concentration, crisis_fold_resilience, development, full_account_safety, cost-2.0: all_fold_risk_activity_costs, cost-2.0: concentration, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety
    team-04 r3: crisis_fold_resilience, development, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-05 r1: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-05 r2: all_fold_risk_activity_costs, bear_fold_resilience, carried_account_drawdown, crisis_fold_resilience, development, drawdown, full_account_safety, net_exposure, cost-2.0: account_survived, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: carried_account_drawdown, cost-2.0: complete_account_survived, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-05 r3: development, cost-2.0: development
    team-06 r1: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, development, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: positive_fold_fraction
    team-06 r2: all_fold_risk_activity_costs, crisis_fold_resilience, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-06 r3: crisis_fold_resilience, cost-2.0: crisis_fold_resilience
    team-07 r1: crisis_fold_resilience, development, full_account_safety, underwater_duration, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction, cost-2.0: underwater_duration
    team-07 r2: bear_fold_resilience, crisis_fold_resilience, development, full_account_safety, positive_fold_fraction, underwater_duration, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction, cost-2.0: underwater_duration
    team-07 r3: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, development, full_account_safety, net_exposure, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: worst_day
    team-08 r1: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-08 r2: development, cost-2.0: development
    team-08 r3: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-09 r1: crisis_fold_resilience, development, positive_fold_fraction, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: positive_fold_fraction
    team-09 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction, cost-2.0: underwater_duration
    team-09 r3: crisis_fold_resilience, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-10 r1: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: positive_fold_fraction
    team-10 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-10 r3: crisis_fold_resilience, development, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-11 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-11 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-11 r3: development, full_account_safety, net_to_gross_ratio, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_to_gross_ratio
    team-12 r1: bear_fold_resilience, crisis_fold_resilience, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience
    team-12 r2: crisis_fold_resilience, cost-2.0: crisis_fold_resilience
    team-12 r3: development, cost-2.0: development

## Organizer Signal Test (Best Book per Team)

    not run yet

## Sealed Holdout Results (2025-07-21T00:00:00Z -> 2026-07-20T00:00:00Z)

    not run yet

## Sealed Catchup Results (2026-07-27T00:00:00Z -> 2026-11-24T00:00:00Z)

    not run yet

## Summary

    teams in field             12
    rounds measured            36 of 36
    teams passing book gates   0 of 12 (none)
    ablation-certified books   0 (none)

