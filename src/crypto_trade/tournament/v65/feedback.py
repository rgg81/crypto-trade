"""What a team reads after a round: its visible result per condition, next to the references.

It informs and never ranks: nothing here enters the holdout verdict (PLAN.md 4.3).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

import pandas as pd

from . import exam, verdict

VOLATILITY_RANGE = (0.08, 0.12)
KINDS = ("crash", "rally", "flat")


@contextmanager
def engine_runs() -> Iterator[list]:
    """Collect the engine's full output: the frozen exam returns only what decides a verdict."""

    runs, original = [], exam.run_coupled

    def recorded(*args, **kwargs):
        runs.append(original(*args, **kwargs))
        return runs[-1]

    exam.run_coupled = recorded
    try:
        yield runs
    finally:
        exam.run_coupled = original


def measure(result: Mapping, basket: pd.Series) -> dict:
    """An exam over the visible period as plain numbers. ``basket`` covers the same days."""

    daily, report = result["daily"], result["report"]
    if not daily.index.equals(basket.index):
        raise ValueError("the basket does not cover the exam's days")
    condition = verdict.conditions(basket)
    volatility = verdict.visible_volatility(daily)
    scaled = daily * (verdict.TARGET_VOLATILITY / volatility if volatility else 0.0)
    block = pd.Series(range(len(daily)), daily.index) // verdict.BLOCK_DAYS

    def total(returns, groups):
        return (1 + returns).groupby(groups).prod() - 1

    losses = total(scaled, condition)
    return {
        "valid": bool(result["safety"]["valid replay"]),
        "sharpe": verdict.sharpe(daily),
        "volatility": volatility,
        "conditions": {
            kind: {"sharpe": verdict.sharpe(daily[condition == kind]), "total": float(losses[kind])}
            for kind in KINDS
            if (condition == kind).any()
        },
        "quarters": [
            {"start": str(day.date()), "condition": kind, "coins": float(coins), "book": float(own)}
            for day, kind, coins, own in zip(
                daily.index[:: verdict.BLOCK_DAYS],
                condition.iloc[:: verdict.BLOCK_DAYS],
                total(basket, block),
                total(daily, block),
            )
        ],
        "failed": [name for name, passed in result["safety"].items() if not passed]
        + [f"loss in {k}" for k in losses.index if losses[k] < -verdict.MAXIMUM_CONDITION_LOSS],
        "drawdown": report["maximum_hourly_drawdown"],
        "halted": report["halted"],
        "turnover": report["annualized_one_way_turnover"],
        "costs": report["annualized_fill_cost_fraction"],
        "net": report["maximum_absolute_net_exposure"],
        "net_to_gross": report["maximum_declared_net_exposure"],
        "beta": report["market_beta"],
        "largest_coin": report["maximum_symbol_gross_share"],
        "breadth": report["mean_effective_breadth"],
        "invalid_weeks": report["invalid_decisions"],
    }


def _row(name: str, m: Mapping) -> str:
    parts = [f"{m['sharpe']:+.2f}"]
    for kind in KINDS:
        c = m["conditions"].get(kind)
        parts.append(f"{c['sharpe']:+.2f} ({c['total']:+.1%})" if c else "-")
    return f"| {name} | {' | '.join(parts)} | {m['volatility']:.1%} |"


def text(
    rounds: Sequence[Mapping], references: Mapping[str, Mapping], errors: Sequence[str] = ()
) -> str:
    """The feedback file. ``rounds`` are this team's own measurements so far, in order."""

    now = rounds[-1]
    low, high = VOLATILITY_RANGE
    notes = [f"- **Breaks a rule of the hidden exam: {name}.**" for name in now["failed"]]
    if not low <= now["volatility"] <= high:
        notes.append(
            f"- Volatility is {now['volatility']:.1%}; aim for 10% "
            f"(between {low:.0%} and {high:.0%})."
        )
    if now["halted"]:
        notes.append("- The account reached a 15% drawdown and was closed for good.")
    if now["invalid_weeks"]:
        notes.append(
            f"- {now['invalid_weeks']} weeks had no valid book. The first one closed the account "
            "for good, so all later weeks are cash. The first reasons:"
        )
        notes += [f"  - {error}" for error in list(errors)[:5]]
    table = "| Book | All years | Crash | Rally | Flat | Volatility |\n|---|---|---|---|---|---|"
    quarters = "\n".join(
        f"| {q['start']} | {q['condition']} | {q['coins']:+.0%} | {q['book']:+.1%} |"
        for q in now["quarters"]
    )
    return "\n".join(
        [
            f"# Official result of round {now['round']}",
            "",
            "Replayed by the official engine on the visible years, at doubled costs. Sharpe",
            "ratios, and in brackets the total return in that condition, scaled to 10% volatility.",
            "",
            table,
            *(_row(f"**Yours, round {m['round']}**", m) for m in rounds),
            *(_row(name, m) for name, m in references.items()),
            "",
            "The other rows are simple books without AI. This table does not rank or remove you. A",
            "general model has no weak condition; a high number here is easy to overfit.",
            "",
            "## To fix",
            "",
            *(notes or ["- Nothing: every limit is respected."]),
            "",
            "## Measured",
            "",
            f"Drawdown {now['drawdown']:.1%}, turnover {now['turnover']:.1f} times capital a year, "
            f"costs {now['costs']:.1%} a year, longs minus shorts up to {now['net']:.0%} of "
            f"capital and {now['net_to_gross']:.0%} of what is invested, market beta "
            f"{'none' if now['beta'] is None else format(now['beta'], '+.2f')}, largest coin "
            f"{now['largest_coin']:.0%}, effective positions {now['breadth']:.1f}.",
            "",
            "## Your return per quarter",
            "",
            "| Quarter from | Condition | The 40 coins | Your book |\n|---|---|---|---|",
            quarters,
            "",
        ]
    )
