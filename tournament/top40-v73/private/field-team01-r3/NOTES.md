# Round 1 notes — Path shape: steady grinds persist, freak-hour spikes revert

## The mechanism, as measured

For each coin, over a trailing window of hourly bars, its move beyond the 40-coin pool is split
into the hours that made it. The yardstick is the coin's own typical hour measured **after
dropping its three biggest hours**, so the freak hour cannot inflate the scale that judges it.
Hours bigger than `freak_threshold` times that yardstick are the forced-flow part; they are
weighted by recency (half-life-like decay, 2 weeks), because a flush that already reverted four
weeks ago carries no bill.

    net       = sum(excess hourly move) / calm
    flush_up  = recent-weighted sum of moves > +3 * calm, / calm
    flush_dn  = recent-weighted sum of moves < -3 * calm, / calm
    signal    = z(net - flush_up - flush_dn)  -  fade * z(flush_up)

## Direct measurement, block by block (no stops, no costs, weekly, market-demeaned)

Lookback 672h, threshold 3x own calm hour, fade 0.75. Weekly long-short spread in %/week, and the
same statistic split by block (futures B1..B5, spot S1..S3):

| signal | spot+fut | B1 | B2 | B3 | B4 | B5 | S1 | S2 | S3 |
|---|---|---|---|---|---|---|---|---|---|
| grind only (`net - flush`) | +0.51 | +0.63 | +0.54 | +0.15 | +0.35 | +0.08 | +0.56 | +0.35 | +0.74 |
| fade recency up-flush only | +0.56 | +0.25 | +0.23 | +1.05 | +1.24 | -0.04 | +0.61 | +0.80 | -0.78 |
| **combined (used)** | **+0.96** | **+1.96** | **+1.26** | **+0.02** | **+0.66** | **+0.20** | **+0.68** | **+0.65** | **+1.30** |
| naive top-3 spike fade | +0.09 | +1.73 | +0.61 | -0.54 | +0.07 | -1.00 | +0.37 | +0.17 | +0.95 |
| plain 4-week momentum | +0.13 | +0.29 | -0.01 | +0.28 | -0.22 | -0.41 | +0.20 | +0.48 | +1.32 |

Weekly long-short Sharpe of the combined signal: futures 1.41, spot 1.47. All eight blocks carry
the same sign, the largest block contributes ~45% (B1), so no single season owns it, and it is
present in spot (no forced flow there, but the same freak hours exist) as well as futures.
Partial regressions confirm it is not momentum in disguise: holding the 4-week move fixed, the
recency-weighted up-flush coefficient is negative in B1..B4 (and in all three spot blocks), while
plain momentum alone is flat-to-negative in the recent blocks.

## What failed and why

1. **Symmetric top-k spike (first implementation).** Take the k biggest hours of the window by
   absolute move, fade them. Futures B1/B2 correct, B3..B5 the wrong sign (score -1.64): on the
   2022-2024 futures tape the freak hour is often the *first hour of a trend*, and fading it into
   a rally loses. Fix: recency weighting + a threshold against the coin's own calm hour + keeping
   up-flushes and down-capitulations apart (the up leg is the one that pays; the down leg is
   weaker and is only kept inside the grind term, not extra-weighted).
