# Top 40 V67: "All Weather"

**Status: approved by Roberto on 2026-12-28 ("yes go ahead, approved"); running.**

**Goal:** general models that earn money in crash, rally and flat markets, proven on dates that no team has seen.

Roberto's rulings for this edition: "I prefer to have a proper holdout then hidding half of the coins", "I want 2 years
holdout and 6 months catch up", and yes to a catchup on past data, July to December 2026 (all 2026-12-28).

## 1. What is new

| | This edition |
|---|---|
| **Data** | Teams get all coins and both markets: spot 2018–2020 and futures 2020–2024. About 23 quarters of history, with the long crash of 2018 |
| **Test** | Two hidden periods in time, for all coins: two years pick the models, six months test the result |
| **Score** | A book is worth what it earns in its **worst** type of market, not on average |
| **Ideas** | The teams invent their own ideas. The organizer hands out none |
| **Process** | Teams are blind from the first minute, and a separate AI checks that before the start |

## 2. Data

| Part | Period | Who sees it |
|---|---|---|
| **Teams: spot** | Prices from autumn 2017, graded 2018-05-07 to 2020-06-28 | Teams |
| **Teams: futures** | Prices from 2020, graded 2021-01-18 to 2024-06-23 | Teams |
| **Holdout** | Futures, 2024-07-01 to 2026-06-28 | Nobody until all 12 books are fixed |
| **Catchup** | Futures, 2026-06-29 to 2026-12-27 | Nobody until the final book is fixed |

- Every week has its own list of the 40 most traded coins, with coins that later vanished.
- The first graded futures week is the first one with 40 coins. The half year before it is history only.
- One free week lies between the teams' data and the holdout, so that no weekly return touches both.
- **Types of market** (91 days; crash: the average coin loses 15% or more; rally: it gains 20% or more):
  the teams see 10 crash, 5 rally and 8 flat quarters (counted with all coins). The holdout has 3 crash, 1 rally and
  4 flat, the catchup 1 rally and 1 crash (counted on two thirds of the coins before the start).
- An hour that is missing on the whole exchange no longer empties a week's list.
- Costs are twice today's futures costs, in every part.

## 3. Field

12 `auto` teams, 3 rounds of 90 minutes, at most 5 parameters, no internet, no other files.

1. **Idea draft.** The teams go one after another, in a random order. Each names one idea in a few lines: what it
   measures, why people keep paying for it, and what result would kill it. It sees the earlier teams' ideas and
   must choose another one.
2. **Round 1** begins with a direct measurement of the idea, before any book: is the effect there in most years, in
   both markets and in all three types of market? A team may replace its idea once, in this round only.
3. **Overlap.** After rounds 1 and 2 each team reads its highest correlation with another book. Above 0.5, the team
   that chose later must move away. This needs nobody's judgement.
4. **After round 3** each team names the round it enters. All 12 books are committed before the holdout opens.

**The score.** A team's returns are measured after removing the average of the 40 coins, so that holding coins, or
being short all the time, earns nothing. The score is the **lowest** of three such Sharpes: crash, rally and flat quarters, spot
and futures together. Every team sees the same score from the first round to the last. It guides the teams and
decides nothing.

## 4. How it is decided

**The holdout picks.** All 12 books run once. A book joins the final book if it

1. keeps every limit (drawdown below 15%, no single coin above 15%, and the others in the rules),
2. has a Sharpe above zero, and
3. has a Sharpe above zero after removing the market, and above that of a book that is always short.

All that pass join. A better book gets a larger share of the risk. In a simulation this was about as good as taking
the best three, and better than equal shares or the best one alone. The final book is then committed.

**The catchup is the real test.** The final book runs once:

| Verdict | Rule |
|---|---|
| **Proven** | It makes money in the catchup; holdout and catchup together beat 95% of tournaments without skill; drawdown below 15%; and no loss above 7.5% in all crash, all rally or all flat quarters together (at 10% volatility) |
| **Positive** | It makes money in the catchup, but misses something above |
| **Failed** | It makes no money in the catchup, or no book passed the holdout: the edition ends without a final book |

**Tournaments without skill** show what luck alone gives. The 12 teams' own results get their average set to zero, and
1,000 make-believe tournaments with reshuffled months go through the same rules. 20 random books also run through both periods, for
information.

After the verdict, every single book also runs in the catchup, for information. Roberto sees every result, with every positive
Sharpe and the reasons for and against it, and decides what goes on paper.

**How often the verdict falls** (`tools/v67_pass_rates.py`, with the real code):

