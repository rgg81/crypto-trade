"""Organizer-owned inference transport. Credentials never enter a team environment.

Each segment gets a fresh Unix socket and capability. Only the pinned transport process in
that jail may connect; the native tool sandbox has a separate network namespace. The relay
accepts Responses requests for the frozen model/effort and records each before forwarding.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import http.server
import json
import os
import secrets
import socket
import stat
import struct
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from crypto_trade.tournament.v9.base_instructions import (
    attest_compaction_prompt,
    attest_provider_base_instructions,
)
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    InferenceContext,
    InferenceContextPressure,
    InferenceRoleClosed,
)
from crypto_trade.tournament.v9.host_server import BoundedUnixServer
from crypto_trade.tournament.v9.policy import POLICY

MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
TRANSPORT_PATH = "/opt/t9/transport.py"
ALLOWED_TOOL_NAMES = frozenset(
    {
        "exec_command",
        "write_stdin",
        "apply_patch",
        "view_image",
        "exec",
        "shell",
        "update_plan",
        "multi_tool_use",
        "parallel",
        "wait",
    }
)
BLOCKED_INTERACTIVE_TOOLS = frozenset({"request_user_input", "request_user_input_async"})


def scoped_request(body: Mapping, *, expected_tools_sha: str | None) -> dict:
    """A pinned runtime exposes two interactive RPC tools; never offer them to a team model."""
    tools, _ = request_inventory(body)
    original_sha = hashlib.sha256(
        json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if expected_tools_sha is not None and original_sha != expected_tools_sha:
        raise RelayError("actual runtime tool schemas differ from the qualified inventory")

    def scoped(values):
        result = []
        for tool in values:
            if not isinstance(tool, Mapping):
                raise RelayError("malformed tool inventory")
            if tool.get("type") == "namespace":
                result.append({**tool, "tools": scoped(tool.get("tools", []))})
            elif tool.get("name") not in BLOCKED_INTERACTIVE_TOOLS:
                result.append(dict(tool))
        return result

    result = copy.deepcopy(body)
    if "tools" in result:
        result["tools"] = scoped(tools)
    if isinstance(result.get("input"), list):
        for item in result["input"]:
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                item["tools"] = scoped(tools)
    return result


def _convert_openai_tools_to_nvidia(body: dict) -> dict:
    """Convert OpenAI-style function tools ({\"type\": \"function\", \"function\": {...}})
    to NVIDIA format ({\"type\": \"function\", \"name\": ..., \"parameters\": ...})."""
    result = copy.deepcopy(body)

    def convert_tools(tools):
        converted = []
        for tool in tools:
            if not isinstance(tool, dict):
                converted.append(tool)
                continue
            if tool.get("type") == "function" and "function" in tool:
                fn = tool.pop("function")
                tool["name"] = fn.get("name")
                tool["parameters"] = fn.get("parameters", {})
            converted.append(tool)
        return converted

    if "tools" in result:
        result["tools"] = convert_tools(result["tools"])
    if isinstance(result.get("input"), list):
        for item in result["input"]:
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                item["tools"] = convert_tools(item.get("tools", []))
    return result


class RelayError(RuntimeError):
    """A relay request or its authority cannot be verified."""


def resource_snapshot(
    body, counters, *, compaction, token_limit=POLICY.evidence.input_output_tokens
):
    """Append only public own-resource facts to an ephemeral provider request copy."""
    if (
        type(counters) is not dict
        or set(counters) != {"settled_used", "reserved_before", "remaining_before", "limit"}
        or any(
            type(counters[k]) is not int or counters[k] < 0
            for k in ("settled_used", "reserved_before")
        )
        or counters["limit"] != token_limit
        or type(counters["limit"]) is not type(token_limit)
        or (
            counters["remaining_before"] is not None
            if token_limit is None
            else (
                type(token_limit) is not int
                or token_limit <= 0
                or type(counters["remaining_before"]) is not int
                or counters["settled_used"] + counters["reserved_before"] > token_limit
                or counters["remaining_before"]
                != token_limit - counters["settled_used"] - counters["reserved_before"]
            )
        )
    ):
        raise RelayError("invalid public pre-request resource counters")
    items = body.get("input")
    if not isinstance(items, list) or not items:
        raise RelayError("resource counters require a complete native input")
    if compaction:
        attest_compaction_prompt(body)
    message = dict(
        type="message",
        role="developer",
        content=[
            dict(
                type="input_text",
                text=(
                    "Informational own shared tokens before this request: "
                    f"settled_used={counters['settled_used']}; "
                    f"reserved={counters['reserved_before']}; "
                    + (
                        "no aggregate token ceiling; active research time governs. "
                        if token_limit is None
                        else f"remaining={counters['remaining_before']}; "
                        f"limit={counters['limit']}. "
                    )
                    + "All input and output, including cached input, count. This request will "
                    "also be charged. The task, permissions and original deadline are unchanged."
                ),
            )
        ],
    )

    def encoded(value):
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()

    message_bytes = encoded(message)
    if len(message_bytes) > 1024:
        raise RelayError("resource counter message exceeds its fixed envelope")
    index = len(items) - int(compaction)
    result = {**body, "input": [*items[:index], message, *items[index:]]}
    if len(encoded(result)) > MAX_REQUEST_BYTES:
        raise RelayError("resource counters exceed the request envelope")
    binding = dict(
        **counters,
        input_index=index,
        message_bytes=len(message_bytes),
        message_sha256=hashlib.sha256(message_bytes).hexdigest(),
        input_before_sha256=hashlib.sha256(encoded(items)).hexdigest(),
        input_after_sha256=hashlib.sha256(encoded(result["input"])).hexdigest(),
    )
    return result, binding


@dataclass(frozen=True)
class Credentials:
    endpoint: str
    headers: Mapping[str, str]


def _private_json(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise RelayError("host authentication metadata is unsafe")
        body = handle.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        raise RelayError("host authentication file is oversized")
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        raise RelayError("host authentication is not valid JSON") from None
    if not isinstance(value, dict):
        raise RelayError("host authentication is not an object")
    return value


def host_credentials() -> Credentials:
    """Read existing host authentication only when an actual inference is requested."""
    nvd_key = os.environ.get("NVD_API_KEY")
    if nvd_key:
        return Credentials(
            "https://integrate.api.nvidia.com/v1/responses",
            {"Authorization": f"Bearer {nvd_key}"},
        )
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return Credentials(
            "https://api.openai.com/v1/responses", {"Authorization": f"Bearer {key}"}
        )
    auth = _private_json(Path.home() / ".codex" / "auth.json")
    if auth.get("OPENAI_API_KEY"):
        return Credentials(
            "https://api.openai.com/v1/responses",
            {"Authorization": f"Bearer {auth['OPENAI_API_KEY']}"},
        )
    tokens = auth.get("tokens")
    if (
        not isinstance(tokens, dict)
        or not tokens.get("access_token")
        or not tokens.get("account_id")
    ):
        raise RelayError("no supported host Codex authentication")
    return Credentials(
        "https://chatgpt.com/backend-api/codex/responses",
        {
            "Authorization": f"Bearer {tokens['access_token']}",
            "ChatGPT-Account-Id": str(tokens["account_id"]),
            "OpenAI-Beta": "responses=experimental",
            "originator": "top40-v9",
        },
    )


def request_inventory(body: Mapping) -> tuple[list, bool]:
    """Inspect every Lite inventory, including historical developer tool declarations."""
    inventories = []
    if "tools" in body:
        inventories.append(body["tools"])
    lite = False
    inputs = body.get("input")
    if isinstance(inputs, list):
        for item in inputs:
            if isinstance(item, Mapping) and item.get("type") == "additional_tools":
                if item.get("role") != "developer" or not isinstance(item.get("tools"), list):
                    raise RelayError("malformed ResponsesLite tool inventory")
                inventories.append(item["tools"])
                lite = True
    if not inventories:
        return [], False
    tools = inventories[0]
    if not isinstance(tools, list) or any(value != tools for value in inventories[1:]):
        raise RelayError("conflicting tool inventories in the request or its history")
    return tools, lite


def validate_request(
    body: Mapping,
    *,
    model: str,
    effort: str,
    allow_tools: bool = True,
    expected_tools_sha: str | None = None,
) -> str:
    if body.get("model") != model:
        raise RelayError("model differs from the frozen policy")
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, Mapping) or reasoning.get("effort") != effort:
        raise RelayError("reasoning effort differs from the frozen policy")
    tools, _lite = request_inventory(body)
    if not isinstance(tools, list) or (tools and not allow_tools):
        raise RelayError("unexpected tools for this role")

    def check(tool):
        if not isinstance(tool, Mapping):
            raise RelayError("tool definition is not an object")
        kind = tool.get("type")
        if kind == "namespace":
            if tool.get("name") not in ("functions", "multi_tool_use"):
                raise RelayError("unapproved tool namespace")
            children = tool.get("tools")
            if not isinstance(children, list):
                raise RelayError("namespace has no complete tool inventory")
            for child in children:
                check(child)
        elif kind in ("function", "custom"):
            name = tool.get("name", "").split(".")[-1]
            if name not in ALLOWED_TOOL_NAMES:
                raise RelayError("unapproved function tool")
        else:
            raise RelayError("hosted tools and external services are forbidden")

    for tool in tools:
        check(tool)
    for key in ("previous_response_id", "conversation", "background"):
        if body.get(key):
            raise RelayError("external conversation state and background inference are forbidden")
    if body.get("store") is not False:
        raise RelayError("provider-side conversation storage must be disabled")
    digest = hashlib.sha256(
        json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if expected_tools_sha is not None and digest != expected_tools_sha:
        raise RelayError("actual tool schemas differ from the qualified pinned inventory")
    return digest


def validate_response(result: Mapping, *, model: str, allow_tools: bool, tools: list) -> dict:
    result_status = result.get("status")
    if result_status != "completed":
        # Provider may return "incomplete" when hitting max_output_tokens or content_filter
        # — treat as successful completion up to the declared limit.
        if result_status == "incomplete":
            details = result.get("incomplete_details")
            if isinstance(details, Mapping) and details.get("reason") in ("max_output_tokens", "content_filter"):
                result = dict(result)
                result["status"] = "completed"
            else:
                raise RelayError("provider did not complete under the frozen model")
        else:
            raise RelayError("provider did not complete under the frozen model")
    reasoning = result.get("reasoning")
    if isinstance(reasoning, Mapping) and reasoning.get("effort", "max") != "max":
        # NVIDIA uses "xhigh" as its maximum reasoning effort level, equivalent to "max".
        if not (reasoning.get("effort") == "xhigh" and result.get("model", "").startswith(("nvidia/", "private/nvidia/"))):
            raise RelayError("provider reasoning effort differs from the frozen max setting")
    registry = []

    def collect(values, prefix=""):
        for tool in values:
            if tool.get("type") == "namespace":
                collect(tool["tools"], prefix + tool["name"] + ".")
            else:
                registry.append((prefix + tool["name"], tool["name"], tool["type"]))

    collect(tools)
    output = result.get("output")
    if not isinstance(output, list):
        raise RelayError("provider returned no complete output inventory")
    call_ids, item_ids = set(), set()
    for item in output:
        if not isinstance(item, Mapping):
            raise RelayError("malformed provider output")
        kind = item.get("type")
        if kind in ("reasoning", "message"):
            continue
        if kind not in ("function_call", "custom_tool_call") or not allow_tools:
            raise RelayError("provider returned an unapproved output capability")
        name = item.get("name")
        namespace = item.get("namespace")
        # ResponsesLite may omit namespace on a uniquely named native tool.
        # Resolve that spelling only against this request's observed inventory;
        # an explicit namespace, an ambiguous leaf, or a different call type
        # cannot acquire another capability.
        matching = [
            tool_type
            for qualified, leaf, tool_type in registry
            if (
                qualified == f"{namespace}.{name}"
                if namespace is not None
                else name in (qualified, leaf)
            )
        ]
        expected_type = "custom" if kind == "custom_tool_call" else "function"
        if len(matching) != 1 or matching[0] != expected_type:
            raise RelayError("provider called a tool outside the observed inventory")
        ident, call = item.get("id"), item.get("call_id")
        field = "input" if kind == "custom_tool_call" else "arguments"
        if (
            not isinstance(ident, str)
            or not ident
            or ident in item_ids
            or not isinstance(call, str)
            or not call
            or call in call_ids
            or not isinstance(item.get(field), str)
        ):
            raise RelayError("provider tool identity or input is invalid or duplicated")
        item_ids.add(ident)
        call_ids.add(call)
    usage = result.get("usage")
    if not isinstance(usage, Mapping):
        raise RelayError("provider omitted actual usage")
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        if type(usage.get(key)) is not int or usage[key] < 0:
            raise RelayError("provider returned invalid usage")
    return dict(usage)


class StreamProof:
    """Bind every executable SSE item and input delta to the attested final snapshot."""

    def __init__(self, *, model: str, allow_tools: bool, tools: list):
        self.model, self.allow_tools, self.tools = model, allow_tools, tools
        self.calls, self.done, self.deltas, self.initial_inputs, self.input_done = (
            {},
            {},
            {},
            {},
            {},
        )
        self.completed = False

    def feed(self, event: Mapping) -> None:
        kind = event.get("type", "")
        if self.completed:
            raise RelayError("provider sent an event after its completion snapshot")
        item = event.get("item")
        if kind in ("response.output_item.added", "response.output_item.done"):
            if not isinstance(item, Mapping):
                raise RelayError("malformed streamed output item")
            validate_response(
                {
                    "model": self.model,
                    "status": "completed",
                    "output": [item],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                },
                model=self.model,
                allow_tools=self.allow_tools,
                tools=self.tools,
            )
            if item.get("type") in ("function_call", "custom_tool_call"):
                ident = item.get("id")
                if not isinstance(ident, str) or not ident:
                    raise RelayError("streamed tool call has no item ID")
                identity = {key: item.get(key) for key in ("type", "name", "namespace", "call_id")}
                if kind.endswith(".added"):
                    if ident in self.calls:
                        raise RelayError("duplicate streamed tool call")
                    self.calls[ident] = identity
                    field = "input" if item["type"] == "custom_tool_call" else "arguments"
                    self.initial_inputs[ident] = item.get(field, "")
                    if not isinstance(self.initial_inputs[ident], str):
                        raise RelayError("streamed tool input is not text")
                else:
                    if self.calls.get(ident) != identity or ident in self.done:
                        raise RelayError("streamed tool identity changed or completed twice")
                    self.done[ident] = dict(item)
        elif kind in (
            "response.function_call_arguments.delta",
            "response.custom_tool_call_input.delta",
        ):
            ident, delta = event.get("item_id"), event.get("delta")
            if ident not in self.calls or ident in self.done or not isinstance(delta, str):
                raise RelayError("tool input delta has no open attested call")
            self.deltas.setdefault(ident, []).append(delta)
        elif kind in (
            "response.function_call_arguments.done",
            "response.custom_tool_call_input.done",
        ):
            ident = event.get("item_id")
            if ident not in self.calls:
                raise RelayError("tool input completion has no open call")
            field = "input" if self.calls[ident]["type"] == "custom_tool_call" else "arguments"
            if not isinstance(event.get(field), str) or ident in self.input_done:
                raise RelayError("invalid or duplicate tool input completion")
            self.input_done[ident] = event[field]
        elif kind == "response.completed":
            result = event.get("response")
            if not isinstance(result, Mapping):
                raise RelayError("completion has no response")
            validate_response(
                result, model=self.model, allow_tools=self.allow_tools, tools=self.tools
            )
            final = {
                item.get("id"): dict(item)
                for item in result["output"]
                if item.get("type") in ("function_call", "custom_tool_call")
            }
            if final != self.done or set(self.calls) != set(final):
                raise RelayError("streamed executable items differ from the final snapshot")
            for ident, item in final.items():
                field = "input" if final[ident]["type"] == "custom_tool_call" else "arguments"
                observed = self.initial_inputs[ident] + "".join(self.deltas.get(ident, []))
                if observed != item.get(field) or self.input_done.get(
                    ident, item.get(field)
                ) != item.get(field):
                    raise RelayError("streamed executable input differs from the final snapshot")
            self.completed = True


def _descends_from(pid: int, root: int) -> bool:
    seen = set()
    while pid > 1 and pid not in seen:
        if pid == root:
            return True
        seen.add(pid)
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            pid = int(fields[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


class _Server(BoundedUnixServer):
    pass


class LocalContextPressure(RelayError):  # noqa: N818
    """A known host-only denial that can use one manual context-maintenance transition."""

    def __init__(self, request_id):
        self.request_id = request_id
        super().__init__("V9 local context maintenance required")


class LocalAdmissionRefused(RelayError):  # noqa: N818 - typed resource-refusal signal
    """A terminal host-budget refusal, never an upstream provider outage."""


class LocalRoleClosed(RelayError):  # noqa: N818 - typed host handoff signal
    """The old actor handed off; no provider request was admitted."""


class ProviderTerminalError(RelayError):
    """Authenticated failed inference with settled usage, never successful tool evidence."""


def terminal_usage(event, *, model, created_id):
    """Account a correlated failed response; no output capability is accepted here."""
    result = event.get("response")
    status = {"response.incomplete": "incomplete", "response.failed": "failed"}.get(
        event.get("type")
    )
    if (
        not status
        or not isinstance(result, Mapping)
        or not isinstance(created_id, str)
        or not created_id
        or result.get("id") != created_id
        or result.get("model") != model
        or result.get("status") != status
    ):
        raise RelayError("unverified terminal response identity")
    reasoning = result.get("reasoning")
    if isinstance(reasoning, Mapping) and reasoning.get("effort", "max") != "max":
        raise RelayError("terminal response reasoning differs")
    usage = result.get("usage")
    if not isinstance(usage, Mapping) or any(
        type(usage.get(key)) is not int or usage[key] < 0
        for key in ("input_tokens", "output_tokens", "total_tokens")
    ):
        raise RelayError("terminal response omitted complete usage")
    details = usage.get("input_tokens_details", {})
    cached = details.get("cached_tokens", 0) if isinstance(details, Mapping) else None
    if (
        type(cached) is not int
        or not 0 <= cached <= usage["input_tokens"]
        or usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]
    ):
        raise RelayError("terminal response usage is inconsistent")
    return dict(usage)


class ModelRelay:
    def __init__(
        self,
        path: Path,
        ledger: Path,
        *,
        model: str,
        effort: str,
        deadline: Callable[[], float],
        credentials: Callable[[], Credentials] = host_credentials,
        allow_tools: bool = True,
        client_factory=httpx.Client,
        expected_tools_sha: str | None = None,
        research_ledger=None,
        research_team=None,
        research_context=None,
        wire_adapter=None,
        request_output_bound=None,
    ):
        self.path, self.ledger = Path(path), Path(ledger)
        self.model, self.effort = model, effort
        self.deadline, self.credentials = deadline, credentials
        self.allow_tools, self.client_factory = allow_tools, client_factory
        self.transport_classification = (
            "actual_provider_transport"
            if client_factory is httpx.Client
            else "synthetic_transport_fixture"
        )
        self.expected_tools_sha = expected_tools_sha
        self.research_ledger, self.research_team = research_ledger, research_team
        if research_ledger is not None and (
            type(research_context) is not InferenceContext or research_context.team != research_team
        ):
            raise ValueError("research relay requires a host-bound inference context")
        self.research_context = research_context
        self.wire_adapter = wire_adapter
        self.request_output_bound = request_output_bound
        self.on_request = None
        self.on_progress = None
        self.on_response = None
        self.on_admission_refused = None
        self.on_context_pressure = None
        self.on_role_closed = None
        self.on_terminal_failure = None
        self.authorize_compaction = None
        self.compaction_kind = None
        self.compaction_item = None
        self.request_scope = None
        self.capability = secrets.token_urlsafe(32)
        self.root_pid: int | None = None
        self.transport_pid: int | None = None
        self.closed = threading.Event()
        self.owned_services = []
        self._lock = threading.Lock()
        self._clients = set()
        self._client_numbers = {}
        self._handlers = 0
        self._handler_changed = threading.Condition(self._lock)
        self._handoff_deadline = None
        self._handoff_ids = frozenset()
        self._handoff_cancelled = False
        self._failed_requests = set()
        self.provider_admission = None
        self._delivery_lock = threading.RLock()
        self._undelivered = set()
        self._admission_refused = False
        self._last_admission_refusal = None  # host metadata only after its durable journal write
        self._role_closed = False
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                try:
                    with relay._request_lifetime():
                        relay._request(self)
                except LocalContextPressure as error:
                    # This is a local failure with no provider response, usage or reservation.
                    payload = dict(
                        type="response.failed",
                        response=dict(
                            id="t9-local-context-" + error.request_id,
                            object="response",
                            created_at=int(time.time()),
                            background=False,
                            status="failed",
                            usage=None,
                            error=dict(
                                code="context_length_exceeded",
                                message=(
                                    "V9 host remaining-budget context limit; "
                                    "refused before admission: " + error.request_id
                                ),
                            ),
                        ),
                    )
                    raw = ("event: response.failed\ndata: " + json.dumps(payload) + "\n\n").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    self.wfile.flush()
                except LocalAdmissionRefused:
                    with contextlib.suppress(OSError):
                        self.send_error(409, "V9 shared inference budget refused")
                    self.close_connection = True
                except LocalRoleClosed:
                    with contextlib.suppress(OSError):
                        self.send_error(409, "V9 research actor handed off")
                    self.close_connection = True
                except ProviderTerminalError:
                    with contextlib.suppress(OSError):
                        self.send_error(
                            409, "V9 provider inference ended without a complete response"
                        )
                    self.close_connection = True
                except (RelayError, OSError, ValueError, httpx.HTTPError):
                    # No upstream exception or header can disclose authentication to the team.
                    with contextlib.suppress(OSError):
                        self.send_error(503, "V9 model relay refused or temporarily unavailable")
                    self.close_connection = True
                except Exception as e:  # catch-all: any unexpected error drops the connection
                    import traceback, sys as _sys
                    traceback.print_exc(file=_sys.stderr)
                    with contextlib.suppress(OSError):
                        self.send_error(500, f"internal relay error: {type(e).__name__}")
                    self.close_connection = True

            def do_GET(self):  # noqa: N802
                try:
                    if self.path != "/ready":
                        raise RelayError("unknown transport endpoint")
                    relay._peer(self.connection)
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (RelayError, OSError, ValueError):
                    self.send_error(403)
                self.close_connection = True

        if self.path.exists() or self.path.is_symlink():
            raise RelayError("a segment relay never reuses a socket")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.server = _Server(str(self.path), Handler)
        self.server.verify_peer = self._peer
        self.path.chmod(0o600)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.transport_start: str | None = None

    def start(self, root_pid: int) -> None:
        self.root_pid = root_pid
        self._thread.start()

    def stop(self) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        with self._lock:
            clients = tuple(
                c for c in self._clients if not self._handoff_allowed(self._client_numbers.get(c))
            )
        for client in clients:
            with contextlib.suppress(OSError, httpx.HTTPError):
                client.close()
        self.server.close_connections()
        if self._thread.is_alive():
            self.server.shutdown()
            self._thread.join(timeout=5)
        self.server.server_close()
        self.path.unlink(missing_ok=True)
        for service in self.owned_services:
            service.stop()

    @contextlib.contextmanager
    def _request_lifetime(self):
        with self._handler_changed:
            self._handlers += 1
        try:
            yield
        finally:
            with self._handler_changed:
                self._handlers -= 1
                self._handler_changed.notify_all()

    def prepare_handoff(self, transfer):
        """Keep only already-admitted billing alive after one exact durable actor transfer."""
        from math import isfinite

        if self.research_ledger is None or self.research_context is None:
            raise RelayError("handoff settlement requires an actual research actor")
        with self._delivery_lock:
            with self.research_ledger.transaction() as db:
                latest = db.execute(
                    "SELECT * FROM handoffs WHERE team=? ORDER BY seq DESC LIMIT 1",
                    (self.research_team,),
                ).fetchone()
                rows = self._research_requests(db)
                if (
                    latest is None
                    or latest["seq"] != transfer.get("seq")
                    or latest["role"] != transfer.get("role")
                    or latest["seq"] <= self.research_context.handoff_seq
                    or latest["consumed"] != 1
                    or any(r["status"] == "overrun" for r in rows)
                ):
                    raise RelayError("handoff settlement lacks its exact durable transfer")
                resources = self.research_ledger._inference_resources(db, self.research_team)
                pending = frozenset(
                    r["id"]
                    for r in rows
                    if (r["status"] == "reserved" and r["id"] not in resources["held_ids"])
                    or r["id"] in self._undelivered
                )
            deadline = self.deadline()
            if (
                type(deadline) not in (int, float)
                or not isfinite(deadline)
                or deadline <= time.time()
            ):
                raise RelayError("handoff cannot extend the actual research deadline")
            with self._lock:
                if (
                    self.closed.is_set()
                    or self._handoff_deadline is not None
                    or self._failed_requests
                ):
                    raise RelayError("handoff cannot revive a closed or failed relay")
                self._handoff_ids, self._handoff_deadline = pending, deadline
            binding = dict(
                deadline=deadline,
                request_ids=sorted(pending),
                admitted_requests=[r for r in rows if r["id"] in pending],
                carried_unknown_holds=[r for r in rows if r["id"] in resources["held_ids"]],
                transfer_seq=latest["seq"],
                team=self.research_team,
                role=self.research_context.role,
                actor_handoff_seq=self.research_context.handoff_seq,
            )
            self._record(
                dict(
                    event="handoff_settlement",
                    phase="armed",
                    at=time.time(),
                    observed_monotonic_ns=time.monotonic_ns(),
                    **binding,
                )
            )
        return binding

    def acknowledge_closed_handoff(self, transfer, actor):
        """Observe an already-reaped, empty role handoff without reviving any transport."""
        from math import isfinite

        from .runtime import SessionHandle

        if (
            type(actor) is not SessionHandle
            or actor.relay is not self
            or actor._process.pid != self.root_pid
            or actor.poll() != 0
            or actor.kill_failed
            or self.research_ledger is None
            or self.research_context is None
        ):
            raise RelayError("closed handoff requires its actual reaped native actor")
        receipt = actor.receipt()
        if (
            receipt.exit_code != 0
            or receipt.init_ok is not True
            or receipt.is_error
            or receipt.subtype != "role_handoff"
            or receipt.ended != actor.ended
            or actor.monitor.role != self.research_context.role
        ):
            raise RelayError("closed handoff lacks a clean authenticated role exit")
        with self._delivery_lock, self.research_ledger.transaction() as db:
            latest = db.execute(
                "SELECT * FROM handoffs WHERE team=? ORDER BY seq DESC LIMIT 1",
                (self.research_team,),
            ).fetchone()
            team = db.execute("SELECT * FROM teams WHERE team=?", (self.research_team,)).fetchone()
            rows = self._research_requests(db)
            resources = self.research_ledger._inference_resources(db, self.research_team)
            if (
                latest is None
                or latest["seq"] != transfer.get("seq")
                or latest["role"] != transfer.get("role")
                or latest["seq"] <= self.research_context.handoff_seq
                or latest["consumed"] != 1
                or team is None
                or team["running"] is None
                or team["frozen"]
                or any(
                    r["id"] not in resources["held_ids"]
                    and (
                        r["status"] != "complete"
                        or type(r["usage"]) is not int
                        or not 0 <= r["usage"] <= r["reserved"]
                    )
                    for r in rows
                )
            ):
                raise RelayError("closed handoff requires its exact fully-known transfer")
            self.research_ledger._research(team)
            deadline, observed = self.deadline(), time.time()
            if (
                type(deadline) not in (int, float)
                or not isfinite(deadline)
                or not receipt.started <= receipt.ended <= observed < deadline
            ):
                raise RelayError("closed handoff cannot extend the original deadline")
            with self._lock:
                if (
                    not self.closed.is_set()
                    or not self._role_closed
                    or self._handlers
                    or self._clients
                    or self._undelivered
                    or self._failed_requests
                    or self._admission_refused
                    or self._handoff_ids
                    or self._handoff_deadline is not None
                    or self._handoff_cancelled
                ):
                    raise RelayError("closed handoff is not an empty completed transport")
                self._handoff_cancelled = True
            binding = dict(
                mode="closed_empty_acknowledgement",
                observed_at=observed,
                native_ended_at=receipt.ended,
                native_pid=actor._process.pid,
                known_requests=[r for r in rows if r["status"] == "complete"],
                carried_unknown_holds=[r for r in rows if r["id"] in resources["held_ids"]],
                deadline=deadline,
                request_ids=[],
                admitted_requests=[],
                transfer_seq=latest["seq"],
                team=self.research_team,
                role=self.research_context.role,
                actor_handoff_seq=self.research_context.handoff_seq,
            )
            self._record(
                dict(
                    event="handoff_settlement",
                    phase="acknowledged_closed_empty",
                    at=observed,
                    observed_monotonic_ns=time.monotonic_ns(),
                    **binding,
                )
            )
        return binding

    def _notify_actor(self, number, callback, *args):
        with self._delivery_lock:
            if self._handoff_deadline is None and callback is not None:
                callback(*args)

    def _deliver_response(self, number, handler, buffered):
        """Bounded writes, ordered against arming; no body byte can pass after handoff."""
        import select

        with self._delivery_lock:
            if self._handoff_deadline is not None:
                return
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Connection", "close")
            handler.end_headers()
            real_socket = isinstance(handler.connection, socket.socket)
            if real_socket:
                handler.connection.setblocking(False)
        buffered.seek(0)
        while chunk := buffered.read(64 * 1024):
            remaining = memoryview(chunk)
            while remaining:
                with self._delivery_lock:
                    if self._handoff_deadline is not None:
                        return
                    if self.closed.is_set() or time.time() >= self.deadline():
                        raise RelayError("actor response delivery expired")
                    if not real_socket:
                        handler.wfile.write(remaining)
                        break
                    try:
                        sent = handler.connection.send(remaining)
                        if sent == 0:
                            raise OSError("downstream closed")
                        remaining = remaining[sent:]
                        continue
                    except BlockingIOError:
                        pass
                select.select([], [handler.connection], [], 0.05)
        with self._delivery_lock:
            if self._handoff_deadline is None:
                handler.wfile.flush()
                self._undelivered.discard(number)

    def _handoff_allowed(self, number):
        return (
            self._handoff_deadline is not None
            and number in self._handoff_ids
            and not self._handoff_cancelled
            and time.time() < self._handoff_deadline
        )

    def handoff_state(self):
        if self._handoff_deadline is None:
            raise RelayError("handoff settlement was not armed")
        with self.research_ledger.transaction() as db:
            rows = self._research_requests(db)
            resources = self.research_ledger._inference_resources(db, self.research_team)
        selected = [r for r in rows if r["id"] in self._handoff_ids]
        known = (
            len(selected) == len(self._handoff_ids)
            and all(
                r["status"] == "complete"
                and type(r["usage"]) is int
                and 0 <= r["usage"] <= r["reserved"]
                for r in selected
            )
            and not resources["active"]
            and not resources["overrun"]
        )
        with self._lock:
            active = self._handlers
            failed = bool(self._handoff_ids & self._failed_requests)
        return dict(
            phase="draining"
            if active
            else "failed"
            if failed
            else "settled"
            if known
            else "unknown",
            deadline=self._handoff_deadline,
            request_ids=sorted(self._handoff_ids),
        )

    def _research_requests(self, db):
        adapted = getattr(self.research_ledger, "relay_requests", None)
        if adapted is not None:
            return adapted(db, self.research_team)
        return [
            dict(r)
            for r in db.execute(
                "SELECT * FROM requests WHERE team=? ORDER BY rowid", (self.research_team,)
            )
        ]

    def wait_handoff(self, timeout):
        with self._handler_changed:
            if self._handlers:
                self._handler_changed.wait(timeout)

    def finish_handoff(self):
        """End the bounded billing-only phase, including a deadline/unknown failure."""
        with self._lock:
            self._handoff_cancelled = True
            clients = tuple(self._clients)
        for client in clients:
            with contextlib.suppress(OSError, httpx.HTTPError):
                client.close()

    def _peer(self, connection) -> None:
        pid, uid, _gid = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != os.getuid() or self.root_pid is None:
            raise RelayError("unapproved relay peer")
        with self._lock:
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            if self.transport_pid is None:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                if TRANSPORT_PATH.encode() not in argv or not _descends_from(pid, self.root_pid):
                    raise RelayError("peer is not this segment's transport process")
                self.transport_pid = pid
                self.transport_start = start
            elif pid != self.transport_pid or start != self.transport_start:
                raise RelayError("only the established transport process may connect")

    def _record(self, record: dict) -> None:
        body = (json.dumps(record, sort_keys=True, allow_nan=False) + "\n").encode()
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.ledger, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with self._lock, os.fdopen(fd, "ab") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())

    @contextlib.contextmanager
    def _failure_diagnostics(self, number, scope, accounting):
        try:
            yield
        except ProviderTerminalError:
            with self._lock:
                self._failed_requests.add(number)
            raise
        except (RelayError, httpx.HTTPError, OSError, ValueError, BudgetExceeded) as error:
            with self._lock:
                self._failed_requests.add(number)
            reason = (
                "http_timeout"
                if isinstance(error, httpx.TimeoutException)
                else "http_transport"
                if isinstance(error, httpx.HTTPError)
                else "invalid_provider_stream"
                if isinstance(error, (RelayError, ValueError))
                else "reservation_overrun"
                if isinstance(error, BudgetExceeded)
                else "transport_io"
            )
            self._record(
                dict(
                    event="provider_error",
                    id=number,
                    at=time.time(),
                    observed_monotonic_ns=time.monotonic_ns(),
                    scope=scope,
                    reason=reason,
                    structural_error_code=(
                        "relay_contract_" + hashlib.sha256(str(error).encode()).hexdigest()
                        if isinstance(error, RelayError)
                        else "invalid_json"
                        if isinstance(error, json.JSONDecodeError)
                        else "invalid_value"
                        if isinstance(error, ValueError)
                        else None
                    ),
                    usage_known=bool(accounting.get("usage")),
                    **accounting,
                )
            )
            raise
        finally:
            with self._delivery_lock:
                self._undelivered.discard(number)

    @contextlib.contextmanager
    def _provider_client(self, number=None):
        with self.client_factory(
            trust_env=False, timeout=httpx.Timeout(30.0, read=1800.0)
        ) as client:
            with self._lock:
                if self.closed.is_set() and not self._handoff_allowed(number):
                    raise RelayError("segment ended before provider connection")
                self._clients.add(client)
                self._client_numbers[client] = number
            try:
                yield client
            finally:
                with self._lock:
                    self._clients.discard(client)
                    self._client_numbers.pop(client, None)

    def _input_bound(self, body):
        wire = self.wire_adapter.request(body) if self.wire_adapter else body
        return len(json.dumps(wire, ensure_ascii=True).encode()) + 4096

    def _request(self, handler) -> None:
        self._peer(handler.connection)
        if self.closed.is_set() or time.time() >= self.deadline():
            raise RelayError("segment deadline has passed or its clock cannot be read")
        if handler.path != "/v1/responses" or handler.headers.get("Transfer-Encoding"):
            raise RelayError("only bounded Responses requests are accepted")
        if handler.headers.get("Authorization") != f"Bearer {self.capability}":
            raise RelayError("unapproved segment capability")
        length = int(handler.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise RelayError("request is empty or oversized")
        raw = handler.rfile.read(length)
        if len(raw) != length:
            raise RelayError("truncated request")
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise RelayError("request is not an object")
        try:
            base_instructions = attest_provider_base_instructions(body)
        except ValueError as error:
            raise RelayError("actual provider base instructions are not attested") from error
        compaction = bool(
            self.allow_tools
            and self.authorize_compaction is not None
            and self.authorize_compaction(body)
        )
        if compaction:
            # Native compaction retains historical tool declarations without offering tools.
            if self.wire_adapter is not None:
                self.wire_adapter.prime(
                    scoped_request(body, expected_tools_sha=self.expected_tools_sha)
                )
            request_inventory(dict(input=body.get("input")))
            body = {
                **body,
                "input": [
                    item
                    for item in body["input"]
                    if not isinstance(item, Mapping) or item.get("type") != "additional_tools"
                ],
            }
            runtime_tools = []
        else:
            runtime_tools, _ = request_inventory(body)
            if not runtime_tools and self.allow_tools:
                raise RelayError("a no-tool compaction request has no scoped RPC authority")
        try:
            compaction_prompt = attest_compaction_prompt(body) if compaction else None
        except ValueError as error:
            raise RelayError("actual provider compaction prompt is not attested") from error
        body = scoped_request(
            body, expected_tools_sha=None if compaction else self.expected_tools_sha
        )
        if compaction:
            body["tool_choice"] = "none"
        tools_sha = validate_request(
            body,
            model=self.model,
            effort=self.effort,
            allow_tools=self.allow_tools and not compaction,
        )
        tools, lite = request_inventory(body)
        lite = lite or compaction  # pinned manual/automatic compaction also uses ResponsesLite
        if body.get("stream") is not True:
            raise RelayError("the pinned runtime must use streamed Responses")
        if self.request_output_bound is not None:
            maximum = body.get("max_output_tokens", 32768)
            if type(maximum) is not int or not 0 < maximum <= self.request_output_bound:
                raise RelayError("request exceeds the V12 output bound")
            body["max_output_tokens"] = maximum
        if self.wire_adapter is not None:
            # Validate protocol conversion before creating an original resource reservation.
            self.wire_adapter.request(body)
        if self.on_request is not None:
            self.on_request(runtime_tools, tools, tools_sha, compaction)
        # Convert OpenAI-format tools to NVIDIA format for the upstream provider request,
        # after attest_tools has validated them in their original namespace-wrapped form.
        if self.model.startswith("nvidia/"):
            body = _convert_openai_tools_to_nvidia(body)
            body["stream"] = True
        scope = self.request_scope(body, compaction) if self.request_scope is not None else None
        compaction_kind = self.compaction_kind() if compaction and self.compaction_kind else None
        compaction_item = self.compaction_item() if compaction and self.compaction_item else None
        if compaction_kind not in (None, "explicit", "automatic"):
            raise RelayError("unknown host compaction classification")
        # Admission and its request journal precede any matching handoff snapshot.
        with self._delivery_lock:
            number = secrets.token_hex(16)
            admission = (
                dict(
                    input_bound=self._input_bound(body),
                    requested_maximum_output=body["max_output_tokens"],
                    admitted_maximum_output=body["max_output_tokens"],
                    reserved=self._input_bound(body) + body["max_output_tokens"],
                )
                if self.request_output_bound is not None
                else None
            )
            budget_snapshot = None
            if self.research_ledger is not None:

                def require_text(value):
                    if isinstance(value, dict):
                        if value.get("type") in {
                            "input_image",
                            "input_audio",
                            "input_file",
                            "image_url",
                        }:
                            raise RelayError(
                                "research transport accepts text and tool content only"
                            )
                        for child in value.values():
                            require_text(child)
                    elif isinstance(value, list):
                        for child in value:
                            require_text(child)

                require_text(body)
                maximum_output = body.get("max_output_tokens", 32768)
                if type(maximum_output) is not int or not 0 < maximum_output <= 65536:
                    raise RelayError("bounded output tokens required")
                # Count the emitted default before reserving its full output allowance.
                body["max_output_tokens"] = maximum_output
                # Bytes plus protocol overhead bound all text/tool input, including cache.
                input_bound = self._input_bound(body)
                requested_output = maximum_output

                def prepare_input(counters):
                    nonlocal body, input_bound, budget_snapshot
                    options = {}
                    if hasattr(self.research_ledger, "limits"):
                        options["token_limit"] = self.research_ledger.limits.tokens
                    body, budget_snapshot = resource_snapshot(
                        body, counters, compaction=compaction, **options
                    )
                    # Keep the same conservative estimator, now including the actual injected item.
                    input_bound = self._input_bound(body)
                    return input_bound

                try:
                    maximum_output = self.research_ledger.admit_inference(
                        self.research_team,
                        number,
                        input_bound=input_bound,
                        maximum_output=maximum_output,
                        context=self.research_context,
                        maintenance_scope=(
                            scope
                            if not compaction and self.on_context_pressure is not None
                            else None
                        ),
                        prepare_input=prepare_input,
                    )
                except InferenceContextPressure as error:
                    pressure = dict(
                        event="context_pressure",
                        id=number,
                        at=time.time(),
                        observed_monotonic_ns=time.monotonic_ns(),
                        scope=scope,
                        team=self.research_context.team,
                        role=self.research_context.role,
                        handoff_seq=self.research_context.handoff_seq,
                        tools_sha256=tools_sha,
                        base_instructions=base_instructions,
                        reason=error.reason,
                        input_bound=input_bound,
                        requested_maximum_output=requested_output,
                        remaining_tokens=error.remaining_tokens,
                        deadline=self.deadline(),
                        transport_classification=self.transport_classification,
                    )
                    self._record(pressure)
                    self.on_context_pressure(pressure)
                    raise LocalContextPressure(number) from None
                except InferenceRoleClosed:
                    with self._lock:
                        first_close = not self._role_closed
                        self._role_closed = True
                    if first_close:
                        try:
                            self._record(
                                dict(
                                    event="role_closed",
                                    id=number,
                                    at=time.time(),
                                    observed_monotonic_ns=time.monotonic_ns(),
                                    scope=scope,
                                    role=self.research_context.role,
                                    handoff_seq=self.research_context.handoff_seq,
                                    tools_sha256=tools_sha,
                                    base_instructions=base_instructions,
                                    compaction_prompt=compaction_prompt,
                                    transport_classification=self.transport_classification,
                                )
                            )
                        finally:
                            if self.on_role_closed is not None:
                                self.on_role_closed(scope)
                    raise LocalRoleClosed("research actor handed off") from None
                except InferenceAdmissionRefused as error:
                    with self._lock:
                        first_refusal = not self._admission_refused
                        self._admission_refused = True
                    if first_refusal:
                        try:
                            refusal = dict(
                                event="admission_refused",
                                id=number,
                                at=time.time(),
                                observed_monotonic_ns=time.monotonic_ns(),
                                scope=scope,
                                tools_sha256=tools_sha,
                                transport_classification=self.transport_classification,
                                reason=error.reason,
                                input_bound=input_bound,
                                base_instructions=base_instructions,
                                compaction_prompt=compaction_prompt,
                                requested_maximum_output=requested_output,
                                remaining_tokens=error.remaining_tokens,
                            )
                            self._record(refusal)
                            with self._lock:
                                self._last_admission_refusal = refusal
                        finally:
                            if self.on_admission_refused is not None:
                                self.on_admission_refused(scope)
                    raise LocalAdmissionRefused("shared inference budget refused") from error
                admission = dict(
                    input_bound=input_bound,
                    requested_maximum_output=requested_output,
                    admitted_maximum_output=maximum_output,
                    reserved=input_bound + maximum_output,
                )
                body["max_output_tokens"] = maximum_output
            self._undelivered.add(number)
            wire_body = self.wire_adapter.request(body) if self.wire_adapter else body
            forwarded = json.dumps(
                wire_body, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            ).encode()
            self._record(
                {
                    "event": "request",
                    "id": number,
                    "at": time.time(),
                    "observed_monotonic_ns": time.monotonic_ns(),
                    "model": self.model,
                    "effort": self.effort,
                    "tools_sha256": tools_sha,
                    "body_sha256": hashlib.sha256(raw).hexdigest(),
                    "forwarded_sha256": hashlib.sha256(forwarded).hexdigest(),
                    "compaction": compaction,
                    "compaction_kind": compaction_kind,
                    "native_compaction_item_id": compaction_item,
                    "scope": scope,
                    "admission": admission,
                    "budget_snapshot": budget_snapshot,
                    "base_instructions": base_instructions,
                    "compaction_prompt": compaction_prompt,
                    "transport_classification": self.transport_classification,
                }
            )
        accounting = {}

        def preserve_usage(result, usage):
            # Accounting survives a later disconnect; executable output still waits for EOF.
            accounting.update(
                usage=usage, response_id=result.get("id"), accounting_status="pending"
            )
            self._record(
                dict(
                    event="usage_observed",
                    id=number,
                    at=time.time(),
                    observed_monotonic_ns=time.monotonic_ns(),
                    scope=scope,
                    actual_model=self.model,
                    response_id=result.get("id"),
                    usage=usage,
                    transport_classification=self.transport_classification,
                    **(
                        {"billing_basis": accounting.get("billing_basis")}
                        if self.request_output_bound is not None
                        else {}
                    ),
                )
            )
            if self.research_ledger is not None:
                try:
                    self.research_ledger.reconcile_inference(
                        number,
                        input_tokens=usage["input_tokens"],
                        output_tokens=usage["output_tokens"],
                    )
                except BudgetExceeded:
                    accounting["accounting_status"] = "overrun"
                else:
                    accounting["accounting_status"] = "settled"
            else:
                accounting["accounting_status"] = "not_applicable"

        with self._failure_diagnostics(number, scope, accounting):
            credential = self.credentials()
            if credential.endpoint not in (
                "https://api.openai.com/v1/responses",
                "https://chatgpt.com/backend-api/codex/responses",
                "https://integrate.api.nvidia.com/v1/responses",
            ) and not (
                self.wire_adapter is not None and credential.endpoint == self.wire_adapter.endpoint
            ):
                raise RelayError("unapproved provider origin")
            headers = {"Content-Type": "application/json", **credential.headers}
            if self.request_output_bound is not None:
                accounting["billing_basis"] = (
                    "subscription"
                    if credential.endpoint.startswith("https://chatgpt.com/")
                    else "api"
                )
            if lite and self.wire_adapter is None:
                # Preserve namespace/call IDs and internal reasoning metadata exactly as the pinned
                # client sent them. Lite needs its protocol header even on the Responses endpoint.
                headers["X-OpenAI-Internal-Codex-Responses-Lite"] = "true"
            handler.close_connection = True
            with self._provider_client(number) as client:
                with client.stream(
                    "POST", credential.endpoint, content=forwarded, headers=headers
                ) as response:
                    if response.status_code != 200:
                        self._record(
                            {
                                "event": "provider_failure",
                                "id": number,
                                "status": response.status_code,
                                "at": time.time(),
                                "observed_monotonic_ns": time.monotonic_ns(),
                            }
                        )
                        raise RelayError("provider request failed")
                    result, terminal, created_id, total, active = None, None, None, 0, False
                    proof = StreamProof(
                        model=self.model,
                        allow_tools=self.allow_tools and not compaction,
                        tools=tools,
                    )
                    with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024) as buffered:
                        response_lines = (
                            self.wire_adapter.lines(response)
                            if self.wire_adapter
                            else response.iter_lines()
                        )
                        for line in response_lines:
                            encoded = (line + "\n").encode()
                            total += len(encoded)
                            if (
                                total > MAX_RESPONSE_BYTES
                                or (self.closed.is_set() and not self._handoff_allowed(number))
                                or time.time()
                                >= (
                                    self._handoff_deadline
                                    if self._handoff_deadline is not None
                                    else self.deadline()
                                )
                            ):
                                raise RelayError("inference response expired or exceeded its bound")
                            buffered.write(encoded)
                            # SSE field syntax allows an optional space after the colon. The
                            # Alibaba token-plan gateway writes "data:{...}" while OpenAI
                            # writes "data: {...}"; requiring the space rejected every line of
                            # a structurally valid stream as invalid_provider_stream.
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].lstrip()
                            if not payload or payload == "[DONE]":
                                continue
                            event = json.loads(payload)
                            if not isinstance(event, Mapping):
                                raise RelayError("provider event is not an object")
                            kind = event.get("type", "")
                            held = event.get("response")
                            if terminal is not None:
                                raise RelayError("provider sent data after terminal failure")
                            if isinstance(held, Mapping) and held.get("model") != self.model:
                                # Provider may return model names with prefixes (e.g. "private/")
                                # or different version infixes. Compare by model family.
                                expected_stripped = self.model.removeprefix("private/").removeprefix("nvidia/")
                                returned_stripped = held["model"].removeprefix("private/").removeprefix("nvidia/")
                                if expected_stripped != returned_stripped:
                                    expected_family = "-".join(expected_stripped.split("-")[:3])
                                    returned_family = "-".join(returned_stripped.split("-")[:3])
                                    if expected_family != returned_family:
                                        raise RelayError("observed provider model differs from policy")
                            if kind == "response.created":
                                if (
                                    created_id is not None
                                    or not isinstance(held, Mapping)
                                    or not isinstance(held.get("id"), str)
                                    or not held["id"]
                                ):
                                    raise RelayError("invalid provider creation identity")
                                created_id = held["id"]
                            if kind in ("response.failed", "response.incomplete"):
                                if result is not None:
                                    raise RelayError("provider failed after completion")
                                usage = terminal_usage(
                                    event, model=self.model, created_id=created_id
                                )
                                preserve_usage(held, usage)
                                if kind == "response.incomplete":
                                    details = (
                                        held.get("incomplete_details")
                                        if isinstance(held, Mapping)
                                        else None
                                    )
                                    reason = (
                                        details.get("reason")
                                        if isinstance(details, Mapping)
                                        else None
                                    )
                                    if reason in ("max_output_tokens", "content_filter"):
                                        # Provider completed generation up to a declared limit —
                                        # treat as successful completion, not a terminal failure.
                                        result = dict(held)
                                        result["status"] = "completed"
                                        continue
                                terminal = event
                                continue
                            proof.feed(event)
                            if kind == "response.created" and not compaction:
                                with self._lock:
                                    self.provider_admission = dict(
                                        request_id=number,
                                        response_id=created_id,
                                        thread_id=scope.get("thread_id")
                                        if isinstance(scope, dict)
                                        else None,
                                        at=time.time(),
                                        transport_classification=self.transport_classification,
                                    )
                            if not active and (
                                kind in ("response.created", "response.output_item.added")
                                or kind.endswith(".delta")
                            ):
                                active = True
                                self._notify_actor(number, self.on_progress)
                            if kind == "error":
                                import re  # bounded host-only fields; never raw payloads

                                data = event.get("error")
                                if not isinstance(data, Mapping):
                                    data = event
                                code, error_type = data.get("code"), data.get("type")
                                allowed_codes = {
                                    "server_error",
                                    "rate_limit_exceeded",
                                    "insufficient_quota",
                                    "context_length_exceeded",
                                    "invalid_request_error",
                                    "model_not_found",
                                    "content_filter",
                                }
                                allowed_types = {
                                    "server_error",
                                    "rate_limit_error",
                                    "invalid_request_error",
                                    "insufficient_quota",
                                }
                                self._record(
                                    dict(
                                        event="upstream_sse_error",
                                        id=number,
                                        scope=scope,
                                        at=time.time(),
                                        observed_monotonic_ns=time.monotonic_ns(),
                                        upstream_code=code
                                        if type(code) is str and code in allowed_codes
                                        else "other",
                                        upstream_type=error_type
                                        if type(error_type) is str and error_type in allowed_types
                                        else "other",
                                        created_response_id=created_id
                                        if type(created_id) is str
                                        and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", created_id)
                                        else None,
                                        usage_known=False,
                                        transport_classification=self.transport_classification,
                                    )
                                )
                                raise RelayError("provider did not complete inference")
                            if kind == "response.completed":
                                if result is not None or not isinstance(held, Mapping):
                                    raise RelayError("invalid or duplicate provider completion")
                                result = held
                                usage = validate_response(
                                    result,
                                    model=self.model,
                                    allow_tools=self.allow_tools and not compaction,
                                    tools=tools,
                                )
                                preserve_usage(result, usage)
                        if terminal is not None:
                            usage = accounting["usage"]
                            failed = terminal["response"]
                            details = failed.get("incomplete_details")
                            reason = details.get("reason") if isinstance(details, Mapping) else None
                            reason = (
                                reason
                                if reason in ("max_output_tokens", "content_filter")
                                else "other"
                            )
                            self._record(
                                dict(
                                    event="terminal_failure",
                                    id=number,
                                    at=time.time(),
                                    observed_monotonic_ns=time.monotonic_ns(),
                                    scope=scope,
                                    actual_model=self.model,
                                    response_id=failed["id"],
                                    created_response_id=created_id,
                                    status=failed["status"],
                                    reason=reason,
                                    usage=usage,
                                    usage_known=True,
                                    settlement_only=self._handoff_deadline is not None,
                                    accounting_status=accounting["accounting_status"],
                                    budget_snapshot=budget_snapshot,
                                    base_instructions=base_instructions,
                                    compaction_prompt=compaction_prompt,
                                    compaction_kind=compaction_kind,
                                    native_compaction_item_id=compaction_item,
                                    transport_classification=self.transport_classification,
                                )
                            )
                            self._notify_actor(number, self.on_terminal_failure, scope)
                            raise ProviderTerminalError(
                                "provider returned a verified terminal failure"
                            )
                        if result is None:
                            raise RelayError("provider stream ended without completion evidence")
                        usage = accounting["usage"]
                        if accounting["accounting_status"] == "overrun":
                            raise BudgetExceeded("actual provider overrun recorded")
                        # Native proof requires authoritative completion before any response byte.
                        # Keep callback/journal classification atomic with durable handoff arming.
                        with self._delivery_lock:
                            self._notify_actor(
                                number, self.on_response, result["model"], usage, compaction
                            )
                            self._record(
                                {
                                    "event": "completed",
                                    "id": number,
                                    "at": time.time(),
                                    "observed_monotonic_ns": time.monotonic_ns(),
                                    "actual_model": result["model"],
                                    "usage": usage,
                                    **(
                                        {"billing_basis": accounting.get("billing_basis")}
                                        if self.request_output_bound is not None
                                        else {}
                                    ),
                                    "settlement_only": self._handoff_deadline is not None,
                                    "budget_snapshot": budget_snapshot,
                                    "base_instructions": base_instructions,
                                    "compaction_prompt": compaction_prompt,
                                    "tools_sha256": tools_sha,
                                    "scope": scope,
                                    "compaction_kind": compaction_kind,
                                    "native_compaction_item_id": compaction_item,
                                    "transport_classification": self.transport_classification,
                                    "response_id": result.get("id"),
                                    "executables": [
                                        {
                                            key: item.get(key)
                                            for key in (
                                                "id",
                                                "call_id",
                                                "type",
                                                "name",
                                                "namespace",
                                                "input"
                                                if item["type"] == "custom_tool_call"
                                                else "arguments",
                                            )
                                        }
                                        for item in result["output"]
                                        if item.get("type") in ("function_call", "custom_tool_call")
                                    ],
                                }
                            )
                        try:
                            self._deliver_response(number, handler, buffered)
                        except (OSError, ValueError):
                            if self._handoff_deadline is None:
                                raise
                        with self._delivery_lock:
                            if number in self._handoff_ids:
                                self._record(
                                    dict(
                                        event="handoff_discarded",
                                        id=number,
                                        at=time.time(),
                                        observed_monotonic_ns=time.monotonic_ns(),
                                        scope=scope,
                                        response_id=result["id"],
                                    )
                                )
                            self._undelivered.discard(number)
                        handler.close_connection = True
