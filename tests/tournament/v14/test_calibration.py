import copy
import json
from types import SimpleNamespace

import numpy as np
import pytest

from crypto_trade.tournament.v14.calibration import (
    _bootstrap_weights,
    _field_record,
    _summarize,
    bind_calibration,
    declare,
    execute,
    qualify_release,
    statistical_identity,
)
from crypto_trade.tournament.v14.generalization import grouped_mean_t, uncertainty
from crypto_trade.tournament.v14.synthetic import fixture_design


def test_count_matrix_matches_executed_estimator_and_location_shifts():
    settings = dict(alpha=0.1, bootstrap_samples=400, block_days=3, seed=13)
    values = np.random.Generator(np.random.PCG64(23)).normal(0, 0.005, 91)
    weights = _bootstrap_weights(len(values), settings)
    measured = np.quantile(weights @ values, settings["alpha"] / 8)
    exact = uncertainty(values, field_denominator=8, **settings)
    assert measured == pytest.approx(exact["mean_lower_bound"], abs=1e-17)
    shifted = uncertainty(values + 0.0002, field_denominator=8, **settings)
    assert measured + 0.0002 == pytest.approx(shifted["mean_lower_bound"], abs=1e-17)


def test_constant_synthetic_returns_cannot_acquire_an_infinite_passing_sharpe():
    plan = dict(
        effects_sharpe=[0, 1.5],
        cost_multipliers=[1.0, 2.0],
        daily_standard_deviation=0.005,
        doubled_cost_increment_daily=0.000025,
        thresholds=dict(minimum_mean_lower_bound=0),
        phase_gates=dict(holdout=dict(minimum_net_sharpe=0.75)),
        field_denominator=8,
        holdout_consistency=dict(blocks=8, block_weeks=13),
        grouped_mean_inference=dict(
            method="fixed_chronological_group_mean_t_v1", alpha=0.05, minimum_mean_lower_bound=0
        ),
    )
    record = _field_record(0, np.full((8, 728), 0.001), np.full(8, 0.001), plan)
    for effect in record["effects"]:
        for cell in effect["costs"]:
            assert cell["candidate_passes"] == [False] * 8
            assert cell["point_sharpes"] == [None] * 8


def test_error_bound_uses_normal_cost_necessary_gate_without_a_cost_monotonicity_assumption():
    plan = dict(
        experiments=2,
        effects_sharpe=[0],
        cost_multipliers=[1.0, 2.0],
        daily_standard_deviation=0.005,
        doubled_cost_increment_daily=0.000025,
        thresholds=dict(minimum_mean_lower_bound=0),
        phase_gates=dict(holdout=dict(minimum_net_sharpe=0.75)),
        rule=dict(simultaneous_null_confidence=0.95),
        field_denominator=8,
        holdout_consistency=dict(blocks=8, block_weeks=13),
        grouped_mean_inference=dict(
            method="fixed_chronological_group_mean_t_v1", alpha=0.05, minimum_mean_lower_bound=0
        ),
    )
    observations = 0.001 + np.tile(np.linspace(-0.001, 0.001, 728), (8, 1))
    raw = dict(
        regime="iid_independent",
        fields=[_field_record(i, observations, np.full(8, 0.00001), plan) for i in range(2)],
    )
    result = _summarize(raw, plan)["0"]
    assert result["probability"] == 1
    assert result["joint_cost_view_gate"]["probability"] == 0


def test_calibration_uses_the_actual_grouped_gate_and_rejects_a_positive_old_gate():
    design = fixture_design("a" * 64)
    plan = dict(
        effects_sharpe=[0],
        cost_multipliers=[1.0, 2.0],
        daily_standard_deviation=0.005,
        doubled_cost_increment_daily=0.000025,
        thresholds=design["evaluation"]["thresholds"],
        phase_gates=design["evaluation"]["phase_gates"],
        field_denominator=8,
        holdout_consistency=dict(blocks=8, block_weeks=13),
        grouped_mean_inference=dict(
            method="fixed_chronological_group_mean_t_v1", alpha=0.05, minimum_mean_lower_bound=0
        ),
    )
    values = np.repeat([0.004, *([0.0001] * 7)], 91)
    old = uncertainty(
        values, alpha=0.05, bootstrap_samples=1600, block_days=14, seed=131313, field_denominator=8
    )
    assert old["mean_lower_bound"] > 0 and values.mean() / values.std(ddof=1) > 0
    actual = grouped_mean_t(
        values,
        partition=plan["holdout_consistency"],
        rule=plan["grouped_mean_inference"],
        field_denominator=8,
    )
    assert actual["status"] == "failed" and actual["mean_lower_bound"] < 0
    record = _field_record(0, np.tile(values, (8, 1)), np.full(8, old["mean_lower_bound"]), plan)
    cell = record["effects"][0]["costs"][0]
    assert cell["grouped_mean_lower_bounds"] == pytest.approx([actual["mean_lower_bound"]] * 8)
    assert cell["candidate_passes"] == [False] * 8


