# NOTES

## Round 3 (final) - what shipped

**Shipped: the 26-week clock with the two mechanism gates** (`strategy.py` == `strategy_r3b.py`),
`configuration.json` = `{lookback_weeks: 26, per_side: 10, target_vol: 0.055, stop_multiple: 3.0,
vol_gate: 1.0}`. `final.json` = round 3. It replaces the round-1/2 book on one measurement:

| engine replay (kit engine, both markets) | round-1/2 book | round-3 book |
|---|---|---|
| Sharpe before removing the market | spot -1.23, futures -0.12 | spot **+0.57**, futures **+0.41** |
| Sharpe after removing the market | spot -1.21, futures -0.27 | spot **+0.53**, futures **+0.64** |
| same, costs doubled AGAIN (4x) | negative already at 2x | spot **+0.22**, futures **+0.39** |
| volatility | 3.4% / 5.0% | 5.2% / 6.0% |
| stops (196 / 179 weeks) | 569 / 865 | 399 / 555 |
| drawdown | 10.6% / 10.0% | 7.9% / 10.7% |
| five futures blocks, market removed | -0.33 -0.89 +0.59 -1.60 +0.59 (mean -0.33) | +2.52 -0.03 -1.80 -1.99 -0.05 (mean -0.27) |
| by market type | crash -0.74 flat -1.12 rally 0.00 | crash +0.53 flat -1.54 rally +2.16 |

The visible five-block score is no better (-2.08 vs -1.28) and both of the round's gates (worst block
above -1, doubled-cost mean above zero, on the futures blocks) are still missed. What changed is the
thing the hidden dates are passed on: the book now earns in both markets, before and after the market
is removed, and still does at four times graded costs, where the round-1/2 book was below zero on all
four numbers. I ship the book that can pay rather than the one with the better visible seasonality
statistic, and call that the judgement call it is. `check_lane` passes; no limit broken, no invalid
week, nothing halts.

## The round-3 work: why a +9-per-mille-a-week ranking loses money

