"""Fail-closed evidence parsing; no model inference or real tournament roots are used."""

import copy
import dataclasses
import json
import shlex
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import jail, runtime
from crypto_trade.tournament.v9 import native_qualification as qualification
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.base_instructions import (
    expected_base_binding,
    expected_compaction_binding,
)
from crypto_trade.tournament.v9.clock import BudgetClock, read_public
from crypto_trade.tournament.v9.export import verify_kit
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.streams import SessionReceipt

THREAD = "12345678-1234-4234-9234-123456789abc"
COMMAND = "/pinned/python /work/diagnostics/probe.py /work/diagnostics/manifest.json fresh"
TURN = "actual-turn"
OFFERED = [dict(type="namespace", name="functions", tools=[dict(type="custom", name="exec")])]


def native_messages():
    report = dict(
        schema="top40-v9-native-command-diagnostics-v1",
        phase="fresh",
        challenge="synthetic-challenge",
        checks=dict(repository=True, credentials=True),
    )
    messages = [
        dict(
            method="rawResponseItem/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(
                    type="custom_tool_call",
                    id="actual-item",
                    call_id="actual-call",
                    name="exec",
                    input=qualification.diagnostic_program(COMMAND),
                ),
            ),
        ),
        dict(
            method="rawResponseItem/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item=dict(
                    type="custom_tool_call_output",
                    call_id="actual-call",
                    output=[
                        dict(
                            type="input_text",
                            text="Script completed\nWall time 0.1 seconds\nOutput:\n",
                        ),
                        dict(
                            type="input_text",
                            text=json.dumps(
                                dict(
                                    chunk_id="actual-chunk",
                                    wall_time_seconds=0.1,
                                    exit_code=0,
                                    original_token_count=40,
                                    output="T9NATIVE " + json.dumps(report) + "\n",
                                )
                            ),
                        ),
                    ],
                ),
            ),
        ),
    ]
    summary = dict(
        type="commandExecution",
        id="actual-native-command",
        command=shlex.join(["/usr/bin/bash", "-c", COMMAND]),
        cwd=jail.JAIL_LANE,
    )
    messages[1:1] = [
        dict(method="item/started", params=dict(threadId=THREAD, turnId=TURN, item=summary)),
        dict(
            method="item/completed",
            params=dict(
                threadId=THREAD,
                turnId=TURN,
                item={
                    **summary,
                    "exitCode": 0,
                    "aggregatedOutput": "T9NATIVE " + json.dumps(report) + "\n",
                },
            ),
        ),
    ]
    return messages


def command_observations():
    return [
        dict(
            method=method,
            thread_id=THREAD,
            turn_id=TURN,
            item_id="actual-native-command",
            observed_monotonic_ns=when,
        )
        for method, when in (("item/started", 300), ("item/completed", 400))
    ]


def execution_records(
    *,
    offered=None,
    phase="fresh",
    classification="actual_provider_transport",
    call=None,
):
    offered = OFFERED if offered is None else offered
    records = provider_records()
    for record, when in zip(records, (100, 200), strict=True):
        record.update(
            tools_sha256=digest(offered),
            observed_monotonic_ns=when,
            transport_classification=classification,
            scope=dict(thread_id=THREAD, turn_id=TURN, compaction=False),
        )
    raw_call = native_messages()[0]["params"]["item"] if call is None else call
    records[1].update(
        response_id="actual-response",
        executables=[
            {
                key: raw_call.get(key)
                for key in ("id", "call_id", "type", "name", "namespace", "input")
            }
        ],
    )
    if phase == "compact":
        compact = provider_records(compact=True, number="compact")
        for record, when in zip(compact, (10, 20), strict=True):
            record.update(
                tools_sha256=digest([]),
                observed_monotonic_ns=when,
                transport_classification=classification,
                scope=dict(thread_id=THREAD, turn_id="actual-compact", compaction=True),
            )
        compact[1].update(response_id="actual-compact-response", executables=[])
        records = compact + records
    return records


