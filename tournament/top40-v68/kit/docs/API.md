# Strategy API

```python
from booksdk import Book, Position

def build_strategy(configuration):
    class Strategy:
        def decide(self, ctx):
            coin = ctx.universe[0].symbol
            return Book((Position(coin, 0.05, 0.10),))   # symbol, weight, stop distance
    return Strategy()
```

A weight is a share of capital: positive is long, negative is short. A stop of `0.10` closes the
position after a 10% move against it. `Book(())` holds nothing. The object lives for the whole
replay, so it can remember things between weeks.

## `ctx`: only what was known at the decision

| | |
|---|---|
| `ctx.decision_time` | this Monday, 00:00 UTC |
| `ctx.universe` | this week's coins: `symbol`, `rank`, `median_quote_volume` |
| `ctx.bars(field, hours=, symbols=None)` | table of hourly bars, one column per coin. Fields: `open high low close volume quote_volume trades taker_buy_volume taker_buy_quote_volume`. Missing hours are NaN. At most 17,520 hours |
| `ctx.benchmark("BTC", field, hours=)` | the same for BTC or ETH, as one series |
| `ctx.funding(days=, symbols=None)` | funding payments: `funding_time symbol rate mark_price interval_hours`. A positive rate is paid by longs to shorts. Empty on `spot` |
| `ctx.membership_history(weeks=)` | the coin lists of past weeks |
| `ctx.notices()` | announced delistings, swaps and settlements: `notice_id symbol kind announced_at settlement_at`. Empty on `spot` |
| `ctx.rng()` | a random generator that is the same in every replay of the same week |
| `ctx.account` | `equity cash high_water maximum_drawdown halted positions` |
| `ctx.previous_book` | your last valid book, or `None` |
| `ctx.limits` | the limits of a book. Use these, do not type the numbers |

`symbols` may name any coin that has been in the list up to this week. A symbol with `@` and a date is a
later listing under a ticker that an older coin had used.

## Helpers in `booksdk`

- `enforce_exposure_limits(weights, ctx.limits)`: trims weights until they respect the limits on one coin, on the total
  and on longs minus shorts. It adds no positions: with few coins the effective number can still be below 12.
- `dual_window_vol(hourly_returns, weights)`: yearly volatility of a book, the larger of its last 7
  and 21 days.
- `stop_from_vol(daily_volatility, multiple, limits=ctx.limits)`: stop distances per coin, `multiple` times the *weekly*
  volatility (daily times the root of 7), kept between 3% and 18%.
- `drawdown_risk_scale(ctx.account)`: 1.0 near the peak, falling to 0.2 at a 9% drawdown. It protects
  the account from the 15% limit, but a book that stays below its peak stays small.
- `factor_health_scale(weekly_returns)`: smaller while a signal's own recent weeks are bad.
- `crash_de_risk_scale(close)`: smaller during a market fall or a volatility jump.
- `xs_rank`, `xs_zscore`, `winsorize`, `ewm_vol`, `realized_vol`, `funding_annualised`,
  `neutralize`, `covariance`. `make_valid` always invests 100%, which is far above the volatility to aim for.

These are tools, not suggestions. You need none of them.

## Research

```python
import sys; sys.path.insert(0, "/work/kit")
from marketdata import MarketData       # raw tables: .panel("close"), .funding(), .membership()
from backtest import Tape, simulate, summary, beyond_market, market_type

from strategy import build_strategy                                   # yours, from /work/lane
configuration = {}                                                   # its numbers
tapes = [Tape("spot"), Tape("futures")]                              # load once
results = [simulate(t, build_strategy, configuration) for t in tapes]  # about 20 seconds
print(summary(*results))                                             # score, by type, limits
```

`MarketData("spot")` and `MarketData("futures")` give the raw tables. `summary` takes one market or both.
`beyond_market(result)` holds the daily returns after removing the market, `market_type(result)` the type of
market of each day. `simulate` follows the official engine closely. Pass `start=` and `end=` (Mondays) to
replay part of the years.

To test an idea on data it was not tuned on, tune it on one market or on some of the years and look at the rest
once.
