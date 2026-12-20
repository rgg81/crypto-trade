# Top 40 V61 Final Tournament Report

generated: 2026-12-20T02:11:21Z

## Edition Contract

    release identity      762097a42c461e27438f7f2765bd3e5b0f099d134e2e574d83fc19ba7be381c4
    data generation       3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0
    implementation        b37c97be7f4c0d9423f02c5508ea9eb06e0dcafb07977775e251fa2681ffe614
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
    team-01  auto   trend                         1   1.43   1.28   0.48   0.31   7.67   8.76   0.40  7/8   F:ral  failed
    team-01  auto   trend                         2   1.60   1.51   0.89   0.81   9.59  12.00   0.43  8/8   F:ral  failed
    team-01  auto   trend                         3   1.64   1.54   0.80   0.69   8.53   9.20   0.35  8/8    PASS  failed
    team-02  auto   neutral_relative_value        1   0.93   0.69   0.32   0.06   7.42   6.47   0.25  6/8   F:cho  failed
    team-02  auto   neutral_relative_value        2   0.46   0.33  -0.56  -0.70  13.10   8.34   0.22  5/8   F:ral  failed
    team-02  auto   neutral_relative_value        3   1.48   1.35   1.46   1.33  11.74  10.93   0.44  7/8    PASS  failed
    team-03  auto   carry                         1   0.54   0.19   0.46   0.16   7.19   9.51   0.32  4/8   F:cho  failed
    team-03  auto   carry                         2   0.14  -0.15  -2.25  -2.56  14.55   7.77   0.34  6/8   F:cra  failed
    team-03  auto   carry                         3   0.05  -0.16  -1.98  -2.33  12.39   6.97   0.30  5/8   F:cra  failed
    team-04  auto   regime_gated_mean_reversion   1   0.54   0.66   0.51   1.13  11.08   8.66   0.27  4/8   F:ral  failed
    team-04  auto   regime_gated_mean_reversion   2   0.92   0.75   0.23  -0.07  12.21  10.64   0.29  6/8    PASS  failed
    team-04  auto   regime_gated_mean_reversion   3   0.89   0.76   0.16   0.06  11.93   9.83   0.26  6/8   F:ral  failed
    team-05  auto   convex_vol_breakout           1   0.91   0.67   0.37   0.21   9.83  14.47   0.39  6/8   F:ral  failed
    team-05  auto   convex_vol_breakout           2   0.98   0.76   0.64   0.35   8.76  12.37   0.37  7/8   F:ral  failed
    team-05  auto   convex_vol_breakout           3   1.05   0.88   0.69   0.48  10.95  11.20   0.30  6/8   F:ral  failed
    team-06  auto   trend                         1   0.77   0.71   0.05   0.06   9.44  11.29   0.32  6/8   F:ral  failed
    team-06  auto   trend                         2   1.05   0.96   0.15   0.13   9.64  11.83   0.43  6/8   F:ral  failed
    team-06  auto   trend                         3   0.93   0.83   0.71   0.58  11.05  11.51   0.41  6/8   F:ral  failed
    team-07  auto   neutral_relative_value        1   0.79   0.63  -0.10  -0.19  10.87   9.32   0.36  5/8   F:ral  failed
    team-07  auto   neutral_relative_value        2   0.92   0.84  -0.71  -0.75  11.83  10.97   0.45  6/8   F:cho  failed
    team-07  auto   neutral_relative_value        3   1.35   1.15   0.07  -0.19  13.66  11.58   0.47  7/8   F:cho  failed
    team-08  auto   carry                         1   0.65   0.54   0.22   0.17  10.75   9.22   0.34  5/8   F:ral  failed
    team-08  auto   carry                         2   0.93   0.65   0.56    n/a   7.52   8.41   0.47  5/8   F:cho  failed
    team-08  auto   carry                         3   0.36   0.21  -0.71  -0.91  11.74   9.60   0.36  6/8   F:ral  failed
    team-09  auto   regime_gated_mean_reversion   1   0.52   0.26  -0.43  -0.65  10.26   6.93   0.19  4/8   F:cra  failed
    team-09  auto   regime_gated_mean_reversion   2   0.72   0.57   0.05  -0.16  13.19   8.73   0.23  5/8   F:ral  failed
    team-09  auto   regime_gated_mean_reversion   3   0.93   0.83  -0.06  -0.04  10.38   9.08   0.18  6/8   F:ral  failed
    team-10  auto   convex_vol_breakout           1   0.94   0.79  -0.06  -0.22   7.18   8.18   0.26  5/8   F:cho  failed
    team-10  auto   convex_vol_breakout           2   1.44   1.25   0.82   0.67   7.13   7.99   0.35  4/8   F:cho  failed
    team-10  auto   convex_vol_breakout           3   0.94   0.74   0.60   0.44   6.15   8.36   0.32  5/8   F:cho  failed
    team-11  auto   trend                         1   1.65   1.50   0.35   0.20   7.74  11.98   0.38  7/8   F:cho  failed
    team-11  auto   trend                         2   1.10   0.97   0.44   0.35   8.94   9.77   0.32  7/8   F:cho  failed
    team-11  auto   trend                         3   1.07   0.90   0.36   0.20   9.91  10.45   0.37  7/8   F:ral  failed
    team-12  auto   neutral_relative_value        1   1.52   1.39   1.95   1.75   9.11  13.02   0.40  5/8   F:ral  failed
    team-12  auto   neutral_relative_value        2   1.38   1.09   1.19   0.76   9.57  13.54   0.45  7/8   F:cho  failed
    team-12  auto   neutral_relative_value        3   1.50   1.33   1.13   0.94   9.06  13.66   0.43  7/8   F:ral  failed

