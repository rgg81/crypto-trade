"""V14 runtime exposure continues the exact inherited chain without changing the frozen input."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json

from .evidence import _locked, _period, _read, _write_once
from .paths import private_root
from .runtime import ROOT


def _file(path):
    if path != path.resolve() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("runtime exposure requires regular real single-link files")


def initialize(root, *, prefix, binding, synthetic=False):
    from .release import artifact

    root = private_root(root, synthetic=synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = artifact(prefix, synthetic=synthetic)
    data = source.read_bytes()
    if (
        not synthetic
        and data
        != (ROOT / "tournament/top40-v16/private/inherited-v12/exposure.jsonl").read_bytes()
    ):
        raise ValueError(
            "actual V14 runtime must retain the complete byte-identical inherited exposure prefix"
        )
    inherited = hashchain.read_chain(source)
    pin = dict(
        schema="top40-v16-exposure-prefix-v1",
        source=prefix,
        binding=binding,
        bytes=len(data),
        entries=len(inherited),
        head=hashchain.head(inherited),
    )
    with _locked(root):
        if (root / "prefix.json").exists():
            if _read(root, "prefix.json")[0] != pin:
                raise ValueError(
                    "runtime exposure cannot replace inherited history or its frozen binding"
                )
        else:
            _write_once(root, "prefix.json", pin)
        log = root / "runtime-exposure.jsonl"
        if not log.exists():
            if (root / "head.json").exists():
                raise ValueError(
                    "a missing runtime log cannot be silently restored from the prefix"
                )
            with log.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        _verify(root, pin, allow_initial=True, publish=True)
    return pin


def _verify(root, pin, *, allow_initial=False, publish=False):
    log = root / "runtime-exposure.jsonl"
    _file(log)
    data = log.read_bytes()
    if hashlib.sha256(data[: pin["bytes"]]).hexdigest() != pin["source"]["sha256"]:
        raise ValueError("the inherited exposure bytes changed")
    chain = hashchain.read_chain(log)
    if len(chain) < pin["entries"] or hashchain.head(chain[: pin["entries"]]) != pin["head"]:
        raise ValueError("the inherited exposure chain cannot be shortened or resealed")
    head_path = root / "head.json"
    old = None
    if head_path.exists():
        old, _ = _read(root, head_path.name)
        count = old["entries"]
        if (
            old.get("schema") != "top40-v16-exposure-head-v1"
            or old.get("binding") != pin["binding"]
            or count > len(chain)
            or hashchain.head(chain[:count]) != old["head"]
        ):
            raise ValueError(
                "the runtime exposure head rolled back or its committed prefix changed"
            )
    elif not allow_initial or len(chain) != pin["entries"]:
        raise ValueError("the monotonic runtime exposure checkpoint is missing")
    checkpoint = dict(
        schema="top40-v16-exposure-head-v1",
        binding=pin["binding"],
        entries=len(chain),
        head=hashchain.head(chain),
    )
    # An appended valid chain can outlive its head write after a crash; finish that publication.
    if old != checkpoint:
        atomic_json(head_path, checkpoint)
    if publish:
        _write_once(root, "exposure-checkpoint.json", checkpoint)


def record_exposure(root, context, operation_id, actor, purpose, period, source_evidence):
    """Record a runtime exposure event."""
    root = private_root(root, synthetic=context.get("classification") == "synthetic")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    entry = dict(
        schema="top40-v16-exposure-event-v1",
        operation_id=operation_id,
        actor=actor,
        purpose=purpose,
        period=period,
        source_evidence=source_evidence,
        timestamp=datetime.now(UTC).isoformat(),
    )
    log = root / "exposure-events.jsonl"
    with _locked(root):
        if log.exists():
            data = log.read_bytes()
            entries = data.strip().split(b"\n") if data else []
        else:
            entries = []
        entries.append(json.dumps(entry).encode())
        log.write_bytes(b"\n".join(entries) + b"\n")
    return entry