# V14 research round review

generated 2026-11-20T03:26:14Z

## What was tested

    release identity      96b22473994b284c01645d959a498a590a1a133e1bc04d3ae4f57b3e66618703
    data generation      b5e0ca863d20eb52ef6654de7300564cc06416c467407da5a435049dce2a7549
    implementation       5bf580cdad4bc4661d7ab1dfef8ab93ae1bffc186a13904b3f2f4b8d0c8f06e3
    training             2021-10-04T00:00:00Z -> 2024-07-08T00:00:00Z
    development          2024-07-15T00:00:00Z -> 2025-07-14T00:00:00Z

Each round: the team worked in its lane, then the host measured the files it left with the same
engine for every team, at every declared cost multiplier. Feedback was written into the lane and
carried into the next round.

Book gates (a book must clear all of them before its signal can be judged):

    maximum_annual_fill_cost_fraction      0.05
    maximum_annual_turnover                104
    maximum_drawdown                       0.12
    maximum_symbol_gross_share             0.25
    maximum_underwater_hours               13140
    maximum_worst_day_loss                 0.05
    minimum_active_hour_fraction           0.1
    minimum_mean_lower_bound               0
    minimum_positive_fold_fraction         0.625
    minimum_sharpe_lower_bound             0

Signal test: pooled paired comparison against a matched control (the same universe, sizing and
stops, with the signal removed, levered to the book's own risk), requiring the one-sided 5%
interval to exclude zero, the pooled estimate to reach the materiality floor, and 5 of 8 folds
positive.

## Results

    team     rnd  sharpe    dev      dd    under   folds  verdict
    team-01    1    0.47   0.23   6.58 15188 5/8    failed
    team-01    2    1.39   2.01   6.51 5840 5/8    passes
    team-01    3    1.39   2.01   6.51 5840 5/8    passes
    team-02    1    0.90   0.51   8.67 11579 6/8    failed
    team-02    2    1.91   1.74   8.95 4328 8/8    passes
    team-02    3    0.90   0.51   8.67 11579 6/8    failed
    team-03    1    1.07   1.28  11.93 14611 5/8    failed
    team-03    2    0.68  -1.29  15.13 11902 6/8    failed
    team-03    3    1.80   2.09   6.41 2563 6/8    passes
    team-04    1    1.42  -0.16  11.43 5209 8/8    failed
    team-04    2    1.34   0.48   7.64 7115 5/8    failed
    team-04    3    1.00   0.34  12.73 10439 5/8    failed
    team-05    3    1.41   1.40   7.77 4222 6/8    passes
    team-06    1    1.30   1.84  12.31 5983 5/8    failed
    team-06    2    1.13   0.12   6.60 6656 8/8    failed
    team-06    3    1.33   1.05  11.10 5272 6/8    passes
    team-07    1    1.51   1.81   4.72 6002 5/8    failed
    team-07    2    1.50   1.06   8.52 4948 6/8    failed
    team-07    3    1.19   0.81   8.57 6774 6/8    passes
    team-08    1    1.07   1.04  12.86 6355 6/8    failed
    team-08    2    1.41   1.05   4.27 6314 7/8    passes
    team-08    3    2.02   2.02   6.46 3775 7/8    passes

## Why a round failed

    team-01 round 1: development, full_account_safety, underwater_duration   (at 2x cost: development, full_account_safety, underwater_duration)
    team-02 round 1: passes at 1x cost   (at 2x cost: development)
    team-02 round 3: passes at 1x cost   (at 2x cost: development)
    team-03 round 1: full_account_safety, underwater_duration   (at 2x cost: carried_account_drawdown, drawdown, full_account_safety, underwater_duration)
    team-03 round 2: account_survived, all_fold_risk_activity_costs, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety   (at 2x cost: account_survived, all_fold_risk_activity_costs, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety)
    team-04 round 1: development   (at 2x cost: all_fold_risk_activity_costs, development)
    team-04 round 2: development   (at 2x cost: development)
    team-04 round 3: carried_account_drawdown, development, drawdown, full_account_safety   (at 2x cost: carried_account_drawdown, development, drawdown, full_account_safety)
    team-06 round 1: carried_account_drawdown, drawdown, full_account_safety   (at 2x cost: carried_account_drawdown, drawdown, full_account_safety)
    team-06 round 2: development   (at 2x cost: development)
    team-07 round 1: passes at 1x cost   (at 2x cost: positive_fold_fraction)
    team-07 round 2: passes at 1x cost   (at 2x cost: all_fold_risk_activity_costs, fill_costs, full_account_safety)
    team-08 round 1: carried_account_drawdown, development, drawdown, full_account_safety   (at 2x cost: carried_account_drawdown, development, drawdown, full_account_safety)

## Signal test verdicts

    team     rnd  identity      numerical   mechanism   eligible  ablation effects
    team-01    1  00b85ecc6a42  failed      not_run     False    []
    team-01    3  4c537e77c6de  failed      not_run     False    []
    team-02    1  7d11d7bb802a  failed      not_run     False    []
    team-02    2  12c2482b78e8  failed      not_run     False    []
    team-04    2  9554aeec8563  failed      not_run     False    []
    team-04    2  dab81f1d8477  failed      not_run     False    []
    team-06    2  5836b7fb9976  failed      not_run     False    []
    team-07    3  10c6c8655360  passed      failed      False    [-0.000805, -0.00077173, -0.0005223]

## Organizer signal test on each team's best passing book

    team     rnd  identity      book Sh   ctrl Sh   effect/day    interval                        folds  verdict
    team-01    2  7258ba9a7de8    1.39     0.96  +1.566e-05  [-8.365e-05, +1.165e-04]    62%  inconclusive
    team-02    2  8e679e37f9d8    1.91     0.65  +4.575e-04  [+1.629e-04, +7.627e-04]    75%  certified
    team-03    3  03091a13348f    1.80     0.95  +8.156e-05  [-2.026e-04, +3.517e-04]    50%  evidence against
    team-05    3  6dfee0f9b0f6    1.41     0.71  +1.626e-04  [+5.618e-05, +2.686e-04]    75%  certified
    team-06    3  26dcd201c139    1.33     0.86  +2.209e-04  [+1.153e-04, +3.292e-04]   100%  certified
    team-07    3  76b44c6b3789    1.19     0.64  +1.110e-04  [-2.812e-04, +5.008e-04]    38%  evidence against
    team-08    3  c54125a4a5e7    2.02     0.94  +3.760e-04  [+2.680e-05, +7.233e-04]    75%  certified

    certified by this test: 4
      team-02 round 2: +4.57e-04/day over holding, 75% of folds positive
      team-05 round 3: +1.63e-04/day over holding, 75% of folds positive
      team-06 round 3: +2.21e-04/day over holding, 100% of folds positive
      team-08 round 3: +3.76e-04/day over holding, 75% of folds positive

## Summary

    rounds measured            22
    teams with a passing book  7 of 10  team-01, team-02, team-03, team-05, team-06, team-07, team-08
    participant signal tests   8
    certified strategies       4  (organizer-side reproduction)

