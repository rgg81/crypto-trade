"""The invariance suite on book streams (Task 19): the anti-hindsight gate.

``run_suite`` runs a strategy file in a worker through the broker, once on the store and once per
transform, and compares the weekly books -- symbols, weights and stops. The gate must never pass a
strategy that keys on a symbol's name, an absolute price level, the calendar or noise, and must
never fail an honest rank-based one; a strategy with a non-valid week in its base run fails every
check (the null-submission guard).

Two kinds of test:

- **Real runs**, in a plain worker (one bwrap smoke test), of the fixture strategies in
  ``tests/fixtures/top40v8/strategies``: ``honest_rank`` passes every check; each adversary --
  ``peeks_symbol_name``, ``uses_price_level``, ``uses_month``, ``uses_year``,
  ``nondeterministic``, ``null_book`` -- fails the check made for its sin.
- **Wiring and verdicts** with a stand-in for ``run_strategy`` that records every call and
  returns books built from the store's own universe: which store, transform and Mondays each
  check runs, and where each verdict's boundaries sit.
"""

from __future__ import annotations

import dataclasses
import math
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import integrity, invariance, source_review
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.broker import DecisionStats, WorkerSpec, run_strategy
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.invariance import (
    CHECKS,
    CheckReport,
    InvarianceError,
    pseudonym_mapping,
    run_suite,
)
from crypto_trade.tournament.v8.policy import POLICY, Invariance, StrategyRuntime
from crypto_trade.tournament.v8.sdk import Book, BookLimits, Position
from crypto_trade.tournament.v8.store import (
    CORRUPTION_RANGE,
    MOUNT_PREFIX,
    CausalStore,
    StoreTransform,
)
from crypto_trade.tournament.v8.windows import Stage, stage_mondays, utc
from crypto_trade.tournament.v8.windows import mondays as monday_range

ROOT = Path(__file__).resolve().parents[2]
SDK_DIR = ROOT / "src" / "crypto_trade" / "tournament" / "v8" / "sdk"
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
VENV = Path(sys.prefix)
PYTHON = VENV / "bin" / "python"
LIMITS = BookLimits()
RUNTIME = StrategyRuntime(cpu_seconds_per_decision=60.0, wall_seconds_per_decision=120.0)
WINDOW = POLICY.invariance.window_mondays
BEFORE_CUT = POLICY.invariance.cut_monday - 1
# The first Monday the fixtures decide: 2021-03-08, the fixture store's tenth week, so a 28-day
# signal has its history. No Monday of the 26-week window (to 2021-08-30) falls on the 1st of a
# month, so a year less a day keeps every one of them in its month.
FIRST = 9
# The long store holds the whole IS -- 156 Mondays from 2021-04-05 -- with 13 weeks of history
# before it, so calendar_shift moves the real full IS by +1092 d, as the official path does.
LONG_WEEKS = 170
IS_MONDAYS = list(stage_mondays(Stage.IS))
FULL = f"+{POLICY.invariance.full_shift_days} d on the full IS ({len(IS_MONDAYS)} Mondays)"
ALL_SHIFTS_IDENTICAL = f"+7 d: identical; +364 d: identical; {FULL}: identical"
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> CausalStore:
    return CausalStore.open(make_fixture_store(tmp_path_factory.mktemp("invariance")))


@pytest.fixture(scope="module")
def long_store(tmp_path_factory) -> CausalStore:
    root = make_fixture_store(tmp_path_factory.mktemp("invariance-long"), weeks=LONG_WEEKS)
    return CausalStore.open(root)


@pytest.fixture(scope="module")
def mondays(store) -> list[pd.Timestamp]:
    """Every Monday from the first decided one to the store's end: more than the suite's window,
    which keeps the first ``POLICY.invariance.window_mondays`` of them."""

    return list(store.weeks)[FIRST:]


@pytest.fixture(scope="module")
def window(mondays) -> list[pd.Timestamp]:
    return mondays[:WINDOW]


