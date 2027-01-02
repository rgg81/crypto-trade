# NOTES — round 3: swept stops, and the fuel the ratio was hiding

Round-2 verdict (feedback.md): score -0.11, eras +0.39 / +0.80 / +2.49 / -0.27 / +1.19, futures
unique +0.87, spot unique -0.43, spot volatility 3.8% (aim 5.5%). No flag about moving like
another team. Round 3 was spent on the one era that was negative and on the reason a measure can
be positive in a rank study and dead in a season: **the winter/range after FTX (era 4)**.

## The round-3 change (a new way to measure the same idea, not a knob)

The score is a RATIO: net spent travel / total excursion travel. A coin that has swept almost
nothing still gets a ratio, and that ratio is decided by one or two hours of noise. In a busy
season the noise is drowned out; in a dead range the whole ranking *is* the noise — which is
exactly what era 4 looked like in the round-2 leg study (+0.26%/wk rank spread, IC -0.03).

Fix, taken from the idea itself: **no swept fuel, no trade.** The ratio is multiplied by the
coin's own excursion travel relative to the pool's median travel, capped at 2x, so it gates rather
than sizes. Everything stays relative — own hourly range, own dollar norm, pool median. Nothing
names a coin, a date, a price or funding.

Lane book = spent-leg ratio x fuel gate, vintage ladder hold 6, per_side 5, band 336, look 336,
volatility 5.5%, band-level stops, persistence release, scale deadband. Official kit, doubled
costs, futures, per era:

| book | e1 | e2 | e3 | e4 | e5 | mean | worst | score | stress mean |
|---|---|---|---|---|---|---|---|---|---|
| round 2 (ratio only, per_side 4) | +0.39 | +0.80 | +2.49 | **-0.27** | +1.19 | +0.92 | -0.27 | **-0.11** | +0.55 |
| round 3 (+ fuel gate, per_side 5) | +0.86 | +0.92 | +2.48 | **+0.53** | +1.81 | +1.32 | **+0.53** | **+0.52** | **+0.95** |

At stress (4x base costs) the round-3 book is [0.63, 0.63, 2.11, -0.01, 1.39], mean +0.95, worst
-0.01, score +0.13 (lab/g28) — the edge is not thinner than the friction it pays. Futures: unique
Sharpe +1.25, volatility 4.65%, drawdown 6.1%, turnover 4.8/yr, costs 1.69%/yr, beta -0.005,
breadth 15.2, largest coin 18.2% of invested (ceiling 25%), 0 invalid weeks, no limit broken.

## What else I measured this round, and rejected

1. **Recency decay of the accumulator** (halflife 336/672 h instead of a flat 336-h sum). The rank
   study improved a lot (lab/g18: net spent at a 6-week clock +4.01%/wk, 5/5 eras, biggest block
   29%; the spent-up leg alone +5.68%/wk, 5/5 eras). The book got *worse* in every test
   (lab/g21, g25: score -0.84 / -0.72 / -0.69, era 4 down to -1.85). A fresher score churns the
   ladder and, in a dead range, chases noise with more conviction. **Rejected.** The study does say
   the effect lives out to 6 weeks, and `hold: 6` puts the average position age there without
   changing the measure.
