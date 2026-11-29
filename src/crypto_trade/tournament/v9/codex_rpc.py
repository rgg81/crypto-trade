"""Pinned Codex app-server RPC to the organizer's canonical session events.

Only this host-side adapter creates a ready event, after checking actual initialize,
config/read, skills/list, plugin/installed, mcpServerStatus/list and thread responses.
The app-server stdin remains under organizer control; no model text is an RPC message.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .base_instructions import BASE_INSTRUCTIONS, COMPACTION_PROMPT


class ProtocolError(RuntimeError):
    """The pinned runtime did not provide the required positive evidence."""


RPC_SCOPE_WAIT_SECONDS = 5.0
# Pinned 0.163 ConfigReadResponse supports this full-context resource-management setting.
# Admission still uses the unchanged conservative byte bound and the shared token ceiling.
AUTO_COMPACT_TOKEN_LIMIT = 12288
AUTO_COMPACT_SCOPE = "total"


def empty_terminal_poll(params, origin):
    """Only immutable metadata for an empty poll of an already authenticated native process."""
    keys = {"threadId", "turnId", "itemId", "processId", "stdin"}
    return (
        isinstance(params, Mapping)
        and set(params) == keys
        and all(type(value) is str for value in params.values())
        and isinstance(origin, Mapping)
        and origin.get("type") == "commandExecution"
        and type(origin.get("process_id")) is str
        and bool(origin["process_id"])
        and params["stdin"] == ""
        and params["threadId"] == origin.get("thread_id")
        and params["turnId"] == origin.get("turn_id")
        and params["itemId"] == origin.get("item_id")
        and params["processId"] == origin["process_id"]
    )


def resolve_tool(offered: list, item: Mapping) -> str:
    """Resolve a call only against its actual offered namespace and capability type."""
    registry = []

    def collect(values, prefix=""):
        if not isinstance(values, list):
            raise ProtocolError("offered tool registry is not a list")
        for tool in values:
            if not isinstance(tool, Mapping) or not isinstance(tool.get("name"), str):
                raise ProtocolError("malformed offered tool registry")
            if tool.get("type") == "namespace":
                collect(tool.get("tools"), prefix + tool["name"] + ".")
            else:
                registry.append((prefix + tool["name"], tool["name"], tool.get("type")))

    collect(offered)
    name, namespace = item.get("name"), item.get("namespace")
    if (
        not isinstance(name, str)
        or not name
        or (namespace is not None and (not isinstance(namespace, str) or not namespace))
    ):
        raise ProtocolError("raw tool identity is missing or malformed")
    matches = [
        (qualified, tool_type)
        for qualified, leaf, tool_type in registry
        if (
            qualified == f"{namespace}.{name}"
            if namespace is not None
            else name in (qualified, leaf)
        )
    ]
    expected = {"custom_tool_call": "custom", "function_call": "function"}.get(item.get("type"))
    if expected is None or len(matches) != 1 or matches[0][1] != expected:
        raise ProtocolError("raw call is outside its actual offered inventory")
    return matches[0][0]


DISABLED_FEATURES = (
    "apps",
    "plugins",
    "memories",
    "remote_plugin",
    "tool_suggest",
    "remote_control",
    "auth_elicitation",
    "api_key_model_discovery",
    "goals",
    "multi_agent",
    "multi_agent_v2",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "image_generation",
    "in_app_browser",
    "in_app_local_automation",
    "hooks",
    "skill_search",
    "skill_mcp_dependency_install",
    "sleep_tool",
    "workspace_dependencies",
    "view_image",
)


def configuration(policy, *, role: str = "researcher", stage_root=None) -> dict[str, Any]:
    """The complete security-sensitive config layer passed to the pinned runtime."""
    from pathlib import Path

    from crypto_trade.tournament.v9 import jail

    namespace = {
        "top40-v10": "t10",
        "top40-v11": "t11",
        "top40-v12": "t12",
        "top40-v13": "t13",
        "top40-v14": "t14",
        "top40-v16": "t16",
        "top40-v27": "t27",
        "top40-v36": "t36",
    }.get(policy.edition, "t9")
    # The participant-visible variable prefix follows the edition's junction namespace, so a
    # V14 team sees T14_HOST_MAILBOX while the kit client reads exactly that name. A hardcoded
    # T9_ prefix left V14 teams without any mailbox address, and they could not call the host.
    LOWER = namespace
    PREFIX = namespace.upper()
    root = (
        Path(stage_root)
        if stage_root is not None
        else (
            Path.home() / f".top40v{namespace[1:]}-stage" if namespace != "t9" else jail.STAGE_ROOT
        )
    )
    python = str(root / "venv" / "bin" / "python")
    result = {
        "model": policy.agents.model,
        "model_reasoning_effort": getattr(policy.agents, f"{role}_effort"),
        # V10 has time-only admission; leave room to implement after the fixed role/tool prefix.
        "model_auto_compact_token_limit": 65536 if namespace != "t9" else AUTO_COMPACT_TOKEN_LIMIT,
        "model_auto_compact_token_limit_scope": AUTO_COMPACT_SCOPE,
        "tool_output_token_limit": 1500,
        "compact_prompt": COMPACTION_PROMPT,
        "model_provider": "t9-relay",
        "approval_policy": "never",
        "sandbox_mode": "read-only" if role == "organizer" else "workspace-write",
        "sandbox_workspace_write": {
            "network_access": False,
            "writable_roots": ["/work/lane"],
            "exclude_tmpdir_env_var": True,
            "exclude_slash_tmp": True,
        },
        "web_search": "disabled",
        "agents": {"enabled": False},
        "skills": {"bundled": {"enabled": False}, "include_instructions": False},
        "features": {name: False for name in DISABLED_FEATURES},
        "mcp_servers": {},
        "plugins": {},
        "marketplaces": {},
        "project_doc_max_bytes": 0,
        "project_doc_fallback_filenames": [],
        "check_for_update_on_startup": False,
        "allow_login_shell": False,
        "shell_environment_policy": {
            "inherit": "none",
            "set": {
                "PATH": f"{root}/venv/bin:/work/kit/bin:/usr/bin:/bin",
                "PYTHONPATH": "/work/kit",
                f"{PREFIX}_HOST_SOCKET": f"/work/lane/.{LOWER}-host/host.sock",
                f"{PREFIX}_HOST_MAILBOX": f"/work/lane/.{LOWER}-host",
                f"{PREFIX}_TRAINING_DATA": "/work/data/training",
                f"{PREFIX}_PYTHON": python,
                f"{PREFIX}_KIT": "/work/kit",
                f"{PREFIX}_DATA": "/work/data",
                f"{PREFIX}_LANE": "/work/lane",
                f"{PREFIX}_CLOCK": "/clock",
                "TZ": "UTC",
                "LANG": "C.UTF-8",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
                "VECLIB_MAXIMUM_THREADS": "1",
                "RAYON_NUM_THREADS": "1",
            },
        },
        "model_providers": {
            "t9-relay": {
                "name": "V9 scoped inference relay",
                "base_url": "http://127.0.0.1:19408/v1",
                "wire_api": "responses",
                "env_key": "T9_RELAY_CAPABILITY",
                "requires_openai_auth": False,
                "supports_websockets": False,
            }
        },
    }
    if namespace != "t9":
        env = result["shell_environment_policy"]["set"]
        for name in list(env):
            if name.startswith("T9_"):
                env[namespace.upper() + "_" + name[3:]] = env.pop(name).replace(
                    ".t9-host", f".{namespace}-host"
                )
    return result


def configuration_problems(actual: Mapping, expected: Mapping) -> list[str]:
    """Compare required leaves; absence is a mismatch, even for a false/empty leaf."""
    failures: list[str] = []

    def walk(got, want, prefix):
        if isinstance(want, Mapping):
            if not isinstance(got, Mapping):
                failures.append(f"{prefix}: missing or not an object")
                return
            if not want and got:
                failures.append(f"{prefix}: must be empty")
            for key, value in want.items():
                if key not in got:
                    failures.append(f"{prefix}{key}: missing")
                else:
                    walk(got[key], value, f"{prefix}{key}.")
        elif got != want or (isinstance(want, bool) and type(got) is not bool):
            failures.append(f"{prefix.rstrip('.')}: expected {want!r}")

    # Environment and provider records are verified as well as the visible model setting.
    walk(actual, expected, "")
    return failures


class RpcSession:
    """One fresh or resumed Codex turn, with bounded, fail-closed protocol handling."""

    def __init__(
        self,
        request,
        policy,
        *,
        send: Callable[[dict], None],
        close: Callable[[], None],
        instructions: str,
        tools: tuple[str, ...],
        expected_tools_sha: str | None = None,
        stage_root=None,
    ):
        self.request, self.policy = request, policy
        self.send, self.close = send, close
        self.instructions, self.tools = instructions, tools
        # The runtime pin is an execution identity, separate from the canonical policy.
        # A freshly qualified toolchain must not require rewriting that policy to launch.
        self.expected_tools_sha = (
            policy.agents.tool_inventory_sha256
            if expected_tools_sha is None
            else expected_tools_sha
        )
        self.expected = configuration(
            policy,
            role=request.role,
            **(dict(stage_root=stage_root) if stage_root is not None else {}),
        )
        self._lock = threading.RLock()
        self._scope_ready = threading.Condition(self._lock)
        self._next_id = 1
        self._pending: dict[int, str] = {}
        self._checks: set[str] = set()
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.version: str | None = None
        self.ready = False
        self.finished = False
        self.final_text = ""
        self.usage: dict[str, int] = {}
        self._init_event: dict | None = None
        self.tools_attested = False
        self._offered_tools: list = []
        self._raw_tools_sha: str | None = None
        self.offered_tools_sha256: str | None = None
        self.provider_attested = False
        self.steer_acknowledged = False
        self.interrupt_acknowledged = False
        self._progress = False
        self._compacting = False
        self._compact_turn: str | None = None
        self._automatic_compaction = False
        self._automatic_compaction_item: str | None = None
        self._deferred_events: list[dict] = []
        self._command_observations: list[dict] = []
        self._maintenance: dict | None = None
        self.maintenance_observer = None
        self.maintenance_resources = None
        self._active_native_commands: dict[str, dict] = {}
        self._carried_native_commands: dict[str, dict] = {}

    @property
    def offered_tools(self) -> list:
        """An independent copy of the exact host-attested executable registry."""
        with self._lock:
            return copy.deepcopy(self._offered_tools)

    @property
    def command_observations(self) -> list:
        with self._lock:
            return copy.deepcopy(self._command_observations)

    def attest_tools(
        self, runtime_tools: list, offered: list, digest: str, compaction=False
    ) -> list[dict]:
        """Called by the host gateway after checking the actual inference request."""
        with self._lock:
            if compaction:
                if not (self._compacting or self._automatic_compaction) or runtime_tools or offered:
                    raise ProtocolError("no-tool compaction has no matching runtime authority")
                return []
            actual = hashlib.sha256(
                json.dumps(runtime_tools, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if (
                not self.expected_tools_sha
                or actual != self.expected_tools_sha
                or self._init_event is None
            ):
                raise ProtocolError("the observed runtime inventory was not qualified")
            if self._raw_tools_sha is not None and actual != self._raw_tools_sha:
                raise ProtocolError("raw and provider-bound runtime inventories differ")
            offered_digest = hashlib.sha256(
                json.dumps(offered, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest()
            if offered_digest != digest:
                raise ProtocolError("the offered inventory digest differs from its actual registry")
            names = []
            for item in offered:
                if item.get("type") == "namespace":
                    if item.get("name") != "functions":
                        raise ProtocolError("unexpected offered tool namespace")
                    for tool in item["tools"]:
                        names.append(tool["name"])
                        if tool["name"] == "exec":
                            names.extend(
                                re.findall(
                                    r"declare const tools: \{ (\w+)\(", tool.get("description", "")
                                )
                            )
                elif item.get("type") == "function":
                    names.append(item.get("name"))
                else:
                    raise ProtocolError("unexpected offered tool namespace")
            if not set(self.tools).issubset(names):
                raise ProtocolError("the actual registry lacks required native tools")
            if self.tools_attested:
                if self.offered_tools_sha256 != digest or self._offered_tools != offered:
                    raise ProtocolError("the attested offered registry changed within the segment")
                return []
            self.tools_attested = True
            self._offered_tools = copy.deepcopy(offered)
            self.offered_tools_sha256 = digest
            self._init_event["tools"] = sorted(set(names))
            self._init_event["tools_sha256"] = digest
            events = [self._init_event, *self._deferred_events]
            self._deferred_events.clear()
            return events

    def attest_provider(self, model: str, usage: Mapping, compaction=False) -> list[dict]:
        with self._lock:
            if compaction:
                if (
                    not (self._compacting or self._automatic_compaction)
                ):
                    raise ProtocolError("compaction provider identity or authority differs")
                # Compare by model family: provider may return names with prefixes/version infixes
                expected_stripped = self.policy.agents.model.removeprefix("private/").removeprefix("nvidia/")
                returned_stripped = model.removeprefix("private/").removeprefix("nvidia/")
                expected_family = "-".join(expected_stripped.split("-")[:3])
                returned_family = "-".join(returned_stripped.split("-")[:3])
                if expected_family != returned_family:
                    raise ProtocolError("compaction provider identity or authority differs")
                if self._maintenance is not None and self._maintenance["phase"] == "compacting":
                    self._maintenance["compaction_attested"] = True
                return self.progress()
            if not self.tools_attested:
                raise ProtocolError("provider identity has no matching observed inventory")
            # Compare by model family: provider may return names with prefixes/version infixes
            expected_stripped = self.policy.agents.model.removeprefix("private/").removeprefix("nvidia/")
            returned_stripped = model.removeprefix("private/").removeprefix("nvidia/")
            expected_family = "-".join(expected_stripped.split("-")[:3])
            returned_family = "-".join(returned_stripped.split("-")[:3])
            if expected_family != returned_family:
                raise ProtocolError("provider identity has no matching observed inventory")
            self.provider_attested = True
            events = [{"type": "assistant", "message": {"model": model, "content": []}}]
            if self._maintenance is not None and self._maintenance["phase"] == "continuing":
                events.extend(self._maintenance_event("completed"))
            return events

    def authorize_compaction(self, body: Mapping) -> bool:
        with self._scope_ready:
            if not self.ready or self.finished:
                return False
            metadata = body.get("client_metadata", {})
            try:
                details = json.loads(metadata.get("x-codex-turn-metadata", ""))
            except (ValueError, TypeError):
                return False
            if (
                metadata.get("thread_id") != self.thread_id
                or details.get("request_kind") != "compaction"
                or details.get("thread_id") != self.thread_id
            ):
                return False
            incoming = metadata.get("turn_id")
            if not isinstance(incoming, str) or details.get("turn_id") != incoming:
                return False
            if self._compacting and self._compact_turn is None:
                self._compact_turn = incoming
            if self._compacting:
                return incoming == self._compact_turn
            # The provider HTTP worker can run before the stdout reader consumes the native
            # automatic-compaction item. Metadata never supplies that missing authority.
            deadline = time.monotonic() + RPC_SCOPE_WAIT_SECONDS
            while not self.finished and not self._automatic_compaction:
                if self.turn_id is None:
                    if "turn/start" not in self._pending.values():
                        return False
                elif incoming != self.turn_id:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._scope_ready.wait(remaining)
            return not self.finished and self._automatic_compaction and incoming == self.turn_id

    def compaction_kind(self) -> str | None:
        """Only authenticated native state distinguishes automatic from explicit compaction."""
        with self._lock:
            if self.finished:
                return None
            return (
                "explicit"
                if self._compacting
                else "automatic"
                if self._automatic_compaction
                else None
            )

    def compaction_item(self) -> str | None:
        with self._lock:
            return self._automatic_compaction_item if self._automatic_compaction else None

    def request_scope(self, body: Mapping, compaction: bool) -> dict:
        """Bind the real CLI's provider request metadata to this actual RPC turn."""
        with self._scope_ready:
            metadata = body.get("client_metadata")
            if self.finished or not self.ready or not isinstance(metadata, Mapping):
                raise ProtocolError("provider request lacks ready RPC scope metadata")
            if metadata.get("thread_id") != self.thread_id:
                raise ProtocolError("provider request belongs to another or missing RPC thread")
            if compaction:
                if not self.authorize_compaction(body):
                    raise ProtocolError("provider compaction lacks its exact RPC turn")
                expected = self._compact_turn if self._compacting else self.turn_id
            else:
                if self.turn_id is None:
                    if "turn/start" not in self._pending.values():
                        raise ProtocolError("provider request has no outstanding authorized turn")
                    self._scope_ready.wait_for(
                        lambda: (
                            self.turn_id is not None
                            or self.finished
                            or "turn/start" not in self._pending.values()
                        ),
                        timeout=RPC_SCOPE_WAIT_SECONDS,
                    )
                expected = self.turn_id
                if self.finished or self._compacting or self._automatic_compaction:
                    raise ProtocolError(
                        "normal provider request occurred during no-tool compaction"
                    )
            if (
                not expected
                or metadata.get("thread_id") != self.thread_id
                or metadata.get("turn_id") != expected
            ):
                raise ProtocolError("provider request belongs to another or missing RPC turn")
            encoded = metadata.get("x-codex-turn-metadata")
            if encoded is not None:
                try:
                    details = json.loads(encoded)
                except (ValueError, TypeError) as error:
                    raise ProtocolError("provider turn metadata is malformed") from error
                if (
                    not isinstance(details, Mapping)
                    or details.get("thread_id") != self.thread_id
                    or details.get("turn_id") != expected
                    or (details.get("request_kind") == "compaction") != compaction
                ):
                    raise ProtocolError("provider turn metadata conflicts with RPC authority")
            return {"thread_id": self.thread_id, "turn_id": expected, "compaction": compaction}

    def progress(self) -> list[dict]:
        with self._lock:
            if self._progress or not self.tools_attested:
                return []
            self._progress = True
            return [{"type": "system", "subtype": "inference_progress"}]

    def context_pressure(self, record: Mapping) -> list[dict]:
        """Arm only the authenticated host admission callback, never participant text."""
        with self._lock:
            scope = record.get("scope")
            reason = record.get("reason")
            bound, remaining, maximum = (
                record.get(k)
                for k in ("input_bound", "remaining_tokens", "requested_maximum_output")
            )
            valid_pressure = (
                all(type(v) is int and v >= 0 for v in (bound, remaining, maximum))
                and 0 < maximum <= 65536
                and (
                    (reason == "input_bound_exceeds_remaining" and remaining <= bound)
                    or (
                        reason == "output_headroom_exceeds_remaining"
                        and bound < remaining < bound + maximum
                    )
                )
            )
            if (
                self.finished
                or not self.ready
                or self._compacting
                or self._automatic_compaction
                or self._maintenance is not None
                or record.get("event") != "context_pressure"
                or not valid_pressure
                or record.get("team") != self.request.team
                or record.get("role") != self.request.role
                or not isinstance(scope, Mapping)
                or dict(scope)
                != dict(thread_id=self.thread_id, turn_id=self.turn_id, compaction=False)
                or not self.turn_id
                or type(record.get("deadline")) not in (int, float)
                or not math.isfinite(record["deadline"])
                or record["deadline"] <= time.time()
                or not re.fullmatch(r"[0-9a-f]{32}", str(record.get("id", "")))
            ):
                raise ProtocolError("context maintenance has no exact ordinary host authority")
            self._carried_native_commands = {
                key: dict(value)
                for key, value in self._active_native_commands.items()
                if value["thread_id"] == self.thread_id and value["turn_id"] == self.turn_id
            }
            self._maintenance = dict(
                pending_native_items=list(self._carried_native_commands.values()),
                original_deadline=record["deadline"],
                id=record["id"],
                scope=dict(scope),
                team=record["team"],
                role=record["role"],
                handoff_seq=record["handoff_seq"],
                reason=reason,
                input_bound=bound,
                remaining_tokens=remaining,
                requested_maximum_output=maximum,
                phase="await_error",
            )
            return [dict(type="system", subtype="context_pressure", request_id=record["id"])]

    def _maintenance_event(self, phase):
        self._maintenance["phase"] = phase
        record = dict(event="context_maintenance", **copy.deepcopy(self._maintenance))
        record["observed_monotonic_ns"] = time.monotonic_ns()
        if self.maintenance_observer is not None:
            self.maintenance_observer(record)
        return [
            dict(type="system", subtype="context_maintenance", phase=phase, request_id=record["id"])
        ]

    def admission_refused(self, scope: Mapping) -> list[dict]:
        """End a known host-local refusal before CLI retries can claim provider-stall credit."""
        return self._terminal_failure(
            scope, "inference_admission_refused", "Shared research inference admission refused"
        )

    def provider_failed(self, scope: Mapping) -> list[dict]:
        return self._terminal_failure(
            scope,
            "provider_terminal_failure",
            "Provider inference ended without a complete response; known usage was charged",
        )

    def role_closed(self, scope: Mapping) -> list[dict]:
        return self._terminal_failure(
            scope, "role_handoff", "Research actor handed off", is_error=False
        )

    def _terminal_failure(self, scope, subtype, result, *, is_error=True):
        with self._scope_ready:
            if self.finished:
                return []
            compaction = scope.get("compaction") if isinstance(scope, Mapping) else None
            expected = self._compact_turn if compaction and self._compacting else self.turn_id
            if (
                not self.ready
                or type(compaction) is not bool
                or scope.get("thread_id") != self.thread_id
                or not expected
                or scope.get("turn_id") != expected
                or compaction
                and not (self._compacting or self._automatic_compaction)
            ):
                raise ProtocolError("host admission refusal lacks the actual RPC request scope")
            self.finished = True
            self._scope_ready.notify_all()
            return [
                {
                    "type": "result",
                    "subtype": subtype,
                    "is_error": is_error,
                    "result": result,
                    "num_turns": 0,
                    "modelUsage": {self.policy.agents.model: self.usage}
                    if self.provider_attested
                    else {},
                    "usage": self.usage,
                    "cost_known": False,
                }
            ]

    def compact_boundary(self) -> list[dict]:
        event = {"type": "system", "subtype": "compact_boundary"}
        if not self.tools_attested:
            self._deferred_events.append(event)
            return []
        return [event]

    def rpc(self, method: str, params: dict) -> None:
        with self._lock:
            number = self._next_id
            self._next_id += 1
            self._pending[number] = method
            self.send({"id": number, "method": method, "params": params})

    def start(self) -> None:
        self.rpc(
            "initialize",
            {
                "clientInfo": {"name": "top40-v9", "version": "0.8.0"},
                "capabilities": {"experimentalApi": True},
            },
        )

    def steer(self, text: str) -> bool:
        if not self.ready or not self.turn_id or self.finished:
            return False
        self.rpc(
            "turn/steer",
            {
                "threadId": self.thread_id,
                "expectedTurnId": self.turn_id,
                "input": [{"type": "text", "text": text}],
            },
        )
        return True

    def interrupt(self) -> bool:
        if not self.turn_id or self.finished:
            return False
        self.rpc("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})
        return True

    def feed(self, message: Mapping) -> list[dict]:
        with self._lock:
            if self.finished and not (
                "id" in message
                and self._pending.get(message["id"]) in ("turn/interrupt", "turn/steer")
            ):
                return []
            try:
                return self._feed(message)
            except (ProtocolError, KeyError, TypeError, ValueError) as error:
                self.finished = True
                self.close()
                return [
                    {
                        "type": "result",
                        "subtype": "error_result",
                        "is_error": True,
                        "result": f"Codex protocol gate: {error}",
                        "num_turns": 0,
                    }
                ]
            finally:
                self._scope_ready.notify_all()

    def _feed(self, message: Mapping) -> list[dict]:
        if "id" in message and "method" in message:
            # No tool request can obtain an approval, user input, connector action or dynamic
            # capability from this unattended runner.
            self.send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32601,
                        "message": "This tournament runner grants no interactive capability",
                    },
                }
            )
            raise ProtocolError(f"unexpected server request {message['method']!r}")
        if "id" in message:
            method = self._pending.pop(message["id"], None)
            if method is None:
                raise ProtocolError("unsolicited RPC response")
            if "error" in message or not isinstance(message.get("result"), Mapping):
                raise ProtocolError(f"{method} failed or returned no object")
            return self._response(method, message["result"])
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(method, str) or not isinstance(params, Mapping):
            raise ProtocolError("malformed notification")
        if not self.ready:
            # Benign startup notifications carry no readiness evidence. No turn is started yet.
            if method.startswith(("item/", "turn/", "rawResponseItem/")):
                raise ProtocolError("model activity before the startup gates")
            return []
        thread_id = params.get("threadId")
        if thread_id is not None and thread_id != self.thread_id:
            raise ProtocolError("notification belongs to another thread")
        if method == "turn/started":
            incoming = params["turn"]["id"]
            if self._compacting:
                if self._compact_turn is not None and incoming != self._compact_turn:
                    raise ProtocolError("another compaction turn was started")
                self._compact_turn = incoming
            elif self.turn_id is not None and incoming != self.turn_id:
                raise ProtocolError("another turn was started without an organizer request")
            elif self.turn_id is None and "turn/start" not in self._pending.values():
                raise ProtocolError("turn started without an organizer request")
            else:
                self.turn_id = incoming
                if self._maintenance is not None and self._maintenance["phase"] == "continuing":
                    self._maintenance["continuation_turn_id"] = incoming
        elif method.startswith(("item/", "turn/", "rawResponseItem/")) or (
            self._maintenance is not None
            and params.get("turnId") == self._maintenance["scope"]["turn_id"]
            and self.turn_id != params.get("turnId")
        ):
            incoming = params.get("turnId")
            if method == "turn/completed":
                incoming = params.get("turn", {}).get("id")
            expected = self._compact_turn if self._compacting else self.turn_id
            if not expected or incoming != expected:
                item = params.get("item", {})
                item_id = (
                    params.get("itemId")
                    if method
                    in (
                        "item/commandExecution/outputDelta",
                        "item/commandExecution/terminalInteraction",
                    )
                    else item.get("id")
                )
                origin = self._carried_native_commands.get(item_id)
                if (
                    origin is not None
                    and params.get("threadId") == origin["thread_id"]
                    and incoming == origin["turn_id"]
                    and (
                        method == "item/commandExecution/outputDelta"
                        or (
                            method == "item/commandExecution/terminalInteraction"
                            and empty_terminal_poll(params, origin)
                        )
                        or (method == "item/completed" and item.get("type") == "commandExecution")
                    )
                ):
                    if method == "item/completed":
                        self._carried_native_commands.pop(item_id)
                        self._active_native_commands.pop(item_id, None)
                    return []
                raise ProtocolError("notification belongs to another or missing turn")
        if method == "error" and self._maintenance is not None:
            state = self._maintenance
            if state["phase"] == "await_error":
                if (
                    params.get("threadId") != state["scope"]["thread_id"]
                    or params.get("turnId") != state["scope"]["turn_id"]
                    or params.get("willRetry") is not False
                    or not isinstance(params.get("error"), Mapping)
                    or params["error"].get("codexErrorInfo") != "contextWindowExceeded"
                ):
                    raise ProtocolError("context maintenance received an unrelated native error")
                return self._maintenance_event("await_failed_turn")
        if method == "turn/completed" and self._maintenance is not None:
            state = self._maintenance
            if state["phase"] in ("await_error", "await_failed_turn"):
                turn = params["turn"]
                if (
                    state["phase"] != "await_failed_turn"
                    or turn.get("status") != "failed"
                    or not isinstance(turn.get("error"), Mapping)
                    or turn["error"].get("codexErrorInfo") != "contextWindowExceeded"
                ):
                    raise ProtocolError("context maintenance lacks its exact failed native turn")
                self.turn_id = None
                self._compacting = True
                self._compact_turn = None
                events = self._maintenance_event("compacting")
                self.rpc("thread/compact/start", {"threadId": self.thread_id})
                return events
        if method == "rawResponseItem/completed":
            if params.get("threadId") != self.thread_id:
                raise ProtocolError("raw notification is missing its actual thread")
            item = params.get("item")
            if not isinstance(item, Mapping):
                raise ProtocolError("raw notification has no response item")
            kind = item.get("type")
            if kind == "additional_tools":
                from .model_relay import (
                    RelayError,
                    request_inventory,
                    scoped_request,
                    validate_request,
                )

                body = dict(
                    model=self.policy.agents.model,
                    reasoning=dict(effort=self.request.effort),
                    store=False,
                    input=[item],
                )
                compacting = self._compacting or self._automatic_compaction
                try:
                    registry, _ = request_inventory(body)
                    scoped = scoped_request(
                        body,
                        expected_tools_sha=None if compacting else self.expected_tools_sha or None,
                    )
                    validate_request(
                        scoped,
                        model=self.policy.agents.model,
                        effort=self.request.effort,
                        allow_tools=not compacting and self.request.role != "organizer",
                    )
                except RelayError as error:
                    raise ProtocolError("unapproved raw runtime tool registry") from error
                if not compacting:
                    actual = hashlib.sha256(
                        json.dumps(registry, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()
                    if self._raw_tools_sha is not None and self._raw_tools_sha != actual:
                        raise ProtocolError("raw runtime tool registry changed")
                    self._raw_tools_sha = actual
                return []
            if kind in ("custom_tool_call", "function_call"):
                if self._compacting or self._automatic_compaction:
                    raise ProtocolError("executable raw call occurred during no-tool compaction")
                if not self.tools_attested or not self.provider_attested:
                    raise ProtocolError("raw call preceded actual provider attestation")
                name = resolve_tool(self._offered_tools, item)
                if (
                    name not in ("functions.exec", "functions.wait")
                    or "exec_command" not in self.tools
                ):
                    raise ProtocolError("unapproved raw Code Mode capability for this role")
                return [
                    {
                        "type": "assistant",
                        "message": {
                            "model": self.policy.agents.model,
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": name.split(".")[-1],
                                    "input": {"call_id": item.get("call_id")},
                                }
                            ],
                        },
                    }
                ]
            if kind in ("custom_tool_call_output", "function_call_output"):
                if self._compacting or self._automatic_compaction or not self.provider_attested:
                    raise ProtocolError("raw tool output has no matching provider turn")
            elif kind not in ("message", "reasoning", "compaction", "context_compaction"):
                raise ProtocolError(f"unapproved raw runtime item {kind}")
            return []
        if self._compacting:
            if method == "thread/compacted" or (
                method == "item/completed"
                and params.get("item", {}).get("type") == "contextCompaction"
            ):
                return self.compact_boundary()
            if method == "turn/completed":
                if params["turn"].get("status") != "completed":
                    raise ProtocolError("requested compaction failed")
                self._compacting = False
                if self._maintenance is not None:
                    if not self._maintenance.get("compaction_attested"):
                        raise ProtocolError("maintenance compaction lacks actual provider usage")
                    self._maintenance["compaction_turn_id"] = self._compact_turn
                    events = self._maintenance_event("continuing")
                    self.provider_attested = False
                    self._start_turn(maintenance=True)
                    return events
                self._start_turn()
            return []
        if method == "thread/tokenUsage/updated":
            self.usage = dict(params["tokenUsage"]["total"])
            if any(type(v) is not int or v < 0 for v in self.usage.values()):
                raise ProtocolError("invalid token usage")
        elif method in ("item/started", "item/completed"):
            item = params.get("item", {})
            kind = item.get("type")
            # Two observations prove one diagnostic command; a third permanently
            # disproves that bound. Production Code Mode loops cannot grow this list.
            if kind == "commandExecution":
                item_id = item.get("id")
                if isinstance(item_id, str) and item_id:
                    if method == "item/started":
                        self._active_native_commands[item_id] = dict(
                            item_id=item_id,
                            process_id=item.get("processId"),
                            thread_id=self.thread_id,
                            turn_id=self.turn_id,
                            type="commandExecution",
                        )
                    else:
                        self._active_native_commands.pop(item_id, None)
                        self._carried_native_commands.pop(item_id, None)
            if kind == "commandExecution" and len(self._command_observations) < 3:
                self._command_observations.append(
                    {
                        "method": method,
                        "thread_id": self.thread_id,
                        "turn_id": self.turn_id,
                        "item_id": item.get("id"),
                        "observed_monotonic_ns": time.monotonic_ns(),
                    }
                )
            if kind == "contextCompaction":
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    raise ProtocolError("automatic compaction is missing its native item identity")
                if method == "item/started" and self._automatic_compaction:
                    raise ProtocolError("automatic compaction items overlap")
                if method == "item/completed" and item_id != self._automatic_compaction_item:
                    raise ProtocolError("another automatic compaction item was completed")
                self._automatic_compaction_item = item_id if method == "item/started" else None
                self._automatic_compaction = method == "item/started"
                if method == "item/completed":
                    return self.compact_boundary()
            if kind not in (
                "userMessage",
                "agentMessage",
                "reasoning",
                "plan",
                "commandExecution",
                "fileChange",
                "contextCompaction",
                "functionCallOutput",
            ):
                raise ProtocolError(f"unapproved runtime item {kind}")
            if method == "item/started" and kind in ("commandExecution", "fileChange"):
                if not self.tools_attested or not self.provider_attested:
                    raise ProtocolError("tool execution preceded actual provider attestation")
                name = "exec_command" if kind == "commandExecution" else "apply_patch"
                if name not in self.tools:
                    raise ProtocolError(f"tool {name} is not allowed for this role")
                return [
                    {
                        "type": "assistant",
                        "message": {
                            "model": self.policy.agents.model,
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": name,
                                    "input": {"item_id": item.get("id")},
                                }
                            ],
                        },
                    }
                ]
            if kind == "functionCallOutput":
                if item.get("namespace") != "functions" or item.get("name") not in ("exec", "wait"):
                    raise ProtocolError("unapproved Code Mode output")
                if not self.provider_attested:
                    raise ProtocolError("Code Mode output preceded provider attestation")
            if method == "item/completed" and kind == "agentMessage":
                self.final_text = str(item.get("text", ""))
                return self.progress()
        elif method == "turn/completed":
            turn = params["turn"]
            self.finished = True
            success = turn.get("status") == "completed"
            if success and not self.provider_attested:
                raise ProtocolError("turn completed without actual provider identity evidence")
            self.close()
            return [
                {
                    "type": "result",
                    "subtype": "success" if success else "error_result",
                    "is_error": not success,
                    "result": self.final_text,
                    "num_turns": 1,
                    "modelUsage": {self.policy.agents.model: self.usage},
                    "usage": self.usage,
                    "cost_known": False,
                    "turn_status": turn.get("status"),
                }
            ]
        elif method == "error":
            if params.get("willRetry") is True:
                self._progress = False
                return [{"type": "system", "subtype": "api_retry"}]
            raise ProtocolError("unrecovered Codex turn error")
        elif method == "thread/compacted":
            return self.compact_boundary()
        elif method in (
            "item/agentMessage/delta",
            "item/reasoning/textDelta",
            "item/reasoning/summaryTextDelta",
        ):
            return self.progress()
        return []

    def _response(self, method: str, result: Mapping) -> list[dict]:
        if method == "initialize":
            agent = result.get("userAgent", "")
            match = re.search(r"/(\d+\.\d+\.\d+)(?:\s|$)", str(agent))
            self.version = match.group(1) if match else None
            if self.version != self.policy.agents.cli_version:
                raise ProtocolError("initialize did not attest the pinned CLI version")
            self.send({"method": "initialized"})
            self.rpc("config/read", {"includeLayers": True, "cwd": "/work/lane"})
        elif method == "config/read":
            problems = configuration_problems(result.get("config", {}), self.expected)
            if problems:
                raise ProtocolError("; ".join(problems))
            self.rpc("skills/list", {"cwds": ["/work/lane"], "forceReload": True})
            self.rpc("plugin/installed", {"cwds": ["/work/lane"]})
            self.rpc("mcpServerStatus/list", {})
        elif method in ("skills/list", "plugin/installed", "mcpServerStatus/list"):
            if method == "skills/list":
                data = result.get("data")
                if not isinstance(data, list) or len(data) != 1:
                    raise ProtocolError("skills/list must describe the requested working directory")
                if data[0].get("skills") != [] or data[0].get("errors") != []:
                    raise ProtocolError("skills loaded or skill discovery failed")
            elif method == "plugin/installed":
                if (
                    result.get("marketplaces") != []
                    or result.get("marketplaceLoadErrors", []) != []
                ):
                    raise ProtocolError("plugins/marketplaces loaded or discovery failed")
            elif result.get("data") != [] or result.get("nextCursor") is not None:
                raise ProtocolError("MCP servers configured or incomplete inventory")
            self._checks.add(method)
            if len(self._checks) == 3:
                params = {
                    "model": self.policy.agents.model,
                    "modelProvider": "t9-relay",
                    "cwd": "/work/lane",
                    "approvalPolicy": "never",
                    "sandbox": self.expected["sandbox_mode"],
                    "config": self.expected,
                    "baseInstructions": BASE_INSTRUCTIONS,
                    "developerInstructions": self.instructions,
                }
                if self.request.resume:
                    params["threadId"] = self.request.session_id
                else:
                    params["experimentalRawEvents"] = True
                self.rpc("thread/resume" if self.request.resume else "thread/start", params)
        elif method in ("thread/start", "thread/resume"):
            sandbox = result.get("sandbox", {})
            expected_sandbox = "readOnly" if self.request.role == "organizer" else "workspaceWrite"
            if (
                result.get("model") != self.policy.agents.model
                or result.get("modelProvider") != "t9-relay"
                or result.get("reasoningEffort") != self.request.effort
                or result.get("approvalPolicy") != "never"
                or result.get("cwd") != "/work/lane"
                or sandbox.get("type") != expected_sandbox
                or sandbox.get("networkAccess") is not False
                # Codex 0.163 canonicalizes away an explicit root equal to cwd. The
                # runtime workspace below still grants that directory; either encoding
                # has exactly the same effective write scope, with no extra root.
                or sandbox.get("writableRoots") not in ([], ["/work/lane"])
                or sandbox.get("excludeTmpdirEnvVar") is not True
                or sandbox.get("excludeSlashTmp") is not True
                or result.get("runtimeWorkspaceRoots") != ["/work/lane"]
                or result.get("instructionSources") != []
            ):
                raise ProtocolError("resolved thread configuration differs from policy")
            thread = result["thread"]
            if (
                "forkedFromId" not in thread
                or "parentThreadId" not in thread
                or thread["forkedFromId"] is not None
                or thread["parentThreadId"] is not None
            ):
                raise ProtocolError("participant thread was forked from another conversation")
            if not self.request.resume and thread.get("turns") != []:
                raise ProtocolError("fresh participant thread contains prior turns")
            self.thread_id = result["thread"]["id"]
            if str(uuid.UUID(self.thread_id)) != self.thread_id:
                raise ProtocolError("thread ID is not canonical")
            if self.request.resume and self.thread_id != self.request.session_id:
                raise ProtocolError("resume returned another thread")
            self.ready = True
            self._init_event = {
                "type": "system",
                "subtype": "init",
                "session_id": self.thread_id,
                "model": result["model"],
                "effort": result["reasoningEffort"],
                "codex_version": self.version,
                "permissionMode": "never",
                "cwd": "/work/lane",
                "tools": [],
                "agents": [],
                "skills": [],
                "plugins": [],
                "mcp_servers": [],
            }
            if getattr(self.request, "compact_before_start", False):
                if not self.request.resume:
                    raise ProtocolError("explicit compaction requires a resumed thread")
                self._compacting = True
                self.rpc("thread/compact/start", {"threadId": self.thread_id})
            else:
                self._start_turn()
        elif method == "turn/start":
            if self.turn_id is not None and self.turn_id != result["turn"]["id"]:
                raise ProtocolError("turn/start acknowledged another turn")
            self.turn_id = result["turn"]["id"]
            if self._maintenance is not None and self._maintenance["phase"] == "continuing":
                self._maintenance["continuation_turn_id"] = self.turn_id
        elif method == "turn/steer":
            if result.get("turnId") != self.turn_id:
                raise ProtocolError("steer acknowledged another turn")
            self.steer_acknowledged = True
            return [{"type": "system", "subtype": "steer_ack"}]
        elif method == "turn/interrupt":
            self.interrupt_acknowledged = True
            return [{"type": "system", "subtype": "interrupt_ack"}]
        return []

    def _start_turn(self, *, maintenance=False):
        prompt = self.request.prompt
        if maintenance:
            facts = self.maintenance_resources() if self.maintenance_resources is not None else None
            if (
                not isinstance(facts, dict)
                or set(facts) != {"remaining_tokens", "deadline"}
                or (
                    facts["remaining_tokens"] is not None
                    if self.policy.evidence.input_output_tokens is None
                    else (
                        type(facts["remaining_tokens"]) is not int
                        or not 0
                        <= facts["remaining_tokens"]
                        <= self.policy.evidence.input_output_tokens
                    )
                )
                or type(facts["deadline"]) not in (int, float)
                or not math.isfinite(facts["deadline"])
                or facts["deadline"] <= time.time()
                or facts["deadline"] != self._maintenance["original_deadline"]
            ):
                raise ProtocolError("maintenance cannot change or guess shared resources")
            self._maintenance["continuation_resources"] = dict(facts)
            prompt = (
                "Continue the interrupted task within the unchanged shared budget and deadline. "
                + (
                    "Tokens remain metered with no aggregate ceiling. "
                    if facts["remaining_tokens"] is None
                    else f"Own shared remaining input/output tokens: {facts['remaining_tokens']}. "
                )
                + f"The original host deadline remains {facts['deadline']} Unix seconds; "
                "no allowance or time was added."
            )
        self.rpc(
            "turn/start",
            {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": prompt}],
                "model": self.policy.agents.model,
                "effort": self.request.effort,
                "approvalPolicy": "never",
            },
        )


def encode(message: Mapping) -> bytes:
    return (
        json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode()
