# V14 edition review, both builds

The edition ran on two implementation identities. The first covered teams 01-08. While it
was closing, a legacy validation was found that hardcodes the engine's original eight-team
roster, so teams 09 and 10 were refused at launch in every round: no jail, no turn, three
seconds of clock each time. The check was replaced with the team-name shape (the ledger
already proves membership before that point), the kit was rebuilt with the corrected
participant manual, and teams 09 and 10 ran on the second identity.

    build  implementation  teams       rounds measured
    A      96b22473994b    teams 01-08   22
    B      30dcf6e93165    teams 09-10   6

The two builds differ only in that validation line. Nothing about the data, the gates, the
cost views or the signal test changed between them, so results can be read side by side -
but they are not pooled into a single tournament score, because they are not one program.

## Every round

    build  team     rnd  sharpe    dev      dd   under  folds  verdict
    A      team-01    1    0.47   0.23   6.58  15188 5/8   failed
    A      team-01    2    1.39   2.01   6.51   5840 5/8   passes
    A      team-01    3    1.39   2.01   6.51   5840 5/8   passes
    A      team-02    1    0.90   0.51   8.67  11579 6/8   failed
    A      team-02    2    1.91   1.74   8.95   4328 8/8   passes
    A      team-02    3    0.90   0.51   8.67  11579 6/8   failed
    A      team-03    1    1.07   1.28  11.93  14611 5/8   failed
    A      team-03    2    0.68  -1.29  15.13  11902 6/8   failed
    A      team-03    3    1.80   2.09   6.41   2563 6/8   passes
    A      team-04    1    1.42  -0.16  11.43   5209 8/8   failed
    A      team-04    2    1.34   0.48   7.64   7115 5/8   failed
    A      team-04    3    1.00   0.34  12.73  10439 5/8   failed
    A      team-05    3    1.41   1.40   7.77   4222 6/8   passes
    A      team-06    1    1.30   1.84  12.31   5983 5/8   failed
    A      team-06    2    1.13   0.12   6.60   6656 8/8   failed
    A      team-06    3    1.33   1.05  11.10   5272 6/8   passes
    A      team-07    1    1.51   1.81   4.72   6002 5/8   failed
    A      team-07    2    1.50   1.06   8.52   4948 6/8   failed
    A      team-07    3    1.19   0.81   8.57   6774 6/8   passes
    A      team-08    1    1.07   1.04  12.86   6355 6/8   failed
    A      team-08    2    1.41   1.05   4.27   6314 7/8   passes
    A      team-08    3    2.02   2.02   6.46   3775 7/8   passes
    B      team-09    1    1.93   2.11   5.69   5277 6/8   passes
    B      team-09    2    1.93   2.11   5.69   5277 6/8   passes
    B      team-09    3    1.93   2.11   5.69   5277 6/8   passes
    B      team-10    1    1.48   1.83   7.71   6222 5/8   failed
    B      team-10    2    1.54   1.94   7.41   2942 5/8   passes
    B      team-10    3    1.52   2.80   6.67   9140 3/8   failed

## Signal test on each team's best passing book

    build  team     rnd  book Sh  ctrl Sh   effect/day    interval                      folds  verdict
    A      team-01    2     1.39     0.96  +1.566e-05  [-8.365e-05, +1.165e-04]    62%  inconclusive
    A      team-02    2     1.91     0.65  +4.575e-04  [+1.629e-04, +7.627e-04]    75%  certified
    A      team-03    3     1.80     0.95  +8.156e-05  [-2.026e-04, +3.517e-04]    50%  evidence against
    A      team-05    3     1.41     0.71  +1.626e-04  [+5.618e-05, +2.686e-04]    75%  certified
    A      team-06    3     1.33     0.86  +2.209e-04  [+1.153e-04, +3.292e-04]   100%  certified
    A      team-07    3     1.19     0.64  +1.110e-04  [-2.812e-04, +5.008e-04]    38%  evidence against
    A      team-08    3     2.02     0.94  +3.760e-04  [+2.680e-05, +7.233e-04]    75%  certified
    B      team-09    1     1.93     0.91  +1.170e-04  [-1.561e-05, +2.495e-04]    50%  evidence against
    B      team-10    2     1.54     0.64  +1.762e-04  [-6.574e-05, +4.347e-04]    50%  evidence against

## Certified strategies: 4

    team-02 round 2  +4.57e-04/day over holding, 75% of folds positive   (build A)
    team-08 round 3  +3.76e-04/day over holding, 75% of folds positive   (build A)
    team-06 round 3  +2.21e-04/day over holding, 100% of folds positive   (build A)
    team-05 round 3  +1.63e-04/day over holding, 75% of folds positive   (build A)

## What the reader should weigh

    team-05  ran one round, not three: an earlier infrastructure cascade emptied two of them.
             Its single book certified anyway.
    team-09  submitted the same book in all three rounds. It passes every gate, but three
             identical rounds are one experiment, not three.
    team-10  failed its first and last rounds on fold consistency at 2x costs; round 2 passed.
    teams    every certified result above came from an organizer-side reproduction of the
             signal test on the exact measured bytes, not from a participant-run evaluation.

No real orders were placed and no capital was committed anywhere in this edition.
