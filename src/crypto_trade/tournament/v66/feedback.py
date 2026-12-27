"""What a team reads after a round. It informs and never ranks (PLAN.md)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import pandas as pd

from crypto_trade.tournament.v65 import feedback as v65

from . import verdict

# Over the hidden coins' 4.7 years a good book of 10% volatility often meets the 15% drawdown limit.
AIM, VOLATILITY_RANGE = 0.055, (0.04, 0.07)


def measure(result: Mapping, common: pd.DataFrame) -> dict:
    """V65's measurements and the unique Sharpe. ``common`` covers the same days."""

    found = v65.measure(result, common["market"])
    # A single book may have a weak market condition in this edition.
    found["failed"] = [name for name in found["failed"] if not name.startswith("loss in")]
    daily = result["daily"]
    return found | {"unique": verdict.unique(daily, common), "daily": daily.tolist()}


def _row(name: str, m: Mapping) -> str:
    parts = [f"{m['unique']:+.2f}", f"{m['sharpe']:+.2f}"]
    parts += [
        f"{m['conditions'][kind]['sharpe']:+.2f}" if kind in m["conditions"] else "-"
        for kind in v65.KINDS
    ]
    return f"| {name} | {' | '.join(parts)} | {m['volatility']:.1%} |"


def text(
    rounds: Sequence[Mapping], references: Mapping[str, Mapping], errors: Sequence[str] = ()
) -> str:
    """The feedback file. ``rounds`` are this team's own measurements so far, in order."""

    now = rounds[-1]
    low, high = VOLATILITY_RANGE
    notes = [f"- **Breaks a limit of the hidden test: {name}.**" for name in now["failed"]]
    if not low <= now["volatility"] <= high:
        notes.append(
            f"- Volatility is {now['volatility']:.1%}; aim for {AIM:.1%} "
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
    beta = "none" if now["beta"] is None else format(now["beta"], "+.2f")
    lines = [
        f"# Official result of round {now['round']}",
        "",
        "Replayed by the official engine on the visible coins and years, at doubled costs. The",
        "numbers are Sharpe ratios. **Unique** is what is left after removing the shared bet and",
        "the average of the coins: in the hidden tests this decides whether and how much you",
        "count.",
        "",
        "| Book | Unique | All years | Crash | Rally | Flat | Volatility |",
        "|---|---|---|---|---|---|---|",
        *(_row(f"**Yours, round {m['round']}**", m) for m in rounds),
        *(_row(name, m) for name, m in references.items()),
        "",
        "The other rows are simple books without AI. This table does not rank or remove you. A",
        "high number here is easy to overfit and then worth nothing on hidden coins.",
        "",
        "## To fix",
        "",
        *(notes or ["- Nothing: every limit is respected."]),
        "",
        "## Measured",
        "",
        f"Drawdown {now['drawdown']:.1%}, turnover {now['turnover']:.1f} times capital a year, "
        f"costs {now['costs']:.1%} a year, longs minus shorts up to {now['net']:.0%} of capital, "
        f"market beta {beta}, largest coin {now['largest_coin']:.0%}, effective positions "
        f"{now['breadth']:.1f}.",
        "",
        "## Your return per quarter",
        "",
        "| Quarter from | Condition | The coins | Your book |",
        "|---|---|---|---|",
        *(
            f"| {q['start']} | {q['condition']} | {q['coins']:+.0%} | {q['book']:+.1%} |"
            for q in now["quarters"]
        ),
        "",
    ]
    return "\n".join(lines)
