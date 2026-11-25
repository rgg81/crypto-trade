"""The official evaluator: the organizer's sealed run of one candidate on one stage (spec §6, §9,
§10; plan Task 20).

Organizer-only: the team kit never ships this module (ruling R-KIT-INTEGRITY). It joins the shared
pieces -- ``integrity`` and ``simulation`` -- under the organizer's rules:

1. **The stage gate.** It runs first, before anything is read: the warm-up and IS are always open;
   the holdout, catch-up and paper stages need a freeze record that verifies
   (``SealedAccessError`` otherwise). The record's bytes are read once, at the gate: that copy is
   what is verified, what ``snapshot.build_sealed_partition`` checks against the generation, and
   what the scorecard cites by sha256; the file must still hold those bytes when the run is
   promoted. IS runs on the IS mount cut at the holdout start (ruling R-MOUNT-TERMINATIONS: kit ==
   official).
2. **One continuous pass.** The candidate's ``strategy.py`` is read once; its bytes are hashed
   (``candidate_sha``), staged alone in an organizer-owned temporary directory (the broker runs
   nothing else, R-STRATEGY-FROM-SOURCE) and run once through the stage end, in the bwrap worker
   (``taskset`` on ``cpus``, the organizer's choice: POLICY names none), with a verbatim copy of
   the SDK as ``t9sdk``. IS starts at the public IS start (kit == official). A sealed stage starts
   ``S`` Mondays earlier (ruling R-OFFICIAL-SECRET-START), ``S`` in
   ``[0, POLICY.official.secret_start_max_weeks]`` drawn from the freeze salt (``secret_start``).
   ``S`` defeats a naive call counter only -- one that counts calls from the pass's first Monday,
   in its own state or in ``previous_book``. A counter anchored on the data's age (the BTC
   benchmark's NaN prefix, the first membership week) recovers the calendar wherever the pass
   began: a disclosed residual (R-HINDSIGHT-RESIDUAL). Any use of ``decision_time`` in a sealed
   pass is caught by the twin (item 3). The salt is the one the freeze record commits to
   (``salt_sha256``). The weeks before the stage only build the strategy's state; only the stage
   weeks are scored, flat, and published (``books.parquet``), and until release the scorecard
   holds ``secret_start_commit`` = sha256(S as 8 bytes big-endian || salt), never ``S``. Every
   worker -- the pass's, integrity's and the invariance suite's -- must report Landlock ABI
   ``LANDLOCK_MIN_ABI`` or later (filesystem and TCP rules; ruling R-OFFICIAL-LANDLOCK), checked
   before any strategy byte runs.
3. **Integrity** (``integrity.run_integrity``, ``full`` by default) on the same bytes, store and
   worker. On IS the pass's weeks are its first pass; a sealed pass started earlier, so integrity
   runs its own pass over exactly the IS Mondays. **The sealed twin** (ruling R-SEALED-TWIN): a
   holdout or catch-up evaluation also runs the same pass -- same ``S``, same worker and ``on_up``
   checks -- on the generation shifted by ``k`` weeks (``twin_shift_weeks``, from the salt, in
   ``[157, 260]`` and never a multiple of 52). A strategy that never reads the calendar books the
   same stage weeks on both; one that reads ``decision_time`` -- gated on the run's length,
   bounded, mirrored -- does not.
   The stage books are compared week by week, the twin's dates moved back by ``k``
   (R-BOOK-EQUALITY: the same status and symbols, every weight and stop within
   ``POLICY.invariance.book_tolerance``);
   any difference is a strategy-linked integrity failure of the stage (tier C). The scorecard
   records the verdict and counts and ``twin_commit`` = sha256(k || salt); the first differing
   week (``OfficialResult.twin.detail``) and ``k`` are for the release, never the scorecard.
   The invariance suite keeps its cut mount in an organizer-owned ``scratch``, never a directory
   a team can write; the twin needs none.
4. **Scoring.** The engine over the stage window only, flat at the initial equity, at every cost
   multiplier (``simulation.evaluate_stream``, which refuses a stream whose decisions in the
   window are not exactly the stage's Mondays). The 1x summary gets its deflated Sharpe as
   ``"dsr"`` (ruling R-DSR-INPUTS): on IS against the witnessed trial count (every ledger begin,
   orphans included) and ``POLICY.scoring.dsr_trial_dispersion``; on the holdout and catch-up as a
   single sealed look (``metrics.SEALED_TRIALS``, dispersion 0). IS and the holdout are then
   tiered by ``scoring.score`` (ruin read at the fold and rank multipliers); catch-up has no folds
   and no tier.
5. **One atomic run** (ruling R-OFFICIAL-ATOMIC-RUN). The scorecard is built, and proven strict
   JSON (R-JOURNAL-NAN), before any file is written. The artifacts -- ``books.parquet`` (the whole
   continuous stream), ``daily_<m>x.csv`` per cost multiplier, ``fills.parquet`` and
   ``events.parquet`` (every multiplier, a ``cost_multiplier`` column first) and, last,
   ``scorecard.json`` with the sha256 of every other artifact -- are written into a private
   directory beside ``out_dir``, which is then renamed into place in one step. ``out_dir`` must
   be absent or empty (a run that finds it taken, even by a concurrent run that renamed first,
   gets ``FileExistsError``). On any failure before the rename the private directory is deleted
   and ``out_dir`` is left as it was: a run publishes all of its artifacts or none. The rename
   publishes; the fsync of the parent directory after it only makes the rename durable, so its
   failure is returned as ``OfficialResult.durability_warning`` rather than raised (a raise would
   claim nothing was published, and a retry would find ``out_dir`` taken). Every temporary
   directory is removed, the suite's read-only cut mount included.

**Organizer faults** (ruling R-OFFICIAL-LAUNCHER). A worker that fails before any strategy code
ran (``broker.LauncherError`` -- among them a worker whose CPU cannot be read from ``/proc``:
every official pass, twin and integrity pass runs with ``require_proc_cpu=True``, never on the
kit's fallback to the worker's own CPU), one that comes up without the required Landlock, a
store answer that fails the context's causality re-check (``context.LeakError``,
R-LEAK-IS-FAULT), a broker pass that does not cover its Mondays, and a suite cut mount that does
not verify (``invariance.InvarianceError``) raise ``OrganizerFault`` naming the stage, the team
and the worker's stderr. Nothing is scored or written: the round runner journals it, repairs
and re-runs. No ledger ticket is taken (ruling R-TICKET-KIT-ONLY): an organizer run is not a
team trial.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import math
import numbers
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

import pandas as pd

from crypto_trade.tournament.v9 import metrics, sdk
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.broker import STRATEGY_FILE, LauncherError, WorkerSpec
from crypto_trade.tournament.v9.context import LeakError
from crypto_trade.tournament.v9.engine import SimResult, WeekBook
from crypto_trade.tournament.v9.freeze_record import FreezeRecordError, verify_freeze_record
from crypto_trade.tournament.v9.integrity import (
    MODES,
    IntegrityReport,
    run_integrity,
    stage_source,
    strategy_pass,
)
from crypto_trade.tournament.v9.invariance import InvarianceError
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.scoring import Score, score
from crypto_trade.tournament.v9.simulation import evaluate_stream, strict_json
from crypto_trade.tournament.v9.snapshot import SealedAccessError, build_sealed_partition
from crypto_trade.tournament.v9.store import CausalStore, StoreTransform
from crypto_trade.tournament.v9.windows import Stage, mondays, stage_bounds

SCORECARD_SCHEMA = "top40-v9-scorecard-v1"
SCORECARD = "scorecard.json"
DAILY = tuple(f"daily_{m:g}x.csv" for m in POLICY.costs.cost_multipliers)
ARTIFACTS = (
    "books.parquet",
    *DAILY,
    "fills.parquet",
    "events.parquet",
    "exposures.parquet",
    SCORECARD,
)
"""Every file an official run writes, the scorecard last."""

OPEN_STAGES = (Stage.WARMUP, Stage.IS)
EVALUATED = (Stage.IS, Stage.HOLDOUT, Stage.CATCHUP)
TIERED = (Stage.IS, Stage.HOLDOUT)
LANDLOCK_MIN_ABI = 4
"""Ruling R-OFFICIAL-LANDLOCK: the first Landlock ABI with TCP rules besides filesystem ones. A
kernel fact the worker's confinement depends on, not a tournament number."""