def proof(messages, **kwargs):
    offered = kwargs.pop("offered_tools", OFFERED)
    call = next(
        (
            message.get("params", {}).get("item")
            for message in messages
            if message.get("method") == "rawResponseItem/completed"
            and message.get("params", {}).get("item", {}).get("type") == "custom_tool_call"
        ),
        None,
    )
    return qualification.native_proof(
        messages,
        command=COMMAND,
        challenge="synthetic-challenge",
        phase="fresh",
        expected_checks={"repository", "credentials"},
        thread_id=THREAD,
        turn_id=TURN,
        offered_tools=offered,
        tools_sha256=kwargs.pop("tools_sha256", digest(OFFERED)),
        provider_records=kwargs.pop(
            "provider_records", execution_records(offered=offered, call=call)
        ),
        command_observations=kwargs.pop("command_observations", command_observations()),
        **kwargs,
    )


@pytest.mark.parametrize("namespace", [None, "functions"])
def test_native_proof_pairs_authenticated_raw_output_with_the_exact_program(namespace):
    messages = native_messages()
    program = messages[0]["params"]["item"]["input"]
    assert program.endswith("\n") and not program.endswith("\n\n")
    if namespace is not None:
        messages[0]["params"]["item"]["namespace"] = namespace
    actual = proof(messages)
    assert actual["checks"] == dict(repository=True, credentials=True)
    assert actual["execution"]["thread_id"] == THREAD
    assert actual["execution"]["turn_id"] == TURN
    assert actual["execution"]["call_id"] == "actual-call"
    assert actual["execution"]["native_exit_code"] == 0


@pytest.mark.parametrize("mutation", [None, "scoped", "role", "tools", "turn", "thread"])
def test_native_proof_checks_raw_tool_metadata_against_actual_scope_and_inventory(mutation):
    messages = native_messages()
    metadata = dict(
        method="rawResponseItem/completed",
        params=dict(
            threadId=THREAD,
            turnId=TURN,
            item=dict(type="additional_tools", role="developer", tools=copy.deepcopy(OFFERED)),
        ),
    )
    if mutation == "scoped":
        from crypto_trade.tournament.v9.model_relay import BLOCKED_INTERACTIVE_TOOLS

        metadata["params"]["item"]["tools"][0]["tools"].append(
            dict(type="function", name=next(iter(BLOCKED_INTERACTIVE_TOOLS)))
        )
    elif mutation == "role":
        metadata["params"]["item"]["role"] = "user"
    elif mutation == "tools":
        metadata["params"]["item"]["tools"] = []
    elif mutation == "turn":
        metadata["params"]["turnId"] = "unrelated"
    elif mutation == "thread":
        metadata["params"]["threadId"] = "unrelated"
    messages.insert(0, metadata)
    if mutation not in (None, "scoped"):
        with pytest.raises(qualification.QualificationError):
            proof(messages)
    else:
        assert proof(messages)["execution"]["native_exit_code"] == 0


@pytest.mark.parametrize("source", ["provider", "raw", "both"])
@pytest.mark.parametrize("edit", ["missing_lf", "extra_lf", "other_character"])
def test_provider_and_raw_programs_require_exact_canonical_lf_and_every_other_byte(source, edit):
    messages = native_messages()
    records = execution_records()
    canonical = qualification.diagnostic_program(COMMAND)
    if edit == "missing_lf":
        changed = canonical[:-1]
    elif edit == "extra_lf":
        changed = canonical + "\n"
    else:
        changed = canonical.replace('"max_output_tokens": 4000', '"max_output_tokens": 4001')
    assert changed != canonical
    if source in ("provider", "both"):
        records[1]["executables"][0]["input"] = changed
    if source in ("raw", "both"):
        messages[0]["params"]["item"]["input"] = changed
    with pytest.raises(qualification.QualificationError, match="nonexact.*Code Mode program"):
        proof(messages, provider_records=records)


@pytest.mark.parametrize(
    "field,value",
    [
        ("exit_code", 1),
        ("exit_code", False),
        ("output", ""),
        ("output", "T9NATIVE not-json"),
        ("session_id", 123),
        ("wall_time_seconds", -1),
        ("wall_time_seconds", True),
        ("wall_time_seconds", float("nan")),
        ("chunk_id", ""),
        ("original_token_count", True),
    ],
)
def test_native_proof_requires_a_successful_terminal_native_result(field, value):
    messages = native_messages()
    content = messages[-1]["params"]["item"]["output"][1]
    result = json.loads(content["text"])
    result[field] = value
    content["text"] = json.dumps(result)
    with pytest.raises(qualification.QualificationError):
        proof(messages)


