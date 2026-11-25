"""Atomic host admission and private diagnostics; synthetic transport, no inference."""

import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from crypto_trade.tournament.v9 import model_relay, runtime
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.base_instructions import (
    BASE_INSTRUCTIONS,
    COMPACTION_PROMPT,
    expected_base_binding,
    expected_compaction_binding,
)
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    ResearchLedger,
)
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.policy import POLICY


def ledger(tmp_path):
    result = ResearchLedger(tmp_path / "research.sqlite")
    result.start("team-01")
    return result


def spend(store, amount):
    store.reserve_inference(
        "team-01", "earlier", input_bound=POLICY.evidence.input_output_tokens, maximum_output=0
    )
    store.reconcile_inference("earlier", input_tokens=amount, output_tokens=0)


def test_atomic_full_output_reservation_preserves_prior_usage_and_exact_shared_ceiling(tmp_path):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 148044
    spend(store, spent)
    assert (
        store.admit_inference(
            "team-01",
            "full-output",
            input_bound=110000,
            maximum_output=38044,
            context=store.inference_context("team-01", "researcher"),
        )
        == 38044
    )
    held = ResearchLedger(store.path).status("team-01")
    assert held["tokens_used"] == spent and held["tokens_reserved"] == 148044
    with pytest.raises(InferenceAdmissionRefused) as error:
        store.admit_inference(
            "team-01",
            "parallel",
            input_bound=1,
            maximum_output=1,
            context=store.inference_context("team-01", "researcher"),
        )
    assert error.value.reason == "outstanding_usage"
    store.reconcile_inference("full-output", input_tokens=26000, output_tokens=1000)
    assert store.status("team-01")["tokens_used"] == spent + 27000
    assert store.status("team-01")["tokens_reserved"] == 0
    with pytest.raises(ValueError, match="new inference request identity"):
        store.admit_inference(
            "team-01",
            "full-output",
            input_bound=110000,
            maximum_output=65536,
            context=store.inference_context("team-01", "researcher"),
        )


@pytest.mark.parametrize("maximum_output", [38045, 65536])
def test_input_that_fits_cannot_be_admitted_with_a_smaller_output_allowance(
    tmp_path, maximum_output
):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 148044
    spend(store, spent)
    with pytest.raises(InferenceAdmissionRefused) as refused:
        store.admit_inference(
            "team-01",
            "insufficient-output",
            input_bound=110000,
            maximum_output=maximum_output,
            context=store.inference_context("team-01", "researcher"),
        )
    assert refused.value.reason == "output_headroom_exceeds_remaining"
    assert refused.value.remaining_tokens == 148044
    assert store.status("team-01")["tokens_used"] == spent
    assert store.status("team-01")["tokens_reserved"] == 0
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM requests WHERE id='insufficient-output'").fetchone()


@pytest.mark.parametrize("team", POLICY.teams)
def test_new_round_uniform_ceiling_is_enforced_for_every_team(tmp_path, team):
    store = ResearchLedger(tmp_path / "research.sqlite")
    store.start(team)
    context = store.inference_context(team, "researcher")
    ceiling = POLICY.evidence.input_output_tokens
    assert ceiling == 1_000_000
    assert (
        store.admit_inference(
            team, "whole-budget", input_bound=ceiling - 10, maximum_output=10, context=context
        )
        == 10
    )
    with pytest.raises(InferenceAdmissionRefused) as outstanding:
        store.admit_inference(team, "parallel", input_bound=1, maximum_output=1, context=context)
    assert outstanding.value.reason == "outstanding_usage"
    store.reconcile_inference("whole-budget", input_tokens=ceiling - 10, output_tokens=10)
    with pytest.raises(InferenceAdmissionRefused):
        store.admit_inference(team, "exhausted", input_bound=0, maximum_output=1, context=context)
    assert store.status(team)["tokens_used"] == ceiling
    assert store.status(team)["tokens_reserved"] == 0


@pytest.mark.parametrize("input_bound", [148044, 148045])
def test_unchanged_input_bound_without_positive_output_room_refuses_without_reservation(
    tmp_path, input_bound
):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 148044
    spend(store, spent)
    with pytest.raises(InferenceAdmissionRefused) as error:
        store.admit_inference(
            "team-01",
            "cannot-fit",
            input_bound=input_bound,
            maximum_output=1,
            context=store.inference_context("team-01", "researcher"),
        )
    assert error.value.reason == "input_bound_exceeds_remaining"
    assert error.value.remaining_tokens == 148044
    assert store.status("team-01")["tokens_used"] == spent
    assert store.status("team-01")["tokens_reserved"] == 0


