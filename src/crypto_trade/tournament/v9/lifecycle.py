"""Top-40 V9 delisting lifecycle: notices, terminations and the reconciliation gate (spec §4
"Delisting", §5 step 3; plan Task 7).

**The rule (R8).** When Binance announces a delisting, positions close right after the
announcement, at ``exit_time``, and a contract whose delisting is pending never enters a universe
(``pending_at``).

**Notices.** Task 5 parses Binance's announcements into rows of the canonical ``notices``
dataset: one row per article and symbol, ``notice_id`` the article's CMS code (ruling R-ID).
``screen_notices`` turns them into the notices that act, and sets aside:

- a symbol that never existed as a USD-M contract: a spot-delisting article's "contracts of the
  aforementioned tokens" names tokens, and some (PDA, VIB) never had a perpetual;
- a delisting "postponed until further notice" (BLZ, 2022-08-25). It has no settlement time. Read
  literally, "latest revision has no settlement, so pending" would keep BLZ out of every universe
  for 2.3 years, until its real delisting notice of 2024-12. Set aside, it leaves the earlier
  notice in force: BLZ stays pending until that notice's original settlement and is eligible after
  it. A later notice with a date makes it pending again.

An adjudication can add a notice the crawl did not find (``adj-<SYMBOL>-<YYYYMMDDHHMM>``, the
minute it was announced). A revision is another article about the same symbol: ``pending_at`` reads
the latest one visible at ``t``.

**Terminations.** ``terminations`` finds the end of each contract's trading from the canonical 1h
bars and exchangeInfo. Only traded bars (``volume > 0``) count: Binance keeps publishing zero-volume
placeholders for a dead contract. A termination is the last traded bar before

- ``gap``: at least ``gap_days`` without a traded bar, measured from the end of the last one to the
  next traded bar (or to the horizon);
- ``delivery_date``: a deliveryDate other than the perpetual placeholder, at or before the horizon;
- ``status``: an exchangeInfo status other than TRADING;
- ``absent``: no exchangeInfo entry at all.

A ticker that trades again after a gap was relisted as a new contract (BNX, ICP, CTK, ...); its
termination records ``resumed_at``, the new contract's first traded bar.

**Reconciliation.** ``reconcile`` explains every termination of a pool symbol. The notice in force
(the latest one announced before the termination, plus the tolerance) explains it when its
settlement lies within ``MATCH_TOLERANCE`` of the end of the last traded bar. Otherwise an
adjudication must, or ``UnreconciledTerminationError`` stops the build. The gap and the tolerance
are ``POLICY.lifecycle.termination_gap_days`` and ``match_tolerance_hours`` (R-LIFECYCLE-CONSTANTS).
``notices_without_termination`` runs the check the other way: a notice whose settlement passed
while the contract kept trading needs an explanation too (a later revision, a postponement, a
contract that was not trading then, or an adjudication).

**Adjudications** live in ``tournament/top40-v9/lifecycle-adjudications.json``, a JSON list::

    {"symbol": "XUSDT", "terminated_at": "<end of the last real bar, ISO UTC>",
     "decision": "notice" | "no_notice" | "not_a_termination",
     "notice_id": "<a crawled notice>"  or  "notice": {"announced_at", "settlement_at", "url"},
     "evidence": "...", "urls": [...]}

``not_a_termination`` can also name a notice instead of a termination (``notice_id``, no
``terminated_at``): that notice's settlement terminated nothing (MINA 2023-02, a suspension).

**Outputs.** ``no_notice_terminations`` is the canonical ``terminations`` table the engine fills at
the worst recent price (``snapshot.EXTRA_TABLES``); ``settlement_intervals`` gives the bars clip its
``(settled_at, resumed_at)`` intervals (ruling R-CLIP-INTERVALS); ``build_lifecycle`` writes the
canonical ``notices``, ``contracts`` and ``terminations`` tables with ``settlements.json`` and a
report holding the sha256 of every input. A build that stops deletes those tables, so none is ever
read stale.

**Relisted tickers** (rulings R-RELISTED-LIVES, R-LIFE-NAMES, R-LIVES-GAP). One ticker can name
several instruments over time (BNX before and after a x0.0118 redenomination; two different PUMP
tokens). ``split_lives`` gives each life its own name in every canonical table: the first life keeps
the plain ticker, and each later life is ``<TICKER>@<YYYYMMDD>``, the UTC day it began (its
``resumed_at``). No name encodes a fact later than its own rows: a first-life row cannot learn from
its name that the contract will settle. ``current_life`` is a ticker's latest life. Funding
settlements inside a settled->resumed gap, or after any ticker's final settlement (rulings
R-LIVES-GAP, R-FUNDING-AFTER-FINAL), describe no tradable contract and are dropped (counted per
ticker); a bar inside a gap is an error. Every other row inside a gap (a zero-trade minute of a
notice's 1m window, open interest) is kept under the earlier life's name. ``build_lives`` (the
``lives`` build command) does it in place, idempotently, migrating an earlier naming, and appends
one record per run to ``lives_log.jsonl``. ``build_lifecycle`` reads bars that are already split and
writes its tables split the same way. A consumer that fetches raw data by symbol strips the life
with ``life_ticker``; the bars build clips with ``plain_settlements``.

**Build order** (ruling R-BUILD-ORDER; bars and lifecycle depend on each other: the clip needs the
settlements, the terminations need the clipped bars): bars (raw) -> lifecycle (writes
settlements) -> bars (clipped, via ``plain_settlements``) -> lifecycle (re-run on the clipped
bars) -> funding -> lives -> universe -> events_1m -> OI -> lives (again) -> snapshot.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import io
import json
import os
import re
import types
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    LISTING_URL,
    default_client,
    list_archive_symbols,
    symbols_prefix,
)
from crypto_trade.tournament.v9.acquire.proxy import (
    EXCHANGE_INFO,
    ProxyClient,
    ProxyUnavailableError,
)
from crypto_trade.tournament.v9.bars import clip
from crypto_trade.tournament.v9.classification import (
    ContractLife,
    UnreviewedSymbolError,
    contracts_frame,
    exchange_index,
)
from crypto_trade.tournament.v9.datasets import SPECS, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk.identifiers import split_life_symbol, validate_contract_symbol
from crypto_trade.tournament.v9.snapshot import EXTRA_TABLES, validate_table

# The reconciliation thresholds (spec §5 step 3) live in POLICY.lifecycle (ruling
# R-LIFECYCLE-CONSTANTS); snapshot's IS mount reads the same gap.
TERMINATION_GAP_DAYS = POLICY.lifecycle.termination_gap_days  # traded-bar silence: a termination
MATCH_TOLERANCE = pd.Timedelta(hours=POLICY.lifecycle.match_tolerance_hours)  # settlement vs end
DECISIONS = ("notice", "no_notice", "not_a_termination")
REASONS = ("gap", "delivery_date", "status", "absent")  # by priority, when several hold
NOTICE_KINDS = ("delist", "swap", "settlement")
ADJUDICATION_SOURCE = "adjudication"
SNAPSHOT_STEMS = ("exchange_info", "archive_symbols")
ARCHIVE_SYMBOL_KINDS = ("klines_1h_monthly", "klines_1h_daily")

_HOUR = pd.Timedelta(hours=1)
_US_PER_HOUR = 3_600_000_000
_US_PER_DAY = 24 * _US_PER_HOUR
_POSTPONED = re.compile(r"postpone", re.IGNORECASE)
_ENTRY_KEYS = frozenset(
    {"symbol", "decision", "terminated_at", "notice_id", "notice", "evidence", "urls"}
)
_NOTICE_KEYS = frozenset({"announced_at", "settlement_at", "url", "title", "kind"})
_MATCHED = ("notice", "adjudicated_notice")
_TABLE_COLUMNS = (
    "symbol",
    "last_real_bar",
    "terminated_at",
    "reason",
    "resumed_at",
    "decision",
    "notice_id",
    "settlement_at",
    "nearest_notice_id",
    "nearest_settlement_at",
)


class NoticeError(ValueError):
    """A parsed notice that cannot act: no settlement time, and no postponement either."""


class AdjudicationError(ValueError):
    """A malformed adjudication, or one that names no termination or notice."""


class UnreconciledTerminationError(RuntimeError):
    """A termination of a pool symbol that no notice and no adjudication explains."""

    def __init__(self, message: str, *, report: ReconcileReport) -> None:
        super().__init__(message)
        self.report = report


# --- notices -------------------------------------------------------------------------------------


def _check_time(value: object, name: str, owner: str) -> None:
    if not isinstance(value, pd.Timestamp) or value is pd.NaT:
        raise ValueError(f"{owner}: {name} must be a pandas Timestamp, got {value!r}")
    if value.tzinfo is None or value.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{owner}: {name} {value} must be tz-aware UTC")
    if value.unit != "us":
        raise ValueError(f"{owner}: {name} {value} must have microsecond unit, not {value.unit}")


@dataclasses.dataclass(frozen=True)
class Notice:
    """One symbol in one delisting announcement. ``settlement_at`` is when its contract settles."""

    notice_id: str
    symbol: str
    kind: str
    announced_at: pd.Timestamp
    settlement_at: pd.Timestamp | None
    source: str
    title: str
    url: str
    raw_sha256: str

    def __post_init__(self) -> None:
        for name in ("notice_id", "symbol", "kind", "source"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"a notice needs a non-empty {name}, got {value!r}")
        for name in ("title", "url", "raw_sha256"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"notice {self.notice_id}: {name} must be a string")
        _check_time(self.announced_at, "announced_at", f"notice {self.notice_id}")
        if self.settlement_at is not None:
            _check_time(self.settlement_at, "settlement_at", f"notice {self.notice_id}")


def exit_time(notice: Notice) -> pd.Timestamp:
    """When the organizer's exit order goes in: ``delisting_latency_minutes`` after the notice."""

    latency = pd.Timedelta(minutes=POLICY.lifecycle.delisting_latency_minutes)
    return (notice.announced_at + latency).as_unit("us")


def pending_at(notices: Iterable[Notice], t: pd.Timestamp) -> frozenset[str]:
    """The symbols with a pending delisting at ``t``.

    Per symbol, the latest notice announced strictly before ``t`` is the revision in force. The
    symbol is pending while that revision's settlement is strictly after ``t``, or unknown
    (``None``). Two revisions announced at the same instant keep the later settlement. Once the
    settlement passes, nothing keeps the symbol pending: a ticker relisted as a new contract is
    eligible again, unless a newer notice names it.
    """

    when = _instant(t, "t")
    latest: dict[str, tuple[pd.Timestamp, list[Notice]]] = {}
    for notice in notices:
        if notice.announced_at >= when:
            continue
        current = latest.get(notice.symbol)
        if current is None or notice.announced_at > current[0]:
            latest[notice.symbol] = (notice.announced_at, [notice])
        elif notice.announced_at == current[0]:
            current[1].append(notice)
    return frozenset(
        symbol
        for symbol, (_, group) in latest.items()
        if any(notice.settlement_at is None or notice.settlement_at > when for notice in group)
    )


@dataclasses.dataclass(frozen=True, eq=False)
class NoticeScreen:
    """``notices`` act (exits, pending); the rest is set aside, with a reason, in ``dropped``."""

    notices: tuple[Notice, ...]
    postponements: tuple[Notice, ...]  # "postponed until further notice": no settlement time
    dropped: pd.DataFrame  # original identifiers/times/title/source provenance and reason
    nonterminations: tuple[Notice, ...]  # original notices retained for adjudicated diagnostics
    remaining_adjudications: tuple[Mapping[str, Any], ...]


