import json
from types import SimpleNamespace

import pytest
from tests.tournament.v14 import test_evidence as evidence_fixtures

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v14.budgets import ResearchLedger
from crypto_trade.tournament.v14.recovery import recover
from crypto_trade.tournament.v14.service import OrganizerService
from crypto_trade.tournament.v14.synthetic import fixture_design

evidence_policy, review = evidence_fixtures.evidence_policy, evidence_fixtures.review
evidence_registration = evidence_fixtures.registration
evidence_context = evidence_fixtures.context


def fixture(tmp_path, *, failure="OSError", begun=False, bound=False):
    clock = [1000.0]
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    context = dict(
        design=digest(design), data="a" * 64, implementation="b" * 64, classification="synthetic"
    )
    ledger = ResearchLedger(
        tmp_path / "ledger", design=design, binding=context, synthetic=True, now=lambda: clock[0]
    )
    ledger.prepare_round("team-01", 1)
    ledger.start("team-01", 1)
    kinds = ["main", *(["robustness"] * 4), "ablation", "simple", "negative"]
    entries = [
        dict(identity=digest(dict(index=index)), kind=kind) for index, kind in enumerate(kinds)
    ]
    binding = context | dict(source="d" * 64, configuration="e" * 64)
    if bound:
        entries[0]["identity"] = digest(
            dict(schema="top40-v14-replay-v1", team="team-01", **binding)
        )
    plan = ledger.register_plan("team-01", 1, dict(registration="c" * 64, configurations=entries))
    identity = entries[0]["identity"]
    ledger.begin_configuration("team-01", 1, identity, "main")
    if not begun:
        ledger.finish_configuration("team-01", 1, identity, status="failed")
    ledger.stop("team-01", 1)
    directory = tmp_path / "numerical/team-01" / identity
    directory.mkdir(parents=True)
    if not begun:
        atomic_json(
            directory / "failed.json",
            dict(
                schema="top40-v14-numerical-failure-v1",
                binding=binding,
                error_type=failure,
                performance_complete=False,
            ),
        )
    host = SimpleNamespace(
        root=tmp_path,
        ledger=ledger,
        design=design,
        context=context,
        synthetic=True,
        release=None,
        _current=lambda: None,
        worker=None,
    )
    host.publish_numerical = OrganizerService.publish_numerical.__get__(host)
    host.numerical_report_path = OrganizerService.numerical_report_path.__get__(host)
    return host, identity, plan, clock


def test_publication_recovery_is_idempotent_without_another_execution_or_ticket(tmp_path):
    from crypto_trade.tournament.v14.evidence import _write_once

    host, identity, _, _ = fixture(tmp_path, begun=True, bound=True)
    binding = host.context | dict(source="d" * 64, configuration="e" * 64)
    directory = tmp_path / "numerical/team-01" / identity
    _write_once(directory, "started.json", dict(binding=binding))
    # This fixture tests durable publication only; it cannot pass a candidate assessment.
    report = dict(schema="top40-v14-numerical-v1", binding=binding, artifacts=[], stresses={})
    report["identity"] = digest(report)
    _write_once(directory, "report.json", report)
    first = recover(host, team="team-01", number=1, operation="publication", identity=identity)
    again = recover(host, team="team-01", number=1, operation="publication", identity=identity)
    assert first["publication_completed"] and again["duplicate_acknowledgment"]
    assert not first["numerical_reexecuted"] and not again["numerical_reexecuted"]
    assert host.ledger.snapshot("team-01")["distinct_evaluation_identities"] == 1
    original = (directory / "report.json").read_bytes()
    host.publish_numerical("team-01", identity, directory / "report.json", report)
    assert (directory / "report.json").read_bytes() == original