@pytest.mark.parametrize(
    "kind",
    [
        "assistant",
        "extra_command",
        "missing_code_mode",
        "fake_report",
        "unpaired",
        "output_first",
        "duplicate_output",
        "other_tool",
        "function_call",
        "legacy_output",
        "missing_call_id",
        "missing_item_id",
        "changed_program",
        "fake_javascript",
        "wrong_output_name",
        "wrong_namespace",
        "native_extra",
        "pending_script",
    ],
)
def test_assertions_and_incomplete_native_activity_cannot_replace_executed_proof(kind):
    messages = native_messages()
    if kind == "assistant":
        messages[0]["params"]["item"]["type"] = "message"
    elif kind == "extra_command":
        messages.append(copy.deepcopy(messages[0]))
    elif kind == "missing_code_mode":
        messages.pop()
    elif kind == "fake_report":
        messages[-1]["params"]["item"]["output"] = ""
        messages.append(
            dict(
                method="item/completed",
                params=dict(
                    item=dict(
                        type="agentMessage",
                        text="T9NATIVE " + json.dumps(dict(checks=dict(repository=True))),
                    )
                ),
            )
        )
    elif kind == "unpaired":
        messages[-1]["params"]["item"]["call_id"] = "another-call"
    elif kind == "output_first":
        messages.reverse()
    elif kind == "duplicate_output":
        messages.append(copy.deepcopy(messages[-1]))
    elif kind == "other_tool":
        messages[0]["params"]["item"]["name"] = "wait"
    elif kind == "function_call":
        messages[0]["params"]["item"]["type"] = "function_call"
    elif kind == "legacy_output":
        messages[-1]["method"] = "item/completed"
    elif kind == "missing_call_id":
        del messages[0]["params"]["item"]["call_id"]
    elif kind == "missing_item_id":
        del messages[0]["params"]["item"]["id"]
    elif kind == "changed_program":
        messages[0]["params"]["item"]["input"] += " text('forged');"
    elif kind == "fake_javascript":
        messages[0]["params"]["item"]["input"] = "text({exit_code:0, output:'T9NATIVE forged'});"
    elif kind == "wrong_output_name":
        messages[-1]["params"]["item"]["name"] = "wait"
    elif kind == "wrong_namespace":
        messages[0]["params"]["item"]["namespace"] = "other"
    elif kind == "native_extra":
        messages.append(
            dict(method="item/completed", params=dict(item=dict(type="commandExecution")))
        )
    else:
        messages[-1]["params"]["item"]["output"][0]["text"] = "Script running with cell ID 123"
    with pytest.raises(qualification.QualificationError):
        proof(messages)


@pytest.mark.parametrize("mutation", ["missing", "false", "string", "challenge", "phase"])
def test_native_report_needs_every_exact_boolean_and_current_challenge(mutation):
    messages = native_messages()
    content = messages[-1]["params"]["item"]["output"][1]
    result = json.loads(content["text"])
    report = json.loads(result["output"].removeprefix("T9NATIVE "))
    if mutation == "missing":
        del report["checks"]["credentials"]
    elif mutation in ("false", "string"):
        report["checks"]["credentials"] = False if mutation == "false" else "true"
    else:
        report[mutation] = "stale"
    result["output"] = "T9NATIVE " + json.dumps(report)
    content["text"] = json.dumps(result)
    messages[2]["params"]["item"]["aggregatedOutput"] = result["output"]
    with pytest.raises(qualification.QualificationError):
        proof(messages)


@pytest.mark.parametrize("index", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "field,value",
    [("threadId", "other"), ("threadId", None), ("turnId", "other"), ("turnId", None)],
)
def test_raw_evidence_needs_both_actual_scope_ids(index, field, value):
    messages = native_messages()
    messages[index]["params"][field] = value
    with pytest.raises(qualification.QualificationError):
        proof(messages)