_RECORD_COPY = "freeze-record.json"
SECRET_START_DOMAIN = b"t9-secret-start|"
TWIN_DOMAIN = b"t9-twin|"
_WEEKS_PER_YEAR = 52  # a calendar fact, not a policy number: k is never a whole number of years


class OrganizerFault(Exception):  # noqa: N818 -- the name ruling R-OFFICIAL-LAUNCHER gives it
    """The organizer's run failed for a reason that is not the strategy's: the worker could not
    start (``LauncherError``) or came up unconfined, the store leaked, the broker dropped a
    Monday, or the suite's cut mount did not verify. Nothing was scored and nothing was written;
    journal it, repair and re-run."""

    def __init__(self, reason: str, *, stage: Stage, team: str, stderr: str = "") -> None:
        self.reason = reason
        self.stage = Stage(stage)
        self.team = team
        self.stderr = stderr
        said = stderr.strip() or "(nothing)"
        super().__init__(
            f"organizer fault in the {self.stage.value} evaluation of {team}: {reason}. The "
            f"worker's stderr:\n{said}"
        )


@dataclasses.dataclass(frozen=True)
class OfficialResult:
    """One official evaluation. ``score`` is ``None`` for catch-up, which has no folds or tiers;
    ``artifacts`` maps each file name of ``ARTIFACTS`` to its path; ``twin`` is the sealed twin's
    verdict (``None`` on IS), its ``detail`` for the release only. ``durability_warning`` is
    ``None``, or why the published directory's rename could not be flushed to disk: the run is
    published and complete, but a crash before the filesystem commits it could undo the rename."""

    stage: Stage
    candidate_sha: str
    stream_sha: str
    summary_1x: dict
    summary_2x: dict
    score: Score | None
    integrity: IntegrityReport
    artifacts: dict[str, str]
    durability_warning: str | None = None
    twin: TwinCheck | None = None


