"""Task 6: canonical 1h bars, dead-feed clipping, 8h aggregation and the V6 8h oracle.

Everything is synthetic. One "market" (``kline``) is served by every source: monthly and daily
archives through a mocked data.binance.vision (the real ``ArchiveStore.fetch`` verifies their
checksums), and REST klines through the real ``ProxyClient`` over a mocked proxy. Each test then
reads the ``source`` column and the gap report to see which source a bar came from.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
import zipfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import ModuleType

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import datasets, lifecycle
from crypto_trade.tournament.v9.acquire import archives
from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    archive_url,
    checksum_url,
)
from crypto_trade.tournament.v9.acquire.proxy import (
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
)
from crypto_trade.tournament.v9.bars import (
    BARS_8H_COLUMNS,
    BUCKET_FIELD,
    EXPLAINED_REASONS,
    adjudicate_rest,
    aggregate_8h,
    bar_life,
    build_bars_1h,
    check_allowlist,
    clip,
    clipped_rows,
    dead_feed_tail,
    early_ends,
    explain_oracle,
    load_allowlist,
    oracle_compare,
    oracle_entries,
    read_v6_bars_8h,
    write_allowlist,
)
from crypto_trade.tournament.v9.gaps import GapReport

REPO = Path(__file__).resolve().parents[3]
HOUR = pd.Timedelta(hours=1)
MONTHLY, DAILY = "klines_1h_monthly", "klines_1h_daily"
FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trades",
    "taker_buy_volume",
    "taker_buy_quote_volume",
)


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def hours(first: str, last: str) -> pd.DatetimeIndex:
    """Every hour from ``first`` to ``last``, both included."""

    return pd.date_range(utc(first), utc(last), freq="h", unit="us")


def month_hours(period: str) -> pd.DatetimeIndex:
    start = utc(f"{period}-01")
    return pd.date_range(start, start + pd.offsets.MonthBegin(1), freq="h", unit="us")[:-1]


def day_hours(day: str) -> pd.DatetimeIndex:
    return hours(f"{day} 00:00", f"{day} 23:00")


# --- one synthetic market ------------------------------------------------------------------------


def kline(symbol: str, hour: pd.Timestamp, *, bump: float = 0.0) -> list:
    """The Binance kline row every source serves for ``symbol`` at ``hour`` (``bump`` shifts the
    prices, to tell a planted conflicting copy apart)."""

    seconds = int(hour.timestamp())
    step = seconds // 3600
    base = 10.0 + (step % 40) * 0.25 + 0.125 * len(symbol) + bump
    volume = 100.0 + step % 13
    quote = volume * base
    return [
        seconds * 1000,
        base,
        base + 0.5,
        base - 0.25,
        base + 0.25,
        volume,
        seconds * 1000 + 3_599_999,
        quote,
        10 + step % 7,
        volume / 2,
        quote / 2,
        0,
    ]


def truth(symbol: str, index: Iterable[pd.Timestamp]) -> pd.DataFrame:
    """What the canonical frame must hold for ``symbol`` at ``index`` (``source`` aside)."""

    rows = [kline(symbol, hour) for hour in index]
    return pd.DataFrame(
        {
            "open_time": pd.DatetimeIndex(list(index)).as_unit("us"),
            "symbol": pd.array([symbol] * len(rows), dtype="str"),
            "open": [row[1] for row in rows],
            "high": [row[2] for row in rows],
            "low": [row[3] for row in rows],
            "close": [row[4] for row in rows],
            "volume": [row[5] for row in rows],
            "quote_volume": [row[7] for row in rows],
            "trades": np.asarray([row[8] for row in rows], dtype=np.int64),
            "taker_buy_volume": [row[9] for row in rows],
            "taker_buy_quote_volume": [row[10] for row in rows],
        }
    )


def zip_rows(key: ArchiveKey, rows: list[list]) -> bytes:
    text = "\n".join(",".join(repr(value) for value in row) for row in rows) + "\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        name = key.filename.removesuffix(".zip") + ".csv"
        archive.writestr(zipfile.ZipInfo(name, date_time=(2022, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


class FakeVision:
    """data.binance.vision in memory: archive and sidecar bytes by URL; anything else is 404."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.requested: list[str] = []

    def put(self, key: ArchiveKey, rows: list[list]) -> None:
        payload = zip_rows(key, rows)
        self.objects[archive_url(key)] = payload
        digest = hashlib.sha256(payload).hexdigest()
        self.objects[checksum_url(key)] = f"{digest}  {key.filename}\n".encode()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        body = self.objects.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


class FakeRest:
    """The local proxy's ``/fapi/v1/klines``: serves the market for the listed (symbol, hour)s."""

    def __init__(
        self, served: Mapping[str, Iterable[pd.Timestamp]], *, invalid: Iterable[str] = ()
    ) -> None:
        self.served = {symbol: sorted(index) for symbol, index in served.items()}
        self.invalid = set(invalid)
        self.calls: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        symbol = params["symbol"]
        first, last, limit = int(params["startTime"]), int(params["endTime"]), int(params["limit"])
        assert params["interval"] == "1h" and limit <= 1000
        self.calls.append(
            (
                symbol,
                pd.Timestamp(first, unit="ms", tz="UTC"),
                pd.Timestamp(last, unit="ms", tz="UTC"),
            )
        )
        if symbol in self.invalid:
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        rows = []
        for hour in self.served.get(symbol, []):
            row = kline(symbol, hour)
            if first <= row[0] <= last:
                rows.append([value if isinstance(value, int) else repr(value) for value in row])
        return httpx.Response(200, json=rows[:limit])

    def client(self) -> ProxyClient:
        return ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)


def dead_kline(hour: pd.Timestamp, price: float) -> list:
    """A dead-feed bar: no trade, every price the last close (the MKR shape)."""

    ms = int(hour.timestamp()) * 1000
    return [ms, price, price, price, price, 0.0, ms + 3_599_999, 0.0, 0, 0.0, 0.0, 0]


def make_store(
    root: Path, archives: Mapping[ArchiveKey, Iterable[pd.Timestamp] | list[list]]
) -> ArchiveStore:
    """A store holding verified ``archives``: key -> the hours its CSV holds (served by
    ``kline``), or the CSV's rows themselves."""

    fake = FakeVision()
    for key, content in archives.items():
        rows = content if isinstance(content, list) else [kline(key.symbol, h) for h in content]
        fake.put(key, rows)
    store = ArchiveStore(root, backoff_seconds=0)
    report = store.fetch(list(archives), client_factory=fake.factory)
    assert report.ok == len(archives)
    return store


def daily_fetcher(
    store: ArchiveStore, fake: FakeVision, calls: list[tuple[list[ArchiveKey], bool]]
):
    """A ``fetch_daily`` over ``fake`` that records each call as ``(keys, recheck_absent)``."""

    def fetch(keys: list[ArchiveKey], *, recheck_absent: bool) -> None:
        calls.append((list(keys), recheck_absent))
        store.fetch(keys, client_factory=fake.factory, recheck_absent=recheck_absent)

    return fetch


def fetch_calls(calls: list[tuple[list[ArchiveKey], bool]]) -> list[tuple[list[str], bool]]:
    return [(sorted(map(str, keys)), recheck) for keys, recheck in calls]


def by_hour(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    return frame[frame["symbol"] == symbol].set_index("open_time")


def assert_market(frame: pd.DataFrame, symbol: str, index: pd.DatetimeIndex) -> None:
    got = frame[frame["symbol"] == symbol].reset_index(drop=True)
    expected = truth(symbol, index)
    pd.testing.assert_frame_equal(got.drop(columns="source"), expected)


# --- build_bars_1h ------------------------------------------------------------------------------


def test_holes_are_filled_from_daily_archives_then_rest(tmp_path: Path) -> None:
    """The known hole shapes: FLOW lacks Feb 26-28 (daily zips exist for the 26th and 27th only,
    so the 28th comes from REST); GMT lacks Apr 1-2 (no daily zips: REST); BTC is complete."""

    feb_hole = hours("2022-02-26", "2022-02-28 23:00")
    apr_hole = hours("2022-04-01", "2022-04-02 23:00")
    life = hours("2022-02-01", "2022-04-30 23:00")
    archives: dict[ArchiveKey, pd.DatetimeIndex] = {}
    for symbol in ("BTCUSDT", "FLOWUSDT", "GMTUSDT"):
        for period in ("2022-02", "2022-03", "2022-04"):
            index = month_hours(period)
            if symbol == "FLOWUSDT":
                index = index.difference(feb_hole)
            if symbol == "GMTUSDT":
                index = index.difference(apr_hole)
            archives[ArchiveKey(MONTHLY, symbol, period)] = index
    store = make_store(tmp_path / "raw", archives)
    vision = FakeVision()
    for day in ("2022-02-26", "2022-02-27"):
        vision.put(
            ArchiveKey(DAILY, "FLOWUSDT", day), [kline("FLOWUSDT", h) for h in day_hours(day)]
        )
    rest = FakeRest({"FLOWUSDT": day_hours("2022-02-28"), "GMTUSDT": apr_hole})
    fetched: list[list[ArchiveKey]] = []

    bars, report = build_bars_1h(
        store,
        ["GMTUSDT", "FLOWUSDT", "BTCUSDT", "FLOWUSDT"],
        start=utc("2022-02-01"),
        end=utc("2022-05-01"),
        proxy=rest.client(),
        fetch_daily=daily_fetcher(store, vision, fetched),
    )

    assert datasets.validate_frame("bars_1h", bars) is bars
    for symbol in ("BTCUSDT", "FLOWUSDT", "GMTUSDT"):
        assert_market(bars, symbol, life)
    flow = by_hour(bars, "FLOWUSDT")["source"]
    assert set(flow[hours("2022-02-26", "2022-02-27 23:00")]) == {"daily"}
    assert set(flow[day_hours("2022-02-28")]) == {"rest"}
    assert set(flow.drop(feb_hole)) == {"monthly"}
    gmt = by_hour(bars, "GMTUSDT")["source"]
    assert set(gmt[apr_hole]) == {"rest"} and set(gmt.drop(apr_hole)) == {"monthly"}
    assert set(by_hour(bars, "BTCUSDT")["source"]) == {"monthly"}

    assert isinstance(report, GapReport)
    missing = report.missing
    assert len(missing) == 72 + 48
    flow_report = missing[missing["symbol"] == "FLOWUSDT"].set_index("hour")["filled_from"]
    assert list(flow_report.index) == list(feb_hole)
    assert list(flow_report) == ["daily"] * 48 + ["rest"] * 24
    gmt_report = missing[missing["symbol"] == "GMTUSDT"]
    assert list(gmt_report["hour"]) == list(apr_hole)
    assert set(gmt_report["filled_from"]) == {"rest"}
    assert report.unfilled.empty

    # one fetch of exactly the daily archives the holes need; the store keeps their outcome
    assert fetch_calls(fetched) == [
        (
            [
                "klines_1h_daily/FLOWUSDT/2022-02-26",
                "klines_1h_daily/FLOWUSDT/2022-02-27",
                "klines_1h_daily/FLOWUSDT/2022-02-28",
                "klines_1h_daily/GMTUSDT/2022-04-01",
                "klines_1h_daily/GMTUSDT/2022-04-02",
            ],
            False,  # weeks before the build's end: an absence is final
        )
    ]
    assert store.status(ArchiveKey(DAILY, "FLOWUSDT", "2022-02-28")) == "absent"
    # a rebuild finds every daily archive resolved (ok or absent) and fetches nothing
    again: list[list[ArchiveKey]] = []
    rebuilt, _ = build_bars_1h(
        store,
        ["BTCUSDT", "FLOWUSDT", "GMTUSDT"],
        start=utc("2022-02-01"),
        end=utc("2022-05-01"),
        proxy=FakeRest({"FLOWUSDT": day_hours("2022-02-28"), "GMTUSDT": apr_hole}).client(),
        fetch_daily=daily_fetcher(store, vision, again),
    )
    assert again == []
    pd.testing.assert_frame_equal(rebuilt, bars)
    # REST is asked only for what the daily archives did not fill
    assert [(call[0], call[1], call[2]) for call in rest.calls] == [
        ("FLOWUSDT", utc("2022-02-28"), utc("2022-03-01") - pd.Timedelta(milliseconds=1)),
        ("GMTUSDT", utc("2022-04-01"), utc("2022-04-03") - pd.Timedelta(milliseconds=1)),
    ]


def test_monthly_bars_win_over_daily_ones(tmp_path: Path) -> None:
    month = month_hours("2022-01")
    hole = hours("2022-01-10 05:00", "2022-01-10 06:00")
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month.difference(hole)}
    )
    vision = FakeVision()
    # the day's daily zip disagrees with the monthly one at every hour (bumped prices)
    vision.put(
        ArchiveKey(DAILY, "ADAUSDT", "2022-01-10"),
        [kline("ADAUSDT", h, bump=1000.0) for h in day_hours("2022-01-10")],
    )

    bars, report = build_bars_1h(
        store,
        ["ADAUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-02-01"),
        proxy=None,
        fetch_daily=daily_fetcher(store, vision, []),
    )

    frame = by_hour(bars, "ADAUSDT")
    assert len(frame) == len(month)
    assert set(frame.loc[hole, "source"]) == {"daily"}
    assert list(frame.loc[hole, "open"]) == [kline("ADAUSDT", h, bump=1000.0)[1] for h in hole]
    kept = frame.drop(hole)
    assert set(kept["source"]) == {"monthly"}
    assert list(kept["open"]) == [kline("ADAUSDT", h)[1] for h in month.difference(hole)]
    assert list(report.missing["filled_from"]) == ["daily", "daily"]


