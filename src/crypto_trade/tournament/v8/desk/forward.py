"""The forward data a paper desk adopts, and the market it trades on (spec §4, §10; Task 34).

A frozen generation's delisting exits (with their 1m prices) and no-notice terminations are in the
store's ``exits`` and ``terminations`` tables, and ``simulation.load_market`` carries them. What the
live append adds afterwards is adopted by the desk once, at the first tick whose ``now`` is past its
availability, into a ledger -- so the tick and the batch replay of path parity act on exactly the
same facts, at the same hours, whatever arrives later.

**Forward delisting notices** (a row of the forward store's ``notices`` with a ``notices_available``
row, merged by the live append from the detector's log) -> the ``exits`` ledger. On time (the hour
of ``announced_at + latency`` not yet published -- the first unpublished hour included), the exit is
the backtest's, ``announced_at + delisting_latency_minutes``. Late (that hour already published:
the detector saw the notice after the desk wrote its row), the exit is ``observed_at`` (from the
detector's log; the store's availability without one) plus the latency, or the first unpublished
hour, whichever is later; a ``DELIST-LATE`` incident is written when a member holds the symbol
(minor 3: a late notice nobody holds is recorded in the ledger, not escalated). A forward exit has
no 1m price: the engine fills it at the next traded 1h open unless the hour's bar touches the stop
first (spec §4). An exit that lands on the first unpublished hour itself is an order placed for
that hour: the engine's 1h rule then fills it at the next traded open, one hour later (minor 2, a
convention).

**Forward no-notice terminations** (ruling R-FORWARD-TERMINATION). The live append appends a row of
the store's ``terminations`` -- ``(symbol, last_real_bar)`` -- after the termination gap, in the
segment of the append that added it, with that append's time as its ``available_time``. The desk
reads them from the committed append log's segments (``forward_terminations``) and adopts each
into the ``terminations`` ledger with ``exec_time`` = the first unpublished hour at or after its
availability (never retroactively); ``paper.drive_hour`` anchors the engine's rule 3d
there. Earlier rows stay final.

**The market** (``desk_market``): ``load_market`` over ``[launch, end)`` -- every symbol any
member's published book named, and BTC -- with the store's frozen exits plus the adopted forward
ones, and its frozen terminations plus the adopted forward ones at their ``exec_time``; a forward
terminations row is never read at its ``last_real_bar``.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.desk import delist_watch
from crypto_trade.tournament.v8.desk.ledger import AVAILABLE
from crypto_trade.tournament.v8.desk.manifest import DESK_MEMBER, DetectorRefusalError
from crypto_trade.tournament.v8.desk.paper import (
    LATENCY,
    Desk,
    Termination,
    book_symbols,
)
from crypto_trade.tournament.v8.desk.records import iso, rows_frame
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.lifecycle import life_ticker
from crypto_trade.tournament.v8.market import DelistingExit, MarketData, aware_utc
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.simulation import in_force_settlements, load_market
from crypto_trade.tournament.v8.store import APPEND_LOG, CausalStore, segment_rows

TERMINATION_SEGMENT = "terminations"  # the segment file of the rows an append added
# The desk's market reaches back far enough for the participation cap of the launch hour (24 h) and
# for rule 3d's window of a forward termination anchored up to 7 days before its last real bar.
MARKET_PREFIX_HOURS = (
    POLICY.costs.participation_lookback_hours + 24 * POLICY.lifecycle.no_notice_lookback_days
)


@dataclasses.dataclass(frozen=True)
class Adoption:
    """The forward facts one tick adopted: their ledger rows and their incidents."""

    rows: pd.DataFrame
    incidents: tuple[Mapping[str, Any], ...]


# --------------------------------------------------------------------------------------------------
# notices -> exits


def observed_times(
    chain: Sequence[Mapping[str, Any]] | None,
) -> dict[tuple[str, str], pd.Timestamp]:
    """``(notice_id, exchange ticker) -> observed_at`` of every signal and revision in the
    detector's log."""

    if not chain:
        return {}
    return {(s.notice_id, s.symbol): s.observed_at for s in delist_watch.notices_of(chain)}


def notice_availability(store: CausalStore) -> dict[tuple[str, str], pd.Timestamp]:
    """``(notice_id, symbol) -> available_time`` of every forward notice of the store."""

    available = store.raw_table("notices_available")
    return {
        (str(n), str(s)): pd.Timestamp(t)
        for n, s, t in zip(
            available["notice_id"], available["symbol"], available["available_time"], strict=True
        )
    }


