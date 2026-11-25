"""A paper desk: what it is, and how it drives the engine forward (spec §10; Task 34).

A desk is the backtest engine run forward. This module holds what the hourly tick
(``desk/engine.py``) and the batch replay of path parity (``desk/parity.py``) both use, so the two
can never disagree about what a desk is, how its hours are driven, or what its rows are. Its record
on disk is ``desk/records.py``; the forward data it adopts is ``desk/forward.py``; the decision
replay is ``desk/replay.py``.

**Driving the engine.** Per member, per hour: ``engine.rebalance`` when a book is due, then
``engine.step_hour``, one ``Recorder`` per ``EngineState``, at 1x (``run_hours``). A sleeves desk
runs one state per member at its share of the stage's capital (``Desk.config``: ``1/n`` each, the
last member taking what the others leave, so the shares sum to 100k exactly).

**A forward no-notice termination** (ruling R-FORWARD-TERMINATION). The live append appends a
``terminations`` row after the termination gap; the desk adopts it at its availability
(``forward.adopt_terminations``) and executes rule 3d at ``exec_time``, the first unpublished hour
at or after the row's availability -- never retroactively. The engine's own rule 3d closes it
(``_fill``, reason ``no_notice``, a ``SETTLEMENT_WITHOUT_NOTICE`` event) at the worst adverse
traded price over ``[max(held_since, L - 7 d), L]``, ``L`` the last real bar, ``held_since`` the
start of the continuous holding (engine ``Holding.held_since``, which no Monday re-bases: ruling
R-NO-NOTICE-WINDOW) -- what the batch engine fills when it knows the termination at ``L``. Since no
traded bar of the symbol follows ``L``, the desk only has to anchor the engine's window there
(``drive_hour``): ``held_since`` moves to that window's start and the hour's
``no_notice_lookback_days`` is widened to reach it from ``exec_time``. The batch replay drives its
cut hours through the same ``drive_hour`` (``simulate_member``, in segments), so an appended
terminations row never breaks parity.

**The batch** (``simulate_member``): ``engine.simulate`` over ``[launch, end)``, cut into segments
at each forward termination's ``exec_time`` (that hour runs with the anchored state and config); the
pieces' hourly equity, fills, events, funding and positions concatenate exactly, and the daily
returns are derived from the concatenated hourly equity, as ``simulate``'s docstring says a desk
running in pieces must.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import itertools
import json
import math
import os
import tempfile
import time as host_time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.books import FRAME_COLUMNS, BookStream
from crypto_trade.tournament.v8.desk import records
from crypto_trade.tournament.v8.desk.ledger import AVAILABLE
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    CheckpointError,
    DeploymentDriftError,
    assert_bundle,
    strategy_path,
    stream_path,
)
from crypto_trade.tournament.v8.desk.records import (
    Checkpoint,
    LedgerSet,
    empty_ledger,
    normalise_detail,
    rows_frame,
    typed,
)
from crypto_trade.tournament.v8.engine import (
    EVENT_COLUMNS,
    EngineConfig,
    EngineState,
    Recorder,
    SimResult,
    WeekBook,
    due_books,
    initial_state,
    rebalance,
    simulate,
    step_hour,
)
from crypto_trade.tournament.v8.market import MarketData
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.simulation import load_market
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, mondays, stage_bounds, utc

COST_MULTIPLIER = float(POLICY.scoring.fold_cost_multiplier)  # paper trades at 1x
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
WEEK = pd.Timedelta(weeks=1)
WATERMARK = pd.Timedelta(hours=POLICY.lifecycle.paper_watermark_hours)
LATENCY = pd.Timedelta(minutes=POLICY.lifecycle.delisting_latency_minutes)
VETOED = "vetoed"  # a vetoed sleeve's week in the books ledger: a cash week, never decided (C2)


# --------------------------------------------------------------------------------------------------
# the desk


@dataclasses.dataclass(frozen=True)
class DeskSpec:
    """What a desk trades: its members (lanes) and their weights under a construction, bound by
    ``bundle_digest`` (``manifest.bundle_digest``)."""

    name: str
    construction: str
    members: tuple[str, ...]
    weights: tuple[float, ...]
    bundle_digest: str


@dataclasses.dataclass(frozen=True)
class Desk:
    """An opened desk: its spec and binding, checked against its frozen files."""

    root: Path
    spec: DeskSpec
    launch: pd.Timestamp  # the first paper Monday: every member starts flat here
    secret_start: int  # S
    pass_start: pd.Timestamp  # the first Monday of every replay: S Mondays before the IS start
    bridge_start: pd.Timestamp  # the catch-up bridge's first Monday
    base: str  # the forward store's base generation
    vetoes: Mapping[str, Mapping[str, Any]]  # lane -> the catch-up verdict that vetoed it (C2)
    journal: Path | None  # where the vetoes' verdict and any re-enable are journaled
    record: Mapping[str, Any]

    @property
    def members(self) -> tuple[str, ...]:
        return self.spec.members

    def weight(self, member: str) -> float:
        return self.spec.weights[self.spec.members.index(member)]

    def config(self, member: str) -> EngineConfig:
        """The policy's engine, at the member's share of the initial equity: ``initial_equity *
        weight``, the last member taking what the others leave, so the shares sum to the stage's
        capital exactly (each stage resets to it, spec §4)."""

        base = EngineConfig.from_policy()
        shares = [base.initial_equity * weight for weight in self.spec.weights[:-1]]
        shares.append(base.initial_equity - math.fsum(shares))
        share = shares[self.spec.members.index(member)]
        return dataclasses.replace(base, initial_equity=share)

    def strategy(self, member: str) -> Path:
        return strategy_path(self.root, member)

    def frozen_stream(self, member: str) -> BookStream:
        return BookStream.from_frame(pd.read_parquet(stream_path(self.root, member)))

    def checkpoint(self, *, repair: bool = False) -> Checkpoint:
        return records.read_checkpoint(
            self.root,
            name=self.spec.name,
            bundle=self.spec.bundle_digest,
            members=self.members,
            repair=repair,
        )

    def ledgers(self, checkpoint: Checkpoint) -> LedgerSet:
        return records.committed_ledgers(self.root, checkpoint)


def pass_start(secret_start: int) -> pd.Timestamp:
    """The first Monday of a paper replay: ``S`` Mondays before the IS start
    (R-OFFICIAL-SECRET-START). ``S`` comes from the freeze/release record, never from the public
    start."""

    if isinstance(secret_start, bool) or not isinstance(secret_start, int):
        raise ValueError(f"the secret start is a whole number of weeks, got {secret_start!r}")
    if not 0 <= secret_start <= POLICY.official.secret_start_max_weeks:
        raise ValueError(
            f"the secret start {secret_start} is outside [0, "
            f"{POLICY.official.secret_start_max_weeks}]"
        )
    return stage_bounds(Stage.IS)[0] - secret_start * WEEK


def open_desk(desk_root: Path) -> Desk:
    """The desk at ``desk_root``, its bundle checked (``DeploymentDriftError`` on any drift)."""

    root = Path(desk_root)
    try:
        record = records.read_json(root / records.DESK_FILE)
    except FileNotFoundError:
        raise DeploymentDriftError(
            f"{root} holds no {records.DESK_FILE}: not a deployed desk"
        ) from None
    except CheckpointError as error:
        raise DeploymentDriftError(str(error)) from error
    if record.get("schema") != records.DESK_SCHEMA:
        raise DeploymentDriftError(
            f"{root / records.DESK_FILE} is not a {records.DESK_SCHEMA} record"
        )
    assert_bundle(root, record)
    try:
        binding = record["binding"]
        spec = DeskSpec(
            name=str(record["name"]),
            construction=str(record["construction"]),
            members=tuple(str(lane) for lane in record["members"]),
            weights=tuple(float(weight) for weight in record["weights"]),
            bundle_digest=str(record["bundle"]["sha256"]),
        )
        secret = int(binding["secret_start"])
        vetoes = {str(lane): dict(entry) for lane, entry in dict(binding["vetoes"]).items()}
        if not set(vetoes) <= set(spec.members):
            raise ValueError(f"vetoes name {sorted(vetoes)}, not members")
        journal = record.get("journal")
        desk = Desk(
            root=root,
            spec=spec,
            launch=utc(binding["launch"]),
            secret_start=secret,
            pass_start=pass_start(secret),
            bridge_start=utc(binding["bridge_start"]),
            base=str(binding["base"]),
            vetoes=vetoes,
            journal=None if journal is None else Path(journal),
            record=record,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise DeploymentDriftError(f"{root / records.DESK_FILE} is malformed: {error}") from error
    return desk


# --------------------------------------------------------------------------------------------------
# books


def week_digest(week: WeekBook) -> str:
    """One week's line of ``BookStream.sha256`` (R-STREAM-HASH-CASH): its book when valid, cash
    otherwise."""

    return BookStream((week,)).sha256()


def book_rows(
    member: str, weeks: Sequence[WeekBook], first_seq: int, now: pd.Timestamp
) -> pd.DataFrame:
    """The ``books`` ledger rows of ``weeks`` (``BookStream.to_frame``'s, without its week
    number), a timeout's measured seconds left out of its detail (deterministic fields only);
    the broker's record of a lost worker (R-WORKER-LOST, R-LOST-EXPLICIT) as ``worker_lost`` and
    ``lost_cause``."""

    if not weeks:
        return empty_ledger("books")
    frame = BookStream(tuple(weeks)).to_frame().drop(columns=["week"])
    frame = frame.rename(columns={"lost": "worker_lost"})
    frame["detail"] = [
        normalise_detail(status, detail)
        for status, detail in zip(frame["status"], frame["detail"], strict=True)
    ]
    frame.insert(0, "seq", np.arange(first_seq, first_seq + len(frame), dtype=np.int64))
    frame.insert(0, "member", member)
    if frame["worker_lost"].isna().any():
        raise ValueError(f"{member}: a week without the broker's lost-worker record")
    frame[AVAILABLE] = now
    return typed("books", frame)


def vetoed_row(
    member: str, monday: pd.Timestamp, seq: int, now: pd.Timestamp, verdict: str
) -> pd.DataFrame:
    """A vetoed sleeve's week: cash, never decided (ruling R-VETOED-SLEEVE)."""

    return rows_frame(
        "books",
        [
            {
                "member": member,
                "seq": seq,
                "decision_time": monday,
                "status": VETOED,
                "detail": f"vetoed by the catch-up verdict {verdict}",
                "has_book": False,
                "symbol": None,
                "weight": math.nan,
                "stop": math.nan,
                "worker_lost": False,
                "lost_cause": "",
                AVAILABLE: now,
            }
        ],
    )