def screen_notices(
    parsed: pd.DataFrame,
    adjudications: Sequence[Mapping[str, Any]],
    *,
    symbols: Collection[str] | None = None,
) -> NoticeScreen:
    """Sort the parsed notices (the canonical ``notices`` frame of Task 5) and the adjudicated ones
    into the notices that act and those set aside.

    With ``symbols`` (every contract that ever existed: the archive listing and exchangeInfo), a
    notice for any other symbol is dropped as ``no_contract``. A notice without a settlement time
    must be a postponement (its title says so); it is dropped as ``postponed`` and returned in
    ``postponements``. Any other dateless notice raises ``NoticeError``: adjudicate it.
    An exact notice-specific ``not_a_termination`` ruling sets aside only that notice/symbol pair.
    Its original row remains in the dropped diagnostics; termination-time rulings remain active.
    """

    validate_frame("notices", parsed)
    rulings = check_adjudications(adjudications)
    dismissals = {
        (entry["notice_id"], entry["symbol"])
        for entry in rulings
        if entry["decision"] == "not_a_termination" and "notice_id" in entry
    }
    parsed_pairs = set(zip(parsed["notice_id"].astype("str"), parsed["symbol"].astype("str")))
    missing = sorted(dismissals - parsed_pairs)
    if missing:
        raise AdjudicationError(
            f"not_a_termination ruling(s) name no exact parsed notice/symbol pair: {missing}"
        )
    known = None if symbols is None else frozenset(symbols)
    acting: list[Notice] = []
    postponed: list[Notice] = []
    nonterminations: list[Notice] = []
    dropped: list[tuple[Notice, str]] = []
    for row in parsed.itertuples(index=False):
        notice = Notice(
            notice_id=str(row.notice_id),
            symbol=str(row.symbol),
            kind=str(row.kind),
            announced_at=_us(row.announced_at),
            settlement_at=None if pd.isna(row.settlement_at) else _us(row.settlement_at),
            source=str(row.source),
            title=str(row.title),
            url=str(row.url),
            raw_sha256=str(row.raw_sha256),
        )
        if (notice.notice_id, notice.symbol) in dismissals:
            nonterminations.append(notice)
            dropped.append((notice, "not_a_termination"))
        elif known is not None and notice.symbol not in known:
            dropped.append((notice, "no_contract"))
        elif notice.settlement_at is None:
            if not _POSTPONED.search(notice.title):
                raise NoticeError(
                    f"notice {notice.notice_id} for {notice.symbol} has no settlement time and is "
                    f"not a postponement ({notice.title!r}): adjudicate it"
                )
            postponed.append(notice)
            dropped.append((notice, "postponed"))
        else:
            acting.append(notice)
    for entry in rulings:
        if entry["decision"] == "notice" and "notice" in entry:
            notice = _adjudicated_notice(entry)
            if known is not None and notice.symbol not in known:
                raise AdjudicationError(
                    f"the adjudicated notice {notice.notice_id} names {notice.symbol}, which never "
                    "existed as a USD-M contract"
                )
            acting.append(notice)
    keys = [(notice.notice_id, notice.symbol) for notice in acting]
    if len(set(keys)) != len(keys):
        twice = sorted({key for key in keys if keys.count(key) > 1})
        raise AdjudicationError(f"notices named twice: {twice}")
    consumed = {(notice.notice_id, notice.symbol) for notice in nonterminations}
    return NoticeScreen(
        notices=tuple(sorted(acting, key=_notice_key)),
        postponements=tuple(sorted(postponed, key=_notice_key)),
        dropped=_dropped_frame(dropped),
        nonterminations=tuple(sorted(nonterminations, key=_notice_key)),
        remaining_adjudications=tuple(
            entry
            for entry in rulings
            if "terminated_at" in entry or (entry.get("notice_id"), entry["symbol"]) not in consumed
        ),
    )


def load_notices(
    parsed: pd.DataFrame,
    adjudications: Sequence[Mapping[str, Any]],
    *,
    symbols: Collection[str] | None = None,
) -> tuple[Notice, ...]:
    """The notices that act (``screen_notices(...).notices``), sorted by notice id and symbol."""

    return screen_notices(parsed, adjudications, symbols=symbols).notices


def canonical_notices(notices: Iterable[Notice]) -> pd.DataFrame:
    """``notices`` as the canonical ``notices`` dataset, sorted by its key."""

    spec = SPECS["notices"]
    columns = [column for column, _ in spec.columns]
    rows = [
        {column: getattr(notice, column) for column in columns}
        for notice in sorted(notices, key=_notice_key)
    ]
    frame = pd.DataFrame(rows, columns=columns)
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
        else:
            frame[column] = frame[column].astype("str")
    return validate_frame("notices", frame)


def notices_from_frame(frame: pd.DataFrame) -> tuple[Notice, ...]:
    """The notices of a canonical ``notices`` frame (``canonical_notices`` read back)."""

    validate_frame("notices", frame)
    return tuple(
        Notice(
            notice_id=str(row.notice_id),
            symbol=str(row.symbol),
            kind=str(row.kind),
            announced_at=_us(row.announced_at),
            settlement_at=None if pd.isna(row.settlement_at) else _us(row.settlement_at),
            source=str(row.source),
            title=str(row.title),
            url=str(row.url),
            raw_sha256=str(row.raw_sha256),
        )
        for row in frame.itertuples(index=False)
    )


def _notice_key(notice: Notice) -> tuple[str, str]:
    return notice.notice_id, notice.symbol


def _dropped_frame(dropped: Sequence[tuple[Notice, str]]) -> pd.DataFrame:
    rows = [
        {
            "notice_id": notice.notice_id,
            "symbol": notice.symbol,
            "announced_at": notice.announced_at,
            "settlement_at": notice.settlement_at,
            "reason": reason,
            "title": notice.title,
            "source": notice.source,
            "url": notice.url,
            "raw_sha256": notice.raw_sha256,
        }
        for notice, reason in sorted(dropped, key=lambda item: _notice_key(item[0]))
    ]
    columns = [
        "notice_id",
        "symbol",
        "announced_at",
        "settlement_at",
        "reason",
        "title",
        "source",
        "url",
        "raw_sha256",
    ]
    frame = pd.DataFrame(rows, columns=columns)
    for column in ("announced_at", "settlement_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
    for column in ("notice_id", "symbol", "reason", "title", "source", "url", "raw_sha256"):
        frame[column] = frame[column].astype("str")
    return frame


def _adjudicated_notice(entry: Mapping[str, Any]) -> Notice:
    payload = entry["notice"]
    symbol = entry["symbol"]
    announced = _iso(payload["announced_at"], f"{symbol} notice announced_at")
    settlement = _iso(payload["settlement_at"], f"{symbol} notice settlement_at")
    terminated = entry["terminated_at"]
    return Notice(
        notice_id=_adjudicated_id(symbol, announced),
        symbol=symbol,
        kind=payload.get("kind", "delist"),
        announced_at=announced,
        settlement_at=settlement,
        source=ADJUDICATION_SOURCE,
        title=payload.get("title") or f"Adjudicated notice: {symbol} terminated at {terminated}",
        url=payload.get("url", ""),
        raw_sha256=hashlib.sha256(_canonical_json(entry)).hexdigest(),
    )


def _adjudicated_id(symbol: str, announced: pd.Timestamp) -> str:
    return f"adj-{symbol}-{announced:%Y%m%d%H%M}"  # ruling R-ID


# --- adjudications -------------------------------------------------------------------------------


def load_adjudications(path: Path | str) -> tuple[Mapping[str, Any], ...]:
    """The checked entries of an adjudications file: a strict-JSON list (no NaN or Infinity)."""

    def refuse(constant: str) -> None:
        raise AdjudicationError(f"{path}: {constant} is not JSON")

    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=refuse)
    except json.JSONDecodeError as error:
        raise AdjudicationError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(payload, list):
        raise AdjudicationError(f"{path} must hold a JSON list of adjudications")
    return check_adjudications(payload)


