"""Send V65's control books through the holdout path: six references and 40 random books.

    taskset -c 19 uv run python tools/v65_controls.py            # practice: 2023 and 2024
    taskset -c 19 uv run python tools/v65_controls.py --summary  # only the table

The practice holdout is the last two visible years, so it opens nothing sealed. Finished books are
kept in state/top40v65/practice and skipped when the tool runs again.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design, exam, verdict

STRATEGY = design.ROOT / "tournament/top40-v65/controls/strategy.py"
# shortcut: the strategy SDK still comes from V63's kit, use V65's own once step 5 has built it.
KIT = design.ROOT / "tournament/top40-v63/private/kit-v63"
OUT = design.ROOT / "state/top40v65/practice"
REFERENCES = ("cash", "long", "momentum", "trend", "carry", "mix")
CONTROLS = {name: {"book": name} for name in REFERENCES} | {
    f"random-{seed:02d}": {"book": "random", "seed": seed} for seed in range(1, 41)
}


def practice_design() -> dict:
    """The frozen design with its calendar moved back two years, all inside the visible period."""

    value = copy.deepcopy(design.load())
    value["calendar"] |= {
        "visible": {"start": "2021-01-18T00:00:00Z", "end": "2022-12-26T00:00:00Z"},
        "holdout": {"start": "2023-01-02T00:00:00Z", "end": "2024-12-30T00:00:00Z"},
        "catchup": {"earliest_start": "2025-01-06T00:00:00Z"},
    }
    return design.check(value)


def stopped(report: dict) -> str | None:
    """Why the engine closed the account for good before the end, if it did."""

    if report["invalid_decisions"]:
        return "invalid book"
    return "15% drawdown" if report["halted"] else None


def grade(
    strategy: Path, kit: Path, configuration: dict, stores: dict, basket: pd.Series, value: dict
) -> dict:
    python = design.ROOT / ".venv/bin/python"
    worker = WorkerSpec(python, kit, "bwrap", cpus=(19,), sdk_package="t62sdk")
    visible = exam.exam(
        strategy,
        configuration,
        stores["exam_a"],
        value,
        worker=worker,
        period=value["calendar"]["visible"],
    )
    result = exam.holdout(
        strategy,
        configuration,
        stores["exam_a"],
        stores["exam_b"],
        value,
        worker=worker,
        basket=basket,
        visible_daily=visible["daily"],
    )
    exams = result.pop("exams")
    report = exams[0]["report"]
    return result | {
        "visible_sharpe": verdict.sharpe(visible["daily"]),
        "visible_volatility": verdict.visible_volatility(visible["daily"]),
        "drawdown": report["maximum_hourly_drawdown"],
        "turnover": report["annualized_one_way_turnover"],
        "gross": report["mean_gross_exposure"],
        "stopped": [stopped(part["report"]) for part in exams],
        "daily": {name: part["daily"].tolist() for name, part in zip("ab", exams)},
    }


def summary() -> None:
    results = {name: json.loads((OUT / f"{name}.json").read_text()) for name in finished()}
    for name, r in results.items():
        if name in REFERENCES:
            score = "none" if r["score"] is None else f"{r['score']:+.2f}"
            print(
                f"{name:10} score {score}  advances {r['advances']!s:5}  {', '.join(r['failed'])}"
            )
    random = [r for name, r in results.items() if name not in REFERENCES]
    if random:
        advanced = sum(r["advances"] for r in random)
        positive = sum(r["score"] > 0 for r in random)
        middle = pd.DataFrame(random)[["turnover", "gross", "visible_volatility"]].median()
        print(f"random books: {advanced} of {len(random)} advance, {positive} score above zero")
        print("their medians:", middle.round(3).to_dict())


def finished() -> list[str]:
    return [name for name in CONTROLS if (OUT / f"{name}.json").exists()]


def run(books: dict, out: Path, after=lambda: {}, value=None, data=None) -> None:
    """Grade every book of ``{name: (strategy, kit, configuration)}`` not in ``out`` yet.

    Practice, rehearsal and the holdout itself all come through here. ``value`` is the design and
    ``data`` the ids of the two exams' stores; by default the practice ones.
    """

    value = value or practice_design()
    stores = {
        name: CausalStore.open(repo.generations_root() / identity, verify=False)
        for name, identity in (data or value["data"]["visible"]).items()
    }
    basket = exam.basket_returns(stores["exam_a"], value["calendar"]["holdout"])
    out.mkdir(parents=True, exist_ok=True)
    for name, (strategy, kit, configuration) in books.items():
        if (out / f"{name}.json").exists():
            continue
        result = grade(strategy, kit, configuration, stores, basket, value) | after()
        with tempfile.NamedTemporaryFile("w", dir=out, delete=False) as handle:
            json.dump(result, handle)
        os.replace(handle.name, out / f"{name}.json")
        print(name, result["advances"], result["score"], result["failed"], flush=True)


def main() -> None:
    if "--summary" not in sys.argv:
        run({name: (STRATEGY, KIT, book) for name, book in CONTROLS.items()}, OUT)
    summary()


if __name__ == "__main__":
    main()
