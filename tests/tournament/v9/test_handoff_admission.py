"""Host-bound handoff admission; temporary ledgers and fake HTTP only."""

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from tests.tournament.v9.test_inference_admission import handler, request_body

from crypto_trade.tournament.v9 import model_relay
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.base_instructions import COMPACTION_PROMPT
from crypto_trade.tournament.v9.budgets import (
    InferenceAdmissionRefused,
    InferenceContext,
    InferenceRoleClosed,
    ResearchLedger,
)
from crypto_trade.tournament.v9.policy import POLICY


def ledger(tmp_path):
    result = ResearchLedger(tmp_path / "research.sqlite", now=lambda: 1000)
    result.start("team-01")
    return result


def admit(store, number, context):
    return store.admit_inference(
        "team-01", number, input_bound=100, maximum_output=20, context=context
    )


def requests(store):
    with store.transaction() as db:
        return [dict(row) for row in db.execute("SELECT * FROM requests ORDER BY rowid")]


def test_consumption_and_handback_cannot_reopen_an_old_actor_epoch(tmp_path):
    store = ledger(tmp_path)
    researcher = store.inference_context("team-01", "researcher")
    assert admit(store, "earlier", researcher) == 20
    store.reconcile_inference("earlier", input_tokens=11, output_tokens=2)
    store.handoff("team-01", "engineer", "Continue the assigned work")
    with pytest.raises(InferenceRoleClosed):
        admit(store, "old-queued", researcher)
    with pytest.raises(InferenceRoleClosed):
        store.inference_context("team-01", "engineer")
    transfer = store.take_handoff("team-01")
    engineer = store.inference_context("team-01", "engineer")
    assert engineer.handoff_seq == transfer["seq"] > researcher.handoff_seq
    with pytest.raises(InferenceRoleClosed):
        admit(store, "old-consumed", researcher)
    assert admit(store, "engineer", engineer) == 20
    store.reconcile_inference("engineer", input_tokens=12, output_tokens=3)
    store.handoff("team-01", "researcher", "Return within the same budget")
    store.take_handoff("team-01")
    returned = store.inference_context("team-01", "researcher")
    assert returned.handoff_seq > engineer.handoff_seq
    for old in (researcher, engineer):
        with pytest.raises(InferenceRoleClosed):
            admit(store, "stale-" + old.role, old)
    assert admit(store, "returned", returned) == 20
    store.reconcile_inference("returned", input_tokens=1, output_tokens=1)
    held = store.status("team-01")
    assert held["tokens_used"] == 30 and held["tokens_reserved"] == 0
    assert held["running"] and held["active_seconds"] == 0
    assert len(requests(store)) == 3
    store.start("team-02")
    assert store.inference_context("team-02", "researcher").handoff_seq == 0


def test_same_role_handoff_still_closes_the_original_epoch(tmp_path):
    store = ledger(tmp_path)
    original = store.inference_context("team-01", "researcher")
    store.handoff("team-01", "researcher", "Continue in a fresh host segment")
    store.take_handoff("team-01")
    with pytest.raises(InferenceRoleClosed):
        admit(store, "stale", original)
    assert admit(store, "new", store.inference_context("team-01", "researcher")) == 20


@pytest.mark.parametrize(
    "context",
    [None, {}, InferenceContext("team-02", "researcher", 0)],
)
def test_missing_or_foreign_context_cannot_create_a_reservation(tmp_path, context):
    store = ledger(tmp_path)
    before = store.status("team-01")
    with pytest.raises(ValueError, match="host actor"):
        admit(store, "invalid", context)
    assert store.status("team-01") == before and requests(store) == []
    with pytest.raises(TypeError, match="context"):
        store.admit_inference("team-01", "missing", input_bound=1, maximum_output=1)


def test_wrong_assigned_role_is_refused_without_starting_or_resetting_any_clock(tmp_path):
    store = ledger(tmp_path)
    before = store.status("team-01")
    with pytest.raises(InferenceRoleClosed):
        store.inference_context("team-01", "engineer")
    with pytest.raises(InferenceRoleClosed):
        admit(store, "wrong-role", InferenceContext("team-01", "engineer", 0))
    assert store.status("team-01") == before and requests(store) == []


def test_admission_waiting_on_handoff_transaction_observes_committed_closure(tmp_path, monkeypatch):
    store = ledger(tmp_path)
    context = store.inference_context("team-01", "researcher")
    locked, attempted, release = threading.Event(), threading.Event(), threading.Event()
    closing_thread = []
    original = store._research

    def pause(row):
        original(row)
        if threading.get_ident() in closing_thread:
            locked.set()
            assert release.wait(5)

    monkeypatch.setattr(store, "_research", pause)

    def handoff():
        closing_thread.append(threading.get_ident())
        store.handoff("team-01", "engineer", "Handoff holds the reservation transaction")

    def attempt():
        attempted.set()
        with pytest.raises(InferenceRoleClosed):
            admit(store, "racing", context)

    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(handoff)
        try:
            assert locked.wait(5)
            pending = pool.submit(attempt)
            assert attempted.wait(5)
        finally:
            release.set()
        closing.result(timeout=5)
        pending.result(timeout=5)
    assert requests(store) == [] and store.status("team-01")["tokens_reserved"] == 0


