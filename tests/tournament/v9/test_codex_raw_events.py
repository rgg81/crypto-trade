"""Pinned raw stdout contracts; synthetic organizer messages, never provider inference."""

import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import codex_rpc
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.streams import SessionMonitor

THREAD = "12345678-1234-4234-9234-123456789abc"
TURN = "actual-turn"
TOOLS = [
    dict(
        type="namespace",
        name="functions",
        tools=[
            dict(
                type="custom",
                name="exec",
                description="declare const tools: { exec_command(args: object): Promise<any>; };",
            )
        ],
    )
]


class Wire:
    def __init__(self, *, resume=False, compact=False, role="researcher"):
        self.sent, self.closed = [], False
        self.request = SimpleNamespace(
            role=role,
            resume=resume,
            session_id=THREAD,
            effort="max",
            compact_before_start=compact,
            prompt="diagnostic",
        )
        self.rpc = codex_rpc.RpcSession(
            self.request,
            POLICY,
            send=self.sent.append,
            close=lambda: setattr(self, "closed", True),
            instructions="organizer-only synthetic",
            tools=("exec_command",),
            expected_tools_sha=digest(TOOLS),
        )
        self.rpc.start()

    def reply(self, method, result):
        number = next(k for k, v in self.rpc._pending.items() if v == method)
        return self.rpc.feed(dict(id=number, result=result))

    def bootstrap(self, *, finish_start=True):
        assert self.reply("initialize", dict(userAgent="top40-v9/0.163.0 (Linux)")) == []
        assert self.reply("config/read", dict(config=self.rpc.expected)) == []
        self.reply("skills/list", dict(data=[dict(skills=[], errors=[])]))
        self.reply("plugin/installed", dict(marketplaces=[], marketplaceLoadErrors=[]))
        self.reply("mcpServerStatus/list", dict(data=[], nextCursor=None))
        assert (
            self.reply(
                "thread/resume" if self.request.resume else "thread/start",
                dict(
                    thread=dict(id=THREAD, turns=[], forkedFromId=None, parentThreadId=None),
                    model=POLICY.agents.model,
                    modelProvider="t9-relay",
                    reasoningEffort="max",
                    approvalPolicy="never",
                    cwd="/work/lane",
                    sandbox=dict(
                        type="workspaceWrite",
                        networkAccess=False,
                        writableRoots=[],
                        excludeTmpdirEnvVar=True,
                        excludeSlashTmp=True,
                    ),
                    runtimeWorkspaceRoots=["/work/lane"],
                    instructionSources=[],
                ),
            )
            == []
        )
        if not self.request.compact_before_start and finish_start:
            self.reply("turn/start", dict(turn=dict(id=TURN)))

    def attest(self, offered=None):
        offered = copy.deepcopy(TOOLS if offered is None else offered)
        events = self.rpc.attest_tools(TOOLS, offered, digest(offered))
        self.rpc.attest_provider(POLICY.agents.model, {})
        return events

    def raw(self, item=None, **scope):
        return self.rpc.feed(
            dict(
                method="rawResponseItem/completed",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=call() if item is None else item,
                    **scope,
                ),
            )
        )


def call():
    return dict(
        type="custom_tool_call",
        id="actual-item",
        call_id="actual-call",
        name="exec",
        input="text(await tools.exec_command({cmd:'true'}));",
    )


def test_raw_additional_tools_is_checked_metadata_until_transport_attests_it():
    wire = Wire()
    wire.bootstrap()
    item = dict(type="additional_tools", role="developer", tools=copy.deepcopy(TOOLS))
    assert wire.raw(item) == []
    assert not wire.rpc.tools_attested and not wire.rpc.provider_attested
    assert wire.attest()[0]["type"] == "system"
    assert wire.raw(call())[0]["type"] == "assistant"


@pytest.mark.parametrize(
    "bad", [dict(type="web_search"), dict(type="function", name="connect_host")]
)
def test_raw_registry_cannot_add_unapproved_tools_even_if_its_pin_matches(bad):
    wire = Wire()
    wire.bootstrap()
    tools = [bad]
    wire.rpc.expected_tools_sha = digest(tools)
    events = wire.raw(dict(type="additional_tools", role="developer", tools=tools))
    assert events[0]["is_error"] and "tool registry" in events[0]["result"]


