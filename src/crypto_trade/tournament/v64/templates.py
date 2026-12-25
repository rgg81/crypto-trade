"""V64 Strategy-Family Diversity: five crash-resilient, economically distinct mechanisms.

V36 proved that family diversity prevents field wipeouts, and also revealed that naked
mean_reversion (3/3 failed holdout) and naked short vol_premium (2/2 halted at 15% DD) suffer
structural left-tail ruin in sustained bear markets. V64 keeps the three proven resilient families
(trend, neutral_relative_value, carry) and upgrades the other two to crash-aware designs:
- regime_gated_mean_reversion (mandatory trend/crash/delisting-bleed veto)
- convex_vol_breakout (long volatility convexity / compression-to-expansion breakout)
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
        name="trend",
        mechanism=(
            "Cross-sectional/BTC-residualized momentum and orderflow trend confirmation with "
            "acute crash de-risking, dual-window vol targeting, and drawdown throttle."
        ),
        expected_regime_strength="sustained trends and prolonged bear/bull runs; cushioned in chop via smoothing.",
    ),
    StrategyFamily(
        name="neutral_relative_value",
        mechanism=(
            "Dollar- and beta-neutral cross-sectional relative value on observable microstructure "
            "(orderflow imbalance, liquidity/Amihud depth, VWAP spreads, cross-asset dispersion)."
        ),
        expected_regime_strength="chop and V-reversals; all-weather when beta/net-ratio are tightly controlled.",
    ),
    StrategyFamily(
        name="carry",
        mechanism=(
            "Crash-protected funding and perpetual basis carry using asymmetric semivolatility sizing, "
            "leg beta neutralization, and crowded-funding unwind shields."
        ),
        expected_regime_strength="chop and recovery regimes; protected in crashes by crowding unwind brakes.",
    ),
    StrategyFamily(
        name="regime_gated_mean_reversion",
        mechanism=(
            "Short-horizon overextension reversal strictly gated by a causal trend/crash/bleed veto "
            "that refuses to buy collapsing assets in sustained downtrends."
        ),
        expected_regime_strength="chop and healthy range-bound markets; flat/defensive during bear cascades.",
    ),
    StrategyFamily(
        name="convex_vol_breakout",
        mechanism=(
            "Volatility compression-to-expansion breakouts, vol-of-vol regime switching, and "
            "long-convexity stress positioning (never naked short volatility)."
        ),
        expected_regime_strength="volatility regime transitions, crashes, and explosive breakouts.",
    ),
)

FAMILY_NAMES = tuple(family.name for family in STRATEGY_FAMILIES)


def assign_families(teams: list, families: tuple = FAMILY_NAMES) -> dict:
    """Balanced round-robin assignment across the 5 V64 families (12 teams -> 3/3/2/2/2)."""

    if not families:
        raise ValueError("at least one strategy family is required")
    return {team: families[i % len(families)] for i, team in enumerate(sorted(teams))}


def family_counts(assignment: dict) -> dict:
    counts: dict = {}
    for family in assignment.values():
        counts[family] = counts.get(family, 0) + 1
    return counts


def diversity_check(assignment: dict, families: tuple = FAMILY_NAMES) -> dict:
    """The field must represent every V64 strategy family."""

    counts = family_counts(assignment)
    missing = [name for name in families if counts.get(name, 0) == 0]
    return dict(passed=not missing, counts=counts, missing_families=missing)


def check_family_declaration(team: str, declared_family: str, assignment: dict) -> dict:
    """Require each submission to declare its assigned V64 strategy family."""

    assigned = assignment.get(team)
    failures = []
    if assigned is None:
        failures.append(f"{team} has no assigned family")
    if declared_family not in FAMILY_NAMES:
        failures.append(f"unknown family '{declared_family}'")
    if assigned is not None and declared_family != assigned:
        failures.append(f"{team} is assigned '{assigned}' but declared '{declared_family}'")
    return dict(passed=not failures, assigned=assigned, declared=declared_family, failures=failures)
