"""A paper desk's record on disk: the ledgers, the checkpoint and its commit chain, the status file
(spec §10; Task 34; fix round 1: I1 and minor 12).

**The directory** (``desk_root``)::

    desk.json, frozen/...          the deploy record and the frozen members (manifest.py)
    checkpoint.json                every member's EngineState and the ledgers' digests: the marker
    commits.jsonl                  the commit chain, one hash-chained entry per commit
    ledgers/<name>.parquet         the published record (LEDGERS)
    decision.json                  the last decision-parity proof; BROKEN blocks every tick
    replay/<lane>.parquet, .json   the member's last replayed stream and its sha
    status.json                    for the watchdog (Task 36)
    .tick.lock                     one job at a time (fcntl, non-blocking)

**The ledgers.** ``hourly`` (each member's mark and cash at every hour end, and the desk's: the
exact ``math.fsum`` of its members), ``daily`` (UTC days), the engine's ``fills``, ``funding``,
``events`` and ``positions``, ``books`` (each member's book per Monday), ``exits`` (each forward
delisting notice the desk adopted, and when), ``terminations`` (each forward no-notice termination
it adopted, and when it executes), ``incidents`` (for review), and the catch-up ``bridge_hourly``
and ``bridge_daily``, flagged non-official. Every row carries ``available_time``: the ``now`` of
the job that committed it. A committed row is final (``desk/ledger.py``).

**The commit** (fix round 1, I1). A job -- the deploy, a tick, a Monday decision, a bridge load --
writes every ledger it changed, each atomically, then the checkpoint, then one entry of the commit
chain. The checkpoint is the commit marker: it records the job's ``now`` and the digest of each
ledger's committed rows, those with ``available_time <= now``. A row written after the
checkpoint's ``now`` belongs to a job that died before its marker. It was never committed: the next
job discards it and derives those hours again from the checkpoint, with its own ``now``. A partial
commit is never compared with what replaces it, so it can never read as a parity or an
append-invariance break. The rule is sound because every commit is strictly later than the one
before (the engine refuses one that is not; the deploy is the first, staged and renamed whole).

**The commit chain** (minor 12). ``commits.jsonl`` is a hash chain (``hashchain``) whose last
entry names the checkpoint's sequence and hash, and every checkpoint names the one before it. A
checkpoint restored from a backup, rolled back or replaced no longer ends the chain: refused. A job
that died between its checkpoint and its chain entry leaves the checkpoint exactly one step ahead,
with the right ``previous``; the next job, holding the lock, appends the missing entry.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.desk.common import jsonable
from crypto_trade.tournament.v8.desk.ledger import (
    AVAILABLE,
    LedgerError,
    ledger_digest,
    merge_rows,
    read_ledger,
    write_atomic,
)
from crypto_trade.tournament.v8.desk.manifest import CheckpointError
from crypto_trade.tournament.v8.engine import (
    EVENT_COLUMNS,
    FILL_COLUMNS,
    FUNDING_COLUMNS,
    POSITION_COLUMNS,
    EngineState,
)
from crypto_trade.tournament.v8.market import aware_utc
from crypto_trade.tournament.v8.windows import utc

DESK_FILE = "desk.json"
CHECKPOINT = "checkpoint.json"
COMMITS = "commits.jsonl"
STATUS = "status.json"
DECISION = "decision.json"
LOCK = ".tick.lock"
LEDGER_DIR = "ledgers"
REPLAY_DIR = "replay"
DESK_SCHEMA = "top40-v8-desk-v1"
CHECKPOINT_SCHEMA = "top40-v8-desk-checkpoint-v1"
STATUS_SCHEMA = "top40-v8-desk-status-v1"

# Each ledger: its columns (name, kind) and its key. ``kind`` is str, ts (µs UTC), f8, i8 or bool.
_SEQ = (("member", "str"), ("seq", "i8"))
_AT = (AVAILABLE, "ts")


def _engine_columns(names: Sequence[str]) -> tuple[tuple[str, str], ...]:
    text = {"symbol", "reason", "kind", "detail"}
    times = {"time", "week"}
    return tuple(
        (name, "ts" if name in times else "str" if name in text else "f8") for name in names
    )


LEDGERS: Mapping[str, tuple[tuple[tuple[str, str], ...], tuple[str, ...]]] = {
    "hourly": (
        (("member", "str"), ("time", "ts"), ("equity", "f8"), ("cash", "f8"), _AT),
        ("member", "time"),
    ),
    "daily": (
        (
            ("member", "str"),
            ("day", "ts"),
            ("equity_open", "f8"),
            ("equity_close", "f8"),
            ("return", "f8"),
            _AT,
        ),
        ("member", "day"),
    ),
    "fills": ((*_SEQ, *_engine_columns(FILL_COLUMNS), _AT), ("member", "seq")),
    "funding": ((*_SEQ, *_engine_columns(FUNDING_COLUMNS), _AT), ("member", "seq")),
    "events": ((*_SEQ, *_engine_columns(EVENT_COLUMNS), _AT), ("member", "seq")),
    "positions": ((*_SEQ, *_engine_columns(POSITION_COLUMNS), _AT), ("member", "seq")),
    "books": (
        (
            *_SEQ,
            ("decision_time", "ts"),
            ("status", "str"),  # valid, invalid, error, timeout -- or vetoed (C2)
            ("detail", "str"),
            ("has_book", "bool"),
            ("symbol", "str"),
            ("weight", "f8"),
            ("stop", "f8"),
            ("worker_lost", "bool"),  # R-WORKER-LOST: its decide() never returned
            ("lost_cause", "str"),  # broker.LOST_CAUSES, "" when it returned
            _AT,
        ),
        ("member", "seq"),
    ),
    "exits": (
        (
            ("notice_id", "str"),
            ("symbol", "str"),
            ("announced_at", "ts"),
            ("observed_at", "ts"),
            ("observed_from", "str"),  # "log" (the detector's) or "store" (its availability)
            ("settlement_at", "ts"),
            ("exit_time", "ts"),
            ("late", "bool"),
            ("adopted_through", "ts"),  # the first unpublished hour when the desk adopted it
            _AT,
        ),
        ("notice_id", "symbol"),
    ),
    "terminations": (
        (
            ("symbol", "str"),
            ("last_real_bar", "ts"),
            ("available_at", "ts"),  # the store row's own availability (its append)
            ("exec_time", "ts"),  # the hour rule 3d closes it at
            ("adopted_through", "ts"),
            _AT,
        ),
        ("symbol", "last_real_bar"),
    ),
    "incidents": (
        (
            ("seq", "i8"),
            ("time", "ts"),
            ("kind", "str"),
            ("member", "str"),
            ("symbol", "str"),
            ("detail", "str"),
            _AT,
        ),
        ("seq",),
    ),
    "bridge_hourly": (
        (
            ("member", "str"),
            ("time", "ts"),
            ("equity", "f8"),
            ("official", "bool"),
            ("source", "str"),
            _AT,
        ),
        ("member", "time"),
    ),
    "bridge_daily": (
        (
            ("member", "str"),
            ("day", "ts"),
            ("return", "f8"),
            ("official", "bool"),
            ("source", "str"),
            _AT,
        ),
        ("member", "day"),
    ),
}
ENGINE_LEDGERS = ("fills", "funding", "events", "positions")
INCIDENT_KINDS = (
    "DELIST-LATE",  # a held symbol's forward notice seen after the desk published its exit hour
    "BOOK-INVALID",  # a Monday whose decision is a cash week (invalid, error or timeout)
    "DECISION-LATE",  # a Monday still undecided this many hours after t0 + 2 h (I2)
    "DETECTOR-STALE",  # unarmed: the detector is not healthy (armed desks refuse instead)
    "SETTLEMENT_WITHOUT_NOTICE",  # the engine's incidents, raised again for review
    "DELIVERY_RESIDUAL_POSITION",
    "ruin",
)


# --------------------------------------------------------------------------------------------------
# JSON files


def read_json(path: Path) -> dict[str, Any]:
    """A JSON object from ``path``; ``FileNotFoundError`` when it is missing, ``CheckpointError``
    when it is not a JSON object."""

    try:
        body = json.loads(Path(path).read_bytes())
    except (ValueError, UnicodeDecodeError) as error:
        raise CheckpointError(f"{path} is not JSON: {error}") from error
    if not isinstance(body, dict):
        raise CheckpointError(f"{path} is not a JSON object")
    return body


def write_json_atomic(path: Path, body: Mapping[str, Any]) -> None:
    """Strict JSON through a temporary file, an fsync and a rename, then a directory fsync."""

    path = Path(path)
    data = json.dumps(jsonable(body), sort_keys=True, indent=1, allow_nan=False).encode() + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def iso(value: pd.Timestamp | None) -> str | None:
    return None if value is None else aware_utc(value).isoformat()


# --------------------------------------------------------------------------------------------------
# ledgers


def ledger_path(root: Path, name: str) -> Path:
    return Path(root) / LEDGER_DIR / f"{name}.parquet"


def typed(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` with exactly ledger ``name``'s columns, in order, in their canonical dtypes."""

    columns, _ = LEDGERS[name]
    wanted = [column for column, _ in columns]
    if list(frame.columns) != wanted:
        raise LedgerError(f"ledger {name}: columns {list(frame.columns)} are not {wanted}")
    out = {}
    for column, kind in columns:
        series = frame[column]
        if kind == "ts":
            out[column] = pd.to_datetime(series, utc=True).dt.as_unit("us")
        elif kind == "str":
            out[column] = series.astype("str")
        elif kind == "f8":
            out[column] = series.astype("float64")
        elif kind == "i8":
            out[column] = series.astype("int64")
        else:
            out[column] = series.astype("bool")
    return pd.DataFrame(out).reset_index(drop=True)


