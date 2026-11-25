"""Top-40 V9 canonical funding events with mark prices (spec §4 "Funding", §5 step 5; Task 9).

The engine charges ``q * mark * rate`` at every funding event of a held symbol, in the event's
floor hour (``engine._apply_funding``). So the ``funding`` frame holds every actual event (8h, 4h
or 1h intervals) exactly once, in its floor hour, with the mark it settles at.

**Sources.**

1. Verified monthly ``fundingRate`` archives (``ArchiveStore`` status ``ok``): ``source="monthly"``.
2. The proxy's REST ``fundingRate`` for what the archives lack: ``source="rest"``. A symbol is
   *live*, so still trading when its archives stop, when one of these holds:
   - it has an archive in the horizon month (the latest archived month);
   - its last archived settlement falls within ``LIVE_SLACK`` of the end of its last archived
     month (the slack absorbs a switch such as 1h -> 4h at 21:00 -> 00:00, and a skipped
     settlement);
   - it has 1h mark klines but no funding archive at all.
   - **The tail:** the events of live symbols after the latest archived month (the horizon), up
     to ``end``. It is read in one all-symbol query while it spans at most ``BULK_TAIL_MAX``, and
     per live symbol when longer (one query would page through every contract on the exchange).
     Either way only live symbols are kept: the all-symbol answer also lists contracts that
     stopped long ago (SXPUSDT settles 0.0001 at a 0.000066 mark every 8 hours, months after its
     last archive and while fapi's klines no longer know it).
   - **Holes before the horizon,** asked per symbol:
     - the months before a symbol's first archive in which it already has 1h mark klines. Mark
       klines start with the contract, but Binance's funding archives for ICPUSDT start 16 months
       after it listed, TLMUSDT's 20 and BNXUSDT's 10;
     - the months missing between two of its archives;
     - the months after a live symbol's last archive, when that is before the horizon.

   A symbol fapi does not know (HTTP 400 with code ``-1121``) keeps its holes. An unavailable
   proxy stops the build. Without a proxy, only the archives are read. Either way, every span left
   unfilled is handed back through ``build_funding``'s ``unfilled`` list.

**Events.**

- ``hour`` is ``funding_time`` floored to the hour. Binance stamps a settlement a few milliseconds
  after the hour (``08:00:00.005``). An event ``MAX_JITTER`` or more after its hour is refused: the
  engine would charge it before it happened.
- An exact duplicate (same symbol, ``funding_time`` and rate, as when an archive repeats the next
  month's first event) is kept once, the archive's copy first. Any other two events in one
  symbol-hour are refused, so no event is charged twice.

**Intervals.** ``interval_hours`` is the number of hours since the symbol's previous event, counted
on the floor hours. An 8h -> 4h -> 1h schedule reads 8, 4 and 1, and each switch reads its actual
gap: a 1h -> 4h switch from 21:00 to 00:00 reads 3. A symbol's first event takes its archive's
``funding_interval_hours``, or ``DEFAULT_INTERVAL_HOURS`` when it comes from REST, which names no
interval. The previous event is also looked for in the month before ``start``, so a window's
intervals equal a full build's.

**Relistings** (ruling R-FUNDING-RELIST). A relisted contract's first settlement takes its
archive's interval (or the default) too, instead of the gap across the delisting (PUMPUSDT 504 h,
AIAUSDT 955 h, LITUSDT 4500 h). For each ``[settled_at, resumed_at)`` interval in ``settlements``
(Task 7's ``settlements.json``), two events are reset this way:

- the first event at or after ``resumed_at``;
- when the new contract settled before its first traded bar, the event that ends the last gap
  longer than ``RELIST_GAP`` between ``settled_at`` and that first event. AIAUSDT settled at 07:00
  and traded from 11:00.

**Marks.** ``mark_price`` is the REST ``markPrice`` when present and positive. Otherwise it is the
open of the symbol's 1h mark-price kline at ``hour`` (``build_mark_1h``), or NaN when there is no
such kline; the engine then falls back to the hour's open, or the last traded close when the
bar did not trade.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    read_funding_zip,
    read_kline_zip,
)
from crypto_trade.tournament.v9.acquire.proxy import (
    INVALID_SYMBOL,
    ProxyClient,
    ProxyResponseError,
)
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.windows import utc

MONTHLY_KIND = "funding_monthly"
MARK_KIND = "mark_1h_monthly"
SOURCES = ("monthly", "rest")
MARK_1H_COLUMNS: tuple[tuple[str, str], ...] = (
    ("open_time", "ts"),
    ("symbol", "str"),
    ("open", "f8"),
)
# The plan's interval for a first event whose archive names none (Task 9): Binance's standard
# funding interval. A data convention, not a tournament rule (ruling R-TRANSPORT-CONSTANTS).
DEFAULT_INTERVAL_HOURS = 8.0
# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_attach_mark_prices' guard that a
# funding time is a sub-second hour boundary). Binance's archives stamp settlements 0 to 47 ms
# after the hour.
MAX_JITTER = pd.Timedelta(seconds=1)
# Operational constants, not tournament rules (ruling R-TRANSPORT-CONSTANTS):
# - every settlement of an hour is on REST this long after the hour starts;
SETTLE_MARGIN = pd.Timedelta(minutes=5)
# - the longest tail read in one all-symbol query (about 4 pages a day at ~800 contracts);
BULK_TAIL_MAX = pd.Timedelta(days=62)
# - a symbol whose last archived settlement is this close to its last archived month's end was
#   still trading when its archives stop.
LIVE_SLACK = pd.Timedelta(days=1)
# - inside a relisting's settled-to-resumed interval, a gap longer than this is the gap across the
#   delisting (ruling R-FUNDING-RELIST); a schedule settles every 8 hours at most, skips included.
RELIST_GAP = pd.Timedelta(days=1)
_READ_WORKERS = 8  # threads parsing archives

_HOUR = pd.Timedelta(hours=1)
_HOUR_US = 3_600_000_000
_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
_FUNDING_COLUMNS = tuple(column for column, _ in SPECS["funding"].columns)
# The working frame: the funding columns up to the mark, then the interval the event's archive
# names (NaN for an event from REST) in place of ``interval_hours``, until that is computed.
_ARCHIVE_INTERVAL = "archive_interval"
_WORKING: tuple[tuple[str, str], ...] = (
    *SPECS["funding"].columns[:5],
    (_ARCHIVE_INTERVAL, "f8"),
    ("source", "str"),
)
_KIND_DTYPES = {"ts": TIMESTAMP, "str": STRING, "f8": np.dtype(np.float64)}

Span = tuple[pd.Timestamp, pd.Timestamp]  # [start, end)
# A symbol's settlement as Task 7's settlements.json holds it (and bars.clip takes it): one instant,
# or ``(settled_at, resumed_at or None)`` intervals for a relisted ticker.
SettlementValue = pd.Timestamp | Sequence[tuple[pd.Timestamp, pd.Timestamp | None]]
UNFILLED_REASONS = ("invalid_symbol", "no_proxy")


@dataclasses.dataclass(frozen=True)
class UnfilledSpan:
    """A span REST was meant to fill but did not: fapi does not know the symbol
    (``invalid_symbol``), or the build had no proxy (``no_proxy``). ``symbol`` is ``*`` for the
    all-symbol tail."""

    symbol: str
    start: pd.Timestamp
    end: pd.Timestamp
    reason: str


@dataclasses.dataclass(frozen=True)
class _FundingLife:
    name: str
    start: pd.Timestamp | None
    next_start: pd.Timestamp | None
    settled_at: pd.Timestamp | None
    eligible: bool | None
    reasons: str


class FundingLifeScope:
    """The already reconciled contract lives, before native funding validation.

    This is organizer input, not a ticker allowlist. First lives are left-censored: neither
    onboarding nor the first/last observed candle supplies a funding boundary. Exact approved
    settlement/resumption instants and each life's existing classification supply the scope.
    """

    def __init__(
        self,
        contracts: pd.DataFrame,
        settlements: Mapping[str, SettlementValue],
        *,
        inactive_domains=None,
    ):
        from crypto_trade.tournament.v9 import lifecycle
        from crypto_trade.tournament.v9.artifacts import digest

        validate_frame("contracts", contracts)
        if inactive_domains is not None:
            from .inactive_funding import InactiveFundingDomains

            if not isinstance(inactive_domains, InactiveFundingDomains):
                raise TypeError(
                    "inactive funding requires its independently verified domain object"
                )
        self.inactive_domains = inactive_domains
        plain = lifecycle.plain_settlements(
            {
                symbol: [(utc(value), None)]
                if isinstance(value, pd.Timestamp | str)
                else list(value)
                for symbol, value in settlements.items()
            }
        )
        mapped = lifecycle.lives_of(plain)
        rows = {str(row.symbol): row for row in contracts.itertuples(index=False)}
        tickers = {lifecycle.life_ticker(name) for name in rows}
        families = {}
        for ticker in sorted(tickers):
            versions = mapped.get(ticker)
            expected = {part.name for part in versions} if versions else {ticker}
            actual = {name for name in rows if lifecycle.life_ticker(name) == ticker}
            if actual - expected:
                raise ValueError(f"funding scope: wrong life classification for {ticker}")
            if versions is None:
                finals = [settled for settled, resumed in plain.get(ticker, ()) if resumed is None]
                versions = (
                    lifecycle.Life(ticker, ticker, None, None, finals[-1] if finals else None),
                )
            family = []
            for part in versions:
                row = rows.get(part.name)
                if row is not None and bool(row.eligible) == bool(row.reasons):
                    raise ValueError(f"funding scope: inconsistent eligibility for {part.name}")
                family.append(
                    _FundingLife(
                        part.name,
                        part.start,
                        part.end,
                        part.settled_at,
                        None if row is None else bool(row.eligible),
                        "" if row is None else str(row.reasons),
                    )
                )
            families[ticker] = tuple(family)
        self.families = MappingProxyType(families)
        self.settlements = plain
        identity = {
            ticker: [
                {
                    **dataclasses.asdict(part),
                    **{
                        field: None
                        if getattr(part, field) is None
                        else getattr(part, field).isoformat()
                        for field in ("start", "next_start", "settled_at")
                    },
                }
                for part in family
            ]
            for ticker, family in families.items()
        }
        self.identity = digest(
            dict(
                lives=identity,
                inactive=None if inactive_domains is None else inactive_domains.marker(),
            )
        )

    def filter(self, frame: pd.DataFrame, excluded: list[dict]) -> pd.DataFrame:
        """Keep exact active native-life rows; unknown identities receive no exemption."""
        keep = np.ones(len(frame), dtype=bool)
        times = _micros(frame["funding_time"])
        for ticker, positions in frame.groupby("symbol", sort=False).indices.items():
            family = self.families.get(str(ticker))
            if family is None:
                selected = frame.iloc[positions]
                if self.inactive_domains is not None and self.inactive_domains.contains(
                    str(ticker), selected["funding_time"]
                ):
                    keep[positions] = False
                    for source, group in selected.groupby("source", sort=True):
                        excluded.append(
                            dict(
                                ticker=str(ticker),
                                life=None,
                                reason="reviewed_inactive_domain",
                                classification_reasons="reference-only inactive domain",
                                source=str(source),
                                rows=len(group),
                                first=group.funding_time.min().isoformat(),
                                last=group.funding_time.max().isoformat(),
                                late_rows=int(
                                    ((group.funding_time - group.hour) >= MAX_JITTER).sum()
                                ),
                            )
                        )
                    continue
                raise ValueError(f"funding scope: no canonical life classification for {ticker}")
            positions = np.asarray(positions, dtype=np.intp)
            stamps = times[positions]
            for part in family:
                assigned = np.ones(len(positions), dtype=bool)
                if part.start is not None:
                    assigned &= stamps >= _us(part.start)
                if part.next_start is not None:
                    assigned &= stamps < _us(part.next_start)
                closed = (
                    assigned & (stamps >= _us(part.settled_at))
                    if part.settled_at is not None
                    else np.zeros(len(positions), dtype=bool)
                )
                if part.eligible is None and (assigned & ~closed).any():
                    raise ValueError(
                        f"funding scope: no canonical life classification for {part.name}"
                    )
                masks = [
                    ("settled_gap" if part.next_start is not None else "after_final", closed),
                    ("ineligible_life", assigned & ~closed & (part.eligible is False)),
                ]
                for reason, mask in masks:
                    selected = positions[mask]
                    if not len(selected):
                        continue
                    keep[selected] = False
                    rows = frame.iloc[selected]
                    for source, group in rows.groupby("source", sort=True):
                        jitter = group["funding_time"] - group["hour"]
                        excluded.append(
                            dict(
                                ticker=str(ticker),
                                life=part.name,
                                reason=reason,
                                classification_reasons=part.reasons,
                                source=str(source),
                                rows=len(group),
                                first=group["funding_time"].min().isoformat(),
                                last=group["funding_time"].max().isoformat(),
                                late_rows=int((jitter >= MAX_JITTER).sum()),
                            )
                        )
        return frame.iloc[np.flatnonzero(keep)].reset_index(drop=True)

    def rest_plan(self, spans, live, symbols, held, context, hi, bulk):
        """Use active native lives to reopen tails; archive recency is not life authority."""
        result, active = {}, set(live)
        stop = bulk[0] if bulk is not None else hi
        for ticker in symbols:
            family = self.families.get(ticker)
            if family is None:
                if self.inactive_domains is not None and ticker in self.inactive_domains.tickers:
                    active.discard(ticker)
                    continue
                # An empty response provides no identity authority. Any returned row is refused
                # by filter(), rather than being excused because its classification is absent.
                if ticker in spans:
                    result[ticker] = list(spans[ticker])
                continue
            active.discard(ticker)
            wanted = []
            frontier = _period_end(held[ticker][-1]) if held.get(ticker) else context
            for part in family:
                if not part.eligible:
                    continue
                a = max(context, part.start) if part.start is not None else context
                b = min(hi, part.settled_at) if part.settled_at is not None else hi
                if a >= b:
                    continue
                if bulk is not None and max(a, bulk[0]) < min(b, bulk[1]):
                    active.add(ticker)
                elif bulk is None and part.settled_at is None:
                    active.add(ticker)
                candidates = [*spans.get(ticker, ()), (max(frontier, a), b)]
                wanted.extend((max(left, a), min(right, b)) for left, right in candidates)
            clipped = _clip(wanted, context, stop)
            if clipped:
                result[ticker] = clipped
        return result, active


def settled_end(now: pd.Timestamp | None = None) -> pd.Timestamp:
    """The exclusive end through which every funding event has settled at ``now``: the hour after
    the last hour that began ``SETTLE_MARGIN`` or more before ``now`` (default: the clock)."""

    stamp = pd.Timestamp.now(tz="UTC").floor("us") if now is None else utc(now)
    return (stamp - SETTLE_MARGIN).floor("h") + _HOUR


def build_mark_1h(
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    log: Callable[[str], None] | None = None,
) -> pd.DataFrame:
    """The 1h mark-price opens of ``symbols`` in ``[start, end)``: ``open_time, symbol, open``.

    Read from the verified monthly ``markPriceKlines`` archives. Each kline must open on a whole
    hour inside its archive's month. Rows are sorted by ``(symbol, open_time)``, one per key.
    ``start`` and ``end`` must lie on whole UTC hours.
    """

    say = log or _quiet
    lo, hi = _bounds(start, end)
    ordered = _symbols(symbols)
    keys = [
        key
        for symbol in ordered
        for period in _months(lo, hi)
        if store.status(key := ArchiveKey(MARK_KIND, symbol, period)) == "ok"
    ]
    say(
        f"marks: reading {len(keys)} mark-price archives of "
        f"{len({key.symbol for key in keys})} of {len(ordered)} symbols"
    )
    frames = _read_many(keys, lambda key: _read_mark(store, key, lo, hi))
    frames = [frame for frame in frames if not frame.empty]
    marks = pd.concat(frames, ignore_index=True) if frames else _empty(MARK_1H_COLUMNS)
    return _check_marks(marks)


def build_funding(
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    proxy: ProxyClient | None,
    mark_1h: pd.DataFrame,
    settlements: Mapping[str, SettlementValue] | None = None,
    life_scope: FundingLifeScope | None = None,
    scope_report: dict | None = None,
    unfilled: list[UnfilledSpan] | None = None,
    log: Callable[[str], None] | None = None,
) -> pd.DataFrame:
    """Canonical ``funding`` events of ``symbols`` with ``start <= hour < end``.

    See the module docstring for the sources, intervals, relistings and marks. ``start`` and
    ``end`` must lie on whole UTC hours. ``mark_1h`` is ``build_mark_1h``'s frame (it should cover
    the window). ``settlements`` is Task 7's ``settlements.json``, as the build script's
    ``load_settlements`` reads it. Without it, a relisted contract's first settlement reads the gap
    across its delisting. Each span REST could not fill is appended to ``unfilled`` when it is
    given. The result is validated with ``datasets.validate_frame("funding", ...)``.
    """

    say = log or _quiet
    lo, hi = _bounds(start, end)
    ordered = _symbols(symbols)
    marks = _check_marks(mark_1h)
    context = _context(lo)

    held = _held(store, ordered, _months(context, hi))
    archived = _read_archives(store, held, len(ordered), say)
    horizon = _horizon(held)
    tail_lo = _period_end(horizon) if horizon is not None else context
    bulk = _bulk_span(tail_lo, hi)
    spans, live = _rest_spans(archived, held, marks, ordered, context, hi, bulk)
    if life_scope is not None:
        if not isinstance(life_scope, FundingLifeScope):
            raise TypeError("life_scope must contain canonical contract classifications")
        from crypto_trade.tournament.v9 import lifecycle

        actual = lifecycle.plain_settlements(
            {
                symbol: [(utc(value), None)]
                if isinstance(value, pd.Timestamp | str)
                else list(value)
                for symbol, value in (settlements or {}).items()
            }
        )
        if actual != life_scope.settlements:
            raise ValueError("funding scope: settlement mapping differs from the build")
        if life_scope.inactive_domains is not None:
            domain_context = life_scope.inactive_domains.body["context"]
            if (
                utc(domain_context["start"]) != lo
                or utc(domain_context["end"]) != hi
                or utc(domain_context["funding_context_start"]) != context
            ):
                raise ValueError(
                    "inactive funding domain does not match the actual fixed build window"
                )
        spans, live = life_scope.rest_plan(spans, live, ordered, held, context, hi, bulk)
    say(
        f"funding: {len(archived)} archived events of {len(held)} of {len(ordered)} symbols; "
        f"horizon {horizon or 'none'}; {len(live)} live symbols; tail [{tail_lo}, {hi}) "
        + ("in one all-symbol query" if bulk else "per symbol")
        + f"; {sum(map(len, spans.values()))} REST spans for {len(spans)} symbols"
    )

    parts = [archived]
    missing: list[UnfilledSpan] = []
    if proxy is None:
        for symbol, wanted in spans.items():
            say(f"rest: no proxy; {symbol} stays unfilled in {_describe(wanted)}")
            missing += [UnfilledSpan(symbol, a, b, UNFILLED_REASONS[1]) for a, b in wanted]
        if bulk is not None:
            say(f"rest: no proxy; the tail [{bulk[0]}, {bulk[1]}) stays unfilled")
            missing.append(UnfilledSpan("*", bulk[0], bulk[1], UNFILLED_REASONS[1]))
    else:
        parts += _fetch_spans(proxy, spans, missing, say)
        if bulk is not None:
            parts.append(
                _fetch_tail(proxy, ordered, live, bulk, say, life_scoped=life_scope is not None)
            )
    if unfilled is not None:
        unfilled.extend(missing)

    if life_scope is not None:
        excluded: list[dict] = []
        parts = [life_scope.filter(part, excluded) for part in parts]
        if scope_report is not None:
            scope_report.update(
                schema="top40-v9-canonical-funding-life-scope-v1",
                scope_sha256=life_scope.identity,
                excluded_raw_rows=excluded,
                excluded_rows=sum(row["rows"] for row in excluded),
                excluded_late_rows=sum(row["late_rows"] for row in excluded),
            )
        say(
            f"funding scope: excluded {sum(row['rows'] for row in excluded)} raw rows outside "
            "active native lives before native timing validation"
        )
    events = _merge(parts, say)
    restart = _relisting_firsts(events, settlements or {}, say)
    events["interval_hours"] = _intervals(events, restart)
    events = events[(events["hour"] >= lo) & (events["hour"] < hi)].reset_index(drop=True)
    events["mark_price"] = _attach_marks(events, marks, say)
    frame = _canonical(events)
    say(
        f"funding: {len(frame)} events of {frame['symbol'].nunique()} symbols in [{lo}, {hi}) ("
        + ", ".join(f"{k} {v}" for k, v in frame["source"].value_counts().sort_index().items())
        + f"); {int(frame['mark_price'].isna().sum())} without a mark"
    )
    return validate_frame("funding", frame)


# --- archives -----------------------------------------------------------------------------------


def archive_horizon(
    store: ArchiveStore, symbols: Sequence[str], *, start: pd.Timestamp, end: pd.Timestamp
) -> str | None:
    """The latest month (``YYYY-MM``) with a verified fundingRate archive of one of ``symbols``,
    among the months ``build_funding`` reads for ``[start, end)``; None if there is none. The REST
    tail starts after it."""

    lo, hi = _bounds(start, end)
    return _horizon(_held(store, _symbols(symbols), _months(_context(lo), hi)))


def _held(
    store: ArchiveStore, symbols: Sequence[str], periods: Sequence[str]
) -> dict[str, list[str]]:
    """Each symbol's verified fundingRate archive periods among ``periods``, ascending (symbols
    with none are left out)."""

    held: dict[str, list[str]] = {}
    for symbol in symbols:
        ok = [p for p in periods if store.status(ArchiveKey(MONTHLY_KIND, symbol, p)) == "ok"]
        if ok:
            held[symbol] = ok
    return held


def _horizon(held: Mapping[str, list[str]]) -> str | None:
    return max((periods[-1] for periods in held.values()), default=None)


def _read_archives(
    store: ArchiveStore, held: Mapping[str, list[str]], requested: int, say: Callable[[str], None]
) -> pd.DataFrame:
    """Every event in the ``held`` archives, by symbol, then month, then time."""

    keys = [ArchiveKey(MONTHLY_KIND, symbol, p) for symbol, ok in held.items() for p in ok]
    say(f"funding: reading {len(keys)} archives of {len(held)} of {requested} symbols")
    frames = _read_many(keys, lambda key: _read_funding(store, key))
    frames = [frame for frame in frames if not frame.empty]
    return pd.concat(frames, ignore_index=True) if frames else _empty(_WORKING)


def _read_funding(store: ArchiveStore, key: ArchiveKey) -> pd.DataFrame:
    try:
        frame = read_funding_zip(store.path(key), key.symbol, source=SOURCES[0])
    except ValueError as error:
        raise ValueError(f"{key}: {error}") from error
    renamed = frame.rename(columns={"interval_hours": _ARCHIVE_INTERVAL})
    return renamed[[column for column, _ in _WORKING]]


def _read_mark(
    store: ArchiveStore, key: ArchiveKey, lo: pd.Timestamp, hi: pd.Timestamp
) -> pd.DataFrame:
    """One verified mark-price archive's opens in ``[lo, hi)``; its klines must open on whole
    hours inside its month."""

    try:
        frame = read_kline_zip(store.path(key), key.symbol, source="mark")
    except ValueError as error:
        raise ValueError(f"{key}: {error}") from error
    stamps = _micros(frame["open_time"])
    off = stamps % _HOUR_US != 0
    if off.any():
        raise ValueError(
            f"{key}: a mark kline opens off the hour at "
            f"{frame['open_time'].iloc[int(np.argmax(off))]}"
        )
    first, stop = _us(_period_start(key.period)), _us(_period_end(key.period))
    outside = (stamps < first) | (stamps >= stop)
    if outside.any():
        raise ValueError(
            f"{key}: a mark kline opens outside {key.period} at "
            f"{frame['open_time'].iloc[int(np.argmax(outside))]}"
        )
    inside = (stamps >= _us(lo)) & (stamps < _us(hi))
    return frame.loc[inside, [column for column, _ in MARK_1H_COLUMNS]].reset_index(drop=True)


def _read_many(
    keys: Sequence[ArchiveKey], read: Callable[[ArchiveKey], pd.DataFrame]
) -> list[pd.DataFrame]:
    if len(keys) <= 1:
        return [read(key) for key in keys]
    with ThreadPoolExecutor(max_workers=min(_READ_WORKERS, len(keys))) as pool:
        return list(pool.map(read, keys))


# --- what REST is asked for ---------------------------------------------------------------------


def _bulk_span(tail_lo: pd.Timestamp, hi: pd.Timestamp) -> Span | None:
    """The tail, when it is short enough for one all-symbol query."""

    if tail_lo < hi and hi - tail_lo <= BULK_TAIL_MAX:
        return tail_lo, hi
    return None


def _rest_spans(
    archived: pd.DataFrame,
    held: Mapping[str, list[str]],
    marks: pd.DataFrame,
    symbols: Sequence[str],
    context: pd.Timestamp,
    hi: pd.Timestamp,
    bulk: Span | None,
) -> tuple[dict[str, list[Span]], set[str]]:
    """Per symbol, the spans of ``[context, hi)`` that REST must fill (the holes before the
    horizon, and the tail when it is not read in one all-symbol query), and the live symbols,
    whose tail is wanted (see the module docstring)."""

    first_mark = marks.groupby("symbol", sort=False)["open_time"].min().to_dict()
    last_hour = archived.groupby("symbol", sort=False)["hour"].max().to_dict()
    horizon = _horizon(held)
    stop = bulk[0] if bulk is not None else hi  # the all-symbol query reads [stop, hi)
    spans: dict[str, list[Span]] = {}
    live: set[str] = set()
    for symbol in symbols:
        periods = held.get(symbol, [])
        marked = first_mark.get(symbol)
        lead = None if marked is None else max(_month_start(marked), context)
        wanted: list[Span] = []
        if not periods:
            if lead is not None:  # a contract with marks but no archive at all
                wanted.append((lead, hi))
                live.add(symbol)
        else:
            if lead is not None and lead < _period_start(periods[0]):
                wanted.append((lead, _period_start(periods[0])))
            wanted += _missing_months(periods)
            last = periods[-1]
            settled = last_hour.get(symbol)
            late = settled is not None and settled >= _period_end(last) - LIVE_SLACK
            if last == horizon or late:  # still trading when its archives stop
                wanted.append((_period_end(last), hi))
                live.add(symbol)
        clipped = _clip(wanted, context, stop)
        if clipped:
            spans[symbol] = clipped
    return spans, live


def _missing_months(periods: Sequence[str]) -> list[Span]:
    """The runs of months missing between a symbol's first and last archived month."""

    present = {pd.Period(period, freq="M") for period in periods}
    first, last = pd.Period(periods[0], freq="M"), pd.Period(periods[-1], freq="M")
    spans: list[Span] = []
    month = first
    while month <= last:
        if month in present:
            month += 1
            continue
        run_start = month
        while month <= last and month not in present:
            month += 1
        spans.append((_period_start(str(run_start)), _period_start(str(month))))
    return spans


