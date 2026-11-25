"""Top-40 V9 canonical 1h bars, dead-feed clipping, 8h aggregates and the V6 8h oracle (spec §5).

**Sources.** Bars come from checksum-verified Binance archives (``ArchiveStore`` status ``ok``):

1. Monthly 1h archives are the base. Every bar must open on a whole hour inside its archive's
   month; anything else refuses the build.
2. Each hour missing inside a symbol's life is filled from the daily 1h archive of its day.
   Archives the store has not resolved yet are fetched first, when ``fetch_daily`` is given.
3. What is still missing is asked of the proxy's REST klines, when a proxy is given. A symbol fapi
   no longer lists (``-1121``) keeps its holes; an unavailable proxy stops the build.

A filled hour never replaces an archive bar, and ``source`` records where each bar came from:
``"monthly"``, ``"daily"`` or ``"rest"``.

**Life.** Verified daily bars also establish the observed first and last bars, including
old settlement tails missing from monthly archives. Monthly bars always take precedence.
A daily-only life stays bounded to those verified observations when its month has not ended;
its existence does not independently certify current liveness or authorize a guessed REST tail.
The organizer must supply actual newer archive evidence for that tail.

- A symbol with an archive for the latest archived month (or the month before it, since Binance
  publishes a month's archives a few days late) may still be trading at the archive horizon,
  however early in that month its archive ends: a hole at a month's end must not end a life. Its
  life is first extended to ``end``, and the hours after its last monthly bar are filled like any
  hole, from daily archives and then REST.
- The life then ends at the last bar any source holds. Hours after that bar are not gaps: the
  contract ended, or the bar has not closed yet. A symbol whose bars stop before ``end`` needs a
  reason, a settlement or a dead feed (``early_ends``).

The gap report (``gaps.GapReport``) lists every hour missing from the monthly archives inside the
life.

**Absent daily archives.** Binance publishes a day's archives the day after. An absence the store
recorded within ``_RECHECK_DAYS`` of the archive's own day may only mean that the day was not out
yet, so every build asks for it again. An absence recorded later than that is final.

**Clipping** (spec §5, build step 4). ``clip`` drops bars at or after a settlement and the dead-feed
tail: the trailing run of zero-volume bars with ``open == high == low == close`` that a dead
contract keeps publishing (the MKR lesson). A zero-volume bar mid-life stays; the engine reads
``volume > 0`` as tradable.

**Relisted lives** (rulings R-RELISTED-LIVES, R-LIFE-NAMES). Task 7 keeps a relisted ticker's first
life plain and renames each later life ``<SYMBOL>@<YYYYMMDD>`` (its ``resumed_at`` day) in the
canonical tables. The ``oracle`` subcommand reads them as their ticker again
(``lifecycle.merge_lives``) before comparing with V6, whose 8h bars never split them.

**8h aggregates and the oracle.** ``aggregate_8h`` sums complete UTC buckets ``[00,08)``,
``[08,16)`` and ``[16,24)``. V6's ``snapshot-v6`` holds Binance's own 8h klines, so aggregating our
1h bars must reproduce it: OHLC exactly, volumes to a relative 1e-9. ``oracle_compare`` lists every
difference, and ``explain_oracle`` sorts each one into a reason. Binance's 8h kline also covers a
partial window (a listing, a delisting, a halt); our aggregate keeps complete buckets only. Such a
bucket is explained when V6's bar equals the aggregate of the partial hours we hold.

**The allowlist** (ruling R-ORACLE-ALLOWLIST). Some differences need a human's explanation:
``tournament/top40-v9/data-notes.md`` has the narrative, and ``oracle-explained.json`` beside it
holds one entry per difference. ``check_allowlist`` accepts a difference only when an entry has
its symbol, open time, field, reason and both values exactly, and a note. Anything new or changed
fails the oracle.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import gaps
from crypto_trade.tournament.v9.acquire.archives import ArchiveKey, ArchiveStore, read_kline_zip
from crypto_trade.tournament.v9.acquire.proxy import (
    INVALID_SYMBOL,
    MAX_LIMIT,
    ProxyClient,
    ProxyResponseError,
)
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.gaps import HOUR, HOUR_US, GapReport
from crypto_trade.tournament.v9.windows import utc

MONTHLY_KIND = "klines_1h_monthly"
DAILY_KIND = "klines_1h_daily"
SOURCES = ("monthly", "daily", "rest")
# The plan's two numbers (Task 6 interface): a dead-feed tail is at least this many bars long, and
# oracle volumes agree to this relative tolerance (spec §5: OHLC exact, volumes to 1e-9).
DEAD_FEED_MIN_RUN = 3
ORACLE_REL_TOL = 1e-9
BUCKET_HOURS = 8
BUCKET_US = BUCKET_HOURS * HOUR_US
BARS_8H_COLUMNS: tuple[tuple[str, str], ...] = tuple(
    spec for spec in SPECS["bars_1h"].columns if spec[0] != "source"
)
ORACLE_FIELDS = tuple(column for column, _ in BARS_8H_COLUMNS[2:])
EXACT_FIELDS = ("open", "high", "low", "close", "trades")
VOLUME_PAIRS = (("volume", "quote_volume"), ("taker_buy_volume", "taker_buy_quote_volume"))
ORACLE_ISSUES = ("value", "only_ours", "only_v6")
# Why a row of the oracle differs (``explain_oracle``, then ``adjudicate_rest``). The explained
# reasons need no note of their own:
# - partial_bucket: V6's 8h bar covers fewer than 8 hours and equals the aggregate of the hours we
#   hold;
# - v6_inconsistent: V6's row contradicts itself (a volume pair whose implied price lies outside
#   its own high-low range) while ours does not;
# - binance_8h_differs: Binance's live 8h kline equals V6's bar and its live 1h klines equal ours,
#   so each dataset mirrors Binance, whose 8h and 1h klines disagree there;
# - v6_differs_from_live: Binance's live 8h kline equals our aggregate, not V6's archived bar.
# Not explained: ours_differs_from_live (Binance's live 8h kline equals V6's bar and its live 1h
# klines aggregate to it, so our archived 1h bars are the odd one out), partial_bucket_differs,
# no_1h_bars, missing_in_v6 and unexplained.
REASONS = (
    "partial_bucket",
    "v6_inconsistent",
    "binance_8h_differs",
    "v6_differs_from_live",
    "ours_differs_from_live",
    "partial_bucket_differs",
    "no_1h_bars",
    "missing_in_v6",
    "unexplained",
)
EXPLAINED_REASONS = (
    "partial_bucket",
    "v6_inconsistent",
    "binance_8h_differs",
    "v6_differs_from_live",
)
OPEN_REASONS = ("unexplained", "partial_bucket_differs")  # what adjudicate_rest asks Binance about
# An allowlist entry for a one-sided row (a bucket only one side holds) covers the whole bucket.
BUCKET_FIELD = "bucket"
ALLOWLIST_KEYS = ("symbol", "open_time", "field", "reason", "v6", "ours", "note")
ALLOWLIST_ABOUT = (
    "Top-40 V9 oracle differences explained by hand (Task 6, ruling R-ORACLE-ALLOWLIST). The "
    "narrative is tournament/top40-v9/data-notes.md. scripts/top40v9_build.py bars and oracle "
    "accept a difference listed here with the same symbol, open_time, field, reason, v6 and ours "
    "values and a note; a new or changed difference exits 3."
)
CLIP_COLUMNS = (
    "symbol",
    "reason",
    "cut_at",
    "resume_at",
    "bars_dropped",
    "traded_bars_dropped",
)
DEAD_COLUMNS = ("symbol", "first_dead_hour", "dead_bars")

# Operational constants, not tournament rules (ruling R-TRANSPORT-CONSTANTS).
_ALIVE_LAG_MONTHS = 1  # Binance publishes a month's archives a few days into the next month
# Binance publishes a day's archives the day after: a daily archive recorded absent within
# _RECHECK_DAYS of its own day may have appeared since, so every build asks for it again.
_RECHECK_DAYS = 3
_READ_WORKERS = 8  # threads parsing archives
_VWAP_SLACK = 1e-4  # rounding slack on a volume pair's implied price, for the consistency check
_DAY_US = 24 * HOUR_US
_OPEN_END = np.iinfo(np.int64).max  # an interval without an end, in µs
_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
_KIND_DTYPES = {
    "ts": TIMESTAMP,
    "str": STRING,
    "f8": np.dtype(np.float64),
    "i8": np.dtype(np.int64),
}
_V6_COLUMNS = (
    "open_time",
    "symbol",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trade_count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
)


# --- build --------------------------------------------------------------------------------------


class DailyFetcher(Protocol):
    """Fetches daily archives into the store, as ``ArchiveStore.fetch`` does.

    With ``recheck_absent``, keys recorded ``absent`` are asked for again.
    """

    def __call__(self, keys: list[ArchiveKey], *, recheck_absent: bool) -> object: ...


def build_bars_1h(
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    proxy: ProxyClient | None,
    fetch_daily: DailyFetcher | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[pd.DataFrame, GapReport]:
    """Canonical ``bars_1h`` for ``symbols`` opening in ``[start, end)``, and its gap report.

    See the module docstring for the sources, their precedence and a symbol's life. ``start`` and
    ``end`` must lie on whole UTC hours.

    ``fetch_daily`` is called at most twice. First with the daily archives the holes need that
    the store has not resolved (neither ``ok`` nor ``absent``). Then, with ``recheck_absent``, with
    those the store recorded absent within ``_RECHECK_DAYS`` of their own day: such an absence may
    only mean that Binance had not published the day yet. Without ``fetch_daily``, only daily
    archives already in the store are read.

    A symbol with neither monthly nor verified daily bars in the window is left out. The frame
    is validated with ``datasets.validate_frame``.
    """

    say = log or _quiet
    lo, hi = _hour_bound(start, "start"), _hour_bound(end, "end")
    if hi <= lo:
        raise ValueError(f"end {hi} is not after start {lo}")
    ordered = sorted(dict.fromkeys(str(symbol) for symbol in symbols))

    monthly, latest = _read_monthly(store, ordered, _months(lo, hi), lo, hi, say)
    available = _read_available_daily(store, ordered, lo, hi, say)
    observed = dict(monthly)
    for key, frame in available.items():
        if frame.empty:
            continue
        prior = observed.get(key.symbol)
        observed[key.symbol] = (
            frame if prior is None else pd.concat([prior, frame], ignore_index=True)
        )
        latest[key.symbol] = max(latest.get(key.symbol, ""), key.period[:7])
    if not observed:
        say("no verified archive holds a bar in the window: nothing to build")
        return _empty(SPECS["bars_1h"].columns), GapReport(gaps.missing_frame([], [], []))
    for symbol in observed:
        # Monthly rows were inserted first. A conflicting daily copy never replaces them.
        observed[symbol] = (
            observed[symbol]
            .drop_duplicates(["symbol", "open_time"], keep="first")
            .sort_values("open_time", kind="stable", ignore_index=True)
        )
        monthly.setdefault(symbol, _empty(SPECS["bars_1h"].columns))
    horizon = max(latest.values())
    holes = {
        symbol: _holes(frame, latest[symbol], horizon, hi, observed=observed[symbol])
        for symbol, frame in sorted(monthly.items())
    }
    say(
        f"monthly: {sum(map(len, monthly.values()))} bars for {len(monthly)} of {len(ordered)} "
        f"symbols; latest month {horizon}; {sum(map(len, holes.values()))} hours missing from "
        f"the monthly archives inside the symbols' lives"
    )

    daily = _fill_daily(store, holes, fetch_daily, say, available=available)
    remaining = {
        symbol: np.setdiff1d(hours, _open_micros(daily.get(symbol)), assume_unique=True)
        for symbol, hours in holes.items()
    }
    rest = _fill_rest(proxy, remaining, say) if proxy is not None else {}

    pieces: list[pd.DataFrame] = []
    rows: list[pd.DataFrame] = []
    for symbol, frame in sorted(monthly.items()):
        parts = [frame, *(part[symbol] for part in (daily, rest) if symbol in part)]
        if len(parts) > 1:
            frame = pd.concat(parts, ignore_index=True)
            frame = frame.sort_values("open_time", kind="stable", ignore_index=True)
        pieces.append(frame)
        rows.append(_gap_rows(symbol, holes[symbol], frame, daily.get(symbol), rest.get(symbol)))
    bars = validate_frame("bars_1h", pd.concat(pieces, ignore_index=True))
    report = GapReport(pd.concat(rows, ignore_index=True))
    sources = bars["source"].value_counts().to_dict()
    say(
        f"built {len(bars)} bars ({', '.join(f'{k} {v}' for k, v in sorted(sources.items()))}); "
        f"{len(report.missing)} hours missing from the monthly archives, "
        f"{len(report.unfilled)} unfilled"
    )
    return bars, report


def _read_monthly(
    store: ArchiveStore,
    symbols: Sequence[str],
    periods: Sequence[str],
    lo: pd.Timestamp,
    hi: pd.Timestamp,
    say: Callable[[str], None],
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Each symbol's monthly bars in ``[lo, hi)`` (symbols with none are left out), and the
    latest month with an archive for each symbol kept."""

    keys: dict[str, list[ArchiveKey]] = {}
    for symbol in symbols:
        held = [ArchiveKey(MONTHLY_KIND, symbol, period) for period in periods]
        held = [key for key in held if store.status(key) == "ok"]
        if held:
            keys[symbol] = held
    flat = [key for held in keys.values() for key in held]
    say(f"monthly: reading {len(flat)} archives of {len(keys)} of {len(symbols)} symbols")
    frames = iter(_read_many(store, flat, "monthly"))
    monthly: dict[str, pd.DataFrame] = {}
    latest: dict[str, str] = {}
    for symbol, held in keys.items():
        frame = _window(pd.concat([next(frames) for _ in held], ignore_index=True), lo, hi)
        if not frame.empty:
            monthly[symbol] = frame
            latest[symbol] = held[-1].period
    return monthly, latest


