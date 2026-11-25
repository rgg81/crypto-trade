"""``t8``: the Top-40 V8 team kit (spec §6, §7; plan Task 22).

Inside a team's jail the kit is ``/work/kit``: ``bin/t8`` runs
``"$T8_PYTHON" -B -s -P -m crypto_trade.tournament.v8.kit`` with ``PYTHONPATH=/work/kit/lib``
(``kit_build.materialise`` writes it; ``-P`` keeps the lane, the working directory, off
``sys.path``, so no file a team leaves there can stand in for the kit or a module it imports).
A team writes only ``strategy.py``; everything else it does goes through these commands:

=========================  =========================================================================
``eval STRATEGY``           take a ledger begin, then run the strategy over the IS Mondays (or one
                            fold, ``--weeks FOLD``), score it at every cost multiplier, write
                            ``runs/<seq>/`` and print the scorecard
``check STRATEGY``          quick integrity: source review and one pass whose every IS week is valid
``integrity STRATEGY``      full integrity (``--quick`` for quick): what the official run applies
``diagnose RUN``            one row per decision: positions, stops, delistings, the week's P&L
``compare RUN_A RUN_B``     the two scorecards side by side and their holdings cosine
``data``                    the IS mount's coverage
``ledger``                  the team's trial ledger, counted
``budget``                  the time left
``thesis check|register``   check a ``thesis.json`` on the organizer's path (``thesis.check``),
                            print its canonical tokens; register its canonical form
``thesis status``           the organizer's verdict on the registered thesis
``submit RUN``              quick integrity on the run's source, then the submission receipt
``done``                    tell the organizer the session is finished
=========================  =========================================================================

**The budget line comes first.** Every command prints ``[budget] 4h12m left (deadline ...)``,
read from ``$T8_CLOCK/budget.json`` (``clock.read_public``), before anything else -- before its
arguments are even parsed, so a usage error and ``--help`` show it too. A budget that cannot be
read -- missing, corrupt, stale -- prints ``[budget] unavailable (<reason>)`` and the command
carries on, except ``submit``, which refuses with exit code 5 and writes nothing; so does a
``submit`` at or past the deadline, checked again just before the receipt is written
(R-SUBMIT-BUDGET). ``submit`` reads the deadline from the jail's ``/clock/budget.json`` alone:
``$T8_CLOCK`` and ``--clock`` move only the other commands' line, so no ``budget.json`` a team
writes can reopen a closed round. Its line comes from ``/clock`` too.

**The ledger comes before the data.** ``eval`` appends its begin to the team's ledger -- always
``ledger.JAIL_LEDGER``, never a path from the environment or the command line -- before it opens
the mount, and it refuses to run unless ``Ledger.check`` finds that begin open
(R-TICKET-KIT-ONLY). An evaluation that fails afterwards closes its begin with a ``failed`` end; one
that is killed leaves an orphan. Either way it counts: the begin count is the DSR trial count. The
scorecard shows the DSR at this file's count, labelled as the local count: the official DSR uses
the organizer's witnessed copy.

**The strategy runs from its source.** ``eval``, ``check``, ``integrity`` and ``submit`` read the
team's file once and run a private copy, ``strategy.py`` alone in a fresh directory
(R-STRATEGY-FROM-SOURCE), so notes and helpers beside the team's file never matter. ``submit``
checks the team's OWN ledger file for the evaluation the run names: a begin of its candidate over
the whole IS, by this kit, policy and mount, closed ``ok`` (R-SUBMIT-FROM-LEDGER). So every
submitted candidate is a counted trial; writing ledger records by hand is prohibited, and known
limitations are recorded by the organizer. The receipt names the begin and end by digest, for the
organizer to confirm against the WITNESS copy, and the end record's metrics it carries are the
team's claim, as informational as ``summary.json`` -- the official evaluation recomputes everything.
``submit`` then reruns quick integrity on the run's source (R-SUBMIT-QUICK-INTEGRITY), insists the
books come out the same, and writes ``candidates/<sha256>/strategy.py`` and
``outbox/SUBMISSION.json``.

**Paths.** The IS mount is ``$T8_DATA`` (a directory named ``is-<id>``, or one holding exactly
one), the clock directory ``$T8_CLOCK`` (default ``/clock``), the worker's interpreter
``$T8_PYTHON`` (default this one), and the lane the jail's ``/work/lane``. ``--data``, ``--clock``
and ``--lane`` override them for the organizer's tests; they are hidden from the help and never
move the ledger.

Exit codes: 0 done; 1 an error (a missing file, an unreadable mount, an organizer fault); 2 a
usage error; 3 a check that failed (integrity, a thesis); 4 ``submit`` refused the candidate; 5
``submit`` refused for the deadline or the budget.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from crypto_trade.tournament.v8 import metrics, source_review, tearsheet
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.broker import LauncherError, WorkerSpec
from crypto_trade.tournament.v8.clock import (
    PUBLIC_NAME,
    ClockError,
    PublicBudget,
    format_duration,
    format_utc,
    read_public,
)
from crypto_trade.tournament.v8.context import LeakError
from crypto_trade.tournament.v8.engine import EngineConfig, SimResult, simulate
from crypto_trade.tournament.v8.integrity import (
    UNPARSEABLE,
    asset_names,
    is_mondays,
    run_integrity,
    stage_source,
    strategy_pass,
)
from crypto_trade.tournament.v8.kit_eda import MountError, mount_id, open_mount
from crypto_trade.tournament.v8.ledger import (
    JAIL_LEDGER,
    Ledger,
    LedgerError,
    LedgerRecord,
    LedgerTicket,
)
from crypto_trade.tournament.v8.ledger import _LockTimeoutError as LedgerTimeout
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.scoring import score
from crypto_trade.tournament.v8.similarity import holdings_cosine
from crypto_trade.tournament.v8.simulation import (
    btc_regimes,
    evaluate_stream,
    load_market,
    strict_json,
)
from crypto_trade.tournament.v8.source_review import Finding
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.thesis import check as check_thesis
from crypto_trade.tournament.v8.thesis import signal_tokens
from crypto_trade.tournament.v8.trial_client import RemoteLedger
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, mondays, stage_bounds

# The jail's mounts (``jail.JAIL_LANE`` and ``jail.JAIL_CLOCK``, restated: the jail module is
# organizer-only and never ships in the kit).
JAIL_LANE = Path("/work/lane")
JAIL_CLOCK = Path("/clock")
DATA_ENV = "T8_DATA"
CLOCK_ENV = "T8_CLOCK"
PYTHON_ENV = "T8_PYTHON"

RUNS = "runs"
OUTBOX = "outbox"
CANDIDATES = "candidates"
SUBMISSIONS = "submissions"
THESIS_DIR = "thesis"
FEEDBACK = "feedback"
SUBMISSION = "SUBMISSION.json"
THESIS_RECEIPT = "THESIS.json"
THESIS_STATUS = "THESIS-STATUS.json"
DONE = "DONE"
STRATEGY = "strategy.py"
SUMMARY = "summary.json"
WORKER_LOG = "worker.log"
TEARSHEET = "tearsheet.html"
RUN_SCHEMA = "top40-v8-kit-run-v1"
SUBMISSION_SCHEMA = "top40-v8-submission-v2"
THESIS_RECEIPT_SCHEMA = "top40-v8-thesis-receipt-v1"
FULL_WINDOW = "IS"
LEDGER_METRICS = (
    "run",
    "sharpe_2x",
    "worst_fold_2x",
    "max_dd_2x",
    "cagr_2x",
    "sharpe_1x",
    "cagr_1x",
    "max_dd_1x",
    "positive_folds",
    "dsr",
    "weeks",
    "invalid_weeks",
    "cpu_seconds_max",
)
"""The metrics ``eval`` writes into its ledger end record, and the only ones a submission receipt
copies from one (``None`` where absent; any other name dropped)."""
BENCHMARK_LABEL = "BTCUSDT buy-and-hold"
TEAM = "you"  # the name a provisional score carries: the kit never knows the team's

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_FAILED = 3
EXIT_REFUSED = 4
EXIT_DEADLINE = 5

# Presentation, not policy: when the per-decision CPU earns a warning (a fraction of the policy's
# cap), how many run-number reservations to try before giving up, how much of a week's failure
# detail a summary keeps, and the scorecard's label column.
CPU_WARNING_FRACTION = 0.5
_RESERVE_ATTEMPTS = 1000
_DETAIL_CHARS = 300
_LABEL_WIDTH = 19
_RUN_NAME = re.compile(r"\d{4,}")
_PARTIAL_NAME = re.compile(r"\.(\d{4,})\.partial")
_HEX64 = re.compile(r"[0-9a-f]{64}")

_PACKAGE_DIR = Path(__file__).resolve().parent
_LIB = _PACKAGE_DIR.parents[2]  # <kit>/lib in a materialised kit
_KIT_ROOT = _LIB.parent
_SDK_PACKAGE = "t8sdk"


class KitError(RuntimeError):
    """A command could not do what it was asked; ``code`` is its exit code."""

    def __init__(self, message: str, code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.code = code


@dataclasses.dataclass(frozen=True)
class Kit:
    """Where one command runs: the IS mount, the clock directory the budget line reads, the
    clock directory ``submit`` obeys (the jail's ``/clock``, M1), the lane, the worker's
    interpreter, the ledger and the clock it reads the time from."""

    data: Path | None
    clock: Path
    jail_clock: Path
    lane: Path
    python: Path
    ledger: Ledger
    now: Callable[[], float]


# --------------------------------------------------------------------------------------------------
# the command line


def default_lane() -> Path:
    """The lane: the jail's bind mount, never an environment variable."""

    return JAIL_LANE


def integrity_cost(mode: str) -> tuple[int, int]:
    """``(runs, decisions)`` of an integrity run. Quick: one pass over the IS Mondays. Full: two
    complete IS passes (the second is the determinism check) and the invariance suite's runs --
    the base window, ``future_append`` and ``corrupt_future`` (the weeks before the cut),
    ``determinism``, ``pseudonymise`` (its window, then the full IS: R-INVARIANCE-FULL-IS), a
    calendar shift per ``calendar_shift_days``, the full-IS shift, ``magnitude_scale`` (window,
    then full IS) and ``perturbation`` -- as ``integrity.run_integrity`` makes them."""

    full = len(stage_mondays_is())
    if mode == "quick":
        return 1, full
    if mode != "full":
        raise ValueError(f"mode must be quick or full, got {mode!r}")
    inv = POLICY.invariance
    window, cut = inv.window_mondays, inv.cut_monday - 1
    shifts = [window] * len(inv.calendar_shift_days)
    suite = [window, cut, cut, window, window, full, *shifts, full, window, full, window]
    return 2 + len(suite), 2 * full + sum(suite)


def stage_mondays_is() -> pd.DatetimeIndex:
    return mondays(*stage_bounds(Stage.IS))


def build_parser() -> argparse.ArgumentParser:
    folds = len(fold_bounds(Stage.IS))
    full_runs, full_decisions = integrity_cost("full")
    _, quick_decisions = integrity_cost("quick")
    parser = argparse.ArgumentParser(
        prog="t8",
        allow_abbrev=False,
        description=(
            "The Top-40 V8 team kit. Every command prints the time left first. The kit's docs are "
            "in /work/kit/docs (RULES, API, DATA, TAXONOMY, PLAYBOOK)."
        ),
    )
    for flag in ("--data", "--clock", "--lane"):  # organizer tests only; never the ledger
        parser.add_argument(flag, type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    command = commands.add_parser(
        "eval",
        help="evaluate a strategy over the IS (a ledger trial)",
        description=(
            "Record a trial in the ledger, then run the strategy over every IS Monday (or one "
            "fold), score it with the engine at 1x and 2x costs, write runs/<seq>/ and print the "
            "scorecard. Every eval counts as a trial in the deflated Sharpe."
        ),
    )
    command.add_argument("strategy", type=Path, help="the strategy file (run from a copy)")
    command.add_argument("--label", help="a note for the ledger and the run")
    command.add_argument(
        "--weeks",
        type=_fold,
        metavar="FOLD",
        help=f"evaluate one IS fold (1-{folds}) instead of the whole IS; submit needs a full run",
    )

    command = commands.add_parser(
        "check",
        help="quick integrity: source review + one valid IS pass",
        description=(
            f"Quick integrity: the source review and one pass over the {quick_decisions} IS "
            "Mondays, every book of which must be valid. Not a trial."
        ),
    )
    command.add_argument("strategy", type=Path)

    command = commands.add_parser(
        "integrity",
        help="full integrity (the official suite); --quick for quick",
        description=(
            f"Full integrity, as the official evaluation applies it: about {full_runs} runs and "
            f"{full_decisions} decisions (two complete IS passes plus the invariance suite). "
            f"--quick: 1 run, {quick_decisions} decisions (what submit requires). Not a trial."
        ),
    )
    command.add_argument("strategy", type=Path)
    command.add_argument("--quick", action="store_true", help="quick integrity only")

    command = commands.add_parser("diagnose", help="per-week table of a run")
    command.add_argument("run", help="a run number (as eval printed it) or a run directory")
    command.add_argument(
        "--cost",
        type=float,
        choices=[float(m) for m in POLICY.costs.cost_multipliers],
        default=float(POLICY.scoring.fold_cost_multiplier),
        help="the cost multiplier to show (default 1)",
    )

    command = commands.add_parser("compare", help="two runs side by side")
    command.add_argument("run_a")
    command.add_argument("run_b")

    commands.add_parser("data", help="the IS mount's coverage")
    commands.add_parser("ledger", help="the trial ledger, counted")
    commands.add_parser("budget", help="the time left")

    command = commands.add_parser("thesis", help="validate, register or follow the thesis")
    actions = command.add_subparsers(dest="action", required=True, metavar="ACTION")
    actions.add_parser("check", help="validate a thesis file").add_argument("file", type=Path)
    actions.add_parser("register", help="validate and register it").add_argument("file", type=Path)
    actions.add_parser("status", help="the organizer's verdict on the registered thesis")

    command = commands.add_parser(
        "submit",
        help="submit the candidate of a full-IS run",
        description=(
            "Submit the strategy a full-IS eval ran: quick integrity on that exact source, the "
            "same books as the run, then candidates/<sha>/strategy.py and outbox/SUBMISSION.json. "
            "Refused (exit 5) at or after the deadline or without a readable budget; the last "
            "receipt before the deadline counts, and an older candidate may be submitted again."
        ),
    )
    command.add_argument("run")
    command = commands.add_parser("handoff", help="return control to the other team role")
    command.add_argument("role", choices=("researcher", "engineer"))
    command.add_argument("message", help="a concise task or report; also write detail in the lane")
    commands.add_parser("done", help="tell the organizer the session is finished")
    return parser


def _fold(text: str) -> int:
    folds = len(fold_bounds(Stage.IS))
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"FOLD is a number from 1 to {folds}") from None
    if not 1 <= value <= folds:
        raise argparse.ArgumentTypeError(f"FOLD is a number from 1 to {folds}, not {value}")
    return value


def main(
    argv: Sequence[str] | None = None,
    *,
    ledger: Ledger | None = None,
    now: Callable[[], float] | None = None,
    submit_clock: Path | None = None,
) -> int:
    """Run one ``t8`` command; return its exit code.

    ``ledger``, ``now`` and ``submit_clock`` are hooks for the organizer's tests, never reachable
    from the command line: the ledger is ``JAIL_LEDGER``, and ``submit`` reads its deadline from
    the jail's ``/clock`` alone -- ``--clock`` and ``$T8_CLOCK`` move only the budget line of the
    other commands (M1), so no file the team writes can reopen a closed round.

    The budget line is printed before the arguments are parsed, so a usage error and ``--help``
    show it too (M4)."""

    tokens = list(sys.argv[1:] if argv is None else argv)
    early = _early_options(tokens)
    kit = Kit(
        data=early.data or _environment_path(DATA_ENV),
        clock=early.clock or _environment_path(CLOCK_ENV) or JAIL_CLOCK,
        jail_clock=JAIL_CLOCK if submit_clock is None else Path(submit_clock),
        lane=early.lane or default_lane(),
        python=Path(os.environ.get(PYTHON_ENV) or sys.executable),
        ledger=RemoteLedger(JAIL_LEDGER) if ledger is None else ledger,
        now=time.time if now is None else now,
    )
    command = next((token for token in early.rest if not token.startswith("-")), None)
    budget, why = read_budget(kit, kit.jail_clock if command == "submit" else kit.clock)
    print(budget_line(kit, budget, why), flush=True)
    try:
        args = build_parser().parse_args(tokens)
    except SystemExit as stop:  # --help, or a usage error argparse has already explained
        code = stop.code
        return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_USAGE)
    try:
        return COMMANDS[args.command](kit, args, budget, why)
    except KitError as error:
        print(f"t8 {args.command}: {error}")
        return error.code
    except LauncherError as error:
        print(
            f"t8 {args.command}: organizer fault -- the strategy worker failed before any "
            f"strategy code ran ({error.reason}); this is never your strategy's week. Report it.\n"
            f"{error.stderr.strip()}"
        )
        return EXIT_ERROR
    except LeakError as error:
        print(f"t8 {args.command}: organizer fault -- the store served a row it may not: {error}")
        return EXIT_ERROR
    except (MountError, LedgerError, OSError) as error:
        print(f"t8 {args.command}: {error}")
        return EXIT_ERROR
    except Exception as error:  # a bug in the kit or a library: say so, never hide it
        traceback.print_exc()
        print(f"t8 {args.command}: unexpected error ({type(error).__name__}): {error}")
        return EXIT_ERROR
    finally:
        sys.stdout.flush()


