# V65: results so far

## Holdout (step 7, opened once on 2026-12-26)

2024-12-23 to 2026-12-21, 104 weeks, doubled costs. The 12 books and the data were committed
(`772d1c87`) before the first sealed price was read. All 58 books ran without an engine error.

**Three teams score about +0.60 and two of them advance: team-11 and team-06.** Team-01 lost 7.9% in
crash quarters and the limit is 7.5%. The rule was fixed before, so it stays out of the final book.

| Book | Score | Top 40 | Next 40 | Crash | Rally | Flat | Advances | Why not | Stopped early |
|---|---|---|---|---|---|---|---|---|---|
| team-01 | +0.61 | +0.84 | +0.38 | -7.9% | +14.0% | +7.9% | no | loss in crash |  |
| team-11 | +0.61 | +0.58 | +0.64 | +2.5% | +2.0% | +5.1% | yes |  |  |
| team-06 | +0.60 | +0.64 | +0.55 | +1.0% | +5.4% | +4.6% | yes |  |  |
| team-07 | +0.10 | -0.01 | +0.21 | -17.8% | +10.6% | +9.2% | no | loss in crash | next: 15% drawdown |
| cash | - | - | - | - | - | - | no | never traded in the visible period | |
| momentum | -0.01 | -0.46 | +0.43 | -10.9% | +0.9% | +3.4% | no | drawdown, loss in crash, score | top: 15% drawdown |
| mix | -0.08 | -0.46 | +0.30 | -7.5% | +0.5% | -1.8% | no | drawdown, loss in crash, score | top: 15% drawdown |
| team-08 | -0.14 | -0.68 | +0.40 | -6.1% | +0.1% | -2.0% | no | score |  |
| team-12 | -0.15 | +0.04 | -0.35 | -2.0% | +3.4% | -1.4% | no | score | next: 15% drawdown |
| team-10 | -0.18 | +0.11 | -0.47 | -2.4% | +6.1% | -2.4% | no | score |  |
| trend | -0.45 | -0.33 | -0.56 | -9.3% | +3.5% | -1.4% | no | net exposure, largest coin, loss in crash, score | next: 15% drawdown |
| carry | -0.47 | -1.04 | +0.11 | -7.1% | -2.9% | -4.7% | no | drawdown, score | top: 15% drawdown, next: 15% drawdown |
| team-02 | -0.49 | -0.04 | -0.94 | -3.1% | +4.7% | -2.9% | no | score |  |
| long | -0.62 | -0.69 | -0.55 | -17.2% | +6.8% | +0.0% | no | drawdown, net to gross, loss in crash, score | top: 15% drawdown, next: 15% drawdown |
| team-04 | -0.66 | -0.62 | -0.70 | -3.8% | -1.1% | -4.1% | no | score |  |
| team-09 | -0.75 | -0.63 | -0.87 | -14.1% | +3.7% | -0.3% | no | loss in crash, score |  |
| team-05 | -0.85 | -0.85 | -0.84 | -9.1% | +0.8% | -2.3% | no | loss in crash, score |  |
| team-03 | -1.11 | -0.81 | -1.42 | -6.9% | -0.4% | +0.0% | no | score |  |

**Against luck**

- 2 of 40 random books advance (5%; it was 30% in 2023-2024). Their mean score is -0.50 and the best one
  has +0.29. No random book reaches any of the three leading teams.
- None of the six reference books advances. The best is momentum with -0.01.
- The mean of the 12 teams is -0.20. The three trend teams have +0.61, +0.61 and +0.60. The other nine
  average -0.47, the same as random books. The families were assigned before, but looking at them
  separately was not a planned test.
- Across teams, visible Sharpe and holdout score correlate 0.65. For random books it is 0.01.

**Final book** (weights from visible volatility, fixed in `catchup.json`): team-11 51%, team-06 49%.

| Final book | Sharpe | Return, 2 years | Worst drop | First year | Second year |
|---|---|---|---|---|---|
| Top 40 | +0.63 | +10.1% | 5.9% | +13.2% | -2.8% |
| Next 40 | +0.65 | +8.1% | 5.9% | +10.2% | -2.0% |

**What this does not prove**

- **All the profit is from the first year.** In the second one the book lost a little in both groups.
- The 90% range of its top-40 Sharpe is -0.24 to +1.51 (resampled in blocks of three weeks). About 1
  chance in 9 that the true value is zero or less, before counting that it was picked from 12.
- It is one idea twice: both members follow the coins that keep getting bought (share of taker
  buying) plus trend. Their daily returns correlate 0.86, so the second one spreads little risk.
- Visible Sharpe was 1.3 to 1.4 and the holdout gave 0.6: less than half.
- Team-06 recognises a list of thinly traded coins, invests less there and cuts its longs. It built this on
  visible data and no rule forbids it. The catchup trades only the top 40.

