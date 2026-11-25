"""Append-only trial records, tickets and organizer witness utilities.

V8 teams reach the organizer-owned TrialService through a scoped Unix socket. The ledger inode
and retained source bytes stay outside every participant bind. A begin is durable before the
service returns a ticket; all begins, including orphans, count toward the observed trial lower
bound. The policy caps official trials and retained bytes to bound host resource use.

End-record metrics are the participant's claim. Final scoring independently evaluates exact
retained source. Exploratory calculations outside the official evaluator can evade the trial
count, so deflated-Sharpe sensitivity is disclosed rather than claiming complete observation.

Ledger and witness readers remain available for host auditing and isolated fixture tests. They
verify canonical JSON, chained digests, bounded records, regular files, locking and fsync. Teams
cannot lock the host ledger inode; their reads and ticket checks also use the host service.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import datetime as dt
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Literal

SCHEMA = "top40-v8-trial-ledger-v1"
GENESIS = "0" * 64
KINDS = ("begin", "end", "note")

# Generic explicit-path ledger fixtures may still use this basename. Production tickets and
# witness input always use OFFICIAL_LEDGER in the private stage root, outside every jail bind.
LANE_LEDGER = "ledger.jsonl"
OFFICIAL_LEDGER = "official-trials.jsonl"
WITNESS_STATUS_SCHEMA = "top40-v8-ledger-witness-status-v3"
WITNESS_AUTHORITY = "organizer-official-trials"
# Compatibility default for host/fixture Ledger callers. This path is never mounted into a
# participant jail; teams reach TrialService through trial_client.SOCKET instead.
JAIL_LEDGER = Path("/work") / OFFICIAL_LEDGER

# Operational constants (ruling R-TRANSPORT-CONSTANTS), not tournament rules. An append holds the
# lock for milliseconds, so a writer or reader that waits half a minute is waiting on something
# that has gone wrong. The witness waits less, so one team's stuck lock cannot stall the pass over
# every other team; it simply tries again next pass.
LOCK_TIMEOUT_SECONDS = 30.0
WITNESS_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_POLL_SECONDS = 0.005
# Format bounds. Candidates for POLICY in a later batch; module constants for now, as hygiene that
# keeps every record small and every read bounded:
# - a text field (label, window, note, status, ...) holds at most MAX_TEXT_CHARS characters;
# - an end record holds at most MAX_METRICS metrics, each named in at most MAX_METRIC_NAME_CHARS
#   characters, each a number (bounded by 2**53 for integers) or None;
# - a record line is at most MAX_RECORD_BYTES bytes, which every record within the bounds above
#   keeps to with room to spare (an all-astral 2048-character field escapes to 24 KiB);
# - a team ledger is read up to MAX_TEAM_LEDGER_BYTES bytes, and the kit never writes past it.
MAX_TEXT_CHARS = 2048
MAX_METRICS = 64
MAX_METRIC_NAME_CHARS = 64
MAX_RECORD_BYTES = 256 * 1024
MAX_TEAM_LEDGER_BYTES = 64 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024
# What a finding may carry of the team's own bytes: any literal taken from a team's file -- a
# number, a sequence a line claims -- is clipped to MAX_LITERAL_CHARS characters, marked, and a
# finding's whole detail to MAX_DETAIL_CHARS, so a team cannot grow the organizer's log or status.
MAX_LITERAL_CHARS = 1024
MAX_DETAIL_CHARS = 8192

# The witness keeps at most two tampered snapshots per team: the first ever seen, and the latest.
EVIDENCE_FIRST = "first.bytes"
EVIDENCE_LATEST = "latest.bytes"

_RECORD_KEYS = frozenset({"schema", "sequence", "kind", "body", "previous", "digest"})
_BODY_KEYS = {
    "begin": frozenset(
        {
            "candidate_sha",
            "strategy_relpath",
            "window",
            "kit_sha",
            "policy_sha",
            "mount_id",
            "label",
            "began_at",
        }
    ),
    "end": frozenset({"begin_sequence", "begin_digest", "status", "metrics", "ended_at"}),
    "note": frozenset({"text", "noted_at"}),
}
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_EXACT_INTEGER_LIMIT = 2**53
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


class LedgerError(RuntimeError):
    """The ledger is malformed, its chain does not verify, or a rule refuses the record."""


class _LockTimeoutError(LedgerError):
    """A lock stayed held past its timeout: a transient state, not evidence about the ledger."""


# -- the records ----------------------------------------------------------------------------------

# Set only inside ``Ledger.begin``, for the one line that constructs the ticket.
_MINTING: contextvars.ContextVar[bool] = contextvars.ContextVar("t8_ledger_minting", default=False)


@dataclasses.dataclass(frozen=True)
class LedgerTicket:
    """What the engine asks for before it runs: the begin record's sequence and digest.

    Minted only by :meth:`Ledger.begin`, once its record is written and fsynced. The rule guards
    the kit's own code paths against skipping the begin by accident: constructing a ticket anywhere
    else raises, and so do ``dataclasses.replace`` and ``copy.replace``, which go through the
    constructor. Minting one anywhere else is prohibited, however it is done; the witness copy keeps
    the count, and known limitations are recorded by the organizer. :meth:`Ledger.check` (an open
    begin is in the file now) is the most the engine can ask of the team's own file, and
    :meth:`Ledger.end` asks it too before writing the end.
    """

    sequence: int
    begin_digest: str

    def __post_init__(self) -> None:
        if not _MINTING.get():
            raise LedgerError(
                "a LedgerTicket is minted only by Ledger.begin, once its begin record is on disk"
            )


@dataclasses.dataclass(frozen=True)
class LedgerRecord:
    sequence: int
    kind: Literal["begin", "end", "note"]
    body: dict
    previous: str
    digest: str


@dataclasses.dataclass(frozen=True)
class LedgerSummary:
    """What a ledger says, counted over the records that verify.

    - ``records``: records up to the first one that does not verify (all of them when intact);
    - ``evaluations``: every begin, finished or not -- the deflated Sharpe's trial count. An orphan
      is an evaluation whose results the team may have seen; leaving it out would let a team kill
      an evaluation to hide it. There is no other name for this number;
    - ``completed``: begins with their end, whatever the end's status;
    - ``orphaned``: begins without an end -- crashed, killed, timed out or still running.
      ``completed + orphaned == evaluations``, always;
    - ``distinct_candidates``: unique ``candidate_sha`` over every begin;
    - ``broken`` and ``detail``: whether something failed to verify, and what -- or, for an intact
      ledger, how far the chain runs;
    - ``head``: the digest of the last verified record (``GENESIS`` when there is none);
    - ``present``: ``False`` when there is no file at all. Absence is not emptiness: a witness copy
      that does not exist means the witness never ran, and its count is unknown, not zero.
    """

    records: int
    evaluations: int
    distinct_candidates: int
    broken: bool
    detail: str
    completed: int
    orphaned: int
    head: str = GENESIS
    present: bool = True

    def __post_init__(self) -> None:
        counts = (
            self.records,
            self.evaluations,
            self.distinct_candidates,
            self.completed,
            self.orphaned,
        )
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
            raise ValueError("a ledger summary counts in non-negative integers")
        if self.evaluations != self.completed + self.orphaned:
            raise ValueError("evaluations counts every begin: completed + orphaned")

    def as_dict(self) -> dict[str, object]:
        return {
            "records": self.records,
            "evaluations": self.evaluations,
            "completed": self.completed,
            "orphaned": self.orphaned,
            "distinct_candidates": self.distinct_candidates,
            "broken": self.broken,
            "detail": self.detail,
            "head": self.head,
            "present": self.present,
        }


# -- canonical form and the rules -----------------------------------------------------------------


def _canonical(value: object) -> bytes:
    # Strict JSON (ruling R-JOURNAL-NAN): without ``allow_nan=False``, ``json`` writes NaN and the
    # infinities as bare tokens that strict readers refuse.
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _digest(sequence: int, kind: str, body: Mapping[str, object], previous: str) -> str:
    covered = {
        "schema": SCHEMA,
        "sequence": sequence,
        "kind": kind,
        "body": dict(body),
        "previous": previous,
    }
    return hashlib.sha256(_canonical(covered)).hexdigest()


def _clip(value: object, limit: int = MAX_LITERAL_CHARS) -> str:
    """``value`` as text of at most ``limit`` characters, with a marker saying what was cut."""

    text = str(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[{len(text) - limit} more characters]"


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime(_STAMP_FORMAT)


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA256_HEX.fullmatch(value) is not None


def _is_text(value: object, limit: int = MAX_TEXT_CHARS) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def _is_stamp(value: object) -> bool:
    if not isinstance(value, str) or _STAMP.fullmatch(value) is None:
        return False
    try:
        dt.datetime.strptime(value, _STAMP_FORMAT)
    except ValueError:
        return False
    return True


def _metrics_refusal(metrics: object) -> str | None:
    """Why ``metrics`` may not stand in an end record; None if it may.

    A flat mapping of at most ``MAX_METRICS`` names, each non-empty and at most
    ``MAX_METRIC_NAME_CHARS`` characters, to finite numbers -- or None for a number that is
    undefined (strict JSON writes it as null). Booleans are refused: ``True`` is an ``int`` to
    Python and would otherwise pass for a count of one. Integers must be exact as doubles: one past
    Python's digit limit could be held in memory but neither written nor read back.
    """

    if not isinstance(metrics, Mapping):
        return f"metrics must be a mapping of names to numbers, not {type(metrics).__name__}"
    if len(metrics) > MAX_METRICS:
        return f"metrics holds {len(metrics)} entries; an end record holds at most {MAX_METRICS}"
    for key, value in metrics.items():
        if not _is_text(key, MAX_METRIC_NAME_CHARS):
            return (
                f"metric names must be non-empty strings of at most {MAX_METRIC_NAME_CHARS} "
                f"characters, not {key!r:.80}"
            )
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            return f"metric {key} must be a number or None, not {type(value).__name__}"
        if isinstance(value, int) and abs(value) > _EXACT_INTEGER_LIMIT:
            return f"metric {key} is an integer beyond 2**53, which a double cannot hold exactly"
        if isinstance(value, float) and not math.isfinite(value):
            return (
                f"metric {key} is {value}; ledger records are strict JSON, so an undefined number "
                "is written as None"
            )
    return None


def _body_refusal(kind: str, body: Mapping[str, object]) -> str | None:
    """Why ``body`` may never stand as a ``kind`` record; None if it may.

    One function for both directions: what ``begin``, ``end`` and ``note`` refuse to write, ``read``
    refuses to accept, so a record written by hand answers to the same rules.
    """

    keys = _BODY_KEYS[kind]
    if set(body) != keys:
        return f"a {kind} record holds exactly the fields {', '.join(sorted(keys))}"
    text_rule = f"must be a non-empty string of at most {MAX_TEXT_CHARS} characters"
    if kind == "begin":
        for field in ("candidate_sha", "kit_sha", "policy_sha"):
            if not _is_sha(body[field]):
                return f"{field} must be a lowercase sha256 hex digest, not {body[field]!r:.80}"
        for field in ("strategy_relpath", "window", "mount_id"):
            if not _is_text(body[field]):
                return f"{field} {text_rule}"
        label = body["label"]
        if label is not None and not (isinstance(label, str) and len(label) <= MAX_TEXT_CHARS):
            return f"label must be None or a string of at most {MAX_TEXT_CHARS} characters"
        stamp_field = "began_at"
    elif kind == "end":
        sequence = body["begin_sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            return "begin_sequence must be the positive sequence number of a begin record"
        if not _is_sha(body["begin_digest"]):
            return "begin_digest must be a lowercase sha256 hex digest"
        if not _is_text(body["status"]):
            return f"status {text_rule}"
        refusal = _metrics_refusal(body["metrics"])
        if refusal is not None:
            return refusal
        stamp_field = "ended_at"
    else:
        if not _is_text(body["text"]):
            return f"text {text_rule}"
        stamp_field = "noted_at"
    if not _is_stamp(body[stamp_field]):
        return f"{stamp_field} must be a UTC timestamp written as YYYY-MM-DDTHH:MM:SS.ffffffZ"
    return None


def _parse(number: int, line: bytes | bytearray) -> LedgerRecord:
    """One line as a record, or a ``LedgerError`` -- never ``json``'s own ``ValueError``, a
    ``RecursionError``, a ``UnicodeDecodeError``, a ``KeyError`` or a ``TypeError``. A caller
    handling a ledger that does not verify must be stopped by the evidence, not crashed by it."""

    if not line:
        raise LedgerError(f"ledger line {number} is empty")
    if len(line) > MAX_RECORD_BYTES:
        raise LedgerError(f"ledger line {number} is longer than {MAX_RECORD_BYTES} bytes")
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError as error:
        raise LedgerError(
            f"ledger line {number} is not ASCII: every record escapes its non-ASCII characters"
        ) from error

    # Strict JSON on the way in as well. ``parse_constant`` sees only the bare tokens NaN and
    # Infinity; a literal too large for a double, such as 1e999, becomes an infinity inside
    # ``float`` without ever reaching it, so every float literal is checked too.
    def strict_constant(constant: str) -> object:
        raise LedgerError(f"ledger line {number} is not strict JSON: it holds {constant}")

    def strict_float(literal: str) -> float:
        value = float(literal)
        if not math.isfinite(value):
            raise LedgerError(
                f"ledger line {number} is not strict JSON: {_clip(literal)} is not a finite number"
            )
        return value

    try:
        raw = json.loads(text, parse_constant=strict_constant, parse_float=strict_float)
    except ValueError as error:  # a JSONDecodeError, or an integer past the digit limit
        raise LedgerError(f"ledger line {number} is not valid JSON") from error
    except RecursionError as error:  # nesting past the decoder's depth limit
        raise LedgerError(f"ledger line {number} is nested too deeply to parse") from error
    if not isinstance(raw, dict) or raw.keys() != _RECORD_KEYS:
        raise LedgerError(
            f"ledger line {number} is malformed: a record has exactly the keys "
            + ", ".join(sorted(_RECORD_KEYS))
        )
    if raw["schema"] != SCHEMA:
        raise LedgerError(f"ledger line {number} has an unknown schema")
    sequence, kind, body = raw["sequence"], raw["kind"], raw["body"]
    # ``bool`` is an ``int`` to Python, and ``true`` would otherwise pass for sequence 1.
    if (
        isinstance(sequence, bool)
        or not isinstance(sequence, int)
        or not isinstance(body, dict)
        or not _is_sha(raw["previous"])
        or not _is_sha(raw["digest"])
    ):
        raise LedgerError(f"ledger line {number} is malformed: a field has the wrong type")
    if kind not in KINDS:
        raise LedgerError(f"ledger line {number} has an unknown kind")
    refusal = _body_refusal(kind, body)
    if refusal is not None:
        raise LedgerError(f"ledger line {number} (sequence {sequence}) breaks a rule: {refusal}")
    # One spelling per record. Checked after the body rules, which leave nothing in the record
    # that cannot be re-serialised: duplicate keys, other spacing or key order all land here.
    if _canonical(raw) != line:
        raise LedgerError(
            f"ledger line {number} is not in canonical form: a record is written as compact, "
            "key-sorted ASCII JSON, one spelling per record"
        )
    return LedgerRecord(
        sequence=sequence, kind=kind, body=body, previous=raw["previous"], digest=raw["digest"]
    )


class _Chain:
    """The verifier: accepts lines in order and keeps what the rules need to judge the next one.

    ``accept`` changes nothing unless the line passes every check, so a chain that refused a line
    still describes exactly the records before it. Only ``Ledger.read`` keeps the records
    themselves; every other reader keeps the counts, the head, the open begins (the only ones an
    end may still name), the ended ones and the candidates -- which is also all a checkpoint
    holds (``snapshot``/``restore``).
    """

    def __init__(self, *, keep_records: bool = False) -> None:
        self.records: list[LedgerRecord] = []
        self.count = 0
        self.head = GENESIS
        self.problem: LedgerError | None = None
        self.begins: dict[int, str] = {}  # open begins: sequence -> digest
        self.ended: set[int] = set()  # begins with their end
        self._candidates: set[str] = set()
        self._keep = keep_records

    @property
    def next_sequence(self) -> int:
        return self.count + 1

    def accept(self, number: int, line: bytes | bytearray) -> LedgerRecord:
        record = _parse(number, line)
        expected = self.next_sequence
        if record.sequence != expected:
            raise LedgerError(
                f"ledger line {number} claims sequence {_clip(record.sequence)} where sequence "
                f"{expected} belongs: a record was removed, reordered or inserted"
            )
        where = f"ledger line {number} (sequence {record.sequence})"
        if record.previous != self.head:
            raise LedgerError(
                f"{where} does not chain to the record before it: a record was edited, removed "
                "or reordered"
            )
        if record.digest != _digest(record.sequence, record.kind, record.body, record.previous):
            raise LedgerError(f"{where} does not match its digest: the record was edited")
        if record.kind == "end":
            # The ticket's rules, re-applied: an end names an open begin before it, by that begin's
            # own digest; a begin has at most one end.
            target = record.body["begin_sequence"]
            if target in self.ended:
                raise LedgerError(
                    f"{where} ends sequence {_clip(target)}, which already has an end"
                )
            if target not in self.begins:
                raise LedgerError(
                    f"{where} ends sequence {_clip(target)}, which is not a begin record before it"
                )
            if self.begins[target] != record.body["begin_digest"]:
                raise LedgerError(f"{where} ends sequence {_clip(target)} but names another digest")
            del self.begins[target]
            self.ended.add(target)
        elif record.kind == "begin":
            self.begins[record.sequence] = record.digest
            self._candidates.add(record.body["candidate_sha"])
        if self._keep:
            self.records.append(record)
        self.count += 1
        self.head = record.digest
        return record

    def snapshot(self) -> dict[str, object]:
        """Everything needed to go on verifying from here, as strict JSON."""

        return {
            "count": self.count,
            "head": self.head,
            "open": [[sequence, self.begins[sequence]] for sequence in sorted(self.begins)],
            "ended": sorted(self.ended),
            "candidates": sorted(self._candidates),
        }

    @classmethod
    def restore(cls, saved: object) -> _Chain | None:
        """The chain a ``snapshot`` describes, or None unless it is exactly one."""

        if not isinstance(saved, dict) or set(saved) != {
            "count",
            "head",
            "open",
            "ended",
            "candidates",
        }:
            return None
        count, head = saved["count"], saved["head"]
        opened, ended, candidates = saved["open"], saved["ended"], saved["candidates"]

        def is_sequence(value: object) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= count

        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count < 0
            or not isinstance(opened, list)
            or not isinstance(ended, list)
            or not isinstance(candidates, list)
            or not all(
                isinstance(pair, list)
                and len(pair) == 2
                and is_sequence(pair[0])
                and _is_sha(pair[1])
                for pair in opened
            )
            or not all(is_sequence(sequence) for sequence in ended)
            or not all(_is_sha(candidate) for candidate in candidates)
        ):
            return None
        chain = cls()
        chain.count, chain.head = count, head
        chain.begins = {sequence: digest for sequence, digest in opened}
        chain.ended = set(ended)
        chain._candidates = set(candidates)
        if len(chain.begins) != len(opened) or chain.begins.keys() & chain.ended:
            return None
        return chain

    def summary(self) -> LedgerSummary:
        completed = len(self.ended)
        evaluations = completed + len(self.begins)
        if self.problem is not None:
            detail = str(self.problem)
        elif self.count:
            detail = f"chain intact through sequence {self.count}"
        else:
            detail = "chain intact: no records yet"
        return LedgerSummary(
            records=self.count,
            evaluations=evaluations,
            distinct_candidates=len(self._candidates),
            broken=self.problem is not None,
            detail=detail,
            completed=completed,
            orphaned=evaluations - completed,
            head=self.head,
            present=True,
        )


@dataclasses.dataclass
class _Walk:
    """How far a walk over a ledger's lines got."""

    read: int = 0  # bytes read from the source
    accepted: int = 0  # bytes of the complete lines accepted onto the chain
    tail: int = 0  # bytes after the last complete line, when nothing was refused


