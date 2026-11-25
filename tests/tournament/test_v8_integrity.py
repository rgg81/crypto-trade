"""Task 20: the integrity runner, shared by the team kit and the official evaluator.

``quick`` is the source review plus one pass over the IS Mondays, every book of which must be
valid; ``full`` adds the invariance suite (its default sub-range, the first IS fold) and a second
complete IS pass whose stream must hash the same (determinism over the whole IS, not just the
suite's window). ``integrity.py`` and ``simulation.py`` ship in the team kit, so neither may reach
the organizer-only ``official`` module (ruling R-KIT-INTEGRITY).
"""

from __future__ import annotations

import ast
import json
import math
import shutil
import sys
import textwrap
from pathlib import Path

import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import integrity, invariance
from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.broker import DecisionStats, LauncherError, WorkerSpec, run_strategy
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.integrity import (
    DETERMINISM_IS,
    IntegrityReport,
    StrategyPass,
    asset_names,
    policy_limits,
    run_integrity,
    strategy_pass,
)
from crypto_trade.tournament.v8.invariance import CHECKS, CheckReport
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, stage_mondays

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
SDK_DIR = SRC / "crypto_trade" / "tournament" / "v8" / "sdk"
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
VENV = Path(sys.prefix)
PYTHON = VENV / "bin" / "python"
LONG_START = "2020-01-06"
LONG_WEEKS = 331
IS_START, IS_END = stage_bounds(Stage.IS)
IS_MONDAYS = list(stage_mondays(Stage.IS))
CHEAP = """
    import t8sdk

    HOURS = 24 * 7


    class Cheap:
        def __init__(self):
            self.decisions = 0

        def decide(self, ctx):
            self.decisions += 1  # one worker runs a whole pass: this counts its Mondays
            returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
            score = t8sdk.xs_rank(returns.sum(min_count=24)).fillna(0.5) - 0.5
            {extra}
            return t8sdk.make_valid(score, ctx.universe, n=10, stops=0.1, weighting="equal")


    def build_strategy():
        return Cheap()
"""


