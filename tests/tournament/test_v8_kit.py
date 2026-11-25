"""Task 22: the team kit CLI, ``t8`` (``python -m crypto_trade.tournament.v8.kit``).

Every command prints the budget line first. ``eval`` takes its ledger begin before it opens any
data (R-TICKET-KIT-ONLY), runs the team's ``strategy.py`` from a private copy holding only that
file (R-STRATEGY-FROM-SOURCE), scores it with the engine at every cost multiplier and writes
``runs/<seq>/`` atomically. ``submit`` refuses after the deadline or with a budget it cannot read
(exit 5, R-SUBMIT-BUDGET) and refuses a candidate that fails quick integrity
(R-SUBMIT-QUICK-INTEGRITY).

The tests drive ``kit.main`` in-process with the test-only ``--data``, ``--clock`` and ``--lane``
flags and a ledger handed in through the Python API: the command line never moves the ledger off
``ledger.JAIL_LEDGER``. ``test_v8_kit_closure`` runs the materialised kit in a subprocess.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import textwrap
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import kit
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.clock import PublicBudget, format_utc
from crypto_trade.tournament.v8.integrity import IntegrityReport
from crypto_trade.tournament.v8.ledger import Ledger
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.simulation import evaluate_stream
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, stage_bounds, stage_mondays

ROOT = Path(__file__).resolve().parents[2]
IS_START, IS_END = stage_bounds(Stage.IS)
IS_MONDAYS = list(stage_mondays(Stage.IS))
FOLDS = fold_bounds(Stage.IS)
LONG_START = "2020-01-06"
LONG_WEEKS = 331
BUDGET_LEFT = 4 * 3600 + 12 * 60 + 30
CHEAP = """
    import t8sdk

    HOURS = 24 * 7


    class Cheap:
        def __init__(self):
            self.decisions = 0

        def decide(self, ctx):
            self.decisions += 1
            returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
            score = t8sdk.xs_rank(returns.sum(min_count=24)).fillna(0.5) - 0.5
            {extra}
            return t8sdk.make_valid(score, ctx.universe, n=10, stops=0.1, weighting="equal")


    def build_strategy():
        return Cheap()
"""
RUN_FILES = {
    "summary.json",
    "daily_1x.csv",
    "daily_2x.csv",
    "fills.parquet",
    "events.parquet",
    "books.parquet",
    "tearsheet.html",
    "strategy.py",
    "worker.log",
    "exposures.parquet",
}
VALID_THESIS = {
    "primary_family": "F01",
    "secondary_families": [],
    "direction": "long-short",
    "mechanism": "Winners keep winning for a few weeks.",
    "signals": [{"inputs": ["close"], "horizon": "7d", "transform": "xs_rank"}],
    "data_used": ["bars"],
    "selection_rule": "top and bottom 10 by rank",
    "stop_logic": "10% stops",
    "regime_expectations": {"bull": "up", "bear": "up", "chop": "flat", "stress": "down"},
    "falsifier": "negative 1x Sharpe in four folds",
}


# --------------------------------------------------------------------------------------------------
# helpers


def write_strategy(directory: Path, extra: str = "pass", name: str = "strategy.py") -> Path:
    """The cheap honest strategy (7-day momentum ranks, equal weight, 10% stops) with ``extra``
    spliced into ``decide`` before it returns; ``self.decisions`` counts the pass's decisions."""

    directory.mkdir(parents=True, exist_ok=True)
    block = ("\n" + " " * 8).join(textwrap.dedent(extra).strip("\n").splitlines())
    path = directory / name
    path.write_text(textwrap.dedent(CHEAP).replace("{extra}", block), encoding="utf-8")
    return path


def write_budget(
    clock: Path,
    *,
    remaining: float = BUDGET_LEFT,
    now: float | None = None,
    written: float | None = None,
    running: bool = True,
) -> Path:
    """A ``budget.json`` as the runner publishes it: written at ``written`` (default ``now``),
    ``remaining`` seconds left, the deadline ``now + remaining`` while a segment runs."""

    now = time.time() if now is None else now
    budget = PublicBudget(
        remaining_seconds=float(remaining),
        deadline_utc=format_utc(now + remaining) if running else None,
        warnings=tuple(
            (minutes, remaining <= minutes * 60) for minutes in POLICY.budget.warning_minutes
        ),
        round_id="research-1",
        written_utc=format_utc(now if written is None else written),
        revision=3,
    )
    clock.mkdir(parents=True, exist_ok=True)
    path = clock / "budget.json"
    path.write_text(json.dumps(budget.to_dict()), encoding="utf-8")
    return path


@dataclasses.dataclass(frozen=True)
class Lane:
    root: Path
    data: Path
    clock: Path

    @property
    def ledger(self) -> Ledger:
        return Ledger(self.root / "ledger.jsonl")

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def outbox(self) -> Path:
        return self.root / "outbox"


def make_lane(base: Path, data: Path, *, budget: bool = True) -> Lane:
    lane = Lane(base / "lane", data, base / "clock")
    lane.root.mkdir(parents=True, exist_ok=True)
    lane.clock.mkdir(parents=True, exist_ok=True)
    if budget:
        write_budget(lane.clock)
    return lane


def run_kit(
    lane: Lane,
    *args: str,
    ledger: Ledger | None = None,
    now: Callable[[], float] | None = None,
    jail_clock: bool = False,
) -> tuple[int, str]:
    """``kit.main`` with the test-only path flags; returns the exit code and stdout. ``submit``
    reads only the jail's ``/clock`` (M1); unless ``jail_clock``, the test-only Python hook points
    it at the lane's clock directory instead."""

    out = io.StringIO()
    argv = ["--data", str(lane.data), "--clock", str(lane.clock), "--lane", str(lane.root), *args]
    hook = None if jail_clock else lane.clock
    with contextlib.redirect_stdout(out):
        code = kit.main(
            argv, ledger=lane.ledger if ledger is None else ledger, now=now, submit_clock=hook
        )
    return code, out.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def summary_of(run: Path) -> dict:
    return json.loads((run / "summary.json").read_text(encoding="utf-8"))


