"""The Top-40 V9 round runner (spec §7 "Runner"; plan Task 29).

The runner is the organizer service that runs one round for every team: it queues the teams in a
salted order, fills ``concurrency`` slots, and for each team runs one headless session after
another -- a *segment* each -- until the team's round is over. It keeps every team's budget clock,
watches every session's stream, harvests submissions, and journals everything it does before it
does it. It is a service (``scripts/top40v9_round.py run`` under the systemd template beside it):
when it dies, it is restarted, and it rebuilds the round from the journal and the clocks.

**Who may run.** Before the user's green light, nothing launches a real team session. The gate
(:func:`activation_mode`) holds in :meth:`RoundRunner.open` and :meth:`RoundRunner.run`, before any
runtime exists:

- real teams (``POLICY.teams``) run only on the real journal (``probes.JOURNAL``), and only once it
  records ``activated_a1``;
- rehearsal teams (``canary-NN``) run only on another journal, which must record
  ``rehearsal_started`` (``activation_required=False`` waives that flag, and nothing else);
- a stage map that mixes the two kinds is refused;
- no round opens or runs once the journal records ``field_frozen`` or ``sealed_observed`` (spec
  R3: rounds are added only before any holdout read; :func:`refuse_after_the_freeze`, Task 38).

**A segment**, for one team in one slot, in this order:

1. the jail spec and the OS probe (``probes.run_os_probe``), journaled as ``segment_probed``; then
   the private HOME is checked for tampering (R-HOME-TAMPER): a tampered HOME is an ``incident``
   (``home_tampered``) with the evidence, the protected paths are restored (:func:`restore_home`)
   and the segment launches, its time charged as always. The third tampering in a round parks the
   team for the orchestrator's decision (``repair``), which no later ``run`` takes for it;
2. ``segment_launched`` is journaled (with the stage's kit sha and IS mount id), the clock segment
   opens (``BudgetClock.start_segment``), ``budget.json`` is published, and the session is launched
   (a fresh or resumed Codex app-server thread for the team's current role);
3. the init gate on the stream's first event: it must be the top-level ``system/init``, and
   ``streams.init_gate`` must find nothing (``segment_probed``, ``probe: init_gate``);
4. the stream is watched. Every ``POLICY.budget.harvest_interval_seconds`` the runner heartbeats
   the clock with the stall so far, publishes ``budget.json`` and harvests the outbox. A stall is
   credited by the clock itself; when one ends, the runner heartbeats and publishes at once. So
   is the host's sleep (R-HOST-SUSPEND): the segment's ``SuspendMeter`` reads how far the wall
   clock jumped past the monotonic one, every heartbeat passes it, and the first loop after a
   wake-up heartbeats at once, moving the deadline by the sleep. The init timeout and the kill
   grace are the session's own time, so a sleep inside them is added to their ends;
5. the deadline is the runner's own observation (``BudgetClock.remaining`` reaching zero), never a
   team file. At that step the outbox is harvested first; a step that ran more than
   ``POLICY.budget.grace_incident_seconds`` past the deadline is an ``incident`` (``deadline_lag``).
   Then SIGINT, SIGTERM half the kill grace later, SIGKILL at its end -- each signal recorded as
   the runner sent it;
6. after the exit: the final harvest, ``end_segment`` with the receipt's stall and the sleep as of
   the session's end, the model audit (``streams.audit_receipt``), and ``segment_ended`` with the
   outcome, any credit it owes and the team's state after it.

**Faults and credit (ruling R-CRASH-CREDIT).** A team's own crash is charged: only the restart
overhead -- exit to relaunch, probe included -- goes uncharged, because the clock is stopped
between segments; a stall open at the exit keeps its in-segment ``rate_limit`` credit. An init-gate
refusal is credited whole (``init_gate``). Organizer-attributable losses earn ``organizer_bug``
(the loss plus ``POLICY.budget.organizer_bug_credit_minutes``), each under its own ref:

- a launcher or jail fault (one bonus per run of consecutive ones);
- a session the host's OOM killer took -- only on positive evidence (ruling R-OOM-SPLIT, N1): the
  scope's own ``memory.events``, read before the scope is torn down, shows no ``oom_kill`` and no
  ``oom_group_kill``, AND the kernel log names a host-wide (``CONSTRAINT_NONE``) OOM kill of that
  scope. Anything less -- an unreadable ``memory.events``, no kernel line, a count above zero --
  is the team's crash, with an ``incident`` (``oom_signs``) carrying the raw evidence, for the
  orchestrator to adjudicate by hand (``repair --action organizer_bug``);
- the runner's own halt, credited when the restarted runner recovers the session (unless the
  runner had already acted on its deadline: then it cost the team nothing).

A reboot keeps its ``reboot`` cause. Every credit a ``segment_ended`` owes is journaled in it
before it is granted, so a restart replays what was owed and not yet granted; the ``segment_ended``
is journaled before anything that may fail after the session (N4), and a recovery that finds an
init-gate refusal without its end re-derives the credit and the fault.

**Retries (ruling I7).** Every fault is retried after a capped backoff of
:data:`FAULT_BACKOFF_SECONDS`, uncharged (the clock is stopped) and without holding a slot.
Transient faults (crash, rate limit, an error result, an organizer kill) are retried
for as long as it takes, never parked (R-FAULT-BACKOFF); every :data:`STUCK_FAULTS` in a row is
an ``incident`` (``stuck``) for the organizer, the backoff staying at its cap. Organizer-
configuration faults (probe, launcher, init gate) park the team once the backoff is used up.
Parking is journaled as an ``incident`` and frees the slot. The next ``run`` retries the team.
A third HOME
tampering parks it until a repair. ``repair_granted`` (:func:`grant_repair`) with ``action:
fresh_session`` gives a team a fresh session and un-parks it; ``unpark`` un-parks it, its session
kept. A repair that lands while the team's slot is still leaving waits for it (N8).

**Lane reads (N2).** Every file read from a team's lane -- the outbox's ``SUBMISSION.json`` and
``DONE``, a candidate's ``strategy.py`` -- must be a regular file: opened ``O_NOFOLLOW`` under
directory fds, ``S_ISREG`` checked on the open fd, size capped. A directory, symlink, FIFO or
device there is an invalid team artifact: an ``incident`` (``lane_artifact``), ignored, never a
halt and never an ``organizer_bug``.

**What ends a team's round:** the deadline, ``t9 done`` (the lane's ``outbox/DONE`` changed since
the round opened), an early end with less than ``POLICY.budget.early_end_minimum_minutes`` left, or
``POLICY.budget.idle_resumes_close`` consecutive idle resumes. A segment is idle only when it
exited 0 with a ``success`` result that is not ``is_error``, saw no stall, and used no tool; one
that used a tool resets the count, anything else leaves it alone.

**Submissions.** ``outbox/SUBMISSION.json`` is harvested at every beat, at the deadline step, after
the exit, and first thing when a dead runner's segment is recovered. A receipt counts when the
organizer harvested it before acting on the deadline, and the evaluation its ``ledger_begin`` and
``ledger_end`` name is in the organizer's witness copy: a full-IS begin of its ``candidate_sha``
under the round's kit, IS mount and policy, closed by that ``ok`` end. Receipt metrics are never
read. A verdict is final when the copy confirms it, or refutes it after a witness pass that took
the team's ledger in full; otherwise it is pending (``confirmed: null``, ``counts: null``) and is
judged again after later passes, the verdict journaled as a second ``submission_received`` with
``rejudged_of``. At close a final ``--once --reverify`` pass judges what is left, and a receipt
whose team's own ledger the witness flags (tampered, broken, oversized) is refuted as
team-caused (N3). A receipt still pending waits on the organizer's side: the round cannot close
until the orchestrator settles it (``repair --action settle_receipt``, journaled as
``repair_granted`` and as the receipt's final ``submission_received``). A receipt counted at
recovery is checked against the deadline by the stream log's mtime and the receipt's own
``submitted_utc`` (N9).

**The witness** runs on the main thread only, through its CLI: ``--once --reverify`` at boot,
``--once`` every :data:`WITNESS_INTERVAL_SECONDS` and whenever a receipt waits for it. So a slow
pass never stalls a slot, its heartbeats or its ``budget.json``. Team findings (exit bits 4, 8, 16)
are journaled as an ``incident`` with the ``status.json`` digest whenever they change.

**Restart.** Every team-scoped record carries the team's state after it (``after``), so
:func:`round_views` rebuilds the round from the journal alone. A segment left open by a dead
runner is harvested, closed by ``BudgetClock.recover`` and resumed. An unexpected exception halts
every slot at once, journals ``runner_halt``, and raises :class:`RunnerHalted`.

**The priority salt** (Task 29b). Opening a round mints a fresh priority salt
(:data:`PRIORITY_SALT_BYTES` from ``secrets``; never the published ``salt_hex``), stores it
organizer-private (``private/priority-salts/``, 0600, written once and atomically) and only then
journals its commitment in ``round_opened`` (``registry.ROUND_OPENED_COMMITMENT``). A restart reads
the stored salt and checks it against the commitment; a missing or different one is refused, never
minted again. Only ``collision_resolved`` reveals it.

**Thesis rounds** (``kind: thesis``, ``POLICY.budget.thesis_minutes``, charged). Every harvest
also takes ``outbox/THESIS.json`` (read like every lane file) and puts its thesis through
``thesis.check`` (R-ONE-THESIS-PATH): a valid one harvested in time is ``thesis_registered``
(``registry.registered_payload``); a refused or late one is an ``incident``. The team's
``feedback/THESIS-STATUS.json`` (what ``t9 thesis status`` prints) is written atomically, never
through a link, and never names a team or holds a stage token. :func:`thesis_review` (the CLI's
``thesis-review``) then runs the collision review step by step: the registry replayed from the
journal, both reviewers asked, the orchestrator's rulings on a split journaled verbatim, the step
journaled ``collision_resolved``, and each displaced team's ``directive_issued`` queuing its
re-thesis loop -- ``POLICY.budget.rethesis_minutes`` on a clock of its own, so it is credited,
at most ``max_rethesis_loops`` loops. A team displaced after its last loop proceeds with its
flagged thesis (R-STUCK-THESIS): nothing waits for it. ``registry_frozen`` closes the review, and a
thesis round closes only after it.

**Directives** (R-DIRECTIVE-WIRING). A segment's prompt carries every directive issued to its team
since the team's last segment, as ``registry.directive_prompt_block`` lets it through (family labels
only); one it refuses is an ``incident`` and is never sent.

**The bounded kill** (carried from Task 25). ``runtime``'s kill waits a bounded time, escalates to
the scope, and gives up; a session that outlives it is an ``incident`` (``kill_failed``), the run
goes on, and a team not yet CLOSED is held (parked) until the orchestrator's repair, so a second
session never starts beside it. The deadline sequence cannot hang.

**Pause** is the user's word for "launch nothing new" (``pause_round``, a ``user_decision`` with
the user's verbatim quote). Launches also wait while ``MemAvailable`` is under
``POLICY.host.min_available_ram_gb``.

**The replace step** (:func:`replace_stages`) is ``workspace.replace_stages`` behind this module's
guard -- a required argument there, checked again just before the swap (N6): the journal must
belong to the stage map, no runner may hold any journal in use (the lock is keyed by the journal's
real path, N5), no session may be open, and no jail may be live. The swap is journaled as
``repair_granted`` twice, ``phase: started`` before it and ``phase: completed`` after it; a start
without either a completion or a rollback is repaired by the next ``run`` before anything else
(:func:`finish_interrupted_replace`).
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import enum
import fcntl
import functools
import hashlib
import importlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

import pandas as pd

from crypto_trade.tournament.v9 import clock as budget_clock
from crypto_trade.tournament.v9 import (
    jail,
    journal,
    kit,
    kit_build,
    ledger,
    probes,
    registry,
    runtime,
    streams,
    thesis,
    workspace,
)
from crypto_trade.tournament.v9.policy import POLICY, Policy, policy_sha256

# The organizer's files. The journal path is probes.JOURNAL, read at call time, never restated.
STAGE_MAP = probes.PRIVATE_DIR / "stage-map.json"
ROUNDS_DIR = probes.PRIVATE_DIR / "rounds"
WITNESS_OUT = probes.PRIVATE_DIR / "witness"
REHEARSAL_DIR = probes.TOURNAMENT_DIR / "rehearsal"
REHEARSAL_JOURNAL = REHEARSAL_DIR / "journal.jsonl"
REHEARSAL_STAGE_MAP = REHEARSAL_DIR / "stage-map.json"
REHEARSAL_ROUNDS_DIR = REHEARSAL_DIR / "rounds"
REHEARSAL_WITNESS_OUT = REHEARSAL_DIR / "witness"
WITNESS_SCRIPT = jail.REPO_ROOT / "scripts" / "top40v9_ledger_witness.py"
UNIT_TEMPLATE = probes.TOURNAMENT_DIR / "systemd" / "top40v9-round.service"
VMSTAT = Path("/proc/vmstat")
CGROUP_ROOT = Path("/sys/fs/cgroup")
# Each round's priority salt (Task 29b): organizer-private, one file per journal and round, written
# once and never minted again. Its commitment is journaled in round_opened; the registry reveals it.
PRIORITY_SALTS = probes.PRIVATE_DIR / "priority-salts"
PRIORITY_SALT_SCHEMA = "top40-v9-priority-salt-v1"
PRIORITY_SALT_BYTES = 32  # 256 bits from ``secrets``: at least registry.MIN_SALT_BYTES
THESIS_KIND = "thesis"
DIVERGE = "diverge"  # Task 31's directive kind (uniqueness.DIVERGE): for the next research round
THESIS_STATUS_SCHEMA = "top40-v9-thesis-status-v1"
MAX_THESIS_BYTES = 256 * 1024  # an outbox/THESIS.json receipt read from a lane
# The runner adds these keys to the registry's payloads; they are stripped before a replay.
RUNNER_KEYS = ("round_id", "step", "held")
COLLISION_RULINGS = ("keep", "displace")  # keep: no collision; displace: the collision stands

# Operational constants (ruling R-TRANSPORT-CONSTANTS): how the organizer works, never what a team
# gets -- no team's budget, deadline or result depends on any of them.
WITNESS_INTERVAL_SECONDS = 60.0  # the carries: the witness CLI every 60 s during a round
WITNESS_TIMEOUT_SECONDS = 600.0  # one witness pass (on the main thread: no slot waits for it)
INIT_TIMEOUT_SECONDS = 120.0  # no system/init by then is an init-gate failure (credited)
MAX_LANE_FILE_BYTES = 1 << 20  # a receipt or a DONE marker read from a lane
MAX_CANDIDATE_BYTES = 4 << 20  # a candidate's strategy.py copied out of a lane
MAX_DETAIL_CHARS = 2000  # free text kept in a journal record
MAX_JSON_DEPTH = 64  # nesting a team-written JSON file may have (deeper is refused, never parsed)
MIN_SALT_BYTES = 16
MIN_WAIT_SECONDS = 1e-3  # the shortest wait for a stream event
# Ruling I7: the wait before a team's next attempt after its 1st, 2nd and 3rd-or-later consecutive
# fault. Uncharged: the clock is stopped between segments.
FAULT_BACKOFF_SECONDS = (60.0, 300.0, 900.0)
FAULT_RETRIES = len(FAULT_BACKOFF_SECONDS)  # configuration-fault retries before a team is parked
# Ruling R-HOME-TAMPER: the third HOME tampering in a round parks the team for the orchestrator.
HOME_TAMPER_PARK_AT = 3
# Ruling N7: after this many consecutive transient faults the team is reported stuck (an
# incident); it keeps backing off at the longest step and is never parked for them.
STUCK_FAULTS = 6
MAX_EVIDENCE_BYTES = 1 << 20  # what a tampered HOME file is hashed over

TRANSIENT_FAULTS = frozenset({"crash", "rate_limit", "error_result", "organizer_kill"})
CONFIG_FAULTS = frozenset({"probe", "launcher", "init_gate"})  # park repeated configuration faults
TEAM_FAULTS = frozenset({"tampered"})  # the team's own doing that a retry cannot mend: park
# A session that outlived every kill (Task 29b): parked at once, so a second session never starts
# beside it, until the orchestrator has stopped it and repairs the team.
HOLD_FAULTS = frozenset({"kill_failed"})
HELD_PARKS = TEAM_FAULTS | HOLD_FAULTS  # parks no restart lifts: only a repair does
FRESH_SESSION = "fresh_session"  # repair_granted action: a fresh session, and the team unparked
UNPARK = "unpark"  # repair_granted action: the team unparked, its session kept
SETTLE_RECEIPT = "settle_receipt"  # repair_granted action: a pending receipt's verdict, by hand
ORGANIZER_BUG_REPAIR = "organizer_bug"  # repair_granted action: an organizer_bug credit, by hand
REPAIR_ACTIONS = (FRESH_SESSION, UNPARK, SETTLE_RECEIPT, ORGANIZER_BUG_REPAIR)
REPLACE_STAGES = "replace_stages"  # repair_granted action of the replace step (two phases)
TEAM_REPAIRS = (FRESH_SESSION, UNPARK)  # the repairs that change a team's own state
KILL_SIGNALS = ("SIGINT", "SIGTERM", "SIGKILL")  # spaced evenly over the kill grace
RUNNER_LOCK_SUFFIX = ".runner.lock"
PAUSE, UNPAUSE = "pause_round", "unpause_round"
AMENDED = "a1_amended"  # a launch hold: A1 was amended under the running runner (N5)
REAL, REHEARSAL = "real", "rehearsal"
ACTIVATED, REHEARSAL_FLAG, WAIVED = "activated", "rehearsal", "waived"
GIB = 1 << 30

_SAFE_ROUND = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_HEX = re.compile(r"(?:[0-9a-f]{2})+")
_SHA = re.compile(r"[0-9a-f]{64}")
_CANARY = re.compile(r"canary-[0-9]{2}")
_TEAM_WORD = re.compile(r"(team|canary)-\d+")
_ENDED = object()
LANE_REFUSED = object()  # a lane file that is no regular file within the cap (N2)


class RoundError(RuntimeError):
    """The runner was asked something inconsistent: a bad config, a round that does not match its
    journal, a stage set that disagrees with itself."""


class RoundRefused(RoundError):  # noqa: N818 - named for what it reports
    """A gate refused: activation, a closed round, a held lock, an unfinished team, a live
    session."""


class RunnerHalted(RuntimeError):  # noqa: N818 - named for what it reports
    """An organizer bug stopped every slot at once, as a crash would. Restart the runner: it
    recovers every open segment from the journal and the clocks."""


class TeamState(enum.StrEnum):
    QUEUED = enum.auto()
    PROBING = enum.auto()
    RUNNING = enum.auto()
    STALLED = enum.auto()
    RESUMING = enum.auto()
    FAULT = enum.auto()
    CLOSED = enum.auto()


# --------------------------------------------------------------------------------------------------
# configuration


@dataclasses.dataclass(frozen=True)
class RoundConfig:
    """One round: its id (never a team's name: ``budget.json`` publishes it into every stage), its
    kind (the prompt of a fresh segment), each team's charged budget, the slots and the salt."""

    round_id: str
    kind: Literal["thesis", "research"]
    budget_seconds: float
    concurrency: int
    salt_hex: str

    def __post_init__(self) -> None:
        if not isinstance(self.round_id, str) or not _SAFE_ROUND.fullmatch(self.round_id):
            raise RoundError(f"round_id must match {_SAFE_ROUND.pattern}: {self.round_id!r}")
        if _TEAM_WORD.search(self.round_id):
            raise RoundError(f"round_id {self.round_id!r} names a team; it is published to all")
        if self.kind not in ("thesis", "research"):
            raise RoundError(f"kind must be 'thesis' or 'research': {self.kind!r}")
        budget = self.budget_seconds
        if isinstance(budget, bool) or not isinstance(budget, int | float):
            raise RoundError(f"budget_seconds must be a number: {budget!r}")
        if not math.isfinite(budget) or budget <= 0:
            raise RoundError(f"budget_seconds must be positive and finite: {budget!r}")
        object.__setattr__(self, "budget_seconds", float(budget))
        slots = self.concurrency
        if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
            raise RoundError(f"concurrency must be a positive integer: {slots!r}")
        if not isinstance(self.salt_hex, str) or not _HEX.fullmatch(self.salt_hex):
            raise RoundError("salt_hex must be lowercase hex, whole bytes")
        if len(self.salt_hex) < 2 * MIN_SALT_BYTES:
            raise RoundError(f"salt_hex must hold at least {MIN_SALT_BYTES} bytes")

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def default_budget_seconds(kind: str, policy: Policy = POLICY) -> float:
    """A round's charged budget per team: the research hours, or the thesis minutes."""

    if kind == "research":
        return policy.budget.research_hours_per_round * 3600.0
    if kind == "thesis":
        return policy.budget.thesis_minutes * 60.0
    raise RoundError(f"kind must be 'thesis' or 'research': {kind!r}")


def allowed_budgets(kind: str, policy: Policy = POLICY) -> tuple[float, ...]:
    """The budget a real round has: the research hours, or the thesis minutes (charged). A
    re-thesis is never a round of its own: it is a loop inside the thesis round, on a clock of its
    own (``rethesis_minutes``, credited)."""

    return (default_budget_seconds(kind, policy),)


def salted_order(teams: Iterable[str], salt_hex: str) -> list[str]:
    """The queue: teams sorted by sha256(salt || team), the salt as bytes. Stable for a salt."""

    salt = bytes.fromhex(salt_hex)

    def key(team: str) -> tuple[str, str]:
        return hashlib.sha256(salt + team.encode("ascii")).hexdigest(), team

    return sorted(teams, key=key)


# --------------------------------------------------------------------------------------------------
# wall time and host evidence


class Timebase(Protocol):
    """The runner's wall time: epoch seconds, sleeping, waiting on an event, the boot id, and its
    slot threads (a virtual timebase must know every thread that sleeps on it)."""

    def time(self) -> float: ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...

    def wait(self, event: threading.Event, timeout: float) -> bool: ...

    def boot_id(self) -> str: ...

    def thread(self, target: Callable[[], None], name: str) -> threading.Thread: ...


class SystemTimebase:
    """The real one: ``time.time`` (never monotonic: the clock publishes calendar deadlines),
    and ``time.monotonic``, which stops while the host sleeps, to measure that sleep
    (R-HOST-SUSPEND)."""

    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))

    def wait(self, event: threading.Event, timeout: float) -> bool:
        return event.wait(max(0.0, timeout))

    def boot_id(self) -> str:
        return budget_clock.current_boot_id()

    def thread(self, target: Callable[[], None], name: str) -> threading.Thread:
        worker = threading.Thread(target=target, name=name, daemon=True)
        worker.start()
        return worker


class HostEvidence(Protocol):
    """What the host says about a session that died without the runner's signal -- evidence the
    team cannot forge (ruling R-OOM-SPLIT, revised): the host's OOM-kill count, the jail scope's
    own cgroup ``memory.events``, and the kernel's report of a host-level OOM kill in that scope."""

    def oom_kills(self) -> int | None: ...

    def scope_events(self, unit: str | None) -> Mapping[str, int] | None: ...

    def kernel_oom_kill(self, unit: str | None) -> str | None: ...


