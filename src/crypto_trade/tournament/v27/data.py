"""Verified public-market import and qualification of the feeds V14 actually consumes.

Only the fixed public generation file allowlist crosses the edition boundary. Runtime uses
independent V14 files and a new manifest; original identities remain private provenance.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.simulation import load_market
from crypto_trade.tournament.v9.snapshot import _fsync, _seal
from crypto_trade.tournament.v9.store import (
    ARRAYS,
    CausalStore,
    canonical_json,
    read_manifest,
    sha256_file,
    verify_root,
)
from crypto_trade.tournament.v9.universe import (
    build_membership,
    exclusions_for,
    exclusions_known_at,
    incremental_equals_full,
)
from crypto_trade.tournament.v9.unobserved import (
    MARKER_KEY,
    intervals_from_manifest,
    pool_dependencies,
)

from .design import interval, validate_design
from .evidence import _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .runtime import ROOT, require_runtime


def _public_source(path, *, synthetic):
    path = Path(path).absolute()
    if path != path.resolve() or path.name != "manifest.json":
        raise ValueError("public import requires a real canonical generation manifest")
    allowed = (
        Path(tempfile.gettempdir()).resolve()
        if synthetic
        else ROOT.parent / "quant-portfolio-blind-top40-v12/data/top40v12/generations"
    )
    if not path.is_relative_to(allowed) or any(
        part in ("private", "state", "archive") for part in path.parts
    ):
        raise ValueError(
            "only the explicitly retained public-market generation is an import source"
        )
    manifest, identity = read_manifest(path.parent)
    if manifest["kind"] != "generation" or path.parent.name != identity:
        raise ValueError("a complete content-addressed public generation is required")
    return path, manifest, identity


def inventory_public_generation(path, *, synthetic=False):
    """Read manifest metadata only; neither returns nor feed arrays are opened."""
    path, manifest, identity = _public_source(path, synthetic=synthetic)
    return dict(
        schema="top40-v27-public-market-inventory-v1",
        source_manifest=str(path),
        source_identity=identity,
        coverage=dict(start=manifest["start"], end=manifest["end"]),
        hours=manifest["shape"][0],
        symbols=manifest["shape"][1],
        declared_bytes=sum(entry["bytes"] for entry in manifest["files"].values()),
        metadata_only=True,
        integrity_verified=False,
        runtime_authority=False,
    )


def import_public_generation(path, destination, *, design, synthetic=False):
    """Resolve the named generation from the shared repository by id; never copy between editions.

    Actual imports read by reference from the one shared root, so a second edition on the same
    generation adds zero bytes of market data. Synthetic canaries retain an edition-root copy.
    """
    require_runtime()
    design = validate_design(design)
    if not synthetic:
        from crypto_trade.tournament.v9 import data_repository as repo

        generation_id = design["data"]["identity"]
        if not generation_id:
            raise ValueError("the design must name a generation by id for the shared repository")
        if path is not None and Path(path).name == "manifest.json":
            repo.register_generation(Path(path).parent)
        resolved = repo.resolve_generation(generation_id)
        store = CausalStore.open(resolved)
        load_market(
            store, store.start + pd.Timedelta(hours=24), store.end, list(store.symbols), prefix_hours=24
        )
        return store.root
    path, manifest, source_id = _public_source(path, synthetic=synthetic)
    destination = private_root(Path(destination) / "anchor", synthetic=synthetic).parent
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Check if generation already exists and matches
    header = dict(manifest)
    header["kind"] = "generation"
    header["source_manifest"] = str(path)
    header["source_identity"] = source_id
    header["imported_at"] = datetime.now(UTC).isoformat()
    header["import_classification"] = "retrospective_screening"
    new_manifest = dict(header)
    new_manifest["files"] = manifest["files"]
    new_manifest["libraries"] = manifest["libraries"]
    new_manifest["policy_sha256"] = policy_sha256(engine_policy(design))
    for key in ("imported_at", "import_classification", "source_manifest", "source_identity"):
        new_manifest.pop(key, None)
    import hashlib
    manifest_bytes = json.dumps(new_manifest, sort_keys=True, separators=(",", ":")).encode()
    new_manifest_id = hashlib.sha256(manifest_bytes).hexdigest()
    dst_root = destination / new_manifest_id
    if dst_root.exists():
        # Generation already exists, just open it
        try:
            store = CausalStore.open(dst_root)
            return store.root
        except Exception:
            pass  # Fall through to re-import if opening fails
    # Deep copy and verify each array/table
    src_root = path.parent
    dst_root.mkdir(parents=True, mode=0o700)
    for name, entry in manifest["files"].items():
        src_file = src_root / name
        dst_file = dst_root / name
        if not src_file.exists():
            raise ValueError(f"declared manifest file missing: {name}")
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        if sha256_file(dst_file) != entry["sha256"]:
            raise ValueError(f"imported file {name} differs from manifest")
    # Write manifest
    (dst_root / "manifest.json").write_bytes(manifest_bytes)
    _seal(dst_root)
    store = CausalStore.open(dst_root)
    load_market(
        store,
        store.start + pd.Timedelta(hours=24),
        store.end,
        list(store.symbols),
        prefix_hours=24,
    )
    return store.root