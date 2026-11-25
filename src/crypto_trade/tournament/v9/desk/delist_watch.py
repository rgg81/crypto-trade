"""The delisting detector: every 5 minutes, the first delisting signal per symbol, written to a
hash-chained notices log (spec §10, rule R8; Task 35).

A paper desk closes a position ``delisting_latency_minutes`` after Binance announces the contract's
delisting, so it needs to know *when it learned* of each delisting. One cycle (``watch_once``)
reads two sources, exchangeInfo first so that nothing on the CMS side can starve it:

- **exchangeInfo and the price ticker**, through the proxy. A USDT perpetual signals when its
  ``deliveryDate`` is off the perpetual placeholder, or its ``status`` is neither ``TRADING`` nor
  ``PENDING_TRADING`` (a listing, never a delisting). ``serverTime`` is recorded and never judged:
  the content is checked against the ticker read beside it (``common.content_mismatch``, ruling
  R-EXCHANGEINFO-CONTENT-FRESHNESS), and its signals are processed on every cycle.
- **The CMS announcements**, directly from bapi: page 1 of the catalogs 161, 48, 157 and 49, through
  Task 5's ``notices.list_page``. Each listing is recorded (``record_listing``, so ``announced_at``
  is the later of ``publishDate`` and the first-seen ``releaseDate``, R-ANNOUNCED-AT); each article
  the title filter wants is fetched once into a ``NoticeArchive`` (default ``<log dir>/cms``) and
  parsed. A catalog page or an article that fails is recorded and asked again next cycle; the rest
  of the cycle goes on. The CMS has its own deadline, ``CMS_RESERVE`` before the cycle's, and its
  per-cycle pacer refuses any wait (spacing or retry back-off) that would end past it.

**Lives (ruling R-NOTICE-LIFE).** A notice belongs to the ticker life it falls in. The current
life starts at the ticker's exchangeInfo ``onboardDate`` (logged as ``onboard`` entries, so a cycle
without exchangeInfo uses the last one seen). A CMS notice whose settlement (or, undated, its
announcement) is before the current onboard belongs to an earlier life: a ``history`` entry, never a
signal. A logged signal is the current life's only if its settlement (or, undated, its
``observed_at``) is not before the current onboard; a relisted ticker can therefore signal again. A
cycle without exchangeInfo defers the CMS notices of a symbol whose onboard it has never seen (a
first cycle): they are judged, and logged, by the next cycle that reads exchangeInfo.

**First signal wins; revisions follow.** A symbol's first signal is logged with ``notice_id``,
``symbol``, ``announced_at``, ``observed_at``, ``written_at`` and ``source`` (and the settlement,
kind, title, url and raw sha256); it is what the desks exit on. A later CMS notice naming a
signalled symbol is logged as a ``revision`` with the same fields (a postponement, a new date), so
the forward store's pending set reads the latest revision visible at t (R-NOTICE-WRITTEN-AT).

**Times.** ``observed_at`` is the cycle's ``now``: the cycle's deadline is shorter than the
delisting latency, so an exit at ``observed_at + latency`` comes after the cycle that saw it ended.
``written_at`` is when the entry was written; a notice is *available* to the forward store at the
later of the two. Every cycle ends with a ``cycle`` entry, the heartbeat: ``started_at``,
``completed_at``, ``complete``, ``cms_complete`` (all four listing pages read),
``cms_outage_since``, the content-mismatch count and the failure streaks. The live append computes
a week's universe only after a complete cycle that started at or after the Monday's decision time.

**Health (ruling R-DETECTOR-HEALTH).** A cycle is *complete* when it read exchangeInfo and the
ticker and judged the content fresh (a mismatch on no more than ``exchange_info_mismatch_cycles``
cycles), whatever the CMS did: a CMS failure has its own alerts, and exchangeInfo covers the
delistings meanwhile. A CMS that has not listed every catalog for more than
``POLICY.live.cms_outage_hours`` ends the complete cycles (a ``DETECTOR-STALE`` alert, once per
outage). ``detector_health`` judges a log at a time: ``STALE`` when its newest complete cycle ended
more than ``detector_stale_minutes`` before, or the CMS outage is that long; the live append raises
the same ``DETECTOR-STALE``. Each cycle writes the verdict to the status file beside the log
(``<log>.status.json``, for the watchdog: ``stale_after`` says when an OK turns STALE if no cycle
completes) -- ``REFUSED``, with a ``NOTICES-LOG-MALFORMED`` alert, when the log does not verify.

**The log** (``notices_log``) is append-only on disk, verified incrementally from a checkpoint
beside it, and every entry is checked against the schema of its kind: a malformed entry is
``NoticesLogError`` (exit 3), and nothing is written after it.

**Alerts** are logged once per key and make the cycle exit 4 (written for review):

- ``UNPARSEABLE-NOTICE``: an article the filter wants that ``parse_article`` refuses, or a title
  about a Futures contract's termination from which nothing parses;
- ``DELIVERY-WITHOUT-NOTICE``: a ``deliveryDate`` set, moved or withdrawn with no CMS notice whose
  settlement matches it within ``match_tolerance_hours`` (the STG lesson);
- ``STALE-EXCHANGE-INFO``: a content mismatch for more than ``exchange_info_mismatch_cycles``
  consecutive cycles (once per episode);
- ``CMS-UNAVAILABLE`` / ``CMS-ARTICLE-UNAVAILABLE``: a listing page or an article that failed on
  ``CMS_FAILURE_CYCLES`` consecutive cycles (once per streak);
- ``DETECTOR-STALE``: a CMS outage longer than ``cms_outage_hours`` (once per outage).

**Incidents.** A 403 or 418 from the CMS (or a 429 that outlasted every retry), or a 403 from the
proxy, is a ban: an ``incident`` entry backs that source off for ``BAN_BACKOFF``, and the cycle
exits 2. Any other failure is transient (exit 2). A log that does not verify, or holds a malformed
entry, raises ``NoticesLogError`` (exit 3).
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.acquire.proxy import (
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
    TickerPrices,
)
from crypto_trade.tournament.v9.desk import notices_log as log_file
from crypto_trade.tournament.v9.desk.common import (
    ACTIVE_STATUSES,
    BAN_BACKOFF,
    PLACEHOLDER_MS,
    Alert,
    content_mismatch,
    exclusive,
    is_usdt_perpetual_symbol,
    jsonable,
    server_time,
)
from crypto_trade.tournament.v9.desk.notices_log import SOURCES, NoticesLogError
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.windows import utc

# Operational constants, not tournament rules (ruling R-TRANSPORT-CONSTANTS):
# - one cycle's network phase; shorter than the delisting latency (see the module docstring);
WATCH_DEADLINE = pd.Timedelta(minutes=4)
# - the CMS stops this long before the cycle's deadline, so the cycle always gets to write;
CMS_RESERVE = pd.Timedelta(seconds=20)
# - a listing page or an article failing on this many consecutive cycles raises an alert.
CMS_FAILURE_CYCLES = 3
if not WATCH_DEADLINE < pd.Timedelta(minutes=POLICY.lifecycle.delisting_latency_minutes):
    raise RuntimeError("the detector's deadline must be shorter than the delisting latency")

ALERTS = (
    "UNPARSEABLE-NOTICE",
    "DELIVERY-WITHOUT-NOTICE",
    "STALE-EXCHANGE-INFO",
    "CMS-UNAVAILABLE",
    "CMS-ARTICLE-UNAVAILABLE",
    "DETECTOR-STALE",
    "NOTICES-LOG-MALFORMED",  # in the status file: the log itself cannot take it
)
NOTICE_ENTRIES = ("signal", "revision")  # the entries the forward store merges
# A title about a Futures contract (as opposed to a spot pair): with a lifecycle word, nothing
# parsed from it is suspicious.
_FUTURES_TITLE = re.compile(r"futures|perpetual|usd[Ⓢⓢs]?-m", re.I)


class DetectorBusyError(RuntimeError):
    """Another cycle holds the notices log's lock."""