def test_raw_registry_must_match_the_later_provider_bound_inventory():
    wire = Wire()
    wire.bootstrap()
    assert wire.raw(dict(type="additional_tools", role="developer", tools=TOOLS)) == []
    changed = copy.deepcopy(TOOLS)
    changed[0]["tools"][0]["description"] += " changed"
    wire.rpc.expected_tools_sha = digest(changed)
    with pytest.raises(codex_rpc.ProtocolError, match="inventories differ"):
        wire.rpc.attest_tools(changed, changed, digest(changed))


@pytest.mark.parametrize(
    "method,subtype,is_error",
    [
        ("admission_refused", "inference_admission_refused", True),
        ("provider_failed", "provider_terminal_failure", True),
        ("role_closed", "role_handoff", False),
    ],
)
def test_scoped_host_refusal_is_terminal_without_crediting_local_retries(method, subtype, is_error):
    wire = Wire()
    wire.bootstrap()
    monitor = SessionMonitor(POLICY, role="researcher")
    for event in wire.attest():
        monitor.feed(event, 0)
    # An earlier genuine provider wait remains credited, ending on actual provider progress.
    monitor.feed(dict(type="system", subtype="api_retry"), 1)
    monitor.feed(dict(type="system", subtype="inference_progress"), 4)
    refuse = getattr(wire.rpc, method)
    events = refuse(dict(thread_id=THREAD, turn_id=TURN, compaction=False))
    assert wire.rpc.finished and len(events) == 1
    assert events[0]["subtype"] == subtype
    for event in events:
        monitor.feed(event, 10)
    for when in (12, 15, 20):
        assert (
            wire.rpc.feed(
                dict(method="error", params=dict(willRetry=True, threadId=THREAD, turnId=TURN))
            )
            == []
        )
        assert monitor.stall.open_seconds(when) == 0
    assert monitor.stall.stalled_seconds == 3
    receipt = monitor.receipt(exit_code=143, started=0, ended=20)
    assert receipt.stall_seconds == 3 and receipt.is_error is is_error
    assert receipt.subtype == subtype
    assert refuse(dict(thread_id=THREAD, turn_id=TURN, compaction=False)) == []


@pytest.mark.parametrize("method", ["admission_refused", "role_closed"])
@pytest.mark.parametrize(
    "scope",
    [
        {},
        dict(thread_id="another-thread", turn_id=TURN, compaction=False),
        dict(thread_id=THREAD, turn_id="another-turn", compaction=False),
        dict(thread_id=THREAD, turn_id=TURN, compaction=1),
        dict(thread_id=THREAD, turn_id=TURN, compaction=True),
    ],
)
def test_host_admission_refusal_cannot_adopt_unknown_or_mismatched_rpc_scope(scope, method):
    wire = Wire()
    wire.bootstrap()
    with pytest.raises(codex_rpc.ProtocolError, match="actual RPC request scope"):
        getattr(wire.rpc, method)(scope)
    assert not wire.rpc.finished


@pytest.mark.parametrize("resume", [False, True])
def test_pinned_opt_ins_use_only_fields_present_in_the_actual_schema(resume):
    wire = Wire(resume=resume)
    assert wire.sent[0]["params"]["capabilities"] == dict(experimentalApi=True)
    wire.bootstrap()
    request = next(
        m for m in wire.sent if m["method"] == ("thread/resume" if resume else "thread/start")
    )
    if resume:
        assert "experimentalRawEvents" not in request["params"]
    else:
        assert request["params"]["experimentalRawEvents"] is True


@pytest.mark.parametrize(
    "field,wrong",
    [
        ("model_auto_compact_token_limit", None),
        ("model_auto_compact_token_limit", 32768),
        ("model_auto_compact_token_limit", 16384),
        ("model_auto_compact_token_limit", 8192),
        ("model_auto_compact_token_limit_scope", "body_after_prefix"),
    ],
)
def test_automatic_compaction_resource_settings_are_pinned_and_read_back(field, wrong):
    expected = codex_rpc.configuration(POLICY)
    assert expected["model_auto_compact_token_limit"] == 12288
    assert expected["model_auto_compact_token_limit_scope"] == "total"
    actual = copy.deepcopy(expected)
    if wrong is None:
        del actual[field]
    else:
        actual[field] = wrong
    assert codex_rpc.configuration_problems(actual, expected)


