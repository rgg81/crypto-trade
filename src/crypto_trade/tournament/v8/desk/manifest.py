# Forked from src/crypto_trade/tournament/v6/desk/manifest.py @ 0490bfd7 (the constructions are
# ``single`` and ``sleeves`` -- V8 has no netted book and no risk-policy wrapper; a frozen member is
# a directory holding ``strategy.py`` alone, as the broker runs it, beside its frozen book stream;
# the digest also binds every frozen stream, the secret start, the launch Monday, the bridge window
# and the forward store's base generation; drift raises ``DeploymentDriftError``; the desk's error
# classes and their exit codes live here, below every other desk module).
"""One definition of what a deployed paper desk *is* (spec §10; Task 34).

A desk is a construction over frozen members: ``single`` (one strategy, all the capital) or
``sleeves`` (several, each with an equal share of the capital in its own engine state: its own
constraints, its own stops). What it trades is bound by one digest, ``bundle_digest``, over:

- **the members' source bytes**: ``frozen/<lane>/strategy.py``, each alone in its directory, the
  submission shape the broker runs (R-STRATEGY-FROM-SOURCE);
- **their frozen book streams**: ``frozen/<lane>.books.parquet``, the official continuous pass from
  the secret start through the week before launch, which every Monday's replay must reproduce;
- **the weights and the construction**: editing ``1/3`` to ``0.9``, or three sleeves into one,
  changes the record while every file hash still matches (the V5 lesson);
- **the binding**: the secret start ``S`` (R-OFFICIAL-SECRET-START), the launch Monday, the bridge
  window's start and the forward store's base generation.

``assert_bundle`` is the one drift check: the engine calls it before every tick, the healthcheck
when it classifies. A second implementation of "what counts as drift" is how the guarantee stops
holding.

**Errors and exit codes (R-EXIT-CODES).** ``DeskError`` and its subclasses carry ``exit_code``:
2 transient (a later tick can succeed), 3 refusal (a human must look). Every desk error class is
defined here, below every other desk module, so a CLI maps an error to its exit code by class,
never by message.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

SINGLE = "single"
SLEEVES = "sleeves"
CONSTRUCTIONS = (SINGLE, SLEEVES)
FROZEN_DIR = "frozen"
STRATEGY_FILE = "strategy.py"  # broker.STRATEGY_FILE: the one file of a submission directory
STREAM_SUFFIX = ".books.parquet"
DESK_MEMBER = "desk"  # the aggregate rows of the hourly and daily ledgers; never a lane

# Constituents are named ``team-NN:candidate-id`` -- a colon is legal in a release and awkward in a
# filename, so the on-disk lane is a sanitised form and the manifest records the mapping.
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


class DeskError(RuntimeError):
    """A tick or a deploy that did not commit. ``exit_code``: 2 transient, 3 refusal."""

    exit_code = 3


class DeskTransientError(DeskError):
    """Nothing committed; a later tick can succeed (a busy lock, a worker that did not start)."""

    exit_code = 2


class DeskRefusalError(DeskError):
    """Nothing committed, and a human must look."""

    exit_code = 3


class DeploymentDriftError(DeskRefusalError):
    """The desk's files, weights, construction or binding are not the ones it was deployed with."""


class CheckpointError(DeskRefusalError):
    """The checkpoint does not verify, is not the commit chain's, or the ledgers are not the ones
    it binds."""


class DetectorRefusalError(DeskRefusalError):
    """An armed desk's detector is stale or missing, or a bound store's notices log is gone."""


class DeskParityError(DeskRefusalError):
    """A replay reproduced a different number, row or book than the published record holds."""


class PathParityError(DeskParityError):
    """The batch replay of the published books is not the ticked record (to the tolerance)."""


class DecisionParityError(DeskParityError):
    """A replayed ``decide()`` returned a different book than the frozen or published one.
    ``operational`` marks a difference a timeout explains (a replayed or a recorded week that
    timed out): an operational failure, never a parity break on its own."""

    def __init__(self, message: str, *, operational: bool = False) -> None:
        super().__init__(message)
        self.operational = operational


class HistoricalParityError(DeskParityError):
    """The frozen reference (the catch-up bridge) no longer replays from the frozen books."""


def lane_key(constituent: str) -> str:
    """The filename-safe lane id for one constituent."""

    cleaned = _UNSAFE.sub("_", str(constituent)).strip("_")
    if not cleaned or cleaned == DESK_MEMBER:
        raise ValueError(f"constituent {constituent!r} has no filename-safe lane of its own")
    return cleaned


def strategy_path(desk_root: str | Path, lane: str) -> Path:
    """Where a member's frozen source lives: alone in its own directory."""

    return Path(desk_root) / FROZEN_DIR / lane / STRATEGY_FILE


def stream_path(desk_root: str | Path, lane: str) -> Path:
    """Where a member's frozen book stream lives."""

    return Path(desk_root) / FROZEN_DIR / f"{lane}{STREAM_SUFFIX}"


def sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def check_construction(construction: str, members: Sequence[str], weights: Sequence[float]) -> None:
    """``single``: one member at weight 1. ``sleeves``: two or more members, each at exactly
    ``1 / n`` (spec §10: ⅓ each). Raises ``ValueError``."""

    if construction not in CONSTRUCTIONS:
        raise ValueError(f"unknown construction {construction!r}; constructions: {CONSTRUCTIONS}")
    if len(members) != len(weights):
        raise ValueError(f"{len(members)} members but {len(weights)} weights")
    if len(set(members)) != len(members):
        raise ValueError(f"a member is named twice: {list(members)}")
    if construction == SINGLE:
        if len(members) != 1 or float(weights[0]) != 1.0:
            raise ValueError(f"a single desk is one member at weight 1, got {list(weights)}")
        return
    if len(members) < 2:
        raise ValueError("a sleeves desk has at least two members")
    share = 1.0 / len(members)
    if any(float(weight) != share for weight in weights):
        raise ValueError(f"every sleeve holds exactly 1/{len(members)} of the capital: {weights}")


