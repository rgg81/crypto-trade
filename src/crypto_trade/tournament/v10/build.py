"""Normalize audited exposed-history archives, one resumable symbol at a time.

These are organizer research inputs. Lifecycle reconciliation, funding completeness and
membership must still precede an executable generation.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.metadata
import json
import os
import stat
import tempfile
from collections import defaultdict
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    read_funding_zip,
)
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.bars import _read_archive
from crypto_trade.tournament.v9.datasets import validate_frame

from .acquire import ResearchScope
from .paths import private_root
from .policy import require_runtime
from .release import artifact

KINDS = ("klines_1h_monthly", "mark_1h_monthly", "funding_monthly")
NAMES = ("bars_1h", "mark_1h", "funding_archived")


def file_entry(path):
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _inputs(scope, raw, audit_path, synthetic):
    audit_path = private_root(audit_path, synthetic=synthetic)
    audit_entry = file_entry(audit_path)
    audit = json.loads(artifact(audit_entry, synthetic=synthetic).read_text())
    if (
        audit.get("schema") != "top40-v10-raw-archive-audit-v1"
        or audit.get("scope") != scope.identity
        or audit.get("purpose") != "exposed_history_research"
        or set(audit["kinds"]) != set(KINDS)
    ):
        raise ValueError("a complete audit for this exposed-history scope is required")
    grouped = defaultdict(lambda: defaultdict(list))
    first, last = scope.periods()
    store = ArchiveStore(raw / "archives")
    for kind in KINDS:
        record = audit["kinds"][kind]
        if Path(record["index"]["path"]) != store.index_path(kind):
            raise ValueError("audit index belongs to another archive root")
        artifact(record["index"], synthetic=synthetic)
        inputs = json.loads(artifact(record["audited_inputs"], synthetic=synthetic).read_text())
        if len(inputs) != record["summary"]["ok"]:
            raise ValueError("audit input count changed")
        for text, hashes in sorted(inputs.items()):
            key = ArchiveKey(*text.split("/"))
            if key.kind != kind or not first <= key.period <= last:
                raise ValueError("archive crosses the authorized research boundary")
            grouped[key.symbol][kind].append((key, hashes))
    producer = {
        str(path.relative_to(Path(__file__).parents[1])): file_entry(path)["sha256"]
        for path in (
            Path(__file__),
            Path(__file__).parents[1] / "v9/acquire/archives.py",
            Path(__file__).parents[1] / "v9/bars.py",
            Path(__file__).parents[1] / "v9/datasets.py",
        )
    }
    binding = dict(scope=scope.identity, audit=audit_entry, producer=producer)
    binding["libraries"] = {
        name: importlib.metadata.version(name) for name in ("numpy", "pandas", "pyarrow")
    }
    return store, grouped, binding


def _read(store, kind, held, *, synthetic):
    frames = []
    for key, hashes in held:
        path = artifact(dict(path=str(store.path(key)), sha256=hashes["zip"]), synthetic=synthetic)
        artifact(
            dict(path=str(store.checksum_path(key)), sha256=hashes["checksum"]),
            synthetic=synthetic,
        )
        if kind == "funding_monthly":
            frame = read_funding_zip(path, key.symbol, source="monthly")
            stamps = frame["funding_time"]
            first = pd.Timestamp(key.period + "-01", tz="UTC")
            if not ((stamps >= first) & (stamps < first + pd.offsets.MonthBegin())).all():
                raise ValueError("funding event outside its archive month")
        else:
            frame = _read_archive(store, key, "monthly")
        frames.append(frame)
    if not frames:
        return None
    frame = pd.concat(frames, ignore_index=True)
    validate_frame("funding" if kind == "funding_monthly" else "bars_1h", frame)
    return frame[["open_time", "symbol", "open"]] if kind == "mark_1h_monthly" else frame


def _symbol(store, symbol, grouped, root, identity, *, synthetic):
    target = private_root(root / symbol, synthetic=synthetic)
    report_path = private_root(target / "report.json", synthetic=synthetic)
    if target.exists():
        entry = file_entry(report_path)
        report = json.loads(artifact(entry, synthetic=synthetic).read_text())
        if report["build"] != identity or report["symbol"] != symbol:
            raise ValueError("cached research symbol binding changed")
        expected = {name for kind, name in zip(KINDS, NAMES, strict=True) if grouped.get(kind)}
        if set(report["files"]) != expected:
            raise ValueError("cached research symbol inventory changed")
        for name, entry in report["files"].items():
            artifact(dict(path=str(target / (name + ".parquet")), **entry), synthetic=synthetic)
        return report
    with tempfile.TemporaryDirectory(prefix="." + symbol + "-", dir=root) as temporary:
        directory = Path(temporary)
        report = dict(build=identity, symbol=symbol, files={}, rows={}, coverage={})
        for kind, name in zip(KINDS, NAMES, strict=True):
            frame = _read(store, kind, grouped.get(kind, []), synthetic=synthetic)
            report["rows"][name] = 0 if frame is None else len(frame)
            if frame is None:
                continue
            column = "funding_time" if kind == "funding_monthly" else "open_time"
            stamps = frame[column]
            report["coverage"][name] = dict(
                first=None if frame.empty else stamps.iloc[0].isoformat(),
                last=None if frame.empty else stamps.iloc[-1].isoformat(),
            )
            if kind != "funding_monthly":
                holes = (stamps.diff() / pd.Timedelta(hours=1) - 1).clip(lower=0)
                report["coverage"][name]["interior_missing_hours"] = int(holes.sum())
            path = directory / (name + ".parquet")
            frame.to_parquet(path, compression="zstd", index=False)
            report["files"][name] = dict(sha256=file_entry(path)["sha256"])
        atomic_json(directory / "report.json", report)
        directory.rename(target)
    return report


def build(scope, raw, audit_path, out, *, synthetic=False):
    raw = private_root(raw, synthetic=synthetic)
    out = private_root(out, synthetic=synthetic)
    if out.is_relative_to(raw) or raw.is_relative_to(out):
        raise ValueError("research outputs must be separate from raw archives")
    store, grouped, binding = _inputs(scope, raw, audit_path, synthetic)
    identity = digest(binding)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = private_root(out / ".lock", synthetic=synthetic)
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a+b") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("research build lock must be a regular file without aliases")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = private_root(out / "build.json", synthetic=synthetic)
        if manifest.exists():
            if json.loads(manifest.read_text())["identity"] != identity:
                raise ValueError("research output belongs to another build")
        elif any(path.name != ".lock" for path in out.iterdir()):
            raise ValueError("research output must start empty")
        atomic_json(
            manifest,
            dict(
                schema="top40-v10-research-tables-v1",
                identity=identity,
                binding=binding,
                ready=False,
                executable_generation=False,
                funding_intervals="archive-reported; lifecycle reconciliation pending",
            ),
        )
        root = private_root(out / "symbols", synthetic=synthetic)
        root.mkdir(exist_ok=True, mode=0o700)
        totals = dict.fromkeys(NAMES, 0)
        missing = dict(bars_1h=0, mark_1h=0)
        for number, (symbol, held) in enumerate(sorted(grouped.items()), 1):
            report = _symbol(store, symbol, held, root, identity, synthetic=synthetic)
            for name in NAMES:
                totals[name] += report["rows"][name]
            for name in missing:
                missing[name] += report["coverage"].get(name, {}).get("interior_missing_hours", 0)
            if number % 25 == 0 or number == len(grouped):
                print(json.dumps(dict(symbols=number, total=len(grouped), rows=totals)), flush=True)
        result = dict(
            build=identity,
            symbols=len(grouped),
            rows=totals,
            interior_missing_hours=missing,
            ready=False,
            executable_generation=False,
        )
        atomic_json(out / "report.json", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, type=Path)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--audit", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    require_runtime()
    scope = ResearchScope(**json.loads(args.scope.read_text()))
    print(json.dumps(build(scope, args.raw, args.audit, args.out), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