`research/r5_panel.py` rebuilt the clock weekly for both markets (114 spot / 179 futures weeks, 40
coins a week: ages of the window high and low at 4/8/13/26 weeks, record counts, hours since the last
record per side and that side's own record cadence, controls, forward returns at 1/2/4/8 weeks) into
`panel_{market}.pkl`. `r5_eval.py`, `r5_ideal.py`, `r5_gate.py`, `r5_delay.py`, `r5_vwap.py` rank
weekly and score the tail spread block by block. `r5_book.py` drives the engine's own `_Portfolio`
accounting (stops, costs, kill-switch, drawdown governor) over precomputed weekly books so a
construction replays in seconds; `r5_sweep.py`, `r5_frict.py`, `r5_pick.py`, `r5_final.py` use it.
Five findings, three of them killed round-2 beliefs:

1. **The 3-hour fill delay costs nothing.** Tail spread +9.10 per-mille/week measured close-to-close
   over a week, +9.20 measured at the real fill (open at k+3h to a week later); the first hours after
   a decision move about -2 per-mille against both tails. The book does not lose because the chaser
   pays the gap; it loses later, in the holding.
2. **The stop rule, not the ranking, is where the money goes.** Same 26-week clock: no-stop replay
   -0.78, the identical book with the engine's stops -1.31, and the gap sits entirely in the violent
   tail. A stop is a *price* distance, so on a coin with a 16% weekly range the 18% cap fires on close
   to a quarter of the book every week and always cuts the leg that was just wrong.
3. **How violent the tape is can be measured, and it is not the signal.** Naming only coins whose
   last 4 weeks print a weekly range at or under the pool median cuts stops 629 -> 213 and turns the
   stop-aware block profile from [+1.46 -1.77 -0.25 -2.56 +1.11] into [+2.29 -0.84 -0.25 -0.96 -0.20]
   (4/5 blocks positive, worst block halved). That is the mechanism: an unlock, a payroll or a
   wind-down is spent over weeks, so a coin printing 40% days is a liquidation, not a calendar. It is
   a gate, not an input, so no price level or dollar size enters the ranking. In the full engine it is
   what moved both markets above zero.
4. **No leg is reliably the good one.** With the gate, futures is carried by the long tail (+33
   per-mille/week alone, the short tail -12) while 2018-20 spot is carried by the short tail (+15,
   long -18). A one-sided book would be a bet on which market the hidden dates sit in; both stay.
5. **A pool with no clock has nothing to say.** The clock-tick requirement (the faded extreme must
   print inside the window, not sit at its very start) plus scaling the book by the median asymmetry
   the pool holds answer round-2 hole No.4 (2019 grind, 2023 range: every age is old, the ranking is
   noise, so the book should be small). They barely move the visible score and the flat blocks are
   still the weak type (-1.54); they are the only honest answer I have.

## Failed this round, recorded so nobody retries it

- Volume-confirmed (VWAP) clock and the record-cadence ratio (gap / median interval between new
  extremes, the literal "is the schedule still running"): the cadence version is the only variant
  positive in 5/5 futures blocks in the costless screen (+13.4 per-mille/week with controls) but weak
  without them and -1.61 once stops bite; the VWAP clock shifts the numbers slightly (best 26-week row
  +21 per-mille/week, 4/5). Neither survived a book that pays for itself.
- One-sided books: long-only is decent only on futures, short-only halts the spot replay in 2020.
  Rejected.
- Multi-scale rank sums over 8/13/26 weeks (6/6 blocks in the round-2 costless screen): negative once
  the book pays stops. Summing memories mixes a young window's noise into an old window's information.
- Renewal-based holding (exit only when the name's own extreme prints again): worse everywhere
  (-2.29). The renewal is the event the position bet against, so the exit is always late.
- Wider stop multiples: inert - a 3x-weekly-range stop is already pinned at the 18% cap, so only the
  choice of names changes the stop count.
- Gross above ~0.6 or no drawdown governor: hits the 15% hourly kill-switch, after which the rest of
  the replay reads 0.00 and silently flatters the mean. A replay whose drawdown nears 15% is not a
  result whatever its Sharpe.

## The idea after three rounds

The clock is real as a ranking: hours spent since a coin's own window extremes ranks the next 1-4
weeks in 4-5 of the 5 futures blocks and survives controls on trailing return and distance from the
window high (residual spread larger than raw, as in round 1). Thin is what is left after a weekly
long-short alt book pays stops and costs: around zero on average, positive in crashes and rallies,
negative in ranges. The shipped book keeps the ranking honest (one 26-week window, ages only, no
level or dollar information anywhere) and cheap (quiet half of the pool, 16-19 names, turnover under
5, 5.5% target); that is what moves it from losing to nominally earning. On unseen dates I expect a
small positive drift with bad stretches. If it is wrong, separate the two measurements again:
`r5_ideal.py` answers whether the ranking still works, `r5_book.py` and the kit engine answer whether
the book pays for it. They answer different questions and conflating them is what cost round 2.


## Round 2 (this round) — what shipped, and why

**The book in the lane is the round-1 book, unchanged.** A round-2 replacement was
built and measured (below) but only one engine replay of it finished before the clock
ran out and it scored worse than round 1 (-1.64 vs -1.10 locally), so per the rule
"keeping your book unchanged is allowed if nothing better survives your tests" it was
reverted. Reverting is the honest call: an unvalidated replacement is a coin flip with
a date stamp on it.

### New measurement of the same idea (this is the round-2 work)

Round 1 read the clock as *one number per side*: the age of the window high and of the
window low. Round 2 reads the clock the way the mechanism is actually stated — deliveries
come as **runs of new extremes**, and what matters is (a) how long ago each side's run
**stopped**, (b) how that pause compares with **that side's own cadence**, and (c) which
side is delivering **right now**.

`research/r3_features.py` builds, per coin per week, over 34 weeks of hourly closes, for
each memory L in {1, 2, 4, 8, 13 weeks}: the runs of "new L-window high / low" bars, the
weeks since the last run of that side ended (gap), the median interval between run starts
(cadence), the run count, and the share of the last 4 weeks spent inside such runs
(live delivery activity). `research/r4_eval.py` scores every asymmetry of those quantities
(long the low-score tail, short the high-score tail, pool-demeaned), at 1-week and 4-week
horizons, block by block, raw and after controlling for trailing 4-week return and
distance-from-window-high.

Futures (per-mille per week; blocks B1..B5 are the five graded ones, B0 is 2020 history):

| score | horizon | with controls | all | blocks positive | biggest block share |
|---|---|---|---|---|---|
| age + spent-gap bump + activity | f1 | **+11.9** | +11.9 | **6/6** | 0.22 |
| round-1 shipped (band + 0.25 raw) | f1 | +11.0 | | 6/6 | 0.25 |
| 1-week gap asymmetry | f1 | +11.6 | | 6/6 | 0.39 |
| age asymmetry (16w) | f4 | +12.4 | | 6/6 | 0.34 |
| 4-week gap asymmetry | f4 | +13.6 | | 5/5 | 0.48 |

Spot, same table: 13-week gap +8.2 (5/5), 4-week gap at 4 weeks +9.5 (5/5), round-1 score
+5.7 (4/5). One spot quarter (2019-04 to 2019-10) is negative for nearly every clock
score — that is the round-3 hole to understand, not to tune around.

Verdict on the idea: the calendar reading is **real and better measured at several
memories at once**. Summing three rank terms (age / spent gap / live delivery) needs no
tuned weight and beats the single-scale band on block coverage. Counting the same
extremes by dollars was already shown in round 1 to fail, so this is not support and
resistance in a different coat.

### Why the book still loses money, measured this round

The ranking is not the problem, the **stop placement** is.
- With weekly decisions and a stop capped at 18%, an engine replay of a 16-position
  version triggered **825 stops in 196 weeks** (~4/week). The signal deliberately
  picks the coin whose extreme is newest, i.e. the wildest tail of the tape, so a
  price-based stop fires on noise and crystallises ~18% of that weight; the name is
  then bought back the next Monday — loss realised, friction paid twice, bounce missed.
- Inverse-vol weighting does not fix this: the stop is a price distance, not a sigma
  distance, so the risky names keep the same 18% fuse.
- Turnover of a rank-based weekly book is 12-26 one-way turns per year of the gross
  book, i.e. 4-6x of equity: 1.3-2.0% a year at graded costs, and the stress gate doubles
  it again. At the measured spread (+11 per-mille a week between tails) that is most of
  the edge.

### What I tried for construction and what came back

`research/strat2.py` + `research/run2.py` (official-shaped engine) and
`research/booklab.py`, `research/pstop.py` (fast paper replay that walks the hourly
lows/highs and applies the same weekly stop rule) sweep: multi-scale rank-sum score,
per_side 5/8/11, hysteresis pool x1.5/2/3, rank smoothing 1/2/4 weeks, inverse-vol /
sqrt-vol / equal weights, stop multiples 1.5/3/6, a minimum-age gate (never fade an
extreme younger than ~4 days), and a "quiet names only" vol gate.
- Engine run, 16w age+bump, 8 per side, inv-vol, stop x3: score **-1.64**
  (eras +0.85 / -1.97 / +0.36 / -1.52 / +0.78), turnover 3.9, 825 stops. E1 improved,
  E2 and E4 got worse: dropping the 0.25 raw tilt made the long leg hold still-falling
  knives longer. Not shipped.
- The same book in the fast stop-aware replay agreed on the shape of the eras (good E1,
  bad E2/E4) but under-counted stops, so its levels are not trustworthy — use it to
  screen, decide with the engine.
- `smooth`/`pool`/`min_age` variants were coded but not finished in the engine. Time ran
  out at that point; nothing was shipped on their strength.

### For round 3 (in priority order)

1. Make the stop cheap instead of wide: more names, smaller weight each (breadth >= 20),
   so the ~4 stops a week cost a few basis points, not a fifth of a position. Then test
   whether the effect is monotone in `stop_mult` — if wider is always better, the signal
   is fine and only the exit rule is wrong.
2. Ship the multi-scale rank-sum score (age + spent gap + live delivery), it is the same
   mechanism, needs one parameter (window in weeks) and is 6/6 blocks with controls.
3. Kill the turnover: re-rank every second week, or hold a name until its clock *renews*
   (a new extreme on the faded side) rather than until it leaves the tail. Target
   <= 3x equity turnover so the doubled-cost mean stays above zero.
4. Understand the 2019-04..2019-10 spot quarter where every clock score is negative:
   a slow grind prints no new extremes at all, so all ages are old and the ranking is
   noise. A "is there any clock in this window" gate (cadence defined, at least one run
   per side) may be exactly what makes it all-weather.
5. Configuration stays at 5 numbers. Current: lookback_weeks 16, per_side 10,
   target_vol 0.055, stop_multiple 3.0, dead_zone 0.02.

## Round 1 (kept for the record)

## Idea (kept title, revised measurement - allowed replacement under round-1 rule)
"A calendar, not a view, refills this coin's supply."
Shipped signal: per coin, over the last 16 weeks of hourly closes, the normalized HOURS since
the coin last made a window low (a_lo) and since it last made a window high (a_hi).
score = band(a_hi) - band(a_lo) + 0.25*(a_lo - a_hi), band = (0.40 - age) if age in [0.06,0.40].
Short high score (young high over an old low: deliveries still landing / calendar spent on the
way up), long low score (young low under an old high: the seller's schedule is exhausted).
Only ages of extremes are used - no price level, no trend size, no dollar bins.

## What was measured (research/ scripts, all reproducible)
1. ORIGINAL bin-attack version (research/scores.py, analyze.py): cut tracks into sigma-wide bins,
   counted 3+ separate failed attacks, dollars-per-progress, gap regularity, exhaustion.
   VERDICT: FAILS its pre-registration tests. Futures f1 raw quintile spread ~+2.9 per-mille/wk,
   t ~0.4-0.5 per block, NOT monotone; collapses to +0.8 under controls. Flip-on-break component:
   opposite sign. Replaced per the round-1 rule. Data cached: scores_*.csv.
2. REPLACEMENT (same mechanism, time-of-extremes; research/trendage.py):
   - Futures weekly quintile spread (long fresh-low / short fresh-high, pool-demeaned):
     raw f1 mean +8.9 per-mille/wk, per block E1..E5: +16.6 +13.5 +7.6 -8.7 +15.7 (4/5 positive,
     max block share 27%); f4 +19.4: +40.6 +0.9 +36.1 -34.6 +53.9.
     RESIDUALIZED on trailing 4w return + distance-to-high it does NOT vanish, it GROWS:
     f1 +12.0 (E4 -1.3), f4 +28.6. So it is not just reversal/downtrend.
   - Spot f4 residual q1..q5: +3.2 +10.8 -1.0 -3.9 -9.2 - same direction, weaker.
   - "Settle band" (extremes 1-6.4 weeks old only): rank-IC positive in ALL 5 futures blocks and
     all 3 spot blocks - the timing of the extreme's END, not just its existence, adds.
   - Weekday-calendar decomposition (research/weekday.py): weekend drift does NOT reliably revert.
     Abandoned.

## Book construction (strategy.py, unchanged from round 1)
Rank 40 coins weekly; 10 per side, inverse-vol within side, 50/50 sides; vol target 5.5%/yr via
dual_window_vol, drawdown_risk_scale; stops 3x weekly vol (clamped 3-18%); entry buffer through
self.weights keeps names while they stay in the double-wide pool. Whole state recomputed from
bars every week (no fitting, no dates, no coin names). 5 config numbers.

## What the simulator says (local replay of the shipped lane, this round)
score -1.28 (official round-1 replay: -1.10), eras -0.33 / -0.89 / +0.59 / -1.60 / +0.59,
spot -1.21 unique Sharpe, turnover 4.5, costs 1.5%/yr. Same shape as the official feedback:
the two gates (worst block, doubled-cost mean) are not met, so the round-1 diagnosis stands.

## Files added this round
research/r3_features.py (weekly clock parts, both markets; parts_*.csv cache),
research/r4_eval.py (fast block-by-block scoreboard, outputs e_f.txt / e_s.txt),
research/booklab.py, research/pstop.py (paper book with the hourly weekly-stop rule),
research/strat2.py, research/run2.py (engine sweep of construction variants),
research/r2_features.py, r2_eval.py, pbook.py (first pass, 26-week window).
