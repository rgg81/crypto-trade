"""Synthetic rehearsal generations, derived exclusively from a verified IS mount.

The IS prefix is copied byte for byte in meaning. Future weeks repeat its last week;
they are exercise data and carry no evidence about holdout or forward performance.
No full generation is accepted as input. The snapshot writer owns the output format.
"""

from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8 import calibration, datasets, kit_build, snapshot, store
from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, utc

WEEK = pd.Timedelta(weeks=1)
HOUR = pd.Timedelta(hours=1)
METHOD = "repeat-last-is-week-v1"


def executable_identity(repo: Path = kit_build.REPO_ROOT) -> dict:
    """All executable inputs, independent of checkout path, Git commit and rendered documents."""
    repo = Path(repo)
    paths = [
        repo / "pyproject.toml",
        repo / "uv.lock",
        *sorted((repo / "scripts").glob("top40v8*.py")),
    ]
    if not (repo / "scripts/top40v8_rehearsal.py").is_file():
        raise ValueError("missing executable rehearsal closure")
    for relative in ("src", "tournament/top40-v8/prompts", "tournament/top40-v8/schemas"):
        root = repo / relative
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"missing or linked executable input: {root}")
        for path in sorted(root.rglob("*")):
            if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
                continue
            if path.is_symlink():
                raise ValueError(f"linked executable input: {path}")
            if not path.is_dir():
                paths.append(path)
    files = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"nonregular executable input: {path}")
        files[path.relative_to(repo).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode())
    return {"schema": "top40-v8-rehearsal-code-v1", "sha256": digest.hexdigest(), "files": files}


