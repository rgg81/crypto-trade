# Round 1 notes — reversion of forced-flow dislocations

## The idea
Gap between the current close and the quiet-hours VWAP (hours where
quote_volume and trades are within 1.5x of the coin's own hour-of-day norm),
over the last ~1512h (6 weeks). Long the coins most below their quiet VWAP
(the concession taken by someone who obeyed a price), short those most above.
Condition: the surge that made the gap is SPENT — surge-hour dollars
(>=2.5x the hod norm) of the last week are <=8% of that week's flow.

## What I measured (all weekly, Mondays, beyond-market, block by block)
1. Plain gap, L=672..2016h, futures: 12-week gap gives Q1-Q5 spread +0.35..+0.52
   %/wk, positive in 4/5 named eras, biggest block share 50% (<60% rule ok).
   L=672 is NEGATIVE (short-window gap is trend, not dislocation). Spot 2018-20:
   negative at every L — no perpetual leverage there, the payer of the
   concession doesn't exist. Direction is market-dependent, tied to leverage.
2. Hour-of-day taker imbalance in futures is tiny (median |imb| 6%, 99.9th pct
   ~50%): fixed absolute surge thresholds give almost no events in futures.
   Per-coin percentile or volume-ratio-only surge definition is mandatory.
3. The exhaustion check is the payload, but it must be TIGHT: futures tails
   conditioned on surge-$-share of last week <=3% give spread +1.86 %/wk,
   positive 4/5 blocks and both sides; at <=8% the same test collapses to
   +0.13%/wk (49% positive weeks) — re-surging coins poison it. n_elig at
   <=3% ~4-10 coins/week: a hard gate cannot fill 16 positions (breadth rule).
   Stabilization filters (|gap_72h| < 0.6|gap| etc.) do NOT beat the 3% gate.
4. Direct weekly-hold simulation of the tail book (no stops, equal weight,
   entry at last close): with exh<=0.08, per-era Sharpe [15.3, 0.8, 5.1, 14.8,
   1.7], pooled ~+1.7 — BUT only ~9.5 coins pass the gate per week on average:
   a hard gate cannot fill 16 positions (breadth>=12 rule).

## What failed in the real backtest (stops+costs on)
The live replay at official (doubled) costs is NEGATIVE: score -0.7..-1.3 for
all tilt/look combos tried. Diagnosis, not finished in round 1:
- ~667 stop hits over 3.4y = ~2.5/week of a 16-position book. Reversion longs
  buy recent losers; an 18% stop (the max allowed) fires in cascades before
  the repayment, realizing the bottom. The stop-sweep showed no sensitivity
  because stop_from_vol is pinned at the 18% cap for these volatilities.
- Entry at Monday 03:00 (4h after the measured close) also shaves the edge.
- So: the WEEKLY-HOLD measurement says the concession is repaid; the engine
  will not let me hold it without stops, and stops are where the money leaks.

## Current book (/work/lane)
strategy.py + configuration.json: L=1512h, per_side=8, target vol 5.5%,
stop_multiple 6 (clipped to 18%), exhausted coins at full weight, unspent at
0.1 (soft conditioning keeps breadth legal: ~15.2 effective positions, costs
~1.4%/yr, turnover 4.0/yr, 0 invalid weeks both markets, no limits broken).
Local replay score -0.74 (eras -0.72,-0.69,+0.39,-0.33,+0.04). Valid, gated
clean, but BELOW breakeven as-is: keep only if nothing better is found.

## Next round, in priority order
0. Re-run the book with exhaust_share=0.03 and tilt 0.1: the tight gate is
   where the measured edge lives; soft tilt keeps breadth by promoting the
   next-best gaps at 10% weight. Also replicate the 18%-stop damage directly
   in the hourly arrays (path check) before trusting any weekly-hold number.
1. Make the held book survive stops: buy the dislocation only AFTER it stops
   bleeding (e.g. require the last 24-48h range < coin norm, or last close
   above quiet VWAP of the last 3 days), so the 18% stop cannot be hit in
   week 1. Measure the weekly pnl of the book WITH 18% stops from the arrays.
2. Concentrate on the long side only where measured stronger (Q1 +0.31 vs Q5
   -0.21/wk); fund shorts with low-gap-beta names or use net-long within the
   0.35 enforce limit — shorts in manias are the -1.2 era killer.
3. Try gap vs quiet VWAP anchored on the pre-surge week only (event form):
   pre-surge VWAP had no flow after mid-2022 at strict thresholds; loosen to
   the coin's own 97-99th percentile volume ratio.
4. Costs are fine (~1.4%/yr); the leak is stops, not fees.

## Robustness notes
- Never names dates or coins; only venue-internal, relative quantities.

## ROUND 1 FINAL STATE (session 2, after organizer restart) — read this first next round
Book in place: strategy.py (float32 load, quiet-VWAP gap, inverse-daily-vol sizing,
spent = weight BONUS not gate, stop = stop_from_vol clipped to max_stop*(1-1e-6)),
configuration.json = {look_hours 1512, per_side 8, target vol 0.055, stop_multiple 6,
exhaust_bonus 2.0}. check_lane: PASSED. 0 invalid weeks, 0 limits broken,
breadth 14.5/14.3, costs 1.2%/1.0% per yr, turnover 3.4/2.9.
Local replay score -1.21 (futures eras -0.56 -1.58 +0.20 -0.64 -0.12).
Config variants tried after the fix: nobonus -1.23, per12 -1.40, stop3 -1.21
(identical: all stops are clipped to the 18% cap anyway), look2016 -1.42.
So the CURRENT BOOK IS STILL LOSING. It is left in place only because it is valid
and the measured effect below is real; it is NOT yet a passing book.

### Measurements made this session (weekly Mondays, 40-coin universe, beyond the
### daily average SUMMED over the week, entry at the Sunday close, hourly paths)
1. CRITICAL BUG FOUND: stop_from_vol on float32 vol returns 0.18000000715 > max_stop
   0.18 -> STOP_RANGE -> EVERY book invalid -> the whole replay is flat and the
   sweep shows score +0.00 with 'invalid weeks'. Any float32 pipeline MUST clip
   stops with hi = max_stop*(1-1e-6). This cost a whole sweep; check 'inv' first.
2. Weekly market return for beyond-market must be SUM of 7 daily average values,
   not asof(w+7d)-asof(w). With the wrong one, block numbers swing by +-15 %/wk
   and the earlier session's "+0.35..0.52 %/wk spread" is not reproducible.
3. Corrected numbers, futures, gap quintiles (no stops, costs off): means of the
   5 quintiles = [+0.14, -0.41, +0.02, +0.42, +0.02] %/wk -> NOT monotone. By the
   idea's own fails_if clause the concession is not repaid in the raw mean.
4. But the SAME tails WITH an 18% stop on the hourly path (futures, k=8/side):
   total +0.67 %/wk, POSITIVE IN 5/5 BLOCKS (+1.3 +0.5 +0.9 +0.2 +0.5), largest
   block share 38% (<60%). Long leg +0.2, short leg +1.2. Stop-hit rate 14%/week
   of the long leg, 19% of the short leg. Spot: +0.43 %/wk, 2/3 blocks.
   gap/vol ranking is slightly worse than raw gap (+0.52 vs +0.67).
5. Exhaustion (spent<=3%) raises it (+1.14 %/wk stop-adjusted) but only ~4 coins
   pass per week (median 1) -> 22% of weeks have >=8 names: unusable as a gate,
   and block B1/B2 go negative. Kept as a bonus (bonus 2.0 vs 0.0 changes little
   in the live replay: -1.21 vs -1.23).
6. Fill delay test (entry 1h vs 5h vs 25h after the measured close, 18% stops,
   futures): +0.55 / +0.56 / +0.41 %/wk. The edge survives the Monday 03:00 fill.
   So the loss in the live replay is NOT the entry timing.

### The open contradiction (the thing to solve in round 2)
Held-to-Monday book with stops = +0.55..0.67 %/wk beyond market; the real engine
with the same signal = negative unique Sharpe in 4/5 eras. Differences still
unpriced in my measurement:
 (a) gap-through fills: the engine stops at the first hourly close beyond -18%,
     and in a cascade that close is often -25%..-35%. My sl/ss used exactly -18%.
     Reproduce with sl = r[hit] (the actual close), not -0.18, and see if the
     +0.67 survives. THIS IS THE FIRST THING TO DO.
 (b) inverse-vol sizing puts the most weight on the calmest (least dislocated)
     names; the measured edge is equal-weighted. Test equal weight per side.
 (c) funding: shorts pay/receive; futures-only drag not in my measurement.
 (d) drawdown_risk_scale + vol targeting shrink the book exactly in the cascades
     where the repayment happens.
 (e) turnover: the gap list churns weekly (turnover 3.4/yr, costs ~1.2%/yr, ok).
If (a) kills it, the honest conclusion is that the idea as scored (fails_if #1)
does not hold in the mean and round 2 must either re-shape the event (entry only
where the stop cannot gap: low vol AND already-stabilised names) or use the
replace-idea option.