def test_rest_fills_only_the_missing_hours_of_its_window(tmp_path: Path) -> None:
    month = month_hours("2022-01")
    holes = pd.DatetimeIndex([utc("2022-01-10 02:00"), utc("2022-01-10 12:00")])
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month.difference(holes)}
    )

    class Bumped(FakeRest):  # REST disagrees with the archives at every hour
        def handler(self, request: httpx.Request) -> httpx.Response:
            response = super().handler(request)
            if response.status_code != 200:
                return response
            rows = response.json()
            for row in rows:
                for position in (1, 2, 3, 4):
                    row[position] = repr(float(row[position]) + 1000.0)
            return httpx.Response(200, json=rows)

    rest = Bumped({"ADAUSDT": day_hours("2022-01-10")})
    bars, report = build_bars_1h(
        store, ["ADAUSDT"], start=utc("2022-01-01"), end=utc("2022-02-01"), proxy=rest.client()
    )

    assert len(rest.calls) == 1  # one window spans both holes and the hours between them
    frame = by_hour(bars, "ADAUSDT")
    assert len(frame) == len(month)
    assert set(frame.loc[holes, "source"]) == {"rest"}
    assert list(frame.loc[holes, "open"]) == [kline("ADAUSDT", h)[1] + 1000.0 for h in holes]
    kept = frame.drop(holes)
    assert set(kept["source"]) == {"monthly"}
    assert list(kept["open"]) == [kline("ADAUSDT", h)[1] for h in month.difference(holes)]
    assert list(report.missing["filled_from"]) == ["rest", "rest"]


def test_rest_requests_stay_within_one_page(tmp_path: Path) -> None:
    life = hours("2022-01-01", "2022-03-31 23:00")
    hole = pd.date_range(utc("2022-01-10"), periods=1500, freq="h", unit="us")
    # the hole swallows February: that month has no archive at all
    archives = {
        ArchiveKey(MONTHLY, "ADAUSDT", period): month_hours(period).difference(hole)
        for period in ("2022-01", "2022-03")
    }
    store = make_store(tmp_path / "raw", archives)
    rest = FakeRest({"ADAUSDT": hole})

    bars, report = build_bars_1h(
        store, ["ADAUSDT"], start=utc("2022-01-01"), end=utc("2022-04-01"), proxy=rest.client()
    )

    assert_market(bars, "ADAUSDT", life)
    assert list(report.missing["filled_from"]) == ["rest"] * 1500
    assert all(last - first < pd.Timedelta(hours=1000) for _, first, last in rest.calls)


def test_a_rest_rejection_other_than_an_unknown_symbol_raises(tmp_path: Path) -> None:
    month = month_hours("2022-01")
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month.delete(5)}
    )

    def reject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": -1100, "msg": "Illegal characters found."})

    proxy = ProxyClient(transport=httpx.MockTransport(reject), pace_seconds=0)
    with pytest.raises(ProxyResponseError):
        build_bars_1h(
            store, ["ADAUSDT"], start=utc("2022-01-01"), end=utc("2022-02-01"), proxy=proxy
        )


def test_unfillable_holes_stay_unfilled_and_a_delisted_symbol_skips_rest(tmp_path: Path) -> None:
    month = month_hours("2022-01")
    halt = hours("2022-01-10 05:00", "2022-01-10 07:00")
    gone = hours("2022-01-20 00:00", "2022-01-20 01:00")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "HALTUSDT", "2022-01"): month.difference(halt),
            ArchiveKey(MONTHLY, "GONEUSDT", "2022-01"): month.difference(gone),
        },
    )
    rest = FakeRest({}, invalid={"GONEUSDT"})  # HALT: REST has nothing; GONE: -1121

    bars, report = build_bars_1h(
        store,
        ["HALTUSDT", "GONEUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-02-01"),
        proxy=rest.client(),
        fetch_daily=daily_fetcher(store, FakeVision(), []),
    )

    assert len(by_hour(bars, "HALTUSDT")) == len(month) - 3
    assert len(by_hour(bars, "GONEUSDT")) == len(month) - 2
    unfilled = report.unfilled
    assert [(row.symbol, row.hour) for row in unfilled.itertuples()] == [
        *[("GONEUSDT", hour) for hour in gone],
        *[("HALTUSDT", hour) for hour in halt],
    ]
    assert {call[0] for call in rest.calls} == {"HALTUSDT", "GONEUSDT"}


def test_an_unavailable_proxy_raises_rather_than_leaving_holes(tmp_path: Path) -> None:
    month = month_hours("2022-01")
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month.delete(100)}
    )

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    proxy = ProxyClient(transport=httpx.MockTransport(refuse), pace_seconds=0)
    proxy._sleep = lambda seconds: None  # the client's test seam: no real back-off

    with pytest.raises(ProxyUnavailableError):
        build_bars_1h(
            store, ["ADAUSDT"], start=utc("2022-01-01"), end=utc("2022-02-01"), proxy=proxy
        )


def test_a_symbol_trading_at_the_archive_horizon_is_extended_to_end(tmp_path: Path) -> None:
    """Every symbol with an archive for the latest month is extended to ``end`` first, and the
    daily archives, then REST, decide where its life ends.

    - LIVE trades to the end: its tail comes from them.
    - DEAD stopped mid-month: its days are asked for too, since a hole at a month's end must not
      end a life, but nothing holds them. Its life ends at its last bar, and nothing past that bar
      is a gap.
    - OLD ended long before the horizon: nothing is asked.
    """

    archives = {
        ArchiveKey(MONTHLY, "LIVEUSDT", "2022-02"): month_hours("2022-02"),
        ArchiveKey(MONTHLY, "LIVEUSDT", "2022-03"): month_hours("2022-03"),
        ArchiveKey(MONTHLY, "DEADUSDT", "2022-02"): month_hours("2022-02"),
        ArchiveKey(MONTHLY, "DEADUSDT", "2022-03"): hours("2022-03-01", "2022-03-15 10:00"),
        ArchiveKey(MONTHLY, "OLDUSDT", "2021-12"): month_hours("2021-12"),
    }
    store = make_store(tmp_path / "raw", archives)
    vision = FakeVision()
    vision.put(
        ArchiveKey(DAILY, "LIVEUSDT", "2022-04-01"),
        [kline("LIVEUSDT", h) for h in day_hours("2022-04-01")],
    )
    # REST holds Apr 2 up to 09:00: the 10:00 and 11:00 bars are not closed yet
    rest = FakeRest({"LIVEUSDT": hours("2022-04-02 00:00", "2022-04-02 09:00")})
    fetched: list[list[ArchiveKey]] = []

    bars, report = build_bars_1h(
        store,
        ["LIVEUSDT", "DEADUSDT", "OLDUSDT"],
        start=utc("2021-12-01"),
        end=utc("2022-04-02 12:00"),
        proxy=rest.client(),
        fetch_daily=daily_fetcher(store, vision, fetched),
    )

    assert_market(bars, "LIVEUSDT", hours("2022-02-01", "2022-04-02 09:00"))
    assert_market(bars, "DEADUSDT", hours("2022-02-01", "2022-03-15 10:00"))
    assert_market(bars, "OLDUSDT", month_hours("2021-12"))
    live = by_hour(bars, "LIVEUSDT")["source"]
    assert set(live[day_hours("2022-04-01")]) == {"daily"}
    assert set(live[hours("2022-04-02 00:00", "2022-04-02 09:00")]) == {"rest"}
    dead_days = [str(day.date()) for day in pd.date_range("2022-03-15", "2022-04-02")]
    assert fetch_calls(fetched) == [
        (
            sorted(
                [f"klines_1h_daily/DEADUSDT/{day}" for day in dead_days]
                + ["klines_1h_daily/LIVEUSDT/2022-04-01", "klines_1h_daily/LIVEUSDT/2022-04-02"]
            ),
            False,
        )
    ]
    assert {call[0] for call in rest.calls} == {"LIVEUSDT", "DEADUSDT"}
    missing = report.missing
    assert set(missing["symbol"]) == {"LIVEUSDT"}
    assert list(missing["hour"]) == list(hours("2022-04-01", "2022-04-02 09:00"))
    assert list(missing["filled_from"]) == ["daily"] * 24 + ["rest"] * 10


def test_the_window_bounds_the_bars_and_needs_whole_hours(tmp_path: Path) -> None:
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month_hours("2022-01")}
    )

    bars, report = build_bars_1h(
        store, ["ADAUSDT"], start=utc("2022-01-10"), end=utc("2022-01-12"), proxy=None
    )

    assert list(bars["open_time"]) == list(hours("2022-01-10", "2022-01-11 23:00"))
    assert report.missing.empty
    with pytest.raises(ValueError):
        build_bars_1h(
            store, ["ADAUSDT"], start=utc("2022-01-10 00:30"), end=utc("2022-01-12"), proxy=None
        )
    with pytest.raises(ValueError):
        build_bars_1h(
            store, ["ADAUSDT"], start=utc("2022-01-12"), end=utc("2022-01-10"), proxy=None
        )


