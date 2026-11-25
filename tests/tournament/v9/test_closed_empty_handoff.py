"""Reaped temporary native children and a closed-empty handoff; no model/provider calls."""

import contextlib
import dataclasses
import json
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.tournament.v9.test_host_and_workflow import service
from tests.tournament.v9.test_inference_admission import handler, request_body

from crypto_trade.tournament.v9 import coordinator, launch_rehearsal, model_relay, runtime, streams
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded, ResearchLedger
from crypto_trade.tournament.v9.clock import BudgetClock, format_utc, parse_utc
from crypto_trade.tournament.v9.policy import POLICY


@contextlib.contextmanager
def closed_actor(
    tmp_path,
    monkeypatch,
    *,
    store=None,
    consume=True,
    reaped=True,
    deadline=None,
    consume_events=True,
):
    store = store or ResearchLedger(tmp_path / "research.sqlite")
    if not store.status("team-01")["running"]:
        store.start("team-01")
    context = store.inference_context("team-01", "researcher")
    store.admit_inference("team-01", "earlier", input_bound=100, maximum_output=20, context=context)
    store.reconcile_inference("earlier", input_tokens=11, output_tokens=2)
    touched = []

    def forbidden(*args, **kwargs):
        touched.append(True)
        raise AssertionError("no provider or credential operation is authorized")

    body = request_body()
    relay = model_relay.ModelRelay(
        tmp_path / "closed.sock",
        tmp_path / "inference.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=deadline or (lambda: time.time() + 60),
        research_ledger=store,
        research_team="team-01",
        research_context=context,
        credentials=forbidden,
        client_factory=forbidden,
        expected_tools_sha=digest(model_relay.request_inventory(body)[0]),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    session = str(uuid.uuid4())
    relay.request_scope = lambda body, compact: dict(
        thread_id=session, turn_id="temporary-turn", compaction=compact
    )
    init = dict(
        type="system",
        subtype="init",
        session_id=session,
        model=POLICY.agents.model,
        effort="max",
        codex_version=POLICY.agents.cli_version,
        permissionMode="never",
        cwd=runtime.jail.JAIL_LANE,
        tools=list(streams.ROLE_TOOLS["researcher"]),
        agents=[],
        skills=[],
        plugins=[],
        mcp_servers=[],
    )
    result = dict(type="result", subtype="role_handoff", is_error=False)
    code = (
        "import sys; print(" + repr(json.dumps(init)) + ",flush=True);"
        "sys.stdin.buffer.read(1);print(" + repr(json.dumps(result)) + ",flush=True)"
    )
    process = subprocess.Popen(
        [str(Path.cwd() / ".venv/bin/python"), "-B", "-u", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    relay.start(process.pid)
    actor = runtime.SessionHandle(
        process,
        monitor=streams.SessionMonitor(POLICY, role="researcher"),
        target_argv0=None,
        relay=relay,
    )
    store.handoff("team-01", "engineer", "Continue the same declared work")
    transfer = store.take_handoff("team-01") if consume else None
    with pytest.raises(model_relay.LocalRoleClosed):
        relay._request(handler(relay, body))
    try:
        if reaped:
            process.stdin.write(b"x")
            process.stdin.flush()
            assert actor.wait(timeout=5) == 0
            if consume_events:
                receipt = actor.receipt()
                assert receipt.init_ok and receipt.subtype == "role_handoff"
        yield SimpleNamespace(
            store=store,
            relay=relay,
            actor=actor,
            transfer=transfer,
            touched=touched,
            session=session,
        )
    finally:
        if process.poll() is None:
            process.stdin.write(b"x")
            process.stdin.flush()
        actor.wait(timeout=5)
        relay.stop()


def records(relay):
    return [json.loads(line) for line in relay.ledger.read_text().splitlines()]


def test_clean_reaped_empty_handoff_is_observed_without_reviving_any_authority(
    tmp_path, monkeypatch
):
    with closed_actor(tmp_path, monkeypatch) as f:
        with pytest.raises(model_relay.RelayError, match="cannot revive"):
            f.relay.prepare_handoff(f.transfer)
        before = f.store.status("team-01")["tokens_used"]
        binding = f.relay.acknowledge_closed_handoff(f.transfer, f.actor)
        assert binding["mode"] == "closed_empty_acknowledgement"
        assert f.actor.ended <= binding["observed_at"] < binding["deadline"]
        assert binding["request_ids"] == binding["admitted_requests"] == []
        assert f.relay.closed.is_set() and not f.relay.path.exists()
        assert f.relay._handoff_deadline is None and f.relay._handoff_ids == frozenset()
        assert f.touched == [] and f.store.status("team-01")["tokens_used"] == before == 13
        assert f.store.status("team-01")["tokens_reserved"] == 0
        assert records(f.relay)[-1]["phase"] == "acknowledged_closed_empty"
        with pytest.raises(model_relay.RelayError):
            f.relay.acknowledge_closed_handoff(f.transfer, f.actor)
        with pytest.raises(model_relay.RelayError, match="deadline has passed"):
            f.relay._request(handler(f.relay, request_body()))


@pytest.mark.parametrize(
    "change",
    [
        "pending",
        "unknown",
        "overrun",
        "handler",
        "client",
        "undelivered",
        "failed",
        "refused",
        "expired",
        "wrong-transfer",
        "not-running",
        "wrong-pid",
        "wrong-actor",
        "not-role-closed",
        "unclean-receipt",
    ],
)
def test_closed_empty_acknowledgement_refuses_every_nonempty_or_unauthenticated_case(
    tmp_path, monkeypatch, change
):
    with closed_actor(tmp_path, monkeypatch) as f:
        transfer, actor = dict(f.transfer), f.actor
        if change in ("pending", "unknown", "overrun"):
            with f.store.transaction() as db:
                if change == "pending":
                    db.execute(
                        "INSERT INTO requests VALUES('pending','team-01',10,NULL,'reserved')"
                    )
                else:
                    db.execute(
                        "UPDATE requests SET status=?,usage=NULL",
                        ("complete" if change == "unknown" else "overrun",),
                    )
        elif change == "handler":
            f.relay._handlers = 1
        elif change == "client":
            f.relay._clients.add(object())
        elif change == "undelivered":
            f.relay._undelivered.add("earlier")
        elif change == "failed":
            f.relay._failed_requests.add("earlier")
        elif change == "refused":
            f.relay._admission_refused = True
        elif change == "expired":
            f.relay.deadline = lambda: time.time() - 1
        elif change == "wrong-transfer":
            transfer["seq"] += 1
        elif change == "not-running":
            f.store.stop("team-01")
        elif change == "wrong-pid":
            f.relay.root_pid += 1
        elif change == "wrong-actor":
            actor = SimpleNamespace(reaped=True, relay=f.relay)
        elif change == "not-role-closed":
            f.relay._role_closed = False
        else:
            f.actor.monitor.result["is_error"] = True
        with pytest.raises((model_relay.RelayError, BudgetExceeded)):
            f.relay.acknowledge_closed_handoff(transfer, actor)
        assert not any(r.get("phase") == "acknowledged_closed_empty" for r in records(f.relay))
        assert f.touched == [] and f.relay.closed.is_set()


def test_a_stopped_listener_with_a_live_native_process_is_not_a_reaped_actor(tmp_path, monkeypatch):
    with closed_actor(tmp_path, monkeypatch, reaped=False) as f:
        f.relay.stop()
        assert f.actor.poll() is None
        with pytest.raises(model_relay.RelayError, match="reaped native"):
            f.relay.acknowledge_closed_handoff(f.transfer, f.actor)


def test_real_coordinator_accepts_closed_empty_exit_and_charges_until_target_launch(
    tmp_path, monkeypatch
):
    host, _, _ = service(tmp_path, monkeypatch)
    host.ledger.stop("team-01")
    stage, public = tmp_path / "stage", tmp_path / "clock"
    stage.mkdir()
    public.mkdir()
    spec = SimpleNamespace(
        team="team-01",
        stage=stage,
        binds=[SimpleNamespace(target=runtime.jail.JAIL_CLOCK, source=public)],
    )
    launches, held = [], []
    with contextlib.ExitStack() as stack:

        def launch(request, *args, **kwargs):
            launches.append(request.role)
            if request.role == "engineer":
                assert host.ledger.status("team-01")["tokens_reserved"] == 0
                segment = BudgetClock.load(stage / "clock-state.json").segments[0]
                assert segment.ended > held[0].actor.ended
                assert segment.charged_s >= segment.ended - held[0].actor.ended
                assert segment.credited_s == 0
                raise ValueError("End the fixture after proving target-role admission")
            f = stack.enter_context(
                closed_actor(
                    tmp_path,
                    monkeypatch,
                    store=host.ledger,
                    consume=False,
                    consume_events=False,
                    deadline=lambda: parse_utc(
                        json.loads((public / "budget.json").read_text())["deadline_utc"]
                    ),
                )
            )
            held.append(f)
            return f.actor

        runner = coordinator.ResearchCoordinator(
            host,
            toolchain=tmp_path / "pin",
            cli=tmp_path / "cli",
            venv=tmp_path / "venv",
            evidence_root=tmp_path / "evidence",
            launch=launch,
        )
        state = runner.run_team(spec)
        assert launches == ["researcher", "engineer"]
        closure = state["handoff_settlements"][0]
        assert closure["mode"] == "closed_empty_acknowledgement"
        assert closure["native_ended_at"] <= closure["observed_at"] <= closure["closed_at"]
        assert closure["phase"] == "settled"


def proof_fixture(tmp_path, monkeypatch):
    began = time.time() - 1
    clock = BudgetClock(
        tmp_path / "proof-clock.json", team="team-01", round_id="research", budget_seconds=3600
    )
    clock.start_segment("original", began)
    deadline = parse_utc(format_utc(began + 3600))
    with closed_actor(tmp_path, monkeypatch, deadline=lambda: deadline) as f:
        binding = f.relay.acknowledge_closed_handoff(f.transfer, f.actor)
        ended = time.time()
        segment = clock.end_segment(ended, stall_seconds=0)
        events = records(f.relay)
        ack = events[-1]
        closed = events[0]
        closed["transport_classification"] = "actual_provider_transport"
        request = dict(
            event="request",
            id="earlier",
            at=began + 0.01,
            transport_classification="actual_provider_transport",
        )
        completed = dict(
            event="completed",
            id="earlier",
            at=began + 0.02,
            usage=dict(input_tokens=11, output_tokens=2),
            transport_classification="actual_provider_transport",
        )
        with f.store.transaction() as db:
            handoff = dict(db.execute("SELECT * FROM handoffs").fetchone())
            reservations = [dict(r) for r in db.execute("SELECT * FROM requests")]
        return dict(
            acknowledgement=ack,
            closure=dict(
                **binding,
                phase="settled",
                target_role="engineer",
                segment="original",
                closed_at=ended,
            ),
            process=dict(
                role="researcher",
                segment="original",
                native_pid=f.actor._process.pid,
                exit_code=0,
                receipt=dataclasses.asdict(f.actor.receipt()),
            ),
            following=dict(role="engineer", receipt=dict(started=ended + 0.01)),
            handoff=handoff,
            clock_segment=dataclasses.asdict(segment),
            reservations=reservations,
            provider_records=[request, completed],
            role_closed=closed,
            native_threads=[f.session],
        )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "backdated-arm",
        "wrong-mode",
        "missing-invoice",
        "duplicate",
        "unknown-usage",
        "late-native",
        "early-engineer",
        "pid",
        "no-thread",
        "unreaped",
        "synthetic",
        "closed-clock",
        "not-consumed",
    ],
)
def test_closed_empty_proof_keeps_real_exit_before_observation_and_exact_known_scope(
    tmp_path, monkeypatch, change
):
    proof = proof_fixture(tmp_path, monkeypatch)
    assert launch_rehearsal.valid_closed_empty_handoff(proof)
    if change == "backdated-arm":
        proof["acknowledgement"]["phase"] = "armed"
    elif change == "wrong-mode":
        proof["closure"]["mode"] = "ordinary_drain"
    elif change == "missing-invoice":
        proof["provider_records"].pop()
    elif change == "duplicate":
        proof["provider_records"] *= 2
    elif change == "unknown-usage":
        proof["reservations"][0]["usage"] = None
    elif change == "late-native":
        proof["process"]["receipt"]["ended"] = proof["acknowledgement"]["at"] + 1
    elif change == "early-engineer":
        proof["following"]["receipt"]["started"] = proof["closure"]["closed_at"] - 1
    elif change == "pid":
        proof["process"]["native_pid"] += 1
    elif change == "no-thread":
        proof["native_threads"] = []
    elif change == "unreaped":
        proof["process"]["receipt"]["exit_code"] = runtime.ALIVE_EXIT
    elif change == "synthetic":
        proof["role_closed"]["transport_classification"] = "synthetic"
    elif change == "closed-clock":
        proof["clock_segment"]["ended"] = None
    elif change == "not-consumed":
        proof["handoff"]["consumed"] = 0
    assert launch_rehearsal.valid_closed_empty_handoff(proof) is (change is None)
    assert json.loads(json.dumps(proof)) is not None
