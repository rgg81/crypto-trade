"""What the Top-40 V8 paper desks' operations read (spec §10; plan Task 36).

The watchdog (``scripts/top40v8_paper_watchdog.sh``, through the healthcheck's helper commands),
the healthcheck, the digest and the tearsheets all read through this module, so no two of them can
disagree about a fact:

- **The field.** The deployed desks are the directories of ``paper-top40v8/`` that hold a
  ``desk.json``, never a count typed anywhere. The field is launched once the tournament journal
  holds its ``launch`` record (once-only, R-ONCE-ONLY-EVENTS); before that nothing is fetched or
  ticked.
- **A desk's parity** is ``desk.parity.desk_parity``: the status file the jobs write, never
  re-derived here.
- **The detector's health** is ``delist_watch.detector_health`` over the detector's status file
  (R-DETECTOR-HEALTH): the rule the armed append and the armed ticks apply.
- **The clock** is judged with the live append's own bound (``common.skew_bound`` over the price
  ticker, through the proxy) and its own tolerance: the bar-close grace plus the proxy's one-minute
  cache.
- **Performance comes from each desk's committed ledgers only** (``Desk.ledgers``: rows the
  checkpoint covers), compounded by ``metrics`` exactly as the scorecards are. The reference line
  is BTCUSDT buy-and-hold from the forward store's 00:00 UTC opens, through
  ``kit.btc_benchmark`` (ruling R-BENCHMARK-HELPER): context, never ranked.

Everything here reads. Nothing writes a desk, the forward store, the notices log or the journal,
and nothing takes a desk's lock.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8 import jail, journal, kit, metrics
from crypto_trade.tournament.v8.acquire.proxy import CLOSED_GRACE, ProxyClient, ProxyError
from crypto_trade.tournament.v8.desk import delist_watch, parity, records
from crypto_trade.tournament.v8.desk import notices_log as log_file
from crypto_trade.tournament.v8.desk.common import skew_bound
from crypto_trade.tournament.v8.desk.live_append import PROXY_CACHE
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    CheckpointError,
    DeploymentDriftError,
    DeskError,
)
from crypto_trade.tournament.v8.desk.paper import VETOED, WATERMARK, open_desk
from crypto_trade.tournament.v8.kit import BENCHMARK_LABEL
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.store import CausalStore

# --------------------------------------------------------------------------------------------------
# the layout, relative to the checkout (the scripts' defaults; a test moves the whole root)

PAPER = Path("paper-top40v8")
FORWARD = Path("data/top40v8/live/forward")
NOTICES_LOG = Path("data/top40v8/live/notices/notices.jsonl")
GENERATIONS = Path("data/top40v8/gen")
JOURNAL = Path("tournament/top40-v8/private/journal.jsonl")
LOGS = Path("logs")
WATCHDOG_STATE = LOGS / "v8_watchdog_state.json"
MONITOR_STATE = LOGS / "v8_monitor_state.json"
REARM_STATE = LOGS / "v8_rearm_state.json"
TEARSHEETS = PAPER / "tearsheets"
DIGEST_REPORT = LOGS / "top40v8_digest.md"  # the digest's one fixed output (``--report``)
# The monitor's own cursor into every desk's incidents ledger (ruling I2: every one-shot incident
# is reported at least once): ``{desk: {"desk": its deployment identity, "seq": the last seq
# reported}}`` (review I2-a: keyed by the deployment, not the name).
INCIDENT_CURSOR = LOGS / "v8_monitor_incident_cursor.json"
# R-JOBS-OWN-CRON: the Monday decision and the daily proof are their own cron jobs, each with its
# own lock, its state file (written at the end of every run) and, while it runs, a record of its
# start and its bound.
JOBS = ("decide", "proof")


def job_lock(job: str) -> Path:
    return PAPER / f"{job}.lock"


def job_state(job: str) -> Path:
    return LOGS / f"v8_{job}_state.json"


def job_running(job: str) -> Path:
    return LOGS / f"v8_{job}_running.json"


WATCHDOG_LOCK = PAPER / "watchdog.lock"
ENGINE_LOCK = PAPER / "engine.lock"
WATCHDOG_RUNNING = LOGS / "v8_watchdog_running.json"

HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
# Operational, derived from the cron cadence (``tournament/top40-v8/cron/top40v8.crontab``): the
# watchdog runs twice an hour (T+12 and its retry at T+42), so a desk, the store or the watchdog's
# heartbeat more than two hours behind has missed both runs of an hour at least.
LATE_AFTER_HOURS = 2
# Operational: the monitor runs every six hours; its heartbeat is stale after two missed runs and
# an hour of slack (the watchdog derives the same bound from the same cadence).
MONITOR_CADENCE_HOURS = 6
MONITOR_STALE_AFTER_HOURS = 2 * MONITOR_CADENCE_HOURS + 1
# Operational, derived from the cron: the decide job runs hourly and the proof daily; a job's state
# file is stale after one missed run plus two hours (a test binds the cadences to the template).
JOB_CADENCE_HOURS: Mapping[str, int] = {"decide": 1, "proof": 24}
JOB_STALE_AFTER_HOURS: Mapping[str, int] = {job: h + 2 for job, h in JOB_CADENCE_HOURS.items()}
# The live append's own clock rule: a bar is closed one CLOSED_GRACE after its close by this
# host's clock, and the proxy may serve a price up to a minute old (``live_append.PROXY_CACHE``).
CLOCK_TOLERANCE = CLOSED_GRACE + PROXY_CACHE
# Operational (as R-TRANSPORT-CONSTANTS): how long the clock check waits for the proxy.
CLOCK_DEADLINE_SECONDS = 30.0
# How far back the held-silence check looks: past the termination gap, so a silent life is always
# either found or reported as silent for longer than the gap.
_SILENCE_WINDOW_HOURS = 24 * (POLICY.lifecycle.termination_gap_days + 7)

NOT_DEPLOYED, NOT_LAUNCHED, LAUNCHED = "NOT-DEPLOYED", "NOT-LAUNCHED", "LAUNCHED"
OK, STALE, SKEW, UNMEASURED = "OK", "STALE", "SKEW", "UNMEASURED"
DELIST_PENDING, HELD_SILENT = "DELIST-PENDING", "HELD-SILENT"
TERMINATION_PENDING = "TERMINATION-PENDING"

# The incidents a job writes, by the failure class the monitor names them with (Task 34's
# ``records.INCIDENT_KINDS``; a test keeps the two lists equal).
INCIDENT_CLASSES: Mapping[str, str] = {
    "DELIST-LATE": "DELIST-LAG",
    "BOOK-INVALID": "BOOK-INVALID",
    "DECISION-LATE": "REBALANCE-MISSED",
    "DETECTOR-STALE": "DETECTOR-STALE",
    "SETTLEMENT_WITHOUT_NOTICE": "SETTLEMENT-WITHOUT-NOTICE",
    "DELIVERY_RESIDUAL_POSITION": "DELIVERY-RESIDUAL-POSITION",
    "ruin": "RUIN",
}
# A refusal's error type, by the class the monitor names it with.
REFUSAL_CLASSES: Mapping[str, str] = {
    "CheckpointError": "CHECKPOINT-DRIFT",
    "DeploymentDriftError": "DEPLOYMENT-DRIFT",
    "AppendInvarianceError": "APPEND-INVARIANCE",
    "DecisionParityError": "DECISION-PARITY",
    "PathParityError": "PARITY-BROKEN",
    "HistoricalParityError": "PARITY-BROKEN",
    "DetectorRefusalError": "DETECTOR-STALE",
    "OutOfTimeError": "HUNG-ENGINE",
}
# Classes that are information, not a call for attention.
INFORMATIONAL = ("WAITING", "VETOED", "WORKER-LOST")
# The jobs besides the tick whose failures the status file keeps under their own key (Task 34).
_OTHER_JOBS = ("decide", "path", "proof", "bridge")


class FieldError(RuntimeError):
    """The field cannot be read: the watchdog cannot see what it watches."""


def utc_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").as_unit("us")


def as_utc(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value)  # type: ignore[arg-type]
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.as_unit("us")


def _status(desk_root: Path) -> dict[str, Any]:
    return records.read_status(desk_root)


# --------------------------------------------------------------------------------------------------
# the field


@dataclasses.dataclass(frozen=True)
class Field:
    """The deployed desks, whether the field is launched, and the generation the store grew from."""

    state: str  # NOT-DEPLOYED, NOT-LAUNCHED or LAUNCHED
    detail: str
    desks: tuple[Path, ...]  # relative to the root, sorted
    generation: Path | None  # relative to the root, once launched


def desk_roots(root: Path) -> tuple[Path, ...]:
    """Every deployed desk under ``root/paper-top40v8`` (a directory holding a ``desk.json``),
    sorted by name; relative to ``root``."""

    paper = Path(root) / PAPER
    if not paper.is_dir():
        return ()
    found = sorted(path for path in paper.iterdir() if (path / records.DESK_FILE).is_file())
    return tuple(path.relative_to(root) for path in found)


def launch_records(root: Path) -> int:
    """How many ``launch`` records the tournament journal holds (0 when there is no journal).
    ``journal.JournalError`` when the journal does not verify."""

    path = Path(root) / JOURNAL
    if not path.exists():
        return 0
    return sum(1 for _ in journal.iter_events(path, "launch"))


def read_field(root: Path) -> Field:
    """The field at ``root``; ``FieldError`` when a record it depends on cannot be read."""

    root = Path(root)
    desks = desk_roots(root)
    try:
        launches = launch_records(root)
    except journal.JournalError as error:
        raise FieldError(f"the tournament journal does not verify: {error}") from error
    if not desks:
        detail = f"no deployed desk under {PAPER}/ (top40v8_paper_deploy.py has not run)"
        if launches:
            detail += "; yet the journal holds a launch record"
        return Field(NOT_DEPLOYED, detail, (), None)
    if not launches:
        return Field(
            NOT_LAUNCHED,
            f"{len(desks)} desk(s) deployed but not launched: no launch record in {JOURNAL}",
            desks,
            None,
        )
    bases = {}
    for desk in desks:
        try:
            record = records.read_json(root / desk / records.DESK_FILE)
            bases[desk.name] = str(record["binding"]["base"])
        except (OSError, KeyError, TypeError, CheckpointError) as error:
            raise FieldError(f"{desk / records.DESK_FILE} does not read: {error}") from error
    if len(set(bases.values())) != 1:
        raise FieldError(f"the desks are bound to different forward-store bases: {bases}")
    base = next(iter(bases.values()))
    if not base or "/" in base or base.startswith("."):
        raise FieldError(f"the desks' base {base!r} is not a generation id")
    return Field(LAUNCHED, f"{len(desks)} desk(s) launched", desks, GENERATIONS / base)


def budgets() -> dict[str, str]:
    """Each job's outer ``timeout`` (``timeout -k <kill_grace> <budget>``), from the policy."""

    paper = POLICY.paper
    return {
        "budget_tick": f"{paper.tick_timeout_minutes}m",
        "budget_decide": f"{paper.decision_timeout_minutes}m",
        "budget_proof": f"{paper.proof_timeout_minutes}m",
        "kill_grace": f"{paper.tick_kill_grace_seconds}s",
    }


