"""Task 10: open interest from Binance's 5-minute metrics archives, as 1h buckets, and API parity.

Everything is synthetic. Daily metrics archives come through a mocked data.binance.vision, so the
real ``ArchiveStore.fetch`` verifies their checksums. openInterestHist comes through the real
``ProxyClient`` over a mocked local proxy.

One synthetic market drives both sources, labelled the way Binance labels them: the archive stamps
a 5-minute statistics period by its start (``create_time``), and the API stamps it by its end
(``timestamp``), the moment the open interest was read. So the archive row at T and the API row at
T + 5 min hold the same snapshot: ``snapshot(symbol, T + 5 min)``.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
import random
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    archive_url,
    checksum_url,
)
from crypto_trade.tournament.v8.acquire.proxy import ProxyClient, ProxyUnavailableError
from crypto_trade.tournament.v8.datasets import STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v8.open_interest import (
    API_HISTORY_DAYS,
    API_LABEL_OFFSET,
    FIVE_MINUTE_COLUMNS,
    KIND,
    PARITY_COLUMNS,
    PARITY_REL_TOL,
    aggregate_1h,
    api_parity_check,
    assemble_open_interest,
    build_open_interest,
    from_api_rows,
    from_proxy_frame,
    listing_census,
    parity,
    parity_days,
    read_metrics_5m,
)
from crypto_trade.tournament.v8.policy import POLICY

REPO = Path(__file__).resolve().parents[2]
SLOT = pd.Timedelta(minutes=5)
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
LAG = POLICY.lifecycle.oi_available_lag_minutes
HEADER = (
    "create_time,symbol,sum_open_interest,sum_open_interest_value,"
    "count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,count_long_short_ratio,"
    "sum_taker_long_short_vol_ratio"
)


def utc(text: str | pd.Timestamp) -> pd.Timestamp:
    stamp = pd.Timestamp(text)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.as_unit("us")


def ms(stamp: pd.Timestamp) -> int:
    return int((stamp - EPOCH) // pd.Timedelta(milliseconds=1))


def slots(first: str | pd.Timestamp, last: str | pd.Timestamp) -> list[pd.Timestamp]:
    """Every 5-minute slot from ``first`` to ``last``, both included."""

    return list(pd.date_range(utc(first), utc(last), freq="5min", unit="us"))


def snapshot(symbol: str, read_at: pd.Timestamp) -> tuple[float, float]:
    """The synthetic open interest (contracts, then their value) read at ``read_at``: distinct for
    every 5-minute reading of a symbol over the months these tests use."""

    step = int((read_at - EPOCH) // SLOT)
    oi = 10_000.0 + (step % 50_000) * 0.25 + 1_000.0 * len(symbol)
    return oi, oi * 7.5


def archived(symbol: str, create_time: pd.Timestamp) -> tuple[float, float]:
    """What the archive row stamped ``create_time`` holds: the snapshot read 5 minutes later."""

    return snapshot(symbol, create_time + SLOT)


# --- 5-minute frames ------------------------------------------------------------------------------

Reading = tuple[pd.Timestamp | str, float, float]


def five_minute(symbol: str, readings: Sequence[Reading]) -> pd.DataFrame:
    """A canonical 5-minute frame of one symbol: ``(create_time, oi, oi_value)`` per row."""

    return pd.DataFrame(
        {
            "create_time": pd.DatetimeIndex([utc(t) for t, _, _ in readings], dtype=TIMESTAMP),
            "symbol": pd.array([symbol] * len(readings), dtype=STRING),
            "oi": np.array([oi for _, oi, _ in readings], dtype=np.float64),
            "oi_value": np.array([value for _, _, value in readings], dtype=np.float64),
        }
    )


def archive_frame(symbol: str, first: str, last: str) -> pd.DataFrame:
    return five_minute(symbol, [(t, *archived(symbol, t)) for t in slots(first, last)])


# --- the archive store ----------------------------------------------------------------------------

Row = tuple[pd.Timestamp, str, str]  # create_time, sum_open_interest, sum_open_interest_value


def rows_for(symbol: str, stamps: Iterable[pd.Timestamp]) -> list[Row]:
    """Archive rows at ``stamps``, each holding what the archive holds for its slot."""

    out = []
    for stamp in stamps:
        oi, value = archived(symbol, stamp.floor("5min"))
        out.append((stamp, repr(oi), repr(value)))
    return out


def day_rows(symbol: str, day: str) -> list[Row]:
    """A whole day as most archives hold it: the periods starting 00:00 .. 23:55."""

    return rows_for(symbol, slots(f"{day} 00:00", f"{day} 23:55"))


def metrics_csv(symbol: str, rows: Sequence[Row], *, header: bool = True) -> str:
    lines = [HEADER] if header else []
    lines += [
        f"{stamp:%Y-%m-%d %H:%M:%S},{symbol},{oi},{value},1.1,1.2,1.3,0.9"
        for stamp, oi, value in rows
    ]
    return "\n".join(lines) + "\n"


class FakeVision:
    """data.binance.vision in memory: archive and sidecar bytes by URL; anything else is 404."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: ArchiveKey, text: str) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            name = key.filename.removesuffix(".zip") + ".csv"
            archive.writestr(zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0)), text)
        payload = buffer.getvalue()
        self.objects[archive_url(key)] = payload
        digest = hashlib.sha256(payload).hexdigest()
        self.objects[checksum_url(key)] = f"{digest}  {key.filename}\n".encode()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = self.objects.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


Archives = Mapping[tuple[str, str], Sequence[Row] | str]


def make_store(root: Path, archives: Archives) -> ArchiveStore:
    """A store holding verified metrics archives: ``{(symbol, day): rows or raw CSV text}``."""

    fake = FakeVision()
    keys = []
    for (symbol, day), content in archives.items():
        key = ArchiveKey(KIND, symbol, day)
        fake.put(key, content if isinstance(content, str) else metrics_csv(symbol, content))
        keys.append(key)
    store = ArchiveStore(root, backoff_seconds=0)
    if keys:
        report = store.fetch(keys, client_factory=fake.factory)
        assert report.ok == len(keys)
    return store


def whole_days(symbols: Sequence[str], days: Sequence[str]) -> dict[tuple[str, str], list[Row]]:
    return {(symbol, day): day_rows(symbol, day) for symbol in symbols for day in days}


def bucket(frame: pd.DataFrame, symbol: str, hour: str) -> pd.Series:
    rows = frame[(frame["symbol"] == symbol) & (frame["hour"] == utc(hour))]
    assert len(rows) == 1, f"{symbol} {hour}: {len(rows)} buckets"
    return rows.iloc[0]


# --- the local proxy ------------------------------------------------------------------------------


def api_rows(symbol: str, read_at: Iterable[pd.Timestamp]) -> list[dict[str, Any]]:
    """openInterestHist rows as Binance serves them: stamped at the moment of the reading."""

    out = []
    for stamp in read_at:
        oi, value = snapshot(symbol, stamp)
        out.append(
            {
                "symbol": symbol,
                "sumOpenInterest": f"{oi:.8f}",
                "sumOpenInterestValue": f"{value:.8f}",
                "CMCCirculatingSupply": "1000000",
                "timestamp": ms(stamp),
            }
        )
    return out


