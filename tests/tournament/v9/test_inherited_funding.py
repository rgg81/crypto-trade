"""Task 9: canonical funding events with mark prices.

Everything is synthetic. Monthly fundingRate and 1h mark-price archives come through a mocked
data.binance.vision, so the real ``ArchiveStore.fetch`` verifies their checksums. REST funding
comes through the real ``ProxyClient`` over a mocked ``/fapi/v1/fundingRate``, paged the way
Binance pages it. Each test reads ``source``, ``interval_hours`` and ``mark_price`` to see what
the builder took from where.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import json
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import datasets
from crypto_trade.tournament.v9 import funding as funding_module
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
from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP
from crypto_trade.tournament.v9.funding import (
    DEFAULT_INTERVAL_HOURS,
    MARK_1H_COLUMNS,
    MAX_JITTER,
    RELIST_GAP,
    SETTLE_MARGIN,
    SOURCES,
    UnfilledSpan,
    archive_horizon,
    build_funding,
    build_mark_1h,
    settled_end,
)

REPO = Path(__file__).resolve().parents[3]
FUNDING, MARK = "funding_monthly", "mark_1h_monthly"
HOUR = pd.Timedelta(hours=1)
MS = pd.Timedelta(milliseconds=1)
EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
JITTER_MS = (5, 3, 0, 47, 1, 12)  # Binance stamps settlements a few ms after the hour
FUNDING_HEADER = "calc_time,funding_interval_hours,last_funding_rate"
KLINE_HEADER = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,"
    "taker_buy_quote_volume,ignore"
)


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def ms(stamp: pd.Timestamp) -> int:
    return int((stamp - EPOCH) // MS)


def hours(first: str, last: str) -> pd.DatetimeIndex:
    """Every hour from ``first`` to ``last``, both included."""

    return pd.date_range(utc(first), utc(last), freq="h", unit="us")


# --- one synthetic market -----------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Event:
    """One settlement as Binance records it: the exact instant (ms jitter included), the rate,
    the interval its archive row names, and the REST ``markPrice`` ("" when Binance left it
    blank)."""

    symbol: str
    time: pd.Timestamp
    rate: float
    interval: int
    mark: str = ""

    @property
    def hour(self) -> pd.Timestamp:
        return self.time.floor("h")


def schedule(
    symbol: str, first: str, last: str, every: int, *, interval: int | None = None, mark=""
) -> list[Event]:
    """Settlements every ``every`` hours from ``first`` to ``last`` (both on the hour), each a few
    ms late, with a rate that varies by event."""

    events = []
    for i, hour in enumerate(pd.date_range(utc(first), utc(last), freq=f"{every}h", unit="us")):
        rate = round(1e-4 - (i % 9) * 1.25e-5, 8)
        jitter = JITTER_MS[i % len(JITTER_MS)] * MS
        events.append(Event(symbol, hour + jitter, rate, interval or every, mark))
    return events


def mark_open(symbol: str, hour: pd.Timestamp) -> float:
    """The open of ``symbol``'s 1h mark-price kline at ``hour``."""

    step = int(hour.timestamp()) // 3600
    return 100.0 + (step % 37) * 0.5 + len(symbol)


def marks_for(spans: Mapping[str, Iterable[pd.Timestamp]]) -> pd.DataFrame:
    """A ``build_mark_1h``-shaped frame: the mark open of each symbol at each listed hour."""

    rows = [(hour, symbol) for symbol in sorted(spans) for hour in sorted(spans[symbol])]
    return pd.DataFrame(
        {
            "open_time": pd.DatetimeIndex([hour for hour, _ in rows], dtype=TIMESTAMP),
            "symbol": pd.array([symbol for _, symbol in rows], dtype=STRING),
            "open": np.array([mark_open(s, h) for h, s in rows], dtype=np.float64),
        }
    )


def no_marks() -> pd.DataFrame:
    return marks_for({})


def funding_csv(events: Sequence[Event]) -> str:
    lines = [FUNDING_HEADER]
    lines += [f"{ms(event.time)},{event.interval},{event.rate:.8f}" for event in events]
    return "\n".join(lines) + "\n"


def mark_csv(symbol: str, index: Iterable[pd.Timestamp]) -> str:
    lines = [KLINE_HEADER]
    for hour in index:
        price = mark_open(symbol, hour)
        lines.append(
            f"{ms(hour)},{price},{price + 1},{price - 1},{price + 0.5},0,"
            f"{ms(hour) + 3_599_999},0,3600,0,0,0"
        )
    return "\n".join(lines) + "\n"


def by_month(events: Iterable[Event]) -> dict[str, list[Event]]:
    """Events grouped by the month of their instant, as Binance's monthly archives hold them."""

    months: dict[str, list[Event]] = {}
    for event in events:
        months.setdefault(event.time.strftime("%Y-%m"), []).append(event)
    return months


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


def make_store(
    root: Path,
    funding: Mapping[str, Iterable[Event]] | None = None,
    marks: Mapping[ArchiveKey, str] | None = None,
) -> ArchiveStore:
    """A store holding verified archives: ``funding`` as ``{"SYMBOL/YYYY-MM": events}`` (an
    archive per key, holding exactly those rows), ``marks`` as mark-kline CSVs by key."""

    fake = FakeVision()
    keys: list[ArchiveKey] = []
    for name, events in (funding or {}).items():
        symbol, period = name.split("/")
        key = ArchiveKey(FUNDING, symbol, period)
        fake.put(key, funding_csv(list(events)))
        keys.append(key)
    for key, text in (marks or {}).items():
        fake.put(key, text)
        keys.append(key)
    store = ArchiveStore(root, backoff_seconds=0)
    if keys:
        report = store.fetch(keys, client_factory=fake.factory)
        assert report.ok == len(keys)
    return store


def archives_of(events: Iterable[Event], months: Iterable[str]) -> dict[str, list[Event]]:
    """``make_store``'s ``funding`` argument: the events of ``months``, one archive per symbol
    and month."""

    wanted = set(months)
    out: dict[str, list[Event]] = {}
    for event in events:
        period = event.time.strftime("%Y-%m")
        if period in wanted:
            out.setdefault(f"{event.symbol}/{period}", []).append(event)
    return out


class FakeFunding:
    """The local proxy's ``/fapi/v1/fundingRate``: ascending by time then symbol, the first
    ``limit`` rows in range, as Binance pages it. ``invalid`` symbols answer 400 -1121,
    ``broken`` ones a different 400, ``forbidden`` ones a 403 whose body says -1121."""

    def __init__(
        self,
        events: Iterable[Event],
        *,
        invalid: Iterable[str] = (),
        broken: Iterable[str] = (),
        forbidden: Iterable[str] = (),
    ) -> None:
        self.rows = sorted(
            (
                {
                    "symbol": event.symbol,
                    "fundingTime": ms(event.time),
                    "fundingRate": f"{event.rate:.8f}",
                    "markPrice": event.mark,
                }
                for event in events
            ),
            key=lambda row: (row["fundingTime"], row["symbol"]),
        )
        self.invalid, self.broken, self.forbidden = set(invalid), set(broken), set(forbidden)
        self.calls: list[tuple[str | None, pd.Timestamp, pd.Timestamp]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/fapi/v1/fundingRate"
        params = request.url.params
        symbol = params.get("symbol")
        lo, hi, limit = int(params["startTime"]), int(params["endTime"]), int(params["limit"])
        assert limit <= 1000
        self.calls.append(
            (symbol, EPOCH + lo * MS, EPOCH + (hi + 1) * MS)  # [start, end) as the caller asked
        )
        if symbol in self.invalid:
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        if symbol in self.broken:
            return httpx.Response(400, json={"code": -1100, "msg": "Illegal characters."})
        if symbol in self.forbidden:
            return httpx.Response(403, json={"code": -1121, "msg": "Invalid symbol."})
        page = [
            row
            for row in self.rows
            if lo <= row["fundingTime"] <= hi and symbol in (None, row["symbol"])
        ]
        return httpx.Response(200, json=page[:limit])

    def client(self) -> ProxyClient:
        return ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0)


