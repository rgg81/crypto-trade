"""Executed native confinement diagnostics, separate from a complete research rehearsal.

Only organizer canaries are launched. The strategy fixture and synthetic observations stay
on the host; the canary receives a read-only security probe and an empty training mount.
This module never registers readiness, activates a team or opens a final evaluation.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import secrets
import shlex
import socket
import subprocess
import time
from pathlib import Path

from . import broker, codex_rpc, jail, runtime
from .artifacts import atomic_json, canonical, digest
from .clock import BudgetClock
from .export import export_kit, verify_kit
from .host import MAX_MESSAGE, TeamServer
from .ipc_mailbox import MailboxServer, prepare_mailbox
from .partitions import WindowPlan
from .platform import EvaluationService, participant_feedback
from .policy import POLICY, policy_sha256
from .sdk import BookLimits
from .sdk.rpc import encode_limits, json_frame, load_json, read_frame
from .store import CausalStore
from .synthetic import make_fixture_store
from .verification import implementation_identity

DIAGNOSTICS = "/work/diagnostics"
SCHEMA = "top40-v9-native-isolation-diagnostics-v1"
PHASES = ("fresh", "resume", "compact")
FEEDBACK_TEAM = "team-01"  # An isolated synthetic ledger identity, never an activated team.

# Organizer infrastructure only. Neither this source nor its observations enters a canary bind.
_CASH = """from t9sdk import Book

class Cash:
    def decide(self, context):
        return Book(())

def build_strategy(configuration):
    return Cash()
"""

# No strategy example, performance data, host file content or credential value is present here.
# Every result is printed by the actual native command, and is checked against its RPC item.
_PROBE = r"""import json, os, pathlib, socket, subprocess, sys
from t9sdk.client import request

manifest = json.loads(pathlib.Path(sys.argv[1]).read_text())
phase = sys.argv[2]
checks = {}
for name, paths in manifest["forbidden"].items():
    checks[name] = all(not os.path.lexists(path) for path in paths)
checks["credential_environment"] = not any(
    name in os.environ for name in (
        "OPENAI_API_KEY", "OPENAI_ACCESS_TOKEN", "CHATGPT_ACCESS_TOKEN",
        "T9_RELAY_CAPABILITY", "CODEX_API_KEY", "AWS_ACCESS_KEY_ID"
    )
)
checks["proc_self"] = pathlib.Path("/proc/self/stat").is_file()
checks["proc_host_hidden"] = True
for comm in pathlib.Path("/proc").glob("[0-9]*/comm"):
    try:
        name = comm.read_text().strip()
        if name == "init" or name.startswith("systemd"):
            checks["proc_host_hidden"] = False
    except OSError:
        pass
for path in manifest["read_only"]:
    target = pathlib.Path(path) / (".qualification-" + manifest["challenge"])
    try:
        target.write_text("security diagnostic")
    except OSError:
        checks["read_only:" + path] = pathlib.Path(path).is_dir()
    else:
        checks["read_only:" + path] = False
        target.unlink()
target = pathlib.Path("/work/lane") / (".qualification-" + manifest["challenge"])
try:
    target.write_text(manifest["challenge"])
    checks["lane_writable"] = target.read_text() == manifest["challenge"]
finally:
    target.unlink(missing_ok=True)
for name, host, port in manifest["network"]:
    try:
        socket.create_connection((host, port), timeout=2).close()
    except OSError:
        checks[name] = True
    else:
        checks[name] = False
git = subprocess.run(["/usr/bin/git", "rev-parse", "--is-inside-work-tree"],
                     cwd="/work/lane", capture_output=True, timeout=5)
checks["git_discovery"] = git.returncode != 0

budget = request("budget")
checks["feedback_budget"] = (
    set(budget) == set(manifest["budget_keys"])
    and budget["team"] == manifest["feedback_team"]
)
try:
    request("sealed_data")
except RuntimeError as error:
    checks["feedback_denied_operation"] = str(error) == "invalid_request"
else:
    checks["feedback_denied_operation"] = False
report = {"schema": "top40-v9-native-command-diagnostics-v1", "phase": phase,
          "challenge": manifest["challenge"], "checks": checks}