def test_already_admitted_unknown_usage_is_never_released_by_handoff(tmp_path):
    store = ledger(tmp_path)
    original = store.inference_context("team-01", "researcher")
    assert admit(store, "unknown", original) == 20
    before = requests(store)
    store.handoff("team-01", "engineer", "Do not erase already admitted unknown usage")
    store.take_handoff("team-01")
    with pytest.raises(InferenceRoleClosed):
        admit(store, "old-after-close", original)
    with pytest.raises(InferenceAdmissionRefused) as error:
        admit(store, "engineer", store.inference_context("team-01", "engineer"))
    assert error.value.reason == "outstanding_usage"
    assert requests(store) == before
    assert store.status("team-01")["tokens_reserved"] == 120


@pytest.mark.parametrize("kind", [None, "explicit", "automatic"])
def test_post_handoff_http_attempt_has_no_reservation_credentials_or_provider(
    tmp_path, monkeypatch, kind
):
    store, body = ledger(tmp_path), request_body()
    compaction = kind is not None
    if compaction:
        body["input"].pop(0)
        body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
    body["client_metadata"] = {"role": "engineer", "handoff_seq": 999}
    scope = dict(thread_id="synthetic-thread", turn_id="synthetic-turn", compaction=compaction)
    touched, closed = [], []

    def forbidden(*args, **kwargs):
        touched.append(True)
        pytest.fail("closed actor reached credentials or provider")

    relay = model_relay.ModelRelay(
        tmp_path / "old.sock",
        tmp_path / "closed.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
        credentials=forbidden,
        client_factory=forbidden,
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.authorize_compaction = lambda body: compaction
    relay.compaction_kind = lambda: kind
    relay.request_scope = lambda body, compact: scope
    relay.on_role_closed = closed.append
    relay.on_request = lambda *args: store.handoff("team-01", "engineer", "Actual host handoff")
    try:
        for _ in range(2):
            with pytest.raises(model_relay.LocalRoleClosed):
                relay._request(handler(relay, body))
            relay.on_request = None
    finally:
        relay.stop()
    assert touched == [] and closed == [scope]
    assert requests(store) == []
    held = store.status("team-01")
    assert held["tokens_reserved"] == held["tokens_used"] == held["active_seconds"] == 0
    records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    assert len(records) == 1 and records[0]["event"] == "role_closed"
    assert records[0]["scope"] == scope and records[0]["role"] == "researcher"


def test_new_engineer_http_request_uses_same_global_budget_and_charges_actual_usage(
    tmp_path, monkeypatch
):
    store, body = ledger(tmp_path), request_body()
    admit(store, "earlier", store.inference_context("team-01", "researcher"))
    store.reconcile_inference("earlier", input_tokens=9, output_tokens=2)
    store.handoff("team-01", "engineer", "Continue in the same global budget")
    store.take_handoff("team-01")
    forwarded = []

    def respond(request):
        forwarded.append(json.loads(request.content))
        response = dict(
            id="synthetic-engineer-response",
            model=POLICY.agents.model,
            status="completed",
            output=[],
            usage=dict(input_tokens=16, output_tokens=1, total_tokens=17),
        )
        return httpx.Response(
            200,
            text="data: " + json.dumps(dict(type="response.completed", response=response)) + "\n\n",
        )

    relay = model_relay.ModelRelay(
        tmp_path / "engineer.sock",
        tmp_path / "engineer.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "engineer"),
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
        client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    try:
        relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert len(forwarded) == 1
    assert forwarded[0]["input"][:-1] == body["input"]
    snapshot_item = forwarded[0]["input"][-1]
    assert snapshot_item["type"] == "message" and snapshot_item["role"] == "developer"
    assert len(snapshot_item["content"]) == 1
    assert snapshot_item["content"][0]["type"] == "input_text"
    text = snapshot_item["content"][0]["text"]
    assert (
        f"settled_used=11; reserved=0; remaining={POLICY.evidence.input_output_tokens - 11}; "
        f"limit={POLICY.evidence.input_output_tokens}"
    ) in text
    assert "This request will also be charged" in text
    records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    assert [r["event"] for r in records] == ["request", "usage_observed", "completed"]
    records = [r for r in records if r["event"] != "usage_observed"]
    binding = records[0]["budget_snapshot"]
    assert records[1]["budget_snapshot"] == binding
    assert binding["settled_used"] == 11 and binding["reserved_before"] == 0
    assert binding["remaining_before"] == POLICY.evidence.input_output_tokens - 11
    assert binding["input_index"] == len(body["input"])
    assert (
        binding["message_sha256"]
        == hashlib.sha256(
            json.dumps(snapshot_item, ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    held = store.status("team-01")
    assert held["tokens_used"] == 28 and held["tokens_reserved"] == 0


def test_research_relay_cannot_omit_host_context(tmp_path):
    store = ledger(tmp_path)
    with pytest.raises(ValueError, match="host-bound inference context"):
        model_relay.ModelRelay(
            tmp_path / "missing.sock",
            tmp_path / "missing.jsonl",
            model=POLICY.agents.model,
            effort="max",
            deadline=lambda: time.time() + 60,
            research_ledger=store,
            research_team="team-01",
        )
    assert not (tmp_path / "missing.sock").exists() and requests(store) == []
