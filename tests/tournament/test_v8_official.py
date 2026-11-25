"""Task 20: the official evaluator, the organizer's sealed run of one candidate on one stage.

The strategy runs once, continuously from the IS start through the stage end, in the bwrap
worker; only the stage window is scored, flat at the initial equity, at every cost multiplier. IS
runs on the IS mount and needs no record; the holdout, catch-up and paper stages open only against
a freeze record that verifies. A launcher failure is the organizer's fault (``OrganizerFault``)
and leaves no scorecard. The DSR is priced against the witnessed trial count on IS and against a
single sealed look afterwards, with a policy dispersion -- never a team's own number.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import textwrap
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import broker, integrity, invariance, metrics, official
from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.broker import LauncherError
from crypto_trade.tournament.v8.context import LeakError
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.freeze_record import FreezeRecord, write_freeze_record
from crypto_trade.tournament.v8.integrity import StrategyPass, policy_limits
from crypto_trade.tournament.v8.invariance import InvarianceError
from crypto_trade.tournament.v8.official import (
    ARTIFACTS,
    OfficialResult,
    OrganizerFault,
    assert_stage_allowed,
    official_evaluate,
    pass_start,
    secret_start,
    secret_start_commit,
    twin_check,
    twin_commit,
    twin_shift_weeks,
    twin_weeks,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk.api import Book, Position
from crypto_trade.tournament.v8.simulation import evaluate_stream
from crypto_trade.tournament.v8.snapshot import SealedAccessError
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, stage_mondays, utc

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
TWIN_FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "twin"
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")
# A generation from 2020-01-06 (the warm-up a secret start reaches into) through 2026-05-11: the
# whole IS stage, the holdout and one catch-up Monday; the IS mount is cut at the holdout start.
LONG_START = "2020-01-06"
LONG_WEEKS = 331
CATCHUP_END = utc("2026-05-11")
IS_START, IS_END = stage_bounds(Stage.IS)
IS_MONDAYS = list(stage_mondays(Stage.IS))
TRIALS = 37
TEAM = "team-07"
SALT_A = b"salt-a"  # secret start S = 6
SALT_B = b"salt-b"  # S = 35
# Task 19's counter_regime.py with its boundary moved into the holdout: counted from the public IS
# start, call 231 is holdout Monday 75 (a regime the author "knows" from hindsight).
COUNTER = (
    (FIXTURES / "counter_regime.py").read_text().replace("BOUNDARY = 12\n", "BOUNDARY = 230\n")
)

CHEAP = """
    import t8sdk

    HOURS = 24 * 7


    class Cheap:
        def decide(self, ctx):
            returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
            score = t8sdk.xs_rank(returns.sum(min_count=24)).fillna(0.5) - 0.5
            return t8sdk.make_valid(score, ctx.universe, n=10, stops=0.1, weighting="equal")


    def build_strategy():
        return Cheap()
