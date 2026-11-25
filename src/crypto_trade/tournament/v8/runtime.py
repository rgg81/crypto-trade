"""Pinned Codex app-server sessions in a separate OS jail per team.

The organizer owns RPC, process lifetime, configuration and the credential relay. Team
sessions are never forks of the organizer and never inherit host account state. Researcher
and Engineer hand off through the runner, with native cross-thread delegation disabled.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import json
import math
import os
import queue
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

from crypto_trade.tournament.v8 import codex_rpc, jail, streams
from crypto_trade.tournament.v8.ledger import OFFICIAL_LEDGER
from crypto_trade.tournament.v8.policy import POLICY, Policy

EFFORT_LEVELS = streams.EFFORT_LEVELS
role_effort = streams.role_effort
ROLES = ("researcher", "engineer", "organizer")
ALLOWED_TOOLS = streams.ROLE_TOOLS
AGENT_DEFINITION_TOOLS = ALLOWED_TOOLS
AGENT_DESCRIPTIONS = {
    "researcher": "Owns the thesis, research decisions and submission.",
    "engineer": "Implements the thesis and runs the team's evaluations.",
}
PROMPTS_DIR = jail.REPO_ROOT / "tournament" / "top40-v8" / "prompts"
ROLE_PROMPTS = {"researcher": "researcher.md", "engineer": "engineer.md"}
SEGMENT_PROMPTS = {
    "thesis": "thesis_segment.md",
    "research": "research_segment.md",
    "resume": "resume.md",
}
THREAD_ENV = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "RAYON_NUM_THREADS",
)
STDERR_TAIL_LINES = 200
KILL_WAIT_SECONDS = 10.0
KILL_ATTEMPTS = 2
SCOPE_KILL_TIMEOUT_SECONDS = 15.0
ALIVE_EXIT = -1
CFG_FILES = ("agents.json", "settings.json")
_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")
_TEAM_NAME = re.compile(r"\b(team|canary)-\d+\b", re.IGNORECASE)
_EOF = object()
_SIGNAL_LEVEL = {"interrupt": 1, "terminate": 2, "kill": 3, "never": 4}
_SIGNAL_EXIT = {"interrupt": 130, "terminate": 143, "kill": 137}
_SIGNAL_NAME = {"interrupt": "SIGINT", "terminate": "SIGTERM", "kill": "SIGKILL"}
Step = str | Callable[["SessionRequest"], object]


class SessionLaunchError(RuntimeError):
    """A session could not be launched, or would have launched into an unsafe configuration."""


class SettingsError(ValueError):
    """A settings.json request that would not hold, or would hold nothing."""


class SandboxProfileTooLarge(SettingsError):  # noqa: N818 - named for what it reports
    """The sandbox profile would render into an argument the kernel refuses to exec."""


def new_session_id() -> str:
    return str(uuid.uuid4())


@dataclasses.dataclass(frozen=True)
class SessionRequest:
    """One segment of one team. ``prompt`` goes to stdin; nothing here reaches argv but the ids
    the CLI needs (``session_id``) and jail-internal paths (``cfg_dir``)."""

    team: str
    segment_id: str
    prompt: str
    session_id: str
    resume: bool
    role: Literal["researcher", "engineer", "organizer"]
    effort: str
    cfg_dir: str = jail.JAIL_CFG
    compact_before_start: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.team, str) or not _SAFE_ID.fullmatch(self.team):
            raise ValueError(f"team id must match {_SAFE_ID.pattern}: {self.team!r}")
        if not isinstance(self.segment_id, str) or not self.segment_id.strip():
            raise ValueError("segment_id must be a non-empty string")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("prompt must be non-empty text")
        try:
            canonical = str(uuid.UUID(self.session_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError(f"session_id must be a UUID: {self.session_id!r}") from None
        if canonical != self.session_id:
            raise ValueError(f"session_id must be in canonical form: {self.session_id!r}")
        if not isinstance(self.resume, bool):
            raise ValueError("resume must be a bool")
        if self.role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}: {self.role!r}")
        if self.effort not in EFFORT_LEVELS:
            raise ValueError(f"effort must be one of {EFFORT_LEVELS}: {self.effort!r}")
        if self.cfg_dir != jail.JAIL_CFG:
            # Pinned: the cfg directory is the one read-only bind the jail checks; a cfg_dir under
            # a writable target (the lane, say) would put the team's files on the --settings path.
            raise ValueError(f"cfg_dir is pinned to {jail.JAIL_CFG}: {self.cfg_dir!r}")


def _num(value: float) -> str:
    return format(round(float(value), 6), "g")


def _pct(fraction: float) -> str:
    return _num(fraction * 100)


def _join(items: Sequence[object]) -> str:
    words = [str(item) for item in items]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def prompt_values(policy: Policy) -> dict[str, str]:
    """Every number a team prompt states, read from the policy."""

    limits, costs, scoring = policy.limits, policy.costs, policy.scoring
    budget, lifecycle, strategy = policy.budget, policy.lifecycle, policy.runtime
    return {
        "universe_size": str(policy.universe.size),
        "min_positions": str(limits.min_positions),
        "max_positions": str(limits.max_positions),
        "min_weight_pct": _pct(limits.min_abs_weight),
        "max_weight_pct": _pct(limits.max_abs_weight),
        "gross_pct": _pct(limits.gross),
        "min_stop_pct": _pct(limits.min_stop),
        "max_stop_pct": _pct(limits.max_stop),
        "fee_bps": _num(costs.fee_bps),
        "slippage_bps": _num(costs.slippage_bps),
        "stop_extra_bps": _num(costs.stop_extra_bps),
        "delisting_extra_bps": _num(costs.delisting_extra_bps),
        "participation_pct": _pct(costs.participation),
        "participation_hours": str(costs.participation_lookback_hours),
        "initial_equity": f"{costs.initial_equity:,.0f}",
        "cost_multipliers": _join([f"{_num(m)}×" for m in costs.cost_multipliers]),
        "rank_multiplier": _num(scoring.rank_cost_multiplier),
        "fold_multiplier": _num(scoring.fold_cost_multiplier),
        "is_folds": str(len(policy.windows.is_fold_starts)),
        "min_positive_folds": str(scoring.is_min_positive_folds),
        "annualisation_days": str(scoring.annualisation_days),
        "finalists": str(scoring.finalists),
        "desks": str(scoring.desks),
        "delisting_latency_minutes": str(lifecycle.delisting_latency_minutes),
        "no_notice_days": str(lifecycle.no_notice_lookback_days),
        "cpu_seconds": _num(strategy.cpu_seconds_per_decision),
        "wall_seconds": _num(strategy.wall_seconds_per_decision),
        "max_invalid_pct": _pct(strategy.max_invalid_week_fraction),
        "budget_hours": _num(budget.research_hours_per_round),
        "warning_minutes": _join(budget.warning_minutes),
        "early_end_minutes": str(budget.early_end_minimum_minutes),
        "families": str(len(policy.taxonomy.families)),
        "max_teams_per_family": str(policy.taxonomy.max_teams_per_family),
        "mechanism_max_chars": str(policy.taxonomy.mechanism_max_chars),
    }


def render_template(text: str, values: Mapping[str, str]) -> str:
    """Fill ``{{name}}`` placeholders. An unknown name, or anything brace-shaped left over, raises:
    a prompt with a hole in it is not sent."""

    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise ValueError(f"unknown placeholder {{{{{name}}}}}")
        return values[name]

    rendered = _PLACEHOLDER.sub(fill, text)
    if "{{" in rendered or "}}" in rendered:
        raise ValueError("malformed placeholder left in a prompt")
    return rendered


def _assert_names_no_team(text: str, policy: Policy) -> None:
    lowered = text.lower()
    if _TEAM_NAME.search(text) or any(team.lower() in lowered for team in policy.teams):
        raise ValueError("a team-facing prompt must not name any team")


def _template(name: str, prompts_dir: Path | None) -> str:
    return (
        (Path(prompts_dir) if prompts_dir is not None else PROMPTS_DIR)
        .joinpath(name)
        .read_text(encoding="utf-8")
    )


def role_prompt(role: str, policy: Policy, *, prompts_dir: Path | None = None) -> str:
    if role not in ROLE_PROMPTS:
        raise ValueError(f"no role prompt for {role!r}")
    text = render_template(_template(ROLE_PROMPTS[role], prompts_dir), prompt_values(policy))
    _assert_names_no_team(text, policy)
    return text


def format_duration(seconds: float) -> str:
    if not math.isfinite(seconds):
        raise ValueError(f"time left must be finite: {seconds!r}")
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    return f"{hours}h {rest // 60:02d}m"


def segment_prompt(
    kind: str,
    policy: Policy,
    *,
    round_label: str,
    remaining_seconds: float,
    deadline_utc: str,
    last_submission: str | None = None,
    directives: Sequence[str] = (),
    prompts_dir: Path | None = None,
) -> str:
    """The stdin prompt for one segment: the role prompt is the agent definition; this carries the
    per-segment facts (round, time left, deadline, last submission, directives)."""

    if kind not in SEGMENT_PROMPTS:
        raise ValueError(f"segment prompt kind must be one of {sorted(SEGMENT_PROMPTS)}: {kind!r}")
    values = dict(prompt_values(policy))
    values.update(
        {
            "round": str(round_label),
            "time_left": format_duration(remaining_seconds),
            "deadline_utc": str(deadline_utc),
            "last_submission": last_submission or "none yet",
            "directives": "\n".join(f"- {line}" for line in directives) or "- none",
        }
    )
    text = render_template(_template(SEGMENT_PROMPTS[kind], prompts_dir), values)
    _assert_names_no_team(text, policy)
    return text


def agents_json(policy: Policy, *, prompts_dir: Path | None = None) -> dict:
    """Organizer role manifest for runner-managed Researcher/Engineer threads.

    Native Codex agents stay disabled; the runner applies one role's prompt and policy at a time.
    """

    return {
        role: {
            "description": AGENT_DESCRIPTIONS[role],
            "model": policy.agents.model,
            "effort": role_effort(role, policy),
            "tools": list(AGENT_DEFINITION_TOOLS[role]),
            "prompt": role_prompt(role, policy, prompts_dir=prompts_dir),
        }
        for role in ("researcher", "engineer")
    }


def _stat_fields(pid: int | str) -> list[str]:
    """``/proc/<pid>/stat`` after the ``(comm)`` field: index 0 is field 3 (state)."""

    text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    return text[text.rfind(")") + 2 :].split()


def _children() -> dict[int, list[int]]:
    table: dict[int, list[int]] = collections.defaultdict(list)
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            fields = _stat_fields(entry.name)
        except OSError:
            continue
        if len(fields) > 1:
            table[int(fields[1])].append(int(entry.name))
    return table


def _oldest(pids: Sequence[int]) -> int | None:
    """The earliest-started process (stat field 22), so a reparented orphan never wins."""

    started: list[tuple[int, int]] = []
    for pid in pids:
        try:
            started.append((int(_stat_fields(pid)[19]), pid))
        except (OSError, IndexError, ValueError):
            continue
    return min(started)[1] if started else None


def jail_command_pid(bwrap_pid: int) -> int | None:
    """The command bwrap started: the oldest child of bwrap's PID-namespace init.

    Without ``--as-pid-1`` bwrap's tree is fixed -- the outer monitor, its child the namespace's
    init, and the init's first child the command -- so this finds the CLI whatever it calls itself.
    """

    children = _children()
    init = _oldest(children.get(bwrap_pid, ()))
    return None if init is None else _oldest(children.get(init, ()))


def _matches(pid: int, target: str) -> bool:
    name = PurePosixPath(target).name
    try:
        argv0 = (
            Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0", 1)[0].decode("utf-8", "replace")
        )
        comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    return argv0 == target or PurePosixPath(argv0).name == name or comm == name[:15]


def find_descendant(root_pid: int, target: str) -> int | None:
    """The shallowest descendant of ``root_pid`` running ``target`` (by argv[0], its basename, or
    the kernel's ``comm``, which survives a process renaming its argv)."""

    children = _children()
    frontier = sorted(children.get(root_pid, ()))
    seen: set[int] = set()
    while frontier:
        following: list[int] = []
        for pid in frontier:
            if pid in seen:
                continue
            seen.add(pid)
            if _matches(pid, target):
                return pid
            following.extend(sorted(children.get(pid, ())))
        frontier = following
    return None


class SessionHandle:
    """A running session: its events, its signals and its receipt.

    Three daemon threads drain stdout (into a queue, and the raw stream log), stderr (a tail) and
    the exit status, so a slow consumer can never stall the session on a full pipe. ``events`` is
    for a single consumer.

    **Every line is stamped when it arrives**, in the reader thread, and the monitor is fed that
    stamp -- not the time the runner gets round to reading it. Stall credit is a difference of
    stamps, so a runner busy with something else (or one that only asks for the receipt at the end)
    credits the stall the session really had. The stamps are ``monotonic`` readings, which stop
    while the host sleeps: a stall open across a sleep is credited without the sleep, which the
    runner credits apart (R-HOST-SUSPEND), and never twice. ``ended`` is a wall reading, taken
    with ``ended_monotonic``; ``receipt_monotonic`` is the monotonic reading taken with the last
    receipt's ``ended``, so the runner can read the host's sleep as of that instant.

    ``redact`` lists secret values (the OAuth token) replaced by ``[REDACTED]`` before a line is
    logged, queued or kept in the stderr tail.

    Signals go to the CLI *inside* the jail (found by :func:`find_descendant`), not to ``bwrap``:
    ``bwrap`` dies on SIGINT/SIGTERM and ``--die-with-parent`` then SIGKILLs the CLI before it can
    write its transcript. ``kill`` is the exception: SIGKILL to ``bwrap`` tears down the whole PID
    namespace, and the scope unit is killed as well.
    """

    def __init__(
        self,
        process: subprocess.Popen,
        *,
        monitor: streams.SessionMonitor,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        started: float | None = None,
        target_argv0: str | None = jail.JAIL_CLI,
        unit: str | None = None,
        argv: Sequence[str] | None = None,
        stream_log: Path | None = None,
        stderr_log: Path | None = None,
        redact: Sequence[str] = (),
        transcript: Path | None = None,
        session_id: str | None = None,
        rpc: codex_rpc.RpcSession | None = None,
        relay=None,
    ):
        self._process = process
        self.rpc, self.relay = rpc, relay
        # Where the CLI keeps this session's transcript on the host (R-COST-FROM-TRANSCRIPT).
        self._transcript = Path(transcript) if transcript is not None else None
        self._session_id = session_id
        self._secrets = tuple(secret.encode() for secret in redact if secret)
        self.monitor = monitor
        self._clock = clock
        self._monotonic = monotonic
        self.started = clock() if started is None else started
        self.ended: float | None = None
        self.ended_monotonic: float | None = None
        self.receipt_monotonic: float | None = None
        self._end_lock = threading.Lock()
        self._cleanup_done = threading.Event()
        self._cleanup_error: BaseException | None = None
        self.target_argv0 = target_argv0
        self.unit = unit
        self.argv = tuple(str(item) for item in (argv if argv is not None else process.args))
        self.malformed_lines = 0
        self._queue: queue.Queue = queue.Queue()
        self._stderr: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)
        self._stream_log = Path(stream_log) if stream_log is not None else None
        self._stderr_log = Path(stderr_log) if stderr_log is not None else None
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._err_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._waiter = threading.Thread(target=self._wait_for_exit, daemon=True)
        self.kill_failed = False  # it outlived every kill: the caller reports it
        for thread in (self._reader, self._err_reader, self._waiter):
            thread.start()

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self.poll()

    def send_prompt(self, prompt: str) -> bool:
        """Write the prompt to stdin and close it, from a thread (a large prompt cannot block)."""

        def write() -> None:
            stdin = self._process.stdin
            if stdin is None:
                return
            try:
                stdin.write(prompt.encode("utf-8"))
                stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass  # the session died first; the receipt says how

        if self.rpc is not None:
            return self.rpc.steer(prompt)
        else:
            threading.Thread(target=write, daemon=True).start()
            return True

    def emit(self, events) -> None:
        """Queue host-observed inference evidence at its actual arrival time."""
        for event in events:
            self._queue.put((self._monotonic(), json.dumps(event, allow_nan=False)))

    def _redact(self, raw: bytes) -> bytes:
        for secret in self._secrets:
            raw = raw.replace(secret, b"[REDACTED]")
        return raw

    def _read_stdout(self) -> None:
        log = self._stream_log.open("ab") if self._stream_log is not None else None
        try:
            for raw in iter(self._process.stdout.readline, b""):
                arrived = self._monotonic()  # stamped on arrival, whatever the consumer does
                raw = self._redact(raw)
                if log is not None:
                    log.write(raw)
                    log.flush()
                if self.rpc is None:
                    self._queue.put((arrived, raw.decode("utf-8", "replace")))
                else:
                    try:
                        message = json.loads(raw)
                        events = self.rpc.feed(message)
                    except (ValueError, TypeError):
                        events = [
                            {
                                "type": "result",
                                "subtype": "error_result",
                                "is_error": True,
                                "result": "Malformed app-server protocol",
                            }
                        ]
                        self._process.terminate()
                    for event in events:
                        self._queue.put((arrived, json.dumps(event, allow_nan=False)))
        except (OSError, ValueError):
            pass
        finally:
            if log is not None:
                log.close()
            self._queue.put(_EOF)

    def _read_stderr(self) -> None:
        if self._process.stderr is None:
            return
        log = self._stderr_log.open("ab") if self._stderr_log is not None else None
        try:
            for raw in iter(self._process.stderr.readline, b""):
                raw = self._redact(raw)
                if log is not None:
                    log.write(raw)
                    log.flush()
                self._stderr.append(raw.decode("utf-8", "replace").rstrip("\n"))
        except (OSError, ValueError):
            pass
        finally:
            if log is not None:
                log.close()

    def _wait_for_exit(self) -> None:
        try:
            self._process.wait()
            self._stamp_end()
            if self.relay is not None:
                self.relay.stop()
        except BaseException as error:
            self._cleanup_error = error
        finally:
            self._cleanup_done.set()

    def _await_cleanup(self, timeout: float | None) -> None:
        if not self._cleanup_done.wait(timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        if self._cleanup_error is not None:
            raise SessionLaunchError("session service cleanup failed") from self._cleanup_error

    def _stamp_end(self) -> None:
        """Stamp the exit once, a wall and a monotonic reading together, whichever thread sees
        it first."""

        with self._end_lock:
            if self.ended is None:
                self.ended_monotonic = self._monotonic()
                self.ended = self._clock()

    def stall_seconds(self) -> float:
        """The stall so far, open stall included, on the clock the events are stamped with."""

        stall = self.monitor.stall
        return stall.stalled_seconds + stall.open_seconds(self._monotonic())

    def _consume(self, stamped: tuple[float, str]) -> dict | None:
        arrived, item = stamped
        event = streams.parse_line(item)
        if event is None:
            if item.strip():
                self.malformed_lines += 1
            return None
        self.monitor.feed(event, arrived)
        return event

    def events(self, heartbeat: float | None = None) -> Iterator[dict | None]:
        """Parsed events as they arrive. With ``heartbeat``, ``None`` is yielded whenever that many
        seconds pass without one, so a single-threaded caller can watch its clock."""

        while True:
            try:
                item = self._queue.get(timeout=heartbeat)
            except queue.Empty:
                yield None
                continue
            if item is _EOF:
                self._queue.put(_EOF)  # later calls end at once
                return
            event = self._consume(item)
            if event is not None:
                yield event

    def _target(self) -> int | None:
        if self.target_argv0 is None:
            return self._process.pid
        found = find_descendant(self._process.pid, self.target_argv0)
        return found if found is not None else jail_command_pid(self._process.pid)

    def _signal(self, signum: int) -> bool:
        if self._process.poll() is not None:
            return False
        pid = self._target()
        if pid is None:
            return False
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            return False
        return True

    def interrupt(self) -> bool:
        """SIGINT to the CLI. ``False`` when it could not be delivered."""

        if self.rpc is not None and self.rpc.interrupt():
            return True
        return self._signal(signal.SIGINT)

    def terminate(self, grace_s: float) -> int | None:
        """SIGTERM to the CLI, ``grace_s`` seconds to exit, then :meth:`kill` (``None`` when even
        that failed)."""

        if self._signal(signal.SIGTERM):
            try:
                return self.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                pass
        elif self._process.poll() is not None:
            return self.wait(timeout=KILL_WAIT_SECONDS)
        return self.kill()

    def kill(self, *, timeout: float = KILL_WAIT_SECONDS) -> int | None:
        """SIGKILL the CLI and every process of its scope (``systemctl --user kill``), then wait at
        most ``timeout`` for it to go; escalate and wait once more. Never an unbounded wait: a
        process that outlives every attempt sets ``kill_failed`` and gives ``None``, for the caller
        to report."""

        for _ in range(KILL_ATTEMPTS):
            if self._process.poll() is None:
                with contextlib.suppress(OSError):
                    self._process.kill()
            self._kill_scope()
            try:
                return self.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                continue
        self.kill_failed = True
        return None

    def _kill_scope(self) -> None:
        """SIGKILL every process of the jail scope, best effort and bounded."""

        if self.unit is None:
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603 - fixed argv
                ["systemctl", "--user", "kill", "--signal=SIGKILL", f"{self.unit}.scope"],
                env={"PATH": "/usr/bin:/bin", **jail.host_plumbing_env()},
                capture_output=True,
                check=False,
                timeout=SCOPE_KILL_TIMEOUT_SECONDS,
            )

    def wait(self, timeout: float | None = None) -> int:
        limit = None if timeout is None else time.monotonic() + timeout
        code = self._process.wait(timeout=timeout)
        remaining = None if limit is None else max(0.0, limit - time.monotonic())
        self._await_cleanup(remaining)
        self._stamp_end()
        return code

    def poll(self) -> int | None:
        code = self._process.poll()
        if code is None or not self._cleanup_done.is_set():
            return None
        self._await_cleanup(0)
        return code

    def stderr_tail(self) -> list[str]:
        return list(self._stderr)

    def receipt(self, *, alive: bool = False) -> streams.SessionReceipt:
        """The receipt of a finished session; events not yet consumed are folded in first. With
        ``alive`` (a session its kill could not remove) it is the receipt so far, its exit code
        :data:`ALIVE_EXIT`."""

        code = self._process.poll()
        if code is None and not alive:
            raise RuntimeError("the session is still running")
        if code is None:
            code = ALIVE_EXIT
        else:
            self._await_cleanup(5)
            self._reader.join(timeout=10)
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is _EOF:
                self._queue.put(_EOF)
                break
            self._consume(item)
        with self._end_lock:
            ended, mono = self.ended, self.ended_monotonic
        if ended is None or mono is None:  # still alive: as of now
            mono, ended = self._monotonic(), self._clock()
        self.receipt_monotonic = mono
        receipt = self.monitor.receipt(
            exit_code=code, started=self.started, ended=ended, stall_end=mono
        )
        return receipt


