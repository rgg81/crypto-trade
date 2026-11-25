"""Host-only context maintenance: durable admission, exact native transition, no inference."""

import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from tests.tournament.v9 import test_codex_raw_events as raw
from tests.tournament.v9.test_inference_admission import handler, ledger, request_body, spend
from tests.tournament.v9.test_native_qualification import provider_records

from crypto_trade.tournament.v9 import codex_rpc, launch_rehearsal, model_relay
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import (
    InferenceAdmissionRefused,
    InferenceContextPressure,
    InferenceRoleClosed,
    ResearchLedger,
)
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.streams import StallTracker

TEAM = "team-01"
THREAD = raw.THREAD
TURN = "12345678-1234-4234-9234-123456789abd"
COMPACT = "12345678-1234-4234-9234-123456789abe"
CONTINUE = "12345678-1234-4234-9234-123456789abf"
SCOPE = dict(thread_id=THREAD, turn_id=TURN, compaction=False)
NUMBER = "a" * 32


def admit(store, number=NUMBER, *, context=None, scope=None, bound=6000):
    return store.admit_inference(
        TEAM,
        number,
        input_bound=bound,
        maximum_output=100,
        context=context or store.inference_context(TEAM, "researcher"),
        maintenance_scope=SCOPE if scope is None else scope,
    )


def test_one_claim_survives_refusal_reopen_and_concurrent_attempts_without_any_reservation(
    tmp_path,
):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 5000
    spend(store, spent)

    def attempt(n):
        try:
            admit(ResearchLedger(store.path), f"{n:032x}")
        except InferenceContextPressure:
            return "pressure"
        except InferenceAdmissionRefused:
            return "terminal"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, (1, 2))) == ["pressure", "terminal"]
    with pytest.raises(InferenceAdmissionRefused) as refused:
        admit(ResearchLedger(store.path), "3" * 32)
    assert type(refused.value) is InferenceAdmissionRefused
    held = store.status(TEAM)
    assert held["tokens_used"] == spent and held["tokens_reserved"] == 0
    with store.transaction() as db:
        claims = list(db.execute("SELECT * FROM context_maintenance"))
        requests = list(db.execute("SELECT * FROM requests"))
    assert len(claims) == len(requests) == 1
    assert claims[0]["thread_id"] == THREAD and claims[0]["turn_id"] == TURN
    assert requests[0]["status"] == "complete"


@pytest.mark.parametrize("case", ["unknown", "overrun", "deadline", "stale", "aba", "scope"])
def test_other_denials_cannot_claim_maintenance_or_clear_usage(tmp_path, case):
    store = ledger(tmp_path)
    context = store.inference_context(TEAM, "researcher")
    spent = POLICY.evidence.input_output_tokens - 5000
    spend(store, spent)
    scope = dict(SCOPE)
    expected = (InferenceAdmissionRefused, InferenceRoleClosed, ValueError)
    if case in ("unknown", "overrun"):
        store.reserve_inference(TEAM, "unknown", input_bound=1, maximum_output=0)
        if case == "overrun":
            with store.transaction() as db:
                db.execute("UPDATE requests SET status='overrun' WHERE id='unknown'")
    elif case == "deadline":
        store.now = lambda: time.time() + 3601
    elif case in ("stale", "aba"):
        store.handoff(TEAM, "engineer", "fixture handoff")
        store.take_handoff(TEAM)
        if case == "aba":
            store.handoff(TEAM, "researcher", "fixture handback")
            store.take_handoff(TEAM)
    else:
        scope["compaction"] = True
    with pytest.raises(expected):
        admit(store, context=context, scope=scope)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM context_maintenance").fetchone()[0] == 0
    assert store.status(TEAM)["tokens_used"] == spent
    if case == "unknown":
        assert store.status(TEAM)["tokens_reserved"] == 1


def test_output_headroom_and_input_pressure_share_one_durable_allowance(tmp_path):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 5000
    spend(store, spent)
    context = store.inference_context(TEAM, "researcher")
    with pytest.raises(InferenceContextPressure) as pressure:
        store.admit_inference(
            TEAM,
            NUMBER,
            input_bound=4950,
            maximum_output=100,
            context=context,
            maintenance_scope=SCOPE,
        )
    assert pressure.value.reason == "output_headroom_exceeds_remaining"
    assert pressure.value.remaining_tokens == 5000
    with store.transaction() as db:
        claim = dict(db.execute("SELECT * FROM context_maintenance").fetchone())
    assert claim["input_bound"] == 4950 and claim["remaining_tokens"] == 5000
    assert claim["refused_request_id"] == NUMBER
    with pytest.raises(InferenceAdmissionRefused) as second:
        admit(ResearchLedger(store.path), "b" * 32)
    assert type(second.value) is InferenceAdmissionRefused
    assert second.value.reason == "input_bound_exceeds_remaining"
    assert store.status(TEAM)["tokens_used"] == spent
    assert store.status(TEAM)["tokens_reserved"] == 0


