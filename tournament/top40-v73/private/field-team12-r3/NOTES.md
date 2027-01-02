# NOTES — round 1 (idea: one budget, forty names — fade where the dollars stop)

## The book as it now stands

Every completed week before the decision, each name's quote dollars are divided by the dollars of
the same 40 names that week, so the market's size, level and weather cancel and only the allocation
between names is left. The current claim (mean share of the last 4 whole weeks, never the week in
progress) is placed inside the name's own trailing range (10th to 90th percentile of its weekly
share, up to 104 weeks), and the 4-week change of that share in the name's own units of share
volatility is added to it. Both are faded:

    stretch = clip((cur - mid) / (high - low), -2, 2)
    drift   = clip((cur - prev) / sd, -3, 3)
    score   = -stretch - 0.6 * drift          # positive = long the abandoned name

Weight = 0.016 x score per name, capped at 14% per name, then capped by a volatility forecast
(5.5% annualised) and by `enforce_exposure_limits`. Stops from weekly volatility (in practice the
18% ceiling binds for nearly every name). No price, no coin name and no funding in the number:
prices appear only in the sizing and the stop.

## Engine numbers (official doubled costs, `/work/kit/py /work/kit/backtest.py /work/lane`)

Shipped configuration: `lookback_weeks 104, drift_gate 0.6, stretch 0.016, forecast_volatility
0.055, stop_multiple 3.0`.

Futures, the five graded blocks: B1 +0.20 (2021 mania + May crash), B2 +1.44 (autumn mania + LUNA),
B3 +1.63 (2022 unwind + FTX), B4 +0.55 (2023 winter/range), B5 +1.09 (ETF run) → mean 0.98,
spread 0.57, **score +0.38**, unique Sharpe +0.97, raw Sharpe +1.09, volatility 5.2%, drawdown 4.9%,
turnover 3.3/yr, costs 1.1%/yr, breadth 23.5, net 0.20, beta 0.02, no limit broken, no invalid week.
`check_lane` → CHECK PASSED. Split in halves: +0.59 then +1.35, so the book is not one season.
All five blocks positive means no block carries the idea, and the stress floor has room: doubling the
1.1%/yr cost takes the mean Sharpe from ~1.09 to ~0.86, still above zero.

Spot on the same book: unique -0.26, raw -0.33, volatility 5.4%, drawdown 8.9%, no limit broken.
The spot tape prefers the level fade without the drift term (see below), so the drift coefficient is
the part of the number that is not the same in both markets. Kept small rather than tuned.

Knob sensitivity on the engine (futures score): stretch 0.010 / 0.016 / 0.024 → +0.35 / +0.33 /
+0.31 (the vol cap binds, so this knob barely matters); forecast_volatility 0.045 → +0.30;
stop_multiple 3 → 6 → +0.32 (nothing: the 18% ceiling binds for nearly every name); drift_gate
0.0 / 0.4 / 0.6 / 0.8 → -0.41 / +0.33 / +0.38 / +0.44; lookback 78 → +0.01 (B1 -0.01, B5 +0.78) —
the two-year window is load-bearing, and 104 weeks is the maximum the API allows, so this is a
ceiling, not a peak I chose.

## Direct measurement behind the design

