"""Qualification before ranking. Historical screening never manufactures fresh evidence."""

from __future__ import annotations

import dataclasses
import math

import numpy as np

from .policy import POLICY
from .statistics import stationary_mean_lower_bound


def lower_confidence_bound(returns, frozen_finalists):
    if type(frozen_finalists) is not int or not 1 <= frozen_finalists <= POLICY.scoring.finalists:
        raise ValueError("the original frozen finalist count is required")
    data = np.asarray(returns, dtype=float)
    if data.ndim != 1 or len(data) != 52 * 7 or not np.isfinite(data).all() or (data <= -1).any():
        raise ValueError("a complete non-ruined 52-week daily return series is required")
    e = POLICY.evidence
    return stationary_mean_lower_bound(
        data,
        alpha=e.field_error / frozen_finalists,
        samples=e.bootstrap_samples,
        expected_block=e.bootstrap_block_days,
        seed=e.bootstrap_seed,
    )


@dataclasses.dataclass(frozen=True)
class Scenario:
    growth: float
    cagr: float
    drawdown: float
    turnover: float
    cost_drag: float
    sharpe: float
    worst_quarter: float
    halted: bool = False
    invalid_weeks: int = 0

    def __post_init__(self):
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if field.name not in ("halted", "invalid_weeks") and (
                type(value) not in (int, float) or not math.isfinite(value)
            ):
                raise ValueError("all scenario measurements must be finite")
        if (
            type(self.halted) is not bool
            or type(self.invalid_weeks) is not int
            or self.invalid_weeks < 0
        ):
            raise ValueError("invalid scenario status")
        if not 0 <= self.drawdown <= 1 or self.turnover < 0 or self.cost_drag < 0:
            raise ValueError("invalid scenario risk/cost measurements")


@dataclasses.dataclass(frozen=True)
class Qualification:
    team: str
    source_sha256: str
    status: str
    failures: tuple[str, ...]
    score: float
    drawdown: float
    worst_quarter: float
    sharpe: float
    confidence_lower: float | None = None

    @property
    def passed(self):
        return self.status in (
            "development_pass",
            "historically_screened",
            "economically_qualified",
        )

    def as_dict(self):
        return dataclasses.asdict(self)


def qualify(
    team,
    source_sha256,
    normal: Scenario,
    stressed: Scenario,
    *,
    stage,
    integrity_ok,
    provenance_ok,
    daily_2x=None,
    frozen_finalists=None,
    fresh=False,
):
    if stage not in ("development", "holdout", "prospective"):
        raise ValueError("qualification requires a complete ranking window")
    if len(source_sha256) != 64 or any(c not in "0123456789abcdef" for c in source_sha256):
        raise ValueError("frozen source digest required")
    failures = []
    if not integrity_ok:
        failures.append("integrity")
    if not provenance_ok:
        failures.append("provenance")
    e = POLICY.evidence
    for name, value, expense in (
        ("1x", normal, e.annual_fill_cost_1x),
        ("2x", stressed, e.annual_fill_cost_2x),
    ):
        for bad, reason in (
            (value.growth <= 0, "nonpositive_growth"),
            (value.drawdown >= e.governor_drawdown, "drawdown"),
            (value.halted, "halted"),
            (value.invalid_weeks > 0, "invalid_week"),
            (value.turnover > e.annual_turnover, "turnover"),
            (value.cost_drag > expense, "execution_expense"),
        ):
            if bad:
                failures.append(name + ":" + reason)
    lower = None
    inconclusive = False
    if stage != "development":
        try:
            lower = lower_confidence_bound(daily_2x, frozen_finalists)
        except (ValueError, TypeError):
            inconclusive = True
            failures.append("insufficient_confidence_evidence")
        else:
            if lower <= 0:
                inconclusive = True
                failures.append("nonpositive_confidence_lower_bound")
    drawdown = max(normal.drawdown, stressed.drawdown)
    score = min(normal.cagr, stressed.cagr) / max(drawdown, e.ranking_drawdown_floor)
    if failures:
        status = (
            "inconclusive"
            if inconclusive and all("confidence" in x for x in failures)
            else "ineligible"
        )
    elif stage == "development":
        status = "development_pass"
    else:
        status = "economically_qualified" if fresh else "historically_screened"
    return Qualification(
        team,
        source_sha256,
        status,
        tuple(failures),
        score,
        drawdown,
        stressed.worst_quarter,
        stressed.sharpe,
        lower,
    )


def ranking_key(result):
    return (
        -round(result.score, POLICY.evidence.ranking_decimals),
        result.drawdown,
        -result.worst_quarter,
        -result.sharpe,
        result.source_sha256,
    )


def select(results, *, maximum, families, duplicates=(), unresolved=()):
    if maximum not in (POLICY.scoring.finalists, POLICY.scoring.desks):
        raise ValueError("selection count outside the frozen mandate")
    if len({result.team for result in results}) != len(results):
        raise ValueError("duplicate team in selection")
    blocked = {frozenset(pair) for pair in duplicates}
    chosen, counts = [], {}
    for result in sorted((r for r in results if r.passed), key=ranking_key):
        family = families.get(result.team)
        if family and family not in dict(POLICY.taxonomy.families):
            raise ValueError("unknown frozen strategy family")
        if not family or result.team in unresolved:
            continue
        if counts.get(family, 0) >= POLICY.taxonomy.max_teams_per_family:
            continue
        if any(frozenset((result.team, old.team)) in blocked for old in chosen):
            continue
        chosen.append(result)
        counts[family] = counts.get(family, 0) + 1
        if len(chosen) == maximum:
            break
    return chosen


def check_robustness(main, variants, *, configuration_identities=()):
    if not main.passed or len(variants) != 4:
        return False
    if len(configuration_identities) != 4 or len(set(configuration_identities)) != 4:
        return False
    if any(v.source_sha256 != main.source_sha256 for v in variants):
        return False
    return all(
        v.passed and v.score >= POLICY.evidence.minimum_robustness_score_ratio * main.score
        for v in variants
    )


def catchup_decision(*, same_source, integrity_ok, execution_ok, halted, incremental_growth):
    if not all((same_source, integrity_ok, execution_ok)) or halted:
        return "removed"
    return "promotion_paused" if incremental_growth < 0 else "continue_frozen_observation"