def _read_available_daily(store, symbols, lo, hi, say):
    """Read actual verified daily evidence before inferring life bounds or planning holes."""
    wanted = set(symbols)
    first, last = lo.strftime("%Y-%m-%d"), (hi - HOUR).strftime("%Y-%m-%d")
    keys = sorted(
        key
        for key in store.available_keys(DAILY_KIND)
        if key.symbol in wanted and first <= key.period <= last
    )
    say(f"daily: reading {len(keys)} verified archives to establish observed life bounds")
    return {
        key: _window(frame, lo, hi)
        for key, frame in zip(keys, _read_many(store, keys, "daily"), strict=True)
    }


def _holes(
    frame: pd.DataFrame, period: str, horizon: str, hi: pd.Timestamp, *, observed=None
) -> np.ndarray:
    """The hours (µs) missing from one symbol's monthly ``frame`` inside its life.

    A symbol with an archive for the latest month (``horizon``) or the one before it may still be
    trading, however early that archive ends: its life is extended to ``hi`` until daily archives
    and REST say where it ends.
    """

    held = frame if observed is None else observed
    first, last = held["open_time"].iat[0], held["open_time"].iat[-1]
    if _month_gap(period, horizon) <= _ALIVE_LAG_MONTHS and _period_end(period) < hi:
        last = hi - HOUR
    life = pd.DataFrame(
        {
            "symbol": held["symbol"].iloc[[0]].reset_index(drop=True),
            "first_bar": pd.DatetimeIndex([first]),
            "last_real_bar": pd.DatetimeIndex([last]),
        }
    )
    return _micros(gaps.audit(frame, life).missing["hour"])