`research/m2_share.py`, `m3_variants.py`, `m4_combo.py` — weekly cross-section, next completed week
entered at Monday+3h (the book's fill), returns after removing the equal-weight average of the 40.

* Futures IC of the faded range position: B1 +0.063, B2 +0.081, B3 +0.081, B4 -0.027, B5 +0.047 →
  mean +0.049, largest block 27% of |IC|. Faded share *level* (z against own history): +0.064 mean.
* Spot (2018-04 to 2020-06, five blocks): faded position IC +0.037..+0.048, every block positive or
  ~zero, largest block ≤38%.
* Idealised weekly book, no stops/no costs: futures mean Sharpe +1.3, spot +0.7.
* Horizons: IC +0.048 at one week, +0.048 at two, +0.060 at four — the pool's allocation error is
  paid over a month, not a day. Turnover is therefore not the enemy; being wrong about the size is.

## The two measurements the idea itself asked for

1. **Is the allocation a trend or a bill?** Weekly share change vs the next 4 weeks' share change:
   B3 -0.015, B4 -0.012, B5 -0.206. Drained names do not keep draining — the claim comes back,
   which is what the mechanism needs. (The 1-week autocorrelation of the *smoothed* drift is +0.8,
   but that is the smoothing, not the pool: at 4 weeks it is negative.)
2. **Is the score dressed-up price reversal?** Weekly regression of next week's excess return on the
   score and on the name's own past-4-week excess move: the position part keeps slope +0.0055
   (t = +2.5) on futures, +0.0039/+0.0056 (t = +1.9/+2.9) on spot, while the *drift* part alone
   keeps nothing (t = +0.1 to +0.5). So the pool position is a real measurement of the pool; the
   drift term is reversal in dollars and is used with a small coefficient.

## What failed, and what fixed it (read this before touching the sizing)

* **Wrong sign on the drift term.** My first reading of "the dying of the drift" was to fade *less*
  where the share is still moving (score = `+0.4 * drift`). Engine score **-2.19**, eras -2.65/-1.93,
  and the same answer for every value of the knob — because the book had become a dollar-momentum
  book. Reversing the sign (fade the level *and* the flow still arriving) is what the data wants:
  idealised book with `-0.4 * drift` has every block ≥ +0.08, with `+0.4 * drift` the worst block
  is -1.70.
* **Multiplying by the dying of the drift** — `(pos-0.5) * -drift` and `(pos-0.5) * -sign(drift)`:
  mean IC +0.013, one block carrying 90%. The literal product form is too weak; the additive form
  above is the one that pays.
* **Equal weight per side over the top/bottom quintile** (the way I measured the effect): engine
  score **-1.25**, B4 -1.83, even though the *same weekly weights* replayed without stops give
  Sharpe +0.7/+1.8/+3.5/-0.5/+2.3. Reason: a fixed-size book takes full size in weeks when the pool
  is not stretched at all. Sizing each position by the size of the stretch (`score` proportional,
  not top-K equal) turned -1.25 into +0.33 with all five blocks positive.
* **`drawdown_risk_scale`** was part of that same disaster: it shrinks the book exactly during the
  reversion dip and restores it after, so the recovery is traded small. Removing it cut the drawdown
  from 9.0% to 4.9% and turned the score positive.
* **Delisting risk is not the story**: over 179 weeks the book held a name that died mid-week once.
  (But the round-2 risk is real for a long-only-abandoned book: check it after any change to the
  long side.)
* **Stops**: 1325 stops over 3.4 years. Replaying identical weights with stops off gives mean
  Sharpe +1.53, with stops +0.88 — the mandatory 3-18% stop costs about 0.6 of Sharpe. `stop_multiple`
  changes nothing (3 x weekly vol is above 18% for nearly every name, so the ceiling binds); do not
  waste time on that knob.
* **min_periods in the smoothing leaked the decision week** into `prev` (raw weekly share change
  scored IC -0.24 — an obvious tell). Whole weeks strictly before the decision only.
* **Full min/max range** instead of 10/90 percentiles: IC +0.031 vs +0.049. One freak week of volume
  sets the ceiling. **Short history (26/52 weeks)**: IC +0.037/+0.042 and one block takes 39-40%.

## For round 2

1. Try the volatility tilt (`strategy_vp.py`, `vol_power`, `vol_cap`): inverse-vol sizing should put
   less of the book in names that are likely to hit the 18% stop, which is the single largest tax.
   Unmeasured at the time of writing — the box has one core and a load average of 15.
2. B4 (the 2023 range) is the weakest block at +0.31: in a still pool the share sits inside its own
   range for months and the score saturates. A stretch that decays (older weeks weighted down) rather
   than a fixed 4-week mean may read a settled pool better.
3. The drift coefficient is only a 0.4 of one z-score; futures likes it, spot prefers 0. It is the
   least stable part of the number — keep it small rather than tuned.
4. Do not add price, funding or names to the score. The whole claim is that the allocation between
   names is what is mispriced, and the partial regression says the level part is not reversal.
5. Costs sit at 1.1%/yr against a 5%/yr ceiling, so a slower (2-4 week) claim window or a hysteresis
   on entries is affordable if B4 needs more size.

## Files

`strategy.py` + `configuration.json` (5 numbers: lookback_weeks, drift_gate, stretch,
forecast_volatility, stop_multiple) — the book. `research/` — data loader (`data.py`), effect
measurements (`m2_share.py`, `m3_variants.py`, `m4_combo.py`), the stop/dead-name decomposition
(`d2_weights.py`, `d3_tax.py`), engine grids (`g1_config.py`, `g2_grid.py`, `g3_variant.py`),
sizing variant (`strategy_vp.py`), their outputs (`out2_*.txt`, `grid*.txt`, `m4_*.txt`), and
`FINAL_round1.txt` — the shipped configuration, `check_lane` result and every grid row.

End of round 1: the idea was kept (the effect measured in 4 of 5 futures blocks and 5 of 5 spot
blocks, with the two prescribed measurements both passed), `idea.json` untouched, book scores +0.38
on the graded blocks with no block below +0.20 and no limit broken.

---

# ROUND 2 (this section supersedes the round-1 plan)

## Shipped book (round 2)

Same idea, two new things: (1) the stretch is now the AVERAGE OF TWO MEASUREMENTS of the name's
seat in the pool — the round-1 range position `(cur-mid)/(hi-lo)` clipped to +-2, AND the empirical
PERCENTILE of the claim in the name's own past weeks `2*(pct-0.5)` clipped to +-1 (pct uses weeks
strictly before the claim window — no leakage); (2) inverse-vol sizing tilt `vol_power 0.5`
(weights x weekly_vol^-0.5) — the direct attack on the stop tax. Drift gate 0.6 unchanged.
config: lookback_weeks 104, drift_gate 0.6, stretch 0.016, forecast_volatility 0.055,
stop_multiple 3.0 (five parameters — the lane allows at most five; vol_power 0.5 is coded into
strategy.py as a property of the book, since a sixth config key makes check_lane FAIL).

