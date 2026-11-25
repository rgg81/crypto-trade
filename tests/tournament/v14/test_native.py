import dataclasses
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import InferenceAdmissionRefused
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v14.budgets import ResearchLedger
from crypto_trade.tournament.v14.evidence import _write_once
from crypto_trade.tournament.v14.export import export_kit
from crypto_trade.tournament.v14.native import (
    RESEARCH_SCOPES,
    Dispatcher,
    ResearchCoordinator,
    RoundService,
    role_prompt,
)
from crypto_trade.tournament.v14.policy import engine_policy
from crypto_trade.tournament.v14.synthetic import fixture_design
from crypto_trade.tournament.v14.workspace import prepare_stage, verify_stage


def test_native_canary_exercises_exact_participant_worker_and_diagnostic_worker(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v14 import native_qualification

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
    verify_stage(spec, design=design, number=1, synthetic=True)
    assert spec.namespace == "t14" and spec.cpus == (18,)
    assert {path.name for path in (spec.stage / "lane").iterdir()} <= {".t14-host"}
    assert CausalStore.open(training).end == pd.Timestamp(design["calendar"]["training"]["end"])
    assert not any(bind.source == generation for bind in spec.binds)
    assert not any(
        text in role_prompt("researcher", engine_policy(design))
        for text in ("V12", "2026-", "holdout return")
    )
    # one distinct research scope per roster slot, so no two teams chase the same question
    assert len(set(RESEARCH_SCOPES.values())) == len(design["roster"]["assignments"])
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
    assert core.limits.active_seconds == 16200 and core.limits.configurations == 36
    core.close_round("team-01", 1)


def test_deadline_retains_only_complete_development_evidence_and_respects_explicit_stop(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v14 import native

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


def test_robustness_feedback_reads_the_report_it_is_given(tmp_path, monkeypatch):
    """`numerical_report_path` returns a PATH, not a report.

    Subscripting it raised `TypeError: 'PosixPath' object is not subscriptable` inside every
    evaluate, after the assessment had already been computed and retained: the team was told
    `invalid_request` and never saw its own results. Three rounds were lost that way.
    """
    import crypto_trade.tournament.v14.native as native

    path = tmp_path / "report.json"
    path.write_text("{}")
    scenario = dict(
        generalization=dict(
            checks={"positive_fold_fraction": False, "complete_account_survived": True},
            qualifying_fold_fraction=0.375,
        ),
        phases={
            "development": dict(net_sharpe=1.1, net_return=0.05, maximum_hourly_drawdown=0.04)
        },
    )
    monkeypatch.setattr(
        native, "verify_report", lambda target, **options: dict(scenarios={"cost-1.0": scenario})
    )

    class Organizer:
        context = {}

        def numerical_report_path(self, team, identity):
            return path

    service = SimpleNamespace(organizer=Organizer())
    result = dict(robustness={"v1": "failed"}, numerical_reports={"v1": {"binding": {}}})

    detail = native.robustness_feedback(service, "team-01", result)

    assert detail["v1"]["status"] == "failed"
    assert detail["v1"]["failing_checks"] == ["positive_fold_fraction"]
    assert detail["v1"]["qualifying_fold_fraction"] == 0.375
    assert detail["v1"]["phases"]["development"]["net_sharpe"] == 1.1


def test_a_late_simulation_is_refused_once_a_measured_candidate_exists():
    """A late simulation costs the entire round: no assessment, no feedback.

    Rounds 2 and 3 were lost that way — the team simulated until minute 54 and 58 of a
    90-minute round, and the ~46-minute evaluation could not finish. The guard protects the
    evaluation window, but must never block a team that has nothing measured to evaluate.
    """
    import crypto_trade.tournament.v14.native as native

    estimate = 3000  # 50 minutes of measured replay time
    commit = estimate + 300
    assert native.simulation_refusal(commit - 1, 1, estimate) is not None
    assert native.simulation_refusal(commit + 1, 1, estimate) is None
    # nothing measured: allow it, or the team could never produce an evaluable candidate
    assert native.simulation_refusal(commit - 1, 0, estimate) is None
    # the refusal must name the measured evaluation cost and the remedy
    reason = native.simulation_refusal(commit - 1, 2, estimate)
    assert "50 minutes" in reason and "t14 evaluate" in reason and "2 measured" in reason


def test_the_evaluation_estimate_follows_measured_replay_cost(tmp_path):
    """Replay cost is not a constant, so the commit point must not be either.

    On release f48cdacd replays cost 4.5 minutes early and 8.6 later, reaching 15. The fixed
    46-minute constant left the guard silent while a 63-minute evaluation ran past the deadline.
    """
    import crypto_trade.tournament.v14.native as native
    import os

    (tmp_path / "numerical" / "team-01").mkdir(parents=True)
    for index, minutes in enumerate((6, 7, 8)):
        directory = tmp_path / "numerical" / "team-01" / f"ident{index}"
        directory.mkdir()
        for step in range(3):
            path = directory / f"part{step}.csv"
            path.write_text("x")
            stamp = 1_000_000 + step * (minutes * 30)
            os.utime(path, (stamp, stamp))

    class Ledger:
        limits = type("L", (), {"round_seconds": 5400})()

    class Organizer:
        ledger = Ledger()

    class Service:
        root = tmp_path
        organizer = Organizer()

    estimate = native.evaluation_estimate(Service(), "team-01")
    # median 7 minutes x 8 replays x 1.25 headroom
    assert estimate == int(7 * 60 * native.EVALUATION_REPLAYS * 1.25)


def test_the_evaluation_estimate_falls_back_before_any_replay(tmp_path):
    import crypto_trade.tournament.v14.native as native

    class Service:
        root = tmp_path

    assert native.evaluation_estimate(Service(), "team-01") == native.EVALUATION_SECONDS
