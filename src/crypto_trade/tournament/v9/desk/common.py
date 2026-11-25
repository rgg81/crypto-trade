"""What the live append and the delisting detector share (Task 35): the alert record, the USDT
perpetual ticker pattern, the ban back-off, the writer lock, strict-JSON details, the schema check
of a log entry, and the content check of exchangeInfo (ruling R-EXCHANGEINFO-CONTENT-FRESHNESS).

**exchangeInfo's freshness is judged by its content, never by its ``serverTime``.** Binance serves
exchangeInfo bodies whose ``serverTime`` is days old while the symbols in them are current (seen
live on 2026-10-05: ``serverTime`` 64 h old, the 788 TRADING symbols equal to the live price
ticker's). So ``serverTime`` is recorded, and the content is compared with the price ticker read in
the same cycle: the TRADING symbols must be exactly the ticker's symbols, and the ticker's newest
price time must be recent (``TICKER_RECENCY``; the newest, because a TradFi perpetual can go half an
hour without a trade). Only the products the universe can hold are compared (fix round 2, N5): the
classification-eligible USDT perpetuals, on both sides -- a TradFi, USDC or quarterly contract never
makes exchangeInfo stale. A ticker symbol exchangeInfo does not describe is compared when its name
could be such a perpetual (a contract that settled, or a listing exchangeInfo does not show yet).
A mismatch is counted per cycle; one that lasts more than
``POLICY.live.exchange_info_mismatch_cycles`` cycles is ``STALE-EXCHANGE-INFO``. A listing or a
delisting crossing one cycle's two reads is a one-cycle mismatch, never an alert.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime
import fcntl
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.acquire.proxy import TickerPrices
from crypto_trade.tournament.v9.classification import (
    classify,
    is_eligible_usdt_perpetual,
    symbol_policy_violations,
)
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk.identifiers import validate_contract_symbol


def is_usdt_perpetual_symbol(value: object) -> bool:
    """An exact safe contract ticker; economic eligibility is checked separately."""

    try:
        validate_contract_symbol(value)
        return True
    except ValueError:
        return False


# Operational constants, not tournament rules (ruling R-TRANSPORT-CONSTANTS):
# - how long a source that answered 403 (418, or a 429 past every retry, for the CMS) is left alone;
BAN_BACKOFF = pd.Timedelta(minutes=30)
# - the price ticker's newest time may be this old: BTCUSDT trades every millisecond, and the proxy
#   caches an answer for at most a minute.
TICKER_RECENCY = pd.Timedelta(minutes=5)
# exchangeInfo's deliveryDate of a perpetual that is not settling.
PLACEHOLDER_MS = POLICY.lifecycle.perpetual_delivery_placeholder_ms
# A contract in either status is not being delisted (PENDING_TRADING: a listing).
ACTIVE_STATUSES = frozenset({"TRADING", "PENDING_TRADING"})


@dataclasses.dataclass(frozen=True)
class Alert:
    """One alert: its kind (the module's ``ALERTS``), a key it is logged once under, and details."""

    alert: str
    key: str
    detail: Mapping[str, Any]


class LiveAppendError(RuntimeError):
    """The live append did not commit. ``exit_code`` says why: 2 transient, 3 refusal."""

    exit_code = 3


class TransientError(LiveAppendError):
    """Nothing committed; a later run can succeed (proxy unavailable, a ban, a busy store)."""

    exit_code = 2


class RefusalError(LiveAppendError):
    """Nothing committed, and a human must look (the store, its base, or an answer is wrong)."""

    exit_code = 3


class UniverseDivergenceError(RefusalError):
    """UNIVERSE-DIVERGENCE: the incremental membership differs from a from-scratch rebuild."""

    def __init__(self, message: str, differences: pd.DataFrame) -> None:
        super().__init__(message)
        self.differences = differences


@dataclasses.dataclass
class Recorder:
    """What one live-append run records as it goes: alerts (new, or ``ongoing`` when their key is
    already in the incident log), dropped rows by reason, the rows each life lost after its
    settlement (``lost``: the append log keeps them, for SETTLEMENT-CONTRADICTED), skipped
    symbols, and log lines."""

    known: frozenset[str]
    say: Callable[[str], None]
    alerts: list[Alert] = dataclasses.field(default_factory=list)
    ongoing: list[Alert] = dataclasses.field(default_factory=list)
    dropped: collections.Counter = dataclasses.field(default_factory=collections.Counter)
    skipped: dict[str, str] = dataclasses.field(default_factory=dict)
    lost: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)

    def alert(self, alert: str, key: str, detail: Mapping[str, Any]) -> None:
        item = Alert(alert, key, dict(detail))
        if f"{alert}|{key}" in self.known:
            self.ongoing.append(item)
        elif not any(a.alert == alert and a.key == key for a in self.alerts):
            self.alerts.append(item)
            self.say(f"ALERT {alert} {key}: {dict(detail)}")

    def drop(self, reason: str, count: int = 1) -> None:
        if count:
            self.dropped[reason] += int(count)

    def dropped_counts(self) -> dict[str, int]:
        return {reason: int(count) for reason, count in sorted(self.dropped.items()) if count}

    def lose(self, name: str, settled_us: int, kind: str, stamps_us: Iterable[int]) -> None:
        """Rows of life ``name`` dropped as after its settlement ``settled_us``: ``kind`` is
        ``bars``, ``funding`` or ``oi``; ``stamps_us`` their times (µs)."""

        stamps = [int(stamp) for stamp in stamps_us]
        if not stamps:
            return
        lost = self.lost.setdefault(
            name, {"settled_us": int(settled_us), "bars": 0, "funding": 0, "oi": 0}
        )
        lost[kind] += len(stamps)
        lost["first_us"] = min(stamps + [lost.get("first_us", stamps[0])])
        lost["last_us"] = max(stamps + [lost.get("last_us", stamps[0])])

    def lost_payload(self) -> dict[str, dict[str, Any]]:
        """``lost`` as strict JSON, for the append log: the settlement, the counts, and the first
        and last time."""

        return {
            name: {
                "settlement": pd.Timestamp(lost["settled_us"], unit="us", tz="UTC").isoformat(),
                "bars": lost["bars"],
                "funding": lost["funding"],
                "oi": lost["oi"],
                "first": pd.Timestamp(lost["first_us"], unit="us", tz="UTC").isoformat(),
                "last": pd.Timestamp(lost["last_us"], unit="us", tz="UTC").isoformat(),
            }
            for name, lost in sorted(self.lost.items())
        }


