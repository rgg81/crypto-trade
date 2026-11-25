"""Retained unknown charges stay fully encumbered during one bounded host continuation."""

import ast
import hashlib
import json
import sqlite3
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
WALL = 1_700_000_000.0


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


@pytest.fixture
def core():
    from crypto_trade.tournament.v9 import budgets, coordinator, model_relay, runtime

    sources = {
        name: (REPO / "src/crypto_trade/tournament/v9" / name).read_text()
        for name in ["budgets.py", "coordinator.py", "model_relay.py", "runtime.py"]
    }
    return types.SimpleNamespace(
        b=budgets, c=coordinator, m=model_relay, runtime=runtime, sources=sources
    )


def setup_lane(core, tmp_path, role="researcher"):
    from crypto_trade.tournament.v9.clock import BudgetClock
    from crypto_trade.tournament.v9.policy import policy_sha256
    from crypto_trade.tournament.v9.verification import implementation_identity

    team = "team-06" if role == "engineer" else "team-03"
    ledger = core.b.ResearchLedger(tmp_path / "research.sqlite", now=lambda: WALL + 1000.0)
    ledger.start(team, started_at=WALL)
    ledger.reserve_inference(team, "1" * 32, input_bound=142903, maximum_output=0)
    ledger.reconcile_inference("1" * 32, input_tokens=142903, output_tokens=0)
    ledger.reserve_inference(team, "2" * 32, input_bound=87866, maximum_output=32768)
    epoch = 0
    if role == "engineer":
        ledger.handoff(team, role, "Own declared handoff only.")
        epoch = ledger.take_handoff(team)["seq"]
    ledger.stop(team, ended_at=WALL + 472.295667)
    clock_path = tmp_path / "clock-state.json"
    clock = BudgetClock(clock_path, team=team, round_id="research", budget_seconds=3600)
    clock.start_segment("original", WALL)
    clock.end_segment(WALL + 472.295667, stall_seconds=0)
    thread = str(uuid.uuid4())
    turn = str(uuid.uuid4())
    state = dict(
        team=team,
        role=role,
        sessions={role: thread},
        resumed=[role],
        attempts=0,
        status="inference_admission_refused",
        message="",
    )
    with ledger.transaction() as db:
        request = dict(db.execute("SELECT * FROM requests WHERE id=?", ("2" * 32,)).fetchone())
    body = dict(
        schema="top40-v9-host-resource-epoch-v1",
        resource_epoch="quarantined_unknown_hold_v1",
        team=team,
        implementation=implementation_identity(),
        base_policy=policy_sha256(),
        producer_implementation="c" * 64,
        request=request,
        closure_sha256="a" * 64,
        thread_id=thread,
        role=role,
        handoff_seq=epoch,
        state_value_sha256=digest(canonical(state)),
        clock_sha256=digest(clock_path.read_bytes()),
        charged_seconds=ledger.status(team)["active_seconds"],
        known_tokens=142903,
        claim_id="4" * 32,
        max_claims=1,
        entry_refusal=dict(
            id="3" * 32,
            reason="outstanding_usage",
            scope=dict(thread_id=thread, turn_id=turn, compaction=False),
            record_sha256="b" * 64,
        ),
    )
    return types.SimpleNamespace(
        ledger=ledger,
        team=team,
        state=state,
        body=body,
        clock=clock_path,
        role=role,
        thread=thread,
        turn=turn,
    )


def authorize(core, lane, body=None):
    raw = json.dumps(lane.body if body is None else body, sort_keys=True)
    epoch = core.b.HostResourceEpoch(raw, digest(raw.encode()))
    return lane.ledger.authorize_unknown_hold(epoch, state=lane.state, clock_path=lane.clock)


@pytest.mark.parametrize("role", ["researcher", "engineer"])
def test_authorized_hold_keeps_original_row_clock_role_and_main(core, tmp_path, role):
    lane = setup_lane(core, tmp_path, role)
    raw_clock = lane.clock.read_bytes()
    with lane.ledger.transaction() as db:
        db.execute(
            "INSERT INTO configurations VALUES(?,?,?,'complete',?)",
            (
                lane.team,
                "f" * 64,
                "main",
                json.dumps(
                    {"status": "development_pass", "configuration": {}, "source_sha256": "e" * 64}
                ),
            ),
        )
        before = list(map(tuple, db.execute("SELECT * FROM configurations")))
    result = authorize(core, lane)
    status = lane.ledger.status(lane.team)
    assert (
        result["resumed_thread"] == lane.thread
        and result["previous_status"] == lane.state["status"]
    )
    assert (
        lane.state["attempts"] == 0
        and lane.state["role"] == role
        and lane.clock.read_bytes() == raw_clock
    )
    assert (
        status["tokens_used"],
        status["tokens_reserved"],
        status["tokens_reserved_active"],
        status["tokens_quarantined_unknown"],
    ) == (142903, 120634, 0, 120634)
    with lane.ledger.transaction() as db:
        assert (
            dict(db.execute("SELECT * FROM requests WHERE id=?", ("2" * 32,)).fetchone())
            == lane.body["request"]
        )
        assert list(map(tuple, db.execute("SELECT * FROM configurations"))) == before


