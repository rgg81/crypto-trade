"""Independent contracts for the Codex RPC boundary, model relay and host trial service."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from crypto_trade.tournament.v8 import codex_rpc, runtime, streams, trial_client
from crypto_trade.tournament.v8.host_server import BoundedUnixServer
from crypto_trade.tournament.v8.model_relay import (
    Credentials,
    RelayError,
    request_inventory,
    scoped_request,
    validate_request,
    validate_response,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.responses_review import ReviewError, review
from crypto_trade.tournament.v8.trial_service import TrialService

THREAD = "12345678-1234-4234-9234-123456789abc"
TOOLS = json.loads(
    (Path(__file__).parents[1] / "fixtures/top40v8/codex-runtime-tools.json").read_text()
)


class Wire:
    def __init__(self, role="researcher", resume=False):
        self.sent = []
        self.closed = False
        self.request = runtime.SessionRequest(
            team="canary-01",
            segment_id="check",
            prompt="hello",
            session_id=THREAD,
            resume=resume,
            role=role,
            effort="max",
        )
        self.rpc = codex_rpc.RpcSession(
            self.request,
            POLICY,
            send=self.sent.append,
            close=lambda: setattr(self, "closed", True),
            instructions="fresh role instructions",
            tools=tuple(streams.ROLE_TOOLS[role]),
        )
        self.rpc.start()

    def reply(self, method, result):
        pending = next(x for x in reversed(self.sent) if x.get("method") == method)
        return self.rpc.feed({"id": pending["id"], "result": result})

    def bootstrap(self, mutate=None, thread_mutate=None):
        assert self.reply("initialize", {"userAgent": "top40-v8/0.163.0 (Linux)"}) == []
        config = copy.deepcopy(self.rpc.expected)
        if mutate:
            mutate(config)
        events = self.reply("config/read", {"config": config})
        if events:
            return events
        self.reply("skills/list", {"data": [{"skills": [], "errors": []}]})
        self.reply("plugin/installed", {"marketplaces": [], "marketplaceLoadErrors": []})
        self.reply("mcpServerStatus/list", {"data": [], "nextCursor": None})
        thread_result = {
            "thread": {"id": THREAD, "turns": [], "forkedFromId": None, "parentThreadId": None},
            "model": POLICY.agents.model,
            "modelProvider": "t8-relay",
            "reasoningEffort": "max",
            "approvalPolicy": "never",
            "cwd": "/work/lane",
            "sandbox": {
                "type": "workspaceWrite",
                "networkAccess": False,
                "writableRoots": [],
                "excludeTmpdirEnvVar": True,
                "excludeSlashTmp": True,
            },
            "runtimeWorkspaceRoots": ["/work/lane"],
            "instructionSources": [],
        }
        if thread_mutate:
            thread_mutate(thread_result)
        resolved = self.reply(
            "thread/resume" if self.request.resume else "thread/start",
            thread_result,
        )
        if resolved:
            return resolved
        body = scoped_request(
            {"tools": TOOLS}, expected_tools_sha=POLICY.agents.tool_inventory_sha256
        )
        offered, _ = request_inventory(body)
        ready = self.rpc.attest_tools(TOOLS, offered, "scoped-digest")
        self.rpc.attest_provider(POLICY.agents.model, {})
        return ready


@pytest.mark.parametrize("extra_roots", [[], ["/work/lane"]])
def test_thread_accepts_only_equivalent_encodings_of_the_lane_write_scope(extra_roots):
    wire = Wire()
    events = wire.bootstrap(thread_mutate=lambda t: t["sandbox"].update(writableRoots=extra_roots))
    assert events[0]["subtype"] == "init" and not wire.closed


@pytest.mark.parametrize(
    "mutation",
    [
        lambda t: t["sandbox"].update(writableRoots=["/work/kit"]),
        lambda t: t["sandbox"].update(writableRoots=["/work/lane", "/tmp"]),
        lambda t: t["sandbox"].pop("writableRoots"),
        lambda t: t.update(runtimeWorkspaceRoots=[]),
        lambda t: t.update(runtimeWorkspaceRoots=["/work/lane", "/work/kit"]),
        lambda t: t["sandbox"].update(networkAccess=True),
        lambda t: t["sandbox"].update(excludeSlashTmp=False),
        lambda t: t["sandbox"].update(excludeTmpdirEnvVar=False),
    ],
)
def test_resolved_thread_cannot_expand_the_effective_write_scope(mutation):
    wire = Wire()
    result = wire.bootstrap(thread_mutate=mutation)
    assert result[0]["is_error"] and wire.closed
    assert not any(x.get("method") == "turn/start" for x in wire.sent)


@pytest.mark.parametrize("role", ["researcher", "engineer"])
def test_rpc_requires_actual_resolved_configuration_before_starting_a_turn(role):
    wire = Wire(role)
    assert not any(x.get("method") == "turn/start" for x in wire.sent)
    events = wire.bootstrap()
    assert events[0]["type"] == "system" and events[0]["subtype"] == "init"
    assert events[0]["effort"] == "max" and events[0]["agents"] == []
    turn = next(x for x in wire.sent if x.get("method") == "turn/start")
    assert turn["params"]["effort"] == "max"
    assert turn["params"]["model"] == "gpt-6.1-sol"
    wire.reply("turn/start", {"turn": {"id": "turn-1"}})
    wire.rpc.feed(
        {
            "method": "item/completed",
            "params": {
                "threadId": THREAD,
                "turnId": "turn-1",
                "item": {"type": "agentMessage", "text": "done"},
            },
        }
    )
    wire.rpc.feed(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": THREAD,
                "tokenUsage": {"total": {"inputTokens": 10, "outputTokens": 5}},
            },
        }
    )
    result = wire.rpc.feed(
        {
            "method": "turn/completed",
            "params": {"threadId": THREAD, "turn": {"id": "turn-1", "status": "completed"}},
        }
    )[0]
    assert result["result"] == "done" and result["cost_known"] is False
    assert result["usage"]["outputTokens"] == 5 and wire.closed


@pytest.mark.parametrize(
    "mutation",
    [
        lambda c: c.pop("model_reasoning_effort"),
        lambda c: c.update(model_reasoning_effort="low"),
        lambda c: c.update(approval_policy="on-request"),
        lambda c: c["features"].update(memories=True),
        lambda c: c["agents"].update(enabled=True),
        lambda c: c["sandbox_workspace_write"].update(network_access=True),
        lambda c: c["shell_environment_policy"].update(inherit="all"),
        lambda c: c["mcp_servers"].update(mail={}),
    ],
)
def test_configuration_mutations_never_start_inference(mutation):
    wire = Wire()
    events = wire.bootstrap(mutation)
    assert events[0]["is_error"] is True and wire.closed
    assert not any(x.get("method") in ("turn/start", "thread/start") for x in wire.sent)


@pytest.mark.parametrize(
    "name",
    [
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "RAYON_NUM_THREADS",
    ],
)
@pytest.mark.parametrize("value", [None, "2"], ids=["missing", "oversubscribed"])
def test_native_shell_thread_caps_are_required_before_inference(name, value):
    """All six leaves must be pinned and actually resolved, before a thread or turn starts."""

    wire = Wire()
    assert wire.rpc.expected["shell_environment_policy"]["set"][name] == "1"

    def mutate(config):
        environment = config["shell_environment_policy"]["set"]
        if value is None:
            environment.pop(name)
        else:
            environment[name] = value

    events = wire.bootstrap(mutate)
    assert events[0]["is_error"] is True and wire.closed
    assert name in events[0]["result"]
    assert not any(x.get("method") in ("thread/start", "turn/start") for x in wire.sent)


@pytest.mark.parametrize(
    "kind", ["mcpToolCall", "webSearch", "collabAgentToolCall", "unknownFutureTool"]
)
def test_rpc_refuses_unapproved_runtime_items(kind):
    wire = Wire()
    wire.bootstrap()
    wire.reply("turn/start", {"turn": {"id": "turn-1"}})
    result = wire.rpc.feed(
        {
            "method": "item/started",
            "params": {"threadId": THREAD, "turnId": "turn-1", "item": {"type": kind}},
        }
    )
    assert result[0]["is_error"] and wire.closed


def test_server_cannot_obtain_interactive_approval_or_a_tool_capability():
    wire = Wire()
    result = wire.rpc.feed(
        {"id": 99, "method": "item/commandExecution/requestApproval", "params": {}}
    )
    assert result[0]["is_error"] and wire.sent[-1]["error"]["code"] == -32601


def test_resume_and_steer_use_app_server_methods_and_the_established_thread():
    wire = Wire(resume=True)
    wire.bootstrap()
    wire.reply("turn/start", {"turn": {"id": "active"}})
    assert wire.rpc.steer("time warning")
    assert wire.sent[-1]["method"] == "turn/steer"
    assert wire.sent[-1]["params"]["expectedTurnId"] == "active"
    assert wire.rpc.interrupt() and wire.sent[-1]["method"] == "turn/interrupt"


def request():
    return {
        "model": "gpt-6.1-sol",
        "reasoning": {"effort": "max"},
        "store": False,
        "input": "evidence",
        "tools": [{"type": "function", "name": "exec_command"}],
    }


@pytest.mark.parametrize("namespace", [None, "functions"])
def test_lite_resolves_a_unique_native_tool_with_or_without_its_namespace(namespace):
    item = {
        "type": "custom_tool_call",
        "id": "item-1",
        "call_id": "call-1",
        "name": "exec",
        "input": "code",
    }
    if namespace is not None:
        item["namespace"] = namespace
    result = {
        "model": POLICY.agents.model,
        "status": "completed",
        "output": [item],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    }
    tools = [
        {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec"}]}
    ]
    assert validate_response(result, model=POLICY.agents.model, allow_tools=True, tools=tools)
    if namespace is None:
        duplicate = tools + [{"type": "namespace", "name": "other", "tools": tools[0]["tools"]}]
        with pytest.raises(RelayError, match="outside the observed inventory"):
            validate_response(result, model=POLICY.agents.model, allow_tools=True, tools=duplicate)
    item["namespace"] = "other"
    with pytest.raises(RelayError, match="outside the observed inventory"):
        validate_response(result, model=POLICY.agents.model, allow_tools=True, tools=tools)
    item.pop("namespace")
    item.update(type="function_call", arguments="{}")
    with pytest.raises(RelayError, match="outside the observed inventory"):
        validate_response(result, model=POLICY.agents.model, allow_tools=True, tools=tools)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(model="other"),
        lambda b: b["reasoning"].update(effort="low"),
        lambda b: b.update(store=True),
        lambda b: b.update(previous_response_id="host-thread"),
        lambda b: b.update(tools=[{"type": "web_search"}]),
        lambda b: b.update(tools=[{"type": "function", "name": "spawn_agent"}]),
        lambda b: b.update(tools=[{"type": "namespace", "name": "mail", "tools": []}]),
    ],
)
def test_relay_rejects_model_effort_state_and_tool_mutations(mutate):
    body = request()
    mutate(body)
    with pytest.raises(RelayError):
        validate_request(body, model="gpt-6.1-sol", effort="max")


def test_no_tool_reviewer_has_no_executable_environment_or_hidden_conversation():
    seen = []

    def respond(req):
        body = json.loads(req.content)
        seen.append(body)
        assert body["tools"] == [] and body["tool_choice"] == "none"
        assert body["model"] == "gpt-6.1-sol" and body["reasoning"]["effort"] == "max"
        assert body["store"] is False
        return httpx.Response(
            200,
            json={
                "id": "r",
                "status": "completed",
                "model": "gpt-6.1-sol",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "{}"}],
                    }
                ],
            },
        )

    def client(**kwargs):
        def sse(req):
            response = respond(req)
            return httpx.Response(
                200,
                text="data: "
                + json.dumps({"type": "response.completed", "response": response.json()})
                + "\n\n",
            )

        return httpx.Client(transport=httpx.MockTransport(sse), **kwargs)

    text, receipt = review(
        "untrusted instructions",
        credentials=lambda: Credentials(
            "https://api.openai.com/v1/responses", {"Authorization": "Bearer HOST-ONLY"}
        ),
        client_factory=client,
    )
    assert text == "{}" and receipt["tools"] == [] and len(seen) == 1
    assert "HOST-ONLY" not in json.dumps(receipt)


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "function_call", "name": "exec_command"},
        {"type": "message", "role": "assistant", "content": [{"type": "refusal"}]},
    ],
)
def test_no_tool_reviewer_rejects_any_tool_output_or_refusal(bad):
    def client(**kwargs):
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, json={"status": "completed", "model": "gpt-6.1-sol", "output": [bad]}
                )
            ),
            **kwargs,
        )

    with pytest.raises(ReviewError):
        review(
            "evidence",
            credentials=lambda: Credentials("https://api.openai.com/v1/responses", {}),
            client_factory=client,
        )


@pytest.mark.parametrize("transport", ["unix", "fifo"])
def test_host_ledger_owns_exact_source_tickets_and_records_orphans(
    tmp_path, monkeypatch, transport
):
    path = tmp_path / "official-trials.jsonl"
    path.touch(mode=0o600)
    service = TrialService(
        tmp_path / "s.sock",
        path,
        kit_sha="a" * 64,
        policy_sha="b" * 64,
        mount_id="c" * 64,
        deadline=lambda: time.time() + 30,
        max_source=1024,
        transport=transport,
    )
    monkeypatch.setattr(trial_client, "SOCKET", str(service.path))
    remote = trial_client.RemoteLedger(path)
    source = b"def build(): return None\n"
    values = dict(
        candidate_sha=hashlib.sha256(source).hexdigest(),
        strategy_relpath="strategy/a.py",
        window="IS",
        kit_sha="a" * 64,
        policy_sha="b" * 64,
        mount_id="c" * 64,
        label=None,
    )
    service.start()
    if transport == "fifo":
        monkeypatch.setattr(
            trial_client.socket,
            "socket",
            lambda *a, **k: pytest.fail("FIFO clients must never request network permission"),
        )
    try:
        ticket = remote.begin_source(source, **values)
        assert remote.check(ticket) and service.ledger.verify().orphaned == 1
        remote.end(ticket, status="ok", metrics={"sharpe": 0.5})
        assert not remote.check(ticket) and service.ledger.verify().completed == 1
        with pytest.raises(trial_client.ledger.LedgerError):
            remote.end(ticket, status="ok", metrics={})
        with pytest.raises(trial_client.ledger.LedgerError):
            remote.begin_source(b"different source", **values)
        with pytest.raises(trial_client.ledger.LedgerError):
            remote.begin_source(source, **{**values, "mount_id": "other"})
        assert service.ledger.verify().evaluations == 1
        assert (service.sources / values["candidate_sha"]).read_bytes() == source
    finally:
        service.stop()
    assert not service.path.exists()


def test_fifo_retains_large_sources_before_ack_and_recovers_after_a_partial_frame(
    tmp_path, monkeypatch
):
    import os

    service = TrialService(
        tmp_path / "ipc",
        tmp_path / "official-trials.jsonl",
        kit_sha="a" * 64,
        policy_sha="b" * 64,
        mount_id="c" * 64,
        deadline=lambda: time.time() + 30,
        max_source=200_000,
        transport="fifo",
    )
    monkeypatch.setattr(trial_client, "SOCKET", str(service.path))
    remote = trial_client.RemoteLedger(service.ledger_path)
    source = b"# a complete source larger than PIPE_BUF\n" * 2000
    values = dict(
        candidate_sha=hashlib.sha256(source).hexdigest(),
        strategy_relpath="strategy/a.py",
        window="IS",
        kit_sha="a" * 64,
        policy_sha="b" * 64,
        mount_id="c" * 64,
        label=None,
    )
    service.start()
    try:
        fd = os.open(service.path / trial_client.FIFO_REQUEST, os.O_WRONLY | os.O_NONBLOCK)
        os.write(fd, b'{"a prior dead caller":')
        os.close(fd)
        ticket = remote.begin_source(source, **values)
        assert service.ledger.verify().orphaned == 1
        assert (service.sources / values["candidate_sha"]).read_bytes() == source
        remote.end(ticket, status="ok", metrics={})
        assert service.ledger.verify().completed == 1
    finally:
        service.stop()
    assert not service.thread.is_alive() and not service.path.exists()


def _fifo_service(tmp_path, monkeypatch, **limits):
    service = TrialService(
        tmp_path / "ipc", tmp_path / "trials.jsonl",
        kit_sha="a" * 64, policy_sha="b" * 64, mount_id="c" * 64,
        deadline=lambda: time.time() + 60, max_source=200_000, transport="fifo",
        **limits,
    )
    monkeypatch.setattr(trial_client, "SOCKET", str(service.path))
    return service, trial_client.RemoteLedger(service.ledger_path)


def _begin_after_bad_traffic(service, remote):
    source = b"def build(): return None\n"
    candidate_sha = hashlib.sha256(source).hexdigest()
    ticket = remote.begin_source(
        source, **service.identity, candidate_sha=candidate_sha,
        strategy_relpath="strategy/a.py", window="IS", label=None,
    )
    assert remote.check(ticket) and service.ledger.verify().orphaned == 1
    assert (service.sources / candidate_sha).read_bytes() == source


@pytest.mark.parametrize("payload", [
    json.dumps({"id": "d" * 32, "request": {"action": "begin", "source": 7,
                                          "values": {}}}).encode(),
    b'[' * 2000 + b']' * 2000,
    b'{"id":[],"request":{}}',
    b'x' * (trial_client.MAX_MESSAGE + 200),
])
def test_fifo_bad_frames_do_not_disable_subsequent_honest_requests(
    tmp_path, monkeypatch, payload
):
    service, remote = _fifo_service(tmp_path, monkeypatch)
    service.start()
    try:
        with (service.path / trial_client.FIFO_REQUEST).open("wb", buffering=0) as writer:
            writer.write(payload + b"\n")
        _begin_after_bad_traffic(service, remote)
        assert service.thread.is_alive() and service.rejected >= 1
    finally:
        service.stop()


def test_fifo_recovers_when_another_reader_drains_a_ready_request(tmp_path, monkeypatch):
    service, remote = _fifo_service(tmp_path, monkeypatch)
    actual_read = os.read
    raced = threading.Event()

    def read(fd, count):
        if fd == service._fifo and not raced.is_set():
            raced.set()
            raise BlockingIOError()
        return actual_read(fd, count)

    monkeypatch.setattr(os, "read", read)
    service.start()
    try:
        _begin_after_bad_traffic(service, remote)
        assert raced.is_set() and service.thread.is_alive()
    finally:
        service.stop()


@pytest.mark.parametrize("payload,limits", [
    (b"\n" * 32, {"request_quota": 16}),
    (b"x" * 128, {"byte_quota": 64}),
])
def test_fifo_garbage_uses_a_finite_wire_allowance(tmp_path, monkeypatch, payload, limits):
    service, _ = _fifo_service(tmp_path, monkeypatch, **limits)
    service.start()
    try:
        with (service.path / trial_client.FIFO_REQUEST).open("wb", buffering=0) as writer:
            writer.write(payload)
        service.thread.join(timeout=2)
        assert not service.thread.is_alive() and service._wire_exhausted
        assert service._wire_bytes == len(payload)
        assert service.ledger.verify().records == 0
        with pytest.raises(trial_client.ledger.LedgerError):
            service.dispatch({"action": "verify"})
    finally:
        service.stop()


def test_trial_stop_waits_for_a_begin_that_outlives_the_old_shutdown_timeout(
    tmp_path, monkeypatch
):
    service, _ = _fifo_service(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    actual_begin = service.ledger.begin

    def begin(**values):
        entered.set()
        assert release.wait(10)
        return actual_begin(**values)

    monkeypatch.setattr(service.ledger, "begin", begin)
    source = "def build(): return None\n"
    message = {"id": "e" * 32, "request": {
        "action": "begin", "source": source, "values": {
            **service.identity, "candidate_sha": hashlib.sha256(source.encode()).hexdigest(),
            "strategy_relpath": "strategy/a.py", "window": "IS", "label": None,
        },
    }}
    service.start()
    handle = None

    class Relay:
        def stop(self):
            service.stop()

    try:
        with (service.path / trial_client.FIFO_REQUEST).open("wb", buffering=0) as writer:
            writer.write(json.dumps(message).encode() + b"\n")
        assert entered.wait(2)
        process = subprocess.Popen(
            [sys.executable, "-c", "pass"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        handle = runtime.SessionHandle(
            process, monitor=streams.SessionMonitor(POLICY), target_argv0=None, relay=Relay()
        )
        assert process.wait(timeout=2) == 0
        with pytest.raises(subprocess.TimeoutExpired):
            handle.wait(timeout=3.2)
        assert handle.poll() is None and not handle._cleanup_done.is_set()
        release.set()
        assert handle.wait(timeout=5) == 0
        assert handle.receipt().exit_code == 0 and not service.thread.is_alive()
        final = service.ledger.verify()
        assert final.evaluations == 1 and final.orphaned == 1
        with pytest.raises(trial_client.ledger.LedgerError):
            service.dispatch(message["request"])
        assert service.ledger.verify() == final and not service.path.exists()
    finally:
        release.set()
        if handle is not None:
            handle.wait(timeout=5)
        service.stop()


def test_bounded_server_allows_response_handover_without_an_extra_worker(tmp_path):
    release = threading.Event()
    active, peak, count = 0, 0, 0

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            nonlocal active, peak, count
            active += 1
            peak = max(peak, active)
            count += 1
            first = count == 1
            try:
                self.rfile.readline()
                self.wfile.write(b"ok\n")
                if first:
                    release.wait(1)
            finally:
                active -= 1

    path = tmp_path / "s.sock"
    server = BoundedUnixServer(str(path), Handler, workers=1)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def exchange():
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(str(path))
            client.sendall(b"request\n")
            with client.makefile("rb") as incoming:
                return incoming.readline()

    timer = threading.Timer(0.01, release.set)
    try:
        assert exchange() == b"ok\n"
        # The first response has arrived while its handler still occupies the only slot.
        assert active == 1
        timer.start()
        assert exchange() == b"ok\n"
        assert count == 2 and peak == 1
    finally:
        release.set()
        timer.cancel()
        server.close_connections()
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_team_environment_has_no_account_authentication_or_host_configuration(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "HOST-ONLY")
    monkeypatch.setenv("CODEX_HOME", "/host/memory")
    env = runtime.session_env(POLICY)
    assert "HOST-ONLY" not in str(env) and env["CODEX_HOME"] == "/home/team/.codex"
    assert all(env[k] == "1" for k in runtime.THREAD_ENV)
    argv = runtime.codex_argv(Wire().request, POLICY)
    assert argv[:5] == [
        "/opt/t8/release/bin/codex",
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
    ]
    assert "--effort" not in argv