def _walk(
    chain: _Chain,
    read: Callable[[int, int], bytes | bytearray],
    limit: int,
    *,
    start: int = 0,
    on_chunk: Callable[[bytes | bytearray], object] | None = None,
    sink: int | None = None,
) -> _Walk:
    """Accept the complete lines of ``limit`` bytes from ``start`` onto ``chain``, by windows.

    ``read(offset, size)`` returns at most ``size`` bytes at ``offset``. Memory stays at one window
    plus one partial line whatever the source's size: nothing holds the whole of it, nothing splits
    it, and no line is searched for its end past ``MAX_RECORD_BYTES``. Each window's accepted lines
    are appended to ``sink`` (unsynced) before the next window is read. A refused line, or a run of
    more than ``MAX_RECORD_BYTES`` bytes without a newline, stops the walk and is kept in
    ``chain.problem``; ``tail`` counts the bytes after the last complete line when nothing was.
    """

    walk = _Walk()
    pending = bytearray()
    while walk.read < limit and chain.problem is None:
        chunk = read(start + walk.read, min(_CHUNK_BYTES, limit - walk.read))
        if not chunk:
            break
        walk.read += len(chunk)
        if on_chunk is not None:
            on_chunk(chunk)
        pending += chunk
        cursor = 0
        while True:
            end = pending.find(b"\n", cursor, cursor + MAX_RECORD_BYTES + 1)
            if end < 0:
                if len(pending) - cursor > MAX_RECORD_BYTES:
                    chain.problem = LedgerError(
                        f"ledger line {chain.count + 1} is longer than {MAX_RECORD_BYTES} bytes"
                    )
                break
            try:
                chain.accept(chain.count + 1, pending[cursor:end])
            except LedgerError as error:
                chain.problem = error
                break
            cursor = end + 1
        if cursor:
            if sink is not None:
                try:
                    _append_bytes(sink, bytes(pending[:cursor]))
                except OSError as error:
                    raise LedgerError(f"could not write the witness copy: {_why(error)}") from error
            walk.accepted += cursor
            del pending[:cursor]
    if chain.problem is None:
        walk.tail = len(pending)
    return walk