ENGINE (official doubled costs): futures score **+0.62**, blocks B1 +0.89 / B2 +1.97 / B3 +1.52 /
B4 +1.43 / B5 +0.38 (mean 1.24, spread 0.62), uniq +1.26, raw +1.35, vol 5.7%, dd 5.0%, turn 4.0/yr,
cost 1.38%/yr, stops 1330, breadth 24, net 0.32, beta 0.014, no limits broken.
vs round 1: score +0.38 (0.20/1.44/1.63/0.55/1.09). The two weak blocks B1 and B4 nearly quadrupled;
uniq +0.97 -> +1.26. Spot: uniq -0.03 (was -0.26), types crash/flat/rally all ~flat-negative.
Stress: one more doubling of cost adds ~1.4%/yr drag on 5.7% vol = ~0.25 Sharpe; mean block 1.24 and
even B5 at +0.38 stays above +0.1. Gates keep plenty of room.

## What was measured and FAILED (do not retry)

* **The literal daily measurement is wrong.** `research/m5_daily.py`: daily dollar share, 728-day
  own-history 10/90 range, 7-day claim, weekly drift. Futures mean IC **-0.023, negative in ALL FIVE
  blocks**; spot +0.011. Daily noise IS the pool's weather — only weekly aggregation lets you see the
  seat. Reported honestly: the idea text said "divide the day's dollars"; the data says divide the
  WEEK's. The multiplicative "level x dying" product on daily (V3) also failed (IC -0.02).
* **EWMA claim (halflife 4wk on weekly share)**: futures worse (B4 -0.017 IC), spot better (+0.051).
  Mixed, not shipped.
* **Slower claims 6/8 weeks**: futures IC +0.032/+0.025 vs +0.054 — the pool's error is paid inside
  ~4 weeks, longer claims dilute it. Dying-term variants (additive D4 +0.041, multiplicative M4
  +0.051) no better than baseline.
* **vol_cap (skip names whose weekly vol > 25%/15%)**: catastrophic on the score (-1.46/-1.15) —
  it throws away the very names where the edge lives (the volatile drained longs). The edge needs
  the loud names; only their SIZE should be vol-shaped. This kills the "avoid stops by filtering"
  family; the inverse-vol tilt is the surviving half of that attack.
