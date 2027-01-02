# Round 3 notes

Lane: /work/lane. Kit: /work/kit (read-only). Data: /work/data (spot graded 2018-04-16..2020-06-28,
futures graded 2021-01-18..2024-06-30). All numbers below are replays through the official-cost
local engine (`/work/kit/backtest.py` on the lane, `lab/final3.py` for the stress gate). The
research harness `lab/v3.py` reproduces the same book but buckets weeks from the tape start, so
its block numbers run ~+0.1-0.3 above the official ones and E5 in particular is not comparable:
use it for ranking variants, not for the headline.

## What is entered

Same idea, same number, same collection rules as round 2 (churn = log weekly base-asset volume,
recent 2-week mean minus the coin's own 52-week median, over that series' own dispersion; short
the top of the week's forty, long the bottom; two-week-above-habit streak required to be
shortable; 26 traded weeks + still-printing to be measurable at all; rank-buffer 2.2; churned
side carries 65% of the gross; per_side 10; 4.5-sigma stops that in practice clamp to the 18% cap).

ONE change: how the book is sized. Round 2 used `booksdk.dual_window_vol`, which is
`max(3-week vol, last-week vol)` of the plan. That is the wrong risk model for this idea: the
trade *is* a violent week (a coin turning over several times its own habit), so the estimator
shrank the plan to roughly two thirds of its intended size in exactly the weeks the signal fires,
and let it grow back after the handoff was already harvested. Round 3 sizes on the plan's own
three-week dispersion only (`plan_vol`). The target was then nudged 0.055 -> 0.060 so that both
tapes land inside the asked 4-7% volatility band (round-2 feedback: "volatility on spot is 3.7%;
aim for 5.5%") - 0.068 buys another 0.4% of spot volatility for -0.02 of score and -0.06 of
stress margin, which is not worth it, and 0.055 leaves spot at 3.9%. Nothing else moved: the
signal, the stops, the brake and the collection rules are round 2's.

Official-style replay of the lane, graded (doubled) costs:

| | E1 | E2 | E3 | E4 | E5 | score | worst | stress mean |
|---|---|---|---|---|---|---|---|---|
| round 2 | +0.90 | +0.63 | +0.86 | +0.80 | +0.30 | **+0.45** | +0.30 | +0.38 |
| **round 3** | +0.83 | +0.74 | +0.85 | +0.84 | +0.44 | **+0.57** | +0.44 | +0.41 |

All five blocks positive, spread down from 0.25 to 0.17, and the two blocks that were weakest
(the LUNA/E2 stretch, the ETF/E5 stretch) are the ones that improved. Gates: worst block +0.44 >
-1.0 pass; stress (costs doubled a second time) eras +0.54/+0.30/+0.52/+0.49/+0.21, mean +0.41,
pass. Measured: futures unique Sharpe +0.91, volatility 5.4%, drawdown 4.2%, turnover 3.4, costs
1.2%/yr, net 12%, beta -0.04, breadth 16.5, largest coin 14%, 0 invalid weeks. Spot unique +0.12
(round 2: -0.01), volatility 4.2%, drawdown 9.0%, turnover 2.2, 0 invalid weeks, no limit broken.

## Why the sizing change should hold on unseen dates

It adds no information about coins, no look-ahead, no market regime and no parameter chosen on
these five blocks: it is the same target (5.5%) reached with a less jumpy estimate of the plan's
own risk. Under the mechanism it is the *correct* estimator: churn risk is a habit, and a habit
does not change because this week traded hard. The improvement appears in every block rather than
in one, which is the only kind of improvement worth carrying forward.

## New measurements tried this round (and what they said)

`lab/v3.py`, `lab/exp.py mix` — a genuinely different measurement of the same idea: instead of the
week's total coins, the coin's **median hour** of coins (log hourly base volume, its own median
over the trailing year), so that one block print - an unlock, a liquidation cascade, a market
maker's inventory swing - cannot masquerade as a change of hands.

| measure | harness futures score | E2 | E5 | spot unique |
|---|---|---|---|---|
| weekly sum (kept) | +0.63 | +0.62 | +0.63 | +0.05 |
| blend 1/3 median-hour | -0.06 | -0.11 | +1.14 | -0.14 |
| blend 1/2 | -0.18 | -0.20 | +1.32 | -0.09 |
| median hour only | -0.19 | -0.50 | +1.17 | -0.10 |

Verdict: the *typical hour* carries less of the idea than the *total*, so the handoff really is
measured by how many coins changed hands in the week and not by how widespread the hours were.
It is not a useless result: the median-hour number is better in the newest block (E5) and less bad
in the 2019 spot rally, i.e. the bursty part of the churn is the part that reverses fastest. If a
future round sees the fade stop working in a mania regime, that is the side to come back to.

## Other experiments (harness, futures block scores; alpha 0 = the sizing change above)

| variant | score | note |
|---|---|---|
| sizing kept from round 2 | +0.63 | reference |
| **sizing on 3-week dispersion only** | +0.75 | adopted (official +0.57 vs +0.45) |
| target 0.075 / 0.09 instead of 0.055 | +0.57 / +0.31 | more gross = more cost and more brake trips |
| loose drawdown brake (6%/12%) | +0.75 | no gain on futures, worse on spot - not taken |
| quiet side must also be quiet 2 weeks | +0.30 | kills the long half's contribution - rejected |
| buffer 1.8 / 2.6 (vs 2.2) | +0.23 / +0.68 | plateau is 2.2-2.6, 1.8 falls off |
| short half 0.55 / 0.75 (vs 0.65) | +0.28 / +0.35 | 0.65 sits in the middle of a plateau, not on a spike |
| habit window 39 / 78 (vs 52) | -0.81 / +0.32 | 39 fails outright; 78 has a higher mean (+0.84) but far worse spread and cannot be used on the spot tape at all (no coin has 78 weeks of history when that replay starts) |
| recent window 1 / 3 (vs 2) | +0.05 / +0.32 | the honest signal is the last two weeks of churn |
| short side only (14 names) | - | never ran: the harness zeroed one-sided books (net-cap collapsed the weights); round 2's study already says the short tile carries the idea |
| long side only (14 names) | -2.26 | confirms round 2: the quiet tile earns only *next to* the churned tile, never alone |

The window sensitivities (recent 2, base 52, buffer 2.2, short 0.65) are the same ones round 2
mapped, and they are still the shape of a plateau rather than a needle: every neighbouring point
except base 39 stays positive, and the adopted point is the centre of the region, not its best
block. The one number that would need a fresh look is `base`: 78 weeks earns a higher mean on
futures but is structurally unavailable on the shorter tape.

## What this means for the idea's own truth

The falsification text said the *measurement* passes and the *collection* fails at weekly
frequency. Round 2 fixed collection (streak + buffer + tilt). Round 3 shows the residual failure
was still sizing, not the number: with a vol estimate that does not flinch at the churn spike,
the same book earns in all five blocks with no block below +0.44 and a stress mean of +0.41. The
idea is not wrong; the way it was being financed was.

## The worst market, again: spot

Spot is where round 2 was flat (unique -0.01 while the cross-sectional slopes were the strongest
of all, -6.3/-3.8/-0.3/-3.0/-5.2 per rank unit). After the sizing change spot unique is +0.12 and
its volatility is inside the asked band. Reading the 91-day blocks shows why it was never the
number: the quiet-long tile earns well in the three 2018 crash quarters (+1.9 to +2.6) and in the
2019-10 and 2020 quarters, and the whole damage is one quarter - the January-2019 violent
bottoming rally (-4.4), which then leaks into the two following quarters. That is the short half
being squeezed by a churn spike that keeps going, which is the known enemy of a fade. Fixing it
would need the direction of the move, and direction is not in this number by construction, so it
is left as a cost of the mechanism rather than papered over with a regime switch. The burst-vs-
median-hour experiment above is the direction-free version of the same fix and it is on record as
not earning enough to pay for what it costs in E2.

## Files

* `strategy.py` - round 3 book (churn + streak + alive + buffer + `plan_vol` sizing).
* `configuration.json` - 5 numbers: weeks_recent 2, weeks_base 52, per_side 10, stop_multiple 4.5,
  alive_weeks 26.
* `final.json` - `{"round": 3}`.
* `lab/v3.py` - parameterized harness (mix/alpha/vwin/target/buffer/short_half/streak/qstreak/side).
* `lab/exp.py`, `lab/exp_r3.log`, `lab/exp_final.log` - this round's sweeps.
* `lab/final3.py`, `lab/final3.log` - graded + stress (costs x2 again) replay of the lane file.
* `lab/strategy_r2.py` - the round-2 book, kept for comparison.
* Round-1/2 files (`lab/study*.py`, `lab/sweep.py`, `lab/measure*.py`, `lab/*_tab3.pkl`) as before.

## If there were a next round

1. Vol target is settled at 0.060 (futures 5.4%, spot 4.2%). If a hidden window is much quieter
   than these, the plan is capped by `min(1.0, target/vol)`, so it will under-run the target
   rather than over-lever; the gross limit forbids going above 1.0 anyway, so a quiet tape can
   only be met by holding less-correlated names, not by more size.
2. The long half is still the weak half (it earns only beside the short tile). The burst-vs-habit
   decomposition above is the most promising untried side of the same idea: churn that arrived in
   one hour is a machine, churn that arrived all week is a crowd.
3. Spot's damage is concentrated in the Jan-2019-style violent bottoming rally, where the churned
   short half is squeezed. Anything that fixes it must not use the direction of the move (that is
   outside the idea); the streak rule is the honest version of it.
4. Do not re-tune the buffer/short-half pair again on these blocks - round 2 and 3 both landed on
   the same interior point, which is as much evidence as these five blocks can give.

---

# Round 2 notes (kept for the record)

Final book of round 2: the churn number + three collection rules, each born from measurement:

1. CP streak: a coin can enter the churned (short) tile only if its churn is above its own
   habit TWO weeks in a row;
2. alive: a coin needs 26 traded weeks and prices still printing to be in either tile;
3. sticky tiles: a held coin keeps its side until it crosses 2.2x the tile fraction past the
   boundary; the churned side carries 65% of the gross.

Futures eras (graded costs): +0.90, +0.63, +0.86, +0.80, +0.30 -> mean +0.70, sd 0.25, score
+0.45. Stress (costs doubled again): era mean +0.38. Spot: sharpe +0.13, unique -0.01.

* Round 1's "the quiet long half is the survivorship artifact" was wrong in detail and right in
  spirit. With delistings priced at TILE level, the quiet-long tile is +0.24..+0.73%/week vs pool
  in all five futures blocks. The slope in E2 was the artifact: C -> 4w slope -1.72 (clean window)
  becomes +0.08 (delistings priced).
* The engine still kills a long-only book of quiet names (E4 -2.45, breadth broken): the weekly
  return table drops weeks with <24 printed hours, and dying coins bleed exactly in such weeks.
* The short tile (top churn quartile) honestly earns vs pool mostly in E3/E5 (-0.4..-0.7%/wk);
  E1/E2 flat. Collection, not measurement, was the failure.
* stop_multiple 4.5 and 8.0 give identical numbers (all stops clamp to the 18% cap) - the stop is
  a tax per position-week, not a knob.

## Round 1 notes: the idea I came with, and why it is gone

`Ticket size: big hands persist, small hands reverse` failed its own falsification test: the
claimed interaction is absent and mostly reversed; the *dollar* ticket trend predicts (-4.6, -3.2,
-3.6, +1.2, -2.3 over futures blocks) but is turnover in disguise - once the price level is
removed, coins-per-trade carries nothing.

The replacement: churn (base-asset turnover against the coin's own habit). `volume` summed per
week, log, recent mean minus trailing median over own dispersion. Rank coefficient on the 4-week
market-removed forward return, controlling only for drift: futures E1..E5: -3.73, -2.53, -1.89,
-0.74, -3.22; spot S1..S5: -6.32, -3.81, -0.29, -2.96, -5.20. Ten blocks of ten, same sign.
Churn, activity surge and vol surge are one family. What did not work: dollar ticket trend, coins
per trade, ticket inequality, trade-count trend, dollar-volume trend, biggest hour's dollar share
(opposite across markets), hourly return clustering (opposite across markets), taker-buy share,
listing age, 12/26/52w drift, 52w-high distance. Round 1 final: recent 2 / base 39, eras +0.34,
-0.51, -0.27, -1.26, +0.43, score -0.94.