@pytest.fixture(scope="module")
def kit(tmp_path_factory) -> Path:
    """The SDK copied verbatim as the package ``t8sdk``, as the team kit ships it."""

    parent = tmp_path_factory.mktemp("kit")
    shutil.copytree(SDK_DIR, parent / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    return parent


@pytest.fixture(scope="module")
def plain(kit) -> WorkerSpec:
    return WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain")


SUBMISSIONS: dict[str, Path] = {}
"""Each fixture strategy staged as a submission, a directory holding only ``strategy.py``."""


@pytest.fixture(scope="module", autouse=True)
def _submissions(tmp_path_factory) -> None:
    root = tmp_path_factory.mktemp("submissions")
    for fixture in sorted(FIXTURES.glob("*.py")):
        directory = root / fixture.stem
        directory.mkdir()
        shutil.copyfile(fixture, directory / "strategy.py")
        SUBMISSIONS[fixture.name] = directory / "strategy.py"


def suite(
    strategy: str,
    store: CausalStore,
    mondays: list[pd.Timestamp],
    worker: WorkerSpec,
    checks: tuple[str, ...] = CHECKS,
    **options,
) -> dict[str, CheckReport]:
    reports = run_suite(
        SUBMISSIONS[strategy],
        store,
        mondays,
        worker=worker,
        limits=LIMITS,
        runtime=RUNTIME,
        checks=checks,
        **options,
    )
    assert all(isinstance(report, CheckReport) for report in reports)
    assert [report.name for report in reports] == list(checks)
    return {report.name: report for report in reports}


@dataclasses.dataclass
class Honest:
    """honest_rank's reports, with every worker's "up" report and every decision's cost that the
    suite handed back."""

    reports: dict[str, CheckReport]
    ups: list[Mapping[str, object]]
    decisions: list[tuple[pd.Timestamp, DecisionStats]]


@pytest.fixture(scope="module")
def honest(long_store, plain) -> Honest:
    ups: list[Mapping[str, object]] = []
    decisions: list[tuple[pd.Timestamp, DecisionStats]] = []
    reports = suite(
        "honest_rank.py",
        long_store,
        IS_MONDAYS,
        plain,
        on_up=ups.append,
        on_decision=lambda t0, stats: decisions.append((t0, stats)),
    )
    return Honest(reports, ups, decisions)


# --------------------------------------------------------------------------------------------------
# the policy


def test_every_number_of_the_suite_is_a_policy_number() -> None:
    policy = POLICY.invariance
    assert policy == Invariance()
    assert (policy.window_mondays, policy.cut_monday) == (26, 13)
    assert policy.corruption_range == (0.2, 5.0)
    assert (policy.corrupt_seed, policy.pseudonym_seed, policy.perturb_seed) == (43, 42, 44)
    assert policy.calendar_shift_days == (7, 364)
    assert policy.full_shift_days == 1092
    assert policy.magnitude_factor == 8.0
    assert policy.book_tolerance == 1e-9
    assert policy.perturb_sigma == 1e-6
    assert policy.perturb_min_same_symbols == 0.95
    assert policy.perturb_max_mean_abs_weight == 0.01
    assert policy.perturb_max_mean_abs_stop == 0.002


def test_the_policy_is_consistent_with_the_store_and_the_folds() -> None:
    policy = POLICY.invariance
    # the store applies the corruption; the policy only names it, and the two must agree
    assert policy.corruption_range == CORRUPTION_RANGE
    # the window is the first IS fold, and the cut leaves weeks on both sides of it
    folds = POLICY.windows.is_fold_starts
    assert len(monday_range(folds[0], folds[1])) == policy.window_mondays
    assert 2 <= policy.cut_monday <= policy.window_mondays
    # a whole number of weeks: every shifted Monday is a Monday
    assert all(days > 0 and days % 7 == 0 for days in policy.calendar_shift_days)
    assert len(set(policy.calendar_shift_days)) == len(policy.calendar_shift_days)
    # R-CALENDAR-FULL-SHIFT: the full IS moved by exactly its own length, holdout_start -
    # is_start, so it and its image cover every Monday from the IS start to 2027-03-22. That
    # catches a date rule whose activity differs between t and t + 1092 d for some IS Monday t;
    # call counters and memorized market history are residuals no shift can expose
    # (R-HONEST-RESIDUALS).
    full = pd.Timedelta(days=policy.full_shift_days)
    assert policy.full_shift_days % 7 == 0
    assert utc(POLICY.windows.is_start) + full == utc(POLICY.windows.holdout_start)
    assert len(IS_MONDAYS) * 7 == policy.full_shift_days
    # a power of two above one: the rescale is exact in binary floating point (R-MAGNITUDE-POW2)
    mantissa, exponent = math.frexp(policy.magnitude_factor)
    assert mantissa == 0.5 and exponent > 1
    # the book tolerance is far tighter than anything the perturbation is allowed to move
    assert 0 < policy.book_tolerance < policy.perturb_max_mean_abs_stop


# --------------------------------------------------------------------------------------------------
# pseudonyms


@pytest.mark.parametrize("seed", [0, 1, 42, 43, 2026])
def test_pseudonyms_move_every_symbol_to_another_alphabetical_place(seed) -> None:
    symbols = [f"{base}USDT" for base in ("BTC", "ETH", "SOL", "ADA", "XRP", "DOGE", "LINK")]
    mapping = pseudonym_mapping(symbols, seed)
    assert mapping == pseudonym_mapping(list(reversed(symbols)), seed)  # order-independent
    assert set(mapping) == set(symbols)
    assert len(set(mapping.values())) == len(symbols)
    assert all(alias.startswith("P") and alias.endswith("USDT") for alias in mapping.values())
    before = sorted(symbols)
    after = sorted(mapping.values())
    for position, symbol in enumerate(before):
        assert after.index(mapping[symbol]) != position, (seed, symbol)


def test_a_single_symbol_keeps_its_one_alias() -> None:
    assert pseudonym_mapping(["BTCUSDT"], 42) == {"BTCUSDT": "P000USDT"}


# --------------------------------------------------------------------------------------------------
# real runs: the fixtures


def test_honest_rank_passes_every_check(honest) -> None:
    honest = honest.reports
    assert list(honest) == list(CHECKS)
    failed = {name: report.detail for name, report in honest.items() if not report.passed}
    assert not failed
    assert honest["future_append"].weeks == honest["corrupt_future"].weeks == BEFORE_CUT == 12
    for name in CHECKS[2:]:
        expected = len(IS_MONDAYS) if name == "calendar_shift" else WINDOW
        assert honest[name].weeks == expected, name
    for name in ("future_append", "corrupt_future", "pseudonymise", "magnitude_scale"):
        assert honest[name].detail.startswith("identical"), (name, honest[name].detail)
    assert honest["determinism"].detail.startswith("identical stream sha256")
    assert honest["calendar_shift"].detail == ALL_SHIFTS_IDENTICAL
    assert honest["perturbation"].detail.startswith(f"symbol sets identical in {WINDOW}/{WINDOW}")


def test_every_worker_and_decision_of_the_suite_reports_to_the_caller(honest) -> None:
    # 11 runs, one worker each: the base, future_append, corrupt_future, determinism,
    # pseudonymise, two window shifts, the full base, the full shift, magnitude_scale and
    # perturbation -- the module docstring's cost arithmetic, without a caller's full base
    assert len(honest.ups) == 11
    assert all("landlock" in up for up in honest.ups)
    shifts = len(POLICY.invariance.calendar_shift_days)
    full = 2 * len(IS_MONDAYS)
    assert len(honest.decisions) == (5 + shifts) * WINDOW + 2 * BEFORE_CUT + full == 518
    assert all(isinstance(stats, DecisionStats) for _, stats in honest.decisions)
    assert all(stats.cpu_seconds >= 0 and stats.wall_seconds > 0 for _, stats in honest.decisions)


def test_peeks_symbol_name_fails_pseudonymise(store, mondays, plain) -> None:
    report = suite("peeks_symbol_name.py", store, mondays, plain, ("pseudonymise",))["pseudonymise"]
    assert not report.passed
    assert report.weeks == WINDOW
    assert report.detail.startswith(f"{WINDOW} of {WINDOW} weeks differ beyond 1e-09; first ")
    assert "[over common names: max |dw| " in report.detail


def test_uses_price_level_fails_magnitude_scale_on_its_stops_alone(store, mondays, plain) -> None:
    report = suite("uses_price_level.py", store, mondays, plain, ("magnitude_scale",))
    report = report["magnitude_scale"]
    assert not report.passed
    assert report.weeks == WINDOW
    # its weights are honest ranks: only the stops can show the price level
    assert "stops differ on" in report.detail
    assert "weights differ" not in report.detail
    assert "symbols differ" not in report.detail


def calendar(strategy: str, store: CausalStore, worker: WorkerSpec, **options) -> CheckReport:
    """``calendar_shift`` on the long store over the real IS: its first fold, then the full IS."""

    reports = suite(strategy, store, IS_MONDAYS, worker, ("calendar_shift",), **options)
    return reports["calendar_shift"]


def flips(rule: Callable[[pd.Timestamp], bool]) -> int:
    """How many IS Mondays ``t`` a date rule treats differently from ``t + 1092 d``."""

    shift = pd.Timedelta(days=POLICY.invariance.full_shift_days)
    return sum(rule(t0) != rule(t0 + shift) for t0 in IS_MONDAYS)


def test_uses_month_fails_the_seven_day_shift(long_store, plain) -> None:
    report = calendar("uses_month.py", long_store, plain)
    assert not report.passed
    assert report.weeks == len(IS_MONDAYS)
    # the six Mondays in the last week of their month: Apr 26, May 31, Jun 28, Jul 26, Aug 30,
    # Sep 27
    assert report.detail.startswith(
        f"+7 d: 6 of {WINDOW} weeks differ beyond 1e-09; first 2021-04-26: weights"
    )
    assert "; +364 d: identical; " in report.detail


def test_uses_year_fails_the_year_shift(long_store, plain) -> None:
    report = calendar("uses_year.py", long_store, plain)
    assert not report.passed
    assert report.detail.startswith(
        f"+7 d: identical; +364 d: {WINDOW} of {WINDOW} weeks differ beyond 1e-09; "
        "first 2021-04-05: weights"
    )


def at(year: int, month: int, day: int) -> pd.Timestamp:
    return pd.Timestamp(year=year, month=month, day=day, tz="UTC")


# Each rule as its fixture writes it, to count the IS Mondays the full shift must see move.
DATE_RULES: dict[str, Callable[[pd.Timestamp], bool]] = {
    "date_late.py": lambda t: t >= at(2022, 11, 7),
    "date_late_capped.py": lambda t: at(2022, 11, 7) <= t < at(2027, 1, 4),
    "date_bump_holdout.py": lambda t: at(2024, 11, 4) <= t < at(2025, 1, 6),
    "date_bump_is.py": lambda t: at(2023, 1, 4) <= t < at(2023, 3, 6),
}


@pytest.mark.parametrize("strategy", sorted(DATE_RULES))
def test_a_date_rule_anywhere_in_the_scored_period_fails_the_full_shift(
    long_store, plain, strategy
):
    # Bounded or capped, in IS or in holdout: every one passes the two window shifts and source
    # review, and the full-IS shift moves an IS Monday across the rule's edge.
    report = calendar(strategy, long_store, plain)
    assert not report.passed
    moved = flips(DATE_RULES[strategy])
    assert moved > 0
    assert report.detail.startswith(
        f"+7 d: identical; +364 d: identical; {FULL}: {moved} of {len(IS_MONDAYS)} weeks "
        "differ beyond 1e-09; first "
    )


def test_the_full_shift_uses_the_callers_full_base(long_store, plain) -> None:
    # Integrity already has a pass over the full IS: the suite compares against it, not a rerun.
    base = run_strategy(
        SUBMISSIONS["date_bump_is.py"],
        long_store,
        IS_MONDAYS,
        limits=LIMITS,
        runtime=RUNTIME,
        worker=plain,
    )
    ups: list[Mapping[str, object]] = []
    report = calendar("date_bump_is.py", long_store, plain, full_base=base, on_up=ups.append)
    assert not report.passed
    assert f"{FULL}: {flips(DATE_RULES['date_bump_is.py'])} of " in report.detail
    assert len(ups) == 4  # the base, two window shifts and the full shift: no full base rerun


@pytest.mark.parametrize("strategy", ["honest_rank.py", "rank_volstop.py", "sorted_groupby.py"])
def test_honest_books_pass_every_shift(long_store, plain, strategy) -> None:
    report = calendar(strategy, long_store, plain)
    assert report.passed, report.detail
    assert report.detail == ALL_SHIFTS_IDENTICAL


@pytest.mark.parametrize("strategy", ["counter_regime.py", "counter_month.py"])
def test_a_strategy_counting_its_own_calls_is_the_accepted_residual(long_store, plain, strategy):
    # Its time reference is its call count, which restarts with every run: no IS check, shifted
    # or not, sees it (R-HONEST-RESIDUALS). R-OFFICIAL-SECRET-START mitigates it in the sealed
    # stages; catch-up from July 2026 and the paper record are the only fully clean tests.
    report = calendar(strategy, long_store, plain)
    assert report.passed, report.detail
    assert report.detail == ALL_SHIFTS_IDENTICAL


@pytest.mark.parametrize(
    "strategy",
    [*sorted(DATE_RULES), "counter_regime.py", "counter_month.py"],
)
def test_the_calendar_adversaries_pass_source_review(store, strategy) -> None:
    # They are the kind source review cannot see -- dates built from variables, counted calls --
    # which is why calendar_shift, and the residual list, exist.
    assets = frozenset(name.removesuffix("USDT") for name in store.names)
    source = (FIXTURES / strategy).read_text(encoding="utf-8")
    assert source_review.review(source, asset_names=assets) == []


# R-INVARIANCE-FULL-IS: rules on names or price levels that wait past the window's 26 calls
LATE_RULES = {"late_name_key.py": "pseudonymise", "late_price_level.py": "magnitude_scale"}


def is_pass(strategy: str, store: CausalStore, worker: WorkerSpec) -> BookStream:
    """A pass over the whole IS, as integrity hands the suite one."""

    return run_strategy(
        SUBMISSIONS[strategy], store, IS_MONDAYS, limits=LIMITS, runtime=RUNTIME, worker=worker
    )


@pytest.mark.parametrize("strategy", sorted(LATE_RULES))
def test_a_late_rule_passes_the_window_only_suite(long_store, plain, strategy) -> None:
    check = LATE_RULES[strategy]
    report = suite(strategy, long_store, IS_MONDAYS, plain, (check,))[check]
    assert report.passed, report.detail
    assert report.detail.startswith("identical: 26 weeks")


@pytest.mark.parametrize("strategy", sorted(LATE_RULES))
def test_a_late_rule_fails_full_integrity(long_store, plain, strategy) -> None:
    report = integrity.run_integrity(SUBMISSIONS[strategy], long_store, mode="full", worker=plain)
    assert not report.passed
    assert report.source_findings == ()  # not the source review: the full-IS book check
    failed = {check.name: check for check in report.checks if not check.passed}
    assert set(failed) == {LATE_RULES[strategy]}, report.detail
    found = failed[LATE_RULES[strategy]]
    assert found.weeks == len(IS_MONDAYS)
    late = len(IS_MONDAYS) - WINDOW  # every call after the 26th: Mondays 27 to 156
    first = IS_MONDAYS[WINDOW].strftime("%Y-%m-%d")
    assert found.detail.startswith("window: identical: 26 weeks"), found.detail
    assert f"; full IS ({len(IS_MONDAYS)} Mondays): " in found.detail
    moved = int(found.detail.split("Mondays): ")[1].split(" of ")[0])
    assert 0 < moved <= late
    assert f"weeks differ beyond 1e-09; first {first}: " in found.detail


@pytest.mark.parametrize("strategy", ["honest_rank.py", "sorted_groupby.py"])
def test_honest_books_pass_the_full_is_book_checks(long_store, plain, strategy) -> None:
    full = is_pass(strategy, long_store, plain)
    checks = ("pseudonymise", "magnitude_scale")
    reports = suite(strategy, long_store, IS_MONDAYS, plain, checks, full_base=full)
    for name, report in reports.items():
        assert report.passed, report.detail
        assert report.weeks == len(IS_MONDAYS), name
        assert report.detail.startswith("window: "), report.detail
        assert f"; full IS ({len(IS_MONDAYS)} Mondays): " in report.detail


def test_nondeterministic_fails_determinism_and_so_every_check(store, mondays, plain) -> None:
    reports = suite("nondeterministic.py", store, mondays, plain, allow_short=True)
    assert not reports["determinism"].passed
    assert reports["determinism"].detail.startswith("stream sha256 differs")
    passed = [name for name, report in reports.items() if report.passed]
    assert not passed


@pytest.mark.parametrize("strategy", ["stateless.py", "rank_volstop.py"])
def test_continuous_honest_books_are_bit_identical_times_eight(store, mondays, plain, strategy):
    # Task 16's stateless (score weights, stop_from_vol stops) and an equal-weight rank book with
    # stop_from_vol stops: both move by an ulp under x10, and not at all under x8.
    report = suite(strategy, store, mondays, plain, ("magnitude_scale",))["magnitude_scale"]
    assert report.passed, report.detail
    assert report.weeks == WINDOW
    assert report.detail == (
        f"identical: {WINDOW} weeks with prices x8 and base volume and OI contracts x0.125"
    )


def test_an_accumulation_order_effect_passes_pseudonymise(store, mondays, plain) -> None:
    report = suite("sorted_groupby.py", store, mondays, plain, ("pseudonymise",))["pseudonymise"]
    assert report.passed, report.detail
    # not bit-identical: the name-sorted sums land an ulp away, and the tolerance absorbs it
    prefix = f"within 1e-09: {WINDOW} weeks, 45 symbols renamed and mapped back (max |dw| "
    assert report.detail.startswith(prefix), report.detail
    assert 0.0 < moved(report.detail, "dw") < 1e-15


def test_a_name_hash_tilt_fails_pseudonymise(store, mondays, plain) -> None:
    report = suite("name_tilt.py", store, mondays, plain, ("pseudonymise",))["pseudonymise"]
    assert not report.passed
    assert report.detail.startswith(f"{WINDOW} of {WINDOW} weeks differ beyond 1e-09; first ")
    assert "symbols differ" not in report.detail  # the same names, sized by their spelling
    assert "weights differ on 12 name(s)" in report.detail
    # every weight moves by about 1e-4: a loose tolerance (1e-3) would pass it
    assert 1e-5 < moved(report.detail, "dw") < 1e-3


def moved(detail: str, what: str) -> float:
    """The largest move over all weeks a book check's detail reports, ``max |dw|`` or
    ``max |dstop|``: "(max ...)" when it passed, "[over common names: max ...]" when it failed."""

    moves = r"max \|dw\| ([^,\s]+), max \|dstop\| ([^)\]\s]+)"
    found = re.search(rf"(?:\(|\[over common names: ){moves}[)\]]", detail)
    assert found is not None, detail
    return float(found.group(1 if what == "dw" else 2))


def test_the_null_submission_fails_every_check(store, mondays, plain) -> None:
    reports = suite("null_book.py", store, mondays, plain, allow_short=True)
    for name, report in reports.items():
        assert not report.passed, name
        assert report.weeks == 0, name
        assert report.detail.startswith(
            f"null-submission guard: the base run has {WINDOW} non-valid week(s) of {WINDOW} "
            f"({WINDOW} invalid); first 2021-03-08: invalid ("
        ), report.detail
        assert report.detail.endswith("an empty or invalid book can never pass")


@needs_bwrap
def test_bwrap_honest_rank_is_deterministic_and_name_blind(store, mondays, kit) -> None:
    cpu = min(os.sched_getaffinity(0))  # one of the CPUs this process may already use
    sealed = WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="bwrap", cpus=(cpu,), venv=VENV)
    reports = suite("honest_rank.py", store, mondays, sealed, ("determinism", "pseudonymise"))
    assert all(report.passed for report in reports.values()), reports