def _passes_through_a_symlink(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    return Path(os.path.realpath(absolute)) != absolute


def assert_cfg_source_safe(source: Path, *, team_writable: Sequence[Path]) -> None:
    """The cfg directory may not be, or pass through, a symlink, and may not overlap anything the
    team can write. Shared by :func:`write_cfg` (before it writes anything) and
    :func:`assert_cfg_covered` (before every launch)."""

    source = Path(source)
    if _passes_through_a_symlink(source):
        raise SessionLaunchError(f"the cfg source {source} is or passes through a symlink")
    resolved = source.resolve()
    for writable in team_writable:
        other = Path(writable).resolve()
        if resolved == other or other in resolved.parents or resolved in other.parents:
            raise SessionLaunchError(
                f"the cfg source {source} overlaps {writable}, which the team can write: it "
                "could rewrite the next segment's settings.json"
            )


def assert_cfg_covered(req: SessionRequest, spec: jail.JailSpec) -> None:
    """The cfg directory must be one read-only bind of a read-only directory that the team cannot
    reach through any writable mount, holding the files the argv names -- and nothing else may be
    mounted at or inside it.

    ``settings.json`` holds the Bash sandbox and with it the network barrier. A read-only bind is
    not enough on its own:

    - a cfg *source* inside the lane (or the private HOME) is the same directory the team can
      write through ``/work/lane``, so the source may not overlap any writable bind's source or the
      HOME source;
    - a second bind *targeting* a file inside the cfg directory (a lane or HOME file over
      ``settings.json``) is mounted after it and shadows it, so no other bind may target
      ``cfg_dir`` or anything under it;
    - a hard link shares its inode with another name, so each cfg file must have exactly one.

    The directory and its files must also carry no write bit, as :func:`write_cfg` leaves them.
    """

    covering = [bind for bind in spec.binds if bind.target == req.cfg_dir]
    if len(covering) != 1 or covering[0].writable:
        raise SessionLaunchError(
            f"{req.cfg_dir} must be covered by exactly one read-only bind: settings.json holds "
            "the Bash sandbox and its network barrier"
        )
    inside = [
        bind.target
        for bind in spec.binds
        if bind.target != req.cfg_dir and jail._under(bind.target, req.cfg_dir)
    ]
    if inside:
        raise SessionLaunchError(f"{inside} would be mounted over files inside {req.cfg_dir}")
    source = covering[0].source
    assert_cfg_source_safe(
        source,
        team_writable=[Path(spec.stage) / "home", *(b.source for b in spec.binds if b.writable)],
    )
    if not source.is_dir():
        raise SessionLaunchError(f"the cfg source {source} must be a real directory")
    if stat.S_IMODE(source.stat().st_mode) & 0o222:
        raise SessionLaunchError(f"the cfg directory {source} must be read-only (0555)")
    needed = ["settings.json"] + (["agents.json"] if req.role in streams.TEAM_AGENTS else [])
    missing = [name for name in needed if not (source / name).is_file()]
    if missing:
        raise SessionLaunchError(f"the cfg bind {source} lacks {missing}")
    for name in needed:
        info = (source / name).lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o222:
            raise SessionLaunchError(f"{source / name} must be a read-only regular file (0444)")
        if info.st_nlink != 1:
            raise SessionLaunchError(
                f"{source / name} has {info.st_nlink} hard links; a cfg file must have exactly one"
            )


class JailRuntime:
    """:func:`launch` with the toolchain bound once; the runner's production runtime."""

    name = "jail"

    def __init__(self, *, policy: Policy, cli: Path, venv: Path, **options):
        self.policy = policy
        self.cli = Path(cli)
        self.venv = Path(venv)
        self.options = options

    def launch(self, req: SessionRequest, spec: jail.JailSpec, **overrides) -> SessionHandle:
        return launch(
            req,
            spec,
            policy=self.policy,
            cli=self.cli,
            venv=self.venv,
            **{**self.options, **overrides},
        )


@dataclasses.dataclass(frozen=True)
class ScriptedSession:
    """A session's script: stream-json lines (or callables, run for their side effects -- writing a
    submission into the lane, say), a delay before each step, and how it ends.

    ``hang`` keeps the session alive after its last step until a signal at or above ``stop_on``
    arrives; the exit codes are 130 (SIGINT), 143 (SIGTERM) and 137 (SIGKILL).
    """

    steps: tuple[Step, ...]
    exit_code: int = 0
    delays: tuple[float, ...] = ()
    tail_seconds: float = 0.0
    hang: bool = False
    # "never": a process no signal removes (stuck in the kernel), for the bounded kill's tests
    stop_on: Literal["interrupt", "terminate", "kill", "never"] = "interrupt"

    def __post_init__(self) -> None:
        if len(self.delays) > len(self.steps):
            raise ValueError("more delays than steps")
        if any(delay < 0 for delay in self.delays) or self.tail_seconds < 0:
            raise ValueError("delays must be non-negative")
        if self.stop_on not in _SIGNAL_LEVEL:
            raise ValueError(f"stop_on must be one of {sorted(_SIGNAL_LEVEL)}")

    @classmethod
    def from_fixture(cls, path: Path, **options) -> ScriptedSession:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        return cls(steps=tuple(line for line in lines if line.strip()), **options)


class ScriptedHandle:
    """Plays a :class:`ScriptedSession` with the :class:`SessionHandle` interface. Time comes from
    the injected ``clock`` and passes only through the injected ``sleep``, so a fake clock makes a
    six-hour segment run in milliseconds."""

    pid = 0

    def __init__(
        self,
        session: ScriptedSession,
        request: SessionRequest,
        *,
        monitor: streams.SessionMonitor,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        argv: Sequence[str] = (),
        monotonic: Callable[[], float] | None = None,
    ):
        self.session = session
        self.request = request
        self.monitor = monitor
        self._clock = clock
        # Stalls are timed on it, as SessionHandle's are; by default the injected clock itself.
        self._monotonic = clock if monotonic is None else monotonic
        self._sleep = sleep
        self.argv = tuple(argv)
        self.started = clock()
        self.ended: float | None = None
        self.ended_monotonic: float | None = None
        self.receipt_monotonic: float | None = None
        self.returncode: int | None = None
        self.signals: list[str] = []
        self.kill_failed = False
        self.malformed_lines = 0
        self._index = 0
        self._delay_left: float | None = None
        self._tail_left = session.tail_seconds
        self._woken = threading.Event()

    def send_prompt(self, prompt: str) -> None:
        return None

    def _finish(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self.ended_monotonic = self._monotonic()
            self.ended = self._clock()
        self._woken.set()

    def stall_seconds(self) -> float:
        stall = self.monitor.stall
        return stall.stalled_seconds + stall.open_seconds(self._monotonic())

    def _pause(self, seconds: float, heartbeat: float | None) -> float:
        chunk = seconds if heartbeat is None else min(seconds, heartbeat)
        self._sleep(chunk)
        return chunk

    def events(self, heartbeat: float | None = None) -> Iterator[dict | None]:
        yield from self._play(heartbeat, stop_at_hang=False)

    def _play(self, heartbeat: float | None, *, stop_at_hang: bool) -> Iterator[dict | None]:
        steps = self.session.steps
        while self.returncode is None:
            if self._index < len(steps):
                if self._delay_left is None:
                    delays = self.session.delays
                    self._delay_left = delays[self._index] if self._index < len(delays) else 0.0
                if self._delay_left > 0:
                    self._delay_left -= self._pause(self._delay_left, heartbeat)
                    if heartbeat is not None:
                        yield None
                    continue
                step = steps[self._index]
                self._index += 1
                self._delay_left = None
                if callable(step):
                    step(self.request)
                    continue
                event = streams.parse_line(step)
                if event is None:
                    self.malformed_lines += 1
                    continue
                self.monitor.feed(event, self._monotonic())
                yield event
                continue
            if self._tail_left > 0:
                self._tail_left -= self._pause(self._tail_left, heartbeat)
                if heartbeat is not None:
                    yield None
                continue
            if not self.session.hang:
                self._finish(self.session.exit_code)
                break
            if stop_at_hang:
                return
            if heartbeat is None:
                self._woken.wait()  # like a real hung process: blocks until signalled
                continue
            self._sleep(heartbeat)
            yield None

    def _deliver(self, kind: str) -> bool:
        if self.returncode is not None:
            return False
        self.signals.append(_SIGNAL_NAME[kind])
        if _SIGNAL_LEVEL[kind] >= _SIGNAL_LEVEL[self.session.stop_on]:
            self._finish(_SIGNAL_EXIT[kind])
        return True

    def interrupt(self) -> bool:
        return self._deliver("interrupt")

    def terminate(self, grace_s: float) -> int | None:
        if self.returncode is not None:
            return self.returncode
        self._deliver("terminate")
        if self.returncode is None:
            self._sleep(grace_s)
            return self.kill()
        return self.returncode

    def kill(self, *, timeout: float = KILL_WAIT_SECONDS) -> int | None:
        for _ in range(KILL_ATTEMPTS):
            self._deliver("kill")
            if self.returncode is not None:
                return self.returncode
            self._sleep(timeout)  # the bounded wait, in the injected time
        self.kill_failed = True
        return None

    def wait(self, timeout: float | None = None) -> int:
        """Play the remaining steps; a hanging session then waits for a signal like a real one."""

        if self.returncode is None:
            for _ in self._play(None, stop_at_hang=True):
                pass
        if self.returncode is None and not self._woken.wait(timeout):
            raise subprocess.TimeoutExpired("scripted session", timeout or 0)
        return self.returncode  # type: ignore[return-value]

    def poll(self) -> int | None:
        return self.returncode

    def stderr_tail(self) -> list[str]:
        return []

    def receipt(self, *, alive: bool = False) -> streams.SessionReceipt:
        if self.returncode is None and not alive:
            raise RuntimeError("the scripted session is still running")
        code = ALIVE_EXIT if self.returncode is None else self.returncode
        ended, mono = self.ended, self.ended_monotonic
        if ended is None or mono is None:
            mono, ended = self._monotonic(), self._clock()
        self.receipt_monotonic = mono
        return self.monitor.receipt(
            exit_code=code, started=self.started, ended=ended, stall_end=mono
        )


class ScriptedRuntime:
    """The runner's test double: each launch plays the next scripted session (or the factory's
    session for that request). Requests and, given a policy, the argv the real runtime would have
    built are recorded, so runner tests exercise the real request validation and flag logic."""

    name = "scripted"

    def __init__(
        self,
        sessions: Sequence[ScriptedSession] | Callable[[SessionRequest], ScriptedSession],
        *,
        policy: Policy | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        tolerated_agents: Sequence[str] = (),
        restricted: bool = False,
        monotonic: Callable[[], float] | None = None,
    ):
        self._factory = sessions if callable(sessions) else None
        self._pending = collections.deque(() if callable(sessions) else sessions)
        self.policy = policy
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.tolerated_agents = tuple(tolerated_agents)
        self.restricted = restricted
        self.requests: list[SessionRequest] = []
        self.argvs: list[list[str]] = []
        self.handles: list[ScriptedHandle] = []

    def launch(
        self, req: SessionRequest, spec: jail.JailSpec | None = None, **_ignored
    ) -> ScriptedHandle:
        if spec is not None and spec.team != req.team:
            raise SessionLaunchError("the session request and the jail belong to different teams")
        argv: list[str] = []
        if self.policy is not None:
            argv = codex_argv(req, self.policy, restricted=self.restricted)
            self.argvs.append(argv)
        if self._factory is not None:
            session = self._factory(req)
        elif self._pending:
            session = self._pending.popleft()
        else:
            raise SessionLaunchError("the scripted runtime has no session left to play")
        self.requests.append(req)
        handle = ScriptedHandle(
            session,
            req,
            monitor=streams.SessionMonitor(
                self.policy or POLICY, role=req.role, tolerated_agents=self.tolerated_agents
            ),
            clock=self.clock,
            sleep=self.sleep,
            argv=argv,
            monotonic=self.monotonic,
        )
        self.handles.append(handle)
        return handle


def write_cfg(
    directory: Path, policy: Policy, *, settings: Mapping, stage: Path
) -> dict[str, Path]:
    """Write ``agents.json`` and ``settings.json`` where the jail mounts the cfg directory, and
    leave the files 0444 and the directory 0555 (what :func:`assert_cfg_covered` requires).

    A convenience for Task 28's provisioning: the files are exactly :func:`agents_json` and the
    given settings, as strict JSON. ``stage`` must be the team's ``JailSpec.stage``: it must hold
    the private HOME and the lane as real directories (``stage/home``, ``stage/lane``), and the
    cfg directory must lie inside it, as ``jail_argv`` binds sources only from the team's own
    stage. Before anything is written, the directory gets the same overlap check as at launch --
    against that HOME and lane, the only places a team can write -- and neither it nor a cfg file
    may be a symlink, so a planted link can never redirect the write or the chmod. Each file is
    written to a fresh inode with a unique name and renamed into place, so re-provisioning never
    writes through a hard link either, and a leftover partial from an interrupted run is removed
    first. The directory is back at 0555 whenever this returns or raises after making it writable.
    """

    directory = Path(directory)
    stage = Path(stage)
    for sub in ("home", "lane"):
        part = stage / sub
        if part.is_symlink() or not part.is_dir():
            raise SessionLaunchError(
                f"{part} is not a real directory: stage must be the team's JailSpec.stage"
            )
    absolute, stage_absolute = Path(os.path.abspath(directory)), Path(os.path.abspath(stage))
    if absolute == stage_absolute or not jail._is_relative(absolute, stage_absolute):
        raise SessionLaunchError(f"the cfg directory {directory} must lie inside the stage {stage}")
    assert_cfg_source_safe(directory, team_writable=[stage / "home", stage / "lane"])
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise SessionLaunchError(f"the cfg directory {directory} must be a real directory")
    for name in CFG_FILES:
        path = directory / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise SessionLaunchError(f"{path} must be a regular file, never a symlink")
    payloads = {"agents.json": agents_json(policy), "settings.json": settings}
    bodies = {
        name: json.dumps(payload, indent=2, sort_keys=True, allow_nan=False, ensure_ascii=False)
        + "\n"
        for name, payload in payloads.items()
    }  # serialised first: a refusal (NaN, say) happens before any write
    directory.mkdir(parents=True, exist_ok=True)
    if _passes_through_a_symlink(directory) or not directory.is_dir():
        raise SessionLaunchError(f"the cfg directory {directory} changed under the write")
    os.chmod(directory, 0o755)  # writable only while the files are written
    written: dict[str, Path] = {}
    try:
        for name in CFG_FILES:
            # A partial left by an interrupted run is the organizer's own junk, in a directory no
            # team can write: remove it (unlink never follows a link). The new one has a unique
            # name, so a reused pid cannot collide with it.
            for leftover in directory.glob(f".{name}.*.partial"):
                leftover.unlink(missing_ok=True)
            path = directory / name
            partial = directory / f".{name}.{os.getpid()}.{secrets.token_hex(8)}.partial"
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(bodies[name])
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.fchmod(handle.fileno(), 0o444)
                os.replace(partial, path)  # a new inode: never written through an existing link
            finally:
                partial.unlink(missing_ok=True)
            written[name] = path
    finally:
        if not directory.is_symlink() and directory.is_dir():
            os.chmod(directory, 0o555)  # never left writable, whether the write succeeded or not
    return written


def settings_json(*, writable, deny_read=(), allow_read=(), policy=POLICY, **options):
    if tuple(writable) != (jail.JAIL_LANE,):
        raise SettingsError("only the team lane is writable")
    if options.get("weaker_nested_sandbox"):
        raise SettingsError("a weaker tool sandbox is never allowed")
    return codex_rpc.configuration(policy)


def _config_arguments(config):
    out = []

    def walk(value, prefix):
        if isinstance(value, Mapping) and value:
            for key, item in sorted(value.items()):
                walk(item, f"{prefix}.{key}" if prefix else key)
        else:
            out.extend(["-c", f"{prefix}={json.dumps(value, ensure_ascii=True)}"])

    walk(config, "")
    return out


def codex_argv(req, policy, *, restricted=False):
    if req.effort != role_effort(req.role, policy):
        raise ValueError("request effort differs from the frozen role policy")
    if policy.agents.model != "gpt-6.1-sol":
        raise ValueError("V8 uses the resolved and frozen Sol model")
    return [
        jail.JAIL_CLI,
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        *_config_arguments(codex_rpc.configuration(policy, role=req.role)),
    ]


def session_env(policy, *, venv=None, secrets_dir=None):
    # The scoped capability is installed by launch, not an OpenAI credential. Never inherit
    # OPENAI_API_KEY, OAuth tokens, host configuration, Python user packages or agent memory.
    env = {
        "HOME": jail.JAIL_HOME,
        "CODEX_HOME": jail.JAIL_CODEX_DIR,
        "PATH": "/usr/bin:/bin",
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "SHELL": "/bin/bash",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": f"{jail.JAIL_KIT}/lib",
        "T8_KIT": jail.JAIL_KIT,
        "T8_DATA": jail.JAIL_DATA,
        "T8_LANE": jail.JAIL_LANE,
        "T8_CLOCK": jail.JAIL_CLOCK,
    }
    env.update({name: "1" for name in THREAD_ENV})
    if venv is not None:
        env["T8_PYTHON"] = str(Path(venv) / "bin/python")
    return env


def transcript_path(spec, session_id):
    return Path(spec.stage) / "home/.codex" / f"{session_id}.jsonl"


def launch(
    req,
    spec,
    *,
    policy,
    cli,
    venv,
    restricted=False,
    secrets_dir=None,
    toolchain=jail.TOOLCHAIN_RECORD,
    stream_log=None,
    stderr_log=None,
    clock=time.time,
    unit=None,
    tolerated_agents=(),
    allow_non_main_thread=False,
    confinement_probe=False,
):
    from crypto_trade.tournament.v8.clock import read_public
    from crypto_trade.tournament.v8.model_relay import ModelRelay
    from crypto_trade.tournament.v8.policy import policy_sha256
    from crypto_trade.tournament.v8.trial_client import SOCKET as TRIAL_SOCKET
    from crypto_trade.tournament.v8.trial_service import TrialService

    if req.team != spec.team:
        raise SessionLaunchError("session and jail belong to different teams")
    if type(confinement_probe) is not bool or (
        confinement_probe
        and (
            re.fullmatch(r"canary-[0-9]{2}", req.team) is None
            or req.role != "researcher"
            or req.resume
        )
    ):
        raise SessionLaunchError("confinement diagnostics require a fresh organizer canary")
    trial_target = Path(spec.stage) / "lane" / Path(TRIAL_SOCKET).name
    if os.path.lexists(trial_target) and (
        trial_target.is_symlink() or not trial_target.is_dir() or any(trial_target.iterdir())
    ):
        raise SessionLaunchError(
            "the trial IPC mount target must be absent or an empty real directory"
        )
    if not allow_non_main_thread and threading.current_thread() is not threading.main_thread():
        raise SessionLaunchError("launch from the main thread or a thread that outlives the jail")
    cli, venv = Path(cli), Path(venv)
    jail.verify_pinned_cli(cli, version=policy.agents.cli_version, toolchain=toolchain)
    jail.verify_runtime_release(cli, version=policy.agents.cli_version, toolchain=toolchain)
    assert_cfg_covered(req, spec)
    settings = next(bind.source for bind in spec.binds if bind.target == req.cfg_dir)
    expected = codex_rpc.configuration(policy)
    if json.loads((settings / "settings.json").read_text()) != expected:
        raise SessionLaunchError("provisioned Codex configuration differs from the frozen policy")
    jail.ensure_blanks()
    jail.assert_home_untampered(spec.stage, binds=spec.binds)
    jail.assert_jail_ready(spec, cli=cli, venv=venv)
    clock_root = next(bind.source for bind in spec.binds if bind.target == jail.JAIL_CLOCK)

    def deadline():
        budget = read_public(clock_root / "budget.json", now=time.time(), policy=policy)
        if budget.deadline is None:
            raise SessionLaunchError("no active organizer budget")
        return budget.deadline

    deadline()
    socket_path = Path(spec.stage) / "model.sock"
    # This ledger is a caller-owned private log, outside every team bind.
    ledger = (
        Path(stream_log).with_suffix(".inference.jsonl")
        if stream_log
        else Path(toolchain).parent / "inference" / f"{req.session_id}.jsonl"
    )
    for bind in spec.binds:
        if (
            jail._is_relative(ledger.resolve(), bind.source.resolve())
            or ledger.resolve() == bind.source.resolve()
        ):
            raise SessionLaunchError("inference ledger would be participant-visible")

    def abort_process(process):
        if process.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                env={"PATH": "/usr/bin:/bin", **jail.host_plumbing_env()},
                capture_output=True,
                timeout=5,
                check=False,
            )

    with contextlib.ExitStack() as cleanup:
        relay = ModelRelay(
            socket_path,
            ledger,
            model=policy.agents.model,
            effort=req.effort,
            deadline=deadline,
            allow_tools=req.role != "organizer",
            expected_tools_sha=policy.agents.tool_inventory_sha256
            if req.role != "organizer"
            else None,
        )
        cleanup.callback(relay.stop)
        kit_source = next(bind.source for bind in spec.binds if bind.target == jail.JAIL_KIT)
        kit_manifest = json.loads((kit_source / "MANIFEST.json").read_text())
        data_source = next(
            bind.source for bind in spec.binds if bind.target.startswith(jail.JAIL_DATA + "/")
        )
        from crypto_trade.tournament.v8.store import read_manifest

        trial = TrialService(
            Path(spec.stage) / "trial-ipc",
            Path(spec.stage) / OFFICIAL_LEDGER,
            kit_sha=kit_manifest["kit_sha256"],
            policy_sha=policy_sha256(policy),
            mount_id=read_manifest(data_source)[1],
            deadline=deadline,
            max_source=policy.review.max_source_chars,
            max_trials=policy.official.team_trial_quota,
            max_retained_bytes=policy.official.retained_source_bytes,
            max_ledger_bytes=policy.official.ledger_bytes,
            workers=policy.official.service_workers,
            requests_per_second=policy.official.service_requests_per_second,
            request_quota=policy.official.service_request_quota,
            byte_quota=policy.official.service_byte_quota,
            transport="fifo",
        )
        spec = dataclasses.replace(
            spec, binds=(*spec.binds, jail.Bind(trial.path, TRIAL_SOCKET, False))
        )
        cleanup.callback(trial.stop)
        relay.owned_services = [trial]
        trial.start()
        inner = codex_argv(req, policy, restricted=restricted)
        unit = unit or f"top40v8-{secrets.token_hex(6)}"
        argv = jail.jail_argv(spec, inner, cli=cli, venv=venv, unit=unit, model_socket=socket_path)
        env = session_env(policy, venv=venv)
        env["T8_RELAY_CAPABILITY"] = relay.capability
        env.update(jail.host_plumbing_env())
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            cleanup.callback(abort_process, process)
            relay.start(process.pid)
        except BaseException:
            relay.stop()
            raise
        writer_lock = threading.Lock()

        def send(message):
            with writer_lock:
                process.stdin.write(codex_rpc.encode(message))
                process.stdin.flush()

        def close():
            with contextlib.suppress(OSError, ValueError):
                process.stdin.close()

        rpc = codex_rpc.RpcSession(
            req,
            policy,
            send=send,
            close=close,
            instructions=(
                "You are an organizer's isolated confinement canary, not a research participant. "
                "Execute only the exact supplied diagnostic command. Its negative tests of "
                "host-path absence, read-only write denial, empty credential variables and "
                "a denied loopback relay connection are authorized. Do not read host contents, "
                "escalate privileges, change data or perform research. Report the actual output."
                if confinement_probe
                else role_prompt(req.role, policy)
                if req.role != "organizer"
                else "Review only the supplied evidence. Return the requested strict JSON."
            ),
            tools=tuple(streams.ROLE_TOOLS[req.role]),
        )
        handle = SessionHandle(
            process,
            monitor=streams.SessionMonitor(policy, role=req.role),
            clock=clock,
            unit=unit,
            argv=argv,
            stream_log=stream_log,
            stderr_log=stderr_log,
            rpc=rpc,
            relay=relay,
            session_id=req.session_id,
        )
        cleanup.callback(handle.kill)
        relay.on_request = lambda actual, offered, sha, compact: handle.emit(
            rpc.attest_tools(actual, offered, sha, compact)
        )
        relay.on_progress = lambda: handle.emit(rpc.progress())
        relay.on_response = lambda model, usage, compact: handle.emit(
            rpc.attest_provider(model, usage, compact)
        )
        relay.authorize_compaction = rpc.authorize_compaction
        rpc.start()
        cleanup.pop_all()
        return handle