def bundle_digest(
    files: Mapping[str, str],
    weights: Mapping[str, float],
    construction: str,
    binding: Mapping[str, object],
) -> str:
    """One hash over the whole desk: every member's source and frozen-stream hash, its weight,
    the construction and the binding (secret start, launch, bridge start, base generation).

    Weights are rounded to 12 decimals before hashing so that ``1/3`` written by the deploy and
    ``1/3`` read back out of JSON produce the same digest, while any weight a human could plausibly
    intend to change does not."""

    body = {
        "files": {str(k): str(v) for k, v in sorted(files.items())},
        "weights": {str(k): round(float(v), 12) for k, v in sorted(weights.items())},
        "construction": str(construction),
        "binding": {str(k): binding[k] for k in sorted(binding)},
    }
    return sha256(json.dumps(body, sort_keys=True, ensure_ascii=True).encode("utf-8"))


def _file_hashes(desk_root: Path, lanes: Sequence[str]) -> dict[str, str]:
    """``{<lane>/strategy.py: sha, <lane>.books.parquet: sha}`` of the files on disk; a missing
    file or a submission directory holding anything else is drift."""

    hashes: dict[str, str] = {}
    for lane in lanes:
        source = strategy_path(desk_root, lane)
        stream = stream_path(desk_root, lane)
        for path in (source, stream):
            if path.is_symlink() or not path.is_file():
                raise DeploymentDriftError(
                    f"deployment drift: {Path(desk_root).name}/{path.relative_to(desk_root)} is "
                    "missing"
                )
        others = sorted(p.name for p in source.parent.iterdir() if p.name != STRATEGY_FILE)
        if others:
            raise DeploymentDriftError(
                f"deployment drift: {source.parent} holds {others} beside {STRATEGY_FILE}"
            )
        hashes[f"{lane}/{STRATEGY_FILE}"] = sha256(source.read_bytes())
        hashes[f"{lane}{STREAM_SUFFIX}"] = sha256(stream.read_bytes())
    return hashes


def build_bundle(
    desk_root: str | Path,
    lanes: Sequence[str],
    weights: Sequence[float],
    construction: str,
    binding: Mapping[str, object],
) -> dict[str, object]:
    """The ``bundle`` block of a desk whose frozen files are already in place."""

    check_construction(construction, lanes, weights)
    files = _file_hashes(Path(desk_root), lanes)
    return {
        "sha256": bundle_digest(
            files, dict(zip(lanes, weights, strict=True)), construction, binding
        ),
        "files": files,
    }


def assert_bundle(desk_root: str | Path, spec: Mapping[str, object]) -> None:
    """A desk replays the bytes, streams, weights and binding that were frozen, or it does not
    replay: ``DeploymentDriftError`` names what moved."""

    root = Path(desk_root)
    try:
        lanes = [str(lane) for lane in spec["members"]]  # type: ignore[union-attr]
        weights = [float(weight) for weight in spec["weights"]]  # type: ignore[union-attr]
        construction = str(spec["construction"])
        binding = dict(spec["binding"])  # type: ignore[arg-type]
        bundle = dict(spec["bundle"])  # type: ignore[arg-type]
        declared = bundle["sha256"]
        bound = dict(bundle["files"])
    except (KeyError, TypeError, ValueError) as error:
        raise DeploymentDriftError(
            f"{root.name}: the desk manifest is malformed: {error}"
        ) from None
    try:
        check_construction(construction, lanes, weights)
    except ValueError as error:
        raise DeploymentDriftError(f"deployment drift: {root.name}: {error}") from None
    observed = _file_hashes(root, lanes)
    if set(observed) != set(bound):
        raise DeploymentDriftError(
            f"deployment drift: {root.name} binds {sorted(bound)}, the desk holds "
            f"{sorted(observed)}"
        )
    for name, actual in sorted(observed.items()):
        if actual != bound[name]:
            raise DeploymentDriftError(
                f"deployment drift: {root.name}/{FROZEN_DIR}/{name} is {actual[:12]}, the manifest "
                f"binds {str(bound[name])[:12]}"
            )
    recomputed = bundle_digest(
        observed, dict(zip(lanes, weights, strict=True)), construction, binding
    )
    if recomputed != declared:
        raise DeploymentDriftError(
            f"deployment drift: {root.name} bundle digest is {recomputed[:12]}, the manifest binds "
            f"{str(declared)[:12]}; the frozen files match, so the weights, the construction or "
            "the binding (secret start, launch, bridge, base) were edited after deploy"
        )


__all__ = [
    "CONSTRUCTIONS",
    "DESK_MEMBER",
    "FROZEN_DIR",
    "SINGLE",
    "SLEEVES",
    "STRATEGY_FILE",
    "STREAM_SUFFIX",
    "CheckpointError",
    "DecisionParityError",
    "DeploymentDriftError",
    "DeskError",
    "DeskParityError",
    "DeskRefusalError",
    "DeskTransientError",
    "DetectorRefusalError",
    "HistoricalParityError",
    "PathParityError",
    "assert_bundle",
    "build_bundle",
    "bundle_digest",
    "check_construction",
    "lane_key",
    "sha256",
    "strategy_path",
    "stream_path",
]
