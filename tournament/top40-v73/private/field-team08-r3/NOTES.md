# Notes — round 3 (final state first)

## What ships (round 3, `final.json = {"round": 3}`)

Same map, same score `z(floor) - z(wall) + 0.5*z(log chew) - 0.5*z(far)` (touch kernel, one-own-week
distance unit, turnover-scaled memory). What changed is only **how the ranked list is traded**:
`per_side 8` with `keep_share 2.5` — eight extreme names per side, chosen from a pool 2.5x wider
than the book, incumbents kept while they stay inside that pool. Config:
`{memory_weeks 8, per_side 8, target_volatility 0.055, stop_k 3, keep_share 2.5}` (lookback 8760 is
now a code constant). Replay (`backtest.py`, official costs doubled): score **+0.26**, eras
**[+0.58 +0.41 +0.48 +0.35 +0.20] — all five positive**, worst +0.20, stress run (costs x4 again):
mean **+0.06**, worst block **-0.17**. Turnover 3.5x, costs 1.2%/yr, vol 4.1%, no limits broken,
0 invalid weeks. Round 2 for comparison: score -0.48, eras [+0.15 +1.08 +1.02 +0.63 **-0.99**],
stress mean **-0.02** (gate failed).

## Why this change is the idea, not tuning

Round 2's engine book lost Era E while the *same signal measured idealised* earned +2.4 there
(`dev/eval5.py` on cached weekly features: era Sharpes [1.0 1.9 0.1 1.0 2.4]). The gap was not
the signal, not stops (switching stops off in a private engine copy moved E only -1.14 -> -0.94),
not the vol forecast. It was the **cut**: re-picking the strict top/bottom-10 every Monday trades
against the map's own slowness. A wall that pays this week is mostly the same wall next week;
names flip-flopping in and out of the strict cut pay costs to re-enter the same queue at a worse
price while the queue is still there. Widening the incumbent pool (keep 2.5 => 20-name pool for a
16-name book) converts "re-read the map weekly" into what the research said the effect needs.
Evidence it is a plateau, not a spike: keep 1.7 (round 2) = -0.48, keep 2.0 = -0.01 (worst -0.11),
keep 2.5 = +0.26 (worst +0.20), keep 3.0 = +0.03 (worst -0.25); per_side 10 with keep 2 = -0.55,
per_side 8 matters together with the pool. All of keep>=2 pass the stress gate; keep 2.5 chosen
for the best mean-minus-spread and the mildest stress degradation (stress worst -0.17 vs keep3's
-0.59). Honest caveat: keep 2.0/2.5/3.0 differ by visible-era noise; the family, not the number,
is what is claimed. If hidden dates punish the wide pool, keep 2.0 is the fallback shape.

## What I tried and rejected in round 3 (all measured in the engine, futures)

* **Tradeability cap** ("only coins whose weekly travel fits inside the 18% max stop" — a stop
  inside one own move is a coin flip): -0.64. It helps Era A (+0.7 vs +0.1) but kills Eras B and
  E, which earn precisely by harvesting the volatile names that noise-stop. The wall theory is
  right that such positions are fragile — the data says the fragile names are where the pay is.
* **Funding-crowding guard** (skip shorts with crowded levered longs, `ctx.funding` 7d z-score):
  -1.03 alone, -1.60 with the cap. Era E got *worse* (-1.8): the crowded-long names that were
  squeeze fuel in the Jan-Feb melt-up were the profit books after the March top. Funding does
  not condition the wall; it flips sign with the date. Rejected; kept nowhere in the book.
* **per_side 6**: score -0.31 — more extreme cuts flip eras (era D goes to -0.4). 8 is the middle.
* **far/chew weights 0.75**: -0.58. **stop_k 4**: -0.56 (stop tightening matters as in round 2).
* **vol_floor 0.15** on Era E alone: -1.78 (more leverage, more cost, worse).
* Spot stayed negative everywhere (-1.4 to -1.6 across all variants; the 2018-2020 map reads the
  same but the graded hidden period is futures). Not fixed this round; stated honestly: the map's
  cross-sectional order measures right in spot at 9/9 quarters in the idealised study, but the
  engine's stops/size scale on 2018 spot alts (weekly moves far above any allowed stop) eat it.

## Standing measurements (rounds 1-2, unchanged and still true)

Tercile spreads on trapped-overhead mass: heavy-underperforms in 5/5 futures blocks and 9/9 spot
quarters, biggest block 31-37% of gap; survives controls on own 1w/4w move and volume share in
most blocks; the one-week own-move distance unit is what makes wall and floor separate from
reversal; two-week holding destroys the effect (so the weekly re-read stays).

# Notes — round 1

## The idea (unchanged, `/work/lane/idea.json`)

**Break-even walls: the crowd's cost basis rebuilt from volume.** Every hour's dollar volume is
deposited at that hour's price; deposits decay at a rate set by the coin's own turnover, so a
float that recycles in three weeks gets a three-week memory and a slow one gets a year. The book
reads only *where today's price sits inside that dollar-weighted map*, in units of the coin's own
price and its own travel:

* `wall`  — the surviving dollars trapped overhead, discounted by their distance, where the
  distance unit is the coin's own typical move over the span the position is actually held
  (one week), so a wall only counts if the price can reach it and the queue can act in that time;
* `floor` — the same money trapped underfoot, discounted the same way;
* `far`   — the share of the map sitting more than one own-move overhead: an old ridge, not a
  queue. It is subtracted: a coin with distant overhead money is a coin that has just fallen, and
  falling continues.