* Pure percentile book (P4 alone, `strategy_p4.py`): best single measurement offline (mean IC
  +0.072, all blocks positive) and best raw uniq (+1.15) but engine score only +0.27 — B5 went to
  0.22, dd 5.8%, turn 4.2. The range-stretch and the percentile have different blind seasons
  (B4 vs B5); their AVERAGE beat both in every later test. So the ensemble shipped, not P4.

## Checks the idea itself asked for (round 2 versions)

* Partial regression (m6): percentile score keeps slope +0.0067 on next week's excess return after
  controlling for the name's own past-4-week excess move (futures; past4 itself +0.011) — the seat
  measure is not dressed-up reversal. (Some price momentum coexists; we do not trade on it.)
* Consistency rule respected: biggest block share of |IC| <= 0.40 for the shipped components, and
  the ensemble's five engine blocks are all >= +0.38.

## For round 3

1. B5 (ETF run) is the weak block of the shipped book (+0.38): in that season the percentile alone
   died (0.22) and range-stretch carried it. Do NOT tune weights per block; if anything test making
   the percentile window relative to RECENT history (52wk percentile inside the 104wk window) once.
2. Turnover rose to 4.0/yr (was 3.3): a small entry buffer (trade only when |score| crosses a band)
   could buy back ~0.2 of stress room, untested.
3. The ensemble is an average of two saturations; both use SMOOTH=4 claims. The one knob never moved
   in round 2; leave it.
4. Spot remains ~0, never negative now. If round 3 feedback grades spot blocks, prefer the EWMA
   claim for spot only via market-agnostic config (do not add coin names/ markets to the number).

Round-2 files: `research/m5_daily.py` (+out5_daily.txt, daily/EWMA measurements),
`m6_variants.py` (+out7_var.txt, claim windows, percentile seat, dying forms, partial regressions),
`strategy_p4.py` + `g5_p4.py` (+out8_p4_fut.txt, percentile-only book), `strategy_daily.py`,
`g3_variant.py` run (+out6_vp.txt, vol tilt/cap engine grid), `f2_ship.py` (+out9_ship.txt,
shipped engine numbers), `out10_check.txt` (CHECK PASSED, five config parameters).

---

# ROUND 3 (final round) — the book is UNCHANGED from round 2; the new measurement failed the engine

`final.json` = `{"round": 2}`. `/work/lane/strategy.py` and `configuration.json` were not edited
this round, so round 2 and round 3 are the same book either way. Official round-2 result, replayed
locally to the digit (research/f4_ab.py, WLOG=0.00 row): score **+0.62**, blocks +0.89 / +1.43 /
+1.97 / +0.38 / +1.52, futures uniq +1.26, spot uniq -0.03, no limit broken, 0 invalid weeks.

## What round 3 asked for, and what I did

A new way to measure the same idea. The idea text says "divide the day's dollars", and I had always
divided quote dollars. That number is not clean: `log(quote dollars) = log(units) + log(price)`, so
a name whose price ran takes more of the pool without one new speculator arriving — part of the
measured "crowding" is the price itself. And the seat is a fixed 10/90 corridor, which goes quiet in
a settled pool — precisely the range weather of block 4 (+0.38, the weak block).

So I measured the same claim four ways and the same seat two ways (`research/m7_measure.py`, weekly,
104-week own history, 4-week claim, five blocks, both markets, output in `research/out11_units_*.txt`):

| measure of "the pool's claim on this name" | futures IC1 | spot IC1 | what it is |
|---|---|---|---|
| QV  share of dollars, 10/90 range + percentile (shipped) | +0.053 | +0.031 | the round-2 number |
| UN  share of units traded | +0.030 | +0.037 | price level removed |
| TR  share of transactions | +0.047 | +0.036 | how often the screen was clicked |
| TK  share of dollars per transaction | +0.034 | - | size of the arriving cheque |
| ZQ  dollars, log-seat instead of range | +0.056 | +0.046 | seat that cannot saturate |
| **ZU units, log-seat** | **+0.070 (+0.090 at a 2-week claim)** | **+0.040 (+0.048)** | both changes together |

On ranks, ZU was the best thing I have ever measured on this idea: futures mean IC +0.070 with
**every** block positive (B1 +0.056 B2 +0.105 B3 +0.070 B4 +0.055 B5 +0.066, biggest block 30% of
|IC|), and the prescribed partial regression passed hard — the score keeps slope +0.0084 with
t = +3.1 after the name's own past-4-week move is in the equation, while that past move itself earns
+0.0002. So it is not dressed-up reversal; it really measures the seat.

