from __future__ import annotations
import math
from collections.abc import Mapping, Sequence
from typing import Literal
import numpy as np
import pandas as pd
from pandas.tseries.frequencies import to_offset
from .api import Book, BookLimits, Member, Position
from .validate import BookInvalid, Violation, _real, _universe_symbols, validate_book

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
        if score is not None and math.isfinite(score) and (score != 0.0):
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
        largest = max((abs(score) for _, _, score in chosen))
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
    by_symbol = _by_symbol(scores, "scores")
    ordered = sorted(
        ((symbol, value) for symbol, value in by_symbol.items() if math.isfinite(value)),
        key=lambda item: (-item[1], item[0]),
    )
    return {symbol: float(len(ordered) - index) for index, (symbol, _) in enumerate(ordered)}


def stop_from_vol(
    daily_vol: pd.Series, k: float, *, horizon_days: float = 7.0, limits: BookLimits = BookLimits()
) -> pd.Series:
    return (k * daily_vol * math.sqrt(horizon_days)).clip(limits.min_stop, limits.max_stop)


def resample_ohlcv(bars: Mapping[str, pd.DataFrame], rule: str) -> dict[str, pd.DataFrame]:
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
    return np.log(close / close.shift(1))


def realized_vol(returns: pd.DataFrame, window: int, *, periods_per_year: float) -> pd.DataFrame:
    return returns.rolling(window, min_periods=window).std() * math.sqrt(periods_per_year)


def ewm_vol(returns: pd.DataFrame, halflife: float, *, periods_per_year: float) -> pd.DataFrame:
    return returns.ewm(halflife=halflife).std() * math.sqrt(periods_per_year)


def xs_rank(row: pd.Series) -> pd.Series:
    return row.rank(pct=True)


def xs_zscore(row: pd.Series) -> pd.Series:
    std = row.std()
    if not std > 0 or row.min() == row.max():
        return pd.Series(np.nan, index=row.index, name=row.name, dtype=float)
    return (row - row.mean()) / std


def winsorize(row: pd.Series, q: float) -> pd.Series:
    if not 0.0 <= q <= 0.5:
        raise ValueError(f"q must be in [0, 0.5], got {q!r}")
    return row.clip(row.quantile(q), row.quantile(1.0 - q))


def funding_annualised(funding: pd.DataFrame, *, days: int) -> pd.Series:
    if not days > 0:
        raise ValueError(f"days must be positive, got {days!r}")
    rates = funding.groupby("symbol", sort=False)["rate"]
    per_year = rates.count() * DAYS_PER_YEAR / days
    return (rates.mean() * per_year).rename("funding_annualised")


def _by_symbol(values: object, what: str) -> Mapping[object, object]:
    if isinstance(values, pd.Series):
        if values.index.has_duplicates:
            raise ValueError(f"{what} lists a symbol more than once")
        return values.to_dict()
    if isinstance(values, Mapping):
        return values
    raise TypeError(f"{what} must be a mapping or a pd.Series by symbol, not a {type(values)}")


def _stops(stops: object, symbols: list[str]) -> dict[str, float]:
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
    return value if math.isnan(value) else min(max(value, low), high)


def _project(sizes: np.ndarray, limits: BookLimits) -> np.ndarray:
    low, high, target = (limits.min_abs_weight, limits.max_abs_weight, limits.gross)
    current = np.asarray(sizes, dtype=float)
    for _ in range(_PROJECTION_ROUNDS):
        clipped = np.clip(current, low, high)
        residual = target - math.fsum(clipped)
        movers = (clipped > low) & (clipped < high)
        if not movers.any():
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
    counts = pd.Series(1, index=index).resample(rule, closed="left", label="left").count()
    starts = counts.index
    expected = (starts + to_offset(rule) - starts) / _grid_step(index)
    return starts[counts.to_numpy() == expected.to_numpy()]


def _grid_step(index: pd.DatetimeIndex) -> pd.Timedelta:
    gaps = index[1:] - index[:-1]
    positive = gaps[gaps > pd.Timedelta(0)]
    return positive.min() if len(positive) else pd.Timedelta(hours=1)