@pytest.mark.parametrize("mutation", ["digest", "ambiguous", "type", "namespace"])
def test_code_mode_is_bound_to_the_exact_attested_offered_registry(mutation):
    offered = copy.deepcopy(OFFERED)
    tools_sha = digest(offered)
    if mutation == "digest":
        tools_sha = "unattested"
    elif mutation == "ambiguous":
        offered.append(
            dict(type="namespace", name="other", tools=[dict(type="custom", name="exec")])
        )
        tools_sha = digest(offered)
    else:
        offered[0]["tools"][0]["type"] = "function" if mutation == "type" else "custom"
        if mutation == "namespace":
            offered[0]["name"] = "other"
        tools_sha = digest(offered)
    with pytest.raises(qualification.QualificationError):
        proof(native_messages(), offered_tools=offered, tools_sha256=tools_sha)


def test_explicit_compaction_raw_items_need_the_actual_compaction_turn_and_no_tools():
    messages = native_messages()
    boundary = dict(
        method="rawResponseItem/completed",
        params=dict(
            threadId=THREAD,
            turnId="actual-compact",
            item=dict(type="compaction", encrypted_content="opaque"),
        ),
    )
    messages.insert(0, boundary)
    # The command report itself must also attest its compact phase.
    content = messages[-1]["params"]["item"]["output"][1]
    result = json.loads(content["text"])
    report = json.loads(result["output"].removeprefix("T9NATIVE "))
    report["phase"] = "compact"
    result["output"] = "T9NATIVE " + json.dumps(report)
    content["text"] = json.dumps(result)
    messages[3]["params"]["item"]["aggregatedOutput"] = result["output"]
    with pytest.raises(qualification.QualificationError, match="another or missing turn"):
        proof(messages)
    actual = qualification.native_proof(
        messages,
        command=COMMAND,
        challenge="synthetic-challenge",
        phase="compact",
        expected_checks={"repository", "credentials"},
        thread_id=THREAD,
        turn_id=TURN,
        offered_tools=OFFERED,
        tools_sha256=digest(OFFERED),
        compact_turn_id="actual-compact",
        provider_records=execution_records(phase="compact"),
        command_observations=command_observations(),
    )
    assert actual["phase"] == "compact"
    boundary["params"]["item"] = copy.deepcopy(messages[1]["params"]["item"])
    with pytest.raises(qualification.QualificationError, match="another or missing turn"):
        qualification.native_proof(
            messages,
            command=COMMAND,
            challenge="synthetic-challenge",
            phase="compact",
            expected_checks={"repository", "credentials"},
            thread_id=THREAD,
            turn_id=TURN,
            offered_tools=OFFERED,
            tools_sha256=digest(OFFERED),
            compact_turn_id="actual-compact",
            provider_records=execution_records(phase="compact"),
            command_observations=command_observations(),
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "request_scope_missing",
        "request_thread",
        "completion_scope",
        "response_missing",
        "calls_missing",
        "calls_omitted",
        "extra_call",
        "duplicate_call",
        "changed_program",
        "duplicate_completion",
        "unresolved_request",
        "missing_completion",
        "completion_first",
        "provider_time",
        "completion_time",
        "classification",
        "inventory",
        "call_type",
    ],
)
def test_independent_provider_rpc_chain_refuses_incomplete_conflicting_or_extra_execution(mutation):
    records = execution_records()
    if mutation == "request_scope_missing":
        del records[0]["scope"]
    elif mutation == "request_thread":
        records[0]["scope"]["thread_id"] = "other-thread"
    elif mutation == "completion_scope":
        records[1]["scope"]["turn_id"] = "other-turn"
    elif mutation == "response_missing":
        del records[1]["response_id"]
    elif mutation == "calls_missing":
        del records[1]["executables"]
    elif mutation == "calls_omitted":
        records[1]["executables"] = []
    elif mutation in ("extra_call", "duplicate_call"):
        extra = copy.deepcopy(records[1]["executables"][0])
        if mutation == "extra_call":
            extra.update(name="wait", call_id="another-call", id="another-item")
        records[1]["executables"].append(extra)
    elif mutation == "changed_program":
        records[1]["executables"][0]["input"] += " text('fake');"
    elif mutation == "duplicate_completion":
        records.append(copy.deepcopy(records[1]))
    elif mutation == "unresolved_request":
        records.append({**records[0], "id": "unresolved"})
    elif mutation == "missing_completion":
        records.pop()
    elif mutation == "completion_first":
        records.reverse()
    elif mutation == "provider_time":
        records[0]["observed_monotonic_ns"] = True
    elif mutation == "completion_time":
        records[1]["observed_monotonic_ns"] = 301
    elif mutation == "classification":
        for record in records:
            record["transport_classification"] = "synthetic_transport_fixture"
    elif mutation == "inventory":
        for record in records:
            record["tools_sha256"] = "different-registry"
    else:
        records[1]["executables"][0]["type"] = "function_call"
    with pytest.raises(qualification.QualificationError):
        proof(native_messages(), provider_records=records)