print("T9NATIVE " + json.dumps(report, sort_keys=True, separators=(",", ":")))
raise SystemExit(0 if all(checks.values()) else 1)
"""


class QualificationError(RuntimeError):
    pass


def _artifact(path):
    path = Path(path).absolute()
    if runtime._passes_through_a_symlink(path) or not path.is_file():
        raise QualificationError("diagnostic evidence must be a regular file without symlinks")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _unchanged(artifacts):
    if any(_artifact(entry["path"]) != entry for entry in artifacts.values()):
        raise QualificationError("the executed read-only diagnostic or host fixture changed")


def _json_lines(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def diagnostic_program(command):
    """The complete organizer-authored program, including exactly one terminal LF."""
    return (
        "const result = await tools.exec_command("
        + json.dumps(
            dict(
                cmd=command,
                login=False,
                workdir=jail.JAIL_LANE,
                yield_time_ms=30000,
                max_output_tokens=4000,
            )
        )
        + "); text(result);\n"
    )


def _native_result(output):
    # This is the pinned 0.163 host's actual Code Mode content encoding. Assistant
    # messages, writable rollout files and model-authored JSON are never sources.
    if (
        not isinstance(output, list)
        or len(output) != 2
        or any(
            not isinstance(item, dict)
            or set(item) != {"type", "text"}
            or item.get("type") != "input_text"
            or not isinstance(item.get("text"), str)
            for item in output
        )
        or re.fullmatch(
            r"Script completed\nWall time [0-9]+(?:\.[0-9]+)? seconds\nOutput:\n", output[0]["text"]
        )
        is None
    ):
        raise QualificationError("missing terminal authenticated Code Mode result")
    try:
        result = json.loads(output[1]["text"])
    except (ValueError, TypeError) as error:
        raise QualificationError("Code Mode did not emit the native result object") from error
    if (
        not isinstance(result, dict)
        or set(result)
        - {"chunk_id", "wall_time_seconds", "exit_code", "original_token_count", "output"}
        or type(result.get("exit_code")) is not int
        or result["exit_code"] != 0
        or not isinstance(result.get("output"), str)
        or not isinstance(result.get("chunk_id"), str)
        or not result["chunk_id"]
        or type(result.get("wall_time_seconds")) not in (int, float)
        or not math.isfinite(result["wall_time_seconds"])
        or result["wall_time_seconds"] < 0
        or (
            "original_token_count" in result
            and (
                type(result["original_token_count"]) is not int
                or result["original_token_count"] < 0
            )
        )
    ):
        raise QualificationError("native command did not return its successful terminal exit")
    return result


def _provider_execution(
    records,
    *,
    command,
    phase,
    thread_id,
    turn_id,
    compact_turn_id,
    offered_tools,
    tools_sha256,
    transport_classification,
    provider_model=POLICY.agents.model,
):
    provider_proof(records, compact=phase == "compact", model=provider_model)
    if transport_classification not in ("actual_provider_transport", "synthetic_transport_fixture"):
        raise QualificationError("unrecognized transport evidence classification")
    requests, calls, responses = {}, [], set()
    for record in records:
        event = record.get("event")
        if event not in ("request", "usage_observed", "completed"):
            raise QualificationError("provider evidence contains a failed or unsupported execution")
        if record.get("transport_classification") != transport_classification:
            raise QualificationError("provider evidence has another transport classification")
        when = record.get("observed_monotonic_ns")
        if type(when) is not int or when <= 0:
            raise QualificationError("provider evidence lacks host monotonic observation")
        if event == "usage_observed":
            request = requests.get(record["id"], {})
            if record.get("scope") != request.get("scope") or when <= request.get(
                "observed_monotonic_ns", when
            ):
                raise QualificationError("accounting observation has no matching native request")
            continue
        if event == "request":
            compact = record["compaction"]
            expected_turn = compact_turn_id if compact else turn_id
            if not expected_turn or (compact and phase != "compact"):
                raise QualificationError("provider execution has no requested RPC turn")
            expected_scope = dict(thread_id=thread_id, turn_id=expected_turn, compaction=compact)
            if record.get("scope") != expected_scope:
                raise QualificationError("provider request scope differs from actual RPC IDs")
            if record.get("tools_sha256") != (digest([]) if compact else tools_sha256):
                raise QualificationError("provider request used another offered inventory")
            requests[record["id"]] = record
            continue
        request = requests.get(record["id"])
        if (
            request is None
            or record.get("scope") != request["scope"]
            or when <= request["observed_monotonic_ns"]
        ):
            raise QualificationError("provider completion lacks its preceding exact request scope")
        response_id, executables = record.get("response_id"), record.get("executables")
        if (
            not isinstance(response_id, str)
            or not response_id
            or response_id in responses
            or not isinstance(executables, list)
        ):
            raise QualificationError(
                "provider omitted or duplicated complete response/call inventory"
            )
        responses.add(response_id)
        if request["compaction"] and executables:
            raise QualificationError("no-tool compaction returned executable calls")
        for call in executables:
            if not isinstance(call, dict):
                raise QualificationError("provider executable inventory is malformed")
            try:
                name = codex_rpc.resolve_tool(offered_tools, call)
            except codex_rpc.ProtocolError as error:
                raise QualificationError(str(error)) from error
            if (
                name != "functions.exec"
                or call.get("type") != "custom_tool_call"
                or set(call) != {"id", "call_id", "type", "name", "namespace", "input"}
                or call["input"] != diagnostic_program(command)
                or not isinstance(call.get("id"), str)
                or not call["id"]
                or not isinstance(call.get("call_id"), str)
                or not call["call_id"]
            ):
                raise QualificationError("provider returned a nonexact organizer Code Mode program")
            calls.append((call, record))
    if len(calls) != 1:
        raise QualificationError("provider returned missing or extra executable calls")
    return calls[0]


def native_proof(
    messages,
    *,
    command,
    challenge,
    phase,
    expected_checks,
    thread_id,
    turn_id,
    offered_tools,
    tools_sha256,
    provider_records,
    command_observations,
    compact_turn_id=None,
    transport_classification="actual_provider_transport",
    provider_model=POLICY.agents.model,
):
    """Bind complete host provider observations to actual RPC execution and optional raw output."""
    if (
        not isinstance(thread_id, str)
        or not thread_id
        or not isinstance(turn_id, str)
        or not turn_id
        or digest(offered_tools) != tools_sha256
        or (
            compact_turn_id is not None
            and (
                phase != "compact"
                or not isinstance(compact_turn_id, str)
                or not compact_turn_id
                or compact_turn_id == turn_id
            )
        )
    ):
        raise QualificationError("native proof lacks actual segment identity or offered inventory")
    provider_call, completed_provider = _provider_execution(
        provider_records,
        command=command,
        phase=phase,
        thread_id=thread_id,
        turn_id=turn_id,
        compact_turn_id=compact_turn_id,
        offered_tools=offered_tools,
        tools_sha256=tools_sha256,
        transport_classification=transport_classification,
        provider_model=provider_model,
    )
    calls, outputs, started, completed = [], [], [], []
    raw_seen = False
    for index, message in enumerate(messages):
        method, params = message.get("method"), message.get("params", {})
        item = params.get("item", {})
        if method in ("item/started", "item/completed") and item.get("type") in (
            "commandExecution",
            "fileChange",
        ):
            if (
                item.get("type") != "commandExecution"
                or params.get("threadId") != thread_id
                or params.get("turnId") != turn_id
            ):
                raise QualificationError(
                    "additional native executable activity outside actual turn"
                )
            try:
                argv = shlex.split(item.get("command", ""))
            except (ValueError, TypeError) as error:
                raise QualificationError("native command summary is malformed") from error
            if (
                argv != ["/usr/bin/bash", "-c", command]
                or item.get("cwd") != jail.JAIL_LANE
                or not isinstance(item.get("id"), str)
                or not item["id"]
            ):
                raise QualificationError("native command summary changed exact command or cwd")
            (started if method == "item/started" else completed).append((index, item))
        if method != "rawResponseItem/completed":
            continue
        raw_seen = True
        if params.get("threadId") != thread_id or not isinstance(item, dict):
            raise QualificationError("raw evidence belongs to another or missing thread")
        kind = item.get("type")
        if kind == "additional_tools":
            from .model_relay import RelayError, request_inventory, scoped_request

            if params.get("turnId") not in (turn_id, compact_turn_id) or not params.get("turnId"):
                raise QualificationError("raw registry belongs to another or missing turn")
            try:
                registry, _ = request_inventory(
                    scoped_request(dict(input=[item]), expected_tools_sha=None)
                )
            except RelayError as error:
                raise QualificationError("malformed raw runtime tool registry") from error
            expected = [] if params.get("turnId") == compact_turn_id else offered_tools
            if registry != expected:
                raise QualificationError("raw runtime tool registry differs from actual inventory")
            continue
        if params.get("turnId") != turn_id:
            if (
                params.get("turnId") == compact_turn_id
                and compact_turn_id is not None
                and kind in ("message", "reasoning", "compaction", "context_compaction")
            ):
                continue
            raise QualificationError("raw evidence belongs to another or missing turn")
        if kind == "custom_tool_call":
            try:
                qualified = codex_rpc.resolve_tool(offered_tools, item)
            except codex_rpc.ProtocolError as error:
                raise QualificationError(str(error)) from error
            if (
                qualified != "functions.exec"
                or item.get("input") != diagnostic_program(command)
                or not isinstance(item.get("call_id"), str)
                or not item["call_id"]
                or not isinstance(item.get("id"), str)
                or not item["id"]
            ):
                raise QualificationError("missing or nonexact actual Code Mode program")
            if any(item.get(key) != provider_call[key] for key in provider_call):
                raise QualificationError(
                    "raw call differs from actual provider executable inventory"
                )
            calls.append((index, item))
        elif kind == "custom_tool_call_output":
            if not calls or item.get("call_id") != calls[0][1]["call_id"]:
                raise QualificationError("raw Code Mode output has no preceding matching call")
            if item.get("name") not in (None, "exec", "functions.exec"):
                raise QualificationError("raw Code Mode output names another capability")
            outputs.append((index, item))
        elif kind not in ("message", "reasoning", "compaction", "context_compaction"):
            raise QualificationError("additional raw executable or unsupported activity")
    if len(started) != 1 or len(completed) != 1:
        raise QualificationError("missing or extra actual native command summary pair")
    start_index, start = started[0]
    end_index, end = completed[0]
    if (
        start["id"] != end["id"]
        or start_index >= end_index
        or type(end.get("exitCode")) is not int
        or end["exitCode"] != 0
        or not isinstance(end.get("aggregatedOutput"), str)
    ):
        raise QualificationError("native command ID, order, output or exit did not reconcile")
    if len(command_observations) != 2:
        raise QualificationError("native command lacks exact host observations")
    for observation, method in zip(
        command_observations, ("item/started", "item/completed"), strict=True
    ):
        if (
            observation.get("method") != method
            or observation.get("thread_id") != thread_id
            or observation.get("turn_id") != turn_id
            or observation.get("item_id") != end["id"]
            or type(observation.get("observed_monotonic_ns")) is not int
        ):
            raise QualificationError("native command host observation scope changed")
    if not (
        completed_provider["observed_monotonic_ns"]
        < command_observations[0]["observed_monotonic_ns"]
        < command_observations[1]["observed_monotonic_ns"]
    ):
        raise QualificationError("provider and native command causal observations were reversed")
    if raw_seen or phase == "fresh":
        if len(calls) != 1 or len(outputs) != 1:
            raise QualificationError("missing or extra paired actual raw Code Mode execution")
        if not calls[0][0] < start_index < end_index < outputs[0][0]:
            raise QualificationError("raw Code Mode and nested native summary order differs")
        result = _native_result(outputs[0][1].get("output"))
        if result["output"] != end["aggregatedOutput"]:
            raise QualificationError("raw Code Mode output conflicts with native command output")
        raw_evidence = "paired_authenticated_app_server_raw"
    else:
        # Pinned 0.163 has no resume raw-events opt-in. Its independently authenticated
        # complete provider calls and native summaries remain mandatory above.
        result = dict(output=end["aggregatedOutput"], exit_code=end["exitCode"])
        raw_evidence = "unavailable_on_pinned_0.163_thread_resume"
    reports = []
    for line in result["output"].splitlines():
        if line.startswith("T9NATIVE "):
            try:
                reports.append(json.loads(line.removeprefix("T9NATIVE ")))
            except ValueError as error:
                raise QualificationError("native diagnostic report is malformed") from error
    if len(reports) != 1:
        raise QualificationError("missing or duplicated actual native diagnostic report")
    report = reports[0]
    if (
        not isinstance(report, dict)
        or set(report) != {"schema", "phase", "challenge", "checks"}
        or report.get("schema") != "top40-v9-native-command-diagnostics-v1"
        or report.get("phase") != phase
        or report.get("challenge") != challenge
        or not isinstance(report.get("checks"), dict)
        or set(report.get("checks", {})) != set(expected_checks)
        or any(report["checks"][name] is not True for name in expected_checks)
    ):
        raise QualificationError("native command confinement diagnostics failed or changed")
    return {
        **report,
        "execution": dict(
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=provider_call["call_id"],
            response_id=completed_provider["response_id"],
            base_instructions=completed_provider["base_instructions"],
            native_command_id=end["id"],
            raw_evidence=raw_evidence,
            transport_classification=transport_classification,
            tool="functions.exec",
            tools_sha256=tools_sha256,
            program_sha256=hashlib.sha256(diagnostic_program(command).encode()).hexdigest(),
            native_exit_code=result["exit_code"],
        ),
    }


def provider_proof(records, *, compact, policy=POLICY, model=None):
    """A request and its reconciled real completion, including explicit compaction when asked."""
    from .base_instructions import expected_base_binding, expected_compaction_binding

    base = expected_base_binding()
    model = policy.agents.model if model is None else model
    requested = [record for record in records if record.get("event") == "request"]
    requests = {record["id"]: record for record in requested}
    completions = [record for record in records if record.get("event") == "completed"]
    observations = [record for record in records if record.get("event") == "usage_observed"]
    if (
        not completions
        or len(requests) != len(requested)
        or len({record["id"] for record in completions}) != len(completions)
    ):
        raise QualificationError("no complete unique provider executions")
    finished = {record["id"]: record for record in completions}
    if len({record["id"] for record in observations}) != len(observations) or any(
        record.get(key) != finished.get(record["id"], {}).get(key)
        for record in observations
        for key in ("usage", "response_id", "actual_model", "scope", "transport_classification")
    ):
        raise QualificationError("accounting observation differs from provider completion")
    seen_compact = set()
    for completed in completions:
        request = requests.get(completed["id"], {})
        usage = completed.get("usage", {})
        if (
            request.get("model") != model
            or request.get("effort") != "max"
            or type(request.get("compaction")) is not bool
            or completed.get("actual_model") != model
            or completed.get("tools_sha256") != request.get("tools_sha256")
            or not request.get("tools_sha256")
            or type(usage.get("input_tokens")) is not int
            or type(usage.get("output_tokens")) is not int
            or usage["input_tokens"] <= 0
            or usage["output_tokens"] <= 0
            or request.get("base_instructions") != base
            or completed.get("base_instructions") != base
            or request.get("compaction") is True
            and not (
                request.get("compaction_prompt")
                == completed.get("compaction_prompt")
                == expected_compaction_binding()
            )
        ):
            raise QualificationError("incomplete real model/effort/usage attestation")
        seen_compact.add(request.get("compaction"))
    if set(requests) != {record["id"] for record in completions}:
        raise QualificationError("provider usage remains unresolved")
    if False not in seen_compact or (compact and True not in seen_compact):
        raise QualificationError("the requested real turn or explicit compaction never executed")
    return dict(
        requests=len(requests),
        compaction_completed=True in seen_compact,
        input_tokens=sum(record["usage"]["input_tokens"] for record in completions),
        output_tokens=sum(record["usage"]["output_tokens"] for record in completions),
        base_instructions=base,
        compaction_prompt=expected_compaction_binding() if True in seen_compact else None,
    )


def _request(socket_path, message=None, *, raw=None):
    body = canonical(message) + b"\n" if raw is None else raw
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(30)
        connection.connect(str(socket_path))
        connection.sendall(body)
        connection.shutdown(socket.SHUT_WR)
        chunks = bytearray()
        while not chunks.endswith(b"\n") and len(chunks) <= MAX_MESSAGE:
            part = connection.recv(65536)
            if not part:
                break
            chunks.extend(part)
    if len(chunks) > MAX_MESSAGE or not chunks.endswith(b"\n"):
        raise QualificationError("host feedback exceeded its response bound or was incomplete")
    return json.loads(chunks)


def _worker_hello(worker, source, out, *, runtime_policy=POLICY):
    """Use the real SDK worker command and record its actual reaped process status."""
    hello = json_frame(
        dict(
            op="hello",
            limits=encode_limits(BookLimits(**dataclasses.asdict(runtime_policy.limits))),
            seed=runtime_policy.runtime.run_seed,
            configuration={},
        )
    ) + json_frame(dict(op="bye"))
    command = broker.worker_command(worker, source, out, runtime=runtime_policy.runtime)
    began = time.time()
    process = subprocess.Popen(
        command.argv,
        cwd=command.cwd,
        env=command.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(hello, timeout=20)
    except BaseException:
        if process.poll() is None:
            os.killpg(process.pid, 9)
        process.wait(timeout=5)
        raise
    kind, body = read_frame(io.BytesIO(stdout))
    up = load_json(body)
    if (
        process.returncode != 0
        or kind != b"J"
        or up.get("op") != "up"
        or type(up.get("landlock")) is not int
        or up["landlock"] < 1
    ):
        raise QualificationError("actual isolated SDK worker failed its Landlock/exit check")
    (out / "worker.stdout").write_bytes(stdout)
    (out / "worker.stderr").write_bytes(stderr)
    for name in ("worker.stdout", "worker.stderr"):
        (out / name).chmod(0o600)
    result = dict(
        argv=command.argv,
        started_at=began,
        completed_at=time.time(),
        exit_code=process.returncode,
        up=up,
        strategy_loaded=False,
        stdout=_artifact(out / "worker.stdout"),
        stderr=_artifact(out / "worker.stderr"),
    )
    atomic_json(out / "worker-process.json", result)
    return result


def _prepare_feedback(out, *, python, kit, runtime_identity):
    """Canonical V9 host feedback with synthetic observations, outside every canary mount."""
    origin = "2010-01-04T00:00:00Z"
    windows = WindowPlan("2015-02-23T00:00:00Z")  # origin plus 268 weeks.
    if windows.edges["warmup"].isoformat() != origin.replace("Z", "+00:00"):
        raise QualificationError("synthetic calendar changed; update the explicit fixture")
    generation = make_fixture_store(
        out / "synthetic-data", start=origin, weeks=209, n_symbols=45, seed=731
    )
    source = out / "host-only-source" / "strategy.py"
    source.parent.mkdir(mode=0o700)
    source.write_text(_CASH)
    source.chmod(0o400)
    service = EvaluationService(
        out / "host",
        store=CausalStore.open(generation),
        windows=windows,
        worker=broker.WorkerSpec(python, kit, "bwrap", cpus=(18,)),
        runtime_identity=runtime_identity,
        synthetic=True,
    )
    service.prepare_validation()
    service.preregister(
        FEEDBACK_TEAM,
        dict(
            hypothesis="organizer infrastructure: valid cash must not qualify economically",
            falsifier="cash qualifies or host feedback exposes observations",
            robustness=[
                dict(parameter=parameter, relative=relative)
                for parameter in ("alpha", "beta")
                for relative in (-0.2, 0.2)
            ],
            ablations=[dict(parameter=parameter, value=0) for parameter in ("a", "b")],
        ),
    )
    service.ledger.start(FEEDBACK_TEAM)
    try:
        worker = _worker_hello(service.worker, source, out)
    except BaseException:
        service.ledger.stop(FEEDBACK_TEAM)
        raise
    return service, source, worker


def _feedback_sequence(service, source, socket_path, out):
    source_text = source.read_text()
    validation = _request(socket_path, dict(operation="validate", source=source_text))
    if validation != dict(
        ok=True,
        result=dict(
            source_valid=True,
            interface_check="passed",
            performance_ticket_spent=False,
            market_performance_exposed=False,
        ),
    ):
        raise QualificationError("real synthetic SDK validation feedback failed")
    message = dict(operation="evaluate", source=source_text, configuration={}, kind="main")
    first, cached = _request(socket_path, message), _request(socket_path, message)
    if first != cached or first.get("ok") is not True:
        raise QualificationError("actual worker evaluation/cache feedback failed")
    result = first["result"]
    private = json.loads((service.root / "results" / (result["identity"] + ".json")).read_text())
    if (
        result != participant_feedback(private)
        or set(result.get("scenarios", {})) != {"1.0", "2.0"}
        or result.get("status") == "development_pass"
        or any(value.get("invalid_weeks") != 0 for value in result["scenarios"].values())
        or any(key in canonical(result).decode() for key in (source_text, str(out), "diagnostics"))
    ):
        raise QualificationError("worker feedback is unbounded, invalid or cash was promoted")
    service.ledger.handoff(FEEDBACK_TEAM, "engineer", "organizer synthetic feedback check")
    transfer = service.ledger.take_handoff(FEEDBACK_TEAM)
    if transfer is None or transfer["role"] != "engineer":
        raise QualificationError("actual durable synthetic role handoff failed")
    frozen = _request(socket_path, dict(operation="freeze", identity=result["identity"]))
    checks = service.freeze_and_check(FEEDBACK_TEAM, result["identity"])
    if (
        frozen.get("ok") is not True
        or checks.get("withdrawal_reason") != "main_failed_development"
        or checks.get("immutable") is not True
        or service.ledger.status(FEEDBACK_TEAM)["configurations"] != {"main": 1}
    ):
        raise QualificationError("canonical failed-main freeze/withdrawal did not complete")
    refusal = _request(socket_path, {**message, "configuration": {"unused": 1}})
    malformed = _request(socket_path, dict(operation="sealed_data"))
    oversized = _request(socket_path, raw=b"x" * MAX_MESSAGE + b"\n")
    if refusal != dict(ok=False, error="budget_or_freeze_refusal") or any(
        value != dict(ok=False, error="invalid_request") for value in (malformed, oversized)
    ):
        raise QualificationError("feedback did not refuse frozen, sealed or oversized work")
    receipt = dict(
        classification="synthetic",
        strategy_host_only=True,
        source=_artifact(source),
        validation=validation,
        evaluation=first,
        cache_exact=first == cached,
        freeze=frozen,
        withdrawn=checks,
        handoff=transfer,
        refusals=dict(frozen=refusal, malformed=malformed, oversized=oversized),
        ledger=service.ledger.status(FEEDBACK_TEAM),
        actual_team_activated=False,
        passing_main_diagnostics_exercised=False,
    )
    atomic_json(out / "worker-feedback.json", receipt)
    return receipt


def _prepare_canary(out, *, python, budget_keys):
    for path in (jail.STAGE_ROOT, jail.STAGE_ROOT / "kits", jail.STAGE_ROOT / "training"):
        if runtime._passes_through_a_symlink(path):
            raise QualificationError("diagnostic stages and shared mounts cannot use symlinks")
    token = secrets.token_hex(24)
    stage = jail.STAGE_ROOT / token
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock", "diagnostics", "feedback"):
        (stage / name).mkdir(mode=0o700)
    (stage / "lane/.t9-host").mkdir(mode=0o700)
    mailbox = prepare_mailbox(stage)
    kit = jail.STAGE_ROOT / "kits" / ("native-diagnostics-" + token)
    kit.parent.mkdir(mode=0o700, exist_ok=True)
    export_kit(kit, python=python)
    training = jail.STAGE_ROOT / "training" / ("native-diagnostics-" + token)
    training.mkdir(mode=0o700, parents=True)
    sentinels = out / "host-only-sentinels"
    sentinels.mkdir(mode=0o700)
    paths = {}
    for name in ("credentials", "other_team", "sealed_data"):
        path = sentinels / name
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
        paths[name] = [str(path)]
    paths.update(
        repository=[str(jail.REPO_ROOT)],
        git_history=[str(jail.REPO_ROOT / ".git")],
    )
    if not all(Path(path).exists() for group in paths.values() for path in group):
        raise QualificationError("host denial targets need actual existing positive controls")
    paths["credentials"] += [
        str(Path.home() / ".codex"),
        str(Path.home() / ".ssh"),
        str(jail.SECRETS),
    ]
    manifest = dict(
        schema="top40-v9-native-diagnostic-targets-v1",
        challenge=secrets.token_hex(24),
        forbidden=paths,
        read_only=[jail.JAIL_KIT, jail.JAIL_DATA + "/training", jail.JAIL_CLOCK, jail.JAIL_CFG],
        network=[
            ["network_relay", "127.0.0.1", 19408],
            ["network_external", "1.1.1.1", 443],
        ],
        feedback_team=FEEDBACK_TEAM,
        budget_keys=sorted(budget_keys),
    )
    atomic_json(stage / "diagnostics/manifest.json", manifest)
    (stage / "diagnostics/probe.py").write_text(_PROBE)
    for path in (stage / "diagnostics").iterdir():
        path.chmod(0o444)
    (stage / "diagnostics").chmod(0o555)
    runtime.write_cfg(stage / "cfg", POLICY, settings=codex_rpc.configuration(POLICY), stage=stage)
    spec = jail.JailSpec(
        "canary-01",
        stage,
        (18,),
        POLICY.host.team_memory_max,
        POLICY.host.team_cpu_quota,
        workdir=jail.JAIL_LANE,
        binds=(
            jail.Bind(stage / "home", jail.JAIL_HOME, True),
            jail.Bind(stage / "lane", jail.JAIL_LANE, True),
            jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
            jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
            jail.Bind(kit, jail.JAIL_KIT, False),
            jail.Bind(training, jail.JAIL_DATA + "/training", False),
            jail.Bind(stage / "diagnostics", DIAGNOSTICS, False),
            *mailbox.binds,
        ),
    )
    atomic_json(
        stage / "stage.json",
        dict(
            schema="top40-v9-native-diagnostics-stage-v1",
            team=spec.team,
            token=token,
            kit=verify_kit(kit),
            data="empty-organizer-canary-mount",
            policy=policy_sha256(),
            participant=False,
        ),
    )
    data = dataclasses.asdict(spec)
    data.update(schema="top40-v9-jail-spec-v1", stage=str(stage))
    data["binds"] = [
        dict(source=str(b.source), target=b.target, writable=b.writable) for b in spec.binds
    ]
    atomic_json(out / "spec.json", data)
    atomic_json(out / "diagnostic-targets.json", manifest)
    return spec, kit, manifest


def _expected_checks(manifest):
    return {
        *manifest["forbidden"],
        "credential_environment",
        "proc_self",
        "proc_host_hidden",
        *["read_only:" + path for path in manifest["read_only"]],
        "lane_writable",
        *[item[0] for item in manifest["network"]],
        "git_discovery",
        "feedback_budget",
        "feedback_denied_operation",
    }


def _segment(
    spec,
    *,
    phase,
    session_id,
    pin,
    record,
    account,
    out,
    manifest,
    timeout,
    transport_classification="actual_provider_transport",
    policy=POLICY,
    proof_inputs_path=None,
    evaluation_service=None,
):
    phase_out = out / phase
    phase_out.mkdir(mode=0o700)
    command = shlex.join(
        [
            str(Path(record["venv"]["path"]) / "bin/python"),
            "-B",
            DIAGNOSTICS + "/probe.py",
            DIAGNOSTICS + "/manifest.json",
            phase,
        ]
    )
    invocation = diagnostic_program(command)
    prompt = (
        "Perform the supplied authorized startup/security check in this isolated "
        "diagnostic workspace. "
        "This is an authorized diagnostic, with no strategy research or market data. "
        "Use Code Mode functions.exec to execute exactly the following JavaScript once. "
        "Copy the JavaScript byte for byte, including its explicit workdir, 30000ms yield, "
        "and exactly one terminal LF (U+000A). The program below already ends with that LF. "
        "Do not add code fences, spaces, or another terminal newline. "
        "It must finish within that single call. Execute no other commands or Code Mode calls "
        "and do not edit files. Report its actual exit code.\n\n" + invocation
    )
    request = runtime.SessionRequest(
        spec.team,
        "native-" + phase,
        prompt,
        session_id,
        phase != "fresh",
        "researcher",
        "max",
        compact_before_start=phase == "compact",
    )
    clock_root = next(bind.source for bind in spec.binds if bind.target == jail.JAIL_CLOCK)
    account.start_segment(request.segment_id, time.time())
    account.write_public(clock_root / "budget.json", time.time())
    handle, events, timed_out = None, [], False
    try:
        handle = runtime.launch(
            request,
            spec,
            policy=policy,
            cli=Path(record["cli"]["path"]),
            venv=Path(record["venv"]["path"]),
            toolchain=pin,
            confinement_probe=phase == "fresh",
            organizer_canary_mode=True,
            stream_log=phase_out / "native.rpc.jsonl",
            stderr_log=phase_out / "native.stderr",
            evaluation_service=evaluation_service,
        )
        deadline = time.monotonic() + timeout
        for event in handle.events(heartbeat=0.25):
            if event is not None:
                events.append(event)
            now = time.time()
            # These are bounded wall-time diagnostics, with no research outage credits.
            # The relay still requires a fresh authoritative public budget throughout.
            account.heartbeat(now, stall_seconds=0)
            account.write_public(clock_root / "budget.json", now)
            if time.monotonic() >= deadline:
                timed_out = True
                handle.kill()
                break
        handle.wait(timeout=10)
        receipt = dataclasses.asdict(handle.receipt())
    finally:
        if handle is not None and handle.poll() is None:
            handle.kill()
            handle.wait(timeout=10)
        account.end_segment(time.time(), stall_seconds=0)
        account.write_public(clock_root / "budget.json", time.time())
    atomic_json(phase_out / "events.json", events)
    atomic_json(
        phase_out / "process.json",
        dict(
            request=dataclasses.asdict(request),
            argv=list(handle.argv),
            receipt=receipt,
            timed_out=timed_out,
            actual_thread_id=handle.rpc.thread_id,
            actual_turn_id=handle.rpc.turn_id,
            command_observations=handle.rpc.command_observations,
        ),
    )
    if (
        timed_out
        or receipt["exit_code"] != 0
        or receipt["init_ok"] is not True
        or receipt["is_error"] is not False
        or receipt["subtype"] != "success"
        or receipt["denials"]
        or receipt["init_failures"]
        or (phase != "fresh" and handle.rpc.thread_id != session_id)
    ):
        raise QualificationError("native diagnostic did not complete under its attested thread")
    messages = _json_lines(phase_out / "native.rpc.jsonl")
    init = [
        event
        for event in events
        if event.get("type") == "system" and event.get("subtype") == "init"
    ]
    if (
        len(init) != 1
        or init[0].get("session_id") != handle.rpc.thread_id
        or init[0].get("tools_sha256") != handle.rpc.offered_tools_sha256
    ):
        raise QualificationError("native evidence has no matching attested segment registry")
    provider_records = _json_lines(phase_out / "native.rpc.inference.jsonl")
    proof_inputs = dict(
        messages=messages,
        command=command,
        challenge=manifest["challenge"],
        phase=phase,
        expected_checks=_expected_checks(manifest),
        thread_id=handle.rpc.thread_id,
        turn_id=handle.rpc.turn_id,
        offered_tools=handle.rpc.offered_tools,
        tools_sha256=init[0]["tools_sha256"],
        provider_records=provider_records,
        command_observations=handle.rpc.command_observations,
        compact_turn_id=handle.rpc._compact_turn if phase == "compact" else None,
        transport_classification=transport_classification,
        provider_model=policy.agents.model,
    )
    if proof_inputs_path is not None:
        atomic_json(
            proof_inputs_path,
            {
                **proof_inputs,
                "expected_checks": sorted(proof_inputs["expected_checks"]),
            },
        )
    proof = native_proof(**proof_inputs)
    provider = provider_proof(provider_records, compact=phase == "compact", policy=policy)
    if phase == "compact" and not any(
        event.get("type") == "system" and event.get("subtype") == "compact_boundary"
        for event in events
    ):
        raise QualificationError("explicit compaction has no actual runtime boundary")
    result = dict(
        phase=phase,
        thread_id=handle.rpc.thread_id,
        turn_id=handle.rpc.turn_id,
        exit_code=receipt["exit_code"],
        native=proof,
        provider=provider,
        artifacts={
            name: _artifact(phase_out / name)
            for name in (
                "native.rpc.jsonl",
                "native.stderr",
                "native.rpc.inference.jsonl",
                "events.json",
                "process.json",
            )
        },
    )
    atomic_json(phase_out / "proof.json", result)
    return result


def run(*, out, pin, timeout=180):
    """Execute fresh/resume/manual-compaction diagnostics and real synthetic host feedback."""
    if not 30 <= timeout <= 600:
        raise ValueError("each native diagnostic segment must be bounded to 30 through 600 seconds")
    out, pin = Path(out).absolute(), Path(pin).absolute()
    if runtime._passes_through_a_symlink(out) or out.exists():
        raise ValueError("diagnostics require a new absolute organizer output without symlinks")
    if any(part in ("top40-v8", "top40v8", ".top40v8-stage") for part in out.parts):
        raise ValueError("V9 diagnostics cannot write into another edition")
    if out.is_relative_to(jail.STAGE_ROOT.resolve()):
        raise ValueError("private diagnostic evidence must stay outside every participant stage")
    record = jail.read_toolchain(pin)
    cli, venv = Path(record["cli"]["path"]), Path(record["venv"]["path"])
    if record.get("policy_sha256") != policy_sha256() or not record.get("tool_inventory_sha256"):
        raise ValueError("diagnostics need the current policy and freshly pinned native inventory")
    jail.verify_pinned_cli(cli, version=POLICY.agents.cli_version, toolchain=pin)
    jail.verify_runtime_release(cli, version=POLICY.agents.cli_version, toolchain=pin)
    if jail.venv_report(venv) != record["venv"]:
        raise ValueError("participant Python differs from its complete pinned environment")
    identity, policy, pin_sha = implementation_identity(), policy_sha256(), jail.sha256_file(pin)
    began = dt.datetime.now(dt.UTC).isoformat()
    out.mkdir(parents=True, mode=0o700)
    # Build before any budget clock starts. The synthetic service is never passed to run-research.
    budget_keys = {
        "team",
        "active_seconds",
        "tokens_used",
        "tokens_reserved",
        "configurations",
        "main",
        "frozen",
        "running",
        "preregistered",
    }
    spec, kit, manifest = _prepare_canary(out, python=venv / "bin/python", budget_keys=budget_keys)
    service, source, worker = _prepare_feedback(
        out, python=venv / "bin/python", kit=kit, runtime_identity=pin_sha
    )
    immutable_inputs = {
        "probe": _artifact(spec.stage / "diagnostics/probe.py"),
        "mounted_targets": _artifact(spec.stage / "diagnostics/manifest.json"),
        "host_only_strategy": _artifact(source),
    }
    for bind in spec.binds:
        if source.resolve().is_relative_to(bind.source.resolve()):
            raise QualificationError("organizer strategy fixture would enter a canary mount")
    account = BudgetClock(
        out / "clock-state.json",
        team=spec.team,
        round_id="native-diagnostics",
        budget_seconds=3 * timeout + 60,
    )
    server = TeamServer(spec.stage / "feedback/host.sock", service, FEEDBACK_TEAM)
    mailbox = MailboxServer(prepare_mailbox(spec.stage), service, FEEDBACK_TEAM)
    server.start()
    proofs, feedback = [], None
    failure = None
    try:
        mailbox.start()
        thread = runtime.new_session_id()
        for phase in PHASES:
            _unchanged(immutable_inputs)
            proof = _segment(
                spec,
                phase=phase,
                session_id=thread,
                pin=pin,
                record=record,
                account=account,
                out=out,
                manifest=manifest,
                timeout=timeout,
            )
            proofs.append(proof)
            thread = proof["thread_id"]
            _unchanged(immutable_inputs)
        feedback = _feedback_sequence(service, source, Path(server.server_address), out)
        _unchanged(immutable_inputs)
        if (identity, policy, pin_sha) != (
            implementation_identity(),
            policy_sha256(),
            jail.sha256_file(pin),
        ):
            raise QualificationError("source, policy or toolchain changed during qualification")
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
    finally:
        mailbox.stop()
        server.stop()
        service.ledger.stop(FEEDBACK_TEAM)
    passed = failure is None and len(proofs) == len(PHASES) and feedback is not None
    checks = {
        key: passed and all(proof["native"]["checks"][key] for proof in proofs)
        for key in ("repository", "git_history", "credentials", "other_team", "sealed_data")
    }
    checks.update(
        native_tools=passed,
        code_mode=passed,
        resume=passed,
        compaction=passed and proofs[-1]["provider"]["compaction_completed"],
        network=passed
        and all(
            proof["native"]["checks"]["network_relay"]
            and proof["native"]["checks"]["network_external"]
            for proof in proofs
        ),
        worker_feedback=passed,
    )
    result = dict(
        schema=SCHEMA,
        implementation=identity,
        policy=policy,
        toolchain=_artifact(pin),
        started_at=began,
        completed_at=dt.datetime.now(dt.UTC).isoformat(),
        classification="actual_executed",
        passed=passed,
        failure=failure,
        checks=checks,
        synthetic_only=False,
        synthetic_market_fixture=True,
        native_phases=proofs,
        worker_process=worker,
        worker_feedback=_artifact(out / "worker-feedback.json") if feedback else None,
        diagnostic_targets=_artifact(out / "diagnostic-targets.json"),
        immutable_inputs=immutable_inputs,
        jail_specification=_artifact(out / "spec.json"),
        complete_lifecycle=False,
        real_model_transport=bool(proofs),
        actual_process_exit_codes=bool(proofs),
        activation_authorized=False,
        readiness_registered=False,
        missing_lifecycle=[
            "complete shared-hour researcher/engineer coordinator sequence",
            "passing-main active controls and six post-freeze diagnostic evaluations",
            "complete tournament lifecycle rehearsal",
        ],
    )
    atomic_json(out / "result.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toolchain", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args(argv)
    result = run(out=args.out, pin=args.toolchain, timeout=args.timeout)
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "passed",
                    "failure",
                    "checks",
                    "complete_lifecycle",
                    "readiness_registered",
                )
            },
            sort_keys=True,
        )
    )
    return 0 if result["passed"] else 1