## Field (step 6, finished 2026-12-26 08:25 UTC)

36 of 36 rounds, all valid, one kit. Every team named its round 3 book.

| Team | Family | Visible Sharpe (top 40) | Holdout score |
|---|---|---|---|
| team-11 | trend | +1.41 | +0.61 |
| team-07 | neutral_relative_value | +1.30 | +0.10 |
| team-06 | trend | +1.29 | +0.60 |
| team-02 | neutral_relative_value | +1.26 | -0.49 |
| team-12 | neutral_relative_value | +1.22 | -0.15 |
| team-01 | trend | +1.13 | +0.61 |
| team-03 | carry | +1.03 | -1.11 |
| team-10 | convex_vol_breakout | +0.90 | -0.18 |
| team-08 | carry | +0.87 | -0.14 |
| team-09 | regime_gated_mean_reversion | +0.83 | -0.75 |
| team-04 | regime_gated_mean_reversion | +0.83 | -0.66 |
| team-05 | convex_vol_breakout | +0.40 | -0.85 |

The agents of teams 05, 06 and 08 were cut off in round 1 when the computer ran out of memory. The
runner restarted them. Team 08 got its full 90 minutes again. Teams 05 and 06 kept their files, lost
their conversation and went on with the 40 minutes they had left. Rounds 2 and 3 were complete.

## Practice holdout (step 3, 2026-12-25)

Six reference books and 40 random books went through the holdout code with 2023 and 2024 as the
"sealed" years. Nothing after 2024-12-30 was read. The rules were frozen before (`a41ac232`).

**12 of 40 random books advance: 30%.** The simulation behind the approved rules says 32% for a book
without skill. With 40 books the uncertainty is about 7 points either way.

| | Top 40 | Next 40 | Average of both |
|---|---|---|---|
| Mean Sharpe of the random books | +0.18 | -0.43 | -0.12 |
| Spread between random books | 0.84 | 0.68 | 0.57 |

- The two exams are nearly independent: across random books they correlate 0.12.
- The best of 12 random books still scores +0.74 on average. A holdout win is weak evidence alone.
- Visible and holdout Sharpe of the random books correlate -0.20, so a good visible result says
  nothing about a book without skill.
- Six positive random books were excluded: four only for longs minus shorts above 45% (stops had
  closed one side), one for its drawdown, one for its loss in flat quarters.

| Reference | 2021-2022 | Top 40 | Next 40 | Score | Result |
|---|---|---|---|---|---|
| Funding carry | +0.38 | +1.26 | +0.77 | **+1.01** | advances |
| Trend | -1.19 | +0.98 | +0.36 | +0.67 | no: net exposure, largest coin |
| Mix of carry, trend, momentum | +0.26 | +0.64 | +0.17 | +0.40 | no: net exposure |
| Equal-weight long | +0.04 | -0.13 | -0.05 | -0.09 | no: drawdown, net to gross, score |
| Momentum | -0.35 | +0.11 | -0.33 | -0.11 | no: score |
| Cash | | | | | no: never traded |

Over all four visible years carry has a Sharpe ratio of +0.75 and is the only reference that respects
every limit (crash +0.83, rally +1.52, flat -0.12). **It is the book the teams have to beat.**

The random books' medians: turnover 11.7 times capital a year, 52% invested, volatility 9.9%,
drawdown 11.3%. V63's teams had 8.6, 35% and 8.4%.

## Rehearsal with old books (step 4, 2026-12-25)

The 24 last-round books of V62 and V63, on the correct data, through the same practice holdout
(2023 and 2024). They are strategies written by LLM teams, but for other rules and on survivor data.

**7 of 24 advance: 29%, the same as random books (30%).** Their mean score is -0.06, against -0.12 for
random books. V62's teams could see data to July 2024, so most of these two "sealed" years was
training data for them, and it still did not help. These books are not V65 candidates.

| Advances | Visible 2021-2022 | Score |
|---|---|---|
| V63 team-12 | +1.06 | **+1.29** |
| V63 team-02 | +0.50 | +0.75 |
| V63 team-07 | -0.44 | +0.43 |
| V62 team-02 | +0.19 | +0.41 |
| V62 team-09 | +0.66 | +0.15 |
| V62 team-08 | -0.52 | +0.14 |
| V63 team-10 | +0.09 | +0.09 |

The engine handled 7,416 weekly decisions, 25,484 stops and 82 delistings without an error. V63's old
data had no delisting. The 295 invalid weeks are all V63 team-06's: it returned an old book with coins
that had left the list. That showed that the engine closes an account for good after one invalid
book, which the kit now says and simulates.