def _chain_of(data: bytes | bytearray, *, keep_records: bool = False, cut: bool = False) -> _Chain:
    """Verify a ledger's bytes, held in memory. Every reader and every writer of a team's ledger
    goes through this one function; the witness walks files the same way, a window at a time.

    ``cut`` says the bytes stop at the size cap rather than at the end of the file, so the partial
    line there is the cap's doing; the ledger is still reported as not verifying, for its size.
    """

    chain = _Chain(keep_records=keep_records)
    walk = _walk(chain, lambda offset, size: data[offset : offset + size], len(data))
    if chain.problem is None and cut:
        chain.problem = LedgerError(
            f"the ledger is larger than {MAX_TEAM_LEDGER_BYTES} bytes; nothing past that is read"
        )
    elif chain.problem is None and walk.tail:
        # Every append ends its record with a newline, and writes it under the lock a reader waits
        # on, so a ledger without one was cut short or edited -- and the next record appended
        # would be glued onto that line.
        chain.problem = LedgerError(
            f"the ledger ends in {walk.tail} bytes without a newline: its last record was cut "
            "short or edited"
        )
    return chain


# -- files, locks, bounds, durability -------------------------------------------------------------


def _why(error: OSError) -> str:
    if error.errno == errno.ELOOP:
        return "it is a symbolic link, and a ledger is never read or written through one"
    return error.strerror or str(error)


def _open(path: Path, flags: int, what: str) -> int:
    """Open ``path`` without following a final symbolic link, and refuse anything but a file.

    ``O_NONBLOCK`` keeps a FIFO planted at the path from blocking the open; it changes nothing for
    a regular file. ``FileNotFoundError`` is left to the caller: "no file" is not an error to every
    caller.
    """

    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o644)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise LedgerError(f"{what} cannot be opened: {_why(error)}") from error
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError as error:
        os.close(fd)
        raise LedgerError(f"{what} cannot be examined: {_why(error)}") from error
    if not regular:
        os.close(fd)
        raise LedgerError(f"{what} is not a regular file")
    return fd


