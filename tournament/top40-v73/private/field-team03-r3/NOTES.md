# NOTES — round 3 (final round). Idea: "Clockwork dollars rent the price; decided dollars buy it"

Round 2's notes follow, then round 1's, preserved. Books: `lab/strategy_r1.py`, `lab/strategy_r2.py`,
shipped book `strategy.py` (= `lab/strategy_final.py`).

## The two things the round-2 feedback ordered, and what I did about them

**1. "Your book moves like the drift-by-volume team's (0.53)."** Round 2's second leg was
`z(clock) − z(decided)`: the coin's drift weighted by dollars. That is drift × dollar-weighted
volume — the other team's object with extra steps. It is **deleted**. The shipped score now contains
no price, no drift and no dollar level anywhere; every leg is a ratio of fitted quantities:

    q_h ~ a_h + b_h·|x_h|   (dollars)     n_h ~ c_h + d_h·|x_h|   (trade COUNTS)   (x_h = beyond-pool hourly move)

  * `share`   fraction of the coin's dollars that stay on the clock instead of arriving with the move
              (each hour divided by the coin's own daily average first — the SHAPE of its day).
  * `pclk`    log(dollars per trade among plan dollars) − the same among reaction dollars. WHO is in
              the room: an unlock schedule or drip mandate prints many small fills, a swarm prints a
              few large ones. Only the trade-count channel can say this.
  * `planbuy` the SIGN of the clockwork dollars (taker-buy share of the zero-move fit): a scheduled
              buyer and a scheduled payer are opposite exposures.

Drift survives only as a guard (never fade a live run, never buy a knife). `lab/corr.py` vs the
drift×level proxy I built: futures +0.42 / spot +0.45, pooled 0.438 (round 2 measured +0.28/+0.35
against the same proxy, and officially 0.53 against their real book). Read carefully: the proxy is my
reconstruction of their book, not their book, so the level is not the official number — but it says
the honest thing: what remains is largely shared cross-sectional beta (a dollar-neutral 20-name alt
book in the same names at the same times), not the same signal. I could not remove that without
stopping trading alts.

**2. "Fix the melt-up and stop paying costs."** I decomposed the block directly (`lab/e2.py`, the
same score, autumn-2021 melt-up → LUNA): long-only −1.47, short-only +0.38, both −1.85. **The quiet
LONG leg is what dies there; the fade leg pays.** Round 2 stood the fade side down in a melt-up —
backwards, which is why its E2 was −2.54 despite the guard. The book now shrinks the LONG budget
toward the flat book while pool breadth sits at its own trailing four-month 85th percentile. Same
block before/after on the same score: −2.46 → −1.65; the whole-period futures Sharpe is unchanged, so
this is not a trade of one block for another. Turnover: the hysteresis band does its job (4.7/yr on
futures, 13 before). Stops are still ~640/3.5yr and cost 1.6% a year — the effect pays that, barely.

## The measurement correction that reframed everything

The official score removes the pool **AVERAGE**. My panels had been measuring legs against the pool
**MEDIAN**. Against the median the fade leg looked one-sided and broken; against the mean it is
two-sided and the same legs look like a real spread. Re-measured everywhere (`lab/legs_mean.py`,
`lab/cand3.py`, `lab/grid3.py` now all target `y = r_next − mean(r_next)`):
rank IC of the composed score positive in **5/5 futures blocks and 3/4 spot blocks**; over the last
42 futures weeks both decile legs earn against the mean (top decile +0.63 Sharpe, bottom −1.68).
Adding `pclk` and `planbuy` to `share` improved every block in both markets except spot-2022 and
spot-2023. In the last 21 futures weeks the spread is two-sided and positive in all five blocks,
mean +1.29 Sharpe (top +0.70, bottom −0.59).

## What failed, reported rather than shipped

* **The cleaner definition of the same leg loses.** The raw clockwork fraction (dollars `a_h` over
  total dollars, no per-coin normalization) is the honest number and it fails in B2 and B5
  (bottom decile positive there). The per-coin-normalized, per-bar-summed version repeats. I shipped
  the one that repeated and state the cost: that version correlates −0.90 (futures) / −0.71 (spot)
  with the coin's own daily volatility, so part of what it buys is a *quiet name*.
* **Composition scrubbed of volatility and dollar size**: the independent residue is thin, and a
  book built on it scored −3.6. The size/quiet tilt is load-bearing, so "pure composition" is not a
  shippable book. Anyone who reads this edge as only a schedule story is over-claiming.
* **The drift split is degenerate**: for 85% of futures coin-weeks and 57% of spot coin-weeks (12% /
  27% from 2024 on) the hour's move never reached that hour's own zero-move level, so the clockwork
  and decided components were not separable. Even where it earned, it was not identified.
* Unshipped after measurement: raw taker-buy ratio (negative IC), hour-of-day pool-activity control
  (no edge), 10-day trend guard, gross scaled by breadth (turnover 12.6/yr, E1 −1.5), equal dollar
  budgets per side, funding (no funding file exists in `/work/data`, so the "was the rented leg
  levered" check cannot be run here at all).
* **Concentration, in the open**: within the 10 largest coins the decile spread of this score is
  NEGATIVE (−1.43 Sharpe over the last 21 futures weeks); +1.71 in the middle decile, +0.28 in the
  smallest. The pool average is dominated by the giants, so part of "beyond the average" is a
  small-versus-giant spread. The book trades the whole pool with equal per-side budgets, which keeps
  this visible instead of hiding it in a subset.

## Shipped configuration and numbers

`{"history_days": 84, "per_side": 10, "forecast_volatility": 0.055, "clip_weight": -0.5,
"short_budget": 0.5}` — five numbers. `pclk`/`planbuy` weights (−0.5, +0.6), the guard (2.2σ), the
roster band (4), the cool-off (3 weeks) and the melt floor (0.25) are fixed constants in the source,
documented there; scanning them this round moved the score by less than the block noise, and I chose
not to spend the remaining time on that.

    score −1.23 | E1 +1.43 | E2 −1.65 | E3 +1.02 | E4 −0.22 | E5 −0.55
    futures  U +0.46  vol 0.056  turnover 4.7  cost 0.016  stops 644  dd 0.085  breach 0  bad 0
    spot     U −0.19  vol 0.047  turnover 4.0  cost 0.014  stops 432  dd 0.090  breach 0  bad 0

Versus round 2's official −1.72 (E2 −2.54, three gates failed, overlap 0.53): mean block Sharpe
+0.01 vs −0.05, worst block roughly halved and still short of the −1.0 gate, E1/E3 better, E5 given
back. **`final.json` = round 3**, chosen because the two flagged defects are structurally gone and
the remaining legs are measured against the benchmark the score uses — not because the visible score
clears zero. It does not. What I would trust most on unseen dates: the per-coin hour-profile
repeatability (real, 3–6× chance, every block, both markets) and the trade-count clip-size leg. What
I would not trust: any drift-by-dollars construction, and the level of the score.

---
---

# NOTES — round 2. Idea: "Clockwork dollars rent the price; decided dollars buy it"

Round 1's full notes are preserved at the end of this file; the round-1 book is `lab/strategy_r1.py`.

## Where round 1 left me (official feedback)
Score −1.30. Orders of business, in priority order: (1) book correlated 0.55 with the
"Empty-room moves are marks; full-room moves are prices" team (allowed 0.5) — move to the part of
the idea they don't have; (2) catastrophic B2 (autumn-2021 melt-up → LUNA) −1.87 vs −1.0 floor;
(3) dies under stress (double-cost mean −1.03 vs floor 0.00; turnover 4.3/2.5, 735 futures stops);
(4) futures vol 3.5%, band wants 4–7%.

## What I measured this round (scripts in lab/, re-runnable)
`lab/panel2.py` builds a weekly feature panel (both markets, 84d windows); `lab/reg2.py` and
univariate ICs per graded block; `lab/side3.py` tests a third side of the idea (participation
size from trade counts); `lab/r2.py` replays books through the kit engine.

**a) The composition leg is the durable one.** `share` — the fraction of the coin's recent dollars
that arrive ON THE CLOCK (fitted at zero own-move) rather than WITH the move — has positive weekly
IC in **all five futures blocks** (+0.086 +0.044 +0.011 +0.049 +0.025) and in spot S1–S3
(+0.054 +0.063 +0.075), with 100% coin coverage. Round 1's drift-split legs have *collapsing
coverage*: the `decided` component is degenerate for most coins from B2 onward (NaN or near-
constant in 26–53% of weeks per the panel fit). **The new book is led by `share` itself — the
coin's flow composition, plan vs reaction — with the drift split kept only as a 0.5 tilt.**

**b) What share is not.** Residualized on the coin's vol and dollar size, the share LEVEL edge
fades and flips in B3–B5: as a bare level it is largely a low-vol tilt. That is why it stays
inside a book with direction (its own tilt) rather than being shipped as a flat ranking.

