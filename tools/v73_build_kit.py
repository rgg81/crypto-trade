"""Write the parts of V68's kit that come from the frozen rules, and the teams' copy of the data.

taskset -c 19 uv run python tools/v73_build_kit.py          # docs/RULES.json, docs/average-*.csv
taskset -c 0 uv run python tools/v73_build_kit.py data      # ~/.book-lab/data
"""

from __future__ import annotations

import json
import shutil
import sys

import pandas as pd
from v73_jail import STAGE

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v65.verdict import CRASH, RALLY
from crypto_trade.tournament.v73 import design, exam, feedback, verdict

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
        "eras": [[name, start, end] for name, start, end in design.ERAS],
        "market_blocks": {
            "block_days": verdict.BLOCK_DAYS,
            "crash": CRASH,
            "rally": RALLY,
        },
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
    """The visible part of both markets. The manifest and the folder names say nothing else.

    V73's seals are LATER than the graded years, so the futures mount is cut at the graded
    end (2024-07-01) and keeps its whole front — a team may study 2020 spot or 2019 futures
    history for free; the engine refuses any read whose window reaches past the cut anyway.
    Everything after the cut — the blow-off top, the cascades, the 2026 bleed — simply does
    not exist in the mount: not bars, not membership weeks, not notices, exits or terminations.
    """

    for market in design.VISIBLE:
        folder = STAGE / "data" / market
        if folder.exists():
            continue
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        calendar = design.load()["calendar"]
        cut = design.interval(calendar[market])[1]
        floor = None
        name = build_is_mount(
            repo.generations_root() / design.store_id(market), STAGE / "part", cut=cut, floor=floor
        )
        part = STAGE / "part" / f"is-{name}"
        for path in (part, *(p for p in part.rglob("*") if p.is_dir())):
            path.chmod(0o755)
        shutil.rmtree(part / "oi")
        (part / "manifest.json").unlink()
        part.rename(folder)
        print(market, "spans", folder.name, "cut", cut, "floor", floor)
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