def test_automatic_compaction_http_authorization_waits_for_actual_queued_native_start(monkeypatch):
    wire = Wire()
    wire.bootstrap()
    wire.attest()
    waiting = threading.Event()
    original = wire.rpc._scope_ready.wait

    def wait(timeout):
        waiting.set()
        return original(timeout)

    monkeypatch.setattr(wire.rpc._scope_ready, "wait", wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(wire.rpc.authorize_compaction, compaction_body(TURN))
        assert waiting.wait(1)
        assert not wire.rpc._automatic_compaction
        wire.rpc.feed(
            dict(
                method="item/started",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="contextCompaction", id="native-auto"),
                ),
            )
        )
        assert future.result(timeout=1) is True
    assert wire.rpc.compaction_kind() == "automatic"
    assert wire.rpc.compaction_item() == "native-auto"
    assert wire.rpc.request_scope(compaction_body(TURN), True) == dict(
        thread_id=THREAD, turn_id=TURN, compaction=True
    )
    wire.rpc.feed(
        dict(
            method="item/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(type="contextCompaction", id="native-auto"),
            ),
        )
    )
    assert wire.rpc.compaction_kind() is None
    assert wire.rpc.compaction_item() is None


@pytest.mark.parametrize("mode", ["timeout", "wrong_turn", "closed", "no_turn"])
def test_automatic_compaction_metadata_alone_never_supplies_authority(monkeypatch, mode):
    wire = Wire()
    wire.bootstrap()
    monkeypatch.setattr(codex_rpc, "RPC_SCOPE_WAIT_SECONDS", 0.01)
    if mode == "closed":
        wire.rpc.finished = True
    elif mode == "no_turn":
        wire.rpc.turn_id = None
    assert not wire.rpc.authorize_compaction(
        compaction_body("wrong" if mode == "wrong_turn" else TURN)
    )
    assert not wire.rpc._automatic_compaction


def test_actual_offered_registry_is_digest_bound_and_copied_both_directions():
    wire = Wire()
    wire.bootstrap()
    offered = copy.deepcopy(TOOLS)
    events = wire.rpc.attest_tools(TOOLS, offered, digest(offered))
    assert events[0]["tools_sha256"] == wire.rpc.offered_tools_sha256 == digest(TOOLS)
    offered[0]["tools"][0]["name"] = "mutated-by-caller"
    assert wire.rpc.offered_tools == TOOLS
    returned = wire.rpc.offered_tools
    returned.clear()
    assert wire.rpc.offered_tools == TOOLS
    with pytest.raises(codex_rpc.ProtocolError, match="digest differs"):
        wire.rpc.attest_tools(TOOLS, TOOLS, "not-the-real-digest")
    changed = copy.deepcopy(TOOLS)
    changed[0]["tools"][0]["description"] += " changed"
    with pytest.raises(codex_rpc.ProtocolError, match="changed within"):
        wire.rpc.attest_tools(TOOLS, changed, digest(changed))


def test_authenticated_raw_call_resolves_uniquely_against_the_attested_inventory():
    wire = Wire()
    wire.bootstrap()
    wire.attest()
    events = wire.raw()
    assert events[0]["message"]["content"] == [
        dict(
            type="tool_use",
            name="exec",
            input=dict(call_id="actual-call"),
        )
    ]
    assert not wire.closed


@pytest.mark.parametrize(
    "field,value",
    [("threadId", "other"), ("threadId", None), ("turnId", "other"), ("turnId", None)],
)
def test_raw_stdout_never_loses_its_actual_thread_and_turn_scope(field, value):
    wire = Wire()
    wire.bootstrap()
    wire.attest()
    message = dict(
        method="rawResponseItem/completed",
        params=dict(
            threadId=THREAD,
            turnId=TURN,
            item=call(),
        ),
    )
    message["params"][field] = value
    assert wire.rpc.feed(message)[0]["is_error"] and wire.closed