def _array(opened: store.CausalStore, name: str, extra: int) -> np.ndarray:
    prefix = np.asarray(opened.raw_array(name))
    week = prefix[-168:]
    future = np.tile(week, ((extra + 167) // 168, 1))[:extra]
    return np.concatenate([prefix, future], axis=0)


def _tables(opened: store.CausalStore, end: pd.Timestamp) -> dict:
    extra = int((end - opened.end) // HOUR)
    tables = {name: opened.raw_table(name) for name in store.MOUNT_TABLES}
    for name in ("membership", "funding"):
        column = snapshot.TIME_COLUMN[name]
        frame = tables[name]
        last = frame[(frame[column] >= opened.end - WEEK) & (frame[column] < opened.end)]
        added = [frame]
        for offset in range(1, (extra + 167) // 168 + 1):
            week = last.copy()
            week[column] += offset * WEEK
            added.append(week[week[column] < end])
        # Each repeated week follows every symbol of the one before it: re-sort by the dataset's
        # key (symbol first for funding) or the generation is not canonical, and a mount cut
        # after the IS end refuses it (the live replay's catch-up, 2026-10-13).
        key = list(datasets.SPECS[name].key)
        tables[name] = (
            pd.concat(added, ignore_index=True)
            .sort_values(key, kind="stable")
            .reset_index(drop=True)
        )
    # The IS mount intentionally has no contracts table. No post-cut listing metadata is read.
    spec = datasets.SPECS["contracts"]
    tables["contracts"] = pd.DataFrame(
        {
            name: pd.Series(
                dtype=datasets.TIMESTAMP
                if kind == "ts"
                else datasets.STRING
                if kind == "str"
                else {"f8": "float64", "i8": "int64", "bool": "bool"}[kind]
            )
            for name, kind in spec.columns
        }
    )
    return tables


def generation(
    mount: Path, out: Path, *, end: pd.Timestamp, repo: Path = kit_build.REPO_ROOT
) -> Path:
    """Freeze an exercise generation through ``end``, preserving the calibrated IS prefix."""
    opened = store.CausalStore.open(mount, kind="mount")
    end = utc(end)
    if end <= opened.end or end != end.floor("h") or len(opened.hours) < 168:
        raise ValueError("rehearsal end must be a whole hour after a mount of at least one week")
    extra = int((end - opened.end) // HOUR)
    panel = snapshot._Panel(
        store.instant_us(opened.start),
        store.instant_us(end),
        list(opened.symbols),
        {name: functools.partial(_array, opened, name, extra) for name in store.ARRAYS},
        _tables(opened, end),
    )
    header = {
        "schema": store.SCHEMA,
        "kind": "generation",
        "parent": None,
        "start": store.format_time(opened.start),
        "end": store.format_time(end),
        "cut": None,
        "shape": [len(opened.hours) + extra, len(opened.symbols)],
        "benchmarks": dict(opened.benchmarks),
        "oi_available_lag_minutes": opened.manifest["oi_available_lag_minutes"],
        "policy_sha256": policy_sha256(),
        "libraries": snapshot._libraries(),
        "dropped": {},
        "sources": {
            "rehearsal": {
                "mount_id": opened.id,
                "mount_path": str(Path(mount).resolve()),
                "is_data_digest": calibration.data_digest(opened.manifest),
                "synthetic": True,
                "method": METHOD,
                "executable": executable_identity(repo),
            }
        },
    }
    identity = snapshot._freeze(Path(out), panel, header, prefix="")
    return Path(out) / identity


def provenance_problems(
    generation: Path, mount: Path, *, repo: Path, cli_sha256: str, policy: Policy = POLICY
) -> list[str]:
    """Verify the narrowly scoped IS-only synthetic exercise; never qualify production data.

    The caller must also establish that it is activating the fixed rehearsal journal. This
    verifier requires that journal's isolated checkout and SOURCE receipt, verifies both input
    and output stores, and compares every synthetic value with its deterministic IS derivation.
    It neither writes nor accepts a production build manifest.
    """
    from crypto_trade.tournament.v8 import round as rounds

    try:
        repo = Path(repo).resolve()
        home = rounds.REHEARSAL_JOURNAL.resolve().parent
        if repo != home / "checkout":
            raise ValueError(
                "synthetic provenance is only valid in the isolated rehearsal checkout"
            )
        for path, relative in ((generation, "gen"), (mount, "mounts")):
            if not Path(path).resolve().is_relative_to(repo / "data/top40v8" / relative):
                raise ValueError("synthetic stores must remain inside the isolated rehearsal")
        receipt = home / "SOURCE.json"
        if receipt.is_symlink() or not receipt.is_file():
            raise ValueError("missing regular rehearsal SOURCE receipt")
        evidence = json.loads(receipt.read_text())
        copied = store.CausalStore.open(generation, kind="generation")
        cut = store.CausalStore.open(mount, kind="mount")
        held = copied.manifest["sources"]["rehearsal"]
        original = store.CausalStore.open(Path(held["mount_path"]), kind="mount")
        identity = executable_identity(repo)
        digest = calibration.data_digest(original.manifest)
        if held.get("synthetic") is not True or held.get("method") != METHOD:
            raise ValueError("unknown synthetic rehearsal derivation")
        if (
            original.start != utc(policy.windows.warmup_start)
            or len(original.hours) < 168
            or original.end != utc(policy.windows.holdout_start)
            or copied.end != utc(policy.windows.catchup_start)
            or cut.end != original.end
            or cut.manifest["parent"] != copied.id
            or held.get("mount_id") != original.id
            or evidence.get("mount_id") != original.id
            or held.get("is_data_digest") != digest
            or evidence.get("is_data_digest") != digest
            or calibration.data_digest(cut.manifest) != digest
        ):
            raise ValueError(
                "synthetic rehearsal does not preserve the complete calibrated IS input"
            )
        wanted = policy_sha256(policy)
        if any(
            obj.get("policy_sha256") != wanted
            for obj in (original.manifest, copied.manifest, cut.manifest, evidence)
        ):
            raise ValueError("synthetic rehearsal policy differs from the policy in force")
        if evidence.get("executable") != identity or held.get("executable") != identity:
            raise ValueError("synthetic rehearsal executable closure changed")
        if evidence.get("cli_sha256") != cli_sha256:
            raise ValueError("synthetic rehearsal CLI differs from the pinned runtime")
        if (
            copied.symbols != original.symbols
            or copied.start != original.start
            or copied.benchmarks != original.benchmarks
            or copied.manifest["oi_available_lag_minutes"]
            != original.manifest["oi_available_lag_minutes"]
        ):
            raise ValueError("synthetic rehearsal panel metadata changed")
        prefix = len(original.hours)
        for name in store.ARRAYS:
            before, after = original.raw_array(name), copied.raw_array(name)
            for start in range(0, len(copied.hours), 2016):
                indices = np.arange(start, min(start + 2016, len(copied.hours)))
                source = np.where(
                    indices < prefix, indices, prefix - 168 + (indices - prefix) % 168
                )
                if not np.array_equal(after[indices], before[source], equal_nan=True):
                    raise ValueError(f"synthetic {name} is not the fixed IS repetition")
        for name, expected in _tables(original, copied.end).items():
            if not copied.raw_table(name).equals(expected):
                raise ValueError(f"synthetic {name} is not the fixed IS repetition")
    except (
        store.GenerationError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        return [f"synthetic rehearsal provenance: {error}"]
    return []


def prepare(mount: Path, root: Path, *, repo: Path = kit_build.REPO_ROOT) -> dict[str, Path | str]:
    """The sealed and catch-up exercise generations, and their common verified IS mount."""
    opened = store.CausalStore.open(mount, kind="mount")
    if opened.end != stage_bounds(Stage.IS)[1]:
        raise ValueError("rehearsal input must be the policy's complete IS mount")
    sealed_end = stage_bounds(Stage.HOLDOUT)[1]
    launch = sealed_end + WEEK
    sealed = generation(mount, root / "gen", end=sealed_end, repo=repo)
    catchup = generation(mount, root / "gen", end=launch, repo=repo)
    mount_id = snapshot.build_is_mount(sealed, root / "mounts", cut=opened.end)
    copied = root / "mounts" / f"is-{mount_id}"
    if calibration.data_digest(store.CausalStore.open(copied).manifest) != calibration.data_digest(
        opened.manifest
    ):
        raise ValueError("synthetic generation changed its IS prefix")
    return {"sealed": sealed, "catchup": catchup, "mount": copied, "launch": launch.isoformat()}


__all__ = ["executable_identity", "generation", "prepare", "provenance_problems"]