def rows_of(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    return frame[frame["symbol"] == symbol].reset_index(drop=True)


def at(frame: pd.DataFrame, symbol: str, hour: str) -> pd.Series:
    rows = frame[(frame["symbol"] == symbol) & (frame["hour"] == utc(hour))]
    assert len(rows) == 1, f"{symbol} at {hour}: {len(rows)} rows"
    return rows.iloc[0]


def switching(symbol: str = "AAAUSDT") -> list[Event]:
    """8h settlements from January 1 (ms jitter), 8h -> 4h on February 10 (gap 4), 4h -> 1h on
    February 20 (20:00 -> 22:00, gap 2), and 1h -> 4h on March 1 (Feb 29 21:00 -> 00:00, gap 3),
    the shapes Binance's archives hold."""

    return [
        *schedule(symbol, "2024-01-01 00:00", "2024-02-10 08:00", 8),
        *schedule(symbol, "2024-02-10 12:00", "2024-02-20 20:00", 4),
        *schedule(symbol, "2024-02-20 22:00", "2024-02-29 21:00", 1),
        *schedule(symbol, "2024-03-01 00:00", "2024-03-01 20:00", 4),
    ]


def expected_intervals(events: Sequence[Event], first: float) -> list[float]:
    """Hours since the previous event, on floor hours; ``first`` for the first event."""

    floors = [event.hour for event in events]
    return [first] + [(b - a) / HOUR for a, b in zip(floors, floors[1:], strict=False)]


# --- build_funding: Review Focus 2 ---------------------------------------------------------------


def test_jitter_and_interval_switch(tmp_path: Path) -> None:
    """Review Focus 2. Settlements land a few ms after the hour (08:00:00.005); each is placed in
    its floor hour, once. The 8h -> 4h -> 1h -> 4h switches give each event the hours since the
    previous one. The first March event sits in both February's archive (a boundary row) and the
    REST tail: it is one event, the archive's."""

    events = switching()
    boundary = events[[e.time.month for e in events].index(3)]  # 2024-03-01 00:00:00.xxx
    archives = archives_of(events, ["2024-01", "2024-02"])
    archives["AAAUSDT/2024-02"].append(boundary)
    store = make_store(tmp_path / "raw", archives)
    rest = FakeFunding(e for e in events if e.time.month == 3)

    frame = build_funding(
        store,
        ["AAAUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-03-02"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    datasets.validate_frame("funding", frame)
    assert len(frame) == len(events)  # the boundary event is not charged twice
    assert not frame.duplicated(["symbol", "hour"]).any()
    assert list(frame["funding_time"]) == [event.time for event in events]  # ms kept exactly
    assert (frame["hour"] == frame["funding_time"].dt.floor("h")).all()
    first = frame.iloc[0]
    assert first["funding_time"] == utc("2024-01-01 00:00:00.005")
    assert first["hour"] == utc("2024-01-01 00:00")
    second = frame.iloc[1]
    assert second["funding_time"] == utc("2024-01-01 08:00:00.003")
    assert second["hour"] == utc("2024-01-01 08:00")
    assert list(frame["rate"]) == [event.rate for event in events]

    assert list(frame["interval_hours"]) == expected_intervals(events, first=8.0)
    assert at(frame, "AAAUSDT", "2024-02-10 08:00")["interval_hours"] == 8.0
    assert at(frame, "AAAUSDT", "2024-02-10 12:00")["interval_hours"] == 4.0  # 8h -> 4h
    assert at(frame, "AAAUSDT", "2024-02-20 20:00")["interval_hours"] == 4.0
    assert at(frame, "AAAUSDT", "2024-02-20 22:00")["interval_hours"] == 2.0  # 4h -> 1h
    assert at(frame, "AAAUSDT", "2024-02-20 23:00")["interval_hours"] == 1.0
    assert at(frame, "AAAUSDT", "2024-03-01 00:00")["interval_hours"] == 3.0  # 1h -> 4h
    assert at(frame, "AAAUSDT", "2024-03-01 04:00")["interval_hours"] == 4.0

    archived = frame["hour"] <= utc("2024-03-01 00:00")  # the boundary event is the archive's
    assert set(frame.loc[archived, "source"]) == {"monthly"}
    assert set(frame.loc[~archived, "source"]) == {"rest"}
    # REST is asked once, for every symbol, from the end of the last archived month
    assert rest.calls == [(None, utc("2024-03-01"), utc("2024-03-02"))]


def test_two_different_events_in_one_hour_are_refused(tmp_path: Path) -> None:
    """Only an exact duplicate is one event. Two rows of one symbol-hour that differ in rate, or
    in their milliseconds, cannot both be charged, and neither can be chosen silently."""

    base = schedule("CCCUSDT", "2024-01-30 00:00", "2024-02-02 16:00", 8)
    feb_first = next(e for e in base if e.time.month == 2)
    for clash in (
        dataclasses.replace(feb_first, rate=feb_first.rate + 1e-5),
        dataclasses.replace(feb_first, time=feb_first.time + MS),
    ):
        archives = archives_of(base, ["2024-01", "2024-02"])
        archives["CCCUSDT/2024-01"].append(clash)
        root = tmp_path / f"raw-{clash.rate}-{ms(clash.time)}"
        store = make_store(root, archives)

        with pytest.raises(ValueError, match=r"CCCUSDT.*2024-02-01 00:00"):
            build_funding(
                store,
                ["CCCUSDT"],
                start=utc("2024-01-30"),
                end=utc("2024-02-03"),
                proxy=None,
                mark_1h=no_marks(),
            )


def test_a_settlement_a_second_or_more_after_its_hour_is_refused(tmp_path: Path) -> None:
    """Floored to 08:00, an event at 08:00:01 would be charged before it happened."""

    events = schedule("CCCUSDT", "2024-01-01 00:00", "2024-01-02 00:00", 8)
    late = dataclasses.replace(events[1], time=events[1].hour + MAX_JITTER)
    store = make_store(tmp_path / "raw", {"CCCUSDT/2024-01": [events[0], late, *events[2:]]})

    with pytest.raises(ValueError, match="CCCUSDT"):
        build_funding(
            store,
            ["CCCUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-02-01"),
            proxy=None,
            mark_1h=no_marks(),
        )
    assert MAX_JITTER == pd.Timedelta(seconds=1)


def test_a_non_finite_rest_rate_is_refused(tmp_path: Path) -> None:
    """The archive reader refuses a blank or non-finite rate; a REST ``"NaN"`` must not slip
    through as an event that charges NaN."""

    events = schedule("CCCUSDT", "2024-01-01 00:00", "2024-02-01 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01"]))
    tail = [dataclasses.replace(e, rate=float("nan")) if e.time.month == 2 else e for e in events]

    with pytest.raises(ValueError, match="non-finite rate"):
        build_funding(
            store,
            ["CCCUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-02-02"),
            proxy=FakeFunding(tail).client(),
            mark_1h=no_marks(),
        )


def test_a_first_event_takes_its_archive_interval_or_8(tmp_path: Path) -> None:
    """DDD lists on a 4h schedule and its archive says so. EEE has mark klines but no funding
    archive: its events come from REST, which names no interval, so its first event reads the
    default of 8 hours."""

    ddd = schedule("DDDUSDT", "2024-01-15 04:00", "2024-02-01 20:00", 4)
    eee = schedule("EEEUSDT", "2024-02-01 04:00", "2024-02-01 20:00", 4)
    store = make_store(tmp_path / "raw", archives_of(ddd, ["2024-01"]))
    rest = FakeFunding([*ddd, *eee])

    frame = build_funding(
        store,
        ["DDDUSDT", "EEEUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-02-02"),
        proxy=rest.client(),
        mark_1h=marks_for({"EEEUSDT": hours("2024-02-01 00:00", "2024-02-01 23:00")}),
    )

    assert list(rows_of(frame, "DDDUSDT")["interval_hours"]) == expected_intervals(ddd, first=4.0)
    assert list(rows_of(frame, "EEEUSDT")["interval_hours"]) == [DEFAULT_INTERVAL_HOURS] + [4.0] * 4
    assert DEFAULT_INTERVAL_HOURS == 8.0


def test_a_window_finds_the_event_before_its_start(tmp_path: Path) -> None:
    """The first March event follows a 1h schedule that ended at 21:00 the day before: its
    interval is 3 hours, not the 4 its archive names. A build of March alone must agree with a
    full build, so the month before ``start`` is read for each symbol's previous event."""

    events = switching()
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01", "2024-02", "2024-03"]))

    def build(start: str) -> pd.DataFrame:
        return build_funding(
            store,
            ["AAAUSDT"],
            start=utc(start),
            end=utc("2024-03-02"),
            proxy=None,
            mark_1h=no_marks(),
        )

    full, march = build("2024-01-01"), build("2024-03-01")

    assert march.iloc[0]["hour"] == utc("2024-03-01 00:00")
    assert march.iloc[0]["interval_hours"] == 3.0
    inside = full[full["hour"] >= utc("2024-03-01")].reset_index(drop=True)
    pd.testing.assert_frame_equal(march, inside)
    mid = build("2024-02-20 21:00")  # from the middle of a month too
    pd.testing.assert_frame_equal(
        mid, full[full["hour"] >= utc("2024-02-20 21:00")].reset_index(drop=True)
    )
    assert mid.iloc[0]["interval_hours"] == 2.0


# --- build_funding: marks ------------------------------------------------------------------------


def test_a_rest_mark_is_preferred_over_the_1h_mark_open(tmp_path: Path) -> None:
    """Archive events take the 1h mark open at their floor hour. A REST event keeps its own
    ``markPrice`` when it is positive; when it is blank or zero, the 1h mark open stands in; with
    no 1h kline either, the mark is NaN (the engine falls back to the hour's open)."""

    january = schedule("BBBUSDT", "2024-01-31 00:00", "2024-01-31 16:00", 8)
    tail = [
        Event("BBBUSDT", utc("2024-02-01 00:00:00.005"), 1e-4, 8, "123.5"),
        Event("BBBUSDT", utc("2024-02-01 08:00:00.002"), -2.5e-5, 8, ""),
        Event("BBBUSDT", utc("2024-02-01 16:00:00.001"), 5e-5, 8, "0"),
        Event("BBBUSDT", utc("2024-02-02 00:00:00.004"), 7.5e-5, 8, ""),
    ]
    store = make_store(tmp_path / "raw", archives_of(january, ["2024-01"]))
    covered = hours("2024-01-31 00:00", "2024-02-01 23:00")  # no kline at Feb 2 00:00
    marks = marks_for({"BBBUSDT": covered})

    frame = build_funding(
        store,
        ["BBBUSDT"],
        start=utc("2024-01-31"),
        end=utc("2024-02-03"),
        proxy=FakeFunding(tail).client(),
        mark_1h=marks,
    )

    for event in january:
        row = at(frame, "BBBUSDT", str(event.hour))
        assert row["source"] == "monthly"
        assert row["mark_price"] == mark_open("BBBUSDT", event.hour)
    assert at(frame, "BBBUSDT", "2024-02-01 00:00")["mark_price"] == 123.5
    blank = at(frame, "BBBUSDT", "2024-02-01 08:00")
    assert blank["mark_price"] == mark_open("BBBUSDT", utc("2024-02-01 08:00"))
    zero = at(frame, "BBBUSDT", "2024-02-01 16:00")
    assert zero["mark_price"] == mark_open("BBBUSDT", utc("2024-02-01 16:00"))
    assert np.isnan(at(frame, "BBBUSDT", "2024-02-02 00:00")["mark_price"])
    assert int(frame["mark_price"].isna().sum()) == 1


def test_marks_must_be_the_build_mark_1h_shape(tmp_path: Path) -> None:
    store = make_store(tmp_path / "raw")
    bad = [
        no_marks().rename(columns={"open": "close"}),
        no_marks().astype({"open_time": "datetime64[ns, UTC]"}),
        pd.concat([marks_for({"BBBUSDT": hours("2024-01-01", "2024-01-01")})] * 2),
        marks_for({"BBBUSDT": hours("2024-01-01", "2024-01-02")}).assign(open=-1.0),
    ]
    for marks in bad:
        with pytest.raises(ValueError, match="mark"):
            build_funding(
                store,
                ["BBBUSDT"],
                start=utc("2024-01-01"),
                end=utc("2024-02-01"),
                proxy=None,
                mark_1h=marks,
            )
    assert MARK_1H_COLUMNS == (("open_time", "ts"), ("symbol", "str"), ("open", "f8"))


# --- build_funding: the canonical frame ----------------------------------------------------------


def test_the_frame_is_canonical_and_the_validator_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output is what ``datasets.validate_frame("funding", ...)`` accepts, and the builder
    itself runs that validator on it before returning."""

    events = [
        *schedule("BBBUSDT", "2024-01-01 00:00", "2024-01-03 16:00", 8),
        *schedule("AAAUSDT", "2024-01-01 00:00", "2024-01-03 20:00", 4),
    ]
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01"]))
    seen: list[str] = []
    real = funding_module.validate_frame

    def spy(name: str, frame: pd.DataFrame) -> pd.DataFrame:
        seen.append(name)
        return real(name, frame)

    monkeypatch.setattr(funding_module, "validate_frame", spy)
    frame = build_funding(
        store,
        ["BBBUSDT", "AAAUSDT", "BBBUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-01-04"),
        proxy=None,
        mark_1h=marks_for({"AAAUSDT": hours("2024-01-01", "2024-01-03 23:00")}),
    )

    assert seen == ["funding"]
    assert datasets.validate_frame("funding", frame) is frame
    assert list(frame.columns) == [column for column, _ in datasets.SPECS["funding"].columns]
    assert frame["funding_time"].dtype == TIMESTAMP and frame["hour"].dtype == TIMESTAMP
    assert frame["symbol"].dtype == STRING and frame["source"].dtype == STRING
    assert list(frame["symbol"]) == ["AAAUSDT"] * 18 + ["BBBUSDT"] * 9
    assert set(frame["source"]) == {"monthly"} and set(SOURCES) == {"monthly", "rest"}
    assert frame["mark_price"].notna().sum() == 18  # BBB has no mark klines here
    assert isinstance(frame.index, pd.RangeIndex)


def test_events_outside_the_window_are_dropped(tmp_path: Path) -> None:
    events = schedule("AAAUSDT", "2024-01-01 00:00", "2024-01-31 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01"]))

    frame = build_funding(
        store,
        ["AAAUSDT"],
        start=utc("2024-01-10 08:00"),
        end=utc("2024-01-12 08:00"),
        proxy=None,
        mark_1h=no_marks(),
    )

    assert list(frame["hour"]) == list(
        pd.date_range(utc("2024-01-10 08:00"), utc("2024-01-12 00:00"), freq="8h", unit="us")
    )


def test_bounds_are_whole_hours_in_order(tmp_path: Path) -> None:
    store = make_store(tmp_path / "raw")
    for start, end in (
        ("2024-01-01 00:30", "2024-02-01"),
        ("2024-01-01", "2024-02-01 00:00:00.005"),
        ("2024-02-01", "2024-02-01"),
        ("2024-02-01", "2024-01-01"),
    ):
        with pytest.raises(ValueError):
            build_funding(
                store, ["AAAUSDT"], start=utc(start), end=utc(end), proxy=None, mark_1h=no_marks()
            )
        with pytest.raises(ValueError):
            build_mark_1h(store, ["AAAUSDT"], start=utc(start), end=utc(end))


# --- build_funding: REST ------------------------------------------------------------------------


def test_months_before_the_first_archive_come_from_rest(tmp_path: Path) -> None:
    """ICPUSDT's mark klines start in May 2021, its funding archives in September 2022, and REST
    holds the events between. FFF has that shape: marks from January, archives from March. Only
    FFF's hole is asked for; GGG, archived from its first mark, is not."""

    fff = schedule("FFFUSDT", "2024-01-10 08:00", "2024-03-31 16:00", 8)
    ggg = schedule("GGGUSDT", "2024-01-10 08:00", "2024-03-31 16:00", 8)
    store = make_store(
        tmp_path / "raw",
        {**archives_of(fff, ["2024-03"]), **archives_of(ggg, ["2024-01", "2024-02", "2024-03"])},
    )
    marks = marks_for(
        {
            "FFFUSDT": hours("2024-01-10 00:00", "2024-03-31 23:00"),
            "GGGUSDT": hours("2024-01-10 00:00", "2024-03-31 23:00"),
        }
    )
    rest = FakeFunding([*fff, *ggg])

    frame = build_funding(
        store,
        ["FFFUSDT", "GGGUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-04-01"),
        proxy=rest.client(),
        mark_1h=marks,
    )

    assert rest.calls == [("FFFUSDT", utc("2024-01-01"), utc("2024-03-01"))]
    got = rows_of(frame, "FFFUSDT")
    assert list(got["funding_time"]) == [event.time for event in fff]
    early = got["hour"] < utc("2024-03-01")
    assert set(got.loc[early, "source"]) == {"rest"}
    assert set(got.loc[~early, "source"]) == {"monthly"}
    assert list(got["interval_hours"]) == [DEFAULT_INTERVAL_HOURS] + [8.0] * (len(fff) - 1)
    assert list(got["mark_price"]) == [mark_open("FFFUSDT", event.hour) for event in fff]
    assert set(rows_of(frame, "GGGUSDT")["source"]) == {"monthly"}


def test_a_month_missing_between_archives_comes_from_rest(tmp_path: Path) -> None:
    """MMM is archived for January and March, not February: REST is asked for February alone
    (LITUSDT's 2025-07..11 archives are missing this way)."""

    mmm = schedule("MMMUSDT", "2024-01-01 00:00", "2024-03-31 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(mmm, ["2024-01", "2024-03"]))
    rest = FakeFunding(mmm)

    frame = build_funding(
        store,
        ["MMMUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-04-01"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    assert rest.calls == [("MMMUSDT", utc("2024-02-01"), utc("2024-03-01"))]
    assert list(frame["funding_time"]) == [event.time for event in mmm]
    february = frame["funding_time"].dt.month == 2
    assert set(frame.loc[february, "source"]) == {"rest"}
    assert set(frame.loc[~february, "source"]) == {"monthly"}
    assert list(frame["interval_hours"]) == expected_intervals(mmm, first=8.0)


def test_the_tail_is_one_query_for_every_symbol(tmp_path: Path) -> None:
    """After the last archived month, REST is asked once, without a symbol; rows of symbols that
    were not requested are dropped."""

    january = [
        *schedule("AAAUSDT", "2024-01-01 00:00", "2024-01-31 16:00", 8),
        *schedule("BBBUSDT", "2024-01-01 00:00", "2024-01-31 20:00", 4),
    ]
    tail = [
        *schedule("AAAUSDT", "2024-02-01 00:00", "2024-02-02 16:00", 8, mark="50.5"),
        *schedule("BBBUSDT", "2024-02-01 00:00", "2024-02-02 20:00", 4, mark="60.5"),
        *schedule("ZZZUSDT", "2024-02-01 00:00", "2024-02-02 16:00", 8, mark="1.5"),
    ]
    store = make_store(tmp_path / "raw", archives_of(january, ["2024-01"]))
    rest = FakeFunding([*january, *tail])

    frame = build_funding(
        store,
        ["AAAUSDT", "BBBUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-02-03"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    assert rest.calls == [(None, utc("2024-02-01"), utc("2024-02-03"))]
    assert set(frame["symbol"]) == {"AAAUSDT", "BBBUSDT"}
    late = frame[frame["hour"] >= utc("2024-02-01")]
    assert len(late) == 6 + 12 and set(late["source"]) == {"rest"}
    assert set(late.loc[late["symbol"] == "AAAUSDT", "mark_price"]) == {50.5}
    assert at(frame, "BBBUSDT", "2024-02-01 00:00")["interval_hours"] == 4.0


def test_a_symbol_whose_archives_stop_early_is_asked_only_while_trading(tmp_path: Path) -> None:
    """HHH is archived through February (the horizon). LAG's and HOP's archives stop with
    January, both still trading: LAG settles at January's last 16:00, HOP's 1h schedule ends at
    21:00 and its 4h one starts at 00:00. REST is asked for their February. DEAD stopped in the
    middle of January: nothing after it is asked for, and the rows the all-symbol tail still lists
    for it (as Binance lists SXPUSDT's, months after its last archive) are dropped."""

    hhh = schedule("HHHUSDT", "2024-01-01 00:00", "2024-03-01 16:00", 8)
    lag = schedule("LAGUSDT", "2024-01-01 00:00", "2024-03-01 16:00", 8)
    hop = [
        *schedule("HOPUSDT", "2024-01-20 00:00", "2024-01-31 21:00", 1),
        *schedule("HOPUSDT", "2024-02-01 00:00", "2024-03-01 16:00", 4),
    ]
    dead = schedule("DEADUSDT", "2024-01-01 00:00", "2024-01-15 08:00", 8)
    phantom = schedule("DEADUSDT", "2024-03-01 00:00", "2024-03-01 16:00", 8, mark="0.000066")
    store = make_store(
        tmp_path / "raw",
        {
            **archives_of(hhh, ["2024-01", "2024-02"]),
            **archives_of(lag, ["2024-01"]),
            **archives_of(hop, ["2024-01"]),
            **archives_of(dead, ["2024-01"]),
        },
    )
    rest = FakeFunding([*hhh, *lag, *hop, *dead, *phantom])

    frame = build_funding(
        store,
        ["HHHUSDT", "LAGUSDT", "HOPUSDT", "DEADUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-03-02"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    assert sorted(rest.calls, key=str) == sorted(
        [
            ("HOPUSDT", utc("2024-02-01"), utc("2024-03-01")),
            ("LAGUSDT", utc("2024-02-01"), utc("2024-03-01")),
            (None, utc("2024-03-01"), utc("2024-03-02")),
        ],
        key=str,
    )
    assert list(rows_of(frame, "LAGUSDT")["funding_time"]) == [event.time for event in lag]
    assert list(rows_of(frame, "HOPUSDT")["funding_time"]) == [event.time for event in hop]
    assert at(frame, "HOPUSDT", "2024-02-01 00:00")["interval_hours"] == 3.0
    assert list(rows_of(frame, "HHHUSDT")["funding_time"]) == [event.time for event in hhh]
    assert list(rows_of(frame, "DEADUSDT")["funding_time"]) == [event.time for event in dead]


def test_a_symbol_archived_in_the_horizon_month_keeps_its_tail(tmp_path: Path) -> None:
    """OUT's settlements stop two days before the end of the horizon month (an outage), then
    resume. It is archived in the horizon month, so it is live: its tail is kept."""

    out = [
        *schedule("OUTUSDT", "2024-01-01 00:00", "2024-01-29 16:00", 8),
        *schedule("OUTUSDT", "2024-02-01 00:00", "2024-02-01 16:00", 8),
    ]
    store = make_store(tmp_path / "raw", archives_of(out, ["2024-01"]))
    rest = FakeFunding(out)

    frame = build_funding(
        store,
        ["OUTUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-02-02"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    assert rest.calls == [(None, utc("2024-02-01"), utc("2024-02-02"))]
    assert list(frame["funding_time"]) == [event.time for event in out]
    assert at(frame, "OUTUSDT", "2024-02-01 00:00")["interval_hours"] == 56.0


def test_a_stale_tail_is_asked_per_symbol(tmp_path: Path) -> None:
    """When the requested symbols' archives stop long before ``end``, an all-symbol query would
    page through every contract on the exchange; each still-trading symbol is asked instead."""

    old = schedule("OLDUSDT", "2024-01-01 00:00", "2024-06-30 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(old, ["2024-01"]))
    rest = FakeFunding(old)

    frame = build_funding(
        store,
        ["OLDUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-07-01"),
        proxy=rest.client(),
        mark_1h=no_marks(),
    )

    assert rest.calls == [("OLDUSDT", utc("2024-02-01"), utc("2024-07-01"))]
    assert list(frame["funding_time"]) == [event.time for event in old]


def test_an_unknown_symbol_keeps_its_hole_and_other_refusals_raise(tmp_path: Path) -> None:
    fff = schedule("FFFUSDT", "2024-01-10 08:00", "2024-02-29 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(fff, ["2024-02"]))
    marks = marks_for({"FFFUSDT": hours("2024-01-10 00:00", "2024-02-29 23:00")})

    def build(rest: FakeFunding, unfilled: list[UnfilledSpan] | None = None) -> pd.DataFrame:
        return build_funding(
            store,
            ["FFFUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-03-01"),
            proxy=rest.client(),
            mark_1h=marks,
            unfilled=unfilled,
        )

    unknown = FakeFunding(fff, invalid=["FFFUSDT"])
    unfilled: list[UnfilledSpan] = []
    frame = build(unknown, unfilled)
    assert len(unknown.calls) == 1
    assert list(frame["funding_time"]) == [event.time for event in fff if event.time.month == 2]
    assert set(frame["source"]) == {"monthly"}
    assert unfilled == [
        UnfilledSpan("FFFUSDT", utc("2024-01-01"), utc("2024-02-01"), "invalid_symbol")
    ]

    with pytest.raises(ProxyResponseError):
        build(FakeFunding(fff, broken=["FFFUSDT"]))
    with pytest.raises(ProxyResponseError):  # -1121 counts only on a 400, never on a 403
        build(FakeFunding(fff, forbidden=["FFFUSDT"]))


def test_without_a_proxy_only_the_archives_are_read(tmp_path: Path) -> None:
    events = switching()
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01", "2024-02"]))

    unfilled: list[UnfilledSpan] = []
    frame = build_funding(
        store,
        ["AAAUSDT", "FFFUSDT"],
        start=utc("2024-01-01"),
        end=utc("2024-03-02"),
        proxy=None,
        mark_1h=marks_for({"FFFUSDT": hours("2024-01-10 00:00", "2024-01-10 23:00")}),
        unfilled=unfilled,
    )

    assert set(frame["source"]) == {"monthly"}
    assert frame["hour"].max() == utc("2024-02-29 21:00")
    assert unfilled == [  # FFF has marks but no archive: its whole span; then the tail
        UnfilledSpan("FFFUSDT", utc("2024-01-01"), utc("2024-03-01"), "no_proxy"),
        UnfilledSpan("*", utc("2024-03-01"), utc("2024-03-02"), "no_proxy"),
    ]


def test_an_unavailable_proxy_raises_rather_than_leaving_holes(tmp_path: Path) -> None:
    events = schedule("AAAUSDT", "2024-01-01 00:00", "2024-02-01 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01"]))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    proxy = ProxyClient(transport=httpx.MockTransport(refuse), pace_seconds=0)
    proxy._sleep = lambda seconds: None  # the client's test seam: no real back-off

    with pytest.raises(ProxyUnavailableError):
        build_funding(
            store,
            ["AAAUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-02-02"),
            proxy=proxy,
            mark_1h=no_marks(),
        )


def test_archive_horizon_is_the_latest_archived_month(tmp_path: Path) -> None:
    hhh = schedule("HHHUSDT", "2024-01-01 00:00", "2024-03-01 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(hhh, ["2024-01", "2024-02"]))

    def horizon(symbols: list[str], start: str, end: str) -> str | None:
        return archive_horizon(store, symbols, start=utc(start), end=utc(end))

    assert horizon(["HHHUSDT"], "2024-01-01", "2024-04-01") == "2024-02"
    assert horizon(["HHHUSDT"], "2024-01-01", "2024-02-01") == "2024-01"
    assert horizon(["HHHUSDT"], "2024-03-01", "2024-04-01") == "2024-02"  # the month before
    assert horizon(["HHHUSDT"], "2024-05-01", "2024-06-01") is None
    assert horizon(["ZZZUSDT"], "2024-01-01", "2024-04-01") is None


# --- relistings (ruling R-FUNDING-RELIST) ------------------------------------------------------


def relisting_market() -> tuple[list[Event], dict[str, object]]:
    """Five tickers, with ``settlements.json`` as Task 7 writes it.

    - PPP (the PUMP shape): the old contract settles 4-hourly past its settlement, to Jan 20 08:00;
      the new one first settles at Feb 10 08:00, an hour after it resumes.
    - AAA (the AIA shape): the new contract settles at Feb 20 07:00 (archive interval 1) and 08:00
      (archive 4), before its first traded bar at 11:00; then 4-hourly.
    - CCC (the ICP shape): settlements never stop across its relisting. A 56 h halt before its
      settlement keeps its gap. The new contract settles at the very instant it resumes, on a 4h
      schedule: that first event at or after ``resumed_at`` takes its archive's 4, not the 8 h gap.
    - RRR: one stray settlement on Feb 20 after its delisting (as Binance lists SXP's) keeps its
      gap; relisted on March 1, its new contract's settlements come from the REST tail.
    - HHH: a 3-day halt that is no relisting, so its gap stands; its settlement is a bare instant.
    - PPP's second interval never resumes, and DEAD is not requested: neither resets anything.
    """

    aaa_new = [
        Event("AAAUSDT", utc("2024-02-20 07:00"), 1.25e-5, 1),
        Event("AAAUSDT", utc("2024-02-20 08:00:00.001"), 5e-5, 4),
        *schedule("AAAUSDT", "2024-02-20 12:00", "2024-03-31 20:00", 4),
    ]
    events = [
        *schedule("PPPUSDT", "2024-01-01 00:00", "2024-01-20 08:00", 4),
        *schedule("PPPUSDT", "2024-02-10 08:00", "2024-03-31 20:00", 4),
        *schedule("AAAUSDT", "2024-01-01 00:00", "2024-01-11 12:00", 1),
        *aaa_new,
        *schedule("CCCUSDT", "2024-01-01 00:00", "2024-01-05 16:00", 8),
        *schedule("CCCUSDT", "2024-01-08 00:00", "2024-02-15 00:00", 8),
        Event("CCCUSDT", utc("2024-02-15 08:00"), 5e-5, 4),
        *schedule("CCCUSDT", "2024-02-15 12:00", "2024-03-31 20:00", 4),
        *schedule("RRRUSDT", "2024-01-01 00:00", "2024-02-05 08:00", 8),
        Event("RRRUSDT", utc("2024-02-20 00:00"), 1e-4, 8),
        *schedule("RRRUSDT", "2024-03-01 04:00", "2024-03-31 20:00", 4),
        *schedule("HHHUSDT", "2024-01-01 00:00", "2024-02-10 16:00", 8),
        *schedule("HHHUSDT", "2024-02-14 00:00", "2024-03-31 16:00", 8),
    ]
    settlements = {
        "PPPUSDT": [
            (utc("2024-01-15 09:00"), utc("2024-02-10 07:00")),
            (utc("2024-03-31 21:00"), None),
        ],
        "AAAUSDT": [(utc("2024-01-11 12:15"), utc("2024-02-20 11:00"))],
        "CCCUSDT": [(utc("2024-01-20 09:00"), utc("2024-02-15 08:00"))],
        "RRRUSDT": [(utc("2024-02-05 09:00"), utc("2024-03-01 03:00"))],
        "HHHUSDT": utc("2024-03-31 20:00"),
        "DEADUSDT": [(utc("2024-01-05 09:00"), None)],
    }
    return events, settlements


def build_relisting_market(
    tmp_path: Path, *, settlements: Mapping | None, start: str = "2024-01-01"
) -> pd.DataFrame:
    events, _ = relisting_market()
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01", "2024-02"]))
    return build_funding(
        store,
        ["PPPUSDT", "AAAUSDT", "CCCUSDT", "RRRUSDT", "HHHUSDT"],
        start=utc(start),
        end=utc("2024-04-01"),
        proxy=FakeFunding(events).client(),
        mark_1h=no_marks(),
        settlements=settlements,
    )


def test_a_relisted_contracts_first_settlement_takes_its_archive_interval(tmp_path: Path) -> None:
    """Ruling R-FUNDING-RELIST: the first settlement of a relisted contract does not carry the gap
    across the delisting (PUMP 504 h, AIA 955 h, LIT 4500 h in the canonical build)."""

    _, settlements = relisting_market()

    frame = build_relisting_market(tmp_path, settlements=settlements)

    assert at(frame, "PPPUSDT", "2024-02-10 08:00")["interval_hours"] == 4.0  # not 504
    assert at(frame, "AAAUSDT", "2024-02-20 07:00")["interval_hours"] == 1.0  # not 955
    assert at(frame, "AAAUSDT", "2024-02-20 08:00")["interval_hours"] == 1.0  # its own gap
    assert at(frame, "AAAUSDT", "2024-02-20 12:00")["interval_hours"] == 4.0  # first after resuming
    rrr = at(frame, "RRRUSDT", "2024-03-01 04:00")
    assert rrr["source"] == "rest" and rrr["interval_hours"] == DEFAULT_INTERVAL_HOURS
    assert at(frame, "CCCUSDT", "2024-01-08 00:00")["interval_hours"] == 56.0  # a halt before it
    assert at(frame, "CCCUSDT", "2024-02-15 08:00")["interval_hours"] == 4.0  # at resumed_at
    assert at(frame, "CCCUSDT", "2024-02-15 12:00")["interval_hours"] == 4.0
    assert at(frame, "HHHUSDT", "2024-02-14 00:00")["interval_hours"] == 80.0  # no relisting
    assert at(frame, "RRRUSDT", "2024-02-20 00:00")["interval_hours"] == 352.0  # a stray, kept
    long = frame[frame["interval_hours"] > RELIST_GAP / HOUR]
    assert list(long["symbol"]) == ["CCCUSDT", "HHHUSDT", "RRRUSDT"]
    assert RELIST_GAP == pd.Timedelta(days=1)

    # without Task 7's settlements, the gaps across the delistings stand
    bare = build_relisting_market(tmp_path / "bare", settlements=None)
    assert at(bare, "PPPUSDT", "2024-02-10 08:00")["interval_hours"] == 504.0
    assert at(bare, "AAAUSDT", "2024-02-20 07:00")["interval_hours"] == 955.0
    assert at(bare, "RRRUSDT", "2024-03-01 04:00")["interval_hours"] == 244.0
    changed = frame["interval_hours"].to_numpy() != bare["interval_hours"].to_numpy()
    assert at(bare, "CCCUSDT", "2024-02-15 08:00")["interval_hours"] == 8.0
    assert sorted(map(tuple, frame.loc[changed, ["symbol", "hour"]].astype(str).to_numpy())) == [
        ("AAAUSDT", "2024-02-20 07:00:00+00:00"),
        ("CCCUSDT", "2024-02-15 08:00:00+00:00"),
        ("PPPUSDT", "2024-02-10 08:00:00+00:00"),
        ("RRRUSDT", "2024-03-01 04:00:00+00:00"),
    ]


def test_settlement_life_keys_change_nothing(tmp_path: Path) -> None:
    """After Task 7's ``lives`` split, ``settlements.json`` keeps every plain ticker's intervals
    and adds ``<SYM>@<YYYYMMDD>`` keys for earlier lives. Funding is built on the archives' plain
    tickers, so those keys name no event: the output equals the plain-only build."""

    _, settlements = relisting_market()
    lives = {
        "PPPUSDT@20240115": [settlements["PPPUSDT"][0]],
        "AAAUSDT@20240111": settlements["AAAUSDT"],
        "CCCUSDT@20240120": settlements["CCCUSDT"],
        "RRRUSDT@20240205": settlements["RRRUSDT"],
    }

    plain = build_relisting_market(tmp_path / "plain", settlements=settlements)
    both = build_relisting_market(tmp_path / "both", settlements={**settlements, **lives})

    pd.testing.assert_frame_equal(both, plain)
    assert not any("@" in symbol for symbol in both["symbol"].unique())


def test_a_relisting_window_agrees_with_the_full_build(tmp_path: Path) -> None:
    _, settlements = relisting_market()
    full = build_relisting_market(tmp_path / "full", settlements=settlements)
    for start in ("2024-02-20 00:00", "2024-02-10 08:00", "2024-03-01 04:00"):
        window = build_relisting_market(tmp_path / start[:10], settlements=settlements, start=start)
        expected = full[full["hour"] >= utc(start)].reset_index(drop=True)
        pd.testing.assert_frame_equal(window, expected)


def test_a_settlement_must_resume_after_it_settles(tmp_path: Path) -> None:
    events = schedule("PPPUSDT", "2024-01-01 00:00", "2024-01-31 16:00", 8)
    store = make_store(tmp_path / "raw", archives_of(events, ["2024-01"]))
    backwards = {"PPPUSDT": [(utc("2024-01-20 09:00"), utc("2024-01-20 09:00"))]}

    with pytest.raises(ValueError, match="PPPUSDT"):
        build_funding(
            store,
            ["PPPUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-02-01"),
            proxy=None,
            mark_1h=no_marks(),
            settlements=backwards,
        )


# --- build_mark_1h ------------------------------------------------------------------------------


def mark_archives(spans: Mapping[str, pd.DatetimeIndex]) -> dict[ArchiveKey, str]:
    out: dict[ArchiveKey, str] = {}
    for symbol, index in spans.items():
        for period, group in pd.Series(index, index=index).groupby(index.strftime("%Y-%m")):
            out[ArchiveKey(MARK, symbol, str(period))] = mark_csv(symbol, group.index)
    return out


def test_build_mark_1h_reads_the_mark_archives(tmp_path: Path) -> None:
    spans = {
        "BBBUSDT": hours("2024-01-01 00:00", "2024-02-29 23:00"),
        "AAAUSDT": hours("2024-01-20 05:00", "2024-02-15 23:00"),
    }
    store = make_store(tmp_path / "raw", marks=mark_archives(spans))

    marks = build_mark_1h(
        store, ["BBBUSDT", "AAAUSDT", "CCCUSDT"], start=utc("2024-01-15"), end=utc("2024-02-10")
    )

    expected = marks_for(
        {
            symbol: index[(index >= utc("2024-01-15")) & (index < utc("2024-02-10"))]
            for symbol, index in spans.items()
        }
    )
    pd.testing.assert_frame_equal(marks, expected)
    assert [column for column, _ in MARK_1H_COLUMNS] == list(marks.columns)


def test_build_mark_1h_refuses_a_bar_off_the_hour_or_outside_its_month(tmp_path: Path) -> None:
    good = mark_csv("AAAUSDT", hours("2024-01-01", "2024-01-01 02:00"))
    off = good.replace(str(ms(utc("2024-01-01 01:00"))), str(ms(utc("2024-01-01 01:30"))), 1)
    outside = mark_csv("AAAUSDT", hours("2024-01-31 23:00", "2024-02-01 00:00"))
    for name, text in (("off", off), ("outside", outside)):
        store = make_store(tmp_path / name, marks={ArchiveKey(MARK, "AAAUSDT", "2024-01"): text})
        with pytest.raises(ValueError, match="AAAUSDT"):
            build_mark_1h(store, ["AAAUSDT"], start=utc("2024-01-01"), end=utc("2024-03-01"))


# --- settled_end --------------------------------------------------------------------------------


def test_settled_end_is_the_hour_after_the_last_settled_hour() -> None:
    assert SETTLE_MARGIN == pd.Timedelta(minutes=5)
    assert settled_end(utc("2026-10-04 06:04:59")) == utc("2026-10-04 06:00")
    assert settled_end(utc("2026-10-04 06:05")) == utc("2026-10-04 07:00")
    assert settled_end(utc("2026-10-04 06:59:59.999999")) == utc("2026-10-04 07:00")
    now = settled_end()
    assert now == now.floor("h") and now.tzinfo is not None


# --- the CLI ------------------------------------------------------------------------------------


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v9_build.py"
    spec = importlib.util.spec_from_file_location("top40v9_build_funding_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli_inputs(tmp_path: Path) -> tuple[Path, Path, list[Event]]:
    events = switching()
    raw = tmp_path / "raw"
    spans = {"AAAUSDT": hours("2024-01-01 00:00", "2024-02-29 23:00")}
    make_store(raw, archives_of(events, ["2024-01", "2024-02"]), marks=mark_archives(spans))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["AAAUSDT"]}))
    return raw, symbols, events


def run_cli(
    tmp_path: Path,
    raw: Path,
    symbols: Path,
    *extra: str,
    proxy_factory: Callable[[], ProxyClient] | None = None,
) -> tuple[ModuleType, int]:
    cli = load_cli()
    assert "funding" in cli.COMMANDS
    if proxy_factory is not None:
        cli.ProxyClient = proxy_factory  # the proxy the CLI would reach on 127.0.0.1:8000
    code = cli.main(
        [
            "funding",
            "--root",
            str(raw),
            "--out",
            str(tmp_path / "canonical"),
            "--symbols-file",
            str(symbols),
            "--start",
            "2024-01-01",
            *(["--no-rest"] if proxy_factory is None else []),
            "--log",
            str(tmp_path / "funding.log"),
            *extra,
        ]
    )
    return cli, code


def test_cli_funding_writes_the_canonical_frame_and_its_report(tmp_path: Path) -> None:
    raw, symbols, events = cli_inputs(tmp_path)

    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01", "--no-settlements")

    assert code == 0
    out = tmp_path / "canonical"
    frame = pd.read_parquet(out / "funding.parquet")
    datasets.validate_frame("funding", frame)
    february = [event for event in events if event.time.month < 3]
    assert list(frame["funding_time"]) == [event.time for event in february]
    assert list(frame["mark_price"]) == [mark_open("AAAUSDT", event.hour) for event in february]
    report = json.loads((out / "funding_report.json").read_text())
    assert report["rows"]["funding"] == len(frame)
    assert report["rows"]["by_source"] == {"monthly": len(frame)}
    assert report["symbols"]["with_events"] == 1
    assert report["mark_price"]["nan"] == 0
    histogram = {float(k): v for k, v in report["interval_hours"].items()}
    assert histogram == dict(Counter(expected_intervals(february, first=8.0)))
    assert histogram == {1.0: 215, 2.0: 1, 4.0: 63, 8.0: 122}
    assert report["long_intervals"] == [] and report["rest_holes"] == {}
    assert report["rest_tail"]["events"] == 0 and report["archive_horizon"] == "2024-02"
    assert report["window"] == {
        "start": "2024-01-01T00:00:00+00:00",
        "end": "2024-03-01T00:00:00+00:00",
    }
    assert report["outputs"]["funding.parquet"]["rows"] == len(frame)
    assert report["rest"] is False
    assert report["settlements"] is None  # --no-settlements
    assert report["rest_holes_unfilled"] == []


def test_cli_funding_reads_the_tail_through_one_proxy_client(tmp_path: Path) -> None:
    raw, symbols, events = cli_inputs(tmp_path)
    rest = FakeFunding([event for event in events if event.time.month == 3])
    made: list[ProxyClient] = []

    def factory() -> ProxyClient:
        made.append(rest.client())
        return made[-1]

    _, code = run_cli(
        tmp_path, raw, symbols, "--end", "2024-03-02", "--no-settlements", proxy_factory=factory
    )

    assert code == 0 and len(made) == 1
    frame = pd.read_parquet(tmp_path / "canonical" / "funding.parquet")
    assert list(frame["funding_time"]) == [event.time for event in events]
    report = json.loads((tmp_path / "canonical" / "funding_report.json").read_text())
    assert report["rows"]["by_source"] == {"monthly": len(events) - 6, "rest": 6}
    assert report["rest_tail"]["events"] == 6
    assert report["rest"] is True


def test_cli_funding_reads_task_7s_settlements(tmp_path: Path) -> None:
    """``<out>/settlements.json`` is read by default (ruling R-FUNDING-RELIST); a ``--settlements``
    file that does not exist stops the build."""

    events, settlements = relisting_market()
    raw = tmp_path / "raw"
    make_store(raw, archives_of(events, ["2024-01", "2024-02"]))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["PPPUSDT", "AAAUSDT"]}))
    out = tmp_path / "canonical"
    written = write_settlements(out, settlements)

    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01")

    assert code == 0
    frame = pd.read_parquet(out / "funding.parquet")
    assert at(frame, "PPPUSDT", "2024-02-10 08:00")["interval_hours"] == 4.0
    assert at(frame, "AAAUSDT", "2024-02-20 07:00")["interval_hours"] == 1.0
    report = json.loads((out / "funding_report.json").read_text())
    assert report["settlements"]["relisted"] == ["AAAUSDT", "PPPUSDT"]  # the requested ones
    assert report["settlements"]["keys"] == len(written)
    assert report["settlements"]["path"] == str((out / "settlements.json").resolve())
    assert report["long_intervals"] == []

    missing = str(tmp_path / "missing.json")
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01", "--settlements", missing)
    assert code == 2


def write_settlements(out: Path, settlements: Mapping[str, object]) -> dict[str, object]:
    """``settlements`` as Task 7's ``settlements.json`` in ``out``; returns the JSON written."""

    written = {
        symbol: value.isoformat()
        if isinstance(value, pd.Timestamp)
        else [[a.isoformat(), None if b is None else b.isoformat()] for a, b in value]
        for symbol, value in settlements.items()
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "settlements.json").write_text(json.dumps(written))
    return written


def nothing_written(tmp_path: Path) -> bool:
    out = tmp_path / "canonical"
    return not any((out / name).exists() for name in ("funding.parquet", "funding_report.json"))


def test_cli_funding_refuses_without_settlements(tmp_path: Path) -> None:
    """R-BARS-REBUILD-SAFETY parity: without ``<out>/settlements.json`` (or ``--settlements``),
    and without ``--no-settlements``, the build refuses and writes nothing."""

    raw, symbols, _ = cli_inputs(tmp_path)

    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01")

    assert code == 2 and nothing_written(tmp_path)


def test_cli_funding_refuses_an_interval_over_8_hours(tmp_path: Path) -> None:
    """Exit 3, nothing written, when an interval over 8 hours is left after the relisting resets:
    a relisting the build was not told about (``--no-settlements``), or a long halt."""

    events, settlements = relisting_market()
    raw = tmp_path / "raw"
    make_store(raw, archives_of(events, ["2024-01", "2024-02"]))
    symbols = tmp_path / "candidates.json"

    symbols.write_text(json.dumps({"symbols": ["PPPUSDT"]}))  # its 504 h gap stands
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01", "--no-settlements")
    assert code == 3 and nothing_written(tmp_path)

    write_settlements(tmp_path / "canonical", settlements)
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01")
    assert code == 0  # with the settlements, PPP's relisting is reset

    (tmp_path / "canonical" / "funding.parquet").unlink()
    (tmp_path / "canonical" / "funding_report.json").unlink()
    symbols.write_text(json.dumps({"symbols": ["HHHUSDT"]}))  # an 80 h halt, no relisting
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-03-01")
    assert code == 3 and nothing_written(tmp_path)


def test_cli_funding_exits_2_when_the_proxy_is_unavailable(tmp_path: Path) -> None:
    raw, symbols, _ = cli_inputs(tmp_path)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    def refusing_client() -> ProxyClient:
        client = ProxyClient(transport=httpx.MockTransport(refuse), pace_seconds=0)
        client._sleep = lambda seconds: None  # the client's test seam: no real back-off
        return client

    def no_client() -> ProxyClient:
        raise ProxyUnavailableError("the proxy is down")

    for factory in (refusing_client, no_client):
        _, code = run_cli(
            tmp_path, raw, symbols, "--end", "2024-03-02", "--no-settlements", proxy_factory=factory
        )
        assert code == 2 and nothing_written(tmp_path)


def test_cli_funding_reports_the_holes_it_could_not_fill(tmp_path: Path) -> None:
    """A hole REST answers ``400 -1121`` for is listed in the report, not only in the log."""

    fff = schedule("FFFUSDT", "2024-01-10 08:00", "2024-02-29 16:00", 8)
    raw = tmp_path / "raw"
    spans = {"FFFUSDT": hours("2024-01-10 00:00", "2024-02-29 23:00")}
    make_store(raw, archives_of(fff, ["2024-02"]), marks=mark_archives(spans))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["FFFUSDT"]}))
    rest = FakeFunding(fff, invalid=["FFFUSDT"])

    _, code = run_cli(
        tmp_path, raw, symbols, "--end", "2024-03-01", "--no-settlements", proxy_factory=rest.client
    )

    assert code == 0
    report = json.loads((tmp_path / "canonical" / "funding_report.json").read_text())
    assert report["rest_holes_unfilled"] == [
        {
            "symbol": "FFFUSDT",
            "start": "2024-01-01T00:00:00+00:00",
            "end": "2024-02-01T00:00:00+00:00",
            "reason": "invalid_symbol",
        }
    ]


def test_cli_funding_refuses_an_end_that_has_not_settled(tmp_path: Path) -> None:
    """``--no-settlements``, so that the end check, not the missing settlements file, refuses."""

    raw, symbols, _ = cli_inputs(tmp_path)

    _, code = run_cli(tmp_path, raw, symbols, "--end", "2100-01-01", "--no-settlements")

    assert code == 2 and nothing_written(tmp_path)


# The gate sees raw archive intervals before lifecycle/snapshot discard the same rows.
def interval_gate_bars(symbol: str, stamps: Sequence[str], *, zero: Sequence[str] = ()):
    from tests.tournament.v9_fixtures import fixture_frames

    template = fixture_frames(n_symbols=10, weeks=8)["bars_1h"].iloc[[0]]
    frame = pd.concat([template] * len(stamps), ignore_index=True)
    frame["open_time"] = pd.DatetimeIndex([utc(stamp) for stamp in stamps], dtype=TIMESTAMP)
    frame["symbol"] = pd.array([symbol] * len(stamps), dtype=STRING)
    no_trade = frame["open_time"].isin([utc(stamp) for stamp in zero])
    for column in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        frame.loc[no_trade, column] = 0.0
    frame.loc[no_trade, "trades"] = 0
    return datasets.validate_frame("bars_1h", frame)


def interval_gate_events(symbol: str, stamps: Sequence[str]):
    from tests.tournament.v9_fixtures import fixture_frames

    template = fixture_frames(n_symbols=10, weeks=8)["funding"].iloc[[0]]
    frame = pd.concat([template] * len(stamps), ignore_index=True)
    frame["funding_time"] = pd.DatetimeIndex([utc(stamp) for stamp in stamps], dtype=TIMESTAMP)
    frame["hour"] = frame["funding_time"].dt.floor("h")
    frame["symbol"] = pd.array([symbol] * len(stamps), dtype=STRING)
    frame["interval_hours"] = 80.0
    return datasets.validate_frame("funding", frame)


@pytest.mark.parametrize(
    ("stamp", "reason"),
    [
        ("2024-01-09 23:00", "before_first_bar"),
        ("2024-01-10 00:00:00.005", None),
        ("2024-01-11 12:00", None),  # temporary bar gap inside the same life
        ("2024-01-12 23:00:00.047", None),
        ("2024-01-13 00:00", "after_last_real_bar"),
        ("2024-01-14 00:00", "after_last_real_bar"),  # zero-volume trailing stub
    ],
)
def test_long_funding_gate_uses_inclusive_life_bounds(stamp, reason):
    bars = interval_gate_bars(
        "AAAUSDT",
        ["2024-01-10 00:00", "2024-01-12 23:00", "2024-01-14 00:00"],
        zero=["2024-01-14 00:00"],
    )
    events = interval_gate_events("AAAUSDT", [stamp])
    original = events.copy(deep=True)
    blocking, excluded = funding_module.blocking_long_intervals(events, bars=bars, settlements={})
    assert len(blocking) == int(reason is None)
    assert [row["reason"] for row in excluded] == ([] if reason is None else [reason])
    pd.testing.assert_frame_equal(events, original)
    if reason is None:
        assert blocking["interval_hours"].tolist() == [80.0]


def test_long_funding_gate_uses_the_first_bar_including_zero_volume():
    bars = interval_gate_bars(
        "AAAUSDT", ["2024-01-10 00:00", "2024-01-12 00:00"], zero=["2024-01-10 00:00"]
    )
    blocking, excluded = funding_module.blocking_long_intervals(
        interval_gate_events("AAAUSDT", ["2024-01-10 00:00"]), bars=bars, settlements={}
    )
    assert len(blocking) == 1 and excluded == []


def test_long_funding_gate_matches_each_relisted_life_and_exact_settlements():
    bars = interval_gate_bars(
        "AAAUSDT", ["2024-01-01 00:00", "2024-01-01 08:00", "2024-01-10 10:00", "2024-01-11 03:00"]
    )
    events = interval_gate_events(
        "AAAUSDT",
        [
            "2024-01-01 16:00",
            "2024-01-02 09:00",
            "2024-01-10 03:00",
            "2024-01-10 10:00",
            "2024-01-11 03:00:00.001",
            "2024-01-12 03:00",
        ],
    )
    settlements = {
        "AAAUSDT": [
            (utc("2024-01-02 09:00"), utc("2024-01-10 03:00")),
            (utc("2024-01-12 03:00"), None),
        ]
    }
    blocking, excluded = funding_module.blocking_long_intervals(
        events, bars=bars, settlements=settlements
    )
    assert blocking["symbol"].tolist() == ["AAAUSDT@20240110"] * 2
    assert blocking["hour"].tolist() == [utc("2024-01-10 10:00"), utc("2024-01-11 03:00")]
    assert [row["reason"] for row in excluded] == [
        "after_last_real_bar",
        "settled_gap",
        "before_first_bar",
        "after_final",
    ]


@pytest.mark.parametrize("missing", ["file", "ticker", "new-life"])
def test_long_funding_gate_retains_strict_behavior_without_bar_evidence(missing):
    events = interval_gate_events("AAAUSDT", ["2024-01-20 00:00"])
    bars = (
        None
        if missing == "file"
        else interval_gate_bars(
            "BBBUSDT" if missing == "ticker" else "AAAUSDT",
            ["2024-01-01 00:00", "2024-01-02 00:00"],
        )
    )
    settlements = {"AAAUSDT": [(utc("2024-01-03 00:00"), utc("2024-01-10 00:00"))]}
    if missing != "new-life":
        settlements = {"AAAUSDT": [(utc("2024-01-03 00:00"), None)]}
    blocking, excluded = funding_module.blocking_long_intervals(
        events, bars=bars, settlements=settlements
    )
    assert len(blocking) == 1 and excluded == []


def test_cli_scoped_funding_keeps_sources_and_snapshot_discards_prelaunch_intervals(tmp_path):
    from tests.tournament.v9_fixtures import fixture_facts, fixture_frames, write_canonical

    from crypto_trade.tournament.v9.snapshot import build_generation

    facts = fixture_facts(n_symbols=10, weeks=8)
    frames = fixture_frames(n_symbols=10, weeks=8)
    late = max(facts.listings, key=facts.listings.get)
    gone = facts.terminated
    events = [
        Event(late, utc("2021-01-04"), 0.0001, 8),
        *schedule(late, "2021-02-01", "2021-02-28 16:00", 8),
        Event(gone, facts.start, 0.0001, 8),
        Event(gone, utc("2021-02-28"), 0.0001, 8),
    ]
    raw = tmp_path / "raw"
    make_store(raw, archives_of(events, ["2021-01", "2021-02"]))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": sorted({late, gone})}))
    canonical = write_canonical(tmp_path / "canonical", frames)
    write_settlements(canonical, {gone: [(facts.last_real_bar + HOUR, None)]})
    # This synthetic canonical fixture now provides the input-byte envelope that a real
    # lifecycle stage writes. It asserts no production classification or readiness.
    lifecycle_outputs = {
        name: {"sha256": hashlib.sha256((canonical / name).read_bytes()).hexdigest()}
        for name in ("contracts.parquet", "settlements.json")
    }
    (canonical / "lifecycle_report.json").write_text(
        json.dumps(
            {"status": 0, "inputs": {"synthetic_fixture": True}, "outputs": lifecycle_outputs}
        )
    )
    original_archives = {path: path.read_bytes() for path in raw.glob("funding_monthly/*/*.zip")}
    _, code = run_cli(tmp_path, raw, symbols, "--start", "2021-01-01", "--end", "2021-03-01")
    assert code == 0
    funding_path = canonical / "funding.parquet"
    raw_bytes = funding_path.read_bytes()
    canonical_funding = pd.read_parquet(funding_path)
    assert len(canonical_funding[canonical_funding["interval_hours"] > 8]) == 1
    report = json.loads((canonical / "funding_report.json").read_text())
    assert len(report["long_intervals"]) == 1
    gate = report["long_interval_gate"]
    assert gate["raw_long_intervals"] == 1 and gate["blocking_long_intervals"] == 0
    assert {row["reason"] for row in gate["excluded"]} == {"before_first_bar"}
    assert {row["reason"] for row in report["life_scope"]["excluded_raw_rows"]} == {"after_final"}
    assert not (
        (canonical_funding["symbol"] == gone)
        & (canonical_funding["funding_time"] >= facts.last_real_bar + HOUR)
    ).any()
    assert all(path.read_bytes() == data for path, data in original_archives.items())
    assert (
        gate["bars"]["sha256"]
        == hashlib.sha256((canonical / "bars_1h.parquet").read_bytes()).hexdigest()
    )
    generation_id = build_generation(canonical, tmp_path / "gen", start=facts.start, end=facts.end)
    frozen = pd.read_parquet(tmp_path / "gen" / generation_id / "funding.parquet")
    assert not ((frozen["symbol"] == late) & (frozen["hour"] < facts.listings[late])).any()
    assert not ((frozen["symbol"] == gone) & (frozen["hour"] > facts.last_real_bar)).any()
    assert (frozen["interval_hours"] <= 8).all()
    assert funding_path.read_bytes() == raw_bytes


def test_long_funding_at_resumption_with_a_bar_stays_blocking():
    bars = interval_gate_bars("AAAUSDT", ["2024-01-01", "2024-01-10 03:00", "2024-01-11"])
    blocking, excluded = funding_module.blocking_long_intervals(
        interval_gate_events("AAAUSDT", ["2024-01-10 03:00:00.005"]),
        bars=bars,
        settlements={"AAAUSDT": [(utc("2024-01-02"), utc("2024-01-10 03:00"))]},
    )
    assert len(blocking) == 1 and blocking["interval_hours"].iloc[0] == 80
    assert excluded == []


def test_long_funding_does_not_treat_corrupt_bars_as_an_exemption():
    bars = interval_gate_bars("AAAUSDT", ["2024-01-01", "2024-01-02"])
    with pytest.raises(datasets.DatasetError):
        funding_module.blocking_long_intervals(
            interval_gate_events("AAAUSDT", ["2024-01-20"]),
            bars=bars.drop(columns=["volume"]),
            settlements={},
        )


def test_cli_genuine_long_funding_halt_blocks_despite_a_missing_same_hour_bar(tmp_path):
    events = [
        *schedule("AAAUSDT", "2024-01-01", "2024-01-01 08:00", 8),
        *schedule("AAAUSDT", "2024-01-04 16:00", "2024-01-05 16:00", 8),
    ]
    raw = tmp_path / "raw"
    make_store(raw, archives_of(events, ["2024-01"]))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["AAAUSDT"]}))
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    bars = interval_gate_bars("AAAUSDT", ["2024-01-01", "2024-01-06"])
    bars.to_parquet(canonical / "bars_1h.parquet", index=False)
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-02-01", "--no-settlements")
    assert code == 3 and nothing_written(tmp_path)
    assert "80 h" in (tmp_path / "funding.log").read_text()