def member_weeks(
    books: pd.DataFrame,
    member: str,
    *,
    live_from: pd.Timestamp | None = None,
    publications: Mapping[pd.Timestamp, pd.Timestamp] | None = None,
) -> tuple[WeekBook, ...]:
    """A member's published weeks, in decision order, from the ``books`` ledger; a vetoed week is
    a cash week (status ``invalid``) to the engine."""

    rows = books[books["member"] == member].sort_values("seq", kind="mergesort")
    if rows.empty:
        return ()
    frame = rows.drop(columns=["member", "seq", AVAILABLE]).rename(columns={"worker_lost": "lost"})
    frame = frame.reset_index(drop=True)
    frame["status"] = frame["status"].where(frame["status"] != VETOED, "invalid")
    numbers = frame["decision_time"].rank(method="dense").astype(np.int64) - 1
    frame.insert(0, "week", numbers.to_numpy())
    frame["lost"] = frame["lost"].astype("boolean")
    weeks = BookStream.from_frame(frame[list(FRAME_COLUMNS)]).weeks
    if live_from is None:
        return weeks
    available = rows.groupby("decision_time")[AVAILABLE].max()
    if publications is None:
        raise ValueError("live books require post-commit publication evidence")
    for when in available.index:
        if when >= live_from and when not in publications:
            raise ValueError(f"decision {when} has no durable publication evidence")
    return tuple(
        dataclasses.replace(w, execution_time=publications[w.decision_time])
        if w.decision_time >= live_from
        else w
        for w in weeks
    )


