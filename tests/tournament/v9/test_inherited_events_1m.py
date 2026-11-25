"""Task 11: 1-minute event windows around delisting notices, and the delisting exit quote.

Everything is synthetic. Exit quotes are read off small hand-made minute frames. The builds read
one deterministic 1m market (``kline``) that both sources serve: daily 1m archives through a mocked
data.binance.vision (the real ``ArchiveStore.fetch`` verifies their checksums), and REST klines
through the real ``ProxyClient`` over a mocked proxy. The build's report says which source each
window's minutes came from.
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import importlib.util
import io
import json
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import datasets, events_1m
from crypto_trade.tournament.v9.acquire.archives import (
    MAX_CONCURRENCY,
    USER_AGENT,
    ArchiveKey,
    ArchiveStore,
    archive_url,
    checksum_url,
)
from crypto_trade.tournament.v9.acquire.proxy import (
    MAX_ATTEMPTS,
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
)
from crypto_trade.tournament.v9.events_1m import (
    RECENT_WEEKS,
    ExitQuote,
    SourceUnavailableError,
    build_events_1m,
    event_windows,
    events_command,
    exit_quote,
    exits_frame,
)
from crypto_trade.tournament.v9.lifecycle import (
    Notice,
    canonical_notices,
    exit_time,
    life_ticker,
    split_lives,
)
from crypto_trade.tournament.v9.snapshot import _fills, validate_table

REPO = Path(__file__).resolve().parents[3]
KIND = "klines_1m_daily"
OUTPUTS = ("klines_1m_events.parquet", "exits.parquet", "events_1m_report.json")
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
COLUMNS = [column for column, _ in datasets.SPECS["klines_1m_events"].columns]


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def notice(notice_id: str, symbol: str, announced: str) -> Notice:
    at = utc(announced)
    return Notice(
        notice_id=notice_id,
        symbol=symbol,
        kind="delist",
        announced_at=at,
        settlement_at=(at + 3 * DAY).as_unit("us"),
        source="cms",
        title=f"Binance Futures Will Delist USDS-M {symbol} Perpetual Contract",
        url=f"https://www.binance.com/en/support/announcement/{notice_id}",
        raw_sha256="0" * 64,
    )


def membership(weeks: Mapping[str, Iterable[str]]) -> pd.DataFrame:
    """A canonical membership frame: each Monday's members, ranked in the order given."""

    rows = [
        (utc(week), symbol, rank)
        for week, symbols in sorted(weeks.items())
        for rank, symbol in enumerate(symbols, start=1)
    ]
    frame = pd.DataFrame(
        {
            "week": pd.Series([row[0] for row in rows], dtype=datasets.TIMESTAMP),
            "symbol": pd.Series([row[1] for row in rows], dtype="str"),
            "rank": np.asarray([row[2] for row in rows], dtype=np.int64),
            "median_quote_volume": np.asarray([1e9 / row[2] for row in rows], dtype=np.float64),
        }
    )
    return datasets.validate_frame("membership", frame)


# --- hand-made minute frames (exit quotes) --------------------------------------------------------


def bars(
    notice_id: str,
    symbol: str,
    first: str,
    count: int,
    *,
    zero: Iterable[str] = (),
    missing: Iterable[str] = (),
    base: float = 100.0,
) -> pd.DataFrame:
    """``count`` minutes from ``first``: the minute ``i`` opens at ``base + i``. The ``zero``
    minutes never traded and the ``missing`` minutes have no bar at all."""

    times = pd.date_range(utc(first), periods=count, freq="min", unit="us")
    untraded = {utc(text) for text in zero}
    absent = {utc(text) for text in missing}
    kept = [(i, t) for i, t in enumerate(times) if t not in absent]
    opens = np.asarray([base + i for i, _ in kept], dtype=np.float64)
    trades = np.asarray([0 if t in untraded else 7 for _, t in kept], dtype=np.int64)
    return pd.DataFrame(
        {
            "notice_id": pd.Series([notice_id] * len(kept), dtype="str"),
            "open_time": pd.Series([t for _, t in kept], dtype=datasets.TIMESTAMP),
            "symbol": pd.Series([symbol] * len(kept), dtype="str"),
            "open": opens,
            "high": opens + 0.5,
            "low": opens - 0.5,
            "close": opens + 0.25,
            "volume": np.where(trades > 0, 12.0, 0.0),
            "trades": trades,
        }
    )


def canonical(*parts: pd.DataFrame) -> pd.DataFrame:
    """The parts as one canonical ``klines_1m_events`` frame (no parts: an empty one)."""

    frame = pd.concat([bars("x", "XUSDT", "2024-01-01", 0), *parts], ignore_index=True)
    frame = frame.sort_values(["notice_id", "symbol", "open_time"], ignore_index=True)
    return datasets.validate_frame("klines_1m_events", frame)


def open_at(frame: pd.DataFrame, notice_id: str, symbol: str, minute: str) -> float:
    row = (
        (frame["notice_id"] == notice_id)
        & (frame["symbol"] == symbol)
        & (frame["open_time"] == utc(minute))
    )
    assert int(row.sum()) == 1
    return float(frame.loc[row, "open"].iloc[0])


# --- one synthetic 1m market (builds) -------------------------------------------------------------


def kline(ticker: str, minute: pd.Timestamp, *, micro: bool = False) -> list:
    """The Binance 1m kline every source serves for ``ticker`` at ``minute``; ``micro`` stamps
    it in microseconds, as Binance's archives do from 2025. Values are short decimals, as
    Binance's are, so the archive reader and REST parse them to the same floats."""

    seconds = int(minute.timestamp())
    step = seconds // 60
    base = round(1.0 + (zlib.crc32(ticker.encode()) % 1000) / 100 + (step % 1009) / 10_000, 4)
    volume = 5.0 + step % 17
    quote = round(volume * base, 5)
    scale = 1_000_000 if micro else 1_000
    return [
        seconds * scale,
        base,
        round(base + 0.001, 4),
        round(base - 0.001, 4),
        round(base + 0.0005, 5),
        volume,
        seconds * scale + 60 * scale - 1,
        quote,
        1 + step % 9,
        volume / 2,
        round(quote / 2, 6),
        0,
    ]


def day_minutes(day: str) -> pd.DatetimeIndex:
    return pd.date_range(utc(day), periods=1440, freq="min", unit="us")


def truth(notice_id: str, symbol: str, ticker: str, start: str, end: str) -> pd.DataFrame:
    """The canonical rows of a window over ``[start, end)`` of ``ticker``'s market."""

    times = pd.date_range(utc(start), utc(end), freq="min", unit="us", inclusive="left")
    rows = [kline(ticker, minute) for minute in times]
    return pd.DataFrame(
        {
            "notice_id": pd.Series([notice_id] * len(rows), dtype="str"),
            "open_time": pd.Series(times, dtype=datasets.TIMESTAMP),
            "symbol": pd.Series([symbol] * len(rows), dtype="str"),
            "open": np.asarray([row[1] for row in rows], dtype=np.float64),
            "high": np.asarray([row[2] for row in rows], dtype=np.float64),
            "low": np.asarray([row[3] for row in rows], dtype=np.float64),
            "close": np.asarray([row[4] for row in rows], dtype=np.float64),
            "volume": np.asarray([row[5] for row in rows], dtype=np.float64),
            "trades": np.asarray([row[8] for row in rows], dtype=np.int64),
        }
    )


def window_rows(frame: pd.DataFrame, notice_id: str, symbol: str) -> pd.DataFrame:
    own = (frame["notice_id"] == notice_id) & (frame["symbol"] == symbol)
    return frame[own].reset_index(drop=True)


def assert_window(
    frame: pd.DataFrame, notice_id: str, symbol: str, ticker: str, start: str, end: str
) -> None:
    pd.testing.assert_frame_equal(
        window_rows(frame, notice_id, symbol),
        truth(notice_id, symbol, ticker, start, end),
        check_exact=True,
    )


