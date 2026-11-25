"""Top-40 V8 near-duplicate metrics (spec §8.3; plan Task 15).

The user's rule R1: every team's strategy is unique. After every round the official runs are
compared pair by pair, and a pair is a near-duplicate when either

- the mean weekly signed-weight cosine S >= ``cosine_threshold``, or
- the residual daily-return correlation rho >= ``residual_correlation_threshold`` while
  S >= ``residual_cosine_floor``.

rho is taken net of the reference book: each daily return series is OLS-residualised on the
reference's (with an intercept), and the residuals are correlated. Two books that both ride the
market therefore resemble each other through their holdings, never through the market they share.
Before the final round the lower-ranked team of a pair is told to diverge; at selection the walk
skips a team that near-duplicates a finalist already chosen (``scoring.select_finalists``).

Conventions, fixed here once:

- S counts a Monday only when both teams hold a valid book for it. A cash week (``invalid``,
  ``error``, ``timeout``) on either side is skipped, not scored as dissimilar.
- rho counts a day only when all three series have it.
- A number the inputs leave undefined is ``None``, never NaN: no common valid Monday; fewer than
  two residual degrees of freedom (four common days with a moving reference, three with a constant
  one: with one degree of freedom left the residuals lie on a line and rho is always +-1); a series
  the reference explains exactly, or a constant one. These numbers go into strict-JSON journal
  payloads (ruling R-JOURNAL-NAN). An undefined number never makes a near-duplicate. A sum that
  overflows to NaN is refused (``ValueError``), never clamped to a similarity.
- Sums are ``math.fsum``, exactly rounded: a result depends on neither the order of the symbols,
  weeks or days nor the BLAS build. Identical books have a cosine of exactly 1 and opposite books
  exactly -1.

The thresholds live in ``POLICY.similarity``; before activation Task 37 re-sets them at the 99th
percentile of independent fixture pairs when that is higher than the spec's values.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.policy import POLICY, Similarity

PAIRWISE_COLUMNS = ("a", "b", "cosine", "rho", "near_duplicate")
"""The columns of ``pairwise``: one row per unordered pair of candidates, ``a < b``."""

# Numerical, not policy numbers. A residual whose norm is this small a fraction of its series' norm
# is float noise: the reference explains the series exactly (or it is constant).
_EXPLAINED = 1e-10
# The residual degrees of freedom a correlation needs: with one, the residuals lie on a line and
# rho is always +-1 (statistics, not a policy number).
_MIN_RESIDUAL_DOF = 2
# How far past +-1 a similarity computed elsewhere may round and still be accepted.
_ROUNDING_SLACK = 1e-12


# --------------------------------------------------------------------------------------------------
# holdings


def holdings_cosine(a: Sequence[WeekBook], b: Sequence[WeekBook]) -> float | None:
    """The mean over the Mondays both streams hold a valid book for of the cosine between the two
    books' signed-weight vectors, on the union of their symbols (a symbol one book lacks weighs 0).

    Cash weeks are skipped on either side. ``None`` when no Monday has a valid book on both sides.
    Refuses a stream that names a Monday twice, and a valid week whose book names a symbol twice,
    holds a non-finite weight or holds no weight at all (no validated book does any of these).
    """

    weights_a, weights_b = _valid_weights(a, "a"), _valid_weights(b, "b")
    common = sorted(weights_a.keys() & weights_b.keys())
    if not common:
        return None
    cosines = [_cosine(weights_a[t], weights_b[t]) for t in common]
    return _clamp(math.fsum(cosines) / len(cosines))


def _valid_weights(weeks: Sequence[WeekBook], name: str) -> dict[pd.Timestamp, dict[str, float]]:
    """Each valid Monday's book of ``weeks`` as signed weights by symbol."""

    seen: set[pd.Timestamp] = set()
    valid: dict[pd.Timestamp, dict[str, float]] = {}
    for week in weeks:
        if not isinstance(week, WeekBook):
            raise TypeError(f"stream {name} holds a {type(week).__name__}, not a WeekBook")
        t = week.decision_time
        if t in seen:
            raise ValueError(f"stream {name} holds the Monday {t} twice")
        seen.add(t)
        if week.status != "valid":
            continue
        weights: dict[str, float] = {}
        for position in week.book.positions:
            weight = float(position.weight)
            if position.symbol in weights:
                raise ValueError(
                    f"stream {name}: the book of {t} names {position.symbol} more than once"
                )
            if not math.isfinite(weight):
                raise ValueError(
                    f"stream {name}: the book of {t} holds {position.symbol} at a weight that is "
                    f"not finite ({weight!r})"
                )
            weights[position.symbol] = weight
        if not any(weights.values()):
            raise ValueError(f"stream {name}: the valid book of {t} holds no weight")
        valid[t] = weights
    return valid