2. **Stop-pool density** (weight the spent leg by log1p(number of band hours that printed within
   half a range of the swept level — a level tested many times is where more stops hang). Weaker
   and less consistent than the plain spent leg (lab/g17: +1.47%/wk, 4/5 eras vs +1.71, 5/5).
   **Rejected.**
3. **Return-depth gate** (`rmin`: the close must come 0.3/0.6/1.0 of a range back *inside* the
   level for the hour to count — my coil-under-resistance hypothesis for the rally quarters).
   Monotone worse as it tightens (lab/g23: rmin 0.6 -> mean -0.05, score -1.25). **Rejected**, and
   informative: a hair of hand-back is as good as a deep return, so the payer is the pierce-and-
   return itself, not the depth of the return.
4. **The taker-aggression channel** (`taker_buy_quote_volume`: a stop is a market order, so the
   dollars that take a level are the forced flow; weight spent travel by the imbalance in the
   sweep direction — raw, relative to the coin's own norm, hard gate, square root). Every variant
   weaker and more concentrated than the plain money-weighted spent leg (lab/g20: +0.39..+1.36%/wk
   vs +1.63 with 5/5 eras). **Rejected**: at one-hour resolution the channel adds nothing to the
   price/tape channels already in the measure.
5. **Split legs / one-sided weighting** (pick longs by the spent-down leg, shorts by the spent-up
   leg; or down-weight the long leg to 0.5). Both worse (lab/g25: score -0.04, -0.60). The netted
   ratio already carries the relative information of the two sides. **Rejected.**
6. **The kept legs, a third time**: at the 6-week clock kept-up faded is -2.28%/wk (3/5 eras) and
   kept-down -2.31 (3/5), and any blend containing them concentrates in one era (lab/g18 `net_all`:
   57-68% of the mean in a single era). Still dead. **Not used.**

## Parameter neighbourhood (lab/g24-g26, doubled costs, futures eras)

fuel 0.5 -> -0.38 | **1.0 -> +0.52** | 1.5 -> +0.19 (per_side 5); per_side 4 -> 0.00 | **5 -> +0.52**
| 6 -> +0.21 (fuel 1.0); hold 5 -> +0.17 | **6 -> +0.52** | 8 -> +0.37; look 252 -> +0.29 |
**336 -> +0.52** | 504 -> -0.82; with the gate on, band 168 -> -0.05 (mean +0.74, *all five eras
positive*, worst +0.30) and band 504 -> -0.34 (era 2 -0.56), so the visible level wants to be the
1-2 week extreme, not the 3-week one; volatility target 0.065 -> +0.33 (drawdown 7.5%, no better).
Four or five eras positive and a mean around +1 survive every neighbour except `look: 504`; the
level of the score moves, the sign does not. Honest reading: this is a 2-4-week accumulator read on
a 4-6-week clock — a 7-week accumulator stops describing sweeps of a visible level and starts
describing the trend, and the book then loses era 2 and era 4.

## Why this should hold on dates nobody has seen

The payer is structural and self-replenishing: a stop must execute at a price its owner did not
choose, it hangs a hair past a level every chart shows (the coin's own recent highs and lows), and
new levered entrants re-hang them every week — in manias, collapses and dead ranges alike. A
pierce that the hour hands back marks a completed liquidation of that pool: the forced flow that
filled it was the last buyer or seller of that leg, so the excursion comes home over the following
weeks, and the stopped-out crowd pays the round trip a second time when it re-enters. The measure
uses only the intra-hour high/low against the coin's own band extreme, in the coin's own ranges and
dollars, and the round-3 gate is a ratio to the pool's median — so a hidden period with different
coins, levels and volatility changes no constant. What round 3 added is the part of the sentence
that was only a metaphor before: *no fuel* is now a term in the code, and it is what removed the
negative season.

## Known risks, plainly

* Era 3 (2022 unwind + FTX) still carries +2.48 of the +6.60 summed block Sharpe (38%); the mean of
  the other four eras is +1.03, all positive, so no block is a single season's accident — but the
  concentration is real and the metric punishes it.
* Spot 2018-2020 stays negative (unique -0.51; by quarter type crash +0.58, flat -0.28, rally
  -3.41; volatility 3.9%): after a deep collapse the up-sweeps that come home keep going, and the
  fuel gate did not fix the two spot rally quarters. The graded hidden period is futures; this is
  the honest failure side of the idea.
* `look` beyond ~6 weeks breaks the book; the measure is tied to a 2-4-week accumulator.
* Breadth 15.2 against a floor of 12 and largest coin 18% of invested against a 25% ceiling are
  thinner than I would like; both come from 5 names per side on a 6-deep ladder with overlaps.

## Files
* `strategy.py` — round-3 book. Five configuration numbers: band, look, per_side, hold, volatility.
* `configuration.json` — band 336, look 336, per_side 5, hold 6, volatility 0.055.
* `final.json` — `{"round": 3}` (this is the book entered in the hidden periods).
* `lab/run13.py` + `lab/g17_measures_fut.txt` — six writings of the measure (pool, decay, depth,
  excursion-home, pool x return).
* `lab/run14.py` + `lab/g18_legs_decay_fut.txt` — per-leg x per-clock study (the 6-week result).
* `lab/run15.py` + `lab/g20_aggr_fut.txt` — taker-aggression channel (rejected).
* `lab/run16.py`, `lab/run17.py` + `lab/g22_fuel_fut.txt` — fuel form (ratio / amount / ratio x fuel)
  and return-depth study.
* `lab/strat3.py`, `lab/tune4.py` — development book with the lab-only switches + grid harness;
  `lab/g21`, `g23`, `g24`, `g25`, `g26` — the grids quoted above.
* `lab/g27_final_official.txt` — official-kit replay of the submitted book, both markets.
* `lab/g28_final_stress.txt` — the submitted book at 4x base costs.
* `lab/g30_band_fut.txt` — the gated band/volatility neighbourhood quoted above.

---

# Round 2 (kept for provenance)

Score went -1.62 -> -0.11. What round 2 established and round 3 did not change:
1. **Leg study** (lab/run12.py -> lab/g2_legs_fut.txt): only the SPENT legs pay. spent-up SHORT
   +1.87%/wk, 5/5 eras, 12/14 blocks; spent-down LONG +1.49%/wk, 4/5, 11/14; kept-up +0.04, 2/5;
   kept-down -0.13, 2/5. The "scored with it" (trend) half of the round-1 idea is dead.
2. **Vintage ladder with persistence release**: each Monday a cohort of the top/bottom per_side
   scores is funded with 1/hold of each side; an entry is released the week its own score flips
   sign and ages out at `hold` weeks. Biggest single book improvement (mean +0.11 -> +0.51).
3. **Stops at the band level the mechanism points at**, clipped to [3%, 18%], never a fixed price:
   mech mean +0.51 / worst -0.20 vs flat-18% mean -0.36 / worst -1.33.
4. **Vol-scale deadband** (shrink on 0.04, grow on 0.12): turnover 6.8 -> ~5.0/yr, costs 2.4% ->
   ~1.7%/yr. Weekly re-scaling, not the ladder entries, was the largest hidden churn.
5. **Gentle drawdown scale** (soft 5%, hard 11%, floor 0.35) — round 1's 0.2 floor is why its
   measured volatility was 3.6% on a 5.5% target.
Round-1 construction lives in `lab/strategy_r1.py`; do not resurrect it. `idea.json` unchanged.
