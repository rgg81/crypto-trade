"""The per-team research budget clock (spec §7).

A team gets ``budget_seconds`` of charged time per round: the research rounds have
``POLICY.budget.research_hours_per_round``, and the thesis phases have their own shorter budgets.
This module keeps that account for one team and one round, exactly and on disk. It publishes the
one number the team sees, the time left, as ``budget.json``. Teams are never eliminated for the
organizer's failures, so every second credited must be exact and auditable afterwards.

**What is charged.** The clock runs only while a *segment* (one headless session) is open. Nothing
outside a segment is ever charged, and nothing there needs a credit: the probes before a launch and
the gaps between segments. A runner that dies mid-segment is covered below. Inside a segment, the
wall time splits exactly three ways, so every closed :class:`Segment` satisfies
``ended - started == charged_s + credited_s + overrun_s`` (a wall clock stepped back counts as 0):

- ``credited_s`` is time lost to infrastructure while the segment was open, each part named in
  ``cause`` (:data:`SEGMENT_CAUSES`):
  - rate-limit stalls (``rate_limit``): from a ``rate_limit_event`` rejection or an ``api_retry``
    until the next message, as ``streams.StallTracker`` measures them on the monotonic clock;
  - host suspension (``suspend``): time the host slept while the segment was open, which no
    session could use (:class:`SuspendMeter`, ruling R-HOST-SUSPEND);
  - for a segment closed by :meth:`BudgetClock.recover`, the gap since its last heartbeat
    (``reboot`` or ``restart``).
- ``charged_s`` is the rest, debited from the budget.
- ``overrun_s`` is wall time past an exhausted budget. The runner lets a session run up to
  ``POLICY.budget.kill_grace_seconds`` past its deadline so it stops cleanly. That time cannot be
  charged, because nothing is left to charge, and it is never owed back (R-KILL-GRACE). An overrun
  longer than the grace shows as ``grace_excess_s``. A second or two of it is reap latency; beyond
  ``POLICY.budget.grace_incident_seconds`` the kill failed, and ``grace_incident`` flags an
  organizer incident (R-GRACE-INCIDENT-THRESHOLD).

Amounts at or below :data:`SLACK_SECONDS` are float dust. They are charged, never credited, so a
``cause`` names only material time.

**The deadline only moves later, and stops once the budget is spent.** During a segment the
deadline is ``started + stall + suspend + balance``. A heartbeat never lowers the stall or the
suspension, and a credit only raises the balance, so a published deadline never moves earlier.
The first call that finds the budget spent, whether a heartbeat, a query, a credit or the end,
records that instant as ``exhausted_at``, and the deadline stays there. A stall or a sleep
reported later cannot move it, so the kill grace runs from a fixed point. Every closed segment
keeps its final ``deadline``, so "the last receipt at or before the deadline counts" can be
decided afterwards.

**What is credited afterwards.** :meth:`BudgetClock.credit` restores time that was charged and then
lost (:data:`CREDIT_CAUSES`):
- a session refused at its init gate (``init_gate``), its whole charge;
- a session crash (``crash``), the work it lost;
- probe time that ran inside a segment (``probe``), excluding any time already counted as stall;
- an organizer bug (``organizer_bug``), the loss plus the policy's fixed
  ``organizer_bug_credit_minutes``, recorded apart as ``bonus_s``.

The in-segment causes are refused there. The time they name was never charged, so crediting it
again would count it twice. Every credit carries the caller's ``ref`` (its journal record) and the
time it was granted. A ref applies once, so a journal replay cannot credit twice and one bug earns
one bonus. A credit granted while the open segment's budget is spent waits for that segment to
close (``deferred_to``), so the segment's kill grace is never charged against it.

**A credit never exceeds the time lost.** The clock refuses a stall longer than its segment. It
also refuses a credit larger than the charged time not yet credited: that segment's charge when the
credit names one, and the round's charge always. So the time restored can never exceed the time
charged, and only the bonus, a policy constant, lifts the balance above the budget.

**Which clock to pass.** Every ``now`` is wall-clock epoch seconds, ``time.time()``, never
``time.monotonic()``. Two reasons:
- The deadline is published as a calendar time, and the team's kit compares it with its own
  ``time.time()``.
- The account must survive a runner restart and a reboot, and a monotonic reading restarts from
  zero at every boot.

A ``now`` outside the years 2000-2100 is refused. That catches a monotonic or nanosecond reading
wired in by mistake, which would otherwise publish a 1970 deadline and lock every team out of
``t9 submit``. Pass the current time to every call, queries included: a query is an observation,
and the first one to find the budget spent freezes the deadline. So the runner heartbeats before
every query and every publish, and out-of-band readers (status tools) read ``budget.json`` or call
:meth:`BudgetClock.peek`, which never writes, rather than the observing queries. The price of a
wall clock is that it can be stepped:
- A step back never makes charged time negative: a segment that ends before it starts charges
  nothing, and an end or a heartbeat is never earlier than the last heartbeat.
- A step forward is no elapsed time. A host that sleeps (Windows standby pauses WSL's whole VM)
  stops every process and the monotonic clock, and the wall clock is set forward when it wakes:
  on 2026-10-13 a rehearsal's VM slept 7.6 h, some nine minutes into two 25-minute segments. The
  runner measures that jump with a :class:`SuspendMeter` from the segment's opening and passes it
  to every heartbeat and to the end, and the clock credits it as ``suspend`` (R-HOST-SUSPEND). A
  forward step of a running clock is no work either, and is credited the same way. A step back
  is never charged: the split is in wall time, which then ran short of the time that passed.

**Reboots and runner crashes.** While a session runs, the runner calls
:meth:`BudgetClock.heartbeat` with the stall time so far, before each decision it takes and at
least every ``POLICY.budget.harvest_interval_seconds``. If the runner dies with a segment open, its
session dies too: either ``bwrap --die-with-parent`` takes it, or the machine rebooted. The
restarted runner then calls :meth:`BudgetClock.recover`. That closes the segment and credits the
gap since the last heartbeat:
- ``reboot`` if the boot id (:func:`current_boot_id`, recorded when the segment started) changed;
- ``restart`` if it did not: the runner itself died or was restarted.

**Files.** The state file is organizer-private (0600; it names the team) and must live outside the
team's stage. Every change to it is written atomically:
1. write a temporary file in the same directory and fsync it;
2. ``os.replace`` it over the old file;
3. fsync the directory.

A crash at any instant therefore leaves either the old account or the new one, never a torn one,
and a reader never sees a partial file. Each write also checks, under an ``flock``, that the file is
still at the revision the change was built on. A second writer on one clock, another instance in
this process or another one, therefore fails loudly instead of overwriting the charges. Threads
sharing one instance take turns under its lock, so none of their updates is lost. If only step 3
fails, the change has been made and :class:`DurabilityError` says so.

``budget.json`` is the team-visible copy (:data:`PUBLIC_KEYS`). It is written atomically the same
way, never names the team, and carries the time it was written and the state revision. The kit
reads it through :func:`read_public`, which refuses a file older than
``POLICY.budget.public_max_age_seconds`` (:class:`StaleBudgetError`). So the runner republishes it
on every heartbeat and as soon as a stall ends (R-SUBMIT-BUDGET). The deadline is ``null`` between
segments, because a stopped clock has none. The file must be published into a bind-mounted
*directory*, the jail's ``/clock``. A bind of the file itself would keep showing the old inode after
the first ``os.replace``.

**The journal.** The clock does not journal; its caller does (``segment_launched``,
``segment_ended``, ``credit_granted``), with the numbers the clock returns.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import functools
import json
import math
import os
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from crypto_trade.tournament.v9.policy import POLICY, Policy

STATE_SCHEMA = "top40-v9-clock-v4"
PUBLIC_SCHEMA = "top40-v9-budget-v2"
PUBLIC_NAME = "budget.json"
# budget.json holds exactly these keys, in this order. The kit reads them exactly.
PUBLIC_KEYS = (
    "schema",
    "remaining_seconds",
    "deadline_utc",
    "warnings",
    "round",
    "written_utc",
    "revision",
)
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")

# In-segment causes: time a segment's own record leaves uncharged. Never credited afterwards.
RATE_LIMIT = "rate_limit"  # a rate_limit_event rejection or api_retry, until the next message
SUSPEND = "suspend"  # the host slept: the wall clock's jump past the monotonic one (SuspendMeter)
REBOOT = "reboot"  # recover() after a boot-id change: the gap since the last heartbeat
RESTART = "restart"  # recover() after a runner restart on the same boot: the same gap
# After-the-fact causes: what credit() restores.
PROBE = "probe"  # probe time that ran inside a segment, less any time counted as stall
INIT_GATE = "init_gate"  # a session refused at its init gate: its whole charge
CRASH = "crash"  # a session crash: the work it lost
ORGANIZER_BUG = "organizer_bug"  # an engine, kit or organizer bug: the loss plus the policy bonus
SEGMENT_CAUSES = (RATE_LIMIT, SUSPEND, REBOOT, RESTART)
CREDIT_CAUSES = (PROBE, INIT_GATE, CRASH, ORGANIZER_BUG)
CAUSES = SEGMENT_CAUSES + CREDIT_CAUSES  # a closed vocabulary
CAUSE_SEPARATOR = "+"

# Float dust, not a policy number. A stall summed from exact epoch differences can land a few ulps
# past the wall time it was measured inside. Anything further out breaks the bound, and is refused.
SLACK_SECONDS = 1e-6
# Not a policy number either: the wall clock's lead over the monotonic one must grow by more than
# this before it is host suspension. Below it, it is the reads' own noise or a sub-second step of
# the wall clock, and it is charged like elapsed time.
SUSPEND_MIN_SECONDS = 1.0
# A wall reading is paired with the monotonic readings either side of it. A pair whose bracket is
# wider than this (the thread was preempted between the reads) is read again, at most three times.
_PAIR_BRACKET_SECONDS = 1e-3
# A wall-clock epoch reading lies in this range. A monotonic reading (seconds since boot) does not,
# and neither does a nanosecond one.
EPOCH_MIN = 946_684_800.0  # 2000-01-01T00:00:00Z
EPOCH_MAX = 4_102_444_800.0  # 2100-01-01T00:00:00Z

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_STATE_KEYS = frozenset(
    {"schema", "team", "round", "budget_seconds", "revision", "segments", "open", "credits"}
)
_OPEN_KEYS = frozenset(
    {"segment_id", "started", "heartbeat", "stall_s", "suspend_s", "boot_id", "exhausted_at"}
)


class ClockError(RuntimeError):
    """A refused operation, a bad input, or a clock file that is unreadable or inconsistent."""


class StaleBudgetError(ClockError):
    """``budget.json`` is older than ``POLICY.budget.public_max_age_seconds``, or dated that far in
    the future: it cannot vouch for the time left."""


class DurabilityError(RuntimeError):
    """The change was made: the file holds it, and so does the clock. But the directory fsync after
    the rename failed, so a power cut could still lose it. Not a :class:`ClockError`, because
    nothing was refused: journal it as an infrastructure incident, and do not repeat the change.

    Raised by :meth:`BudgetClock.end_segment` or :meth:`BudgetClock.recover`, it carries the
    closed :class:`Segment` they would have returned as ``segment``, so the runner can journal it.
    Otherwise ``segment`` is ``None``."""

    segment: Segment | None = None


# --- validation ----------------------------------------------------------------------------------


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ClockError(f"{what} must be a number, got {value!r}")
    try:
        number = float(value)
    except OverflowError as error:
        raise ClockError(f"{what} is out of range: {value!r}") from error
    if not math.isfinite(number):
        raise ClockError(f"{what} must be finite, got {value!r}")
    return number


def _duration(value: object, what: str) -> float:
    number = _number(value, what)
    if number < 0:
        raise ClockError(f"{what} must not be negative, got {number!r}")
    return number


def _epoch(value: object, what: str = "now") -> float:
    number = _number(value, what)
    if not EPOCH_MIN <= number < EPOCH_MAX:
        raise ClockError(
            f"{what}={number!r} is not wall-clock epoch seconds: pass time.time(), never "
            "time.monotonic() (seconds since boot) or time.time_ns()"
        )
    return number


def _name(value: object, what: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ClockError(
            f"{what} must be a non-empty string without surrounding whitespace, got {value!r}"
        )
    return value


def _optional_name(value: object, what: str) -> str | None:
    return None if value is None else _name(value, what)


def _revision(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ClockError(f"{what} must be a positive integer, got {value!r}")
    return value


def _exact_keys(data: object, keys: Iterable[str], what: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ClockError(f"{what} must be a JSON object, got {type(data).__name__}")
    expected = set(keys)
    if set(data) != expected:
        missing, extra = sorted(expected - set(data)), sorted(set(data) - expected)
        raise ClockError(f"{what} has the wrong keys: missing {missing}, unexpected {extra}")
    return data


def _join_causes(causes: Iterable[str]) -> str:
    """The canonical ``cause`` text: the distinct causes, in :data:`CAUSES` order."""

    present = set(causes)
    return CAUSE_SEPARATOR.join(cause for cause in CAUSES if cause in present)


def _dust(seconds: float) -> float:
    """``seconds``, or 0 when it is float dust: one threshold for every credited part."""

    return seconds if seconds > SLACK_SECONDS else 0.0


# --- time text and boot id -----------------------------------------------------------------------


def format_utc(epoch: float, *, timespec: str = "milliseconds") -> str:
    """``epoch`` as ISO-8601 UTC with a ``Z``, rounded *down* to the millisecond, or to the second
    with ``timespec="seconds"``. A published deadline is never later than the real one."""

    seconds = _epoch(epoch, "epoch")
    if timespec == "milliseconds":
        when = _EPOCH + dt.timedelta(milliseconds=math.floor(seconds * 1000))
    elif timespec == "seconds":
        when = _EPOCH + dt.timedelta(seconds=math.floor(seconds))
    else:
        raise ClockError(f"timespec must be 'milliseconds' or 'seconds', got {timespec!r}")
    return when.isoformat(timespec=timespec).replace("+00:00", "Z")


def parse_utc(text: object) -> float:
    """Epoch seconds from an ISO-8601 UTC time that ends in ``Z``, as :func:`format_utc` writes."""

    if not isinstance(text, str) or not text.endswith("Z"):
        raise ClockError(f"not an ISO-8601 UTC time ending in Z: {text!r}")
    try:
        when = dt.datetime.fromisoformat(text)
    except ValueError as error:
        raise ClockError(f"not an ISO-8601 UTC time: {text!r}") from error
    if when.utcoffset() != dt.timedelta(0):
        raise ClockError(f"not a UTC time: {text!r}")
    return _epoch(when.timestamp(), "time")


def current_boot_id(path: str | Path = BOOT_ID_PATH) -> str:
    """This boot's id. The kernel draws a new one at every boot, so a change means a reboot."""

    try:
        text = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ClockError(f"cannot read the boot id from {path}: {error}") from error
    if not text:
        raise ClockError(f"the boot id at {path} is empty")
    return text


