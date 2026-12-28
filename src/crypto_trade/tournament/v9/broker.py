"""The broker: runs a strategy file in a worker process and serves it causal data (spec §6).

``run_strategy`` starts ``python -B -s -m t9sdk.worker --strategy <path>`` in the parent
directory of the SDK (``t9sdk``) and drives one decision per Monday. The worker holds no data;
every ``get`` it sends is answered by a ``StoreContext`` built at that Monday, so a strategy can
only ever see what was available before its decision time, and only symbols exposed then.

The same command runs on both sides of the tournament:

- ``plain``: team side, a plain subprocess, already inside the team's own sandbox;
- ``bwrap``: organizer side, sealed by ``bwrap --unshare-all`` (``bwrap_argv``) and pinned with
  ``taskset``.

Parity between them is an equal ``BookStream.sha256()``, which hashes the valid weeks' books and
every other week as cash.

The strategy is a submission directory holding ``strategy.py`` and nothing else -- no
``__pycache__``, no data -- or ``run_strategy`` refuses it (``SubmissionError``) before any
worker starts. The worker compiles that file's bytes itself and never imports it, so no
bytecode can stand in for it: exactly the reviewed source runs (R-STRATEGY-FROM-SOURCE). Its
module is ``strategy``, its ``__file__`` ``strategy.py``, in every mode (R-STRATEGY-IDENTITY).
Libraries load as usual, cached bytecode included, from the worker's interpreter environment:
the organizer's venv mounted read-only under bwrap, the ``WorkerSpec``'s python in plain mode.

A worker starts in two phases (R-LAUNCHER-FAULT):

1. The launcher (``taskset``, ``bwrap``, ``prlimit``), the interpreter and the SDK. The worker
   answers ``hello`` with ``up`` once they work, before it touches the strategy file. A death, an
   overrun or a protocol failure before ``up`` raises ``LauncherError`` and stops the run: no
   strategy code has run, so it is the organizer's fault and never a team's week. The error
   carries the worker's stderr, where ``taskset``, ``bwrap`` or the interpreter said what failed.
   The worker then waits: ``on_up`` sees its report first, and only then does the broker answer
   ``load``. An ``on_up`` that raises (an official run refusing an unconfined worker) kills the
   worker before any strategy byte runs and stops the run.
2. The strategy's import and ``build_strategy()``, under the decision limits, counted from ``load``.
   A failure here is the strategy's: an ``error`` week (``timeout`` for an overrun) for the
   Monday the worker was started for, and a fresh start on the next one.

Per decision the broker enforces ``StrategyRuntime``: CPU seconds, measured as the change of
``utime + stime`` (and the reaped children's ``cutime + cstime``) summed over the worker's whole
process tree in ``/proc`` -- under bwrap the interpreter is a grandchild of the process started
here -- and wall seconds by the monotonic clock; the row cap is enforced by the context. A breach
kills the worker: the week is a ``timeout``. A worker that dies or breaks the protocol makes an
``error`` week and is replaced the same way; a strategy exception is an ``error`` week and the
worker carries on. ``previous_book`` is always the last *valid* book, across restarts too.

**A restart rebuilds the strategy's state** (rulings R-TIMEOUT-SKIP and R-WORKER-LOST). A week
whose worker was lost -- a timeout, a memory death, any other death, a worker that could not start
-- is a *lost* week; a week whose ``decide()`` returned (a valid book, an invalid one, a strategy
exception) is not. The fresh worker (``build_strategy()`` again) first replays -- ``decide()``
called, its answer discarded -- every earlier Monday of the run that was not lost, then takes the
next Monday. So the strategy's state evolves through the same ``decide()`` calls whether or not a
worker was lost: only the lost calls are missing, as they are from a later replay that skips them.
Every week the broker produces carries its explicit record (ruling R-LOST-EXPLICIT):
``WeekBook.lost`` and ``lost_cause`` (``LOST_CAUSES``: timeout, memory, death, protocol, start,
catch-up), written where the loss happens and outside the stream hash, so official, sealed and
catch-up streams carry it in their frames (``BookStream.to_frame``); ``on_lost`` reports each lost
week too, and ``lost_cause`` reads only the record, never a message's wording. ``skip`` names
Mondays already *published* as lost: they are booked as lost cash weeks again without calling
``decide()``, so a paper desk's replay of its own history -- its Monday decision and its daily
proof -- reaches every later week with the state the live run had, even when the loss was
nondeterministic. A catch-up decision that fails (a timeout again, a death) fails the Monday being
started (``catch-up``), as a failed start does (``start``).

The worker's environment is cleared: ``PATH=/usr/bin:/bin``, ``PYTHONHASHSEED=0``, ``TZ=UTC``, a
private ``HOME``, single-threaded BLAS/OpenMP/numexpr, and no bytecode written. Its stderr is a
pipe in both sandboxes, drained by the broker whenever it waits on the worker -- into the
optional ``stderr`` log, and a bounded tail for ``LauncherError`` -- so the worker holds no
descriptor to a host file it could reopen through ``/proc/self/fd``. The log keeps the first
``StrategyRuntime.stderr_cap_bytes`` of each worker's stderr and one line saying the rest was
dropped; the broker keeps draining past that, so a flooding worker never blocks on its pipe.

Landlock (R-WORKER-LANDLOCK). Before it imports the strategy, the worker confines itself in both
sandboxes: it may read and execute only beneath the places code lives (the interpreter, the venv,
the ``t9sdk`` package, the strategy's directory and the system libraries; see
``t9sdk.worker.readable_roots``), write no file's content anywhere, and make no TCP connection.
So in a plain worker, file access is limited to code paths whatever route to the file API a
strategy finds; an official bwrap run, on top of that, has no data in its sandbox at all.
A strategy may not reach a file, the network or another process by any route; known
limitations of this confinement are recorded by the organizer. The worker reports the
outcome in ``up`` -- the Landlock ABI in force, or ``"unavailable: <errno name>"`` where the
kernel or an outer sandbox refuses it, in which case it runs on unrestricted -- and
``run_strategy`` hands that report to ``on_up``, so the caller can record or require it.

Memory (R-WORKER-MEMORY). The worker runs under an address-space cap, ``RLIMIT_AS`` =
``StrategyRuntime.max_memory_mb``, soft and hard, set by ``prlimit --as=`` around the interpreter
in both sandboxes (no Python runs between ``fork`` and ``exec``). ``RLIMIT_AS`` is per process:
a process the strategy forked would get a cap of its own (source review refuses process
creation). A decision that runs out of memory is an ``error`` week with ``detail="memory"``, and
a fresh worker takes the next Monday. These read as memory whatever the worker's size:

- the worker reports a ``MemoryError`` or a ``std::bad_alloc`` anywhere in the exception chain;
- the worker exits with code 3 (``EXIT_MEMORY``: it could not even report), dies by signal 9 (the
  OOM killer: the broker kills a worker only after it has scored the week), or exits with code
  137 (how bwrap reports a child killed by signal 9). A strategy's own ``os._exit(3)`` reads as
  memory too; that changes the detail only, the status is ``error`` either way.

One rule depends on the worker's size: a death, or a CPU or wall overrun, with the worker within
``StrategyRuntime.memory_margin_mb`` of its cap reads as memory -- the bundled OpenBLAS spins at
full CPU when it cannot map its work buffer. That turns a ``timeout`` into an ``error`` week, so
it changes the stream's hash; a worker that legitimately runs that close to its cap and overruns
is scored as memory.

What a run reads (Task 31). While :func:`record_requests` is open, the broker counts every ``get``
a worker sends, by request kind, answered or refused, and every decision a worker runs, into the
:class:`RequestRecord` it yields. Only the organizer opens one: the official evaluator's caller
compares the kinds a candidate actually read with the ``data_used`` its thesis declares, and
divides an evaluation's wall time by its decisions. The record is a context variable of the
calling thread, so it sees every pass that thread runs inside the block (the official pass, the
twin, integrity's passes and the invariance suite) and nothing of another thread's. It changes
nothing a worker sees, nothing in a stream, and nothing in its hash.
"""

