"""Temporary Unix streaming, authoritative billing and exact handoff boundaries; no inference."""

import contextlib
import copy
import dataclasses
import http.server
import io
import json
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from tests.tournament.v9.test_host_and_workflow import service
from tests.tournament.v9.test_inference_admission import handler, request_body, spend

from crypto_trade.tournament.v9 import coordinator, launch_rehearsal, model_relay, runtime, streams
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.base_instructions import COMPACTION_PROMPT
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    ResearchLedger,
)
from crypto_trade.tournament.v9.clock import BudgetClock, format_utc, parse_utc
from crypto_trade.tournament.v9.host_server import BoundedUnixServer
from crypto_trade.tournament.v9.policy import POLICY


class LocalTransport(httpx.BaseTransport):
    """Actual local Unix HTTP stream, explicitly synthetic rather than a provider endpoint."""

    def __init__(self, path):
        self.transport = httpx.HTTPTransport(uds=str(path))

    def handle_request(self, request):
        return self.transport.handle_request(
            httpx.Request(
                request.method,
                "http://local/v1/responses",
                headers=request.headers,
                content=request.content,
                extensions=request.extensions,
            )
        )

    def close(self):
        self.transport.close()


class StreamingFixture:
    def __init__(self, root, store, monkeypatch, *, mode="complete", deadline=None, compact=False):
        self.store, self.mode = store, mode
        self.started, self.release, self.finished = (threading.Event() for _ in range(3))
        self.forwarded, self.credentials, self.callbacks = [], [], []
        self.body = request_body()
        if compact:
            self.body["input"].pop(0)
            self.body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
        self.scope = dict(thread_id="original-thread", turn_id="original-turn", compaction=compact)
        self.deadline = deadline or (lambda: time.time() + 60)
        fixture = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                fixture.forwarded.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(
                        b"data: "
                        + json.dumps(
                            dict(
                                type="response.created",
                                response=dict(id="local-response", model=POLICY.agents.model),
                            )
                        ).encode()
                        + b"\n\n"
                    )
                    self.wfile.flush()
                    fixture.started.set()
                    assert fixture.release.wait(10)
                    if fixture.mode == "missing":
                        return
                    amount = 200000 if fixture.mode == "overrun" else 16
                    response = dict(
                        id="local-response",
                        model="wrong-model"
                        if fixture.mode == "wrong-model"
                        else POLICY.agents.model,
                        status="completed",
                        output=[],
                        usage=dict(
                            input_tokens=amount,
                            input_tokens_details=dict(cached_tokens=12),
                            output_tokens=1,
                            total_tokens=amount + 1,
                        ),
                    )
                    self.wfile.write(
                        b"data: "
                        + json.dumps(dict(type="response.completed", response=response)).encode()
                        + b"\n\n"
                    )
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    fixture.finished.set()
                    self.close_connection = True

        self.upstream_path = root / "upstream.sock"
        self.server = BoundedUnixServer(str(self.upstream_path), Upstream)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True
        )
        self.thread.start()

        def credentials():
            self.credentials.append(time.time())
            return model_relay.Credentials("https://api.openai.com/v1/responses", {})

        self.relay = model_relay.ModelRelay(
            root / "relay.sock",
            root / "inference.jsonl",
            model=POLICY.agents.model,
            effort="max",
            deadline=self.deadline,
            credentials=credentials,
            client_factory=lambda **kw: httpx.Client(
                transport=LocalTransport(self.upstream_path), **kw
            ),
            research_ledger=store,
            research_team="team-01",
            research_context=store.inference_context("team-01", "researcher"),
            expected_tools_sha=digest(model_relay.request_inventory(self.body)[0]),
        )
        monkeypatch.setattr(self.relay, "_peer", lambda connection: None)
        self.relay.server.verify_peer = self.relay._peer
        self.relay.request_scope = lambda body, compaction: self.scope
        self.relay.on_response = lambda *args: self.callbacks.append(args)
        if compact:
            self.relay.authorize_compaction = lambda body: True
            self.relay.compaction_kind = lambda: "automatic"
            self.relay.compaction_item = lambda: "original-compaction-item"
        self.relay.start(os.getpid())
        self.downstream = None

    def begin(self):
        self.downstream = socket.socket(socket.AF_UNIX)
        self.downstream.settimeout(5)
        self.downstream.connect(str(self.relay.path))
        raw = json.dumps(self.body).encode()
        self.downstream.sendall(
            (
                "POST /v1/responses HTTP/1.1\r\nHost: local\r\nAuthorization: Bearer "
                + self.relay.capability
                + "\r\nContent-Length: "
                + str(len(raw))
                + "\r\nConnection: close\r\n\r\n"
            ).encode()
            + raw
        )
        assert self.started.wait(5)

    def transfer(self):
        self.store.handoff("team-01", "engineer", "Continue the existing declared work")
        transfer = self.store.take_handoff("team-01")
        return transfer, self.relay.prepare_handoff(transfer)

    def wait(self):
        until = time.monotonic() + 5
        while self.relay.handoff_state()["phase"] == "draining" and time.monotonic() < until:
            self.relay.wait_handoff(0.02)
        assert self.relay._handlers == 0
        return self.relay.handoff_state()

    def records(self):
        return [json.loads(line) for line in self.relay.ledger.read_text().splitlines()]

    def close(self):
        self.release.set()
        if self.downstream is not None:
            self.downstream.close()
        self.relay.finish_handoff()
        self.relay.stop()
        self.server.shutdown()
        self.server.close_connections()
        self.server.server_close()
        self.thread.join(5)