class FakeOpenInterest:
    """The local proxy's ``/futures/data/openInterestHist``: the rows in range, oldest first, at
    most ``limit`` of them. ``unreachable`` makes every request fail to connect."""

    def __init__(self, rows: Iterable[dict[str, Any]], *, unreachable: bool = False) -> None:
        self.rows = sorted(rows, key=lambda row: (row["symbol"], row["timestamp"]))
        self.unreachable = unreachable
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert (request.url.host, request.url.port) == ("127.0.0.1", 8000), request.url
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        assert request.url.path == "/futures/data/openInterestHist"
        query = request.url.params
        assert query["period"] == "5m" and int(query["limit"]) <= 1000
        lo, hi = int(query["startTime"]), int(query["endTime"])
        page = [
            row
            for row in self.rows
            if row["symbol"] == query["symbol"] and lo <= row["timestamp"] <= hi
        ]
        return httpx.Response(200, json=page[: int(query["limit"])])

    def client(self) -> ProxyClient:
        client = ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)
        client._sleep = lambda seconds: None  # back-off waits pass at once
        return client


# --- aggregate_1h ---------------------------------------------------------------------------------


def test_the_last_reading_of_each_hour_is_its_bucket() -> None:
    frame = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 01:55")
    shuffled = frame.sample(frac=1.0, random_state=7).reset_index(drop=True)

    buckets = aggregate_1h(shuffled, lag_minutes=LAG)

    validate_frame("open_interest_1h", buckets)
    assert [column for column, _ in FIVE_MINUTE_COLUMNS] == list(frame.columns)
    assert list(buckets["hour"]) == [utc("2024-01-01 00:00"), utc("2024-01-01 01:00")]
    # The 00:55 row of the archive holds the snapshot read at 01:00: the hour's last reading.
    assert list(buckets["oi"]) == [
        snapshot("AAAUSDT", utc("2024-01-01 01:00"))[0],
        snapshot("AAAUSDT", utc("2024-01-01 02:00"))[0],
    ]
    assert list(buckets["oi_value"]) == [
        snapshot("AAAUSDT", utc("2024-01-01 01:00"))[1],
        snapshot("AAAUSDT", utc("2024-01-01 02:00"))[1],
    ]
    assert list(buckets["n_obs"]) == [12, 12]
    assert list(buckets["symbol"]) == ["AAAUSDT", "AAAUSDT"]


def test_a_blank_is_nan_and_is_not_counted() -> None:
    nan = np.nan
    readings: list[Reading] = []
    for t in slots("2024-01-01 00:00", "2024-01-01 02:55"):
        oi, value = archived("AAAUSDT", t)
        if t == utc("2024-01-01 00:55"):
            oi, value = nan, nan  # the hour's last reading is blank
        elif utc("2024-01-01 01:00") <= t < utc("2024-01-01 02:00"):
            oi, value = nan, nan  # a whole hour of blanks
        elif t == utc("2024-01-01 02:55"):
            value = nan  # only the value is blank (as Binance's 2023-04-10)
        readings.append((t, oi, value))

    buckets = aggregate_1h(five_minute("AAAUSDT", readings), lag_minutes=LAG)

    first = bucket(buckets, "AAAUSDT", "2024-01-01 00:00")
    assert first["oi"] == archived("AAAUSDT", utc("2024-01-01 00:50"))[0]
    assert first["oi_value"] == archived("AAAUSDT", utc("2024-01-01 00:50"))[1]
    assert first["n_obs"] == 11
    blank = bucket(buckets, "AAAUSDT", "2024-01-01 01:00")
    assert np.isnan(blank["oi"]) and np.isnan(blank["oi_value"]) and blank["n_obs"] == 0
    last = bucket(buckets, "AAAUSDT", "2024-01-01 02:00")
    assert last["oi"] == archived("AAAUSDT", utc("2024-01-01 02:55"))[0]
    assert last["oi_value"] == archived("AAAUSDT", utc("2024-01-01 02:50"))[1]
    assert last["n_obs"] == 12
    values = buckets[["oi", "oi_value"]].to_numpy()
    assert not (values == 0).any()  # never a zero: the CUP-50 cache's defect


def test_the_midnight_bucket_holds_its_twelve_rows() -> None:
    """Regression for the CUP-50 cache's broken 00:00 bucket."""

    frame = archive_frame("AAAUSDT", "2024-01-01 23:00", "2024-01-02 00:55")

    buckets = aggregate_1h(frame, lag_minutes=LAG)

    before, midnight = buckets.iloc[0], buckets.iloc[1]
    assert before["hour"] == utc("2024-01-01 23:00") and before["n_obs"] == 12
    assert before["oi"] == archived("AAAUSDT", utc("2024-01-01 23:55"))[0]
    assert midnight["hour"] == utc("2024-01-02 00:00") and midnight["n_obs"] == 12
    assert midnight["oi"] == archived("AAAUSDT", utc("2024-01-02 00:55"))[0]
    assert midnight["available_time"] == utc("2024-01-02 01:00") + pd.Timedelta(minutes=LAG)


@pytest.mark.parametrize("lag", [0, 10, 25])
def test_available_time_is_the_bucket_end_plus_the_lag(lag: int) -> None:
    frame = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 02:55")

    buckets = aggregate_1h(frame, lag_minutes=lag)

    expected = buckets["hour"] + HOUR + pd.Timedelta(minutes=lag)
    assert (buckets["available_time"] == expected).all()
    assert buckets["available_time"].dtype == TIMESTAMP


@pytest.mark.parametrize("lag", [-1, 1.5, True, "10"])
def test_a_lag_must_be_whole_minutes(lag: Any) -> None:
    frame = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 00:55")
    with pytest.raises((TypeError, ValueError), match="lag"):
        aggregate_1h(frame, lag_minutes=lag)


def test_symbols_are_bucketed_apart_and_sorted() -> None:
    frame = pd.concat(
        [
            archive_frame("BBBUSDT", "2024-01-01 00:00", "2024-01-01 00:55"),
            archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 01:55"),
        ],
        ignore_index=True,
    )

    buckets = aggregate_1h(frame, lag_minutes=LAG)

    assert list(zip(buckets["symbol"], buckets["hour"], strict=True)) == [
        ("AAAUSDT", utc("2024-01-01 00:00")),
        ("AAAUSDT", utc("2024-01-01 01:00")),
        ("BBBUSDT", utc("2024-01-01 00:00")),
    ]
    assert (
        bucket(buckets, "BBBUSDT", "2024-01-01 00:00")["oi"]
        == archived("BBBUSDT", utc("2024-01-01 00:55"))[0]
    )


def test_an_empty_frame_gives_an_empty_canonical_frame() -> None:
    buckets = aggregate_1h(five_minute("AAAUSDT", []), lag_minutes=LAG)

    assert buckets.empty
    validate_frame("open_interest_1h", buckets)


