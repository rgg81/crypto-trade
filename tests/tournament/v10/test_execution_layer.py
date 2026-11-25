import dataclasses
import hashlib
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.metrics import cagr, sharpe
from crypto_trade.tournament.v9.policy import POLICY as V9_POLICY
from crypto_trade.tournament.v9.qualification import Scenario, lower_confidence_bound
from crypto_trade.tournament.v9.statistics import stationary_mean_lower_bound
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v10.__main__ import main
from crypto_trade.tournament.v10.budgets import ResearchLedger
from crypto_trade.tournament.v10.export import export_kit
from crypto_trade.tournament.v10.paths import private_root
from crypto_trade.tournament.v10.plan import Plan
from crypto_trade.tournament.v10.policy import (
    ENGINE_POLICY,
    OuterPolicy,
    ResearchLimits,
    policy_identity,
    require_runtime,
)
from crypto_trade.tournament.v10.qualification import qualify_outer
from crypto_trade.tournament.v10.release import (
    ARTIFACTS,
    artifact,
    implementation_identity,
    load_release,
)
from crypto_trade.tournament.v10.selection import best_rounds
from crypto_trade.tournament.v10.service import OrganizerService


def evidence(proposal, values):
    plan = Plan.from_dict(proposal)
    index = pd.date_range(
        plan.outer[0].bounds[0], plan.outer[-1].bounds[1], freq="D", inclusive="left", unit="us"
    )
    daily = pd.Series(values, index=index, dtype=float)
    scenario = Scenario(
        float(np.prod(1 + daily) - 1), cagr(daily), 0.05, 1.0, 0.001, sharpe(daily), -0.01
    )
    return plan, daily, scenario


def gate(proposal, values, *, candidates=1):
    plan, daily, scenario = evidence(proposal, values)
    return qualify_outer(
        plan,
        OuterPolicy(14, 0.10, 0.0, bootstrap_samples=200),
        team="team-01",
        source_sha256="a" * 64,
        scenarios={1.0: scenario, 2.0: scenario},
        daily={1.0: daily, 2.0: daily},
        candidates=candidates,
        integrity_ok=True,
        provenance_ok=True,
    )


def test_high_pooled_return_cannot_override_failed_outer_evidence(proposal):
    result = gate(proposal, [0.01] * 14 + [-0.001] * 14)
    assert result["diagnostics"]["2x"]["growth"] > 0
    assert result["status"] == "ineligible"
    assert "2x:leave_best_block_out" in result["failures"]


def test_positive_outer_evidence_is_selection_not_final_qualification(proposal):
    result = gate(proposal, [0.001] * 28)
    assert result["status"] == "outer_selection_pass"
    assert result["final_evidence"] is False
    assert result["diagnostics"]["2x"]["leave_best_block_out_growth"] > 0


def test_outer_gate_requires_complete_paths_and_every_cost_scenario(proposal):
    plan, daily, scenario = evidence(proposal, [0.001] * 28)
    args = dict(
        team="team-01",
        source_sha256="a" * 64,
        scenarios={1.0: scenario, 2.0: scenario},
        daily={1.0: daily, 2.0: daily},
        candidates=1,
        integrity_ok=True,
        provenance_ok=True,
    )
    policy = OuterPolicy(14, 0.10, 0.0, bootstrap_samples=100)
    for change in (
        dict(daily={1.0: daily, 2.0: daily.iloc[:-1]}),
        dict(daily={1.0: daily, 2.0: daily.iloc[::-1]}),
        dict(scenarios={1.0: scenario}),
        dict(candidates=0),
        dict(scenarios={1.0: scenario, 2.0: dataclasses.replace(scenario, growth=0.9)}),
        dict(scenarios={1.0: scenario, 2.0: dataclasses.replace(scenario, cagr=99)}),
    ):
        with pytest.raises(ValueError):
            qualify_outer(plan, policy, **(args | change))
    failed = qualify_outer(plan, policy, **(args | dict(integrity_ok=False)))
    assert failed["status"] == "ineligible" and "integrity" in failed["failures"]


