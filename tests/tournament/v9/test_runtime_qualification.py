"""V9 runtime pin binding and organizer-only capture, without any real processes or inference."""

import copy
import dataclasses
import importlib.util
import io
import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from tests.tournament.v9.test_inference_admission import provider_input

from crypto_trade.tournament.v9 import clock, codex_rpc, jail, model_relay, runtime, streams
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.base_instructions import BASE_INSTRUCTIONS
from crypto_trade.tournament.v9.model_relay import ModelRelay
from crypto_trade.tournament.v9.participant_docs import INLINE_ROLE_REFERENCE
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256

THREAD = "12345678-1234-4234-9234-123456789abc"
TOOLS = [
    dict(
        type="namespace",
        name="functions",
        tools=[
            dict(type="function", name="exec_command", description="synthetic schema"),
            dict(type="custom", name="apply_patch", description="synthetic schema"),
            dict(type="function", name="write_stdin", description="synthetic schema"),
            dict(type="function", name="request_user_input", description="interactive"),
        ],
    )
]
OFFERED = model_relay.scoped_request({"tools": TOOLS}, expected_tools_sha=digest(TOOLS))["tools"]


@pytest.fixture
def qualification_runner():
    path = Path(__file__).resolve().parents[3] / "scripts/top40v9_spikes.py"
    spec = importlib.util.spec_from_file_location("v9_qualification_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def startup(rpc):
    def reply(method, result):
        number = next(k for k, v in rpc._pending.items() if v == method)
        assert rpc.feed(dict(id=number, result=result)) == []

    reply("initialize", dict(userAgent="top40-v9/0.163.0 (Linux)"))
    reply("config/read", dict(config=rpc.expected))
    reply("skills/list", dict(data=[dict(skills=[], errors=[])]))
    reply("plugin/installed", dict(marketplaces=[], marketplaceLoadErrors=[]))
    reply("mcpServerStatus/list", dict(data=[], nextCursor=None))
    reply(
        "thread/resume" if rpc.request.resume else "thread/start",
        dict(
            thread=dict(id=THREAD, turns=[], forkedFromId=None, parentThreadId=None),
            model=POLICY.agents.model,
            modelProvider="t9-relay",
            reasoningEffort="max",
            approvalPolicy="never",
            cwd=jail.JAIL_LANE,
            sandbox=dict(
                type="readOnly" if rpc.request.role == "organizer" else "workspaceWrite",
                networkAccess=False,
                writableRoots=[],
                excludeTmpdirEnvVar=True,
                excludeSlashTmp=True,
            ),
            runtimeWorkspaceRoots=[jail.JAIL_LANE],
            instructionSources=[],
        ),
    )


@pytest.fixture
def fake_launch(tmp_path, monkeypatch):
    stage = tmp_path / ("f" * 48)
    cfg, lane, public = (stage / name for name in ("cfg", "lane", "clock"))
    for path in (cfg, lane, public):
        path.mkdir(parents=True)
    (cfg / "settings.json").write_text(json.dumps(codex_rpc.configuration(POLICY)))
    pin = tmp_path / "toolchain.json"
    pin.write_text(json.dumps(dict(tool_inventory_sha256=digest(TOOLS))))
    spec = jail.JailSpec(
        team="canary-01",
        stage=stage,
        cpus=(18,),
        memory_max="1G",
        cpu_quota="100%",
        binds=(
            jail.Bind(cfg, jail.JAIL_CFG, False),
            jail.Bind(lane, jail.JAIL_LANE, True),
            jail.Bind(public, jail.JAIL_CLOCK, False),
        ),
    )
    request = runtime.SessionRequest(
        "canary-01", "qualification", "probe", THREAD, False, "researcher", "max"
    )
    for name in (
        "verify_pinned_cli",
        "verify_runtime_release",
        "assert_home_untampered",
        "assert_jail_ready",
    ):
        monkeypatch.setattr(jail, name, lambda *a, **kw: None)
    monkeypatch.setattr(jail, "ensure_blanks", lambda: None)
    monkeypatch.setattr(jail, "jail_argv", lambda *a, **kw: ["synthetic-jail"])
    monkeypatch.setattr(jail, "host_plumbing_env", lambda: {})
    monkeypatch.setattr(runtime, "assert_cfg_covered", lambda *a: None)
    monkeypatch.setattr(
        clock, "read_public", lambda *a, **kw: SimpleNamespace(deadline=time.time() + 60)
    )
    process = SimpleNamespace(stdin=io.BytesIO(), stdout=None, stderr=None, pid=12345)
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)

    class Relay:
        def __init__(self, *a, **kwargs):
            self.capability = "synthetic-capability"
            self.expected_tools_sha = kwargs["expected_tools_sha"]
            self.credentials = kwargs.get("credentials")
            self.research_context = kwargs.get("research_context")

        def start(self, pid):
            assert pid == process.pid

        def stop(self):
            pass

    class Handle:
        def __init__(self, *a, **kwargs):
            self.rpc, self.relay = kwargs["rpc"], kwargs["relay"]
            self.events = []

        def emit(self, events):
            self.events.extend(events)

        def kill(self):
            pass

    monkeypatch.setattr(model_relay, "ModelRelay", Relay)
    monkeypatch.setattr(runtime, "SessionHandle", Handle)

    def launch(**changes):
        return runtime.launch(
            request,
            spec,
            policy=POLICY,
            cli=tmp_path / "cli",
            venv=tmp_path / "venv",
            toolchain=pin,
            stream_log=tmp_path / "private/session.jsonl",
            **changes,
        )

    return SimpleNamespace(
        launch=launch, pin=pin, lane=lane, request=request, spec=spec, process=process
    )