def _publication_key(rows: pd.DataFrame) -> str:
    # Canonical row serialization includes the member, source book and computation availability.
    frame = rows.sort_values(["member", "seq"], kind="mergesort").reset_index(drop=True)
    return hashlib.sha256(frame.to_json(date_format="iso", date_unit="us").encode()).hexdigest()


def publication_schedule(root: Path, books: pd.DataFrame) -> dict[pd.Timestamp, pd.Timestamp]:
    directory = Path(root) / "book-publications"
    out = {}
    for monday, rows in books.groupby("decision_time"):
        path = directory / (_publication_key(rows) + ".json")
        if not path.is_file() or path.is_symlink():
            continue
        body = json.loads(path.read_text())
        if body.get("book_rows_sha256") != _publication_key(rows):
            raise ValueError("publication evidence names another book group")
        completed, eligible = (
            pd.Timestamp(body["completed_at"]),
            pd.Timestamp(body["eligible_hour"]),
        )
        if (
            completed.tzinfo is None
            or eligible.tzinfo is None
            or eligible <= completed
            or eligible != eligible.floor("h")
        ):
            raise ValueError("invalid causal publication evidence")
        io_start = body.get("publication_started_unix_ns")
        if type(io_start) is not int or io_start <= 0:
            raise ValueError("publication evidence has no kernel publication-time fence")
        # link/rename/unlink updates the inode's ctime in the kernel. This survives a crash
        # between publishing the receipt and our final clock sample, unlike a serialized
        # pre-I/O timestamp. The explicit clock offset also supports causal synthetic replay.
        visible = completed + pd.Timedelta(nanoseconds=max(0, path.stat().st_ctime_ns - io_start))
        eligible = max(eligible, visible.floor("h") + pd.Timedelta(hours=1))
        out[monday] = eligible
    return out