def test_stationary_mean_bound_preserves_the_existing_v9_rng_contract():
    values = np.random.default_rng(3).normal(0.001, 0.003, 364)
    rules = V9_POLICY.evidence
    direct = stationary_mean_lower_bound(
        values,
        alpha=rules.field_error / 3,
        samples=rules.bootstrap_samples,
        expected_block=rules.bootstrap_block_days,
        seed=rules.bootstrap_seed,
    )
    assert direct == lower_confidence_bound(values, 3)
    assert stationary_mean_lower_bound(
        values, alpha=0.05, samples=200, expected_block=14, seed=3
    ) >= stationary_mean_lower_bound(values, alpha=0.05 / 8, samples=200, expected_block=14, seed=3)


def ledger(tmp_path, *, clock=None, **limits):
    return ResearchLedger(
        tmp_path / "ledger",
        limits=ResearchLimits(**limits),
        binding={"organizer_fixture": "v10-only"},
        synthetic=True,
        now=(lambda: clock[0]) if clock else lambda: 100,
    )


def test_rounds_share_time_and_failed_configuration_ceilings(tmp_path):
    clock = [100]
    book = ledger(tmp_path, clock=clock, rounds=2, active_seconds=5, configurations=2)
    book.start("team-01", 1)
    book.begin_configuration("team-01", 1, "a" * 64, "main")
    book.finish_configuration("team-01", 1, "a" * 64, status="failed")
    clock[0] = 103
    book.close_round("team-01", 1)
    book.start("team-01", 2)
    book.begin_configuration("team-01", 2, "b" * 64, "main")
    book.finish_configuration("team-01", 2, "b" * 64, status="rejected")
    with pytest.raises(BudgetExceeded, match="ceiling"):
        book.begin_configuration("team-01", 2, "c" * 64, "main")
    clock[0] = 106
    with pytest.raises(BudgetExceeded, match="exhausted"):
        book.reserve_inference("team-01", 2, "too-late", input_bound=1, maximum_output=1)
    result = book.snapshot("team-01")
    assert result["active_seconds"] == 6
    assert result["status_counts"] == dict(failed=1, rejected=1)


def test_unknown_usage_survives_reopening_and_blocks_retries_and_new_rounds(tmp_path):
    book = ledger(tmp_path, rounds=2, tokens=20)
    book.start("team-01", 1)
    book.reserve_inference("team-01", 1, "original", input_bound=8, maximum_output=10)
    book.mark_unknown("original")
    reopened = ledger(tmp_path, rounds=2, tokens=20)
    with pytest.raises(BudgetExceeded, match="unknown"):
        reopened.start("team-01", 1)
    with pytest.raises(BudgetExceeded):
        reopened.close_round("team-01", 1)
    reopened.settle_inference("original", input_tokens=8, output_tokens=5)
    reopened.start("team-01", 1)
    with pytest.raises(BudgetExceeded, match="twice"):
        reopened.reserve_inference("team-01", 1, "original", input_bound=1, maximum_output=1)
    reopened.close_round("team-01", 1)
    reopened.start("team-01", 2)
    with pytest.raises(BudgetExceeded, match="ceiling"):
        reopened.reserve_inference("team-01", 2, "second", input_bound=1, maximum_output=7)
    result = reopened.snapshot("team-01")
    assert result["tokens_used"] == 13 and result["tokens_reserved"] == 0


def test_actual_overrun_is_recorded_and_prevents_further_inference(tmp_path):
    book = ledger(tmp_path, tokens=10)
    book.start("team-01", 1)
    book.reserve_inference("team-01", 1, "overrun", input_bound=2, maximum_output=2)
    book.settle_inference("overrun", input_tokens=8, output_tokens=8)
    assert book.snapshot("team-01")["tokens_used"] == 16
    with pytest.raises(BudgetExceeded, match="overrun"):
        book.reserve_inference("team-01", 1, "next", input_bound=1, maximum_output=1)
    with pytest.raises(ValueError, match="conflicting"):
        book.settle_inference("overrun", input_tokens=0, output_tokens=0)


def test_single_slot_and_immutable_ledger_bindings(tmp_path):
    book = ledger(tmp_path)
    book.start("team-01", 1)
    with pytest.raises(BudgetExceeded, match="slot"):
        book.start("team-02", 1)
    with pytest.raises(ValueError, match="binding changed"):
        ledger(tmp_path, tokens=20)


