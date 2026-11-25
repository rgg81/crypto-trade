"""Run the shipped template under the shipped default configuration through the real engine.

This is the release check the post-mortem asked for: a default that destroys its own template
strategy should fail here rather than in a participant's round. It runs on the training window
only, so it costs about half a replay and never touches development.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

sys.path.insert(0, "src")

import pandas as pd

from crypto_trade.tournament.v16.qualification import evaluate_numerical
from crypto_trade.tournament.v16.release import load_release

MINIMUM_TRAINING_SHARPE = -0.50
MAXIMUM_STOP_SHARE = 0.20


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("release", type=Path)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()

    release = load_release(args.release)
    release.verify()
    kit = Path(release.artifacts["kit"]["path"]).parent
    source = kit / "templates" / "strategy.py"
    configuration = json.loads((kit / "templates" / "configuration.json").read_text())
    print("template:", source)
    print("default configuration:", json.dumps(configuration, sort_keys=True))

    root = args.root
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"{root} is not empty; the engine requires a fresh root")

    worker = dataclasses.replace(release.worker, configuration=configuration)
    report = evaluate_numerical(
        source,
        release.store,
        design=release.design,
        worker=worker,
        root=root,
        configuration=configuration,
        classification=release.binding["classification"],
        phase="training",
        policy=release.policy,
        run_stresses=False,
    )

    scenario = report["scenarios"]["cost-1.0"]
    phase = scenario["phases"]["training"]
    full = scenario["full_path"]
    folds = scenario["folds"]
    positives = sum(1 for f in folds.values() if f["gates"]["positive"])

    fills = pd.read_csv(root / "cost-1.0" / "fills.csv.gz")
    stop_share = float((fills["reason"] == "stop").mean())

    print()
    print(f"training net_sharpe      {phase['net_sharpe']:+.3f}")
    print(f"training net_return      {phase['net_return']:+.4f}")
    print(f"training drawdown        {phase['maximum_hourly_drawdown']:.4f}")
    print(f"turnover (annualised)    {phase['annualized_one_way_turnover']:.2f}")
    print(f"fill cost fraction       {phase['annualized_fill_cost_fraction']:.4f}")
    print(f"positive folds           {positives} of {len(folds)}")
    print(f"stop exits               {stop_share:.1%} of {len(fills)} fills")
    print(f"full path failures       {full['gates']['failures']}")
    print(f"halted / ruined          {scenario['account_halted']} / {scenario['account_ruined']}")

    problems = []
    if scenario["account_halted"] or scenario["account_ruined"]:
        problems.append("the default configuration halts or ruins the account")
    if phase["net_sharpe"] < MINIMUM_TRAINING_SHARPE:
        problems.append(
            f"training net_sharpe {phase['net_sharpe']:+.3f} is below {MINIMUM_TRAINING_SHARPE}"
        )
    if stop_share > MAXIMUM_STOP_SHARE:
        problems.append(f"{stop_share:.1%} of fills are stop exits (limit {MAXIMUM_STOP_SHARE:.0%})")
    if "drawdown" in full["gates"]["failures"]:
        problems.append("the default configuration breaches the drawdown gate")
    # A template that cannot clear the edition's own gates teaches every team to fail. V16 shipped
    # one once: a five-name long-only default failed breadth, net exposure and beta, and the build
    # printed the failures while still reporting PASSED.
    if full["gates"]["failures"]:
        problems.append(
            "the default configuration fails its own gates: "
            + ", ".join(full["gates"]["failures"])
        )

    print()
    if problems:
        print("FAILED: the shipped default does not survive its own template")
        for problem in problems:
            print("  -", problem)
        return 1
    print("PASSED: the shipped default yields a live, sane run of its own template")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
