"""The paper desk's engine: the backtest engine run forward with a 2 h watermark (spec §10;
Task 34; fix round 1).

Three jobs, each under the desk's lock (fcntl, non-blocking: a concurrent job is refused, never
queued), each committing through the desk's record (``desk/records.py``: ledgers, then the
checkpoint -- the marker --, then the commit chain):

``tick`` -- one hourly step, from the hash-checked checkpoint:

1. **Checks.** The deployed bundle (``manifest.assert_bundle``); the checkpoint's hash and its place
   at the end of the commit chain (a job that died after its marker gets its chain entry back);
   the committed ledgers against its digests; a clock that only moves forward; a broken decision
   parity blocks; the forward store (``verify="appendlog"``, its base the desk's); the detector:
   an **armed** desk refuses on a stale or missing notices log (``DETECTOR-STALE`` /
   ``DETECTOR-MISSING``), an unarmed one writes a ``DETECTOR-STALE`` incident, and either refuses
   when the store was bound to a notices log that is gone or rewritten (``NOTICES-LOG-REWRITTEN``).
2. **Forward facts** the store holds and ``now`` has reached are adopted (``desk/forward.py``):
   notices into the ``exits`` ledger (on time, or late with ``DELIST-LATE``), terminations into the
   ``terminations`` ledger (R-FORWARD-TERMINATION, executed at their availability).
3. **The watermark.** Only hours that ended by ``now - 2 h`` and that the store committed -- and
   never an hour at or after a Monday whose book is not published yet (R-REPLAY-BUDGET: the
   decision is its own job). A Monday still undecided ``POLICY.paper.decision_wait_alert_hours``
   after ``t0 + 2 h`` is a ``DECISION-LATE`` incident on every tick. The book still fills at the
   Monday 00:00 open: a paper convention, disclosed.
4. **The hours** (``paper.run_hours``): per member, per hour, ``engine.rebalance`` when a book is
   due, then ``engine.step_hour``, one ``Recorder`` per ``EngineState``.
5. **Path parity** of exactly what the tick is about to publish: BROKEN, and nothing is written.
6. **The commit**, then the status file.

``decide`` -- the Monday decision (R-REPLAY-BUDGET: its own job, its own budget,
``POLICY.paper.decision_timeout_minutes``). For every Monday ``t0`` the store serves once
``now >= t0 + 2 h`` and its universe is appended (``membership_through``, never recomputed), in
order: each member's ``decide()`` runs in the worker with its state rebuilt by replaying every
earlier Monday from the secret start in the same session -- through the shared replay cache when
another desk already replayed it -- and the earlier weeks must be the frozen and published books
(decision parity; a timeout flip is retried once, then UNVERIFIED and nothing published). A vetoed
sleeve books a ``vetoed`` cash week without ``decide()`` until a journaled ``sleeve_reenabled``
user decision (R-VETOED-SLEEVE). A cash week (invalid, error, timeout -- a hung ``decide()`` is
bounded by the runtime limits) is a ``BOOK-INVALID`` incident. The books commit without moving the
checkpoint's hour.

``parity.decision_parity`` -- the daily proof, its own job too
(``POLICY.paper.proof_timeout_minutes``).

``deploy`` writes a desk once, in one commit staged beside it and renamed into place: its frozen
members, the binding (with the journaled catch-up verdict of any vetoed sleeve), the catch-up
bridge, a flat checkpoint at the launch Monday and the commit chain. ``load_bridge`` loads a lane's
bridge later. Every commit is strictly later than the one before. Nothing here arms anything.

Exit codes (R-EXIT-CODES): a report's ``exit_code`` is 4 when the job wrote incidents for review,
else 0; ``DeskError.exit_code`` is 2 (transient) or 3 (refusal); ``AppendInvarianceError`` is 3.
Every failure -- a typed one, and anything unexpected -- is written to the status file under the
lock before it propagates.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8 import hashchain, journal
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.broker import WorkerSpec
from crypto_trade.tournament.v8.desk import (
    delist_watch,
    forward,
    live_append,
    paper,
    parity,
    records,
    replay,
    status,
)
from crypto_trade.tournament.v8.desk.ledger import AVAILABLE
from crypto_trade.tournament.v8.desk.manifest import (
    SINGLE,
    CheckpointError,
    DecisionParityError,
    DeskError,
    DeskRefusalError,
    DeskTransientError,
    DetectorRefusalError,
    HistoricalParityError,
    PathParityError,
    build_bundle,
    check_construction,
    lane_key,
    strategy_path,
    stream_path,
)
from crypto_trade.tournament.v8.desk.paper import HOUR, WATERMARK, WEEK, Desk, DeskSpec
from crypto_trade.tournament.v8.desk.parity import BROKEN, ParityReport
from crypto_trade.tournament.v8.desk.status import (
    DECIDED,
    DEPLOYED,
    IDLE,
    TICKED,
    WAITING,
    write_failure,
    write_tick,
)
from crypto_trade.tournament.v8.engine import initial_state
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.store import APPEND_LOG, CausalStore
from crypto_trade.tournament.v8.windows import assert_monday, mondays, utc

_ENGINE_INCIDENTS = frozenset({"SETTLEMENT_WITHOUT_NOTICE", "DELIVERY_RESIDUAL_POSITION", "ruin"})


@dataclasses.dataclass(frozen=True)
class TickReport:
    """What one tick did."""

    desk: str
    now: pd.Timestamp
    state: str  # TICKED, WAITING or IDLE
    start: pd.Timestamp  # the checkpoint time before the tick
    end: pd.Timestamp  # the checkpoint time after it
    hours: int  # hours processed
    incidents: tuple[Mapping[str, Any], ...]  # written this tick, for review
    waiting: str | None  # why the tick stopped before the watermark
    path: ParityReport
    checkpoint: str  # the checkpoint's hash after the tick
    dropped_residue: int = 0  # rows a job that died before its marker left, discarded
    timings: Mapping[str, float] = dataclasses.field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return 4 if self.incidents else 0


@dataclasses.dataclass(frozen=True)
class DecideReport:
    """What one decision job did."""

    desk: str
    now: pd.Timestamp
    state: str  # DECIDED, WAITING or IDLE
    decisions: tuple[tuple[str, pd.Timestamp, str], ...]  # (member, Monday, week status)
    incidents: tuple[Mapping[str, Any], ...]
    waiting: str | None
    decision: ParityReport | None  # the replays' proof of every earlier week
    checkpoint: str
    replays: Mapping[str, Mapping[str, Any]] = dataclasses.field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return 4 if self.incidents else 0


# --------------------------------------------------------------------------------------------------
# shared pieces


def _jsonable_incident(incident: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: records.iso(value) if isinstance(value, pd.Timestamp) else value
        for key, value in incident.items()
    }


def _incident_rows(
    committed: pd.DataFrame, incidents: Sequence[Mapping[str, Any]], now: pd.Timestamp
) -> pd.DataFrame:
    first = 0 if committed.empty else int(committed["seq"].max()) + 1
    return records.rows_frame(
        "incidents",
        [{**incident, "seq": first + i, AVAILABLE: now} for i, incident in enumerate(incidents)],
    )


def _undecided(
    start: pd.Timestamp, limit: pd.Timestamp, decided: set[pd.Timestamp]
) -> pd.Timestamp | None:
    """The first Monday 00:00 in ``[start, limit]`` whose book is not published (None: none)."""

    for monday in mondays(start, limit + HOUR):
        if monday not in decided:
            return monday
    return None


def _ready(monday: pd.Timestamp, now: pd.Timestamp, store: CausalStore) -> str | None:
    """Why the decision of ``monday`` cannot be taken at ``now`` (None: it can)."""

    if now < monday + WATERMARK:
        return f"the decision of {monday.date()} is taken from {monday + WATERMARK}"
    if monday >= store.end:
        return f"the store ends at {store.end}: it does not serve {monday.date()} yet"
    through = store.manifest.get("membership_through")
    if through is None or utc(through) < monday:
        return (
            f"the membership of {monday.date()} is not appended yet (a detector cycle that "
            f"started after {monday + WATERMARK} must complete first)"
        )
    return None


CLOCK_SLACK = pd.Timedelta(minutes=1)  # a clock step this small is transient (fix round 2, minor 3)


def _guarded(desk_root: Path, now: pd.Timestamp | None, job: str, run):
    """Run ``run(now)`` under the desk's lock, ``now`` the wall clock read once the lock is held
    when the caller gave none (minor 3: a job's clock is never older than the commit it waited
    behind); any failure -- typed or not -- is written to the status file under that lock before
    it propagates (minor 5)."""

    with parity.locked(desk_root):
        now = pd.Timestamp.now(tz="UTC").as_unit("us") if now is None else utc(now)
        try:
            return run(now)
        except Exception as error:  # every failure, typed or not: recorded, then re-raised
            write_failure(desk_root, now, error, job=job)
            raise


def _clock_behind(now: pd.Timestamp, last: pd.Timestamp, what: str) -> DeskError:
    """A job clock at or before the last commit's: a step of less than ``CLOCK_SLACK`` is transient
    (exit 2: retry), a larger one a refusal (exit 3)."""

    if last - now < CLOCK_SLACK:
        return DeskTransientError(
            f"{what} {now} is not after the last commit's {last} (a clock step under "
            f"{CLOCK_SLACK}): retry"
        )
    return CheckpointError(f"{what} {now} is before the last commit's {last}: refused")


def _open(desk_root: Path, now: pd.Timestamp) -> tuple[Desk, records.Checkpoint, records.LedgerSet]:
    desk = paper.open_desk(desk_root)
    checkpoint = desk.checkpoint(repair=True)
    if now < checkpoint.now:
        raise _clock_behind(now, checkpoint.now, "the job's clock")
    return desk, checkpoint, desk.ledgers(checkpoint)


def _commit(
    desk: Desk,
    checkpoint: records.Checkpoint,
    ledgers: records.LedgerSet,
    candidate: Mapping[str, pd.DataFrame],
    *,
    time: pd.Timestamp,
    now: pd.Timestamp,
    states: Mapping[str, Any],
    store: Mapping[str, Any] | None,
    job: str,
) -> dict[str, Any]:
    """Seal and commit (``records.commit``). A commit is strictly later than the one before: a
    row's ``available_time`` is what tells a committed row from a dead job's residue (I1)."""

    if now <= checkpoint.now:  # a commit must be later than the one before
        raise _clock_behind(now, checkpoint.now, f"the {job}'s clock")
    body = records.seal_checkpoint(
        name=desk.spec.name,
        bundle=desk.spec.bundle_digest,
        members=desk.members,
        seq=checkpoint.seq + 1,
        time=time,
        now=now,
        states=states,
        ledgers=candidate,
        store=store,
        previous=checkpoint.hash,
    )
    records.commit(desk.root, ledgers=ledgers, candidate=candidate, body=body, job=job)
    return body


def _blocked(desk: Desk) -> dict[str, Any] | None:
    recorded = parity.read_decision(desk)
    if recorded is not None and recorded.get("state") == BROKEN:
        raise DecisionParityError(
            f"publishing is blocked by a broken decision parity ({recorded.get('detail')}): a "
            "full proof (decision parity, passing) must clear it first"
        )
    return recorded


def _detector(
    store: CausalStore, notices_log: Path | None, armed: bool, now: pd.Timestamp
) -> tuple[list[dict[str, Any]] | None, dict[str, Any], list[dict[str, Any]]]:
    """The detector's log and health (R-DETECTOR-HEALTH, R-NOTICE-WRITTEN-AT): the verified chain,
    the health for the status, and an unarmed desk's incident. The store's binding to the log is
    checked first (R3-1): a log it merged that is gone or rewritten refuses, armed or not."""

    try:
        bound = hashchain.read_chain(
            Path(store.root) / APPEND_LOG, limit=int(store.manifest["appendlog"]["entries"])
        )
    except (OSError, ValueError, KeyError, hashchain.ChainError) as error:
        raise DeskRefusalError(f"the forward store's append log cannot be read: {error}") from error
    chain = forward.detector_chain(notices_log)
    try:
        live_append.check_notices_binding(bound, chain or [], missing=chain is None)
    except live_append.RefusalError as error:
        raise DetectorRefusalError(str(error)) from error
    if chain is None:
        if armed:
            raise DetectorRefusalError(f"DETECTOR-MISSING: no notices log at {notices_log}")
        return (
            None,
            {"state": "MISSING", "log": None if notices_log is None else str(notices_log)},
            [],
        )
    health = delist_watch.health_of(chain, now)
    if health.state == "OK":
        return chain, health.status(), []
    if armed:
        raise DetectorRefusalError(f"DETECTOR-STALE: {'; '.join(health.reasons)}")
    incident = {
        "time": now,
        "kind": "DETECTOR-STALE",
        "member": "",
        "symbol": "",
        "detail": json.dumps({"reasons": list(health.reasons)}, sort_keys=True),
    }
    return chain, health.status(), [incident]


# --------------------------------------------------------------------------------------------------
# the tick


def tick(
    desk_root: Path,
    *,
    store_root: Path,
    now: pd.Timestamp | None = None,
    worker: WorkerSpec | None = None,
    notices_log: Path | None = None,
    armed: bool = False,
) -> TickReport:
    """One hourly tick of the desk at ``desk_root`` on the forward store at ``store_root`` at
    ``now`` (the clock under the lock by default; see the module docstring). ``worker`` is accepted
    for the brief's signature and not used: decisions are the ``decide`` job (R-REPLAY-BUDGET).
    Raises ``DeskError`` (exit 2 or 3) or ``AppendInvarianceError`` (3)."""

    del worker
    desk_root = Path(desk_root)
    return _guarded(
        desk_root,
        now,
        "tick",
        lambda now: _tick(desk_root, Path(store_root), now, notices_log, armed),
    )


def _tick(
    desk_root: Path,
    store_root: Path,
    now: pd.Timestamp,
    notices_log: Path | None,
    armed: bool,
) -> TickReport:
    clock = time.monotonic()
    phases: dict[str, float] = {}

    def phase(name: str, since: float) -> float:
        phases[name] = time.monotonic() - since
        return time.monotonic()

    desk, checkpoint, ledgers = _open(desk_root, now)
    recorded = _blocked(desk)
    committed = dict(ledgers.committed)
    store = parity.open_store(desk, store_root)
    chain, detector, incidents = _detector(
        store, None if notices_log is None else Path(notices_log), armed, now
    )
    start = checkpoint.time
    states = checkpoint.engine_states()
    mark = phase("checks", clock)

    if now == checkpoint.now:  # the same instant again: nothing to write (a commit is later)
        path = parity.check_path(
            desk, store, committed, through=start, now=now, states=states, chain=chain
        )
        if path.broken:
            raise PathParityError(path.detail)
        return _idle(desk, checkpoint, now, detector, recorded, store, path, None, clock, phases)

    # forward facts: adopted once, at their availability
    held = {member: sorted(states[member].holdings) for member in desk.members}
    adoption = forward.adopt_exits(
        store, committed["exits"], published_through=start, now=now, chain=chain, held=held
    )
    adopted = forward.adopt_terminations(
        store, committed["terminations"], published_through=start, now=now
    )
    incidents += list(adoption.incidents)
    exits = records.typed("exits", pd.concat([committed["exits"], adoption.rows]))
    terminations = records.typed("terminations", pd.concat([committed["terminations"], adopted]))
    mark = phase("adopt", mark)

    # the watermark, the store's horizon, and the first Monday whose book is not published
    funding_end = utc(store.manifest["funding_end"]).floor("h")
    limit = max(start, min((now - WATERMARK).floor("h"), store.end, funding_end))
    waiting = None
    monday = _undecided(start, limit, set(committed["books"]["decision_time"]))
    if monday is not None:
        limit = monday
        waiting = f"the book of {monday.date()} is not published yet (the decide job)"
        overdue = now - (monday + WATERMARK)
        if overdue > pd.Timedelta(hours=POLICY.paper.decision_wait_alert_hours):
            incidents.append(
                {
                    "time": now,
                    "kind": "DECISION-LATE",
                    "member": "",
                    "symbol": "",
                    "detail": json.dumps(
                        {"monday": records.iso(monday), "overdue_hours": overdue / HOUR},
                        sort_keys=True,
                    ),
                }
            )

    # the hours [start, limit)
    new: dict[str, list[pd.DataFrame]] = {name: [] for name in records.LEDGERS}
    new["exits"].append(adoption.rows)
    new["terminations"].append(adopted)
    hours = 0
    if limit > start:
        weeks = {
            m: paper.member_weeks(
                committed["books"],
                m,
                live_from=desk.launch,
                publications=paper.publication_schedule(desk.root, committed["books"]),
            )
            for m in desk.members
        }
        market = forward.desk_market(desk, store, limit, weeks, exits, terminations)
        due = {m: paper.due_books(weeks[m], desk.config(m)) for m in desk.members}
        ended = forward.adopted_terminations(terminations)
        runs = paper.run_hours(desk, states, market, start, limit, due, ended)
        hours = int((limit - start) // HOUR)
        for member in desk.members:
            frames = paper.recorder_frames(runs[member])
            for name in records.ENGINE_LEDGERS:
                first = paper.next_seq(committed[name], member)
                new[name].append(paper.engine_rows(name, member, frames[name], first, now))
            for when, symbol, kind, detail in runs[member].recorder.events:
                if kind in _ENGINE_INCIDENTS:
                    incidents.append(
                        {
                            "time": when,
                            "kind": kind,
                            "member": member,
                            "symbol": symbol,
                            "detail": detail,
                        }
                    )
        hourly_new = paper.hourly_rows(desk, runs, now)
        new["hourly"].append(hourly_new)
        hourly_all = records.typed("hourly", pd.concat([committed["hourly"], hourly_new]))
        new["daily"].append(
            paper.daily_rows(desk, hourly_all, paper.complete_days(start, limit, desk.launch), now)
        )
    if incidents:
        new["incidents"].append(_incident_rows(committed["incidents"], incidents, now))
    mark = phase("hours", mark)

    # the record to publish, its path parity, the commit
    candidate = {
        name: records.combine(
            name,
            committed[name],
            pd.concat(new[name], ignore_index=True) if new[name] else records.empty_ledger(name),
        )
        for name in records.LEDGERS
    }
    path = parity.check_path(
        desk, store, candidate, through=limit, now=now, states=states, chain=chain
    )
    mark = phase("path_parity", mark)
    if path.broken:
        raise PathParityError(f"nothing published: {path.detail}")
    unchanged = all(len(candidate[n]) == len(committed[n]) for n in records.LEDGERS)
    if unchanged and limit == start and not ledgers.residue_rows:
        return _idle(desk, checkpoint, now, detector, recorded, store, path, waiting, clock, phases)
    body = _commit(
        desk,
        checkpoint,
        ledgers,
        candidate,
        time=limit,
        now=now,
        states=states,
        store={"id": store.id, "end": records.iso(store.end)},
        job="tick",
    )
    phase("commit", mark)
    report = TickReport(
        desk=desk.spec.name,
        now=now,
        state=WAITING if waiting is not None else (TICKED if limit > start else IDLE),
        start=start,
        end=limit,
        hours=hours,
        incidents=tuple(_jsonable_incident(i) for i in incidents),
        waiting=waiting if waiting is not None else _lag(now, limit, store),
        path=path,
        checkpoint=body["hash"],
        dropped_residue=ledgers.residue_rows,
        timings={**phases, "total": time.monotonic() - clock},
    )
    write_tick(desk, report, candidate, detector, recorded, store)
    return report


def _lag(now: pd.Timestamp, stop: pd.Timestamp, store: CausalStore) -> str | None:
    """Why the processing stopped before the watermark (None when it reached it)."""

    horizon = (now - WATERMARK).floor("h")
    if stop >= horizon:
        return None
    return f"the store has committed through {store.end} (funding {store.manifest['funding_end']})"


def _idle(
    desk: Desk,
    checkpoint: records.Checkpoint,
    now: pd.Timestamp,
    detector: Mapping[str, Any],
    recorded: Mapping[str, Any] | None,
    store: CausalStore,
    path: ParityReport,
    waiting: str | None,
    clock: float,
    phases: Mapping[str, float],
) -> TickReport:
    """A tick with nothing new to publish: the checkpoint stands, the status is refreshed."""

    report = TickReport(
        desk=desk.spec.name,
        now=now,
        state=WAITING if waiting is not None else IDLE,
        start=checkpoint.time,
        end=checkpoint.time,
        hours=0,
        incidents=(),
        waiting=waiting if waiting is not None else _lag(now, checkpoint.time, store),
        path=path,
        checkpoint=checkpoint.hash,
        timings={**phases, "total": time.monotonic() - clock},
    )
    write_tick(desk, report, desk.ledgers(checkpoint).committed, detector, recorded, store)
    return report


# --------------------------------------------------------------------------------------------------
# the Monday decision


def decide(
    desk_root: Path,
    *,
    store_root: Path,
    now: pd.Timestamp | None = None,
    worker: WorkerSpec,
    runtime: StrategyRuntime | None = None,
    cache: Path | None = None,
) -> DecideReport:
    """Decide every Monday that is due (see the module docstring), in order, sharing replays
    through ``cache``. Raises ``DeskError`` -- ``DecisionParityError`` when an earlier week does
    not reproduce (``decision.json`` BROKEN), ``DeskTransientError`` when a timeout flip survives
    the retry (``decision.json`` UNVERIFIED, nothing published) -- or ``AppendInvarianceError``."""

    desk_root = Path(desk_root)
    return _guarded(
        desk_root,
        now,
        "decide",
        lambda stamp: _decide(
            desk_root,
            Path(store_root),
            stamp,
            worker,
            runtime,
            cache,
            completion_clock=(lambda: pd.Timestamp.now(tz="UTC")) if now is None else (lambda: now),
        ),
    )


def _decide(
    desk_root: Path,
    store_root: Path,
    now: pd.Timestamp,
    worker: WorkerSpec,
    runtime: StrategyRuntime | None,
    cache: Path | None,
    completion_clock=None,
) -> DecideReport:
    clock = time.monotonic()
    desk, checkpoint, ledgers = _open(desk_root, now)
    _blocked(desk)
    store = parity.open_store(desk, store_root)
    journaled = replay.read_journal(desk)
    reenabled = replay.reenablements(desk, journaled)
    committed = dict(ledgers.committed)
    books = committed["books"]
    decided = set(books["decision_time"])
    monday = desk.launch if not decided else max(decided) + WEEK
    decisions: list[tuple[str, pd.Timestamp, str]] = []
    incidents: list[dict[str, Any]] = []
    replays: dict[str, dict[str, Any]] = {}
    added: list[pd.DataFrame] = []
    proof: ParityReport | None = None
    waiting = None
    while True:
        waiting = _ready(monday, now, store)
        if waiting is not None:
            break
        streams = {}
        for member in desk.members:
            seq = paper.next_seq(books, member)
            if replay.vetoed_at(desk, member, monday, reenabled):
                verdict = str(desk.vetoes[member]["record"])[:16]
                rows = paper.vetoed_row(member, monday, seq, now, verdict)
                decisions.append((member, monday, paper.VETOED))
            else:
                reference = replay.reference_weeks(desk, member, books, monday)
                try:
                    run = parity.replay_member(
                        desk,
                        member,
                        store,
                        through=monday,
                        reference=reference,
                        worker=worker,
                        runtime=runtime,
                        cache=cache,
                        skip=replay.lost_reference(desk, member, books, monday),
                    )
                except DecisionParityError as error:
                    state = parity.UNVERIFIED if error.operational else BROKEN
                    cause = parity.TIMEOUT_FLIP if error.operational else ""
                    report = ParityReport(
                        parity.DECISION, state, monday, str(error), (str(error),), cause=cause
                    )
                    parity.record_decision(desk, report, now)
                    if error.operational:
                        raise DeskTransientError(
                            f"the decision of {monday.date()} is not published: {error}"
                        ) from error
                    raise
                week = run.stream.weeks[-1]
                streams[member] = run.stream.sha256()
                replays[member] = {"seconds": run.seconds, "cached": run.cached, "key": run.key}
                cause = week.lost_cause if week.lost else None  # R-WORKER-LOST, the record
                rows = paper.book_rows(member, [week], seq, now)
                decisions.append((member, monday, week.status))
                if week.status != "valid":
                    detail = records.normalise_detail(week.status, week.detail)[:500]
                    incidents.append(
                        {
                            "time": monday,
                            "kind": "BOOK-INVALID",
                            "member": member,
                            "symbol": "",
                            "detail": json.dumps(
                                {"status": week.status, "detail": detail, "worker_lost": cause},
                                sort_keys=True,
                            ),
                        }
                    )
            added.append(rows)
            books = records.typed("books", pd.concat([books, rows], ignore_index=True))
        proof = ParityReport(
            parity.DECISION,
            parity.OK,
            monday - WEEK,
            f"the decision of {monday.date()} replayed every earlier week",
            (),
            streams,
        )
        monday += WEEK
    if not added:
        completed = max(now, completion_clock()) if completion_clock is not None else now
        paper.publish_books(
            desk_root,
            books,
            live_from=desk.launch,
            completed_at=completed,
            checkpoint_sha=checkpoint.hash,
            clock=completion_clock,
        )
        return _decided(desk, now, IDLE, (), (), waiting, None, checkpoint.hash, replays, clock)
    # Publish availability after all replay computation, so no sleeve buys an earlier open.
    completed = max(now, completion_clock()) if completion_clock is not None else now
    for frame in added:
        frame[paper.AVAILABLE] = completed
    now = completed
    candidate = dict(committed)
    candidate["books"] = records.combine("books", committed["books"], pd.concat(added))
    if incidents:
        candidate["incidents"] = records.combine(
            "incidents",
            committed["incidents"],
            _incident_rows(committed["incidents"], incidents, now),
        )
    # a dead job's residue is discarded with this commit: every ledger is written again
    body = _commit(
        desk,
        checkpoint,
        ledgers,
        candidate,
        time=checkpoint.time,
        now=now,
        states=checkpoint.engine_states(),
        store=checkpoint.store,
        job="decide",
    )
    # Availability is observed after all serialization, ledger fsyncs and checkpoint publication.
    published_at = max(now, completion_clock()) if completion_clock is not None else now
    paper.publish_books(
        desk_root,
        candidate["books"],
        live_from=desk.launch,
        completed_at=published_at,
        checkpoint_sha=body["hash"],
        clock=completion_clock,
    )
    if proof is not None:
        parity.record_decision(desk, proof, now)
    return _decided(
        desk,
        now,
        DECIDED,
        tuple(decisions),
        tuple(_jsonable_incident(i) for i in incidents),
        waiting,
        proof,
        body["hash"],
        replays,
        clock,
    )


def _decided(
    desk: Desk,
    now: pd.Timestamp,
    state: str,
    decisions: tuple,
    incidents: tuple,
    waiting: str | None,
    proof: ParityReport | None,
    checkpoint: str,
    replays: Mapping[str, Mapping[str, Any]],
    clock: float,
) -> DecideReport:
    report = DecideReport(
        desk=desk.spec.name,
        now=now,
        state=state,
        decisions=decisions,
        incidents=incidents,
        waiting=waiting,
        decision=proof,
        checkpoint=checkpoint,
        replays=dict(replays),
    )
    status.write_decide(desk, report, seconds=time.monotonic() - clock)
    return report


# --------------------------------------------------------------------------------------------------
# deploy and the bridge


def _bridge_rows(
    member: str, hourly: pd.Series, daily: pd.Series, *, now: pd.Timestamp, source: str
) -> dict[str, pd.DataFrame]:
    return {
        "bridge_hourly": records.rows_frame(
            "bridge_hourly",
            [
                {
                    "member": member,
                    "time": t,
                    "equity": float(v),
                    "official": False,
                    "source": source,
                    AVAILABLE: now,
                }
                for t, v in hourly.items()
            ],
        ),
        "bridge_daily": records.rows_frame(
            "bridge_daily",
            [
                {
                    "member": member,
                    "day": d,
                    "return": float(v),
                    "official": False,
                    "source": source,
                    AVAILABLE: now,
                }
                for d, v in daily.items()
            ],
        ),
    }


def _bridge_candidate(
    desk: Desk,
    store: CausalStore,
    committed: Mapping[str, pd.DataFrame],
    member: str,
    hourly: pd.Series,
    daily: pd.Series,
    *,
    now: pd.Timestamp,
    source: str,
) -> tuple[dict[str, pd.DataFrame], int]:
    """The ledgers with ``member``'s bridge rows, and how many rows that adds. Refuses rows that
    rewrite committed ones (``AppendInvarianceError``) or that are not the desk's frozen reference
    of the bridge window (``HistoricalParityError``; a vetoed sleeve's: its share in cash, exactly).
    """

    if member not in desk.members:
        raise DeskRefusalError(f"{member} is not a member of {desk.spec.name}")
    candidate = dict(committed)
    added = 0
    for name, frame in _bridge_rows(member, hourly, daily, now=now, source=source).items():
        merged = records.combine(name, candidate[name], frame)
        added += len(merged) - len(candidate[name])
        candidate[name] = merged
    reference = paper.bridge_reference(desk, store, member)
    exact = member in desk.vetoes  # a vetoed sleeve's cash bridge: exactly its share
    for given, expected, what in ((hourly, reference[0], "hourly"), (daily, reference[1], "daily")):
        same_index = list(pd.DatetimeIndex(given.index)) == list(expected.index)
        values = [float(v) for v in given.to_numpy()]
        wanted = [float(v) for v in expected.to_numpy()]
        close = same_index and all(
            (a == b) if exact else paper.tolerance_equal(a, b)
            for a, b in zip(values, wanted, strict=True)
        )
        if not close:
            raise HistoricalParityError(
                f"{member}'s {what} bridge rows are not the desk's frozen reference of "
                f"[{desk.bridge_start}, {desk.launch})"
                + (" (a vetoed sleeve's cash, exactly)" if exact else "")
            )
    return candidate, added


def load_bridge(
    desk_root: Path,
    member: str,
    hourly: pd.Series,
    daily: pd.Series,
    *,
    now: pd.Timestamp | None = None,
    source: str,
    store_root: Path,
) -> int:
    """Load ``member``'s catch-up bridge into a deployed desk (the deploy script's ``bridge``
    subcommand: a lane deployed with the desk's own reference, whose Task 32 rows arrive later).
    Rows are final once written: loading one again with another value or source is
    ``AppendInvarianceError``; rows that are not the desk's frozen reference of the bridge window
    are ``HistoricalParityError``. Takes the desk's lock and commits at ``now`` (later than the last
    commit). Returns the rows added."""

    desk_root = Path(desk_root)

    def run(now: pd.Timestamp) -> int:
        desk, checkpoint, ledgers = _open(desk_root, now)
        store = parity.open_store(desk, store_root)
        candidate, added = _bridge_candidate(
            desk, store, ledgers.committed, member, hourly, daily, now=now, source=source
        )
        if not added:
            return 0
        _commit(
            desk,
            checkpoint,
            ledgers,
            candidate,
            time=checkpoint.time,
            now=now,
            states=checkpoint.engine_states(),
            store=checkpoint.store,
            job="bridge",
        )
        return added

    return _guarded(desk_root, now, "bridge", run)


def _bind_stream_files(
    verdict: journal.Record | Mapping[str, Any],
    streams: Mapping[str, BookStream],
    stream_files: Mapping[str, Path] | None,
) -> None:
    """Each lane's frozen stream is the file the catch-up journaled (Task 34 polish).

    A real ``catchup_verdict`` records every member's frozen stream file (``streams[team]``: its
    path and ``sha256``, bytes that include the lost-worker record, which ``stream_sha`` leaves
    out). When the verdict holds that record, or ``stream_files`` are given, each lane's file must
    be given, its sha256 must be the journaled one, and its stream must be the one deployed. A
    forged lost mark -- the one place the record could enter -- cannot then hide a break at a
    cash week. Refused (``DeskRefusalError``) otherwise."""

    payload = verdict.payload if isinstance(verdict, journal.Record) else verdict
    journaled = payload.get("streams")
    if journaled is None and stream_files is None:
        return  # a verdict that records no stream (not one run_catchup journals) binds none
    recorded = {
        lane_key(str(team)): entry
        for team, entry in (journaled.items() if isinstance(journaled, Mapping) else ())
        if isinstance(entry, Mapping)
    }
    for lane, stream in streams.items():
        entry = recorded.get(lane)
        if entry is None or not isinstance(entry.get("sha256"), str):
            raise DeskRefusalError(
                f"{lane}: the catch-up verdict journals no frozen stream file: deploy cannot bind "
                "the stream's lost-worker record"
            )
        if stream_files is None or lane not in stream_files:
            raise DeskRefusalError(
                f"{lane}: the catch-up verdict journals its frozen stream file "
                f"({entry.get('path')}); pass that file so its bytes are checked"
            )
        path = Path(stream_files[lane])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != entry["sha256"]:
            raise DeskRefusalError(
                f"{lane}: {path} (sha256 {digest[:12]}) is not the frozen stream file the "
                f"catch-up journaled ({str(entry['sha256'])[:12]}): deploy refused"
            )
        if BookStream.from_frame(pd.read_parquet(path)) != stream:
            raise DeskRefusalError(
                f"{lane}: the stream given is not the one in {path}, the file the catch-up "
                "journaled: deploy refused"
            )


def _refuse_on_a_stop(journal_path: Path) -> None:
    """R-POINT-OF-NO-RETURN-ENFORCED (Task 38): no desk is deployed while the user's stop is in
    force -- a hold not lifted by a resume, a cancel of the tournament (``user_word.stop_problem``,
    the reading the status and the launch share)."""

    from crypto_trade.tournament.v8 import user_word  # noqa: PLC0415 -- deploy only, never a tick

    try:
        stopped = user_word.stop_problem(journal.read(journal_path))
    except journal.JournalError as error:
        raise DeskRefusalError(f"the journal does not verify: {error}") from error
    if stopped is not None:
        raise DeskRefusalError(f"deploy refused: {stopped}")


def _bind_candidates(
    verdict: journal.Record, members: Mapping[str, Path], journal_path: Path
) -> dict[str, str]:
    """Ruling R-DESK-IS-FROZEN (Task 38): each lane's strategy file is its team's frozen candidate.

    The sha256 of every member file must be the candidate sha the frozen field binds for that
    team -- read from the freeze record ``field_frozen`` journaled and from the catch-up's
    ``official_evaluated`` record of the verdict's attempt, which must agree
    (``catchup.frozen_candidates``). A wrong path (another finalist's file, an older candidate)
    is refused here, before anything is written, never found at the desk's first decision.
    Returns ``{lane: sha256}``, which the desk's binding records."""

    from crypto_trade.tournament.v8 import catchup  # noqa: PLC0415 -- deploy only, never a tick

    try:
        frozen = catchup.frozen_candidates(journal.read(journal_path), verdict.payload)
    except (catchup.CatchupRefused, journal.JournalError) as error:
        raise DeskRefusalError(f"deploy refused: {error}") from None
    by_lane = {lane_key(team): sha for team, sha in frozen.items()}
    bound: dict[str, str] = {}
    for lane, path in members.items():
        expected = by_lane.get(lane)
        if expected is None:
            raise DeskRefusalError(f"{lane}: the frozen field binds no candidate for it")
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if digest != expected:
            raise DeskRefusalError(
                f"{lane}: {path} (sha256 {digest[:12]}) is not the frozen candidate "
                f"({expected[:12]}) the freeze record and the catch-up bind: deploy refused"
            )
        bound[lane] = digest
    return bound


def _verdict(
    journal_path: Path, name: str, lanes: Sequence[str], launch: pd.Timestamp
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], journal.Record]:
    """The latest ``catchup_verdict`` journaled for the desk -- required (fix round 2, minor 1: no
    deploy ignores a veto) -- and the binding of every lane it vetoed (its sequence, record sha and
    codes; R-VETOED-SLEEVE). Refused (``DeskRefusalError``) when the journal does not verify, holds
    no verdict for ``name``, or its verdict does not name every lane; ``ValueError`` when the
    verdict is for another launch Monday."""

    try:
        records_ = journal.read(journal_path)
    except journal.JournalError as error:
        raise DeskRefusalError(f"the journal does not verify: {error}") from error
    verdict = replay.latest_verdict(records_, name)
    if verdict is None:
        raise DeskRefusalError(
            f"the journal {journal_path} holds no catchup_verdict for {name}: deploy refused"
        )
    if verdict.payload.get("launch") is not None and utc(str(verdict.payload["launch"])) != launch:
        raise ValueError(f"the catch-up verdict of {name} is for another launch Monday")
    named = {
        lane_key(str(member["team"]))
        for member in verdict.payload.get("members") or []
        if isinstance(member, Mapping) and "team" in member
    }
    if set(lanes) - named:
        raise DeskRefusalError(
            f"the catch-up verdict of {name} (sequence {verdict.sequence}) does not name "
            f"{sorted(set(lanes) - named)}: deploy refused"
        )
    vetoes = {}
    for team, codes in replay.verdict_vetoes(verdict).items():
        lane = lane_key(team)
        if lane in lanes:
            vetoes[lane] = {
                "sequence": verdict.sequence,
                "record": verdict.record_sha256,
                "codes": sorted(codes),
            }
    return {"sequence": verdict.sequence, "record": verdict.record_sha256}, vetoes, verdict


