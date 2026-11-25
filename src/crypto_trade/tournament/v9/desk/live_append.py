# Forked from scripts/top40v6_live_append.py @ 0490bfd7 (fetch_symbols L415 and the full-rebuild
# membership check of its module docstring: exchangeInfo ∪ recently traded, filtered by the
# classification, and the incremental universe diffed against a from-scratch rebuild with exit 3.
# What changed: 1h bars instead of 8h, plus funding, OI and exchangeInfo rows, each carrying its
# first fetch time; rows are appended to the forward store and never rewritten; held symbols join
# the fetch list; the universe is V9's seasoned_membership under point-in-time exclusions).
"""The hourly live append: new 1h klines, funding, OI and exchangeInfo rows for the paper desks'
forward store (spec §5, §10; Task 35).

``append_live`` seeds the forward store from the latest frozen generation on its first run
(``forward_store.seed``), then each run appends what Binance published since the last one, all of
it through the local proxy:

- **exchangeInfo and the price ticker.** ``serverTime`` is recorded and never judged (ruling
  R-EXCHANGEINFO-CONTENT-FRESHNESS): the content is checked against the ticker read beside it
  (``common.content_mismatch``), and a mismatch lasting more than
  ``exchange_info_mismatch_cycles`` runs is ``STALE-EXCHANGE-INFO``.
- **The clock.** A bar is closed once ``close_time + CLOSED_GRACE`` has passed by this host's
  clock (Task 4). The ticker's newest price time bounds how far this clock runs ahead of Binance's
  (``common.skew_bound``); the append waits that much longer for a bar to close. A bound larger than
  the grace plus the proxy's one-minute cache proves the clock ahead: ``CLOCK-SKEW``, as is a bound
  that cannot be measured.
- **The fetch list**: exchangeInfo's TRADING USDT perpetuals ∪ every symbol with a traded bar in the
  last ``recent_traded_days`` ∪ the held symbols ∪ the benchmarks, one per exchange ticker, each
  kept only if the classification calls it eligible (held symbols and the benchmarks always).
- **1h klines** (``limit`` ≤ 1000), **funding** of every symbol in one query, and **open interest**
  (``openInterestHist`` 5m, converted by ``open_interest.from_proxy_frame`` -- the API stamps
  period ends -- and bucketed by ``aggregate_1h``; bucket h once ``h + 1h + lag`` has passed).

**Lives (R-LIFE-NAMES, R-LIFE-FROM-GAP, R-FUNDING-AFTER-FINAL).** An exchange ticker maps to its
latest life. That life's settlement is the exchangeInfo ``deliveryDate`` of its contract, else the
latest available notice revision's settlement, else -- a contract no longer TRADING -- the end of
its last traded bar. Rows at or after the settlement are not the life's: bars and OI buckets are
dropped and counted, funding goes through ``append_funding``. A new life starts only after a real
trading gap: a traded bar after ``termination_gap_days`` without one (the canonical termination
``gap``) starts ``<TICKER>@<YYYYMMDD of that first traded bar>`` (its ``resumed_at``), never a
notice alone. A life that trades again at or past its settlement without such a gap was not
settled (a cancelled or postponed delisting): it goes on as one life from that bar, the rows
between stay clipped (real terminations dominate, and dropped rows are final), and
``SETTLEMENT-CONTRADICTED`` asks for an adjudication, naming the dropped span and the bars, funding
events and OI buckets dropped there (each append log entry records them per life,
``after_settlement``). A settled life is no longer fetched unless exchangeInfo lists a newer
contract of its ticker as trading -- or still lists its own contract (the same ``onboardDate``)
as TRADING, whatever a notice said (ruling R-LIVE-WINS). So the forward rows equal what a
canonical rebuild of the same weeks keeps (``bars.clip`` at the settlement; funding outside the
life dropped), but for that accepted, alerted span.

**No-notice terminations (R-FORWARD-TERMINATION).** A life that has had no traded bar for
``termination_gap_days`` and whose end no notice explains (the canonical rule,
``lifecycle.explaining_notice``) is terminated by ``append_terminations``, as the canonical
lifecycle terminates it: a ``terminations`` row (``symbol, last_real_bar``, segment with its
``available_time``) and ``TERMINATION-WITHOUT-NOTICE`` (``TERMINATION-UNMATCHED`` when notices name
it without explaining its end), naming the gap's rows the store kept; once per life, never while
exchangeInfo shows its own contract TRADING (``SILENT-BUT-TRADING``); from then on the life is
settled where its last real bar ended.

**Point in time, never rewritten.** Each run re-fetches the last ``REVISION_OVERLAP`` of what it
already holds. A stored row that Binance now reports differently, a row that appeared late or one
that vanished is a ``REVISION`` alert, and the stored row stands. Every new row carries
``available_time``, the moment its fetch returned, in the run's segment of the forward store
(``forward_store.read_segments``); each table's added rows are in the segment too (the append-only
proof).

**Notices.** With ``notices_log``, the detector's signals and revisions join the store's
``notices``, each named for the life it falls in (R-NOTICE-LIFE), and their availability -- the
later of ``observed_at`` and ``written_at`` (R-NOTICE-WRITTEN-AT) -- its ``notices_available``.
The log is bound to the store: each append records the entry count and head it read, and every
later append refuses a log that no longer holds them, or a missing one, armed or not
(``check_notices_binding``, ``NOTICES-LOG-REWRITTEN``). A detector that is not healthy
(``delist_watch.detector_health``: no complete cycle in the last ``detector_stale_minutes``, or a
CMS outage past ``cms_outage_hours``; ruling R-DETECTOR-HEALTH) is a ``DETECTOR-STALE`` alert on
every run, so a due week never waits silently. **Armed** desks (``armed=True``) refuse instead,
as they do on a missing notices log (``DETECTOR-MISSING``).

**The universe** (``append_universe``): a week is appended at the first run past its decision time
-- and, with a notices log, after a complete detector cycle that started past it -- incrementally,
then diffed against a from-scratch rebuild; any difference is ``UniverseDivergenceError``.

**Bans.** A Binance 403 (WAF) through the proxy is a ban: a ``BAN`` incident is logged, the run
stops (exit 2), and every run before ``BAN_BACKOFF`` has passed stops before its first request. A
``-1121`` (unknown symbol) counts only with HTTP 400, and skips that symbol.

Alerts are logged in the incident log before the commit, once per key. Every entry read back from
the incident log or the notices log is checked against the schema of its kind; a malformed one is
a refusal. Exit codes (R-EXIT-CODES): 2 transient, 3 refusal, 4 new alerts written for review
(``AppendReport.exit_code``), 0 otherwise. ``append_live`` raises only ``TransientError`` and
``RefusalError``.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.acquire.archives import ArchiveKey, ArchiveStore
from crypto_trade.tournament.v9.acquire.proxy import (
    CLOSED_GRACE,
    INVALID_SYMBOL,
    ProxyClient,
    ProxyResponseError,
    ProxyUnavailableError,
    TickerPrices,
)
from crypto_trade.tournament.v9.classification import (
    UnreviewedSymbolError,
    classify,
    contracts_frame,
    exchange_index,
)
from crypto_trade.tournament.v9.datasets import (
    SPECS,
    STRING,
    TIMESTAMP,
    DatasetError,
    validate_frame,
)
from crypto_trade.tournament.v9.desk import delist_watch, forward_store
from crypto_trade.tournament.v9.desk.append_funding import (
    LifeCut,
    funding_halts,
    stage_funding,
    with_available,
)
from crypto_trade.tournament.v9.desk.append_terminations import ALERTS as TERMINATION_ALERTS
from crypto_trade.tournament.v9.desk.append_terminations import stage_terminations
from crypto_trade.tournament.v9.desk.append_universe import stage_universe
from crypto_trade.tournament.v9.desk.common import (
    ACTIVE_STATUSES,
    BAN_BACKOFF,
    PLACEHOLDER_MS,
    Alert,
    LiveAppendError,
    Recorder,
    RefusalError,
    TransientError,
    UniverseDivergenceError,
    check_fields,
    content_mismatch,
    is_usdt_perpetual_symbol,
    jsonable,
    server_time,
    skew_bound,
    trading_as_before,
)
from crypto_trade.tournament.v9.desk.forward_store import (
    INCIDENTS,
    SEGMENT_COLUMNS,
    ForwardStoreError,
    ForwardWriter,
    empty_frame,
    notices_available_frame,
    table_rows,
)
from crypto_trade.tournament.v9.funding import settled_end
from crypto_trade.tournament.v9.lifecycle import (
    LIFE_SEPARATOR,
    Notice,
    canonical_notices,
    life_name,
    life_ticker,
    notices_from_frame,
)
from crypto_trade.tournament.v9.open_interest import (
    API_HISTORY_DAYS,
    API_LABEL_OFFSET,
    ParityCheck,
    aggregate_1h,
    api_parity_check,
    from_proxy_frame,
)
from crypto_trade.tournament.v9.open_interest import (
    KIND as METRICS_KIND,
)
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule
from crypto_trade.tournament.v9.store import (
    BAR_ARRAYS,
    BENCHMARKS,
    MANIFEST,
    OI_ARRAYS,
    GenerationError,
    format_time,
    read_manifest,
    to_us,
)
from crypto_trade.tournament.v9.windows import utc

# Operational constants, not tournament rules (ruling R-TRANSPORT-CONSTANTS):
# - how much of what is stored each run fetches again, to see revisions;
REVISION_OVERLAP = pd.Timedelta(hours=3)
# - a skew bound beyond the grace plus the proxy's one-minute cache proves the clock ahead.
PROXY_CACHE = pd.Timedelta(minutes=1)
ALERTS = (
    "REVISION",
    "LATE-ROWS",
    "STALE-EXCHANGE-INFO",
    "CLOCK-SKEW",
    "FUNDING-CLASH",
    "FUNDING-HALT",
    "OI-GAP",
    "OI-PARITY",
    "UNREVIEWED-SYMBOL",
    "DETECTOR-MISSING",
    "DETECTOR-STALE",
    "SETTLEMENT-CONTRADICTED",
    *TERMINATION_ALERTS,
)
# The incident log's entries, per kind: the fields its readers rely on (N1 of fix round 2).
INCIDENT_SCHEMAS: dict[str, dict[str, str]] = {
    "alert": {"alert": "str", "key": "str", "detail": "dict", "observed_at": "time"},
    "incident": {
        "incident": "str",
        "source": "str",
        "observed_at": "time",
        "until": "time",
        "error": "str",
    },
    "freshness": {"mismatch": "int", "since": "time?", "observed_at": "time", "problems": "dict"},
}
_HOUR = pd.Timedelta(hours=1)
_US_PER_HOUR = 3_600_000_000
_BAR_FIELDS = tuple(name.removeprefix("bars/") for name in BAR_ARRAYS if name != "traded")
_OI_FIELDS = tuple(name.removeprefix("oi/") for name in OI_ARRAYS)


@dataclasses.dataclass(frozen=True)
class AppendReport:
    """What one run did. ``alerts`` are the new ones (logged in the incident log)."""

    forward_id: str
    previous_id: str
    seeded: bool
    committed: bool
    previous_end: pd.Timestamp
    end: pd.Timestamp
    oi_end: pd.Timestamp
    funding_end: pd.Timestamp
    membership_through: pd.Timestamp | None
    appended: Mapping[str, int]  # rows per dataset
    symbols_added: tuple[str, ...]
    fetched: tuple[str, ...]
    skipped: Mapping[str, str]  # symbol -> why it was not fetched (or not appended)
    dropped: Mapping[str, int]
    membership_weeks: tuple[pd.Timestamp, ...]
    universe_checked: bool
    skew_bound_seconds: float | None
    exchange_info_mismatch: int  # consecutive runs whose exchangeInfo content disagreed
    alerts: tuple[Alert, ...]
    ongoing: tuple[Alert, ...]  # raised again, already in the incident log
    recovered: tuple[str, ...]  # what an earlier writer left uncommitted, cleared

    @property
    def exit_code(self) -> int:
        return 4 if self.alerts else 0


# --------------------------------------------------------------------------------------------------
# the incident log


def _incident_problems(entry: Mapping[str, Any]) -> list[str]:
    kind = entry.get("kind")
    schema = INCIDENT_SCHEMAS.get(kind) if isinstance(kind, str) else None
    if schema is None:
        return [f"unknown kind {kind!r}"]
    return check_fields(entry, schema)


def read_incidents(root: Path) -> list[dict[str, Any]]:
    """The live append's incident log (hash-chained) of the forward store at ``root``, every
    entry checked against the schema of its kind. Raises ``RefusalError``."""

    path = Path(root) / INCIDENTS
    try:
        chain = hashchain.read_chain(path)
    except hashchain.ChainError as error:
        raise RefusalError(f"the incident log does not verify: {error}") from error
    for entry in chain:
        problems = _incident_problems(entry)
        if problems:
            raise RefusalError(
                f"{path} entry {entry['seq']} ({entry.get('kind')}) is malformed: "
                + "; ".join(problems)
            )
    return chain


def active_ban(chain: Sequence[Mapping[str, Any]], now: pd.Timestamp) -> pd.Timestamp | None:
    """When the latest ban still in force ends, or None."""

    until = [
        utc(entry["until"])
        for entry in chain
        if entry.get("kind") == "incident" and entry.get("incident") == "BAN"
    ]
    latest = max(until) if until else None
    return latest if latest is not None and latest > now else None


def _freshness_state(chain: Sequence[Mapping[str, Any]]) -> tuple[int, str | None]:
    entries = [entry for entry in chain if entry.get("kind") == "freshness"]
    if not entries:
        return 0, None
    return int(entries[-1]["mismatch"]), entries[-1]["since"]


def _log(root: Path, payloads: Sequence[Mapping[str, Any]]) -> None:
    for payload in payloads:
        problems = _incident_problems(payload)
        if problems:
            raise RefusalError(f"a malformed incident entry, not written: {'; '.join(problems)}")
    if payloads:
        hashchain.append(Path(root) / INCIDENTS, list(payloads), chain=read_incidents(root))


def _alert_payloads(record: Recorder, now: pd.Timestamp, forward_id: str) -> list[dict]:
    return [
        {
            "kind": "alert",
            "alert": alert.alert,
            "key": alert.key,
            "detail": jsonable(alert.detail),
            "observed_at": now.isoformat(),
            "forward_id": forward_id,
        }
        for alert in record.alerts
    ]


# --------------------------------------------------------------------------------------------------
# one run


def _wall_clock() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").as_unit("us")


def _quiet(message: str) -> None:
    del message


def _ms_time(value: object) -> pd.Timestamp | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return pd.Timestamp(value * 1000, unit="us", tz="UTC")


@dataclasses.dataclass
class _Run:
    writer: ForwardWriter
    record: Recorder
    now: pd.Timestamp
    clock: Callable[[], pd.Timestamp]
    mismatch: int = 0  # consecutive runs whose exchangeInfo content disagreed, after this one
    # (life, settlement, first traded bar at or after it): SETTLEMENT-CONTRADICTED, once staged
    contradictions: list[tuple[str, int, int]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _Fetched:
    """Everything one run read through the proxy, before anything is staged."""

    info: Mapping[str, Any]
    info_at: pd.Timestamp
    index: Mapping[str, Mapping[str, Any]]
    ticker: TickerPrices | None
    skew_bound: float | None
    end: pd.Timestamp
    plans: dict[str, _Plan]  # ticker -> its latest life and settlement
    bars: dict[str, tuple[pd.DataFrame, pd.Timestamp]]  # ticker -> klines, fetch time
    funding: pd.DataFrame | None
    funding_at: pd.Timestamp | None
    funding_window: tuple[pd.Timestamp, pd.Timestamp]
    oi: dict[str, tuple[pd.DataFrame, pd.Timestamp]]  # ticker -> openInterestHist, fetch time
    oi_window: tuple[pd.Timestamp, pd.Timestamp]


@dataclasses.dataclass(frozen=True)
class _Plan:
    """One ticker to fetch: its latest life in the store, that life's known settlement, its last
    traded bar, and -- a settlement the store already contradicts -- its first traded bar at or
    after the settlement."""

    ticker: str
    name: str
    settled_us: int | None
    last_traded_us: int | None
    resumed_us: int | None = None


def append_live(
    generation_root: Path,
    out_root: Path,
    *,
    proxy: ProxyClient,
    now: pd.Timestamp,
    held: Iterable[str] = (),
    notices_log: Path | None = None,
    armed: bool = False,
    check_universe: bool = False,
    rule: UniverseRule = POLICY.universe,
    clock: Callable[[], pd.Timestamp] | None = None,
    log: Callable[[str], None] | None = None,
) -> AppendReport:
    """Append to the forward store at ``out_root`` (seeded from ``generation_root`` on the first
    run) what Binance published by ``now``; commit, and report.

    ``held`` names symbols the desks hold (store names or exchange tickers): always fetched.
    ``notices_log`` is the delisting detector's log, merged into the notices; ``armed`` makes a
    missing or stale one a refusal. ``check_universe`` rebuilds the membership from scratch even
    when no week is due. ``clock`` stamps each fetch's ``available_time`` (default: the wall
    clock). Raises ``TransientError`` (exit 2) or ``RefusalError`` (exit 3,
    ``UniverseDivergenceError`` among them); either way nothing is committed.
    """

    now = utc(now)
    say = log or _quiet
    clock = clock or _wall_clock
    generation_root, out_root = Path(generation_root), Path(out_root)
    try:
        with forward_store.locked(out_root):
            return _append(
                generation_root,
                out_root,
                proxy=proxy,
                now=now,
                held=tuple(held),
                notices_log=None if notices_log is None else Path(notices_log),
                armed=armed,
                check_universe=check_universe,
                rule=rule,
                clock=clock,
                say=say,
            )
    except forward_store.StoreBusyError as error:
        raise TransientError(str(error)) from error
    except _UNTYPED as error:  # a malformed file or answer past every mapping: never untyped
        raise RefusalError(f"{type(error).__name__}: {error}") from error


# What escapes the run's own mapping: a refusal for the caller (Task 34 sees typed errors only).
_UNTYPED = (
    KeyError,
    ValueError,
    TypeError,
    IndexError,
    OSError,
    DatasetError,
    GenerationError,
    ForwardStoreError,
    hashchain.ChainError,
)


def _append(
    generation_root: Path,
    out_root: Path,
    *,
    proxy: ProxyClient,
    now: pd.Timestamp,
    held: tuple[str, ...],
    notices_log: Path | None,
    armed: bool,
    check_universe: bool,
    rule: UniverseRule,
    clock: Callable[[], pd.Timestamp],
    say: Callable[[str], None],
) -> AppendReport:
    seeded = False
    if not (out_root / MANIFEST).exists():
        try:
            forward_store.seed(generation_root, out_root, now=now)
        except (GenerationError, ForwardStoreError, OSError) as error:
            raise RefusalError(f"cannot seed {out_root}: {error}") from error
        seeded = True
        say(f"seeded the forward store {out_root} from {generation_root}")
    try:
        writer = ForwardWriter(out_root)
        _, generation_id = read_manifest(generation_root)
    except (GenerationError, ForwardStoreError) as error:
        raise RefusalError(str(error)) from error
    if writer.base != generation_id:
        raise RefusalError(
            f"BASE-MISMATCH: {out_root} was seeded from generation {writer.base}, not "
            f"{generation_id}; a new generation needs a new forward store"
        )
    for item in writer.recovered:
        say(f"cleared {item} left by a writer that did not commit")
    incidents = read_incidents(out_root)
    until = active_ban(incidents, now)
    if until is not None:
        raise TransientError(f"backing off a Binance 403 until {until}: no request sent")
    known = frozenset(
        f"{entry['alert']}|{entry['key']}" for entry in incidents if entry.get("kind") == "alert"
    )
    record = Recorder(known=known, say=say)
    run = _Run(writer=writer, record=record, now=now, clock=clock)
    detector, gate, gated = _detector(run, out_root, notices_log, armed)
    previous_id, previous_end = writer.id, writer.end
    try:
        fetched = _fetch(run, proxy, held, detector)
    except ProxyResponseError as error:
        if error.status == 403:
            ban = now + BAN_BACKOFF
            payload = {
                "kind": "incident",
                "incident": "BAN",
                "source": "proxy",
                "observed_at": now.isoformat(),
                "until": ban.isoformat(),
                "error": str(error)[:500],
            }
            _log(out_root, [payload])
            raise TransientError(
                f"BAN: Binance answered 403 ({error}); backing off until {ban}"
            ) from error
        raise RefusalError(f"an unusable answer through the proxy: {error}") from error
    except ProxyUnavailableError as error:
        raise TransientError(f"the proxy is unavailable: {error}") from error

    freshness = _freshness(run, fetched, incidents)
    staged = _stage(run, fetched, detector)
    universe = stage_universe(
        writer,
        record,
        now=now,
        contracts=staged.contracts,
        notices=staged.notices,
        available=staged.available,
        rule=rule,
        check=check_universe,
        gate=gate,
        gated=gated,
    )
    segment = dict(staged.segment)
    if universe.table is not None:
        writer.replace_table("membership", universe.table)
        segment["membership"] = universe.rows
    changed = staged.changed or bool(universe.weeks)
    _log(out_root, [*freshness, *_alert_payloads(record, now, writer.id)])  # before the commit
    committed = False
    if changed:
        meta = {
            "now": now.isoformat(),
            "fetched": sorted(plan.name for plan in fetched.plans.values()),
            "skipped": dict(sorted(record.skipped.items())),
            "dropped": record.dropped_counts(),
            "exchange_info_server_time": server_time(fetched.info),
            "skew_bound_seconds": fetched.skew_bound,
        }
        writer.commit(
            funding_end=staged.funding_end,
            membership_through=universe.through,
            segment=segment,
            meta=meta,
            at=now,
            dropped=record.dropped_counts(),
            extra=_extra(staged, detector, record),
        )
        committed = True
    appended = {
        "bars_1h": len(staged.segment["bars_1h"]),
        "funding": len(staged.segment["funding"]),
        "open_interest_1h": len(staged.segment["open_interest_1h"]),
        "contract_status": len(staged.segment["contract_status"]),
        "notices": staged.notices_added,
        "terminations": staged.terminations_added,
        "membership_weeks": len(universe.weeks),
    }
    say(
        f"{'committed' if committed else 'nothing new'}: end {writer.end}, OI {writer.oi_end}, "
        f"funding {writer.funding_end}; appended {appended}; {len(record.alerts)} new alerts"
    )
    return AppendReport(
        forward_id=writer.id,
        previous_id=previous_id,
        seeded=seeded,
        committed=committed,
        previous_end=previous_end,
        end=writer.end,
        oi_end=writer.oi_end,
        funding_end=writer.funding_end,
        membership_through=writer.membership_through,
        appended=appended,
        symbols_added=tuple(staged.symbols_added),
        fetched=tuple(sorted(plan.name for plan in fetched.plans.values())),
        skipped=dict(sorted(record.skipped.items())),
        dropped=record.dropped_counts(),
        membership_weeks=universe.weeks,
        universe_checked=universe.checked,
        skew_bound_seconds=fetched.skew_bound,
        exchange_info_mismatch=staged.mismatch,
        alerts=tuple(record.alerts),
        ongoing=tuple(record.ongoing),
        recovered=tuple(writer.recovered),
    )


# --------------------------------------------------------------------------------------------------
# the detector's log (R-NOTICE-WRITTEN-AT)


def _detector(
    run: _Run, root: Path, notices_log: Path | None, armed: bool
) -> tuple[list[dict[str, Any]] | None, pd.Timestamp | None, bool]:
    """The verified notices log, the start of its last complete cycle (the due-week gate), and
    whether the gate applies. A detector that is not healthy (R-DETECTOR-HEALTH) is a
    DETECTOR-STALE alert; armed, it is a refusal with that alert, as is a missing log."""

    def refuse(alert: str, detail: Mapping[str, Any]) -> RefusalError:
        run.record.alert(alert, f"{run.now:%Y%m%d%H}", detail)
        _log(root, _alert_payloads(run.record, run.now, run.writer.id))
        return RefusalError(f"{alert}: {dict(detail)}")

    if notices_log is None or not notices_log.exists():
        # R3-1: a store bound to a notices log refuses without it, armed or not
        check_notices_binding(run.writer.chain, [], missing=True)
        if armed:
            raise refuse("DETECTOR-MISSING", {"log": str(notices_log)})
        return None, None, False
    try:
        chain = delist_watch.read_notices_log(notices_log)
    except delist_watch.NoticesLogError as error:
        raise RefusalError(str(error)) from error
    check_notices_binding(run.writer.chain, chain)
    beats = delist_watch.cycles(chain)
    complete = [entry for entry in beats if entry.get("complete")]
    gate = max((_when(entry["started_at"]) for entry in complete), default=None)
    newest = max(complete, key=lambda entry: _when(entry["completed_at"]), default=None)
    health = delist_watch.detector_health(beats[-1] if beats else None, newest, run.now)
    if health.state != "OK":
        detail = {
            "reasons": list(health.reasons),
            "last_complete_cycle": health.last_completed_at,
            "max_minutes": POLICY.live.detector_stale_minutes,
        }
        if armed:
            raise refuse("DETECTOR-STALE", detail)
        run.record.alert("DETECTOR-STALE", f"{run.now:%Y%m%d%H}", detail)
    return chain, None if gate is None else utc(pd.Timestamp(gate)), True


def check_notices_binding(
    forward_chain: Sequence[Mapping[str, Any]],
    notices_chain: Sequence[Mapping[str, Any]],
    *,
    missing: bool = False,
) -> None:
    """R2-3: every append that read the notices log recorded its entry count and head
    (``notices_log``); each must still be a prefix of the log. An edit to lines an append already
    merged -- even one re-sealed consistently to the end, which the log's own chain cannot see --
    changes the head at that count; so does a log that is gone (``missing``, an empty chain: R3-1).
    Raises ``RefusalError``."""

    for entry in forward_chain:
        bound = entry.get("notices_log")
        if bound is None:
            continue
        count, head = int(bound["entries"]), str(bound["head"])
        if count == 0:
            held = hashchain.ZERO
        elif count <= len(notices_chain):
            held = notices_chain[count - 1]["hash"]
        else:
            held = None  # the log is shorter than what was merged
        if held != head:
            raise RefusalError(
                f"NOTICES-LOG-REWRITTEN: append-log entry {entry['seq']} merged the notices log's "
                f"first {count} entries ending in {head[:16]}; "
                + ("the log is missing" if missing else "the log no longer holds them")
            )


def _extra(
    staged: _Staged, detector: Sequence[Mapping[str, Any]] | None, record: Recorder
) -> dict[str, Any]:
    """The append log entry's own fields: the exchangeInfo rows' digest, the notices log this run
    read (``check_notices_binding``) and the rows each life lost after its settlement."""

    extra: dict[str, Any] = {"exchange_info_sha256": staged.status_sha}
    if detector is not None:
        extra["notices_log"] = {"entries": len(detector), "head": hashchain.head(detector)}
    if record.lost:
        extra["after_settlement"] = record.lost_payload()
    return extra


def _when(text: str) -> datetime.datetime:
    """A logged ISO time (schema-checked: it carries its offset), for comparisons."""

    return datetime.datetime.fromisoformat(text)


# --------------------------------------------------------------------------------------------------
# the network phase


def _fetch(
    run: _Run, proxy: ProxyClient, held: Sequence[str], detector: Sequence[Mapping] | None
) -> _Fetched:
    writer, now, record = run.writer, run.now, run.record
    info = proxy.exchange_info()
    info_at = run.clock()
    try:
        index = exchange_index(info)
    except ValueError as error:
        raise RefusalError(f"exchangeInfo is unusable: {error}") from error
    try:
        ticker = proxy.ticker_price()
    except ProxyResponseError as error:
        if error.status == 403:
            raise
        ticker = None  # the clock and the content check go unmeasured this run
    skew = None if ticker is None else skew_bound(ticker)
    margin = max(CLOSED_GRACE, pd.Timedelta(seconds=skew)) if skew is not None else CLOSED_GRACE
    if skew is None or pd.Timedelta(seconds=skew) > CLOSED_GRACE + PROXY_CACHE:
        record.alert(
            "CLOCK-SKEW",
            f"{now:%Y%m%d%H}",
            {"bound_seconds": skew, "grace_seconds": CLOSED_GRACE.total_seconds()},
        )
    end = max(writer.end, (now - margin).floor("h"))

    notices = _notices_known(writer, detector)
    plans = _fetch_list(run, index, held, notices)
    first = max(writer.start, writer.end - REVISION_OVERLAP)
    bars: dict[str, tuple[pd.DataFrame, pd.Timestamp]] = {}
    for ticker_name, plan in sorted(plans.items()):
        try:
            frame = proxy.klines(ticker_name, "1h", first, end)
        except ProxyResponseError as error:
            if error.status == 400 and error.code == INVALID_SYMBOL:
                record.skipped[plan.name] = "invalid_symbol"
                continue
            raise
        bars[ticker_name] = (frame, run.clock())
    plans = {ticker_name: plan for ticker_name, plan in plans.items() if ticker_name in bars}

    funding_first = max(writer.start, writer.funding_end - REVISION_OVERLAP)
    funding_stop = max(writer.funding_end, min(settled_end(now), end))
    funding, funding_at = None, None
    if funding_stop > funding_first and plans:
        funding = proxy.funding(None, funding_first, funding_stop)
        funding_at = run.clock()

    lag = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
    oi_stop = min(end, max(writer.oi_end, (now - _HOUR - lag).floor("h") + _HOUR))
    reach = (now - pd.Timedelta(days=API_HISTORY_DAYS)).ceil("h")
    oi_first = max(writer.start, writer.oi_end - REVISION_OVERLAP, reach)
    if writer.oi_end < reach and oi_stop > writer.oi_end:
        record.alert(
            "OI-GAP",
            format_time(writer.oi_end),
            {"from": writer.oi_end, "to": reach, "error": "openInterestHist no longer serves it"},
        )
    oi: dict[str, tuple[pd.DataFrame, pd.Timestamp]] = {}
    if oi_stop > oi_first:
        for ticker_name, plan in sorted(plans.items()):
            try:
                raw = proxy.open_interest_hist(
                    ticker_name, start=oi_first + API_LABEL_OFFSET, end=oi_stop + API_LABEL_OFFSET
                )
            except ProxyResponseError as error:
                if error.status == 400 and error.code == INVALID_SYMBOL:
                    record.skipped.setdefault(plan.name, "invalid_symbol_oi")
                    continue
                raise
            oi[ticker_name] = (raw, run.clock())
    return _Fetched(
        info=info,
        info_at=info_at,
        index=index,
        ticker=ticker,
        skew_bound=skew,
        end=end,
        plans=plans,
        bars=bars,
        funding=funding,
        funding_at=funding_at,
        funding_window=(funding_first, funding_stop),
        oi=oi,
        oi_window=(oi_first, oi_stop),
    )


def _freshness(
    run: _Run, fetched: _Fetched, incidents: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The content check of exchangeInfo (R-EXCHANGEINFO-CONTENT-FRESHNESS): the run's mismatch
    count, logged when it changes; STALE-EXCHANGE-INFO past the policy's cycles, once."""

    count, since = _freshness_state(incidents)
    run.mismatch = count
    if fetched.ticker is None:
        return []  # no evidence either way this run
    problems = content_mismatch(fetched.info, fetched.ticker)
    if problems is None:
        new_count, new_since = 0, None
    else:
        new_count, new_since = count + 1, since or run.now.isoformat()
    run.mismatch = new_count
    if problems is not None and new_count > POLICY.live.exchange_info_mismatch_cycles:
        run.record.alert(
            "STALE-EXCHANGE-INFO",
            f"since|{new_since}",
            {
                "runs": new_count,
                "since": new_since,
                "server_time": server_time(fetched.info),
                **problems,
            },
        )
    if (new_count, new_since) == (count, since):
        return []
    return [
        {
            "kind": "freshness",
            "mismatch": new_count,
            "since": new_since,
            "observed_at": run.now.isoformat(),
            "problems": jsonable(problems or {}),
        }
    ]


