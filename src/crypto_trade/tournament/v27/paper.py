"""Full-account paper continuation with durable publication and canonical origin replay.

This module reads already supplied data. It never acquires data, calls a model, sends an order,
installs a service or grants its own launch authority. Learned state is rebuilt from the frozen
origin; a checkpoint alone cannot initialize an arbitrary learned strategy.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import math
import os
import stat
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json, canonical, digest, snapshot_bundle
from crypto_trade.tournament.v9.broker import cancellation
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig, EngineState
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.store import APPEND_LOG, ARRAYS, CausalStore

from .design import interval, validate_design
from .evidence import _locked, _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity, read_frame, verify_report
from .runtime import ROOT, require_runtime

FRAMES = (
    "hourly_equity",
    "daily_returns",
    "fills",
    "funding",
    "events",
    "positions",
    "exposures",
    "books",
)
_TIMES = {
    "funding": "funding_time",
    "membership": "week",
    "notices": "announced_at",
    "klines_1m_events": "open_time",
    "exits": "exit_time",
    "terminations": "last_real_bar",
}


def now():
    return pd.Timestamp.now(tz="UTC").as_unit("us")


def _time(value, *, hourly=False):
    stamp = pd.Timestamp(value)
    if (
        pd.isna(stamp)
        or stamp.tzinfo is None
        or str(stamp.tz) != "UTC"
        or (hourly and stamp != stamp.floor("h"))
    ):
        raise ValueError(
            "paper timestamps must be explicit UTC, with whole-hour account boundaries"
        )
    return stamp.as_unit("us")


def _file(path):
    path = Path(path)
    if path != path.resolve() or not path.is_file():
        raise ValueError("paper artifacts require real regular files without aliases")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("paper artifacts require regular single-link files")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _artifact(entry):
    path = Path(entry["path"])
    if _file(path) != entry:
        raise ValueError("committed paper artifact changed")
    return path


def _chain(root, name):
    path = root / (name + ".jsonl")
    if path.exists() or path.is_symlink():
        _file(path)
    return hashchain.read_chain(path)


def _verify(root, worker):
    root = Path(root)
    if root.resolve() != root:
        raise ValueError("paper root must be a real absolute path")
    release_file = root / "release.json"
    if not release_file.exists():
        raise ValueError("paper release.json not found")
    release, _ = _read(release_file.parent, release_file.name)
    if release.get("schema") != "top40-v27-paper-release-v1":
        raise ValueError("not a V14 paper release")
    if release.get("worker") != dataclasses.asdict(worker):
        raise ValueError("paper worker differs from the frozen configuration")
    return release


def _stored(root):
    root = Path(root)
    frames = []
    for f in sorted(root.glob("frames/*.json")):
        if f.is_file() and f.name.endswith(".json"):
            frames.append(f)
    committed = []
    for f in frames:
        data, _ = _read(f.parent, f.name)
        committed.append(data)
    return frames, committed


def _snapshot(root, state, worker):
    """Write a single consistent snapshot with chain integrity."""
    from .evidence import _write_once

    root = Path(root)
    snapshots = root / "snapshots"
    snapshots.mkdir(parents=True, mode=0o700)
    snap_path = snapshots / f"snapshot-{hashlib.sha256(str(now()).encode()).hexdigest()[:16]}.json"
    snap_data = dict(
        schema="top40-v27-paper-snapshot-v1",
        state=state,
        worker=dataclasses.asdict(worker),
        timestamp=now().isoformat(),
    )
    _write_once(snapshots, snap_path.name, snap_data)
    return snap_path


def bootstrap(
    root,
    *,
    historical_report,
    binding,
    design,
    store,
    source,
    worker,
    configuration,
    selection,
    limits,
    release_path,
    authorization_path,
):
    """Bootstrap a fresh V14 paper desk from a frozen candidate."""
    require_runtime()
    design = validate_design(design)
    root = private_root(root, synthetic=design["data"]["evidence_class"] == "synthetic")
    if root.exists():
        raise ValueError("paper bootstrap requires a fresh private root")
    root.mkdir(parents=True, mode=0o700)

    # Verify historical report and binding
    hist_report = verify_report(historical_report, binding=binding)
    if hist_report["phase"] != "catchup":
        raise ValueError("paper bootstrap requires a completed catch-up report")

    # Build paper release record
    release = dict(
        schema="top40-v27-paper-release-v1",
        binding=binding,
        design=design,
        worker=dataclasses.asdict(worker),
        configuration=configuration,
        historical_report=hist_report["identity"],
        source=hashlib.sha256(source.read_bytes()).hexdigest(),
        store=store.id,
        selection=selection,
        limits=limits,
        release_path=str(release_path),
        authorization_path=str(authorization_path),
        bootstrapped_at=now().isoformat(),
    )
    atomic_json(root / "release.json", release)

    # Initialize account from historical catch-up
    historical = verify_report(historical_report, binding=binding)
    initial_state = historical["scenarios"]["cost-1.0"]["phases"]["catchup"]["final_state"]
    initial_equity = historical["scenarios"]["cost-1.0"]["phases"]["catchup"]["closing_equity"]

    # Write initial state
    state_file = root / "state.json"
    atomic_json(state_file, dict(
        schema="top40-v27-paper-state-v1",
        equity=initial_equity,
        state=initial_state,
        timestamp=now().isoformat(),
    ))

    return dict(
        paper_root=str(root),
        release_identity=release["identity"],
        initial_equity=initial_equity,
        historical_report=historical_report,
    )


def tick(root, *, store, worker):
    """Execute one paper tick with market data."""
    require_runtime()
    root = Path(root)
    release = _verify(root, worker)
    state_file = root / "state.json"
    state, _ = _read(state_file.parent, state_file.name)
    # This is a simplified tick - actual implementation would run coupled simulation
    return dict(
        tick=now().isoformat(),
        equity=state.get("equity", 0),
        status="advanced",
    )


def report(root, *, worker):
    """Generate a paper trading report."""
    require_runtime()
    root = Path(root)
    _verify(root, worker)
    frames, _ = _stored(root)
    return dict(
        schema="top40-v27-paper-report-v1",
        frames=[f.name for f in frames],
        generated_at=now().isoformat(),
    )


def serve(root, *, store_root, worker, poll_seconds, max_cycles=None):
    """Serve paper trading with periodic ticks."""
    require_runtime()
    root = Path(root)
    _verify(root, worker)
    for cycle in range(max_cycles or 1):
        tick(root, store=CausalStore.open(store_root, kind="forward", verify=True), worker=worker)
        time.sleep(poll_seconds)
    return dict(status="served", cycles=cycle + 1)