def test_cli_funding_gate_receipt_identifies_the_exact_bar_bytes_read(tmp_path, monkeypatch):
    events = [
        Event("AAAUSDT", utc("2024-01-01"), 0.0001, 8),
        *schedule("AAAUSDT", "2024-01-09", "2024-01-09 16:00", 8),
    ]
    raw = tmp_path / "raw"
    make_store(raw, archives_of(events, ["2024-01"]))
    symbols = tmp_path / "candidates.json"
    symbols.write_text(json.dumps({"symbols": ["AAAUSDT"]}))
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    bars_path = canonical / "bars_1h.parquet"
    interval_gate_bars("AAAUSDT", ["2024-01-10", "2024-01-11"]).to_parquet(bars_path, index=False)
    expected = hashlib.sha256(bars_path.read_bytes()).hexdigest()
    original_read = pd.read_parquet
    replaced = []

    def replace_after_read(source, *args, **kwargs):
        frame = original_read(source, *args, **kwargs)
        if isinstance(source, io.BytesIO):
            # These different bounds would make the same long interval blocking.
            interval_gate_bars("AAAUSDT", ["2024-01-01", "2024-01-11"]).to_parquet(
                bars_path, index=False
            )
            replaced.append(True)
        return frame

    monkeypatch.setattr(pd, "read_parquet", replace_after_read)
    _, code = run_cli(tmp_path, raw, symbols, "--end", "2024-02-01", "--no-settlements")
    assert code == 0 and replaced == [True]
    assert hashlib.sha256(bars_path.read_bytes()).hexdigest() != expected
    report = json.loads((canonical / "funding_report.json").read_text())
    assert report["long_interval_gate"]["bars"]["sha256"] == expected
    assert report["long_interval_gate"]["excluded"][0]["reason"] == "before_first_bar"
