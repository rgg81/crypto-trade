"""Organizer-only rehearsal contracts. Unit claims below are never execution receipts."""

import copy
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import broker
from crypto_trade.tournament.v9 import launch_rehearsal as rehearsal
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.base_instructions import (
    expected_base_binding,
    expected_compaction_binding,
)
from crypto_trade.tournament.v9.budgets import ResearchLedger
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.partitions import WindowPlan


def test_root_is_fresh_and_confined_to_dedicated_rehearsals(tmp_path, monkeypatch):
    anchor = tmp_path / "launch-rehearsals"
    monkeypatch.setattr(rehearsal, "REHEARSAL_ROOT", anchor)
    root = rehearsal._fresh_root(anchor / "run01")
    assert root.is_dir()
    with pytest.raises(ValueError, match="fresh direct child"):
        rehearsal._fresh_root(root)
    with pytest.raises(ValueError, match="fresh direct child"):
        rehearsal._fresh_root(tmp_path / "real-service")
    linked = anchor / "linked"
    linked.symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="fresh direct child"):
        rehearsal._fresh_root(linked)
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("linked", ["stage", "kits", "training"])
def test_shared_stage_symlinks_are_refused_before_preparation_writes(tmp_path, monkeypatch, linked):
    stage, outside = tmp_path / "stages", tmp_path / "other-edition"
    outside.mkdir()
    if linked == "stage":
        stage.symlink_to(outside, target_is_directory=True)
    else:
        stage.mkdir()
        (stage / linked).symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(rehearsal.jail, "STAGE_ROOT", stage)
    with pytest.raises(ValueError, match="shared mounts cannot use symlinks"):
        rehearsal._prepare(
            tmp_path / "run", WindowPlan("2026-10-26T00:00:00Z"), tmp_path / "absent-pin", 1
        )
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("wrong_model", [False, True])
def test_family_review_binds_frozen_mechanism_without_sending_performance(
    tmp_path, monkeypatch, wrong_model
):
    host = tmp_path / "service"
    ledger = ResearchLedger(host / "research.sqlite")
    specification = dict(
        hypothesis="unit static mechanism statement",
        falsifier="unit static falsifier",
        robustness=[{}] * 4,
        ablations=[{}] * 2,
    )
    ledger.preregister("team-01", specification)
    ledger.approve_preregistration("team-01", "unit controls contract")
    ledger.start("team-01")
    ledger.begin_configuration("team-01", "main", "main")
    configuration = {"horizon": 100}
    ledger.finish_configuration(
        "team-01",
        "main",
        dict(configuration=configuration, scenarios={"PERFORMANCE_SENTINEL": 123.456}),
    )
    ledger.freeze("team-01", "main")
    source = b"def build_strategy(configuration):\n    return None\n"
    sha = hashlib.sha256(source).hexdigest()
    bundle = digest(dict(source=sha, configuration=configuration))
    path = host / "bundles" / bundle / "strategy.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(source)
    prompts = []

    def review(prompt):
        prompts.append(prompt)
        return json.dumps(dict(family="F01", reason="unit classification contract")), dict(
            model="wrong" if wrong_model else "gpt-6.1-sol",
            effort="max",
            tools=[],
            response_id="unit-response",
            usage=dict(input_tokens=10, output_tokens=5),
        )

    monkeypatch.setattr(rehearsal, "review_family", review)
    service = SimpleNamespace(root=host, ledger=ledger, implementation="unit-implementation")
    frozen = dict(main="main", source_sha256=sha)
    if wrong_model:
        with pytest.raises(ValueError, match="genuine provider evidence"):
            rehearsal._classify_family(service, frozen, tmp_path)
        assert not (tmp_path / "family-review.json").exists()
    else:
        receipt = rehearsal._classify_family(service, frozen, tmp_path)
        assert receipt["binding"]["source"] == sha
        assert receipt["binding"]["configuration"] == digest(configuration)
        assert receipt["binding"]["hypothesis"] == digest(specification["hypothesis"])
        assert receipt["result"]["family"] == "F01"
    assert len(prompts) == 1
    assert "PERFORMANCE_SENTINEL" not in prompts[0] and "123.456" not in prompts[0]
    assert (tmp_path / "family-review-attempt.json").is_file()