**c) The count side of the idea mostly failed its measurement — reported honestly.** Pooled count
elasticity ("crowding") is positive in futures B1–B3 (+0.085/+0.115/+0.082) but degenerates in
B4–B5; `side3.py`'s splits (crowd dollars = many small trades in own-move bars; desk dollars = few
large ones) give small, unstable ICs in both markets (|b| ≤ 0.06, no block consistency). **The
count dimension is NOT shipped as a leg.** It remains the cleanest thing the other team cannot
have (they read how full the room is; this reads who is in it), so it merits one more look as a
gate (is this coin's schedule real?) rather than a score.

**d) Decorrelation.** The other team's mechanism is drift × volume LEVEL. My score is now an
intra-coin RATIO of fitted dollars (no level enters), plus structure they don't have (band, stop
non-re-entry, melt-up stand-down). `lab/proxy_strategy.py` implements the most natural version of
their idea for a local PnL-correlation check — **the check did not get run this session; run it
first in round 3.**

## The shipped book (`strategy.py`, 5 config numbers: 84 / 10 / 0.055 / 2.5 / 5)
score = z(share) + 0.5·(z(clock) − z(decided)), weekly, identical construction both markets, no
funding. Risk rules, all relative to the coin's/pool's own history:
* no short on a coin already vertical (4-week beyond move > 2.5× its own 4-week vol) or still
  rising (that 4-week up AND last week up); no long on a collapsing coin — the give-back on
  chase-driven flow is only paid once the chase has stalled;