@contextlib.contextmanager
def exclusive(lock: Path, busy: type[Exception], what: str) -> Iterator[None]:
    """Hold an exclusive lock on the file ``lock`` (created if needed), or raise ``busy``."""

    lock = Path(lock)
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy(f"another {what} holds {lock}") from None
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


def jsonable(value: Any) -> Any:
    """``value`` as strict JSON: timestamps as ISO text, NaN and infinities as null."""

    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        items = sorted(value) if isinstance(value, set | frozenset) else value
        return [jsonable(item) for item in items]
    if isinstance(value, pd.Timestamp):
        return None if value is pd.NaT else value.isoformat()
    if isinstance(value, float | np.floating):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    return value


def _is_time(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


_FIELD_TYPES: dict[str, Callable[[object], bool]] = {
    "str": lambda value: isinstance(value, str),
    "int": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "bool": lambda value: isinstance(value, bool),
    "dict": lambda value: isinstance(value, dict),
    "list": lambda value: isinstance(value, list),
    "time": _is_time,  # ISO text with a UTC offset
}


def check_fields(entry: Mapping[str, Any], fields: Mapping[str, str]) -> list[str]:
    """What is wrong with ``entry`` against ``fields`` (``{key: type}``; a type is ``str``,
    ``int``, ``bool``, ``dict``, ``list`` or ``time``, with a trailing ``?`` when null is allowed):
    one line per missing or mistyped field. Keys outside ``fields`` are allowed."""

    problems = []
    for key, kind in fields.items():
        if key not in entry:
            problems.append(f"no {key!r}")
            continue
        value = entry[key]
        if kind.endswith("?"):
            if value is None:
                continue
            kind = kind[:-1]
        if not _FIELD_TYPES[kind](value):
            problems.append(f"{key!r} is not {kind}: {value!r:.80}")
    return problems


def trading_as_before(entry: Mapping[str, Any] | None, onboard: object) -> bool:
    """R-LIVE-WINS: exchangeInfo's ``entry`` still shows a life's own contract (``onboardDate``
    equal to the life's ``onboard``) TRADING. Such a life is never skipped as settled, nor
    terminated without a notice, whatever else is known."""

    if entry is None or entry.get("status") != "TRADING" or onboard is None or pd.isna(onboard):
        return False
    value = entry.get("onboardDate")
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return pd.Timestamp(value * 1000, unit="us", tz="UTC") == pd.Timestamp(onboard)


def server_time(info: Mapping[str, Any]) -> str | None:
    """exchangeInfo's ``serverTime`` as ISO text, recorded and never judged (or None)."""

    value = info.get("serverTime")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return pd.Timestamp(value * 1000, unit="us", tz="UTC").isoformat()


def _universe_products(entries: list[Mapping[str, Any]]) -> tuple[set[str], set[str]]:
    """exchangeInfo's symbols the universe can hold (classification-eligible USDT perpetuals),
    and every other symbol it describes."""

    inside: set[str] = set()
    outside: set[str] = set()
    for entry in entries:
        symbol = entry.get("symbol")
        if not isinstance(symbol, str):
            continue
        eligible = is_usdt_perpetual_symbol(symbol) and classify(symbol, entry).eligible
        (inside if eligible else outside).add(symbol)
    return inside, outside


def content_mismatch(info: Mapping[str, Any], ticker: TickerPrices) -> dict[str, Any] | None:
    """How exchangeInfo's content disagrees with the price ticker read beside it, or None: the
    TRADING universe products against the ticker's (see the module docstring), and the newest
    price time of every symbol."""

    entries = [e for e in info.get("symbols", []) if isinstance(e, Mapping)]
    inside, outside = _universe_products(entries)
    trading = {str(e.get("symbol")) for e in entries if e.get("status") == "TRADING"} & inside
    quoted = {
        symbol
        for symbol in ticker.prices["symbol"].astype(str)
        if symbol in inside
        or (
            symbol not in outside
            and is_usdt_perpetual_symbol(symbol)
            and not symbol_policy_violations(symbol)
            and is_eligible_usdt_perpetual(symbol)
        )
    }
    problems: dict[str, Any] = {}
    if trading != quoted:
        problems["only_in_exchange_info"] = sorted(trading - quoted)[:20]
        problems["only_in_ticker"] = sorted(quoted - trading)[:20]
    newest = ticker.prices["time"].max() if len(ticker.prices) else pd.NaT
    if pd.isna(newest) or ticker.requested_at - newest > TICKER_RECENCY:
        problems["newest_price_time"] = None if pd.isna(newest) else pd.Timestamp(newest)
    return problems or None


def skew_bound(ticker: TickerPrices) -> float | None:
    """Seconds this host's clock runs ahead of Binance's, at most: ``requested_at`` minus the
    newest price time (the proxy never serves an answer across a minute boundary, so the newest
    time was Binance's clock no earlier than the request's own minute). None without prices."""

    if not len(ticker.prices):
        return None
    return (ticker.requested_at - ticker.prices["time"].max()).total_seconds()


__all__ = [
    "ACTIVE_STATUSES",
    "BAN_BACKOFF",
    "PLACEHOLDER_MS",
    "TICKER_RECENCY",
    "is_usdt_perpetual_symbol",
    "Alert",
    "LiveAppendError",
    "Recorder",
    "RefusalError",
    "TransientError",
    "UniverseDivergenceError",
    "check_fields",
    "content_mismatch",
    "exclusive",
    "jsonable",
    "server_time",
    "skew_bound",
    "trading_as_before",
]
