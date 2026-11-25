"""Task 6: the hourly-grid gap audit (``crypto_trade.tournament.v8.gaps``).

Synthetic frames only. The shapes of the three holes known in Binance's 1h archives (spec §5) are
reproduced on a small panel: the audit must find exactly those hours and nothing else.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.gaps import (
    FILLED_FROM,
    GapReport,
    audit,
    expected_hours,
    missing_frame,
)

HOUR = pd.Timedelta(hours=1)


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def hours(first: str, last: str) -> pd.DatetimeIndex:
    """Every hour from ``first`` to ``last``, both included."""

    return pd.date_range(utc(first), utc(last), freq="h", unit="us")


def bars(panel: dict[str, pd.DatetimeIndex]) -> pd.DataFrame:
    """A minimal bar frame: one row per (symbol, open_time); the audit reads nothing else."""

    frames = [
        pd.DataFrame({"open_time": index, "symbol": pd.array([symbol] * len(index), dtype="str")})
        for symbol, index in panel.items()
    ]
    return pd.concat(frames, ignore_index=True)


def life(rows: list[tuple[str, str, str]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": pd.array([row[0] for row in rows], dtype="str"),
            "first_bar": pd.DatetimeIndex([utc(row[1]) for row in rows]),
            "last_real_bar": pd.DatetimeIndex([utc(row[2]) for row in rows]),
        }
    )


# --- expected_hours ----------------------------------------------------------------------------


def test_expected_hours_is_the_inclusive_utc_hourly_grid() -> None:
    grid = expected_hours(utc("2022-02-26 22:00"), utc("2022-02-27 01:00"))

    assert list(grid) == [
        utc("2022-02-26 22:00"),
        utc("2022-02-26 23:00"),
        utc("2022-02-27 00:00"),
        utc("2022-02-27 01:00"),
    ]
    assert grid.dtype == pd.DatetimeTZDtype(unit="us", tz="UTC")
    assert list(expected_hours(utc("2022-02-26"), utc("2022-02-26"))) == [utc("2022-02-26")]


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("2022-02-26 00:30", "2022-02-27 00:00"),  # off the hour
        ("2022-02-26 00:00", "2022-02-27 00:00:01"),
        ("2022-02-27 00:00", "2022-02-26 00:00"),  # reversed
    ],
)
def test_expected_hours_refuses_off_hour_or_reversed_bounds(first: str, last: str) -> None:
    with pytest.raises(ValueError):
        expected_hours(utc(first), utc(last))


def test_expected_hours_refuses_naive_and_epoch_bounds() -> None:
    with pytest.raises(ValueError):
        expected_hours(pd.Timestamp("2022-02-26"), utc("2022-02-27"))
    with pytest.raises(TypeError):
        expected_hours(1645833600000, utc("2022-02-27"))  # type: ignore[arg-type]


# --- audit --------------------------------------------------------------------------------------


def test_audit_finds_the_known_hole_shapes_and_nothing_else() -> None:
    feb = hours("2022-02-01", "2022-03-31 23:00")
    feb_hole = hours("2022-02-26", "2022-02-28 23:00")  # 30 symbols lack these (spec §5)
    apr = hours("2022-03-01", "2022-04-30 23:00")
    apr_hole = hours("2022-04-01", "2022-04-02 23:00")  # GMT, KSM, PEOPLE, ROSE
    sep = hours("2022-08-01", "2022-10-31 23:00")
    sep_hole = hours("2022-09-12", "2022-09-21 23:00")  # ICP
    panel = {
        "FLOWUSDT": feb.difference(feb_hole),
        "GMTUSDT": apr.difference(apr_hole),
        "ICPUSDT": sep.difference(sep_hole),
        "BTCUSDT": feb,  # complete
    }

    report = audit(
        bars(panel),
        life(
            [
                ("BTCUSDT", "2022-02-01", "2022-03-31 23:00"),
                ("FLOWUSDT", "2022-02-01", "2022-03-31 23:00"),
                ("GMTUSDT", "2022-03-01", "2022-04-30 23:00"),
                ("ICPUSDT", "2022-08-01", "2022-10-31 23:00"),
            ]
        ),
    )

    missing = report.missing
    assert list(missing.columns) == ["symbol", "hour", "filled_from"]
    assert missing["symbol"].dtype == "str" and missing["filled_from"].dtype == "str"
    assert missing["hour"].dtype == pd.DatetimeTZDtype(unit="us", tz="UTC")
    by_symbol = {
        symbol: pd.DatetimeIndex(group["hour"]) for symbol, group in missing.groupby("symbol")
    }
    assert set(by_symbol) == {"FLOWUSDT", "GMTUSDT", "ICPUSDT"}
    assert by_symbol["FLOWUSDT"].equals(feb_hole)
    assert by_symbol["GMTUSDT"].equals(apr_hole)
    assert by_symbol["ICPUSDT"].equals(sep_hole)
    assert len(missing) == 72 + 48 + 240
    assert (missing["filled_from"] == "").all()  # the audit finds; the builder fills


def test_audit_reads_only_inside_each_life() -> None:
    panel = {
        "AAAUSDT": hours("2022-01-01 00:00", "2022-01-01 09:00").delete([3, 4]),
        "BBBUSDT": hours("2022-01-01 05:00", "2022-01-01 07:00"),
    }
    report = audit(
        bars(panel),
        life(
            [
                # AAA's life starts after its 03:00/04:00 hole ends: nothing missing in it
                ("AAAUSDT", "2022-01-01 05:00", "2022-01-01 09:00"),
                # BBB lives longer than its bars: the hours either side are missing
                ("BBBUSDT", "2022-01-01 03:00", "2022-01-01 08:00"),
                # CCC has a life and no bars at all
                ("CCCUSDT", "2022-01-01 00:00", "2022-01-01 01:00"),
            ]
        ),
    )

    got = [(row.symbol, row.hour) for row in report.missing.itertuples()]
    assert got == [
        ("BBBUSDT", utc("2022-01-01 03:00")),
        ("BBBUSDT", utc("2022-01-01 04:00")),
        ("BBBUSDT", utc("2022-01-01 08:00")),
        ("CCCUSDT", utc("2022-01-01 00:00")),
        ("CCCUSDT", utc("2022-01-01 01:00")),
    ]


def test_audit_of_complete_bars_is_empty_and_canonical() -> None:
    panel = {"BTCUSDT": hours("2022-01-01", "2022-01-02")}
    report = audit(bars(panel), life([("BTCUSDT", "2022-01-01", "2022-01-02")]))

    assert report.missing.empty
    assert list(report.missing.columns) == ["symbol", "hour", "filled_from"]
    assert report.missing["hour"].dtype == pd.DatetimeTZDtype(unit="us", tz="UTC")


def test_audit_refuses_a_bad_life() -> None:
    panel = bars({"BTCUSDT": hours("2022-01-01", "2022-01-02")})
    with pytest.raises(ValueError, match="duplicate"):
        audit(
            panel,
            life(
                [("BTCUSDT", "2022-01-01", "2022-01-02"), ("BTCUSDT", "2022-01-01", "2022-01-02")]
            ),
        )
    with pytest.raises(ValueError):
        audit(panel, life([("BTCUSDT", "2022-01-02", "2022-01-01")]))
    with pytest.raises(ValueError):
        audit(panel, life([("BTCUSDT", "2022-01-01 00:30", "2022-01-02")]))
    with pytest.raises(ValueError, match="columns"):
        audit(panel, life([("BTCUSDT", "2022-01-01", "2022-01-02")]).drop(columns="first_bar"))


def test_audit_refuses_bars_off_the_hour() -> None:
    frame = bars({"BTCUSDT": hours("2022-01-01", "2022-01-02")})
    frame.loc[3, "open_time"] = utc("2022-01-01 03:30")
    with pytest.raises(ValueError, match="hour"):
        audit(frame, life([("BTCUSDT", "2022-01-01", "2022-01-02")]))


# --- GapReport ----------------------------------------------------------------------------------


def report_of(rows: list[tuple[str, str, str]]) -> GapReport:
    return GapReport(
        missing_frame(
            [row[0] for row in rows], [utc(row[1]) for row in rows], [row[2] for row in rows]
        )
    )


def test_runs_group_contiguous_hours_with_one_origin() -> None:
    report = report_of(
        [
            ("AAAUSDT", "2022-02-26 00:00", "daily"),
            ("AAAUSDT", "2022-02-26 01:00", "daily"),
            ("AAAUSDT", "2022-02-26 02:00", "rest"),
            ("AAAUSDT", "2022-02-26 05:00", "rest"),
            ("AAAUSDT", "2022-02-26 06:00", ""),
            ("BBBUSDT", "2022-02-26 03:00", "daily"),
        ]
    )

    runs = report.runs()
    assert list(runs.columns) == ["symbol", "filled_from", "first_hour", "last_hour", "hours"]
    assert [tuple(row) for row in runs.itertuples(index=False)] == [
        ("AAAUSDT", "daily", utc("2022-02-26 00:00"), utc("2022-02-26 01:00"), 2),
        ("AAAUSDT", "rest", utc("2022-02-26 02:00"), utc("2022-02-26 02:00"), 1),
        ("AAAUSDT", "rest", utc("2022-02-26 05:00"), utc("2022-02-26 05:00"), 1),
        ("AAAUSDT", "", utc("2022-02-26 06:00"), utc("2022-02-26 06:00"), 1),
        ("BBBUSDT", "daily", utc("2022-02-26 03:00"), utc("2022-02-26 03:00"), 1),
    ]
    assert runs["hours"].dtype == np.int64
    unfilled = report.unfilled
    assert list(unfilled["hour"]) == [utc("2022-02-26 06:00")]


def test_runs_of_an_empty_report_are_empty() -> None:
    runs = report_of([]).runs()
    assert runs.empty
    assert list(runs.columns) == ["symbol", "filled_from", "first_hour", "last_hour", "hours"]


def test_gap_report_refuses_a_non_canonical_frame() -> None:
    with pytest.raises(ValueError, match="filled_from"):
        report_of([("AAAUSDT", "2022-02-26 00:00", "monthly")])
    good = report_of([("AAAUSDT", "2022-02-26 00:00", ""), ("AAAUSDT", "2022-02-26 01:00", "")])
    with pytest.raises(ValueError, match="sorted"):
        GapReport(good.missing.iloc[::-1].reset_index(drop=True))
    with pytest.raises(ValueError, match="sorted"):
        GapReport(pd.concat([good.missing, good.missing.iloc[[1]]], ignore_index=True))
    with pytest.raises(ValueError, match="columns"):
        GapReport(good.missing.rename(columns={"hour": "open_time"}))
    with pytest.raises(ValueError, match="dtype"):
        GapReport(good.missing.astype({"symbol": object}))
    naive = good.missing.copy()
    naive["hour"] = naive["hour"].dt.tz_localize(None)
    with pytest.raises(ValueError, match="dtype"):
        GapReport(naive)


def test_filled_from_vocabulary_is_daily_rest_or_blank() -> None:
    assert FILLED_FROM == ("daily", "rest", "")