def check_adjudications(entries: Iterable[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    """``entries``, each checked (the schema is in the module docstring), as a tuple of copies.

    An entry names either a termination (``terminated_at``: the end of the last traded bar, a whole
    UTC hour) or, for a ``not_a_termination`` ruling, a notice (``notice_id``). A ``notice`` ruling
    on a termination names exactly one of ``notice_id`` (a crawled notice) and ``notice`` (one found
    by hand: ``announced_at``, ``settlement_at``, ``url``, optional ``title`` and ``kind``). Every
    entry carries non-empty ``evidence``. Nothing may be adjudicated twice.
    """

    checked: list[Mapping[str, Any]] = []
    seen: set[tuple[str, str, object]] = set()
    for position, entry in enumerate(entries):
        where = f"adjudication {position}"
        if not isinstance(entry, Mapping):
            raise AdjudicationError(f"{where} is not a JSON object")
        unknown = sorted(set(entry) - _ENTRY_KEYS)
        if unknown:
            raise AdjudicationError(f"{where} has unknown keys {unknown}")
        symbol = entry.get("symbol")
        try:
            validate_contract_symbol(symbol)
        except ValueError:
            raise AdjudicationError(f"{where} needs a USDT perpetual symbol, got {symbol!r}")
        where = f"adjudication {position} ({symbol})"
        decision = entry.get("decision")
        if decision not in DECISIONS:
            raise AdjudicationError(f"{where}: decision {decision!r} is not one of {DECISIONS}")
        evidence = entry.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise AdjudicationError(f"{where} needs non-empty evidence")
        urls = entry.get("urls", [])
        if not isinstance(urls, list) or not all(isinstance(url, str) and url for url in urls):
            raise AdjudicationError(f"{where}: urls must be a list of non-empty strings")
        if "terminated_at" in entry:
            terminated = _iso(entry["terminated_at"], f"{where} terminated_at")
            if terminated != terminated.floor("h"):
                raise AdjudicationError(
                    f"{where}: terminated_at {terminated} must be a whole hour (the end of the "
                    "last real bar)"
                )
            key: tuple[str, str, object] = ("termination", symbol, terminated)
            if decision == "notice":
                if ("notice_id" in entry) == ("notice" in entry):
                    raise AdjudicationError(
                        f"{where}: a notice ruling names exactly one of notice_id (a crawled "
                        "notice) and notice (one found by hand)"
                    )
                if "notice" in entry:
                    _check_notice_payload(entry["notice"], where)
                else:
                    _check_text(entry["notice_id"], f"{where} notice_id")
            elif "notice" in entry or "notice_id" in entry:
                raise AdjudicationError(
                    f"{where}: a {decision} ruling on a termination names no notice"
                )
        else:
            if decision != "not_a_termination" or "notice_id" not in entry or "notice" in entry:
                raise AdjudicationError(
                    f"{where} needs terminated_at (the end of the last real bar, a whole UTC "
                    "hour); only a not_a_termination ruling on a notice names a notice_id instead"
                )
            _check_text(entry["notice_id"], f"{where} notice_id")
            key = ("notice", symbol, entry["notice_id"])
        if key in seen:
            raise AdjudicationError(f"{where}: the same {key[0]} is adjudicated twice")
        seen.add(key)
        checked.append(dict(entry))
    return tuple(checked)


def _check_notice_payload(payload: object, where: str) -> None:
    if not isinstance(payload, Mapping):
        raise AdjudicationError(f"{where}: notice must be a JSON object")
    unknown = sorted(set(payload) - _NOTICE_KEYS)
    if unknown:
        raise AdjudicationError(f"{where}: notice has unknown keys {unknown}")
    for name in ("announced_at", "settlement_at"):
        if name not in payload:
            raise AdjudicationError(f"{where}: notice needs {name}")
        _iso(payload[name], f"{where} notice {name}")
    for name in ("url", "title"):
        if name in payload and not isinstance(payload[name], str):
            raise AdjudicationError(f"{where}: notice {name} must be a string")
    if "kind" in payload and payload["kind"] not in NOTICE_KINDS:
        raise AdjudicationError(f"{where}: notice kind {payload['kind']!r} not in {NOTICE_KINDS}")


def _check_text(value: object, what: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise AdjudicationError(f"{what} must be a non-empty string")


def _iso(value: object, what: str) -> pd.Timestamp:
    """An ISO time string in UTC (with ``Z`` or ``+00:00``), as a µs UTC timestamp."""

    try:
        return _utc_text(value, what)
    except ValueError as error:
        raise AdjudicationError(str(error)) from error


def _utc_text(value: object, what: str) -> pd.Timestamp:
    """An ISO time string in UTC (with ``Z`` or ``+00:00``), as a µs UTC timestamp."""

    if not isinstance(value, str):
        raise ValueError(f"{what} must be an ISO time string in UTC, got {value!r}")
    try:
        stamp = pd.Timestamp(value)
    except ValueError as error:
        raise ValueError(f"{what} {value!r} is not an ISO time: {error}") from error
    if stamp is pd.NaT or stamp.tzinfo is None or stamp.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{what} {value!r} must be an ISO time in UTC, ending Z or +00:00")
    return stamp.tz_convert("UTC").as_unit("us")


# --- terminations --------------------------------------------------------------------------------


def _traded_hours(bars_1h: pd.DataFrame) -> tuple[dict[str, np.ndarray], int | None]:
    """Per symbol, the sorted µs open times of its traded bars; and the bars' horizon (the end of
    the last bar of any symbol), ``None`` without bars."""

    for column in ("symbol", "open_time", "volume"):
        if column not in bars_1h.columns:
            raise ValueError(f"bars_1h lacks the column {column!r}")
    times = bars_1h["open_time"]
    if not isinstance(times.dtype, pd.DatetimeTZDtype) or str(times.dtype.tz) != "UTC":
        raise ValueError(f"bars_1h open_time must be tz-aware UTC, not {times.dtype}")
    stamps = times.astype(TIMESTAMP).astype("int64").to_numpy()
    if (stamps % _US_PER_HOUR).any():
        raise ValueError("bars_1h has an open_time that is not a whole hour")
    if not len(stamps):
        return {}, None
    traded = bars_1h["volume"].to_numpy(dtype=np.float64) > 0
    codes, names = pd.factorize(bars_1h["symbol"], sort=True)
    codes, times = codes[traded], stamps[traded]
    order = np.lexsort((times, codes))
    codes, times = codes[order], times[order]
    cuts = np.flatnonzero(np.diff(codes)) + 1
    starts, stops = np.r_[0, cuts], np.r_[cuts, len(codes)]
    hours = {
        str(names[codes[start]]): times[start:stop]
        for start, stop in zip(starts, stops, strict=True)
        if stop > start
    }
    return hours, int(stamps.max()) + _US_PER_HOUR


def terminations(
    bars_1h: pd.DataFrame,
    exchange_info: Mapping[str, Any],
    *,
    gap_days: int = TERMINATION_GAP_DAYS,
    horizon: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Every end of a contract's trading: ``symbol, last_real_bar, reason, resumed_at``.

    ``bars_1h`` needs ``symbol``, ``open_time`` (µs UTC, whole hours) and ``volume``; only traded
    bars count. ``exchange_info`` is the newest raw exchangeInfo payload. ``horizon`` (default: the
    end of the last bar) is where the data stops. A last traded bar is a termination when
    ``gap_days`` or more pass, from its end, without a traded bar (``gap``; ``resumed_at`` is the
    next traded bar of a relisted ticker); and a symbol's final traded bar also when exchangeInfo
    shows a delivery date at or before the horizon, or a status other than TRADING/no entry after
    the observed hourly trading end. A life trading through the horizon remains right-censored;
    a later snapshot's status/absence cannot establish its historical end. One row per termination,
    the first of ``REASONS`` that holds, sorted by symbol and time.
    """

    if gap_days < 1:
        raise ValueError(f"gap_days must be at least 1, got {gap_days}")
    hours, end = _traded_hours(bars_1h)
    if horizon is not None:
        end = _instant(horizon, "horizon").value // 1000
    index = exchange_index(exchange_info)
    placeholder = POLICY.lifecycle.perpetual_delivery_placeholder_ms
    gap = gap_days * _US_PER_DAY
    rows: list[tuple[str, int, str, int | None]] = []
    for symbol, times in hours.items():
        silences = np.diff(times) - _US_PER_HOUR
        for i in np.flatnonzero(silences >= gap):
            rows.append((symbol, int(times[i]), "gap", int(times[i + 1])))
        last = int(times[-1])
        signals = set()
        if end is not None and end - (last + _US_PER_HOUR) >= gap:
            signals.add("gap")
        entry = index.get(symbol)
        if entry is None:
            if end is not None and last + _US_PER_HOUR < end:
                signals.add("absent")
        else:
            delivery = entry.get("deliveryDate")
            if isinstance(delivery, int) and delivery != placeholder and end is not None:
                if delivery * 1000 <= end:
                    signals.add("delivery_date")
            # A current snapshot can describe a settlement after this build's
            # horizon. Its later status cannot end a still-trading historical
            # life early when the exchange supplies the actual future date.
            future_delivery = (
                isinstance(delivery, int)
                and delivery != placeholder
                and end is not None
                and delivery * 1000 > end
            )
            if (
                entry.get("status") != "TRADING"
                and not future_delivery
                and end is not None
                and last + _US_PER_HOUR < end
            ):
                signals.add("status")
        if signals:
            rows.append((symbol, last, next(r for r in REASONS if r in signals), None))
    rows.sort(key=lambda row: (row[0], row[1]))
    frame = pd.DataFrame(
        {
            "symbol": pd.Series([row[0] for row in rows], dtype="str"),
            "last_real_bar": _stamps([row[1] for row in rows]),
            "reason": pd.Series([row[2] for row in rows], dtype="str"),
            "resumed_at": _stamps([row[3] for row in rows]),
        }
    )
    return frame


def _stamps(values: Sequence[int | None]) -> pd.Series:
    return pd.Series(
        [pd.NaT if value is None else pd.Timestamp(value, unit="us", tz="UTC") for value in values],
        dtype=TIMESTAMP,
    )


# --- reconciliation ------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, eq=False)
class ReconcileReport:
    """One row per termination (``table``) with how it is explained, viewed by decision.

    ``decision`` is ``notice`` (the notice in force matches), ``adjudicated_notice``, ``no_notice``,
    ``not_a_termination`` or ``unmatched``; ``in_pool`` says whether the gate applies to it.
    """

    table: pd.DataFrame

    def _rows(self, mask: pd.Series) -> pd.DataFrame:
        return self.table[mask].reset_index(drop=True)

    @property
    def matched(self) -> pd.DataFrame:
        return self._rows(self.table["decision"].isin(_MATCHED))

    @property
    def unmatched(self) -> pd.DataFrame:
        """Pool terminations that nothing explains: must be empty."""
        return self._rows((self.table["decision"] == "unmatched") & self.table["in_pool"])

    @property
    def no_notice(self) -> pd.DataFrame:
        return self._rows(self.table["decision"] == "no_notice")

    @property
    def dismissed(self) -> pd.DataFrame:
        return self._rows(self.table["decision"] == "not_a_termination")

    @property
    def outside_pool(self) -> pd.DataFrame:
        return self._rows(~self.table["in_pool"])


def reconcile(
    notices: Iterable[Notice],
    terms: pd.DataFrame,
    pool_symbols: Collection[str],
    adjudications: Sequence[Mapping[str, Any]],
) -> ReconcileReport:
    """Explain every termination; raise ``UnreconciledTerminationError`` if one of a pool symbol
    stays unexplained (the exception carries the report).

    A termination with last traded bar ``b`` ends at ``T = b + 1h``. An adjudication naming
    ``(symbol, T)`` decides it. Otherwise the notice in force, the symbol's latest notice announced
    before ``T + MATCH_TOLERANCE``, explains it when ``|settlement_at - T| <= MATCH_TOLERANCE``. A
    revision that was superseded before the termination explains nothing. An adjudication that
    names no termination, or a notice that does not exist, raises ``AdjudicationError``.
    """

    table = _classify(tuple(notices), terms, adjudications)
    pool = frozenset(pool_symbols)
    table.insert(len(table.columns), "in_pool", table["symbol"].isin(pool).to_numpy(dtype=bool))
    report = ReconcileReport(table=table)
    unmatched = report.unmatched
    if not unmatched.empty:
        lines = []
        for row in unmatched.itertuples(index=False):
            nearest = (
                f"nearest notice {row.nearest_notice_id} settles {row.nearest_settlement_at}"
                if row.nearest_notice_id
                else "no notice names it"
            )
            lines.append(
                f"{row.symbol} last real bar {row.last_real_bar} ({row.reason}; {nearest})"
            )
        raise UnreconciledTerminationError(
            f"{len(lines)} termination(s) of pool symbols match no notice and no adjudication: "
            + "; ".join(lines)
            + ". Research each and record a ruling in tournament/top40-v9/"
            "lifecycle-adjudications.json",
            report=report,
        )
    return report


def no_notice_terminations(
    terms: pd.DataFrame, notices: Iterable[Notice], adjudications: Sequence[Mapping[str, Any]]
) -> pd.DataFrame:
    """The canonical ``terminations`` table (``symbol, last_real_bar``): every termination no
    notice explains, adjudicated ``no_notice`` or unmatched. The engine closes a position still
    open there at the worst traded price of the last days (``settlement_without_notice``)."""

    table = _classify(tuple(notices), terms, adjudications)
    rows = table[table["decision"].isin(("no_notice", "unmatched"))]
    frame = pd.DataFrame(
        {
            "symbol": rows["symbol"].astype("str").to_numpy(),
            "last_real_bar": rows["last_real_bar"].astype(TIMESTAMP).to_numpy(),
        },
        columns=[column for column, _ in EXTRA_TABLES["terminations"].columns],
    )
    frame["symbol"] = frame["symbol"].astype("str")
    frame["last_real_bar"] = pd.to_datetime(frame["last_real_bar"], utc=True).astype(TIMESTAMP)
    frame = frame.sort_values(["symbol", "last_real_bar"], kind="stable").reset_index(drop=True)
    return validate_table("terminations", frame)


def settlement_intervals(
    terms: pd.DataFrame, notices: Iterable[Notice], adjudications: Sequence[Mapping[str, Any]]
) -> dict[str, list[tuple[pd.Timestamp, pd.Timestamp | None]]]:
    """Per symbol, the ``(settled_at, resumed_at)`` intervals the bars clip cuts (R-CLIP-INTERVALS).

    ``settled_at`` is the explaining notice's settlement, or the end of the last traded bar when no
    notice explains the termination; ``resumed_at`` is a relisted ticker's first traded bar, or
    ``None``. A dismissed termination (``not_a_termination``) cuts nothing.
    """

    table = _classify(tuple(notices), terms, adjudications)
    intervals: dict[str, list[tuple[pd.Timestamp, pd.Timestamp | None]]] = {}
    for row in table.itertuples(index=False):
        if row.decision == "not_a_termination":
            continue
        start = row.settlement_at if row.decision in _MATCHED else row.terminated_at
        stop = None if pd.isna(row.resumed_at) else row.resumed_at
        if stop is not None and stop <= start:
            raise ValueError(f"{row.symbol}: settled at {start}, but trades again from {stop}")
        intervals.setdefault(row.symbol, []).append((start, stop))
    for symbol, spans in intervals.items():
        spans.sort(key=lambda span: span[0])
        for (start, stop), (after, _) in zip(spans, spans[1:], strict=False):
            if stop is None or stop > after:
                raise ValueError(f"{symbol}: settlement intervals overlap at {start} and {after}")
    return dict(sorted(intervals.items()))


def notices_without_termination(
    notices: Iterable[Notice],
    terms: pd.DataFrame,
    bars_1h: pd.DataFrame,
    *,
    adjudications: Sequence[Mapping[str, Any]],
    postponements: Iterable[Notice] = (),
    symbols: Collection[str] | None = None,
    gap_days: int = TERMINATION_GAP_DAYS,
    horizon: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Notices whose settlement passed while no termination came, each with an explanation.

    Checked: notices of ``symbols`` (default every symbol with bars) settled long enough before the
    horizon for the gap rule to have confirmed a termination. A notice with a termination within
    ``MATCH_TOLERANCE`` of its settlement is fine and not listed. Otherwise ``explanation`` is:

    - ``adjudicated``: a ``not_a_termination`` ruling names the notice;
    - ``postponed`` / ``superseded``: a later notice (``postponements`` included) was announced
      before the settlement, so this one was no longer in force;
    - ``no_contract``: the symbol had no traded bar from ``gap_days`` before the announcement to
      the settlement (the contract was gone, or not yet listed in this series);
    - ``unexplained``: none of these; the build stops until it is adjudicated.
    """

    rulings = check_adjudications(adjudications)
    ruled = {
        (entry["notice_id"], entry["symbol"])
        for entry in rulings
        if "terminated_at" not in entry and "notice_id" in entry
    }
    hours, end = _traded_hours(bars_1h)
    if horizon is not None:
        end = _instant(horizon, "horizon").value // 1000
    ends: dict[str, list[int]] = {}
    for row in terms.itertuples(index=False):
        ends.setdefault(str(row.symbol), []).append(_termination_end(row).value // 1000)
    acting = tuple(notices)
    revisions: dict[str, list[Notice]] = {}
    for notice in (*acting, *postponements):
        revisions.setdefault(notice.symbol, []).append(notice)
    tolerance = MATCH_TOLERANCE.value // 1000
    gap = gap_days * _US_PER_DAY
    rows = []
    for notice in sorted(acting, key=lambda n: (n.symbol, n.announced_at, n.notice_id)):
        if notice.settlement_at is None or notice.symbol not in hours or end is None:
            continue
        if symbols is not None and notice.symbol not in symbols:
            continue
        settled = notice.settlement_at.value // 1000
        if settled + gap + tolerance > end:
            continue  # too recent for the gap rule to have confirmed a termination
        if any(abs(ended - settled) <= tolerance for ended in ends.get(notice.symbol, [])):
            continue
        later = sorted(
            (
                other
                for other in revisions.get(notice.symbol, [])
                if notice.announced_at < other.announced_at < notice.settlement_at
            ),
            key=lambda other: other.announced_at,
        )
        times = hours[notice.symbol]
        announced = notice.announced_at.value // 1000
        first = int(np.searchsorted(times, announced - gap, side="left"))
        alive = first < len(times) and times[first] <= settled
        if (notice.notice_id, notice.symbol) in ruled:
            explanation, detail = "adjudicated", "a not_a_termination ruling names this notice"
        elif later:
            explanation = "postponed" if later[-1].settlement_at is None else "superseded"
            detail = "by " + ", ".join(other.notice_id for other in later)
        elif not alive:
            explanation, detail = "no_contract", "no traded bar between the notice and settlement"
        else:
            explanation, detail = "unexplained", "the contract traded on past the settlement"
        rows.append(
            {
                "notice_id": notice.notice_id,
                "symbol": notice.symbol,
                "announced_at": notice.announced_at,
                "settlement_at": notice.settlement_at,
                "explanation": explanation,
                "detail": detail,
            }
        )
    columns = ["notice_id", "symbol", "announced_at", "settlement_at", "explanation", "detail"]
    frame = pd.DataFrame(rows, columns=columns)
    for column in ("announced_at", "settlement_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
    for column in ("notice_id", "symbol", "explanation", "detail"):
        frame[column] = frame[column].astype("str")
    return frame


def _termination_end(row):
    observed = _us(row.last_real_bar) + _HOUR
    official = getattr(row, "unobserved_settlement_at", pd.NaT)
    if pd.isna(official):
        return observed
    if str(row.reason) != "reviewed_unobserved_final_tail" or _us(official) <= observed:
        raise ValueError(
            "official missing-tail endpoint lacks its separate reviewed source binding"
        )
    return _us(official)


def _classify(
    notices: tuple[Notice, ...], terms: pd.DataFrame, adjudications: Sequence[Mapping[str, Any]]
) -> pd.DataFrame:
    """One row per termination: how it is explained (see ``ReconcileReport``)."""

    for column in ("symbol", "last_real_bar", "reason", "resumed_at"):
        if column not in terms.columns:
            raise ValueError(f"terminations lack the column {column!r}")
    rulings = check_adjudications(adjudications)
    by_id = {(notice.notice_id, notice.symbol): notice for notice in notices}
    by_symbol: dict[str, list[Notice]] = {}
    for notice in notices:
        by_symbol.setdefault(notice.symbol, []).append(notice)
    on_terms: dict[tuple[str, pd.Timestamp], Mapping[str, Any]] = {}
    for entry in rulings:
        if "terminated_at" in entry:
            on_terms[(entry["symbol"], _iso(entry["terminated_at"], "terminated_at"))] = entry
        elif (entry["notice_id"], entry["symbol"]) not in by_id:
            raise AdjudicationError(
                f"the not_a_termination ruling names notice {entry['notice_id']} for "
                f"{entry['symbol']}, which is not among the notices"
            )
    used: set[tuple[str, pd.Timestamp]] = set()
    rows = []
    for row in terms.sort_values(["symbol", "last_real_bar"], kind="stable").itertuples(
        index=False
    ):
        symbol = str(row.symbol)
        last = _us(row.last_real_bar)
        ended = _termination_end(row)
        candidates = by_symbol.get(symbol, [])
        nearest = min(
            (n for n in candidates if n.settlement_at is not None),
            key=lambda n: (abs(n.settlement_at - ended), n.notice_id),
            default=None,
        )
        record = {
            "symbol": symbol,
            "last_real_bar": last,
            "terminated_at": ended,
            "reason": str(row.reason),
            "resumed_at": pd.NaT if pd.isna(row.resumed_at) else _us(row.resumed_at),
            "decision": "unmatched",
            "notice_id": "",
            "settlement_at": pd.NaT,
            "nearest_notice_id": "" if nearest is None else nearest.notice_id,
            "nearest_settlement_at": pd.NaT if nearest is None else nearest.settlement_at,
        }
        ruling = on_terms.get((symbol, ended))
        if ruling is not None:
            used.add((symbol, ended))
            decision = ruling["decision"]
            if decision == "notice":
                if "notice_id" in ruling:
                    notice_id = ruling["notice_id"]
                else:
                    announced = _iso(ruling["notice"]["announced_at"], "announced_at")
                    notice_id = _adjudicated_id(symbol, announced)
                notice = by_id.get((notice_id, symbol))
                if notice is None:
                    raise AdjudicationError(
                        f"the ruling on {symbol} at {ended} names notice {notice_id}, which is not "
                        "among the notices"
                    )
                record.update(
                    decision="adjudicated_notice",
                    notice_id=notice.notice_id,
                    settlement_at=notice.settlement_at,
                )
            else:
                record["decision"] = decision
        else:
            notice = explaining_notice(candidates, ended)
            if notice is not None:
                record.update(
                    decision="notice",
                    notice_id=notice.notice_id,
                    settlement_at=notice.settlement_at,
                )
        rows.append(record)
    stale = sorted(set(on_terms) - used)
    if stale:
        names = ", ".join(f"{symbol} at {when}" for symbol, when in stale)
        raise AdjudicationError(
            f"adjudication(s) that names no termination: {names}; the data changed or the ruling "
            "is wrong"
        )
    frame = pd.DataFrame(rows, columns=list(_TABLE_COLUMNS))
    for column in (
        "last_real_bar",
        "terminated_at",
        "resumed_at",
        "settlement_at",
        "nearest_settlement_at",
    ):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
    for column in ("symbol", "reason", "decision", "notice_id", "nearest_notice_id"):
        frame[column] = frame[column].astype("str")
    return frame


def explaining_notice(candidates: Sequence[Notice], ended: pd.Timestamp) -> Notice | None:
    """The notice that explains a termination whose trading ended at ``ended`` (the end of its
    last traded bar), or None: the notice in force -- the latest of ``candidates`` announced before
    ``ended + MATCH_TOLERANCE`` (of those announced together, the closest settlement) -- when its
    settlement is within ``MATCH_TOLERANCE`` of ``ended``. The canonical build classifies every
    termination with it (``reconcile``, ``no_notice_terminations``), and the live append decides
    a forward no-notice termination with it (ruling R-TERMINATION-CANONICAL-MATCH)."""

    before = [
        notice
        for notice in candidates
        if notice.announced_at < ended + MATCH_TOLERANCE and notice.settlement_at is not None
    ]
    if not before:
        return None
    latest = max(notice.announced_at for notice in before)
    best = min(
        (notice for notice in before if notice.announced_at == latest),
        key=lambda notice: (abs(notice.settlement_at - ended), notice.notice_id),
    )
    return best if abs(best.settlement_at - ended) <= MATCH_TOLERANCE else None


# --- relisted tickers: one name per life (rulings R-RELISTED-LIVES, R-LIFE-NAMES, R-LIVES-GAP) ----

LIFE_SEPARATOR = "@"
# The table name, and the column that says which life a row belongs to. ``contracts`` is split
# separately: each life gets its own row.
LIFE_TIME_COLUMNS: Mapping[str, str] = types.MappingProxyType(
    {
        "bars_1h": "open_time",
        "funding": "funding_time",
        "open_interest_1h": "hour",
        "klines_1m_events": "open_time",
        "notices": "announced_at",
        "terminations": "last_real_bar",
        "exits": "exit_time",
        "membership": "week",
    }
)
LIFE_TABLES = (
    "bars_1h",
    "funding",
    "open_interest_1h",
    "klines_1m_events",
    "notices",
    "contracts",
    "terminations",
    "exits",
    "membership",
)
# Funding settlements inside a ticker's [settled_at, resumed_at) gap (R-LIVES-GAP), or after its
# final settlement, [settled_at, +inf) (R-FUNDING-AFTER-FINAL), describe no tradable contract:
# Binance's archives ran on after the contract died. They are dropped and counted, for every ticker,
# relisted or not. Funding only: every other row inside a gap keeps the earlier life's name. A
# notice's 1m window keeps every fetched minute (zero-trade, never quoted by exit_quote), so a lives
# run after the events build changes nothing. The clipped bars hold no gap rows; a bar inside a
# settled->resumed gap is refused.
GAP_DROP_TABLES = ("funding",)
_ADJUDICATED_ID = re.compile(r"^adj-(?P<symbol>.+)-(?P<stamp>\d{12})$")
Interval = tuple[pd.Timestamp, pd.Timestamp | None]


@dataclasses.dataclass(frozen=True)
class Life:
    """One life of a relisted ticker (ruling R-LIFE-NAMES).

    The first life keeps the plain ticker and has no ``start``. Each later life opened when the
    ticker resumed trading, at ``start``, and is named ``<TICKER>@<YYYYMMDD>`` after that UTC
    day, a fact known when the life began. A row belongs to the life with ``start <= time < end``;
    the latest life has no ``end``. ``settled_at`` is the settlement that ended the life (``None``
    while it trades)."""

    ticker: str
    name: str
    start: pd.Timestamp | None
    end: pd.Timestamp | None
    settled_at: pd.Timestamp | None


def life_name(ticker: str, resumed_at: pd.Timestamp) -> str:
    """``<TICKER>@<YYYYMMDD>``: the life of ``ticker`` that began on that UTC day."""

    validate_contract_symbol(ticker)
    return f"{ticker}{LIFE_SEPARATOR}{_instant(resumed_at, 'resumed_at'):%Y%m%d}"


def life_ticker(symbol: str) -> str:
    """The exchange and archive ticker of ``symbol``: itself, or the ticker of a life name."""

    try:
        ticker, day = split_life_symbol(symbol)
        if day is not None:
            validate_contract_symbol(symbol, allow_life=True)
        return ticker
    except ValueError as error:
        if isinstance(symbol, str) and LIFE_SEPARATOR in symbol:
            raise ValueError(f"{symbol!r} is not a life name <TICKER>@<YYYYMMDD>") from error
        raise


def current_life(ticker: str, settlements: Mapping[str, Sequence[Interval]]) -> str:
    """The canonical name of ``ticker``'s latest life: what forward and live code trade the
    exchange ticker as. A ticker that never came back is its own name."""

    plain = life_ticker(ticker)
    lives = lives_of(settlements).get(plain)
    return lives[-1].name if lives else plain


def read_settlements(path: Path) -> dict[str, list[Interval]]:
    """A ``settlements.json``: ``{symbol: [[settled_at, resumed_at or null], ...]}``."""

    payload = _read_json(path)
    if not isinstance(payload, Mapping):
        raise ValueError(f"{path} must hold a JSON object of symbol -> settlement intervals")
    settlements: dict[str, list[Interval]] = {}
    for symbol, spans in payload.items():
        if not isinstance(spans, list) or not all(
            isinstance(span, list) and len(span) == 2 for span in spans
        ):
            raise ValueError(f"{path}: {symbol} needs a list of [settled_at, resumed_at] pairs")
        settlements[str(symbol)] = [
            (
                _utc_text(start, f"{path} {symbol} settled_at"),
                None if stop is None else _utc_text(stop, f"{path} {symbol} resumed_at"),
            )
            for start, stop in spans
        ]
    return settlements


def settlements_json(settlements: Mapping[str, Sequence[Interval]]) -> dict[str, list]:
    """``settlements`` as ``settlements.json`` holds them, keys sorted."""

    return {
        symbol: [[_iso_text(start), _iso_text(stop)] for start, stop in spans]
        for symbol, spans in sorted(settlements.items())
    }


def plain_settlements(settlements: Mapping[str, Sequence[Interval]]) -> dict[str, list[Interval]]:
    """Every ticker's intervals, with the entries of its lives (under either naming) merged back
    in. This is what a build over the raw, plain-ticker archives reads: the bars clip (73 clip
    rows, not one more per life entry) and the funding relisting rule."""

    merged: dict[str, list[Interval]] = {}
    for key, spans in settlements.items():
        target = merged.setdefault(life_ticker(str(key)), [])
        for span in spans:
            interval = _interval(span, str(key))
            if interval not in target:
                target.append(interval)
    for ticker, spans in merged.items():
        spans.sort(key=lambda span: span[0])
        for (start, stop), (after, _) in zip(spans, spans[1:], strict=False):
            if stop is None or stop > after:
                raise ValueError(f"settlements: {ticker} intervals overlap at {start} and {after}")
    return dict(sorted(merged.items()))


def lives_of(settlements: Mapping[str, Sequence[Interval]]) -> dict[str, tuple[Life, ...]]:
    """Every life of each relisted ticker (one that resumed after a settlement), oldest first:
    the plain first life, then one per resumption. A settlement without a resumption ends the
    latest life and opens none."""

    lives: dict[str, tuple[Life, ...]] = {}
    for ticker, spans in plain_settlements(settlements).items():
        resumptions = [stop for _, stop in spans if stop is not None]
        if not resumptions:
            continue
        starts: list[pd.Timestamp | None] = [None, *resumptions]
        ticker_lives = []
        for index, start in enumerate(starts):
            end = starts[index + 1] if index + 1 < len(starts) else None
            ended = [
                settled
                for settled, _ in spans
                if (start is None or settled >= start) and (end is None or settled < end)
            ]
            ticker_lives.append(
                Life(
                    ticker=ticker,
                    name=ticker if start is None else life_name(ticker, start),
                    start=start,
                    end=end,
                    settled_at=ended[-1] if ended else None,
                )
            )
        names = [life.name for life in ticker_lives]
        if len(set(names)) != len(names):
            raise ValueError(f"{ticker}: two lives began on the same day: {names}")
        lives[ticker] = tuple(ticker_lives)
    return lives


def classification_lives(settlements: Mapping[str, Sequence[Interval]]):
    """Instrument boundaries for the metadata classifier, including the prior settlement."""
    result = {}
    for ticker, ticker_lives in lives_of(settlements).items():
        prior = None
        versions = []
        for life in ticker_lives:
            versions.append(ContractLife(life.name, life.start, life.end, prior))
            prior = life.settled_at
        result[ticker] = tuple(versions)
    return result


def life_settlements(settlements: Mapping[str, Sequence[Interval]]) -> dict[str, list[Interval]]:
    """The ``settlements.json`` of the split tables. Every ticker keeps all its intervals, because
    the builds over the raw archives read them by plain ticker. Each later life also gets its own
    entry: the interval that ended it, or none while it trades."""

    plain = plain_settlements(settlements)
    out: dict[str, list[Interval]] = {ticker: list(spans) for ticker, spans in plain.items()}
    for ticker, ticker_lives in lives_of(plain).items():
        for life in ticker_lives[1:]:
            out[life.name] = [
                (settled, resumed)
                for settled, resumed in plain[ticker]
                if settled >= life.start and (life.end is None or settled < life.end)
            ]
    return dict(sorted(out.items()))


@dataclasses.dataclass(frozen=True, eq=False)
class LivesSplit:
    frames: Mapping[str, pd.DataFrame]  # the tables given, each row named for its life
    settlements: dict[str, list[Interval]]  # life_settlements(settlements)
    lives: dict[str, tuple[Life, ...]]
    renamed: Mapping[str, int]  # rows renamed per table; for contracts, rows added or changed
    dropped: Mapping[str, Mapping[str, int]]  # per table, the rows dropped per ticker (all kinds)
    dropped_after_final: Mapping[str, Mapping[str, int]]  # those after a final settlement


def split_lives(
    frames: Mapping[str, pd.DataFrame],
    settlements: Mapping[str, Sequence[Interval]],
    *,
    bars: pd.DataFrame | None = None,
) -> LivesSplit:
    """Give every life of a relisted ticker its own name in ``frames`` (rulings R-RELISTED-LIVES
    and R-LIFE-NAMES).

    A relisted ticker names several instruments: BNX before and after its x0.0118 redenomination,
    two different PUMP and LIT tokens. A long-lookback signal reading one series would see fake
    returns. So the first life keeps the plain ticker and each later life is named
    ``<TICKER>@<YYYYMMDD>`` after the UTC day it began (``lives_of``). A name therefore encodes
    only facts known when its life began, never a later settlement.

    Every row of a ticker is first read under the plain ticker, whatever life name it carries
    (this migrates any earlier naming), then given the name of the life its time column
    (``LIFE_TIME_COLUMNS``) falls in. An adjudicated notice id ``adj-<SYMBOL>-...`` follows its
    row's name. Funding rows inside a ``[settled_at, resumed_at)`` gap (R-LIVES-GAP), and funding
    rows after any ticker's final settlement, ``[settled_at, +inf)`` (R-FUNDING-AFTER-FINAL), are
    dropped and counted per ticker; a bar inside a gap raises ``ValueError``; any other row there
    (a 1m event minute, open interest) keeps the name of the life before the gap.

    ``contracts`` gets one row per life:

    - the first life keeps the ticker's original onboarding;
    - each later life is onboarded at its resumption;
    - each life gets its own first and last bars (from ``bars_1h`` in ``frames`` or from
      ``bars``, any frame with ``symbol``, ``open_time`` and ``volume``);
    - every life but the latest is archive-only; each retains its independently verified
      instrument classification. A ticker-level row cannot identify an unknown later life.

    Splitting split tables changes nothing and returns the same frames. Every output is
    validated.
    """

    unknown = sorted(set(frames) - set(LIFE_TABLES))
    if unknown:
        raise ValueError(f"split_lives knows no table {unknown}; it splits {LIFE_TABLES}")
    plain = plain_settlements(settlements)
    lives = lives_of(plain)
    out: dict[str, pd.DataFrame] = {}
    renamed: dict[str, int] = {}
    dropped: dict[str, Mapping[str, int]] = {}
    after_final: dict[str, Mapping[str, int]] = {}
    for name in LIFE_TABLES:
        if name in frames and name != "contracts":
            out[name], renamed[name], dropped[name], after_final[name] = _rename_lives(
                name, frames[name], lives, plain
            )
    if "contracts" in frames:
        source = out.get("bars_1h", bars)
        if source is None:
            raise ValueError("splitting contracts needs the bars (bars_1h) to place every life")
        out["contracts"], renamed["contracts"] = _split_contracts(
            frames["contracts"], source, lives
        )
        dropped["contracts"] = after_final["contracts"] = {}
    return LivesSplit(
        frames=types.MappingProxyType(out),
        settlements=life_settlements(plain),
        lives=lives,
        renamed=types.MappingProxyType(renamed),
        dropped=types.MappingProxyType(dropped),
        dropped_after_final=types.MappingProxyType(after_final),
    )


def merge_lives(bars: pd.DataFrame) -> tuple[pd.DataFrame, bool]:
    """``bars`` with every life name read as its ticker again (one series per ticker), and whether
    there was any. A life and its ticker holding the same hour raises ``ValueError``."""

    symbols = bars["symbol"]
    marked = symbols.str.contains(LIFE_SEPARATOR, regex=False).to_numpy(dtype=bool)
    if not marked.any():
        return bars, False
    out = bars.copy()
    out["symbol"] = _tickers(symbols)
    out = out.sort_values(["symbol", "open_time"], kind="stable").reset_index(drop=True)
    if out.duplicated(["symbol", "open_time"]).any():
        raise ValueError("bars_1h holds a life and its ticker at the same hour")
    return out, True


def _tickers(symbols: pd.Series) -> pd.Series:
    """``symbols`` with every life name replaced by its ticker (each one checked)."""

    marked = symbols.str.contains(LIFE_SEPARATOR, regex=False).to_numpy(dtype=bool)
    if not marked.any():
        return symbols
    for name in pd.unique(symbols[marked]):
        life_ticker(str(name))  # raises on a malformed life name
    plain = symbols.str.split(LIFE_SEPARATOR, n=1).str[0]
    return symbols.where(~marked, plain).astype("str")


def _life_names(
    tickers: pd.Series, times: pd.Series, lives: Mapping[str, tuple[Life, ...]]
) -> pd.Series:
    """The canonical name of each row: ``tickers`` (plain) named for the life ``times`` falls in.

    The lives run oldest first and each later life takes every row from its start on, so the next
    one takes over at its own start: a row ends up with the life where ``start <= time < end``."""

    names = tickers.copy()
    for ticker, ticker_lives in lives.items():
        family = (tickers == ticker).to_numpy(dtype=bool)
        if not family.any():
            continue
        for life in ticker_lives[1:]:
            rows = family & (times >= life.start).to_numpy(dtype=bool)
            if rows.any():
                names[rows] = life.name
    return names.astype("str")


def _gap_rows(
    tickers: pd.Series,
    times: pd.Series,
    lives: Mapping[str, tuple[Life, ...]],
    plain: Mapping[str, Sequence[Interval]],
) -> tuple[np.ndarray, dict[str, int]]:
    """The rows inside a relisted ticker's ``[settled_at, resumed_at)`` gap, and how many per
    ticker."""

    gap = np.zeros(len(tickers), dtype=bool)
    counts: dict[str, int] = {}
    for ticker in lives:
        family = (tickers == ticker).to_numpy(dtype=bool)
        if not family.any():
            continue
        for settled, resumed in plain[ticker]:
            if resumed is None:
                continue
            rows = (
                family
                & (times >= settled).to_numpy(dtype=bool)
                & (times < resumed).to_numpy(dtype=bool)
            )
            if rows.any():
                gap = gap | rows
                counts[ticker] = counts.get(ticker, 0) + int(rows.sum())
    return gap, counts


def _after_final_rows(
    tickers: pd.Series, times: pd.Series, plain: Mapping[str, Sequence[Interval]]
) -> tuple[np.ndarray, dict[str, int]]:
    """The rows at or after a ticker's final settlement (one with no resumption), and how many
    per ticker. Every ticker counts, relisted or not."""

    after = np.zeros(len(tickers), dtype=bool)
    counts: dict[str, int] = {}
    for ticker, spans in plain.items():
        finals = [settled for settled, resumed in spans if resumed is None]
        if not finals:
            continue
        rows = (tickers == ticker).to_numpy(dtype=bool) & (times >= finals[-1]).to_numpy(dtype=bool)
        if rows.any():
            after = after | rows
            counts[ticker] = int(rows.sum())
    return after, counts


def _rename_lives(
    name: str,
    frame: pd.DataFrame,
    lives: Mapping[str, tuple[Life, ...]],
    plain: Mapping[str, Sequence[Interval]],
) -> tuple[pd.DataFrame, int, dict[str, int], dict[str, int]]:
    validate_table(name, frame)
    column = LIFE_TIME_COLUMNS[name]
    tickers = _tickers(frame["symbol"])
    gap, counts = _gap_rows(tickers, frame[column], lives, plain)
    if gap.any() and name == "bars_1h":
        raise ValueError(
            f"bars_1h holds {int(gap.sum())} bars inside a settled->resumed gap {counts}: clip "
            "the bars with settlements.json before splitting the lives"
        )
    finals: dict[str, int] = {}
    if name in GAP_DROP_TABLES:
        after, finals = _after_final_rows(tickers, frame[column], plain)
        gap = gap | after
        for ticker, count in finals.items():
            counts[ticker] = counts.get(ticker, 0) + count
    if not gap.any() or name not in GAP_DROP_TABLES:
        gap, counts, finals = np.zeros(len(frame), dtype=bool), {}, {}
    work = frame[~gap] if gap.any() else frame
    tickers = tickers[~gap] if gap.any() else tickers
    names = _life_names(tickers, work[column], lives)
    renamed = int((names != work["symbol"]).sum())
    ids = None
    if "notice_id" in work.columns:
        ids = _life_notice_ids(work["notice_id"], names)
        renamed_ids = int((ids != work["notice_id"]).sum())
    else:
        renamed_ids = 0
    if not renamed and not renamed_ids and not gap.any():
        return frame, 0, {}, {}
    out = work.copy()
    out["symbol"] = names.to_numpy()
    out["symbol"] = out["symbol"].astype("str")
    if ids is not None:
        out["notice_id"] = ids.to_numpy()
        out["notice_id"] = out["notice_id"].astype("str")
    spec = SPECS[name] if name in SPECS else EXTRA_TABLES[name]
    out = out.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
    return validate_table(name, out), renamed, dict(sorted(counts.items())), finals


def _life_notice_ids(notice_ids: pd.Series, symbols: pd.Series) -> pd.Series:
    """Adjudicated notice ids ``adj-<SYMBOL>-<YYYYMMDDHHMM>`` named for their row's life (N6)."""

    parts = notice_ids.str.extract(_ADJUDICATED_ID.pattern)
    adjudicated = parts["stamp"].notna().to_numpy(dtype=bool)
    if not adjudicated.any():
        return notice_ids
    ids = notice_ids.copy()
    renamed = "adj-" + symbols[adjudicated] + "-" + parts.loc[adjudicated, "stamp"]
    ids[adjudicated] = renamed.to_numpy()
    return ids.astype("str")


def _split_contracts(
    contracts: pd.DataFrame, bars: pd.DataFrame, lives: Mapping[str, tuple[Life, ...]]
) -> tuple[pd.DataFrame, int]:
    validate_frame("contracts", contracts)
    names = _life_names(_tickers(bars["symbol"]), bars["open_time"], lives)
    extent = pd.DataFrame(
        {
            "symbol": names.to_numpy(),
            "open_time": bars["open_time"].to_numpy(),
            "traded": bars["volume"].to_numpy(dtype=np.float64) > 0,
        }
    )
    first = extent.groupby("symbol", sort=False)["open_time"].min()
    last = extent[extent["traded"]].groupby("symbol", sort=False)["open_time"].max()

    def stamp(series: pd.Series, symbol: str) -> pd.Timestamp:
        value = series.get(symbol, pd.NaT)
        return pd.NaT if pd.isna(value) else _us(value)

    rows: dict[str, dict[str, Any]] = {}
    for ticker, family in _contract_life_rows(contracts).items():
        ticker_lives = lives.get(ticker)
        if not ticker_lives:
            if set(family) != {ticker}:
                raise UnreviewedSymbolError(
                    f"{ticker}: independently classified life rows have no matching life boundaries"
                )
            rows[ticker] = family[ticker]
            continue
        for index, life in enumerate(ticker_lives):
            if life.name not in first.index:
                continue  # A reconciled life outside this data window has no contract row.
            base = family.get(life.name)
            if base is None:
                raise UnreviewedSymbolError(
                    f"{ticker}: no independently classified metadata for life {life.name}; "
                    "rebuild lifecycle with its historical public exchangeInfo inputs"
                )
            latest = index == len(ticker_lives) - 1
            rows[life.name] = {
                "symbol": life.name,
                "base": base["base"],
                "onboard_time": base["onboard_time"]
                if life.start is None
                else max(base["onboard_time"], life.start),
                "first_bar": stamp(first, life.name),
                "last_real_bar": stamp(last, life.name),
                "eligible": base["eligible"],
                "reasons": base["reasons"],
                "archive_only": base["archive_only"] if latest else True,
            }
    spec = SPECS["contracts"]
    frame = pd.DataFrame(
        [rows[symbol] for symbol in sorted(rows)], columns=[column for column, _ in spec.columns]
    )
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
        elif kind == "str":
            frame[column] = frame[column].astype("str")
        else:
            frame[column] = frame[column].astype(bool)
    frame = validate_frame("contracts", frame)
    if frame.equals(contracts):
        return contracts, 0
    before = {row["symbol"]: row for row in contracts.to_dict("records")}
    changed = sum(
        1
        for row in frame.to_dict("records")
        if row["symbol"] not in before or not _same_record(before[row["symbol"]], row)
    ) + len(set(before) - set(frame["symbol"]))
    return frame, changed


def _contract_life_rows(contracts: pd.DataFrame) -> dict[str, dict[str, dict[str, Any]]]:
    """Keep each verified instrument row; merging a ticker must not overwrite historical types."""
    families: dict[str, dict[str, dict[str, Any]]] = {}
    for row in contracts.to_dict("records"):
        families.setdefault(life_ticker(row["symbol"]), {})[row["symbol"]] = row
    return families


def _same_record(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return a.keys() == b.keys() and all(
        (pd.isna(a[key]) and pd.isna(b[key]))
        if pd.isna(a[key]) or pd.isna(b[key])
        else a[key] == b[key]
        for key in a
    )


def _lives_text(lives: Mapping[str, tuple[Life, ...]]) -> str:
    return ", ".join(
        life.name for ticker_lives in lives.values() for life in ticker_lives if life.start
    )


def _interval(span: object, symbol: str) -> Interval:
    if not isinstance(span, tuple | list) or len(span) != 2:
        raise ValueError(f"settlements: {symbol} holds {span!r}, not a (settled_at, resumed_at)")
    start, stop = span
    start = _utc_text(start, f"{symbol} settled_at") if isinstance(start, str) else _us(start)
    if stop is not None:
        stop = _utc_text(stop, f"{symbol} resumed_at") if isinstance(stop, str) else _us(stop)
        if stop <= start:
            raise ValueError(f"settlements: {symbol} resumes at {stop}, not after {start}")
    return start, stop


# --- raw snapshots (exchangeInfo, the archive symbol listing) -------------------------------------


def store_snapshot(
    root: Path,
    stem: str,
    payload: Mapping[str, Any],
    *,
    fetched_at: pd.Timestamp,
    source: str,
    receipt: Mapping[str, Any] | None = None,
) -> Path:
    """Write ``payload`` as canonical JSON to ``root/<stem>-<YYYYmmddTHHMMSSZ>.json`` (never over
    an existing file) and append its receipt to ``root/index.jsonl``; return the path."""

    if stem not in SNAPSHOT_STEMS:
        raise ValueError(f"unknown snapshot {stem!r}; known: {SNAPSHOT_STEMS}")
    stamp = _instant(fetched_at, "fetched_at").floor("s")
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{stem}-{stamp:%Y%m%dT%H%M%SZ}.json"
    if path.exists():
        raise FileExistsError(f"{path} exists; snapshots are never rewritten")
    body = _canonical_json(payload)
    _write_bytes(path, body)
    line = {
        "file": path.name,
        "fetched_at": stamp.isoformat(),
        "source": source,
        "sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body),
        **dict(receipt or {}),
    }
    with (root / "index.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, sort_keys=True, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return path


def stored_snapshots(root: Path, stem: str) -> tuple[Path, ...]:
    """Every ``<stem>-<stamp>.json`` under ``root``, newest first."""

    pattern = re.compile(rf"^{re.escape(stem)}-\d{{8}}T\d{{6}}Z\.json$")
    if not root.is_dir():
        return ()
    names = sorted((path.name for path in root.iterdir() if pattern.match(path.name)), reverse=True)
    return tuple(root / name for name in names)


def newest_snapshot(root: Path, stem: str) -> Path | None:
    """The newest ``<stem>-<stamp>.json`` under ``root``, or ``None``."""

    stored = stored_snapshots(root, stem)
    return stored[0] if stored else None


def adopt_snapshot(
    root: Path,
    stem: str,
    source: Path,
    *,
    fetched_at: pd.Timestamp,
    receipt: Mapping[str, Any] | None = None,
) -> Path:
    """Store a copy of the JSON file ``source`` as the ``stem`` snapshot fetched at ``fetched_at``,
    with ``source`` and its bytes' sha256 in the receipt, so a build reads it from ``root`` and not
    from wherever it came from. Adopting the same content again returns the stored copy; other
    content under the same time raises ``FileExistsError``."""

    data = Path(source).read_bytes()
    payload = json.loads(data)
    stamp = _instant(fetched_at, "fetched_at").floor("s")
    path = root / f"{stem}-{stamp:%Y%m%dT%H%M%SZ}.json"
    if path.exists():
        if path.read_bytes() == _canonical_json(payload):
            return path
        raise FileExistsError(f"{path} holds another copy; snapshots are never rewritten")
    extra: dict[str, Any] = {"source_sha256": hashlib.sha256(data).hexdigest(), "adopted": True}
    if isinstance(payload, Mapping) and isinstance(payload.get("symbols"), list):
        extra["symbols"] = len(payload["symbols"])
    return store_snapshot(
        root,
        stem,
        payload,
        fetched_at=stamp,
        source=str(source),
        receipt={**extra, **dict(receipt or {})},
    )


def fetch_exchange_info(root: Path, *, client: Any = None) -> Path:
    """Store one fresh exchangeInfo, read through the local proxy (one request)."""

    own = client is None
    proxy = ProxyClient() if own else client
    try:
        fetched_at = pd.Timestamp.now(tz="UTC")
        payload = proxy.exchange_info()
    finally:
        if own:
            proxy.close()
    return store_snapshot(
        root,
        "exchange_info",
        payload,
        fetched_at=fetched_at,
        source=f"ProxyClient.exchange_info() {POLICY.proxy_url}{EXCHANGE_INFO}",
        receipt={"symbols": len(payload["symbols"]), "serverTime": payload.get("serverTime")},
    )


def fetch_archive_symbols(root: Path, *, client: Any = None) -> Path:
    """Store the USD-M symbols that have 1h kline archives on data.binance.vision (every contract
    that ever traded, delisted ones included), from the bucket's listing."""

    own = client is None
    http = default_client() if own else client
    try:
        listed_at = pd.Timestamp.now(tz="UTC")
        prefixes = {
            symbols_prefix(kind): list_archive_symbols(symbols_prefix(kind), client=http)
            for kind in ARCHIVE_SYMBOL_KINDS
        }
    finally:
        if own:
            http.close()
    payload = {
        "listed_at": listed_at.floor("s").isoformat(),
        "source": LISTING_URL,
        "prefixes": prefixes,
        "symbols": sorted(set().union(*prefixes.values())),
    }
    return store_snapshot(
        root,
        "archive_symbols",
        payload,
        fetched_at=listed_at,
        source=LISTING_URL,
        receipt={
            "symbols": len(payload["symbols"]),
            "prefixes": {prefix: len(names) for prefix, names in prefixes.items()},
        },
    )


# --- the build -----------------------------------------------------------------------------------

LIFECYCLE_OUTPUTS = (
    "notices.parquet",
    "contracts.parquet",
    "terminations.parquet",
    "settlements.json",
    "notice_availability.json",
    "unobserved_trade_data.json",
    "unobserved_trade_data.membership.json",
    "contract_life_identity.json",
)


@dataclasses.dataclass(frozen=True)
class LifecycleInputs:
    bars_1h: Path  # the canonical bars (Task 6); their earlier lives may already be split
    notices: Path  # the parsed notices (Task 5), data/top40v9/raw/notices/parsed.parquet
    adjudications: Path  # tournament/top40-v9/lifecycle-adjudications.json
    exchange_info: tuple[Path, ...]  # newest first; the first decides terminations
    archive_symbols: Path | None  # the archive symbol listing (fetch_archive_symbols)
    pool: Path  # the symbols the gate reconciles: {"symbols": [...]} or a JSON list
    gap_days: int = TERMINATION_GAP_DAYS
    identity_reviews: Path | None = None
    identity_review_approval: Path | None = None


@dataclasses.dataclass(frozen=True)
class LifecycleResult:
    status: int  # 0: reconciled, tables written; 3: a human must look (report only)
    report: dict[str, Any]


def build_lifecycle(
    inputs: LifecycleInputs,
    out: Path,
    *,
    log: Callable[[str], None],
    check_clip: bool = True,
) -> LifecycleResult:
    """Screen the notices, classify the contracts, find the terminations and reconcile them.

    Writes ``lifecycle_report.json`` to ``out`` always, with the sha256 of every input. The
    canonical ``notices.parquet``, ``contracts.parquet``, ``terminations.parquet`` and
    ``settlements.json`` are deleted before the build starts, so a build that stops (or dies)
    leaves none to be read stale. They are written again only when every pool termination and every
    passed settlement is explained, and the bars did not change while the build read them
    (status 0). With ``check_clip`` the settlement intervals are applied to the bars with
    ``bars.clip`` first, which refuses one that would cut a relisted contract's trading.

    Bars whose lives are already split (``split_lives``) are read as one series per ticker; the
    tables are then written split the same way, so ``lifecycle`` and ``lives`` commute.
    """

    report: dict[str, Any] = {
        "status": None,
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "rule": {
            "gap_days": inputs.gap_days,
            "match_tolerance_hours": MATCH_TOLERANCE / _HOUR,
            "delisting_latency_minutes": POLICY.lifecycle.delisting_latency_minutes,
            "perpetual_delivery_placeholder_ms": POLICY.lifecycle.perpetual_delivery_placeholder_ms,
        },
        "inputs": {
            "bars_1h": _receipt(inputs.bars_1h),
            "notices": _receipt(inputs.notices),
            "adjudications": _receipt(inputs.adjudications),
            "exchange_info": [_receipt(path) for path in inputs.exchange_info],
            "archive_symbols": None
            if inputs.archive_symbols is None
            else _receipt(inputs.archive_symbols),
            "pool": _receipt(inputs.pool),
        },
        "errors": [],
    }
    out.mkdir(parents=True, exist_ok=True)
    for key in ("identity_reviews", "identity_review_approval"):
        value = getattr(inputs, key)
        if value is not None:
            report["inputs"][key] = _receipt(value)
    removed = [name for name in LIFECYCLE_OUTPUTS if (out / name).exists()]
    for name in removed:
        (out / name).unlink()
        log(f"removed {out / name}: no table outlives the build that replaces it")
    report["removed_stale_outputs"] = removed
    try:
        status, tables, settlements = _build_lifecycle(inputs, report, log, check_clip)
    except (ValueError, KeyError, TypeError, OSError, UnreviewedSymbolError) as error:
        status, tables, settlements = 3, {}, {}
        report["errors"].append(f"{type(error).__name__}: {error}")
        log(f"STOP: {type(error).__name__}: {error}")
    availability = report.pop("_notice_availability_body", None)
    unobserved = report.pop("_unobserved_trade_data_body", None)
    identity_body = report.pop("_contract_identity_body", None)
    if status == 0:
        for name in (
            "notices",
            "notice_availability",
            "identity_reviews",
            "identity_review_approval",
        ):
            held = report["inputs"].get(name)
            if held is not None and _sha256_file(Path(held["path"])) != held["sha256"]:
                status = 3
                report["errors"].append(
                    f"{name} changed while lifecycle read its availability proof"
                )
        for held in report["inputs"]["exchange_info"]:
            if _sha256_file(Path(held["path"])) != held["sha256"]:
                status = 3
                report["errors"].append("exchangeInfo metadata changed while lifecycle read it")
    if status == 0 and _sha256_file(inputs.bars_1h) != report["inputs"]["bars_1h"]["sha256"]:
        status = 3
        report["errors"].append(
            f"{inputs.bars_1h} changed while the lifecycle read it (another build rewrote it); "
            "run lifecycle again"
        )
        log(f"STOP: {report['errors'][-1]}")
    report["outputs"] = {}
    if status == 0:
        for name, frame in tables.items():
            report["outputs"][name] = _write_parquet(frame, out / name)
        report["outputs"]["settlements.json"] = _write_json(
            out / "settlements.json", settlements_json(settlements)
        )
        if availability is not None:
            report["outputs"]["notice_availability.json"] = _write_json(
                out / "notice_availability.json", availability
            )
        if unobserved is not None:
            report["outputs"]["unobserved_trade_data.json"] = _write_json(
                out / "unobserved_trade_data.json", unobserved
            )
        if identity_body is not None:
            report["outputs"]["contract_life_identity.json"] = _write_json(
                out / "contract_life_identity.json", identity_body
            )
        for name, receipt in report["outputs"].items():
            log(f"wrote {out / name}: {receipt}")
    report["status"] = status
    _write_json(out / "lifecycle_report.json", report)
    log(f"wrote {out / 'lifecycle_report.json'}; status {status}")
    return LifecycleResult(status=status, report=report)


def _build_lifecycle(
    inputs: LifecycleInputs,
    report: dict[str, Any],
    log: Callable[[str], None],
    check_clip: bool,
) -> tuple[int, dict[str, pd.DataFrame], dict[str, list[Interval]]]:
    """The build's body: the status, and the tables and settlements to write when it is 0."""

    bars = pd.read_parquet(
        inputs.bars_1h, columns=None if check_clip else ["open_time", "symbol", "volume"]
    )
    identity_bars = bars
    bars, split_bars = merge_lives(bars)
    if check_clip:
        validate_frame("bars_1h", bars)
    infos = [_read_json(path) for path in inputs.exchange_info]
    if not infos:
        raise ValueError("build_lifecycle needs at least one exchangeInfo copy")
    archive = [] if inputs.archive_symbols is None else _archive_symbols(inputs.archive_symbols)
    known = set(archive) | set(bars["symbol"].unique().tolist())
    for info in infos:
        known |= set(exchange_index(info))
    adjudications = load_adjudications(inputs.adjudications)
    parsed = validate_frame("notices", pd.read_parquet(inputs.notices))
    from .acquire.notice_availability import canonical_provenance, receipt_path, verify_effective

    availability = verify_effective(inputs.notices, parsed)
    report["inputs"]["notice_availability"] = (
        None if availability is None else _receipt(receipt_path(inputs.notices))
    )
    from .unobserved import apply_lifecycle_ends, canonical_receipt, load_review

    raw_root = (
        Path(availability["archive_root"]).parent
        if availability is not None
        else inputs.notices.parent.parent
    )
    unknown_review = load_review(raw_root)
    pool = _pool_symbols(inputs.pool)
    end = None if bars.empty else bars["open_time"].max() + _HOUR
    report["inputs"]["adjudications"]["entries"] = len(adjudications)
    if report["inputs"]["archive_symbols"] is not None:
        report["inputs"]["archive_symbols"]["symbols"] = len(archive)
    report["inputs"]["pool"]["symbols"] = len(pool)
    report["inputs"]["bars_1h"]["split_lives"] = split_bars
    report["horizon"] = _iso_text(end)
    status = 0

    screen = screen_notices(parsed, adjudications, symbols=known)
    dropped = screen.dropped
    report["notices"] = {
        "parsed": len(parsed),
        "acting": len(screen.notices),
        "adjudicated": sum(n.source == ADJUDICATION_SOURCE for n in screen.notices),
        "symbols": len({n.symbol for n in screen.notices}),
        "dropped": {
            str(k): int(v) for k, v in dropped["reason"].value_counts().sort_index().items()
        },
        "dropped_rows": [
            {
                "notice_id": row.notice_id,
                "symbol": row.symbol,
                "announced_at": _iso_text(row.announced_at),
                "settlement_at": _iso_text(row.settlement_at),
                "reason": row.reason,
                "title": row.title,
                "source": row.source,
                "url": row.url,
                "raw_sha256": row.raw_sha256,
            }
            for row in dropped.itertuples(index=False)
        ],
    }
    log(
        f"notices: {len(parsed)} parsed, {len(screen.notices)} act "
        f"({report['notices']['adjudicated']} adjudicated) over {report['notices']['symbols']} "
        f"symbols; set aside {report['notices']['dropped']}"
    )
    for row in dropped.itertuples(index=False):
        log(f"notice set aside: {row.notice_id} {row.symbol} ({row.reason}): {row.title}")

    terms = terminations(bars, infos[0], gap_days=inputs.gap_days)
    terms, unknown_sources = apply_lifecycle_ends(
        unknown_review, bars, canonical_notices(screen.notices), terms
    )
    report["unobserved_trade_data"] = (
        None
        if unknown_review is None
        else {"declaration": unknown_review["descriptor"], "source_cases": unknown_sources}
    )
    try:
        reconciled = reconcile(screen.notices, terms, pool, screen.remaining_adjudications)
    except UnreconciledTerminationError as error:
        reconciled = error.report
        status = 3
        report["errors"].append(str(error))
    table = reconciled.table
    in_pool = table[table["in_pool"]]
    report["terminations"] = {
        "total": len(terms),
        "by_reason": {
            str(k): int(v) for k, v in terms["reason"].value_counts().sort_index().items()
        },
    }
    report["reconciliation"] = {
        "pool": str(inputs.pool),
        "counts": {
            "terminations": len(table),
            "pool": len(in_pool),
            **{
                decision: int((in_pool["decision"] == decision).sum())
                for decision in ("notice", "adjudicated_notice", "no_notice", "not_a_termination")
            },
            "unmatched": len(reconciled.unmatched),
            "outside_pool": int((~table["in_pool"]).sum()),
        },
        "matched": [_term_record(row, notice=True) for row in reconciled.matched.itertuples()],
        "unmatched": [_term_record(row, nearest=True) for row in reconciled.unmatched.itertuples()],
        "no_notice": [_term_record(row) for row in reconciled.no_notice.itertuples()],
        "not_a_termination": [_term_record(row) for row in reconciled.dismissed.itertuples()],
        "outside_pool": [
            {**_term_record(row, notice=True), "decision": row.decision}
            for row in reconciled.outside_pool.itertuples()
        ],
    }
    counts = report["reconciliation"]["counts"]
    log(
        f"terminations: {len(terms)} ({report['terminations']['by_reason']}); "
        f"pool {counts['pool']}: "
        f"{counts['notice']} by notice, {counts['adjudicated_notice']} by adjudicated notice, "
        f"{counts['no_notice']} without notice, {counts['not_a_termination']} dismissed, "
        f"{counts['unmatched']} UNMATCHED; {counts['outside_pool']} outside the pool"
    )
    for record in report["reconciliation"]["unmatched"]:
        log(f"UNMATCHED {record['symbol']}: {json.dumps(record, sort_keys=True)}")

    reverse = notices_without_termination(
        (*screen.notices, *screen.nonterminations),
        terms,
        bars,
        adjudications=adjudications,
        postponements=screen.postponements,
        symbols=pool,
        gap_days=inputs.gap_days,
    )
    report["notices_without_termination"] = [
        {
            "notice_id": row.notice_id,
            "symbol": row.symbol,
            "announced_at": _iso_text(row.announced_at),
            "settlement_at": _iso_text(row.settlement_at),
            "explanation": row.explanation,
            "detail": row.detail,
        }
        for row in reverse.itertuples(index=False)
    ]
    unexplained = reverse[reverse["explanation"] == "unexplained"]
    for row in reverse.itertuples(index=False):
        tag = "UNEXPLAINED" if row.explanation == "unexplained" else row.explanation
        log(
            f"settled without termination: {row.notice_id} {row.symbol} at {row.settlement_at}: "
            f"{tag} ({row.detail})"
        )
    if not unexplained.empty:
        status = 3
        report["errors"].append(
            f"{len(unexplained)} notice(s) settled while the contract kept trading, unexplained: "
            + ", ".join(f"{r.notice_id} {r.symbol}" for r in unexplained.itertuples(index=False))
        )
    if status != 0:
        return 3, {}, {}

    try:
        intervals = settlement_intervals(terms, screen.notices, screen.remaining_adjudications)
    except ValueError as error:
        report["errors"].append(f"settlement intervals: {error}")
        log(f"STOP settlement intervals: {error}")
        return 3, {}, {}
    report["relistings"] = [
        {
            "symbol": row.symbol,
            "settled_at": _iso_text(
                row.settlement_at if row.decision in _MATCHED else row.terminated_at
            ),
            "resumed_at": _iso_text(row.resumed_at),
            "notice_id": row.notice_id or None,
        }
        for row in table.itertuples(index=False)
        if not pd.isna(row.resumed_at) and row.decision != "not_a_termination"
    ]
    report["settlements"] = {
        "symbols": len(intervals),
        "intervals": sum(len(spans) for spans in intervals.values()),
    }
    if check_clip:
        report["clip_check"] = _clip_check(bars, intervals)
        if report["clip_check"].get("error"):
            report["errors"].append(f"clip: {report['clip_check']['error']}")
            return 3, {}, {}
        log(
            f"clip check: {report['clip_check']['bars_dropped']} bars, "
            f"{report['clip_check']['traded_bars_dropped']} traded, would be cut"
        )

    classification_versions = []
    try:
        from .life_identity import load_reviews

        identity_reviews = load_reviews(
            inputs.identity_reviews,
            inputs.identity_review_approval,
            bars=identity_bars,
            settlements=intervals,
            metadata_paths=inputs.exchange_info,
            canonical=split_bars,
        )
        contracts = contracts_frame(
            bars,
            infos,
            lives=classification_lives(intervals),
            identity_reviews=identity_reviews,
            on_classified=classification_versions.append,
        )
        if identity_reviews is not None:
            identity_body = identity_reviews.receipt()
            report["_contract_identity_body"] = identity_body
            report["contract_identity"] = {
                key: identity_body[key]
                for key in ("classification", "fresh_holdout_eligible", "review", "approval")
            }
    except UnreviewedSymbolError as error:
        report["errors"].append(f"contracts: {error}")
        log(f"STOP contracts: {error}")
        return 3, {}, {}
    report["contracts"] = {
        "symbols": len(contracts),
        "eligible": int(contracts["eligible"].sum()),
        "archive_only": contracts.loc[contracts["archive_only"], "symbol"].tolist(),
        "ineligible": {
            row.symbol: row.reasons
            for row in contracts[~contracts["eligible"]].itertuples(index=False)
        },
        "classification_versions": classification_versions,
    }
    log(
        f"contracts: {len(contracts)} lives, {report['contracts']['eligible']} eligible, "
        f"{len(report['contracts']['archive_only'])} archive-only (all reviewed)"
    )

    tables = {
        "notices": canonical_notices(screen.notices),
        "contracts": contracts,
        "terminations": no_notice_terminations(
            terms, screen.notices, screen.remaining_adjudications
        ),
    }
    settlements: dict[str, list[Interval]] = dict(intervals)
    if split_bars:  # the bars hold life names: write the tables split the same way
        split = split_lives(tables, intervals, bars=bars)
        tables, settlements = dict(split.frames), split.settlements
        log(f"the bars hold split lives: tables written split ({_lives_text(split.lives)})")
    report["_notice_availability_body"] = canonical_provenance(
        availability, tables["notices"], settlements=settlements
    )
    projection = {}
    report["_unobserved_trade_data_body"] = canonical_receipt(
        unknown_review,
        bars,
        tables["notices"],
        settlements,
        bootstrap_projection=check_clip and not split_bars,
        projection_report=projection,
    )
    if unknown_review is not None:
        report["unobserved_trade_data"]["bar_life_projection"] = projection
    return 0, {f"{name}.parquet": frame for name, frame in tables.items()}, settlements


def lifecycle_command(
    *,
    raw: Path,
    canonical: Path,
    notices: Path,
    adjudications: Path,
    exchange_info: Sequence[Path] | None,
    fetch_fresh_exchange_info: bool,
    archive_symbols: Path | None,
    fetch_fresh_archive_symbols: bool,
    pool: Path,
    check_clip: bool,
    log: Callable[[str], None],
    identity_reviews: Path | None = None,
    identity_review_approval: Path | None = None,
) -> int:
    """The ``top40v9_build.py lifecycle`` command: resolve (or fetch) the inputs, then
    ``build_lifecycle``. Returns 0, 3 (adjudicate, or fix the input, and rerun) or 2 (an input is
    missing, or the proxy is unavailable).

    Everything is read from ``raw``: by default every exchangeInfo copy stored under
    ``raw/exchange_info`` (newest first; adopt older ones with ``adopt_snapshot``) and the newest
    archive listing there. Nothing depends on the host's other worktrees."""

    snapshots = raw / "exchange_info"
    try:
        if fetch_fresh_exchange_info:
            log(f"fetched {fetch_exchange_info(snapshots)}")
        if fetch_fresh_archive_symbols:
            log(f"listed {fetch_archive_symbols(snapshots)}")
    except ProxyUnavailableError as error:
        log(f"not built: the proxy is unavailable: {error}")
        return 2
    copies = (
        tuple(Path(path) for path in exchange_info)
        if exchange_info
        else stored_snapshots(snapshots, "exchange_info")
    )
    listing = archive_symbols or newest_snapshot(snapshots, "archive_symbols")
    bars = canonical / "bars_1h.parquet"
    missing = [str(path) for path in (bars, notices, adjudications, pool) if not path.is_file()]
    missing += [str(path) for path in copies if not path.is_file()]
    if not copies:
        missing.append(
            f"an exchangeInfo copy (store one with --fetch-exchange-info under {snapshots})"
        )
    if listing is None or not Path(listing).is_file():
        missing.append(f"the archive symbol listing (--fetch-archive-symbols, under {snapshots})")
    if missing:
        log(f"not built: missing {'; '.join(missing)}")
        return 2
    inputs = LifecycleInputs(
        bars_1h=bars,
        notices=notices,
        adjudications=adjudications,
        exchange_info=copies,
        archive_symbols=Path(listing),
        pool=pool,
        identity_reviews=identity_reviews,
        identity_review_approval=identity_review_approval,
    )
    log(
        f"lifecycle: bars {bars}, notices {notices}, adjudications {adjudications}, exchangeInfo "
        f"{', '.join(map(str, copies))}, archive listing {listing}, pool {pool}"
    )
    try:
        return build_lifecycle(inputs, canonical, log=log, check_clip=check_clip).status
    except ValueError as error:  # AdjudicationError, NoticeError and DatasetError included
        log(f"STOP: {type(error).__name__}: {error}")
        return 3


@dataclasses.dataclass(frozen=True)
class LivesResult:
    status: int  # 0: split (or nothing left to split); 2: no settlements; 3: inconsistent tables
    report: dict[str, Any]


LIVES_LOG = "lives_log.jsonl"


def build_lives(canonical: Path, *, log: Callable[[str], None]) -> LivesResult:
    """Name every life of each relisted ticker in every canonical table that exists under
    ``canonical`` (``split_lives``; rulings R-RELISTED-LIVES, R-LIFE-NAMES), in place.

    The lives come from ``settlements.json``. A table is rewritten (atomically, validated) only if
    something in it changes, so a second run writes nothing but its records; a table that does not
    exist yet is skipped and listed. Funding rows inside a settled->resumed gap (R-LIVES-GAP) or
    after a final settlement (R-FUNDING-AFTER-FINAL) are dropped and counted per ticker.
    ``settlements.json`` takes its
    ``life_settlements`` form.

    Order (R-BUILD-ORDER): bars (raw) -> lifecycle (writes settlements) -> bars (clipped, via
    ``plain_settlements``) -> lifecycle (re-run on the clipped bars) -> funding -> lives ->
    universe -> events_1m -> OI -> lives (again) -> snapshot. Re-run it after any rebuild of these
    tables.

    Every run, whatever its outcome, writes ``lives_report.json`` (that run) and appends the same
    record to ``lives_log.jsonl``, which is never rewritten. The record holds every table's sha256
    before and after, the rows renamed and dropped, and the tables skipped. Its ``bars_chain`` ties
    the bars this run left to the clipped bars the bars build recorded (``_bars_chain``), so the
    snapshot build can check raw -> clipped -> split from the latest record alone. Its
    ``funding_chain`` is the funding chain's first link (``_funding_chain``): the funding build's
    recorded output, and whether this run read exactly that file.
    """

    report: dict[str, Any] = {
        "status": None,
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "canonical": str(canonical),
        "naming": "R-LIFE-NAMES",
        "lives": {},
        "tables": {},
        "changed": [],
        "skipped": [],
        "bars_chain": None,
        "funding_chain": None,
        "errors": [],
    }
    if not canonical.is_dir():
        log(f"not split: no canonical directory {canonical}")
        report["errors"].append(f"no {canonical}")
        report["status"] = 2
        return LivesResult(status=2, report=report)
    _recover_lives_record(canonical)
    try:
        report["status"] = _build_lives(canonical, report, log)
    # DatasetError included: a table contradicts the lives. TypeError and OSError (a full disk)
    # are caught too, so a run that fails after rewriting a table still leaves its record.
    except (ValueError, KeyError, TypeError, OSError) as error:
        report["status"] = 3
        report["errors"].append(f"{type(error).__name__}: {error}")
        log(f"STOP: {type(error).__name__}: {error}")
    _write_json(canonical / "lives_report.json", report)
    _append_jsonl(canonical / LIVES_LOG, report)
    log(
        f"wrote {canonical / 'lives_report.json'} and appended to {canonical / LIVES_LOG}; "
        f"status {report['status']}; changed {report['changed'] or 'nothing'}"
    )
    return LivesResult(status=report["status"], report=report)


def _build_lives(canonical: Path, report: dict[str, Any], log: Callable[[str], None]) -> int:
    path = canonical / "settlements.json"
    if not path.is_file():
        log(f"not split: no {path}; run lifecycle first")
        report["errors"].append(f"no {path}")
        return 2
    settlements = read_settlements(path)
    lives = lives_of(settlements)
    report["lives"] = {
        ticker: [
            {
                "name": life.name,
                "start": _iso_text(life.start),
                "end": _iso_text(life.end),
                "settled_at": _iso_text(life.settled_at),
            }
            for life in ticker_lives
        ]
        for ticker, ticker_lives in lives.items()
    }
    log(f"later lives: {_lives_text(lives) or 'none'}")
    present = [name for name in LIFE_TABLES if (canonical / f"{name}.parquet").is_file()]
    report["skipped"] = [name for name in LIFE_TABLES if name not in present]
    if report["skipped"]:
        log(f"skipped (not built yet): {', '.join(report['skipped'])}")
    if "contracts" in present and "bars_1h" not in present:
        log("not split: contracts need bars_1h to place every life")
        report["errors"].append("contracts without bars_1h")
        return 2

    bars: pd.DataFrame | None = None  # the split bars' symbol, open_time and volume
    for name in present:
        file = canonical / f"{name}.parquet"
        before = _sha256_file(file)
        frame = pd.read_parquet(file)
        if name == "contracts":
            split = split_lives({name: frame}, settlements, bars=bars)
        else:
            split = split_lives({name: frame}, settlements)
        new = split.frames[name]
        if name == "bars_1h":
            bars = new[["symbol", "open_time", "volume"]]
        changed = new is not frame and not new.equals(frame)
        entry: dict[str, Any] = {
            "rows_before": len(frame),
            "rows_after": len(new),
            "renamed": int(split.renamed[name]),
            "dropped": dict(sorted(split.dropped[name].items())),
            "dropped_after_final": dict(sorted(split.dropped_after_final[name].items())),
            "changed": changed,
            "sha256_before": before,
            "sha256_after": before,
        }
        if changed:
            entry["sha256_after"] = _write_parquet(new, file)["sha256"]
            report["changed"].append(name)
            log(
                f"{name}: {entry['renamed']} rows renamed, {sum(entry['dropped'].values())} rows "
                f"dropped {entry['dropped'] or ''} (after a final settlement: "
                f"{sum(entry['dropped_after_final'].values())}); wrote {file}"
            )
        else:
            log(f"{name}: nothing to change")
        report["tables"][name] = entry
        del frame, split
        if name == "bars_1h":
            chain = report["bars_chain"] = _bars_chain(
                canonical, new, before, entry["sha256_after"]
            )
            if chain["merged_is_clipped"]:
                log(f"bars chain: the split bars, merged back, are the clipped {chain['clipped']}")
            else:
                log(
                    f"WARNING bars chain: the split bars, merged back ({chain['merged']}), are not "
                    f"the clipped bars bars_report.json records ({chain['clipped']})"
                )
        if name == "funding":
            report["funding_chain"] = _funding_chain(canonical, before)
        del new
    before = _sha256_file(path)
    target = life_settlements(settlements)
    changed = target != settlements
    if changed:
        _write_json(path, settlements_json(target))
        report["changed"].append("settlements.json")
        log(f"settlements.json: {len(target)} entries; wrote {path}")
    report["tables"]["settlements.json"] = {
        "entries": len(target),
        "changed": changed,
        "sha256_before": before,
        "sha256_after": _sha256_file(path),
    }
    return 0


def _bars_chain(canonical: Path, bars: pd.DataFrame, before: str, after: str) -> dict[str, Any]:
    """The bars' provenance, raw -> clipped -> split.

    ``clipped`` is the sha256 of the clipped bars that ``bars_report.json`` records (the bars
    build's receipt of raw -> clipped). ``before`` and ``after`` are the bars this run read and
    left. ``merged`` is the sha256 of ``bars`` (the bars left) with every life read as its ticker
    again, written as the bars build writes (zstd, no index). ``merged_is_clipped`` therefore shows
    that the split bars are the clipped bars renamed, byte for byte, whatever runs came between.
    """

    clipped = None
    report_path = canonical / "bars_report.json"
    if report_path.is_file():
        receipt = _read_json(report_path)
        for key in ("outputs", "bars_1h.parquet", "sha256"):
            receipt = receipt.get(key) if isinstance(receipt, Mapping) else None
        clipped = receipt if isinstance(receipt, str) else None
    merged, _ = merge_lives(bars)
    buffer = io.BytesIO()
    merged.to_parquet(buffer, compression="zstd", index=False)
    digest = hashlib.sha256(buffer.getbuffer()).hexdigest()
    return {
        "clipped": clipped,
        "before": before,
        "after": after,
        "clipped_is_input": clipped is not None and clipped == before,
        "merged": digest,
        "merged_is_clipped": clipped is not None and digest == clipped,
    }


def _funding_chain(canonical: Path, before: str) -> dict[str, Any]:
    """The funding table's first link. ``reported`` is the sha256 of the ``funding.parquet`` that
    ``funding_report.json`` records (the funding build's receipt); ``before`` is the file this run
    read.

    ``reported_is_input`` holds on the first ``lives`` run after a funding build. Later runs read
    the file an earlier run left, which the log links by ``sha256_before`` = ``sha256_after``.
    Unlike the bars, funding cannot be merged back to the build's bytes: ``lives`` drops gap rows.
    """

    reported = None
    report_path = canonical / "funding_report.json"
    if report_path.is_file():
        receipt = _read_json(report_path)
        for key in ("outputs", "funding.parquet", "sha256"):
            receipt = receipt.get(key) if isinstance(receipt, Mapping) else None
        reported = receipt if isinstance(receipt, str) else None
    return {
        "reported": reported,
        "before": before,
        "reported_is_input": reported is not None and reported == before,
    }


def _recover_lives_record(canonical: Path) -> None:
    """Start ``lives_log.jsonl`` with the report of a run made before the log existed, so its
    record (the bars it split, among others) is not lost when this run replaces the report."""

    if (canonical / LIVES_LOG).exists() or not (canonical / "lives_report.json").is_file():
        return
    try:
        earlier = _read_json(canonical / "lives_report.json")
    except ValueError:
        return
    if isinstance(earlier, Mapping):
        _append_jsonl(canonical / LIVES_LOG, {"recovered_from": "lives_report.json", **earlier})


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def lives_command(canonical: Path, *, log: Callable[[str], None]) -> int:
    """The ``top40v9_build.py lives`` command: ``build_lives``. Returns 0, 2 (no settlements, or
    contracts without bars) or 3 (a table contradicts the lives)."""

    return build_lives(canonical, log=log).status


# --- helpers -------------------------------------------------------------------------------------


def _clip_check(
    bars: pd.DataFrame, intervals: Mapping[str, Sequence[tuple[pd.Timestamp, pd.Timestamp | None]]]
) -> dict[str, Any]:
    dead = pd.DataFrame(
        {
            "symbol": pd.Series([], dtype="str"),
            "first_dead_hour": pd.Series([], dtype=TIMESTAMP),
        }
    )
    try:
        _, clipped = clip(bars, {symbol: list(spans) for symbol, spans in intervals.items()}, dead)
    except ValueError as error:
        return {"error": str(error)}
    return {
        "bars_dropped": int(clipped["bars_dropped"].sum()),
        "traded_bars_dropped": int(clipped["traded_bars_dropped"].sum()),
        "traded_by_symbol": {
            str(row.symbol): int(row.traded_bars_dropped)
            for row in clipped.itertuples(index=False)
            if row.traded_bars_dropped
        },
    }


def _term_record(row: Any, *, notice: bool = False, nearest: bool = False) -> dict[str, Any]:
    record: dict[str, Any] = {
        "symbol": row.symbol,
        "last_real_bar": _iso_text(row.last_real_bar),
        "terminated_at": _iso_text(row.terminated_at),
        "reason": row.reason,
    }
    if not pd.isna(row.resumed_at):
        record["resumed_at"] = _iso_text(row.resumed_at)
    if notice and row.notice_id:
        record["notice_id"] = row.notice_id
        record["settlement_at"] = _iso_text(row.settlement_at)
        record["offset_hours"] = (row.settlement_at - row.terminated_at) / _HOUR
    if nearest:
        record["nearest_notice"] = (
            {
                "notice_id": row.nearest_notice_id,
                "settlement_at": _iso_text(row.nearest_settlement_at),
            }
            if row.nearest_notice_id
            else None
        )
    return record


def _archive_symbols(path: Path) -> list[str]:
    payload = _read_json(path)
    symbols = payload.get("symbols") if isinstance(payload, Mapping) else None
    if not isinstance(symbols, list) or not all(isinstance(symbol, str) for symbol in symbols):
        raise ValueError(f"{path} holds no 'symbols' list: not an archive symbol listing")
    return symbols


def _pool_symbols(path: Path) -> frozenset[str]:
    payload = _read_json(path)
    symbols = payload.get("symbols") if isinstance(payload, Mapping) else payload
    if not isinstance(symbols, list) or not all(isinstance(symbol, str) for symbol in symbols):
        raise ValueError(f"{path} holds no list of symbols")
    return frozenset(symbols)


def _instant(value: object, name: str) -> pd.Timestamp:
    if not isinstance(value, pd.Timestamp) or value is pd.NaT or value.tzinfo is None:
        raise ValueError(f"{name} must be a tz-aware UTC pandas Timestamp, got {value!r}")
    return value.tz_convert("UTC").as_unit("us")


def _us(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        raise ValueError(f"{value!r} is naive; times are UTC")
    return stamp.tz_convert("UTC").as_unit("us")


def _iso_text(value: object) -> str | None:
    return None if value is None or pd.isna(value) else pd.Timestamp(value).isoformat()


def _canonical_json(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _receipt(path: Path) -> dict[str, Any]:
    path = Path(path)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": _sha256_file(path)}


def _write_bytes(path: Path, body: bytes) -> None:
    temporary = path.with_name(f".{path.name}.part")
    with temporary.open("wb") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _write_parquet(frame: pd.DataFrame, path: Path) -> dict[str, Any]:
    temporary = path.with_name(f".{path.name}.part")
    frame.to_parquet(temporary, compression="zstd", index=False)
    os.replace(temporary, path)
    return {"rows": len(frame), "bytes": path.stat().st_size, "sha256": _sha256_file(path)}


def _write_json(path: Path, payload: Any) -> dict[str, Any]:
    body = (json.dumps(payload, indent=2, sort_keys=False, allow_nan=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_bytes(path, body)
    return {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