@pytest.mark.parametrize("bad", ["thread", "role", "epoch", "pin", "refusal", "state", "frozen"])
def test_unapproved_or_wrong_scope_authority_never_claims(core, tmp_path, bad):
    lane = setup_lane(core, tmp_path)
    body = json.loads(json.dumps(lane.body))
    if bad == "thread":
        body["thread_id"] = str(uuid.uuid4())
    elif bad == "role":
        body["role"] = "engineer"
    elif bad == "epoch":
        body["handoff_seq"] = 9
    elif bad == "refusal":
        body["entry_refusal"]["reason"] = "research_closed"
    elif bad == "state":
        lane.state["attempts"] = 1
    elif bad == "frozen":
        with lane.ledger.transaction() as db:
            db.execute("UPDATE teams SET frozen=1 WHERE team=?", (lane.team,))
    with pytest.raises((core.b.BudgetExceeded, ValueError)):
        if bad == "pin":
            raw = json.dumps(body)
            lane.ledger.authorize_unknown_hold(
                core.b.HostResourceEpoch(raw, "d" * 64), state=lane.state, clock_path=lane.clock
            )
        else:
            authorize(core, lane, body)
    assert lane.ledger.status(lane.team)["tokens_reserved_active"] == 120634


def test_one_claim_per_team_epoch_not_per_arbitrary_id(core, tmp_path):
    lane = setup_lane(core, tmp_path)
    authorize(core, lane)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    lane.ledger.reserve_inference(lane.team, "5" * 32, input_bound=10, maximum_output=0)
    lane.ledger.stop(lane.team, ended_at=WALL + 1000)
    body = json.loads(json.dumps(lane.body))
    body["claim_id"] = "6" * 32
    with lane.ledger.transaction() as db:
        body["request"] = dict(
            db.execute("SELECT * FROM requests WHERE id=?", ("5" * 32,)).fetchone()
        )
    with pytest.raises(sqlite3.IntegrityError):
        authorize(core, lane, body)
    with lane.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM resource_resume_claims").fetchone()[0] == 1


@pytest.mark.parametrize("extra", [0, 1])
def test_full_hold_in_atomic_admission_and_public_snapshot(core, tmp_path, extra):
    lane = setup_lane(core, tmp_path)
    authorize(core, lane)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    context = lane.ledger.inference_context(lane.team, lane.role)
    packets = []

    def prepare(counters):
        packets.append(counters)
        return 703695 + extra

    if extra:
        with pytest.raises(core.b.InferenceAdmissionRefused):
            lane.ledger.admit_inference(
                lane.team,
                "7" * 32,
                input_bound=1,
                maximum_output=32768,
                context=context,
                prepare_input=prepare,
            )
    else:
        assert (
            lane.ledger.admit_inference(
                lane.team,
                "7" * 32,
                input_bound=1,
                maximum_output=32768,
                context=context,
                prepare_input=prepare,
            )
            == 32768
        )
    assert packets == [
        dict(settled_used=142903, reserved_before=120634, remaining_before=736463, limit=1000000)
    ]
    body = {
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Organizer infrastructure fixture"}],
            }
        ]
    }
    _, binding = core.m.resource_snapshot(body, packets[0], compaction=False)
    assert binding["reserved_before"] == 120634 and binding["remaining_before"] == 736463


@pytest.mark.parametrize("authorized,overrun", [(False, False), (True, True)])
def test_active_unknown_and_any_actual_overrun_park(core, tmp_path, authorized, overrun):
    lane = setup_lane(core, tmp_path)
    if authorized:
        authorize(core, lane)
    if overrun:
        with pytest.raises(core.b.BudgetExceeded):
            lane.ledger.reconcile_inference("2" * 32, input_tokens=120635, output_tokens=0)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    context = lane.ledger.inference_context(lane.team, lane.role)
    with pytest.raises(core.b.InferenceAdmissionRefused):
        lane.ledger.admit_inference(
            lane.team, "8" * 32, input_bound=1, maximum_output=1, context=context
        )