def test_a_symbol_without_archives_is_absent_not_invented(tmp_path: Path) -> None:
    store = make_store(
        tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): month_hours("2022-01")}
    )
    bars, report = build_bars_1h(
        store, ["ADAUSDT", "NONEUSDT"], start=utc("2022-01-01"), end=utc("2022-02-01"), proxy=None
    )

    assert set(bars["symbol"]) == {"ADAUSDT"}
    assert report.missing.empty


@pytest.mark.parametrize(
    "planted",
    [
        [utc("2022-01-10 05:30")],  # off the hour
        [utc("2022-02-01 00:00")],  # outside the archive's month
    ],
)
def test_an_archive_with_misplaced_bars_is_refused(tmp_path: Path, planted: list) -> None:
    index = month_hours("2022-01").append(pd.DatetimeIndex(planted)).sort_values()
    store = make_store(tmp_path / "raw", {ArchiveKey(MONTHLY, "ADAUSDT", "2022-01"): index})

    with pytest.raises(ValueError, match="ADAUSDT"):
        build_bars_1h(
            store, ["ADAUSDT"], start=utc("2022-01-01"), end=utc("2022-03-01"), proxy=None
        )


def test_the_built_frame_is_canonical_and_survives_parquet(tmp_path: Path) -> None:
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "ETHUSDT", "2022-01"): month_hours("2022-01"),
            ArchiveKey(MONTHLY, "BTCUSDT", "2022-01"): month_hours("2022-01"),
        },
    )
    bars, _ = build_bars_1h(
        store, ["ETHUSDT", "BTCUSDT"], start=utc("2022-01-01"), end=utc("2022-02-01"), proxy=None
    )

    assert list(bars["symbol"].unique()) == ["BTCUSDT", "ETHUSDT"]  # sorted by the key
    path = tmp_path / "bars_1h.parquet"
    bars.to_parquet(path, compression="zstd", index=False)
    back = pd.read_parquet(path)
    datasets.validate_frame("bars_1h", back)
    pd.testing.assert_frame_equal(back, bars)


# --- dead-feed tail and clipping ----------------------------------------------------------------


def frame_of(rows: list[tuple]) -> pd.DataFrame:
    """A canonical bars_1h frame from (symbol, hour, open, high, low, close, volume) rows."""

    frame = pd.DataFrame(
        {
            "open_time": pd.DatetimeIndex([utc(row[1]) for row in rows]).as_unit("us"),
            "symbol": pd.array([row[0] for row in rows], dtype="str"),
            "open": [float(row[2]) for row in rows],
            "high": [float(row[3]) for row in rows],
            "low": [float(row[4]) for row in rows],
            "close": [float(row[5]) for row in rows],
            "volume": [float(row[6]) for row in rows],
            "quote_volume": [float(row[6]) * float(row[5]) for row in rows],
            "trades": np.asarray([1 if row[6] else 0 for row in rows], dtype=np.int64),
            "taker_buy_volume": [float(row[6]) / 2 for row in rows],
            "taker_buy_quote_volume": [float(row[6]) * float(row[5]) / 2 for row in rows],
            "source": pd.array(["monthly"] * len(rows), dtype="str"),
        }
    )
    frame = frame.sort_values(["symbol", "open_time"], ignore_index=True)
    return datasets.validate_frame("bars_1h", frame)


def series(symbol: str, start: str, spec: list[tuple[float, float, float, float, float]]):
    first = utc(start)
    return [(symbol, str(first + i * HOUR), *values) for i, values in enumerate(spec)]


LIVE = (10.0, 11.0, 9.0, 10.5, 5.0)
DEAD = (10.5, 10.5, 10.5, 10.5, 0.0)


def dead_panel() -> pd.DataFrame:
    return frame_of(
        # the MKR shape: trading, then a feed of zero-volume constant bars to the end
        series("MKRUSDT", "2025-09-01", [LIVE] * 4 + [DEAD] * 5)
        # a zero-volume bar mid-life is not a tail
        + series("MIDUSDT", "2025-09-01", [LIVE, DEAD, LIVE, LIVE])
        # a trailing run shorter than min_run
        + series("SHORTUSDT", "2025-09-01", [LIVE] * 3 + [DEAD] * 2)
        # a zero-volume bar whose prices move ends the run: nothing trails
        + series("MOVEUSDT", "2025-09-01", [LIVE] + [DEAD] * 4 + [(10.5, 10.6, 10.5, 10.5, 0.0)])
        # a contract that never traded
        + series("NEVERUSDT", "2025-09-01", [DEAD] * 3)
        # trading at one price is not a dead feed: it has volume
        + series("FLATUSDT", "2025-09-01", [LIVE] + [(10.5, 10.5, 10.5, 10.5, 3.0)] * 4)
    )


def test_dead_feed_tail_finds_trailing_zero_volume_constant_runs() -> None:
    dead = dead_feed_tail(dead_panel())

    assert list(dead.columns) == ["symbol", "first_dead_hour", "dead_bars"]
    assert [tuple(row) for row in dead.itertuples(index=False)] == [
        ("MKRUSDT", utc("2025-09-01 04:00"), 5),
        ("NEVERUSDT", utc("2025-09-01 00:00"), 3),
    ]
    assert dead["first_dead_hour"].dtype == pd.DatetimeTZDtype(unit="us", tz="UTC")
    loose = dead_feed_tail(dead_panel(), min_run=1)
    assert set(loose["symbol"]) == {"MKRUSDT", "NEVERUSDT", "SHORTUSDT"}
    with pytest.raises(ValueError):
        dead_feed_tail(dead_panel(), min_run=0)


def test_clip_drops_the_dead_tail_and_keeps_mid_life_zero_volume_bars() -> None:
    panel = dead_panel()
    clipped, report = clip(panel, {}, dead_feed_tail(panel))

    datasets.validate_frame("bars_1h", clipped)
    assert by_hour(clipped, "MKRUSDT").index.max() == utc("2025-09-01 03:00")
    assert len(by_hour(clipped, "MIDUSDT")) == 4  # flagged non-tradable later, never dropped
    assert len(by_hour(clipped, "SHORTUSDT")) == 5
    assert "NEVERUSDT" not in set(clipped["symbol"])
    assert list(report.columns) == [
        "symbol",
        "reason",
        "cut_at",
        "resume_at",
        "bars_dropped",
        "traded_bars_dropped",
    ]
    assert [tuple(row) for row in report.itertuples(index=False)] == [
        ("MKRUSDT", "dead_feed", utc("2025-09-01 04:00"), pd.NaT, 5, 0),
        ("NEVERUSDT", "dead_feed", utc("2025-09-01 00:00"), pd.NaT, 3, 0),
    ]


def test_clip_drops_bars_at_or_after_settlement() -> None:
    panel = frame_of(
        # trades until 08:59, settles at 09:00, then a dead feed
        series("SETUSDT", "2023-11-14 06:00", [LIVE] * 3 + [DEAD] * 3)
        # settles at 09:30: the 09:00 bar holds the last trades
        + series("HALFUSDT", "2023-11-14 06:00", [LIVE] * 4 + [DEAD] * 2)
        # settles at 03:00, an hour before its dead tail; the 03:00 bar still traded
        + series("MKRUSDT", "2025-09-01", [LIVE] * 4 + [DEAD] * 5)
        + series("BTCUSDT", "2023-11-14 06:00", [LIVE] * 6)
        + series("TIEUSDT", "2025-09-01", [LIVE] * 2 + [DEAD] * 3)
    )
    settlements = {
        "SETUSDT": utc("2023-11-14 09:00"),
        "HALFUSDT": pd.Timestamp("2023-11-14 09:30", tz="UTC"),
        "MKRUSDT": utc("2025-09-01 03:00"),
        "ABSENTUSDT": utc("2024-01-01"),
        "TIEUSDT": utc("2025-09-01 02:00"),  # the hour its dead tail starts
    }

    clipped, report = clip(panel, settlements, dead_feed_tail(panel))

    assert by_hour(clipped, "SETUSDT").index.max() == utc("2023-11-14 08:00")
    assert by_hour(clipped, "HALFUSDT").index.max() == utc("2023-11-14 09:00")
    assert by_hour(clipped, "MKRUSDT").index.max() == utc("2025-09-01 02:00")
    assert len(by_hour(clipped, "BTCUSDT")) == 6
    assert list(report.columns) == [
        "symbol",
        "reason",
        "cut_at",
        "resume_at",
        "bars_dropped",
        "traded_bars_dropped",
    ]
    rows = {row.symbol: row for row in report.itertuples()}
    assert set(rows) == {"ABSENTUSDT", "HALFUSDT", "MKRUSDT", "SETUSDT", "TIEUSDT"}
    assert (rows["SETUSDT"].reason, rows["SETUSDT"].bars_dropped) == ("settlement", 3)
    assert (rows["HALFUSDT"].reason, rows["HALFUSDT"].bars_dropped) == ("settlement", 2)
    assert (rows["TIEUSDT"].reason, rows["TIEUSDT"].bars_dropped) == ("settlement", 3)
    mkr = rows["MKRUSDT"]  # the settlement and the dead tail merge into one cut
    assert (mkr.reason, mkr.cut_at, mkr.bars_dropped) == ("settlement", utc("2025-09-01 03:00"), 6)
    assert mkr.traded_bars_dropped == 1  # within the settlement hour
    assert pd.isna(mkr.resume_at)
    assert rows["ABSENTUSDT"].bars_dropped == 0


def test_clip_keeps_a_relisted_contract_after_its_settlement_interval() -> None:
    """ICP settled, its feed went dead, and the ticker came back days later as a new contract: a
    bare settlement would drop the relisted contract too, so clip refuses it."""

    settled, relisted = utc("2022-09-20 02:00"), utc("2022-09-27 02:00")
    panel = frame_of(
        series("ICPUSDT", "2022-09-20 00:00", [LIVE] * 2 + [DEAD] * 3)
        + series("ICPUSDT", "2022-09-27 02:00", [LIVE] * 2)
    )

    with pytest.raises(ValueError, match="ICPUSDT"):
        clip(panel, {"ICPUSDT": settled}, dead_feed_tail(panel))
    clipped, report = clip(panel, {"ICPUSDT": [(settled, relisted)]}, dead_feed_tail(panel))

    assert list(by_hour(clipped, "ICPUSDT").index) == [
        utc("2022-09-20 00:00"),
        utc("2022-09-20 01:00"),
        relisted,
        relisted + HOUR,
    ]
    assert [tuple(row) for row in report.itertuples(index=False)] == [
        ("ICPUSDT", "settlement", settled, relisted, 3, 0)
    ]