* positions closed by a stop are not re-entered the next week (round 1 re-bought ~735 stopped
  shorts a year at worse prices);
* hysteresis band of 5 ranks holds names while eligible, so weights move with composition, not noise;
* melt-up stand-down: when the fraction of the pool running >1.5σ exceeds the trailing 85th
  percentile of that same statistic (trailing ≤2y, warmup 26w), the fade side scales toward 15%;
* 1/√vol sizing within sides, vol-scale to 0.055, drawdown risk scale, stops 12×weekly clipped 3–18%.

## Kit results (official engine, graded doubled costs)
    book                E1     E2     E3     E4     E5   score   fut U  spot U  fut vol  to  stops
    round 1 (shipped)  +0.05  -1.87  +0.21  -0.57  -0.06  -1.30   -0.25   +1.05    0.035  2.5   735
    v2 final           +0.91  -2.54  +1.95  -0.99  +1.60  -1.71   +0.22   +1.22    0.045  3.5   651

Better in four of five blocks, **first positive mean block Sharpe on futures (+0.19)**, futures
beyond-market Sharpe positive for the first time, vol inside the band, spot improved, stress mean
≈ −0.08 (was −1.03) — at the floor, not below it. **But the spread grew and E2 is worse (−2.54):
the worst-block gate still fails.** The stand-down shrinks the fade side in the melt-up but does
not take it out, and the weekly scale changes re-trade the book. Variants tested and rejected:
stall=0.7 (E3 dies), tilt=0 (weaker everywhere), guard=1.8 (E3 −0.24), earlier/looser band.
`/work/kit/py /work/kit/check_lane.py /work/lane` → **CHECK PASSED**.