def zip_rows(key: ArchiveKey, rows: list[list]) -> bytes:
    text = "\n".join(",".join(repr(value) for value in row) for row in rows) + "\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        name = key.filename.removesuffix(".zip") + ".csv"
        archive.writestr(zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


class FakeVision:
    """data.binance.vision in memory: archive and sidecar bytes by URL; anything else is 404."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.requested: list[str] = []
        self.agents: set[str | None] = set()

    def put_day(
        self, ticker: str, day: str, *, rows: list[list] | None = None, micro: bool = False
    ) -> None:
        key = ArchiveKey(KIND, ticker, day)
        if rows is None:
            rows = [kline(ticker, minute, micro=micro) for minute in day_minutes(day)]
        payload = zip_rows(key, rows)
        self.objects[archive_url(key)] = payload
        digest = hashlib.sha256(payload).hexdigest()
        self.objects[checksum_url(key)] = f"{digest}  {key.filename}\n".encode()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        self.agents.add(request.headers.get("User-Agent"))
        body = self.objects.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


class FlakyVision(FakeVision):
    """A ``FakeVision`` that holds every archive put in it, but answers 503 for the ``broken``
    URLs: the store's download fails (status ``failed``), it is not a confirmed 404."""

    def __init__(self, broken: Iterable[str]) -> None:
        super().__init__()
        self.broken = set(broken)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) in self.broken:
            self.requested.append(str(request.url))
            return httpx.Response(503)
        return super().handler(request)


class FakeRest:
    """The local proxy's ``/fapi/v1/klines``: every minute of the listed days of each ticker, up to
    its ``until`` minute if it has one (a contract that stopped trading); an ``invalid`` ticker
    answers -1121, as fapi does for a delisted contract."""

    def __init__(
        self,
        served: Mapping[str, Iterable[str]] | None = None,
        *,
        invalid: Iterable[str] = (),
        until: Mapping[str, pd.Timestamp] | None = None,
    ) -> None:
        self.served = {ticker: sorted(days) for ticker, days in (served or {}).items()}
        self.invalid = set(invalid)
        self.until = dict(until or {})
        self.calls: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/fapi/v1/klines"
        params = request.url.params
        symbol = params["symbol"]
        first, last, limit = int(params["startTime"]), int(params["endTime"]), int(params["limit"])
        assert params["interval"] == "1m" and limit <= 1000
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
        stop = self.until.get(symbol)
        for day in self.served.get(symbol, []):
            for minute in day_minutes(day):
                row = kline(symbol, minute)
                if first <= row[0] <= last and (stop is None or minute < stop):
                    rows.append([value if isinstance(value, int) else repr(value) for value in row])
        return httpx.Response(200, json=rows[:limit])

    def client(self, *, now: pd.Timestamp | None = None) -> ProxyClient:
        """A client over this fake; with ``now``, its clock (the closed-bar cut) reads ``now``."""

        client = ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)
        if now is not None:
            client._wall_now = lambda: now  # the client's own test seam
        return client

    def windows(self) -> list[tuple[str, pd.Timestamp, pd.Timestamp]]:
        """The calls merged per ticker into the ranges asked (pages of one range joined)."""

        merged: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
        for symbol, first, last in self.calls:
            if merged and merged[-1][0] == symbol and merged[-1][2] == last:
                continue  # the next page of the same range
            merged.append((symbol, first, last))
        return merged


class StuckProxy:
    """A local proxy that gives every request the same answer, and counts the requests."""

    def __init__(self, status: int, body: Mapping[str, Any]) -> None:
        self.status, self.body, self.calls = status, dict(body), 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(self.status, json=self.body)

    def client(self) -> ProxyClient:
        client = ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)
        client._sleep = lambda seconds: None  # the client's back-off, without the waiting
        return client


