"""Write the parts of V65's kit that come from the frozen rules: docs/RULES.json.

uv run python tools/v65_build_kit.py
"""

from __future__ import annotations

import json

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design, exam, verdict

KIT = design.ROOT / "tournament/top40-v65/kit"


def rules() -> dict:
    """What a team may know. The sealed periods' dates are left out on purpose."""

    value = design.load()
    visible, engine = value["calendar"]["visible"], value["engine"]
    store = CausalStore.open(
        repo.generations_root() / value["data"]["visible"]["exam_a"], verify=False
    )
    condition = verdict.conditions(exam.basket_returns(store, visible))
    blocks = condition.iloc[:: verdict.BLOCK_DAYS]
    return {
        "visible": visible,
        "execution": engine["config"]
        | {
            "cost_multiplier": engine["cost_multiplier"],
            "seed": engine["strategy_runtime"]["run_seed"],
            "maximum_lookback_hours": engine["strategy_runtime"]["max_lookback_hours"],
            "book_limits": engine["book_limits"],
        },
        "safety": value["safety"] | {"maximum_drawdown": verdict.MAXIMUM_DRAWDOWN},
        "target_volatility": verdict.TARGET_VOLATILITY,
        "maximum_condition_loss": verdict.MAXIMUM_CONDITION_LOSS,
        "maximum_parameters": value["field"]["maximum_parameters"],
        "quarters": {str(pd.Timestamp(day).date()): kind for day, kind in blocks.items()},
    }


if __name__ == "__main__":
    path = KIT / "docs/RULES.json"
    path.write_text(json.dumps(rules(), indent=1) + "\n")
    print(path.read_text())
