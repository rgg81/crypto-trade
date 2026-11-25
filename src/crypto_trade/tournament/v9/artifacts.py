"""Host-owned, content-addressed V9 artifacts. Never expose this module in a team kit."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def atomic_json(path: Path, value: object) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = canonical(value)
    fd, name = tempfile.mkstemp(prefix=".v9-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def snapshot_bundle(source: Path, root: Path, configuration: dict) -> tuple[str, Path]:
    """Snapshot one audited source and its config; no symlinks, data, bytecode or imports by path.

    Custom components belong in this source or the pinned SDK/dependencies. This deliberately
    keeps the executable closure smaller than an arbitrary participant directory.
    """
    source = Path(source)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1 or status.st_size > 262_144:
            raise ValueError("source must be a regular unlinked file within 256 KiB")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(262_145)
        if len(data) > 262_144:
            raise ValueError("source exceeds the reviewed 256 KiB envelope")
    finally:
        os.close(fd)
    compile(data, "strategy.py", "exec", dont_inherit=True)
    identity = {"source": hashlib.sha256(data).hexdigest(), "configuration": configuration}
    sha = digest(identity)
    locks = Path(root) / ".snapshot-locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (locks / (sha + ".lock")).open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        directory = Path(root) / sha
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = directory / "strategy.py"
        if target.exists():
            if target.is_symlink() or target.read_bytes() != data:
                raise ValueError("bundle collision or tampering")
        else:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        atomic_json(Path(root) / (sha + ".json"), identity)
    return sha, target


def evaluation_key(
    *,
    bundle: str,
    configuration: dict,
    data: str,
    policy: str,
    runtime: str,
    scenario: float,
    stage: str,
    start: str,
    end: str,
    account: dict,
    learned_state: str,
    random_state: str,
) -> str:
    """A continuation is reusable only with identical state and complete dependency identities."""
    fields = locals()
    if not all(
        fields[key]
        for key in (
            "bundle",
            "data",
            "policy",
            "runtime",
            "stage",
            "start",
            "end",
            "learned_state",
            "random_state",
        )
    ):
        raise ValueError("incomplete evaluation identity")
    if scenario not in (1.0, 2.0):
        raise ValueError("unsupported cost scenario")
    return digest(fields)
