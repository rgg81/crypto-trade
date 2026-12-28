# Top 40 V66: results

Finished 2026-12-28. **Final book: positive, not proven.** The rules are in `PLAN.md`; the numbers come from
`tools/v66_tests.py table`, `final.json` and `proof.json`.

## The final book in the hidden era (spot, 2018-05-07 to 2020-06-28, one try)

| | Result | Needed for "proven" |
|---|---|---|
| Sharpe | +0.33 (t 0.49) | t of 1.645, a Sharpe of about 1.1 |
| Return after costs, at the book's own volatility (about 3.5% a year) | +2.3% | |
| Largest drawdown, at 10% volatility | 13.2% | below 15%: met |
| Crash quarters, at 10% volatility | -9.0% | not below -7.5%: **missed** |
| Rally quarters, at 10% volatility | +7.3% | not below -7.5%: met |
| Flat quarters, at 10% volatility | +8.6% | not below -7.5%: met |

The average coin lost 82% in those years. By year the book made -0.5% (2018), -0.2% (2019) and +3.0% (2020).

**Compared with luck:** none of 40 random books reached +0.33; the best had +0.13, the middle one -0.93, and 2 of 40
were above zero. On the hidden coins 1 of 40 random books would have joined, against 5 of the 12 teams.

## Every team

Unique Sharpe on visible and hidden coins; in the era the plain Sharpe, the return, and the return in each
market condition at 10% volatility. The single books' era results are for information and decide nothing.

| Team | Idea | Visible | Hidden coins | Share | Era Sharpe | Era return | Crash | Rally | Flat |
|---|---|---|---|---|---|---|---|---|---|
| 01 | market trend | +1.81 | +0.95 | 56% | +0.49 | +4.8% | -10.9% | +8.1% | +14.2% |
| 02 | market crowd | +1.14 | +0.41 | 21% | +0.22 | +1.3% | +2.3% | +3.6% | -2.1% |
| 06 | clock | +0.62 | +0.24 | 10% | -0.10 | -1.7% | -0.6% | +0.6% | -3.1% |
| 09 | close relatives | +0.06 | +0.23 | 13% | -0.37 | -4.0% | -5.3% | +2.1% | -5.4% |
| 07 | lottery | +0.56 | +0.02 | 1% | -0.50 | -3.9% | -1.9% | +2.9% | -12.0% |
| 05 | late followers | +0.06 | -0.06 | out | -1.49 | -10.4% | -18.9% | -5.8% | -6.1% |
| 10 | trapped holders | -0.13 | -0.18 | out | -0.40 | -4.8% | -3.3% | +4.1% | -9.8% |
| 04 | forced trades | +0.12 | -0.33 | out | -1.75 | -9.4% | -22.7% | -5.2% | -7.3% |
| 08 | attention | +0.55 | -0.53 | out | -0.84 | -7.7% | -9.7% | -3.9% | -5.0% |
| 12 | free choice | +0.59 | -0.54 | out | -0.60 | -4.6% | -9.3% | -1.0% | -3.1% |
| 11 | machine learning | -0.12 | -0.73 | out | -1.34 | -8.9% | -13.1% | -1.0% | -13.7% |
| 03 | coin age | +0.02 | -0.77 | out | -0.82 | -6.5% | -11.6% | +1.1% | -7.1% |

Simple books in the era: momentum -0.07, mix -0.12, trend -0.14, holding coins -1.40. Carry never trades there,
because spot has no funding.

## What it means

- **Betting on the direction of the whole market is what worked.** Teams 01 and 02 are the only ones above zero in
  all three tests. Every idea that picks coins against each other lost in the era.
- **Two and a bit years cannot prove a Sharpe of 0.3.** That the book beat all random books speaks for it, that its
  t-value is 0.49 speaks against calling it proven.
- **It is not an all-weather book.** Team 01 loses in crash quarters, and it holds more than half of the money.
- The visible scores were far too good: +1.81 became +0.95 on hidden coins and +0.49 in the era.

## Known flaws

- Teams 01-08 researched under another score than teams 09-12, and all teams had read about an earlier edition until
  2026-12-27 21:15 UTC (`PLAN.md`).
- The book did not trade in one of 112 weeks, 2020-02-10 to 02-16: Binance has no bars for one hour of the day
  before, and the list rule then leaves out every coin. One week cannot change the verdict.
- The first run stopped after the verdict was written, at the carry book, which never trades. Fixed for the
  comparison books only (`d8f31ce9`).