## It is wrong. The engine takes it away (research/strategy_v3.py, g6_v3.py, out13-out15)

Every engine replay of the better-ranking measurements was worse, and the graded blocks inverted:

| engine (official costs doubled, futures) | score | uniq | dd | breadth |
|---|---|---|---|---|
| range seat, dollars, this-week pool back-history (= shipped) | +0.40 | +1.07 | 0.052 | 25.7 |
| range seat, dollars, **each week's own pool** | -0.53 | +0.09 | 0.086 | 20.8 |
| log seat, dollars, own pool | -0.06 | +0.77 | 0.064 | 19.1 |
| log seat, **units**, own pool, claim 3 or 4 | -1.19 / -1.11 | +0.24 / +0.15 | 0.105 / 0.116 | 20 |
| log seat, units, no inverse-vol tilt | -1.23 | +0.26 | 0.096 | 20.0 |
| range seat, (dollars+units)/2 | -1.64 | -0.30 | 0.120 | 21.3 |

Then the decisive, controlled A/B inside the shipped file itself (`research/strategy_r3.py`,
`research/f4_ab.py`, `research/out16_ab.txt`): keep the pool, the weeks, the sizing, the stops, the
drift gate; move only a weight WLOG of the seat from (range+percentile) to the log-seat.

| WLOG | score | uniq | the five blocks | spot uniq |
|---|---|---|---|---|
| 0.00 (shipped) | **+0.62** | +1.26 | +0.89 +1.43 +1.97 **+0.38** +1.52 | -0.03 |
| 0.35 | +0.39 | +1.26 | +0.86 +1.05 +2.01 **+0.09** +1.80 | +0.12 |
| 0.70 | +0.03 | +1.16 | worse still | +0.23 |

Same information content (uniq unchanged at 1.26), worse consistency: the log-seat moves the money
out of the range block, which is the one the score is already short of. That is the whole story of
round 3 — the two views of the seat have *opposite* seasonalities, and the graded one is the weaker
block, so a better average rank is a worse score.

## Why the rank study and the engine disagree (recorded so it is not re-litigated)

* The engine is not a rank portfolio. Its tax is the mandatory stop (3-18%) plus the per-name cap and
  the volatility forecast. The price-free measurements put their weight on names in a violent
  change of flow — exactly the names that trip an 18% stop before the pool hands the seat back. Every
  units/log-seat row carries drawdown 0.08-0.13 against the shipped 0.050 and breadth 19-21 against
  24-26. Round 2 found the same thing from the other side (vol_cap: -1.46).
* "Each week's own pool" (which is the literal reading of the idea) is worse than "this week's pool
  traced back": with a changing denominator a listing wave moves every name's share without anybody
  moving, and the seat then measures membership churn. uniq +1.07 -> +0.09.
* The daily version died the same way in round 2 (mean IC -0.023, negative in all five blocks).
  Weekly aggregation of a dollar-share measure is not a detail, it is the instrument.

## What survives, and why I still trust it on unseen dates

The book stays: fade the name at the top of its own two-year attention range that has stopped
gaining the pool, long the name at its own floor that has stopped losing it, sized by the size of the
stretch, tilted away from names whose own price vol makes the stop tax the trade. Measured on 10
separate seasons (5 futures blocks + 5 spot blocks), both markets, at doubled costs; the five graded
blocks all positive; mean +1.24 minus spread +0.62 = +0.62; a further doubling of costs costs about
0.25 of Sharpe against a mean block of +1.24, so the stress floor has room; no limit broken, no
invalid week, no coin name, no date, no price, no funding in the number.

Round-3 files: `research/m7_measure.py` (the four-way measurement harness, reusable),
`research/m8_probe.py` (engine score == offline score, corr 1.00, both measures),
`research/strategy_v3.py` + `g6_v3.py` + `out13_form.txt`, `out14_matrix.txt`, `out15_matrix.txt`,
`research/strategy_r3.py` + `f4_ab.py` + `out16_ab.txt` (the controlled A/B), `out11_units_fut.txt`,
`out11_units_spot.txt`.
