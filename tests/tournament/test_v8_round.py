"""Task 29: the round runner (``round.py``) and its CLI (``scripts/top40v8_round.py``).

Every runner test runs on a :class:`VirtualClock` -- wall time moves only when every runner thread
sleeps, jumping to the earliest wake-up -- with ``runtime.ScriptedRuntime`` sessions, so nothing
really sleeps and nothing launches a model process. ``HOME`` and ``STAGE_ROOT`` point into
``tmp_path``. Real-team rounds run only on the tournament journal, so those tests point
``probes.JOURNAL`` at a temporary one (the gate reads it at call time); nothing here touches the
tournament's own journal, stage map or private directory.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import importlib.util
import itertools
import json
import os
import random
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals as finals_fixtures
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import clock as budget_clock
from crypto_trade.tournament.v8 import (
    freeze_record,
    jail,
    journal,
    kit,
    kit_build,
    ledger,
    probes,
    registry,
    runtime,
    streams,
    workspace,
)
from crypto_trade.tournament.v8 import round as round_mod
from crypto_trade.tournament.v8 import thesis as thesis_mod
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.regimes import LABELS

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "top40v8_round.py"
START = 1_790_000_000.0  # the clock refuses anything outside 2000-2100
ROUND = "r1"
SALT = "5a" * 16
KIT_SHA = "a" * 64
MOUNT_ID = "b" * 64
CANARIES = tuple(f"canary-{i:02d}" for i in range(1, 6))
REAL_STAGE_ROOT = jail.STAGE_ROOT
STEP = POLICY.budget.kill_grace_seconds / (len(round_mod.KILL_SIGNALS) - 1)
SESSION_ID = "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f"
BONUS = POLICY.budget.organizer_bug_credit_minutes * 60.0
BACKOFF = round_mod.FAULT_BACKOFF_SECONDS
TOL = 0.05  # virtual seconds: a wait can land a float ulp short and take one more millisecond


# --------------------------------------------------------------------------------------------------
# virtual time


class VirtualClock:
    """The runner's :class:`Timebase` in tests. Time moves only when every participant thread is
    asleep (or waiting on an event that is not set), and then jumps to the earliest wake-up. The
    thread that builds it is a participant; so is every thread started through :meth:`thread`."""

    WATCHDOG_SECONDS = 60.0  # real seconds without virtual progress: something blocks for real
    # Virtual time no test needs: a round still going after it never ends (a session no signal
    # stops, a team never closed), and fails at once instead of spinning until a timeout.
    HORIZON_SECONDS = 2 * 86_400.0
    # Waits at one virtual instant no test makes: threads that wake again and again without time
    # moving (a loop that never sleeps for real) fail at once instead of spinning.
    SPIN_LIMIT = 100_000

    def __init__(self, start: float = START, boot: str = "boot-a"):
        self._now = float(start)
        self._horizon = float(start) + self.HORIZON_SECONDS
        self._cv = threading.Condition()
        self._participants = {threading.get_ident()}
        self._pending = 0
        self._asleep: dict[int, float] = {}
        self._events: dict[int, threading.Event | None] = {}
        self._spin = (self._now, 0)
        self._slept = 0.0  # the host's sleep so far: the wall clock ran on, the monotonic did not
        self.boot = boot

    def time(self) -> float:
        with self._cv:
            return self._now

    def monotonic(self) -> float:
        with self._cv:
            return self._now - self._slept

    def suspend(self, seconds: float) -> None:
        """The host sleeps ``seconds`` (R-HOST-SUSPEND): the wall clock jumps, the monotonic clock
        does not, and every sleeper whose wall-clock wake-up passed wakes at once."""

        with self._cv:
            self._now += float(seconds)
            self._slept += float(seconds)
            self._horizon += float(seconds)
            self._cv.notify_all()

    def boot_id(self) -> str:
        return self.boot

    def sleep(self, seconds: float) -> None:
        self._block(seconds, None)

    def wait(self, event: threading.Event, timeout: float) -> bool:
        self._block(timeout, event)
        return event.is_set()

    def advance(self, seconds: float) -> None:
        """From the test's thread, between runs: let ``seconds`` pass."""

        self.sleep(seconds)

    def thread(self, target: Callable[[], None], name: str) -> threading.Thread:
        with self._cv:
            self._pending += 1

        def body() -> None:
            me = threading.get_ident()
            with self._cv:
                self._participants.add(me)
                self._pending -= 1
            try:
                target()
            finally:
                with self._cv:
                    self._participants.discard(me)
                    self._advance()

        worker = threading.Thread(target=body, name=name, daemon=True)
        worker.start()
        return worker

    def _block(self, seconds: float, event: threading.Event | None) -> None:
        me = threading.get_ident()
        with self._cv:
            if me not in self._participants:
                raise RuntimeError("a thread the virtual clock does not know slept on it")
            target = self._now + max(0.0, float(seconds))
            if target > self._horizon:
                raise RuntimeError("virtual time ran past its horizon: something never ends")
            at, count = self._spin
            self._spin = (at, count + 1) if at == self._now else (self._now, 1)
            if self._spin[1] > self.SPIN_LIMIT:
                raise RuntimeError(
                    "virtual time spins: threads wake again and again at one instant"
                )
            self._asleep[me] = target
            self._events[me] = event
            try:
                self._advance()
                seen, since = self._now, time.monotonic()
                while self._now < target and not (event is not None and event.is_set()):
                    self._cv.wait(timeout=0.5)
                    if self._now != seen:
                        seen, since = self._now, time.monotonic()
                    elif time.monotonic() - since > self.WATCHDOG_SECONDS:
                        raise RuntimeError("virtual time stalled: a thread blocks without sleeping")
            finally:
                del self._asleep[me]
                del self._events[me]

    def _advance(self) -> None:
        if self._pending:
            return
        sleeping = {
            ident: target
            for ident, target in self._asleep.items()
            if not (self._events.get(ident) is not None and self._events[ident].is_set())
        }
        if self._participants and self._participants <= set(sleeping):
            soonest = min(sleeping[ident] for ident in self._participants)
            if soonest > self._now:
                self._now = soonest
        self._cv.notify_all()


# --------------------------------------------------------------------------------------------------
# stages, journals, witness, probe, host evidence


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home" / "someone"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(jail.SECRETS_ENV, raising=False)
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    monkeypatch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
    # every stage map and journal in use is the test's own: never the organizer's real ones
    monkeypatch.setattr(round_mod, "STAGE_MAP", tmp_path / "absent" / "stage-map.json")
    monkeypatch.setattr(round_mod, "REHEARSAL_STAGE_MAP", tmp_path / "absent" / "rehearsal.json")
    monkeypatch.setattr(round_mod, "REHEARSAL_JOURNAL", tmp_path / "absent" / "rehearsal.jsonl")
    monkeypatch.setattr(probes, "JOURNAL", tmp_path / "absent" / "journal.jsonl")
    # the priority salts: never the organizer's private store (the CLI gets --salt-dir)
    monkeypatch.setattr(round_mod, "PRIORITY_SALTS", tmp_path / "organizer" / "salts")
    assert jail.STAGE_ROOT != REAL_STAGE_ROOT
    return home


def make_stages(
    teams, *, map_path: Path, kits: dict[str, str] | None = None, mounts: dict | None = None
) -> dict[str, workspace.TeamStage]:
    """Stages as provisioning leaves them, as far as the runner reads them: the map, each
    ``stage.json``, the kit's ``MANIFEST.json``, the mount's directory, the lane."""

    stage_root = Path(jail.STAGE_ROOT)
    stage_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mapping = {}
    for team in teams:
        kit_sha = (kits or {}).get(team, KIT_SHA)
        mount_id = (mounts or {}).get(team, MOUNT_ID)
        token = secrets.token_hex(16)
        root = stage_root / token
        for sub in ("home", "cfg", "kit", "clock", f"data/is-{mount_id}"):
            (root / sub).mkdir(parents=True)
        for name in workspace.LANE_DIRS:
            (root / "lane" / name).mkdir(parents=True)
        root.chmod(0o700)
        (root / ledger.OFFICIAL_LEDGER).touch(mode=0o600)
        (root / "kit" / kit_build.MANIFEST).write_text(json.dumps({"kit_sha256": kit_sha}))
        manifest = {
            "schema": workspace.STAGE_SCHEMA,
            "token": token,
            "kit": {"kit_sha256": kit_sha},
            "mount": {"id": mount_id},
        }
        (root / workspace.STAGE_MANIFEST).write_text(json.dumps(manifest))
        mapping[token] = team
    map_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    map_path.write_text(json.dumps(mapping))
    map_path.chmod(0o600)
    return workspace.load_stages(map_path)


def new_journal(path: Path, *events: str) -> Path:
    journal.initialize(path)
    for event in events:
        journal.append(path, event, {"note": "test"})
    return path


@pytest.fixture
def rehearsal_journal(tmp_path) -> Path:
    return new_journal(tmp_path / "rehearsal" / "journal.jsonl", "rehearsal_started")


def activated_journal(tmp_path: Path, monkeypatch) -> Path:
    """The tournament journal, pointed into ``tmp_path``, with a real activation recorded and
    holding (R-ACTIVE-CHECK, Task 32): signed A1 and A2 records over a scratch checkout, under a
    test key placed at the organizer's key path."""

    path = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    key = finals_fixtures.write_key(tmp_path / "private" / "signing.key")
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", key)
    finals_fixtures.use_checkout(tmp_path / "checkout", monkeypatch)  # the checkout that runs
    journal.initialize(path)
    finals_fixtures.activate_scratch(
        tmp_path / "activation", path, generation_id="a" * 64, mount_id="b" * 64
    )
    return path


@pytest.fixture
def real_journal(tmp_path, monkeypatch) -> Path:
    """The tournament journal, pointed into ``tmp_path``, with activation A1 recorded."""

    return activated_journal(tmp_path, monkeypatch)


class Witness:
    """The witness in-process (``ledger.witness`` per team), writing ``status.json`` the way the
    CLI does. ``code`` bits 4/8/16 flag every team tampered/broken/oversized; ``down`` (or bit 1)
    is an outage: exit 1, every copy left as it was."""

    def __init__(self, stage_map: Path, out: Path, code: int = 0):
        self.stage_map, self.out, self.code = stage_map, out, code
        self.down = False
        self.calls: list[bool] = []
        self.threads: set[str] = set()

    def __call__(self, *, reverify: bool = False) -> int:
        self.calls.append(reverify)
        self.threads.add(threading.current_thread().name)
        if self.down or self.code & 1:
            return self.code | 1
        teams = {}
        for token, team in workspace.read_stage_map(self.stage_map).items():
            report = ledger.witness(
                Path(jail.STAGE_ROOT) / token / ledger.OFFICIAL_LEDGER,
                round_mod.witness_copy(self.out, team),
                reverify=reverify,
            )
            teams[team] = {"copied": report.copied}
        flags = {
            name: sorted(teams) if self.code & bit else []
            for name, bit in (("tampered", 4), ("broken", 8), ("oversized", 16))
        }
        status = {"teams": teams, "errors": {}, "at": time.time(), **flags}
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "status.json").write_text(json.dumps(status))
        return self.code


class Probe:
    """The OS probe: passes, or fails the calls listed in ``fail`` (1-based, or ``"all"``)."""

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.specs: list[jail.JailSpec] = []

    def __call__(self, spec: jail.JailSpec) -> probes.ProbeReport:
        self.specs.append(spec)
        if len(self.specs) in self.fail or "all" in self.fail:
            return probes.ProbeReport(False, {"mounts": False}, "a mount is missing")
        return probes.ProbeReport(True, {"mounts": True}, "ok")


class Evidence:
    """Host evidence: the OOM-kill counter reads ``kills`` in turn (then repeats the last); the
    scope's ``memory.events`` read ``events`` (``None``: unreadable, as a collected scope's are)
    and the kernel's OOM line for the scope is ``kernel``. The default says nothing at all."""

    def __init__(self, kills=(None,), events=None, kernel: str | None = None):
        self.kills = list(kills)
        self.events = events
        self.kernel = kernel
        self.units: list[str | None] = []

    def oom_kills(self) -> int | None:
        return self.kills.pop(0) if len(self.kills) > 1 else self.kills[0]

    def scope_events(self, unit: str | None):
        self.units.append(unit)
        return self.events

    def kernel_oom_kill(self, unit: str | None) -> str | None:
        return self.kernel


def oom_line(unit: str, constraint: str = "CONSTRAINT_NONE") -> str:
    """The kernel's OOM-kill report for a task of ``unit``'s scope, as ``dmesg`` prints it."""

    return (
        f"[ 812.4] oom-kill:constraint={constraint},nodemask=(null),cpuset=/,mems_allowed=0,"
        f"global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/"
        f"{unit}.scope,task=codex,pid=4242,uid=1000"
    )


QUIET = {"low": 0, "high": 0, "max": 0, "oom": 0, "oom_kill": 0, "oom_group_kill": 0}


@dataclasses.dataclass
class Env:
    journal: Path
    stage_map: Path
    root: Path
    witness_out: Path
    clock: VirtualClock
    stages: dict[str, workspace.TeamStage]
    witness: Witness


def make_env(tmp_path: Path, teams, journal_path: Path, **stage_options) -> Env:
    organizer = tmp_path / "organizer"
    organizer.mkdir(mode=0o700, exist_ok=True)
    stage_map = organizer / "stage-map.json"
    stages = make_stages(teams, map_path=stage_map, **stage_options)
    out = organizer / "witness"
    return Env(
        journal=journal_path,
        stage_map=stage_map,
        root=organizer / "rounds" / ROUND,
        witness_out=out,
        clock=VirtualClock(),
        stages=stages,
        witness=Witness(stage_map, out),
    )


class Recording(runtime.ScriptedRuntime):
    """ScriptedRuntime that also records each launch's jail spec, its time, and how many sessions
    were alive when it launched."""

    def launch(self, req, spec=None, **options):
        if not hasattr(self, "specs"):
            self.specs, self.alive, self.times = [], [], []
        self.alive.append(sum(1 for handle in self.handles if handle.returncode is None))
        self.specs.append(spec)
        self.times.append(self.clock())
        return super().launch(req, spec, **options)


def make_runner(
    env: Env,
    plan,
    *,
    budget: float = 3600.0,
    concurrency: int = 1,
    kind: str = "research",
    probe=None,
    resources=None,
    activation_required: bool = True,
    runtime_class=Recording,
    witness=None,
    evidence=None,
    default_probe: bool = False,
    round_id: str = ROUND,
    root: Path | None = None,
):
    made: dict[str, runtime.ScriptedRuntime] = {}

    def factory(timebase):
        made["runtime"] = runtime_class(
            plan,
            policy=POLICY,
            clock=timebase.time,
            sleep=timebase.sleep,
            monotonic=timebase.monotonic,
        )
        return made["runtime"]

    config = round_mod.RoundConfig(round_id, kind, budget, concurrency, SALT)
    runner = round_mod.RoundRunner(
        env.journal,
        env.root if root is None else root,
        config,
        runtime_factory=factory,
        clock_factory=lambda: env.clock,
        activation_required=activation_required,
        stage_map=env.stage_map,
        witness_out=env.witness_out,
        witness=witness or env.witness,
        probe=None if default_probe else (probe or Probe()),
        resources=resources or (lambda: None),
        host_evidence=evidence or Evidence(),
    )
    return runner, made


def records(path: Path, kind: str | None = None, team: str | None = None) -> list[dict]:
    out = []
    for record in journal.read(path):
        if kind is not None and record.event_type != kind:
            continue
        if team is not None and record.payload.get("team") != team:
            continue
        out.append(dict(record.payload))
    return out


def incidents(path: Path, kind: str | None = None) -> list[dict]:
    return [r for r in records(path, journal.INCIDENT) if kind is None or r["kind"] == kind]


def finals(path: Path, team: str) -> list[dict]:
    """Each receipt's final record: its re-judged verdict when there is one, else the harvest."""

    out: dict[str, dict] = {}
    for payload in records(path, "submission_received", team):
        out[payload.get("rejudged_of") or payload["receipt_sha256"]] = payload
    return list(out.values())


def account(env: Env, team: str) -> budget_clock.BudgetClock:
    return budget_clock.BudgetClock.load(env.root / "clocks" / f"{team}.json")


def net_charged(env: Env, team: str) -> float:
    clock = account(env, team)
    return sum(s.charged_s for s in clock.segments) - sum(c.seconds for c in clock.credits)


def launched_at(env: Env, team: str) -> list[float]:
    return [
        budget_clock.parse_utc(r["launched_utc"])
        for r in records(env.journal, "segment_launched", team)
    ]


# --------------------------------------------------------------------------------------------------
# sessions


def init(session_id: str, **changes) -> str:
    event = {
        "type": "system",
        "subtype": "init",
        "cwd": jail.JAIL_LANE,
        "session_id": session_id,
        "tools": list(streams.ROLE_TOOLS["researcher"]),
        "mcp_servers": [],
        "model": POLICY.agents.model,
        "permissionMode": streams.EXPECTED_PERMISSION_MODE,
        "codex_version": POLICY.agents.cli_version,
        "effort": POLICY.agents.researcher_effort,
        "agents": [],
        "skills": [],
        "plugins": [],
    }
    event.update(changes)
    return json.dumps(event)


def assistant(tool: str | None = None) -> str:
    if tool == "Bash":
        tool = "exec_command"
    content = (
        [{"type": "tool_use", "id": f"toolu_{secrets.token_hex(4)}", "name": tool, "input": {}}]
        if tool
        else [{"type": "text", "text": "thinking"}]
    )
    message = {"model": POLICY.agents.model, "content": content}
    return json.dumps({"type": "assistant", "message": message, "parent_tool_use_id": None})


def result(subtype: str = "success", **fields) -> str:
    usage = {POLICY.agents.model: {"inputTokens": 1}}
    event = {"type": "result", "subtype": subtype, "num_turns": 2, "modelUsage": usage, **fields}
    return json.dumps(event)


def rate_limited() -> str:
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}})


def scripted(timeline, **options) -> runtime.ScriptedSession:
    """A session from ``[(seconds after launch, step), ...]``."""

    times = [moment for moment, _ in timeline]
    assert times == sorted(times)
    delays = tuple(b - a for a, b in zip([0.0, *times[:-1]], times, strict=True))
    return runtime.ScriptedSession(
        steps=tuple(step for _, step in timeline), delays=delays, **options
    )


def candidate(n: int) -> tuple[str, bytes]:
    source = f"# strategy {n}\nSTRATEGY = {n}\n".encode()
    return hashlib.sha256(source).hexdigest(), source


def evaluate(
    stage,
    n: int,
    *,
    window: str = kit.FULL_WINDOW,
    status: str = "ok",
    kit_sha: str = KIT_SHA,
) -> None:
    """What the host TrialService records: a begin and its end."""

    sha, _ = candidate(n)
    book = ledger.Ledger(stage.ledger)
    ticket = book.begin(
        candidate_sha=sha,
        strategy_relpath="strategy/strategy.py",
        window=window,
        kit_sha=kit_sha,
        policy_sha=policy_sha256(),
        mount_id=MOUNT_ID,
        label=None,
    )
    book.end(ticket, status=status, metrics={"sharpe_2x": 9.9})


def _ledger_refs(stage, sha: str) -> tuple[dict, dict]:
    """The ledger references ``t8 submit`` names: the candidate's latest evaluation and its end
    (made-up ones when it was never evaluated)."""

    path = stage.ledger
    found = ({"sequence": 999, "digest": "0" * 64}, {"sequence": 1000, "digest": "0" * 64})
    if not path.exists():
        return found
    entries = ledger.Ledger(path).read()
    for begin in entries:
        if begin.kind != "begin" or begin.body["candidate_sha"] != sha:
            continue
        for end in entries:
            if end.kind == "end" and end.body["begin_sequence"] == begin.sequence:
                found = (
                    {"sequence": begin.sequence, "digest": begin.digest},
                    {"sequence": end.sequence, "digest": end.digest},
                )
    return found


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(data)
    os.replace(partial, path)


def submit(stage, n: int) -> None:
    """What ``t8 submit`` leaves: the candidate's source and the receipt, naming its evaluation
    (and metrics no one may trust)."""

    sha, source = candidate(n)
    _write(stage.lane / kit.CANDIDATES / sha / kit.STRATEGY, source)
    begin, end = _ledger_refs(stage, sha)
    receipt = {
        "schema": kit.SUBMISSION_SCHEMA,
        "candidate_sha": sha,
        "metrics": {"sharpe_2x": 99.5},
        "ledger_begin": begin,
        "ledger_end": end,
        "nonce": secrets.token_hex(4),
    }
    _write(stage.lane / kit.OUTBOX / kit.SUBMISSION, json.dumps(receipt).encode())


def done(stage) -> None:
    _write(stage.lane / kit.OUTBOX / kit.DONE, f"{time.time_ns()}\n".encode())


class Plan:
    """Each team's sessions, in launch order, built from the request (the init names its session
    id); ``default`` for any launch beyond them."""

    def __init__(self, default=None, teams: dict | None = None):
        self.default = default
        self.teams = {team: list(builders) for team, builders in (teams or {}).items()}

    def __call__(self, req: runtime.SessionRequest) -> runtime.ScriptedSession:
        queue = self.teams.get(req.team)
        if queue:
            return queue.pop(0)(req)
        if self.default is None:
            raise AssertionError(f"no session scripted for {req.team} {req.segment_id}")
        return self.default(req)


def finishing(stages, *, at: float = 600.0, submits: tuple[int, ...] = ()):
    """Works for ``at`` seconds -- evaluating and submitting each of ``submits`` -- then ``t8
    done`` and a clean end."""

    def build(req):
        stage = stages[req.team]
        timeline = [(1.0, init(req.session_id)), (5.0, assistant("exec_command"))]
        for index, n in enumerate(submits):
            moment = 60.0 * (index + 1)
            timeline += [
                (moment, lambda _r, n=n: evaluate(stage, n)),
                (moment, lambda _r, n=n: submit(stage, n)),
            ]
        timeline += [(at - 2, lambda _r: done(stage)), (at - 1, assistant()), (at, result())]
        return scripted(timeline)

    return build


def ending(*, at: float = 300.0, tools: bool = True, code: int = 0, tail: float = 0.0):
    """Ends on its own at ``at`` without ``t8 done``."""

    def build(req):
        timeline = [(1.0, init(req.session_id))]
        if tools:
            timeline.append((2.0, assistant("exec_command")))
        timeline.append((at, result()))
        return scripted(timeline, exit_code=code, tail_seconds=tail)

    return build


def crashing(*, at: float = 61.0, tail: float = 300.0):
    """Its last stream event at ``at``, then it dies ``tail`` seconds later with no result."""

    def build(req):
        return scripted(
            [(1.0, init(req.session_id)), (at, assistant("exec_command"))],
            exit_code=1,
            tail_seconds=tail,
        )

    return build


# --------------------------------------------------------------------------------------------------
# the happy path


def test_happy_path_every_team_closes(tmp_path, real_journal):
    env = make_env(tmp_path, POLICY.teams, real_journal)
    stages = env.stages
    plan = Plan(finishing(stages, at=900.0, submits=(1,)))
    runner, made = make_runner(
        env,
        plan,
        budget=round_mod.default_budget_seconds("research"),
        concurrency=POLICY.budget.concurrency,
    )
    states = runner.run()

    assert states == dict.fromkeys(POLICY.teams, round_mod.TeamState.CLOSED)
    opened = records(env.journal, "round_opened")
    assert len(opened) == 1 and opened[0]["mode"] == round_mod.ACTIVATED
    assert opened[0]["order"] == round_mod.salted_order(POLICY.teams, SALT)
    assert opened[0]["kit_sha256"] == KIT_SHA and opened[0]["mount_id"] == MOUNT_ID
    scripted_runtime = made["runtime"]
    assert len(scripted_runtime.requests) == len(POLICY.teams)
    for request in scripted_runtime.requests:
        assert not request.resume and request.role == "researcher"
        assert request.effort == POLICY.agents.researcher_effort
        assert request.prompt.startswith("# Research segment, round r1")
    # the queue fills in the salted order (the first two start together, in either order)
    assert {r.team for r in scripted_runtime.requests[:2]} == set(opened[0]["order"][:2])
    # two slots, two CPU sets, never more sessions at once than the policy allows
    assert max(scripted_runtime.alive) + 1 == POLICY.budget.concurrency == runner.peak_live
    assert {spec.cpus for spec in scripted_runtime.specs} <= set(POLICY.host.team_cpu_sets)
    for team in POLICY.teams:
        launch = records(env.journal, "segment_launched", team)[0]
        assert launch["kit_sha256"] == KIT_SHA and launch["mount_id"] == MOUNT_ID  # M9
        ended = records(env.journal, "segment_ended", team)
        assert [entry["outcome"] for entry in ended] == ["done"]
        assert ended[0]["after"]["closed_reason"] == "done"
        gate = [
            p for p in records(env.journal, "segment_probed", team) if p["probe"] == "init_gate"
        ]
        assert [p["passed"] for p in gate] == [True]
        (final,) = finals(env.journal, team)
        assert final["counts"] is True and final["confirmed"] is True
        for payload in records(env.journal, "submission_received", team):
            assert "metrics" not in payload and "99.5" not in json.dumps(payload)
        assert account(env, team).segments[0].charged_s == pytest.approx(900.0, abs=TOL)
        public = json.loads((stages[team].clock / budget_clock.PUBLIC_NAME).read_text())
        assert public["deadline_utc"] is None  # published again when the segment closed
        harvested = env.root / "harvest" / team / "candidates" / candidate(1)[0] / kit.STRATEGY
        assert harvested.read_bytes() == candidate(1)[1]
    frame = runner.status()
    assert set(frame["state"]) == {"closed"} and list(frame["submissions"]) == [1] * 15
    assert list(frame["pending"]) == [0] * 15
    assert frame["remaining_s"].iloc[0] == pytest.approx(21600.0 - 900.0, abs=TOL)
    # the witness: re-verified once at boot, then a pass every WITNESS_INTERVAL_SECONDS for as
    # long as the round ran, and one more whenever a receipt waited for it
    assert env.witness.calls[0] is True and env.witness.calls.count(True) == 1
    assert env.witness.threads == {threading.current_thread().name}  # never a slot's (M7)
    elapsed = env.clock.time() - START
    assert len(env.witness.calls) - 1 >= elapsed // round_mod.WITNESS_INTERVAL_SECONDS - 1
    assert incidents(env.journal) == []


def test_salted_order_is_stable_for_a_salt():
    teams = list(POLICY.teams)
    order = round_mod.salted_order(teams, SALT)
    assert (
        order
        == round_mod.salted_order(reversed(teams), SALT)
        == round_mod.salted_order(sorted(teams, key=lambda t: t[::-1]), SALT)
    )
    expected = sorted(
        teams, key=lambda t: hashlib.sha256(bytes.fromhex(SALT) + t.encode()).hexdigest()
    )
    assert order == expected
    assert round_mod.salted_order(teams, "a5" * 16) != order
    assert sorted(order) == sorted(teams)


def test_teams_launch_in_the_salted_order(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES, rehearsal_journal)
    runner, made = make_runner(env, Plan(finishing(env.stages, at=120.0)))
    runner.run()
    launched = [r.team for r in made["runtime"].requests]
    assert launched == round_mod.salted_order(CANARIES, SALT)
    assert records(env.journal, "round_opened")[0]["mode"] == round_mod.REHEARSAL_FLAG


# --------------------------------------------------------------------------------------------------
# stalls, crashes, gates (ruling R-CRASH-CREDIT)