def _clip(spans: Sequence[Span], lo: pd.Timestamp, hi: pd.Timestamp) -> list[Span]:
    """``spans`` cut to ``[lo, hi)``, empty ones dropped and touching ones joined."""

    cut = sorted((max(a, lo), min(b, hi)) for a, b in spans)
    joined: list[Span] = []
    for a, b in cut:
        if a >= b:
            continue
        if joined and a <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], b))
        else:
            joined.append((a, b))
    return joined


def _fetch_spans(
    proxy: ProxyClient,
    spans: Mapping[str, list[Span]],
    missing: list[UnfilledSpan],
    say: Callable[[str], None],
) -> list[pd.DataFrame]:
    """REST rows for each symbol's spans. A symbol fapi answers ``400 -1121`` for keeps the rest
    of its spans unfilled (recorded in ``missing``); any other refusal raises."""

    parts: list[pd.DataFrame] = []
    for symbol, wanted in spans.items():
        for k, (a, b) in enumerate(wanted):
            try:
                frame = proxy.funding(symbol, a, b)
            except ProxyResponseError as error:
                if error.status != 400 or error.code != INVALID_SYMBOL:
                    raise
                left = wanted[k:]
                say(f"rest: fapi does not list {symbol}; it stays unfilled in {_describe(left)}")
                missing += [UnfilledSpan(symbol, s, e, UNFILLED_REASONS[0]) for s, e in left]
                break
            say(f"rest: {symbol} [{a}, {b}): {len(frame)} events")
            if not frame.empty:
                parts.append(_from_rest(frame))
    return parts


