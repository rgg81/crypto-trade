"""Top-40 V8 scoring: tiers, the ranking rule and the finalist walk (spec §9; plan Task 14).

The rule the user approved, applied to the official IS runs and, in the same family, to the
sealed holdout:

1. **Tier C** is ruin (at either cost multiplier), a strategy-linked integrity failure or, from the
   holdout on, more than ``max_invalid_week_fraction`` invalid weeks, as the run's summaries record
   them. On IS every week must be valid (``submit`` refuses an invalid IS week), which integrity
   enforces, so the fraction is not an IS rule.
2. **Tier B** is fewer than ``is_min_positive_folds`` of the IS folds
   (``holdout_min_positive_folds`` on the holdout) with a positive Sharpe at 1x costs.
3. **Tier A** is everyone else. Every tier A team ranks above every tier B team.
4. Inside a tier: the full-window Sharpe at 2x costs, higher first; then the worst-fold 2x Sharpe,
   higher first; then the 2x max drawdown, lower first; then the candidate hash. Both Sharpe keys
   are rounded to ``sharpe_decimals`` before they are compared, so a tie means a tie at the
   precision the board shows.

CAGR at 1x travels with every score because a positive Sharpe can accompany a compounded loss.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Literal

import pandas as pd

from crypto_trade.tournament.v8 import metrics
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, stage_mondays

TIERS = ("A", "B", "C")


@dataclasses.dataclass(frozen=True)
class Score:
    """One team's place in a ranking. ``sharpe_rank``, ``worst_fold_rank`` and ``max_dd_rank`` are
    the 2x rank keys (the Sharpes rounded); ``positive_folds``, ``sharpe_1x`` and ``cagr_1x`` are
    1x; ``dsr`` is the probability of the 1x run's deflated Sharpe when one was filed with it.
    ``reason`` says why a team is not tier A (empty for tier A)."""

    team: str
    candidate_sha: str
    tier: Literal["A", "B", "C"]
    sharpe_rank: float
    worst_fold_rank: float
    max_dd_rank: float
    positive_folds: int
    sharpe_1x: float
    cagr_1x: float
    dsr: float | None
    reason: str

    def __post_init__(self) -> None:
        for name in ("team", "candidate_sha"):
            if not (isinstance(getattr(self, name), str) and getattr(self, name)):
                raise ValueError(f"Score.{name} must be a non-empty string")
        if self.tier not in TIERS:
            raise ValueError(f"Score.tier must be one of {TIERS}, got {self.tier!r}")
        for name in ("sharpe_rank", "worst_fold_rank", "max_dd_rank", "sharpe_1x", "cagr_1x"):
            _finite(getattr(self, name), f"Score.{name}")
        count = self.positive_folds
        if not (isinstance(count, int) and not isinstance(count, bool) and count >= 0):
            raise ValueError(f"Score.positive_folds must be a count, got {count!r}")
        if self.dsr is not None:
            _probability(self.dsr, "Score.dsr")
        if not isinstance(self.reason, str):
            raise ValueError(f"Score.reason must be a string, got {self.reason!r}")

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def score(
    team: str,
    candidate_sha: str,
    sum_1x: Mapping,
    sum_2x: Mapping,
    *,
    stage: Stage,
    integrity_ok: bool,
    ruined: bool,
    invalid_fraction: float | None = None,
) -> Score:
    """Score one team from the ``metrics.summary`` of its full-stage run at 1x and at 2x costs.

    ``stage`` is IS or the holdout, the stages scored by fold. Each summary must be of that stage,
    at the policy's fold (1x) or rank (2x) multiplier, and of the whole stage: every fold whole
    and one decision per stage Monday, since a dropped Monday would shrink the invalid-week
    denominator. A partial run is refused rather than scored.

    - The invalid weeks are the summaries' own, and the two must agree (books never depend on
      costs). ``invalid_fraction`` is optional and is never trusted over them: a caller value that
      differs from the summaries' fraction is refused.
    - ``ruined`` is the caller's ruin flag; a summary that reports a ruined run is ruin too.
    - ``dsr`` is the ``probability`` of the ``metrics.deflated_sharpe`` record the caller filed in
      ``sum_1x["dsr"]`` (it needs the witnessed trial count, which a summary cannot know). The
      record must be of the 1x summary's own returns. Without one, ``dsr`` is ``None``.
    """

    stage = Stage(stage)
    need = _min_positive_folds(stage)
    folds = fold_bounds(stage)
    days = [(end - start) // pd.Timedelta(days=1) for start, end in folds]
    weeks = len(stage_mondays(stage))
    scoring = POLICY.scoring
    _check_summary(sum_1x, "sum_1x", stage, scoring.fold_cost_multiplier, days, weeks)
    _check_summary(sum_2x, "sum_2x", stage, scoring.rank_cost_multiplier, days, weeks)
    if not isinstance(integrity_ok, bool):
        raise TypeError(f"integrity_ok must be a bool, got {integrity_ok!r}")
    if not isinstance(ruined, bool):
        raise TypeError(f"ruined must be a bool, got {ruined!r}")
    invalid = sum_1x["invalid_weeks"]
    if sum_2x["invalid_weeks"] != invalid:
        raise ValueError(
            f"the 1x summary has {invalid} invalid weeks and the 2x summary "
            f"{sum_2x['invalid_weeks']}: one stream of books serves both multipliers"
        )
    fraction = sum_1x["invalid_fraction"]
    if invalid_fraction is not None and (
        isinstance(invalid_fraction, bool) or invalid_fraction != fraction
    ):
        raise ValueError(
            f"invalid_fraction {invalid_fraction!r} is not the summaries' {fraction!r}: the "
            "summaries are the record of the run's weeks"
        )

    positive = metrics.positive_folds(sum_1x["fold_sharpes"])
    causes = []
    if ruined or sum_1x.get("ruined", False) or sum_2x.get("ruined", False):
        causes.append("ruin")
    if not integrity_ok:
        causes.append("strategy-linked integrity failure")
    limit = POLICY.runtime.max_invalid_week_fraction
    if stage is not Stage.IS and fraction > limit:  # the holdout and every later stage
        causes.append(f"{invalid} of {weeks} weeks invalid ({fraction:.2%}), more than {limit:.0%}")
    if causes:
        tier, reason = "C", "; ".join(causes)
    elif positive < need:
        tier = "B"
        reason = (
            f"{positive} of {len(folds)} {stage.value} folds have a positive 1x Sharpe; "
            f"tier A needs {need}"
        )
    else:
        tier, reason = "A", ""

    decimals = scoring.sharpe_decimals
    dsr = _dsr_probability(sum_1x)
    return Score(
        team=team,
        candidate_sha=candidate_sha,
        tier=tier,
        sharpe_rank=_rounded(sum_2x["sharpe"], decimals),
        worst_fold_rank=_rounded(min(sum_2x["fold_sharpes"]), decimals),
        max_dd_rank=float(sum_2x["max_dd"]),
        positive_folds=positive,
        sharpe_1x=float(sum_1x["sharpe"]),
        cagr_1x=float(sum_1x["cagr"]),
        dsr=dsr,
        reason=reason,
    )


def rank(scores: Sequence[Score]) -> list[Score]:
    """The ranking: ``(tier, -sharpe_rank, -worst_fold_rank, max_dd_rank, candidate_sha)``.

    The team name is a last key that only separates two teams with the same candidate hash (an
    exact duplicate), so the order never depends on the input order.
    """

    scores = list(scores)
    seen: set[str] = set()
    for item in scores:
        if item.team in seen:
            raise ValueError(f"{item.team} has two scores in one ranking")
        seen.add(item.team)
    return sorted(scores, key=_rank_key)


def select_finalists(
    ranked: Sequence[Score],
    near_duplicate: Callable[[str, str], bool],
    *,
    k: int,
    ineligible: Collection[str] = (),
) -> list[Score]:
    """Walk the ranking and keep up to ``k`` finalists.

    A tier C team is skipped, and so is a team that near-duplicates a finalist already chosen
    (``near_duplicate(team, finalist)``); a team resembling only a skipped team stays eligible.
    A team of ``ineligible`` is skipped too: one whose books near-duplicate a reference book or a
    degenerate probe (ruling R-REFERENCE-CLONE) -- reproducing a reference adds nothing the
    reference does not already show. With fewer than ``k`` eligible teams the quorum is however
    many there are.
    """

    if not (isinstance(k, int) and not isinstance(k, bool) and k >= 1):
        raise ValueError(f"k must be a positive integer, got {k!r}")
    ranked = list(ranked)
    if ranked != rank(ranked):
        raise ValueError("select_finalists walks a ranking: pass the list rank() returned")
    if isinstance(ineligible, str):
        raise TypeError("ineligible is a collection of team names, not one string")
    skipped = set(ineligible)
    chosen: list[Score] = []
    for candidate in ranked:
        if len(chosen) == k:
            break
        if candidate.tier == "C" or candidate.team in skipped:
            continue
        if any(near_duplicate(candidate.team, finalist.team) for finalist in chosen):
            continue
        chosen.append(candidate)
    return chosen


# --------------------------------------------------------------------------------------------------
# helpers


def _rank_key(item: Score) -> tuple:
    return (
        item.tier,
        -item.sharpe_rank,
        -item.worst_fold_rank,
        item.max_dd_rank,
        item.candidate_sha,
        item.team,
    )


def _min_positive_folds(stage: Stage) -> int:
    if stage is Stage.IS:
        return POLICY.scoring.is_min_positive_folds
    if stage is Stage.HOLDOUT:
        return POLICY.scoring.holdout_min_positive_folds
    raise ValueError(f"the {stage.value} stage has no folds: only IS and the holdout are scored")


def _check_summary(
    summary: Mapping, name: str, stage: Stage, multiplier: float, days: list[int], weeks: int
) -> None:
    """Refuse a summary that is not of a whole ``stage`` run at ``multiplier``: ``days`` per fold
    and one decision for each of the stage's ``weeks`` Mondays."""

    if not isinstance(summary, Mapping):
        raise TypeError(f"{name} must be a metrics.summary mapping, got {type(summary).__name__}")
    if summary.get("stage") != stage.value:
        raise ValueError(f"{name} is a summary of stage {summary.get('stage')!r}, not {stage}")
    if summary.get("cost_multiplier") != multiplier:
        raise ValueError(
            f"{name} must be the run at cost multiplier {multiplier}, got "
            f"{summary.get('cost_multiplier')!r}"
        )
    for key in ("sharpe", "cagr", "max_dd"):
        _finite(summary.get(key), f"{name}['{key}']")
    if not isinstance(summary.get("ruined", False), bool):
        raise ValueError(f"{name}['ruined'] must be a bool, got {summary.get('ruined')!r}")
    sharpes = summary.get("fold_sharpes")
    if not isinstance(sharpes, Sequence) or len(sharpes) != len(days):
        raise ValueError(f"{name} must carry one Sharpe per {stage} fold ({len(days)})")
    for value in sharpes:
        _finite(value, f"{name} fold Sharpe")
    if list(summary.get("fold_days", ())) != days:
        raise ValueError(
            f"{name} covers {summary.get('fold_days')!r} days of the {stage} folds, not the whole "
            f"folds {days}: a partial run cannot be scored"
        )
    count = summary.get("positive_folds")
    if count is not None and count != metrics.positive_folds(sharpes):
        raise ValueError(f"{name} reports {count} positive folds; its fold Sharpes say otherwise")
    if summary.get("weeks") != weeks:
        raise ValueError(
            f"{name} counts {summary.get('weeks')!r} decisions, not the {weeks} {stage} Mondays: a "
            "run with a dropped Monday cannot be scored"
        )
    invalid = summary.get("invalid_weeks")
    if isinstance(invalid, bool) or not isinstance(invalid, int) or not 0 <= invalid <= weeks:
        raise ValueError(f"{name}['invalid_weeks'] must be a count of weeks, got {invalid!r}")
    if summary.get("invalid_fraction") != invalid / weeks:
        raise ValueError(
            f"{name}['invalid_fraction'] {summary.get('invalid_fraction')!r} is not its "
            f"{invalid} invalid of {weeks} weeks"
        )