def write_json_atomic(path: Path, body: Mapping[str, Any]) -> None:
    """``body`` as JSON at ``path``, through a temporary file in the same directory and a rename,
    so no reader ever sees half of it."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(body, out, indent=1, sort_keys=True, default=str)
            out.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        body = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


# --------------------------------------------------------------------------------------------------
# the detector


def detector_verdict(root: Path, now: pd.Timestamp) -> tuple[str, str]:
    """``(OK | STALE, detail)`` from the detector's status file (``<log>.status.json``), judged at
    ``now`` with ``delist_watch.detector_health`` -- the rule the armed jobs apply. A missing or
    unreadable status file, or a detector that refused its own log, is STALE."""

    path = log_file.status_path(Path(root) / NOTICES_LOG)
    try:
        status = json.loads(path.read_bytes())
    except FileNotFoundError:
        return STALE, f"no detector status file {path.name}: the detector has never run"
    except (OSError, ValueError) as error:
        return STALE, f"the detector status file does not read: {error}"
    if not isinstance(status, dict):
        return STALE, "the detector status file is not a JSON object"
    if status.get("state") == "REFUSED":
        reasons = "; ".join(str(r) for r in status.get("reasons") or ()) or "no reason given"
        return STALE, f"the detector refused its notices log: {reasons}"
    started, completed = status.get("last_started_at"), status.get("last_completed_at")
    try:
        health = delist_watch.detector_health(
            None
            if started is None
            else {"started_at": started, "cms_outage_since": status.get("cms_outage_since")},
            None if completed is None else {"completed_at": completed},
            now,
        )
    except (TypeError, ValueError) as error:
        return STALE, f"the detector status file holds an unreadable time: {error}"
    if health.state != OK:
        return STALE, "; ".join(health.reasons)
    return OK, f"the newest complete cycle ended {completed}; stale after {health.stale_after}"


# --------------------------------------------------------------------------------------------------
# the clock


def measure_skew(proxy_url: str, *, deadline_seconds: float = CLOCK_DEADLINE_SECONDS) -> float:
    """Seconds this host's clock runs ahead of Binance's at most (negative: behind), from the price
    ticker through the proxy (``common.skew_bound``). ``ProxyError`` when the proxy cannot answer,
    ``ValueError`` when the ticker holds no price."""

    deadline = time.monotonic() + deadline_seconds
    with ProxyClient(proxy_url, deadline_monotonic=deadline) as proxy:
        bound = skew_bound(proxy.ticker_price())
    if bound is None:
        raise ValueError("the price ticker holds no price")
    return bound


def clock_verdict(skew: float | None, error: str | None = None) -> tuple[str, str]:
    """``(OK | SKEW | UNMEASURED, detail)``: SKEW beyond ``CLOCK_TOLERANCE`` either way."""

    tolerance = CLOCK_TOLERANCE.total_seconds()
    if skew is None:
        return UNMEASURED, f"the clock could not be measured through the proxy: {error}"
    detail = f"host clock {skew:+.1f} s against Binance's (tolerance {tolerance:g} s)"
    return (SKEW, detail) if abs(skew) > tolerance else (OK, detail)


def check_clock(proxy_url: str) -> tuple[str, str]:
    try:
        return clock_verdict(measure_skew(proxy_url))
    except (ProxyError, ValueError) as error:
        return clock_verdict(None, f"{type(error).__name__}: {error}")


# --------------------------------------------------------------------------------------------------
# after a tick: what the watchdog classifies


def held(desks: Sequence[Path], root: Path) -> dict[str, list[str]]:
    """Symbol -> the desks (and members) that hold it, from each desk's status file."""

    holders: dict[str, list[str]] = {}
    for desk in desks:
        status = _status(Path(root) / desk)
        for member, symbols in sorted(dict(status.get("held") or {}).items()):
            for symbol in symbols:
                holders.setdefault(str(symbol), []).append(f"{desk.name}/{member}")
    return dict(sorted(holders.items()))


