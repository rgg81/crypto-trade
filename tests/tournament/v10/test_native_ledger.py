import json
import time
import uuid

import httpx
import pytest
from tests.tournament.v9.test_inference_admission import handler, request_body

from crypto_trade.tournament.v9 import model_relay
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    InferenceContextPressure,
    InferenceRoleClosed,
)
from crypto_trade.tournament.v10.budgets import ResearchLedger
from crypto_trade.tournament.v10.native_ledger import NativeLedger
from crypto_trade.tournament.v10.policy import ENGINE_POLICY, ResearchLimits


@pytest.fixture
def native(tmp_path):
    clock = [100.0]
    core = ResearchLedger(
        tmp_path,
        limits=ResearchLimits(rounds=2, tokens=200000),
        binding="fixture",
        synthetic=True,
        now=lambda: clock[0],
    )
    core.start("team-01", 1)
    return core, NativeLedger(core, 1), clock


def admit(ledger, request_id="request", **options):
    return ledger.admit_inference(
        "team-01",
        request_id,
        input_bound=options.pop("input_bound", 10),
        maximum_output=options.pop("maximum_output", 20),
        context=options.pop("context", ledger.inference_context("team-01", "researcher")),
        **options,
    )


def test_time_only_research_meters_more_than_a_million_tokens_and_preserves_resume(tmp_path):
    clock = [100.0]
    limits = ResearchLimits()
    assert limits.tokens is None
    core = ResearchLedger(
        tmp_path, limits=limits, binding="time-only", synthetic=True, now=lambda: clock[0]
    )
    core.start("team-01", 1)
    ledger = NativeLedger(core, 1)
    for number in range(2):
        admit(ledger, str(number), input_bound=600000)
        ledger.reconcile_inference(str(number), input_tokens=600000, output_tokens=10)
    clock[0] += 120
    core.stop("team-01", 1)
    core = ResearchLedger(
        tmp_path, limits=limits, binding="time-only", synthetic=True, now=lambda: clock[0]
    )
    clock[0] += 1000  # Organizer preparation is outside the active clock.
    core.start("team-01", 1)
    ledger = NativeLedger(core, 1)
    assert ledger.status("team-01")["tokens_used"] == 1200020
    assert ledger.status("team-01")["active_seconds"] == 120
    seen = []

    def prepare(counters):
        seen.append(counters)
        result, _ = model_relay.resource_snapshot(
            request_body(), counters, compaction=False, token_limit=None
        )
        assert "no aggregate token ceiling" in result["input"][-1]["content"][0]["text"]
        return 10

    admit(ledger, "resumed", prepare_input=prepare)
    assert seen == [
        dict(settled_used=1200020, reserved_before=0, remaining_before=None, limit=None)
    ]
    with pytest.raises(InferenceAdmissionRefused):
        admit(ledger, "parallel")
    ledger.reconcile_inference("resumed", input_tokens=1, output_tokens=1)
    clock[0] += 3480
    with pytest.raises(BudgetExceeded):
        admit(ledger, "expired")


def test_time_only_unknown_usage_and_per_request_overrun_still_block(tmp_path):
    core = ResearchLedger(tmp_path, limits=ResearchLimits(), binding="time-only", synthetic=True)
    core.start("team-01", 1)
    ledger = NativeLedger(core, 1)
    admit(ledger)
    core.mark_unknown("request")
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 1)
    with pytest.raises(BudgetExceeded, match="overrun"):
        ledger.reconcile_inference("request", input_tokens=31, output_tokens=0)
    assert ledger.status("team-01")["tokens_used"] == 31
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 1)


def test_organizer_canary_handoff_uses_shared_budget_without_team_authority(tmp_path):
    from crypto_trade.tournament.v9.budgets import InferenceContext
    from crypto_trade.tournament.v9.budgets import ResearchLedger as V9Ledger

    core = ResearchLedger(
        tmp_path / "canary",
        limits=ResearchLimits(tokens=200000),
        binding="isolated-canary",
        synthetic=True,
        organizer_canary=True,
    )
    core.start("canary-01", 1)
    ledger = NativeLedger(core, 1)
    researcher = ledger.inference_context("canary-01", "researcher")
    ledger.admit_inference(
        "canary-01", "research", input_bound=10, maximum_output=20, context=researcher
    )
    ledger.reconcile_inference("research", input_tokens=7, output_tokens=2)
    ledger.handoff("canary-01", "engineer", "organizer fixture")
    assert ledger.take_handoff("canary-01")["role"] == "engineer"
    engineer = ledger.inference_context("canary-01", "engineer")
    assert engineer.handoff_seq > researcher.handoff_seq
    with pytest.raises(InferenceRoleClosed):
        ledger.admit_inference(
            "canary-01", "stale", input_bound=10, maximum_output=20, context=researcher
        )
    ledger.admit_inference(
        "canary-01", "engineer", input_bound=10, maximum_output=20, context=engineer
    )
    core.mark_unknown("engineer")
    assert ledger.status("canary-01")["tokens_used"] == 9
    assert ledger.status("canary-01")["tokens_reserved"] == 30
    assert ledger.status("canary-01")["unknown_usage"]
    with pytest.raises(ValueError, match="explicit V10 team"):
        ledger.status("team-01")
    with pytest.raises(ValueError, match="unknown V9 team"):
        V9Ledger(tmp_path / "v9.sqlite").start("canary-01")
    with pytest.raises(ValueError, match="invalid host inference context"):
        InferenceContext("canary-x", "researcher", 0)


