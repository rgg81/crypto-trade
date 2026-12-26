# Top 40 V65: plan

Status: APPROVED by Roberto, 2026-12-25.

## 1. Goal

Find generic models: books that make money after costs in crashes, rallies and flat markets, on
coins and dates they were not built on. Prove it on data nobody has seen.

The edition succeeds if its final book is confirmed on future data. It also succeeds if it shows,
with a fair test on correct data, that no such book was found. It fails if we again cannot tell
those two apart.

**In one paragraph.** Put back the correct coin data, which was lost at V14. Give teams four years
of history that covers every market condition. Test each book once on a two-year holdout, on two
separate groups of coins. Combine the best three that pass into one final book, freeze it, and run it
for six months on data that does not exist yet. That is your holdout and catchup, with the catchup
moved into the future so that it really is the real test.

## 2. What I found, and why it changes the plan

### 2.1 Eighteen editions since V14 did not trade the real top 40

Generation `3766c1c6` holds 80 coins for all of 2021-2026. Many of them were listed in 2025. V14 used
its parent `b5e0ca86`; V16, V27, V36, V49 and V51-V63 used it, and so did the V64 draft. It came from a
one-off fetch of 80 coins in V14 that replaced the full archive build.

**Correction, 2026-12-25:** the paper desks of V17, V18, V20-V23, V26, V29, V30, V35, V37-V39, V41, V43, V46, V48
and V50 do not use it. They read full-universe live stores. V18's store agrees with V13's in all 251 shared
weeks and in every price and volume cell of the 164 coins that were ever members.

| | V13 data (`9b69b2cc`) | `3766c1c6` data |
|---|---|---|
| Coins in the data | 805 | 80 |
| Coins traded each week, 2022 | 40 | 28 |
| Real top-40 coins included, 2022 | all | 18 to 21 |
| Delisting notices / terminations | 302 / 1 | none / 0 |
| LUNA, FTT, MATIC, SAND, APE, GMT | present | absent |

The coins that are left are mostly those that were still big in 2026. That flatters the past:

| Equal-weight return of the universe | Correct data | `3766c1c6` data |
|---|---|---|
| 2022-02 to 2023-06 | -64% | -45% |
| 2023-07 to 2025-06 | **+9%** | **+99%** |
| 2025-07 to 2026-11 | -41% | -24% |

An independent rebuild from the raw 8h files gives the same picture for every weekly start day
(-10% to +6% against +85% to +108% for the middle period).

It also creates signals that are not there. In the visible period, simple 4-week momentum has a
Sharpe of about +0.6 on the `3766c1c6` data and about -0.1 on the correct coins (average over the
seven start days). In later periods the gap depends on the window. So this is a likely cause of
"good in development, dead in holdout", but it is not proven to be the only one.

**Consequence:** results from the editions on this data are not reliable in either direction, including the good
ones (V62 team-05, V63 team-02) and the "zero survivors" conclusion.

### 2.2 V63 rejected its best book using data from before the wall

Team-02 passed every phase gate in the holdout and in the catchup. It was rejected only by
`positive_fold_fraction` and `bear_fold_resilience`. Both read fixed folds between 2022-01 and
2023-04, all before the wall (`src/crypto_trade/tournament/v63/qualification.py:879`, `:949`,
`:964`). Its holdout and catchup reports contain the same five fold results, digit for digit. The
rule was called "fold cadence on sealed replays", but it never read a sealed date.

Three more checks that decide sealed verdicts also read visible dates, fully or partly:
`all_fold_risk_activity_costs`, `crisis_fold_resilience` and `full_account_safety`. The V64 draft
inherits all five.

This does not rescue team-02: its data was wrong too (2.1).

### 2.3 The tests cannot see what we ask them to see

- **Scores do not carry over.** Across 63 books in V57 and V59-V63, the correlation between
  visible and holdout Sharpe within an edition is 0.25. Between holdout and catchup it is 0.11
  (60 books). Those numbers also come from the wrong universe, so they may improve.
- **V63 would reject most good books.** In simulation, a book with a true Sharpe of 1.0 passes
  only its fold, sign and drawdown rules 26% of the time. The real pass rate is lower, because V63
  has more rules than that. "0 of 10" therefore says little about the models.
- **The top holdout score is inflated by luck.** With 12 books of zero skill, the best one still
  shows a two-year Sharpe of about +1.15. In V57 and V59-V63 the winners averaged 0.88 in the holdout
  and 0.28 in the catchup; the other books averaged 0.36. In four of the six editions the winner
  finished 7th or lower in the catchup (V57 8th of 11, V59 7th of 8, V60 8th of 11, V61 10th of 10).
  V62's came 2nd of 11 and V63's 1st of 9. Six editions on the wrong data is thin evidence.
