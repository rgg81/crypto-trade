# Top 40 V63 Final Tournament Report

generated: 2026-12-25T01:59:56Z

## Edition Contract

    release identity      15e8d6d08a153849151ec2fe0d74fbb8e38929801befdd63a0a4a8378a85d364
    data generation       3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0
    implementation        11cad7cc4cd2696fbca019ab486edc363d0386f2949fae078441190e6b22a857
    evidence class        retrospective_screening
    field models          alibaba/auto(max)
    training              2021-10-04T00:00:00Z -> 2023-06-26T00:00:00Z (exclusive)
    development           2021-10-04T00:00:00Z -> 2023-06-26T00:00:00Z (exclusive)
    holdout               2023-07-03T00:00:00Z -> 2025-06-30T00:00:00Z (exclusive)
    catchup               2025-07-07T00:00:00Z -> 2026-11-24T00:00:00Z (exclusive)
    cost multipliers      [1.0, 2.0] (5 bps fee + 2.5 bps slip base)
    max tunable params    5

## IS & Development Round Results (1x / 2x costs)

    team     model  family                      rnd   Sh1x   Sh2x  dev1x  dev2x    dd%   vol%  gross  folds  wfReg  verdict
    team-01  auto   trend                         1   1.09   0.88   1.09   0.88   7.43  11.43   0.32  3/5   F:ral  failed
    team-01  auto   trend                         2    n/a    n/a    n/a    n/a   0.00   0.00   0.00  0/5   F:cra  failed
    team-01  auto   trend                         3   1.00   0.75   1.00   0.75  11.59  16.26   0.39  3/5   F:ral  failed
    team-02  auto   neutral_relative_value        1   0.50   0.23   0.50   0.23   7.64   8.44   0.34  3/5    PASS  failed
    team-02  auto   neutral_relative_value        2   0.63   0.34   0.63   0.34   8.41   7.52   0.37  3/5    PASS  failed
    team-02  auto   neutral_relative_value        3   0.92   0.75   0.92   0.75   6.65   7.79   0.39  2/5   F:ral  passes
    team-03  auto   carry                         1   1.08   0.95   1.08   0.95   3.61   5.14   0.24  3/5    PASS  passes
    team-03  auto   carry                         2   1.14   0.98   1.14   0.98   4.29   7.36   0.37  4/5    PASS  passes
    team-03  auto   carry                         3   0.81   0.63   0.81   0.63   7.64   6.21   0.28  3/5    PASS  failed
    team-04  auto   regime_gated_mean_reversion   1   0.90   0.69   0.90   0.69   4.39   8.52   0.41  4/5    PASS  failed
    team-04  auto   regime_gated_mean_reversion   2   1.79   1.54   1.79   1.54   5.50  10.65   0.49  5/5    PASS  failed
    team-04  auto   regime_gated_mean_reversion   3   1.69   1.45   1.69   1.45   4.82   8.19   0.39  5/5    PASS  passes
    team-05  auto   convex_vol_breakout           1   0.63   0.50   0.63   0.50   3.67   4.12   0.12  2/5    PASS  passes
    team-05  auto   convex_vol_breakout           2   0.44   0.15   0.44   0.15   9.52  10.89   0.31  3/5   F:ral  failed
    team-05  auto   convex_vol_breakout           3   0.71   0.61   0.71   0.61   5.19   9.54   0.28  2/5    PASS  passes
    team-06  auto   trend                         1  -1.12  -1.29  -1.12  -1.29  10.98   5.89   0.13  2/5    PASS  failed
    team-06  auto   trend                         2   1.21   1.08   1.21   1.08   8.09  11.46   0.32  2/5   F:ral  failed
    team-06  auto   trend                         3   0.32   0.16   0.32   0.16   8.22   9.00   0.26  2/5   F:ral  passes
    team-07  auto   neutral_relative_value        1   0.60   0.27   0.60   0.27   6.39   9.14   0.53  3/5   F:ral  failed
    team-07  auto   neutral_relative_value        2   1.28   1.08   1.28   1.08   4.80   7.69   0.40  4/5    PASS  passes
    team-07  auto   neutral_relative_value        3   1.10   0.91   1.10   0.91   6.24   7.70   0.40  5/5    PASS  passes
    team-08  auto   carry                         1   1.43   1.24   1.43   1.24   5.62   8.13   0.45  3/5   F:ral  passes
    team-08  auto   carry                         2   1.04   0.83   1.04   0.83   8.05   8.70   0.47  3/5   F:cho  failed
    team-08  auto   carry                         3   1.39   1.25   1.39   1.25   5.43   7.70   0.36  3/5   F:ral  passes
    team-09  auto   regime_gated_mean_reversion   1    n/a    n/a    n/a    n/a   0.00   0.00   0.00  0/5   F:cra  failed
    team-09  auto   regime_gated_mean_reversion   2   0.56   0.36   0.56   0.36   8.05  10.76   0.52  2/5    PASS  failed
    team-09  auto   regime_gated_mean_reversion   3   0.05  -0.04   0.05  -0.04  10.86  11.44   0.49  2/5   F:cho  passes
    team-10  auto   convex_vol_breakout           1  -0.57  -0.69  -0.57  -0.69   8.23   7.99   0.20  1/5    PASS  failed
    team-10  auto   convex_vol_breakout           2   0.68   0.49   0.68   0.49   8.10  12.93   0.33  3/5    PASS  failed
    team-10  auto   convex_vol_breakout           3   0.92   0.81   0.92   0.81  10.73  13.42   0.40  4/5    PASS  passes
    team-11  auto   trend                         1   0.10  -0.10   0.10  -0.10   9.35   7.29   0.33  1/5   F:ral  failed
    team-11  auto   trend                         2   1.04   0.85   1.04   0.85   9.15  12.12   0.63  3/5   F:ral  failed
    team-11  auto   trend                         3  -0.94  -1.06  -0.94  -1.06  10.31   7.50   0.23  1/5   F:ral  failed
    team-12  auto   neutral_relative_value        1   1.45   1.26   1.45   1.26   5.52   9.94   0.39  3/5   F:ral  passes
    team-12  auto   neutral_relative_value        2   1.72   1.56   1.72   1.56   4.61   9.60   0.36  4/5    PASS  passes
    team-12  auto   neutral_relative_value        3   1.75   1.60   1.75   1.60   4.80   9.06   0.33  4/5    PASS  passes