# Forked from /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top50-v4/src/crypto_trade/cup50v5/sandbox.py @ untracked:sha256:96fea3c8cb52 (L77-130, the bwrap --unshare-all launch: the venv and the interpreter install it runs on bound in place, the SDK at /sdk and the strategy directory at /strategy; JSON lines over select() become non-blocking length-prefixed J/A frames with stderr drained through a pipe; CPU limits from the /proc tree, wall limits; launcher faults stop the run; a worker replaced after a timeout, a crash or a protocol violation)  # noqa: E501

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import math
import os
import select
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Literal

import pandas as pd

from crypto_trade.tournament.v9.books import (
    MEMORY_DETAIL,
    BookStream,
    check_mondays,
    failure_detail,
    judge,
)
from crypto_trade.tournament.v9.context import StoreContext
from crypto_trade.tournament.v9.cpu_budget import require_cpu_subset
from crypto_trade.tournament.v9.engine import LOST_CAUSES, WeekBook
from crypto_trade.tournament.v9.policy import StrategyRuntime
from crypto_trade.tournament.v9.sdk.api import Book, BookLimits
from crypto_trade.tournament.v9.sdk.rpc import (
    ARROW_FRAME,
    JSON_FRAME,
    MAX_WORKER_FRAME_BYTES,
    REQUEST_KINDS,
    DataRequestError,
    FrameReader,
    ProtocolError,
    book_rows,
    encode_limits,
    encode_members,
    frame,
    json_frame,
    load_json,
    unhex,
)
from crypto_trade.tournament.v9.sdk.worker import EXIT_MEMORY
from crypto_trade.tournament.v9.store import CausalStore

SANDBOXES = ("plain", "bwrap")
SYSTEM_DIRS = ("/usr", "/lib", "/lib64", "/bin")
SDK_MOUNT = "/sdk"
STRATEGY_MOUNT = "/strategy"
SANDBOX_HOME = "/tmp"
STRATEGY_FILE = "strategy.py"
WORKER_MODULE = "t9sdk.worker"
WORKER_PATH = "/usr/bin:/bin"
# VECLIB_MAXIMUM_THREADS is the name Apple's Accelerate (vecLib) reads.
THREAD_VARIABLES = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)

# Implementation constants, not policy numbers: how often the broker looks at the clocks while it
# waits on a worker, its I/O chunk, how long a finished worker gets to exit after "bye" and how
# long a dead one gets to be reaped, and how much of a worker's stderr a LauncherError keeps.
_POLL_SECONDS = 0.05
_CHUNK = 1 << 16
_EXIT_GRACE_SECONDS = 5.0
_REAP_SECONDS = 1.0
_STDERR_TAIL_BYTES = 1 << 14
_TRUNCATED = b"\n[broker: this worker's stderr passed %d bytes; the rest is dropped]\n"
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
_MIB = 1 << 20
SKIPPED_DETAIL = "published as a timeout: final, decide() is not called again (R-TIMEOUT-SKIP)"


class LauncherError(RuntimeError):
    """The worker failed before any strategy code ran: in the launcher (``taskset``, ``bwrap``,
    ``prlimit``), the interpreter or the SDK. An organizer fault (R-LAUNCHER-FAULT): it stops the
    run and is never scored as a team's week. ``stderr`` is the end of the worker's stderr, where
    those tools say what went wrong."""

    def __init__(self, reason: str, stderr: str = "") -> None:
        self.reason = reason
        self.stderr = stderr
        said = stderr.strip() or "(nothing)"
        super().__init__(
            f"the worker failed before any strategy code ran, an organizer fault that stops the "
            f"run: {reason}. Its stderr:\n{said}"
        )


class SubmissionError(ValueError):
    """A strategy submission the organizer refuses before any worker starts: its directory must
    hold ``strategy.py`` and nothing else (R-STRATEGY-FROM-SOURCE). A compiled ``__pycache__``
    file, a data file or a second module beside the source would be something other than the
    reviewed source bytes."""


UNKNOWN_KIND = "<unknown>"
"""Where a ``get`` of a kind the protocol does not name is counted: the strategy's own string is
never used as a key (it could be anything, of any length)."""


@dataclasses.dataclass
class RequestRecord:
    """What the workers asked for while :func:`record_requests` was open: ``answered`` and
    ``refused`` count ``get`` requests by request kind (``sdk.rpc.REQUEST_KINDS``, or
    ``UNKNOWN_KIND``); ``decisions`` counts the decisions a worker ran (a week whose worker failed
    to start ran none). Mutable: the broker adds to it as the run goes."""

    answered: dict[str, int] = dataclasses.field(default_factory=dict)
    refused: dict[str, int] = dataclasses.field(default_factory=dict)
    decisions: int = 0

    @property
    def kinds(self) -> frozenset[str]:
        """Every kind asked for at least once, answered or refused."""

        return frozenset(self.answered) | frozenset(self.refused)

    def as_dict(self) -> dict[str, object]:
        return {
            "answered": dict(sorted(self.answered.items())),
            "refused": dict(sorted(self.refused.items())),
            "decisions": self.decisions,
        }


