"""Write the parts of V66's kit that come from the frozen rules, and the teams' copy of the data.

taskset -c 19 uv run python tools/v66_build_kit.py common  # docs/common.csv, 3 minutes
taskset -c 0 uv run python tools/v66_build_kit.py          # docs/RULES.json and the data copy
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v65 import exam as v65
from crypto_trade.tournament.v66 import design, exam, verdict

KIT = design.HOME / "kit"
TRAINING = Path.home() / ".top40v66-stage/training"


def data() -> dict[str, str]:
    return json.loads((design.HOME / "data.json").read_text())


def rules() -> dict:
    """What a team may know. It never says which years the hidden tests cover."""

    value = design.load()
    visible, engine = value["calendar"]["visible"], value["engine"]
    basket = v65.basket_returns(exam.store(data()["visible"]), visible)
    blocks = verdict.conditions(basket).iloc[:: verdict.BLOCK_DAYS]
    return {
        "visible": visible,
        "ideas": list(value["field"]["ideas"].values()),
        "execution": engine["config"]
        | {
            "cost_multiplier": engine["cost_multiplier"],
            "seed": engine["strategy_runtime"]["run_seed"],
            "maximum_lookback_hours": engine["strategy_runtime"]["max_lookback_hours"],
            "book_limits": engine["book_limits"],
        },
        "safety": value["safety"] | {"maximum_drawdown": verdict.MAXIMUM_DRAWDOWN},
        "target_volatility": verdict.TARGET_VOLATILITY,
        "maximum_parameters": value["field"]["maximum_parameters"],
        "quarters": {str(pd.Timestamp(day).date()): kind for day, kind in blocks.items()},
    }


def common() -> pd.DataFrame:
    """The returns that a book gets no credit for, over the visible years."""

    value, market = design.load(), exam.store(data()["visible"])
    equity, errors = exam.v65_final_book(market, value, "visible")
    if errors:
        raise SystemExit(f"V65's final book did not trade every week: {errors[:3]}")
    return exam.common(equity, market, value["calendar"]["visible"])


def main() -> None:
    if "common" in sys.argv:
        common().to_csv(KIT / "docs/common.csv", index_label="day")
        return
    path = KIT / "docs/RULES.json"
    path.write_text(json.dumps(rules(), indent=1) + "\n")
    print(path.read_text())
    if not list(TRAINING.glob("is-*")):
        TRAINING.mkdir(parents=True, mode=0o700)
        cut = design.interval(design.load()["calendar"]["visible"])[1]
        print(build_is_mount(repo.generations_root() / data()["visible"], TRAINING, cut=cut))


if __name__ == "__main__":
    main()
