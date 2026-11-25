"""The signed field-freeze record (spec §10; plan Task 12).

At the field freeze the organizer writes one record binding the finalists (their candidate,
source, book-stream and critic digests) to the policy, both activation records, the data
generation and IS mount, the salt and the journal head. The holdout partition opens only against a
record that verifies (``snapshot.build_sealed_partition``), so this file is the door to the sealed
data and is built to be hard to forge and impossible to edit unnoticed:

- **Signed.** HMAC-SHA256 under the organizer's key, ``tournament/top40-v8/private/signing.key``
  (a gitignored, 0700 directory). The tag covers the schema and the whole record.
- **Written once.** The record is linked into place atomically and never replaced; it is 0444.
- **Canonical.** The file must be byte for byte the canonical serialisation of its content, so a
  change to any byte -- even whitespace -- is refused, as is a duplicated key or a NaN.
- **Checked on both sides.** ``FreezeRecord`` validates its fields when it is built, so a record
  that verifies is also a well-formed one.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from crypto_trade.tournament.v8.policy import POLICY

SCHEMA = "top40-v8-freeze-record-v1"
DEFAULT_KEY_PATH = (
    Path(__file__).resolve().parents[4] / "tournament" / "top40-v8" / "private" / "signing.key"
)
MINIMUM_KEY_BYTES = 32
DIGEST_FIELDS = (
    "policy_sha256",
    "a1_sha256",
    "a2_sha256",
    "generation_id",
    "mount_id",
    "salt_sha256",
    "journal_head",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILE_KEYS = frozenset({"schema", "record", "hmac_sha256"})


class FreezeRecordError(ValueError):
    """A freeze record that is missing, malformed, edited, or signed under another key."""


@dataclasses.dataclass(frozen=True)
class FreezeRecord:
    """What the field freeze binds. Every digest is a lowercase sha256 hex string; ``created_at``
    is an ISO-8601 UTC instant; ``finalists`` is a non-empty tuple of JSON objects (one per
    finalist), stored as plain JSON values (lists, not tuples)."""

    edition: str
    created_at: str
    finalists: tuple[dict, ...]
    policy_sha256: str
    a1_sha256: str
    a2_sha256: str
    generation_id: str
    mount_id: str
    salt_sha256: str
    journal_head: str

    def __post_init__(self) -> None:
        if self.edition != POLICY.edition:
            raise ValueError(
                f"edition {self.edition!r} is not this tournament's {POLICY.edition!r}"
            )
        _check_created_at(self.created_at)
        object.__setattr__(self, "finalists", _plain_finalists(self.finalists))
        for name in DIGEST_FIELDS:
            value = getattr(self, name)
            if not (isinstance(value, str) and _SHA256.fullmatch(value)):
                raise ValueError(f"{name} must be a lowercase sha256 hex digest, got {value!r}")


def _check_created_at(value: object) -> None:
    if not isinstance(value, str):
        raise ValueError(f"created_at must be an ISO-8601 UTC string, got {value!r}")
    try:
        stamp = dt.datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"created_at {value!r} is not ISO-8601: {error}") from error
    if "T" not in value or stamp.utcoffset() != dt.timedelta(0):
        raise ValueError(f"created_at {value!r} must be a UTC instant such as 2026-10-04T12:00:00Z")


def _plain_finalists(value: object) -> tuple[dict, ...]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Sequence):
        raise ValueError(
            f"finalists must be a sequence of JSON objects, got {type(value).__name__}"
        )
    if not value:
        raise ValueError("a freeze needs at least one finalist")
    plain = []
    for index, finalist in enumerate(value):
        if not isinstance(finalist, Mapping) or not finalist:
            raise ValueError(f"finalist {index} must be a non-empty JSON object, got {finalist!r}")
        try:
            _check_json(finalist, f"finalist {index}")
            plain.append(json.loads(json.dumps(finalist, allow_nan=False, sort_keys=True)))
        except (TypeError, ValueError) as error:
            raise ValueError(f"finalist {index} is not strict JSON: {error}") from error
    return tuple(plain)


def _check_json(value: object, where: str) -> None:
    """Strict JSON only: string keys, finite numbers, no sets or other objects. ``json.dumps``
    would silently turn an integer key into a string, which is a different record."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{where} has the non-string key {key!r}")
            _check_json(item, f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_json(item, f"{where}[{index}]")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{where} is {value!r}; JSON has no NaN or infinity")
    elif value is not None and not isinstance(value, (str, int, bool)):
        raise TypeError(f"{where} holds a {type(value).__name__}, which is not JSON")


def _record_dict(record: FreezeRecord) -> dict[str, object]:
    return {field.name: getattr(record, field.name) for field in dataclasses.fields(record)}


def _signed_body(record: Mapping[str, object]) -> bytes:
    """The bytes the tag covers: the schema and the record, as compact canonical JSON."""

    payload = {"record": record, "schema": SCHEMA}
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def _file_bytes(record: Mapping[str, object], tag: str) -> bytes:
    payload = {"hmac_sha256": tag, "record": record, "schema": SCHEMA}
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    return (text + "\n").encode()


def _check_key(key: object) -> bytes:
    if not isinstance(key, (bytes, bytearray)):
        raise TypeError(f"the signing key must be bytes, got {type(key).__name__}")
    if len(key) < MINIMUM_KEY_BYTES:
        raise FreezeRecordError(f"the signing key must be at least {MINIMUM_KEY_BYTES} bytes")
    return bytes(key)


def load_signing_key(path: Path | None = None) -> bytes:
    """The organizer's signing key, read from ``path`` (default ``DEFAULT_KEY_PATH``)."""

    path = DEFAULT_KEY_PATH if path is None else Path(path)
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        raise FreezeRecordError(f"no signing key at {path}") from None
    except OSError as error:
        raise FreezeRecordError(f"cannot read the signing key at {path}: {error}") from error
    if len(key) < MINIMUM_KEY_BYTES:
        raise FreezeRecordError(f"the signing key at {path} is shorter than 32 bytes")
    return key


def write_freeze_record(record: FreezeRecord, path: Path, key: bytes) -> str:
    """Sign ``record`` and write it to ``path``, once; return the HMAC-SHA256 tag (hex).

    The file is written to a temporary name, flushed to disk and hard-linked into place, which
    fails if ``path`` exists: a freeze record is never replaced. It is left 0444."""

    if not isinstance(record, FreezeRecord):
        raise TypeError(f"expected a FreezeRecord, got {type(record).__name__}")
    key = _check_key(key)
    path = Path(path)
    content = _record_dict(record)
    tag = hmac.new(key, _signed_body(content), hashlib.sha256).hexdigest()
    data = _file_bytes(content, tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o444)
        # The one write-once gate: a hard link is atomic and refuses an existing name, so two
        # writers racing for the same path cannot both succeed (a prior exists() check could).
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise FileExistsError(f"a freeze record already exists at {path}; it is written once")
    finally:
        Path(temporary).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return tag


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise FreezeRecordError(f"duplicate keys in a JSON object: {sorted(keys)}")
    return dict(pairs)


def _no_constant(name: str) -> object:
    raise FreezeRecordError(f"{name} is not JSON")


def verify_freeze_record(path: Path, key: bytes | None = None) -> FreezeRecord:
    """The record at ``path``, if its bytes are canonical and its tag verifies under ``key``
    (default: the key file at ``DEFAULT_KEY_PATH``); otherwise ``FreezeRecordError``, whatever
    is wrong -- the file, its content, its tag or the key itself."""

    path = Path(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise FreezeRecordError(f"no freeze record at {path}") from None
    except OSError as error:
        raise FreezeRecordError(f"cannot read the freeze record at {path}: {error}") from error
    if key is None:
        key = load_signing_key()
    else:
        try:
            key = _check_key(key)
        except TypeError as error:
            raise FreezeRecordError(str(error)) from error
    try:
        stored = json.loads(data, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError) as error:
        raise FreezeRecordError(f"the freeze record at {path} is not JSON: {error}") from error
    if not isinstance(stored, dict) or set(stored) != _FILE_KEYS:
        raise FreezeRecordError(
            f"the freeze record at {path} must hold exactly {sorted(_FILE_KEYS)}"
        )
    if stored["schema"] != SCHEMA:
        raise FreezeRecordError(f"the freeze record's schema is {stored['schema']!r}, not {SCHEMA}")
    content, tag = stored["record"], stored["hmac_sha256"]
    if not isinstance(content, dict):
        raise FreezeRecordError("the freeze record's record must be a JSON object")
    if not (isinstance(tag, str) and _SHA256.fullmatch(tag)):
        # Checked before compare_digest, which refuses non-ASCII strings with a TypeError.
        raise FreezeRecordError("the freeze record's tag is not a lowercase sha256 hex digest")
    if _file_bytes(content, tag) != data:
        raise FreezeRecordError(f"the freeze record at {path} is not in canonical form: edited")
    expected = hmac.new(key, _signed_body(content), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, tag):
        raise FreezeRecordError(
            f"the freeze record's signature does not verify under this key: {path} was edited or "
            "signed under another key"
        )
    names = {field.name for field in dataclasses.fields(FreezeRecord)}
    if set(content) != names:
        raise FreezeRecordError(
            f"the freeze record's fields are {sorted(content)}, not {sorted(names)}"
        )
    try:
        return FreezeRecord(**content)
    except (TypeError, ValueError) as error:
        raise FreezeRecordError(f"the freeze record at {path} is malformed: {error}") from error


__all__ = [
    "DEFAULT_KEY_PATH",
    "DIGEST_FIELDS",
    "MINIMUM_KEY_BYTES",
    "SCHEMA",
    "FreezeRecord",
    "FreezeRecordError",
    "load_signing_key",
    "verify_freeze_record",
    "write_freeze_record",
]