@pytest.mark.parametrize("valid", [False, True])
def test_assessment_file_publication_finishes_only_the_original_verified_plan(tmp_path, valid):
    from crypto_trade.tournament.v14.evidence import _write_once

    host, identity, plan, clock = fixture(tmp_path, begun=True, bound=True)
    binding = host.context | dict(source="d" * 64, configuration="e" * 64)
    directory = tmp_path / "numerical/team-01" / identity
    _write_once(directory, "started.json", dict(binding=binding))
    numerical = dict(schema="top40-v14-numerical-v1", binding=binding, artifacts=[], stresses={})
    numerical["identity"] = digest(numerical)
    _write_once(directory, "report.json", numerical)
    recover(host, team="team-01", number=1, operation="publication", identity=identity)
    host.ledger.start("team-01", 1)
    with host.ledger.transaction() as db:
        specification = json.loads(
            db.execute("SELECT specification FROM diagnostic_plans").fetchone()[0]
        )
    for entry in specification["configurations"][1:]:
        host.ledger.begin_configuration("team-01", 1, entry["identity"], entry["kind"])
        host.ledger.finish_configuration(
            "team-01", 1, entry["identity"], status="complete", result_sha256="f" * 64
        )
    assessment = dict(
        schema="top40-v14-research-assessment-v1",
        team="team-01",
        round=1,
        identity=identity,
        binding=binding,
        diagnostic_plan=plan,
        eligible_for_outer=False,
    )
    relative = f"assessments/team-01/1/{identity}.json"
    _write_once(host.root, relative, assessment)
    original = (host.root / relative).read_bytes()
    checks = []

    def verify(value):
        # Boundary fixture: the production method verifies every retained numeric/economic proof.
        checks.append(value)
        if not valid:
            raise ValueError("injected contrary evidence")

    host._verify_assessment = verify
    clock[0] += 3600
    host.ledger.stop("team-01", 1)
    if valid:
        result = recover(host, team="team-01", number=1, operation="publication", identity=identity)
        assert result["assessment_publication_completed"] and not result["feedback_authorized"]
        assert host.ledger.assessment_identity("team-01", 1, identity) == digest(assessment)
    else:
        with pytest.raises(ValueError, match="contrary evidence"):
            recover(host, team="team-01", number=1, operation="publication", identity=identity)
    assert checks == [assessment] and (host.root / relative).read_bytes() == original
    summary = host.ledger.snapshot("team-01")
    assert summary["active_seconds"] == 3600 and summary["distinct_evaluation_identities"] == 8
    with host.ledger.transaction() as db:
        assert db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == (
            "complete" if valid else "pending"
        )


def test_failed_ticket_cannot_be_promoted_by_publication_recovery(tmp_path):
    from crypto_trade.tournament.v14.evidence import _write_once

    host, identity, _, _ = fixture(tmp_path, bound=True)
    directory = tmp_path / "numerical/team-01" / identity
    _write_once(directory, "started.json", dict(binding=host.context))
    with pytest.raises(BudgetExceeded, match="failed research cannot be promoted"):
        recover(host, team="team-01", number=1, operation="publication", identity=identity)


def test_one_original_operating_fault_replay_preserves_budget_and_failed_attempt(tmp_path):
    host, identity, _, _ = fixture(tmp_path)
    before = host.ledger.snapshot("team-01")
    result = recover(host, team="team-01", number=1, operation="ticket", identity=identity)
    assert result["maximum_replays"] == 1 and result["new_configurations"] == 0
    host.ledger.start("team-01", 1)
    ticket = host.ledger.begin_configuration("team-01", 1, identity, "main")
    assert ticket["attempt"] == 1
    host.ledger.finish_configuration(
        "team-01", 1, identity, status="complete", result_sha256="f" * 64
    )
    after = host.ledger.snapshot("team-01")
    assert after["distinct_evaluation_identities"] == before["distinct_evaluation_identities"] == 1
    assert after["active_seconds"] == before["active_seconds"]
    assert after["operational_replays"][0]["original_status"] == "failed"
    host.ledger.stop("team-01", 1)
    with pytest.raises(BudgetExceeded, match="completed or rejected"):
        recover(host, team="team-01", number=1, operation="ticket", identity=identity)