class RecordingStore(ArchiveStore):
    """An ``ArchiveStore`` that records how each fetch was asked for."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, backoff_seconds=0)
        self.fetches: list[tuple[list[str], dict[str, Any]]] = []

    def fetch(self, keys: Iterable[ArchiveKey], **options: Any):  # type: ignore[override]
        assert options.get("client_factory") is not None, "a test never reaches the network"
        keys = list(keys)
        self.fetches.append((sorted(map(str, keys)), dict(options)))
        return super().fetch(keys, **options)


def store_at(tmp_path: Path) -> RecordingStore:
    return RecordingStore(tmp_path / "raw")


def entry(report: Mapping[str, Any], notice_id: str, symbol: str) -> dict[str, Any]:
    found = [
        item
        for item in report["provenance"]
        if item["notice_id"] == notice_id and item["symbol"] == symbol
    ]
    assert len(found) == 1
    return found[0]


# --- the exit quote (brief Step 1) ----------------------------------------------------------------


def test_exit_fills_at_the_open_of_the_first_minute_at_or_after_exit_time() -> None:
    """Announced 10:26:13: the exit order goes in at 10:31:13, so the 10:31 minute was already
    running; the exit fills at the 10:32 open."""

    n = notice("n1", "XRPUSDT", "2024-03-13 10:26:13")
    frame = canonical(bars("n1", "XRPUSDT", "2024-03-13 10:00", 60))

    quote = exit_quote(n, frame)

    assert quote == ExitQuote(
        notice_id="n1",
        symbol="XRPUSDT",
        exit_time=utc("2024-03-13 10:31:13"),
        price=open_at(frame, "n1", "XRPUSDT", "2024-03-13 10:32"),
    )
    assert quote.exit_time == exit_time(n)
    assert quote.price != open_at(frame, "n1", "XRPUSDT", "2024-03-13 10:31")


def test_a_minute_without_trades_is_not_a_fill() -> None:
    n = notice("n1", "XRPUSDT", "2024-03-13 10:26:13")
    frame = canonical(bars("n1", "XRPUSDT", "2024-03-13 10:00", 60, zero=["2024-03-13 10:32"]))

    assert exit_quote(n, frame).price == open_at(frame, "n1", "XRPUSDT", "2024-03-13 10:33")


@pytest.mark.parametrize(
    "parts",
    [
        pytest.param((), id="no-minutes"),
        pytest.param((bars("n1", "XRPUSDT", "2024-03-13 10:00", 32),), id="all-before-exit"),
        pytest.param(
            (
                bars(
                    "n1",
                    "XRPUSDT",
                    "2024-03-13 10:00",
                    60,
                    zero=[f"2024-03-13 10:{minute:02d}" for minute in range(32, 60)],
                ),
            ),
            id="none-traded-after-exit",
        ),
        pytest.param(
            (
                bars("n2", "XRPUSDT", "2024-03-13 10:00", 60),
                bars("n1", "AKROUSDT", "2024-03-13 10:00", 60),
            ),
            id="other-windows-only",
        ),
    ],
)
def test_no_traded_minute_at_or_after_the_exit_gives_no_price(
    parts: tuple[pd.DataFrame, ...],
) -> None:
    n = notice("n1", "XRPUSDT", "2024-03-13 10:26:13")

    quote = exit_quote(n, canonical(*parts))

    assert quote == ExitQuote("n1", "XRPUSDT", utc("2024-03-13 10:31:13"), None)


def test_exit_quote_agrees_with_the_generation_fill_rule() -> None:
    """``snapshot._fills`` finds the fills when a generation is built; ``exit_quote`` is the public
    rule. On every shape below they name the same minute, so the two cannot drift apart."""

    notices = [
        notice("p1", "XRPUSDT", "2024-03-13 10:26:13"),  # inside a minute: the 10:32 open
        notice("p2", "XRPUSDT", "2024-03-13 09:15:00"),  # on a boundary: the 09:20 minute itself
        notice("p3", "AKROUSDT", "2024-03-13 14:00:30"),  # 14:06 and 14:07 untraded: 14:08
        notice("p4", "AKROUSDT", "2024-03-13 11:55:00"),  # no 12:00 bar at all: 12:01
        notice("p5", "LUNAUSDT", "2024-03-13 15:50:00"),  # nothing traded from 15:55: no price
        notice("p6", "OMGUSDT", "2024-03-13 16:55:00"),  # 17:00 untraded, 17:01 missing: 17:02
        notice("p6", "XRPUSDT", "2024-03-13 16:55:00"),  # same notice, its own minutes: 17:00
        notice("p7", "XRPUSDT", "2024-03-13 08:00:00"),  # no window: no price
    ]
    frame = canonical(
        bars("p1", "XRPUSDT", "2024-03-13 10:00", 60, base=100.0),
        bars("p2", "XRPUSDT", "2024-03-13 09:00", 60, base=200.0),
        bars(
            "p3",
            "AKROUSDT",
            "2024-03-13 14:00",
            60,
            zero=["2024-03-13 14:06", "2024-03-13 14:07"],
            base=300.0,
        ),
        bars("p4", "AKROUSDT", "2024-03-13 11:00", 120, missing=["2024-03-13 12:00"], base=400.0),
        bars(
            "p5",
            "LUNAUSDT",
            "2024-03-13 15:00",
            60,
            zero=[f"2024-03-13 15:{minute}" for minute in range(55, 60)],
            base=500.0,
        ),
        bars(
            "p6",
            "OMGUSDT",
            "2024-03-13 16:00",
            120,
            zero=["2024-03-13 17:00"],
            missing=["2024-03-13 17:01"],
            base=600.0,
        ),
        bars("p6", "XRPUSDT", "2024-03-13 16:00", 120, base=700.0),
    )
    expected = {
        ("p1", "XRPUSDT"): "2024-03-13 10:32",
        ("p2", "XRPUSDT"): "2024-03-13 09:20",
        ("p3", "AKROUSDT"): "2024-03-13 14:08",
        ("p4", "AKROUSDT"): "2024-03-13 12:01",
        ("p5", "LUNAUSDT"): None,
        ("p6", "OMGUSDT"): "2024-03-13 17:02",
        ("p6", "XRPUSDT"): "2024-03-13 17:00",
        ("p7", "XRPUSDT"): None,
    }
    ordered = sorted(notices, key=lambda n: (n.notice_id, n.symbol))
    exits = pd.DataFrame(
        {
            "notice_id": pd.Series([n.notice_id for n in ordered], dtype="str"),
            "symbol": pd.Series([n.symbol for n in ordered], dtype="str"),
            "exit_time": pd.Series([exit_time(n) for n in ordered], dtype=datasets.TIMESTAMP),
            "price": np.full(len(ordered), np.nan),
        }
    )

    fills = _fills(exits, frame)

    for row, n in enumerate(ordered):
        quote = exit_quote(n, frame)
        assert quote.exit_time == exits["exit_time"].iat[row]
        minute = expected[(n.notice_id, n.symbol)]
        if minute is None:
            assert fills[row] == -1 and quote.price is None, n
        else:
            assert frame["open_time"].iat[fills[row]] == utc(minute), n
            assert quote.price == frame["open"].iat[fills[row]], n
            assert quote.price == open_at(frame, n.notice_id, n.symbol, minute), n


def test_exit_quotes_make_the_canonical_exits_table() -> None:
    notices = [
        notice("q2", "XRPUSDT", "2024-03-13 10:26:13"),
        notice("q1", "XRPUSDT", "2024-03-13 10:26:13"),
        notice("q1", "AKROUSDT", "2024-03-13 10:26:13"),
    ]
    frame = canonical(
        bars("q1", "AKROUSDT", "2024-03-13 10:00", 60, base=10.0),
        bars("q1", "XRPUSDT", "2024-03-13 10:00", 60, base=20.0),
    )

    exits = exits_frame((exit_quote(n, frame) for n in notices), notices=notices)

    assert validate_table("exits", exits) is exits
    assert list(zip(exits["notice_id"], exits["symbol"], strict=True)) == [
        ("q1", "AKROUSDT"),
        ("q1", "XRPUSDT"),
        ("q2", "XRPUSDT"),
    ]
    assert list(exits["exit_time"]) == [utc("2024-03-13 10:31:13")] * 3
    assert exits["price"].iat[0] == open_at(frame, "q1", "AKROUSDT", "2024-03-13 10:32")
    assert exits["price"].iat[1] == open_at(frame, "q1", "XRPUSDT", "2024-03-13 10:32")
    assert np.isnan(exits["price"].iat[2])  # q2 has no minutes
    # the generation's own cross-check: every price is the open of the fill that _fills finds
    fills = _fills(exits, frame)
    assert list(fills[:2] >= 0) == [True, True] and fills[2] == -1
    assert list(exits["price"].iloc[:2]) == list(frame["open"].iloc[fills[:2]])
    empty = exits_frame([], notices=[])
    assert validate_table("exits", empty) is empty and empty.empty


def test_the_exits_table_takes_only_quotes_built_by_the_exit_rule() -> None:
    """The generation's cross-check only asks that an exit is not before its notice. So the table
    itself refuses a quote whose exit time is not ``lifecycle.exit_time`` of its notice, and a
    quote without a notice."""

    n = notice("q1", "XRPUSDT", "2024-03-13 10:26:13")
    at = exit_time(n)
    good = ExitQuote("q1", "XRPUSDT", at, 1.25)
    assert exits_frame([good], notices=[n])["exit_time"].iat[0] == at
    for wrong in (
        at + pd.Timedelta(microseconds=1),
        n.announced_at,  # the announcement, without the latency
        at.floor("min"),
        at.tz_localize(None),
    ):
        with pytest.raises(ValueError, match="lifecycle.exit_time"):
            exits_frame([ExitQuote("q1", "XRPUSDT", wrong, 1.25)], notices=[n])
    for pair in (("q2", "XRPUSDT"), ("q1", "AKROUSDT")):  # each half of the key must match
        with pytest.raises(ValueError, match="no notice"):
            exits_frame([ExitQuote(*pair, at, 1.25)], notices=[n])
    revised = notice("q1", "XRPUSDT", "2024-03-13 11:00:00")  # which exit time would hold?
    with pytest.raises(ValueError, match="twice"):
        exits_frame([good], notices=[n, revised])
    # re-review probe N1: an equal copy of the same notice is the same notice, not a conflict
    twin = dataclasses.replace(n)
    assert twin == n and twin is not n
    assert len(exits_frame([good], notices=[n, twin])) == 1


# --- windows (brief Step 1: window selection by recent membership) --------------------------------


def test_windows_cover_the_symbols_held_in_the_recent_weeks() -> None:
    """Announced on Wednesday 2024-03-13 at 10:26:13. The Monday at or before it is 2024-03-11, so
    the five recent Mondays run back to 2024-02-12. Each window starts at the 10:00 floor hour and
    lasts a day."""

    weeks = {
        "2024-02-05": ["OLDUSDT"],  # the sixth Monday back: too old
        "2024-02-12": ["EDGEUSDT"],  # the fifth Monday back: recent
        "2024-03-04": ["XRPUSDT"],
        "2024-03-11": ["NOWUSDT", "XRPUSDT"],
        "2024-03-18": ["NEXTUSDT"],  # after the notice
    }
    symbols = ("OLDUSDT", "EDGEUSDT", "XRPUSDT", "NOWUSDT", "NEXTUSDT", "NEVERUSDT")
    notices = [notice("n1", symbol, "2024-03-13 10:26:13") for symbol in symbols]
    start = utc("2024-03-13 10:00")

    windows = event_windows(notices, membership(weeks))

    assert windows == [
        ("n1", "EDGEUSDT", start, start + 24 * HOUR),
        ("n1", "NOWUSDT", start, start + 24 * HOUR),
        ("n1", "XRPUSDT", start, start + 24 * HOUR),
    ]
    assert all(window[2].unit == "us" and window[3].unit == "us" for window in windows)
    assert [w[1] for w in event_windows(notices, membership(weeks), recent_weeks=6)] == [
        "EDGEUSDT",
        "NOWUSDT",
        "OLDUSDT",
        "XRPUSDT",
    ]
    assert [w[1] for w in event_windows(notices, membership(weeks), recent_weeks=1)] == [
        "NOWUSDT",
        "XRPUSDT",
    ]


def test_a_monday_equal_to_the_announcement_counts() -> None:
    """Announced at Monday 2024-03-18 00:00:00 exactly: that Monday's members count, and the five
    recent Mondays run back to 2024-02-19. A microsecond earlier, the Monday is 2024-03-11."""

    weeks = {
        "2024-02-12": ["OLDUSDT"],
        "2024-02-19": ["EDGEUSDT"],
        "2024-03-18": ["NOWUSDT"],
    }
    notices = [
        notice("m1", "OLDUSDT", "2024-03-18 00:00:00"),
        notice("m1", "EDGEUSDT", "2024-03-18 00:00:00"),
        notice("m1", "NOWUSDT", "2024-03-18 00:00:00"),
        notice("m0", "NOWUSDT", "2024-03-17 23:59:59.999999"),
    ]

    windows = event_windows(notices, membership(weeks))

    start = utc("2024-03-18 00:00")
    assert windows == [
        ("m1", "EDGEUSDT", start, start + DAY),
        ("m1", "NOWUSDT", start, start + DAY),
    ]


def test_window_inputs_are_checked() -> None:
    weeks = membership({"2024-03-11": ["XRPUSDT"]})
    one = notice("n1", "XRPUSDT", "2024-03-13 10:26:13")
    for weeks_back in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="recent_weeks"):
            event_windows([one], weeks, recent_weeks=weeks_back)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="twice"):
        event_windows([one, one], weeks)
    with pytest.raises(datasets.DatasetError):
        event_windows([one], weeks.assign(rank=weeks["rank"].astype("float64")))
    assert event_windows([], weeks) == []


# --- building the minutes -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "micro_first", "micro_next"),
    [
        pytest.param("2024-03-13", False, False, id="ms-2024"),
        pytest.param("2025-03-12", True, True, id="us-2025"),
        pytest.param("2024-12-31", False, True, id="ms-then-us-across-the-2025-switch"),
    ],
)
def test_build_reads_every_day_a_window_touches(
    tmp_path: Path, day: str, micro_first: bool, micro_next: bool
) -> None:
    """A window from 10:00 touches two UTC days: 840 minutes of the first, 600 of the next. Binance
    stamps its archives in milliseconds before 2025 and in microseconds from 2025, so a window
    from 2024-12-31 reads one file of each (crossing a month and a year as well)."""

    first = utc(day)
    nxt = (first + DAY).strftime("%Y-%m-%d")
    vision = FakeVision()
    vision.put_day("XRPUSDT", day, micro=micro_first)
    vision.put_day("XRPUSDT", nxt, micro=micro_next)
    store = store_at(tmp_path)
    window = ("n1", "XRPUSDT", first + 10 * HOUR, first + 34 * HOUR)

    frame, report = build_events_1m(store, [window], proxy=None, client_factory=vision.factory)

    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert list(frame.columns) == COLUMNS
    assert len(frame) == 1440
    assert frame["open_time"].iat[0] == first + 10 * HOUR  # the floor hour, not the notice
    assert_window(frame, "n1", "XRPUSDT", "XRPUSDT", f"{day} 10:00", f"{nxt} 10:00")
    assert report["windows"] == 1 and report["rows"] == 1440
    assert report["archives"] == {
        "kind": KIND,
        "keys": 2,
        "ok": 2,
        "absent": 0,
        "failed": 0,
        "missing": 0,
    }
    assert report["sources"] == {"archive": 1, "rest": 0, "archive+rest": 0, "none": 0}
    assert report["unavailable"] == []
    assert entry(report, "n1", "XRPUSDT") == {
        "notice_id": "n1",
        "symbol": "XRPUSDT",
        "ticker": "XRPUSDT",
        "start": (first + 10 * HOUR).isoformat(),
        "end": (first + 34 * HOUR).isoformat(),
        "source": "archive",
        "rows": 1440,
        "unavailable_from": None,
        "days": [
            {"day": day, "archive": "ok", "source": "archive", "rows": 840},
            {"day": nxt, "archive": "ok", "source": "archive", "rows": 600},
        ],
    }


def test_a_notice_naming_several_symbols_gets_a_window_for_each(tmp_path: Path) -> None:
    """One article delists two members (ruling R-1M-KEY), and a second notice names XRP again the
    same evening: XRP gets two windows, and the minutes they share appear under both notices."""

    notices = [
        notice("a1", "AKROUSDT", "2024-03-13 10:26:13"),
        notice("a1", "XRPUSDT", "2024-03-13 10:26:13"),
        notice("a2", "XRPUSDT", "2024-03-13 18:40:00"),
    ]
    windows = event_windows(notices, membership({"2024-03-11": ["XRPUSDT", "AKROUSDT"]}))
    morning, evening = utc("2024-03-13 10:00"), utc("2024-03-13 18:00")
    assert windows == [
        ("a1", "AKROUSDT", morning, morning + DAY),
        ("a1", "XRPUSDT", morning, morning + DAY),
        ("a2", "XRPUSDT", evening, evening + DAY),
    ]
    vision = FakeVision()
    for ticker in ("AKROUSDT", "XRPUSDT"):
        for day in ("2024-03-13", "2024-03-14"):
            vision.put_day(ticker, day)
    store = store_at(tmp_path)

    frame, report = build_events_1m(store, windows, proxy=None, client_factory=vision.factory)

    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert len(frame) == 3 * 1440
    assert_window(frame, "a1", "AKROUSDT", "AKROUSDT", "2024-03-13 10:00", "2024-03-14 10:00")
    assert_window(frame, "a1", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 10:00")
    assert_window(frame, "a2", "XRPUSDT", "XRPUSDT", "2024-03-13 18:00", "2024-03-14 18:00")
    shared = frame[
        (frame["symbol"] == "XRPUSDT")
        & (frame["open_time"] >= evening)
        & (frame["open_time"] < morning + DAY)
    ]
    assert shared.groupby("notice_id").size().to_dict() == {"a1": 960, "a2": 960}
    assert [(item["notice_id"], item["symbol"]) for item in report["provenance"]] == [
        ("a1", "AKROUSDT"),
        ("a1", "XRPUSDT"),
        ("a2", "XRPUSDT"),
    ]
    # each (notice, symbol) quotes its own symbol's minute, never the other symbol's
    prices = {(n.notice_id, n.symbol): exit_quote(n, frame).price for n in notices}
    assert prices == {
        ("a1", "AKROUSDT"): kline("AKROUSDT", utc("2024-03-13 10:32"))[1],
        ("a1", "XRPUSDT"): kline("XRPUSDT", utc("2024-03-13 10:32"))[1],
        ("a2", "XRPUSDT"): kline("XRPUSDT", utc("2024-03-13 18:45"))[1],
    }


def test_a_life_name_downloads_its_ticker_and_keeps_its_name(tmp_path: Path) -> None:
    """Rulings R-RELISTED-LIVES (as amended by R-LIFE-NAMES) and R-EVENTS-AFTER-UNIVERSE: the
    canonical notices and membership name BNX's and ICP's later lives ``<TICKER>@<YYYYMMDD>``, dated
    by their resumption. Binance archives and serves them as the plain ticker
    (``lifecycle.life_ticker``), but the rows keep the canonical name."""

    bnx, icp = "BNXUSDT@20230222", "ICPUSDT@20220927"
    assert (life_ticker(bnx), life_ticker(icp)) == ("BNXUSDT", "ICPUSDT")
    notices = [
        notice("bnx", bnx, "2024-11-05 04:30:03"),
        notice("icp", icp, "2023-06-02 10:18:15"),
        notice("new", "BNXUSDT", "2024-11-05 04:30:03"),  # the plain name was no member
    ]
    windows = event_windows(notices, membership({"2023-05-29": [icp], "2024-11-04": [bnx]}))
    assert windows == [
        ("bnx", bnx, utc("2024-11-05 04:00"), utc("2024-11-06 04:00")),
        ("icp", icp, utc("2023-06-02 10:00"), utc("2023-06-03 10:00")),
    ]
    vision = FakeVision()
    vision.put_day("BNXUSDT", "2024-11-05")
    vision.put_day("BNXUSDT", "2024-11-06")
    rest = FakeRest({"ICPUSDT": ["2023-06-02", "2023-06-03"]})  # ICP's archives are absent
    store = store_at(tmp_path)

    frame, report = build_events_1m(
        store, windows, proxy=rest.client(), client_factory=vision.factory
    )

    assert set(frame["symbol"]) == {bnx, icp}
    assert_window(frame, "bnx", bnx, "BNXUSDT", "2024-11-05 04:00", "2024-11-06 04:00")
    assert_window(frame, "icp", icp, "ICPUSDT", "2023-06-02 10:00", "2023-06-03 10:00")
    assert vision.requested and not any("@" in url for url in vision.requested)
    assert archive_url(ArchiveKey(KIND, "BNXUSDT", "2024-11-05")) in vision.requested
    assert store.status(ArchiveKey(KIND, "BNXUSDT", "2024-11-06")) == "ok"
    assert store.status(ArchiveKey(KIND, "ICPUSDT", "2023-06-02")) == "absent"
    assert {symbol for symbol, _, _ in rest.calls} == {"ICPUSDT"}
    assert (entry(report, "bnx", bnx)["ticker"], entry(report, "bnx", bnx)["source"]) == (
        "BNXUSDT",
        "archive",
    )
    assert (entry(report, "icp", icp)["ticker"], entry(report, "icp", icp)["source"]) == (
        "ICPUSDT",
        "rest",
    )
    # the lives build, re-run after the events (R-EVENTS-AFTER-UNIVERSE), finds nothing to rename:
    # each window lies inside the life its name says (the real BNX and ICP settlements)
    settlements = {
        "BNXUSDT": [(utc("2023-02-11 04:00"), utc("2023-02-22 14:00"))],
        "ICPUSDT": [(utc("2022-06-10 09:00"), utc("2022-09-27 02:00"))],
    }
    again = split_lives({"klines_1m_events": frame}, settlements)
    assert again.renamed["klines_1m_events"] == 0
    assert again.frames["klines_1m_events"] is frame


def test_a_missing_daily_archive_falls_back_to_rest(tmp_path: Path) -> None:
    """XRP's archive for 03-14 is absent: REST fills that day's part of the window. A window
    starting at midnight lies in one day; with its archive absent, REST pages it (1440 bars, at
    most 1000 a request)."""

    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13")
    rest = FakeRest({"XRPUSDT": ["2024-03-14"], "AKROUSDT": ["2024-03-20"]})
    store = store_at(tmp_path)
    windows = [
        ("r1", "XRPUSDT", utc("2024-03-13 10:00"), utc("2024-03-14 10:00")),
        ("r2", "AKROUSDT", utc("2024-03-20 00:00"), utc("2024-03-21 00:00")),
    ]

    frame, report = build_events_1m(
        store, windows, proxy=rest.client(), client_factory=vision.factory
    )

    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert_window(frame, "r1", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 10:00")
    assert_window(frame, "r2", "AKROUSDT", "AKROUSDT", "2024-03-20 00:00", "2024-03-21 00:00")
    assert rest.windows() == [
        ("XRPUSDT", utc("2024-03-14 00:00"), utc("2024-03-14 09:59:59.999")),
        ("AKROUSDT", utc("2024-03-20 00:00"), utc("2024-03-20 23:59:59.999")),
    ]
    assert len(rest.calls) == 3  # the midnight window took two pages
    assert entry(report, "r1", "XRPUSDT")["source"] == "archive+rest"
    assert entry(report, "r1", "XRPUSDT")["days"] == [
        {"day": "2024-03-13", "archive": "ok", "source": "archive", "rows": 840},
        {"day": "2024-03-14", "archive": "absent", "source": "rest", "rows": 600},
    ]
    assert entry(report, "r2", "AKROUSDT")["source"] == "rest"
    assert entry(report, "r2", "AKROUSDT")["days"] == [
        {"day": "2024-03-20", "archive": "absent", "source": "rest", "rows": 1440}
    ]
    assert report["sources"] == {"archive": 0, "rest": 1, "archive+rest": 1, "none": 0}
    assert report["archives"]["ok"] == 1 and report["archives"]["absent"] == 2
    assert report["unavailable"] == []
    assert store.status(ArchiveKey(KIND, "XRPUSDT", "2024-03-14")) == "absent"


@pytest.mark.parametrize("with_proxy", [True, False], ids=["delisted-on-fapi", "no-proxy"])
def test_minutes_no_source_holds_are_never_invented(tmp_path: Path, with_proxy: bool) -> None:
    """Neither source holds some days: fapi no longer lists the contract (-1121), or there is no
    proxy to ask. A window keeps only its minutes before the first unknown day, so a reader
    scanning forward from the exit never steps across minutes nobody knows:

    - LUNA settled within the hour: its 05-12 archive holds the exit, 05-13 has no archive;
    - ANC has no archive at all: no rows;
    - GAP's first day is unknown but its second day's archive exists: still no rows."""

    vision = FakeVision()
    vision.put_day("LUNAUSDT", "2022-05-12")
    vision.put_day("GAPUSDT", "2022-05-14")
    rest = FakeRest(invalid=["LUNAUSDT", "ANCUSDT", "GAPUSDT"])
    store = store_at(tmp_path)
    luna = notice("u1", "LUNAUSDT", "2022-05-12 14:59:01")
    windows = [
        ("u1", "LUNAUSDT", utc("2022-05-12 14:00"), utc("2022-05-13 14:00")),
        ("u2", "ANCUSDT", utc("2022-05-13 02:00"), utc("2022-05-14 02:00")),
        ("u3", "GAPUSDT", utc("2022-05-13 10:00"), utc("2022-05-14 10:00")),
    ]

    frame, report = build_events_1m(
        store,
        windows,
        proxy=rest.client() if with_proxy else None,
        client_factory=vision.factory,
    )

    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert_window(frame, "u1", "LUNAUSDT", "LUNAUSDT", "2022-05-12 14:00", "2022-05-13 00:00")
    assert window_rows(frame, "u2", "ANCUSDT").empty
    assert window_rows(frame, "u3", "GAPUSDT").empty
    assert len(frame) == 600
    assert exit_quote(luna, frame).price == kline("LUNAUSDT", utc("2022-05-12 15:05"))[1]
    reason = "-1121" if with_proxy else "no proxy"
    unavailable = report["unavailable"]
    assert [(item["notice_id"], item["symbol"], item["from"]) for item in unavailable] == [
        ("u1", "LUNAUSDT", utc("2022-05-13 00:00").isoformat()),
        ("u2", "ANCUSDT", utc("2022-05-13 02:00").isoformat()),
        ("u3", "GAPUSDT", utc("2022-05-13 10:00").isoformat()),
    ]
    assert all(reason in item["reason"] for item in unavailable)
    assert report["sources"] == {"archive": 1, "rest": 0, "archive+rest": 0, "none": 2}
    luna_days = entry(report, "u1", "LUNAUSDT")["days"]
    assert [(d["day"], d["archive"], d["source"], d["rows"]) for d in luna_days] == [
        ("2022-05-12", "ok", "archive", 600),
        ("2022-05-13", "absent", "unavailable", 0),
    ]
    assert reason in luna_days[1]["reason"]
    gap = entry(report, "u3", "GAPUSDT")
    assert (gap["source"], gap["rows"], gap["unavailable_from"]) == (
        "none",
        0,
        utc("2022-05-13 10:00").isoformat(),
    )
    assert [(d["day"], d["archive"], d["source"], d["rows"]) for d in gap["days"]] == [
        ("2022-05-13", "absent", "unavailable", 0),
        ("2022-05-14", "ok", "skipped", 0),
    ]
    if with_proxy:  # nothing is asked for a day after an unknown one
        assert {(s, f.strftime("%Y-%m-%d")) for s, f, _ in rest.calls} == {
            ("LUNAUSDT", "2022-05-13"),
            ("ANCUSDT", "2022-05-13"),
            ("GAPUSDT", "2022-05-13"),
        }


def test_a_rest_answer_without_bars_counts_as_unknown(tmp_path: Path) -> None:
    """A day without an archive, where REST answers but with no bar either. fapi may not serve the
    first life of a relisted ticker (its plain name now trades as the new contract, R-LIFE-NAMES),
    or the day is not over yet. Nobody knows those minutes, so the window stops there and is listed,
    rather than passing for a day without trades."""

    pump = "PUMPUSDT"  # settled 2025-06-13, relisted 2025-07-10
    vision = FakeVision()
    vision.put_day("PUMPUSDT", "2025-06-10", micro=True)
    rest = FakeRest({"PUMPUSDT": []})  # a listed ticker that serves nothing for those minutes
    windows = [("e1", pump, utc("2025-06-10 08:00"), utc("2025-06-11 08:00"))]

    frame, report = build_events_1m(
        store_at(tmp_path), windows, proxy=rest.client(), client_factory=vision.factory
    )

    assert_window(frame, "e1", pump, "PUMPUSDT", "2025-06-10 08:00", "2025-06-11 00:00")
    assert [(item["symbol"], item["from"]) for item in report["unavailable"]] == [
        (pump, utc("2025-06-11").isoformat())
    ]
    assert "no 1m bar" in report["unavailable"][0]["reason"]
    days = entry(report, "e1", pump)["days"]
    assert [(d["day"], d["archive"], d["source"], d["rows"]) for d in days] == [
        ("2025-06-10", "ok", "archive", 960),
        ("2025-06-11", "absent", "unavailable", 0),
    ]
    assert [symbol for symbol, _, _ in rest.calls] == ["PUMPUSDT"]


def three_windows() -> tuple[FakeVision, list[tuple[str, str, pd.Timestamp, pd.Timestamp]]]:
    """AKRO and LTC have no archive, so their windows need REST; XRP's archives are there."""

    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13")
    vision.put_day("XRPUSDT", "2024-03-14")
    start, end = utc("2024-03-13 10:00"), utc("2024-03-14 10:00")
    return vision, [
        ("d1", "AKROUSDT", start, end),
        ("d1", "XRPUSDT", start, end),
        ("d2", "LTCUSDT", start, end),
    ]