def pressure_record():
    return dict(
        event="context_pressure",
        id=NUMBER,
        team=TEAM,
        role="researcher",
        handoff_seq=0,
        scope=dict(SCOPE),
        reason="input_bound_exceeds_remaining",
        input_bound=6000,
        requested_maximum_output=100,
        remaining_tokens=5000,
        observed_monotonic_ns=1,
        deadline=10000000000.0,
    )


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(raw, "TURN", TURN)
    result = raw.Wire()
    result.request.team = TEAM
    result.bootstrap()
    result.attest()
    result.rpc.maintenance_resources = lambda: dict(
        remaining_tokens=4800, deadline=result.rpc._maintenance["original_deadline"]
    )
    return result


def native_error(**changes):
    params = dict(
        threadId=THREAD,
        turnId=TURN,
        willRetry=False,
        error=dict(codexErrorInfo="contextWindowExceeded"),
    )
    params.update(changes)
    return dict(method="error", params=params)


def failed_turn():
    return dict(
        method="turn/completed",
        params=dict(
            threadId=THREAD,
            turn=dict(id=TURN, status="failed", error=dict(codexErrorInfo="contextWindowExceeded")),
        ),
    )


def start_maintenance(wire):
    events = wire.rpc.context_pressure(pressure_record())
    events += wire.rpc.feed(native_error())
    events += wire.rpc.feed(failed_turn())
    assert not wire.closed
    assert any(r.get("method") == "thread/compact/start" for r in wire.sent)
    wire.reply("thread/compact/start", {})
    wire.rpc.feed(dict(method="turn/started", params=dict(threadId=THREAD, turn=dict(id=COMPACT))))
    return events


def test_same_rpc_process_compacts_then_continues_without_closing_or_stall_credit(wire):
    observed = []
    wire.rpc.maintenance_observer = observed.append
    events = start_maintenance(wire)
    wire.rpc.attest_provider(POLICY.agents.model, {}, compaction=True)
    events += wire.rpc.feed(
        dict(
            method="turn/completed",
            params=dict(threadId=THREAD, turn=dict(id=COMPACT, status="completed")),
        )
    )
    wire.reply("turn/start", dict(turn=dict(id=CONTINUE)))
    events += wire.rpc.attest_provider(POLICY.agents.model, {})
    assert not wire.closed and wire.rpc.thread_id == THREAD
    assert observed[-1]["phase"] == "completed"
    assert observed[-1]["compaction_turn_id"] == COMPACT
    assert observed[-1]["continuation_turn_id"] == CONTINUE
    continuation = [r for r in wire.sent if r.get("method") == "turn/start"][-1]
    text = continuation["params"]["input"][0]["text"]
    assert "remaining input/output tokens: 4800" in text
    assert "10000000000.0 Unix seconds" in text
    assert "no allowance or time was added" in text
    assert [r.get("method") for r in wire.sent].count("thread/start") == 1
    assert not any(r.get("method") in ("turn/interrupt", "thread/resume") for r in wire.sent)
    tracker = StallTracker()
    for n, event in enumerate(events):
        tracker.feed(event, float(n))
    assert tracker.close(100) == 0 and tracker.stalls == 0
    with pytest.raises(codex_rpc.ProtocolError):
        wire.rpc.context_pressure(pressure_record())


@pytest.mark.parametrize(
    "change", [None, "wrong_reason", "input_does_not_fit", "already_fits", "boolean", "missing"]
)
def test_rpc_requires_truthful_output_headroom_bounds_before_arming(wire, change):
    pressure = pressure_record()
    pressure.update(reason="output_headroom_exceeds_remaining", input_bound=4950)
    if change == "wrong_reason":
        pressure["reason"] = "input_bound_exceeds_remaining"
    elif change == "input_does_not_fit":
        pressure["input_bound"] = 5000
    elif change == "already_fits":
        pressure["requested_maximum_output"] = 50
    elif change == "boolean":
        pressure["requested_maximum_output"] = True
    elif change == "missing":
        pressure.pop("requested_maximum_output")
    if change is not None:
        with pytest.raises(codex_rpc.ProtocolError):
            wire.rpc.context_pressure(pressure)
        assert wire.rpc._maintenance is None
    else:
        wire.rpc.context_pressure(pressure)
        assert wire.rpc._maintenance["reason"] == "output_headroom_exceeds_remaining"
        assert wire.rpc._maintenance["input_bound"] == 4950
        assert wire.rpc._maintenance["remaining_tokens"] == 5000
        assert wire.rpc._maintenance["requested_maximum_output"] == 100
        wire.rpc.feed(native_error())
        wire.rpc.feed(failed_turn())
        assert not wire.closed
        assert [r.get("method") for r in wire.sent].count("thread/compact/start") == 1


