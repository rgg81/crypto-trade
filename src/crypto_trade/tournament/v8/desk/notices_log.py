"""The delisting detector's notices log on disk (Task 35; fix round 2, N1 and N6): append-only,
verified in full on every read, every entry checked against the schema of its kind.

**Append-only (N6).** The log is a hash chain of JSON lines (``hashchain``). A detector cycle adds
its entries in one ``O_APPEND`` write followed by an fsync; nothing written is ever rewritten. A
torn last line -- a writer killed in the middle of its write -- was never an entry: readers ignore
it, and the next writer (holding the detector's lock) cuts it off before it appends.

**Verification (N6; decline sweep 5).** ``<log>.verified.json`` records the prefix the
detector last verified or wrote: its length in bytes, its entry count, its head hash, the sha256 of
its bytes and the schema version. Every read verifies the entire chain: canonical spelling,
``seq``, ``prev``, ``hash`` and schema. The prefix digest additionally detects a previously verified
prefix re-sealed in place. ``full=True`` disregards the checkpoint, as an explicit audit does.
A prefix whose sha256 changed, a
checkpoint whose offset splits a line, a prefix line that is not JSON, or a log shorter than its
verified prefix is a refusal. A checkpoint of another schema version is ignored, and the read is
full. Only the writer saves the checkpoint, after its own fsync, and readers read it before the
log, so a checkpoint never covers bytes a reader has not seen. An edited line beneath a forged
checkpoint is refused immediately; a rewrite re-sealed to the end is caught by the live append's
binding to the
heads it merged (``live_append.check_notices_binding``).

**Schemas (N1).** ``SCHEMAS`` lists, per kind, the fields every reader relies on and their types
(times are ISO text with a UTC offset). A malformed entry -- an unknown kind, a missing field, a
mistyped one -- raises ``NoticesLogError``: the live append refuses (``RefusalError``), and the
detector refuses to write after it. Every payload is checked the same way before it is written.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.desk.common import check_fields

SOURCES = ("cms", "exchange_info")
_NOTICE = {
    "notice_id": "str",
    "symbol": "str",
    "announced_at": "time",
    "observed_at": "time",
    "written_at": "time",
    "source": "str",
    "settlement_at": "time?",
    "notice_kind": "str",
    "title": "str",
    "url": "str",
    "raw_sha256": "str",
}
SCHEMAS: dict[str, dict[str, str]] = {
    "signal": _NOTICE,
    "revision": _NOTICE,
    "history": _NOTICE,
    "onboard": {
        "symbol": "str",
        "onboard_ms": "int",
        "previous_ms": "int?",
        "observed_at": "time",
        "written_at": "time",
    },
    "delivery": {
        "symbol": "str",
        "delivery_ms": "int",
        "previous_ms": "int",
        "status": "str",
        "observed_at": "time",
        "written_at": "time",
    },
    "alert": {
        "alert": "str",
        "key": "str",
        "detail": "dict",
        "observed_at": "time",
        "written_at": "time",
    },
    "incident": {
        "incident": "str",
        "source": "str",
        "observed_at": "time",
        "until": "time",
        "error": "str",
        "written_at": "time",
    },
    "cycle": {
        "started_at": "time",
        "completed_at": "time",
        "written_at": "time",
        "complete": "bool",
        "cms_complete": "bool",
        "cms_outage_since": "time?",
        "server_time": "time?",
        "exchange_info_mismatch": "int",
        "exchange_info_mismatch_since": "time?",
        "failing": "dict",
        "listed": "list",
    },
}
_STREAK = {"count": "int", "since": "time"}
# Any change of the schemas makes every checkpoint a full verification.
SCHEMA_VERSION = hashlib.sha256(hashchain.canonical(SCHEMAS)).hexdigest()[:16]


class NoticesLogError(RuntimeError):
    """The notices log does not verify, or holds a malformed entry: nothing is read from it,
    nothing is written to it."""


def entry_problems(entry: Mapping[str, Any]) -> list[str]:
    """What is wrong with one entry (or payload) against the schema of its kind."""

    kind = entry.get("kind")
    schema = SCHEMAS.get(kind) if isinstance(kind, str) else None
    if schema is None:
        return [f"unknown kind {kind!r}"]
    problems = check_fields(entry, schema)
    if problems:
        return problems
    if kind in ("signal", "revision", "history") and entry["source"] not in SOURCES:
        problems.append(f"source {entry['source']!r} is not one of {SOURCES}")
    if kind == "cycle":
        for key, streak in entry["failing"].items():
            if not isinstance(streak, dict) or check_fields(streak, _STREAK):
                problems.append(f"failing[{key!r}] is not a streak: {streak!r:.80}")
        if not all(isinstance(c, int) and not isinstance(c, bool) for c in entry["listed"]):
            problems.append(f"'listed' is not a list of catalogs: {entry['listed']!r:.80}")
    return problems


def check_entry(entry: Mapping[str, Any], where: str) -> None:
    """Raise ``NoticesLogError`` when ``entry`` is malformed."""

    problems = entry_problems(entry)
    if problems:
        kind = entry.get("kind")
        raise NoticesLogError(f"{where} ({kind}) is malformed: {'; '.join(problems)}")


def checkpoint_path(log: Path) -> Path:
    log = Path(log)
    return log.with_name(f"{log.name}.verified.json")


def status_path(log: Path) -> Path:
    """The detector's status file (R-DETECTOR-HEALTH), beside the log."""

    log = Path(log)
    return log.with_name(f"{log.name}.status.json")


