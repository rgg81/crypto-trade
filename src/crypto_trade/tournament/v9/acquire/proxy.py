"""Top-40 V9 proxy client: every Binance USD-M market-data read goes through the local proxy.

The binance-proxy at ``POLICY.proxy_url`` (127.0.0.1:8000) stands in front of fapi for every desk on
this host. It coalesces identical requests, caches answers until the next UTC minute boundary, and
keeps one rate limiter and one ban state for the whole IP. A direct fapi call bypasses all of that,
which is how desks used to earn 418 bans. So this client refuses any base URL that is not local, and
it is the only way V9 reads fapi.

What it reads:

- ``klines``: any interval, paged with ``limit=1000`` (the proxy refuses more, though fapi allows
  1500), closed bars only, as ``bars_1h`` rows with ``source="rest"``.
- ``funding``: one symbol or every symbol, paged without losing an instant split across two pages.
- ``exchange_info``: the raw object.
- ``open_interest_hist``: period statistics, read in windows that each fit one page.
- ``ticker_price``: the latest price of one symbol or of every symbol, with Binance's ``time`` and
  the moment the request was sent (Task 35 bounds the clock skew and checks exchangeInfo's content
  against it).

Every range is half-open, ``[start, end)``, like every V9 window.

How it waits. The proxy answers 503 with a ``Retry-After`` when it cannot serve a request now:
-1008 when an endpoint's request budget is full, -1003 while it backs off a Binance 429 or 418, and
-1001 when it cannot reach Binance. A refusal is waited out, one wait capped at 300 s, without
spending an attempt. A 418 or 429, a 5xx, a timeout, a refused connection or an unreadable body
spends one of five attempts, with exponential back-off between them. When the attempts run out,
the client raises :class:`ProxyUnavailableError`, never an empty frame. It also raises once the
deadline has passed, or when a wait would end past it. Any other 4xx is the request's own fault
and raises :class:`ProxyResponseError` at once.

Once a client has raised ProxyUnavailableError, it sends nothing more. Every later request, from
any thread, raises at once with the original reason, and a request sleeping out a wait wakes within
a second. A client serves one run; make a new one to try again.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NoReturn, Self

import httpx
import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import SPECS, validate_frame
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.windows import utc

log = logging.getLogger(__name__)

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
USER_AGENT = "crypto-trade top40-v9 proxy client"

KLINES = "/fapi/v1/klines"
FUNDING = "/fapi/v1/fundingRate"
EXCHANGE_INFO = "/fapi/v1/exchangeInfo"
OPEN_INTEREST = "/futures/data/openInterestHist"
TICKER_PRICE = "/fapi/v1/ticker/price"

# The proxy refuses klines with limit > 1000, although fapi itself takes 1500. No request may send
# more, whatever the endpoint.
MAX_LIMIT = 1_000
# Binance's own maximum for openInterestHist, and the periods it serves.
OI_HIST_LIMIT = 500
OI_PERIODS_MS = {
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
}
# A bar counts as closed only once a full minute has passed since its close_time, by this host's
# clock. The clock can run seconds ahead of Binance's (WSL drifts after a reboot), and a bar served
# while still open would otherwise be stored half-built and never rewritten. The cost is that a
# bar closed under a minute ago arrives on the next fetch instead.
CLOSED_GRACE = pd.Timedelta(minutes=1)

# Forked from scripts/top40v6_live_append.py @ 0490bfd7 (L110-200 with _get, _pause and _give_up:
# the proxy's refusal codes, the 300 s cap per wait, the sliced pause and the abort that stops every
# worker). What changed: the state belongs to each client instead of module globals; httpx replaces
# urllib; the deadline is the caller's (RUN_DEADLINE_S survives only as the patience of a request
# that has none); a long -1003 is waited out against that deadline instead of ending the run at
# once; 418, 429, 5xx and transport failures back off exponentially, then raise
# ProxyUnavailableError; and a 400 -1121 raises ProxyResponseError instead of returning None.
INVALID_SYMBOL = -1121  # Binance's "Invalid symbol.": a delisted contract answers this
PROXY_PACING = -1008  # the proxy: this endpoint's request budget is full; a slot opens later
PROXY_BACKOFF = -1003  # the proxy: backing off a Binance 429 or 418 on this IP
PROXY_UNREACHABLE = -1001  # the proxy: it could not reach Binance
PROXY_CODES = frozenset({PROXY_PACING, PROXY_BACKOFF, PROXY_UNREACHABLE})
# The longest single wait honoured. The proxy's budget windows are 300 s, so pacing never needs
# more; a larger Retry-After is clipped, then the proxy is asked again.
PROXY_WAIT_CAP_S = 300.0
# With no deadline, how long one request may keep being refused or failing before it gives up.
REQUEST_PATIENCE_S = 20 * 60.0
# A wait is slept in slices this long, so a request sleeping out a Retry-After notices within a
# second that another request on the same client has given up.
PAUSE_SLICE_S = 1.0
# Attempts per request for failures that are not refusals, with 1, 2, 4 and 8 s between them.
MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 1.0
BAN_STATUSES = frozenset({418, 429})

_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
_US = pd.Timedelta(microseconds=1)
_MS_CEILING = 10**14  # year 5138 in ms; a REST epoch at or above this is not milliseconds
_BARS_COLUMNS = [column for column, _ in SPECS["bars_1h"].columns]
# Positions in a Binance kline row: open_time, open, high, low, close, volume, close_time,
# quote_volume, trades, taker_buy_volume, taker_buy_quote_volume, ignore.
_KLINE_FLOATS = {
    "open": 1,
    "high": 2,
    "low": 3,
    "close": 4,
    "volume": 5,
    "quote_volume": 7,
    "taker_buy_volume": 9,
    "taker_buy_quote_volume": 10,
}
_KLINE_OPEN, _KLINE_CLOSE, _KLINE_TRADES = 0, 6, 8


class ProxyError(RuntimeError):
    """Base of the proxy client's errors."""