def _fill_daily(
    store: ArchiveStore,
    holes: Mapping[str, np.ndarray],
    fetch_daily: DailyFetcher | None,
    say: Callable[[str], None],
    *,
    available: Mapping[ArchiveKey, pd.DataFrame] | None = None,
) -> dict[str, pd.DataFrame]:
    """Bars from the daily archives at each symbol's missing hours.

    ``fetch_daily`` first gets the keys the store has not resolved. It then gets, with
    ``recheck_absent``, the keys the store recorded absent within ``_RECHECK_DAYS`` of their own
    day, whose archives may have been published since. Older absences stay final.
    """

    keys = [
        ArchiveKey(DAILY_KIND, symbol, _day(int(day) * _DAY_US))
        for symbol, hours in holes.items()
        for day in np.unique(hours // _DAY_US)
    ]
    if not keys:
        return {}
    statuses = {key: store.status(key) for key in keys}
    unresolved = [key for key in keys if statuses[key] not in ("ok", "absent")]
    absent = [key for key in keys if statuses[key] == "absent"]
    recorded = _absence_times(store, absent)
    window = pd.Timedelta(days=_RECHECK_DAYS)
    recent = [
        key
        for key in absent
        if key not in recorded or recorded[key] < _period_start(key.period) + window
    ]
    if fetch_daily is not None:
        if unresolved:
            say(
                f"daily: fetching {len(unresolved)} of the {len(keys)} daily archives the holes "
                "need"
            )
            fetch_daily(unresolved, recheck_absent=False)
        if recent:
            say(
                f"daily: asking again for {len(recent)} daily archives recorded absent within "
                f"{_RECHECK_DAYS} days of their day"
            )
            fetch_daily(recent, recheck_absent=True)
    ready = [key for key in keys if store.status(key) == "ok"]
    say(f"daily: {len(ready)} of {len(keys)} daily archives available")
    found: dict[str, list[pd.DataFrame]] = {}
    cached = dict(available or {})
    unread = [key for key in ready if key not in cached]
    cached.update(zip(unread, _read_many(store, unread, "daily"), strict=True))
    for key in ready:
        frame = cached[key]
        keep = np.isin(_micros(frame["open_time"]), holes[key.symbol])
        if keep.any():
            found.setdefault(key.symbol, []).append(frame[keep])
    return {symbol: pd.concat(parts, ignore_index=True) for symbol, parts in found.items()}


def _absence_times(
    store: ArchiveStore, keys: Sequence[ArchiveKey]
) -> dict[ArchiveKey, pd.Timestamp]:
    """When the store last recorded each of ``keys`` absent, read from the kind's index.

    That is the ``fetched_at`` of the key's latest index record, kept only while that record says
    ``absent``. Unreadable lines are skipped, and a key without a readable time is left out.
    """

    if not keys:
        return {}
    wanted = {str(key): key for key in keys}
    latest: dict[str, Mapping[str, Any]] = {}
    try:
        lines = store.index_path(DAILY_KIND).read_bytes().splitlines()
    except FileNotFoundError:
        return {}
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, Mapping) and record.get("key") in wanted:
            latest[str(record["key"])] = record
    times: dict[ArchiveKey, pd.Timestamp] = {}
    for text, record in latest.items():
        if record.get("status") != "absent":
            continue
        try:
            times[wanted[text]] = utc(str(record.get("fetched_at")))
        except (TypeError, ValueError):
            continue
    return times


def _fill_rest(
    proxy: ProxyClient, remaining: Mapping[str, np.ndarray], say: Callable[[str], None]
) -> dict[str, pd.DataFrame]:
    """Bars from the proxy's REST klines at each symbol's still-missing hours."""

    wanted = {symbol: hours for symbol, hours in remaining.items() if hours.size}
    if wanted:
        say(f"rest: {sum(map(len, wanted.values()))} hours for {len(wanted)} symbols")
    found: dict[str, pd.DataFrame] = {}
    for symbol, hours in wanted.items():
        parts: list[pd.DataFrame] = []
        try:
            for first, stop in _windows(hours):
                frame = proxy.klines(symbol, "1h", _stamp(first), _stamp(stop))
                parts.append(frame[np.isin(_micros(frame["open_time"]), hours)])
        except ProxyResponseError as error:
            if error.code != INVALID_SYMBOL:
                raise
            say(f"rest: fapi no longer lists {symbol}; {len(hours)} hours stay unfilled")
            continue
        if parts:
            frame = pd.concat(parts, ignore_index=True)
            if not frame.empty:
                found[symbol] = frame
    return found


def _windows(hours: np.ndarray) -> list[tuple[int, int]]:
    """``[first, stop)`` µs windows covering sorted ``hours``, each at most one REST page long."""

    windows: list[tuple[int, int]] = []
    position = 0
    while position < len(hours):
        first = int(hours[position])
        upto = int(np.searchsorted(hours, first + MAX_LIMIT * HOUR_US, side="left"))
        windows.append((first, int(hours[upto - 1]) + HOUR_US))
        position = upto
    return windows


def _gap_rows(
    symbol: str,
    holes: np.ndarray,
    bars: pd.DataFrame,
    daily: pd.DataFrame | None,
    rest: pd.DataFrame | None,
) -> pd.DataFrame:
    """The report rows of ``symbol``: its holes up to its last bar, with their origin."""

    last = _us(bars["open_time"].iat[-1])
    hours = holes[holes <= last]
    origin = np.full(len(hours), "", dtype=object)
    origin[np.isin(hours, _open_micros(rest))] = "rest"
    origin[np.isin(hours, _open_micros(daily))] = "daily"
    return pd.DataFrame(
        {
            "symbol": pd.array([symbol] * len(hours), dtype=STRING),
            "hour": _index(hours),
            "filled_from": pd.array(origin, dtype=STRING),
        }
    )


def _read_many(store: ArchiveStore, keys: Sequence[ArchiveKey], source: str) -> list[pd.DataFrame]:
    if len(keys) <= 1:
        return [_read_archive(store, key, source) for key in keys]
    with ThreadPoolExecutor(max_workers=min(_READ_WORKERS, len(keys))) as pool:
        return list(pool.map(lambda key: _read_archive(store, key, source), keys))


def _read_archive(store: ArchiveStore, key: ArchiveKey, source: str) -> pd.DataFrame:
    """One verified 1h archive as ``bars_1h`` rows; its bars must open on whole hours inside its
    period."""

    try:
        frame = read_kline_zip(store.path(key), key.symbol, source=source)
    except ValueError as error:
        raise ValueError(f"{key}: {error}") from error
    stamps = _micros(frame["open_time"])
    off = stamps % HOUR_US != 0
    if off.any():
        raise ValueError(
            f"{key}: a bar opens off the hour at {frame['open_time'].iloc[int(np.argmax(off))]}"
        )
    first, stop = _us(_period_start(key.period)), _us(_period_end(key.period))
    outside = (stamps < first) | (stamps >= stop)
    if outside.any():
        raise ValueError(
            f"{key}: a bar opens outside {key.period} at "
            f"{frame['open_time'].iloc[int(np.argmax(outside))]}"
        )
    return frame


# --- life, dead feed and clipping ---------------------------------------------------------------