@contextlib.contextmanager
def streamed(tmp_path, monkeypatch, *, store=None, **kwargs):
    if store is None:
        store = ResearchLedger(tmp_path / "research.sqlite")
        store.start("team-01")
    fixture = StreamingFixture(tmp_path, store, monkeypatch, **kwargs)
    try:
        yield fixture
    finally:
        fixture.close()


@pytest.mark.parametrize("compact", [False, True])
def test_handoff_reaps_downstream_but_drains_exact_admitted_invoice(tmp_path, monkeypatch, compact):
    with streamed(tmp_path, monkeypatch, compact=compact) as fixture:
        fixture.begin()
        transfer, binding = fixture.transfer()
        assert binding["request_ids"] and binding["transfer_seq"] == transfer["seq"]
        fixture.downstream.close()
        fixture.relay.stop()  # Same order as the real native-exit cleanup.
        assert not fixture.finished.is_set()
        engineer = fixture.store.inference_context("team-01", "engineer")
        with pytest.raises(InferenceAdmissionRefused) as refusal:
            fixture.store.admit_inference(
                "team-01", "too-early", input_bound=1, maximum_output=1, context=engineer
            )
        assert refusal.value.reason == "outstanding_usage"
        fixture.release.set()
        assert fixture.wait()["phase"] == "settled"
        held = fixture.store.status("team-01")
        assert held["tokens_used"] == 17 and held["tokens_reserved"] == 0
        assert held["running"] and fixture.callbacks == []
        assert len(fixture.credentials) == len(fixture.forwarded) == 1
        events = fixture.records()
        assert [r["event"] for r in events] == [
            "request",
            "handoff_settlement",
            "usage_observed",
            "completed",
            "handoff_discarded",
        ]
        assert events[2]["usage"] == events[3]["usage"]
        events = [r for r in events if r["event"] != "usage_observed"]
        assert events[2]["settlement_only"] is True
        assert events[2]["usage"]["input_tokens"] == 16  # Includes all12 cached tokens.
        assert events[0]["id"] == events[2]["id"] == events[3]["id"]
        assert fixture.relay._undelivered == set()
        assert all(r.get("transport_classification") != "actual_provider_transport" for r in events)