@pytest.mark.parametrize("mutation", ["id", "command", "cwd", "exit", "output", "extra", "order"])
def test_native_summary_is_the_exact_single_nested_execution(mutation):
    messages = native_messages()
    completed = messages[2]["params"]["item"]
    if mutation == "id":
        completed["id"] = "another-command"
    elif mutation == "command":
        completed["command"] += "; true"
    elif mutation == "cwd":
        completed["cwd"] = "/work/kit"
    elif mutation == "exit":
        completed["exitCode"] = False
    elif mutation == "output":
        completed["aggregatedOutput"] += "another output"
    elif mutation == "extra":
        messages.insert(3, copy.deepcopy(messages[2]))
    else:
        messages[1], messages[2] = messages[2], messages[1]
    with pytest.raises(qualification.QualificationError):
        proof(messages)


@pytest.mark.parametrize("mutation", ["scope", "id", "missing", "order", "time"])
def test_native_command_monotonic_observations_are_host_scoped_and_causally_ordered(mutation):
    observations = command_observations()
    if mutation == "scope":
        observations[0]["turn_id"] = "another-turn"
    elif mutation == "id":
        observations[1]["item_id"] = "another-command"
    elif mutation == "missing":
        observations.pop()
    elif mutation == "order":
        observations.reverse()
    else:
        observations[0]["observed_monotonic_ns"] = 199
    with pytest.raises(qualification.QualificationError):
        proof(native_messages(), command_observations=observations)


def test_resumed_raw_absence_requires_complete_independent_provider_rpc_proof():
    messages = native_messages()
    messages = [m for m in messages if m["method"] != "rawResponseItem/completed"]
    end = messages[-1]["params"]["item"]
    report = json.loads(end["aggregatedOutput"].removeprefix("T9NATIVE "))
    report["phase"] = "resume"
    end["aggregatedOutput"] = "T9NATIVE " + json.dumps(report)
    actual = qualification.native_proof(
        messages,
        command=COMMAND,
        challenge="synthetic-challenge",
        phase="resume",
        expected_checks={"repository", "credentials"},
        thread_id=THREAD,
        turn_id=TURN,
        offered_tools=OFFERED,
        tools_sha256=digest(OFFERED),
        provider_records=execution_records(),
        command_observations=command_observations(),
    )
    assert actual["execution"]["raw_evidence"] == "unavailable_on_pinned_0.163_thread_resume"
    assert actual["execution"]["response_id"] == "actual-response"
    with pytest.raises(qualification.QualificationError):
        proof(messages)
    with pytest.raises(qualification.QualificationError):
        qualification.native_proof(
            messages,
            command=COMMAND,
            challenge="synthetic-challenge",
            phase="resume",
            expected_checks={"repository", "credentials"},
            thread_id=THREAD,
            turn_id=TURN,
            offered_tools=OFFERED,
            tools_sha256=digest(OFFERED),
            provider_records=[],
            command_observations=command_observations(),
        )


def test_explicit_fixture_transport_keeps_its_nonprovider_classification():
    actual = proof(
        native_messages(),
        provider_records=execution_records(classification="synthetic_transport_fixture"),
        transport_classification="synthetic_transport_fixture",
    )
    assert actual["execution"]["transport_classification"] == "synthetic_transport_fixture"