- **Six months cannot prove skill.** A book with zero skill is positive after six months 50% of the
  time; a book with a true Sharpe of 1.0, 76%.

### 2.4 Every past date has already been opened

2021-10 to 2026-11 has been opened by many editions. The teams' language models may also remember
those years from training. Only the future is unseen by everyone.

## 3. Approaches considered

| | Verdict arrives | Main weakness |
|---|---|---|
| A. Forward only, at least 104 weeks (V64 spine) | 2 years after the field (the spine says about 1) | Twelve unscreened books wait two years |
| B. Holdout 2 years + catchup 6 months, both in the past | Days | Both windows are already opened; no real test |
| **C. Holdout 2 years in the past + catchup 6 months in the future** | Screen in days, first real result after 6 months | Full proof still takes 2 years |

**Recommended: C.** It keeps your holdout and catchup.

**It also reverses part of your V64 ruling.** That ruling says already-opened years may never decide
anything about a book. In C they decide which books move on to the catchup. What stays true: no book
is called proven without data from the future.

## 4. Design

### 4.1 Calendar (Mondays, UTC, end date not included)

| Period | Dates | Length | Conditions, by quarter |
|---|---|---|---|
| Warm-up, not scored | 2020-01-01 to 2021-01-18 | 1 year | |
| Visible to teams | 2021-01-18 to 2024-12-16 | 204 weeks | 5 rally, 6 crash, 5 flat |
| Gap | 1 week | | |
| **Holdout** | 2024-12-23 to 2026-12-21 | 104 weeks | 2 rally, 4 crash, 2 flat |
| **Catchup** | first Monday after the freeze, 2026-12-28 at the earliest | 26 weeks, then on to 104 | unknown, which is the point |

- Conditions use the basket of the correct top 40 in 13-week blocks: crash is -15% or worse, rally
  is +20% or better, flat is the rest.
- All dates moved two weeks earlier on 2026-12-25 at Roberto's request, so that the holdout is already
  over and opens as soon as the field ends. Lengths, gap and pass rules are the same. The practice
  holdout and rehearsal ran to 2024-12-30, so they saw the first of the 104 weeks. They changed no rule,
  and none of their numbers reach the teams.
- Scoring starts on 2021-01-18, the first week with 40 coins under the real universe rule.
- V63 showed teams 21 months with one rally quarter. V65 shows four years with five, including the
  2021 bull market.
- The catchup start is never backdated. If the field runs late, the catchup starts later.

### 4.2 Data

1. V13's generation `9b69b2cc` is published unchanged in the shared repository.
2. V65 freezes its own snapshots from V18's live store, which already holds every coin from 2020-01-01: the
   visible one ends 2024-12-30 and the teams' copy of it 2024-12-16. The holdout one is frozen when the
   field ends. No rebuild from archives is needed.
3. For the holdout and later, add a second weekly list with the coins ranked 41 to 80. It uses the
   same rule at double scale (persistence pool of 120 coins instead of 60). This gives
   40 coins in every week from 2022 on, never one of that week's top 40.
4. Mark `3766c1c6` as "survivors only, do not use" in the shared index. Do not delete it: running
   paper desks read it.
5. No new data types. The kit must stop offering open interest.

### 4.3 Field

- 12 teams, all `auto`, the same five families, 3 rounds of 5,400 s, at most 5 parameters. It was
  5 rounds until 2026-12-25. Roberto wants a tournament done in 2-3 days, and new ideas in a new edition
  rather than more rounds of tuning.
- Teams see only the visible period. No number from after 2024-12-16 reaches them.
- After each round a team sees its own top-40 result per condition (crash, rally, flat), next to the
  reference books, so it can fix a weak condition in time.
- Teams are told that exam B exists. They get no coin list, data or feedback for it.
- Books aim for 10% yearly volatility. The round check reports anything outside 8% to 12%.
- No coin names in strategy code, except BTC and ETH as benchmarks. The lane check reports this as
  a repairable error.
- Each team names its final book. If it does not, its last valid round counts.
- Rounds check process and safety only. Visible Sharpe never removes or ranks a team.

### 4.4 Holdout: evaluate the models

Each final book is replayed once at doubled costs, on two exams with the same dates:

- **Exam A:** the top 40.
- **Exam B:** coins ranked 41 to 80. Teams get no feedback on this group. For a simple momentum
  signal the returns of the two groups correlate only 0.17, so exam B adds real evidence.