def _fetch_tail(
    proxy: ProxyClient,
    symbols: Sequence[str],
    live: set[str],
    span: Span,
    say: Callable[[str], None],
    *,
    life_scoped: bool = False,
) -> pd.DataFrame:
    """The all-symbol tail, cut to the live symbols."""

    frame = proxy.funding(None, span[0], span[1])
    kept = frame[frame["symbol"].isin(symbols if life_scoped else live)]
    say(
        f"rest: tail [{span[0]}, {span[1]}): {len(frame)} events of {frame['symbol'].nunique()} "
        f"symbols; kept {len(kept)} of {kept['symbol'].nunique()} "
        + ("requested symbols for canonical life screening" if life_scoped else "live symbols")
    )
    stale = (
        frame.iloc[:0]
        if life_scoped
        else frame[frame["symbol"].isin(symbols) & ~frame["symbol"].isin(live)]
    )
    for symbol, rows in stale.groupby("symbol", sort=True):
        say(
            f"rest: tail: dropped {len(rows)} events of {symbol}, which was not trading when its "
            f"archives stop ({rows['funding_time'].min()} .. {rows['funding_time'].max()})"
        )
    return _from_rest(kept)


def _from_rest(frame: pd.DataFrame) -> pd.DataFrame:
    """REST rows (``funding_time, symbol, rate, mark_price, source``) as working rows."""

    stamps = pd.DatetimeIndex(frame["funding_time"])
    return pd.DataFrame(
        {
            "funding_time": stamps,
            "hour": stamps.floor("h"),
            "symbol": pd.array(frame["symbol"].to_numpy(), dtype=STRING),
            "rate": frame["rate"].to_numpy(dtype=np.float64),
            "mark_price": frame["mark_price"].to_numpy(dtype=np.float64),
            _ARCHIVE_INTERVAL: np.full(len(frame), np.nan),
            "source": pd.array([SOURCES[1]] * len(frame), dtype=STRING),
        }
    )