@pytest.mark.parametrize("change", ["unarmed", "wrong_scope", "wrong_error", "retry", "no_error"])
def test_unmatched_or_model_authored_errors_cannot_trigger_compaction(wire, change):
    if change != "unarmed":
        wire.rpc.context_pressure(pressure_record())
    message = native_error()
    if change == "wrong_scope":
        message["params"]["turnId"] = CONTINUE
    elif change == "wrong_error":
        message["params"]["error"]["codexErrorInfo"] = "other"
    elif change == "retry":
        message["params"]["willRetry"] = True
    elif change == "no_error":
        message = failed_turn()
    result = wire.rpc.feed(message)
    assert wire.closed and result[-1]["is_error"]
    assert not any(r.get("method") == "thread/compact/start" for r in wire.sent)


@pytest.mark.parametrize("failure", ["failed", "unattested"])
def test_failed_or_unattested_manual_compaction_is_terminal(wire, failure):
    start_maintenance(wire)
    result = wire.rpc.feed(
        dict(
            method="turn/completed",
            params=dict(
                threadId=THREAD,
                turn=dict(id=COMPACT, status="failed" if failure == "failed" else "completed"),
            ),
        )
    )
    assert wire.closed and result[-1]["is_error"]
    assert [r.get("method") for r in wire.sent].count("turn/start") == 1


@pytest.mark.parametrize("change", ["missing", "deadline", "negative", "oversize"])
def test_maintenance_cannot_guess_or_extend_resources(wire, change):
    start_maintenance(wire)
    wire.rpc.attest_provider(POLICY.agents.model, {}, compaction=True)
    facts = dict(remaining_tokens=4800, deadline=10000000000.0)
    if change == "missing":
        wire.rpc.maintenance_resources = None
    else:
        if change == "deadline":
            facts["deadline"] += 1
        elif change == "negative":
            facts["remaining_tokens"] = -1
        else:
            facts["remaining_tokens"] = POLICY.evidence.input_output_tokens + 1
        wire.rpc.maintenance_resources = lambda: facts
    result = wire.rpc.feed(
        dict(
            method="turn/completed",
            params=dict(threadId=THREAD, turn=dict(id=COMPACT, status="completed")),
        )
    )
    assert wire.closed and result[-1]["is_error"]
    assert [r.get("method") for r in wire.sent].count("turn/start") == 1


@pytest.mark.parametrize("compaction", [False, True])
def test_relay_headroom_denial_never_forwards_a_clipped_output_or_spends_unknown_usage(
    tmp_path, monkeypatch, compaction
):
    store = ledger(tmp_path)
    spent = POLICY.evidence.input_output_tokens - 10000
    spend(store, spent)
    callbacks, credentials = [], []
    body = request_body()
    if compaction:
        from crypto_trade.tournament.v9.base_instructions import COMPACTION_PROMPT

        body["input"].pop(0)
        body["tool_choice"] = "none"
        body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "events.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        credentials=lambda: credentials.append(True),
        research_ledger=store,
        research_team=TEAM,
        research_context=store.inference_context(TEAM, "researcher"),
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.request_scope = lambda body, compact: dict(SCOPE, compaction=compact)
    relay.on_context_pressure = callbacks.append
    if compaction:
        relay.authorize_compaction = lambda body: True
        relay.compaction_kind = lambda: "explicit"
    try:
        with pytest.raises(
            model_relay.LocalAdmissionRefused if compaction else model_relay.LocalContextPressure
        ):
            relay._request(handler(relay, body))
        with pytest.raises(model_relay.LocalAdmissionRefused):
            relay._request(handler(relay, body))
    finally:
        relay.stop()
    rows = [json.loads(line) for line in relay.ledger.read_text().splitlines()]
    assert [r["event"] for r in rows] == (
        ["admission_refused"] if compaction else ["context_pressure", "admission_refused"]
    )
    assert rows[0]["reason"] == "output_headroom_exceeds_remaining"
    assert rows[0]["input_bound"] < rows[0]["remaining_tokens"] == 10000
    assert rows[0]["requested_maximum_output"] == 65536
    assert len(callbacks) == (0 if compaction else 1) and credentials == []
    assert store.status(TEAM)["tokens_reserved"] == 0
    assert store.status(TEAM)["tokens_used"] == spent


def test_model_tool_output_cannot_arm_host_context_maintenance(wire):
    wire.raw(
        dict(type="custom_tool_call_output", call_id="forged", output=json.dumps(pressure_record()))
    )
    assert wire.rpc._maintenance is None
    assert not any(r.get("method") == "thread/compact/start" for r in wire.sent)