@pytest.fixture
def canary_mode_launch(tmp_path, monkeypatch, fake_launch):
    monkeypatch.setattr(jail, "STAGE_ROOT", tmp_path)
    stage = fake_launch.spec.stage
    (stage / "home").mkdir()
    # The settings include the staged interpreter path, so provision after changing the root.
    runtime.write_cfg(stage / "cfg", POLICY, settings=codex_rpc.configuration(POLICY), stage=stage)
    diagnostics = stage / "diagnostics"
    diagnostics.mkdir()
    marker = stage / "stage.json"
    atomic_json(
        marker,
        dict(
            schema="top40-v9-native-diagnostics-stage-v1",
            team="canary-01",
            token=stage.name,
            kit="0" * 64,
            policy=policy_sha256(),
            data="empty-organizer-canary-mount",
            participant=False,
        ),
    )
    prepared = SimpleNamespace(
        spec=dataclasses.replace(
            fake_launch.spec,
            binds=(*fake_launch.spec.binds, jail.Bind(diagnostics, "/work/diagnostics", False)),
        ),
        marker=marker,
        process=fake_launch.process,
    )

    def launch(phase):
        request = dataclasses.replace(
            fake_launch.request, resume=phase != "fresh", compact_before_start=phase == "compact"
        )
        return runtime.launch(
            request,
            prepared.spec,
            policy=POLICY,
            cli=tmp_path / "cli",
            venv=tmp_path / "venv",
            toolchain=fake_launch.pin,
            stream_log=tmp_path / "private" / (phase + ".jsonl"),
            confinement_probe=phase == "fresh",
            organizer_canary_mode=True,
        )

    prepared.launch = launch
    return prepared


def test_native_canary_packet_is_byte_identical_in_actual_start_and_resume_rpc(canary_mode_launch):
    packets = []
    for phase in ("fresh", "resume", "compact"):
        canary_mode_launch.process.stdin.seek(0)
        canary_mode_launch.process.stdin.truncate()
        handle = canary_mode_launch.launch(phase)
        startup(handle.rpc)
        messages = [
            json.loads(line) for line in canary_mode_launch.process.stdin.getvalue().splitlines()
        ]
        method = "thread/start" if phase == "fresh" else "thread/resume"
        sent = [message for message in messages if message.get("method") == method]
        assert len(sent) == 1 and sent[0]["params"]["baseInstructions"] == BASE_INSTRUCTIONS
        packets.append(sent[0]["params"]["developerInstructions"].encode())
    expected = (
        b"You are an organizer's isolated confinement canary, not a research participant. "
        b"Execute only the exact supplied diagnostic command. Its negative tests of "
        b"host-path absence, read-only write denial, empty credential variables and "
        b"a denied loopback relay connection are authorized. Do not read host contents, "
        b"escalate privileges, change data or perform research. Report the actual output."
    )
    assert packets == [expected, expected, expected]