def _dsr_probability(summary: Mapping) -> float | None:
    """The probability of the ``metrics.deflated_sharpe`` record filed in a 1x summary, after
    checking the record is of that summary's own returns (its observed Sharpe and day count)."""

    record = summary.get("dsr")
    if record is None:
        return None
    if not isinstance(record, Mapping):
        raise ValueError(
            f"sum_1x['dsr'] must be the metrics.deflated_sharpe record, got {type(record).__name__}"
        )
    probability = record.get("probability")
    _probability(probability, "sum_1x['dsr']['probability']")
    same_sharpe = record.get("observed_sharpe_annualised") == summary["sharpe"]
    same_days = record.get("observations") == summary.get("days")
    if not (same_sharpe and same_days):
        raise ValueError(
            "sum_1x['dsr'] was not computed on the 1x summary's returns: its observed Sharpe "
            f"{record.get('observed_sharpe_annualised')!r} over {record.get('observations')!r} "
            f"days is not the summary's {summary['sharpe']!r} over {summary.get('days')!r}"
        )
    return float(probability)  # type: ignore[arg-type]


def _rounded(value: float, decimals: int) -> float:
    """``value`` rounded to ``decimals``, with a rounded -0.0 read as 0.0."""

    return round(float(value), decimals) + 0.0


def _finite(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")


def _probability(value: object, name: str) -> None:
    _finite(value, name)
    if not 0.0 <= float(value) <= 1.0:  # type: ignore[arg-type]
        raise ValueError(f"{name} must be a probability in [0, 1], got {value!r}")


__all__ = ["TIERS", "Score", "rank", "score", "select_finalists"]
