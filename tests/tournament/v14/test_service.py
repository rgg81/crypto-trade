import hashlib

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v14.export import export_kit
from crypto_trade.tournament.v14.native import Dispatcher, RoundService
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.service import OrganizerService
from crypto_trade.tournament.v14.synthetic import fixture_design


def test_candidate_integrity_executes_both_costs_and_reuses_exact_receipts(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.service as module

    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    source = tmp_path / "source.py"
    source.write_text(
        "from t14sdk import Book\nclass Null:\n def decide(self,ctx): return Book(())\n"
        "def build_strategy(configuration): return Null()\n"
    )
    kit = tmp_path / "kit"
    export_kit(kit, design=design, synthetic=True)
    service = OrganizerService(
        design=design,
        store=store,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), sdk_package="t14sdk"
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
        "from t14sdk import Book, Position\n"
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

    def comparator_source(weight):
        # The host runs every control with the main configuration, so a control must differ in its
        # SOURCE. Bind the weight in the source rather than in a per-control configuration.
        return (
            "from t14sdk import Book, Position\n"
            "class OrganizerFixture:\n"
            f" def __init__(self): self.weight = {weight!r}\n"
            " def decide(self, ctx):\n"
            "  members = ctx.universe\n"
            "  if not members: return Book(())\n"
            "  return Book((Position(members[0].symbol, self.weight, .2),))\n"
            "def build_strategy(configuration): return OrganizerFixture()\n"
        )

    comparator_sources = {
        kind: comparator_source(settings["weight"])
        for kind, settings in comparator_configurations.items()
    }
    comparator_paths = {}
    for kind, text in comparator_sources.items():
        path = tmp_path / ("compare_" + kind + ".py")
        path.write_text(text)
        comparator_paths[kind] = path
    registration = dict(
        schema="top40-v14-mechanism-v1",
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
                        control=dict(
                            source=hashlib.sha256(comparator_sources[kind].encode()).hexdigest()
                        ),
                    )
                    for kind in comparator_sources
                ],
            )
        ],
    )
    design["calibration"] = "9" * 64
    design["evidence_policy"] = dict(
        schema="top40-v14-evidence-policy-v1",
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
            sdk_package="t14sdk",
            configuration={},
        ),
        root=tmp_path / "service",
        classification="synthetic",
    )
    service.admit("team-01", 1)
    arguments = dict(
        source=source,
        configuration=dict(weight=0.1),
        registration=registration,
        comparators={
            kind: dict(source=path) for kind, path in comparator_paths.items()
        },
        robustness=[
            dict(source=source, configuration=dict(weight=weight))
            for weight in (0.08, 0.09, 0.11, 0.12)
        ],
    )
    with pytest.raises(ValueError, match="never been replayed on the training window"):
        service.evaluate("team-01", 1, **arguments)

    simulation = service.simulate("team-01", 1, source, dict(weight=0.1))
    assert simulation["evidence_scope"] == "training_only"
    assert simulation["diagnostics"]["books"]["decisions"] > 0
    assert simulation["diagnostics"]["fills"]["total"] > 0
    assert "generalization" not in simulation
    # the receipt is keyed by the exact bytes, so a different configuration is a different run
    assert service.simulate("team-01", 1, source, dict(weight=0.1)) == simulation

    # The RPC boundary sends source TEXT, and the snapshot layer opens a path. A direct call
    # with a Path cannot catch that, which is how a rehearsal round was lost to
    # organizer_incident: os.open() received the whole file as a filename.
    native = RoundService(service, 1)
    over_the_wire = Dispatcher(native, "team-01").operation(
        dict(operation="simulate", source=source.read_text(), configuration=dict(weight=0.1))
    )
    assert over_the_wire == simulation

    result = service.evaluate("team-01", 1, **arguments)
    assert result["eligible_for_outer"] is False
    assert result["mechanism"]["reviews"]["economic"]["status"] == "not_run"
    # the fixture's folds run one week each, so a 24-hour horizon yields seven observations
    assert result["mechanism"]["comparisons"]["ablation"]["observations"] == 7
    assert result["all_distinct_configurations_counted"]
    assert not result["launch_authority"] and not result["statistical_eligibility"]
    with service.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM tickets WHERE status='complete'").fetchone()[0] == 8
        assert db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == "complete"
    with pytest.raises(BudgetExceeded, match="economic, generalization and stress"):
        service.freeze("team-01", 1, result["identity"])


