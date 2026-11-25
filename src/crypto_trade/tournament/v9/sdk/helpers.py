"""Generic strategy helpers. None of them is a signal.

- ``make_valid`` projects raw scores into a valid book.
- ``stop_from_vol`` sizes stops from volatility.
- ``resample_ohlcv`` aggregates 1h bars into coarser complete bars.
- ``log_returns``, ``realized_vol`` and ``ewm_vol`` give returns and annualised volatility.
- ``xs_rank``, ``xs_zscore`` and ``winsorize`` transform one cross-section (one row).
- ``funding_annualised`` turns a funding window into an annual carry per symbol.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Literal

import numpy as np
import pandas as pd
from pandas.tseries.frequencies import to_offset

from .api import Book, BookLimits, Member, Position
from .validate import BookInvalid, Violation, _real, _universe_symbols, validate_book

# Crypto trades every day: mirrors policy.POLICY.scoring.annualisation_days (the SDK may not import
# the policy module).
DAYS_PER_YEAR = 365.0

_PROJECTION_ROUNDS = 100
_PROJECTION_TOLERANCE = 1e-15

_AGGREGATIONS = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
    "quote_volume": "sum",
    "trades": "sum",
    "taker_buy_volume": "sum",
    "taker_buy_quote_volume": "sum",
}


def make_valid(
    scores: Mapping[str, float] | pd.Series,
    universe: Sequence[Member] | Sequence[str],
    *,
    n: int,
    stops: float | Mapping[str, float] | pd.Series,
    limits: BookLimits = BookLimits(),
    weighting: Literal["score", "equal"] = "score",
) -> Book:
    """An ``n``-name book from raw scores: the largest ``|score|`` names, sized by ``|score|`` (or
    equally), signed like their scores, with every rule satisfied.

    1. Keep the universe symbols whose score is a finite, non-zero number. Symbols outside the
       universe, and missing, NaN, infinite or zero scores, are dropped.
    2. Sort by ``|score|``, largest first. Ties go to the better universe rank; for a universe of
       plain symbols, to the earlier one in the list.
    3. Take the first ``n``. Fewer than ``n`` usable names, or ``n`` outside
       ``[min_positions, max_positions]``, raises ``BookInvalid`` (``TOO_FEW`` or ``TOO_MANY``).
    4. Size each name: ``"equal"`` gives ``1/n``; ``"score"`` gives ``|s| / sum(|s|)``.
    5. Project the sizes into ``[min_abs_weight, max_abs_weight]`` with a sum of ``gross``, in
       rounds. Each round clips every size to the bounds, then spreads the residual (``gross``
       minus the clipped sum) over the interior names, those strictly inside the bounds, in
       proportion to their sizes. A clipped name stays clipped. Only when no name is interior
       does the residual go instead to the names that can move its way: below the cap when weight
       is missing, above the floor when there is a surplus. Rounds repeat until no size moves by
       more than 1e-15 (at most 100); a last clip removes rounding overshoot.
    6. Sign each weight like its score.
    7. ``stops`` is one distance for every name, or a mapping by symbol (a ``pd.Series`` such as
       ``stop_from_vol`` returns works too) that must cover every chosen symbol, else
       ``KeyError``. Every stop is clipped to ``[min_stop, max_stop]``.
    8. Return the book sorted by symbol, checked by ``validate_book``, so it is always valid.
    """

    if weighting not in ("score", "equal"):
        raise ValueError(f"weighting must be 'score' or 'equal', got {weighting!r}")
    if n == 0 or limits.gross == 0:
        return Book(())
    by_symbol = _by_symbol(scores, "scores")
    symbols = _universe_symbols(universe)
    ranks = [m.rank if isinstance(m, Member) else i for i, m in enumerate(universe)]
    usable: list[tuple[str, int, float]] = []
    for symbol, rank in zip(symbols, ranks, strict=True):
        score = _real(by_symbol.get(symbol))
        if score is not None and math.isfinite(score) and score != 0.0:
            usable.append((symbol, rank, score))
    usable.sort(key=lambda entry: (-abs(entry[2]), entry[1]))

    if n < limits.min_positions:
        detail = f"n={n} is below min_positions={limits.min_positions}"
        raise BookInvalid((Violation("TOO_FEW", detail),))
    if n > limits.max_positions:
        detail = f"n={n} is above max_positions={limits.max_positions}"
        raise BookInvalid((Violation("TOO_MANY", detail),))
    if len(usable) < n:
        detail = f"only {len(usable)} universe symbols have a finite, non-zero score; n={n}"
        raise BookInvalid((Violation("TOO_FEW", detail),))
    chosen = usable[:n]

    if weighting == "equal":
        sizes = np.full(n, 1.0 / n)
    else:
        # |s| / sum(|s|), computed on |s| / max|s| so the sum cannot overflow for huge scores
        largest = max(abs(score) for _, _, score in chosen)
        scaled = [abs(score) / largest for _, _, score in chosen]
        total = math.fsum(scaled)
        sizes = np.array([value / total for value in scaled])
    sizes = _project(sizes * limits.gross, limits)

    stop_by_symbol = _stops(stops, [symbol for symbol, _, _ in chosen])
    positions = [
        Position(
            symbol,
            math.copysign(float(size), score),
            _clip(stop_by_symbol[symbol], limits.min_stop, limits.max_stop),
        )
        for (symbol, _, score), size in zip(chosen, sizes, strict=True)
    ]
    positions.sort(key=lambda position: position.symbol)
    return validate_book(Book(tuple(positions)), symbols, limits)


def rank_by_value(scores: Mapping[str, float] | pd.Series) -> dict[str, float]:
    """Map signed scores to a strictly positive, order-preserving rank score.

    ``make_valid`` ranks by absolute magnitude and signs each weight like its score, so a raw
    return ranks the biggest losers as highly as the biggest winners and builds a long/short book
    where a long-only book was intended::

        make_valid({"AAA": 0.40, "CCC": -0.38}, universe, ...)  # longs AAA and SHORTS CCC

    Pass this helper's result instead when the score is a value you want ranked best to worst.
    The strongest value gets the largest rank, every name keeps its relative order, and every
    rank is positive, so ``make_valid`` builds a long-only book::

        make_valid(rank_by_value(scores), universe, ...)
    """
    by_symbol = _by_symbol(scores, "scores")
    ordered = sorted(
        ((symbol, value) for symbol, value in by_symbol.items() if math.isfinite(value)),
        key=lambda item: (-item[1], item[0]),
    )
    return {symbol: float(len(ordered) - index) for index, (symbol, _) in enumerate(ordered)}


def stop_from_vol(
    daily_vol: pd.Series,
    k: float,
    *,
    horizon_days: float = 7.0,
    limits: BookLimits = BookLimits(),
) -> pd.Series:
    """Stop distances ``k * daily_vol * sqrt(horizon_days)``, clipped to ``[min_stop, max_stop]``.

    ``daily_vol`` is each symbol's daily standard deviation of returns (not annualised); the
    default horizon is the 7-day holding week. NaN stays NaN, and ``make_valid`` refuses a NaN
    stop.
    """

    return (k * daily_vol * math.sqrt(horizon_days)).clip(limits.min_stop, limits.max_stop)


def resample_ohlcv(bars: Mapping[str, pd.DataFrame], rule: str) -> dict[str, pd.DataFrame]:
    """Aggregate wide bar frames, keyed by ``BAR_FIELDS`` field, into coarser bars of ``rule``.

    Open takes the first value, high the max, low the min, close the last, and volumes and trades
    the sum. Buckets are closed on the left and labelled by their left edge. For rules that divide
    a day (``"4h"``, ``"8h"``, ``"1D"``) they align to UTC midnight; ``"W-MON"`` gives Monday
    weeks.

    Only complete buckets are returned. A bucket is complete when every step of the input's time
    grid inside it is in the index, so the partial buckets at either end of a window are dropped.
    Inside a complete bucket, missing values are skipped; a symbol with no value at all gets NaN,
    never a zero volume.
    """

    unknown = [field for field in bars if field not in _AGGREGATIONS]
    if unknown:
        raise ValueError(f"no aggregation for {unknown}; known fields are {list(_AGGREGATIONS)}")
    aggregated: dict[str, pd.DataFrame] = {}
    for field, frame in bars.items():
        buckets = frame.resample(rule, closed="left", label="left")
        how = _AGGREGATIONS[field]
        result = buckets.sum(min_count=1) if how == "sum" else getattr(buckets, how)()
        aggregated[field] = result.loc[_complete_buckets(frame.index, rule)]
    return aggregated


def log_returns(close: pd.DataFrame) -> pd.DataFrame:
    """``log(close[t] / close[t - 1])`` per column; NaN where either close is missing."""

    return np.log(close / close.shift(1))


def realized_vol(returns: pd.DataFrame, window: int, *, periods_per_year: float) -> pd.DataFrame:
    """Annualised rolling volatility: the sample standard deviation (ddof=1) of the last
    ``window`` returns times ``sqrt(periods_per_year)``. NaN until a full window exists."""

    return returns.rolling(window, min_periods=window).std() * math.sqrt(periods_per_year)


def ewm_vol(returns: pd.DataFrame, halflife: float, *, periods_per_year: float) -> pd.DataFrame:
    """Annualised exponentially weighted volatility: the bias-corrected weighted standard deviation
    (pandas ``ewm(halflife=halflife).std()``) times ``sqrt(periods_per_year)``."""

    return returns.ewm(halflife=halflife).std() * math.sqrt(periods_per_year)


def xs_rank(row: pd.Series) -> pd.Series:
    """Cross-sectional percentile rank in (0, 1]. The largest value ranks 1, ties share their
    average rank, and NaN stays NaN without being counted."""

    return row.rank(pct=True)


def xs_zscore(row: pd.Series) -> pd.Series:
    """``(row - mean) / std`` over the non-NaN entries, with the sample std (ddof=1). NaN stays
    NaN. A row with fewer than two distinct values has no spread, so it comes back all NaN."""

    std = row.std()
    if not std > 0 or row.min() == row.max():
        return pd.Series(np.nan, index=row.index, name=row.name, dtype=float)
    return (row - row.mean()) / std


def winsorize(row: pd.Series, q: float) -> pd.Series:
    """``row`` clipped to its ``q`` and ``1 - q`` quantiles, linearly interpolated over the non-NaN
    entries, with ``0 <= q <= 0.5``. NaN stays NaN."""

    if not 0.0 <= q <= 0.5:
        raise ValueError(f"q must be in [0, 0.5], got {q!r}")
    return row.clip(row.quantile(q), row.quantile(1.0 - q))


def funding_annualised(funding: pd.DataFrame, *, days: int) -> pd.Series:
    """Annualised funding per symbol over a ``ctx.funding(days=days)`` frame: the mean rate times
    the events per year, where events per year = the symbol's event count / ``days`` * 365.

    This is what the window's funding adds up to over a year. A symbol listed for only part of
    the window, or charged on a longer interval, has fewer events and so a smaller figure. Positive
    means longs pay shorts. Symbols come in the order of their first event in ``funding``.
    """

    if not days > 0:
        raise ValueError(f"days must be positive, got {days!r}")
    rates = funding.groupby("symbol", sort=False)["rate"]
    per_year = rates.count() * DAYS_PER_YEAR / days
    return (rates.mean() * per_year).rename("funding_annualised")


def _by_symbol(values: object, what: str) -> Mapping[object, object]:
    """``values`` as a mapping by symbol: a ``Mapping`` as is, a ``pd.Series`` by its index."""

    if isinstance(values, pd.Series):
        if values.index.has_duplicates:
            raise ValueError(f"{what} lists a symbol more than once")
        return values.to_dict()
    if isinstance(values, Mapping):
        return values
    raise TypeError(f"{what} must be a mapping or a pd.Series by symbol, not a {type(values)}")


def _stops(stops: object, symbols: list[str]) -> dict[str, float]:
    """One stop per chosen symbol: a single number for all, or each symbol's entry in a mapping.
    An entry that is not a number becomes NaN, which validation then refuses."""

    single = _real(stops)
    if single is not None:
        return dict.fromkeys(symbols, single)
    by_symbol = _by_symbol(stops, "stops")
    missing = [symbol for symbol in symbols if symbol not in by_symbol]
    if missing:
        raise KeyError(f"stops has no entry for {missing}")
    result = {}
    for symbol in symbols:
        stop = _real(by_symbol[symbol])
        result[symbol] = math.nan if stop is None else stop
    return result


def _clip(value: float, low: float, high: float) -> float:
    """``value`` clipped to ``[low, high]``; NaN stays NaN, so validation can refuse it."""

    return value if math.isnan(value) else min(max(value, low), high)


def _project(sizes: np.ndarray, limits: BookLimits) -> np.ndarray:
    """Sizes clipped into the weight bounds with a sum of ``limits.gross`` (``make_valid`` step 5).

    Each round clips every size to the bounds, then spreads the residual (``gross`` minus the
    clipped sum) over the interior names, those strictly inside the bounds, in proportion to their
    sizes; a clipped name stays clipped. Only when no name is interior (a clip pinned them all) does
    the residual go instead to the names that can move its way: below the cap when weight is
    missing, above the floor when there is a surplus. Rounds stop when no size moves by ``1e-15``,
    after at most 100. A last clip removes rounding overshoot, so the bounds hold exactly.
    """

    low, high, target = limits.min_abs_weight, limits.max_abs_weight, limits.gross
    current = np.asarray(sizes, dtype=float)
    for _ in range(_PROJECTION_ROUNDS):
        clipped = np.clip(current, low, high)
        residual = target - math.fsum(clipped)
        movers = (clipped > low) & (clipped < high)
        if not movers.any():  # every name sits on a bound: the fallback
            movers = clipped < high if residual > 0 else clipped > low
        if residual != 0 and movers.any():
            share = clipped[movers]
            clipped[movers] = share + residual * share / math.fsum(share)
        moved = float(np.max(np.abs(clipped - current)))
        current = clipped
        if moved < _PROJECTION_TOLERANCE:
            break
    return np.clip(current, low, high)


def _complete_buckets(index: pd.DatetimeIndex, rule: str) -> pd.DatetimeIndex:
    """Left edges of the ``rule`` buckets that hold every step of ``index``'s time grid."""

    counts = pd.Series(1, index=index).resample(rule, closed="left", label="left").count()
    starts = counts.index
    expected = ((starts + to_offset(rule)) - starts) / _grid_step(index)
    return starts[counts.to_numpy() == expected.to_numpy()]


def _grid_step(index: pd.DatetimeIndex) -> pd.Timedelta:
    """The spacing of ``index``'s time grid: its smallest positive gap. With fewer than two rows
    the gap is unknowable, so it is taken as one hour, the native bar."""

    gaps = index[1:] - index[:-1]
    positive = gaps[gaps > pd.Timedelta(0)]
    return positive.min() if len(positive) else pd.Timedelta(hours=1)