def bar_life(bars: pd.DataFrame) -> pd.DataFrame:
    """Each symbol's first and last bar: ``symbol``, ``first_bar``, ``last_real_bar``.

    On clipped bars the last bar is the last real one; this is the ``life`` frame ``gaps.audit``
    reads.
    """

    validate_frame("bars_1h", bars)
    starts, ends = _blocks(bars["symbol"])
    times = pd.DatetimeIndex(bars["open_time"])
    return pd.DataFrame(
        {
            "symbol": bars["symbol"].iloc[starts].reset_index(drop=True),
            "first_bar": times[starts],
            "last_real_bar": times[ends - 1],
        }
    )


def dead_feed_tail(bars: pd.DataFrame, *, min_run: int = DEAD_FEED_MIN_RUN) -> pd.DataFrame:
    """Symbols whose bars end in a dead feed: ``symbol``, ``first_dead_hour``, ``dead_bars``.

    A dead bar has zero volume and ``open == high == low == close``. A symbol's dead tail is the
    trailing run of its dead bars, reported when it is at least ``min_run`` bars long. A contract
    that never traded is dead from its first bar.
    """

    validate_frame("bars_1h", bars)
    if isinstance(min_run, bool) or not isinstance(min_run, int) or min_run < 1:
        raise ValueError(f"min_run must be a positive integer, not {min_run!r}")
    if bars.empty:
        return _empty((("symbol", "str"), ("first_dead_hour", "ts"), ("dead_bars", "i8")))
    dead = (
        (bars["volume"].to_numpy() == 0.0)
        & (bars["open"].to_numpy() == bars["high"].to_numpy())
        & (bars["high"].to_numpy() == bars["low"].to_numpy())
        & (bars["low"].to_numpy() == bars["close"].to_numpy())
    )
    starts, ends = _blocks(bars["symbol"])
    live = np.where(dead, -1, np.arange(len(bars)))
    first_dead = np.maximum(np.maximum.reduceat(live, starts) + 1, starts)
    run = ends - first_dead
    flagged = run >= min_run
    return pd.DataFrame(
        {
            "symbol": bars["symbol"].iloc[starts[flagged]].reset_index(drop=True),
            "first_dead_hour": pd.DatetimeIndex(bars["open_time"])[first_dead[flagged]],
            "dead_bars": run[flagged].astype(np.int64),
        }
    )


Settlement = pd.Timestamp | Sequence[tuple[pd.Timestamp, pd.Timestamp | None]]


def clip(
    bars: pd.DataFrame, settlements: Mapping[str, Settlement], dead: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Drop each symbol's bars inside its cut intervals; return ``(bars, clip_report)``.

    The cuts come from two sources:

    - ``settlements``: per symbol, the instant its contract settled, or a list of
      ``(settled_at, resumed_at)`` intervals for a ticker that came back as a new contract
      (``resumed_at`` exclusive; ``None`` for an open end). A bar opening at or after a settlement
      goes. The bar that holds the settlement instant keeps the trades made before it.
    - ``dead``: the dead-feed tails, as ``dead_feed_tail`` returns them. Each is open-ended from
      its first dead hour.

    A settlement raises ValueError when a bar opening an hour or more after it, and before its
    resumption, has volume. Under an open-ended settlement, either the ticker trades again (a
    relisting, which needs the interval it was gone) or the settlement time is wrong. Inside an
    interval, the interval runs past the new contract's start.

    The report has one row per symbol and merged cut interval, sorted by symbol, then cut:

    - ``symbol``;
    - ``reason``: where the interval's start came from, ``"settlement"`` or ``"dead_feed"`` (a
      tie is ``"settlement"``);
    - ``cut_at`` and ``resume_at`` (NaT when open-ended);
    - ``bars_dropped`` and ``traded_bars_dropped``, the dropped bars with volume.

    A symbol with a cut but no bars gets a row with nothing dropped.
    """

    validate_frame("bars_1h", bars)
    missing = [column for column in ("symbol", "first_dead_hour") if column not in dead.columns]
    if missing:
        raise ValueError(f"dead lacks columns {missing}")
    if dead["symbol"].duplicated().any():
        raise ValueError("dead names a symbol twice")
    cuts: dict[str, list[tuple[int, int, str]]] = {}
    for symbol, value in settlements.items():
        for start, stop in _settlement_intervals(str(symbol), value):
            cuts.setdefault(str(symbol), []).append((start, stop, "settlement"))
    for symbol, stamp in zip(dead["symbol"], dead["first_dead_hour"], strict=True):
        cuts.setdefault(str(symbol), []).append((_us(utc(stamp)), _OPEN_END, "dead_feed"))

    stamps = _micros(bars["open_time"])
    traded = bars["volume"].to_numpy() > 0.0
    starts, ends = _blocks(bars["symbol"])
    blocks = {
        str(bars["symbol"].iat[start]): (int(start), int(end))
        for start, end in zip(starts, ends, strict=True)
    }
    keep = np.ones(len(bars), dtype=bool)
    rows: list[tuple[str, str, int, int, int, int]] = []
    for symbol in sorted(cuts):
        first, stop = blocks.get(symbol, (0, 0))
        times, trades = stamps[first:stop], traded[first:stop]
        for start, end, source in cuts[symbol]:
            late = trades & (times >= start + HOUR_US) & (times < end)
            if source != "settlement" or not late.any():
                continue
            traded_at = _stamp(int(times[np.argmax(late)]))
            if end == _OPEN_END:
                raise ValueError(
                    f"{symbol} trades after its settlement at {_stamp(start)} (a traded bar opens "
                    f"at {traded_at}): a relisted ticker needs the interval it was gone, "
                    "(settled_at, resumed_at)"
                )
            raise ValueError(
                f"{symbol} trades inside its settlement interval [{_stamp(start)}, {_stamp(end)}) "
                f"(a traded bar opens at {traded_at}): the interval must end where the new "
                "contract starts trading"
            )
        for start, end, reason in _merge_cuts(cuts[symbol]):
            inside = (times >= start) & (times < end)
            keep[first:stop] &= ~inside
            rows.append(
                (symbol, reason, start, end, int(inside.sum()), int((inside & trades).sum()))
            )

    clipped = validate_frame("bars_1h", bars[keep].reset_index(drop=True))
    report = pd.DataFrame(
        {
            "symbol": pd.array([row[0] for row in rows], dtype=STRING),
            "reason": pd.array([row[1] for row in rows], dtype=STRING),
            "cut_at": _index(np.array([row[2] for row in rows], dtype=np.int64)),
            "resume_at": pd.DatetimeIndex(
                [pd.NaT if row[3] == _OPEN_END else _stamp(row[3]) for row in rows],
                dtype=TIMESTAMP,
            ),
            "bars_dropped": np.array([row[4] for row in rows], dtype=np.int64),
            "traded_bars_dropped": np.array([row[5] for row in rows], dtype=np.int64),
        }
    )
    return clipped, report


def early_ends(bars: pd.DataFrame, clip_report: pd.DataFrame, *, end: pd.Timestamp) -> pd.DataFrame:
    """Symbols whose bars stop before ``end``'s last hour with nothing to explain it.

    ``bars`` are the clipped bars and ``clip_report`` is ``clip``'s report. A symbol may stop early
    only under an open-ended cut: a settlement without a resumption, or a dead-feed tail. A
    relisting interval explains a gap, not an end. Returns ``symbol`` and ``last_bar``, sorted by
    symbol; an empty frame is a pass.
    """

    last_hour = _hour_bound(end, "end") - HOUR
    life = bar_life(bars)
    open_ended = set(clip_report.loc[clip_report["resume_at"].isna(), "symbol"].astype(str))
    early = life[(life["last_real_bar"] < last_hour) & ~life["symbol"].astype(str).isin(open_ended)]
    return pd.DataFrame(
        {
            "symbol": early["symbol"].reset_index(drop=True),
            "last_bar": pd.DatetimeIndex(early["last_real_bar"]),
        }
    )


def clipped_rows(bars: pd.DataFrame, report: pd.DataFrame) -> pd.DataFrame:
    """The rows of ``bars`` that ``clip`` dropped, given its report.

    These are the rows inside each report row's ``[cut_at, resume_at)``, open-ended where
    ``resume_at`` is NaT. With them, the unclipped bars can be rebuilt from the clipped ones.
    """

    validate_frame("bars_1h", bars)
    stamps = _micros(bars["open_time"])
    starts, ends = _blocks(bars["symbol"])
    blocks = {
        str(bars["symbol"].iat[start]): (int(start), int(end))
        for start, end in zip(starts, ends, strict=True)
    }
    dropped = np.zeros(len(bars), dtype=bool)
    for row in report.itertuples():
        first, stop = blocks.get(str(row.symbol), (0, 0))
        start = _us(row.cut_at)
        end = _OPEN_END if pd.isna(row.resume_at) else _us(row.resume_at)
        times = stamps[first:stop]
        dropped[first:stop] |= (times >= start) & (times < end)
    return validate_frame("bars_1h", bars[dropped].reset_index(drop=True))


def _settlement_intervals(symbol: str, value: Settlement) -> list[tuple[int, int]]:
    """A settlement instant or a list of (settled_at, resumed_at) as µs ``[start, stop)``."""

    if isinstance(value, Sequence) and not isinstance(value, str):
        pairs = [(start, stop) for start, stop in value]
    else:
        pairs = [(value, None)]
    intervals: list[tuple[int, int]] = []
    for start, stop in pairs:
        first = _us(utc(start))
        end = _OPEN_END if stop is None else _us(utc(stop))
        if end <= first:
            raise ValueError(f"{symbol}: settlement interval ends before it starts: {pairs}")
        intervals.append((first, end))
    return intervals


def _merge_cuts(cuts: Sequence[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Overlapping or touching cuts as one, each keeping the source of its earliest start (a
    settlement before a dead tail on a tie)."""

    ordered = sorted(cuts, key=lambda cut: (cut[0], cut[2] != "settlement"))
    merged: list[tuple[int, int, str]] = []
    for start, end, source in ordered:
        if merged and start <= merged[-1][1]:
            first, last, reason = merged[-1]
            merged[-1] = (first, max(last, end), reason)
        else:
            merged.append((start, end, source))
    return merged


