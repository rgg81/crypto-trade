# Rules

**Goal: a general model that earns money in every market condition: crash, rally and flat.** It will
be judged on dates you cannot see. A book fitted closely to the visible years will fail there.

## What you trade

Every Monday 00:00 UTC your strategy returns target weights for the 40 most traded perpetual futures
of that week. They are filled at the open three hours later. Between Mondays a position only closes
by its stop loss or because the coin is delisted. The coin list changes every week. Many coins in it
were later delisted, and some lost almost everything first.

## What you see

Hourly prices and volumes, funding payments, the weekly coin list and delisting notices, from
2020-01-01 to 2024-12-15. Your book is graded from 2021-01-18. The table in `RULES.json` says which
visible quarters were a crash (the 40 coins together fell 15% or more), a rally (rose 20% or more)
or flat.

## How the edition is decided

1. **Rounds.** After each of the 3 rounds the official engine replays your book on the visible years
   and you get its results per condition, next to simple reference books. This never ranks or removes
   you, and your visible Sharpe ratio is not part of any score.
2. **The hidden exam**, once, on your final book, at doubled costs. It uses two groups of coins on
   later dates: the 40 most traded, and the next 40. The score is the average of the two Sharpe
   ratios. You get no data or feedback for the second group, so do not depend on what only the
   biggest coins do.
3. A book passes the hidden exam if its score is above zero, it respects every limit below, and it
   does not lose more than 7.5% in total in any one condition, after scaling to 10% volatility.
4. The three best books that pass are combined and run on live data.

## Limits, checked on the top 40

| Limit | Value |
|---|---|
| Drawdown from the peak, hourly | below 15%; at 15% the account is closed for good |
| Weight of one coin | at most 15% of capital, and at most 25% of what is invested |
| Invested in total | at most 100% of capital |
| Longs minus shorts | at most 45% of capital, and at most half of what is invested |
| Market beta | between -0.5 and 0.5 |
| Effective number of positions, `1 / sum(share^2)` | at least 12 on average |
| Stop loss of each position | 3% to 18% |
| Turnover, one way | at most 104 times capital per year |
| Trading costs | at most 5% of capital per year |
| Weeks with an invalid book | at most 1%, and **the first one closes the account for good** |

**Aim for 10% yearly volatility.** Feedback flags anything outside 8% to 12%. A Sharpe ratio does
not improve with size, but a book that is too large meets the 15% drawdown limit.

**One invalid book ends everything.** An error in `decide()`, or a book that breaks a rule, such as a
coin that is not in this week's `ctx.universe`, sells all positions and no later book is traded. Never
return last week's book as a fallback: some of its coins may have left the list. Return `Book(())`,
which is cash and always valid.

**Stops change the balance.** When stops close many shorts in a rally, the longs that remain can
pass the 45% limit on longs minus shorts. Leave room for that.

## Your files, in /work/lane

- `strategy.py` with `build_strategy(configuration)`, which returns an object with
  `decide(self, ctx)`. See `API.md`.
- `configuration.json` with your assigned `"family"` and at most 5 numbers or switches.
- `NOTES.md`: why the idea should work on dates nobody has seen, what you tried, what failed.
- In round 3 only, `final.json` with `{"round": n}`: the round you enter in the hidden exam. Without
  it, your last round with a valid replay is entered.

## Source code

- Imports: `t62sdk`, numpy, pandas, scipy, sklearn, statsmodels, lightgbm and pure Python modules
  such as `math` and `collections`. No files, network, clock or `eval`.
- No coin names and no dates. BTC and ETH may be used as benchmarks: `ctx.benchmark("BTC", ...)`.
  If you remember what a coin did in some year, do not use it. It will not repeat on hidden dates.
- `fit()` is not used. If you want to train a model, train it inside `decide()` on `ctx.bars(...)`.
- One decision should take well under a second.

A refused file is not the end: you are told why and can repair it.