def _environment_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def _early_options(tokens: Sequence[str]) -> argparse.Namespace:
    """The hidden path flags and the rest of the arguments, read before the full parse (which
    may stop at a usage error). Anything this cannot read leaves the defaults."""

    early = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    for flag in ("--data", "--clock", "--lane"):
        early.add_argument(flag, type=Path)
    try:
        known, rest = early.parse_known_args(list(tokens))
    except (argparse.ArgumentError, SystemExit):
        known, rest = argparse.Namespace(data=None, clock=None, lane=None), list(tokens)
    known.rest = rest
    return known


# --------------------------------------------------------------------------------------------------
# the budget


def read_budget(kit: Kit, clock: Path) -> tuple[PublicBudget | None, str | None]:
    """``clock/budget.json`` as of now, or ``(None, why it cannot be trusted)``."""

    path = clock / PUBLIC_NAME
    try:
        return read_public(path, now=kit.now()), None
    except (ClockError, ValueError, TypeError, OSError) as error:
        return None, " ".join(str(error).split())


def budget_line(kit: Kit, budget: PublicBudget | None, why: str | None) -> str:
    if budget is None:
        return f"[budget] unavailable ({why})"
    return budget.line(kit.now())


def _deadline_refusal(kit: Kit, budget: PublicBudget | None, why: str | None) -> str | None:
    """Why ``submit`` may not write a receipt now, or None: no readable fresh budget, or no time
    left."""

    if budget is None:
        return f"the budget cannot be read ({why}); a submission needs a fresh budget.json"
    if budget.expired(kit.now()):
        return "the deadline has passed: no time is left in this round's budget"
    return None