def _lock(fd: int, operation: int, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise _LockTimeoutError(f"{what} stayed locked for {timeout:g} s") from None
            time.sleep(_LOCK_POLL_SECONDS)


def _read_bounded(fd: int, start: int, limit: int) -> bytearray:
    """At most ``limit`` bytes from ``start``, read in chunks no larger than what is still allowed.

    The bound is on what is read, never on what ``fstat`` said: ``flock`` is advisory, so a team
    can grow its file -- a sparse truncate is instant -- between the two.
    """

    buffer = bytearray()
    while len(buffer) < limit:
        chunk = os.pread(fd, min(_CHUNK_BYTES, limit - len(buffer)), start + len(buffer))
        if not chunk:
            break
        buffer += chunk
    return buffer


def _snapshot(path: Path, timeout: float, what: str) -> tuple[bytearray, bool] | None:
    """The file's bytes, copied under a shared lock, and whether it was larger than the cap; None
    when there is no file.

    The append that holds the exclusive lock is mid-record: waiting for it is what keeps a reader
    from reporting the half it would otherwise see as a torn ledger -- a false tamper. At most
    ``MAX_TEAM_LEDGER_BYTES`` bytes are kept. Parsing happens after the lock is released, on the
    copy, so no reader holds a writer up for longer than one bounded read.
    """

    try:
        fd = _open(path, os.O_RDONLY, what)
    except FileNotFoundError:
        return None
    try:
        _lock(fd, fcntl.LOCK_SH, timeout, what)
        try:
            data = _read_bounded(fd, 0, MAX_TEAM_LEDGER_BYTES + 1)
        except OSError as error:
            raise LedgerError(f"{what} cannot be read: {_why(error)}") from error
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    oversized = len(data) > MAX_TEAM_LEDGER_BYTES
    if oversized:
        del data[MAX_TEAM_LEDGER_BYTES:]
    return data, oversized


def _fsync_directory(directory: Path) -> None:
    """Make a new entry in ``directory`` durable: a crash must not lose the file it names."""

    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        raise LedgerError(f"could not sync the directory {directory}: {_why(error)}") from error


def _make_dirs(directory: Path) -> None:
    """Create ``directory`` and its missing parents, syncing each new one into its parent."""

    missing: list[Path] = []
    current = directory
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        try:
            path.mkdir()
        except FileExistsError:
            continue  # made concurrently, or something else stands there: the open will say
        _fsync_directory(path.parent)


@contextlib.contextmanager
def _exclusive(path: Path, timeout: float, what: str) -> Iterator[int]:
    """Hold ``path`` exclusively for a whole read-verify-write cycle; yields its descriptor.

    One open file description carries the lock, the read and the write, so the lock cannot be
    dropped between verifying the chain and extending it. On Linux a ``flock`` belongs to the open
    file description, so two threads of one process exclude each other exactly as two processes
    do. Not re-entrant: a nested append on the same file would wait on itself.
    """

    try:
        _make_dirs(path.parent)
        fd = _open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, what)
    except OSError as error:  # the directory cannot be made, or went away under the open
        raise LedgerError(f"{what} cannot be created: {_why(error)}") from error
    try:
        _lock(fd, fcntl.LOCK_EX, timeout, what)
        try:
            yield fd
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _append_bytes(fd: int, data: bytes | bytearray | memoryview) -> None:
    """Write all of ``data`` to ``fd`` (in append mode); an ``OSError`` if a write stalls."""

    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "the write made no progress")
        view = view[written:]


def _write(fd: int, payload: bytes | bytearray | memoryview, *, restore: int, what: str) -> None:
    """Append ``payload`` and fsync it; on any failure cut the file back to ``restore`` bytes.

    A write cut short -- a full disk -- would otherwise leave half a record for the next append to
    glue onto. The caller holds the exclusive lock, so nothing else was written in between.
    """

    try:
        _append_bytes(fd, payload)
        os.fsync(fd)
    except OSError as error:
        with contextlib.suppress(OSError):
            os.ftruncate(fd, restore)
        raise LedgerError(f"could not write {what}: {_why(error)}") from error


# -- the team's ledger ----------------------------------------------------------------------------


class Ledger:
    """A team's trial ledger. The kit opens ``Ledger()``, the jail's ``JAIL_LEDGER``; a path is
    given only by tests and by the organizer's tools, never taken from the environment."""

    def __init__(self, path: Path = JAIL_LEDGER) -> None:
        self.path = Path(path)

    @property
    def _what(self) -> str:
        return f"the ledger at {self.path}"

    def begin(
        self,
        *,
        candidate_sha: str,
        strategy_relpath: str,
        window: str,
        kit_sha: str,
        policy_sha: str,
        mount_id: str,
        label: str | None,
    ) -> LedgerTicket:
        """Record that an evaluation is about to open the data; return its ticket.

        The record is appended and fsynced before this returns, so it is on disk before the caller
        can open anything -- if the evaluation then dies, the begin stays behind as an orphan and
        still counts as an evaluation. Refuses, writing nothing: a malformed field
        (``candidate_sha``, ``kit_sha`` and ``policy_sha`` are lowercase sha256 hex), a ledger that
        does not verify, and a ledger with no room left under the size cap.
        """

        def body(stamp: str) -> dict[str, object]:
            return {
                "candidate_sha": candidate_sha,
                "strategy_relpath": strategy_relpath,
                "window": window,
                "kit_sha": kit_sha,
                "policy_sha": policy_sha,
                "mount_id": mount_id,
                "label": label,
                "began_at": stamp,
            }

        record = self._append("begin", body)
        minting = _MINTING.set(True)
        try:
            return LedgerTicket(sequence=record.sequence, begin_digest=record.digest)
        finally:
            _MINTING.reset(minting)

    def end(
        self, ticket: LedgerTicket, *, status: str, metrics: Mapping[str, float | None]
    ) -> LedgerRecord:
        """Close the evaluation ``ticket`` opened, with its status and its headline metrics.

        ``metrics`` is a flat mapping of at most ``MAX_METRICS`` short names to finite numbers;
        write an undefined number as None. Refuses, writing nothing: anything but a ticket; a ticket
        whose begin this ledger does not hold, or that already has an end; NaN or infinity; a ledger
        that does not verify.
        """

        if not isinstance(ticket, LedgerTicket):
            raise LedgerError(
                f"end needs the LedgerTicket its begin minted, not {type(ticket).__name__}"
            )
        refusal = _metrics_refusal(metrics)
        if refusal is not None:
            raise LedgerError(refusal)
        recorded = dict(metrics)

        def body(stamp: str) -> dict[str, object]:
            return {
                "begin_sequence": ticket.sequence,
                "begin_digest": ticket.begin_digest,
                "status": status,
                "metrics": recorded,
                "ended_at": stamp,
            }

        def holds_open_begin(chain: _Chain) -> None:
            if ticket.sequence in chain.ended:
                raise LedgerError(f"the begin at sequence {ticket.sequence} already has an end")
            if chain.begins.get(ticket.sequence) != ticket.begin_digest:
                raise LedgerError(
                    f"the ticket for sequence {ticket.sequence} is not a begin this ledger holds"
                )

        return self._append("end", body, holds_open_begin)

    def note(self, text: str) -> LedgerRecord:
        """Record a free-text note -- a record, never an evaluation."""

        return self._append("note", lambda stamp: {"text": text, "noted_at": stamp})

    def check(self, ticket: object) -> bool:
        """Whether ``ticket`` names a begin this ledger holds, by its digest, with no end yet.

        What the engine asks before it runs. True proves only that a self-consistent open begin is
        in the team's file right now -- not that it was witnessed, nor that it will stay. False for
        anything but a ticket, a ledger that is missing or does not verify, and a begin that is
        absent or already ended. Raises ``LedgerError`` only when the file stays locked past the
        timeout, which says nothing either way.
        """

        if not isinstance(ticket, LedgerTicket):
            return False
        try:
            snapshot = _snapshot(self.path, LOCK_TIMEOUT_SECONDS, self._what)
        except _LockTimeoutError:
            raise
        except LedgerError:
            return False
        if snapshot is None or snapshot[1]:
            return False
        chain = _chain_of(snapshot[0])
        if chain.problem is not None:
            return False
        # A ticket made without its constructor may lack either field: missing is never a match.
        sequence = getattr(ticket, "sequence", None)
        digest = getattr(ticket, "begin_digest", None)
        if isinstance(sequence, bool) or not isinstance(sequence, int) or not _is_sha(digest):
            return False
        return chain.begins.get(sequence) == digest  # open begins only

    def read(self) -> list[LedgerRecord]:
        """Every record, verified; ``[]`` when there is no ledger yet. Raises ``LedgerError`` on
        any line that does not verify, or a ledger larger than the size cap."""

        snapshot = _snapshot(self.path, LOCK_TIMEOUT_SECONDS, self._what)
        if snapshot is None:
            return []
        data, oversized = snapshot
        chain = _chain_of(data, keep_records=True, cut=oversized)
        if chain.problem is not None:
            raise LedgerError(str(chain.problem))
        return list(chain.records)

    def verify(self) -> LedgerSummary:
        """Say what the ledger is -- absent, intact or broken -- and count what verifies.

        Never raises for what the file holds: a ledger that cannot be opened, does not verify, or
        is larger than the size cap is reported ``broken`` with the reason. Raises ``LedgerError``
        only when the file stays locked past the timeout, which says nothing about the ledger.
        """

        try:
            snapshot = _snapshot(self.path, LOCK_TIMEOUT_SECONDS, self._what)
        except _LockTimeoutError:
            raise
        except LedgerError as error:
            return LedgerSummary(0, 0, 0, True, str(error), completed=0, orphaned=0)
        if snapshot is None:
            return LedgerSummary(
                0,
                0,
                0,
                False,
                f"no ledger at {self.path}: absent, which is not the same claim as empty",
                completed=0,
                orphaned=0,
                present=False,
            )
        data, oversized = snapshot
        return _chain_of(data, cut=oversized).summary()

    def _append(
        self,
        kind: str,
        make_body: Callable[[str], dict[str, object]],
        check: Callable[[_Chain], None] | None = None,
    ) -> LedgerRecord:
        # Checked before the file is opened -- or created: a refused record leaves no trace.
        refusal = _body_refusal(kind, make_body(_now()))
        if refusal is not None:
            raise LedgerError(refusal)
        with _exclusive(self.path, LOCK_TIMEOUT_SECONDS, self._what) as fd:
            try:
                data = _read_bounded(fd, 0, MAX_TEAM_LEDGER_BYTES + 1)
            except OSError as error:
                raise LedgerError(f"{self._what} cannot be read: {_why(error)}") from error
            if len(data) > MAX_TEAM_LEDGER_BYTES:
                raise LedgerError(
                    f"{self._what} is larger than {MAX_TEAM_LEDGER_BYTES} bytes, which the kit "
                    "never writes; it will not be extended"
                )
            # Parsed straight from the bytes read under the exclusive lock already held -- not
            # through ``read``, whose shared lock on a new open file description would wait on
            # this very append for ever.
            chain = _chain_of(data)
            if chain.problem is not None:
                raise LedgerError(
                    f"{self._what} does not verify, so it will not be extended: {chain.problem}"
                )
            if check is not None:
                check(chain)
            sequence = chain.next_sequence
            body = make_body(_now())
            record = {
                "schema": SCHEMA,
                "sequence": sequence,
                "kind": kind,
                "body": body,
                "previous": chain.head,
                "digest": _digest(sequence, kind, body, chain.head),
            }
            line = _canonical(record)
            if len(data) + len(line) + 1 > MAX_TEAM_LEDGER_BYTES:
                raise LedgerError(
                    f"{self._what} is full: the witness reads {MAX_TEAM_LEDGER_BYTES} bytes of a "
                    "ledger and no more, so a record past that would never be witnessed"
                )
            # The line is put through the reader before it is written: what this returns is
            # exactly what ``read`` will return, and nothing is written that ``read`` would refuse.
            # In an intact ledger every line is a record, so the line number is the sequence.
            accepted = chain.accept(sequence, line)
            _write(fd, line + b"\n", restore=len(data), what=self._what)
            if not data:
                _fsync_directory(self.path.parent)
        return accepted


