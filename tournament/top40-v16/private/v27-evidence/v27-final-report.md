# V27 research round review

generated 2026-11-28T09:49:57Z

## What was tested

    release identity      f69ab519f3d67132bfd2990189f36795add12c6f4caad617b65c4841beb9f863
    data generation      3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0
    implementation       001cd4fd134fb44be73449f227235a150434f2ac5969492d04f59aed5a99ea9c
    training             2021-10-04T00:00:00Z -> 2024-07-08T00:00:00Z
    development          2024-07-15T00:00:00Z -> 2025-06-30T00:00:00Z

Each round: the team worked in its lane, then the host measured the files it left with the same
engine for every team, at every declared cost multiplier. Feedback was written into the lane and
carried into the next round.

Book gates (a book must clear all of them before its signal can be judged):

    maximum_absolute_net_exposure          0.5
    maximum_annual_fill_cost_fraction      0.05
    maximum_annual_turnover                104
    maximum_drawdown                       0.12
    maximum_invalid_decision_share         0.01
    maximum_market_beta                    0.5
    maximum_symbol_gross_share             0.25
    maximum_underwater_hours               13140
    maximum_worst_day_loss                 0.05
    minimum_active_hour_fraction           0.1
    minimum_effective_breadth              12
    minimum_mean_lower_bound               0
    minimum_positive_fold_fraction         0.625
    minimum_sharpe_lower_bound             0

Signal test: pooled paired comparison against a matched control (the same universe, sizing and
stops, with the signal removed, levered to the book's own risk), requiring the one-sided 5%
interval to exclude zero, the pooled estimate to reach the materiality floor, and 5 of 8 folds
positive.

## Results

    team     rnd  sharpe    dev      dd    under   folds  verdict
    team-01    1    1.47   1.31   8.33 5344 6/8    passes
    team-01    2    1.98   1.43   8.97 5012 6/8    failed
    team-01    3    1.71   1.35   4.78 5095 6/8    passes
    team-02    1    0.39  -1.06  15.14 10612 4/8    failed
    team-02    2    1.55   1.63   5.98 5059 5/8    passes
    team-02    3    1.62   1.61   6.00 5243 4/8    failed
    team-03    1    0.62  -0.70  13.84 8736 5/8    failed
    team-03    2    1.49   1.50   6.19 5302 6/8    passes
    team-03    3    1.42   0.44  15.11 4903 7/8    failed
    team-04    1    0.46  -0.63  14.81 10612 6/8    failed
    team-04    2    0.81  -0.12   3.43 10612 5/8    failed
    team-04    3    n/a   n/a   0.00    0 0/8    failed
    team-05    1    1.22   0.74   7.03 6353 5/8    failed
    team-05    2    1.89   0.81   2.70 4978 7/8    passes
    team-05    3    1.30   0.89   7.79 6224 5/8    failed
    team-06    1    2.22   3.58   9.02 3940 7/8    passes
    team-06    2    2.37   3.90   7.84 3939 8/8    passes
    team-06    3    1.80   2.47   7.06 4105 7/8    failed
    team-07    1    1.48   1.43   7.57 4509 6/8    passes
    team-07    2    2.63   3.34   4.87 3297 7/8    passes
    team-07    3    2.08   2.13   4.43 2746 7/8    passes
    team-08    1    1.41   0.77   4.39 3359 7/8    passes
    team-08    2    2.02   1.45   5.25 4381 7/8    passes
    team-08    3    2.02   1.45   5.25 4381 7/8    passes
    team-11    1    0.82  -2.31  15.08 10612 6/8    failed
    team-11    2    1.34   0.13  10.57 9180 7/8    failed
    team-11    3    0.72  -0.81   5.63 5514 8/8    failed
    team-12    1    0.71   0.40   3.24 5912 4/8    failed
    team-12    2    0.75  -0.68  15.28 8516 7/8    failed
    team-12    3    0.71   0.40   3.24 5912 4/8    failed

## Why a round failed

    team-01 round 2: passes at 1x cost   (at 2x cost: all_fold_risk_activity_costs)
    team-02 round 1: account_survived, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety, positive_fold_fraction   (at 2x cost: account_survived, all_fold_risk_activity_costs, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety, positive_fold_fraction)
    team-02 round 3: positive_fold_fraction   (at 2x cost: positive_fold_fraction)
    team-03 round 1: carried_account_drawdown, development, drawdown, full_account_safety   (at 2x cost: carried_account_drawdown, development, drawdown, full_account_safety, positive_fold_fraction)
    team-03 round 3: account_survived, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety   (at 2x cost: account_survived, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety)
    team-04 round 1: carried_account_drawdown, development, drawdown, full_account_safety   (at 2x cost: account_survived, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety)
    team-04 round 2: development   (at 2x cost: development)
    team-04 round 3: activity, all_fold_risk_activity_costs, breadth, complete_account_survived, development, full_account_safety, net_exposure, positive_fold_fraction   (at 2x cost: activity, all_fold_risk_activity_costs, breadth, complete_account_survived, development, full_account_safety, net_exposure, positive_fold_fraction)
    team-05 round 1: all_fold_risk_activity_costs, breadth, development, full_account_safety, net_exposure   (at 2x cost: all_fold_risk_activity_costs, breadth, development, full_account_safety, net_exposure)
    team-05 round 3: all_fold_risk_activity_costs, breadth, development, full_account_safety, net_exposure   (at 2x cost: all_fold_risk_activity_costs, breadth, development, full_account_safety, net_exposure)
    team-06 round 3: passes at 1x cost   (at 2x cost: all_fold_risk_activity_costs)
    team-11 round 1: account_survived, all_fold_risk_activity_costs, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety   (at 2x cost: account_survived, all_fold_risk_activity_costs, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety)
    team-11 round 2: all_fold_risk_activity_costs, breadth, development, full_account_safety   (at 2x cost: all_fold_risk_activity_costs, breadth, development, full_account_safety)
    team-11 round 3: development   (at 2x cost: development)
    team-12 round 1: development, positive_fold_fraction   (at 2x cost: development, positive_fold_fraction)
    team-12 round 2: account_survived, all_fold_risk_activity_costs, breadth, carried_account_drawdown, complete_account_survived, development, drawdown, full_account_safety   (at 2x cost: account_survived, all_fold_risk_activity_costs, breadth, carried_account_drawdown, complete_account_survived, development, drawdown, fill_costs, full_account_safety)
    team-12 round 3: development, positive_fold_fraction   (at 2x cost: development, positive_fold_fraction)

## Signal test verdicts

    none: no team spent its optional engine run on the signal test

## Organizer signal test on each team's best passing book

    not run yet

## Summary

    rounds measured            30
    teams with a passing book  7 of 12  team-01, team-02, team-03, team-05, team-06, team-07, team-08
    participant signal tests   0
    certified strategies       0  (organizer-side reproduction)

No strategy was certified. A passing book is not a strategy: it only means the account
survived the gates. Certification needs the pooled signal test on that book.

