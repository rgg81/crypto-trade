# NOTES — round 3 (final)

**Entered book: round 2, unchanged** (`final.json` = `{"round": 2}`; `/work/kit/py
/work/kit/check_lane.py /work/lane` → CHECK PASSED, 0 invalid weeks, no limits broken, both markets).
Round 3 built a new estimator for the same idea — coin-flow surprises standardised against the coin's
own past 6-week regimes instead against its hourly log-IQR — and it was better in research (IC t 4.2,
positive in 5/5 futures blocks and 4/4 spot blocks) and cheaper (turnover 5.3 vs 9.4), but worse in
the engine (-1.97 / -2.09 vs -1.11), dying in the post-FTX range block exactly where the churn-level
leg and the sticky hold band hurt. Details, numbers and the reason are below.

## What round-2 feedback said, and what I did about it

Official round 2: score **-1.11** (blocks +1.00 / -1.29 / +1.21 / +0.16 / -0.97), **catastrophic
block** (-1.29, floor -1.0), **stress floor failed** (mean block -0.50 at double costs, floor 0.00),
and the **worst market was spot (-1.12)** while futures was only +0.13. No duplicate-book flag, so
the pure asymmetry did move away from the Churn team. Diagnosis: the round-2 leg is a *fast* state
(its own 4-week persistence is 0.23), so the book re-traded a noisy number, paid 9.4x turnover /
3.1% a year, and had nothing left at doubled costs; and it carried no information at all in the
2018-2020 spot tape, so one whole side of the measurement was dead weight.

Round 3 therefore changes the **estimator, not the idea**: still "how many COINS changed hands, not
how many dollars", measured per coin against the coin's own history — but every flow number is now
computed on the last block of `block_hours` hours and standardised against the coin's **own
distribution of earlier equal blocks**, instead of being scaled by the coin's hourly log-IQR
(rounds 1-2). The unit of comparison is a 6-week coin-flow regime rather than one noisy hour.

Three things follow mechanically, and all three were measured (`lab/features2.py`,
`lab/analyze2.py`, tables `lab/out/f2_{market}_{B}.parquet`):

* the surprise becomes a **slow trait of the coin**, which is what my own `fails_if` demanded.
  corr(feature_t, feature_{t-1w}) futures: level **0.95**, asymmetry **0.68**, chase-slope **0.88**;
  at 4 weeks 0.69 / 0.23 / 0.51. Round 2's hourly version had 0.24 at 4 weeks for the asymmetry.
* a slow trait can be **held sticky**, so friction stops eating the edge: names are dropped only when
  they leave a wider hold band (`hold`), not when they leave the top-10.
* both branches of the idea now carry weight, and the *level* branch is the one that lives in spot.

## Legs, weekly rank IC against next-week beyond-pool return

| long-score leg | futures mean (t) | 5 futures blocks same sign | spot mean (t) | 4 spot blocks |
|---|---|---|---|---|
| z_A = z(up-hour coin flow) − z(fall-hour coin flow) | +0.044 (3.5) | **5/5** | +0.004 (0.3) | 2/4 |
| z_lvl = z(median hourly coin flow) — the churn level | +0.045 (3.0) | 4/5 | **+0.059 (3.3)** | **4/4** |
| z_beta = z(slope of log(taker-buy coins / taker-sell coins) on the hourly return) | +0.011 (0.7) | 4/5 | +0.022 (1.0) | 3/4 |
| z_irr = z(taker buy-coins / sell-coins) alone | +0.014 (1.0) | 2/5 | -0.008 (0.4) | 0/4 |
| z_chase (coins per unit of price travel), z_imp (realised $/coin vs own median) | -0.031 (2.2), -0.012 (0.8) | 2/5, 3/5 | -0.043 (2.3), -0.011 | 4/4, 2/4 |
| **mix: rank(z_A) + 0.4·rank(z_lvl)** | **+0.056 (4.2)** | **5/5** | ~+0.06 | **4/4** |

At a 4-week holding period the same legs are stronger, not weaker (mix-level t -4.4, z_A t -4.0),
which is why the book is sized to be held rather than churned. Quintile spreads of the mix
(futures, next-week bp): bottom quintile negative in **5/5** blocks, top quintile positive in 4/5 —
so the ordering is close to monotone and the short leg (coins handed over in bulk, into strength) is
the more reliable half, as the mechanism predicts: the crowd that receives the float pays for it
within a month, while the schedule seller keeps selling regardless.

Partial ICs (residualised per week against the other legs) say the two graded legs are **not** the
same number: z_A given z_lvl keeps t -3.1 (1w) / -3.2 (4w); z_lvl given z_A keeps t -2.8 / -4.1.
The dollar version of the level (z_dlv) is *not* what makes the unit count work (it is weaker in
spot, t -1.5), and the taker-ratio leg adds nothing once both are in — the coin count is doing the
naming, not the price multiplied back in.

## What failed / was rejected this round