def test_a_main_that_fails_its_own_gates_skips_the_other_seven_replays(tmp_path, monkeypatch):
    """Fail fast: an ineligible candidate must not consume the round.

    Eight replays cost about an hour, and seven of them judge a candidate the main has already
    disqualified: a failed main can never become eligible whatever the comparators say. Every
    round of release f48cdacd spent its whole clock on one failing candidate, so the team never
    got a second attempt inside the same 90 minutes.
    """
    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    source = tmp_path / "source.py"
    source.write_text(
        "from t14sdk import Book, Position\n"
        "class Fixture:\n"
        " def __init__(self, weight): self.weight = weight\n"
        " def decide(self, ctx):\n"
        "  members = ctx.universe\n"
        "  if not members: return Book(())\n"
        "  return Book((Position(members[0].symbol, self.weight, .2),))\n"
        "def build_strategy(configuration): return Fixture(configuration['weight'])\n"
    )
    period = {name: design["evaluation"]["folds"][0][name] for name in ("start", "end")}
    settings = dict(
        method="stationary_paired_mean", samples=100, block_observations=1, alpha=0.1, seed=13
    )
    control_sources = {
        kind: (
            "from t14sdk import Book, Position\n"
            "class Fixture:\n"
            f" def __init__(self): self.weight = {weight!r}\n"
            " def decide(self, ctx):\n"
            "  members = ctx.universe\n"
            "  if not members: return Book(())\n"
            "  return Book((Position(members[0].symbol, self.weight, .2),))\n"
            "def build_strategy(configuration): return Fixture()\n"
        )
        for kind, weight in dict(ablation=0.0, simple=0.05, negative=-0.1).items()
    }
    control_paths = {}
    for kind, text in control_sources.items():
        path = tmp_path / ("compare_" + kind + ".py")
        path.write_text(text)
        control_paths[kind] = path
    registration = dict(
        schema="top40-v14-mechanism-v1",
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
                        control=dict(
                            source=hashlib.sha256(control_sources[kind].encode()).hexdigest()
                        ),
                    )
                    for kind in control_sources
                ],
            )
        ],
    )
    design["calibration"] = "9" * 64
    design["evidence_policy"] = dict(
        schema="top40-v14-evidence-policy-v1",
        minimum_effects=dict(mean_net_return=0.001),
        maximum_relative_risk_difference=0.05,
        authorized_periods=[dict(stage="training", period=period)],
        uncertainty=settings,
        required_comparisons=["ablation", "simple", "negative"],
        cost_multipliers=[1.0],
        support_policy=dict(
            method="pooled_chronological_training_oof", minimum_positive_fold_fraction=0.625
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
            sdk_package="t14sdk",
            configuration={},
        ),
        root=tmp_path / "service",
        classification="synthetic",
    )
    service.admit("team-01", 1)

    # the pair must already have a simulation receipt, or evaluate refuses before any replay
    main = service._snapshot(source, dict(weight=0.1))
    receipt = service.root / "simulations" / "team-01" / (service._simulation_key(main) + ".json")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text("{}")

    replayed = []

    def failing_main(self, team, number, bundle, kind):
        replayed.append(kind)
        # the real _replay opens and closes the ticket; the fail-fast contract needs the main
        # ticket complete so the plan can be closed with only its main measured
        identity = self._identity(team, bundle)
        self.ledger.begin_configuration(team, number, identity, kind)
        self.ledger.finish_configuration(team, number, identity, status="complete", result_sha256="a" * 64)
        directory = self.root / "runs" / kind
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "report.json").write_text("{}")
        return directory, dict(identity="x" * 64, binding={}, numerical_status="failed")

    monkeypatch.setattr(type(service), "_replay", failing_main)

    report = service.evaluate(
        "team-01",
        1,
        source=source,
        configuration=dict(weight=0.1),
        registration=registration,
        comparators={kind: dict(source=path) for kind, path in control_paths.items()},
        robustness=[
            dict(source=source, configuration=dict(weight=weight))
            for weight in (0.08, 0.09, 0.11, 0.12)
        ],
    )

    assert replayed == ["main"], "a failed main must stop the other seven replays"
    assert report["mechanism"]["status"] == "not_run"
    assert report["eligible_for_outer"] is False
    assert report["robustness"] == {}
    assert report["package"]["comparisons"] == []