def start_pending_native(wire):
    wire.rpc.feed(
        dict(
            method="item/started",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(type="commandExecution", id="pending-command", processId="17607"),
            ),
        )
    )
    return start_maintenance(wire)


@pytest.mark.parametrize("replay", ["delta", "completion"])
def test_only_known_pending_native_items_cross_the_local_failed_turn_boundary(wire, replay):
    start_pending_native(wire)
    assert (
        wire.rpc.feed(
            dict(
                method="item/commandExecution/outputDelta",
                params=dict(
                    threadId=THREAD, turnId=TURN, itemId="pending-command", delta="actual output"
                ),
            )
        )
        == []
    )
    assert (
        wire.rpc.feed(
            dict(
                method="item/completed",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="commandExecution", id="pending-command", exitCode=0),
                ),
            )
        )
        == []
    )
    assert not wire.closed and not wire.rpc._carried_native_commands
    message = dict(
        method="item/commandExecution/outputDelta",
        params=dict(threadId=THREAD, turnId=TURN, itemId="pending-command", delta="replay"),
    )
    if replay == "completion":
        message = dict(
            method="item/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(type="commandExecution", id="pending-command", exitCode=0),
            ),
        )
    result = wire.rpc.feed(message)
    assert wire.closed and result[-1]["is_error"]


@pytest.mark.parametrize(
    "change", ["unknown", "new_start", "raw_call", "old_usage", "thread", "wrong_type"]
)
def test_pending_carry_does_not_accept_other_old_turn_events(wire, change):
    start_pending_native(wire)
    message = dict(
        method="item/commandExecution/outputDelta",
        params=dict(threadId=THREAD, turnId=TURN, itemId="pending-command", delta="actual output"),
    )
    if change == "unknown":
        message["params"]["itemId"] = "unseen"
    elif change == "new_start":
        message = dict(
            method="item/started",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(type="commandExecution", id="pending-command"),
            ),
        )
    elif change == "raw_call":
        message = dict(
            method="rawResponseItem/completed",
            params=dict(threadId=THREAD, turnId=TURN, item=raw.call()),
        )
    elif change == "old_usage":
        message["method"] = "thread/tokenUsage/updated"
    elif change == "thread":
        message["params"]["threadId"] = CONTINUE
    else:
        message = dict(
            method="item/completed",
            params=dict(
                threadId=THREAD, turnId=TURN, item=dict(type="agentMessage", id="pending-command")
            ),
        )
    result = wire.rpc.feed(message)
    assert wire.closed and result[-1]["is_error"]


@pytest.mark.parametrize("replay", ["delta", "completion"])
def test_pressure_armed_completion_is_consumed_before_failed_turn(wire, replay):
    wire.rpc.feed(
        dict(
            method="item/started",
            params=dict(
                threadId=THREAD, turnId=TURN, item=dict(type="commandExecution", id="early-command")
            ),
        )
    )
    wire.rpc.context_pressure(pressure_record())
    completed = dict(
        method="item/completed",
        params=dict(
            threadId=THREAD,
            turnId=TURN,
            item=dict(type="commandExecution", id="early-command", exitCode=0),
        ),
    )
    wire.rpc.feed(completed)
    assert not wire.rpc._carried_native_commands
    wire.rpc.feed(native_error())
    wire.rpc.feed(failed_turn())
    replayed = (
        completed
        if replay == "completion"
        else dict(
            method="item/commandExecution/outputDelta",
            params=dict(
                threadId=THREAD, turnId=TURN, itemId="early-command", delta="forged replay"
            ),
        )
    )
    result = wire.rpc.feed(replayed)
    assert wire.closed and result[-1]["is_error"]


def proof_fixture():
    pressure = pressure_record()
    claim = {
        k: pressure[k] for k in ("team", "role", "handoff_seq", "input_bound", "remaining_tokens")
    }
    claim.update(thread_id=THREAD, turn_id=TURN, refused_request_id=NUMBER)
    state = dict(
        phase="completed",
        id=NUMBER,
        scope=dict(SCOPE),
        team=TEAM,
        role="researcher",
        handoff_seq=0,
        reason=pressure["reason"],
        input_bound=pressure["input_bound"],
        remaining_tokens=pressure["remaining_tokens"],
        requested_maximum_output=pressure["requested_maximum_output"],
        compaction_turn_id=COMPACT,
        continuation_turn_id=CONTINUE,
        compaction_attested=True,
        original_deadline=10000000000.0,
        continuation_resources=dict(remaining_tokens=4890, deadline=10000000000.0),
        observed_monotonic_ns=5,
    )
    records = provider_records(compact=True, number="compact") + provider_records(number="retry")
    for n, r in enumerate(records):
        r.update(
            scope=dict(thread_id=THREAD, turn_id=COMPACT if n < 2 else CONTINUE, compaction=n < 2),
            compaction_kind="explicit" if n < 2 else None,
            observed_monotonic_ns=(2, 3, 4, 6)[n],
            transport_classification="actual_provider_transport",
        )
        if n < 2:
            r["tools_sha256"] = digest([])
        if r["event"] == "completed":
            r["response_id"] = "response-" + r["id"]
            r["executables"] = []
    item = dict(type="contextCompaction", id="native-item")
    return dict(
        claim=claim,
        pressure=pressure,
        state=state,
        provider_records=records,
        native_error=native_error(),
        native_failed_turn=failed_turn(),
        native_compaction=[
            dict(method=m, params=dict(threadId=THREAD, turnId=COMPACT, item=dict(item)))
            for m in ("item/started", "item/completed")
        ],
        native_positions=[1, 2, 3, 4],
        request_ids=["compact", "retry"],
        reservations=[
            dict(id=n, status="complete", usage=110, reserved=1000) for n in ("compact", "retry")
        ],
    )