# -- the organizer's witness ----------------------------------------------------------------------


def findings_path(witness_copy: Path) -> Path:
    """The append-only log of every change in what the witness found, beside its copy."""

    witness_copy = Path(witness_copy)
    return witness_copy.with_name(f"{witness_copy.stem}.findings.jsonl")


def evidence_dir(witness_copy: Path) -> Path:
    """Where the witness keeps a team's tampered ledger: ``first.bytes`` and ``latest.bytes``."""

    witness_copy = Path(witness_copy)
    return witness_copy.with_name(f"{witness_copy.stem}.evidence")


@dataclasses.dataclass(frozen=True)
class WitnessReport:
    """One witness pass over one team.

    - ``copied``: records this pass appended to the witness copy;
    - ``summary``: the witness copy after this pass -- the witnessed counts. ``summary.evaluations``
      is the deflated Sharpe's trial count;
    - ``tampered``: interference with the team's ledger -- now or on any earlier pass (sticky);
      ``tampered_since`` is when it was first seen;
    - ``oversized``: the team's ledger passed the size cap, and nothing past it is witnessed -- now
      or on any earlier pass (sticky); ``oversized_since`` is when it was first seen;
    - ``broken``: this pass could not take every record the team's ledger shows, while nothing
      witnessed changed;
    - ``detail``: what this pass found; ``team_sha256``: the bytes it read, or kept as evidence
      (None if it read none).
    """

    team_ledger: Path
    witness_copy: Path
    at: str
    copied: int
    summary: LedgerSummary
    tampered: bool
    broken: bool
    detail: str
    team_sha256: str | None
    oversized: bool = False
    tampered_since: str | None = None
    oversized_since: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "team_ledger": str(self.team_ledger),
            "witness_copy": str(self.witness_copy),
            "at": self.at,
            "copied": self.copied,
            "summary": self.summary.as_dict(),
            "tampered": self.tampered,
            "tampered_since": self.tampered_since,
            "oversized": self.oversized,
            "oversized_since": self.oversized_since,
            "broken": self.broken,
            "detail": self.detail,
            "team_sha256": self.team_sha256,
        }


class _TeamReadError(Exception):
    """A read of the team's ledger failed: something the witness reports, never raises.

    Kept apart from ``OSError`` so that a failure on the organizer's side -- the copy, the evidence
    -- is never mistaken for the team's file being unreadable, which would turn a tamper the pass
    should report into a mere read error.
    """


def _team_pread(fd: int, size: int, offset: int) -> bytes:
    try:
        return os.pread(fd, size, offset)
    except OSError as error:
        raise _TeamReadError(f"the team ledger cannot be read: {_why(error)}") from error


@dataclasses.dataclass
class _Observation:
    """What the witness found at the team's ledger path on one pass."""

    state: Literal["absent", "interfered", "unreadable", "locked", "diverged", "read"]
    detail: str = ""
    sha256: str | None = None
    size: int | None = None
    evidence: bytes | None = None  # a description of an object that is not the ledger
    incoming: Path | None = None  # the diverged team ledger, streamed to disk
    oversized: bool = False  # the team's ledger holds more than the cap
    refused: LedgerError | None = None  # the first new line that does not verify
    tail: int = 0  # bytes after the last complete new line, when nothing was refused


@dataclasses.dataclass(frozen=True)
class _Verdict:
    tampered: bool
    broken: bool
    oversized: bool
    detail: str


def _records(count: int) -> str:
    return f"{count} record" if count == 1 else f"{count} records"


def _kind_of(mode: int) -> str:
    for test, name in (
        (stat.S_ISDIR, "a directory"),
        (stat.S_ISFIFO, "a FIFO"),
        (stat.S_ISSOCK, "a socket"),
        (stat.S_ISCHR, "a character device"),
        (stat.S_ISBLK, "a block device"),
        (stat.S_ISLNK, "a symbolic link"),
    ):
        if test(mode):
            return name
    return f"an object of mode {mode:o}"


def _interference(path: Path, detail: str) -> _Observation:
    """Something that is not the kit's ledger stands at its path: describe it, as evidence."""

    facts = [detail]
    try:
        info = os.lstat(path)
        facts.append(f"lstat: {_kind_of(info.st_mode)}, mode {stat.S_IMODE(info.st_mode):o}")
        if stat.S_ISLNK(info.st_mode):
            facts.append(f"link target: {os.fsdecode(os.readlink(os.fsencode(path)))!r:.300}")
    except OSError as error:
        facts.append(f"lstat failed: {_why(error)}")
    evidence = "\n".join(facts).encode("utf-8", "backslashreplace")
    return _Observation(
        "interfered",
        detail="; ".join(facts),
        sha256=hashlib.sha256(evidence).hexdigest(),
        size=len(evidence),
        evidence=evidence,
    )