# --- 8h aggregates and the oracle ---------------------------------------------------------------


def aggregate_8h(bars_1h: pd.DataFrame) -> pd.DataFrame:
    """Complete 8h buckets ``[00,08)``, ``[08,16)``, ``[16,24)`` UTC of canonical 1h bars.

    A bucket is complete when it holds 8 bars. Its open is the first bar's open, its close the
    last bar's close, its high and low the extremes, and volumes and trades are summed. Columns are
    ``BARS_8H_COLUMNS`` (the 1h columns without ``source``), sorted by symbol then open time.
    """

    validate_frame("bars_1h", bars_1h)
    buckets = _aggregate(bars_1h)
    complete = buckets[buckets["hours"] == BUCKET_HOURS]
    return complete.drop(columns="hours").reset_index(drop=True)


def read_v6_bars_8h(source: Path | str, *, symbols: Collection[str] | None = None) -> pd.DataFrame:
    """V6's 8h bars (``<dir>/bars.parquet`` or the file) in the ``BARS_8H_COLUMNS`` layout.

    V6 stores ns timestamps, ``trade_count`` and ``close_time``; they become µs, ``trades`` and
    nothing. ``symbols`` restricts the read. Rows must open on 8h bucket boundaries, once each.
    """

    path = Path(source)
    if path.is_dir():
        path = path / "bars.parquet"
    if symbols is not None and not symbols:
        return _empty(BARS_8H_COLUMNS)
    filters = None if symbols is None else [("symbol", "in", sorted(map(str, symbols)))]
    frame = pd.read_parquet(path, columns=list(_V6_COLUMNS), filters=filters)
    frame = frame.rename(columns={"trade_count": "trades"})
    times = pd.DatetimeIndex(pd.to_datetime(frame["open_time"], utc=True))
    try:
        frame["open_time"] = times.as_unit("us", round_ok=False)
    except ValueError as error:
        raise ValueError(f"V6 bars {path}: an open_time has sub-µs precision") from error
    frame["symbol"] = frame["symbol"].astype(STRING)
    for column, kind in BARS_8H_COLUMNS[2:]:
        frame[column] = frame[column].astype(np.int64 if kind == "i8" else np.float64)
    frame = frame.sort_values(["symbol", "open_time"], kind="stable", ignore_index=True)
    return _check_8h(frame[[column for column, _ in BARS_8H_COLUMNS]], f"V6 bars {path}")


def oracle_compare(
    ours_8h: pd.DataFrame, v6_8h: pd.DataFrame, *, rel_tol: float = ORACLE_REL_TOL
) -> pd.DataFrame:
    """Every difference between our 8h aggregates and V6's 8h bars; an empty frame is a pass.

    Rows are compared for the symbols both frames hold, within the span both cover. ``issue`` is
    ``"value"`` (both hold the bucket and some field differs: OHLC and trades exactly, volumes
    beyond ``rel_tol`` relative), ``"only_ours"`` or ``"only_v6"``. ``fields`` lists the differing
    fields. Each field appears as ``<field>`` (ours) and ``<field>_v6``, as float64 (NaN where a
    side lacks the bucket). Sorted by symbol then open time.
    """

    if not (isinstance(rel_tol, int | float) and np.isfinite(rel_tol) and rel_tol >= 0):
        raise ValueError(f"rel_tol must be a finite number >= 0, not {rel_tol!r}")
    ours, v6 = _check_8h(ours_8h, "ours"), _check_8h(v6_8h, "V6")
    common = set(ours["symbol"]) & set(v6["symbol"])
    ours = ours[ours["symbol"].isin(common)]
    v6 = v6[v6["symbol"].isin(common)]
    if ours.empty or v6.empty:
        return _empty_oracle()
    lo = max(ours["open_time"].min(), v6["open_time"].min())
    hi = min(ours["open_time"].max(), v6["open_time"].max())
    ours = ours[(ours["open_time"] >= lo) & (ours["open_time"] <= hi)]
    v6 = v6[(v6["open_time"] >= lo) & (v6["open_time"] <= hi)]
    merged = ours.merge(
        v6, on=["symbol", "open_time"], how="outer", suffixes=("", "_v6"), indicator=True
    )
    both = (merged["_merge"] == "both").to_numpy()
    differs = np.zeros((len(merged), len(ORACLE_FIELDS)), dtype=bool)
    for position, field in enumerate(ORACLE_FIELDS):
        a = merged[field].to_numpy(dtype=np.float64)
        b = merged[f"{field}_v6"].to_numpy(dtype=np.float64)
        if field in EXACT_FIELDS:
            differs[:, position] = both & (a != b)
        else:
            differs[:, position] = both & (
                np.abs(a - b) > rel_tol * np.maximum(np.abs(a), np.abs(b))
            )
    issue = np.where(
        merged["_merge"].to_numpy() == "left_only",
        "only_ours",
        np.where(merged["_merge"].to_numpy() == "right_only", "only_v6", "value"),
    )
    flagged = ~both | differs.any(axis=1)
    rows = merged[flagged]
    fields = [
        ",".join(field for field, hit in zip(ORACLE_FIELDS, mask, strict=True) if hit)
        for mask in differs[flagged]
    ]
    result = pd.DataFrame(
        {
            "symbol": pd.array(rows["symbol"].to_numpy(dtype=object), dtype=STRING),
            "open_time": pd.DatetimeIndex(rows["open_time"]).as_unit("us"),
            "issue": pd.array(issue[flagged], dtype=STRING),
            "fields": pd.array(fields, dtype=STRING),
            **{
                name: rows[name].to_numpy(dtype=np.float64)
                for field in ORACLE_FIELDS
                for name in (field, f"{field}_v6")
            },
        }
    )
    return result.sort_values(["symbol", "open_time"], kind="stable", ignore_index=True)