@dataclasses.dataclass(frozen=True)
class TwinCheck:
    """The sealed twin's verdict (ruling R-SEALED-TWIN): ``weeks`` stage weeks compared, how many
    differ, and ``detail``, which names the first differing week and what differs. ``detail`` and
    ``first_difference`` are for the release only: the scorecard records ``passed``, ``weeks`` and
    ``differing_weeks``."""

    passed: bool
    weeks: int
    differing_weeks: int
    first_difference: pd.Timestamp | None
    detail: str

    def public(self) -> dict[str, object]:
        """What the scorecard records before the release."""

        return {"passed": self.passed, "weeks": self.weeks, "differing_weeks": self.differing_weeks}


class _UnconfinedError(Exception):
    """A worker came up without the Landlock ABI an official run requires."""


@dataclasses.dataclass(frozen=True)
class _Record:
    """A freeze record as verified at the gate: the file, a private copy of the bytes that
    verified, and their sha256."""

    source: Path
    copy: Path
    sha256: str
    salt_sha256: str


def assert_stage_allowed(
    stage: Stage, *, freeze_record: Path | None, key: bytes | None = None
) -> None:
    """Return if ``stage`` may be evaluated: the warm-up and IS always; the holdout, catch-up and
    paper only with a freeze record that verifies under ``key`` (default: the organizer's key
    file). ``SealedAccessError`` otherwise, whatever is wrong with the record."""

    with tempfile.TemporaryDirectory(prefix="t9-gate-") as directory:
        _gate(Stage(stage), freeze_record, key, Path(directory))


def secret_start(salt: bytes) -> int:
    """``S``, the number of Mondays a sealed pass starts before the IS start (ruling
    R-OFFICIAL-SECRET-START): the first 8 bytes of sha256(``"t9-secret-start|" + salt``),
    big-endian, modulo ``POLICY.official.secret_start_max_weeks + 1``."""

    digest = hashlib.sha256(SECRET_START_DOMAIN + _salt(salt)).digest()
    return int.from_bytes(digest[:8], "big") % (POLICY.official.secret_start_max_weeks + 1)


def secret_start_commit(salt: bytes) -> str:
    """What a scorecard records until release: sha256(``S`` as 8 bytes big-endian ``|| salt``)."""

    salt = _salt(salt)
    return hashlib.sha256(secret_start(salt).to_bytes(8, "big") + salt).hexdigest()


def twin_shift_weeks(salt: bytes) -> int:
    """``k``, the twin's calendar shift in weeks (ruling R-SEALED-TWIN):
    ``POLICY.official.twin_min_weeks`` plus the first 8 bytes of sha256(``"t9-twin|" + salt``),
    big-endian, modulo ``POLICY.official.twin_span_weeks`` -- one week less when that is a whole
    number of years (``twin_weeks``)."""

    digest = hashlib.sha256(TWIN_DOMAIN + _salt(salt)).digest()
    return twin_weeks(int.from_bytes(digest[:8], "big"))


def twin_weeks(draw: int) -> int:
    """The twin shift of a salt's draw: ``twin_min_weeks + draw % twin_span_weeks``, minus one week
    when that is a multiple of 52 (208 and 260 become 207 and 259, inside the range): shifted by a
    whole number of years, a yearly-periodic date rule would book the same weeks in the twin."""

    official = POLICY.official
    k = official.twin_min_weeks + draw % official.twin_span_weeks
    return k - 1 if k % _WEEKS_PER_YEAR == 0 else k


def twin_commit(salt: bytes) -> str:
    """What a scorecard records until release: sha256(``k`` as 8 bytes big-endian ``|| salt``)."""

    salt = _salt(salt)
    return hashlib.sha256(twin_shift_weeks(salt).to_bytes(8, "big") + salt).hexdigest()