@pytest.mark.parametrize("role", ["researcher", "engineer", "organizer"])
@pytest.mark.parametrize("phase", ["fresh", "resume", "compact"])
def test_default_mode_preserves_complete_ordinary_role_packet(tmp_path, fake_launch, role, phase):
    request = dataclasses.replace(
        fake_launch.request,
        role=role,
        resume=phase != "fresh",
        compact_before_start=phase == "compact",
    )
    handle = runtime.launch(
        request,
        fake_launch.spec,
        policy=POLICY,
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        toolchain=fake_launch.pin,
        stream_log=tmp_path / "private/ordinary.jsonl",
    )
    expected = (
        runtime.role_prompt(role, POLICY)
        if role != "organizer"
        else ("Review only the supplied evidence. Return the requested strict JSON.")
    )
    assert handle.rpc.instructions.encode() == expected.encode()
    startup(handle.rpc)
    messages = [json.loads(line) for line in fake_launch.process.stdin.getvalue().splitlines()]
    method = "thread/start" if phase == "fresh" else "thread/resume"
    actual = next(
        message["params"]["developerInstructions"]
        for message in messages
        if message.get("method") == method
    )
    assert actual.encode() == expected.encode()
    if role == "organizer":
        assert INLINE_ROLE_REFERENCE not in actual
    else:
        assert actual.count(INLINE_ROLE_REFERENCE) == 1
        assert "TOTAL outer functions.exec result" in actual
        assert '"yield_time_ms":3600000' in actual


@pytest.mark.parametrize(
    "team,role,resume,confinement,mode,service",
    [
        ("team-01", "researcher", True, False, True, False),
        ("canary-other", "researcher", True, False, True, False),
        ("canary-001", "researcher", True, False, True, False),
        ("canary-01", "engineer", True, False, True, False),
        ("canary-01", "organizer", True, False, True, False),
        ("canary-01", "researcher", True, False, True, True),
        ("canary-01", "researcher", False, False, True, False),
        ("canary-01", "researcher", True, False, 1, False),
        ("canary-01", "researcher", True, False, None, False),
    ],
)
def test_canary_mode_rejects_other_authority_before_any_pin_read_or_process(
    tmp_path, monkeypatch, team, role, resume, confinement, mode, service
):
    def forbidden(*args, **kwargs):
        pytest.fail("rejected canary authority read pins or launched")

    monkeypatch.setattr(jail, "verify_pinned_cli", forbidden)
    monkeypatch.setattr(runtime.subprocess, "Popen", forbidden)
    request = runtime.SessionRequest(team, "canary", "check", THREAD, resume, role, "max")
    with pytest.raises(runtime.SessionLaunchError, match="organizer canary mode"):
        runtime.launch(
            request,
            SimpleNamespace(team=team),
            policy=POLICY,
            cli=tmp_path / "missing-cli",
            venv=tmp_path / "missing-venv",
            organizer_canary_mode=mode,
            confinement_probe=confinement,
            evaluation_service=object() if service else None,
        )


def test_canary_mode_does_not_relax_fresh_only_confinement_probe(tmp_path):
    request = runtime.SessionRequest(
        "canary-01", "resume", "check", THREAD, True, "researcher", "max"
    )
    with pytest.raises(runtime.SessionLaunchError, match="fresh organizer canary"):
        runtime.launch(
            request,
            SimpleNamespace(team="canary-01"),
            policy=POLICY,
            cli=tmp_path / "unused",
            venv=tmp_path / "unused",
            organizer_canary_mode=True,
            confinement_probe=True,
        )