| If in truth... | Proven | Positive | Failed |
|---|---|---|---|
| no team has skill | 6% | 42% | 52% |
| 3 of 12 teams have a Sharpe of 0.7 | 17% | 46% | 37% |
| 3 of 12 teams have 1.0 | 36% | 42% | 22% |
| 6 of 12 teams have 0.7 | 35% | 42% | 23% |

So "proven" can be trusted, "positive" only earns a place on paper, and **a good edition still fails one time in
four, because six months are short.** No rule can repair that.

## 5. What this test cannot show

- **The organizer is not blind.** I have seen how several kinds of models did from 2024 to 2026. So I give no ideas and no hints,
  the example in the kit has a signal without meaning, and all rules are frozen before the first team starts.
- **The AI behind the teams may remember parts of 2024 to 2026.** Coin names and dates are forbidden in the code. The
  catchup is the most recent period and so the least likely to be remembered.
- **The average coin lost about 73% in the holdout.** There is only one rally quarter in it, and one in the catchup.
- **Spot had no funding, and shorting was hard.** The teams' years 2018–2020 show whether an idea works, not what it would have earned.

## 6. Process

1. **Blind from the first minute.** Teams learn nothing about earlier editions, not even from a folder, package or process
   name. All of those get neutral names. A fresh AI session reads everything a team can see and reports every
   hint about earlier editions or about the hidden dates. The field starts only when it finds none.
2. **Hidden data stays outside** the teams' closed environment. The test program refuses to run while anything is uncommitted.
3. **The same time for every team.** A stopped round goes on with the time it had left.
4. **Memory:** 2 GB for a team's program, 7 GB in all; grading waits until 8 GB are free. CPUs 0 and 19 only.
5. **Nothing runs on Mondays 01:00–03:15 UTC**, when the paper desks trade.
6. **No rule changes** after the freeze, except at Roberto's request, and then in the open.
7. Everything is committed locally. Nothing is pushed.

## 7. Steps

| # | Step | Done when | Time |
|---|---|---|---|
| 1 | Approval of this plan | Roberto says yes | |
| 2 | New worktree and branch `quant-portfolio-blind-top40-v67`. Data: teams' spot and futures, holdout, catchup | The teams' copy ends 2024-06-23, each part has 40 coins every graded week, and the types of market are counted again | 1–2 h |
| 3 | Rules in code (score, joining, verdict, tournaments without skill), then frozen | Tests pass, and the odds above come out again with the real code | 1 h |
| 4 | Kit with neutral names, blind check, idea draft, one short trial with two teams | The blind check finds nothing; both trial books are graded in both markets | 2 h |
| 5 | Field: 36 rounds, four at a time | 12 books fixed and committed | about 15 h |
| 6 | Holdout: 12 teams, 40 random books and a few simple ones; the final book is committed; then the catchup | The verdict is written | about 2 h |
| 7 | Report with every result | Roberto has it | |
| 8 | Paper desk, once a week, if Roberto wants it | | |

About one day of computer time in all, two with stops. Step 5 takes the time that the last field took for as many rounds.

**What is reused:** the engine, the closed environment, the spot archive, the test program and the weekly paper desk. New code: the
two-market score, the idea draft, the overlap check, the time split and the make-believe tournaments.

## 8. Risks

- **Memory.** Other research on this computer used 24 GB on the night of 27 December and stopped the desks and this field.
  The field survives such a stop, but loses time. V64 still has no memory limit.
- **Disk.** 54 GB are free. This edition needs about 15 GB and gives 9 GB back afterwards.
- **Twelve teams with the same AI may think alike.** The draft and the overlap check are there for that.

## 9. Considered and left out

- **Data from outside crypto** (S&P 500, VIX, dollar). It can be had, but the engine that all paper desks share would have to change.
- **More rounds or teams.** Roberto prefers new ideas and new editions over more tuning.
- **Hidden coins.** They move with the visible ones (0.97) and were a weak test.

## 10. Changed in step 3, before the freeze

Random books pick unrelated coins, yet their results correlate at 0.6. The cause is the stop loss: on violent days it closes
the losing side of every book, so all books then move alike. Two rules follow from that:

1. **Overlap** is measured after removing this shared part. Otherwise different ideas would count as copies.
2. **The line of luck** comes from the 12 teams' own books, not from random books. Random books move together more than
   the teams' will, and would have made "proven" too easy.

Random books lose on the teams' years (Sharpe -0.6 on spot, -0.3 on futures), so stops alone earn nothing.
