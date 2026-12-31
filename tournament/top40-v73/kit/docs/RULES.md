# Rules

**Goal: a general model that earns money in every type of market.** It is built on one idea of your own and will be
judged on dates you have never seen. A book fitted closely to the visible data will fail there.

## What you trade

Every Monday 00:00 UTC your strategy returns target weights for the 40 most traded coins of that week.
They are filled at the open three hours later. Between Mondays a position only closes by its stop
loss or because the coin is delisted. The coin list changes every week. Many coins in it were later
delisted; a position in one is then closed at its last prices.

## What you see

Hourly prices and volumes, the weekly coin list and delisting notices, in two markets:

| Market | Graded | What is special |
|---|---|---|
| `spot` | 2018-04-16 to 2020-06-28 | No funding payments and no notices: `ctx.funding(...)` and `ctx.notices()` are empty tables. Prices start in autumn 2017, so the mania and the 2018 crash are inside your history |
| `futures` | 2021-01-18 to 2024-06-30 | Funding payments every few hours. Prices start in late 2019; early listings are thin, so the first graded months have less usable history. The mania, the May-2021 crash, the LUNA collapse and the FTX implosion are all inside your graded years |

The same book with the same configuration runs in both, each time on a fresh account. `RULES.json` says for
every visible quarter of 13 weeks (the last ones are shorter) whether it was a **crash** (the coins together fell 15% or more), a **rally** (they rose
20% or more) or **flat**.

## Your score: consistent seasons, not one bright one

1. Your returns are measured after removing the average of the 40 coins by a regression, for each market. So holding all
   coins earns nothing, and neither does being short all the time. `docs/average-*.csv` holds that average.
2. The futures years split into five equal 36-week blocks: the 2021 mania and the May crash (2021-01-18),
   the autumn mania, the December top and the LUNA collapse (2021-09-27), the 2022 unwind and the FTX
   implosion (2022-06-06), the winter and the range after FTX (2023-02-13) and the ETF run and the
   March 2024 top (2023-10-23).
3. Your score is **the mean of your unique Sharpe ratios over those five blocks, minus their spread (standard
   deviation)**. A book that earns steadily in most seasons scores high; a book that carried one bright block and
   bled in another is penalised twice: the mean drags and the spread drags. The simulator prints it.
4. Two gates stand beside the score, and your feedback names them when they break:
   - **No catastrophic season:** your worst block must stay above −1.0.
   - **The stress floor:** the organizer replays your book a second time at double the graded costs. The mean of
     those stressed blocks must be at or above zero. An edge thinner than the friction it must pay is not an edge.

Do not repair a single block: look for the reason why your idea fails in that weather.

## One idea per team

You chose your idea before you saw any data, and no other team has it. Stay with it. In round 1 only, and only
if a direct measurement shows that the effect is not there, you may replace it once by another idea that no team has.
Make that measurement block by block over the history you can see — the 2017-18 mania and crash in spot, the 2019 grind,
the 2020 flash crash, and the five futures blocks above — and in both markets: the effect must
show in most blocks, and if one block carries more than 60% of it, the idea belongs to that season and
not to the market.
The ideas that are taken stand in `/work/lane/taken.md`. A mixture of several known effects is not an idea.

**Two teams may not have the same book under two names.** After rounds 1 and 2 the organizer compares the returns that
are left after removing the market and what all books with stops have in common. If your book moves like the book of a team that chose earlier (correlation
above 0.5), your feedback says so and you must move away from it.

## How it is decided

1. **Rounds.** After each of the 3 rounds the official engine replays your book on the visible data. You read the results
   of rounds 1 and 2; for round 3 rely on your own replay, which hardly differs. This never ranks or removes you, and it is
   not part of any verdict.