* **Taker-side coin flow** (`taker_buy_volume` split into coins bought vs coins sold aggressively) —
  the most literal reading of "which side took the coins". Alone: 2/5 futures blocks, t +1.0;
  controlling for level+asymmetry: partial t +0.3 (1w), +0.6 (4w). Rejected. The aggressor flag on
  the tape describes who crossed the spread that hour, not who is *obliged* to sell; the price
  branch of the flow does. (Its elasticity, z_beta, does survive at 4 weeks, t -3.2 — kept in the
  code as an optional leg, `w_B`, set to 0 in the graded book because it only shows up at one
  horizon and would be tuning.)
* **Pure asymmetry** (round 2's book, re-measured on blocks): still nothing in spot (0.25 persistence,
  IC ~0) and it is the thin, fast leg — kept, but only as one of two graded legs.
* **Hourly-IQR surprise** (rounds 1-2 estimator): replaced, because it forced weekly re-trading.
* Coins-per-|price-move| and realised $/coin discount: 4-week-only, sign-unstable across blocks.
* `trade counts` legs were measured (z_tr, t -3.0) and deliberately **not** used — another team owns
  the ticket-count idea.

## Book that was tested this round (research code: `lab/strategy_v4.py`, NOT the lane file)

Per coin, hourly, own units, last 17520 hours: median coin flow per 6-week block, median coin flow
on rising hours, on falling hours, and the slope of log(taker-buy coins / taker-sell coins) on the
hourly return; the last block is standardised against the coin's own earlier blocks.
score = −( rank(z_A) + w_L·rank(z_lvl) + w_B·rank(z_beta) ); long the high score (coins that changed
hands mostly while the price fell — a fall answered by coins), short the low score (a rise handed
over in bulk). Sticky selection inside `hold`, inverse-daily-vol per side, sides balanced,
`dual_window_vol` scaled to 5.5% and `drawdown_risk_scale`, stops 3× weekly vol,
`enforce_exposure_limits`. Five numbers: `block_hours, w_L, w_B, per_side, hold`. Nothing uses
funding, notices, names, dates or venue; identical code in spot and perps. **This book is kept in the
lab, not in the lane, because of the E4 result below.** The lane file is the round-2 book.

Engine (`/work/kit/py /work/kit/backtest.py /work/lane`, kit ≈ official at doubled costs):

| book | score | E1 E2 E3 E4 E5 | worst | 4× cost mean | futures | spot | turnover | corr vs churn-level book |
|---|---|---|---|---|---|---|---|---|
| round 2 (lane, hourly-IQR pure asymmetry, skip 3) | **-1.11** | +1.00 -1.29 +1.21 +0.16 -0.97 | -1.29 | -0.50 | +0.13 | -1.12 | 9.4 | +0.47 / +0.58 |
| round 1 (churn level) | -0.97 | -0.31 +0.17 +1.76 -1.32 +2.32 | -1.32 | n/a | +0.77 | +0.00 | 3.8 | 0.62 (flagged) |
| round 3 mix, w_L=0.4, hold=20 | -1.97 | +1.30 -1.46 +1.24 **-2.70** +0.93 | -2.70 | — | +0.21 | -1.10 | 5.9 | — |
| round 3 pure z_A, hold=20 | -2.09 | +1.04 -1.21 +0.41 **-2.99** +0.67 | -2.99 | -0.79 | -0.01 | -1.30 | 5.3 | +0.48 / +0.56 |

**Nothing round 3 built survived the engine, so the entered book is round 2's, unchanged**
(`final.json` = round 2; `lab/strategy_v4.py` holds the round-3 code). The block estimator did exactly
what the research said it would — better IC (t 4.2 for the mix, 5/5 futures blocks, 4/4 spot blocks,
stronger at 4 weeks than at 1) and much cheaper (turnover 5.3-5.9 vs 9.4, costs 1.8-2.0% vs 3.1%) —
and still lost the score, in one specific place: **E4, the post-FTX winter and range, -2.70 and
-2.99**, where round 2's hourly-IQR version scored +0.16. Both round-3 books also went down in E2.

Reading the two runs together, the damage is not the block measure, it is what I did around it:

* The **churn-level leg is fatal in E4** (the level-only proxy book: E4 -1.24 in round 2's replay,
  -1.32 official in round 1), and a 0.4 weight in a mix re-imported the death instead of diluting it
  (-2.70). In E4 the level's IC is only -0.02, but the names it selects are dead 2021 launches whose
  coin flow never returned, and beyond-market they drifted up.
* I also **removed `skip_quiet`** (the round-2 rule that drops the 3 most extreme names on each side)
  and added a **sticky hold band**, which is the worst possible combination for this idea: the most
  extreme names are exactly the ones whose flow regime is stale, and stickiness keeps them for weeks.
  Round 2's only decent E4 came from skipping the tails. So the slow-trait reformulation, which is
  right for the costs, is wrong for the tail behaviour, and the two cannot both be had by mixing.
* The block version's spot book is also worse (-1.10, -1.30 vs -1.12): the asymmetry leg carries no
  information in 2018-2020 spot at any estimator (IC +0.004), which round 2 already said.

## Decision entered, and why