def test_clip_refuses_a_settlement_followed_by_trading() -> None:
    panel = frame_of(series("SETUSDT", "2023-11-14 06:00", [LIVE] * 6))
    with pytest.raises(ValueError, match="SETUSDT"):  # 10:00 and 11:00 traded after 09:00
        clip(panel, {"SETUSDT": utc("2023-11-14 09:00")}, dead_feed_tail(panel))
    with pytest.raises(ValueError, match="SETUSDT"):  # an open-ended interval says the same
        clip(panel, {"SETUSDT": [(utc("2023-11-14 09:00"), None)]}, dead_feed_tail(panel))
    with pytest.raises(ValueError):  # an interval that ends before it starts
        clip(
            panel,
            {"SETUSDT": [(utc("2023-11-14 09:00"), utc("2023-11-14 08:00"))]},
            dead_feed_tail(panel),
        )


def test_clip_and_dead_feed_refuse_a_non_canonical_frame() -> None:
    panel = dead_panel().astype({"symbol": object})
    with pytest.raises(datasets.DatasetError):
        dead_feed_tail(panel)
    with pytest.raises(datasets.DatasetError):
        clip(panel, {}, dead_feed_tail(dead_panel()))


def test_bar_life_is_first_and_last_bar_per_symbol() -> None:
    life = bar_life(dead_panel())

    assert list(life.columns) == ["symbol", "first_bar", "last_real_bar"]
    first = life.set_index("symbol").loc["MKRUSDT"]
    assert (first["first_bar"], first["last_real_bar"]) == (
        utc("2025-09-01 00:00"),
        utc("2025-09-01 08:00"),
    )


# --- 8h aggregation ----------------------------------------------------------------------------


def market_frame(symbol: str, index: pd.DatetimeIndex) -> pd.DataFrame:
    frame = truth(symbol, index)
    frame["source"] = pd.array(["monthly"] * len(frame), dtype="str")
    return frame


def panel_of(*frames: pd.DataFrame) -> pd.DataFrame:
    frame = pd.concat(frames, ignore_index=True)
    frame = frame.sort_values(["symbol", "open_time"], ignore_index=True)
    return datasets.validate_frame("bars_1h", frame)


def test_aggregate_8h_on_sixteen_bars() -> None:
    index = hours("2022-03-01 00:00", "2022-03-01 15:00")
    bars = panel_of(market_frame("BTCUSDT", index))

    eight = aggregate_8h(bars)

    assert list(eight.columns) == [column for column, _ in BARS_8H_COLUMNS]
    assert list(eight["open_time"]) == [utc("2022-03-01 00:00"), utc("2022-03-01 08:00")]
    for bucket, part in ((0, bars.iloc[:8]), (1, bars.iloc[8:])):
        row = eight.iloc[bucket]
        assert row["symbol"] == "BTCUSDT"
        assert row["open"] == part["open"].iloc[0]
        assert row["close"] == part["close"].iloc[-1]
        assert row["high"] == part["high"].max()
        assert row["low"] == part["low"].min()
        assert row["trades"] == part["trades"].sum()
        for column in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            assert row[column] == pytest.approx(part[column].sum(), rel=1e-15)
    assert eight["trades"].dtype == np.int64
    assert eight["open_time"].dtype == pd.DatetimeTZDtype(unit="us", tz="UTC")
    assert eight["symbol"].dtype == "str"


def test_aggregate_8h_drops_incomplete_buckets() -> None:
    # BTC: 05:00 .. 20:00 -> [00,08) has 3 bars, [08,16) all 8, [16,24) has 5
    # ETH: 00:00 .. 15:00 without 10:00 -> only [00,08) is complete
    bars = panel_of(
        market_frame("BTCUSDT", hours("2022-03-01 05:00", "2022-03-01 20:00")),
        market_frame(
            "ETHUSDT",
            hours("2022-03-01 00:00", "2022-03-01 15:00").delete(10),
        ),
    )

    eight = aggregate_8h(bars)

    assert [(row.symbol, row.open_time) for row in eight.itertuples()] == [
        ("BTCUSDT", utc("2022-03-01 08:00")),
        ("ETHUSDT", utc("2022-03-01 00:00")),
    ]


def test_aggregate_8h_buckets_are_utc_00_08_16() -> None:
    bars = panel_of(market_frame("BTCUSDT", hours("2022-03-01 00:00", "2022-03-02 23:00")))
    eight = aggregate_8h(bars)

    assert sorted({stamp.hour for stamp in eight["open_time"]}) == [0, 8, 16]
    assert len(eight) == 6


def test_aggregate_8h_of_nothing_is_an_empty_canonical_frame() -> None:
    bars = panel_of(market_frame("BTCUSDT", hours("2022-03-01 00:00", "2022-03-01 03:00")))
    eight = aggregate_8h(bars)

    assert eight.empty
    assert list(eight.columns) == [column for column, _ in BARS_8H_COLUMNS]
    assert eight["trades"].dtype == np.int64


# --- the V6 8h oracle ---------------------------------------------------------------------------


def v6_style(eight: pd.DataFrame) -> pd.DataFrame:
    """``eight`` as V6's snapshot stores it: ns timestamps, ``trade_count``, ``close_time``."""

    frame = eight.rename(columns={"trades": "trade_count"}).copy()
    frame["open_time"] = frame["open_time"].dt.as_unit("ns")
    frame.insert(
        7, "close_time", frame["open_time"] + pd.Timedelta(hours=8) - pd.Timedelta(milliseconds=1)
    )
    frame["symbol"] = frame["symbol"].astype(object)
    return frame.sort_values(["open_time", "symbol"], ignore_index=True)


def two_symbol_eight() -> pd.DataFrame:
    bars = panel_of(
        market_frame("BTCUSDT", hours("2022-03-01", "2022-03-03 23:00")),
        market_frame("ETHUSDT", hours("2022-03-01", "2022-03-03 23:00")),
    )
    return aggregate_8h(bars)


def test_read_v6_bars_8h_normalises_the_snapshot(tmp_path: Path) -> None:
    ours = two_symbol_eight()
    v6_style(ours).to_parquet(tmp_path / "bars.parquet", index=False)

    back = read_v6_bars_8h(tmp_path)
    pd.testing.assert_frame_equal(back, ours)
    only_eth = read_v6_bars_8h(tmp_path / "bars.parquet", symbols={"ETHUSDT"})
    assert set(only_eth["symbol"]) == {"ETHUSDT"}
    none = read_v6_bars_8h(tmp_path, symbols=set())
    assert none.empty and list(none.columns) == list(ours.columns)
    pd.testing.assert_series_equal(none.dtypes, ours.dtypes)


def test_oracle_of_identical_frames_is_empty() -> None:
    ours = two_symbol_eight()
    oracle = oracle_compare(ours, ours.copy())

    assert oracle.empty
    assert list(oracle.columns[:4]) == ["symbol", "open_time", "issue", "fields"]


def test_the_oracle_flags_a_changed_close() -> None:
    ours = two_symbol_eight()
    v6 = ours.copy()
    v6.loc[4, "close"] = v6.loc[4, "close"] + 0.25

    oracle = oracle_compare(ours, v6)

    assert len(oracle) == 1
    row = oracle.iloc[0]
    assert (row["symbol"], row["open_time"]) == (ours.loc[4, "symbol"], ours.loc[4, "open_time"])
    assert (row["issue"], row["fields"]) == ("value", "close")
    assert row["close"] == ours.loc[4, "close"] and row["close_v6"] == v6.loc[4, "close"]


def test_the_oracle_holds_volumes_to_a_relative_tolerance_and_counts_exactly() -> None:
    ours = two_symbol_eight()
    v6 = ours.copy()
    v6.loc[0, "volume"] *= 1 + 1e-12  # float noise: equal
    v6.loc[1, "quote_volume"] *= 1 + 1e-6  # a real difference
    v6.loc[2, "trades"] += 1
    v6.loc[3, "open"] = np.nextafter(v6.loc[3, "open"], np.inf)  # OHLC is exact

    oracle = oracle_compare(ours, v6)

    assert [(row.open_time, row.fields) for row in oracle.itertuples()] == [
        (ours.loc[1, "open_time"], "quote_volume"),
        (ours.loc[2, "open_time"], "trades"),
        (ours.loc[3, "open_time"], "open"),
    ]
    assert len(oracle_compare(ours, v6, rel_tol=1e-5)) == 2


def test_the_oracle_reports_one_sided_rows_inside_the_common_window() -> None:
    ours = two_symbol_eight()
    v6 = ours.copy()
    dropped = v6.index[(v6["symbol"] == "ETHUSDT")][2]
    gone = (v6.loc[dropped, "symbol"], v6.loc[dropped, "open_time"])
    v6 = v6.drop(index=dropped)
    extra = v6.iloc[[0]].copy()
    extra["open_time"] = utc("2022-03-01 00:00") - pd.Timedelta(hours=8)  # before ours begins
    late = ours.iloc[[0]].copy()
    late["symbol"] = pd.array(["XRPUSDT"], dtype="str")  # a symbol only V6 holds
    v6 = pd.concat([extra, v6, late], ignore_index=True)
    v6 = v6.sort_values(["symbol", "open_time"], ignore_index=True)
    ours = ours[~((ours["symbol"] == "BTCUSDT") & (ours["open_time"] == utc("2022-03-02 08:00")))]
    ours = ours.reset_index(drop=True)

    oracle = oracle_compare(ours, v6)

    assert [(row.symbol, row.open_time, row.issue) for row in oracle.itertuples()] == [
        ("BTCUSDT", utc("2022-03-02 08:00"), "only_v6"),
        (gone[0], gone[1], "only_ours"),
    ]
    assert np.isnan(oracle.iloc[0]["close"]) and not np.isnan(oracle.iloc[0]["close_v6"])
    assert oracle.iloc[0]["fields"] == ""


