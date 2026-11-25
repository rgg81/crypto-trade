"""Top-40 V9 raw archive store: data.binance.vision acquisition and zip readers (spec §5).

Layout under ``root`` (``data/top40v9/raw``)::

    <kind>/<SYMBOL>/<file>.zip            the archive, byte-identical to Binance's
    <kind>/<SYMBOL>/<file>.zip.CHECKSUM   Binance's SHA-256 sidecar for it
    <kind>/index.jsonl                    append-only outcome log, one JSON record per outcome

An archive is kept only once its SHA-256 equals its sidecar. Payloads and sidecars become durable
before outcome records enter ``index.jsonl``. Bounded groups share an index fsync; callers are
acknowledged only after that sync. The latest record for a key decides its status, so an interrupted
run can reverify any unindexed files and resume:

- ``ok``: the archive (at its recorded size) and its sidecar are on disk; never fetched again;
- ``absent``: Binance holds neither the sidecar nor the archive (404 for both); not retried unless
  the caller passes ``recheck_absent=True``, as one must for a period that may not be published
  yet;
- ``failed``: a checksum mismatch or a transient error outlived every retry, or Binance holds only
  one of the two objects (a zip without its sidecar is never kept); the next run retries;
- ``missing``: never attempted, or recorded ``ok`` but the archive has gone or changed size, or its
  sidecar has gone.

The crawler is polite: at most ``MAX_CONCURRENCY`` requests in flight, a descriptive User-Agent,
exponential backoff with jitter on throttling and 5xx answers (``Retry-After`` honoured, capped),
and a pause shared by every worker when the host throttles any one of them. A kind has one writer
at a time: a second process fetching or adopting the same kind gets ``StoreBusyError``. A writer
that takes a kind's lock first deletes the ``.*.part`` files that a killed writer left behind
(SIGTERM's default action skips ``finally``); while a writer holds the lock, nobody else touches
its partials.

Periods are never guessed: ``enumerate_keys`` asks the S3 listing which archives exist for each
symbol, and those are what get fetched. The listing's sidecars are read too, so the summary names
zips listed without a sidecar (``unverifiable``) and sidecars listed without a zip.

The readers return canonical frames that ``datasets.validate_frame`` accepts: ``read_kline_zip``
the ``bars_1h`` columns, ``read_funding_zip`` the ``funding`` columns. ``read_metrics_zip`` returns
the raw 5-minute open-interest rows that the OI builder buckets by hour. Epochs are milliseconds or
microseconds by magnitude, and a missing open-interest value (a blank, or Binance's ``0E-8``
placeholder) is NaN, never 0.
"""

from __future__ import annotations

import contextlib
import csv
import dataclasses
import datetime as dt
import fcntl
import hashlib
import io
import json
import math
import os
import random
import re
import stat
import threading
import time
import uuid
import zipfile
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import quote
from xml.etree import ElementTree

import httpx
import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import datasets
from crypto_trade.tournament.v9.sdk.identifiers import validate_token

ARCHIVE_BASE = "https://data.binance.vision"
# The S3 bucket behind ARCHIVE_BASE; it answers ListObjects requests, the public site does not.
LISTING_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
USER_AGENT = "crypto-trade-top40v9/1.0 (research; contact roberto)"
MAX_CONCURRENCY = 12  # politeness ceiling for data.binance.vision (global constraints)
MAX_ADOPT_WORKERS = 2
MAX_ADOPT_IO_WORKERS = 12
MAX_ADOPT_BATCH = 256
MAX_ADOPT_BATCH_BYTES = 64 * 1024 * 1024
MAX_ADOPT_ARCHIVE_BYTES = 64 * 1024 * 1024
KINDS = (
    "klines_1h_monthly",
    "klines_1h_daily",
    "klines_1m_daily",
    "funding_monthly",
    "metrics_daily",
    "mark_1h_monthly",
)
STATUSES = ("ok", "absent", "failed", "missing")


@dataclasses.dataclass(frozen=True)
class _Kind:
    directory: str  # the S3 directory of one symbol's archives; "{s}" is the symbol
    stem: str  # the file name without ".zip"; "{s}" is the symbol, "{p}" the period
    daily: bool  # periods are YYYY-MM-DD, else YYYY-MM
    content: str  # what the archive holds: "trade" or "mark" klines, "funding", "metrics"


_KINDS: dict[str, _Kind] = {
    "klines_1h_monthly": _Kind(
        directory="data/futures/um/monthly/klines/{s}/1h/",
        stem="{s}-1h-{p}",
        daily=False,
        content="trade",
    ),
    "klines_1h_daily": _Kind(
        directory="data/futures/um/daily/klines/{s}/1h/",
        stem="{s}-1h-{p}",
        daily=True,
        content="trade",
    ),
    "klines_1m_daily": _Kind(
        directory="data/futures/um/daily/klines/{s}/1m/",
        stem="{s}-1m-{p}",
        daily=True,
        content="trade",
    ),
    "funding_monthly": _Kind(
        directory="data/futures/um/monthly/fundingRate/{s}/",
        stem="{s}-fundingRate-{p}",
        daily=False,
        content="funding",
    ),
    "metrics_daily": _Kind(
        directory="data/futures/um/daily/metrics/{s}/",
        stem="{s}-metrics-{p}",
        daily=True,
        content="metrics",
    ),
    "mark_1h_monthly": _Kind(
        directory="data/futures/um/monthly/markPriceKlines/{s}/1h/",
        stem="{s}-1h-{p}",
        daily=False,
        content="mark",
    ),
}