"""


def candidate(directory: Path, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "strategy.py").write_text(source, encoding="utf-8")
    return directory


def strict(path: Path) -> dict:
    def refuse(name: str) -> None:
        raise ValueError(f"{name} is not strict JSON")

    return json.loads(path.read_text(encoding="utf-8"), parse_constant=refuse)


@pytest.fixture(scope="module")
def generation_root(tmp_path_factory) -> Path:
    return make_fixture_store(
        tmp_path_factory.mktemp("official-long"), weeks=LONG_WEEKS, start=LONG_START
    )


@pytest.fixture(scope="module")
def mount_root(generation_root) -> Path:
    return make_fixture_mount(generation_root, IS_END)


@pytest.fixture(scope="module")
def key() -> bytes:
    return hashlib.sha256(b"top40-v8 official test key").digest()


def _record(
    generation_root: Path,
    path: Path,
    key: bytes,
    *,
    generation_id: str | None = None,
    salt: bytes = SALT_A,
):
    manifest = json.loads((generation_root / "manifest.json").read_text())
    digest = "ab" * 32
    record = FreezeRecord(
        edition=POLICY.edition,
        created_at="2026-10-04T12:00:00Z",
        finalists=({"team": TEAM, "candidate_sha": digest},),
        policy_sha256=manifest["policy_sha256"],
        a1_sha256=digest,
        a2_sha256=digest,
        generation_id=generation_id or generation_root.name,
        mount_id=digest,
        salt_sha256=hashlib.sha256(salt).hexdigest(),
        journal_head=digest,
    )
    write_freeze_record(record, path, key)
    return path


@pytest.fixture(scope="module")
def record(generation_root, key, tmp_path_factory) -> Path:
    return _record(generation_root, tmp_path_factory.mktemp("freeze") / "freeze.json", key)


@pytest.fixture(scope="module")
def record_b(generation_root, key, tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("freeze-b") / "freeze.json"
    return _record(generation_root, path, key, salt=SALT_B)


@pytest.fixture(scope="module")
def cheap(tmp_path_factory) -> Path:
    return candidate(tmp_path_factory.mktemp("cheap"), textwrap.dedent(CHEAP))


@pytest.fixture(scope="module")
def honest(tmp_path_factory) -> Path:
    directory = tmp_path_factory.mktemp("honest")
    shutil.copyfile(FIXTURES / "honest_rank.py", directory / "strategy.py")
    return directory


@pytest.fixture(scope="module")
def honest_is(honest, mount_root, tmp_path_factory) -> OfficialResult:
    """The official IS evaluation of the honest fixture: bwrap worker, full integrity."""

    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    return official_evaluate(
        honest,
        stage=Stage.IS,
        store_root=mount_root,
        out_dir=tmp_path_factory.mktemp("honest-is-out"),
        freeze_record=None,
        team=TEAM,
        trial_count=TRIALS,
    )


# --------------------------------------------------------------------------------------------------
# the stage gate


@pytest.mark.parametrize("stage", [Stage.WARMUP, Stage.IS])
def test_warmup_and_is_need_no_record(stage) -> None:
    assert assert_stage_allowed(stage, freeze_record=None) is None


@pytest.mark.parametrize("stage", [Stage.HOLDOUT, Stage.CATCHUP, Stage.PAPER])
def test_the_sealed_stages_need_a_freeze_record(stage, tmp_path, key) -> None:
    with pytest.raises(SealedAccessError):
        assert_stage_allowed(stage, freeze_record=None, key=key)
    with pytest.raises(SealedAccessError):
        assert_stage_allowed(stage, freeze_record=tmp_path / "absent.json", key=key)


@pytest.mark.parametrize("stage", [Stage.HOLDOUT, Stage.CATCHUP, Stage.PAPER])
def test_a_valid_record_opens_the_sealed_stages(stage, record, key) -> None:
    assert assert_stage_allowed(stage, freeze_record=record, key=key) is None


def test_an_edited_record_or_another_key_stays_closed(record, key, tmp_path) -> None:
    edited = tmp_path / "edited.json"
    edited.write_bytes(record.read_bytes().replace(b'"team-07"', b'"team-08"'))
    with pytest.raises(SealedAccessError):
        assert_stage_allowed(Stage.HOLDOUT, freeze_record=edited, key=key)
    other = hashlib.sha256(b"another key").digest()
    with pytest.raises(SealedAccessError):
        assert_stage_allowed(Stage.HOLDOUT, freeze_record=record, key=other)


def test_official_evaluate_checks_the_gate_before_anything(cheap, generation_root, tmp_path):
    with pytest.raises(SealedAccessError):
        official_evaluate(
            cheap,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
        )
    assert not (tmp_path / "out").exists()


def test_a_record_of_another_generation_stays_closed(cheap, generation_root, key, tmp_path):
    other = _record(generation_root, tmp_path / "other.json", key, generation_id="cd" * 32)
    with pytest.raises(SealedAccessError, match="generation"):
        official_evaluate(
            cheap,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=tmp_path / "out",
            freeze_record=other,
            team=TEAM,
            key=key,
            secret_start_salt=SALT_A,
        )
    assert not (tmp_path / "out").exists()


# --------------------------------------------------------------------------------------------------
# argument refusals (nothing runs)


def test_official_is_runs_on_the_is_mount_only(cheap, generation_root, tmp_path) -> None:
    with pytest.raises(ValueError, match="IS mount"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=generation_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert not (tmp_path / "out").exists()


def test_official_is_needs_the_witnessed_trial_count(cheap, mount_root, tmp_path) -> None:
    with pytest.raises(ValueError, match="trial_count"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
        )
    with pytest.raises(ValueError, match="trial_count"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="trial_count"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=12.0,  # type: ignore[arg-type]
        )
    assert not (tmp_path / "out").exists()


def test_a_sealed_look_takes_no_trial_count(cheap, generation_root, record, key, tmp_path):
    with pytest.raises(ValueError, match="trial_count"):
        official_evaluate(
            cheap,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=tmp_path / "out",
            freeze_record=record,
            team=TEAM,
            trial_count=TRIALS,
            key=key,
        )


@pytest.mark.parametrize("stage", [Stage.WARMUP, Stage.PAPER])
def test_official_evaluate_refuses_an_unscored_stage(
    stage, cheap, mount_root, record, key, tmp_path
):
    with pytest.raises(ValueError, match="stage"):
        official_evaluate(
            cheap,
            stage=stage,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=record,
            team=TEAM,
            key=key,
        )


@pytest.mark.parametrize("name", ["scorecard.json", "books.parquet"])
def test_official_evaluate_never_mixes_with_another_run(cheap, mount_root, tmp_path, name):
    out = tmp_path / "out"
    out.mkdir()
    (out / name).write_text("{}")
    with pytest.raises(FileExistsError, match="absent or empty"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert [path.name for path in out.iterdir()] == [name]  # untouched


def test_a_candidate_needs_its_strategy_file(mount_root, tmp_path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileNotFoundError, match="strategy.py"):
        official_evaluate(
            tmp_path / "empty",
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )


# --------------------------------------------------------------------------------------------------
# organizer faults (ruling R-OFFICIAL-LAUNCHER)


@needs_bwrap
def test_a_launcher_failure_is_an_organizer_fault(cheap, mount_root, tmp_path) -> None:
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault) as caught:
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            cpus=(4095,),  # no such CPU: taskset fails before the worker is up
        )
    fault = caught.value
    assert fault.stage is Stage.IS and fault.team == TEAM
    assert "taskset" in fault.stderr
    assert TEAM in str(fault) and "is" in str(fault)
    assert not out.exists()


class LeakyBars:
    """A store that answers every bar request with one row opened at t0 -- one too many."""

    def __init__(self, store: CausalStore) -> None:
        self._store = store

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def bars(self, field, t0, hours, symbols):
        frame = self._store.bars(field, t0, hours, symbols)
        extra = frame.iloc[[-1]].copy()
        extra.index = pd.DatetimeIndex([t0], name=frame.index.name).as_unit("us")
        return pd.concat([frame, extra])


@needs_bwrap
def test_a_store_leak_is_an_organizer_fault(cheap, mount_root, tmp_path, monkeypatch) -> None:
    # Ruling R-LEAK-IS-FAULT: a store answer that fails the context's re-check stops the run. The
    # leaky store answers the real worker through the real broker.
    opened = official._open_store
    monkeypatch.setattr(official, "_open_store", lambda *args: LeakyBars(opened(*args)))
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault, match="at or after") as caught:
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert caught.value.stage is Stage.IS and caught.value.team == TEAM
    assert isinstance(caught.value.__cause__, LeakError)
    assert not out.exists()


def test_a_scratch_others_can_write_is_refused(cheap, mount_root, tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(ValueError, match="scratch"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            scratch=shared,
        )
    assert not (tmp_path / "out").exists()


@needs_bwrap
def test_a_tampered_organizer_scratch_is_an_organizer_fault(cheap, mount_root, tmp_path) -> None:
    # The suite reuses a cut mount kept in the organizer's scratch; two of them there is a scratch
    # nobody should trust (invariance.InvarianceError), the organizer's fault to repair.
    mount = CausalStore.open(mount_root)
    cut = IS_MONDAYS[POLICY.invariance.cut_monday - 1]
    scratch = tmp_path / "scratch"
    home = scratch / f"{mount.id}-{cut:%Y%m%dT%H%MZ}"
    (home / "is-planted-1").mkdir(parents=True)
    (home / "is-planted-2").mkdir()
    for directory in (scratch, home):
        directory.chmod(0o700)
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault, match="invariance suite") as caught:
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            scratch=scratch,
        )
    assert isinstance(caught.value.__cause__, InvarianceError)
    assert not out.exists()


@needs_bwrap
def test_an_unconfined_worker_is_an_organizer_fault(cheap, mount_root, tmp_path, monkeypatch):
    # Ruling R-OFFICIAL-LANDLOCK: an official worker must report an integer ABI >= 4. Here no
    # kernel ABI is enough, so the first worker that comes up stops the run.
    assert official.LANDLOCK_MIN_ABI == 4
    monkeypatch.setattr(official, "LANDLOCK_MIN_ABI", 10**6)
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault, match="Landlock") as caught:
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert caught.value.stage is Stage.IS and caught.value.team == TEAM
    assert not out.exists()


@needs_bwrap
def test_every_worker_is_checked_for_landlock_the_suite_included(
    cheap, mount_root, tmp_path, monkeypatch
):
    # The official hook must reach the invariance suite's workers too: refusing the first worker
    # the suite starts stops the run.
    inside = []
    suite_run = invariance.run_strategy

    def spy(*args, **kwargs):
        inside.append(True)
        try:
            return suite_run(*args, **kwargs)
        finally:
            inside.pop()

    monkeypatch.setattr(invariance, "run_strategy", spy)
    starts = []
    check = official._landlock_check()

    def counted():
        def hook(report):
            starts.append(bool(inside))
            check(report)
            if inside:
                raise official._UnconfinedError("a suite worker is refused")

        return hook

    monkeypatch.setattr(official, "_landlock_check", counted)
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault, match="suite worker"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert starts == [False, True]  # the continuous pass's worker, then the suite's first
    assert not out.exists()


@needs_bwrap
def test_a_failure_after_the_artifacts_are_written_publishes_nothing(
    cheap, mount_root, tmp_path, monkeypatch
):
    # R-OFFICIAL-ATOMIC-RUN: every artifact is serialised, then hashing fails before the scorecard.
    written = []

    def failing(path: Path) -> str:
        written.append(sorted(entry.name for entry in path.parent.iterdir()))
        raise OSError("the disk went away")

    monkeypatch.setattr(official, "_sha256", failing)
    out = tmp_path / "runs" / "out"
    with pytest.raises(OSError, match="disk went away"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            integrity_mode="quick",
        )
    # every artifact but the scorecard was on disk, in the private directory beside out_dir
    assert written == [sorted(name for name in ARTIFACTS if name != "scorecard.json")]
    assert not out.exists()
    assert list(out.parent.iterdir()) == []  # the private directory is gone too


# --------------------------------------------------------------------------------------------------
# the official IS evaluation


@needs_bwrap
def test_official_is_reproduces_the_kit_stream(honest_is, mount_root) -> None:
    mount = CausalStore.open(mount_root)
    strategy = load_strategy(FIXTURES / "honest_rank.py")
    kit = run_in_process(
        strategy, mount, IS_MONDAYS, limits=policy_limits(), run_seed=POLICY.runtime.run_seed
    )
    assert honest_is.stream_sha == kit.sha256()
    assert honest_is.stage is Stage.IS
    # kit == official: the same stream on the same mount gives the same scorecard
    _, summaries = evaluate_stream(kit, mount, stage=Stage.IS)
    official = {
        key: value for key, value in honest_is.summary_1x.items()
        if key not in {"dsr", "search_sensitivity"}
    }
    assert official == summaries[POLICY.scoring.fold_cost_multiplier]
    assert honest_is.summary_2x == summaries[POLICY.scoring.rank_cost_multiplier]


@needs_bwrap
def test_official_is_passes_full_integrity_and_scores(honest_is, honest) -> None:
    integrity = honest_is.integrity
    assert integrity.passed, integrity.detail
    assert len(integrity.checks) == 8
    score = honest_is.score
    assert score is not None and score.team == TEAM
    positive = metrics.positive_folds(honest_is.summary_1x["fold_sharpes"])
    assert score.positive_folds == positive
    assert score.tier == ("A" if positive >= POLICY.scoring.is_min_positive_folds else "B")
    expected = hashlib.sha256((honest / "strategy.py").read_bytes()).hexdigest()
    assert honest_is.candidate_sha == score.candidate_sha == expected
    assert score.dsr == honest_is.summary_1x["dsr"]["probability"]


@needs_bwrap
def test_official_is_dsr_uses_the_witnessed_count_and_the_policy_dispersion(honest_is) -> None:
    out = Path(honest_is.artifacts["scorecard.json"]).parent
    daily = pd.read_csv(
        out / "daily_1x.csv", index_col="day", parse_dates=["day"], float_precision="round_trip"
    )["return"]
    daily.index = pd.DatetimeIndex(daily.index).as_unit("us")
    expected = metrics.deflated_sharpe(
        daily,
        trial_count=TRIALS,
        trial_sharpe_dispersion=POLICY.scoring.dsr_trial_dispersion,
    )
    assert honest_is.summary_1x["dsr"] == expected
    assert honest_is.summary_1x["dsr"]["trial_count"] == TRIALS
    assert POLICY.scoring.dsr_trial_dispersion == 0.5


@needs_bwrap
def test_official_is_writes_every_artifact_atomically(honest_is) -> None:
    out = Path(honest_is.artifacts["scorecard.json"]).parent
    assert set(honest_is.artifacts) == set(ARTIFACTS)
    assert sorted(path.name for path in out.iterdir()) == sorted(ARTIFACTS)  # no temp files
    scorecard = strict(out / "scorecard.json")
    for name, entry in scorecard["artifacts"].items():
        data = (out / entry["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"], name
    assert scorecard["stream_sha"] == honest_is.stream_sha
    assert scorecard["stage"] == "is" and scorecard["team"] == TEAM
    assert scorecard["integrity_mode"] == "full" and scorecard["freeze_record_sha256"] is None
    assert scorecard["dsr_inputs"] == {
        "trial_count": TRIALS,
        "trial_sharpe_dispersion": POLICY.scoring.dsr_trial_dispersion,
        "source": "witnessed",
    }
    landlock = scorecard["worker"]["landlock"]
    assert landlock and all(
        (isinstance(value, int) and value > 0) or str(value).startswith("unavailable: ")
        for value in landlock
    )
    assert scorecard["worker"]["sandbox"] == "bwrap"
    books = BookStream.from_frame(pd.read_parquet(out / "books.parquet"))
    assert books.sha256() == honest_is.stream_sha
    fills = pd.read_parquet(out / "fills.parquet")
    assert set(fills["cost_multiplier"]) == set(POLICY.costs.cost_multipliers)
    events = pd.read_parquet(out / "events.parquet")
    assert "cost_multiplier" in events.columns
    for m in POLICY.costs.cost_multipliers:
        daily = pd.read_csv(out / f"daily_{m:g}x.csv")
        assert (
            list(daily.columns) == ["day", "return"]
            and len(daily) == scorecard["summary_1x"]["days"]
        )


# --------------------------------------------------------------------------------------------------
# tier C, the holdout and catch-up


@needs_bwrap
def test_a_source_review_failure_is_tier_c(mount_root, tmp_path) -> None:
    dated = candidate(tmp_path / "dated", 'REGIME_START = "2022-06-14"\n' + textwrap.dedent(CHEAP))
    # A harvested candidate may carry more than its source; only strategy.py's bytes run.
    (dated / "SUBMISSION.json").write_text("{}")
    (tmp_path / "out").mkdir()  # an empty out_dir is replaced by the run's directory
    result = official_evaluate(
        dated,
        stage=Stage.IS,
        store_root=mount_root,
        out_dir=tmp_path / "out",
        freeze_record=None,
        team=TEAM,
        trial_count=np.int64(TRIALS),  # a ledger count from pandas: any integer type
        integrity_mode="quick",
    )
    assert result.summary_1x["dsr"]["trial_count"] == TRIALS
    assert type(result.summary_1x["dsr"]["trial_count"]) is int
    assert not result.integrity.passed
    assert [finding.kind for finding in result.integrity.source_findings] == ["date-literal"]
    assert result.score is not None and result.score.tier == "C"
    assert "integrity" in result.score.reason
    assert strict(Path(result.artifacts["scorecard.json"]))["score"]["tier"] == "C"


@pytest.fixture(scope="module")
def counter(tmp_path_factory) -> Path:
    return candidate(tmp_path_factory.mktemp("counter"), COUNTER)


@pytest.fixture(scope="module")
def holdouts(cheap, counter, generation_root, record, record_b, key, tmp_path_factory):
    """Official holdout runs (quick integrity) of the stateless and the call-counting strategies
    under two freeze salts, each with its own record: ``{(strategy, salt): (result, out_dir)}``."""

    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    runs = {}
    for name, directory in (("cheap", cheap), ("counter", counter)):
        for label, salt, path in (("a", SALT_A, record), ("b", SALT_B, record_b)):
            out = tmp_path_factory.mktemp(f"holdout-{name}-{label}") / "out"
            result = official_evaluate(
                directory,
                stage=Stage.HOLDOUT,
                store_root=generation_root,
                out_dir=out,
                freeze_record=path,
                team=TEAM,
                key=key,
                integrity_mode="quick",
                secret_start_salt=salt,
            )
            runs[(name, label)] = (result, out)
    return runs


def _books(out: Path) -> BookStream:
    return BookStream.from_frame(pd.read_parquet(out / "books.parquet"))


@needs_bwrap
def test_the_holdout_is_one_continuous_pass_scored_as_a_sealed_look(holdouts, record) -> None:
    result, out = holdouts[("cheap", "a")]
    books = _books(out)
    holdout = list(stage_mondays(Stage.HOLDOUT))
    # published: the stage weeks only, which do not tell where the pass began
    assert [week.decision_time for week in books.weeks] == holdout
    scorecard = strict(out / "scorecard.json")
    assert books.sha256() == scorecard["books_sha"] != result.stream_sha
    assert scorecard["stream_sha"] == result.stream_sha and scorecard["decisions"] == len(holdout)
    assert result.integrity.passed and result.integrity.invalid_weeks == ()
    dsr = result.summary_1x["dsr"]
    assert dsr["trial_count"] == metrics.SEALED_TRIALS and dsr["trial_sharpe_dispersion"] == 0.0
    assert result.summary_1x["stage"] == "holdout" and result.summary_1x["weeks"] == len(holdout)
    assert result.score is not None and result.score.dsr == dsr["probability"]
    assert scorecard["dsr_inputs"]["source"] == "sealed"
    assert scorecard["store"]["kind"] == "generation"
    assert scorecard["integrity_mode"] == "quick"
    assert scorecard["freeze_record_sha256"] == hashlib.sha256(record.read_bytes()).hexdigest()


@needs_bwrap
def test_the_scorecard_commits_to_the_secret_start_without_telling_it(holdouts) -> None:
    for label, salt in (("a", SALT_A), ("b", SALT_B)):
        _, out = holdouts[("cheap", label)]
        scorecard = strict(out / "scorecard.json")
        start = secret_start(salt)
        expected = hashlib.sha256(start.to_bytes(8, "big") + salt).hexdigest()
        assert scorecard["secret_start_commit"] == secret_start_commit(salt) == expected
        text = (out / "scorecard.json").read_text()
        assert (
            'secret_start"' not in text
            and str(pass_start(Stage.HOLDOUT, salt=salt).date()) not in text
        )


@needs_bwrap
def test_the_secret_start_displaces_a_naive_counter_and_not_an_honest_book(holdouts):
    # S defeats a naive call counter only; a counter anchored on the data's age is a disclosed
    # residual (R-HINDSIGHT-RESIDUAL, see the nan_anchor twin test); a read of decision_time is
    # the twin's (R-SEALED-TWIN).
    # The stateless strategy books the same holdout whatever the secret start ...
    cheap_a, cheap_b = (_books(holdouts[("cheap", label)][1]) for label in "ab")
    assert cheap_a.sha256() == cheap_b.sha256()
    # ... while one that counts its calls flips at a different holdout Monday under each salt.
    counter_a, counter_b = (_books(holdouts[("counter", label)][1]) for label in "ab")
    assert counter_a.sha256() != counter_b.sha256()
    differ = [
        week.decision_time
        for week, other in zip(counter_a.weeks, counter_b.weeks, strict=True)
        if BookStream((week,)).sha256() != BookStream((other,)).sha256()
    ]
    holdout = list(stage_mondays(Stage.HOLDOUT))
    flip = 230 - len(IS_MONDAYS)  # the holdout week it would flip at from the public IS start
    a, b = secret_start(SALT_A), secret_start(SALT_B)
    assert differ == holdout[flip - b : flip - a]  # flipped under b, not yet under a


@needs_bwrap
def test_the_official_is_pass_still_starts_at_the_public_is_start(honest_is) -> None:
    out = Path(honest_is.artifacts["scorecard.json"]).parent
    books = BookStream.from_frame(pd.read_parquet(out / "books.parquet"))
    assert [week.decision_time for week in books.weeks] == IS_MONDAYS
    scorecard = strict(out / "scorecard.json")
    assert scorecard["secret_start_commit"] is None
    assert scorecard["books_sha"] == scorecard["stream_sha"] == honest_is.stream_sha


def test_secret_start_is_a_salted_monday_inside_the_warm_up() -> None:
    limit = POLICY.official.secret_start_max_weeks
    assert limit == 64
    starts = [secret_start(f"salt-{i}".encode()) for i in range(2000)]
    assert min(starts) == 0 and max(starts) == limit  # every value of [0, 64] is reachable
    assert set(starts) == set(range(limit + 1))
    assert secret_start(SALT_A) != secret_start(SALT_B)
    for salt in (SALT_A, SALT_B):
        first = pass_start(Stage.HOLDOUT, salt=salt)
        assert first == IS_START - pd.Timedelta(weeks=secret_start(salt))
        assert first.weekday() == 0 and first >= utc(POLICY.windows.first_monday)
        assert pass_start(Stage.CATCHUP, salt=salt) == pass_start(Stage.PAPER, salt=salt) == first
    assert pass_start(Stage.HOLDOUT, salt=SALT_A) != pass_start(Stage.HOLDOUT, salt=SALT_B)
    assert pass_start(Stage.IS) == IS_START
    with pytest.raises(ValueError, match="no salt"):
        pass_start(Stage.IS, salt=SALT_A)
    with pytest.raises(ValueError, match="salt"):
        pass_start(Stage.HOLDOUT)
    with pytest.raises(ValueError, match="salt"):
        secret_start(b"")


def test_the_salt_is_required_on_sealed_stages_and_refused_on_is(
    cheap, generation_root, mount_root, record, key, tmp_path
):
    sealed = {
        "stage": Stage.HOLDOUT,
        "store_root": generation_root,
        "freeze_record": record,
        "team": TEAM,
        "key": key,
    }
    with pytest.raises(ValueError, match="secret_start_salt"):
        official_evaluate(cheap, out_dir=tmp_path / "out", **sealed)
    with pytest.raises(ValueError, match="commits to"):
        official_evaluate(cheap, out_dir=tmp_path / "out", secret_start_salt=SALT_B, **sealed)
    with pytest.raises(ValueError, match="no salt"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "out",
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            secret_start_salt=SALT_A,
        )
    assert not (tmp_path / "out").exists()


@needs_bwrap
def test_a_freeze_record_changed_during_the_run_publishes_nothing(
    cheap, generation_root, key, tmp_path, monkeypatch
):
    path = _record(generation_root, tmp_path / "freeze.json", key)
    gate_time = path.read_bytes()
    real = official.evaluate_stream

    def swap_then_score(*args, **kwargs):
        os.chmod(path, 0o644)
        path.write_bytes(gate_time.replace(b'"team-07"', b'"team-08"'))  # after the gate
        return real(*args, **kwargs)

    monkeypatch.setattr(official, "evaluate_stream", swap_then_score)
    out = tmp_path / "out"
    with pytest.raises(SealedAccessError, match="changed during the run"):
        official_evaluate(
            cheap,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=out,
            freeze_record=path,
            team=TEAM,
            key=key,
            integrity_mode="quick",
            secret_start_salt=SALT_A,
        )
    assert not out.exists()
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".out")) == []


@needs_bwrap
def test_catchup_is_reported_but_not_tiered(cheap, generation_root, record, key, tmp_path):
    result = official_evaluate(
        cheap,
        stage=Stage.CATCHUP,
        store_root=generation_root,
        out_dir=tmp_path / "out",
        freeze_record=record,
        team=TEAM,
        key=key,
        catchup_end=CATCHUP_END,
        integrity_mode="quick",
        secret_start_salt=SALT_A,
    )
    assert result.score is None
    assert result.summary_1x["stage"] == "catchup"
    assert result.summary_1x["dsr"]["trial_count"] == metrics.SEALED_TRIALS
    assert strict(Path(result.artifacts["scorecard.json"]))["score"] is None


# --------------------------------------------------------------------------------------------------
# follow-up: temporary directories, the rename race and the fsync after it


def _leftovers(directory: Path) -> list[str]:
    """The evaluation's temporary directories left in ``directory`` (t8-official-, t8-gate-,
    t8-integrity-, the broker's t8-worker-home-, ...); the fixture cache is not one of them."""

    return sorted(
        entry.name
        for entry in directory.iterdir()
        if entry.name.startswith("t8-") and not entry.name.startswith("t8-fixture-")
    )


