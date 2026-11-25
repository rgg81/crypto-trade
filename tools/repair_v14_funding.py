#!/usr/bin/env python3
"""Organizer-only repair: rebuild V14 funding coverage from the running Binance proxy.

The original V14 generation silently dropped funding for every symbol whose history
contained a blank ``markPrice`` (Binance omits it for older rows). ``float("")`` raised,
and the fetch loop's bare ``except Exception: continue`` skipped the whole symbol. Result:
funding existed for only 42 of 80 symbols, started 2023-10-31, and excluded BTCUSDT and
ETHUSDT, so the entire training period carried zero funding cost.

This rebuilds funding.parquet for every universe symbol over the full coverage window and
emits a NEW generation directory with a recomputed manifest identity. It never mutates the
existing generation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROXY = "http://127.0.0.1:8000"
OLD = Path(
    "/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14/"
    "data/top40v14/generations/99b0dacdb24da4c002c7ab73aaf3cf58d6fa1ae6be62b1885527ca85abe79355"
)
BASE = Path("/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14/data/top40v14/generations")


async def funding_for(client, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
    rows: list[dict] = []
    current = start_ms
    while current < end_ms:
        page = None
        for attempt in range(8):
            try:
                response = await client.get(
                    f"{PROXY}/fapi/v1/fundingRate",
                    params=dict(symbol=symbol, startTime=current, endTime=end_ms, limit=1000),
                    timeout=60.0,
                )
            except Exception:
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if response.status_code == 400:
                return rows
            if response.status_code == 429 or response.status_code >= 500:
                await asyncio.sleep(3 * (attempt + 1))
                continue
            response.raise_for_status()
            page = response.json()
            break
        if page is None:
            raise RuntimeError(f"{symbol}: funding fetch failed after retries")
        if not page:
            break
        rows.extend(page)
        current = page[-1]["fundingTime"] + 1
        if len(page) < 1000:
            break
        await asyncio.sleep(0.05)
    return rows


def to_frame(pages: list[dict], symbol: str) -> pd.DataFrame:
    out = []
    for f in pages:
        mark = f.get("markPrice")
        try:
            mark_price = float(mark)
        except (TypeError, ValueError):
            mark_price = float("nan")
        if not np.isfinite(mark_price) or mark_price <= 0:
            mark_price = float("nan")
        out.append(
            dict(
                funding_time=pd.Timestamp(f["fundingTime"], unit="ms", tz="UTC"),
                symbol=symbol,
                rate=float(f["fundingRate"]),
                mark_price=mark_price,
                interval_hours=8.0,
            )
        )
    return pd.DataFrame(
        out,
        columns=["funding_time", "symbol", "rate", "mark_price", "interval_hours"],
    )


async def main() -> int:
    import httpx

    manifest = json.loads((OLD / "manifest.json").read_text())
    symbols = json.loads((OLD / "symbols.json").read_text())
    start = pd.Timestamp(manifest["start"])
    end = pd.Timestamp(manifest["end"])
    start_ms, end_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)

    cache = Path("/home/roberto/.hermes/cache/scratch/funding-parts")
    cache.mkdir(parents=True, exist_ok=True)
    print(f"repairing funding for {len(symbols)} symbols {start} -> {end}", flush=True)

    pending = sorted(symbols)
    # Two passes: the proxy intermittently 503s, so one slow symbol must not lose the run.
    for attempt in (1, 2, 3):
        still: list[str] = []
        async with httpx.AsyncClient(timeout=60.0) as client:
            for index, symbol in enumerate(pending, 1):
                part = cache / f"{symbol}.parquet"
                if part.exists():
                    continue
                try:
                    pages = await funding_for(client, symbol, start_ms, end_ms)
                except RuntimeError:
                    still.append(symbol)
                    print(f"  retry-later {symbol}", flush=True)
                    continue
                frame = to_frame(pages, symbol) if pages else to_frame([], symbol)
                frame.to_parquet(part)
                print(
                    f"  [pass {attempt} {index:02d}/{len(pending)}] {symbol:16s} rows={len(pages):5d}",
                    flush=True,
                )
                await asyncio.sleep(0.05)
        pending = still
        if not pending:
            break
        await asyncio.sleep(5)
    if pending:
        raise RuntimeError(f"funding still missing for {pending}")

    frames = [pd.read_parquet(path) for path in sorted(cache.glob("*.parquet"))]
    frames = [frame for frame in frames if len(frame)]
    funding = pd.concat(frames, ignore_index=True)
    funding = funding.sort_values(["funding_time", "symbol"], kind="stable").reset_index(drop=True)
    print(
        f"total funding rows={len(funding)} symbols={funding.symbol.nunique()} "
        f"range={funding.funding_time.min()} -> {funding.funding_time.max()}",
        flush=True,
    )

    # Copy the generation except the manifest, then replace funding and re-freeze.
    staging = BASE / ".funding-repair"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(OLD, staging, copy_function=shutil.copyfile)
    (staging / "manifest.json").unlink()
    funding.to_parquet(staging / "funding.parquet")

    rebuilt = json.loads(json.dumps(manifest))
    rebuilt["files"] = {}
    for path in sorted(staging.rglob("*")):
        if not path.is_file():
            continue
        relative = str(path.relative_to(staging))
        entry = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if relative.endswith(".npy"):
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        rebuilt["files"][relative] = entry
    rebuilt["sources"] = dict(
        manifest["sources"],
        funding_repair="rebuilt 2026-11-11: blank markPrice coerced to unknown, all universe symbols",
    )
    from crypto_trade.tournament.v9.store import canonical_json, verify_root

    body = canonical_json(rebuilt)
    (staging / "manifest.json").write_bytes(body)
    identity = hashlib.sha256(body).hexdigest()
    final = BASE / identity
    if final.exists():
        shutil.rmtree(final)
    staging.rename(final)
    verify_root(final, expected_id=identity)
    print(f"NEW_GENERATION_ID={identity}", flush=True)
    (Path("/home/roberto/.hermes/cache/scratch/funding_repair_id.txt")).write_text(identity)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