def cmd_budget(kit: Kit, args: argparse.Namespace, budget: PublicBudget | None, why) -> int:
    if budget is None:
        print(f"budget.json at {kit.clock / PUBLIC_NAME} cannot be trusted: {why}")
        return EXIT_ERROR
    thresholds = ", ".join(f"{m}" for m in POLICY.budget.warning_minutes)
    print(
        f"round {budget.round_id}: {format_duration(budget.remaining_at(kit.now()))} left; "
        f"published {budget.written_utc} (revision {budget.revision}); warnings at "
        f"{thresholds} minutes; submit refuses at zero"
    )
    return EXIT_OK


# --------------------------------------------------------------------------------------------------
# shared pieces


def read_strategy(path: Path) -> bytes:
    path = Path(path)
    if not path.is_file():
        raise KitError(f"no strategy file at {path}")
    return path.read_bytes()


def _store(kit: Kit) -> CausalStore:
    if kit.data is None:
        raise KitError(f"no IS mount: ${DATA_ENV} is not set")
    return open_mount(kit.data)


def _private_copy(code: bytes, stack: contextlib.ExitStack) -> Path:
    """``code`` as ``strategy.py``, alone in a fresh private directory (R-STRATEGY-FROM-SOURCE)."""

    directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="t8-strategy-")))
    return stage_source(code, directory)