def adopt_exits(
    store: CausalStore,
    exits: pd.DataFrame,
    *,
    published_through: pd.Timestamp,
    now: pd.Timestamp,
    chain: Sequence[Mapping[str, Any]] | None,
    held: Mapping[str, Iterable[str]],
) -> Adoption:
    """Adopt every forward notice the store holds that is available by ``now`` and not yet in
    the ``exits`` ledger (see the module docstring). ``published_through`` is the first hour not
    yet published (the checkpoint's time); ``held`` names, per member, the symbols it holds."""

    notices = store.raw_table("notices")
    when = notice_availability(store)
    known = set(zip(exits["notice_id"].tolist(), exits["symbol"].tolist(), strict=True))
    settlements = in_force_settlements(notices)
    observed = observed_times(chain)
    rows, incidents = [], []
    for notice_id, symbol, announced in zip(
        notices["notice_id"].astype(str),
        notices["symbol"].astype(str),
        notices["announced_at"],
        strict=True,
    ):
        key = (notice_id, symbol)
        if key not in when or key in known or when[key] > now:
            continue  # frozen, adopted already, or not yet available at this tick
        announced = aware_utc(pd.Timestamp(announced), "announced_at")
        seen = observed.get((notice_id, life_ticker(symbol)))
        source = "log" if seen is not None else "store"
        seen = aware_utc(pd.Timestamp(when[key]) if seen is None else seen, "observed_at")
        on_time = announced + LATENCY
        late = on_time.floor("h") < published_through
        exit_time = max(seen + LATENCY, published_through) if late else on_time
        rows.append(
            {
                "notice_id": notice_id,
                "symbol": symbol,
                "announced_at": announced,
                "observed_at": seen,
                "observed_from": source,
                "settlement_at": settlements.get(key),
                "exit_time": exit_time,
                "late": late,
                "adopted_through": published_through,
                AVAILABLE: now,
            }
        )
        holders = sorted(member for member, symbols in held.items() if symbol in set(symbols))
        if late and holders:
            incidents.append(
                {
                    "time": exit_time,
                    "kind": "DELIST-LATE",
                    "member": "",
                    "symbol": symbol,
                    "detail": json.dumps(
                        {
                            "notice_id": notice_id,
                            "announced_at": iso(announced),
                            "observed_at": iso(seen),
                            "observed_from": source,
                            "backtest_exit": iso(on_time),
                            "exit_time": iso(exit_time),
                            "published_through": iso(published_through),
                            "held_by": holders,
                        },
                        sort_keys=True,
                    ),
                }
            )
    return Adoption(rows_frame("exits", rows), tuple(incidents))


def forward_exits(
    exits: pd.DataFrame, symbols: Iterable[str], end: pd.Timestamp
) -> list[DelistingExit]:
    """The engine's ``DelistingExit`` of every adopted forward notice of ``symbols`` whose exit is
    before ``end`` (``load_market``'s rule for frozen exits). No 1m price: the next 1h open."""

    names = set(symbols)
    out = []
    for row in exits.itertuples(index=False):
        if row.symbol not in names or row.exit_time >= end:
            continue
        settlement = None if pd.isna(row.settlement_at) else row.settlement_at
        out.append(
            DelistingExit(
                notice_id=row.notice_id,
                symbol=row.symbol,
                announced_at=row.announced_at,
                exit_time=row.exit_time,
                exit_price=None,
                settlement_at=settlement,
            )
        )
    return out


# --------------------------------------------------------------------------------------------------
# terminations


def forward_terminations(store: CausalStore) -> pd.DataFrame:
    """Every forward terminations row of the store -- ``symbol, last_real_bar, available_at`` --
    from the segments of its committed appends (each row's own ``available_time``; the append's
    time when the segment carries none). A store whose appends added none has none."""

    entries = hashchain.read_chain(
        Path(store.root) / APPEND_LOG, limit=int(store.manifest["appendlog"]["entries"])
    )
    rows = []
    for entry in entries[1:]:
        added = segment_rows(store.root, entry, TERMINATION_SEGMENT)
        if added is None:
            continue
        at = pd.Timestamp(entry["at"])
        times = added["available_time"] if "available_time" in added.columns else [at] * len(added)
        for symbol, last, when in zip(added["symbol"], added["last_real_bar"], times, strict=True):
            rows.append(
                {
                    "symbol": str(symbol),
                    "last_real_bar": aware_utc(pd.Timestamp(last), "last_real_bar"),
                    "available_at": aware_utc(pd.Timestamp(when), "available_time"),
                }
            )
    frame = pd.DataFrame(rows, columns=["symbol", "last_real_bar", "available_at"])
    return frame.drop_duplicates(["symbol", "last_real_bar"], keep="first").reset_index(drop=True)


