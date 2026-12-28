"""Write the parts of V67's kit that come from the frozen rules, and the teams' copy of the data.

taskset -c 19 uv run python tools/v67_build_kit.py          # docs/RULES.json, docs/average-*.csv
taskset -c 0 uv run python tools/v67_build_kit.py data      # ~/.book-lab/data
"""

from __future__ import annotations

import json
import shutil
import sys

import pandas as pd
from v67_jail import STAGE

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v67 import design, exam, feedback, verdict

KIT = design.HOME / "kit"


def averages() -> dict[str, pd.Series]:
    calendar = design.load()["calendar"]
    return {m: exam.average(exam.store(m), calendar[m]) for m in design.VISIBLE}


def rules(averages: dict[str, pd.Series]) -> dict:
    """What a team may know. It says nothing about the hidden periods."""

    value = design.load()
    engine, equity = value["engine"], {"spot": value["spot_equity"]}
    markets = {}
    for market, average in averages.items():
        blocks = verdict.conditions(average).iloc[:: verdict.BLOCK_DAYS]
        markets[market] = value["calendar"][market] | {
            "initial_equity": equity.get(market, engine["config"]["initial_equity"]),
            "quarters": {str(pd.Timestamp(day).date()): kind for day, kind in blocks.items()},
        }
    return {
        "markets": markets,
        "execution": {k: v for k, v in engine["config"].items() if k != "initial_equity"}
        | {
            "cost_multiplier": engine["cost_multiplier"],
            "seed": engine["strategy_runtime"]["run_seed"],
            "maximum_lookback_hours": engine["strategy_runtime"]["max_lookback_hours"],
            "book_limits": engine["book_limits"],
        },
        "safety": value["safety"] | {"maximum_drawdown": verdict.MAXIMUM_DRAWDOWN},
        "target_volatility": feedback.AIM,
        "maximum_parameters": value["field"]["maximum_parameters"],
    }


def teams_data() -> None:
    """The visible part of both markets. The manifest and the folder names say nothing else."""

    for market in design.VISIBLE:
        folder = STAGE / "data" / market
        if folder.exists():
            continue
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        cut = design.interval(design.load()["calendar"][market])[1]
        name = build_is_mount(
            repo.generations_root() / design.store_id(market), STAGE / "part", cut=cut
        )
        part = STAGE / "part" / f"is-{name}"
        for path in (part, *(p for p in part.rglob("*") if p.is_dir())):
            path.chmod(0o755)
        shutil.rmtree(part / "oi")
        (part / "manifest.json").unlink()
        part.rename(folder)
        print(market, "ends", cut)
    (STAGE / "part").rmdir()


def main() -> None:
    if "data" in sys.argv:
        return teams_data()
    found = averages()
    for market, average in found.items():
        average.to_csv(KIT / f"docs/average-{market}.csv", index_label="day")
        kinds = verdict.conditions(average).iloc[:: verdict.BLOCK_DAYS].value_counts().to_dict()
        print(market, kinds, f"average coin {(1 + average).prod() - 1:+.0%}")
    (KIT / "docs/RULES.json").write_text(json.dumps(rules(found), indent=1) + "\n")


if __name__ == "__main__":
    main()