## For round 3, in priority order
1. **Kill E2 honestly.** In a melt-up the fade leg must not pick alts at all: floor the stand-down
   at 0.0 (fade side fully down while breadth is in its top decile), or require a per-coin
   confirmed stall (the coin's own 4-week trend peaked and rolled over in its trailing 8 weeks)
   before any short enters. Latch the scale (max −0.25/week) so the regime change itself stops
   causing turnover.
2. **Run the proxy correlation check** (d above). If ≥0.5, ship score = z(share) + guards only
   (tilt=0 was −2.0 before the melt-up fix; retest with it).
3. Stress: stops still ~650 on futures — the band works on *selection* but entry sizes still
   churn; consider fixed side weights (drop 1/√vol tilt) and fewer, longer holds.
4. Try the count side (crowding) as a *universe gate* — only trade coins whose dollars actually
   split into plan vs reaction in a measurable way (rel from panel2 was itself inconsistent, so
   use the crowding-coverage, not rel).
5. If E2 is fixed and stress ≥ 0, the next lever is the long side's size in rallies (E1/E5 are now
   the best blocks — the signal works when the fade leg is disciplined).

---
---

# Round 1 notes (preserved)

Everything below was measured on the visible history with `/work/kit/py`. Scripts live in
`/work/lane/lab` (re-runnable, all load only the columns they need as float32).

## The measurement object
Per coin, on its own trailing `history_days` of hourly bars, fit its private hour-of-day dollar
response to its own move:

    qv_t ~ a_h + b_h * |r_t|            h = UTC hour of bar t

* `a_h` = **clockwork** dollars: dollars present in that hour whether the coin moved or not — flow on
  a plan (unlock/tranche conversion, treasury and miner receipts, mandate rebalances, subscription
  buys, desk/settlement resets).
* `b_h` = **decided** dollars: dollars that only show up when the coin moves — forced or conviction flow.

Three numbers per coin, each in multiples of that coin's own typical hourly move and net of the hourly
cycle the whole pool shares (pool mean removed from both the move and the dollars):

1. `clock`   — the coin's recent beyond-market hourly drift weighted by its clockwork dollars;
2. `decided` — the same drift weighted by its decided dollars;
3. `share`   — the fraction of the window's dollars that stayed on the clock, `Σa/(Σa+Σb·|r|)`.

`rel` = split-half correlation of the coin's residual 24-cell profile (does this coin's schedule repeat).

## Gate 1 — does the coin's own dollar profile repeat? PASS, every block, both markets
`lab/gate1b.py`: split the window in half, correlate the two residual profiles, against the same
statistic on hour-shuffled dollars (chance level ≈ 0.00, sd ≈ 0.21).

    futures, 8-week window   B1 +0.14  B2 +0.10  B3 +0.13  B4 +0.14  B5 +0.09   (chance ≈ 0.00)
    futures, 16-week window  B2 +0.16  B3 +0.16  B4 +0.20  B5 +0.18            (B1 +0.16)
    spot, 8-week window      S1 +0.08  S2 +0.12  S3 +0.11  S4 +0.14  S5 +0.13  S6 +0.14  S7 +0.13  S8 +0.11

All positive, in every block, 3-6x the noise floor of an individual coin, and the excess is spread
evenly across blocks (max/min ratio ≈ 1.6), so no single season owns it. Longer windows are better,
which is what a schedule predicts. The schedule is readable per coin — that part of the idea holds.