def copy_lane_with_runs(source: Lane, base: Path, runs: Sequence[str] = ("0001",)) -> Lane:
    """A fresh lane holding copies of ``runs`` and of the ledger that evaluated them."""

    lane = make_lane(base, source.data)
    for run in runs:
        shutil.copytree(source.runs / run, lane.runs / run)
    shutil.copyfile(source.root / "ledger.jsonl", lane.root / "ledger.jsonl")
    return lane


def end_record(lane: Lane, run: str = "0001"):
    """The ledger's end record of the evaluation that wrote ``runs/<run>``."""

    sequence = summary_of(lane.runs / run)["ledger"]["begin_sequence"]
    (end,) = [
        r for r in lane.ledger.read() if r.kind == "end" and r.body["begin_sequence"] == sequence
    ]
    return end


# --------------------------------------------------------------------------------------------------
# fixtures


@pytest.fixture(scope="module")
def mount(tmp_path_factory) -> Path:
    generation = make_fixture_store(
        tmp_path_factory.mktemp("kit-long"), weeks=LONG_WEEKS, start=LONG_START
    )
    return make_fixture_mount(generation, IS_END)


@pytest.fixture(scope="module")
def evaluated(tmp_path_factory, mount) -> tuple[Lane, int, str, Path]:
    """One full-IS ``eval`` of the cheap strategy. It sits in ``strategy/`` beside other files --
    notes, a helper module, a bytecode cache -- which the broker would refuse to run beside it: the
    kit runs a private copy holding only ``strategy.py``."""

    lane = make_lane(tmp_path_factory.mktemp("evaluated"), mount)
    strategy = write_strategy(lane.root / "strategy")
    (lane.root / "strategy" / "notes.md").write_text("ideas\n", encoding="utf-8")
    (lane.root / "strategy" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (lane.root / "strategy" / "__pycache__").mkdir()
    code, out = run_kit(lane, "eval", str(strategy), "--label", "cheap momentum")
    return lane, code, out, strategy


@pytest.fixture(scope="module")
def invalid_run(tmp_path_factory, mount) -> tuple[Lane, int, str]:
    """A full-IS ``eval`` of a candidate whose 6th IS book is empty (an invalid week)."""

    lane = make_lane(tmp_path_factory.mktemp("invalid"), mount)
    strategy = write_strategy(
        lane.root / "strategy", "if self.decisions == 6:\n    return t8sdk.Book(())"
    )
    code, out = run_kit(lane, "eval", str(strategy))
    return lane, code, out


@pytest.fixture(scope="module")
def refused_run(tmp_path_factory, mount) -> tuple[Lane, int, str]:
    """A full-IS ``eval`` of a candidate the source review refuses (a date literal)."""

    lane = make_lane(tmp_path_factory.mktemp("refused"), mount)
    strategy = write_strategy(lane.root / "strategy", 'when = "2021-04-05"')
    code, out = run_kit(lane, "eval", str(strategy))
    return lane, code, out


# --------------------------------------------------------------------------------------------------
# the budget line


COMMANDS: dict[str, list[str]] = {
    "eval": ["eval", "missing.py"],
    "check": ["check", "missing.py"],
    "integrity": ["integrity", "missing.py"],
    "diagnose": ["diagnose", "9999"],
    "compare": ["compare", "9998", "9999"],
    "data": ["data"],
    "ledger": ["ledger"],
    "budget": ["budget"],
    "thesis-check": ["thesis", "check", "missing.json"],
    "thesis-register": ["thesis", "register", "missing.json"],
    "thesis-status": ["thesis", "status"],
    "submit": ["submit", "9999"],
    "done": ["done"],
    "handoff": ["handoff", "engineer", "synthetic task"],
}


def test_the_budget_line_test_covers_every_command() -> None:
    covered = {args[0] for args in COMMANDS.values()}
    assert covered == set(kit.COMMANDS)
    assert {args[1] for args in COMMANDS.values() if args[0] == "thesis"} == set(kit.THESIS_ACTIONS)


@pytest.mark.parametrize("name", list(COMMANDS))
def test_every_command_prints_the_budget_line_first(name, mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    _, out = run_kit(lane, *COMMANDS[name])
    first = out.splitlines()[0]
    assert re.fullmatch(
        r"\[budget\] 4h12m left \(deadline \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\)", first
    )


@pytest.mark.parametrize("name", list(COMMANDS))
def test_an_unreadable_budget_is_reported_first(name, mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount, budget=False)
    _, out = run_kit(lane, *COMMANDS[name])
    assert out.splitlines()[0].startswith("[budget] unavailable (no budget has been published")


@pytest.mark.parametrize(
    ("args", "code"), [(["eval"], 2), (["nonsense"], 2), ([], 2), (["--help"], 0), (["thesis"], 2)]
)
def test_usage_errors_and_help_print_the_budget_line_first(args, code, mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    got, out = run_kit(lane, *args)
    assert got == code
    assert out.splitlines()[0].startswith("[budget] 4h12m left (deadline ")
    (lane.clock / "budget.json").unlink()
    got, out = run_kit(lane, *args)
    assert got == code
    assert out.splitlines()[0].startswith("[budget] unavailable (no budget has been published")
    assert "\n" not in out.splitlines()[0]


def test_other_commands_carry_on_without_a_budget(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount, budget=False)
    code, out = run_kit(lane, "data")
    assert code == 0 and "IS mount" in out
    write_budget(lane.clock, written=time.time() - 600)  # stale: the runner stopped publishing
    code, out = run_kit(lane, "data")
    assert code == 0
    assert out.splitlines()[0].startswith("[budget] unavailable (budget.json")
    assert "stale" in out.splitlines()[0]


def test_the_budget_command_and_its_warnings(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    start = time.time()
    write_budget(lane.clock, remaining=14 * 60 + 5.5, now=start)
    code, out = run_kit(lane, "budget", now=lambda: start)
    assert code == 0
    assert out.splitlines()[0].startswith("[budget] 14m05s left (deadline ")
    assert "WARNING: 15 minutes or less left" in out.splitlines()[0]
    assert "round research-1" in out
    write_budget(lane.clock, remaining=0.0)
    _, out = run_kit(lane, "budget")
    assert out.splitlines()[0].startswith("[budget] time is up")


# --------------------------------------------------------------------------------------------------
# eval


def test_eval_writes_a_run_and_prints_the_scorecard(evaluated, mount) -> None:
    lane, code, out, strategy = evaluated
    assert code == 0, out
    assert out.splitlines()[0].startswith("[budget] 4h12m left")
    run = lane.runs / "0001"
    assert {path.name for path in run.iterdir()} == RUN_FILES
    assert sorted(path.name for path in lane.runs.iterdir()) == ["0001"]  # no partial left
    summary = summary_of(run)
    code_bytes = strategy.read_bytes()
    assert summary["schema"] == kit.RUN_SCHEMA
    assert summary["run"] == "0001" and summary["label"] == "cheap momentum"
    assert summary["window"] == "IS" and summary["decisions"] == len(IS_MONDAYS)
    assert summary["candidate_sha"] == sha256(code_bytes)
    assert (run / "strategy.py").read_bytes() == code_bytes
    assert summary["mount_id"] == mount.name.removeprefix("is-")
    for name in RUN_FILES - {"summary.json"}:
        assert summary["files"][name] == sha256((run / name).read_bytes()), name

    # the books are the stream the summary names, and the engine's scores are the official path's
    stream = BookStream.from_frame(pd.read_parquet(run / "books.parquet"))
    assert stream.sha256() == summary["stream_sha"]
    assert [week.decision_time for week in stream.weeks] == IS_MONDAYS
    _, official = evaluate_stream(stream, CausalStore.open(mount), stage=Stage.IS)
    assert summary["summary_2x"]["sharpe"] == official[2.0]["sharpe"]
    assert summary["summary_1x"]["fold_sharpes"] == official[1.0]["fold_sharpes"]
    daily = pd.read_csv(run / "daily_1x.csv", index_col="day", parse_dates=["day"])
    assert len(daily) == summary["summary_1x"]["days"]
    for name in ("fills.parquet", "events.parquet"):
        frame = pd.read_parquet(run / name)
        assert frame.columns[0] == "cost_multiplier"
        assert set(frame["cost_multiplier"]) <= {1.0, 2.0}

    # DSR at the local ledger count, with the policy's dispersion
    dsr = summary["summary_1x"]["dsr"]
    assert dsr["trial_count"] == 1
    assert dsr["trial_sharpe_dispersion"] == POLICY.scoring.dsr_trial_dispersion

    # the scorecard
    s2, s1 = summary["summary_2x"], summary["summary_1x"]
    decimals = POLICY.scoring.sharpe_decimals
    sharpe_text = f"{s2['sharpe']:.{decimals}f}"
    assert re.search(rf"Sharpe 2x\s+{re.escape(sharpe_text)}\s", out)
    assert re.search(r"Sharpe 2x\s+\S+\s+CAGR 2x\s+\S+%", out)  # CAGR beside the Sharpe
    worst_text = f"{min(s2['fold_sharpes']):.{decimals}f}"
    assert re.search(rf"worst fold 2x\s+{re.escape(worst_text)}\s", out)
    assert re.search(rf"max DD 2x\s+{s2['max_dd'] * 100:.1f}%", out)
    assert re.search(r"Sharpe 1x\s+\S+\s+CAGR 1x\s+\S+%", out)
    positive = sum(1 for value in s1["fold_sharpes"] if value > 0)
    assert f"positive folds     {positive} of {len(FOLDS)}" in out
    assert "local count; official DSR uses the witnessed count" in out
    assert f"trial dispersion {POLICY.scoring.dsr_trial_dispersion}" in out
    assert re.search(r"worker landlock: (ABI \d+|unavailable)", out)
    assert re.search(r"CPU per decision: p50 \S+ s, p95 \S+ s, max \S+ s \(cap 120 s\)", out)
    assert "stops (1x):" in out and "hit rate" in out
    assert "provisional tier" in out
    assert f"kit {kit.kit_sha256()[:12]}" in out
    assert str(run) in out

    # the benchmark in the tearsheet
    assert "BTCUSDT buy-and-hold" in (run / "tearsheet.html").read_text(encoding="utf-8")
    assert summary["benchmark"] == "BTCUSDT buy-and-hold"
    assert summary["benchmark_filled_days"] == 0  # the fixture's BTC trades every midnight
    assert "benchmark: BTCUSDT buy-and-hold" in out and "forward-filled" in out
    assert "evaluation #1 recorded before the data was opened" in out


def test_eval_closes_its_ledger_begin_with_the_headline_metrics(evaluated) -> None:
    lane, _, _, strategy = evaluated
    records = lane.ledger.read()
    assert [record.kind for record in records] == ["begin", "end"]
    begin, end = records
    summary = summary_of(lane.runs / "0001")
    assert begin.body["candidate_sha"] == summary["candidate_sha"]
    assert begin.body["window"] == "IS" and begin.body["label"] == "cheap momentum"
    assert begin.body["strategy_relpath"] == "strategy/strategy.py"
    assert begin.body["kit_sha"] == kit.kit_sha256()
    assert end.body["status"] == "ok"
    metrics = end.body["metrics"]
    assert metrics["run"] == 1
    assert metrics["sharpe_2x"] == summary["summary_2x"]["sharpe"]
    assert metrics["max_dd_2x"] == summary["summary_2x"]["max_dd"]
    assert metrics["sharpe_1x"] == summary["summary_1x"]["sharpe"]
    summary_ledger = lane.ledger.verify()
    assert summary_ledger.evaluations == 1 and summary_ledger.completed == 1


@pytest.mark.parametrize("broken", ["missing", "empty", "unreadable"])
def test_eval_takes_its_ledger_begin_before_it_opens_the_data(broken, tmp_path) -> None:
    mount_id = "ab" * 32
    data = tmp_path / f"is-{mount_id}"
    if broken != "missing":
        data.mkdir()
    if broken == "unreadable":
        data.chmod(0)
    lane = make_lane(tmp_path, data)
    strategy = write_strategy(tmp_path / "s")
    try:
        code, out = run_kit(lane, "eval", str(strategy))
    finally:
        if data.exists():
            data.chmod(0o755)
    assert code == kit.EXIT_ERROR, out
    summary = lane.ledger.verify()
    assert summary.evaluations == 1, out  # the begin was on disk before the data was touched
    begin = lane.ledger.read()[0]
    assert begin.kind == "begin" and begin.body["mount_id"] == mount_id
    assert not lane.runs.exists() or not any(lane.runs.iterdir())


def test_eval_refuses_to_run_without_its_open_begin(mount, tmp_path, monkeypatch) -> None:
    class Unchecked(Ledger):
        def check(self, ticket: object) -> bool:
            return False

    opened: list[object] = []
    monkeypatch.setattr(kit, "open_mount", lambda *a, **k: opened.append(a) or None)
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "s")
    code, out = run_kit(lane, "eval", str(strategy), ledger=Unchecked(lane.root / "ledger.jsonl"))
    assert code == kit.EXIT_ERROR
    assert "open begin" in out
    assert opened == []  # refused before the data opened
    assert not lane.runs.exists() or not any(lane.runs.iterdir())


def test_eval_of_one_fold(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "s")
    code, out = run_kit(lane, "eval", str(strategy), "--weeks", "2")
    assert code == 0, out
    start, end = FOLDS[1]
    summary = summary_of(lane.runs / "0001")
    assert summary["window"] == "IS fold 2"
    assert summary["decisions"] == len(stage_mondays_between(start, end))
    assert summary["provisional_score"] is None
    for key in ("summary_1x", "summary_2x"):  # six-fold statistics mean nothing for one fold
        assert summary[key]["fold_sharpes"] is None
        assert summary[key]["fold_days"] is None
        assert summary[key]["positive_folds"] is None
    assert re.search(r"worst fold 2x\s+n/a", out)
    assert re.search(r"positive folds\s+n/a", out)
    daily = pd.read_csv(lane.runs / "0001" / "daily_1x.csv", index_col="day", parse_dates=["day"])
    assert daily.index[0] >= start and daily.index[-1] < end
    assert "IS fold 2" in out and "a one-fold run" in out
    assert lane.ledger.read()[0].body["window"] == "IS fold 2"
    assert summary["summary_1x"]["dsr"]["trial_count"] == 1
    for bad in ("0", "7", "x"):
        code, _ = run_kit(lane, "eval", str(strategy), "--weeks", bad)
        assert code == kit.EXIT_USAGE
    assert lane.ledger.verify().evaluations == 1  # a refused fold never began
    # the DSR deflates by every evaluation on the ledger so far, this one included
    code, out = run_kit(lane, "eval", str(strategy), "--weeks", "3")
    assert code == 0, out
    second = summary_of(lane.runs / "0002")
    assert second["summary_1x"]["dsr"]["trial_count"] == 2
    assert second["ledger"]["local_evaluations"] == 2
    assert "at 2 evaluations (local count; official DSR uses the witnessed count" in out
    assert "evaluation #2 recorded" in out  # counts begins, not ledger records
    code, out = run_kit(lane, "compare", "1", "2")
    assert code == 0, out
    assert re.search(r"worst fold 2x\s+n/a\s+n/a", out)
    assert re.search(r"positive folds\s+n/a\s+n/a", out)
    # submit numbers that evaluation as eval did: the 2nd begin (ledger record 3), N2
    code, out = run_kit(lane, "submit", "2")
    assert code == kit.EXIT_REFUSED, out
    assert "ledger evaluation #2 covered IS fold 3" in out and "#3" not in out


def stage_mondays_between(start: pd.Timestamp, end: pd.Timestamp) -> list[pd.Timestamp]:
    return [monday for monday in IS_MONDAYS if start <= monday < end]


def test_eval_reports_invalid_weeks(invalid_run) -> None:
    lane, code, out = invalid_run
    assert code == 0, out
    summary = summary_of(lane.runs / "0001")
    assert [week["decision_time"] for week in summary["invalid_weeks"]] == [
        IS_MONDAYS[5].isoformat()
    ]
    assert f"invalid weeks: 1 of {len(IS_MONDAYS)}" in out
    assert "submit refuses" in out


def test_eval_shows_the_source_review(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "s", 'when = "2021-04-05"')
    code, out = run_kit(lane, "eval", str(strategy), "--weeks", "1")
    assert code == 0, out
    assert "source review: REFUSED" in out
    assert summary_of(lane.runs / "0001")["source_review"]["passed"] is False


def test_runs_are_numbered_by_an_atomic_reservation(tmp_path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "0001").mkdir()
    (runs / ".0002.partial").mkdir()  # a run being written, or one that died
    (runs / "notes").mkdir()
    seq, partial = kit.reserve_run(runs)
    assert (seq, partial) == (3, runs / ".0003.partial") and partial.is_dir()
    (runs / "0007").mkdir()
    assert kit.reserve_run(runs)[0] == 8
    kit.publish_run(partial, runs, 3)
    assert (runs / "0003").is_dir() and not partial.exists()


# --------------------------------------------------------------------------------------------------
# check, integrity


def _fake_integrity(calls: list, passed: bool = True):
    def fake(strategy_path, store, *, mode, worker, **kwargs):
        listing = sorted(p.name for p in Path(strategy_path).parent.iterdir())
        calls.append((mode, listing, Path(strategy_path).read_bytes(), kwargs))
        return IntegrityReport(
            passed=passed,
            source_findings=(),
            invalid_weeks=(),
            checks=(),
            cpu_seconds_max=0.1,
            detail=f"integrity {mode}: {'passed' if passed else 'FAILED'}",
        )

    return fake


def test_integrity_defaults_to_full_and_check_is_quick(mount, tmp_path, monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(kit, "run_integrity", _fake_integrity(calls))
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "team", name="my_strategy.py")
    (tmp_path / "team" / "notes.md").write_text("x", encoding="utf-8")
    assert run_kit(lane, "integrity", str(strategy))[0] == 0
    assert run_kit(lane, "integrity", "--quick", str(strategy))[0] == 0
    assert run_kit(lane, "check", str(strategy))[0] == 0
    assert [mode for mode, *_ in calls] == ["full", "quick", "quick"]
    for _, listing, data, _ in calls:  # a private copy holding only strategy.py
        assert listing == ["strategy.py"] and data == strategy.read_bytes()
    monkeypatch.setattr(kit, "run_integrity", _fake_integrity(calls, passed=False))
    code, out = run_kit(lane, "check", str(strategy))
    assert code == kit.EXIT_FAILED and "FAILED" in out


def test_integrity_help_states_its_cost(capsys) -> None:
    runs, decisions = kit.integrity_cost("full")
    assert (runs, decisions) == (14, 986)
    assert kit.integrity_cost("quick") == (1, len(IS_MONDAYS))
    assert kit.main(["integrity", "--help"]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "about 14 runs and 986 decisions" in text


def test_check_runs_quick_integrity_for_real(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "team", name="mine.py")
    (tmp_path / "team" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    code, out = run_kit(lane, "check", str(strategy))
    assert code == 0, out
    assert "integrity quick: passed" in out
    assert f"IS weeks: all {len(IS_MONDAYS)} valid" in out
    assert lane.ledger.verify().evaluations == 0  # a check is not a trial


# --------------------------------------------------------------------------------------------------
# submit


def test_submit_writes_the_receipt_and_the_candidate(evaluated, tmp_path) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    code, out = run_kit(lane, "submit", "1")
    assert code == 0, out
    run = summary_of(lane.runs / "0001")
    receipt = json.loads((lane.outbox / "SUBMISSION.json").read_text(encoding="utf-8"))
    assert receipt["schema"] == kit.SUBMISSION_SCHEMA == "top40-v8-submission-v2"
    assert set(receipt["metrics"]) == set(kit.LEDGER_METRICS)
    assert "ledger evaluation #1" in out
    assert receipt["candidate_sha"] == run["candidate_sha"]
    assert receipt["stream_sha"] == run["stream_sha"]
    assert receipt["run"] == "0001"
    assert receipt["metrics"]["sharpe_2x"] == run["summary_2x"]["sharpe"]
    assert receipt["metrics"]["worst_fold_2x"] == min(run["summary_2x"]["fold_sharpes"])
    assert receipt["metrics"]["max_dd_2x"] == run["summary_2x"]["max_dd"]
    assert receipt["metrics"]["cagr_1x"] == run["summary_1x"]["cagr"]
    assert receipt["ledger_head"] == lane.ledger.verify().head
    assert receipt["integrity"]["mode"] == "quick" and receipt["integrity"]["passed"] is True
    candidate = lane.root / "candidates" / run["candidate_sha"] / "strategy.py"
    assert sha256(candidate.read_bytes()) == run["candidate_sha"]
    assert sorted(p.name for p in candidate.parent.iterdir()) == ["strategy.py"]
    history = list((lane.root / "submissions").iterdir())
    assert len(history) == 1 and json.loads(history[0].read_text()) == receipt
    assert "integrity quick: passed" in out and "submitted" in out


def _receipt_absent(lane: Lane) -> bool:
    return (
        not (lane.outbox / "SUBMISSION.json").exists() and not (lane.root / "candidates").exists()
    )


@pytest.mark.parametrize("budget", ["expired", "missing", "corrupt", "stale", "future"])
def test_submit_exits_5_after_the_deadline_or_without_a_budget(
    budget, evaluated, tmp_path, monkeypatch
) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    budget_file = lane.clock / "budget.json"
    if budget == "expired":
        write_budget(lane.clock, remaining=0.0)
    elif budget == "missing":
        budget_file.unlink()
    elif budget == "corrupt":
        budget_file.write_text("{not json", encoding="utf-8")
    elif budget == "stale":
        write_budget(lane.clock, written=time.time() - 3600)
    else:
        write_budget(lane.clock, written=time.time() + 3600)
    calls: list = []
    monkeypatch.setattr(kit, "run_integrity", _fake_integrity(calls))
    code, out = run_kit(lane, "submit", "1")
    assert code == 5, out
    assert "refused" in out
    assert _receipt_absent(lane)
    assert calls == []  # refused before any work


def test_submit_refuses_when_the_deadline_passes_while_it_checks(
    evaluated, tmp_path, monkeypatch
) -> None:
    """The re-check reads the jail's clock again: a fresh ``budget.json`` behind ``--clock`` with
    hours left changes nothing."""

    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    start = time.time()
    jail = tmp_path / "jail-clock"
    write_budget(jail, remaining=60.0, now=start)
    write_budget(lane.clock, remaining=5 * 3600, now=start + 90.0)  # what --clock would say
    late = [False]
    real = kit.run_integrity

    def slow(*args, **kwargs):
        report = real(*args, **kwargs)
        late[0] = True  # integrity took the last minute
        return report

    monkeypatch.setattr(kit, "run_integrity", slow)
    out = io.StringIO()
    argv = ["--data", str(lane.data), "--clock", str(lane.clock), "--lane", str(lane.root)]
    with contextlib.redirect_stdout(out):
        code = kit.main(
            [*argv, "submit", "1"],
            ledger=lane.ledger,
            now=lambda: start + (90.0 if late[0] else 1.0),
            submit_clock=jail,
        )
    assert code == 5, out.getvalue()
    assert late[0]  # it got as far as integrity: the second check refused
    assert _receipt_absent(lane)


def test_submit_refuses_a_candidate_with_an_invalid_is_week(invalid_run, tmp_path) -> None:
    lane = copy_lane_with_runs(invalid_run[0], tmp_path)
    code, out = run_kit(lane, "submit", "0001")
    assert code == kit.EXIT_REFUSED, out
    assert "integrity quick: FAILED" in out
    assert _receipt_absent(lane)


def test_submit_refuses_a_candidate_the_source_review_refuses(refused_run, tmp_path) -> None:
    source, code, out = refused_run
    assert code == 0 and "source review: REFUSED" in out
    lane = copy_lane_with_runs(source, tmp_path)
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED, out
    assert "source review: refused" in out
    assert _receipt_absent(lane)


def _forge(lane: Lane, run: str = "0099") -> Path:
    """Run 0001 copied to ``run`` with a candidate the ledger never saw: the same books (a
    trailing comment), so the source and stream checks alone would let it through."""

    forged = lane.runs / run
    shutil.copytree(lane.runs / "0001", forged)
    with (forged / "strategy.py").open("a", encoding="utf-8") as handle:
        handle.write("\n# never evaluated\n")
    summary = summary_of(forged)
    summary["run"] = run
    summary["candidate_sha"] = sha256((forged / "strategy.py").read_bytes())
    (forged / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return forged


def test_submit_refuses_a_run_the_ledger_never_evaluated(evaluated, tmp_path) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    _forge(lane)
    code, out = run_kit(lane, "submit", "99")
    assert code == kit.EXIT_REFUSED, out
    assert "ledger" in out
    assert _receipt_absent(lane) and not (lane.root / "submissions").exists()


def _bind_run_to(lane: Lane, *, window: str, status: str) -> None:
    """Point run 0001's summary at a new begin of its own candidate, ended with ``status``."""

    run = lane.runs / "0001"
    summary = summary_of(run)
    ticket = lane.ledger.begin(
        candidate_sha=summary["candidate_sha"],
        strategy_relpath="strategy/strategy.py",
        window=window,
        kit_sha=summary["kit_sha256"],
        policy_sha=summary["policy_sha256"],
        mount_id=summary["mount_id"],
        label=None,
    )
    lane.ledger.end(ticket, status=status, metrics={"sharpe_2x": 9.0})
    summary["ledger"]["begin_sequence"] = ticket.sequence
    summary["ledger"]["begin_digest"] = ticket.begin_digest
    (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")


@pytest.mark.parametrize(
    ("window", "status"), [("IS", "failed: KitError"), ("IS fold 1", "ok"), ("IS", "running")]
)
def test_submit_refuses_a_run_whose_ledger_evaluation_does_not_qualify(
    window, status, evaluated, tmp_path
) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    if status == "running":  # a begin without its end: an orphan
        run = lane.runs / "0001"
        summary = summary_of(run)
        ticket = lane.ledger.begin(
            candidate_sha=summary["candidate_sha"],
            strategy_relpath="strategy/strategy.py",
            window=window,
            kit_sha=summary["kit_sha256"],
            policy_sha=summary["policy_sha256"],
            mount_id=summary["mount_id"],
            label=None,
        )
        summary["ledger"]["begin_sequence"] = ticket.sequence
        summary["ledger"]["begin_digest"] = ticket.begin_digest
        (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    else:
        _bind_run_to(lane, window=window, status=status)
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED, out
    assert "ledger" in out
    assert _receipt_absent(lane)


def test_submit_takes_its_metrics_from_the_ledger_end(evaluated, tmp_path) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    run = lane.runs / "0001"
    summary = summary_of(run)
    summary["summary_2x"]["sharpe"] = 9.999  # a team-writable file says what it likes
    summary["summary_1x"]["cagr"] = 5.0
    (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    code, out = run_kit(lane, "submit", "1")
    assert code == 0, out
    receipt = json.loads((lane.outbox / "SUBMISSION.json").read_text(encoding="utf-8"))
    end = end_record(lane)
    assert receipt["metrics"] == end.body["metrics"]
    assert receipt["metrics"]["sharpe_2x"] != 9.999 and receipt["metrics"]["cagr_1x"] != 5.0
    assert receipt["ledger_end"] == {"sequence": end.sequence, "digest": end.digest}
    assert "9.999" not in out


def _bind_with(lane: Lane, *, metrics: dict, **fields: str) -> None:
    """Point run 0001's summary at a new IS begin of its candidate, closed ``ok`` with
    ``metrics``; ``fields`` override the begin's kit_sha, policy_sha or mount_id."""

    run = lane.runs / "0001"
    summary = summary_of(run)
    body = {
        "kit_sha": summary["kit_sha256"],
        "policy_sha": summary["policy_sha256"],
        "mount_id": summary["mount_id"],
        **fields,
    }
    ticket = lane.ledger.begin(
        candidate_sha=summary["candidate_sha"],
        strategy_relpath="strategy/strategy.py",
        window="IS",
        label="rebound",
        **body,
    )
    lane.ledger.end(ticket, status="ok", metrics=metrics)
    summary["ledger"]["begin_sequence"] = ticket.sequence
    summary["ledger"]["begin_digest"] = ticket.begin_digest
    (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")


@pytest.mark.parametrize(
    ("field", "value", "said"),
    [
        ("kit_sha", "1" * 64, "kit"),
        ("policy_sha", "2" * 64, "policy"),
        ("mount_id", "e" * 64, "mount"),
    ],
)
def test_submit_refuses_an_evaluation_of_another_kit_policy_or_mount(
    field, value, said, evaluated, tmp_path
) -> None:
    """O2: the evaluation a run names must be of this kit, this policy and this IS mount."""

    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    _bind_with(lane, metrics={"sharpe_2x": 1.0}, **{field: value})
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED, out
    assert said in out.splitlines()[-1]
    assert _receipt_absent(lane)


def test_the_receipt_copies_only_the_known_metrics(evaluated, tmp_path) -> None:
    """O1: an end record's metrics are the team's claim; the receipt copies exactly
    ``kit.LEDGER_METRICS`` from it (``None`` where absent) and drops anything else."""

    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    _bind_with(lane, metrics={"sharpe_2x": 1.0, "bogus": 3.0, "dsr": 0.5})
    code, out = run_kit(lane, "submit", "1")
    assert code == 0, out
    receipt = json.loads((lane.outbox / "SUBMISSION.json").read_text(encoding="utf-8"))
    assert list(receipt["metrics"]) == list(kit.LEDGER_METRICS)
    assert receipt["metrics"]["sharpe_2x"] == 1.0 and receipt["metrics"]["dsr"] == 0.5
    assert receipt["metrics"]["max_dd_2x"] is None
    assert "bogus" not in json.dumps(receipt)
    assert "ledger evaluation #2" in out  # the second begin on this ledger


def test_a_locked_ledger_is_an_error_not_a_refusal(evaluated, tmp_path) -> None:
    """O5: a ledger lock held past its timeout says nothing about the run: exit 1, not 4."""

    from crypto_trade.tournament.v8.ledger import _LockTimeoutError

    class Locked(Ledger):
        def read(self):
            raise _LockTimeoutError("the ledger stayed locked for 30 s")

    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    code, out = run_kit(lane, "submit", "1", ledger=Locked(lane.root / "ledger.jsonl"))
    assert code == kit.EXIT_ERROR, out
    assert "locked" in out
    assert _receipt_absent(lane)


def test_submit_reads_only_the_jail_clock(evaluated, tmp_path, monkeypatch) -> None:
    """``--clock`` and ``$T8_CLOCK`` move the budget line of read-only commands, never the
    deadline ``submit`` obeys: that is ``/clock/budget.json`` (absent on this host)."""

    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    monkeypatch.setenv("T8_CLOCK", str(lane.clock))
    code, out = run_kit(lane, "budget", jail_clock=True)
    assert code == 0 and out.startswith("[budget] 4h12m left")
    code, out = run_kit(lane, "submit", "1", jail_clock=True)
    assert code == 5, out
    assert out.splitlines()[0].startswith("[budget] unavailable (no budget has been published")
    assert "/clock/budget.json" in out
    assert _receipt_absent(lane)


def test_submit_refuses_a_run_whose_source_changed(evaluated, tmp_path) -> None:
    lane = copy_lane_with_runs(evaluated[0], tmp_path)
    with (lane.runs / "0001" / "strategy.py").open("a", encoding="utf-8") as handle:
        handle.write("\n# edited after the run\n")
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED and "not the source the run evaluated" in out
    assert _receipt_absent(lane)


def test_submit_refuses_a_one_fold_run(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(tmp_path / "s")
    assert run_kit(lane, "eval", str(strategy), "--weeks", "1")[0] == 0
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED and "whole IS" in out
    assert _receipt_absent(lane)


def test_submit_refuses_a_nondeterministic_candidate(mount, tmp_path) -> None:
    """A real nondeterministic strategy (``random`` passes source review): its submit pass books
    differently from its eval run, so the run does not describe the candidate."""

    lane = make_lane(tmp_path, mount)
    strategy = write_strategy(lane.root / "strategy")
    source = strategy.read_text(encoding="utf-8")
    source = source.replace("import t8sdk", "import random\n\nimport t8sdk", 1)
    source = source.replace("n=10,", "n=random.randint(10, 14),")
    strategy.write_text(source, encoding="utf-8")
    code, out = run_kit(lane, "eval", str(strategy))
    assert code == 0, out
    assert "source review: passed" in out
    code, out = run_kit(lane, "submit", "1")
    assert code == kit.EXIT_REFUSED, out
    assert "books" in out
    assert _receipt_absent(lane)


# --------------------------------------------------------------------------------------------------
# diagnose, compare, data, ledger


def test_diagnose_prints_one_row_per_week(evaluated) -> None:
    lane = evaluated[0]
    code, out = run_kit(lane, "diagnose", "1")
    assert code == 0, out
    run = lane.runs / "0001"
    rows = [line for line in out.splitlines() if re.match(r"\d{4}-\d\d-\d\d ", line)]
    assert [row.split()[0] for row in rows] == [m.date().isoformat() for m in IS_MONDAYS]
    daily = pd.read_csv(run / "daily_1x.csv", index_col="day", parse_dates=["day"])["return"]
    week = IS_MONDAYS[10]
    days = daily.loc[(daily.index >= week) & (daily.index < week + pd.Timedelta(weeks=1))]
    expected = (np.prod(1.0 + days.to_numpy()) - 1.0) * 100
    row = rows[10].split()
    assert row[1] == "valid"
    assert float(row[-1].rstrip("%")) == pytest.approx(expected, abs=0.006)
    fills = pd.read_parquet(run / "fills.parquet")
    stopped = fills["reason"].isin(["stop", "stop_gap"]) & (fills["cost_multiplier"] == 1.0)
    stops = fills.loc[stopped]
    edges = [*IS_MONDAYS, IS_END]
    expected_stops = [
        stops.loc[(stops["time"] >= lo) & (stops["time"] < hi), "symbol"].nunique()
        for lo, hi in zip(edges[:-1], edges[1:], strict=True)
    ]
    assert [int(r.split()[3]) for r in rows] == expected_stops
    assert sum(expected_stops) > 0  # the fixture's 10% stops do fire
    assert "positions" in out and "stops" in out and "delist" in out
    code, out2 = run_kit(lane, "diagnose", str(run), "--cost", "2")
    assert code == 0 and "2x costs" in out2


def test_compare_two_runs(evaluated, invalid_run) -> None:
    lane = evaluated[0]
    code, out = run_kit(lane, "compare", "1", "0001")
    assert code == 0, out
    assert re.search(r"holdings cosine\s+1\.000", out)
    other = invalid_run[0].runs / "0001"
    code, out = run_kit(lane, "compare", "1", str(other))
    assert code == 0, out
    match = re.search(r"holdings cosine\s+(-?\d\.\d{3})", out)
    assert match and float(match.group(1)) == pytest.approx(1.0, abs=0.01)  # one week differs
    for label in ("Sharpe 2x", "worst fold 2x", "max DD 2x", "CAGR 1x", "invalid weeks"):
        assert label in out


def test_data_prints_the_mount_coverage(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    code, out = run_kit(lane, "data")
    assert code == 0, out
    store = CausalStore.open(mount)
    assert mount.name.removeprefix("is-") in out
    assert f"{len(store.hours)} hours x {len(store.symbols)} symbols" in out
    assert "cut 2024-04-01T00:00:00Z" in out
    assert f"IS: {len(IS_MONDAYS)} Mondays" in out
    for table in ("funding", "membership", "notices", "exits", "terminations"):
        assert re.search(rf"{table}\s+\d+ rows", out), table


def test_ledger_prints_the_local_summary(evaluated) -> None:
    lane = evaluated[0]
    code, out = run_kit(lane, "ledger")
    assert code == 0
    assert re.search(r"evaluations\s+1\b", out) and re.search(r"orphaned\s+0\b", out)
    assert "witness" in out  # the official count is the witnessed one, not this file's


# --------------------------------------------------------------------------------------------------
# thesis, done


def test_thesis_check_register_and_status(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    good = tmp_path / "thesis.json"
    good.write_text(json.dumps(VALID_THESIS), encoding="utf-8")
    code, out = run_kit(lane, "thesis", "check", str(good))
    assert code == 0 and "thesis ok" in out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**VALID_THESIS, "direction": "up"}), encoding="utf-8")
    code, out = run_kit(lane, "thesis", "check", str(bad))
    assert code == kit.EXIT_FAILED and "direction" in out
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert run_kit(lane, "thesis", "check", str(broken))[0] == kit.EXIT_FAILED

    code, out = run_kit(lane, "thesis", "register", str(bad))
    assert code == kit.EXIT_FAILED and not (lane.outbox / "THESIS.json").exists()
    code, out = run_kit(lane, "thesis", "register", str(good))
    assert code == 0, out
    receipt = json.loads((lane.outbox / "THESIS.json").read_text(encoding="utf-8"))
    assert receipt["schema"] == kit.THESIS_RECEIPT_SCHEMA
    assert receipt["thesis"] == VALID_THESIS
    copies = list((lane.root / "thesis").iterdir())
    assert len(copies) == 1 and json.loads(copies[0].read_text()) == VALID_THESIS
    assert receipt["thesis_sha256"] == sha256(copies[0].read_bytes())

    code, out = run_kit(lane, "thesis", "status")
    assert code == 0 and "no thesis status yet" in out
    (lane.root / "feedback").mkdir()
    status = {"status": "collision", "directive": "choose another family"}
    (lane.root / "feedback" / "THESIS-STATUS.json").write_text(json.dumps(status))
    code, out = run_kit(lane, "thesis", "status")
    assert code == 0 and "collision" in out and "choose another family" in out


def test_done_writes_outbox_done(mount, tmp_path) -> None:
    lane = make_lane(tmp_path, mount)
    code, out = run_kit(lane, "done")
    assert code == 0
    assert (lane.outbox / "DONE").is_file()
    assert "done" in out


# --------------------------------------------------------------------------------------------------
# small pieces


class _BenchmarkStore:
    """Just enough of a store for ``btc_benchmark``: BTC alone, three days of hours from a
    Monday; the cut is the fourth midnight."""

    def __init__(self, traded: np.ndarray, opens: np.ndarray, closes: np.ndarray) -> None:
        self.symbols = ("BTCUSDT",)
        self.benchmarks = {"BTC": "BTCUSDT"}
        self.hours = pd.date_range("2021-04-05", periods=len(traded), freq="h", tz="UTC", unit="us")
        self.end = self.hours[-1] + pd.Timedelta(hours=1)
        self._arrays = {
            "traded": traded.reshape(-1, 1),
            "bars/open": opens.reshape(-1, 1),
            "bars/close": closes.reshape(-1, 1),
        }

    def raw_array(self, name: str) -> np.ndarray:
        return self._arrays[name]


def test_the_benchmark_forward_fills_a_missing_midnight() -> None:
    hours = 72
    opens = 100.0 + np.arange(hours, dtype=np.float64)
    closes = opens + 0.5
    traded = np.ones(hours, dtype=np.bool_)
    traded[24] = False  # no traded bar at the second midnight
    store = _BenchmarkStore(traded, opens, closes)
    start, end = store.hours[0], store.end
    returns, filled = kit.btc_benchmark(store, start, end)
    assert filled == 1
    assert returns.name == "BTCUSDT buy-and-hold"
    # midnight 1: its 00:00 open; midnight 2: the last traded close before it (23:00's);
    # midnight 3: its open; midnight 4, the cut: the close of the hour before it (not counted:
    # no bar exists there by construction)
    prices = np.array([opens[0], closes[23], opens[48], closes[71]])
    np.testing.assert_allclose(returns.to_numpy(), prices[1:] / prices[:-1] - 1.0, atol=1e-15)
    assert list(returns.index) == list(store.hours[[0, 24, 48]])


def test_cpu_lines_warn_near_the_cap() -> None:
    cap = POLICY.runtime.cpu_seconds_per_decision
    calm = kit.cpu_lines([0.1, 0.2, 0.3])
    assert calm[0].startswith("CPU per decision: p50 0.20 s, p95 0.29 s, max 0.30 s (cap 120 s)")
    assert not any("WARNING" in line for line in calm)
    hot = kit.cpu_lines([1.0, 2.0, cap * 0.8])
    assert any("WARNING" in line and "timeout" in line for line in hot)
    assert kit.cpu_lines([]) == ["CPU per decision: no decision ran"]


def test_the_kit_never_reads_the_lane_or_ledger_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("T8_LANE", "/somewhere/else")
    assert kit.default_lane() == Path("/work/lane")
    source = (ROOT / "src/crypto_trade/tournament/v8/kit.py").read_text(encoding="utf-8")
    assert "T8_LANE" not in source
    assert "Ledger(" not in source.replace("Ledger(JAIL_LEDGER)", "")
    assert os.environ["T8_LANE"] == "/somewhere/else"


def test_compare_reads_a_runs_daily_returns_exactly(tmp_path) -> None:
    """Polish item 25: a run's daily CSV is read back bit for bit (pandas' default float reader
    moves the last bit of most of these values)."""

    days = pd.date_range("2021-04-05", periods=2000, freq="D", tz="UTC", unit="us")
    rng = np.random.default_rng(27)
    series = pd.Series(rng.normal(0.0, 0.02, len(days)), index=days.rename("day"), name="return")
    series.to_csv(tmp_path / "daily_1x.csv", index_label="day")  # as a run writes it
    read = kit._daily(tmp_path, 1.0)
    assert read.to_numpy().tobytes() == series.to_numpy().tobytes()