class ProxyUnavailableError(ProxyError):
    """The proxy could not serve a request in time, so nothing was returned.

    Raised when refused connections, bans, server errors or timeouts outlast every attempt, or the
    deadline passes.
    """


class ProxyResponseError(ProxyError):
    """The proxy answered, but with nothing usable. Raised at once, never retried.

    That is a 4xx for this request (an invalid symbol, a bad parameter) or a body of the wrong
    shape. ``code`` is Binance's error code when the body carried one (``INVALID_SYMBOL`` for a
    symbol fapi does not have).
    """

    def __init__(self, message: str, *, status: int | None = None, code: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclasses.dataclass(frozen=True)
class TickerPrices:
    """``ticker/price`` as one answer: ``prices`` (``symbol``, ``price``, ``time``: Binance's
    transaction time, µs UTC), sorted by symbol, and ``requested_at``, this host's clock just
    before the request that answered was sent."""

    prices: pd.DataFrame
    requested_at: pd.Timestamp


class ProxyClient:
    """Binance USD-M market data through the local proxy. Thread-safe, and good for one run."""

    def __init__(
        self,
        base_url: str = POLICY.proxy_url,
        *,
        timeout: float = 30.0,
        pace_seconds: float = 0.05,
        deadline_monotonic: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = _local_base_url(base_url)
        if not (isinstance(timeout, int | float) and math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"timeout must be a positive number of seconds, not {timeout!r}")
        if not (
            isinstance(pace_seconds, int | float)
            and math.isfinite(pace_seconds)
            and pace_seconds >= 0
        ):
            raise ValueError(f"pace_seconds must be a number >= 0, not {pace_seconds!r}")
        if deadline_monotonic is not None and not math.isfinite(deadline_monotonic):
            raise ValueError(f"deadline_monotonic must be finite, not {deadline_monotonic!r}")
        self.timeout = float(timeout)
        self.pace_seconds = float(pace_seconds)
        self.deadline_monotonic = deadline_monotonic
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=transport,
            # HTTP_PROXY and its kin must never reroute a request meant for this host.
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        )
        self._lock = threading.Lock()
        self._abort = threading.Event()
        self._abort_reason = ""
        self._next_slot = -math.inf
        # Seams for the tests; nothing else replaces them.
        self._sleep: Callable[[float], None] = time.sleep
        self._monotonic: Callable[[], float] = time.monotonic
        self._wall_now: Callable[[], pd.Timestamp] = _wall_now

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- endpoints ------------------------------------------------------------------------------

    def klines(
        self, symbol: str, interval: str, start: pd.Timestamp, end: pd.Timestamp
    ) -> pd.DataFrame:
        """Closed ``interval`` bars of ``symbol`` opening in ``[start, end)``, as ``bars_1h`` rows.

        Bars come in pages of 1000, each page starting 1 ms after the last bar of the one before.
        A bar is kept only if its ``close_time`` is a full ``CLOSED_GRACE`` before the moment its
        page was requested. So the open bar never enters, and paging stops there. ``source`` is
        ``"rest"``, and the frame is validated as ``bars_1h`` whatever the interval.
        """

        _require_text(symbol, "symbol")
        _require_text(interval, "interval")
        first_ms, last_ms = _ms_range(start, end)
        rows: list[list[Any]] = []
        cursor = first_ms
        while cursor <= last_ms:
            params = {
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": last_ms,
                "limit": MAX_LIMIT,
            }
            payload, sent_at = self._get(KLINES, params)
            page = _page(payload, list, KLINES)
            if not page:
                break
            opens = _ascending(_ints(page, _KLINE_OPEN, KLINES), cursor, KLINES, strict=True)
            cutoff_us = _epoch_us(sent_at - CLOSED_GRACE)
            closes = _ints(page, _KLINE_CLOSE, KLINES)
            closed = [
                row for row, close in zip(page, closes, strict=True) if close * 1000 < cutoff_us
            ]
            rows.extend(closed)
            if len(closed) < len(page) or len(page) < MAX_LIMIT:
                break  # past the last closed bar, or past the end of the range
            cursor = opens[-1] + 1
        return _bars_frame(rows, symbol, first_ms, last_ms)

    def funding(self, symbol: str | None, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        """Funding events in ``[start, end)``: ``funding_time, symbol, rate, mark_price, source``.

        ``symbol=None`` reads every symbol at once. Binance pages fundingRate in time order, so a
        full page can end part-way through one instant's symbols. The next page therefore starts
        AT the last instant, not after it, and the repeated rows are dropped.

        ``funding_time`` keeps Binance's milliseconds exactly (settlements land at 08:00:00.005 and
        the like); flooring to the hour belongs to the funding builder. ``mark_price`` is NaN where
        Binance leaves it blank, as it does on older events. Rows are sorted by
        ``(symbol, funding_time)``, one per key, with ``source="rest"``.
        """

        if symbol is not None:
            _require_text(symbol, "symbol")
        first_ms, last_ms = _ms_range(start, end)
        rows: list[dict[str, Any]] = []
        cursor = first_ms
        while cursor <= last_ms:
            params: dict[str, Any] = {} if symbol is None else {"symbol": symbol}
            params |= {"startTime": cursor, "endTime": last_ms, "limit": MAX_LIMIT}
            payload, _ = self._get(FUNDING, params)
            page = _page(payload, dict, FUNDING)
            if not page:
                break
            times = _ascending(
                _ints(page, "fundingTime", FUNDING), cursor, FUNDING, strict=symbol is not None
            )
            rows.extend(page)
            if len(page) < MAX_LIMIT:
                break
            if times[-1] == cursor:
                raise ProxyResponseError(
                    f"{FUNDING}: a full page of {MAX_LIMIT} rows at the single instant {cursor} "
                    "cannot be paged past",
                    status=200,
                )
            cursor = times[-1]  # inclusive: the rest of this instant comes again, then is dropped
        return _funding_frame(rows, symbol, first_ms, last_ms)

    def exchange_info(self) -> dict[str, Any]:
        """``/fapi/v1/exchangeInfo`` as Binance returns it: symbols, filters, rate limits."""

        payload, _ = self._get(EXCHANGE_INFO)
        if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
            raise ProxyResponseError(
                f"{EXCHANGE_INFO}: expected an object with a 'symbols' list, "
                f"got {type(payload).__name__}",
                status=200,
            )
        return payload

    def open_interest_hist(
        self, symbol: str, *, start: pd.Timestamp, end: pd.Timestamp, period: str = "5m"
    ) -> pd.DataFrame:
        """``openInterestHist`` rows in ``[start, end)``: ``create_time, symbol, oi, oi_value``.

        Rows come in windows of ``OI_HIST_LIMIT`` periods. Each window fits one page, whichever end
        of a range Binance answers from, so no window can lose a row. ``oi`` and ``oi_value`` are
        ``sumOpenInterest`` and ``sumOpenInterestValue``. A blank stays NaN, never 0 (the CUP-50
        cache's defect). Binance serves only about the last 30 days of this endpoint. An older
        ``start`` is Binance's to reject, and that rejection raises :class:`ProxyResponseError`.
        """

        _require_text(symbol, "symbol")
        if period not in OI_PERIODS_MS:
            raise ValueError(f"period {period!r} is not one of {', '.join(OI_PERIODS_MS)}")
        span_ms = OI_HIST_LIMIT * OI_PERIODS_MS[period]
        first_ms, last_ms = _ms_range(start, end)
        rows: list[dict[str, Any]] = []
        cursor = first_ms
        while cursor <= last_ms:
            window_end = min(cursor + span_ms - 1, last_ms)
            params = {
                "symbol": symbol,
                "period": period,
                "startTime": cursor,
                "endTime": window_end,
                "limit": OI_HIST_LIMIT,
            }
            payload, _ = self._get(OPEN_INTEREST, params)
            rows.extend(_page(payload, dict, OPEN_INTEREST))
            cursor = window_end + 1
        return _open_interest_frame(rows, symbol, first_ms, last_ms)

    def ticker_price(self, symbol: str | None = None) -> TickerPrices:
        """``/fapi/v1/ticker/price`` of ``symbol``, or of every symbol (``None``).

        The proxy may answer from its cache, but never across a minute boundary, so a ``time`` is
        at most about a minute older than ``requested_at`` plus the clocks' difference.
        """

        if symbol is not None:
            _require_text(symbol, "symbol")
        params = {} if symbol is None else {"symbol": symbol}
        payload, sent_at = self._get(TICKER_PRICE, params)
        rows = [payload] if symbol is not None and isinstance(payload, dict) else payload
        rows = _page(rows, dict, TICKER_PRICE)
        names = _field(rows, "symbol", TICKER_PRICE)
        if not all(isinstance(name, str) and name for name in names):
            raise ProxyResponseError(f"{TICKER_PRICE}: a row has no symbol", status=200)
        if symbol is not None and names != [symbol]:
            raise ProxyResponseError(f"{TICKER_PRICE}: asked for {symbol}, got {names}", status=200)
        frame = pd.DataFrame(
            {
                "symbol": _text(names),
                "price": _floats(
                    _field(rows, "price", TICKER_PRICE), TICKER_PRICE, "price", blank_ok=False
                ),
                "time": _utc_from_ms(_ints(rows, "time", TICKER_PRICE), TICKER_PRICE),
            }
        )
        if frame["symbol"].duplicated().any():
            raise ProxyResponseError(f"{TICKER_PRICE}: a symbol is listed twice", status=200)
        frame = frame.sort_values("symbol").reset_index(drop=True)
        return TickerPrices(prices=frame, requested_at=sent_at)

    # --- one request ----------------------------------------------------------------------------

    def _get(self, path: str, params: Mapping[str, Any] | None = None) -> tuple[Any, pd.Timestamp]:
        """GET ``path`` through the proxy: the parsed JSON, and the wall time it was requested at.

        The time is taken just before the successful attempt is sent. A bar that closed before
        then was closed when the proxy answered.
        """

        query = dict(params or {})
        if "limit" in query and int(query["limit"]) > MAX_LIMIT:
            raise ValueError(f"limit={query['limit']} is above the proxy's cap of {MAX_LIMIT}")
        where = f"GET {path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        give_up_at, horizon = self._horizon()
        attempts = 0
        while True:
            self._raise_if_aborted(where)
            self._pace(give_up_at, horizon, where)
            self._raise_if_aborted(where)  # another request may have given up while this one paced
            remaining = give_up_at - self._monotonic()
            if remaining <= 0:
                self._give_up(f"the {horizon} passed before {where}")
            sent_at = self._wall_now()
            try:
                response = self._http.get(path, params=query, timeout=min(self.timeout, remaining))
            except httpx.RequestError as error:  # refused, reset, timed out, broken mid-body
                failure = f"{type(error).__name__}: {error}"
            else:
                status = response.status_code
                if status == 200:
                    try:
                        return response.json(), sent_at
                    except ValueError as error:
                        failure = f"an unreadable body ({error})"
                else:
                    code, message = _error_body(response)
                    wait = _refusal_wait(response, code)
                    if wait is not None:
                        why = f"the proxy refused {where} ({status} {code}: {message})"
                        log.info("%s; asking again in %g s", why, wait)
                        self._wait(wait, give_up_at, horizon, why)
                        continue  # a refusal says when to come back: no attempt is spent
                    if status not in BAN_STATUSES and status < 500:
                        raise ProxyResponseError(
                            f"{where} was rejected: HTTP {status} {code}: {message}",
                            status=status,
                            code=code,
                        )
                    failure = f"HTTP {status} {code}: {message}"
            attempts += 1
            if attempts >= MAX_ATTEMPTS:
                self._give_up(f"{where} failed after {attempts} attempts; the last: {failure}")
            backoff = BACKOFF_BASE_S * 2 ** (attempts - 1)
            why = f"{where} failed ({failure})"
            log.info("%s; attempt %d of %d in %g s", why, attempts + 1, MAX_ATTEMPTS, backoff)
            self._wait(backoff, give_up_at, horizon, why)

    def _horizon(self) -> tuple[float, str]:
        """When this request gives up (monotonic), and what that moment is called in errors."""

        if self.deadline_monotonic is not None:
            return self.deadline_monotonic, "deadline"
        return (
            self._monotonic() + REQUEST_PATIENCE_S,
            f"{REQUEST_PATIENCE_S:.0f} s request deadline",
        )

    def _pace(self, give_up_at: float, horizon: str, where: str) -> None:
        """Space request starts at least ``pace_seconds`` apart, across every thread."""

        if self.pace_seconds <= 0:
            return
        with self._lock:
            now = self._monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.pace_seconds
        if slot > now:
            self._wait(slot - now, give_up_at, horizon, f"pacing {where}")

    def _wait(self, seconds: float, give_up_at: float, horizon: str, why: str) -> None:
        """Pause ``seconds``, unless that would end past ``give_up_at``: then give up now."""

        if self._monotonic() + seconds > give_up_at:
            self._give_up(f"{why}; waiting {seconds:g} s more would pass the {horizon}")
        self._pause(seconds)

    def _pause(self, seconds: float) -> None:
        """Sleep ``seconds`` in slices, returning early once this client has given up."""

        remaining = seconds
        while remaining > 0 and not self._abort.is_set():
            step = min(PAUSE_SLICE_S, remaining)
            self._sleep(step)
            remaining -= step

    def _give_up(self, reason: str) -> NoReturn:
        """Stop this client for good: this request and every later one raise ProxyUnavailable."""

        with self._lock:
            if not self._abort.is_set():
                self._abort_reason = reason
                self._abort.set()
        log.warning("proxy client gave up: %s", reason)
        raise ProxyUnavailableError(reason)

    def _raise_if_aborted(self, where: str) -> None:
        if self._abort.is_set():
            raise ProxyUnavailableError(f"{self._abort_reason} (not sent: {where})")


# --- helpers --------------------------------------------------------------------------------------


def _wall_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _local_base_url(base_url: str) -> str:
    refusal = (
        f"base_url {base_url!r} is not the local proxy: fapi is read only through 127.0.0.1 or "
        "localhost"
    )
    try:
        url = httpx.URL(base_url)
    except (TypeError, httpx.InvalidURL) as error:
        raise ValueError(refusal) from error
    if url.scheme not in ("http", "https") or url.host not in LOCAL_HOSTS or url.userinfo:
        raise ValueError(refusal)
    return base_url


def _require_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, not {value!r}")


def _epoch_us(stamp: pd.Timestamp) -> int:
    return (stamp - _EPOCH) // _US


def _ms_range(start: str | pd.Timestamp, end: str | pd.Timestamp) -> tuple[int, int]:
    """``[start, end)`` as the inclusive ``(startTime, endTime)`` in ms that Binance takes."""

    lo, hi = utc(start), utc(end)
    if hi < lo:
        raise ValueError(f"end {hi} is before start {lo}")
    # The first whole ms at or after `lo`, and the last one strictly before `hi`.
    return -(-_epoch_us(lo) // 1000), -(-_epoch_us(hi) // 1000) - 1


def _error_body(response: httpx.Response) -> tuple[int | None, str]:
    """Binance's ``code`` and ``msg`` from an error body, when it carries them."""

    try:
        body = response.json()
    except ValueError:
        return None, response.text[:200]
    if not isinstance(body, dict):
        return None, str(body)[:200]
    code = body.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    return code, str(body.get("msg", ""))[:200]


def _refusal_wait(response: httpx.Response, code: int | None) -> float | None:
    """Seconds to wait before asking again, if this answer is a refusal; None otherwise.

    A refusal is a 503, or one of the proxy's own codes, that comes with a usable ``Retry-After``.
    Without a usable one it is not trusted as a refusal and spends an attempt like any failure.
    A 418 or 429 is a ban, never a refusal: it backs off and spends attempts.
    """

    status = response.status_code
    if status in BAN_STATUSES or not (status == 503 or code in PROXY_CODES):
        return None
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return None
    if not math.isfinite(wait) or wait < 0:
        return None
    # The proxy never asks for less than a second, and a zero would spin against it.
    return min(max(wait, 1.0), PROXY_WAIT_CAP_S)


def _page(payload: Any, row_type: type, endpoint: str) -> list[Any]:
    if not isinstance(payload, list) or not all(isinstance(row, row_type) for row in payload):
        raise ProxyResponseError(
            f"{endpoint}: expected a JSON list of {row_type.__name__} rows, "
            f"got {type(payload).__name__}",
            status=200,
        )
    return payload


def _field(rows: Sequence[Any], field: int | str, endpoint: str) -> list[Any]:
    try:
        return [row[field] if isinstance(field, int) else row.get(field) for row in rows]
    except (IndexError, KeyError, TypeError) as error:
        raise ProxyResponseError(f"{endpoint}: a row has no {field!r}", status=200) from error


def _ints(rows: Sequence[Any], field: int | str, endpoint: str) -> list[int]:
    values = _field(rows, field, endpoint)
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in values):
        raise ProxyResponseError(
            f"{endpoint}: {field!r} is not an integer in every row", status=200
        )
    return values


def _floats(values: Iterable[Any], endpoint: str, field: str, *, blank_ok: bool) -> np.ndarray:
    """Binance's decimal strings as float64. A blank is NaN where ``blank_ok``, never 0."""

    out: list[float] = []
    for value in values:
        if value is None or value == "":
            if not blank_ok:
                raise ProxyResponseError(f"{endpoint}: {field!r} is blank", status=200)
            out.append(math.nan)
            continue
        try:
            out.append(float(value))
        except (TypeError, ValueError) as error:
            raise ProxyResponseError(
                f"{endpoint}: {field!r} is not a number: {value!r}", status=200
            ) from error
    return np.asarray(out, dtype=np.float64)


def _ascending(values: list[int], floor: int, endpoint: str, *, strict: bool) -> list[int]:
    """``values`` if they start at or after ``floor`` and ascend; a page out of order raises."""

    steps = np.diff(np.asarray(values, dtype=np.int64))
    backwards = bool((steps <= 0).any()) if strict else bool((steps < 0).any())
    if values[0] < floor or backwards:
        raise ProxyResponseError(
            f"{endpoint}: a page is out of order (it must ascend from {floor}); it is not merged",
            status=200,
        )
    return values


def _utc_from_ms(values: Sequence[int], endpoint: str) -> pd.DatetimeIndex:
    ms = np.asarray(values, dtype=np.int64)
    if ms.size and (ms.min() < 0 or ms.max() >= _MS_CEILING):
        raise ProxyResponseError(f"{endpoint}: an epoch is not in milliseconds", status=200)
    return pd.DatetimeIndex((ms * 1000).astype("datetime64[us]")).tz_localize("UTC")


def _text(values: Sequence[str]) -> pd.Series:
    return pd.Series(list(values), dtype="str")


def _bars_frame(rows: list[list[Any]], symbol: str, first_ms: int, last_ms: int) -> pd.DataFrame:
    opens = _ints(rows, _KLINE_OPEN, KLINES)
    columns: dict[str, Any] = {
        "open_time": _utc_from_ms(opens, KLINES),
        "symbol": _text([symbol] * len(rows)),
        "trades": np.asarray(_ints(rows, _KLINE_TRADES, KLINES), dtype=np.int64),
        "source": _text(["rest"] * len(rows)),
    }
    for name, position in _KLINE_FLOATS.items():
        columns[name] = _floats(_field(rows, position, KLINES), KLINES, name, blank_ok=False)
    frame = pd.DataFrame(columns)[_BARS_COLUMNS]
    opens_ms = np.asarray(opens, dtype=np.int64)
    frame = frame[(opens_ms >= first_ms) & (opens_ms <= last_ms)].reset_index(drop=True)
    return validate_frame("bars_1h", frame)


def _funding_frame(
    rows: list[dict[str, Any]], symbol: str | None, first_ms: int, last_ms: int
) -> pd.DataFrame:
    symbols = _field(rows, "symbol", FUNDING)
    if not all(isinstance(value, str) and value for value in symbols):
        raise ProxyResponseError(f"{FUNDING}: a row has no symbol", status=200)
    if symbol is not None and (others := sorted(set(symbols) - {symbol})):
        raise ProxyResponseError(
            f"{FUNDING}: asked for {symbol}, got rows for {', '.join(others)}", status=200
        )
    times = _ints(rows, "fundingTime", FUNDING)
    frame = pd.DataFrame(
        {
            "funding_time": _utc_from_ms(times, FUNDING),
            "symbol": _text(symbols),
            "rate": _floats(
                _field(rows, "fundingRate", FUNDING), FUNDING, "fundingRate", blank_ok=False
            ),
            "mark_price": _floats(
                _field(rows, "markPrice", FUNDING), FUNDING, "markPrice", blank_ok=True
            ),
            "source": _text(["rest"] * len(rows)),
        }
    )
    times_ms = np.asarray(times, dtype=np.int64)
    frame = frame[(times_ms >= first_ms) & (times_ms <= last_ms)]
    frame = frame.drop_duplicates(["symbol", "funding_time"], keep="last")
    return frame.sort_values(["symbol", "funding_time"]).reset_index(drop=True)


def _open_interest_frame(
    rows: list[dict[str, Any]], symbol: str, first_ms: int, last_ms: int
) -> pd.DataFrame:
    others = sorted({str(row["symbol"]) for row in rows if row.get("symbol", symbol) != symbol})
    if others:
        raise ProxyResponseError(
            f"{OPEN_INTEREST}: asked for {symbol}, got rows for {', '.join(others)}", status=200
        )
    times = _ints(rows, "timestamp", OPEN_INTEREST)
    frame = pd.DataFrame(
        {
            "create_time": _utc_from_ms(times, OPEN_INTEREST),
            "symbol": _text([symbol] * len(rows)),
            "oi": _floats(
                _field(rows, "sumOpenInterest", OPEN_INTEREST),
                OPEN_INTEREST,
                "sumOpenInterest",
                blank_ok=True,
            ),
            "oi_value": _floats(
                _field(rows, "sumOpenInterestValue", OPEN_INTEREST),
                OPEN_INTEREST,
                "sumOpenInterestValue",
                blank_ok=True,
            ),
        }
    )
    times_ms = np.asarray(times, dtype=np.int64)
    frame = frame[(times_ms >= first_ms) & (times_ms <= last_ms)]
    frame = frame.drop_duplicates("create_time", keep="last")
    return frame.sort_values("create_time").reset_index(drop=True)