def explain_oracle(
    oracle: pd.DataFrame,
    bars_1h: pd.DataFrame,
    v6_8h: pd.DataFrame,
    *,
    rel_tol: float = ORACLE_REL_TOL,
) -> pd.DataFrame:
    """``oracle`` with a ``reason`` (one of ``REASONS``) for each row.

    - ``only_v6``: ``partial_bucket`` when we hold 1 to 7 of the bucket's hours and V6's bar equals
      their aggregate (Binance's 8h kline covered a listing, a delisting or a halt);
      ``partial_bucket_differs`` when it does not; ``no_1h_bars`` when we hold none of them.
    - ``only_ours``: ``missing_in_v6``.
    - ``value``: ``v6_inconsistent`` when only volume pairs differ and, for each of them, V6's
      implied price lies outside V6's own high-low range while ours lies inside ours;
      ``unexplained`` otherwise.

    ``EXPLAINED_REASONS`` need no note of their own; every other reason does.
    """

    validate_frame("bars_1h", bars_1h)
    v6 = _check_8h(v6_8h, "V6").set_index(["symbol", "open_time"])
    reasons = np.full(len(oracle), "unexplained", dtype=object)
    issues = oracle["issue"].to_numpy(dtype=object)
    reasons[issues == "only_ours"] = "missing_in_v6"

    lone = np.flatnonzero(issues == "only_v6")
    if lone.size:
        wanted = set(oracle["symbol"].iloc[lone])
        partial = _aggregate(bars_1h[bars_1h["symbol"].isin(wanted)].reset_index(drop=True))
        partial = partial.set_index(["symbol", "open_time"])
        for position in lone:
            key = (oracle["symbol"].iat[position], oracle["open_time"].iat[position])
            if key not in partial.index:
                reasons[position] = "no_1h_bars"
                continue
            ours = partial.loc[key]
            hours = int(ours["hours"])
            if hours >= BUCKET_HOURS:
                continue  # a complete bucket missing from our aggregate: leave it unexplained
            same = _same_bar(ours, v6.loc[key], rel_tol)
            reasons[position] = "partial_bucket" if same else "partial_bucket_differs"

    for position in np.flatnonzero(issues == "value"):
        row = oracle.iloc[position]
        fields = set(str(row["fields"]).split(","))
        if fields & set(EXACT_FIELDS):
            continue
        pairs = [pair for pair in VOLUME_PAIRS if fields & set(pair)]
        if pairs and all(
            _consistent(row, pair, "") and not _consistent(row, pair, "_v6") for pair in pairs
        ):
            reasons[position] = "v6_inconsistent"
    return oracle.assign(reason=pd.array(reasons, dtype=STRING))


def adjudicate_rest(
    oracle: pd.DataFrame,
    bars_1h: pd.DataFrame,
    proxy: ProxyClient,
    *,
    rel_tol: float = ORACLE_REL_TOL,
    log: Callable[[str], None] | None = None,
) -> pd.DataFrame:
    """Settle the open rows of ``explain_oracle``'s output against Binance's live klines.

    For each row whose reason is in ``OPEN_REASONS``, the bucket's live 8h kline and live 1h klines
    are read through the proxy, and the reason becomes:

    - ``v6_differs_from_live`` when the live 8h kline equals our aggregate of the bucket;
    - ``binance_8h_differs`` when the live 8h kline equals V6's bar and the live 1h klines equal
      our bars, hour for hour;
    - ``ours_differs_from_live`` when the live 8h kline equals V6's bar and the live 1h klines
      aggregate to it but differ from our bars. Our archived bars are then the odd one out, and
      the row still needs a note.

    Any other outcome, or a symbol fapi no longer lists, keeps the reason. Only ``reason`` changes.
    """

    say = log or _quiet
    validate_frame("bars_1h", bars_1h)
    reasons = oracle["reason"].to_numpy(dtype=object).copy()
    pending = np.flatnonzero(np.isin(reasons, OPEN_REASONS))
    if not pending.size:
        return oracle
    wanted = set(oracle["symbol"].iloc[pending])
    ours_1h = bars_1h[bars_1h["symbol"].isin(wanted)].reset_index(drop=True)
    ours_8h = _aggregate(ours_1h).set_index(["symbol", "open_time"])
    by_symbol = {
        str(symbol): frame.reset_index(drop=True)
        for symbol, frame in ours_1h.groupby("symbol", sort=False, observed=True)
    }
    gone: set[str] = set()
    for position in pending:
        row = oracle.iloc[position]
        symbol, bucket = str(row["symbol"]), row["open_time"]
        if symbol in gone:
            continue
        stop = bucket + pd.Timedelta(hours=BUCKET_HOURS)
        try:
            live_8h = proxy.klines(symbol, f"{BUCKET_HOURS}h", bucket, stop)
            live_1h = proxy.klines(symbol, "1h", bucket, stop)
        except ProxyResponseError as error:
            if error.code != INVALID_SYMBOL:
                raise
            gone.add(symbol)
            say(f"adjudicate: fapi no longer lists {symbol}; its rows keep their reasons")
            continue
        if len(live_8h) != 1:
            continue
        live = live_8h.iloc[0]
        key = (symbol, bucket)
        if key in ours_8h.index and _same_bar(ours_8h.loc[key], live, rel_tol):
            reasons[position] = "v6_differs_from_live"
            continue
        theirs = pd.Series({field: row[f"{field}_v6"] for field in ORACLE_FIELDS})
        if not _same_bar(theirs, live, rel_tol):
            continue
        mine = by_symbol[symbol]
        mine = mine[(mine["open_time"] >= bucket) & (mine["open_time"] < stop)]
        if _same_hours(mine, live_1h, rel_tol):
            reasons[position] = "binance_8h_differs"
        elif not live_1h.empty and _same_bar(_aggregate(live_1h).iloc[0], theirs, rel_tol):
            reasons[position] = "ours_differs_from_live"
    settled = oracle.assign(reason=pd.array(reasons, dtype=STRING))
    say(
        "adjudicate: "
        + ", ".join(
            f"{reason} {count}"
            for reason, count in settled["reason"].iloc[pending].value_counts().sort_index().items()
        )
        + f" (of {len(pending)} open rows)"
    )
    return settled


def _same_hours(ours: pd.DataFrame, theirs: pd.DataFrame, rel_tol: float) -> bool:
    """Whether two 1h bar frames hold the same hours with the same values."""

    if (
        len(ours) != len(theirs)
        or not (_micros(ours["open_time"]) == _micros(theirs["open_time"])).all()
    ):
        return False
    return all(
        _same_bar(ours.iloc[number], theirs.iloc[number], rel_tol) for number in range(len(ours))
    )


def oracle_entries(oracle: pd.DataFrame) -> list[dict[str, Any]]:
    """The differences in ``oracle`` that need a note, as allowlist entries without notes.

    ``oracle`` is the output of ``explain_oracle`` (or ``adjudicate_rest``); rows whose reason is
    in ``EXPLAINED_REASONS`` are left out.

    - A ``value`` row gives one entry per differing field, with V6's value and ours.
    - A one-sided row gives one entry for the whole bucket, ``field`` = ``BUCKET_FIELD``. Each
      side's value is its fields as a dict, or None for the side without the bucket.

    ``open_time`` is ISO 8601 UTC. Entries are sorted by symbol, open time and field.
    """

    needs = oracle[~oracle["reason"].isin(EXPLAINED_REASONS)]
    entries: list[dict[str, Any]] = []
    for record in needs.to_dict("records"):
        base = {
            "symbol": str(record["symbol"]),
            "open_time": pd.Timestamp(record["open_time"]).isoformat(),
            "reason": str(record["reason"]),
        }
        if record["issue"] == "value":
            for field in str(record["fields"]).split(","):
                entries.append(
                    {
                        **base,
                        "field": field,
                        "v6": _number(record[f"{field}_v6"]),
                        "ours": _number(record[field]),
                    }
                )
        else:
            entries.append(
                {
                    **base,
                    "field": BUCKET_FIELD,
                    "v6": _bucket_values(record, "_v6"),
                    "ours": _bucket_values(record, ""),
                }
            )
    ordered = sorted(entries, key=lambda entry: _entry_key(entry))
    return [{key: entry[key] for key in ALLOWLIST_KEYS if key != "note"} for entry in ordered]