def twin_check(
    real: BookStream,
    twin: BookStream,
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    shift: pd.Timedelta,
    tolerance: float | None = None,
) -> TwinCheck:
    """Compare the stage weeks ``[start, end)`` of ``real`` with those of ``twin``, whose dates are
    ``shift`` later (R-BOOK-EQUALITY, ``tolerance`` defaulting to
    ``POLICY.invariance.book_tolerance``). Both must hold every stage week once."""

    tolerance = POLICY.invariance.book_tolerance if tolerance is None else float(tolerance)
    ours = [week for week in real.weeks if start <= week.decision_time < end]
    theirs = [week for week in twin.weeks if start <= week.decision_time - shift < end]
    if [w.decision_time for w in ours] != [w.decision_time - shift for w in theirs] or not ours:
        raise ValueError("the real and twin passes do not hold the same stage weeks")
    differing = [
        (week.decision_time, found)
        for week, other in zip(ours, theirs, strict=True)
        if (found := _week_difference(week, other, tolerance)) is not None
    ]
    if not differing:
        detail = f"identical books in all {len(ours)} stage weeks"
        return TwinCheck(True, len(ours), 0, None, detail)
    first, found = differing[0]
    detail = (
        f"{len(differing)} of {len(ours)} stage weeks differ from the shifted twin; first "
        f"{first.date()}: {found}: the books depend on the calendar"
    )
    return TwinCheck(False, len(ours), len(differing), first, detail)


def pass_start(stage: Stage, *, salt: bytes | None = None) -> pd.Timestamp:
    """The first Monday of ``stage``'s strategy pass: the public IS start for IS (no salt); ``S``
    Mondays before it, ``S = secret_start(salt)``, for the holdout, catch-up and paper replays."""

    stage = Stage(stage)
    is_start = stage_bounds(Stage.IS)[0]
    if stage is Stage.IS:
        if salt is not None:
            raise ValueError("the IS pass starts at the public IS start: it takes no salt")
        return is_start
    if stage is Stage.WARMUP:
        raise ValueError("the warm-up has no strategy pass of its own")
    if salt is None:
        raise ValueError(
            f"a {stage.value} pass starts at a secret Monday: it needs the freeze salt"
        )
    return is_start - pd.Timedelta(weeks=secret_start(salt))


def official_evaluate(
    candidate_dir: Path,
    *,
    stage: Stage,
    store_root: Path,
    out_dir: Path,
    freeze_record: Path | None,
    team: str,
    catchup_end: pd.Timestamp | None = None,
    trial_count: int | None = None,
    cpus: tuple[int, ...] | None = None,
    key: bytes | None = None,
    integrity_mode: Literal["quick", "full"] = "full",
    scratch: Path | None = None,
    secret_start_salt: bytes | None = None,
) -> OfficialResult:
    """Evaluate the candidate in ``candidate_dir`` (its ``strategy.py``) on ``stage``; publish the
    artifacts as ``out_dir``, which must be absent or empty.

    ``store_root`` is the IS mount for IS and the full generation for the sealed stages.
    ``trial_count`` is required on IS and refused afterwards: the witnessed count of the team's
    ledger begins, orphans included (any integer type; a bool is refused). ``cpus`` pins the
    worker (``None``: unpinned). ``key`` is the freeze-record key (default: the organizer's key
    file). ``scratch`` is an organizer-owned directory (this user's, writable by nobody else)
    where the invariance suite keeps its cut mount from one team to the next; by default a
    private temporary directory. ``secret_start_salt`` is the freeze salt, required by the sealed
    stages and refused on IS: its sha256 must be the freeze record's ``salt_sha256``.
    """

    stage = Stage(stage)
    # TemporaryDirectory, not mkdtemp + rmtree: the suite freezes its cut mount in here with 0555
    # directories, and only its cleanup makes them writable before it removes them.
    with tempfile.TemporaryDirectory(prefix="t9-official-") as directory:
        private = Path(directory)
        record = _gate(stage, freeze_record, key, private)
        return _evaluate(
            Path(candidate_dir),
            stage=stage,
            store_root=Path(store_root),
            out=Path(out_dir),
            record=record,
            team=team,
            catchup_end=catchup_end,
            trial_count=trial_count,
            cpus=cpus,
            key=key,
            integrity_mode=integrity_mode,
            scratch=None if scratch is None else Path(scratch),
            salt=secret_start_salt,
            private=private,
        )