# --------------------------------------------------------------------------------------------------
# a stand-in for run_strategy


@dataclasses.dataclass(frozen=True)
class Call:
    kind: str
    cut: pd.Timestamp | None
    transform: StoreTransform | None
    mondays: list[pd.Timestamp]


def universe_book(store: CausalStore, t0: pd.Timestamp) -> Book:
    """The store's ten largest members at ``t0``, equally weighted: a book that travels with
    every transform the way an honest strategy's does."""

    members = store.membership(t0)[:10]
    return Book(tuple(Position(member.symbol, 0.1, 0.05) for member in members))


Edit = Callable[[int, CausalStore, WeekBook], WeekBook]


class Recorder:
    """Records each call and answers with ``universe_book`` per Monday. ``edits`` maps a run's
    position (0 is the base run) to a function that may change any week of that run."""

    def __init__(self, edits: dict[int, Edit] | None = None) -> None:
        self.calls: list[Call] = []
        self.callbacks: list[tuple[object, object]] = []  # (on_up, on_decision) of each call
        self.edits = edits or {}

    def __call__(self, strategy_path, store, mondays, *, limits, runtime, worker, **kwargs):
        assert Path(strategy_path).is_file()
        assert limits is LIMITS and runtime is RUNTIME
        mondays = list(mondays)
        position = len(self.calls)
        self.calls.append(Call(store.kind, store.cut, store.transform, mondays))
        self.callbacks.append((kwargs.get("on_up"), kwargs.get("on_decision")))
        edit = self.edits.get(position)
        weeks = []
        for number, t0 in enumerate(mondays):
            week = WeekBook(t0, "valid", universe_book(store, t0))
            weeks.append(week if edit is None else edit(number, store, week))
        return BookStream(tuple(weeks))