def termination_exec_time(
    available_at: pd.Timestamp, published_through: pd.Timestamp
) -> pd.Timestamp:
    """The hour rule 3d closes an adopted termination at: the first unpublished hour at or after
    the row's availability -- never retroactively."""

    return max(published_through, available_at.ceil("h"))


def adopt_terminations(
    store: CausalStore,
    terminations: pd.DataFrame,
    *,
    published_through: pd.Timestamp,
    now: pd.Timestamp,
) -> pd.DataFrame:
    """The ``terminations`` ledger rows of every forward terminations row available by ``now`` and
    not yet adopted."""

    known = set(
        zip(terminations["symbol"].tolist(), terminations["last_real_bar"].tolist(), strict=True)
    )
    rows = []
    for row in forward_terminations(store).itertuples(index=False):
        if (row.symbol, row.last_real_bar) in known or row.available_at > now:
            continue
        rows.append(
            {
                "symbol": row.symbol,
                "last_real_bar": row.last_real_bar,
                "available_at": row.available_at,
                "exec_time": termination_exec_time(row.available_at, published_through),
                "adopted_through": published_through,
                AVAILABLE: now,
            }
        )
    return rows_frame("terminations", rows)


def adopted_terminations(ledger: pd.DataFrame) -> list[Termination]:
    return [
        Termination(row.symbol, row.last_real_bar, row.exec_time)
        for row in ledger.itertuples(index=False)
    ]


# --------------------------------------------------------------------------------------------------
# the market


def desk_market(
    desk: Desk,
    store: CausalStore,
    end: pd.Timestamp,
    weeks: Mapping[str, Iterable[WeekBook]],
    exits: pd.DataFrame,
    terminations: pd.DataFrame,
) -> MarketData:
    """The market of the paper window ``[launch, end)`` (with a prefix of ``MARKET_PREFIX_HOURS``:
    the participation cap's 24 h and rule 3d's 7 days): every symbol any member's published book
    named, and BTC; the store's frozen exits and terminations plus the adopted forward ones (a
    forward termination at its ``exec_time``, never its last real bar). The tick and the batch
    replay build it the same way, so a held symbol always has its last traded bar inside it."""

    symbols = set()
    for member_weeks_ in weeks.values():
        symbols |= book_symbols(w for w in member_weeks_ if w.decision_time < end)
    symbols.add(store.benchmarks["BTC"])
    market = load_market(store, desk.launch, end, sorted(symbols), prefix_hours=MARKET_PREFIX_HOURS)
    appended = forward_terminations(store)
    forward = set(zip(appended["symbol"], appended["last_real_bar"], strict=True))
    ended = {
        symbol: when
        for symbol, when in market.terminations.items()
        if (symbol, when) not in forward  # an appended row acts only once adopted, at exec_time
    }
    for row in terminations.itertuples(index=False):
        if row.symbol in market.symbols and row.exec_time < end:
            ended[row.symbol] = row.exec_time
    extra = forward_exits(exits, market.symbols, end)
    if extra or dict(market.terminations) != ended:
        market = dataclasses.replace(market, exits=(*market.exits, *extra), terminations=ended)
    return market


def detector_chain(notices_log: Path | None) -> list[dict[str, Any]] | None:
    """The detector's notices log, verified (``None`` when there is none)."""

    if notices_log is None or not Path(notices_log).exists():
        return None
    try:
        return delist_watch.read_notices_log(Path(notices_log))
    except delist_watch.NoticesLogError as error:
        raise DetectorRefusalError(f"the notices log does not verify: {error}") from error


def published_through(
    hourly: pd.DataFrame, before: pd.Timestamp, launch: pd.Timestamp
) -> pd.Timestamp:
    """The first hour not yet published when a row stamped ``before`` was written: the end of the
    last desk hour committed earlier (the launch when there is none)."""

    rows = hourly[(hourly["member"] == DESK_MEMBER) & (hourly[AVAILABLE] < before)]
    return launch if rows.empty else rows["time"].max()


__all__ = [
    "MARKET_PREFIX_HOURS",
    "TERMINATION_SEGMENT",
    "Adoption",
    "adopt_exits",
    "adopt_terminations",
    "adopted_terminations",
    "desk_market",
    "detector_chain",
    "forward_exits",
    "forward_terminations",
    "notice_availability",
    "observed_times",
    "published_through",
    "termination_exec_time",
]