# --- events -------------------------------------------------------------------------------------


def _merge(parts: Sequence[pd.DataFrame], say: Callable[[str], None]) -> pd.DataFrame:
    """One working frame sorted by ``(symbol, funding_time)``: exact duplicates kept once (the
    archive's copy first), anything else sharing a symbol-hour refused."""

    frame = pd.concat([part for part in parts if not part.empty] or [_empty(_WORKING)])
    frame = frame.reset_index(drop=True)
    _check_events(frame)
    priority = np.where(frame["source"].to_numpy() == SOURCES[0], 0, 1)
    codes, _ = pd.factorize(frame["symbol"], sort=True)
    order = np.lexsort((priority, _micros(frame["funding_time"]), codes))
    frame = frame.iloc[order].reset_index(drop=True)
    exact = frame.duplicated(["symbol", "funding_time", "rate"], keep="first").to_numpy()
    if exact.any():
        say(f"funding: {int(exact.sum())} exact duplicate events kept once")
        frame = frame[~exact].reset_index(drop=True)
    clash = frame.duplicated(["symbol", "hour"], keep=False).to_numpy()
    if clash.any():
        rows = frame[clash].head(6)
        listed = "; ".join(
            f"{row.symbol} {row.funding_time} rate {row.rate!r} ({row.source})"
            for row in rows.itertuples(index=False)
        )
        raise ValueError(
            f"funding: {int(clash.sum())} events share a symbol and an hour with a different "
            f"event, and each hour charges one: {listed}"
        )
    return frame


