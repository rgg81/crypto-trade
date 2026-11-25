"""Canonical organizer events produced by the checked Codex RPC adapter.

These are tournament events, not a claim that Codex emits a Claude-compatible wire stream.
All startup fields, including explicit reasoning effort, require positive runtime evidence.
"""

from __future__ import annotations

import dataclasses
import json
import math
from collections.abc import Iterable, Mapping
from typing import Any

from crypto_trade.tournament.v9.jail import JAIL_LANE
from crypto_trade.tournament.v9.policy import Policy

NO_RESULT = "no_result"
SYNTHETIC_MODELS = frozenset({"<synthetic>"})
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EXPECTED_PERMISSION_MODE = "never"
TEAM_AGENTS = ("researcher", "engineer")
INIT_LIST_FIELDS = ("tools", "agents", "skills", "plugins", "mcp_servers")
ROLE_TOOLS = {
    "researcher": ("exec_command", "write_stdin"),
    "engineer": ("exec_command", "write_stdin"),
    "organizer": (),
}
ROLE_SUBAGENTS = {"researcher": (), "engineer": (), "organizer": ()}
# These are observed in the qualified Code Mode registry. Empty MCP configuration is checked
# separately; its resource introspection helpers have no connected server to access.
OPTIONAL_TOOLS = frozenset(
    {
        "exec",
        "wait",
        "write_stdin",
        "list_mcp_resource_templates",
        "list_mcp_resources",
        "read_mcp_resource",
        "clock__curr_time",
    }
)
AGENT_TOOL_NAMES = frozenset({"spawn_agent", "Agent", "Task"})
INIT_TOOL_ALIASES = {}
BUILTIN_PLUGINS = ()
PLUGINS_OFF = {}
UNSPECIFIED_SUBAGENT = "<unspecified>"
RESUME_PRE_INIT_KINDS = frozenset()
INFORMATIONAL_RATE_LIMIT = frozenset({"allowed", "allowed_warning"})
STALL_END_KINDS = frozenset({"assistant", "user", "result", "system/inference_progress"})


def parse_line(line: str) -> dict | None:
    """One stream-json line as a dict, or ``None`` for a blank line or anything not an event."""

    text = line.strip()
    if not text:
        return None
    try:
        event = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        return None
    return event


def event_kind(event: Mapping) -> str:
    """``system/<subtype>`` for system events, the ``type`` otherwise."""

    kind = event.get("type")
    if kind == "system":
        return f"system/{event.get('subtype') or ''}"
    return kind if isinstance(kind, str) else ""


def _names(items: list) -> tuple[str, ...]:
    """Names from a list of strings or ``{name: ...}`` objects. An entry without a name is kept
    as its JSON text: an unparseable plugin is still a plugin, and the gate must see it."""

    names: list[str] = []
    for item in items:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
            names.append(item["name"])
        else:
            names.append(json.dumps(item, sort_keys=True, default=str))
    return tuple(names)


def role_effort(role: str, policy: Policy) -> str:
    """The effort the policy gives ``role`` (researcher ``max``; engineer and organizer
    ``max``), refused if it is not a level the CLI knows -- 0.163.0 silently ignores those."""

    fields = {
        "researcher": "researcher_effort",
        "engineer": "engineer_effort",
        "organizer": "organizer_effort",
    }
    if role not in fields:
        raise ValueError(f"unknown session role: {role!r}")
    effort = getattr(policy.agents, fields[role])
    if effort not in EFFORT_LEVELS:
        raise ValueError(f"policy effort for {role} is {effort!r}, not one of {EFFORT_LEVELS}")
    return effort