def test_rate_limit_stall_is_credited_and_published_at_once(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    seen: list[dict] = []

    def read_budget(_req):
        seen.append(json.loads((stage.clock / budget_clock.PUBLIC_NAME).read_text()))

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (5.0, assistant("exec_command")),
                (100.0, rate_limited()),
                (700.0, assistant("exec_command")),  # the stall ends: 600 s
                (700.0, read_budget),
                (998.0, lambda _r: done(stage)),
                (1000.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    segment = account(env, team).segments[0]
    assert segment.cause == budget_clock.RATE_LIMIT
    assert segment.stall_s == pytest.approx(600.0, abs=TOL)
    assert segment.charged_s == pytest.approx(400.0, abs=TOL)
    # budget.json was re-published the moment the stall ended, with the deadline moved by it
    published = seen[0]
    started = segment.started
    assert budget_clock.parse_utc(published["written_utc"]) == pytest.approx(started + 700.0, abs=1)
    deadline = budget_clock.parse_utc(published["deadline_utc"])
    assert deadline == pytest.approx(started + 600.0 + 3600.0, abs=1)


def test_a_team_crash_is_charged_and_retried_after_a_backoff(tmp_path, rehearsal_journal):
    """C1: the silence before a crash stays charged; only the restart overhead (exit to relaunch,
    probe included) is uncharged, and the clock is stopped for it."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, made = make_runner(env, Plan(teams={team: [crashing(), finishing(env.stages)]}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    first, second = made["runtime"].requests
    assert not first.resume and second.resume and second.session_id == first.session_id
    assert second.prompt.startswith("# Resumed, round r1")
    ended = records(env.journal, "segment_ended", team)
    assert [entry["outcome"] for entry in ended] == ["crash", "done"]
    assert ended[0]["owed_credit"] is None
    assert records(env.journal, "credit_granted", team) == []  # nothing credited for the silence
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "crash" and fault["credited_s"] == 0.0
    assert not fault["after"]["parked"]
    assert net_charged(env, team) == pytest.approx(361.0 + 600.0, abs=TOL)
    crashed = account(env, team).segments[0].ended
    relaunched = launched_at(env, team)[1]
    assert relaunched >= crashed + BACKOFF[0] - 1  # backed off, the clock stopped
    assert account(env, team).segments[1].started >= relaunched


def test_a_crash_while_rate_limited_keeps_its_stall_credit(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def limited(req):  # rejected at 100 s, dies at 300 s still stalled
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (100.0, rate_limited()),
            ],
            exit_code=1,
            tail_seconds=200,
        )

    runner, _ = make_runner(env, Plan(teams={team: [limited, finishing(env.stages)]}))
    runner.run()
    ended = records(env.journal, "segment_ended", team)
    assert ended[0]["outcome"] == "rate_limit"
    assert ended[0]["segment"]["stall_s"] == pytest.approx(200.0, abs=TOL)
    assert records(env.journal, "credit_granted", team) == []  # the stall is the whole loss
    assert records(env.journal, "infrastructure_fault", team)[0]["kind"] == "rate_limit"


@pytest.mark.parametrize(
    ("first", "failure"),
    [
        (lambda req: init(req.session_id, model="another-model"), "model"),
        (lambda req: assistant("exec_command"), "first event"),
        (None, "no system/init"),
    ],
    ids=["foreign-model", "no-init-first", "init-timeout"],
)
def test_init_gate_failure_faults_and_retries_without_charge(
    tmp_path, rehearsal_journal, first, failure
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def refused(req):
        if first is None:  # nothing at all until well past the init timeout
            return scripted([(round_mod.INIT_TIMEOUT_SECONDS + 300.0, result())])
        return scripted([(3.0, first(req)), (60.0, assistant("exec_command"))], hang=True)

    runner, made = make_runner(env, Plan(teams={team: [refused, finishing(env.stages)]}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    one, two = made["runtime"].requests
    assert not one.resume and not two.resume and one.session_id != two.session_id
    assert made["runtime"].handles[0].signals == ["SIGKILL"]
    gate = [p for p in records(env.journal, "segment_probed", team) if p["probe"] == "init_gate"]
    assert [p["passed"] for p in gate] == [False, True]
    assert failure in " ".join(gate[0]["failures"])
    ended = records(env.journal, "segment_ended", team)
    assert ended[0]["outcome"] == "init_gate"
    clock = account(env, team)
    refused_segment = clock.segments[0]
    expected = round_mod.INIT_TIMEOUT_SECONDS if first is None else 3.0
    assert refused_segment.charged_s == pytest.approx(expected, abs=TOL)
    assert ended[0]["owed_credit"]["cause"] == budget_clock.INIT_GATE
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.INIT_GATE
    assert credit["credit"]["seconds"] == pytest.approx(refused_segment.charged_s)
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "init_gate" and not fault["after"]["parked"]
    assert net_charged(env, team) == pytest.approx(600.0, abs=TOL)  # only the good session
    assert launched_at(env, team)[1] >= refused_segment.ended + BACKOFF[0] - 1


def test_probe_failure_is_retried_and_never_charged(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    probe = Probe(fail={1})
    runner, made = make_runner(env, Plan(finishing(env.stages)), probe=probe)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    probed = [p for p in records(env.journal, "segment_probed", team) if p["probe"] == "os"]
    assert [p["passed"] for p in probed] == [False, True]
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "probe" and fault["credited_s"] == 0.0
    assert len(made["runtime"].requests) == 1 == len(account(env, team).segments)
    assert launched_at(env, team)[0] >= START + BACKOFF[0] - 1


def test_the_real_probe_failing_parks_a_team_after_its_backoff(tmp_path, rehearsal_journal):
    """The production probe (``probes.run_os_probe``), in process: this fake HOME has no jail
    toolchain, so it raises -- a probe fault with its message (M4) -- and the team is parked once
    the backoff is used up; nothing launches."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, made = make_runner(env, Plan(finishing(env.stages)), default_probe=True)
    assert runner.run() == {team: round_mod.TeamState.FAULT}
    probed = records(env.journal, "segment_probed", team)
    assert len(probed) == round_mod.FAULT_RETRIES + 1
    assert all("JailError" in p["detail"] and "venv" in p["detail"] for p in probed)
    assert made["runtime"].requests == []


def test_repeated_configuration_faults_park_a_team_never_close_it(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    broken = Probe(fail={"all"})
    runner, made = make_runner(env, Plan(finishing(env.stages)), probe=broken)
    states = runner.run()
    assert states == dict.fromkeys(env.stages, round_mod.TeamState.FAULT)
    assert made["runtime"].requests == []
    first, second = round_mod.salted_order(env.stages, SALT)
    for team in env.stages:
        faults = records(env.journal, "infrastructure_fault", team)
        assert [f["consecutive"] for f in faults] == list(range(1, round_mod.FAULT_RETRIES + 2))
        assert faults[-1]["after"]["parked"] and not faults[-2]["after"]["parked"]
        assert all(f["after"]["retry_at"] is not None for f in faults[:-1])
        assert faults[-1]["after"]["retry_at"] is None
        parked = [i for i in incidents(env.journal, "parked") if i["team"] == team]
        assert len(parked) == 1 and parked[0]["fault"] == "probe"
    # a team backing off never blocks the other: the second probed before the first was parked
    probe_order = [p["team"] for p in records(env.journal, "segment_probed")]
    last_of_first = len(probe_order) - 1 - probe_order[::-1].index(first)
    assert probe_order.index(second) < last_of_first
    assert env.clock.time() - START >= sum(BACKOFF)
    with pytest.raises(round_mod.RoundRefused, match="not CLOSED"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    # repaired: the next run tries every parked team again
    again, _ = make_runner(env, Plan(finishing(env.stages)))
    assert again.run() == dict.fromkeys(env.stages, round_mod.TeamState.CLOSED)


def test_repeated_post_launch_init_failures_park_until_a_valid_session_recovers(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def bad_init(req):
        return scripted([(1.0, init(req.session_id, effort="low"))], hang=True)

    # A healthy sentinel bounds the regression even if a broken runner retries once too often.
    plan = Plan(finishing(env.stages), teams={team: [bad_init] * (round_mod.FAULT_RETRIES + 1)})
    runner, made = make_runner(env, plan)
    assert runner.run() == {team: round_mod.TeamState.FAULT}
    faults = records(env.journal, "infrastructure_fault", team)
    expected = list(range(1, round_mod.FAULT_RETRIES + 2))
    assert [f["after"]["config_faults"] for f in faults] == expected
    assert all(f["kind"] == "init_gate" for f in faults)
    assert faults[-1]["after"]["parked"] and faults[-1]["after"]["retry_at"] is None
    assert len(made["runtime"].requests) == round_mod.FAULT_RETRIES + 1
    assert net_charged(env, team) == pytest.approx(0.0, abs=TOL)
    assert finals(env.journal, team) == []
    repaired, _ = make_runner(env, Plan(finishing(env.stages)))
    assert repaired.run() == {team: round_mod.TeamState.CLOSED}
    passed = [
        r
        for r in records(env.journal, "segment_probed", team)
        if r.get("passed") and r["probe"] == "init_gate"
    ]
    assert passed[-1]["after"]["config_faults"] == 0


def test_transient_faults_retry_with_backoff_and_never_park(tmp_path, rehearsal_journal):
    """Probe ``test_p_parking_speed``: crashes are retried for as long as it takes, after a capped
    backoff (uncharged), and never park a team."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    dies = crashing(at=5.0, tail=0.0)
    plan = Plan(teams={team: [dies] * 5 + [finishing(env.stages)]})
    runner, _ = make_runner(env, plan)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    starts = launched_at(env, team)
    ends = [s.ended for s in account(env, team).segments]
    waits = [start - end for start, end in zip(starts[1:], ends[:-1], strict=True)]
    expected = [BACKOFF[0], BACKOFF[1], BACKOFF[2], BACKOFF[2], BACKOFF[2]]
    assert [round(w) for w in waits] == [round(e) for e in expected]
    faults = records(env.journal, "infrastructure_fault", team)
    assert len(faults) == 5 and not any(f["after"]["parked"] for f in faults)
    assert incidents(env.journal, "parked") == []
    assert net_charged(env, team) == pytest.approx(5 * 5.0 + 600.0, abs=TOL)


def test_a_launcher_failure_is_an_organizer_bug_once_per_run_of_them(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    class FailsTwice(Recording):
        def launch(self, req, spec=None, **options):
            self.failed = getattr(self, "failed", 0) + 1
            if self.failed <= 2:
                raise runtime.SessionLaunchError("the pinned CLI changed")
            return super().launch(req, spec, **options)

    runner, _ = make_runner(env, Plan(finishing(env.stages)), runtime_class=FailsTwice)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    ended = records(env.journal, "segment_ended", team)
    assert [e["outcome"] for e in ended] == ["launcher", "launcher", "done"]
    faults = records(env.journal, "infrastructure_fault", team)
    assert [f["kind"] for f in faults] == ["launcher", "launcher"]
    (credit,) = records(env.journal, "credit_granted", team)  # one bug, one bonus
    assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
    assert credit["credit"]["bonus_s"] == BONUS
    assert credit["credit"]["ref"] == f"{ROUND}/{team}/s001/organizer_bug"
    assert account(env, team).peek(env.clock.time())["remaining_seconds"] == pytest.approx(
        3600.0 + BONUS - 600.0, abs=TOL
    )


def test_a_jail_spec_failure_is_a_launcher_fault_not_a_halt(
    tmp_path, rehearsal_journal, monkeypatch
):
    """M6: ``workspace.jail_spec`` raising is the organizer's jail fault, journaled and credited,
    never an exception that halts every slot."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    real = workspace.jail_spec
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise workspace.WorkspaceError("CPUs [3] are reserved for the host")
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace, "jail_spec", flaky)
    runner, _ = make_runner(env, Plan(finishing(env.stages)))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "launcher" and "reserved" in fault["detail"]
    assert fault["owed_credit"]["cause"] == budget_clock.ORGANIZER_BUG
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["bonus_s"] == BONUS and credit["credit"]["segment_id"] is None


@pytest.mark.parametrize(
    ("evidence", "outcome", "owed", "incident"),
    [
        # positive evidence: memory.events read and quiet, and the kernel's global OOM kill
        (Evidence(kills=(4, 5), events=QUIET, kernel=oom_line("x")), "organizer_kill", True, True),
        # its own MemoryMax: the scope's events show the kill (and the kernel says MEMCG)
        (
            Evidence(
                kills=(4, 5),
                events={**QUIET, "oom": 1, "oom_kill": 1},
                kernel=oom_line("x", "CONSTRAINT_MEMCG"),
            ),
            "crash",
            False,
            True,
        ),
        # a host kill as the kernel counts it -- oom_kill 1 in the scope too -- is ambiguous:
        # charged, and the raw evidence journaled for the orchestrator
        (
            Evidence(kills=(4, 5), events={**QUIET, "oom_kill": 1}, kernel=oom_line("x")),
            "crash",
            False,
            True,
        ),
        # memory.events unreadable (a collected scope): never the organizer's, however loud
        (Evidence(kills=(4, 5), events=None, kernel=oom_line("x")), "crash", False, True),
        # quiet events but no kernel line: nothing says the host did it
        (Evidence(kills=(4, 5), events=QUIET), "crash", False, True),
        (Evidence(kills=(4, 4)), "crash", False, False),  # nothing at all: the team's crash
    ],
    ids=["host-oom", "own-memorymax", "ambiguous", "unreadable", "no-kernel-line", "nothing"],
)
def test_who_killed_a_session_decides_its_credit(
    tmp_path, rehearsal_journal, evidence, outcome, owed, incident
):
    """R-OOM-SPLIT (revised, N1): ``organizer_bug`` only on positive evidence; anything less is
    the team's crash, charged, with an ``oom_kill`` incident carrying the raw evidence."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    plan = Plan(teams={team: [crashing(), finishing(env.stages)]})
    runner, _ = make_runner(env, plan, evidence=evidence)
    runner.run()
    first = records(env.journal, "segment_ended", team)[0]
    assert first["outcome"] == outcome
    credits = records(env.journal, "credit_granted", team)
    if owed:
        (credit,) = credits
        assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
        assert credit["credit"]["seconds"] == pytest.approx(300.0, abs=TOL)  # its lost work
        assert credit["credit"]["bonus_s"] == BONUS
    else:
        assert credits == []
    kills = incidents(env.journal, "oom_kill")
    if incident:
        (kill,) = kills
        assert kill["attribution"] == ("organizer" if owed else "unadjudicated")
        assert kill["scope_events"] == evidence.events and kill["kernel_line"] == evidence.kernel
        assert kill["host_oom_kills"] == [4, 5] and kill["segment_id"] == first["segment_id"]
    else:
        assert kills == []


class Timed(Evidence):
    """``memory.events`` as the scope's life gives them: ``phases`` maps seconds since the first
    read to what is read from then on (``None``: no scope, or a collected one)."""

    def __init__(self, phases, clock: VirtualClock, **options):
        super().__init__(**options)
        self.phases, self.clock, self.first = phases, clock, None

    def scope_events(self, unit):
        now = self.clock.time()
        self.first = now if self.first is None else self.first
        events = None
        for since, value in self.phases:
            if now - self.first >= since:
                events = value
        return events


@pytest.mark.parametrize(
    ("phases", "outcome"),
    [
        # readable while it ran, gone at the exit: the last read before teardown decides
        (((0.0, None), (1.0, QUIET), (360.5, None)), "organizer_kill"),
        # the read after the exit still finds the scope, and it shows the kill: ambiguous
        (((0.0, QUIET), (360.5, {**QUIET, "oom_kill": 1})), "crash"),
    ],
    ids=["collected-at-exit", "read-after-exit"],
)
def test_the_last_read_of_memory_events_before_teardown_decides(
    tmp_path, rehearsal_journal, phases, outcome
):
    """The scope's ``memory.events`` is read at the launch, at every beat and after the exit,
    while the scope stands; the last read is the evidence. (The session's last event is at
    61 s; it dies at 361 s, after the last beat at 360 s.)"""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    evidence = Timed(phases, env.clock, kills=(4, 5), kernel=oom_line("x"))
    runner, _ = make_runner(env, Plan(teams={team: [crashing(), finishing(env.stages)]}),
                            evidence=evidence)  # fmt: skip
    runner.run()
    first = records(env.journal, "segment_ended", team)[0]
    assert first["outcome"] == outcome
    (kill,) = incidents(env.journal, "oom_kill")
    assert kill["scope_events"] == [value for _, value in phases if value is not None][-1]
    assert kill["scope_events_read_utc"] is not None


def test_an_ambiguous_oom_kill_is_adjudicated_by_hand(tmp_path, rehearsal_journal):
    """The orchestrator grants ``organizer_bug`` for an ambiguous kill through a journaled repair
    (``repair --action organizer_bug``): the running runner credits it, bonus included, once."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    granted = {}

    def adjudicate(_r):
        (kill,) = incidents(env.journal, "oom_kill")
        granted.update(
            round_mod.grant_repair(
                env.journal,
                ROUND,
                team,
                reason="dmesg shows the host OOM killer took it",
                action="organizer_bug",
                segment_id=kill["segment_id"],
                seconds=120.0,
            )
        )

    def later(req):
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command")), (10.0, adjudicate)]
            + [(200.0, lambda _r: done(env.stages[team])), (201.0, result())]
        )

    evidence = Evidence(kills=(4, 5), events={**QUIET, "oom_kill": 1}, kernel=oom_line("x"))
    plan = Plan(teams={team: [crashing(), later]})
    runner, _ = make_runner(env, plan, evidence=evidence)
    runner.run()
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
    assert credit["credit"]["seconds"] == pytest.approx(120.0)
    assert credit["credit"]["bonus_s"] == BONUS
    assert granted["owed_credit"]["ref"] == credit["credit"]["ref"]
    # a second one for the same segment, more than it charged, or no seconds: refused
    segment = granted["segment_id"]
    with pytest.raises(round_mod.RoundRefused, match="already"):
        round_mod.grant_repair(
            env.journal, ROUND, team, reason="again", action="organizer_bug",
            segment_id=segment, seconds=1.0,
        )  # fmt: skip
    for bad in (None, -1.0, 1e9, float("nan"), True):
        with pytest.raises(round_mod.RoundError, match="seconds"):
            round_mod.grant_repair(
                env.journal, ROUND, team, reason="x", action="organizer_bug",
                segment_id=segment, seconds=bad,
            )  # fmt: skip
    with pytest.raises(round_mod.RoundRefused, match="no ended segment"):
        round_mod.grant_repair(
            env.journal, ROUND, team, reason="x", action="organizer_bug",
            segment_id="s999", seconds=1.0,
        )  # fmt: skip


def test_an_organizer_bug_repair_the_clock_refuses_is_an_incident(tmp_path, rehearsal_journal):
    """A repair journaled with more seconds than the clock accepts (written by hand, past the
    command's check) is an ``incident``, never a halt."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, _ = make_runner(env, Plan(teams={team: [crashing(), finishing(env.stages)]}))
    runner.run()
    ended = records(env.journal, "segment_ended", team)[0]
    ref = f"{ROUND}/{team}/{ended['segment_id']}/organizer_bug"
    journal.append(
        env.journal,
        "repair_granted",
        {
            "round_id": ROUND,
            "team": team,
            "action": "organizer_bug",
            "reason": "by hand",
            "owed_credit": round_mod._owed(
                budget_clock.ORGANIZER_BUG, 1e6, ref, ended["segment_id"]
            ),
        },
    )
    again, _ = make_runner(env, Plan(finishing(env.stages)))
    again.run()
    (refused,) = incidents(env.journal, "repair_refused")
    assert refused["ref"] == ref
    assert records(env.journal, "credit_granted", team) == []


def test_a_tampered_home_is_restored_and_the_session_charged(tmp_path, rehearsal_journal):
    """R-HOME-TAMPER: the first tampering parks nothing. It is an ``incident`` with the evidence;
    the protected paths are restored and the session launches, its time charged as always."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    codex = stage.home / ".codex"
    codex.mkdir()
    (codex / "config.toml").symlink_to(stage.lane / "x")
    (codex / "projects").mkdir()  # the team's own: never touched
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (tampered,) = incidents(env.journal, "home_tampered")
    assert tampered["team"] == team and tampered["restored"] and tampered["tampers"] == 1
    assert tampered["evidence"] == [
        {"path": ".codex/config.toml", "kind": "symlink", "target": str(stage.lane / "x")}
    ]
    assert tampered["after"]["tampers"] == 1 and "config.toml" in tampered["detail"]
    assert records(env.journal, "infrastructure_fault", team) == []
    assert incidents(env.journal, "parked") == [] and len(made["runtime"].requests) == 1
    assert not os.path.lexists(codex / "config.toml") and (codex / "projects").is_dir()
    assert net_charged(env, team) == pytest.approx(600.0, abs=TOL)  # charged as always


def test_a_third_tampering_parks_the_team_until_the_orchestrator_decides(
    tmp_path, rehearsal_journal
):
    """The third tampering in a round parks the team. No later ``run`` un-parks it (a restart is
    not a decision); the orchestrator's ``unpark`` repair does, the session kept."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def plant(_r):
        codex = stage.home / ".codex"
        codex.mkdir(exist_ok=True)
        if not os.path.lexists(codex / "config.toml"):
            (codex / "config.toml").symlink_to(stage.lane / "x")

    def tampering(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (100.0, plant),
                (300.0, result()),
            ]
        )

    plan = Plan(teams={team: [tampering] * 3 + [finishing(env.stages)]})
    runner, made = make_runner(env, plan)
    assert runner.run() == {team: round_mod.TeamState.FAULT}
    assert len(made["runtime"].requests) == 3
    tampered = incidents(env.journal, "home_tampered")
    assert [t["tampers"] for t in tampered] == [1, 2, 3] and all(t["restored"] for t in tampered)
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "tampered" and fault["after"]["parked"] and fault["credited_s"] == 0.0
    (parked,) = incidents(env.journal, "parked")
    assert parked["fault"] == "tampered" and "unpark" in parked["detail"]
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.parked and view.tampers == 3
    # a restart is not the orchestrator's decision: still parked, nothing launched
    again, made = make_runner(env, plan)
    assert again.run() == {team: round_mod.TeamState.FAULT}
    assert made["runtime"].requests == []
    round_mod.grant_repair(
        env.journal, ROUND, team, reason="the user moved ~/.codex by hand", action="unpark"
    )
    (repair,) = records(env.journal, "repair_granted", team)
    assert repair["action"] == "unpark" and repair["reason"] == "the user moved ~/.codex by hand"
    repaired, made = make_runner(env, plan)
    assert repaired.run() == {team: round_mod.TeamState.CLOSED}
    (request,) = made["runtime"].requests
    first = records(env.journal, "segment_launched", team)[0]
    assert request.resume and request.session_id == first["session_id"]  # the session kept
    assert len(incidents(env.journal, "home_tampered")) == 3


def test_restore_home_removes_only_what_the_jail_refuses(tmp_path):
    stage = tmp_path / "stage"
    home = stage / "home"
    home.mkdir(parents=True)
    (home / "notes.txt").write_text("the team's own")
    (home / ".t8").symlink_to(tmp_path)  # the cfg mount point
    (home / "cache").symlink_to(tmp_path)  # above a bind's mount point
    bind = jail.Bind(source=tmp_path, target="/home/team/cache/deep", writable=True)
    codex = home / ".codex"
    codex.mkdir()
    (codex / "config.toml").symlink_to(tmp_path / "x")
    (codex / "AGENTS.md").mkdir()  # a directory where a file belongs
    (codex / "AGENTS.md" / "inner").mkdir()
    (codex / "AGENTS.md" / "inner").chmod(0o500)
    (codex / "agents").write_text("a file where a directory belongs")
    (codex / "projects").mkdir()
    with pytest.raises(jail.JailError):
        jail.assert_home_untampered(stage, binds=[bind])
    evidence = round_mod.restore_home(stage, binds=[bind])
    jail.assert_home_untampered(stage, binds=[bind])
    by_path = {entry["path"]: entry for entry in evidence}
    assert {path: entry["kind"] for path, entry in by_path.items()} == {
        ".t8": "symlink",
        "cache": "symlink",
        ".codex/config.toml": "symlink",
        ".codex/AGENTS.md": "directory",
        ".codex/agents": "file",
    }
    assert by_path[".t8"]["target"] == str(tmp_path)
    body = b"a file where a directory belongs"
    assert by_path[".codex/agents"]["sha256"] == hashlib.sha256(body).hexdigest()
    assert by_path[".codex/agents"]["size"] == len(body)
    assert not any("error" in entry for entry in evidence)
    assert (home / "notes.txt").read_text() == "the team's own" and (codex / "projects").is_dir()
    # .codex itself a link: removed whole (the link, never what it points at)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep").write_text("x")
    shutil.rmtree(codex)
    codex.symlink_to(elsewhere)
    (evidence,) = round_mod.restore_home(stage)
    assert evidence == {"path": ".codex", "kind": "symlink", "target": str(elsewhere)}
    assert not os.path.lexists(codex) and (elsewhere / "keep").read_text() == "x"
    assert round_mod.restore_home(stage) == []  # nothing left to restore


# --------------------------------------------------------------------------------------------------
# early ends and idle resumes (M1)


def _hands_off(env: Env, role: str, *, message: str):
    """A role finishes normally after writing the real bounded handoff artifact."""

    def build(req):
        return scripted(
            [
                (
                    1.0,
                    init(
                        req.session_id,
                        tools=list(streams.ROLE_TOOLS[req.role]),
                        effort=runtime.role_effort(req.role, POLICY),
                    ),
                ),
                (2.0, assistant("exec_command")),
                (
                    119.0,
                    lambda _r: _write(
                        env.stages[req.team].lane / kit.OUTBOX / "HANDOFF.json",
                        json.dumps({"role": role, "message": message}, sort_keys=True).encode(),
                    ),
                ),
                (120.0, result()),
            ]
        )

    return build


def _assert_handoff_clock(env: Env, team: str) -> None:
    clock = account(env, team)
    assert clock.budget_seconds == 3600.0
    assert [segment.segment_id for segment in clock.segments] == ["s001", "s002", "s003"]
    assert [segment.charged_s for segment in clock.segments] == pytest.approx(
        [120.0, 120.0, 120.0], abs=1.0
    )
    assert all(segment.credited_s == 0.0 for segment in clock.segments)
    assert clock.open_segment is None
    assert clock.credits == ()
    assert clock.remaining(env.clock.time()) == pytest.approx(3600.0 - net_charged(env, team))
    assert records(env.journal, "credit_granted", team) == []
    assert sorted(path.name for path in (env.root / "clocks").glob("*.json")) == [f"{team}.json"]


def test_role_handoffs_use_fresh_threads_and_one_paid_clock(tmp_path, rehearsal_journal):
    """The real journal accepts R→E→R, with an engineer thread and the retained researcher."""

    team = CANARIES[0]
    env = make_env(tmp_path, [team], rehearsal_journal)
    runner, made = make_runner(
        env,
        Plan(
            teams={
                team: [
                    _hands_off(env, "engineer", message="Implement the research plan."),
                    _hands_off(env, "researcher", message="Review the implementation."),
                    finishing(env.stages, at=120.0),
                ]
            }
        ),
    )
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    researcher, engineer, returned = made["runtime"].requests
    assert [request.role for request in (researcher, engineer, returned)] == [
        "researcher",
        "engineer",
        "researcher",
    ]
    assert [request.resume for request in (researcher, engineer, returned)] == [False, False, True]
    assert engineer.session_id != researcher.session_id == returned.session_id
    handoffs = records(env.journal, "agent_handoff", team)
    assert [entry["role"] for entry in handoffs] == ["engineer", "researcher"]
    assert handoffs[0]["after"]["session_id"] is None
    assert handoffs[0]["after"]["role_sessions"] == {"researcher": researcher.session_id}
    assert handoffs[1]["after"]["session_id"] == researcher.session_id
    assert handoffs[1]["after"]["role_sessions"] == {
        "researcher": researcher.session_id,
        "engineer": engineer.session_id,
    }
    assert all(entry["handoff_sha256"] == entry["after"]["seen_handoff"] for entry in handoffs)
    assert handoffs[0]["handoff_sha256"] != handoffs[1]["handoff_sha256"]
    assert (
        handoffs[1]["handoff_sha256"]
        == hashlib.sha256(
            (env.stages[team].lane / kit.OUTBOX / "HANDOFF.json").read_bytes()
        ).hexdigest()
    )
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.role == "researcher" and view.session_id == researcher.session_id
    assert view.role_sessions == {
        "researcher": researcher.session_id,
        "engineer": engineer.session_id,
    }
    assert view.seen_handoff == handoffs[-1]["handoff_sha256"]
    _assert_handoff_clock(env, team)


@pytest.mark.parametrize("cut_role", ["engineer", "researcher"])
def test_a_durable_pending_handoff_replays_without_clock_credit(
    tmp_path, rehearsal_journal, cut_role
):
    """Interrupt after actual append, before launch: replay preserves either direction exactly."""

    team = CANARIES[0]
    env = make_env(tmp_path, [team], rehearsal_journal)
    steps = [
        _hands_off(env, "engineer", message="Implement the research plan."),
        _hands_off(env, "researcher", message="Review the implementation."),
        finishing(env.stages, at=120.0),
    ]
    first_count = 1 if cut_role == "engineer" else 2
    first, made = make_runner(env, Plan(teams={team: steps[:first_count]}))
    real_log = first._log

    def append_then_interrupt(event, current, **payload):
        real_log(event, current, **payload)  # actual journal.append, chain, fsync and replay rules
        if event == "agent_handoff" and payload["role"] == cut_role:
            raise RuntimeError("cut immediately after the durable handoff")

    first._log = append_then_interrupt
    with pytest.raises(round_mod.RunnerHalted, match="durable handoff"):
        first.run()
    before = list(made["runtime"].requests)
    assert len(before) == first_count
    handoffs_before = records(env.journal, "agent_handoff", team)
    assert len(handoffs_before) == first_count
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.role == cut_role and view.open_segment is None
    assert view.seen_handoff == handoffs_before[-1]["handoff_sha256"]
    expected = {request.role: request.session_id for request in before}
    assert view.role_sessions == expected
    assert view.session_id == expected.get(cut_role)
    clock_before = account(env, team)
    remaining = clock_before.remaining(env.clock.time())
    assert len(clock_before.segments) == first_count and clock_before.credits == ()
    (halt,) = incidents(env.journal, "runner_halt")
    assert halt["sessions"] == {}  # the previous paid segment ended before the durable handoff
    env.clock.advance(300.0)
    assert account(env, team).remaining(env.clock.time()) == remaining

    second, made = make_runner(env, Plan(teams={team: steps[first_count:]}))
    assert second.run() == {team: round_mod.TeamState.CLOSED}
    after = made["runtime"].requests
    assert after[0].role == cut_role
    assert after[0].resume is (cut_role == "researcher")
    researcher, engineer, returned = [*before, *after]
    assert engineer.role == "engineer" and not engineer.resume
    assert engineer.session_id != researcher.session_id == returned.session_id
    assert returned.role == "researcher" and returned.resume
    handoffs = records(env.journal, "agent_handoff", team)
    assert [entry["role"] for entry in handoffs] == ["engineer", "researcher"]
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.role_sessions == {
        "researcher": researcher.session_id,
        "engineer": engineer.session_id,
    }
    assert view.role == "researcher" and view.session_id == researcher.session_id
    assert view.seen_handoff == handoffs[-1]["handoff_sha256"]
    _assert_handoff_clock(env, team)


def test_an_early_end_is_resumed(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, made = make_runner(env, Plan(teams={team: [ending(), finishing(env.stages)]}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    first, second = made["runtime"].requests
    assert second.resume and second.session_id == first.session_id
    ended = records(env.journal, "segment_ended", team)
    assert [e["outcome"] for e in ended] == ["ended", "done"]
    assert ended[0]["after"]["state"] == "resuming"


def task_notice(session_id: str, task: str = "a55afcbe928ff8636", **changes) -> str:
    """Obsolete pre-init CLI notification used only to verify strict Codex rejection."""

    event = {
        "type": "system",
        "subtype": "task_notification",
        "task_id": task,
        "status": "stopped",
        "output_file": f"/tmp/codex-1000/-work/{session_id}/tasks/{task}.output",
        "summary": "Background agent didn't finish before the previous session ended",
        "session_id": session_id,
    }
    event.update(changes)
    return json.dumps(event)


def noticed(stages, *notices):
    """``finishing``, with the given notices (callables of the request) before its init."""

    finish = finishing(stages)

    def build(req):
        base = finish(req)
        steps = tuple(notice(req) for notice in notices)
        return dataclasses.replace(
            base, steps=(*steps, *base.steps), delays=(0.5,) * len(steps) + base.delays
        )

    return build


def test_a_resume_rejects_obsolete_background_task_notices_before_init(tmp_path, rehearsal_journal):
    # Codex has no native background agents in this tournament. An obsolete CLI notification
    # before canonical init is a configuration failure even on a team's own resumed session.
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    resumed = noticed(env.stages, lambda req: task_notice(req.session_id))
    runner, made = make_runner(env, Plan(teams={team: [ending(), resumed, finishing(env.stages)]}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    assert [r.resume for r in made["runtime"].requests] == [False, True, True]
    gate = [p for p in records(env.journal, "segment_probed", team) if p["probe"] == "init_gate"]
    assert [p["passed"] for p in gate] == [True, False, True]
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "init_gate" and fault["after"]["config_faults"] == 1
    assert gate[-1]["after"]["config_faults"] == 0


@pytest.mark.parametrize(
    "notice",
    [
        lambda req: task_notice(req.session_id),  # a fresh session has no previous process
        lambda req: task_notice("0" * 8 + "-0000-4000-8000-" + "0" * 12),  # another session's
        lambda req: task_notice(req.session_id, parent_tool_use_id="toolu_x"),  # a subagent's
        lambda req: json.dumps(
            {"type": "system", "subtype": "status", "session_id": req.session_id}
        ),
    ],
    ids=["fresh-session", "other-session", "nested", "other-kind"],
)
def test_noncanonical_events_never_precede_init(tmp_path, rehearsal_journal, notice, request):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    fresh = request.node.callspec.id == "fresh-session"
    plan = [noticed(env.stages, notice), finishing(env.stages)]
    if not fresh:
        plan = [ending(), noticed(env.stages, notice), finishing(env.stages)]
    runner, _ = make_runner(env, Plan(teams={team: plan}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    gate = [p for p in records(env.journal, "segment_probed", team) if p["probe"] == "init_gate"]
    refused = [p for p in gate if not p["passed"]]
    assert len(refused) == 1 and "the first event is" in refused[0]["failures"][0]
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "init_gate"


def test_an_early_end_with_little_time_left_closes(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    minimum = POLICY.budget.early_end_minimum_minutes * 60
    budget = 1000.0 + minimum - 1.0  # ends with a second under the early-end minimum left
    runner, made = make_runner(env, Plan(ending(at=1000.0)), budget=budget)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    assert len(made["runtime"].requests) == 1
    assert records(env.journal, "segment_ended", team)[0]["after"]["closed_reason"] == "budget"


def test_an_early_end_with_exactly_the_minimum_left_is_resumed(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    minimum = POLICY.budget.early_end_minimum_minutes * 60
    plan = Plan(teams={team: [ending(at=1000.0), finishing(env.stages, at=minimum - 10)]})
    runner, made = make_runner(env, plan, budget=1000.0 + minimum)  # "with >= 10 min left"
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    assert account(env, team).segments[0].charged_s == 1000.0  # exact: the boundary is exact
    assert [r.resume for r in made["runtime"].requests] == [False, True]


def test_six_idle_resumes_close_the_round(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    idle = ending(at=5.0, tools=False)
    close = POLICY.budget.idle_resumes_close
    # an idle first segment (not a resume: it never counts), idle resumes, one working resume
    # (the count starts again), then idle resumes until the round closes
    builders = [idle, idle, idle, ending()] + [idle] * close
    runner, made = make_runner(env, Plan(teams={team: builders}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    assert len(made["runtime"].requests) == 4 + close
    ended = records(env.journal, "segment_ended", team)
    assert [e["after"]["idle_resumes"] for e in ended] == [0, 1, 2, 0, *range(1, close + 1)]
    assert ended[-1]["after"]["closed_reason"] == "idle"
    assert all(r.resume for r in made["runtime"].requests[1:])


@pytest.mark.parametrize(
    "neutral",
    [
        lambda req: scripted(
            [(1.0, init(req.session_id)), (2.0, rate_limited()), (100.0, result())]
        ),
        lambda req: scripted([(1.0, init(req.session_id)), (5.0, result(is_error=True))]),
    ],
    ids=["rate-limited-success", "is-error-success"],
)
def test_infrastructure_ended_resumes_are_not_idle(tmp_path, rehearsal_journal, neutral, request):
    """Probe ``test_p_rate_limited_exit0_resumes_count_as_idle`` (M1): a segment that saw a stall,
    or whose ``success`` result is ``is_error``, is no idle resume; the count stands."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    close = POLICY.budget.idle_resumes_close
    builders = [ending(), ending(at=5.0, tools=False)] + [neutral] * close
    runner, _ = make_runner(env, Plan(finishing(env.stages), {team: builders}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    ended = records(env.journal, "segment_ended", team)
    assert ended[-1]["after"]["closed_reason"] == "done"
    assert all(e["after"]["idle_resumes"] <= 1 for e in ended)
    outcomes = {e["outcome"] for e in ended[2:-1]}
    rate_limited_case = request.node.callspec.id == "rate-limited-success"
    assert outcomes == ({"ended"} if rate_limited_case else {"error_result"})


# --------------------------------------------------------------------------------------------------
# the deadline


@pytest.mark.parametrize(
    ("stop_on", "signals", "lasts"),
    [("kill", ["SIGINT", "SIGTERM", "SIGKILL"], 2 * STEP), ("interrupt", ["SIGINT"], 0.0)],
)
def test_deadline_kill_sequence(tmp_path, rehearsal_journal, stop_on, signals, lasts):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def hangs(req):
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command"))],
            hang=True,
            stop_on=stop_on,
        )

    runner, made = make_runner(env, Plan(hangs), budget=600.0)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    handle = made["runtime"].handles[0]
    assert handle.signals == signals
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["outcome"] == "deadline" and ended["after"]["closed_reason"] == "deadline"
    segment = account(env, team).segments[0]
    deadline = segment.started + 600.0
    assert ended["deadline"] == pytest.approx(deadline, abs=TOL)
    sent = {entry["signal"]: entry["at"] for entry in ended["signals"]}
    assert list(sent) == signals  # as sent, never inferred (M10)
    assert sent["SIGINT"] == pytest.approx(deadline, abs=TOL)
    if "SIGTERM" in signals:
        assert sent["SIGTERM"] == pytest.approx(deadline + STEP, abs=TOL)
        assert sent["SIGKILL"] == pytest.approx(deadline + 2 * STEP, abs=TOL)
    assert handle.ended == pytest.approx(deadline + lasts, abs=TOL)
    assert segment.charged_s == pytest.approx(600.0)
    assert segment.overrun_s == pytest.approx(lasts, abs=TOL)
    assert not segment.grace_incident
    assert incidents(env.journal) == []


def test_a_sigterm_that_ends_the_session_is_no_sigkill(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def hangs(req):
        return scripted([(1.0, init(req.session_id))], hang=True, stop_on="terminate")

    runner, made = make_runner(env, Plan(hangs), budget=600.0)
    runner.run()
    (ended,) = records(env.journal, "segment_ended", team)
    assert [entry["signal"] for entry in ended["signals"]] == ["SIGINT", "SIGTERM"]
    assert made["runtime"].handles[0].signals == ["SIGINT", "SIGTERM"]


def test_a_receipt_written_just_before_the_deadline_counts(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def late(req):  # the last beat before the deadline is at 570 s; the receipt lands at 595 s
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (590.0, lambda _r: evaluate(stage, 7)),
                (595.0, lambda _r: submit(stage, 7)),
            ],
            hang=True,
        )

    runner, _ = make_runner(env, Plan(late), budget=600.0)
    runner.run()
    harvested = records(env.journal, "submission_received", team)[0]
    assert harvested["on_time"] and harvested["deadline_step"]
    assert harvested["late_by_s"] == pytest.approx(0.0, abs=TOL)
    (final,) = finals(env.journal, team)
    assert final["counts"] is True and final["candidate_sha"] == candidate(7)[0]
    assert incidents(env.journal, "deadline_lag") == []


def test_a_submission_after_the_deadline_is_ignored(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def overruns(req):  # submits at 100 s, then again in the kill grace, after the deadline
        return scripted(
            [
                (1.0, init(req.session_id)),
                (100.0, lambda _r: evaluate(stage, 1)),
                (100.0, lambda _r: submit(stage, 1)),
                (640.0, lambda _r: evaluate(stage, 2)),
                (640.0, lambda _r: submit(stage, 2)),
            ],
            hang=True,
            stop_on="kill",
        )

    runner, _ = make_runner(env, Plan(overruns), budget=600.0)
    runner.run()
    first, second = finals(env.journal, team)
    assert first["candidate_sha"] == candidate(1)[0] and first["counts"] is True
    assert second["candidate_sha"] == candidate(2)[0]
    assert not second["on_time"] and second["counts"] is False  # final at once: too late
    assert "rejudged_of" not in second
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.last_candidate == candidate(1)[0] and view.submissions == 1


def test_a_late_deadline_step_is_an_incident(tmp_path, rehearsal_journal, monkeypatch):
    """Probe ``test_p_late_deadline_step_is_an_incident`` (I2): the slot is held up 60 s at the
    570 s beat (any organizer lag), the team writes a second receipt meanwhile, and the deadline
    step at 630 s counts it -- 30 s past the deadline, so it is an incident."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    state = {"armed": False}
    real = round_mod._receipt_fields

    def slow(data):
        if state["armed"]:
            state["armed"] = False
            env.clock.sleep(60.0)
            evaluate(stage, 2)
            submit(stage, 2)
        return real(data)

    monkeypatch.setattr(round_mod, "_receipt_fields", slow)

    def arm(_r):
        state["armed"] = True

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (560.0, lambda _r: evaluate(stage, 1)),
                (560.0, lambda _r: submit(stage, 1)),
                (560.0, arm),
            ],
            hang=True,
        )

    runner, _ = make_runner(env, Plan(build), budget=600.0)
    runner.run()
    harvests = records(env.journal, "submission_received", team)
    late = [r for r in harvests if "rejudged_of" not in r][1]
    assert late["candidate_sha"] == candidate(2)[0] and late["deadline_step"]
    assert late["late_by_s"] == pytest.approx(30.0, abs=1)
    (lag,) = incidents(env.journal, "deadline_lag")
    assert lag["team"] == team and lag["late_by_s"] == pytest.approx(30.0, abs=1)
    assert lag["late_by_s"] > POLICY.budget.grace_incident_seconds
    assert lag["receipt_sha256"] == late["receipt_sha256"]


# --------------------------------------------------------------------------------------------------
# submissions and the witness (I1, I6, M9)


def test_a_submission_needs_its_witnessed_full_is_evaluation_that_ended_ok(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def forged(_req):
        body = {"schema": "made-up", "candidate_sha": candidate(4)[0]}
        _write(stage.lane / kit.OUTBOX / kit.SUBMISSION, json.dumps(body).encode())

    def tries(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (60.0, lambda _r: evaluate(stage, 1, window="F1")),  # one fold only
                (60.0, lambda _r: submit(stage, 1)),
                (120.0, lambda _r: evaluate(stage, 2, status="error")),  # ended, not ok
                (120.0, lambda _r: submit(stage, 2)),
                (180.0, lambda _r: submit(stage, 3)),  # never evaluated
                (240.0, lambda _r: evaluate(stage, 5, kit_sha="c" * 64)),  # another kit
                (240.0, lambda _r: submit(stage, 5)),
                (300.0, lambda _r: evaluate(stage, 4)),
                (300.0, lambda _r: submit(stage, 4)),
                (360.0, forged),  # an evaluated candidate, in a receipt of no known schema
                (420.0, lambda _r: done(stage)),
                (421.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(tries))
    runner.run()
    received = finals(env.journal, team)
    shas = [candidate(n)[0] for n in (1, 2, 3, 5, 4)]
    assert [r["candidate_sha"] for r in received] == [*shas, None]
    assert [r["confirmed"] for r in received] == [False, False, False, False, True, False]
    assert [r["counts"] for r in received] == [False, False, False, False, True, False]
    assert "kit_sha256" in received[3]["detail"]
    assert not received[-1]["valid"] and "schema" in received[-1]["detail"]
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.last_candidate == shas[4] and view.pending == ()
    for payload in records(env.journal, "submission_received", team):
        assert "99.5" not in json.dumps(payload)  # receipt metrics are never read


def test_witnessed_candidate_rules(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    stage = type("S", (), {"lane": lane, "ledger": tmp_path / ledger.OFFICIAL_LEDGER})
    evaluate(stage, 1)
    evaluate(stage, 2, window="F3")
    evaluate(stage, 3, status="error")
    evaluate(stage, 1)  # a second evaluation of candidate 1
    copy = tmp_path / "copy" / "ledger.jsonl"
    sha = candidate(1)[0]
    expected = {"kit_sha256": KIT_SHA, "mount_id": MOUNT_ID, "policy_sha256": policy_sha256()}
    assert round_mod.witnessed_candidate(copy, sha)[0] is None  # no copy: undecided
    ledger.witness(stage.ledger, copy)
    assert round_mod.witnessed_candidate(copy, sha, expected=expected)[0] is True
    assert round_mod.witnessed_candidate(copy, candidate(2)[0])[0] is False
    assert round_mod.witnessed_candidate(copy, candidate(3)[0])[0] is False
    assert round_mod.witnessed_candidate(copy, candidate(4)[0])[0] is False
    begin, end = _ledger_refs(stage, sha)  # the latest evaluation: sequences 6 and 7
    assert round_mod.witnessed_candidate(copy, sha, begin=begin, end=end, expected=expected)[0]
    first = ledger.Ledger(copy).read()
    named = {"sequence": first[0].sequence, "digest": first[0].digest}
    # an end that closes another begin, a digest that differs, another candidate's begin
    assert not round_mod.witnessed_candidate(copy, sha, begin=named, end=end)[0]
    assert not round_mod.witnessed_candidate(
        copy, sha, begin={**begin, "digest": "e" * 64}, end=end
    )[0]
    wrong = {"sequence": first[2].sequence, "digest": first[2].digest}
    assert not round_mod.witnessed_candidate(copy, sha, begin=wrong, end=end)[0]
    assert not round_mod.witnessed_candidate(
        copy, sha, begin=begin, end=end, expected={**expected, "mount_id": "f" * 64}
    )[0]


def test_an_unavailable_witness_leaves_a_receipt_pending_never_refuted(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    env.witness.down = True
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(1,))))
    runner.run()
    (received,) = records(env.journal, "submission_received", team)
    assert received["confirmed"] is None and received["counts"] is None
    assert len(incidents(env.journal, "witness_error")) == 1  # when it broke, not every pass
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert len(view.pending) == 1 and view.last_candidate is None
    with pytest.raises(round_mod.RoundRefused, match="settle_receipt"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    # the final pass at close cannot judge it either: the cause is on the organizer's side
    with pytest.raises(round_mod.RoundRefused, match="organizer's side.*settle_receipt"):
        runner.close()
    assert env.witness.calls[-1] is True  # --once --reverify
    assert records(env.journal, "round_closed") == []
    env.witness.down = False  # repaired: the next run judges it
    again, _ = make_runner(env, Plan())
    again.run()
    (final,) = finals(env.journal, team)
    assert final["rejudged_of"] == received["receipt_sha256"] and final["counts"] is True
    assert round_mod.close_round(
        env.journal, ROUND, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
    )["submissions"] == {team: candidate(1)[0]}


def test_a_stale_witness_copy_never_refutes_a_good_receipt(tmp_path, rehearsal_journal):
    """Probe ``test_p_stale_witness_copy_refutes_a_good_receipt`` (I6)."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def outage(_r):
        env.witness.down = True

    def restore(_r):
        env.witness.down = False

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (100.0, outage),
                (100.0, lambda _r: evaluate(stage, 1)),
                (100.0, lambda _r: submit(stage, 1)),
                (200.0, restore),
                (300.0, lambda _r: done(stage)),
                (301.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    runner.run()
    harvested, final = records(env.journal, "submission_received", team)
    assert harvested["confirmed"] is None and harvested["counts"] is None  # pending in the outage
    assert final["rejudged_of"] == harvested["receipt_sha256"]
    assert final["confirmed"] is True and final["counts"] is True


@pytest.mark.parametrize(("bits", "flag"), [(4, "tampered"), (8, "broken"), (16, "oversized")])
def test_witness_team_findings_are_journaled(tmp_path, rehearsal_journal, bits, flag):
    """Probe ``test_p_witness_team_bits_are_journaled`` (I1): bits 4/8/16 are an incident with the
    status.json digest and the team lists, journaled when they change -- not on every pass."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    flagged = Witness(env.stage_map, env.witness_out, code=bits)
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(1,))), witness=flagged)
    runner.run()
    (finding,) = incidents(env.journal, "witness_findings")
    assert finding["bits"] == bits and finding[flag] == [team]
    status = (env.witness_out / "status.json").read_bytes()
    assert len(finding["status_sha256"]) == 64 and json.loads(status)[flag] == [team]
    again, _ = make_runner(env, Plan(), witness=flagged)
    again.run()
    assert len(incidents(env.journal, "witness_findings")) == 1  # unchanged: not journaled again


def test_receipts_and_done_from_before_the_round_are_not_this_rounds(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    evaluate(stage, 9)
    submit(stage, 9)
    done(stage)  # an earlier round's t8 done
    plan = Plan(teams={team: [ending(), finishing(env.stages)]})
    runner, made = make_runner(env, plan)
    runner.run()
    assert len(made["runtime"].requests) == 2  # the old DONE did not close the round
    assert records(env.journal, "submission_received", team) == []


def test_lane_files_are_never_followed_through_links(tmp_path):
    lane = tmp_path / "lane"
    (lane / kit.OUTBOX).mkdir(parents=True)
    secret = tmp_path / "secret.json"
    secret.write_text("organizer only")
    (lane / kit.OUTBOX / kit.SUBMISSION).symlink_to(secret)
    with pytest.raises(round_mod.LaneFileError):
        round_mod.read_lane_file(lane, kit.OUTBOX, kit.SUBMISSION)
    os.mkfifo(lane / kit.OUTBOX / kit.DONE)  # and a FIFO never blocks the read
    with pytest.raises(round_mod.LaneFileError, match="not a regular file"):
        round_mod.read_lane_file(lane, kit.OUTBOX, kit.DONE)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / kit.OUTBOX).mkdir(parents=True)
    (elsewhere / kit.OUTBOX / "x").write_text("x")
    (lane / "linked").symlink_to(elsewhere / kit.OUTBOX)
    with pytest.raises(round_mod.LaneFileError):
        round_mod.read_lane_file(lane, "linked", "x")  # a linked directory is refused too
    big = lane / kit.OUTBOX / "big"
    big.write_bytes(b"x" * (round_mod.MAX_LANE_FILE_BYTES + 1))
    with pytest.raises(round_mod.LaneFileError, match="larger"):
        round_mod.read_lane_file(lane, kit.OUTBOX, "big")
    assert round_mod.read_lane_file(lane, kit.OUTBOX, "absent") is None


def test_a_receipt_turned_into_a_link_is_refused_and_never_read(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    secret = tmp_path / "organizer" / "secret.json"
    secret.write_text(json.dumps({"schema": kit.SUBMISSION_SCHEMA, "candidate_sha": "c" * 64}))

    def relink(_req):
        receipt = stage.lane / kit.OUTBOX / kit.SUBMISSION
        receipt.unlink()
        receipt.symlink_to(secret)

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (60.0, lambda _r: evaluate(stage, 1)),
                (60.0, lambda _r: submit(stage, 1)),
                (120.0, relink),
                (200.0, lambda _r: done(stage)),
                (201.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    runner.run()
    good, linked = finals(env.journal, team)
    assert good["counts"] and not linked["valid"] and linked["counts"] is False
    assert "cannot be read" in linked["detail"]
    copies = list((env.root / "harvest" / team).glob("*.json"))
    assert len(copies) == 1 and "c" * 64 not in copies[0].read_text()
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.last_candidate == candidate(1)[0]


# --------------------------------------------------------------------------------------------------
# concurrency, holds, pause


def test_concurrency_never_exceeds_the_policy(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES, rehearsal_journal)
    lengths = dict(zip(CANARIES, (300.0, 900.0, 600.0, 1200.0, 450.0), strict=True))

    def build(req):
        return finishing(env.stages, at=lengths[req.team])(req)

    runner, made = make_runner(env, Plan(build), concurrency=POLICY.budget.concurrency)
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    alive = made["runtime"].alive
    assert max(alive) + 1 == POLICY.budget.concurrency  # two at once, and never three
    assert runner.peak_live == POLICY.budget.concurrency
    slots = [spec.cpus for spec in made["runtime"].specs]
    assert set(slots) <= set(POLICY.host.team_cpu_sets)


def test_concurrency_holds_across_faults_holds_and_resumes(tmp_path, rehearsal_journal):
    """Probe ``test_p_concurrency_stress``: a random mix of crashes, init-gate refusals, early ends,
    finished rounds and memory holds never puts more than the policy's sessions side by side."""

    env = make_env(tmp_path, CANARIES, rehearsal_journal)
    rng = random.Random(7)
    holds = {"until": 0.0}

    def resources():
        now = env.clock.time()
        if rng.random() < 0.05:
            holds["until"] = now + 90.0
        return "MemAvailable 1 GiB < 8" if now < holds["until"] else None

    def build(req):
        roll = rng.random()
        if roll < 0.15:
            return crashing(at=30.0, tail=0.0)(req)
        if roll < 0.25:
            return scripted([(3.0, init(req.session_id, model="x"))], hang=True)
        if roll < 0.55:
            return ending(at=rng.uniform(200, 900))(req)
        return finishing(env.stages, at=rng.uniform(100, 900))(req)

    runner, made = make_runner(
        env, Plan(build), concurrency=POLICY.budget.concurrency, budget=3000.0, resources=resources
    )
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    alive = made["runtime"].alive
    assert max(alive) + 1 <= POLICY.budget.concurrency and runner.peak_live <= 2


def test_a_config_above_the_policy_concurrency_is_refused(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES, rehearsal_journal)
    with pytest.raises(round_mod.RoundError, match="POLICY.budget.concurrency"):
        make_runner(env, Plan(), concurrency=POLICY.budget.concurrency + 1)


def test_a_round_opens_one_team_at_a_time_unless_told(tmp_path):
    """R-ONE-TEAM-AT-A-TIME: the round CLI opens a round one team at a time (the user's choice of
    2026-10-13, on the weekly quota), a lower figure than the policy's ceiling; ``--concurrency``
    still sets it, and 0 is refused, never taken for the default."""

    script = Path(__file__).resolve().parents[2] / "scripts" / "top40v8_round.py"
    spec = importlib.util.spec_from_file_location("v8_round_cli_concurrency", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.OPEN_CONCURRENCY == 1 < POLICY.budget.concurrency
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)

    def config(*extra):
        argv = ["open", "--round", "r1", "--kind", "research", "--journal", str(path), *extra]
        return cli._config(cli.parse_args(argv), required=True)

    assert config().concurrency == 1
    assert config("--concurrency", "2").concurrency == 2
    with pytest.raises(round_mod.RoundError, match="positive integer"):
        config("--concurrency", "0")


def test_launches_wait_while_memory_is_short(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    answers = ["MemAvailable 2.0 GiB < 8"] * 4

    def resources():
        return answers.pop(0) if answers else None

    runner, made = make_runner(env, Plan(finishing(env.stages, at=60.0)), resources=resources)
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    held = incidents(env.journal, "launch_held")
    assert len(held) == 1 and "MemAvailable" in held[0]["detail"]
    opened = budget_clock.parse_utc(records(env.journal, "round_opened")[0]["opened_utc"])
    first = records(env.journal, "segment_launched")[0]
    assert (
        budget_clock.parse_utc(first["launched_utc"])
        > opened + POLICY.budget.harvest_interval_seconds
    )


def test_a_team_held_between_its_segments_goes_first_when_launches_resume(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = round_mod.salted_order(env.stages, SALT)
    short: dict[str, float] = {}
    lasts = 3 * POLICY.budget.harvest_interval_seconds

    def resources():  # short of memory from the moment the first session ends, for a while
        since = short.get("since")
        if since is not None and since <= env.clock.time() < since + lasts:
            return "MemAvailable 1.0 GiB < 8"
        return None

    def starts_a_shortage(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (300.0, lambda _r: short.update(since=env.clock.time())),
                (300.0, result()),  # an early end, into the shortage: the team is held
            ]
        )

    plan = Plan(finishing(env.stages), {first: [starts_a_shortage]})
    runner, made = make_runner(env, plan, resources=resources)
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    launched = [(r.team, r.resume) for r in made["runtime"].requests]
    assert launched == [(first, False), (first, True), (second, False)]
    assert len(incidents(env.journal, "launch_held")) == 1  # it really waited between segments
    resumed = records(env.journal, "segment_launched", first)[1]["launched_utc"]
    assert budget_clock.parse_utc(resumed) >= short["since"] + lasts


def test_pause_launches_nothing_new(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    order = round_mod.salted_order(env.stages, SALT)
    first = order[0]

    def pauses(req):  # the user pauses while the first team works; it finishes its own session
        stage = env.stages[req.team]
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (50.0, lambda _r: round_mod.pause_round(env.journal, ROUND, quote="pause it")),
                (100.0, lambda _r: done(stage)),
                (101.0, result()),
            ]
        )

    runner, made = make_runner(env, Plan(finishing(env.stages), {first: [pauses]}))
    states = runner.run()
    assert states[first] is round_mod.TeamState.CLOSED
    assert [states[team] for team in order[1:]] == [round_mod.TeamState.QUEUED] * 2
    assert [r.team for r in made["runtime"].requests] == [first]
    decision = records(env.journal, journal.USER_DECISION)[0]
    assert decision["quote"] == "pause it" and decision["decision"]["action"] == "pause_round"
    # nothing launches while paused, however often the runner is started
    again, made = make_runner(env, Plan(finishing(env.stages)))
    again.run()
    assert "runtime" in made and made["runtime"].requests == []
    round_mod.pause_round(env.journal, ROUND, quote="go on", pause=False)
    resumed, made = make_runner(env, Plan(finishing(env.stages)))
    assert set(resumed.run().values()) == {round_mod.TeamState.CLOSED}
    assert [r.team for r in made["runtime"].requests] == order[1:]


def test_an_amendment_under_a_running_runner_halts_it_as_an_organizer_pause(
    tmp_path, rehearsal_journal
):
    """Gaps fix round 3, N5: amend refuses while a runner holds the lock, but one that raced it
    (or a link written by hand) moves A1's chain head under the running runner. The runner looks
    at each segment launch: it launches nothing more, the session in flight finishes its own, the
    incident is journaled once, and the run returns (the CLI's exit 4). A runner started after
    the amendment -- past its gate -- runs under it."""

    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    order = round_mod.salted_order(env.stages, SALT)
    first = order[0]
    link: dict[str, str] = {}

    def amend(_request) -> None:
        record = journal.append(env.journal, journal.AMENDMENT, {"kind": "a1_rebind", "number": 1})
        link["sha"] = record.record_sha256

    def amended_mid_session(req):
        stage = env.stages[req.team]
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (50.0, amend),
                (100.0, lambda _r: done(stage)),
                (101.0, result()),
            ]
        )

    runner, made = make_runner(env, Plan(finishing(env.stages), {first: [amended_mid_session]}))
    looks = itertools.count()
    pause = runner._pause_main

    def bounded(seconds: float) -> None:  # a runner that never returns fails, never hangs
        assert next(looks) < 2000, "the runner never returned"
        pause(seconds)

    runner._pause_main = bounded
    states = runner.run()
    assert states[first] is round_mod.TeamState.CLOSED
    assert [states[team] for team in order[1:]] == [round_mod.TeamState.QUEUED] * 2
    assert [r.team for r in made["runtime"].requests] == [first]
    (halted,) = incidents(env.journal, round_mod.AMENDED)
    assert halted["chain_head_then"] is None and halted["chain_head_now"] == link["sha"]
    assert "organizer pause" in halted["detail"]
    assert "top40v8_service.sh stop" in halted["detail"]
    assert "top40v8_workspace.py replace" in halted["detail"]
    assert incidents(env.journal, "launch_held") == []
    # a runner started after the amendment runs under it
    again, made = make_runner(env, Plan(finishing(env.stages)))
    assert set(again.run().values()) == {round_mod.TeamState.CLOSED}
    assert [r.team for r in made["runtime"].requests] == order[1:]
    assert len(incidents(env.journal, round_mod.AMENDED)) == 1


@pytest.mark.parametrize("where", ["after_the_gate_read", "after_the_lock"])
def test_a_link_journaled_after_the_head_was_read_halts_the_run_at_once(
    tmp_path, rehearsal_journal, monkeypatch, where
):
    """Gaps fix round 4, R1 (the re-review's probe 1, as a test): the runner reads A1's chain head
    before its gate reads the journal, so a link journaled after that read -- while the gate runs,
    or under the lock before the round opens -- moves the head, and the run launches nothing."""

    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    link: dict[str, str] = {}

    def amend() -> None:
        record = journal.append(env.journal, journal.AMENDMENT, {"kind": "a1_rebind", "number": 1})
        link["sha"] = record.record_sha256

    if where == "after_the_gate_read":
        gate = round_mod.activation_mode

        def hooked(*args, **kwargs):
            mode = gate(*args, **kwargs)
            amend()  # the gate has read the journal
            return mode

        monkeypatch.setattr(round_mod, "activation_mode", hooked)
    else:
        replace = round_mod.finish_interrupted_replace

        def hooked(*args, **kwargs):
            replace(*args, **kwargs)
            amend()  # under the lock, before the round opens
            return None

        monkeypatch.setattr(round_mod, "finish_interrupted_replace", hooked)
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    looks = itertools.count()
    pause = runner._pause_main

    def bounded(seconds: float) -> None:  # a runner that never returns fails, never hangs
        assert next(looks) < 2000, "the runner never returned"
        pause(seconds)

    runner._pause_main = bounded
    states = runner.run()
    assert set(states.values()) == {round_mod.TeamState.QUEUED}
    assert made["runtime"].requests == []
    (halted,) = incidents(env.journal, round_mod.AMENDED)
    assert halted["chain_head_then"] is None and halted["chain_head_now"] == link["sha"]


def test_a1_chain_head_is_the_latest_a1_amendment():
    """Only A1's amendments (``a1_rebind``) move the head a runner compares; the journal's other
    amendments (a collision ruling changed, say) do not."""

    def record(sequence: int, event: str, kind: str | None) -> journal.Record:
        payload = {} if kind is None else {"kind": kind}
        return journal.Record(sequence, event, payload, "0" * 64, f"{sequence:064x}")

    assert round_mod.a1_chain_head([]) is None
    records = [
        record(0, "journal_initialized", None),
        record(1, journal.AMENDMENT, "a1_rebind"),
        record(2, journal.AMENDMENT, "collision_ruling"),
        record(3, journal.INCIDENT, "a1_rebind"),
    ]
    assert round_mod.a1_chain_head(records) == f"{1:064x}"
    records.append(record(4, journal.AMENDMENT, "a1_rebind"))
    assert round_mod.a1_chain_head(records) == f"{4:064x}"


# --------------------------------------------------------------------------------------------------
# restart (R-CRASH-CREDIT, I4, I5, M8, M11)


@pytest.mark.parametrize(("boot", "cause"), [("boot-a", "restart"), ("boot-b", "reboot")])
def test_a_restart_from_the_journal_resumes_mid_round(tmp_path, rehearsal_journal, boot, cause):
    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    order = round_mod.salted_order(env.stages, SALT)
    crashing_team = order[0]

    def organizer_bug(_req):
        raise RuntimeError("an organizer bug in the runner's own code")

    def long_session(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (1205.0, organizer_bug),
            ],
            hang=True,
        )

    def other_session(req):
        return scripted([(1.0, init(req.session_id)), (2.0, assistant("exec_command"))], hang=True)

    plan = Plan(other_session, {crashing_team: [long_session]})
    first, made = make_runner(env, plan, concurrency=2)
    with pytest.raises(round_mod.RunnerHalted, match="organizer bug"):
        first.run()
    halted = made["runtime"].requests
    assert {r.team for r in halted} == set(order[:2])  # two slots start together
    assert records(env.journal, "segment_ended") == []  # a halt journals no session's end
    (halt,) = incidents(env.journal, "runner_halt")
    assert halt["organizer_bug"] and set(halt["sessions"]) == set(order[:2])
    env.clock.advance(300.0)  # the runner is down for five minutes
    env.clock.boot = boot

    second, made = make_runner(env, Plan(finishing(env.stages)), concurrency=2)
    assert set(second.run().values()) == {round_mod.TeamState.CLOSED}
    resumed = {r.team: r for r in made["runtime"].requests}
    for request in halted:
        assert resumed[request.team].resume
        assert resumed[request.team].session_id == request.session_id
        ended = records(env.journal, "segment_ended", request.team)
        assert ended[0]["outcome"] == "recovered" and cause in ended[0]["cause"]
        segment = account(env, request.team).segments[0]
        assert cause in segment.cause
        assert segment.charged_s == pytest.approx(1200.0, abs=1.0)  # up to the last heartbeat
        assert segment.credited_s >= 300.0  # from the last heartbeat to the recovery
        # the runner's own halt is an organizer bug: the in-flight work, from the session's last
        # event to its last heartbeat, plus the policy's bonus
        (credit,) = records(env.journal, "credit_granted", request.team)
        assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
        assert credit["credit"]["seconds"] == pytest.approx(1200.0 - 2.0, abs=1.0)
        assert credit["credit"]["bonus_s"] == BONUS
    assert not resumed[order[2]].resume  # the third team had not started
    assert {f["kind"] for f in incidents(env.journal)} == {"runner_halt", cause}


def test_a_main_thread_bug_halts_every_slot(tmp_path, rehearsal_journal, monkeypatch):
    """M11: an exception on the main thread stops the slots (each kills its session) and journals
    the halt before ``RunnerHalted``; nothing is left running."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)

    def hangs(req):
        return scripted([(1.0, init(req.session_id)), (2.0, assistant("exec_command"))], hang=True)

    runner, made = make_runner(env, Plan(hangs), concurrency=2)
    real = round_mod.RoundRunner._witness_pass

    def failing(self, *, reverify=False):
        if not reverify:
            raise RuntimeError("the main thread's own bug")
        return real(self, reverify=reverify)

    monkeypatch.setattr(round_mod.RoundRunner, "_witness_pass", failing)
    with pytest.raises(round_mod.RunnerHalted, match="main thread"):
        runner.run()
    assert all(handle.returncode is not None for handle in made["runtime"].handles)
    (halt,) = incidents(env.journal, "runner_halt")
    assert set(halt["sessions"]) == set(env.stages)


def test_a_credit_owed_when_the_runner_died_is_granted_on_restart(
    tmp_path, rehearsal_journal, monkeypatch
):
    """Probe ``test_p_crash_between_segment_ended_and_credit`` (I4)."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def refused(req):
        return scripted(
            [(3.0, init(req.session_id, model="another-model")), (60.0, assistant())],
            hang=True,
        )

    real = round_mod.RoundRunner._credit
    calls = {"n": 0}

    def dying(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the runner died right after journaling segment_ended")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(round_mod.RoundRunner, "_credit", dying)
    first, _ = make_runner(env, Plan(teams={team: [refused]}))
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    assert records(env.journal, "credit_granted") == []
    assert records(env.journal, "infrastructure_fault") == []  # it died before writing it
    env.clock.advance(60.0)
    second, _ = make_runner(env, Plan(finishing(env.stages)))
    second.run()
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["replayed"] and credit["credit"]["cause"] == budget_clock.INIT_GATE
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["replayed"] and fault["kind"] == "init_gate"
    assert net_charged(env, team) == pytest.approx(600.0, abs=TOL)


def test_a_runner_death_near_the_deadline_keeps_the_last_receipt(tmp_path, rehearsal_journal):
    """Probe ``test_p_runner_death_near_deadline_loses_the_last_receipt`` (I5): recovery harvests
    the outbox first, on time when the runner had not acted on the deadline."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def bug(_r):
        raise RuntimeError("the runner process dies at 580 s")

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (575.0, lambda _r: evaluate(stage, 5)),
                (575.0, lambda _r: submit(stage, 5)),
                (580.0, bug),
            ],
            hang=True,
        )

    first, _ = make_runner(env, Plan(build), budget=600.0)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    env.clock.advance(60.0)
    second, made = make_runner(env, Plan(finishing(env.stages, at=300.0)), budget=600.0)
    states = second.run()
    harvested = records(env.journal, "submission_received", team)[0]
    assert harvested["recovered"] and harvested["on_time"]
    (final,) = finals(env.journal, team)
    assert final["counts"] is True and final["candidate_sha"] == candidate(5)[0]
    (recovered,) = incidents(env.journal, "recovery_harvest")
    assert recovered["receipt_sha256"] == harvested["receipt_sha256"]
    ended = records(env.journal, "segment_ended", team)
    assert ended[0]["outcome"] == "recovered"
    # the harvest came first, before the team was decided
    sequence = [r.event_type for r in journal.read(env.journal)]
    assert sequence.index("submission_received") < sequence.index("segment_ended")
    # the halt was the runner's own bug: the session's in-flight work comes back with the bonus,
    # in the clock before the team was decided, so its round goes on
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
    assert ended[0]["after"]["state"] == "resuming"
    assert states[team] is round_mod.TeamState.CLOSED and made["runtime"].requests[0].resume


def test_a_recovered_team_keeps_its_idle_count(tmp_path, rehearsal_journal):
    """M1: a restart does not reset ``idle_resumes`` (a recovered segment is neither idle nor
    working)."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def bug(_r):
        raise RuntimeError("the runner dies")

    idle = ending(at=5.0, tools=False)

    def dies(req):
        return scripted([(1.0, init(req.session_id)), (10.0, bug)], hang=True)

    plan = Plan(teams={team: [ending(), idle, idle, dies]})  # working, two idle resumes, a halt
    first, _ = make_runner(env, plan)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.idle_resumes == 2
    second, _ = make_runner(env, Plan(finishing(env.stages)))
    second.run()
    ended = records(env.journal, "segment_ended", team)
    recovered = [e for e in ended if e["outcome"] == "recovered"]
    assert recovered[0]["after"]["idle_resumes"] == 2  # not reset by the restart


def test_rebuild_restores_the_last_harvest_time_for_the_prompt(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def bug(_r):
        raise RuntimeError("the runner dies")

    def submits_then_dies(req):
        stage = env.stages[req.team]
        return scripted(
            [
                (1.0, init(req.session_id)),
                (60.0, lambda _r: evaluate(stage, 1)),
                (60.0, lambda _r: submit(stage, 1)),
                (400.0, bug),
            ],
            hang=True,
        )

    first, _ = make_runner(env, Plan(teams={team: [submits_then_dies]}))
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.last_submitted_utc is not None
    second, made = make_runner(env, Plan(finishing(env.stages)))
    second.run()
    prompt = made["runtime"].requests[0].prompt
    assert f"candidate {candidate(1)[0][:12]}, harvested {view.last_submitted_utc}" in prompt


def test_a_probed_then_held_team_shows_as_waiting(tmp_path, rehearsal_journal):
    """M8: the user pauses while a team is being probed; the team is held, and the journal's last
    word on it (``segment_probed``, state probing) reads as waiting, not probing."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def pausing(spec):
        round_mod.pause_round(env.journal, ROUND, quote="hold everything")
        return probes.ProbeReport(True, {"mounts": True}, "ok")

    runner, made = make_runner(env, Plan(finishing(env.stages)), probe=pausing)
    assert runner.run() == {team: round_mod.TeamState.QUEUED}
    assert made["runtime"].requests == []
    (probed,) = records(env.journal, "segment_probed", team)
    assert probed["after"]["state"] == "probing"
    view = round_mod.round_views(journal.read(env.journal), ROUND)[team]
    assert view.state is round_mod.TeamState.QUEUED


def test_round_views_rebuild_the_round_from_the_journal(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    a, b = round_mod.salted_order(env.stages, SALT)
    plan = Plan(finishing(env.stages, submits=(1,)), {a: [ending(), finishing(env.stages)]})
    runner, _ = make_runner(env, plan)
    runner.run()
    views = round_mod.round_views(journal.read(env.journal), ROUND)
    assert views[a].segments == 2 and views[a].closed_reason == "done"
    assert views[a].session_id is not None and views[a].open_segment is None
    assert views[b].submissions == 1 and views[b].last_candidate == candidate(1)[0]
    assert views[b].kit_sha256 == KIT_SHA and views[b].mount_id == MOUNT_ID


def test_a_launch_journaled_with_no_clock_segment_is_closed_on_restart(tmp_path, rehearsal_journal):
    """A runner that died between journaling a launch and opening its clock segment."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    runner.open()
    journal.append(
        env.journal,
        "segment_launched",
        {"round_id": ROUND, "team": team, "segment_id": "s001", "session_id": SESSION_ID,
         "resume": False, "after": {"state": "running"}},
    )  # fmt: skip
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    ended = records(env.journal, "segment_ended", team)
    assert [e["outcome"] for e in ended] == ["never_started", "done"]
    (request,) = made["runtime"].requests
    assert request.segment_id == "s002" and not request.resume  # no session was established


def test_a_failed_clock_fsync_is_an_incident_and_the_change_stands(
    tmp_path, rehearsal_journal, monkeypatch
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    real = budget_clock._fsync_directory
    clocks = env.root / "clocks"

    def failing(directory):
        if Path(directory) == clocks:
            raise OSError("EIO")
        return real(directory)

    monkeypatch.setattr(budget_clock, "_fsync_directory", failing)
    runner, _ = make_runner(env, Plan(finishing(env.stages)))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["segment"]["charged_s"] == pytest.approx(600.0, abs=TOL)
    durability = incidents(env.journal, "durability")
    assert 1 <= len(durability) <= 3  # the new clock, then once per segment, not every beat
    assert account(env, team).segments[0].charged_s == pytest.approx(600.0, abs=TOL)


def test_the_model_audit_is_journaled_after_the_segment(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def helped(req):
        foreign = json.loads(assistant("exec_command"))
        foreign["message"]["model"] = "codex-haiku-4-5"
        foreign["parent_tool_use_id"] = "toolu_parent"
        return scripted(
            [
                (1.0, init(req.session_id)),
                (5.0, json.dumps(foreign)),
                (10.0, lambda _r: done(stage)),
                (11.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(helped))
    runner.run()
    (ended,) = records(env.journal, "segment_ended", team)
    assert any("codex-haiku-4-5" in finding for finding in ended["audit"])
    assert "codex-haiku-4-5" in ended["receipt"]["models_seen"]


def test_a_kill_that_overruns_the_grace_is_an_incident(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    late = POLICY.budget.grace_incident_seconds * 3

    class SlowToDie(Recording):
        def launch(self, req, spec=None, **options):
            handle = super().launch(req, spec, **options)
            terminate = handle.terminate
            handle.terminate = lambda grace_s: terminate(grace_s + late)  # SIGKILL lands late
            return handle

    def hangs(req):
        return scripted([(1.0, init(req.session_id))], hang=True, stop_on="kill")

    runner, _ = make_runner(env, Plan(hangs), budget=600.0, runtime_class=SlowToDie)
    runner.run()
    segment = account(env, team).segments[0]
    assert segment.grace_incident
    assert segment.grace_excess_s == pytest.approx(late, abs=TOL)
    (kill,) = incidents(env.journal, "kill_grace")
    assert kill["team"] == team and kill["grace_excess_s"] == pytest.approx(late, abs=TOL)
    assert records(env.journal, "infrastructure_fault", team) == []


# --------------------------------------------------------------------------------------------------
# the host's sleep (R-HOST-SUSPEND): rehearsal 7's VM slept 7.6 h inside two research segments


SLEEP = 7 * 3600.0


def test_a_host_sleep_mid_segment_is_credited_and_the_session_runs_on(tmp_path, rehearsal_journal):
    """The live finding: charged its whole budget for time the host slept, then reported as a
    failed kill. The sleep is credited, the deadline moves by it, and the kill is on time."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    seen: list[dict] = []

    def read_budget(_req):
        seen.append(json.loads((stage.clock / budget_clock.PUBLIC_NAME).read_text()))

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (300.0, lambda _r: env.clock.suspend(SLEEP)),
                (360.0, read_budget),
            ],
            hang=True,
        )

    runner, made = make_runner(env, Plan(build), budget=600.0)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["outcome"] == "deadline"
    segment = account(env, team).segments[0]
    assert segment.cause == budget_clock.SUSPEND
    assert segment.suspend_s == pytest.approx(SLEEP, abs=TOL)
    assert segment.charged_s == pytest.approx(600.0, abs=TOL)
    assert segment.overrun_s == pytest.approx(0.0, abs=TOL)
    assert not segment.grace_incident
    deadline = segment.started + SLEEP + 600.0
    assert ended["deadline"] == pytest.approx(deadline, abs=TOL)
    sent = {entry["signal"]: entry["at"] for entry in ended["signals"]}
    assert sent == {"SIGINT": pytest.approx(deadline, abs=TOL)}
    assert made["runtime"].handles[0].signals == ["SIGINT"]
    assert incidents(env.journal) == []  # no deadline_lag, no kill_grace
    # budget.json, read after the sleep: the deadline moved by it, the time left did not shrink
    (published,) = seen
    assert budget_clock.parse_utc(published["deadline_utc"]) == pytest.approx(deadline, abs=1)
    assert published["remaining_seconds"] == pytest.approx(240.0, abs=31)


def test_a_host_sleep_in_the_kill_grace_is_no_failed_kill(tmp_path, rehearsal_journal):
    """A sleep after SIGINT: the rest of the grace is the session's own time, so SIGTERM and
    SIGKILL come that much later, and the overrun leaves the sleep out."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    class SleepsAtInterrupt(Recording):
        def launch(self, req, spec=None, **options):
            handle = super().launch(req, spec, **options)
            interrupt = handle.interrupt

            def then_sleep():
                sent = interrupt()
                env.clock.suspend(3600.0)
                return sent

            handle.interrupt = then_sleep
            return handle

    def hangs(req):
        return scripted([(1.0, init(req.session_id))], hang=True, stop_on="kill")

    runner, made = make_runner(env, Plan(hangs), budget=600.0, runtime_class=SleepsAtInterrupt)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    assert made["runtime"].handles[0].signals == ["SIGINT", "SIGTERM", "SIGKILL"]
    (ended,) = records(env.journal, "segment_ended", team)
    segment = account(env, team).segments[0]
    deadline = segment.started + 600.0
    assert ended["deadline"] == pytest.approx(deadline, abs=TOL)
    sent = {entry["signal"]: entry["at"] for entry in ended["signals"]}
    assert sent["SIGINT"] == pytest.approx(deadline, abs=TOL)
    assert sent["SIGTERM"] == pytest.approx(deadline + 3600.0 + STEP, abs=TOL)
    assert sent["SIGKILL"] == pytest.approx(deadline + 3600.0 + 2 * STEP, abs=TOL)
    assert segment.suspend_s == pytest.approx(3600.0, abs=TOL)
    assert segment.charged_s == pytest.approx(600.0, abs=TOL)
    assert segment.overrun_s == pytest.approx(2 * STEP, abs=TOL)
    assert not segment.grace_incident
    assert incidents(env.journal) == []


def test_a_host_sleep_before_init_is_no_init_gate_failure(tmp_path, rehearsal_journal):
    """The init timeout is the session's own time: a sleep before its init fails no gate."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def build(req):
        return scripted(
            [
                (0.5, lambda _r: env.clock.suspend(3600.0)),
                (60.0, init(req.session_id)),
                (61.0, assistant("exec_command")),
                (598.0, lambda _r: done(stage)),
                (600.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["outcome"] == "done" and ended["fault"] is None
    gates = [r for r in records(env.journal, "segment_probed", team) if r["probe"] == "init_gate"]
    assert [gate["passed"] for gate in gates] == [True]
    segment = account(env, team).segments[0]
    assert segment.suspend_s == pytest.approx(3600.0, abs=TOL)
    assert segment.charged_s == pytest.approx(600.0, abs=TOL)


def test_a_session_ending_right_after_a_host_sleep_is_charged_its_awake_time(
    tmp_path, rehearsal_journal
):
    """No heartbeat sees the sleep: the host sleeps after the session's last event and it exits
    the moment the host wakes. The segment closes with the sleep as of the session's own end."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (299.0, lambda _r: done(stage)),
                (300.0, result()),
                (300.0, lambda _r: env.clock.suspend(SLEEP)),  # then it exits, unwatched
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["outcome"] == "done"
    segment = account(env, team).segments[0]
    assert segment.suspend_s == pytest.approx(SLEEP, abs=TOL)
    assert segment.charged_s == pytest.approx(300.0, abs=TOL)
    assert incidents(env.journal) == []


def test_a_stall_open_across_a_host_sleep_is_credited_once(tmp_path, rehearsal_journal):
    """The stall is timed on the monotonic clock, so a sleep inside it is the sleep's credit
    alone: never counted twice, never charged."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (5.0, assistant("exec_command")),
                (100.0, rate_limited()),
                (400.0, lambda _r: env.clock.suspend(SLEEP)),
                (700.0, assistant("exec_command")),  # the stall ends: 600 s of it awake
                (998.0, lambda _r: done(stage)),
                (1000.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    segment = account(env, team).segments[0]
    assert segment.cause == f"{budget_clock.RATE_LIMIT}+{budget_clock.SUSPEND}"
    assert segment.stall_s == pytest.approx(600.0, abs=TOL)
    assert segment.suspend_s == pytest.approx(SLEEP, abs=TOL)
    assert segment.charged_s == pytest.approx(400.0, abs=TOL)
    assert segment.ended - segment.started == pytest.approx(1000.0 + SLEEP, abs=TOL)


def test_an_organizer_kill_owes_its_lost_work_without_the_host_sleep(tmp_path, rehearsal_journal):
    """The in-flight work an organizer kill destroyed is the session's awake time since its last
    event; the host's sleep inside it is credited apart."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def dies(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (61.0, assistant("exec_command")),
                (200.0, lambda _r: env.clock.suspend(3600.0)),
            ],
            exit_code=1,
            tail_seconds=161.0,
        )

    evidence = Evidence(kills=(4, 5), events=QUIET, kernel=oom_line("x"))
    plan = Plan(teams={team: [dies, finishing(env.stages)]})
    runner, _ = make_runner(env, plan, evidence=evidence)
    runner.run()
    first = records(env.journal, "segment_ended", team)[0]
    assert first["outcome"] == "organizer_kill"
    assert first["segment"]["suspend_s"] == pytest.approx(3600.0, abs=TOL)
    assert first["segment"]["charged_s"] == pytest.approx(361.0, abs=TOL)
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
    assert credit["credit"]["seconds"] == pytest.approx(300.0, abs=TOL)


def test_a_halt_credit_leaves_out_the_host_sleep(tmp_path, rehearsal_journal):
    """A runner halt owes the work since the session's last event, up to the last heartbeat; a
    sleep between the two is already the segment's own credit."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def organizer_bug(_req):
        raise RuntimeError("an organizer bug in the runner's own code")

    def long_session(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (500.0, assistant("exec_command")),
                (600.0, lambda _r: env.clock.suspend(SLEEP)),
                (1205.0, organizer_bug),
            ],
            hang=True,
        )

    first, _ = make_runner(env, Plan(teams={team: [long_session]}))
    with pytest.raises(round_mod.RunnerHalted, match="organizer bug"):
        first.run()
    (halt,) = incidents(env.journal, "runner_halt")
    assert halt["sessions"][team]["last_event_suspend"] == 0.0
    env.clock.advance(300.0)
    second, _ = make_runner(env, Plan(finishing(env.stages)))
    assert set(second.run().values()) == {round_mod.TeamState.CLOSED}
    segment = account(env, team).segments[0]
    assert segment.suspend_s == pytest.approx(SLEEP, abs=TOL)
    assert segment.charged_s == pytest.approx(1200.0, abs=1.0)
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.ORGANIZER_BUG
    assert credit["credit"]["seconds"] == pytest.approx(1200.0 - 500.0, abs=1.0)


def test_the_deadline_never_comes_from_a_team_file(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def forge(_req):
        later = budget_clock.format_utc(START + 86_400.0)
        forged = {
            "schema": budget_clock.PUBLIC_SCHEMA,
            "deadline_utc": later,
            "remaining_seconds": 1e5,
        }
        (stage.clock / budget_clock.PUBLIC_NAME).write_text(json.dumps(forged))
        _write(stage.lane / kit.OUTBOX / "DEADLINE", later.encode())

    def hangs(req):
        return scripted([(1.0, init(req.session_id)), (100.0, forge)], hang=True)

    runner, _ = make_runner(env, Plan(hangs), budget=600.0)
    runner.run()
    (ended,) = records(env.journal, "segment_ended", team)
    started = account(env, team).segments[0].started
    assert ended["signals"][0]["signal"] == "SIGINT"
    assert ended["signals"][0]["at"] == pytest.approx(started + 600.0, abs=TOL)


def test_a_recovery_after_the_deadline_step_counts_no_later_receipt(tmp_path, rehearsal_journal):
    """I5's other side: the runner had acted on the deadline (the kill grace was running) when it
    died, so a receipt found at recovery is late, and never counts."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def bug(_r):
        raise RuntimeError("the runner dies in the kill grace")

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (640.0, lambda _r: evaluate(stage, 3)),
                (640.0, lambda _r: submit(stage, 3)),
                (650.0, bug),
            ],
            hang=True,
            stop_on="kill",
        )

    first, _ = make_runner(env, Plan(build), budget=600.0)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    second, made = make_runner(env, Plan(), budget=600.0)
    assert second.run() == {team: round_mod.TeamState.CLOSED}
    (received,) = finals(env.journal, team)
    assert received["recovered"] and not received["on_time"] and received["counts"] is False
    # the halt came after the deadline step: it cost the team nothing, so nothing is owed back
    assert records(env.journal, "credit_granted", team) == []
    assert made["runtime"].requests == []


def test_an_exit_past_a_deadline_the_runner_had_not_seen_is_an_incident(
    tmp_path, rehearsal_journal
):
    """I2 at the exit step: the runner is held up past the deadline and the session ends before it
    looks; the exit is then the deadline step, and the receipt it finds counts -- late."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    state = {"armed": False}

    class Lagging(Recording):
        def launch(self, req, spec=None, **options):
            handle = super().launch(req, spec, **options)
            events = handle.events

            def lagging(heartbeat=None):
                if state["armed"]:  # the runner is busy for 60 s; the team writes and exits
                    state["armed"] = False
                    env.clock.sleep(60.0)
                    evaluate(stage, 4)
                    submit(stage, 4)
                    handle.kill()
                return events(heartbeat)

            handle.events = lagging
            return handle

    def build(req):
        return scripted(
            [(1.0, init(req.session_id)), (560.0, lambda _r: state.update(armed=True))],
            hang=True,
        )

    runner, _ = make_runner(env, Plan(build), budget=600.0, runtime_class=Lagging)
    runner.run()
    harvested = records(env.journal, "submission_received", team)[0]
    assert harvested["on_time"] and harvested["deadline_step"]
    (lag,) = incidents(env.journal, "deadline_lag")
    assert lag["late_by_s"] == pytest.approx(30.0, abs=1)  # beat at 570, held to 630
    assert lag["receipt_sha256"] == harvested["receipt_sha256"]


def test_a_broken_ledger_pass_never_refutes_a_receipt(tmp_path, rehearsal_journal):
    """I6: a pass that did not take the team's ledger in full (``broken``) cannot refute."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    broken = Witness(env.stage_map, env.witness_out, code=8)

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (60.0, lambda _r: submit(stage, 6)),  # never evaluated: the copy says no
                (120.0, lambda _r: done(stage)),
                (121.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build), witness=broken)
    runner.run()
    (received,) = records(env.journal, "submission_received", team)
    assert received["counts"] is None  # still pending: no clean pass refuted it
    clean, _ = make_runner(env, Plan())
    clean.run()
    (final,) = finals(env.journal, team)
    assert final["rejudged_of"] and final["confirmed"] is False and final["counts"] is False


def test_a_receipt_pending_at_the_end_is_judged_before_the_run_returns(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def outage(_r):
        env.witness.down = True

    def restore(_r):
        env.witness.down = False

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (100.0, outage),
                (100.0, lambda _r: evaluate(stage, 1)),
                (100.0, lambda _r: submit(stage, 1)),
                (400.0, lambda _r: done(stage)),
                (400.0, restore),
                (401.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build))
    runner.run()
    (final,) = finals(env.journal, team)
    assert final["rejudged_of"] and final["counts"] is True


def test_a_parked_team_repaired_while_the_runner_runs_goes_back_in(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = round_mod.salted_order(env.stages, SALT)
    repaired = {"done": False}

    def probe(spec):  # the first team's jail is broken until the organizer repairs it
        if spec.team == first and not repaired["done"]:
            return probes.ProbeReport(False, {"mounts": False}, "a mount is missing")
        return probes.ProbeReport(True, {"mounts": True}, "ok")

    def repairs(req):
        stage = env.stages[req.team]

        def fix(_r):
            if incidents(env.journal, "parked"):
                repaired["done"] = True
                round_mod.grant_repair(env.journal, ROUND, first, reason="mount fixed")

        return scripted(
            [(1.0, init(req.session_id))]
            + [(600.0 * k, fix) for k in range(1, 5)]
            + [(2999.0, lambda _r: done(stage)), (3000.0, result())]
        )

    plan = Plan(finishing(env.stages), {second: [repairs]})
    runner, made = make_runner(env, plan, probe=probe, budget=7200.0, concurrency=2)
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    assert [r.team for r in made["runtime"].requests].count(first) == 1
    assert len(incidents(env.journal, "parked")) == 1


def test_the_idle_classification():
    def receipt(**changes):
        base = dict(
            exit_code=0, subtype="success", started=0.0, ended=1.0, stall_seconds=0.0,
            models_seen=(), tool_names=(), cost_usd=0.0, init_ok=True,
        )  # fmt: skip
        return streams.SessionReceipt(**{**base, **changes})

    assert round_mod._activity(receipt(), 0) == "idle"
    assert round_mod._activity(receipt(tool_names=("Bash",)), 0) == "working"
    assert round_mod._activity(receipt(is_error=True), 0) == "neutral"
    assert round_mod._activity(receipt(stalls=1), 0) == "neutral"
    assert round_mod._activity(receipt(subtype="error_during_execution"), 0) == "neutral"
    assert round_mod._activity(receipt(), 1) == "neutral"


def test_the_default_memory_hold_reads_mem_available(monkeypatch):
    need = POLICY.host.min_available_ram_gb * round_mod.GIB
    monkeypatch.setattr(probes, "mem_available_bytes", lambda: int(need) - 1)
    assert "MemAvailable" in round_mod._ram_hold(POLICY)
    monkeypatch.setattr(probes, "mem_available_bytes", lambda: int(need))
    assert round_mod._ram_hold(POLICY) is None

    def unreadable():
        raise OSError("no /proc")

    monkeypatch.setattr(probes, "mem_available_bytes", unreadable)
    assert "cannot be read" in round_mod._ram_hold(POLICY)


def test_kill_attribution_and_the_host_evidence(tmp_path):
    """N1: ``organizer`` only when ``memory.events`` was read, holds its ``oom_kill`` line at zero
    (and no group kill), and the kernel names a global OOM kill of the scope."""

    line = oom_line("top40v8-ab")
    assert round_mod.kill_attribution(QUIET, line) == "organizer"
    assert round_mod.kill_attribution({**QUIET, "oom_kill": 1}, line) is None
    assert round_mod.kill_attribution({**QUIET, "oom_group_kill": 1}, line) is None
    assert round_mod.kill_attribution(None, line) is None  # unreadable
    assert round_mod.kill_attribution({}, line) is None  # no oom_kill line: proves nothing
    assert round_mod.kill_attribution(QUIET, None) is None
    assert round_mod.kill_attribution(QUIET, "") is None
    vmstat = tmp_path / "vmstat"
    vmstat.write_text("nr_free_pages 12\noom_kill 7\n")
    evidence = round_mod.SystemHostEvidence(vmstat, cgroup_root=tmp_path / "cg")
    assert evidence.oom_kills() == 7
    assert round_mod.SystemHostEvidence(tmp_path / "absent").oom_kills() is None
    assert evidence.scope_events(None) is None and evidence.kernel_oom_kill(None) is None
    # the scope's memory.events, found through its ControlGroup
    group = tmp_path / "cg" / "user.slice" / "top40v8-ab.scope"
    group.mkdir(parents=True)
    (group / "memory.events").write_text("low 0\nhigh 0\nmax 3\noom 1\noom_kill 1\n")
    evidence._groups["top40v8-ab"] = "/user.slice/top40v8-ab.scope"
    assert evidence.scope_events("top40v8-ab") == {
        "low": 0, "high": 0, "max": 3, "oom": 1, "oom_kill": 1,
    }  # fmt: skip
    (group / "memory.events").unlink()
    assert evidence.scope_events("top40v8-ab") is None  # torn down: nothing proven
    # the kernel log, through the configured dmesg
    log = "\n".join(["[ 1.0] some line", oom_line("top40v8-ab"), "[ 900.0] later"])
    shown = round_mod.SystemHostEvidence(dmesg=(sys.executable, "-c", f"print({log!r})"))
    assert shown.kernel_oom_kill("top40v8-ab") == oom_line("top40v8-ab")
    assert shown.kernel_oom_kill("top40v8-a") is None  # another unit's prefix never matches
    failing = round_mod.SystemHostEvidence(dmesg=(sys.executable, "-c", "raise SystemExit(1)"))
    assert failing.kernel_oom_kill("top40v8-ab") is None
    missing = round_mod.SystemHostEvidence(dmesg=(str(tmp_path / "no-dmesg"),))
    assert missing.kernel_oom_kill("top40v8-ab") is None


def test_the_kernel_oom_line_must_be_a_global_kill_of_that_scope():
    unit = "top40v8-ab"
    assert round_mod.host_oom_kill_line(oom_line(unit), unit) == oom_line(unit)
    assert round_mod.host_oom_kill_line(oom_line(unit, "CONSTRAINT_MEMCG"), unit) is None
    assert round_mod.host_oom_kill_line(oom_line("top40v8-abc"), unit) is None
    assert round_mod.host_oom_kill_line(oom_line(unit).replace("oom-kill:", "x:"), unit) is None
    named_elsewhere = oom_line("other").replace(
        "task=codex", f"oom_memcg=/app.slice/{unit}.scope,task=codex"
    )
    assert round_mod.host_oom_kill_line(named_elsewhere, unit) is None  # not the task's memcg
    assert round_mod.host_oom_kill_line("", unit) is None
    # the latest line wins
    log = "\n".join([oom_line(unit).replace("pid=4242", "pid=1"), oom_line(unit)])
    assert "pid=4242" in round_mod.host_oom_kill_line(log, unit)


def test_memory_events_parse_or_prove_nothing(tmp_path):
    path = tmp_path / "memory.events"
    path.write_text("low 0\nhigh 2\nmax 9\noom 0\noom_kill 0\noom_group_kill 0\ngarbage\nx y\n")
    assert round_mod.parse_memory_events(path) == {**QUIET, "high": 2, "max": 9}
    assert round_mod.parse_memory_events(tmp_path / "absent") is None
    path.write_bytes(b"\xff\xfe")
    assert round_mod.parse_memory_events(path) is None


def test_a_team_that_blows_its_own_memorymax_then_kills_itself_is_charged(
    tmp_path, rehearsal_journal
):
    """Probe ``test_p_own_memorymax_kill_with_collected_scope_is_charged`` (N1): ``/proc/vmstat``
    rises with the team's own memcg kill and the scope is gone when the runner looks -- no
    positive evidence, so the team pays, and its budget never grows."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    rounds = 4

    def sabotage(req):  # 300 s of silence (a tool call that blows its own MemoryMax), then
        return scripted(  # kill -9 $PPID: exit 137, no result
            [(1.0, init(req.session_id)), (5.0, assistant("exec_command"))],
            exit_code=137,
            tail_seconds=300.0,
        )

    class Counter(Evidence):  # vmstat's oom_kill rises once per segment; the scope is collected
        def __init__(self):
            super().__init__()
            self.n = 0

        def oom_kills(self):
            self.n += 1
            return self.n // 2

    plan = Plan(teams={team: [sabotage] * rounds + [finishing(env.stages, at=60.0)]})
    runner, _ = make_runner(env, plan, budget=3600.0, evidence=Counter())
    runner.run()
    assert records(env.journal, "credit_granted", team) == []
    left = account(env, team).peek(env.clock.time())["remaining_seconds"]
    assert left < 3600.0 - rounds * 300.0
    kills = incidents(env.journal, "oom_kill")
    assert len(kills) == rounds and {k["attribution"] for k in kills} == {"unadjudicated"}
    assert all(k["scope_events"] is None and k["kernel_line"] is None for k in kills)


def test_the_real_host_evidence_of_a_collected_scope_proves_nothing():
    """Probe ``test_p_real_scope_result_of_a_collected_scope`` (N1), on this host's own
    ``systemctl`` and ``dmesg``: a scope that no longer exists yields nothing positive."""

    evidence = round_mod.SystemHostEvidence()
    unit = f"top40v8-reviewprobe{secrets.token_hex(3)}"
    events = evidence.scope_events(unit)
    kernel = evidence.kernel_oom_kill(unit)
    assert events is None and kernel is None
    assert round_mod.kill_attribution(events, kernel) is None


# --------------------------------------------------------------------------------------------------
# repairs (I7)


def test_a_fresh_session_repair_ends_a_resume_that_can_never_succeed(tmp_path, rehearsal_journal):
    """A lost transcript causes bounded configuration failures. An organizer repair before the
    parking threshold journals ``fresh_session`` and the next attempt starts a new session."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def lost(req):
        if req.resume:  # the transcript is gone: the CLI never comes up
            if len(records(env.journal, "infrastructure_fault", team)) == 2:
                round_mod.grant_repair(env.journal, ROUND, team, reason="transcript lost")
            return scripted([(2.0, assistant())], hang=True)
        return finishing(env.stages)(req)

    plan = Plan(lost, {team: [ending()]})
    runner, made = make_runner(env, plan)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    resumes = [r.resume for r in made["runtime"].requests]
    assert resumes[0] is False and resumes[-1] is False and all(resumes[1:-1])
    assert len(resumes) >= 4
    assert made["runtime"].requests[-1].session_id != made["runtime"].requests[0].session_id
    (repair,) = records(env.journal, "repair_granted")
    assert repair["action"] == round_mod.FRESH_SESSION and repair["team"] == team
    assert incidents(env.journal, "parked") == []


def test_grant_repair_refuses_what_it_cannot_do(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    with pytest.raises(round_mod.RoundRefused, match="never opened"):
        round_mod.grant_repair(env.journal, ROUND, CANARIES[0], reason="x")
    make_runner(env, Plan())[0].open()
    with pytest.raises(round_mod.RoundRefused, match="not a team"):
        round_mod.grant_repair(env.journal, ROUND, "canary-09", reason="x")
    with pytest.raises(round_mod.RoundError, match="actions"):
        round_mod.grant_repair(env.journal, ROUND, CANARIES[0], reason="x", action="reboot")
    with pytest.raises(round_mod.RoundError, match="reason"):
        round_mod.grant_repair(env.journal, ROUND, CANARIES[0], reason=" ")
    with pytest.raises(round_mod.RoundError, match="verdict"):
        round_mod.grant_repair(
            env.journal, ROUND, CANARIES[0], reason="x", action="settle_receipt",
            receipt_sha256="0" * 64,
        )  # fmt: skip
    with pytest.raises(round_mod.RoundRefused, match="no pending receipt"):
        round_mod.grant_repair(
            env.journal, ROUND, CANARIES[0], reason="x", action="settle_receipt",
            receipt_sha256="0" * 64, counts=True,
        )  # fmt: skip
    assert records(env.journal, "repair_granted") == []


# --------------------------------------------------------------------------------------------------
# the gate


def test_runner_refuses_without_activated_a1(tmp_path, monkeypatch):
    path = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    new_journal(path, "rehearsal_started")  # a rehearsal flag never authorises real teams
    env = make_env(tmp_path, POLICY.teams, path)
    built = []
    runner = round_mod.RoundRunner(
        env.journal,
        env.root,
        round_mod.RoundConfig(ROUND, "research", 21600.0, 2, SALT),
        runtime_factory=lambda timebase: built.append(timebase),
        clock_factory=lambda: env.clock,
        stage_map=env.stage_map,
        witness_out=env.witness_out,
        witness=env.witness,
        probe=Probe(),
    )
    before = path.read_bytes()
    with pytest.raises(round_mod.RoundRefused, match="activated_a1"):
        runner.run()
    with pytest.raises(round_mod.RoundRefused, match="activated_a1"):
        runner.open()
    assert path.read_bytes() == before and built == [] and env.witness.calls == []
    assert not (env.root / "clocks").exists()


def test_a_bare_or_broken_activated_a1_never_opens_a_real_round(tmp_path, monkeypatch):
    """R-ACTIVE-CHECK (Task 32): an ``activated_a1`` the journal holds is not enough -- its signed
    record must exist, verify and still describe what runs."""

    path = tmp_path / "bare" / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    monkeypatch.setattr(
        freeze_record,
        "DEFAULT_KEY_PATH",
        finals_fixtures.write_key(tmp_path / "key" / "signing.key"),
    )
    new_journal(path, "activated_a1")  # a payload with no record behind it
    with pytest.raises(round_mod.RoundRefused, match="activation A1 does not hold"):
        round_mod.activation_mode(path, POLICY.teams)
    real = activated_journal(tmp_path / "real", monkeypatch)
    assert round_mod.activation_mode(real, POLICY.teams) == round_mod.ACTIVATED
    bound = tmp_path / "real" / "checkout" / "src/crypto_trade/tournament/v8/a1_module.py"
    bound.write_text(bound.read_text() + "# changed after A1\n")
    with pytest.raises(round_mod.RoundRefused, match="changed since A1"):
        round_mod.activation_mode(real, POLICY.teams)


def test_real_teams_run_only_on_the_tournament_journal(tmp_path, monkeypatch):
    elsewhere = new_journal(tmp_path / "scratch" / "journal.jsonl", "activated_a1")
    monkeypatch.setattr(probes, "JOURNAL", tmp_path / "private" / "journal.jsonl")
    env = make_env(tmp_path, POLICY.teams, elsewhere)
    runner, made = make_runner(env, Plan(finishing(env.stages)), budget=21600.0, concurrency=2)
    with pytest.raises(round_mod.RoundRefused, match="tournament journal"):
        runner.run()
    assert made == {}


def test_a_rehearsal_never_runs_on_the_tournament_journal(tmp_path, monkeypatch):
    path = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    new_journal(path, "activated_a1", "rehearsal_started")
    env = make_env(tmp_path, CANARIES[:1], path)
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    with pytest.raises(round_mod.RoundRefused, match="own journal"):
        runner.run()
    assert made == {}


def test_a_link_to_the_tournament_journal_is_the_tournament_journal(tmp_path, monkeypatch):
    """M3: an alias of ``probes.JOURNAL`` is never "another journal" for a rehearsal."""

    path = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    new_journal(path, "rehearsal_started")
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(path)
    env = make_env(tmp_path, CANARIES[:1], alias)
    runner, made = make_runner(env, Plan(finishing(env.stages)), activation_required=False)
    with pytest.raises(round_mod.RoundRefused, match="own journal"):
        runner.run()
    assert made == {}


def test_a_rehearsal_needs_its_flag_unless_waived(tmp_path):
    path = new_journal(tmp_path / "rehearsal" / "journal.jsonl")
    env = make_env(tmp_path, CANARIES[:1], path)
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    with pytest.raises(round_mod.RoundRefused, match="rehearsal_started"):
        runner.run()
    assert made == {}
    waived, made = make_runner(env, Plan(finishing(env.stages)), activation_required=False)
    assert set(waived.run().values()) == {round_mod.TeamState.CLOSED}
    assert records(path, "round_opened")[0]["mode"] == round_mod.WAIVED


def test_a_mixed_stage_map_is_refused(tmp_path):
    path = new_journal(tmp_path / "rehearsal" / "journal.jsonl", "rehearsal_started")
    env = make_env(tmp_path, ("canary-01", "team-01"), path)
    runner, _ = make_runner(env, Plan())
    with pytest.raises(round_mod.RoundRefused, match="mixes"):
        runner.run()


def test_a_real_round_runs_every_team_on_the_policy_budget(tmp_path, real_journal):
    env = make_env(tmp_path, POLICY.teams[:14], real_journal)
    runner, _ = make_runner(env, Plan(), budget=21600.0, concurrency=2)
    with pytest.raises(round_mod.RoundRefused, match="not provisioned"):
        runner.run()
    shutil.rmtree(env.stage_map.parent)
    shutil.rmtree(jail.STAGE_ROOT)
    env = make_env(tmp_path, POLICY.teams, real_journal)
    runner, _ = make_runner(env, Plan(), budget=3600.0, concurrency=2)
    with pytest.raises(round_mod.RoundRefused, match="policy's budget"):
        runner.run()
    # a re-thesis is a loop inside the thesis round, never a round of its own
    rethesis = POLICY.budget.rethesis_minutes * 60.0
    runner, _ = make_runner(env, Plan(), budget=rethesis, concurrency=2, kind="thesis")
    with pytest.raises(round_mod.RoundRefused, match="policy's budget"):
        runner.run()
    assert round_mod.allowed_budgets("thesis") == (POLICY.budget.thesis_minutes * 60.0,)
    assert records(real_journal, "round_opened") == []


# --------------------------------------------------------------------------------------------------
# opening and closing


@pytest.mark.parametrize("differs", ["kit", "mount"])
def test_open_asserts_one_kit_and_one_mount(tmp_path, rehearsal_journal, differs):
    other = {"canary-02": "c" * 64}
    options = {"kits": other} if differs == "kit" else {"mounts": other}
    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal, **options)
    runner, made = make_runner(env, Plan(finishing(env.stages)))
    with pytest.raises(round_mod.RoundRefused, match="one kit on one mount"):
        runner.open()
    with pytest.raises(round_mod.RoundRefused, match="one kit on one mount"):
        runner.run()
    assert records(env.journal, "round_opened") == [] and made == {}


def test_open_refuses_a_kit_that_is_not_what_stage_json_records(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    stage = next(iter(env.stages.values()))
    (stage.kit / kit_build.MANIFEST).write_text(json.dumps({"kit_sha256": "d" * 64}))
    runner, _ = make_runner(env, Plan())
    with pytest.raises(round_mod.RoundRefused, match="not the one stage.json records"):
        runner.open()


def test_open_reports_orphans_and_never_deletes_them(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    orphan = Path(jail.STAGE_ROOT) / secrets.token_hex(16)
    orphan.mkdir()
    (orphan / "evidence").write_text("left by a provisioner that died")
    runner, _ = make_runner(env, Plan())
    opened = runner.open()
    assert opened["orphans"] == [orphan.name]
    assert (orphan / "evidence").read_text() == "left by a provisioner that died"
    assert runner.open() == opened  # idempotent: a round opens once


def test_a_round_keeps_the_config_it_opened_with(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    make_runner(env, Plan())[0].open()
    changed, _ = make_runner(env, Plan(), budget=7200.0)
    with pytest.raises(round_mod.RoundError, match="opened with another"):
        changed.run()


def test_close_refuses_until_every_team_is_closed(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    with pytest.raises(round_mod.RoundRefused, match="never opened"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(3,))))
    runner.open()
    with pytest.raises(round_mod.RoundRefused, match="not CLOSED"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    runner.run()
    with round_mod._runner_lock(env.journal, "a test"):
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            round_mod.close_round(
                env.journal,
                ROUND,
                now=env.clock.time(),
                witness=env.witness,
                witness_out=env.witness_out,
            )
    closed = round_mod.close_round(
        env.journal, ROUND, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
    )
    assert set(closed["states"].values()) == {"closed"}
    assert set(closed["submissions"].values()) == {candidate(3)[0]}
    with pytest.raises(round_mod.RoundRefused, match="closed"):
        make_runner(env, Plan())[0].run()


def test_a_second_runner_on_the_journal_is_refused(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    with round_mod._runner_lock(env.journal, "a test"):
        assert round_mod.runner_active(env.journal)
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            make_runner(env, Plan())[0].run()
    assert not round_mod.runner_active(env.journal)


def test_round_config_validation():
    with pytest.raises(round_mod.RoundError, match="names a team"):
        round_mod.RoundConfig("team-03-r1", "research", 1.0, 1, SALT)
    with pytest.raises(round_mod.RoundError, match="kind"):
        round_mod.RoundConfig(ROUND, "holdout", 1.0, 1, SALT)  # type: ignore[arg-type]
    for budget in (0.0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(round_mod.RoundError, match="budget"):
            round_mod.RoundConfig(ROUND, "research", budget, 1, SALT)
    with pytest.raises(round_mod.RoundError, match="concurrency"):
        round_mod.RoundConfig(ROUND, "research", 1.0, 0, SALT)
    with pytest.raises(round_mod.RoundError, match="salt"):
        round_mod.RoundConfig(ROUND, "research", 1.0, 1, "ab")
    assert round_mod.default_budget_seconds("research") == (
        POLICY.budget.research_hours_per_round * 3600
    )
    assert round_mod.default_budget_seconds("thesis") == POLICY.budget.thesis_minutes * 60


# --------------------------------------------------------------------------------------------------
# the replace step (fixture kits and mounts; workspace.replace_stages behind the round's guard)

REFERENCE_COMMIT = "1" * 40
NO_JAILS = lambda: ()  # noqa: E731 - the host check, made in tests


def _restamp(kit_dir: Path, *, commit: str) -> None:
    path = kit_dir / kit_build.MANIFEST
    manifest = json.loads(path.read_text())
    manifest["source"] = {"commit": commit, "dirty": []}
    manifest["kit_sha256"] = kit_build.kit_digest(manifest)
    kit_dir.chmod(0o755)
    path.chmod(0o644)
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\n")
    path.chmod(0o444)
    kit_dir.chmod(0o555)


def _reference(root: Path, name: str, *, playbook: str) -> Path:
    docs = root / f"{name}-docs"
    docs.mkdir()
    for doc in kit_build.DOC_NAMES:
        (docs / doc).write_text(f"# {doc}\n", encoding="utf-8")
    (docs / "PLAYBOOK.md").write_text(playbook, encoding="utf-8")
    kit_dir = root / name
    kit_build.materialise(kit_dir, docs=docs, allow_dirty=True)
    _restamp(kit_dir, commit=REFERENCE_COMMIT)
    return kit_dir


@pytest.fixture(scope="module")
def fixture_kits(tmp_path_factory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("round-kits")
    return (
        _reference(root, "kit-a", playbook="# Playbook\n"),
        _reference(root, "kit-b", playbook="# Playbook, fixed\n"),
    )


@pytest.fixture(scope="module")
def fixture_mounts(tmp_path_factory) -> tuple[Path, Path]:
    generation = make_fixture_store(tmp_path_factory.mktemp("round-gen"), weeks=12)
    return make_fixture_mount(generation, "2021-03-01"), make_fixture_mount(
        generation, "2021-03-08"
    )


@pytest.fixture
def provisioned(tmp_path, monkeypatch, fixture_kits, fixture_mounts, rehearsal_journal):
    """Two rehearsal stages provisioned for real (kit A, mount 0); materialise copies a kit."""

    current = {"kit": fixture_kits[0]}

    def materialise(dest, *args, **kwargs):
        shutil.copytree(current["kit"], dest)
        return kit_build.verify_kit(dest)

    monkeypatch.setattr(kit_build, "materialise", materialise)
    organizer = tmp_path / "organizer"
    organizer.mkdir(mode=0o700)
    stage_map = organizer / "stage-map.json"
    for team in CANARIES[:2]:
        workspace.provision(
            team,
            mount_root=fixture_mounts[0],
            kit_manifest=fixture_kits[0],
            policy=POLICY,
            stage_map=stage_map,
            rehearsal=True,
        )
    current["kit"] = fixture_kits[1]
    return stage_map


def _identity(stage_map: Path) -> dict[str, tuple[str, str]]:
    out = {}
    for team, stage in workspace.load_stages(stage_map).items():
        manifest = json.loads(stage.manifest.read_text())
        out[team] = (kit_build.verify_kit(stage.kit).kit_sha256, manifest["mount"]["id"])
        assert stage.data_bind.is_dir() and sorted(os.listdir(stage.data)) == [stage.data_bind.name]
    return out


def _aside(stage_map: Path) -> list[Path]:
    return [
        path
        for stage in workspace.load_stages(stage_map).values()
        for path in stage.root.iterdir()
        if path.name.startswith((".kit.", ".data."))
    ]


def _replace(stage_map, kits, mounts, journal_path, **options):
    return round_mod.replace_stages(
        stage_map,
        kit_manifest=kits[1],
        mount_root=mounts[1],
        journal_path=journal_path,
        reason=options.pop("reason", "kit fix: the playbook"),
        live_jails=options.pop("live_jails", NO_JAILS),
        **options,
    )


def test_replace_swaps_every_stage(provisioned, fixture_kits, fixture_mounts, rehearsal_journal):
    old = _identity(provisioned)
    new_kit = kit_build.verify_kit(fixture_kits[1]).kit_sha256
    new_mount = fixture_mounts[1].name.removeprefix("is-")
    done = _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    assert done["stages"] == 2 and done["kit_sha256"] == new_kit
    assert set(_identity(provisioned).values()) == {(new_kit, new_mount)}
    assert round_mod.stage_identity(workspace.load_stages(provisioned)) == (new_kit, new_mount)
    assert _aside(provisioned) == []
    granted, completed = records(rehearsal_journal, "repair_granted")
    assert granted["reason"] == "kit fix: the playbook" and granted["phase"] == "started"
    assert granted["new"] == {"kit_sha256": new_kit, "mount_id": new_mount}
    assert {(v["kit_sha256"], v["mount_id"]) for v in granted["old"].values()} == set(old.values())
    assert completed["phase"] == "completed" and completed["replace_id"] == granted["replace_id"]
    assert (completed["kit_sha256"], completed["mount_id"], completed["stages"]) == (
        new_kit,
        new_mount,
        2,
    )
    assert round_mod.interrupted_replace(journal.read(rehearsal_journal)) is None


def test_the_replace_step_lives_in_workspace_with_a_public_api(
    provisioned, fixture_kits, fixture_mounts
):
    """M12: ``workspace.replace_stages`` is the step itself; the round only guards and journals."""

    seen = {"guards": 0}

    def guard():
        seen["guards"] += 1

    result = workspace.replace_stages(
        provisioned,
        kit_manifest=fixture_kits[1],
        mount_root=fixture_mounts[1],
        policy=POLICY,
        guard=guard,
        before_swap=lambda plan: seen.update(plan=plan),
    )
    assert isinstance(result, workspace.ReplaceResult) and result.stages == 2
    assert seen["plan"]["new"]["kit_sha256"] == result.kit_sha256
    assert seen["guards"] == 2  # before the build, and again just before the swap


def test_the_replace_step_has_no_unguarded_path(provisioned, fixture_kits, fixture_mounts):
    """N6: ``guard`` is required -- no default, so no caller skips it -- and is checked again
    just before the swap: a refusal then removes every aside tree and changes nothing."""

    before = _identity(provisioned)
    options = {"kit_manifest": fixture_kits[1], "mount_root": fixture_mounts[1], "policy": POLICY}
    with pytest.raises(TypeError, match="guard"):
        workspace.replace_stages(provisioned, **options)  # type: ignore[call-arg]
    with pytest.raises(workspace.WorkspaceError, match="guard"):
        workspace.replace_stages(provisioned, guard=None, **options)  # type: ignore[arg-type]
    calls = []

    def second_refuses():
        calls.append(len(calls))
        if len(calls) == 2:
            raise round_mod.RoundRefused("a session started during the build")

    swapped = []
    with pytest.raises(round_mod.RoundRefused, match="during the build"):
        workspace.replace_stages(
            provisioned, guard=second_refuses, before_swap=swapped.append, **options
        )
    assert calls == [0, 1] and swapped == []
    assert _identity(provisioned) == before and _aside(provisioned) == []


def test_replace_refuses_a_session_that_opens_during_its_build(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal, monkeypatch
):
    before = _identity(provisioned)
    real = workspace._ensure_kit

    def slow(*args, **kwargs):  # a runner launched a session while the kit was being built
        if not records(rehearsal_journal, "segment_launched"):
            journal.append(
                rehearsal_journal,
                "segment_launched",
                {"round_id": ROUND, "team": CANARIES[0], "segment_id": "s001"},
            )
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace, "_ensure_kit", slow)
    with pytest.raises(round_mod.RoundRefused, match="sessions are open"):
        _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    assert _identity(provisioned) == before and _aside(provisioned) == []
    assert records(rehearsal_journal, "repair_granted") == []


def test_an_interrupted_replace_refuses_the_run_until_the_replace_converges(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal, monkeypatch
):
    """The process dies after the swap, while ``stage.json`` is rewritten: ``started`` and no
    completion. The next ``run`` repairs the stages first (``repair_interrupted_replace``); left
    mixed, they refuse it, journaled, until the replace step runs again -- and converges."""

    real = workspace._write_stage_manifest
    calls = []

    def dies(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise SystemExit("killed")  # nothing in the process survives it
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace, "_write_stage_manifest", dies)
    with pytest.raises(SystemExit):
        _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    monkeypatch.setattr(workspace, "_write_stage_manifest", real)
    (started,) = records(rehearsal_journal, "repair_granted")
    assert round_mod.interrupted_replace(journal.read(rehearsal_journal)) == started
    stages = workspace.load_stages(provisioned)
    for _ in range(2):  # refused again until the replace runs: never a silent pass
        with pytest.raises(round_mod.RoundRefused, match="interrupted replace.*replace"):
            round_mod.finish_interrupted_replace(rehearsal_journal, stages)
    found = incidents(rehearsal_journal, "replace_interrupted")
    assert len(found) == 2 and not found[0]["consistent"]
    assert found[0]["replace_id"] == started["replace_id"] and "stage.json" in found[0]["detail"]
    assert not [p for p in _aside(provisioned) if ".old-" in p.name]  # repaired
    _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal, reason="converge")
    assert len(set(_identity(provisioned).values())) == 1 and _aside(provisioned) == []
    assert round_mod.finish_interrupted_replace(rehearsal_journal, stages) is None


def test_the_run_repairs_an_interrupted_replace_before_anything_else(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    journal.append(
        env.journal,
        "repair_granted",
        {"action": "replace_stages", "phase": "started", "replace_id": "r" * 32, "reason": "x"},
    )
    os.rename(stage.root / "kit", stage.root / ".kit.old-dead")  # died between its two renames
    runner, _ = make_runner(env, Plan(finishing(env.stages)))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (repaired,) = incidents(env.journal, "replace_interrupted")
    assert repaired["consistent"] and repaired["replace_id"] == "r" * 32
    assert repaired["identity"] == {"kit_sha256": KIT_SHA, "mount_id": MOUNT_ID}
    kinds = [r.event_type for r in journal.read(env.journal)]
    assert kinds.index(journal.INCIDENT) < kinds.index("round_opened")  # before anything else
    assert (stage.root / "kit").is_dir() and not (stage.root / ".kit.old-dead").exists()
    # repaired once: the next run finds nothing interrupted
    assert round_mod.interrupted_replace(journal.read(env.journal)) is None


def test_a_replace_that_fails_while_building_changes_nothing(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal, monkeypatch
):
    before = _identity(provisioned)
    real = workspace._ensure_data
    calls = []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace, "_ensure_data", flaky)
    with pytest.raises(OSError, match="disk full"):
        _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal, reason="mount")
    assert _identity(provisioned) == before and _aside(provisioned) == []
    assert records(rehearsal_journal, "repair_granted") == []


def test_a_failed_swap_is_rolled_back(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal, monkeypatch
):
    before = _identity(provisioned)
    real = os.rename
    second = sorted(workspace.load_stages(provisioned).values(), key=lambda s: s.team)[1]

    def failing(source, target, *args, **kwargs):
        if Path(target) == second.root / "data" and ".data.new-" in str(source):
            raise OSError("rename failed")
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "rename", failing)
    with pytest.raises(OSError, match="rename failed"):
        _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal, reason="mount")
    monkeypatch.setattr(os, "rename", real)
    assert _identity(provisioned) == before and _aside(provisioned) == []
    assert [i["kind"] for i in incidents(rehearsal_journal)] == ["replace_rolled_back"]
    (started,) = records(rehearsal_journal, "repair_granted")
    assert incidents(rehearsal_journal)[0]["replace_id"] == started["replace_id"]
    assert round_mod.interrupted_replace(journal.read(rehearsal_journal)) is None  # closed


def test_an_interrupted_swap_is_rolled_back_by_the_next_replace(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal
):
    stage = next(iter(workspace.load_stages(provisioned).values()))
    os.rename(stage.root / "kit", stage.root / ".kit.old-dead")  # died between its two renames
    _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal, reason="after a crash")
    assert len(set(_identity(provisioned).values())) == 1 and _aside(provisioned) == []


def test_replace_is_refused_under_a_live_session(
    provisioned, fixture_kits, fixture_mounts, rehearsal_journal, tmp_path, monkeypatch
):
    before = _identity(provisioned)
    journal.append(
        rehearsal_journal,
        "segment_launched",
        {"round_id": ROUND, "team": CANARIES[0], "segment_id": "s001"},
    )
    with pytest.raises(round_mod.RoundRefused, match="sessions are open"):
        _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    journal.append(
        rehearsal_journal,
        "segment_ended",
        {"round_id": ROUND, "team": CANARIES[0], "segment_id": "s001"},
    )
    with round_mod._runner_lock(rehearsal_journal, "a test"):
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    # I8: a runner on another journal in use, a live jail, a journal of the other kind
    other = new_journal(tmp_path / "private" / "journal.jsonl")
    monkeypatch.setattr(probes, "JOURNAL", other)
    with round_mod._runner_lock(other, "the real runner"):
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    with pytest.raises(round_mod.RoundRefused, match="jails are live"):
        _replace(
            provisioned,
            fixture_kits,
            fixture_mounts,
            rehearsal_journal,
            live_jails=lambda: ("top40v8-1a2b3c.scope",),
        )
    with pytest.raises(round_mod.RoundRefused, match="not the journal of"):
        _replace(provisioned, fixture_kits, fixture_mounts, other)
    assert _identity(provisioned) == before
    _replace(provisioned, fixture_kits, fixture_mounts, rehearsal_journal)
    assert set(_identity(provisioned).values()) != set(before.values())


def test_the_live_jail_check_fails_closed(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(round_mod.subprocess, "run", missing)
    with pytest.raises(round_mod.RoundRefused, match="cannot list"):
        round_mod.system_live_jails()


# --------------------------------------------------------------------------------------------------
# fix round 2: lane artifacts (N2), pending receipts at close (N3), recovery (N4, N9), the lock
# (N5), stuck teams (N7), repairs and parking (N8)


def _plant(path: Path, kind: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        target = path.parent / "elsewhere"
        target.write_bytes(b"{}")
        path.symlink_to(target)
    else:
        os.mkfifo(path)


def _unplant(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo"])
@pytest.mark.parametrize("where", ["submission", "done", "candidate"])
def test_a_lane_file_that_is_not_a_regular_file_is_an_invalid_artifact(
    tmp_path, rehearsal_journal, where, kind
):
    """N2: a directory, symlink or FIFO where the runner reads a lane file is the team's invalid
    artifact: an ``incident`` (``lane_artifact``), ignored -- never a halt, never a fault, never
    an organizer bug -- and the round goes on."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]
    sha, _ = candidate(1)
    target = {
        "submission": stage.lane / kit.OUTBOX / kit.SUBMISSION,
        "done": stage.lane / kit.OUTBOX / kit.DONE,
        "candidate": stage.lane / kit.CANDIDATES / sha / kit.STRATEGY,
    }[where]

    def plant(_r):
        if where == "candidate":  # a real receipt, its source swapped for something else
            evaluate(stage, 1)
            submit(stage, 1)
        _plant(target, kind)

    def planting(req):  # ends on its own with the artifact in place (DONE is read at the end)
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command")), (100.0, plant)]
            + [(300.0, result())]
        )

    def cleaning(req):  # the next session removes it, then finishes
        return scripted(
            [(1.0, init(req.session_id)), (2.0, lambda _r: _unplant(target))]
            + [(3.0, assistant("exec_command")), (200.0, lambda _r: done(stage)), (201.0, result())]
        )

    runner, _ = make_runner(env, Plan(teams={team: [planting, cleaning]}))
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (artifact,) = incidents(env.journal, "lane_artifact")
    assert artifact["team"] == team
    assert artifact["path"] == "/".join(target.relative_to(stage.lane).parts)
    assert incidents(env.journal, "runner_halt") == []
    assert records(env.journal, "infrastructure_fault", team) == []
    assert records(env.journal, "credit_granted", team) == []
    outcomes = [e["outcome"] for e in records(env.journal, "segment_ended", team)]
    assert outcomes == ["ended", "done"]  # the round went on to the team's own t8 done
    if where == "candidate":
        (received,) = records(env.journal, "submission_received", team)
        assert received["copied_candidate"] is False


def test_read_lane_file_refuses_every_non_regular_file(tmp_path):
    lane = tmp_path / "lane"
    (lane / "outbox").mkdir(parents=True)
    leaf = lane / "outbox" / "SUBMISSION.json"
    for kind, message in (
        ("directory", "not a regular file"),
        ("fifo", "not a regular file"),
        ("symlink", "cannot be read"),
    ):
        _plant(leaf, kind)
        with pytest.raises(round_mod.LaneFileError, match=message):
            round_mod.read_lane_file(lane, "outbox", "SUBMISSION.json")
    _unplant(leaf)
    leaf.write_bytes(b"x" * 11)
    with pytest.raises(round_mod.LaneFileError, match="larger"):
        round_mod.read_lane_file(lane, "outbox", "SUBMISSION.json", limit=10)
    assert round_mod.read_lane_file(lane, "outbox", "SUBMISSION.json", limit=11) == b"x" * 11
    assert round_mod.read_lane_file(lane, "outbox", "DONE") is None
    shutil.rmtree(lane / "outbox")
    (lane / "outbox").symlink_to(tmp_path)  # a link above the leaf
    with pytest.raises(round_mod.LaneFileError, match="cannot be read"):
        round_mod.read_lane_file(lane, "outbox", "SUBMISSION.json")
    (lane / "outbox").unlink()
    (lane / "outbox").write_text("a file where the outbox belongs")
    with pytest.raises(round_mod.LaneFileError, match="cannot be read"):
        round_mod.read_lane_file(lane, "outbox", "SUBMISSION.json")


def test_a_directory_in_the_outbox_never_halts_the_runner(tmp_path, rehearsal_journal):
    """Probe ``test_p_a_directory_in_the_outbox_halts_the_runner`` (N2): the other team's session
    runs on to its deadline, and no session is killed by a halt."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    saboteur, other = round_mod.salted_order(env.stages, SALT)
    stage = env.stages[saboteur]

    def plant(_r):
        _plant(stage.lane / kit.OUTBOX / kit.SUBMISSION, "directory")

    def sabotage(req):
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command")), (100.0, plant)],
            hang=True,
        )

    def work(req):
        return scripted([(1.0, init(req.session_id)), (2.0, assistant("exec_command"))], hang=True)

    runner, _ = make_runner(env, Plan(work, {saboteur: [sabotage]}), concurrency=2)
    states = runner.run()
    assert states == dict.fromkeys(env.stages, round_mod.TeamState.CLOSED)
    assert incidents(env.journal, "runner_halt") == []
    assert {r["outcome"] for r in records(env.journal, "segment_ended")} == {"deadline"}
    (artifact,) = incidents(env.journal, "lane_artifact")
    assert artifact["team"] == saboteur and artifact["path"] == "outbox/SUBMISSION.json"


def _broken_ledger_round(env: Env, witness) -> tuple[str, round_mod.RoundRunner]:
    """Simulated host ledger damage and an unconfirmed receipt requiring organizer repair."""

    (team,) = env.stages
    stage = env.stages[team]

    def junk(_r):
        with open(stage.ledger, "ab") as handle:
            handle.write(b'{"not": "a ledger record"}\n')

    def fake_receipt(_r):
        sha, source = candidate(9)
        _write(stage.lane / kit.CANDIDATES / sha / kit.STRATEGY, source)
        body = {
            "schema": kit.SUBMISSION_SCHEMA,
            "candidate_sha": sha,
            "ledger_begin": {"sequence": 50, "digest": "1" * 64},
            "ledger_end": {"sequence": 51, "digest": "2" * 64},
        }
        _write(stage.lane / kit.OUTBOX / kit.SUBMISSION, json.dumps(body).encode())

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (50.0, lambda _r: evaluate(stage, 1)),
                (60.0, junk),
                (70.0, fake_receipt),
                (300.0, lambda _r: done(stage)),
                (301.0, result()),
            ]
        )

    runner, _ = make_runner(env, Plan(build), witness=witness)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (received,) = records(env.journal, "submission_received", team)
    assert received["counts"] is None  # pending: the witness cannot judge it while running
    return team, runner


def test_a_broken_host_ledger_keeps_receipts_pending_for_organizer_repair(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    witness = round_mod.CliWitness(env.stage_map, env.witness_out, stage_root=jail.STAGE_ROOT)
    team, runner = _broken_ledger_round(env, witness)
    with pytest.raises(round_mod.RoundRefused, match="receipts the witness cannot judge"):
        runner.close()
    assert finals(env.journal, team)[0]["counts"] is None
    assert records(env.journal, "round_closed") == []
    status, _ = round_mod.witness_status(env.witness_out)
    assert team in status["errors"] and status["tampered"] == []


def test_cli_close_refuses_incomplete_host_evidence(tmp_path, fake_home, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    witness = round_mod.CliWitness(env.stage_map, env.witness_out, stage_root=jail.STAGE_ROOT)
    team, _ = _broken_ledger_round(env, witness)
    result = cli("close", "--round", ROUND, *_paths(env), home=fake_home)
    assert result.returncode != 0
    assert finals(env.journal, team)[0]["counts"] is None
    assert records(env.journal, "round_closed") == []


class Flagging:
    """The in-process witness, its pass narrowed: ``broken`` teams flagged on their own side (bit
    8), ``errors`` teams not taken (bit 1, the organizer's side), and every copy cut short, so no
    receipt can be judged from it."""

    def __init__(self, inner: Witness, *, broken: tuple[str, ...], errors: tuple[str, ...]):
        self.inner, self.broken, self.errors = inner, broken, errors

    def __call__(self, *, reverify: bool = False) -> int:
        code = self.inner(reverify=reverify)
        path = self.inner.out / "status.json"
        status = json.loads(path.read_text())
        status["broken"] = list(self.broken)
        status["errors"] = {team: "the copy cannot be read" for team in self.errors}
        path.write_text(json.dumps(status))
        for team in json.loads(self.inner.stage_map.read_text()).values():
            round_mod.witness_copy(self.inner.out, team).write_bytes(b"")
        return code | (8 if self.broken else 0) | (1 if self.errors else 0)


def test_only_a_teams_own_findings_refute_its_receipt_at_close(tmp_path, rehearsal_journal):
    """N3: at close, the team the witness flags on its own side (bits 4/8/16) has its pending
    receipt refuted as team-caused; another team's receipt, its copy not taken (bit 1), stays
    pending -- on the organizer's side -- and the refusal names it, and only it."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = round_mod.salted_order(env.stages, SALT)
    env.witness.down = True
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(1,))), concurrency=2)
    runner.run()
    env.witness.down = False
    witness = Flagging(env.witness, broken=(second,), errors=(first,))
    with pytest.raises(round_mod.RoundRefused, match=f"{first}.*settle_receipt") as refused:
        round_mod.close_round(
            env.journal, ROUND, now=env.clock.time(), witness=witness, witness_out=env.witness_out
        )
    assert second not in str(refused.value)
    (final,) = finals(env.journal, second)
    assert final["team_caused"] and final["counts"] is False and final["at_close"]
    assert final["witness_exit"] == 9
    assert finals(env.journal, first)[0]["counts"] is None
    assert records(env.journal, "round_closed") == []
    # a stale status from a failed pass names no one: the bits say what this pass found
    assert round_mod.team_findings(1, {"broken": [first], "tampered": [first]}) == set()
    assert round_mod.team_findings(4, {"broken": [first], "tampered": [second]}) == {second}
    assert round_mod.team_findings(24, {"broken": [first], "oversized": [second]}) == {
        first,
        second,
    }
    assert round_mod.team_findings(8, None) == set()


def test_the_orchestrator_settles_a_pending_receipt(tmp_path, rehearsal_journal):
    """N3: ``repair --action settle_receipt`` -- journaled as ``repair_granted`` with the reason
    verbatim, and as the receipt's final ``submission_received`` -- lets the round close."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    env.witness.down = True
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(1,))))
    runner.run()
    (received,) = records(env.journal, "submission_received", team)
    sha = received["receipt_sha256"]
    reason = "witness host lost its disk; the user read the copy by hand"
    with round_mod._runner_lock(env.journal, "a runner"):
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            round_mod.grant_repair(
                env.journal, ROUND, team, reason=reason, action="settle_receipt",
                receipt_sha256=sha, counts=True,
            )  # fmt: skip
    settled = round_mod.grant_repair(
        env.journal, ROUND, team, reason=reason, action="settle_receipt",
        receipt_sha256=sha, counts=True,
    )  # fmt: skip
    (repair,) = records(env.journal, "repair_granted", team)
    assert repair == {**settled} and repair["reason"] == reason and repair["counts"] is True
    (final,) = finals(env.journal, team)
    assert final["rejudged_of"] == sha and final["settled"] and final["counts"] is True
    assert reason in final["detail"]
    with pytest.raises(round_mod.RoundRefused, match="no pending receipt"):
        round_mod.grant_repair(
            env.journal, ROUND, team, reason=reason, action="settle_receipt",
            receipt_sha256=sha, counts=False,
        )  # fmt: skip
    with pytest.raises(round_mod.RoundRefused, match="final host witness is incomplete"):
        runner.close()  # settling a receipt never substitutes for a complete trial count
    env.witness.down = False
    closed = runner.close()
    assert closed["submissions"] == {team: candidate(1)[0]}
    with pytest.raises(round_mod.RoundRefused, match="closed"):
        round_mod.grant_repair(env.journal, ROUND, team, reason="late")


def test_cli_repair_settles_a_receipt(tmp_path, fake_home, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    env.witness.down = True
    make_runner(env, Plan(finishing(env.stages, submits=(1,))))[0].run()
    (received,) = records(env.journal, "submission_received", team)
    common = ["--round", ROUND, *_paths(env), "--team", team, "--reason", "by hand"]
    bad = cli("repair", *common, "--action", "settle_receipt", "--receipt", "0" * 64,
              "--counts", "true", home=fake_home)  # fmt: skip
    assert bad.returncode == 3 and "no pending receipt" in bad.stderr
    done = cli("repair", *common, "--action", "settle_receipt", "--receipt",
               received["receipt_sha256"], "--counts", "false", home=fake_home)  # fmt: skip
    assert done.returncode == 0, done.stderr
    (final,) = finals(env.journal, team)
    assert final["settled"] and final["counts"] is False


def test_an_init_gate_refusal_left_unjournaled_is_re_derived(
    tmp_path, rehearsal_journal, monkeypatch
):
    """N4: the runner dies after closing a refused segment, before its ``segment_ended``. The
    refusal is in the journal, so recovery re-derives what it owes: the whole segment credited
    ``init_gate``, the fault recorded -- and no halt credit beside it."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def refused(req):
        return scripted(
            [(3.0, init(req.session_id, model="another-model")), (60.0, assistant())],
            hang=True,
        )

    real = round_mod.RoundRunner._note_fault
    calls = {"n": 0}

    def dying(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the runner died before journaling segment_ended")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(round_mod.RoundRunner, "_note_fault", dying)
    first, _ = make_runner(env, Plan(teams={team: [refused]}))
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    monkeypatch.setattr(round_mod.RoundRunner, "_note_fault", real)
    assert records(env.journal, "segment_ended", team) == []
    (probed,) = [p for p in records(env.journal, "segment_probed", team) if p["probe"] != "os"]
    assert probed["passed"] is False
    env.clock.advance(60.0)
    second, _ = make_runner(env, Plan(finishing(env.stages)))
    assert second.run() == {team: round_mod.TeamState.CLOSED}
    ended = records(env.journal, "segment_ended", team)[0]
    assert ended["outcome"] == ended["fault"] == "init_gate"
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.INIT_GATE
    assert credit["credit"]["seconds"] == pytest.approx(ended["segment"]["charged_s"])
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "init_gate" and "re-derived" in fault["detail"]
    assert net_charged(env, team) == pytest.approx(600.0, abs=TOL)


@pytest.mark.parametrize(
    ("log_late", "claim_late", "source"),
    [(-30.0, 120.0, "submitted_utc"), (200.0, None, "stream_log"), (-30.0, -20.0, None)],
    ids=["receipt-claims-late", "log-written-late", "both-on-time"],
)
def test_a_receipt_counted_at_recovery_is_checked_against_the_deadline(
    tmp_path, rehearsal_journal, log_late, claim_late, source
):
    """N9: a receipt the recovery counts may still have been written past the deadline (the runner
    held up before it died). The stream log's mtime and the receipt's own ``submitted_utc`` say
    how late: past the grace, a ``deadline_lag`` incident, ``recovered``."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def bug(_r):
        raise RuntimeError("the runner dies at 580 s")

    def build(req):
        return scripted(
            [
                (1.0, init(req.session_id)),
                (2.0, assistant("exec_command")),
                (575.0, lambda _r: evaluate(stage, 5)),
                (575.0, lambda _r: submit(stage, 5)),
                (580.0, bug),
            ],
            hang=True,
        )

    first, _ = make_runner(env, Plan(build), budget=600.0)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    (launch,) = records(env.journal, "segment_launched", team)
    deadline = budget_clock.parse_utc(launch["launched_utc"]) + 600.0
    log = env.root / "streams" / team / f"{launch['segment_id']}.jsonl"
    log.touch()  # the jail runtime writes it; the scripted one does not
    os.utime(log, (deadline + log_late, deadline + log_late))
    path = stage.lane / kit.OUTBOX / kit.SUBMISSION
    body = json.loads(path.read_bytes())
    if claim_late is not None:
        body["submitted_utc"] = budget_clock.format_utc(deadline + claim_late)
    _write(path, json.dumps(body).encode())
    env.clock.advance(60.0)
    second, _ = make_runner(env, Plan(finishing(env.stages)), budget=600.0)
    second.run()
    assert any(f["counts"] for f in finals(env.journal, team))  # counted all the same
    lag = [i for i in incidents(env.journal, "deadline_lag") if i.get("recovered")]
    if source is None:
        assert lag == []
    else:
        (incident,) = lag
        late = claim_late if source == "submitted_utc" else log_late
        assert incident["source"] == source
        assert incident["late_by_s"] == pytest.approx(late, abs=0.01)


def test_an_alias_of_the_journal_shares_the_runner_lock(tmp_path, monkeypatch):
    """Probe ``test_p_alias_journal_shares_the_runner_lock`` (N5)."""

    real = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", real)
    new_journal(real, "activated_a1")
    alias = tmp_path / "elsewhere" / "journal.jsonl"
    alias.parent.mkdir()
    os.symlink(real, alias)
    assert round_mod.runner_lock_path(alias) == round_mod.runner_lock_path(real)
    with round_mod._runner_lock(real, "the real runner"):
        assert round_mod.runner_active(alias)
        with pytest.raises(round_mod.RoundRefused, match="runner holds"):
            with round_mod._runner_lock(alias, "a second runner"):
                pass


def test_a_team_that_keeps_failing_is_reported_never_parked(tmp_path, rehearsal_journal):
    """N7: every ``STUCK_FAULTS`` consecutive transient faults is an ``incident`` (``stuck``);
    the team keeps backing off at the cap and is never parked (R-FAULT-BACKOFF)."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def dies(req):
        return scripted([(1.0, init(req.session_id)), (5.0, assistant())], exit_code=1)

    stuck = round_mod.STUCK_FAULTS
    plan = Plan(teams={team: [dies] * stuck + [finishing(env.stages)]})
    runner, _ = make_runner(env, plan, budget=7200.0)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (incident,) = incidents(env.journal, "stuck")
    assert incident["team"] == team and incident["consecutive"] == stuck
    assert incident["fault"] == "crash"
    assert incidents(env.journal, "parked") == []
    gaps = [b - a for a, b in itertools.pairwise(launched_at(env, team))]
    assert gaps[-1] >= BACKOFF[-1]  # still at the cap after the incident


def test_a_repair_never_requeues_a_team_whose_slot_is_still_leaving(tmp_path, rehearsal_journal):
    """N8: a parked team's repair lands while its slot has not yet returned: the main loop leaves
    it to that slot (two slots for one team would be two sessions)."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    runner, _ = make_runner(env, Plan(), probe=Probe(fail={"all"}))
    assert runner.run() == {team: round_mod.TeamState.FAULT}
    assert runner._teams[team].parked
    round_mod.grant_repair(env.journal, ROUND, team, reason="mount fixed")
    records_now = journal.read(env.journal)
    queue: collections.deque = collections.deque()
    runner._unpark_repaired(records_now, queue, {team})  # its slot is still busy
    assert list(queue) == [] and runner._teams[team].parked
    runner._unpark_repaired(records_now, queue, set())
    assert list(queue) == [team] and not runner._teams[team].parked


def test_the_accounting_adds_up_across_a_crash_a_halt_and_a_reboot(tmp_path, rehearsal_journal):
    """Probe ``test_p_accounting_adds_up_across_crash_reboot_restart``: every segment's wall time
    is charged, credited or overrun -- nothing lost, nothing counted twice."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def bug(_r):
        raise RuntimeError("organizer bug")

    def long(req):
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command")), (905.0, bug)], hang=True
        )

    plan = Plan(teams={team: [crashing(at=61.0, tail=120.0), long]})
    first, _ = make_runner(env, plan)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    env.clock.advance(300.0)
    env.clock.boot = "boot-b"  # a reboot while the runner was down
    second, _ = make_runner(env, Plan(finishing(env.stages, at=200.0)))
    assert second.run() == {team: round_mod.TeamState.CLOSED}
    clock = account(env, team)
    assert len(clock.segments) == 3
    for segment in clock.segments:
        wall = segment.ended - segment.started
        total = segment.charged_s + segment.credited_s + segment.overrun_s
        assert total == pytest.approx(wall, abs=1e-6)
    assert budget_clock.REBOOT in clock.segments[1].cause


# --------------------------------------------------------------------------------------------------
# the systemd template


def test_the_systemd_unit_is_a_template_never_installed(fake_home):
    text = round_mod.UNIT_TEMPLATE.read_text()
    lines = text.splitlines()
    affinity = [line for line in lines if line.startswith("CPUAffinity=")]
    assert affinity == [f"CPUAffinity={' '.join(map(str, POLICY.host.organizer_cpus))}"]
    assert "Restart=on-failure" in lines
    # a refused gate, a parked or paused round and a configuration error wait for the organizer:
    # never a restart loop (M5); and a start limit bounds a bug that halts every time
    cli_module = _load_cli()
    no_restart = (cli_module.EXIT_REFUSED, cli_module.EXIT_INCOMPLETE, cli_module.EXIT_CONFIG)
    assert f"RestartPreventExitStatus={' '.join(map(str, no_restart))}" in lines
    assert cli_module.EXIT_HALTED not in no_restart and cli_module.EXIT_ERROR not in no_restart
    assert "StartLimitIntervalSec=3600" in lines and "StartLimitBurst=5" in lines
    unit_section = text.split("[Service]")[0]
    assert "StartLimitIntervalSec" in unit_section  # it belongs in [Unit]
    exec_start = (
        "ExecStart=%h/.local/bin/uv run python scripts/top40v8_round.py run --round @ROUND@"
    )
    assert exec_start in lines
    rendered = round_mod.render_unit("r2", repo=Path("/srv/repo"))
    assert "@ROUND@" not in rendered and "--round r2" in rendered
    assert "WorkingDirectory=/srv/repo" in rendered
    assert not (fake_home / ".config" / "systemd").exists()
    with pytest.raises(round_mod.RoundError):
        round_mod.render_unit("team-01")


# --------------------------------------------------------------------------------------------------
# the CLI, as a subprocess


def _load_cli():
    spec = importlib.util.spec_from_file_location("top40v8_round_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli(*args: str, home: Path, timeout: float = 300.0) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home), "OMP_NUM_THREADS": "1", "PYTHONUNBUFFERED": "1"}
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=REPO,
        check=False,
    )


def _paths(env: Env) -> list[str]:
    return [
        "--journal",
        str(env.journal),
        "--stage-map",
        str(env.stage_map),
        "--root",
        str(env.root),
        "--witness-out",
        str(env.witness_out),
        "--salt-dir",
        str(env.stage_map.parent / "salts"),
    ]


@pytest.mark.parametrize(
    ("teams", "events", "message"),
    [
        (CANARIES[:2], (), "rehearsal_started"),
        (POLICY.teams, ("activated_a1",), "tournament journal"),
        (POLICY.teams, ("rehearsal_started",), "tournament journal"),
    ],
    ids=["rehearsal-without-flag", "real-teams-scratch-journal", "real-teams-rehearsal-flag"],
)
@pytest.mark.parametrize("command", ["run", "open"])
def test_cli_refuses_without_activation(tmp_path, fake_home, teams, events, message, command):
    path = new_journal(tmp_path / "scratch" / "journal.jsonl", *events)
    env = make_env(tmp_path, teams, path)
    before = path.read_bytes()
    done = cli(command, "--round", ROUND, "--kind", "research", *_paths(env), home=fake_home)
    assert done.returncode == 3, done.stderr
    assert "REFUSED" in done.stderr and message in done.stderr
    assert path.read_bytes() == before
    assert not env.root.exists() and not env.witness_out.exists()


@pytest.mark.parametrize(
    "late",
    [("field_frozen",), ("field_frozen", journal.SEALED_OBSERVED), (journal.SEALED_OBSERVED,)],
    ids=["frozen", "frozen-and-read", "read"],
)
@pytest.mark.parametrize("command", ["run", "open"])
def test_cli_refuses_a_round_after_the_field_freeze(tmp_path, fake_home, late, command):
    """Finding 5 of the adversarial review (spec R3, Task 38): rounds are added only before any
    holdout read -- once the journal records ``field_frozen`` or ``sealed_observed``,
    ``top40v8_round.py open`` and ``run`` refuse (exit 3), journaling nothing and building
    nothing, whoever would run."""

    path = new_journal(tmp_path / "scratch" / "journal.jsonl", "rehearsal_started", *late)
    env = make_env(tmp_path, CANARIES[:2], path)
    before = path.read_bytes()
    done = cli(command, "--round", ROUND, "--kind", "research", *_paths(env), home=fake_home)
    assert done.returncode == 3, done.stderr
    assert "no round opens or runs after the field freeze" in done.stderr
    assert path.read_bytes() == before
    assert not env.root.exists() and not env.witness_out.exists()


def test_the_finality_gate_checks_every_event_in_an_iterator() -> None:
    with pytest.raises(round_mod.RoundRefused, match="sealed_observed"):
        round_mod.refuse_after_the_freeze(iter(["rehearsal_started", journal.SEALED_OBSERVED]))


def test_a_real_round_never_opens_after_the_sealed_read(tmp_path, monkeypatch) -> None:
    """The reviewer's probe, in process: on the tournament journal with A1 and A2 active, the gate
    admits a real round -- until ``field_frozen`` and ``sealed_observed`` are journaled; then
    ``activation_mode`` (which ``RoundRunner.open`` and ``run`` take first) refuses it."""

    path = activated_journal(tmp_path, monkeypatch)
    assert round_mod.activation_mode(path, POLICY.teams) == round_mod.ACTIVATED
    journal.append(path, "field_frozen", {"note": "test"})
    journal.append(path, journal.SEALED_OBSERVED, {"note": "test"})
    with pytest.raises(round_mod.RoundRefused, match="field_frozen, sealed_observed"):
        round_mod.activation_mode(path, POLICY.teams)


def test_cli_open_status_pause_repair_close(tmp_path, fake_home, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    common = ["--round", ROUND, *_paths(env)]
    opened = cli("open", *common, "--kind", "thesis", "--salt-hex", SALT, home=fake_home)
    assert opened.returncode == 0, opened.stderr
    order = round_mod.salted_order(CANARIES[:3], SALT)
    assert f"order: {', '.join(order)}" in opened.stdout
    (payload,) = records(env.journal, "round_opened")
    assert payload["budget_seconds"] == POLICY.budget.thesis_minutes * 60
    assert payload["concurrency"] == 1 < POLICY.budget.concurrency  # R-ONE-TEAM-AT-A-TIME
    status = cli("status", *common, home=fake_home)
    assert status.returncode == 0 and "open; no runner" in status.stdout
    assert status.stdout.count("queued") == 3
    paused = cli("pause", *common, "--quote", "pause the round", home=fake_home)
    assert paused.returncode == 0, paused.stderr
    assert "paused;" in cli("status", *common, home=fake_home).stdout
    repaired = cli("repair", *common, "--team", order[0], "--reason", "lost", home=fake_home)
    assert repaired.returncode == 0, repaired.stderr
    (repair,) = records(env.journal, "repair_granted")
    assert repair["team"] == order[0] and repair["action"] == round_mod.FRESH_SESSION
    unknown = cli("repair", *common, "--team", "canary-09", "--reason", "x", home=fake_home)
    assert unknown.returncode == 3 and "not a team" in unknown.stderr
    closed = cli("close", *common, home=fake_home)
    assert closed.returncode == 3 and "not CLOSED" in closed.stderr
    assert records(env.journal, "round_closed") == []


def test_cli_config_errors_exit_with_a_code_the_unit_never_restarts(
    tmp_path, fake_home, rehearsal_journal
):
    """M5: a round never opened (``run`` without ``--kind``), a stage map that does not exist."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    done = cli("run", "--round", ROUND, *_paths(env), home=fake_home)
    assert done.returncode == _load_cli().EXIT_CONFIG == 6 and "not open" in done.stderr
    missing = [*_paths(env)]
    missing[missing.index("--stage-map") + 1] = str(tmp_path / "nowhere.json")
    done = cli("run", "--round", ROUND, "--kind", "research", *missing, home=fake_home)
    assert done.returncode == 6, done.stderr


def test_cli_run_passes_the_gate_into_the_production_runner(tmp_path, fake_home, rehearsal_journal):
    """The production wiring, short of any session: the gate passes, the runner opens the round
    and the witness CLI re-verifies at boot; the round is paused, so nothing launches."""

    if set(os.sched_getaffinity(0)) - set(POLICY.host.organizer_cpus):
        pytest.skip("run refuses outside the organizer's CPUs (R-TWO-CPUS)")
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    common = ["--round", ROUND, *_paths(env)]
    opened = cli("open", *common, "--kind", "research", "--budget-seconds", "600", home=fake_home)
    assert opened.returncode == 0, opened.stderr
    assert cli("pause", *common, "--quote", "hold it", home=fake_home).returncode == 0
    done = cli("run", *common, home=fake_home)  # the config is the one round_opened journaled
    assert done.returncode == 4, done.stderr
    assert "canary-01: queued" in done.stdout and "canary-02: queued" in done.stdout
    assert records(env.journal, "round_opened")[0]["budget_seconds"] == 600.0
    assert records(env.journal, "segment_probed") == []
    assert (env.witness_out / "status.json").is_file()  # the witness CLI ran


# --------------------------------------------------------------------------------------------------
# Task 29b: the priority salt, thesis rounds, the collision review, directives, the bounded kill

THESIS_S = round_mod.default_budget_seconds("thesis")
RETHESIS_S = POLICY.budget.rethesis_minutes * 60.0


def make_thesis(
    family: str = "F01",
    inputs: tuple[str, ...] = ("close",),
    *,
    direction: str = "long-short",
    data: tuple[str, ...] = ("bars",),
    mechanism: str = "Winners keep winning for a few weeks.",
) -> dict:
    return {
        "primary_family": family,
        "secondary_families": [],
        "direction": direction,
        "mechanism": mechanism,
        "signals": [{"inputs": list(inputs), "horizon": "7d", "transform": "xs_rank"}],
        "data_used": list(data),
        "selection_rule": "long the top decile and short the bottom decile",
        "stop_logic": "a stop at twice the weekly volatility",
        "regime_expectations": {label: f"what happens in {label}" for label in LABELS},
        "falsifier": "a 1x Sharpe at or below zero in four of the six IS folds",
    }


def register(stage, doc: dict) -> None:
    """What ``t8 thesis register`` leaves: the receipt, in the kit's own shape."""

    canonical, errors = thesis_mod.check(doc)
    assert not errors, errors
    body = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    receipt = {
        "schema": kit.THESIS_RECEIPT_SCHEMA,
        "thesis_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "registered_utc": "2026-10-05T00:00:00.000Z",
        "signal_tokens": sorted(thesis_mod.signal_tokens(canonical)),
        "thesis": canonical,
    }
    _write(stage.lane / kit.OUTBOX / kit.THESIS_RECEIPT, json.dumps(receipt).encode())


def registering(stages, theses: dict, *, at: float = 300.0):
    """A thesis segment: it registers its team's thesis (when it has one), then ``t8 done``."""

    def build(req):
        stage = stages[req.team]
        doc = theses.get(req.team)
        timeline = [(1.0, init(req.session_id)), (5.0, assistant("exec_command"))]
        if doc is not None:
            timeline.append((60.0, lambda _r: register(stage, doc)))
        timeline += [(at - 2, lambda _r: done(stage)), (at - 1, assistant()), (at, result())]
        return scripted(timeline)

    return build


def status_of(stage) -> dict:
    return json.loads((stage.lane / kit.FEEDBACK / kit.THESIS_STATUS).read_text())


def no_reviewer(prompt: str) -> str:
    raise AssertionError("no pair needed a reviewer")


def fake_review(tmp_path: Path, first: bool, second: bool) -> round_mod.FakeReview:
    path = tmp_path / f"fake-{first}-{second}.json"
    path.write_text(json.dumps({"collide": {"1": first, "2": second}, "reason": "scripted"}))
    return round_mod.FakeReview(path)


def thesis_phase(env: Env, theses: dict) -> None:
    runner, _ = make_runner(env, Plan(registering(env.stages, theses)), kind="thesis",
                            budget=THESIS_S)  # fmt: skip
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}


def review(env: Env, reviewer=no_reviewer, **options) -> round_mod.ThesisReviewOutcome:
    return round_mod.thesis_review(
        env.journal, ROUND, stages=env.stages, review=reviewer, now=env.clock.time(), **options
    )


def opened_payload(env: Env) -> dict:
    (payload,) = records(env.journal, "round_opened")
    return payload


def stored_salt(env: Env) -> str:
    path = round_mod.priority_salt_path(env.journal, ROUND)
    return json.loads(path.read_text())["priority_salt"]


# --- the priority salt ----------------------------------------------------------------------------


def test_round_opened_commits_to_a_fresh_private_priority_salt(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    opened = make_runner(env, Plan())[0].open()
    path = round_mod.priority_salt_path(env.journal, ROUND)
    info = path.stat()
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
    salt = stored_salt(env)
    assert len(bytes.fromhex(salt)) == round_mod.PRIORITY_SALT_BYTES >= registry.MIN_SALT_BYTES
    assert salt != opened["salt_hex"] and salt not in env.journal.read_text()
    commitment = registry.commitment_from_round_opened(opened)
    assert commitment == registry.priority_commitment(salt)
    assert opened[registry.ROUND_OPENED_COMMITMENT] == commitment
    # a second journal (a second round r1) never shares the salt
    other = make_env(tmp_path / "b", CANARIES[:2], new_journal(tmp_path / "b" / "j.jsonl",
                                                                "rehearsal_started"))  # fmt: skip
    make_runner(other, Plan())[0].open()
    assert round_mod.priority_salt_path(other.journal, ROUND) != path
    assert stored_salt(other) != salt


def test_a_restart_reuses_the_stored_salt_and_never_mints_another(
    tmp_path, rehearsal_journal, monkeypatch
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    real = journal.append
    calls = {"n": 0}

    def dies(path, event, payload):  # the open dies after storing the salt, before the journal
        if event == "round_opened" and not calls["n"]:
            calls["n"] += 1
            raise OSError("disk full")
        return real(path, event, payload)

    monkeypatch.setattr(round_mod.journal, "append", dies)
    with pytest.raises(OSError):
        make_runner(env, Plan())[0].open()
    minted = stored_salt(env)
    monkeypatch.setattr(round_mod.journal, "append", real)
    opened = make_runner(env, Plan())[0].open()
    assert stored_salt(env) == minted
    assert registry.commitment_from_round_opened(opened) == registry.priority_commitment(minted)
    # a restart reads the stored salt, against the commitment
    make_runner(env, Plan())[0].open()
    path = round_mod.priority_salt_path(env.journal, ROUND)
    body = json.loads(path.read_text())
    path.unlink()
    with pytest.raises(round_mod.RoundRefused, match="missing.*never minted again"):
        make_runner(env, Plan(finishing(env.stages)))[0].run()
    assert not path.exists()  # refused, never minted again
    other = "ab" * 32  # another salt, consistently stored: not the committed one
    path.write_text(json.dumps({**body, "priority_salt": other,
                                "commitment": registry.priority_commitment(other)}))  # fmt: skip
    path.chmod(0o600)
    with pytest.raises(round_mod.RoundRefused, match="does not match the commitment"):
        make_runner(env, Plan(finishing(env.stages)))[0].run()
    path.write_text(json.dumps(body))
    path.chmod(0o644)  # readable by others: not private
    with pytest.raises(round_mod.RoundRefused, match="organizer-private"):
        make_runner(env, Plan(finishing(env.stages)))[0].run()
    path.chmod(0o600)
    path.write_text(json.dumps({**body, "commitment": "0" * 64}))
    with pytest.raises(round_mod.RoundRefused, match="does not hold"):
        make_runner(env, Plan(finishing(env.stages)))[0].run()
    path.write_text(json.dumps(body))
    assert make_runner(env, Plan(finishing(env.stages)))[0].run() == {
        CANARIES[0]: round_mod.TeamState.CLOSED
    }


def test_a_round_opened_without_a_commitment_is_refused(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    opened = make_runner(env, Plan())[0].open()
    bare = {k: v for k, v in opened.items() if k != registry.ROUND_OPENED_COMMITMENT}
    with pytest.raises(round_mod.RoundRefused, match="priority_commitment"):
        round_mod.round_commitment(bare)


# --- thesis rounds --------------------------------------------------------------------------------


def test_a_thesis_round_registers_each_thesis_on_the_one_path(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    docs = {first: make_thesis("F01"), second: make_thesis("F05", ("funding_rate",),
                                                           data=("bars", "funding"))}  # fmt: skip
    runner, made = make_runner(env, Plan(registering(env.stages, docs)), kind="thesis",
                               budget=THESIS_S)  # fmt: skip
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    assert all("Thesis phase" in r.prompt for r in made["runtime"].requests)
    for team, doc in docs.items():
        (registered,) = records(env.journal, "thesis_registered", team)
        canonical, _ = thesis_mod.check(doc)
        expected = registry.registered_payload(team, canonical)
        assert {key: registered[key] for key in expected} == expected
        assert registered["on_time"] and registered["loop"] == 0
        stage = env.stages[team]
        status = status_of(stage)
        assert status["status"] == "registered" and status["thesis_sha256"] == (
            registry.thesis_digest(canonical)
        )
        text = (stage.lane / kit.FEEDBACK / kit.THESIS_STATUS).read_text()
        assert not re.search(r"canary-\d", text) and stage.token not in text
        mode = (stage.lane / kit.FEEDBACK / kit.THESIS_STATUS).stat().st_mode
        assert stat.S_IMODE(mode) == 0o644
    assert net_charged(env, first) == pytest.approx(300.0, abs=TOL)  # the phase is charged


def test_a_refused_or_late_thesis_is_never_registered(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    bad = {**make_thesis("F01"), "primary_family": "F99"}

    def forged(_r):  # a receipt t8 would never write: its thesis fails thesis.check
        receipt = {"schema": kit.THESIS_RECEIPT_SCHEMA, "thesis": bad}
        _write(env.stages[first].lane / kit.OUTBOX / kit.THESIS_RECEIPT,
               json.dumps(receipt).encode())  # fmt: skip

    def refused(req):
        stage = env.stages[req.team]
        return scripted(
            [(1.0, init(req.session_id)), (5.0, assistant("exec_command")), (60.0, forged),
             (298.0, lambda _r: done(stage)), (300.0, result())]
        )  # fmt: skip

    def late(req):  # registers after the deadline step, before SIGTERM ends it
        return scripted(
            [(1.0, init(req.session_id)), (5.0, assistant("exec_command")),
             (THESIS_S + 20.0, lambda _r: register(env.stages[second], make_thesis("F02")))],
            hang=True, stop_on="terminate",
        )  # fmt: skip

    plan = Plan(teams={first: [refused], second: [late]})
    runner, _ = make_runner(env, plan, kind="thesis", budget=THESIS_S)
    runner.run()
    assert records(env.journal, "thesis_registered") == []
    (refusal,) = incidents(env.journal, "thesis_refused")
    assert refusal["team"] == first and "F99" in refusal["detail"]
    assert status_of(env.stages[first])["status"] == "refused"
    assert status_of(env.stages[first])["errors"]
    (lateness,) = incidents(env.journal, "thesis_late")
    assert lateness["team"] == second and lateness["on_time"] is False
    assert status_of(env.stages[second])["status"] == "late"


def test_thesis_status_is_never_written_through_a_link(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(env.stages[first].lane / kit.FEEDBACK)
    (env.stages[first].lane / kit.FEEDBACK).symlink_to(elsewhere)  # the directory: refused
    target = tmp_path / "victim.json"
    target.write_text("untouched")
    (env.stages[second].lane / kit.FEEDBACK / kit.THESIS_STATUS).symlink_to(target)  # replaced
    docs = {first: make_thesis("F01"), second: make_thesis("F02", ("volume",))}
    thesis_phase(env, docs)
    assert list(elsewhere.iterdir()) == [] and target.read_text() == "untouched"
    (refused,) = incidents(env.journal, "feedback_refused")
    assert refused["team"] == first
    written = env.stages[second].lane / kit.FEEDBACK / kit.THESIS_STATUS
    assert not written.is_symlink() and status_of(env.stages[second])["status"] == "registered"
    assert len(records(env.journal, "thesis_registered")) == 2  # registered all the same


def test_a_status_that_would_name_a_team_is_never_written(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    stage = env.stages[CANARIES[0]]
    status = round_mod.thesis_status(
        ROUND, "refused", now=START, errors=["primary_family: canary-02 is not a family"]
    )
    with pytest.raises(ValueError, match="must not name"):
        round_mod.publish_thesis_status(stage, status, env.stages)
    assert not (stage.lane / kit.FEEDBACK / kit.THESIS_STATUS).exists()
    leaky = round_mod.thesis_status(ROUND, "refused", now=START, errors=[stage.token])
    with pytest.raises(ValueError, match="stage token"):
        round_mod.publish_thesis_status(stage, leaky, env.stages)
    fine = round_mod.thesis_status(ROUND, "unregistered", now=START)
    round_mod.publish_thesis_status(stage, fine, env.stages)
    assert status_of(stage)["status"] == "unregistered"


def test_a_rethesis_loop_starts_from_a_fresh_done_baseline(tmp_path, rehearsal_journal):
    """The thesis phase's ``t8 done`` never closes the loop: the directive takes the DONE marker
    as the new baseline, so a loop segment that ends without ``t8 done`` is resumed."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    doc = make_thesis("F01")
    thesis_phase(env, {first: doc, second: {**doc, "mechanism": "The same idea, reworded."}})
    (loser,) = review(env).displaced
    plan = Plan(teams={loser: [ending(at=300.0), registering(env.stages, {})]})
    again, made = make_runner(env, plan, kind="thesis", budget=THESIS_S)
    assert set(again.run().values()) == {round_mod.TeamState.CLOSED}
    outcomes = [r["outcome"] for r in records(env.journal, "segment_ended", loser)]
    assert outcomes[-2:] == ["ended", "done"] and len(made["runtime"].requests) == 2


def test_team_facing_feedback_never_names_a_team_or_a_token(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    stage = env.stages[CANARIES[0]]
    for text in ("yields to canary-02", "TEAM-03 took it", f"see {stage.token}", "team-11"):
        with pytest.raises(ValueError, match="must not"):
            round_mod.assert_blind(text, env.stages)
    round_mod.assert_blind("family labels only: Cross-sectional momentum", env.stages)
    with pytest.raises(registry.RegistryError):
        round_mod.thesis_status(ROUND, "displaced", now=START, directive="canary-02 has it")


# --- the collision review -------------------------------------------------------------------------


def test_a_collision_queues_a_credited_rethesis_loop_with_its_directive(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    doc = make_thesis("F01")
    thesis_phase(env, {first: doc, second: {**doc, "mechanism": "The same idea, reworded."}})
    with pytest.raises(round_mod.RoundRefused, match="no frozen registry.*thesis-review"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    outcome = review(env)  # a deterministic collision: no reviewer is asked
    assert outcome.action == "resolved" and outcome.step == 1 and not outcome.frozen
    (step,) = records(env.journal, "collision_resolved")
    salt = stored_salt(env)
    assert (
        step["salt"] == salt
        and step["commitment"] == opened_payload(env)[registry.ROUND_OPENED_COMMITMENT]
    )
    winner, loser = sorted(CANARIES[:2], key=lambda t: registry.priority(salt, t), reverse=True)
    assert outcome.displaced == (loser,) and outcome.seated == (winner,)
    (directive,) = records(env.journal, "directive_issued")
    assert directive["team"] == loser and directive["loop"] == 1 and directive["step"] == 1
    assert directive["text"] == registry.directive_text(["F01"], 1)
    assert directive["credited"] and directive["rethesis_seconds"] == RETHESIS_S
    view = round_mod.round_views(journal.read(env.journal), ROUND)[loser]
    assert view.state is round_mod.TeamState.QUEUED and view.loop == 1
    assert status_of(env.stages[loser])["status"] == "displaced"
    assert status_of(env.stages[loser])["directive"] == directive["text"]
    assert status_of(env.stages[winner])["status"] == "seated"
    with pytest.raises(round_mod.RoundRefused, match="not CLOSED"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    with pytest.raises(round_mod.RoundRefused, match="still running"):
        review(env)
    # the loop: the directive in the prompt, on a clock of its own (credited)
    charged_before = net_charged(env, loser)
    new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    again, made = make_runner(env, Plan(registering(env.stages, {loser: new})), kind="thesis",
                              budget=THESIS_S)  # fmt: skip
    assert set(again.run().values()) == {round_mod.TeamState.CLOSED}
    (request,) = made["runtime"].requests
    assert request.team == loser and request.resume  # its session resumed, the thesis prompt
    block = registry.directive_prompt_block(directive["text"])
    assert block in request.prompt and "Thesis phase" in request.prompt
    assert not re.search(r"(?i)(team|canary)-\d", request.prompt)
    launched = records(env.journal, "segment_launched", loser)[-1]
    assert (launched["loop"], launched["directives"], launched["prompt"]) == (1, 1, "thesis")
    loop_clock = budget_clock.BudgetClock.load(round_mod.clock_path(env.root, loser, 1))
    assert loop_clock.budget_seconds == RETHESIS_S
    assert sum(s.charged_s for s in loop_clock.segments) == pytest.approx(300.0, abs=TOL)
    assert net_charged(env, loser) == charged_before  # the round's budget never pays the loop
    (registered,) = [r for r in records(env.journal, "thesis_registered", loser) if r["loop"]]
    assert registered["loop"] == 1
    # the next step seats it; nothing is displaced, so the registry freezes
    outcome = review(env)
    assert outcome.frozen and outcome.step == 2 and outcome.displaced == ()
    (frozen,) = records(env.journal, "registry_frozen")
    book = registry.Registry.from_payload(round_mod._strip(frozen))
    assert set(book.theses) == set(CANARIES[:2]) and book.displaced == ()
    assert status_of(env.stages[loser])["status"] == "seated"
    steps = [round_mod._strip(r) for r in records(env.journal, "collision_resolved")]
    commitment = opened_payload(env)[registry.ROUND_OPENED_COMMITMENT]
    assert registry.Registry().replay(steps, commitment=commitment).payload() == book.payload()
    with pytest.raises(round_mod.RoundRefused, match="frozen; nothing new"):
        review(env)
    status = round_mod.round_status(env.journal, env.root, ROUND, now=env.clock.time())
    assert status.set_index("team").loc[loser, "loop"] == 1
    assert (
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )["round_id"]
        == ROUND
    )


def test_a_split_review_stops_until_the_orchestrator_rules(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    before = len(journal.read(env.journal))
    split = fake_review(tmp_path, True, False)
    with pytest.raises(round_mod.ReviewUndecided) as stop:
        review(env, split)
    assert [item["pair"] for item in stop.value.pairs] == [f"{first}/{second}"]
    assert "--ruling" in str(stop.value) and split.calls == 2
    assert len(journal.read(env.journal)) == before  # nothing journaled: no salt revealed
    with pytest.raises(round_mod.RoundError, match="verbatim"):
        review(env, split, rulings={f"{first}/{second}": "displace"})
    with pytest.raises(round_mod.RoundError, match="keep\\|displace"):
        review(env, split, rulings={f"{first}/{second}": "maybe"}, quote="x")
    # ruled over the same replies: never asked again, whatever a reviewer would say now
    agreeing = fake_review(tmp_path, False, False)
    quote = "They trade the same week-ahead winners; one must change."
    outcome = review(env, agreeing, rulings={f"{second}/{first}": "displace"}, quote=quote)
    assert agreeing.calls == 0 and outcome.action == "resolved" and len(outcome.displaced) == 1
    (decision,) = records(env.journal, journal.USER_DECISION)
    assert decision["quote"] == quote
    assert decision["decision"] == {
        "action": "collision_ruling", "round_id": ROUND, "step": 1,
        "pair": sorted([second, first]), "ruling": "displace",
    }  # fmt: skip
    (step,) = records(env.journal, "collision_resolved")
    (judged,) = step["reviews"]
    assert judged["decided_by"] == "orchestrator" and judged["decision"]["reason"] == quote
    assert [seat["seat"] for seat in step["reviewers"]] == [1, 2]


def test_a_team_displaced_after_its_last_loop_proceeds_flagged(tmp_path, rehearsal_journal):
    """R-STUCK-THESIS / R-STUCK-OFF-CAP: a team still displaced after its last loop proceeds with
    its flagged thesis to the research round; nothing waits for it."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    doc = make_thesis("F01")
    thesis_phase(env, {first: doc, second: {**doc, "mechanism": "The same idea, reworded."}})
    loser = None
    for loop in range(1, POLICY.budget.max_rethesis_loops + 1):
        outcome = review(env)
        (loser,) = outcome.displaced
        assert records(env.journal, "directive_issued")[-1]["loop"] == loop
        thesis_phase(env, {})  # the loop registers nothing new: its thesis still collides
    outcome = review(env)
    assert outcome.unresolved == (loser,) and outcome.displaced == () and outcome.frozen
    assert len(records(env.journal, "directive_issued")) == POLICY.budget.max_rethesis_loops
    assert status_of(env.stages[loser])["status"] == "unresolved_collision"
    (frozen,) = records(env.journal, "registry_frozen")
    assert frozen["unresolved_collision"] == [loser]
    round_mod.close_round(
        env.journal, ROUND, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
    )
    # the research round runs it like any other team
    research, made = make_runner(env, Plan(finishing(env.stages)), round_id="r2",
                                 root=env.root.parent / "r2")  # fmt: skip
    assert set(research.run().values()) == {round_mod.TeamState.CLOSED}
    assert {r.team for r in made["runtime"].requests} == set(CANARIES[:2])


def test_an_interrupted_review_step_is_completed_first(tmp_path, rehearsal_journal, monkeypatch):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    doc = make_thesis("F01")
    thesis_phase(env, {first: doc, second: {**doc, "mechanism": "The same idea, reworded."}})
    real = journal.append

    def dies(path, event, payload):
        if event == "directive_issued":
            raise OSError("the review died here")
        return real(path, event, payload)

    monkeypatch.setattr(round_mod.journal, "append", dies)
    with pytest.raises(OSError):
        review(env)
    monkeypatch.setattr(round_mod.journal, "append", real)
    assert len(records(env.journal, "collision_resolved")) == 1
    assert records(env.journal, "directive_issued") == []
    outcome = review(env)
    assert outcome.action == "completed" and outcome.step == 1 and len(outcome.displaced) == 1
    (directive,) = records(env.journal, "directive_issued")
    assert directive["team"] == outcome.displaced[0]
    assert len(records(env.journal, "collision_resolved")) == 1  # never a second step
    with pytest.raises(round_mod.RoundRefused, match="still running"):
        review(env)  # complete now: the loop must run first


def test_each_seat_is_its_own_call_even_with_the_same_prompt(tmp_path):
    """Two seats can be shown the same prompt (their label shuffles agree): each is still asked,
    and a stopped step replays both replies in seat order without asking again."""

    path = tmp_path / "salts" / "r1.review-1-x.json"
    asked = []

    def reviewer(prompt):
        asked.append(prompt)
        return f"reply {len(asked)}"

    stored = round_mod._StoredReplies(path)
    call = stored.wrap(reviewer)
    assert [call("same"), call("same")] == ["reply 1", "reply 2"] and len(asked) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = round_mod._StoredReplies(path).wrap(reviewer)
    assert [again("same"), again("same")] == ["reply 1", "reply 2"] and len(asked) == 2
    changed = round_mod._StoredReplies(path).wrap(reviewer)
    assert changed("same") == "reply 1" and changed("other") == "reply 3"  # a new prompt: asked
    round_mod._StoredReplies(path).discard()
    assert not path.exists()


def test_the_review_refuses_a_salt_that_does_not_replay(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    thesis_phase(env, {CANARIES[0]: make_thesis("F01")})
    path = round_mod.priority_salt_path(env.journal, ROUND)
    body = json.loads(path.read_text())
    other = "cd" * 32
    path.write_text(json.dumps({**body, "priority_salt": other,
                                "commitment": registry.priority_commitment(other)}))  # fmt: skip
    with pytest.raises(round_mod.RoundRefused, match="does not match the commitment"):
        review(env)
    path.write_text(json.dumps(body))
    research = make_env(
        tmp_path / "r", CANARIES[:1], new_journal(tmp_path / "r" / "j.jsonl", "rehearsal_started")
    )
    make_runner(research, Plan())[0].open()
    with pytest.raises(round_mod.RoundRefused, match="not a thesis one"):
        round_mod.thesis_review(research.journal, ROUND, stages=research.stages,
                                review=no_reviewer, now=START)  # fmt: skip
    outcome = review(env)
    assert outcome.frozen and outcome.seated == (CANARIES[0],)
    assert status_of(env.stages[CANARIES[1]])["status"] == "unregistered"


def test_the_production_reviewer_is_imported_lazily_or_refused(monkeypatch):
    calls = []

    def absent(name):
        calls.append(name)
        raise ImportError("no module named critic")

    monkeypatch.setattr(round_mod.importlib, "import_module", absent)
    lazy = round_mod.LazyReview(POLICY)
    assert calls == []  # nothing is imported until a reviewer is asked
    with pytest.raises(round_mod.RoundRefused, match="Task 31"):
        lazy("a prompt")
    assert calls == [round_mod.REVIEWER_MODULE]

    class Stub:  # the module, as it may land
        @staticmethod
        def review_session(prompt: str) -> str:
            return "[]"

    monkeypatch.setattr(round_mod.importlib, "import_module", lambda name: Stub)
    assert round_mod.production_review(POLICY)("x") == "[]"

    class Reviewer:  # any other name is never taken, however it looks (M5)
        def __init__(self, *, policy):
            self.policy = policy

        def __call__(self, prompt: str) -> str:
            return "[]"

    for module in (type("M", (), {"CliReviewer": Reviewer}), object(),
                   type("M", (), {"review_session": Reviewer})):  # fmt: skip
        monkeypatch.setattr(round_mod.importlib, "import_module", lambda name, m=module: m)
        with pytest.raises(round_mod.RoundRefused, match="no review_session"):
            round_mod.production_review(POLICY)


def test_cli_thesis_review_stops_on_a_split_and_takes_rulings(
    tmp_path, fake_home, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    fake = tmp_path / "split.json"
    fake.write_text(json.dumps({"collide": {"1": True, "2": False}}))
    common = ["--round", ROUND, *_paths(env), "--fake-review", str(fake)]
    stopped = cli("thesis-review", *common, home=fake_home)
    assert stopped.returncode == 4, stopped.stderr
    assert f"{first}/{second}" in stopped.stdout and "--ruling" in stopped.stderr
    assert records(env.journal, "collision_resolved") == []
    ruled = cli(
        "thesis-review",
        *common,
        "--ruling",
        f"{first}/{second}=keep",
        "--quote",
        "Different inputs and directions: both stand.",
        home=fake_home,
    )
    assert ruled.returncode == 0, ruled.stderr
    assert "registry frozen" in ruled.stdout
    (decision,) = records(env.journal, journal.USER_DECISION)
    assert decision["quote"] == "Different inputs and directions: both stand."
    assert records(env.journal, "registry_frozen")


def _real_paths(env: Env, journal_path: str) -> list[str]:
    """The CLI paths for the tournament journal: no --salt-dir (refused there)."""

    paths = _paths(env)
    index = paths.index("--salt-dir")
    del paths[index : index + 2]
    paths[paths.index(str(env.journal))] = journal_path
    return paths


@pytest.mark.parametrize("alias", ["itself", "symlink", "hard link", "relative"])
def test_a_fake_reviewer_is_refused_on_the_tournament_journal_however_named(
    tmp_path, real_journal, capsys, monkeypatch, alias
):
    """Probes ``test_p_fake_review_is_refused_through_a_hard_link`` and ``..._symlink_and_relative``
    (M1, M2): the guard compares ``(st_dev, st_ino)``, in the CLI and in the library."""

    env = make_env(tmp_path, POLICY.teams, real_journal)
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps({"collide": {"1": False, "2": False}}))
    named = {"itself": real_journal, "symlink": tmp_path / "link.jsonl",
             "hard link": tmp_path / "elsewhere" / "journal.jsonl",
             "relative": Path(real_journal.name)}[alias]  # fmt: skip
    if alias == "symlink":
        named.symlink_to(real_journal)
    elif alias == "hard link":
        named.parent.mkdir()
        os.link(real_journal, named)
    monkeypatch.chdir(real_journal.parent)
    before = real_journal.read_bytes()
    code = _load_cli().main(["thesis-review", "--round", ROUND, *_real_paths(env, str(named)),
                             "--fake-review", str(fake)])  # fmt: skip
    assert code == _load_cli().EXIT_REFUSED
    assert "--fake-review serves tests and the rehearsal only" in capsys.readouterr().err
    with pytest.raises(round_mod.RoundRefused, match="rehearsal only"):
        round_mod.thesis_review(named, ROUND, stages=env.stages,
                                review=round_mod.FakeReview(fake), now=START)  # fmt: skip
    assert round_mod.runner_lock_path(named) == round_mod.runner_lock_path(real_journal)
    assert real_journal.read_bytes() == before


def test_the_salt_directory_is_fixed_for_the_tournament_journal(tmp_path, real_journal, capsys):
    """M3: ``--salt-dir`` is refused with the tournament journal (CLI and library), and no salt
    directory may lie under the stage root."""

    env = make_env(tmp_path, POLICY.teams, real_journal)
    code = _load_cli().main(["status", "--round", ROUND, *_paths(env)])
    assert code == _load_cli().EXIT_REFUSED and "--salt-dir is refused" in capsys.readouterr().err
    with pytest.raises(round_mod.RoundRefused, match="fixed private store"):
        round_mod.priority_salt_path(real_journal, ROUND, tmp_path / "salts")
    with pytest.raises(round_mod.RoundRefused, match="fixed private store"):
        round_mod.RoundRunner(real_journal, env.root,
                              round_mod.RoundConfig(ROUND, "research", 21600.0, 2, SALT),
                              runtime_factory=None, salt_dir=tmp_path / "salts")  # fmt: skip
    scratch = new_journal(tmp_path / "scratch" / "journal.jsonl", "rehearsal_started")
    with pytest.raises(round_mod.RoundRefused, match="stage root"):
        round_mod.priority_salt_path(scratch, ROUND, Path(jail.STAGE_ROOT) / "x")
    assert round_mod.priority_salt_path(real_journal, ROUND).parent.parent == (
        round_mod.PRIORITY_SALTS
    )


# --- directives -----------------------------------------------------------------------------------


def test_a_directive_reaches_every_segment_of_its_round_as_labels_only(tmp_path, rehearsal_journal):
    """R-DIRECTIVE-EVERY-SEGMENT: a directive issued for a round (no loop) is carried by every
    segment of that round, labels only; one the registry's guard refuses never is."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    good = registry.directive_text(["F01", "F03"], 1)
    for text in (good, f"{second} holds F01: pick another family"):
        journal.append(
            env.journal,
            "directive_issued",
            {"round_id": "r0", "for_round": ROUND, "team": first, "text": text},
        )
    journal.append(
        env.journal,
        "directive_issued",  # another round's: never carried here
        {"round_id": "r0", "team": first, "text": registry.directive_text(["F02"], 1)},
    )
    plan = Plan(finishing(env.stages), {first: [ending(), finishing(env.stages)]})
    runner, made = make_runner(env, plan, concurrency=2)
    runner.run()
    mine = [r.prompt for r in made["runtime"].requests if r.team == first]
    assert len(mine) == 2  # its first segment, then a resume: both carry it
    block = registry.directive_prompt_block(good)
    assert all(block in prompt for prompt in mine)
    assert all(registry.directive_text(["F02"], 1) not in prompt for prompt in mine)
    assert not any(re.search(r"(?i)(team|canary)-\d", prompt) for prompt in mine)
    assert mine[1].startswith("# Resumed")  # a resume, its directive still carried
    other = next(r.prompt for r in made["runtime"].requests if r.team == second)
    assert "- none" in other.split("Directives for your team:")[1]
    (refused,) = incidents(env.journal, "directive_refused")
    assert refused["team"] == first
    assert [r["directives"] for r in records(env.journal, "segment_launched", first)] == [1, 1]


# --- the bounded kill -----------------------------------------------------------------------------


def test_a_session_no_kill_removes_never_hangs_the_deadline(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def stuck(req):
        return scripted([(1.0, init(req.session_id)), (2.0, assistant("exec_command"))], hang=True,
                        stop_on="never")  # fmt: skip

    runner, _ = make_runner(env, Plan(stuck), budget=600.0)
    assert runner.run() == {team: round_mod.TeamState.CLOSED}
    (ended,) = records(env.journal, "segment_ended", team)
    assert ended["outcome"] == "deadline" and ended["exit_code"] == runtime.ALIVE_EXIT
    (failed,) = incidents(env.journal, "kill_failed")
    assert failed["segment_id"] == ended["segment_id"] and failed["outcome"] == "deadline"
    assert incidents(env.journal, "parked") == []  # closed by its deadline: nothing to hold


def test_a_session_no_kill_removes_holds_its_team_until_a_repair(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages

    def refused_and_stuck(req):  # its init gate refuses it, and the kill cannot remove it
        return scripted([(3.0, init(req.session_id, model="another-model"))], hang=True,
                        stop_on="never")  # fmt: skip

    plan = Plan(teams={team: [refused_and_stuck]}, default=finishing(env.stages))
    runner, made = make_runner(env, plan)
    assert runner.run() == {team: round_mod.TeamState.FAULT}
    assert len(made["runtime"].requests) == 1  # never a second session beside it
    (fault,) = records(env.journal, "infrastructure_fault", team)
    assert fault["kind"] == "kill_failed" and fault["after"]["parked"]
    (parked,) = incidents(env.journal, "parked")
    assert parked["fault"] == "kill_failed" and "repair" in parked["detail"]
    (credit,) = records(env.journal, "credit_granted", team)
    assert credit["credit"]["cause"] == budget_clock.INIT_GATE  # what the refusal owes stands
    again, made = make_runner(env, plan)
    assert again.run() == {team: round_mod.TeamState.FAULT}  # a restart is not a repair
    assert made["runtime"].requests == []
    round_mod.grant_repair(env.journal, ROUND, team, reason="the stuck session was stopped")
    repaired, made = make_runner(env, plan)
    assert repaired.run() == {team: round_mod.TeamState.CLOSED}


def test_the_scripted_and_real_kills_are_bounded(monkeypatch):
    session = runtime.ScriptedSession(steps=(), hang=True, stop_on="never")
    slept = []
    handle = runtime.ScriptedHandle(
        session,
        runtime.SessionRequest(
            team="canary-01", segment_id="s001", prompt="x", session_id=SESSION_ID,
            resume=False, role="researcher", effort="high",
        ),
        monitor=streams.SessionMonitor(POLICY),
        clock=lambda: START,
        sleep=slept.append,
    )  # fmt: skip
    assert handle.kill() is None and handle.kill_failed
    assert slept == [runtime.KILL_WAIT_SECONDS] * runtime.KILL_ATTEMPTS
    assert handle.receipt(alive=True).exit_code == runtime.ALIVE_EXIT
    with pytest.raises(RuntimeError, match="still running"):
        handle.receipt()

    class Stuck:  # a process SIGKILL cannot remove (stuck in the kernel)
        args = ["codex"]
        pid = 4242
        returncode = None

        def __init__(self):
            self.stdout = __import__("io").BytesIO(b"")
            self.stderr = __import__("io").BytesIO(b"")
            self.stdin = None
            self.kills = 0
            self.gone = threading.Event()

        def poll(self):
            return None

        def kill(self):
            self.kills += 1

        def wait(self, timeout=None):
            if timeout is None:  # only the handle's own exit-watcher thread may wait unbounded
                if threading.current_thread() is threading.main_thread():
                    raise AssertionError("the kill waited without a bound")
                self.gone.wait()
                return -9
            raise subprocess.TimeoutExpired("codex", timeout)

    scope_kills = []

    def systemctl(argv, **kwargs):
        scope_kills.append((argv, kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))  # even systemctl hangs

    monkeypatch.setattr(runtime.subprocess, "run", systemctl)
    process = Stuck()
    real = runtime.SessionHandle(
        process, monitor=streams.SessionMonitor(POLICY), target_argv0=None, unit="top40v8-ab"
    )
    started = time.monotonic()
    assert real.kill(timeout=0.05) is None and real.kill_failed
    assert time.monotonic() - started < 5
    assert process.kills == runtime.KILL_ATTEMPTS
    assert len(scope_kills) == runtime.KILL_ATTEMPTS
    assert all(t == runtime.SCOPE_KILL_TIMEOUT_SECONDS for _, t in scope_kills)
    assert scope_kills[0][0][-1] == "top40v8-ab.scope"
    assert real.receipt(alive=True).exit_code == runtime.ALIVE_EXIT
    process.gone.set()


# --------------------------------------------------------------------------------------------------
# Task 29b fix round 1: the reviewer's probes, and each ruling


def test_strict_json_never_explodes(tmp_path, monkeypatch):
    """I1: every parse failure of a team-written file is one ValueError, and nesting past
    MAX_JSON_DEPTH is refused before any parser recurses into it."""

    depth = round_mod.MAX_JSON_DEPTH
    assert round_mod._strict_json(b"[" * depth + b"]" * depth) == eval("[" * depth + "]" * depth)
    for data in (
        b"[" * (depth + 1) + b"]" * (depth + 1),
        b"[" * (200 * 1024),  # what overflows the decoder's recursion
        b'{"a": 1, "a": 2}',
        b"[NaN]",
        b"\xff\xfe",
    ):
        with pytest.raises(ValueError):
            round_mod._strict_json(data)
    deep_string = json.dumps({"text": "[" * 10_000}).encode()
    assert round_mod._strict_json(deep_string) == {"text": "[" * 10_000}  # strings never count
    escaped = json.dumps({"text": '\\"[[[' * 100}).encode()
    assert round_mod._strict_json(escaped)["text"] == '\\"[[[' * 100

    def explodes(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(round_mod.json, "loads", explodes)  # any parse explosion: one ValueError
    with pytest.raises(ValueError, match="RecursionError"):
        round_mod._strict_json(b"[1]")


def test_a_nested_thesis_receipt_never_halts_the_runner(tmp_path, rehearsal_journal):
    """Probe ``test_p_a_nested_thesis_receipt_never_halts_the_runner`` (I1): the team's file is
    refused (an incident), its time charged; no halt, no organizer_bug, and a restart is clean."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first = CANARIES[0]
    stage = env.stages[first]

    def nested(_r):
        _write(stage.lane / kit.OUTBOX / kit.THESIS_RECEIPT, b"[" * (200 * 1024))

    def build(req):
        if req.team != first:
            return registering(env.stages, {})(req)
        return scripted(
            [(1.0, init(req.session_id)), (5.0, assistant("exec_command")), (60.0, nested),
             (298.0, lambda _r: done(stage)), (299.0, assistant()), (300.0, result())]
        )  # fmt: skip

    runner, _ = make_runner(env, Plan(build), kind="thesis", budget=THESIS_S, concurrency=2)
    assert set(runner.run().values()) == {round_mod.TeamState.CLOSED}
    assert incidents(env.journal, "runner_halt") == []
    (refused,) = incidents(env.journal, "thesis_refused")
    assert refused["team"] == first and "nested deeper" in refused["detail"]
    assert records(env.journal, "credit_granted") == []
    assert net_charged(env, first) == pytest.approx(300.0, abs=TOL)
    again, _ = make_runner(env, Plan(registering(env.stages, {})), kind="thesis",
                           budget=THESIS_S, concurrency=2)  # fmt: skip
    assert set(again.run().values()) == {round_mod.TeamState.CLOSED}


def test_a_nested_submission_at_recovery_never_crashes_the_restart(tmp_path, rehearsal_journal):
    """I1, the second call site: the recovery's deadline check reads SUBMISSION.json again."""

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    stage = env.stages[team]

    def bug(_r):
        raise RuntimeError("the runner dies at 580 s")

    def build(req):
        return scripted(
            [(1.0, init(req.session_id)), (2.0, assistant("exec_command")),
             (575.0, lambda _r: _write(stage.lane / kit.OUTBOX / kit.SUBMISSION,
                                       b"[" * (200 * 1024))),
             (580.0, bug)],
            hang=True,
        )  # fmt: skip

    first, _ = make_runner(env, Plan(build), budget=600.0)
    with pytest.raises(round_mod.RunnerHalted):
        first.run()
    env.clock.advance(60.0)
    second, _ = make_runner(env, Plan(finishing(env.stages)), budget=600.0)
    assert second.run() == {team: round_mod.TeamState.CLOSED}
    received = [r for r in records(env.journal, "submission_received", team) if r.get("recovered")]
    assert received and received[0]["valid"] is False


def _displaced_once(env: Env) -> tuple[str, str]:
    first, second = CANARIES[:2]
    doc = make_thesis("F01")
    thesis_phase(env, {first: doc, second: {**doc, "mechanism": "The same idea, reworded."}})
    (loser,) = review(env).displaced
    (directive,) = records(env.journal, "directive_issued")
    return loser, registry.directive_prompt_block(directive["text"])


def test_a_directive_survives_a_failed_first_launch_of_its_loop(tmp_path, rehearsal_journal):
    """Probe ``test_p_a_directive_survives_a_failed_first_launch_of_its_loop`` (I2)."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    loser, block = _displaced_once(env)

    class FailsOnce(Recording):
        def launch(self, req, spec=None, **options):
            if not getattr(self, "failed", False):
                self.failed = True
                raise runtime.SessionLaunchError("the pinned CLI changed")
            return super().launch(req, spec, **options)

    new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    loop, made = make_runner(env, Plan(registering(env.stages, {loser: new})), kind="thesis",
                             budget=THESIS_S, runtime_class=FailsOnce)  # fmt: skip
    loop.run()
    (request,) = made["runtime"].requests  # the one launch that ran
    assert block in request.prompt and "Thesis phase" in request.prompt


def test_a_directive_survives_an_init_gate_refusal_and_rides_every_loop_segment(
    tmp_path, rehearsal_journal
):
    """I2: the loop's first session is refused at its init gate; the retry, and every later
    segment of the loop, still carry the directive; the next phase does not."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    loser, block = _displaced_once(env)

    def refused(req):
        return scripted([(3.0, init(req.session_id, model="another-model"))], hang=True)

    new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    plan = Plan(teams={loser: [refused, ending(at=200.0), registering(env.stages, {loser: new})]})
    loop, made = make_runner(env, plan, kind="thesis", budget=THESIS_S)
    loop.run()
    prompts = [r.prompt for r in made["runtime"].requests]
    assert len(prompts) == 3 and all(block in prompt for prompt in prompts)
    assert "Thesis phase" in prompts[1] and prompts[2].startswith("# Resumed")
    review(env)  # seated: the registry freezes; the loop is over
    research, made = make_runner(env, Plan(finishing(env.stages)), round_id="r2",
                                 root=env.root.parent / "r2")  # fmt: skip
    research.run()
    assert all(block not in r.prompt for r in made["runtime"].requests)


@pytest.mark.parametrize("second_ruling", ["displace", "keep"])
def test_a_rerun_after_a_crash_never_journals_a_ruling_twice(
    tmp_path, rehearsal_journal, monkeypatch, second_ruling
):
    """Probe ``test_p_a_rerun_after_a_crash_never_journals_a_ruling_twice`` (I3,
    R-RULINGS-BINDING): the same ruling is skipped; a contradicting one is refused, naming the
    journaled quote; ``--amend-ruling`` changes it, journaled as an ``amendment``."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    split = fake_review(tmp_path, True, False)
    with pytest.raises(round_mod.ReviewUndecided):
        review(env, split)
    real = journal.append
    state = {"dead": False}

    def dies(path, event, payload):
        if event == "collision_resolved" and not state["dead"]:
            state["dead"] = True
            raise OSError("the step died between the ruling and collision_resolved")
        return real(path, event, payload)

    monkeypatch.setattr(round_mod.journal, "append", dies)
    pair = f"{first}/{second}"
    with pytest.raises(OSError):
        review(env, split, rulings={pair: "displace"}, quote="They collide.")
    monkeypatch.setattr(round_mod.journal, "append", real)

    def rulings() -> list[tuple[str, str]]:
        return [
            (d["decision"]["ruling"], d["quote"])
            for d in records(env.journal, journal.USER_DECISION)
            if d["decision"].get("action") == "collision_ruling"
        ]

    if second_ruling == "displace":
        outcome = review(env, split, rulings={pair: "displace"}, quote="Again: they collide.")
        assert rulings() == [("displace", "They collide.")] and outcome.action == "resolved"
        return
    with pytest.raises(round_mod.RoundRefused, match="journaled as displace.*They collide"):
        review(env, split, rulings={pair: "keep"}, quote="On reflection: keep")
    assert records(env.journal, "collision_resolved") == []
    with pytest.raises(round_mod.RoundRefused, match="no ruling"):
        review(env, split, amendments={f"{second}/canary-03": "keep"}, quote="x")
    outcome = review(env, split, amendments={pair: "keep"}, quote="On reflection: keep")
    assert rulings() == [("displace", "They collide.")]  # one user decision, never two
    (amendment,) = records(env.journal, journal.AMENDMENT)
    assert amendment["ruling"] == "keep" and amendment["amends"] == "displace"
    assert amendment["quote"] == "On reflection: keep"
    assert amendment["amended_quote"] == "They collide."
    (step,) = records(env.journal, "collision_resolved")
    assert step["reviews"][0]["decision"] == {"collide": False, "reason": "On reflection: keep"}
    assert outcome.frozen and outcome.displaced == ()


def test_a_journaled_ruling_binds_a_rerun_that_gives_none(tmp_path, rehearsal_journal, monkeypatch):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    split = fake_review(tmp_path, True, False)
    real = journal.append

    def dies(path, event, payload):
        if event == "collision_resolved":
            raise OSError("died")
        return real(path, event, payload)

    monkeypatch.setattr(round_mod.journal, "append", dies)
    with pytest.raises(OSError):
        review(env, split, rulings={f"{first}/{second}": "keep"}, quote="Both stand.")
    monkeypatch.setattr(round_mod.journal, "append", real)
    outcome = review(env, split)  # no ruling given: the journaled one binds
    assert outcome.frozen and outcome.displaced == ()
    (step,) = records(env.journal, "collision_resolved")
    assert step["reviews"][0]["decision"]["reason"] == "Both stand."


def test_the_salt_never_reaches_a_team(tmp_path, rehearsal_journal):
    """Probe ``test_p_the_salt_never_reaches_a_team``: no file under the stage root and no prompt
    holds the priority salt, after a collision and a loop."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    loser, _ = _displaced_once(env)
    salt = stored_salt(env)
    new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    loop, made = make_runner(env, Plan(registering(env.stages, {loser: new})), kind="thesis",
                             budget=THESIS_S)  # fmt: skip
    loop.run()
    stage_root = Path(jail.STAGE_ROOT)
    leaks = [path for path in stage_root.rglob("*") if path.is_file()
             and salt in path.read_bytes().decode("utf-8", "ignore")]  # fmt: skip
    assert leaks == [] and not any(salt in r.prompt for r in made["runtime"].requests)
    assert not str(round_mod.priority_salt_path(env.journal, ROUND)).startswith(str(stage_root))


def test_the_loop_budget_accounting_adds_up(tmp_path, rehearsal_journal):
    """Probe ``test_p_loop_budget_accounting``: the round clock never moves for the loop; the
    loop clock's segments add up, and status reports the loop as credited."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    loser, _ = _displaced_once(env)
    main_before = account(env, loser)
    new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    loop, _ = make_runner(env, Plan(registering(env.stages, {loser: new}, at=400.0)),
                          kind="thesis", budget=THESIS_S)  # fmt: skip
    loop.run()
    loop_clock = budget_clock.BudgetClock.load(round_mod.clock_path(env.root, loser, 1))
    for segment in loop_clock.segments:
        total = segment.charged_s + segment.credited_s + segment.overrun_s
        assert total == pytest.approx(segment.ended - segment.started)
    assert account(env, loser).segments == main_before.segments
    assert sum(s.charged_s for s in loop_clock.segments) == pytest.approx(400.0, abs=TOL)
    status = round_mod.round_status(env.journal, env.root, ROUND, now=env.clock.time())
    row = status.set_index("team").loc[loser]
    assert row["charged_s"] == pytest.approx(300.0, abs=TOL)
    assert row["credited_s"] == pytest.approx(400.0, abs=TOL)


def test_a_team_parked_in_its_loop_is_held_and_never_loses_a_loop(tmp_path, rehearsal_journal):
    """R-THESIS-REVIEW-PARKED: three teams on one thesis; two are displaced. One loop runs, the
    other is parked by an organizer fault. The review proceeds without it (``held``), and it is
    reviewed after its repaired loop has run, still on loop 1."""

    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    doc = make_thesis("F01")
    thesis_phase(env, {team: {**doc, "mechanism": f"The same idea, told by {i}."}
                       for i, team in enumerate(CANARIES[:3])})  # fmt: skip
    outcome = review(env)
    assert len(outcome.displaced) == 2
    runs, parked = outcome.displaced
    broken = {"on": True}

    def probe(spec):  # the parked team's jail is broken: an organizer fault
        if spec.team == parked and broken["on"]:
            return probes.ProbeReport(False, {"mounts": False}, "a mount is missing")
        return probes.ProbeReport(True, {"mounts": True}, "ok")

    first_new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    loop, _ = make_runner(env, Plan(registering(env.stages, {runs: first_new})), kind="thesis",
                          budget=THESIS_S, probe=probe)  # fmt: skip
    states = loop.run()
    assert (
        states[parked] is round_mod.TeamState.FAULT and states[runs] is round_mod.TeamState.CLOSED
    )
    step = review(env)  # proceeds: the parked team never stalls it
    assert step.held == (parked,) and runs in step.seated and not step.frozen
    (resolved,) = records(env.journal, "collision_resolved")[1:]
    assert resolved["held"] == [parked] and parked not in resolved["registrations"]
    with pytest.raises(round_mod.RoundRefused, match="parked teams' loops"):
        review(env)  # nothing more until its loop has run
    round_mod.grant_repair(env.journal, ROUND, parked, reason="mount fixed")
    broken["on"] = False
    second_new = make_thesis("F07", ("taker_buy_volume",), direction="long")
    repaired, made = make_runner(env, Plan(registering(env.stages, {parked: second_new})),
                                 kind="thesis", budget=THESIS_S, probe=probe)  # fmt: skip
    assert set(repaired.run().values()) == {round_mod.TeamState.CLOSED}
    assert [r.team for r in made["runtime"].requests] == [parked]
    final = review(env)
    assert final.frozen and parked in final.seated
    loops = [d["loop"] for d in records(env.journal, "directive_issued") if d["team"] == parked]
    assert loops == [1]  # never a second loop for the organizer's fault
    round_mod.close_round(
        env.journal, ROUND, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
    )


def test_a_team_repaired_after_the_freeze_gets_its_own_review(tmp_path, rehearsal_journal):
    """R-THESIS-REVIEW-PARKED: a team parked through the whole phase never stalls the review; the
    registry freezes without it, and its late thesis is reviewed against the frozen field,
    whose incumbents keep their seats."""

    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    a, b, late = CANARIES[:3]
    broken = {"on": True}

    def probe(spec):
        if spec.team == late and broken["on"]:
            return probes.ProbeReport(False, {"mounts": False}, "a mount is missing")
        return probes.ProbeReport(True, {"mounts": True}, "ok")

    doc = make_thesis("F01")
    runner, _ = make_runner(env, Plan(registering(env.stages, {
        a: doc, b: make_thesis("F05", ("funding_rate",), data=("bars", "funding"))})),
        kind="thesis", budget=THESIS_S, probe=probe)  # fmt: skip
    states = runner.run()
    assert states[late] is round_mod.TeamState.FAULT
    outcome = review(env)  # the field it has: the parked team never stalls it
    assert outcome.frozen and set(outcome.seated) == {a, b} and outcome.held == ()
    assert round_mod._registry_settled(journal.read(env.journal), ROUND)
    with pytest.raises(round_mod.RoundRefused, match="not CLOSED"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )
    round_mod.grant_repair(env.journal, ROUND, late, reason="mount fixed")
    broken["on"] = False
    mine = {late: {**doc, "mechanism": "Mine."}}
    again, _ = make_runner(env, Plan(registering(env.stages, mine)), kind="thesis",
                           budget=THESIS_S, probe=probe)  # fmt: skip
    again.run()
    assert not round_mod._registry_settled(journal.read(env.journal), ROUND)  # a new thesis
    late_step = review(env)
    assert late_step.step == 2 and late_step.displaced == (late,)  # the incumbent keeps F01
    step = records(env.journal, "collision_resolved")[-1]
    assert sorted(step["incumbents"]) == [a, b] and list(step["registrations"]) == [late]
    assert len(records(env.journal, "registry_frozen")) == 1  # not frozen again: a loop is due
    with pytest.raises(round_mod.RoundRefused, match="not CLOSED"):
        round_mod.close_round(
            env.journal,
            ROUND,
            now=env.clock.time(),
            witness=env.witness,
            witness_out=env.witness_out,
        )


def test_each_loop_carries_its_own_directive_only(tmp_path, rehearsal_journal):
    """R-DIRECTIVE-EVERY-SEGMENT: loop 2's segments carry loop 2's directive, never loop 1's."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    loser, first_block = _displaced_once(env)
    thesis_phase(env, {})  # loop 1 registers nothing new
    assert review(env).displaced == (loser,)
    second = records(env.journal, "directive_issued")[-1]
    assert second["loop"] == 2
    loop, made = make_runner(env, Plan(registering(env.stages, {})), kind="thesis",
                             budget=THESIS_S)  # fmt: skip
    loop.run()
    (request,) = made["runtime"].requests
    assert registry.directive_prompt_block(second["text"]) in request.prompt
    assert first_block not in request.prompt


def test_a_diverge_directive_rides_every_segment_of_the_next_research_round(
    tmp_path, rehearsal_journal
):
    """Task 31's diverge directive (``kind: diverge``) passes ``uniqueness.diverge_prompt_block``
    and is carried by every segment of the team's next research round -- not the round it was
    issued in, never a thesis round; a forged one, or a directive of another kind, is an incident
    and is never sent."""

    from crypto_trade.tournament.v8 import uniqueness

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    text = uniqueness.diverge_text(["F01"])
    good = registry.directive_text(["F02"], 1)
    for payload in (
        {"kind": "diverge", "text": text},  # Task 31's own record shape
        {"kind": "diverge", "text": good},  # a re-thesis text under the diverge kind: refused
        {"kind": "nudge", "text": good},  # another kind: refused, whatever its text
        {"kind": "diverge", "text": text.replace("Diverge", "canary-02 says diverge")},
    ):
        journal.append(
            env.journal, "directive_issued", {"round_id": "r0", "team": first, **payload}
        )
    plan = Plan(finishing(env.stages), {first: [ending(), finishing(env.stages)]})
    runner, made = make_runner(env, plan, concurrency=2)
    runner.run()
    mine = [r.prompt for r in made["runtime"].requests if r.team == first]
    block = uniqueness.diverge_prompt_block(text)
    assert len(mine) == 2 and all(block in prompt for prompt in mine)
    assert not any(re.search(r"(?i)(team|canary)-\d", prompt) for prompt in mine)
    assert not any(good in prompt for prompt in mine)
    refused = incidents(env.journal, "directive_refused")
    assert sorted(r["directive_kind"] for r in refused) == ["diverge", "diverge", "nudge"]
    other = next(r.prompt for r in made["runtime"].requests if r.team == second)
    assert block not in other
    # issued during r1, it is for the round after: r2 carries it, r3 does not
    late = uniqueness.diverge_text(["F03"])
    journal.append(env.journal, "directive_issued",
                   {"round_id": ROUND, "team": first, "kind": "diverge", "text": late})  # fmt: skip
    for round_id, carried in (("r2", True), ("r3", False)):
        later, made = make_runner(env, Plan(finishing(env.stages)), round_id=round_id,
                                  root=env.root.parent / round_id)  # fmt: skip
        later.run()
        prompt = next(r.prompt for r in made["runtime"].requests if r.team == first)
        assert (uniqueness.diverge_prompt_block(late) in prompt) is carried
        assert block not in prompt  # r1 was its round


def test_a_diverge_directive_rides_the_round_its_for_round_names(tmp_path, rehearsal_journal):
    """Task 31 writes ``for_round``: the directive rides that research round only, whatever the
    journal order -- not the next research round when it names a later one."""

    from crypto_trade.tournament.v8 import uniqueness

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    text = uniqueness.diverge_text(["F04"])
    journal.append(env.journal, "directive_issued",
                   {"round_id": "r0", "team": team, "kind": "diverge", "text": text,
                    "for_round": "r3"})  # fmt: skip
    block = uniqueness.diverge_prompt_block(text)
    for round_id, carried in ((ROUND, False), ("r2", False), ("r3", True), ("r4", False)):
        runner, made = make_runner(env, Plan(finishing(env.stages)), round_id=round_id,
                                   root=env.root.parent / f"for-{round_id}")  # fmt: skip
        runner.run()
        prompt = next(r.prompt for r in made["runtime"].requests if r.team == team)
        assert (block in prompt) is carried, round_id


@pytest.mark.parametrize("reissued", [False, True])
def test_a_withdrawn_diverge_directive_never_rides(tmp_path, rehearsal_journal, reissued):
    """R-DIVERGE-WITHDRAW: a withdrawal journaled after a diverge directive takes it out of every
    prompt, and is never sent itself; the same directive re-issued after the withdrawal rides
    again (journal order decides, ``uniqueness.diverge_in_force``)."""

    from crypto_trade.tournament.v8 import uniqueness

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    text = uniqueness.diverge_text(["F05"])
    issued = {"round_id": "r0", "team": team, "kind": "diverge", "text": text, "for_round": "r2"}
    journal.append(env.journal, "directive_issued", issued)
    withdrawal = {"round_id": "r0", "team": team, "kind": "diverge", "for_round": "r2",
                  "withdraws": uniqueness.directive_digest(issued)}  # fmt: skip
    journal.append(env.journal, "directive_issued", withdrawal)
    if reissued:
        journal.append(env.journal, "directive_issued", issued)  # warranted again afterwards
    runner, made = make_runner(env, Plan(finishing(env.stages)), round_id="r2",
                               root=env.root.parent / "r2")  # fmt: skip
    runner.run()
    prompt = next(r.prompt for r in made["runtime"].requests if r.team == team)
    assert (uniqueness.diverge_prompt_block(text) in prompt) is reissued
    assert incidents(env.journal, "directive_refused") == []


def test_a_diverge_directive_never_reaches_a_thesis_round(tmp_path, rehearsal_journal):
    from crypto_trade.tournament.v8 import uniqueness

    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    (team,) = env.stages
    text = uniqueness.diverge_text(["F01"])
    journal.append(env.journal, "directive_issued",
                   {"round_id": "r0", "team": team, "kind": "diverge", "text": text})  # fmt: skip
    runner, made = make_runner(env, Plan(registering(env.stages, {})), kind="thesis",
                               budget=THESIS_S)  # fmt: skip
    runner.run()
    assert all(text not in r.prompt for r in made["runtime"].requests)


def test_the_production_reviewer_is_critics_review_session():
    """Against the committed ``critic.py``: ``production_review`` is ``critic.review_session``
    itself (nothing is called, no session starts); ``CliReviewer`` is not a second name."""

    from crypto_trade.tournament.v8 import critic

    assert round_mod.production_review(POLICY) is critic.review_session
    assert round_mod.REVIEWER_NAME == "review_session"


def test_task_31_reads_the_public_helpers():
    assert round_mod.clip is round_mod._clip and round_mod.clip("a  b\n c") == "a b c"
    assert round_mod.receipt_fields is round_mod._receipt_fields
    assert round_mod.receipt_fields(b"{}")[0] is None
    assert {"clip", "receipt_fields"} <= set(round_mod.__all__)


# --------------------------------------------------------------------------------------------------
# Task 29b fix round 2: per-team registration windows (N1), the reply parser, amendment kinds


def _three_on_one_thesis(env: Env) -> tuple[str, str]:
    doc = make_thesis("F01")
    thesis_phase(env, {team: {**doc, "mechanism": f"The same idea, told by {i}."}
                       for i, team in enumerate(CANARIES[:3])})  # fmt: skip
    outcome = review(env)
    assert len(outcome.displaced) == 2
    runs, parked = outcome.displaced
    return runs, parked


@pytest.mark.parametrize("again", [None, "F09"], ids=["kept", "registers-again"])
def test_a_held_teams_registration_survives_its_hold(tmp_path, rehearsal_journal, again):
    """Probe ``test_p_a_held_teams_registration_survives_its_hold`` (N1): the team registers on
    time in its loop, then an organizer fault parks it; the step holds it; after the repair the
    next step reviews that registration -- or, if it registered again, the later one -- and it
    never gets a second loop."""

    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    runs, parked = _three_on_one_thesis(env)
    stage = env.stages[parked]
    mine = make_thesis("F07", ("taker_buy_volume",), direction="long")

    def registers_then_ends(req):  # registers on time, then ends early: a resume is due
        return scripted(
            [(1.0, init(req.session_id)), (5.0, assistant("exec_command")),
             (60.0, lambda _r: register(stage, mine)), (120.0, result())]
        )  # fmt: skip

    seen = {"n": 0, "fixed": False}

    def probe(spec):  # its jail breaks after its first loop segment: an organizer fault
        if spec.team == parked:
            seen["n"] += 1
            if seen["n"] > 1 and not seen["fixed"]:
                return probes.ProbeReport(False, {"mounts": False}, "a mount is missing")
        return probes.ProbeReport(True, {"mounts": True}, "ok")

    first_new = make_thesis("F05", ("funding_rate",), direction="short", data=("bars", "funding"))
    plan = Plan(registering(env.stages, {runs: first_new}), {parked: [registers_then_ends]})
    loop, _ = make_runner(env, plan, kind="thesis", budget=THESIS_S, probe=probe)
    assert loop.run()[parked] is round_mod.TeamState.FAULT
    held = review(env)
    assert held.held == (parked,)
    round_mod.grant_repair(env.journal, ROUND, parked, reason="mount fixed")
    seen["fixed"] = True
    later = (
        {}
        if again is None
        else {parked: make_thesis(again, ("open_interest",), data=("bars", "open_interest"))}
    )
    repaired, _ = make_runner(env, Plan(registering(env.stages, later)), kind="thesis",
                              budget=THESIS_S, probe=probe)  # fmt: skip
    repaired.run()
    final = review(env)
    last = records(env.journal, "collision_resolved")[-1]
    reviewed = last["registrations"][parked]["primary_family"]
    assert reviewed == ("F07" if again is None else again)
    assert parked in final.seated and final.frozen
    loops = [d["loop"] for d in records(env.journal, "directive_issued") if d["team"] == parked]
    assert loops == [1]  # never a second loop for the organizer's fault


def test_registration_windows_start_at_each_teams_own_last_review(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:3], rehearsal_journal)
    a, b, c = CANARIES[:3]
    make_runner(env, Plan())[0].open()
    for payload in (
        {"held": []},
        {"held": [c]},
        {"held": [b, c]},
    ):
        journal.append(env.journal, "collision_resolved", {"round_id": ROUND, **payload})
    found = round_mod._registration_windows(journal.read(env.journal), ROUND)
    indexes = [i for i, r in enumerate(journal.read(env.journal))
               if r.event_type == "collision_resolved"]  # fmt: skip
    assert found == {a: indexes[2], b: indexes[1], c: indexes[0]}
    journal.append(env.journal, "registry_frozen", {"round_id": ROUND})
    frozen_at = len(journal.read(env.journal)) - 1
    assert round_mod._registration_windows(journal.read(env.journal), ROUND) == dict.fromkeys(
        (a, b, c), frozen_at
    )


def test_the_reply_parser_refuses_depth_before_parsing(monkeypatch):
    """The registry's reply parser has the same guard: nesting past MAX_REPLY_DEPTH, and any
    parse explosion, is a RegistryError -- never another exception."""

    labels = ("T1", "T2")
    deep = "[" * 65 + "]" * 65
    with pytest.raises(registry.RegistryError, match="nested deeper than 64"):
        registry.parse_reviewer_verdict(deep, labels)
    with pytest.raises(registry.RegistryError, match="nested deeper"):
        registry.parse_reviewer_verdict("[" * 300_000, labels)
    reason = json.dumps("[" * 900)  # brackets in a string never count
    ok = registry.parse_reviewer_verdict(
        f'[{{"a": "T1", "b": "T2", "collide": false, "reason": {reason}}}]', labels
    )
    assert ok[0].collide is False
    assert registry.MAX_REPLY_DEPTH == 64

    def explodes(*args, **kwargs):
        raise MemoryError("the decoder ran out of memory")

    monkeypatch.setattr(registry.json, "loads", explodes)  # any explosion: a RegistryError
    with pytest.raises(registry.RegistryError, match="MemoryError"):
        registry.parse_reviewer_verdict("[]", labels)


def test_an_exploding_reply_is_an_incident_and_asked_again(tmp_path, rehearsal_journal):
    """The thesis review never crashes on a reply: an unparseable or exploding one is an
    ``incident``, the stored replies are dropped, and the reviewers are asked again, up to
    ``POLICY.agents.review_attempts`` times."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    good = fake_review(tmp_path, False, False)
    bad = ["[" * 300_000, "not json at all"]

    def flaky(prompt):
        return bad.pop(0) if bad else good(prompt)

    outcome = review(env, flaky)
    assert outcome.frozen and set(outcome.seated) == {first, second}
    refused = incidents(env.journal, "review_reply_refused")
    assert [i["attempt"] for i in refused] == [1, 2] and "nested deeper" in refused[0]["detail"]

    env2 = make_env(tmp_path / "b", CANARIES[:2],
                    new_journal(tmp_path / "b" / "j.jsonl", "rehearsal_started"))  # fmt: skip
    thesis_phase(env2, {first: make_thesis("F01", ("close",)),
                        second: make_thesis("F01", ("volume",), direction="long",
                                            data=("bars", "funding"))})  # fmt: skip

    def always_bad(prompt):
        raise RuntimeError("the review session died")

    with pytest.raises(round_mod.RoundError, match="failed 3 times"):
        round_mod.thesis_review(env2.journal, ROUND, stages=env2.stages, review=always_bad,
                                now=START)  # fmt: skip
    assert len(incidents(env2.journal, "review_reply_refused")) == POLICY.agents.review_attempts
    assert records(env2.journal, "collision_resolved") == []
    # a refused reply is never stored for the next run: it asks afresh, and resolves
    with pytest.raises(round_mod.RoundError, match="failed 3 times"):
        round_mod.thesis_review(env2.journal, ROUND, stages=env2.stages,
                                review=lambda prompt: "not json", now=START)  # fmt: skip
    healed = round_mod.thesis_review(
        env2.journal,
        ROUND,
        stages=env2.stages,
        review=fake_review(tmp_path, False, False),
        now=START,
    )
    assert healed.frozen


def test_a_failed_second_seat_keeps_the_first_seats_valid_reply(tmp_path, rehearsal_journal):
    """Task 29b polish: a failed attempt drops only the failing call's reply. Seat 1's valid
    verdict is kept (and reused), so seat 1 is never asked twice; the incident names the seat."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    good = fake_review(tmp_path, False, False)
    asked: list[str] = []

    def second_seat_fails_once(prompt):
        asked.append(prompt)
        if len(asked) == 2:
            return "not json at all"  # seat 2's first reply
        return good(prompt)

    outcome = review(env, second_seat_fails_once)

    assert outcome.frozen and set(outcome.seated) == {first, second}
    assert len(asked) == 3  # seat 1 once, seat 2 twice (re-asking seat 1 too would make four)
    (refused,) = incidents(env.journal, "review_reply_refused")
    assert refused["failed_seat"] == 2 and refused["replies_kept"] == 1


def test_the_first_seats_stored_reply_survives_failed_runs(
    tmp_path, rehearsal_journal, monkeypatch
):
    """The kept reply is on disk: a run whose every attempt fails on seat 2 leaves seat 1's
    verdict for the next run, and an attempt that fails before any reviewer call drops nothing."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    good = fake_review(tmp_path, False, False)
    asked: list[str] = []

    def seat_two_always_fails(prompt):
        asked.append(prompt)
        return good(prompt) if len(asked) == 1 else "not json at all"

    with pytest.raises(round_mod.RoundError, match="failed 3 times"):
        review(env, seat_two_always_fails)
    assert len(asked) == 1 + POLICY.agents.review_attempts  # seat 1 once, seat 2 each attempt
    assert [i["replies_kept"] for i in incidents(env.journal, "review_reply_refused")] == [1, 1, 1]

    real = registry.reviewer_input
    failed: list[int] = []

    def prompt_fails_once(*args, **kwargs):
        if not failed:
            failed.append(1)
            raise ValueError("a prompt the organizer could not build")
        return real(*args, **kwargs)

    monkeypatch.setattr(registry, "reviewer_input", prompt_fails_once)
    later: list[str] = []

    def counted(prompt):
        later.append(prompt)
        return good(prompt)

    outcome = review(env, counted)
    assert outcome.frozen
    assert len(later) == 1  # seat 2 only: seat 1's stored verdict survived both failures
    last = incidents(env.journal, "review_reply_refused")[-1]
    assert last["failed_seat"] is None and last["replies_kept"] == 1


def _two_canaries(tmp_path, rehearsal_journal):
    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    return env


def test_a_fake_reviewer_keeps_the_real_seat_order_after_a_stored_reply(
    tmp_path, rehearsal_journal, monkeypatch
):
    """Polish fix round 1 (M1, the review's probe): a scripted disagreement -- seat 1 collides,
    seat 2 does not -- whose first run stores seat 1's reply and then fails writing seat 2's (an
    organizer fault). A fresh FakeReview on the re-run is asked for seat 2 only; it answers as
    seat 2, so the step stops on the disagreement, never a collision both seats "agreed" on."""

    # the autouse fake_home: the stage root, the stage maps and the salts are the test's own
    assert jail.STAGE_ROOT.is_relative_to(tmp_path)
    assert round_mod.PRIORITY_SALTS.is_relative_to(tmp_path)
    env = _two_canaries(tmp_path, rehearsal_journal)
    real = round_mod._write_private
    writes: list[Path] = []

    def second_reply_write_fails(path, data, *args, **kwargs):
        if ".review-" in path.name:
            writes.append(path)
            if len(writes) == 2:
                raise OSError(28, "No space left on device")
        return real(path, data, *args, **kwargs)

    monkeypatch.setattr(round_mod, "_write_private", second_reply_write_fails)
    with pytest.raises(round_mod.RoundError, match="organizer-side fault"):
        review(env, fake_review(tmp_path, True, False))
    monkeypatch.setattr(round_mod, "_write_private", real)
    fresh = fake_review(tmp_path, True, False)
    with pytest.raises(round_mod.ReviewUndecided):
        review(env, fresh)
    assert fresh.calls == 1  # seat 2 only: seat 1's reply came from the store
    assert records(env.journal, "collision_resolved") == []


def test_a_failure_after_the_replies_parsed_keeps_every_reply(
    tmp_path, rehearsal_journal, monkeypatch
):
    """Polish fix round 1 (M7): a failure that is neither a call nor an unparseable reply -- seat
    2's prompt that cannot be built, after seat 1's reply parsed -- drops nothing: seat 1 is not
    asked again, and the incident names no seat. A failed session drops that call alone."""

    env = _two_canaries(tmp_path, rehearsal_journal)
    good = fake_review(tmp_path, False, False)
    asked: list[str] = []

    def counted(prompt):
        asked.append(prompt)
        return good(prompt)

    real = registry.reviewer_input
    built: list[int] = []

    def seat_two_prompt_fails_once(*args, **kwargs):
        built.append(1)
        if len(built) == 2:
            raise ValueError("a prompt the organizer could not build")
        return real(*args, **kwargs)

    monkeypatch.setattr(registry, "reviewer_input", seat_two_prompt_fails_once)
    outcome = review(env, counted)
    assert outcome.frozen
    assert len(asked) == 2  # seat 1 once (kept), seat 2 once: nothing asked twice
    (refused,) = incidents(env.journal, "review_reply_refused")
    assert refused["failed_seat"] is None and refused["replies_kept"] == 1

    env2 = _two_canaries(
        tmp_path / "b", new_journal(tmp_path / "b" / "j.jsonl", "rehearsal_started")
    )
    calls: list[str] = []

    def seat_one_session_dies_once(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("the review session died")
        return good(prompt)

    assert review(env2, seat_one_session_dies_once).frozen
    (died,) = incidents(env2.journal, "review_reply_refused")
    assert died["failed_seat"] == 1 and died["replies_kept"] == 0
    assert len(calls) == 3


def test_an_organizer_side_fault_is_an_incident_never_a_re_ask(
    tmp_path, rehearsal_journal, monkeypatch
):
    """Task 29b polish: an OSError (a full disk writing the stored replies) is the organizer's,
    not the reply's: one ``review_organizer_fault`` incident, no further session; the next run
    reuses the reply already stored."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    good = fake_review(tmp_path, False, False)
    asked: list[str] = []

    def counted(prompt):
        asked.append(prompt)
        return good(prompt)

    real = round_mod._write_private
    writes: list[Path] = []

    def disk_full_on_the_second_reply(path, data, *args, **kwargs):
        if ".review-" in path.name:
            writes.append(path)
            if len(writes) == 2:
                raise OSError(28, "No space left on device")
        return real(path, data, *args, **kwargs)

    monkeypatch.setattr(round_mod, "_write_private", disk_full_on_the_second_reply)
    with pytest.raises(round_mod.RoundError, match="organizer-side fault"):
        review(env, counted)
    assert len(asked) == 2  # each seat once: nothing was asked again
    (fault,) = incidents(env.journal, "review_organizer_fault")
    assert "No space left" in fault["detail"] and fault["attempt"] == 1
    assert incidents(env.journal, "review_reply_refused") == []
    assert records(env.journal, "collision_resolved") == []

    monkeypatch.setattr(round_mod, "_write_private", real)
    outcome = review(env, counted)
    assert outcome.frozen
    assert len(asked) == 3  # seat 1's stored reply was reused; seat 2 asked again


def test_a_spec_amendment_and_a_ruling_amendment_never_confuse_each_other(
    tmp_path, rehearsal_journal
):
    """Both are ``amendment`` records; only ``action: collision_ruling`` is a ruling. A spec
    amendment naming the same round, step and pair changes no ruling."""

    env = make_env(tmp_path, CANARIES[:2], rehearsal_journal)
    first, second = CANARIES[:2]
    thesis_phase(env, {first: make_thesis("F01", ("close",)),
                       second: make_thesis("F01", ("volume",), direction="long",
                                           data=("bars", "funding"))})  # fmt: skip
    split = fake_review(tmp_path, True, False)
    with pytest.raises(round_mod.ReviewUndecided):
        review(env, split)
    spec = {"round_id": ROUND, "step": 1, "pair": [first, second], "ruling": "keep",
            "quote": "Spec 9: the family cap is 2.", "amends": "spec §8.2"}  # fmt: skip
    journal.append(env.journal, journal.AMENDMENT, spec)
    assert round_mod._journaled_rulings(journal.read(env.journal), ROUND, 1) == {}
    with pytest.raises(round_mod.RoundRefused, match="no ruling"):
        review(env, split, amendments={f"{first}/{second}": "keep"}, quote="x")
    outcome = review(env, split, rulings={f"{first}/{second}": "displace"}, quote="They collide.")
    assert len(outcome.displaced) == 1
    amendments = records(env.journal, journal.AMENDMENT)
    assert amendments == [spec]  # the spec amendment stands alone, untouched
    (decision,) = [d for d in records(env.journal, journal.USER_DECISION)
                   if d["decision"].get("action") == "collision_ruling"]  # fmt: skip
    assert decision["decision"]["ruling"] == "displace"


def test_final_host_witness_failure_blocks_close_even_without_pending_receipts(
    tmp_path, rehearsal_journal
):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    runner, _ = make_runner(env, Plan(finishing(env.stages, submits=(1,))))
    runner.run()
    assert all(
        not view.pending
        for view in round_mod.round_views(journal.read(env.journal), ROUND).values()
    )
    env.witness.down = True
    with pytest.raises(round_mod.RoundRefused, match="final host witness is incomplete"):
        runner.close()
    assert records(env.journal, "round_closed") == []
    env.witness.down = False
    assert runner.close()["round_id"] == ROUND


@pytest.mark.parametrize("missing", ["witness", "evidence-root", "both"])
def test_close_api_cannot_omit_final_host_evidence(tmp_path, rehearsal_journal, missing):
    env = make_env(tmp_path, CANARIES[:1], rehearsal_journal)
    runner, _ = make_runner(env, Plan(finishing(env.stages)))
    runner.run()
    kwargs = {"witness": env.witness, "witness_out": env.witness_out}
    if missing in {"witness", "both"}:
        kwargs.pop("witness")
    if missing in {"evidence-root", "both"}:
        kwargs.pop("witness_out")
    with pytest.raises(round_mod.RoundRefused, match="closing requires a final host witness"):
        round_mod.close_round(env.journal, ROUND, now=env.clock.time(), **kwargs)
    assert records(env.journal, "round_closed") == []