def test_real_broker_child_exit_is_observed_and_hooks_are_restored(tmp_path):
    original_init, original_start = broker._Session.__init__, broker._start
    command = broker.WorkerCommand(
        argv=[str(Path.cwd() / ".venv/bin/python"), "-c", "raise SystemExit(7)"],
        cwd=tmp_path,
        env={
            **os.environ,
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
        memory_cap=1024**3,
        memory_margin=0,
        stderr_cap=1024,
    )
    observer = rehearsal.WorkerObservation(require_bwrap=False)
    with observer.installed():
        session = broker._Session(command, None)
        try:
            assert session.process.wait(timeout=5) == 7
        finally:
            session.kill()
    assert broker._Session.__init__ is original_init and broker._start is original_start
    rows = observer.finish()
    assert len(rows) == 1
    assert rows[0]["exit_code"] == 7 and rows[0]["cleanup_required"] is False
    assert rows[0]["argv"] == tuple(command.argv)


def test_missing_landlock_report_is_rejected_before_strategy_load(monkeypatch):
    reached_load = []

    def start(command, log, limits, runtime_policy, on_up, *args, **kwargs):
        on_up({"landlock": "unavailable"})
        reached_load.append(True)

    monkeypatch.setattr(broker, "_start", start)
    observer = rehearsal.WorkerObservation()
    with observer.installed(), pytest.raises(ValueError, match="bwrap/Landlock"):
        broker._start(SimpleNamespace(argv=["bwrap"]), None, None, None, None)
    assert not reached_load
    assert observer.reports == [{"landlock": "unavailable"}]


def _claims():
    evidence = dict(
        coordinator=dict(status="finished"),
        ledger=dict(
            active_seconds=3600,
            tokens_reserved=0,
            tokens_used=15,
            frozen=True,
            main="main",
            configurations=dict(baseline=1, main=1, robustness=4, ablation=2),
        ),
        clock_budget_seconds=3600,
        clock_charged_seconds=3600,
        clock_remaining_seconds=0,
        clock_closed=True,
        wall_bound_exhausted=False,
        requests=[dict(id="request", status="complete", usage=15)],
        provider=[
            dict(
                id="request",
                usage=dict(input_tokens=10, output_tokens=5),
                base_instructions=expected_base_binding(),
                request=dict(base_instructions=expected_base_binding()),
            )
        ],
        observed_roles=["engineer", "researcher"],
        handoffs=[dict(role="engineer", consumed=1)],
        native_errors=[],
        tickets=[dict(identity="main", kind="main", status="complete")],
    )
    frozen = dict(
        main="main",
        source_sha256="source",
        robustness=["r1", "r2", "r3", "r4"],
        ablations=["a1", "a2"],
        robustness_passed=True,
        integrity=[
            dict(cost_multiplier=cost, passed=True, confinement_observed=True)
            for cost in (1.0, 2.0)
        ],
    )
    audit = dict(
        schema="top40-v9-active-controls-v1",
        binding=dict(main="main", source="source"),
        result=dict(
            approved=True,
            findings=[],
            controls=[dict(parameter=str(i), evidence="unit contract claim") for i in range(6)],
        ),
        provider=dict(model="gpt-6.1-sol", effort="max", tools=[], response_id="unit-claim"),
    )
    scope = dict(thread_id="unit-thread", turn_id="unit-turn", compaction=True)
    summary_request = dict(
        base_instructions=expected_base_binding(),
        compaction_prompt=expected_compaction_binding(),
        event="request",
        id="summary",
        model="gpt-6.1-sol",
        effort="max",
        compaction=True,
        compaction_kind="automatic",
        native_compaction_item_id="unit-native-auto",
        scope=scope,
        tools_sha256=rehearsal.digest([]),
        transport_classification="actual_provider_transport",
    )
    summary = dict(
        base_instructions=expected_base_binding(),
        compaction_prompt=expected_compaction_binding(),
        event="completed",
        id="summary",
        actual_model="gpt-6.1-sol",
        compaction_kind="automatic",
        native_compaction_item_id="unit-native-auto",
        scope=scope,
        tools_sha256=rehearsal.digest([]),
        transport_classification="actual_provider_transport",
        executables=[],
        response_id="unit-summary-response",
        usage=dict(input_tokens=5, output_tokens=2),
        request=summary_request,
    )
    evidence["requests"].append(dict(id="summary", status="complete", usage=7))
    evidence["provider"].append(summary)
    evidence["ledger"]["tokens_used"] += 7
    evidence["automatic_compaction"] = dict(
        token_limit=rehearsal.codex_rpc.AUTO_COMPACT_TOKEN_LIMIT,
        scope="total",
        summaries=[
            dict(
                request_id="summary",
                native_item_id="unit-native-auto",
                native_scope=scope,
                response_id="unit-summary-response",
            )
        ],
    )
    return evidence, frozen, audit


@pytest.mark.parametrize(
    "failure,criterion",
    [
        ("early_freeze", "real_full_hour"),
        ("wall_bound", "real_full_hour"),
        ("unknown_usage", "settled_usage"),
        ("unobserved_provider", "settled_usage"),
        ("token_ceiling", "settled_usage"),
        ("no_handoff", "genuine_roles_and_handoff"),
        ("no_automatic_compaction", "genuine_automatic_compaction"),
        ("explicit_compaction_only", "genuine_automatic_compaction"),
        ("unsettled_summary", "genuine_automatic_compaction"),
        ("different_summary_scope", "genuine_automatic_compaction"),
        ("missing_checkpoint_prompt", "genuine_automatic_compaction"),
        ("retry_exhausted", "completed_main_and_six_controls"),
        ("partial_controls", "completed_main_and_six_controls"),
        ("fake_reviewer", "genuine_control_audit"),
        ("unconfined_integrity", "dual_cost_integrity"),
    ],
)
def test_missing_lifecycle_evidence_cannot_pass(failure, criterion):
    evidence, frozen, audit = copy.deepcopy(_claims())
    assert all(rehearsal.assess_research(evidence, frozen, audit).values())
    if failure == "missing_checkpoint_prompt":
        evidence["provider"][1].pop("compaction_prompt")
        assert rehearsal.assess_research(evidence, frozen, audit)[criterion] is False
        return
    if failure == "early_freeze":
        evidence["clock_charged_seconds"] = 60
        evidence["clock_remaining_seconds"] = 3540
        evidence["ledger"]["active_seconds"] = 60
    elif failure == "wall_bound":
        evidence["wall_bound_exhausted"] = True
    elif failure == "unknown_usage":
        evidence["requests"][0]["status"] = "reserved"
        evidence["ledger"]["tokens_reserved"] = 100
    elif failure == "unobserved_provider":
        evidence["provider"] = []
    elif failure == "token_ceiling":
        evidence["ledger"]["tokens_used"] = rehearsal.POLICY.evidence.input_output_tokens + 1
    elif failure == "no_handoff":
        evidence["handoffs"] = []
    elif failure == "no_automatic_compaction":
        evidence["automatic_compaction"]["summaries"] = []
    elif failure == "explicit_compaction_only":
        evidence["provider"][1]["compaction_kind"] = "explicit"
    elif failure == "unsettled_summary":
        evidence["requests"][1]["status"] = "reserved"
    elif failure == "different_summary_scope":
        evidence["automatic_compaction"]["summaries"][0]["native_scope"] = dict(
            thread_id="different", turn_id="unit-turn", compaction=True
        )
    elif failure == "retry_exhausted":
        evidence["coordinator"]["status"] = "retry_limit_reached"
    elif failure == "partial_controls":
        frozen["robustness"] = ["r1", "r2", "r3"]
    elif failure == "fake_reviewer":
        audit["provider"]["tools"] = ["exec_command"]
    else:
        frozen["integrity"][0]["confinement_observed"] = False
    checks = rehearsal.assess_research(evidence, frozen, audit)
    assert checks[criterion] is False and not all(checks.values())


@pytest.mark.parametrize("mutation", [None, "explicit", "no_end", "scope", "tools", "item_id"])
def test_automatic_summary_requires_actual_native_boundary_and_no_tool_provider_pair(mutation):
    evidence, _, _ = _claims()
    completed = evidence["provider"][1]
    request = completed["request"]
    native = [
        dict(
            method=method,
            params=dict(
                threadId="unit-thread",
                turnId="unit-turn",
                item=dict(type="contextCompaction", id="unit-native-auto"),
            ),
        )
        for method in ("item/started", "item/completed")
    ]
    if mutation == "no_end":
        native.pop()
    elif mutation == "scope":
        native[1]["params"]["turnId"] = "different"
    elif mutation == "tools":
        completed["executables"] = [dict(type="custom_tool_call")]
    elif mutation == "item_id":
        completed["native_compaction_item_id"] = "different-item"
    actual = rehearsal.automatic_compaction_evidence(
        [request, completed], native, explicit_before_start=mutation == "explicit"
    )
    assert bool(actual) is (mutation is None)


def test_actual_short_clock_and_unobserved_model_cannot_become_full_hour_evidence(tmp_path):
    stage, host = tmp_path / "stage", tmp_path / "service"
    stage.mkdir()
    host.mkdir()
    ledger = ResearchLedger(host / "research.sqlite")
    ledger.start("team-01")
    clock = BudgetClock(
        stage / "clock-state.json", team="team-01", round_id="research", budget_seconds=3600
    )
    clock.start_segment("short-real-segment", time.time())
    clock.end_segment(time.time(), stall_seconds=0)
    ledger.stop("team-01")
    evidence = rehearsal._research_evidence(
        SimpleNamespace(root=host, ledger=ledger),
        SimpleNamespace(stage=stage),
        SimpleNamespace(rows=[], wall_exhausted=threading.Event()),
        dict(status="no_completed_main"),
    )
    checks = rehearsal.assess_research(evidence, {}, {})
    assert evidence["clock_charged_seconds"] < 1
    assert checks["real_full_hour"] is False
    assert checks["settled_usage"] is False
    assert checks["completed_main_and_six_controls"] is False


@pytest.mark.parametrize(
    "mutation",
    [None, "missing_transport", "fixture_transport", "low_effort", "missing_effort", "request_id"],
)
def test_known_failed_usage_settles_accounting_without_becoming_successful_research(mutation):
    evidence, frozen, audit = copy.deepcopy(_claims())
    evidence["ledger"]["tokens_used"] += 17
    evidence["requests"].append(dict(id="failed", status="complete", usage=17))
    scope = dict(thread_id="unit-thread", turn_id="unit-turn", compaction=False)
    evidence["provider_failures"] = [
        dict(
            event="terminal_failure",
            base_instructions=expected_base_binding(),
            id="failed",
            status="incomplete",
            actual_model="gpt-6.1-sol",
            response_id="failed-response",
            created_response_id="failed-response",
            usage_known=True,
            usage=dict(input_tokens=16, output_tokens=1, total_tokens=17),
            scope=scope,
            transport_classification="actual_provider_transport",
            request=dict(
                base_instructions=expected_base_binding(),
                id="failed",
                model="gpt-6.1-sol",
                scope=scope,
                effort="max",
                transport_classification="actual_provider_transport",
            ),
        )
    ]
    evidence["native_errors"].append("unexpected_native_failure")
    failed = evidence["provider_failures"][0]
    if mutation == "missing_transport":
        del failed["transport_classification"]
    elif mutation == "fixture_transport":
        failed["transport_classification"] = failed["request"]["transport_classification"] = (
            "synthetic_transport_fixture"
        )
    elif mutation == "low_effort":
        failed["request"]["effort"] = "low"
    elif mutation == "missing_effort":
        del failed["request"]["effort"]
    elif mutation == "request_id":
        failed["request"]["id"] = "other-request"
    checks = rehearsal.assess_research(evidence, frozen, audit)
    if mutation is not None:
        assert checks["settled_usage"] is False and not all(checks.values())
        return
    assert checks["settled_usage"] is True
    assert checks["genuine_roles_and_handoff"] is False and not all(checks.values())
    summary = evidence["provider"].pop(1)
    summary.update(
        event="terminal_failure",
        status="incomplete",
        usage_known=True,
        created_response_id=summary["response_id"],
    )
    summary["usage"]["total_tokens"] = 7
    evidence["provider_failures"].append(summary)
    checks = rehearsal.assess_research(evidence, frozen, audit)
    assert checks["settled_usage"] is True and checks["genuine_automatic_compaction"] is False


def test_genuine_zero_entry_workflow_retains_user_words_but_is_not_complete(tmp_path):
    service_root = tmp_path / "service"
    service_root.mkdir()
    service = SimpleNamespace(
        root=service_root,
        synthetic=True,
        runtime_identity="unit-synthetic-runtime",
        windows=WindowPlan("2026-10-26T00:00:00Z"),
        store=SimpleNamespace(id="unit-synthetic-generation"),
    )
    authorization = dict(user_words="unit authorization words, preserved exactly")
    (tmp_path / "authorization.json").write_text(json.dumps(authorization))
    output = rehearsal._workflow(service, "F14", tmp_path, authorization)
    assert output["field"]["entries"] == [] and output["release"]["selected"] == []
    assert "catchup" not in output and "forward" not in output
    assert not any(rehearsal.assess_workflow(output).values())
    opened = json.loads((service_root / "tournament/final-opened.json").read_text())
    assert opened["decision"]["user_words"] == authorization["user_words"]
    assert opened["decision"]["journal_receipt"] == str(tmp_path / "authorization.json")


def test_authorization_and_real_hour_bounds_refuse_before_any_rehearsal_root(tmp_path, monkeypatch):
    anchor = tmp_path / "launch-rehearsals"
    monkeypatch.setattr(rehearsal, "REHEARSAL_ROOT", anchor)
    authorization = tmp_path / "authorization.json"
    authorization.write_text(
        json.dumps(dict(scope="wrong", user_words="unit", request_source="unit"))
    )
    options = dict(
        catchup_end="2026-10-26T00:00:00Z",
        expected_family="F14",
        toolchain=tmp_path / "absent-pin",
        authorization_record=authorization,
    )
    with pytest.raises(ValueError, match="real-hour rehearsal wall bound"):
        rehearsal.run(anchor / "run01", max_wall_seconds=10, **options)
    with pytest.raises(ValueError, match="actual user words"):
        rehearsal.run(anchor / "run01", **options)
    assert not anchor.exists()
