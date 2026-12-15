"""Versioned sparse V14 fault/lifecycle generations over an immutable independently copied base.

Only changed cells and tables are stored. The retained CausalStore reads the same patched
arrays/tables for causal observations and raw execution; this format has its own explicit loader.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.artifacts import canonical, digest
from crypto_trade.tournament.v9.snapshot import _remove, _seal, validate_table
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore, _Frozen, verify_root

from .paths import private_root
from .runtime import ROOT

SCHEMA = "top40-v56-sparse-stress-generation-v1"


def array_digest(array):
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def _file(path):
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("sparse patches require regular real single-link files")
    return dict(bytes=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _base(path, identity, classification):
    path = Path(path)
    if path.resolve() != path:
        raise ValueError("sparse stress base cannot be a path alias")
    if classification == "actual_executed":
        from crypto_trade.tournament.v9.data_repository import repo_root

        private_root(path)
        if not (path.is_relative_to(ROOT / "data/top40v56") or path.is_relative_to(repo_root())):
            raise ValueError("actual sparse stress requires this edition's data base or shared data repository")
    elif not (
        path.is_relative_to(Path(tempfile.gettempdir()).resolve())
        or path.is_relative_to(ROOT / "tournament/top40-v56/private/canaries")
    ):
        raise ValueError("synthetic sparse stress requires a generated temporary or canary base")
    return CausalStore.open(path, expected_id=identity, kind="generation")


class _SparseFrozen(_Frozen):
    def __init__(self, base, root, value, identity):
        manifest = copy.deepcopy(value["logical_manifest"])
        super().__init__(base.root, manifest, identity)
        self.root = root
        self.base = base
        self.patches = value["arrays"]
        self.changed_tables = value["tables"]

    def array(self, name):
        if name not in self._arrays:
            if name not in self.patches:
                self._arrays[name] = self.base.raw_array(name)
            else:
                patch = self.patches[name]
                target = np.array(self.base.raw_array(name), copy=True)
                with np.load(self.root / patch["file"], allow_pickle=False) as data:
                    index, values = data["index"], data["values"]
                if (
                    index.ndim != 1
                    or index.dtype != np.int64
                    or values.ndim != 1
                    or len(index) != len(values)
                    or values.dtype != target.dtype
                    or (
                        len(index)
                        and (
                            index.min() < 0
                            or index.max() >= target.size
                            or np.any(index[1:] <= index[:-1])
                        )
                    )
                ):
                    raise ValueError("sparse patch indices, values or dtype are invalid")
                target.reshape(-1)[index] = values
                if array_digest(target) != patch["logical_sha256"]:
                    raise ValueError(
                        "sparse reconstructed array differs from its committed logical hash"
                    )
                target.flags.writeable = False
                self._arrays[name] = target
        return self._arrays[name]

    def table(self, name):
        if name not in self._tables:
            if name in self.changed_tables:
                self._tables[name] = validate_table(
                    name, pd.read_parquet(self.root / self.changed_tables[name]["file"])
                )
            else:
                self._tables[name] = self.base.raw_table(name)
        return self._tables[name]


def open_sparse(root, *, expected_id=None):
    root = Path(root).absolute()
    manifest = root / "manifest.json"
    _file(manifest)
    value = json.loads(manifest.read_text())
    identity = digest(value)
    if (
        value.get("schema") != SCHEMA
        or root.name != identity
        or expected_id is not None
        and identity != expected_id
    ):
        raise ValueError("sparse stress identity or schema changed")
    classification = value["classification"]
    private_root(root, synthetic=classification == "synthetic")
    if classification not in ("synthetic", "actual_executed"):
        raise ValueError("sparse stress classification changed")
    if (
        not set(value["arrays"]) <= set(ARRAYS)
        or not set(value["tables"]) <= set(TABLES)
        or value["logical_manifest"]["schema"] != SCHEMA
    ):
        raise ValueError("unknown sparse logical array/table namespace")
    expected = {"manifest.json"}
    for entry in [*value["arrays"].values(), *value["tables"].values()]:
        relative = Path(entry["file"])
        path = root / relative
        if relative.is_absolute() or ".." in relative.parts or path.resolve() != path:
            raise ValueError("sparse patch escaped its committed directory")
        if _file(path) != {key: entry[key] for key in ("bytes", "sha256")}:
            raise ValueError("sparse patch bytes changed")
        expected.add(str(relative))
    actual = {str(path.relative_to(root)) for path in root.rglob("*") if not path.is_dir()}
    if actual != expected or any(path.is_symlink() for path in root.rglob("*")):
        raise ValueError("sparse generation contains unreviewed files or aliases")
    base = _base(value["base"]["path"], value["base"]["identity"], classification)
    store = CausalStore(_SparseFrozen(base, root, value, identity))
    for name in value["arrays"]:
        store.raw_array(name)
    for name in value["tables"]:
        store.raw_table(name)
    return store


def freeze_sparse(
    root, base, arrays, tables, header, *, classification, changed_arrays, changed_tables
):
    root = private_root(root, synthetic=classification == "synthetic")
    verified = _base(base.root, base.id, classification)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix=".building-sparse-", dir=root))
    try:
        array_entries, table_entries = {}, {}
        for name in sorted(changed_arrays):
            old, new = verified.raw_array(name), arrays[name]
            if old.shape != new.shape or old.dtype != new.dtype:
                raise ValueError(
                    "sparse interventions cannot change the grid, symbol order or dtype"
                )
            same = (
                (old == new)
                if new.dtype == np.bool_
                else ((old == new) | (np.isnan(old) & np.isnan(new)))
            )
            index = np.flatnonzero(~same.reshape(-1)).astype(np.int64)
            relative = name.replace("/", "-") + ".npz"
            path = temporary / relative
            np.savez_compressed(path, index=index, values=new.reshape(-1)[index])
            array_entries[name] = dict(
                file=relative, **_file(path), logical_sha256=array_digest(new)
            )
        for name in sorted(changed_tables):
            relative = name + ".parquet"
            path = temporary / relative
            validate_table(name, tables[name]).to_parquet(path, index=False, compression="zstd")
            table_entries[name] = dict(file=relative, **_file(path))
        logical = copy.deepcopy(dict(base.manifest))
        logical.update(header)
        logical["schema"] = SCHEMA
        value = dict(
            schema=SCHEMA,
            classification=classification,
            base=dict(path=str(base.root), identity=base.id),
            logical_manifest=logical,
            arrays=array_entries,
            tables=table_entries,
            producer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        )
        identity = digest(value)
        (temporary / "manifest.json").write_bytes(canonical(value))
        target = root / identity
        if target.exists():
            result = open_sparse(target, expected_id=identity)
        else:
            _seal(temporary)
            os.rename(temporary, target)
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            result = open_sparse(target, expected_id=identity)
        verify_root(base.root, expected_id=base.id)
        return result
    finally:
        if temporary.exists():
            _remove(temporary)


def open_stress_store(root, *, expected_id=None):
    root = Path(root)
    manifest = root / "manifest.json"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise ValueError("a real committed stress manifest is required")
    if json.loads(manifest.read_text()).get("schema") == SCHEMA:
        return open_sparse(root, expected_id=expected_id)
    return CausalStore.open(root, expected_id=expected_id)


def verify_stress_store(root, *, expected_id):
    store = open_stress_store(root, expected_id=expected_id)
    return dict(id=store.id, schema=store.manifest["schema"], logical_generation_verified=True)