def test_research_cannot_reopen_after_the_complete_batch_freezes(tmp_path):
    book = ledger(tmp_path)
    with pytest.raises(BudgetExceeded, match="complete round history"):
        book.freeze_research()
    for team in ENGINE_POLICY.teams:
        book.start(team, 1)
        book.close_round(team, 1)
    book.freeze_research()
    assert book.frozen_candidates() == []
    with pytest.raises(BudgetExceeded, match="frozen"):
        book.start("team-01", 1)


def file_entry(path):
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def prepared_file(tmp_path, proposal, *, generation=None, kit=None):
    plan = Plan.from_dict(proposal)
    outer, limits = OuterPolicy(14, 0.10, 0.0, bootstrap_samples=100), ResearchLimits(rounds=2)
    artifacts = {}
    experiment = tmp_path / "experiment.json"
    experiment.write_text(json.dumps(dict(classification="organizer_synthetic_fixture")))
    for role in ARTIFACTS:
        path = tmp_path / f"{role}.json"
        if role == "calibration":
            value = dict(
                schema="top40-v10-training-calibration-v1",
                synthetic=True,
                outer_policy=outer.identity,
                training=proposal["training"],
                data=plan.data_sha256,
                evaluation_returns_used=False,
                method="organizer synthetic interface fixture only",
                experiment_artifacts=[file_entry(experiment)],
            )
        elif role == "exposures":
            value = proposal["exposures"]
        else:
            value = dict(classification="organizer_synthetic_fixture", role=role)
        path.write_text(json.dumps(value))
        artifacts[role] = file_entry(path)
    if generation:
        artifacts["generation"] = file_entry(generation / "manifest.json")
    if kit:
        artifacts["kit"] = file_entry(kit / "manifest.json")
    value = dict(
        schema="top40-v10-prepared-release-v1",
        evaluation_mode="prospective",
        synthetic=True,
        plan=proposal,
        research=dataclasses.asdict(limits),
        outer_policy=dataclasses.asdict(outer),
        policy=policy_identity(limits, outer),
        root=str(tmp_path / "state"),
        artifacts=artifacts,
        implementation=implementation_identity(),
    )
    path = tmp_path / "release.json"
    path.write_text(json.dumps(value))
    return path


def test_prepared_inventory_is_read_only_and_never_launch_evidence(tmp_path, proposal, capsys):
    path = prepared_file(tmp_path, proposal)
    assert main(["check-release", str(path)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["referenced_files_verified"]
    assert status["classification"] == "synthetic"
    assert not status["ready"] and not status["activation_authorized"]
    assert not (tmp_path / "state").exists()
    release = load_release(path)
    Path(release.artifacts["kit"]["path"]).write_text("modified")
    with pytest.raises(ValueError, match="digest changed"):
        release.verify()


def test_release_refuses_changed_policy_calibration_and_inherited_schema(tmp_path, proposal):
    path = prepared_file(tmp_path, proposal)
    original = json.loads(path.read_text())
    for change in (
        dict(schema="top40-v9-prepared-release-v1"),
        dict(policy="0" * 64),
        dict(implementation="0" * 64),
    ):
        path.write_text(json.dumps(original | change))
        with pytest.raises(ValueError):
            load_release(path)
    path.write_text(json.dumps(original))
    release = load_release(path)
    calibration = Path(release.artifacts["calibration"]["path"])
    body = json.loads(calibration.read_text()) | dict(evaluation_returns_used=True)
    calibration.write_text(json.dumps(body))
    original["artifacts"]["calibration"] = file_entry(calibration)
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="training-only"):
        load_release(path)


def test_roots_and_runtime_refuse_aliases_other_editions_and_cpu_expansion(tmp_path, monkeypatch):
    link = tmp_path / "alias"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="aliases"):
        private_root(link / "state", synthetic=True)
    with pytest.raises(ValueError, match="another edition"):
        private_root(tmp_path / "top40v9" / "state", synthetic=True)
    require_runtime()
    import crypto_trade.tournament.v10.policy as module

    monkeypatch.setattr(module.os, "sched_getaffinity", lambda _: {18, 19})
    with pytest.raises(ValueError, match="CPU 18 only"):
        require_runtime()


