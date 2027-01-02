# Round 3 notes — "Empty-room moves are marks; full-room moves are prices"

## What is in the lane NOW (entered in `final.json` as round 3)
`strategy.py` + `configuration.json`, five numbers:

    drift_weeks = 6, per_side = 12, band = 24, target_volatility = 0.05, tilt = 0.6

The score is unchanged from round 2 — `act_full − act_empty`, each coin's hourly movement split by
the market-wide attendance state, per root-hour of that state, in the coin's own sigma. What changed
is everything around it. `strategy_round2_promoted.py` is the round-2 book (official score −0.84),
`strategy_round1_backup.py` the round-1 book (−1.71), `vlab/strategy.py` the switchable laboratory
version every experiment below was run through.

## Official-score replay of the entered book (local engine, doubled costs)

    futures eras  [+0.15, −0.02, +0.72, +1.99, +0.53]   score −0.12, worst −0.02
    stressed (costs doubled again): mean era +0.36, worst −0.35
    futures  unique Sharpe +0.87, vol 4.7%, drawdown 7.2%, turnover 2.6/yr, cost 0.97%/yr, no halt
    spot     unique Sharpe +0.11, vol 5.6%, drawdown 7.8%, turnover 3.1/yr, cost 1.14%/yr, no halt
    by type (both markets): crash +1.22, flat +0.23, rally −0.01
    invalid weeks 0 in both markets.  /work/kit/py /work/kit/check_lane.py /work/lane → CHECK PASSED

Round 2 was −0.84 with a dead account (futures hit 15% drawdown inside block 2 and never traded
again — the three zeroes in the official table are a closed account, not a flat book). Every limit
the feedback named is now inside: vol 4.7/5.6% (was 9.0/7.2), drawdown 7.2/7.8% (was 15.1%),
worst block −0.02 (floor −1.0), stressed block mean +0.36 (floor 0.0).

## The measurement that drove the round: the signal was fine, the plumbing was not
`diag.py` replays the lane through the engine, logs every book it actually asked for, then walks the
hourly tape with those exact weights twice — once holding every position to the next Monday, once
closing it at the first hour its stop is touched.

    block   gross  no-stop Sharpe  as-traded Sharpe  stops/wk  short stops/wk
    E1        0.23        +2.42             +3.23         7.4          5.1
    E2        0.13        +2.49             −0.40         4.3          2.8
    E3        0.17        +5.64             +6.67         3.6          2.3
    E4        0.46        +5.35             +6.05         1.3          0.8
    E5        0.43        +5.35             +5.63         2.8          2.2

In block 2 (autumn-2021 mania, December top, LUNA) the picks earned +2.5 per unit invested and the
account lost. The reason is mechanical: the rules force a stop no wider than 18% on every position,
the empty-room marks are exactly the thin names being pushed *up* in a melt-up, so the short is
closed at 18%, misses the reversion it was placed for, and the same mark is re-shorted the next
Monday. Stops are the whole of round 2's −1.31 block.

Three answers, each of which follows from the idea rather than from the scoreboard:

1. **Widen the window and stop churning.** A mark is corrected when the desks come back, which takes
   weeks. 6 weeks beat 4, 5, 7, 8, 10, 13, 16 and 20 (see sensitivity), and the band keeps a name
   while it stays inside rank 36 of ~40: the book holds, it does not re-auction every Monday.
2. **Lean the book toward the leg the idea owns.** The activity gap is one number but two claims.
   With the legs measured separately (weekly tails, both markets) the short leg — fade the mark —
   earns in 4 of 5 futures blocks (+1.71, +0.97, +1.06 in E2/E3/E4) and the long leg — follow the
   price — is the market, not the idea (−1.38 in E2, negative in three blocks). So the short side
   gets 60% of the gross. Tilt 0.5 → 0.7 turns E2 from −0.77 into +0.54 with a maximum at 0.6 and a
   plateau from 0.55 to 0.65; a one-sided book is not allowed (the exposure rules cap net at 35%,
   and long-only and short-only scored −2.33 and −2.42 — the pairing is worth having).
3. **Throttle before the account dies, not after.** `drawdown_risk_scale` (1.0 at ≤4.5% down, 0.25
   at 10%) plus a vol target computed from the book's own weights. This is what stopped the 15%
   kill: dd 15.04% → 7.2%. Round 2 dropped this on principle and died for it; the principle was
   wrong, because a book whose thesis is "the desks come back later" is worthless if it is closed
   before they do.

## New measurements of the same idea (all run this round, most of them negative)
* **Direction split.** `fu_up, fu_dn, em_up, em_dn` — the movement made in each room, split by
  whether it pushed the price up or down, and the four-way score "follow full-room up, follow
  full-room down, fade empty-room up, fade empty-room down", plus a 2-week-fresh version. All worse
  than the plain gap: futures `four` −1.28, `downs_only` −2.92, `fade_only` −1.32, `price_only`
  −1.09; spot worse still. The room tells you *how solid* a move is, not which way it goes — the
  round-2 conclusion survives, now tested on four legs instead of two.