def _check_events(frame: pd.DataFrame) -> None:
    """Every event settles within ``MAX_JITTER`` of its hour, at a finite rate."""

    jitter = frame["funding_time"] - frame["hour"]
    late = (jitter >= MAX_JITTER).to_numpy()
    if late.any():
        row = frame.iloc[int(np.argmax(late))]
        raise ValueError(
            f"funding: {int(late.sum())} events settle {MAX_JITTER} or more after their hour, "
            f"first {row['symbol']} at {row['funding_time']}: the engine would charge them in "
            "their floor hour, before they happened"
        )
    rates = frame["rate"].to_numpy(dtype=np.float64)
    if not np.isfinite(rates).all():
        row = frame.iloc[int(np.argmax(~np.isfinite(rates)))]
        raise ValueError(f"funding: a non-finite rate, {row['symbol']} at {row['funding_time']}")


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_derive_missing_funding_intervals:
# the interval comes from adjacent actual events, without a schedule assumption. What changed: every
# event gets the gap to its symbol's previous event, counted on floor hours, not just the events
# REST left without one; a first event takes its archive's interval or DEFAULT_INTERVAL_HOURS, never
# the gap to the next event, which would tell a strategy when the next settlement comes; duplicate
# and symbol checks moved to _merge; vectorised over every symbol at once; a relisted contract's
# first settlement restarts like a first event, ruling R-FUNDING-RELIST).
def _intervals(events: pd.DataFrame, restart: np.ndarray) -> np.ndarray:
    """Hours since each event's previous event of its symbol, on floor hours. A symbol's first
    event, and each event in ``restart``, takes its archive's interval, or
    ``DEFAULT_INTERVAL_HOURS``."""

    if events.empty:
        return np.array([], dtype=np.float64)
    gap = _gaps(events)
    named = events[_ARCHIVE_INTERVAL].to_numpy(dtype=np.float64)
    opening = np.where(np.isfinite(named), named, DEFAULT_INTERVAL_HOURS)
    return np.where(np.isnan(gap) | restart, opening, gap)