@pytest.mark.parametrize("failure", ["ValueError", "BudgetExceeded", "StrategyError"])
def test_recovery_cannot_relabel_strategy_failure_or_exhausted_time(tmp_path, failure):
    host, identity, _, _ = fixture(tmp_path, failure=failure)
    with pytest.raises(BudgetExceeded, match="strategy failures and exhausted clocks"):
        recover(host, team="team-01", number=1, operation="ticket", identity=identity)


def test_changed_original_fault_evidence_blocks_an_authorized_replay(tmp_path):
    host, identity, _, _ = fixture(tmp_path)
    recover(host, team="team-01", number=1, operation="ticket", identity=identity)
    path = tmp_path / "numerical/team-01" / identity / "failed.json"
    value = json.loads(path.read_text())
    value["error_type"] = "BudgetExceeded"
    atomic_json(path, value)
    host.ledger.start("team-01", 1)
    with pytest.raises(ValueError, match="artifact changed"):
        host.ledger.begin_configuration("team-01", 1, identity, "main")


def test_generic_budget_error_cannot_hide_original_operating_fault(tmp_path):
    host, identity, _, clock = fixture(tmp_path)
    host.ledger.start("team-01", 1)
    clock[0] += 3601
    error = BudgetExceeded("unknown usage")
    with pytest.raises(ValueError, match="genuine original research deadline"):
        host.ledger.finish_budget_attempt("team-01", 1, error)
    error.deadline_expired = True
    with pytest.raises(BudgetExceeded, match="operating fault cannot be relabelled"):
        host.ledger.finish_budget_attempt("team-01", 1, error)
    error.ticket_identity = identity
    with pytest.raises(BudgetExceeded, match="operating fault cannot be relabelled"):
        host.ledger.finish_budget_attempt("team-01", 1, error)


def test_closed_unknown_request_keeps_its_charge_but_removes_only_the_operational_hold(tmp_path):
    from crypto_trade.tournament.v14.recovery import file_entry

    host, _, _, _ = fixture(tmp_path)
    host.ledger.start("team-01", 1)
    host.ledger.reserve_inference("team-01", 1, "request-1", input_bound=100, maximum_output=200)
    host.ledger.mark_unknown("request-1")
    with host.ledger.transaction() as db:
        request = dict(db.execute("SELECT * FROM requests WHERE id='request-1'").fetchone())
    stage = tmp_path / "stage"
    stage.mkdir()
    atomic_json(
        stage / "stage.json",
        dict(schema="top40-v14-stage-v1", team="team-01", round=1, design=host.context["design"]),
    )
    receipt = tmp_path / "native-receipt.json"
    atomic_json(receipt, dict(init_ok=True, exit_code=143))
    state = tmp_path / "original-state.json"
    atomic_json(state, dict(team="team-01", sessions=dict(researcher="original-thread")))
    log = tmp_path / "provider.jsonl"
    log.write_text(
        json.dumps(dict(id="request-1", event="request", scope=dict(thread_id="original-thread")))
        + "\n"
    )
    proof = tmp_path / "quarantine.json"
    atomic_json(
        proof,
        dict(
            schema="top40-v14-closed-inference-v1",
            budget_binding=json.loads(host.ledger._clock_binding),
            request=request,
            stage=str(stage),
            stage_marker=file_entry(stage / "stage.json"),
            native_receipt=file_entry(receipt),
            provider_records=file_entry(log),
            previous_state=file_entry(state),
        ),
    )
    host.ledger.quarantine_inference("request-1", evidence=file_entry(proof))
    host.ledger.start("team-01", 1)
    host.ledger.check_active("team-01", 1)
    snapshot = host.ledger.snapshot("team-01")
    assert snapshot["tokens_reserved"] == 300 and snapshot["tokens_used"] == 0
    assert snapshot["unknown_usage"] and snapshot["closed_unknown_request_ids"] == ["request-1"]
    assert snapshot["maximum_unsettled_tokens"] == 300
    assert snapshot["known_tokens_lower_bound"] == 0 and not snapshot["actual_total_tokens_known"]
    assert snapshot["operationally_held_tokens"] == 0
    with host.ledger.transaction() as db:
        original = db.execute("SELECT * FROM requests WHERE id='request-1'").fetchone()
        assert original["status"] == "unknown" and original["used"] is None