* **Freshness / un-corrected mark.** recency-weighted activity (half-life 1 and 2 weeks),
  last-week-only activity, and a retrace measure that nets each empty-room move against the
  full-room hours that followed it (`mark`, `pricemove`, `fresh`). None beat the plain gap:
  `fresh` −1.57, `mark` −1.65, `gap_d1` +0.17, `gap_d2` +0.42 against `gap` +0.61 (weekly tails,
  futures). The state is measured over the whole window; weighting it toward "just now" makes it
  noise.
* **Confirmation by signed full-room flow** (fade a mark only once the desks have started to push
  the other way): tested in the engine, monotone in the wrong direction — confirm 0/0.5/1/2 gives
  −0.14 / −0.62 / −1.38 / −1.55. Rejected.
* **Cool-down after a stop-out** (a name that cost you its stop is shunned for 2–4 weeks):
  −1.12 and −1.89. Rejected — and informative: the re-entry *is* the trade. Marks revert, and being
  out of them for a month is worse than paying the stop again. The fix is fewer marks and a lean,
  not retreat.
* Attendance state, quartiles, the trailing-four-weeks ranking and the invariant that the same
  number must exist on spot: unchanged from round 1/2, unchanged behaviour in both markets.

## Sensitivity (weekly-tail proxy `eval3.py` + engine `grid.py`, `lab5.py`)
* window (weeks): 4 → −0.83, 5 → −1.23, 6 → −0.14, 7 → −0.92, 8 → −0.85, 10 → −0.81, 13 → −1.30,
  16 → −0.38, 20 → −0.81. Honest reading: 6 is the best and 16 the second, and the shape is bumpy —
  this is the least comfortable number in the book. What is *not* bumpy is the direction: wide
  windows and wide bands beat narrow ones everywhere, and every narrow variant fails the −1.0 block
  gate while every wide one passes it.
* band: 4 → −1.60, 8 → −1.64, 16 → −1.51, 24 → −0.83 at the round-2 window; at 6 weeks 4/8/16/24 →
  −0.98/−1.40/−1.21/−0.33. Monotone toward sticky. 48 → −1.20 (too frozen). 24 sits in the middle
  of a plateau, which is why it was chosen over 36.
* per_side: 8 → −0.83, 12 → −0.09, 16 → −0.38 (breadth falls and the wild tail names dominate).
* target vol: 0.045 → −0.09, 0.05 → −0.12, 0.055 → −0.14; realised 4.3/4.7/5.1% — the target lands,
  which round 2's did not. Entered 0.05 as the middle of the range the rules ask for.
* tilt: 0.5 → −0.33, 0.55 → −0.22, 0.6 → −0.14, 0.65 → −0.21, 0.7 → −0.38; worst block −0.77, −0.41,
  −0.04, +0.06, −0.07. Flat enough to trust the sign, and the sign is the mechanism.
* Both markets independently: the same gap score is positive in 5/5 futures blocks and 5/5 spot
  blocks in the weekly tails (futures mean +1.70, spot mean +3.76), so the attendance state is not
  one season and not one market. The entered plumbing was chosen on futures and spot also improves
  (round-2 spot unique +0.28 at 7.2% vol → +0.11 at 5.6% vol, no limit broken).

## What I would still distrust
* The score is carried by E4 (+1.99). The other four blocks are between −0.02 and +0.72, which is
  why the mean-minus-spread score is still slightly negative even though no block is bad. A hidden
  period that looks like E2 or E5 will not pay much.
* `band = 24` on a ~40-coin universe means a name is dropped only when it crosses to the wrong side
  of the ranking. That is the right behaviour for a slow correction, but it makes the book depend on
  what the window looked like when a name first entered. If the hidden dates are thin-name
  dominated, expect stop churn again.
* Fills: the engine caps a new order at 0.1% of the coin's last 24 hours, so the short leg of a
  thin mark is often not filled at all. That protects the account (the gross actually asked for
  averaged 0.13 in E2) and hides part of the edge. It is a fact of the rules, not of the idea, and
  it will be different on hidden dates.
* Spot 2019-01→2019-04 (a +75% quarter) is the worst spot block for the tilted book: a lean short
  costs more than the marks earn in a melt-up. The tilt is a futures-motivated choice and it is the
  one number here that could be wrong on unseen dates — at 0.5 the futures score is −0.33 with a
  −0.77 worst block, which still passes both gates, if the lean ever looks like the mistake.

## Next round, if there were one
1. Measure the *time to correction* directly: for each empty-room mark, the distribution of hours
   until its full-room re-trade, by block. If it lengthened in 2021-22, the window should be a
   function of the market's own attendance, not a constant 6 weeks.
2. A book that can only lose 18% per name should perhaps short the mark in the *liquid* names only
   and take the thin ones as longs-of-the-other-side; untested.
3. The gap's incremental value over plain churn/momentum was checked by regression in rounds 1-2 and
   by the directional splits this round; a clean "gap after neutralising past return and dollar
   rank" tail is still worth having.

## Files
`strategy.py` (entered), `configuration.json`, `idea.json` (unchanged idea), `final.json` = round 3.
`lab3.py` weekly feature panel for both markets (`p3-*.parquet` in scratch), `eval3.py` weekly tails
with long/short leg attribution per block, `diag.py` the no-stop vs as-traded reconstruction,
`grid.py`/`lab4.py`/`lab5.py` engine harnesses, `vlab/` the switchable laboratory book,
`strategy_round1_backup.py` / `strategy_round2_promoted.py` the earlier books. Kit files are
read-only and untouched.