@needs_bwrap
def test_a_full_run_leaves_no_temporary_directory(cheap, mount_root, tmp_path, monkeypatch):
    # The suite freezes its cut mount (0555 directories) in the private scratch; a full run, and a
    # full run that fails after its artifacts, must both remove it.
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))
    result = official_evaluate(
        cheap,
        stage=Stage.IS,
        store_root=mount_root,
        out_dir=tmp_path / "out",
        freeze_record=None,
        team=TEAM,
        trial_count=TRIALS,
    )
    assert result.integrity.passed and len(result.integrity.checks) == 8  # the suite ran
    assert _leftovers(tmpdir) == []

    def failing(path: Path) -> str:
        raise OSError("the disk went away")

    monkeypatch.setattr(official, "_sha256", failing)
    with pytest.raises(OSError, match="disk went away"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=tmp_path / "failed",
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
        )
    assert _leftovers(tmpdir) == []
    assert not (tmp_path / "failed").exists()
    assert not any(entry.name.startswith(".failed") for entry in tmp_path.iterdir())


@needs_bwrap
def test_the_loser_of_a_rename_race_gets_file_exists(cheap, mount_root, tmp_path, monkeypatch):
    out = tmp_path / "out"
    real = os.rename

    def raced(source, target):
        if Path(source).name.startswith(".out.staging-"):
            Path(target).mkdir()  # another run published first
            (Path(target) / "scorecard.json").write_text("{}")
        return real(source, target)

    monkeypatch.setattr(official.os, "rename", raced)
    with pytest.raises(FileExistsError, match="taken while this run was staged"):
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            integrity_mode="quick",
        )
    assert [entry.name for entry in out.iterdir()] == ["scorecard.json"]  # the winner's, untouched
    assert not any(entry.name.startswith(".out") for entry in tmp_path.iterdir())