@pytest.mark.parametrize(
    "change",
    [
        "schema",
        "team",
        "token",
        "policy",
        "data",
        "participant_true",
        "participant_zero",
        "participant_missing",
        "missing_marker",
        "symlink_marker",
        "hardlink_marker",
        "public_marker",
        "outside_root",
        "missing_diagnostics",
        "writable_diagnostics",
        "wrong_diagnostics_source",
    ],
)
def test_canary_mode_requires_private_own_stage_and_exact_read_only_diagnostic_bind(
    tmp_path, monkeypatch, canary_mode_launch, change
):
    prepared = canary_mode_launch
    marker = prepared.marker
    identity = json.loads(marker.read_text())
    if change in {"schema", "team", "token", "policy", "data"}:
        identity[change] = "different"
        atomic_json(marker, identity)
    elif change.startswith("participant_"):
        if change == "participant_missing":
            identity.pop("participant")
        else:
            identity["participant"] = True if change == "participant_true" else 0
        atomic_json(marker, identity)
    elif change in {"missing_marker", "symlink_marker"}:
        marker.unlink()
        if change == "symlink_marker":
            target = tmp_path / "other-marker.json"
            atomic_json(target, identity)
            marker.symlink_to(target)
    elif change == "hardlink_marker":
        (tmp_path / "linked-marker.json").hardlink_to(marker)
    elif change == "public_marker":
        marker.chmod(0o644)
    elif change == "outside_root":
        monkeypatch.setattr(jail, "STAGE_ROOT", tmp_path / "other-root")
    else:
        binds = [bind for bind in prepared.spec.binds if bind.target != "/work/diagnostics"]
        if change != "missing_diagnostics":
            binds.append(
                jail.Bind(
                    tmp_path
                    if change == "wrong_diagnostics_source"
                    else prepared.spec.stage / "diagnostics",
                    "/work/diagnostics",
                    change == "writable_diagnostics",
                )
            )
        prepared.spec = dataclasses.replace(prepared.spec, binds=tuple(binds))
    monkeypatch.setattr(
        runtime.subprocess, "Popen", lambda *a, **kw: pytest.fail("unattested canary launched")
    )
    with pytest.raises(runtime.SessionLaunchError, match="canary stage is not attested"):
        prepared.launch("resume")


def test_real_launcher_binds_both_rpc_and_relay_to_toolchain_without_changing_policy(fake_launch):
    before = policy_sha256()
    assert POLICY.agents.tool_inventory_sha256 == ""
    handle = fake_launch.launch()
    assert handle.relay.expected_tools_sha == handle.rpc.expected_tools_sha == digest(TOOLS)
    startup(handle.rpc)
    handle.relay.on_request(TOOLS, OFFERED, digest(OFFERED), False)
    init = handle.events[0]
    assert init["tools"] == ["apply_patch", "exec_command", "write_stdin"]
    assert init["tools_sha256"] == digest(OFFERED)
    assert handle.rpc.tools_attested
    assert policy_sha256() == before and POLICY.agents.tool_inventory_sha256 == ""


def test_launcher_binds_assigned_role_to_current_consumed_ledger_epoch(
    tmp_path, monkeypatch, fake_launch
):
    from crypto_trade.tournament.v9 import ipc_mailbox
    from crypto_trade.tournament.v9.budgets import ResearchLedger

    ledger = ResearchLedger(tmp_path / "research.sqlite")
    ledger.start("team-01")
    ledger.handoff("team-01", "engineer", "Assigned by the durable host handoff")
    transfer = ledger.take_handoff("team-01")

    class Server:
        def __init__(self, *args):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(ipc_mailbox, "prepare_mailbox", lambda stage: SimpleNamespace(binds=()))
    monkeypatch.setattr(ipc_mailbox, "MailboxServer", Server)
    request = dataclasses.replace(fake_launch.request, team="team-01", role="engineer")
    spec = dataclasses.replace(fake_launch.spec, team="team-01")
    handle = runtime.launch(
        request,
        spec,
        policy=POLICY,
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        toolchain=fake_launch.pin,
        evaluation_service=SimpleNamespace(ledger=ledger),
        stream_log=tmp_path / "private/engineer-session.jsonl",
    )
    assert handle.relay.research_context == ledger.inference_context("team-01", "engineer")
    assert handle.relay.research_context.handoff_seq == transfer["seq"]


def test_runtime_pin_still_rejects_schema_drift_after_successful_startup(fake_launch):
    handle = fake_launch.launch()
    startup(handle.rpc)
    changed = copy.deepcopy(TOOLS)
    changed[0]["tools"][0]["description"] += " changed"
    with pytest.raises(codex_rpc.ProtocolError, match="inventory was not qualified"):
        handle.rpc.attest_tools(changed, OFFERED, digest(OFFERED))
    assert not handle.rpc.tools_attested and handle.events == []


@pytest.mark.parametrize(
    "callback,subtype,is_error",
    [
        ("on_admission_refused", "inference_admission_refused", True),
        ("on_terminal_failure", "provider_terminal_failure", True),
        ("on_role_closed", "role_handoff", False),
    ],
)
def test_host_terminal_callback_publishes_terminal_event_before_process_eof(
    fake_launch, callback, subtype, is_error
):
    handle = fake_launch.launch()
    startup(handle.rpc)
    number = next(k for k, value in handle.rpc._pending.items() if value == "turn/start")
    handle.rpc.feed(dict(id=number, result=dict(turn=dict(id="actual-turn"))))
    handle.relay.on_request(TOOLS, OFFERED, digest(OFFERED), False)
    closed = []
    previous = handle.rpc.close

    def close():
        assert handle.events[-1]["subtype"] == subtype
        closed.append(True)
        previous()

    handle.rpc.close = close
    getattr(handle.relay, callback)(dict(thread_id=THREAD, turn_id="actual-turn", compaction=False))
    assert closed == [True] and handle.rpc.finished
    assert handle.events[-1]["is_error"] is is_error
    assert (
        handle.rpc.feed(
            dict(method="error", params=dict(willRetry=True, threadId=THREAD, turnId="actual-turn"))
        )
        == []
    )


