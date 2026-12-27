"""Build V66's stores once and write their ids to tournament/top40-v66/data.json.

    taskset -c 19 uv run python tools/v66_build_data.py visible hidden   # futures, by coin
    taskset -c 19 uv run python tools/v66_build_data.py era              # spot, needs the archive

Prints list sizes and volumes, never a price or a return.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v66 import data

ROOT = Path(__file__).resolve().parents[1]
FOUND = ROOT / "tournament/top40-v66/data.json"
LIVE = Path.home() / (
    "crypto-trade/.worktrees/quant-portfolio-blind-top40-v18/state/top40v18/releases/"
    "65660a243bcff2a81fc5906d5a47d42eb0bc652ad4f9b6bd6ee265b337d9e76e/paper/team-06/market/forward"
)
ARCHIVE = Path.home() / "crypto-trade-data/spot-2017-2020"
FUTURES = pd.Timestamp("2020-07-06", tz="UTC"), pd.Timestamp("2026-12-21", tz="UTC")
SPOT = pd.Timestamp("2017-09-01", tz="UTC"), pd.Timestamp("2020-06-29", tz="UTC")


def describe(name: str, identity: str) -> None:
    store = CausalStore.open(repo.generations_root() / identity, verify=True)
    lists = store.raw_table("membership").groupby("week")
    size, smallest = lists.size(), lists["median_quote_volume"].min() / 1e6
    full = size[size == 40].index
    print(f"{name}: {identity[:12]}, {len(store.symbols)} coins, {len(size)} weekly lists")
    print(f"  40 coins in {len(full)} weeks, the first {full[0].date() if len(full) else None}")
    yearly = pd.DataFrame({"coins": size, "smallest": smallest}).groupby(size.index.year).min()
    print("  per year, fewest coins and lowest daily volume in millions:")
    print("  " + yearly.round(2).to_string().replace("\n", "\n  "), flush=True)


def main() -> None:
    found = json.loads(FOUND.read_text()) if FOUND.exists() else {}
    out = repo.generations_root()
    for part in sys.argv[1:]:
        if part == "era":
            found |= {f"era_{k}": v for k, v in data.spot(ARCHIVE, out, *SPOT).items()}
        else:
            start, end = FUTURES
            found[part] = data.half(LIVE, out, start=start, end=end, secret=part == "hidden")
        atomic_json(FOUND, found)
    for name, identity in found.items():
        describe(name, identity)


if __name__ == "__main__":
    main()
