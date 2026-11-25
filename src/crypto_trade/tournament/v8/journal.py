# Forked from src/crypto_trade/tournament/v6/journal.py @ 0490bfd7 (V8 schema version and
# closed event vocabulary; user_decision must carry a verbatim quote and a decision mapping;
# payloads must be strict-JSON mappings, with no NaN or infinity; read takes a shared lock,
# re-applies every append rule and raises JournalError on any malformed file; verify() added;
# iter_events refuses unknown names; the digest covers the payload exactly as stored, which fixes
# V6's integer-key records that failed their own verification).
"""Append-only, hash-chained organizer journal for Top-40 V8.

Every organizer operation is recorded before the thing it authorises happens: an activation
before the first round opens, a segment launch before its process starts, a submission's receipt
before it is evaluated, the first sealed read before any holdout result exists. That ordering is
what makes the record evidence rather than a log -- a log written afterwards can only describe
what someone believed happened. The round runner rebuilds its state from this file after a
restart, so it is the tournament's memory as well as its record.

Four properties earn their complexity.

**The chain.** Each record carries the digest of its predecessor, so a record cannot be edited,
reordered or removed without invalidating everything after it. Prior editions relied on this to
prove that a restart inherited no evidence from the run it replaced. The first record -- the
genesis -- carries the journal's own **anchor** in itself (ruling R-GENESIS-MARK, Task 32): an
``anchor`` field of 256 fresh random bits from ``secrets``, drawn by the ``append`` that begins the
journal, covered by the digest, and present on the genesis alone; its ``previous_sha256`` is
:func:`genesis_previous` of that anchor. So no two journals share a genesis digest, even when they
begin with the very same event (a record bound to one journal's genesis -- an activation -- never
holds in another begun alike), and a journal cut at its head is refused: its new first record
carries no anchor, and chains to a real record rather than to its own mark.

**The vocabulary is closed and the sealed read is a point of no return.** ``append`` refuses an
event type it does not know, it refuses an ``amendment`` outright once a ``sealed_observed``
record exists, and it refuses a second record of any of the finals' milestones (``ONCE_ONLY``:
the activations, the freeze, the first sealed read, the release, the launch; R-ONCE-ONLY-EVENTS).
The modules that drive the finals may check the same things first, to raise the error their
callers expect -- but the refusal lives *here* as well, because a rule enforced
only in the one function that is supposed to obey it is a rule with a one-line way around it,
and a field re-opened after sealed evidence has been seen is how a prior edition lost its
result.

**The user's words are kept verbatim.** A ``user_decision`` carries the user's own words as a
non-empty string ``quote``, stored exactly as given, beside the organizer's structured reading of
them in a ``decision`` mapping. A decision journalled without the words that made it is the
organizer's paraphrase, and the paraphrase is exactly what a later dispute would be about.

**Reading re-applies the rules.** The chain is not a signature: anyone holding the file can
recompute every digest, so a record written by hand -- or by any path other than ``append`` --
chains perfectly well. ``read`` therefore re-applies the vocabulary, the sealed door and the
decision rule to every record, and refuses any line that is not exactly a record: a key the
digest does not cover is content nobody can vouch for. ``verify`` and every ``append`` (which
reads first) inherit this, so a journal that verifies is one in which every rule held for every
record, however it was written.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path

SCHEMA_VERSION = "top40-v8-journal-v1"
GENESIS = "0" * 64  # the head of an empty journal
ANCHOR_BYTES = 32  # the genesis record's anchor: fresh random bits per journal (R-GENESIS-MARK)
GENESIS_TAG = b"top40-v8-genesis\0"
_ANCHOR = re.compile(r"[0-9a-f]{64}")

# The event types the rules name. Named, because ``append`` and ``read`` enforce those rules
# themselves rather than trusting every caller to check first.
SEALED_OBSERVED = "sealed_observed"
AMENDMENT = "amendment"
USER_DECISION = "user_decision"
# An organizer incident that changes no team's state (ruling R-JOURNAL-INCIDENT, Task 29): witness
# findings, a late deadline step, a kill past its grace, a parked team. It names its ``kind``.
INCIDENT = "incident"

EVENT_TYPES = frozenset(
    {
        # Activation, rehearsal, spikes.
        "activated_a1",
        "activated_a2",
        "rehearsal_started",
        "rehearsal_completed",
        "spike_receipt",
        # Rounds and segments.
        "round_opened",
        "segment_probed",
        "segment_launched",
        "segment_ended",
        "agent_handoff",
        "credit_granted",
        "infrastructure_fault",
        INCIDENT,
        "repair_granted",
        # Theses and uniqueness.
        "thesis_registered",
        "registry_frozen",
        "collision_resolved",
        "directive_issued",
        "near_duplicate",
        # Submissions and results.
        "submission_received",
        "official_evaluated",
        "integrity_checked",
        "critic_reviewed",
        "scorecards_published",
        "leaderboard_published",
        "round_closed",
        "is_ranked",
        # The user.
        USER_DECISION,
        "rounds_extended",
        # Finals.
        "field_frozen",
        SEALED_OBSERVED,
        "release_published",
        "catchup_verdict",
        "desk_deployed",
        "launch",
        # Amendments.
        AMENDMENT,
    }
)

# A record line holds exactly these keys. One the digest does not cover is content nobody can vouch
# for, so it is refused rather than ignored.
_RECORD_KEYS = frozenset(
    {"schema_version", "sequence", "event_type", "payload", "previous_sha256", "record_sha256"}
)
# The genesis record alone carries one more, its ``anchor`` (R-GENESIS-MARK); the digest covers it.
_GENESIS_KEYS = _RECORD_KEYS | {"anchor"}

# Ruling R-ONCE-ONLY-EVENTS (Task 32): the finals' milestones happen once. A second record of any
# of these -- a second activation, a second freeze, a second first-sealed-read, a second release, a
# second launch -- would leave every later step unable to tell which one stands, so the journal
# refuses it at ``append`` and at ``read``, whoever wrote it.
ONCE_ONLY = frozenset(
    {
        "activated_a1",
        "activated_a2",
        "field_frozen",
        SEALED_OBSERVED,
        "release_published",
        "launch",
    }
)

_LATE_AMENDMENT = (
    "no amendment after the first sealed read; the journal already contains a "
    f"{SEALED_OBSERVED} record, so any change from here is retrospective"
)


def _once_only(event: str) -> str:
    return (
        f"{event} happens once (R-ONCE-ONLY-EVENTS): the journal already holds one, and a second "
        "would leave every later step unable to tell which one stands"
    )


class JournalError(RuntimeError):
    """The journal is missing or malformed, its chain does not verify, or a rule refuses it."""


def _canonical(payload: Mapping[str, object]) -> bytes:
    # Strict JSON (ruling R-JOURNAL-NAN): without ``allow_nan=False``, ``json`` writes NaN and the
    # infinities as the bare tokens ``NaN`` and ``Infinity``, which strict readers refuse.
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def _non_finite_at(payload: Mapping[str, object]) -> str | None:
    """The key path of the first NaN or infinity in ``payload`` -- ``folds[1].sharpe`` -- or None.

    Walks what ``json`` serialises -- mappings, lists, tuples -- depth first and in order, with an
    explicit stack rather than recursion, visiting each container once. So neither a reference
    cycle nor deep nesting can stop the walk: ``json`` refuses both by itself, and must get the
    chance to. None, not "", means none found: a number under an empty key has the path "".
    """

    visited: set[int] = set()
    pending: list[tuple[str, object]] = [("", payload)]
    while pending:
        where, value = pending.pop()
        if isinstance(value, float):
            if not math.isfinite(value):
                return where
            continue
        if id(value) in visited:
            continue
        if isinstance(value, Mapping):
            children = [
                (f"{where}.{key}" if where else str(key), item) for key, item in value.items()
            ]
        elif isinstance(value, list | tuple):
            children = [(f"{where}[{index}]", item) for index, item in enumerate(value)]
        else:
            continue
        visited.add(id(value))
        pending.extend(reversed(children))  # reversed, so the first child is the next one popped
    return None


@dataclasses.dataclass(frozen=True, slots=True)
class Record:
    sequence: int
    event_type: str
    payload: Mapping[str, object]
    previous_sha256: str
    record_sha256: str
    anchor: str | None = None  # the genesis record's alone (R-GENESIS-MARK)

    def as_dict(self) -> dict[str, object]:
        found: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "sequence": self.sequence,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "previous_sha256": self.previous_sha256,
            "record_sha256": self.record_sha256,
        }
        if self.anchor is not None:
            found["anchor"] = self.anchor
        return found


def genesis_previous(anchor: str) -> str:
    """The ``previous_sha256`` of a genesis record whose ``anchor`` is ``anchor``: the sha256 of
    ``GENESIS_TAG`` and the anchor's bytes (R-GENESIS-MARK). No record's digest is ever one."""

    return hashlib.sha256(GENESIS_TAG + bytes.fromhex(anchor)).hexdigest()


def _digest(
    sequence: int,
    event_type: str,
    payload: Mapping[str, object],
    previous: str,
    anchor: str | None = None,
) -> str:
    body: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "sequence": sequence,
        "event_type": event_type,
        "payload": dict(payload),
        "previous_sha256": previous,
    }
    if anchor is not None:
        body["anchor"] = anchor
    return hashlib.sha256(_canonical(body)).hexdigest()


def _refusal(event: str, payload: object) -> str | None:
    """Why a record of ``event`` carrying ``payload`` may never stand in a journal; None if it may.

    These are the rules that need only the record itself. The sealed door needs the records before
    it as well, so it is checked wherever the chain is in hand: in ``append`` under the lock, and in
    ``read`` as it walks the chain.
    """

    if event not in EVENT_TYPES:
        return f"unknown event type: {event}"
    if not isinstance(payload, Mapping):
        return f"the payload of {event} must be a mapping, not {type(payload).__name__}"
    where = _non_finite_at(payload)
    if where is not None:
        return (
            f"the payload of {event} holds a non-finite number at {where}; journal payloads are "
            "strict JSON, so an undefined number is written as null"
        )
    if event == INCIDENT:
        kind = payload.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            return f"{INCIDENT} needs what happened as a non-empty string 'kind'"
    if event == USER_DECISION:
        quote = payload.get("quote")
        # Checked, never normalised: the quote is stored exactly as given. Whitespace alone is
        # nobody's words, so it is refused like an empty string.
        if not isinstance(quote, str) or not quote.strip():
            return f"{USER_DECISION} needs the user's words verbatim as a non-empty string 'quote'"
        if not isinstance(payload.get("decision"), Mapping):
            return f"{USER_DECISION} needs what was decided as a 'decision' mapping"
    return None


def initialize(path: str | Path) -> Path:
    """Create an empty journal. Refuses to overwrite an existing one."""

    resolved = Path(path)
    if resolved.exists():
        raise JournalError(f"journal already exists: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.touch()
    return resolved


def _parse(number: int, line: str) -> Record:
    """One line as a record, or a ``JournalError``.

    Never a ``KeyError`` or a ``TypeError``, and never ``json``'s own ``ValueError`` or
    ``RecursionError``. A caller that handles a journal that does not verify -- the round runner,
    the status command -- must be stopped by the evidence, not crashed by it.
    """

    # Strict JSON on the way in as well as the way out. ``parse_constant`` sees only the bare
    # tokens ``NaN`` and ``Infinity``; a literal too large for a double, such as ``1e999``, never
    # reaches it and becomes an infinity inside ``float``. So every float literal is checked too.
    def strict_constant(constant: str) -> object:
        raise JournalError(f"journal line {number} is not strict JSON: it holds {constant}")

    def strict_float(literal: str) -> float:
        value = float(literal)
        if not math.isfinite(value):
            raise JournalError(
                f"journal line {number} is not strict JSON: {literal} is not a finite number"
            )
        return value

    try:
        raw = json.loads(line, parse_constant=strict_constant, parse_float=strict_float)
    except ValueError as error:  # a JSONDecodeError, or an integer past the digit limit
        raise JournalError(f"journal line {number} is not valid JSON") from error
    except RecursionError as error:  # nesting past the decoder's depth limit
        raise JournalError(f"journal line {number} is nested too deeply to parse") from error
    if not isinstance(raw, dict) or raw.keys() not in (_RECORD_KEYS, _GENESIS_KEYS):
        raise JournalError(
            f"journal line {number} is malformed: a record has exactly the keys "
            + ", ".join(sorted(_RECORD_KEYS))
            + " (and the genesis record its anchor)"
        )
    if raw["schema_version"] != SCHEMA_VERSION:
        raise JournalError(f"journal line {number} has an unknown schema version")
    sequence = raw["sequence"]
    texts = (raw["event_type"], raw["previous_sha256"], raw["record_sha256"])
    texts += (raw["anchor"],) if "anchor" in raw else ()
    # ``bool`` is an ``int`` to Python, and ``false`` would otherwise pass for sequence 0.
    if (
        isinstance(sequence, bool)
        or not isinstance(sequence, int)
        or not isinstance(raw["payload"], dict)
        or not all(isinstance(text, str) for text in texts)
    ):
        raise JournalError(f"journal line {number} is malformed: a field has the wrong type")
    return Record(
        sequence=sequence,
        event_type=raw["event_type"],
        payload=raw["payload"],
        previous_sha256=raw["previous_sha256"],
        record_sha256=raw["record_sha256"],
        anchor=raw.get("anchor"),
    )


def read(path: str | Path) -> list[Record]:
    """Read and verify the whole journal: every line, the chain, every digest and every rule.

    The bytes are taken under a shared lock. ``append`` writes under an exclusive one, so a reader
    waits for a record that is being written instead of seeing half of it, which would read as a
    torn journal: a false tamper error on an intact file. Parsing happens after the lock is
    released, on the snapshot, so no reader holds a writer up for longer than one read of the file.
    Every public reader -- ``verify``, ``head``, ``iter_events``, ``sealed_has_been_read`` -- comes
    through here.
    """

    resolved = Path(path)
    if not resolved.is_file():
        raise JournalError(f"journal is missing: {resolved}")
    with resolved.open("rb") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        try:
            data = handle.read()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return _records(resolved, data)


def _records(resolved: Path, data: bytes) -> list[Record]:
    """Parse and verify a journal's bytes: every line, the chain, every digest and every rule.

    The one parser. ``read`` hands it a snapshot taken under the shared lock; ``append`` hands it
    the file as it stands under the exclusive lock it already holds.
    """

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise JournalError(f"journal is not valid UTF-8: {resolved}") from error
    # ``append`` ends every record with a newline. A journal that does not end with one was cut
    # short or edited -- and the next record appended would be glued onto its last line, breaking
    # the journal by the very act of extending it.
    if text and not text.endswith("\n"):
        raise JournalError(
            "journal does not end with a newline; its last record was cut short or edited: "
            f"{resolved}"
        )
    records: list[Record] = []
    previous = ""
    sealed = False
    seen: set[str] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        record = _parse(number, line)
        if record.sequence != len(records):
            raise JournalError(
                f"journal line {number} is out of order: expected sequence {len(records)}"
            )
        if not records:  # the genesis: its own anchor, its mark (R-GENESIS-MARK)
            if record.anchor is None or not _ANCHOR.fullmatch(record.anchor):
                raise JournalError(
                    f"journal line {number} is the first record and carries no anchor of 64 hex "
                    "digits: it is no genesis -- the journal was cut at its head, or forged"
                )
            if record.previous_sha256 != genesis_previous(record.anchor):
                raise JournalError(
                    f"journal line {number} is the first record and does not chain to its own "
                    "anchor's mark: the journal was cut at its head, or forged"
                )
        elif record.anchor is not None:
            raise JournalError(
                f"journal line {number} carries an anchor: only the genesis record does"
            )
        elif record.previous_sha256 != previous:
            raise JournalError(
                f"journal line {number} does not chain to its predecessor; "
                "a record has been edited, reordered or removed"
            )
        try:
            expected = _digest(
                record.sequence,
                record.event_type,
                record.payload,
                record.previous_sha256,
                record.anchor,
            )
        except (ValueError, RecursionError) as error:
            # A backstop. No line that parsed strictly is known to fail here, but the encoder's
            # depth limit depends on the stack it runs on, which nothing in the file controls.
            raise JournalError(
                f"journal line {number} cannot be re-serialised to check its digest: {error}"
            ) from error
        if record.record_sha256 != expected:
            raise JournalError(f"journal line {number} has a tampered digest")
        # The rules are re-applied to every record rather than trusted to have been applied on the
        # way in: the chain is not a signature, so a record written by hand chains perfectly well.
        refusal = _refusal(record.event_type, record.payload)
        if refusal is None and record.event_type == AMENDMENT and sealed:
            refusal = _LATE_AMENDMENT
        if refusal is None and record.event_type in ONCE_ONLY and record.event_type in seen:
            refusal = _once_only(record.event_type)
        if refusal is not None:
            raise JournalError(f"journal line {number} breaks a journal rule: {refusal}")
        sealed = sealed or record.event_type == SEALED_OBSERVED
        seen.add(record.event_type)
        records.append(record)
        previous = record.record_sha256
    return records


def verify(path: str | Path) -> None:
    """Raise ``JournalError`` unless the whole journal verifies.

    Every line must be exactly a record, and the chain, every digest and every rule ``append``
    enforces must hold for every record. A journal cut back to an earlier complete record still
    verifies: the chain proves what is there, not that nothing came after it. Proving that takes a
    head recorded somewhere else, which is why the field freeze binds ``head``.
    """

    read(path)


def head(path: str | Path) -> str:
    records = read(path)
    return records[-1].record_sha256 if records else GENESIS


# One writer at a time, across threads *and* across processes.
#
# ``append`` is a read-verify-write cycle, and the verify is what makes the missing lock fatal
# rather than merely untidy: two writers that read the same chain compute the same ``sequence`` and
# the same ``previous_sha256``, both write, and the chain forks into two records claiming one
# position and one parent. Every later ``read`` then raises, permanently -- the evidence of which
# record came first is gone, so there is nothing to recover from. This is the audit record for the
# whole result.
#
# It is not a rare interleaving either. The round runner fills three slots at once, every segment
# journals, and the organizer's own tools write the same file, so parallel appends are the ordinary
# operating condition of the tournament.
#
# ``flock`` is the load-bearing half, and it is load-bearing for *both* failure modes. A
# ``threading.Lock`` alone would do nothing about slots being separate processes -- and it would
# sail through a thread-only test while leaving that wide open, which is the fixture-blind mistake
# this build keeps repeating. ``test_two_separate_processes_do_not_fork_the_chain`` exists to fail
# in exactly that case, and it is the only test in the file that does.
#
# Be precise about ``_WRITER_LOCK``, because a guard that quietly does nothing is worse than none.
# On Linux an ``flock`` is held per *open file description*, and each call below opens its own
# handle, so two threads of one process conflict on it just as two processes do -- measured against
# V8's own tests: removing ``_WRITER_LOCK`` leaves every test in test_v8_journal.py green across
# repeated runs. It is kept as the portable half rather than the necessary one: it is what
# serialises callers on any platform whose advisory locks are per-process instead, and it costs an
# uncontended atomic. **No test pins it**, and that is stated here rather than left for a reader to
# assume otherwise.
#
# Readers are the other side of the same ``flock``. ``read`` holds ``LOCK_SH`` just long enough to
# take its bytes, so it waits for a record that is being written rather than reporting the half it
# would otherwise see as a torn journal -- review measured two such false errors in about 26k
# unlocked reads against one writer process. ``test_a_reader_waits_for_an_append_in_progress`` pins
# it. Readers never take ``_WRITER_LOCK``: a writer holding it may wait on a reader's ``flock``, but
# no reader ever waits on it, so the two cannot deadlock. The same Linux semantics carry this: on a
# platform whose locks are per-process, a reader thread would not be held off by a writer thread of
# its own process.
#
# The lock lives here rather than in any driver so that every caller inherits it, including the
# organizer's own tools, which touch the same file.
_WRITER_LOCK = threading.Lock()


@contextlib.contextmanager
def _exclusive(resolved: Path) -> Iterator[object]:
    """Hold the journal exclusively for a whole read-verify-write cycle.

    Not re-entrant: ``flock`` is held per open file description, so a nested ``append`` on the same
    file would block on itself. Nothing nests today and nothing should.
    """

    with _WRITER_LOCK:
        # Opened in append mode, so the same handle carries the write and the lock cannot be
        # dropped between verifying the chain and extending it.
        with resolved.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield handle
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def append(path: str | Path, event: str, payload: Mapping[str, object]) -> Record:
    """Append one record of ``event``, verifying the existing journal first.

    Refuses, with a ``JournalError`` and without writing anything:
    - an event outside the vocabulary;
    - a payload that is not a mapping;
    - a payload that is not strict JSON. That means NaN or an infinity anywhere in it, named by
      its key path, or anything else ``json`` cannot write;
    - a ``user_decision`` without its verbatim ``quote`` and its ``decision`` mapping;
    - an ``amendment`` once the sealed data have been observed;
    - a second record of an event of ``ONCE_ONLY`` (R-ONCE-ONLY-EVENTS).

    Verifying before writing costs a full read and is worth it: appending onto a journal that no
    longer verifies would bury the evidence of whatever broke it. The same read answers whether the
    sealed data have been observed, so the one-way door costs nothing extra to enforce here.

    The verify, the door and the write all happen under one exclusive lock -- see ``_WRITER_LOCK``.
    The window between verifying and writing is exactly where a concurrent writer forks the chain,
    so narrowing the lock to the write alone would leave the defect in place.
    """

    refusal = _refusal(event, payload)
    if refusal is not None:
        raise JournalError(refusal)
    resolved = Path(path)
    # Checked before opening: ``open(..., "a")`` would create the file, and "no events" and
    # "no journal" are different claims.
    if not resolved.is_file():
        raise JournalError(f"journal is missing: {resolved}")
    # Hashed exactly as it will be stored and read back -- tuples as lists, keys as strings. V6
    # hashed the caller's object instead, and integer keys sort differently from their strings, so
    # a payload keyed by rank 1..11 wrote a record that failed its own verification and refused
    # every append after it. The round trip also hands the caller the very record ``read`` returns.
    try:
        stored = json.loads(_canonical(dict(payload)))
    except (TypeError, ValueError, RecursionError) as error:
        # Whatever ``json`` cannot write -- a set, keys of mixed types, a reference cycle, an
        # integer past the digit limit, nesting past the encoder's depth -- is the journal's
        # refusal, not ``json``'s exception.
        raise JournalError(f"the payload of {event} is not strict JSON: {error}") from error

    with _exclusive(resolved) as handle:
        # Parsed straight from the file under the exclusive lock already held -- not through
        # ``read``, whose shared lock is taken on a new open file description and would wait on
        # this very append for ever.
        records = _records(resolved, resolved.read_bytes())
        # The one-way door is enforced *here*, not only by the module driving the sealed batch. A
        # refusal that lives solely in the caller is a refusal with a way around it, one line long.
        if event == AMENDMENT and any(r.event_type == SEALED_OBSERVED for r in records):
            raise JournalError(_LATE_AMENDMENT)
        # So is the rule of the finals' milestones (R-ONCE-ONLY-EVENTS), under the same lock: two
        # writers cannot both pass it.
        if event in ONCE_ONLY and any(r.event_type == event for r in records):
            raise JournalError(_once_only(event))
        sequence = len(records)
        # the genesis carries the journal's anchor, fresh random bits, and chains to its mark
        # (R-GENESIS-MARK); every later record chains to its predecessor
        anchor = None if records else secrets.token_hex(ANCHOR_BYTES)
        previous = records[-1].record_sha256 if anchor is None else genesis_previous(anchor)
        record = Record(
            sequence=sequence,
            event_type=event,
            payload=stored,
            previous_sha256=previous,
            record_sha256=_digest(sequence, event, stored, previous, anchor),
            anchor=anchor,
        )
        line = _canonical(record.as_dict()).decode() + "\n"
        # Flush to disk before releasing the lock: a caller that has been told the record exists
        # must not be able to act on the strength of one still sitting in a buffer.
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return record


def iter_events(path: str | Path, event: str) -> Iterator[Record]:
    """The records of one event type, in journal order.

    Refuses a name outside the vocabulary rather than yielding nothing for it: a misspelt event
    would otherwise read as "this never happened", which is the quiet way for a resume, a status
    line or a gate to go wrong. The journal is read and verified at the call rather than on first
    iteration, so a broken journal fails where it is asked about.
    """

    if event not in EVENT_TYPES:
        raise JournalError(f"unknown event type: {event}")
    return iter([record for record in read(path) if record.event_type == event])


def sealed_has_been_read(path: str | Path) -> bool:
    """Whether any sealed observation has been made.

    The one-way door of the edition. Once a sealed result has been looked at, no field may be
    re-opened -- ``append`` refuses an amendment on this, and the answer comes from the *journal*
    rather than from a flag someone sets, because the journal is the artifact that cannot be
    quietly rewritten.
    """

    return any(True for _ in iter_events(path, SEALED_OBSERVED))


__all__ = [
    "ANCHOR_BYTES",
    "AMENDMENT",
    "EVENT_TYPES",
    "GENESIS",
    "INCIDENT",
    "ONCE_ONLY",
    "SCHEMA_VERSION",
    "SEALED_OBSERVED",
    "USER_DECISION",
    "JournalError",
    "Record",
    "append",
    "head",
    "initialize",
    "iter_events",
    "read",
    "sealed_has_been_read",
    "verify",
    "GENESIS_TAG",
    "genesis_previous",
]