def test_explain_oracle_sorts_each_difference_into_a_reason() -> None:
    btc = hours("2022-03-01 13:00", "2022-03-02 23:00")  # listed at 13:00: [08,16) is partial
    eth = hours("2022-03-01 00:00", "2022-03-02 23:00").delete([10, 11])  # a hole at 10:00-11:00
    bars = panel_of(market_frame("BTCUSDT", btc), market_frame("ETHUSDT", eth))
    ours = aggregate_8h(bars)
    # V6 = Binance's 8h klines: they cover partial windows too
    complete = panel_of(
        market_frame("BTCUSDT", btc),
        market_frame("ETHUSDT", hours("2022-03-01 00:00", "2022-03-02 23:00")),
    )
    v6 = _with_partial_buckets(complete)
    eth_hole_bucket = utc("2022-03-01 08:00")
    v6 = v6[~((v6["symbol"] == "ETHUSDT") & (v6["open_time"] == utc("2022-03-02 16:00")))]
    v6 = v6.reset_index(drop=True)
    # a V6 row whose volume no longer matches its own quote volume and price range
    bad_volume = v6.index[(v6["symbol"] == "BTCUSDT") & (v6["open_time"] == utc("2022-03-02"))]
    v6.loc[bad_volume, "volume"] *= 6.0
    # a V6 volume that differs yet stays consistent with its own price range: no excuse
    odd_volume = v6.index[
        (v6["symbol"] == "BTCUSDT") & (v6["open_time"] == utc("2022-03-02 08:00"))
    ]
    v6.loc[odd_volume, "volume"] *= 1.0001
    # a V6 row whose close differs
    bad_close = v6.index[(v6["symbol"] == "ETHUSDT") & (v6["open_time"] == utc("2022-03-01"))]
    v6.loc[bad_close, "close"] += 0.25
    # a V6 bucket where we hold no bar at all
    ghost = v6.iloc[[0]].copy()
    ghost["open_time"] = utc("2022-03-01 00:00")
    v6 = pd.concat([v6, ghost], ignore_index=True).sort_values(
        ["symbol", "open_time"], ignore_index=True
    )

    oracle = oracle_compare(ours, v6)
    explained = explain_oracle(oracle, bars, v6)

    reasons = {(row.symbol, row.open_time): row.reason for row in explained.itertuples()}
    assert reasons == {
        ("BTCUSDT", utc("2022-03-01 00:00")): "no_1h_bars",
        ("BTCUSDT", utc("2022-03-01 08:00")): "partial_bucket",
        ("BTCUSDT", utc("2022-03-02 00:00")): "v6_inconsistent",
        ("BTCUSDT", utc("2022-03-02 08:00")): "unexplained",
        ("ETHUSDT", utc("2022-03-01 00:00")): "unexplained",
        ("ETHUSDT", eth_hole_bucket): "partial_bucket_differs",
        ("ETHUSDT", utc("2022-03-02 16:00")): "missing_in_v6",
    }
    assert list(explained.columns) == [*oracle.columns, "reason"]
    assert EXPLAINED_REASONS == (
        "partial_bucket",
        "v6_inconsistent",
        "binance_8h_differs",
        "v6_differs_from_live",
    )


class FakeLive:
    """The proxy's klines as Binance serves them live: 8h rows from ``eight``, 1h rows from
    ``one`` (frames in the 8h/1h column layouts)."""

    SPANS = {"8h": pd.Timedelta(hours=8), "1h": HOUR}

    def __init__(
        self, eight: pd.DataFrame, one: pd.DataFrame, *, invalid: Iterable[str] = ()
    ) -> None:
        self.frames = {"8h": eight, "1h": one}
        self.invalid = set(invalid)
        self.calls: list[tuple[str, str, pd.Timestamp]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        symbol, interval = params["symbol"], params["interval"]
        first, last = int(params["startTime"]), int(params["endTime"])
        self.calls.append((symbol, interval, pd.Timestamp(first, unit="ms", tz="UTC")))
        if symbol in self.invalid:
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        frame = self.frames[interval]
        span_ms = int(self.SPANS[interval] / pd.Timedelta(milliseconds=1))
        rows = []
        for row in frame[frame["symbol"] == symbol].itertuples():
            ms = int(row.open_time.timestamp()) * 1000
            if first <= ms <= last:
                rows.append(
                    [
                        ms,
                        repr(row.open),
                        repr(row.high),
                        repr(row.low),
                        repr(row.close),
                        repr(row.volume),
                        ms + span_ms - 1,
                        repr(row.quote_volume),
                        int(row.trades),
                        repr(row.taker_buy_volume),
                        repr(row.taker_buy_quote_volume),
                        "0",
                    ]
                )
        return httpx.Response(200, json=rows)

    def client(self) -> ProxyClient:
        return ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)


def test_adjudicate_rest_settles_open_rows_against_live_klines() -> None:
    span = hours("2022-03-01", "2022-03-02 23:00")
    bars = panel_of(market_frame("BTCUSDT", span), market_frame("ETHUSDT", span))
    ours = aggregate_8h(bars)
    v6 = ours.copy()

    def at(symbol: str, when: str) -> int:
        return int(v6.index[(v6["symbol"] == symbol) & (v6["open_time"] == utc(when))][0])

    both_mirror, v6_stale, ours_off = (
        at("BTCUSDT", "2022-03-01 00:00"),
        at("BTCUSDT", "2022-03-01 08:00"),
        at("BTCUSDT", "2022-03-01 16:00"),
    )
    v6.loc[both_mirror, "volume"] *= 1.0001  # Binance's 8h kline disagrees with its 1h klines
    v6.loc[both_mirror, "trades"] += 5
    v6.loc[v6_stale, "close"] += 0.25  # V6 archived what Binance no longer serves
    v6.loc[ours_off, "trades"] += 1  # and here our 1h bars differ from the live ones
    v6.loc[at("ETHUSDT", "2022-03-01 00:00"), "close"] += 0.25  # fapi no longer lists ETH
    v6.loc[at("BTCUSDT", "2022-03-02 00:00"), "volume"] *= 6.0  # V6 contradicts itself
    ours_stale = at("BTCUSDT", "2022-03-02 08:00")
    v6.loc[ours_stale, "volume"] += 1.0  # Binance's live 1h and 8h agree; our archive differs
    explained = explain_oracle(oracle_compare(ours, v6), bars, v6)

    live_8h = pd.concat(
        [v6.loc[[both_mirror, ours_off, ours_stale]], ours.loc[[v6_stale]]], ignore_index=True
    )
    live_8h = live_8h.sort_values(["symbol", "open_time"], ignore_index=True)
    live_1h = bars.copy()
    first_of_ours_off = int(
        live_1h.index[
            (live_1h["symbol"] == "BTCUSDT") & (live_1h["open_time"] == utc("2022-03-01 16:00"))
        ][0]
    )
    live_1h.loc[first_of_ours_off, "volume"] += 1.0
    first_of_ours_stale = int(
        live_1h.index[
            (live_1h["symbol"] == "BTCUSDT") & (live_1h["open_time"] == utc("2022-03-02 08:00"))
        ][0]
    )
    live_1h.loc[first_of_ours_stale, "volume"] += 1.0
    live = FakeLive(live_8h, live_1h, invalid={"ETHUSDT"})

    settled = adjudicate_rest(explained, bars, live.client())

    reasons = {(row.symbol, row.open_time): row.reason for row in settled.itertuples()}
    assert reasons == {
        ("BTCUSDT", utc("2022-03-01 00:00")): "binance_8h_differs",
        ("BTCUSDT", utc("2022-03-01 08:00")): "v6_differs_from_live",
        ("BTCUSDT", utc("2022-03-01 16:00")): "unexplained",
        ("BTCUSDT", utc("2022-03-02 00:00")): "v6_inconsistent",
        ("BTCUSDT", utc("2022-03-02 08:00")): "ours_differs_from_live",
        ("ETHUSDT", utc("2022-03-01 00:00")): "unexplained",
    }
    assert "ours_differs_from_live" not in EXPLAINED_REASONS  # our data is the odd one out
    asked = {(symbol, when) for symbol, _, when in live.calls}
    assert ("BTCUSDT", utc("2022-03-02 00:00")) not in asked  # explained rows are not asked
    pd.testing.assert_frame_equal(settled.drop(columns="reason"), explained.drop(columns="reason"))


def _with_partial_buckets(bars: pd.DataFrame) -> pd.DataFrame:
    """Binance-style 8h klines: every bucket that holds a bar, complete or not."""

    frame = bars.assign(bucket=bars["open_time"].dt.floor("8h"))
    grouped = frame.groupby(["symbol", "bucket"], sort=True, observed=True)
    eight = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"),
        trades=("trades", "sum"),
        taker_buy_volume=("taker_buy_volume", "sum"),
        taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
    ).reset_index()
    eight = eight.rename(columns={"bucket": "open_time"})
    eight["symbol"] = eight["symbol"].astype("str")
    return eight[[column for column, _ in BARS_8H_COLUMNS]]


# --- the CLI ------------------------------------------------------------------------------------


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v9_build.py"
    spec = importlib.util.spec_from_file_location("top40v9_build_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    raw = tmp_path / "raw"
    trading = hours("2022-01-01", "2022-01-20 23:00")
    last_close = kline("MKRUSDT", trading[-1])[4]
    make_store(
        raw,
        {
            ArchiveKey(MONTHLY, "BTCUSDT", "2022-01"): month_hours("2022-01"),
            # MKR: trades until the 20th, then a dead feed to the month's end
            ArchiveKey(MONTHLY, "MKRUSDT", "2022-01"): [kline("MKRUSDT", h) for h in trading]
            + [dead_kline(h, last_close) for h in hours("2022-01-21", "2022-01-31 23:00")],
        },
    )
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["BTCUSDT", "MKRUSDT"]}))
    v6_dir = tmp_path / "v6"
    v6_dir.mkdir()
    bars, _ = build_bars_1h(
        ArchiveStore(raw),
        ["BTCUSDT", "MKRUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-02-01"),
        proxy=None,
    )
    v6_style(_with_partial_buckets(bars)).to_parquet(v6_dir / "bars.parquet", index=False)
    return raw, symbols, v6_dir


def run_cli(
    tmp_path: Path,
    raw: Path,
    symbols: Path,
    v6_dir: Path,
    *extra: str,
    proxy_factory: Callable[[], ProxyClient] | None = None,
    explained: Path | None = None,
    settlements: Path | None = None,
    prepare: Callable[[ModuleType], None] | None = None,
) -> int:
    cli = load_cli()
    assert "bars" in cli.COMMANDS
    if prepare is not None:
        prepare(cli)
    explained = explained or tmp_path / "oracle-explained.json"  # never the repository's list
    if proxy_factory is not None:
        cli.ProxyClient = proxy_factory  # the proxy the CLI would reach on 127.0.0.1:8000
    return cli.main(
        [
            "bars",
            "--root",
            str(raw),
            "--out",
            str(tmp_path / "canonical"),
            "--symbols-file",
            str(symbols),
            "--start",
            "2022-01-01",
            "--end",
            "2022-02-01",
            "--oracle",
            str(v6_dir),
            *(["--no-rest"] if proxy_factory is None else []),
            "--no-fetch-daily",
            *(["--settlements", str(settlements)] if settlements else ["--no-settlements"]),
            "--explained",
            str(explained),
            "--log",
            str(tmp_path / "build.log"),
            *extra,
        ]
    )


def test_cli_bars_writes_the_canonical_files_and_passes_the_oracle(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)

    assert run_cli(tmp_path, raw, symbols, v6_dir) == 0

    out = tmp_path / "canonical"
    bars = pd.read_parquet(out / "bars_1h.parquet")
    datasets.validate_frame("bars_1h", bars)
    assert set(bars["symbol"]) == {"BTCUSDT", "MKRUSDT"}
    assert by_hour(bars, "MKRUSDT").index.max() == utc("2022-01-20 23:00")  # dead tail clipped
    assert len(by_hour(bars, "BTCUSDT")) == len(month_hours("2022-01"))
    assert pd.read_parquet(out / "gaps.parquet").empty
    assert pd.read_parquet(out / "oracle.parquet").empty  # the unclipped bars match V6
    clipped = pd.read_parquet(out / "clip.parquet")
    assert [(row.symbol, row.reason, row.bars_dropped) for row in clipped.itertuples()] == [
        ("MKRUSDT", "dead_feed", 11 * 24)
    ]
    report = json.loads((out / "bars_report.json").read_text())
    assert report["rows"]["bars_1h"] == len(bars)
    assert report["oracle"]["rows"] == 0
    assert set(report["outputs"]) >= {"bars_1h.parquet", "gaps.parquet", "oracle.parquet"}