@dataclasses.dataclass(frozen=True)
class Verified:
    """The checkpoint: a verified prefix of the log."""

    offset: int  # bytes
    entries: int
    head: str
    sha256: str  # of the prefix's bytes
    schema: str


@dataclasses.dataclass(frozen=True)
class LogRead:
    """The log as one read saw it."""

    path: Path
    entries: list[dict[str, Any]]
    size: int  # bytes of complete lines
    torn: int  # bytes of a torn last line after them (never an entry)
    sha256: Any  # a hashlib sha256 of the ``size`` bytes
    verified: int  # lines verified in full by this read

    @property
    def head(self) -> str:
        return hashchain.head(self.entries)


def _load_checkpoint(path: Path) -> Verified | None:
    try:
        raw = json.loads(checkpoint_path(path).read_bytes())
        mark = Verified(**raw)
    except FileNotFoundError:
        return None
    except (ValueError, TypeError) as error:
        raise NoticesLogError(f"{checkpoint_path(path)} is not a checkpoint: {error}") from error
    if mark.schema != SCHEMA_VERSION:
        return None  # written under other schemas: verify everything again
    if not (
        isinstance(mark.offset, int)
        and isinstance(mark.entries, int)
        and 0 <= mark.entries <= mark.offset
    ):
        raise NoticesLogError(f"{checkpoint_path(path)} is not a checkpoint: {raw!r:.200}")
    return mark