def _lives(names: Iterable[str]) -> dict[str, list[str]]:
    """Each ticker's lives in the store, oldest first (the plain ticker is the first life)."""

    lives: dict[str, list[str]] = {}
    for name in names:
        lives.setdefault(life_ticker(name), []).append(name)
    for ticker, group in lives.items():
        group.sort(key=lambda name: "" if name == ticker else name.split(LIFE_SEPARATOR)[1])
    return lives


def _traded_rows(writer: ForwardWriter, name: str, rows: int) -> np.ndarray:
    column = writer.column(name)
    if column is None:
        return np.zeros(0, dtype=np.int64)
    return np.flatnonzero(np.asarray(writer.arrays["traded"][:rows, column]))


def _notices_known(
    writer: ForwardWriter, detector: Sequence[Mapping] | None
) -> list[tuple[str, pd.Timestamp, pd.Timestamp | None, pd.Timestamp]]:
    """(symbol, announced_at, settlement_at, available) of every notice the store holds or the
    detector logged: the settlements a life can be cut at."""

    out = []
    stored = writer.table("notices")
    available = writer.table("notices_available")
    lookup = {
        (str(a), str(b)): pd.Timestamp(c)
        for a, b, c in zip(
            available["notice_id"], available["symbol"], available["available_time"], strict=True
        )
    }
    for row in stored.itertuples(index=False):
        when = lookup.get((str(row.notice_id), str(row.symbol)), pd.Timestamp(row.announced_at))
        settles = None if pd.isna(row.settlement_at) else pd.Timestamp(row.settlement_at)
        out.append((str(row.symbol), pd.Timestamp(row.announced_at), settles, when))
    for signal in delist_watch.notices_of(detector or ()):
        out.append((signal.symbol, signal.announced_at, signal.settlement_at, signal.available_at))
    return out