def deploy(
    desk_root: Path,
    *,
    name: str,
    construction: str,
    members: Mapping[str, Path],
    streams: Mapping[str, BookStream],
    secret_start: int,
    launch: pd.Timestamp,
    store_root: Path,
    now: pd.Timestamp,
    bridge_start: pd.Timestamp | None = None,
    bridge: Mapping[str, tuple[pd.Series, pd.Series]] | None = None,
    stream_shas: Mapping[str, str] | None = None,
    salt: bytes | None = None,
    journal_path: Path,
    stream_files: Mapping[str, Path] | None = None,
) -> DeskSpec:
    """Deploy a desk at ``desk_root`` (absent or empty), written whole or not at all.

    ``members`` maps each lane to its strategy file; ``streams`` to its frozen book stream: the
    official continuous pass from the secret start (``secret_start`` Mondays before the IS start,
    from the freeze/release record) through the week before ``launch``. ``stream_shas`` (the
    official scorecards' ``stream_sha``) and ``salt`` (the freeze salt, whose ``secret_start`` must
    be ``secret_start``) are checked when given. ``journal_path`` (required): the organizer's
    journal, whose latest ``catchup_verdict`` for ``name`` must exist and name every lane; it binds
    the verdict and every lane it vetoed (R-VETOED-SLEEVE); no desk is deployed while the user's
    stop is in force there (a hold, a cancel of the tournament: :func:`_refuse_on_a_stop`).
    ``stream_files`` maps each lane to
    the frozen stream file ``streams`` was read from; a verdict that journals the stream files (as
    every catch-up does) requires them, and each must be the journaled file, byte for byte
    (:func:`_bind_stream_files`). Each member file must hash to its team's frozen candidate, as
    the freeze record and the catch-up bind it (:func:`_bind_candidates`, R-DESK-IS-FROZEN); the
    binding records each lane's sha256 (``candidates``). The bridge
    window ``[bridge_start, launch)`` defaults to the catch-up start; ``bridge`` gives Task 32's
    catch-up rows per lane (hourly equity and daily returns), which must be the desk's own frozen
    reference -- a vetoed lane's its share flat in cash -- or the deploy is refused and nothing is
    left; without them the desk loads that reference. Weights: 1 for ``single``; ``1 / n`` each for
    ``sleeves``."""

    desk_root, store_root = Path(desk_root), Path(store_root)
    now, launch = utc(now), utc(launch)
    assert_monday(launch)
    lanes = list(members)
    for lane in lanes:
        if lane_key(lane) != lane:
            raise ValueError(f"lane {lane!r} is not filename-safe (use manifest.lane_key)")
    weights = [1.0] if construction == SINGLE else [1.0 / len(lanes)] * len(lanes)
    check_construction(construction, lanes, weights)
    if set(streams) != set(lanes):
        raise ValueError(f"streams name {sorted(streams)}, the members are {sorted(lanes)}")
    start = paper.pass_start(secret_start)
    if salt is not None:
        from crypto_trade.tournament.v8.official import secret_start as salted  # noqa: PLC0415

        if salted(salt) != secret_start:
            raise ValueError("the secret start is not the one the freeze salt draws")
    bridge_start = utc(POLICY.windows.catchup_start) if bridge_start is None else utc(bridge_start)
    assert_monday(bridge_start)
    if not start <= bridge_start < launch:
        raise ValueError(f"the bridge {bridge_start} is not inside [{start}, {launch})")
    expected = list(mondays(start, launch))
    for lane, stream in streams.items():
        if any(week.lost is None for week in stream.weeks):
            raise ValueError(
                f"{lane}: the frozen stream carries no lost-worker record (written before "
                "R-LOST-EXPLICIT): re-run the catch-up"
            )
        found = [week.decision_time for week in stream.weeks]
        if found != expected:
            raise ValueError(
                f"{lane}: the frozen stream must be every Monday from the pass start {start} "
                f"(S={secret_start}) to the launch {launch}: {len(found)} weeks, first "
                f"{found[0] if found else None}"
            )
        if stream_shas is not None and stream.sha256() != stream_shas[lane]:
            raise ValueError(f"{lane}: the frozen stream's sha is not the official stream_sha")
    if desk_root.exists() and any(desk_root.iterdir()):
        raise FileExistsError(f"{desk_root} is not empty: a desk is deployed once")
    store = CausalStore.open(store_root, verify="appendlog")
    first = min(
        launch - pd.Timedelta(hours=forward.MARKET_PREFIX_HOURS),
        bridge_start - pd.Timedelta(hours=POLICY.costs.participation_lookback_hours),
    )
    if store.start > first or store.end < launch:
        raise ValueError(
            f"the forward store [{store.start}, {store.end}) does not hold [{first}, {launch})"
        )
    verdict, vetoes, record = _verdict(Path(journal_path), name, lanes, launch)
    _refuse_on_a_stop(Path(journal_path))
    _bind_stream_files(record, streams, stream_files)
    candidates = _bind_candidates(record, members, Path(journal_path))  # R-DESK-IS-FROZEN
    binding = {
        "secret_start": int(secret_start),
        "launch": records.iso(launch),
        "bridge_start": records.iso(bridge_start),
        "base": str(store.manifest["base"]),
        "verdict": verdict,
        "vetoes": vetoes,
        "candidates": candidates,
    }
    desk_root.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{desk_root.name}.deploy-", dir=desk_root.parent))
    try:
        for lane in lanes:
            source = strategy_path(staging, lane)
            source.parent.mkdir(parents=True)
            source.write_bytes(Path(members[lane]).read_bytes())
            source.chmod(0o444)
            source.parent.chmod(0o555)
            streams[lane].to_frame().to_parquet(stream_path(staging, lane), index=False)
            stream_path(staging, lane).chmod(0o444)
        record = {
            "schema": records.DESK_SCHEMA,
            "name": name,
            "construction": construction,
            "members": lanes,
            "weights": weights,
            "binding": binding,
            "bundle": build_bundle(staging, lanes, weights, construction, binding),
            "journal": str(Path(journal_path).resolve()),
            "deployed_at": records.iso(now),
        }
        records.write_json_atomic(staging / records.DESK_FILE, record)
        staged = paper.open_desk(staging)
        ledgers = {ledger: records.empty_ledger(ledger) for ledger in records.LEDGERS}
        for lane in lanes:  # the bridge: Task 32's rows, or the desk's own reference
            given = None if bridge is None else bridge.get(lane)
            rows = paper.bridge_reference(staged, store, lane) if given is None else given
            ledgers, _ = _bridge_candidate(
                staged,
                store,
                ledgers,
                lane,
                rows[0],
                rows[1],
                now=now,
                source="desk-reference" if given is None else "catch-up",
            )
        states = {member: initial_state(launch, staged.config(member)) for member in lanes}
        body = records.seal_checkpoint(
            name=staged.spec.name,
            bundle=staged.spec.bundle_digest,
            members=staged.members,
            seq=0,
            time=launch,
            now=now,
            states=states,
            ledgers=ledgers,
            store={"id": store.id, "end": records.iso(store.end)},
            previous=hashchain.ZERO,
        )
        records.commit(staging, ledgers=None, candidate=ledgers, body=body, job="deploy")
        if desk_root.exists():
            desk_root.rmdir()
        os.rename(staging, desk_root)
    finally:
        if staging.exists():
            _remove(staging)
    desk = paper.open_desk(desk_root)
    _write_deployed(desk, now, store)
    return desk.spec