@pytest.mark.parametrize("when", ["startup", "before_inventory", "before_provider"])
def test_raw_executable_cannot_precede_runtime_and_provider_attestation(when):
    wire = Wire()
    if when != "startup":
        wire.bootstrap()
    if when == "before_provider":
        wire.rpc.attest_tools(TOOLS, TOOLS, digest(TOOLS))
    assert wire.raw()[0]["is_error"] and wire.closed


@pytest.mark.parametrize("mutation", ["namespace", "unknown", "type", "ambiguous"])
def test_raw_call_cannot_acquire_an_unoffered_or_ambiguous_capability(mutation):
    wire = Wire()
    wire.bootstrap()
    offered = copy.deepcopy(TOOLS)
    item = call()
    if mutation == "ambiguous":
        offered[0]["tools"].append(copy.deepcopy(offered[0]["tools"][0]))
    elif mutation == "namespace":
        item["namespace"] = "other"
    elif mutation == "type":
        item["type"] = "function_call"
    else:
        item["name"] = "unknown"
    wire.attest(offered)
    assert wire.raw(item)[0]["is_error"] and wire.closed


def compaction_body(turn):
    return dict(
        client_metadata=dict(
            thread_id=THREAD,
            turn_id=turn,
            **{
                "x-codex-turn-metadata": json.dumps(
                    dict(
                        request_kind="compaction",
                        thread_id=THREAD,
                        turn_id=turn,
                    )
                )
            },
        )
    )


def normal_body():
    body = compaction_body(TURN)
    details = json.loads(body["client_metadata"]["x-codex-turn-metadata"])
    details["request_kind"] = "regular"
    body["client_metadata"]["x-codex-turn-metadata"] = json.dumps(details)
    return body


def test_provider_scope_uses_actual_ready_rpc_thread_and_turn_without_inventing_ids():
    wire = Wire()
    with pytest.raises(codex_rpc.ProtocolError):
        wire.rpc.request_scope(normal_body(), False)
    wire.bootstrap()
    assert wire.rpc.request_scope(normal_body(), False) == dict(
        thread_id=THREAD,
        turn_id=TURN,
        compaction=False,
    )


@pytest.mark.parametrize("mutation", ["missing", "thread", "turn", "details", "kind", "malformed"])
def test_provider_scope_refuses_missing_or_conflicting_cli_metadata(mutation):
    wire = Wire()
    wire.bootstrap()
    body = normal_body()
    if mutation == "missing":
        body.clear()
    elif mutation in ("thread", "turn"):
        body["client_metadata"][mutation + "_id"] = "other"
    elif mutation == "malformed":
        body["client_metadata"]["x-codex-turn-metadata"] = "not-json"
    else:
        details = json.loads(body["client_metadata"]["x-codex-turn-metadata"])
        details["thread_id" if mutation == "details" else "request_kind"] = (
            "other" if mutation == "details" else "compaction"
        )
        body["client_metadata"]["x-codex-turn-metadata"] = json.dumps(details)
    with pytest.raises(codex_rpc.ProtocolError):
        wire.rpc.request_scope(body, False)


@pytest.mark.parametrize("notification", ["reply", "started", "mismatch", "closed"])
def test_request_scope_waits_for_authenticated_queued_rpc_events_without_adopting_ids(
    monkeypatch, notification
):
    wire = Wire()
    wire.bootstrap(finish_start=False)
    waiting = threading.Event()
    original_wait = wire.rpc._scope_ready.wait

    def observe_wait(timeout=None):
        waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(wire.rpc._scope_ready, "wait", observe_wait)
    monkeypatch.setattr(codex_rpc, "RPC_SCOPE_WAIT_SECONDS", 1)
    body = normal_body()
    if notification == "mismatch":
        body["client_metadata"]["turn_id"] = "spoofed-turn"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(wire.rpc.request_scope, body, False)
        assert waiting.wait(timeout=1)
        assert not future.done() and wire.rpc.turn_id is None
        if notification == "started":
            assert (
                wire.rpc.feed(
                    dict(
                        method="turn/started",
                        params=dict(
                            threadId=THREAD,
                            turn=dict(id=TURN),
                        ),
                    )
                )
                == []
            )
        elif notification == "closed":
            assert wire.rpc.feed(dict(id=999999, result={}))[0]["is_error"]
        else:
            wire.reply("turn/start", dict(turn=dict(id=TURN)))
        if notification in ("mismatch", "closed"):
            with pytest.raises(codex_rpc.ProtocolError):
                future.result(timeout=1)
        else:
            assert future.result(timeout=1) == dict(
                thread_id=THREAD, turn_id=TURN, compaction=False
            )