def test_an_unreachable_proxy_stops_the_build(tmp_path: Path) -> None:
    """Review probe R5a. The proxy answers 503 until the client gives up. That says nothing about
    what Binance holds, so the build raises instead of returning windows without minutes (and
    ``None`` exit prices) for AKRO and, through the client that gave up, for LTC as well."""

    vision, windows = three_windows()
    down = StuckProxy(503, {"code": -1, "msg": "upstream down"})

    with pytest.raises(ProxyUnavailableError):
        build_events_1m(
            store_at(tmp_path), windows, proxy=down.client(), client_factory=vision.factory
        )

    assert down.calls == MAX_ATTEMPTS  # AKRO's request, retried, then the build stopped


def test_a_rejected_rest_request_stops_the_build(tmp_path: Path) -> None:
    """Review probe R5b. Only -1121 means fapi does not hold the contract. Any other rejection,
    here -1100 (a malformed request), is a fault to fix, never missing minutes."""

    vision, windows = three_windows()
    rejecting = StuckProxy(400, {"code": -1100, "msg": "Illegal characters found."})

    with pytest.raises(ProxyResponseError) as raised:
        build_events_1m(
            store_at(tmp_path), windows, proxy=rejecting.client(), client_factory=vision.factory
        )

    assert raised.value.code == -1100 and rejecting.calls == 1