class SystemHostEvidence:
    """The host's evidence, best effort, never raising:

    - ``oom_kills``: ``oom_kill`` from ``/proc/vmstat``. The kernel counts every OOM kill there,
      a team's own ``MemoryMax`` kill included, so it is raw evidence only, never proof;
    - ``scope_events``: the scope's ``memory.events`` (``oom``, ``oom_kill``, ``oom_group_kill``),
      its cgroup found once through the user manager (``ControlGroup``) and read while it exists;
    - ``kernel_oom_kill``: the kernel's own report (``dmesg``) of a global OOM kill
      (``constraint=CONSTRAINT_NONE``) of a task in this unit's scope: the only positive evidence
      of a host-level kill. Each launch's unit name is fresh, so no older line can match."""

    def __init__(
        self,
        vmstat: Path = VMSTAT,
        cgroup_root: Path = CGROUP_ROOT,
        dmesg: Sequence[str] = ("dmesg", "--kernel", "--nopager"),
    ):
        self.vmstat = Path(vmstat)
        self.cgroup_root = Path(cgroup_root)
        self.dmesg = tuple(dmesg)
        self._groups: dict[str, str] = {}

    def oom_kills(self) -> int | None:
        try:
            for line in self.vmstat.read_text(encoding="ascii").splitlines():
                name, _, value = line.partition(" ")
                if name == "oom_kill":
                    return int(value)
        except (OSError, ValueError):
            return None
        return None

    def _group(self, unit: str) -> str | None:
        if unit not in self._groups:
            try:
                done = subprocess.run(  # noqa: S603 - fixed argv
                    ["systemctl", "--user", "show", f"{unit}.scope", "-p", "ControlGroup",
                     "--value"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                    env={"PATH": "/usr/bin:/bin", **jail.host_plumbing_env()},
                )  # fmt: skip
            except (OSError, subprocess.TimeoutExpired):
                return None
            group = done.stdout.strip()
            if done.returncode != 0 or not group.startswith("/"):
                return None  # a collected or unknown scope has no cgroup: nothing is cached
            self._groups[unit] = group
        return self._groups[unit]

    def scope_events(self, unit: str | None) -> Mapping[str, int] | None:
        if not unit:
            return None
        group = self._group(unit)
        if group is None:
            return None
        return parse_memory_events(self.cgroup_root / group.lstrip("/") / "memory.events")

    def kernel_oom_kill(self, unit: str | None) -> str | None:
        if not unit:
            return None
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv
                list(self.dmesg), capture_output=True, text=True, timeout=10, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0:
            return None
        return host_oom_kill_line(done.stdout, unit)


def parse_memory_events(path: Path) -> dict[str, int] | None:
    """A cgroup's ``memory.events`` as ``{name: count}``, or ``None`` when it cannot be read."""

    try:
        text = Path(path).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    events: dict[str, int] = {}
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        if value.strip().isdigit():
            events[name] = int(value)
    return events


def host_oom_kill_line(log: str, unit: str) -> str | None:
    """The kernel's report of a global OOM kill (``constraint=CONSTRAINT_NONE``) of a task whose
    memory cgroup is ``unit``'s scope, from a kernel log; ``None`` when there is none."""

    scope = f"/{unit}.scope"
    for line in reversed(log.splitlines()):
        if "oom-kill:" not in line or "constraint=CONSTRAINT_NONE" not in line:
            continue
        for field in line.split(","):
            if field.startswith("task_memcg=") and field.removeprefix("task_memcg=").endswith(
                scope
            ):
                return _clip(line, 1000)
    return None


def kill_attribution(
    scope_events: Mapping[str, int] | None, kernel_line: str | None
) -> Literal["organizer"] | None:
    """R-OOM-SPLIT (revised): ``"organizer"`` only on positive evidence -- the scope's own
    ``memory.events`` was read and shows no OOM kill (``oom_kill`` and ``oom_group_kill`` zero),
    and the kernel reports a host-level OOM kill of a task in that scope. Anything else, missing or
    ambiguous evidence included, is ``None``: the team's crash, charged, with the evidence
    journaled for the orchestrator to adjudicate by hand."""

    if not kernel_line or scope_events is None or "oom_kill" not in scope_events:
        return None  # a memory.events without its oom_kill line proves nothing
    if scope_events["oom_kill"] or scope_events.get("oom_group_kill", 0):
        return None
    return "organizer"


# --------------------------------------------------------------------------------------------------
# small helpers


def clip(text: object, limit: int = MAX_DETAIL_CHARS) -> str:
    """``text`` on one line (whitespace runs collapsed), at most ``limit`` characters."""

    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[: limit - 3] + "..."


_clip = clip  # the private name, kept for its callers


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _same_file(a: Path, b: Path) -> bool:
    """Whether ``a`` and ``b`` are one file: the same ``(st_dev, st_ino)`` -- a hard link, a
    symlink, a relative path or a bind mount alike. A path that does not exist is compared by its
    real path."""

    try:
        first, second = os.stat(a), os.stat(b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _is_real_journal(path: Path) -> bool:
    """Whether ``path`` is the tournament journal, through any link or alias (M3, M1 of 29b)."""

    return _same_file(Path(path), Path(probes.JOURNAL))


def _journal_identity(journal_path: Path) -> str:
    """The one name of a journal, whatever path reaches it: the tournament's or the rehearsal's own
    path when it is that file (a hard link included), else its real path. Locks and salt stores
    are keyed by it."""

    for canonical in (probes.JOURNAL, REHEARSAL_JOURNAL):
        if _same_file(Path(journal_path), Path(canonical)):
            return os.path.realpath(canonical)
    return os.path.realpath(journal_path)


def runner_lock_path(journal_path: Path) -> Path:
    """One runner per journal: the lock beside it, held for the whole of ``run``. Keyed on the
    journal's real path, so every alias of one journal shares one lock (N5)."""

    path = Path(_journal_identity(journal_path))
    return path.with_name(path.name + RUNNER_LOCK_SUFFIX)


@contextlib.contextmanager
def _runner_lock(journal_path: Path, what: str):
    path = runner_lock_path(journal_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RoundRefused(
                f"a round runner holds {path}: {what} waits until it stops"
            ) from None
        yield
    finally:
        os.close(fd)


def runner_active(journal_path: Path) -> bool:
    """Whether a runner holds the lock beside ``journal_path`` (checked without waiting).

    An exclusive probe of the lock itself: only for the organizer's own writers (the replace
    step's guard), which hold the journal's runner lock already. Never for a reader -- a probe that
    takes the lock for an instant refuses a runner starting in that instant; a status reads
    :func:`runner_held` instead (gap G4)."""

    path = runner_lock_path(journal_path)
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# --------------------------------------------------------------------------------------------------
# read-only views for status commands (gap G4): no lock taken, no clock file created or locked

PROC_LOCKS = Path("/proc/locks")


def flock_held(path: Path, locks: Path | None = None) -> bool | None:
    """Whether a process holds an ``flock`` on ``path``, read from ``locks`` (``PROC_LOCKS``,
    ``/proc/locks``): the file itself is never opened, so a reader can never stand in the way of a
    (re)starting runner, as an exclusive probe would (:func:`runner_active`). ``False`` when the
    file does not exist; ``None`` when ``/proc/locks`` cannot be read (the state is unknown, never
    "free"). ``/proc/locks`` names a file by device and inode, which on btrfs subvolumes or
    overlayfs may differ from ``stat``'s: there a lock is never seen (fail-safe: a second runner
    still refuses on the lock itself)."""

    try:
        info = os.stat(path)
    except FileNotFoundError:
        return False
    try:
        text = Path(PROC_LOCKS if locks is None else locks).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    wanted = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    # A holder's line is "N: FLOCK ADVISORY WRITE <pid> <maj:min:inode> 0 EOF"; a waiter's has
    # "->" in the second field, so it never matches.
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 6 and fields[1] == "FLOCK" and fields[5] == wanted:
            return True
    return False


def runner_held(journal_path: Path, locks: Path | None = None) -> bool | None:
    """Whether a runner (or ``close``, ``thesis-review`` or the replace step, which take the same
    lock) holds the lock beside ``journal_path``, read without touching it (:func:`flock_held`)."""

    return flock_held(runner_lock_path(journal_path), locks)


def copy_clocks(source: Path, target: Path) -> None:
    """Every regular ``*.json`` clock of ``source`` copied into ``target`` (links and anything
    that is not a regular file skipped; ``target`` is created). Each is opened read-only and
    without following a link; the clocks are written by rename, so a copy is one whole file."""

    target.mkdir(parents=True, exist_ok=True)
    if not source.is_dir():
        return
    for entry in sorted(source.iterdir()):
        if entry.suffix != ".json" or not stat.S_ISREG(entry.lstat().st_mode):
            continue
        try:
            fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            continue  # replaced by a link, or gone, since it was listed
        with os.fdopen(fd, "rb") as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                (target / entry.name).write_bytes(handle.read())


def round_status_readonly(
    journal_path: Path, root: Path, round_id: str, *, policy: Policy = POLICY, now: float
) -> tuple[pd.DataFrame, str | None]:
    """:func:`round_status` over private copies of the round's clocks, and why the clocks could
    not be read (``None`` when they could). ``BudgetClock.load`` opens -- and creates -- a lock
    beside the clock it loads and takes it exclusively, so a status never loads the runner's own
    clocks: they are copied into a temporary directory (removed afterwards) and loaded there.
    Clocks that cannot be read are reported, and the rows come from the journal alone."""

    with tempfile.TemporaryDirectory(prefix="top40v9-status-") as scratch:
        copy = Path(scratch) / "copy"
        copy_clocks(Path(root) / "clocks", copy / "clocks")
        try:
            return round_status(journal_path, copy, round_id, policy=policy, now=now), None
        except budget_clock.ClockError as error:
            problem = f"the clocks cannot be read: {error}"
            frame = round_status(
                journal_path, Path(scratch) / "none", round_id, policy=policy, now=now
            )
            return frame, problem


class LaneFileError(RuntimeError):
    """A lane file the organizer reads is a link, not a regular file, or too large."""


def read_lane_file(lane: Path, *parts: str, limit: int = MAX_LANE_FILE_BYTES) -> bytes | None:
    """A file under a team's lane, ``None`` when absent. The lane is the team's, so whatever it
    holds is refused as an invalid team artifact -- :class:`LaneFileError`, never another
    exception -- unless it is a regular file of at most ``limit`` bytes: no component is followed
    through a link, a directory, FIFO or device at the leaf is refused by ``fstat`` before
    anything is read (a FIFO never blocks), and no descriptor is left open (N2)."""

    where = "/".join(parts)
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    opened: list[int] = []
    try:
        try:
            current = os.open(lane, directory)
            opened.append(current)
            for part in parts[:-1]:
                current = os.open(part, directory, dir_fd=current)
                opened.append(current)
            leaf = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=current,
            )
        except FileNotFoundError:
            return None
        except OSError as error:
            raise LaneFileError(f"{where} cannot be read: {error.strerror}") from None
    finally:
        for fd in opened:
            os.close(fd)
    try:
        if not stat.S_ISREG(os.fstat(leaf).st_mode):
            raise LaneFileError(f"{where} is not a regular file")
        with os.fdopen(leaf, "rb") as handle:
            leaf = -1  # the handle owns it now
            data = handle.read(limit + 1)
    except OSError as error:
        raise LaneFileError(f"{where} cannot be read: {error.strerror or error}") from None
    finally:
        if leaf >= 0:
            os.close(leaf)
    if len(data) > limit:
        raise LaneFileError(f"{where} is larger than {limit} bytes")
    return data


def _lane_digest(lane: Path, *parts: str) -> str | None:
    """What a lane file holds, as one digest: its bytes', or -- for a link, a FIFO, an oversized
    file -- the refusal's, so an unreadable file is seen once and never read through. ``None``
    when absent."""

    try:
        data = read_lane_file(lane, *parts)
    except LaneFileError as error:
        return _sha256(f"unreadable: {error}".encode())
    return None if data is None else _sha256(data)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _json_depth(text: str, limit: int) -> None:
    """Refuse (``ValueError``) JSON nested deeper than ``limit`` arrays and objects, before any
    parser recurses into it; brackets inside strings do not count."""

    depth, in_string, escaped = 0, False, False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                raise ValueError(f"the JSON is nested deeper than {limit} levels")
        elif char in "]}":
            depth -= 1


def _strict_json(data: bytes) -> object:
    """Strict JSON from bytes a team may have written: a duplicate key, a non-finite constant,
    nesting past :data:`MAX_JSON_DEPTH`, invalid UTF-8 and any other way the parser could fail
    (``RecursionError`` included) are one ``ValueError`` -- never another exception (I1)."""

    def pairs(items: list[tuple[str, object]]) -> dict:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a key appears twice")
        return dict(items)

    def constant(name: str) -> object:
        raise ValueError(f"{name} is not JSON")

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"the JSON is not UTF-8: {error}") from None
    _json_depth(text, MAX_JSON_DEPTH)
    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except ValueError:
        raise
    except Exception as error:  # a parse explosion (RecursionError, MemoryError): refused
        raise ValueError(f"the JSON does not parse: {type(error).__name__}") from None


# --------------------------------------------------------------------------------------------------
# the priority salt (Task 29b)


def priority_salt_path(journal_path: Path, round_id: str, salt_dir: Path | None = None) -> Path:
    """Where the priority salt of ``round_id`` on ``journal_path`` is kept: organizer-private, one
    file per round under a directory named for the journal's real path, so a rehearsal's ``r1`` is
    never the tournament's."""

    RoundConfig(round_id, "research", 1.0, 1, "00" * MIN_SALT_BYTES)  # validates the id
    if salt_dir is not None:
        if _is_real_journal(journal_path):
            raise RoundRefused(
                "the tournament's priority salts live in the fixed private store; no salt "
                "directory is given with the tournament journal"
            )
        stage_root = os.path.realpath(jail.STAGE_ROOT)
        if os.path.commonpath([os.path.realpath(salt_dir), stage_root]) == stage_root:
            raise RoundRefused(f"{salt_dir} is under the stage root, where teams can read it")
    key = hashlib.sha256(_journal_identity(journal_path).encode("utf-8")).hexdigest()[:16]
    return Path(PRIORITY_SALTS if salt_dir is None else salt_dir) / key / f"{round_id}.json"


def _read_private(path: Path, limit: int = 1 << 16) -> bytes | None:
    """An organizer-private file, ``None`` when absent. Refused unless it is a regular file of this
    user, mode 0600 or tighter, not reached through a link."""

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise RoundRefused(f"{path} cannot be read: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RoundRefused(f"{path} is not organizer-private (a regular file of ours, 0600)")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise RoundRefused(f"{path} is larger than {limit} bytes")
    return data


def _create_private(path: Path, data: bytes) -> bool:
    """Write ``path`` once, atomically and durably, mode 0600; ``False`` (and nothing changed) when
    it exists already."""

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)  # never replaces a salt already stored
        except FileExistsError:
            return False
        jail._fsync_dir(path.parent)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _stored_salt(raw: bytes, path: Path, round_id: str) -> str:
    try:
        body = _strict_json(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise RoundRefused(f"{path} is not JSON: {error}") from None
    salt = body.get("priority_salt") if isinstance(body, dict) else None
    try:
        good = (
            isinstance(body, dict)
            and body.get("schema") == PRIORITY_SALT_SCHEMA
            and body.get("round_id") == round_id
            and isinstance(salt, str)
            and len(salt) >= 2 * registry.MIN_SALT_BYTES
            and body.get("commitment") == registry.priority_commitment(salt)
        )
    except registry.RegistryError:
        good = False
    if not good:
        raise RoundRefused(f"{path} does not hold round {round_id}'s priority salt")
    return str(salt)


def ensure_priority_salt(
    journal_path: Path, round_id: str, *, salt_dir: Path | None = None, now: float | None = None
) -> str:
    """The priority salt of a round being opened: minted once (``PRIORITY_SALT_BYTES`` from
    ``secrets``, never the published ``salt_hex``) and stored before anything journals its
    commitment. Every later call -- a restart, an open that died before ``round_opened`` -- reads
    the stored salt: it is never minted again."""

    path = priority_salt_path(journal_path, round_id, salt_dir)
    raw = _read_private(path)
    if raw is None:
        salt = secrets.token_hex(PRIORITY_SALT_BYTES)
        body = {
            "schema": PRIORITY_SALT_SCHEMA,
            "round_id": round_id,
            "journal": _journal_identity(journal_path),
            "priority_salt": salt,
            "commitment": registry.priority_commitment(salt),
            "created_utc": budget_clock.format_utc(time.time() if now is None else now),
        }
        _create_private(path, json.dumps(body, sort_keys=True).encode("utf-8"))
        raw = _read_private(path)  # whichever write won
        if raw is None:
            raise RoundRefused(f"{path} vanished as it was written")
    return _stored_salt(raw, path, round_id)


def priority_salt(
    journal_path: Path, round_id: str, commitment: str, *, salt_dir: Path | None = None
) -> str:
    """The stored priority salt of a round already opened, checked against the commitment its
    ``round_opened`` journaled. A missing or different salt is refused: the commitment binds the
    salt, so it is never minted again."""

    path = priority_salt_path(journal_path, round_id, salt_dir)
    raw = _read_private(path)
    if raw is None:
        raise RoundRefused(
            f"round {round_id}'s priority salt is missing ({path}); it is never minted again: "
            "restore it from the organizer's backup"
        )
    salt = _stored_salt(raw, path, round_id)
    if registry.priority_commitment(salt) != commitment:
        raise RoundRefused(
            f"the stored priority salt of round {round_id} does not match the commitment its "
            "round_opened journaled"
        )
    return salt


def round_commitment(opened: Mapping[str, Any]) -> str:
    """The priority commitment ``round_opened`` journaled (``registry.ROUND_OPENED_COMMITMENT``)."""

    try:
        return registry.commitment_from_round_opened(opened)
    except registry.RegistryError as error:
        raise RoundRefused(f"round {opened.get('round_id')}: {error}") from None


# --------------------------------------------------------------------------------------------------
# team feedback (Task 29b)


def write_lane_feedback(lane: Path, name: str, data: bytes) -> None:
    """Atomically write ``feedback/<name>`` in a team's lane, or raise :class:`LaneFileError`. The
    lane and ``feedback/`` are opened ``O_NOFOLLOW`` (a link there is refused, never followed);
    the new file is created ``O_EXCL|O_NOFOLLOW`` beside the old one, fsynced and renamed over it,
    so a link in its place is replaced, never written through."""

    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        lane_fd = os.open(lane, directory)
    except OSError as error:
        raise LaneFileError(f"the lane cannot be opened: {error.strerror}") from None
    try:
        try:
            fd = os.open(kit.FEEDBACK, directory, dir_fd=lane_fd)
        except FileNotFoundError:
            os.mkdir(kit.FEEDBACK, 0o755, dir_fd=lane_fd)
            fd = os.open(kit.FEEDBACK, directory, dir_fd=lane_fd)
    except OSError as error:
        raise LaneFileError(f"{kit.FEEDBACK}/ cannot be opened: {error.strerror}") from None
    finally:
        os.close(lane_fd)
    temporary = f".{name}.{secrets.token_hex(6)}.part"
    try:
        out = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=fd,
        )
        try:
            os.fchmod(out, 0o644)
            view = memoryview(data)
            while view:
                view = view[os.write(out, view) :]
            os.fsync(out)
        finally:
            os.close(out)
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    except OSError as error:
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=fd)
        raise LaneFileError(
            f"{kit.FEEDBACK}/{name} cannot be written: {error.strerror or error}"
        ) from None
    finally:
        os.close(fd)


def assert_blind(
    text: str, stages: Mapping[str, workspace.TeamStage], policy: Policy = POLICY
) -> None:
    """Refuse (``ValueError``) team-facing text that names a team -- any ``team-NN`` or
    ``canary-NN``, any team of the policy or the stage map -- or holds a stage token."""

    runtime._assert_names_no_team(text, policy)  # the prompts' own guard
    lowered = text.lower()
    for name, stage in stages.items():
        if name.lower() in lowered:
            raise ValueError("team-facing feedback must not name a team")
        if stage.token in lowered:
            raise ValueError("team-facing feedback must not hold a stage token")


THESIS_STATUSES = (
    "registered",  # registered; the collision review follows the phase
    "refused",  # the receipt failed thesis.check (the errors say why)
    "late",  # harvested after the runner acted on the deadline: not registered
    "seated",  # in force
    "displaced",  # not seated: a directive and a credited re-thesis follow
    "fallback",  # the new thesis was not seated; the standing one stays in force (with a directive)
    "unresolved_collision",  # loops spent: it proceeds with its flagged thesis (R-STUCK-THESIS)
    "unregistered",  # no thesis registered in this phase
)


def thesis_status(
    round_id: str,
    status: str,
    *,
    now: float,
    body: Mapping[str, object] | None = None,
    loop: int = 0,
    directive: str | None = None,
    errors: Sequence[str] = (),
    detail: str = "",
    policy: Policy = POLICY,
) -> dict[str, Any]:
    """What ``lane/feedback/THESIS-STATUS.json`` holds (``t9 thesis status`` prints it): the status,
    the thesis's digest and family, the re-thesis loop, and -- for a displaced team -- the directive
    as ``registry.directive_prompt_block`` lets it through. Never another team, a signal of another
    thesis or a stage token (``assert_blind`` checks the text before it is written)."""

    if status not in THESIS_STATUSES:
        raise RoundError(f"a thesis status is one of {THESIS_STATUSES}, not {status!r}")
    text = None if directive is None else registry.directive_prompt_block(directive, policy=policy)
    return {
        "schema": THESIS_STATUS_SCHEMA,
        "round": round_id,
        "status": status,
        "thesis_sha256": None if body is None else registry.thesis_digest(body),
        "primary_family": None if body is None else body.get("primary_family"),
        "loop": loop,
        "max_rethesis_loops": policy.budget.max_rethesis_loops,
        "directive": text,
        "rethesis_minutes": None if text is None else policy.budget.rethesis_minutes,
        "errors": [_clip(error, 300) for error in errors][:20],
        "detail": detail,
        "updated_utc": budget_clock.format_utc(now),
    }


def publish_thesis_status(
    stage: workspace.TeamStage,
    status: Mapping[str, Any],
    stages: Mapping[str, workspace.TeamStage],
    policy: Policy = POLICY,
) -> None:
    """Write a team's ``THESIS-STATUS.json``: blind-checked, then atomically into its lane."""

    data = json.dumps(status, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    assert_blind(data.decode("utf-8"), stages, policy)
    write_lane_feedback(stage.lane, kit.THESIS_STATUS, data)


# --------------------------------------------------------------------------------------------------
# the activation gate


def team_kind(teams: Iterable[str], policy: Policy = POLICY) -> str:
    """``"real"`` when every team is one of ``policy.teams``, ``"rehearsal"`` when every one is
    ``canary-NN``; anything else (none, or a mix) is refused."""

    names = sorted(set(teams))
    if not names:
        raise RoundRefused("the stage map names no team")
    if all(name in policy.teams for name in names):
        return REAL
    if all(_CANARY.fullmatch(name) for name in names):
        return REHEARSAL
    raise RoundRefused(f"the stage map mixes real and rehearsal teams, or names others: {names}")


FINALS_BEGUN = ("field_frozen", journal.SEALED_OBSERVED)  # freeze.FIELD_FROZEN; the first read


def refuse_after_the_freeze(events: Iterable[str]) -> None:
    """Spec R3 (Task 38, adversarial review Finding 5): rounds are added only before any holdout
    read, and the field, once frozen, never changes -- so no round opens or runs once the journal
    records ``field_frozen`` or ``sealed_observed`` (:class:`RoundRefused`, exit 3), and an
    ``extend_rounds`` is legal only before the freeze. ``events``: the journal's event types."""

    recorded = set(events)
    late = [event for event in FINALS_BEGUN if event in recorded]
    if late:
        raise RoundRefused(
            f"the journal records {', '.join(late)}: no round opens or runs after the field "
            "freeze (spec R3: rounds are added only before any holdout read; an extend_rounds is "
            "legal only before the freeze)"
        )


def activation_mode(
    journal_path: Path, teams: Iterable[str], *, required: bool = True, policy: Policy = POLICY
) -> str:
    """Who may run: ``"activated"`` (real teams, the real journal, ``activated_a1`` recorded and
    still holding: ``activation_check.check_active``, R-ACTIVE-CHECK; given the stages themselves,
    once A1 has amendments every stage must hold the chain's kit and IS mount:
    :func:`refuse_unreplaced_stages`, R-AMEND-FORCES-REPLACE),
    ``"rehearsal"`` (canary teams, another journal, ``rehearsal_started`` recorded) or
    ``"waived"`` (canary teams on another journal, ``required=False``). Everything else raises
    :class:`RoundRefused` -- before any runtime exists. Whoever runs, never after the field
    freeze (:func:`refuse_after_the_freeze`, spec R3)."""

    kind = team_kind(teams, policy)
    real_journal = _is_real_journal(journal_path)
    try:
        records = journal.read(journal_path)
    except journal.JournalError as error:
        raise RoundRefused(f"the journal cannot be read: {error}") from None
    events = {record.event_type for record in records}
    refuse_after_the_freeze(events)
    if kind == REAL:
        if not real_journal:
            raise RoundRefused(
                "real teams run only on the tournament journal (probes.JOURNAL), never on "
                f"{journal_path}"
            )
        if "activated_a1" not in events:
            raise RoundRefused(
                "the journal does not record activated_a1: before the user's green light no real "
                "team session launches"
            )
        # R-ACTIVE-CHECK (Task 32): the A1 the journal names must still hold -- its signed record,
        # its files, its fingerprints, its pinned CLI -- not merely be journaled. Imported here:
        # ``activation_check`` (A1 code, never the finals' ``activation``) imports ``evaluate``,
        # which imports this module.
        from crypto_trade.tournament.v9 import activation_check

        try:
            held = activation_check.check_active(
                journal_path, None, ("A1",), records=records, policy=policy
            )
        except activation_check.ActivationError as error:
            raise RoundRefused(f"activation A1 does not hold: {error}") from None
        if isinstance(teams, Mapping):  # the stages themselves (R-AMEND-FORCES-REPLACE)
            refuse_unreplaced_stages(teams, held["A1"])
        return ACTIVATED
    if real_journal:
        raise RoundRefused(
            "a rehearsal never runs on the tournament journal: give it its own journal"
        )
    if "rehearsal_started" in events:
        return REHEARSAL_FLAG
    if not required:
        return WAIVED
    raise RoundRefused(f"the rehearsal journal {journal_path} does not record rehearsal_started")


def amended_stage_problems(
    stages: Mapping[str, workspace.TeamStage], effective: Mapping[str, Any]
) -> list[str]:
    """Ruling R-AMEND-FORCES-REPLACE: once A1 has amendments, every stage must hold what the chain
    binds now -- else how each one does not (empty: they all do, or there is no amendment). For
    each stage:

    - its IS mount is the chain's (``mount_id``: a data amendment rebinds it);
    - its kit's code is the chain's kit closure: the stage kit's own ``lib`` fingerprinted as
      ``kit_closure_sha256`` is (``evaluate.closure_fingerprint`` over the kit's sources -- what
      materialising the amended commit would ship);
    - its kit's documents are the chain's: each ``docs/<name>`` hashes as the generated document
      the chain binds (a data amendment re-renders DATA.md);
    - its kit's whole content is the chain's (fix round 3, N3): the kit re-hashed
      (``kit_build.verify_kit``) and its content digest -- every file it ships, the ``bin/t9``
      shim and the ``t9eda`` init included, minus the commit stamp
      (``workspace.kit_content_sha256``) -- is the ``kit_content_sha256`` the latest amendment
      bound, so a fix shipped only by ``kit_build`` forces a replace too.

    The chain binds no materialised kit's ``kit_sha256`` -- it names the commit a kit was built
    at -- so the kit is checked by what it ships, never by that stamp."""

    if not effective.get("amendments"):
        return []
    from crypto_trade.tournament.v9 import activation_check, evaluate  # they import this module

    bindings = dict(effective.get("bindings") or {})
    files = dict(effective.get("files") or {})
    problems: list[str] = []
    for team, stage in sorted(stages.items()):
        if stage.mount_id != bindings.get("mount_id"):
            problems.append(
                f"{team}: its IS mount {stage.mount_id[:12]} is not the chain's "
                f"{str(bindings.get('mount_id'))[:12]}"
            )
        try:
            closure = evaluate.closure_fingerprint(kit_build.ROOTS, stage.kit / "lib")
        except (kit_build.KitBuildError, OSError, SyntaxError) as error:
            closure = f"unreadable ({error})"
        if closure != bindings.get("kit_closure_sha256"):
            problems.append(f"{team}: its kit's code is not the chain's kit closure")
        for name in kit_build.DOC_NAMES:
            bound = files.get((activation_check.DOCS_RELATIVE / name).as_posix())
            path = stage.kit / "docs" / name
            found = _sha256(path.read_bytes()) if path.is_file() else None
            if bound is not None and found != bound:
                problems.append(f"{team}: its kit's {name} is not the chain's")
        content = bindings.get("kit_content_sha256")
        if content is not None:
            try:
                kit_build.verify_kit(stage.kit)
                held = workspace.kit_content_sha256(
                    json.loads((stage.kit / kit_build.MANIFEST).read_text(encoding="utf-8"))
                )
            except (kit_build.KitBuildError, OSError, ValueError) as error:
                held = f"unreadable ({error})"
            if held != content:
                problems.append(f"{team}: its kit's content is not the chain's")
    return problems


def a1_chain_head(records: Sequence[journal.Record]) -> str | None:
    """The record hash of A1's latest amendment (``amendment`` of kind ``a1_rebind``), or
    ``None`` while A1 has none: what a running runner compares at each segment launch (fix round
    3, N5)."""

    from crypto_trade.tournament.v9 import activation_check  # it imports this module

    head = None
    for record in records:
        if activation_check.is_amendment(record):
            head = record.record_sha256
    return head


def refuse_unreplaced_stages(
    stages: Mapping[str, workspace.TeamStage], effective: Mapping[str, Any]
) -> None:
    """:class:`RoundRefused` when :func:`amended_stage_problems` names anything, with the remedy:
    ``top40v9_workspace.py replace`` (under the amendment) brings every stage to the chain."""

    problems = amended_stage_problems(stages, effective)
    if problems:
        shown = "; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" * (len(problems) > 6))
        raise RoundRefused(
            "A1 was amended and the stages do not hold what the chain binds now "
            f"(R-AMEND-FORCES-REPLACE): {shown}. Replace them first: top40v9_workspace.py replace "
            "--kit <the kit materialised from the amended commit> --mount <the chain's IS mount> "
            "--reason-file <why>"
        )