class CycleDeadlineError(RuntimeError):
    """The cycle's (or the CMS phase's) deadline came before a request or a wait could end."""


@dataclasses.dataclass(frozen=True)
class Signal:
    """One logged notice: the first for its symbol (``entry="signal"``) or a later CMS notice for a
    signalled symbol (``entry="revision"``)."""

    notice_id: str
    symbol: str  # the exchange ticker
    announced_at: pd.Timestamp
    observed_at: pd.Timestamp
    written_at: pd.Timestamp
    source: str  # "cms" or "exchange_info"
    settlement_at: pd.Timestamp | None
    kind: str  # "delist", "swap" or "settlement"
    title: str
    url: str
    raw_sha256: str
    entry: str = "signal"

    @property
    def available_at(self) -> pd.Timestamp:
        """When the forward store may know it: the later of its observation and its writing."""

        return max(self.observed_at, self.written_at)


@dataclasses.dataclass(frozen=True)
class Health:
    """A notices log's health at ``checked_at`` (ruling R-DETECTOR-HEALTH)."""

    state: str  # "OK" or "STALE"
    reasons: tuple[str, ...]
    checked_at: pd.Timestamp
    stale_after: pd.Timestamp | None  # when OK turns STALE unless another cycle completes
    last_started_at: str | None  # the newest heartbeat's start
    last_completed_at: str | None  # the newest complete heartbeat's end
    cms_outage_since: str | None

    def status(self) -> dict[str, Any]:
        """The status file's body (R-DETECTOR-HEALTH, for the watchdog)."""

        return jsonable(
            {
                "state": self.state,
                "reasons": list(self.reasons),
                "checked_at": self.checked_at,
                "stale_after": self.stale_after,
                "last_started_at": self.last_started_at,
                "last_completed_at": self.last_completed_at,
                "cms_outage_since": self.cms_outage_since,
                "detector_stale_minutes": POLICY.live.detector_stale_minutes,
                "cms_outage_hours": POLICY.live.cms_outage_hours,
            }
        )


