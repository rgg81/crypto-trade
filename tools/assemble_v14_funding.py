#!/usr/bin/env python3
"""Assemble the repaired funding generation from cached per-symbol parts.

Split out from the fetch so a permissions or hashing failure never forces an 80-symbol
re-download. The generation directory is read-only by design, so staging is chmod'ed
writable before the manifest is written and then frozen again.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
from pathlib import Path

import numpy as np
import pandas as pd

OLD = Path(
    "/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14/"
    "data/top40v14/generations/99b0dacdb24da4c002c7ab73aaf3cf58d6fa1ae6be62b1885527ca85abe79355"
)
BASE = Path("/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14/data/top40v14/generations")
CACHE = Path("/home/roberto/.hermes/cache/scratch/funding-parts")


def thaw(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        try:
            mode = path.stat().st_mode
            path.chmod(mode | stat.S_IWUSR | (stat.S_IXUSR if path.is_dir() else 0))
        except OSError:
            pass


def freeze(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        try:
            path.chmod(0o555 if path.is_dir() else 0o444)
        except OSError:
            pass
    root.chmod(0o555)


def main() -> int:
    from crypto_trade.tournament.v9.store import canonical_json, verify_root

    manifest = json.loads((OLD / "manifest.json").read_text())
    symbols = json.loads((OLD / "symbols.json").read_text())
    parts = sorted(CACHE.glob("*.parquet"))
    have = {path.stem for path in parts}
    missing = sorted(set(symbols) - have)
    if missing:
        raise SystemExit(f"cached parts are incomplete: {missing}")

    frames = [pd.read_parquet(path) for path in parts]
    funding = pd.concat([frame for frame in frames if len(frame)], ignore_index=True)
    # The frozen funding table carries two derived columns the raw fetch does not:
    # ``hour`` (the funding instant floored to the hour grid) and ``source``.
    funding["funding_time"] = pd.to_datetime(funding["funding_time"], utc=True).astype(
        "datetime64[us, UTC]"
    )
    funding["hour"] = funding["funding_time"].dt.floor("h").astype("datetime64[us, UTC]")
    funding["symbol"] = funding["symbol"].astype("str")
    funding["source"] = "binance"
    funding = funding[
        ["funding_time", "hour", "symbol", "rate", "mark_price", "interval_hours", "source"]
    ]
    funding = funding.sort_values(["symbol", "funding_time"], kind="stable").reset_index(drop=True)
    print(
        f"funding rows={len(funding)} symbols={funding.symbol.nunique()} "
        f"range={funding.funding_time.min()} -> {funding.funding_time.max()} "
        f"blank_marks={int(funding.mark_price.isna().sum())}",
        flush=True,
    )

    staging = BASE / ".funding-repair"
    if staging.exists():
        thaw(staging)
        shutil.rmtree(staging)
    shutil.copytree(OLD, staging, copy_function=shutil.copyfile)
    thaw(staging)
    (staging / "manifest.json").unlink()
    (staging / "funding.parquet").unlink(missing_ok=True)
    funding.to_parquet(staging / "funding.parquet")

    rebuilt = json.loads(json.dumps(manifest))
    rebuilt["files"] = {}
    for path in sorted(staging.rglob("*")):
        if not path.is_file():
            continue
        relative = str(path.relative_to(staging))
        entry = {
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        if relative.endswith(".npy"):
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        rebuilt["files"][relative] = entry
    rebuilt["sources"] = dict(
        manifest["sources"],
        funding_repair=(
            "rebuilt 2026-11-11: blank markPrice coerced to unknown (engine falls back to the "
            "hour price); all 80 universe symbols over full coverage"
        ),
    )
    body = canonical_json(rebuilt)
    (staging / "manifest.json").write_bytes(body)
    identity = hashlib.sha256(body).hexdigest()
    final = BASE / identity
    if final.exists():
        thaw(final)
        shutil.rmtree(final)
    staging.rename(final)
    freeze(final)
    verify_root(final, expected_id=identity)
    Path("/home/roberto/.hermes/cache/scratch/funding_repair_id.txt").write_text(identity)
    print(f"NEW_GENERATION_ID={identity}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