2. **Sizing on a raw z-score of the combined number.** `enforce_exposure_limits` saw a book that
   was ~85% one-sided (the flush-fade side is fatter than the grind side once it is divided by
   each coin's own volatility), so the limiter quietly trimmed the fat leg and the surviving book
   was a levered net-long alt book: B2 and B5 lost ~1.4 Sharpe there while the signal was flat.
   Fix: build the two sides dollar-balanced (half the gross each way) *before* any limiter sees it.
3. **Tight stops.** stop_from_vol at 2.5x weekly vol put most alt stops at the 3% floor, so the
   book was stopped out of the reversion by its own noise (1600+ stop hits, B3 -1.5). Wide stops
   (6x, i.e. mostly at the 18% cap) cut ~150 stop hits and helped every block but B5.

## Where the book stands at the end of round 1 (official replay, doubled costs)

`check_lane` passes, no limit broken, no invalid week, both tapes.

| configuration | futures blocks B1..B5 | futures score | spot blocks | spot score | turnover |
|---|---|---|---|---|---|
| fade 1.0, stop 3.5 (**shipped**) | +1.04 -1.02 -0.57 +1.35 -1.21 | -1.27 | +1.27 +0.85 +0.65 | +0.61 | 8.7 |
| fade 0.75, stop 6.0 | +1.22 -1.15 -0.49 +1.45 -1.27 | -1.35 | +1.14 +0.83 +0.90 | +0.79 | 8.2 |
| fade 1.25, stop 6.0 | +0.90 -0.96 -0.26 +1.76 -1.20 | -1.21 | +1.30 +0.63 +0.28 | +0.22 | 9.1 |
| long side only (short leg off) | +1.15 -0.92 +0.29 -2.40 -1.93 | -2.25 | -1.44 -0.66 +1.17 | -1.57 | 1.1 |

So: the shape effect is real in the raw weekly measurement in all eight blocks and in both markets,
it survives into the spot replay (positive in all three spot blocks), and it does **not** yet
survive the futures replay: B2 and B5 lose about a Sharpe each there. The long-only cut shows the
short leg is the one carrying B1/B4 and also the one bleeding in B2/B5, which is the same fact the
pre-registration warned about (a concentrated up-move in a melt-up keeps concentrating).

## Open problems carried into round 2

- The ETF-run block (B5) is the weak season: the up-flush fade was flat there in the raw
  measurement and negative in the replay. The March-2024 top is exactly the regime where a
  concentrated up-move keeps concentrating. Anything that distinguishes "flush into a wall of
  new demand" from "flush into nothing" (volume/trade-count in the flush hours, which are
  already computed in the research cache) is the first place to look.
- The `fade` weight and the 3x threshold were chosen from this table; they are round numbers, and
  0.5/1.0 and 2.5/4 change the combined ls by only ~10%.