def empty_ledger(name: str) -> pd.DataFrame:
    columns, _ = LEDGERS[name]
    return typed(name, pd.DataFrame({column: [] for column, _ in columns}))


def rows_frame(name: str, rows: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
    columns, _ = LEDGERS[name]
    rows = list(rows)
    if not rows:
        return empty_ledger(name)
    return typed(name, pd.DataFrame(rows, columns=[column for column, _ in columns]))


def ledger_key(name: str) -> tuple[str, ...]:
    return LEDGERS[name][1]


def load_ledger(root: Path, name: str) -> pd.DataFrame:
    """Ledger ``name`` as written on disk, typed (empty, with its columns, before its first row)."""

    frame = read_ledger(ledger_path(root, name))
    return empty_ledger(name) if frame.empty and not len(frame.columns) else typed(name, frame)


@dataclasses.dataclass(frozen=True)
class LedgerSet:
    """Every ledger's committed rows (``available_time <= now`` of the checkpoint) and the residue
    of a job that died before its marker (written after it): never an input, discarded by the next
    commit."""

    committed: Mapping[str, pd.DataFrame]
    residue: Mapping[str, pd.DataFrame]

    def __getitem__(self, name: str) -> pd.DataFrame:
        return self.committed[name]

    @property
    def residue_rows(self) -> int:
        return sum(len(frame) for frame in self.residue.values())


def read_ledgers(root: Path, now: pd.Timestamp) -> LedgerSet:
    """The ledgers on disk, split at ``now`` (the checkpoint's)."""

    committed, residue = {}, {}
    for name in LEDGERS:
        frame = load_ledger(root, name)
        late = frame[AVAILABLE] > now
        committed[name] = frame[~late].reset_index(drop=True)
        residue[name] = frame[late].reset_index(drop=True)
    return LedgerSet(committed, residue)


def ledger_digests(frames: Mapping[str, pd.DataFrame]) -> dict[str, dict[str, Any]]:
    return {name: {"rows": len(f), "digest": ledger_digest(f)} for name, f in frames.items()}


def combine(name: str, committed: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """The ledger after a commit: the committed rows plus the new ones. A new row whose key is
    already committed must be that row exactly, ``available_time`` aside (``AppendInvarianceError``
    otherwise); the residue of a dead job is not an argument: it is discarded."""

    return typed(name, merge_rows(committed, typed(name, new), key=ledger_key(name)))


_MEASURED = re.compile(r" \(\d+(?:\.\d+)? s\)")


def normalise_detail(status: str, detail: str) -> str:
    """A cash week's detail without what was measured: a timeout's seconds vary from run to run,
    and a record's fields must be deterministic (fix round 1, I1). The limit that was exceeded
    stays."""

    return _MEASURED.sub("", detail) if status == "timeout" else detail


# --------------------------------------------------------------------------------------------------
# the checkpoint and its commit chain


@dataclasses.dataclass(frozen=True)
class Checkpoint:
    """The desk's state after a commit: every member's ``EngineState`` at ``time`` (the next hour
    to process), the job's ``now``, and the digests of the ledgers it committed."""

    seq: int
    time: pd.Timestamp
    now: pd.Timestamp
    states: Mapping[str, Mapping[str, Any]]
    ledgers: Mapping[str, Mapping[str, Any]]
    store: Mapping[str, Any] | None
    previous: str
    hash: str
    body: Mapping[str, Any]

    def engine_states(self) -> dict[str, EngineState]:
        return {member: EngineState.from_json(dict(state)) for member, state in self.states.items()}


def checkpoint_hash(body: Mapping[str, Any]) -> str:
    content = {key: value for key, value in body.items() if key != "hash"}
    data = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def seal_checkpoint(
    *,
    name: str,
    bundle: str,
    members: Sequence[str],
    seq: int,
    time: pd.Timestamp,
    now: pd.Timestamp,
    states: Mapping[str, EngineState],
    ledgers: Mapping[str, pd.DataFrame],
    store: Mapping[str, Any] | None,
    previous: str,
) -> dict[str, Any]:
    """The checkpoint body: every state's ``to_json`` (refused in the middle of an hour), the
    ledgers' digests and the hash over all of it."""

    body: dict[str, Any] = {
        "schema": CHECKPOINT_SCHEMA,
        "desk": name,
        "bundle": bundle,
        "seq": int(seq),
        "time": iso(time),
        "now": iso(now),
        "states": {member: states[member].to_json() for member in members},
        "ledgers": ledger_digests(ledgers),
        "store": None if store is None else dict(store),
        "previous": previous,
    }
    body["hash"] = checkpoint_hash(body)
    return body


def read_commits(root: Path) -> list[dict[str, Any]]:
    try:
        return hashchain.read_chain(Path(root) / COMMITS)
    except hashchain.ChainError as error:
        raise CheckpointError(f"the commit chain does not verify: {error}") from error


def _ahead_by_one(chain: Sequence[Mapping[str, Any]], checkpoint: Checkpoint) -> bool:
    """A job died between its checkpoint and its chain entry: the checkpoint is the next one."""

    last = chain[-1]
    return (
        checkpoint.seq == last["checkpoint_seq"] + 1 and checkpoint.previous == last["checkpoint"]
    )


def check_commits(root: Path, checkpoint: Checkpoint, *, repair: bool) -> None:
    """The checkpoint must end the commit chain (or be its one missing entry, which ``repair``
    appends: only a job holding the lock repairs). ``CheckpointError`` otherwise."""

    chain = read_commits(root)
    if not chain:
        raise CheckpointError(f"{Path(root) / COMMITS} is missing or empty: deploy the desk first")
    last = chain[-1]
    if last["checkpoint"] == checkpoint.hash and last["checkpoint_seq"] == checkpoint.seq:
        return
    if _ahead_by_one(chain, checkpoint):
        if repair:
            append_commit(root, chain, checkpoint.body, job="repaired")
        return
    raise CheckpointError(
        f"the checkpoint (seq {checkpoint.seq}) is not the one the commit chain ends with (seq "
        f"{last['checkpoint_seq']}): it was restored, rolled back or replaced"
    )


def append_commit(
    root: Path, chain: Sequence[Mapping[str, Any]], body: Mapping[str, Any], *, job: str
) -> None:
    hashchain.append(
        Path(root) / COMMITS,
        [
            {
                "kind": "commit",
                "job": job,
                "checkpoint_seq": body["seq"],
                "time": body["time"],
                "now": body["now"],
                "checkpoint": body["hash"],
                "previous_checkpoint": body["previous"],
            }
        ],
        chain=chain,
    )


def read_checkpoint(
    root: Path, *, name: str, bundle: str, members: Sequence[str], repair: bool = False
) -> Checkpoint:
    """The checkpoint, its hash checked, its states parsed and its place at the end of the commit
    chain checked; ``CheckpointError`` otherwise."""

    path = Path(root) / CHECKPOINT
    try:
        body = read_json(path)
    except FileNotFoundError:
        raise CheckpointError(f"{root} has no {CHECKPOINT}: deploy the desk first") from None
    if body.get("hash") != checkpoint_hash(body):
        raise CheckpointError(f"{path} was changed after it was written (its hash does not check)")
    if body.get("schema") != CHECKPOINT_SCHEMA or body.get("desk") != name:
        raise CheckpointError(f"{path} is not this desk's checkpoint")
    if body.get("bundle") != bundle:
        raise CheckpointError(f"{path} was written for another bundle than the deployed one")
    try:
        states = dict(body["states"])
        if set(states) != set(members):
            raise CheckpointError(f"{path} holds the states of {sorted(states)}")
        checkpoint = Checkpoint(
            seq=int(body["seq"]),
            time=utc(body["time"]),
            now=utc(body["now"]),
            states=states,
            ledgers=dict(body["ledgers"]),
            store=body["store"],
            previous=str(body["previous"]),
            hash=str(body["hash"]),
            body=body,
        )
        parsed = checkpoint.engine_states()
    except (KeyError, TypeError, ValueError) as error:
        raise CheckpointError(f"{path} is malformed: {error}") from error
    for member, state in parsed.items():
        if state.time != checkpoint.time:
            raise CheckpointError(f"{path}: {member} is at {state.time}, not {checkpoint.time}")
    if set(checkpoint.ledgers) != set(LEDGERS):
        raise CheckpointError(f"{path} does not bind every ledger")
    check_commits(root, checkpoint, repair=repair)
    return checkpoint


def committed_ledgers(root: Path, checkpoint: Checkpoint) -> LedgerSet:
    """The ledgers, their committed rows checked against the checkpoint's digests: a published
    row edited, dropped or added outside a commit is ``CheckpointError``."""

    ledgers = read_ledgers(root, checkpoint.now)
    for name, frame in ledgers.committed.items():
        bound = checkpoint.ledgers[name]
        if len(frame) != bound.get("rows") or ledger_digest(frame) != bound.get("digest"):
            raise CheckpointError(
                f"ledger {name} is not the one the checkpoint committed ({len(frame)} rows, "
                f"{bound.get('rows')} bound): a published row was rewritten"
            )
    return ledgers


def commit(
    root: Path,
    *,
    ledgers: LedgerSet | None,
    candidate: Mapping[str, pd.DataFrame],
    body: Mapping[str, Any],
    job: str,
) -> None:
    """Write every ledger that changed (or holds a dead job's residue), each atomically, then the
    checkpoint -- the marker --, then its entry in the commit chain."""

    for name, frame in candidate.items():
        before = None if ledgers is None else ledgers.committed[name]
        residue = ledgers is not None and not ledgers.residue[name].empty
        if before is None or residue or len(frame) != len(before):
            write_atomic(ledger_path(root, name), frame)
    write_json_atomic(Path(root) / CHECKPOINT, body)
    append_commit(root, read_commits(root), body, job=job)


# --------------------------------------------------------------------------------------------------
# the status file


def read_status(root: Path) -> dict[str, Any]:
    try:
        return read_json(Path(root) / STATUS)
    except (FileNotFoundError, CheckpointError):
        return {"schema": STATUS_SCHEMA}


def update_status(root: Path, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Merge ``fields`` into the status file (each job owns its own keys) and write it
    atomically; ``timings`` are merged per job."""

    status = read_status(root)
    timings = dict(status.get("timings") or {})
    timings.update(dict(fields.get("timings") or {}))
    status.update({key: value for key, value in fields.items() if key != "timings"})
    status["timings"] = timings
    status["schema"] = STATUS_SCHEMA
    write_json_atomic(Path(root) / STATUS, status)
    return status


__all__ = [
    "CHECKPOINT",
    "CHECKPOINT_SCHEMA",
    "COMMITS",
    "DECISION",
    "DESK_FILE",
    "DESK_SCHEMA",
    "ENGINE_LEDGERS",
    "INCIDENT_KINDS",
    "LEDGERS",
    "LEDGER_DIR",
    "LOCK",
    "REPLAY_DIR",
    "STATUS",
    "STATUS_SCHEMA",
    "Checkpoint",
    "LedgerSet",
    "append_commit",
    "check_commits",
    "checkpoint_hash",
    "combine",
    "commit",
    "committed_ledgers",
    "empty_ledger",
    "iso",
    "ledger_digests",
    "ledger_key",
    "ledger_path",
    "load_ledger",
    "normalise_detail",
    "read_checkpoint",
    "read_commits",
    "read_json",
    "read_ledgers",
    "read_status",
    "rows_frame",
    "seal_checkpoint",
    "typed",
    "update_status",
    "write_json_atomic",
]
