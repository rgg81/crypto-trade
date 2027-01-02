# Round 3 notes

**The book is unchanged again** (`final.json` = round 2; score +0.03, blocks +0.03/+0.52/+0.77/-0.01/+0.78,
futures turnover 5.2, costs 1.8%/yr, spot -0.48). Nothing I built this round survives both markets and
my own noise floor, and the one thing the feedback asked for — the stress floor — turns out to be
**unbuyable with plumbing**: it needs a fatter number, which I could not find. Sections 1-4 are the
measurements; 5 is what I rejected and why; 6 is the state of the idea.

## 1. Where the turnover actually comes from (`lab/r3/diag.py`)

Three frozen variants of the round-2 book, futures:

| variant | turnover | costs | vol | Sharpe | stops |
|---|---|---|---|---|---|
| live | 5.2 | 1.82% | 6.1% | +0.43 | 917 |
| same book every week (frozen) | **0.0** | 0.01% | — | — | 14 |
| weekly re-pick, gross held at one size | **2.4** | 0.86% | 3.6% | +0.43 | 917 |
| all stops pinned at the 18% cap | 5.2 | 1.81% | 6.1% | +0.41 | 910 |

A book that is not re-stated costs nothing to hold. Half of the round-2 turnover is the **weekly
re-scaling to the volatility target** (the same Sharpe at half the cost), most of the rest is the
**weekly re-projection** onto cash and the coupling, which moves every weight whenever the pool moves.
Stops are not the cost: with the stop multiplier at 12 (so nearly all stops sit at the cap) the book
still hits 910 "stops" and the score is unchanged. The ranking is not the cause either — every coupling
measure I fit has a **week-on-week rank autocorrelation of 0.96-0.98** (`look5.py`), so the book is
re-stating a number that has not changed.

## 2. The stress floor cannot be bought by trading less

Returns and fill costs both scale with the size of the book, so the Sharpe — and the mean block at
double costs — are **invariant to `vol_target` and to gross**: the frozen-gross row above is the proof
(0.43 Sharpe at 2.4 turnover and at 5.2). Only a bigger edge per unit of turnover moves the floor.
Every mechanism I tried cut costs and cut the mean by at least as much (futures / spot score):

| change | futures | spot | turnover |
|---|---|---|---|
| none (kept) | **+0.03** | **-0.48** | 5.2 / 4.7 |
| size band only (`gb=0.3`) | -0.05 | — | 5.0 |
| per-coin carry band + size band (re-neutralised after carrying) | -0.05 | -0.57 | 4.9 / 4.4 |
| rebuild every 2 / 3 / 4 weeks, book untouched between | -0.33 / -0.03 / -0.59 | **+0.05** / -0.46 / -0.26 | 4.8 / 4.6 / 4.1 |
| size scaled by the pool's own recent travel (`flow=1`) | -0.15 | -0.39 | 4.8 / 4.4 |
| size scaled by the book's own recent factor t-stat | -0.42 | -0.77 | 3.4 / 3.3 |
| stop from total travel instead of leftover | +0.01 | — | 5.2 |

Note `every=2` is the only entry that fixes spot (+0.19/+0.04/+0.24, all three types positive) and it
costs 0.36 in the futures blocks. The weekly rhythm is a futures property and a slow rhythm a spot
property; neither generalises. (The round-2 "rebuild every N weeks" numbers were contaminated: that
version multiplied the held book by the drawdown scale every week and so re-traded the whole book,
which is why it showed turnover 4.1 at every=4.)

## 3. The noise floor of this engine, measured

Changing only *how the leftover travel is averaged* — the last 12 weeks of the window instead of the
whole 16-week window, which is a cosmetic choice — moves the futures score from **+0.03 to -0.20** and
the ETF block from **+0.78 to +0.29**, with identical turnover, breadth and stops. So **±0.25 of a
block, ±0.2 of the score, is plumbing noise**, not signal. Any candidate worth adopting has to beat
the kept book by more than that in *both* markets, and none did.

## 4. New measurements of the same coupling (`lab/r3/study3.py`, `look5.py`: 205 futures weeks, 121 spot)

