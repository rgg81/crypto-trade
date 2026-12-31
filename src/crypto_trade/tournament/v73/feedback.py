"""What a team reads after a round. It informs and never decides (PLAN.md)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import pandas as pd

from crypto_trade.tournament.v65 import feedback as v65

from . import design, verdict
from .design import VISIBLE

# At 10% volatility a good book often meets the 15% drawdown limit within two years.
AIM, VOLATILITY_RANGE = 0.055, (0.04, 0.07)


def measure(
    results: Mapping[str, Mapping],
    averages: Mapping[str, pd.Series],
    stress: Mapping[str, float] | None = None,
) -> dict:
    """The visible replays of one book, one per market, as plain numbers.

    V73 score (law P3-V73): the certainty-adjusted seasonality — mean minus std of the five
    blocks' unique Sharpes — with two structural gates reported beside it: no catastrophic
    season (worst block > −1.0) and the stress floor (mean block ≥ 0 at double the graded
    costs). V68's kind-minimum stays as the shadow — the edition's own A/B, invisible to the
    ranking, published with the verdict to measure what each rule predicted.
    """

    markets, parts = {}, []
    eras: dict[str, float] = {}
    for market, result in results.items():
        daily, average = result["daily"], averages[market]
        found = v65.measure(result, average)
        # A single book may have a weak type of market.
        found["failed"] = [name for name in found["failed"] if not name.startswith("loss in")]
        found |= {"unique": verdict.unique(daily, average), "errors": list(result["errors"][:20])}
        markets[market] = found | {"daily": daily.tolist()}
        parts.append((daily, average))
        if market == "futures":
            eras = verdict.by_era(daily, average, design.ERAS)
    by_kind = verdict.by_kind(parts)
    scored = eras or by_kind  # a spot-only round cannot be block-scored
    gates = {}
    if eras:
        worst = min(eras.values())
        gates["worst_block"] = worst
        gates["no_catastrophic_season"] = worst > design.WORST_BLOCK_FLOOR
        if stress is not None:
            mean = sum(stress.values()) / len(stress) if stress else 0.0
            gates |= {"stress_by_era": dict(stress), "stress_mean": mean,
                      "stress_floor_ok": mean >= 0.0}
    return {
        "valid": all(found["valid"] for found in markets.values()),
        "score": verdict.fold_score(scored),
        "by_era": eras,
        "by_kind": by_kind,
        "shadow_score": min(by_kind.values()),
        "gates": gates,
        "failed": [f"{name} on {m}" for m, found in markets.items() for name in found["failed"]],
        "markets": markets,
    }


def own_returns(
    measured: Mapping, averages: Mapping[str, pd.Series], shared: Mapping[str, pd.Series]
) -> pd.Series:
    """A book's visible returns that neither the market nor ``shared`` explains, in a row."""

    found = []
    for market, average in averages.items():
        daily = pd.Series(measured["markets"][market]["daily"], average.index)
        found.append(verdict.beyond_market(verdict.beyond_market(daily, average), shared[market]))
    return pd.concat(found)


def shared_part(books: list[Mapping], averages: Mapping[str, pd.Series]) -> dict[str, pd.Series]:
    """What random books have in common after removing the market.

    Stops close the losing side on violent days, so all books with stops then move alike.
    Without removing this, books with nothing else in common correlate at 0.6.
    """

    return {
        market: sum(
            verdict.beyond_market(pd.Series(b["markets"][market]["daily"], average.index), average)
            for b in books
        )
        / len(books)
        for market, average in averages.items()
    }


def _row(name: str, m: Mapping) -> str:
    parts = [f"{m['score']:+.2f}", *(f"{m['by_era'][era]:+.2f}" for era, *_ in design.ERAS
                                     if era in m.get("by_era", {}))]
    parts += [f"{m['markets'][market]['unique']:+.2f}" for market in VISIBLE]
    return f"| {name} | {' | '.join(parts)} |"