class SuspendMeter:
    """How long the host has slept since the meter was made (ruling R-HOST-SUSPEND).

    A sleeping host runs nothing. Linux stops ``CLOCK_MONOTONIC`` while it is suspended, and so
    does WSL2 while Windows pauses its VM; the wall clock is set forward when the host wakes. So
    whatever the lead ``wall() - monotonic()`` has gained since the meter was made is time no
    session could use. NTP slewing moves both clocks alike and adds nothing. A forward step of the
    wall clock adds its size, and it is no elapsed time either. A gain of at most
    :data:`SUSPEND_MIN_SECONDS` reads 0 (noise, or a sub-second step), and so does a step back:
    the clock never charges one.

    Make the meter the moment the segment opens, from the wall clock that dates the segment and the
    monotonic clock its session's stalls are measured on. A reading is the gain so far; the clock
    keeps the largest one it was given, so a reading never takes back time already credited.
    """

    def __init__(self, wall: Callable[[], float], monotonic: Callable[[], float]):
        self._wall = wall
        self._monotonic = monotonic
        self._base = self._offset()

    def _pair(self) -> tuple[float, float]:
        """One wall reading between two monotonic ones: ``(bracket, wall - monotonic)``."""

        before = _number(self._monotonic(), "a monotonic reading")
        wall = _epoch(self._wall(), "a wall reading")
        after = _number(self._monotonic(), "a monotonic reading")
        if after < before:
            raise ClockError(f"the monotonic clock went back, from {before} to {after}")
        return after - before, wall - (before + after) / 2

    def _offset(self) -> float:
        """``wall - monotonic``, from the tightest of at most three pairs: a preemption between
        the reads costs nothing."""

        bracket, offset = self._pair()
        for _ in range(2):
            if bracket <= _PAIR_BRACKET_SECONDS:
                break
            again, other = self._pair()
            if again < bracket:
                bracket, offset = again, other
        return offset

    def _gain(self, offset: float) -> float:
        gain = offset - self._base
        return gain if gain > SUSPEND_MIN_SECONDS else 0.0

    def reading(self) -> float:
        """The suspension so far, read now."""

        return self._gain(self._offset())

    def reading_at(self, wall: float, monotonic: float) -> float:
        """The suspension as of a wall reading and the monotonic reading taken with it: the
        instant a session ended, say, whenever the runner gets to close its segment."""

        wall = _epoch(wall, "a wall reading")
        return self._gain(wall - _number(monotonic, "a monotonic reading"))


