import hashlib

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v13.export import export_kit
from crypto_trade.tournament.v13.runtime import ROOT
from crypto_trade.tournament.v13.service import OrganizerService
from crypto_trade.tournament.v13.synthetic import fixture_design


def test_candidate_integrity_executes_both_costs_and_reuses_exact_receipts(tmp_path, monkeypatch):
    import crypto_trade.tournament.v13.service as module

    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    source = tmp_path / "source.py"
    source.write_text(
        "from t13sdk import Book\nclass Null:\n def decide(self,ctx): return Book(())\n"
        "def build_strategy(configuration): return Null()\n"
    )
    kit = tmp_path / "kit"
    export_kit(kit, design=design, synthetic=True)
    service = OrganizerService(
        design=design,
        store=store,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), sdk_package="t13sdk"
        ),
        root=tmp_path / "service",
        classification="synthetic",
    )
    service.admit("team-01", 1)
    bundle = service._snapshot(source, {})
    binding = service._binding(bundle)
    result = service._candidate_integrity("team-01", 1, bundle, binding)
    assert result["status"] == "passed" and result["actual_candidate"]
    assert len(result["costs"]) == 2 and all(row["passed"] for row in result["costs"])
    for row, cost in zip(result["costs"], (1.0, 2.0), strict=True):
        receipt, _ = module._read(service.root, row["path"])
        proof = receipt["proof"]
        assert proof["cost_multiplier"] == cost
        assert proof["source"] == binding["source"]
        assert proof["data"] == store.id
        assert all(proof["checks"].values())

    def no_replay(*args, **kwargs):
        raise AssertionError("verified integrity receipts must not be replayed")

    monkeypatch.setattr(module, "verify_strategy", no_replay)
    assert service._candidate_integrity("team-01", 1, bundle, binding) == result


def test_real_ticketed_service_uses_t13_paths_and_cannot_submit_incomplete_evidence(tmp_path):
    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    source = tmp_path / "source.py"
    source.write_text(
        "from t13sdk import Book, Position\n"
        "class OrganizerFixture:\n"
        " def __init__(self, weight): self.weight = weight\n"
        " def decide(self, ctx):\n"
        "  members = ctx.universe\n"
        "  if not members: return Book(())\n"
        "  return Book((Position(members[0].symbol, self.weight, .2),))\n"
        "def build_strategy(configuration): return OrganizerFixture(configuration['weight'])\n"
    )
    source_id = hashlib.sha256(source.read_bytes()).hexdigest()
    period = {name: design["evaluation"]["folds"][0][name] for name in ("start", "end")}
    settings = dict(
        method="stationary_paired_mean", samples=100, block_observations=1, alpha=0.1, seed=13
    )
    comparator_configurations = dict(
        ablation=dict(weight=0.0), simple=dict(weight=0.05), negative=dict(weight=-0.1)
    )
    registration = dict(
        schema="top40-v13-mechanism-v1",
        mechanism=dict(
            compensation="Synthetic placeholder premium.",
            constraint="Synthetic constraint.",
            observables=["causal trade prices"],
            costs="Measured account fees and funding.",
            failure_regimes=["Opposite trends"],
        ),
        components=[
            dict(
                id="forecast",
                kind="forecast",
                claim="Synthetic account return effect.",
                essential=True,
                control="weight",
                prediction=dict(
                    metric="mean_net_return",
                    direction="increase",
                    minimum_effect=0.001,
                    outcome_horizon_hours=24,
                    minimum_information_lag_hours=0,
                ),
                falsifier="Matched daily net effects do not clear the preregistered bound.",
                tests=[
                    dict(
                        id=kind,
                        kind=kind,
                        stage="training",
                        period=period,
                        cost_multiplier=1.0,
                        risk_metric="return_volatility",
                        maximum_relative_risk_difference=0.05,
                        uncertainty=settings,
                        control=dict(source=source_id, configuration=digest(configuration)),
                    )
                    for kind, configuration in comparator_configurations.items()
                ],
            )
        ],
    )
    design["calibration"] = "9" * 64
    design["evidence_policy"] = dict(
        schema="top40-v13-evidence-policy-v1",
        minimum_effects=dict(mean_net_return=0.001),
        maximum_relative_risk_difference=0.05,
        authorized_periods=[dict(stage="training", period=period)],
        uncertainty=settings,
        required_comparisons=["ablation", "simple", "negative"],
        cost_multipliers=[1.0],
        support_policy=dict(
            method="pooled_chronological_training_oof", minimum_positive_fold_fraction=0.75
        ),
        calibration="9" * 64,
    )
    kit = tmp_path / "kit"
    export_kit(kit, design=design, python=ROOT / ".venv/bin/python", synthetic=True)
    service = OrganizerService(
        design=design,
        store=store,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python",
            kit,
            "plain",
            cpus=(18,),
            sdk_package="t13sdk",
            configuration={},
        ),
        root=tmp_path / "service",
        classification="synthetic",
    )
    service.admit("team-01", 1)
    result = service.evaluate(
        "team-01",
        1,
        source,
        dict(weight=0.1),
        registration,
        comparators={
            kind: dict(source=source, configuration=configuration)
            for kind, configuration in comparator_configurations.items()
        },
        robustness=[
            dict(source=source, configuration=dict(weight=weight))
            for weight in (0.08, 0.09, 0.11, 0.12)
        ],
    )
    assert result["eligible_for_outer"] is False
    assert result["mechanism"]["reviews"]["economic"]["status"] == "not_run"
    assert result["mechanism"]["comparisons"]["ablation"]["observations"] == 14
    assert result["all_distinct_configurations_counted"]
    assert not result["launch_authority"] and not result["statistical_eligibility"]
    with service.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM tickets WHERE status='complete'").fetchone()[0] == 8
        assert db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == "complete"
    with pytest.raises(BudgetExceeded, match="economic, generalization and stress"):
        service.freeze("team-01", 1, result["identity"])