def read_log(path: Path, *, full: bool = False) -> LogRead:
    """Every entry of the notices log, fully verified; ``full`` also ignores its checkpoint."""

    path = Path(path)
    mark = None if full else _load_checkpoint(path)  # before the log: never ahead of what we read
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        if mark is not None and mark.entries:
            raise NoticesLogError(f"{path} is missing, but {mark.entries} entries were verified")
        data = b""
    size = data.rfind(b"\n") + 1
    body = memoryview(data)[:size]
    sha256 = hashlib.sha256()
    start, offset, prev = 0, 0, hashchain.ZERO
    if mark is not None:
        if mark.offset > size:
            raise NoticesLogError(
                f"{path} holds {size} bytes of entries, but {mark.offset} were verified: it was cut"
            )
        sha256.update(body[: mark.offset])
        if sha256.hexdigest() != mark.sha256:
            raise NoticesLogError(f"{path} changed below its verified offset {mark.offset}")
        if mark.offset and body[mark.offset - 1] != ord("\n"):
            raise NoticesLogError(f"{path}: its checkpoint's offset {mark.offset} splits a line")
        start, offset, prev = mark.entries, mark.offset, mark.head
        sha256.update(body[mark.offset :])
    else:
        sha256.update(body)
    entries: list[dict[str, Any]] = []
    prefix_prev = hashchain.ZERO
    for number, line in enumerate(bytes(body[:offset]).splitlines(), start=1):
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeDecodeError) as error:
            raise NoticesLogError(f"{path}:{number} is not JSON: {error}") from error
        if not isinstance(entry, dict):
            raise NoticesLogError(f"{path}:{number} is not an entry")
        check_entry(entry, f"{path}:{number}")  # R2-3: under any checkpoint
        try:
            hashchain.verify_line(line, seq=number - 1, prev=prefix_prev, where=f"{path}:{number}")
        except hashchain.ChainError as error:
            raise NoticesLogError(str(error)) from error
        prefix_prev = entry["hash"]
        entries.append(entry)
    if len(entries) != start or (entries and entries[-1].get("hash") != prev):
        raise NoticesLogError(f"{path}'s verified prefix does not end at its checkpoint")
    lines = bytes(body[offset:]).splitlines()
    for number, line in enumerate(lines, start=start + 1):
        where = f"{path}:{number}"
        try:
            entry = hashchain.verify_line(line, seq=len(entries), prev=prev, where=where)
        except hashchain.ChainError as error:
            raise NoticesLogError(f"the notices log does not verify: {error}") from error
        check_entry(entry, where)
        entries.append(entry)
        prev = entry["hash"]
    return LogRead(path, entries, size, len(data) - size, sha256, len(entries))


def _write_atomic(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save_checkpoint(read: LogRead) -> None:
    """Record ``read``'s whole log as verified (the writer only, holding the lock)."""

    mark = Verified(
        offset=read.size,
        entries=len(read.entries),
        head=read.head,
        sha256=read.sha256.hexdigest(),
        schema=SCHEMA_VERSION,
    )
    _write_atomic(checkpoint_path(read.path), hashchain.canonical(dataclasses.asdict(mark)))


def append_entries(read: LogRead, payloads: Sequence[Mapping[str, Any]]) -> LogRead:
    """Seal ``payloads`` after the log ``read`` saw, append them in one ``O_APPEND`` write with an
    fsync, and save the checkpoint. The log must still be exactly what was read (plus the torn
    line it held, which is cut off first): anything else is a second writer, and nothing is
    written. A malformed payload is refused before anything is written."""

    for payload in payloads:
        check_entry({key: value for key, value in payload.items()}, "a new entry")
    entries = list(read.entries)
    added = []
    for payload in payloads:
        entry = hashchain.seal(payload, entries)
        entries.append(entry)
        added.append(entry)
    if not added:
        return read
    body = b"".join(hashchain.canonical(entry) + b"\n" for entry in added)
    path = read.path
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.exists()
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        if os.fstat(descriptor).st_size != read.size + read.torn:
            raise NoticesLogError(f"{path} changed since it was read: another writer?")
        if read.torn:
            os.ftruncate(descriptor, read.size)  # a killed writer's torn line: never an entry
        view = memoryview(body)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if created:
        _fsync_dir(path.parent)
    sha256 = read.sha256.copy()
    sha256.update(body)
    written = LogRead(path, entries, read.size + len(body), 0, sha256, len(added))
    save_checkpoint(written)
    return written


def write_status(log: Path, status: Mapping[str, Any]) -> None:
    """Write the detector's status file beside ``log``, atomically."""

    _write_atomic(status_path(log), json.dumps(status, indent=1, sort_keys=True).encode() + b"\n")


__all__ = [
    "SCHEMAS",
    "SCHEMA_VERSION",
    "SOURCES",
    "LogRead",
    "NoticesLogError",
    "Verified",
    "append_entries",
    "check_entry",
    "checkpoint_path",
    "entry_problems",
    "read_log",
    "save_checkpoint",
    "status_path",
    "write_status",
]