def _gaps(events: pd.DataFrame) -> np.ndarray:
    """Hours since each event's previous event of its symbol, on floor hours; NaN for a symbol's
    first event. ``events`` is sorted by symbol, then time."""

    gap = np.full(len(events), np.nan)
    if len(events) > 1:
        codes, _ = pd.factorize(events["symbol"])
        floors = _micros(events["hour"])
        same = codes[1:] == codes[:-1]
        gap[1:] = np.where(same, np.diff(floors) / _HOUR_US, np.nan)
    return gap


def _relisting_firsts(
    events: pd.DataFrame, settlements: Mapping[str, SettlementValue], say: Callable[[str], None]
) -> np.ndarray:
    """The events that open a relisted contract (ruling R-FUNDING-RELIST, see the module
    docstring), as a mask over ``events`` (sorted by symbol, then time)."""

    restart = np.zeros(len(events), dtype=bool)
    if events.empty or not settlements:
        return restart
    symbols = events["symbol"].to_numpy()
    times = _micros(events["funding_time"])
    gap = _gaps(events)
    long = RELIST_GAP / _HOUR
    runs = {str(symbols[a]): (int(a), int(b)) for a, b in zip(*_blocks(symbols), strict=True)}
    for symbol, value in settlements.items():
        run = runs.get(str(symbol))
        if run is None:
            continue
        a, b = run
        for settled, resumed in _relistings(str(symbol), value):
            first = a + int(np.searchsorted(times[a:b], _us(resumed), side="left"))
            since = a + int(np.searchsorted(times[a:b], _us(settled), side="left"))
            window = np.arange(since, min(first, b - 1) + 1)
            opened = window[gap[window] > long]  # NaN gaps compare False
            chosen = [int(opened[-1])] if opened.size else []
            if first < b:
                chosen.append(first)
            for i in dict.fromkeys(chosen):
                restart[i] = True
                say(
                    f"relisting: {symbol} {events['funding_time'].iat[i]} opens the contract "
                    f"that resumed at {resumed}; it takes its archive's interval, not the "
                    f"{gap[i]:g} h gap"
                )
    return restart