@pytest.mark.parametrize("mode", ["missing", "wrong-model", "overrun"])
def test_unknown_invalid_or_overrun_invoice_never_becomes_settled(tmp_path, monkeypatch, mode):
    with streamed(tmp_path, monkeypatch, mode=mode) as fixture:
        fixture.begin()
        fixture.transfer()
        fixture.relay.stop()
        fixture.release.set()
        assert fixture.wait()["phase"] in ("failed", "unknown")
        held = fixture.store.status("team-01")
        if mode == "overrun":
            assert held["tokens_used"] == 200001
        else:
            assert held["tokens_used"] == 0 and held["tokens_reserved"] > 0
        assert not any(r["event"] == "handoff_discarded" for r in fixture.records())
        assert fixture.callbacks == []


def test_original_deadline_cannot_be_extended_to_finish_a_late_invoice(tmp_path, monkeypatch):
    deadline = time.time() + 2
    with streamed(tmp_path, monkeypatch, deadline=lambda: deadline) as fixture:
        fixture.begin()
        fixture.transfer()
        fixture.relay.stop()
        # Let the exact original deadline expire; no clock, usage or deadline is rewritten.
        threading.Event().wait(max(0, deadline - time.time()) + 0.01)
        fixture.release.set()
        assert fixture.wait()["phase"] == "failed"
        held = fixture.store.status("team-01")
        assert held["tokens_used"] == 0 and held["tokens_reserved"] > 0
        assert fixture.callbacks == []


def test_reconciled_but_undelivered_response_is_in_atomic_handoff_snapshot(tmp_path, monkeypatch):
    with streamed(tmp_path, monkeypatch) as fixture:
        reconciled, proceed = threading.Event(), threading.Event()
        original = fixture.store.reconcile_inference

        def pause(*args, **kwargs):
            original(*args, **kwargs)
            reconciled.set()
            assert proceed.wait(5)

        monkeypatch.setattr(fixture.store, "reconcile_inference", pause)
        fixture.begin()
        fixture.release.set()
        assert reconciled.wait(5)
        assert fixture.store.status("team-01")["tokens_reserved"] == 0
        _, binding = fixture.transfer()
        assert binding["admitted_requests"][0]["status"] == "complete"
        assert binding["admitted_requests"][0]["usage"] == 17
        fixture.relay.stop()
        proceed.set()
        assert fixture.wait()["phase"] == "settled"
        assert fixture.callbacks == []
        assert [r["event"] for r in fixture.records()][-2:] == ["completed", "handoff_discarded"]


def test_callback_and_pre_delivery_invoice_are_atomic_against_arm(tmp_path, monkeypatch):
    with streamed(tmp_path, monkeypatch) as fixture:
        callback, release_callback, arming = (threading.Event() for _ in range(3))
        delivered, release_delivery = threading.Event(), threading.Event()
        original = fixture.relay._deliver_response

        def response(*args):
            callback.set()
            assert release_callback.wait(5)
            fixture.callbacks.append(time.time())

        def delivery(*args):
            delivered.set()
            assert release_delivery.wait(5)
            return original(*args)

        fixture.relay.on_response = response
        monkeypatch.setattr(fixture.relay, "_deliver_response", delivery)
        fixture.begin()
        fixture.release.set()
        assert callback.wait(5)

        def arm():
            arming.set()
            return fixture.transfer()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(arm)
            assert arming.wait(5) and not pending.done()
            release_callback.set()
            _, binding = pending.result(timeout=5)
        assert delivered.wait(5)
        assert len(binding["request_ids"]) == 1
        fixture.relay.stop()
        release_delivery.set()
        assert fixture.wait()["phase"] == "settled"
        events = fixture.records()
        invoice = next(r for r in events if r["event"] == "completed")
        arm = next(r for r in events if r["event"] == "handoff_settlement")
        assert invoice["settlement_only"] is False and invoice["at"] < arm["at"]
        assert fixture.callbacks[0] <= arm["at"]
        assert events[-1]["event"] == "handoff_discarded"