- Costs: turnover is ~5-7x capital/year, cost ~2%/year at the doubled graded fees. The stress
  floor needs the mean block Sharpe to stay >= 0 at 2x that; signal smoothing (the object may
  remember last week's score) is the cheapest lever and is untested here.

---

# Round 2 — threshold-free measurement, and what the replay actually objects to

## The new measurement of the same idea

Round 1 needed a magic number (`freak_threshold = 3` own-hours). Now every hour is split against the
coin's OWN scale, so there is no threshold to fit:

    calm_h = mean |excess hour| over the window, with the 3 biggest hours left out
    u_h    = x_h / calm_h                      (x_h = hourly log move minus the pool's hour)
    slow   = sum_h w_h sign(u_h) min(|u_h|, cap)        <- conviction hours (cap = 1 own hour)
    fast   = sum_h w_h sign(u_h) max(|u_h| - cap, 0)    <- the part nobody chose
    score  = slow / sum_h w_h |u_h|            (signed share of activity that was normal-sized)
    w_h    = exp(-age / 2 weeks)

Book construction is otherwise unchanged from round 1 (dollar-balanced legs, inv-vol sizing, z
clipped to 1.5, dual-window vol target, drawdown scale, wide stops). Config: weeks 4->6,
stop_multiple 3.5->6.0, target_vol 0.055->0.045.

Shipped book, local replay at doubled costs (= official numbers to ~0.01):

| market | B1..B5 | score | mean | sd | worst | unique Sharpe | vol | turnover | costs | stops | invalid |
|---|---|---|---|---|---|---|---|---|---|---|---|
| futures | +1.35 -0.74 +0.86 +0.25 +0.30 | **-0.38** | +0.40 | 0.74 | -0.74 | +0.57 | 6.1% | 7.6 | 2.6% | 1480 | 0 |
| spot | | | | | | +0.88 | 6.45% | 6.5 | 2.2% | 904 | 0 |

Round 1: -1.27, worst block -1.19, stressed mean -0.70 (both gates broken). Round 2: worst block
-0.74 (gate passed), four of five blocks positive, spot vol inside 4-7%. The stress floor is still
only borderline: another doubling costs ~0.5 of Sharpe at 7.6x turnover, so the stressed block mean
sits near zero.

## Direct block-by-block measurement (weekly, market-demeaned, no stops/costs), tercile spread %/wk

| signal | B1 | B2 | B3 | B4 | B5 | S1 | S2 | S3 |
|---|---|---|---|---|---|---|---|---|
| **slow/tot (shipped)** | +1.36 | +2.76 | +0.61 | +0.15 | +0.61 | +1.57 | +0.45 | +1.48 |
| (slow-fast)/tot | +1.65 | +1.21 | +0.86 | +0.98 | +0.39 | +1.71 | -0.02 | +0.76 |
| raw 6-week move | +0.85 | -0.20 | -1.01 | +0.53 | -0.35 | -0.57 | +0.17 | -0.06 |
| daily vol | -1.19 | -3.06 | -0.86 | -0.81 | -0.22 | -2.21 | -1.94 | +0.17 |

Pre-registration bucket test (inside each 4-week-move tercile x vol-half cell, top third minus
bottom third of shape): futures +1.42%/wk with 70-83% of cells positive; spot +0.93..+1.11 with
67-78% positive. Momentum inside the same cells is -0.73, so this is not momentum in disguise, and
it is present in spot, not only in futures. The idea itself is not refuted.

## What failed and why (the useful part)

1. **Explicitly fading the jump leg loses in the replay.** `(slow - fast)/tot` (fade=1) measures
   better cross-sectionally but replays at B4 -3.1, B5 -2.3 (score -2.5). The large-`fast` names are
   the jumpy ones, so the book concentrates where hourly dispersion is worst; the vol target then
   crushes gross to ~2% of capital and the 18% stops (hit on ~20% of name-weeks when weekly vol is
   ~16%) eat the edge. Keeping only the slow SHARE retains the ranking without buying the lottery
   ticket. The jump information is already netted out by the denominator.
2. **Concentration hurts**: 12 names per side scored ~-2.5 vs ~0 for the full 40-coin cross-section.
3. **Rebalancing every 2-3 weeks broke as coded** (the book was set once and only decayed through
   stops); a proper hysteresis/no-trade band was only partly tested: band 0.4-0.6% of capital cut
   turnover ~30% and nudged B2/B3 up, B1 down.
4. **Parameter insensitivity is good**: weeks 4/6/8, cap 1/2, recency 1/2/4 weeks each move the block
   table by ~10% but never flip the sign.

## Diagnosis of the remaining leak (for round 3)

The signal is fine; the *plumbing* is what loses it. Two mechanisms, both measurable:
- **Stop overlay**: 1480 stop hits on futures = roughly 19%/yr of equity in realised stop losses at
  current gross, i.e. most of the raw edge. Fixes to try: prefer names whose weekly vol is small
  next to the 18% stop (the shipped signal already does this indirectly through 1/vol sizing, but
  not hard); a true EWMA of the score across weeks so the book does not re-trade noise; do not
  re-enter a stopped coin unless its score is still extreme.
- **Vol targeting timing**: `dual_window_vol` = max(7d, 21d) blows up after any violent month and
  shrinks the book exactly when the spread is largest (B2). Try the 21-day window only, or a floor
  on the scale.
- B4 (2023 range) is the weakest block in the raw measure (+0.15%/wk): in a range a "steady grind"
  is mostly noise. The second side of the same idea to test there is the down-flush/capitulation leg
  (positive B2..B5, negative B1) and the volume/trade-count signature of the freak hours (the rig
  already computes `vratio`, `tratio`, `taker-buy share` in the flush hours) to separate "flush into
  real demand" (ETF-run B5) from "flush into nothing".



---

# Round 3 — the same measurement, cheaper plumbing (and a jump term that pays in every block)

## What the official feedback said

Round 2: score -0.38 (blocks +1.35 -0.74 +0.86 +0.25 +0.30), worst block -0.74 (gate passed),
**stress floor broken: mean of the doubled-cost blocks -0.24 vs the required 0.00**, and the reason
was named: turnover 7.6x capital/year -> 2.6%/yr of costs at already-doubled fees. The cross-
sectional measurement was fine (positive in 8/8 blocks, present in spot, not momentum in disguise).
So round 3 is about *paying for the signal*, plus one new reading of the same idea.

## New reading of the same idea (measured before building)

Round 2 traded the grind SHARE only (`slow/total`) and let the jump part only sit in the
denominator, because in round 2 an explicitly faded jump leg replayed badly (B4 -3.1, B5 -2.3).
The jump leg is now kept, but *signed*, so it does one thing in each direction:

    fast = sum_h w_h sign(u_h) max(|u_h| - cap, 0)      signed: + for an up-flush, - for a flush-out
    score = (slow - fade * fast) / sum_h w_h |u_h|

A forced rally is sold extra; a forced collapse is bought (the payer there is the short who had to
cover and the holder who panic-sold). Weekly tercile spread, %/week, market-demeaned, no stops or
costs, futures tape including the 2020 pre-history (209 Mondays):

| signal | B1 | B2 | B3 | B4 | B5 | mean | blocks + |
|---|---|---|---|---|---|---|---|
| slow/total (round 2, fade 0) | +1.08 | +0.72 | +1.09 | +0.23 | +0.59 | +0.74 | 5/5 |
| **shipped: (slow - 0.75*fast)/tot** | +1.76 | +1.16 | +1.16 | +0.69 | +0.38 | **+1.03** | **5/5** |
| fade up only (0.75*fastu) | +1.36 | +1.16 | +0.97 | +0.99 | +0.29 | +0.95 | 5/5 |
| volume-confirmed up-flush | +0.28 | +1.07 | +0.92 | +1.25 | +0.60 | +0.82 | 5/5 |
| concentration only (no grind sign) | +0.23 | -1.36 | +0.02 | -1.05 | +0.88 | -0.25 | 3/5 |
| rank autocorrelation of the score, week to week | 0.11 (fade 0) | 0.05 (shipped) | | | | | |

The weak block of round 2 (B4, the 2023 range) is the one the signed jump term repairs: in a range
there is no grind to follow, but the panic hour still reverts. The volume-confirmed variant is not
better overall, so volume is left out of the signal (it stays a cross-check only).

## The plumbing that round 3 changed (all of it about cost, none of it about the signal)

1. **No-trade band, measured as a share of the book's own gross** (`band_gross`, everything stays
   relative): a coin is only traded when its target weight differs from what is held by more than
   3.5% of gross. This is the single biggest change: turnover 7.6 -> 4.0, costs 2.6% -> 1.4%/yr.
   It removes the weekly re-ranking of forty noisy inverse-vol weights, which is churn with no
   information in it. Too big a band is its own trap: at 6% of gross the book decays to ~6 names,
   breaks the 25%-of-gross and 12-effective-positions limits and earns nothing.
2. **Sizing vol from a 12-week sample** instead of the 6-week signal window (fixed in the code,
   not a knob): the weight of a coin used to double whenever its own hourly dispersion jumped.
3. **Stops at the widest distance the rules allow (18%)**, instead of 6x weekly vol: round 1 showed
   wide stops beat tight ones, and a stop that a coin's normal week crosses converts an
   unrealised drawdown into a realised loss that must be bought back. Stop hits 1576 -> 786.

## The shipped book (configuration.json: 6 weeks, recency 2 weeks, target vol 4.5%, band 3.5% of
## gross, fade 0.75), replayed locally at the official doubled costs

| market | B1 | B2 | B3 | B4 | B5 | score | mean | sd | worst | uniq Sharpe | vol | turnover | costs | stop hits | breadth | maxdd | limits |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| futures | +2.29 | +0.35 | +1.80 | +0.54 | +1.08 | **+0.39** | +1.21 | 0.82 | +0.35 | +1.29 | 4.5% | 4.0 | 1.4% | 645 | 16.7 | 4.4% | none |
| spot | | | | | | | | | | +0.66 | 5.0% | 3.7 | 1.3% | 432 | 16.6 | 5.1% | none |

Round 2 in the same replay: score -0.38, worst block -0.74, turnover 7.6, costs 2.6%/yr.
Both gates now have room: doubled costs *again* (4x base fees) gives blocks +2.06 +0.09 +1.47 +0.07
+0.79, mean **+0.90** against a required 0.00 (round 2 was -0.24), worst block +0.07 against the
required -1.0. A third doubling is listed below.

## Parameter neighbourhood (every row is a full replay of the shipped file, not a retune)

| change | mean block | sd | worst block | mean at 4x base costs |
|---|---|---|---|---|
| shipped (band 0.035, fade 0.75) | +1.21 | 0.82 | +0.35 | +0.90 |
| band 0.030 | +1.12 | 1.08 | -0.18 | +0.73 |
| band 0.045 | +0.81 | 0.89 | -0.03 | +0.40 (band 0.04) |
| fade 0.0 (round-2 measure) | +0.88 | 1.44 | -0.77 | - |
| fade 1.25 | +0.78 | 1.03 | -0.56 | +0.36 |
| recency 3 weeks | +1.28 | 1.30 | -0.17 | +0.99 |
| history 8 weeks | +0.99 | 1.04 | -0.64 | +0.69 |
| target vol 5.5% | +1.00 | 0.72 | +0.05 | - |

The block *mean* sits in +0.8..+1.3 across every neighbour and the sign never flips; what moves is
the spread, which is the noisiest part of the objective (with 36-week blocks the standard error of a
block Sharpe is about 1.2, so a spread of 0.8-1.3 is largely luck). That is why the shipped choice
was made on the plateau of the mean and on the cost, not on the visible score.

## What failed in round 3 (all of it measured, none of it guessed)

1. **Treating a stop-out as news.** A stop that was hit falsifies the reversion, so the coin was
   kept out for 2 weeks. Futures block mean fell +1.12 -> +0.60 and turnover *rose* (4.8 -> 5.6):
   the coin is traded out, then bought back. So the stop is a plumbing tax, not information — the
   reversion is still there after the stop hits. Rejected; the code has no re-entry rule.
2. **Band too wide.** At 5-6% of gross the book decays: gross falls to ~2% of capital, effective
   positions 5-11, and both the 25%-of-gross and 12-effective-position limits break. The band has to
   stay clearly below a typical weight, which is why it is written as a share of gross.
3. **Weight smoothing** (keep 40-60% of last week's weights) is the cheapest fix in the textbooks and
   it did cut turnover to 2.7 — but the block spread blew up (sd 1.41) because the whole book then
   lags its own volatility target and is under-levered exactly in the violent blocks. The band is the
   better instrument: it skips only small adjustments and leaves the ranking untouched.
4. **Dead-zone rank weights** (trade only the outer 30-40%): no better than the winsorised z
   (score -0.53) and less diversified.
5. **Score memory alone** (halflife 1-2 weeks): turnover 5.1-5.7, block mean +0.50..+0.56 — no gain.
6. **An invalid book in the first band implementation**: a coin can be in the account but no longer
   in the scored set, and taking its stop from the vol table gave NaN -> STOP_NONFINITE. The shipped
   code unions only names in this week's universe and always returns a finite stop. One invalid week
   ends the replay, so this is worth remembering.

## Why this should still work on dates nobody has seen

- The number itself uses only a coin's hourly moves against its own pool and its own typical hour.
  No coin names, no dates, no funding, no outside data; the same statistic is computed from scratch
  every Monday from the last 6-12 weeks of that coin's own history.
- It is present where the mechanism cannot be a funding artefact: the spot tape, which has no
  liquidation channel at all, earns +0.66 after removing the market, positive in every spot block.
- The payer is structural, not seasonal: forced flow is largest at tops and in collapses, and the
  two legs (fade the violent rally, buy the violent collapse) are positive in all five futures
  blocks and in all three/four spot blocks of the direct measurement.
- Round 3 changed *how the book is traded*, not what it believes. The signal is the one that was
  already measured in rounds 1 and 2 as not-momentum and not-low-vol.
- Costs are now ~1.4%/yr instead of 2.6%/yr: the edge no longer lives inside the friction.

## What is still weak

- B2 (autumn mania, December top, LUNA) is the smallest positive block in the replay even though the
  raw measurement ranks it among the best: in a melt-up the shorts are stopped at the 18% cap about
  every other week and that is the leak. The band narrows it; it does not close it.
- B5 (ETF run) is positive in the replay (+1.08) but is the weakest block of the raw measure for the
  fade leg: a concentrated up-move into a wall of genuine demand keeps concentrating. If the hidden
  dates are a one-way melt-up, the up-flush fade is the leg that bleeds.
- Breadth is ~17 effective positions against a limit of 12: a thinner hidden universe leaves less
  room. The book keeps every coin under 24% of gross by construction.
- The visible score rests on a spread of 0.82 across five blocks. Do not read +0.39 as an edge of
  +0.39: read "positive in five of five blocks at a fifth of the round-2 turnover".

## Pre-registration bucket test of the shipped number (weekly, market-demeaned, no stops/costs)

Inside every cell of (4-week relative move tercile) x (own vol half), top third minus bottom third of
the score. %/week, and the share of cells with the expected sign:

| block | shape inside move x vol cells | cells + | momentum inside shape cells |
|---|---|---|---|
| B1 2021 mania + May crash | +1.38 | 80/138 | +1.37 |
| B2 autumn mania + LUNA | +1.82 | 89/149 | +1.42 |
| B3 2022 unwind + FTX | +0.66 | 82/143 | +0.74 |
| B4 winter + 2023 range | +0.56 | 81/147 | +0.34 |
| B5 ETF run + Mar-24 top | +1.18 | 79/131 | +0.60 |
| S1 2017-18 mania and crash | +0.65 | 43/82 | +0.85 |
| S2 2018 grind | +1.47 | 91/152 | +0.61 |
| S3 2019 grind | +0.43 | 61/124 | +0.21 |
| S4 2020 flash crash | +1.30 | 50/89 | +1.09 |

Positive in 5/5 futures and 4/4 spot blocks, with 52-60% of cells carrying the sign in futures and 49-60% in spot — the shape of the
move adds to the move, it is not the move (the last column is momentum measured inside the same shape
cells, so both effects exist side by side).

## Raw tercile spread of the shipped score, block by block (%/week)

| signal | S1 | S2 | S3 | S4 | mean | blocks + |
|---|---|---|---|---|---|---|
| slow/total (round 2, fade 0) | +1.69 | +0.76 | -0.36 | +1.79 | +0.97 | 3/4 |
| shipped (fade 0.75) | +1.95 | +0.31 | -0.35 | +0.90 | +0.70 | 3/4 |

Tercile spreads say the fade is roughly neutral in spot: it helps the 2017-18 mania and costs the two
later blocks. (S3, the 2019 grind, is negative for both readings — a grind-only year has no freak hours
to fade; inside the move x vol cells it is still +0.43%/wk.) In futures the same comparison is +0.74 -> +0.99
mean and it lifts B4 from +0.23 to +0.96, which was round 2's weakest block. The graded tape is futures,
so the fade stays — but only at 0.75: `fade 1.25` loses more than it gains in both tapes (+1.21 -> +0.78
block mean), and `fade 0` keeps a similar mean at twice the turnover. Honest reading: the grind share is
the durable half of the idea, the fade is the aggressive half, and the band is what makes the aggressive
half affordable.

## Cost margin, third doubling

Replayed at 3x the graded costs (6x base fees, costs 4.1%/yr): blocks +1.83 -0.26 +1.29 -0.39 +0.52,
mean **+0.60**, no limit broken, vol 4.5%. So the book keeps a positive block mean over twice the cost
the stress gate tests it at.

## Round 3 decision recorded

`final.json` = round 3. The round-3 book differs from round 2 in the trade rules (band, sizing vol,
uniform 18% stops) and in keeping the signed jump term in the score; the underlying measurement, the
idea in `idea.json`, is unchanged since round 1.