# --------------------------------------------------------------------------------------------------
# the journal's view of a round


@dataclasses.dataclass(frozen=True)
class TeamView:
    """One team's round as the journal tells it (no clock): what a restart rebuilds from."""

    team: str
    state: TeamState
    segments: int = 0
    role: str = "researcher"
    role_sessions: dict[str, str] = dataclasses.field(default_factory=dict)
    seen_handoff: str | None = None
    session_id: str | None = None  # the established session: its init gate passed
    idle_resumes: int = 0
    faults: int = 0
    config_faults: int = 0
    parked: bool = False
    retry_at: float | None = None  # a faulted team's backoff: its next attempt, not before
    bug_episode: str | None = None  # the organizer_bug ref of a run of launcher faults
    repairs: int = 0  # fresh_session repairs the runner has applied
    repairs_granted: int = 0  # fresh_session and unpark repairs journaled
    tampers: int = 0  # HOME tamperings found this round (R-HOME-TAMPER)
    closed_reason: str | None = None
    open_segment: str | None = None  # launched and not ended
    open_session: str | None = None
    open_resume: bool = False
    seen_receipt: str | None = None  # the last receipt harvested (sha256 of its bytes)
    submissions: int = 0  # receipts that count: on time and confirmed by the witness
    last_candidate: str | None = None
    last_submitted_utc: str | None = None
    last_harvested_at: float | None = None
    pending: tuple[Mapping[str, Any], ...] = ()  # receipts whose verdict waits for the witness
    kit_sha256: str = ""  # what the team's last segment ran: its receipts are judged by it
    mount_id: str = ""
    done_baseline: str | None = None
    seen_thesis: str | None = None  # the last outbox/THESIS.json harvested (sha256 of its bytes)
    loop: int = 0  # the re-thesis loop the team is in (0: the thesis phase itself)


def round_records(records: Sequence[journal.Record], round_id: str) -> list[journal.Record]:
    return [record for record in records if record.payload.get("round_id") == round_id]


def round_opened(records: Sequence[journal.Record], round_id: str) -> Mapping[str, Any] | None:
    for record in round_records(records, round_id):
        if record.event_type == "round_opened":
            return record.payload
    return None


def round_is_closed(records: Sequence[journal.Record], round_id: str) -> bool:
    return any(r.event_type == "round_closed" for r in round_records(records, round_id))


def paused(records: Sequence[journal.Record], round_id: str) -> bool:
    """Whether the user's latest pause decision for ``round_id`` is a pause."""

    state = False
    for record in records:
        if record.event_type != journal.USER_DECISION:
            continue
        decision = record.payload.get("decision")
        if isinstance(decision, Mapping) and decision.get("round_id") == round_id:
            if decision.get("action") == PAUSE:
                state = True
            elif decision.get("action") == UNPAUSE:
                state = False
    return state


_PENDING_KEYS = (
    "receipt_sha256",
    "candidate_sha",
    "on_time",
    "harvested_at",
    "harvested_utc",
    "ledger_begin",
    "ledger_end",
    "expected",
)
_AFTER_KEYS = (
    "role",
    "role_sessions",
    "seen_handoff",
    "idle_resumes",
    "faults",
    "config_faults",
    "parked",
    "retry_at",
    "bug_episode",
    "repairs",
    "tampers",
    "closed_reason",
    "done_baseline",
    "seen_thesis",
    "loop",
)


def _parked_for(records: Sequence[journal.Record], round_id: str, team: str) -> str | None:
    """The fault that last parked ``team`` (its latest ``parked`` incident), or ``None``."""

    fault = None
    for record in round_records(records, round_id):
        payload = record.payload
        if (
            record.event_type == journal.INCIDENT
            and payload.get("kind") == "parked"
            and payload.get("team") == team
        ):
            fault = payload.get("fault")
    return fault


def _count(view: dict[str, Any], receipt: Mapping[str, Any]) -> None:
    """A receipt that counts: the latest harvested one is the team's submission."""

    view["submissions"] = view.get("submissions", 0) + 1
    at = receipt.get("harvested_at")
    last = view.get("last_harvested_at")
    if last is None or (at is not None and at >= last):
        view["last_candidate"] = receipt.get("candidate_sha")
        view["last_submitted_utc"] = receipt.get("harvested_utc")
        view["last_harvested_at"] = at


def round_views(records: Sequence[journal.Record], round_id: str) -> dict[str, TeamView]:
    """Every team's :class:`TeamView` for ``round_id``, from its ``round_opened`` on. The last
    ``after`` snapshot a team-scoped record carries is the team's state; launches, init-gate
    verdicts, receipts, re-judged verdicts and repairs fill in the rest."""

    opened = round_opened(records, round_id)
    if opened is None:
        return {}
    baselines = opened.get("baselines") or {}
    views: dict[str, dict[str, Any]] = {
        team: {
            "team": team,
            "state": TeamState.QUEUED,
            "done_baseline": (baselines.get(team) or {}).get("done"),
            "seen_receipt": (baselines.get(team) or {}).get("submission"),
            "seen_thesis": (baselines.get(team) or {}).get("thesis"),
            "pending": [],
            "repairs_granted": 0,
        }
        for team in opened.get("teams", ())
    }
    for record in round_records(records, round_id):
        payload = record.payload
        view = views.get(payload.get("team"))  # type: ignore[arg-type]
        if view is None:
            continue
        kind = record.event_type
        if kind == "segment_launched":
            view["segments"] = view.get("segments", 0) + 1
            view["open_segment"] = payload.get("segment_id")
            view["open_session"] = payload.get("session_id")
            view["open_resume"] = bool(payload.get("resume"))
            view["kit_sha256"] = payload.get("kit_sha256") or ""
            view["mount_id"] = payload.get("mount_id") or ""
        elif kind == "segment_probed" and payload.get("probe") == "init_gate":
            if payload.get("passed"):
                view["session_id"] = payload.get("session_id")
        elif kind == "segment_ended":
            view["open_segment"] = None
            view["open_session"] = None
            view["open_resume"] = False
        elif kind == "submission_received":
            rejudged = payload.get("rejudged_of")
            if rejudged:
                view["pending"] = [p for p in view["pending"] if p["receipt_sha256"] != rejudged]
                if payload.get("counts"):
                    _count(view, payload)
            else:
                view["seen_receipt"] = payload.get("receipt_sha256")
                if payload.get("counts") is None and payload.get("valid"):
                    view["pending"].append({key: payload.get(key) for key in _PENDING_KEYS})
                elif payload.get("counts"):
                    _count(view, payload)
        elif kind == "repair_granted" and payload.get("action") in TEAM_REPAIRS:
            view["repairs_granted"] += 1  # applied by the runner (after.repairs), or at rebuild
        after = payload.get("after")
        if isinstance(after, Mapping):
            view["state"] = TeamState(after["state"])
            for key in _AFTER_KEYS:
                if key in after:
                    view[key] = after[key]
            if "session_id" in after:
                view["session_id"] = after["session_id"]
    for view in views.values():
        if view.get("open_segment") and view["state"] is not TeamState.CLOSED:
            view["state"] = TeamState.RUNNING
        elif view["state"] is TeamState.PROBING:  # probed, then held: waiting again (M8)
            view["state"] = TeamState.RESUMING if view.get("session_id") else TeamState.QUEUED
        view["pending"] = tuple(view["pending"])
    return {team: TeamView(**fields) for team, fields in views.items()}


# --------------------------------------------------------------------------------------------------
# the witness


class CliWitness:
    """The ledger witness through its CLI, ``--once`` (``check_layout`` runs only in its
    ``main``). Returns the pass's exit code: bits 1 (organizer side), 4, 8 and 16 (teams)."""

    def __init__(
        self,
        stage_map: Path,
        out: Path,
        *,
        stage_root: Path | None = None,
        python: str = sys.executable,
        script: Path = WITNESS_SCRIPT,
        timeout: float = WITNESS_TIMEOUT_SECONDS,
    ):
        self.stage_map = Path(stage_map)
        self.out = Path(out)
        self.stage_root = stage_root
        self.python = python
        self.script = Path(script)
        self.timeout = timeout

    def __call__(self, *, reverify: bool = False) -> int:
        stage_root = Path(self.stage_root if self.stage_root is not None else jail.STAGE_ROOT)
        argv = [
            self.python,
            str(self.script),
            "--stage-map",
            str(self.stage_map),
            "--out",
            str(self.out),
            "--stage-root",
            str(stage_root),
            "--once",
        ]
        if reverify:
            argv.append("--reverify")
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv
                argv, capture_output=True, text=True, timeout=self.timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return 1
        return done.returncode


def witness_copy(witness_out: Path, team: str) -> Path:
    """The organizer's witness copy of a team's ledger (the witness CLI's layout)."""

    return Path(witness_out) / team / "ledger.jsonl"


def witness_status(witness_out: Path) -> tuple[Mapping[str, Any] | None, str | None]:
    """The witness's ``status.json`` and the sha256 of its bytes, or ``(None, None)``."""

    path = Path(witness_out) / "status.json"
    try:
        data = path.read_bytes()
        status = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        return None, None
    return (status if isinstance(status, dict) else None), _sha256(data)


def fully_witnessed(code: int, status: Mapping[str, Any] | None) -> set[str]:
    """The teams the pass took in full: none when it failed on the organizer's side (bit 1) or left
    no status; else every team it witnessed, less the broken ones and those in error."""

    if code & 1 or status is None:
        return set()
    teams = status.get("teams")
    if not isinstance(teams, Mapping):
        return set()
    broken = set(status.get("broken") or ())
    errors = set(status.get("errors") or ())
    return {team for team in teams if team not in broken and team not in errors}


def _ref(value: object) -> tuple[int, str] | None:
    """A receipt's ``{"sequence", "digest"}`` ledger reference, or ``None`` when malformed."""

    if not isinstance(value, Mapping):
        return None
    sequence, digest = value.get("sequence"), value.get("digest")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        return None
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        return None
    return sequence, digest


def witnessed_candidate(
    copy: Path,
    candidate_sha: str,
    *,
    begin: Mapping[str, Any] | None = None,
    end: Mapping[str, Any] | None = None,
    expected: Mapping[str, str] | None = None,
) -> tuple[bool | None, str]:
    """Whether the witness copy holds the evaluation a receipt names: the begin at ``begin``
    (sequence and digest) -- a full-IS run of ``candidate_sha`` under the ``expected`` kit, IS mount
    and policy -- closed by the ``ok`` end at ``end``. Without ``begin``/``end`` any such begin and
    end will do. ``True``/``False``, or ``None`` when the copy is missing or does not verify (the
    organizer's side: undecided, never the team's loss)."""

    copy = Path(copy)
    if not copy.is_file():
        return None, "no witness copy of the team's ledger yet"
    try:
        records = ledger.Ledger(copy).read()
    except ledger.LedgerError as error:
        return None, _clip(f"the witness copy does not verify: {error}")
    by_sequence = {record.sequence: record for record in records}
    begin_ref = _ref(begin) if begin is not None else None
    end_ref = _ref(end) if end is not None else None
    if (begin is not None and begin_ref is None) or (end is not None and end_ref is None):
        return False, "the receipt's ledger references are malformed"
    if begin_ref is not None:
        named = by_sequence.get(begin_ref[0])
        if named is None or named.kind != "begin" or named.digest != begin_ref[1]:
            return False, f"the witness copy holds no begin #{begin_ref[0]} with that digest"
        begins = [named]
    else:
        begins = [r for r in records if r.kind == "begin"]
    why = "no witnessed full-IS evaluation of this candidate ended ok"
    for record in begins:
        body = record.body
        if body.get("candidate_sha") != candidate_sha:
            why = f"begin #{record.sequence} evaluated another candidate"
            continue
        if body.get("window") != kit.FULL_WINDOW:
            why = f"begin #{record.sequence} covered {body.get('window')!r}, not the whole IS"
            continue
        mismatched = [
            what
            for what, field in (
                ("kit_sha256", "kit_sha"),
                ("mount_id", "mount_id"),
                ("policy_sha256", "policy_sha"),
            )
            if expected is not None and body.get(field) != expected.get(what)
        ]
        if mismatched:
            why = f"begin #{record.sequence} ran under another {', '.join(mismatched)}"
            continue
        if end_ref is not None:
            closing = by_sequence.get(end_ref[0])
            if closing is None or closing.kind != "end" or closing.digest != end_ref[1]:
                why = f"the witness copy holds no end #{end_ref[0]} with that digest"
                continue
            ends = [closing]
        else:
            ends = [r for r in records if r.kind == "end"]
        for closing in ends:
            names = (closing.body.get("begin_sequence"), closing.body.get("begin_digest"))
            if names != (record.sequence, record.digest):
                continue
            if closing.body.get("status") == "ok":
                return True, f"witnessed full-IS evaluation #{record.sequence} ended ok"
            why = f"evaluation #{record.sequence} ended {closing.body.get('status')!r}"
    return False, why


# --------------------------------------------------------------------------------------------------
# the stages