def test_inventory_refuses_nonregular_files_hardlinks_and_loaded_source_mismatch(
    tmp_path, monkeypatch
):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular"):
        artifact(dict(path=str(fifo), sha256="0" * 64), synthetic=True)
    original, link = tmp_path / "original", tmp_path / "hardlink"
    original.write_text("organizer fixture")
    os.link(original, link)
    with pytest.raises(ValueError, match="aliases"):
        artifact(file_entry(link), synthetic=True)
    from crypto_trade.tournament.v9 import loaded

    monkeypatch.setitem(loaded.RECORDED, "crypto_trade.tournament.v10.plan", "0" * 64)
    with pytest.raises(ValueError, match="loaded tournament"):
        implementation_identity()


def test_best_round_selection_requires_every_frozen_outcome():
    entries = [dict(team="team-01", round=i, identity=str(i) * 64) for i in (1, 2)]
    batch = dict(entries=entries, candidates=2)
    batch["identity"] = digest(batch)
    results = []
    for entry, score, status in zip(entries, (2, 99), ("outer_selection_pass", "ineligible")):
        row = dict(
            team=entry["team"],
            round=entry["round"],
            candidate=entry["identity"],
            batch=batch["identity"],
            status=status,
            score=score,
            source_sha256="a" * 64,
        )
        row["result_identity"] = digest(row)
        results.append(row)
    assert best_rounds(batch, results) == [results[0]]
    with pytest.raises(ValueError, match="every original"):
        best_rounds(batch, results[:1])


def test_real_synthetic_engine_keeps_one_path_and_reuses_exact_outer_result(
    tmp_path, proposal, monkeypatch
):
    generated = make_fixture_store(tmp_path / "fixture", start="2019-01-07", weeks=72, n_symbols=3)
    generation = tmp_path / "v10-generation" / generated.name
    shutil.copytree(generated, generation)
    store = CausalStore.open(generation)
    proposal["data_sha256"] = store.id
    kit = tmp_path / "kit"
    python = Path.cwd() / ".venv/bin/python"
    export_kit(
        kit,
        python=python,
        limits=ResearchLimits(rounds=2),
        outer=OuterPolicy(14, 0.10, 0.0, bootstrap_samples=100),
        synthetic=True,
    )
    release = load_release(prepared_file(tmp_path, proposal, generation=generation, kit=kit))
    worker = WorkerSpec(python, kit, "plain", cpus=(18,), sdk_package="t10sdk")
    service = OrganizerService(release, store=store, worker=worker)
    source = tmp_path / "strategy.py"
    source.write_text(
        "from t10sdk import Book, Position\nclass Fixture:\n"
        "    def decide(self, ctx):\n"
        "        if not ctx.universe:\n            return Book()\n"
        "        return Book((Position(ctx.universe[0].symbol, 0.1, 0.3),))\n"
        "def build_strategy(configuration):\n    return Fixture()\n"
    )
    original_source = source.read_text()
    known_symbol = next(
        iter(store.exposed_symbols(release.plan.inner.bounds[0] - pd.Timedelta(hours=1)))
    )
    source.write_text(original_source + f"\nFAVORED = {known_symbol!r}\n")
    with pytest.raises(ValueError, match="source review"):
        service.retain_candidate("team-01", 1, source, {}, "c" * 64)
    source.write_text(original_source)
    for team in ENGINE_POLICY.teams:
        for number in (1, 2):
            service.ledger.start(team, number)
            if team == "team-01" or (team == "team-02" and number == 2):
                frozen = service.retain_candidate(team, number, source, {}, "c" * 64)
                assert service.retain_candidate(team, number, source, {}, "c" * 64) == frozen
            service.ledger.close_round(team, number)
    batch = service.freeze_batch()
    assert batch["candidates"] == 2
    assert all(entry["round"] == 2 for entry in batch["entries"])
    with pytest.raises(ValueError, match="outside"):
        service.evaluate_outer("team-01", 1)
    candidate_path = service.root / "candidates/team-01/round-1.json"
    original_candidate = json.loads(candidate_path.read_text())
    candidate_path.unlink()
    assert service.retain_candidate("team-01", 1, source, {}, "c" * 64) == original_candidate
    assert service.ledger.snapshot("team-01")["category_ticket_counts"] == {"main": 2}
    result = service.evaluate_outer("team-01", 2)
    assert result["status"] in ("outer_selection_pass", "ineligible")
    assert result["classification"] == "synthetic" and not result["readiness_evidence"]
    checkpoint_path = Path(result["paths"]["1.0"]["checkpoints"]["path"])
    checkpoints = json.loads(checkpoint_path.read_text())
    assert len(checkpoints) == 3
    high_water = [float.fromhex(state["high_water"]) for state in checkpoints.values()]
    assert high_water == sorted(high_water) and high_water[0] >= 100000
    assert any(state["cash"] != float(100000).hex() for state in checkpoints.values())
    import crypto_trade.tournament.v10.service as module

    monkeypatch.setattr(
        module, "run_coupled", lambda *a, **kw: pytest.fail("exact cache reran engine")
    )
    assert service.evaluate_outer("team-01", 2) == result
    failures = []

    def failed_engine(*args, **kwargs):
        failures.append("attempted")
        raise RuntimeError("organizer synthetic incident")

    monkeypatch.setattr(module, "run_coupled", failed_engine)
    with pytest.raises(RuntimeError, match="synthetic incident"):
        service.evaluate_outer("team-02", 2)
    with pytest.raises(BudgetExceeded, match="explicit repair"):
        service.evaluate_outer("team-02", 2)
    assert failures == ["attempted"]
    failed_result = json.loads((service.root / "outer-results/team-02-round-2.json").read_text())
    assert failed_result["status"] == "organizer_incident"
    assert "score" not in failed_result and "diagnostics" not in failed_result
    with pytest.raises(ValueError, match="unresolved organizer"):
        best_rounds(batch, [result, failed_result])
    candidate_path = service.root / "candidates/team-01/round-2.json"
    altered = json.loads(candidate_path.read_text())
    altered["configuration"] = dict(lookback=52)
    candidate_path.write_text(json.dumps(altered))
    with pytest.raises(ValueError, match="binding changed"):
        service.evaluate_outer("team-01", 2)


