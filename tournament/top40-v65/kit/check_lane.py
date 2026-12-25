#!/usr/bin/env python3
"""Check a lane before the round ends: the files, the rules for source code, and a short replay.

    /work/kit/py /work/kit/check_lane.py /work/lane --family trend

The organizer runs the same checks, plus a stricter review of the source, before grading.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

IMPORTS = frozenset(
    "t62sdk numpy pandas scipy sklearn statsmodels lightgbm math statistics collections itertools "
    "functools dataclasses typing enum heapq bisect operator random __future__".split()
)
BUILTINS = frozenset(
    "open eval exec compile __import__ globals locals vars setattr delattr breakpoint".split()
)
FAMILIES = (
    "trend",
    "neutral_relative_value",
    "carry",
    "regime_gated_mean_reversion",
    "convex_vol_breakout",
)
DATE = re.compile(r"(?<!\d)(19|20)\d{2}-\d{2}(?!\d)")
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def count_parameters(value) -> int:
    """Numbers and switches, including numbers written inside text."""

    if isinstance(value, bool | int | float):
        return 1
    if isinstance(value, str):
        return len(NUMBER.findall(value))
    if isinstance(value, dict):
        return sum(count_parameters(item) for item in value.values())
    return sum(count_parameters(item) for item in value) if isinstance(value, list) else 0


def source_problems(source: str, coins: frozenset[str]) -> list[str]:
    """``coins`` are base names such as DOGE. BTC and ETH are allowed: they name the benchmarks."""

    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"syntax error: {error}"]
    found = []

    def report(node, text):
        found.append(f"line {node.lineno}: {text}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = (
                [node.module or "."]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
            )
            for name in names:
                if name.split(".")[0] not in IMPORTS:
                    report(node, f"import of {name!r} is not allowed")
        elif isinstance(node, ast.Name) and node.id in BUILTINS:
            report(node, f"{node.id!r} is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr == "open":
            report(node, "write frame['open'], not frame.open")
        elif isinstance(node, ast.Attribute) and node.attr == "open_interest":
            report(node, "open interest does not exist in this edition")
        elif isinstance(node, ast.FunctionDef) and node.name == "fit":
            report(node, "fit() is not used in this edition: train inside decide()")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if DATE.search(text):
                report(node, f"date in the code: {text[:40]!r}")
            if text.upper().endswith("USDT") or text in coins - {"BTC", "ETH"}:
                report(node, f"coin name in the code: {text[:40]!r}")
        elif isinstance(node, ast.Constant) and type(node.value) is int and node.value > 10**9:
            report(node, f"number that looks like a date: {node.value}")
    return found


def file_problems(lane: Path, family: str, coins: frozenset[str], maximum: int) -> list[str]:
    missing = [n for n in ("strategy.py", "configuration.json") if not (lane / n).is_file()]
    if missing:
        return [f"missing {name}" for name in missing]
    try:
        configuration = json.loads((lane / "configuration.json").read_text())
    except ValueError as error:
        return [f"configuration.json is not valid JSON: {error}"]
    if not isinstance(configuration, dict):
        return ["configuration.json must hold one JSON object"]
    found = source_problems((lane / "strategy.py").read_text(), coins)
    found += [f"in configuration.json, {p}" for p in source_problems(repr(configuration), coins)]
    if configuration.get("family") != family:
        found.append(f'configuration.json must hold "family": "{family}"')
    if (count := count_parameters(configuration)) > maximum:
        found.append(f"{count} parameters in configuration.json; the maximum is {maximum}")
    return found


def main() -> int:
    from backtest import RULES, Tape, load, simulate, summary

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("lane", type=Path)
    parser.add_argument("--family", required=True, choices=FAMILIES)
    options = parser.parse_args()
    tape = Tape()
    coins = frozenset(symbol.removesuffix("USDT") for symbol in tape.symbols)
    problems = file_problems(options.lane, options.family, coins, RULES["maximum_parameters"])
    if not problems:
        # The last two visible quarters: enough to find a book that breaks a rule.
        start = list(RULES["quarters"])[-2] + "T00:00:00Z"
        result = simulate(tape, *load(options.lane), start=start)
        report = summary(result)
        problems += [f"invalid week {error}" for error in report["errors"]]
        if not any(result["books"]):
            problems.append("the strategy never opened a position in the last two quarters")
    for problem in problems:
        print("FAIL:", problem)
    print("CHECK FAILED" if problems else "CHECK PASSED")
    return bool(problems)


if __name__ == "__main__":
    raise SystemExit(main())