def _relistings(symbol: str, value: SettlementValue) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """The ``(settled_at, resumed_at)`` intervals of a settlement that resumed (a relisting)."""

    if isinstance(value, pd.Timestamp | str):
        return []
    out: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for settled, resumed in value:
        if resumed is None:
            continue
        lo, hi = utc(settled), utc(resumed)
        if hi <= lo:
            raise ValueError(f"settlements: {symbol} resumes at {hi}, not after it settled at {lo}")
        out.append((lo, hi))
    return out


def _blocks(symbols: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Start and end positions of each symbol's run in an array sorted by symbol."""

    if not len(symbols):
        return np.array([], dtype=np.int64), np.array([], dtype=np.int64)
    new = np.ones(len(symbols), dtype=bool)
    new[1:] = symbols[1:] != symbols[:-1]
    starts = np.flatnonzero(new)
    return starts, np.r_[starts[1:], len(symbols)]


# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_attach_mark_prices: each event
# joins its symbol's 1h mark kline at its floor hour, many to one. What changed: a positive REST
# markPrice wins over the kline; a missing kline leaves NaN instead of failing the build; one merge
# over every symbol instead of a loop; the jitter and duplicate guards moved to _merge, the mark
# frame's to _check_marks).
def _attach_marks(
    events: pd.DataFrame, marks: pd.DataFrame, say: Callable[[str], None]
) -> np.ndarray:
    """The REST ``markPrice`` when positive, else the 1h mark open at the event's hour, else
    NaN."""

    rest = events["mark_price"].to_numpy(dtype=np.float64)
    from_rest = (events["source"].to_numpy() == SOURCES[1]) & np.isfinite(rest)
    with np.errstate(invalid="ignore"):
        from_rest &= rest > 0
    looked = events[["symbol", "hour"]].merge(
        marks.rename(columns={"open_time": "hour"}),
        on=["symbol", "hour"],
        how="left",
        validate="many_to_one",
    )["open"]
    kline = looked.to_numpy(dtype=np.float64)
    mark = np.where(from_rest, rest, kline)
    say(
        f"marks: {int(from_rest.sum())} from REST markPrice, "
        f"{int((~from_rest & np.isfinite(kline)).sum())} from the 1h mark open, "
        f"{int(np.isnan(mark).sum())} without a mark"
    )
    return mark


def _canonical(events: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "funding_time": pd.DatetimeIndex(events["funding_time"]),
            "hour": pd.DatetimeIndex(events["hour"]),
            "symbol": pd.array(events["symbol"].to_numpy(), dtype=STRING),
            "rate": events["rate"].to_numpy(dtype=np.float64),
            "mark_price": events["mark_price"].to_numpy(dtype=np.float64),
            "interval_hours": events["interval_hours"].to_numpy(dtype=np.float64),
            "source": pd.array(events["source"].to_numpy(), dtype=STRING),
        }
    )[list(_FUNDING_COLUMNS)]


# --- marks --------------------------------------------------------------------------------------


