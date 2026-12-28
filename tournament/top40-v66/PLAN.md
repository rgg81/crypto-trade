# Top 40 V66: "Time Machine"

Approved by Roberto on 2026-12-26: "yes go ahead with V66", including spot data and bets on market
direction. V65's rules hold unless this file changes them.

## Why

- V65's 12 teams were largely one bet: one driver explains about half of their holdout returns.
  All 12 together scored -0.07 on the top 40 and -0.31 on the next 40.
- V65's holdout is opened, so it cannot test anything again. It becomes training data.
- V65 needs two years of paper trading for proof. V66 looks for proof in a market that no edition and no
  team here has used: Binance spot before futures data starts.

## Data

| Part | What | Who sees it |
|---|---|---|
| **Visible** | Futures 2020-07-06 to 2026-12-20, two thirds of all coins, graded from 2021-01-18 | Teams |
| **Hidden coins** | The other third of all coins, 2022-04-04 to 2026-12-20 | Nobody until the field ends |
| **Hidden era** | Spot, spring 2018 to 2020-06-28, top 40 and next 40 | Nobody until the final book is fixed |
| **Catchup** | Live, all coins, from the first Monday after the result | Nobody |

- **Coins are split by a formula, not by rank.** The plan Roberto saw said "coins ranked 81 to 160". The
  teams' copy holds full price histories, and many of those coins were in the top 40 in other weeks,
  so teams could have seen them. Instead a coin is hidden if `sha256("top40-v66:" + ticker) % 3 == 0`.
  The formula was written down once and not tried in other versions. BTC and ETH are visible.
- Each part has its own weekly list of 40 by V65's rule, ranked among its own coins. The visible list
  has 26 coins in January 2021 and 40 from April 2021. The hidden list has 40 from April 2022.
- Teams' data starts on 2020-07-06, after the hidden era ends. They are told that one hidden test has
  no funding payments, not which years it covers.
- **Spot prices.** Most coins traded against Bitcoin then. A price in dollars is the USDT pair once that
  pair is 30 days old, before that the Bitcoin pair times the price of Bitcoin. Volumes of both pairs are
  added. Coins that vanished are included and closed at the worst price of their last 7 days.
- A coin priced below 100 satoshi without a USDT pair is left out of that week's list: there, one price
  step is more than 1% and looks like profit for a model that buys dips.
- Six coins have a single stray hour of volume a week or more after they stopped trading. That hour is
  dropped, so that a position closes when trading really stopped.

## Field

12 `auto` teams, 3 rounds of 90 minutes, at most 5 parameters, V65's jail, engine and doubled costs.

**One idea per team.** Nobody else has it, and the team must stay with it:

| Team | Idea |
|---|---|
| 01 | Market direction by trend: be long or short the whole market |
| 02 | Market direction by crowd behaviour: breadth, buying pressure, how much coins move together |
| 03 | Coin age: how coins behave after listing and as they get old |
| 04 | Aftermath of forced selling and buying: long wicks with extreme volume |
| 05 | Late followers: coins that react to Bitcoin, Ether or leading coins with a delay |
| 06 | Clock patterns: hours and weekdays at which a coin is bought or sold |
| 07 | Lottery coins: extreme past jumps and high risk are overpaid, calm coins underpaid |
| 08 | Attention: unusual volume, and what follows when it comes with or without a price move |
| 09 | Close relatives: groups of coins that move together, and the return after one drifts away |
| 10 | Trapped holders: today's price against the prices at which past buyers bought |
| 11 | One machine-learning model over many features, trained only on the past inside `decide()` |
| 12 | Free choice: an idea that is on nobody else's list |

- **Holding coins earns nothing.** Teams are scored on what is left after removing the average of the 40
  coins from their returns. Teams get that series for the visible years, and the local simulator shows
  the same **unique Sharpe**.
- **Changed on 2026-12-27, 21:15 UTC, at Roberto's request:** "Every tournament version should forget
  about the previous one." Until then V65's final book was removed as well, and it was to run in both
  hidden tests for comparison. No hidden test had run yet. Teams 01–08 had finished under the old score
  and teams 09–12 had not; every finished round was measured again from its stored daily returns.
- **Teams are blind to earlier editions** (Roberto, 2026-12-27). Until 21:15 UTC they were not fully: every
  team had read that an earlier tournament ended with a trend book, and had that book's daily returns
  on the visible coins and years. They never had its code, any other result of it, or anything about
  the hidden tests.
- Bets on market direction are allowed: the limit on longs minus shorts as a share of what is
  invested is gone. The limits of 45% of capital and a market beta of 0.5 stay. The kit's helper stops
  at 35%, so that price moves do not carry a one-sided book over the limit.
- A single book may have a weak market condition. The final book may not.
- **Teams aim for 5.5% volatility, not V65's 10%.** The hidden coins cover 4.7 years. At 10% a book with a
  true Sharpe of 0.5 breaks the 15% drawdown limit 58% of the time, at 5.5% about one time in ten. The
  final book's shares correct for volatility, so a small book loses nothing.

## How it is decided