def test_genuine_evidence_requires_precisely_the_matching_local_manual_transition():
    proof = proof_fixture()
    assert launch_rehearsal.valid_context_maintenance(proof)
    for change in (
        "claim",
        "scope",
        "auto",
        "usage",
        "error",
        "order",
        "input",
        "synthetic",
        "uncharged",
        "reserved_refusal",
        "executable",
        "missing_item",
        "missing_turn",
    ):
        bad = copy.deepcopy(proof)
        if change == "claim":
            bad["claim"]["refused_request_id"] = "b" * 32
        elif change == "scope":
            bad["state"]["continuation_turn_id"] = TURN
        elif change == "auto":
            bad["provider_records"][0]["compaction_kind"] = "automatic"
        elif change == "usage":
            bad["provider_records"][1].pop("usage")
        elif change == "error":
            bad["native_error"]["params"]["error"]["codexErrorInfo"] = "other"
        elif change == "order":
            bad["native_positions"] = [1, 3, 2, 4]
        elif change == "input":
            bad["pressure"]["remaining_tokens"] = 9999
        elif change == "synthetic":
            bad["provider_records"][0]["transport_classification"] = "synthetic"
        elif change == "uncharged":
            bad["reservations"][0]["status"] = "reserved"
        elif change == "reserved_refusal":
            bad["request_ids"].append(NUMBER)
        elif change == "executable":
            bad["provider_records"][1]["executables"] = ["exec"]
        elif change == "missing_item":
            for item in bad["native_compaction"]:
                item["params"]["item"]["id"] = None
        else:
            bad["state"]["compaction_turn_id"] = None
        assert not launch_rehearsal.valid_context_maintenance(bad), change


@pytest.mark.parametrize("change", [None, "reason", "bound", "maximum", "state", "claim"])
def test_headroom_recovery_proof_binds_actual_input_requested_output_and_shared_claim(change):
    proof = proof_fixture()
    proof["pressure"].update(reason="output_headroom_exceeds_remaining", input_bound=4950)
    proof["claim"]["input_bound"] = 4950
    proof["state"].update(reason="output_headroom_exceeds_remaining", input_bound=4950)
    if change == "reason":
        proof["pressure"]["reason"] = "input_bound_exceeds_remaining"
    elif change == "bound":
        proof["pressure"]["input_bound"] = 5000
    elif change == "maximum":
        proof["pressure"]["requested_maximum_output"] = 50
    elif change == "state":
        proof["state"]["requested_maximum_output"] = 101
    elif change == "claim":
        proof["claim"]["input_bound"] = 5050
    assert launch_rehearsal.valid_context_maintenance(proof) is (change is None)


def test_evidence_distinguishes_completion_before_the_failed_turn_from_a_cross_turn_carry():
    proof = proof_fixture()
    origin = dict(item_id="early-command", thread_id=THREAD, turn_id=TURN, type="commandExecution")
    proof["state"]["pending_native_items"] = [origin]
    proof["native_positions"] = [3, 4, 5, 6]
    pair = dict(
        start_position=1,
        end_position=2,
        completed_after_error=False,
        started=dict(
            method="item/started",
            params=dict(
                threadId=THREAD, turnId=TURN, item=dict(type="commandExecution", id="early-command")
            ),
        ),
        completed=dict(
            method="item/completed",
            params=dict(
                threadId=THREAD, turnId=TURN, item=dict(type="commandExecution", id="early-command")
            ),
        ),
    )
    proof["native_pending_commands"] = [pair]
    assert launch_rehearsal.valid_context_maintenance(proof)
    pair["completed_after_error"] = True
    assert not launch_rehearsal.valid_context_maintenance(proof)