def detector_health(
    last_cycle: Mapping[str, Any] | None,
    last_complete: Mapping[str, Any] | None,
    now: pd.Timestamp,
) -> Health:
    """The health of a log whose newest heartbeat is ``last_cycle`` and newest complete one
    ``last_complete``, at ``now``: STALE when no complete cycle ended in the last
    ``detector_stale_minutes``, or the CMS has not listed every catalog for more than
    ``cms_outage_hours``."""

    now = utc(now)
    reasons = []
    ended = None if last_complete is None else utc(last_complete["completed_at"])
    stale_after = (
        None if ended is None else ended + pd.Timedelta(minutes=POLICY.live.detector_stale_minutes)
    )
    if stale_after is None:
        reasons.append("no complete detector cycle")
    elif now > stale_after:
        reasons.append(
            f"the newest complete cycle ended {ended}, more than "
            f"{POLICY.live.detector_stale_minutes} minutes before {now}"
        )
    outage = None if last_cycle is None else last_cycle.get("cms_outage_since")
    if outage is not None and now - utc(outage) > pd.Timedelta(hours=POLICY.live.cms_outage_hours):
        reasons.append(
            f"the CMS has not listed every catalog since {outage}, more than "
            f"{POLICY.live.cms_outage_hours} hours"
        )
    return Health(
        "STALE" if reasons else "OK",
        tuple(reasons),
        now,
        stale_after,
        None if last_cycle is None else last_cycle["started_at"],
        None if last_complete is None else last_complete["completed_at"],
        outage,
    )


@dataclasses.dataclass(frozen=True)
class WatchReport:
    observed_at: pd.Timestamp  # the cycle's start
    completed_at: pd.Timestamp  # when its entries were written
    complete: bool  # exchangeInfo and the ticker read, the content fresh, no long CMS outage
    cms_complete: bool  # every listing page was read
    signals: tuple[Signal, ...]  # logged this cycle
    revisions: tuple[Signal, ...]  # later notices for signalled symbols, logged this cycle
    history: int  # notices of an earlier life, logged this cycle
    repeats: int  # notices already logged, or a signalled symbol seen again: counted only
    alerts: tuple[Alert, ...]  # new this cycle
    incidents: tuple[Mapping[str, Any], ...]  # bans logged this cycle
    failures: tuple[tuple[str, str], ...]  # (source or item, error): asked again next cycle
    backing_off: Mapping[str, pd.Timestamp]  # source -> until: not asked this cycle
    articles: int  # CMS articles listed (page 1 of every catalog read)
    exchange_info_mismatch: int  # consecutive cycles whose exchangeInfo content disagreed
    server_time: str | None  # exchangeInfo's serverTime, recorded and never judged
    entries: int  # log entries after this cycle
    head: str
    health: Health  # the log's health after this cycle (also in the status file)
    deferred: int = 0  # CMS notices left for a cycle that reads exchangeInfo
    reverified: bool = False  # every line of the log was verified (on demand, or daily)

    @property
    def exit_code(self) -> int:
        """4 when an alert needs review, else 2 when a source failed or backs off, else 0."""

        if self.alerts:
            return 4
        if self.failures or self.backing_off or self.incidents:
            return 2
        return 0


@dataclasses.dataclass(frozen=True)
class LogState:
    signals: Mapping[str, Mapping[str, Any]]  # symbol -> its latest signal entry
    noticed: frozenset[tuple[str, str]]  # (notice_id, symbol) logged as signal/revision/history
    deliveries: Mapping[str, int]  # symbol -> the last deliveryDate seen (ms)
    onboard: Mapping[str, int]  # symbol -> the last onboardDate seen (ms)
    alert_keys: frozenset[str]
    backoff: Mapping[str, pd.Timestamp]  # source -> until, from its latest ban
    settled: Mapping[str, tuple[pd.Timestamp, ...]]  # symbol -> every CMS settlement logged
    last_cycle: Mapping[str, Any] | None  # the latest heartbeat
    last_complete: Mapping[str, Any] | None  # the latest complete heartbeat


def health_of(chain: Sequence[Mapping[str, Any]], now: pd.Timestamp) -> Health:
    """``detector_health`` of a verified chain at ``now``."""

    state = log_state(chain)
    return detector_health(state.last_cycle, state.last_complete, now)


# --------------------------------------------------------------------------------------------------
# the log


def read_notices_log(path: Path, *, full: bool = False) -> list[dict[str, Any]]:
    """Every entry of the notices log at ``path``, verified from its checkpoint (every line with
    ``full``) and checked against the schemas (a missing log is empty). Raises
    ``NoticesLogError``."""

    return log_file.read_log(Path(path), full=full).entries


def _time(value: str | None) -> pd.Timestamp | None:
    return None if value is None else utc(value)


def _iso(value: pd.Timestamp | None) -> str | None:
    return None if value is None else utc(value).isoformat()


def signal_of(entry: Mapping[str, Any]) -> Signal:
    return Signal(
        notice_id=entry["notice_id"],
        symbol=entry["symbol"],
        announced_at=utc(entry["announced_at"]),
        observed_at=utc(entry["observed_at"]),
        written_at=utc(entry["written_at"]),
        source=entry["source"],
        settlement_at=_time(entry["settlement_at"]),
        kind=entry["notice_kind"],
        title=entry["title"],
        url=entry["url"],
        raw_sha256=entry["raw_sha256"],
        entry=entry["kind"],
    )


def signals(chain: Sequence[Mapping[str, Any]]) -> tuple[Signal, ...]:
    """Every first signal of a verified chain, in log order: what the desks exit on."""

    return tuple(signal_of(entry) for entry in chain if entry.get("kind") == "signal")