def test_normal_client_can_execute_as_soon_as_bytes_arrive_with_invoice_already_journaled(
    tmp_path, monkeypatch
):
    with streamed(tmp_path, monkeypatch) as fixture:
        fixture.begin()
        fixture.release.set()
        body = bytearray()
        while b"response.completed" not in body:
            chunk = fixture.downstream.recv(65536)
            assert chunk
            body.extend(chunk)
        # This is the earliest a native tool could start; no post-send journal is needed.
        observed_native_start = time.monotonic_ns()
        invoice = next(r for r in fixture.records() if r["event"] == "completed")
        assert invoice["observed_monotonic_ns"] < observed_native_start
        assert invoice["settlement_only"] is False and len(fixture.callbacks) == 1


def test_successful_flush_commits_delivery_before_waiting_handoff_can_arm(tmp_path, monkeypatch):
    with streamed(tmp_path, monkeypatch) as fixture:
        flushing, release_flush, attempting = (threading.Event() for _ in range(3))

        class Output(io.BytesIO):
            def flush(self):
                flushing.set()
                assert release_flush.wait(5)
                super().flush()

        request = handler(fixture.relay, fixture.body)
        request.wfile = Output()
        with ThreadPoolExecutor(max_workers=2) as pool:
            response = pool.submit(fixture.relay._request, request)
            assert fixture.started.wait(5)
            fixture.release.set()
            assert flushing.wait(5)

            def arm():
                attempting.set()
                return fixture.transfer()

            pending = pool.submit(arm)
            assert attempting.wait(5) and not pending.done()
            release_flush.set()
            response.result(timeout=5)
            _, binding = pending.result(timeout=5)
        assert binding["request_ids"] == [] and binding["admitted_requests"] == []
        assert fixture.relay.handoff_state()["phase"] == "settled"
        assert not any(r["event"] == "handoff_discarded" for r in fixture.records())
        assert fixture.relay._undelivered == set()


@pytest.mark.parametrize("reason", ["role", "budget", "context", "clock"])
def test_denied_request_has_no_delivery_tracking_or_credentials(tmp_path, monkeypatch, reason):
    with streamed(tmp_path, monkeypatch) as fixture:
        if reason == "role":
            fixture.store.handoff("team-01", "engineer", "Close the old actor")
        elif reason in ("budget", "context"):
            spend(fixture.store, POLICY.evidence.input_output_tokens - 1)
            if reason == "context":
                fixture.relay.on_context_pressure = lambda pressure: None
        else:
            fixture.store.stop("team-01")
        with pytest.raises((model_relay.RelayError, BudgetExceeded, ValueError)):
            fixture.relay._request(handler(fixture.relay, fixture.body))
        assert fixture.relay._undelivered == set()
        assert fixture.credentials == fixture.forwarded == []
        with fixture.store.transaction() as db:
            assert not db.execute("SELECT 1 FROM requests WHERE status='reserved'").fetchall()