@pytest.mark.parametrize("bad", [None, "duplicate", "scope", "settlement", "transport", "early"])
def test_recovery_proof_selects_first_pair_while_retaining_later_calls_for_global_accounting(bad):
    proof = proof_fixture()
    compact_request, compact_complete, first_request, first_complete = proof["provider_records"]
    later = provider_records(number="later")
    for n, row in enumerate(later):
        row.update(
            scope=dict(thread_id=THREAD, turn_id=CONTINUE, compaction=False),
            compaction_kind=None,
            observed_monotonic_ns=7 + n,
            transport_classification="actual_provider_transport",
        )
        if row["event"] == "completed":
            row["response_id"] = "response-later"
    events = [
        proof["pressure"],
        compact_request,
        compact_complete,
        first_request,
        dict(event="context_maintenance", **proof["state"]),
        first_complete,
        *later,
    ]
    requests = [
        *proof["reservations"],
        dict(id="later", status="complete", usage=110, reserved=1000),
    ]
    native = [proof["native_error"], proof["native_failed_turn"], *proof["native_compaction"]]
    if bad == "duplicate":
        events.append(dict(first_complete))
    elif bad == "scope":
        first_complete["scope"]["thread_id"] = CONTINUE
    elif bad == "settlement":
        requests[1]["usage"] += 1
    elif bad == "transport":
        first_complete["transport_classification"] = "synthetic"
    elif bad == "early":
        later[0]["observed_monotonic_ns"] = 3
    if bad is not None:
        with pytest.raises(ValueError):
            launch_rehearsal.context_maintenance_evidence(
                [proof["claim"]], events, native, requests
            )
    else:
        before = copy.deepcopy(events)
        actual = launch_rehearsal.context_maintenance_evidence(
            [proof["claim"]], events, native, requests
        )
        assert len(actual) == 1
        assert [r["id"] for r in actual[0]["provider_records"]] == [
            "compact",
            "compact",
            "retry",
            "retry",
        ]
        assert events == before
        assert [r["id"] for r in events if r.get("event") == "completed"] == [
            "compact",
            "retry",
            "later",
        ]
        assert sum(r["usage"] for r in requests) == 330


def empty_poll(**changes):
    params = dict(
        threadId=THREAD, turnId=TURN, itemId="pending-command", processId="17607", stdin=""
    )
    params.update(changes)
    return dict(method="item/commandExecution/terminalInteraction", params=params)


@pytest.mark.parametrize("phase", ["compacting", "continuing"])
def test_authenticated_empty_polls_cross_only_the_already_carried_process(wire, phase):
    start_pending_native(wire)
    if phase == "continuing":
        wire.rpc.attest_provider(POLICY.agents.model, {}, compaction=True)
        wire.rpc.feed(
            dict(
                method="turn/completed",
                params=dict(threadId=THREAD, turn=dict(id=COMPACT, status="completed")),
            )
        )
        wire.reply("turn/start", dict(turn=dict(id=CONTINUE)))
        wire.rpc.attest_provider(POLICY.agents.model, {})
    before = len(wire.sent)
    for _ in range(3):
        assert wire.rpc.feed(empty_poll()) == []
    assert not wire.closed and len(wire.sent) == before
    assert wire.rpc._carried_native_commands["pending-command"]["process_id"] == "17607"
    wire.rpc.feed(
        dict(
            method="item/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(type="commandExecution", id="pending-command", exitCode=0),
            ),
        )
    )
    result = wire.rpc.feed(empty_poll())
    assert wire.closed and result[-1]["is_error"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("stdin", "input"),
        ("stdin", "\n"),
        ("processId", "other-process"),
        ("itemId", "new-item"),
        ("threadId", CONTINUE),
        ("turnId", CONTINUE),
        *[(key, 1) for key in ("threadId", "turnId", "itemId", "processId", "stdin")],
    ],
)
def test_empty_poll_carry_rejects_input_unknown_identity_and_nonstring_metadata(wire, field, value):
    start_pending_native(wire)
    result = wire.rpc.feed(empty_poll(**{field: value}))
    assert wire.closed and result[-1]["is_error"]


@pytest.mark.parametrize("change", ["missing", "extra", "late_binding"])
def test_empty_poll_metadata_is_exact_and_cannot_establish_a_late_process_binding(wire, change):
    if change == "late_binding":
        wire.rpc.feed(
            dict(
                method="item/started",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="commandExecution", id="pending-command"),
                ),
            )
        )
        start_maintenance(wire)
    else:
        start_pending_native(wire)
    message = empty_poll()
    if change == "missing":
        message["params"].pop("stdin")
    elif change == "extra":
        message["params"]["extra"] = "metadata"
    result = wire.rpc.feed(message)
    assert wire.closed and result[-1]["is_error"]