def official_worker(sdk_parent: Path, cpus: tuple[int, ...] | None) -> WorkerSpec:
    """The organizer's worker: bwrap around this interpreter's venv, with a verbatim copy of the
    SDK as ``sdk_parent/t9sdk`` (``sdk_parent`` must not hold one yet)."""

    Path(sdk_parent).mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        Path(sdk.__file__).resolve().parent,
        Path(sdk_parent) / "t9sdk",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    venv = Path(sys.prefix)
    return WorkerSpec(
        python=venv / "bin" / "python",
        sdk_parent=Path(sdk_parent),
        sandbox="bwrap",
        cpus=cpus,
        venv=venv,
    )


# --------------------------------------------------------------------------------------------------
# the run


def _evaluate(
    candidate_dir: Path,
    *,
    stage: Stage,
    store_root: Path,
    out: Path,
    record: _Record | None,
    team: str,
    catchup_end: pd.Timestamp | None,
    trial_count: int | None,
    cpus: tuple[int, ...] | None,
    key: bytes | None,
    integrity_mode: str,
    scratch: Path | None,
    salt: bytes | None,
    private: Path,
) -> OfficialResult:
    if stage not in EVALUATED:
        names = ", ".join(s.value for s in EVALUATED)
        raise ValueError(f"the {stage.value} stage has no official evaluation; evaluated: {names}")
    if not (isinstance(team, str) and team):
        raise ValueError(f"team must be a non-empty string, got {team!r}")
    if integrity_mode not in MODES:
        raise ValueError(f"integrity_mode must be one of {MODES}, got {integrity_mode!r}")
    trials, dispersion, dsr_source = _dsr_inputs(stage, trial_count)
    stage_start, stage_end = stage_bounds(stage, catchup_end=catchup_end)
    commit = _check_salt(stage, salt, record)
    first_monday = pass_start(stage, salt=salt)
    submitted = candidate_dir / STRATEGY_FILE
    if not submitted.is_file():
        raise FileNotFoundError(f"the candidate {candidate_dir} holds no {STRATEGY_FILE}")
    code = submitted.read_bytes()  # read once: these bytes are hashed, reviewed and run
    candidate_sha = hashlib.sha256(code).hexdigest()
    if scratch is not None:
        _check_private(scratch)
    _check_out(out)
    store = _open_store(stage, store_root, record, key)
    if first_monday < store.start:
        raise ValueError(
            f"the {stage.value} pass starts at a Monday before the store's start {store.start}: "
            "the generation must hold the whole warm-up"
        )
    _, is_end = stage_bounds(Stage.IS)
    decisions = list(mondays(first_monday, stage_end))

    def fault(reason: str, stderr: str = "") -> OrganizerFault:
        return OrganizerFault(reason, stage=stage, team=team, stderr=stderr)

    check_up = _landlock_check()
    worker = official_worker(private / "sdk", cpus)
    strategy = stage_source(code, _directory(private / "candidate"))
    kept = _directory(private / "scratch") if scratch is None else scratch
    stage_weeks = len(mondays(stage_start, stage_end))
    try:
        run = strategy_pass(
            strategy, store, decisions, worker=worker, on_up=check_up, require_proc_cpu=True
        )
        if [week.decision_time for week in run.stream.weeks] != decisions:
            # never len(decisions): S + the stage weeks would tell S before the release
            raise fault(f"the broker's pass does not cover the {stage_weeks} stage Mondays")
        twin = None
        if salt is not None:  # a sealed stage (R-SEALED-TWIN)
            shift = pd.Timedelta(weeks=twin_shift_weeks(salt))
            moved = [monday + shift for monday in decisions]
            twinned = strategy_pass(
                strategy,
                store.with_transform(StoreTransform(shift=shift)),
                moved,
                worker=worker,
                on_up=check_up,
                require_proc_cpu=True,
            )
            if [week.decision_time for week in twinned.stream.weeks] != moved:
                raise fault(f"the twin pass does not cover the {stage_weeks} stage Mondays")
            twin = twin_check(
                run.stream, twinned.stream, start=stage_start, end=stage_end, shift=shift
            )
        integrity = run_integrity(
            strategy,
            store,
            mode=integrity_mode,  # type: ignore[arg-type]
            worker=worker,
            # IS: the pass is the IS pass. A sealed pass began before the IS start, so its IS
            # weeks are not an IS pass: integrity runs its own.
            is_pass=run.before(is_end) if stage is Stage.IS else None,
            on_up=check_up,
            scratch=kept,
            require_proc_cpu=True,
        )
    except LauncherError as error:
        raise fault(
            f"the worker failed before any strategy code ran: {error.reason}", error.stderr
        ) from error
    except LeakError as error:
        raise fault(f"the store served a row the context refused: {error}") from error
    except InvarianceError as error:
        raise fault(
            f"the invariance suite could not run as the organizer set it: {error}"
        ) from error
    except _UnconfinedError as error:
        raise fault(str(error)) from error

    results, summaries = evaluate_stream(run.stream, store, stage=stage, catchup_end=catchup_end)
    # Published: the stage weeks only, which do not tell where the pass began (``S`` stays secret).
    books = BookStream(tuple(w for w in run.stream.weeks if stage_start <= w.decision_time))
    fold, rank = POLICY.scoring.fold_cost_multiplier, POLICY.scoring.rank_cost_multiplier
    summary_1x, summary_2x = dict(summaries[fold]), dict(summaries[rank])
    summary_1x["dsr"] = metrics.deflated_sharpe(
        results[fold].daily_returns, trial_count=trials, trial_sharpe_dispersion=dispersion
    )
    summary_1x["search_sensitivity"] = metrics.search_sensitivity(
        results[fold].daily_returns,
        observed_trials=trials,
        field_size=POLICY.scoring.finalists if stage is Stage.HOLDOUT else len(POLICY.teams),
    )
    tier = None
    if stage in TIERED:
        tier = score(
            team,
            candidate_sha,
            summary_1x,
            summary_2x,
            stage=stage,
            integrity_ok=integrity.passed and (twin is None or twin.passed),
            ruined=bool(results[fold].final_state.ruined or results[rank].final_state.ruined),
        )

    scorecard = {
        "schema": SCORECARD_SCHEMA,
        "edition": POLICY.edition,
        "policy_sha256": policy_sha256(),
        "team": team,
        "stage": stage.value,
        "window": {"start": stage_start, "end": stage_end},
        "catchup_end": catchup_end,
        "candidate_sha": candidate_sha,
        "stream_sha": run.stream.sha256(),
        "books_sha": books.sha256(),
        "decisions": len(books.weeks),
        "secret_start_commit": commit,
        "twin": None if twin is None else {**twin.public(), "commit": twin_commit(salt)},
        "store": {"id": store.id, "kind": store.kind, "cut": store.cut},
        "freeze_record_sha256": None if record is None else record.sha256,
        "dsr_inputs": {
            "trial_count": trials,
            "trial_sharpe_dispersion": dispersion,
            "source": dsr_source,
        },
        "summary_1x": summary_1x,
        "summary_2x": summary_2x,
        "score": None if tier is None else tier.as_dict(),
        "integrity_mode": integrity_mode,
        "integrity": integrity.as_dict(),
        "worker": {
            "sandbox": worker.sandbox,
            "cpus": None if cpus is None else list(cpus),
            "landlock": list(dict.fromkeys(run.landlock)),
            # stage weeks only: the warm-up weeks' cost would tell S before the release
            "cpu_seconds_max_stage_weeks": max(
                (
                    stats.cpu_seconds
                    for t0, stats in run.decisions
                    if t0 >= stage_start and not math.isnan(stats.cpu_seconds)
                ),
                default=math.nan,
            ),
        },
        "artifacts": {},
    }
    _scorecard_body(scorecard)  # proven strict JSON before a single file is written

    paths, warning = _publish(out, books, results, scorecard, record)
    return OfficialResult(
        stage=stage,
        candidate_sha=candidate_sha,
        stream_sha=run.stream.sha256(),
        summary_1x=summary_1x,
        summary_2x=summary_2x,
        score=tier,
        integrity=integrity,
        artifacts={name: str(path) for name, path in paths.items()},
        durability_warning=warning,
        twin=twin,
    )


