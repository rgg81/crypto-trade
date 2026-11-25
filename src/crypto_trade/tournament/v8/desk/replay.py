"""The decision replay: a member's ``decide()`` replayed from the secret start, shared through a
cache; and the vetoes and re-enables a desk reads from the journal (spec §10; Task 34; fix rounds 1
and 4: I2, C2, minor 6, R-TIMEOUT-SKIP).

**The replay.** A member's strategy state is rebuilt by replaying ``decide()`` in one worker
session from the secret start ``S`` (R-OFFICIAL-SECRET-START: ``S`` Mondays before the IS start)
through the Monday being decided. Every replayed week before it must hash, line for line, as the
frozen stream (before the launch) and the published book (from the launch) do
(``BookStream.sha256``, R-STREAM-HASH-CASH): that is decision parity. A vetoed week is not
compared (C2): the strategy decided something, the desk booked cash.

**A published timeout is final** (ruling R-TIMEOUT-SKIP, fix round 4). A week published as a
timeout -- in the frozen stream or the desk's books -- is a cash week for good: the replay skips it
(the broker's ``skip``: ``decide()`` is never called for it again) exactly as the live worker's
restart after the timeout did (the broker rebuilds a restarted worker by replaying the run's
earlier Mondays), so the strategy's state evolves through the same calls live and in replay. A
published-valid week must reproduce its book exactly: any difference is BROKEN, with no waiver.
Only a replay that times out on a published-valid week is ``operational``: the caller retries it
``POLICY.paper.flip_retries`` times, never from the cache, and then records UNVERIFIED (never
BROKEN); nothing is published from it.

**The shared cache** (ruling R-REPLAY-BUDGET). One replay per (source sha, ``S``, store id,
through) -- the runtime limits and the sandbox that bound its timeouts, and the published timeout
weeks it skips -- is shared across
desks: desk-k and the ensemble's sleeve k never replay twice. ``cache/<key>.parquet`` holds the
stream (``BookStream.to_frame``), ``cache/<key>.json`` its key fields and sha; a hit is read,
checked (its sha, its Mondays) and compared against this desk's own reference like a fresh replay.

**Vetoes and re-enables** (ruling R-VETOED-SLEEVE). The deploy binds, per vetoed lane, the
journaled ``catchup_verdict`` that vetoed it (its sequence and record sha256). A vetoed lane books a
cash week every Monday without calling ``decide()``, until a journaled ``user_decision`` re-enables
it: ``{"decision": {"sleeve_reenabled": {"desk": <desk>, "lane": <lane>, "monday": <ISO
Monday>}}}``, after the bound verdict. From that Monday on the lane is decided again, its replay
comparing only the frozen and the non-vetoed published weeks.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8 import journal
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.broker import (
    LauncherError,
    SubmissionError,
    WorkerSpec,
    lost_cause,
    run_strategy,
)
from crypto_trade.tournament.v8.context import LeakError
from crypto_trade.tournament.v8.desk.ledger import write_atomic
from crypto_trade.tournament.v8.desk.manifest import (
    STRATEGY_FILE,
    CheckpointError,
    DecisionParityError,
    DeploymentDriftError,
    DeskRefusalError,
    DeskTransientError,
)
from crypto_trade.tournament.v8.desk.paper import (
    WEEK,
    Desk,
    member_weeks,
    vetoed_weeks,
    week_digest,
)
from crypto_trade.tournament.v8.desk.records import REPLAY_DIR, iso, write_json_atomic
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.integrity import policy_limits
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import assert_monday, mondays, utc

CATCHUP_VERDICT = "catchup_verdict"  # Task 32's journal event
REENABLE = "sleeve_reenabled"  # a user_decision's decision key


# --------------------------------------------------------------------------------------------------
# what a replay must reproduce


def reference_weeks(
    desk: Desk, member: str, books: pd.DataFrame, before: pd.Timestamp
) -> list[WeekBook | None]:
    """The weeks a replay through ``before`` (exclusive) must reproduce: the frozen stream (the
    secret start to the launch) and the member's published books (the launch on), a vetoed week as
    ``None`` (not compared). They must be exactly the Mondays ``[pass_start, before)``. A week in
    them published as a timeout is final: the replay skips it (``timeouts``, R-TIMEOUT-SKIP)."""

    frozen = [w for w in desk.frozen_stream(member).weeks if w.decision_time < desk.launch]
    vetoed = vetoed_weeks(books, member)
    published = [
        None if w.decision_time in vetoed else w
        for w in member_weeks(books, member)
        if w.decision_time < before
    ]
    found = [w.decision_time for w in frozen] + [
        w.decision_time for w in member_weeks(books, member) if w.decision_time < before
    ]
    expected = list(mondays(desk.pass_start, before))
    if found != expected:
        raise CheckpointError(
            f"{member}: the frozen and published books are not the Mondays {desk.pass_start} .. "
            f"{before} ({len(found)} weeks, {len(expected)} Mondays)"
        )
    return [*frozen, *published]


# --------------------------------------------------------------------------------------------------
# the shared cache


def source_sha(desk: Desk, member: str) -> str:
    """The sha256 of the member's frozen source, as the bundle binds it."""

    return str(desk.record["bundle"]["files"][f"{member}/{STRATEGY_FILE}"])


