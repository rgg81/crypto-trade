"""V13 runtime exposure continues the exact inherited chain without changing the frozen input."""

from __future__ import annotations

import hashlib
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
        != (ROOT / "tournament/top40-v13/private/inherited-v12/exposure.jsonl").read_bytes()
    ):
        raise ValueError(
            "actual V13 runtime must retain the complete byte-identical inherited exposure prefix"
        )
    inherited = hashchain.read_chain(source)
    pin = dict(
        schema="top40-v13-exposure-prefix-v1",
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
            old.get("schema") != "top40-v13-exposure-head-v1"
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
        schema="top40-v13-exposure-head-v1",
        binding=pin["binding"],
        entries=len(chain),
        head=hashchain.head(chain),
    )
    # An appended valid chain can outlive its head write after a crash; finish that publication.
    if old != checkpoint:
        if not publish:
            raise ValueError("the valid exposure append needs canonical checkpoint publication")
        atomic_json(head_path, checkpoint)
    return chain


def verify(root, *, prefix, binding, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    with _locked(root):
        pin, _ = _read(root, "prefix.json")
        if pin["source"] != prefix or pin["binding"] != binding:
            raise ValueError("runtime exposure differs from the frozen V13 prefix or execution")
        chain = _verify(root, pin)
    return dict(
        entries=len(chain),
        head=hashchain.head(chain),
        inherited_entries=pin["entries"],
        cross_edition_independence=False,
    )


def record(
    root, *, prefix, binding, operation_id, actor, purpose, period, source_evidence, synthetic=False
):
    if purpose not in (
        "training_access",
        "development_feedback",
        "reserved_opening",
        "forward_observation",
    ):
        raise ValueError("an explicit V13 exposure purpose is required")
    if any(
        type(value) is not str or not value.strip() or len(value) > 4096
        for value in (operation_id, actor, source_evidence)
    ):
        raise ValueError("bounded operation, actor and original source evidence are required")
    _period(period)
    root = private_root(root, synthetic=synthetic)
    payload = dict(
        schema="top40-v13-runtime-exposure-v1",
        edition="top40-v13",
        operation_id=operation_id,
        actor=actor,
        purpose=purpose,
        period=period,
        timezone="UTC",
        end_exclusive=True,
        source_evidence=source_evidence,
        binding=binding,
        evidence_class=(
            "synthetic_qualification"
            if synthetic
            else "forward_paper"
            if purpose == "forward_observation"
            else "consumed_retrospective_history"
        ),
        actual_market_exposure=not synthetic,
        historical_independence_restored=False,
    )
    with _locked(root):
        pin, _ = _read(root, "prefix.json")
        if pin["source"] != prefix or pin["binding"] != binding:
            raise ValueError("runtime exposure must keep the original release and history binding")
        chain = _verify(root, pin, publish=True)
        matches = [entry for entry in chain if entry.get("operation_id") == operation_id]
        if matches:
            if len(matches) != 1 or any(
                matches[0].get(key) != value for key, value in payload.items()
            ):
                raise ValueError(
                    "an exposure operation identity cannot change its actor or consumed scope"
                )
            return matches[0]
        payload["observed_at"] = datetime.now(UTC).isoformat()
        previous = next(
            (
                entry
                for entry in reversed(chain)
                if entry.get("schema") == "top40-v13-runtime-exposure-v1"
            ),
            None,
        )
        if previous is not None and payload["observed_at"] < previous["observed_at"]:
            raise ValueError("runtime exposure cannot reset its observed UTC clock")
        chain = hashchain.append(root / "runtime-exposure.jsonl", [payload], chain=chain)
        _verify(root, pin, publish=True)
        return chain[-1]