_MONTH = re.compile(r"\d{4}-\d{2}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _kind(kind: str) -> _Kind:
    spec = _KINDS.get(kind)
    if spec is None:
        raise ValueError(f"unknown archive kind {kind!r}; known: {', '.join(KINDS)}")
    return spec


def _check_symbol(symbol: object) -> str:
    return validate_token(symbol)


def _check_period(period: object, *, daily: bool) -> str:
    pattern, form, unit = (_DAY, "%Y-%m-%d", "day") if daily else (_MONTH, "%Y-%m", "month")
    if not isinstance(period, str) or pattern.fullmatch(period) is None:
        raise ValueError(f"period {period!r} is not {'YYYY-MM-DD' if daily else 'YYYY-MM'}")
    try:
        dt.datetime.strptime(period, form)
    except ValueError as error:
        raise ValueError(f"period {period!r} is not a calendar {unit}") from error
    return period


@dataclasses.dataclass(frozen=True, order=True)
class ArchiveKey:
    """One Binance archive; ``period`` is ``YYYY-MM`` (monthly kinds) or ``YYYY-MM-DD`` (daily)."""

    kind: str
    symbol: str
    period: str

    def __post_init__(self) -> None:
        spec = _kind(self.kind)
        _check_symbol(self.symbol)
        _check_period(self.period, daily=spec.daily)

    @property
    def filename(self) -> str:
        return _KINDS[self.kind].stem.format(s=self.symbol, p=self.period) + ".zip"

    @property
    def object_key(self) -> str:
        """The archive's S3 object key, relative to the bucket root."""

        return _KINDS[self.kind].directory.format(s=self.symbol) + self.filename

    def __str__(self) -> str:
        return f"{self.kind}/{self.symbol}/{self.period}"

    @classmethod
    def parse(cls, text: str) -> ArchiveKey:
        """The inverse of ``str(key)``."""

        parts = str(text).split("/")
        if len(parts) != 3:
            raise ValueError(f"not an archive key: {text!r}")
        return cls(*parts)


def archive_url(key: ArchiveKey) -> str:
    return f"{ARCHIVE_BASE}/{quote(key.object_key, safe='/')}"


def checksum_url(key: ArchiveKey) -> str:
    return archive_url(key) + ".CHECKSUM"


def archive_prefix(kind: str, symbol: str) -> str:
    """The S3 prefix that holds every ``kind`` archive of ``symbol``."""

    return _kind(kind).directory.format(s=_check_symbol(symbol))


def symbols_prefix(kind: str) -> str:
    """The S3 prefix whose sub-directories are the symbols that have ``kind`` archives."""

    return _kind(kind).directory.split("{s}", 1)[0]


def period_bounds(kind: str, start: str, end: str) -> tuple[str, str]:
    """``[start, end]``, both inclusive, as ``kind`` periods; a month bound on a daily kind widens
    to the month's first or last day, and a day bound on a monthly kind narrows to its month."""

    daily = _kind(kind).daily
    low, high = _bound(start, "start"), _bound(end, "end")
    if daily:
        first = low if len(low) == 10 else f"{low}-01"
        last = high if len(high) == 10 else _last_day(high)
    else:
        first, last = low[:7], high[:7]
    if first > last:
        raise ValueError(f"empty period range for {kind}: {start} .. {end}")
    return first, last


def _bound(value: str, name: str) -> str:
    text = str(value).strip()
    if _DAY.fullmatch(text):
        return _check_period(text, daily=True)
    if _MONTH.fullmatch(text):
        return _check_period(text, daily=False)
    raise ValueError(f"{name} {value!r} is neither YYYY-MM nor YYYY-MM-DD")


def _last_day(month: str) -> str:
    return (_period_end(month) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")


def _period_start(period: str) -> pd.Timestamp:
    return pd.Timestamp(period if len(period) == 10 else f"{period}-01", tz="UTC").as_unit("us")


def _period_end(period: str) -> pd.Timestamp:
    """The exclusive end of ``period`` (the next day or the next month's first day)."""

    start = _period_start(period)
    step = pd.Timedelta(days=1) if len(period) == 10 else pd.offsets.MonthBegin(1)
    return (start + step).as_unit("us")


# --- HTTP -------------------------------------------------------------------------------------


class StoreBusyError(RuntimeError):
    """Another process (or thread) is already writing this kind of the store."""


class _TransientError(Exception):
    """A failure worth retrying: throttling, a 5xx, a timeout or a dropped connection."""

    def __init__(
        self, message: str, *, retry_after: float | None = None, throttled: bool = False
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.throttled = throttled


class _MismatchError(Exception):
    """The archive disagrees with its sidecar, or the sidecar is unreadable; worth retrying."""


class _PermanentError(Exception):
    """An answer that retrying will not change, such as an unexpected 4xx."""


_THROTTLED = frozenset({403, 418, 429, 503})  # statuses that slow every worker down
_RETRYABLE = _THROTTLED | {408, 425}  # plus every other 5xx
_LISTING_RETRIES = 5
_LISTING_BACKOFF_SECONDS = 1.0
_MAX_WAIT_SECONDS = 300.0


def default_client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(60.0, connect=20.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


def _get(
    client: httpx.Client,
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    method: str = "GET",
) -> httpx.Response:
    """GET (or HEAD) ``url``: a 200 or a 404 is returned; a retryable failure raises
    ``_TransientError``, any other answer ``_PermanentError``."""

    try:
        response = client.request(method, url, params=params, headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError as error:
        raise _TransientError(f"{type(error).__name__}: {error}") from error
    status = response.status_code
    if status in (200, 404):
        return response
    if status in _RETRYABLE or status >= 500:
        raise _TransientError(
            f"HTTP {status}",
            retry_after=_retry_after(response),
            throttled=status in _THROTTLED,
        )
    raise _PermanentError(f"HTTP {status}")


def _retry_after(response: httpx.Response) -> float | None:
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:  # absent, or an HTTP date
        return None
    return min(seconds, _MAX_WAIT_SECONDS) if math.isfinite(seconds) and seconds >= 0 else None


class _ThreadClients:
    """One HTTP client per worker thread, all closed together."""

    def __init__(self, factory: Callable[[], httpx.Client]) -> None:
        self._factory = factory
        self._local = threading.local()
        self._clients: list[httpx.Client] = []
        self._lock = threading.Lock()

    def get(self) -> httpx.Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._factory()
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    def close(self) -> None:
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            client.close()


# --- S3 listings ------------------------------------------------------------------------------


def _get_listing(client: httpx.Client, prefix: str, params: Mapping[str, str]) -> bytes:
    last = ""
    for attempt in range(_LISTING_RETRIES + 1):
        try:
            response = _get(client, LISTING_URL, params=params)
        except _TransientError as error:
            last = str(error)
            if attempt < _LISTING_RETRIES:
                wait = error.retry_after
                if wait is None:
                    wait = min(_MAX_WAIT_SECONDS, _LISTING_BACKOFF_SECONDS * 2**attempt)
                time.sleep(wait)
            continue
        except _PermanentError as error:
            raise ValueError(f"the archive listing refused {prefix}: {error}") from error
        if response.status_code == 404:
            raise ValueError(f"the archive listing answered 404 for {prefix}")
        return response.content
    raise ValueError(
        f"the archive listing for {prefix} failed {_LISTING_RETRIES + 1} times: {last}"
    )


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_list_s3: the listing URL is
# LISTING_URL, every page is fetched politely with retries and the V9 User-Agent, and a page without
# NextMarker continues from its greatest name, refusing a marker that does not advance).
def _list_s3(
    client: httpx.Client, prefix: str, *, delimiter: str | None
) -> tuple[list[str], list[str]]:
    keys: list[str] = []
    prefixes: list[str] = []
    marker = ""
    while True:
        params = {"prefix": prefix}
        if delimiter is not None:
            params["delimiter"] = delimiter
        if marker:
            params["marker"] = marker
        try:
            root = ElementTree.fromstring(_get_listing(client, prefix, params))
        except ElementTree.ParseError as exc:
            raise ValueError(f"invalid Binance archive listing for {prefix}") from exc
        page_keys = [(node.findtext("{*}Key") or "") for node in root.findall(".//{*}Contents")]
        page_prefixes = [
            (node.findtext("{*}Prefix") or "") for node in root.findall(".//{*}CommonPrefixes")
        ]
        keys.extend(value for value in page_keys if value)
        prefixes.extend(value for value in page_prefixes if value)
        truncated = (root.findtext("{*}IsTruncated") or "false").lower() == "true"
        if not truncated:
            break
        names = [value for value in page_keys + page_prefixes if value]
        next_marker = root.findtext("{*}NextMarker") or (max(names) if names else "")
        if not next_marker or next_marker <= marker:
            raise ValueError(f"truncated Binance listing lacks a continuation marker: {prefix}")
        marker = next_marker
    return sorted(set(keys)), sorted(set(prefixes))


def list_archive_symbols(prefix: str, *, client: httpx.Client) -> list[str]:
    """The symbols (sub-directories) below the S3 ``prefix``, e.g. ``symbols_prefix(kind)``."""

    if not prefix.endswith("/"):
        raise ValueError(f"a listing prefix ends with '/': {prefix!r}")
    _, prefixes = _list_s3(client, prefix, delimiter="/")
    names = {
        value[len(prefix) :].split("/", 1)[0] for value in prefixes if value.startswith(prefix)
    }
    names.discard("")
    return sorted(names)


def _filename_pattern(kind: str, symbol: str) -> re.Pattern[str]:
    """An archive's file name, with or without the ``.CHECKSUM`` suffix (group 2)."""

    spec = _kind(kind)
    head, tail = spec.stem.split("{p}")
    period = r"(\d{4}-\d{2}-\d{2})" if spec.daily else r"(\d{4}-\d{2})"
    return re.compile(
        re.escape(head.format(s=symbol)) + period + re.escape(tail) + r"\.zip(\.CHECKSUM)?"
    )


def _listed_periods(kind: str, symbol: str, *, client: httpx.Client) -> tuple[list[str], list[str]]:
    """The periods whose ``kind`` zip, and those whose sidecar, the S3 listing holds for
    ``symbol``, each sorted."""

    prefix = archive_prefix(kind, symbol)
    keys, _ = _list_s3(client, prefix, delimiter=None)
    pattern = _filename_pattern(kind, symbol)
    daily = _kind(kind).daily
    zips: set[str] = set()
    sidecars: set[str] = set()
    for key in keys:
        match = pattern.fullmatch(key[len(prefix) :]) if key.startswith(prefix) else None
        if match is None:
            continue
        with contextlib.suppress(ValueError):  # not a calendar period: not an archive we know
            period = _check_period(match.group(1), daily=daily)
            (sidecars if match.group(2) else zips).add(period)
    return sorted(zips), sorted(sidecars)


def list_archive_periods(kind: str, symbol: str, *, client: httpx.Client) -> list[str]:
    """Every period for which the S3 listing holds a ``kind`` archive of ``symbol``, sorted."""

    return _listed_periods(kind, symbol, client=client)[0]


def enumerate_keys(
    kind: str,
    symbols: Iterable[str],
    *,
    start: str,
    end: str,
    client_factory: Callable[[], httpx.Client] | None = None,
    concurrency: int = MAX_CONCURRENCY,
) -> tuple[list[ArchiveKey], dict[str, dict[str, Any]]]:
    """The ``kind`` archives the S3 listing holds for ``symbols`` within ``[start, end]``.

    Nothing is guessed: each symbol's periods come from its listing, so a symbol's history starts
    at its first archive and a delisted symbol stops at its last. Returns the keys (symbol order,
    then period order) and, per symbol, what the listing held: the number of archives, the first
    and last period, how many fall in range, the runs of periods missing between the first and the
    last, the periods whose zip is listed without a sidecar (``unverifiable``: still keys, which
    fetch to ``failed`` until the sidecar is published) and the sidecars listed without a zip
    (``orphan_checksums``: not keys).
    """

    first, last = period_bounds(kind, start, end)
    _check_concurrency(concurrency)
    ordered = [_check_symbol(symbol) for symbol in dict.fromkeys(symbols)]
    if not ordered:
        return [], {}
    clients = _ThreadClients(client_factory or default_client)

    def listing(symbol: str) -> tuple[list[str], list[str]]:
        return _listed_periods(kind, symbol, client=clients.get())

    try:
        with ThreadPoolExecutor(
            max_workers=min(concurrency, len(ordered)), thread_name_prefix="top40v9-listing"
        ) as pool:
            listed_by_symbol = dict(zip(ordered, pool.map(listing, ordered), strict=True))
    finally:
        clients.close()

    daily = _kind(kind).daily
    keys: list[ArchiveKey] = []
    summary: dict[str, dict[str, Any]] = {}
    for symbol in ordered:
        periods, sidecars = listed_by_symbol[symbol]
        selected = [period for period in periods if first <= period <= last]
        keys.extend(ArchiveKey(kind, symbol, period) for period in selected)
        summary[symbol] = {
            "listed": len(periods),
            "first": periods[0] if periods else None,
            "last": periods[-1] if periods else None,
            "selected": len(selected),
            "gaps": _gaps(periods, daily=daily),
            "unverifiable": sorted(set(periods) - set(sidecars)),
            "orphan_checksums": sorted(set(sidecars) - set(periods)),
        }
    return keys, summary


def _gaps(periods: Sequence[str], *, daily: bool) -> list[list[str]]:
    """Runs ``[first, last]`` of periods missing between the first and the last listed one."""

    if len(periods) < 2:
        return []
    form = "%Y-%m-%d" if daily else "%Y-%m"
    present = set(periods)
    runs: list[list[str]] = []
    for period in pd.period_range(periods[0], periods[-1], freq="D" if daily else "M"):
        text = period.strftime(form)
        if text in present:
            continue
        if runs and runs[-1][1] == _previous(text, daily=daily):
            runs[-1][1] = text
        else:
            runs.append([text, text])
    return runs


def _previous(period: str, *, daily: bool) -> str:
    stamp = pd.Period(period, freq="D" if daily else "M") - 1
    return stamp.strftime("%Y-%m-%d" if daily else "%Y-%m")


def _check_concurrency(concurrency: int) -> None:
    if not isinstance(concurrency, int) or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must lie in [1, {MAX_CONCURRENCY}], got {concurrency!r}")


# --- the store --------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class FetchReport:
    """``requested`` unique keys = ``ok`` + ``absent`` + ``failed`` fetched now + ``skipped``
    (already ``ok`` before this run, or ``absent`` unless the run rechecked absent keys)."""

    requested: int
    ok: int
    absent: int
    failed: int
    skipped: int


@dataclasses.dataclass(frozen=True)
class AdoptReport:
    """``scanned`` archives whose name fits a requested kind; each was ``adopted``, ``already``
    held, a ``conflict`` with a different verified archive, or ``rejected``. ``reasons`` counts the
    rejections and conflicts by cause."""

    scanned: int
    adopted: int
    already: int
    conflicts: int
    rejected: int
    reasons: dict[str, int] = dataclasses.field(default_factory=dict)


class _Entry(NamedTuple):
    status: str
    sha256: str | None
    size: int | None


@dataclasses.dataclass(frozen=True)
class _Outcome:
    status: str
    sha256: str | None = None
    size: int | None = None
    error: str | None = None
    attempts: int = 1


@dataclasses.dataclass(frozen=True)
class _Adoption:
    key: ArchiveKey
    source: Path
    payload: bytes
    sidecar: bytes
    sha256: str


class _RefusedError(Exception):
    """An archive that adoption will not take."""


class _FetchCommit:
    """A bounded group commit; every waiting fetch gets its own durable acknowledgement."""

    def __init__(self, store, workers):
        self.store, self.workers = store, workers
        self.condition = threading.Condition()
        self.pending = []
        self.leader = False

    def append(self, key, record):
        held = dict(key=key, record=record, done=False, error=None)
        with self.condition:
            self.pending.append(held)
            self.condition.notify_all()
            while not held["done"]:
                if self.leader:
                    self.condition.wait()
                    continue
                self.leader = True
                deadline = time.monotonic() + 0.01
                while len(self.pending) < self.workers:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.condition.wait(remaining)
                batch, self.pending = self.pending, []
                # The condition is released during I/O. At most the actual fetch worker
                # count can hold records here, and none returns before this fsync completes.
                self.condition.release()
                error = None
                try:
                    records = [(item["key"], item["record"]) for item in batch]
                    self.store._sync_outcome_directories(records)
                    self.store._append_batch(records)
                except BaseException as exc:
                    error = exc
                finally:
                    self.condition.acquire()
                    for item in batch:
                        item["done"], item["error"] = True, error
                    self.leader = False
                    self.condition.notify_all()
            if held["error"] is not None:
                raise held["error"]


class _Gate:
    """A pause shared by every worker: when the host throttles one of them, all of them wait."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def wait(self, stop: threading.Event) -> None:
        while not stop.is_set():
            with self._lock:
                remaining = self._until - time.monotonic()
            if remaining <= 0:
                return
            stop.wait(min(remaining, 1.0))


class ArchiveStore:
    """Verified Binance archives under ``root``, with a resumable per-kind outcome index.

    ``status`` reads this instance's view of the index, loaded once per kind and kept current by
    this instance's own writes; ``fetch`` and ``adopt`` reload it when they take a kind's lock.
    """

    def __init__(
        self,
        root: Path,
        *,
        backoff_seconds: float = 1.0,
        max_backoff_seconds: float = _MAX_WAIT_SECONDS,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.backoff_seconds = float(backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._log = log or (lambda message: None)
        self._entries: dict[str, dict[ArchiveKey, _Entry]] = {}
        self._cache_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._index_fds: dict[str, int] = {}

    # paths and status

    def path(self, key: ArchiveKey) -> Path:
        return self.root / key.kind / key.symbol / key.filename

    def checksum_path(self, key: ArchiveKey) -> Path:
        path = self.path(key)
        return path.with_name(path.name + ".CHECKSUM")

    def index_path(self, kind: str) -> Path:
        _kind(kind)
        return self.root / kind / "index.jsonl"

    def available_keys(self, kind: str) -> Iterator[ArchiveKey]:
        """Indexed verified archives still present in this store; no filesystem guessing."""
        for key in self._kind_entries(kind):
            if self.status(key) == "ok":
                yield key

    def record(self, key: ArchiveKey) -> dict[str, Any] | None:
        """The latest indexed outcome for ``key`` (status, sha256, bytes), or None."""

        entry = self._kind_entries(key.kind).get(key)
        return (
            None
            if entry is None
            else {"status": entry.status, "sha256": entry.sha256, "bytes": entry.size}
        )

    def status(self, key: ArchiveKey) -> str:
        """``ok``, ``absent``, ``failed`` or ``missing`` (see the module docstring)."""

        entry = self._kind_entries(key.kind).get(key)
        if entry is None:
            return "missing"
        if entry.status != "ok":
            return entry.status
        try:
            size = self.path(key).stat().st_size
            sidecar = self.checksum_path(key).stat().st_size
        except FileNotFoundError:
            return "missing"
        # Without its sidecar an archive cannot be re-verified, so it is fetched again.
        return "ok" if size == entry.size and sidecar > 0 else "missing"

    def summary(self, kind: str) -> dict[str, Any]:
        """Counts of the latest outcome per key, read afresh from ``kind``'s index."""

        latest: dict[ArchiveKey, dict[str, Any]] = {}
        torn = 0
        for key, record in _index_records(self.index_path(kind)):
            if key is None:
                torn += 1
            else:
                latest[key] = record
        counts = Counter(record["status"] for record in latest.values())
        ok = [record for record in latest.values() if record["status"] == "ok"]
        stamps = [record.get("fetched_at") or "" for record in latest.values()]
        return {
            "kind": kind,
            "keys": len(latest),
            "ok": counts["ok"],
            "absent": counts["absent"],
            "failed": counts["failed"],
            "bytes": sum(int(record.get("bytes") or 0) for record in ok),
            "symbols": len({key.symbol for key in latest}),
            "last_fetched_at": max(stamps) if stamps else None,
            "torn_lines": torn,
        }

    def is_busy(self, kind: str) -> bool:
        """Whether some process holds ``kind``'s writer lock right now."""

        lock = self.root / kind / ".lock"
        _kind(kind)
        try:
            descriptor = os.open(lock, os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(descriptor)  # closing releases a lock this probe took
        return False

    # fetch

    def fetch(
        self,
        keys: Iterable[ArchiveKey],
        *,
        concurrency: int = MAX_CONCURRENCY,
        retries: int = 5,
        client_factory: Callable[[], httpx.Client] | None = None,
        progress_seconds: float = 60.0,
        recheck_absent: bool = False,
    ) -> FetchReport:
        """Fetch and verify every key not already ``ok`` or ``absent`` (``ok`` only, with
        ``recheck_absent``: a caller that builds keys from dates passes it for periods Binance
        may have published since they were recorded absent).

        Each key gets ``1 + retries`` attempts; an attempt GETs the sidecar, then the archive, and
        keeps the pair only if the archive's SHA-256 equals the sidecar's. A sidecar 404 is checked
        against the archive (HEAD): ``absent`` only if the archive answers 404 too, else ``failed``
        at once, as is an archive 404 behind an existing sidecar; both are retried by the next run.
        Transient failures and mismatches wait ``backoff_seconds * 2**n`` (jittered, capped;
        ``Retry-After`` wins) and try again; what still fails is ``failed``.
        """

        _check_concurrency(concurrency)
        if not isinstance(retries, int) or retries < 0:
            raise ValueError(f"retries must be a non-negative integer, got {retries!r}")
        unique = list(dict.fromkeys(keys))
        for key in unique:
            if not isinstance(key, ArchiveKey):
                raise TypeError(f"fetch() takes ArchiveKeys, got {type(key).__name__}: {key!r}")
        if not unique:
            return FetchReport(requested=0, ok=0, absent=0, failed=0, skipped=0)
        kinds = sorted({key.kind for key in unique})
        settled = ("ok",) if recheck_absent else ("ok", "absent")
        with self._writer(kinds):
            todo = [key for key in unique if self.status(key) not in settled]
            skipped = len(unique) - len(todo)
            self._log(
                f"fetch {','.join(kinds)}: {len(unique)} requested, {skipped} already resolved, "
                f"{len(todo)} to fetch (concurrency {concurrency}, retries {retries}"
                f"{', absent keys rechecked' if recheck_absent else ''})"
            )
            counts = self._run(
                todo,
                concurrency=concurrency,
                retries=retries,
                client_factory=client_factory or default_client,
                progress_seconds=progress_seconds,
            )
        report = FetchReport(
            requested=len(unique),
            ok=counts["ok"],
            absent=counts["absent"],
            failed=counts["failed"],
            skipped=skipped,
        )
        self._log(f"fetch {','.join(kinds)} finished: {report}")
        return report

    def _run(
        self,
        todo: Sequence[ArchiveKey],
        *,
        concurrency: int,
        retries: int,
        client_factory: Callable[[], httpx.Client],
        progress_seconds: float,
    ) -> Counter[str]:
        counts: Counter[str] = Counter()
        if not todo:
            return counts
        pending = iter(todo)
        pending_lock, counts_lock = threading.Lock(), threading.Lock()
        stop, gate = threading.Event(), _Gate()
        errors: list[BaseException] = []
        commits = _FetchCommit(self, min(concurrency, len(todo)))

        def worker() -> None:
            client: httpx.Client | None = None
            try:
                client = client_factory()
                while not stop.is_set():
                    with pending_lock:
                        key = next(pending, None)
                    if key is None:
                        return
                    outcome = self._fetch_one(client, key, retries=retries, gate=gate, stop=stop)
                    if outcome is None:  # stopped mid-key: leave it for the next run
                        return
                    commits.append(key, _fetch_record(key, outcome))
                    with counts_lock:
                        counts[outcome.status] += 1
            except BaseException as error:  # surfaced by the caller below
                errors.append(error)
                stop.set()
            finally:
                if client is not None:
                    client.close()

        threads = [
            threading.Thread(target=worker, name=f"top40v9-fetch-{number}", daemon=True)
            for number in range(min(concurrency, len(todo)))
        ]
        started = last_report = time.monotonic()
        for thread in threads:
            thread.start()
        try:
            while alive := [thread for thread in threads if thread.is_alive()]:
                alive[0].join(timeout=1.0)
                now = time.monotonic()
                if now - last_report >= progress_seconds:
                    last_report = now
                    with counts_lock:
                        snapshot = Counter(counts)
                    self._log(_progress(snapshot, len(todo), now - started))
        except KeyboardInterrupt:
            stop.set()
            for thread in threads:
                thread.join()
            raise
        if errors:
            raise errors[0]
        return counts

    def _fetch_one(
        self,
        client: httpx.Client,
        key: ArchiveKey,
        *,
        retries: int,
        gate: _Gate,
        stop: threading.Event,
    ) -> _Outcome | None:
        last_error = ""
        for attempt in range(1, retries + 2):
            gate.wait(stop)
            if stop.is_set():
                return None
            try:
                return self._attempt(client, key, attempt)
            except _PermanentError as error:
                return _Outcome("failed", error=str(error), attempts=attempt)
            except (_TransientError, _MismatchError) as error:
                last_error = str(error)
                delay = self._delay(attempt, getattr(error, "retry_after", None))
                if getattr(error, "throttled", False):
                    gate.pause(delay)
                if attempt <= retries and stop.wait(delay):
                    return None
        return _Outcome("failed", error=last_error, attempts=retries + 1)

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_backoff_seconds)
        base = min(self.max_backoff_seconds, self.backoff_seconds * 2 ** (attempt - 1))
        return base * (0.5 + random.random() / 2)

    def _attempt(self, client: httpx.Client, key: ArchiveKey, attempt: int) -> _Outcome:
        sidecar = _get(client, checksum_url(key))
        if sidecar.status_code == 404:
            # Absent only if Binance holds neither object: a zip whose sidecar is not (yet)
            # published cannot be verified now, but it exists, so a later run must try again.
            if _get(client, archive_url(key), method="HEAD").status_code == 404:
                return _Outcome(
                    "absent", error="checksum sidecar and archive: HTTP 404", attempts=attempt
                )
            return _Outcome(
                "failed",
                error="checksum sidecar: HTTP 404, but the archive exists; not kept unverified",
                attempts=attempt,
            )
        try:
            expected = _parse_checksum(sidecar.content.decode("utf-8"), key.filename)
        except (UnicodeDecodeError, ValueError) as error:
            raise _MismatchError(f"unreadable checksum sidecar: {error}") from error
        archive = _get(client, archive_url(key))
        if archive.status_code == 404:
            return _Outcome(
                "failed",
                error="archive: HTTP 404, but its checksum sidecar exists",
                attempts=attempt,
            )
        payload = archive.content
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected:
            raise _MismatchError(f"sha256 mismatch: sidecar {expected}, archive {actual}")
        _write_atomic(self.path(key), payload)
        _write_atomic(self.checksum_path(key), sidecar.content)
        return _Outcome("ok", sha256=actual, size=len(payload), attempts=attempt)

    # adopt

    def adopt(
        self,
        sources: Sequence[Path],
        *,
        kind: str | None = None,
        concurrency: int = MAX_ADOPT_WORKERS,
        batch_size: int = 64,
        keys: Iterable[ArchiveKey] | None = None,
    ) -> AdoptReport:
        """Copy verified archives found under ``sources`` into the store.

        A ``*.zip`` is adopted when its name is an archive name of a requested kind (every kind if
        ``kind`` is None), its directory is named after its symbol, its ``.CHECKSUM`` sidecar names
        it with its SHA-256, and its content reads as that kind with every row inside the file's
        period (a daily metrics file may also end with the next day's 00:00 snapshot, stamped up
        to a few seconds late). Trade and mark-price klines share file names, so the content
        decides between them: a mark-price archive has zero volume and a positive count in every
        row. A key the store already holds is kept: the same archive counts as ``already``, a
        different one as a conflict.

        Preparation has at most two in-flight files. Batches are bounded by both count and
        payload bytes. Every payload and sidecar is synced, then every containing directory,
        before the batch's index records are appended and synced once per kind. An interrupted
        batch may leave verified unindexed files; a later run verifies and adopts them normally.
        """

        if kind is not None:
            _kind(kind)
        if type(concurrency) is not int or not 1 <= concurrency <= MAX_ADOPT_WORKERS:
            raise ValueError("adoption concurrency must be one or two")
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_ADOPT_BATCH:
            raise ValueError("adoption batch size must be in [1, 256]")
        selected_keys = None if keys is None else frozenset(keys)
        if selected_keys is not None and any(
            not isinstance(key, ArchiveKey) for key in selected_keys
        ):
            raise TypeError("adoption keys must be explicit ArchiveKeys")
        _real_store_directory(self.root)
        wanted = KINDS if kind is None else (kind,)
        counts: Counter[str] = Counter()
        reasons: Counter[str] = Counter()

        def candidates():
            for path in _archives_under(sources):
                match = _ADOPTABLE.fullmatch(path.name)
                if match is None:
                    continue
                daily = len(match["period"]) == 10
                options = tuple(
                    option for option in _BY_NAME.get((match["tag"], daily), ()) if option in wanted
                )
                if not options:
                    continue
                if selected_keys is not None:
                    try:
                        options = tuple(
                            option
                            for option in options
                            if ArchiveKey(option, match["symbol"], match["period"]) in selected_keys
                        )
                    except ValueError:
                        continue
                    if not options:
                        continue
                yield path, match["symbol"], match["period"], options

        with self._writer(wanted), ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = deque()
            batch, batch_bytes = [], 0

            def commit():
                nonlocal batch, batch_bytes
                verdicts = self._adopt_batch(batch)
                counts.update(verdicts)
                if verdicts["conflicts"]:
                    reasons["the store holds a different verified archive"] += verdicts["conflicts"]
                batch, batch_bytes = [], 0

            def consume(future):
                nonlocal batch_bytes
                counts["scanned"] += 1
                try:
                    prepared = future.result()
                except _RefusedError as refusal:
                    counts["rejected"] += 1
                    reasons[str(refusal)] += 1
                    return
                size = len(prepared.payload) + len(prepared.sidecar)
                if size > MAX_ADOPT_BATCH_BYTES:
                    counts["rejected"] += 1
                    reasons["archive and sidecar exceed adoption batch byte bound"] += 1
                    return
                if batch and (
                    len(batch) >= batch_size or batch_bytes + size > MAX_ADOPT_BATCH_BYTES
                ):
                    commit()
                batch.append(prepared)
                batch_bytes += size
                if len(batch) >= batch_size or batch_bytes >= MAX_ADOPT_BATCH_BYTES:
                    commit()
                if counts["scanned"] % 2000 == 0:
                    self._log(f"adopt: {counts['scanned']} scanned, {dict(counts)}")

            for args in candidates():
                if len(pending) >= concurrency:
                    consume(pending.popleft())
                pending.append(
                    pool.submit(
                        _prepare_adoption,
                        *args,
                        allow_dormant_trade=kind is not None,
                        allow_source_links=not args[0].is_relative_to(
                            Path(os.path.abspath(self.root))
                        ),
                    )
                )
            while pending:
                consume(pending.popleft())
            commit()
        report = AdoptReport(
            scanned=counts["scanned"],
            adopted=counts["adopted"],
            already=counts["already"],
            conflicts=counts["conflicts"],
            rejected=counts["rejected"],
            reasons=dict(sorted(reasons.items())),
        )
        self._log(f"adopt finished: {report}")
        return report

    def _adopt_batch(self, batch):
        selected, counts = {}, Counter()
        for prepared in batch:
            key = prepared.key
            prior = selected.get(key)
            _real_store_directory(self.path(key).parent)
            for target in (self.path(key), self.checksum_path(key)):
                if target.exists() or target.is_symlink():
                    info = target.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("archive destination must be a regular file with one link")
            held = self._kind_entries(key.kind).get(key)
            verified = False
            if prior is None and self.status(key) == "ok":
                try:
                    copied = _read_adoption_input(self.path(key), MAX_ADOPT_ARCHIVE_BYTES)
                    sidecar = _read_adoption_input(self.checksum_path(key), 65536)
                    verified = (
                        hashlib.sha256(copied).hexdigest()
                        == held.sha256
                        == _parse_checksum(sidecar.decode("utf-8"), key.filename)
                    )
                except (OSError, UnicodeError, ValueError, _RefusedError):
                    pass
            if prior is not None or verified:
                previous = prior.sha256 if prior is not None else held.sha256
                counts["already" if previous == prepared.sha256 else "conflicts"] += 1
            else:
                selected[key] = prepared
        if not selected:
            return counts
        descriptors = {}
        try:
            for key in selected:
                directory = self.path(key).parent
                _real_store_directory(directory)
                if directory not in descriptors:
                    descriptors[directory] = os.open(
                        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    )

            def persist(prepared):
                fd = descriptors[self.path(prepared.key).parent]
                _write_adopt_file(fd, prepared.key.filename, prepared.payload)
                _write_adopt_file(fd, prepared.key.filename + ".CHECKSUM", prepared.sidecar)

            # Separate bounded I/O workers share only immutable snapshots and pinned dirfds.
            # Executor exit joins EVERY pending writer, including when one future raises,
            # before the surrounding finally can close descriptors or release writer locks.
            with ThreadPoolExecutor(
                max_workers=min(MAX_ADOPT_IO_WORKERS, len(selected))
            ) as io_pool:
                list(io_pool.map(persist, selected.values()))
            # All file contents are durable before any batch index append. Directory syncs
            # also make both final names durable, including newly created symbol directories.
            for fd in descriptors.values():
                os.fsync(fd)
            records = [
                (
                    prepared.key,
                    dict(
                        key=str(prepared.key),
                        status="ok",
                        sha256=prepared.sha256,
                        bytes=len(prepared.payload),
                        fetched_at=_now(),
                        source="adopt",
                        adopted_from=str(prepared.source),
                    ),
                )
                for prepared in selected.values()
            ]
            self._append_batch(records)
            counts["adopted"] += len(records)
        finally:
            for fd in descriptors.values():
                os.close(fd)
        return counts

    # index and locks

    def _kind_entries(self, kind: str) -> dict[ArchiveKey, _Entry]:
        with self._cache_lock:
            entries = self._entries.get(kind)
            if entries is None:
                entries = self._load(kind)
            return entries

    def _load(self, kind: str) -> dict[ArchiveKey, _Entry]:
        entries: dict[ArchiveKey, _Entry] = {}
        for key, record in _index_records(self.index_path(kind)):
            if key is not None:
                entries[key] = _Entry(record["status"], record.get("sha256"), record.get("bytes"))
        with self._cache_lock:
            self._entries[kind] = entries
        return entries

    @contextlib.contextmanager
    def _writer(self, kinds: Iterable[str]) -> Iterator[None]:
        held: list[tuple[str, int]] = []
        try:
            for kind in sorted(set(kinds)):
                directory = self.index_path(kind).parent
                _real_store_directory(directory)
                descriptor = os.open(
                    directory / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644
                )
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    os.close(descriptor)
                    raise ValueError("archive writer lock must be a regular file with one link")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(descriptor)
                    raise StoreBusyError(
                        f"another writer holds {kind} under {self.root}; wait for it to finish"
                    ) from None
                held.append((kind, descriptor))
                index = self.index_path(kind)
                if index.exists() or index.is_symlink():
                    info = index.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("archive index must be a regular file with one link")
                self._sweep(kind)  # only now: a live writer's partials are its own
                self._load(kind)  # the index as the previous writer left it
            yield
        finally:
            with self._write_lock:
                for kind, _ in held:
                    descriptor = self._index_fds.pop(kind, None)
                    if descriptor is not None:
                        os.close(descriptor)
            for _, descriptor in reversed(held):
                os.close(descriptor)  # releases the lock

    def _sweep(self, kind: str) -> int:
        """Delete the ``.*.part`` files a killed writer left under ``kind``'s symbol directories.

        ``_write_atomic`` removes its temporary file in a ``finally`` clause, which SIGTERM's
        default action never runs. The caller holds ``kind``'s lock, and only the lock holder
        writes there, so every partial found is stale.
        """

        removed = 0
        with os.scandir(self.index_path(kind).parent) as symbols:
            for symbol in symbols:
                if not symbol.is_dir(follow_symlinks=False):
                    continue
                descriptor = os.open(symbol.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    with os.scandir(descriptor) as entries:
                        for entry in entries:
                            if entry.name.startswith(".") and entry.name.endswith(".part"):
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(entry.name, dir_fd=descriptor)
                                    removed += 1
                finally:
                    os.close(descriptor)
        if removed:
            self._log(f"{kind}: removed {removed} stale partial file(s) of an interrupted writer")
        return removed

    def _append(self, key: ArchiveKey, record: Mapping[str, Any]) -> None:
        self._append_batch([(key, record)])

    def _sync_outcome_directories(self, records):
        directories = {
            directory
            for key, record in records
            if record["status"] == "ok"
            for directory in (self.path(key).parent, self.path(key).parent.parent)
        }
        for directory in sorted(directories):
            _real_store_directory(directory)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _append_batch(self, records):
        grouped = {}
        for key, record in records:
            line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
            grouped.setdefault(key.kind, []).append(line)
        with self._write_lock:
            for kind, lines in grouped.items():
                descriptor = self._index_fds.get(kind)
                if descriptor is None:
                    descriptor = _open_index(self.index_path(kind))
                    self._index_fds[kind] = descriptor
                _write_all(descriptor, b"".join(lines))
                os.fsync(descriptor)
        with self._cache_lock:
            for key, record in records:
                self._kind_entries(key.kind)[key] = _Entry(
                    record["status"], record.get("sha256"), record.get("bytes")
                )


def _index_records(path: Path) -> Iterator[tuple[ArchiveKey | None, dict[str, Any]]]:
    """Every index line as ``(key, record)``; an unreadable (torn) line yields ``(None, {})``."""

    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(descriptor)
        raise ValueError("archive index must be a regular file with one link")
    handle = os.fdopen(descriptor, "rb")
    with handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                key = ArchiveKey.parse(record["key"])
                if record["status"] not in ("ok", "absent", "failed"):
                    raise ValueError(record["status"])
            except (ValueError, KeyError, TypeError):
                yield None, {}
                continue
            yield key, record


def _open_index(path: Path) -> int:
    """Open ``path`` for appending; a torn last line is closed first so it stays on its own."""

    _real_store_directory(path.parent)
    descriptor = os.open(
        path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("archive index must be a regular file with one link")
        if info.st_size and os.pread(descriptor, 1, info.st_size - 1) != b"\n":
            _write_all(descriptor, b"\n")
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        view = view[os.write(descriptor, view) :]


def _real_store_directory(path):
    absolute = Path(os.path.abspath(path))
    if absolute.resolve() != absolute:
        raise ValueError("archive destination directories must have real paths")
    missing, held = [], absolute
    while not held.exists():
        missing.append(held)
        held = held.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o755, exist_ok=True)
        parent = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    fd = os.open(absolute, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError(
                "archive destination must be organizer owned and not publicly writable"
            )
    finally:
        os.close(fd)


def _write_adopt_file(directory, name, payload):
    try:
        held = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(held.st_mode) or held.st_nlink != 1:
            raise ValueError("archive destination must be a regular file with one link")
    temporary = "." + name + "." + uuid.uuid4().hex + ".part"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o644,
        dir_fd=directory,
    )
    try:
        _write_all(descriptor, payload)
        os.fsync(descriptor)
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        os.close(descriptor)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def _write_atomic(path: Path, content: bytes) -> None:
    """Write ``content`` to ``path`` through a synced temporary file and a rename."""

    _real_store_directory(path.parent)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _write_adopt_file(directory, path.name, content)
    finally:
        os.close(directory)


def _fetch_record(key: ArchiveKey, outcome: _Outcome) -> dict[str, Any]:
    record: dict[str, Any] = {
        "key": str(key),
        "status": outcome.status,
        "sha256": outcome.sha256,
        "bytes": outcome.size,
        "fetched_at": _now(),
        "source": "fetch",
        "attempts": outcome.attempts,
    }
    if outcome.error:
        record["error"] = outcome.error
    return record


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _progress(counts: Mapping[str, int], total: int, elapsed: float) -> str:
    done = sum(counts.values())
    rate = done / elapsed if elapsed > 0 else 0.0
    eta = (total - done) / rate if rate > 0 else math.inf
    eta_text = "?" if math.isinf(eta) else str(dt.timedelta(seconds=round(eta)))
    return (
        f"progress {done}/{total} ({100.0 * done / total:.1f}%) ok={counts.get('ok', 0)} "
        f"absent={counts.get('absent', 0)} failed={counts.get('failed', 0)} "
        f"rate={rate:.1f}/s eta={eta_text}"
    )


# --- adoption ---------------------------------------------------------------------------------

# A genuine daily metrics file can end with the next day's first (00:00) snapshot, stamped
# 00:00:00 or 00:00:01 (2024-04-03 of 1000SHIBUSDT and 1000FLOKIUSDT); 93 of the first 37,058 files
# fetched do. Adoption accepts that one snapshot and nothing later than the next 5-minute slot.
_METRICS_NEXT_DAY_SNAPSHOT = pd.Timedelta(minutes=5)

_ADOPTABLE = re.compile(
    r"(?P<symbol>[^/\\]+)-(?P<tag>1h|1m|fundingRate|metrics)-"
    r"(?P<period>\d{4}-\d{2}(?:-\d{2})?)\.zip"
)
_BY_NAME: dict[tuple[str, bool], tuple[str, ...]] = {
    ("1h", False): ("klines_1h_monthly", "mark_1h_monthly"),
    ("1h", True): ("klines_1h_daily",),
    ("1m", True): ("klines_1m_daily",),
    ("fundingRate", False): ("funding_monthly",),
    ("metrics", True): ("metrics_daily",),
}


def _archives_under(sources: Iterable[Path]) -> Iterator[Path]:
    # Deduplicate overlapping input roots, not hundreds of thousands of archive paths.
    roots = []
    for source in sorted({Path(os.path.abspath(path)) for path in sources}):
        if any(source == held or source.is_relative_to(held) for held in roots if held.is_dir()):
            continue
        roots.append(source)
    for source in roots:
        if source.name.endswith(".zip") and (source.is_file() or source.is_symlink()):
            yield source
        elif source.is_dir():
            if source.resolve() != source:
                raise ValueError("archive source roots must not traverse symlinks")
            for directory, children, files in os.walk(source, followlinks=False):
                children[:] = sorted(
                    name for name in children if not (Path(directory) / name).is_symlink()
                )
                for name in sorted(files):
                    if name.endswith(".zip"):
                        yield Path(directory) / name


def _read_adoption_input(path, maximum, *, allow_links=False):
    path = Path(os.path.abspath(path))
    if path.resolve() != path:
        raise _RefusedError("archive source traverses a symlink")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink < 1
            or (not allow_links and before.st_nlink != 1)
            or before.st_size > maximum
        ):
            raise _RefusedError("archive source is not a bounded regular file with one link")
        with os.fdopen(descriptor, "rb", closefd=False) as reader:
            content = reader.read(maximum + 1)
        after = os.fstat(descriptor)
        if len(content) != before.st_size or (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise _RefusedError("archive source changed while copied")
        return content
    finally:
        os.close(descriptor)


def _prepare_adoption(
    path, symbol, period, options, *, allow_dormant_trade=False, allow_source_links=False
):
    if path.parent.name != symbol:
        raise _RefusedError("directory is not named after the symbol")
    try:
        for option in options:
            ArchiveKey(option, symbol, period)
    except ValueError:
        raise _RefusedError("invalid archive period") from None
    try:
        sidecar = _read_adoption_input(
            path.with_name(path.name + ".CHECKSUM"), 65536, allow_links=allow_source_links
        )
    except FileNotFoundError:
        raise _RefusedError("no .CHECKSUM sidecar") from None
    except OSError:
        raise _RefusedError("unreadable .CHECKSUM sidecar") from None
    try:
        expected = _parse_checksum(sidecar.decode("utf-8"), path.name)
    except (UnicodeDecodeError, ValueError):
        raise _RefusedError("unreadable .CHECKSUM sidecar") from None
    try:
        payload = _read_adoption_input(
            path, MAX_ADOPT_ARCHIVE_BYTES, allow_links=allow_source_links
        )
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected:
            raise _RefusedError("sha256 differs from the .CHECKSUM sidecar")
        # Validate the very bytes being copied, never reopen a mutable original for parsing.
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_ADOPT_ARCHIVE_BYTES:
                raise _RefusedError("archive expands beyond adoption bounds")
            if archive.testzip() is not None:
                raise _RefusedError("archive CRC check failed")
        kind = _content_kind(
            io.BytesIO(payload),
            symbol,
            period,
            options,
            allow_dormant_trade=allow_dormant_trade,
        )
    except (OSError, ValueError, zipfile.BadZipFile):
        raise _RefusedError("unreadable archive") from None
    return _Adoption(ArchiveKey(kind, symbol, period), path, payload, sidecar, actual)


def _content_kind(
    path: Path,
    symbol: str,
    period: str,
    options: tuple[str, ...],
    *,
    allow_dormant_trade: bool = False,
) -> str:
    """Which of ``options`` the archive's content is, or ``_RefusedError``."""

    content = _KINDS[options[0]].content
    try:
        if content == "funding":
            times, chosen = read_funding_zip(path, symbol)["funding_time"], options[0]
        elif content == "metrics":
            times, chosen = read_metrics_zip(path, symbol)["create_time"], options[0]
        else:
            frame = read_kline_zip(path, symbol)
            nature = _kline_nature(frame)
            # A dormant trade feed may publish a whole month of zero-volume,
            # zero-trade placeholder bars. Only an explicit trade-kind adoption
            # can classify this otherwise ambiguous file. Mark archives require
            # positive sample counts, and automatic kind discovery stays strict.
            if (
                nature == "ambiguous"
                and allow_dormant_trade
                and len(options) == 1
                and _KINDS[options[0]].content == "trade"
                and (frame["trades"].to_numpy() == 0).all()
                and (
                    frame[
                        ["volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"]
                    ].to_numpy()
                    == 0
                ).all()
            ):
                nature = "trade"
            matching = [option for option in options if _KINDS[option].content == nature]
            if not matching:
                raise _RefusedError(f"content is {nature} klines, not {' or '.join(options)}")
            times, chosen = frame["open_time"], matching[0]
    except ValueError:
        raise _RefusedError("unreadable archive") from None
    if times.empty:
        raise _RefusedError("archive holds no rows")
    start, end = _period_start(period), _period_end(period)
    if content == "metrics":
        end += _METRICS_NEXT_DAY_SNAPSHOT
    if ((times < start) | (times >= end)).any():
        raise _RefusedError("rows outside the archive's period")
    return chosen


def _kline_nature(frame: pd.DataFrame) -> str:
    """``trade`` if anything traded, ``mark`` if every row has zero volume and a positive count
    (mark-price klines count price samples), else ``ambiguous``."""

    volumes = frame[["volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"]]
    if (volumes.to_numpy() > 0).any():
        return "trade"
    if (frame["trades"].to_numpy() > 0).all():
        return "mark"
    return "ambiguous"


# --- readers ----------------------------------------------------------------------------------

_KLINE_COLUMNS = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
)
_KLINE_ALIASES = {"trades": "count", "trade_count": "count", "number_of_trades": "count"}
_FUNDING_COLUMNS = ("calc_time", "funding_interval_hours", "last_funding_rate")
_FUNDING_ALIASES = {
    "funding_time": "calc_time",
    "funding_rate": "last_funding_rate",
    "funding_interval": "funding_interval_hours",
}
_METRICS_COLUMNS = ("create_time", "symbol", "sum_open_interest", "sum_open_interest_value")
_MICROSECONDS_ABOVE = 10**15  # an epoch above 1e15 is in µs, otherwise in ms (global constraints)
_EARLIEST = np.datetime64("2017-01-01T00:00:00", "us")  # before any Binance futures archive
_LATEST = np.datetime64("2100-01-01T00:00:00", "us")
_DATE_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}")


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_epoch_to_utc: takes any
# array-like, returns a datetime64[us, UTC] index, reads epochs above 1e15 as µs per the V9
# constraints, and refuses fractional epochs and instants outside 2017..2100 so that seconds or
# nanoseconds cannot pass as milliseconds or microseconds).
def epoch_to_utc(values: np.ndarray | Sequence[Any]) -> pd.DatetimeIndex:
    """Epoch numbers (or their strings) as UTC instants: ms below 1e15, µs above."""

    array = np.asarray(values).ravel()
    if array.dtype.kind in "iu":
        integers = array.astype(np.int64)
    else:
        try:
            numeric = pd.to_numeric(pd.Series(array, dtype=object), errors="raise")
        except (ValueError, TypeError) as error:
            raise ValueError(f"non-numeric epoch timestamp: {error}") from error
        if numeric.dtype.kind in "iu":
            integers = numeric.to_numpy(dtype=np.int64)
        else:
            floats = numeric.to_numpy(dtype=np.float64)
            if not np.isfinite(floats).all():
                raise ValueError("non-finite or blank epoch timestamp")
            if (floats != np.floor(floats)).any():
                raise ValueError("fractional epoch timestamp")
            integers = floats.astype(np.int64)
    micros = np.where(integers > _MICROSECONDS_ABOVE, integers, integers * 1000)
    stamps = micros.astype(np.int64).view("datetime64[us]")
    implausible = (stamps < _EARLIEST) | (stamps >= _LATEST)
    if implausible.any():
        raise ValueError(
            f"epoch {integers[np.argmax(implausible)]} is no millisecond or microsecond instant "
            "between 2017 and 2100"
        )
    return pd.DatetimeIndex(stamps).tz_localize("UTC")


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_parse_checksum, unchanged).
def _parse_checksum(text: str, filename: str) -> str:
    matches: list[str] = []
    for line in text.splitlines():
        match = re.fullmatch(r"\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*", line)
        if match and PurePosixPath(match.group(2)).name == filename:
            matches.append(match.group(1).lower())
    if len(set(matches)) != 1:
        raise ValueError(f"invalid Binance checksum sidecar for {filename}")
    return matches[0]


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_zip_csv: a header is a first
# row whose first cell is neither a number nor a date, so a headerless metrics file keeps its first
# row; CSVs are read as UTF-8 with an optional BOM; parser errors become ValueErrors).
def _zip_csv(path: Path) -> pd.DataFrame:
    try:
        with zipfile.ZipFile(path) as archive:
            names = sorted(name for name in archive.namelist() if name.lower().endswith(".csv"))
            if not names:
                raise ValueError(f"archive contains no CSV: {path}")
            frames = []
            for name in names:
                raw = archive.read(name)
                first = next(csv.reader(io.StringIO(raw.decode("utf-8-sig"))), [])
                header = bool(first) and _is_header_cell(first[0])
                frames.append(
                    pd.read_csv(
                        io.BytesIO(raw),
                        header=0 if header else None,
                        dtype=str,
                        keep_default_na=False,
                        encoding="utf-8-sig",
                    )
                )
    except (
        zipfile.BadZipFile,
        UnicodeDecodeError,
        csv.Error,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
    ) as exc:
        raise ValueError(f"malformed Binance archive {path}: {exc}") from exc
    return pd.concat(frames, ignore_index=True)


def _is_header_cell(cell: str) -> bool:
    text = cell.strip()
    return bool(text) and not _looks_numeric(text) and _DATE_PREFIX.match(text) is None


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_looks_numeric, unchanged).
def _looks_numeric(value: str) -> bool:
    try:
        float(value)
        return True
    except ValueError:
        return False


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_canonical_column, unchanged).
def _canonical_column(value: Any) -> str:
    text = str(value).strip().lower().replace(" ", "_")
    return re.sub(r"[^a-z0-9_]+", "", text)


def _named(
    frame: pd.DataFrame, names: Sequence[str], *, minimum: int, path: Path, what: str
) -> pd.DataFrame:
    """Name a headerless frame's columns by position, or canonicalise a headered frame's."""

    if all(isinstance(column, int) for column in frame.columns):
        if len(frame.columns) < minimum:
            raise ValueError(f"{what} archive has {len(frame.columns)} columns, needs {minimum}")
        extra = [f"extra_{index}" for index in range(len(frame.columns) - len(names))]
        frame.columns = list(names[: len(frame.columns)]) + extra
    else:
        frame.columns = [_canonical_column(column) for column in frame.columns]
    return frame


def _require(frame: pd.DataFrame, columns: Iterable[str], path: Path, what: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{what} archive {path} lacks columns {missing}")


def _decimal(values: pd.Series, column: str, path: Path) -> np.ndarray:
    """A column of finite numbers; a blank or non-numeric cell is an error."""

    try:
        numeric = pd.to_numeric(values, errors="raise")
    except (ValueError, TypeError) as error:
        raise ValueError(f"non-numeric {column} in {path}: {error}") from error
    array = numeric.to_numpy(dtype=np.float64)
    if not np.isfinite(array).all():
        raise ValueError(f"blank or non-finite {column} in {path}")
    return array


def _whole(values: pd.Series, column: str, path: Path) -> np.ndarray:
    array = _decimal(values, column, path)
    if (array != np.floor(array)).any():
        raise ValueError(f"fractional {column} in {path}")
    return array.astype(np.int64)


def _optional_decimal(values: pd.Series, column: str, path: Path) -> np.ndarray:
    """A column of numbers where a blank cell is NaN (never 0); anything else non-numeric errs."""

    text = values.astype(datasets.STRING).str.strip()
    try:
        numeric = pd.to_numeric(text.mask(text.eq("")), errors="raise")
    except (ValueError, TypeError) as error:
        raise ValueError(f"non-numeric {column} in {path}: {error}") from error
    array = numeric.to_numpy(dtype=np.float64)
    if np.isinf(array).any():
        raise ValueError(f"infinite {column} in {path}")
    return array


def _repeat(value: str | None, rows: int) -> pd.api.extensions.ExtensionArray:
    return pd.array([value] * rows, dtype=datasets.STRING)


def _canonical(name: str, frame: pd.DataFrame, time_column: str) -> pd.DataFrame:
    """Drop exact duplicate rows, sort by time and validate; a conflicting duplicate raises."""

    frame = frame.drop_duplicates(ignore_index=True)
    frame = frame.sort_values(time_column, kind="stable", ignore_index=True)
    return datasets.validate_frame(name, frame)


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_parse_kline_archive: no window
# filter and no bar-alignment check (the caller knows the interval), the bars_1h columns and
# dtypes with ``count`` as ``trades`` and ``source`` from the caller, close_time must follow
# open_time, exact duplicate rows dropped, and the frame validated by datasets.validate_frame).
def read_kline_zip(path: Path, symbol: str, *, source: str | None = None) -> pd.DataFrame:
    """A kline archive (trade or mark-price, any interval) as a canonical ``bars_1h`` frame.

    ``source`` fills the ``source`` column (NaN when the caller has not named one yet).
    """

    _check_symbol(symbol)
    frame = _named(_zip_csv(path), _KLINE_COLUMNS, minimum=11, path=path, what="kline")
    frame = frame.rename(columns=_KLINE_ALIASES)
    _require(frame, _KLINE_COLUMNS[:11], path, "kline")
    open_time = epoch_to_utc(frame["open_time"].to_numpy())
    close_time = epoch_to_utc(frame["close_time"].to_numpy())
    if (close_time <= open_time).any():
        raise ValueError(f"kline archive {path} has a close_time at or before its open_time")
    columns = {
        column: _decimal(frame[column], column, path)
        for column in (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
        )
    }
    trades = _whole(frame["count"], "count", path)
    if any((columns[column] <= 0).any() for column in ("open", "high", "low", "close")):
        raise ValueError(f"non-positive kline price in {path}")
    volumes = ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume")
    if any((columns[column] < 0).any() for column in volumes) or (trades < 0).any():
        raise ValueError(f"negative kline volume or count in {path}")
    rows = len(frame)
    result = pd.DataFrame(
        {
            "open_time": open_time,
            "symbol": _repeat(symbol, rows),
            "open": columns["open"],
            "high": columns["high"],
            "low": columns["low"],
            "close": columns["close"],
            "volume": columns["volume"],
            "quote_volume": columns["quote_volume"],
            "trades": trades,
            "taker_buy_volume": columns["taker_buy_volume"],
            "taker_buy_quote_volume": columns["taker_buy_quote_volume"],
            "source": _repeat(source, rows),
        }
    )
    return _canonical("bars_1h", result, "open_time")


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_parse_funding_archive: no window
# filter; the V9 funding columns, with ``hour`` the floor hour of ``funding_time``,
# ``interval_hours`` the archive's own interval, ``mark_price`` NaN until the funding builder
# attaches marks, and ``source`` from the caller; exact duplicates dropped; frame validated).
def read_funding_zip(path: Path, symbol: str, *, source: str | None = None) -> pd.DataFrame:
    """A monthly fundingRate archive as a canonical ``funding`` frame (marks not yet attached)."""

    _check_symbol(symbol)
    frame = _named(_zip_csv(path), _FUNDING_COLUMNS, minimum=3, path=path, what="funding")
    frame = frame.rename(columns=_FUNDING_ALIASES)
    _require(frame, _FUNDING_COLUMNS, path, "funding")
    funding_time = epoch_to_utc(frame["calc_time"].to_numpy())
    rate = _decimal(frame["last_funding_rate"], "last_funding_rate", path)
    interval = _decimal(frame["funding_interval_hours"], "funding_interval_hours", path)
    if (interval <= 0).any():
        raise ValueError(f"non-positive funding interval in {path}")
    rows = len(frame)
    result = pd.DataFrame(
        {
            "funding_time": funding_time,
            "hour": funding_time.floor("h"),
            "symbol": _repeat(symbol, rows),
            "rate": rate,
            "mark_price": np.full(rows, np.nan),
            "interval_hours": interval,
            "source": _repeat(source, rows),
        }
    )
    return _canonical("funding", result, "funding_time")


def read_metrics_zip(path: Path, symbol: str) -> pd.DataFrame:
    """A daily metrics archive as raw 5-minute open interest: ``create_time``, ``symbol``,
    ``oi`` (``sum_open_interest``) and ``oi_value`` (``sum_open_interest_value``).

    The long/short ratio columns are dropped. A missing value is NaN, never 0: a blank cell, and an
    exact zero too, because Binance writes ``0E-8`` (or ``0E-16``) for a snapshot it lacks, between
    rows that hold the contract's real open interest; a listed contract's open interest is never an
    observed zero. Exact duplicate rows (early archives repeat every row) are dropped and rows are
    sorted by time (recent archives are unordered); rows that share a time but differ are kept, in
    file order. Rows are returned with their own timestamps even outside the file's day: some daily
    files start at 00:05 and end with the next day's 00:00, whose value differs from the next file's
    own 00:00 row, so the OI builder must choose between the two.
    """

    _check_symbol(symbol)
    frame = _named(_zip_csv(path), _METRICS_COLUMNS, minimum=4, path=path, what="metrics")
    _require(
        frame, ("create_time", "sum_open_interest", "sum_open_interest_value"), path, "metrics"
    )
    if "symbol" in frame.columns:
        if frame["symbol"].isna().any() or (frame["symbol"] == "").any():
            raise ValueError(f"metrics archive {path} contains a missing symbol identity")
        named = set(frame["symbol"].astype(datasets.STRING))
        foreign = sorted(str(name) for name in named - {symbol})
        if foreign:
            raise ValueError(f"metrics archive {path} holds {', '.join(foreign)}, not {symbol}")
    create_time = _metrics_time(frame["create_time"], path)
    oi = _optional_decimal(frame["sum_open_interest"], "sum_open_interest", path)
    oi_value = _optional_decimal(frame["sum_open_interest_value"], "sum_open_interest_value", path)
    if (oi < 0).any() or (oi_value < 0).any():
        raise ValueError(f"negative open interest in {path}")
    oi = np.where(oi == 0.0, np.nan, oi)  # Binance's 0E-8 "no snapshot" placeholder
    oi_value = np.where(oi_value == 0.0, np.nan, oi_value)
    result = pd.DataFrame(
        {
            "create_time": create_time,
            "symbol": _repeat(symbol, len(frame)),
            "oi": oi,
            "oi_value": oi_value,
        }
    )
    result = result.drop_duplicates(ignore_index=True)
    return result.sort_values("create_time", kind="stable", ignore_index=True)


def _metrics_time(values: pd.Series, path: Path) -> pd.DatetimeIndex:
    """``create_time`` as UTC: a ``YYYY-MM-DD HH:MM:SS`` string (or an epoch, should one appear)."""

    text = values.astype(datasets.STRING).str.strip()
    if text.empty:
        return pd.DatetimeIndex([], dtype=datasets.TIMESTAMP)
    if text.str.fullmatch(r"\d+").all():
        return epoch_to_utc(text.to_numpy())
    try:
        parsed = pd.to_datetime(text, format="ISO8601", utc=True)
    except (ValueError, TypeError) as error:
        raise ValueError(f"unreadable create_time in {path}: {error}") from error
    if parsed.isna().any():
        raise ValueError(f"blank create_time in {path}")
    return pd.DatetimeIndex(parsed).as_unit("us")
