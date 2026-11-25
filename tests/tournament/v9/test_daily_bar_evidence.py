"""Actual verified daily evidence defines historical tails, never a notice or guessed symbol."""

import pandas as pd
import pytest
from tests.tournament.v9.test_inherited_bars import (
    DAILY,
    MONTHLY,
    FakeRest,
    by_hour,
    hours,
    kline,
    make_store,
    utc,
)

from crypto_trade.tournament.v9.acquire.archives import ArchiveKey
from crypto_trade.tournament.v9.bars import build_bars_1h


def test_old_verified_daily_tail_extends_life_preserves_monthly_and_reports_internal_gaps(tmp_path):
    original = utc("2022-01-31 23:00")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "OLDUSDT", "2022-01"): [kline("OLDUSDT", original)],
            ArchiveKey(MONTHLY, "RETIREDUSDT", "2022-01"): hours(
                "2022-01-31 23:00", "2022-01-31 23:00"
            ),
            ArchiveKey(MONTHLY, "CURRENTUSDT", "2022-05"): hours("2022-05-01", "2022-05-01"),
            ArchiveKey(DAILY, "OLDUSDT", "2022-01-31"): [kline("OLDUSDT", original, bump=100)],
            ArchiveKey(DAILY, "OLDUSDT", "2022-02-01"): [
                kline("OLDUSDT", utc("2022-02-01 00:00")),
                kline("OLDUSDT", utc("2022-02-01 02:00")),
            ],
        },
    )
    bars, report = build_bars_1h(
        store,
        ["OLDUSDT", "CURRENTUSDT", "RETIREDUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-06-01"),
        proxy=None,
    )
    old = by_hour(bars, "OLDUSDT")
    assert list(old.index) == [original, utc("2022-02-01"), utc("2022-02-01 02:00")]
    assert list(old["source"]) == ["monthly", "daily", "daily"]
    assert old.loc[original, "open"] == kline("OLDUSDT", original)[1]
    assert by_hour(bars, "RETIREDUSDT").index[-1] == original
    holes = report.missing[report.missing["symbol"] == "OLDUSDT"].set_index("hour")
    assert list(holes.index) == list(hours("2022-02-01", "2022-02-01 02:00"))
    assert list(holes["filled_from"]) == ["daily", "", "daily"]


def test_daily_only_symbol_and_pre_monthly_daily_prefix_are_included_within_actual_bounds(tmp_path):
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(DAILY, "NEWUSDT", "2022-02-03"): hours(
                "2022-02-03 08:00", "2022-02-03 09:00"
            ),
            ArchiveKey(DAILY, "PREFIXUSDT", "2022-01-31"): hours(
                "2022-01-31 23:00", "2022-01-31 23:00"
            ),
            ArchiveKey(MONTHLY, "PREFIXUSDT", "2022-02"): hours("2022-02-01", "2022-02-01"),
        },
    )
    bars, report = build_bars_1h(
        store,
        ["NEWUSDT", "PREFIXUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-03-01"),
        proxy=None,
    )
    assert list(by_hour(bars, "NEWUSDT").index) == list(
        hours("2022-02-03 08:00", "2022-02-03 09:00")
    )
    prefix = by_hour(bars, "PREFIXUSDT")
    assert list(prefix.index) == [utc("2022-01-31 23:00"), utc("2022-02-01")]
    assert list(prefix["source"]) == ["daily", "monthly"]
    assert len(report.missing) == 3 and report.unfilled.empty


def test_daily_evidence_is_clipped_to_window_and_failed_index_does_not_extend_life(tmp_path):
    daily = ArchiveKey(DAILY, "OLDUSDT", "2022-03-01")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "OLDUSDT", "2022-01"): hours(
                "2022-01-31 23:00", "2022-01-31 23:00"
            ),
            daily: hours("2022-03-01", "2022-03-01"),
            ArchiveKey(DAILY, "OTHERUSDT", "2022-01-31"): hours("2022-01-31", "2022-01-31"),
        },
    )
    bounded, _ = build_bars_1h(
        store,
        ["OLDUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-02-01"),
        proxy=None,
    )
    assert len(bounded) == 1 and set(bounded["symbol"]) == {"OLDUSDT"}
    store._append(daily, dict(key=str(daily), status="failed", sha256=None, bytes=None))
    bars, _ = build_bars_1h(
        store,
        ["OLDUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-04-01"),
        proxy=None,
    )
    assert len(bars) == 1 and bars["open_time"].iat[-1] == utc("2022-01-31 23:00")


def test_new_daily_tail_must_obey_hour_alignment_even_if_monthly_already_covers_its_day(tmp_path):
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "OLDUSDT", "2022-01"): hours("2022-01-31", "2022-01-31"),
            ArchiveKey(DAILY, "OLDUSDT", "2022-01-31"): [kline("OLDUSDT", utc("2022-01-31 00:01"))],
        },
    )
    with pytest.raises(ValueError, match="off the hour"):
        build_bars_1h(
            store,
            ["OLDUSDT"],
            start=utc("2022-01-01"),
            end=utc("2022-02-01"),
            proxy=None,
        )


def test_daily_tail_rebuild_is_exactly_deterministic(tmp_path):
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "OLDUSDT", "2022-01"): hours(
                "2022-01-31 23:00", "2022-01-31 23:00"
            ),
            ArchiveKey(DAILY, "OLDUSDT", "2022-02-01"): hours("2022-02-01", "2022-02-01 03:00"),
        },
    )
    arguments = dict(start=utc("2022-01-01"), end=utc("2022-03-01"), proxy=None)
    first, first_report = build_bars_1h(store, ["OLDUSDT"], **arguments)
    second, second_report = build_bars_1h(store, ["OLDUSDT"], **arguments)
    pd.testing.assert_frame_equal(first, second)
    pd.testing.assert_frame_equal(first_report.missing, second_report.missing)


def test_daily_only_current_month_does_not_guess_liveness_beyond_verified_observations(tmp_path):
    observed = hours("2022-02-24", "2022-02-25 23:00")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(DAILY, "NEWUSDT", "2022-02-24"): observed[:24],
            ArchiveKey(DAILY, "NEWUSDT", "2022-02-25"): observed[24:],
        },
    )
    proxy = FakeRest({"NEWUSDT": hours("2022-02-26", "2022-02-26 11:00")})
    bars, report = build_bars_1h(
        store,
        ["NEWUSDT"],
        start=utc("2022-02-01"),
        end=utc("2022-02-26 12:00"),
        proxy=proxy.client(),
    )
    assert list(bars["open_time"]) == list(observed)
    assert proxy.calls == [] and report.unfilled.empty