def test_a_window_reaching_past_the_build_clock_is_never_complete(tmp_path: Path) -> None:
    """The build runs at 2024-03-14 06:01. XRP's window runs to 10:00, and Binance has not published
    the 03-14 archive yet. REST serves the window up to 05:29 (a halt, or simply no trade yet), but
    the window may still fill in. Its minutes are therefore unknown from 05:30, the minute after the
    last bar served, and the window is listed rather than reported complete."""

    now = utc("2024-03-14 06:01")
    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13")
    rest = FakeRest({"XRPUSDT": ["2024-03-14"]}, until={"XRPUSDT": utc("2024-03-14 05:30")})
    windows = [("f1", "XRPUSDT", utc("2024-03-13 10:00"), utc("2024-03-14 10:00"))]

    frame, report = build_events_1m(
        store_at(tmp_path),
        windows,
        proxy=rest.client(now=now),
        client_factory=vision.factory,
        now=now,
    )

    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert_window(frame, "f1", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 05:30")
    unavailable = report["unavailable"]
    assert [(item["notice_id"], item["symbol"], item["from"]) for item in unavailable] == [
        ("f1", "XRPUSDT", utc("2024-03-14 05:30").isoformat())
    ]
    assert "build clock" in unavailable[0]["reason"]
    xrp = entry(report, "f1", "XRPUSDT")
    assert (xrp["source"], xrp["rows"], xrp["unavailable_from"]) == (
        "archive+rest",
        840 + 330,
        utc("2024-03-14 05:30").isoformat(),
    )
    assert [(d["day"], d["archive"], d["source"], d["rows"]) for d in xrp["days"]] == [
        ("2024-03-13", "ok", "archive", 840),
        ("2024-03-14", "absent", "rest", 330),
    ]
    assert "build clock" in xrp["days"][1]["reason"]


@pytest.mark.parametrize(
    ("clock", "complete"),
    [
        pytest.param("2024-03-14 06:01:00", True, id="every-bar-closed"),
        pytest.param("2024-03-14 06:00:59.999999", False, id="inside-the-grace-minute"),
    ],
)
def test_the_build_clock_cut_keeps_a_minute_of_grace(
    tmp_path: Path, clock: str, complete: bool
) -> None:
    """ANC's window ends at 06:00, and its contract stopped trading at 03:00. A bar counts as closed
    only a full minute (``CLOSED_GRACE``) after its close. At 06:01 every bar of the window had
    closed, so the window is complete and empty after 03:00. A microsecond earlier the 05:59 bar
    might still be open, so the minutes after the last bar are unknown and the window is listed."""

    now = utc(clock)
    vision = FakeVision()
    vision.put_day("ANCUSDT", "2024-03-13")
    rest = FakeRest({"ANCUSDT": ["2024-03-14"]}, until={"ANCUSDT": utc("2024-03-14 03:00")})
    windows = [("c1", "ANCUSDT", utc("2024-03-13 06:00"), utc("2024-03-14 06:00"))]

    frame, report = build_events_1m(
        store_at(tmp_path),
        windows,
        proxy=rest.client(now=now),
        client_factory=vision.factory,
        now=now,
    )

    assert_window(frame, "c1", "ANCUSDT", "ANCUSDT", "2024-03-13 06:00", "2024-03-14 03:00")
    anc = entry(report, "c1", "ANCUSDT")
    assert (anc["source"], anc["rows"]) == ("archive+rest", 1080 + 180)
    if complete:
        assert anc["unavailable_from"] is None and report["unavailable"] == []
        assert all("reason" not in day for day in anc["days"])
    else:
        assert anc["unavailable_from"] == utc("2024-03-14 03:00").isoformat()
        assert [item["symbol"] for item in report["unavailable"]] == ["ANCUSDT"]


def test_a_build_clock_later_than_the_wall_clock_is_clamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review probe C1. REST cuts unclosed bars by the wall clock at its request, 06:01 here, so
    a caller's ``now`` of 12:00 must not make the window look complete: the build clock is at most
    the wall clock, and the window stays listed from 06:00."""

    wall = utc("2024-03-14 06:01")
    monkeypatch.setattr(events_1m, "_wall_now", lambda: wall)
    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13")
    rest = FakeRest(
        {"XRPUSDT": ["2024-03-14"]}
    )  # every minute exists; the proxy cuts the open ones
    windows = [("f1", "XRPUSDT", utc("2024-03-13 10:00"), utc("2024-03-14 10:00"))]

    frame, report = build_events_1m(
        store_at(tmp_path),
        windows,
        proxy=rest.client(now=wall),
        client_factory=vision.factory,
        now=utc("2024-03-14 12:00"),
    )

    assert report["clock"] == wall.isoformat()
    assert_window(frame, "f1", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 06:00")
    assert [(item["symbol"], item["from"]) for item in report["unavailable"]] == [
        ("XRPUSDT", utc("2024-03-14 06:00").isoformat())
    ]
    earlier = utc("2024-03-14 05:00")  # a clock before the wall clock is taken as given
    _, report = build_events_1m(
        store_at(tmp_path / "again"),
        windows,
        proxy=rest.client(now=wall),
        client_factory=vision.factory,
        now=earlier,
    )
    assert report["clock"] == earlier.isoformat()


@pytest.mark.parametrize(
    "rest_answer", ["delisted", "no-proxy", "serves-the-day"], ids=lambda answer: answer
)
def test_a_failed_archive_is_not_a_missing_one(tmp_path: Path, rest_answer: str) -> None:
    """Ruling R-ARCHIVE-FAILED-RAISES, re-review probe O1. data.binance.vision holds LUNA's 05-13
    archive, but answers 503 to it until the store gives up (``failed``, not a confirmed 404). If
    REST cannot supply that day either (fapi answers -1121, or there is no proxy), nothing shows the
    minutes do not exist, so the build stops with ``SourceUnavailableError`` rather than cut the
    window. If REST serves the day, the window is complete."""

    broken = ArchiveKey(KIND, "LUNAUSDT", "2022-05-13")
    vision = FlakyVision([archive_url(broken)])
    vision.put_day("LUNAUSDT", "2022-05-12")
    vision.put_day("LUNAUSDT", "2022-05-13")
    if rest_answer == "delisted":
        proxy: ProxyClient | None = FakeRest(invalid=["LUNAUSDT"]).client()
    elif rest_answer == "serves-the-day":
        proxy = FakeRest({"LUNAUSDT": ["2022-05-13"]}).client()
    else:
        proxy = None
    store = store_at(tmp_path)
    windows = [("u1", "LUNAUSDT", utc("2022-05-12 14:00"), utc("2022-05-13 14:00"))]

    if rest_answer != "serves-the-day":
        with pytest.raises(SourceUnavailableError, match="failed") as raised:
            build_events_1m(store, windows, proxy=proxy, client_factory=vision.factory)
        assert str(broken) in str(raised.value)
        assert ("-1121" if rest_answer == "delisted" else "no proxy") in str(raised.value)
    else:
        frame, report = build_events_1m(store, windows, proxy=proxy, client_factory=vision.factory)
        assert_window(frame, "u1", "LUNAUSDT", "LUNAUSDT", "2022-05-12 14:00", "2022-05-13 14:00")
        assert report["unavailable"] == []
        days = entry(report, "u1", "LUNAUSDT")["days"]
        assert [(d["day"], d["archive"], d["source"]) for d in days] == [
            ("2022-05-12", "ok", "archive"),
            ("2022-05-13", "failed", "rest"),
        ]
    assert store.status(broken) == "failed"


def test_archives_are_fetched_politely_and_absences_are_asked_again(tmp_path: Path) -> None:
    """Every build asks the store for the windows' daily archives, at most 12 at a time with the
    V8 User-Agent, and asks again for those recorded absent: a notice's next day may not have been
    published at the first build."""

    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13")
    store = store_at(tmp_path)
    windows = [("n1", "XRPUSDT", utc("2024-03-13 10:00"), utc("2024-03-14 10:00"))]

    first, report = build_events_1m(store, windows, proxy=None, client_factory=vision.factory)

    assert len(first) == 840 and report["unavailable"][0]["from"] == utc("2024-03-14").isoformat()
    vision.put_day("XRPUSDT", "2024-03-14")  # published since
    second, report = build_events_1m(store, windows, proxy=None, client_factory=vision.factory)

    assert_window(second, "n1", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 10:00")
    assert report["unavailable"] == [] and report["sources"]["archive"] == 1
    keys = ["klines_1m_daily/XRPUSDT/2024-03-13", "klines_1m_daily/XRPUSDT/2024-03-14"]
    assert [fetched for fetched, _ in store.fetches] == [keys, keys]
    for _, options in store.fetches:
        assert options["recheck_absent"] is True
        assert 1 <= options["concurrency"] <= MAX_CONCURRENCY
    assert vision.agents == {USER_AGENT}


def test_no_windows_build_an_empty_canonical_frame(tmp_path: Path) -> None:
    store = store_at(tmp_path)

    frame, report = build_events_1m(store, [], proxy=None)

    assert datasets.validate_frame("klines_1m_events", frame) is frame and frame.empty
    assert list(frame.columns) == COLUMNS
    assert store.fetches == []
    assert report["windows"] == 0 and report["rows"] == 0 and report["provenance"] == []


def test_window_list_is_checked(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    start, end = utc("2024-03-13 10:00"), utc("2024-03-14 10:00")
    refused: list[tuple[list, str]] = [
        ([("n1", "XRPUSDT", start, end), ("n1", "XRPUSDT", start, end)], "twice"),
        ([("n1", "XRPUSDT", end, start)], "after"),
        ([("n1", "XRPUSDT", start.tz_localize(None), end)], "UTC"),
        ([("n1", "BNXUSDT@2023", start, end)], "life name"),
        ([("n1", "XRPUSDT", start)], "notice_id, symbol, start, end"),
        ([("", "XRPUSDT", start, end)], "notice_id"),
    ]
    for windows, message in refused:
        with pytest.raises(ValueError, match=message):
            build_events_1m(store, windows, proxy=None)
    assert store.fetches == []


@pytest.mark.parametrize(
    ("stamp", "problem"),
    [
        pytest.param("2024-03-13 10:00:30", "off the minute", id="off-minute"),
        pytest.param("2024-03-14 00:00", "outside", id="next-day"),
    ],
)
def test_a_daily_archive_must_hold_its_own_minutes(
    tmp_path: Path, stamp: str, problem: str
) -> None:
    rows = [kline("XRPUSDT", minute) for minute in day_minutes("2024-03-13")]
    rows.append(kline("XRPUSDT", utc(stamp)))
    vision = FakeVision()
    vision.put_day("XRPUSDT", "2024-03-13", rows=rows)
    windows = [("n1", "XRPUSDT", utc("2024-03-13 00:00"), utc("2024-03-14 00:00"))]

    with pytest.raises(ValueError, match=problem) as raised:
        build_events_1m(store_at(tmp_path), windows, proxy=None, client_factory=vision.factory)

    assert "klines_1m_daily/XRPUSDT/2024-03-13" in str(raised.value)


# --- the build command (phase 2) ------------------------------------------------------------------


def notice_at(notice_id: str, symbol: str, announced: str, settlement: str) -> Notice:
    return dataclasses.replace(notice(notice_id, symbol, announced), settlement_at=utc(settlement))


def canonical_inputs(tmp_path: Path) -> tuple[Path, Path, list[Notice]]:
    """A canonical directory (notices, membership) and the store's root. Three notices: AKRO and
    XRP were members, OLD was not. ``offline_vision`` serves every archive but XRP's 03-14."""

    notices = [
        notice_at("n1", "AKROUSDT", "2024-03-13 10:26:13", "2024-03-16 09:00"),
        notice_at("n1", "OLDUSDT", "2024-03-13 10:26:13", "2024-03-16 09:00"),
        notice_at("n2", "XRPUSDT", "2024-03-13 10:26:13", "2024-03-14 00:00"),
    ]
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    canonical_notices(notices).to_parquet(canonical / "notices.parquet", index=False)
    weeks = membership({"2024-03-11": ["AKROUSDT", "XRPUSDT"]})
    weeks.to_parquet(canonical / "membership.parquet", index=False)
    return canonical, tmp_path / "raw", notices


def offline_vision() -> FakeVision:
    vision = FakeVision()
    for day in ("2024-03-13", "2024-03-14"):
        vision.put_day("AKROUSDT", day)
    vision.put_day("XRPUSDT", "2024-03-13")
    return vision


def test_the_command_writes_the_minutes_the_exits_and_a_report(tmp_path: Path) -> None:
    """XRP settled at midnight after its notice, and its 03-14 archive is absent with no proxy to
    ask: its window is cut from that midnight, the settlement itself, so no review is needed."""

    canonical, raw, notices = canonical_inputs(tmp_path)
    lines: list[str] = []

    code = events_command(
        raw=raw,
        canonical=canonical,
        rest=False,
        log=lines.append,
        store=store_at(tmp_path),
        client_factory=offline_vision().factory,
    )

    assert code == 0
    frame = pd.read_parquet(canonical / "klines_1m_events.parquet")
    exits = pd.read_parquet(canonical / "exits.parquet")
    report = json.loads((canonical / "events_1m_report.json").read_text())
    assert datasets.validate_frame("klines_1m_events", frame) is frame
    assert validate_table("exits", exits) is exits
    assert_window(frame, "n1", "AKROUSDT", "AKROUSDT", "2024-03-13 10:00", "2024-03-14 10:00")
    assert_window(frame, "n2", "XRPUSDT", "XRPUSDT", "2024-03-13 10:00", "2024-03-14 00:00")
    expected = exits_frame(
        (exit_quote(n, frame) for n in notices if n.symbol != "OLDUSDT"),
        notices=notices,
    )
    pd.testing.assert_frame_equal(exits, expected, check_exact=True)
    assert report["status"] == 0 and report["recent_weeks"] == RECENT_WEEKS
    assert report["window_hours"] == 24
    assert report["build"]["windows"] == 2 and report["build"]["rows"] == 1440 + 840
    assert report["review"]["before_settlement"] == []
    assert [(i["notice_id"], i["symbol"]) for i in report["review"]["after_settlement"]] == [
        ("n2", "XRPUSDT")
    ]
    assert report["exits"]["rows"] == 2 and report["exits"]["without_price"] == []
    for name in ("klines_1m_events.parquet", "exits.parquet"):
        digest = hashlib.sha256((canonical / name).read_bytes()).hexdigest()
        assert report["outputs"][name]["sha256"] == digest
    for name in ("notices.parquet", "membership.parquet"):
        digest = hashlib.sha256((canonical / name).read_bytes()).hexdigest()
        assert report["inputs"][name]["sha256"] == digest
    assert not list(canonical.glob(".*.part"))
    assert any("2 windows" in line for line in lines)


def test_minutes_unknown_before_a_settlement_ask_for_review(tmp_path: Path) -> None:
    """XRP's settlement is three days after the notice, so its window cut at midnight lacks minutes
    of a contract that was still trading: written, but exit 4, and the window is named."""

    canonical, raw, notices = canonical_inputs(tmp_path)
    late = notice_at("n2", "XRPUSDT", "2024-03-13 10:26:13", "2024-03-16 09:00")
    canonical_notices([notices[0], notices[1], late]).to_parquet(
        canonical / "notices.parquet", index=False
    )

    code = events_command(
        raw=raw,
        canonical=canonical,
        rest=False,
        log=lambda line: None,
        store=store_at(tmp_path),
        client_factory=offline_vision().factory,
    )

    assert code == 4
    report = json.loads((canonical / "events_1m_report.json").read_text())
    assert report["status"] == 4
    assert [
        (i["notice_id"], i["symbol"], i["from"]) for i in report["review"]["before_settlement"]
    ] == [("n2", "XRPUSDT", utc("2024-03-14").isoformat())]
    assert all(name in {p.name for p in canonical.iterdir()} for name in OUTPUTS)


def failing_proxy(case: str) -> ProxyClient:
    if case == "unreachable":
        return StuckProxy(503, {"code": -1, "msg": "upstream down"}).client()
    return StuckProxy(400, {"code": -1100, "msg": "Illegal characters found."}).client()


@pytest.mark.parametrize(
    ("case", "status"),
    [
        pytest.param("unreachable", 2, id="proxy-unavailable"),
        pytest.param("rejected", 3, id="proxy-rejects"),
        pytest.param("failed-archive", 2, id="source-unavailable"),
        pytest.param("store-busy", 2, id="store-busy"),
        pytest.param("bad-membership", 3, id="data-refusal"),
        pytest.param("no-membership", 2, id="input-missing"),
    ],
)
def test_a_refused_build_writes_nothing(tmp_path: Path, case: str, status: int) -> None:
    """Ruling R-EXIT-CODES: 2 when a source or the store is unavailable (or an input is missing), 3
    when the proxy rejects a request or an input is not canonical; no table is written either way,
    the earlier outputs are removed (none survives as current) and the report records the run."""

    canonical, raw, _ = canonical_inputs(tmp_path)
    for name in OUTPUTS:
        (canonical / name).write_bytes(b"from an earlier build")
    vision = offline_vision()
    proxy_factory = None
    if case in ("unreachable", "rejected"):
        proxy_factory = lambda: failing_proxy(case)  # noqa: E731
    if case == "failed-archive":
        vision = FlakyVision([archive_url(ArchiveKey(KIND, "AKROUSDT", "2024-03-14"))])
        for day in ("2024-03-13", "2024-03-14"):
            vision.put_day("AKROUSDT", day)
        vision.put_day("XRPUSDT", "2024-03-13")
    if case == "bad-membership":
        weeks = pd.read_parquet(canonical / "membership.parquet")
        weeks.assign(rank=weeks["rank"].astype("float64")).to_parquet(
            canonical / "membership.parquet", index=False
        )
    if case == "no-membership":
        (canonical / "membership.parquet").unlink()
    lock = None
    if case == "store-busy":
        (raw / KIND).mkdir(parents=True)
        lock = open(raw / KIND / ".lock", "w")  # noqa: SIM115
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    lines: list[str] = []
    try:
        code = events_command(
            raw=raw,
            canonical=canonical,
            rest=proxy_factory is not None,
            log=lines.append,
            store=store_at(tmp_path),
            client_factory=vision.factory,
            proxy_factory=proxy_factory,
        )
    finally:
        if lock is not None:
            lock.close()

    assert code == status
    assert not any((canonical / name).exists() for name in OUTPUTS[:2])
    report = json.loads((canonical / "events_1m_report.json").read_text())
    assert report["status"] == status and report["outputs"] == {}
    assert report["removed_stale_outputs"] == list(OUTPUTS)
    assert report["error"] and report["error"] in "\n".join(lines)
    assert not list(canonical.glob(".*.part"))
    assert any(f"not built (exit {status})" in line for line in lines)


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v9_build.py"
    spec = importlib.util.spec_from_file_location("top40v9_build_events_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_cli_runs_the_events_build(tmp_path: Path) -> None:
    """``top40v9_build.py events``, offline: every archive the windows need is verified in the store
    beforehand, so the build fetches nothing, and ``--no-rest`` keeps it off the proxy."""

    canonical, raw, _ = canonical_inputs(tmp_path)
    vision = offline_vision()
    vision.put_day("XRPUSDT", "2024-03-14")
    keys = [
        ArchiveKey(KIND, symbol, day)
        for symbol in ("AKROUSDT", "XRPUSDT")
        for day in ("2024-03-13", "2024-03-14")
    ]
    assert ArchiveStore(raw).fetch(keys, client_factory=vision.factory).ok == 4
    cli = load_cli()
    assert {"bars", "lifecycle", "lives", "universe", "events"} <= set(cli.COMMANDS)
    summary, add_arguments, handler = cli.COMMANDS["events"]
    assert "Task 11" in summary and callable(add_arguments) and callable(handler)

    code = cli.main(
        [
            "events",
            "--raw",
            str(raw),
            "--canonical",
            str(canonical),
            "--no-rest",
            "--log",
            str(tmp_path / "events.log"),
        ]
    )

    assert code == 0
    report = json.loads((canonical / "events_1m_report.json").read_text())
    assert report["build"]["sources"]["archive"] == 2 and report["build"]["unavailable"] == []
    assert len(pd.read_parquet(canonical / "klines_1m_events.parquet")) == 2 * 1440
    assert "events_1m" in (tmp_path / "events.log").read_text()


def test_the_event_window_numbers_are_the_policys() -> None:
    """The POLICY batch: the window's length and the Mondays back are tournament numbers (they
    decide which minutes a generation holds), read from ``POLICY.lifecycle``."""

    from crypto_trade.tournament.v9.policy import POLICY

    assert events_1m.WINDOW == pd.Timedelta(hours=POLICY.lifecycle.event_window_hours)
    assert events_1m.RECENT_WEEKS == POLICY.lifecycle.event_recent_weeks
    assert (POLICY.lifecycle.event_window_hours, POLICY.lifecycle.event_recent_weeks) == (24, 5)
