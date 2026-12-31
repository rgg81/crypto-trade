"""V73 law P10 — the random control bench through the full seal path.

K=40 seeded random books (the controls strategy, kind "random") run the SAME sealed replay,
joins, and catchup proof machinery as the teams. They cost no tuning and no organizer choices:
they measure what pure luck scores on these exact dates under this exact engine. Report-only —
they never veto a verdict. Replays follow the same one-shot cache and ledger discipline as the
team sealed runs.

    taskset -c 17,18 OMP_NUM_THREADS=1 uv run python tools/v73_bench.py
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v73 import design, exam, verdict

K = 40
ROOT = design.ROOT
HOME = design.HOME
KIT = HOME / "kit"
BOOK = HOME / "controls" / "strategy.py"
BENCH = ROOT / "state/top40v73/bench"
LEDGER = ROOT / "state/top40v73/SEALED.json"


def ledger(entry: dict) -> None:
    history = json.loads(LEDGER.read_text()) if LEDGER.exists() else []
    history.append(entry)
    LEDGER.write_text(json.dumps(history, indent=1) + "\n")


def replay_once(store: "exam.CausalStore", seed: int, part: str, settings: dict) -> pd.Series:
    """One sealed replay of one random book; the parquet cache makes the second call free."""

    BENCH.mkdir(parents=True, exist_ok=True)
    path = BENCH / f"{part}-{seed}.parquet"
    if path.exists():
        return pd.read_parquet(path)["equity"]
    result = exam.replay(BOOK, KIT, {"book": "random", "seed": seed}, store, settings, part)
    result["equity"].to_frame("equity").to_parquet(path)
    ledger(dict(at=str(pd.Timestamp.now("UTC").floor("s")), team=f"bench-{seed}", part=part,
                design=hashlib.sha256((HOME / "design.json").read_bytes()).hexdigest()[:16],
                book=hashlib.sha256(BOOK.read_bytes()).hexdigest()[:16]))
    return result["equity"]


def main() -> None:
    settings = design.load()
    stores = {part: exam.store(design.MARKET[part]) for part in ("holdout", "catchup")}
    averages = {part: exam.average(stores[part], settings["calendar"][part])
                for part in ("holdout", "catchup")}
    sharpes, unique, joining = [], [], []
    for seed in range(1, K + 1):
        equity = {part: replay_once(stores[part], seed, part, settings)
                  for part in ("holdout", "catchup")}
        daily = {part: exam.daily(equity[part], settings["calendar"][part])
                 for part in ("holdout", "catchup")}
        s = verdict.sharpe(daily["catchup"])
        u = verdict.unique(daily["holdout"], averages["holdout"])
        sharpes.append(s)
        unique.append(u)
        joining.append(bool(s > 0 and u > 0))
        print(f"bench-{seed:02d} catchup sharpe {s:+.2f} holdout unique {u:+.2f}", flush=True)
    found = {
        "k": K,
        "catchup_sharpe": {"mean": float(np.mean(sharpes)), "sd": float(np.std(sharpes, ddof=1)),
                           "max": float(np.max(sharpes)), "p95": float(np.quantile(sharpes, 0.95))},
        "holdout_unique": {"mean": float(np.mean(unique)), "sd": float(np.std(unique, ddof=1)),
                           "max": float(np.max(unique))},
        "both_positive_share": float(np.mean(joining)),
    }
    out = ROOT / "state/top40v73/bench.json"
    out.write_text(json.dumps(found, indent=1) + "\n")
    print(json.dumps(found, indent=1))


if __name__ == "__main__":
    main()