@pytest.mark.parametrize("mode", ["complete", "missing", "overrun"])
def test_actual_coordinator_charges_drain_before_any_engineer_launch(tmp_path, monkeypatch, mode):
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
    launched, exited, fixtures = [], threading.Event(), []
    peer_error = []

    class Native:
        def __init__(self, fixture):
            self.relay, self.fixture = fixture.relay, fixture
            self.monitor = SimpleNamespace(init_ok=True, stall=streams.StallTracker())
            self.began, self.ended, self.ended_monotonic = time.time(), None, None

        def events(self, **kwargs):
            yield dict(type="system", subtype="init", session_id=str(uuid.uuid4()))
            self.fixture.begin()
            host.ledger.handoff("team-01", "engineer", "Continue the declared work")
            yield None

        def interrupt(self):
            pass

        def terminate(self, **kwargs):
            self.ended, self.ended_monotonic = time.time(), time.monotonic()
            self.relay.stop()
            exited.set()

        def wait(self, **kwargs):
            return 0

        def receipt(self):
            return streams.SessionReceipt(
                0, "success", self.began, self.ended, 0.0, (), (), 0.0, True
            )

        def kill(self):
            if self.ended is None:
                self.terminate()

    def release_after_native_exit():
        try:
            assert exited.wait(5)
            assert launched == ["researcher"]
            assert host.ledger.status("team-01")["running"]
            assert host.ledger.status("team-01")["tokens_reserved"] > 0
            # A measured interval after native exit remains inside the original charged segment.
            threading.Event().wait(0.05)
            fixtures[0].release.set()
        except BaseException as error:
            peer_error.append(error)
            if fixtures:
                fixtures[0].release.set()

    def launch(request, *args, **kwargs):
        launched.append(request.role)
        if request.role == "engineer":
            held = host.ledger.status("team-01")
            assert held["tokens_reserved"] == 0 and held["tokens_used"] == 17
            old = BudgetClock.load(stage / "clock-state.json").segments[0]
            assert old.ended > fixtures[0].native.ended
            assert old.charged_s >= old.ended - fixtures[0].native.ended
            assert old.credited_s == 0 and old.deadline > old.ended
            raise ValueError("Stop the synthetic fixture after proving Engineer eligibility")

        def deadline():
            return json.loads((public / "budget.json").read_text())["deadline_utc"]

        fixture = StreamingFixture(
            tmp_path,
            host.ledger,
            monkeypatch,
            mode=mode,
            deadline=lambda: parse_utc(deadline()),
        )
        fixtures.append(fixture)
        fixture.native = Native(fixture)
        return fixture.native

    peer = threading.Thread(target=release_after_native_exit)
    peer.start()
    runner = coordinator.ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        launch=launch,
    )
    try:
        state = runner.run_team(spec)
    finally:
        for fixture in fixtures:
            fixture.close()
        peer.join(5)
    assert not peer_error and not peer.is_alive()
    assert (
        state["handoff_settlements"][0]["native_ended_at"]
        < state["handoff_settlements"][0]["closed_at"]
    )
    assert state["handoff_settlements"][0]["deadline"] == parse_utc(
        format_utc(BudgetClock.load(stage / "clock-state.json").segments[0].deadline)
    )
    if mode == "complete":
        assert launched == ["researcher", "engineer"]
        assert state["status"] == "organizer_recovery_required"
    else:
        assert launched == ["researcher"]
        assert state["status"] == "usage_reconciliation_required"


def settlement_proof(tmp_path, monkeypatch, *, compact=False, reconciled_before_arm=False):
    """Real temporary invoice and clock; native/provider identities remain synthetic fixtures."""
    clock = BudgetClock(
        tmp_path / "clock.json",
        team="team-01",
        round_id="research",
        budget_seconds=3600,
        policy=POLICY,
    )
    began = time.time() - 1
    clock.start_segment("segment", began)
    with streamed(
        tmp_path,
        monkeypatch,
        compact=compact,
        deadline=lambda: parse_utc(format_utc(began + 3600)),
    ) as fixture:
        reconciled, proceed = threading.Event(), threading.Event()
        if reconciled_before_arm:
            original = fixture.store.reconcile_inference

            def pause(*args, **kwargs):
                original(*args, **kwargs)
                reconciled.set()
                assert proceed.wait(5)

            monkeypatch.setattr(fixture.store, "reconcile_inference", pause)
        fixture.begin()
        if reconciled_before_arm:
            fixture.release.set()
            assert reconciled.wait(5)
        transfer, binding = fixture.transfer()
        native_end = time.time()
        fixture.relay.stop()
        proceed.set()
        fixture.release.set()
        assert fixture.wait()["phase"] == "settled"
        closed = time.time()
        segment = clock.end_segment(closed, stall_seconds=0, suspend_seconds=0)
        events = fixture.records()
        pair = [r for r in events if r["event"] in ("request", "completed")]
        # Pure predicate fixture only: this never qualifies the actual synthetic transport.
        for row in pair:
            row["transport_classification"] = "actual_provider_transport"
        with fixture.store.transaction() as db:
            reservation = dict(db.execute("SELECT * FROM requests").fetchone())
            handoff = dict(db.execute("SELECT * FROM handoffs").fetchone())
        return dict(
            provider_records=pair,
            disposition=next(r for r in events if r["event"] == "handoff_discarded"),
            arm=next(r for r in events if r["event"] == "handoff_settlement"),
            closure=dict(
                **binding,
                phase="settled",
                target_role=transfer["role"],
                segment="segment",
                native_ended_at=native_end,
                closed_at=closed,
            ),
            handoff=handoff,
            process=dict(
                role="researcher",
                segment="segment",
                exit_code=0,
                receipt=dict(started=began, ended=native_end, init_ok=True, exit_code=0),
            ),
            following=dict(role="engineer", receipt=dict(started=closed + 0.01)),
            reservation=reservation,
            clock_segment=dataclasses.asdict(segment),
            native_thread_records=[fixture.scope["thread_id"]],
            native_turn_records=[
                dict(
                    method="turn/started",
                    params=dict(
                        threadId=fixture.scope["thread_id"], turn=dict(id=fixture.scope["turn_id"])
                    ),
                )
            ],
        )


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("reconciled_before_arm", [False, True])
def test_billing_only_proof_accepts_exact_invoice_before_or_after_arm(
    tmp_path, monkeypatch, compact, reconciled_before_arm
):
    proof = settlement_proof(
        tmp_path, monkeypatch, compact=compact, reconciled_before_arm=reconciled_before_arm
    )
    assert launch_rehearsal.valid_handoff_settlement(proof)
    assert json.loads(json.dumps(proof)) == proof
    proof["provider_records"][1]["transport_classification"] = "synthetic"
    assert not launch_rehearsal.valid_handoff_settlement(proof)