_REQUESTS: contextvars.ContextVar[RequestRecord | None] = contextvars.ContextVar(
    "t9_broker_requests", default=None
)


@contextlib.contextmanager
def record_requests() -> Iterator[RequestRecord]:
    """Count every ``get`` and every decision of the runs this thread makes inside the block
    (organizer side; see the module docstring). A block nested in another counts into its own
    record only."""

    record = RequestRecord()
    token = _REQUESTS.set(record)
    try:
        yield record
    finally:
        _REQUESTS.reset(token)


def _note_request(kind: object, answered: bool) -> None:
    record = _REQUESTS.get()
    if record is None:
        return
    name = kind if isinstance(kind, str) and kind in REQUEST_KINDS else UNKNOWN_KIND
    counts = record.answered if answered else record.refused
    counts[name] = counts.get(name, 0) + 1


def _note_decision() -> None:
    record = _REQUESTS.get()
    if record is not None:
        record.decisions += 1


@dataclasses.dataclass(frozen=True)
class DecisionStats:
    """What one decision cost the worker, as the broker measured it while enforcing the limits.
    It goes to ``run_strategy``'s ``on_decision``, never into a ``BookStream`` or its hash.

    - ``cpu_seconds``: with ``cpu_source == "proc"``, CPU of the worker's whole process tree,
      reaped children included, from sending ``decide`` to the answer -- the quantity
      ``cpu_seconds_per_decision`` limits, read from ``/proc`` in clock ticks; for a worker that
      died during the decision, the last sample before it died (a lower bound). With
      ``cpu_source == "worker"`` (``/proc`` hidden, R-KIT-PROC-FALLBACK), the worker's own
      ``time.process_time()`` over ``decide``, as its reply reports it: its process only, no
      children, and NaN when no reply came (killed, or dead).
    - ``wall_seconds``: monotonic wall time over the same span.
    - ``peak_vsize_bytes``: the largest address space of the worker's tree among the samples
      taken during the decision (at its start, every poll interval, and its end); 0 without
      ``/proc``.
    - ``cpu_source``: ``"proc"`` or ``"worker"``.
    """

    cpu_seconds: float
    wall_seconds: float
    peak_vsize_bytes: int
    cpu_source: str = "proc"


@dataclasses.dataclass(frozen=True)
class WorkerSpec:
    """How to start a worker.

    - ``python``: the interpreter, an absolute path. Under ``bwrap`` it must exist at the same
      path inside the sandbox, so it is a venv's ``bin/python``.
    - ``sdk_parent``: the directory that contains the package ``t9sdk`` (the worker's cwd).
    - ``sandbox``: ``plain`` (team side) or ``bwrap`` (organizer side).
    - ``cpus``: CPUs to pin the worker to with ``taskset``, in either sandbox.
    - ``venv``: the venv ``python`` belongs to. ``bwrap`` binds it read-only at its own path, with
      the interpreter install its ``pyvenv.cfg`` names. Default for ``bwrap``: the directory
      above ``python``'s ``bin``, which must hold a ``pyvenv.cfg``.
    """

    python: Path
    sdk_parent: Path
    sandbox: Literal["plain", "bwrap"]
    cpus: tuple[int, ...] | None = None
    venv: Path | None = None
    configuration: dict | None = None
    sdk_package: str = "t9sdk"

    def __post_init__(self) -> None:
        if self.sdk_package not in (
            "t9sdk",
            "t10sdk",
            "t11sdk",
            "t12sdk",
            "t13sdk",
            "t14sdk",
            "t16sdk",
            "t27sdk",
            "t36sdk",
            "t52sdk",
            "t53sdk",
            "t54sdk",
            "t56sdk",
            "t58sdk",
            "t61sdk",
            "t62sdk",
            "booksdk",
        ):
            raise ValueError("worker SDK must be an explicitly supported tournament ABI")
        if self.sandbox not in SANDBOXES:
            raise ValueError(f"sandbox must be one of {SANDBOXES}, got {self.sandbox!r}")
        python = Path(self.python)
        if not python.is_absolute():
            raise ValueError(f"python must be an absolute path, got {python}")
        object.__setattr__(self, "python", python)
        object.__setattr__(self, "sdk_parent", Path(os.path.abspath(self.sdk_parent)))
        if self.cpus is not None:
            if not isinstance(self.cpus, tuple):
                raise TypeError(f"cpus must be a tuple of CPU numbers, got {self.cpus!r}")
            numbers = [c for c in self.cpus if isinstance(c, int) and not isinstance(c, bool)]
            if not self.cpus or len(numbers) != len(self.cpus) or min(numbers) < 0:
                raise ValueError(f"cpus must be non-negative CPU numbers, got {self.cpus!r}")
            if len(set(numbers)) != len(numbers):
                raise ValueError(f"cpus names a CPU twice: {self.cpus!r}")
        venv = self.venv
        if venv is None and self.sandbox == "bwrap":
            if not (python.parent.parent / "pyvenv.cfg").is_file():
                raise ValueError(
                    f"a bwrap worker runs a venv's python, and {python} is not in a venv: pass venv"
                )
            venv = python.parent.parent
        if venv is not None:
            object.__setattr__(self, "venv", Path(os.path.abspath(venv)))