def publish_books(
    root: Path,
    books: pd.DataFrame,
    *,
    live_from: pd.Timestamp,
    completed_at: pd.Timestamp,
    checkpoint_sha: str,
    clock=None,
) -> None:
    """Publish after the durable book checkpoint, under the desk lock; fence slow file I/O too."""
    directory = Path(root) / "book-publications"
    directory.mkdir(mode=0o700, exist_ok=True)
    fresh = []
    for monday, rows in books.groupby("decision_time"):
        if monday < live_from:
            continue
        digest = _publication_key(rows)
        path = directory / (digest + ".json")
        if path.exists():
            publication_schedule(root, rows)
        else:
            fresh.append((path, digest))
    if not fresh:
        return
    stamp = completed_at
    for attempt in range(8):
        io_start = host_time.time_ns()
        stamp = max(stamp, clock()) if clock is not None else stamp
        eligible = stamp.floor("h") + pd.Timedelta(hours=1)
        for path, digest in fresh:
            body = json.dumps(
                {
                    "book_rows_sha256": digest,
                    "checkpoint_sha256": checkpoint_sha,
                    "completed_at": stamp.isoformat(),
                    "eligible_hour": eligible.isoformat(),
                    "publication_started_unix_ns": io_start,
                },
                sort_keys=True,
            ).encode()
            fd, temporary = tempfile.mkstemp(prefix=".publication-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(body)
                    handle.flush()
                    os.fchmod(handle.fileno(), 0o400)
                    os.fsync(handle.fileno())
                if attempt:
                    # Only this invocation's fresh receipts can be rescheduled, while holding
                    # the desk lock. A prior completed publication is never restamped.
                    os.replace(temporary, path)
                else:
                    os.link(temporary, path, follow_symlinks=False)
            finally:
                Path(temporary).unlink(missing_ok=True)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        observed = max(stamp, clock()) if clock is not None else stamp
        if observed < eligible:
            return
        stamp = observed
    # The book checkpoint remains valid, but no stale eligible-open receipt survives a failed job.
    for path, _ in fresh:
        path.unlink(missing_ok=True)
    raise ValueError("publication I/O repeatedly crossed the eligible execution hour")


def lost_weeks(books: pd.DataFrame, member: str) -> dict[pd.Timestamp, str]:
    """The Mondays a member's published week lost its worker (R-WORKER-LOST), and the cause."""

    rows = books[(books["member"] == member) & books["worker_lost"]]
    return dict(zip(rows["decision_time"], rows["lost_cause"], strict=True))


def vetoed_weeks(books: pd.DataFrame, member: str) -> frozenset[pd.Timestamp]:
    """The Mondays a member's published week was vetoed."""

    rows = books[(books["member"] == member) & (books["status"] == VETOED)]
    return frozenset(rows["decision_time"])


def book_symbols(weeks: Iterable[WeekBook]) -> set[str]:
    return {p.symbol for week in weeks if week.status == "valid" for p in week.book.positions}


def next_seq(frame: pd.DataFrame, member: str) -> int:
    rows = frame[frame["member"] == member]
    return 0 if rows.empty else int(rows["seq"].max()) + 1


# --------------------------------------------------------------------------------------------------
# forward terminations: the engine's rule 3d, anchored at the last real bar


@dataclasses.dataclass(frozen=True)
class Termination:
    """A forward no-notice termination the desk adopted: ``symbol``'s last real bar, and the hour
    rule 3d closes it at."""

    symbol: str
    last_real_bar: pd.Timestamp
    exec_time: pd.Timestamp


def termination_anchors(
    state: EngineState, terminations: Sequence[Termination], config: EngineConfig
) -> tuple[dict[str, pd.Timestamp], EngineConfig]:
    """Rule 3d's window start for each held symbol whose forward termination executes this hour --
    ``max(held_since, L - 7 d)``, the window the engine reads at ``L`` (ruling R-NO-NOTICE-WINDOW)
    -- and the hour's config, its ``no_notice_lookback_days`` reaching back to the earliest."""

    lookback = pd.Timedelta(days=config.no_notice_lookback_days)
    anchors: dict[str, pd.Timestamp] = {}
    days = [config.no_notice_lookback_days]
    for termination in terminations:
        holding = state.holdings.get(termination.symbol)
        if holding is None:
            continue
        anchor = max(holding.held_since, termination.last_real_bar - lookback)
        anchors[termination.symbol] = anchor
        days.append(math.ceil((termination.exec_time - anchor) / DAY))
    if not anchors:
        return anchors, config
    return anchors, dataclasses.replace(config, no_notice_lookback_days=int(max(days)))


def drive_hour(
    state: EngineState,
    market: MarketData,
    k: int,
    week: WeekBook | None,
    terminations: Sequence[Termination],
    config: EngineConfig,
    out: Recorder,
) -> None:
    """One hour as ``engine.simulate`` drives it -- ``rebalance`` when a book is due, then
    ``step_hour`` -- with the window of each forward termination executing this hour anchored
    before rule 3d reads it: the holding's ``held_since`` moved to ``max(held_since, L - 7 d)`` and
    the hour's lookback widened to reach it from ``exec_time``, so the engine reads the window it
    reads at ``L``. No traded bar of the symbol follows ``L``, so neither the rebalance nor anything
    else can trade it here. The tick and the batch both run their termination hours through
    here."""

    anchors, hour_config = termination_anchors(state, terminations, config)
    if week is not None:
        rebalance(state, week, market, k, m=COST_MULTIPLIER, config=hour_config, out=out)
    for symbol, anchor in anchors.items():
        holding = state.holdings.get(symbol)
        if holding is not None:
            holding.held_since = anchor
    step_hour(state, market, k, m=COST_MULTIPLIER, config=hour_config, out=out)


def _by_hour(terminations: Iterable[Termination]) -> dict[pd.Timestamp, list[Termination]]:
    hours: dict[pd.Timestamp, list[Termination]] = {}
    for termination in terminations:
        hours.setdefault(termination.exec_time, []).append(termination)
    return hours


# --------------------------------------------------------------------------------------------------
# the hours


@dataclasses.dataclass
class HoursRun:
    """One member's hours ``[start, stop)``: the recorder, and the cash after each hour."""

    member: str
    recorder: Recorder
    cash: list[tuple[pd.Timestamp, float]]


def run_hours(
    desk: Desk,
    states: Mapping[str, EngineState],
    market: MarketData,
    start: pd.Timestamp,
    stop: pd.Timestamp,
    books: Mapping[str, Mapping[pd.Timestamp, WeekBook]],
    terminations: Sequence[Termination] = (),
) -> dict[str, HoursRun]:
    """Drive the engine forward hour by hour through ``[start, stop)`` for every member, as
    ``engine.simulate`` does: per hour, ``rebalance`` when a book is due, then ``step_hour``, with
    one ``Recorder`` per ``EngineState`` -- the hour of a forward termination with its anchored
    config. ``states`` are advanced in place."""

    runs = {}
    k0 = market.hour_index(start)
    k1 = len(market.hours) if stop == market.hours[-1] + HOUR else market.hour_index(stop)
    closing = _by_hour(terminations)
    for member in desk.members:
        state, config = states[member], desk.config(member)
        out = Recorder()
        cash: list[tuple[pd.Timestamp, float]] = []
        due = books.get(member, {})
        for k in range(k0, k1):
            h = market.hours[k]
            drive_hour(state, market, k, due.get(h), closing.get(h, ()), config, out)
            cash.append((h + HOUR, float(state.cash)))
        runs[member] = HoursRun(member, out, cash)
    return runs


def engine_rows(
    name: str, member: str, frame: pd.DataFrame, first_seq: int, now: pd.Timestamp
) -> pd.DataFrame:
    """An engine frame (fills, funding, events, positions) as ledger rows."""

    if frame.empty:
        return empty_ledger(name)
    out = frame.copy()
    out.insert(0, "seq", np.arange(first_seq, first_seq + len(out), dtype=np.int64))
    out.insert(0, "member", member)
    out[AVAILABLE] = now
    return typed(name, out)


def recorder_frames(run: HoursRun) -> dict[str, pd.DataFrame]:
    """The engine ledgers' frames of one run, every record in the order the engine made it: hour
    by hour, so a ledger's rows do not depend on how the hours were grouped into ticks. Events
    are stored so too; parity concatenates them and re-sorts stably by (time, symbol, kind)
    before it compares (the carries), as ``Recorder.events_frame`` sorts a batch's."""

    out = run.recorder
    return {
        "fills": out.fills_frame(),
        "funding": out.funding_frame(),
        "events": pd.DataFrame(out.events, columns=list(EVENT_COLUMNS)),
        "positions": out.positions_frame(),
    }


def hourly_rows(desk: Desk, runs: Mapping[str, HoursRun], now: pd.Timestamp) -> pd.DataFrame:
    """Each member's mark and cash at every hour end of the runs, and the desk's: the exact
    ``math.fsum`` of its members' (spec §10: the ensemble sums exactly)."""

    rows = []
    marks: dict[pd.Timestamp, list[tuple[float, float]]] = {}
    for member in desk.members:
        run = runs[member]
        for (time, equity), (_, cash) in zip(run.recorder.equity, run.cash, strict=True):
            rows.append(
                {"member": member, "time": time, "equity": equity, "cash": cash, AVAILABLE: now}
            )
            marks.setdefault(time, []).append((equity, cash))
    for time in sorted(marks):
        equities = [equity for equity, _ in marks[time]]
        cashes = [cash for _, cash in marks[time]]
        rows.append(
            {
                "member": DESK_MEMBER,
                "time": time,
                "equity": math.fsum(equities),
                "cash": math.fsum(cashes),
                AVAILABLE: now,
            }
        )
    return rows_frame("hourly", rows)


def daily_rows(
    desk: Desk, hourly: pd.DataFrame, days: Iterable[pd.Timestamp], now: pd.Timestamp
) -> pd.DataFrame:
    """The ``daily`` rows of ``days`` from the whole ``hourly`` ledger. A member's return is the
    engine's (``E(d + 1) / E(d) - 1``, 0 after ruin); the desk's is the sum of its members' P&L over
    their total equity at the day's open, each sum exact (``math.fsum``)."""

    marks = {
        member: dict(zip(group["time"], group["equity"], strict=True))
        for member, group in hourly.groupby("member", sort=False)
    }
    rows = []
    for day in sorted(days):
        opens, closes = [], []
        for member in desk.members:
            close = float(marks[member][day + DAY])
            start = desk.config(member).initial_equity if day == desk.launch else marks[member][day]
            start = float(start)
            opens.append(start)
            closes.append(close)
            rows.append(
                {
                    "member": member,
                    "day": day,
                    "equity_open": start,
                    "equity_close": close,
                    "return": close / start - 1.0 if start > 0.0 else 0.0,
                    AVAILABLE: now,
                }
            )
        total = math.fsum(opens)
        pnl = math.fsum(close - start for start, close in zip(opens, closes, strict=True))
        rows.append(
            {
                "member": DESK_MEMBER,
                "day": day,
                "equity_open": total,
                "equity_close": math.fsum(closes),
                "return": pnl / total if total > 0.0 else 0.0,
                AVAILABLE: now,
            }
        )
    return rows_frame("daily", rows)


def complete_days(
    start: pd.Timestamp, stop: pd.Timestamp, launch: pd.Timestamp
) -> list[pd.Timestamp]:
    """The UTC days from the launch whose close (the next midnight) falls in ``(start, stop]``:
    the days a run of the hours ``[start, stop)`` completes."""

    close = max(start.floor("D") + DAY, launch + DAY)
    days = []
    while close <= stop:
        days.append(close - DAY)
        close += DAY
    return days


# --------------------------------------------------------------------------------------------------
# the batch: engine.simulate, in segments at the forward terminations


def daily_returns(
    hourly: pd.Series, opening: float, start: pd.Timestamp, end: pd.Timestamp
) -> pd.Series:
    """The daily returns of a run in pieces, from its concatenated hourly equity (what
    ``simulate``'s docstring tells a desk running in pieces to do): the equity at every UTC
    midnight in ``[start, end]``, ``r_d = E(d + 1) / E(d) - 1`` (0 after ruin)."""

    days = []
    day, last = start.ceil("D"), end.floor("D")
    while day <= last:
        days.append(day)
        day += DAY
    values = [opening if day == start else float(hourly.loc[day]) for day in days]
    returns = [b / a - 1.0 if a > 0.0 else 0.0 for a, b in itertools.pairwise(values)]
    index = pd.DatetimeIndex(days[:-1], dtype="datetime64[us, UTC]", name="day")
    return pd.Series(returns, index=index, dtype="float64", name="return")


def simulate_member(
    desk: Desk,
    member: str,
    market: MarketData,
    weeks: Sequence[WeekBook],
    end: pd.Timestamp,
    terminations: Sequence[Termination] = (),
) -> SimResult:
    """``engine.simulate`` of a member's published weeks over ``[launch, end)``: flat at its share
    of the initial equity, at 1x, in segments at each forward termination's ``exec_time`` (that
    hour with the anchored state and config). The batch the ticks must equal."""

    config = desk.config(member)
    weeks = [w for w in weeks if w.decision_time < end]
    cuts = sorted({t.exec_time for t in terminations if desk.launch <= t.exec_time < end})
    if not cuts:
        return simulate(
            weeks,
            market,
            start=desk.launch,
            end=end,
            cost_multiplier=COST_MULTIPLIER,
            config=config,
        )
    closing = _by_hour(terminations)
    due = due_books(weeks, desk.config(member))
    state = initial_state(desk.launch, config)
    start = desk.launch
    parts: list[SimResult] = []

    def run(until: pd.Timestamp) -> None:
        nonlocal state, start
        result = simulate(
            weeks,
            market,
            start=start,
            end=until,
            cost_multiplier=COST_MULTIPLIER,
            config=config,
            state=state,
        )
        parts.append(result)
        state, start = result.final_state, until

    for cut in cuts:
        if cut > start:
            run(cut)
        state, out = copy.deepcopy(state), Recorder()
        drive_hour(state, market, market.hour_index(cut), due.get(cut), closing[cut], config, out)
        parts.append(
            SimResult(
                hourly_equity=out.equity_series(),
                daily_returns=pd.Series(dtype="float64"),
                fills=out.fills_frame(),
                events=out.events_frame(),
                weekly_positions=out.positions_frame(),
                final_state=state,
                cost_multiplier=COST_MULTIPLIER,
                funding=out.funding_frame(),
                exposures=pd.DataFrame(out.exposures, columns=["time", "symbol", "weight"]),
            )
        )
        start = cut + HOUR
    if end > start:
        run(end)
    hourly = pd.concat([part.hourly_equity for part in parts])
    return SimResult(
        hourly_equity=hourly,
        daily_returns=daily_returns(hourly, config.initial_equity, desk.launch, end),
        fills=pd.concat([part.fills for part in parts], ignore_index=True),
        events=pd.concat([part.events for part in parts], ignore_index=True),
        weekly_positions=pd.concat([part.weekly_positions for part in parts], ignore_index=True),
        final_state=state,
        cost_multiplier=COST_MULTIPLIER,
        funding=pd.concat([part.funding for part in parts], ignore_index=True),
        exposures=pd.concat([part.exposures for part in parts], ignore_index=True),
        execution_schedule={
            **{w.decision_time: None for w in weeks},
            **{w.decision_time: h for h, w in due.items()},
        },
    )


def tolerance_equal(a: float, b: float, tolerance: float | None = None) -> bool:
    """``|a - b| <= tol * max(1, |a|, |b|)`` (``POLICY.paper.parity_tolerance``); NaN equals
    NaN."""

    tol = POLICY.paper.parity_tolerance if tolerance is None else tolerance
    if math.isnan(a) or math.isnan(b):
        return math.isnan(a) and math.isnan(b)
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def cash_path(result: SimResult, initial: float) -> list[tuple[pd.Timestamp, float]]:
    """The cash after every hour of a batch run, re-derived from its funding charges and fills in
    the engine's own order (funding first, then the fills; zero from a ruin on): the hourly
    ledger's ``cash`` must be this. Parity only: the engine's own arithmetic, read back."""

    funding, fills = result.funding, result.fills
    ruins = result.events[result.events["kind"] == "ruin"]["time"]
    ruined_at = None if ruins.empty else ruins.min()
    charged: dict[pd.Timestamp, list[float]] = {}
    for time, amount in zip(funding["time"], funding["amount"], strict=True):
        charged.setdefault(time.floor("h"), []).append(float(amount))
    traded: dict[pd.Timestamp, list[tuple[float, float, float]]] = {}
    for time, quantity, price, cost in zip(
        fills["time"], fills["quantity"], fills["price"], fills["cost"], strict=True
    ):
        traded.setdefault(time.floor("h"), []).append((float(quantity), float(price), float(cost)))
    cash = float(initial)
    out = []
    for end in result.hourly_equity.index:
        hour = end - HOUR
        for amount in charged.get(hour, ()):
            cash += amount  # the engine charges cash -= q * mark * rate and records amount = -that
        for quantity, price, cost in traded.get(hour, ()):
            cash -= quantity * price + cost
        if ruined_at is not None and ruined_at <= end:
            cash = 0.0
        out.append((end, cash))
    return out


# --------------------------------------------------------------------------------------------------
# the catch-up bridge (Task 32 produces its rows; engine.deploy loads them)


def bridge_reference(desk: Desk, store: CausalStore, member: str) -> tuple[pd.Series, pd.Series]:
    """The frozen reference of the bridge window ``[bridge_start, launch)``: the member's frozen
    books traded flat from its share of the initial equity at 1x, as ``simulation.evaluate_stream``
    trades the catch-up stage -- or, for a vetoed sleeve (ruling R-VETOED-SLEEVE), its share flat
    in cash (``cash_bridge``). Returns the equity at every hour end and the daily returns."""

    config = desk.config(member)
    if member in desk.vetoes:
        return cash_bridge(config.initial_equity, desk.bridge_start, desk.launch)
    weeks = [
        w
        for w in desk.frozen_stream(member).weeks
        if desk.bridge_start <= w.decision_time < desk.launch
    ]
    if [w.decision_time for w in weeks] != list(mondays(desk.bridge_start, desk.launch)):
        raise CheckpointError(f"{member}: the frozen stream does not cover the bridge window")
    symbols = sorted(book_symbols(weeks) | {store.benchmarks["BTC"]})
    market = load_market(
        store,
        desk.bridge_start,
        desk.launch,
        symbols,
        prefix_hours=config.participation_lookback_hours,
    )
    result = simulate(
        weeks,
        market,
        start=desk.bridge_start,
        end=desk.launch,
        cost_multiplier=COST_MULTIPLIER,
        config=config,
    )
    return result.hourly_equity, result.daily_returns


def cash_bridge(
    share: float, start: pd.Timestamp, end: pd.Timestamp
) -> tuple[pd.Series, pd.Series]:
    """A vetoed sleeve's bridge (ruling R-VETOED-SLEEVE): its share flat at every hour end of
    ``[start, end)`` and a zero return every day -- Task 32's ``catchup.cash_rows``."""

    hours = pd.date_range(start + HOUR, end, freq="h", unit="us", name="time")
    days = pd.date_range(start, end - DAY, freq="D", unit="us", name="day")
    return pd.Series(float(share), index=hours), pd.Series(0.0, index=days)


__all__ = [
    "COST_MULTIPLIER",
    "DAY",
    "HOUR",
    "LATENCY",
    "VETOED",
    "WATERMARK",
    "WEEK",
    "Desk",
    "DeskSpec",
    "HoursRun",
    "Termination",
    "book_rows",
    "book_symbols",
    "bridge_reference",
    "cash_bridge",
    "cash_path",
    "complete_days",
    "daily_returns",
    "daily_rows",
    "engine_rows",
    "hourly_rows",
    "lost_weeks",
    "member_weeks",
    "next_seq",
    "open_desk",
    "pass_start",
    "recorder_frames",
    "run_hours",
    "simulate_member",
    "drive_hour",
    "termination_anchors",
    "tolerance_equal",
    "vetoed_row",
    "vetoed_weeks",
    "week_digest",
]
