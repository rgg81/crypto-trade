"""Organizer-only atomic public resource facts; temporary ledgers and fake HTTP, no inference."""

import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from tests.tournament.v9.test_inference_admission import handler, ledger, request_body, spend

from crypto_trade.tournament.v9 import model_relay
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    InferenceContext,
    InferenceRoleClosed,
    ResearchLedger,
)
from crypto_trade.tournament.v9.policy import POLICY


def reservations(store):
    with store.transaction() as db:
        return [dict(r) for r in db.execute("SELECT * FROM requests ORDER BY rowid")]


def test_public_snapshot_and_reservation_are_one_atomic_state_under_concurrency(tmp_path):
    store = ledger(tmp_path)
    spend(store, 123456)
    context = store.inference_context("team-01", "researcher")
    other = ResearchLedger(store.path)
    entered, attempted, release = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def prepare(counters):
        seen.append(dict(counters))
        entered.set()
        assert release.wait(5)
        return 1000

    def admit(number, target):
        return target.admit_inference(
            "team-01",
            number,
            input_bound=1,
            maximum_output=10,
            context=context,
            prepare_input=prepare,
        )

    def second():
        attempted.set()
        with pytest.raises(InferenceAdmissionRefused, match="admission refused") as caught:
            admit("second", other)
        assert caught.value.reason == "outstanding_usage"

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(admit, "first", store)
        try:
            assert entered.wait(5)
            competing = pool.submit(second)
            assert attempted.wait(5)
        finally:
            release.set()
        assert first.result(timeout=5) == 10
        competing.result(timeout=5)
    assert seen == [
        dict(
            settled_used=123456,
            reserved_before=0,
            remaining_before=POLICY.evidence.input_output_tokens - 123456,
            limit=POLICY.evidence.input_output_tokens,
        )
    ]
    assert store.status("team-01")["tokens_reserved"] == 1010
    assert reservations(store)[-1]["reserved"] == 1010
    assert not any(r["id"] == "second" for r in reservations(store))
    store.reconcile_inference("first", input_tokens=20, output_tokens=5)
    assert store.status("team-01")["tokens_used"] == 123481


@pytest.mark.parametrize(
    "case",
    ["pending", "overrun", "stopped", "expired", "queued", "consumed", "aba", "role", "team"],
)
def test_counter_preparation_never_precedes_authority_clock_or_unknown_usage_checks(tmp_path, case):
    now = [1000.0]
    store = ResearchLedger(tmp_path / "research.sqlite", now=lambda: now[0])
    store.start("team-01")
    context = store.inference_context("team-01", "researcher")
    if case == "pending":
        store.reserve_inference("team-01", "unknown", input_bound=1, maximum_output=1)
    elif case == "overrun":
        store.reserve_inference("team-01", "unknown", input_bound=1, maximum_output=1)
        with pytest.raises(BudgetExceeded):
            store.reconcile_inference("unknown", input_tokens=3, output_tokens=0)
    elif case == "stopped":
        store.stop("team-01")
    elif case == "expired":
        now[0] += 3600
    elif case in ("queued", "consumed", "aba"):
        store.handoff("team-01", "engineer", "Host role transfer")
        if case != "queued":
            store.take_handoff("team-01")
        if case == "aba":
            store.handoff("team-01", "researcher", "Host role return")
            store.take_handoff("team-01")
    else:
        context = InferenceContext("team-02" if case == "team" else "team-01", "engineer", 0)
    before, rows = store.status("team-01"), reservations(store)
    seen = []
    with pytest.raises((InferenceAdmissionRefused, InferenceRoleClosed, ValueError)):
        store.admit_inference(
            "team-01",
            "refused",
            input_bound=1,
            maximum_output=1,
            context=context,
            prepare_input=lambda counters: seen.append(counters) or 1,
        )
    assert seen == [] and reservations(store) == rows
    assert store.status("team-01") == before