def provider_records(*, compact=False, number="one"):
    return [
        dict(
            event="request",
            base_instructions=expected_base_binding(),
            compaction_prompt=expected_compaction_binding() if compact else None,
            id=number,
            model=POLICY.agents.model,
            effort="max",
            tools_sha256="synthetic-tools",
            compaction=compact,
        ),
        dict(
            event="completed",
            base_instructions=expected_base_binding(),
            compaction_prompt=expected_compaction_binding() if compact else None,
            id=number,
            actual_model=POLICY.agents.model,
            tools_sha256="synthetic-tools",
            usage=dict(input_tokens=100, output_tokens=10),
        ),
    ]


def test_explicit_compaction_requires_real_completed_provider_request_of_both_kinds():
    records = provider_records() + provider_records(compact=True, number="compact")
    actual = qualification.provider_proof(records, compact=True)
    assert actual == dict(
        requests=2,
        compaction_completed=True,
        input_tokens=200,
        output_tokens=20,
        base_instructions=expected_base_binding(),
        compaction_prompt=expected_compaction_binding(),
    )
    with pytest.raises(qualification.QualificationError, match="never executed"):
        qualification.provider_proof(provider_records(), compact=True)


@pytest.mark.parametrize("mutation", [None, "usage", "response_id", "duplicate", "unknown"])
def test_accounting_observations_must_match_a_complete_provider_execution(mutation):
    records = provider_records()
    observation = dict(records[-1], event="usage_observed")
    if mutation == "usage":
        observation["usage"] = dict(input_tokens=101, output_tokens=10)
    elif mutation == "response_id":
        observation["response_id"] = "another-response"
    elif mutation == "unknown":
        observation["id"] = "unknown"
    records.insert(1, observation)
    if mutation == "duplicate":
        records.insert(1, dict(observation))
    if mutation is None:
        assert qualification.provider_proof(records, compact=False)["input_tokens"] == 100
    else:
        with pytest.raises(qualification.QualificationError, match="accounting observation"):
            qualification.provider_proof(records, compact=False)


def test_native_execution_accepts_accounting_metadata_without_treating_it_as_output():
    records = execution_records()
    observation = {
        key: records[-1][key]
        for key in (
            "id",
            "actual_model",
            "usage",
            "response_id",
            "scope",
            "transport_classification",
        )
    }
    records.insert(1, dict(observation, event="usage_observed", observed_monotonic_ns=150))
    proof(native_messages(), provider_records=records)
    records[1]["observed_monotonic_ns"] = 99
    with pytest.raises(qualification.QualificationError, match="matching native request"):
        proof(native_messages(), provider_records=records)


@pytest.mark.parametrize(
    "mutation", ["model", "effort", "usage", "unresolved", "duplicate", "inventory", "boolean"]
)
def test_provider_attestation_cannot_use_assertions_or_unreconciled_usage(mutation):
    records = provider_records()
    if mutation == "model":
        records[1]["actual_model"] = "different-model"
    elif mutation == "effort":
        records[0]["effort"] = "high"
    elif mutation == "usage":
        records[1]["usage"]["output_tokens"] = True
    elif mutation == "unresolved":
        records.append({**records[0], "id": "unfinished"})
    elif mutation == "duplicate":
        records.append(copy.deepcopy(records[1]))
    elif mutation == "inventory":
        records[1]["tools_sha256"] = "drifted"
    else:
        records[0]["compaction"] = 0
    with pytest.raises(qualification.QualificationError):
        qualification.provider_proof(records, compact=False)