def _publish(
    out: Path,
    stream: BookStream,
    results: Mapping[float, SimResult],
    scorecard: dict,
    record: _Record | None,
) -> tuple[dict[str, Path], str | None]:
    """Write every artifact into a private directory beside ``out``, the scorecard last, re-check
    the freeze record, and rename the directory into place in one step; return the published
    paths and the durability warning (``None`` when the rename was flushed to disk).

    On any failure before the rename the private directory is deleted and ``out`` is left as it
    was; an ``out`` taken by then -- by a concurrent run that renamed first, say -- is a
    ``FileExistsError``. After the rename the run is published: a failing fsync of the parent
    directory is returned as the warning, never raised."""

    _check_out(out)  # again, just before staging: a run that lost the race stops here, cheaply
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=out.parent))
    try:
        written = _write_artifacts(staging, stream, results)
        scorecard["artifacts"] = {
            name: {"path": name, "sha256": _sha256(path)} for name, path in written.items()
        }
        _write(staging / SCORECARD, lambda path: path.write_bytes(_scorecard_body(scorecard)))
        if record is not None:
            _recheck(record)
        _fsync(staging)
        staging.chmod(0o755)
        _check_out(out)
        try:
            os.rename(staging, out)  # atomic; replaces an empty directory
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR, errno.EISDIR):
                raise FileExistsError(
                    error.errno,
                    f"{out} was taken while this run was staged (another run published first): "
                    "nothing of this run is published",
                    str(out),
                ) from error
            raise
    except BaseException:
        _remove_tree(staging)
        raise
    paths = {name: out / name for name in ARTIFACTS}
    try:
        _fsync(out.parent)
    except OSError as error:
        return paths, (
            f"{out} is published and complete, but the rename could not be flushed to disk "
            f"({type(error).__name__}: {error}); a crash before the filesystem commits it could "
            "undo it"
        )
    return paths, None