def _settlement(
    writer: ForwardWriter,
    name: str,
    entry: Mapping[str, Any] | None,
    notices: Sequence[tuple[str, pd.Timestamp, pd.Timestamp | None, pd.Timestamp]],
    now: pd.Timestamp,
    ended: Mapping[str, int] | None = None,
) -> tuple[int | None, int | None]:
    """The settlement (µs) of the life ``name`` as known now, and its last traded hour (µs).

    The settlement is the ``deliveryDate`` of exchangeInfo's contract when that contract is this
    life (onboarded no later than its last traded bar), else -- the store's ``terminations`` naming
    the life (R-FORWARD-TERMINATION) -- the end of its ``last_real_bar``, else the latest available
    notice revision naming the ticker with a settlement inside the life, else -- that contract no
    longer trading -- the end of the life's last traded bar.
    """

    start_us = int(writer.start.value // 1000)
    column = writer.column(name)
    opens = np.asarray(writer.arrays["bars/open"][: writer.rows, column])
    traded = np.flatnonzero(np.asarray(writer.arrays["traded"][: writer.rows, column]))
    present = np.flatnonzero(np.isfinite(opens))
    last_us = None if not traded.size else start_us + int(traded[-1]) * _US_PER_HOUR
    first_us = None if not present.size else start_us + int(present[0]) * _US_PER_HOUR
    onboard = None if entry is None else _ms_time(entry.get("onboardDate"))
    current = entry is not None and (
        last_us is None or onboard is None or int(onboard.value // 1000) <= last_us
    )
    if current:
        delivery = _ms_time(entry.get("deliveryDate"))  # type: ignore[union-attr]
        if delivery is not None and entry.get("deliveryDate") != PLACEHOLDER_MS:  # type: ignore[union-attr]
            when = int(delivery.value // 1000)
            if first_us is None or when > first_us:
                return when, last_us
    if ended and name in ended:  # a no-notice termination: settled where its last bar ended
        return ended[name] + _US_PER_HOUR, last_us
    ticker = life_ticker(name)
    revisions = [
        (announced, settles)
        for symbol, announced, settles, available in notices
        if life_ticker(symbol) == ticker
        and available <= now
        and (first_us is None or settles is None or int(settles.value // 1000) > first_us)
    ]
    if revisions:
        _, settles = max(revisions, key=lambda item: item[0])  # the latest revision
        if settles is not None:
            return int(settles.value // 1000), last_us
    status = None if entry is None else entry.get("status")
    if current and status not in ACTIVE_STATUSES and last_us is not None:
        return last_us + _US_PER_HOUR, last_us  # no longer trading: its life ended there
    return None, last_us


def _fetch_list(
    run: _Run,
    index: Mapping[str, Mapping[str, Any]],
    held: Sequence[str],
    notices: Sequence[tuple[str, pd.Timestamp, pd.Timestamp | None, pd.Timestamp]],
) -> dict[str, _Plan]:
    """Ticker -> plan of every ticker to fetch (see the module docstring): one store name per
    ticker, its latest life; a settled life only while a newer contract of it trades."""

    writer, record = run.writer, run.record
    lives = _lives(writer.symbols)
    tickers: set[str] = set()
    recent = writer.end - pd.Timedelta(days=POLICY.live.recent_traded_days)
    recent_from = max(0, writer.hour_row(recent))
    traded = np.asarray(writer.arrays["traded"][recent_from : writer.rows, : writer.width])
    tickers.update(life_ticker(writer.symbols[int(c)]) for c in np.flatnonzero(traded.any(axis=0)))
    for ticker, entry in index.items():
        if (
            is_usdt_perpetual_symbol(ticker)
            and entry.get("contractType") == "PERPETUAL"
            and entry.get("quoteAsset") == "USDT"
            and entry.get("status") == "TRADING"
        ):
            tickers.add(ticker)
    forced = {life_ticker(symbol) for symbol in (*held, *BENCHMARKS.values())}
    tickers |= forced
    contracts = writer.table("contracts").set_index("symbol")
    eligible = contracts["eligible"].astype(bool).to_dict()
    onboards = contracts["onboard_time"].to_dict()
    table = writer.table("terminations")
    terminated: dict[str, int] = {}  # life -> its last real bar (µs), from the terminations table
    lasts = to_us(table["last_real_bar"]).tolist()
    for symbol, last in zip(table["symbol"].astype(str), lasts, strict=True):
        terminated[symbol] = max(int(last), terminated.get(symbol, int(last)))
    plans: dict[str, _Plan] = {}
    overlap_us = int((writer.end - REVISION_OVERLAP).value // 1000)
    for ticker in sorted(tickers):
        group = lives.get(ticker)
        name = group[-1] if group else ticker
        entry = index.get(ticker)
        settled_us, last_us = (
            _settlement(writer, name, entry, notices, run.now, terminated)
            if group
            else (None, None)
        )
        resumed_us = None
        if settled_us is not None and last_us is not None and last_us >= settled_us:
            resumed_us = _first_traded(writer, name, settled_us)  # it traded on: one life
            run.contradictions.append((name, settled_us, resumed_us))
        if settled_us is not None and settled_us <= overlap_us and resumed_us is None:
            newer = (
                entry is not None
                and entry.get("status") == "TRADING"
                and last_us is not None
                and (_ms_time(entry.get("onboardDate")) or pd.Timestamp(0, tz="UTC")).value // 1000
                > last_us
            )
            if not (newer or _trading_as_before(entry, onboards.get(name))):
                record.skipped[name] = "settled"
                continue
        if not (ticker in forced or eligible.get(name, False)):
            if name in eligible:
                record.skipped[name] = "ineligible"
                continue
            try:
                verdict = classify(ticker, entry)
            except UnreviewedSymbolError as error:
                record.alert("UNREVIEWED-SYMBOL", name, {"error": str(error)[:300]})
                record.skipped[name] = "unreviewed"
                continue
            if not verdict.eligible:
                record.skipped[name] = "ineligible"
                continue
        plans[ticker] = _Plan(ticker, name, settled_us, last_us, resumed_us)
    return plans


_trading_as_before = trading_as_before  # R-LIVE-WINS (common.trading_as_before)


def _first_traded(writer: ForwardWriter, name: str, at_us: int) -> int:
    """The first traded hour (µs) of life ``name`` in the store at or after ``at_us``."""

    start_us = int(writer.start.value // 1000)
    first = max(0, -(-(at_us - start_us) // _US_PER_HOUR))
    traded = np.flatnonzero(
        np.asarray(writer.arrays["traded"][first : writer.rows, writer.column(name)])
    )
    return start_us + (first + int(traded[0])) * _US_PER_HOUR


# --------------------------------------------------------------------------------------------------
# staging: compare, then write into the uncommitted rows


@dataclasses.dataclass(frozen=True)
class _Staged:
    segment: Mapping[str, pd.DataFrame]
    status_sha: str
    funding_end: pd.Timestamp
    symbols_added: tuple[str, ...]
    notices_added: int
    terminations_added: int
    contracts: pd.DataFrame  # committed, plus the new symbols' rows
    notices: tuple[Notice, ...]  # committed, plus the detector's new ones
    available: Mapping[tuple[str, str], pd.Timestamp]  # (notice_id, symbol) -> available from
    changed: bool  # anything to commit, membership aside
    mismatch: int


def _cut(writer: ForwardWriter, plan: _Plan, frame: pd.DataFrame) -> tuple[LifeCut, int | None]:
    """Where this run's rows of ``plan.ticker`` change life (R-LIFE-FROM-GAP), and the settlement
    they contradict, if any.

    A new life starts only at a traded bar after ``termination_gap_days`` without one. The old
    life ends as ``lifecycle.settlement_intervals`` ends it: at its settlement when that matches
    the end of its last traded bar within ``match_tolerance_hours``, else at that end. A traded bar
    at or after the settlement without such a gap means the life was not settled: it goes on as
    the same life from that bar, the rows between the settlement and it stay clipped (real
    terminations dominate; the forward rows already dropped there are final), and that bar is
    returned (``SETTLEMENT-CONTRADICTED``, ruling R2-2). A contradiction already in the store
    (``plan.resumed_us``) keeps the same clip."""

    if writer.column(plan.name) is None:
        return LifeCut(plan.ticker, plan.name), None
    gap_us = POLICY.lifecycle.termination_gap_days * 24 * _US_PER_HOUR
    tolerance_us = POLICY.lifecycle.match_tolerance_hours * _US_PER_HOUR
    previous = plan.last_traded_us
    opens = to_us(frame["open_time"])
    traded = frame["volume"].to_numpy(dtype=np.float64) > 0
    for stamp in opens[traded].tolist():
        if previous is not None and stamp - previous - _US_PER_HOUR >= gap_us:
            end = previous + _US_PER_HOUR
            settled = plan.settled_us
            if settled is not None and end <= settled <= min(stamp, end + tolerance_us):
                end = settled
            new = life_name(plan.ticker, pd.Timestamp(stamp, unit="us", tz="UTC"))
            return LifeCut(plan.ticker, plan.name, end, new, stamp), None
        if plan.settled_us is not None and plan.resumed_us is None and stamp >= plan.settled_us:
            return LifeCut(plan.ticker, plan.name, plan.settled_us, plan.name, stamp), stamp
        previous = stamp
    if plan.resumed_us is not None:
        return LifeCut(plan.ticker, plan.name, plan.settled_us, plan.name, plan.resumed_us), None
    return LifeCut(plan.ticker, plan.name, plan.settled_us), None


def _contradicted(run: _Run, name: str, settled_us: int, resumed_us: int) -> None:
    """``SETTLEMENT-CONTRADICTED``: life ``name`` trades again at ``resumed_us``, at or past its
    settlement, without a termination gap. The detail names what the forward store dropped in
    between (R2-2): the span, and the bars, funding events and OI buckets of that life the append
    log records as lost after the settlement there -- rows a canonical rebuild, which sees no
    termination, keeps. Not for a settlement the generation's lifecycle build already reconciled
    (``termination_gap_days`` or more before its end: a termination or an adjudication)."""

    settled = pd.Timestamp(settled_us, unit="us", tz="UTC")
    resumed = pd.Timestamp(resumed_us, unit="us", tz="UTC")
    checked = utc(run.writer.chain[0]["end"]) - pd.Timedelta(
        days=POLICY.lifecycle.termination_gap_days
    )
    if settled < checked:
        return
    counts = {"bars": 0, "funding": 0, "oi": 0}
    records = [entry.get("after_settlement") or {} for entry in run.writer.chain[1:]]
    for lost in (*records, run.record.lost_payload()):
        mine = lost.get(name)
        if mine and mine["settlement"] == settled.isoformat():  # this settlement's, no other's
            for kind in counts:
                counts[kind] += int(mine[kind])
    run.record.alert(
        "SETTLEMENT-CONTRADICTED",
        f"{name}|{settled.isoformat()}",
        {
            "settlement": settled,
            "resumed": resumed,
            "dropped_from": settled,
            "dropped_to": resumed,
            "dropped_bars": counts["bars"],
            "dropped_funding": counts["funding"],
            "dropped_oi": counts["oi"],
            "error": "it trades again at or past its settlement without a termination gap: one "
            "life; the rows dropped between stay dropped (a canonical rebuild keeps them); "
            "adjudicate (a cancelled or postponed delisting?)",
        },
    )


def _stage(run: _Run, fetched: _Fetched, detector: Sequence[Mapping] | None) -> _Staged:
    writer, record = run.writer, run.record
    start_us = int(writer.start.value // 1000)
    rows_new = writer.hour_row(fetched.end)
    oi_rows_new = max(writer.oi_rows, writer.hour_row(fetched.oi_window[1]))
    cuts: dict[str, LifeCut] = {}
    for ticker, plan in fetched.plans.items():
        cuts[ticker], resumed = _cut(writer, plan, fetched.bars[ticker][0])
        if resumed is not None and plan.settled_us is not None:
            run.contradictions.append((plan.name, plan.settled_us, resumed))
    by_name, candidates = _compare_bars(run, fetched, cuts)
    contracts_new = _new_contracts(run, fetched, by_name, candidates)
    added = [str(symbol) for symbol in contracts_new["symbol"]]
    by_name = {
        name: rows
        for name, rows in by_name.items()
        if writer.column(name) is not None or name in added
    }
    writer.prepare(rows=rows_new, oi_rows=oi_rows_new, symbols=added)

    bar_parts = []
    for name, (frame, at) in sorted(by_name.items()):
        rows = (to_us(frame["open_time"]) - start_us) // _US_PER_HOUR
        values = {f"bars/{field}": frame[field].to_numpy(dtype=np.float64) for field in _BAR_FIELDS}
        values["traded"] = frame["volume"].to_numpy(dtype=np.float64) > 0
        writer.stage_rows(BAR_ARRAYS, writer.column(name), rows, values)
        part = frame.assign(symbol=pd.array([name] * len(frame), dtype=STRING))
        bar_parts.append(with_available(part, at))
    bar_rows = _concat(bar_parts, SEGMENT_COLUMNS["bars_1h"], ("symbol", "open_time"))

    first_rows = _first_bar_rows(writer, rows_new)
    funding = stage_funding(
        writer,
        record,
        events=fetched.funding,
        fetched_at=fetched.funding_at,
        window=fetched.funding_window,
        cuts=cuts,
        rows_new=rows_new,
        first_rows=first_rows,
    )
    names = {name for cut in cuts.values() for name in (cut.name, cut.new_name) if name}
    resumed = {  # a life trading again after a contradicted settlement: its gap was dropped
        cut.name: cut.resumed_us
        for cut in cuts.values()
        if cut.new_name == cut.name and cut.resumed_us is not None
    }
    funding_halts(
        writer,
        record,
        names=names,
        table=funding.table,
        rows_new=rows_new,
        first_rows=first_rows,
        resumed=resumed,
    )
    oi_rows = _stage_oi(run, fetched, cuts)

    contracts = writer.table("contracts")
    segment: dict[str, pd.DataFrame] = {
        "bars_1h": bar_rows,
        "funding": funding.rows,
        "open_interest_1h": oi_rows,
    }
    if len(contracts_new):
        contracts = pd.concat([contracts, contracts_new], ignore_index=True)
        contracts = validate_frame("contracts", table_rows("contracts", contracts))
        writer.replace_table("contracts", contracts)
        segment["contracts"] = table_rows("contracts", contracts_new)
    if len(funding.rows):
        writer.replace_table("funding", funding.table)

    for name, settled_us, resumed_us in dict.fromkeys(run.contradictions):
        _contradicted(run, name, settled_us, resumed_us)  # after every drop of this run
    status_rows, status_sha = _status_rows(fetched, writer)
    segment["contract_status"] = status_rows
    notices, available, notice_rows, available_rows = _stage_notices(run, detector)
    if len(notice_rows):
        segment["notices"] = notice_rows
        segment["notices_available"] = available_rows
    ended = stage_terminations(
        writer,
        record,
        rows=rows_new,
        notices=notices,
        index=fetched.index,
        at=max(run.now, utc(run.clock())),
        funding=funding.table,
        oi_rows=oi_rows_new,
    )
    if ended.table is not None:
        writer.replace_table("terminations", ended.table)
        segment["terminations"] = ended.rows
    changed = bool(
        rows_new > writer.rows
        or oi_rows_new > writer.oi_rows
        or added
        or len(funding.rows)
        or funding.horizon > writer.funding_end
        or len(status_rows)
        or len(notice_rows)
        or len(ended.rows)
    )
    return _Staged(
        segment=segment,
        status_sha=status_sha,
        funding_end=funding.horizon,
        symbols_added=tuple(added),
        notices_added=len(notice_rows),
        terminations_added=len(ended.rows),
        contracts=contracts,
        notices=notices,
        available=available,
        changed=changed,
        mismatch=run.mismatch,
    )


def _concat(
    parts: Sequence[pd.DataFrame], columns: Sequence[tuple[str, str]], key: Sequence[str]
) -> pd.DataFrame:
    names = [column for column, _ in columns]
    if not parts:
        return empty_frame(columns)
    frame = pd.concat([part[names] for part in parts], ignore_index=True)
    return frame.sort_values(list(key), kind="mergesort").reset_index(drop=True)


def _first_bar_rows(writer: ForwardWriter, rows: int) -> dict[str, int]:
    """Each staged symbol's first row with a bar, among the first ``rows`` hours."""

    present = np.isfinite(np.asarray(writer.arrays["bars/open"][:rows, : len(writer.symbols)]))
    any_bar = present.any(axis=0)
    first = present.argmax(axis=0)
    return {
        name: int(first[column]) for column, name in enumerate(writer.symbols) if any_bar[column]
    }


def _compare_bars(
    run: _Run, fetched: _Fetched, cuts: Mapping[str, LifeCut]
) -> tuple[dict[str, tuple[pd.DataFrame, pd.Timestamp]], list[str]]:
    """The bars to append per store name (rows past the committed ones), and the names without a
    column yet. A row after its life's settlement is dropped; re-fetched committed rows of the life
    are compared with the store (``REVISION``)."""

    writer, record = run.writer, run.record
    start_us = int(writer.start.value // 1000)
    first_row = writer.hour_row(max(writer.start, writer.end - REVISION_OVERLAP))
    new: dict[str, tuple[pd.DataFrame, pd.Timestamp]] = {}
    candidates: list[str] = []
    for ticker, (frame, at) in sorted(fetched.bars.items()):
        cut = cuts[ticker]
        frame = frame[(frame["open_time"] < fetched.end).to_numpy()].reset_index(drop=True)
        opens = to_us(frame["open_time"])
        lives = np.array([cut.life(int(stamp)) or "" for stamp in opens.tolist()], dtype=object)
        rows = (opens - start_us) // _US_PER_HOUR
        committed = rows < writer.rows
        outside = lives == ""
        record.drop("bars_after_settlement", int((outside & ~committed).sum()))
        record.lose(cut.name, cut.settled_us or 0, "bars", opens[outside & ~committed].tolist())
        for name in sorted({str(life) for life in lives.tolist() if life}):
            mine = np.asarray(lives == name, dtype=bool)
            column = writer.column(name)
            if column is None:
                late = mine & committed
                if late.any():
                    record.drop("bars_before_new_column", int(late.sum()))
                    record.alert(
                        "LATE-ROWS",
                        f"bars|{name}|{frame['open_time'][late].iat[0].isoformat()}",
                        {"rows": int(late.sum()), "error": "a new life's bars, committed hours"},
                    )
            else:
                stop_row = writer.rows  # a life's own rows end at its settlement
                if name == cut.name != cut.new_name and cut.settled_us is not None:
                    settled_row = -(-(cut.settled_us - start_us) // _US_PER_HOUR)
                    stop_row = min(stop_row, max(first_row, settled_row))
                keep = mine & committed
                _revisions(
                    record, writer, name, column, frame[keep], rows[keep], first_row, stop_row
                )
            fresh = frame[mine & ~committed].reset_index(drop=True)
            if len(fresh):
                new[name] = (fresh, at)
                if column is None:
                    candidates.append(name)
    return new, candidates


def _revisions(
    record: Recorder,
    writer: ForwardWriter,
    name: str,
    column: int,
    frame: pd.DataFrame,
    rows: np.ndarray,
    first_row: int,
    stop_row: int,
) -> None:
    arrays = writer.arrays
    stored_open = np.asarray(arrays["bars/open"][first_row:stop_row, column])
    present = set((np.flatnonzero(np.isfinite(stored_open)) + first_row).tolist())
    seen = {int(row) for row in rows}
    for row in sorted(present - seen):
        stamp = writer.start + row * _HOUR
        record.alert("REVISION", f"bars|{name}|{stamp.isoformat()}", {"issue": "vanished"})
    for position, row in enumerate(int(row) for row in rows):
        if row >= stop_row:
            continue
        key = f"bars|{name}|{(writer.start + row * _HOUR).isoformat()}"
        if row not in present:
            record.alert("REVISION", key, {"issue": "appeared after its hour was committed"})
            continue
        differs = {}
        for field in _BAR_FIELDS:
            stored = float(arrays[f"bars/{field}"][row, column])
            fresh = float(frame[field].iat[position])
            if stored != fresh:
                differs[field] = [stored, fresh]
        if differs:
            record.alert("REVISION", key, {"issue": "changed", "fields": differs})


def _new_contracts(
    run: _Run,
    fetched: _Fetched,
    by_name: Mapping[str, tuple[pd.DataFrame, pd.Timestamp]],
    candidates: Sequence[str],
) -> pd.DataFrame:
    """The ``contracts`` rows of new lives and listings, from exchangeInfo's entry, classified.
    A new symbol without an entry is unreviewed: an alert, and no column."""

    rows = []
    for name in candidates:
        ticker = life_ticker(name)
        frame, _ = by_name[name]
        renamed = frame.assign(symbol=pd.array([ticker] * len(frame), dtype=STRING))
        try:
            row = contracts_frame(renamed, [fetched.info])
        except UnreviewedSymbolError as error:
            run.record.alert("UNREVIEWED-SYMBOL", name, {"error": str(error)[:300]})
            run.record.skipped[name] = "unreviewed"
            continue
        row["symbol"] = pd.array([name], dtype=STRING)
        rows.append(row)
    if not rows:
        return empty_frame(SPECS["contracts"].columns)
    return pd.concat(rows, ignore_index=True)


def _stage_oi(run: _Run, fetched: _Fetched, cuts: Mapping[str, LifeCut]) -> pd.DataFrame:
    """Write the new OI buckets, each to the life trading at its hour; compare the re-fetched
    committed ones (``REVISION``)."""

    writer, record = run.writer, run.record
    start_us = int(writer.start.value // 1000)
    parts = []
    for ticker, (raw, at) in sorted(fetched.oi.items()):
        cut = cuts[ticker]
        five = from_proxy_frame(raw)
        buckets_all = aggregate_1h(five, lag_minutes=POLICY.lifecycle.oi_available_lag_minutes)
        hours = to_us(buckets_all["hour"])
        lives = [cut.life(int(stamp)) for stamp in hours.tolist()]
        lost = [
            stamp
            for life, stamp in zip(lives, hours.tolist(), strict=True)
            if life is None and (stamp - start_us) // _US_PER_HOUR >= writer.oi_rows
        ]
        record.drop("oi_after_settlement", len(lost))
        record.lose(cut.name, cut.settled_us or 0, "oi", lost)
        for name in sorted({life for life in lives if life}):
            column = writer.column(name)
            mine = np.array([life == name for life in lives], dtype=bool)
            if column is None or not mine.any():
                continue
            buckets = buckets_all[mine].reset_index(drop=True)
            buckets["symbol"] = pd.array([name] * len(buckets), dtype=STRING)
            rows = (to_us(buckets["hour"]) - start_us) // _US_PER_HOUR
            committed = rows < writer.oi_rows
            fresh = (rows >= writer.oi_rows) & (rows < writer.staged_oi_rows)
            _oi_revisions(
                record, writer, name, column, buckets[committed], rows[committed], fetched
            )
            if fresh.any():
                values = {
                    f"oi/{field}": buckets.loc[fresh, field].to_numpy(dtype=np.float64)
                    for field in _OI_FIELDS
                }
                writer.stage_rows(OI_ARRAYS, column, rows[fresh], values)
                parts.append(with_available(buckets[fresh], at))  # the fetch, not hour + 1h + lag
    return _concat(parts, SEGMENT_COLUMNS["open_interest_1h"], ("symbol", "hour"))


def _oi_revisions(
    record: Recorder,
    writer: ForwardWriter,
    name: str,
    column: int,
    buckets: pd.DataFrame,
    rows: np.ndarray,
    fetched: _Fetched,
) -> None:
    arrays = writer.arrays
    first_row = max(0, writer.hour_row(fetched.oi_window[0]))
    oi = np.asarray(arrays["oi/oi"][first_row : writer.oi_rows, column])
    value = np.asarray(arrays["oi/oi_value"][first_row : writer.oi_rows, column])
    present = set((np.flatnonzero(np.isfinite(oi) | np.isfinite(value)) + first_row).tolist())
    seen = {int(row) for row in rows}
    for row in sorted(present - seen):
        stamp = writer.start + row * _HOUR
        record.alert("REVISION", f"oi|{name}|{stamp.isoformat()}", {"issue": "vanished"})
    for position, row in enumerate(int(row) for row in rows):
        differs = {}
        for field in _OI_FIELDS:
            old = float(arrays[f"oi/{field}"][row, column])
            new = float(buckets[field].iat[position])
            if not (old == new or (np.isnan(old) and np.isnan(new))):
                differs[field] = [old, new]
        if differs:
            stamp = writer.start + row * _HOUR
            record.alert(
                "REVISION",
                f"oi|{name}|{stamp.isoformat()}",
                {"issue": "changed", "fields": differs},
            )


def _status_rows(fetched: _Fetched, writer: ForwardWriter) -> tuple[pd.DataFrame, str]:
    """exchangeInfo's USDT perpetuals as ``contract_status`` rows, when they changed since the last
    commit (the log entry's ``exchange_info_sha256``), and their digest."""

    rows = [
        (
            symbol,
            str(entry.get("status")),
            str(entry.get("contractType")),
            entry.get("onboardDate"),
            entry.get("deliveryDate"),
        )
        for symbol, entry in sorted(fetched.index.items())
        if entry.get("quoteAsset") == "USDT" and is_usdt_perpetual_symbol(symbol)
    ]
    sha = hashlib.sha256(hashchain.canonical(rows)).hexdigest()
    previous = next(
        (e["exchange_info_sha256"] for e in reversed(writer.chain) if "exchange_info_sha256" in e),
        None,
    )
    if sha == previous:
        return empty_frame(SEGMENT_COLUMNS["contract_status"]), sha
    frame = pd.DataFrame(
        {
            "symbol": pd.array([row[0] for row in rows], dtype=STRING),
            "status": pd.array([row[1] for row in rows], dtype=STRING),
            "contract_type": pd.array([row[2] for row in rows], dtype=STRING),
            "onboard_time": _ms_column([row[3] for row in rows]),
            "delivery_time": _ms_column([row[4] for row in rows]),
        }
    )
    return with_available(frame, fetched.info_at), sha


def _ms_column(values: Sequence[object]) -> pd.Series:
    stamps = [_ms_time(value) or pd.NaT for value in values]
    return pd.Series(pd.to_datetime(stamps, utc=True), dtype=TIMESTAMP)


def _life_of(
    writer: ForwardWriter,
    lives: Mapping[str, list[str]],
    starts: Mapping[str, int],
    symbol: str,
    when: pd.Timestamp,
) -> str | None:
    """R-NOTICE-LIFE: the life of ``symbol``'s ticker that ``when`` falls in -- the latest one
    whose first bar (row in ``starts``) is at or before it; the first life from the start."""

    group = lives.get(life_ticker(symbol))
    if not group:
        return None
    chosen = group[0]
    for name in group[1:]:
        row = starts.get(name)
        if row is not None and writer.start + row * _HOUR <= when:
            chosen = name
    return chosen


def _stage_notices(
    run: _Run, detector: Sequence[Mapping] | None
) -> tuple[tuple[Notice, ...], dict[tuple[str, str], pd.Timestamp], pd.DataFrame, pd.DataFrame]:
    """Merge the detector's signals and revisions into ``notices`` and ``notices_available``;
    return every notice, when each became available (a frozen one when announced), and the rows
    added to the two tables."""

    writer, record = run.writer, run.record
    stored = notices_from_frame(writer.table("notices"))
    table = writer.table("notices_available")
    available = {(notice.notice_id, notice.symbol): notice.announced_at for notice in stored}
    for notice_id, symbol, when in zip(
        table["notice_id"].astype(str),
        table["symbol"].astype(str),
        table["available_time"],
        strict=True,
    ):
        available[(notice_id, symbol)] = pd.Timestamp(when)
    empty_notices = empty_frame(SPECS["notices"].columns)
    empty_available = notices_available_frame()
    if detector is None:
        return tuple(stored), available, empty_notices, empty_available
    lives = _lives(writer.symbols)
    starts = _first_bar_rows(writer, writer.staged_rows)
    added: list[Notice] = []
    rows = []
    for signal in delist_watch.notices_of(detector):
        when = signal.settlement_at or signal.announced_at
        name = _life_of(writer, lives, starts, signal.symbol, when)
        if name is None:
            record.drop("notices_unknown_symbol")
            continue
        key = (signal.notice_id, name)
        if key in available:
            continue
        added.append(
            Notice(
                notice_id=signal.notice_id,
                symbol=name,
                kind=signal.kind,
                announced_at=signal.announced_at,
                settlement_at=signal.settlement_at,
                source=signal.source,
                title=signal.title,
                url=signal.url,
                raw_sha256=signal.raw_sha256,
            )
        )
        available[key] = signal.available_at
        rows.append(
            {"notice_id": signal.notice_id, "symbol": name, "available_time": signal.available_at}
        )
    if not added:
        return tuple(stored), available, empty_notices, empty_available
    everything = (*stored, *added)
    writer.replace_table("notices", canonical_notices(everything))
    merged = notices_available_frame(
        [
            *(
                {"notice_id": a, "symbol": b, "available_time": c}
                for a, b, c in zip(
                    table["notice_id"].astype(str),
                    table["symbol"].astype(str),
                    table["available_time"],
                    strict=True,
                )
            ),
            *rows,
        ]
    )
    writer.replace_table("notices_available", merged)
    return tuple(everything), available, canonical_notices(added), notices_available_frame(rows)


# --------------------------------------------------------------------------------------------------
# the nightly OI parity


def default_parity_symbols(root: Path) -> list[str]:
    """The symbols the nightly parity compares by default: the store's latest universe and the
    benchmarks (the desks' positions are among the members)."""

    membership = forward_store.open_forward(Path(root), verify=False).table("membership")
    if len(membership):
        membership = membership[membership["week"] == membership["week"].max()]
    return sorted({*membership["symbol"].astype(str), *BENCHMARKS.values()})


def oi_parity(
    archives_root: Path,
    proxy: ProxyClient,
    symbols: Sequence[str],
    *,
    now: pd.Timestamp,
    days: int = POLICY.live.oi_parity_days,
    client_factory: Callable[[], Any] | None = None,
) -> ParityCheck:
    """The nightly parity: openInterestHist (through ``proxy``) against the verified daily metrics
    archives, over the last ``days`` complete days before ``now``'s day. The archives of those days
    are fetched first (a day not yet published is asked again next night, R-ARCHIVE-HARDEN). A
    failed parity is an ``OI-PARITY`` alert for the caller to log; nothing is rewritten."""

    end = utc(now).floor("D")
    tickers = sorted({life_ticker(symbol) for symbol in symbols})
    store = ArchiveStore(Path(archives_root))
    keys = [
        ArchiveKey(METRICS_KIND, ticker, (end - pd.Timedelta(days=offset)).strftime("%Y-%m-%d"))
        for ticker in tickers
        for offset in range(1, days + 1)
    ]
    store.fetch(keys, recheck_absent=True, client_factory=client_factory)
    return api_parity_check(store, proxy, tickers, days=days, end=end)


def log_parity(root: Path, check: ParityCheck, *, now: pd.Timestamp) -> Alert | None:
    """Log a failed parity as an ``OI-PARITY`` alert in the forward store's incident log."""

    if check.passed:
        return None
    alert = Alert(
        "OI-PARITY",
        utc(now).strftime("%Y-%m-%d"),
        {
            "differences": int(check.receipt.get("differences", 0)),
            "bucket_differences": int(check.receipt.get("bucket_differences", 0)),
            "coverage": jsonable(check.receipt.get("coverage", {})),
        },
    )
    payload = {
        "kind": "alert",
        "alert": alert.alert,
        "key": alert.key,
        "detail": jsonable(alert.detail),
        "observed_at": utc(now).isoformat(),
    }
    _log(root, [payload])
    return alert


__all__ = [
    "ALERTS",
    "BAN_BACKOFF",
    "REVISION_OVERLAP",
    "Alert",
    "AppendReport",
    "LiveAppendError",
    "RefusalError",
    "TransientError",
    "UniverseDivergenceError",
    "active_ban",
    "append_live",
    "check_notices_binding",
    "default_parity_symbols",
    "log_parity",
    "oi_parity",
    "read_incidents",
]