def format_fixture(tmp_path, registration, context, *, status="passed"):
    from crypto_trade.tournament.v14.evidence import _write_once, commit_registration, run_review

    design = fixture_design("a" * 64)
    ledger = ResearchLedger(
        tmp_path / "ledger", design=design, binding=context, synthetic=True, now=lambda: 1000.0
    )
    ledger.start("team-01", 1)
    ledger.reserve_inference("team-01", 1, "original-review", input_bound=100, maximum_output=200)
    ledger.settle_inference("original-review", input_tokens=5, output_tokens=5)
    ledger.stop("team-01", 1)
    identity = "e" * 64
    registry = tmp_path / "evidence/team-01" / identity
    commit_registration(
        registration, registry, binding=context, policy=evidence_policy(registration)
    )

    def malformed(_):
        raise ValueError("original fenced JSON could not be parsed")

    with pytest.raises(ValueError, match="fenced JSON"):
        run_review(registry, "economic", malformed, binding=context)
    provider = registry / "provider-reviews/economic"
    provider.mkdir(parents=True)
    request = dict(
        id="original-review", team="team-01", round=1, binding=context, deadline_monotonic=10.0
    )
    _write_once(provider, "request.json", request)
    value = review(registration, context, "economic", status=status)
    response = dict(
        request=digest(request),
        receipt=dict(model="deepseek-flash", effort="max"),
        text="```json\n" + json.dumps(value) + "\n```",
        completed_monotonic=5.0,
    )
    _write_once(provider, "response.json", response)
    host = SimpleNamespace(
        root=tmp_path,
        ledger=ledger,
        context=context,
        synthetic=True,
        release=None,
        _current=lambda: None,
    )
    return host, registry, identity, provider, value


def test_review_format_recovery_preserves_original_content_usage_and_paid_request_count(
    tmp_path, evidence_registration, evidence_context
):
    host, registry, identity, provider, original = format_fixture(
        tmp_path, evidence_registration, evidence_context
    )
    raw = (provider / "response.json").read_bytes()
    result = recover(
        host,
        team="team-01",
        number=1,
        operation="review-format",
        identity=identity,
        kind="economic",
    )
    assert result["semantic_content_unchanged"] and result["paid_requests_added"] == 0
    assert json.loads((registry / "reviews/economic.json").read_text()) == original
    assert (provider / "response.json").read_bytes() == raw
    assert host.ledger.snapshot("team-01")["tokens_used"] == 10


def test_completed_economic_rejection_cannot_be_retried_for_another_approval(
    tmp_path, evidence_registration, evidence_context
):
    host, registry, identity, _, original = format_fixture(
        tmp_path, evidence_registration, evidence_context, status="failed"
    )
    recover(
        host,
        team="team-01",
        number=1,
        operation="review-format",
        identity=identity,
        kind="economic",
    )
    with pytest.raises(BudgetExceeded, match="economic rejection cannot be retried"):
        recover(
            host,
            team="team-01",
            number=1,
            operation="review-format",
            identity=identity,
            kind="economic",
        )
    assert json.loads((registry / "reviews/economic.json").read_text()) == original


def test_late_review_cannot_gain_eligibility_through_format_recovery(
    tmp_path, evidence_registration, evidence_context
):
    from crypto_trade.tournament.v14.evidence import _write_once

    host, registry, identity, provider, _ = format_fixture(
        tmp_path, evidence_registration, evidence_context
    )
    _write_once(provider, "process-closed.json", dict(deadline_exceeded=True))
    with pytest.raises(BudgetExceeded, match="late review"):
        recover(
            host,
            team="team-01",
            number=1,
            operation="review-format",
            identity=identity,
            kind="economic",
        )
    assert not (registry / "reviews/economic-receipt.json").exists()
    assert host.ledger.snapshot("team-01")["tokens_used"] == 10