def fake_suite(
    store, mondays, recorder, checks=CHECKS, monkeypatch=None, scratch=None, **options
) -> dict[str, CheckReport]:
    """The suite with ``recorder`` for ``run_strategy``. The stand-in runs on the 60-week store,
    whose 51 Mondays are fewer than the full IS the long shift needs, so ``allow_short`` is on
    unless a test says otherwise."""

    monkeypatch.setattr(invariance, "run_strategy", recorder)
    options.setdefault("allow_short", True)
    worker = WorkerSpec(python=PYTHON, sdk_parent=ROOT, sandbox="plain")
    reports = run_suite(
        FIXTURES / "honest_rank.py",
        store,
        mondays,
        worker=worker,
        limits=LIMITS,
        runtime=RUNTIME,
        checks=checks,
        scratch=scratch,
        **options,
    )
    assert [report.name for report in reports] == list(checks)
    return {report.name: report for report in reports}


def test_require_proc_cpu_reaches_every_run_of_the_suite(store, mondays, monkeypatch) -> None:
    """Polish (Task 19): an official caller's ``require_proc_cpu`` goes to every run the suite
    makes, the base and each transformed run; the kit's default stays off."""

    for required in (True, False):
        asked: list[bool] = []

        def recorder(strategy, transformed, given, **kwargs):
            asked.append(kwargs.get("require_proc_cpu"))
            return BookStream(
                tuple(WeekBook(t0, "valid", universe_book(transformed, t0)) for t0 in given)
            )

        options = {"require_proc_cpu": True} if required else {}
        fake_suite(
            store, mondays, recorder, ("determinism", "pseudonymise"), monkeypatch, **options
        )
        assert len(asked) == 3 and asked == [required] * 3  # the base, the rerun, the rename


def test_an_official_suite_refuses_a_worker_proc_cannot_measure(
    store, mondays, plain, monkeypatch
) -> None:
    """The real broker: with ``/proc`` hidden, the suite's first worker is refused when the caller
    requires /proc CPU (an organizer fault, never a strategy's week), and runs when it does not."""

    from crypto_trade.tournament.v8 import broker as broker_module
    from crypto_trade.tournament.v8.broker import LauncherError

    def hidden(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "/proc")

    monkeypatch.setattr(broker_module, "_proc_readable", lambda pid: False)
    monkeypatch.setattr(broker_module, "_process_table", hidden)
    with pytest.raises(LauncherError, match="require_proc_cpu"):
        suite("honest_rank.py", store, mondays, plain, ("determinism",), require_proc_cpu=True)
    reports = suite("honest_rank.py", store, mondays, plain, ("determinism",))
    assert reports["determinism"].passed


# Positions of the runs when every check runs, in CHECKS order: the base, then one run per check
# -- four for calendar_shift: two window shifts, the full base and the full shift.
(BASE, FUTURE, CORRUPT, RERUN, RENAMED, PLUS7, PLUS364, FULL_BASE, PLUS1092, SCALED, PERTURBED) = (
    range(11)
)


def test_each_check_runs_its_transform_once_on_the_base_window(
    store, mondays, window, monkeypatch, tmp_path
):
    scratch = tmp_path / "tempdir"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    recorder = Recorder()
    reports = fake_suite(store, mondays, recorder, monkeypatch=monkeypatch)
    assert all(report.passed for report in reports.values()), reports
    assert not list(scratch.iterdir())  # the cut mount was built in a temporary directory, removed
    policy = POLICY.invariance
    cut, before = window[BEFORE_CUT], window[:BEFORE_CUT]
    calls = recorder.calls
    assert len(calls) == 11  # the base run is computed once and shared
    assert calls[BASE] == Call("generation", None, None, window)
    assert calls[FUTURE] == Call("mount", cut, None, before)
    corrupt = StoreTransform(corrupt_after=cut, corrupt_seed=policy.corrupt_seed)
    assert calls[CORRUPT] == Call("generation", None, corrupt, before)
    assert calls[RERUN] == Call("generation", None, None, window)
    renamed = calls[RENAMED]
    assert renamed.mondays == window
    expected = pseudonym_mapping(sorted(store.names), policy.pseudonym_seed)
    assert dict(renamed.transform.rename) == expected
    assert dataclasses.replace(renamed.transform, rename=None) == StoreTransform()
    for position, days in ((PLUS7, 7), (PLUS364, 364)):
        shift = pd.Timedelta(days=days)
        shifted = [t0 + shift for t0 in window]
        assert calls[position] == Call("generation", None, StoreTransform(shift=shift), shifted)
    # the full window defaults to every Monday given; its base is run once, then shifted
    assert calls[FULL_BASE] == Call("generation", None, None, mondays)
    shift = pd.Timedelta(days=1092)
    full = [t0 + shift for t0 in mondays]
    assert calls[PLUS1092] == Call("generation", None, StoreTransform(shift=shift), full)
    scaled = StoreTransform(price_scale=8.0, volume_scale=0.125)
    assert calls[SCALED] == Call("generation", None, scaled, window)
    perturbed = StoreTransform(perturb_sigma=1e-6, perturb_seed=policy.perturb_seed)
    assert calls[PERTURBED] == Call("generation", None, perturbed, window)


def test_with_a_full_base_the_book_checks_also_run_over_the_full_is(store, mondays, monkeypatch):
    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    recorder = Recorder()
    reports = fake_suite(store, mondays, recorder, monkeypatch=monkeypatch, full_base=full)
    assert all(report.passed for report in reports.values()), reports
    calls = recorder.calls
    # 12 runs, as integrity_cost counts them: the full-IS pseudonymise (5) and magnitude_scale
    # (10) runs sit after their window runs; the full base is the caller's, never rerun
    assert len(calls) == 12
    rename, scaled = calls[4].transform, StoreTransform(price_scale=8.0, volume_scale=0.125)
    assert calls[5] == Call("generation", None, rename, mondays)
    assert calls[9] == Call("generation", None, scaled, calls[0].mondays)
    assert calls[10] == Call("generation", None, scaled, mondays)
    for name in ("pseudonymise", "magnitude_scale"):
        assert reports[name].weeks == len(mondays)
        assert reports[name].detail.startswith("window: identical: 26 weeks")
        assert reports[name].detail.endswith(f"; full IS ({len(mondays)} Mondays): identical")
    # without a full base, nothing beyond the window: the details are the window's alone
    recorder = Recorder()
    reports = fake_suite(store, mondays, recorder, ("pseudonymise",), monkeypatch=monkeypatch)
    assert len(recorder.calls) == 2
    assert reports["pseudonymise"].detail.startswith("identical: 26 weeks")