@dataclasses.dataclass(frozen=True)
class InitInfo:
    """What a session reported about itself in its ``system/init`` event.

    ``missing`` names every list field (:data:`INIT_LIST_FIELDS`) that was absent, null or not a
    list; such a field reads as an empty tuple here and as a failure in :func:`init_gate`.
    ``effort`` is ``None`` only when the event has no ``effort`` key; a present value that is not
    a string (``null`` included) is kept as its JSON text, so it can never pass as absent.
    """

    model: str
    tools: tuple[str, ...]
    agents: tuple[str, ...]
    skills: tuple[str, ...]
    plugins: tuple[str, ...]
    mcp_servers: tuple[str, ...]
    permission_mode: str
    version: str
    cwd: str
    effort: str | None = None
    missing: tuple[str, ...] = ()

    @classmethod
    def from_event(cls, event: Mapping) -> InitInfo:
        if event_kind(event) != "system/init":
            raise ValueError(f"not a system/init event: {event_kind(event)!r}")
        lists: dict[str, tuple[str, ...]] = {}
        missing: list[str] = []
        for field in INIT_LIST_FIELDS:
            value = event.get(field)
            if isinstance(value, list):
                lists[field] = _names(value)
            else:
                lists[field] = ()
                missing.append(field)
        if "effort" not in event:
            effort = None
        elif isinstance(event["effort"], str):
            effort = event["effort"]
        else:
            effort = json.dumps(event["effort"], sort_keys=True, default=str)
        return cls(
            model=str(event.get("model") or ""),
            permission_mode=str(event.get("permissionMode") or ""),
            version=str(event.get("codex_version") or ""),
            cwd=str(event.get("cwd") or ""),
            effort=effort,
            missing=tuple(missing),
            **lists,
        )


def init_gate(
    init: InitInfo,
    policy: Policy,
    *,
    role: str = "researcher",
    tolerated_agents: Iterable[str] = (),
    expected_cwd: str | None = JAIL_LANE,
) -> list[str]:
    """Every way ``init`` differs from what the policy allows for ``role``. Empty means pass.

    ``tolerated_agents`` exists for one documented reason: if spike S1 shows the CLI lists
    built-in agents that cannot be removed, they are named here explicitly (and denied by the
    settings). It never relaxes the requirement that the team's own agents are present.
    """

    if role not in ROLE_TOOLS:
        raise ValueError(f"unknown session role: {role!r}")
    failures = [f"{field} missing, null or not a list in system/init" for field in init.missing]
    if init.model != policy.agents.model:
        failures.append(f"model {init.model!r}, expected {policy.agents.model!r}")
    expected_effort = role_effort(role, policy)
    if init.effort != expected_effort:
        failures.append(f"effort {init.effort!r}, expected {expected_effort!r} for the {role}")
    tools = {INIT_TOOL_ALIASES.get(name, name) for name in init.tools}
    expected = set(ROLE_TOOLS[role])
    allowed = expected | (OPTIONAL_TOOLS if role != "organizer" else set())
    if tools - allowed:
        failures.append(f"unexpected tools: {sorted(tools - allowed)}")
    if expected - tools:
        failures.append(f"missing tools: {sorted(expected - tools)}")
    agents = set(init.agents)
    required = set()  # Role handoffs are runner-managed, never native spawned agents.
    if required - agents:
        failures.append(f"missing agents: {sorted(required - agents)}")
    extra = agents - required - set(tolerated_agents)
    if extra:
        failures.append(f"unexpected agents: {sorted(extra)}")
    if init.skills:
        failures.append(f"skills loaded: {sorted(init.skills)}")
    if init.plugins:
        failures.append(f"plugins loaded: {sorted(init.plugins)}")
    if init.mcp_servers:
        failures.append(f"MCP servers configured: {sorted(init.mcp_servers)}")
    if init.version != policy.agents.cli_version:
        failures.append(f"CLI version {init.version!r}, expected {policy.agents.cli_version!r}")
    if init.permission_mode != EXPECTED_PERMISSION_MODE:
        failures.append(
            f"permission mode {init.permission_mode!r}, expected {EXPECTED_PERMISSION_MODE!r} "
            "(interactive or permissive execution is forbidden)"
        )
    if expected_cwd is not None and init.cwd != expected_cwd:
        failures.append(f"cwd {init.cwd!r}, expected {expected_cwd!r}")
    return failures