def poll_proof():
    proof = proof_fixture()
    origin = dict(
        item_id="pending-command",
        process_id="17607",
        thread_id=THREAD,
        turn_id=TURN,
        type="commandExecution",
    )
    proof["state"]["pending_native_items"] = [origin]
    proof["native_positions"] = [3, 4, 5, 6]
    proof["native_pending_commands"] = [
        dict(
            start_position=1,
            end_position=8,
            completed_after_error=True,
            started=dict(
                method="item/started",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="commandExecution", id="pending-command", processId="17607"),
                ),
            ),
            completed=dict(
                method="item/completed",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="commandExecution", id="pending-command"),
                ),
            ),
            empty_polls=[empty_poll(), empty_poll()],
            empty_poll_positions=[2, 7],
        )
    ]
    return proof


@pytest.mark.parametrize(
    "change", [None, "stdin", "process", "start_process", "type", "extra", "after_completion"]
)
def test_genuine_poll_proof_requires_start_bound_process_and_empty_in_life_metadata(change):
    proof = poll_proof()
    if change == "stdin":
        proof["native_pending_commands"][0]["empty_polls"][0]["params"]["stdin"] = "x"
    elif change == "process":
        proof["state"]["pending_native_items"][0]["process_id"] = "other"
    elif change == "start_process":
        proof["native_pending_commands"][0]["started"]["params"]["item"]["processId"] = "other"
    elif change == "type":
        proof["native_pending_commands"][0]["empty_polls"][0]["params"]["processId"] = 17607
    elif change == "extra":
        proof["native_pending_commands"][0]["empty_polls"][0]["params"]["extra"] = "x"
    elif change == "after_completion":
        proof["native_pending_commands"][0]["empty_poll_positions"][1] = 9
    assert launch_rehearsal.valid_context_maintenance(proof) is (change is None)


def deadline_proof(tmp_path):
    from crypto_trade.tournament.v9.clock import BudgetClock

    proof = poll_proof()
    now = [1700000000.0]
    store = ResearchLedger(tmp_path / "deadline.sqlite", now=lambda: now[0])
    store.start(TEAM)
    spend(store, 245000)
    for number in ("compact", "retry"):
        store.reserve_inference(TEAM, number, input_bound=100, maximum_output=10)
        store.reconcile_inference(number, input_tokens=100, output_tokens=10)
    clock = BudgetClock(
        tmp_path / "clock.json", team=TEAM, round_id="research", budget_seconds=3600
    )
    clock.start_segment("native-segment", now[0])
    began = now[0]
    now[0] += 3601
    clock.end_segment(now[0], stall_seconds=0)
    store.stop(TEAM, ended_at=now[0])
    with store.transaction() as db:
        requests = [dict(r) for r in db.execute("SELECT * FROM requests")]
    process = dict(
        role="researcher",
        segment="native-segment",
        exit_code=-15,
        argv=["bwrap", "--unshare-pid", "--die-with-parent", "codex", "app-server"],
        stream_log=str(tmp_path / "native.rpc.jsonl"),
        cleanup_required=False,
        receipt=dict(started=began, ended=now[0], exit_code=-15, init_ok=True, is_error=True),
    )
    binding = dict(
        outcome="unfinished_at_authenticated_deadline_exit",
        team=TEAM,
        role="researcher",
        thread_id=THREAD,
        coordinator_status="finished",
        clock=json.loads((tmp_path / "clock.json").read_text()),
        ledger=store.status(TEAM),
        requests=requests,
        process=process,
        remaining_seconds=0,
        native_stream_log=process["stream_log"],
        native_count=9,
        kill_failed=False,
        wall_bound_exhausted=False,
        terminal_events=[],
    )
    proof["pressure"]["deadline"] = began + 3600
    proof["state"]["original_deadline"] = began + 3600
    proof["state"]["continuation_resources"]["deadline"] = began + 3600
    pair = proof["native_pending_commands"][0]
    pair.update(
        completed=None, end_position=None, completed_after_error=None, deadline_exit=binding
    )
    return proof