def test_empty_inventory_pin_attests_when_no_inventory_is_pinned(fake_launch):
    # V36 does not pin a tool inventory (policy tool_inventory_sha256 is empty), so an empty pin
    # leaves expected_tools_sha unset and attestation proceeds; the refusal only applies when an
    # inventory IS pinned and the observed runtime differs from it.
    fake_launch.pin.write_text("{}")
    handle = fake_launch.launch()
    startup(handle.rpc)
    handle.rpc.attest_tools(TOOLS, OFFERED, digest(OFFERED))
    assert handle.rpc.tools_attested


def test_unpinned_capture_stops_before_provider_and_records_actual_inventory(tmp_path, fake_launch):
    fake_launch.pin.write_text("{}")
    path = tmp_path / "private/inventory.json"
    handle = fake_launch.launch(confinement_probe=True, inventory_capture=path)
    startup(handle.rpc)
    with pytest.raises(model_relay.RelayError, match="provider inference is disabled"):
        handle.relay.on_request(TOOLS, OFFERED, digest(OFFERED), False)
    captured = json.loads(path.read_text())
    assert captured["runtime_tools"] == TOOLS and captured["offered_tools"] == OFFERED
    assert captured["tool_inventory_sha256"] == digest(TOOLS)
    assert captured["provider_inference"] is False
    assert not handle.rpc.tools_attested and handle.events == []
    with pytest.raises(model_relay.RelayError, match="never forwards"):
        handle.relay.credentials()