def test_request_scope_pending_start_timeout_and_absent_authority_refuse(monkeypatch):
    wire = Wire()
    wire.bootstrap(finish_start=False)
    monkeypatch.setattr(codex_rpc, "RPC_SCOPE_WAIT_SECONDS", 0.01)
    with pytest.raises(codex_rpc.ProtocolError):
        wire.rpc.request_scope(normal_body(), False)
    assert wire.rpc.turn_id is None
    wire.rpc._pending.clear()
    with pytest.raises(codex_rpc.ProtocolError, match="no outstanding authorized turn"):
        wire.rpc.request_scope(normal_body(), False)


def test_explicit_compaction_raw_scope_binds_to_the_authorized_compaction_id():
    wire = Wire(resume=True, compact=True)
    wire.bootstrap()
    assert wire.rpc.authorize_compaction(compaction_body("actual-compact"))
    assert not wire.rpc.authorize_compaction(compaction_body("another-compact"))
    message = dict(
        method="rawResponseItem/completed",
        params=dict(
            threadId=THREAD,
            turnId="actual-compact",
            item=dict(type="compaction", encrypted_content="opaque"),
        ),
    )
    assert wire.rpc.feed(message) == []
    message["params"]["turnId"] = "another-compact"
    assert wire.rpc.feed(message)[0]["is_error"] and wire.closed


def test_compaction_turn_cannot_execute_tools_or_replace_the_following_turn():
    wire = Wire(resume=True, compact=True)
    wire.bootstrap()
    assert wire.rpc.authorize_compaction(compaction_body("actual-compact"))
    message = dict(
        method="rawResponseItem/completed",
        params=dict(
            threadId=THREAD,
            turnId="actual-compact",
            item=call(),
        ),
    )
    assert wire.rpc.feed(message)[0]["is_error"] and wire.closed
    wire = Wire(resume=True, compact=True)
    wire.bootstrap()
    assert wire.rpc.authorize_compaction(compaction_body("actual-compact"))
    assert (
        wire.rpc.feed(
            dict(
                method="turn/completed",
                params=dict(
                    threadId=THREAD,
                    turn=dict(id="actual-compact", status="completed"),
                ),
            )
        )
        == []
    )
    wire.reply("turn/start", dict(turn=dict(id=TURN)))
    wire.attest()
    assert wire.raw()[0]["type"] == "assistant"
    assert wire.rpc.feed(message)[0]["is_error"] and wire.closed


def test_automatic_compaction_is_also_a_no_tool_boundary():
    wire = Wire()
    wire.bootstrap()
    wire.attest()
    assert (
        wire.rpc.feed(
            dict(
                method="item/started",
                params=dict(
                    threadId=THREAD,
                    turnId=TURN,
                    item=dict(type="contextCompaction", id="native-auto"),
                ),
            )
        )
        == []
    )
    assert wire.raw()[0]["is_error"] and wire.closed


def test_command_observation_retention_is_bounded_and_keeps_overflow_evidence():
    wire = Wire()
    wire.bootstrap()
    wire.attest()
    for number in range(100):
        for method in ("item/started", "item/completed"):
            assert not any(
                event.get("is_error")
                for event in wire.rpc.feed(
                    dict(
                        method=method,
                        params=dict(
                            threadId=THREAD,
                            turnId=TURN,
                            item=dict(type="commandExecution", id=f"command-{number}"),
                        ),
                    )
                )
            )
    observed = wire.rpc.command_observations
    assert len(observed) == 3  # Any exact-command proof needs exactly two, so overflow fails.
    assert [event["item_id"] for event in observed] == ["command-0", "command-0", "command-1"]
    observed.clear()
    assert len(wire.rpc.command_observations) == 3
