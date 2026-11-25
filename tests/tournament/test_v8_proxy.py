"""The V8 proxy client: every fapi read goes through 127.0.0.1:8000 and survives its refusals.

Every test drives the real client through ``httpx.MockTransport``, except one that connects to a
closed local port, so the HTTP layer exercised is the one production uses. The mock endpoints
answer the way Binance does: klines and funding ascending from ``startTime``, the first ``limit``
rows only. openInterestHist answers adversarially (the *last* ``limit`` rows), so the windowing is
shown to be safe whichever end Binance anchors on.

Time never really passes: a fake monotonic clock advances only when the client sleeps, and the wall
clock is pinned, so every wait the client takes is visible in ``Clock.sleeps``.
"""

from __future__ import annotations

import math
import socket
from collections.abc import Callable
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.acquire import proxy
from crypto_trade.tournament.v8.acquire.proxy import (
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
)
from crypto_trade.tournament.v8.datasets import STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v8.policy import POLICY

NOW = pd.Timestamp("2026-10-04 10:30:00", tz="UTC")
HOUR_MS = 3_600_000
FIVE_MIN_MS = 300_000


def _ms(stamp: str | pd.Timestamp) -> int:
    return int(pd.Timestamp(stamp).timestamp() * 1000)


class Clock:
    """A monotonic clock that moves only when the client sleeps."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


Answer = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


class Proxy:
    """A fake proxy: serves scripted answers in order, then ``serve``; records every request."""

    def __init__(
        self,
        serve: Callable[[httpx.Request], httpx.Response] | None = None,
        answers: list[Answer] | None = None,
    ) -> None:
        self.serve = serve
        self.answers = list(answers or [])
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        # Nothing may ever leave for anywhere but the local proxy.
        assert (request.url.scheme, request.url.host, request.url.port) == (
            "http",
            "127.0.0.1",
            8000,
        ), request.url
        self.requests.append(request)
        answer: Answer | None = self.answers.pop(0) if self.answers else self.serve
        if answer is None:
            raise AssertionError(f"unexpected request {request.url}")
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return answer(request)

    def params(self, name: str) -> list[str]:
        return [request.url.params[name] for request in self.requests]


def make_client(
    fake: Proxy,
    *,
    clock: Clock | None = None,
    wall: pd.Timestamp = NOW,
    pace_seconds: float = 0.0,
    **kwargs: Any,
) -> ProxyClient:
    client = ProxyClient(transport=httpx.MockTransport(fake), pace_seconds=pace_seconds, **kwargs)
    clock = clock or Clock()
    client._sleep = clock.sleep
    client._monotonic = clock.monotonic
    client._wall_now = lambda: wall
    return client


@pytest.fixture
def whole_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """One sleep per wait, so a back-off sequence reads as itself rather than as 1 s slices."""

    monkeypatch.setattr(proxy, "PAUSE_SLICE_S", math.inf)


def refusal(code: int, retry_after: str | None, status: int = 503) -> httpx.Response:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return httpx.Response(status, json={"code": code, "msg": "binance-proxy"}, headers=headers)


# --- Binance-shaped endpoints -------------------------------------------------------------------


def kline(open_ms: int, interval_ms: int = HOUR_MS) -> list[Any]:
    return [
        open_ms,
        "100.10",
        "101.20",
        "99.30",
        "100.40",
        "10.5",
        open_ms + interval_ms - 1,
        "1050.25",
        42,
        "5.25",
        "525.125",
        "0",
    ]


def serve_klines(rows: list[list[Any]]) -> Callable[[httpx.Request], httpx.Response]:
    def serve(request: httpx.Request) -> httpx.Response:
        query = request.url.params
        lo, hi, limit = int(query["startTime"]), int(query["endTime"]), int(query["limit"])
        return httpx.Response(200, json=[row for row in rows if lo <= row[0] <= hi][:limit])

    return serve


def serve_funding(rows: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """Ascending by fundingTime, then symbol; the first ``limit`` rows -- as Binance pages it."""

    ordered = sorted(rows, key=lambda row: (row["fundingTime"], row["symbol"]))

    def serve(request: httpx.Request) -> httpx.Response:
        query = request.url.params
        lo, hi, limit = int(query["startTime"]), int(query["endTime"]), int(query["limit"])
        symbol = query.get("symbol")
        page = [
            row
            for row in ordered
            if lo <= row["fundingTime"] <= hi and symbol in (None, row["symbol"])
        ]
        return httpx.Response(200, json=page[:limit])

    return serve


def serve_oi_latest(rows: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """The LAST ``limit`` rows in range: forward paging by the last row would lose data here."""

    def serve(request: httpx.Request) -> httpx.Response:
        query = request.url.params
        lo, hi, limit = int(query["startTime"]), int(query["endTime"]), int(query["limit"])
        page = [row for row in rows if lo <= row["timestamp"] <= hi]
        return httpx.Response(200, json=page[-limit:])

    return serve


# --- klines -------------------------------------------------------------------------------------


def test_klines_paginate_across_three_pages():
    start = pd.Timestamp("2026-05-01", tz="UTC")
    rows = [kline(_ms(start) + i * HOUR_MS) for i in range(2_500)]
    fake = Proxy(serve_klines(rows))
    client = make_client(fake)

    bars = client.klines("BTCUSDT", "1h", start, start + pd.Timedelta(hours=2_500))

    assert len(fake.requests) == 3
    assert {request.url.path for request in fake.requests} == {"/fapi/v1/klines"}
    # Each page starts 1 ms after the previous page's last bar opened.
    assert fake.params("startTime") == [
        str(_ms(start)),
        str(_ms(start) + 999 * HOUR_MS + 1),
        str(_ms(start) + 1_999 * HOUR_MS + 1),
    ]
    # [start, end) is half-open: the last ms asked for is 1 ms before `end`.
    assert set(fake.params("endTime")) == {str(_ms(start) + 2_500 * HOUR_MS - 1)}
    assert set(fake.params("interval")) == {"1h"}
    assert set(fake.params("symbol")) == {"BTCUSDT"}

    validate_frame("bars_1h", bars)
    assert len(bars) == 2_500
    assert bars["open_time"].iloc[0] == start
    assert bars["open_time"].iloc[-1] == start + pd.Timedelta(hours=2_499)
    assert bars["open_time"].is_monotonic_increasing
    assert (bars["symbol"] == "BTCUSDT").all()
    assert (bars["source"] == "rest").all()
    first = bars.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"]) == (
        100.10,
        101.20,
        99.30,
        100.40,
    )
    assert (first["volume"], first["quote_volume"], first["trades"]) == (10.5, 1050.25, 42)
    assert (first["taker_buy_volume"], first["taker_buy_quote_volume"]) == (5.25, 525.125)


def test_klines_respect_the_half_open_range():
    start = pd.Timestamp("2026-09-01", tz="UTC")
    rows = [kline(_ms(start) + i * HOUR_MS) for i in range(-3, 10)]
    client = make_client(Proxy(serve_klines(rows)))

    bars = client.klines("ETHUSDT", "1h", start, start + pd.Timedelta(hours=4))

    assert list(bars["open_time"]) == [start + pd.Timedelta(hours=h) for h in range(4)]


def test_klines_never_ask_for_more_than_1000_rows():
    start = pd.Timestamp("2026-05-01", tz="UTC")
    rows = [kline(_ms(start) + i * HOUR_MS) for i in range(2_500)]
    fake = Proxy(serve_klines(rows))

    make_client(fake).klines("BTCUSDT", "1h", start, start + pd.Timedelta(hours=2_500))

    assert set(fake.params("limit")) == {"1000"}


def test_no_endpoint_sends_a_limit_above_1000():
    start = pd.Timestamp("2026-09-01", tz="UTC")
    funding_rows = [
        {"symbol": f"S{s}USDT", "fundingTime": _ms(start) + i * 8 * HOUR_MS, "fundingRate": "0"}
        for s in range(3)
        for i in range(400)
    ]
    oi_rows = [
        {"symbol": "BTCUSDT", "timestamp": _ms(start) + i * FIVE_MIN_MS, "sumOpenInterest": "1"}
        for i in range(1_200)
    ]
    klines = Proxy(serve_klines([kline(_ms(start) + i * HOUR_MS) for i in range(1_500)]))
    funding = Proxy(serve_funding(funding_rows))
    oi = Proxy(serve_oi_latest(oi_rows))

    make_client(klines).klines("BTCUSDT", "1h", start, NOW)
    make_client(funding).funding(None, start, start + pd.Timedelta(days=200))
    make_client(oi).open_interest_hist("BTCUSDT", start=start, end=start + pd.Timedelta(days=5))

    sent = [int(r.url.params["limit"]) for f in (klines, funding, oi) for r in f.requests]
    assert len(sent) >= 6  # 1 klines page, 2 funding pages, 3 open-interest windows
    assert max(sent) <= 1_000
    assert proxy.MAX_LIMIT == 1_000


def test_a_limit_above_1000_is_refused_before_it_is_sent():
    fake = Proxy(lambda request: httpx.Response(200, json=[]))
    client = make_client(fake)

    with pytest.raises(ValueError, match="1000"):
        client._get("/fapi/v1/klines", {"symbol": "BTCUSDT", "interval": "1h", "limit": 1_500})
    assert fake.requests == []


def test_the_open_bar_is_excluded():
    hour = NOW.floor("h")  # 10:00; the 10:00 bar closes at 10:59:59.999, after NOW (10:30)
    rows = [kline(_ms(hour) + i * HOUR_MS) for i in range(-5, 1)]
    client = make_client(Proxy(serve_klines(rows)))

    bars = client.klines(
        "BTCUSDT", "1h", hour - pd.Timedelta(hours=5), hour + pd.Timedelta(hours=1)
    )

    assert len(bars) == 5
    assert bars["open_time"].iloc[-1] == hour - pd.Timedelta(hours=1)
    validate_frame("bars_1h", bars)


@pytest.mark.parametrize(
    ("wall", "kept"),
    [
        ("2026-10-04 10:00:30", 1),  # the 09:00 bar closed 30 s ago: inside the grace, not yet
        ("2026-10-04 10:00:59.999", 1),  # closed exactly one grace ago: still not strictly before
        ("2026-10-04 10:01:00", 2),  # more than a full grace ago: closed
    ],
)
def test_a_bar_counts_as_closed_only_a_full_grace_after_its_close(wall, kept):
    """``close_time < now`` with a minute of grace: this host's clock may run ahead of Binance's."""

    hour = pd.Timestamp("2026-10-04 08:00", tz="UTC")
    rows = [kline(_ms(hour) + i * HOUR_MS) for i in range(3)]
    client = make_client(Proxy(serve_klines(rows)), wall=pd.Timestamp(wall, tz="UTC"))

    bars = client.klines("BTCUSDT", "1h", hour, hour + pd.Timedelta(hours=3))

    assert len(bars) == kept
    assert proxy.CLOSED_GRACE == pd.Timedelta(minutes=1)


def test_paging_stops_at_the_open_bar():
    """A full page that ends in the open bar is the last page: nothing after it can be closed."""

    hour = NOW.floor("h")
    rows = [kline(_ms(hour) + i * HOUR_MS) for i in range(-999, 1)]
    fake = Proxy(serve_klines(rows))

    bars = make_client(fake).klines(
        "BTCUSDT", "1h", hour - pd.Timedelta(hours=999), hour + pd.Timedelta(days=30)
    )

    assert len(fake.requests) == 1
    assert len(bars) == 999


def test_an_empty_range_returns_a_canonical_empty_frame():
    client = make_client(Proxy(lambda request: httpx.Response(200, json=[])))

    bars = client.klines("BTCUSDT", "1h", "2026-09-01", "2026-09-02")

    assert bars.empty
    validate_frame("bars_1h", bars)


def test_a_reversed_range_is_refused():
    client = make_client(Proxy())

    with pytest.raises(ValueError, match="before"):
        client.klines("BTCUSDT", "1h", "2026-09-02", "2026-09-01")


def test_an_out_of_order_page_is_refused_not_merged():
    start = pd.Timestamp("2026-09-01", tz="UTC")
    rows = [kline(_ms(start) + HOUR_MS), kline(_ms(start))]
    client = make_client(Proxy(answers=[httpx.Response(200, json=rows)]))

    with pytest.raises(ProxyResponseError, match="order"):
        client.klines("BTCUSDT", "1h", start, start + pd.Timedelta(hours=2))


# --- the proxy's refusals -----------------------------------------------------------------------


def test_a_503_with_retry_after_is_waited_out_then_succeeds():
    clock = Clock()
    fake = Proxy(
        lambda request: httpx.Response(200, json=[]),
        answers=[refusal(-1008, "7")],
    )

    make_client(fake, clock=clock).klines("BTCUSDT", "1h", "2026-09-01", "2026-09-02")

    assert len(fake.requests) == 2
    assert sum(clock.sleeps) == 7.0
    assert max(clock.sleeps) <= proxy.PAUSE_SLICE_S, "a wait is sliced so an abort is noticed"


def test_refusals_never_spend_an_attempt():
    clock = Clock()
    answers: list[Answer] = [refusal(-1008, "30") for _ in range(3 * proxy.MAX_ATTEMPTS)]
    fake = Proxy(lambda request: httpx.Response(200, json=[]), answers=answers)

    make_client(fake, clock=clock).klines("BTCUSDT", "1h", "2026-09-01", "2026-09-02")

    assert len(fake.requests) == 3 * proxy.MAX_ATTEMPTS + 1
    assert sum(clock.sleeps) == 30.0 * 3 * proxy.MAX_ATTEMPTS


@pytest.mark.parametrize(
    ("code", "retry_after", "waited"),
    [
        (-1008, "7", 7.0),
        (-1003, "60", 60.0),
        (-1003, "900", 300.0),  # a ban: waited in slices of at most 300 s, then asked again
        (-1001, "2", 2.0),
        (-1008, "100000", 300.0),  # clipped to the cap
        (-1008, "0", 1.0),  # never spins
        (-1121, "5", 5.0),  # any 503 with a usable Retry-After
    ],
)
def test_every_proxy_refusal_is_waited_out(code, retry_after, waited):
    clock = Clock()
    fake = Proxy(
        lambda request: httpx.Response(200, json=[]),
        answers=[refusal(code, retry_after)],
    )

    make_client(fake, clock=clock).funding("BTCUSDT", "2026-09-01", "2026-09-02")

    assert sum(clock.sleeps) == waited
    assert proxy.PROXY_WAIT_CAP_S == 300.0


def test_a_proxy_code_with_a_retry_after_is_honoured_off_a_503():
    clock = Clock()
    fake = Proxy(
        lambda request: httpx.Response(200, json=[]),
        answers=[refusal(-1008, "4", status=502)],
    )

    make_client(fake, clock=clock).funding("BTCUSDT", "2026-09-01", "2026-09-02")

    assert sum(clock.sleeps) == 4.0


@pytest.mark.parametrize("retry_after", [None, "soon", "-3", "nan"])
@pytest.mark.usefixtures("whole_waits")
def test_a_503_without_a_usable_retry_after_spends_attempts(retry_after):
    clock = Clock()
    fake = Proxy(answers=[refusal(-1008, retry_after) for _ in range(proxy.MAX_ATTEMPTS)])

    with pytest.raises(ProxyUnavailableError, match="5 attempts"):
        make_client(fake, clock=clock).funding("BTCUSDT", "2026-09-01", "2026-09-02")

    assert len(fake.requests) == proxy.MAX_ATTEMPTS
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize("status", [418, 429])
@pytest.mark.usefixtures("whole_waits")
def test_a_ban_backs_off_exponentially_then_gives_up(status):
    clock = Clock()
    ban = httpx.Response(
        status, json={"code": -1003, "msg": "banned"}, headers={"Retry-After": "9"}
    )
    fake = Proxy(answers=[ban] * proxy.MAX_ATTEMPTS)

    with pytest.raises(ProxyUnavailableError, match=f"{status}"):
        make_client(fake, clock=clock).exchange_info()

    assert len(fake.requests) == proxy.MAX_ATTEMPTS
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize("status", [418, 429, 500, 502, 504])
@pytest.mark.usefixtures("whole_waits")
def test_a_transient_failure_recovers_inside_the_attempts(status):
    clock = Clock()
    fake = Proxy(
        lambda request: httpx.Response(200, json={"symbols": []}),
        answers=[httpx.Response(status, json={"code": -1003, "msg": "x"})] * 2,
    )

    assert make_client(fake, clock=clock).exchange_info() == {"symbols": []}
    assert clock.sleeps == [1.0, 2.0]


@pytest.mark.usefixtures("whole_waits")
def test_an_unreadable_body_is_retried():
    clock = Clock()
    fake = Proxy(
        lambda request: httpx.Response(200, json={"symbols": []}),
        answers=[httpx.Response(200, content=b'[{"open')],
    )

    assert make_client(fake, clock=clock).exchange_info() == {"symbols": []}
    assert clock.sleeps == [1.0]


def test_a_rejected_request_raises_at_once_with_its_code():
    clock = Clock()
    invalid = httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
    fake = Proxy(lambda request: httpx.Response(200, json=[]), answers=[invalid])
    client = make_client(fake, clock=clock)

    with pytest.raises(ProxyResponseError, match="Invalid symbol") as raised:
        client.klines("NOPEUSDT", "1h", "2026-09-01", "2026-09-02")

    assert (raised.value.status, raised.value.code) == (400, proxy.INVALID_SYMBOL)
    assert len(fake.requests) == 1
    assert clock.sleeps == []
    # A rejection is about one request: the client keeps working.
    assert client.klines("BTCUSDT", "1h", "2026-09-01", "2026-09-02").empty


# --- an unreachable proxy -----------------------------------------------------------------------


@pytest.mark.usefixtures("whole_waits")
def test_connection_refused_raises_never_an_empty_frame():
    clock = Clock()

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

    fake = Proxy(refused)

    with pytest.raises(ProxyUnavailableError, match="Connection refused"):
        make_client(fake, clock=clock).klines("BTCUSDT", "1h", "2026-09-01", "2026-09-02")

    assert len(fake.requests) == proxy.MAX_ATTEMPTS
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0]


def test_a_real_closed_port_raises():
    with socket.socket() as probe:  # a port nothing listens on: bind, read it, release it
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = ProxyClient(f"http://127.0.0.1:{port}", pace_seconds=0.0)
    client._sleep = lambda seconds: None

    with pytest.raises(ProxyUnavailableError, match="ConnectError"):
        client.exchange_info()


@pytest.mark.usefixtures("whole_waits")
def test_a_timeout_is_retried_then_raises():
    clock = Clock()

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(ProxyUnavailableError, match="ReadTimeout"):
        make_client(Proxy(slow), clock=clock).exchange_info()
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0]


def test_after_giving_up_nothing_more_is_sent():
    """The first request to give up stops every later one, naming the cause."""

    clock = Clock()

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

    fake = Proxy(refused)
    client = make_client(fake, clock=clock)
    with pytest.raises(ProxyUnavailableError):
        client.exchange_info()
    sent = len(fake.requests)

    with pytest.raises(ProxyUnavailableError, match=r"Connection refused.*not sent"):
        client.funding("BTCUSDT", "2026-09-01", "2026-09-02")
    assert len(fake.requests) == sent


def test_a_sleeping_request_wakes_when_another_gives_up():
    client = make_client(Proxy())
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            with pytest.raises(ProxyUnavailableError):
                client._give_up("another worker hit the deadline")

    client._sleep = sleep
    client._pause(280.0)

    assert sleeps == [1.0, 1.0, 1.0]


def test_the_first_reason_to_give_up_is_the_one_reported():
    """Every later error names what actually stopped the client, not whatever failed next."""

    fake = Proxy(lambda request: httpx.Response(200, json={"symbols": []}))
    client = make_client(fake)
    for reason in ("the first worker's ban", "a later worker's deadline"):
        with pytest.raises(ProxyUnavailableError):
            client._give_up(reason)

    with pytest.raises(ProxyUnavailableError, match=r"^the first worker's ban \(not sent"):
        client.exchange_info()
    assert fake.requests == []


def test_a_request_pacing_when_another_gives_up_is_not_sent():
    clock = Clock()
    fake = Proxy(lambda request: httpx.Response(200, json={"symbols": []}))
    client = make_client(fake, clock=clock, pace_seconds=0.05)
    client.exchange_info()  # takes the first slot, so the next request has to pace

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        with pytest.raises(ProxyUnavailableError):
            client._give_up("another worker hit a ban")

    client._sleep = sleep
    with pytest.raises(ProxyUnavailableError, match=r"another worker hit a ban.*not sent"):
        client.exchange_info()
    assert len(fake.requests) == 1


def test_the_unavailable_error_is_a_runtime_error():
    assert issubclass(ProxyUnavailableError, RuntimeError)
    assert issubclass(ProxyResponseError, RuntimeError)
    assert not issubclass(ProxyResponseError, ProxyUnavailableError)


# --- the base URL -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://fapi.binance.com",
        "http://fapi.binance.com:8000",
        "http://10.0.0.5:8000",
        "http://localhost.example.com:8000",
        "http://127.0.0.1.nip.io:8000",
        "http://127.0.0.1@example.com:8000",
        "http://user@127.0.0.1:8000",
        "ftp://127.0.0.1:8000",
        "127.0.0.1:8000",
        "",
    ],
)
def test_a_non_local_base_url_is_refused(url):
    with pytest.raises(ValueError, match="127.0.0.1"):
        ProxyClient(url)


@pytest.mark.parametrize(
    "url", [POLICY.proxy_url, "http://localhost:8000", "http://127.0.0.1:9000", "http://LOCALHOST"]
)
def test_a_local_base_url_is_accepted(url):
    with ProxyClient(url) as client:
        assert client.base_url == url


def test_the_default_base_url_is_the_policy_proxy():
    with ProxyClient() as client:
        assert client.base_url == POLICY.proxy_url == "http://127.0.0.1:8000"


# --- the deadline -------------------------------------------------------------------------------


def test_a_passed_deadline_sends_nothing():
    clock = Clock()
    fake = Proxy(lambda request: httpx.Response(200, json={"symbols": []}))
    client = make_client(fake, clock=clock, deadline_monotonic=clock.now - 0.5)

    with pytest.raises(ProxyUnavailableError, match="deadline"):
        client.exchange_info()
    assert fake.requests == []


def test_a_wait_that_would_end_past_the_deadline_is_not_slept():
    clock = Clock()
    fake = Proxy(answers=[refusal(-1008, "280")])
    client = make_client(fake, clock=clock, deadline_monotonic=clock.now + 200.0)

    with pytest.raises(ProxyUnavailableError, match="deadline"):
        client.funding("BTCUSDT", "2026-09-01", "2026-09-02")
    assert clock.sleeps == []
    assert len(fake.requests) == 1


def test_a_wait_that_fits_inside_the_deadline_is_slept():
    clock = Clock()
    fake = Proxy(lambda request: httpx.Response(200, json=[]), answers=[refusal(-1008, "199")])
    client = make_client(fake, clock=clock, deadline_monotonic=clock.now + 200.0)

    client.funding("BTCUSDT", "2026-09-01", "2026-09-02")
    assert sum(clock.sleeps) == 199.0


@pytest.mark.usefixtures("whole_waits")
def test_a_backoff_that_would_pass_the_deadline_gives_up():
    clock = Clock()
    fake = Proxy(answers=[httpx.Response(500, json={"code": -1000, "msg": "x"})] * 3)
    client = make_client(fake, clock=clock, deadline_monotonic=clock.now + 2.5)

    with pytest.raises(ProxyUnavailableError, match="deadline"):
        client.exchange_info()
    assert clock.sleeps == [1.0]  # 1 s fits; the next 2 s would end past the deadline
    assert len(fake.requests) == 2


def test_the_deadline_also_bounds_each_request_timeout():
    clock = Clock()
    seen: list[float] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"symbols": []})

    client = make_client(Proxy(serve), clock=clock, deadline_monotonic=clock.now + 4.0)
    client.exchange_info()

    assert seen == [4.0]


def test_without_a_deadline_endless_refusals_still_end():
    clock = Clock()
    fake = Proxy(lambda request: refusal(-1001, "2"))

    with pytest.raises(ProxyUnavailableError, match="deadline"):
        make_client(fake, clock=clock).exchange_info()
    assert sum(clock.sleeps) <= proxy.REQUEST_PATIENCE_S
    assert sum(clock.sleeps) >= proxy.REQUEST_PATIENCE_S - 2.0


# --- pacing -------------------------------------------------------------------------------------


def test_requests_are_paced():
    clock = Clock()
    fake = Proxy(lambda request: httpx.Response(200, json={"symbols": []}))
    client = make_client(fake, clock=clock, pace_seconds=0.05)

    client.exchange_info()
    client.exchange_info()
    client.exchange_info()

    assert clock.sleeps == pytest.approx([0.05, 0.05])


def test_the_default_pace_is_50_ms():
    with ProxyClient() as client:
        assert client.pace_seconds == 0.05
        assert client.timeout == 30.0


# --- funding ------------------------------------------------------------------------------------


def test_funding_keeps_ms_jitter_and_blank_marks_are_nan():
    rows = [
        {
            "symbol": "BTCUSDT",
            "fundingTime": _ms("2022-03-01 08:00") + 5,  # 08:00:00.005
            "fundingRate": "0.00010000",
            "markPrice": "",
        },
        {
            "symbol": "BTCUSDT",
            "fundingTime": _ms("2022-03-01 16:00"),
            "fundingRate": "-0.00002500",
            "markPrice": "43000.5",
        },
    ]
    fake = Proxy(serve_funding(rows))

    frame = make_client(fake).funding("BTCUSDT", "2022-03-01", "2022-03-02")

    assert list(frame.columns) == ["funding_time", "symbol", "rate", "mark_price", "source"]
    assert frame["funding_time"].dtype == TIMESTAMP
    assert frame["symbol"].dtype == STRING and frame["source"].dtype == STRING
    assert frame["funding_time"].iloc[0] == pd.Timestamp("2022-03-01 08:00:00.005", tz="UTC")
    assert list(frame["rate"]) == [0.0001, -0.000025]
    assert np.isnan(frame["mark_price"].iloc[0])
    assert frame["mark_price"].iloc[1] == 43000.5
    assert (frame["source"] == "rest").all()
    assert fake.params("symbol") == ["BTCUSDT"]
    assert fake.params("endTime") == [str(_ms("2022-03-02") - 1)]


def test_funding_for_every_symbol_pages_without_losing_an_instant():
    """A page can end part-way through one instant's symbols; the rest must not be skipped."""

    start = pd.Timestamp("2026-01-01", tz="UTC")
    symbols = ("AAAUSDT", "BBBUSDT", "CCCUSDT")
    rows = [
        {
            "symbol": symbol,
            "fundingTime": _ms(start) + i * 8 * HOUR_MS,
            "fundingRate": f"{i * 1e-6:.8f}",
            "markPrice": "1.0",
        }
        for i in range(600)
        for symbol in symbols
    ]
    fake = Proxy(serve_funding(rows))

    frame = make_client(fake).funding(None, start, start + pd.Timedelta(days=200))

    assert "symbol" not in fake.requests[0].url.params
    assert len(fake.requests) >= 2
    assert len(frame) == 1_800
    assert frame.groupby("symbol").size().to_dict() == {symbol: 600 for symbol in symbols}
    assert not frame.duplicated(["symbol", "funding_time"]).any()
    assert list(frame["symbol"]) == sorted(frame["symbol"])  # sorted by (symbol, funding_time)