def stage_identity(stages: Mapping[str, workspace.TeamStage]) -> tuple[str, str]:
    """The one kit sha and the one IS mount id every stage holds -- by its ``stage.json``, by its
    kit's own ``MANIFEST.json`` and by its mount's directory. Anything else raises."""

    kits: dict[str, set[str]] = collections.defaultdict(set)
    mounts: dict[str, set[str]] = collections.defaultdict(set)
    problems: list[str] = []
    for team, stage in sorted(stages.items()):
        try:
            manifest = json.loads(stage.manifest.read_text(encoding="utf-8"))
            held = json.loads((stage.kit / kit_build.MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            problems.append(f"{team}: {error}")
            continue
        recorded = manifest.get("kit", {}).get("kit_sha256")
        if held.get("kit_sha256") != recorded:
            problems.append(f"{team}: its kit is not the one stage.json records")
        if not stage.data_bind.is_dir():
            problems.append(f"{team}: its IS mount {stage.mount_id[:12]} is not in place")
        kits[str(recorded)].add(team)
        mounts[stage.mount_id].add(team)
    if problems:
        raise RoundRefused("the stages are not what provisioning left: " + "; ".join(problems))
    if len(kits) != 1 or len(mounts) != 1:
        raise RoundRefused(
            f"the stages hold {len(kits)} kits and {len(mounts)} IS mounts; every team of a "
            "round runs one kit on one mount"
        )
    return next(iter(kits)), next(iter(mounts))


def _entry_kind(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISFIFO(mode):
        return "fifo"
    return "other"


def restore_home(stage_root: Path, *, binds: Sequence[jail.Bind] = ()) -> list[dict[str, Any]]:
    """Put a tampered private HOME's protected paths back as the jail needs them (R-HOME-TAMPER):
    every entry ``jail.assert_home_untampered`` refuses -- a link, or the wrong kind of file, on
    the cfg mount point, on a bind's mount point, at ``.codex`` or on a protected name inside it
    -- is recorded as evidence (its kind; a link's target; a file's size and sha256) and removed.
    Nothing else of the HOME, the team's own, is touched. Returns the evidence."""

    home = Path(stage_root) / "home"
    evidence: list[dict[str, Any]] = []

    def remove(path: Path) -> None:
        entry: dict[str, Any] = {"path": str(path.relative_to(home))}
        try:
            info = path.lstat()
            entry["kind"] = _entry_kind(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                entry["target"] = _clip(os.readlink(path), 500)
            elif stat.S_ISREG(info.st_mode):
                with path.open("rb") as handle:
                    entry["sha256"] = _sha256(handle.read(MAX_EVIDENCE_BYTES))
                entry["size"] = info.st_size
            if stat.S_ISDIR(info.st_mode):
                for directory, _, _ in os.walk(path):
                    os.chmod(directory, stat.S_IRWXU)
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as error:
            entry["error"] = _clip(error, 300)
        evidence.append(entry)

    def wrong(path: Path, *, directory: bool) -> bool:
        if not os.path.lexists(path):
            return False
        return path.is_symlink() or path.is_dir() != directory

    cfg_mount = home / PurePosixPath(jail.JAIL_CFG).relative_to(jail.JAIL_HOME)
    if wrong(cfg_mount, directory=True):
        remove(cfg_mount)
    for bind in binds:
        target = bind.target
        if target == jail.JAIL_HOME or not target.startswith(jail.JAIL_HOME + "/"):
            continue
        path = home
        for part in PurePosixPath(target).relative_to(jail.JAIL_HOME).parts:
            path = path / part
            if path.is_symlink():
                remove(path)
                break
    codex_home = home / ".codex"
    if wrong(codex_home, directory=True):
        remove(codex_home)
    if codex_home.is_dir() and not codex_home.is_symlink():
        for name in jail.PROTECTED_CODEX_FILES:
            if wrong(codex_home / name, directory=False):
                remove(codex_home / name)
        for name in jail.PROTECTED_CODEX_DIRS:
            if wrong(codex_home / name, directory=True):
                remove(codex_home / name)
    return evidence


def stage_kit(stage: workspace.TeamStage) -> str:
    """The kit sha ``stage.json`` records for ``stage``."""

    manifest = json.loads(stage.manifest.read_text(encoding="utf-8"))
    return str(manifest.get("kit", {}).get("kit_sha256"))


_stage_kit = stage_kit  # the name the runner's own code uses


def maps_in_use(stage_map: Path, extra: Sequence[Path] = ()) -> list[Path]:
    """Every stage map in use: the round's, the given ones, and the real and rehearsal maps that
    exist -- what ``find_orphans`` must see, or it reports another map's stages."""

    seen: dict[str, Path] = {}
    for path in (stage_map, *extra, STAGE_MAP, REHEARSAL_STAGE_MAP):
        path = Path(path)
        if path.exists():
            seen.setdefault(os.path.abspath(path), path)
    return list(seen.values())


# --------------------------------------------------------------------------------------------------
# the runner


@dataclasses.dataclass
class _Team:
    """A team's mutable round state inside a running runner. Its slot thread changes it; the main
    thread touches only its submissions, under the runner's lock."""

    name: str
    stage: workspace.TeamStage
    clock: budget_clock.BudgetClock
    state: TeamState
    segments: int = 0
    role: str = "researcher"
    role_sessions: dict[str, str] = dataclasses.field(default_factory=dict)
    seen_handoff: str | None = None
    session_id: str | None = None
    idle_resumes: int = 0
    faults: int = 0  # consecutive faults since the last normal end: the backoff step
    config_faults: int = 0  # configuration faults since the last valid init or repair
    parked: bool = False
    retry_at: float | None = None
    bug_episode: str | None = None
    repairs: int = 0
    tampers: int = 0
    closed_reason: str | None = None
    done_baseline: str | None = None
    seen_receipt: str | None = None
    submissions: int = 0
    last_candidate: str | None = None
    last_submitted_utc: str | None = None
    last_harvested_at: float | None = None
    pending: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    kit_sha256: str = ""
    mount_id: str = ""
    seen_thesis: str | None = None
    loop: int = 0
    live_segment: str | None = None  # opened and not yet ended (named in a runner_halt)
    last_event: float | None = None
    # The open segment's SuspendMeter (R-HOST-SUSPEND), and its reading at the last event.
    suspend: budget_clock.SuspendMeter | None = None
    last_event_suspend: float = 0.0

    def after(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "idle_resumes": self.idle_resumes,
            "faults": self.faults,
            "config_faults": self.config_faults,
            "parked": self.parked,
            "retry_at": self.retry_at,
            "bug_episode": self.bug_episode,
            "repairs": self.repairs,
            "tampers": self.tampers,
            "closed_reason": self.closed_reason,
            "session_id": self.session_id,
            "role": self.role,
            "role_sessions": dict(self.role_sessions),
            "seen_handoff": self.seen_handoff,
            "done_baseline": self.done_baseline,
            "seen_thesis": self.seen_thesis,
            "loop": self.loop,
        }


@dataclasses.dataclass
class _Slot:
    index: int
    team: str
    finished: bool = False
    outcome: str = ""
    thread: threading.Thread | None = None


@dataclasses.dataclass
class _Run:
    """What the runner saw of one session."""

    init_seen: bool = False
    gate_failures: tuple[str, ...] = ()
    deadline: float | None = None  # the frozen deadline, once the runner observed it
    signals: list[tuple[str, float]] = dataclasses.field(default_factory=list)
    terminated: bool = False
    last_event: float = 0.0
    last_event_suspend: float = 0.0  # the host's sleep so far, read with last_event
    deadline_suspend: float = 0.0  # the host's sleep so far, read at the deadline step
    stalled_at_exit: bool = False
    oom_before: int | None = None
    unit: str | None = None  # the jail's scope unit, for host evidence
    scope_events: Mapping[str, int] | None = None  # its memory.events, last read while it existed
    scope_read_at: float | None = None  # when that read was taken (a beat's, or after the exit)
    kill_failed: bool = False  # it outlived every kill (Task 29b): reported, the team held


class _Halt(Exception):  # noqa: N818 - control flow, never surfaces
    """A slot leaves at once, journaling nothing, as if the process had died."""


class _SlotHalted(Exception):  # noqa: N818 - control flow, never surfaces
    """A slot thread hit an organizer bug; the main loop stops every slot."""


class RoundRunner:
    """Run one round for every team of a stage map. See the module docstring.

    ``runtime_factory(timebase)`` builds the session runtime (``runtime.JailRuntime`` in
    production, ``runtime.ScriptedRuntime`` in tests), once the gate has passed. ``clock_factory``
    builds the :class:`Timebase` all wall time comes from. ``probe`` runs the OS probe for a
    ``JailSpec`` (default: ``probes.run_os_probe`` with the pinned CLI and the jail venv),
    ``witness`` one witness pass (default: :class:`CliWitness`), ``resources`` names a reason to
    hold launches, or ``None`` (default: ``MemAvailable`` against the policy), and
    ``host_evidence`` says who killed a session (default: :class:`SystemHostEvidence`).
    """

    def __init__(
        self,
        journal: Path,
        root: Path,
        config: RoundConfig,
        *,
        runtime_factory: Callable[[Timebase], Any],
        clock_factory: Callable[[], Timebase] = SystemTimebase,
        activation_required: bool = True,
        stage_map: Path = STAGE_MAP,
        other_stage_maps: Sequence[Path] = (),
        witness_out: Path = WITNESS_OUT,
        witness: Callable[..., int] | None = None,
        probe: Callable[[jail.JailSpec], probes.ProbeReport] | None = None,
        resources: Callable[[], str | None] | None = None,
        host_evidence: HostEvidence | None = None,
        policy: Policy = POLICY,
        salt_dir: Path | None = None,
    ):
        if not isinstance(config, RoundConfig):
            raise RoundError("config must be a RoundConfig")
        if config.concurrency > policy.budget.concurrency:
            raise RoundError(
                f"concurrency {config.concurrency} exceeds the policy's "
                f"{policy.budget.concurrency} (POLICY.budget.concurrency)"
            )
        if config.concurrency > len(policy.host.team_cpu_sets):
            raise RoundError(
                f"concurrency {config.concurrency} exceeds the {len(policy.host.team_cpu_sets)} "
                "team CPU sets of POLICY.host.team_cpu_sets"
            )
        self.journal = Path(journal)
        self.root = Path(root)
        self.config = config
        self.policy = policy
        self.activation_required = activation_required
        self.stage_map = Path(stage_map)
        self.other_stage_maps = tuple(Path(path) for path in other_stage_maps)
        self.witness_out = Path(witness_out)
        self.salt_dir = Path(salt_dir) if salt_dir is not None else None
        if self.salt_dir is not None:
            priority_salt_path(self.journal, config.round_id, self.salt_dir)  # refuses the real one
        self._runtime_factory = runtime_factory
        self._time = clock_factory()
        self._witness = witness or CliWitness(self.stage_map, self.witness_out)
        self._probe = probe or self._default_probe
        self._resources = resources or functools.partial(_ram_hold, policy)
        self._evidence: HostEvidence = host_evidence or SystemHostEvidence()
        self._lock = threading.RLock()  # submissions: a slot harvests, the main thread re-judges
        self._witness_code = 0
        self._witness_signature: tuple = (0, (), (), ())
        self._witness_wanted = threading.Event()
        self._halted = threading.Event()
        self._wakeup = threading.Event()  # a slot finished or wants the witness: look at once
        self._halt_error: BaseException | None = None
        self._live_lock = threading.Lock()
        self._live = 0
        self.peak_live = 0
        self._teams: dict[str, _Team] = {}
        self._slots: list[_Slot | None] = []
        self._runtime: Any = None
        self._hold_reported: str | None = None
        self._chain_head: str | None = None  # A1's chain head when the run began (N5)
        self._durability_reported: set[tuple[str, int]] = set()
        self._lane_reported: set[tuple[str, str, str]] = set()
        self._repairs_refused: set[str] = set()
        self._directives_refused: set[int] = set()
        self._stages: dict[str, workspace.TeamStage] = {}
        self._policy_sha = policy_sha256(policy)

    # --- public ----------------------------------------------------------------------------------

    def open(self) -> Mapping[str, Any]:
        """Open the round (idempotent): the gate, one kit and one mount across the stages, the
        orphan report, the salted order and each team's DONE/receipt baseline; ``round_opened``."""

        stages = workspace.load_stages(self.stage_map)
        mode = activation_mode(
            self.journal, stages, required=self.activation_required, policy=self.policy
        )
        with _runner_lock(self.journal, "opening a round"):
            return self._open(stages, mode)

    def run(self) -> dict[str, TeamState]:
        """Run the round until every team is CLOSED or parked, or the round is paused and no
        session is left. Returns every team's state. Raises :class:`RoundRefused` at a gate and
        :class:`RunnerHalted` after an organizer bug."""

        stages = workspace.load_stages(self.stage_map)
        # A1's chain head, read before the gate reads the journal: a link journaled after this
        # read -- one the gate may have checked, or missed -- moves it, and the run halts at its
        # first launch (N5; gaps fix round 4, R1)
        head = a1_chain_head(journal.read(self.journal))
        mode = activation_mode(
            self.journal, stages, required=self.activation_required, policy=self.policy
        )
        with _runner_lock(self.journal, "running the round"):
            finish_interrupted_replace(self.journal, stages)  # before anything else
            self._chain_head = head
            opened = self._open(stages, mode)
            stage_identity(stages)  # a replace step may have run since the round opened
            self._stages = dict(stages)
            self._teams = self._rebuild(stages, opened)
            self._runtime = self._runtime_factory(self._time)
            self._recover()  # first: what a dead runner left, its last receipts included
            self._replay_owed()
            self._witness_pass(reverify=True)  # once at boot: re-verify every copy in full
            return self._loop()

    def close(self) -> Mapping[str, Any]:
        return close_round(
            self.journal,
            self.config.round_id,
            now=self._time.time(),
            witness=self._witness,
            witness_out=self.witness_out,
        )

    def status(self) -> pd.DataFrame:
        return round_status(
            self.journal, self.root, self.config.round_id, policy=self.policy, now=self._time.time()
        )

    # --- opening ---------------------------------------------------------------------------------

    def _open(self, stages: Mapping[str, workspace.TeamStage], mode: str) -> Mapping[str, Any]:
        records = journal.read(self.journal)
        round_id = self.config.round_id
        if round_is_closed(records, round_id):
            raise RoundRefused(f"round {round_id} is closed")
        kit_sha, mount_id = stage_identity(stages)
        teams = sorted(stages)
        existing = round_opened(records, round_id)
        if existing is not None:
            mismatched = [
                key for key, value in self.config.as_dict().items() if existing.get(key) != value
            ]
            if mismatched or sorted(existing.get("teams", ())) != teams:
                raise RoundError(
                    f"round {round_id} was opened with another {mismatched or 'team set'}; a "
                    "round keeps the config it opened with"
                )
            # A restart reuses the stored salt, checked against the journaled commitment.
            priority_salt(
                self.journal, round_id, round_commitment(existing), salt_dir=self.salt_dir
            )
            return existing
        if mode == ACTIVATED:
            missing = sorted(set(self.policy.teams) - set(teams))
            if missing:
                raise RoundRefused(f"a real round runs every team; not provisioned: {missing}")
            if self.config.budget_seconds not in allowed_budgets(self.config.kind, self.policy):
                raise RoundRefused(
                    f"a real {self.config.kind} round has the policy's budget "
                    f"{allowed_budgets(self.config.kind, self.policy)}, not "
                    f"{self.config.budget_seconds}"
                )
        orphans = workspace.find_orphans(maps_in_use(self.stage_map, self.other_stage_maps))
        # Stored before round_opened journals its commitment; revealed only by collision_resolved.
        salt = ensure_priority_salt(
            self.journal, round_id, salt_dir=self.salt_dir, now=self._time.time()
        )
        payload = {
            **self.config.as_dict(),
            "mode": mode,
            "teams": teams,
            "order": salted_order(teams, self.config.salt_hex),
            "kit_sha256": kit_sha,
            "mount_id": mount_id,
            "policy_sha256": self._policy_sha,
            "orphans": [path.name for path in orphans],
            "baselines": {
                team: {
                    "done": _lane_digest(stage.lane, kit.OUTBOX, kit.DONE),
                    "submission": _lane_digest(stage.lane, kit.OUTBOX, kit.SUBMISSION),
                    "thesis": _lane_digest(stage.lane, kit.OUTBOX, kit.THESIS_RECEIPT),
                }
                for team, stage in sorted(stages.items())
            },
            registry.ROUND_OPENED_COMMITMENT: registry.priority_commitment(salt),
            "opened_utc": budget_clock.format_utc(self._time.time()),
        }
        journal.append(self.journal, "round_opened", payload)
        return payload

    def _rebuild(
        self, stages: Mapping[str, workspace.TeamStage], opened: Mapping[str, Any]
    ) -> dict[str, _Team]:
        records = journal.read(self.journal)
        views = round_views(records, self.config.round_id)
        for record in round_records(records, self.config.round_id):
            if record.event_type == journal.INCIDENT and record.payload.get("kind") == (
                "witness_findings"
            ):
                self._witness_signature = _witness_signature(record.payload)
        teams: dict[str, _Team] = {}
        for name in opened["order"]:
            view = views[name]
            account = functools.partial(
                budget_clock.BudgetClock,
                clock_path(self.root, name, view.loop),
                team=name,
                round_id=self.config.round_id,
                budget_seconds=self._clock_budget(view.loop),
                policy=self.policy,
            )
            try:
                clock = account()
            except budget_clock.DurabilityError as error:  # created, but not yet durable
                self._incident(name, "durability", str(error))
                clock = account()  # adopts the file just created
            teams[name] = _Team(
                name=name,
                stage=stages[name],
                clock=clock,
                state=view.state,
                segments=view.segments,
                role=view.role,
                role_sessions=dict(view.role_sessions),
                seen_handoff=view.seen_handoff,
                session_id=view.session_id,
                idle_resumes=view.idle_resumes,
                faults=view.faults,
                # A new run after a repair: a parked team is tried again, from a clean slate of
                # configuration faults (a transient fault keeps its backoff).
                config_faults=0 if view.parked else view.config_faults,
                parked=view.parked
                and _parked_for(records, self.config.round_id, name) in HELD_PARKS,
                retry_at=None if view.parked else view.retry_at,
                bug_episode=view.bug_episode,
                repairs=view.repairs,  # granted ones beyond it are applied before the next launch
                tampers=view.tampers,
                closed_reason=view.closed_reason,
                done_baseline=view.done_baseline,
                seen_thesis=view.seen_thesis,
                loop=view.loop,
                seen_receipt=view.seen_receipt,
                submissions=view.submissions,
                last_candidate=view.last_candidate,
                last_submitted_utc=view.last_submitted_utc,
                last_harvested_at=view.last_harvested_at,
                pending=[dict(entry) for entry in view.pending],
                kit_sha256=view.kit_sha256 or _stage_kit(stages[name]),
                mount_id=view.mount_id or stages[name].mount_id,
            )
        return teams

    def _clock_budget(self, loop: int) -> float:
        """A clock's budget: the round's (charged), or a re-thesis loop's ``rethesis_minutes`` on a
        clock of its own, so the loop is credited -- the round's charged budget never pays it."""

        if loop:
            return float(self.policy.budget.rethesis_minutes * 60)
        return float(self.config.budget_seconds)

    # --- recovery and replay ---------------------------------------------------------------------

    def _recover(self) -> None:
        """Close what a dead runner left open. For each team with a segment open: harvest its
        outbox first (the session died with the runner, so everything there predates the death),
        close the clock segment (``recover``), owe ``organizer_bug`` when the runner halted on its
        own bug, then decide the team. A launch journaled with no clock segment behind it is closed
        as ``never_started``."""

        records = journal.read(self.journal)
        views = round_views(records, self.config.round_id)
        halts = _halted_sessions(round_records(records, self.config.round_id))
        refused = {
            (r.payload.get("team"), r.payload.get("segment_id"))
            for r in round_records(records, self.config.round_id)
            if r.event_type == "segment_probed"
            and r.payload.get("probe") == "init_gate"
            and r.payload.get("passed") is False
        }
        now = self._time.time()
        for name, team in self._teams.items():
            view = views[name]
            current = team.clock.open_segment
            if current is None and view.open_segment is None:
                continue
            segment_id = current.segment_id if current is not None else view.open_segment
            segment: budget_clock.Segment | None = None
            if current is not None:
                segment = self._clock_op(  # type: ignore[assignment]
                    team, lambda team=team: team.clock.recover(now, boot_id=self._time.boot_id())
                )
                outcome = "recovered"
            else:
                closed = [s for s in team.clock.segments if s.segment_id == view.open_segment]
                segment = closed[0] if closed else None
                outcome = "recovered" if segment is not None else "never_started"
            on_time, beat = True, None
            if segment is not None:
                lost_gap = segment.credited_s - segment.stall_s - segment.suspend_s
                beat = segment.ended - lost_gap  # the last heartbeat
                on_time = beat < (segment.deadline or math.inf)  # the runner had not acted on it
            harvested = self._harvest(team, now, on_time=on_time, recovered=True)
            if harvested is not None:
                self._incident(
                    team,
                    "recovery_harvest",
                    f"segment {segment_id}: a receipt found when the segment was recovered",
                    harvested_at=now,
                    receipt_sha256=harvested,
                    on_time=on_time,
                    last_heartbeat=beat,
                )
                if on_time and segment is not None and segment.deadline is not None:
                    self._recovery_lag(team, str(segment_id), segment.deadline, harvested)
            owed = None
            fault: str | None = None
            halt = halts.get((name, segment_id))
            # N4: the runner died after closing a segment its init gate had refused, before
            # journaling what that owes: the refusal is in the journal, so the credit is too (the
            # whole segment, which leaves no halt loss to credit beside it).
            gate = current is None and segment is not None and (name, segment_id) in refused
            # A halt after the runner had acted on the deadline cost the team nothing: its round
            # was ending, and it owes nothing back.
            if (
                not gate
                and segment is not None
                and beat is not None
                and halt is not None
                and on_time
            ):
                last_event = halt.get("last_event")
                loss = max(0.0, beat - last_event) if isinstance(last_event, int | float) else 0.0
                # The host's sleep between that event and the heartbeat is in the segment's own
                # suspend credit: never credited twice (R-HOST-SUSPEND).
                seen = halt.get("last_event_suspend")
                if isinstance(seen, int | float) and not isinstance(seen, bool):
                    loss = max(0.0, loss - max(0.0, segment.suspend_s - seen))
                owed = _owed(
                    budget_clock.ORGANIZER_BUG,
                    min(loss, segment.charged_s),
                    f"{self.config.round_id}/{name}/{segment_id}/organizer_bug",
                    segment_id,
                )
                # In the clock before the team is decided: time owed back can keep its round open
                # (idempotent per ref, so the journaled grant below, or a replay, adds nothing).
                self._grant(team, owed, now)
            if gate and segment is not None:
                outcome = fault = "init_gate"
                owed = _owed(
                    budget_clock.INIT_GATE,
                    segment.charged_s,
                    f"{self.config.round_id}/{name}/{segment_id}/init_gate",
                    segment_id,
                )
                self._note_fault(team, fault, now)
            else:
                team.state = self._after_session(
                    team, now, resume=view.open_resume, activity="neutral"
                )
            team.live_segment = None
            self._log(
                "segment_ended",
                team,
                segment_id=segment_id,
                outcome=outcome,
                cause=segment.cause if segment is not None else "",
                segment=None if segment is None else segment.to_dict(),
                owed_credit=owed,
                fault=fault,
            )
            if owed is not None:
                self._credit(team, owed, self._time.time())
            if fault is not None:
                self._log(
                    "infrastructure_fault",
                    team,
                    kind=fault,
                    segment_id=segment_id,
                    detail="re-derived at recovery from the journaled init-gate refusal",
                    consecutive=team.faults,
                )
            if outcome == "recovered" and current is not None and segment is not None:
                kind = budget_clock.REBOOT if budget_clock.REBOOT in segment.cause else "restart"
                self._incident(team, kind, f"segment {segment_id} closed by recover")

    def _replay_owed(
        self, records: Sequence[journal.Record] | None = None, *, repairs_only: bool = False
    ) -> None:
        """Grant every credit a ``segment_ended``, ``infrastructure_fault`` or ``repair_granted``
        owes and no ``credit_granted`` records, and write a ``segment_ended``'s missing fault
        record: what a runner that died between journaling and acting left undone (I4), and an
        orchestrator's ``organizer_bug`` adjudication. ``BudgetClock.credit`` is idempotent per
        ref, so a replay never credits twice. While the round runs (``repairs_only``) only repairs
        are applied: a slot may be between its ``segment_ended`` and its fault record."""

        if records is None:
            records = journal.read(self.journal)
        records = round_records(records, self.config.round_id)
        granted = {
            r.payload.get("credit", {}).get("ref")
            for r in records
            if r.event_type == "credit_granted"
        } | self._repairs_refused
        faulted = {
            (r.payload.get("team"), r.payload.get("segment_id"))
            for r in records
            if r.event_type == "infrastructure_fault"
        }
        owing = (
            ("repair_granted",)
            if repairs_only
            else (
                "segment_ended",
                "infrastructure_fault",
                "repair_granted",
            )
        )
        for record in records:
            team = self._teams.get(record.payload.get("team"))  # type: ignore[arg-type]
            if team is None:
                continue
            owed = record.payload.get("owed_credit")
            if record.event_type in owing and owed and owed["ref"] not in granted:
                granted.add(owed["ref"])
                if record.event_type == "repair_granted":
                    self._repair_credit(team, owed)
                else:
                    self._credit(team, owed, self._time.time(), replayed=True)
            if repairs_only:
                continue
            fault = record.payload.get("fault")
            if record.event_type == "segment_ended" and fault:
                key = (team.name, record.payload.get("segment_id"))
                if key not in faulted:
                    self._log(
                        "infrastructure_fault",
                        team,
                        kind=fault,
                        segment_id=key[1],
                        detail="replayed after a restart",
                        replayed=True,
                    )
                    faulted.add(key)

    def _repair_credit(self, team: _Team, owed: Mapping[str, Any]) -> None:
        """An orchestrator's ``organizer_bug`` adjudication (``repair_granted``). One the clock
        refuses -- more than the segment charged, say -- is an incident, never a halt."""

        try:
            self._credit(team, owed, self._time.time())
        except budget_clock.ClockError as error:
            self._repairs_refused.add(owed["ref"])
            self._incident(team, "repair_refused", str(error), ref=owed["ref"])

    def _recovery_lag(self, team: _Team, segment_id: str, deadline: float, receipt: str) -> None:
        """N9: a receipt counted at recovery may still have been written past the deadline, when
        the runner was held up before it died. The session's stream log (organizer-side; its last
        write is the session's last sign of life) and the receipt's own ``submitted_utc`` (the
        team's claim, which can only count against it) say how late; past the grace it is a
        ``deadline_lag`` incident."""

        seen: list[tuple[str, float]] = []
        log = self.root / "streams" / team.name / f"{segment_id}.jsonl"
        with contextlib.suppress(OSError):
            seen.append(("stream_log", log.stat().st_mtime))
        with contextlib.suppress(LaneFileError, ValueError, TypeError, budget_clock.ClockError):
            data = read_lane_file(team.stage.lane, kit.OUTBOX, kit.SUBMISSION)
            body = _strict_json(data) if data is not None else None
            if isinstance(body, dict) and isinstance(body.get("submitted_utc"), str):
                seen.append(("submitted_utc", budget_clock.parse_utc(body["submitted_utc"])))
        if not seen:
            return
        source, at = max(seen, key=lambda item: item[1])
        late = at - deadline
        if late > self.policy.budget.grace_incident_seconds:
            self._incident(
                team,
                "deadline_lag",
                f"segment {segment_id}: at recovery, the {source} is {late:.1f} s past the "
                "deadline",
                segment_id=segment_id,
                deadline=deadline,
                late_by_s=late,
                receipt_sha256=receipt,
                source=source,
                recovered=True,
            )

    # --- the main loop ---------------------------------------------------------------------------

    def _loop(self) -> dict[str, TeamState]:
        self._slots = [None] * self.config.concurrency
        try:
            return self._schedule()
        except BaseException as error:  # a slot's bug, or the main thread's own (M11)
            self._halt(error.__cause__ if isinstance(error, _SlotHalted) else error)
            self._drain()  # every slot kills its own session and leaves
            bug = isinstance(self._halt_error, Exception)
            self._journal_halt(organizer_bug=bug)
            if not bug:  # an operator's interrupt: stopped, not a bug
                raise
            raise RunnerHalted(
                f"the round stopped on an organizer bug: {self._halt_error!r}"
            ) from self._halt_error

    def _schedule(self) -> dict[str, TeamState]:
        tick = float(self.policy.budget.harvest_interval_seconds)
        queue = collections.deque(
            name
            for name, team in self._teams.items()
            if team.state is not TeamState.CLOSED and not team.parked
        )
        slots = self._slots
        next_witness = self._time.time() + WITNESS_INTERVAL_SECONDS
        while True:
            for index, slot in enumerate(slots):
                if slot is not None and slot.finished:
                    if slot.thread is not None:
                        slot.thread.join()
                    if slot.outcome in ("held", "backoff"):
                        queue.appendleft(slot.team)  # first again once it may launch
                    slots[index] = None
            if self._halted.is_set():
                raise _SlotHalted from self._halt_error
            records = journal.read(self.journal)
            busy = {slot.team for slot in slots if slot is not None}
            self._unpark_repaired(records, queue, busy)
            self._replay_owed(records, repairs_only=True)
            hold = self._launch_hold(records)
            now = self._time.time()
            if hold is None:
                self._hold_reported = None
                for index in range(len(slots)):
                    if slots[index] is None:
                        name = self._next_eligible(queue, now)
                        if name is not None:
                            slots[index] = self._spawn(index, name)
            elif hold != self._hold_reported and hold != "paused":
                self._hold_reported = hold
                if hold == AMENDED:
                    now_head = a1_chain_head(records)
                    self._incident(
                        None,
                        AMENDED,
                        "A1 was amended under the running runner: an organizer pause -- it "
                        "launches nothing more and returns once its sessions are out; stop it "
                        "(top40v9_service.sh stop), replace the stages with the chain's kit and "
                        "mount (top40v9_workspace.py replace), then start it again",
                        chain_head_then=self._chain_head,
                        chain_head_now=now_head,
                    )
                else:
                    self._incident(None, "launch_held", hold)
            if now >= next_witness or self._witness_wanted.is_set():
                self._witness_pass()
                next_witness = self._time.time() + WITNESS_INTERVAL_SECONDS
            if all(slot is None for slot in slots) and (not queue or hold in ("paused", AMENDED)):
                if any(team.pending for team in self._teams.values()):
                    self._witness_pass()  # one more look before the run returns
                return {name: team.state for name, team in self._teams.items()}
            now = self._time.time()
            waits = [tick, next_witness - now]
            if hold is None and any(slot is None for slot in slots):
                later = [self._teams[n].retry_at for n in queue if self._teams[n].retry_at]
                waits += [at - now for at in later if at is not None and at > now]
            self._pause_main(max(0.0, min(waits)))

    def _next_eligible(self, queue: collections.deque, now: float) -> str | None:
        """The first queued team whose backoff is over (its place is kept otherwise)."""

        for name in list(queue):
            retry_at = self._teams[name].retry_at
            if retry_at is None or retry_at <= now:
                queue.remove(name)
                return name
        return None

    def _pause_main(self, seconds: float) -> None:
        """Wait up to ``seconds``, or until a slot finishes or asks for the witness. Finished slots
        are looked at after the event is cleared, so nothing that happens in between is missed."""

        self._time.wait(self._wakeup, seconds)
        self._wakeup.clear()

    def _drain(self) -> None:
        """After a halt: wait for every slot thread to leave (each kills its own session)."""

        while any(slot is not None and not slot.finished for slot in self._slots):
            self._pause_main(float(self.policy.budget.harvest_interval_seconds))

    def _journal_halt(self, *, organizer_bug: bool) -> None:
        """Record which sessions the halt killed, and when each last showed progress, so the
        restarted runner credits them ``organizer_bug`` (ruling R-CRASH-CREDIT). Best effort: the
        journal itself may be what failed."""

        sessions = {
            team.name: {
                "segment_id": team.live_segment,
                "last_event": team.last_event,
                "last_event_suspend": team.last_event_suspend,
            }
            for team in self._teams.values()
            if team.live_segment is not None
        }
        with contextlib.suppress(Exception):
            self._incident(
                None,
                "runner_halt",
                f"{type(self._halt_error).__name__}: {self._halt_error}",
                organizer_bug=organizer_bug,
                sessions=sessions,
            )

    def _spawn(self, index: int, name: str) -> _Slot:
        slot = _Slot(index=index, team=name)

        def body() -> None:
            try:
                slot.outcome = self._team_round(slot)
            except _Halt:
                slot.outcome = "halted"
            except BaseException as error:  # an organizer bug: stop every slot, like a crash
                self._halt(error)
                slot.outcome = "halted"
            finally:
                slot.finished = True
                self._wakeup.set()

        slot.thread = self._time.thread(body, f"t9-slot-{index}")
        return slot

    def _halt(self, error: BaseException | None) -> None:
        if self._halt_error is None:
            self._halt_error = error
        self._halted.set()

    def _check_halt(self, handle: Any = None) -> None:
        if self._halted.is_set():
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.kill()
            raise _Halt

    def _launch_hold(self, records: Sequence[journal.Record] | None = None) -> str | None:
        """Why no new session may launch now, or ``None``: the user paused the round, A1 was
        amended under the runner (:data:`AMENDED`: its chain head moved since the run began -- an
        organizer pause, fix round 3 N5), or the host is short of memory. Read at each segment
        launch."""

        if records is None:
            records = journal.read(self.journal)
        if paused(records, self.config.round_id):
            return "paused"
        if a1_chain_head(records) != self._chain_head:
            return AMENDED
        return self._resources()

    def _unpark_repaired(
        self, records: Sequence[journal.Record], queue: collections.deque, busy: set[str]
    ) -> None:
        """A parked team granted a ``fresh_session`` repair while the runner runs goes back into
        the queue at once -- unless its slot has not left yet (N8): that slot applies the repair
        itself, and a second slot for one team would mean two sessions."""

        for team in self._teams.values():
            if team.name in busy or team.name in queue:
                continue
            if team.parked and self._apply_repairs(team, records):
                queue.append(team.name)

    def _apply_repairs(self, team: _Team, records: Sequence[journal.Record]) -> bool:
        """Honour the ``fresh_session`` and ``unpark`` repairs not yet applied to ``team``: either
        clears its faults and un-parks it; ``fresh_session`` also drops its session."""

        actions = [
            r.payload.get("action")
            for r in round_records(records, self.config.round_id)
            if r.event_type == "repair_granted"
            and r.payload.get("action") in TEAM_REPAIRS
            and r.payload.get("team") == team.name
        ]
        if len(actions) <= team.repairs:
            return False
        with self._lock:
            if FRESH_SESSION in actions[team.repairs :]:
                team.session_id = None
                team.role_sessions.clear()
            team.repairs = len(actions)
            team.faults = team.config_faults = 0
            team.parked = False
            team.retry_at = team.bug_episode = None
            if team.state is not TeamState.CLOSED:
                team.state = TeamState.QUEUED
        return True

    # --- one team --------------------------------------------------------------------------------

    def _team_round(self, slot: _Slot) -> str:
        team = self._teams[slot.team]
        while True:
            self._check_halt()
            records = journal.read(self.journal)
            self._apply_repairs(team, records)
            if team.state is TeamState.CLOSED:
                return "closed"
            if team.parked:
                return "parked"
            if team.retry_at is not None and self._time.time() < team.retry_at:
                return "backoff"
            if self._launch_hold(records) is not None:
                return "held"
            self._segment(slot, team)

    def _segment(self, slot: _Slot, team: _Team) -> None:
        cpus = tuple(self.policy.host.team_cpu_sets[slot.index])
        segment_id = f"s{team.segments + 1:03d}"
        team.state = TeamState.PROBING
        try:
            spec = workspace.jail_spec(team.stage, cpus=cpus, policy=self.policy)
        except (workspace.WorkspaceError, jail.JailError, ValueError) as error:
            self._launcher_failed(team, segment_id, error, opened=False)  # M6: a jail fault
            return
        try:
            report = self._probe(spec)
        except Exception as error:  # a probe that raised failed: the organizer's fault (M4)
            report = probes.ProbeReport(
                False, {}, f"the probe raised {type(error).__name__}: {_clip(error, 500)}"
            )
        failed = sorted(name for name, ok in report.checks.items() if not ok)
        self._log(
            "segment_probed",
            team,
            segment_id=segment_id,
            probe="os",
            passed=bool(report.passed),
            failed=failed,
            detail=_clip(report.detail),
        )
        if not report.passed:
            self._fault(team, "probe", _clip(report.detail), segment_id)
            return
        try:  # the team's own HOME: tampering there is the team's doing, never a credited fault
            jail.assert_home_untampered(spec.stage, binds=spec.binds)
        except jail.JailError as error:
            if not self._home_tampered(team, spec, segment_id, error):
                return  # parked (the third tampering this round, or a HOME it cannot restore)
        self._check_halt()
        if self._launch_hold() is not None:  # the probe took time: look again
            team.state = TeamState.RESUMING if team.session_id else TeamState.QUEUED
            return
        # Native subagents are disabled. A completed role requests the next role through a
        # bounded lane file; only the runner changes sessions, preserving one team clock.
        raw_handoff = self._lane_read(team, "outbox", "HANDOFF.json", limit=16384)
        digest = _sha256(raw_handoff) if isinstance(raw_handoff, bytes) and raw_handoff else None
        if digest and digest != team.seen_handoff:
            team.seen_handoff = digest
            try:
                handoff = _strict_json(raw_handoff)
                if (
                    not isinstance(handoff, dict)
                    or set(handoff) != {"role", "message"}
                    or handoff["role"] not in ("researcher", "engineer")
                    or not isinstance(handoff["message"], str)
                    or len(handoff["message"]) > 12000
                ):
                    raise ValueError("invalid role handoff")
            except (ValueError, TypeError, UnicodeError, RecursionError):
                self._incident(
                    team, "lane_artifact", "Invalid handoff ignored", path="outbox/HANDOFF.json"
                )
            else:
                if team.session_id:
                    team.role_sessions[team.role] = team.session_id
                team.role = handoff["role"]
                team.session_id = team.role_sessions.get(team.role)
                team.idle_resumes = 0
                self._log("agent_handoff", team, role=team.role, handoff_sha256=digest)
        resume = team.session_id is not None
        session_id = team.session_id if resume else runtime.new_session_id()
        now = self._time.time()
        left = team.clock.remaining(now)  # the clock is stopped between segments
        if left <= 0:
            team.state, team.closed_reason = TeamState.CLOSED, "budget"
            self._log("segment_ended", team, segment_id=None, outcome="no_budget", segment=None)
            return
        directives = self._directives(team)
        # A directive's phase (a re-thesis loop) starts with the round's own prompt, until one of
        # its segments has come up; every later segment resumes, the directive still carried.
        kind = (
            self.config.kind
            if not resume or (directives and not self._phase_seen(team))
            else "resume"
        )
        prompt = runtime.segment_prompt(
            kind,
            self.policy,
            round_label=self.config.round_id,
            remaining_seconds=left,
            deadline_utc=budget_clock.format_utc(team.clock.deadline(now)),
            last_submission=self._last_submission_text(team),
            directives=directives,
        )
        request = runtime.SessionRequest(
            team=team.name,
            segment_id=segment_id,
            prompt=prompt,
            session_id=session_id,  # type: ignore[arg-type]
            resume=resume,
            role=team.role,
            effort=runtime.role_effort(team.role, self.policy),
        )
        team.kit_sha256, team.mount_id = _stage_kit(team.stage), team.stage.mount_id
        team.segments += 1
        team.state = TeamState.RUNNING
        self._log(
            "segment_launched",
            team,
            segment_id=segment_id,
            session_id=session_id,
            resume=resume,
            slot=slot.index,
            cpus=list(cpus),
            kit_sha256=team.kit_sha256,
            mount_id=team.mount_id,
            launched_utc=budget_clock.format_utc(now),
            prompt=kind,
            loop=team.loop,
            directives=len(directives),
        )
        self._clock_op(
            team, lambda: team.clock.start_segment(segment_id, now, boot_id=self._time.boot_id())
        )
        # From the segment's opening, the host's sleep (R-HOST-SUSPEND).
        team.suspend = budget_clock.SuspendMeter(self._time.time, self._time.monotonic)
        team.live_segment, team.last_event, team.last_event_suspend = segment_id, now, 0.0
        self._publish(team, now)
        logs = self.root / "streams" / team.name
        logs.mkdir(parents=True, exist_ok=True)
        oom_before = self._evidence.oom_kills()
        try:
            handle = self._runtime.launch(
                request,
                spec,
                allow_non_main_thread=True,
                stream_log=logs / f"{segment_id}.jsonl",
                stderr_log=logs / f"{segment_id}.stderr",
            )
        except (
            runtime.SessionLaunchError,
            jail.JailError,
            jail.TokenError,
            OSError,
            ValueError,
        ) as error:
            self._launcher_failed(team, segment_id, error, opened=True)
            return
        with self._live_lock:
            self._live += 1
            self.peak_live = max(self.peak_live, self._live)
        try:
            run = self._drive(team, handle, request)
            run.oom_before = oom_before
            reaped = self._reap(handle)
            run.stalled_at_exit = bool(handle.monitor.stall.stalled)
            self._sample_scope(run)  # before the scope is torn down, if it still stands
            if reaped is None:  # it outlived every kill: its receipt so far
                run.kill_failed = True
                code = runtime.ALIVE_EXIT
                receipt = handle.receipt(alive=True)
            else:
                code = reaped
                receipt = handle.receipt()
        finally:
            with self._live_lock:
                self._live -= 1
        self._conclude(team, segment_id, request, handle, run, receipt, code)

    def _sample_scope(self, run: _Run) -> None:
        """Read the jail scope's ``memory.events`` while the scope stands; keep the last read."""

        events = self._evidence.scope_events(run.unit)
        if events is not None:
            run.scope_events = dict(events)
            run.scope_read_at = self._time.time()

    def _home_tampered(
        self, team: _Team, spec: jail.JailSpec, segment_id: str, error: BaseException
    ) -> bool:
        """R-HOME-TAMPER: journal the evidence, restore the protected HOME paths and go on to
        launch, the time charged as always. The third tampering in a round -- or a HOME that will
        not restore -- parks the team for the orchestrator (``repair`` un-parks it); never an
        elimination. Returns whether the launch may go on."""

        team.tampers += 1
        evidence = restore_home(spec.stage, binds=spec.binds)
        try:
            jail.assert_home_untampered(spec.stage, binds=spec.binds)
            restored = True
        except jail.JailError:
            restored = False
        self._incident(
            team,
            "home_tampered",
            _clip(error),
            segment_id=segment_id,
            evidence=evidence,
            restored=restored,
            tampers=team.tampers,
            after=team.after(),  # the count survives a restart
        )
        if restored and team.tampers < HOME_TAMPER_PARK_AT:
            return True
        self._fault(team, "tampered", _clip(error), segment_id)
        return False

    def _directives(self, team: _Team) -> list[str]:
        """The directives the team's next segment carries (ruling R-DIRECTIVE-EVERY-SEGMENT), never
        counted as delivered at a launch:

        - a re-thesis directive (no ``kind``) in every segment of its loop, until the loop ends;
          one with no loop in every segment of the round it names (``for_round``, else its
          ``round_id``) -- each through ``registry.directive_prompt_block``;
        - a diverge directive (``kind: diverge``, Task 31's uniqueness step) in every segment of
          the research round it names (``for_round``, which Task 31 always writes), else of the
          team's next research round, the first opened after it was issued -- through
          ``uniqueness.diverge_prompt_block``; only while in force
          (``uniqueness.diverge_in_force``: a later withdrawal takes it out).

        Both guards pass family labels only. A directive either refuses, and a directive of any
        other kind, is an ``incident`` (``directive_refused``) and is never sent."""

        records = journal.read(self.journal)
        opened_at = next(
            (
                index
                for index, record in enumerate(records)
                if record.event_type == "round_opened"
                and record.payload.get("round_id") == self.config.round_id
            ),
            len(records),
        )
        from crypto_trade.tournament.v9 import uniqueness  # lazily: it imports us

        # R-DIVERGE-WITHDRAW: a withdrawn diverge directive, and the withdrawal itself, never ride.
        diverge_live = set(uniqueness.diverge_in_force(records))
        found: list[str] = []
        for index, record in enumerate(records):
            payload = record.payload
            if record.event_type != "directive_issued" or payload.get("team") != team.name:
                continue
            kind = payload.get("kind")
            try:
                if kind is None:
                    if (payload.get("for_round") or payload.get("round_id")) != (
                        self.config.round_id
                    ):
                        continue
                    loop = payload.get("loop")
                    if loop is not None and loop != team.loop:
                        continue  # another loop's: that loop has ended
                    found.append(
                        registry.directive_prompt_block(payload.get("text"), policy=self.policy)
                    )
                elif kind == DIVERGE:
                    if index not in diverge_live:
                        continue
                    target = payload.get("for_round")
                    if target is not None:
                        if self.config.kind != "research" or target != self.config.round_id:
                            continue
                    elif not self._next_research_round(records, index, opened_at):
                        continue
                    try:
                        found.append(
                            uniqueness.diverge_prompt_block(payload.get("text"), policy=self.policy)
                        )
                    except uniqueness.UniquenessError as error:
                        raise registry.RegistryError(str(error)) from None
                else:
                    raise registry.RegistryError(f"a directive of kind {kind!r} is never sent")
            except registry.RegistryError as error:
                if index not in self._directives_refused:
                    self._directives_refused.add(index)
                    self._incident(
                        team,
                        "directive_refused",
                        str(error),
                        issued_in=payload.get("round_id"),
                        directive_kind=kind,
                    )
        return found

    def _next_research_round(
        self, records: Sequence[journal.Record], issued_at: int, opened_at: int
    ) -> bool:
        """Whether this round is the first research round opened after the record at
        ``issued_at``: the round a diverge directive is for."""

        if self.config.kind != "research" or issued_at > opened_at:
            return False
        return not any(
            record.event_type == "round_opened" and record.payload.get("kind") == "research"
            for record in records[issued_at + 1 : opened_at]
        )

    def _phase_seen(self, team: _Team) -> bool:
        """Whether a segment of the team's current phase -- this round, its current loop -- has
        passed its init gate: then a resume is a resume; before, the phase's own prompt."""

        records = round_records(journal.read(self.journal), self.config.round_id)
        mine = {
            r.payload.get("segment_id")
            for r in records
            if r.event_type == "segment_launched"
            and r.payload.get("team") == team.name
            and (r.payload.get("loop") or 0) == team.loop
        }
        return any(
            r.event_type == "segment_probed"
            and r.payload.get("team") == team.name
            and r.payload.get("probe") == "init_gate"
            and r.payload.get("passed")
            and r.payload.get("segment_id") in mine
            for r in records
        )

    def _harvest_thesis(
        self, team: _Team, now: float, *, on_time: bool, recovered: bool = False
    ) -> None:
        """A thesis round: take a new ``outbox/THESIS.json`` (read like every lane file, N2) and
        put its thesis through ``thesis.check``, the one path (R-ONE-THESIS-PATH). A valid one,
        harvested before the runner acted on the deadline, is journaled ``thesis_registered``
        (``registry.registered_payload``); a refused or late one is an ``incident``. Either way the
        team's ``THESIS-STATUS.json`` says so."""

        data = self._lane_read(team, kit.OUTBOX, kit.THESIS_RECEIPT, limit=MAX_THESIS_BYTES)
        if not isinstance(data, bytes):
            return  # absent, or an invalid artifact (journaled once)
        digest = _sha256(data)
        if digest == team.seen_thesis:
            return
        team.seen_thesis = digest
        record: dict[str, Any] = {
            "receipt_file_sha256": digest,
            "harvested_utc": budget_clock.format_utc(now),
            "harvested_at": now,
            "on_time": on_time,
            "loop": team.loop,
        }
        if recovered:
            record["recovered"] = True
        canonical: dict | None = None
        try:
            receipt = _strict_json(data)
        except (ValueError, UnicodeDecodeError) as error:
            errors = [f"outbox/THESIS.json is not strict JSON: {_clip(error, 200)}"]
        else:
            if (
                not isinstance(receipt, dict)
                or receipt.get("schema") != (kit.THESIS_RECEIPT_SCHEMA)
                or "thesis" not in receipt
            ):
                errors = [f"outbox/THESIS.json is not a {kit.THESIS_RECEIPT_SCHEMA} receipt"]
            else:
                canonical, errors = thesis.check(receipt["thesis"], self.policy)
        round_id = self.config.round_id
        if canonical is None or errors:
            self._incident(team, "thesis_refused", "; ".join(errors), **record, after=team.after())
            status = thesis_status(
                round_id, "refused", now=now, loop=team.loop, errors=errors,
                detail="the receipt failed thesis.check; fix it and register again",
                policy=self.policy,
            )  # fmt: skip
        elif not on_time:
            self._incident(
                team, "thesis_late", "harvested after the deadline", **record, after=team.after()
            )
            status = thesis_status(
                round_id, "late", now=now, body=canonical, loop=team.loop,
                detail="registered after the deadline: not registered", policy=self.policy,
            )  # fmt: skip
        else:
            payload = registry.registered_payload(team.name, canonical, policy=self.policy)
            payload.pop("team")
            with self._lock:
                self._log("thesis_registered", team, **payload, **record)
            status = thesis_status(
                round_id, "registered", now=now, body=canonical, loop=team.loop,
                detail="registered; the collision review follows this phase",
                policy=self.policy,
            )  # fmt: skip
        self._thesis_status(team, status)

    def _thesis_status(self, team: _Team, status: Mapping[str, Any]) -> None:
        try:
            publish_thesis_status(team.stage, status, self._stages, self.policy)
        except (LaneFileError, ValueError) as error:
            self._incident(team, "feedback_refused", _clip(error), file=kit.THESIS_STATUS)

    def _last_submission_text(self, team: _Team) -> str | None:
        if team.last_candidate is None:
            return None
        when = f", harvested {team.last_submitted_utc}" if team.last_submitted_utc else ""
        return f"candidate {team.last_candidate[:12]}{when}"

    def _launcher_failed(
        self, team: _Team, segment_id: str, error: BaseException, *, opened: bool
    ) -> None:
        """A launcher or jail fault: the organizer's. Its loss is credited ``organizer_bug`` -- with
        the policy's bonus once per run of consecutive ones -- and the team retried."""

        now = self._time.time()
        segment = None
        if opened:
            segment = self._end(team, now, stall=0.0, suspend=self._meter(team).reading())
        team.live_segment = None
        charged = 0.0 if segment is None else segment.charged_s
        owed = self._organizer_episode(team, segment_id if opened else None, segment_id, charged)
        self._note_fault(team, "launcher", now)
        detail = _clip(f"{type(error).__name__}: {error}")
        if opened:
            self._log(
                "segment_ended",
                team,
                segment_id=segment_id,
                outcome="launcher",
                segment=None if segment is None else segment.to_dict(),
                detail=detail,
                owed_credit=owed,
                fault="launcher",
            )
        # Without a segment, the fault record is the only one that can say what is owed.
        self._log(
            "infrastructure_fault",
            team,
            kind="launcher",
            segment_id=segment_id,
            detail=detail,
            consecutive=team.faults,
            owed_credit=None if opened else owed,
        )
        if owed is not None:
            self._credit(team, owed, now)
        self._parked_incident(team, "launcher")

    def _organizer_episode(
        self, team: _Team, credited_segment: str | None, segment_id: str, charged: float
    ) -> dict[str, Any] | None:
        """The credit a launcher fault earns: ``organizer_bug`` (loss plus the policy's bonus) for
        the first of a run of them -- one bug, one bonus -- and the loss alone after that."""

        base = f"{self.config.round_id}/{team.name}/{segment_id}"
        if team.bug_episode is None:
            team.bug_episode = f"{base}/organizer_bug"
            return _owed(budget_clock.ORGANIZER_BUG, charged, team.bug_episode, credited_segment)
        if charged > budget_clock.SLACK_SECONDS and credited_segment is not None:
            return _owed(budget_clock.CRASH, charged, f"{base}/crash", credited_segment)
        return None

    # --- watching a session ----------------------------------------------------------------------

    def _drive(self, team: _Team, handle: Any, request: runtime.SessionRequest) -> _Run:
        budget = self.policy.budget
        beat = float(budget.harvest_interval_seconds)
        step = budget.kill_grace_seconds / (len(KILL_SIGNALS) - 1)
        monitor = handle.monitor
        meter = self._meter(team)
        run = _Run(unit=getattr(handle, "unit", None))
        self._sample_scope(run)
        start = self._time.time()
        run.last_event = start
        run.last_event_suspend = meter.reading()
        # The init timeout and the kill grace are the session's own time: a host's sleep inside
        # them is added to their wall-clock ends (R-HOST-SUSPEND). The beat and the deadline are
        # wall time on purpose: the first beat after a sleep comes at once, and credits it.
        init_by = start - run.last_event_suspend + INIT_TIMEOUT_SECONDS
        next_beat = start + beat
        wake = start + team.clock.remaining(start)
        stalled = False
        while True:
            self._check_halt(handle)
            if getattr(handle, "kill_failed", False):  # no kill removed it: stop watching
                run.kill_failed = True
                return run
            now = self._time.time()
            asleep = meter.reading()
            watching = run.deadline is None and not run.gate_failures
            if watching and not run.init_seen and now >= init_by + asleep:
                self._gate_failed(team, request, run, handle, ["no system/init event in time"])
                watching = False
            if watching and (now >= next_beat or now >= wake):
                left = self._beat(team, handle, now, asleep)
                self._sample_scope(run)
                next_beat = now + beat
                if left > 0:
                    self._harvest(team, now, on_time=True)
                    wake = now + left
                else:
                    # The deadline step: the outbox is harvested before the observation acts.
                    harvested = self._harvest(team, now, on_time=True)
                    run.deadline = team.clock.deadline(now)
                    run.deadline_suspend = asleep
                    self._deadline_lag(team, request.segment_id, run.deadline, now, harvested)
                    run.signals.append((KILL_SIGNALS[0], now))
                    handle.interrupt()
            kill_at = None
            if run.deadline is not None:
                kill_at = run.deadline + step + (asleep - run.deadline_suspend)
            if kill_at is not None and not run.terminated and now >= kill_at:
                run.terminated = True
                run.signals.append((KILL_SIGNALS[1], now))
                handle.terminate(step)  # SIGTERM; SIGKILL if the rest of the grace runs out
                after = self._time.time()
                sent = getattr(handle, "signals", None)
                killed = KILL_SIGNALS[2] in sent if sent is not None else after - now >= step
                if killed:  # M10: as the handle reports it, or as its grace wait ran out
                    run.signals.append((KILL_SIGNALS[2], after))
            targets: list[float] = []
            if run.deadline is None and not run.gate_failures:
                targets += [next_beat, wake]
                if not run.init_seen:
                    targets.append(init_by + asleep)
            elif kill_at is not None and not run.terminated:
                targets.append(kill_at)
            now = self._time.time()
            wait = max(min(targets) - now, MIN_WAIT_SECONDS) if targets else beat
            item = _next_event(handle, wait)
            if item is _ENDED:
                return run
            if item is None:
                continue
            now = self._time.time()
            run.last_event = team.last_event = now
            run.last_event_suspend = team.last_event_suspend = meter.reading()
            if stalled and not monitor.stall.stalled:
                next_beat = now  # a stall ended: heartbeat and publish at once
            stalled = monitor.stall.stalled
            if run.deadline is None and not run.gate_failures:
                team.state = TeamState.STALLED if stalled else TeamState.RUNNING
            if not run.init_seen and not run.gate_failures:
                self._init_gate(team, request, run, handle, item)

    def _deadline_lag(
        self,
        team: _Team,
        segment_id: str,
        deadline: float,
        exposed_until: float,
        harvested: str | None,
    ) -> None:
        """The deadline step ran late: past ``POLICY.budget.grace_incident_seconds`` the team's
        process could still write a receipt that counts, so it is an incident (I2)."""

        late = exposed_until - deadline
        if late > self.policy.budget.grace_incident_seconds:
            self._incident(
                team,
                "deadline_lag",
                f"segment {segment_id}: the deadline step ran {late:.1f} s past the deadline",
                segment_id=segment_id,
                deadline=deadline,
                late_by_s=late,
                receipt_sha256=harvested,
            )

    def _init_gate(
        self, team: _Team, request: runtime.SessionRequest, run: _Run, handle: Any, event: dict
    ) -> None:
        kind = streams.event_kind(event)
        if (
            request.resume
            and kind in streams.RESUME_PRE_INIT_KINDS
            and not event.get("parent_tool_use_id")
            and event.get("session_id") == request.session_id
        ):
            return  # R-RESUME-TASK-NOTICES: the previous process's tasks, reported before init
        if kind != "system/init" or event.get("parent_tool_use_id"):
            self._gate_failed(team, request, run, handle, [f"the first event is {kind!r}"])
            return
        run.init_seen = True
        failures = list(handle.monitor.init_failures)
        if failures:
            self._gate_failed(team, request, run, handle, failures)
            return
        team.config_faults = 0  # recovery requires a session that actually passes its init gate
        session = event.get("session_id")
        established = request.session_id
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            if isinstance(session, str) and str(uuid.UUID(session)) == session:
                established = session
        team.session_id = established
        team.role_sessions[team.role] = established
        team.bug_episode = None  # the session came up: a later launcher fault is a new bug
        self._log(
            "segment_probed",
            team,
            segment_id=request.segment_id,
            probe="init_gate",
            passed=True,
            failures=[],
            session_id=established,
        )

    def _gate_failed(
        self,
        team: _Team,
        request: runtime.SessionRequest,
        run: _Run,
        handle: Any,
        failures: Sequence[str],
    ) -> None:
        run.gate_failures = tuple(_clip(failure, 300) for failure in failures)
        self._log(
            "segment_probed",
            team,
            segment_id=request.segment_id,
            probe="init_gate",
            passed=False,
            failures=list(run.gate_failures),
            session_id=None,
        )
        handle.kill()

    def _reap(self, handle: Any) -> int | None:
        """The exit code, after a bounded wait and a bounded kill; ``None`` when the session
        outlived every kill (``runtime``'s bounded kill: never an unbounded wait)."""

        if getattr(handle, "kill_failed", False):
            return None
        step = self.policy.budget.kill_grace_seconds / (len(KILL_SIGNALS) - 1)
        try:
            return handle.wait(timeout=step)
        except subprocess.TimeoutExpired:
            return handle.kill()

    def _beat(self, team: _Team, handle: Any, now: float, asleep: float) -> float:
        """Heartbeat with the stall and the host's sleep so far (``asleep``, the segment's
        :class:`~budget_clock.SuspendMeter` read with ``now``), publish ``budget.json``; the time
        left after it."""

        stall = self._wall_capped(team, handle.stall_seconds(), now)
        self._clock_op(
            team,
            lambda: team.clock.heartbeat(now, stall_seconds=stall, suspend_seconds=asleep),
        )
        left = team.clock.remaining(now)
        self._publish(team, now)
        return left

    @staticmethod
    def _meter(team: _Team) -> budget_clock.SuspendMeter:
        """The open segment's meter, made when ``_segment`` opened it."""

        if team.suspend is None:
            raise RuntimeError(f"{team.name}: no suspend meter, so no segment open to measure")
        return team.suspend

    @staticmethod
    def _wall_capped(team: _Team, stall: float, until: float) -> float:
        """``stall``, at most the wall time the open segment has run until ``until``. The stall is
        timed on the monotonic clock; only a wall clock stepped back makes it longer, and the
        clock never charges such a step (R-HOST-SUSPEND)."""

        current = team.clock.open_segment
        if current is None:
            return stall
        return min(stall, max(0.0, until - current.started))

    def _publish(self, team: _Team, now: float) -> None:
        path = team.stage.clock / budget_clock.PUBLIC_NAME
        self._clock_op(team, lambda: team.clock.write_public(path, now))

    def _clock_op(self, team: _Team, operation: Callable[[], object]) -> object:
        """A clock change; a failed directory fsync after it is journaled (once per segment, not
        on every heartbeat), never repeated: the change was made."""

        try:
            return operation()
        except budget_clock.DurabilityError as error:
            key = (team.name, team.segments)
            if key not in self._durability_reported:
                self._durability_reported.add(key)
                self._incident(team, "durability", str(error))
            return getattr(error, "segment", None)

    def _end(
        self, team: _Team, ended: float, *, stall: float, suspend: float
    ) -> budget_clock.Segment | None:
        stall = self._wall_capped(team, stall, ended)
        segment = self._clock_op(
            team,
            lambda: team.clock.end_segment(ended, stall_seconds=stall, suspend_seconds=suspend),
        )
        team.suspend = None
        return segment  # type: ignore[return-value]

    # --- after a session -------------------------------------------------------------------------

    def _conclude(
        self,
        team: _Team,
        segment_id: str,
        request: runtime.SessionRequest,
        handle: Any,
        run: _Run,
        receipt: streams.SessionReceipt,
        code: int,
    ) -> None:
        now = self._time.time()
        # The host's sleep as of the session's end, whenever this runs (R-HOST-SUSPEND).
        asleep = self._meter(team).reading_at(receipt.ended, handle.receipt_monotonic)
        if run.deadline is None:
            # The exit can be the first step to find the budget spent: the deadline as the final
            # stall and sleep leave it decides, and a late step is an incident like any deadline
            # step.
            current = team.clock.open_segment
            live = None
            if current is not None and current.deadline is not None:
                live = (
                    current.deadline
                    + max(0.0, receipt.stall_seconds - current.stall_s)
                    + max(0.0, asleep - current.suspend_s)
                )
            harvested = self._harvest(team, now, on_time=True, deadline=live)
            if live is not None and now >= live:
                self._deadline_lag(team, segment_id, live, receipt.ended, harvested)
        else:
            self._harvest(team, now, on_time=False)
        # Everything slow, and every decision the clock is not needed for, comes before the clock
        # segment closes, so the outcome and what it owes are journaled the moment it does (N4).
        audit = streams.audit_receipt(receipt, self.policy)
        crashed = code != 0 or receipt.subtype == streams.NO_RESULT
        done = run.deadline is None and not run.gate_failures and self._done(team)
        evidence: dict[str, Any] | None = None
        attribution = None
        if crashed and not run.gate_failures and run.deadline is None and not done:
            evidence = self._kill_evidence(run)
            attribution = kill_attribution(run.scope_events, evidence["kernel_line"])
        segment = self._end(team, receipt.ended, stall=receipt.stall_seconds, suspend=asleep)
        team.live_segment = None
        charged = 0.0 if segment is None else segment.charged_s
        base = f"{self.config.round_id}/{team.name}/{segment_id}"
        owed: dict[str, Any] | None = None
        fault: str | None = None
        if run.gate_failures:
            outcome = fault = "init_gate"
            owed = _owed(budget_clock.INIT_GATE, charged, f"{base}/init_gate", segment_id)
        elif run.deadline is not None:
            outcome = "deadline"
            team.state, team.closed_reason, team.faults = TeamState.CLOSED, "deadline", 0
        elif done:
            outcome = "done"
            team.state, team.closed_reason, team.faults = TeamState.CLOSED, "done", 0
        elif crashed:
            if attribution == "organizer":
                # Positive evidence the host killed the session: its in-flight work, from its last
                # stream event, is the organizer's loss (none while stalled: credited already).
                outcome = "organizer_kill"
                lost = 0.0
                if not run.stalled_at_exit:  # the host's sleep is credited apart, never twice
                    awake = (receipt.ended - run.last_event) - (asleep - run.last_event_suspend)
                    lost = max(0.0, awake)
                ref = f"{base}/organizer_bug"
                owed = _owed(budget_clock.ORGANIZER_BUG, min(lost, charged), ref, segment_id)
            else:
                # The team's own crash: charged (R-CRASH-CREDIT). Only the restart overhead goes
                # uncharged, and it already does: the clock is stopped until the relaunch.
                outcome = "rate_limit" if run.stalled_at_exit else "crash"
            fault = outcome
        elif receipt.subtype != "success" or receipt.is_error:
            outcome, fault = "error_result", "error_result"
        else:
            outcome = "ended"
            team.faults = 0
            team.state = self._after_session(
                team, now, resume=request.resume, activity=_activity(receipt, code)
            )
        if run.kill_failed and team.state is not TeamState.CLOSED:
            fault = "kill_failed"  # held: a second session must never start beside this one
        if fault is not None:
            self._note_fault(team, fault, now)
        self._log(
            "segment_ended",
            team,
            segment_id=segment_id,
            outcome=outcome,
            exit_code=code,
            resume=request.resume,
            receipt=receipt.as_dict(),
            segment=None if segment is None else segment.to_dict(),
            audit=audit,
            signals=[{"signal": name, "at": at} for name, at in run.signals],
            deadline=run.deadline,
            owed_credit=owed,
            fault=fault,
        )
        self._publish(team, self._time.time())
        if run.kill_failed:
            self._incident(
                team,
                "kill_failed",
                f"segment {segment_id}: the session outlived SIGKILL of its CLI and of its "
                f"scope ({runtime.KILL_ATTEMPTS} bounded attempts); stop it by hand, then repair "
                "the team",
                segment_id=segment_id,
                unit=run.unit,
                pid=getattr(handle, "pid", None),
                outcome=outcome,
            )
        if evidence is not None and (attribution == "organizer" or evidence["oom_signs"]):
            # The raw evidence, for the orchestrator to adjudicate by hand when it is not
            # positive (``repair --action organizer_bug``): R-OOM-SPLIT.
            self._incident(
                team,
                "oom_kill",
                f"segment {segment_id} died with signs of an OOM kill",
                segment_id=segment_id,
                attribution=attribution or "unadjudicated",
                **{key: value for key, value in evidence.items() if key != "oom_signs"},
            )
        if segment is not None and segment.grace_incident:
            self._incident(
                team,
                "kill_grace",
                f"segment {segment_id} ran {segment.grace_excess_s:.1f} s past the kill grace: "
                "the kill failed",
                segment_id=segment_id,
                grace_excess_s=segment.grace_excess_s,
            )
        credited = self._credit(team, owed, self._time.time()) if owed is not None else 0.0
        if fault is not None:
            detail = "; ".join(run.gate_failures) or f"exit {code}, result {receipt.subtype}"
            if outcome in ("crash", "rate_limit"):
                detail += (
                    "; the time before the exit stays charged: only the restart overhead (exit "
                    "to relaunch, probe included) is uncharged, the clock being stopped"
                )
            self._log(
                "infrastructure_fault",
                team,
                kind=fault,
                segment_id=segment_id,
                detail=_clip(detail),
                consecutive=team.faults,
                credited_s=credited,
            )
            self._parked_incident(team, fault)
            self._stuck_incident(team, fault)

    def _kill_evidence(self, run: _Run) -> dict[str, Any]:
        """The host's evidence about a session that died without the runner's signal: the raw
        material of R-OOM-SPLIT, journaled whenever it shows any sign of an OOM kill."""

        oom_after = self._evidence.oom_kills()
        kernel = self._evidence.kernel_oom_kill(run.unit)
        events = run.scope_events or {}
        signs = bool(
            kernel
            or (oom_after is not None and run.oom_before is not None and oom_after > run.oom_before)
            or any(events.get(name, 0) for name in ("oom", "oom_kill", "oom_group_kill"))
        )
        return {
            "unit": run.unit,
            "host_oom_kills": [run.oom_before, oom_after],
            "scope_events": run.scope_events,
            "scope_events_read_utc": (
                None if run.scope_read_at is None else budget_clock.format_utc(run.scope_read_at)
            ),
            "kernel_line": kernel,
            "oom_signs": signs,
        }

    def _after_session(self, team: _Team, now: float, *, resume: bool, activity: str) -> TeamState:
        """A session ended on its own (or died with the runner): close the team's round, or
        resume it. ``activity`` is ``working`` (it used a tool: the idle count starts again),
        ``idle`` (counted when it was a resume) or ``neutral`` (neither: the count stands)."""

        budget = self.policy.budget
        if self._done(team):
            team.closed_reason = "done"
            return TeamState.CLOSED
        if team.clock.remaining(now) < budget.early_end_minimum_minutes * 60:
            team.closed_reason = "budget"  # under the early-end minimum: not resumed, not banked
            return TeamState.CLOSED
        if activity == "working":
            team.idle_resumes = 0
        elif activity == "idle" and resume:
            team.idle_resumes += 1
        if team.idle_resumes >= budget.idle_resumes_close:
            team.closed_reason = "idle"  # a voluntary close
            return TeamState.CLOSED
        return TeamState.RESUMING

    def _done(self, team: _Team) -> bool:
        """``t9 done`` this round: ``outbox/DONE`` differs from what it held when the round
        opened."""

        data = self._lane_read(team, kit.OUTBOX, kit.DONE)
        if data is LANE_REFUSED:
            return False  # only a regular file says done
        return data is not None and _sha256(data) != team.done_baseline  # type: ignore[arg-type]

    def _lane_read(self, team: _Team, *parts: str, limit: int = MAX_LANE_FILE_BYTES) -> object:
        """A lane file, ``None`` when absent, or :data:`LANE_REFUSED` when it is not a regular file
        within the cap: an invalid team artifact, journaled once (``lane_artifact``) and ignored --
        never an exception in the slot, never an organizer bug (N2)."""

        try:
            return read_lane_file(team.stage.lane, *parts, limit=limit)
        except LaneFileError as error:
            key = (team.name, "/".join(parts), str(error))
            if key not in self._lane_reported:
                self._lane_reported.add(key)
                self._incident(team, "lane_artifact", str(error), path="/".join(parts))
            return LANE_REFUSED

    def _note_fault(self, team: _Team, kind: str, now: float) -> None:
        """A fault: the team waits out a backoff, uncharged, or is parked for the organizer."""

        team.state = TeamState.FAULT
        team.faults += 1
        if kind in CONFIG_FAULTS:
            team.config_faults += 1
        team.parked = kind in HELD_PARKS or (
            kind in CONFIG_FAULTS and team.config_faults > FAULT_RETRIES
        )
        step = FAULT_BACKOFF_SECONDS[min(team.faults, len(FAULT_BACKOFF_SECONDS)) - 1]
        team.retry_at = None if team.parked else now + step

    def _fault(self, team: _Team, kind: str, detail: str, segment_id: str | None) -> None:
        """A fault found before any segment opened (probe, tampering): nothing was charged, so
        nothing is credited."""

        self._note_fault(team, kind, self._time.time())
        self._log(
            "infrastructure_fault",
            team,
            kind=kind,
            segment_id=segment_id,
            detail=detail,
            consecutive=team.faults,
            credited_s=0.0,
        )
        self._parked_incident(team, kind)

    def _stuck_incident(self, team: _Team, kind: str) -> None:
        """N7: a team that keeps failing is reported, every ``STUCK_FAULTS`` consecutive faults;
        it keeps backing off at the longest step and is never parked for transient faults."""

        if kind in TRANSIENT_FAULTS and team.faults and team.faults % STUCK_FAULTS == 0:
            self._incident(
                team,
                "stuck",
                f"{team.faults} consecutive faults (the last: {kind}); it retries every "
                f"{FAULT_BACKOFF_SECONDS[-1]:g} s -- a fresh_session repair may be what it needs",
                fault=kind,
                consecutive=team.faults,
            )

    def _parked_incident(self, team: _Team, kind: str) -> None:
        if not team.parked:
            return
        if kind in HELD_PARKS:
            detail = (
                f"parked after a {kind} fault: it waits for the orchestrator's decision -- "
                "`top40v9_round.py repair --action unpark` (or fresh_session) -- which no later "
                "run takes for it (never an elimination)"
            )
        else:
            detail = (
                f"parked after a {kind} fault: it waits for the organizer's repair, and the next "
                "run tries it again (never an elimination)"
            )
        self._incident(team, "parked", detail, fault=kind, consecutive=team.faults)

    def _credit(
        self, team: _Team, owed: Mapping[str, Any], now: float, *, replayed: bool = False
    ) -> float:
        """Grant a credit the journal says is owed (``BudgetClock.credit`` is idempotent per
        ref) and journal ``credit_granted``."""

        granted = self._grant(team, owed, now)
        if granted is None:
            return 0.0
        payload: dict[str, Any] = {
            "segment_id": owed.get("segment_id"),
            "credit": granted.to_dict(),
        }
        if replayed:
            payload["replayed"] = True
        self._log("credit_granted", team, **payload)
        return granted.seconds

    def _grant(
        self, team: _Team, owed: Mapping[str, Any], now: float
    ) -> budget_clock.Credit | None:
        """Apply ``owed`` to the team's clock (idempotent per ref); ``None`` when there is
        nothing to restore (float dust, and no organizer-bug bonus)."""

        cause, seconds, ref = owed["cause"], float(owed["seconds"]), owed["ref"]
        if seconds <= budget_clock.SLACK_SECONDS and cause != budget_clock.ORGANIZER_BUG:
            return None
        granted = self._clock_op(
            team,
            lambda: team.clock.credit(
                seconds, cause, now=now, ref=ref, segment_id=owed.get("segment_id")
            ),
        )
        if granted is None:  # committed, but its directory fsync failed
            granted = next(c for c in team.clock.credits if c.ref == ref)
        return granted  # type: ignore[return-value]

    def _incident(self, team: _Team | str | None, kind: str, detail: str, **fields: Any) -> None:
        """An organizer incident that changes no team's state (``incident``)."""

        payload: dict[str, Any] = {
            "round_id": self.config.round_id,
            "kind": kind,
            "detail": _clip(detail),
            **fields,
        }
        if team is not None:
            payload["team"] = team if isinstance(team, str) else team.name
        journal.append(self.journal, journal.INCIDENT, payload)

    def _log(self, event: str, team: _Team, **payload: Any) -> None:
        journal.append(
            self.journal,
            event,
            {"round_id": self.config.round_id, "team": team.name, **payload, "after": team.after()},
        )

    # --- submissions -----------------------------------------------------------------------------

    def _harvest(
        self,
        team: _Team,
        now: float,
        *,
        on_time: bool,
        deadline: float | None = None,
        recovered: bool = False,
    ) -> str | None:
        """Take a new ``outbox/SUBMISSION.json``, if there is one, and journal it; returns its
        digest, or ``None`` when there was nothing new.

        ``on_time`` is whether the runner has not yet acted on the deadline: the harvest at the
        step that first finds it spent -- a beat, or the exit -- is the deadline step, and
        counts; ``late_by_s`` says how far past the deadline that step ran. The verdict is final
        when the current witness copy confirms the receipt; otherwise it waits for the witness
        (pending), unless the receipt is late, which never counts."""

        if self.config.kind == THESIS_KIND:
            self._harvest_thesis(team, now, on_time=on_time, recovered=recovered)
        try:
            data = read_lane_file(team.stage.lane, kit.OUTBOX, kit.SUBMISSION)
            problem = None
        except LaneFileError as error:
            data, problem = None, str(error)
            self._lane_read(team, kit.OUTBOX, kit.SUBMISSION)  # journals the artifact, once
        if data is None and problem is None:
            return None
        digest = _sha256(data) if data is not None else _sha256(f"unreadable: {problem}".encode())
        if digest == team.seen_receipt:
            return None
        record: dict[str, Any] = {
            "receipt_sha256": digest,
            "harvested_utc": budget_clock.format_utc(now),
            "harvested_at": now,
            "on_time": on_time,
        }
        if recovered:
            record["recovered"] = True
        if deadline is None and not recovered:
            current = team.clock.open_segment
            deadline = None if current is None else current.deadline
        if deadline is not None:
            record["deadline"] = deadline  # as of the last heartbeat: never earlier
            record["late_by_s"] = max(0.0, now - deadline)
            record["deadline_step"] = on_time and now >= deadline
        candidate, begin, end, why = (
            (None, None, None, problem) if data is None else (_receipt_fields(data))
        )
        record["candidate_sha"] = candidate
        record["valid"] = candidate is not None
        confirmed: bool | None = False
        counts: bool | None = False
        if candidate is not None:
            stored = self.root / "harvest" / team.name / f"{now:.3f}-{digest[:12]}.json"
            _write_private(stored, data)  # type: ignore[arg-type]
            record["copied_candidate"] = self._copy_candidate(team, candidate)
            expected = {
                "kit_sha256": team.kit_sha256,
                "mount_id": team.mount_id,
                "policy_sha256": self._policy_sha,
            }
            record.update(ledger_begin=begin, ledger_end=end, expected=expected)
            confirmed, why = witnessed_candidate(
                witness_copy(self.witness_out, team.name),
                candidate,
                begin=begin,
                end=end,
                expected=expected,
            )
            if not on_time:
                counts = False  # a late receipt never counts, whatever the witness says
            elif confirmed is True:
                counts = True
            else:
                confirmed = counts = None  # pending: judged after the next witness pass
        record["confirmed"] = confirmed
        record["counts"] = counts
        record["detail"] = _clip(why or "")
        with self._lock:
            team.seen_receipt = digest
            if counts:
                self._counted(team, record)
            elif counts is None:
                team.pending.append({key: record.get(key) for key in _PENDING_KEYS})
            self._log("submission_received", team, **record)
        if counts is None:
            self._witness_wanted.set()
            self._wakeup.set()
        return digest

    def _counted(self, team: _Team, receipt: Mapping[str, Any]) -> None:
        team.submissions += 1
        at = receipt.get("harvested_at")
        if team.last_harvested_at is None or (at is not None and at >= team.last_harvested_at):
            team.last_candidate = receipt.get("candidate_sha")
            team.last_submitted_utc = receipt.get("harvested_utc")
            team.last_harvested_at = at

    def _rejudge(self, code: int, status: Mapping[str, Any] | None) -> None:
        """Judge pending receipts again after a witness pass: confirmed whenever the copy shows the
        evaluation; refuted only when this pass exited without bit 1 and took the team's ledger in
        full. The verdict is a second ``submission_received`` naming the first (``rejudged_of``)."""

        complete = fully_witnessed(code, status)
        with self._lock:
            for team in self._teams.values():
                for entry in list(team.pending):
                    judged = judge_receipt(
                        entry, team.name, witness_out=self.witness_out, complete=complete
                    )
                    if judged is None:
                        continue
                    verdict, counts, why = judged
                    team.pending.remove(entry)
                    final = {**entry, "confirmed": verdict, "counts": counts}
                    if counts:
                        self._counted(team, final)
                    self._log(
                        "submission_received",
                        team,
                        **final,
                        rejudged_of=entry["receipt_sha256"],
                        detail=_clip(why),
                        witness_exit=code,
                    )

    def _copy_candidate(self, team: _Team, candidate: str) -> bool:
        source = self._lane_read(
            team, kit.CANDIDATES, candidate, kit.STRATEGY, limit=MAX_CANDIDATE_BYTES
        )
        if not isinstance(source, bytes) or _sha256(source) != candidate:
            return False
        target = self.root / "harvest" / team.name / "candidates" / candidate / kit.STRATEGY
        if not target.exists():
            _write_private(target, source)
        return True

    # --- the witness (main thread only) ----------------------------------------------------------

    def _witness_pass(self, *, reverify: bool = False) -> int:
        """One witness pass, on the main thread (so no slot, heartbeat or ``budget.json`` ever
        waits for it); then its findings are journaled and pending receipts judged again."""

        self._witness_wanted.clear()
        code = self._witness(reverify=reverify)
        status, digest = witness_status(self.witness_out)
        if code & 1 and not self._witness_code & 1:
            self._incident(None, "witness_error", f"the ledger witness exited {code}")
        self._witness_code = code
        lists = {
            name: sorted(str(team) for team in (status or {}).get(name) or ())
            for name in ("tampered", "broken", "oversized")
        }
        signature = (
            code & 28,
            tuple(lists["tampered"]),
            tuple(lists["broken"]),
            tuple(lists["oversized"]),
        )
        if signature != self._witness_signature:
            self._witness_signature = signature
            self._incident(
                None,
                "witness_findings",
                f"the ledger witness exited {code}: team findings changed",
                bits=code & 28,
                exit_code=code,
                status_sha256=digest,
                at=self._time.time(),
                **lists,
            )
        self._rejudge(code, status)
        return code

    def _default_probe(self, spec: jail.JailSpec) -> probes.ProbeReport:
        stage_root = Path(jail.STAGE_ROOT)
        return probes.run_os_probe(
            spec,
            cli=stage_root / "bin" / f"codex-{self.policy.agents.cli_version}",
            venv=stage_root / "venv",
            policy=self.policy,
        )


def _owed(cause: str, seconds: float, ref: str, segment_id: str | None) -> dict[str, Any]:
    """A credit the journal records as owed before it is granted (so a restart can replay it)."""

    return {"cause": cause, "seconds": float(seconds), "ref": ref, "segment_id": segment_id}


def _activity(receipt: streams.SessionReceipt, code: int) -> str:
    """``working`` when the session used a tool; ``idle`` only for a clean, unstalled ``success``
    that is not ``is_error`` (M1); ``neutral`` otherwise."""

    if receipt.tool_names:
        return "working"
    if code == 0 and receipt.subtype == "success" and receipt.stalls == 0 and not receipt.is_error:
        return "idle"
    return "neutral"


def _witness_signature(payload: Mapping[str, Any]) -> tuple:
    return (
        payload.get("bits", 0),
        tuple(payload.get("tampered") or ()),
        tuple(payload.get("broken") or ()),
        tuple(payload.get("oversized") or ()),
    )


def _halted_sessions(records: Sequence[journal.Record]) -> dict[tuple[str, str], Mapping[str, Any]]:
    """``(team, segment) -> {segment_id, last_event}`` for the sessions an organizer-bug halt
    killed."""

    sessions: dict[tuple[str, str], Mapping[str, Any]] = {}
    for record in records:
        payload = record.payload
        if record.event_type != journal.INCIDENT or payload.get("kind") != "runner_halt":
            continue
        if not payload.get("organizer_bug"):
            continue
        for team, session in (payload.get("sessions") or {}).items():
            if isinstance(session, Mapping) and session.get("segment_id"):
                sessions[(team, session["segment_id"])] = session
    return sessions


def _next_event(handle: Any, wait: float) -> object:
    """One event, ``None`` when ``wait`` seconds pass without one, or ``_ENDED``."""

    events = handle.events(heartbeat=wait)
    try:
        return next(events, _ENDED)
    finally:
        events.close()


def receipt_fields(
    data: bytes,
) -> tuple[str | None, Mapping[str, Any] | None, Mapping[str, Any] | None, str]:
    """The candidate a receipt names and its ledger begin and end, or ``None`` and why. Its
    metrics are never read."""

    try:
        body = _strict_json(data)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        return None, None, None, f"the receipt is not strict JSON: {error}"
    if not isinstance(body, dict) or body.get("schema") != kit.SUBMISSION_SCHEMA:
        return None, None, None, f"the receipt is not an object of schema {kit.SUBMISSION_SCHEMA}"
    candidate = body.get("candidate_sha")
    if not isinstance(candidate, str) or not _SHA.fullmatch(candidate):
        return None, None, None, "the receipt names no candidate sha256"
    begin, end = body.get("ledger_begin"), body.get("ledger_end")
    if _ref(begin) is None or _ref(end) is None:
        return None, None, None, "the receipt names no ledger begin and end (sequence, digest)"
    return (
        candidate,
        {"sequence": begin["sequence"], "digest": begin["digest"]},
        {"sequence": end["sequence"], "digest": end["digest"]},
        "",
    )


_receipt_fields = receipt_fields  # the private name, kept for its callers


def _ram_hold(policy: Policy) -> str | None:
    try:
        available = probes.mem_available_bytes()
    except (OSError, ValueError) as error:
        return f"MemAvailable cannot be read: {error}"
    need = policy.host.min_available_ram_gb * GIB
    if available < need:
        return f"MemAvailable {available / GIB:.1f} GiB < {policy.host.min_available_ram_gb:g}"
    return None


# --------------------------------------------------------------------------------------------------
# status, pause, repair, close


def clock_path(root: Path, team: str, loop: int = 0) -> Path:
    """A team's clock file: the round's, or re-thesis loop ``loop``'s own (credited) clock."""

    name = f"{team}.json" if not loop else f"{team}.loop-{int(loop)}.json"
    return Path(root) / "clocks" / name


def round_status(
    journal_path: Path, root: Path, round_id: str, *, policy: Policy = POLICY, now: float
) -> pd.DataFrame:
    """One row per team, from the journal and the clock files (``peek``: nothing is written)."""

    views = round_views(journal.read(journal_path), round_id)
    rows = []
    for name, view in sorted(views.items()):
        charged = credited = 0.0
        remaining: float | None = None
        path = clock_path(root, name)
        if path.exists():
            account = budget_clock.BudgetClock.load(path, policy=policy)
            charged = math.fsum(segment.charged_s for segment in account.segments)
            credited = math.fsum(segment.credited_s for segment in account.segments)
            credited += math.fsum(credit.total_s for credit in account.credits)
            remaining = float(account.peek(now)["remaining_seconds"])
        for loop in range(1, view.loop + 1):  # re-thesis loops: their own clocks, credited
            path = clock_path(root, name, loop)
            if path.exists():
                account = budget_clock.BudgetClock.load(path, policy=policy)
                credited += math.fsum(segment.charged_s for segment in account.segments)
                if loop == view.loop:
                    remaining = float(account.peek(now)["remaining_seconds"])
        retry = "" if view.retry_at is None else budget_clock.format_utc(view.retry_at)
        rows.append(
            {
                "team": name,
                "state": view.state.value,
                "segments": view.segments,
                "charged_s": round(charged, 3),
                "credited_s": round(credited, 3),
                "remaining_s": None if remaining is None else round(remaining, 3),
                "submissions": view.submissions,
                "pending": len(view.pending),
                "last_candidate": (view.last_candidate or "")[:12],
                "faults": view.faults,
                "parked": view.parked,
                "retry_at": retry,
                "idle_resumes": view.idle_resumes,
                "closed_reason": view.closed_reason or "",
                "loop": view.loop,
            }
        )
    return pd.DataFrame(rows)


def pause_round(journal_path: Path, round_id: str, *, quote: str, pause: bool = True) -> None:
    """Journal the user's pause (or un-pause) of ``round_id`` with their words, verbatim: launch
    nothing new; running sessions continue."""

    records = journal.read(journal_path)
    if round_opened(records, round_id) is None:
        raise RoundRefused(f"round {round_id} was never opened")
    journal.append(
        journal_path,
        journal.USER_DECISION,
        {"quote": quote, "decision": {"action": PAUSE if pause else UNPAUSE, "round_id": round_id}},
    )


def grant_repair(
    journal_path: Path,
    round_id: str,
    team: str,
    *,
    reason: str,
    action: str = FRESH_SESSION,
    receipt_sha256: str | None = None,
    counts: bool | None = None,
    segment_id: str | None = None,
    seconds: float | None = None,
) -> Mapping[str, Any]:
    """Journal the orchestrator's repair for ``team`` (``repair_granted``, ``reason`` verbatim):

    - ``fresh_session``: drop the team's established session (its next segment starts a new one),
      clear its faults and un-park it;
    - ``unpark``: un-park it, the session kept (after HOME tampering, say);
    - ``settle_receipt``: settle a pending receipt (``receipt_sha256``) as ``counts`` -- journaled
      as the repair and as the receipt's final ``submission_received`` (``rejudged_of``). Refused
      while a runner runs, so no runner judges it at the same time;
    - ``organizer_bug``: credit ``seconds`` of ``segment_id`` as ``organizer_bug`` (the policy's
      bonus with it) -- the hand adjudication of an OOM kill the evidence could not settle. The
      runner grants it (``owed_credit``) while it runs, or when the round is run again.

    A running runner honours a ``fresh_session`` or ``unpark`` before the team's next launch."""

    if action not in REPAIR_ACTIONS:
        raise RoundError(f"the repair actions are {REPAIR_ACTIONS}, not {action!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise RoundError("a repair needs a reason")
    records = journal.read(journal_path)
    opened = round_opened(records, round_id)
    if opened is None:
        raise RoundRefused(f"round {round_id} was never opened")
    if team not in opened.get("teams", ()):
        raise RoundRefused(f"{team} is not a team of round {round_id}")
    if round_is_closed(records, round_id):
        raise RoundRefused(f"round {round_id} is closed")
    payload: dict[str, Any] = {"round_id": round_id, "team": team, "action": action}
    if action == SETTLE_RECEIPT:
        if not isinstance(counts, bool):
            raise RoundError("settling a receipt needs its verdict: counts true or false")
        with _runner_lock(journal_path, "settling a receipt"):
            records = journal.read(journal_path)
            pending = round_views(records, round_id)[team].pending
            entry = next((e for e in pending if e["receipt_sha256"] == receipt_sha256), None)
            if entry is None:
                raise RoundRefused(f"{team} has no pending receipt {receipt_sha256!r}")
            payload.update(receipt_sha256=receipt_sha256, counts=counts, reason=reason)
            journal.append(journal_path, "repair_granted", payload)
            journal.append(
                journal_path,
                "submission_received",
                {
                    "round_id": round_id,
                    "team": team,
                    **entry,
                    "rejudged_of": receipt_sha256,
                    "confirmed": None,
                    "counts": counts,
                    "settled": True,
                    "detail": _clip(f"settled by the orchestrator: {reason}"),
                },
            )
        return payload
    if action == ORGANIZER_BUG_REPAIR:
        ended = [
            r.payload
            for r in round_records(records, round_id)
            if r.event_type == "segment_ended"
            and r.payload.get("team") == team
            and r.payload.get("segment_id") == segment_id
        ]
        if not ended or not isinstance(ended[-1].get("segment"), Mapping):
            raise RoundRefused(f"{team} has no ended segment {segment_id!r} in round {round_id}")
        charged = float(ended[-1]["segment"].get("charged_s") or 0.0)
        if isinstance(seconds, bool) or not isinstance(seconds, int | float):
            raise RoundError("an organizer_bug repair needs the seconds to credit")
        if not math.isfinite(seconds) or not 0 <= seconds <= charged:
            raise RoundError(f"seconds must lie in [0, {charged}] (what segment charged)")
        ref = f"{round_id}/{team}/{segment_id}/organizer_bug"
        if any(
            r.event_type in ("credit_granted", "repair_granted")
            and ref in json.dumps(r.payload, sort_keys=True)
            for r in round_records(records, round_id)
        ):
            raise RoundRefused(f"segment {segment_id} already has its organizer_bug credit")
        payload.update(
            segment_id=segment_id,
            seconds=float(seconds),
            reason=reason,
            owed_credit=_owed(budget_clock.ORGANIZER_BUG, float(seconds), ref, segment_id),
        )
        journal.append(journal_path, "repair_granted", payload)
        return payload
    payload["reason"] = reason
    journal.append(journal_path, "repair_granted", payload)
    return payload


WITNESS_TEAM_BITS = {"tampered": 4, "broken": 8, "oversized": 16}  # the witness CLI's exit bits


def team_findings(code: int, status: Mapping[str, Any] | None) -> set[str]:
    """The teams this pass flags on their own side: listed under ``tampered``, ``broken`` or
    ``oversized`` in ``status.json``, each list only when its exit bit is set (so a stale status
    left by a pass that failed never names anyone)."""

    if not isinstance(status, Mapping):
        return set()
    return {
        str(team)
        for name, bit in WITNESS_TEAM_BITS.items()
        if code & bit
        for team in (status.get(name) or ())
    }


def judge_receipt(
    entry: Mapping[str, Any],
    team: str,
    *,
    witness_out: Path,
    complete: set[str],
    findings: set[str] | None = None,
) -> tuple[bool | None, bool, str] | None:
    """The final verdict on a pending receipt as ``(confirmed, counts, why)``, or ``None`` while
    it must wait. Confirmed whenever the witness copy shows its evaluation; refuted when the pass
    took the team's ledger in full (``complete``); and, at close (``findings``: the teams the
    witness flags tampered, broken or oversized), refuted as team-caused when the team's own
    ledger is what stands in the way (N3)."""

    verdict, why = witnessed_candidate(
        witness_copy(witness_out, team),
        entry["candidate_sha"],
        begin=entry.get("ledger_begin"),
        end=entry.get("ledger_end"),
        expected=entry.get("expected"),
    )
    if verdict is True:
        return True, True, why
    if verdict is False and team in complete:
        return False, False, why
    if findings is not None and team in findings:
        return False, False, f"team-caused: the witness flags the team's own ledger ({why})"
    return None


def close_round(
    journal_path: Path,
    round_id: str,
    *,
    now: float,
    witness: Callable[..., int] | None = None,
    witness_out: Path | None = None,
) -> Mapping[str, Any]:
    """Complete the round: refused while a runner runs, a session is open, or any team is not
    CLOSED (a parked team is repaired and run again, never closed out). A final witness pass
    (``--once --reverify``) judges every pending receipt first: confirmed, refuted, or -- when
    the team's own ledger is flagged tampered, broken or oversized -- refuted as team-caused. A
    receipt still pending then waits on the organizer's side, and the refusal names the command
    that settles it (``repair --action settle_receipt``)."""

    with _runner_lock(journal_path, "closing the round"):
        records = journal.read(journal_path)
        if round_opened(records, round_id) is None:
            raise RoundRefused(f"round {round_id} was never opened")
        if round_is_closed(records, round_id):
            raise RoundRefused(f"round {round_id} is already closed")
        views = round_views(records, round_id)
        unfinished = {
            name: view.state.value
            for name, view in sorted(views.items())
            if view.state is not TeamState.CLOSED or view.open_segment is not None
        }
        if unfinished:
            raise RoundRefused(f"round {round_id} has teams that are not CLOSED: {unfinished}")
        opened = round_opened(records, round_id) or {}
        if opened.get("kind") == THESIS_KIND and not _registry_settled(records, round_id):
            raise RoundRefused(
                f"thesis round {round_id} has no frozen registry after its last step or "
                f"registration: run `top40v9_round.py thesis-review --round {round_id}` until it "
                "freezes"
            )
        if witness is not None and witness_out is not None:
            code = witness(reverify=True)
            status, _ = witness_status(witness_out)
            complete = fully_witnessed(code, status)
            findings = team_findings(code, status)
            for name, view in sorted(views.items()):
                for entry in view.pending:
                    judged = judge_receipt(
                        entry, name, witness_out=witness_out, complete=complete, findings=findings
                    )
                    if judged is None:
                        continue
                    confirmed, counts, why = judged
                    journal.append(
                        journal_path,
                        "submission_received",
                        {
                            "round_id": round_id,
                            "team": name,
                            **entry,
                            "rejudged_of": entry["receipt_sha256"],
                            "confirmed": confirmed,
                            "counts": counts,
                            "detail": _clip(why),
                            "witness_exit": code,
                            "at_close": True,
                            "team_caused": why.startswith("team-caused"),
                        },
                    )
            views = round_views(journal.read(journal_path), round_id)
        pending = {
            name: [entry["receipt_sha256"] for entry in view.pending]
            for name, view in sorted(views.items())
            if view.pending
        }
        if pending:
            raise RoundRefused(
                f"round {round_id} has receipts the witness cannot judge on the organizer's side: "
                f"{pending}; once the cause is known, settle each with `top40v9_round.py repair "
                f"--round {round_id} --team <team> --action settle_receipt --receipt <sha256> "
                '--counts true|false --reason "<why>"`'
            )
        if witness is None or witness_out is None:
            raise RoundRefused("closing requires a final host witness and its evidence root")
        if code != 0 or set(views) - complete:
            raise RoundRefused(
                f"round {round_id} final host witness is incomplete (exit {code}); "
                "repair the organizer witness and rerun close before pricing trial counts"
            )
        payload = {
            "round_id": round_id,
            "states": {name: view.state.value for name, view in sorted(views.items())},
            "closed_reasons": {name: view.closed_reason for name, view in sorted(views.items())},
            "submissions": {name: view.last_candidate for name, view in sorted(views.items())},
            "closed_utc": budget_clock.format_utc(now),
        }
        journal.append(journal_path, "round_closed", payload)
        return payload


def open_segments(records: Sequence[journal.Record]) -> list[tuple[str, str, str]]:
    """``(round, team, segment)`` for every launch in the journal with no end after it."""

    opened: dict[tuple[str, str], str] = {}
    for record in records:
        payload = record.payload
        key = (str(payload.get("round_id")), str(payload.get("team")))
        if record.event_type == "segment_launched":
            opened[key] = str(payload.get("segment_id"))
        elif record.event_type == "segment_ended":
            opened.pop(key, None)
    return [(round_id, team, segment) for (round_id, team), segment in sorted(opened.items())]


# --------------------------------------------------------------------------------------------------
# the replace step (workspace.replace_stages behind the round's guard)


class ReplaceError(RoundError):
    """The replace step could not complete; no stage was left changed."""


def system_live_jails() -> tuple[str, ...]:
    """Every active ``top40v9-*`` scope of the user manager: a jail, a probe or a spike running.
    A check that cannot be made refuses (fail closed)."""

    try:
        done = subprocess.run(  # noqa: S603 - fixed argv
            ["systemctl", "--user", "list-units", "--type=scope", "--state=active", "--no-legend",
             "--plain", "top40v9-*"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env={"PATH": "/usr/bin:/bin", **jail.host_plumbing_env()},
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RoundRefused(f"cannot list the live jails: {error}") from None
    if done.returncode != 0:
        raise RoundRefused(f"cannot list the live jails: {done.stderr.strip()[-300:]}")
    return tuple(line.split()[0] for line in done.stdout.splitlines() if line.strip())


def replace_stages(
    stage_map: Path,
    *,
    kit_manifest: Path,
    mount_root: Path,
    journal_path: Path,
    reason: str,
    policy: Policy = POLICY,
    now: float | None = None,
    live_jails: Callable[[], Sequence[str]] = system_live_jails,
) -> dict[str, Any]:
    """Swap every stage's kit and IS mount for the reference kit and ``mount_root``, all or none
    (``workspace.replace_stages``), behind the guard that no session is live (I8):

    - the journal belongs to the stage map: real teams with the tournament journal, rehearsal
      teams with another one;
    - no runner holds this journal or any other journal in use;
    - the journal shows no session open;
    - no ``top40v9-*`` jail scope is live on the host.

    The guard runs before the build and again just before the swap (``workspace.replace_stages``
    takes it as a required argument). The swap is journaled as ``repair_granted`` (``phase:
    started``: old and new ids, ``reason``, a ``replace_id``) before it happens, and again once
    every stage holds the new kit and mount (``phase: completed``); a swap rolled back is an
    ``incident`` (``replace_rolled_back``). A start with neither is an interrupted replace, which
    the next ``run`` repairs before anything else (:func:`finish_interrupted_replace`).
    """

    if not isinstance(reason, str) or not reason.strip():
        raise ReplaceError("a replace needs a reason")
    stamp = budget_clock.format_utc(time.time() if now is None else now)
    kind = team_kind(workspace.load_stages(stage_map), policy)
    if (kind == REAL) != _is_real_journal(journal_path):
        raise RoundRefused(
            f"{journal_path} is not the journal of {stage_map}: real teams' stages are replaced "
            "only under the tournament journal, rehearsal stages only under their own"
        )
    with _runner_lock(journal_path, "replacing kits"):

        def guard() -> None:
            others = {
                os.path.realpath(path): Path(path)
                for path in (probes.JOURNAL, REHEARSAL_JOURNAL)
                if Path(path).exists() and os.path.realpath(path) != os.path.realpath(journal_path)
            }
            busy = [str(path) for path in others.values() if runner_active(path)]
            if busy:
                raise RoundRefused(
                    f"a round runner holds {busy}: no stage is replaced while one runs"
                )
            live = open_segments(journal.read(journal_path))
            if live:
                raise RoundRefused(
                    f"sessions are open in the journal: {live}; a stage's kit is never replaced "
                    "under a live session (run the round runner to recover them first)"
                )
            jails = tuple(live_jails())
            if jails:
                raise RoundRefused(f"jails are live on this host: {list(jails)}")

        replace_id = uuid.uuid4().hex

        def before_swap(plan: Mapping[str, object]) -> None:
            journal.append(
                journal_path,
                "repair_granted",
                {
                    "action": REPLACE_STAGES,
                    "phase": "started",
                    "replace_id": replace_id,
                    "reason": reason,
                    **plan,
                    "granted_utc": stamp,
                },
            )

        def on_rollback(error: BaseException) -> None:
            journal.append(
                journal_path,
                journal.INCIDENT,
                {
                    "kind": "replace_rolled_back",
                    "replace_id": replace_id,
                    "detail": _clip(f"{type(error).__name__}: {error}"),
                },
            )

        result = workspace.replace_stages(
            stage_map,
            kit_manifest=kit_manifest,
            mount_root=mount_root,
            policy=policy,
            guard=guard,
            before_swap=before_swap,
            on_rollback=on_rollback,
        )
        journal.append(
            journal_path,
            "repair_granted",
            {
                "action": REPLACE_STAGES,
                "phase": "completed",
                "replace_id": replace_id,
                "reason": reason,
                "stages": result.stages,
                "kit_sha256": result.kit_sha256,
                "mount_id": result.mount_id,
                "completed_utc": budget_clock.format_utc(time.time() if now is None else now),
            },
        )
        return dataclasses.asdict(result)


def interrupted_replace(records: Sequence[journal.Record]) -> Mapping[str, Any] | None:
    """The latest replace journaled as started (``repair_granted``, ``phase: started``) that has
    no completion, no rollback and no recovery after it: an interrupted replace, or ``None``."""

    latest: Mapping[str, Any] | None = None
    for record in records:
        payload = record.payload
        if record.event_type == "repair_granted" and payload.get("action") == REPLACE_STAGES:
            if payload.get("phase") == "started":
                latest = payload
            elif latest is not None and payload.get("replace_id") == latest.get("replace_id"):
                latest = None  # completed
        elif (
            record.event_type == journal.INCIDENT
            and latest is not None
            and payload.get("replace_id") == latest.get("replace_id")
            and (
                payload.get("kind") == "replace_rolled_back"
                or (payload.get("kind") == "replace_interrupted" and payload.get("consistent"))
            )
        ):
            latest = None
    return latest


def finish_interrupted_replace(
    journal_path: Path, stages: Mapping[str, workspace.TeamStage]
) -> Mapping[str, Any] | None:
    """Before anything else a ``run`` does (under its lock): when the journal shows a replace
    started and never completed or rolled back, ``workspace.repair_interrupted_replace`` runs on
    every stage, and the outcome is an ``incident`` (``replace_interrupted``). Stages that then
    agree (:func:`stage_identity`) let the run go on; stages left mixed -- some swapped, some not
    -- refuse it until the replace step is run again (it converges: a stage that already holds
    the target builds nothing). Returns the incident, or ``None`` when nothing was interrupted."""

    started = interrupted_replace(journal.read(journal_path))
    if started is None:
        return None
    errors: dict[str, str] = {}
    for team, stage in sorted(stages.items()):
        try:
            workspace.repair_interrupted_replace(stage)
        except OSError as error:
            errors[team] = _clip(f"{type(error).__name__}: {error}", 500)
    problem = None
    identity = None
    try:
        identity = stage_identity(stages)
    except RoundRefused as error:
        problem = str(error)
    payload: dict[str, Any] = {
        "kind": "replace_interrupted",
        "replace_id": started.get("replace_id"),
        "detail": _clip(
            problem or "the stages agree again after repair_interrupted_replace: the run goes on"
        ),
        "consistent": problem is None and not errors,
        "errors": errors,
        "identity": None
        if identity is None
        else {"kit_sha256": identity[0], "mount_id": identity[1]},
    }
    journal.append(journal_path, journal.INCIDENT, payload)
    if not payload["consistent"]:
        raise RoundRefused(
            f"an interrupted replace ({started.get('replace_id')}) left the stages mixed: "
            f"{payload['detail']}; run the replace step (round.replace_stages) again -- it "
            "converges -- before the round"
        )
    return payload


# --------------------------------------------------------------------------------------------------
# the collision review step (Task 29b)

REVIEWER_MODULE = "crypto_trade.tournament.v9.critic"  # Task 31's production reviewer, lazily
REVIEWER_NAME = "review_session"  # the one name it is imported by


class ReviewUndecided(Exception):  # noqa: N818 - a stop, not a failure
    """The reviewers split on pairs the orchestrator has not ruled on: nothing was journaled.
    ``pairs`` holds each pair with both reviewers' verdicts."""

    def __init__(self, message: str, pairs: Sequence[Mapping[str, Any]]):
        super().__init__(message)
        self.pairs = list(pairs)


@dataclasses.dataclass(frozen=True)
class ThesisReviewOutcome:
    """What one ``thesis_review`` call did: ``resolved`` a step, ``completed`` an interrupted one,
    or ``frozen`` the registry; and each team's standing after it."""

    round_id: str
    action: Literal["resolved", "completed", "frozen"]
    step: int | None
    seated: tuple[str, ...] = ()
    displaced: tuple[str, ...] = ()  # each holds a directive: its re-thesis is queued
    unresolved: tuple[str, ...] = ()  # loops spent: it proceeds flagged (R-STUCK-THESIS)
    frozen: bool = False
    held: tuple[str, ...] = ()  # parked in their loop: set aside, never losing a loop


def production_review(policy: Policy = POLICY) -> Callable[[str], str]:
    """The production collision reviewer, imported lazily: ``critic.review_session`` (Task 31),
    and that name only -- the contract of ``registry.run_collision_review`` (one fresh, no-tool
    session of the pinned CLI per call). Refused while it is not there."""

    try:
        module = importlib.import_module(REVIEWER_MODULE)
    except Exception as error:  # absent, or not importable: never a fallback reviewer
        raise RoundRefused(
            f"the production collision reviewer is not available ({REVIEWER_MODULE} does not "
            f"import: {type(error).__name__}: {_clip(error, 200)}); it is Task 31's critic. "
            "--fake-review FILE serves tests and the rehearsal only"
        ) from None
    session = getattr(module, REVIEWER_NAME, None)
    if callable(session) and not isinstance(session, type):
        return session
    raise RoundRefused(
        f"{REVIEWER_MODULE} has no {REVIEWER_NAME}: the production collision reviewer is not "
        "available"
    )


class LazyReview:
    """``production_review``, resolved at the first call only: a step that asks no reviewer needs
    none."""

    def __init__(self, policy: Policy = POLICY):
        self.policy = policy
        self._review: Callable[[str], str] | None = None

    def __call__(self, prompt: str) -> str:
        if self._review is None:
            self._review = production_review(self.policy)
        return self._review(prompt)


class FakeReview:
    """A scripted collision reviewer, **for tests and the rehearsal only** (the CLI refuses it on
    the tournament journal). ``path`` holds JSON ``{"collide": {"1": bool, "2": bool}, "reason":
    text}``: each seat judges every listed pair the same way. Called directly, seats alternate
    1, 2 in call order, as ``registry.run_collision_review`` calls them; behind the stored replies
    (``_StoredReplies.wrap``) the store names each call's seat (``seat_call``), so a seat whose
    reply is reused from the store never shifts the next one (polish fix round 1, M1)."""

    def __init__(self, path: Path):
        try:
            body = _strict_json(Path(path).read_bytes())
            collide = body["collide"]  # type: ignore[index]
            self.collide = {seat: collide[str(seat)] for seat in registry.SEATS}
            self.reason = str(body.get("reason") or "scripted reviewer")  # type: ignore[union-attr]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise RoundError(f"--fake-review {path}: {error}") from None
        if not all(isinstance(value, bool) for value in self.collide.values()):
            raise RoundError(f"--fake-review {path}: collide is a boolean per seat")
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        seat = registry.SEATS[self.calls % len(registry.SEATS)]
        return self.seat_call(seat, prompt)

    def seat_call(self, seat: int, prompt: str) -> str:
        """Seat ``seat``'s reply to ``prompt``."""

        self.calls += 1
        listed = prompt.split("## Pairs to judge", 1)[-1]
        pairs = re.findall(r"^- (T\d+) and (T\d+)$", listed, flags=re.MULTILINE)
        return json.dumps(
            [
                {"a": a, "b": b, "collide": self.collide[seat], "reason": self.reason}
                for a, b in pairs
            ]
        )


class _StoredReplies:
    """The reviewers' replies of one review step, kept organizer-private until the step resolves:
    a step stopped on a disagreement is ruled on over the same replies, never asked again. Replies
    are kept in call order -- seat 1, then seat 2 -- each with its prompt's digest: two seats can
    be shown the same prompt (the label shuffles agree), and each is still its own call."""

    def __init__(self, path: Path):
        self.path = path
        raw = _read_private(path)
        body = _strict_json(raw) if raw is not None else {}
        replies = body.get("replies") if isinstance(body, dict) else None
        self.replies: list[list[str]] = [
            [str(item[0]), str(item[1])]
            for item in (replies if isinstance(replies, list) else [])
            if isinstance(item, list) and len(item) == 2
        ]
        self._next = 0
        self._calling: int | None = None  # the call whose review is in flight (it raised if kept)

    def wrap(self, review: Callable[[str], str]) -> Callable[[str], str]:
        """``review`` behind the store: a call whose prompt the store holds a reply for at its
        place is served from the store; every other is asked. A reviewer with ``seat_call`` is
        told each call's seat -- its place in the step, seat 1 then seat 2 -- so a reused reply
        never shifts the seats of the calls after it."""

        seat_call = getattr(review, "seat_call", None)

        def call(prompt: str) -> str:
            key = _sha256(prompt.encode("utf-8"))
            index, self._next = self._next, self._next + 1
            if index < len(self.replies) and self.replies[index][0] == key:
                return self.replies[index][1]
            self._calling = index
            if callable(seat_call):
                reply = seat_call(registry.SEATS[index % len(registry.SEATS)], prompt)
            else:
                reply = review(prompt)
            self._calling = None
            del self.replies[index:]
            self.replies.append([key, reply])
            _write_private(self.path, json.dumps({"replies": self.replies}).encode("utf-8"))
            return reply

        return call

    def discard(self) -> None:
        self.replies = []
        self._next = 0
        self.path.unlink(missing_ok=True)

    def drop_failed(self, error: BaseException) -> tuple[int, int | None]:
        """After a failed attempt (``error``), drop exactly the reply that failed, so only its seat
        is asked again (polish fix round 1, M7): the call whose review raised (a failed session),
        or the seat whose reply did not parse (``registry.ReplyParseError`` names it). Every other
        reply stays -- a seat is asked only after the reply before it parses, so the earlier
        replies are valid -- and a failure that is neither (a prompt that could not be built,
        anything after the replies parsed) drops nothing. Returns (replies kept, the failed
        call's seat number, or None)."""

        calling, self._calling = self._calling, None
        self._next = 0
        if calling is not None:
            failed = calling
        elif isinstance(error, registry.ReplyParseError):
            failed = registry.SEATS.index(error.seat)
        else:
            return len(self.replies), None
        del self.replies[failed:]
        if self.replies:
            _write_private(self.path, json.dumps({"replies": self.replies}).encode("utf-8"))
        else:
            self.path.unlink(missing_ok=True)
        return len(self.replies), failed + 1


def _strip(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A registry payload as the registry built it: the runner's own keys removed."""

    return {key: value for key, value in payload.items() if key not in RUNNER_KEYS}


def _registry_before(
    records: Sequence[journal.Record], round_id: str, policy: Policy
) -> registry.Registry:
    """The registry a round starts from: the last ``registry_frozen`` of an earlier round, opened
    for a new round; or an empty one."""

    frozen = None
    for record in records:
        payload = record.payload
        if record.event_type == "round_opened" and payload.get("round_id") == round_id:
            break
        if record.event_type == "registry_frozen":
            frozen = payload
    try:
        if frozen is None:
            return registry.Registry(policy=policy)
        return registry.Registry.from_payload(_strip(frozen), policy).open_round()
    except registry.RegistryError as error:
        raise RoundRefused(f"the earlier registry does not rebuild: {error}") from None


def _reopened(view: TeamView, done_baseline: str | None, loop: int) -> dict[str, Any]:
    """A displaced team's state once its directive is issued: queued for its re-thesis loop (held
    if it is parked), its idle count and faults reset, its DONE marker taken as the new baseline."""

    return {
        "state": (TeamState.FAULT if view.parked else TeamState.QUEUED).value,
        "idle_resumes": 0,
        "faults": view.faults if view.parked else 0,
        "config_faults": view.config_faults,
        "parked": view.parked,
        "retry_at": None,
        "bug_episode": view.bug_episode,
        "repairs": view.repairs,
        "tampers": view.tampers,
        "closed_reason": None,
        "session_id": view.session_id,
        "done_baseline": done_baseline,
        "seen_thesis": view.seen_thesis,
        "loop": loop,
    }


def _issue_directives(
    journal_path: Path,
    round_id: str,
    step: int,
    directives: Sequence[Mapping[str, Any]],
    stages: Mapping[str, workspace.TeamStage],
    policy: Policy,
) -> None:
    """Journal each ``directive_issued``, its team's re-thesis loop queued with it (``after``)."""

    views = round_views(journal.read(journal_path), round_id)
    for directive in directives:
        team = str(directive["team"])
        stage = stages[team]
        done = _lane_digest(stage.lane, kit.OUTBOX, kit.DONE)
        journal.append(
            journal_path,
            "directive_issued",
            {
                "round_id": round_id,
                "step": step,
                **directive,
                "rethesis_seconds": float(policy.budget.rethesis_minutes * 60),
                "credited": True,  # its own clock: the round's charged budget never pays it
                "after": _reopened(views[team], done, int(directive["loop"])),
            },
        )


def _publish_statuses(
    journal_path: Path,
    round_id: str,
    book: registry.Registry,
    displaced: Mapping[str, Mapping[str, Any]],
    texts: Mapping[str, str],
    stages: Mapping[str, workspace.TeamStage],
    *,
    now: float,
    policy: Policy,
    refused: Mapping[str, Mapping[str, Any]] = {},  # noqa: B006 - read only
) -> None:
    """Every team's ``THESIS-STATUS.json`` after a step: seated, displaced (with its directive),
    fallen back, flagged, or unregistered. A file that cannot be written is an ``incident``."""

    for team, stage in sorted(stages.items()):
        entry = book.entries.get(team)
        moved = displaced.get(team)
        if moved is not None and moved.get("unresolved_collision"):
            status = thesis_status(
                round_id, "unresolved_collision", now=now, body=entry.thesis if entry else None,
                loop=int(moved.get("loop") or 0),
                detail="its re-thesis loops are spent: it proceeds with this thesis, flagged",
                policy=policy,
            )  # fmt: skip
        elif moved is not None:
            fallback = bool(moved.get("fallback"))
            body = entry.thesis if fallback and entry else refused.get(team)
            status = thesis_status(
                round_id, "fallback" if fallback else "displaced", now=now, body=body,
                loop=int(moved.get("loop") or 0), directive=texts.get(team),
                detail=(
                    "the new thesis was not seated; the standing one stays in force"
                    if fallback
                    else "not seated: register a new thesis in the credited re-thesis"
                ),
                policy=policy,
            )  # fmt: skip
        elif entry is None:
            status = thesis_status(
                round_id, "unregistered", now=now, detail="no thesis is registered",
                policy=policy,
            )  # fmt: skip
        else:
            status = thesis_status(
                round_id, entry.status, now=now, body=entry.thesis, loop=entry.loops,
                detail="in force" if entry.status == "seated" else "in force, flagged",
                policy=policy,
            )  # fmt: skip
        try:
            publish_thesis_status(stage, status, stages, policy)
        except (LaneFileError, ValueError) as error:
            journal.append(
                journal_path,
                journal.INCIDENT,
                {
                    "round_id": round_id,
                    "team": team,
                    "kind": "feedback_refused",
                    "detail": _clip(error),
                    "file": kit.THESIS_STATUS,
                },
            )


def _displacements(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(item["team"]): dict(item) for item in payload.get("displaced") or ()}


def _directive_of(item: Mapping[str, Any], policy: Policy) -> dict[str, Any]:
    displacement = registry.Displacement(
        team=str(item["team"]),
        family=str(item["family"]),
        reason=item["reason"],
        by=tuple(item["by"]),
        taken_families=tuple(item["taken_families"]),
        fallback=bool(item["fallback"]),
        loop=item["loop"],
        unresolved=bool(item["unresolved_collision"]),
    )
    return registry.directive_payload(displacement, policy=policy)


def _registry_settled(records: Sequence[journal.Record], round_id: str) -> bool:
    """A thesis round's registry is frozen after its last step and its last on-time
    registration."""

    last: dict[str, int] = {}
    for index, record in enumerate(round_records(records, round_id)):
        kind = record.event_type
        if kind == "thesis_registered" and not record.payload.get("on_time"):
            continue
        if kind in ("collision_resolved", "registry_frozen", "thesis_registered"):
            last[kind] = index
    frozen = last.get("registry_frozen", -1)
    return frozen >= 0 and frozen > max(
        last.get("collision_resolved", -1), last.get("thesis_registered", -1)
    )


def _registration_windows(records: Sequence[journal.Record], round_id: str) -> dict[str, int]:
    """Where each team's registration window starts (N1, R-THESIS-REVIEW-PARKED): the index of its
    own last review -- the last ``collision_resolved`` that did not hold it -- or of the last
    ``registry_frozen``, whichever is later. A team never reviewed has no entry (the window is the
    whole round)."""

    opened = round_opened(records, round_id) or {}
    teams = [str(team) for team in opened.get("teams") or ()]
    start: dict[str, int] = {}
    for index, record in enumerate(records):
        if record.payload.get("round_id") != round_id:
            continue
        if record.event_type == "registry_frozen":
            start.update(dict.fromkeys(teams, index))
        elif record.event_type == "collision_resolved":
            held = set(record.payload.get("held") or ())
            start.update({team: index for team in teams if team not in held})
    return start


def _without(book: registry.Registry, held: Collection[str]) -> registry.Registry:
    """``book`` without the ``held`` teams' entries: the field a step reviews."""

    entries = {team: entry for team, entry in book.entries.items() if team not in held}
    return registry.Registry(entries, book.policy, book.cache)


def _with(
    work: registry.Registry, book: registry.Registry, held: Collection[str]
) -> registry.Registry:
    """``work`` after a step, the ``held`` teams' entries put back as they were."""

    entries = {**work.entries, **{team: book.entries[team] for team in held}}
    return registry.Registry(entries, book.policy, work.cache)


def _replay_round(
    book: registry.Registry, steps: Sequence[journal.Record], commitment: str
) -> registry.Registry:
    """``Registry.replay`` of a round's steps, one at a time: a step's ``held`` teams (parked in
    their loop) are set aside for it, exactly as the step was resolved."""

    for record in steps:
        held = tuple(record.payload.get("held") or ())
        work = _without(book, held).replay([_strip(record.payload)], commitment=commitment)
        book = _with(work, book, held)
    return book


def _journaled_rulings(
    records: Sequence[journal.Record], round_id: str, step: int
) -> dict[tuple[str, str], dict[str, Any]]:
    """The orchestrator's rulings already journaled for ``step`` -- each ``collision_ruling``
    ``user_decision``, as amended by any later ``amendment`` -- by sorted pair
    (R-RULINGS-BINDING)."""

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        payload = record.payload
        if record.event_type == journal.USER_DECISION:
            decision = payload.get("decision") or {}
        elif record.event_type == journal.AMENDMENT:
            decision = payload  # shared with spec amendments: only action collision_ruling counts
        else:
            continue
        if (
            isinstance(decision, Mapping)
            and decision.get("action") == "collision_ruling"
            and decision.get("round_id") == round_id
            and decision.get("step") == step
        ):
            pair = tuple(sorted(str(slot) for slot in decision.get("pair") or ()))
            found[pair] = {"ruling": decision.get("ruling"), "quote": payload.get("quote")}  # type: ignore[index]
    return found


def _ruling_pairs(rulings: Mapping[str, str] | None, flag: str) -> dict[tuple[str, str], str]:
    pairs: dict[tuple[str, str], str] = {}
    for pair, ruling in sorted((rulings or {}).items()):
        if ruling not in COLLISION_RULINGS:
            raise RoundError(f"{flag} is <slot>/<slot>=keep|displace, not {pair}={ruling}")
        key = tuple(sorted(_split_pair(pair)))
        if key in pairs:
            raise RoundError(f"{flag} names {key[0]}/{key[1]} twice")
        pairs[key] = ruling  # type: ignore[index]
    return pairs


def thesis_review(
    journal_path: Path,
    round_id: str,
    *,
    stages: Mapping[str, workspace.TeamStage],
    review: Callable[[str], str],
    now: float,
    rulings: Mapping[str, str] | None = None,
    quote: str | None = None,
    amendments: Mapping[str, str] | None = None,
    policy: Policy = POLICY,
    salt_dir: Path | None = None,
    prompts_dir: Path | None = None,
) -> ThesisReviewOutcome:
    """One step of a thesis round's collision review (spec §8.2), under the runner's lock:

    1. The registry is rebuilt: the last ``registry_frozen`` of an earlier round, opened, then
       ``Registry.replay`` of this round's ``collision_resolved`` steps, each checked against the
       commitment ``round_opened`` journaled; the stored priority salt must match it too.
    2. A step left half-journaled (directives or the freeze missing) is completed first.
    3. Every team must be CLOSED or parked (R-THESIS-REVIEW-PARKED): a parked team never stalls
       the review. One parked in its re-thesis loop is set aside (``held``): it is not reviewed
       until its loop has run, so it never loses a loop to an organizer fault.
    4. The case is the on-time ``thesis_registered`` theses since the last step or freeze (the
       latest per team) against every thesis in force (``Registry.case``). An empty case freezes
       the registry; a registration after the freeze -- a team repaired late -- gets a review of
       its own against the frozen field, whose incumbents keep their seats
       (R-JOINT-REREGISTRATION).
    5. ``registry.review_case`` asks the two reviewers (``review``); their replies are kept
       organizer-private until the step resolves, so a stop is ruled on over the same replies.
    6. ``rulings`` (``"<slot>/<slot>": keep|displace``, with the orchestrator's ``quote``) settle
       the pairs the reviewers split on. Rulings already journaled for the step are binding
       (R-RULINGS-BINDING): one given again is not journaled again, a contradicting one is
       refused (naming the journaled quote), and only ``amendments`` change one, journaled as an
       ``amendment`` before the step resolves. While a pair is undecided nothing is journaled:
       :class:`ReviewUndecided` names the pairs.
    7. Journaled, in order: each amendment, each new ruling (``user_decision``, the quote
       verbatim), the step (``collision_resolved``, which reveals the salt), each displaced team's
       ``directive_issued`` with its re-thesis loop queued (credited: a clock of its own), and --
       when no team is displaced -- ``registry_frozen``. A team displaced with its loops spent
       proceeds with its flagged thesis (R-STUCK-THESIS): nothing waits for it. Every team's
       ``THESIS-STATUS.json`` is written last.

    ``FakeReview`` is refused on the tournament journal, here as in the CLI."""

    if isinstance(review, FakeReview) and _is_real_journal(journal_path):
        raise RoundRefused(
            "--fake-review serves tests and the rehearsal only, never the tournament journal"
        )
    with _runner_lock(journal_path, "the thesis review"):
        records = journal.read(journal_path)
        opened = round_opened(records, round_id)
        if opened is None:
            raise RoundRefused(f"round {round_id} was never opened")
        if opened.get("kind") != THESIS_KIND:
            raise RoundRefused(
                f"round {round_id} is a {opened.get('kind')} round, not a thesis one"
            )
        if round_is_closed(records, round_id):
            raise RoundRefused(f"round {round_id} is closed")
        if sorted(stages) != sorted(opened.get("teams") or ()):
            raise RoundRefused(f"the stage map is not round {round_id}'s teams")
        mine = round_records(records, round_id)
        commitment = round_commitment(opened)
        salt = priority_salt(journal_path, round_id, commitment, salt_dir=salt_dir)
        steps = [r for r in mine if r.event_type == "collision_resolved"]
        try:
            book = _replay_round(_registry_before(records, round_id, policy), steps, commitment)
        except registry.RegistryError as error:
            raise RoundRefused(f"round {round_id}'s registry does not replay: {error}") from None
        if steps:
            done = _complete_step(journal_path, round_id, records, steps[-1], book, stages,
                                  now=now, policy=policy)  # fmt: skip
            if done is not None:
                return done
        views = round_views(records, round_id)
        unfinished = {
            name: view.state.value
            for name, view in sorted(views.items())
            if (view.state is not TeamState.CLOSED and not view.parked)
            or view.open_segment is not None
        }
        if unfinished:
            raise RoundRefused(
                f"round {round_id} is still running its thesis phase or loops: {unfinished}"
            )
        held = tuple(team for team in book.displaced if views[team].state is not TeamState.CLOSED)
        marks = [
            index
            for index, record in enumerate(records)
            if record.payload.get("round_id") == round_id
            and record.event_type in ("collision_resolved", "registry_frozen")
        ]
        frozen = bool(marks) and records[marks[-1]].event_type == "registry_frozen"
        # N1: each team's own window, from its own last review -- the last step that did not
        # hold it, or a freeze -- so an on-time registration made before an organizer fault
        # parked it survives the hold, and the latest in its window wins.
        window = _registration_windows(records, round_id)
        registrations: dict[str, Any] = {}
        for index, record in enumerate(records):
            payload = record.payload
            team = str(payload.get("team"))
            if (
                record.event_type == "thesis_registered"
                and payload.get("round_id") == round_id
                and payload.get("on_time")
                and team not in held
                and index > window.get(team, -1)
            ):
                registrations[team] = payload["thesis"]
        step = len(steps) + 1
        work = _without(book, held)
        try:
            case = work.case(registrations)
        except registry.RegistryError as error:
            raise RoundRefused(f"the registrations do not make a case: {error}") from None
        if not case.candidates:
            if frozen:
                raise RoundRefused(f"round {round_id}'s registry is frozen; nothing new to review")
            if held:
                raise RoundRefused(
                    f"nothing to review until the parked teams' loops have run: {list(held)}"
                )
            journal.append(
                journal_path, "registry_frozen", {"round_id": round_id, **book.payload()}
            )
            _publish_statuses(journal_path, round_id, book, {}, {}, stages, now=now, policy=policy)
            return ThesisReviewOutcome(round_id, "frozen", None, tuple(book.theses), (),
                                       book.unresolved, True)  # fmt: skip
        key = _sha256(
            json.dumps(
                {
                    "slots": case.slots,
                    "incumbents": sorted(case.incumbents),
                    "standing": sorted(case.standing),
                    "loops": dict(case.loops),
                    "cache": sorted(case.cache),
                },
                sort_keys=True,
            ).encode("utf-8")
        )
        stored = _StoredReplies(
            priority_salt_path(journal_path, round_id, salt_dir).with_name(
                f"{round_id}.review-{step}-{key[:16]}.json"
            )
        )
        attempts = max(1, int(policy.agents.review_attempts))
        for attempt in range(1, attempts + 1):
            try:
                run = registry.review_case(
                    case, salt, review=stored.wrap(review), prompts_dir=prompts_dir
                )
                break
            except RoundRefused:
                raise  # no reviewer at all (the production one absent): nothing to re-ask
            except OSError as error:
                # The organizer's side (a full disk, an unreadable prompt file), never the reply's:
                # asking the reviewers again would only spend sessions. The stored replies stay
                # (each was written whole after its call): the next run reuses them.
                journal.append(
                    journal_path,
                    journal.INCIDENT,
                    {
                        "round_id": round_id,
                        "kind": "review_organizer_fault",
                        "detail": _clip(f"{type(error).__name__}: {error}"),
                        "step": step,
                        "attempt": attempt,
                    },
                )
                raise RoundError(
                    f"the collision review stopped on an organizer-side fault (an incident), not "
                    f"a reply: {type(error).__name__}: {_clip(error, 300)}; fix it and run "
                    "thesis-review again"
                ) from None
            except Exception as error:  # an unparseable or exploding reply, a failed session
                kept, seat = stored.drop_failed(error)  # the failed reply only: asked again
                journal.append(
                    journal_path,
                    journal.INCIDENT,
                    {
                        "round_id": round_id,
                        "kind": "review_reply_refused",
                        "detail": _clip(f"{type(error).__name__}: {error}"),
                        "step": step,
                        "attempt": attempt,
                        "attempts": attempts,
                        "failed_seat": seat,
                        "replies_kept": kept,
                    },
                )
                if attempt == attempts:
                    raise RoundError(
                        f"the collision review failed {attempts} times (each an incident): "
                        f"{_clip(error, 300)}; run thesis-review again"
                    ) from None
        # R-RULINGS-BINDING: what the step already journaled stands; a change is an amendment.
        journaled = _journaled_rulings(records, round_id, step)
        fresh: dict[tuple[str, str], str] = {}
        for pair, ruling in _ruling_pairs(rulings, "--ruling").items():
            standing = journaled.get(pair)
            if standing is None:
                fresh[pair] = ruling
            elif standing["ruling"] != ruling:
                raise RoundRefused(
                    f"the ruling on {pair[0]}/{pair[1]} for step {step} is journaled as "
                    f"{standing['ruling']} ({standing['quote']!r}); rulings are binding: change "
                    "it with --amend-ruling"
                )
        amended: dict[tuple[str, str], str] = {}
        for pair, ruling in _ruling_pairs(amendments, "--amend-ruling").items():
            standing = journaled.get(pair)
            if standing is None:
                raise RoundRefused(
                    f"no ruling on {pair[0]}/{pair[1]} is journaled for step {step}: give it "
                    "with --ruling"
                )
            if standing["ruling"] != ruling:
                amended[pair] = ruling
        if (fresh or amended) and (not isinstance(quote, str) or not quote.strip()):
            raise RoundError("a ruling needs the orchestrator's words, verbatim (--quote)")
        collisions = registry.deterministic_collisions(
            case.theses, case.policy, incumbents=case.settled, off_cap=case.off_cap
        )

        def resolved(verdicts: Sequence[registry.Verdict]) -> registry.Resolution:
            try:
                return registry.resolve(
                    collisions, run.first, run.second, salt, case=case,
                    commitment=commitment, orchestrator=verdicts,
                )  # fmt: skip
            except registry.RegistryError as error:
                raise RoundError(f"the step does not resolve: {error}") from None

        split = {(item.a, item.b) for item in resolved(()).undecided}
        effective = {
            pair: (str(standing["ruling"]), str(standing["quote"]))
            for pair, standing in journaled.items()
            if pair in split  # a journaled ruling binds only a pair still split
        }
        effective.update({pair: (ruling, str(quote)) for pair, ruling in amended.items()})
        effective.update({pair: (ruling, str(quote)) for pair, ruling in fresh.items()})
        resolution = resolved(
            [
                registry.Verdict(a, b, ruling == "displace", words)
                for (a, b), (ruling, words) in sorted(effective.items())
            ]
        )
        if not resolution.final:
            pairs = [
                {"pair": f"{item.a}/{item.b}", "first": item.as_dict()["first"],
                 "second": item.as_dict()["second"]}
                for item in resolution.undecided
            ]  # fmt: skip
            raise ReviewUndecided(
                f"the reviewers disagree on {[item['pair'] for item in pairs]}: rule on each with "
                f"`top40v9_round.py thesis-review --round {round_id} --ruling <pair>=keep|displace "
                '--quote "<your words>"` (keep: they do not collide; displace: they do)',
                pairs,
            )
        for pair, ruling in sorted(amended.items()):
            journal.append(
                journal_path,
                journal.AMENDMENT,
                {
                    "action": "collision_ruling",
                    "round_id": round_id,
                    "step": step,
                    "pair": list(pair),
                    "ruling": ruling,
                    "amends": journaled[pair]["ruling"],
                    "amended_quote": journaled[pair]["quote"],
                    "quote": quote,
                },
            )
        for pair, ruling in sorted(fresh.items()):
            journal.append(
                journal_path,
                journal.USER_DECISION,
                {
                    "quote": quote,
                    "decision": {
                        "action": "collision_ruling",
                        "round_id": round_id,
                        "step": step,
                        "pair": list(pair),
                        "ruling": ruling,
                    },
                },
            )
        record = {
            **resolution.payload(run),
            "round_id": round_id,
            "step": step,
            "held": list(held),
        }
        journal.append(journal_path, "collision_resolved", record)
        after = _with(work.advance(case, resolution), book, held)
        directives = resolution.directive_payloads()
        _issue_directives(journal_path, round_id, step, directives, stages, policy)
        settled = not directives and not after.displaced
        if settled:
            journal.append(
                journal_path, "registry_frozen", {"round_id": round_id, **after.payload()}
            )
        _publish_statuses(
            journal_path, round_id, after, _displacements(record),
            {str(d["team"]): str(d["text"]) for d in directives}, stages, now=now,
            policy=policy, refused=case.theses,
        )  # fmt: skip
        return ThesisReviewOutcome(
            round_id,
            "resolved",
            step,
            seated=tuple(sorted(resolution.seated)),
            displaced=tuple(str(d["team"]) for d in directives),
            unresolved=tuple(resolution.unresolved),
            frozen=settled,
            held=held,
        )


def _split_pair(pair: str) -> tuple[str, str]:
    """``"<slot>/<slot>"``: a slot is a team id, or ``<team>/standing``."""

    match = re.fullmatch(r"([a-z]+-\d{2}(?:/standing)?)/([a-z]+-\d{2}(?:/standing)?)", pair)
    if match is None:
        raise RoundError(f"a ruling names its pair as <slot>/<slot>: {pair!r}")
    return match.group(1), match.group(2)


def _complete_step(
    journal_path: Path,
    round_id: str,
    records: Sequence[journal.Record],
    last: journal.Record,
    book: registry.Registry,
    stages: Mapping[str, workspace.TeamStage],
    *,
    now: float,
    policy: Policy,
) -> ThesisReviewOutcome | None:
    """A step whose ``collision_resolved`` is journaled but whose directives -- or freeze -- are
    not (the review died between them): journal what is missing, from the step's own payload.
    ``None`` when the step is complete."""

    payload = last.payload
    step = payload.get("step")
    expected = [
        _directive_of(item, policy)
        for item in payload.get("displaced") or ()
        if item.get("loop") is not None
    ]
    later = records[records.index(last) + 1 :]
    issued = {
        str(r.payload.get("team"))
        for r in later
        if r.event_type == "directive_issued"
        and r.payload.get("round_id") == round_id
        and r.payload.get("step") == step
    }
    missing = [d for d in expected if str(d["team"]) not in issued]
    if missing:
        _issue_directives(journal_path, round_id, int(step), missing, stages, policy)
    else:
        frozen = any(
            r.event_type == "registry_frozen" and r.payload.get("round_id") == round_id
            for r in later
        )
        if expected or frozen or book.displaced:
            return None  # complete: its directives issued, or frozen, or waiting on held teams
        journal.append(journal_path, "registry_frozen", {"round_id": round_id, **book.payload()})
    _publish_statuses(
        journal_path, round_id, book, _displacements(payload),
        {str(d["team"]): str(d["text"]) for d in expected}, stages, now=now, policy=policy,
    )  # fmt: skip
    return ThesisReviewOutcome(
        round_id,
        "completed",
        int(step) if isinstance(step, int) else None,
        seated=tuple(sorted(payload.get("seated") or {})),
        displaced=tuple(str(d["team"]) for d in expected),
        unresolved=tuple(payload.get("unresolved_collision") or ()),
        frozen=not expected,
    )


# --------------------------------------------------------------------------------------------------
# the systemd template


UNIT_NAME = "top40v9-round.service"  # the tournament journal's round unit (gap G5)
REHEARSAL_UNIT_NAME = "top40v9-round-rehearsal.service"  # the dress rehearsal's own
_UNIT_RUN = "run --round @ROUND@"
_UNIT_DESCRIPTION = "(round @ROUND@)"


def unit_name(*, rehearsal: bool) -> str:
    """The systemd user unit of a journal's rounds: one per journal, as there is one runner per
    journal -- the tournament's, or the rehearsal's (``scripts/top40v9_service.sh``)."""

    return REHEARSAL_UNIT_NAME if rehearsal else UNIT_NAME


def render_unit(
    round_id: str,
    *,
    repo: Path = jail.REPO_ROOT,
    template: Path = UNIT_TEMPLATE,
    rehearsal: bool = False,
) -> str:
    """The unit file for ``round_id``, rendered from the template -- returned, never installed
    here: ``scripts/top40v9_service.sh install`` installs it behind :func:`unit_gate`. The
    rehearsal's unit runs ``run --rehearsal`` (its own journal, stage map and rounds) and says so
    in its description; nothing else differs."""

    RoundConfig(round_id, "research", 1.0, 1, "00" * MIN_SALT_BYTES)  # validates the id
    text = Path(template).read_text(encoding="utf-8")
    if rehearsal:
        if text.count(_UNIT_RUN) != 1 or text.count(_UNIT_DESCRIPTION) != 1:
            raise RoundError(f"{template} has no single '{_UNIT_RUN}' to render a rehearsal from")
        text = text.replace(_UNIT_RUN, "run --rehearsal --round @ROUND@")
        text = text.replace(_UNIT_DESCRIPTION, "(rehearsal round @ROUND@)")
    return text.replace("@ROUND@", round_id).replace("@REPO@", str(repo))


def unit_gate(*, rehearsal: bool, policy: Policy = POLICY) -> str:
    """Whether a round unit may be installed or started (gap G5): the rehearsal's always (its own
    journal and unit name); the tournament's only while activation A1 is active on the tournament
    journal (``activation_check.check_active`` A1 -- the green light, the signed record, its files,
    fingerprints and amendments) and, once A1 has amendments, every stage of the runner's map holds
    the chain's kit and IS mount (:func:`refuse_unreplaced_stages`, R-AMEND-FORCES-REPLACE: the
    same check the runner's open makes). Returns what passed; :class:`RoundRefused` otherwise."""

    if rehearsal:
        return f"the rehearsal's unit ({REHEARSAL_UNIT_NAME}) runs on its own journal"
    from crypto_trade.tournament.v9 import activation_check  # see activation_mode

    path = Path(probes.JOURNAL)
    if not path.exists():
        raise RoundRefused(f"there is no tournament journal at {path}: no A1, no round unit")
    try:
        records = journal.read(path)
    except journal.JournalError as error:
        raise RoundRefused(
            f"the tournament journal cannot be read (no A1 holds): {error}"
        ) from None
    if not any(record.event_type == "activated_a1" for record in records):
        raise RoundRefused(
            "the tournament journal records no activated_a1: no round unit is installed or "
            "started before A1 (the user's green light first)"
        )
    refuse_after_the_freeze(record.event_type for record in records)  # spec R3
    try:
        held = activation_check.check_active(path, None, ("A1",), records=records, policy=policy)
    except activation_check.ActivationError as error:
        raise RoundRefused(f"activation A1 does not hold: {error}") from None
    if Path(STAGE_MAP).exists():  # the runner's stages, as its open will check them
        refuse_unreplaced_stages(workspace.load_stages(STAGE_MAP), held["A1"])
    return f"A1 is active on {path}"


__all__ = [
    "ACTIVATED",
    "AMENDED",
    "CONFIG_FAULTS",
    "FAULT_BACKOFF_SECONDS",
    "FAULT_RETRIES",
    "COLLISION_RULINGS",
    "DIVERGE",
    "MAX_JSON_DEPTH",
    "REVIEWER_NAME",
    "FRESH_SESSION",
    "HELD_PARKS",
    "HOLD_FAULTS",
    "HOME_TAMPER_PARK_AT",
    "INIT_TIMEOUT_SECONDS",
    "KILL_SIGNALS",
    "ORGANIZER_BUG_REPAIR",
    "PRIORITY_SALTS",
    "PROC_LOCKS",
    "PRIORITY_SALT_BYTES",
    "REHEARSAL_FLAG",
    "REHEARSAL_JOURNAL",
    "REHEARSAL_STAGE_MAP",
    "REPAIR_ACTIONS",
    "REPLACE_STAGES",
    "SETTLE_RECEIPT",
    "STAGE_MAP",
    "STUCK_FAULTS",
    "TEAM_FAULTS",
    "TEAM_REPAIRS",
    "THESIS_KIND",
    "THESIS_STATUSES",
    "THESIS_STATUS_SCHEMA",
    "TRANSIENT_FAULTS",
    "UNIT_TEMPLATE",
    "UNIT_NAME",
    "REHEARSAL_UNIT_NAME",
    "UNPARK",
    "WAIVED",
    "WITNESS_INTERVAL_SECONDS",
    "WITNESS_OUT",
    "CliWitness",
    "FakeReview",
    "LazyReview",
    "ReviewUndecided",
    "ThesisReviewOutcome",
    "HostEvidence",
    "LaneFileError",
    "ReplaceError",
    "RoundConfig",
    "RoundError",
    "RoundRefused",
    "RoundRunner",
    "RunnerHalted",
    "SystemHostEvidence",
    "SystemTimebase",
    "TeamState",
    "TeamView",
    "Timebase",
    "a1_chain_head",
    "activation_mode",
    "refuse_after_the_freeze",
    "allowed_budgets",
    "amended_stage_problems",
    "assert_blind",
    "clock_path",
    "copy_clocks",
    "flock_held",
    "clip",
    "close_round",
    "default_budget_seconds",
    "ensure_priority_salt",
    "finish_interrupted_replace",
    "fully_witnessed",
    "grant_repair",
    "host_oom_kill_line",
    "interrupted_replace",
    "judge_receipt",
    "kill_attribution",
    "maps_in_use",
    "open_segments",
    "pause_round",
    "parse_memory_events",
    "paused",
    "priority_salt",
    "priority_salt_path",
    "production_review",
    "publish_thesis_status",
    "read_lane_file",
    "receipt_fields",
    "refuse_unreplaced_stages",
    "render_unit",
    "unit_gate",
    "unit_name",
    "replace_stages",
    "restore_home",
    "round_is_closed",
    "round_opened",
    "round_commitment",
    "round_records",
    "round_status",
    "round_status_readonly",
    "round_views",
    "runner_active",
    "runner_held",
    "runner_lock_path",
    "salted_order",
    "stage_identity",
    "stage_kit",
    "system_live_jails",
    "team_findings",
    "team_kind",
    "thesis_review",
    "thesis_status",
    "witness_copy",
    "witness_status",
    "witnessed_candidate",
    "write_lane_feedback",
]