def test_rounds_preserve_tokens_time_and_close_old_actor_epoch(native):
    core, ledger, clock = native
    old = ledger.inference_context("team-01", "researcher")
    admit(ledger)
    with pytest.raises(InferenceAdmissionRefused, match="admission refused"):
        admit(ledger, "parallel")
    ledger.reconcile_inference("request", input_tokens=7, output_tokens=2)
    clock[0] += 30
    core.close_round("team-01", 1)
    core.start("team-01", 2)
    current = NativeLedger(core, 2)
    assert current.status("team-01")["tokens_used"] == 9
    assert current.status("team-01")["active_seconds"] == 30
    with pytest.raises(InferenceRoleClosed):
        admit(ledger, "stale")
    with pytest.raises(InferenceRoleClosed):
        admit(current, "old-epoch", context=old)
    assert admit(current, "new") == 20


def test_unknown_usage_and_actual_overrun_cannot_disappear_on_adapter_restart(native):
    core, ledger, _ = native
    admit(ledger)
    core.mark_unknown("request")
    restarted = NativeLedger(core, 1)
    assert restarted.status("team-01")["tokens_reserved"] == 30
    with pytest.raises(BudgetExceeded):
        restarted.start("team-01")
    with pytest.raises(BudgetExceeded, match="overrun recorded"):
        restarted.reconcile_inference("request", input_tokens=30, output_tokens=1)
    assert restarted.status("team-01")["tokens_used"] == 31
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 1)
    assert not restarted.status("team-01")["running"]


def test_context_maintenance_claim_commits_without_spending_a_request(native):
    core, ledger, _ = native
    scope = dict(thread_id=str(uuid.uuid4()), turn_id=str(uuid.uuid4()), compaction=False)
    with pytest.raises(InferenceContextPressure):
        admit(ledger, "a" * 32, input_bound=200000, maintenance_scope=scope)
    with pytest.raises(InferenceAdmissionRefused) as refused:
        admit(NativeLedger(core, 1), "b" * 32, input_bound=200000, maintenance_scope=scope)
    assert not isinstance(refused.value, InferenceContextPressure)
    assert ledger.status("team-01")["tokens_reserved"] == 0
    with core.transaction() as db:
        assert db.execute("SELECT count(*) FROM context_maintenance").fetchone()[0] == 1


def test_known_provider_usage_survives_a_clock_failure_during_parking(native):
    core, ledger, clock = native
    admit(ledger)
    clock[0] = 99
    with pytest.raises(BudgetExceeded, match="backwards"):
        ledger.reconcile_inference("request", input_tokens=30, output_tokens=1)
    with core.transaction() as db:
        row = db.execute("SELECT * FROM requests WHERE id='request'").fetchone()
        assert row["used"] == 31 and row["status"] == "settled"


def test_unknown_usage_hold_survives_a_clock_failure(native):
    core, ledger, clock = native
    admit(ledger)
    clock[0] = 99
    with pytest.raises(BudgetExceeded, match="backwards"):
        core.mark_unknown("request")
    clock[0] = 101
    assert ledger.status("team-01")["unknown_usage"]
    assert ledger.status("team-01")["tokens_reserved"] == 30
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 1)


@pytest.mark.parametrize("observation", ["core_admission", "native_context", "status"])
def test_observed_time_exhaustion_survives_refusal_clock_regression_and_restart(
    native, observation
):
    core, ledger, clock = native
    clock[0] = 3701
    if observation == "status":
        assert ledger.status("team-01")["active_seconds"] == 3601
    else:
        with pytest.raises(BudgetExceeded):
            if observation == "native_context":
                ledger.inference_context("team-01", "researcher")
            else:
                core.reserve_inference("team-01", 1, "exhausted", input_bound=1, maximum_output=1)
    clock[0] = 200
    for action in (
        lambda: core.reserve_inference("team-01", 1, "regressed", input_bound=1, maximum_output=1),
        lambda: ledger.status("team-01"),
        lambda: ledger.stop("team-01"),
    ):
        with pytest.raises(BudgetExceeded, match="backwards"):
            action()
    reopened = ResearchLedger(
        core.root, limits=core.limits, binding="fixture", synthetic=True, now=lambda: clock[0]
    )
    with pytest.raises(BudgetExceeded, match="backwards"):
        reopened.start("team-01", 1)
    with core.transaction() as db:
        assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 0
        assert db.execute("SELECT running FROM rounds").fetchone()[0] == 100
    clock[0] = 3702
    reopened.stop("team-01", 1)
    with pytest.raises(BudgetExceeded):
        reopened.start("team-01", 1)
    with core.transaction() as db:
        assert db.execute("SELECT seconds FROM rounds").fetchone()[0] == 3602


