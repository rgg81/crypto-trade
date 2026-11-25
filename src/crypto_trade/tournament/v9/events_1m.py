"""Top-40 V9 1-minute event windows around delisting notices, and the delisting exit quote
(spec §4 "Delisting", §5; plan Task 11).

**The exit (R8).** A delisting notice closes every position in its symbol. The organizer's exit
order goes in at ``lifecycle.exit_time``: the announcement plus
``POLICY.lifecycle.delisting_latency_minutes``, the one definition of that instant. The order fills
at the open of the first *traded* 1m bar whose ``open_time`` is at or after the exit time
(``exit_quote``). A bar that opened earlier was already running when the order went in, and a bar
without trades (``trades == 0``) had no price anyone could trade at. If the window has no such bar,
the quote has no price, and the engine falls back to the 1h bars (rule 3a). ``snapshot._fills``
applies the same rule to a generation's ``exits``, and a test keeps the two in step.
``exits_frame`` writes quotes as that canonical ``exits`` table.

**Windows.** ``event_windows`` gives one window to each ``(notice_id, symbol)`` whose symbol was a
member in any of the ``recent_weeks`` Mondays at or before the announcement. A Monday equal to the
announcement counts. The window runs from the announcement's floor hour for 24 hours, so the engine
can scan the exit hour's minutes for a stop touched before the exit. A notice may name several
symbols, and a symbol may have several notices. Windows and their rows are therefore per
``(notice_id, symbol)`` (ruling R-1M-KEY). Where two windows of one symbol overlap, their minutes
appear under each notice.

**Sources.** ``build_events_1m`` reads the daily 1m archives (``klines_1m_daily``) of every UTC day
a window touches, usually two. It first has the ``ArchiveStore`` fetch them: checksum-verified, at
most ``MAX_CONCURRENCY`` downloads in flight, with the V9 User-Agent. Archives recorded absent are
asked for again, because the next day of a recent notice may not have been published at the last
build. A day whose archive is not there (absent, or failed after the store's retries) is read from
the proxy's REST klines, for that day's part of the window.

**Unknown minutes are never filled in.** Some minutes of a window no source holds. That happens
when a day's archive is confirmed absent (data.binance.vision answered 404) and:

- there is no proxy to ask;
- fapi answers ``-1121``: it no longer lists the contract;
- REST answers without a single bar. fapi may not serve the first life of a relisted ticker, or
  the day may not be over yet.

It also happens when the window reaches past the build clock: REST serves only bars that had closed
by then, so every minute after the last bar served is unknown. The build clock is the wall clock
when the build starts, or an earlier ``now``; a later one is clamped to the wall clock, because REST
cuts bars by the wall clock.

The window keeps only its minutes before the first unknown one, because a reader scanning forward
from the exit must never step across minutes nobody knows into later ones. A window whose first day
is unknown keeps no rows. A contract that settled inside its window usually has neither an archive
nor a REST answer for the days after the settlement, so its window ends where its trading did. The
report lists every window cut short.

**A source failure stops the build instead.** An unreachable proxy (``ProxyUnavailableError``) and
any other rejection (``ProxyResponseError``) propagate. So does ``SourceUnavailableError``: a day
whose archive download *failed* (neither 200 nor 404 after the store's retries, ruling
R-ARCHIVE-FAILED-RAISES) and which REST cannot supply either. An outage says nothing about what
Binance holds, and a rejection is a fault to fix, so none of these may pass for missing minutes or
a ``None`` exit price.

**Relisted tickers** (rulings R-RELISTED-LIVES, R-LIFE-NAMES, R-EVENTS-AFTER-UNIVERSE). Events are
built after the universe, from the canonical notices and membership. These name a relisted ticker's
lives apart: its first life keeps the plain ticker, and each later life is
``<TICKER>@<YYYYMMDD>``, dated by its resumption. Binance archives and serves only the ticker
(``lifecycle.life_ticker``), but the rows keep the canonical name, so re-running ``lives``
afterwards changes nothing.

**The report** is JSON-ready and says where each window's minutes came from. Per
``(notice_id, symbol)`` it gives:

- ``source``: ``archive``, ``rest`` or ``archive+rest``, or ``none`` when no day could be read;
- the row count;
- ``unavailable_from``: the first unknown minute, or null;
- per day, the archive's status in the store and what was read: ``archive``, ``rest``,
  ``unavailable``, or ``skipped`` (after an unknown day). The day that made the window unknown also
  carries a ``reason``.

``unavailable`` lists the windows cut short, each with the reason.

**The build command** (``events_command``, ``top40v9_build.py events``, run after ``universe``)
writes ``klines_1m_events.parquet``, ``exits.parquet`` and ``events_1m_report.json`` into the
canonical directory: each through a temporary file, the report last, and only once the build has
completed. The report classes each window cut short against its notice's settlement. Minutes unknown
after it are expected: the contract had stopped trading. Minutes unknown before it are a gap in
Binance's data, and the command exits 4 so that someone looks.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    MAX_CONCURRENCY,
    STATUSES,
    ArchiveKey,
    ArchiveStore,
    StoreBusyError,
    read_kline_zip,
)
from crypto_trade.tournament.v9.acquire.proxy import (
    CLOSED_GRACE,
    INVALID_SYMBOL,
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
)
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.lifecycle import Notice, exit_time, life_ticker, notices_from_frame
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.snapshot import EXTRA_TABLES, validate_table

ARCHIVE_KIND = "klines_1m_daily"
# The window, from the announcement's floor hour, and how many Mondays back (the one at or before
# the notice included) a member gets one. Both decide which minutes a generation holds: tournament
# numbers, POLICY.lifecycle's (the POLICY batch).
WINDOW = pd.Timedelta(hours=POLICY.lifecycle.event_window_hours)
RECENT_WEEKS = POLICY.lifecycle.event_recent_weeks
INPUTS = ("notices.parquet", "membership.parquet")
OUTPUTS = ("klines_1m_events.parquet", "exits.parquet", "events_1m_report.json")
SOURCES = ("archive", "rest", "archive+rest", "none")

_SPEC = SPECS["klines_1m_events"]
_DTYPES = {"ts": TIMESTAMP, "str": STRING, "f8": np.dtype(np.float64), "i8": np.dtype(np.int64)}
_PRICES = ("open", "high", "low", "close", "volume")
_DAY = pd.Timedelta(days=1)
_WEEK = pd.Timedelta(weeks=1)
_MICROSECOND = pd.Timedelta(microseconds=1)
_MINUTE = pd.Timedelta(minutes=1)
_MINUTE_US = 60_000_000
_DAY_US = 24 * 60 * _MINUTE_US
_NO_PROXY = "no proxy to ask"


class SourceUnavailableError(RuntimeError):
    """A day of a window that no source could be read for, while nothing shows its minutes do not
    exist: its archive download failed (not a confirmed 404) and REST could not supply it. Rerun
    the build once data.binance.vision answers (ruling R-ARCHIVE-FAILED-RAISES)."""


class EventWindow(NamedTuple):
    """The 1m window ``[start, end)`` of one notice for one symbol."""

    notice_id: str
    symbol: str
    start: pd.Timestamp
    end: pd.Timestamp


@dataclasses.dataclass(frozen=True)
class ExitQuote:
    """A delisting exit. Its order goes in at ``exit_time`` and fills at ``price``, the open of the
    first traded 1m bar at or after it in the notice's own window, or ``None`` without one."""

    notice_id: str
    symbol: str
    exit_time: pd.Timestamp
    price: float | None


