# Forked from src/crypto_trade/tournament/v6/regimes.py @ 0490bfd7 (imports the V8 statistics fork;
# regime_cells takes min_days (default 30) and returns one dict per label of LABELS, in that order,
# with None instead of NaN for a cell too short to count, and refuses unknown labels and naive
# indexes; btc_regime_labels added).
# Forked from src/crypto_trade/tournament/metrics.py @ 0490bfd7 (classify_btc_regimes, the rule that
# wrote V6's reports-top40-v6/common/btc_regimes.csv, as btc_regime_labels: it reads gap-free daily
# closes instead of returns, refuses anything else, and leaves the warm-up days unlabelled).
"""BTC regime labels and per-regime performance cells for Top-40 V8 (spec §9).

Regime cells are reported, never ranked: they show how a book did in each BTC regime. A day's label
comes from BTC's own history up to the day before, by the V6 rule:

- **stress** when BTC's trailing 30-day annualised volatility is above 80 %;
- otherwise **bull** when its trailing 60-day return is above +10 %, **bear** when it is below
  -10 %, and **chop** in between.

The statistics are computed on day d - 1 and label day d, so a label is known at the start of the
day it labels and a day's own close never moves its own label.
"""

from __future__ import annotations

import dataclasses
import math
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8 import statistics as stats
from crypto_trade.tournament.v8.policy import POLICY

LABELS = ("bull", "bear", "chop", "stress")

# The V6 label rule's constants. They define reporting labels, never a rank or a tier, and are
# inherited unchanged from the rule that labelled V6, so they live with the rule rather than in
# POLICY.
VOL_DAYS = 30
TREND_DAYS = 60
STRESS_VOL = 0.80
TREND_RETURN = 0.10
LAG_DAYS = 1
CELL_MIN_DAYS = 30

_DAY = pd.Timedelta(days=1)


@dataclasses.dataclass(frozen=True)
class RegimeCell:
    label: str
    days: int
    sharpe: float | None
    annualised_return: float | None
    counts: bool

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def load_regime_labels(csv_path: Path) -> pd.Series:
    frame = pd.read_csv(csv_path)
    index = pd.DatetimeIndex(pd.to_datetime(frame["date"], utc=True)).floor("D")
    return pd.Series(frame["regime"].astype(str).to_numpy(), index=index, name="regime")


def btc_regime_labels(btc_daily_close: pd.Series) -> pd.Series:
    """The regime label of every day of ``btc_daily_close`` (missing while the windows fill).

    ``btc_daily_close`` is indexed by UTC day start, one row per day with no gaps; each value is
    that day's close. With ``r_d = close_d / close_(d-1) - 1``, day d is labelled from the trailing
    60-day return ``close_(d-1) / close_(d-61) - 1`` and the annualised standard deviation of
    ``r_(d-30) .. r_(d-1)``: the first labelled day is the 62nd close.
    """

    close = _daily_closes(btc_daily_close)
    returns = close / close.shift(1) - 1.0
    trend = (1.0 + returns).rolling(TREND_DAYS, min_periods=TREND_DAYS).apply(np.prod, raw=True)
    trend = (trend - 1.0).shift(LAG_DAYS)
    annualisation = math.sqrt(POLICY.scoring.annualisation_days)
    vol = returns.rolling(VOL_DAYS, min_periods=VOL_DAYS).std(ddof=1) * annualisation
    vol = vol.shift(LAG_DAYS)
    labels = np.full(len(close), "chop", dtype=object)
    labels[(trend > TREND_RETURN).to_numpy()] = "bull"
    labels[(trend < -TREND_RETURN).to_numpy()] = "bear"
    labels[(vol > STRESS_VOL).to_numpy()] = "stress"
    labels[(trend.isna() | vol.isna()).to_numpy()] = None
    return pd.Series(labels, index=close.index, dtype="str", name="regime")


def regime_cells(
    daily: pd.Series, labels: pd.Series, *, min_days: int = CELL_MIN_DAYS
) -> list[dict[str, object]]:
    """One cell per label of ``LABELS``, in that order: its days, Sharpe and annualised return.

    A day belongs to the cell of its label; an unlabelled day belongs to none. A cell with fewer
    than ``min_days`` days reports ``None``, not a plausible number.

    A short cell's ``sharpe``/``annualised_return`` are computable and can look entirely
    reasonable -- a 3-day cell can post a double-digit annualised Sharpe with no error of any
    kind, because nothing about the arithmetic knows the window is too short to mean anything.
    ``counts`` is the flag that says so, but a reader who forgets to check it would otherwise get
    a confident, wrong answer instead of no answer. So the numbers themselves are gated on
    ``counts``, not only reported alongside it.
    """

    _aware(daily.index, "daily returns")
    _aware(labels.index, "regime labels")
    unknown = set(labels.dropna()) - set(LABELS)
    if unknown:
        raise ValueError(f"unknown regime labels {sorted(unknown)}; labels are {LABELS}")
    aligned = labels.reindex(daily.index)
    cells: list[dict[str, object]] = []
    for label in LABELS:
        part = daily.loc[(aligned == label).to_numpy(dtype=bool)]
        days = int(len(part))
        counts = days >= min_days
        sharpe = stats.sharpe_ratio(part, annualised=True) if counts and days > 1 else None
        growth = None
        if counts and days:
            total = float((1.0 + part).prod())
            exponent = POLICY.scoring.annualisation_days / days
            growth = total**exponent - 1.0 if total > 0.0 else -1.0
        cells.append(RegimeCell(label, days, sharpe, growth, counts).as_dict())
    return cells


def _daily_closes(series: pd.Series) -> pd.Series:
    """``series`` checked as gap-free daily closes on UTC midnights, as floats."""

    if not isinstance(series, pd.Series):
        raise TypeError(f"BTC daily closes must be a pandas Series, got {type(series).__name__}")
    index = series.index
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or str(index.tz) != "UTC":
        raise ValueError("BTC daily closes must be indexed by tz-aware UTC days")
    if (index != index.normalize()).any():
        raise ValueError("BTC daily closes must be indexed by UTC midnights (day starts)")
    if len(index) > 1 and not (np.diff(index.asi8) == _DAY.value // _unit_ns(index)).all():
        raise ValueError("BTC daily closes must be contiguous: one row per day, increasing")
    values = series.to_numpy(dtype=np.float64)
    if not (np.isfinite(values) & (values > 0.0)).all():
        raise ValueError("BTC daily closes must be finite and positive")
    return pd.Series(values, index=index, name="close")


def _unit_ns(index: pd.DatetimeIndex) -> int:
    """Nanoseconds per tick of ``index``'s unit, so ``asi8`` differences compare to a day."""

    return {"s": 1_000_000_000, "ms": 1_000_000, "us": 1_000, "ns": 1}[index.unit]


def _aware(index: pd.Index, name: str) -> None:
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None:
        raise ValueError(f"{name} must be indexed by tz-aware UTC days")


__all__ = [
    "CELL_MIN_DAYS",
    "LABELS",
    "LAG_DAYS",
    "STRESS_VOL",
    "TREND_DAYS",
    "TREND_RETURN",
    "VOL_DAYS",
    "RegimeCell",
    "btc_regime_labels",
    "load_regime_labels",
    "regime_cells",
]