def test_host_experiment_retains_complete_field_costs_power_and_honest_precision(tmp_path):
    design = fixture_design("a" * 64)
    root = tmp_path / "experiment"
    declare(root, design=design, experiments=2, maximum_seconds=20, synthetic=True)
    entry = execute(root, design=design)
    result = json.loads((root / "experiment.json").read_text())
    assert result["schema"] == "top40-v14-calibration-experiment-v3"
    assert not result["adaptive_pipeline_calibrated"]
    assert not result["full_admission_power_measured"]
    assert len(result["raw"]) == 3
    raw = json.loads((root / "iid_independent.json").read_text())
    assert len(raw["fields"]) == 2
    assert len(raw["fields"][0]["effects"]) == 5
    assert len(raw["fields"][0]["effects"][0]["costs"]) == 2
    raw["fields"][0]["effects"][0]["costs"][0]["candidate_passes"][0] ^= True
    with pytest.raises(ValueError, match="numerical measurements"):
        _summarize(raw, json.loads((root / "plan.json").read_text()))
    bound = bind_calibration(tmp_path / "bound", design=design, experiment=entry, synthetic=True)
    design["calibration"] = bound["sha256"]
    qualified = qualify_release(
        SimpleNamespace(design=design, synthetic=True, artifacts=dict(calibration=bound))
    )
    assert qualified["status"] == "failed"
    assert not qualified["checks"]["declared_precision"]
    assert qualified["scope"] == "frozen_field_evidence_gates"
    with pytest.raises(FileExistsError):
        execute(root, design=design)


def test_entropy_is_recorded_before_observations_and_streams_are_separate(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.calibration as module

    design = fixture_design("a" * 64)
    entropy = 123456789012345678901234567890
    monkeypatch.setattr(module.secrets, "randbits", lambda bits: entropy if bits == 128 else None)
    declare(tmp_path / "plan", design=design, experiments=2, synthetic=True)
    plan = json.loads((tmp_path / "plan/plan.json").read_text())
    assert plan["seed"] == entropy and not (tmp_path / "plan/started.json").exists()
    assert plan["random_streams"]["bootstrap"] == dict(algorithm="PCG64", seed=13, spawn_key=[])
    assert plan["random_streams"]["innovations"]["spawn_key_prefix"] == [1]
    assert plan["inference"]["seed"] == design["evaluation"]["inference"]["seed"]
    with pytest.raises(ValueError, match="fixture mode"):
        declare(tmp_path / "forbidden", design=design, seed=131313)


def test_actual_design_cannot_use_fixture_entropy_or_bind_a_fixture_experiment(
    tmp_path, monkeypatch
):
    from pathlib import Path

    import pandas as pd

    import crypto_trade.tournament.v14.calibration as module

    fixture = fixture_design("a" * 64)
    actual = copy.deepcopy(fixture)
    actual["data"]["evidence_class"] = "retrospective_screening"
    actual["execution"]["native_cli_version"] = "0.166.0"
    for phase, weeks in (("holdout", 104), ("catchup", 1)):
        start = pd.Timestamp(actual["calendar"][phase]["start"])
        if phase == "catchup":
            start = pd.Timestamp(actual["calendar"]["holdout"]["end"]) + pd.Timedelta(days=7)
        actual["calendar"][phase] = dict(
            start=start.isoformat(), end=(start + pd.Timedelta(weeks=weeks)).isoformat()
        )
    actual["data"]["coverage"]["end"] = actual["calendar"]["catchup"]["end"]
    actual["evaluation"]["holdout_consistency"].update(blocks=8, block_weeks=13)
    with pytest.raises(ValueError, match="fixture mode"):
        declare(tmp_path / "bypass", design=actual, synthetic=True, seed=1)
    with pytest.raises(ValueError, match="fresh unsearched"):
        declare(tmp_path / "selected-seed", design=actual, synthetic=False, seed=1)
    declare(tmp_path / "fixture", design=fixture, experiments=2, synthetic=True, seed=13)
    entry = execute(tmp_path / "fixture", design=fixture)
    # Path authentication is covered separately; isolate fixture promotion across this boundary.
    monkeypatch.setattr(
        "crypto_trade.tournament.v14.release.artifact", lambda entry, **_: Path(entry["path"])
    )
    with pytest.raises(ValueError, match="fixture mode"):
        module._validated_experiment(entry, design=actual, synthetic=False)
    plan = json.loads((tmp_path / "fixture/plan.json").read_text())
    for key, value in (
        ("schema", "top40-v14-calibration-plan-v1"),
        ("common_correlation", 0.1),
        ("field_denominator", 1),
    ):
        changed = copy.deepcopy(plan)
        changed[key] = value
        with pytest.raises(ValueError, match="current calibration declaration"):
            module._current_plan(changed, fixture, synthetic=True)


def test_only_new_market_identity_can_change_after_synthetic_plan(tmp_path):
    design = fixture_design("a" * 64)
    changed = copy.deepcopy(design)
    changed["data"]["identity"] = "b" * 64
    assert statistical_identity(changed) == statistical_identity(design)
    changed["evaluation"]["inference"]["block_days"] += 1
    assert statistical_identity(changed) != statistical_identity(design)
    root = tmp_path / "plan"
    declare(root, design=design, experiments=2, synthetic=True)
    with pytest.raises(ValueError, match="current calibration declaration"):
        execute(root, design=changed)