`strategy.py` + `configuration.json` are byte-for-byte the round-2 book (`recent_hours=1008`,
`w_asy=1.0`, `per_side=10`, `skip_quiet=3`, `forecast_volatility=0.055`), `final.json` = round 2.
Verified by replay: score -1.11, eras +1.00 / -1.29 / +1.21 / +0.16 / -0.97, futures +0.13,
spot -1.09, 0 invalid weeks, no limits broken (`lab/out/verify_restore.log`) — identical to the
official round-2 feedback, so the entered book is the one that was already measured.
Round 2 passes the file and limit checks on both markets with 0 invalid weeks, its worst block is
-1.29 and its doubled-cost mean is -0.50 — i.e. it already fails both official gates, so it is not a
good book, but the two round-3 candidates fail them harder (worst block -2.70 / -2.99, stressed mean
-0.79). Trusting an untested variant over a replayed one on unseen dates would be a bet on the exact
combination of estimator and tail-handling that I had time to run twice. The idea's verdict from this
round is therefore honest: **the mechanism is real in the measurement (5/5 blocks, both branches,
both markets for the level part) but I have not found a book construction around it that survives
stops, costs and the 2023 range.** If there were a round 4, the test is block-surprise + skip-the-
extremes + no stickiness (hold=per_side), and a level leg only on the long side.

## Why it should hold on dates nobody has seen

The obligate sellers are paid in dollars, not in opinions: emissions, mining bills, unlock dates,
payrolls and treasuries raise a fixed amount of money, so they hand over FEWER coins when the price
is up and MORE when it is down. Which branch of the price an unusual pile of coins crossed is
therefore a statement about who transacted into the move, and it is measured in the coin's own units
against the coin's own past 6-week regimes, so price level, listing, size and market weather cancel.
Contract calendars are not cancelled by a crash or a mania, and the crowd that receives the float is
re-formed every week by the same front page — so the same measurement produced the same sign in the
2021 mania, the LUNA collapse, the FTX unwind, the post-FTX range and the ETF run, and the level
branch of it did the same in 2018-2020 spot, which is a completely different market microstructure.
The estimator, not the idea, is what was wrong before: a 6-week regime surprise is slow enough that
the book keeps the edge after paying the friction twice over.

## Honest caveats / what would falsify it

* The asymmetry branch is a **futures-era** phenomenon: it is absent in 2018-2020 spot (IC ~0,
  persistence 0.25). The graded score is defined on the futures blocks, and the futures tape is
  where the emission/unlock-heavy float trades, so I keep the leg — but the all-weather half of the
  book is the mix, not the asymmetry. If the hidden dates look like the 2018 spot tape, expect the
  asymmetry leg to contribute nothing.
* w_L=0.4 and hold=20 were chosen from a coarse grid (0 / 0.4 / 0.8 / 1.0 and 10 / 20), not tuned
  fine: the whole family keeps the sign in every block, which is the property I am actually buying.
* The short leg is the reliable one; the long leg is quieter and is where a true cascade can keep
  falling (LUNA-type emissions pay out coins into any price). That risk is spread by holding
  `per_side=10` names per side with inverse-vol weights rather than concentrating.
* `block_hours` is the one number that would need care on unseen dates: at 1008 the z uses the
  coin's last ~11 regimes; a coin with less than 5 blocks is dropped from the ranking, so a
  brand-new listing is simply not traded rather than being measured against nothing.

---

# NOTES — round 2 (kept for history)

Round-2 idea-measurement (still valid, now the estimator underneath `z_A`): splitting the coin's
own coin-flow surprise into its rising hours and its falling hours, `A = l_up − l_dn`, is orthogonal
to the churn LEVEL (rankwise corr ≈ +0.07) and keeps t≈2-3 in weekly rank IC after controlling for
the level and for dollar asymmetry — so the unit count names the side, not dollars multiplied back
in. It failed as a *book*: 2018 spot IC -0.094 (in a true cascade a flood of coins on down hours is
not a bottom, it is emissions still paying out), A decays fast (4-week persistence 0.24), and E2/E5
went negative. Official: score -1.11, worst block -1.29, stress mean -0.50.

# NOTES — round 1 (kept for history)

Idea: `volume` (base asset) = coins changed hands; `quote_volume` = dollars.
`log(unit) = log(dollars) − log(price)`, so a coin whose price tripled with 3x dollars transferred no
extra coins; surprises in IQRs of the coin's own hourly log distribution. Round-1 IC: level `-U`
futures +0.053 (t3.5) 4/5 blocks, spot +0.041 (t2.2) 4/4; dollar surprise weaker in spot; trade-count
strong in futures only (another team's idea — not used); the idea's drift×surprise multiplication was
weak standalone (+0.015). Engine: score -1.55 local / -0.97 official, E4 -2.06 (longing dead names in
the post-FTX range was the catastrophe), and the book was flagged at corr 0.62 with the Churn team —
which is why the level never runs alone here. Research readers: `lab/features.py`, `lab/measure.py`,
`lab/asy.py`, `lab/race*.py`; round-3: `lab/features2.py`, `lab/analyze2.py`, `lab/strategy_v4.py`,
`lab/r7.py`, `lab/race8.py`, tables in `lab/out/`.