def is_stall_start(event: Mapping) -> bool:
    kind = event_kind(event)
    if kind == "system/api_retry":
        return True
    if kind == "rate_limit_event":
        info = event.get("rate_limit_info")
        status = info.get("status") if isinstance(info, Mapping) else None
        return status not in INFORMATIONAL_RATE_LIMIT
    return False


@dataclasses.dataclass
class StallTracker:
    """Credited stall time: from a rate-limit rejection or API retry to the next message."""

    stalled_seconds: float = 0.0
    stalls: int = 0
    stall_started: float | None = None

    @property
    def stalled(self) -> bool:
        return self.stall_started is not None

    def feed(self, event: Mapping, now: float) -> None:
        if is_stall_start(event):
            if self.stall_started is None:
                self.stall_started = now
                self.stalls += 1
        elif event_kind(event) in STALL_END_KINDS:
            self._end(now)

    def _end(self, now: float) -> None:
        if self.stall_started is not None:
            self.stalled_seconds += max(0.0, now - self.stall_started)
            self.stall_started = None

    def open_seconds(self, now: float) -> float:
        return 0.0 if self.stall_started is None else max(0.0, now - self.stall_started)

    def close(self, now: float) -> float:
        """End an open stall at ``now`` (the process exited while stalled). Idempotent."""

        self._end(now)
        return self.stalled_seconds


