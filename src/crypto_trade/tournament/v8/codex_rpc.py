"""Codex 0.163 app-server RPC to the organizer's canonical session events.

Only this host-side adapter creates a ready event, after checking actual initialize,
config/read, skills/list, plugin/installed, mcpServerStatus/list and thread responses.
The app-server stdin remains under organizer control; no model text is an RPC message.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any


class ProtocolError(RuntimeError):
    """The pinned runtime did not provide the required positive evidence."""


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


def configuration(policy, *, role: str = "researcher") -> dict[str, Any]:
    """The complete security-sensitive config layer passed to the pinned runtime."""
    from crypto_trade.tournament.v8 import jail

    python = str(jail.STAGE_ROOT / "venv" / "bin" / "python")
    return {
        "model": policy.agents.model,
        "model_reasoning_effort": getattr(policy.agents, f"{role}_effort"),
        "model_provider": "t8-relay",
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
                "PATH": f"{jail.STAGE_ROOT}/venv/bin:/work/kit/bin:/usr/bin:/bin",
                "PYTHONPATH": "/work/kit/lib",
                "T8_PYTHON": python,
                "T8_KIT": "/work/kit",
                "T8_DATA": "/work/data",
                "T8_LANE": "/work/lane",
                "T8_CLOCK": "/clock",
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
            "t8-relay": {
                "name": "V8 scoped inference relay",
                "base_url": "http://127.0.0.1:19408/v1",
                "wire_api": "responses",
                "env_key": "T8_RELAY_CAPABILITY",
                "requires_openai_auth": False,
                "supports_websockets": False,
            }
        },
    }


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
    ):
        self.request, self.policy = request, policy
        self.send, self.close = send, close
        self.instructions, self.tools = instructions, tools
        self.expected = configuration(policy, role=request.role)
        self._lock = threading.RLock()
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
        self.provider_attested = False
        self.steer_acknowledged = False
        self.interrupt_acknowledged = False
        self._progress = False
        self._compacting = False
        self._compact_turn: str | None = None
        self._automatic_compaction = False
        self._deferred_events: list[dict] = []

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
            if actual != self.policy.agents.tool_inventory_sha256 or self._init_event is None:
                raise ProtocolError("the observed runtime inventory was not qualified")
            names = []
            for namespace in offered:
                if namespace.get("type") != "namespace" or namespace.get("name") != "functions":
                    raise ProtocolError("unexpected offered tool namespace")
                for tool in namespace["tools"]:
                    names.append(tool["name"])
                    if tool["name"] == "exec":
                        names.extend(
                            re.findall(
                                r"declare const tools: \{ (\w+)\(", tool.get("description", "")
                            )
                        )
            if not set(self.tools).issubset(names):
                raise ProtocolError("the actual registry lacks required native tools")
            if self.tools_attested:
                return []
            self.tools_attested = True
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
                    or model != self.policy.agents.model
                ):
                    raise ProtocolError("compaction provider identity or authority differs")
                return self.progress()
            if not self.tools_attested or model != self.policy.agents.model:
                raise ProtocolError("provider identity has no matching observed inventory")
            self.provider_attested = True
            return [{"type": "assistant", "message": {"model": model, "content": []}}]

    def authorize_compaction(self, body: Mapping) -> bool:
        with self._lock:
            if not self.ready or not (self._compacting or self._automatic_compaction):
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
            return incoming == (self._compact_turn if self._compacting else self.turn_id)

    def progress(self) -> list[dict]:
        with self._lock:
            if self._progress or not self.tools_attested:
                return []
            self._progress = True
            return [{"type": "system", "subtype": "inference_progress"}]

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
        self.rpc("initialize", {"clientInfo": {"name": "top40-v8", "version": "0.8.0"}})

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
            if method.startswith(("item/", "turn/")):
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
        elif method.startswith(("item/", "turn/")):
            incoming = params.get("turnId")
            if method == "turn/completed":
                incoming = params.get("turn", {}).get("id")
            expected = self._compact_turn if self._compacting else self.turn_id
            if not expected or incoming != expected:
                raise ProtocolError("notification belongs to another or missing turn")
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
                self._start_turn()
            return []
        if method == "thread/tokenUsage/updated":
            self.usage = dict(params["tokenUsage"]["total"])
            if any(type(v) is not int or v < 0 for v in self.usage.values()):
                raise ProtocolError("invalid token usage")
        elif method in ("item/started", "item/completed"):
            item = params.get("item", {})
            kind = item.get("type")
            if kind == "contextCompaction":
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
                    "modelProvider": "t8-relay",
                    "cwd": "/work/lane",
                    "approvalPolicy": "never",
                    "sandbox": self.expected["sandbox_mode"],
                    "config": self.expected,
                    "developerInstructions": self.instructions,
                }
                if self.request.resume:
                    params["threadId"] = self.request.session_id
                self.rpc("thread/resume" if self.request.resume else "thread/start", params)
        elif method in ("thread/start", "thread/resume"):
            sandbox = result.get("sandbox", {})
            expected_sandbox = "readOnly" if self.request.role == "organizer" else "workspaceWrite"
            if (
                result.get("model") != self.policy.agents.model
                or result.get("modelProvider") != "t8-relay"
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
        elif method == "turn/steer":
            if result.get("turnId") != self.turn_id:
                raise ProtocolError("steer acknowledged another turn")
            self.steer_acknowledged = True
            return [{"type": "system", "subtype": "steer_ack"}]
        elif method == "turn/interrupt":
            self.interrupt_acknowledged = True
            return [{"type": "system", "subtype": "interrupt_ack"}]
        return []

    def _start_turn(self):
        self.rpc(
            "turn/start",
            {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": self.request.prompt}],
                "model": self.policy.agents.model,
                "effort": self.request.effort,
                "approvalPolicy": "never",
            },
        )


def encode(message: Mapping) -> bytes:
    return (
        json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode()