# --- strict JSON and atomic writes ---------------------------------------------------------------


def _refuse_constant(name: str) -> float:
    raise ValueError(f"{name} is not strict JSON")


def _decode(data: bytes, what: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as error:  # UnicodeDecodeError is a ValueError
        raise ClockError(f"{what} is not strict JSON: {error}") from error


def _encode(payload: Mapping[str, Any], *, sort_keys: bool) -> bytes:
    try:
        text = json.dumps(payload, indent=2, sort_keys=sort_keys, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ClockError(f"not strict JSON: {error}") from error
    return (text + "\n").encode("utf-8")


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_atomically(path: Path, data: bytes, *, mode: int, directory_mode: int) -> None:
    """Replace ``path`` with ``data`` in one atomic step.

    The data are written to a temporary file in the same directory and fsynced, and that file is
    renamed over ``path``. A failure or a crash before the rename leaves the old file whole; a
    crash also leaves a stray temporary file that nothing reads. A reader opens either the old
    inode or the new one, and reads it whole. :func:`_sync_directory` must follow, so that the
    rename itself survives a power cut.
    """

    path.parent.mkdir(mode=directory_mode, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _sync_directory(path: Path, what: str) -> None:
    try:
        _fsync_directory(path.parent)
    except OSError as error:
        raise DurabilityError(
            f"{what} was committed to {path}, but the fsync of {path.parent} failed ({error}); "
            "a power cut could still lose it"
        ) from error


# --- records -------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Segment:
    """One session's share of the round.

    The fields are:
    - ``charged_s``: time debited from the budget.
    - ``credited_s``: time lost to infrastructure while the segment was open, named by ``cause``.
      ``cause`` is ``""`` when nothing was credited, else :data:`SEGMENT_CAUSES` joined with ``+``.
    - ``stall_s``: the ``rate_limit`` part of ``credited_s``.
    - ``suspend_s``: the ``suspend`` part of ``credited_s``, the time the host slept.
    - ``overrun_s``: wall time past an exhausted budget, neither charged nor credited. A host's
      sleep is never in it, so it never passes for a failed kill.
    - ``deadline``: the segment's deadline. It is final once the segment closes, and it is never
      earlier than any deadline published while the segment was open.
    - ``grace_excess_s``: how far ``overrun_s`` exceeds ``POLICY.budget.kill_grace_seconds``. A
      second or two is the reap latency of a normal kill.
    - ``grace_incident``: whether ``grace_excess_s`` exceeds
      ``POLICY.budget.grace_incident_seconds``. Then the kill failed: journal an organizer
      incident.

    A closed segment splits its wall time exactly:
    ``max(0, ended - started) == charged_s + credited_s + overrun_s``.

    An open segment (``ended is None``) has charged nothing yet. Its stall and suspension so far,
    as of its last heartbeat, show as credited, and its deadline is the live one.
    """

    segment_id: str
    started: float
    ended: float | None
    charged_s: float
    credited_s: float
    cause: str
    stall_s: float = 0.0
    overrun_s: float = 0.0
    deadline: float | None = None
    grace_excess_s: float = 0.0
    grace_incident: bool = False
    suspend_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> Segment:
        fields = _exact_keys(data, (f.name for f in dataclasses.fields(cls)), "a segment")
        segment_id = _name(fields["segment_id"], "segment_id")
        what = f"segment {segment_id!r}"
        if not isinstance(fields["cause"], str):
            raise ClockError(f"{what}: cause must be a string, got {fields['cause']!r}")
        if not isinstance(fields["grace_incident"], bool):
            raise ClockError(f"{what}: grace_incident must be true or false")
        if fields["deadline"] is None:
            raise ClockError(f"{what} has no deadline")
        deadline = _epoch(fields["deadline"], f"{what} deadline")
        segment = cls(
            segment_id=segment_id,
            started=_epoch(fields["started"], f"{what} started"),
            ended=None if fields["ended"] is None else _epoch(fields["ended"], f"{what} ended"),
            charged_s=_duration(fields["charged_s"], f"{what} charged_s"),
            credited_s=_duration(fields["credited_s"], f"{what} credited_s"),
            cause=fields["cause"],
            stall_s=_duration(fields["stall_s"], f"{what} stall_s"),
            overrun_s=_duration(fields["overrun_s"], f"{what} overrun_s"),
            deadline=deadline,
            grace_excess_s=_duration(fields["grace_excess_s"], f"{what} grace_excess_s"),
            grace_incident=fields["grace_incident"],
            suspend_s=_duration(fields["suspend_s"], f"{what} suspend_s"),
        )
        parts = segment.cause.split(CAUSE_SEPARATOR) if segment.cause else []
        unknown = any(part not in SEGMENT_CAUSES for part in parts)
        if unknown or _join_causes(parts) != segment.cause:
            raise ClockError(
                f"{what}: cause {segment.cause!r} is not canonical {SEGMENT_CAUSES} text"
            )
        lost_causes = set(parts) - {RATE_LIMIT, SUSPEND}
        if len(lost_causes) > 1:
            raise ClockError(f"{what}: one segment has at most one of {REBOOT}/{RESTART}")
        lost = segment.credited_s - segment.stall_s - segment.suspend_s
        if abs(lost) <= SLACK_SECONDS:  # the float rounding of a sum of three parts
            lost = 0.0
        for part, seconds in (
            ("stall", segment.stall_s),
            ("suspension", segment.suspend_s),
            ("lost gap", lost),
        ):
            if seconds < 0 or 0 < seconds <= SLACK_SECONDS:
                raise ClockError(f"{what}: a {part} of {seconds!r} s is negative or float dust")
        if (segment.stall_s > 0) != (RATE_LIMIT in parts):
            raise ClockError(f"{what}: a stall and the {RATE_LIMIT} cause go together")
        if (segment.suspend_s > 0) != (SUSPEND in parts):
            raise ClockError(f"{what}: a suspension and the {SUSPEND} cause go together")
        if (lost > 0) != bool(lost_causes):
            raise ClockError(f"{what}: credited_s {segment.credited_s} does not match its cause")
        if deadline < segment.started:
            raise ClockError(f"{what}: its deadline is before its start")
        if segment.grace_excess_s > segment.overrun_s + SLACK_SECONDS:
            raise ClockError(f"{what}: grace_excess_s exceeds the overrun")
        if segment.grace_incident and not segment.grace_excess_s:
            raise ClockError(f"{what}: a grace incident without any overrun past the grace")
        if segment.ended is None:
            if segment.charged_s or segment.overrun_s or segment.grace_excess_s or lost_causes:
                raise ClockError(f"{what} is open, so it cannot have charged or lost anything")
        else:
            wall = max(0.0, segment.ended - segment.started)
            split = segment.charged_s + segment.credited_s + segment.overrun_s
            if abs(split - wall) > SLACK_SECONDS:
                raise ClockError(
                    f"{what}: charged {segment.charged_s} + credited {segment.credited_s} + "
                    f"overrun {segment.overrun_s} != its {wall} s of wall time"
                )
        return segment


@dataclasses.dataclass(frozen=True)
class Credit:
    """Charged time restored after the fact.

    The fields are:
    - ``seconds``: the time restored, never more than was charged and not yet credited.
    - ``cause``: one of :data:`CREDIT_CAUSES`.
    - ``ref``: the caller's id for the credit, normally its journal record. A ref applies once.
    - ``granted``: when the credit was granted (epoch seconds).
    - ``bonus_s``: the policy's fixed extra, which only ``organizer_bug`` carries.
    - ``segment_id``: the closed segment whose charge the credit restores, if it names one.
    - ``deferred_to``: the open segment whose budget was spent when the credit was granted. The
      credit counts once that segment has closed, so its kill grace is never charged against it.
    """

    seconds: float
    cause: str
    ref: str
    granted: float
    bonus_s: float = 0.0
    segment_id: str | None = None
    deferred_to: str | None = None

    @property
    def total_s(self) -> float:
        return self.seconds + self.bonus_s

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> Credit:
        fields = _exact_keys(data, (f.name for f in dataclasses.fields(cls)), "a credit")
        cause = fields["cause"]
        if not isinstance(cause, str) or cause not in CREDIT_CAUSES:
            raise ClockError(f"a credit's cause must be one of {CREDIT_CAUSES}, got {cause!r}")
        credit = cls(
            seconds=_duration(fields["seconds"], "credit seconds"),
            cause=cause,
            ref=_name(fields["ref"], "credit ref"),
            granted=_epoch(fields["granted"], "credit granted"),
            bonus_s=_duration(fields["bonus_s"], "credit bonus_s"),
            segment_id=_optional_name(fields["segment_id"], "credit segment_id"),
            deferred_to=_optional_name(fields["deferred_to"], "credit deferred_to"),
        )
        if credit.bonus_s and credit.cause != ORGANIZER_BUG:
            raise ClockError(f"only an {ORGANIZER_BUG} credit carries a bonus, not {credit}")
        return credit


@dataclasses.dataclass(frozen=True)
class _Open:
    segment_id: str
    started: float
    heartbeat: float
    stall_s: float
    boot_id: str
    exhausted_at: float | None = None  # the instant the budget was first found spent
    suspend_s: float = 0.0  # the host's sleep so far, as of the last heartbeat

    @classmethod
    def from_dict(cls, data: object) -> _Open:
        fields = _exact_keys(data, _OPEN_KEYS, "the open segment")
        exhausted = fields["exhausted_at"]
        return cls(
            segment_id=_name(fields["segment_id"], "open segment_id"),
            started=_epoch(fields["started"], "open segment started"),
            heartbeat=_epoch(fields["heartbeat"], "open segment heartbeat"),
            stall_s=_duration(fields["stall_s"], "open segment stall_s"),
            boot_id=_name(fields["boot_id"], "open segment boot_id"),
            exhausted_at=None if exhausted is None else _epoch(exhausted, "open exhausted_at"),
            suspend_s=_duration(fields["suspend_s"], "open segment suspend_s"),
        )


@dataclasses.dataclass(frozen=True)
class _State:
    team: str
    round_id: str
    budget_seconds: float
    revision: int
    segments: tuple[Segment, ...]
    open: _Open | None
    credits: tuple[Credit, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": STATE_SCHEMA,
            "team": self.team,
            "round": self.round_id,
            "budget_seconds": self.budget_seconds,
            "revision": self.revision,
            "segments": [segment.to_dict() for segment in self.segments],
            "open": None if self.open is None else dataclasses.asdict(self.open),
            "credits": [credit.to_dict() for credit in self.credits],
        }


def _balance(state: _State) -> float:
    """Budget, minus everything charged, plus every credit that counts, bonus included.

    A credit deferred to the open segment counts only once that segment has closed. Never
    negative: a segment is charged at most the balance it closes against."""

    open_id = None if state.open is None else state.open.segment_id
    charged = math.fsum(segment.charged_s for segment in state.segments)
    credited = math.fsum(
        credit.total_s
        for credit in state.credits
        if open_id is None or credit.deferred_to != open_id
    )
    return state.budget_seconds - charged + credited


def _open_deadline(state: _State, current: _Open) -> float:
    """The open segment's deadline: the frozen instant once its budget was found spent."""

    if current.exhausted_at is not None:
        return current.exhausted_at
    return current.started + current.stall_s + current.suspend_s + max(0.0, _balance(state))


def _left(state: _State, now: float) -> float:
    """Charged time left at ``now`` in ``state``, never negative and never written anywhere.

    A frozen segment counts down to the instant it was frozen at, and stays at 0 after it: an
    observation made with a ``now`` ahead of real time never takes away the time before it."""

    available = max(0.0, _balance(state))
    current = state.open
    if current is None:
        return available
    if current.exhausted_at is not None:
        return max(0.0, current.exhausted_at - now)
    used = now - current.started - current.stall_s - current.suspend_s
    return max(0.0, available - max(0.0, used))


def _check(state: _State) -> None:
    """The account's invariants, applied to every state read and to every state about to be
    written, so that a state that breaks them is never written."""

    # Each record passes the same validation it would on reading: no negative charge or credit,
    # a canonical cause, and a closed segment whose wall time splits exactly.
    for segment in state.segments:
        Segment.from_dict(segment.to_dict())
    for credit in state.credits:
        Credit.from_dict(credit.to_dict())
    if state.open is not None:
        _Open.from_dict(dataclasses.asdict(state.open))
    ids = [segment.segment_id for segment in state.segments]
    if state.open is not None:
        ids.append(state.open.segment_id)
    if len(set(ids)) != len(ids):
        raise ClockError(f"a segment id is used twice in {ids}")
    closed = {segment.segment_id: segment for segment in state.segments}
    if any(segment.ended is None for segment in state.segments):
        raise ClockError("an open segment is listed among the closed ones")
    refs = [credit.ref for credit in state.credits]
    if len(set(refs)) != len(refs):
        raise ClockError(f"a credit ref is used twice in {refs}")
    restored: dict[str, list[float]] = {}
    for credit in state.credits:
        if credit.deferred_to is not None:
            if credit.deferred_to not in ids:
                raise ClockError(f"credit {credit} is deferred to no segment")
            current = state.open
            if (
                current is not None
                and credit.deferred_to == current.segment_id
                and current.exhausted_at is None
            ):
                raise ClockError(f"credit {credit} waits on a segment whose budget is not spent")
        if credit.segment_id is None:
            continue
        if credit.segment_id not in closed:
            raise ClockError(f"credit {credit} names no closed segment")
        restored.setdefault(credit.segment_id, []).append(credit.seconds)
    for segment_id, seconds in restored.items():
        if math.fsum(seconds) > closed[segment_id].charged_s + SLACK_SECONDS:
            raise ClockError(f"credits for segment {segment_id!r} exceed its charge")
    charged = math.fsum(segment.charged_s for segment in state.segments)
    if math.fsum(credit.seconds for credit in state.credits) > charged + SLACK_SECONDS:
        raise ClockError("the credits restore more than was ever charged")
    if _balance(state) < -SLACK_SECONDS:
        raise ClockError("the account is overdrawn: more was charged than the budget held")
    if state.open is not None:
        current = state.open
        elapsed = current.heartbeat - current.started
        if elapsed < 0 or current.stall_s + current.suspend_s > elapsed + SLACK_SECONDS:
            raise ClockError(
                f"open segment {current.segment_id!r}: stall and suspension beyond its heartbeat"
            )
        if 0 < current.stall_s <= SLACK_SECONDS:
            raise ClockError(f"open segment {current.segment_id!r}: a stall of float dust")
        if 0 < current.suspend_s <= SLACK_SECONDS:
            raise ClockError(f"open segment {current.segment_id!r}: a suspension of float dust")
        if current.exhausted_at is not None and current.exhausted_at < current.started:
            raise ClockError(f"open segment {current.segment_id!r}: spent before it started")


def _parse_state(data: bytes, where: Path) -> _State:
    body = _exact_keys(_decode(data, f"clock file {where}"), _STATE_KEYS, f"clock file {where}")
    if body["schema"] != STATE_SCHEMA:
        raise ClockError(f"clock file {where} has schema {body['schema']!r}, not {STATE_SCHEMA}")
    revision = _revision(body["revision"], f"clock file {where} revision")
    budget = _number(body["budget_seconds"], "budget_seconds")
    if budget <= 0:
        raise ClockError(f"clock file {where}: budget_seconds must be positive, got {budget}")
    segments, credits = body["segments"], body["credits"]
    if not isinstance(segments, list) or not isinstance(credits, list):
        raise ClockError(f"clock file {where}: segments and credits must be lists")
    state = _State(
        team=_name(body["team"], "team"),
        round_id=_name(body["round"], "round"),
        budget_seconds=budget,
        revision=revision,
        segments=tuple(Segment.from_dict(item) for item in segments),
        open=None if body["open"] is None else _Open.from_dict(body["open"]),
        credits=tuple(Credit.from_dict(item) for item in credits),
    )
    _check(state)
    return state


# --- the clock -----------------------------------------------------------------------------------


def _serialized[R](method: Callable[..., R]) -> Callable[..., R]:
    """Run ``method`` under the instance's lock, from the state it reads to the write it makes."""

    @functools.wraps(method)
    def locked(self: BudgetClock, *args: Any, **kwargs: Any) -> R:
        with self._mutex:
            return method(self, *args, **kwargs)

    return locked


class BudgetClock:
    """One team's budget for one round, kept in the JSON file at ``path``.

    Opening a path that holds no clock creates one. Opening an existing clock adopts it, and
    refuses if it belongs to another team, round or budget. Every operation that changes the
    account writes it atomically before returning. If the write fails before the rename, the
    account and this object are both left as they were. If only the directory fsync after it
    fails, both hold the change and :class:`DurabilityError` is raised.

    One instance per team. Calls on one instance are serialized: each runs under an instance lock
    from the state it reads to the write it makes, so two threads sharing the instance take turns
    and neither update is lost. Another instance on the same file, in this process or another
    one, is a second writer: its later write is refused (``ClockError``) rather than overwrite the
    charges.

    The runner owns the instance. It heartbeats before every query and every publish, because the
    first query that finds the budget spent records it (see :meth:`deadline`). Out-of-band readers,
    such as status tools, read ``budget.json`` (:func:`read_public`) or call :meth:`peek`, which
    never writes; they never call the observing queries, and never on a second instance.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        team: str,
        round_id: str,
        budget_seconds: float,
        policy: Policy = POLICY,
    ):
        self.path = Path(path)
        self.policy = policy
        self._mutex = threading.RLock()  # re-entrant: start_segment and publishing query too
        team = _name(team, "team")
        round_id = _name(round_id, "round_id")
        if team in round_id:
            raise ClockError(
                f"round_id {round_id!r} names the team; budget.json publishes the round inside "
                "the team's stage, and the stage never names the team"
            )
        budget = _number(budget_seconds, "budget_seconds")
        if budget <= 0:
            raise ClockError(f"budget_seconds must be positive, got {budget}")
        fresh = _State(team, round_id, budget, 1, (), None, ())
        _check(fresh)
        with self._locked():
            if self.path.exists():
                state = _parse_state(self.path.read_bytes(), self.path)
                identity = (state.team, state.round_id, state.budget_seconds)
                if identity != (team, round_id, budget):
                    raise ClockError(
                        f"{self.path} belongs to team {state.team!r}, round {state.round_id!r}, "
                        f"budget {state.budget_seconds} s; it was opened as {team!r}, "
                        f"{round_id!r}, {budget} s"
                    )
                self._state = state
            else:
                _replace_atomically(
                    self.path, _state_bytes(fresh), mode=0o600, directory_mode=0o700
                )
                self._state = fresh
                _sync_directory(self.path, "the new clock")

    @classmethod
    def load(cls, path: str | Path, *, policy: Policy = POLICY) -> BudgetClock:
        """Open an existing clock, reading its team, round and budget from the file itself."""

        path = Path(path)
        try:
            data = path.read_bytes()
        except FileNotFoundError as error:
            raise ClockError(f"no clock at {path}") from error
        state = _parse_state(data, path)
        return cls(
            path,
            team=state.team,
            round_id=state.round_id,
            budget_seconds=state.budget_seconds,
            policy=policy,
        )

    # --- what it holds ---------------------------------------------------------------------------

    @property
    def team(self) -> str:
        return self._state.team

    @property
    def round_id(self) -> str:
        return self._state.round_id

    @property
    def budget_seconds(self) -> float:
        return self._state.budget_seconds

    @property
    def revision(self) -> int:
        """How many times the account has been written, its creation included."""

        return self._state.revision

    @property
    def segments(self) -> tuple[Segment, ...]:
        """The closed segments, in the order they ended."""

        return self._state.segments

    @property
    def credits(self) -> tuple[Credit, ...]:
        """Every credit granted, deferred ones included, in the order they were granted."""

        return self._state.credits

    @property
    def open_segment(self) -> Segment | None:
        """The segment now open, as of its last heartbeat, or ``None``."""

        state = self._state  # one read: a consistent view, whatever another thread commits
        current = state.open
        if current is None:
            return None
        causes = ([RATE_LIMIT] if current.stall_s > 0 else []) + (
            [SUSPEND] if current.suspend_s > 0 else []
        )
        return Segment(
            segment_id=current.segment_id,
            started=current.started,
            ended=None,
            charged_s=0.0,
            credited_s=current.stall_s + current.suspend_s,
            cause=_join_causes(causes),
            stall_s=current.stall_s,
            deadline=_open_deadline(state, current),
            suspend_s=current.suspend_s,
        )

    # --- segments --------------------------------------------------------------------------------

    @_serialized
    def start_segment(self, segment_id: str, now: float, *, boot_id: str | None = None) -> None:
        """Open a segment at ``now``: call it just before the session's process is launched.

        Probes therefore run before it and are never charged. ``boot_id`` defaults to
        :func:`current_boot_id`, so :meth:`recover` can tell a reboot from a runner restart.
        """

        segment_id = _name(segment_id, "segment_id")
        now = _epoch(now)
        boot_id = current_boot_id() if boot_id is None else _name(boot_id, "boot_id")
        current = self._state.open
        if current is not None:
            raise ClockError(
                f"segment {current.segment_id!r} is still open: end or recover it before "
                f"starting {segment_id!r}"
            )
        if any(segment.segment_id == segment_id for segment in self._state.segments):
            raise ClockError(f"segment id {segment_id!r} was already used in this round")
        if self.remaining(now) <= 0:
            raise ClockError(f"no budget left in round {self.round_id!r}: no segment can start")
        self._commit(
            open=_Open(
                segment_id=segment_id, started=now, heartbeat=now, stall_s=0.0, boot_id=boot_id
            )
        )

    @_serialized
    def heartbeat(self, now: float, *, stall_seconds: float, suspend_seconds: float = 0.0) -> None:
        """Record that the session is alive at ``now``, with ``stall_seconds`` of stall and
        ``suspend_seconds`` of the host's sleep so far.

        Call it before every decision taken on the deadline, and at least every
        ``POLICY.budget.harvest_interval_seconds``. The stall so far is
        ``stalled_seconds + open_seconds(...)`` of the session's ``streams.StallTracker``. Read
        ``now`` after the events that stall covers were fed to the tracker. The suspension so far
        is the reading of the segment's :class:`SuspendMeter`; the runner always passes it (0 when
        the host never slept).

        A stall or a suspension longer than the time the segment has been open is refused as
        mis-wired. Neither the heartbeat, the stall nor the suspension ever moves back, so the
        deadline never moves earlier; together they never exceed the time open. If the budget is
        spent by ``now``, given what is reported, that instant is recorded and the deadline stays
        there. If the runner dies, :meth:`recover` credits the time since the last heartbeat.
        """

        now = _epoch(now)
        stall = _duration(stall_seconds, "stall_seconds")
        suspend = _duration(suspend_seconds, "suspend_seconds")
        current = self._open_or_refuse("heartbeat")
        beat = max(now, current.heartbeat)  # a clock stepped back never moves the heartbeat back
        elapsed = beat - current.started
        for what, seconds in (("stall", stall), ("suspension", suspend)):
            if seconds > elapsed + SLACK_SECONDS:
                raise ClockError(
                    f"segment {current.segment_id!r}: a {what} of {seconds} s is longer than the "
                    f"{elapsed} s it has been open; a credit can never exceed the time lost"
                )
        # Each only grows, and the two never exceed the time open: what the last heartbeat holds
        # fits, and what this one adds is cut to the room left.
        stall = max(current.stall_s, _dust(min(stall, elapsed - current.suspend_s)))
        suspend = max(current.suspend_s, _dust(min(suspend, elapsed - stall)))
        beaten = dataclasses.replace(current, heartbeat=beat, stall_s=stall, suspend_s=suspend)
        self._commit(open=self._spent(beaten, beat))

    @_serialized
    def end_segment(
        self, now: float, *, stall_seconds: float, suspend_seconds: float = 0.0
    ) -> Segment:
        """Close the open segment at ``now``; call it after the session's process has exited.

        ``stall_seconds`` is the final ``SessionReceipt.stall_seconds``. It decides the charge,
        even when it is below a heartbeat's estimate. ``suspend_seconds`` is the segment's
        :class:`SuspendMeter` read as of ``now`` (``reading_at`` the session's end); the runner
        always passes it. The charge is wall time minus stall and suspension, capped at the
        balance left, and anything past the balance is ``overrun_s``. A ``now`` before the last
        heartbeat closes the segment at that heartbeat: the session was seen alive then, and the
        suspension is the larger of the two readings, each one the sleep up to its instant.
        A :class:`DurabilityError` carries the closed segment as ``segment``.
        """

        now = _epoch(now)
        stall = _duration(stall_seconds, "stall_seconds")
        suspend = _duration(suspend_seconds, "suspend_seconds")
        current = self._open_or_refuse("end")
        segment = self._close(
            max(now, current.heartbeat),
            stall=stall,
            suspend=max(suspend, current.suspend_s),
            lost=0.0,
            lost_cause=None,
        )
        self._commit_close(segment)
        return segment

    @_serialized
    def recover(self, now: float, *, boot_id: str | None = None) -> Segment | None:
        """After a runner restart, close the segment the dead runner left open; ``None`` if none.

        The session is gone: it died with the runner (``bwrap --die-with-parent``) or with the
        machine. Its charge stops at the last heartbeat, minus the stall and the suspension then
        known. The time from
        that heartbeat to ``now`` is credited. The cause is ``reboot`` if ``boot_id``, which
        defaults to :func:`current_boot_id`, differs from the one the segment started under, and
        ``restart`` otherwise. A :class:`DurabilityError` carries the closed segment as
        ``segment``.
        """

        now = _epoch(now)
        boot_id = current_boot_id() if boot_id is None else _name(boot_id, "boot_id")
        current = self._state.open
        if current is None:
            return None
        end = max(now, current.heartbeat)
        stall = min(current.stall_s, current.heartbeat - current.started)
        segment = self._close(
            end,
            stall=stall,
            suspend=min(current.suspend_s, current.heartbeat - current.started - stall),
            lost=end - current.heartbeat,
            lost_cause=REBOOT if current.boot_id != boot_id else RESTART,
        )
        self._commit_close(segment)
        return segment

    def _commit_close(self, segment: Segment) -> None:
        """Commit ``segment`` as closed. If only the directory fsync fails, the segment rides on
        the :class:`DurabilityError`: it was committed, and a retry would find no open segment."""

        try:
            self._commit(segments=(*self._state.segments, segment), open=None)
        except DurabilityError as error:
            error.segment = segment
            raise

    def _open_or_refuse(self, action: str) -> _Open:
        if self._state.open is None:
            raise ClockError(f"cannot {action}: no segment is open")
        return self._state.open

    def _spent(self, current: _Open, at: float) -> _Open:
        """``current``, with ``exhausted_at`` recorded if its budget is spent by ``at``."""

        if current.exhausted_at is not None:
            return current
        deadline = (
            current.started + current.stall_s + current.suspend_s + max(0.0, _balance(self._state))
        )
        if at < deadline:
            return current
        return dataclasses.replace(current, exhausted_at=deadline)

    def _observe(self, now: float) -> None:
        """Freeze the open segment's deadline if a query at ``now`` is the first to find its
        budget spent. A query is an observation the runner acts on, so this one writes."""

        current = self._state.open
        if current is not None:
            spent = self._spent(current, now)
            if spent is not current:
                self._commit(open=spent)

    def _close(
        self, end: float, *, stall: float, suspend: float, lost: float, lost_cause: str | None
    ) -> Segment:
        current = self._open_or_refuse("close a segment")
        wall = max(0.0, end - current.started)  # a clock stepped back charges nothing
        for what, seconds in (("stall", stall), ("suspension", suspend)):
            if seconds > wall + SLACK_SECONDS:
                raise ClockError(
                    f"segment {current.segment_id!r}: a {what} of {seconds} s is longer than its "
                    f"{wall} s of wall time; a credit can never exceed the time lost"
                )
        stall = _dust(min(stall, wall))
        suspend = _dust(min(suspend, wall - stall))
        lost = _dust(min(lost, wall - stall - suspend))
        raw = wall - stall - suspend - lost
        available = max(0.0, _balance(self._state))  # without credits deferred to this segment
        charged = min(raw, available)
        overrun = raw - charged
        if current.exhausted_at is not None:
            deadline = current.exhausted_at
        else:  # never earlier than a deadline published from a heartbeat's stall or suspension
            deadline = (
                current.started
                + max(current.stall_s, stall)
                + max(current.suspend_s, suspend)
                + available
            )
        causes = (
            ([RATE_LIMIT] if stall > 0 else [])
            + ([SUSPEND] if suspend > 0 else [])
            + ([lost_cause] if lost > 0 else [])
        )
        excess = max(0.0, overrun - self.policy.budget.kill_grace_seconds)
        return Segment(
            segment_id=current.segment_id,
            started=current.started,
            ended=end,
            charged_s=charged,
            credited_s=stall + suspend + lost,
            cause=_join_causes(cause for cause in causes if cause is not None),
            stall_s=stall,
            overrun_s=overrun,
            deadline=deadline,
            grace_excess_s=excess,
            grace_incident=excess > self.policy.budget.grace_incident_seconds,
            suspend_s=suspend,
        )

    # --- credits ---------------------------------------------------------------------------------

    @_serialized
    def credit(
        self,
        seconds: float,
        cause: str,
        *,
        now: float,
        ref: str,
        segment_id: str | None = None,
    ) -> Credit:
        """Restore ``seconds`` of charged time lost to ``cause`` at ``now``, and return the record
        to journal.

        ``cause`` is one of :data:`CREDIT_CAUSES`. Stalls and the gaps :meth:`recover` closes are
        credited inside their segment, so crediting them here would count the same time twice. A
        ``probe`` credit must likewise leave out any time already counted as stall.

        ``seconds`` may not exceed the charged time not yet credited. That bound applies to
        ``segment_id``'s charge when one is named, and to the round's charge always. An
        ``organizer_bug`` credit also carries the policy's ``organizer_bug_credit_minutes``.

        ``ref`` is the caller's id for the credit, normally its journal record, and it is
        required. A ref applies once: repeating the same credit returns the original, and a
        different credit under the same ref is refused. So a journal replay cannot credit twice,
        and one bug earns one bonus.

        If the open segment's budget is spent at ``now``, the credit is deferred: it counts once
        that segment has closed, so the segment's kill grace is never charged against it.

        For the runner (Task 29): a loss that lies *inside* the open segment has not been charged
        yet, because a segment is charged when it closes. So a credit for it, an organizer bug
        found mid-session for instance, exceeds the charged time and is refused while that
        segment is open. Journal the credit, and grant it again under the same ``ref`` once
        :meth:`end_segment` has closed the segment.
        """

        seconds = _duration(seconds, "seconds")
        now = _epoch(now)
        if cause in SEGMENT_CAUSES:
            raise ClockError(
                f"{cause!r} time is credited inside its segment and was never charged; "
                "crediting it again would count it twice"
            )
        if cause not in CREDIT_CAUSES:
            raise ClockError(f"unknown credit cause {cause!r}; the causes are {CREDIT_CAUSES}")
        ref = _name(ref, "ref")
        segment_id = _optional_name(segment_id, "segment_id")
        existing = next((credit for credit in self._state.credits if credit.ref == ref), None)
        if existing is not None:
            same = (existing.cause, existing.segment_id) == (cause, segment_id)
            if same and abs(existing.seconds - seconds) <= SLACK_SECONDS:
                return existing
            raise ClockError(f"credit ref {ref!r} was already applied, as {existing}")
        charged = math.fsum(segment.charged_s for segment in self._state.segments)
        bound = charged - math.fsum(credit.seconds for credit in self._state.credits)
        where = "the round"
        if segment_id is not None:
            segment = next((s for s in self._state.segments if s.segment_id == segment_id), None)
            if segment is None:
                current = self._state.open
                if current is not None and current.segment_id == segment_id:
                    raise ClockError(f"segment {segment_id!r} is still open; credit it once ended")
                raise ClockError(f"no closed segment {segment_id!r} in this round")
            linked = (c.seconds for c in self._state.credits if c.segment_id == segment_id)
            bound = min(bound, segment.charged_s - math.fsum(linked))
            where = f"segment {segment_id!r}"
        if seconds > bound + SLACK_SECONDS:
            raise ClockError(
                f"a credit of {seconds} s exceeds the {max(0.0, bound)} s that {where} has charged "
                "and not yet had credited; a credit can never exceed the time lost"
            )
        current = self._state.open
        deferred_to = None
        if current is not None:
            current = self._spent(current, now)
            if current.exhausted_at is not None:
                deferred_to = current.segment_id
        bonus = self.policy.budget.organizer_bug_credit_minutes * 60.0
        credit = Credit(
            seconds=min(seconds, max(0.0, bound)),
            cause=cause,
            ref=ref,
            granted=now,
            bonus_s=bonus if cause == ORGANIZER_BUG else 0.0,
            segment_id=segment_id,
            deferred_to=deferred_to,
        )
        self._commit(open=current, credits=(*self._state.credits, credit))
        return credit

    # --- what is left ----------------------------------------------------------------------------
    #
    # remaining, deadline, warnings and public_payload are *observing* queries, for the runner
    # only: the first one to find the open segment's budget spent records that instant, which is
    # a write. The runner heartbeats before each of them. Anyone else reads budget.json, or calls
    # peek(), which never writes.

    @_serialized
    def remaining(self, now: float) -> float:
        """Charged time left at ``now``, never negative. An observing query (see above).

        Between segments the clock is stopped, and ``now`` changes nothing. During a segment the
        elapsed time counts, less the stall known at the last heartbeat. Once the budget is found
        spent, it counts down to the instant recorded and then stays at 0 until the segment
        closes, whatever is credited meanwhile.
        """

        now = _epoch(now)
        self._observe(now)
        return _left(self._state, now)

    @_serialized
    def deadline(self, now: float) -> float:
        """When the budget runs out. An observing query (see above).

        During a segment this is ``now + remaining(now)`` until the budget is found spent. From
        then on it is the instant it ran out, which never moves again, so the kill grace runs from
        there. Between segments the clock is stopped, so this is where the deadline would fall if
        a segment started at ``now``; ``budget.json`` shows ``null`` instead.
        """

        now = _epoch(now)
        self._observe(now)
        current = self._state.open
        if current is None:
            return now + max(0.0, _balance(self._state))
        return _open_deadline(self._state, current)

    @_serialized
    def warnings(self, now: float) -> dict[str, bool]:
        """For each of the policy's ``warning_minutes``, whether that much or less is left. An
        observing query (see above)."""

        return self._flags(self.remaining(now))

    def _flags(self, left: float) -> dict[str, bool]:
        thresholds = self.policy.budget.warning_minutes
        return {str(minutes): left <= minutes * 60 for minutes in thresholds}

    # --- budget.json -----------------------------------------------------------------------------

    @_serialized
    def public_payload(self, now: float) -> dict[str, Any]:
        """``budget.json`` at ``now``, exactly :data:`PUBLIC_KEYS`. It never names the team. An
        observing query (see above)."""

        now = _epoch(now)
        self._observe(now)
        return self._payload(self._state, now)

    @_serialized
    def peek(self, now: float) -> dict[str, Any]:
        """What ``budget.json`` would say at ``now``, computed without recording anything.

        For out-of-band readers such as status tools. It never freezes the deadline and never
        writes, so it cannot disturb the runner: a spent budget shows as 0 left, with the deadline
        the first observation would record, but nothing is recorded.
        """

        return self._payload(self._state, _epoch(now))

    def _payload(self, state: _State, now: float) -> dict[str, Any]:
        left = _left(state, now)
        current = state.open
        deadline = None if current is None else _open_deadline(state, current)
        return {
            "schema": PUBLIC_SCHEMA,
            "remaining_seconds": left,
            "deadline_utc": None if deadline is None else format_utc(deadline),
            "warnings": self._flags(left),
            "round": state.round_id,
            "written_utc": format_utc(now),
            "revision": state.revision,
        }

    @_serialized
    def write_public(self, path: str | Path, now: float) -> None:
        """Atomically publish ``budget.json`` at ``path`` (mode 0644, so the jail can read it).

        Publish it after every change of state, on every heartbeat, and as soon as a stall ends.
        The kit refuses a file older than ``POLICY.budget.public_max_age_seconds``, and it counts
        down from the last deadline published. ``path`` must lie in the bind-mounted clock
        directory, never in a file bind.
        """

        path = Path(path)
        own = {self.path.resolve(), self._lock_path.resolve()}
        if path.resolve() in own:
            raise ClockError(f"{path} is the clock's own state; budget.json must go elsewhere")
        payload = _encode(self.public_payload(now), sort_keys=False)
        _replace_atomically(path, payload, mode=0o644, directory_mode=0o755)
        _sync_directory(path, "budget.json")

    # --- persistence -----------------------------------------------------------------------------

    @property
    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the clock's ``flock`` for one read-check-write cycle. Not re-entrant."""

        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)  # closing the descriptor releases the lock

    def _commit(self, **changes: Any) -> None:
        proposed = dataclasses.replace(self._state, revision=self._state.revision + 1, **changes)
        _check(proposed)  # a state that breaks an invariant is never written
        with self._locked():
            try:
                on_disk = _parse_state(self.path.read_bytes(), self.path)
            except FileNotFoundError as error:
                raise ClockError(
                    f"{self.path} has disappeared; refusing to recreate an account with charges "
                    "in it"
                ) from error
            # The change was built on revision proposed - 1, whatever this object holds by now:
            # another thread may have committed in between.
            if on_disk.revision != proposed.revision - 1:
                raise ClockError(
                    f"{self.path} is at revision {on_disk.revision}, but this change was built on "
                    f"revision {proposed.revision - 1}: another writer (a second runner, or a "
                    "second thread) changed it, and its charges are not overwritten"
                )
            _replace_atomically(self.path, _state_bytes(proposed), mode=0o600, directory_mode=0o700)
            self._state = proposed  # committed: the file now holds it
            _sync_directory(self.path, f"revision {proposed.revision}")


def _state_bytes(state: _State) -> bytes:
    return _encode(state.as_dict(), sort_keys=True)


# --- the kit's side ------------------------------------------------------------------------------


def format_duration(seconds: float) -> str:
    """``4h12m``, or ``14m59s`` under an hour, rounded down: the time left is never overstated."""

    whole = int(max(0.0, seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{secs:02d}s"


@dataclasses.dataclass(frozen=True)
class PublicBudget:
    """``budget.json`` as the kit reads it.

    ``remaining_seconds`` is the time left when the file was written, at ``written_utc``, from
    state ``revision``. While ``deadline_utc`` is set, the live figure is the deadline minus now:
    see :meth:`remaining_at`. A file is only trusted while it is fresh: see :meth:`stale`.
    """

    remaining_seconds: float
    deadline_utc: str | None
    warnings: tuple[tuple[int, bool], ...]
    round_id: str
    written_utc: str
    revision: int

    @property
    def deadline(self) -> float | None:
        return None if self.deadline_utc is None else parse_utc(self.deadline_utc)

    @property
    def written(self) -> float:
        return parse_utc(self.written_utc)

    def age(self, now: float) -> float:
        """Seconds since the file was written; negative if it is dated after ``now``."""

        return _epoch(now) - self.written

    def stale(self, now: float, *, policy: Policy = POLICY) -> bool:
        """Whether the file is older than ``policy.budget.public_max_age_seconds``, or dated that
        far after ``now``. The runner republishes far more often, so a stale file means the
        organizer has stopped publishing. Whether the clock runs or is stopped makes no
        difference."""

        return abs(self.age(now)) > policy.budget.public_max_age_seconds

    def remaining_at(self, now: float) -> float:
        """The time left at ``now``. Between segments, the stopped figure the file holds."""

        now = _epoch(now)
        deadline = self.deadline
        if deadline is None:
            return self.remaining_seconds
        return max(0.0, min(self.remaining_seconds, deadline - now))

    def expired(self, now: float) -> bool:
        """``t9 submit`` refuses at zero or less (exit code 5)."""

        return self.remaining_at(now) <= 0

    def line(self, now: float) -> str:
        """The budget line every ``t9`` command prints first."""

        left = self.remaining_at(now)
        deadline = self.deadline
        if deadline is None:
            where = "clock stopped: no session is running"
        else:
            where = f"deadline {format_utc(deadline, timespec='seconds')}"
        if left <= 0:
            return f"[budget] time is up ({where})"
        text = f"[budget] {format_duration(left)} left ({where})"
        reached = [minutes for minutes, _ in self.warnings if left <= minutes * 60]
        if reached:
            text += f" -- WARNING: {min(reached)} minutes or less left"
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PUBLIC_SCHEMA,
            "remaining_seconds": self.remaining_seconds,
            "deadline_utc": self.deadline_utc,
            "warnings": {str(minutes): reached for minutes, reached in self.warnings},
            "round": self.round_id,
            "written_utc": self.written_utc,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: object, *, policy: Policy = POLICY) -> PublicBudget:
        """Validate a parsed ``budget.json``. Its warning flags must name exactly the policy's
        thresholds, and each must agree with ``remaining_seconds``."""

        body = _exact_keys(data, PUBLIC_KEYS, "budget.json")
        if body["schema"] != PUBLIC_SCHEMA:
            raise ClockError(f"budget.json has schema {body['schema']!r}, not {PUBLIC_SCHEMA}")
        remaining = _duration(body["remaining_seconds"], "remaining_seconds")
        deadline = body["deadline_utc"]
        if deadline is not None:
            parse_utc(deadline)
        written = body["written_utc"]
        parse_utc(written)
        thresholds = tuple(policy.budget.warning_minutes)
        flags = body["warnings"]
        if not isinstance(flags, Mapping) or set(flags) != {str(m) for m in thresholds}:
            raise ClockError(
                f"budget.json warnings must be flags for exactly {list(thresholds)} minutes, "
                f"got {flags!r}"
            )
        for minutes in thresholds:
            reached = flags[str(minutes)]
            if not isinstance(reached, bool) or reached != (remaining <= minutes * 60):
                raise ClockError(
                    f"budget.json warning {minutes} is {reached!r}, but {remaining} s are left"
                )
        return cls(
            remaining_seconds=remaining,
            deadline_utc=deadline,
            warnings=tuple((minutes, flags[str(minutes)]) for minutes in thresholds),
            round_id=_name(body["round"], "round"),
            written_utc=written,
            revision=_revision(body["revision"], "budget.json revision"),
        )


def read_public(path: str | Path, *, now: float, policy: Policy = POLICY) -> PublicBudget:
    """Read ``budget.json`` as of ``now``, refusing it unless it is fresh.

    The file is read through one open, so a concurrent ``os.replace`` hands over either the old
    file or the new one, whole. Anything missing, corrupt or stale raises :class:`ClockError`
    (:class:`StaleBudgetError` for stale), and ``t9 submit`` refuses on any of them
    (R-SUBMIT-BUDGET).
    """

    path = Path(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError as error:
        raise ClockError(f"no budget has been published at {path}") from error
    except OSError as error:
        raise ClockError(f"cannot read {path}: {error}") from error
    budget = PublicBudget.from_dict(_decode(data, f"budget file {path}"), policy=policy)
    if budget.stale(now, policy=policy):
        age = budget.age(now)
        when = f"{age:.1f} s ago" if age >= 0 else f"{-age:.1f} s in the future"
        raise StaleBudgetError(
            f"budget.json at {path} is stale: written {when} ({budget.written_utc}), and it is "
            f"trusted for {policy.budget.public_max_age_seconds} s"
        )
    return budget


__all__ = [
    "BOOT_ID_PATH",
    "CAUSES",
    "CAUSE_SEPARATOR",
    "CRASH",
    "CREDIT_CAUSES",
    "EPOCH_MAX",
    "EPOCH_MIN",
    "INIT_GATE",
    "ORGANIZER_BUG",
    "PROBE",
    "PUBLIC_KEYS",
    "PUBLIC_NAME",
    "PUBLIC_SCHEMA",
    "RATE_LIMIT",
    "REBOOT",
    "RESTART",
    "SEGMENT_CAUSES",
    "SLACK_SECONDS",
    "STATE_SCHEMA",
    "BudgetClock",
    "ClockError",
    "Credit",
    "DurabilityError",
    "PublicBudget",
    "Segment",
    "StaleBudgetError",
    "current_boot_id",
    "format_duration",
    "format_utc",
    "parse_utc",
    "read_public",
]