def non_canonical() -> list[tuple[str, Callable[[pd.DataFrame], pd.DataFrame], str]]:
    def duplicate(frame: pd.DataFrame) -> pd.DataFrame:
        return pd.concat([frame, frame.iloc[[3]].assign(oi=1.0)], ignore_index=True)

    def zero(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(oi=np.where(frame.index == 2, 0.0, frame["oi"]))

    def negative(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(oi_value=np.where(frame.index == 2, -5.0, frame["oi_value"]))

    def infinite(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(oi=np.where(frame.index == 2, np.inf, frame["oi"]))

    def naive(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(create_time=frame["create_time"].dt.tz_localize(None))

    def nanoseconds(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(create_time=frame["create_time"].dt.as_unit("ns"))

    def objects(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.assign(symbol=frame["symbol"].astype(object))

    def missing(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.drop(columns=["oi_value"])

    def same_slot(frame: pd.DataFrame) -> pd.DataFrame:
        late = frame.iloc[[11]].assign(
            create_time=frame["create_time"].iat[11] + pd.Timedelta(seconds=30)
        )
        return pd.concat([frame, late], ignore_index=True)

    def null_time(frame: pd.DataFrame) -> pd.DataFrame:
        out = frame.copy()
        out.loc[1, "create_time"] = pd.NaT
        return out

    return [
        ("duplicate", duplicate, "twice"),
        ("zero", zero, "zero"),
        ("negative", negative, "negative"),
        ("infinite", infinite, "infinite"),
        ("naive", naive, "create_time"),
        ("nanoseconds", nanoseconds, "create_time"),
        ("objects", objects, "symbol"),
        ("missing", missing, "columns"),
        ("null_time", null_time, "null"),
        ("same_slot", same_slot, "slot"),
    ]


@pytest.mark.parametrize(("name", "spoil", "message"), non_canonical(), ids=lambda v: str(v))
def test_aggregate_refuses_a_non_canonical_frame(
    name: str, spoil: Callable[[pd.DataFrame], pd.DataFrame], message: str
) -> None:
    del name
    frame = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 00:55")
    with pytest.raises(ValueError, match=message):
        aggregate_1h(spoil(frame), lag_minutes=LAG)


# --- parity ---------------------------------------------------------------------------------------


def test_parity_of_equal_frames_is_empty() -> None:
    frame = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 01:55")

    differences = parity(frame.sample(frac=1.0, random_state=1), frame)

    assert differences.empty
    assert [column for column, _ in PARITY_COLUMNS] == list(differences.columns)


def test_parity_flags_a_differing_value() -> None:
    archive = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 01:55")
    api = archive.copy()
    api.loc[5, "oi"] = api.loc[5, "oi"] + 1.0

    differences = parity(api, archive)

    assert len(differences) == 1
    row = differences.iloc[0]
    assert row["issue"] == "oi"
    assert row["symbol"] == "AAAUSDT" and row["create_time"] == archive["create_time"].iat[5]
    assert row["api_oi"] == archive["oi"].iat[5] + 1.0
    assert row["archive_oi"] == archive["oi"].iat[5]
    assert row["api_oi_value"] == row["archive_oi_value"] == archive["oi_value"].iat[5]


def test_parity_reads_every_kind_of_difference() -> None:
    archive = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 00:55")
    api = archive.copy()
    api.loc[1, "oi_value"] = api.loc[1, "oi_value"] * 2  # the value only
    api.loc[2, ["oi", "oi_value"]] = [1.0, 2.0]  # both
    api.loc[3, "oi"] = np.nan  # a blank against a reading
    archive.loc[4, ["oi", "oi_value"]] = [np.nan, np.nan]  # and the other way round
    api.loc[6, ["oi", "oi_value"]] = [np.nan, np.nan]  # blank on both sides: equal
    archive.loc[6, ["oi", "oi_value"]] = [np.nan, np.nan]
    # a last-bit difference is within the tolerance
    api.loc[7, "oi_value"] = np.nextafter(api.loc[7, "oi_value"], np.inf)
    extra = five_minute("AAAUSDT", [("2024-01-01 01:00", 5.0, 6.0)])
    api = pd.concat([api.drop(index=8), extra], ignore_index=True)

    differences = parity(api, archive)

    issues = dict(zip(differences["create_time"], differences["issue"], strict=True))
    assert issues == {
        utc("2024-01-01 00:05"): "oi_value",
        utc("2024-01-01 00:10"): "oi,oi_value",
        utc("2024-01-01 00:15"): "oi",
        utc("2024-01-01 00:20"): "oi,oi_value",
        utc("2024-01-01 00:40"): "missing_in_api",
        utc("2024-01-01 01:00"): "missing_in_archive",
    }
    absent = differences[differences["issue"] == "missing_in_api"].iloc[0]
    assert np.isnan(absent["api_oi"]) and absent["archive_oi"] == archive["oi"].iat[8]
    assert PARITY_REL_TOL == 1e-9


def test_parity_refuses_duplicates() -> None:
    archive = archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 00:55")
    api = pd.concat([archive, archive.iloc[[0]]], ignore_index=True)
    with pytest.raises(ValueError, match="twice"):
        parity(api, archive)


# --- the API's rows -------------------------------------------------------------------------------


def test_from_api_rows_restamps_each_reading_to_the_archive_period() -> None:
    read_at = slots("2024-01-01 00:05", "2024-01-01 01:00")
    rows = api_rows("AAAUSDT", read_at)
    random.Random(3).shuffle(rows)

    frame = from_api_rows(rows, "AAAUSDT")

    assert list(frame.columns) == [column for column, _ in FIVE_MINUTE_COLUMNS]
    assert frame["create_time"].dtype == TIMESTAMP and frame["symbol"].dtype == STRING
    assert API_LABEL_OFFSET == SLOT
    assert list(frame["create_time"]) == slots("2024-01-01 00:00", "2024-01-01 00:55")
    assert parity(frame, archive_frame("AAAUSDT", "2024-01-01 00:00", "2024-01-01 00:55")).empty


def test_from_api_rows_reads_blanks_and_zeros_as_nan() -> None:
    rows = api_rows("AAAUSDT", slots("2024-01-01 00:05", "2024-01-01 00:30"))
    rows[0]["sumOpenInterest"] = ""
    rows[1]["sumOpenInterestValue"] = None
    rows[2]["sumOpenInterest"] = "0E-8"
    rows[3]["sumOpenInterestValue"] = "0.00000000"
    rows[4].pop("sumOpenInterest")

    frame = from_api_rows(rows, "AAAUSDT")

    assert frame["oi"].isna().tolist() == [True, False, True, False, True, False]
    assert frame["oi_value"].isna().tolist() == [False, True, False, True, False, False]


def test_from_api_rows_drops_an_exact_repeat() -> None:
    rows = api_rows("AAAUSDT", slots("2024-01-01 00:05", "2024-01-01 00:15"))

    frame = from_api_rows([*rows, dict(rows[1])], "AAAUSDT")

    assert len(frame) == 3


def bad_api_rows() -> list[tuple[str, Callable[[list[dict[str, Any]]], None], str]]:
    def other_symbol(rows: list[dict[str, Any]]) -> None:
        rows[1]["symbol"] = "BBBUSDT"

    def off_grid(rows: list[dict[str, Any]]) -> None:
        rows[1]["timestamp"] += 1_000

    def text_time(rows: list[dict[str, Any]]) -> None:
        rows[1]["timestamp"] = str(rows[1]["timestamp"])

    def bool_time(rows: list[dict[str, Any]]) -> None:
        rows[1]["timestamp"] = True

    def negative(rows: list[dict[str, Any]]) -> None:
        rows[1]["sumOpenInterest"] = "-3"

    def words(rows: list[dict[str, Any]]) -> None:
        rows[1]["sumOpenInterestValue"] = "lots"

    def infinite(rows: list[dict[str, Any]]) -> None:
        rows[1]["sumOpenInterest"] = "inf"

    def conflict(rows: list[dict[str, Any]]) -> None:
        rows.append(dict(rows[1], sumOpenInterest="1.5"))

    def not_a_mapping(rows: list[dict[str, Any]]) -> None:
        rows[1] = ["AAAUSDT", 1]  # type: ignore[call-overload]

    return [
        ("other_symbol", other_symbol, "BBBUSDT"),
        ("off_grid", off_grid, "5-minute"),
        ("text_time", text_time, "timestamp"),
        ("bool_time", bool_time, "timestamp"),
        ("negative", negative, "negative"),
        ("words", words, "lots"),
        ("infinite", infinite, "finite"),
        ("conflict", conflict, "twice"),
        ("not_a_mapping", not_a_mapping, "object"),
    ]


@pytest.mark.parametrize(("name", "spoil", "message"), bad_api_rows(), ids=lambda v: str(v))
def test_from_api_rows_refuses_what_binance_never_sends(
    name: str, spoil: Callable[[list[dict[str, Any]]], None], message: str
) -> None:
    del name
    rows = api_rows("AAAUSDT", slots("2024-01-01 00:05", "2024-01-01 00:20"))
    spoil(rows)
    with pytest.raises(ValueError, match=message):
        from_api_rows(rows, "AAAUSDT")


def test_from_api_rows_of_nothing_is_an_empty_frame() -> None:
    frame = from_api_rows([], "AAAUSDT")

    assert frame.empty and list(frame.columns) == [c for c, _ in FIVE_MINUTE_COLUMNS]
    assert frame["create_time"].dtype == TIMESTAMP and frame["symbol"].dtype == STRING


def test_the_proxys_rows_need_the_restamp_to_match_the_archive(tmp_path: Path) -> None:
    """End to end: openInterestHist through the real ProxyClient against verified archives. The
    client keeps Binance's stamp, the end of each period; ``from_proxy_frame`` moves it to the
    archive's, the start. Without it, every row differs."""

    days = ["2024-03-01", "2024-03-02"]
    store = make_store(tmp_path / "raw", whole_days(["AAAUSDT"], days))
    first, end = utc(days[0]), utc(days[-1]) + DAY
    fake = FakeOpenInterest(api_rows("AAAUSDT", slots(first + SLOT, end)))
    client = fake.client()

    raw = client.open_interest_hist("AAAUSDT", start=first + SLOT, end=end + SLOT)
    api = from_proxy_frame(raw)
    archive = read_metrics_5m(store, ["AAAUSDT"], start=first, end=end)

    assert len(api) == len(archive) == 576
    assert parity(api, archive).empty
    assert len(parity(raw, archive)) == 577  # 575 shifted values, one row missing on each side
    pd.testing.assert_frame_equal(
        aggregate_1h(api, lag_minutes=LAG), aggregate_1h(archive, lag_minutes=LAG)
    )


def test_frames_in_archive_labels_are_tagged_and_never_converted_again(tmp_path: Path) -> None:
    """Converting twice would move every reading 5 minutes earlier: the reading at h + 1h + 5 min
    would land in bucket h, after its event time. A converted frame carries
    ``attrs["oi_labels"] == "archive"``, and from_proxy_frame refuses it; so it refuses the
    archive's own rows too. The canonical buckets carry no tag."""

    raw = five_minute("AAAUSDT", [("2024-01-01 00:05", 4.0, 7.0), ("2024-01-01 00:10", 5.0, 8.0)])
    assert raw.attrs == {}
    converted = from_proxy_frame(raw)
    from_json = from_api_rows(
        api_rows("AAAUSDT", slots("2024-01-01 00:05", "2024-01-01 00:10")), "AAAUSDT"
    )
    store = make_store(tmp_path / "raw", whole_days(["AAAUSDT"], ["2024-01-01"]))
    archive = read_metrics_5m(store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-01-02"))

    for frame in (converted, from_json, archive):
        assert frame.attrs == {"oi_labels": "archive"}
        with pytest.raises(ValueError, match="already in the archive's labels"):
            from_proxy_frame(frame)
        with pytest.raises(ValueError, match="already in the archive's labels"):
            from_proxy_frame(frame[frame["oi"] > 0].reset_index(drop=True))
    assert aggregate_1h(archive, lag_minutes=LAG).attrs == {}
    assert from_proxy_frame(raw).attrs == {"oi_labels": "archive"}  # the input is left untouched
    assert raw.attrs == {}


def test_from_proxy_frame_reads_a_zero_as_nan() -> None:
    raw = five_minute("AAAUSDT", [("2024-01-01 00:05", 0.0, 7.0), ("2024-01-01 00:10", 4.0, 0.0)])

    frame = from_proxy_frame(raw)

    assert list(frame["create_time"]) == [utc("2024-01-01 00:00"), utc("2024-01-01 00:05")]
    assert frame["oi"].isna().tolist() == [True, False]
    assert frame["oi_value"].isna().tolist() == [False, True]


# --- archives -------------------------------------------------------------------------------------


def test_build_buckets_verified_archives(tmp_path: Path) -> None:
    archives: dict[tuple[str, str], Sequence[Row] | str] = whole_days(
        ["AAAUSDT", "BBBUSDT"], ["2024-01-01", "2024-01-02"]
    )
    # BBBUSDT's second day: headerless, unordered, with a blank cell and Binance's 0E-8.
    second = day_rows("BBBUSDT", "2024-01-02")
    second[13] = (second[13][0], "", "")  # 01:05
    second[23] = (second[23][0], "0E-8", "0E-8")  # 01:55
    random.Random(5).shuffle(second)
    archives[("BBBUSDT", "2024-01-02")] = metrics_csv("BBBUSDT", second, header=False)
    store = make_store(tmp_path / "raw", archives)

    frame = build_open_interest(
        store,
        ["BBBUSDT", "AAAUSDT", "CCCUSDT"],
        start=utc("2024-01-01 06:00"),
        end=utc("2024-01-02 06:00"),
    )

    validate_frame("open_interest_1h", frame)
    assert set(frame["symbol"]) == {"AAAUSDT", "BBBUSDT"}  # CCCUSDT has no archive
    assert len(frame) == 48
    assert frame["hour"].min() == utc("2024-01-01 06:00")
    assert frame["hour"].max() == utc("2024-01-02 05:00")
    assert (frame["available_time"] == frame["hour"] + HOUR + pd.Timedelta(minutes=LAG)).all()
    hour = bucket(frame, "BBBUSDT", "2024-01-02 01:00")
    assert hour["n_obs"] == 10  # 01:05 blank, 01:55 Binance's placeholder
    assert hour["oi"] == archived("BBBUSDT", utc("2024-01-02 01:50"))[0]
    assert bucket(frame, "AAAUSDT", "2024-01-02 05:00")["n_obs"] == 12


@pytest.mark.parametrize("own_midnight", [True, False])
def test_any_window_gives_the_full_builds_rows(tmp_path: Path, own_midnight: bool) -> None:
    """R-METRICS-DEDUP decides between two files, so a window that starts at midnight still reads
    the day before. 2024-04-03 stamps period ends (00:05 .. the next day's 00:00); 2024-04-04
    holds its own 00:00 row (which then wins) or lacks it (the previous file's then stands)."""

    days = ["2024-04-02", "2024-04-03", "2024-04-04"]
    archives: dict[tuple[str, str], Sequence[Row] | str] = whole_days(["AAAUSDT"], days)
    tail: Row = (utc("2024-04-04 00:00"), "1.25", "9.5")
    archives[("AAAUSDT", "2024-04-03")] = [*day_rows("AAAUSDT", "2024-04-03")[1:], tail]
    if not own_midnight:
        archives[("AAAUSDT", "2024-04-04")] = day_rows("AAAUSDT", "2024-04-04")[1:]
    store = make_store(tmp_path / "raw", archives)
    full = build_open_interest(store, ["AAAUSDT"], start=utc(days[0]), end=utc("2024-04-05"))
    midnight = bucket(full, "AAAUSDT", "2024-04-04 00:00")
    assert midnight["n_obs"] == 12

    for lo, hi in [
        ("2024-04-04 00:00", "2024-04-05 00:00"),
        ("2024-04-03 12:00", "2024-04-04 13:00"),
        ("2024-04-04 00:00", "2024-04-04 01:00"),
    ]:
        window = build_open_interest(store, ["AAAUSDT"], start=utc(lo), end=utc(hi))
        expected = full[(full["hour"] >= utc(lo)) & (full["hour"] < utc(hi))]
        pd.testing.assert_frame_equal(window, expected.reset_index(drop=True))
    first = read_metrics_5m(store, ["AAAUSDT"], start=utc("2024-04-04"), end=utc("2024-04-05"))
    assert first["create_time"].iat[0] == utc("2024-04-04 00:00")
    assert (first["oi"].iat[0] == 1.25) is not own_midnight


@pytest.mark.parametrize("stamp", ["00:00:00", "00:00:01"])
def test_r_metrics_dedup_keeps_the_days_own_row(tmp_path: Path, stamp: str) -> None:
    """When two daily files hold the same 5-minute slot, the row from the file of the slot's own
    day wins. Modelled on 2024-04-03, an end-stamped day (00:05 .. the next day's 00:00) followed
    by a start-stamped one with its own 00:00 row: 1000SHIBUSDT's tail is stamped 00:00:00,
    1000FLOKIUSDT's 00:00:01."""

    archives: dict[tuple[str, str], Sequence[Row] | str] = {}
    tail: Row = (utc(f"2024-04-04 {stamp}"), "1.25", "9.5")
    archives[("AAAUSDT", "2024-04-03")] = [*day_rows("AAAUSDT", "2024-04-03")[1:], tail]
    own = day_rows("AAAUSDT", "2024-04-04")
    # Blank the rest of the first hour, so the bucket's last reading is the 00:00 row itself.
    own[1:12] = [(row[0], "", "") for row in own[1:12]]
    archives[("AAAUSDT", "2024-04-04")] = own
    store = make_store(tmp_path / "raw", archives)

    build = assemble_open_interest(
        store, ["AAAUSDT"], start=utc("2024-04-03"), end=utc("2024-04-05")
    )

    midnight = bucket(build.frame, "AAAUSDT", "2024-04-04 00:00")
    assert midnight["oi"] == archived("AAAUSDT", utc("2024-04-04 00:00"))[0]
    assert midnight["oi"] != 1.25
    assert midnight["n_obs"] == 1
    assert build.counts["foreign_dropped"] == 1 and build.counts["foreign_kept"] == 0
    assert build.files == {"period_start": 1, "period_end": 1, "both": 0, "neither": 0}
    assert build.period_end_days == {"AAAUSDT": ["2024-04-03"]}
    assert bucket(build.frame, "AAAUSDT", "2024-04-03 00:00")["n_obs"] == 11
    rows = read_metrics_5m(store, ["AAAUSDT"], start=utc("2024-04-03"), end=utc("2024-04-05"))
    assert len(rows) == 575 and rows["create_time"].is_unique


def test_a_next_day_slot_only_the_previous_file_holds_is_kept(tmp_path: Path) -> None:
    """Some files run 00:05 .. 24:00 (AIAUSDT 2025-09-18 .. 2025-12-10): a day's 00:00 slot is in
    the previous day's file only. It is kept, so no midnight bucket loses a row."""

    def shifted(day: str) -> list[Row]:
        start = utc(day)
        return rows_for("AAAUSDT", slots(start + SLOT, start + DAY))

    store = make_store(
        tmp_path / "raw",
        {
            ("AAAUSDT", "2025-10-01"): shifted("2025-10-01"),
            ("AAAUSDT", "2025-10-02"): shifted("2025-10-02"),
        },
    )

    build = assemble_open_interest(
        store, ["AAAUSDT"], start=utc("2025-10-01"), end=utc("2025-10-03")
    )

    midnight = bucket(build.frame, "AAAUSDT", "2025-10-02 00:00")
    assert midnight["n_obs"] == 12
    assert bucket(build.frame, "AAAUSDT", "2025-10-01 00:00")["n_obs"] == 11  # no 00:00 slot
    assert build.counts["foreign_kept"] == 1 and build.counts["foreign_dropped"] == 0
    assert build.files == {"period_start": 0, "period_end": 2, "both": 0, "neither": 0}
    assert build.period_end_days == {"AAAUSDT": ["2025-10-01", "2025-10-02"]}


def test_archives_are_counted_by_their_label_shape(tmp_path: Path) -> None:
    """Each archive of a day the window covers is counted once, by the first slots it holds: its
    own day's 00:00 and the next day's. A delisted contract's stub (one 0E-8 row) holds neither.
    A file with both (synthetic: none is in the store) is "both"."""

    stub: list[Row] = [(utc("2024-01-04 02:45"), "0E-8", "0E-8")]
    tail: Row = (utc("2024-01-04 00:00"), "1.25", "9.5")
    store = make_store(
        tmp_path / "raw",
        {
            ("AAAUSDT", "2024-01-01"): day_rows("AAAUSDT", "2024-01-01"),
            ("AAAUSDT", "2024-01-02"): day_rows("AAAUSDT", "2024-01-02"),
            ("AAAUSDT", "2024-01-03"): [*day_rows("AAAUSDT", "2024-01-03"), tail],
            ("AAAUSDT", "2024-01-04"): stub,
        },
    )

    build = assemble_open_interest(
        store, ["AAAUSDT"], start=utc("2024-01-02"), end=utc("2024-01-05")
    )

    # 2024-01-01 is read only for the window's first slot, so it is read but not counted.
    assert build.archives == 4
    assert build.files == {"period_start": 1, "period_end": 0, "both": 1, "neither": 1}
    assert build.by_symbol["AAAUSDT"]["neither"] == 1 and build.period_end_days == {}
    blank = bucket(build.frame, "AAAUSDT", "2024-01-04 02:00")
    assert np.isnan(blank["oi"]) and np.isnan(blank["oi_value"]) and blank["n_obs"] == 0


def test_a_day_cut_short_after_an_end_stamped_day_is_a_period_end(tmp_path: Path) -> None:
    """A partial end-stamped day: no own 00:00 row, its first row in the 00:05 slot, and the day
    before held its 00:00 slot (AIAUSDT 2025-12-11, delisted at 12:20, after 2025-12-10). A
    start-stamped day that merely lacks its 00:00 reading is no period end (BNXUSDT 2022-04-03:
    287 rows from 00:05 to 23:55 after a start-stamped day), and neither is a stub that starts
    later, even after an end-stamped day."""

    def shifted(symbol: str, day: str) -> list[Row]:
        start = utc(day)
        return rows_for(symbol, slots(start + SLOT, start + DAY))

    cut_short = rows_for("AAAUSDT", slots("2025-12-11 00:05", "2025-12-11 12:20"))
    store = make_store(
        tmp_path / "raw",
        {
            ("AAAUSDT", "2025-12-10"): shifted("AAAUSDT", "2025-12-10"),
            ("AAAUSDT", "2025-12-11"): cut_short,
            ("BBBUSDT", "2025-12-10"): day_rows("BBBUSDT", "2025-12-10"),
            ("BBBUSDT", "2025-12-11"): day_rows("BBBUSDT", "2025-12-11")[1:],
            ("CCCUSDT", "2025-12-10"): shifted("CCCUSDT", "2025-12-10"),
            ("CCCUSDT", "2025-12-11"): [(utc("2025-12-11 02:25"), "0E-8", "0E-8")],
        },
    )

    build = assemble_open_interest(
        store, ["AAAUSDT", "BBBUSDT", "CCCUSDT"], start=utc("2025-12-10"), end=utc("2025-12-12")
    )

    assert build.period_end_days == {
        "AAAUSDT": ["2025-12-10", "2025-12-11"],
        "CCCUSDT": ["2025-12-10"],
    }
    assert build.files == {"period_start": 1, "period_end": 3, "both": 0, "neither": 2}
    assert build.by_symbol["BBBUSDT"]["neither"] == 1 and build.by_symbol["CCCUSDT"]["neither"] == 1
    assert bucket(build.frame, "AAAUSDT", "2025-12-11 00:00")["n_obs"] == 12  # the kept tail


def test_the_listing_census_names_the_windows_listed_days_the_store_lacks(tmp_path: Path) -> None:
    """Only the days the buckets lie on count: not the day before the window, which a build reads
    for its first slot, and not a listing gap."""

    store = make_store(tmp_path / "raw", whole_days(["AAAUSDT"], ["2024-01-01", "2024-01-03"]))
    listing = {
        "symbols": {
            "AAAUSDT": {
                "first": "2023-12-30",
                "last": "2024-01-06",
                "gaps": [["2024-01-04", "2024-01-04"]],
            },
            "BBBUSDT": {"first": None, "last": None, "gaps": []},
        }
    }

    census = listing_census(
        listing,
        store,
        ["AAAUSDT", "BBBUSDT", "CCCUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-01-05"),
    )

    assert census == {
        "listed_in_window": 3,
        "not_stored": ["metrics_daily/AAAUSDT/2024-01-02"],
        "symbols_not_listed": ["CCCUSDT"],
    }


def test_a_row_outside_its_files_day_is_refused(tmp_path: Path) -> None:
    rows = [*day_rows("AAAUSDT", "2024-01-01"), *rows_for("AAAUSDT", [utc("2024-01-02 00:05")])]
    store = make_store(tmp_path / "raw", {("AAAUSDT", "2024-01-01"): rows})

    with pytest.raises(ValueError, match="metrics_daily/AAAUSDT/2024-01-01"):
        build_open_interest(store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-01-02"))


def test_two_rows_of_one_file_in_one_slot_keep_the_later(tmp_path: Path) -> None:
    rows = day_rows("AAAUSDT", "2024-01-01")
    rows.insert(12, (utc("2024-01-01 00:55:30"), "4.0", "30.0"))  # a second 00:55 reading
    store = make_store(tmp_path / "raw", {("AAAUSDT", "2024-01-01"): rows})

    build = assemble_open_interest(
        store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-01-02")
    )

    first = bucket(build.frame, "AAAUSDT", "2024-01-01 00:00")
    assert first["n_obs"] == 12 and first["oi"] == 4.0
    assert build.counts["same_slot_dropped"] == 1
    assert build.files == {"period_start": 1, "period_end": 0, "both": 0, "neither": 0}


def test_a_blank_never_displaces_a_reading_of_its_slot(tmp_path: Path) -> None:
    """Modelled on PUMPUSDT and SXPUSDT 2025-04-15: off-grid 0E-8 rows a few seconds or minutes
    after on-grid readings, in the same slot (12:56:50 after 12:55:00; 13:00:11, 13:00:41 and
    13:03:41 after 13:00:00). The reading stands; between two blanks, the later."""

    rows = day_rows("AAAUSDT", "2025-04-15")
    blanks = ["12:56:50", "13:00:11", "13:00:41", "13:03:41", "13:05:31"]
    rows += [(utc(f"2025-04-15 {stamp}"), "0E-8", "0E-8") for stamp in blanks]
    rows += [(utc("2025-04-15 16:45:28"), "0E-8", "0E-8"), (utc("2025-04-15 16:49:11"), "", "")]
    rows = [row for row in rows if row[0] != utc("2025-04-15 16:45")]  # a slot of two blanks
    store = make_store(tmp_path / "raw", {("AAAUSDT", "2025-04-15"): rows})

    build = assemble_open_interest(
        store, ["AAAUSDT"], start=utc("2025-04-15"), end=utc("2025-04-16")
    )
    kept = read_metrics_5m(store, ["AAAUSDT"], start=utc("2025-04-15"), end=utc("2025-04-16"))

    noon = bucket(build.frame, "AAAUSDT", "2025-04-15 12:00")
    assert noon["oi"] == archived("AAAUSDT", utc("2025-04-15 12:55"))[0] and noon["n_obs"] == 12
    assert bucket(build.frame, "AAAUSDT", "2025-04-15 13:00")["n_obs"] == 12
    assert bucket(build.frame, "AAAUSDT", "2025-04-15 16:00")["n_obs"] == 11
    assert build.counts["same_slot_dropped"] == 6
    stamps = set(kept["create_time"])
    assert utc("2025-04-15 13:00") in stamps and utc("2025-04-15 13:00:11") not in stamps
    assert utc("2025-04-15 16:49:11") in stamps and utc("2025-04-15 16:45:28") not in stamps


def test_the_own_days_blank_still_beats_a_foreign_reading(tmp_path: Path) -> None:
    """R-METRICS-DEDUP ranks above the reading preference: the own day's file wins its slot even
    with a blank. (The store never has this case: its 113 cross-file conflicts are all two
    readings.)"""

    tail: Row = (utc("2024-04-04 00:00"), "1.25", "9.5")
    own = day_rows("AAAUSDT", "2024-04-04")
    own[0] = (own[0][0], "0E-8", "0E-8")
    store = make_store(
        tmp_path / "raw",
        {
            ("AAAUSDT", "2024-04-03"): [*day_rows("AAAUSDT", "2024-04-03")[1:], tail],
            ("AAAUSDT", "2024-04-04"): own,
        },
    )

    kept = read_metrics_5m(store, ["AAAUSDT"], start=utc("2024-04-04"), end=utc("2024-04-05"))

    assert kept["create_time"].iat[0] == utc("2024-04-04 00:00")
    assert np.isnan(kept["oi"].iat[0])
    assert (
        bucket(
            build_open_interest(store, ["AAAUSDT"], start=utc("2024-04-04"), end=utc("2024-04-05")),
            "AAAUSDT",
            "2024-04-04 00:00",
        )["n_obs"]
        == 11
    )


def test_build_refuses_bad_arguments(tmp_path: Path) -> None:
    store = make_store(tmp_path / "raw", {})
    with pytest.raises(ValueError, match="whole UTC hour"):
        build_open_interest(
            store, ["AAAUSDT"], start=utc("2024-01-01 00:30"), end=utc("2024-01-02")
        )
    with pytest.raises(ValueError, match="after"):
        build_open_interest(store, ["AAAUSDT"], start=utc("2024-01-02"), end=utc("2024-01-02"))
    with pytest.raises(TypeError, match="symbols"):
        build_open_interest(store, "AAAUSDT", start=utc("2024-01-01"), end=utc("2024-01-02"))
    with pytest.raises(ValueError, match="workers"):
        build_open_interest(
            store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-01-02"), workers=0
        )


def test_build_with_nothing_archived_is_an_empty_canonical_frame(tmp_path: Path) -> None:
    store = make_store(tmp_path / "raw", {})

    frame = build_open_interest(store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-01-02"))

    assert frame.empty
    validate_frame("open_interest_1h", frame)


def test_worker_processes_build_the_same_frame(tmp_path: Path) -> None:
    store = make_store(
        tmp_path / "raw",
        whole_days(["AAAUSDT", "BBBUSDT", "CCCUSDT"], ["2024-01-01", "2024-01-02"]),
    )
    window = {"start": utc("2024-01-01"), "end": utc("2024-01-03")}

    alone = assemble_open_interest(store, ["AAAUSDT", "BBBUSDT", "CCCUSDT"], **window)
    pooled = assemble_open_interest(store, ["AAAUSDT", "BBBUSDT", "CCCUSDT"], workers=2, **window)

    pd.testing.assert_frame_equal(alone.frame, pooled.frame)
    assert alone.counts == pooled.counts and alone.archives == pooled.archives == 6
    assert (
        alone.files
        == pooled.files
        == {
            "period_start": 6,
            "period_end": 0,
            "both": 0,
            "neither": 0,
        }
    )


# --- the parity check -----------------------------------------------------------------------------


def recent_market(tmp_path: Path, days: Sequence[str]) -> tuple[ArchiveStore, list[dict]]:
    store = make_store(tmp_path / "raw", whole_days(["AAAUSDT", "BBBUSDT"], days))
    first, end = utc(days[0]) - 3 * DAY, utc(days[-1]) + 3 * DAY
    rows = [row for symbol in ("AAAUSDT", "BBBUSDT") for row in api_rows(symbol, slots(first, end))]
    return store, rows


def test_parity_days_are_the_last_archived_days_in_the_apis_reach(tmp_path: Path) -> None:
    days = ["2026-08-30", "2026-09-20", *[f"2026-09-{day}" for day in range(22, 29)]]
    store = make_store(tmp_path / "raw", whole_days(["AAAUSDT"], days))
    end = utc("2026-09-28")  # 2026-09-28 is not over before the end

    chosen = parity_days(store, "AAAUSDT", days=7, end=end)

    assert chosen == ["2026-09-20", *[f"2026-09-{day}" for day in range(22, 28)]]
    assert parity_days(store, "AAAUSDT", days=3, end=end) == chosen[-3:]
    # 2026-08-30 is archived, but 29 days before the end: beyond the API's 28-day reach.
    assert API_HISTORY_DAYS == 28
    assert parity_days(store, "AAAUSDT", days=10, end=end) == chosen
    assert parity_days(store, "BBBUSDT", days=7, end=end) == []


def test_the_parity_check_passes_on_a_faithful_api(tmp_path: Path) -> None:
    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    store, rows = recent_market(tmp_path, days)
    fake = FakeOpenInterest(rows)

    check = api_parity_check(
        store, fake.client(), ["AAAUSDT", "BBBUSDT"], days=7, end=utc("2026-09-28")
    )

    assert check.differences.empty and check.passed
    receipt = check.receipt
    assert receipt["passed"] is True
    assert receipt["coverage"] == {"required_days": 7, "complete": True, "short": {}, "skipped": []}
    assert receipt["symbols"]["AAAUSDT"]["days"] == days[1:]
    assert receipt["symbols"]["AAAUSDT"]["rows"] == {"api": 2016, "archive": 2016}
    assert receipt["symbols"]["AAAUSDT"]["buckets"] == {"compared": 168, "differing": 0}
    assert receipt["differences"] == 0


def test_a_requested_symbol_without_archived_days_fails_the_check(tmp_path: Path) -> None:
    """Coverage is part of the gate: every requested symbol over exactly ``days`` days."""

    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    store, rows = recent_market(tmp_path, days)

    check = api_parity_check(
        store,
        FakeOpenInterest(rows).client(),
        ["AAAUSDT", "BBBUSDT", "CCCUSDT"],
        days=7,
        end=utc("2026-09-28"),
    )

    assert check.differences.empty and not check.passed
    assert check.receipt["coverage"] == {
        "required_days": 7,
        "complete": False,
        "short": {},
        "skipped": ["CCCUSDT"],
    }
    assert check.receipt["symbols"]["CCCUSDT"] == {"skipped": "no archived day in the API's reach"}
    assert check.receipt["compared_symbols"] == 2


@pytest.mark.parametrize(
    ("read_at", "buckets_differing"),
    [
        ("2026-09-25 13:35", 0),  # inside the 13:00 bucket: only the 5-minute rows show it
        ("2026-09-25 14:00", 1),  # the 13:00 bucket's last reading: its bucket differs too
    ],
)
def test_the_parity_check_flags_a_changed_reading(
    tmp_path: Path, read_at: str, buckets_differing: int
) -> None:
    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    store, rows = recent_market(tmp_path, days)
    for row in rows:
        if row["symbol"] == "BBBUSDT" and row["timestamp"] == ms(utc(read_at)):
            row["sumOpenInterest"] = "123.0"
    fake = FakeOpenInterest(rows)

    check = api_parity_check(
        store, fake.client(), ["AAAUSDT", "BBBUSDT"], days=7, end=utc("2026-09-28")
    )

    assert not check.passed
    assert list(check.differences["create_time"]) == [utc(read_at) - SLOT]
    assert list(check.differences["issue"]) == ["oi"]
    assert check.differences["api_oi"].iat[0] == 123.0
    assert check.receipt["symbols"]["BBBUSDT"]["buckets"] == {
        "compared": 168,
        "differing": buckets_differing,
    }
    assert check.receipt["symbols"]["AAAUSDT"]["differences"] == 0
    assert check.receipt["differences"] == 1


def test_a_reading_missing_inside_an_hour_changes_its_buckets_count(tmp_path: Path) -> None:
    """The bucket keeps its last value, but not its count of readings: it differs too."""

    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    store, rows = recent_market(tmp_path, days)
    gone = ms(utc("2026-09-24 08:30"))
    rows = [row for row in rows if not (row["symbol"] == "AAAUSDT" and row["timestamp"] == gone)]

    check = api_parity_check(
        store, FakeOpenInterest(rows).client(), ["AAAUSDT"], days=7, end=utc("2026-09-28")
    )

    assert list(check.differences["issue"]) == ["missing_in_api"]
    assert list(check.differences["create_time"]) == [utc("2026-09-24 08:25")]
    assert check.receipt["symbols"]["AAAUSDT"]["buckets"] == {"compared": 168, "differing": 1}


@pytest.mark.parametrize(("wanted", "passed"), [(3, True), (7, False)])
def test_the_parity_check_compares_only_archived_days(
    tmp_path: Path, wanted: int, passed: bool
) -> None:
    """A day missing from the archive is no difference: both sides skip it. But it is short
    coverage: three archived days pass a three-day check and fail a seven-day one."""

    days = ["2026-09-20", "2026-09-22", "2026-09-24"]
    store, rows = recent_market(tmp_path, days)

    check = api_parity_check(
        store, FakeOpenInterest(rows).client(), ["AAAUSDT"], days=wanted, end=utc("2026-09-28")
    )

    assert check.differences.empty and check.passed is passed
    assert check.receipt["symbols"]["AAAUSDT"]["rows"] == {"api": 864, "archive": 864}
    assert check.receipt["coverage"]["short"] == ({} if passed else {"AAAUSDT": 3})


def test_the_parity_check_with_nothing_to_compare_fails(tmp_path: Path) -> None:
    store = make_store(tmp_path / "raw", {})

    check = api_parity_check(
        store, FakeOpenInterest([]).client(), ["AAAUSDT"], days=7, end=utc("2026-09-28")
    )

    assert not check.passed and check.receipt["compared_symbols"] == 0
    nothing = api_parity_check(
        store, FakeOpenInterest([]).client(), [], days=7, end=utc("2026-09-28")
    )
    assert not nothing.passed and nothing.receipt["coverage"]["complete"] is False


def test_an_unreachable_proxy_raises(tmp_path: Path) -> None:
    store, rows = recent_market(tmp_path, ["2026-09-26", "2026-09-27"])
    fake = FakeOpenInterest(rows, unreachable=True)

    with pytest.raises(ProxyUnavailableError):
        api_parity_check(store, fake.client(), ["AAAUSDT"], days=7, end=utc("2026-09-28"))


# --- the CLI --------------------------------------------------------------------------------------


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v8_build.py"
    spec = importlib.util.spec_from_file_location("top40v8_build_oi_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cli(
    tmp_path: Path,
    *extra: str,
    proxy_factory: Callable[[], ProxyClient] | None = None,
    symbols: Sequence[str] = ("AAAUSDT", "BBBUSDT"),
) -> tuple[ModuleType, int]:
    cli = load_cli()
    if proxy_factory is not None:
        cli.ProxyClient = proxy_factory  # the proxy the CLI would reach on 127.0.0.1:8000
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps({"symbols": list(symbols)}))
    code = cli.main(
        [
            "oi",
            "--root",
            str(tmp_path / "raw"),
            "--out",
            str(tmp_path / "canonical"),
            "--symbols-file",
            str(path),
            "--log",
            str(tmp_path / "oi.log"),
            *extra,
        ]
    )
    return cli, code


def test_cli_registers_oi_beside_the_other_builds() -> None:
    commands = load_cli().COMMANDS

    assert {"bars", "oracle", "funding", "lifecycle", "oi"} <= set(commands)
    summary, add_arguments, handler = commands["oi"]
    assert "open interest" in summary and callable(add_arguments) and callable(handler)


def test_cli_oi_writes_the_canonical_frame_and_its_report(tmp_path: Path) -> None:
    make_store(tmp_path / "raw", whole_days(["AAAUSDT", "BBBUSDT"], ["2024-01-01", "2024-01-02"]))

    _, code = run_cli(
        tmp_path, "--start", "2024-01-01", "--end", "2024-01-03", "--no-parity", "--workers", "1"
    )

    assert code == 0
    out = tmp_path / "canonical"
    frame = pd.read_parquet(out / "open_interest_1h.parquet")
    validate_frame("open_interest_1h", frame)
    assert len(frame) == 96
    report = json.loads((out / "open_interest_report.json").read_text())
    assert report["window"] == {
        "start": "2024-01-01T00:00:00+00:00",
        "end": "2024-01-03T00:00:00+00:00",
    }
    assert report["lag_minutes"] == LAG
    assert report["archives"]["read"] == 4
    assert report["rows"] == {"open_interest_1h": 96, "blank": 0, "partial": 0, "full": 96}
    assert report["n_obs"] == {"12": 96}
    assert report["dedup"] == {"foreign_dropped": 0, "foreign_kept": 0, "same_slot_dropped": 0}
    assert report["files"] == {"period_start": 4, "period_end": 0, "both": 0, "neither": 0}
    assert report["period_end_days"] == {}
    assert report["symbols"]["with_buckets"] == 2 and report["symbols"]["without_buckets"] == []
    assert report["coverage"]["AAAUSDT"]["first_hour"] == "2024-01-01T00:00:00+00:00"
    assert report["coverage"]["AAAUSDT"]["last_hour"] == "2024-01-02T23:00:00+00:00"
    assert report["listing"] is None  # no listing.json beside the archives
    assert report["outputs"]["open_interest_1h.parquet"]["rows"] == 96
    assert not (out / "open_interest_parity.json").exists()


def test_cli_oi_refuses_while_metrics_are_being_fetched(tmp_path: Path) -> None:
    make_store(tmp_path / "raw", whole_days(["AAAUSDT"], ["2024-01-01"]))
    lock = tmp_path / "raw" / KIND / ".lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _, code = run_cli(tmp_path, "--start", "2024-01-01", "--end", "2024-01-02", "--no-parity")
    finally:
        os.close(descriptor)

    assert code == 2
    assert not (tmp_path / "canonical" / "open_interest_1h.parquet").exists()


def test_cli_oi_flags_listed_archives_that_are_not_stored(tmp_path: Path) -> None:
    make_store(tmp_path / "raw", whole_days(["AAAUSDT"], ["2024-01-01", "2024-01-03"]))
    listing = {
        "kind": KIND,
        "symbols": {
            "AAAUSDT": {"listed": 3, "first": "2024-01-01", "last": "2024-01-03", "gaps": []},
            "BBBUSDT": {"listed": 0, "first": None, "last": None, "gaps": []},
        },
    }
    (tmp_path / "raw" / KIND / "listing.json").write_text(json.dumps(listing))

    _, code = run_cli(tmp_path, "--start", "2024-01-01", "--end", "2024-01-04", "--no-parity")

    assert code == 3
    report = json.loads((tmp_path / "canonical" / "open_interest_report.json").read_text())
    assert report["listing"]["not_stored"] == ["metrics_daily/AAAUSDT/2024-01-02"]
    assert report["listing"]["listed_in_window"] == 3
    assert (tmp_path / "canonical" / "open_interest_1h.parquet").exists()  # for inspection


def test_cli_oi_parity_passes_on_a_faithful_api(tmp_path: Path) -> None:
    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    _, rows = recent_market(tmp_path, days)
    made: list[ProxyClient] = []

    def factory() -> ProxyClient:
        made.append(FakeOpenInterest(rows).client())
        return made[-1]

    _, code = run_cli(
        tmp_path,
        "--no-build",
        "--parity-symbols",
        "AAAUSDT,BBBUSDT",
        "--parity-end",
        "2026-09-28",
        proxy_factory=factory,
    )

    assert code == 0 and len(made) == 1
    out = tmp_path / "canonical"
    assert not (out / "open_interest_1h.parquet").exists()  # --no-build
    receipt = json.loads((out / "open_interest_parity.json").read_text())
    assert receipt["passed"] is True and receipt["compared_symbols"] == 2
    assert receipt["symbols"]["BBBUSDT"]["days"] == days[1:]
    assert pd.read_parquet(out / "open_interest_parity.parquet").empty


def test_cli_oi_parity_differences_exit_3(tmp_path: Path) -> None:
    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    _, rows = recent_market(tmp_path, days)
    rows = [row for row in rows if row["timestamp"] != ms(utc("2026-09-24 08:00"))]

    _, code = run_cli(
        tmp_path,
        "--no-build",
        "--parity-symbols",
        "AAAUSDT",
        "--parity-end",
        "2026-09-28",
        proxy_factory=lambda: FakeOpenInterest(rows).client(),
    )

    assert code == 3
    differences = pd.read_parquet(tmp_path / "canonical" / "open_interest_parity.parquet")
    assert list(differences["issue"]) == ["missing_in_api"]
    assert list(differences["create_time"]) == [utc("2026-09-24 07:55")]


def test_cli_oi_parity_short_coverage_exits_3(tmp_path: Path) -> None:
    days = [f"2026-09-{day:02d}" for day in range(20, 28)]
    _, rows = recent_market(tmp_path, days)

    _, code = run_cli(
        tmp_path,
        "--no-build",
        "--parity-symbols",
        "AAAUSDT,CCCUSDT",
        "--parity-end",
        "2026-09-28",
        proxy_factory=lambda: FakeOpenInterest(rows).client(),
    )

    assert code == 3
    receipt = json.loads((tmp_path / "canonical" / "open_interest_parity.json").read_text())
    assert receipt["passed"] is False and receipt["differences"] == 0
    assert receipt["coverage"]["skipped"] == ["CCCUSDT"]
    assert "coverage INCOMPLETE" in (tmp_path / "oi.log").read_text()


def test_cli_oi_parity_without_the_proxy_exits_2(tmp_path: Path) -> None:
    _, rows = recent_market(tmp_path, ["2026-09-26", "2026-09-27"])

    _, code = run_cli(
        tmp_path,
        "--no-build",
        "--parity-symbols",
        "AAAUSDT",
        "--parity-end",
        "2026-09-28",
        proxy_factory=lambda: FakeOpenInterest(rows, unreachable=True).client(),
    )

    assert code == 2
    assert not (tmp_path / "canonical" / "open_interest_parity.json").exists()
