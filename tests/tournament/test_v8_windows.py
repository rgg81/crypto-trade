"""Monday windows: stage bounds, Monday grids, folds and decision indices (spec §3)."""

from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import (
    Stage,
    assert_monday,
    decision_index,
    fold_bounds,
    fold_of_day,
    mondays,
    stage_bounds,
    stage_mondays,
    utc,
)

CANONICAL = pd.DatetimeTZDtype(unit="us", tz="UTC")
LAUNCH = "2026-10-19"


def _is_canonical(stamp: pd.Timestamp) -> bool:
    return stamp.unit == "us" and stamp.tzname() == "UTC" and stamp.utcoffset() == pd.Timedelta(0)


def _days(*dates: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex([utc(d) for d in dates])


def test_stage_values() -> None:
    assert [stage.value for stage in Stage] == ["warmup", "is", "holdout", "catchup", "paper"]
    assert Stage("is") is Stage.IS
    assert Stage.HOLDOUT == "holdout"


# --- utc -----------------------------------------------------------------------------------------


def test_utc_reads_a_naive_string_as_utc_microseconds() -> None:
    stamp = utc("2021-04-05")
    assert stamp == pd.Timestamp("2021-04-05T00:00:00Z")
    assert _is_canonical(stamp)


def test_utc_converts_an_aware_timestamp() -> None:
    stamp = utc(pd.Timestamp("2021-04-05 02:00", tz="Europe/Berlin"))
    assert stamp == utc("2021-04-05 00:00")
    assert _is_canonical(stamp)


def test_utc_narrows_a_nanosecond_timestamp_losslessly() -> None:
    raw = pd.Timestamp(np.datetime64("2021-04-05T00:00:00.000001000", "ns"))
    assert raw.unit == "ns"
    stamp = utc(raw)
    assert _is_canonical(stamp)
    assert stamp == utc("2021-04-05 00:00:00.000001")


def test_utc_refuses_sub_microsecond_precision() -> None:
    with pytest.raises(ValueError):
        utc(pd.Timestamp(np.datetime64("2021-04-05T00:00:00.000000001", "ns")))


@pytest.mark.parametrize("value", [1_609_459_200_000, 1.6e12, np.int64(1_609_459_200_000)])
def test_utc_refuses_epoch_numbers(value: object) -> None:
    with pytest.raises(TypeError):
        utc(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [None, "NaT", pd.NaT])
def test_utc_refuses_missing_values(value: object) -> None:
    with pytest.raises(ValueError):
        utc(value)  # type: ignore[arg-type]


# --- mondays -------------------------------------------------------------------------------------


def test_mondays_is_half_open_and_canonical() -> None:
    grid = mondays("2020-01-01", "2020-02-03")
    assert list(grid) == [utc(d) for d in ("2020-01-06", "2020-01-13", "2020-01-20", "2020-01-27")]
    assert grid.dtype == CANONICAL
    assert list(mondays("2021-04-05", "2021-04-19")) == [utc("2021-04-05"), utc("2021-04-12")]


@pytest.mark.parametrize(
    ("start", "first"),
    [
        ("2021-04-05 03:00", "2021-04-12"),  # a Monday after midnight rolls to the next Monday
        ("2021-04-05 00:00:00.000001", "2021-04-12"),
        ("2021-04-04 23:59", "2021-04-05"),  # a Sunday rolls forward to the very next day
    ],
)
def test_mondays_after_a_mid_week_start_stay_at_midnight(start: str, first: str) -> None:
    grid = mondays(start, "2021-04-27")
    assert grid[0] == utc(first)
    assert all(t0.weekday() == 0 and t0 == t0.normalize() for t0 in grid)
    assert list(grid) == list(mondays(first, "2021-04-27"))


@pytest.mark.parametrize(
    ("start", "end"),
    [("2021-04-05", "2021-04-05"), ("2021-04-06", "2021-04-12"), ("2021-05-03", "2021-04-05")],
)
def test_mondays_empty_ranges_keep_the_canonical_dtype(start: str, end: str) -> None:
    grid = mondays(start, end)
    assert len(grid) == 0
    assert grid.dtype == CANONICAL


# --- stages --------------------------------------------------------------------------------------


def test_stage_bounds_follow_the_policy() -> None:
    windows = POLICY.windows
    assert stage_bounds(Stage.WARMUP) == (utc(windows.warmup_start), utc(windows.is_start))
    assert stage_bounds(Stage.IS) == (utc("2021-04-05"), utc("2024-04-01"))
    assert stage_bounds(Stage.HOLDOUT) == (utc("2024-04-01"), utc("2026-05-04"))
    assert stage_bounds(Stage.CATCHUP, catchup_end=utc(LAUNCH)) == (
        utc("2026-05-04"),
        utc(LAUNCH),
    )
    for stage in (Stage.WARMUP, Stage.IS, Stage.HOLDOUT):
        assert all(_is_canonical(bound) for bound in stage_bounds(stage))


def test_catchup_needs_a_launch_monday_after_its_start() -> None:
    with pytest.raises(ValueError, match="catchup_end"):
        stage_bounds(Stage.CATCHUP)
    with pytest.raises(ValueError):
        stage_bounds(Stage.CATCHUP, catchup_end=utc("2026-10-20"))  # a Tuesday
    with pytest.raises(ValueError):
        stage_bounds(Stage.CATCHUP, catchup_end=utc("2026-05-04"))  # an empty catch-up
    with pytest.raises(ValueError, match="catchup_end"):
        stage_mondays(Stage.CATCHUP)


def test_paper_is_open_ended() -> None:
    with pytest.raises(ValueError, match="open-ended"):
        stage_bounds(Stage.PAPER)
    with pytest.raises(ValueError, match="open-ended"):
        stage_mondays(Stage.PAPER)


def test_stage_monday_counts() -> None:
    assert len(stage_mondays(Stage.IS)) == 156
    assert len(stage_mondays(Stage.HOLDOUT)) == 109
    assert len(stage_mondays(Stage.WARMUP)) == 65
    assert len(stage_mondays(Stage.CATCHUP, catchup_end=utc(LAUNCH))) == 24
    grid = stage_mondays(Stage.IS)
    assert grid[0] == utc("2021-04-05")
    assert grid[-1] == utc("2024-03-25")
    assert grid.dtype == CANONICAL


def test_stages_tile_the_timeline_without_gaps_or_overlap() -> None:
    order = (Stage.WARMUP, Stage.IS, Stage.HOLDOUT, Stage.CATCHUP)
    bounds = [stage_bounds(stage, catchup_end=utc(LAUNCH)) for stage in order]
    for (_, end), (start, _) in itertools.pairwise(bounds):
        assert end == start
    joined = stage_mondays(Stage.WARMUP)
    for stage in order[1:]:
        joined = joined.append(stage_mondays(stage, catchup_end=utc(LAUNCH)))
    assert list(joined) == list(mondays(POLICY.windows.warmup_start, LAUNCH))


# --- folds ---------------------------------------------------------------------------------------


def test_is_folds_are_six_26_week_blocks() -> None:
    folds = fold_bounds(Stage.IS)
    assert [len(mondays(lo, hi)) for lo, hi in folds] == [26] * 6
    assert tuple(lo for lo, _ in folds) == tuple(utc(s) for s in POLICY.windows.is_fold_starts)
    assert folds[0][0] == utc("2021-04-05")
    assert folds[-1][1] == utc("2024-04-01")


def test_holdout_folds_are_22_22_21_22_22_weeks() -> None:
    folds = fold_bounds(Stage.HOLDOUT)
    assert [len(mondays(lo, hi)) for lo, hi in folds] == [22, 22, 21, 22, 22]
    assert tuple(lo for lo, _ in folds) == tuple(utc(s) for s in POLICY.windows.holdout_fold_starts)
    assert folds[0][0] == utc("2024-04-01")
    assert folds[-1][1] == utc("2026-05-04")


@pytest.mark.parametrize("stage", [Stage.IS, Stage.HOLDOUT])
def test_folds_are_contiguous_and_cover_their_stage(stage: Stage) -> None:
    folds = fold_bounds(stage)
    lo, hi = stage_bounds(stage)
    assert folds[0][0] == lo
    assert folds[-1][1] == hi
    for (_, end), (start, _) in itertools.pairwise(folds):
        assert end == start
    assert all(_is_canonical(edge) for fold in folds for edge in fold)


@pytest.mark.parametrize("stage", [Stage.WARMUP, Stage.CATCHUP, Stage.PAPER])
def test_only_is_and_holdout_have_folds(stage: Stage) -> None:
    with pytest.raises(ValueError):
        fold_bounds(stage)


def test_fold_of_day_at_both_edges() -> None:
    folds = fold_of_day(Stage.IS, _days("2021-10-03", "2021-10-04"))
    assert isinstance(folds, np.ndarray)
    assert folds.dtype == np.int64
    assert folds.tolist() == [0, 1]


def test_fold_of_day_is_minus_one_outside_the_stage() -> None:
    days = _days("2021-04-04", "2021-04-05", "2024-03-31", "2024-04-01")
    assert fold_of_day(Stage.IS, days).tolist() == [-1, 0, 5, -1]
    days = _days("2024-03-31", "2024-04-01", "2024-09-01", "2024-09-02", "2026-05-03", "2026-05-04")
    assert fold_of_day(Stage.HOLDOUT, days).tolist() == [-1, 0, 0, 1, 4, -1]


def test_every_is_day_has_exactly_one_fold() -> None:
    days = pd.date_range("2021-04-05", "2024-04-01", freq="D", tz="UTC", inclusive="left")
    assert np.bincount(fold_of_day(Stage.IS, days)).tolist() == [26 * 7] * 6


def test_fold_of_day_compares_instants_across_units() -> None:
    days = _days("2021-10-03", "2021-10-04").as_unit("ns")
    assert fold_of_day(Stage.IS, days).tolist() == [0, 1]


def test_fold_of_day_refuses_naive_days() -> None:
    with pytest.raises(ValueError):
        fold_of_day(Stage.IS, pd.DatetimeIndex(["2021-10-03", "2021-10-04"]))


# --- decision index and the Monday assertion -----------------------------------------------------


def test_decision_index_counts_weeks_from_the_first_monday() -> None:
    assert decision_index(utc("2020-01-06")) == 0
    assert decision_index(utc("2021-04-05")) == 65
    assert decision_index(utc("2024-04-01")) == 65 + 156
    assert decision_index(utc("2026-05-04")) == 65 + 156 + 109
    assert [decision_index(t0) for t0 in stage_mondays(Stage.IS)] == list(range(65, 65 + 156))
    assert type(decision_index(utc("2021-04-05"))) is int


def test_decision_index_refuses_non_mondays_and_mondays_before_the_origin() -> None:
    with pytest.raises(ValueError):
        decision_index(utc("2021-04-06"))
    with pytest.raises(ValueError):
        decision_index(utc("2019-12-30"))


def test_assert_monday_accepts_monday_midnight_utc() -> None:
    assert assert_monday(utc("2021-04-05")) is None
    for t0 in stage_mondays(Stage.HOLDOUT):
        assert_monday(t0)


@pytest.mark.parametrize(
    "t0",
    [
        pd.Timestamp("2021-04-06", tz="UTC"),  # Tuesday
        pd.Timestamp("2021-04-05 01:00", tz="UTC"),
        pd.Timestamp("2021-04-05 00:00:01", tz="UTC"),
        pd.Timestamp("2021-04-05 00:00:00.000001", tz="UTC"),
        pd.Timestamp("2021-04-05 00:00:00.000000001", tz="UTC"),
        pd.Timestamp("2021-04-05"),  # naive
        pd.Timestamp("2021-04-05", tz="Asia/Tokyo"),  # Monday in Tokyo, Sunday 15:00 UTC
        pd.Timestamp("2021-01-04", tz="Europe/London"),  # the right instant, but not a UTC stamp
    ],
)
def test_assert_monday_rejects(t0: pd.Timestamp) -> None:
    with pytest.raises(ValueError):
        assert_monday(t0)


@pytest.mark.parametrize("t0", ["2021-04-05", None, pd.NaT])
def test_assert_monday_rejects_non_timestamps(t0: object) -> None:
    with pytest.raises(TypeError):
        assert_monday(t0)  # type: ignore[arg-type]