def test_infinite_pending_wait_has_a_separate_authenticated_deadline_exit_outcome(tmp_path):
    proof = deadline_proof(tmp_path)
    assert launch_rehearsal.valid_context_maintenance(proof)
    pair = proof["native_pending_commands"][0]
    assert pair["completed"] is None and pair["end_position"] is None
    assert pair["deadline_exit"]["outcome"] == "unfinished_at_authenticated_deadline_exit"
    records = proof["provider_records"]
    events = [
        proof["pressure"],
        *records[:3],
        dict(event="context_maintenance", **proof["state"]),
        records[3],
    ]
    native = [
        dict(method="thread/status/changed", params=dict(threadId=THREAD)),
        pair["started"],
        pair["empty_polls"][0],
        proof["native_error"],
        proof["native_failed_turn"],
        *proof["native_compaction"],
        pair["empty_polls"][1],
        dict(method="thread/status/changed", params=dict(threadId=THREAD)),
    ]
    actual = launch_rehearsal.context_maintenance_evidence(
        [proof["claim"]],
        events,
        native,
        pair["deadline_exit"]["requests"],
        deadline_exit=pair["deadline_exit"],
    )
    assert actual[0]["native_pending_commands"][0]["completed"] is None
    with pytest.raises(ValueError):
        launch_rehearsal.context_maintenance_evidence(
            [proof["claim"]], events, native, pair["deadline_exit"]["requests"]
        )

    # Exercise the real evidence producer with only temporary serialized clock, ledger and RPC
    # records. The missing item completion stays missing in both its output and original stream.
    binding = pair["deadline_exit"]
    stream = tmp_path / "native.rpc.jsonl"
    stream.write_text("".join(json.dumps(r) + "\n" for r in native))
    stream.with_suffix(".inference.jsonl").write_text("".join(json.dumps(r) + "\n" for r in events))
    (tmp_path / "clock-state.json").write_bytes((tmp_path / "clock.json").read_bytes())
    supplied = tmp_path / "supplied.json"
    supplied.write_text(json.dumps(dict(compact_before_start=False)))
    process = binding["process"]
    process["request"] = dict(path=str(supplied))
    store = ResearchLedger(tmp_path / "deadline.sqlite")
    with store.transaction() as db:
        columns = ",".join(proof["claim"])
        placeholders = ",".join("?" for _ in proof["claim"])
        db.execute(
            f"INSERT INTO context_maintenance ({columns}) VALUES ({placeholders})",
            tuple(proof["claim"].values()),
        )
    evidence = launch_rehearsal._research_evidence(
        SimpleNamespace(ledger=store, root=tmp_path / "service"),
        SimpleNamespace(stage=tmp_path),
        SimpleNamespace(
            rows=[process],
            handles=[SimpleNamespace(kill_failed=False)],
            wall_exhausted=SimpleNamespace(is_set=lambda: False),
        ),
        dict(status="finished"),
    )
    assert not evidence["native_errors"]
    result_pair = evidence["context_maintenance"][0]["native_pending_commands"][0]
    assert result_pair["completed"] is None
    assert (
        result_pair["deadline_exit"]["process"]["receipt"]["ended"]
        == binding["clock"]["segments"][-1]["ended"]
    )
    assert [json.loads(line) for line in stream.read_text().splitlines()] == native


@pytest.mark.parametrize(
    "change",
    [
        "early",
        "charge",
        "remaining",
        "open",
        "unknown",
        "refusal",
        "wall",
        "kill",
        "cleanup",
        "exit",
        "segment",
        "thread",
        "role",
        "owner",
        "namespace",
        "short_stream",
        "earlier_deadline",
        "original_process",
        "round",
        "missing",
    ],
)
def test_deadline_exit_never_substitutes_for_early_missing_or_unsettled_work(tmp_path, change):
    proof = deadline_proof(tmp_path)
    binding = proof["native_pending_commands"][0]["deadline_exit"]
    if change == "early":
        binding["clock"]["segments"][-1]["deadline"] += 2
    elif change == "charge":
        binding["clock"]["segments"][-1]["charged_s"] -= 1
    elif change == "remaining":
        binding["remaining_seconds"] = 1
    elif change == "open":
        binding["clock"]["open"] = {}
    elif change == "unknown":
        binding["ledger"]["tokens_reserved"] = 1
    elif change == "refusal":
        binding["terminal_events"] = [dict(event="admission_refused")]
    elif change == "wall":
        binding["wall_bound_exhausted"] = True
    elif change == "kill":
        binding["kill_failed"] = True
    elif change == "cleanup":
        binding["process"]["cleanup_required"] = True
    elif change == "exit":
        binding["process"]["exit_code"] = 0
    elif change == "segment":
        binding["process"]["segment"] = "other"
    elif change == "thread":
        binding["thread_id"] = CONTINUE
    elif change == "role":
        binding["role"] = "engineer"
    elif change == "owner":
        binding["coordinator_status"] = "organizer_recovery_required"
    elif change == "namespace":
        binding["process"]["argv"].remove("--unshare-pid")
    elif change == "short_stream":
        binding["native_count"] = proof["native_positions"][-1]
    elif change == "earlier_deadline":
        proof["state"]["original_deadline"] += 2
        proof["pressure"]["deadline"] += 2
        proof["state"]["continuation_resources"]["deadline"] += 2
    elif change == "original_process":
        pair = proof["native_pending_commands"][0]
        pair["empty_polls"], pair["empty_poll_positions"] = [], []
        pair["started"]["params"]["item"]["processId"] = "other"
    elif change == "round":
        binding["clock"]["round"] = "other"
    else:
        proof["native_pending_commands"][0]["deadline_exit"] = None
    assert not launch_rehearsal.valid_context_maintenance(proof)