def test_cli_bars_stops_when_the_oracle_differs(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    v6 = pd.read_parquet(v6_dir / "bars.parquet")
    v6.loc[5, "close"] += 0.25
    v6.to_parquet(v6_dir / "bars.parquet", index=False)

    assert run_cli(tmp_path, raw, symbols, v6_dir) == 3

    # an oracle failure commits nothing (R-BARS-COMMIT); the log names the difference
    out = tmp_path / "canonical"
    assert not out.exists() or not [path for path in out.iterdir()]
    log = (tmp_path / "build.log").read_text()
    assert "NEW" in log and "MKRUSDT" in log and "NOT COMMITTED: exit 3" in log


def canonical_bytes(tmp_path: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in (tmp_path / "canonical").iterdir()}


def committed_then_planted(tmp_path: Path, row: int, delta: float) -> tuple[Path, Path, Path]:
    """A passing build committed to ``canonical``, then a difference planted in V6's bars."""

    raw, symbols, v6_dir = cli_inputs(tmp_path)
    assert run_cli(tmp_path, raw, symbols, v6_dir) == 0
    plant_close(v6_dir, row, delta)
    return raw, symbols, v6_dir


def test_life_dead_feed_and_clip_of_no_bars_are_empty() -> None:
    empty = dead_panel().iloc[0:0].reset_index(drop=True)

    life = bar_life(empty)
    assert life.empty and list(life.columns) == ["symbol", "first_bar", "last_real_bar"]
    assert dead_feed_tail(empty).empty
    clipped, report = clip(empty, {"BTCUSDT": utc("2024-01-01")}, dead_feed_tail(empty))
    assert clipped.empty
    assert [(row.symbol, row.bars_dropped) for row in report.itertuples()] == [("BTCUSDT", 0)]


def test_cli_bars_refuses_while_the_archives_are_being_written(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    lock = os.open(raw / MONTHLY / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run_cli(tmp_path, raw, symbols, v6_dir) == 2
    finally:
        os.close(lock)
    assert not (tmp_path / "canonical" / "bars_1h.parquet").exists()


def test_cli_bars_settles_the_oracle_against_live_klines(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    v6 = pd.read_parquet(v6_dir / "bars.parquet")
    row = int(
        v6.index[(v6["symbol"] == "BTCUSDT") & (v6["open_time"] == utc("2022-01-03 08:00"))][0]
    )
    v6.loc[row, "volume"] *= 1.0001  # Binance's 8h kline disagrees with its own 1h klines
    v6.loc[row, "trade_count"] += 5
    v6.to_parquet(v6_dir / "bars.parquet", index=False)
    bars, _ = build_bars_1h(
        ArchiveStore(raw),
        ["BTCUSDT", "MKRUSDT"],
        start=utc("2022-01-01"),
        end=utc("2022-02-01"),
        proxy=None,
    )
    live_8h = read_v6_bars_8h(v6_dir)
    live = FakeLive(live_8h, bars)

    assert run_cli(tmp_path, raw, symbols, v6_dir, proxy_factory=live.client) == 0

    oracle = pd.read_parquet(tmp_path / "canonical" / "oracle.parquet")
    assert list(oracle["reason"]) == ["binance_8h_differs"]
    report = json.loads((tmp_path / "canonical" / "bars_report.json").read_text())
    assert report["oracle"]["adjudicated_with_rest"] is True
    assert report["oracle"]["needs_note"] == 0


def test_adjudicate_rest_raises_on_a_rejection_other_than_an_unknown_symbol() -> None:
    span = hours("2022-03-01", "2022-03-01 23:00")
    bars = panel_of(market_frame("BTCUSDT", span))
    ours = aggregate_8h(bars)
    v6 = ours.copy()
    v6.loc[0, "trades"] += 1
    explained = explain_oracle(oracle_compare(ours, v6), bars, v6)

    def reject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": -1100, "msg": "Illegal characters found."})

    proxy = ProxyClient(transport=httpx.MockTransport(reject), pace_seconds=0)
    with pytest.raises(ProxyResponseError):
        adjudicate_rest(explained, bars, proxy)


def test_cli_reads_settlements_as_instants_or_intervals(tmp_path: Path) -> None:
    path = tmp_path / "settlements.json"
    path.write_text(
        json.dumps(
            {
                "MKRUSDT": "2025-09-08T09:00:00Z",
                "ICPUSDT": [["2022-09-20T02:00:00Z", "2022-09-27T02:00:00Z"]],
                "TLMUSDT": [["2023-03-30T00:00:00Z", None]],
            }
        )
    )

    settlements = load_cli().load_settlements(path)

    assert settlements == {
        "MKRUSDT": utc("2025-09-08 09:00"),
        "ICPUSDT": [(utc("2022-09-20 02:00"), utc("2022-09-27 02:00"))],
        "TLMUSDT": [(utc("2023-03-30 00:00"), None)],
    }


def test_cli_bars_reports_the_bars_around_each_unfilled_run(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    hole = hours("2022-01-10 05:00", "2022-01-10 07:00")
    make_store(
        raw, {ArchiveKey(MONTHLY, "ETHUSDT", "2022-01"): month_hours("2022-01").difference(hole)}
    )
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("ETHUSDT\n")

    assert run_cli(tmp_path, raw, symbols, tmp_path, "--no-oracle") == 0

    report = json.loads((tmp_path / "canonical" / "bars_report.json").read_text())
    assert report["oracle"] is None
    assert report["gaps"]["unfilled"] == [
        {
            "symbol": "ETHUSDT",
            "first_hour": "2022-01-10T05:00:00+00:00",
            "last_hour": "2022-01-10T07:00:00+00:00",
            "hours": 3,
            "before": {
                "open_time": "2022-01-10T04:00:00+00:00",
                "close": kline("ETHUSDT", utc("2022-01-10 04:00"))[4],
                "volume": kline("ETHUSDT", utc("2022-01-10 04:00"))[5],
            },
            "after": {
                "open_time": "2022-01-10T08:00:00+00:00",
                "close": kline("ETHUSDT", utc("2022-01-10 08:00"))[4],
                "volume": kline("ETHUSDT", utc("2022-01-10 08:00"))[5],
            },
        }
    ]


# --- the oracle allowlist (ruling R-ORACLE-ALLOWLIST) -------------------------------------------


def open_oracle() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """An explained oracle with rows that need a note, and one that does not.

    - ETH 03-01 08:00: V6's close and volume differ (a value row, ``unexplained``);
    - ETH 03-02 16:00: V6 lacks the bucket (``missing_in_v6``);
    - BTC 03-01 08:00: BTC listed at 13:00 (``partial_bucket``, explained by construction).
    """

    btc = hours("2022-03-01 13:00", "2022-03-02 23:00")
    eth = hours("2022-03-01 00:00", "2022-03-02 23:00")
    bars = panel_of(market_frame("BTCUSDT", btc), market_frame("ETHUSDT", eth))
    ours = aggregate_8h(bars)
    v6 = _with_partial_buckets(bars)
    changed = v6.index[(v6["symbol"] == "ETHUSDT") & (v6["open_time"] == utc("2022-03-01 08:00"))]
    v6.loc[changed, "close"] += 0.25
    v6.loc[changed, "volume"] *= 1.5
    v6 = v6[~((v6["symbol"] == "ETHUSDT") & (v6["open_time"] == utc("2022-03-02 16:00")))]
    v6 = v6.reset_index(drop=True)
    return explain_oracle(oracle_compare(ours, v6), bars, v6), bars, v6


def noted(entries: list[dict]) -> list[dict]:
    return [{**entry, "note": f"explained: {entry['field']}"} for entry in entries]


def test_oracle_entries_expand_the_rows_that_need_a_note() -> None:
    oracle, bars, _ = open_oracle()
    assert set(oracle["reason"]) == {"unexplained", "missing_in_v6", "partial_bucket"}

    entries = oracle_entries(oracle)

    assert [(e["symbol"], e["open_time"], e["field"], e["reason"]) for e in entries] == [
        ("ETHUSDT", "2022-03-01T08:00:00+00:00", "close", "unexplained"),
        ("ETHUSDT", "2022-03-01T08:00:00+00:00", "volume", "unexplained"),
        ("ETHUSDT", "2022-03-02T16:00:00+00:00", BUCKET_FIELD, "missing_in_v6"),
    ]
    close, volume, bucket = entries
    row = oracle[(oracle["symbol"] == "ETHUSDT") & (oracle["issue"] == "value")].iloc[0]
    assert (close["ours"], close["v6"]) == (row["close"], row["close_v6"])
    assert (volume["ours"], volume["v6"]) == (row["volume"], row["volume_v6"])
    assert bucket["v6"] is None
    ours_bucket = (
        aggregate_8h(bars)
        .set_index(["symbol", "open_time"])
        .loc[("ETHUSDT", utc("2022-03-02 16:00"))]
    )
    assert bucket["ours"] == {field: float(ours_bucket[field]) for field in bucket["ours"]}
    assert set(bucket["ours"]) == {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trades",
        "taker_buy_volume",
        "taker_buy_quote_volume",
    }
    assert all("note" not in entry for entry in entries)


def test_check_allowlist_accepts_listed_differences_with_notes() -> None:
    oracle, _, _ = open_oracle()

    check = check_allowlist(oracle, noted(oracle_entries(oracle)))

    assert check.passed
    assert len(check.accepted) == 3
    assert (check.new, check.changed, check.stale) == ((), (), ())


def test_check_allowlist_flags_new_changed_and_unnoted_differences() -> None:
    oracle, _, _ = open_oracle()
    close, volume, bucket = noted(oracle_entries(oracle))
    listed = [
        {**close, "v6": close["v6"] + 0.25},  # V6's value moved: changed
        # volume is not listed: new
        {**bucket, "note": " "},  # listed without a note: new
        {**close, "open_time": "2022-03-02T00:00:00+00:00"},  # no longer differs: stale
    ]

    check = check_allowlist(oracle, listed)

    assert not check.passed
    assert [(e["field"], e["open_time"]) for e in check.new] == [
        ("volume", "2022-03-01T08:00:00+00:00"),
        (BUCKET_FIELD, "2022-03-02T16:00:00+00:00"),
    ]
    assert [(found["field"], listed_["v6"] - found["v6"]) for found, listed_ in check.changed] == [
        ("close", 0.25)
    ]
    assert [e["open_time"] for e in check.stale] == ["2022-03-02T00:00:00+00:00"]
    reason_moved = check_allowlist(oracle, [{**close, "reason": "missing_in_v6"}, volume, bucket])
    assert [found["field"] for found, _ in reason_moved.changed] == ["close"]


def test_allowlist_file_round_trip_keeps_notes_only_for_unchanged_entries(tmp_path: Path) -> None:
    oracle, _, _ = open_oracle()
    close, volume, bucket = noted(oracle_entries(oracle))
    previous = [close, {**volume, "v6": volume["v6"] * 2}, {**bucket, "note": "kept"}]
    path = tmp_path / "oracle-explained.json"

    write_allowlist(path, oracle_entries(oracle), previous=previous)
    written = load_allowlist(path)

    assert [entry["note"] for entry in written] == [close["note"], "", "kept"]
    assert json.loads(path.read_text())["entries"] == written


def test_load_allowlist_normalises_times_and_refuses_bad_entries(tmp_path: Path) -> None:
    oracle, _, _ = open_oracle()
    close = noted(oracle_entries(oracle))[0]
    path = tmp_path / "oracle-explained.json"

    path.write_text(json.dumps({"entries": [{**close, "open_time": "2022-03-01T08:00:00Z"}]}))
    assert load_allowlist(path)[0]["open_time"] == "2022-03-01T08:00:00+00:00"
    for bad in (
        [close, close],  # the same difference twice
        [{**close, "field": "colour"}],
        [{**close, "reason": "because"}],
        [{key: value for key, value in close.items() if key != "note"}],
        [{**close, "ours": "1.0"}],
    ):
        path.write_text(json.dumps({"entries": bad}))
        with pytest.raises(ValueError):
            load_allowlist(path)


def test_clipped_rows_are_exactly_what_clip_removed() -> None:
    panel = dead_panel()
    gone = [(utc("2025-09-01 03:00"), utc("2025-09-01 04:00"))]  # FLAT trades on: an interval
    clipped, report = clip(panel, {"FLATUSDT": gone}, dead_feed_tail(panel))

    dropped = clipped_rows(panel, report)

    datasets.validate_frame("bars_1h", dropped)
    assert len(dropped) == int(report["bars_dropped"].sum()) == len(panel) - len(clipped)
    whole = pd.concat([clipped, dropped], ignore_index=True)
    whole = whole.sort_values(["symbol", "open_time"], ignore_index=True)
    pd.testing.assert_frame_equal(whole, panel)


def run_oracle_cli(tmp_path: Path, v6_dir: Path, *extra: str) -> int:
    return load_cli().main(
        [
            "oracle",
            "--canonical",
            str(tmp_path / "canonical"),
            "--oracle",
            str(v6_dir),
            "--no-rest",
            "--log",
            str(tmp_path / "oracle.log"),
            *extra,
        ]
    )


def plant_close(v6_dir: Path, row: int, delta: float) -> None:
    v6 = pd.read_parquet(v6_dir / "bars.parquet")
    v6.loc[row, "close"] += delta
    v6.to_parquet(v6_dir / "bars.parquet", index=False)


def test_cli_oracle_accepts_explained_differences_and_stops_on_changed_ones(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw, symbols, v6_dir = committed_then_planted(tmp_path, 5, 0.25)  # MKR 2022-01-01 16:00
    before = canonical_bytes(tmp_path)
    explained = tmp_path / "oracle-explained.json"
    assert run_cli(tmp_path, raw, symbols, v6_dir, explained=explained) == 3
    assert canonical_bytes(tmp_path) == before  # the failed build committed nothing

    # the organiser writes the list from the run; an entry counts once a human gives it a note
    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained), "--write-explained") == 3
    entries = load_allowlist(explained)
    assert [(e["symbol"], e["field"], e["note"]) for e in entries] == [("MKRUSDT", "close", "")]
    write_allowlist(explained, entries, previous=noted(entries))
    capsys.readouterr()

    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained)) == 0
    report = json.loads((tmp_path / "canonical" / "oracle_report.json").read_text())
    assert report["allowlist"]["accepted"] == 1 and report["needs_note"] == 0

    plant_close(v6_dir, 5, 0.25)  # the same difference, with another value
    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained)) == 3
    out = capsys.readouterr().out
    assert "CHANGED" in out and "MKRUSDT" in out and "2022-01-01T16:00:00+00:00" in out