def test_atomic_admission_retains_overrun_incident_and_refuses_further_work(tmp_path):
    store = ledger(tmp_path)
    store.reserve_inference("team-01", "overrun", input_bound=1, maximum_output=1)
    with pytest.raises(BudgetExceeded):
        store.reconcile_inference("overrun", input_tokens=3, output_tokens=1)
    with pytest.raises(InferenceAdmissionRefused) as error:
        store.admit_inference(
            "team-01",
            "later",
            input_bound=1,
            maximum_output=1,
            context=store.inference_context("team-01", "researcher"),
        )
    assert error.value.reason == "reservation_overrun"
    assert store.status("team-01")["tokens_used"] == 4


def test_concurrent_admission_cannot_spend_the_same_remaining_ceiling_twice(tmp_path):
    store = ledger(tmp_path)

    def attempt(number):
        try:
            return store.admit_inference(
                "team-01",
                str(number),
                input_bound=POLICY.evidence.input_output_tokens - 65536,
                maximum_output=65536,
                context=store.inference_context("team-01", "researcher"),
            )
        except InferenceAdmissionRefused as error:
            return error.reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, (1, 2)))
    assert sorted(outcomes, key=str) == sorted([65536, "outstanding_usage"], key=str)
    assert store.status("team-01")["tokens_reserved"] == POLICY.evidence.input_output_tokens


def provider_input(tools):
    """Organizer-only synthetic pinned Lite prefix, not captured model/context bytes."""
    items = []
    if tools:
        items.append(
            dict(type="additional_tools", id="fixture-tools", role="developer", tools=tools)
        )
    items.extend(
        [
            dict(
                type="message",
                id="fixture-base",
                role="developer",
                content=[dict(type="input_text", text=BASE_INSTRUCTIONS)],
            ),
            dict(
                type="message",
                id="fixture-role",
                role="developer",
                content=[
                    dict(type="input_text", text="FULL-ROLE-PACKET"),
                    dict(type="input_text", text="COMPLETE-SECURITY-PACKET"),
                    dict(type="input_text", text="UNCHANGED-BUDGET-PACKET"),
                ],
            ),
            dict(
                type="message",
                id="fixture-user",
                role="user",
                content=[dict(type="input_text", text="PRIVATE-DIAGNOSTIC-PROMPT")],
            ),
        ]
    )
    return items


def request_body():
    tools = [dict(type="function", name="exec_command", description="synthetic schema")]
    return dict(
        model=POLICY.agents.model,
        reasoning=dict(effort="max"),
        store=False,
        stream=True,
        max_output_tokens=65536,
        input=provider_input(tools),
    )


def handler(relay, body):
    raw = json.dumps(body).encode()
    return SimpleNamespace(
        connection=object(),
        path="/v1/responses",
        headers=dict(
            Authorization="Bearer " + relay.capability, **{"Content-Length": str(len(raw))}
        ),
        rfile=io.BytesIO(raw),
        wfile=io.BytesIO(),
        send_response=lambda status: None,
        send_header=lambda *args: None,
        end_headers=lambda: None,
    )


