"""Improvement 5: structural anti-overfitting.

V27 teams tuned lookback/tilt/vol-target to fit the development rally (team-07 changed vol_target at
round close just to clear a cost gate). V63 constrains overfitting structurally rather than by asking
teams to be disciplined:

- a cap on the number of tunable parameters (degrees of freedom);
- a registered economic prior before a parameter change is accepted — the change must name the
  mechanism it tests, not just raise a number;
- a confirming ablation: removing the claimed mechanism must reduce the measured effect, proving the
  mechanism pays rather than the number merely going up.

These are admission checks on a submission, applied before the book is measured for ranking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class OverfitBudget:
    """Starting points, to freeze before the field — not tuned per book."""

    max_tunable_params: int = 5
    min_ablation_effect_fraction: float = 0.5


def count_tunable_params(configuration: dict) -> int:
    """Count numeric/bool degrees of freedom, recursing into nested dicts and lists.

    A nested dict must not hide parameters from the cap — counting only top-level values let a team
    put all its degrees of freedom one level down and bypass the budget.

    V63 adversarial pass-1 F5: a string value is the same hiding trick one type down —
    ``{"recipe": "lookback=672,horizon=168,..."}`` carried eight degrees of freedom the old
    counter saw as zero. Numeric tokens embedded in strings are counted per occurrence. SOURCE
    numeric literals are deliberately NOT part of this budget: every strategy (including the
    reference template) expresses mechanics through constants, and charging them would flag the
    kit's own examples. The real search bound is the ticket budget times the two cost scenarios,
    with the deflated-Sharpe trial count applied at certification; this cap is the config surface.
    """

    _numeric_in_string = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")

    def count(value) -> int:
        if isinstance(value, bool):
            return 1
        if isinstance(value, (int, float)):
            return 1
        if isinstance(value, str):
            return len(_numeric_in_string.findall(value))
        if isinstance(value, dict):
            return sum(count(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return sum(count(item) for item in value)
        return 0

    return count(configuration)


def check_parameter_budget(configuration: dict, budget: OverfitBudget) -> dict:
    n = count_tunable_params(configuration)
    passed = n <= budget.max_tunable_params
    return dict(
        passed=passed,
        tunable_params=n,
        max_tunable_params=budget.max_tunable_params,
        reason=None if passed else f"{n} tunable parameters exceed the cap of {budget.max_tunable_params}",
    )


def check_registration(registration: dict) -> dict:
    """A submission must register an economic prior and a confirming ablation design."""

    failures = []
    prior = registration.get("economic_prior")
    if not isinstance(prior, str) or len(prior.strip()) < 20:
        failures.append("economic_prior: name the mechanism and why it should pay (>=20 chars)")
    ablation = registration.get("ablation")
    if not isinstance(ablation, dict) or not ablation.get("removes"):
        failures.append("ablation: declare what removing the mechanism changes ('removes')")
    if not isinstance(ablation, dict) or not ablation.get("prediction"):
        failures.append("ablation: declare the predicted direction of the effect when removed")
    return dict(passed=not failures, failures=failures)


def check_ablation_confirmation(
    main_effect: float, ablation_effect: float, budget: OverfitBudget
) -> dict:
    """Removing the mechanism must reduce the effect — the mechanism must actually pay.

    For a positive claimed effect, the ablated effect must drop to at most
    ``min_ablation_effect_fraction`` of the main effect. If removing the mechanism barely changes the
    result, the claimed mechanism is not what is paying, and the book is overfit noise.
    """

    if main_effect <= 0:
        return dict(
            passed=False, main_effect=main_effect, ablation_effect=ablation_effect,
            reason="no positive main effect to attribute",
        )
    threshold = budget.min_ablation_effect_fraction * main_effect
    passed = ablation_effect <= threshold
    return dict(
        passed=passed,
        main_effect=main_effect,
        ablation_effect=ablation_effect,
        max_allowed=threshold,
        reason=None if passed else (
            f"removing the mechanism left effect {ablation_effect:.6f} > {threshold:.6f}; "
            "the claimed mechanism is not what pays"
        ),
    )


def deflated_sharpe(sharpe: float, n_trials: int, *, years: float = 1.0) -> dict:
    """V63-B1 try-count deflation (Harvey–Liu style): the hurdle grows with the search.

    Under the null, the expected MAXIMUM t-statistic of ``n`` independent tried configurations grows
    like ``sqrt(2 ln n)``. A development Sharpe observed over ``years`` carries test statistic
    ``t = sharpe * sqrt(years)``; it survives deflation only when ``t`` clears the multiple-testing
    hurdle. This is a CERTIFICATION bar (deep-dive / Stage-2 leg screening), not an IS ladder gate:
    V58 law says no new unsatisfiable walls, but a claimed edge that is smaller than the book's own
    search noise is not an edge.

    ``n_trials`` is organizer-observable: graded configurations the team actually submitted. It is a
    LOWER bound (untracked local looks do not count), so the bar is deliberately generous.
    """
    import math

    n = max(int(n_trials), 1)
    t = float(sharpe) * math.sqrt(max(float(years), 1e-9))
    hurdle = math.sqrt(2.0 * math.log(n)) if n > 1 else 0.0
    return dict(
        n_trials=n,
        t_stat=round(t, 3),
        hurdle=round(hurdle, 3),
        survives=bool(t >= hurdle),
        margin=round(t - hurdle, 3),
    )


def admission(configuration: dict, registration: dict, budget: OverfitBudget) -> dict:
    """All structural anti-overfitting checks for a submission."""
    param = check_parameter_budget(configuration, budget)
    reg = check_registration(registration)
    failures = []
    if not param["passed"]:
        failures.append(param["reason"])
    failures.extend(reg["failures"])
    return dict(passed=not failures, parameter_budget=param, registration=reg, failures=failures)