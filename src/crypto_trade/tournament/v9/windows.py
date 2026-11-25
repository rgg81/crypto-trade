"""Top-40 V9 Monday windows: stage bounds, Monday grids, folds and decision indices (spec §3).

Every stage is a half-open UTC interval ``[start, end)`` from ``current_windows()``; no date is
hard-coded here. Every timestamp returned is tz-aware UTC with microsecond unit.
"""

from __future__ import annotations

import enum
import itertools
import numbers

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.partitions import current_windows

_WEEK = pd.Timedelta(weeks=1)


class Stage(enum.StrEnum):
    WARMUP = "warmup"
    IS = "is"
    HOLDOUT = "holdout"
    CATCHUP = "catchup"
    PAPER = "paper"


def utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """``value`` as a tz-aware UTC timestamp with microsecond unit.

    A naive value is read as UTC and an aware one is converted. Epoch numbers are refused, because
    pandas would read them as nanoseconds; so is a value with sub-microsecond precision.
    """

    if isinstance(value, numbers.Number):
        raise TypeError(f"utc() takes a date string or a timestamp, not the number {value!r}")
    stamp = pd.Timestamp(value)
    if stamp is pd.NaT:
        raise ValueError(f"utc() got a missing timestamp: {value!r}")
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    try:
        return stamp.as_unit("us", round_ok=False)
    except ValueError as error:
        raise ValueError(f"{value!r} has sub-microsecond precision") from error


def mondays(start: str | pd.Timestamp, end: str | pd.Timestamp) -> pd.DatetimeIndex:
    """Every Monday 00:00 UTC in ``[start, end)``."""

    lo, hi = utc(start), utc(end)
    first = lo.normalize() + pd.Timedelta(days=(7 - lo.weekday()) % 7)
    if first < lo:  # `start` was a Monday after midnight
        first += _WEEK
    # Built by count: an anchored range from a mid-Monday start would keep that time of day, and
    # `inclusive="left"` still returns `start` when `start == end`.
    count = max(0, -((first - hi) // _WEEK))  # ceil((hi - first) / 1 week)
    return pd.date_range(first, periods=count, freq="W-MON", unit="us")


def stage_bounds(
    stage: Stage, *, catchup_end: pd.Timestamp | None = None
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The half-open ``[start, end)`` of ``stage``.

    Catch-up ends at ``catchup_end``, the launch Monday, which it requires. Paper is open-ended and
    has no bounds. ``catchup_end`` is ignored for every other stage.
    """

    stage = Stage(stage)
    windows = current_windows()
    if stage is Stage.WARMUP:
        return utc(windows.warmup_start), utc(windows.is_start)
    if stage is Stage.IS:
        return utc(windows.is_start), utc(windows.holdout_start)
    if stage is Stage.HOLDOUT:
        return utc(windows.holdout_start), utc(windows.catchup_start)
    if stage is Stage.CATCHUP:
        if catchup_end is None:
            raise ValueError("the catch-up stage needs catchup_end, the launch Monday")
        start, end = utc(windows.catchup_start), utc(catchup_end)
        try:
            assert_monday(end)
        except ValueError as error:
            raise ValueError(f"catchup_end must be the launch Monday: {error}") from error
        if end <= start:
            raise ValueError(f"catchup_end {end} is not after the catch-up start {start}")
        return start, end
    raise ValueError(f"the {stage} stage is open-ended: it has no end bound")


def stage_mondays(stage: Stage, *, catchup_end: pd.Timestamp | None = None) -> pd.DatetimeIndex:
    """The decision Mondays of ``stage``."""

    return mondays(*stage_bounds(stage, catchup_end=catchup_end))


def fold_bounds(stage: Stage) -> tuple[tuple[pd.Timestamp, pd.Timestamp], ...]:
    """The scoring folds of ``stage`` as contiguous ``[start, end)`` intervals (IS 6, holdout 5).

    Each fold ends where the next starts; the last ends with the stage.
    """

    stage = Stage(stage)
    if stage is Stage.IS:
        starts = current_windows().is_fold_starts
    elif stage is Stage.HOLDOUT:
        starts = current_windows().holdout_fold_starts
    else:
        raise ValueError(f"the {stage} stage has no folds; only IS and holdout are scored by fold")
    edges = [utc(start) for start in starts] + [stage_bounds(stage)[1]]
    return tuple(itertools.pairwise(edges))


def fold_of_day(stage: Stage, days: pd.DatetimeIndex) -> np.ndarray:
    """The fold id of each of ``days`` within ``stage``, or -1 for a day outside every fold.

    ``days`` must be tz-aware; they are compared as instants, whatever their unit.
    """

    index = pd.DatetimeIndex(days)
    if index.tz is None:
        raise ValueError("fold_of_day() needs tz-aware UTC days, not naive ones")
    folds = np.full(len(index), -1, dtype=np.int64)
    for fold, (start, end) in enumerate(fold_bounds(stage)):
        folds[(index >= start) & (index < end)] = fold
    return folds


def decision_index(t0: pd.Timestamp) -> int:
    """Whole weeks from the bound first Monday (index 0) to the decision Monday ``t0``."""

    assert_monday(t0)
    origin = utc(current_windows().first_monday)
    if t0 < origin:
        raise ValueError(f"{t0} is before the first decision Monday {origin}")
    return (t0 - origin) // _WEEK


def assert_monday(t0: pd.Timestamp) -> None:
    """Raise unless ``t0`` is a UTC timestamp at exactly Monday 00:00:00.

    ``TypeError`` for anything but a ``pd.Timestamp``, ``ValueError`` for a naive or non-UTC stamp
    or any other instant.
    """

    if not isinstance(t0, pd.Timestamp):
        raise TypeError(f"expected a pandas Timestamp, got {type(t0).__name__}: {t0!r}")
    if t0.tzinfo is None or t0.tzname() != "UTC" or t0.utcoffset() != pd.Timedelta(0):
        raise ValueError(f"{t0} is not a UTC timestamp")
    if t0.weekday() != 0 or t0 != t0.normalize():
        raise ValueError(f"{t0} is not a Monday 00:00:00 UTC")