def bwrap_argv(worker: WorkerSpec, strategy_dir: Path, venv: Path) -> list[str]:
    """The sandbox around a worker, ending with ``--chdir /sdk`` (the worker command follows).

    ``bwrap --unshare-all`` (no network; its own user, PID, IPC, UTS and cgroup namespaces),
    ``--die-with-parent``, ``--new-session``; the system directories read-only; a private
    ``/proc``, ``/dev`` and ``/tmp``; read-only, the venv and the interpreter install it runs on
    (each at its own path, where the venv's links point), the SDK's parent at ``/sdk`` and the
    strategy's directory at ``/strategy``. Nothing else of the host -- its home directories, the
    data, the repository -- exists inside. Prefixed by ``taskset -c <cpus>`` when the spec pins
    CPUs.
    """

    venv = Path(os.path.abspath(venv))
    home = _python_home(venv)
    argv = [*_taskset(worker.cpus), "bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    for directory in SYSTEM_DIRS:
        argv += ["--ro-bind", directory, directory]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    argv += ["--ro-bind", str(venv), str(venv)]
    if not any(
        home == root or home.is_relative_to(root) for root in (venv, *map(Path, SYSTEM_DIRS))
    ):
        argv += ["--ro-bind", str(home), str(home)]
    argv += ["--ro-bind", str(worker.sdk_parent), SDK_MOUNT]
    argv += ["--ro-bind", str(Path(os.path.abspath(strategy_dir))), STRATEGY_MOUNT]
    argv += ["--chdir", SDK_MOUNT]
    return argv


def worker_env(home: str | Path) -> dict[str, str]:
    """The worker's whole environment.

    ``MPLCONFIGDIR`` names the private ``HOME``. matplotlib, which ``lightgbm`` imports, refuses
    to import without a configuration directory that exists and that ``access(W_OK)`` accepts,
    and otherwise tries to create one; under Landlock nothing can be created, so the worker
    names one that is already there. Landlock still refuses any write into it.
    """

    env = {
        "PATH": WORKER_PATH,
        "HOME": str(home),
        "MPLCONFIGDIR": str(home),
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(dict.fromkeys(THREAD_VARIABLES, "1"))
    return env


@dataclasses.dataclass(frozen=True)
class WorkerCommand:
    """How to start one worker: ``argv`` in ``cwd`` with ``env``. ``argv`` caps the interpreter's
    address space at ``memory_cap`` bytes with ``prlimit``; a worker that dies or overruns within
    ``memory_margin`` bytes of that cap ran out of memory. The log keeps the first
    ``stderr_cap`` bytes of the worker's stderr."""

    argv: list[str]
    cwd: Path | None
    env: dict[str, str]
    memory_cap: int
    memory_margin: int
    stderr_cap: int


def worker_command(
    worker: WorkerSpec, strategy: Path, home: Path, *, runtime: StrategyRuntime
) -> WorkerCommand:
    """The command of a worker for the strategy file ``strategy``: ``prlimit --as=<cap>`` then
    the interpreter, in both sandboxes. ``home`` is the plain worker's private ``HOME``; a
    sandboxed worker's is its own ``/tmp``."""

    cap_mb, margin_mb = runtime.max_memory_mb, runtime.memory_margin_mb
    if isinstance(cap_mb, bool) or not isinstance(cap_mb, int) or cap_mb < 1:
        raise ValueError(f"max_memory_mb must be a positive integer, got {cap_mb!r}")
    if isinstance(margin_mb, bool) or not isinstance(margin_mb, int) or not 0 <= margin_mb < cap_mb:
        raise ValueError(
            f"memory_margin_mb must be an integer from 0 to below max_memory_mb, got {margin_mb!r}"
        )
    stderr_cap = runtime.stderr_cap_bytes
    if isinstance(stderr_cap, bool) or not isinstance(stderr_cap, int) or stderr_cap < 1:
        raise ValueError(f"stderr_cap_bytes must be a positive integer, got {stderr_cap!r}")
    cap, margin = cap_mb * _MIB, margin_mb * _MIB
    capped = [
        "prlimit",
        f"--as={cap}",
        str(worker.python),
        "-B",
        "-s",
        "-m",
        f"{worker.sdk_package}.worker",
    ]
    if worker.sandbox == "plain":
        argv = [*_taskset(worker.cpus), *capped, "--strategy", str(strategy)]
        return WorkerCommand(argv, worker.sdk_parent, worker_env(home), cap, margin, stderr_cap)
    assert worker.venv is not None  # WorkerSpec fills it in for bwrap
    sealed = bwrap_argv(worker, strategy.parent, worker.venv)
    argv = [*sealed, *capped, "--strategy", f"{STRATEGY_MOUNT}/{strategy.name}"]
    return WorkerCommand(argv, None, worker_env(SANDBOX_HOME), cap, margin, stderr_cap)


def check_submission(strategy: Path) -> None:
    """Refuse (``SubmissionError``) a strategy that is not a regular file named ``strategy.py``
    alone in its directory."""

    if strategy.name != STRATEGY_FILE or not strategy.is_file():
        raise SubmissionError(f"{strategy}: a submission is a regular file named {STRATEGY_FILE}")
    others = sorted(
        entry.name for entry in strategy.parent.iterdir() if entry.name != STRATEGY_FILE
    )
    if others:
        raise SubmissionError(
            f"{strategy.parent} must hold {STRATEGY_FILE} and nothing else, so that exactly the "
            f"reviewed source runs; it also holds {others}"
        )


def decide_message(ctx: StoreContext) -> dict:
    """The ``decide`` message for the week ``ctx`` serves."""

    previous: Book | None = ctx.previous_book
    return {
        "op": "decide",
        "account": ctx.account_payload,
        "training": None if ctx.training_view is None else ctx.training_view.metadata,
        "decision_time": ctx.decision_time.isoformat(),
        "universe": encode_members(ctx.universe),
        "previous_book": None if previous is None else book_rows(previous),
    }


def reply_to_get(ctx: StoreContext, message: Mapping) -> bytes:
    """The bytes the broker sends back for one ``get``: ``{"op": "data"}`` and an ``A`` frame,
    or an ``error`` frame for a refused request. A message that is not a well-formed ``get`` is
    a ``ProtocolError``; an organizer fault while answering propagates."""

    if message.get("op") != "get" or set(message) != {"op", "kind", "args"}:
        raise ProtocolError(f"expected a get message, got the keys {sorted(map(str, message))}")
    try:
        data = ctx.answer(message["kind"], message["args"])
    except DataRequestError as refusal:
        _note_request(message["kind"], answered=False)
        return json_frame({"op": "error", "kind": refusal.kind, "message": refusal.message})
    _note_request(message["kind"], answered=True)
    return json_frame({"op": "data"}) + frame(ARROW_FRAME, data)


def run_strategy(
    strategy_path: Path,
    store: CausalStore,
    mondays: Iterable[pd.Timestamp],
    *,
    limits: BookLimits,
    runtime: StrategyRuntime,
    worker: WorkerSpec,
    on_week: Callable[[WeekBook], None] | None = None,
    stderr: Path | None = None,
    on_up: Callable[[Mapping[str, object]], None] | None = None,
    on_decision: Callable[[pd.Timestamp, DecisionStats], None] | None = None,
    require_proc_cpu: bool = False,
    skip: Iterable[pd.Timestamp] | Mapping[pd.Timestamp, tuple[str, str]] = (),
    on_lost: Callable[[pd.Timestamp, str], None] | None = None,
    context_factory: Callable | None = None,
    normalize_week: Callable | None = None,
) -> BookStream:
    """Run the strategy file over ``mondays`` in a worker and return its book stream.

    ``on_week`` sees each week as soon as it is decided. ``on_up`` sees the report of every
    worker that comes up -- once per start, so once more after each restart -- currently
    ``{"landlock": <ABI> | "unavailable: <errno name>"}``, while the worker waits: no strategy
    byte has run yet, and an exception from ``on_up`` kills the worker and propagates.
    ``on_decision`` gets ``(decision_time, DecisionStats)`` for every decision a worker ran,
    before ``on_week`` sees that week (a week whose worker failed to start ran no decision and
    has no stats).

    CPU accounting reads ``/proc/<pid>`` of the worker's tree. Where ``/proc`` is hidden from
    this process -- a participant's native command sandbox may deny reading it. A worker that starts
    without it runs under the wall limit only, its decisions' CPU is the worker's own
    ``time.process_time()`` (``cpu_source="worker"``), and the run goes on (R-KIT-PROC-FALLBACK).
    ``require_proc_cpu=True`` -- official runs -- refuses that instead: ``LauncherError``.

    ``skip``: Mondays of the run published as lost weeks (R-TIMEOUT-SKIP, R-WORKER-LOST), booked
    as lost cash weeks again without a ``decide()`` call -- with the ``(status, cause)`` a mapping
    gives, ``("timeout", "timeout")`` for a plain list; ``on_decision`` does not see them. Every
    other week carries the broker's explicit record (R-LOST-EXPLICIT): ``lost`` and ``lost_cause``
    (``LOST_CAUSES``), and ``on_lost(decision_time, cause)`` sees each lost one. After a restart the
    fresh worker replays the run's earlier Mondays whose decision returned before it takes the
    next one (see the module docstring).

    ``stderr`` appends everything the workers write to stderr -- strategy prints included -- to a
    file, drained by the broker through a pipe; by default it is discarded. A worker that fails
    before any strategy code ran raises ``LauncherError``; any other exception raised while
    serving the worker (an organizer fault, not a refusal) kills the worker and propagates too.
    Either way the run stops.
    """

    if not isinstance(worker, WorkerSpec):
        raise TypeError(f"worker must be a WorkerSpec, got {type(worker).__name__}")
    if not isinstance(limits, BookLimits):
        raise TypeError(f"limits must be the SDK's BookLimits, got {type(limits).__name__}")
    decisions = check_mondays(mondays)
    strategy = Path(strategy_path).resolve(strict=True)
    check_submission(strategy)
    if not (worker.sdk_parent / worker.sdk_package / "worker.py").is_file():
        raise ValueError(
            f"{worker.sdk_parent} holds no {worker.sdk_package}/worker.py: sdk_parent is "
            "the directory that contains the selected SDK package"
        )
    skipped = (
        {pd.Timestamp(t): (str(status), str(cause)) for t, (status, cause) in skip.items()}
        if isinstance(skip, Mapping)
        else {pd.Timestamp(t): ("timeout", "timeout") for t in skip}
    )
    if not set(skipped) <= set(decisions):
        raise ValueError(
            f"skip names Mondays outside the run: {sorted(set(skipped) - set(decisions))}"
        )
    if not decisions:
        return BookStream(())
    weeks: list[WeekBook] = []
    lost: set[pd.Timestamp] = set()  # Mondays whose decision left no live worker, or skipped
    previous: Book | None = None
    session: _Session | None = None
    finished = False
    log = None if stderr is None else Path(stderr).open("ab")
    try:
        with tempfile.TemporaryDirectory(prefix="t9-worker-home-") as home:
            command = worker_command(worker, strategy, Path(home), runtime=runtime)
            for t0 in decisions:
                if t0 in skipped:
                    status, cause = skipped[t0]
                    week = WeekBook(t0, status, None, SKIPPED_DETAIL, True, cause)
                    lost.add(t0)
                    weeks.append(week)
                    if on_week is not None:
                        on_week(week)
                    continue
                ctx = StoreContext(
                    store,
                    t0,
                    previous_book=previous,
                    limits=limits,
                    run_seed=runtime.run_seed,
                    max_rows=runtime.max_rows_per_request,
                )
                if context_factory is not None:
                    ctx = context_factory(t0, previous)

                cause = None
                try:
                    if session is None:
                        session, failure = _start(
                            command,
                            log,
                            limits,
                            runtime,
                            on_up,
                            require_proc_cpu,
                            worker.configuration,
                        )
                        cause = "start"
                        if session is not None and weeks:
                            session, failure = _catch_up(
                                session, store, weeks, lost, limits, runtime, context_factory
                            )
                            cause = "catch-up"
                    if session is None:  # lost at its start or catch-up: recorded as such
                        week = WeekBook(
                            ctx.decision_time, failure[0], None, failure[1], True, cause
                        )
                    else:
                        week, cause, stats = _decide(session, ctx, limits, runtime)
                        if cause is not None:
                            session.kill()
                            session = None
                        if on_decision is not None:
                            on_decision(ctx.decision_time, stats)
                finally:
                    ctx.close()
                if normalize_week is not None:
                    week = normalize_week(week)
                # R-LOST-EXPLICIT: every week carries the broker's own record of a lost worker
                week = dataclasses.replace(week, lost=cause is not None, lost_cause=cause or "")
                if week.lost:
                    lost.add(t0)
                    if on_lost is not None:
                        on_lost(t0, cause)
                if week.status == "valid":
                    previous = week.book
                weeks.append(week)
                if on_week is not None:
                    on_week(week)
            finished = True
    finally:
        if session is not None:
            if finished:
                session.close()
            else:
                session.kill()
        if log is not None:
            log.close()
    return BookStream(tuple(weeks))


def lost_cause(week: WeekBook) -> str | None:
    """Why ``week``'s worker was lost (``LOST_CAUSES``), or None when its ``decide()`` returned --
    read only from the week's explicit record, which the broker writes for every week it produces
    (R-LOST-EXPLICIT); never inferred from its wording. A week that carries no record (from a
    stream frame written before it) is a ``ValueError``: re-run the pass."""

    if week.lost is None:
        raise ValueError(
            f"the week at {week.decision_time} carries no lost-worker record (a stream written "
            "before R-LOST-EXPLICIT): re-run the catch-up"
        )
    return week.lost_cause if week.lost else None


def _catch_up(
    session: _Session,
    store: CausalStore,
    weeks: Sequence[WeekBook],
    lost: set[pd.Timestamp],
    limits: BookLimits,
    runtime: StrategyRuntime,
    context_factory: Callable | None = None,
) -> tuple[_Session | None, tuple[str, str] | None]:
    """Rebuild a restarted worker's state (R-TIMEOUT-SKIP): replay every earlier Monday of the run
    whose decision left a live worker, in order, each with the ``previous_book`` it had, under the
    decision limits, its answer discarded. ``(session, None)``, or ``(None, (status, detail))``
    when a catch-up decision fails (its worker is killed)."""

    previous: Book | None = None
    for week in weeks:
        if week.decision_time not in lost:
            ctx = StoreContext(
                store,
                week.decision_time,
                previous_book=previous,
                limits=limits,
                run_seed=runtime.run_seed,
                max_rows=runtime.max_rows_per_request,
            )
            if context_factory is not None:
                ctx = context_factory(week.decision_time, previous)
            try:
                again, cause, _ = _decide(session, ctx, limits, runtime)
            finally:
                ctx.close()
            if cause is not None:
                session.kill()
                detail = (
                    f"the restarted worker's catch-up of {week.decision_time.date()} failed "
                    f"({cause}): {again.status}: {again.detail}"
                )
                return None, (again.status, detail)
        if week.status == "valid":
            previous = week.book
    return session, None


# --------------------------------------------------------------------------------------------------
# one worker


class _LimitExceededError(Exception):
    """A limit was exceeded."""


class _WorkerGoneError(Exception):
    """The worker exited or closed its end of the protocol."""


_CANCEL_CHECK = contextvars.ContextVar("top40v9_cancel_check", default=None)


@contextlib.contextmanager
def cancellation(check):
    token = _CANCEL_CHECK.set(check)
    try:
        yield
    finally:
        _CANCEL_CHECK.reset(token)


class _Clock:
    """The limits of one phase (a decision, or a worker's start): wall seconds by the monotonic
    clock, CPU seconds by the worker's process tree, counted from ``start_cpu``."""

    def __init__(self, session: _Session, runtime: StrategyRuntime, start_cpu: float) -> None:
        self._session = session
        self._cpu_limit = runtime.cpu_seconds_per_decision
        self._wall_limit = runtime.wall_seconds_per_decision
        self._start = time.monotonic()
        self._start_cpu = start_cpu
        self._last_cpu_check = -math.inf
        self._cpu_seen = 0.0  # the largest CPU delta sampled so far

    def check(self) -> None:
        check = _CANCEL_CHECK.get()
        if check is not None:
            check()
        now = time.monotonic()
        wall = now - self._start
        if wall > self._wall_limit:
            raise _LimitExceededError(
                f"the wall limit of {self._wall_limit} s was exceeded ({wall:.2f} s)"
            )
        if self._session.proc_cpu and now - self._last_cpu_check >= _POLL_SECONDS:
            self._last_cpu_check = now
            cpu = self._session.sample() - self._start_cpu
            self._cpu_seen = max(self._cpu_seen, cpu)
            if cpu > self._cpu_limit:
                raise _LimitExceededError(
                    f"the CPU limit of {self._cpu_limit} s was exceeded ({cpu:.2f} s)"
                )

    def stats(self, worker_cpu: float | None = None) -> DecisionStats:
        """The phase so far, with one last sample while the worker still runs; without
        ``/proc``, the CPU the worker reported (``worker_cpu``; NaN when it reported none)."""

        wall = time.monotonic() - self._start
        if not self._session.proc_cpu:
            cpu = math.nan if worker_cpu is None else worker_cpu
            return DecisionStats(cpu, wall, 0, "worker")
        if self._session.process.returncode is None:
            self._cpu_seen = max(self._cpu_seen, self._session.sample() - self._start_cpu)
        return DecisionStats(self._cpu_seen, wall, self._session.peak_vsize, "proc")

    def wait_ms(self) -> int:
        """How long the next poll may block, in milliseconds: one poll interval, never past the
        wall limit, never zero (no busy loop)."""

        remaining = self._wall_limit - (time.monotonic() - self._start)
        return max(1, math.ceil(1000 * min(_POLL_SECONDS, remaining)))


class _Session:
    """One worker process. The broker writes frames to its stdin and reads frames from its
    stdout, both non-blocking, checking the clock between every step, and drains its stderr
    whenever it waits."""

    def __init__(self, command: WorkerCommand, log: IO[bytes] | None) -> None:
        try:
            self.process = subprocess.Popen(
                command.argv,
                cwd=command.cwd,
                env=command.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as error:  # a launcher binary missing from PATH, an unusable cwd, ...
            raise LauncherError(f"the worker could not be spawned: {error}") from error
        self.pid = self.process.pid
        self.proc_cpu = _proc_readable(self.pid)  # False where /proc is hidden from the broker
        self.memory_cap = command.memory_cap
        self.memory_margin = command.memory_margin
        self.vsize = 0  # the largest address space in the worker's tree at the last sample
        self.peak_vsize = 0  # the largest ``vsize`` sampled since it was last reset
        self._log = log
        self._tail = bytearray()
        self._stderr_cap = command.stderr_cap
        self._kept = 0  # bytes of this worker's stderr written to the log so far
        self._writer = self.process.stdin.fileno()
        self._reader = self.process.stdout.fileno()
        self._errors = self.process.stderr.fileno()
        os.set_blocking(self._writer, False)
        os.set_blocking(self._errors, False)
        # poll, not select: select() cannot watch a descriptor numbered 1024 or above.
        self._writable = select.poll()
        self._writable.register(self._writer, select.POLLOUT)
        self._readable = select.poll()
        self._readable.register(self._reader, select.POLLIN)
        self._erring = select.poll()
        for poller in (self._writable, self._readable, self._erring):
            poller.register(self._errors, select.POLLIN)
        self._stderr_open = True
        self._frames = FrameReader(MAX_WORKER_FRAME_BYTES)
        self._eof = False

    def sample(self) -> float:
        """CPU seconds used so far by the worker's whole process tree; records its largest
        address space in ``vsize``. 0.0 once the worker is reaped, or without ``/proc``."""

        if self.process.returncode is not None or not self.proc_cpu:
            return 0.0
        table = _process_table()
        family = _family(self.pid, table)
        self.vsize = max((table[pid][2] for pid in family), default=0)
        self.peak_vsize = max(self.peak_vsize, self.vsize)
        return sum(table[pid][1] for pid in family) / _CLOCK_TICKS

    def near_cap(self) -> bool:
        """Whether the last sample found the worker within the margin of its memory cap."""

        return self.vsize >= self.memory_cap - self.memory_margin

    def stderr_tail(self) -> str:
        """The end of what the worker wrote to stderr (at most 16 kiB)."""

        return self._tail.decode("utf-8", "replace")

    def send(self, data: bytes, clock: _Clock) -> None:
        view, sent = memoryview(data), 0
        while sent < len(view):
            clock.check()
            ready = dict(self._writable.poll(clock.wait_ms()))
            if self._errors in ready:
                self._drain()
            if self._writer not in ready:
                continue
            try:
                sent += os.write(self._writer, view[sent : sent + _CHUNK])
            except BlockingIOError:
                continue
            except (BrokenPipeError, ConnectionResetError):
                raise _WorkerGoneError(self._exit_detail()) from None

    def receive(self, clock: _Clock) -> tuple[bytes, bytes]:
        while True:
            popped = self._frames.pop()
            if popped is not None:
                return popped
            if self._eof:
                raise _WorkerGoneError(self._exit_detail())
            clock.check()
            ready = dict(self._readable.poll(clock.wait_ms()))
            if self._errors in ready:
                self._drain()
            if self._reader in ready:
                chunk = os.read(self._reader, _CHUNK)
                if chunk:
                    self._frames.feed(chunk)
                else:
                    self._eof = True

    def kill(self) -> None:
        """Kill the worker's whole process tree, reap it and drain what it left on stderr."""

        if self.process.returncode is None:  # the pid is still ours: not reaped, not recycled
            if self.proc_cpu:  # without /proc, the session's process group is all there is
                for pid in _family(self.pid, _process_table()):
                    _signal(lambda target=pid: os.kill(target, signal.SIGKILL))
            _signal(lambda: os.killpg(self.pid, signal.SIGKILL))
        self.process.wait()
        self._drain()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()

    def close(self) -> None:
        """Say ``bye`` and give the worker a moment to exit; then make sure it is gone."""

        if self.process.poll() is None:
            grace = StrategyRuntime(
                cpu_seconds_per_decision=math.inf, wall_seconds_per_decision=_EXIT_GRACE_SECONDS
            )
            try:
                self.send(json_frame({"op": "bye"}), _Clock(self, grace, 0.0))
                self._wait(_EXIT_GRACE_SECONDS)
            except (_LimitExceededError, _WorkerGoneError, OSError):
                pass
        self.kill()

    def _drain(self) -> None:
        """Move what the worker has written to stderr so far into the log and the tail."""

        while self._stderr_open:
            try:
                chunk = os.read(self._errors, _CHUNK)
            except BlockingIOError:
                break
            except OSError:
                chunk = b""
            if not chunk:  # every writer is gone
                self._stderr_open = False
                for poller in (self._writable, self._readable, self._erring):
                    poller.unregister(self._errors)
                break
            if self._log is not None and self._kept <= self._stderr_cap:
                room = self._stderr_cap - self._kept
                self._log.write(chunk[:room])
                self._kept += min(len(chunk), room)
                if len(chunk) > room:  # past the cap: one line saying so, the rest dropped
                    self._log.write(_TRUNCATED % self._stderr_cap)
                    self._kept = self._stderr_cap + 1
            self._tail += chunk
            if len(self._tail) > _STDERR_TAIL_BYTES:
                del self._tail[: len(self._tail) - _STDERR_TAIL_BYTES]
        if self._log is not None:
            self._log.flush()

    def _wait(self, timeout: float) -> int | None:
        """The worker's exit code once it has exited, draining its stderr meanwhile; None when
        it is still running after ``timeout`` seconds."""

        deadline = time.monotonic() + timeout
        while (code := self.process.poll()) is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait = min(remaining, _POLL_SECONDS)
            if self._stderr_open:
                if self._erring.poll(max(1, math.ceil(1000 * wait))):
                    self._drain()
            else:
                time.sleep(wait)
        return code

    def _exit_detail(self) -> str:
        """Why the worker went away: ``MEMORY_DETAIL`` when it ran out of memory (see the module
        docstring), else its exit code or signal."""

        code = self._wait(_REAP_SECONDS)
        if code is None:
            return "the worker closed its end of the protocol"
        if code in (EXIT_MEMORY, -signal.SIGKILL, 128 + signal.SIGKILL) or self.near_cap():
            return MEMORY_DETAIL
        if code < 0:
            return f"the worker was killed by signal {-code}"
        return f"the worker exited with code {code} before answering"


def _start(
    command: WorkerCommand,
    log: IO[bytes] | None,
    limits: BookLimits,
    runtime: StrategyRuntime,
    on_up: Callable[[Mapping[str, object]], None] | None,
    require_proc_cpu: bool = False,
    configuration: dict | None = None,
) -> tuple[_Session | None, tuple[str, str] | None]:
    """``(worker, None)`` for a ready worker, or ``(None, (status, detail))`` when the strategy's
    import or build failed or overran. A failure before the worker is ``up`` raises
    ``LauncherError``. ``on_up`` sees the up report while the worker waits for ``load``; if it
    raises, the worker is killed before any strategy byte ran and the exception propagates."""

    hello = json_frame(
        {
            "op": "hello",
            "limits": encode_limits(limits),
            "seed": runtime.run_seed,
            "configuration": configuration or {},
        }
    )
    session = _Session(command, log)
    if require_proc_cpu and not session.proc_cpu:
        session.kill()
        raise LauncherError(
            f"/proc/{session.pid}/stat is not readable here, so the worker's CPU cannot be "
            "limited or measured; this run requires it (require_proc_cpu)",
            session.stderr_tail(),
        )
    launch = _Clock(session, runtime, 0.0)  # everything since the spawn counts
    try:
        session.send(hello, launch)
        report = _up_report(_next_message(session, launch))
    except (_LimitExceededError, _WorkerGoneError, ProtocolError) as error:
        session.kill()
        raise LauncherError(str(error), session.stderr_tail()) from None
    if on_up is not None:
        try:
            on_up(report)
        except BaseException:
            session.kill()
            raise

    clock = _Clock(session, runtime, session.sample())  # from here on, the strategy's own time
    try:
        session.send(json_frame({"op": "load"}), clock)
        message = _next_message(session, clock)
        if message == {"op": "ready"}:
            return session, None
        detail = failure_detail(message)
        if detail is None:
            raise ProtocolError(f"expected ready or failed, got {message!r}")
        failure = ("error", detail)
    except _LimitExceededError as error:
        session.sample()
        if session.near_cap():
            failure = ("error", MEMORY_DETAIL)
        else:
            failure = ("timeout", f"while the worker started: {error}")
    except _WorkerGoneError as error:
        detail = str(error)
        if detail != MEMORY_DETAIL:
            detail = f"while the worker started: {detail}"
        failure = ("error", detail)
    except ProtocolError as error:
        failure = ("error", f"protocol violation while the worker started: {error}")
    session.kill()
    return None, failure


def _up_report(message: Mapping) -> dict[str, object]:
    """The report of an ``up`` message, or ``ProtocolError`` for anything else."""

    if message.get("op") != "up" or set(message) != {"op", "landlock"}:
        raise ProtocolError(f"the worker answered hello with {message!r}, not up")
    confinement = message["landlock"]
    applied = isinstance(confinement, int) and not isinstance(confinement, bool)
    if not (applied and confinement > 0) and not (
        isinstance(confinement, str) and confinement.startswith("unavailable: ")
    ):
        raise ProtocolError(f"up reports landlock {confinement!r}")
    return {"landlock": confinement}


def _next_message(session: _Session, clock: _Clock) -> dict:
    kind, body = session.receive(clock)
    if kind != JSON_FRAME:
        raise ProtocolError("the worker sent an A frame")
    return load_json(body)


def _decide(
    session: _Session, ctx: StoreContext, limits: BookLimits, runtime: StrategyRuntime
) -> tuple[WeekBook, str | None, DecisionStats]:
    """One decision: the week; None when ``decide()`` returned and the worker may take the next
    one, else why the worker was lost (``LOST_CAUSES``); and what it cost."""

    _note_decision()
    session.peak_vsize = 0
    clock = _Clock(session, runtime, session.sample())
    week, cause, worker_cpu = _exchange(session, ctx, limits, clock)
    return week, cause, clock.stats(worker_cpu)


def _exchange(
    session: _Session, ctx: StoreContext, limits: BookLimits, clock: _Clock
) -> tuple[WeekBook, str | None, float | None]:
    """The decision's messages: the week, why the worker was lost (None when it may go on), and
    the CPU seconds the worker reported for it (None without a reply)."""

    t0 = ctx.decision_time
    try:
        session.send(json_frame(decide_message(ctx)), clock)
        while True:
            message = _next_message(session, clock)
            if message.get("op") == "get":
                session.send(reply_to_get(ctx, message), clock)
                continue
            worker_cpu = _worker_cpu(message)
            week = judge(t0, message, ctx.universe, limits)
            out_of_memory = message.get("memory", False) is True  # replace the worker
            return week, ("memory" if out_of_memory else None), worker_cpu
    except _LimitExceededError as error:
        session.sample()
        if session.near_cap():  # stuck at its memory cap (a spinning BLAS), not just slow
            return WeekBook(t0, "error", None, MEMORY_DETAIL), "memory", None
        return WeekBook(t0, "timeout", None, str(error), True, "timeout"), "timeout", None
    except _WorkerGoneError as error:
        cause = "memory" if str(error) == MEMORY_DETAIL else "death"
        return WeekBook(t0, "error", None, str(error)), cause, None
    except ProtocolError as error:
        return WeekBook(t0, "error", None, f"protocol violation: {error}"), "protocol", None


def _worker_cpu(message: dict) -> float | None:
    """Take the worker's own CPU seconds for the decision (``"cpu"``, a ``float.hex()``) out of
    its reply, or None when the reply carries none; anything but a finite, non-negative float
    is a ``ProtocolError``."""

    if "cpu" not in message:
        return None
    seconds = unhex(message.pop("cpu"))
    if not (math.isfinite(seconds) and seconds >= 0.0):
        raise ProtocolError(f"the worker reported {seconds!r} CPU seconds")
    return seconds


# --------------------------------------------------------------------------------------------------
# the process tree


def _proc_readable(pid: int) -> bool:
    """Whether this process can read ``/proc/<pid>/stat``, which CPU accounting needs."""

    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            handle.read()
    except OSError:
        return False
    return True


def _process_table() -> dict[int, tuple[int, int, int]]:
    """``{pid: (ppid, utime + stime + cutime + cstime in clock ticks, vsize in bytes)}`` of every
    visible process."""

    table: dict[int, tuple[int, int, int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                data = handle.read()
            fields = data[data.rfind(b")") + 2 :].split()  # the name may hold spaces and ")"
            ticks = sum(int(value) for value in fields[11:15])
            table[int(name)] = (int(fields[1]), ticks, int(fields[20]))
        except (OSError, IndexError, ValueError):
            continue
    return table


def _family(root: int, table: dict[int, tuple[int, int, int]]) -> list[int]:
    """``root`` and every live descendant of it in ``table``."""

    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    seen: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid in seen or pid not in table:
            continue
        seen.add(pid)
        found.append(pid)
        stack.extend(children.get(pid, ()))
    return found


def _taskset(cpus: tuple[int, ...] | None) -> list[str]:
    if cpus is None:
        return []  # Inherit the outer affinity without any attempt to expand it.
    selected = require_cpu_subset(cpus)
    return ["taskset", "-c", ",".join(str(cpu) for cpu in selected)]


def _python_home(venv: Path) -> Path:
    """The interpreter install a venv runs on: the parent of ``pyvenv.cfg``'s ``home``, unresolved
    (the venv's links name that exact path).

    It is bound into the sandbox, so it must be an interpreter install -- it holds the standard
    library, ``lib/python3.*/os.py`` -- and never the organizer's home directory or an ancestor of
    it: a stray ``home`` such as a ``~/.local/bin`` shim must not bind half the host. A home that
    does not exist is left to bwrap, which then refuses to start: a ``LauncherError``.
    """

    config = venv / "pyvenv.cfg"
    try:
        text = config.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"{venv} is not a venv: {error}") from None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() != "home":
            continue
        home = Path(value.strip())
        if not home.is_absolute():
            raise ValueError(f"{config} names a relative interpreter home: {home}")
        root = home.parent
        user = Path.home().resolve()
        if root.resolve() == user or root.resolve() in user.parents:
            raise ValueError(
                f"{config} names {root} as the interpreter install: that is the home directory "
                "or one of its ancestors, and it is never bound into a sandbox"
            )
        if root.exists() and not any(root.glob("lib/python3*/os.py")):
            raise ValueError(
                f"{config} names {root}, which is not an interpreter install: it holds no "
                "lib/python3.*/os.py"
            )
        return root
    raise ValueError(f"{config} names no interpreter home")


def _signal(send: Callable[[], None]) -> None:
    try:
        send()
    except (ProcessLookupError, PermissionError):
        pass


__all__ = [
    "SANDBOXES",
    "LOST_CAUSES",
    "SKIPPED_DETAIL",
    "STRATEGY_FILE",
    "UNKNOWN_KIND",
    "DecisionStats",
    "LauncherError",
    "RequestRecord",
    "SubmissionError",
    "WorkerCommand",
    "WorkerSpec",
    "bwrap_argv",
    "check_submission",
    "decide_message",
    "record_requests",
    "reply_to_get",
    "run_strategy",
    "worker_command",
    "lost_cause",
    "worker_env",
]