## Why a round failed

    team-01 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-01 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: worst_day
    team-01 r3: development, cost-2.0: development
    team-02 r1: development, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-02 r2: carried_account_drawdown, crisis_fold_resilience, development, drawdown, full_account_safety, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety
    team-02 r3: cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety
    team-03 r1: bear_fold_resilience, concentration, crisis_fold_resilience, development, full_account_safety, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: concentration, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction
    team-03 r2: bear_fold_resilience, carried_account_drawdown, crisis_fold_resilience, development, drawdown, full_account_safety, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: underwater_duration
    team-03 r3: bear_fold_resilience, carried_account_drawdown, crisis_fold_resilience, development, drawdown, full_account_safety, cost-2.0: bear_fold_resilience, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction
    team-04 r1: all_fold_risk_activity_costs, concentration, crisis_fold_resilience, development, full_account_safety, net_exposure, positive_fold_fraction, underwater_duration, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction, cost-2.0: underwater_duration
    team-04 r2: all_fold_risk_activity_costs, carried_account_drawdown, development, drawdown, full_account_safety, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: carried_account_drawdown, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-04 r3: development, full_account_safety, worst_day, cost-2.0: carried_account_drawdown, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-05 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: fill_costs, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-05 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-05 r3: crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-06 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, underwater_duration, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: underwater_duration, cost-2.0: worst_day
    team-06 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, underwater_duration, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: underwater_duration
    team-06 r3: crisis_fold_resilience, development, full_account_safety, worst_day, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-07 r1: development, full_account_safety, underwater_duration, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: underwater_duration
    team-07 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, underwater_duration, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: underwater_duration
    team-07 r3: all_fold_risk_activity_costs, carried_account_drawdown, crisis_fold_resilience, development, drawdown, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-08 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: underwater_duration
    team-08 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-08 r3: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction
    team-09 r1: crisis_fold_resilience, development, full_account_safety, net_to_gross_ratio, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_to_gross_ratio, cost-2.0: positive_fold_fraction
    team-09 r2: carried_account_drawdown, development, drawdown, full_account_safety, cost-2.0: carried_account_drawdown, cost-2.0: development, cost-2.0: drawdown, cost-2.0: full_account_safety
    team-09 r3: development, full_account_safety, worst_day, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-10 r1: bear_fold_resilience, crisis_fold_resilience, development, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-10 r2: bear_fold_resilience, crisis_fold_resilience, development, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: positive_fold_fraction
    team-10 r3: crisis_fold_resilience, development, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-11 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-11 r2: cost-2.0: crisis_fold_resilience
    team-11 r3: crisis_fold_resilience, development, cost-2.0: crisis_fold_resilience, cost-2.0: development
    team-12 r1: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-12 r2: all_fold_risk_activity_costs, crisis_fold_resilience, development, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: fill_costs, cost-2.0: full_account_safety
    team-12 r3: all_fold_risk_activity_costs, crisis_fold_resilience, full_account_safety, net_exposure, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: development, cost-2.0: full_account_safety, cost-2.0: net_exposure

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