# --------------------------------------------------------------------------------------------------
# helpers


def _gate(
    stage: Stage, freeze_record: Path | None, key: bytes | None, directory: Path
) -> _Record | None:
    """The stage gate: ``None`` for an open stage; for a sealed one, the record verified from a
    private copy of its bytes, read once. ``SealedAccessError`` for anything wrong with it."""

    if stage in OPEN_STAGES:
        return None
    if freeze_record is None:
        raise SealedAccessError(
            f"the {stage.value} stage is sealed: it opens only against a verified freeze record"
        )
    copy = Path(directory) / _RECORD_COPY
    try:
        source = Path(freeze_record)
        data = source.read_bytes()
        copy.write_bytes(data)
        verified = verify_freeze_record(copy, key)
    except (FreezeRecordError, OSError, TypeError, ValueError) as error:
        raise SealedAccessError(
            f"the {stage.value} stage stays sealed: no valid freeze record at {freeze_record} "
            f"({type(error).__name__}: {error})"
        ) from error
    return _Record(source, copy, hashlib.sha256(data).hexdigest(), verified.salt_sha256)


def _week_difference(real: WeekBook, twin: WeekBook, tolerance: float) -> str | None:
    """What differs between a stage week and its twin under R-BOOK-EQUALITY, or None."""

    if real.status != twin.status:
        return f"{real.status} in the pass, {twin.status} in the twin"
    ours, theirs = _positions(real), _positions(twin)
    if ours.keys() != theirs.keys():
        return (
            f"symbols differ ({len(ours.keys() - theirs.keys())} only in the pass, "
            f"{len(theirs.keys() - ours.keys())} only in the twin)"
        )
    weight = max((abs(ours[s][0] - theirs[s][0]) for s in ours), default=0.0)
    stop = max((abs(ours[s][1] - theirs[s][1]) for s in ours), default=0.0)
    if not (weight <= tolerance and stop <= tolerance):
        return f"max |dw| {weight:.3g}, max |dstop| {stop:.3g} (tolerance {tolerance:g})"
    return None


def _positions(week: WeekBook) -> dict[str, tuple[float, float]]:
    positions = () if week.book is None else week.book.positions
    return {p.symbol: (float(p.weight), float(p.stop)) for p in positions}


def _salt(salt: object) -> bytes:
    if not isinstance(salt, bytes) or not salt:
        raise ValueError(f"the freeze salt is a non-empty bytes value, got {type(salt).__name__}")
    return salt


def _check_salt(stage: Stage, salt: bytes | None, record: _Record | None) -> str | None:
    """The scorecard's ``secret_start_commit``: ``None`` on IS, which takes no salt; for a sealed
    stage the salt must be the one the verified freeze record commits to."""

    if stage is Stage.IS:
        if salt is not None:
            raise ValueError("the official IS pass starts at the public IS start: it takes no salt")
        return None
    if salt is None:
        raise ValueError(
            f"the {stage.value} pass starts at a secret Monday: secret_start_salt (the freeze "
            "salt) is required"
        )
    assert record is not None  # the gate returned a record for every sealed stage
    if hashlib.sha256(_salt(salt)).hexdigest() != record.salt_sha256:
        raise ValueError("secret_start_salt is not the salt the freeze record commits to")
    return secret_start_commit(salt)


def _recheck(record: _Record) -> None:
    """The freeze record must still hold the bytes verified at the gate."""

    try:
        now = hashlib.sha256(record.source.read_bytes()).hexdigest()
    except OSError as error:
        raise SealedAccessError(f"the freeze record {record.source} went away: {error}") from error
    if now != record.sha256:
        raise SealedAccessError(
            f"the freeze record {record.source} changed during the run (sha256 {record.sha256} "
            f"at the gate, {now} now): nothing is published"
        )