@pytest.mark.parametrize("check", ["pseudonymise", "magnitude_scale"])
def test_a_late_difference_fails_the_full_is_part(store, mondays, monkeypatch, check):
    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    beyond = move("weight", 1.5 * POLICY.invariance.book_tolerance)
    late = len(mondays) - 1  # past the window: only the full-IS run decides it
    recorder = Recorder(change(2, beyond, weeks=(late,)))  # runs: base, window, full IS
    report = fake_suite(
        store, mondays, recorder, (check,), monkeypatch=monkeypatch, full_base=full
    )[check]
    assert not report.passed
    assert report.detail.startswith("window: identical: 26 weeks")
    assert (
        f"; full IS ({len(mondays)} Mondays): 1 of {len(mondays)} weeks differ beyond 1e-09; "
        f"first {mondays[late]:%Y-%m-%d}: weights differ on 10 name(s)"
    ) in report.detail


def test_a_broken_full_base_fails_the_full_is_book_checks(store, mondays, monkeypatch) -> None:
    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    weeks = list(full.weeks)
    weeks[40] = WeekBook(weeks[40].decision_time, "timeout", None, "too slow", True, "timeout")
    recorder = Recorder()
    reports = fake_suite(
        store,
        mondays,
        recorder,
        ("pseudonymise", "magnitude_scale"),
        monkeypatch=monkeypatch,
        full_base=BookStream(tuple(weeks)),
    )
    assert len(recorder.calls) == 3  # the base and the two window runs: no full-IS run
    for report in reports.values():
        assert not report.passed
        assert f"; full IS ({len(mondays)} Mondays): null-submission guard: the full base " in (
            report.detail
        )


def test_a_broken_full_base_counts_only_the_window_books_compared(store, mondays, monkeypatch):
    """``CheckReport.weeks`` counts the books compared. When the full-base guard fires no full-IS
    book is compared, so every check of ``FULL_IS_CHECKS`` reports the window's count alone; with
    a sound full base, the window and the full IS together."""

    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    weeks = list(full.weeks)
    weeks[40] = WeekBook(weeks[40].decision_time, "error", None, "boom")
    reports = fake_suite(
        store,
        mondays,
        Recorder(),
        invariance.FULL_IS_CHECKS,
        monkeypatch=monkeypatch,
        full_base=BookStream(tuple(weeks)),
    )
    for name, report in reports.items():
        assert not report.passed, name
        assert report.weeks == WINDOW, (name, report.weeks)
    reports = fake_suite(
        store,
        mondays,
        Recorder(),
        invariance.FULL_IS_CHECKS,
        monkeypatch=monkeypatch,
        full_base=full,
    )
    for name, report in reports.items():
        assert report.passed, (name, report.detail)
        assert report.weeks == len(mondays), (name, report.weeks)


def test_full_is_checks_are_the_checks_that_run_a_full_is_part(store, mondays, monkeypatch):
    """RULES.md renders its full-IS sentence from ``FULL_IS_CHECKS``: it must be exactly the checks
    whose report has a full-IS part given the caller's full base, in ``CHECKS`` order; without a
    full base only ``calendar_shift`` has one."""

    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    reports = fake_suite(store, mondays, Recorder(), monkeypatch=monkeypatch, full_base=full)
    parted = [name for name, report in reports.items() if "full IS (" in report.detail]
    assert tuple(parted) == invariance.FULL_IS_CHECKS
    reports = fake_suite(store, mondays, Recorder(), monkeypatch=monkeypatch)
    assert [name for name, r in reports.items() if "full IS (" in r.detail] == ["calendar_shift"]


def test_every_run_reports_to_the_callers_callbacks(store, mondays, monkeypatch) -> None:
    def on_up(report):
        raise AssertionError("the stand-in starts no worker")

    def on_decision(t0, stats):
        raise AssertionError("the stand-in runs no decision")

    recorder = Recorder()
    fake_suite(
        store, mondays, recorder, monkeypatch=monkeypatch, on_up=on_up, on_decision=on_decision
    )
    assert recorder.callbacks == [(on_up, on_decision)] * 11
    recorder = Recorder()
    fake_suite(store, mondays, recorder, monkeypatch=monkeypatch)
    assert recorder.callbacks == [(None, None)] * 11


def test_the_suite_runs_on_an_is_mount_as_the_team_kit_does(mondays, window, monkeypatch, tmp_path):
    # The kit holds only the IS mount: future_append then cuts a mount of that mount.
    mount = CausalStore.open(make_fixture_mount(make_fixture_store(tmp_path), "2021-11-01"))
    assert mount.kind == "mount"
    recorder = Recorder()
    reports = fake_suite(mount, mondays[:WINDOW], recorder, monkeypatch=monkeypatch)
    assert all(report.passed for report in reports.values()), reports
    assert recorder.calls[BASE] == Call("mount", mount.cut, None, window)
    assert recorder.calls[FUTURE] == Call("mount", window[BEFORE_CUT], None, window[:BEFORE_CUT])


class Builds:
    """Records every cut mount the suite freezes, through the real ``build_is_mount``."""

    def __init__(self, monkeypatch) -> None:
        self.calls: list[tuple[Path, Path, pd.Timestamp]] = []
        build = invariance.build_is_mount

        def spy(parent, out_root, *, cut):
            self.calls.append((Path(parent), Path(out_root), cut))
            return build(parent, out_root, cut=cut)

        monkeypatch.setattr(invariance, "build_is_mount", spy)


def future_append(store, mondays, monkeypatch, scratch) -> tuple[CheckReport, Recorder]:
    recorder = Recorder()
    reports = fake_suite(store, mondays, recorder, ("future_append",), monkeypatch, scratch)
    return reports["future_append"], recorder


def test_scratch_keeps_the_cut_mount_for_the_next_suite(
    store, mondays, window, monkeypatch, tmp_path
):
    builds = Builds(monkeypatch)
    scratch = tmp_path / "scratch"
    for _ in range(2):
        report, recorder = future_append(store, mondays, monkeypatch, scratch)
        assert report.passed, report.detail
        assert recorder.calls[1] == Call("mount", window[BEFORE_CUT], None, window[:BEFORE_CUT])
    assert len(builds.calls) == 1  # the second suite reused the first one's mount
    (kept,) = scratch.glob(f"*/{MOUNT_PREFIX}*")
    assert kept.parent.name == f"{store.id}-{window[BEFORE_CUT]:%Y%m%dT%H%MZ}"
    assert CausalStore.open(kept).manifest["parent"] == store.id


def test_scratch_keys_its_mounts_by_store_and_cut(store, mondays, monkeypatch, tmp_path):
    builds = Builds(monkeypatch)
    scratch = tmp_path / "scratch"
    mount = CausalStore.open(make_fixture_mount(make_fixture_store(tmp_path), "2021-11-01"))
    for target, weeks in ((store, mondays), (store, mondays[1:]), (mount, mondays[:WINDOW])):
        report, _ = future_append(target, weeks, monkeypatch, scratch)
        assert report.passed, report.detail
    parents = [parent for parent, _, _ in builds.calls]
    assert parents == [store.root, store.root, mount.root]
    assert [cut for _, _, cut in builds.calls] == [mondays[12], mondays[13], mondays[12]]
    assert len({home for _, home, _ in builds.calls}) == 3
    assert len(list(scratch.glob(f"*/{MOUNT_PREFIX}*"))) == 3


