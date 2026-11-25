# V16 deterministic strategy interface

Measure yourself with `t14 simulate`, not with a private backtest: it runs this exact engine and
accounting on the training window, so what it reports is what the host sees.

Import `Book`, `Position`, `Feature`, `FeatureSet` or `PipelineStrategy` from `t16sdk`.

Define `build_strategy(configuration)`, returning an object with `decide(ctx)`.

The context supplies universe, causal bars, funding, notices, previous_book and account.

A `fit(training)` method is called only at the frozen causal refit cutoffs.

Return a `Book` of `Position(symbol, weight, stop)`, where weight is a signed fraction of account
equity and stop is a fractional price distance, including an empty book when justified.

The host owns prices, actual fills, pending exits, cash, funding, stops and risk governors.

For offline research, `from t14data import TrainingData`; `TrainingData()` opens only the supplied
clipped mount.

Training panels use bar opening timestamps; features become available after their bar closes. Call
`TrainingData().summary()` for coverage and the trailing realised-volatility distribution: this
universe runs far above equity volatility, so a bound chosen for equities flattens the whole
cross-section instead of trimming an outlier.

Open interest is NOT available in this edition: the upstream source retains only 30 days, so no
week of this calendar has an observation and the accessor raises. Mature labels before fitting.

Ranking footgun: `make_valid` keeps the largest `|score|` names and signs each weight like its
score, so a raw return longs the biggest winners AND shorts the biggest losers. For a long-only or
best-to-worst book, wrap the score in `rank_by_value` first:
`make_valid(rank_by_value(scores), ...)`.

Controls are execution-matched by construction: `comparators.json` names a source per comparison
and no configuration, and the host runs every control with your main configuration. A control
therefore differs from your book only in its signal.

Use `t14 --help` and read `docs/RULES.json` before feedback. No language model calls occur in
trading.

## Data shapes, before you rank anything

Each accessor returns one fixed shape, stated in its docstring. A wrong shape does not raise: the
frame comes back empty or misindexed, your ranking finds no members, and the book is empty. That
measures as zero fills and zero activity — a total loss that looks like a strategy bug in your
thesis rather than in one call.

```
ctx.bars(field, hours=..., symbols=...)    WIDE   index = hourly open_time, columns = symbols
ctx.funding(days=..., symbols=...)         LONG   columns = funding_time, symbol, rate,
                                                  mark_price, interval_hours; one row per event
ctx.open_interest(...)                     raises in this edition (no retained history)
ctx.benchmark("BTC"|"ETH", field, hours=)  Series indexed by hourly open_time
ctx.membership_history(weeks=...)          LONG   columns = week, symbol, rank,
                                                  median_quote_volume
```

Funding is the one that catches people. It is a long event frame, not a per-symbol series, and its
index is a row counter. Aggregate it with the shipped helper instead of hand-rolling a groupby:

```python
from t16sdk import funding_annualised

funding = ctx.funding(days=8, symbols=symbols)     # long frame, one row per funding event
rate = funding_annualised(funding, days=8)         # Series indexed by symbol, annualised
if rate.empty:
    return Book(())
shorts = list(rate.sort_values(ascending=False).index[:per_side])   # longs pay: crowded
longs = list(rate.sort_values().index[:per_side])                   # cheap to hold
```

`ctx.funding(days=d)` returns every event with `decision_time - d <= funding_time <
decision_time`, and refuses `d > 730`. A symbol with no event inside the window is simply absent
from the frame, so compare lengths against what your book needs before you size it.