# --- windows --------------------------------------------------------------------------------------


def event_windows(
    notices: Iterable[Notice], membership: pd.DataFrame, *, recent_weeks: int = RECENT_WEEKS
) -> list[EventWindow]:
    """One window per ``(notice_id, symbol)`` whose symbol was a member in any of the
    ``recent_weeks`` Mondays at or before ``announced_at`` (a Monday equal to it counts):
    ``[floor(announced_at, hour), + 24 h)``, sorted by notice id and symbol.

    ``membership`` is the canonical weekly universe (``datasets.SPECS["membership"]``). Names must
    match exactly: a later life ``<TICKER>@<YYYYMMDD>`` (ruling R-LIFE-NAMES: dated by its
    resumption) is a symbol of its own, apart from the plain ticker of the first life.

    The default, ``RECENT_WEEKS``, is ``POLICY.lifecycle.event_recent_weeks`` (5).
    """

    if isinstance(recent_weeks, bool) or not isinstance(recent_weeks, int) or recent_weeks < 1:
        raise ValueError(f"recent_weeks must be a whole number of weeks >= 1, got {recent_weeks!r}")
    validate_frame("membership", membership)
    weeks = pd.DatetimeIndex(membership["week"]).as_unit("us").asi8.tolist()
    members = set(zip(weeks, membership["symbol"].tolist(), strict=True))
    seen: set[tuple[str, str]] = set()
    windows: list[EventWindow] = []
    for notice in notices:
        pair = _pair(notice)
        if pair in seen:
            raise ValueError(f"notice {notice.notice_id} names {notice.symbol} twice")
        seen.add(pair)
        announced = notice.announced_at
        monday = announced.normalize() - pd.Timedelta(days=announced.weekday())
        recent = (_us(monday - weeks_back * _WEEK) for weeks_back in range(recent_weeks))
        if any((week, notice.symbol) in members for week in recent):
            start = announced.floor("h").as_unit("us")
            windows.append(
                EventWindow(notice.notice_id, notice.symbol, start, (start + WINDOW).as_unit("us"))
            )
    return sorted(windows, key=_pair)