def write_strategy(directory: Path, extra: str = "pass", header: str = "") -> Path:
    """A cheap honest strategy (equal-weight 7-day momentum ranks) with the statements ``extra``
    (written flush left) spliced into ``decide`` before it returns its book, in a directory of its
    own. ``self.decisions`` is the number of the decision in the worker's pass, from 1: a week is
    picked by it, never by a date (R-NO-DECISION-INDEX; a date literal is refused)."""

    directory.mkdir(parents=True, exist_ok=True)
    block = ("\n" + " " * 8).join(textwrap.dedent(extra).strip("\n").splitlines())
    body = textwrap.dedent(CHEAP).replace("{extra}", block)
    path = directory / "strategy.py"
    path.write_text(header + body, encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def generation_root(tmp_path_factory) -> Path:
    return make_fixture_store(
        tmp_path_factory.mktemp("integrity-long"), weeks=LONG_WEEKS, start=LONG_START
    )


@pytest.fixture(scope="module")
def mount(generation_root) -> CausalStore:
    return CausalStore.open(make_fixture_mount(generation_root, IS_END))


@pytest.fixture(scope="module")
def kit(tmp_path_factory) -> Path:
    parent = tmp_path_factory.mktemp("integrity-kit")
    shutil.copytree(SDK_DIR, parent / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    return parent


@pytest.fixture(scope="module")
def plain(kit) -> WorkerSpec:
    return WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain")


@pytest.fixture(scope="module")
def cheap(tmp_path_factory) -> Path:
    return write_strategy(tmp_path_factory.mktemp("cheap"))


# --------------------------------------------------------------------------------------------------
# quick


def test_quick_passes_an_honest_strategy(mount, plain) -> None:
    # The fixture is not named strategy.py and shares its directory: integrity stages its bytes.
    report = run_integrity(FIXTURES / "honest_rank.py", mount, mode="quick", worker=plain)
    assert isinstance(report, IntegrityReport)
    assert report.passed, report.detail
    assert report.source_findings == () and report.invalid_weeks == () and report.checks == ()
    assert math.isfinite(report.cpu_seconds_max)
    assert 0.0 <= report.cpu_seconds_max < POLICY.runtime.cpu_seconds_per_decision
    assert "156" in report.detail  # the IS Mondays it checked
    assert "worker landlock: " in report.detail  # informative only: never a refusal


def test_quick_fails_a_candidate_with_an_invalid_is_week(mount, plain, tmp_path) -> None:
    strategy = write_strategy(
        tmp_path / "invalid-week", "if self.decisions == 6:\n    return t8sdk.Book(())"
    )
    report = run_integrity(strategy, mount, mode="quick", worker=plain)
    assert not report.passed
    assert report.source_findings == ()
    assert report.invalid_weeks == (IS_MONDAYS[5].isoformat(),)
    assert "TOO_FEW" in report.detail


def test_a_source_review_failure_fails_integrity(mount, plain, tmp_path) -> None:
    strategy = write_strategy(tmp_path / "dated", header='REGIME_START = "2022-06-14"\n')
    report = run_integrity(strategy, mount, mode="quick", worker=plain)
    assert not report.passed
    assert [finding.kind for finding in report.source_findings] == ["date-literal"]
    assert report.invalid_weeks == ()  # it runs; only its source is refused
    assert "date-literal" in report.detail


def test_an_unparseable_source_fails_integrity(mount, plain, cheap, tmp_path) -> None:
    # The books are fine (the cheap strategy's own pass); the file under review does not parse.
    given = StrategyPass(_in_process(mount, cheap, IS_MONDAYS), (), ())
    broken = write_strategy(tmp_path / "broken", header="def broken(:\n    pass\n")
    report = run_integrity(broken, mount, mode="quick", worker=plain, is_pass=given)
    assert not report.passed
    assert [finding.kind for finding in report.source_findings] == ["unparseable"]
    assert report.invalid_weeks == ()


def test_cpu_seconds_max_is_the_heaviest_decision(mount, plain, tmp_path) -> None:
    burn = (
        "if self.decisions == 21:\n"
        "    total = 0\n"
        "    for i in range(15_000_000):\n"
        "        total += i * i\n"
        "    score = score + total * 0.0"
    )
    heavy_path = write_strategy(tmp_path / "burn", burn)
    timed = run_integrity(heavy_path, mount, mode="quick", worker=plain)
    light = run_integrity(write_strategy(tmp_path / "light"), mount, mode="quick", worker=plain)
    assert timed.passed and light.passed
    assert timed.cpu_seconds_max >= 0.15  # the one heavy decision, measured as CPU
    assert light.cpu_seconds_max < timed.cpu_seconds_max
    assert light.cpu_seconds_max < 0.15  # per decision, never the pass's total


# --------------------------------------------------------------------------------------------------
# full


def _counting(who: str, real, calls: list, required: list):
    """A run_strategy that records ``(who, Mondays given, decisions made)`` per run in ``calls``,
    and whether it required /proc CPU in ``required``."""

    def run(strategy, store, mondays, **kwargs):
        mondays = list(mondays)
        made = [0]
        inner = kwargs.get("on_decision")

        def counted(t0, stats) -> None:
            made[0] += 1
            if inner is not None:
                inner(t0, stats)

        kwargs["on_decision"] = counted
        stream = real(strategy, store, mondays, **kwargs)
        calls.append((who, len(mondays), made[0]))
        required.append(kwargs.get("require_proc_cpu", False))
        return stream

    return run


def test_full_runs_the_suite_and_determinism_over_the_whole_is(
    mount, plain, cheap, monkeypatch
) -> None:
    calls: list[tuple[str, int, int]] = []
    required: list[bool] = []
    spy = _counting("integrity", run_strategy, calls, required)
    monkeypatch.setattr(integrity, "run_strategy", spy)
    monkeypatch.setattr(
        invariance, "run_strategy", _counting("suite", run_strategy, calls, required)
    )
    starts = []
    report = run_integrity(cheap, mount, mode="full", worker=plain, on_up=starts.append)
    assert [check.name for check in report.checks] == [*CHECKS, DETERMINISM_IS]
    # Exactly the decisions a full run needs (R-CALENDAR-FULL-SHIFT, R-INVARIANCE-FULL-IS): the IS
    # pass and the determinism IS pass; the suite's window runs; and three passes over the whole
    # IS -- pseudonymise, the +1092 d shift and magnitude_scale -- which compare with the IS pass
    # handed in as full_base -- no second full base.
    full, window = len(IS_MONDAYS), POLICY.invariance.window_mondays
    cut = POLICY.invariance.cut_monday - 1
    shifts = len(POLICY.invariance.calendar_shift_days)
    assert sorted(n for who, n, _ in calls if who == "integrity") == [full, full]
    suite = [window, cut, cut, window, window, full, *[window] * shifts, full, window, full, window]
    assert sorted(n for who, n, _ in calls if who == "suite") == sorted(suite)
    assert all(given == made for _, given, made in calls)  # every Monday given was decided
    assert sum(made for *_, made in calls) == 2 * full + sum(suite) == 986
    # on_up reaches every worker: both IS passes and every suite run, one worker each
    assert len(starts) == len(calls) == 14
    assert all("landlock" in report for report in starts)
    assert required == [False] * len(calls)  # the kit's default: /proc optional
    assert all(check.passed for check in report.checks), report.detail
    assert report.passed
    determinism = report.checks[-1]
    assert determinism.weeks == len(IS_MONDAYS)


def test_full_hands_require_proc_cpu_to_the_suite(mount, plain, cheap, monkeypatch) -> None:
    """Polish (Task 19): an official caller's ``require_proc_cpu`` reaches the invariance suite
    as well as integrity's own IS passes."""

    calls: list[tuple[str, int, int]] = []
    required: list[bool] = []
    monkeypatch.setattr(
        integrity, "run_strategy", _counting("integrity", run_strategy, calls, required)
    )
    handed: list[dict] = []

    def suite_spy(*args, **kwargs):
        handed.append(kwargs)
        return []

    monkeypatch.setattr(integrity, "run_suite", suite_spy)
    report = run_integrity(cheap, mount, mode="full", worker=plain, require_proc_cpu=True)
    assert [kwargs["require_proc_cpu"] for kwargs in handed] == [True]
    assert required == [True, True]  # integrity's two IS passes
    assert report.checks[-1].name == DETERMINISM_IS


def test_full_catches_nondeterminism_after_the_first_fold(mount, plain, tmp_path) -> None:
    # Deterministic over the suite's window (the first IS fold), unseeded noise afterwards: every
    # windowed check passes; the runs over the whole IS see it -- pseudonymise and
    # magnitude_scale over the full IS (R-INVARIANCE-FULL-IS) and calendar_shift's +1092 d pass,
    # each compared with the IS pass -- and determinism_is, which names the first week.
    noise = (
        f"if self.decisions > {POLICY.invariance.window_mondays}:\n"
        "    score = score + [random.uniform(-0.5, 0.5) for _ in range(len(score))]"
    )
    strategy = write_strategy(tmp_path / "late-noise", noise, header="import random\n")
    report = run_integrity(strategy, mount, mode="full", worker=plain)
    suite = {check.name: check for check in report.checks[:-1]}
    whole = ("pseudonymise", "calendar_shift", "magnitude_scale")
    windowed = [name for name in CHECKS if name not in whole]
    assert all(suite[name].passed for name in windowed), report.detail
    # Each fails in its full-IS half alone: the window half is identical, the full half differs.
    shifted = suite["calendar_shift"]
    assert not shifted.passed
    window_shifts = "; ".join(f"+{d} d: identical" for d in POLICY.invariance.calendar_shift_days)
    assert shifted.detail.startswith(window_shifts + "; "), shifted.detail
    full_head = f"+{POLICY.invariance.full_shift_days} d on the full IS ("
    assert "weeks differ" in shifted.detail.split(full_head, 1)[1], shifted.detail
    for name in ("pseudonymise", "magnitude_scale"):
        assert not suite[name].passed
        assert suite[name].detail.startswith("window: identical"), suite[name].detail
        assert "weeks differ" in suite[name].detail.split("; full IS (", 1)[1], suite[name].detail
    assert report.checks[-1].name == DETERMINISM_IS and not report.checks[-1].passed
    assert not report.passed
    assert IS_MONDAYS[POLICY.invariance.window_mondays].date().isoformat() in (
        report.checks[-1].detail
    )


# --------------------------------------------------------------------------------------------------
# inputs


def test_integrity_refuses_a_store_short_of_the_is_stage(tmp_path, plain, cheap) -> None:
    short = CausalStore.open(make_fixture_store(tmp_path))  # ends 2022-02-28
    with pytest.raises(ValueError, match="IS"):
        run_integrity(cheap, short, mode="quick", worker=plain)


def test_integrity_refuses_an_unknown_mode(mount, plain, cheap) -> None:
    with pytest.raises(ValueError, match="mode"):
        run_integrity(cheap, mount, mode="thorough", worker=plain)  # type: ignore[arg-type]


def _in_process(store: CausalStore, path: Path, weeks) -> BookStream:
    strategy = load_strategy(path)
    limits = policy_limits()
    return run_in_process(strategy, store, weeks, limits=limits, run_seed=POLICY.runtime.run_seed)


def test_a_given_pass_is_the_quick_pass(mount, kit, cheap) -> None:
    # A worker that cannot start: the given pass must be used as it is, never re-run.
    broken = WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain", cpus=(4095,))
    stream = _in_process(mount, cheap, IS_MONDAYS)
    given = StrategyPass(
        stream,
        (
            (IS_MONDAYS[0], DecisionStats(0.25, 0.4, 1 << 20)),
            (IS_MONDAYS[1], DecisionStats(0.1, 0.2, 0)),
        ),
        (),
    )
    report = run_integrity(cheap, mount, mode="quick", worker=broken, is_pass=given)
    assert report.passed and report.cpu_seconds_max == 0.25
    with pytest.raises(LauncherError):
        run_integrity(cheap, mount, mode="quick", worker=broken)


def test_a_given_pass_must_cover_exactly_the_is_mondays(mount, plain, cheap) -> None:
    stream = _in_process(mount, cheap, IS_MONDAYS[:-1])
    with pytest.raises(ValueError, match="IS Mondays"):
        run_integrity(
            cheap, mount, mode="quick", worker=plain, is_pass=StrategyPass(stream, (), ())
        )


def test_the_suites_decisions_enter_the_cpu_figure(mount, plain, cheap, monkeypatch) -> None:
    # Integrity hands run_suite its on_decision: the suite's heaviest decision counts.
    def suite(*args, on_decision=None, **kwargs):
        on_decision(IS_MONDAYS[3], DecisionStats(7.5, 8.0, 0))
        return [CheckReport(name, True, 1, "stand-in") for name in CHECKS]

    monkeypatch.setattr(integrity, "run_suite", suite)
    given = StrategyPass(
        _in_process(mount, cheap, IS_MONDAYS), ((IS_MONDAYS[0], DecisionStats(0.2, 0.3, 0)),), ()
    )
    report = run_integrity(cheap, mount, mode="full", worker=plain, is_pass=given)
    assert report.passed and report.cpu_seconds_max == 7.5


def test_a_given_pass_must_time_only_is_decisions(mount, plain, cheap) -> None:
    stream = _in_process(mount, cheap, IS_MONDAYS)
    later = (IS_END, DecisionStats(9.0, 9.0, 0))  # a holdout decision's stats
    with pytest.raises(ValueError, match="IS Mondays"):
        run_integrity(
            cheap, mount, mode="quick", worker=plain, is_pass=StrategyPass(stream, (later,), ())
        )


def test_a_pass_cut_at_the_is_end_keeps_only_is_weeks_and_stats() -> None:
    weeks = tuple(WeekBook(t0, "invalid", None, "") for t0 in [*IS_MONDAYS[-2:], IS_END])
    stats = tuple(
        (week.decision_time, DecisionStats(float(i), 0.0, 0)) for i, week in enumerate(weeks)
    )
    run = StrategyPass(BookStream(weeks), stats, (7,))
    cut = run.before(IS_END)
    assert [week.decision_time for week in cut.stream.weeks] == IS_MONDAYS[-2:]
    assert cut.cpu_seconds_max == 1.0 and run.cpu_seconds_max == 2.0
    assert cut.landlock == (7,)
    assert math.isnan(StrategyPass(BookStream(()), (), ()).cpu_seconds_max)


def test_strategy_pass_reports_each_worker_start(mount, plain, cheap) -> None:
    run = strategy_pass(cheap, mount, IS_MONDAYS[:3], worker=plain)
    assert [week.status for week in run.stream.weeks] == ["valid"] * 3
    assert len(run.landlock) == 1  # one worker came up
    assert [t0 for t0, _ in run.decisions] == IS_MONDAYS[:3]  # the broker's DecisionStats
    assert all(stats.cpu_seconds >= 0.0 and stats.wall_seconds > 0.0 for _, stats in run.decisions)


def test_an_on_up_hook_can_stop_a_pass(mount, plain, cheap) -> None:
    seen = []

    class StopError(Exception):
        pass

    def refuse(report) -> None:
        seen.append(report["landlock"])
        raise StopError

    with pytest.raises(StopError):
        strategy_pass(cheap, mount, IS_MONDAYS[:3], worker=plain, on_up=refuse)
    assert len(seen) == 1  # the first worker, before any decision


def test_asset_names_are_base_assets_exposed_by_the_end_of_is(generation_root, mount) -> None:
    generation = CausalStore.open(generation_root)
    names = asset_names(mount)
    assert names == asset_names(generation)  # the kit's mount and the sealed generation agree
    assert {"BTC", "ETH"} <= names
    assert not any(name.endswith("USDT") for name in names)


def test_the_report_is_strict_json() -> None:
    report = IntegrityReport(
        passed=False,
        source_findings=(),
        invalid_weeks=("2021-04-05T00:00:00+00:00",),
        checks=(),
        cpu_seconds_max=math.nan,
        detail="unmeasured",
    )
    body = report.as_dict()
    assert body["cpu_seconds_max"] is None
    json.dumps(body, allow_nan=False)


# --------------------------------------------------------------------------------------------------
# the kit closure (ruling R-KIT-INTEGRITY)

PACKAGE = "crypto_trade.tournament.v8"
# Task 22's organizer-only modules: the kit closure must never reach them.
ORGANIZER_ONLY = (
    "official",
    "runtime",
    "jail",
    "journal",
    "registry",
    "evaluate",
    "publish",
    "rank",
    "decide",
    "activation",
    "activation_check",
    "freeze",
    "sealed",
    "holdout_table",
    "catchup",
    "desk",
    "acquire",
)


def _module_path(module: str) -> Path:
    base = SRC.joinpath(*module.split("."))
    return base / "__init__.py" if base.is_dir() else base.with_suffix(".py")


def _imports(module: str) -> set[str]:
    """The ``crypto_trade.tournament.v8`` modules ``module`` imports, by its source."""

    path = _module_path(module)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parts, base] if base else parts)
            found.add(base)
            for alias in node.names:  # ``from package import module``
                candidate = f"{base}.{alias.name}"
                if _module_path(candidate).exists():
                    found.add(candidate)
    return {name for name in found if name == PACKAGE or name.startswith(PACKAGE + ".")}


def _closure(module: str) -> set[str]:
    seen: set[str] = set()
    stack = [module]
    while stack:
        current = stack.pop()
        if current in seen or not _module_path(current).exists():
            continue
        seen.add(current)
        stack.extend(_imports(current))
    return seen


@pytest.mark.parametrize("module", ["integrity", "simulation"])
def test_the_kit_modules_never_import_official(module) -> None:
    closure = _closure(f"{PACKAGE}.{module}")
    assert {f"{PACKAGE}.{module}", f"{PACKAGE}.engine", f"{PACKAGE}.store"} <= closure
    assert f"{PACKAGE}.official" not in closure
    reached = sorted(name for name in ORGANIZER_ONLY if f"{PACKAGE}.{name}" in closure)
    assert reached == [], f"{module} reaches organizer-only modules {reached}"


def test_the_closure_walk_sees_a_direct_import() -> None:
    # The walk itself must work: official imports integrity and simulation.
    closure = _closure(f"{PACKAGE}.official")
    assert {f"{PACKAGE}.integrity", f"{PACKAGE}.simulation"} <= closure