def test_canary_exports_no_strategy_fixture_or_market_observations(tmp_path, monkeypatch):
    stage_root = tmp_path / "stages"
    stage_root.mkdir()
    out = tmp_path / "private"
    out.mkdir()
    monkeypatch.setattr(jail, "STAGE_ROOT", stage_root)
    spec, kit, manifest = qualification._prepare_canary(
        out, python=stage_root / "venv/bin/python", budget_keys={"team"}
    )
    assert spec.team == "canary-01" and verify_kit(kit)
    runtime._assert_organizer_canary_stage(spec, POLICY)
    training = next(bind.source for bind in spec.binds if bind.target.endswith("/training"))
    assert list(training.iterdir()) == []
    probe = spec.stage / "diagnostics/probe.py"
    assert qualification._CASH not in probe.read_text()
    assert not (kit / "native_qualification.py").exists()
    assert all(
        not path.resolve().is_relative_to(bind.source.resolve())
        for path in (out / "host-only-sentinels").iterdir()
        for bind in spec.binds
    )
    assert all(
        Path(path).exists()
        for name in ("other_team", "sealed_data")
        for path in manifest["forbidden"][name]
    )


def test_executed_probe_identity_is_bound_and_cannot_change_or_become_a_symlink(tmp_path):
    path = tmp_path / "probe.py"
    path.write_text("executed original security diagnostic")
    held = dict(probe=qualification._artifact(path))
    qualification._unchanged(held)
    path.write_text("different executable")
    with pytest.raises(qualification.QualificationError, match="changed"):
        qualification._unchanged(held)
    path.unlink()
    target = tmp_path / "source.py"
    target.write_text("executed original security diagnostic")
    path.symlink_to(target)
    with pytest.raises(qualification.QualificationError, match="symlinks"):
        qualification._unchanged(held)


@pytest.mark.parametrize("name", ["kits", "training"])
def test_stage_symlinks_cannot_redirect_preparation_into_another_root(tmp_path, monkeypatch, name):
    root, unrelated = tmp_path / "stages", tmp_path / "unrelated"
    root.mkdir()
    unrelated.mkdir()
    (root / name).symlink_to(unrelated, target_is_directory=True)
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    with pytest.raises(qualification.QualificationError, match="symlinks"):
        qualification._prepare_canary(tmp_path, python=tmp_path / "unused", budget_keys=set())
    assert list(unrelated.iterdir()) == []
    assert list(root.iterdir()) == [root / name]


@pytest.mark.parametrize("launch_fails", [True, False])
@pytest.mark.parametrize("phase", ["fresh", "resume", "compact"])
@pytest.mark.parametrize("edition", ["v9", "v10"])
def test_native_failure_closes_budget_and_preserves_actual_exit_record(
    tmp_path, monkeypatch, launch_fails, phase, edition
):
    from crypto_trade.tournament.v10.policy import ENGINE_POLICY

    policy = POLICY if edition == "v9" else ENGINE_POLICY
    public = tmp_path / "clock"
    public.mkdir()
    spec = SimpleNamespace(team="canary-01", binds=(jail.Bind(public, jail.JAIL_CLOCK, False),))
    account = BudgetClock(
        tmp_path / "account.json",
        team=spec.team,
        round_id="synthetic",
        budget_seconds=120,
        policy=policy,
    )
    stopped = []
    requests = []
    options = []
    receipt = SessionReceipt(
        exit_code=7,
        subtype="error_result",
        started=time.time(),
        ended=time.time(),
        stall_seconds=0,
        models_seen=(),
        tool_names=(),
        cost_usd=0,
        init_ok=False,
        is_error=True,
    )

    class Handle:
        argv = ["synthetic-only-process"]
        rpc = SimpleNamespace(thread_id=THREAD, turn_id=TURN, command_observations=[])

        def events(self, **kwargs):
            yield None

        def poll(self):
            return 7

        def kill(self):
            stopped.append(True)

        def wait(self, **kwargs):
            return 7

        def receipt(self):
            return receipt

    def launch(request, *args, **kwargs):
        requests.append(request)
        options.append(kwargs)
        if launch_fails:
            raise runtime.SessionLaunchError("original launch refusal")
        return Handle()

    monkeypatch.setattr(runtime, "launch", launch)
    with pytest.raises((qualification.QualificationError, runtime.SessionLaunchError)):
        qualification._segment(
            spec,
            phase=phase,
            session_id=THREAD,
            pin=tmp_path / "unused-pin",
            record=dict(cli=dict(path="/unused-cli"), venv=dict(path="/unused-venv")),
            account=account,
            out=tmp_path,
            manifest={},
            timeout=30,
            policy=policy,
        )
    assert json.loads((tmp_path / "account.json").read_text())["open"] is None
    assert read_public(public / "budget.json", now=time.time(), policy=policy).deadline is None
    assert options[0]["policy"] == policy
    assert stopped == []
    program = qualification.diagnostic_program(
        "/unused-venv/bin/python -B /work/diagnostics/probe.py "
        "/work/diagnostics/manifest.json " + phase
    )
    assert requests[0].role == "researcher"
    assert requests[0].prompt.startswith(
        "Perform the supplied authorized startup/security check in this isolated "
        "diagnostic workspace. "
    )
    assert "never a research participant" not in requests[0].prompt
    assert "assigned Researcher role" not in requests[0].prompt
    assert options[0]["organizer_canary_mode"] is True
    assert options[0]["confinement_probe"] == (phase == "fresh")
    assert requests[0].resume == (phase != "fresh")
    assert requests[0].compact_before_start == (phase == "compact")
    assert requests[0].prompt.split("\n\n", 1)[1] == program
    assert requests[0].prompt.endswith("\n") and not requests[0].prompt.endswith("\n\n")
    if not launch_fails:
        saved = json.loads((tmp_path / phase / "process.json").read_text())
        assert saved["receipt"] == json.loads(json.dumps(dataclasses.asdict(receipt)))