def _cosine(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """The cosine of two weight vectors on the union of their symbols. Only the shared symbols add
    to the dot product; ``sqrt(|a|^2 |b|^2)`` makes identical books exactly 1."""

    dot = math.fsum(a[symbol] * b[symbol] for symbol in a.keys() & b.keys())
    norms = math.fsum(w * w for w in a.values()) * math.fsum(w * w for w in b.values())
    return _clamp(dot / math.sqrt(norms))


# --------------------------------------------------------------------------------------------------
# returns


def residual_correlation(a: pd.Series, b: pd.Series, reference: pd.Series) -> float | None:
    """The Pearson correlation of ``a``'s and ``b``'s daily returns net of the reference's.

    Over the days all three series share, each of ``a`` and ``b`` is OLS-regressed on the reference
    with an intercept, and the residuals are correlated: the partial correlation of ``a`` and ``b``
    given the reference. A constant reference explains nothing, which leaves the plain correlation.

    ``None`` when undefined: fewer than two residual degrees of freedom (the common days less the
    intercept, and less the slope when the reference moves: four days with a moving reference,
    three with a constant one; with one left, rho is always +-1), or a residual that vanishes
    because the reference explains the series exactly or the series is constant. Refuses a
    non-Series, an index that is not tz-aware days, a repeated day and a non-finite return (engine
    daily returns are always finite, on UTC days: anything else is a bug upstream).
    """

    common = _common_days({"a": a, "b": b, "reference": reference})
    if len(common) < 3:
        return None
    x = _values(reference, common)
    fitted = 2 if _moves(x) else 1  # the intercept, and the slope of a moving reference
    if len(common) - fitted < _MIN_RESIDUAL_DOF:
        return None
    residual_a = _residual(_values(a, common), x)
    residual_b = _residual(_values(b, common), x)
    if residual_a is None or residual_b is None:
        return None
    return _pearson(residual_a, residual_b)


def _common_days(series: Mapping[str, pd.Series]) -> pd.Index:
    """The index labels every series has, in order."""

    common = None
    for name, values in series.items():
        if not isinstance(values, pd.Series):
            raise TypeError(f"{name} must be a pd.Series of daily returns, not a {type(values)}")
        # a naive or non-time index would share no label with the others: every rho would be
        # silently undefined, and the residual branch of the rule could never fire
        if not isinstance(values.index, pd.DatetimeIndex) or values.index.tz is None:
            raise ValueError(f"{name} must be indexed by tz-aware UTC days")
        if values.index.has_duplicates:
            raise ValueError(f"{name} names a day more than once")
        if not np.isfinite(values.to_numpy(dtype=np.float64)).all():
            raise ValueError(f"every daily return of {name} must be finite")
        common = values.index if common is None else common.intersection(values.index)
    return common.sort_values()


def _values(series: pd.Series, days: pd.Index) -> np.ndarray:
    return series.loc[days].to_numpy(dtype=np.float64)


def _centered(values: np.ndarray) -> np.ndarray:
    return values - math.fsum(values) / len(values)


def _residual(y: np.ndarray, x: np.ndarray) -> np.ndarray | None:
    """``y`` minus its OLS fit on ``[1, x]``, or None when that leaves nothing but float noise.

    Fitted on the centred series (the intercept), so the slope is ``(xc . yc) / (xc . xc)``. A
    constant ``x`` (its centred norm noise next to its norm) explains nothing beyond the intercept.
    """

    yc, xc = _centered(y), _centered(x)
    if not _moves(x):
        residual = yc
    else:
        residual = yc - (math.fsum(xc * yc) / math.fsum(xc * xc)) * xc
    if math.fsum(residual * residual) <= _EXPLAINED**2 * math.fsum(y * y):
        return None
    return residual


def _moves(x: np.ndarray) -> bool:
    """Whether ``x`` is more than a constant: its centred norm is not float noise next to its norm.
    A constant reference explains nothing beyond the intercept, so no slope is fitted."""

    xc = _centered(x)
    return math.fsum(xc * xc) > _EXPLAINED**2 * math.fsum(x * x)


def _pearson(a: np.ndarray, b: np.ndarray) -> float | None:
    a, b = _centered(a), _centered(b)
    scale = math.sqrt(math.fsum(a * a) * math.fsum(b * b))
    if scale == 0.0:
        return None
    return _clamp(math.fsum(a * b) / scale)


# --------------------------------------------------------------------------------------------------
# the rule


def near_duplicate(
    cos: float | None, rho: float | None, sim: Similarity = POLICY.similarity
) -> bool:
    """``cos >= cosine_threshold`` or (``rho >= residual_correlation_threshold`` and
    ``cos >= residual_cosine_floor``).

    An undefined (``None``) number never satisfies its side of the rule. NaN is refused, since an
    undefined similarity is ``None`` here; so is a value outside ``[-1, 1]`` (beyond rounding).
    """

    cos = _similarity(cos, "cos")
    rho = _similarity(rho, "rho")
    if cos is None:
        return False
    if cos >= sim.cosine_threshold:
        return True
    return (
        rho is not None
        and rho >= sim.residual_correlation_threshold
        and cos >= sim.residual_cosine_floor
    )


def _similarity(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | np.integer | np.floating):
        raise TypeError(f"{name} must be a number or None, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite (an undefined similarity is None), got {value!r}")
    if abs(value) > 1.0 + _ROUNDING_SLACK:
        raise ValueError(f"{name} is a cosine or a correlation, so in [-1, 1]; got {value!r}")
    return value


# --------------------------------------------------------------------------------------------------
# the table


def pairwise(
    candidates: Mapping[str, tuple[Sequence[WeekBook], pd.Series]],
    reference: pd.Series,
    *,
    sim: Similarity = POLICY.similarity,
) -> pd.DataFrame:
    """Every unordered pair of candidates: its holdings cosine, its residual correlation net of
    ``reference`` and whether the rule calls it a near-duplicate.

    ``candidates`` maps a name to its week books and its daily returns. One row per pair, ``a < b``,
    sorted; the columns are ``PAIRWISE_COLUMNS``. ``cosine`` and ``rho`` hold Python floats, or
    ``None`` where undefined (object columns, so a row goes into a strict-JSON journal payload as
    it is; ``pd.to_numeric`` turns them into floats with NaN for numeric work).
    """

    names = sorted(candidates)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"candidate names must be strings, got {name!r}")
    rows: list[tuple[str, str, float | None, float | None, bool]] = []
    for x, y in itertools.combinations(names, 2):
        books_x, daily_x = candidates[x]
        books_y, daily_y = candidates[y]
        cos = holdings_cosine(books_x, books_y)
        rho = residual_correlation(daily_x, daily_y, reference)
        rows.append((x, y, cos, rho, near_duplicate(cos, rho, sim)))
    columns = list(zip(*rows, strict=True)) if rows else [()] * len(PAIRWISE_COLUMNS)
    return pd.DataFrame(
        {
            "a": pd.Series(columns[0], dtype="str"),
            "b": pd.Series(columns[1], dtype="str"),
            "cosine": pd.Series(columns[2], dtype=object),
            "rho": pd.Series(columns[3], dtype=object),
            "near_duplicate": pd.Series(columns[4], dtype=bool),
        },
        columns=list(PAIRWISE_COLUMNS),
    )


