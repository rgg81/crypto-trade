"""Hash-chained JSON Lines logs: append-only records whose every line commits to the one before.

Three logs of the paper desks use it (Task 35):

- the forward store's append log (``store.APPEND_LOG``): one entry per committed hourly append, with
  the digest of every row it wrote;
- the delisting detector's notices log: the first delisting signal per symbol, and every alert;
- the live append's incident log: bans, revisions, halts.

**An entry** is a JSON object with ``seq`` (0, 1, 2 ...), ``prev`` (the ``hash`` of the entry
before it, ``ZERO`` for the first) and ``hash``: the sha256 of the entry's canonical JSON without
``hash``. Canonical JSON is compact, key-sorted, ASCII and strict (no NaN or infinity), so an entry
has exactly one spelling, and each line of the file must be that spelling. A changed, dropped,
reordered or inserted line breaks the chain and ``read_chain`` raises ``ChainError``.

**Writes are atomic.** ``append`` rewrites the whole file through a temporary file, an fsync and a
rename, so a crash leaves the old log or the new one, never a torn line. The forward store's and
the incident logs are small (a few lines an hour at most), which is what makes the rewrite cheap.
The notices log grows every five minutes, so it is never rewritten: ``desk/notices_log.py`` appends
to it and verifies it incrementally, line by line with ``verify_line``.

This module imports only the standard library: ``store.py`` verifies the forward append log with it,
and ``store.py`` ships in the team kit.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ZERO = "0" * 64
_RESERVED = frozenset({"seq", "prev", "hash"})


class ChainError(RuntimeError):
    """A hash-chained log that does not verify: a line edited, dropped, reordered or torn."""


def canonical(value: object) -> bytes:
    """Compact, key-sorted, ASCII, strict JSON (``store.canonical_json``'s rules)."""

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def entry_hash(entry: Mapping[str, Any]) -> str:
    """The sha256 of ``entry``'s canonical JSON, its own ``hash`` left out."""

    body = {key: value for key, value in entry.items() if key != "hash"}
    return hashlib.sha256(canonical(body)).hexdigest()


def seal(payload: Mapping[str, Any], chain: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``payload`` as the next entry after ``chain``: ``seq``, ``prev`` and ``hash`` added."""

    clash = sorted(_RESERVED & set(payload))
    if clash:
        raise ValueError(f"an entry's payload may not set {clash}")
    entry: dict[str, Any] = {
        **payload,
        "seq": len(chain),
        "prev": chain[-1]["hash"] if chain else ZERO,
    }
    entry["hash"] = entry_hash(entry)
    canonical(entry)  # refuses NaN and anything else that is not strict JSON, before any write
    return entry


def head(chain: Sequence[Mapping[str, Any]]) -> str:
    """The ``hash`` of the last entry, or ``ZERO`` for an empty chain."""

    return chain[-1]["hash"] if chain else ZERO


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys {sorted(keys)}")
    return dict(pairs)


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def verify_line(line: bytes, *, seq: int, prev: str, where: str) -> dict[str, Any]:
    """The entry one log line holds, verified as entry ``seq`` after the entry whose hash is
    ``prev``. Raises ``ChainError`` for a line that is not the canonical spelling of an entry, a
    wrong ``seq``, a ``prev`` that is not ``prev``, or a ``hash`` that is not the entry's own."""

    try:
        entry = json.loads(line, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError) as error:
        raise ChainError(f"{where} is not strict JSON: {error}") from error
    if not isinstance(entry, dict) or not _RESERVED <= set(entry):
        raise ChainError(f"{where} is not an entry with seq, prev and hash")
    if canonical(entry) != line:
        raise ChainError(f"{where} is not the canonical spelling of its entry")
    if entry["seq"] != seq:
        raise ChainError(f"{where} has seq {entry['seq']!r}, expected {seq}")
    if entry["prev"] != prev:
        raise ChainError(f"{where} does not follow the entry before it (prev mismatch)")
    if entry["hash"] != entry_hash(entry):
        raise ChainError(f"{where} was changed after it was written (hash mismatch)")
    return entry


def read_chain(path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Every entry of the log at ``path`` (the first ``limit`` only, if given), verified.

    A missing file is an empty chain. Raises ``ChainError`` for a line that is not the canonical
    spelling of its entry, a wrong ``seq``, a ``prev`` that is not the entry before's ``hash``, or a
    ``hash`` that is not the entry's own. With ``limit``, lines after it are not read: a writer's
    uncommitted tail does not stop a reader.
    """

    path = Path(path)
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ValueError(f"limit must be a whole number >= 0, not {limit!r}")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        if limit:
            raise ChainError(f"{path} is missing, but {limit} entries are expected") from None
        return []
    if data and not data.endswith(b"\n"):
        raise ChainError(f"{path} ends in a torn line")
    chain: list[dict[str, Any]] = []
    for number, line in enumerate(data.splitlines(), start=1):
        if limit is not None and len(chain) == limit:
            break
        chain.append(verify_line(line, seq=len(chain), prev=head(chain), where=f"{path}:{number}"))
    if limit is not None and len(chain) < limit:
        raise ChainError(f"{path} holds {len(chain)} entries, but {limit} are expected")
    return chain


def write_chain(path: Path, chain: Sequence[Mapping[str, Any]]) -> None:
    """Replace the log at ``path`` with ``chain``, atomically (temporary file, fsync, rename)."""

    path = Path(path)
    body = b"".join(canonical(dict(entry)) + b"\n" for entry in chain)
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
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def append(
    path: Path, payloads: Sequence[Mapping[str, Any]], *, chain: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Seal ``payloads`` after ``chain`` (the log as read, verified) and write the result.

    The file must still hold exactly ``chain``: a log that grew or changed since it was read is a
    second writer, and nothing is written. Returns the new chain.
    """

    path = Path(path)
    current = read_chain(path)
    if [entry["hash"] for entry in current] != [entry["hash"] for entry in chain]:
        raise ChainError(f"{path} changed since it was read: another writer?")
    out = [dict(entry) for entry in chain]
    for payload in payloads:
        out.append(seal(payload, out))
    if len(out) > len(chain):
        write_chain(path, out)
    return out


__all__ = [
    "ZERO",
    "ChainError",
    "append",
    "canonical",
    "entry_hash",
    "head",
    "read_chain",
    "seal",
    "verify_line",
    "write_chain",
]