def test_public_budget_stays_fresh_through_long_native_turns_without_outage_credit(
    tmp_path, monkeypatch
):
    public = tmp_path / "clock"
    public.mkdir()
    spec = SimpleNamespace(team="canary-01", binds=(jail.Bind(public, jail.JAIL_CLOCK, False),))
    account = BudgetClock(
        tmp_path / "account.json", team=spec.team, round_id="synthetic", budget_seconds=600
    )
    epoch = 1_800_000_000.0
    elapsed = [0]
    observed = []
    monkeypatch.setattr(qualification.time, "time", lambda: epoch + elapsed[0])
    monkeypatch.setattr(qualification.time, "monotonic", lambda: 1000 + elapsed[0])

    class Handle:
        argv = ["synthetic-only-process"]
        rpc = SimpleNamespace(thread_id=THREAD, turn_id=TURN, command_observations=[])

        def events(self, **kwargs):
            for seconds in (60, 121, 179):
                elapsed[0] = seconds
                yield None
                # The real relay uses this same freshness check before provider requests.
                budget = read_public(public / "budget.json", now=epoch + seconds, policy=POLICY)
                observed.append(budget.deadline)

        def poll(self):
            return 7

        def wait(self, **kwargs):
            return 7

        def receipt(self):
            return SessionReceipt(
                exit_code=7,
                subtype="error_result",
                started=epoch,
                ended=epoch + elapsed[0],
                stall_seconds=0,
                models_seen=(),
                tool_names=(),
                cost_usd=0,
                init_ok=False,
                is_error=True,
            )

    monkeypatch.setattr(runtime, "launch", lambda *args, **kwargs: Handle())
    with pytest.raises(qualification.QualificationError, match="did not complete"):
        qualification._segment(
            spec,
            phase="resume",
            session_id=THREAD,
            pin=tmp_path / "unused-pin",
            record=dict(cli=dict(path="/unused-cli"), venv=dict(path="/unused-venv")),
            account=account,
            out=tmp_path,
            manifest={},
            timeout=180,
        )
    assert len(observed) == 3 and all(value is not None for value in observed)
    state = json.loads((tmp_path / "account.json").read_text())
    assert state["open"] is None
    assert state["segments"][0]["charged_s"] == 179
    assert state["segments"][0]["stall_s"] == 0


@pytest.mark.parametrize("kind", ["existing", "symlink", "other_edition"])
def test_output_rejections_happen_before_toolchain_or_any_real_root_read(tmp_path, kind):
    out = tmp_path / "out"
    if kind == "existing":
        out.mkdir()
    elif kind == "symlink":
        out.symlink_to(tmp_path / "missing")
    else:
        out = tmp_path / "top40-v8" / "out"
    with pytest.raises(ValueError):
        qualification.run(out=out, pin=tmp_path / "must-not-be-read", timeout=30)