**1. Hidden coins choose the team.** Every book runs once. A book joins the final book if it is safe
(V65's limits), its Sharpe is above zero and its unique Sharpe is above zero. All that pass join.
A member's share of risk is proportional to its unique Sharpe; its volatility comes from the visible
years. In a simulation this was as good as or better than taking the best 1, 3, 4, 5 or 6
(`tools/v66_pass_rates.py`).

**2. The hidden era tests the final book.** One book, one try, half of the money on the top 40 and half
on the next 40:

| Verdict | Rule |
|---|---|
| **Proven there** | Sharpe above zero with 95% one-sided confidence, drawdown below 15%, and no loss above 7.5% in all crash, all rally or all flat quarters together, at 10% volatility |
| **Positive** | Sharpe above zero, but not all of the above |
| **Failed** | Sharpe zero or below: the edition ends without a final book |

40 random books and a few simple ones run through the same test for comparison. The other teams' books
run there only for information, after the verdict is written.

How often this verdict falls, for a final book of known skill (simulated with the real code):

| True Sharpe | Proven there | Positive | Failed |
|---|---|---|---|
| 0 | 5% | 45% | 50% |
| 0.5 | 20% | 60% | 20% |
| 1.0 | 50% | 45% | 5% |
| 1.5 | 79% | 20% | 1% |

**3. Catchup.** A book that is proven there or positive goes on paper, by V65's catchup rules.

Roberto sees every result, whatever the verdict.

## What the hidden era cannot show

- Spot had no funding payments and shorting was hard. It tests whether an idea works, not what it would
  have earned. Costs are today's doubled futures costs, because that is where it would trade.
- Everybody knows roughly what Bitcoin did in those years, the AI behind the teams too. Coin names and
  dates are forbidden in the code, and teams are not told that this era is used.
- The account is small enough there that the volume limit does not bind.

## Steps

| # | Step | Status |
|---|---|---|
| 1 | Plan and rules | Written 2026-12-27 |
| 2 | Data: spot archive, stores (`tools/v66_build_data.py`), the teams' copy | Done |
| 3 | Rules in code, frozen before any hidden result (`FROZEN.json`) | Done |
| 4 | Kit with the unique Sharpe, twelve ideas, field runner; one short trial | Done. The trial (2 teams, 2 rounds) changed the volatility target above. It also led to a test of the 18% stop limit on visible data: a wider one helped nothing consistently, so it stays |
| 5 | Field: 36 rounds (`tools/run_v66_field.py`) | Started 2026-12-27; stopped 13:26 UTC because the computer ran short of memory (other programs), resumed the same hour. Teams 01–04 began their open round again and kept their files, so they had 15–67 extra minutes. Stopped again 16:42, resumed 16:51: from here a stopped round goes on with the time it had left, a team program gets 2 GB, and grading waits until 8 GB are free. Stopped a third time 22:48, resumed 23:07 (other programs again); teams 10, 11 and 12 go on with the time they had left. **Done 2026-12-28 01:04 UTC**: 36 rounds, 12 books fixed in `entries/` |
| 6 | Hidden coins, final book fixed and committed, then the hidden era once (`tools/v66_tests.py`) | **Done 2026-12-28**: positive, not proven; see `RESULTS.md` |
| 7 | Catchup desk (`tools/v66_paper.py`, `desk/`) | **Built 2026-12-28.** Roberto: "go for the paper trading team 01 and 02", so these two instead of the final book, half of the money each. Chosen after the tests, so this is their first fair test together and not V66's verdict. Mondays 04:30 UTC, after the other desks; first week 2027-01-04 |

CPUs 0 and 19 only. A paper desk uses CPU 19 for about two minutes a day and must not be disturbed.

## For the next edition

Found while running this one. Roberto, 2026-12-27: the next edition is strict about these.

1. **Blind from the first minute.** No earlier edition in rules, prompts, feedback or data, nor in a
   name that a team can see: the Python folder and the paths in the jail's process list still say V65.
   `test_teams_hear_nothing_about_earlier_editions` must pass before the trial, and must cover names too.
2. **The score stands on its own** and is the same for every team from the first round to the last.
3. **The same time for every team.** A stopped round goes on with the time it had left, from the start.
4. **Memory limits from the start**, in the trial too: 2 GB a team program, 7 GB in all, and grading (5 GB)
   waits for free memory.
5. **Nothing of ours runs on Mondays 01:00–03:15 UTC**, when the paper desks trade (asked by the
   session that keeps the desks, 2026-12-28).
6. **An hour without bars on the whole exchange must not empty a week's list.** It did for the week of
   2020-02-10 in the hidden era.
7. **A proper holdout in time, not hidden coins.** Roberto, 2026-12-28: "I prefer to have a proper holdout
   then hidding half of the coins." Teams get every coin, but nothing from the holdout period. Hidden coins
   were a weak test for bets on the whole market: their market moved with the visible one (daily
   correlation 0.97), so teams 01 and 02 had practically seen those years.
   Decided the same day: "I want 2 years holdout and 6 months catch up."
   Proposed dates, to be confirmed: teams see spring 2018 to 2024-06-23 (2018 to mid 2020 is opened now, so
   it becomes training data), holdout 2024-07-01 to 2026-06-28, catchup 2026-06-29 to 2026-12-27, also hidden and
   opened after the holdout. Paper trading follows. The holdout then has 3 crash, 1 rally and 4 flat quarters,
   the catchup 1 rally and 1 crash. The average coin lost 73% in the holdout, so always being short is a book to beat.