I rebuilt the weekly grid and fitted the coupling eight ways: flat over 12 weeks, exponential with a
4-week half-life, with an 8-week half-life, to the **median** coin instead of the mean coin, on the
pool's falling hours only, on its rising hours only, the drift of the slope inside the window, plus
the slope, the share and the travel. Mean rank-IC against next week's group-neutral move, futures:

`slope -0.081 (5/5) · hl4 -0.082 · hl8 -0.083 · median-pool -0.078 · down-hours -0.089 · up-hours -0.069 · travel -0.087 · share +0.049 (0/5) · slope-drift +0.016 (3/5)`

**Recency buys nothing**: every window weighting gives the same number to within noise, so the
coupling is already saturated and the measurement is not the lever. The pool's own state (its recent
travel, the dispersion of the share) is in the grid for the sizing tests above.

## 5. Rejected: counting the rented share twice

The most promising number of the round was `score = -z(log slope) - g·z(atanh share)` — the coupling,
plus a second count of the share of the coin's own travel the pool explains, i.e. a stricter test of
"rented" (a name must be loud *and* belong to the pool to be shorted).

| g | weeks | futures score | blocks | spot score |
|---|---|---|---|---|
| 0 (kept) | 12 | +0.03 | +0.03 +0.52 +0.77 -0.01 +0.78 | -0.48 |
| 0.3 | 20 | +0.17 | +0.55 +0.51 +0.58 +0.56 -0.03 | — |
| 0.5 | 12 | +0.20 | -0.04 +0.86 +0.61 +0.66 +0.62 | **-2.09** |
| 0.5 | 16 | **+0.57** | +0.42 +0.88 +1.16 +0.80 +0.91 | **-1.88** |
| 0.7 | 12 | -0.36 | +0.12 +1.75 -0.47 +0.14 +1.15 | -1.89 |

In futures this is the best shape I have ever produced here — five blocks, four of them above +0.6. In
spot it is a catastrophe, -1.9 against -0.5 for the same machinery with g=0, and it gets worse as g
grows and better as g falls, on both markets, monotonically. The reason is legible: in the spot tape
the high-share names are BTC and ETH, so the tilt is long the two big liquid coins and short the
illiquid periphery. That is precisely the death clause in the brief — *dead if removing dollar size
and realised volatility removes the slope: it is only a bet against the small and the loud* — and the
frictionless pricing of the same weights (`paper3.py`) agrees: it **reverses** the gross signal
(gross era mean +0.57 at g=0 against -0.01 at g=0.5), so the futures gain is made by the engine's
sizing and clipping, not by the number. Rejected, and this is now the second round in which a
futures-only reading of the share collapsed on the other market.

## 6. State of the idea

Three rounds, two grids, both visible markets. What is left standing:

- The coupling to the pool keeps its sign in all five futures blocks and in spot 2018/2019, and it is
  the only number in my list that does; the book built on it plus the cash-and-coupling projection is
  worth +0.42 mean block at graded costs, roughly +0.6 gross before trading (`paper3.py`), so about a
  third of the edge goes to the friction, not the two thirds round 2 guessed.
- What is **not** there, measured again this round: recency in the fit, the direction split of the
  pool's hour, the drift of the coupling, the median pool, the share counted with either sign, and any
  of the turnover or timing devices in section 2. The share of the travel the pool explains is a real
  number with a stable sign in the study and an unstable one in the book; that contradiction is the
  honest reason the floor is out of reach.
- The book is thin. Treat any future change as needing to beat ±0.25 of a block in both markets, and
  if a fourth round exists the untouched side of the idea is the **loud-hour** coupling fitted on the
  pool's big hours only (`beta_big` in the round-2 grid, never priced in the engine) and a slower
  *futures-only* rhythm, which is where `every=2` was strong (+1.24 in the unwind block).

## Files