def test_host_recovery_preserves_sessions_original_clock_and_observed_charge(tmp_path):
    from crypto_trade.tournament.v9.clock import BudgetClock
    from crypto_trade.tournament.v14.evidence import _write_once
    from crypto_trade.tournament.v14.policy import engine_policy
    from crypto_trade.tournament.v14.recovery import validate_host_grant

    at = [1_000_000_000.0]
    design = fixture_design("a" * 64)
    context = dict(
        design=digest(design), data="a" * 64, implementation="b" * 64, classification="synthetic"
    )
    ledger = ResearchLedger(
        tmp_path / "ledger", design=design, binding=context, synthetic=True, now=lambda: at[0]
    )
    ledger.start("team-01", 1)
    path = tmp_path / "native-clocks/1/team-01.json"
    clock = BudgetClock(
        path,
        team="team-01",
        round_id="research",
        budget_seconds=5400,
        policy=engine_policy(design, team="team-01"),
    )
    clock.start_segment("original-segment", at[0])
    clock.heartbeat(at[0] + 1, stall_seconds=0)
    state = dict(
        team="team-01",
        role="researcher",
        sessions=dict(researcher="original-thread"),
        resumed=["researcher"],
        attempts=2,
        status="organizer_recovery_required",
        message="",
    )
    state_path = tmp_path / "native-rounds/1/sessions/team-01.json"
    state_path.parent.mkdir(parents=True)
    _write_once(state_path.parent, state_path.name, state)
    host = SimpleNamespace(
        root=tmp_path,
        ledger=ledger,
        design=design,
        context=context,
        synthetic=True,
        worker=None,
        release=None,
        _current=lambda: None,
    )
    at[0] += 10
    result = recover(host, team="team-01", number=1, operation="host")
    resumed = json.loads(state_path.read_text())
    assert result["sessions_preserved"] == state["sessions"]
    assert resumed["attempts"] == 2 and resumed["status"] == "between_segments"
    assert ledger.snapshot("team-01")["active_seconds"] == 10
    assert validate_host_grant(host, "team-01", 1, resumed) == 1
    altered = dict(resumed, sessions=dict(researcher="replacement-thread"))
    with pytest.raises(ValueError, match="same original native conversations"):
        validate_host_grant(host, "team-01", 1, altered)
    clock_state = json.loads(path.read_text())
    assert clock_state["segments"][0]["charged_s"] == 10
    clock_state["segments"][0]["charged_s"] = 0
    clock_state["revision"] += 1
    atomic_json(path, clock_state)
    with pytest.raises(ValueError, match="clock cannot be reset"):
        validate_host_grant(host, "team-01", 1, resumed)