def test_missing_clock_checkpoint_cannot_reset_observed_time(native):
    core, _, _ = native
    core.clock_path.unlink()
    with pytest.raises(ValueError, match="clock checkpoint"):
        ResearchLedger(core.root, limits=core.limits, binding="fixture", synthetic=True)


def test_orphaned_clock_cannot_recreate_an_empty_resource_budget(native):
    core, _, _ = native
    core.path.unlink()
    with pytest.raises(ValueError, match="resource ledger is missing"):
        ResearchLedger(core.root, limits=core.limits, binding="fixture", synthetic=True)


def test_refused_binding_cannot_migrate_an_existing_ledgers_schema(native):
    core, _, _ = native
    with core.transaction() as db:
        db.execute("DROP TABLE credits")
    with pytest.raises(ValueError, match="binding changed"):
        ResearchLedger(core.root, limits=core.limits, binding="different", synthetic=True)
    with core.transaction() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='credits'").fetchone() is None


def test_backdated_host_events_do_not_lower_the_observation_checkpoint(native):
    core, ledger, clock = native
    clock[0] = 140
    ledger.stop("team-01", ended_at=130)
    clock[0] = 145
    ledger.start("team-01", started_at=135)
    assert ledger.status("team-01")["active_seconds"] == 40
    clock[0] = 142
    with pytest.raises(BudgetExceeded, match="backwards"):
        ledger.status("team-01")


def test_handoff_delivery_cannot_consume_a_previous_rounds_pending_message(native):
    core, ledger, _ = native
    ledger.handoff("team-01", "engineer", "old round")
    core.close_round("team-01", 1)
    core.start("team-01", 2)
    current = NativeLedger(core, 2)
    assert current.take_handoff("team-01") is None
    current.handoff("team-01", "engineer", "current round")
    assert current.take_handoff("team-01")["message"] == "current round"
    with core.transaction() as db:
        assert (
            db.execute("SELECT consumed FROM handoffs WHERE message='old round'").fetchone()[0] == 0
        )


def test_host_credits_are_idempotent_bounded_and_retained_in_search(native):
    core, ledger, clock = native
    clock[0] = 140
    ledger.stop("team-01", ended_at=130)
    ledger.credit_incident("team-01", "stall", 10, "host clock observed provider stall")
    ledger.credit_incident("team-01", "stall", 10, "host clock observed provider stall")
    assert ledger.status("team-01")["active_seconds"] == 20
    with pytest.raises(ValueError, match="idle"):
        ledger.credit_incident("team-01", "other", 21, "outside segment")
    with pytest.raises(BudgetExceeded, match="backwards"):
        ledger.start("team-01", started_at=129)
    with pytest.raises(ValueError):
        ledger.start("team-01", started_at=float("nan"))
    core.close_round("team-01", 1)
    core.start("team-01", 2)
    core.close_round("team-01", 2)
    assert core.snapshot("team-01")["active_seconds"] == 20
    with pytest.raises(BudgetExceeded, match="cannot be amended"):
        core.credit_incident("team-01", 1, "late", 1, "late credit")


def test_native_relay_uses_the_cumulative_v10_ceiling_without_provider_access(
    native, tmp_path, monkeypatch
):
    core, ledger, _ = native
    body, forwarded = request_body(), []

    def respond(request):
        forwarded.append(json.loads(request.content))
        result = dict(
            id="response",
            object="response",
            created_at=1,
            model=ENGINE_POLICY.agents.model,
            status="completed",
            output=[],
            usage=dict(input_tokens=16, output_tokens=1, total_tokens=17),
        )
        return httpx.Response(
            200,
            text="data: " + json.dumps(dict(type="response.completed", response=result)) + "\n\n",
        )

    relay = model_relay.ModelRelay(
        tmp_path / "relay.sock",
        tmp_path / "relay.jsonl",
        model=ENGINE_POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        research_ledger=ledger,
        research_team="team-01",
        research_context=ledger.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    try:
        relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert "limit=200000" in json.dumps(forwarded[0])
    assert ledger.status("team-01")["tokens_used"] == 17
    assert ledger.status("team-01")["tokens_reserved"] == 0
    with core.transaction() as db:
        assert relay._research_requests(db)[0]["status"] == "complete"