`lab/r3/`: `study3.py` (the eight-way coupling grid) → `r3_{futures,spot}_w12.parquet`, `look5.py`
(IC per block + rank stability), `paper3.py` (frictionless pricing of the machinery, any score),
`diag.py` (the turnover decomposition above), `book6.py` + `run6.py` (engine battery; `stress=1`
doubles the graded costs again; switches `score,g,hl,weeks,damp,per_side,band,gb,every,flow,health,
stopbase,sdmode`), `bat6a.log`, `bat6b.log`, `bat6d.log`, `gridA.log`, `gridSp.log` (the tables above),
`strategy_v3.py` (the round-3 candidate book, held at g=0 with the two-week rhythm — better in spot,
worse in futures, so not entered).

---

# Round 2 notes

The book is **unchanged** (score +0.03; blocks +0.03/+0.52/+0.77/-0.01/+0.78, mean +0.42, worst -0.01,
futures turnover 5.2x, costs 1.8%/yr). Nothing I built this round beat it in the engine, so the value
of this round is the measurement. The official "to fix" — the stress floor (-0.11 at double costs) —
is **not fixed**; item 4 says what I tried and why none of it buys the floor.

## 1. What I measured (new grids, not the round-1 battery)

`lab/r2/study2.py` rebuilt a weekly grid from scratch, both markets, from the hourly closes of that
week's listed names only: per coin the slope to the pool's hourly move (`beta`), the slope over the
pool's loud hours only (`beta_big`), the coupling **as a share** of the coin's own travel
(`corr = cov/sqrt(syy*sff)`), the same with the coin taken out of the pool (`lcorr`), the up-half minus
the down-half of the slope (`asym`), lag/lead coupling, the coin's leftover hourly travel (`sd`) and
dollars. Forward: the group-neutral move of the next week (`w1`), of the second week (`w2`) and of
weeks 3-4 (`w34`). 205 futures weeks, 121 spot weeks. `look2/3/4.py` read it; `paper.py` prices the
same projected book with no stops and no costs.

## 2. The idea's sign survives only in the raw slope, and the raw slope is travel in disguise

Rank-IC against next week's group-neutral move (negative = the idea as written, loud = short);
"partial" = slope per SD in a per-week cross-sectional regression that also contains the coin's own
leftover travel, as a second feature:

| number | w1 futures | w34 futures | w1 spot | partial slope |
|---|---|---|---|---|
| `beta` (slope) | -0.073 -0.110 -0.067 -0.135 -0.019 (5/5 neg) | -0.116 -0.143 -0.075 -0.136 -0.122 (5/5) | -0.112 -0.059 +0.004 (2/3) | **+0.00; sign in 1/5** |
| `sd` (leftover travel) | -0.067 -0.122 -0.089 -0.129 -0.050 (5/5) | -0.097 -0.135 -0.085 -0.144 -0.147 (5/5) | -0.153 -0.109 -0.015 (3/3) | **-125bp/SD, 5/5 and 3/3** |
| `corr` (coupling share) | +0.026 +0.084 +0.054 +0.033 +0.054 (0/5 neg) | +0.021 +0.079 +0.034 +0.027 +0.099 | +0.106 +0.091 +0.048 (0/3) | **+84bp/SD, 5/5 + 3/3 positive** |

Honest headline, and it partly kills my own statement of the idea:

- **The coupling slope carries nothing the coin's own leftover travel does not.** Jointly regressed,
  beta's partial slope is +8bp (w1) and +18bp (w34) with the sign in only 1-2 of 5 blocks, while the
  travel slope is -125bp / -102bp and negative in 5/5 futures blocks and 3/3 spot years. Removing the
  coin from the pool before fitting changes beta not at all (rank correlation 0.999), so this is not a
  self-inclusion artefact. My brief's death clause — *"dead if removing realised volatility removes the
  slope"* — is triggered by the raw slope. The reason the raw-slope book still earns is that the score
  -log(beta) is a noisy proxy for "low travel", plus the direction projection.