@needs_bwrap
def test_a_failed_fsync_after_the_rename_is_a_warning(cheap, mount_root, tmp_path, monkeypatch):
    out = tmp_path / "runs" / "out"
    real = official._fsync

    def flaky(directory: Path) -> None:
        if Path(directory) == out.parent:
            raise OSError("fsync failed")
        real(directory)

    monkeypatch.setattr(official, "_fsync", flaky)
    result = official_evaluate(
        cheap,
        stage=Stage.IS,
        store_root=mount_root,
        out_dir=out,
        freeze_record=None,
        team=TEAM,
        trial_count=TRIALS,
        integrity_mode="quick",
    )
    assert result.durability_warning is not None and "fsync failed" in result.durability_warning
    assert sorted(entry.name for entry in out.iterdir()) == sorted(ARTIFACTS)  # published
    scorecard = strict(out / "scorecard.json")
    for name, entry in scorecard["artifacts"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == entry["sha256"]


@needs_bwrap
def test_a_flushed_run_has_no_durability_warning(honest_is) -> None:
    assert honest_is.durability_warning is None


# --------------------------------------------------------------------------------------------------
# the sealed twin (ruling R-SEALED-TWIN)


def _week(t0: pd.Timestamp, positions, status: str = "valid") -> WeekBook:
    book = Book(tuple(Position(symbol, weight, stop) for symbol, weight, stop in positions))
    return WeekBook(t0, status, book if status == "valid" else None, "")


def test_the_twin_shift_is_a_salted_number_of_weeks_past_the_is_length() -> None:
    official_policy = POLICY.official
    assert (official_policy.twin_min_weeks, official_policy.twin_span_weeks) == (157, 104)
    # Every k a salt can reach -- one per residue of the draw -- lies in [157, 260] and is never a
    # whole number of years: 208 and 260 move down to 207 and 259.
    reachable = {twin_weeks(draw) for draw in range(official_policy.twin_span_weeks)}
    assert all(157 <= k <= 260 for k in reachable)
    assert [k for k in reachable if k % 52 == 0] == []
    assert reachable == {k for k in range(157, 261) if k % 52 != 0}
    assert twin_weeks(208 - 157) == 207 and twin_weeks(260 - 157) == 259
    shifts = {twin_shift_weeks(f"salt-{i}".encode()) for i in range(3000)}
    assert shifts == reachable  # real salts reach every one of them
    digest = hashlib.sha256(b"t8-twin|" + SALT_A).digest()
    assert twin_shift_weeks(SALT_A) == twin_weeks(int.from_bytes(digest[:8], "big"))
    assert twin_shift_weeks(SALT_A) != twin_shift_weeks(SALT_B)
    k = twin_shift_weeks(SALT_A)
    assert twin_commit(SALT_A) == hashlib.sha256(k.to_bytes(8, "big") + SALT_A).hexdigest()


def test_the_twin_check_is_book_equality_within_the_policy_tolerance() -> None:
    tolerance = POLICY.invariance.book_tolerance
    shift = pd.Timedelta(weeks=200)
    t0, t1 = IS_END, IS_END + pd.Timedelta(weeks=1)
    base = [("AUSDT", 0.5, 0.1), ("BUSDT", -0.5, 0.1)]

    def check(twin_weeks):
        real = BookStream((_week(t0, base), _week(t1, base)))
        twin = BookStream(tuple(twin_weeks))
        return twin_check(real, twin, start=t0, end=t1 + pd.Timedelta(weeks=1), shift=shift)

    same = check([_week(t0 + shift, base), _week(t1 + shift, base)])
    assert same.passed and same.weeks == 2 and same.differing_weeks == 0
    near = [("AUSDT", 0.5 + tolerance / 2, 0.1), ("BUSDT", -0.5, 0.1 - tolerance / 2)]
    assert check([_week(t0 + shift, base), _week(t1 + shift, near)]).passed
    for far in (
        [("AUSDT", 0.5 + 2 * tolerance, 0.1), ("BUSDT", -0.5, 0.1)],  # a weight beyond it
        [("AUSDT", 0.5, 0.1 + 2 * tolerance), ("BUSDT", -0.5, 0.1)],  # a stop beyond it
        [("AUSDT", 0.5, 0.1), ("CUSDT", -0.5, 0.1)],  # another symbol
    ):
        result = check([_week(t0 + shift, base), _week(t1 + shift, far)])
        assert not result.passed and result.differing_weeks == 1
        assert result.first_difference == t1 and str(t1.date()) in result.detail
    cash = check([_week(t0 + shift, base), _week(t1 + shift, (), status="invalid")])
    assert not cash.passed and "invalid in the twin" in cash.detail
    with pytest.raises(ValueError, match="same stage weeks"):
        check([_week(t0 + shift, base)])


@pytest.fixture(scope="module")
def twins(generation_root, record, key, tmp_path_factory):
    """Official holdout runs (quick integrity, SALT_A) of the twin fixtures: ``{name: (result,
    out_dir)}``."""

    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    runs = {}
    for name in ("gated_date", "date_mirror", "never", "nan_anchor"):
        directory = candidate(
            tmp_path_factory.mktemp(f"twin-{name}"), (TWIN_FIXTURES / f"{name}.py").read_text()
        )
        out = tmp_path_factory.mktemp(f"twin-{name}-out") / "out"
        result = official_evaluate(
            directory,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=out,
            freeze_record=record,
            team=TEAM,
            key=key,
            integrity_mode="quick",
            secret_start_salt=SALT_A,
        )
        runs[name] = (result, out)
    return runs


@needs_bwrap
@pytest.mark.parametrize("name", ["gated_date", "date_mirror"])
def test_the_twin_fails_a_strategy_that_reads_the_calendar(twins, name) -> None:
    # gated_date reads decision_time only past 156 calls -- in no IS check -- and date_mirror's
    # 3-year period hides it from the +1092 d full-IS shift: both pass integrity, and the twin
    # catches both. A strategy-linked failure of the stage: tier C.
    result, out = twins[name]
    assert result.integrity.passed  # every IS check passes
    twin = result.twin
    assert twin is not None and not twin.passed and twin.differing_weeks > 0
    assert twin.first_difference is not None and str(twin.first_difference.date()) in twin.detail
    assert result.score is not None and result.score.tier == "C"
    assert "integrity" in result.score.reason
    text = (out / "scorecard.json").read_text()
    scorecard = strict(out / "scorecard.json")
    assert scorecard["twin"] == {
        "passed": False,
        "weeks": len(stage_mondays(Stage.HOLDOUT)),
        "differing_weeks": twin.differing_weeks,
        "commit": twin_commit(SALT_A),
    }
    # the detail (which names the first differing week) and k are for the release only: the
    # scorecard's twin section is exactly the verdict, the counts and the commit (above)
    assert twin.detail not in text


@needs_bwrap
def test_the_twin_passes_honest_strategies_and_the_data_anchored_residual(twins, holdouts):
    for name in ("never", "nan_anchor"):
        result, out = twins[name]
        assert result.twin is not None and result.twin.passed, result.twin
        assert strict(out / "scorecard.json")["twin"]["passed"] is True
        assert result.score is not None and result.score.tier != "C"
    # nan_anchor really does flip in the holdout (the residual exists), and the twin cannot see it
    assert _books(twins["nan_anchor"][1]).sha256() != _books(twins["never"][1]).sha256()
    # an honest stateless book and a stateful (call-counting) one pass under both salts
    for key_ in (("cheap", "a"), ("cheap", "b"), ("counter", "a"), ("counter", "b")):
        result, out = holdouts[key_]
        assert result.twin is not None and result.twin.passed, (key_, result.twin)
        assert strict(out / "scorecard.json")["twin"]["passed"] is True


def test_a_coverage_fault_never_tells_the_secret_start(
    cheap, generation_root, record, key, tmp_path, monkeypatch
):
    # N4: the run's length is S + the stage weeks; a fault names the stage weeks only.
    monkeypatch.setattr(
        official, "strategy_pass", lambda *args, **kwargs: StrategyPass(BookStream(()), (), (7,))
    )
    holdout = len(stage_mondays(Stage.HOLDOUT))
    with pytest.raises(OrganizerFault, match=f"{holdout} stage Mondays") as caught:
        official_evaluate(
            cheap,
            stage=Stage.HOLDOUT,
            store_root=generation_root,
            out_dir=tmp_path / "out",
            freeze_record=record,
            team=TEAM,
            key=key,
            integrity_mode="quick",
            secret_start_salt=SALT_A,
        )
    whole = secret_start(SALT_A) + len(IS_MONDAYS) + holdout
    assert str(whole) not in str(caught.value)
    assert not (tmp_path / "out").exists()


# --------------------------------------------------------------------------------------------------
# /proc CPU is required on every official pass (R-OFFICIAL-PROC-CPU)


@needs_bwrap
def test_an_unreadable_proc_is_an_organizer_fault(cheap, mount_root, tmp_path, monkeypatch):
    # Where /proc cannot be read the kit falls back to the worker's own CPU; an official run
    # refuses to: the broker raises LauncherError before the worker is greeted.
    monkeypatch.setattr(broker, "_proc_readable", lambda pid: False)
    monkeypatch.setattr(broker, "_process_table", lambda: {})
    out = tmp_path / "out"
    with pytest.raises(OrganizerFault, match="require_proc_cpu") as caught:
        official_evaluate(
            cheap,
            stage=Stage.IS,
            store_root=mount_root,
            out_dir=out,
            freeze_record=None,
            team=TEAM,
            trial_count=TRIALS,
            integrity_mode="quick",
        )
    assert isinstance(caught.value.__cause__, LauncherError)
    assert not out.exists()


@needs_bwrap
def test_every_official_pass_requires_proc_cpu(
    cheap, generation_root, record, key, tmp_path, monkeypatch
):
    # The sealed pass, its twin and integrity's own IS pass all go through integrity's
    # run_strategy; each must ask the broker for /proc CPU.
    asked = []
    real = integrity.run_strategy

    def spy(*args, **kwargs):
        asked.append(kwargs.get("require_proc_cpu", False))
        return real(*args, **kwargs)

    monkeypatch.setattr(integrity, "run_strategy", spy)
    official_evaluate(
        cheap,
        stage=Stage.HOLDOUT,
        store_root=generation_root,
        out_dir=tmp_path / "out",
        freeze_record=record,
        team=TEAM,
        key=key,
        integrity_mode="quick",
        secret_start_salt=SALT_A,
    )
    assert asked == [True, True, True]  # the pass, the twin, integrity's IS pass
