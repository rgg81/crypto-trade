"""Freeze V67's two markets into the shared data folder; prints counts, never a return.

taskset -c 0 uv run python tools/v67_build_data.py spot
taskset -c 0 uv run python tools/v67_build_data.py futures
"""

from __future__ import annotations

import sys

import pandas as pd
from v66_build_data import ARCHIVE, LIVE, SPOT

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.snapshot import freeze_forward
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v67 import data, design


def main() -> None:
    market, out = sys.argv[1], repo.generations_root()
    if market == "spot":
        identity = data.spot(ARCHIVE, out, *SPOT)
    else:
        end = pd.Timestamp(design.load()["calendar"]["catchup"]["end"])
        identity = freeze_forward(LIVE, out, end=end)
    store = CausalStore.open(out / identity, verify=True)
    lists = store.raw_table("membership").groupby("week").size()
    print(market, identity, store.start, store.end, f"{len(store.symbols)} coins")
    for part, period in design.load()["calendar"].items():
        if design.MARKET[part] == market:
            start, end = design.interval(period)
            weeks = pd.date_range(start, end, freq="W-MON", inclusive="left")
            sizes = lists.reindex(weeks, fill_value=0)
            print(f"  {part}: {len(weeks)} weeks, {sizes.min()} to {sizes.max()} coins")
    atomic_json(design.HOME / f"data-{market}.json", identity)


if __name__ == "__main__":
    main()