@pytest.mark.parametrize(
    "change",
    [
        "late-request",
        "unknown-turn",
        "missing-turn",
        "duplicate-admission",
        "wrong-invoice",
        "unknown-usage",
        "overrun",
        "early-engineer",
        "early-exit",
        "deadline",
        "clock-credit",
        "cleanup",
        "missing-disposition",
        "wrong-disposition",
        "duplicate-ids",
        "not-consumed",
    ],
)
def test_billing_only_proof_rejects_unbound_or_unsettled_claims(tmp_path, monkeypatch, change):
    proof = settlement_proof(tmp_path, monkeypatch)
    assert launch_rehearsal.valid_handoff_settlement(proof)
    if change == "late-request":
        proof["provider_records"][0]["at"] = proof["arm"]["at"] + 1
    elif change == "unknown-turn":
        proof["native_turn_records"][0]["params"]["turn"]["id"] = "unrelated"
    elif change == "missing-turn":
        proof["native_turn_records"] = []
    elif change == "duplicate-admission":
        proof["arm"]["admitted_requests"] *= 2
    elif change == "wrong-invoice":
        proof["disposition"]["response_id"] = "unrelated"
    elif change in ("unknown-usage", "overrun"):
        proof["reservation"]["status"] = "reserved" if change == "unknown-usage" else "overrun"
    elif change == "early-engineer":
        proof["following"]["receipt"]["started"] = proof["closure"]["closed_at"] - 1
    elif change == "early-exit":
        proof["process"]["receipt"]["ended"] = proof["arm"]["at"] - 1
    elif change == "deadline":
        proof["closure"]["closed_at"] = proof["closure"]["deadline"] + 1
    elif change == "clock-credit":
        proof["clock_segment"]["credited_s"] = 1e6
    elif change == "cleanup":
        proof["process"]["cleanup_required"] = True
    elif change == "missing-disposition":
        proof.pop("disposition")
    elif change == "wrong-disposition":
        proof["disposition"]["scope"]["turn_id"] = "unrelated"
    elif change == "duplicate-ids":
        proof["arm"]["request_ids"] *= 2
    else:
        proof["handoff"]["consumed"] = 0
    assert not launch_rehearsal.valid_handoff_settlement(proof)


def test_discarded_after_prearm_invoice_cannot_earn_manual_continuation_credit():
    from tests.tournament.v9.test_context_maintenance import proof_fixture

    proof = proof_fixture()
    assert launch_rehearsal.valid_context_maintenance(proof)
    proof["provider_records"][-1]["settlement_only"] = False
    proof["provider_records"][-1]["handoff_settlement"] = {"unit_discard_classification": True}
    assert not launch_rehearsal.valid_context_maintenance(proof)