@dataclasses.dataclass(frozen=True, eq=False)
class AllowlistCheck:
    """How the differences that need a note fare against the allowlist.

    ``accepted`` and ``new`` hold the differences found; ``changed`` holds ``(found, listed)``
    pairs; ``stale`` holds listed entries no difference matched any more.
    """

    accepted: tuple[dict[str, Any], ...]
    new: tuple[dict[str, Any], ...]
    changed: tuple[tuple[dict[str, Any], dict[str, Any]], ...]
    stale: tuple[dict[str, Any], ...]

    @property
    def passed(self) -> bool:
        """Nothing new and nothing changed: stale entries do not fail the oracle."""

        return not self.new and not self.changed


def check_allowlist(oracle: pd.DataFrame, allowlist: Sequence[Mapping[str, Any]]) -> AllowlistCheck:
    """Check the differences in ``oracle`` that need a note against ``allowlist`` entries.

    A difference is ``accepted`` when an entry has its symbol, open time and field, the same
    reason and exactly the same ``v6`` and ``ours`` values, and a note. It is ``new`` when no
    entry has its key, or the entry has no note. It is ``changed`` when the entry's reason or a
    value differs. Entries that match no difference are ``stale``.
    """

    listed: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for entry in allowlist:
        key = _entry_key(entry)
        if key in listed:
            raise ValueError(f"the allowlist names {key} twice")
        listed[key] = entry
    accepted: list[dict[str, Any]] = []
    new: list[dict[str, Any]] = []
    changed: list[tuple[dict[str, Any], dict[str, Any]]] = []
    found_keys: set[tuple[str, str, str]] = set()
    for entry in oracle_entries(oracle):
        key = _entry_key(entry)
        found_keys.add(key)
        known = listed.get(key)
        if known is None or not str(known.get("note") or "").strip():
            new.append(entry)
        elif _same_difference(entry, known):
            accepted.append(entry)
        else:
            changed.append((entry, dict(known)))
    stale = [dict(entry) for key, entry in listed.items() if key not in found_keys]
    return AllowlistCheck(tuple(accepted), tuple(new), tuple(changed), tuple(stale))


def load_allowlist(path: Path | str) -> list[dict[str, Any]]:
    """The entries of the allowlist file at ``path``, checked, with ``open_time`` normalised.

    The file holds ``{"entries": [...]}`` (or the bare list). Each entry has exactly
    ``ALLOWLIST_KEYS``, a known field and reason, numbers or nulls for the values (field dicts for a
    bucket), and a string note. A difference listed twice is refused.
    """

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = payload.get("entries") if isinstance(payload, Mapping) else payload
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected an object with an 'entries' list")
    checked: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for number, entry in enumerate(entries):
        clean = _check_entry(entry, f"{path}: entry {number}")
        key = _entry_key(clean)
        if key in seen:
            raise ValueError(f"{path}: entry {number} repeats the difference {key}")
        seen.add(key)
        checked.append(clean)
    return checked