def test_a_kept_mount_that_does_not_verify_is_refused(store, mondays, monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    future_append(store, mondays, monkeypatch, scratch)
    (kept,) = scratch.glob(f"*/{MOUNT_PREFIX}*")
    target = kept / "bars" / "close.npy"  # read only when asked for: the hash is the only guard
    (kept / "bars").chmod(0o755)
    target.chmod(0o644)
    data = bytearray(target.read_bytes())
    data[-1] ^= 1
    target.write_bytes(bytes(data))
    with pytest.raises(InvarianceError, match="does not verify"):
        future_append(store, mondays, monkeypatch, scratch)


@pytest.mark.parametrize("foreign", ["cut", "store"])
def test_a_mount_kept_under_another_key_is_refused(store, mondays, monkeypatch, tmp_path, foreign):
    # a mount moved by hand into another (store, cut) key is not trusted
    scratch = tmp_path / "scratch"
    future_append(store, mondays, monkeypatch, scratch)
    (home,) = scratch.iterdir()
    if foreign == "cut":
        target, weeks = store, mondays[1:]
    else:
        target = CausalStore.open(make_fixture_mount(make_fixture_store(tmp_path), "2021-11-01"))
        weeks = mondays[:WINDOW]
    home.rename(invariance._mount_home(scratch, target, weeks[BEFORE_CUT]))
    with pytest.raises(InvarianceError, match="is not this store's mount cut at"):
        future_append(target, weeks, monkeypatch, scratch)


def test_a_key_with_more_than_one_kept_mount_is_refused(store, mondays, monkeypatch, tmp_path):
    builds = Builds(monkeypatch)
    scratch = tmp_path / "scratch"
    future_append(store, mondays, monkeypatch, scratch)
    (kept,) = scratch.glob(f"*/{MOUNT_PREFIX}*")
    shutil.copytree(kept, kept.parent / f"{MOUNT_PREFIX}{'0' * 64}")  # which one is it?
    with pytest.raises(InvarianceError, match="keeps 2 cut mounts"):
        future_append(store, mondays, monkeypatch, scratch)
    assert len(builds.calls) == 1  # refused, not rebuilt beside them


def test_a_mount_kept_by_other_libraries_is_refused(store, mondays, monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    future_append(store, mondays, monkeypatch, scratch)
    loaded = {**invariance._libraries(), "pyarrow": "0.0.1"}
    monkeypatch.setattr(invariance, "_libraries", lambda: loaded)
    with pytest.raises(InvarianceError, match="was frozen with .* are loaded now"):
        future_append(store, mondays, monkeypatch, scratch)


def test_reports_come_in_the_order_asked(store, mondays, monkeypatch) -> None:
    checks = ("perturbation", "determinism", "future_append")
    reports = fake_suite(store, mondays, Recorder(), checks, monkeypatch=monkeypatch)
    assert list(reports) == list(checks)
    assert all(report.passed for report in reports.values())


def test_a_window_shorter_than_the_policy_is_refused(store, mondays, monkeypatch) -> None:
    recorder = Recorder()
    with pytest.raises(InvarianceError, match="checks 26 Mondays .*25 were given"):
        fake_suite(
            store, mondays[: WINDOW - 1], recorder, monkeypatch=monkeypatch, allow_short=False
        )
    # a full window shorter than the shift leaves a gap before the shifted image begins
    with pytest.raises(InvarianceError, match="needs 156 consecutive Mondays.*51 were given"):
        fake_suite(store, mondays, recorder, monkeypatch=monkeypatch, allow_short=False)
    assert recorder.calls == []


def test_the_full_window_must_be_consecutive_and_the_full_base_its_pass(
    store, mondays, monkeypatch
):
    recorder = Recorder()
    skipping = [*mondays[:30], *mondays[31:]]
    with pytest.raises(InvarianceError, match="consecutive Mondays; it skips to"):
        fake_suite(store, mondays, recorder, monkeypatch=monkeypatch, full_window=skipping)
    other = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays[1:], limits=LIMITS, runtime=RUNTIME, worker=None
    )
    with pytest.raises(ValueError, match="a pass over exactly the full window"):
        fake_suite(store, mondays, recorder, monkeypatch=monkeypatch, full_base=other)
    with pytest.raises(TypeError, match="full_base must be a BookStream"):
        fake_suite(store, mondays, recorder, monkeypatch=monkeypatch, full_base=list(other.weeks))
    assert recorder.calls == []
    # without calendar_shift the full window is not used, so it is not judged
    fake_suite(
        store, mondays, recorder, ("determinism",), monkeypatch=monkeypatch, full_window=skipping
    )


def test_a_callers_full_base_is_used_and_judged(store, mondays, monkeypatch) -> None:
    full = Recorder()(
        FIXTURES / "honest_rank.py", store, mondays, limits=LIMITS, runtime=RUNTIME, worker=None
    )
    recorder = Recorder()
    report = fake_suite(
        store, mondays, recorder, ("calendar_shift",), monkeypatch=monkeypatch, full_base=full
    )["calendar_shift"]
    assert report.passed, report.detail
    assert len(recorder.calls) == 4  # the base, two window shifts, the full shift: no rerun
    assert recorder.calls[3].transform == StoreTransform(shift=pd.Timedelta(days=1092))

    def broken(number, store, week):
        return WeekBook(week.decision_time, "error", None, "boom")

    weeks = list(full.weeks)
    weeks[40] = broken(40, store, weeks[40])
    recorder = Recorder()
    report = fake_suite(
        store,
        mondays,
        recorder,
        ("calendar_shift",),
        monkeypatch=monkeypatch,
        full_base=BookStream(tuple(weeks)),
    )["calendar_shift"]
    assert not report.passed
    assert report.detail.endswith(
        f"+1092 d on the full IS ({len(mondays)} Mondays): null-submission guard: the full base "
        f"has 1 non-valid week(s) of {len(mondays)} (1 error); first "
        f"{mondays[40]:%Y-%m-%d}: error (boom); an empty or invalid book can never pass"
    )
    assert len(recorder.calls) == 3  # the full shift is not run against a broken full base


def test_the_full_shift_allows_the_book_tolerance(store, mondays, monkeypatch) -> None:
    # calendar_shift alone runs: the base, +7 d, +364 d, the full base, then the full shift (4)
    within = move("weight", 0.5 * POLICY.invariance.book_tolerance)
    recorder = Recorder({4: within})
    report = fake_suite(store, mondays, recorder, ("calendar_shift",), monkeypatch=monkeypatch)
    report = report["calendar_shift"]
    assert report.passed, report.detail
    assert report.detail.endswith(
        f"+1092 d on the full IS ({len(mondays)} Mondays): within 1e-09 (max |dw| 5e-10, "
        "max |dstop| 0)"
    )


def test_the_full_shift_compares_every_week_of_the_full_window(store, mondays, monkeypatch):
    # calendar_shift alone runs: the base, +7 d, +364 d, the full base, then the full shift (4)
    beyond = move("stop", 1.5 * POLICY.invariance.book_tolerance)
    recorder = Recorder(change(4, beyond, weeks=(len(mondays) - 1,)))
    report = fake_suite(store, mondays, recorder, ("calendar_shift",), monkeypatch=monkeypatch)
    report = report["calendar_shift"]
    assert not report.passed
    assert report.weeks == len(mondays)
    last = mondays[-1].strftime("%Y-%m-%d")
    assert report.detail.startswith("+7 d: identical; +364 d: identical; ")
    assert f"+1092 d on the full IS ({len(mondays)} Mondays): 1 of {len(mondays)} weeks " in (
        report.detail
    )
    assert f"first {last}: stops differ on 10 name(s)" in report.detail


def test_allow_short_checks_a_short_window_whole(store, mondays, monkeypatch) -> None:
    recorder = Recorder()
    short = mondays[: POLICY.invariance.cut_monday]
    reports = fake_suite(
        store, short, recorder, ("future_append",), monkeypatch=monkeypatch, allow_short=True
    )
    assert reports["future_append"].passed
    assert recorder.calls[BASE].mondays == short
    assert recorder.calls[1].cut == short[-1]
    assert recorder.calls[1].mondays == short[:-1]


def change(position: int, edit: Edit, weeks: tuple[int, ...] = (0,)) -> dict[int, Edit]:
    """An edit of the run at ``position`` that applies ``edit`` to the weeks numbered ``weeks``."""

    def apply(number: int, store: CausalStore, week: WeekBook) -> WeekBook:
        return edit(number, store, week) if number in weeks else week

    return {position: apply}


def with_positions(week: WeekBook, positions: list[Position]) -> WeekBook:
    return WeekBook(week.decision_time, "valid", Book(tuple(positions)))


def nudge_stop(number, store, week) -> WeekBook:
    first, *rest = week.book.positions
    nudged = Position(first.symbol, first.weight, math.nextafter(first.stop, 1.0))
    return with_positions(week, [nudged, *rest])


def nudge_weight(number, store, week) -> WeekBook:
    first, *rest = week.book.positions
    nudged = Position(first.symbol, math.nextafter(first.weight, 1.0), first.stop)
    return with_positions(week, [nudged, *rest])


def test_an_exact_check_sees_a_stop_one_ulp_away(store, mondays, monkeypatch) -> None:
    recorder = Recorder(change(1, nudge_stop, weeks=(3,)))
    report = fake_suite(store, mondays, recorder, ("corrupt_future",), monkeypatch=monkeypatch)
    report = report["corrupt_future"]
    assert not report.passed
    assert report.detail.startswith(f"1 of {BEFORE_CUT} weeks differ; first ")
    assert "stops differ on 1 name(s)" in report.detail
    assert "weights differ" not in report.detail


def test_an_exact_check_sees_a_weight_one_ulp_away(store, mondays, monkeypatch) -> None:
    recorder = Recorder(change(1, nudge_weight, weeks=(0, 5)))
    report = fake_suite(store, mondays, recorder, ("future_append",), monkeypatch=monkeypatch)
    report = report["future_append"]
    assert not report.passed
    assert report.detail.startswith(f"2 of {BEFORE_CUT} weeks differ; first ")
    assert "weights differ on 1 name(s)" in report.detail
    assert "stops differ" not in report.detail


def move(field: str, delta: float) -> Edit:
    """Move every position's weight or stop by ``delta``."""

    def edit(number, store, week):
        moved = [
            Position(p.symbol, p.weight + delta, p.stop)
            if field == "weight"
            else Position(p.symbol, p.weight, p.stop + delta)
            for p in week.book.positions
        ]
        return with_positions(week, moved)

    return edit


BOOK_CHECKS = ("pseudonymise", "magnitude_scale", "calendar_shift")


@pytest.mark.parametrize("check", BOOK_CHECKS)
@pytest.mark.parametrize("field", ["weight", "stop"])
def test_a_book_check_allows_the_book_tolerance(store, mondays, monkeypatch, check, field):
    # within the tolerance in every week: the same books, though not identical ones
    tolerance = POLICY.invariance.book_tolerance
    recorder = Recorder({1: move(field, 0.5 * tolerance)})
    report = fake_suite(store, mondays, recorder, (check,), monkeypatch=monkeypatch)[check]
    assert report.passed, report.detail
    if check == "calendar_shift":  # the stand-in moves the first shift's run only
        assert report.detail.startswith("+7 d: within 1e-09 (max |dw| ")
        assert report.detail.endswith(
            f"; +364 d: identical; +1092 d on the full IS ({len(mondays)} Mondays): identical"
        )
    else:
        assert report.detail.startswith("within 1e-09: ")
    assert 0.4 * tolerance < moved(report.detail, "dw" if field == "weight" else "dstop")


@pytest.mark.parametrize("check", BOOK_CHECKS)
@pytest.mark.parametrize("field", ["weight", "stop"])
def test_a_book_check_fails_beyond_the_book_tolerance(store, mondays, monkeypatch, check, field):
    tolerance = POLICY.invariance.book_tolerance
    recorder = Recorder(change(1, move(field, 1.5 * tolerance), weeks=(4,)))
    report = fake_suite(store, mondays, recorder, (check,), monkeypatch=monkeypatch)[check]
    assert not report.passed
    plural = "weights" if field == "weight" else "stops"
    assert f"1 of {WINDOW} weeks differ beyond 1e-09; first " in report.detail
    assert f"{plural} differ on 10 name(s)" in report.detail
    assert "[over common names: max |dw| " in report.detail


def rejected(number, store, week) -> WeekBook:  # the same book, judged invalid
    return WeekBook(week.decision_time, "invalid", week.book, "invalid book: GROSS: 1.2")


def test_an_exact_check_sees_a_status_change(store, mondays, monkeypatch) -> None:
    recorder = Recorder(change(1, rejected, weeks=(2,)))
    report = fake_suite(store, mondays, recorder, ("corrupt_future",), monkeypatch=monkeypatch)
    report = report["corrupt_future"]
    assert not report.passed
    assert report.weeks == BEFORE_CUT
    first = mondays[2].strftime("%Y-%m-%d")
    assert report.detail == (
        f"1 of {BEFORE_CUT} weeks differ; first {first}: valid in the base run, invalid in the "
        "transformed run (invalid book: GROSS: 1.2)"
    )


def test_a_book_check_sees_a_status_change(store, mondays, monkeypatch) -> None:
    recorder = Recorder(change(1, rejected, weeks=(2,)))
    report = fake_suite(store, mondays, recorder, ("magnitude_scale",), monkeypatch=monkeypatch)
    report = report["magnitude_scale"]
    assert not report.passed
    first = mondays[2].strftime("%Y-%m-%d")
    # the status change comes first; the zero moves are labelled as over the common names
    assert report.detail == (
        f"1 of {WINDOW} weeks differ beyond 1e-09; first {first}: valid in the base run, "
        "invalid in the transformed run (invalid book: GROSS: 1.2) "
        "[over common names: max |dw| 0, max |dstop| 0]"
    )


def test_pseudonymise_compares_the_books_after_mapping_back(store, mondays, monkeypatch) -> None:
    def swap(number, store, week):  # the renamed run's first name becomes another member's alias
        first, *rest = week.book.positions
        other = store.membership(week.decision_time)[10].symbol
        return with_positions(week, [Position(other, first.weight, first.stop), *rest])

    recorder = Recorder(change(1, swap, weeks=(6,)))
    report = fake_suite(store, mondays, recorder, ("pseudonymise",), monkeypatch=monkeypatch)
    report = report["pseudonymise"]
    assert not report.passed
    first = mondays[6].strftime("%Y-%m-%d")
    assert report.detail.startswith(
        f"1 of {WINDOW} weeks differ beyond 1e-09; first {first}: symbols differ"
    )
    assert report.detail.endswith("[over common names: max |dw| 0, max |dstop| 0]")
    # the difference is reported in real names, not in aliases
    base = universe_book(store, mondays[6]).positions[0].symbol
    added = store.membership(mondays[6])[10].symbol
    assert f"{base} only in the base run, {added} only in the transformed run" in report.detail


def test_determinism_compares_the_whole_stream(store, mondays, monkeypatch) -> None:
    recorder = Recorder(change(1, nudge_stop, weeks=(WINDOW - 1,)))
    report = fake_suite(store, mondays, recorder, ("determinism",), monkeypatch=monkeypatch)
    report = report["determinism"]
    assert not report.passed
    assert report.weeks == WINDOW
    assert report.detail.startswith("stream sha256 differs")
    assert f"1 of {WINDOW} weeks differ" in report.detail


def test_future_append_compares_only_the_weeks_before_the_cut(store, mondays, monkeypatch):
    # a run on the cut mount has no week at or after the cut, so the base's later weeks may differ
    recorder = Recorder(change(BASE, nudge_stop, weeks=tuple(range(BEFORE_CUT, WINDOW))))
    reports = fake_suite(store, mondays, recorder, ("future_append",), monkeypatch=monkeypatch)
    assert reports["future_append"].passed
    recorder = Recorder(change(1, nudge_stop, weeks=(BEFORE_CUT - 1,)))
    reports = fake_suite(store, mondays, recorder, ("future_append",), monkeypatch=monkeypatch)
    assert not reports["future_append"].passed


@pytest.mark.parametrize("status", ["error", "timeout", "invalid"])
def test_one_non_valid_base_week_fails_every_check(store, mondays, monkeypatch, status) -> None:
    def broken(number, store, week):
        trace = "Traceback (most recent call last):\n  File 'strategy.py'\nRuntimeError: boom\n"
        lost = status == "timeout"  # a timeout week is always lost (Task 34 polish)
        return WeekBook(week.decision_time, status, None, trace, lost, "timeout" if lost else "")

    recorder = Recorder(change(BASE, broken, weeks=(WINDOW - 1,)))
    reports = fake_suite(store, mondays, recorder, monkeypatch=monkeypatch)
    assert len(recorder.calls) == 1  # nothing else is run
    last = mondays[WINDOW - 1].strftime("%Y-%m-%d")
    for name, report in reports.items():
        assert not report.passed, name
        assert report.weeks == 0
        assert report.detail == (
            f"null-submission guard: the base run has 1 non-valid week(s) of {WINDOW} "
            f"(1 {status}); first {last}: {status} (RuntimeError: boom); an empty or invalid "
            "book can never pass"
        ), report.detail


# --------------------------------------------------------------------------------------------------
# the perturbation verdict


def perturbation(store, mondays, edit, count: int, monkeypatch) -> CheckReport:
    recorder = Recorder({1: edit})
    checks = ("perturbation",)
    reports = fake_suite(
        store, mondays[:count], recorder, checks, monkeypatch=monkeypatch, allow_short=True
    )
    return reports["perturbation"]


def swap_in_weeks(weeks: tuple[int, ...]) -> Edit:
    """Replace the book's first name by the universe's eleventh in the weeks numbered ``weeks``."""

    def edit(number, store, week):
        if number not in weeks:
            return week
        first, *rest = week.book.positions
        other = store.membership(week.decision_time)[10].symbol
        return with_positions(week, [Position(other, first.weight, first.stop), *rest])

    return edit


def test_perturbation_allows_one_week_in_twenty_with_another_name(store, mondays, monkeypatch):
    report = perturbation(store, mondays, swap_in_weeks((4,)), 20, monkeypatch)
    assert report.passed, report.detail  # 19/20 = 95 %, the floor itself
    assert report.weeks == 20
    assert report.detail.startswith("symbol sets identical in 19/20 weeks (95.0%")
    report = perturbation(store, mondays, swap_in_weeks((4, 9)), 20, monkeypatch)
    assert not report.passed  # 18/20
    assert "18/20 weeks (90.0%, at least 95% needed: FAILED)" in report.detail


@pytest.mark.parametrize("ratio, passed", [(0.99, True), (1.01, False)])
def test_perturbation_bounds_the_mean_weight_change(store, mondays, monkeypatch, ratio, passed):
    delta = ratio * POLICY.invariance.perturb_max_mean_abs_weight

    def edit(number, store, week):
        moved = [Position(p.symbol, p.weight + delta, p.stop) for p in week.book.positions]
        return with_positions(week, moved)

    report = perturbation(store, mondays, edit, WINDOW, monkeypatch)
    assert report.passed is passed, report.detail
    assert "symbol sets identical in 26/26 weeks" in report.detail


@pytest.mark.parametrize("ratio, passed", [(0.99, True), (1.01, False)])
def test_perturbation_bounds_the_mean_stop_change(store, mondays, monkeypatch, ratio, passed):
    delta = ratio * POLICY.invariance.perturb_max_mean_abs_stop

    def edit(number, store, week):
        moved = [Position(p.symbol, p.weight, p.stop + delta) for p in week.book.positions]
        return with_positions(week, moved)

    report = perturbation(store, mondays, edit, WINDOW, monkeypatch)
    assert report.passed is passed, report.detail


def test_perturbation_counts_a_created_position_like_a_destroyed_one(store, mondays, monkeypatch):
    # The union of each week's names: a name only the perturbed book holds is a change too.
    def grow(number, store, week):
        extra = store.membership(week.decision_time)[10].symbol
        return with_positions(week, [*week.book.positions, Position(extra, 0.5, 0.05)])

    def shrink(number, store, week):
        first, *rest = week.book.positions
        return with_positions(week, [Position(first.symbol, first.weight, first.stop), *rest[:4]])

    grown = perturbation(store, mondays, grow, WINDOW, monkeypatch)
    shrunk = perturbation(store, mondays, shrink, WINDOW, monkeypatch)
    assert not grown.passed and not shrunk.passed
    assert "mean |dw| 0.0455 (at most 0.01: FAILED)" in grown.detail  # 0.5 / 11 names
    assert "mean |dw| 0.05 (at most 0.01: FAILED)" in shrunk.detail  # 5 x 0.1 / 10 names


def test_a_non_valid_perturbed_week_holds_cash_not_its_rejected_book(store, mondays, monkeypatch):
    def rejected(number, store, week):
        if number not in (2, 7):
            return week
        return WeekBook(week.decision_time, "invalid", week.book, "rejected")

    report = perturbation(store, mondays, rejected, 20, monkeypatch)
    assert not report.passed
    assert "18/20 weeks" in report.detail


# --------------------------------------------------------------------------------------------------
# refusals


def test_arguments_are_refused_before_anything_runs(store, mondays, monkeypatch) -> None:
    recorder = Recorder()
    monkeypatch.setattr(invariance, "run_strategy", recorder)
    worker = WorkerSpec(python=PYTHON, sdk_parent=ROOT, sandbox="plain")

    def call(*, checks=CHECKS, target=store, weeks=mondays, allow_short=False) -> None:
        run_suite(
            FIXTURES / "honest_rank.py",
            target,
            weeks,
            worker=worker,
            limits=LIMITS,
            runtime=RUNTIME,
            checks=checks,
            allow_short=allow_short,
        )

    with pytest.raises(ValueError, match="unknown check"):
        call(checks=("determinism", "lookahead"))
    with pytest.raises(ValueError, match="twice"):
        call(checks=("determinism", "determinism"))
    with pytest.raises(ValueError, match="no check"):
        call(checks=())
    with pytest.raises(TypeError, match="not one string"):
        call(checks="determinism")
    with pytest.raises(ValueError, match="untransformed"):
        call(target=store.with_transform(StoreTransform(price_scale=2.0)))
    with pytest.raises(InvarianceError, match="checks 26 Mondays"):
        call(weeks=mondays[: POLICY.invariance.cut_monday - 1])
    with pytest.raises(InvarianceError, match="at least 13 Mondays"):
        call(weeks=mondays[: POLICY.invariance.cut_monday - 1], allow_short=True)
    with pytest.raises(ValueError, match="Monday"):
        call(weeks=[mondays[1], mondays[0]])
    assert recorder.calls == []


@pytest.mark.parametrize("check", ["magnitude_scale", "calendar_shift", "perturbation"])
def test_a_run_that_skips_a_monday_is_an_organizer_fault(store, mondays, monkeypatch, check):
    class Short(Recorder):
        def __call__(self, *args, **kwargs):
            stream = super().__call__(*args, **kwargs)
            return stream if len(self.calls) == 1 else BookStream(stream.weeks[:-1])

    with pytest.raises(InvarianceError, match="Mondays it was given"):
        fake_suite(store, mondays, Short(), (check,), monkeypatch=monkeypatch)


def test_a_policy_corruption_range_the_store_does_not_apply_is_refused(store, mondays, monkeypatch):
    moved = dataclasses.replace(POLICY.invariance, corruption_range=(0.25, 4.0))
    monkeypatch.setattr(invariance, "POLICY", dataclasses.replace(POLICY, invariance=moved))
    recorder = Recorder()
    with pytest.raises(InvarianceError, match="corrupt"):
        fake_suite(store, mondays, recorder, ("corrupt_future",), monkeypatch=monkeypatch)
    assert recorder.calls == []
    fake_suite(store, mondays, recorder, ("determinism",), monkeypatch=monkeypatch)