## Why a round failed

    team-01 r1: all_fold_risk_activity_costs, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-01 r2: activity, all_fold_risk_activity_costs, bear_fold_resilience, breadth, complete_account_survived, crisis_fold_resilience, full_account_safety, net_to_gross_ratio, positive_fold_fraction, cost-2.0: activity, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: breadth, cost-2.0: complete_account_survived, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_to_gross_ratio, cost-2.0: positive_fold_fraction
    team-01 r3: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: carried_account_drawdown, cost-2.0: crisis_fold_resilience, cost-2.0: drawdown, cost-2.0: full_account_safety, cost-2.0: net_exposure
    team-02 r1: positive_fold_fraction, cost-2.0: crisis_fold_resilience
    team-02 r2: bear_fold_resilience, crisis_fold_resilience, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-03 r3: positive_fold_fraction, cost-2.0: crisis_fold_resilience
    team-04 r1: cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience
    team-04 r2: cost-2.0: all_fold_risk_activity_costs, cost-2.0: crisis_fold_resilience
    team-05 r2: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, full_account_safety, positive_fold_fraction, worst_day, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: worst_day
    team-06 r1: all_fold_risk_activity_costs, bear_fold_resilience, breadth, concentration, crisis_fold_resilience, full_account_safety, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: breadth, cost-2.0: concentration, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: positive_fold_fraction
    team-06 r2: all_fold_risk_activity_costs, bear_fold_resilience, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-07 r1: crisis_fold_resilience, positive_fold_fraction, cost-2.0: crisis_fold_resilience
    team-08 r2: all_fold_risk_activity_costs, bear_fold_resilience, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-09 r1: activity, all_fold_risk_activity_costs, bear_fold_resilience, breadth, complete_account_survived, crisis_fold_resilience, full_account_safety, net_to_gross_ratio, positive_fold_fraction, valid_decisions, cost-2.0: activity, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: breadth, cost-2.0: complete_account_survived, cost-2.0: crisis_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_to_gross_ratio, cost-2.0: positive_fold_fraction, cost-2.0: valid_decisions
    team-09 r2: bear_fold_resilience, crisis_fold_resilience, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-10 r1: bear_fold_resilience, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-10 r2: crisis_fold_resilience, positive_fold_fraction, cost-2.0: crisis_fold_resilience
    team-11 r1: bear_fold_resilience, crisis_fold_resilience, positive_fold_fraction, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction
    team-11 r2: all_fold_risk_activity_costs, bear_fold_resilience, full_account_safety, net_exposure, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: full_account_safety, cost-2.0: net_exposure, cost-2.0: positive_fold_fraction
    team-11 r3: all_fold_risk_activity_costs, bear_fold_resilience, crisis_fold_resilience, positive_fold_fraction, cost-2.0: all_fold_risk_activity_costs, cost-2.0: bear_fold_resilience, cost-2.0: crisis_fold_resilience, cost-2.0: positive_fold_fraction

