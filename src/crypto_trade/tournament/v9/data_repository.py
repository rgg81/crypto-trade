"""One shared market-data repository, outside every worktree, read by id across editions.

Every edition keeping its own copy of the market store is the cost that grows silently: a twelve-team
edition's store measured 38 GB, 36 GB of it recomputed stress cache, and hardlinking a previous
edition's store is a *name*, not a repository — nothing records which edition owns which blocks, and a
prune in one tree silently changes what another release sees.

Here a generation is written once, sealed, and read by reference. ``design.json`` names a generation by
id; the release resolves the path through this module. No edition receives a filesystem path to copy,
so no edition can own a second copy. A second edition on the same generation adds zero bytes of market
data — its on-disk footprint is its state tree alone.

Layout (root defaults to ``~/crypto-trade-data``, override with ``CRYPTO_DATA_ROOT``)::

    <root>/generations/<sha256>/   immutable, written once, 0555, verified on open
    <root>/index.json              id -> bytes, file count, written-at, source, defect
    <root>/live.json               the one live store every paper desk reads
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.snapshot import _seal
from crypto_trade.tournament.v9.store import CausalStore, verify_root


def repo_root() -> Path:
    return Path(os.environ.get("CRYPTO_DATA_ROOT", str(Path.home() / "crypto-trade-data")))


def generations_root() -> Path:
    return repo_root() / "generations"


def index_path() -> Path:
    return repo_root() / "index.json"


def load_index() -> dict:
    path = index_path()
    return json.loads(path.read_text()) if path.is_file() else {}


def _save_index(index: dict) -> None:
    repo_root().mkdir(parents=True, exist_ok=True)
    temporary = index_path().with_name(".index.json.incoming")
    temporary.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, index_path())


def register_generation(source: Path) -> dict:
    """Write a generation into the repository once; if it already exists, verify and reuse it.

    The source is deep-verified before it is copied, and the copy is re-verified after, so the
    repository only ever holds bytes whose hash matches the id. Returns ``{id, path, reused}``.
    """

    source = Path(source)
    store = CausalStore.open(source, verify=True, kind="generation")
    generation_id = store.id
    destination = generations_root() / generation_id
    reused = destination.exists()
    if reused:
        verify_root(destination, expected_id=generation_id)
    else:
        generations_root().mkdir(parents=True, exist_ok=True)
        temporary = generations_root() / f".incoming-{generation_id[:12]}"
        if temporary.exists():
            shutil.rmtree(temporary)
        shutil.copytree(source, temporary)
        for path in temporary.rglob("*"):
            path.chmod(0o644 if path.is_file() else 0o755)
        temporary.chmod(0o755)
        _seal(temporary)
        verify_root(temporary, expected_id=generation_id)
        os.rename(temporary, destination)
    manifest = store.manifest
    index = load_index()
    entry = index.get(generation_id, {})
    entry.update(
        id=generation_id,
        bytes=sum(item["bytes"] for item in manifest["files"].values()),
        files=len(manifest["files"]),
        shape=list(manifest["shape"]),
        start=manifest["start"],
        end=manifest["end"],
        written_at=entry.get("written_at", datetime.now(UTC).isoformat()),
        source=str(source),
    )
    index[generation_id] = entry
    _save_index(index)
    return dict(id=generation_id, path=str(destination), reused=reused)


def mark_defective(generation_id: str, reason: str) -> None:
    """Refuse a generation from now on, with ``reason``; its files stay for whoever reads them."""

    index = load_index()
    index[generation_id]["defect"] = reason
    _save_index(index)


def resolve_generation(generation_id: str) -> Path:
    """Resolve a generation by id, refusing one marked defective or whose hash does not match."""

    destination = generations_root() / generation_id
    if not destination.exists():
        raise ValueError(f"generation {generation_id} is not in the shared repository")
    defect = load_index().get(generation_id, {}).get("defect")
    if defect:
        raise ValueError(f"generation {generation_id} must not be used: {defect}")
    verify_root(destination, expected_id=generation_id)
    return destination


def verify(generation_id: str) -> dict:
    return verify_root(resolve_generation(generation_id), expected_id=generation_id)


def set_live_store(root: Path) -> None:
    """Name the one live store: a forward store its own hourly writer keeps current."""

    root = Path(root).resolve()
    CausalStore.open(root, verify=False, kind="forward")
    temporary = repo_root() / ".live.json.incoming"
    temporary.write_text(json.dumps({"root": str(root)}, indent=2) + "\n")
    os.replace(temporary, repo_root() / "live.json")


def live_store(needed_end: pd.Timestamp) -> CausalStore:
    """The live store, opened read-only, refused unless it holds every hour before ``needed_end``.

    Its universe is point in time and its writer is the only one: a desk never extends it."""

    root = Path(json.loads((repo_root() / "live.json").read_text())["root"])
    store = CausalStore.open(root, verify="appendlog")
    if store.end < needed_end:
        raise ValueError(f"live store ends {store.end}, before {needed_end}: do not trade on it")
    return store


def gc(keep: list) -> dict:
    """Delete only generations no design references; print the ids used and the bytes reclaimed."""

    keep_ids = set(keep)
    index = load_index()
    removed, reclaimed = [], 0
    for generation_id in list(index):
        if generation_id in keep_ids:
            continue
        destination = generations_root() / generation_id
        if destination.exists():
            for path in destination.rglob("*"):
                path.chmod(0o644 if path.is_file() else 0o755)
            destination.chmod(0o755)
            shutil.rmtree(destination)
        reclaimed += index[generation_id].get("bytes", 0)
        removed.append(generation_id)
        del index[generation_id]
    _save_index(index)
    return dict(kept=sorted(keep_ids), removed=removed, bytes_reclaimed=reclaimed)