@pytest.mark.parametrize("invalid", [None, False, -1, "100", "raise"])
def test_bad_host_preparation_rolls_back_without_reserving_or_charging(tmp_path, invalid):
    # A fixed fixture clock lets full-state equality detect mutations rather than wall time.
    store = ResearchLedger(tmp_path / "research.sqlite", now=lambda: 1000.0)
    store.start("team-01")
    before = store.status("team-01")

    def prepare(counters):
        assert counters == dict(
            settled_used=0,
            reserved_before=0,
            remaining_before=POLICY.evidence.input_output_tokens,
            limit=POLICY.evidence.input_output_tokens,
        )
        if invalid == "raise":
            raise ValueError("host formatting failed")
        return invalid

    with pytest.raises(ValueError):
        store.admit_inference(
            "team-01",
            "invalid",
            input_bound=1,
            maximum_output=1,
            context=store.inference_context("team-01", "researcher"),
            prepare_input=prepare,
        )
    assert reservations(store) == [] and store.status("team-01") == before


@pytest.mark.parametrize("omitted_output", [False, True])
@pytest.mark.parametrize("fits", [False, True])
def test_actual_forwarded_envelope_counts_default_output_and_counter_before_any_resources(
    tmp_path, monkeypatch, omitted_output, fits
):
    store, body = ledger(tmp_path), request_body()
    if omitted_output:
        body.pop("max_output_tokens")
    original = copy.deepcopy(body)
    candidate, _ = model_relay.resource_snapshot(
        dict(body, max_output_tokens=body.get("max_output_tokens", 32768)),
        dict(
            settled_used=0,
            reserved_before=0,
            remaining_before=POLICY.evidence.input_output_tokens,
            limit=POLICY.evidence.input_output_tokens,
        ),
        compaction=False,
    )
    envelope = len(json.dumps(candidate, ensure_ascii=True, separators=(",", ":")).encode())
    maximum = envelope if fits else envelope - 1
    assert len(json.dumps(body).encode()) < maximum
    monkeypatch.setattr(model_relay, "MAX_REQUEST_BYTES", maximum)
    forwarded, credentials = [], []

    def credential():
        credentials.append(True)
        return model_relay.Credentials("https://api.openai.com/v1/responses", {})

    def respond(request):
        forwarded.append(request.content)
        response = dict(
            id="synthetic-snapshot",
            model=POLICY.agents.model,
            status="completed",
            output=[],
            usage=dict(input_tokens=10, output_tokens=1, total_tokens=11),
        )
        return httpx.Response(
            200,
            text="data: " + json.dumps(dict(type="response.completed", response=response)) + "\n\n",
        )

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "records.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        credentials=credential,
        client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
        research_ledger=store,
        research_team="team-01",
        research_context=store.inference_context("team-01", "researcher"),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    try:
        if fits:
            relay._request(handler(relay, body))
        else:
            with pytest.raises(model_relay.RelayError, match="request envelope"):
                relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert body == original
    if fits:
        assert credentials == [True] and len(forwarded) == 1
        assert len(forwarded[0]) == maximum
        records = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
        expanded_bound = (
            len(json.dumps(json.loads(forwarded[0]), ensure_ascii=True).encode()) + 4096
        )
        assert records[0]["admission"]["input_bound"] == expanded_bound
        assert store.status("team-01")["tokens_used"] == 11
        assert store.status("team-01")["tokens_reserved"] == 0
    else:
        assert credentials == forwarded == reservations(store) == []
        assert not relay.ledger.exists()


def test_counter_insertion_is_ephemeral_and_public_only_across_requests():
    original = request_body()
    before = copy.deepcopy(original)
    for used in (0, 123456, POLICY.evidence.input_output_tokens - 1):
        result, binding = model_relay.resource_snapshot(
            original,
            dict(
                settled_used=used,
                reserved_before=0,
                remaining_before=POLICY.evidence.input_output_tokens - used,
                limit=POLICY.evidence.input_output_tokens,
            ),
            compaction=False,
        )
        assert original == before and result["input"][:-1] == original["input"]
        assert len(result["input"]) == len(original["input"]) + 1
        assert binding["settled_used"] == used
        assert binding["remaining_before"] == POLICY.evidence.input_output_tokens - used
        assert set(binding) == {
            "settled_used",
            "reserved_before",
            "remaining_before",
            "limit",
            "input_index",
            "message_bytes",
            "message_sha256",
            "input_before_sha256",
            "input_after_sha256",
        }