@pytest.mark.parametrize(
    "compaction,kind,allow_tools,historical_tools",
    [
        (False, None, True, False),
        (False, None, False, False),
        (True, "explicit", True, False),
        (True, "automatic", True, False),
        (True, "explicit", True, True),
        (True, "automatic", True, True),
    ],
)
def test_relay_forwards_and_logs_actual_atomic_output_admission(
    tmp_path, monkeypatch, compaction, kind, allow_tools, historical_tools
):
    store, body = ledger(tmp_path), request_body()
    if compaction or not allow_tools:
        historical = body["input"].pop(0)
        if historical_tools:
            body["input"].insert(0, historical)
        body["tool_choice"] = "none"
    if compaction:
        body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
    spent = POLICY.evidence.input_output_tokens - 100000
    spend(store, spent)
    forwarded = []

    def respond(request):
        forwarded.append(json.loads(request.content))
        response = dict(
            id="fixture-response",
            model=POLICY.agents.model,
            status="completed",
            output=[],
            usage=dict(
                input_tokens=16,
                input_tokens_details=dict(cached_tokens=12),
                output_tokens=1,
                total_tokens=17,
            ),
        )
        return httpx.Response(
            200,
            text="data: " + json.dumps(dict(type="response.completed", response=response)) + "\n\n",
        )

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "private.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        allow_tools=allow_tools,
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    if compaction:
        relay.authorize_compaction = lambda body: True  # explicit synthetic transport fixture
        relay.compaction_kind = lambda: kind
        relay.compaction_item = lambda: "native-auto"
    try:
        relay._request(handler(relay, body))
    finally:
        relay.stop()
    bound_body = dict(forwarded[0], max_output_tokens=65536)
    expected_input = len(json.dumps(bound_body, ensure_ascii=True).encode()) + 4096
    admitted_output = 65536
    assert expected_input + admitted_output < 100000
    assert forwarded[0]["max_output_tokens"] == admitted_output
    assert "instructions" not in forwarded[0]
    expected_inputs = [
        item for item in body["input"]
        if not compaction or item.get("type") != "additional_tools"
    ]
    index = len(expected_inputs) - int(compaction)
    injected = forwarded[0]["input"][index]
    assert forwarded[0]["input"][:index] + forwarded[0]["input"][index + 1 :] == expected_inputs
    assert injected["type"] == "message" and injected["role"] == "developer"
    assert len(injected["content"]) == 1
    counter_text = injected["content"][0]["text"]
    assert (
        f"settled_used={spent}; reserved=0; remaining=100000; "
        f"limit={POLICY.evidence.input_output_tokens}"
    ) in counter_text
    assert "This request will also be charged" in counter_text
    assert "including cached input" in counter_text
    if compaction:
        assert forwarded[0]["tool_choice"] == "none"
        assert model_relay.request_inventory(forwarded[0])[0] == []
    records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    assert records[0]["admission"] == dict(
        input_bound=expected_input,
        requested_maximum_output=65536,
        admitted_maximum_output=admitted_output,
        reserved=expected_input + admitted_output,
    )
    assert [row["event"] for row in records] == ["request", "usage_observed", "completed"]
    records = [row for row in records if row["event"] != "usage_observed"]
    snapshot = records[0]["budget_snapshot"]
    assert records[1]["budget_snapshot"] == snapshot
    assert {
        k: snapshot[k] for k in ("settled_used", "reserved_before", "remaining_before", "limit")
    } == dict(
        settled_used=spent,
        reserved_before=0,
        remaining_before=100000,
        limit=POLICY.evidence.input_output_tokens,
    )
    assert snapshot["input_index"] == index
    encoded_message = json.dumps(injected, ensure_ascii=True, separators=(",", ":")).encode()
    assert snapshot["message_bytes"] == len(encoded_message) <= 1024
    assert snapshot["message_sha256"] == hashlib.sha256(encoded_message).hexdigest()
    assert records[0]["body_sha256"] == hashlib.sha256(json.dumps(body).encode()).hexdigest()
    assert (
        records[0]["forwarded_sha256"]
        == hashlib.sha256(
            json.dumps(forwarded[0], ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    assert all(row["compaction_kind"] == kind for row in records)
    assert all(row["base_instructions"] == expected_base_binding() for row in records)
    assert all(
        row["compaction_prompt"] == (expected_compaction_binding() if compaction else None)
        for row in records
    )
    assert all(
        row["native_compaction_item_id"] == ("native-auto" if compaction else None)
        for row in records
    )
    assert store.status("team-01")["tokens_reserved"] == 0
    assert store.status("team-01")["tokens_used"] == spent + 17


@pytest.mark.parametrize("invalid", ["active_tools", "malformed_history", "unscoped"])
def test_compaction_cannot_admit_active_tools_bad_history_or_missing_host_authority(
    tmp_path, monkeypatch, invalid
):
    store, body = ledger(tmp_path), request_body()
    body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
    if invalid == "active_tools":
        body["tools"] = model_relay.request_inventory(body)[0]
    elif invalid == "malformed_history":
        body["input"][0]["role"] = "user"
    else:
        body["input"].pop(0)
    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "private.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        credentials=lambda: pytest.fail("invalid compaction reached credentials"),
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.authorize_compaction = lambda body: invalid != "unscoped"  # Organizer fixture only.
    try:
        with pytest.raises(model_relay.RelayError):
            relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert store.status("team-01")["tokens_reserved"] == 0


def test_local_refusal_records_bounded_private_reason_before_any_credentials_or_provider(
    tmp_path, monkeypatch
):
    store, body = ledger(tmp_path), request_body()
    spend(store, POLICY.evidence.input_output_tokens - 1)
    scope = dict(thread_id="actual-thread", turn_id="actual-turn", compaction=False)
    observed = []

    def forbidden(**kwargs):
        pytest.fail("local budget refusal reached credentials or provider")

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "private.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        client_factory=forbidden,
        credentials=forbidden,
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.request_scope = lambda body, compaction: scope
    relay.on_admission_refused = observed.append
    try:
        for _ in range(2):
            with pytest.raises(model_relay.LocalAdmissionRefused):
                relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert observed == [scope]
    text = relay.ledger.read_text()
    records = [json.loads(line) for line in text.splitlines()]
    assert len(records) == 1 and records[0]["event"] == "admission_refused"
    assert records[0]["reason"] == "input_bound_exceeds_remaining"
    assert records[0]["input_bound"] > records[0]["remaining_tokens"] == 1
    assert records[0]["scope"] == scope
    assert "PRIVATE-DIAGNOSTIC-PROMPT" not in text and relay.capability not in text
    assert store.status("team-01")["tokens_reserved"] == 0


def test_generic_context_guidance_matches_both_roles_and_actual_exported_kit(tmp_path):
    from pathlib import Path

    kit = tmp_path / "kit"
    export_kit(kit, python=Path.cwd() / ".venv/bin/python")
    workflow = " ".join((kit / "docs/WORKFLOW.md").read_text().split())
    assert "Conservative admission may stop" in workflow
    assert "bounded output" in workflow and "t9 budget" in workflow
    for role in ("researcher", "engineer"):
        prompt = runtime.role_prompt(role, POLICY)
        assert "conservative admission may stop" in prompt
        for name in ("WORKFLOW.md", "API.md"):
            assert "/work/kit/docs/" + name in prompt and (kit / "docs" / name).is_file()


@pytest.mark.parametrize(
    "mutation",
    [
        None,
        "failed",
        "missing_created",
        "id",
        "model",
        "boolean",
        "missing_usage",
        "total",
        "cached",
        "duplicate",
        "truncated",
        "overrun",
        "cached_boolean",
        "non200",
        "malformed_json",
    ],
)
def test_known_terminal_usage_is_charged_without_forwarding_partial_tools_or_success(
    tmp_path, monkeypatch, mutation
):
    store, body = ledger(tmp_path), request_body()
    status = "failed" if mutation == "failed" else "incomplete"
    usage = dict(
        input_tokens=16,
        output_tokens=1,
        total_tokens=17,
        input_tokens_details=dict(cached_tokens=8),
        output_tokens_details=dict(reasoning_tokens=1),
    )
    result = dict(
        id="actual-response",
        model=POLICY.agents.model,
        status=status,
        usage=usage,
        incomplete_details=dict(reason="max_output_tokens"),
    )
    events = [
        dict(
            type="response.created", response=dict(id="actual-response", model=POLICY.agents.model)
        ),
        dict(
            type="response.output_item.added",
            item=dict(
                type="function_call",
                id="partial-item",
                call_id="partial-call",
                name="exec_command",
                arguments="",
            ),
        ),
        dict(
            type="response.function_call_arguments.delta", item_id="partial-item", delta='{"cmd":'
        ),
        dict(type="response." + status, response=result),
    ]
    if mutation == "missing_created":
        events.pop(0)
    elif mutation == "id":
        result["id"] = "different"
    elif mutation == "model":
        result["model"] = "other-model"
    elif mutation == "boolean":
        usage["output_tokens"] = True
    elif mutation == "missing_usage":
        del usage["output_tokens"]
    elif mutation == "total":
        usage["total_tokens"] = 18
    elif mutation == "cached":
        usage["input_tokens_details"]["cached_tokens"] = 17
    elif mutation == "cached_boolean":
        usage["input_tokens_details"]["cached_tokens"] = True
    elif mutation == "overrun":
        usage.update(input_tokens=300000, total_tokens=300001)
    elif mutation == "duplicate":
        events.append(events[-1])
    elif mutation == "truncated":
        events.pop()
    raw = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
    if mutation == "malformed_json":
        raw = "data: {PRIVATE-SYNTHETIC-INVALID-JSON\n\n"
    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "private.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        client_factory=lambda **kw: httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(503 if mutation == "non200" else 200, text=raw)
            ),
            **kw,
        ),
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    scope = dict(thread_id="actual-thread", turn_id="actual-turn", compaction=False)
    relay.request_scope = lambda body, compact: scope
    observed = []
    relay.on_terminal_failure = observed.append
    relay.on_response = lambda *a: pytest.fail("failed inference was attested as successful")
    incoming = handler(relay, body)
    terminal_error = mutation in (None, "failed", "overrun")
    known = terminal_error or mutation == "duplicate"
    try:
        expected_error = (
            model_relay.ProviderTerminalError
            if terminal_error
            else json.JSONDecodeError
            if mutation == "malformed_json"
            else model_relay.RelayError
        )
        with pytest.raises(expected_error):
            relay._request(incoming)
    finally:
        relay.stop()
    assert incoming.wfile.getvalue() == b""
    records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    if mutation in ("missing_created", "non200", "malformed_json"):
        assert relay.provider_admission is None
    else:
        assert relay.provider_admission["thread_id"] == scope["thread_id"]
        assert relay.provider_admission["transport_classification"] == "synthetic_transport_fixture"
    assert not any(row["event"] == "completed" for row in records)
    held = store.status("team-01")
    if known:
        assert held["tokens_used"] == (300001 if mutation == "overrun" else 17)
        assert held["tokens_reserved"] == 0
        assert records[-1]["accounting_status"] == (
            "overrun" if mutation == "overrun" else "settled"
        )
        assert observed == ([scope] if terminal_error else [])
        assert records[-1]["event"] == ("terminal_failure" if terminal_error else "provider_error")
        assert records[-1]["usage_known"] is True
        assert records[-1]["response_id"] == "actual-response"
    else:
        assert held["tokens_used"] == 0 and held["tokens_reserved"] > 0
        assert observed == []
        assert records[-1]["event"] == "provider_error" and records[-1]["usage_known"] is False
        code = records[-1]["structural_error_code"]
        assert (
            code == "invalid_json"
            if mutation == "malformed_json"
            else code.startswith("relay_contract_")
        )
        assert "PRIVATE-SYNTHETIC-INVALID-JSON" not in relay.ledger.read_text()


@pytest.mark.parametrize("status", ["completed", "incomplete", "failed"])
@pytest.mark.parametrize("overrun", [False, True])
@pytest.mark.parametrize("tail", ["disconnect", "malformed", "extra_event"])
def test_validated_usage_survives_later_stream_failure_without_output(
    tmp_path, monkeypatch, status, overrun, tail
):
    store, body = ledger(tmp_path), request_body()
    usage = dict(
        input_tokens=300000 if overrun else 16,
        output_tokens=1,
        total_tokens=300001 if overrun else 17,
    )
    result = dict(
        id="actual-response", model=POLICY.agents.model, status=status, usage=usage, output=[]
    )
    events = [
        dict(type="response.created", response=dict(id=result["id"], model=result["model"])),
        dict(type="response." + status, response=result),
    ]

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
            if tail == "disconnect":
                raise httpx.ReadError("synthetic disconnect after terminal usage")
            yield (
                b"data: {invalid\n\n" if tail == "malformed" else b'data: {"type":"unexpected"}\n\n'
            )

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "private.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        client_factory=lambda **kw: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=BrokenStream())
            ),
            **kw,
        ),
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.on_response = lambda *args: pytest.fail("attested an invalid stream")
    relay.on_terminal_failure = lambda *args: pytest.fail("accepted terminal failure before EOF")
    incoming = handler(relay, body)
    expected = (
        httpx.ReadError
        if tail == "disconnect"
        else (json.JSONDecodeError if tail == "malformed" else model_relay.RelayError)
    )
    try:
        with pytest.raises(expected):
            relay._request(incoming)
    finally:
        relay.stop()
    held = store.status("team-01")
    assert held["tokens_used"] == usage["total_tokens"] and held["tokens_reserved"] == 0
    assert incoming.wfile.getvalue() == b"" and relay._failed_requests
    records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    assert [record["event"] for record in records] == [
        "request",
        "usage_observed",
        "provider_error",
    ]
    assert records[-1]["usage_known"] is True and records[-1]["usage"] == usage
    assert records[-1]["accounting_status"] == ("overrun" if overrun else "settled")


def test_scoping_preserves_compaction_summary_and_metadata_without_interpreting_it():
    body = request_body()
    body["tools"] = model_relay.request_inventory(body)[0]
    body["input"] = [
        dict(
            role="user",
            content=[dict(type="input_text", text="organizer synthetic compacted context")],
            internal_chat_message_metadata_passthrough=dict(window_id="synthetic-window"),
        )
    ]
    scoped = model_relay.scoped_request(
        body, expected_tools_sha=digest(model_relay.request_inventory(body)[0])
    )
    assert scoped["input"] == body["input"] and scoped["input"] is not body["input"]
