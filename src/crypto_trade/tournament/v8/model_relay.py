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

from crypto_trade.tournament.v8.host_server import BoundedUnixServer

MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
TRANSPORT_PATH = "/opt/t8/transport.py"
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


class RelayError(RuntimeError):
    """A relay request or its authority cannot be verified."""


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
            "originator": "top40-v8",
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
    if result.get("model") != model or result.get("status") != "completed":
        raise RelayError("provider did not complete under the frozen model")
    reasoning = result.get("reasoning")
    if isinstance(reasoning, Mapping) and reasoning.get("effort", "max") != "max":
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
    ):
        self.path, self.ledger = Path(path), Path(ledger)
        self.model, self.effort = model, effort
        self.deadline, self.credentials = deadline, credentials
        self.allow_tools, self.client_factory = allow_tools, client_factory
        self.expected_tools_sha = expected_tools_sha
        self.on_request = None
        self.on_progress = None
        self.on_response = None
        self.authorize_compaction = None
        self.capability = secrets.token_urlsafe(32)
        self.root_pid: int | None = None
        self.transport_pid: int | None = None
        self.closed = threading.Event()
        self.owned_services = []
        self._lock = threading.Lock()
        self._clients = set()
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                try:
                    relay._request(self)
                except (RelayError, OSError, ValueError, httpx.HTTPError):
                    # No upstream exception or header can disclose authentication to the team.
                    with contextlib.suppress(OSError):
                        self.send_error(503, "V8 model relay refused or temporarily unavailable")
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
            clients = tuple(self._clients)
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
    def _provider_client(self):
        with self.client_factory(
            trust_env=False, timeout=httpx.Timeout(30.0, read=1800.0)
        ) as client:
            with self._lock:
                if self.closed.is_set():
                    raise RelayError("segment ended before provider connection")
                self._clients.add(client)
            try:
                yield client
            finally:
                with self._lock:
                    self._clients.discard(client)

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
        runtime_tools, _ = request_inventory(body)
        compaction = False
        if not runtime_tools and self.allow_tools:
            if self.authorize_compaction is None or not self.authorize_compaction(body):
                raise RelayError("a no-tool compaction request has no scoped RPC authority")
            compaction = True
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
        if self.on_request is not None:
            self.on_request(runtime_tools, tools, tools_sha, compaction)
        forwarded = json.dumps(
            body, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).encode()
        number = secrets.token_hex(16)
        self._record(
            {
                "event": "request",
                "id": number,
                "at": time.time(),
                "model": self.model,
                "effort": self.effort,
                "tools_sha256": tools_sha,
                "body_sha256": hashlib.sha256(raw).hexdigest(),
                "forwarded_sha256": hashlib.sha256(forwarded).hexdigest(),
                "compaction": compaction,
            }
        )
        credential = self.credentials()
        if credential.endpoint not in (
            "https://api.openai.com/v1/responses",
            "https://chatgpt.com/backend-api/codex/responses",
        ):
            raise RelayError("unapproved provider origin")
        headers = {"Content-Type": "application/json", **credential.headers}
        if lite:
            # Preserve namespace/call IDs and internal reasoning metadata exactly as the pinned
            # client sent them. Lite needs its protocol header even on the Responses endpoint.
            headers["X-OpenAI-Internal-Codex-Responses-Lite"] = "true"
        handler.close_connection = True
        with self._provider_client() as client:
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
                        }
                    )
                    raise RelayError("provider request failed")
                result, total, active = None, 0, False
                proof = StreamProof(
                    model=self.model, allow_tools=self.allow_tools and not compaction, tools=tools
                )
                with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024) as buffered:
                    for line in response.iter_lines():
                        encoded = (line + "\n").encode()
                        total += len(encoded)
                        if (
                            total > MAX_RESPONSE_BYTES
                            or self.closed.is_set()
                            or time.time() >= self.deadline()
                        ):
                            raise RelayError("inference response expired or exceeded its bound")
                        buffered.write(encoded)
                        if not line.startswith("data: ") or line == "data: [DONE]":
                            continue
                        event = json.loads(line[6:])
                        if not isinstance(event, Mapping):
                            raise RelayError("provider event is not an object")
                        proof.feed(event)
                        kind = event.get("type", "")
                        held = event.get("response")
                        if isinstance(held, Mapping) and held.get("model") != self.model:
                            raise RelayError("observed provider model differs from policy")
                        if not active and (
                            kind in ("response.created", "response.output_item.added")
                            or kind.endswith(".delta")
                        ):
                            active = True
                            if self.on_progress is not None:
                                self.on_progress()
                        if kind in ("error", "response.failed", "response.incomplete"):
                            raise RelayError("provider did not complete inference")
                        if kind == "response.completed":
                            if result is not None or not isinstance(held, Mapping):
                                raise RelayError("invalid or duplicate provider completion")
                            result = held
                    if result is None:
                        raise RelayError("provider stream ended without completion evidence")
                    usage = validate_response(
                        result,
                        model=self.model,
                        allow_tools=self.allow_tools and not compaction,
                        tools=tools,
                    )
                    if self.on_response is not None:
                        self.on_response(result["model"], usage, compaction)
                    self._record(
                        {
                            "event": "completed",
                            "id": number,
                            "at": time.time(),
                            "actual_model": result["model"],
                            "usage": usage,
                            "tools_sha256": tools_sha,
                        }
                    )
                    # No executable response reaches the CLI before provider/model attestation.
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.send_header("Connection", "close")
                    handler.end_headers()
                    buffered.seek(0)
                    while chunk := buffered.read(64 * 1024):
                        handler.wfile.write(chunk)
                    handler.wfile.flush()
                    handler.close_connection = True