def delist_pending(desks: Sequence[Path], root: Path) -> list[str]:
    """Every adopted delisting exit a member still holds (the status file's ``exits``): a held
    symbol with a notice whose exit is pending -- scheduled, or ``due`` (its hour processed and the
    close still deferred)."""

    found = []
    for desk in desks:
        for exit_ in _status(Path(root) / desk).get("exits") or ():
            when = (
                "overdue: its exit hour is processed and it is still held"
                if exit_.get("due")
                else "scheduled"
            )
            found.append(
                f"{desk.name} {exit_.get('symbol')} held by {','.join(exit_.get('held_by') or ())}"
                f" exit {exit_.get('exit_time')} ({when}; notice {exit_.get('notice_id')}"
                f"{', late' if exit_.get('late') else ''})"
            )
    return found


def held_silence(
    root: Path, desks: Sequence[Path], *, hours: int = POLICY.paper.held_silence_alert_hours
) -> list[str]:
    """Every held symbol whose last traded bar ended more than ``hours`` before the forward store's
    horizon (R-FORWARD-TERMINATION's early warning): it marks at a stale close until the
    termination gap makes it a no-notice termination."""

    return _held_silence(root, desks, hours=hours, report_unknown=True)


def termination_pending(root: Path, desks: Sequence[Path]) -> list[str]:
    """Held lives within one held-silence alert interval of the termination gap."""
    hours = max(
        0, 24 * POLICY.lifecycle.termination_gap_days - POLICY.paper.held_silence_alert_hours
    )
    return _held_silence(root, desks, hours=hours, report_unknown=False)


def _held_silence(
    root: Path, desks: Sequence[Path], *, hours: int, report_unknown: bool
) -> list[str]:
    holders = held(desks, root)
    if not holders:
        return []
    store = CausalStore.open(Path(root) / FORWARD, kind="forward", verify=False)
    symbols = list(store.symbols)
    traded = store.raw_array("traded")
    rows = traded.shape[0]
    first = max(0, rows - _SILENCE_WINDOW_HOURS)
    window = np.asarray(traded[first:rows], dtype=np.bool_)
    hours_index = store.hours
    limit = pd.Timedelta(hours=hours)
    found = []
    for symbol, by in holders.items():
        who = ", ".join(by)
        if symbol not in symbols:
            if report_unknown:
                found.append(f"{symbol} (held by {who}) is not a column of the forward store")
            continue
        seen = np.flatnonzero(window[:, symbols.index(symbol)])
        if not seen.size:
            if not report_unknown and rows - first <= hours:
                continue
            found.append(
                f"{symbol} (held by {who}): no traded bar in the last {rows - first} hours "
                f"before {store.end}"
            )
            continue
        last = hours_index[first + int(seen[-1])]
        silence = store.end - (last + HOUR)
        if silence > limit:
            found.append(
                f"{symbol} (held by {who}): no traded bar for {silence / HOUR:.0f} h (the last "
                f"opened {last}; store horizon {store.end}; alert after {hours} h)"
            )
    return found


def classify(root: Path, desks: Sequence[Path], now: pd.Timestamp) -> list[tuple[str, str]]:
    """The watchdog's post-tick findings, ``(kind, detail)``: DELIST-PENDING (a state), HUNG-ENGINE
    for a job whose lock is held beyond its bound (a state), and alerts -- HELD-SILENT, the desks'
    status (DECISION-LATE, DECISION-PARITY, PROOF-UNVERIFIED, DATA-STALE) and the decide and proof
    jobs' own state files (R-JOBS-OWN-CRON)."""

    return (
        [(DELIST_PENDING, line) for line in delist_pending(desks, root)]
        + [(HELD_SILENT, line) for line in held_silence(root, desks)]
        + [(TERMINATION_PENDING, line) for line in termination_pending(root, desks)]
        + status_findings(root, desks, now)
        + job_findings(root, now, desks)
    )


# --------------------------------------------------------------------------------------------------
# locks: who holds one, since when (M3; R-JOBS-OWN-CRON)


def lock_holder(path: Path) -> int | None:
    """The pid ``/proc/locks`` names for an ``flock`` on ``path`` (None: nobody holds it). Read,
    never by taking the lock, so checking it can never make a job defer. The pid is the process
    that took the lock: for a shell's ``flock -n FD`` that is the short-lived ``flock`` utility,
    for ``flock FILE CMD`` the utility that waits on CMD."""

    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    key = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
    for line in Path("/proc/locks").read_text().splitlines():
        parts = line.split()
        if "->" in parts:  # a process waiting for the lock, not holding it
            continue
        if len(parts) >= 6 and parts[1] == "FLOCK" and parts[5] == key:
            return int(parts[4])
    return None


def lock_held(path: Path) -> bool:
    return lock_holder(path) is not None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_age(pid: int, now: pd.Timestamp) -> float | None:
    """Seconds from process ``pid``'s start to ``now`` (the time judged at, as every other age
    here), or None when it is gone."""

    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        boot = next(
            float(line.split()[1])
            for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime ")
        )
    except (OSError, StopIteration, ValueError):
        return None
    ticks = float(stat[stat.rfind(")") + 2 :].split()[19])
    return max(0.0, now.timestamp() - (boot + ticks / os.sysconf("SC_CLK_TCK")))


@dataclasses.dataclass(frozen=True)
class LockInfo:
    held: bool
    pid: int | None  # the holder: the runner's own record, else the pid /proc/locks names
    age_seconds: float | None
    bound_seconds: float | None  # the longest the holder may hold it

    @property
    def stale(self) -> bool:
        return (
            self.held
            and self.age_seconds is not None
            and self.bound_seconds is not None
            and self.age_seconds > self.bound_seconds
        )

    def describe(self) -> str:
        if not self.held:
            return "free"
        if self.age_seconds is None:
            return "held (its holder's age is unknown)"
        bound = "" if self.bound_seconds is None else f", bound {self.bound_seconds / 60:.0f} min"
        return f"held by pid {self.pid} for {self.age_seconds / 60:.0f} min{bound}"