@pytest.mark.parametrize("weeks", [64, 66, 68])
def test_forward_outer_input_requires_the_base_complete_path_and_closed_final(
    tmp_path, proposal, weeks, monkeypatch
):
    from crypto_trade.tournament.v9.desk.forward_store import seed
    from crypto_trade.tournament.v9.store import GenerationError

    generation = make_fixture_store(
        tmp_path / "fixture", start="2019-01-07", weeks=weeks, n_symbols=3
    )
    base = CausalStore.open(generation)
    root = tmp_path / "forward"
    seed(generation, root, now=pd.Timestamp.now(tz="UTC"))
    service = OrganizerService.__new__(OrganizerService)
    service.release = SimpleNamespace(synthetic=True, plan=Plan.from_dict(proposal))
    service.store = base
    if weeks == 64:
        with pytest.raises(BudgetExceeded, match="continuous account path"):
            service._outer_store(root)
    elif weeks == 68:
        with pytest.raises(ValueError, match="reserved final"):
            service._outer_store(root)
    else:
        verified = service._outer_store(root)
        assert verified.kind == "forward" and verified.manifest["base"] == base.id
        service.release.synthetic = False
        with monkeypatch.context() as patch:
            patch.setattr(
                "crypto_trade.tournament.v10.service.private_root",
                lambda path, **kwargs: private_root(path, synthetic=True),
            )
            with pytest.raises(ValueError, match="open interest scope"):
                service._outer_store(root)
        service.release.synthetic = True
        service.store = SimpleNamespace(id="0" * 64)
        with pytest.raises(ValueError, match="research base"):
            service._outer_store(root)
        service.store = base
        manifest = dict(verified.manifest)
        array = np.load(root / manifest["layout"] / "bars/close.npy", mmap_mode="r+")
        array[0, 0] *= 2
        array.flush()
        with pytest.raises(GenerationError, match="seeded bar rows changed"):
            service._outer_store(root)
    service.release.synthetic = False
    with pytest.raises(BudgetExceeded, match="verified V10 forward store"):
        service._outer_store(None)