def _write_deployed(desk: Desk, now: pd.Timestamp, store: CausalStore) -> None:
    checkpoint = desk.checkpoint()
    report = TickReport(
        desk=desk.spec.name,
        now=now,
        state=DEPLOYED,
        start=checkpoint.time,
        end=checkpoint.time,
        hours=0,
        incidents=(),
        waiting=None,
        path=ParityReport(parity.PATH, parity.UNVERIFIED, None, "deployed; no tick yet"),
        checkpoint=checkpoint.hash,
    )
    write_tick(desk, report, desk.ledgers(checkpoint).committed, {"state": "UNKNOWN"}, None, store)


def _remove(path: Path) -> None:
    for item in [path, *path.rglob("*")]:
        if item.is_dir() and not item.is_symlink():
            item.chmod(0o755)
        elif item.exists() and not item.is_symlink():
            item.chmod(0o644)
    shutil.rmtree(path, ignore_errors=True)


def held_symbols(desk_roots: Sequence[Path]) -> list[str]:
    """Every symbol any of the desks holds, for the live append's ``held=`` (always fetched)."""

    symbols: set[str] = set()
    for root in desk_roots:
        for state in paper.open_desk(root).checkpoint().engine_states().values():
            symbols |= set(state.holdings)
    return sorted(symbols)


__all__ = [
    "DecideReport",
    "TickReport",
    "decide",
    "deploy",
    "held_symbols",
    "load_bridge",
    "tick",
]