def _check_marks(marks: pd.DataFrame) -> pd.DataFrame:
    """``marks`` if it has ``build_mark_1h``'s shape: its columns and dtypes, one row per
    ``(symbol, open_time)`` on whole hours, positive opens."""

    expected = [column for column, _ in MARK_1H_COLUMNS]
    if not isinstance(marks, pd.DataFrame) or list(marks.columns) != expected:
        found = list(marks.columns) if isinstance(marks, pd.DataFrame) else type(marks).__name__
        raise ValueError(f"mark_1h: columns {found} are not {expected}")
    for column, kind in MARK_1H_COLUMNS:
        if marks[column].dtype != _KIND_DTYPES[kind]:
            raise ValueError(
                f"mark_1h: {column} is {marks[column].dtype}, not {_KIND_DTYPES[kind]}"
            )
    if marks["symbol"].isna().any() or marks["open_time"].isna().any():
        raise ValueError("mark_1h: a mark row has no symbol or no open_time")
    if (_micros(marks["open_time"]) % _HOUR_US).any():
        raise ValueError("mark_1h: a mark kline opens off the hour")
    if marks.duplicated(["symbol", "open_time"]).any():
        raise ValueError("mark_1h: two mark rows share a symbol and an hour")
    opens = marks["open"].to_numpy(dtype=np.float64)
    if not (np.isfinite(opens) & (opens > 0)).all():
        raise ValueError("mark_1h: a mark open is not a positive number")
    return marks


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
            data[column] = np.array([], dtype=_KIND_DTYPES[kind])
    return pd.DataFrame(data)


def _symbols(symbols: Sequence[str]) -> list[str]:
    if isinstance(symbols, str):
        raise TypeError("symbols must be a sequence of symbols, not one string")
    return sorted(dict.fromkeys(str(symbol) for symbol in symbols))


def _bounds(start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    lo, hi = _hour_bound(start, "start"), _hour_bound(end, "end")
    if hi <= lo:
        raise ValueError(f"end {hi} is not after start {lo}")
    return lo, hi


def _hour_bound(value: str | pd.Timestamp, name: str) -> pd.Timestamp:
    stamp = utc(value)
    if stamp != stamp.floor("h"):
        raise ValueError(f"{name} {stamp} is not on a whole UTC hour")
    return stamp


def _describe(spans: Sequence[Span]) -> str:
    return ", ".join(f"[{a}, {b})" for a, b in spans)


def _micros(values: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """UTC instants as int64 µs since the epoch."""

    index = pd.DatetimeIndex(values)
    if index.tz is None:
        raise ValueError("timestamps must be tz-aware UTC")
    return index.tz_convert("UTC").as_unit("us").asi8


def _us(stamp: pd.Timestamp) -> int:
    return int((stamp - _EPOCH) // pd.Timedelta(microseconds=1))


def _months(lo: pd.Timestamp, hi: pd.Timestamp) -> list[str]:
    """The ``YYYY-MM`` periods that overlap ``[lo, hi)``."""

    last = hi - pd.Timedelta(microseconds=1)
    return [
        period.strftime("%Y-%m")
        for period in pd.period_range(lo.strftime("%Y-%m"), last.strftime("%Y-%m"), freq="M")
    ]


def _month_start(stamp: pd.Timestamp) -> pd.Timestamp:
    return utc(stamp.strftime("%Y-%m-01"))


def _context(lo: pd.Timestamp) -> pd.Timestamp:
    """Where events are read from: the month before ``lo``'s, for each first event's previous
    event."""

    return utc(_month_start(lo) - pd.offsets.MonthBegin(1))


def _period_start(period: str) -> pd.Timestamp:
    return utc(f"{period}-01")


def _period_end(period: str) -> pd.Timestamp:
    return utc(_period_start(period) + pd.offsets.MonthBegin(1))


def blocking_long_intervals(
    events: pd.DataFrame,
    *,
    bars: pd.DataFrame | None,
    settlements: Mapping[str, SettlementValue],
) -> tuple[pd.DataFrame, list[dict[str, object]]]:
    """Long intervals retained by the existing lifecycle and snapshot rules.

    Keep original canonical funding and its intervals unchanged. The build gate only
    excludes rows that ``split_lives`` or the frozen snapshot already discard. Missing bars
    or a symbol without bars provide no exemption. A missing bar inside a life's range
    still counts: checking exact-hour bar presence would hide genuine funding outages.
    """
    from crypto_trade.tournament.v9 import lifecycle, snapshot

    long = events[events["interval_hours"] > DEFAULT_INTERVAL_HOURS].reset_index(drop=True)
    if long.empty or bars is None:
        return long, []
    validate_frame("bars_1h", bars)
    tickers = set(bars["symbol"].map(lifecycle.life_ticker))
    known = long["symbol"].map(lifecycle.life_ticker).isin(tickers)
    unknown = long[~known]
    intervals = lifecycle.plain_settlements(
        {
            symbol: [(utc(value), None)] if isinstance(value, pd.Timestamp | str) else list(value)
            for symbol, value in settlements.items()
        }
    )
    split = lifecycle.split_lives(
        {"funding": long[known].reset_index(drop=True), "bars_1h": bars}, intervals
    )
    retained = split.frames["funding"]
    before, after = snapshot._outside_lives(
        retained,
        snapshot.to_us(retained["hour"]),
        snapshot._life_bounds(split.frames["bars_1h"]),
    )

    def key(row):
        return lifecycle.life_ticker(row.symbol), row.funding_time

    reasons = {}
    kept_keys = {key(row) for row in retained.itertuples(index=False)}
    for row in long[known].itertuples(index=False):
        if key(row) not in kept_keys:
            finals = [
                settled for settled, resumed in intervals.get(key(row)[0], ()) if resumed is None
            ]
            reasons[key(row)] = (
                "after_final" if finals and row.funding_time >= finals[-1] else "settled_gap"
            )
    for mask, reason in ((before, "before_first_bar"), (after, "after_last_real_bar")):
        for row in retained[mask].itertuples(index=False):
            reasons[key(row)] = reason
    excluded = [
        {
            "symbol": row.symbol,
            "funding_time": row.funding_time.isoformat(),
            "interval_hours": float(row.interval_hours),
            "reason": reasons[key(row)],
        }
        for row in long.itertuples(index=False)
        if key(row) in reasons
    ]
    blocking = pd.concat([retained[~(before | after)], unknown], ignore_index=True)
    blocking = blocking.sort_values(["symbol", "funding_time"]).reset_index(drop=True)
    return validate_frame("funding", blocking), excluded