def _limits(market: str, now: Mapping) -> list[str]:
    low, high = VOLATILITY_RANGE
    notes = [f"- **Breaks a limit on {market}: {name}.**" for name in now["failed"]]
    if not low <= now["volatility"] <= high:
        notes.append(
            f"- Volatility on {market} is {now['volatility']:.1%}; aim for {AIM:.1%} "
            f"(between {low:.0%} and {high:.0%})."
        )
    if now["halted"]:
        notes.append(f"- On {market} the account reached a 15% drawdown and was closed for good.")
    if now["invalid_weeks"]:
        notes.append(
            f"- On {market} {now['invalid_weeks']} weeks had no valid book. The first one closed "
            "the account for good, so all later weeks are cash. The first reasons:"
        )
        notes += [f"  - {error}" for error in now["errors"][:5]]
    return notes


def _measured(market: str, now: Mapping) -> str:
    beta = "none" if now["beta"] is None else format(now["beta"], "+.2f")
    return (
        f"- **{market}**: Sharpe before removing the market {now['sharpe']:+.2f}, "
        f"volatility {now['volatility']:.1%}, drawdown {now['drawdown']:.1%}, "
        f"turnover {now['turnover']:.1f} times capital a year, "
        f"costs {now['costs']:.1%} a year, longs minus shorts up to {now['net']:.0%} of capital, "
        f"market beta {beta}, largest coin {now['largest_coin']:.0%}, effective positions "
        f"{now['breadth']:.1f}"
    )


def text(
    rounds: Sequence[Mapping], references: Mapping[str, Mapping], overlap: Mapping | None = None
) -> str:
    """The feedback file. ``rounds`` are this team's own measurements so far, in order.

    ``overlap`` is the closest book of a team that chose its idea earlier, if it is too close.
    """

    now = rounds[-1]
    markets = {market: now["markets"][market] for market in VISIBLE}  # stored files are sorted
    notes = [note for market, found in markets.items() for note in _limits(market, found)]
    gates = now.get("gates") or {}
    if gates and not gates.get("no_catastrophic_season", True):
        notes.append(
            f"- **A catastrophic season:** your worst block scores {gates['worst_block']:+.2f}; "
            f"the floor is {design.WORST_BLOCK_FLOOR:+.1f}. A book that dies in one season "
            "cannot be all-weather."
        )
    if gates and "stress_floor_ok" in gates and not gates["stress_floor_ok"]:
        notes.append(
            f"- **Dies under stress:** at double the graded costs your blocks average "
            f"{gates['stress_mean']:+.2f}; the floor is 0.00. The edge is thinner than the "
            "friction it must pay."
        )
    if overlap:
        notes.insert(
            0,
            f"- **Your book moves like another team's: correlation {overlap['correlation']:.2f}, "
            f"allowed is {overlap['maximum']:.1f}. That team chose first, with the idea "
            f'"{overlap["title"]}". Move away from it:** find the part of your idea that this '
            "team does not have.",
        )
    return "\n".join(
        [
            f"# Official result of round {now['round']}",
            "",
            "Replayed by the official engine on both visible markets, at doubled costs. The table",
            "holds Sharpe ratios of what is left after removing the average of the coins.",
            "**Your score is the certainty-adjusted seasonality: the mean of your block Sharpes",
            "minus their spread — earn in most of the five blocks, lean on none.** Beside it two",
            "gates: no catastrophic season (worst block above −1.0) and a stress floor (mean",
            "block at double the graded costs must stay at or above zero).",
            "",
            "| Book | Score | " + " | ".join(name for name, *_ in design.ERAS)
            + " | Spot, all | Futures, all |",
            "|---" * (len(design.ERAS) + 4) + "|",
            *(_row(f"**Yours, round {m['round']}**", m) for m in rounds),
            *(_row(name, m) for name, m in references.items()),
            "",
            "The other rows are books without any signal. This table does not rank or remove you.",
            "A high number here is easy to overfit and then worth nothing on hidden dates.",
            "",
            "## To fix",
            "",
            *(notes or ["- Nothing: every limit is respected."]),
            "",
            "## Measured",
            "",
            *(_measured(market, found) for market, found in markets.items()),
            "",
            "## Your return per quarter",
            "",
            "| Market | Quarter from | Type | The coins | Your book |",
            "|---|---|---|---|---|",
            *(
                f"| {market} | {q['start']} | {q['condition']} | {q['coins']:+.0%} | "
                f"{q['book']:+.1%} |"
                for market, found in markets.items()
                for q in found["quarters"]
            ),
            "",
        ]
    )