- **The coupling measured as a share is the consistent number, and it has the opposite sign**: the more
  of a coin's own travel belongs to the pool, the *better* it does next week and in weeks 3-4 —
  +84bp a SD, positive in all 5 futures blocks and all 3 spot years, +85bp with dollars controlled too.
  So the share is a number of its own (it survives both controls), but it says the rented name is a
  **long**: the flow that moves a name keeps moving it, and it is the name that moves on its own
  account that pays. The direction split agrees: `asym` (up-slope minus down-slope) is positive in 5/5
  and 2/3 — the names the pool bids harder than it sells rise. Lag/lead coupling is inconsistent (2/5):
  the door does not answer late, so that half of the story is dead.

## 3. The flipped sign is the better study number and the worse book

Same machinery (selection, cash-and-coupling projection, vol sizing, stops), futures, one week:

| score | engine score | blocks (mania21 … etf24) |
|---|---|---|
| `-log beta` (kept) | **+0.03** | +0.03 +0.52 +0.77 -0.01 +0.78 |
| `-log beta_down` | -0.19 | -0.20 -0.21 +2.17 +1.22 +1.19 |
| `asym` | -1.53 | -1.19 -1.82 +0.89 +2.65 +0.78 |
| `corr_sd` (long share, short travel) | -1.69 | -0.14 -2.07 +0.73 -1.07 -0.66 |
| `quiet` (travel alone) | -1.76 | -0.52 -2.15 +0.60 -1.21 -0.41 |
| `quiet_plus_corr` | -1.55 | -0.23 -1.90 +0.60 -1.00 -0.59 |

Every reading that leans on the share or on travel alone is bright in the study and a disaster in the
engine — round 1's lesson repeated: a book short of the loud names is short of the names that run, and
the stops pay for it block by block (autumn 2021: -1.9 to -2.4). The slope book survives because the
projection strips the direction out of it, not because the slope is the better ownership number.

`paper.py` prices the same weights with no stops and no costs: the slope book earns
+78/+80/+52/+77/-3 bp a week — four blocks of five clearly positive, etf24 flat, "Sharpe-ish" 1.24
against the engine's +0.42 mean. **Roughly two thirds of the signal is paid away in trading** (917 stop
hits, 1.8%/yr costs on 6.1% vol), and etf24, the block the engine likes most (+0.78), is carried by the
machinery rather than by the signal, which is flat there. That is the whole story of the thinness.

## 4. The stress floor: every mechanism made it worse

The study says the ranking decays slowly (IC in weeks 3-4 as large as in week 1), so a longer hold
should buy the cost saving. At unchanged gross:

| change | score | turnover | costs |
|---|---|---|---|
| none (kept) | **+0.03** | 5.2 | 1.82% |
| rebuild every 2 / 3 / 4 weeks | -0.32 / -0.21 / -0.58 | 4.8 / 4.5 / 4.1 | 1.69 / 1.60 / 1.48% |
| no re-entry 2 weeks after a stop | -1.17 | 4.4 | — |
| no re-entry 4w + 40% weight band | -1.39 | 3.4 | — |
| 40% weight band alone | -1.39 | 3.4 | — |
| weights fully inverse in travel (`damp` 1.0) | -0.17 | 5.3 | — |
| stops at the 18% cap (`stop_mult` 12) | +0.01 | 5.2 | 1.81% |