# --- the minutes ----------------------------------------------------------------------------------


def build_events_1m(
    store: ArchiveStore,
    windows: Iterable[tuple[str, str, pd.Timestamp, pd.Timestamp]],
    *,
    proxy: ProxyClient | None,
    client_factory: Callable[[], httpx.Client] | None = None,
    now: pd.Timestamp | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """The canonical ``klines_1m_events`` frame of ``windows`` (``event_windows``), and its report.

    The module docstring describes the sources and the report. ``client_factory`` makes the
    store's HTTP clients; when it is None, the store uses its own. ``now`` is the build clock: the
    wall clock when the build starts, or an earlier ``now`` (a later one is clamped to the wall
    clock, since REST cuts unclosed bars by it). A REST part of a window that ends later than
    ``clock - CLOSED_GRACE`` may still gain bars, so it is never reported complete. The report
    records the clock.

    Raises ``ProxyUnavailableError`` when the proxy cannot be reached, ``ProxyResponseError`` when
    it rejects a request for any reason but ``-1121``, and ``SourceUnavailableError`` for a day
    whose archive download failed and which REST cannot supply: none is evidence of missing
    minutes.
    A verified archive with a bar that does not open on a whole minute inside its own day raises
    ``ValueError``.
    """

    say = log or _quiet
    wall = _wall_now()
    clock = wall if now is None else min(_instant(now, "now"), wall)
    plan = _checked(windows)
    keys = sorted({key for window in plan for key in _keys(window)})
    if keys:
        say(f"events_1m: {len(plan)} windows touch {len(keys)} daily 1m archives")
        store.fetch(
            keys,
            concurrency=MAX_CONCURRENCY,
            recheck_absent=True,
            client_factory=client_factory,
        )
    statuses = {key: store.status(key) for key in keys}
    archives: dict[ArchiveKey, pd.DataFrame] = {}
    pieces = [_empty()]
    provenance: list[dict[str, Any]] = []
    for window in plan:
        rows, record = _window_minutes(window, statuses, archives, store, proxy, clock)
        pieces.append(rows)
        provenance.append(record)
    frame = pd.concat(pieces, ignore_index=True)
    frame = frame.sort_values(list(_SPEC.key), kind="stable", ignore_index=True)
    validate_frame("klines_1m_events", frame)
    report = _report(plan, keys, statuses, frame, provenance, clock)
    say(
        f"events_1m: {len(frame)} rows for {len(plan)} windows, by source {report['sources']}; "
        f"{len(report['unavailable'])} windows cut short by unknown minutes"
    )
    return frame, report


def _window_minutes(
    window: EventWindow,
    statuses: dict[ArchiveKey, str],
    archives: dict[ArchiveKey, pd.DataFrame],
    store: ArchiveStore,
    proxy: ProxyClient | None,
    clock: pd.Timestamp,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """One window's rows, read day by day up to its first unknown minute, and its record."""

    ticker = life_ticker(window.symbol)
    parts: list[pd.DataFrame] = [_empty()]
    days: list[dict[str, Any]] = []
    used: set[str] = set()
    unknown: pd.Timestamp | None = None
    for day in _days(window):
        key = ArchiveKey(ARCHIVE_KIND, ticker, day)
        first = _day_start(day)
        lo, hi = max(window.start, first), min(window.end, first + _DAY)
        record: dict[str, Any] = {"day": day, "archive": statuses[key]}
        if unknown is not None:
            days.append({**record, "source": "skipped", "rows": 0})
            continue
        if statuses[key] == "ok":
            if key not in archives:
                archives[key] = _read_day(store, key)
            bars, source, open_from, reason = archives[key], "archive", None, None
        else:
            bars, open_from, reason = _rest(proxy, ticker, lo, hi, clock)
            source = "rest"
            if bars is None and statuses[key] != "absent":
                raise SourceUnavailableError(
                    f"{key}: the archive's status is {statuses[key]!r}, not a confirmed 404, "
                    f"and REST cannot supply [{lo.isoformat()}, {hi.isoformat()}) of "
                    f"{window.symbol} either: {reason}. Rerun once data.binance.vision answers."
                )
        if bars is None:
            unknown = lo
            days.append({**record, "source": "unavailable", "rows": 0, "reason": reason})
            continue
        stop = hi if open_from is None else open_from
        times = bars["open_time"]
        rows = _as_events(bars[(times >= lo) & (times < stop)], window)
        parts.append(rows)
        used.add(source)
        days.append({**record, "source": source, "rows": len(rows)})
        if open_from is not None:
            unknown = open_from
            days[-1]["reason"] = reason
    frame = pd.concat(parts, ignore_index=True)
    return frame, {
        "notice_id": window.notice_id,
        "symbol": window.symbol,
        "ticker": ticker,
        "start": window.start.isoformat(),
        "end": window.end.isoformat(),
        "source": "+".join(sorted(used)) or "none",
        "rows": len(frame),
        "unavailable_from": None if unknown is None else unknown.isoformat(),
        "days": days,
    }


def _rest(
    proxy: ProxyClient | None,
    ticker: str,
    lo: pd.Timestamp,
    hi: pd.Timestamp,
    clock: pd.Timestamp,
) -> tuple[pd.DataFrame | None, pd.Timestamp | None, str | None]:
    """The proxy's 1m bars of ``ticker`` in ``[lo, hi)`` (None: no bar is known), the first
    unknown minute after them (None: no such minute), and why those minutes are unknown.

    Only these leave minutes unknown: no proxy, fapi's ``-1121`` (it no longer lists the
    contract), an answer without a bar, and a range reaching past the bars closed by ``clock``.
    In that last case, every minute after the last bar served is unknown. Any other rejection
    re-raises, and ``ProxyUnavailableError`` is never caught."""

    if proxy is None:
        return None, lo, _NO_PROXY
    try:
        bars = proxy.klines(ticker, "1m", lo, hi)
    except ProxyResponseError as error:
        if error.code != INVALID_SYMBOL:
            raise
        return None, lo, f"fapi no longer lists {ticker}: {error}"
    open_ = hi > clock - CLOSED_GRACE  # bars at the end of the range may not have closed yet
    if bars.empty:  # no archive and no bar: unknown minutes, not a day without trades
        late = f", by the build clock {clock.isoformat()}" if open_ else ""
        span = f"[{lo.isoformat()}, {hi.isoformat()})"
        return None, lo, f"REST holds no 1m bar of {ticker} in {span}{late}"
    after = (bars["open_time"].max() + _MINUTE).as_unit("us")
    if open_ and after < hi:
        return (
            bars,
            after,
            f"no REST bar of {ticker} from {after.isoformat()} had closed by the build clock "
            f"{clock.isoformat()}",
        )
    return bars, None, None


def _read_day(store: ArchiveStore, key: ArchiveKey) -> pd.DataFrame:
    """One verified daily 1m archive; every bar must open on a whole minute of its own day."""

    frame = read_kline_zip(store.path(key), key.symbol, source="archive")
    stamps = pd.DatetimeIndex(frame["open_time"]).as_unit("us").asi8
    off = stamps % _MINUTE_US != 0
    if off.any():
        at = frame["open_time"].iat[int(np.argmax(off))]
        raise ValueError(f"{key}: a bar opens off the minute at {at}")
    first = _us(_day_start(key.period))
    outside = (stamps < first) | (stamps >= first + _DAY_US)
    if outside.any():
        at = frame["open_time"].iat[int(np.argmax(outside))]
        raise ValueError(f"{key}: a bar opens outside {key.period} at {at}")
    return frame


def _as_events(bars: pd.DataFrame, window: EventWindow) -> pd.DataFrame:
    """``bars_1h``-shaped bars as ``klines_1m_events`` rows of ``window``."""

    count = len(bars)
    columns: dict[str, Any] = {
        "notice_id": pd.array([window.notice_id] * count, dtype=STRING),
        "open_time": pd.DatetimeIndex(bars["open_time"]).as_unit("us"),
        "symbol": pd.array([window.symbol] * count, dtype=STRING),
        "trades": bars["trades"].to_numpy(dtype=np.int64),
    }
    for name in _PRICES:
        columns[name] = bars[name].to_numpy(dtype=np.float64)
    return pd.DataFrame({column: columns[column] for column, _ in _SPEC.columns})


def _report(
    plan: list[EventWindow],
    keys: list[ArchiveKey],
    statuses: dict[ArchiveKey, str],
    frame: pd.DataFrame,
    provenance: list[dict[str, Any]],
    clock: pd.Timestamp,
) -> dict[str, Any]:
    archives = Counter(statuses.values())
    sources = Counter(record["source"] for record in provenance)
    return {
        "clock": clock.isoformat(),
        "windows": len(plan),
        "rows": len(frame),
        "archives": {
            "kind": ARCHIVE_KIND,
            "keys": len(keys),
            **{status: archives[status] for status in STATUSES},
        },
        "sources": {source: sources[source] for source in SOURCES},
        "unavailable": [
            {
                "notice_id": record["notice_id"],
                "symbol": record["symbol"],
                "from": record["unavailable_from"],
                "reason": next(day["reason"] for day in record["days"] if "reason" in day),
            }
            for record in provenance
            if record["unavailable_from"] is not None
        ],
        "provenance": provenance,
    }


def _checked(windows: Iterable[tuple[str, str, pd.Timestamp, pd.Timestamp]]) -> list[EventWindow]:
    """``windows`` as ``EventWindow``s sorted by notice and symbol; malformed ones raise."""

    plan: list[EventWindow] = []
    for item in windows:
        try:
            notice_id, symbol, start, end = item
        except (TypeError, ValueError):
            raise ValueError(f"a window is (notice_id, symbol, start, end), got {item!r}") from None
        for name, value in (("notice_id", notice_id), ("symbol", symbol)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"a window's {name} must be a non-empty string, got {value!r}")
        start, end = _instant(start, "a window's start"), _instant(end, "a window's end")
        if end <= start:
            raise ValueError(f"window {notice_id}/{symbol}: end {end} is not after start {start}")
        life_ticker(symbol)  # a malformed life name raises here, before any download
        plan.append(EventWindow(notice_id, symbol, start, end))
    counts = Counter(map(_pair, plan))
    twice = sorted(pair for pair, count in counts.items() if count > 1)
    if twice:
        raise ValueError(f"windows named twice, one per notice and symbol (R-1M-KEY): {twice}")
    return sorted(plan, key=_pair)


def _keys(window: EventWindow) -> list[ArchiveKey]:
    ticker = life_ticker(window.symbol)
    return [ArchiveKey(ARCHIVE_KIND, ticker, day) for day in _days(window)]


def _days(window: EventWindow) -> list[str]:
    """The UTC days ``[start, end)`` touches, as archive periods."""

    first, last = window.start.normalize(), (window.end - _MICROSECOND).normalize()
    return [day.strftime("%Y-%m-%d") for day in pd.date_range(first, last, freq="D")]


# --- the build command ----------------------------------------------------------------------------


def events_command(
    *,
    raw: Path,
    canonical: Path,
    rest: bool,
    log: Callable[[str], None],
    recent_weeks: int = RECENT_WEEKS,
    store: ArchiveStore | None = None,
    client_factory: Callable[[], httpx.Client] | None = None,
    proxy_factory: Callable[[], ProxyClient] | None = None,
) -> int:
    """The ``top40v9_build.py events`` command: the 1m windows of the canonical notices and
    membership (after ``lives`` and ``universe``), built from the archive store under ``raw``
    (``store``, by default ``ArchiveStore(raw)``) and, unless ``rest`` is False, the proxy
    (``proxy_factory``, by default ``ProxyClient``). It writes ``OUTPUTS`` into ``canonical``
    once the build has completed.

    Exit codes (ruling R-EXIT-CODES):

    - 0: written; no window has unexplained missing minutes before its notice's settlement.
      A source-bound approved unknown suffix stays explicitly incomplete and guarded at runtime.
    - 4: written, but a window lacks minutes before its notice's settlement: a gap in Binance's
      data that someone must look at (``review.before_settlement`` in the report).
    - 2: no table written; the earlier outputs removed; the report records the refusal. An input
      is missing, the store is busy, the proxy is unavailable, or a failed archive day cannot be
      read from REST either (``SourceUnavailableError``). Rerun later.
    - 3: no table written; the earlier outputs removed; the report records the refusal. The proxy
      rejected a request (other than -1121), or an input or archive is not canonical.

    Every run first removes the earlier ``OUTPUTS``, so none outlives a run that replaces it,
    whatever its exit. An exit 2 or 3 then writes only ``events_1m_report.json``: its status, the
    reason, the inputs and the removed outputs, with no tables (``outputs`` empty).
    """

    paths = {name: canonical / name for name in INPUTS}
    removed = [name for name in OUTPUTS if (canonical / name).exists()]
    for name in removed:
        (canonical / name).unlink()
        log(f"removed the earlier {canonical / name}")
    inputs: dict[str, dict[str, Any]] = {
        name: {"sha256": _sha256(path) if path.is_file() else None} for name, path in paths.items()
    }

    def refuse(status: int, reason: str) -> int:
        log(f"not built (exit {status}): {reason}")
        if canonical.is_dir():
            report = {
                "status": status,
                "built_at": _wall_now().isoformat(),
                "error": reason,
                "raw": str(raw),
                "canonical": str(canonical),
                "rest": rest,
                "inputs": inputs,
                "removed_stale_outputs": removed,
                "outputs": {},
            }
            _write_report(canonical, report)
        return status

    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        return refuse(2, f"{', '.join(missing)} missing; run lives and universe first")
    proxy: ProxyClient | None = None
    try:
        notice_frame = pd.read_parquet(paths["notices.parquet"])
        notices = notices_from_frame(notice_frame)
        membership = pd.read_parquet(paths["membership.parquet"])
        from .unobserved import CANONICAL_NAME, load_canonical, minute_coverage

        unknown = load_canonical(
            canonical,
            pd.read_parquet(canonical / "bars_1h.parquet")
            if (canonical / CANONICAL_NAME).is_file()
            else None,
            notice_frame,
        )
        inputs["notices.parquet"]["rows"] = len(notices)
        inputs["membership.parquet"]["rows"] = len(membership)
        windows = event_windows(notices, membership, recent_weeks=recent_weeks)
        log(
            f"events_1m: {len(windows)} windows of {len(notices)} notices (members in the "
            f"{recent_weeks} Mondays at or before each)"
        )
        proxy = (proxy_factory or ProxyClient)() if rest else None
        frame, build = build_events_1m(
            store if store is not None else ArchiveStore(raw, log=log),
            windows,
            proxy=proxy,
            client_factory=client_factory,
            log=log,
        )
        pairs = {_pair(window) for window in windows}
        held = [notice for notice in notices if _pair(notice) in pairs]
        exits = exits_frame((exit_quote(notice, frame) for notice in held), notices=held)
        unknown_minutes = minute_coverage(canonical, unknown, windows, build["unavailable"], frame)
    except (ProxyUnavailableError, SourceUnavailableError, StoreBusyError) as error:
        return refuse(2, f"{type(error).__name__}: {error}")
    except (ProxyResponseError, ValueError) as error:  # a DatasetError is a ValueError
        return refuse(3, f"{type(error).__name__}: {error}")
    finally:
        if proxy is not None:
            proxy.close()
    review = _review(build, held, unobserved=unknown)
    status = 4 if review["before_settlement"] else 0
    report: dict[str, Any] = {
        "status": status,
        "built_at": _wall_now().isoformat(),
        "raw": str(raw),
        "canonical": str(canonical),
        "rest": rest,
        "recent_weeks": recent_weeks,
        "window_hours": int(WINDOW // pd.Timedelta(hours=1)),
        "inputs": inputs,
        "build": build,
        "review": review,
        "unobserved_trade_data": unknown_minutes,
        "exits": _exits_summary(exits, build),
        "removed_stale_outputs": removed,
    }
    _publish(canonical, frame, exits, report)
    _summarise(report, log)
    return status


def _review(
    build: dict[str, Any], notices: Iterable[Notice], *, unobserved=None
) -> dict[str, list[dict[str, Any]]]:
    """Each window cut short, classed against its notice's settlement: unknown minutes after it are
    expected (the contract had stopped trading); before it, or without one, they need a look."""

    settled = {_pair(notice): notice.settlement_at for notice in notices}
    review: dict[str, list[dict[str, Any]]] = {"after_settlement": [], "before_settlement": []}
    windows = {
        (record["notice_id"], record["symbol"]): record for record in build.get("provenance", [])
    }
    if unobserved is not None:
        review["reviewed_unobserved_trade_data"] = []
    for item in build["unavailable"]:
        at = settled.get((item["notice_id"], item["symbol"]))
        after = at is not None and pd.Timestamp(item["from"]) >= at
        entry = {**item, "settlement_at": None if at is None else at.isoformat()}
        if not after and unobserved is not None:
            from .unobserved import approved_minute_suffix

            window = windows.get((item["notice_id"], item["symbol"]))
            if window is not None and approved_minute_suffix(
                unobserved, item, settlement=at, window_end=window["end"]
            ):
                review["reviewed_unobserved_trade_data"].append(entry)
                continue
        review["after_settlement" if after else "before_settlement"].append(entry)
    return review


def _exits_summary(exits: pd.DataFrame, build: dict[str, Any]) -> dict[str, Any]:
    windows = {(record["notice_id"], record["symbol"]): record for record in build["provenance"]}
    unpriced = []
    for row in exits[exits["price"].isna()].itertuples(index=False):
        record = windows[(row.notice_id, row.symbol)]
        unknown = record["unavailable_from"]
        unpriced.append(
            {
                "notice_id": row.notice_id,
                "symbol": row.symbol,
                "exit_time": row.exit_time.isoformat(),
                "window_rows": record["rows"],
                "cause": (
                    "no traded minute at or after the exit"
                    if unknown is None
                    else f"minutes unknown from {unknown}"
                ),
            }
        )
    return {
        "rows": len(exits),
        "priced": int(exits["price"].notna().sum()),
        "without_price": unpriced,
    }


def _write_report(canonical: Path, report: dict[str, Any]) -> None:
    """The report alone, through a temporary file (a refused run's record)."""

    part = canonical / f".{OUTPUTS[2]}.part"
    try:
        part.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(part, canonical / OUTPUTS[2])
    finally:
        part.unlink(missing_ok=True)


def _publish(
    canonical: Path, frame: pd.DataFrame, exits: pd.DataFrame, report: dict[str, Any]
) -> None:
    """Write the outputs as temporary files, then rename each into place, the report last."""

    parts: list[tuple[Path, Path]] = []
    try:
        receipts: dict[str, dict[str, Any]] = {}
        for name, table in zip(OUTPUTS[:2], (frame, exits), strict=True):
            part = canonical / f".{name}.part"
            parts.append((part, canonical / name))
            table.to_parquet(part, compression="zstd", index=False)
            receipts[name] = {
                "rows": len(table),
                "bytes": part.stat().st_size,
                "sha256": _sha256(part),
            }
        report["outputs"] = receipts
        part = canonical / f".{OUTPUTS[2]}.part"
        parts.append((part, canonical / OUTPUTS[2]))
        part.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        for part, target in parts:
            os.replace(part, target)
    finally:
        for part, _ in parts:
            part.unlink(missing_ok=True)


def _summarise(report: dict[str, Any], log: Callable[[str], None]) -> None:
    build = report["build"]
    log(
        f"events_1m: {build['windows']} windows, {build['rows']} rows; windows by source "
        f"{build['sources']}; archives {build['archives']}"
    )
    for side in ("after_settlement", "before_settlement"):
        for item in report["review"][side]:
            log(
                f"events_1m: {item['notice_id']}/{item['symbol']} minutes unknown from "
                f"{item['from']}, {side.replace('_', ' ')} {item['settlement_at']}: "
                f"{item['reason']}"
            )
    exits = report["exits"]
    log(f"events_1m: {exits['rows']} exits, {exits['priced']} with a price")
    for item in exits["without_price"]:
        log(f"events_1m: no exit price for {item['notice_id']}/{item['symbol']}: {item['cause']}")
    for name, receipt in report["outputs"].items():
        log(f"events_1m: wrote {name}: {receipt['rows']} rows, sha256 {receipt['sha256']}")
    log(f"events_1m: status {report['status']}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- the exit quote -------------------------------------------------------------------------------


def exit_quote(notice: Notice, minutes: pd.DataFrame) -> ExitQuote:
    """Where ``notice``'s exit fills: the open of the first 1m bar of its own window (the rows of
    ``minutes``, a ``klines_1m_events`` frame, with its notice id *and* symbol, ruling R-1M-KEY)
    with ``open_time >= exit_time(notice)`` and ``trades > 0``. ``price`` is None when the window
    has no such bar, or no rows at all."""

    at = exit_time(notice)
    own = (minutes["notice_id"] == notice.notice_id).to_numpy(dtype=bool) & (
        minutes["symbol"] == notice.symbol
    ).to_numpy(dtype=bool)
    after = (minutes["open_time"] >= at).to_numpy(dtype=bool)
    traded = (minutes["trades"] > 0).to_numpy(dtype=bool)
    rows = np.flatnonzero(own & after & traded)
    if not rows.size:
        return ExitQuote(notice.notice_id, notice.symbol, at, None)
    first = rows[int(minutes["open_time"].iloc[rows].argmin())]
    return ExitQuote(notice.notice_id, notice.symbol, at, float(minutes["open"].iloc[first]))


def exits_frame(quotes: Iterable[ExitQuote], *, notices: Iterable[Notice]) -> pd.DataFrame:
    """``quotes`` as the canonical ``exits`` table (``snapshot.EXTRA_TABLES``), sorted by notice id
    and symbol; a quote without a price has a NaN price.

    Every quote must belong to one of ``notices`` and carry its ``lifecycle.exit_time``, as
    ``exit_quote`` builds it; anything else raises ``ValueError``. The generation's cross-check
    only asks that an exit is not before its notice, so the exit instant is pinned here."""

    by_pair: dict[tuple[str, str], Notice] = {}
    for notice in notices:
        if by_pair.setdefault(_pair(notice), notice) != notice:
            raise ValueError(f"notice {notice.notice_id} names {notice.symbol} twice, differently")
    ordered = sorted(quotes, key=_pair)
    for quote in ordered:
        owner = by_pair.get(_pair(quote))
        if owner is None:
            raise ValueError(f"exit quote {quote.notice_id}/{quote.symbol} has no notice")
        expected = exit_time(owner)
        if not (isinstance(quote.exit_time, pd.Timestamp) and quote.exit_time == expected):
            raise ValueError(
                f"exit quote {quote.notice_id}/{quote.symbol}: exit_time {quote.exit_time!r} is "
                f"not lifecycle.exit_time of its notice, {expected}"
            )
    values: dict[str, Any] = {
        "notice_id": pd.array([quote.notice_id for quote in ordered], dtype=STRING),
        "symbol": pd.array([quote.symbol for quote in ordered], dtype=STRING),
        "exit_time": pd.Series([quote.exit_time for quote in ordered], dtype=TIMESTAMP),
        "price": np.asarray(
            [np.nan if quote.price is None else float(quote.price) for quote in ordered],
            dtype=np.float64,
        ),
    }
    frame = pd.DataFrame({column: values[column] for column, _ in EXTRA_TABLES["exits"].columns})
    return validate_table("exits", frame)


# --- helpers --------------------------------------------------------------------------------------


def _pair(item: Notice | EventWindow | ExitQuote) -> tuple[str, str]:
    return item.notice_id, item.symbol


def _empty() -> pd.DataFrame:
    return pd.DataFrame(
        {column: pd.Series([], dtype=_DTYPES[kind]) for column, kind in _SPEC.columns}
    )


def _instant(value: object, name: str) -> pd.Timestamp:
    if not isinstance(value, pd.Timestamp) or value.tzinfo is None:
        raise ValueError(f"{name} must be a tz-aware UTC pandas Timestamp: {value!r}")
    return value.tz_convert("UTC").as_unit("us")


def _day_start(day: str) -> pd.Timestamp:
    return pd.Timestamp(day, tz="UTC").as_unit("us")


def _us(stamp: pd.Timestamp) -> int:
    return int(stamp.value // 1000)


def _wall_now() -> pd.Timestamp:
    """The wall clock, in UTC microseconds: the latest build clock a build may use."""

    return pd.Timestamp.now(tz="UTC").as_unit("us")


def _quiet(message: str) -> None:
    pass