def notices_of(chain: Sequence[Mapping[str, Any]]) -> tuple[Signal, ...]:
    """Every signal and revision of a verified chain, in log order: what the store merges."""

    return tuple(signal_of(entry) for entry in chain if entry.get("kind") in NOTICE_ENTRIES)


def cycles(chain: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    """Every completed cycle's heartbeat, in log order."""

    return tuple(entry for entry in chain if entry.get("kind") == "cycle")


def log_state(chain: Sequence[Mapping[str, Any]]) -> LogState:
    latest: dict[str, Mapping[str, Any]] = {}
    noticed: set[tuple[str, str]] = set()
    deliveries: dict[str, int] = {}
    onboard: dict[str, int] = {}
    keys: set[str] = set()
    backoff: dict[str, pd.Timestamp] = {}
    settled: dict[str, list[pd.Timestamp]] = {}
    last_cycle = last_complete = None
    for entry in chain:
        kind = entry.get("kind")
        if kind in ("signal", "revision", "history"):
            noticed.add((entry["notice_id"], entry["symbol"]))
            if kind == "signal":
                latest[entry["symbol"]] = entry
            if entry["source"] == "cms" and entry["settlement_at"] is not None:
                settled.setdefault(entry["symbol"], []).append(utc(entry["settlement_at"]))
        elif kind == "delivery":
            deliveries[entry["symbol"]] = int(entry["delivery_ms"])
        elif kind == "onboard":
            onboard[entry["symbol"]] = int(entry["onboard_ms"])
        elif kind == "alert":
            keys.add(f"{entry['alert']}|{entry['key']}")
        elif kind == "incident" and entry.get("incident") == "BAN":
            backoff[entry["source"]] = utc(entry["until"])
        elif kind == "cycle":
            last_cycle = entry
            if entry.get("complete"):
                last_complete = entry
    return LogState(
        signals=latest,
        noticed=frozenset(noticed),
        deliveries=deliveries,
        onboard=onboard,
        alert_keys=frozenset(keys),
        backoff=backoff,
        settled={symbol: tuple(times) for symbol, times in settled.items()},
        last_cycle=last_cycle,
        last_complete=last_complete,
    )


def locked(log_path: Path):
    """Hold the notices log's lock (a file beside it), or raise ``DetectorBusyError``."""

    log_path = Path(log_path)
    return exclusive(log_path.parent / f".{log_path.name}.lock", DetectorBusyError, "cycle")


# --------------------------------------------------------------------------------------------------
# the cycle


class _DeadlinePacer(notices.Pacer):
    """Task 5's pacer, made per cycle: it refuses to start a request, or to sleep (a spacing or a
    retry back-off), past the CMS phase's deadline."""

    def __init__(self, deadline: float | None, monotonic: Callable[[], float]) -> None:
        super().__init__()
        self._deadline = deadline
        self._monotonic = monotonic

    def wait(self) -> None:
        if self._deadline is not None and self._monotonic() >= self._deadline:
            raise CycleDeadlineError("the CMS phase's deadline passed before a request")
        super().wait()

    def sleep(self, seconds: float) -> None:
        if self._deadline is not None and self._monotonic() + seconds > self._deadline:
            raise CycleDeadlineError(
                f"a {seconds:g} s wait would end past the CMS phase's deadline"
            )
        super().sleep(seconds)


@dataclasses.dataclass
class _Cycle:
    """What one cycle gathers before anything is written."""

    now: pd.Timestamp
    state: LogState
    payloads: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    alerts: list[Alert] = dataclasses.field(default_factory=list)
    incidents: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    failures: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    failed: set[str] = dataclasses.field(default_factory=set)  # streak keys failing this cycle
    attempted: set[str] = dataclasses.field(default_factory=set)  # streak keys tried this cycle
    repeats: int = 0
    history: int = 0
    articles: int = 0
    listed: set[int] = dataclasses.field(default_factory=set)  # catalogs whose page 1 was read
    parsed: list[notices.ParsedNotice] = dataclasses.field(default_factory=list)
    shas: dict[str, str] = dataclasses.field(default_factory=dict)
    signalled: dict[str, Mapping[str, Any]] = dataclasses.field(default_factory=dict)
    noticed: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    onboard: dict[str, int] = dataclasses.field(default_factory=dict)
    info_read: bool = False  # exchangeInfo was read this cycle
    deferred: int = 0

    def alert(self, alert: str, key: str, detail: Mapping[str, Any]) -> None:
        if f"{alert}|{key}" in self.state.alert_keys or any(
            a.alert == alert and a.key == key for a in self.alerts
        ):
            return
        self.payloads.append(
            {
                "kind": "alert",
                "alert": alert,
                "key": key,
                "observed_at": _iso(self.now),
                "detail": jsonable(detail),
            }
        )
        self.alerts.append(Alert(alert, key, dict(detail)))

    def fail(self, key: str, error: BaseException | str) -> None:
        text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
        self.failures.append((key, text[:300]))
        self.failed.add(key)
        self.attempted.add(key)

    def ban(self, source: str, error: str) -> None:
        payload = {
            "kind": "incident",
            "incident": "BAN",
            "source": source,
            "observed_at": _iso(self.now),
            "until": _iso(self.now + BAN_BACKOFF),
            "error": error[:500],
        }
        self.payloads.append(payload)
        self.incidents.append(payload)
        self.failures.append((source, f"banned: {error[:300]}"))

    def current_onboard(self, symbol: str) -> pd.Timestamp | None:
        value = self.onboard.get(symbol, self.state.onboard.get(symbol))
        return None if value is None else pd.Timestamp(int(value) * 1000, unit="us", tz="UTC")

    def active_signal(self, symbol: str) -> Mapping[str, Any] | None:
        """The symbol's signal if it belongs to the current life (R-NOTICE-LIFE), else None."""

        entry = self.signalled.get(symbol) or self.state.signals.get(symbol)
        if entry is None:
            return None
        onboard = self.current_onboard(symbol)
        ends = _time(entry["settlement_at"]) or utc(entry["observed_at"])
        return entry if onboard is None or ends >= onboard else None

    def notice(self, payload: dict[str, Any]) -> str:
        """Log a notice as a signal, a revision or history, count it, or defer it (a CMS notice
        whose life cannot be told: no exchangeInfo this cycle, and no onboard ever seen); return
        which."""

        symbol, notice_id = payload["symbol"], payload["notice_id"]
        key = (notice_id, symbol)
        if key in self.state.noticed or key in self.noticed:
            self.repeats += 1
            return "repeat"
        onboard = self.current_onboard(symbol)
        if payload["source"] == "cms" and onboard is None and not self.info_read:
            self.deferred += 1
            return "deferred"
        when = _time(payload["settlement_at"]) or utc(payload["announced_at"])
        if payload["source"] == "cms" and onboard is not None and when < onboard:
            kind = "history"  # an earlier life's notice, still on page 1
            self.history += 1
        elif (active := self.active_signal(symbol)) is not None:
            if payload["source"] != "cms" or active["notice_id"] == notice_id:
                self.repeats += 1
                return "repeat"
            kind = "revision"
        else:
            kind = "signal"
        entry = {"kind": kind, "observed_at": _iso(self.now), **payload}
        self.payloads.append(entry)
        self.noticed.add(key)
        if kind == "signal":
            self.signalled[symbol] = entry
        return kind


def watch_once(
    notices_log: Path,
    *,
    proxy: ProxyClient,
    cms_client: httpx.Client,
    now: pd.Timestamp,
    archive: notices.NoticeArchive | None = None,
    reference_notices: pd.DataFrame | None = None,
    deadline_monotonic: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    clock: Callable[[], pd.Timestamp] | None = None,
    reverify: bool = False,
) -> WatchReport:
    """One detector cycle at ``now``: read both sources, log what is new, write the status file,
    report.

    ``archive`` holds the CMS articles (default ``<log dir>/cms``), so each is fetched once.
    ``reference_notices`` (a canonical ``notices`` frame, such as the generation's) also counts as
    a matching notice for a ``deliveryDate``. Requests stop at ``deadline_monotonic`` (default:
    ``WATCH_DEADLINE`` from the call), the CMS ``CMS_RESERVE`` earlier; what was observed by then is
    still logged. ``clock`` stamps ``written_at`` (default: the wall clock). ``reverify`` verifies
    every line of the log, not only those after its checkpoint; so does the first cycle since
    00:00 UTC (a cycle with no heartbeat yet that day, R2-3). A log that does not verify, or
    holds a malformed entry, raises ``NoticesLogError`` before any request, with nothing written
    to it (the status file says ``REFUSED``). The caller owns and closes ``proxy`` and
    ``cms_client`` and holds ``locked``.
    """

    now = utc(now)
    clock = clock or (lambda: pd.Timestamp.now(tz="UTC").as_unit("us"))
    log_path = Path(notices_log)
    try:
        read = log_file.read_log(log_path, full=reverify)
        if not reverify and _first_of_the_day(read.entries, now):
            read, reverify = log_file.read_log(log_path, full=True), True  # R2-3: daily, in full
    except NoticesLogError as error:
        _refused(log_path, now, error)
        raise
    chain = read.entries
    state = log_state(chain)
    cycle = _Cycle(now=now, state=state)
    deadline = (
        monotonic() + WATCH_DEADLINE.total_seconds()
        if deadline_monotonic is None
        else deadline_monotonic
    )
    backing_off = {source: until for source, until in state.backoff.items() if until > now}
    archive = archive if archive is not None else notices.NoticeArchive(log_path.parent / "cms")

    info, ticker = None, None
    if "exchange_info" not in backing_off:
        info, ticker = _read_exchange_info(cycle, proxy, monotonic, deadline)
    if info is not None:
        cycle.info_read = True
        cycle.onboard.update(_onboards(info))
    if "cms" not in backing_off:
        pacer = _DeadlinePacer(deadline - CMS_RESERVE.total_seconds(), monotonic)
        _watch_cms(cycle, archive, cms_client, pacer)
    for notice in cycle.parsed:
        cycle.notice(_cms_payload(notice, cycle.shas[notice.code]))
    mismatch, since = _freshness(cycle, info, ticker)
    if info is not None:
        _watch_exchange_info(cycle, info, _settlements(cycle, reference_notices))
    failing = _streaks(cycle, backing_off)
    cms_complete = cycle.listed == set(notices.CATALOGS)
    outage_since = _cms_outage(cycle, cms_complete)
    fresh = (
        info is not None
        and ticker is not None
        and mismatch <= POLICY.live.exchange_info_mismatch_cycles
    )
    too_long = _outage_too_long(outage_since, now)
    if too_long:
        cycle.alert(
            "DETECTOR-STALE",
            f"cms|{outage_since}",
            {
                "since": outage_since,
                "max_hours": POLICY.live.cms_outage_hours,
                "error": "the CMS has not listed every catalog for too long",
            },
        )
    complete = fresh and not too_long

    written_at = utc(clock())
    for payload in cycle.payloads:
        payload["written_at"] = _iso(written_at)
    heartbeat = {
        "kind": "cycle",
        "started_at": _iso(now),
        "completed_at": _iso(written_at),
        "written_at": _iso(written_at),
        "complete": complete,
        "cms_complete": cms_complete,
        "cms_outage_since": outage_since,
        "server_time": None if info is None else server_time(info),
        "exchange_info_mismatch": mismatch,
        "exchange_info_mismatch_since": since,
        "failing": failing,
        "listed": sorted(cycle.listed),
    }
    read = log_file.append_entries(read, [*cycle.payloads, heartbeat])
    chain = read.entries
    health = detector_health(heartbeat, heartbeat if complete else state.last_complete, written_at)
    log_file.write_status(
        log_path, {**health.status(), "entries": len(chain), "head": hashchain.head(chain)}
    )
    logged = [signal_of(p) for p in cycle.payloads if p["kind"] in NOTICE_ENTRIES]
    return WatchReport(
        observed_at=now,
        completed_at=written_at,
        complete=complete,
        cms_complete=cms_complete,
        signals=tuple(s for s in logged if s.entry == "signal"),
        revisions=tuple(s for s in logged if s.entry == "revision"),
        history=cycle.history,
        repeats=cycle.repeats,
        alerts=tuple(cycle.alerts),
        incidents=tuple(cycle.incidents),
        failures=tuple(cycle.failures),
        backing_off=backing_off,
        articles=cycle.articles,
        exchange_info_mismatch=mismatch,
        server_time=heartbeat["server_time"],
        entries=len(chain),
        head=hashchain.head(chain),
        health=health,
        deferred=cycle.deferred,
        reverified=reverify,
    )


def _first_of_the_day(chain: Sequence[Mapping[str, Any]], now: pd.Timestamp) -> bool:
    """Whether this is the first cycle since 00:00 UTC: no heartbeat yet today."""

    for entry in reversed(chain):
        if entry.get("kind") == "cycle":
            return utc(entry["started_at"]).floor("D") < now.floor("D")
    return True


def _refused(log_path: Path, now: pd.Timestamp, error: Exception) -> None:
    """The status file of a log that cannot be read: REFUSED, with its alert."""

    text = str(error)[:500]
    log_file.write_status(
        log_path,
        jsonable(
            {
                "state": "REFUSED",
                "reasons": [text],
                "checked_at": now,
                "alerts": [{"alert": "NOTICES-LOG-MALFORMED", "key": f"{now:%Y%m%d%H}"}],
            }
        ),
    )


def _cms_outage(cycle: _Cycle, cms_complete: bool) -> str | None:
    """Since when the CMS has not listed every catalog (None: it did this cycle)."""

    if cms_complete:
        return None
    return (cycle.state.last_cycle or {}).get("cms_outage_since") or _iso(cycle.now)


def _outage_too_long(since: str | None, now: pd.Timestamp) -> bool:
    return since is not None and now - utc(since) > pd.Timedelta(hours=POLICY.live.cms_outage_hours)


def _read_exchange_info(
    cycle: _Cycle, proxy: ProxyClient, monotonic: Callable[[], float], deadline: float
) -> tuple[Mapping[str, Any] | None, TickerPrices | None]:
    """exchangeInfo and the price ticker beside it; a ban or a failure is recorded."""

    if monotonic() >= deadline:
        cycle.fail("exchange_info", "the cycle's deadline passed")
        return None, None
    info: Mapping[str, Any] | None = None
    try:
        info = proxy.exchange_info()
        return info, proxy.ticker_price()
    except ProxyResponseError as error:
        if error.status == 403:
            cycle.ban("exchange_info", str(error))
        else:
            cycle.fail("exchange_info", error)
    except ProxyUnavailableError as error:
        cycle.fail("exchange_info", error)
    return info, None


def _onboards(info: Mapping[str, Any]) -> dict[str, int]:
    out = {}
    for entry in info.get("symbols", []):
        if not isinstance(entry, Mapping):
            continue
        symbol, onboard = entry.get("symbol"), entry.get("onboardDate")
        if (
            isinstance(symbol, str)
            and is_usdt_perpetual_symbol(symbol)
            and isinstance(onboard, int)
            and not isinstance(onboard, bool)
        ):
            out[symbol] = onboard
    return out


def _watch_cms(
    cycle: _Cycle, archive: notices.NoticeArchive, client: httpx.Client, pacer: notices.Pacer
) -> None:
    """Page 1 of every catalog: record the listings, fetch and parse what the filter wants. A
    failing page or article is recorded and the rest goes on; a ban or the deadline stops."""

    seen_at = _iso(cycle.now)
    remaining = list(notices.CATALOGS)
    while remaining:
        catalog = remaining.pop(0)
        key = f"catalog:{catalog}"
        cycle.attempted.add(key)
        try:
            refs = notices.list_page(catalog, 1, client=client, pacer=pacer)
            archive.record_listing(refs, seen_at=seen_at)
        except notices.CrawlRefusedError as error:
            cycle.ban("cms", str(error))
            return
        except CycleDeadlineError as error:
            for rest in (catalog, *remaining):
                cycle.fail(f"catalog:{rest}", error)
            return
        except (notices.CrawlError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as e:
            cycle.fail(key, e)
            continue
        cycle.listed.add(catalog)
        cycle.articles += len(refs)
        for ref in refs:
            if not notices.wants_detail(ref):
                continue
            item = f"article:{ref.code}"
            cycle.attempted.add(item)
            try:
                _read_article(cycle, archive, client, pacer, ref)
            except notices.CrawlRefusedError as error:
                cycle.ban("cms", str(error))
                return
            except CycleDeadlineError as error:
                cycle.fail(item, error)
                for rest in remaining:
                    cycle.fail(f"catalog:{rest}", error)
                cycle.listed.discard(catalog)  # its articles were not all read
                return
            except (
                notices.CrawlError,
                notices.NoticeArchiveError,
                httpx.HTTPError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as error:
                cycle.fail(item, error)


def _read_article(
    cycle: _Cycle,
    archive: notices.NoticeArchive,
    client: httpx.Client,
    pacer: notices.Pacer,
    ref: notices.ArticleRef,
) -> None:
    if ref.code in archive:
        raw = archive.get(ref.code)
    else:
        raw = notices.fetch_detail(ref.code, client=client, pacer=pacer)
        archive.put(ref.code, raw, source="cms")
    listing = archive.listing(ref.code)
    release_ms = listing["release_ms"] if listing else ref.release_ms
    try:
        parsed = notices.parse_article(raw, release_ms=release_ms)
    except notices.NoticeParseError as error:
        cycle.alert(
            "UNPARSEABLE-NOTICE",
            ref.code,
            {"title": ref.title, "catalog": ref.catalog, "error": str(error)[:500]},
        )
        return
    if not parsed:
        if (
            _FUTURES_TITLE.search(ref.title) or notices.has_contract_symbol(ref.title)
        ) and notices.is_futures_lifecycle(ref.title):
            cycle.alert(
                "UNPARSEABLE-NOTICE",
                ref.code,
                {
                    "title": ref.title,
                    "catalog": ref.catalog,
                    "error": "a Futures lifecycle title, but no USDT perpetual settlement parsed",
                },
            )
        return
    cycle.shas[ref.code] = archive.sha256(ref.code)
    cycle.parsed.extend(parsed)


def _cms_payload(notice: notices.ParsedNotice, sha: str) -> dict[str, Any]:
    return {
        "notice_id": notice.code,
        "symbol": notice.symbol,
        "announced_at": _iso(notice.announced_at),
        "source": "cms",
        "settlement_at": _iso(notice.settlement_at),
        "notice_kind": notice.kind,
        "title": notice.title,
        "url": notice.url,
        "raw_sha256": sha,
    }


def _freshness(
    cycle: _Cycle, info: Mapping[str, Any] | None, ticker: TickerPrices | None
) -> tuple[int, str | None]:
    """The consecutive-mismatch count after this cycle, and when the episode began; a mismatch
    on more than ``exchange_info_mismatch_cycles`` cycles is STALE-EXCHANGE-INFO, once."""

    last = cycle.state.last_cycle or {}
    count = int(last.get("exchange_info_mismatch", 0))
    since = last.get("exchange_info_mismatch_since")
    if info is None or ticker is None:
        return count, since  # no evidence either way this cycle
    problems = content_mismatch(info, ticker)
    if problems is None:
        return 0, None
    count, since = count + 1, since or _iso(cycle.now)
    if count > POLICY.live.exchange_info_mismatch_cycles:
        cycle.alert(
            "STALE-EXCHANGE-INFO",
            f"since|{since}",
            {"cycles": count, "since": since, "server_time": server_time(info), **problems},
        )
    return count, since


def _streaks(cycle: _Cycle, backing_off: Mapping[str, pd.Timestamp]) -> dict[str, Any]:
    """The CMS failure streaks after this cycle; a streak of ``CMS_FAILURE_CYCLES`` alerts."""

    last = (cycle.state.last_cycle or {}).get("failing", {})
    out: dict[str, Any] = {}
    for key, streak in last.items():
        tried = key in cycle.attempted
        if not tried and (key.startswith("catalog:") or "cms" in backing_off):
            out[key] = streak  # not asked this cycle: the streak stands
    for key in sorted(cycle.failed):
        if not key.startswith(("catalog:", "article:")):
            continue
        streak = last.get(key, {"count": 0, "since": _iso(cycle.now)})
        out[key] = {"count": int(streak["count"]) + 1, "since": streak["since"]}
        if out[key]["count"] >= CMS_FAILURE_CYCLES:
            alert = "CMS-UNAVAILABLE" if key.startswith("catalog:") else "CMS-ARTICLE-UNAVAILABLE"
            cycle.alert(
                alert,
                f"{key}|{out[key]['since']}",
                {"cycles": out[key]["count"], "since": out[key]["since"], "item": key},
            )
    return out


def _settlements(cycle: _Cycle, reference: pd.DataFrame | None) -> dict[str, list[pd.Timestamp]]:
    """Every CMS settlement known per symbol: logged notices, this cycle's parses, the
    reference."""

    known: dict[str, list[pd.Timestamp]] = {
        symbol: list(times) for symbol, times in cycle.state.settled.items()
    }
    for notice in cycle.parsed:
        if notice.settlement_at is not None:
            known.setdefault(notice.symbol, []).append(notice.settlement_at)
    if reference is not None and len(reference):
        rows = reference.dropna(subset=["settlement_at"])
        for symbol, settlement in zip(rows["symbol"], rows["settlement_at"], strict=True):
            known.setdefault(str(symbol), []).append(utc(settlement))
    return known


def _watch_exchange_info(
    cycle: _Cycle, info: Mapping[str, Any], settlements: Mapping[str, list[pd.Timestamp]]
) -> None:
    """onboardDate moves, deliveryDate moves (and their alerts), and the exchangeInfo signals."""

    now = cycle.now
    sha = hashlib.sha256(hashchain.canonical(jsonable(dict(info)))).hexdigest()
    tolerance = pd.Timedelta(hours=POLICY.lifecycle.match_tolerance_hours)
    for symbol, onboard in sorted(cycle.onboard.items()):
        previous = cycle.state.onboard.get(symbol)
        if previous != onboard:
            cycle.payloads.append(
                {
                    "kind": "onboard",
                    "symbol": symbol,
                    "onboard_ms": onboard,
                    "previous_ms": previous,
                    "observed_at": _iso(now),
                }
            )
    for entry in info.get("symbols", []):
        if not isinstance(entry, Mapping):
            continue
        symbol = entry.get("symbol")
        if not (
            isinstance(symbol, str)
            and is_usdt_perpetual_symbol(symbol)
            and entry.get("quoteAsset") == "USDT"
        ):
            continue
        status = entry.get("status")
        delivery = entry.get("deliveryDate")
        if isinstance(delivery, int) and not isinstance(delivery, bool):
            _delivery(cycle, symbol, delivery, status, settlements, tolerance)
        delivering = isinstance(delivery, int) and delivery != PLACEHOLDER_MS
        if delivering or status not in ACTIVE_STATUSES:
            settles = pd.Timestamp(delivery * 1000, unit="us", tz="UTC") if delivering else None
            cycle.notice(
                {
                    "notice_id": f"exinfo-{symbol}-{now:%Y%m%d%H%M}",
                    "symbol": symbol,
                    "announced_at": _iso(now),
                    "source": "exchange_info",
                    "settlement_at": _iso(settles),
                    "notice_kind": "delist",
                    "title": f"exchangeInfo: status {status}, deliveryDate {delivery}",
                    "url": "",
                    "raw_sha256": sha,
                    "status": str(status),
                    "delivery_ms": delivery if isinstance(delivery, int) else None,
                    "onboard_ms": cycle.onboard.get(symbol),
                }
            )


def _delivery(
    cycle: _Cycle,
    symbol: str,
    delivery: int,
    status: object,
    settlements: Mapping[str, list[pd.Timestamp]],
    tolerance: pd.Timedelta,
) -> None:
    """Log a ``deliveryDate`` that moved, and alert when no notice matches the move."""

    last = cycle.state.deliveries.get(symbol, PLACEHOLDER_MS)
    if delivery == last:
        return
    cycle.payloads.append(
        {
            "kind": "delivery",
            "symbol": symbol,
            "delivery_ms": delivery,
            "previous_ms": last,
            "status": str(status),
            "observed_at": _iso(cycle.now),
        }
    )
    if delivery == PLACEHOLDER_MS:
        cycle.alert(
            "DELIVERY-WITHOUT-NOTICE",
            f"{symbol}|cancelled|{last}",
            {"symbol": symbol, "previous_ms": last, "error": "a deliveryDate was withdrawn"},
        )
        return
    when = pd.Timestamp(delivery * 1000, unit="us", tz="UTC")
    history = pd.Timedelta(days=POLICY.live.delivery_history_days)
    if when < cycle.now - history and last == PLACEHOLDER_MS:
        return  # first seen long after it settled: history, not a move
    if any(abs(when - settled) <= tolerance for settled in settlements.get(symbol, ())):
        return
    cycle.alert(
        "DELIVERY-WITHOUT-NOTICE",
        f"{symbol}|{delivery}",
        {
            "symbol": symbol,
            "delivery_time": when,
            "previous_ms": last,
            "status": str(status),
            "error": "deliveryDate moved with no CMS notice settling it then",
        },
    )


__all__ = [
    "ALERTS",
    "BAN_BACKOFF",
    "CMS_FAILURE_CYCLES",
    "CMS_RESERVE",
    "NOTICE_ENTRIES",
    "SOURCES",
    "WATCH_DEADLINE",
    "Alert",
    "CycleDeadlineError",
    "DetectorBusyError",
    "Health",
    "LogState",
    "NoticesLogError",
    "Signal",
    "WatchReport",
    "cycles",
    "detector_health",
    "health_of",
    "locked",
    "log_state",
    "notices_of",
    "read_notices_log",
    "signal_of",
    "signals",
    "watch_once",
]