**Score H** is the average of the two Sharpe ratios. A book advances if:

1. H is above 0;
2. it is safe in exam A: valid replay, drawdown below 15% (where the engine halts the account), and
   the V63 limits on turnover, cost, exposure and concentration (`safety` in `design.json`);
3. in exam A it loses no more than 7.5% in total in any one condition (all crash weeks, all rally
   weeks, all flat weeks). The top-40 basket sets the conditions. Returns are first scaled to 10%
   yearly volatility, using the book's volatility in the visible period.

| True Sharpe | -0.5 | 0 | 0.5 | 1.0 | 1.5 |
|---|---|---|---|---|---|
| Chance to advance (`tools/v65_pass_rates.py`, 4,000 books each) | 10% | 32% | 61% | 81% | 92% |

The screen is loose on purpose. It should not kill good books; the catchup catches the lucky ones.
As you ruled earlier, you see **every** book with a positive holdout Sharpe, including those a rule
excluded, with the reason.

**Two controls run through the same exams, in the same single opening, and can never win:**

- **Reference books, no AI:** cash, equal-weight long, momentum, trend, funding carry, and an equal
  mix of the last three. If the field does not beat the mix, the tournament adds nothing.
- **40 random books** with turnover and size like the teams'. The share that advances is our
  measured false-pass rate.

### 4.5 Catchup: the real test

- **One final book:** an equal-risk combination of the three books with the highest H among those
  that advanced. Simulated true Sharpe of the final book, averaged over 15 mixes of skill and
  correlation: best one 0.69, best three 0.80, all that advanced 0.69. The single best is slightly
  ahead only when books are highly correlated (0.5). Combining all lets weak books dilute good ones.
- It trades the top 40 only. Weights come from each member's visible-period volatility. It has no
  extra drawdown rule on top, because that would be one more untested part.
- It is judged at doubled costs.
- One or two books advance: they form the final book. None: the edition ends without a winner and
  says so.
- The final book is frozen by hash before the first catchup hour. Each member also runs as its own
  desk, for information only. So do the other teams' books and the references.
- How it runs (`tools/v65_paper.py`, fixed 2026-12-25, before any holdout result): each member trades its
  own share of the money, and shares are never moved between members. All accounts start fresh.
- A book is decided on data up to Monday 00:00 UTC and trades at 03:00. The desk reads V18's live store, which
  has the week's coin list at about 02:13, and writes each decision down before the trade. Every
  run replays the whole catchup and must make every earlier decision again. **V18's timer
  `top40v18-paper-team06.timer` must keep running.**

| When | Decision, fixed now |
|---|---|
| Any time | A 15% drawdown halts the account: failed. |
| Week 26 | Sharpe of -1.0 or worse: failed. Otherwise "provisional", and it keeps running. |
| Week 52 | Report only. |
| Week 104 | "Confirmed" if the Sharpe is above zero with 95% one-sided confidence (about 1.16 or more). |

| True Sharpe of the final book | 0 | 0.5 | 1.0 | 1.5 | 2.0 |
|---|---|---|---|---|---|
| Still running after week 26 | 75% | 85% | 92% | 96% | 98% |
| Confirmed at week 104 | 5% | 17% | 40% | 68% | 88% |

The simulation leaves out the 15% drawdown stop.

If live and replay ever differ, that is our bug. We fix it and replay the same frozen book from the
first catchup hour. It never counts against the book.

"Provisional" is not proof. Everything stays on paper; real money is only ever your decision.

### 4.6 What goes away

- Visible-period folds in any sealed verdict. New law: **a sealed verdict reads sealed dates only.**
- The sign test, rally capture and signal certification as gates. They remain in the report.
- Certification as an entry condition for the combined book. No book met it in V62 or V63, so no
  combined book was formed.

This does change the goalposts, so it needs your explicit approval. The reasons are 2.2 and the
simulated pass rates, not the wish to save a past book. No earlier book is promoted by it.

### 4.7 What stays

The wall, the one-time opening of sealed data, doubled costs, the self-test honesty check, the
all-`auto` roster, the engine, the kit audit, and paper desks with replay parity.

## 5. Work plan