def _finite(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else 0.0


@dataclasses.dataclass(frozen=True)
class SessionReceipt:
    """What one session did, as the organizer journals it."""

    exit_code: int
    subtype: str
    started: float
    ended: float
    stall_seconds: float
    models_seen: tuple[str, ...]
    tool_names: tuple[str, ...]
    cost_usd: float
    init_ok: bool
    init_failures: tuple[str, ...] = ()
    subagent_types: tuple[str, ...] = ()
    denials: tuple[str, ...] = ()
    stalls: int = 0
    events: int = 0
    num_turns: int = 0
    # The result's ``is_error`` flag. 0.163.0 can report a failure -- an authentication error, an
    # API error -- as ``subtype: success`` with ``is_error: true``; the runner reads it so such a
    # session never passes for an idle one (Task 29, M1).
    is_error: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Strict JSON (no NaN): the journal refuses anything else."""

        payload = dataclasses.asdict(self)
        for key, value in payload.items():
            if isinstance(value, tuple):
                payload[key] = list(value)
            elif isinstance(value, float) and not math.isfinite(value):
                payload[key] = None
        return payload

    cost_known: bool = False
    usage: dict[str, int] = dataclasses.field(default_factory=dict)


class SessionMonitor:
    """Folds a session's events, in arrival order, into its receipt.

    ``feed`` is called once per event with the time it arrived, on the clock its stalls are timed
    on (a session handle's monotonic clock, which stops while the host sleeps: R-HOST-SUSPEND);
    ``receipt`` closes any open stall at ``stall_end`` on that clock, by default ``ended``. One
    monitor per session; it is not thread-safe.
    """

    def __init__(
        self, policy: Policy, *, role: str = "researcher", tolerated_agents: Iterable[str] = ()
    ):
        if role not in ROLE_TOOLS:
            raise ValueError(f"unknown session role: {role!r}")
        self.policy = policy
        self.role = role
        self.tolerated_agents = tuple(tolerated_agents)
        self.stall = StallTracker()
        self.inits: list[InitInfo] = []
        self.init_failures: list[str] = []
        self.nested_inits = 0
        self.models: set[str] = set()
        self.tools: set[str] = set()
        self.subagent_types: set[str] = set()
        self.denials: list[str] = []
        self.result: Mapping | None = None
        self.events = 0

    def feed(self, event: Mapping, now: float) -> None:
        self.events += 1
        kind = event_kind(event)
        self.stall.feed(event, now)
        if kind == "system/init":
            if event.get("parent_tool_use_id"):
                # Gated sessions are the top-level ones; a nested init is counted, and its
                # subagent's models still reach the audit through its messages.
                self.nested_inits += 1
                return
            info = InitInfo.from_event(event)
            self.inits.append(info)
            self.init_failures.extend(
                init_gate(info, self.policy, role=self.role, tolerated_agents=self.tolerated_agents)
            )
        elif kind == "assistant":
            message = event.get("message")
            if not isinstance(message, Mapping):
                return
            model = message.get("model")
            if isinstance(model, str) and model:
                self.models.add(model)
            content = message.get("content")
            for block in content if isinstance(content, list) else ():
                if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                    continue
                name = block.get("name")
                if not isinstance(name, str):
                    continue
                self.tools.add(name)
                if name in AGENT_TOOL_NAMES:
                    arguments = block.get("input")
                    subagent = (
                        arguments.get("subagent_type") if isinstance(arguments, Mapping) else None
                    )
                    self.subagent_types.add(
                        subagent if isinstance(subagent, str) and subagent else UNSPECIFIED_SUBAGENT
                    )
        elif kind == "result":
            self.result = event
            usage = event.get("modelUsage")
            if isinstance(usage, Mapping):
                self.models.update(name for name in usage if isinstance(name, str) and name)
            for denial in event.get("permission_denials") or ():
                if isinstance(denial, Mapping) and isinstance(denial.get("tool_name"), str):
                    self.denials.append(denial["tool_name"])

    @property
    def init_ok(self) -> bool:
        return bool(self.inits) and not self.init_failures

    def receipt(
        self, *, exit_code: int, started: float, ended: float, stall_end: float | None = None
    ) -> SessionReceipt:
        stall_seconds = self.stall.close(ended if stall_end is None else stall_end)
        failures = list(self.init_failures)
        if not self.inits:
            failures.append("no system/init event was seen")
        result = self.result or {}
        if self.result is None:
            subtype = NO_RESULT
        else:
            subtype = str(result.get("subtype") or "unknown")
        turns = result.get("num_turns")
        return SessionReceipt(
            exit_code=int(exit_code),
            subtype=subtype,
            started=float(started),
            ended=float(ended),
            stall_seconds=float(stall_seconds),
            models_seen=tuple(sorted(self.models)),
            tool_names=tuple(sorted(self.tools)),
            cost_usd=_finite(result.get("total_cost_usd")),
            init_ok=bool(self.inits) and not failures,
            init_failures=tuple(failures),
            subagent_types=tuple(sorted(self.subagent_types)),
            denials=tuple(self.denials),
            stalls=self.stall.stalls,
            events=self.events,
            num_turns=turns if isinstance(turns, int) and not isinstance(turns, bool) else 0,
            is_error=result.get("is_error") is True,
            cost_known=result.get("cost_known") is True,
            usage=dict(result.get("usage") or {}),
        )


def model_violations(receipt: SessionReceipt, policy: Policy) -> list[str]:
    """Models other than the policy's that answered in this session (main or subagent)."""

    return sorted(
        model
        for model in receipt.models_seen
        if model not in SYNTHETIC_MODELS and model != policy.agents.model
    )


def audit_receipt(
    receipt: SessionReceipt, policy: Policy, *, role: str = "researcher"
) -> list[str]:
    """The after-segment audit (spec §7): init gate, models, tools and subagent types."""

    if role not in ROLE_TOOLS:
        raise ValueError(f"unknown session role: {role!r}")
    findings = [f"init gate: {failure}" for failure in receipt.init_failures]
    if not receipt.init_ok:
        findings.append("init gate did not pass")
    findings += [
        f"model {model!r} answered; only {policy.agents.model!r} is allowed"
        for model in model_violations(receipt, policy)
    ]
    allowed_tools = (
        set(ROLE_TOOLS[role])
        | (OPTIONAL_TOOLS if role != "organizer" else set())
        | (AGENT_TOOL_NAMES if "Agent" in ROLE_TOOLS[role] else set())
    )
    findings += [
        f"tool {tool!r} is outside the {role} tool set"
        for tool in receipt.tool_names
        if tool not in allowed_tools
    ]
    findings += [
        f"subagent {subagent!r} requested; only {list(ROLE_SUBAGENTS[role])} are allowed"
        for subagent in receipt.subagent_types
        if subagent not in ROLE_SUBAGENTS[role]
    ]
    return findings
