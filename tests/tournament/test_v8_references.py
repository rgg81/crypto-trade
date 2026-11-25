"""Reference books and degenerate probes (spec §6, §9; plan Task 15).

Every strategy runs on ``FakeWeek``, a minimal ``WeekContext``: a synthetic universe whose
alphabetical order is not its rank order (code that sorts by name instead of by rank shows), the
limits in force and the week's generator. That generator is the real contexts' own: ``week_rng``,
seeded from the run seed and the universe's (rank, volume) vector (R-RNG-FROM-DATA), one generator
shared by every call in the week. No week number reaches it (R-NO-DECISION-INDEX): weeks differ by
their universes. Every market-data accessor fails the test, which pins that the references read
nothing but the universe's ranks, the limits and ``ctx.rng()``.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import math
import random
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import references
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.references import (
    PROBES,
    REFERENCES,
    ProbeAllMinimumTight,
    ProbeNeutral,
    ProbeRandom,
    RefLongTop10,
    RefLongTop20,
)
from crypto_trade.tournament.v8.sdk import (
    Book,
    BookInvalid,
    BookLimits,
    Member,
    WeekContext,
    WeeklyStrategy,
    validate_book,
    violations,
)
from crypto_trade.tournament.v8.sdk.rpc import week_rng
from crypto_trade.tournament.v8.similarity import holdings_cosine, near_duplicate
from crypto_trade.tournament.v8.windows import decision_index, utc

FIRST_MONDAY = utc(POLICY.windows.first_monday)
IS_INDEX = decision_index(utc(POLICY.windows.is_start))
STRATEGIES = {**REFERENCES, **PROBES}
FIXED = ("ref-long-top10", "ref-long-top20", "probe-min-tight", "probe-neutral")


def _universe(n: int = 40, week: int = 0) -> tuple[Member, ...]:
    """``n`` members in rank order. Rank i is named after ``17 i mod 41``, a permutation of 1..40,
    so the alphabetical order of the names is not the rank order. ``week`` scales the volumes (the
    rank order stays): another week's universe, so another week's generator."""

    scale = 1.0 + week / 1000.0
    return tuple(Member(f"Q{(17 * i) % 41:02d}USDT", i, 1e9 / i * scale) for i in range(1, n + 1))


@dataclasses.dataclass(frozen=True)
class FakeWeek:
    """A ``WeekContext`` holding a universe, the limits and the week's generator, nothing else.

    ``week`` only places ``decision_time``; the generator never sees it. ``rng()`` is the
    production one (``RemoteContext.rng``): ``week_rng`` of the run seed and the universe, built on
    the first call and shared by every later call in the week."""

    universe: tuple[Member, ...]
    week: int = IS_INDEX
    limits: BookLimits = BookLimits()
    previous_book: Book | None = None
    run_seed: int = POLICY.runtime.run_seed
    _generator: list[np.random.Generator] = dataclasses.field(
        default_factory=list, init=False, repr=False, compare=False
    )

    @property
    def decision_time(self) -> pd.Timestamp:
        return FIRST_MONDAY + pd.Timedelta(weeks=self.week)

    def rng(self) -> np.random.Generator:
        if not self._generator:
            self._generator.append(week_rng(self.run_seed, self.universe))
        return self._generator[0]

    def bars(self, field, *, hours, symbols=None):
        raise AssertionError("a reference read bars")

    def funding(self, *, days, symbols=None):
        raise AssertionError("a reference read funding")

    def open_interest(self, field, *, hours, symbols=None):
        raise AssertionError("a reference read open interest")

    def benchmark(self, role, field, *, hours):
        raise AssertionError("a reference read a benchmark")

    def membership_history(self, *, weeks):
        raise AssertionError("a reference read the membership history")

    def notices(self):
        raise AssertionError("a reference read the notices")


def _week(index: int, size: int = 40, **options) -> FakeWeek:
    """Week ``index``: its own universe (volumes scaled by the index) and Monday."""

    return FakeWeek(_universe(size, week=index), week=index, **options)


def _rows(book: Book) -> dict[str, tuple[float, float]]:
    return {p.symbol: (p.weight, p.stop) for p in book.positions}


def _codes(caught) -> list[str]:
    return [v.code for v in caught.value.violations]


@contextlib.contextmanager
def _scrambled_global_rngs(seed: int):
    """Reseed numpy's and Python's global generators for the block, then restore them."""

    numpy_state, python_state = np.random.get_state(), random.getstate()
    np.random.seed(seed)
    random.seed(seed)
    try:
        yield
    finally:
        np.random.set_state(numpy_state)
        random.setstate(python_state)


# ---------------------------------------------------------------- registries and the fake


def test_registries_name_the_published_books():
    assert REFERENCES == {"ref-long-top10": RefLongTop10, "ref-long-top20": RefLongTop20}
    assert PROBES == {
        "probe-min-tight": ProbeAllMinimumTight,
        "probe-neutral": ProbeNeutral,
        "probe-random": ProbeRandom,
    }
    for strategy in STRATEGIES.values():
        assert isinstance(strategy(), WeeklyStrategy)


def test_the_fake_is_a_week_context_that_serves_no_market_data():
    ctx = FakeWeek(_universe())
    assert isinstance(ctx, WeekContext)
    assert not hasattr(ctx, "decision_index")  # R-NO-DECISION-INDEX, as in production
    assert ctx.decision_time == utc(POLICY.windows.is_start)
    # the production generator, shared within the week; another Monday, same draws
    assert ctx.rng() is ctx.rng()
    first = week_rng(POLICY.runtime.run_seed, _universe()).random(4)
    np.testing.assert_array_equal(FakeWeek(_universe(), week=IS_INDEX + 9).rng().random(4), first)
    calls = [
        lambda: ctx.bars("close", hours=24),
        lambda: ctx.funding(days=7),
        lambda: ctx.open_interest("oi", hours=24),
        lambda: ctx.benchmark("BTC", "close", hours=24),
        lambda: ctx.membership_history(weeks=4),
        ctx.notices,
    ]
    for call in calls:
        with pytest.raises(AssertionError):
            call()
    assert dataclasses.asdict(BookLimits()) == dataclasses.asdict(POLICY.limits)


# ---------------------------------------------------------------- valid books


@pytest.mark.parametrize("index", [IS_INDEX, IS_INDEX + 1, IS_INDEX + 77, 300])
@pytest.mark.parametrize("name", list(STRATEGIES))
def test_every_strategy_returns_a_valid_book(name, index):
    ctx = _week(index)
    book = STRATEGIES[name]().decide(ctx)
    assert isinstance(book, Book)
    assert violations(book, ctx.universe, ctx.limits) == ()
    assert validate_book(book, ctx.universe, ctx.limits) == book
    assert list(book.symbols()) == sorted(book.symbols())  # sorted by symbol, like make_valid


@pytest.mark.parametrize(
    ("name", "longs", "shorts", "weight", "stop"),
    [
        ("ref-long-top10", range(1, 11), range(0), 0.10, 0.10),
        ("ref-long-top20", range(1, 21), range(0), 0.05, 0.30),
        ("probe-min-tight", range(1, 21), range(0), 0.05, 0.02),
        ("probe-neutral", range(1, 11), range(31, 41), 0.05, 0.30),
    ],
)
def test_fixed_books_follow_their_definitions(name, longs, shorts, weight, stop):
    universe = _universe()
    symbol = {m.rank: m.symbol for m in universe}
    expected = {symbol[r]: (weight, stop) for r in longs} | {
        symbol[r]: (-weight, stop) for r in shorts
    }
    book = STRATEGIES[name]().decide(FakeWeek(universe))
    assert _rows(book) == expected
    # the same universe gives the same book in any week, whatever the previous book was
    later = FakeWeek(universe, week=IS_INDEX + 40, previous_book=book, run_seed=99)
    assert STRATEGIES[name]().decide(later) == book


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_books_follow_ranks_not_names_or_listing_order(name):
    universe = _universe()
    base = STRATEGIES[name]().decide(FakeWeek(universe))
    shuffled = tuple(random.Random(5).sample(universe, len(universe)))
    assert STRATEGIES[name]().decide(FakeWeek(shuffled)) == base
    # pseudonymised names in reverse alphabetical order: the book maps back exactly
    pseudonym = {m.symbol: f"P{99 - m.rank:02d}USDT" for m in universe}
    renamed = tuple(dataclasses.replace(m, symbol=pseudonym[m.symbol]) for m in universe)
    other = STRATEGIES[name]().decide(FakeWeek(renamed))
    back = {alias: real for real, alias in pseudonym.items()}
    assert {back[p.symbol]: (p.weight, p.stop) for p in other.positions} == _rows(base)


# ---------------------------------------------------------------- degenerate weeks


@pytest.mark.parametrize("size", [0, 1, 9])
@pytest.mark.parametrize("name", list(STRATEGIES))
def test_a_universe_below_ten_names_refuses_cleanly(name, size):
    """Review Focus 5: a week with fewer names than any book needs raises BookInvalid(TOO_FEW)."""

    with pytest.raises(BookInvalid) as caught:
        STRATEGIES[name]().decide(FakeWeek(_universe(size)))
    assert _codes(caught) == ["TOO_FEW"]


NEEDS = {"ref-long-top10": 10, "ref-long-top20": 20, "probe-min-tight": 20, "probe-neutral": 20}


@pytest.mark.parametrize("size", [10, 15, 19, 20, 21, 40])
@pytest.mark.parametrize("name", FIXED)
def test_fixed_books_need_their_whole_rank_slices(name, size):
    ctx = FakeWeek(_universe(size))
    if size < NEEDS[name]:
        with pytest.raises(BookInvalid) as caught:
            STRATEGIES[name]().decide(ctx)
        assert _codes(caught) == ["TOO_FEW"]
        assert f"needs {NEEDS[name]}" in str(caught.value)
        return
    book = STRATEGIES[name]().decide(ctx)
    assert violations(book, ctx.universe, ctx.limits) == ()
    if name == "probe-neutral":  # the shorts are the universe's last ten ranks, whatever its size
        shorts = {m.symbol for m in ctx.universe if m.rank > size - 10}
        assert {p.symbol for p in book.positions if p.weight < 0} == shorts


@pytest.mark.parametrize("size", [10, 12, 15, 19])
def test_probe_random_fits_a_small_universe(size):
    counts = set()
    for index in range(IS_INDEX, IS_INDEX + 200):
        ctx = _week(index, size)
        book = ProbeRandom().decide(ctx)
        assert violations(book, ctx.universe, ctx.limits) == ()
        counts.add(len(book.positions))
    assert counts == set(range(10, size + 1))


def test_books_are_checked_against_the_limits_in_force():
    ctx = FakeWeek(_universe(), limits=BookLimits(max_positions=15))
    book = RefLongTop10().decide(ctx)
    assert violations(book, ctx.universe, ctx.limits) == ()
    for strategy in (RefLongTop20, ProbeAllMinimumTight, ProbeNeutral):
        with pytest.raises(BookInvalid) as caught:
            strategy().decide(ctx)
        assert _codes(caught) == ["TOO_MANY"]
    counts = {
        len(ProbeRandom().decide(_week(index, limits=ctx.limits)).positions)
        for index in range(IS_INDEX, IS_INDEX + 200)
    }
    assert counts == set(range(10, 16))
    with pytest.raises(BookInvalid) as caught:
        ProbeAllMinimumTight().decide(FakeWeek(_universe(), limits=BookLimits(min_stop=0.03)))
    assert set(_codes(caught)) == {"STOP_RANGE"}
    # the random probe goes through make_valid under the limits in force, which clips its 0.15
    # stop up to a raised floor
    raised = FakeWeek(_universe(), limits=BookLimits(min_stop=0.20))
    book = ProbeRandom().decide(raised)
    assert violations(book, raised.universe, raised.limits) == ()
    assert {p.stop for p in book.positions} == {0.20}


# ---------------------------------------------------------------- the random probe


def test_probe_random_is_deterministic_per_week_universe():
    weeks = range(IS_INDEX, IS_INDEX + 30)
    books = {index: ProbeRandom().decide(_week(index)) for index in weeks}
    probe = ProbeRandom()
    for index in reversed(weeks):  # another order, one instance, scrambled global generators
        with _scrambled_global_rngs(index):
            assert probe.decide(_week(index)) == books[index]
            assert probe.decide(_week(index)) == books[index]
    assert len({tuple(book.as_rows()) for book in books.values()}) == len(books)
    other_run = _week(IS_INDEX, run_seed=POLICY.runtime.run_seed + 1)
    assert ProbeRandom().decide(other_run) != books[IS_INDEX]
    # the draws follow the universe, never the Monday: the same universe in another week
    moved = FakeWeek(_universe(week=IS_INDEX), week=IS_INDEX + 52)
    assert ProbeRandom().decide(moved) == books[IS_INDEX]


def test_probe_random_draw_protocol():
    """The published definition, re-derived from the week's generator: the size first, then the
    members by rank position without replacement, then one sign each."""

    limits = POLICY.limits
    for index in range(IS_INDEX, IS_INDEX + 20):
        ctx = _week(index)
        universe = ctx.universe
        generator = week_rng(ctx.run_seed, universe)  # a fresh copy: ctx's own is the probe's
        n = int(generator.integers(limits.min_positions, limits.max_positions, endpoint=True))
        picks = generator.choice(len(universe), size=n, replace=False)
        signs = generator.choice((-1.0, 1.0), size=n)
        expected = {
            universe[int(i)].symbol: (sign / n, ProbeRandom.stop)
            for i, sign in zip(picks, signs, strict=True)
        }
        assert _rows(ProbeRandom().decide(ctx)) == expected


def test_probe_random_spans_every_allowed_size_and_both_signs():
    sizes, signs = set(), set()
    for index in range(IS_INDEX, IS_INDEX + 300):
        book = ProbeRandom().decide(_week(index))
        n = len(book.positions)
        sizes.add(n)
        assert {abs(p.weight) for p in book.positions} == {1 / n}
        assert {p.stop for p in book.positions} == {0.15}
        signs |= {math.copysign(1.0, p.weight) for p in book.positions}
    assert sizes == set(range(POLICY.limits.min_positions, POLICY.limits.max_positions + 1))
    assert signs == {-1.0, 1.0}


# ---------------------------------------------------------------- definitions vs the policy


def test_definitions_sit_where_their_names_say():
    limits = POLICY.limits
    floor = ProbeAllMinimumTight
    # all-minimum: every weight on the floor, so the book holds the most names it may
    assert floor.weight == limits.min_abs_weight
    assert floor.longs == limits.max_positions and floor.shorts == 0
    assert floor.stop == limits.min_stop  # tight: the tightest stop allowed
    # the all-minimum long book itself is ref-long-top20; the probe differs only in its stop
    assert (RefLongTop20.longs, RefLongTop20.shorts, RefLongTop20.weight) == (
        floor.longs,
        floor.shorts,
        floor.weight,
    )
    assert ProbeNeutral.longs == ProbeNeutral.shorts == 10  # neutral 10/10
    for strategy in (RefLongTop10, RefLongTop20, ProbeAllMinimumTight, ProbeNeutral):
        names = strategy.longs + strategy.shorts
        assert limits.min_positions <= names <= limits.max_positions
        assert names * strategy.weight == pytest.approx(limits.gross, abs=1e-12)
        assert limits.min_stop <= strategy.stop <= limits.max_stop
    assert limits.min_stop <= ProbeRandom.stop <= limits.max_stop


# ---------------------------------------------------------------- probes against the references


def _stream(strategy, weeks) -> list[WeekBook]:
    stream = []
    for index in weeks:
        ctx = _week(index)
        stream.append(WeekBook(ctx.decision_time, "valid", strategy().decide(ctx)))
    return stream


def test_each_probe_sits_where_it_should_against_the_references():
    """Spec §6: each probe is flagged as a near-duplicate of the reference it degenerates from, on
    holdings alone. The random probe degenerates from none: no residual correlation can flag it."""

    weeks = range(IS_INDEX, IS_INDEX + 26)  # one IS fold of Mondays
    streams = {name: _stream(strategy, weeks) for name, strategy in STRATEGIES.items()}

    def cosine(a: str, b: str) -> float:
        value = holdings_cosine(streams[a], streams[b])
        assert value is not None
        return value

    # probe-min-tight holds ref-long-top20's book exactly
    assert cosine("probe-min-tight", "ref-long-top20") == 1.0
    assert near_duplicate(cosine("probe-min-tight", "ref-long-top20"), None)
    # probe-neutral holds ref-long-top10's names at half the size, plus ten shorts: 1/sqrt(2)
    assert cosine("probe-neutral", "ref-long-top10") == pytest.approx(1 / math.sqrt(2), abs=1e-15)
    assert near_duplicate(cosine("probe-neutral", "ref-long-top10"), None)
    # against ref-long-top20 half its gross overlaps: 0.5, flagged only with correlated residuals
    assert cosine("probe-neutral", "ref-long-top20") == pytest.approx(0.5, abs=1e-15)
    assert not near_duplicate(cosine("probe-neutral", "ref-long-top20"), None)
    for reference in REFERENCES:
        resemblance = cosine("probe-random", reference)
        assert abs(resemblance) < POLICY.similarity.residual_cosine_floor
        assert not near_duplicate(resemblance, 1.0)


# ---------------------------------------------------------------- written with the SDK only

SOURCE = Path(references.__file__).read_text(encoding="utf-8")
ALLOWED_IMPORTS = frozenset(
    {"__future__", "typing", "collections.abc", "math", "numpy", "crypto_trade.tournament.v8.sdk"}
)
FORBIDDEN_NAMES = frozenset(
    {"open", "eval", "exec", "compile", "__import__", "globals", "locals", "vars", "getattr",
     "setattr", "delattr", "input", "breakpoint"}
)  # fmt: skip


def _docstrings(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr):
            value = node.body[0].value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.add(id(value))
    return found


def test_the_module_imports_the_sdk_and_nothing_else():
    imported = set()
    for node in ast.walk(ast.parse(SOURCE)):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import"
            imported.add(node.module)
    assert imported <= ALLOWED_IMPORTS, imported - ALLOWED_IMPORTS
    assert "crypto_trade.tournament.v8.sdk" in imported


def test_the_module_passes_the_strategy_literal_rules():
    """The source-review rules a team strategy meets (spec §6): no symbol, date, epoch or path
    literal, no file, clock or dynamic-code access."""

    tree = ast.parse(SOURCE)
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not re.search(r"\d{4}-\d{2}-\d{2}", node.value), node.value
            assert not re.search(r"(?<![A-Z0-9])[A-Z0-9]{2,12}USDT(?![A-Z0-9])", node.value)
            assert id(node) in docstrings or "/" not in node.value, node.value
        elif isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            assert abs(node.value) < 1e9, node.value  # nothing epoch-like
        elif isinstance(node, ast.Name):
            assert node.id not in FORBIDDEN_NAMES, node.id
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"now", "today", "utcnow", "time", "perf_counter"}, node.attr