def _common_prefix(a: bytes | memoryview, b: bytes | memoryview) -> int:
    """How many leading bytes ``a`` and ``b`` share -- by halving, with slice compares in C."""

    va, vb = memoryview(a), memoryview(b)
    low, high = 0, min(len(va), len(vb))
    if va[:high] == vb[:high]:
        return high
    while low < high:  # invariant: va[:low] == vb[:low], and the answer lies in [low, high]
        middle = (low + high + 1) // 2
        if va[low:middle] == vb[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def _loose(line: bytes, key: str) -> str | int | None:
    """``key`` of a line the team wrote, if it parses and is a plain scalar -- for describing,
    never for trusting. The line is bounded by the caller; deep nesting is caught, never repr'd."""

    try:
        raw = json.loads(line)
    except (ValueError, RecursionError):
        return None
    value = raw.get(key) if isinstance(raw, dict) else None
    return value if isinstance(value, str | int) and not isinstance(value, bool) else None


def _line_at(read: Callable[[int, int], bytes], start: int) -> bytes:
    """The line starting at ``start``, read no further than any record can run."""

    window = read(start, MAX_RECORD_BYTES + 1)
    cut = window.find(b"\n")
    return window if cut < 0 else window[:cut]


def _compare_prefix(
    team: int, copy: int, size: int, on_chunk: Callable[[bytes], object]
) -> tuple[int, bool] | None:
    """Compare the first ``size`` bytes of the team's ledger with the copy, a chunk at a time.

    None when they agree; else ``(where they part, whether the team's file simply ended there)``.
    """

    offset = 0
    while offset < size:
        want = min(_CHUNK_BYTES, size - offset)
        theirs = _team_pread(team, want, offset)
        mine = os.pread(copy, want, offset)
        same = _common_prefix(theirs, mine)
        if same < len(theirs) or len(theirs) < want:
            return offset + same, same == len(theirs)
        on_chunk(theirs)
        offset += want
    return None


def _count_lines(fd: int, stop: int) -> int:
    lines = offset = 0
    while offset < stop:
        chunk = os.pread(fd, min(_CHUNK_BYTES, stop - offset), offset)
        if not chunk:
            break
        lines += chunk.count(b"\n")
        offset += len(chunk)
    return lines


def _stream(team: int, target: Path, limit: int) -> tuple[str, int]:
    """Copy the first ``limit`` bytes of the team's ledger to ``target``, a chunk at a time."""

    digest = hashlib.sha256()
    copied = 0
    with target.open("wb") as sink:
        while copied < limit:
            chunk = _team_pread(team, min(_CHUNK_BYTES, limit - copied), copied)
            if not chunk:
                break
            sink.write(chunk)
            digest.update(chunk)
            copied += len(chunk)
        sink.flush()
        os.fsync(sink.fileno())
    return digest.hexdigest(), copied


def _describe_divergence(team: int, copy: int, position: int, sequence: int) -> str:
    """Name what became of the witnessed record at ``position``, from a bounded look at its line."""

    back = min(position, MAX_RECORD_BYTES + 1)
    start = position - back + os.pread(copy, back, position - back).rfind(b"\n") + 1
    line = _line_at(lambda offset, size: _team_pread(team, size, offset), start)
    claimed = _loose(line, "sequence")
    if claimed == sequence:
        held = _line_at(lambda offset, size: os.pread(copy, size, offset), start)
        was, now = _loose(held, "digest"), _loose(line, "digest")
        if was == now:
            return (
                f"witnessed sequence {sequence} was edited in the team ledger (its digest field "
                f"kept, {was!s:.12}, but not its content)"
            )
        return (
            f"witnessed sequence {sequence} was edited or replaced in the team ledger "
            f"(witnessed digest {was!s:.12}, now {now!s:.12})"
        )
    if isinstance(claimed, int) and claimed > sequence:
        return (
            f"witnessed sequence {sequence} was removed from the team ledger (sequence "
            f"{_clip(claimed)} now stands in its place)"
        )
    return (
        f"witnessed sequence {sequence} was replaced in the team ledger by a line that is not "
        "that record"
    )


def _diverged(
    team: int, copy: int, position: int, truncated: bool, witnessed: int, incoming: Path
) -> _Observation:
    """Describe where the team's ledger stops being the witnessed one, and keep it as evidence.

    Everything here reads a bounded window of either file; nothing holds either file whole. A
    divergence once seen is never downgraded: if the team's file then cannot be read, to describe
    the line or to copy the evidence, the tampering stands without the description or the bytes.
    """

    complete = _count_lines(copy, position)  # witnessed records wholly before the divergence
    sequence = complete + 1
    if truncated:
        detail = (
            f"the team ledger was truncated: it holds {complete} of the {witnessed} witnessed "
            f"records in full; witnessed sequence {sequence} onward was removed"
        )
    else:
        try:
            detail = _describe_divergence(team, copy, position, sequence)
        except _TeamReadError as error:
            detail = f"witnessed sequence {sequence} no longer reads as witnessed ({error})"
    _make_dirs(incoming.parent)
    try:
        sha, size = _stream(team, incoming, MAX_TEAM_LEDGER_BYTES)
    except _TeamReadError as error:
        return _Observation("diverged", detail=f"{detail}; its bytes could not be kept ({error})")
    return _Observation("diverged", detail=detail, sha256=sha, size=size, incoming=incoming)


def _observe(
    path: Path,
    *,
    timeout: float,
    copy: int,
    held: int,
    chain: _Chain,
    incoming: Path,
    require_source: bool = False,
) -> _Observation:
    """Look at the team's ledger as a stranger would, and witness what it may.

    Read-only, never through a link, never blocked by a FIFO, for no longer than a writer could
    legitimately hold the lock, and never past the cap: the witnessed prefix is compared with the
    copy a chunk at a time, and the bytes after it are walked a window at a time -- their new
    records accepted onto ``chain`` and appended to ``copy`` as they verify (unsynced; the caller
    syncs). Witnessing reads at most ``MAX_TEAM_LEDGER_BYTES + 1`` bytes of the team's file,
    whatever ``fstat`` says; a file that contradicts the copy is then read once more, up to the cap,
    into the evidence. Memory stays at about a window whatever either file's size.

    What the team controls -- a link, a non-file, a file the witness may not open -- is
    interference. What it does not -- a read error, a missing stage -- is not.
    """

    what = "the team ledger"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError as error:
        if require_source:
            raise LedgerError("the required organizer trial ledger is absent") from error
        return _Observation("absent")
    except OSError as error:
        if require_source:
            raise LedgerError("the required organizer trial ledger cannot be opened") from error
        if error.errno in (errno.ELOOP, errno.EACCES, errno.EPERM, errno.ENXIO):
            return _interference(path, f"{what} cannot be opened: {_why(error)}")
        return _Observation("unreadable", detail=f"{what} cannot be opened: {_why(error)}")
    try:
        try:
            info = os.fstat(fd)
        except OSError as error:
            return _Observation("unreadable", detail=f"{what} cannot be examined: {_why(error)}")
        if require_source and (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise LedgerError("the required organizer trial ledger is not a private regular file")
        mine = os.fstat(copy)
        # The identity of what was opened, not of what a path resolves to: a link the team plants
        # never gets this far, and only the organizer's own misconfiguration can make the two one.
        if (info.st_dev, info.st_ino) == (mine.st_dev, mine.st_ino):
            raise LedgerError(
                f"{what} and the witness copy are one file: the copy must be the organizer's own"
            )
        if not stat.S_ISREG(info.st_mode):
            return _interference(path, f"{what} is {_kind_of(info.st_mode)}, not a regular file")
        try:
            _lock(fd, fcntl.LOCK_SH, timeout, what)
        except _LockTimeoutError as error:
            return _Observation("locked", detail=f"{error}; it was not read this pass")
        except OSError as error:
            return _Observation("unreadable", detail=f"{what} cannot be locked: {_why(error)}")
        try:
            digest = hashlib.sha256()
            parted = _compare_prefix(fd, copy, held, digest.update)
            if parted is not None:
                position, truncated = parted
                return _diverged(fd, copy, position, truncated, chain.count, incoming)
            room = MAX_TEAM_LEDGER_BYTES - held
            walk = _walk(
                chain,
                lambda offset, size: _team_pread(fd, size, offset),
                room,
                start=held,
                on_chunk=digest.update,
                sink=copy,
            )
            # The team's refusal belongs to this look, not to the copy's chain, which holds only
            # what verified.
            refused, chain.problem = chain.problem, None
            return _Observation(
                "read",
                sha256=digest.hexdigest(),
                size=held + walk.read,
                oversized=bool(_team_pread(fd, 1, held + room)),
                refused=refused,
                tail=walk.tail,
            )
        except _TeamReadError as error:
            chain.problem = None
            return _Observation("unreadable", detail=str(error))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _judge(seen: _Observation, witnessed: int) -> _Verdict:
    """What one look at the team's ledger means."""

    holds = f"the witness holds {_records(witnessed)}"
    if seen.state == "absent":
        if witnessed:
            return _Verdict(True, False, False, f"the team ledger is gone, but {holds}")
        return _Verdict(False, False, False, "no team ledger yet")
    if seen.state == "interfered":
        return _Verdict(
            True,
            False,
            False,
            f"{seen.detail}; the kit only ever writes a regular file there, and {holds}",
        )
    if seen.state == "diverged":
        return _Verdict(True, False, False, seen.detail)
    if seen.state != "read":  # unreadable or locked: nothing the team controls was seen
        return _Verdict(False, True, False, seen.detail)
    oversized = (
        f"the team ledger is larger than {MAX_TEAM_LEDGER_BYTES} bytes: nothing past that is "
        "ever witnessed"
    )
    if seen.refused is not None:
        detail = (
            "a new record does not verify, so it and everything after it stay unwitnessed: "
            f"{seen.refused}"
        )
        if seen.oversized:
            detail = f"{detail}; and {oversized}"
        return _Verdict(False, True, seen.oversized, detail)
    if seen.oversized:
        return _Verdict(False, True, True, oversized)
    if seen.tail:
        return _Verdict(
            False,
            True,
            False,
            f"the team ledger ends in {seen.tail} bytes without a newline (a torn or edited last "
            "record); they stay unwitnessed",
        )
    return _Verdict(False, False, False, "")


STATE_SCHEMA = "top40-v8-witness-state-v1"
# A findings row is a few KiB once its detail is clipped; a longer one was not written here.
_MAX_FINDING_BYTES = 1024 * 1024


def state_path(witness_copy: Path) -> Path:
    """The witness's memory of a team, beside its copy: the sticky disclosures and a checkpoint."""

    witness_copy = Path(witness_copy)
    return witness_copy.with_name(f"{witness_copy.stem}.state.json")


@dataclasses.dataclass(frozen=True)
class _Sticky:
    """What the witness remembers about a team between passes -- small, and kept in the state file.

    ``last`` is the state the findings log last recorded, so a steady state is logged once;
    ``tampered`` and ``oversized`` are the first finding of each kind (sticky disclosures);
    ``log_size`` is how far the log had been written, which says whether this memory and the log
    still agree.
    """

    last: tuple | None = None
    tampered: dict | None = None  # {"at", "detail"} of the first tampering seen
    oversized: dict | None = None  # {"at", "witnessed"} of the first pass past the cap
    log_size: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "last": None if self.last is None else list(self.last),
            "tampered": self.tampered,
            "oversized": self.oversized,
            "log_size": self.log_size,
        }

    @classmethod
    def restore(cls, saved: Mapping[str, object]) -> _Sticky | None:
        last, tampered, oversized = saved.get("last"), saved.get("tampered"), saved.get("oversized")
        size = saved.get("log_size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None
        if last is not None and not (
            isinstance(last, list)
            and len(last) == 5
            and all(isinstance(flag, bool) for flag in last[:3])
            and isinstance(last[3], str)
            and (last[4] is None or isinstance(last[4], str))
        ):
            return None
        if tampered is not None and not (
            isinstance(tampered, dict) and tampered.keys() == {"at", "detail"}
        ):
            return None
        if oversized is not None and not (
            isinstance(oversized, dict) and oversized.keys() == {"at", "witnessed"}
        ):
            return None
        return cls(
            last=None if last is None else tuple(last),
            tampered=tampered,
            oversized=oversized,
            log_size=size,
        )


def _row_state(row: Mapping[str, object]) -> tuple:
    return (
        row["tampered"],
        row["broken"],
        row.get("oversized", False),
        row["detail"],
        row.get("team_sha256"),
    )


def _replay_findings(path: Path) -> _Sticky:
    """Rebuild the witness's memory of a team from its findings log, one row at a time.

    Off the hot path: a pass reads the state file, and replays the log only when that file is
    missing or disagrees with the log's length. Rows are walked one at a time, never split from a
    whole read, so a long log costs its length in time, not in memory.
    """

    last: tuple | None = None
    tampered: dict | None = None
    oversized: dict | None = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return _Sticky()
    try:
        pending, offset, number = bytearray(), 0, 0
        while chunk := os.pread(fd, _CHUNK_BYTES, offset):
            offset += len(chunk)
            pending += chunk
            cursor = 0
            while (end := pending.find(b"\n", cursor)) >= 0:
                number += 1
                try:
                    row = json.loads(pending[cursor:end])
                except (ValueError, RecursionError) as error:
                    raise LedgerError(
                        f"the witness findings {path} line {number} is not JSON"
                    ) from error
                if (
                    not isinstance(row, dict)
                    or not {"at", "tampered", "broken", "detail"} <= row.keys()
                ):
                    raise LedgerError(f"the witness findings {path} line {number} is not a finding")
                last = _row_state(row)
                if row["tampered"] and tampered is None:
                    tampered = {"at": row["at"], "detail": row["detail"]}
                if row.get("oversized") and oversized is None:
                    oversized = {"at": row["at"], "witnessed": row.get("witnessed")}
                cursor = end + 1
            del pending[:cursor]
            if len(pending) > _MAX_FINDING_BYTES:
                raise LedgerError(f"the witness findings {path} line {number + 1} is too long")
        if pending:
            raise LedgerError(f"the witness findings {path} end without a newline; repair by hand")
    finally:
        os.close(fd)
    return _Sticky(last=last, tampered=tampered, oversized=oversized, log_size=offset)


def _load_state(path: Path) -> dict | None:
    """The state file, or None when it is missing or not one -- either way, the slow path runs."""

    try:
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) and raw.get("schema") == STATE_SCHEMA else None


def _save_state(path: Path, state: Mapping[str, object]) -> None:
    """Replace the state file atomically: a crash leaves the old one, which the next pass sees
    disagree with the copy or the log and replaces by the slow path."""

    temporary = path.with_name(f".{path.name}.{os.getpid()}.part")
    try:
        with temporary.open("wb") as handle:
            handle.write(_canonical(dict(state)))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    _fsync_directory(path.parent)


def _signature(info: os.stat_result) -> list[int]:
    """What changes whenever anything writes the file: its identity, size and both times. A write
    moves ``ctime``, and nothing short of root sets ``ctime`` back."""

    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _checkpointed(fd: int, saved: Mapping[str, object] | None) -> _Chain | None:
    """The verified chain the state file checkpointed, if the copy is still exactly the file it was
    taken from -- the same signature, ending in the checkpoint's head -- else None."""

    if saved is None or saved.get("copy") != _signature(os.fstat(fd)):
        return None
    chain = _Chain.restore(saved.get("chain"))
    if chain is None:
        return None
    size = os.fstat(fd).st_size
    if size == 0:
        return chain if chain.count == 0 and chain.head == GENESIS else None
    back = min(size, MAX_RECORD_BYTES + 1)
    window = os.pread(fd, back, size - back)
    if not window.endswith(b"\n"):
        return None
    last = window[window.rfind(b"\n", 0, len(window) - 1) + 1 : -1]
    return chain if _loose(last, "digest") == chain.head else None


def _remembered(saved: Mapping[str, object] | None, log: Path) -> _Sticky:
    """The sticky memory from the state file, if it agrees with the log's length; else a replay."""

    try:
        size = os.stat(log).st_size
    except FileNotFoundError:
        size = 0
    if saved is not None:
        sticky = _Sticky.restore(saved)
        if sticky is not None and sticky.log_size == size:
            return sticky
    return _replay_findings(log)


def _append_finding(path: Path, finding: Mapping[str, object]) -> int:
    """Append one row to the findings log -- append-only evidence, never re-read on the hot path --
    and return the log's new length."""

    created = not os.path.lexists(path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        _write(
            fd,
            _canonical(dict(finding)) + b"\n",
            restore=os.fstat(fd).st_size,
            what=f"the witness findings {path}",
        )
        size = os.fstat(fd).st_size
    finally:
        os.close(fd)
    if created:  # the sticky flags live in this file: its directory entry must survive a crash
        _fsync_directory(path.parent)
    return size


def _keep_evidence(directory: Path, seen: _Observation) -> str | None:
    """Keep what the team's ledger was when tampering was seen; return the name it is kept under.

    The first snapshot stays for good; each later one replaces ``latest.bytes``. Each is bounded
    by the size cap, so a team churning its file cannot fill the organizer's disk.
    """

    if seen.incoming is None and seen.evidence is None:
        return None  # a vanished ledger leaves nothing to keep
    _make_dirs(directory)
    name = EVIDENCE_LATEST if (directory / EVIDENCE_FIRST).exists() else EVIDENCE_FIRST
    source = seen.incoming
    if source is None:
        source = directory / f".incoming.{os.getpid()}.part"
        with source.open("wb") as handle:
            handle.write(seen.evidence or b"")
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(source, directory / name)
    _fsync_directory(directory)
    return name


def _disclose(
    log: Path,
    evidence: Path,
    at: str,
    seen: _Observation,
    verdict: _Verdict,
    records: int,
    sticky: _Sticky,
) -> _Sticky:
    """Log this pass's finding if it changes the state, keep tampered evidence; return the memory.

    A steady state is logged once; a return to clean is logged too, so a repeat of the same finding
    reads as a repeat. The first tampering and the first pass past the cap are remembered for good.
    """

    noteworthy = verdict.tampered or verdict.broken or verdict.oversized
    state = (verdict.tampered, verdict.broken, verdict.oversized, verdict.detail, seen.sha256)
    if noteworthy and sticky.last != state:
        kept = _keep_evidence(evidence, seen) if verdict.tampered else None
        row = {
            "at": at,
            "tampered": verdict.tampered,
            "broken": verdict.broken,
            "oversized": verdict.oversized,
            "detail": verdict.detail,
            "team_sha256": seen.sha256,
            "team_bytes": seen.size,
            "witnessed": records,
            "evidence": kept,
        }
    elif not noteworthy and sticky.last is not None and any(sticky.last[:3]):
        row = {
            "at": at,
            "tampered": False,
            "broken": False,
            "oversized": False,
            "detail": "the team ledger agrees with the witness copy again",
            "team_sha256": seen.sha256,
            "team_bytes": seen.size,
            "witnessed": records,
            "evidence": None,
        }
    else:
        return sticky
    size = _append_finding(log, row)
    tampered = sticky.tampered
    if tampered is None and row["tampered"]:
        tampered = {"at": at, "detail": row["detail"]}
    oversized = sticky.oversized
    if oversized is None and row["oversized"]:
        oversized = {"at": at, "witnessed": records}
    return _Sticky(last=_row_state(row), tampered=tampered, oversized=oversized, log_size=size)


def witness(
    team_ledger: Path,
    witness_copy: Path,
    *,
    lock_timeout: float = WITNESS_LOCK_TIMEOUT_SECONDS,
    reverify: bool = False,
    lane_unreadable: str | None = None,
    require_source: bool = False,
) -> WitnessReport:
    """Copy the team ledger's new records to the organizer's ``witness_copy``; disclose the rest.

    The copy is created on the first pass, even before the team has a ledger, so a copy that
    exists says the witness ran. It is append-only, never larger than ``MAX_TEAM_LEDGER_BYTES``,
    and always a byte-exact prefix of the team's ledger as it was: each pass appends the new records
    that continue the witnessed chain and verify, and stops at the first that does not.

    Tampering is never "fixed" by the witness: nothing is copied while the team's ledger
    contradicts the copy or is not a regular file. Every change in what the witness finds goes to
    the findings log, so a steady state is logged once and a return to clean is logged too.
    Tampered snapshots go to the evidence directory: the first and the latest. ``tampered`` and
    ``oversized`` stay True on every later pass, including after the file is put back.

    The pass's memory -- the sticky disclosures, and a checkpoint of the verified copy -- is kept in
    ``state_path(witness_copy)``. The copy is re-verified in full only when ``reverify`` asks, when
    there is no state file, or when the copy is not exactly the file the checkpoint was taken from
    (its identity, size and times, and its last record's digest); otherwise only the records copied
    by this pass are verified. The findings log is replayed only when the state file disagrees
    with its length. A stale evidence snapshot from a pass that died mid-stream is removed first.

    ``lane_unreadable`` says the caller found the team's lane -- the directory holding its ledger,
    which the team itself can chmod -- untraversable, and why. The pass then records that as this
    team's tampering ("lane unreadable"), described from an ``lstat`` of the lane, never followed,
    and does not try the ledger.

    ``require_source`` is used by the official host witness. The source must exist as a
    single-link, organizer-owned 0600 regular file. Absence or replacement is an organizer error,
    including when it happens after caller preflight; it never becomes a healthy zero-trial pass.

    Raises ``LedgerError`` -- with the copy rolled back to what it held -- when the witness copy
    does not verify, is the team's ledger, or cannot be read or written: it is organizer evidence,
    and witnessing over a damaged copy would launder the damage.
    """

    team_ledger, witness_copy = Path(team_ledger), Path(witness_copy)
    at = _now()
    what = f"the witness copy {witness_copy}"
    created = not os.path.lexists(witness_copy)
    log, sidecar = findings_path(witness_copy), state_path(witness_copy)
    evidence = evidence_dir(witness_copy)
    incoming = evidence / f".incoming.{os.getpid()}.part"
    # The copy's exclusive lock spans the whole pass -- the copy, the findings, the evidence, the
    # state -- so two witness processes over one team cannot interleave.
    with _exclusive(witness_copy, LOCK_TIMEOUT_SECONDS, what) as fd:
        # A snapshot left behind by a pass that died mid-stream. No live pass can own one while this
        # lock is held, so every one found here is stale.
        for stale in evidence.glob(".incoming.*.part"):
            with contextlib.suppress(FileNotFoundError):
                stale.unlink()
        saved = _load_state(sidecar)
        try:
            chain = None if reverify else _checkpointed(fd, saved)
            if chain is None:  # the slow path: verify the whole copy, a window at a time
                chain = _Chain()
                check = _walk(
                    chain, lambda offset, size: os.pread(fd, size, offset), MAX_TEAM_LEDGER_BYTES
                )
                if (
                    chain.problem is not None
                    or check.tail
                    or os.pread(fd, 1, MAX_TEAM_LEDGER_BYTES)
                ):
                    problem = chain.problem or (
                        f"it ends in {check.tail} bytes without a newline"
                        if check.tail
                        else f"it is larger than the cap, {MAX_TEAM_LEDGER_BYTES} bytes"
                    )
                    raise LedgerError(
                        f"{what} does not verify: {problem}. It is the organizer's evidence; "
                        "repair it by hand, never by witnessing over it"
                    )
            held = os.fstat(fd).st_size
            sticky = _remembered(saved, log)
        except OSError as error:
            raise LedgerError(f"{what} cannot be read: {_why(error)}") from error
        before = chain.count
        try:
            try:
                if lane_unreadable is not None:
                    seen = _interference(team_ledger.parent, f"lane unreadable: {lane_unreadable}")
                else:
                    seen = _observe(
                        team_ledger,
                        timeout=lock_timeout,
                        copy=fd,
                        held=held,
                        chain=chain,
                        incoming=incoming,
                        require_source=require_source,
                    )
                if chain.count > before:
                    os.fsync(fd)
                if created:
                    _fsync_directory(witness_copy.parent)
            except BaseException as error:
                # Nothing half-witnessed is left behind: the copy goes back to what it held.
                with contextlib.suppress(OSError):
                    os.ftruncate(fd, held)
                if isinstance(error, OSError):
                    raise LedgerError(f"could not witness into {what}: {_why(error)}") from error
                raise
            verdict = _judge(seen, chain.count)
            verdict = dataclasses.replace(verdict, detail=_clip(verdict.detail, MAX_DETAIL_CHARS))
            summary = chain.summary()
            try:
                sticky = _disclose(log, evidence, at, seen, verdict, summary.records, sticky)
                state = {
                    "schema": STATE_SCHEMA,
                    "copy": _signature(os.fstat(fd)),
                    "chain": chain.snapshot(),
                    **sticky.as_dict(),
                }
                if state != saved:
                    _save_state(sidecar, state)
            except OSError as error:
                raise LedgerError(
                    f"could not record the witness's findings for {what}: {_why(error)}"
                ) from error
        finally:
            # A snapshot not kept as evidence -- this state was already logged -- is dropped.
            with contextlib.suppress(FileNotFoundError):
                incoming.unlink()

    copied = chain.count - before
    news = f"copied {_records(copied)}" if copied else "no new records"
    detail = verdict.detail
    if not detail:
        detail = f"{news}; the witness holds {_records(summary.records)}"
    elif copied:
        detail = f"{news}; {detail}"
    if sticky.tampered is not None and not verdict.tampered:
        first = sticky.tampered
        detail = f"{detail}; tampering was witnessed earlier ({first['at']}: {first['detail']})"
    if sticky.oversized is not None and not verdict.oversized:
        first = sticky.oversized
        detail = (
            f"{detail}; the team ledger passed the size cap earlier ({first['at']}, with "
            f"{first['witnessed']} records witnessed)"
        )
    return WitnessReport(
        team_ledger=team_ledger,
        witness_copy=witness_copy,
        at=at,
        copied=copied,
        summary=summary,
        tampered=verdict.tampered or sticky.tampered is not None,
        broken=verdict.broken,
        detail=detail,
        team_sha256=seen.sha256,
        oversized=verdict.oversized or sticky.oversized is not None,
        tampered_since=None if sticky.tampered is None else sticky.tampered["at"],
        oversized_since=None if sticky.oversized is None else sticky.oversized["at"],
    )


__all__ = [
    "EVIDENCE_FIRST",
    "EVIDENCE_LATEST",
    "GENESIS",
    "JAIL_LEDGER",
    "KINDS",
    "LANE_LEDGER",
    "OFFICIAL_LEDGER",
    "LOCK_TIMEOUT_SECONDS",
    "MAX_DETAIL_CHARS",
    "MAX_LITERAL_CHARS",
    "MAX_METRICS",
    "MAX_METRIC_NAME_CHARS",
    "MAX_RECORD_BYTES",
    "MAX_TEAM_LEDGER_BYTES",
    "MAX_TEXT_CHARS",
    "SCHEMA",
    "STATE_SCHEMA",
    "WITNESS_LOCK_TIMEOUT_SECONDS",
    "Ledger",
    "LedgerError",
    "LedgerRecord",
    "LedgerSummary",
    "LedgerTicket",
    "WitnessReport",
    "evidence_dir",
    "findings_path",
    "state_path",
    "witness",
]