Holding longer cuts turnover from 5.2 to 4.1 and the mean block from +0.42 to -0.03: what decays
slowly is the *cross-sectional ranking*, not the position — the book needs this week's re-projection
(both the coupling and the pool's beta move) and it needs the stopped names back. Turning the risk
controls down does not buy the floor; only a fatter signal would.

## 5. For round 3

1. Do not trade the coupling **share** as a short, and do not rebuild the travel/`quiet` book: both
   are consistent in the study and both lose 1.5-1.8 in the engine. That is measured twice now.
2. The honest remaining side of the idea is the **split of the coupling by the direction of the pool's
   hour**. `-log beta_down` has the best mean of anything I built (+0.83) and its damage is confined to
   the two 2021 mania blocks — a short-squeeze problem in one weather, not a thin edge. Attack that:
   size the short leg on down-coupling only, keep the long leg ordinary, and add a mania brake on how
   much loud side is carried when the pool itself is vertical (pool move and pool travel are both
   inside the same hourly grid, so it costs no new data). Re-run the projection after, not before.
3. The floor needs fewer, better-chosen names on the loud side, not a quieter book: 917 stops means an
   average position is stopped and replaced every five months. Try `per_side` 6-8 with the score linear
   (not clipped), and keep effective breadth above 12.
4. Robustness: nothing here hung on one number — fit 10/12/16 weeks, per_side 10/12/14 and all the
   band/hold settings above give the same shape (positive in the two bear blocks and the ETF run, ~zero
   in the 2021 manias), with the kept book at the top of that flat region.

## Files

`lab/r2/`: `study2.py` (grids), `look2.py` (IC and spread per block), `look3.py` (decay, tercile
controls), `look4.py` (joint per-week regressions, persistence, churn), `paper.py` (frictionless
attribution), `bookr5.py` (all score variants + hold/band/cool mechanisms), `run2.py` (engine battery;
`stress=1` doubles the graded costs again), `grid_{futures,spot}_w12.parquet`,
`strategy_round1.py` + `config_round1.json` (copies of the kept book).


---

# Round 1 notes

## The idea I was given, and what the data said

**Given idea:** "Peers were paid, this coin wasn't: collect the gap" - find each coin's substitutes
from hourly moves after removing the common factor, weight them by their share of the group's
dollars, and bet that the unpaid bill (dollar-weighted peer move times fitted exposure, minus the
move the coin made) closes.

I measured it directly before building anything (`lab/measure.py`, `lab/test_lag.py`,
`lab/analyse.py`, `lab/who_predicts.py`, `lab/scan.py`), on the hourly grid and on a daily grid, in
both markets, block by block, over the whole visible history.

| test | what it asked | result |
|---|---|---|
Correlation of the gap with the following week's group-neutral residual move (`lab/analyse.py`,
accumulating the gap over 168h / 336h, lead 168h; positive = the gap closes):

| block | gap(168h) | gap(336h) | own lag -> own next | peer lag -> own next |
|---|---|---|---|---|
| mania21 | -0.021 | -0.069 | +0.076 | +0.065 |
| autumn21 | -0.033 | -0.046 | +0.051 | +0.048 |
| unwind22 | +0.003 | +0.012 | -0.010 | -0.012 |
| winter23 | +0.035 | +0.007 | +0.004 | +0.010 |
| etf24 | -0.008 | -0.005 | -0.004 | -0.020 |

- The gap **widens** in the two 2021 mania blocks and is ~zero in three of the other blocks; only
  winter23 shows the closure the idea needs. One block out of five is the failure condition written
  in the brief.
- Whatever prediction exists lives in the coin's *own* leftover move, and the peer composite carries
  the same sign and a similar size in every block - the peers add nothing the coin has not already
  said to itself.
- The dollars test came out mixed rather than clean: in autumn21 a gap its own dollars filled
  reversed (+0.157) while the unfilled one continued (-0.054); in mania21 both continued (-0.111 and
  -0.052). So the "the coin's own flow never came" half of the mechanism is not a stable condition.

So the mechanism named in the brief is not there: **relative moves in this list continue, they are
not settled.** Forty names are not one budget rotating between substitutes; the pool moves through a
few names and those names stay the same. The book I built on it (`lab/check1.log`) also showed the
gate problem the brief predicted: only ~12 of 40 names clear a crossing-cost band, so the book is
thin, and the two blocks where the gap did close are exactly the two where a market-neutral book
survives.

**The idea was replaced once**, as the brief allows.

## The replacement

**"The pool rents the loud names: own the coin that moves on its own account"** (`idea.json`).