## Gate 2 — does it mean what I claim? NO. The pre-registered kill-test fired.
`lab/gate2.py`, `lab/scan.py`: weekly cross-sectional regression of the **next** week's beyond-pool
return on the two drift components (the coin's own drift included), block by block, both markets.
The measured sign is the reverse of the claim in both legs:

* `clock` (clockwork-earned drift) predicts **continuation** (positive coefficient in most blocks);
* `decided` (drift earned under move-conditional dollars) predicts **reversal** (negative in most blocks).

The idea text required "the clockwork component must predict reversal and the decided component
continuation". It does not. `lab/eval.py` (weekly quartile spread, no frictions) shows the same
ordering: `decided − clock` is ~flat, `clock − decided` is positive in most blocks, and `share` is the
strongest and most consistent single piece of the three.

Read the other way, the same mechanism survives: the plan-driven flow is a persistent one-directional
demand that the tape absorbs slowly, so what it earned keeps going; the flow that arrived *because*
the price moved is a chase that has to be carried and unwound, so its drift mean-reverts. I built the
book on the measured sign, not on the pitch. That is the honest state of the idea: **premise (a
readable per-coin schedule) confirmed, premise (who pays whom) inverted by the data.**

## Gate 3 — is the clockwork leg just thin hours wearing a clock?
`lab/scan.py` re-runs the coefficients with the pool's own activity in the same hours controlled for.
The `clock` coefficient loses roughly half its size but does not vanish; `decided` survives. So the
split is not pure "quiet hours", but the surviving edge is thin — this is a small effect, and the
book has to be built cheaply for it to show up after costs.

## The round-1 book (see `lab/strategy_r1.py`)
score = `0.5·z(clock) − 0.5·z(decided) + 1.5·z(share)`; `per_side 10`, `history_days 84`,
`forecast_volatility 0.055`, `stop_multiple 12`; inverse-vol weights with a mild conviction tilt;
vol-scaled and drawdown-scaled; funding used nowhere.

## Round-1 engine results and lessons

    config                                        futures eras                          score   spot   fut
    SHIPPED 84d/10/side/stop12/share1.5           +0.05 -1.87 +0.21 -0.57 -0.06        -1.29   +1.05  -0.25
    84d/12/side/stop3 /share1.5                   +0.90 -2.40 +0.22 -0.57 -0.44        -1.69   +1.02   0.00
    42d/12/side/stop12/share1.5                   +1.27 -1.24 -1.82 -0.32 -1.11        -1.84   +0.84   -0.02
    84d/10/side/stop12, share leg only            +0.69 -2.33 +0.87 -0.82 -0.11             -   +0.57  +0.05
    ... same, equal weights                       +0.89 -2.45 +1.02 -1.24 -0.55             -       -
    ... same, no drawdown scale                   +0.89 -1.55 +1.44 -1.19 +0.38             -       -
    kit's dice template (no signal)               +0.57 -2.09 -0.40 -2.16 -0.48        -2.09   -0.61  -0.22

1. **Block 2 (autumn 2021 melt-up → LUNA) decided everything.** Negative for every construction,
   including the dice book. The shorts got stopped at 18% into a vertical market and re-entered the
   next Monday at a worse price (≈800 stops over 180 weeks).
2. **Stops ate the effect** (`lab/pathtest.py`): wider stops consistently better (12 ≥ 6 ≫ 3 ≥ 1.5).
3. **Removing the vol/drawdown scaling raised the level but breached the drawdown budget** — keep it.
4. **`history_days` 84 ≥ 42 ≥ 21**: the longer profile is the more reliable one.

## Files (round-1 lab scripts, still present)
`lab/clocklib.py` (blocks, loaders), `lab/gate1b.py`, `lab/gate2.py`, `lab/gate3.py`, `lab/scan.py`,
`lab/eval.py`, `lab/path.py`, `lab/pathtest.py`, `lab/lag.py`, `lab/run.py`, `lab/grid.py`,
`lab/fut.py`, `lab/base.py`.