@pytest.mark.parametrize("prior_auto", [False, True])
@pytest.mark.parametrize("invoice_before_arm", [False, True])
def test_real_evidence_collector_keeps_discarded_billing_without_actor_or_compaction_credit(
    tmp_path, monkeypatch, prior_auto, invoice_before_arm
):
    from tests.tournament.v9.test_launch_rehearsal import _claims

    proof = settlement_proof(tmp_path, monkeypatch, compact=True)
    late_request, late_completed = proof["provider_records"]
    if invoice_before_arm:
        late_completed["settlement_only"] = False
        late_completed["at"] = proof["arm"]["at"]
        admitted = proof["arm"]["admitted_requests"][0]
        admitted.update(status="complete", usage=17)
    assert launch_rehearsal.valid_handoff_settlement(proof)
    events = [late_request, proof["arm"], late_completed, proof["disposition"]]
    native = [dict(result=dict(thread=dict(id=late_request["scope"]["thread_id"])))]
    native += proof["native_turn_records"]
    if prior_auto:
        claims, _, _ = _claims()
        earlier = copy.deepcopy(claims["provider"][1])
        requested = earlier.pop("request")
        events = [requested, earlier, *events]
        native.extend(
            dict(
                method=method,
                params=dict(
                    threadId="unit-thread",
                    turnId="unit-turn",
                    item=dict(type="contextCompaction", id="unit-native-auto"),
                ),
            )
            for method in ("item/started", "item/completed")
        )
        # The synthetic prior fixture must share the same native thread, as a real actor would.
        for message in native[-2:]:
            message["params"]["threadId"] = late_request["scope"]["thread_id"]
        requested["scope"]["thread_id"] = late_request["scope"]["thread_id"]
        earlier["scope"]["thread_id"] = late_request["scope"]["thread_id"]
    stream = tmp_path / "actor.jsonl"
    stream.write_text("".join(json.dumps(r) + "\n" for r in native))
    stream.with_suffix(".inference.jsonl").write_text("".join(json.dumps(r) + "\n" for r in events))
    request_file = tmp_path / "request.json"
    atomic_json(request_file, dict(compact_before_start=False))
    process = copy.deepcopy(proof["process"])
    process.update(stream_log=str(stream), request=dict(path=str(request_file)))
    process["receipt"]["is_error"] = False
    following = copy.deepcopy(proof["following"])
    following.update(
        segment="following",
        stream_log=str(tmp_path / "engineer.jsonl"),
        request=dict(path=str(request_file)),
        exit_code=0,
    )
    following["receipt"].update(
        ended=following["receipt"]["started"], init_ok=True, is_error=False, exit_code=0
    )
    store = ResearchLedger(tmp_path / "research.sqlite")
    store.stop("team-01", ended_at=proof["closure"]["closed_at"])
    (tmp_path / "clock-state.json").write_bytes((tmp_path / "clock.json").read_bytes())
    evidence = launch_rehearsal._research_evidence(
        SimpleNamespace(root=tmp_path, ledger=store),
        SimpleNamespace(stage=tmp_path),
        SimpleNamespace(rows=[process, following], handles=[], wall_exhausted=threading.Event()),
        dict(status="between_segments", handoff_settlements=[proof["closure"]]),
    )
    assert evidence["native_errors"] == []
    assert evidence["observed_roles"] == (["researcher"] if prior_auto else [])
    assert len(evidence["provider"]) == 1 + int(prior_auto)
    late = next(r for r in evidence["provider"] if r["id"] == late_request["id"])
    assert late["usage"]["input_tokens"] + late["usage"]["output_tokens"] == 17
    assert launch_rehearsal.valid_handoff_settlement(late["handoff_settlement"])
    assert len(evidence["automatic_compaction"]["summaries"]) == int(prior_auto)
    assert evidence["context_maintenance"] == []
    assert json.loads(json.dumps(evidence)) == evidence