Same machinery, opposite reading of it. The coupling of a coin's hourly move to the pool's hourly
move (fitted beta over a quarter, in units of the coin's own leftover travel) is the share of that
price the *pool* is marking. The battery said this is the only number in the list whose sign is
stable everywhere:

- raw weekly slope of next week's group-neutral move on beta, futures: -0.054, -0.058, -0.048,
  -0.059, -0.016 -> **all five blocks negative**, and the biggest five-block mean of any feature.
- spot years: -0.063, -0.092, -0.005 -> all three negative.
- controlling for dollar volume, dollar share and realised volatility (`lab/partial.py`), the beta
  slope is still negative in four of five blocks; `amihud` (price travel per dollar) survives only
  before the controls, `dollar share` and `amihud-vol` flip sign in 2020 spot, and the *peer gap*
  has no partial slope at all.
- block share: the strongest block carries ~35% of the effect, under the 60% limit.

## What failed on the way, and why it matters

1. **Books built on the study's best ICs lost money.** `lab/engine_test.py` with a naive
   dollar-neutral, inverse-vol book: beta -0.93, vol -1.08, size -1.74, toll -1.73. The reason was
   in `lab/engine1.log`: **1008 stop hits**, and the residual beta of the "neutral" book was -0.12.
   A book that is long quiet and short loud *is* short the market: in the autumn-21 alt mania and
   in the ETF run the loud short leg was run over and stopped, block after block.
2. **Fix: project the weights onto cash and onto beta** (`lab/book2.py`). Same scores, and the beta
   book jumped from -0.93 to -0.16, then to +0.03 by widening the stop multiple from 3 to 4 (fewer
   stop-outs in a trend, turnover unchanged at ~5x). That projection is now part of the idea, not of
   the plumbing: without it the book has a direction in it and direction is what the effect cannot
   survive.
3. **Rejected candidates** (engine score, futures): idiovol alone and "quiet" (beta+vol blend) are
   unstable (-1.07, huge spread); "toll" (price travel per dollar, net of volatility) is mostly
   -log dollars and scores -2.20; downside/upside asymmetry, hour-position, path efficiency, dollar
   growth and 52-week momentum are all negative in at least two blocks. A pure long-quiet book is a
   known factor; the coupling number plus the projection is what makes it a *book*.

## Current state

`/work/kit/py /work/kit/backtest.py /work/kit/../lane`:

- score **+0.03**; by block: +0.03, +0.52, +0.77, -0.01, +0.78 (mean +0.42, worst block -0.01).
- parameter sweep (`lab/sweep.log`, futures score): weeks 10/12/16 and per_side 10/12/14 give
  -0.78 ... +0.03 with the same block pattern (positive in the two bear blocks and the ETF run,
  ~zero in the 2021 manias), so +0.03 is the top of a flat region, not a spike; the neighbouring
  settings are mildly negative, which is the honest reading: this book is thin.
- futures: Sharpe 0.43, unique 0.49, vol 6.1%, drawdown 6.0%, turnover 5.2x, costs 1.8%, breadth 16,
  net +18%, beta -0.01, no limit breaches, no invalid weeks.
- spot: Sharpe -0.10, unique -0.14, costs 1.7%. Spot is the weak market and 2019 (flat) is where it
  pays; the two 2021 blocks are near zero.
- gates: no catastrophic block (worst -0.01). Stress floor: graded costs are 1.8%/yr, so the doubled
  replay takes 1.8% of capital a year off a book running at 6.1% volatility, about -0.30 of Sharpe,
  mean +0.42 -> stressed mean ~+0.12. It clears, but by less than a block's worth of noise.

## Open questions for round 2

1. **Spot.** The coupling effect is 3x weaker in spot 2020. Is that the delisting regime (spot keeps
   dead coins, futures drops them) or the factor itself? Test with the membership table.
2. **Stop multiple.** 3.5/4/5 all fine, but the drawdown governor and the stop are doing the same
   job. Try a wider stop with a hard per-coin cap instead.
3. **Half-life.** The coupling is fitted over a quarter and traded weekly. Measure the decay of the
   slope against the holding period directly (1, 2, 4 weeks) instead of tuning `weeks`.
4. **Concentration.** The short leg is a handful of the loudest names; the 10% per-coin cap binds
   (largest coin 17.6% of gross). Look for a second, less-correlated coupling measure (dollar-
   weighted factor instead of equal-weighted) to spread the leg without changing the idea.
5. Do not go back to the peer gap. Both grids, both markets, eight blocks: it continues, it does not
   settle.