def test_funding_refuses_another_symbols_rows():
    rows = [{"symbol": "ETHUSDT", "fundingTime": _ms("2026-09-01 08:00"), "fundingRate": "0"}]
    client = make_client(Proxy(answers=[httpx.Response(200, json=rows)]))

    with pytest.raises(ProxyResponseError, match="ETHUSDT"):
        client.funding("BTCUSDT", "2026-09-01", "2026-09-02")


# --- exchangeInfo -------------------------------------------------------------------------------


def test_exchange_info_returns_the_object():
    payload = {"timezone": "UTC", "symbols": [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}]}
    fake = Proxy(lambda request: httpx.Response(200, json=payload))

    assert make_client(fake).exchange_info() == payload
    assert [request.url.path for request in fake.requests] == ["/fapi/v1/exchangeInfo"]


def test_a_malformed_exchange_info_is_refused():
    client = make_client(Proxy(lambda request: httpx.Response(200, json=[])))

    with pytest.raises(ProxyResponseError, match="exchangeInfo"):
        client.exchange_info()


# --- open interest ------------------------------------------------------------------------------


def test_open_interest_windows_keep_every_row_and_blanks_stay_nan():
    start = pd.Timestamp("2026-09-20", tz="UTC")
    rows = [
        {
            "symbol": "BTCUSDT",
            "sumOpenInterest": "" if i == 7 else f"{80_000 + i}.5",
            "sumOpenInterestValue": "" if i == 7 else f"{9_000_000 + i}.25",
            "CMCCirculatingSupply": "19700000",
            "timestamp": _ms(start) + i * FIVE_MIN_MS,
        }
        for i in range(864)  # three days of 5-minute rows
    ]
    fake = Proxy(serve_oi_latest(rows))

    frame = make_client(fake).open_interest_hist(
        "BTCUSDT", start=start, end=start + pd.Timedelta(days=3)
    )

    assert list(frame.columns) == ["create_time", "symbol", "oi", "oi_value"]
    assert frame["create_time"].dtype == TIMESTAMP and frame["symbol"].dtype == STRING
    assert len(frame) == 864
    assert frame["create_time"].is_monotonic_increasing and frame["create_time"].is_unique
    assert frame["oi"].iloc[0] == 80_000.5 and frame["oi_value"].iloc[0] == 9_000_000.25
    assert np.isnan(frame["oi"].iloc[7]) and np.isnan(frame["oi_value"].iloc[7])
    assert (frame["oi"].dropna() > 0).all()

    assert {request.url.path for request in fake.requests} == {"/futures/data/openInterestHist"}
    assert set(fake.params("limit")) == {"500"} and set(fake.params("period")) == {"5m"}
    starts = [int(value) for value in fake.params("startTime")]
    ends = [int(value) for value in fake.params("endTime")]
    assert starts[0] == _ms(start) and ends[-1] == _ms(start + pd.Timedelta(days=3)) - 1
    assert all(nxt == end + 1 for end, nxt in zip(ends, starts[1:], strict=False))
    assert all(end - begin < 500 * FIVE_MIN_MS for begin, end in zip(starts, ends, strict=True))


def test_open_interest_refuses_an_unknown_period():
    with pytest.raises(ValueError, match="period"):
        make_client(Proxy()).open_interest_hist(
            "BTCUSDT", start="2026-09-01", end="2026-09-02", period="7x"
        )