def test_cli_oracle_stops_on_a_new_difference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw, symbols, v6_dir = committed_then_planted(tmp_path, 5, 0.25)
    explained = tmp_path / "oracle-explained.json"
    assert run_cli(tmp_path, raw, symbols, v6_dir, explained=explained) == 3
    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained), "--write-explained") == 3
    write_allowlist(explained, load_allowlist(explained), previous=noted(load_allowlist(explained)))
    capsys.readouterr()

    plant_close(v6_dir, 7, 0.5)  # MKR 2022-01-02 00:00: not in the list
    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained)) == 3
    out = capsys.readouterr().out
    assert "NEW" in out and "2022-01-02T00:00:00+00:00" in out


def test_cli_bars_exits_zero_once_its_differences_are_explained(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    plant_close(v6_dir, 5, 0.25)
    explained = tmp_path / "oracle-explained.json"
    assert run_cli(tmp_path, raw, symbols, v6_dir, explained=explained) == 3
    # nothing was committed, so the build itself lists the differences for their notes
    assert run_cli(tmp_path, raw, symbols, v6_dir, "--write-explained", explained=explained) == 3
    assert not (tmp_path / "canonical" / "bars_1h.parquet").exists()
    entries = load_allowlist(explained)
    assert [(e["symbol"], e["field"], e["note"]) for e in entries] == [("MKRUSDT", "close", "")]
    write_allowlist(explained, entries, previous=noted(entries))

    assert run_cli(tmp_path, raw, symbols, v6_dir, explained=explained) == 0
    report = json.loads((tmp_path / "canonical" / "bars_report.json").read_text())
    assert report["oracle"]["needs_note"] == 0
    assert report["oracle"]["allowlist"]["accepted"] == 1


def test_cli_bars_asks_again_for_a_recent_day_recorded_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "raw"
    store = make_store(raw, {ArchiveKey(MONTHLY, "LIVEUSDT", "2022-03"): month_hours("2022-03")})
    vision = FakeVision()
    recent = ArchiveKey(DAILY, "LIVEUSDT", "2022-04-01")
    # an earlier build, on the evening of 2022-04-01: the day was not published yet
    monkeypatch.setattr(archives, "_now", lambda: "2022-04-01T20:00:00.000000Z")
    store.fetch([recent], client_factory=vision.factory)
    monkeypatch.undo()
    assert store.status(recent) == "absent"
    vision.put(recent, [kline("LIVEUSDT", h) for h in day_hours("2022-04-01")])  # published since
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("LIVEUSDT\n")
    cli = load_cli()

    class Vision(ArchiveStore):  # the CLI's store, fetching from the fake archive host
        def fetch(self, keys, **options):  # type: ignore[no-untyped-def]
            return super().fetch(keys, client_factory=vision.factory, **options)

    cli.ArchiveStore = Vision

    status = cli.main(
        [
            "bars",
            "--root",
            str(raw),
            "--out",
            str(tmp_path / "canonical"),
            "--symbols-file",
            str(symbols),
            "--start",
            "2022-03-01",
            "--end",
            "2022-04-02",
            "--no-rest",
            "--no-oracle",
            "--no-settlements",
            "--explained",
            str(tmp_path / "oracle-explained.json"),
            "--log",
            str(tmp_path / "build.log"),
        ]
    )

    assert status == 0
    bars = by_hour(pd.read_parquet(tmp_path / "canonical" / "bars_1h.parquet"), "LIVEUSDT")
    assert set(bars.loc[day_hours("2022-04-01"), "source"]) == {"daily"}
    assert ArchiveStore(raw).status(recent) == "ok"


def test_cli_registry_keeps_every_task_subcommand() -> None:
    """Tasks 6-12 share scripts/top40v9_build.py: a commit from a stale copy of it would drop
    another task's subcommand (it happened once, to Task 7's lifecycle)."""

    commands = load_cli().COMMANDS

    assert {"bars", "oracle", "lifecycle", "funding"} <= set(commands)
    for name, (summary, add_arguments, handler) in commands.items():
        assert summary and callable(add_arguments) and callable(handler), name


# --- fix round 1: lives at the horizon, early ends, rebuild safety, relisted lives --------------


@pytest.mark.parametrize("hole_from", ["daily", "rest"])
def test_a_hole_at_the_end_of_the_latest_month_does_not_end_a_live_symbol(
    tmp_path: Path, hole_from: str
) -> None:
    """LIVE's latest monthly archive lacks its last three hours (the Feb-2022 shape, at the archive
    horizon). That must not end its life: the daily archives, then REST, decide."""

    hole = hours("2022-03-31 21:00", "2022-03-31 23:00")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "LIVEUSDT", "2022-02"): month_hours("2022-02"),
            ArchiveKey(MONTHLY, "LIVEUSDT", "2022-03"): month_hours("2022-03").difference(hole),
        },
    )
    vision = FakeVision()
    published = ["2022-04-01"] + (["2022-03-31"] if hole_from == "daily" else [])
    for day in published:
        vision.put(
            ArchiveKey(DAILY, "LIVEUSDT", day), [kline("LIVEUSDT", h) for h in day_hours(day)]
        )
    rest = FakeRest({"LIVEUSDT": hole.append(day_hours("2022-04-02"))})

    bars, report = build_bars_1h(
        store,
        ["LIVEUSDT"],
        start=utc("2022-02-01"),
        end=utc("2022-04-03"),
        proxy=rest.client(),
        fetch_daily=daily_fetcher(store, vision, []),
    )

    assert_market(bars, "LIVEUSDT", hours("2022-02-01", "2022-04-02 23:00"))
    live = by_hour(bars, "LIVEUSDT")["source"]
    assert set(live[hole]) == {hole_from}
    assert set(live[day_hours("2022-04-01")]) == {"daily"}
    assert set(live[day_hours("2022-04-02")]) == {"rest"}
    missing = report.missing.set_index("hour")["filled_from"]
    assert len(missing) == 3 + 24 + 24
    assert set(missing[hole]) == {hole_from}


