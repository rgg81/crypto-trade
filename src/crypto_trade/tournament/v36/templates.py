"""Improvement 3: strategy-family diversity.

V27 shipped one neutral-momentum template and all seven passing books were parameterizations of the
same momentum+carry mechanism, so they failed the crash together. Diversity is the only free lunch in
a crash. V36 defines economically distinct strategy families and assigns them across the field so the
tournament explores different mechanisms instead of one.

A family is an economic mechanism, not a parameter set. The assignment is balanced so no single
mechanism dominates the field, and each team's family is fixed for the edition (it may refine the
mechanism, not switch to whichever family happened to fit development).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StrategyFamily:
    name: str
    mechanism: str
    expected_regime_strength: str


STRATEGY_FAMILIES = (
    StrategyFamily(
        name="carry",
        mechanism="Earn the funding/roll premium: hold the cheap-to-hold side, hedge the crowded side.",
        expected_regime_strength="chop; suffers when crowded legs unwind (crash).",
    ),
    StrategyFamily(
        name="mean_reversion",
        mechanism="Fade short-horizon overreaction against adverse-selection risk, risk-matched baseline.",
        expected_regime_strength="chop; suffers in strong trends and crash continuation.",
    ),
    StrategyFamily(
        name="trend",
        mechanism="Ride cross-sectional/time-series momentum with crash-risk hedging and turnover control.",
        expected_regime_strength="rally and sustained trends; whipsawed in chop.",
    ),
    StrategyFamily(
        name="vol_premium",
        mechanism="Sell compensated volatility/risk premium, decomposing carry vs risk with stress limits.",
        expected_regime_strength="chop; exposed to crash tail events.",
    ),
    StrategyFamily(
        name="neutral_relative_value",
        mechanism="Beta-matched long/short relative value on an observable compensation signal.",
        expected_regime_strength="all regimes if the signal is real; the V27 default.",
    ),
)

FAMILY_NAMES = tuple(family.name for family in STRATEGY_FAMILIES)


def assign_families(teams: list, families: tuple = FAMILY_NAMES) -> dict:
    """Balanced round-robin assignment of families to teams, fixed for the edition.

    With 12 teams and 5 families the field covers every mechanism at least twice, so no single
    mechanism can dominate and a crash that kills one family does not kill the field.
    """

    if not families:
        raise ValueError("at least one strategy family is required")
    return {team: families[i % len(families)] for i, team in enumerate(sorted(teams))}


def family_counts(assignment: dict) -> dict:
    counts: dict = {}
    for family in assignment.values():
        counts[family] = counts.get(family, 0) + 1
    return counts


def diversity_check(assignment: dict, families: tuple = FAMILY_NAMES) -> dict:
    """The field must represent every mechanism — a monoculture is the V27 failure mode."""

    counts = family_counts(assignment)
    missing = [name for name in families if counts.get(name, 0) == 0]
    return dict(passed=not missing, counts=counts, missing_families=missing)