def _worker(kit: Kit, stack: contextlib.ExitStack) -> WorkerSpec:
    """The plain worker: the kit's own ``t8sdk`` (``<kit>/lib``), or, run from the source tree, a
    private copy of the SDK under that name."""

    if (_LIB / _SDK_PACKAGE / "worker.py").is_file():
        parent = _LIB
    else:
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="t8-sdk-")))
        shutil.copytree(
            _PACKAGE_DIR / "sdk",
            parent / _SDK_PACKAGE,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    if not kit.python.is_absolute():
        raise KitError(f"${PYTHON_ENV} must be an absolute path to the kit's python: {kit.python}")
    return WorkerSpec(python=kit.python, sdk_parent=parent, sandbox="plain")


@functools.cache
def kit_sha256() -> str:
    """The kit's identity: ``kit_sha256`` of a materialised kit's ``MANIFEST.json``; run from the
    source tree, a digest of the package's sources (never a kit any team ran)."""

    manifest = _KIT_ROOT / "MANIFEST.json"
    if manifest.is_file() and (_LIB / _SDK_PACKAGE).is_dir():
        try:
            value = json.loads(manifest.read_text(encoding="utf-8"))["kit_sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            value = None
        if isinstance(value, str) and _HEX64.fullmatch(value):
            return value
    digest = hashlib.sha256(b"t8-unmaterialised|")
    for path in sorted(_PACKAGE_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(_PACKAGE_DIR).as_posix()
        digest.update(f"{relative}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()


def _relpath(path: Path, lane: Path) -> str:
    resolved = Path(path).resolve()
    try:
        text = resolved.relative_to(lane.resolve()).as_posix()
    except ValueError:
        text = str(resolved)
    return text[-2048:]


def _review(code: bytes, store: CausalStore) -> tuple[list[Finding], bool]:
    try:
        findings = source_review.review(code.decode("utf-8"), asset_names=asset_names(store))
    except (source_review.SourceReviewError, UnicodeDecodeError) as error:
        return [Finding(UNPARSEABLE, 0, str(error))], False
    return findings, source_review.passed(findings)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_atomic(path: Path, data: bytes) -> None:
    """Write ``path`` whole or not at all: a synced temporary file renamed over it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    _fsync(path.parent)


def _json_bytes(value: object) -> bytes:
    return (json.dumps(strict_json(value), allow_nan=False, indent=2) + "\n").encode()


def _stamp(epoch: float) -> str:
    return format_utc(epoch, timespec="seconds").replace("-", "").replace(":", "")


# --------------------------------------------------------------------------------------------------
# runs/<seq>


def run_name(seq: int) -> str:
    return f"{seq:04d}"


def _next_seq(runs: Path) -> int:
    taken = []
    for name in os.listdir(runs):
        match = _RUN_NAME.fullmatch(name) or _PARTIAL_NAME.fullmatch(name)
        if match is not None:
            taken.append(int(match.group(1) if match.re is _PARTIAL_NAME else match.group(0)))
    return max(taken, default=0) + 1


def reserve_run(runs: Path) -> tuple[int, Path]:
    """Reserve the next run number: ``mkdir runs/.<seq>.partial`` claims it atomically (a number is
    taken by a published run or a reservation). A reservation that finds its number already
    published -- it was renamed into place between the scan and the ``mkdir`` -- is dropped and
    the next number tried. Returns the number and the reserved directory."""

    runs.mkdir(parents=True, exist_ok=True)
    for _ in range(_RESERVE_ATTEMPTS):
        seq = _next_seq(runs)
        partial = runs / f".{run_name(seq)}.partial"
        try:
            partial.mkdir()
        except FileExistsError:
            continue
        if (runs / run_name(seq)).exists():
            partial.rmdir()
            continue
        return seq, partial
    raise KitError(f"could not reserve a run number in {runs}")


def publish_run(partial: Path, runs: Path, seq: int) -> Path:
    """Rename the written run into place in one step: a run is all there or not there."""

    final = runs / run_name(seq)
    _fsync(partial)
    os.rename(partial, final)
    _fsync(runs)
    return final


def resolve_run(kit: Kit, reference: str) -> Path:
    """A run named by its number (``3``, ``0003``) in the lane, or by its directory."""

    path = kit.lane / RUNS / run_name(int(reference)) if reference.isdigit() else Path(reference)
    if not (path / SUMMARY).is_file():
        raise KitError(f"no run at {path}: name a run by the number eval printed, or its directory")
    return path


def load_summary(run: Path) -> dict:
    try:
        summary = json.loads((run / SUMMARY).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise KitError(f"{run / SUMMARY} cannot be read: {error}") from error
    if not isinstance(summary, dict) or summary.get("schema") != RUN_SCHEMA:
        raise KitError(f"{run / SUMMARY} is not a t8 run summary ({RUN_SCHEMA})")
    return summary


# --------------------------------------------------------------------------------------------------
# eval


@dataclasses.dataclass(frozen=True)
class EvalRun:
    path: Path
    summary: dict
    metrics: dict[str, float | int | None]


def eval_window(fold: int | None) -> tuple[str, pd.Timestamp, pd.Timestamp]:
    if fold is None:
        start, end = stage_bounds(Stage.IS)
        return FULL_WINDOW, start, end
    start, end = fold_bounds(Stage.IS)[fold - 1]
    return f"IS fold {fold}", start, end


def cmd_eval(kit: Kit, args: argparse.Namespace, budget: PublicBudget | None, why) -> int:
    code = read_strategy(args.strategy)
    candidate = _sha256(code)
    window, start, end = eval_window(args.weeks)
    # The begin is on disk before anything of the mount is opened (R-TICKET-KIT-ONLY): its id is
    # read from the directory's name alone.
    begin = getattr(kit.ledger, "begin_source", lambda source, **kw: kit.ledger.begin(**kw))
    ticket = begin(
        code,
        candidate_sha=candidate,
        strategy_relpath=_relpath(args.strategy, kit.lane),
        window=window,
        kit_sha=kit_sha256(),
        policy_sha=policy_sha256(),
        mount_id=mount_id(kit.data),
        label=args.label,
    )
    count = kit.ledger.verify().evaluations  # begins, orphans included: not ledger records
    print(f"ledger: evaluation #{count} recorded before the data was opened")
    try:
        run = _evaluate(kit, ticket, code, candidate, window, start, end, args.label)
    except BaseException as error:
        _close_failed(kit.ledger, ticket, error)
        raise
    kit.ledger.end(ticket, status="ok", metrics=run.metrics)
    for line in scorecard(run.summary, run.path):
        print(line)
    return EXIT_OK


def _close_failed(ledger: Ledger, ticket: LedgerTicket, error: BaseException) -> None:
    """Close a begin whose evaluation failed; if even that fails, the begin stays an orphan,
    which counts the same."""

    with contextlib.suppress(LedgerError, OSError):
        ledger.end(ticket, status=f"failed: {type(error).__name__}", metrics={})


def _evaluate(
    kit: Kit,
    ticket: LedgerTicket,
    code: bytes,
    candidate: str,
    window: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    label: str | None,
) -> EvalRun:
    if not kit.ledger.check(ticket):
        raise KitError(
            "the ledger holds no open begin for this evaluation, so it does not run: every "
            "evaluation is on the ledger before any data opens"
        )
    store = _store(kit)
    full = window == FULL_WINDOW
    decisions = list(is_mondays(store)) if full else list(mondays(start, end))
    findings, review_ok = _review(code, store)
    fold, rank = POLICY.scoring.fold_cost_multiplier, POLICY.scoring.rank_cost_multiplier
    with contextlib.ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="t8-eval-")))
        (scratch / "candidate").mkdir()
        strategy = stage_source(code, scratch / "candidate")
        log = scratch / WORKER_LOG
        log.touch()
        worker = _worker(kit, stack)
        run = strategy_pass(strategy, store, decisions, worker=worker, stderr=log)
        results, summaries = _engine(run.stream, store, start, end, full=full)
        local = kit.ledger.verify().evaluations
        summary_1x, summary_2x = dict(summaries[fold]), dict(summaries[rank])
        if not full:  # one fold: the six-fold statistics would count five empty folds (M2)
            for summary_m in (summary_1x, summary_2x):
                summary_m.update(fold_sharpes=None, fold_days=None, positive_folds=None)
        summary_1x["dsr"] = metrics.deflated_sharpe(
            results[fold].daily_returns,
            trial_count=local,
            trial_sharpe_dispersion=POLICY.scoring.dsr_trial_dispersion,
        )
        summary_1x["search_sensitivity"] = metrics.search_sensitivity(
            results[fold].daily_returns, observed_trials=local
        )
        bad = [week for week in run.stream.weeks if week.status != "valid"]
        provisional = None
        if full:
            provisional = score(
                TEAM,
                candidate,
                summary_1x,
                summary_2x,
                stage=Stage.IS,
                integrity_ok=review_ok and not bad,  # what quick integrity checks
                ruined=bool(results[fold].final_state.ruined or results[rank].final_state.ruined),
            ).as_dict()
        benchmark, filled = btc_benchmark(store, start, end)
        cpu = [stats.cpu_seconds for _, stats in run.decisions]
        summary = {
            "schema": RUN_SCHEMA,
            "run": None,
            "label": label,
            "window": window,
            "start": start,
            "end": end,
            "decisions": len(run.stream.weeks),
            "candidate_sha": candidate,
            "stream_sha": run.stream.sha256(),
            "mount_id": store.id,
            "policy_sha256": policy_sha256(),
            "kit_sha256": kit_sha256(),
            "ledger": {
                "begin_sequence": ticket.sequence,
                "begin_digest": ticket.begin_digest,
                "local_evaluations": local,
            },
            "source_review": {
                "passed": review_ok,
                "findings": [finding.as_dict() for finding in findings],
            },
            "invalid_weeks": [
                {
                    "decision_time": week.decision_time.isoformat(),
                    "status": week.status,
                    "detail": week.detail[:_DETAIL_CHARS],
                }
                for week in bad
            ],
            "summary_1x": summary_1x,
            "summary_2x": summary_2x,
            "provisional_score": provisional,
            "benchmark": None if benchmark is None else BENCHMARK_LABEL,
            "benchmark_filled_days": filled,
            "worker": {
                "sandbox": worker.sandbox,
                "landlock": list(dict.fromkeys(run.landlock)),
                "cpu_seconds_per_decision": cpu,
                "wall_seconds_max": max(
                    (stats.wall_seconds for _, stats in run.decisions), default=None
                ),
                "peak_vsize_bytes_max": max(
                    (stats.peak_vsize_bytes for _, stats in run.decisions), default=None
                ),
            },
            "created_utc": format_utc(kit.now()),
            "files": {},
        }
        runs = kit.lane / RUNS
        seq, partial = reserve_run(runs)
        try:
            summary["run"] = run_name(seq)
            title = f"t8 run {run_name(seq)} - {window} - {label or candidate[:12]} (1x costs)"
            _write_run(partial, summary, run.stream, results, code, log, benchmark, title)
            path = publish_run(partial, runs, seq)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
    s1, s2 = summary["summary_1x"], summary["summary_2x"]
    ledger_metrics = {
        "run": seq,
        "sharpe_2x": s2["sharpe"],
        "worst_fold_2x": min(s2["fold_sharpes"]) if full else None,
        "max_dd_2x": s2["max_dd"],
        "cagr_2x": s2["cagr"],
        "sharpe_1x": s1["sharpe"],
        "cagr_1x": s1["cagr"],
        "max_dd_1x": s1["max_dd"],
        "positive_folds": s1["positive_folds"] if full else None,
        "dsr": s1["dsr"]["probability"],
        "weeks": s1["weeks"],
        "invalid_weeks": s1["invalid_weeks"],
        "cpu_seconds_max": max(cpu, default=None),
    }
    assert tuple(ledger_metrics) == LEDGER_METRICS
    return EvalRun(path, summary, {key: _number(value) for key, value in ledger_metrics.items()})


def _number(value: object) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | np.integer):
        return int(value)
    number = float(value)  # type: ignore[arg-type]
    return number if math.isfinite(number) else None


def _engine(
    stream: BookStream, store: CausalStore, start: pd.Timestamp, end: pd.Timestamp, *, full: bool
) -> tuple[dict[float, SimResult], dict[float, dict]]:
    """The engine at every cost multiplier: the official path (``evaluate_stream``) for the
    whole IS; the same engine, market and summary over one fold's window otherwise."""

    if full:
        return evaluate_stream(stream, store, stage=Stage.IS)
    config = EngineConfig.from_policy()
    weeks = stream.weeks
    held = sorted(
        {p.symbol for week in weeks if week.status == "valid" for p in week.book.positions}
    )
    market = load_market(
        store,
        start,
        end,
        held or [store.benchmarks["BTC"]],
        prefix_hours=config.participation_lookback_hours,
    )
    regimes = btc_regimes(store, end)
    results: dict[float, SimResult] = {}
    summaries: dict[float, dict] = {}
    for multiplier in POLICY.costs.cost_multipliers:
        m = float(multiplier)
        result = simulate(weeks, market, start=start, end=end, cost_multiplier=m, config=config)
        results[m] = result
        summaries[m] = metrics.summary(
            result, weeks, stage=Stage.IS, regimes=regimes, market=market
        )
    return results, summaries


def btc_benchmark(
    store: CausalStore, start: pd.Timestamp, end: pd.Timestamp
) -> tuple[pd.Series | None, int]:
    """BTC buy-and-hold daily returns over ``[start, end)`` (ruling R-BENCHMARK-HELPER) and how
    many midnights were forward-filled.

    Each midnight's price is the BTC 1h open at 00:00 UTC, turned into returns by
    ``tearsheet.daily_returns_from_prices``. A midnight whose 00:00 bar is missing or did not
    trade (a halt, a placeholder) is **forward-filled**: priced at the last traded close before
    it, and counted -- the scorecard says how many. The midnight at the mount's cut has no bar of
    its own by construction; it takes the close of the last traded hour before it and is not
    counted. ``(None, filled)`` when fewer than two prices exist."""

    column = list(store.symbols).index(store.benchmarks["BTC"])
    hours = store.hours
    opens = np.asarray(store.raw_array("bars/open")[:, column], dtype=np.float64)
    closes = np.asarray(store.raw_array("bars/close")[:, column], dtype=np.float64)
    traded = np.asarray(store.raw_array("traded")[:, column], dtype=np.bool_)
    last_close = pd.Series(np.where(traded, closes, np.nan)).ffill().to_numpy()
    days = pd.date_range(start, end, freq="D", unit="us")
    position = hours.get_indexer(days)
    prices = np.full(len(days), np.nan)
    filled = 0
    for index, (day, k) in enumerate(zip(days, position, strict=True)):
        if k >= 0 and traded[k]:
            prices[index] = opens[k]
        elif k > 0 and not np.isnan(last_close[k - 1]):
            prices[index] = last_close[k - 1]
            filled += 1
        elif k < 0 and day == store.end and len(last_close):
            prices[index] = last_close[-1]
    series = pd.Series(prices, index=days, name=BENCHMARK_LABEL).dropna()
    if len(series) < 2:
        return None, filled
    try:
        return tearsheet.daily_returns_from_prices(series).rename(BENCHMARK_LABEL), filled
    except ValueError:
        return None, filled


def _write_run(
    directory: Path,
    summary: dict,
    stream: BookStream,
    results: Mapping[float, SimResult],
    code: bytes,
    log: Path,
    benchmark: pd.Series | None,
    title: str,
) -> None:
    """Every file of a run into ``directory``, the summary last, with each file's sha256."""

    files: dict[str, Path] = {}

    def written(name: str, write: Callable[[Path], object]) -> None:
        path = directory / name
        write(path)
        _fsync(path)
        files[name] = path

    written("books.parquet", lambda p: stream.to_frame().to_parquet(p, index=False))
    for multiplier, result in results.items():
        daily = result.daily_returns.rename("return")
        written(
            f"daily_{multiplier:g}x.csv",
            lambda p, d=daily: d.to_csv(p, index_label="day"),
        )
    for name, field in (
        ("fills.parquet", "fills"),
        ("events.parquet", "events"),
        ("exposures.parquet", "exposures"),
    ):
        frame = pd.concat(
            [
                getattr(result, field).assign(cost_multiplier=float(multiplier))
                for multiplier, result in results.items()
            ],
            ignore_index=True,
        )
        frame = frame[["cost_multiplier", *(c for c in frame.columns if c != "cost_multiplier")]]
        written(name, lambda p, f=frame: f.to_parquet(p, index=False))
    fold = float(POLICY.scoring.fold_cost_multiplier)
    written(
        TEARSHEET,
        lambda p: tearsheet.tearsheet(
            results[fold].daily_returns, title=title, out=p, benchmark=benchmark
        ),
    )
    written(STRATEGY, lambda p: p.write_bytes(code))
    written(WORKER_LOG, lambda p: shutil.copyfile(log, p))
    summary["files"] = {name: _sha256(path.read_bytes()) for name, path in sorted(files.items())}
    written(SUMMARY, lambda p: p.write_bytes(_json_bytes(summary)))


# --------------------------------------------------------------------------------------------------
# the scorecard


def _label(text: str) -> str:
    return f"  {text:<{_LABEL_WIDTH}}"


def _sharpe(value: object) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.{POLICY.scoring.sharpe_decimals}f}"  # type: ignore[arg-type]


def _percent(value: object, *, signed: bool = False) -> str:
    if value is None:
        return "n/a"
    number = float(value) * 100  # type: ignore[arg-type]
    return f"{number:+.1f}%" if signed else f"{number:.1f}%"


def cpu_lines(values: Sequence[float]) -> list[str]:
    """Per-decision CPU p50/p95/max, and a warning once the slowest nears the policy's cap."""

    cap = POLICY.runtime.cpu_seconds_per_decision
    if not values:
        return ["CPU per decision: no decision ran"]
    data = np.asarray(values, dtype=np.float64)
    p50, p95, top = (float(np.percentile(data, q)) for q in (50, 95, 100))
    lines = [f"CPU per decision: p50 {p50:.2f} s, p95 {p95:.2f} s, max {top:.2f} s (cap {cap:g} s)"]
    if top >= CPU_WARNING_FRACTION * cap:
        lines.append(
            f"  WARNING: a decision took {top:.1f} s of CPU, {top / cap:.0%} of the {cap:g} s cap. "
            "A decision over the cap is a timeout (a cash week), and the official machine may "
            "be slower than this one."
        )
    return lines


def scorecard(summary: Mapping, path: Path) -> list[str]:
    """The scorecard of a run, from its summary."""

    s1, s2 = summary["summary_1x"], summary["summary_2x"]
    full = summary["window"] == FULL_WINDOW
    folds = len(fold_bounds(Stage.IS))
    label = summary.get("label")
    named = f', label "{label}"' if label else ""
    lines = [
        f"eval run {summary['run']}: {summary['window']}, {summary['decisions']} Mondays{named}",
        f"candidate {summary['candidate_sha'][:12]}  stream {summary['stream_sha'][:12]}  "
        f"kit {summary['kit_sha256'][:12]}  mount {summary['mount_id'][:12]}",
    ]
    review = summary["source_review"]
    if review["passed"]:
        lines.append("source review: passed")
    else:
        found = "; ".join(f"{f['kind']}@{f['line']}: {f['detail']}" for f in review["findings"])
        lines.append(f"source review: REFUSED ({found}) -- check and submit refuse this source")
    abis = summary["worker"]["landlock"]
    shown = ", ".join(f"ABI {a}" if isinstance(a, int) else str(a) for a in abis) or "no worker"
    lines.append(f"worker landlock: {shown}")
    lines.append("rank metrics (R10, 2x costs):")
    cagr_2x = _percent(s2["cagr"], signed=True)
    lines.append(f"{_label('Sharpe 2x')}{_sharpe(s2['sharpe']):>8}   CAGR 2x {cagr_2x}")
    if full:
        lines.append(f"{_label('worst fold 2x')}{_sharpe(min(s2['fold_sharpes'])):>8}")
    else:
        lines.append(f"{_label('worst fold 2x')}{'n/a':>8}   (a one-fold run)")
    lines.append(f"{_label('max DD 2x')}{_percent(s2['max_dd']):>8}")
    lines.append("1x costs:")
    cagr_1x = _percent(s1["cagr"], signed=True)
    lines.append(f"{_label('Sharpe 1x')}{_sharpe(s1['sharpe']):>8}   CAGR 1x {cagr_1x}")
    lines.append(f"{_label('max DD 1x')}{_percent(s1['max_dd']):>8}")
    if full:
        positive = s1["positive_folds"]
        need = POLICY.scoring.is_min_positive_folds
        verdict = f"tier B: fewer than {need}" if positive < need else f"tier A needs {need}"
        lines.append(f"{_label('positive folds')}{positive} of {folds} ({verdict})")
        lines.append(
            f"{_label('fold Sharpes 1x')}{' '.join(_sharpe(v) for v in s1['fold_sharpes'])}"
        )
    else:
        lines.append(
            f"{_label('positive folds')}n/a: a one-fold run has no tier and no positive-fold "
            "count (eval without --weeks for those)"
        )
    dsr = s1["dsr"]
    lines.append(
        f"{_label('DSR 1x')}{_probability(dsr['probability'])} at {dsr['trial_count']} "
        "evaluations (local count; official DSR uses the witnessed count; trial dispersion "
        f"{dsr['trial_sharpe_dispersion']})"
    )
    provisional = summary.get("provisional_score")
    if provisional is not None:
        why = f": {provisional['reason']}" if provisional["reason"] else ""
        lines.append(
            f"{_label('provisional tier')}{provisional['tier']}{why} (quick-integrity view: "
            "source review and IS weeks; the full suite runs at the official evaluation)"
        )
    stops = s1["stops"]
    lines.append(
        f"stops (1x): {stops['stopped']} of {stops['positions']} position-weeks stopped "
        f"(hit rate {_percent(stops['hit_rate'])}), gap share {_percent(stops['gap_share'])}, "
        f"mean loss at stop {_percent(stops['mean_loss_at_stop'])}, mean hours to stop "
        f"{_fixed(stops['mean_hours_to_stop'])}; P&L of the stopped quantities "
        f"{_fixed(stops['stopped_pnl'], 0)} USDT, held to the week end instead "
        f"{_fixed(stops['counterfactual_no_stop_pnl'], 0)} USDT (before costs and funding)"
    )
    lines.append(
        f"other (1x): turnover {_fixed(s1['turnover'])}x/yr, cost drag "
        f"{_percent(s1['cost_drag'])}/yr, breadth {_fixed(s1['breadth'])}, long share "
        f"{_percent(s1['long_share'])}, cash drag {_percent(stops['cash_drag'])}, delistings "
        f"{s1['delisting_events']}, no-notice {s1['no_notice_events']}"
    )
    invalid = summary["invalid_weeks"]
    if invalid:
        first = invalid[0]
        detail = first["detail"].strip().splitlines()[0] if first["detail"].strip() else ""
        lines.append(
            f"invalid weeks: {len(invalid)} of {summary['decisions']} (first "
            f"{first['decision_time'][:10]} {first['status']}: {detail}) -- submit refuses a "
            "candidate with an invalid IS week"
        )
    else:
        lines.append(f"invalid weeks: 0 of {summary['decisions']}")
    if summary.get("benchmark"):
        lines.append(
            f"benchmark: {summary['benchmark']} from the BTC 00:00 opens in the tearsheet; "
            f"{summary.get('benchmark_filled_days', 0)} midnight(s) without a traded 00:00 bar "
            "forward-filled from the last traded close"
        )
    else:
        lines.append("benchmark: none (fewer than two BTC prices in the window)")
    lines.extend(cpu_lines(summary["worker"]["cpu_seconds_per_decision"]))
    lines.append(f"run directory: {path} ({TEARSHEET}, {SUMMARY}, diagnose {summary['run']})")
    return lines


def _probability(value: object) -> str:
    return "n/a" if value is None else f"{float(value):.3f}"  # type: ignore[arg-type]


def _fixed(value: object, decimals: int = 1) -> str:
    return "n/a" if value is None else f"{float(value):.{decimals}f}"  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------------
# check, integrity


def cmd_check(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    return _integrity(kit, args.strategy, "quick")


def cmd_integrity(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    return _integrity(kit, args.strategy, "quick" if args.quick else "full")


def _integrity(kit: Kit, path: Path, mode: str) -> int:
    code = read_strategy(path)
    store = _store(kit)
    runs, decisions = integrity_cost(mode)
    candidate = _sha256(code)[:12]
    print(f"integrity {mode}: about {runs} run(s) and {decisions} decisions; candidate {candidate}")
    with contextlib.ExitStack() as stack:
        strategy = _private_copy(code, stack)
        report = run_integrity(strategy, store, mode=mode, worker=_worker(kit, stack))  # type: ignore[arg-type]
    print(report.detail)
    return EXIT_OK if report.passed else EXIT_FAILED


# --------------------------------------------------------------------------------------------------
# submit


def cmd_submit(kit: Kit, args: argparse.Namespace, budget: PublicBudget | None, why) -> int:
    refusal = _deadline_refusal(kit, budget, why)
    if refusal is not None:
        raise KitError(f"refused: {refusal}", EXIT_DEADLINE)
    run = resolve_run(kit, args.run)
    summary = load_summary(run)
    code = read_strategy(run / STRATEGY)
    candidate = _sha256(code)
    if candidate != summary.get("candidate_sha"):
        raise KitError(
            f"refused: {run / STRATEGY} is not the source the run evaluated (sha256 "
            f"{candidate[:12]}, the run's {str(summary.get('candidate_sha'))[:12]})",
            EXIT_REFUSED,
        )
    store = _store(kit)
    # the window, the candidate and the outcome are the ledger's, never summary.json's
    begin, end, number = ledger_evaluation(
        kit.ledger,
        summary,
        candidate,
        kit_sha=kit_sha256(),
        policy_sha=policy_sha256(),
        mount=store.id,
    )
    with contextlib.ExitStack() as stack:
        strategy = _private_copy(code, stack)
        worker = _worker(kit, stack)
        first = strategy_pass(strategy, store, is_mondays(store), worker=worker)
        report = run_integrity(strategy, store, mode="quick", worker=worker, is_pass=first)
    print(report.detail)
    if not report.passed:
        raise KitError(
            "refused: the candidate fails quick integrity (source review and every IS week "
            "valid); nothing was submitted",
            EXIT_REFUSED,
        )
    stream_sha = first.stream.sha256()
    if stream_sha != summary.get("stream_sha"):
        raise KitError(
            f"refused: the candidate's books now hash {stream_sha[:12]}, not the run's "
            f"{str(summary.get('stream_sha'))[:12]}: the run does not describe this candidate "
            "(a nondeterministic strategy fails integrity officially)",
            EXIT_REFUSED,
        )
    # integrity took time: the deadline is checked again, from the jail's clock only (M1)
    budget, why = read_budget(kit, kit.jail_clock)
    refusal = _deadline_refusal(kit, budget, why)
    if refusal is not None:
        raise KitError(f"refused: {refusal}", EXIT_DEADLINE)
    assert budget is not None
    ledger = kit.ledger.verify()
    claimed = end.body["metrics"]
    metrics_recorded = {name: claimed.get(name) for name in LEDGER_METRICS}
    receipt = {
        "schema": SUBMISSION_SCHEMA,
        "candidate_sha": candidate,
        "stream_sha": stream_sha,
        "run": summary["run"],
        "label": begin.body["label"],
        # The named end record's metrics (only LEDGER_METRICS): what the team's process wrote,
        # as summary.json is -- informational. The begin and end digests are for the organizer
        # to find in its WITNESS copy of the ledger; the official evaluation recomputes all.
        "metrics": metrics_recorded,
        "ledger_begin": {"sequence": begin.sequence, "digest": begin.digest},
        "ledger_end": {"sequence": end.sequence, "digest": end.digest},
        "ledger_head": ledger.head,
        "ledger_evaluations": ledger.evaluations,
        "integrity": {"mode": "quick", "passed": True, "detail": report.detail},
        "mount_id": store.id,
        "kit_sha256": kit_sha256(),
        "policy_sha256": policy_sha256(),
        "deadline_utc": budget.deadline_utc,
        "submitted_utc": format_utc(kit.now()),
    }
    body = _json_bytes(receipt)
    target = kit.lane / CANDIDATES / candidate / STRATEGY
    if not (target.is_file() and target.read_bytes() == code):
        write_atomic(target, code)
    stamp = _stamp(kit.now())
    write_atomic(kit.lane / SUBMISSIONS / f"{stamp}-{candidate[:12]}.json", body)
    write_atomic(kit.lane / OUTBOX / SUBMISSION, body)  # last: a receipt always has its candidate
    print(
        f"submitted candidate {candidate[:12]} (run {summary['run']}, ledger evaluation "
        f"#{number}, Sharpe 2x {_sharpe(metrics_recorded.get('sharpe_2x'))}): "
        f"{kit.lane / OUTBOX / SUBMISSION}. The last receipt before the deadline counts."
    )
    return EXIT_OK


def ledger_evaluation(
    ledger: Ledger,
    summary: Mapping,
    candidate: str,
    *,
    kit_sha: str,
    policy_sha: str,
    mount: str,
) -> tuple[LedgerRecord, LedgerRecord, int]:
    """The begin and ``ok`` end of the evaluation a run names, in the team's OWN ledger file, and
    that evaluation's number (its begin's place among the begins, as ``eval`` numbers them).

    Ruling R-SUBMIT-FROM-LEDGER: the begin ``summary["ledger"]`` names, by sequence and digest,
    for ``candidate`` over the whole IS, by this kit, this policy and this IS mount, closed by an
    ``ok`` end. Anything else -- a run directory assembled by hand, an evaluation that failed,
    never finished or covered one fold, one of another kit, policy or mount -- refuses the
    submission (exit 4); an unreadable ledger refuses it too, and a lock held past its timeout is
    an error (exit 1), which says nothing about the run.

    Writing a begin or an end by hand is prohibited, and known limitations are recorded by the
    organizer. Every submitted candidate is at least a counted trial;
    the organizer confirms the begin and end digests the receipt names against its WITNESS copy,
    and treats the end's metrics as the team's claim."""

    named = summary.get("ledger")
    named = named if isinstance(named, Mapping) else {}
    sequence, digest = named.get("begin_sequence"), named.get("begin_digest")
    try:
        records = ledger.read()
    except LedgerTimeout as error:
        raise KitError(
            f"the ledger stayed locked, so nothing could be checked; try again: {error}"
        ) from error
    except LedgerError as error:
        raise KitError(
            f"refused: the ledger cannot be read, so the run cannot be tied to an evaluation: "
            f"{error}",
            EXIT_REFUSED,
        ) from error
    begin = next(
        (r for r in records if r.kind == "begin" and r.sequence == sequence and r.digest == digest),
        None,
    )
    if begin is None:
        raise KitError(
            f"refused: the ledger holds no evaluation begin at record {sequence!r:.20} with the "
            "digest the run names: a submission is a run t8 eval wrote",
            EXIT_REFUSED,
        )
    number = sum(1 for r in records if r.kind == "begin" and r.sequence <= begin.sequence)
    body = begin.body

    def refuse(reason: str) -> KitError:
        return KitError(f"refused: ledger evaluation #{number} {reason}", EXIT_REFUSED)

    if body["candidate_sha"] != candidate:
        raise refuse(f"evaluated candidate {body['candidate_sha'][:12]}, not {candidate[:12]}")
    if body["window"] != FULL_WINDOW:
        raise refuse(
            f"covered {body['window']}, not the whole IS (submit a run of eval without --weeks)"
        )
    for field, expected, what in (
        ("kit_sha", kit_sha, "kit"),
        ("policy_sha", policy_sha, "policy"),
        ("mount_id", mount, "IS mount"),
    ):
        if body[field] != expected:
            raise refuse(
                f"ran under another {what} ({str(body[field])[:12]}, this one is "
                f"{expected[:12]}): evaluate it again with this kit"
            )
    end = next(
        (
            r
            for r in records
            if r.kind == "end"
            and r.body["begin_sequence"] == sequence
            and r.body["begin_digest"] == digest
        ),
        None,
    )
    if end is None or end.body["status"] != "ok":
        state = "never finished" if end is None else f"ended {end.body['status']!r}"
        raise refuse(f"{state}; a submission is a completed one")
    return begin, end, number


# --------------------------------------------------------------------------------------------------
# diagnose, compare


def _daily(run: Path, multiplier: float) -> pd.Series:
    path = run / f"daily_{multiplier:g}x.csv"
    # round-trip: the default float reader can move the last bit of what the run wrote
    frame = pd.read_csv(path, index_col="day", parse_dates=["day"], float_precision="round_trip")
    return frame["return"]


def _stream(run: Path) -> BookStream:
    return BookStream.from_frame(pd.read_parquet(run / "books.parquet"))


def cmd_diagnose(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    run = resolve_run(kit, args.run)
    summary = load_summary(run)
    multiplier = float(args.cost)
    stream = _stream(run)
    daily = _daily(run, multiplier)
    fills = pd.read_parquet(run / "fills.parquet")
    fills = fills.loc[fills["cost_multiplier"] == multiplier]
    events = pd.read_parquet(run / "events.parquet")
    events = events.loc[events["cost_multiplier"] == multiplier]
    stops = fills.loc[fills["reason"].isin(metrics.STOP_REASONS)]
    delistings = events.loc[events["kind"] == "delisting"]
    no_notice = events.loc[events["kind"] == "SETTLEMENT_WITHOUT_NOTICE"]
    weeks = stream.weeks
    edges = [week.decision_time for week in weeks] + [pd.Timestamp(summary["end"])]
    print(
        f"run {summary['run']}: {summary['window']} at {multiplier:g}x costs, one row per decision"
    )
    print(
        f"{'week':<10} {'status':<8} {'positions':>9} {'stops':>5} {'delist':>6} {'no-notice':>9} "
        f"{'long/short':>10} {'P&L':>9}"
    )
    total = 1.0
    for week, lo, hi in zip(weeks, edges[:-1], edges[1:], strict=True):
        positions = () if week.status != "valid" else week.book.positions
        longs = sum(1 for p in positions if p.weight > 0)
        inside = (daily.index >= lo) & (daily.index < hi)
        growth = float(np.prod(1.0 + daily.loc[inside].to_numpy()))
        total *= growth

        def count(frame: pd.DataFrame, lo=lo, hi=hi) -> int:
            return int(frame.loc[(frame["time"] >= lo) & (frame["time"] < hi), "symbol"].nunique())

        print(
            f"{lo.date().isoformat():<10} {week.status:<8} {len(positions):>9} {count(stops):>5} "
            f"{count(delistings):>6} {count(no_notice):>9} "
            f"{f'{longs}/{len(positions) - longs}':>10} {(growth - 1.0) * 100:>+8.2f}%"
        )
    print(
        f"{len(weeks)} decisions; compounded {(total - 1.0) * 100:+.2f}% at {multiplier:g}x; "
        f"{stops['symbol'].size} stop fills, {len(delistings)} delisting and {len(no_notice)} "
        "no-notice events"
    )
    return EXIT_OK


def _worst_fold(summary: Mapping) -> str:
    folds = summary["summary_2x"].get("fold_sharpes")
    return _sharpe(min(folds)) if summary["window"] == FULL_WINDOW and folds else "n/a"


def _positive_folds(summary: Mapping) -> str:
    count = summary["summary_1x"].get("positive_folds")
    return str(count) if summary["window"] == FULL_WINDOW and count is not None else "n/a"


def cmd_compare(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    runs = [resolve_run(kit, args.run_a), resolve_run(kit, args.run_b)]
    summaries = [load_summary(run) for run in runs]
    rows: list[tuple[str, Callable[[Mapping], str]]] = [
        ("window", lambda s: str(s["window"])),
        ("candidate", lambda s: s["candidate_sha"][:12]),
        ("Sharpe 2x", lambda s: _sharpe(s["summary_2x"]["sharpe"])),
        ("CAGR 2x", lambda s: _percent(s["summary_2x"]["cagr"], signed=True)),
        ("worst fold 2x", _worst_fold),
        ("max DD 2x", lambda s: _percent(s["summary_2x"]["max_dd"])),
        ("Sharpe 1x", lambda s: _sharpe(s["summary_1x"]["sharpe"])),
        ("CAGR 1x", lambda s: _percent(s["summary_1x"]["cagr"], signed=True)),
        ("positive folds", _positive_folds),
        ("DSR 1x (local)", lambda s: _probability(s["summary_1x"]["dsr"]["probability"])),
        ("turnover 1x", lambda s: _fixed(s["summary_1x"]["turnover"])),
        ("breadth", lambda s: _fixed(s["summary_1x"]["breadth"])),
        ("stop hit rate 1x", lambda s: _percent(s["summary_1x"]["stops"]["hit_rate"])),
        ("invalid weeks", lambda s: str(len(s["invalid_weeks"]))),
    ]
    print(f"{'':<{_LABEL_WIDTH + 2}}{'A':>14}{'B':>14}")
    print(f"{_label('run')}{summaries[0]['run']:>14}{summaries[1]['run']:>14}")
    for name, value in rows:
        print(f"{_label(name)}{value(summaries[0]):>14}{value(summaries[1]):>14}")
    cosine = holdings_cosine(_stream(runs[0]).weeks, _stream(runs[1]).weeks)
    shown = "n/a (no Monday where both hold a valid book)" if cosine is None else f"{cosine:.3f}"
    threshold = POLICY.similarity.cosine_threshold
    print(f"{_label('holdings cosine')}{shown} (near-duplicate at {threshold:.2f} or more)")
    fold = float(POLICY.scoring.fold_cost_multiplier)
    a, b = (_daily(run, fold) for run in runs)
    common = a.index.intersection(b.index)
    correlation = None
    if len(common) >= 3 and a.loc[common].std() > 0 and b.loc[common].std() > 0:
        correlation = float(np.corrcoef(a.loc[common], b.loc[common])[0, 1])
    print(f"{_label('daily corr 1x')}{_fixed(correlation, 3)} over {len(common)} common days")
    return EXIT_OK


# --------------------------------------------------------------------------------------------------
# data, ledger


def cmd_data(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    store = _store(kit)
    manifest = store.manifest
    cut = store.cut
    print(f"IS mount {store.id}")
    print(
        f"  {store.start:%Y-%m-%dT%H:%M:%SZ} to cut {cut:%Y-%m-%dT%H:%M:%SZ}: "
        f"{len(store.hours)} hours x {len(store.symbols)} symbols"
    )
    benchmarks = ", ".join(f"{role} {symbol}" for role, symbol in store.benchmarks.items())
    print(
        f"  benchmarks: {benchmarks}; OI available {manifest['oi_available_lag_minutes']} min "
        "after its hour ends"
    )
    frozen, running = str(manifest["policy_sha256"]), policy_sha256()
    if frozen == running:
        print(f"  policy {frozen[:12]}: the mount was frozen under the kit's policy")
    else:
        print(
            f"  policy: the mount was frozen under {frozen[:12]}, the kit runs {running[:12]}; "
            "tell the organizer"
        )
    print("  tables:")
    for name in sorted(manifest["files"]):
        if name.endswith(".parquet"):
            rows = pq.read_metadata(store.root / name).num_rows
            print(f"    {name.removesuffix('.parquet'):<18}{rows} rows")
    membership = store.raw_table("membership")
    print(
        f"  universe: {membership['week'].nunique()} weeks, {membership['symbol'].nunique()} "
        "distinct members"
    )
    start, end = stage_bounds(Stage.IS)
    is_weeks = stage_mondays_is()
    print(f"IS: {len(is_weeks)} Mondays, {start.date()} to {is_weeks[-1].date()}; folds:")
    for number, (lo, hi) in enumerate(fold_bounds(Stage.IS), start=1):
        print(f"  fold {number}: {lo.date()} to {hi.date()} ({len(mondays(lo, hi))} Mondays)")
    print(f"the holdout (from {end.date()}) is sealed: it is not in this mount")
    return EXIT_OK


def cmd_ledger(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    summary = kit.ledger.verify()
    print(f"ledger {kit.ledger.path}: {summary.detail}")
    print(f"{_label('evaluations')}{summary.evaluations} (every eval begin, orphans included)")
    print(f"{_label('completed')}{summary.completed}")
    print(f"{_label('orphaned')}{summary.orphaned}")
    print(f"{_label('candidates')}{summary.distinct_candidates} distinct")
    print(f"{_label('head')}{summary.head[:16]}")
    print(
        "This is the team's own file. The official trial count -- the DSR's -- is the organizer's "
        "witness copy of it, kept every minute."
    )
    if summary.broken or not summary.present:
        return EXIT_OK
    try:
        records = kit.ledger.read()
    except LedgerError:
        return EXIT_OK
    begins = {r.sequence: r for r in records if r.kind == "begin"}
    ends = {r.body["begin_sequence"]: r for r in records if r.kind == "end"}
    for sequence in sorted(begins)[-10:]:
        begin = begins[sequence]
        end = ends.get(sequence)
        state = "running or orphaned" if end is None else end.body["status"]
        sharpe = "" if end is None else end.body["metrics"].get("sharpe_2x")
        shown = f" Sharpe 2x {_sharpe(sharpe)}" if end is not None and sharpe is not None else ""
        label = begin.body["label"] or ""
        print(f"  #{sequence} {begin.body['window']} {label!r} {state}{shown}")
    return EXIT_OK


# --------------------------------------------------------------------------------------------------
# thesis, done


THESIS_ACTIONS = ("check", "register", "status")


def _strict_json(text: str) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a key appears twice")
        return dict(items)

    def constant(name: str) -> object:
        raise ValueError(f"{name} is not JSON")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def _load_thesis(path: Path) -> tuple[object, list[str]]:
    """The thesis in canonical form and its errors, on the organizer's own path (``thesis.check``,
    ruling R-ONE-THESIS-PATH): what passes here passes the registry, and the reverse."""

    try:
        thesis = _strict_json(Path(path).read_text(encoding="utf-8"))
    except OSError as error:
        raise KitError(f"cannot read {path}: {error}") from error
    except ValueError as error:
        return None, [f"{path} is not strict JSON: {error}"]
    canonical, errors = check_thesis(thesis)
    return (canonical if canonical is not None else thesis), errors


def cmd_thesis(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    if args.action == "status":
        path = kit.lane / FEEDBACK / THESIS_STATUS
        if not path.is_file():
            print(f"no thesis status yet: the organizer writes {path} after the collision review")
            return EXIT_OK
        try:
            status = _strict_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise KitError(f"{path} cannot be read: {error}") from error
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return EXIT_OK
    thesis, errors = _load_thesis(args.file)
    if errors:
        print(f"thesis {args.file}: {len(errors)} problem(s)")
        for error in errors:
            print(f"  - {error}")
        return EXIT_FAILED
    assert isinstance(thesis, dict)
    tokens = sorted(signal_tokens(thesis))
    if args.action == "check":
        print(
            f"thesis ok: {thesis['primary_family']}, {thesis['direction']}; signal tokens {tokens} "
            "(the canonical tokens the organizer compares)"
        )
        return EXIT_OK
    body = json.dumps(thesis, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    digest = _sha256(body)
    stamp = _stamp(kit.now())
    copy = kit.lane / THESIS_DIR / f"{stamp}-{digest[:12]}.json"
    write_atomic(copy, body)
    receipt = {
        "schema": THESIS_RECEIPT_SCHEMA,
        "thesis_sha256": digest,
        "registered_utc": format_utc(kit.now()),
        "signal_tokens": tokens,
        "thesis": thesis,
    }
    write_atomic(kit.lane / OUTBOX / THESIS_RECEIPT, _json_bytes(receipt))
    print(
        f"thesis registered: {copy} and {kit.lane / OUTBOX / THESIS_RECEIPT} (sha256 "
        f"{digest[:12]}); the organizer's verdict arrives as thesis status"
    )
    return EXIT_OK


def cmd_done(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    path = kit.lane / OUTBOX / DONE
    write_atomic(path, f"{format_utc(kit.now())}\n".encode())
    print(f"done: {path} written; the session may end (unused time is not banked)")
    return EXIT_OK


def cmd_handoff(kit: Kit, args: argparse.Namespace, budget, why) -> int:
    refusal = _deadline_refusal(kit, budget, why)
    if refusal:
        raise KitError(refusal, EXIT_DEADLINE)
    if len(args.message) > 12000:
        raise KitError("handoff message exceeds 12000 characters")
    write_atomic(
        kit.lane / "outbox" / "HANDOFF.json",
        _json_bytes({"role": args.role, "message": args.message}),
    )
    print(f"Control requested for {args.role}. End this turn; the team clock is shared.")
    return EXIT_OK


COMMANDS: dict[str, Callable[..., int]] = {
    "eval": cmd_eval,
    "check": cmd_check,
    "integrity": cmd_integrity,
    "diagnose": cmd_diagnose,
    "compare": cmd_compare,
    "data": cmd_data,
    "ledger": cmd_ledger,
    "budget": cmd_budget,
    "thesis": cmd_thesis,
    "submit": cmd_submit,
    "done": cmd_done,
    "handoff": cmd_handoff,
}


__all__ = [
    "BENCHMARK_LABEL",
    "COMMANDS",
    "CPU_WARNING_FRACTION",
    "EXIT_DEADLINE",
    "EXIT_ERROR",
    "EXIT_FAILED",
    "EXIT_OK",
    "EXIT_REFUSED",
    "EXIT_USAGE",
    "RUN_SCHEMA",
    "SUBMISSION_SCHEMA",
    "THESIS_ACTIONS",
    "THESIS_RECEIPT_SCHEMA",
    "Kit",
    "KitError",
    "LEDGER_METRICS",
    "btc_benchmark",
    "build_parser",
    "cpu_lines",
    "default_lane",
    "integrity_cost",
    "kit_sha256",
    "ledger_evaluation",
    "main",
    "publish_run",
    "reserve_run",
    "resolve_run",
    "scorecard",
]


if __name__ == "__main__":
    sys.exit(main())