def write_allowlist(
    path: Path | str,
    entries: Sequence[Mapping[str, Any]],
    *,
    previous: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Write ``entries`` (``oracle_entries`` output) as the allowlist at ``path``; return them.

    An entry keeps the note of a ``previous`` entry for exactly the same difference: the same key,
    reason and values. Every other entry gets an empty note, which a human must write before it
    counts. The file has one entry per line and is replaced atomically.
    """

    notes = {_entry_key(entry): entry for entry in previous}
    written: list[dict[str, Any]] = []
    for entry in entries:
        clean = _check_entry({**entry, "note": ""}, "entry")
        old = notes.get(_entry_key(clean))
        if old is not None and _same_difference(clean, old):
            clean["note"] = str(old.get("note") or "")
        written.append(clean)
    lines = ["{", f'  "about": {json.dumps(ALLOWLIST_ABOUT)},', '  "entries": [']
    lines += [
        f"    {json.dumps(entry, allow_nan=False)}" + ("," if number < len(written) - 1 else "")
        for number, entry in enumerate(written)
    ]
    lines += ["  ]", "}"]
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.part")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return written


def _entry_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(entry["symbol"]), utc(str(entry["open_time"])).isoformat(), str(entry["field"]))


def _same_difference(found: Mapping[str, Any], listed: Mapping[str, Any]) -> bool:
    return (
        found["reason"] == listed["reason"]
        and _same_value(found["v6"], listed["v6"])
        and _same_value(found["ours"], listed["ours"])
    )


def _same_value(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, Mapping) or isinstance(b, Mapping):
        return (
            isinstance(a, Mapping)
            and isinstance(b, Mapping)
            and a.keys() == b.keys()
            and all(_same_value(a[key], b[key]) for key in a)
        )
    return float(a) == float(b)


def _number(value: Any) -> float | None:
    number = float(value)
    return None if math.isnan(number) else number


def _bucket_values(record: Mapping[str, Any], suffix: str) -> dict[str, float] | None:
    values = {field: _number(record[f"{field}{suffix}"]) for field in ORACLE_FIELDS}
    if all(value is None for value in values.values()):
        return None
    if any(value is None for value in values.values()):
        raise ValueError(f"a one-sided oracle row is half-filled: {record}")
    return values  # type: ignore[return-value]


def _check_entry(entry: Any, where: str) -> dict[str, Any]:
    if not isinstance(entry, Mapping) or set(entry) != set(ALLOWLIST_KEYS):
        keys = sorted(entry) if isinstance(entry, Mapping) else type(entry).__name__
        raise ValueError(f"{where}: needs exactly the keys {list(ALLOWLIST_KEYS)}, has {keys}")
    symbol, field, reason, note = entry["symbol"], entry["field"], entry["reason"], entry["note"]
    if not isinstance(symbol, str) or not symbol:
        raise ValueError(f"{where}: symbol {symbol!r} is not a symbol")
    if field not in (*ORACLE_FIELDS, BUCKET_FIELD):
        raise ValueError(
            f"{where}: field {field!r} is neither an oracle field nor {BUCKET_FIELD!r}"
        )
    if reason not in REASONS:
        raise ValueError(f"{where}: reason {reason!r} is not one of {REASONS}")
    if not isinstance(note, str):
        raise ValueError(f"{where}: the note must be a string")
    try:
        open_time = utc(str(entry["open_time"])).isoformat()
    except (TypeError, ValueError) as error:
        raise ValueError(f"{where}: open_time {entry['open_time']!r}: {error}") from error
    for side in ("v6", "ours"):
        _check_value(entry[side], bucket=field == BUCKET_FIELD, where=f"{where}: {side}")
    return {
        "symbol": symbol,
        "open_time": open_time,
        "field": field,
        "reason": reason,
        "v6": entry["v6"],
        "ours": entry["ours"],
        "note": note,
    }


def _check_value(value: Any, *, bucket: bool, where: str) -> None:
    if value is None:
        return
    if bucket:
        if not isinstance(value, Mapping) or set(value) != set(ORACLE_FIELDS):
            raise ValueError(f"{where}: a bucket's value is null or a dict of {ORACLE_FIELDS}")
        for item in value.values():
            _check_value(item, bucket=False, where=where)
        return
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{where}: {value!r} is not a finite number or null")


def _same_bar(ours: pd.Series, theirs: pd.Series, rel_tol: float) -> bool:
    for field in ORACLE_FIELDS:
        a, b = float(ours[field]), float(theirs[field])
        if field in EXACT_FIELDS:
            if a != b:
                return False
        elif abs(a - b) > rel_tol * max(abs(a), abs(b)):
            return False
    return True


def _consistent(row: pd.Series, pair: tuple[str, str], suffix: str) -> bool:
    """Whether the volume pair's implied price lies within the bar's own high-low range."""

    base, quote = float(row[pair[0] + suffix]), float(row[pair[1] + suffix])
    low, high = float(row["low" + suffix]), float(row["high" + suffix])
    if base == 0.0:
        return quote == 0.0
    price = quote / base
    return low * (1 - _VWAP_SLACK) <= price <= high * (1 + _VWAP_SLACK)


def _aggregate(bars: pd.DataFrame) -> pd.DataFrame:
    """Every 8h bucket of sorted canonical 1h bars, complete or not, with its bar count
    (``hours``)."""

    if bars.empty:
        return _empty((*BARS_8H_COLUMNS, ("hours", "i8")))
    codes = pd.factorize(bars["symbol"])[0]
    stamps = _micros(bars["open_time"])
    bucket = stamps - stamps % BUCKET_US
    new = np.ones(len(bars), dtype=bool)
    new[1:] = (codes[1:] != codes[:-1]) | (bucket[1:] != bucket[:-1])
    starts = np.flatnonzero(new)
    ends = np.r_[starts[1:], len(bars)]
    column = {name: bars[name].to_numpy() for name in ORACLE_FIELDS}
    data: dict[str, object] = {
        "open_time": _index(bucket[starts]),
        "symbol": bars["symbol"].iloc[starts].reset_index(drop=True),
        "open": column["open"][starts],
        "high": np.maximum.reduceat(column["high"], starts),
        "low": np.minimum.reduceat(column["low"], starts),
        "close": column["close"][ends - 1],
    }
    for name in ("volume", "quote_volume", "trades", "taker_buy_volume", "taker_buy_quote_volume"):
        data[name] = np.add.reduceat(column[name], starts)
    data["hours"] = (ends - starts).astype(np.int64)
    return pd.DataFrame(data)


def _check_8h(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    """``frame`` if it is in the ``BARS_8H_COLUMNS`` layout, sorted by (symbol, open_time) without
    repeats, on 8h bucket boundaries; else ValueError."""

    expected = [column for column, _ in BARS_8H_COLUMNS]
    if list(frame.columns) != expected:
        raise ValueError(f"{name}: columns {list(frame.columns)} are not {expected}")
    for column, kind in BARS_8H_COLUMNS:
        dtype, want = frame[column].dtype, _KIND_DTYPES[kind]
        if not (isinstance(dtype, type(want)) and dtype == want):
            raise ValueError(f"{name}: {column} is {dtype!r}, needs {want!r}")
    if frame[["symbol", "open_time"]].isna().any().any():
        raise ValueError(f"{name}: a row has no symbol or open_time")
    stamps = _micros(frame["open_time"])
    if (stamps % BUCKET_US).any():
        raise ValueError(f"{name}: a bar opens off the 00/08/16 UTC bucket boundaries")
    if len(frame) > 1:
        codes = pd.factorize(frame["symbol"], sort=True)[0]
        later = (codes[1:] > codes[:-1]) | ((codes[1:] == codes[:-1]) & (stamps[1:] > stamps[:-1]))
        if not later.all():
            raise ValueError(f"{name}: rows are not sorted by (symbol, open_time) without repeats")
    return frame


def _empty_oracle() -> pd.DataFrame:
    columns: list[tuple[str, str]] = [
        ("symbol", "str"),
        ("open_time", "ts"),
        ("issue", "str"),
        ("fields", "str"),
    ]
    columns += [(name, "f8") for field in ORACLE_FIELDS for name in (field, f"{field}_v6")]
    return _empty(tuple(columns))


# --- helpers ------------------------------------------------------------------------------------


def _quiet(message: str) -> None:
    del message


def _empty(columns: Sequence[tuple[str, str]]) -> pd.DataFrame:
    """An empty frame with canonical dtypes for (column, kind) pairs."""

    data: dict[str, object] = {}
    for column, kind in columns:
        if kind == "ts":
            data[column] = pd.DatetimeIndex([], dtype=TIMESTAMP)
        elif kind == "str":
            data[column] = pd.array([], dtype=STRING)
        else:
            data[column] = np.array(
                [], dtype={"f8": np.float64, "i8": np.int64, "bool": bool}[kind]
            )
    return pd.DataFrame(data)


def _blocks(symbols: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Start and end positions of each symbol's run in a frame sorted by symbol."""

    codes = pd.factorize(symbols)[0]
    if not len(codes):
        return np.array([], dtype=np.int64), np.array([], dtype=np.int64)
    new = np.ones(len(codes), dtype=bool)
    new[1:] = codes[1:] != codes[:-1]
    starts = np.flatnonzero(new)
    return starts, np.r_[starts[1:], len(codes)]


def _micros(values: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """UTC instants as int64 µs since the epoch."""

    index = pd.DatetimeIndex(values)
    if index.tz is None:
        raise ValueError("timestamps must be tz-aware UTC")
    return index.tz_convert("UTC").as_unit("us").asi8


def _us(stamp: pd.Timestamp) -> int:
    """A UTC instant as int64 µs since the epoch."""

    return int((stamp - _EPOCH) // pd.Timedelta(microseconds=1))


def _open_micros(frame: pd.DataFrame | None) -> np.ndarray:
    if frame is None or frame.empty:
        return np.array([], dtype=np.int64)
    return _micros(frame["open_time"])


def _index(micros: np.ndarray) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(np.asarray(micros, dtype=np.int64).view("datetime64[us]")).tz_localize(
        "UTC"
    )


def _stamp(micros: int) -> pd.Timestamp:
    return _index(np.array([micros]))[0]


def _day(micros: int) -> str:
    return _stamp(int(micros)).strftime("%Y-%m-%d")


def _hour_bound(value: str | pd.Timestamp, name: str) -> pd.Timestamp:
    stamp = utc(value)
    if stamp != stamp.floor("h"):
        raise ValueError(f"{name} {stamp} is not on a whole UTC hour")
    return stamp


def _window(frame: pd.DataFrame, lo: pd.Timestamp, hi: pd.Timestamp) -> pd.DataFrame:
    inside = (frame["open_time"] >= lo) & (frame["open_time"] < hi)
    return frame if inside.all() else frame[inside].reset_index(drop=True)


def _months(lo: pd.Timestamp, hi: pd.Timestamp) -> list[str]:
    """The ``YYYY-MM`` periods that overlap ``[lo, hi)``."""

    last = hi - pd.Timedelta(microseconds=1)
    return [
        period.strftime("%Y-%m")
        for period in pd.period_range(lo.strftime("%Y-%m"), last.strftime("%Y-%m"), freq="M")
    ]


def _period_start(period: str) -> pd.Timestamp:
    return utc(period if len(period) == 10 else f"{period}-01")


def _period_end(period: str) -> pd.Timestamp:
    start = _period_start(period)
    step = pd.Timedelta(days=1) if len(period) == 10 else pd.offsets.MonthBegin(1)
    return utc(start + step)


def _month_gap(earlier: str, later: str) -> int:
    first, second = pd.Period(earlier, freq="M"), pd.Period(later, freq="M")
    return (second.year - first.year) * 12 + second.month - first.month
