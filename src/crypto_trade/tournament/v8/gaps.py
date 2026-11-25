"""Top-40 V8 hourly-grid gap audit (spec §5, build step 2).

A symbol's *life* is the inclusive span ``[first_bar, last_real_bar]`` of its 1h bar open times.
Every UTC hour inside it should hold a bar; an hour that does not is *missing*. ``audit`` lists the
missing hours of each life. It only finds them: the bar builder (``bars.build_bars_1h``) then
fills them, from Binance's daily archives first and the proxy's REST klines second, and records in
``filled_from`` where each hour came from: ``"daily"``, ``"rest"``, or ``""`` when no source holds
it (an exchange halt, or a bar Binance never published).

Three holes are known in Binance's monthly 1h archives (spec §5): 2022-02-26..28 for 30 symbols,
2022-04-01..02 for GMT, KSM, PEOPLE and ROSE, and 2022-09-12..21 for ICP. Each lies inside its
symbol's life, so the audit lists it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.datasets import STRING, TIMESTAMP

HOUR = pd.Timedelta(hours=1)
HOUR_US = 3_600_000_000  # one hour in µs, the unit of every canonical timestamp
FILLED_FROM = ("daily", "rest", "")
MISSING_COLUMNS = ("symbol", "hour", "filled_from")
LIFE_COLUMNS = ("symbol", "first_bar", "last_real_bar")
RUN_COLUMNS = ("symbol", "filled_from", "first_hour", "last_hour", "hours")


@dataclasses.dataclass(frozen=True, eq=False)
class GapReport:
    """The hours missing from the hourly grid of each symbol's life.

    ``missing`` has one row per missing hour, sorted by ``symbol`` then ``hour`` without repeats:
    ``symbol`` (str), ``hour`` (UTC, µs) and ``filled_from`` (one of ``FILLED_FROM``). The frame
    is checked on construction. ``eq=False``: two reports are not compared by their frames.
    """

    missing: pd.DataFrame

    def __post_init__(self) -> None:
        _check_missing(self.missing)

    @property
    def unfilled(self) -> pd.DataFrame:
        """The missing hours that no source filled."""

        frame = self.missing
        return frame[frame["filled_from"] == ""].reset_index(drop=True)

    def runs(self) -> pd.DataFrame:
        """Runs of consecutive missing hours of one symbol filled from one source.

        Columns ``symbol``, ``filled_from``, ``first_hour``, ``last_hour`` and ``hours`` (int64),
        sorted by symbol then first hour.
        """

        frame = self.missing
        if frame.empty:
            return pd.DataFrame(
                {
                    "symbol": pd.array([], dtype=STRING),
                    "filled_from": pd.array([], dtype=STRING),
                    "first_hour": pd.DatetimeIndex([], dtype=TIMESTAMP),
                    "last_hour": pd.DatetimeIndex([], dtype=TIMESTAMP),
                    "hours": np.array([], dtype=np.int64),
                }
            )
        symbols = frame["symbol"].to_numpy(dtype=object)
        origins = frame["filled_from"].to_numpy(dtype=object)
        index = pd.DatetimeIndex(frame["hour"])
        starts = np.ones(len(frame), dtype=bool)
        starts[1:] = (
            (symbols[1:] != symbols[:-1])
            | (origins[1:] != origins[:-1])
            | (np.diff(index.asi8) != HOUR_US)
        )
        first = np.flatnonzero(starts)
        last = np.r_[first[1:], len(frame)] - 1
        return pd.DataFrame(
            {
                "symbol": pd.array(symbols[first], dtype=STRING),
                "filled_from": pd.array(origins[first], dtype=STRING),
                "first_hour": index[first],
                "last_hour": index[last],
                "hours": (last - first + 1).astype(np.int64),
            }
        )


def missing_frame(
    symbols: Sequence[str],
    hours: Sequence[pd.Timestamp] | pd.DatetimeIndex,
    filled_from: Sequence[str],
) -> pd.DataFrame:
    """A ``GapReport.missing`` frame from parallel sequences, sorted by symbol then hour."""

    if not len(symbols) == len(hours) == len(filled_from):
        raise ValueError("symbols, hours and filled_from must have one entry per missing hour")
    index = pd.DatetimeIndex(list(hours) if not isinstance(hours, pd.DatetimeIndex) else hours)
    if len(index) == 0:
        index = pd.DatetimeIndex([], dtype=TIMESTAMP)
    elif index.tz is None:
        raise ValueError("missing hours must be tz-aware UTC timestamps")
    frame = pd.DataFrame(
        {
            "symbol": pd.array(list(symbols), dtype=STRING),
            "hour": index.tz_convert("UTC").as_unit("us"),
            "filled_from": pd.array(list(filled_from), dtype=STRING),
        }
    )
    return frame.sort_values(["symbol", "hour"], kind="stable", ignore_index=True)


def expected_hours(first: pd.Timestamp, last: pd.Timestamp) -> pd.DatetimeIndex:
    """Every UTC hour from ``first`` to ``last``, both included (µs unit).

    Both bounds must be tz-aware timestamps on a whole hour, and ``first <= last``.
    """

    lo, hi = _hour(first, "first"), _hour(last, "last")
    if hi < lo:
        raise ValueError(f"last {hi} is before first {lo}")
    return pd.date_range(lo, hi, freq="h", unit="us")


def audit(bars: pd.DataFrame, life: pd.DataFrame) -> GapReport:
    """The hours of each life in ``life`` that ``bars`` holds no bar for.

    ``bars`` needs ``symbol`` and ``open_time`` (tz-aware UTC, on whole hours); ``life`` needs
    ``symbol``, ``first_bar`` and ``last_real_bar``, one row per symbol. Bars outside every life
    are ignored, and a symbol with a life but no bars misses every hour of it. ``filled_from`` is
    ``""`` throughout: the audit finds, the builder fills.
    """

    lives = _check_life(life)
    present = _hours_by_symbol(bars)
    symbols: list[np.ndarray] = []
    stamps: list[np.ndarray] = []
    for symbol, first, last in lives:
        grid = np.arange(first, last + 1, HOUR_US, dtype=np.int64)
        have = present.get(symbol)
        if have is not None:
            grid = grid[~np.isin(grid, have)]
        if grid.size:
            symbols.append(np.full(grid.size, symbol, dtype=object))
            stamps.append(grid)
    if not stamps:
        return GapReport(missing_frame([], [], []))
    micros = np.concatenate(stamps)
    names = np.concatenate(symbols)
    frame = pd.DataFrame(
        {
            "symbol": pd.array(names, dtype=STRING),
            "hour": pd.DatetimeIndex(micros.view("datetime64[us]")).tz_localize("UTC"),
            "filled_from": pd.array(np.full(len(micros), "", dtype=object), dtype=STRING),
        }
    )
    return GapReport(frame)  # lives are visited in symbol order and grids ascend: already sorted


# --- checks -------------------------------------------------------------------------------------


def _hour(value: object, name: str) -> pd.Timestamp:
    if not isinstance(value, pd.Timestamp):
        raise TypeError(f"{name} must be a pandas Timestamp, not {type(value).__name__}: {value!r}")
    if value.tzinfo is None:
        raise ValueError(f"{name} {value} is naive; hours are UTC")
    stamp = value.tz_convert("UTC")
    if stamp != stamp.floor("h"):
        raise ValueError(f"{name} {stamp} is not on a whole UTC hour")
    return stamp.as_unit("us")


def _micros(values: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """UTC instants as int64 µs since the epoch, whatever their unit."""

    index = pd.DatetimeIndex(values)
    if index.tz is None:
        raise ValueError("timestamps must be tz-aware UTC, not naive")
    return index.tz_convert("UTC").as_unit("us").asi8


def _hours_by_symbol(bars: pd.DataFrame) -> dict[str, np.ndarray]:
    """Each symbol's bar open times as sorted unique int64 µs."""

    missing = [column for column in ("symbol", "open_time") if column not in bars.columns]
    if missing:
        raise ValueError(f"bars lack columns {missing}")
    if bars["symbol"].isna().any():
        raise ValueError("bars have a row without a symbol")
    stamps = _micros(bars["open_time"])
    off = stamps % HOUR_US != 0
    if off.any():
        row = int(np.argmax(off))
        raise ValueError(f"bar at row {row} opens off the hour: {bars['open_time'].iloc[row]}")
    codes, names = pd.factorize(bars["symbol"])
    order = np.argsort(codes, kind="stable")
    counts = np.bincount(codes, minlength=len(names))
    ends = np.cumsum(counts)
    return {
        str(name): np.unique(stamps[order[end - count : end]])
        for name, count, end in zip(names, counts, ends, strict=True)
    }