def test_comparison_publication_reconstructs_only_original_frames_without_feedback_or_budget(
    tmp_path, evidence_registration, evidence_context
):
    import pandas as pd

    from crypto_trade.tournament.v14.evidence import (
        _write_once,
        commit_registration,
        run_comparison,
    )
    from crypto_trade.tournament.v14.qualification import _artifact

    registration, context = evidence_registration, evidence_context
    registration["components"][0]["prediction"]["minimum_information_lag_hours"] = 0
    base = {key: value for key, value in context.items() if key not in ("source", "configuration")}
    design, clock = fixture_design("a" * 64), [1000.0]
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    ledger = ResearchLedger(
        tmp_path / "ledger", design=design, binding=base, synthetic=True, now=lambda: clock[0]
    )
    ledger.start("team-01", 1)
    main_id = digest(dict(schema="top40-v14-replay-v1", team="team-01", **context))
    controls = [context | test["control"] for test in registration["components"][0]["tests"]]
    entries = [dict(identity=main_id, kind="main")]
    entries += [dict(identity=digest(dict(variant=i)), kind="robustness") for i in range(4)]
    entries += [
        dict(
            identity=digest(dict(schema="top40-v14-replay-v1", team="team-01", **binding)),
            kind=kind,
        )
        for binding, kind in zip(controls, ("ablation", "simple", "negative"), strict=True)
    ]
    ledger.register_plan(
        "team-01", 1, dict(registration=digest(registration), configurations=entries)
    )
    host = SimpleNamespace(
        root=tmp_path,
        ledger=ledger,
        context=base,
        synthetic=True,
        release=None,
        _current=lambda: None,
    )
    host.publish_numerical = OrganizerService.publish_numerical.__get__(host)
    host.numerical_report_path = OrganizerService.numerical_report_path.__get__(host)
    host._component_measurements = OrganizerService._component_measurements
    dates = pd.date_range("2024-01-01", periods=4, tz="UTC", freq="D")
    for binding, kind, premium in ((context, "main", 0.005), (controls[0], "ablation", 0)):
        identity = digest(dict(schema="top40-v14-replay-v1", team="team-01", **binding))
        ledger.begin_configuration("team-01", 1, identity, kind)
        directory = tmp_path / "numerical/team-01" / identity
        cost = directory / "cost-1.0"
        cost.mkdir(parents=True)
        pd.Series([premium + i * 0.0001 for i in range(4)], index=dates, name="net_return").to_csv(
            cost / "daily_returns.csv"
        )
        pd.DataFrame(
            dict(
                time=pd.date_range(dates[0], dates[-1] + pd.Timedelta(days=1), freq="h"), weight=0.1
            )
        ).to_csv(cost / "exposures.csv")
        pd.DataFrame(dict(decision_time=["2023-12-25T00:00:00Z"])).to_csv(cost / "books.csv")
        report = dict(
            schema="top40-v14-numerical-v1",
            binding=binding,
            stresses={},
            scenarios={"cost-1.0": dict(cost_multiplier=1.0)},
            artifacts=[_artifact(path, directory) for path in sorted(cost.iterdir())],
        )
        report["identity"] = digest(report)
        _write_once(directory, "report.json", report)
        host.publish_numerical("team-01", identity, directory / "report.json", report)
        ledger.finish_configuration(
            "team-01", 1, identity, status="complete", result_sha256=digest(report)
        )
    registry = tmp_path / "evidence/team-01" / main_id
    commit_registration(
        registration, registry, binding=context, policy=evidence_policy(registration)
    )

    def interrupted(_):
        raise OSError("original publication interruption")

    with pytest.raises(OSError):
        run_comparison(registry, "ablation", interrupted, binding=context)
    clock[0] += 3600
    ledger.stop("team-01", 1)
    before = ledger.snapshot("team-01")
    with pytest.raises(FileNotFoundError):
        recover(
            host, team="team-01", number=1, operation="publication", identity=main_id, kind="simple"
        )
    result = recover(
        host, team="team-01", number=1, operation="publication", identity=main_id, kind="ablation"
    )
    measured = json.loads((registry / "comparisons/ablation.json").read_text())
    assert len(measured["observations"]) == 4
    assert measured["observations"][0]["main"] - measured["observations"][0]["control"] == 0.005
    assert not result["numerical_reexecuted"] and not result["feedback_authorized"]
    assert (
        result["paid_requests_added"]
        == result["new_configurations"]
        == result["extra_active_seconds"]
        == 0
    )
    after = ledger.snapshot("team-01")
    assert after["active_seconds"] == before["active_seconds"] == 3600
    assert after["distinct_evaluation_identities"] == before["distinct_evaluation_identities"] == 2
    assert recover(
        host, team="team-01", number=1, operation="publication", identity=main_id, kind="ablation"
    )["duplicate_acknowledgment"]
    with pytest.raises(BudgetExceeded):
        ledger.check_active("team-01", 1)
    changed = tmp_path / "numerical/team-01" / main_id / "cost-1.0/daily_returns.csv"
    changed.write_text(changed.read_text() + "changed original frame\n")
    with pytest.raises(ValueError, match="artifact changed"):
        recover(
            host,
            team="team-01",
            number=1,
            operation="publication",
            identity=main_id,
            kind="ablation",
        )