def _clamp(value: float) -> float:
    """``value`` within [-1, 1], absorbing float rounding past either end. NaN is refused: min/max
    would turn it into -1.0 (two opposite books), where it only means a sum overflowed."""

    if math.isnan(value):
        raise ValueError(
            "a similarity came out NaN (a sum overflowed): it is undefined, never clamped to -1"
        )
    return min(1.0, max(-1.0, value))


__all__ = [
    "PAIRWISE_COLUMNS",
    "holdings_cosine",
    "near_duplicate",
    "pairwise",
    "residual_correlation",
]


def stop_similarity(a: Sequence[WeekBook], b: Sequence[WeekBook]) -> float | None:
    """Weight-averaged similarity of stop distances on common positions on the same side.

    One means equal stop distances. No common position returns None. This diagnostic does not
    change the duplicate thresholds until the V8 calibration preregisters that rule.
    """
    _valid_weights(a, "a")
    _valid_weights(b, "b")
    left = {w.decision_time: w for w in a if w.status == "valid"}
    right = {w.decision_time: w for w in b if w.status == "valid"}
    scores, weights = [], []
    for t in sorted(left.keys() & right.keys()):
        pa = {p.symbol: p for p in left[t].book.positions}
        pb = {p.symbol: p for p in right[t].book.positions}
        for symbol in sorted(pa.keys() & pb.keys()):
            x, y = pa[symbol], pb[symbol]
            if x.weight * y.weight <= 0:
                continue
            if not (math.isfinite(x.stop) and math.isfinite(y.stop) and min(x.stop, y.stop) > 0):
                raise ValueError("stop distances must be finite and positive")
            weight = min(abs(x.weight), abs(y.weight))
            weights.append(weight)
            scores.append(weight * min(x.stop, y.stop) / max(x.stop, y.stop))
    return math.fsum(scores) / math.fsum(weights) if weights else None


def exposure_cosine(a: pd.DataFrame, b: pd.DataFrame) -> float | None:
    """Mean signed weight cosine of realized hourly holdings after fills, stops and costs."""
    for frame in (a, b):
        if not {"time", "symbol", "weight"} <= set(frame):
            raise ValueError("exposure artifact lacks required columns")
        if frame.duplicated(["time", "symbol"]).any() or not np.isfinite(frame["weight"]).all():
            raise ValueError("invalid realized exposures")
    left = {t: dict(zip(f.symbol, f.weight, strict=True)) for t, f in a.groupby("time")}
    right = {t: dict(zip(f.symbol, f.weight, strict=True)) for t, f in b.groupby("time")}
    hours = sorted(left.keys() | right.keys())
    if not hours:
        return None
    values = [_cosine(left[t], right[t]) if t in left and t in right else 0.0 for t in hours]
    return math.fsum(values) / len(values)