def lock_info(
    lock: Path, record: Path, now: pd.Timestamp, *, bound_seconds: float | None = None
) -> LockInfo:
    """The lock's state and its holder's age: from the record the runner that took it wrote
    (``{"pid", "started_at" (epoch s), "bound_seconds"}``, removed when it ends) while that runner
    lives; else from the age of the process ``/proc/locks`` names, with ``bound_seconds``."""

    holder = lock_holder(lock)
    if holder is None:
        return LockInfo(False, None, None, None)
    body = _read_json(record)
    if body is not None:
        try:
            pid, started, bound = (
                int(body["pid"]),
                float(body["started_at"]),
                float(body["bound_seconds"]),
            )
        except (KeyError, TypeError, ValueError):
            body = None
        else:
            if _alive(pid):
                return LockInfo(True, pid, max(0.0, now.timestamp() - started), bound)
    return LockInfo(True, holder, _process_age(holder, now), bound_seconds)


# --------------------------------------------------------------------------------------------------
# the jobs' own state files, and what the desks' status files say about them


# The longest a helper of the job runner may take (``top40v8_paper_job.sh``: HELPER_TIMEOUT_S).
HELPER_TIMEOUT_SECONDS = 300
RUNNING = "RUNNING"


def is_note(found: str) -> bool:
    """A finding that informs and asks nothing: a job running inside its bound."""

    return found.split("(", 1)[0] in {f"{job.upper()}-{RUNNING}" for job in JOBS}


def job_bound_seconds(job: str, desks: int) -> int:
    """The longest a decide or proof run over ``desks`` desks may hold its lock: every desk's
    outer ``timeout`` and its kill grace, and three helpers -- the bound the job runner itself
    records (``top40v8_paper_job.sh``: BOUND_S), so a holder without a record (a run by hand) is
    held to it too."""

    paper = POLICY.paper
    minutes = {"decide": paper.decision_timeout_minutes, "proof": paper.proof_timeout_minutes}
    per_desk = minutes[job] * 60 + paper.tick_kill_grace_seconds
    return desks * per_desk + 3 * HELPER_TIMEOUT_SECONDS


def job_findings(root: Path, now: pd.Timestamp, desks: Sequence[Path]) -> list[tuple[str, str]]:
    """What the watchdog reads about the decide and proof jobs (R-JOBS-OWN-CRON): ``HUNG-ENGINE``
    for a job whose lock has been held beyond its bound (the record's, else
    ``job_bound_seconds``: a lock taken by hand is held to the job's own bound); an alert for a
    job that never ran, whose state file is older than its cadence plus two hours, whose last run
    did not end DONE, or that died mid-run (its running record left, its lock free). A job whose
    lock is held inside its bound is running, not late: ``<JOB>-RUNNING`` (a note, never an alert)
    stands where NEVER-RAN or STALE would."""

    root = Path(root)
    found: list[tuple[str, str]] = []
    for job in JOBS:
        name = job.upper()
        info = lock_info(
            root / job_lock(job),
            root / job_running(job),
            now,
            bound_seconds=job_bound_seconds(job, len(desks)),
        )
        running = info.held and not info.stale
        if info.stale:
            found.append(("HUNG-ENGINE", f"the {job} job's lock is {info.describe()}"))
        elif not info.held and (root / job_running(job)).exists():
            found.append((f"{name}-DIED", "its running record is left and its lock is free"))
        state = root / job_state(job)
        age = heartbeat_age_hours(state, now)
        limit = JOB_STALE_AFTER_HOURS[job]
        if running and (age is None or age > limit):
            last = f"no {state.name}" if age is None else f"{state.name} is {age:.1f} h old"
            found.append((f"{name}-{RUNNING}", f"its lock is {info.describe()}; {last}"))
        elif age is None:
            found.append((f"{name}-NEVER-RAN", f"no {state.name}"))
        elif age > limit:
            found.append((f"{name}-STALE", f"{state.name} is {age:.1f} h old, bound {limit} h"))
        if age is None:
            continue
        body = _read_json(state) or {}
        outcome = str(body.get("state") or "UNREADABLE")
        if outcome not in ("DONE", "NEVER-STARTED"):
            detail = " ".join(str(body.get("detail") or "").split())[:240]
            found.append((f"{name}-{outcome}", detail))
    return found


def status_findings(root: Path, desks: Sequence[Path], now: pd.Timestamp) -> list[tuple[str, str]]:
    """The desks' status files, as alerts: a Monday still undecided (DECISION-LATE, re-raised by
    every tick that waits), a decision parity BROKEN, a proof UNVERIFIED, and a store whose horizon
    the desks last saw is more than ``LATE_AFTER_HOURS`` behind the hour (DATA-STALE)."""

    found: list[tuple[str, str]] = []
    ends = []
    for desk in desks:
        status = _status(Path(root) / desk)
        kinds = [str(i.get("kind")) for i in status.get("incidents") or () if isinstance(i, dict)]
        if "DECISION-LATE" in kinds:
            found.append(("DECISION-LATE", f"{desk.name}: {status.get('waiting') or 'waiting'}"))
        proof = status.get("proof") or {}
        decision = (status.get("parity") or {}).get("decision") or {}
        if proof.get("in_force") == "BROKEN" or decision.get("state") == "BROKEN":
            detail = " ".join(str(decision.get("detail") or "").split())[:200]
            found.append(("DECISION-PARITY", f"{desk.name} BROKEN: {detail}"))
        elif proof.get("in_force") == "UNVERIFIED":
            alert = ", ALERT" if proof.get("alert") else ""
            found.append(
                (
                    "PROOF-UNVERIFIED",
                    f"{desk.name}: {proof.get('cause') or 'no cause'}, "
                    f"{proof.get('unverified_days', 0)} d{alert}",
                )
            )
        end = (status.get("store") or {}).get("end")
        if end:
            ends.append(as_utc(end))
    if ends:
        end = max(ends)
        behind = int((now.floor("h") - end) // HOUR)
        if behind > LATE_AFTER_HOURS:
            found.append(
                ("DATA-STALE", f"the desks last saw the store end at {end}, {behind} h behind")
            )
    return found


# --------------------------------------------------------------------------------------------------
# the incidents ledger, since the monitor's own cursor (I2)


def desk_identity(root: Path, desk: Path) -> str:
    """A deployment's identity: the sha256 of its deploy record (``desk.json``, written once at
    deploy and stamped with the deploy's time). A desk redeployed under the same name -- the
    recovery path for a replaced notices log -- is another deployment, its ledgers new."""

    return hashlib.sha256((Path(root) / desk / records.DESK_FILE).read_bytes()).hexdigest()


def read_cursor(root: Path) -> dict[str, dict[str, Any]]:
    """The monitor's cursor: ``{desk name: {"desk": its deployment identity, "seq": the last seq
    reported}}``. An entry in any other shape names no deployment, so it is dropped (its desk's
    incidents are reported again rather than skipped)."""

    body = _read_json(Path(root) / INCIDENT_CURSOR) or {}
    return {
        str(name): {"desk": entry["desk"], "seq": entry["seq"]}
        for name, entry in body.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("desk"), str)
        and isinstance(entry.get("seq"), int)
        and not isinstance(entry.get("seq"), bool)
    }