def _check_life(life: pd.DataFrame) -> list[tuple[str, int, int]]:
    missing = [column for column in LIFE_COLUMNS if column not in life.columns]
    if missing:
        raise ValueError(f"life lacks columns {missing}; needs {list(LIFE_COLUMNS)}")
    symbols = life["symbol"]
    if symbols.isna().any():
        raise ValueError("life has a row without a symbol")
    repeated = sorted(set(symbols[symbols.duplicated()]))
    if repeated:
        raise ValueError(f"life has duplicate symbols: {repeated}")
    if life["first_bar"].isna().any() or life["last_real_bar"].isna().any():
        raise ValueError("life has a row without first_bar or last_real_bar")
    firsts, lasts = _micros(life["first_bar"]), _micros(life["last_real_bar"])
    if (firsts % HOUR_US).any() or (lasts % HOUR_US).any():
        raise ValueError("life bounds must lie on whole UTC hours")
    reversed_ = lasts < firsts
    if reversed_.any():
        row = int(np.argmax(reversed_))
        raise ValueError(f"life of {symbols.iloc[row]} ends before it starts")
    rows = sorted(zip(map(str, symbols), firsts.tolist(), lasts.tolist(), strict=True))
    return rows


def _check_missing(frame: pd.DataFrame) -> None:
    if not isinstance(frame, pd.DataFrame):
        raise ValueError(f"GapReport.missing must be a DataFrame, not {type(frame).__name__}")
    if tuple(frame.columns) != MISSING_COLUMNS:
        raise ValueError(
            f"GapReport.missing has columns {list(frame.columns)}, not {list(MISSING_COLUMNS)}"
        )
    wrong = [
        f"{column} is {frame[column].dtype!r}, needs {dtype!r}"
        for column, dtype in (("symbol", STRING), ("hour", TIMESTAMP), ("filled_from", STRING))
        if not (isinstance(frame[column].dtype, type(dtype)) and frame[column].dtype == dtype)
    ]
    if wrong:
        raise ValueError(f"GapReport.missing has non-canonical dtype: {'; '.join(wrong)}")
    if frame[["symbol", "hour", "filled_from"]].isna().any().any():
        raise ValueError("GapReport.missing has a row without a symbol, hour or filled_from")
    unknown = set(frame["filled_from"].unique()) - set(FILLED_FROM)
    if unknown:
        raise ValueError(f"filled_from holds {sorted(unknown)}; allowed: {FILLED_FROM}")
    if len(frame) > 1:
        codes = pd.factorize(frame["symbol"], sort=True)[0]
        stamps = _micros(frame["hour"])
        later = (codes[1:] > codes[:-1]) | ((codes[1:] == codes[:-1]) & (stamps[1:] > stamps[:-1]))
        if not later.all():
            row = int(np.argmax(~later)) + 1
            raise ValueError(
                f"GapReport.missing rows are not sorted by (symbol, hour) without repeats: row "
                f"{row} ({frame['symbol'].iat[row]}, {frame['hour'].iat[row]})"
            )