## Organizer Signal Test (Best Book per Team)

    team     family                      rnd  gates  stress  bookSh ctrlSh   effect/day  annEff%  interval                        folds  ablation_verdict  basket_verdict
    team-02  neutral_relative_value        3  PASS   PASS     0.92   0.01  +1.007e-04   +3.68%  [-4.44e-04, +6.74e-04]    40%  evidence against  inconclusive
    team-03  carry                         2  PASS   PASS     1.14   0.00  +1.499e-04   +5.47%  [-2.77e-04, +5.89e-04]    60%  evidence against  inconclusive
    team-04  regime_gated_mean_reversion   3  PASS   PASS     1.69  -0.41  +5.098e-04  +18.61%  [-3.94e-04, +1.43e-03]    50%  evidence against  inconclusive
    team-05  convex_vol_breakout           3  PASS   PASS     0.71  -0.89  +9.003e-06   +0.33%  [-4.84e-04, +5.42e-04]    50%  evidence against  inconclusive
    team-06  trend                         3  PASS   PASS     0.32   0.01  +5.879e-05   +2.15%  [-5.90e-04, +7.44e-04]    40%  evidence against  inconclusive
    team-07  neutral_relative_value        3  PASS   PASS     1.10  -0.02  +1.903e-04   +6.94%  [-2.17e-04, +6.09e-04]    60%  evidence against  inconclusive
    team-08  carry                         3  PASS   PASS     1.39   0.01  +1.984e-04   +7.24%  [-3.42e-04, +7.51e-04]    60%  evidence against  inconclusive
    team-09  regime_gated_mean_reversion   3  PASS   PASS     0.05  -0.05  +5.898e-04  +21.53%  [-8.50e-04, +2.05e-03]    50%  evidence against  inconclusive
    team-10  convex_vol_breakout           3  PASS   PASS     0.92  -0.03  +5.349e-04  +19.52%  [-3.62e-04, +1.60e-03]    40%  evidence against  inconclusive
    team-12  neutral_relative_value        3  PASS   PASS     1.75   0.21  +2.995e-04  +10.93%  [-2.25e-04, +8.72e-04]    40%  evidence against  inconclusive

## Sealed Holdout Results (2023-07-03T00:00:00Z -> 2025-06-30T00:00:00Z)

    team             model  family                      rnd   devSh  hold1x  hold2x   ret1x%     dd%   beta  regimes  phase_gates
    team-02          auto   neutral_relative_value        3   0.92   1.67   1.54  36.00%   5.91%  -0.04  n/a      clear
    team-12          auto   neutral_relative_value        3   1.75   1.50   1.29  23.81%   4.95%  -0.01  n/a      clear
    team-08          auto   carry                         3   1.39   0.30   0.11   3.70%   7.08%  -0.05  n/a      sign_test:4/8<0.60
    team-10          auto   convex_vol_breakout           3   0.92   0.26   0.15   5.43%  15.04%   0.04  n/a      drawdown, worst_day, account_survived, sign_test:4/8<0.60
    team-09          auto   regime_gated_mean_reversion   3   0.05   0.06  -0.00  -0.09%  15.10%   0.04  n/a      drawdown, worst_day, account_survived, net_exposure, underwater_duration, scorecard:chop:chop_large_loss@2023-07-02, scorecard:rally:rally_large_loss@2023-12-31, scorecard:risk:net_ceiling, scorecard:failed, sign_test:1/8<0.60
    team-03          auto   carry                         2   1.14  -0.05  -0.58  -1.38%   7.61%  -0.03  n/a      sign_test:4/8<0.60
    team-04          auto   regime_gated_mean_reversion   3   1.69  -0.29  -0.40  -4.24%   8.24%  -0.00  n/a      sign_test:3/8<0.60
    team-07          auto   neutral_relative_value        3   1.10  -0.40  -0.69  -3.59%   7.10%   0.00  n/a      underwater_duration, sign_test:3/8<0.60
    team-06          auto   trend                         3   0.32  -0.42  -0.56  -5.49%  12.13%   0.01  n/a      drawdown, valid_decisions, underwater_duration, scorecard:rally:rally_large_loss@2023-12-31, scorecard:failed, sign_test:3/8<0.60
    team-05          auto   convex_vol_breakout           3   0.71  -0.66  -0.69  -8.69%   9.23%   0.01  n/a      underwater_duration, scorecard:scorecard:rally:capture_windows 0/3 < required 2, scorecard:failed, sign_test:1/8<0.60