def _dsr_inputs(stage: Stage, trial_count: object) -> tuple[int, float, str]:
    """``(trial count, dispersion, source)`` of the stage's DSR (ruling R-DSR-INPUTS)."""

    if stage is Stage.IS:
        integral = isinstance(trial_count, numbers.Integral) and not isinstance(trial_count, bool)
        if not integral or int(trial_count) < 0:  # type: ignore[call-overload]
            raise ValueError(
                "the IS evaluation needs trial_count, the witnessed count of the team's ledger "
                f"begins (orphans included), got {trial_count!r}"
            )
        count = int(trial_count)  # type: ignore[call-overload]
        return count, float(POLICY.scoring.dsr_trial_dispersion), "witnessed"
    if trial_count is not None:
        raise ValueError(
            f"the {stage.value} stage is a sealed look: its DSR uses metrics.SEALED_TRIALS, so it "
            f"takes no trial_count (got {trial_count!r})"
        )
    return metrics.SEALED_TRIALS, 0.0, "sealed"


def _open_store(stage: Stage, root: Path, record: _Record | None, key: bytes | None) -> CausalStore:
    if stage is Stage.IS:
        store = CausalStore.open(root)
        _, is_end = stage_bounds(Stage.IS)
        if store.kind != "mount" or store.cut != is_end:
            raise ValueError(
                f"the official IS evaluation runs on the IS mount cut at {is_end} (ruling "
                f"R-MOUNT-TERMINATIONS); {root} is a {store.kind} with cut {store.cut}"
            )
        return store
    assert record is not None  # the gate returned a record for every sealed stage
    return CausalStore.open(build_sealed_partition(root, record.copy, key=key))


def _check_out(out: Path) -> None:
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise FileExistsError(
            f"{out} must be absent or empty: an official run publishes all of its artifacts at "
            "once and never mixes with or overwrites another's"
        )


def _directory(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def _check_private(path: Path) -> None:
    """Refuse a scratch directory that is not this user's alone: a mount the suite reuses must not
    be one a team could have planted or edited."""

    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"scratch {path} is not a directory")
    if info.st_uid != os.getuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError(
            f"scratch {path} must be the organizer's own directory, writable by nobody else"
        )


def _landlock_check() -> Callable[[Mapping[str, object]], None]:
    """An ``on_up`` hook that stops the run when a worker is not confined (ruling
    R-OFFICIAL-LANDLOCK); the broker calls it before any strategy byte runs."""

    def check(report: Mapping[str, object]) -> None:
        abi = report.get("landlock")
        if isinstance(abi, bool) or not isinstance(abi, int) or abi < LANDLOCK_MIN_ABI:
            raise _UnconfinedError(
                f"the worker came up with Landlock {abi!r}; an official run needs ABI "
                f"{LANDLOCK_MIN_ABI} or later (filesystem and TCP rules)"
            )

    return check


def _scorecard_body(scorecard: Mapping[str, object]) -> bytes:
    text = json.dumps(strict_json(scorecard), allow_nan=False, sort_keys=True, indent=2)
    return (text + "\n").encode()


def _write_artifacts(
    directory: Path, stream: BookStream, results: Mapping[float, SimResult]
) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    books = stream.to_frame()
    paths["books.parquet"] = _write(
        directory / "books.parquet", lambda path: books.to_parquet(path, index=False)
    )
    for name, (multiplier, result) in zip(DAILY, results.items(), strict=True):
        if f"daily_{multiplier:g}x.csv" != name:
            raise RuntimeError(f"the run at {multiplier}x is not the one {name} names")
        daily = result.daily_returns.rename("return")
        paths[name] = _write(
            directory / name, lambda path, d=daily: d.to_csv(path, index_label="day")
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
        paths[name] = _write(
            directory / name, lambda path, f=frame: f.to_parquet(path, index=False)
        )
    return paths


def _write(path: Path, write: Callable[[Path], object]) -> Path:
    """Write ``path`` through ``write`` and flush it to disk."""

    write(path)
    with open(path, "rb") as handle:
        os.fsync(handle.fileno())
    return path


def _remove_tree(path: Path) -> None:
    """Remove ``path`` whatever it holds: a directory left read-only (a frozen mount, 0555) is
    made writable and the removal retried."""

    def writable_retry(function: Callable[..., object], name: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        for target in (os.path.dirname(name), name):
            try:
                os.chmod(target, stat.S_IRWXU)
            except OSError:
                pass
        function(name)

    if path.exists() or path.is_symlink():
        shutil.rmtree(path, onexc=writable_retry)


def _fsync(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "ARTIFACTS",
    "LANDLOCK_MIN_ABI",
    "SCORECARD",
    "SCORECARD_SCHEMA",
    "OfficialResult",
    "OrganizerFault",
    "assert_stage_allowed",
    "official_evaluate",
    "official_worker",
    "pass_start",
    "secret_start",
    "secret_start_commit",
    "TwinCheck",
    "twin_check",
    "twin_commit",
    "twin_shift_weeks",
    "twin_weeks",
]
