# Rules

**Goal: a general model built on one idea, which earns money that nobody else earns.** It will be judged
on coins you have never seen and on dates you have never seen. A book fitted closely to the visible
data will fail there.

## What you trade

Every Monday 00:00 UTC your strategy returns target weights for the 40 most traded coins of that week.
They are filled at the open three hours later. Between Mondays a position only closes by its stop
loss or because the coin is delisted. The coin list changes every week. Many coins in it were later
delisted, and some lost almost everything first.

## What you see

Hourly prices and volumes, funding payments, the weekly coin list and delisting notices, from
2020-07-06 to 2026-12-20, for two thirds of all coins. Your book is graded from 2021-01-18; in the first
months the list has fewer than 40 coins. The other third of the coins is hidden. `RULES.json` says
which visible quarters were a crash (the coins together fell 15% or more), a rally (rose 20% or more)
or flat.

## One idea per team

Your idea is yours alone: no other team has it, so stay with it. A mixture of several known effects is
not an idea.

**What everybody finds earns nothing.** An earlier tournament ended with a book that mostly follows
trends. `/work/kit/docs/common.csv` holds the daily returns of that book (`v65`) and the average of the
coins (`market`). Your **unique Sharpe** is the Sharpe ratio of what is left of your returns after both
are removed by a regression. The simulator prints it. A trend book scores about zero.

## How the edition is decided

1. **Rounds.** After each of the 3 rounds the official engine replays your book on the visible data and
   you get its results. This never ranks or removes you, and it is not part of any score.
2. **Hidden coins**, once: your final book on the hidden third of the coins, at doubled costs. It passes
   if it respects every limit below, its Sharpe is above zero and its unique Sharpe is above zero.
   All books that pass are combined; a higher unique Sharpe gets a larger share.
3. **Hidden dates**, once: the combined book in a different period.

What this means for your code:

- The hidden coins are smaller than the visible ones. **BTC and ETH may not be in the list you can
  trade**, but you can always read their prices with `ctx.benchmark`.
- In one hidden test **nobody pays funding**: `ctx.funding(...)` is an empty table and there are no
  notices. Your book must work there too. Test it with `--no-funding`.
- Everything must be relative. A rule with a fixed dollar volume, price or coin will break.

## Limits

| Limit | Value |
|---|---|
| Drawdown from the peak, hourly | below 15%; at 15% the account is closed for good |
| Weight of one coin | at most 15% of capital, and at most 25% of what is invested |
| Invested in total | at most 100% of capital |
| Longs minus shorts | at most 45% of capital. Being only long or only short is allowed |
| Market beta, over the whole test | between -0.5 and 0.5 |
| Effective number of positions, `1 / sum(share^2)` | at least 12 on average |
| Stop loss of each position | 3% to 18% |
| Turnover, one way | at most 104 times capital per year |
| Trading costs | at most 5% of capital per year |
| Weeks with an invalid book | at most 1%, and **the first one closes the account for good** |

**Aim for 5.5% yearly volatility, between 4% and 7%.** The hidden test lasts almost five years, and in
that time a good book of 10% volatility meets the 15% drawdown limit more often than not. A small book
loses nothing: its share in the combined book is raised to match.

**Measure with stops and costs from the start.** Ideas look much better in a quick study without them.
Use `simulate` early, and take its number, not the study's.

**A weak market condition is allowed.** Your book is one part of a team. Do not add a second effect only
to repair a bad quarter.

**One invalid book ends everything.** An error in `decide()`, or a book that breaks a rule, such as a
coin that is not in this week's `ctx.universe`, sells all positions and no later book is traded. Never
return last week's book as a fallback: some of its coins may have left the list. Return `Book(())`,
which is cash and always valid.

**Stops change the balance.** When stops close many shorts in a rally, the longs that remain can
pass the 45% limit on longs minus shorts. Prices do the same to a book that is only long or only
short. `enforce_exposure_limits` therefore stops at 35% on Monday.

## Your files, in /work/lane

- `strategy.py` with `build_strategy(configuration)`, which returns an object with
  `decide(self, ctx)`. See `API.md`.
- `configuration.json` with your assigned `"idea"` and at most 5 numbers or switches.
- `NOTES.md`: why the idea should work on coins and dates nobody has seen, what you tried, what failed.
- In round 3 only, `final.json` with `{"round": n}`: the round you enter in the hidden tests. Without
  it, your last round with a valid replay is entered.

## Source code

- Imports: `t62sdk`, numpy, pandas, scipy, sklearn, statsmodels, lightgbm and pure Python modules
  such as `math` and `collections`. No files, network, clock or `eval`.
- No coin names and no dates. BTC and ETH may be used as benchmarks: `ctx.benchmark("BTC", ...)`.
  If you remember what a coin did in some year, do not use it. It will not repeat in the hidden tests.
- `fit()` is not used. If you want to train a model, train it inside `decide()` on `ctx.bars(...)`.
- One decision should take well under a second. A trained model may take up to 20 seconds in the
  weeks in which it trains, and it should not train every week.

A refused file is not the end: you are told why and can repair it.