def test_real_invoice_settles_once_without_deleting_hold_history(core, tmp_path):
    lane = setup_lane(core, tmp_path)
    authorize(core, lane)
    lane.ledger.reconcile_inference("2" * 32, input_tokens=70000, output_tokens=10000)
    lane.ledger.reconcile_inference("2" * 32, input_tokens=70000, output_tokens=10000)
    assert lane.ledger.status(lane.team)["tokens_used"] == 222903
    assert lane.ledger.status(lane.team)["tokens_reserved"] == 0
    with lane.ledger.transaction() as db:
        saved = json.loads(db.execute("SELECT body FROM resource_epochs").fetchone()[0])
        assert saved["request"]["usage"] is None and saved["request"]["reserved"] == 120634


@pytest.mark.parametrize(
    "reason,denied,active,failed",
    [
        ("research_closed", False, False, False),
        ("outstanding_usage", False, False, False),
        ("research_closed", True, False, False),
        ("research_closed", False, True, False),
        ("research_closed", False, False, True),
    ],
)
def test_frozen_close_requires_exact_host_reason_and_clean_resources(
    core, tmp_path, reason, denied, active, failed
):
    lane = setup_lane(core, tmp_path)
    authorize(core, lane)
    main = "f" * 64
    report = {"status": "main_failed_development", "configuration": {}, "source_sha256": "e" * 64}
    with lane.ledger.transaction() as db:
        db.execute(
            "INSERT INTO configurations VALUES(?,?,?,'complete',?)",
            (lane.team, main, "main", json.dumps(report)),
        )
    lane.ledger.freeze(lane.team, main)
    if active:
        with lane.ledger.transaction() as db:
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,NULL,'reserved')", ("9" * 32, lane.team, 1)
            )
    results = tmp_path / "results"
    results.mkdir()
    (results / (main + ".json")).write_text(json.dumps(report))
    actor = object.__new__(core.runtime.SessionHandle)
    actor.poll = lambda: 1
    actor.kill_failed = False
    actor.rpc = types.SimpleNamespace(thread_id=lane.thread, turn_id=lane.turn)
    actor.relay = types.SimpleNamespace(
        _lock=threading.RLock(),
        _failed_requests={"prior"} if failed else set(),
        _last_admission_refusal=dict(
            event="admission_refused",
            id="a" * 32,
            reason=reason,
            transport_classification="actual_provider_transport",
            scope=dict(thread_id=lane.thread, turn_id=lane.turn, compaction=False),
        ),
    )
    receipt = types.SimpleNamespace(
        exit_code=1,
        init_ok=True,
        denials=["security"] if denied else [],
        init_failures=[],
        models_seen=("gpt-6.1-sol",),
    )
    proof = core.c._verified_frozen_local_close(
        types.SimpleNamespace(ledger=lane.ledger, root=tmp_path), lane.team, actor, receipt
    )
    assert (proof is not None) == (
        reason == "research_closed" and not denied and not active and not failed
    )
    assert lane.ledger.status(lane.team)["frozen"]


def test_manual_maintenance_subtracts_the_same_full_hold(core, tmp_path):
    from crypto_trade.tournament.v9 import codex_rpc
    from crypto_trade.tournament.v9.policy import POLICY

    lane = setup_lane(core, tmp_path)
    authorize(core, lane)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    tree = ast.parse(core.sources["runtime.py"])
    function = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "maintenance_resources"
    )
    ns = {
        "evaluation_service": types.SimpleNamespace(ledger=lane.ledger),
        "req": types.SimpleNamespace(team=lane.team),
        "policy": POLICY,
        "deadline": lambda: 1234,
        "codex_rpc": codex_rpc,
    }
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])),
            "<actual-maintenance-body>",
            "exec",
        ),
        ns,
    )
    assert ns["maintenance_resources"]() == dict(remaining_tokens=736463, deadline=1234)


def relay_fixture(core, lane):
    relay = object.__new__(core.m.ModelRelay)
    relay.research_ledger = lane.ledger
    relay.research_team = lane.team
    relay.research_context = lane.ledger.inference_context(lane.team, lane.role)
    relay._delivery_lock = threading.RLock()
    relay._lock = threading.RLock()
    relay._undelivered = set()
    relay._failed_requests = set()
    relay._handlers = 0
    relay._clients = set()
    relay._handoff_deadline = None
    relay._handoff_ids = frozenset()
    relay._handoff_cancelled = False
    relay._role_closed = False
    relay._admission_refused = False
    relay.closed = threading.Event()
    relay.deadline = lambda: time.time() + 60
    relay.root_pid = 12345
    records = []
    relay._record = records.append
    lane.ledger.handoff(lane.team, "engineer", "Own declared work only.")
    transfer = lane.ledger.take_handoff(lane.team)
    return relay, transfer, records