| # | Step | Done when |
|---|---|---|
| 0 | V64 is its own edition, run by the other session | Decided 2026-12-25. See "Running beside V64" below |
| 1a | **Publish the correct data.** V13's generation, unchanged | **Done 2026-12-25** |
| 1b | **Current snapshot** (`a51f2dae`), **live store**, V65's visible snapshot (`e39b36aa`), old one marked | **Done 2026-12-25**, see `DATA-PLAN.md` and `DESK-DATA-HANDOVER.md` |
| 1c | **Ranks 41-80** (`v65/exam_b.py`; practice store `6be11eda`) | **Done 2026-12-25**: 40 coins in all 102 holdout weeks so far, none in the top 40 |
| 2a | **Verdict code** (`v65/verdict.py`): screen, best three, catchup | **Done 2026-12-25**: refuses any date outside the holdout; pass rates as approved |
| 2b | **Rules frozen** (`design.json`, `v65/exam.py`, `FROZEN.json`) | **Done 2026-12-25**: good sealed results pass whatever the visible ones, and the opposite fails; pass rates stored; the holdout refuses to run if a frozen file changed |
| 3 | **Controls.** Six reference books and 40 random books (`controls/strategy.py`, `tools/v65_controls.py`) | **Done 2026-12-25**, see `RESULTS.md`: 12 of 40 random books advance (30%, simulated 32%); funding carry is the reference to beat |
| 4 | **Rehearsal.** The 24 last books of V62 and V63 on the correct data (`tools/v65_rehearsal.py`) | **Done 2026-12-25**, see `RESULTS.md`: 82 delistings, no engine error; 7 of 24 advance, no more than random books |
| 5 | **Kit, runner, feedback, holdout tool.** New rules text, no open interest, coin-name check, simulator that matches the engine, jail without network | **Done 2026-12-25**: leak tests pass; two trials with five teams went through the real field path, and their books are thrown away |
| 6 | **Field.** 12 teams x 3 rounds (`tools/run_v65_field.py`, log in `state/top40v65/field.log`) | **Done 2026-12-26 08:25 UTC**, see `RESULTS.md`: 36 of 36 rounds valid, in under 11 hours |
| 7 | **Holdout.** Freeze, open once, build the final book | **Done 2026-12-26**, see `RESULTS.md`: team-11 and team-06 advance and form the final book; 2 of 40 random books advance |
| 8 | **Catchup.** Final book, all teams' books and references on paper (`tools/v65_paper.py`, timer in `desk/`) | **Switched on 2026-12-26**, starts Monday 2026-12-28 (`catchup.json`). Last Monday repeated on live data: 18 books decided in 61 s, and the replay made the same decisions. Done when the first live cycle matches its replay |

Order matters. Step 2 is frozen before step 4, so old results cannot influence the rules. Nothing
after 2024-12-30 is replayed before step 7.

**V65 is not a full copy of V63.** V63's rounds and holdout used different grading code. In V65 one
function, `exam`, grades rounds, controls and holdout, so it has run 36 times before the holdout
opens. V65 imports the V63 parts it uses unchanged and copies a file only when it changes it. The
calibration and feasibility certificates are dropped: they certified V63's rules.

**Running beside V64.** V64 belongs to the other session (Roberto, 2026-12-25). V65 does not touch
its worktree or reuse its uncommitted work.

- V65 publishes the correct data once (step 1a). V64 can point to it; nobody publishes it twice.
- V64 can fix its verdict checks (2.2) now. It should not start its rounds until step 1a is done, its
  design points to `a51f2dae` (V13's data through 2026-12-21), and its calibration, kit and release are rebuilt on it.
- V65 reads no V64 sealed result before its own books are frozen (step 7), and shows none to teams.
- The two-CPU limit covers both editions together, so heavy jobs take turns.

**Checks before the freeze**

- Time and memory for one round's grading: measured 2026-12-25 with the starter book, 34 seconds
  and 1.9 GB for all visible weeks.
- At most two CPUs for heavy work.

## 6. Limits, stated plainly

- The holdout is a screen, not proof. We and the language models have seen those years.
- Full proof takes two years. No design gets around that: confirming a true Sharpe of 1.0 with 80%
  certainty takes about six years for a single book.
- Correct data may make results look worse. Losing false signals is progress.
- The pass rates come from simple simulations (fat tails, no volatility clusters).
  The random books in 4.4 are the check on real data.

## 7. Decisions for Roberto

1. **V64 and V65 run in parallel, V64 with the other session.** Decided 2026-12-25.
2. **The past holdout filters, the future catchup is the real test.** Approved 2026-12-25.
3. **The pass rules of 4.4 to 4.6, with the best three as the final book.** Approved 2026-12-25.

Taken from your earlier rulings, tell me if they changed: no new data types, all-`auto` teams, you
see every positive holdout book, no team is cut for our own mistakes.