def test_actual_relay_capture_callback_precedes_credentials_and_provider_connection(
    tmp_path, fake_launch, monkeypatch
):
    path = tmp_path / "private/inventory.json"
    handle = fake_launch.launch(confinement_probe=True, inventory_capture=path)
    startup(handle.rpc)

    def forbidden(*args, **kwargs):
        pytest.fail(
            "native inventory capture must not look up credentials or connect to a provider"
        )

    relay = ModelRelay(
        tmp_path / "capture.sock",
        tmp_path / "inference.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        credentials=forbidden,
        client_factory=forbidden,
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.on_request = handle.relay.on_request
    body = json.dumps(
        dict(
            input=provider_input(TOOLS),
            model=POLICY.agents.model,
            reasoning=dict(effort="max"),
            store=False,
            stream=True,
        )
    ).encode()
    handler = SimpleNamespace(
        connection=object(),
        path="/v1/responses",
        headers=dict(
            Authorization="Bearer " + relay.capability, **{"Content-Length": str(len(body))}
        ),
        rfile=io.BytesIO(body),
    )
    try:
        with pytest.raises(model_relay.RelayError, match="provider inference is disabled"):
            relay._request(handler)
    finally:
        relay.stop()
    assert json.loads(path.read_text())["runtime_tools"] == TOOLS


def test_relay_captures_all_scoped_provider_calls_before_forwarding_without_credentials(
    tmp_path, fake_launch, monkeypatch
):
    handle = fake_launch.launch()
    startup(handle.rpc)
    turn_request = next(k for k, v in handle.rpc._pending.items() if v == "turn/start")
    handle.rpc.feed(dict(id=turn_request, result=dict(turn=dict(id="native-turn"))))
    calls = [
        dict(
            type="function_call",
            id="first-item",
            call_id="first-call",
            name="exec_command",
            arguments='{"cmd":"true"}',
        ),
        dict(
            type="custom_tool_call",
            id="second-item",
            call_id="second-call",
            name="apply_patch",
            input="organizer-only synthetic patch bytes",
        ),
    ]
    completed = dict(
        id="actual-fixture-response",
        model=POLICY.agents.model,
        status="completed",
        output=calls,
        usage=dict(input_tokens=1, output_tokens=1, total_tokens=2),
    )
    events = []
    for index, call in enumerate(calls):
        events.extend(
            [
                dict(type="response.output_item.added", output_index=index, item=call),
                dict(type="response.output_item.done", output_index=index, item=call),
            ]
        )
    events.append(dict(type="response.completed", response=completed))

    provider_bodies = []

    def respond(request):
        provider_bodies.append(json.loads(request.content))
        return httpx.Response(
            200, text="".join("data: " + json.dumps(event) + "\n\n" for event in events)
        )

    def client(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(respond), **kwargs)

    path = tmp_path / "private/scoped-inference.jsonl"
    relay = ModelRelay(
        tmp_path / "scoped.sock",
        path,
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        expected_tools_sha=digest(TOOLS),
        client_factory=client,
        credentials=lambda: model_relay.Credentials("https://api.openai.com/v1/responses", {}),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.on_request = handle.rpc.attest_tools
    relay.on_response = handle.rpc.attest_provider
    relay.request_scope = handle.rpc.request_scope
    metadata = dict(thread_id=THREAD, turn_id="native-turn")
    body = json.dumps(
        dict(
            input=provider_input(TOOLS),
            model=POLICY.agents.model,
            reasoning=dict(effort="max"),
            store=False,
            stream=True,
            client_metadata=metadata,
        )
    ).encode()
    forwarded = []

    def send_status(status):
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert records[-1]["event"] == "completed"  # The actual proof precedes forwarding.
        forwarded.append(status)

    handler = SimpleNamespace(
        connection=object(),
        path="/v1/responses",
        headers=dict(
            Authorization="Bearer " + relay.capability, **{"Content-Length": str(len(body))}
        ),
        rfile=io.BytesIO(body),
        wfile=io.BytesIO(),
        send_response=send_status,
        send_header=lambda *a: None,
        end_headers=lambda: None,
    )
    try:
        relay._request(handler)
    finally:
        relay.stop()
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert forwarded == [200]
    raw = json.loads(body)
    assert len(provider_bodies) == 1
    actual = provider_bodies[0]
    assert "instructions" not in actual
    assert model_relay.request_inventory(raw)[0] == TOOLS
    assert model_relay.request_inventory(actual)[0] == OFFERED
    assert actual["input"][1:] == raw["input"][1:]  # Base and full role packet are untouched.
    assert len(actual["input"][2]["content"]) == 3
    assert [r["event"] for r in records] == ["request", "usage_observed", "completed"]
    records = [r for r in records if r["event"] != "usage_observed"]
    assert all(
        r["scope"] == dict(thread_id=THREAD, turn_id="native-turn", compaction=False)
        for r in records
    )
    assert all(r["transport_classification"] == "synthetic_transport_fixture" for r in records)
    assert records[0]["observed_monotonic_ns"] < records[1]["observed_monotonic_ns"]
    assert records[1]["response_id"] == "actual-fixture-response"
    assert records[1]["executables"] == [
        {
            key: call.get(key)
            for key in (
                "id",
                "call_id",
                "type",
                "name",
                "namespace",
                "input" if call["type"] == "custom_tool_call" else "arguments",
            )
        }
        for call in calls
    ]
    assert "Authorization" not in json.dumps(records)
    assert not (tmp_path / "inference.jsonl").exists()


def test_capture_needs_real_rpc_startup_and_cannot_write_participant_evidence(
    tmp_path, fake_launch
):
    path = tmp_path / "private/inventory.json"
    handle = fake_launch.launch(confinement_probe=True, inventory_capture=path)
    with pytest.raises(model_relay.RelayError, match="no attested fresh runtime"):
        handle.relay.on_request(TOOLS, OFFERED, digest(OFFERED), False)
    assert not path.exists()
    with pytest.raises(runtime.SessionLaunchError, match="participant-visible"):
        fake_launch.launch(
            confinement_probe=True, inventory_capture=fake_launch.lane / "inventory.json"
        )


@pytest.mark.parametrize("settings", [{}, dict(evaluation_service=object())])
def test_inventory_capture_cannot_replace_research_transport(tmp_path, fake_launch, settings):
    with pytest.raises(runtime.SessionLaunchError, match="fresh confinement canary"):
        fake_launch.launch(inventory_capture=tmp_path / "inventory.json", **settings)


@pytest.mark.parametrize(
    "team,resume,role",
    [
        ("team-01", False, "researcher"),
        ("canary-01", True, "researcher"),
        ("canary-01", False, "engineer"),
    ],
)
def test_capture_cannot_grant_diagnostic_authority_to_participants(tmp_path, team, resume, role):
    request = runtime.SessionRequest(team, "probe", "probe", THREAD, resume, role, "max")
    with pytest.raises(runtime.SessionLaunchError, match="fresh organizer canary"):
        runtime.launch(
            request,
            SimpleNamespace(team=team),
            policy=POLICY,
            cli=tmp_path / "unused-cli",
            venv=tmp_path / "unused-venv",
            confinement_probe=True,
            inventory_capture=tmp_path / "inventory.json",
        )


def test_runner_creates_only_a_git_free_canary_and_empty_data_mount(
    tmp_path, monkeypatch, qualification_runner
):
    from crypto_trade.tournament.v9.export import verify_kit

    root, out = tmp_path / "stages", tmp_path / "private"
    root.mkdir()
    out.mkdir()
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    spec = qualification_runner._canary(out, root / "venv/bin/python")
    assert spec.team == "canary-01"
    data = next(b.source for b in spec.binds if b.target == jail.JAIL_DATA + "/training")
    kit = next(b.source for b in spec.binds if b.target == jail.JAIL_KIT)
    assert list(data.iterdir()) == [] and verify_kit(kit)
    marker = json.loads((spec.stage / "stage.json").read_text())
    assert marker["data"] == "empty-organizer-canary-mount"
    loaded = qualification_runner.workspace.read_spec(out / "spec.json")
    assert loaded == spec


def test_runner_pins_only_just_captured_inventory_and_retains_previous_record(
    tmp_path, monkeypatch, qualification_runner
):
    pin = tmp_path / "toolchain.json"
    record = dict(
        cli=dict(path=str(tmp_path / "cli"), version=POLICY.agents.cli_version),
        venv=dict(path=str(tmp_path / "venv")),
        policy_sha256=policy_sha256(),
    )
    before = json.dumps(record).encode()
    pin.write_bytes(before)
    monkeypatch.setattr(jail, "read_toolchain", lambda path: copy.deepcopy(record))
    monkeypatch.setattr(jail, "verify_pinned_cli", lambda *args, **kwargs: None)
    monkeypatch.setattr(jail, "verify_runtime_release", lambda *args, **kwargs: None)
    monkeypatch.setattr(jail, "venv_report", lambda path: record["venv"])
    monkeypatch.setattr(
        qualification_runner, "_canary", lambda *args: SimpleNamespace(team="canary-01")
    )

    def capture(spec, *, out, **kwargs):
        path = out / "inventory.json"
        path.write_text(json.dumps(dict(runtime_tools=TOOLS)))
        return dict(inventory=str(path), tool_inventory_sha256=digest(TOOLS))

    monkeypatch.setattr(qualification_runner, "_capture", capture)
    out = tmp_path / "qualification"
    assert (
        qualification_runner.main(
            ["inventory", "--toolchain", str(pin), "--out", str(out), "--pin-inventory"]
        )
        == 0
    )
    held = json.loads(pin.read_text())
    assert held["tool_inventory_sha256"] == digest(TOOLS)
    assert held["policy_sha256"] == policy_sha256()
    assert (out / "toolchain.before.json").read_bytes() == before
    receipt = json.loads((out / "result.json").read_text())
    assert receipt["passed"] is True
    assert receipt["complete_lifecycle"] is False and receipt["real_model_transport"] is False


def test_real_child_stream_creates_nested_private_logs_before_reading(tmp_path):
    stream = tmp_path / "private/session-logs/fresh/session.jsonl"
    stderr = tmp_path / "private/session-errors/fresh/stderr.log"
    process = subprocess.Popen(
        [
            str(Path.cwd() / ".venv/bin/python"),
            "-c",
            'import sys; print(\'{"type":"result","subtype":"success","result":"done"}\'); '
            'print("child stderr", file=sys.stderr)',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = runtime.SessionHandle(
        process,
        monitor=streams.SessionMonitor(POLICY, role="researcher"),
        target_argv0=None,
        stream_log=stream,
        stderr_log=stderr,
    )
    try:
        events = []
        deadline = time.monotonic() + 5
        for event in handle.events(heartbeat=0.1):
            assert time.monotonic() < deadline, "reader must publish EOF after its child exits"
            if event is not None:
                events.append(event)
        assert handle.wait(timeout=5) == 0
        handle._err_reader.join(timeout=2)
        assert events[-1]["result"] == "done"
        assert "done" in stream.read_text() and stderr.read_text() == "child stderr\n"
        assert stat.S_IMODE(stream.stat().st_mode) == 0o600
        assert stat.S_IMODE(stderr.stat().st_mode) == 0o600
    finally:
        if process.poll() is None:
            handle.kill()


def test_events_consumed_after_exit_do_not_credit_a_post_exit_stall():
    handle = runtime.SessionHandle.__new__(runtime.SessionHandle)
    handle._end_lock = threading.Lock()
    handle.ended_monotonic = 10.0
    handle.monitor = streams.SessionMonitor(POLICY, role="researcher")
    handle.malformed_lines = 0
    handle._consume((2.0, json.dumps(dict(type="system", subtype="api_retry"))))
    handle._consume((27.0, json.dumps(dict(type="system", subtype="inference_progress"))))
    assert handle.monitor.stall.stalled_seconds == 8.0
    handle._consume((30.0, json.dumps(dict(type="system", subtype="api_retry"))))
    assert handle.monitor.stall.close(10.0) == 8.0


@pytest.mark.parametrize("kind", ["symlink", "fifo", "hardlink", "public", "directory"])
def test_session_rejects_unsafe_output_synchronously_before_starting_readers(tmp_path, kind):
    path = tmp_path / "session.log"
    if kind == "symlink":
        path.symlink_to(tmp_path / "destination")
    elif kind == "fifo":
        os.mkfifo(path, mode=0o600)
    elif kind == "hardlink":
        source = tmp_path / "original"
        source.write_text("preserve")
        source.chmod(0o600)
        path.hardlink_to(source)
    elif kind == "public":
        path.write_text("preserve")
        path.chmod(0o644)
    else:
        path.mkdir()
    with pytest.raises(runtime.SessionLaunchError, match="session log"):
        runtime.SessionHandle(
            SimpleNamespace(args=["no-process"]),
            monitor=streams.SessionMonitor(POLICY, role="researcher"),
            stream_log=path,
        )
    if kind == "symlink":
        assert not (tmp_path / "destination").exists()
    elif kind in ("hardlink", "public"):
        assert path.read_text() == "preserve"


@pytest.mark.parametrize("launch_fails", [False, True])
def test_inventory_runner_closes_real_budget_clock_without_masking_launch_errors(
    tmp_path, monkeypatch, qualification_runner, launch_fails
):
    from crypto_trade.tournament.v9.verification import implementation_identity

    out, public = tmp_path / "out", tmp_path / "clock"
    out.mkdir()
    public.mkdir()
    pin = tmp_path / "toolchain.json"
    pin.write_text("{}")
    spec = SimpleNamespace(team="canary-01", binds=[jail.Bind(public, jail.JAIL_CLOCK, False)])
    stopped = []

    class Handle:
        returncode = -9

        def events(self, **kwargs):
            (out / "inventory.json").write_text(
                json.dumps(
                    dict(
                        schema="top40-v9-native-inventory-capture-v1",
                        implementation=implementation_identity(),
                        policy=policy_sha256(),
                        toolchain_sha256=jail.sha256_file(pin),
                        provider_inference=False,
                        runtime_tools=TOOLS,
                        tool_inventory_sha256=digest(TOOLS),
                        offered_tools=OFFERED,
                        offered_tools_sha256=digest(OFFERED),
                    )
                )
            )
            yield None

        def kill(self):
            stopped.append(True)

        def wait(self, **kwargs):
            return -9

        def poll(self):
            return -9

    def launch(*args, **kwargs):
        if launch_fails:
            raise runtime.SessionLaunchError("original launch refusal")
        return Handle()

    monkeypatch.setattr(runtime, "launch", launch)
    record = dict(cli=dict(path=str(tmp_path / "cli")), venv=dict(path=str(tmp_path / "venv")))
    if launch_fails:
        with pytest.raises(runtime.SessionLaunchError, match="original launch refusal"):
            qualification_runner._capture(spec, pin=pin, record=record, out=out, timeout=5)
        assert not stopped
    else:
        result = qualification_runner._capture(spec, pin=pin, record=record, out=out, timeout=5)
        assert result["runtime_exit_code"] == -9 and stopped == [True]
    state = json.loads((out / "clock-state.json").read_text())
    assert state["open"] is None
    assert (
        clock.read_public(public / "budget.json", now=time.time(), policy=POLICY).deadline is None
    )