@pytest.mark.parametrize("authorized", [True, False])
def test_real_handoff_drain_carries_held_but_never_calls_it_known(core, tmp_path, authorized):
    lane = setup_lane(core, tmp_path)
    if authorized:
        authorize(core, lane)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    relay, transfer, _ = relay_fixture(core, lane)
    binding = relay.prepare_handoff(transfer)
    state = relay.handoff_state()
    assert lane.ledger.status(lane.team)["tokens_reserved"] == 120634
    if authorized:
        assert binding["request_ids"] == [] and binding["carried_unknown_holds"] == [
            lane.body["request"]
        ]
        assert (
            state["phase"] == "settled"
        )  # current billing drain only; full hold remains separately typed
    else:
        assert binding["request_ids"] == ["2" * 32] and state["phase"] == "unknown"


@pytest.mark.parametrize("authorized", [True, False])
def test_closed_actor_ack_distinguishes_held_history_from_known_invoices(
    core, tmp_path, authorized
):
    lane = setup_lane(core, tmp_path)
    if authorized:
        authorize(core, lane)
    lane.ledger.start(lane.team, started_at=WALL + 1000)
    relay, transfer, _ = relay_fixture(core, lane)
    relay.closed.set()
    relay._role_closed = True
    actor = object.__new__(core.runtime.SessionHandle)
    actor.relay = relay
    actor._process = types.SimpleNamespace(pid=relay.root_pid)
    actor.poll = lambda: 0
    actor.kill_failed = False
    actor.ended = time.time() - 0.5
    actor.monitor = types.SimpleNamespace(role=lane.role)
    receipt = types.SimpleNamespace(
        exit_code=0,
        init_ok=True,
        is_error=False,
        subtype="role_handoff",
        started=actor.ended - 1,
        ended=actor.ended,
    )
    actor.receipt = lambda: receipt
    if not authorized:
        with pytest.raises(core.m.RelayError):
            relay.acknowledge_closed_handoff(transfer, actor)
    else:
        binding = relay.acknowledge_closed_handoff(transfer, actor)
        assert binding["carried_unknown_holds"] == [lane.body["request"]]
        assert all(row["status"] == "complete" for row in binding["known_requests"])
        assert lane.ledger.status(lane.team)["tokens_quarantined_unknown"] == 120634


@pytest.mark.parametrize(
    "payload,created",
    [
        (
            {
                "type": "error",
                "error": {
                    "type": "server_error",
                    "code": "server_error",
                    "message": "secret credential",
                },
            },
            "resp_known",
        ),
        (
            {"type": "error", "code": "rate_limit_exceeded", "message": "secret credential"},
            "resp_known",
        ),
        (
            {"type": "error", "error": {"type": {}, "code": [], "message": "secret credential"}},
            "bad\nidentity",
        ),
        ({"type": "error", "error": {"type": "secret credential", "code": "x" * 10000}}, None),
    ],
)
def test_actual_sse_error_branch_logs_only_safe_bounded_metadata(core, payload, created):
    from collections.abc import Mapping

    tree = ast.parse(core.sources["model_relay.py"])
    request = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_request"
    )
    branch = next(
        n
        for n in ast.walk(request)
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name)
        and n.test.left.id == "kind"
        and any(isinstance(v, ast.Constant) and v.value == "error" for v in n.test.comparators)
    )
    records = []
    instance = types.SimpleNamespace(
        _record=records.append, transport_classification="actual_provider_transport"
    )
    ns = {
        "self": instance,
        "event": payload,
        "number": "a" * 32,
        "scope": {"thread_id": "own"},
        "created_id": created,
        "Mapping": Mapping,
        "RelayError": core.m.RelayError,
        "time": time,
    }
    with pytest.raises(core.m.RelayError):
        exec(
            compile(
                ast.fix_missing_locations(ast.Module(body=branch.body, type_ignores=[])),
                "<actual-sse-error-branch>",
                "exec",
            ),
            ns,
        )
    assert len(records) == 1 and records[0]["usage_known"] is False
    assert "secret credential" not in json.dumps(records) and len(json.dumps(records)) < 1024
    assert not any(k in records[0] for k in ["message", "raw", "headers", "usage", "executables"])