def test_absent_days_are_asked_again_while_their_absence_is_recent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binance publishes a day's archive the day after. An absence recorded within three days of
    the archive's own day may only mean it was not out yet, so a later build (a week later, say)
    asks again, whatever its end. An absence recorded later than that is final."""

    hole = hours("2022-03-10 05:00", "2022-03-10 06:00")
    store = make_store(
        tmp_path / "raw",
        {
            ArchiveKey(MONTHLY, "LIVEUSDT", "2022-02"): month_hours("2022-02"),
            ArchiveKey(MONTHLY, "LIVEUSDT", "2022-03"): month_hours("2022-03").difference(hole),
        },
    )
    vision = FakeVision()  # nothing published yet
    calls: list[tuple[list[ArchiveKey], bool]] = []

    def build(end: str) -> pd.DataFrame:
        bars, _ = build_bars_1h(
            store,
            ["LIVEUSDT"],
            start=utc("2022-02-01"),
            end=utc(end),
            proxy=None,
            fetch_daily=daily_fetcher(store, vision, calls),
        )
        return bars

    def daily(*days: str) -> list[str]:
        return [f"klines_1h_daily/LIVEUSDT/{day}" for day in days]

    monkeypatch.setattr(archives, "_now", lambda: "2022-04-02T03:00:00.000000Z")
    build("2022-04-02 03:00")
    assert fetch_calls(calls) == [(daily("2022-03-10", "2022-04-01", "2022-04-02"), False)]

    # a week later Binance has published every one of them
    for day in ("2022-03-10", "2022-04-01", "2022-04-02"):
        vision.put(
            ArchiveKey(DAILY, "LIVEUSDT", day), [kline("LIVEUSDT", h) for h in day_hours(day)]
        )
    calls.clear()
    vision.requested.clear()
    monkeypatch.setattr(archives, "_now", lambda: "2022-04-09T03:00:00.000000Z")
    second = build("2022-04-09 00:00")

    later = [str(day.date()) for day in pd.date_range("2022-04-03", "2022-04-08")]
    assert fetch_calls(calls) == [
        (daily(*later), False),  # never asked before
        (daily("2022-04-01", "2022-04-02"), True),  # absent a day or so after the day: asked again
    ]
    assert not any("2022-03-10" in url for url in vision.requested)  # absent 23 days after: final
    live = by_hour(second, "LIVEUSDT")
    assert set(live.loc[hours("2022-04-01", "2022-04-02 23:00"), "source"]) == {"daily"}
    assert live.index.max() == utc("2022-04-02 23:00")
    assert not live.index.isin(hole).any()


def test_early_ends_names_a_symbol_that_stops_without_a_settlement_or_a_dead_feed() -> None:
    end = utc("2025-09-01 09:00")
    panel = frame_of(
        series("FULLUSDT", "2025-09-01", [LIVE] * 9)  # to the last hour
        + series("SETUSDT", "2025-09-01", [LIVE] * 3 + [DEAD] * 2)  # settled at 03:00
        + series("MKRUSDT", "2025-09-01", [LIVE] * 4 + [DEAD] * 5)  # a dead feed to the end
        + series("GONEUSDT", "2025-09-01", [LIVE] * 4)  # stops at 03:00: nothing explains it
        # a relisting gap explains a gap, not an end
        + series("RELUSDT", "2025-09-01", [LIVE] * 2 + [DEAD] * 2 + [LIVE] * 2)
    )
    clipped, report = clip(
        panel,
        {
            "SETUSDT": utc("2025-09-01 03:00"),
            "RELUSDT": [(utc("2025-09-01 02:00"), utc("2025-09-01 04:00"))],
        },
        dead_feed_tail(panel),
    )

    early = early_ends(clipped, report, end=end)

    assert list(early.columns) == ["symbol", "last_bar"]
    assert [(row.symbol, row.last_bar) for row in early.itertuples()] == [
        ("GONEUSDT", utc("2025-09-01 03:00")),
        ("RELUSDT", utc("2025-09-01 05:00")),
    ]


def test_cli_bars_exits_4_when_a_symbol_stops_without_a_reason(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    make_store(
        raw,
        {
            ArchiveKey(MONTHLY, "BTCUSDT", "2022-01"): month_hours("2022-01"),
            ArchiveKey(MONTHLY, "GONEUSDT", "2022-01"): hours("2022-01-01", "2022-01-15 10:00"),
        },
    )
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("BTCUSDT\nGONEUSDT\n")

    # the bootstrap pass (no settlements yet) commits, marked as such (R-BARS-COMMIT)
    assert run_cli(tmp_path, raw, symbols, tmp_path, "--no-oracle") == 4
    report = json.loads((tmp_path / "canonical" / "bars_report.json").read_text())
    assert report["status"] == "bootstrap"
    assert report["early_ends"] == [{"symbol": "GONEUSDT", "last_bar": "2022-01-15T10:00:00+00:00"}]
    bootstrap = canonical_bytes(tmp_path)

    # with settlements, an early end they leave unexplained commits nothing
    unrelated = tmp_path / "unrelated.json"
    unrelated.write_text(json.dumps({"BTCUSDT": "2022-02-01T00:00:00Z"}))
    assert run_cli(tmp_path, raw, symbols, tmp_path, "--no-oracle", settlements=unrelated) == 4
    assert canonical_bytes(tmp_path) == bootstrap
    assert "NOT COMMITTED: exit 4" in (tmp_path / "build.log").read_text()

    settlements = tmp_path / "settlements.json"
    settlements.write_text(json.dumps({"GONEUSDT": "2022-01-15T11:00:00Z"}))
    assert run_cli(tmp_path, raw, symbols, tmp_path, "--no-oracle", settlements=settlements) == 0
    report = json.loads((tmp_path / "canonical" / "bars_report.json").read_text())
    assert report["early_ends"] == []
    assert report["status"] == "ok"


def test_cli_bars_bootstrap_pass_commits_nothing_on_an_oracle_failure(tmp_path: Path) -> None:
    """An early end in the bootstrap pass does not let an oracle failure through: exit 3 stands
    and commits nothing (R-BARS-COMMIT)."""

    raw, symbols, v6_dir = cli_inputs(tmp_path)
    make_store(raw, {ArchiveKey(MONTHLY, "GONEUSDT", "2022-01"): hours("2022-01-01", "2022-01-15")})
    symbols.write_text(json.dumps({"symbols": ["BTCUSDT", "MKRUSDT", "GONEUSDT"]}))
    plant_close(v6_dir, 5, 0.25)

    assert run_cli(tmp_path, raw, symbols, v6_dir) == 3

    out = tmp_path / "canonical"
    assert not out.exists() or not [path for path in out.iterdir()]
    log = (tmp_path / "build.log").read_text()
    assert "EARLY END GONEUSDT" in log and "NOT COMMITTED: exit 3" in log


def test_bars_commits_only_a_pass_or_a_bootstrap_early_end() -> None:
    cli = load_cli()
    assert [cli.bars_commits(code, bootstrap=False) for code in (0, 3, 4)] == [True, False, False]
    assert [cli.bars_commits(code, bootstrap=True) for code in (0, 3, 4)] == [True, False, True]


def test_cli_bars_needs_its_settlements_or_an_explicit_refusal_of_them(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    out = tmp_path / "canonical"
    argv = [
        "bars",
        "--root",
        str(raw),
        "--out",
        str(out),
        "--symbols-file",
        str(symbols),
        "--start",
        "2022-01-01",
        "--end",
        "2022-02-01",
        "--oracle",
        str(v6_dir),
        "--no-rest",
        "--no-fetch-daily",
        "--explained",
        str(tmp_path / "oracle-explained.json"),
        "--log",
        str(tmp_path / "build.log"),
    ]

    assert load_cli().main(argv) == 2  # no <out>/settlements.json, and no --no-settlements
    assert not out.exists() or not any(out.iterdir())

    out.mkdir(exist_ok=True)
    (out / "settlements.json").write_text(json.dumps({"MKRUSDT": "2022-01-21T00:00:00Z"}))
    assert load_cli().main(argv) == 0  # read from <out>/settlements.json by default
    clipped = pd.read_parquet(out / "clip.parquet")
    assert [(row.symbol, row.reason, row.cut_at) for row in clipped.itertuples()] == [
        ("MKRUSDT", "settlement", utc("2022-01-21"))
    ]


def test_clip_refuses_trading_inside_a_settlement_interval() -> None:
    settled, relisted = utc("2022-09-20 02:00"), utc("2022-09-27 02:00")
    panel = frame_of(
        series("ICPUSDT", "2022-09-20 00:00", [LIVE] * 2 + [DEAD] * 3)
        + series("ICPUSDT", "2022-09-27 02:00", [LIVE] * 2)
    )

    with pytest.raises(ValueError, match="ICPUSDT"):  # the interval runs past the relisting
        clip(panel, {"ICPUSDT": [(settled, relisted + 2 * HOUR)]}, dead_feed_tail(panel))


def test_cli_bars_changes_nothing_when_the_oracle_raises(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    assert run_cli(tmp_path, raw, symbols, v6_dir) == 0
    out = tmp_path / "canonical"
    before = {path.name: path.read_bytes() for path in out.iterdir()}

    def crash(cli: ModuleType) -> None:
        def run_oracle(*args: object, **options: object) -> None:
            raise RuntimeError("the oracle crashed")

        cli.run_oracle = run_oracle

    with pytest.raises(RuntimeError, match="crashed"):
        run_cli(tmp_path, raw, symbols, v6_dir, "--end", "2022-01-31", prepare=crash)

    assert {path.name: path.read_bytes() for path in out.iterdir()} == before


def test_cli_oracle_names_stale_entries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw, symbols, v6_dir = committed_then_planted(tmp_path, 5, 0.25)
    explained = tmp_path / "oracle-explained.json"
    assert run_cli(tmp_path, raw, symbols, v6_dir, explained=explained) == 3
    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained), "--write-explained") == 3
    write_allowlist(explained, load_allowlist(explained), previous=noted(load_allowlist(explained)))
    plant_close(v6_dir, 5, -0.25)  # V6 is right again: the listed difference is gone
    capsys.readouterr()

    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(explained)) == 0
    out = capsys.readouterr().out
    stale = [line for line in out.splitlines() if "STALE" in line]
    assert len(stale) == 1
    assert "MKRUSDT" in stale[0] and "2022-01-01T16:00:00+00:00" in stale[0] and "close" in stale[0]


def test_cli_oracle_compares_earlier_lives_under_their_symbol(tmp_path: Path) -> None:
    raw, symbols, v6_dir = cli_inputs(tmp_path)
    assert run_cli(tmp_path, raw, symbols, v6_dir) == 0
    # Task 7's lives step names a part of BTC's bars as another life (R-RELISTED-LIVES)
    path = tmp_path / "canonical" / "bars_1h.parquet"
    bars = pd.read_parquet(path)
    earlier = (bars["symbol"] == "BTCUSDT") & (bars["open_time"] < utc("2022-01-16"))
    bars.loc[earlier, "symbol"] = "BTCUSDT@20220101"
    bars = bars.sort_values(["symbol", "open_time"], ignore_index=True)
    datasets.validate_frame("bars_1h", bars).to_parquet(path, index=False)

    assert run_oracle_cli(tmp_path, v6_dir, "--explained", str(tmp_path / "x.json")) == 0


def test_cli_bars_clips_the_same_before_and_after_lives(tmp_path: Path) -> None:
    """Task 7's `lives` step rewrites settlements.json with an entry per earlier life
    (R-RELISTED-LIVES). The bars build reads it through lifecycle.plain_settlements, so the
    post-`lives` file must clip exactly as the pre-`lives` one: no empty rows for life names."""

    raw, symbols, v6_dir = cli_inputs(tmp_path)
    before = {"MKRUSDT": [(utc("2022-01-20 23:00"), utc("2022-01-25 00:00"))]}
    after = lifecycle.life_settlements(before)
    assert len(after) > len(before)  # the earlier life has its own entry now
    outputs = {}
    for name, settlements in (("before", before), ("after", after)):
        path = tmp_path / f"settlements-{name}.json"
        path.write_text(json.dumps(lifecycle.settlements_json(settlements)))
        out = tmp_path / name
        assert run_cli(out, raw, symbols, v6_dir, settlements=path) == 0
        outputs[name] = {
            table: pd.read_parquet(out / "canonical" / f"{table}.parquet")
            for table in ("clip", "bars_1h", "clip_dropped_1h")
        }

    for table in ("clip", "bars_1h", "clip_dropped_1h"):
        pd.testing.assert_frame_equal(outputs["after"][table], outputs["before"][table])
    clipped = outputs["after"]["clip"]
    assert [(row.symbol, row.reason, row.cut_at) for row in clipped.itertuples()] == [
        ("MKRUSDT", "settlement", utc("2022-01-20 23:00"))  # merged with MKR's dead tail
    ]