def incidents_since(
    root: Path, desks: Sequence[Path], cursor: Mapping[str, Mapping[str, Any]],
    *, max_rows: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    """Every committed incident of every desk after the cursor (``read_cursor``): the rows, the
    cursor advanced past them, and the desks whose record does not verify (their cursor is not
    advanced). The cursor is keyed by the deployment, not the name (review I2-a): a desk
    redeployed under the same name starts from its first incident. Optional ``max_rows`` is
    divided into equal positive per-desk quotas; busy desks cannot starve later desks. Only
    selected rows advance a cursor. Omission preserves the unlimited read API."""

    if max_rows is not None and (
        type(max_rows) is not int or max_rows < max(1, len(desks))
    ):
        raise ValueError("incident row budget must allow at least one row per desk")
    quota = None if max_rows is None else max_rows // max(1, len(desks))
    rows: list[dict[str, Any]] = []
    advanced = {name: dict(entry) for name, entry in cursor.items()}
    unreadable = []
    for desk in desks:
        try:
            opened = open_desk(Path(root) / desk)
            ledger = opened.ledgers(opened.checkpoint())["incidents"]
            identity = desk_identity(root, desk)
        except (DeskError, OSError) as error:
            unreadable.append(f"{desk.name}: {type(error).__name__}: {str(error)[:160]}")
            continue
        entry = cursor.get(desk.name) or {}
        last = int(entry["seq"]) if entry.get("desk") == identity else -1
        new = ledger[ledger["seq"] > last].sort_values("seq")
        if quota is not None:
            new = new.head(quota)
        for row in new.itertuples(index=False):
            rows.append(
                {
                    "desk": desk.name,
                    "seq": int(row.seq),
                    "time": records.iso(row.time),
                    "kind": str(row.kind),
                    "class": INCIDENT_CLASSES.get(str(row.kind), f"INCIDENT({row.kind})"),
                    "member": str(row.member),
                    "symbol": str(row.symbol),
                    "detail": " ".join(str(row.detail).split())[:400],
                }
            )
        seq = int(new["seq"].max()) if len(new) else last
        advanced[desk.name] = {"desk": identity, "seq": seq}
    return rows, advanced, unreadable


# --------------------------------------------------------------------------------------------------
# the pinned CLI the monitor session runs (ruling R-MONITOR-PINNED-CLI)

TOOLCHAIN = Path("tournament/top40-v8/private/toolchain.json")


@dataclasses.dataclass(frozen=True)
class PinnedCli:
    path: Path
    version: str
    sha256: str


def pinned_cli(root: Path) -> PinnedCli:
    """The V8-owned copy of the CLI (Task 25): ``<stage root>/bin/codex-<policy version>``, a
    regular file whose sha256 is the one the checkout's toolchain record holds, checked by
    ``jail.verify_pinned_cli`` -- never the ``codex`` on ``PATH``, which updates itself.
    ``jail.JailError`` (or ``OSError``) names what does not verify."""

    version = POLICY.agents.cli_version
    cli = Path(jail.STAGE_ROOT) / "bin" / f"codex-{version}"
    digest = jail.verify_pinned_cli(cli, version=version, toolchain=Path(root) / TOOLCHAIN)
    return PinnedCli(cli, version, digest)


# --------------------------------------------------------------------------------------------------
# the managed crontab block (rulings R-CRON-BLOCK-STRICT, R-CRON-MARK-CHECKOUT)
#
# The crontab belongs to every project on this host, so it is handled as BYTES: a line is what lies
# between two b"\n", every foreign line is kept exactly as it is (a CRLF ending, a lone CR inside a
# command, a byte that is not UTF-8, a missing final newline) and is never decoded. Only the
# managed block's own lines are read as text.

MARK_TEXT = "Top-40 V8 desks (managed)"
CRON_ABSENT, CRON_INSTALLED, CRON_DRIFT, CRON_MALFORMED, CRON_FOREIGN = (
    "ABSENT",
    "INSTALLED",
    "DRIFT",
    "MALFORMED",
    "FOREIGN",
)
# A line inside the block that names any of these is another project's, whatever else it says.
_FOREIGN = (
    "top40v5",
    "top40-v5",
    "top40v6",
    "top40-v6",
    "cup50",
    "cup-50",
    "metals",
    "tradfi",
    "portfolio_",
    "team09",
    "team12",
    "top40_v4",
)
# A well-formed mark: ``# BEGIN|END <MARK_TEXT> checkout=<absolute path>``. The checkout is the
# block's owner (R-CRON-MARK-CHECKOUT): a block marked for another checkout is never this one's.
_MARK = re.compile(rb"# (BEGIN|END) " + re.escape(MARK_TEXT.encode()) + rb" checkout=(/\S+)")
# An absolute path in a command: a "/" that does not continue a word, a "~", "$VAR" or "*/n".
_ABSOLUTE = re.compile(r"(?<![\w.~$}*\-])/[^\s'\";&|<>()`]*")
_SYSTEM_PATHS = ("/bin/", "/usr/bin/", "/usr/local/bin/", "/dev/null")


class CronTemplateError(ValueError):
    """The template is not a managed block of this checkout: nothing can be judged against it."""


def cron_marks(checkout: str | Path) -> tuple[str, str]:
    """The BEGIN and END lines of the block owned by ``checkout``."""

    return (f"# BEGIN {MARK_TEXT} checkout={checkout}", f"# END {MARK_TEXT} checkout={checkout}")


@dataclasses.dataclass(frozen=True)
class CronTemplate:
    checkout: str  # as its marks spell it
    begin: bytes
    end: bytes
    lines: frozenset[bytes]  # every line of the template, without its newline
    body: bytes


def cron_template(template: bytes, root: Path) -> CronTemplate:
    """The template, checked: UTF-8 with no CR, its first line the BEGIN mark and its last the END
    mark of one checkout, which is ``root`` (``CronTemplateError`` otherwise: a template copied to
    another checkout arms nothing)."""

    try:
        text = template.decode("utf-8")
    except UnicodeDecodeError as error:
        raise CronTemplateError(f"the template is not UTF-8 ({error})") from None
    if "\r" in text or not text.endswith("\n"):
        raise CronTemplateError("the template holds a CR or does not end with a newline")
    lines = text.encode().split(b"\n")[:-1]
    first = _MARK.fullmatch(lines[0]) if lines else None
    last = _MARK.fullmatch(lines[-1]) if lines else None
    if (
        first is None
        or last is None
        or first.group(1) != b"BEGIN"
        or last.group(1) != b"END"
        or first.group(2) != last.group(2)
        or any(MARK_TEXT.lower().encode() in line.lower() for line in lines[1:-1])
    ):
        raise CronTemplateError(
            f"the template is not one managed block: its first and last lines must be "
            f"{cron_marks('<this checkout>')}"
        )
    checkout = first.group(2).decode()
    here = Path(root).resolve()
    if Path(checkout).resolve() != here:
        raise CronTemplateError(
            f"the template's marks name checkout {checkout}, but this checkout is {here}: a "
            "checkout that was moved or copied arms nothing (never move the checkout)"
        )
    return CronTemplate(checkout, lines[0], lines[-1], frozenset(lines), template)


@dataclasses.dataclass(frozen=True)
class CronBlock:
    state: str  # ABSENT, INSTALLED, DRIFT, MALFORMED or FOREIGN
    detail: str
    outside: bytes | None  # every byte outside the block, in order (None: refused)
    merged: bytes | None  # the crontab with the template in the block's place (None: refused)


def _show(line: bytes) -> str:
    return repr(line.decode("utf-8", errors="backslashreplace"))[:120]


def _v8_line(line: bytes, template: CronTemplate) -> bool:
    """A line that may stand inside this checkout's block: blank, a line of the template, or a
    line of this checkout's own (UTF-8, no CR, naming top40v8 and nothing foreign, every absolute
    path it names under this checkout or a system binary)."""

    if line in template.lines or not line.strip(b" \t"):
        return True
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if "\r" in text or "\x00" in text:
        return False
    rest = text.replace(template.checkout, "<checkout>").lower()
    if "top40v8" not in rest or any(word in rest for word in _FOREIGN):
        return False
    paths = _ABSOLUTE.findall(text)
    ours = [p for p in paths if p == template.checkout or p.startswith(template.checkout + "/")]
    return bool(ours) and all(p in ours or p.startswith(_SYSTEM_PATHS) for p in paths)


def cron_block(current: bytes, template: bytes, root: Path) -> CronBlock:
    """The managed block of the crontab ``current`` (bytes) against ``template`` (R-CRON-BLOCK-
    STRICT, R-CRON-MARK-CHECKOUT); ``CronTemplateError`` when the template is not this checkout's.

    Well-formed is exactly one BEGIN line and one END line exactly as the template writes them
    (they name this checkout), BEGIN first, and nothing between them but this checkout's V8 lines.
    No mark at all is ABSENT. A block marked for another checkout -- alone or beside this one's --
    is FOREIGN: never this checkout's to replace. Anything else -- a missing or second mark, END
    before BEGIN, a line that carries the mark's text without being a mark (a trailing space or
    CR, another case, no checkout), a line inside that is foreign, names another checkout, is not
    UTF-8 or holds a CR -- is MALFORMED. Nothing may be written over FOREIGN or MALFORMED.
    ``merged`` puts the template in the block's own place (or after the last line when absent),
    every other byte as it was."""

    plan = cron_template(template, root)
    lines = current.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
        lines = [line + b"\n" for line in lines]
    else:  # the last line has no newline
        lines = [line + b"\n" for line in lines[:-1]] + [lines[-1]]
    texts = [line[:-1] if line.endswith(b"\n") else line for line in lines]
    begins = [i for i, text in enumerate(texts) if text == plan.begin]
    ends = [i for i, text in enumerate(texts) if text == plan.end]
    others: dict[str, list[int]] = {}
    inexact = []
    for i, text in enumerate(texts):
        if i in begins or i in ends or MARK_TEXT.lower().encode() not in text.lower():
            continue
        mark = _MARK.fullmatch(text)
        if mark is None:
            inexact.append(i + 1)
        else:
            others.setdefault(mark.group(2).decode("utf-8", "backslashreplace"), []).append(i + 1)

    def refused(state: str, why: str) -> CronBlock:
        return CronBlock(state, why, None, None)

    if inexact:
        return refused(
            CRON_MALFORMED,
            "a line carries the mark's text without being a mark of this or another checkout "
            f"(lines {', '.join(map(str, inexact))})",
        )
    if others:
        named = "; ".join(
            f"{path} (lines {', '.join(map(str, at))})" for path, at in sorted(others.items())
        )
        return refused(
            CRON_FOREIGN,
            f"the crontab holds the Top-40 V8 block of another checkout: {named}; this checkout "
            f"is {plan.checkout}",
        )
    if not begins and not ends:
        # The only byte ever added: the newline that ends a last line which had none.
        joint = b"" if not current or current.endswith(b"\n") else b"\n"
        return CronBlock(
            CRON_ABSENT, "no managed block", current + joint, current + joint + plan.body
        )
    if len(begins) != 1 or len(ends) != 1:
        return refused(
            CRON_MALFORMED, f"{len(begins)} BEGIN and {len(ends)} END marks, not one of each"
        )
    begin, end = begins[0], ends[0]
    if end < begin:
        return refused(CRON_MALFORMED, f"END (line {end + 1}) before BEGIN (line {begin + 1})")
    foreign = [
        f"line {i + 1}: {_show(texts[i])}"
        for i in range(begin + 1, end)
        if not _v8_line(texts[i], plan)
    ]
    if foreign:
        return refused(
            CRON_MALFORMED,
            f"a line inside the block is not a V8 line of this checkout ({'; '.join(foreign[:3])})",
        )
    prefix, suffix = b"".join(lines[:begin]), b"".join(lines[end + 1 :])
    block = b"".join(lines[begin : end + 1])
    state = CRON_INSTALLED if block == plan.body else CRON_DRIFT
    detail = "the block is the template" if state == CRON_INSTALLED else "the block differs"
    return CronBlock(state, detail, prefix + suffix, prefix + plan.body + suffix)


# --------------------------------------------------------------------------------------------------
# integrity: the healthcheck's classes, per desk and for the field


@dataclasses.dataclass(frozen=True)
class DeskHealth:
    name: str
    classes: tuple[str, ...]
    state: str | None
    parity: Mapping[str, Any]
    proof: Mapping[str, Any]
    lag_hours: int | None
    checkpoint: str | None
    checked_at: str | None

    @property
    def broken(self) -> bool:
        return any(c.startswith(("PARITY-BROKEN", "DECISION-PARITY")) for c in self.classes)

    @property
    def attention(self) -> bool:
        return any(not c.startswith(INFORMATIONAL) for c in self.classes)


def _error_class(entry: Mapping[str, Any], job: str) -> str | None:
    """A failed job's class: its error type's (``REFUSAL_CLASSES``), else its state's."""

    state = entry.get("state")
    if state not in ("REFUSED", "TRANSIENT"):
        return None
    error = entry.get("error") or {}
    kind = str(error.get("type") or "unknown")
    label = REFUSAL_CLASSES.get(kind, str(state))
    message = str(error.get("message") or "")[:120]
    return f"{label}({job}: {kind}: {message})"


def desk_health(root: Path, desk: Path, now: pd.Timestamp) -> DeskHealth:
    """The integrity classes of one desk at ``now``. Never performance."""

    desk_root = Path(root) / desk
    classes: list[str] = []
    checkpoint, ledgers = None, None
    try:
        opened = open_desk(desk_root)
    except DeploymentDriftError as error:
        classes.append(f"DEPLOYMENT-DRIFT({str(error)[:160]})")
        opened = None
    if opened is not None:
        try:  # the checkpoint's hash and chain, and every ledger against its committed digest
            checkpoint = opened.checkpoint()
            ledgers = opened.ledgers(checkpoint)
        except DeskError as error:
            checkpoint = None
            classes.append(f"CHECKPOINT-DRIFT({type(error).__name__}: {str(error)[:160]})")
    checkpoint_time = None if checkpoint is None else checkpoint.time
    if opened is not None and ledgers is not None:
        vetoed = current_vetoes(opened.vetoes, ledgers["books"])
        if vetoed:
            classes.append(f"VETOED({','.join(vetoed)})")
    status = _status(desk_root)
    parities = parity.desk_parity(desk_root)
    if parities["path"].get("state") == parity.BROKEN:
        classes.append(f"PARITY-BROKEN(path: {str(parities['path'].get('detail'))[:160]})")
    if parities["decision"].get("state") == parity.BROKEN:
        classes.append(f"DECISION-PARITY(BROKEN: {str(parities['decision'].get('detail'))[:160]})")
    proof = dict(status.get("proof") or {})
    if proof.get("in_force") == parity.UNVERIFIED:
        alert = ", ALERT" if proof.get("alert") else ""
        classes.append(
            f"PROOF-UNVERIFIED({proof.get('cause') or 'no cause'}, "
            f"{proof.get('unverified_days', 0)} d{alert})"
        )
    state = status.get("state")
    for job, entry in [("tick", status), *((j, status.get(j) or {}) for j in _OTHER_JOBS)]:
        found = _error_class(entry, job)
        if found:
            classes.append(found)
    kinds = [str(i.get("kind")) for i in status.get("incidents") or () if isinstance(i, Mapping)]
    kinds += [str(i.get("kind")) for i in (status.get("decide") or {}).get("incidents") or () if i]
    for kind in dict.fromkeys(kinds):
        classes.append(INCIDENT_CLASSES.get(kind, f"INCIDENT({kind})"))
    for exit_ in status.get("exits") or ():
        classes.append(
            f"{DELIST_PENDING}({exit_.get('symbol')} exit {exit_.get('exit_time')}"
            f"{', overdue' if exit_.get('due') else ''})"
        )
    waiting = status.get("waiting")
    if waiting:
        classes.append(f"WAITING({str(waiting)[:120]})")
    lag = None
    if checkpoint_time is not None:
        horizon = (now - WATERMARK).floor("h")
        lag = max(0, int((horizon - checkpoint_time) // HOUR))
        if lag > LATE_AFTER_HOURS:
            classes.append(f"HOURLY-GAP({lag} h behind the watermark {horizon})")
    if ledgers is not None:
        books = ledgers["books"]
        lost = books[books["worker_lost"].astype(bool)]
        if len(lost):
            weeks = lost.drop_duplicates(["member", "decision_time"])
            classes.append(f"WORKER-LOST({len(weeks)} week(s): skipped by every replay)")
    return DeskHealth(
        name=desk.name,
        classes=tuple(classes),
        state=None if state is None else str(state),
        parity=parities,
        proof=proof,
        lag_hours=lag,
        checkpoint=records.iso(checkpoint_time),
        checked_at=status.get("checked_at"),
    )


def current_vetoes(vetoes: Mapping[str, Any], books: pd.DataFrame) -> list[str]:
    """The lanes still vetoed (cash): bound as vetoed at deploy, and not re-enabled -- the latest
    week the books ledger holds for the lane is a ``vetoed`` week, or none is published yet. A
    journaled ``user_decision {sleeve_reenabled}`` shows as a decided week (M6)."""

    still = []
    for lane in sorted(vetoes):
        rows = books[books["member"] == lane]
        if rows.empty:
            still.append(lane)
            continue
        latest = rows[rows["decision_time"] == rows["decision_time"].max()]
        if (latest["status"] == VETOED).all():
            still.append(lane)
    return still


def heartbeat_age_hours(path: Path, now: pd.Timestamp) -> float | None:
    """Hours since ``path`` was last written (its mtime), or None when it does not exist."""

    try:
        written = pd.Timestamp(Path(path).stat().st_mtime, unit="s", tz="UTC")
    except FileNotFoundError:
        return None
    return max(0.0, (now - written) / HOUR)


def field_health(root: Path, desks: Sequence[Path], now: pd.Timestamp) -> list[str]:
    """The field's classes: the detector, the store's horizon, held symbols that stopped trading,
    and the two heartbeats (watchdog, monitor). The watchdog's heartbeat is read for its state too
    (polish fix round 1, M2): a run its abort trap ended (``FAILED``) refreshes the heartbeat, so it
    is ``WATCHDOG-FAILED`` here, and a state file that does not read is ``WATCHDOG-UNREADABLE``."""

    root = Path(root)
    found = []
    state, detail = detector_verdict(root, now)
    if state != OK:
        found.append(f"DETECTOR-STALE({detail})")
    try:
        store = CausalStore.open(root / FORWARD, kind="forward", verify=False)
    except Exception as error:  # noqa: BLE001 -- any failure to open is the finding itself
        found.append(f"STORE-UNREADABLE({type(error).__name__}: {str(error)[:160]})")
    else:
        behind = int((now.floor("h") - store.end) // HOUR)
        if behind > LATE_AFTER_HOURS:
            found.append(f"DATA-STALE(the forward store ends {store.end}, {behind} h behind)")
        try:
            found += [f"{HELD_SILENT}({line})" for line in held_silence(root, desks)]
            found += [f"{TERMINATION_PENDING}({line})" for line in termination_pending(root, desks)]
        except Exception as error:  # noqa: BLE001
            found.append(f"STORE-UNREADABLE({type(error).__name__}: {str(error)[:160]})")
    watchdog = heartbeat_age_hours(root / WATCHDOG_STATE, now)
    if watchdog is None:
        found.append("WATCHDOG-NEVER-RAN")
    elif watchdog > LATE_AFTER_HOURS:
        found.append(f"HOURLY-GAP(the watchdog's heartbeat is {watchdog:.1f} h old)")
    if watchdog is not None:
        last = _read_json(root / WATCHDOG_STATE) or {}
        if not last.get("state"):
            found.append(f"WATCHDOG-UNREADABLE({WATCHDOG_STATE} does not read as a state)")
        elif last.get("state") == "FAILED":
            why = " ".join(str(last.get("detail") or "").split())[:600]
            found.append(f"WATCHDOG-FAILED(exit {last.get('exit')}: {why})")
    monitor = heartbeat_age_hours(root / MONITOR_STATE, now)
    if monitor is None:
        found.append("MONITOR-NEVER-RAN")
    elif monitor >= MONITOR_STALE_AFTER_HOURS:
        found.append(f"MONITOR-STALE({monitor:.1f} h, bound {MONITOR_STALE_AFTER_HOURS} h)")
    beat = _read_json(root / MONITOR_STATE) or {}
    if monitor is not None and beat.get("state") != "RAN":
        why = " ".join(str(beat.get("detail") or "").split())[:600]  # paths can be long
        found.append(
            f"MONITOR-FAILED(its last run: {beat.get('state')}, exit {beat.get('exit')}"
            + (f": {why})" if why else ")")
        )
    for kind, detail in job_findings(root, now, desks):
        found.append(f"{kind}({detail})")
    return found


# --------------------------------------------------------------------------------------------------
# performance: from the desks' committed ledgers only


@dataclasses.dataclass(frozen=True)
class Performance:
    """One desk's record, read from its committed ledgers."""

    name: str
    construction: str
    members: tuple[str, ...]
    vetoed: tuple[str, ...]  # still cash: vetoed at deploy and not re-enabled
    launch: pd.Timestamp
    bridge_start: pd.Timestamp
    checkpoint: pd.Timestamp  # the next hour to process
    paper: pd.Series  # the desk's daily returns from the launch (the forward record)
    sleeves: Mapping[str, pd.Series]  # each member's own daily returns (sleeves desks)
    bridge: pd.Series  # the catch-up bridge's daily returns (non-official)
    equity: float  # the desk's latest hourly mark
    stops_this_week: Mapping[str, int]  # stop fills since this week's Monday, per member
    week_start: pd.Timestamp


def _daily(frame: pd.DataFrame, member: str) -> pd.Series:
    rows = frame[frame["member"] == member].sort_values("day")
    index = pd.DatetimeIndex(rows["day"]).tz_convert("UTC").as_unit("us").rename("day")
    return pd.Series(rows["return"].to_numpy(dtype=np.float64), index=index, name=member)


def bridge_daily(
    hourly: pd.DataFrame, shares: Mapping[str, float], start: pd.Timestamp, end: pd.Timestamp
) -> pd.Series:
    """The desk's bridge daily returns from its members' bridge equity at every hour end: the
    desk's equity at each midnight is the exact sum of its members' (each starting at its share),
    ``r_d = E(d + 1) / E(d) - 1``, as the desk's own daily rows are computed."""

    if hourly.empty:
        return pd.Series(dtype=np.float64, index=pd.DatetimeIndex([], tz="UTC", name="day"))
    marks = {
        member: dict(zip(group["time"], group["equity"], strict=True))
        for member, group in hourly.groupby("member", sort=False)
    }
    days = pd.date_range(start, end, freq="D", unit="us")
    equity = []
    for day in days:
        if day == start:
            equity.append(math.fsum(float(shares[m]) for m in shares))
        else:
            equity.append(math.fsum(float(marks[m][day]) for m in shares))
    returns = [b / a - 1.0 if a > 0.0 else 0.0 for a, b in zip(equity, equity[1:], strict=False)]
    return pd.Series(returns, index=days[:-1].rename("day"), dtype=np.float64, name=DESK_MEMBER)


def desk_performance(root: Path, desk: Path, now: pd.Timestamp) -> Performance:
    """The desk's record from its committed ledgers (``DeskError`` when it cannot be opened)."""

    opened = open_desk(Path(root) / desk)
    checkpoint = opened.checkpoint()
    ledgers = opened.ledgers(checkpoint)
    daily = ledgers["daily"]
    paper = _daily(daily, DESK_MEMBER)
    sleeves = (
        {member: _daily(daily, member) for member in opened.members}
        if len(opened.members) > 1
        else {}
    )
    shares = {member: opened.config(member).initial_equity for member in opened.members}
    bridge = bridge_daily(ledgers["bridge_hourly"], shares, opened.bridge_start, opened.launch)
    hourly = ledgers["hourly"]
    marks = hourly[hourly["member"] == DESK_MEMBER].sort_values("time")
    equity = float(marks["equity"].iloc[-1]) if len(marks) else math.fsum(shares.values())
    week_start = now.floor("D") - pd.Timedelta(days=now.dayofweek)
    fills = ledgers["fills"]
    stops = fills[fills["reason"].isin(metrics.STOP_REASONS) & (fills["time"] >= week_start)]
    counts = {member: int((stops["member"] == member).sum()) for member in opened.members}
    return Performance(
        name=opened.spec.name,
        construction=opened.spec.construction,
        members=opened.members,
        vetoed=tuple(current_vetoes(opened.vetoes, ledgers["books"])),
        launch=opened.launch,
        bridge_start=opened.bridge_start,
        checkpoint=checkpoint.time,
        paper=paper,
        sleeves=sleeves,
        bridge=bridge,
        equity=equity,
        stops_this_week=counts,
        week_start=week_start,
    )


def stats(daily: pd.Series) -> dict[str, float | int]:
    """Days, total return, CAGR, annualised volatility, Sharpe and max drawdown of daily returns,
    with ``metrics``' own conventions (365 days a year)."""

    values = np.asarray(daily, dtype=np.float64)
    days = int(values.size)
    total = float(np.prod(1.0 + values) - 1.0) if days else 0.0
    volatility = float(values.std(ddof=1) * math.sqrt(metrics.DAYS)) if days > 1 else 0.0
    return {
        "days": days,
        "total": total,
        "cagr": metrics.cagr(daily),
        "vol": volatility,
        "sharpe": metrics.sharpe(daily),
        "maxdd": metrics.max_drawdown(daily),
    }


def open_store(root: Path) -> CausalStore:
    return CausalStore.open(Path(root) / FORWARD, kind="forward", verify=False)


def btc_reference(store: CausalStore, days: pd.DatetimeIndex) -> pd.Series | None:
    """BTCUSDT buy-and-hold on exactly ``days`` (R-BENCHMARK-HELPER: 00:00 UTC opens), or None."""

    if not len(days):
        return None
    start, end = days[0], days[-1] + DAY
    if end > store.end:
        return None
    series, _ = kit.btc_benchmark(store, start, end)
    if series is None:
        return None
    series = series.reindex(days.tz_convert("UTC").as_unit("us"))
    return None if series.isna().any() else series


__all__ = [
    "BENCHMARK_LABEL",
    "CRON_ABSENT",
    "CRON_DRIFT",
    "CRON_INSTALLED",
    "CRON_FOREIGN",
    "CRON_MALFORMED",
    "MARK_TEXT",
    "DIGEST_REPORT",
    "ENGINE_LOCK",
    "INCIDENT_CURSOR",
    "JOBS",
    "JOB_CADENCE_HOURS",
    "JOB_STALE_AFTER_HOURS",
    "WATCHDOG_LOCK",
    "WATCHDOG_RUNNING",
    "CronBlock",
    "CronTemplate",
    "CronTemplateError",
    "LockInfo",
    "cron_block",
    "cron_marks",
    "cron_template",
    "current_vetoes",
    "incidents_since",
    "job_findings",
    "job_lock",
    "job_running",
    "job_state",
    "lock_held",
    "lock_holder",
    "lock_info",
    "read_cursor",
    "desk_identity",
    "PinnedCli",
    "TOOLCHAIN",
    "pinned_cli",
    "job_bound_seconds",
    "is_note",
    "HELPER_TIMEOUT_SECONDS",
    "RUNNING",
    "status_findings",
    "write_json_atomic",
    "CLOCK_TOLERANCE",
    "DELIST_PENDING",
    "FORWARD",
    "GENERATIONS",
    "HELD_SILENT",
    "TERMINATION_PENDING",
    "INCIDENT_CLASSES",
    "JOURNAL",
    "LATE_AFTER_HOURS",
    "LAUNCHED",
    "LOGS",
    "MONITOR_STALE_AFTER_HOURS",
    "MONITOR_STATE",
    "NOTICES_LOG",
    "NOT_DEPLOYED",
    "NOT_LAUNCHED",
    "PAPER",
    "REARM_STATE",
    "REFUSAL_CLASSES",
    "TEARSHEETS",
    "WATCHDOG_STATE",
    "DeskHealth",
    "Field",
    "FieldError",
    "Performance",
    "as_utc",
    "btc_reference",
    "budgets",
    "bridge_daily",
    "check_clock",
    "classify",
    "clock_verdict",
    "delist_pending",
    "desk_health",
    "desk_performance",
    "desk_roots",
    "detector_verdict",
    "field_health",
    "heartbeat_age_hours",
    "held",
    "held_silence",
    "termination_pending",
    "launch_records",
    "measure_skew",
    "open_store",
    "read_field",
    "stats",
    "utc_now",
]