def lost_reference(
    desk: Desk, member: str, books: pd.DataFrame, before: pd.Timestamp
) -> dict[pd.Timestamp, tuple[str, str]]:
    """The Mondays before ``before`` whose worker was lost (rulings R-TIMEOUT-SKIP, R-WORKER-LOST)
    with the ``(status, cause)`` they were booked with, read only from the broker's explicit
    record (R-LOST-EXPLICIT): ``lost`` on the frozen stream's weeks, ``worker_lost`` on the desk's
    books. A replay skips them all: ``decide()`` is never called for them again (the broker's
    ``skip``)."""

    weeks = [w for w in desk.frozen_stream(member).weeks if w.decision_time < desk.launch]
    weeks += [w for w in member_weeks(books, member) if w.decision_time < before]
    for week in weeks:
        lost_cause(week)  # a week without the record is refused (re-run the catch-up)
    return {w.decision_time: (w.status, w.lost_cause) for w in weeks if w.lost}


def cache_key(
    desk: Desk,
    member: str,
    store: CausalStore,
    through: pd.Timestamp,
    worker: WorkerSpec,
    runtime: StrategyRuntime,
    skip: Mapping[pd.Timestamp, tuple[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """The key of one replay: (source sha, S, store id, through), plus the runtime limits and the
    sandbox that bound its timeouts, and the published lost weeks it skips."""

    fields = {
        "source": source_sha(desk, member),
        "secret_start": desk.secret_start,
        "store": store.id,
        "through": iso(through),
        "runtime": [
            runtime.cpu_seconds_per_decision,
            runtime.wall_seconds_per_decision,
            runtime.max_memory_mb,
            runtime.run_seed,
        ],
        "sandbox": worker.sandbox,
        "skip": [[iso(t), *why] for t, why in sorted((skip or {}).items())],
    }
    body = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(body).hexdigest(), fields


def read_cache(cache: Path, key: str, decisions: Sequence[pd.Timestamp]) -> BookStream | None:
    """The cached stream of ``key`` -- with the broker's record of every lost worker in its frame
    -- checked (its sha, its Mondays, the record on every week), or None."""

    frame_path, meta_path = cache / f"{key}.parquet", cache / f"{key}.json"
    if not (frame_path.is_file() and meta_path.is_file()):
        return None
    try:
        meta = json.loads(meta_path.read_bytes())
        stream = BookStream.from_frame(pd.read_parquet(frame_path))
    except (ValueError, KeyError, TypeError, OSError):
        return None  # a damaged entry is a miss: replay again
    if stream.sha256() != meta.get("sha256") or [w.decision_time for w in stream.weeks] != list(
        decisions
    ):
        return None
    if any(week.lost is None for week in stream.weeks):
        return None  # an entry without the lost-worker record: replay again
    return stream


def write_cache(cache: Path, key: str, fields: Mapping[str, Any], stream: BookStream) -> None:
    write_atomic(cache / f"{key}.parquet", stream.to_frame())
    write_json_atomic(
        cache / f"{key}.json", {**fields, "sha256": stream.sha256(), "weeks": len(stream.weeks)}
    )


# --------------------------------------------------------------------------------------------------
# the replay


@dataclasses.dataclass(frozen=True)
class Replay:
    """One member's replay: its stream, the workers' Landlock reports, whether the shared cache
    served it, and how long it took."""

    member: str
    stream: BookStream
    landlock: tuple[object, ...]
    cached: bool
    seconds: float
    key: str
    lost: Mapping[pd.Timestamp, str] = dataclasses.field(default_factory=dict)


def _compare(desk: Desk, member: str, index: int, week: WeekBook, reference: Sequence) -> None:
    if index >= len(reference) or reference[index] is None:
        return
    recorded = reference[index]
    if week_digest(week) == week_digest(recorded):
        return
    flip = week.status == "timeout" and recorded.status == "valid"  # published timeouts: skipped
    raise DecisionParityError(
        f"{member}: the replayed decide() at {week.decision_time} returned a {week.status} week "
        f"that differs from the {'frozen' if week.decision_time < desk.launch else 'published'} "
        f"{recorded.status} week" + (" (a timeout explains it)" if flip else ""),
        operational=flip,
    )


def replay(
    desk: Desk,
    member: str,
    store: CausalStore,
    *,
    through: pd.Timestamp,
    reference: Sequence[WeekBook | None],
    worker: WorkerSpec,
    runtime: StrategyRuntime | None = None,
    cache: Path | None = None,
    skip: Mapping[pd.Timestamp, tuple[str, str]] | None = None,
) -> Replay:
    """Replay the member's ``decide()`` in one worker session over every Monday from the pass
    start through ``through`` (inclusive), or read it from the shared ``cache``. Each of the first
    ``len(reference)`` weeks must hash as its reference does, a ``None`` reference skipped; the
    first difference raises ``DecisionParityError`` (stopping the worker; ``operational`` when a
    timeout explains it). ``skip`` (``lost_reference``) names the lost weeks the replay books as
    cash without calling ``decide()``. The stream is cached with the weeks whose worker this run
    lost (``Replay.lost``), and recorded in the desk's ``replay/``.

    A worker that fails before any strategy code ran is ``DeskTransientError`` (R-LAUNCHER-FAULT);
    a frozen directory that is not a submission any more is drift; a store answer the context
    refuses is a refusal."""

    runtime = POLICY.runtime if runtime is None else runtime
    decisions = list(mondays(desk.pass_start, through + WEEK))
    if len(reference) > len(decisions) or [r.decision_time for r in reference if r is not None] != [
        d for d, r in zip(decisions, reference, strict=False) if r is not None
    ]:
        raise CheckpointError(f"{member}: the reference weeks are not the replay's first Mondays")
    started = time.monotonic()
    skip = dict(skip or {})
    key, fields = cache_key(desk, member, store, through, worker, runtime, skip)
    stream = None if cache is None else read_cache(cache, key, decisions)
    landlock: list[object] = []
    cached = stream is not None
    if stream is None:
        seen = [0]

        def check(week: WeekBook) -> None:
            _compare(desk, member, seen[0], week, reference)
            seen[0] += 1

        def started_worker(report: Mapping[str, object]) -> None:
            landlock.append(report.get("landlock"))

        try:
            stream = run_strategy(
                desk.strategy(member),
                store,
                decisions,
                limits=policy_limits(),
                runtime=runtime,
                worker=worker,
                on_week=check,
                on_up=started_worker,
                require_proc_cpu=worker.sandbox == "bwrap",
                skip=skip,
            )
        except LauncherError as error:
            raise DeskTransientError(
                f"{member}: the worker did not start: {error.reason}"
            ) from error
        except SubmissionError as error:
            raise DeploymentDriftError(
                f"{member}: the frozen source is not a submission: {error}"
            ) from error
        except LeakError as error:
            raise DeskRefusalError(
                f"{member}: the store served a row the context refused: {error}"
            ) from error
        if cache is not None:
            write_cache(cache, key, fields, stream)
    else:
        for index, week in enumerate(stream.weeks):
            _compare(desk, member, index, week, reference)
    seconds = time.monotonic() - started
    lost = {
        w.decision_time: w.lost_cause
        for w in stream.weeks
        if w.lost and w.decision_time not in skip
    }
    write_json_atomic(
        desk.root / REPLAY_DIR / f"{member}.json",
        {
            "key": key,
            "sha256": stream.sha256(),
            "weeks": len(stream.weeks),
            "through": iso(through),
            "cached": cached,
            "seconds": seconds,
            "workers": len(landlock),  # worker starts: more than one means a restart
            "skipped": [iso(t) for t in sorted(skip)],
            "lost": {iso(t): cause for t, cause in sorted(lost.items())},  # R-WORKER-LOST
        },
    )
    return Replay(member, stream, tuple(landlock), cached, seconds, key, lost)


# --------------------------------------------------------------------------------------------------
# vetoes and re-enables (the journal)


def latest_verdict(records: Sequence[journal.Record], desk_name: str) -> journal.Record | None:
    """The latest ``catchup_verdict`` journaled for ``desk_name`` (a later attempt supersedes)."""

    found = None
    for record in records:
        if record.event_type == CATCHUP_VERDICT and record.payload.get("desk") == desk_name:
            found = record
    return found


def verdict_vetoes(record: journal.Record) -> dict[str, list[str]]:
    """``{team: veto codes}`` of a ``catchup_verdict``'s vetoed members."""

    out = {}
    for member in record.payload.get("members") or []:
        if isinstance(member, Mapping) and member.get("verdict") == "vetoed":
            out[str(member["team"])] = [str(code) for code in member.get("codes") or []]
    return out


def read_journal(desk: Desk) -> list[journal.Record]:
    """The desk's journal, the catch-up verdict and every veto the deploy bound still in it
    (``DeploymentDriftError`` otherwise); none for a desk deployed without one."""

    if desk.journal is None:
        if desk.vetoes:
            raise DeploymentDriftError(f"{desk.spec.name} binds vetoes but names no journal")
        return []
    try:
        records = journal.read(desk.journal)
    except journal.JournalError as error:
        raise DeploymentDriftError(f"the desk's journal does not verify: {error}") from error
    by_sequence = {record.sequence: record for record in records}
    bound = {lane: entry for lane, entry in desk.vetoes.items()}
    verdict = desk.record.get("binding", {}).get("verdict")
    if verdict is not None:
        bound["the catch-up verdict"] = verdict
    for what, entry in bound.items():
        record = by_sequence.get(int(entry["sequence"]))
        if record is None or record.record_sha256 != entry["record"]:
            raise DeploymentDriftError(
                f"{what}: the journal no longer holds the catch-up verdict the deploy bound "
                f"(sequence {entry['sequence']})"
            )
    return records


def reenablements(desk: Desk, records: Sequence[journal.Record]) -> dict[str, pd.Timestamp]:
    """``{lane: effective Monday}`` of every vetoed lane a journaled ``user_decision`` re-enabled
    after its bound verdict (the earliest such Monday)."""

    out: dict[str, pd.Timestamp] = {}
    for record in records:
        if record.event_type != journal.USER_DECISION:
            continue
        decision = record.payload.get("decision") or {}
        entry = decision.get(REENABLE) if isinstance(decision, Mapping) else None
        if not isinstance(entry, Mapping) or entry.get("desk") != desk.spec.name:
            continue
        lane = str(entry.get("lane"))
        bound = desk.vetoes.get(lane)
        if bound is None or record.sequence <= int(bound["sequence"]):
            continue
        monday = utc(str(entry["monday"]))
        assert_monday(monday)
        out[lane] = min(monday, out.get(lane, monday))
    return out


def vetoed_at(
    desk: Desk, member: str, monday: pd.Timestamp, reenabled: Mapping[str, pd.Timestamp]
) -> bool:
    """Whether ``member`` books a vetoed cash week at ``monday``."""

    if member not in desk.vetoes:
        return False
    return not (member in reenabled and reenabled[member] <= monday)


__all__ = [
    "CATCHUP_VERDICT",
    "REENABLE",
    "Replay",
    "cache_key",
    "lost_reference",
    "latest_verdict",
    "read_cache",
    "read_journal",
    "reenablements",
    "reference_weeks",
    "replay",
    "source_sha",
    "verdict_vetoes",
    "vetoed_at",
    "write_cache",
]