## Sealed Catchup Results (2025-07-07T00:00:00Z -> 2026-11-24T00:00:00Z)

    team             model  family                      rnd   devSh  catc1x  catc2x   ret1x%     dd%   beta  regimes  phase_gates
    team-02          auto   neutral_relative_value        3   0.92   0.85   0.70  10.52%   5.92%  -0.09  FAIL     clear
    team-08          auto   carry                         3   1.39   0.45   0.30   3.75%   7.51%  -0.07  FAIL     clear
    team-03          auto   carry                         2   1.14   0.19   0.01   1.48%   3.60%  -0.05  FAIL     sign_test:3/6<0.60
    team-12          auto   neutral_relative_value        3   1.75  -0.45  -0.72  -4.12%   5.61%  -0.02  FAIL     sign_test:3/6<0.60
    team-05          auto   convex_vol_breakout           3   0.71  -0.46  -0.64  -4.51%   8.44%  -0.04  FAIL     scorecard:rally:rally_large_loss@2025-07-06, scorecard:rally:rally_large_loss@2026-07-05, scorecard:failed, sign_test:2/6<0.60
    team-09          auto   regime_gated_mean_reversion   3   0.05  -0.64  -0.68  -7.87%  15.17%  -0.01  FAIL     drawdown, account_survived, net_exposure, scorecard:risk:net_ceiling, scorecard:failed, sign_test:1/6<0.60
    team-04          auto   regime_gated_mean_reversion   3   1.69  -0.70  -0.87  -4.83%  11.52%  -0.01  FAIL     scorecard:rally:rally_large_loss@2025-07-06, scorecard:failed, sign_test:2/6<0.60
    team-07          auto   neutral_relative_value        3   1.10  -0.70  -1.20  -4.58%   7.23%  -0.01  FAIL     scorecard:rally:rally_large_loss@2025-07-06, scorecard:failed, sign_test:2/6<0.60
    team-10          auto   convex_vol_breakout           3   0.92  -1.07  -1.11 -10.82%  15.42%   0.02  FAIL     drawdown, account_survived, scorecard:rally:rally_large_loss@2025-07-06, scorecard:failed, sign_test:1/6<0.60
    team-06          auto   trend                         3   0.32    n/a    n/a   0.00%   0.00%   0.00  FAIL     activity, valid_decisions, scorecard:risk:vol_footprint_floor, scorecard:failed, sign_test:0/6<0.60

## V63 Generalization Ranking (Certified Required to Win)

    rank  team             family                      score  worst_regime  decay  certified  verdict
       1  team-03          carry                        -1.28  rally          1.19  False      inconclusive
       2  team-09          regime_gated_mean_reversion  -1.66  crash          0.69  False      inconclusive
       3  team-02          neutral_relative_value       -2.07  chop           0.82  False      inconclusive
       4  team-07          neutral_relative_value       -2.18  chop           1.80  False      inconclusive
       5  team-12          neutral_relative_value       -2.41  chop           2.21  False      inconclusive
       6  team-08          carry                        -2.59  chop           1.10  False      inconclusive
       7  team-05          convex_vol_breakout          -3.42  rally          1.37  False      inconclusive
       8  team-10          convex_vol_breakout          -3.50  chop           1.99  False      inconclusive
       9  team-04          regime_gated_mean_reversion  -3.76  chop           2.39  False      inconclusive
      10  team-06          trend                        -5.14  crash          9.32  False      inconclusive

## Summary

    teams in field             12
    rounds measured            36 of 36
    teams passing book gates   10 of 12 (team-02, team-03, team-04, team-05, team-06, team-07, team-08, team-09, team-10, team-12)
    ablation-certified books   0 (none)

