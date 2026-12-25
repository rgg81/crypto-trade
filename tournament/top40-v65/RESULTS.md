# V65: results so far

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
