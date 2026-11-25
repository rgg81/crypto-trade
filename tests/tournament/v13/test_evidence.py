"""Synthetic organizer fixtures; none is an authorized participant strategy or measurement."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v13.evidence import (
    _root,
    assess_evidence,
    commit_registration,
    run_comparison,
    run_review,
    validate_registration,
)


def test_synthetic_registry_cannot_write_actual_state_or_paper_namespaces(monkeypatch):
    from pathlib import Path

    import crypto_trade.tournament.v13.evidence as module

    monkeypatch.setattr(module, "ROOT", Path("/separate-v13-organizer"))
    for suffix in ("state/top40v13/team", "tournament/top40-v13/private/release"):
        with pytest.raises(ValueError, match="guarded evidence roots"):
            _root(module.ROOT / suffix, classification="synthetic")
    assert (
        _root(
            module.ROOT / "tournament/top40-v13/private/canaries/example",
            classification="synthetic",
        ).name
        == "example"
    )


@pytest.fixture
def context():
    return dict(
        design="1" * 64,
        source="2" * 64,
        configuration="3" * 64,
        data="4" * 64,
        implementation="5" * 64,
        classification="synthetic",
    )


@pytest.fixture
def registration():
    return dict(
        schema="top40-v13-mechanism-v1",
        mechanism=dict(
            compensation="Hypothetical constrained inventory premium.",
            constraint="Synthetic inventory constraint.",
            observables=["lagged returns"],
            costs="All comparison returns include registered fills and funding.",
            failure_regimes=["The premium reverses."],
        ),
        components=[
            dict(
                id="forecast",
                kind="forecast",
                claim="Synthetic positive return prediction.",
                essential=True,
                control="forecast.enabled",
                prediction=dict(
                    metric="mean_net_return",
                    direction="increase",
                    minimum_effect=0.001,
                    outcome_horizon_hours=24,
                    minimum_information_lag_hours=1,
                ),
                falsifier="Matched 24-hour comparisons show an upper effect bound below 0.001.",
                tests=[
                    dict(
                        id=kind,
                        kind=kind,
                        stage="training",
                        cost_multiplier=1.0,
                        control=dict(source="2" * 64, configuration=str(6 + index) * 64),
                        period=dict(start="2024-01-01T00:00:00Z", end="2024-01-05T00:00:00Z"),
                        risk_metric="return_volatility",
                        maximum_relative_risk_difference=0.05,
                        uncertainty=dict(
                            method="stationary_paired_mean",
                            samples=100,
                            block_observations=1,
                            alpha=0.1,
                            seed=13,
                        ),
                    )
                    for index, kind in enumerate(("ablation", "simple", "negative"))
                ],
            )
        ],
    )


def evidence_policy(registration):
    tests = [test for component in registration["components"] for test in component["tests"]]
    return dict(
        schema="top40-v13-evidence-policy-v1",
        minimum_effects={
            component["prediction"]["metric"]: 0.001 for component in registration["components"]
        },
        maximum_relative_risk_difference=0.05,
        authorized_periods=[dict(stage=tests[0]["stage"], period=tests[0]["period"])],
        uncertainty=copy.deepcopy(tests[0]["uncertainty"]),
        required_comparisons=["ablation", "simple", "negative"],
        cost_multipliers=[1.0],
        support_policy=dict(
            method="pooled_chronological_training_oof", minimum_positive_fold_fraction=0.75
        ),
        calibration="9" * 64,
    )


def comparison(registration, context, identity, *, difference=0.005, risk=1.0):
    test = next(
        test
        for component in registration["components"]
        for test in component["tests"]
        if test["id"] == identity
    )
    component = next(
        component for component in registration["components"] if test in component["tests"]
    )
    start = datetime.fromisoformat(test["period"]["start"].replace("Z", "+00:00"))
    observations = []
    for day in range(4):
        at = start + timedelta(days=day)
        control = 0.01 + 0.0001 * day if component["kind"] == "risk_control" else 0.0001 * day
        observations.append(
            dict(
                main=difference + control,
                control=control,
                main_risk=risk,
                control_risk=1.0,
                information_at=(at - timedelta(hours=1)).isoformat(),
                decision_at=at.isoformat(),
                outcome_start=at.isoformat(),
                outcome_end=(at + timedelta(days=1)).isoformat(),
            )
        )
    return dict(
        schema="top40-v13-component-comparison-v1",
        binding=context,
        registration=digest(registration),
        comparison=identity,
        metric=component["prediction"]["metric"],
        risk_metric=test["risk_metric"],
        stage=test["stage"],
        period=test["period"],
        cost_multiplier=test["cost_multiplier"],
        main_source=context["source"],
        main_configuration=context["configuration"],
        control_source=test["control"]["source"],
        control_configuration=test["control"]["configuration"],
        observations=observations,
    )


def review(registration, context, kind, *, status="passed"):
    return dict(
        schema="top40-v13-evidence-review-v1",
        binding=context,
        registration=digest(registration),
        kind=kind,
        status=status,
        findings=[] if status == "passed" else ["Synthetic unresolved finding."],
        components={
            component["id"]: "Checked synthetic observable and active control."
            for component in registration["components"]
        },
        reviewer=dict(model="gpt-6.1-sol", reasoning_effort="max"),
    )


def execute(root, registration, context, *, differences=None, risks=None, reviews=True):
    commit_registration(registration, root, binding=context, policy=evidence_policy(registration))
    for component in registration["components"]:
        for test in component["tests"]:
            identity = test["id"]
            run_comparison(
                root,
                identity,
                lambda committed, identity=identity: comparison(
                    committed,
                    context,
                    identity,
                    difference=(differences or {}).get(identity, 0.005),
                    risk=(risks or {}).get(identity, 1.0),
                ),
                binding=context,
            )
    if reviews:
        for kind in ("economic", "controls"):
            run_review(
                root,
                kind,
                lambda committed, kind=kind: review(committed, context, kind),
                binding=context,
            )
    return dict(
        schema="top40-v13-evidence-package-v1",
        binding=context,
        registration=digest(registration),
        comparisons=[
            test["id"] for component in registration["components"] for test in component["tests"]
        ],
        reviews=["economic", "controls"] if reviews else [],
    )


def assess(root, registration, context, package):
    policy = json.loads((root / "registration.json").read_text())["policy"]
    return assess_evidence(
        registration, package, binding=context | {"registry": str(root), "policy": policy}
    )


def test_host_executed_paired_evidence_passes_without_launch_authority(
    tmp_path, registration, context
):
    root = tmp_path / "evidence"
    package = execute(root, registration, context)
    result = assess(root, registration, context, package)
    assert result["eligibility"] is True
    assert result["comparisons"]["simple"]["effect"] == pytest.approx(0.005)
    assert result["components"]["forecast"]["conclusion"] == "supported"
    assert result["evidence_class"] == "organizer_synthetic"
    assert not result["launch_authority"] and not result["independent_market_confirmation"]


@pytest.mark.parametrize("change", ["story", "source", "timing"])
def test_registration_cannot_be_changed_after_first_commit(tmp_path, registration, context, change):
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context)
    if change == "story":
        registration["mechanism"]["compensation"] = "A newly invented story."
    elif change == "source":
        context["source"] = "6" * 64
    else:
        registration["components"][0]["prediction"]["outcome_horizon_hours"] = 12
    with pytest.raises(ValueError, match="cannot change"):
        commit_registration(
            registration, root, binding=context, policy=evidence_policy(registration)
        )


@pytest.mark.parametrize("defect", ["no_essential", "no_negative", "wrong_endpoint", "zero_effect"])
def test_registration_requires_consequential_predictions(registration, defect):
    component = registration["components"][0]
    if defect == "no_essential":
        component["essential"] = False
    elif defect == "no_negative":
        component["tests"].pop()
    elif defect == "wrong_endpoint":
        component["prediction"]["metric"] = "maximum_drawdown"
    else:
        component["prediction"]["minimum_effect"] = 0
    with pytest.raises(ValueError):
        validate_registration(registration)


@pytest.mark.parametrize("difference,conclusion", [(0.0, "unsupported"), (0.001, "inconclusive")])
def test_essential_contrary_or_inconclusive_evidence_blocks(
    tmp_path,
    registration,
    context,
    difference,
    conclusion,
):
    root = tmp_path / "evidence"
    package = execute(root, registration, context, differences={"negative": difference})
    if conclusion == "inconclusive":
        # A deterministic interval exactly at the effect size is supported; vary paired effects.
        root = tmp_path / "uncertain"
        commit_registration(
            registration, root, binding=context, policy=evidence_policy(registration)
        )
        for identity in ("ablation", "simple", "negative"):

            def runner(committed, identity=identity):
                result = comparison(committed, context, identity)
                if identity == "negative":
                    for row, effect in zip(result["observations"], [-0.01, 0.01, -0.01, 0.01]):
                        row["main"] = row["control"] + effect
                return result

            run_comparison(root, identity, runner, binding=context)
        for kind in ("economic", "controls"):
            run_review(
                root,
                kind,
                lambda committed, kind=kind: review(committed, context, kind),
                binding=context,
            )
    result = assess(root, registration, context, package)
    assert result["comparisons"]["negative"]["conclusion"] == conclusion
    assert result["eligibility"] is False


def test_claimed_risk_match_is_recomputed_and_blocks(tmp_path, registration, context):
    root = tmp_path / "evidence"
    package = execute(root, registration, context, risks={"simple": 2.0})
    result = assess(root, registration, context, package)
    assert result["comparisons"]["simple"]["risk_match_failures"] == 4
    assert result["components"]["forecast"]["conclusion"] == "inconclusive"
    assert result["eligibility"] is False


def test_package_cannot_supply_scalar_effect_or_hide_missing_review(
    tmp_path, registration, context
):
    root = tmp_path / "evidence"
    package = execute(root, registration, context, reviews=False)
    result = assess(root, registration, context, package)
    assert result["reviews"]["economic"]["status"] == "not_run"
    assert result["eligibility"] is False
    package["effect_interval"] = [0.01, 0.02]
    with pytest.raises(ValueError):
        assess(root, registration, context, package)


def test_unexecuted_package_cannot_create_organizer_authority(tmp_path, registration, context):
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context, policy=evidence_policy(registration))
    package = dict(
        schema="top40-v13-evidence-package-v1",
        binding=context,
        registration=digest(registration),
        comparisons=["ablation", "simple", "negative"],
        reviews=["economic", "controls"],
    )
    result = assess(root, registration, context, package)
    assert all(v["status"] == "not_run" for v in result["comparisons"].values())
    assert not result["eligibility"]


@pytest.mark.parametrize("defect", ["future_information", "wrong_horizon", "overlap", "nan"])
def test_actual_observation_causality_and_finiteness_are_checked(
    tmp_path,
    registration,
    context,
    defect,
):
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context, policy=evidence_policy(registration))

    def runner(committed):
        result = comparison(committed, context, "simple")
        row = result["observations"][0]
        if defect == "future_information":
            row["information_at"] = "2024-01-03T00:00:00Z"
        elif defect == "wrong_horizon":
            row["outcome_end"] = "2024-01-01T12:00:00Z"
        elif defect == "overlap":
            result["observations"][1] = copy.deepcopy(row)
        else:
            row["main"] = float("nan")
        return result

    with pytest.raises(ValueError):
        run_comparison(root, "simple", runner, binding=context)
    assert (root / "comparisons/simple-started.json").exists()
    assert not (root / "comparisons/simple-receipt.json").exists()
    with pytest.raises(ValueError, match="cannot be overwritten"):
        run_comparison(
            root,
            "simple",
            lambda committed: comparison(committed, context, "simple"),
            binding=context,
        )


@pytest.mark.parametrize("defect", ["hash", "symlink", "hardlink", "parent_symlink", "clock"])
def test_published_artifact_integrity_and_preregistration_timing(
    tmp_path,
    registration,
    context,
    defect,
):
    root = tmp_path / "evidence"
    package = execute(root, registration, context)
    target = root / "comparisons/simple.json"
    if defect == "hash":
        target.chmod(0o600)
        value = json.loads(target.read_text())
        value["observations"][0]["main"] = 0.5
        target.write_text(json.dumps(value))
    elif defect == "symlink":
        other = root / "other.json"
        target.rename(other)
        target.symlink_to(other)
    elif defect == "hardlink":
        (root / "alias.json").hardlink_to(target)
    elif defect == "parent_symlink":
        directory = root / "comparisons"
        directory.rename(root / "elsewhere")
        directory.symlink_to(root / "elsewhere", target_is_directory=True)
    else:
        ledger = root / "registration.json"
        ledger.chmod(0o600)
        value = json.loads(ledger.read_text())
        value["committed_at"] = "2999-01-01T00:00:00Z"
        ledger.write_text(json.dumps(value))
    with pytest.raises((ValueError, OSError)):
        assess(root, registration, context, package)


def test_risk_control_requires_declared_downside_effect(tmp_path, registration, context):
    component = copy.deepcopy(registration["components"][0])
    component.update(id="hedge", kind="risk_control", control="hedge.enabled")
    component["prediction"].update(metric="mean_downside_squared_return", direction="decrease")
    for test in component["tests"]:
        test["id"] = "hedge-" + test["id"]
    registration["components"].append(component)
    root = tmp_path / "evidence"
    differences = {test["id"]: -0.005 for test in component["tests"]}
    package = execute(root, registration, context, differences=differences)
    result = assess(root, registration, context, package)
    assert result["components"]["hedge"]["conclusion"] == "supported"
    assert result["eligibility"]


@pytest.mark.parametrize("defect", ["effect", "risk", "uncertainty", "period", "same_control"])
def test_claimants_cannot_relax_organizer_evidence_policy(
    tmp_path,
    registration,
    context,
    defect,
):
    policy = evidence_policy(registration)
    component = registration["components"][0]
    if defect == "effect":
        component["prediction"]["minimum_effect"] = 1e-20
    elif defect == "risk":
        component["tests"][0]["maximum_relative_risk_difference"] = 1
    elif defect == "uncertainty":
        component["tests"][0]["uncertainty"]["alpha"] = 0.49
    elif defect == "period":
        component["tests"][0]["period"] = dict(
            start="2024-01-02T00:00:00Z",
            end="2024-01-05T00:00:00Z",
        )
    else:
        component["tests"][1]["control"] = copy.deepcopy(component["tests"][0]["control"])
    with pytest.raises(ValueError):
        commit_registration(registration, tmp_path / "evidence", binding=context, policy=policy)


def test_unfrozen_policy_prevents_execution(tmp_path, registration, context):
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context)
    with pytest.raises(ValueError, match="calibrated organizer evidence policy"):
        run_comparison(
            root,
            "simple",
            lambda committed: comparison(committed, context, "simple"),
            binding=context,
        )
    assert not (root / "comparisons/simple-started.json").exists()


@pytest.mark.parametrize("missing", [1, 3])
def test_incomplete_outcome_schedule_cannot_cherry_pick(tmp_path, registration, context, missing):
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context, policy=evidence_policy(registration))

    def runner(committed):
        result = comparison(committed, context, "simple")
        result["observations"].pop(missing)
        return result

    with pytest.raises(ValueError, match="coverage|chronology"):
        run_comparison(root, "simple", runner, binding=context)


def test_symlink_parent_cannot_write_outside_registry(tmp_path, registration, context):
    root = tmp_path / "evidence"
    outside = tmp_path / "outside"
    outside.mkdir()
    commit_registration(registration, root, binding=context, policy=evidence_policy(registration))
    (root / "comparisons").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        run_comparison(
            root,
            "simple",
            lambda committed: comparison(committed, context, "simple"),
            binding=context,
        )
    assert list(outside.iterdir()) == []


def test_pooled_oof_support_retains_contrary_fold_without_requiring_each_fold_significance(
    tmp_path,
    registration,
    context,
):
    component = registration["components"][0]
    originals = component["tests"]
    component["tests"] = []
    start = datetime(2024, 1, 1, tzinfo=UTC)
    periods = []
    for fold in range(4):
        period = dict(
            start=(start + timedelta(days=4 * fold)).isoformat(),
            end=(start + timedelta(days=4 * (fold + 1))).isoformat(),
        )
        periods.append(dict(stage="training", period=period))
        for original in originals:
            test = copy.deepcopy(original)
            test.update(id=original["id"] + "-" + str(fold), period=period)
            component["tests"].append(test)
    policy = evidence_policy(registration)
    policy["authorized_periods"] = periods
    root = tmp_path / "evidence"
    commit_registration(registration, root, binding=context, policy=policy)
    for test in component["tests"]:
        difference = -0.0001 if test["id"].endswith("-3") else 0.005
        run_comparison(
            root,
            test["id"],
            lambda committed, test=test, difference=difference: comparison(
                committed, context, test["id"], difference=difference
            ),
            binding=context,
        )
    for kind in ("economic", "controls"):
        run_review(
            root,
            kind,
            lambda committed, kind=kind: review(committed, context, kind),
            binding=context,
        )
    package = dict(
        schema="top40-v13-evidence-package-v1",
        binding=context,
        registration=digest(registration),
        comparisons=[test["id"] for test in component["tests"]],
        reviews=["economic", "controls"],
    )
    result = assess(root, registration, context, package)
    assert result["comparisons"]["ablation-3"]["conclusion"] == "unsupported"
    pooled = result["components"]["forecast"]["pooled_comparisons"]["ablation@1x"]
    assert pooled["positive_fold_fraction"] == 0.75 and pooled["conclusion"] == "supported"
    assert result["eligibility"] is True
