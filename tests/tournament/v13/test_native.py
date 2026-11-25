import dataclasses
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import InferenceAdmissionRefused
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v13.budgets import ResearchLedger
from crypto_trade.tournament.v13.evidence import _write_once
from crypto_trade.tournament.v13.export import export_kit
from crypto_trade.tournament.v13.native import (
    RESEARCH_SCOPES,
    Dispatcher,
    ResearchCoordinator,
    RoundService,
    role_prompt,
)
from crypto_trade.tournament.v13.policy import engine_policy
from crypto_trade.tournament.v13.synthetic import fixture_design
from crypto_trade.tournament.v13.workspace import prepare_stage, verify_stage


def test_native_canary_exercises_exact_participant_worker_and_diagnostic_worker(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v13 import native_qualification

    release = SimpleNamespace(worker=object(), policy=object())
    diagnostic = SimpleNamespace(worker=object())
    diagnostic_policy = object()
    calls = []

    def hello(worker, source, out, *, runtime_policy):
        calls.append((worker, runtime_policy, out.name))
        return dict(actual_command=True)

    monkeypatch.setattr(native_qualification.protocol, "_worker_hello", hello)
    result = native_qualification._worker_proofs(
        release, diagnostic, tmp_path / "strategy.py", tmp_path, diagnostic_policy
    )
    assert calls == [
        (release.worker, release.policy, "participant"),
        (diagnostic.worker, diagnostic_policy, "diagnostic"),
    ]
    assert set(result) == {"participant", "diagnostic"}


def test_fresh_stage_exposes_only_own_lane_kit_and_clipped_training(tmp_path):
    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    root = tmp_path / "native"
    root.mkdir()
    kit = root / "kits/fresh"
    export_kit(kit, design=design, synthetic=True)
    identity = build_is_mount(
        generation,
        root / "training",
        cut=pd.Timestamp(design["calendar"]["training"]["end"]),
    )
    training = root / "training" / ("is-" + identity)
    spec = prepare_stage(
        "team-01",
        design=design,
        stage_root=root,
        kit=kit,
        training=training,
        number=1,
        synthetic=True,
    )
    marker = verify_stage(spec, design=design, number=1, synthetic=True)
    assert marker["classification"] == "synthetic" and not marker["participant"]
    assert spec.namespace == "t13" and spec.cpus == (18,)
    assert {path.name for path in (spec.stage / "lane").iterdir()} <= {".t13-host"}
    assert CausalStore.open(training).end == pd.Timestamp(design["calendar"]["training"]["end"])
    assert not any(bind.source == generation for bind in spec.binds)
    assert not any(
        text in role_prompt("researcher", engine_policy(design))
        for text in ("V12", "2026-", "holdout return")
    )
    assert len(set(RESEARCH_SCOPES.values())) == 8
    altered = dataclasses.replace(
        spec, binds=spec.binds + (type(spec.binds[0])(generation, "/work/hidden", False),)
    )
    with pytest.raises(ValueError):
        verify_stage(altered, design=design, number=1, synthetic=True)


def test_native_per_request_bounds_do_not_create_an_aggregate_token_ceiling(tmp_path):
    design = fixture_design("a" * 64)
    design["research_budget"].update(
        request_input_token_bound=67112960,
        request_output_token_bound=65536,
        mandatory_diagnostic_tickets=7,
    )
    core = ResearchLedger(
        tmp_path / "ledger", design=design, binding={"fixture": "native"}, synthetic=True
    )
    organizer = SimpleNamespace(
        root=tmp_path / "organizer", synthetic=True, worker=None, design=design, ledger=core
    )
    core.prepare_round("team-01", 1)
    core.start("team-01", 1)
    service = RoundService(organizer, 1)
    context = service.ledger.inference_context("team-01", "researcher")
    with pytest.raises(InferenceAdmissionRefused) as refused:
        service.ledger.admit_inference(
            "team-01", "large", input_bound=67112961, maximum_output=1, context=context
        )
    assert refused.value.reason == "per_request_bound"
    service.ledger.admit_inference(
        "team-01", "bounded", input_bound=1024, maximum_output=32768, context=context
    )
    assert service.ledger.status("team-01")["tokens_reserved"] == 1024 + 32768
    core.settle_inference("bounded", input_tokens=17, output_tokens=13)
    assert service.ledger.status("team-01")["token_limit"] is None
    assert service.ledger.status("team-01")["tokens_used"] == 30
    stopped = Dispatcher(service, "team-01").operation(
        dict(operation="stop", reason="The measured claim is unsupported.")
    )
    assert stopped["stop_requested"] and service.ledger.status("team-01")["frozen"]
    with pytest.raises(InferenceAdmissionRefused) as refused:
        service.ledger.admit_inference(
            "team-01", "after-stop", input_bound=1, maximum_output=1, context=context
        )
    assert refused.value.reason == "research_closed"
    assert core.limits.active_seconds == 7200 and core.limits.configurations == 24
    core.close_round("team-01", 1)


def test_deadline_retains_only_complete_development_evidence_and_respects_explicit_stop(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v13 import native

    design = fixture_design("a" * 64)
    ledger = ResearchLedger(
        tmp_path / "ledger", design=design, binding={"fixture": "deadline"}, synthetic=True
    )
    ledger.prepare_round("team-01", 1)
    organizer = SimpleNamespace(
        root=tmp_path / "organizer",
        synthetic=True,
        design=design,
        worker=None,
        ledger=ledger,
        context={"classification": "synthetic"},
        numerical_report_path=lambda team, identity: tmp_path / identity / "report.json",
    )
    coordinator = ResearchCoordinator.__new__(ResearchCoordinator)
    coordinator.service = RoundService(organizer, 1)
    assessments, measured = {}, {}
    for identity, eligible, lower in (
        ("a" * 64, True, 0.2),
        ("b" * 64, True, 0.4),
        ("c" * 64, False, 100),
    ):
        report = dict(eligible_for_outer=eligible, binding={"source": identity})
        _write_once(organizer.root, f"assessments/team-01/1/{identity}.json", report)
        ledger.retain_assessment("team-01", 1, identity, digest(report))
        assessments[identity] = report
        measured[identity] = dict(
            phase="development",
            numerical_status="passed",
            scenarios={
                "cost2": dict(
                    phases={
                        "development": dict(
                            uncertainty=dict(sharpe_lower_bound=lower), maximum_hourly_drawdown=0.01
                        )
                    }
                )
            },
        )
    reverified = []

    def main(team, identity):
        reverified.append(identity)
        return dict(assessment=assessments[identity])

    coordinator._main = main
    monkeypatch.setattr(native, "verify_report", lambda path, **kwargs: measured[path.parent.name])
    expected = dict(identity="b" * 64)
    assert coordinator._last_main("team-01") == expected
    assert coordinator._last_main("team-01") == expected
    assert set(reverified) == {"a" * 64, "b" * 64}
    _write_once(coordinator.service.root, "stops/team-01.json", dict(reason="withdraw"))
    assert coordinator._last_main("team-01") is None
