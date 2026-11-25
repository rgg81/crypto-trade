"""Canonical dataset schemas and the single frame validator (spec §5)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.datasets import SPECS, DatasetError, DatasetSpec, validate_frame

# Column contracts verbatim from the plan (Task 1); Tasks 3-12 build their frames against these.
# name: (columns, key, event_time, available_time)
CONTRACTS: dict[str, tuple[str, tuple[str, ...], str, str | None]] = {
    "bars_1h": (
        "open_time ts, symbol str, open f8, high f8, low f8, close f8, volume f8, quote_volume f8, "
        "trades i8, taker_buy_volume f8, taker_buy_quote_volume f8, source str",
        ("symbol", "open_time"),
        "open_time",
        None,  # available = open_time + 1h, implicit
    ),
    "funding": (
        "funding_time ts, hour ts, symbol str, rate f8, mark_price f8, interval_hours f8, "
        "source str",
        ("symbol", "funding_time"),
        "funding_time",
        None,
    ),
    "open_interest_1h": (
        "hour ts, symbol str, oi f8, oi_value f8, n_obs i8, available_time ts",
        ("symbol", "hour"),
        "hour",
        "available_time",
    ),
    "klines_1m_events": (
        "notice_id str, open_time ts, symbol str, open f8, high f8, low f8, close f8, volume f8, "
        "trades i8",
        # Ruling R-1M-KEY (the plan had (notice_id, open_time)): under R-ID one CMS notice can
        # name several symbols, each with its own 1m window over the same minutes.
        ("notice_id", "symbol", "open_time"),
        "open_time",
        None,
    ),
    "contracts": (
        "symbol str, base str, onboard_time ts, first_bar ts, last_real_bar ts, eligible bool, "
        "reasons str, archive_only bool",
        ("symbol",),
        "onboard_time",
        None,
    ),
    "notices": (
        "notice_id str, symbol str, kind str, announced_at ts, settlement_at ts, source str, "
        "title str, url str, raw_sha256 str",
        ("notice_id", "symbol"),
        "announced_at",
        None,
    ),
    "membership": (
        "week ts, symbol str, rank i8, median_quote_volume f8",
        ("week", "rank"),
        "week",
        None,
    ),
}
NAMES = sorted(CONTRACTS)


def _columns(text: str) -> tuple[tuple[str, str], ...]:
    return tuple((pair.split()[0], pair.split()[1]) for pair in text.split(","))


def canonical(name: str, rows: int = 3) -> pd.DataFrame:
    """A canonical frame whose every column increases, so any key is sorted and unique."""

    start = pd.Timestamp("2024-01-01", tz="UTC")
    data: dict[str, object] = {}
    for column, kind in SPECS[name].columns:
        if kind == "ts":
            data[column] = pd.date_range(start, periods=rows, freq="7D", unit="us")
        elif kind == "str":
            values = [
                f"SYMBOL{i:03d}" if column == "symbol" else f"{column}-{i:03d}"
                for i in range(rows)
            ]
            data[column] = pd.Series(values, dtype="str")
        elif kind == "f8":
            data[column] = np.arange(1, rows + 1, dtype="float64")
        elif kind == "i8":
            data[column] = np.arange(1, rows + 1, dtype="int64")
        else:
            data[column] = np.arange(rows) % 2 == 0
    return pd.DataFrame(data)


def bars() -> pd.DataFrame:
    """Two symbols x two hours of canonical 1h bars, sorted by (symbol, open_time)."""

    hours = pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC", unit="us")
    return pd.DataFrame(
        {
            "open_time": hours.append(hours),
            "symbol": ["BTCUSDT", "BTCUSDT", "ETHUSDT", "ETHUSDT"],
            "open": [42_000.0, 42_100.0, 2_300.0, 2_310.0],
            "high": [42_200.0, 42_300.0, 2_320.0, 2_330.0],
            "low": [41_900.0, 42_000.0, 2_290.0, 2_300.0],
            "close": [42_100.0, 42_250.0, 2_310.0, 2_320.0],
            "volume": [10.0, 12.0, 100.0, 90.0],
            "quote_volume": [421_000.0, 507_000.0, 231_000.0, 208_800.0],
            "trades": np.array([100, 120, 300, 280], dtype="int64"),
            "taker_buy_volume": [5.0, 6.5, 40.0, 50.0],
            "taker_buy_quote_volume": [210_500.0, 274_625.0, 92_400.0, 116_000.0],
            "source": ["archive", "archive", "archive", "rest"],
        }
    )


def minute_events() -> pd.DataFrame:
    """One batched CMS notice naming two recent members: two 1m windows over the same minutes."""

    minutes = pd.date_range("2024-03-01 10:00", periods=3, freq="min", tz="UTC", unit="us")
    return pd.DataFrame(
        {
            "notice_id": ["1a2b3c4d"] * 6,  # one CMS article code, shared by both symbols (R-ID)
            "open_time": minutes.append(minutes),
            "symbol": ["AAAUSDT"] * 3 + ["BBBUSDT"] * 3,
            "open": [1.00, 1.01, 1.02, 5.00, 5.05, 5.10],
            "high": [1.02, 1.03, 1.04, 5.10, 5.15, 5.20],
            "low": [0.99, 1.00, 1.01, 4.95, 5.00, 5.05],
            "close": [1.01, 1.02, 1.03, 5.05, 5.10, 5.15],
            "volume": [1_000.0, 1_200.0, 900.0, 300.0, 250.0, 280.0],
            "trades": np.array([40, 52, 37, 12, 9, 11], dtype="int64"),
        }
    )


# --- the specs -----------------------------------------------------------------------------------


def test_specs_are_exactly_the_seven_datasets() -> None:
    assert set(SPECS) == set(CONTRACTS)


@pytest.mark.parametrize("name", NAMES)
def test_spec_matches_the_contract(name: str) -> None:
    columns, key, event_time, available_time = CONTRACTS[name]
    assert SPECS[name] == DatasetSpec(name, _columns(columns), key, event_time, available_time)


@pytest.mark.parametrize("name", NAMES)
def test_spec_is_self_consistent(name: str) -> None:
    spec = SPECS[name]
    kinds = dict(spec.columns)
    assert len(kinds) == len(spec.columns)
    assert set(kinds.values()) <= {"ts", "str", "f8", "i8", "bool"}
    assert set(spec.key) <= set(kinds)
    assert kinds[spec.event_time] == "ts"
    assert spec.available_time is None or kinds[spec.available_time] == "ts"


def test_dataset_error_is_a_value_error() -> None:
    assert issubclass(DatasetError, ValueError)


# --- acceptance ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_accepts_a_canonical_frame_and_returns_it(name: str) -> None:
    frame = canonical(name)
    assert validate_frame(name, frame) is frame


@pytest.mark.parametrize("name", NAMES)
def test_accepts_an_empty_canonical_frame(name: str) -> None:
    frame = canonical(name, rows=0)
    assert validate_frame(name, frame) is frame


@pytest.mark.parametrize("name", NAMES)
def test_a_canonical_frame_survives_a_parquet_round_trip(name: str, tmp_path: Path) -> None:
    path = tmp_path / f"{name}.parquet"
    canonical(name).to_parquet(path, index=False, compression="zstd")
    validate_frame(name, pd.read_parquet(path))


def test_accepts_realistic_bars_whatever_the_index_labels() -> None:
    frame = bars()
    assert validate_frame("bars_1h", frame) is frame
    validate_frame("bars_1h", frame.set_axis([7, 3, 5, 1]))  # order is positional, not by label


def test_allows_missing_values_outside_key_and_time_columns() -> None:
    notices = canonical("notices")
    notices.loc[1, "settlement_at"] = pd.NaT
    notices.loc[1, "url"] = None
    validate_frame("notices", notices)
    oi = canonical("open_interest_1h")
    oi.loc[0, ["oi", "oi_value"]] = np.nan  # a blank OI bucket stays NaN, never 0
    validate_frame("open_interest_1h", oi)


# --- klines_1m_events: one notice, several symbols (ruling R-1M-KEY) -----------------------------


def test_one_notice_may_name_two_symbols_over_the_same_minutes() -> None:
    frame = minute_events()
    assert frame["notice_id"].nunique() == 1
    assert frame["open_time"].duplicated().any()  # the two windows overlap minute for minute
    assert validate_frame("klines_1m_events", frame) is frame


def test_a_repeated_notice_symbol_minute_is_still_a_duplicate() -> None:
    frame = minute_events()
    frame.loc[2, "open_time"] = frame.loc[1, "open_time"]  # AAAUSDT twice at 10:01
    with pytest.raises(DatasetError, match="duplicate"):
        validate_frame("klines_1m_events", frame)


def test_minute_events_sort_by_symbol_before_minute() -> None:
    interleaved = minute_events().sort_values(["notice_id", "open_time", "symbol"])
    with pytest.raises(DatasetError, match="sorted"):
        validate_frame("klines_1m_events", interleaved)


# --- rejection -----------------------------------------------------------------------------------


def test_rejects_naive_timestamps() -> None:
    frame = bars()
    frame["open_time"] = frame["open_time"].dt.tz_localize(None)
    with pytest.raises(DatasetError, match="open_time"):
        validate_frame("bars_1h", frame)


def test_rejects_nanosecond_timestamps() -> None:
    frame = bars()
    frame["open_time"] = frame["open_time"].dt.as_unit("ns")
    with pytest.raises(DatasetError, match="open_time"):
        validate_frame("bars_1h", frame)


def test_rejects_a_zone_other_than_utc() -> None:
    frame = bars()
    frame["open_time"] = frame["open_time"].dt.tz_convert("Europe/Berlin")
    with pytest.raises(DatasetError, match="open_time"):
        validate_frame("bars_1h", frame)


@pytest.mark.parametrize("order", [[1, 0, 2, 3], [2, 3, 0, 1], [0, 2, 1, 3]])
def test_rejects_rows_out_of_key_order(order: list[int]) -> None:
    with pytest.raises(DatasetError, match="sorted"):
        validate_frame("bars_1h", bars().iloc[order])


def test_rejects_duplicate_keys() -> None:
    frame = bars()
    frame.loc[1, "open_time"] = frame.loc[0, "open_time"]  # same (symbol, open_time), other values
    with pytest.raises(DatasetError, match="duplicate"):
        validate_frame("bars_1h", frame)


def test_rejects_duplicate_single_column_keys() -> None:
    frame = canonical("contracts")
    frame.loc[1, "symbol"] = frame.loc[0, "symbol"]
    with pytest.raises(DatasetError, match="duplicate"):
        validate_frame("contracts", frame)


def test_rejects_missing_extra_or_reordered_columns() -> None:
    frame = bars()
    for wrong in (
        frame.drop(columns="source"),
        frame.assign(extra=1.0),
        frame[list(reversed(frame.columns))],
    ):
        with pytest.raises(DatasetError, match="columns"):
            validate_frame("bars_1h", wrong)


@pytest.mark.parametrize(
    ("column", "dtype"),
    [
        ("trades", "int32"),
        ("trades", "Int64"),
        ("trades", "float64"),
        ("close", "float32"),
        ("close", "Float64"),
        ("close", object),
        ("symbol", object),  # writes `string`, not `large_string`: different parquet bytes
        ("symbol", "string"),  # the NA-valued variant: different parquet bytes again
    ],
)
def test_rejects_non_canonical_dtypes(column: str, dtype: object) -> None:
    frame = bars()
    frame[column] = frame[column].astype(dtype)
    with pytest.raises(DatasetError, match=column):
        validate_frame("bars_1h", frame)


def test_rejects_non_numpy_booleans() -> None:
    frame = canonical("contracts")
    frame["eligible"] = frame["eligible"].astype("boolean")
    with pytest.raises(DatasetError, match="eligible"):
        validate_frame("contracts", frame)


def test_reports_every_dtype_problem_at_once() -> None:
    frame = bars()
    frame["open_time"] = frame["open_time"].dt.tz_localize(None)
    frame["trades"] = frame["trades"].astype("int32")
    with pytest.raises(DatasetError, match="open_time") as caught:
        validate_frame("bars_1h", frame)
    assert "trades" in str(caught.value)


def test_rejects_missing_key_values() -> None:
    frame = bars()
    frame.loc[2, "symbol"] = None
    with pytest.raises(DatasetError, match=r"null values .*'symbol': 1"):
        validate_frame("bars_1h", frame)
    frame = bars()
    frame.loc[0, "open_time"] = pd.NaT
    with pytest.raises(DatasetError, match=r"null values .*'open_time': 1"):
        validate_frame("bars_1h", frame)


def test_rejects_rows_without_an_event_time() -> None:
    frame = canonical("notices")
    frame.loc[1, "announced_at"] = pd.NaT
    with pytest.raises(DatasetError, match=r"null values .*'announced_at': 1"):
        validate_frame("notices", frame)


def test_rejects_rows_available_before_they_happen() -> None:
    frame = canonical("open_interest_1h")
    frame["available_time"] = frame["hour"] + pd.Timedelta(hours=1, minutes=10)
    validate_frame("open_interest_1h", frame)
    frame.loc[1, "available_time"] = frame.loc[1, "hour"] - pd.Timedelta(minutes=1)
    with pytest.raises(DatasetError, match="available_time"):
        validate_frame("open_interest_1h", frame)


def test_rejects_unknown_datasets_and_non_frames() -> None:
    with pytest.raises(DatasetError, match="unknown"):
        validate_frame("bars_8h", bars())
    with pytest.raises(DatasetError):
        validate_frame("bars_1h", bars().to_dict())  # type: ignore[arg-type]