The score is `z(floor) - z(wall) - 0.5 * z(far)` (robust z: median/MAD, clipped at 3), long the
`per_side` best, short the `per_side` worst, inverse-vol sizing, a vol forecast that scales the
book to `target_volatility`, drawdown de-risking, stops from the coin's own weekly volume.

## Direct measurement, block by block (before any book was tuned)

Research code in `/work/lane/dev` (`features.py` = the map, `analyze.py`/`combo.py`/`legs.py`/
`search.py` = the tests, `sweep.py` = engine replays). Weekly decision, forward returns from the
fill (3 h after the decision), coin average removed each week.

* Terciles on trapped-overhead mass, **one-year memory, one week ahead**: the heavy bucket
  underperforms in **5/5 futures blocks and 9/9 spot quarters**, the biggest block carrying 31%
  (futures) / 37% (spot) of the total gap. With the coin's own past 1w/4w move and its share of
  universe volume held constant the gap shrinks but keeps its sign in 3/5 and 7/9 blocks: the map
  is not reversal-and-attention redrawn, even though part of its raw size is.
* **The bite is local.** Money far overhead behaves the opposite way (it predicts *higher*
  returns). Measured with a distance unit of one own **four-week** move everything looks the same
  as `share of dollars above price`; with the unit set to the coin's **one-week** move the wall
  and the floor separate from past return and the book turns: `floor - wall - 0.5*far` earns in
  **5/5 futures blocks** (Sharpe +1.2/+2.2/+1.1/+1.2/+0.2) and **9/9 spot quarters** at the
  one-week horizon. This is the single most important thing I found: the map must be read at the
  horizon the position is held.
* **The short leg is the strong side.** Shorting the heavy-wall names is positive in 5/5 futures
  blocks and 8/9 spot quarters; the long leg is positive in most blocks but weaker. Long-and-short
  is still the right shape: in spot both legs pay, and a net-short book would sit against the
  exposure limits.
* Two-week holding destroys it (f2 is negative nearly everywhere): the map prices the *next* week
  of break-even traffic, so the book must be re-read weekly. The map itself moves slowly, so
  weekly re-reading costs little turnover (measured 5-7 times capital a year).

## What failed

* `gap10`, "empty room above the last block", as a **long**: after controls it is *negative*.
  Distant overhead money means a recent fall, and the fall continues. Distance is only useful
  with a negative sign (penalise old ridges), never as a long on its own.
* `mass_far` alone, `mean_above` (how far the overhead money sits), `dist` (price versus the
  dollar-weighted basis) and `room`: all either flip sign between blocks or are dominated by one
  block. They are inputs to the map, not the signal.
* The four-week distance unit (my first version): the book bled in 4 of 5 futures blocks
  (score -1.8 to -2.0) while the one-week unit is around -0.9 to -1.1 in the engine and positive
  in spot. Same idea, wrong scale.
* Equal weighting instead of inverse-vol sizing is worse (-2.0 vs -1.1); 12 names per side is
  worse than 10; a long tilt is worse than 50/50; a short tilt is worse than 50/50 too.
* 2022-06-06 → 2023-10-23 (the unwind, FTX and the flat year after) is the weak stretch in every
  variant, and the engine's stops (an 18% stop is *inside* one weekly move for most alts, so
  ~800 stop events in the futures replay) hit the short leg in the mania eras hardest.

## Final state of round 1 (what was shipped)

`/work/lane` passes `/work/kit/py /work/kit/check_lane.py /work/lane` (CHECK PASSED, no limit
broken, no invalid week, both markets). `configuration.json` holds exactly five numbers:
`lookback_hours 8760`, `memory_weeks 12`, `per_side 10`, `target_volatility 0.055`,
`stop_multiple 3`. The distance unit (one own week), `far_weight 0.5` and the 50/50 split are code
constants, not tuned per market. The memory was swept at 4/8/12/16 weeks: 8 weeks scored -1.10,
12 weeks -0.84, 16 weeks -1.10 — a plateau, not a spike.

Replay of the shipped book (`/work/kit/py /work/kit/backtest.py /work/lane`):

| | futures | spot |
|---|---|---|
| unique Sharpe | -0.27 | +0.84 |
| era Sharpes (A mania+May / B autumn+LUNA / C unwind+FTX / D post-FTX / E ETF) | -0.03 / -1.25 / -0.15 / +0.20 / -0.18 | — |
| score (mean − spread of the five eras) | -0.84 | — |
| drawdown / costs per year | 0.10 / 1.6% | 0.06 / ~2% |

So: the map's *direction* is right in the direct measurement (4-5 of 5 futures blocks, 9 of 9 spot
quarters, both markets, robust to memory 4/8/16 weeks, decay on/off and lookback 6/12 months), the
book is flat in four of the five futures seasons instead of bleeding, and one season — the autumn
2021 mania into the LUNA collapse — still carries the loss. That season is the round-2 target, and
the diagnosis in the notes (stops set inside one weekly move of an alt, which turns a short of a
wall into a coin-flip) is the first thing to attack.

## Round-2 directions

* The effect is a one-week effect: consider holding the *ranking* but re-cutting the wall daily
  (the engine only lets me trade Mondays, so instead make the score forward-looking over the
  whole week, e.g. weight the wall by how much of the map sits inside the next week's reach).
* The stop mechanic is the book's biggest tax. A version that only shorts coins whose own weekly
  travel is small enough for an 18% stop to be ~2 own moves (so the stop is not a coin-flip) is
  worth a parameter slot.
* Era-level weakness sits in the quiet 2022-2023 tape; a slower second reading of the same map
  (one own-move at a month scale) may keep the walls meaningful when the churn stops.
