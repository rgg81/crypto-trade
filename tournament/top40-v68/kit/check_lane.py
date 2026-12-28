#!/usr/bin/env python3
"""Check a lane before the round ends: files, rules for source code, every week of both markets.

    /work/kit/py /work/kit/check_lane.py /work/lane

FAIL lines must be repaired. LIMIT lines name limits of RULES.md that your book does not respect: it
can be graded, but would not pass a hidden period. The organizer runs the same checks, plus a
stricter review of the source, before grading.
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
    "booksdk numpy pandas scipy sklearn statsmodels lightgbm math statistics collections itertools "
    "functools dataclasses typing enum heapq bisect operator random __future__".split()
)
BUILTINS = frozenset(
    "open eval exec compile __import__ globals locals vars setattr delattr breakpoint".split()
)
DATE = re.compile(r"(?<!\d)(19|20)\d{2}-\d{2}(?!\d)")
FILES = re.compile(
    r"(read|to)_(csv|table|parquet|pickle|json|feather|hdf|sql|excel|fwf|orc|xml|html|stata)$"
    r"|(load|save)(z|txt)?$|(from|to)file$|memmap$|genfromtxt$"
)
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
            for alias in node.names if isinstance(node, ast.ImportFrom) else ():
                if FILES.match(alias.name):
                    report(node, f"files are not allowed: {alias.name}")
        elif isinstance(node, ast.Name) and node.id in BUILTINS:
            report(node, f"{node.id!r} is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr == "open":
            report(node, "write frame['open'], not frame.open")
        elif isinstance(node, ast.Attribute) and FILES.match(node.attr):
            report(node, f"files are not allowed: .{node.attr}")
        elif isinstance(node, ast.Attribute) and node.attr == "open_interest":
            report(node, "open interest is not part of the data")
        elif isinstance(node, ast.FunctionDef) and node.name == "fit":
            report(node, "fit() is not used: train inside decide()")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if DATE.search(text):
                report(node, f"date in the code: {text[:40]!r}")
            if text.upper().endswith("USDT") or text in coins - {"BTC", "ETH"}:
                report(node, f"coin name in the code: {text[:40]!r}")
        elif isinstance(node, ast.Constant) and type(node.value) is int and node.value > 10**9:
            report(node, f"number that looks like a date: {node.value}")
    return found


def file_problems(lane: Path, coins: frozenset[str], maximum: int) -> list[str]:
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
    if (count := count_parameters(configuration)) > maximum:
        found.append(f"{count} parameters in configuration.json; the maximum is {maximum}")
    return found


def main() -> int:
    from backtest import RULES, Tape, load, simulate, summary

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("lane", type=Path)
    options = parser.parse_args()
    tapes = [Tape(market) for market in RULES["markets"]]
    coins = frozenset(symbol.removesuffix("USDT") for tape in tapes for symbol in tape.symbols)
    problems = file_problems(options.lane, coins, RULES["maximum_parameters"])
    for tape in [] if problems else tapes:
        result = simulate(tape, *load(options.lane))
        for limit in summary(result)["markets"][tape.market]["limits_broken"]:
            print(f"LIMIT not respected on {tape.market}: {limit}")
        problems += [f"invalid week on {tape.market} {error}" for error in result["errors"][:5]]
        if not any(result["books"]):
            problems.append(f"no position on {tape.market}")
    for problem in problems:
        print("FAIL:", problem)
    print("CHECK FAILED" if problems else "CHECK PASSED")
    return bool(problems)


if __name__ == "__main__":
    raise SystemExit(main())