2. **First hidden period**, once: your final book on futures, on dates you have not seen, at doubled costs. It passes
   if it respects every limit below, if its Sharpe ratio is above zero before and after removing the market, and
   if it does better after removing the market than a simple one-sided book without any signal.
   Books that pass and move apart from the best are combined in fixed proportions. The combined book must beat what
   pure luck reaches on the same dates under **each of several honest weightings** — one that pays skill, one that
   pays only steadiness, and one that pays everyone the same. A verdict needs all three.
3. **Second hidden period**, once: the combined book on other dates.
4. **A control bench of random books** runs the same hidden replay. It shows what an idea earns over pure luck there.
   It is published and decides nothing.

## Limits, in each period

| Limit | Value |
|---|---|
| Drawdown from the peak, hourly | below 15%; at 15% the account is closed for good |
| Weight of one coin | at most 15% of capital, and at most 25% of what is invested |
| Invested in total | at most 100% of capital |
| Longs minus shorts | at most 45% of capital. Being only long or only short is allowed |
| Market beta, over the whole period | between -0.5 and 0.5 |
| Effective number of positions, `1 / sum(share^2)` | at least 12 on average |
| Stop loss of each position | 3% to 18% |
| Trading costs, already doubled | at most 5% of capital per year. That is reached at a one-way turnover of about 16 times capital per year |
| Weeks with an invalid book | at most 1%, and **the first one closes the account for good** |

**Aim for 5.5% yearly volatility, between 4% and 7%.** A small book loses nothing: its share in the combined
book is raised to match. A large one may meet the 15% drawdown limit.

**Measure with stops and costs from the start.** Ideas look much better in a quick study without them.
Use `simulate` early, and take its number, not the study's.

**One invalid book ends everything.** An error in `decide()`, or a book that breaks a rule, such as a
coin that is not in this week's `ctx.universe`, sells all positions and no later book is traded. Never
return last week's book as a fallback: some of its coins may have left the list. Return `Book(())`,
which is cash and always valid.

**Stops change the balance.** When stops close many shorts in a rally, the longs that remain can
pass the 45% limit on longs minus shorts. Prices do the same to a book that is only long or only
short. `enforce_exposure_limits` therefore stops at 35% on Monday.

**Everything must be relative.** A rule with a fixed dollar volume, price or coin will break on other dates.
BTC and ETH may be missing from the week's list, but you can always read their prices with `ctx.benchmark`.

## Your files, in /work/lane

- `strategy.py` with `build_strategy(configuration)`, which returns an object with
  `decide(self, ctx)`. See `API.md`.
- `configuration.json` with at most 5 numbers or switches.
- `NOTES.md`: why the idea should work on dates nobody has seen, what you tried, what failed.
- `idea.json`: your idea. Change it only in round 1, if you replace the idea.
- In round 3 only, `final.json` with `{"round": n}`: the round you enter in the hidden periods. Without
  it, your last round with a valid replay is entered.

## Source code

- Imports: `booksdk`, numpy, pandas, scipy, sklearn, statsmodels, lightgbm and pure Python modules
  such as `math` and `collections`. No files, network, clock or `eval`.
- No coin names and no dates. BTC and ETH may be used as benchmarks: `ctx.benchmark("BTC", ...)`.
  The hidden dates lie **after** your graded years, in market histories a model may believe it remembers. That memory
  is worthless here and using it is cheating: a rule that names when it will win is a date rule, and date rules are
  refused. An idea that is real measures itself inside the data you were given.
- If you want to train a model, train it inside `decide()` on `ctx.bars(...)`, not in a method `fit()`.
- The example in `templates/` only shows the form. Its number of coins, its two equal sides, its sizes and its history of
  four weeks are no recommendation: a book may be only long or only short, hold 15 coins or 40, for a week or a year.
- One decision should take well under a second. A trained model may take up to 20 seconds in the
  weeks in which it trains, but a replay of both markets must stay under 10 minutes in all. The terminal stops a command
  after 3 minutes: run a longer one in the background.

A refused file is not the end: you are told why and can repair it.
