# Forked from src/crypto_trade/tournament/v6/invariance.py @ 0490bfd7 (the checks run a strategy
# file in a worker through the broker and compare BookStreams -- each week's status, symbols,
# weights and stops -- instead of target grids; every transform is a StoreTransform applied on
# read; future_append runs the weeks before the cut on a real IS mount cut at the 13th Monday of a
# 26-Monday window, and corrupt_future corrupts from that cut; calendar_shift runs +7 d and
# +364 d on the window and +1092 d on the full IS; magnitude_scale scales by a power of two;
# determinism, future_append and corrupt_future are exact, pseudonymise, magnitude_scale and
# calendar_shift compare books within one tight tolerance (V6 had two ulp-wide floors), and
# perturbation tests identical symbol sets, mean |dw| and mean |dstop| in place of mean |dw| and
# sign flips; the vacuity refusals became the null-submission guard on the base run; every number
# comes from POLICY.invariance; pseudonym_mapping unchanged).
"""The invariance suite on book streams: transforms a strategy's books must not notice (spec §6).

This is the honesty test, run before anybody looks at whether a submission is any *good*: the team
kit's ``integrity`` command and the official evaluator both run it, and a strategy that fails it
cannot be submitted. It must never pass a strategy that keys on a symbol's name, an absolute price
level, the calendar or the future, and never fail an honest rank-based one.

``run_suite`` takes the first ``POLICY.invariance.window_mondays`` (26) of the Mondays it is
given -- the first IS fold, when it is given the IS Mondays -- and runs the strategy file over them
in a worker through the broker (``run_strategy``): once on the store, the *base* run, shared by
every check, and once more per check on a transformed store. The checks of ``FULL_IS_CHECKS``
also run their transform over the full IS and compare it with a pass over the full IS, the *full
base*: ``calendar_shift`` always (its +1092 d shift), ``pseudonymise`` and ``magnitude_scale``
when the caller hands in its own full base (integrity full mode, R-INVARIANCE-FULL-IS). Every run
is a fresh worker that builds the strategy anew, and every transform is a ``StoreTransform``
applied on read, so the files are never touched. What each check runs, and what it compares with
the base run:

``future_append``
    The weeks before the cut -- the 13th Monday of the window -- run on an IS mount cut there,
    frozen in a temporary directory (or kept in the caller's ``scratch`` and reused): the data at
    and after the cut is not filtered out, it is absent, so this tests the broker end to end and
    not just the store's filter. Books before the cut must be identical.
``corrupt_future``
    The same weeks on the store with every row not yet visible at the cut multiplied by a factor
    from U(0.2, 5) under a fixed seed, and the later universes shuffled. Books before the cut must
    be identical.
``determinism``
    The identical input, twice; the stream sha256 must be identical. **The only check whose
    transform is the identity**, which is what makes it diagnostic: an unseeded generator or a
    clock read fails it -- and every other check too, since they all compare against the base
    run. ``determinism`` is the one that names the cause.
``pseudonymise``
    Every symbol renamed by :func:`pseudonym_mapping`, a seeded derangement of the alphabetical
    order. Columns come in universe-rank order, so an honest strategy is served bit-identical data
    under new names; its books, mapped back to the real names, must be the same books. With the
    caller's full base (integrity full mode) the rename also runs over the full IS and is compared
    with that base: a rule on names that waits past the window's 26 calls is seen there
    (R-INVARIANCE-FULL-IS).
``calendar_shift``
    Every timestamp and decision time moved, with ``ctx.rng()`` -- seeded from the week's universe
    -- drawing the same numbers, in two parts that must both find the same books week by week:

    - the 26-Monday window moved by each of ``POLICY.invariance.calendar_shift_days`` (+7 d, which
      moves a Monday into another month or day of the month, and +364 d, into another year),
      against the base run;
    - the **full IS** -- ``full_window``, the 156 IS Mondays from 2021-04-05 -- moved by
      ``POLICY.invariance.full_shift_days`` (+1092 d: exactly 156 weeks, ``holdout_start -
      is_start``), against a pass over the full IS, the *full base*: the caller's own
      (``full_base``, as integrity has one) or one the suite runs. The shifted image decides
      2024-04-01 to 2027-03-22, so the base and its image together cover every scored Monday of
      IS, holdout, catch-up and paper.

    What it catches, precisely: a rule on the date whose activity differs between ``t`` and
    ``t + 7 d`` or ``t + 364 d`` for some Monday ``t`` of the window, or between ``t`` and
    ``t + 1092 d`` for some IS Monday ``t``. A regime boundary, or an interval, anywhere from the
    IS start to 2027-03-22 is one: on one side of the shift it is on, on the other it is off. Known
    limitations are recorded by the organizer.

``magnitude_scale``
    Prices x8, base volume and OI contracts /8 (quote volume and OI value unchanged). Books must be
    the same. Eight is a power of two, so the rescale is exact in binary floating point: every
    ratio, return and volatility an honest strategy computes comes back bit-identical, while a
    threshold on a price level still moves. With the caller's full base the rescale also runs
    over the full IS, as ``pseudonymise`` does.
``perturbation``
    Bar prices x (1 + N(0, 1e-6)), one factor per bar. A strategy may notice a real price change,
    so this one has tolerances, all three required: identical symbol sets in at least 95 % of the
    weeks; a mean |dw| of at most 0.01 over each week's union of names, a name one book lacks
    weighing zero there, so a position the noise creates counts like one it destroys; and a mean
    |dstop| of at most 0.002 over each week's common names. A week that is not ``valid`` holds
    cash: it counts as an empty book, whatever book it rejected.

Two standards of equality, week by week:

- **Identical** -- ``determinism``, ``future_append`` and ``corrupt_future``: ``==`` on the
  status and every position's symbol, weight and stop. Their inputs are bit-identical, so any
  difference at all is behaviour.
- **The same books** -- ``pseudonymise``, ``magnitude_scale`` and ``calendar_shift``: the same
  status and symbol set, and every weight and stop within ``book_tolerance`` (1e-9). Their inputs
  carry the same numbers -- moved, renamed or exactly rescaled -- but a strategy may sum them in
  an order the transform changes: a cross-sectional mean over pandas' name-sorted ``groupby``
  lands an ulp away once the names sort differently, and that is not a dependence on names. Real
  dependence on a name, a level or a date changes a selection or moves a weight by orders of
  magnitude more.

**The null-submission guard.** A strategy that never returns a valid book has nothing a transform
could change -- an empty book is identical under every transform and would pass every check -- so
when the base run has any week that is not ``valid``, every check fails, says why, and nothing else
is run. A full base with a non-valid week fails the full-IS part of every check of
``FULL_IS_CHECKS`` that runs one -- ``calendar_shift``, and ``pseudonymise`` and
``magnitude_scale`` given the caller's full base -- the same way, and no full-IS transform runs.

**Prohibited whether or not a check here sees it (R-HONEST-RESIDUALS, R-HINDSIGHT-RESIDUAL,
R-COUNTER-RESIDUAL-WORDING, R-COUNTER-WINDOW).** A strategy may not key on a symbol's name, a
price level, the calendar, the future or any data-age anchor, and may not test a count of its own
calls in a way that can change behaviour after the invariance window (behaviour periodic within
the window, or settled by its end, is allowed); the sealed twin, the secret start of the sealed
passes and the catch-up and paper records back these checks, and known limitations are recorded
by the organizer.

**Cost.** With the caller's full base (integrity full mode) a full suite is 12 runs, one worker
each, and 674 decisions: 26 (base) + 12 (future_append) + 12 (corrupt_future) + 26 (determinism) +
26 + 156 (pseudonymise: window, full IS) + 2 x 26 + 156 (calendar_shift) + 26 + 156
(magnitude_scale: window, full IS) + 26 (perturbation); integrity's two IS passes bring the full
check to 14 runs and 986 decisions. Without ``full_base`` the suite runs the full base itself and
the book checks keep to the window: 11 runs, 518 decisions. At 2 s a decision the suite is 22.5 or
17.3 minutes (full integrity 32.9); at 20 s, 3.7 or 2.9 hours (5.5); a build-time fit is paid once
per run.

Every number -- the window, the cut, the corruption range, the seeds, the shifts, the magnitude
factor, the book tolerance, the perturbation and its tolerances -- is ``POLICY.invariance``.
"""

from __future__ import annotations

import collections
import dataclasses
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.books import BookStream, check_mondays
from crypto_trade.tournament.v8.broker import DecisionStats, WorkerSpec, run_strategy
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.sdk.api import BookLimits
from crypto_trade.tournament.v8.snapshot import _libraries, build_is_mount
from crypto_trade.tournament.v8.store import (
    CORRUPTION_RANGE,
    MOUNT_PREFIX,
    CausalStore,
    GenerationError,
    StoreTransform,
)

CHECKS = (
    "future_append",
    "corrupt_future",
    "determinism",
    "pseudonymise",
    "calendar_shift",
    "magnitude_scale",
    "perturbation",
)


FULL_IS_CHECKS = ("pseudonymise", "calendar_shift", "magnitude_scale")
"""The checks that also run over the full IS, in ``CHECKS`` order: ``calendar_shift`` always (its
+1092 d shift), the book checks ``pseudonymise`` and ``magnitude_scale`` when the caller hands in
its full base (integrity full mode, R-INVARIANCE-FULL-IS). RULES.md renders its sentence from this
tuple, and a test pins it to what ``run_suite`` runs."""
_FULL_BOOK_CHECKS = tuple(name for name in FULL_IS_CHECKS if name != "calendar_shift")


class InvarianceError(RuntimeError):
    """The suite was asked for a verdict it could not honestly produce."""


@dataclasses.dataclass(frozen=True)
class CheckReport:
    """One check's verdict. ``weeks`` is how many weekly books it compared with the base run's (0
    when the null-submission guard failed it before any comparison); ``detail`` says what it
    found."""

    name: str
    passed: bool
    weeks: int
    detail: str


def pseudonym_mapping(symbols: Sequence[str], seed: int) -> dict[str, str]:
    """Aliases drawn as a **permutation**, so alphabetical position is not preserved.

    The order-preserving version of this map is the reason the check needed fixing. Renaming the
    sorted symbols in order -- ``BTCUSDT`` to ``P000USDT``, ``ETHUSDT`` to ``P001USDT`` -- leaves
    every symbol in exactly the alphabetical slot it started in. A strategy that never writes a
    ticker but writes ``sorted(context.eligible_symbols)[0]``, or weights by alphabetical rank,
    then sees the same asset in the same position before and after the rename and passes. That is
    the same hard-coded identity the check exists to catch; it is merely spelled without a string
    literal, and no source review can forbid a call to ``sorted``.

    Shuffling the alias indices closes it. Data travels with the symbol, so a strategy that reads
    the data is untouched -- ``eligible_at`` orders by liquidity rank, which travels too -- while
    one that reads the alphabet changes its book and fails, correctly: alphabetical order is an
    artifact of how the tickers were spelled, and any dependence on it is identity smuggled in
    through the sort.

    A plain shuffle is not enough, and the fixture caught it: at ``seed=42`` the draw happened to
    map the alphabetically-first symbol to the alphabetically-first alias, and the positional
    adversary sailed through again. A check whose power depends on a lucky draw is not a check, so
    the aliases are built as a **single cycle** over a random ordering of the ranks -- a derangement
    by construction, in which *no* symbol keeps its alphabetical position, for every seed.

    The generator is seeded from ``seed`` alone rather than taken from the suite's running RNG, so
    a lane can reproduce a failure from the seed on its own and the permutation does not move when
    an earlier transform changes how much randomness it consumes.

    A single symbol is the one case with no derangement; it keeps its alias, and nothing about a
    one-name universe was going to test positional identity anyway.
    """

    ordered = sorted(symbols)
    count = len(ordered)
    order = np.random.default_rng(seed).permutation(count)
    aliases = np.empty(count, dtype=int)
    # Walk the shuffled ranks as one cycle: each rank takes the alias of the next rank along it.
    # ``order[i] != order[i + 1]`` for every i when count > 1, so no rank can map to itself.
    aliases[order] = np.roll(order, -1)
    return {symbol: f"P{alias:03d}USDT" for symbol, alias in zip(ordered, aliases, strict=True)}


def run_suite(
    strategy_path: Path,
    store: CausalStore,
    mondays: Sequence[pd.Timestamp],
    *,
    worker: WorkerSpec,
    limits: BookLimits,
    runtime: StrategyRuntime,
    checks: Sequence[str] = CHECKS,
    scratch: Path | None = None,
    allow_short: bool = False,
    on_up: Callable[[Mapping[str, object]], None] | None = None,
    on_decision: Callable[[pd.Timestamp, DecisionStats], None] | None = None,
    full_window: Sequence[pd.Timestamp] | None = None,
    full_base: BookStream | None = None,
    require_proc_cpu: bool = False,
) -> list[CheckReport]:
    """Run ``checks`` on the strategy file over the window of ``mondays``; the reports come in the
    order asked.

    ``mondays`` must hold at least ``POLICY.invariance.window_mondays`` (26) Mondays; the suite
    checks the first 26. ``allow_short=True`` (tests only) accepts a shorter window, down to the
    cut's ``cut_monday`` (13).

    ``calendar_shift`` also moves the full IS by ``POLICY.invariance.full_shift_days``.
    ``full_window`` is its Mondays -- by default every Monday of ``mondays``, which is the IS when
    the caller passes the IS Mondays -- consecutive, and at least 156 of them so that the shifted
    image begins where they end (``allow_short`` accepts fewer, for tests). ``full_base`` is a pass
    of this strategy file over exactly ``full_window`` on this store that the caller already ran
    (integrity's IS pass); without it the suite runs one. Given ``full_base``, ``pseudonymise`` and
    ``magnitude_scale`` also run over the full window and compare with it; each report then names
    both parts, ``window: ...; full IS (156 Mondays): ...``, and passes only if both do.

    ``scratch`` keeps ``future_append``'s cut mount for the next suite: it is frozen under
    ``scratch/<store id>-<cut>/`` and reused by every later suite of the same store and cut, after
    it is re-hashed against its manifest. Reuse needs exactly one mount there, frozen from this
    store at this cut by the libraries now loaded (numpy, pandas, pyarrow: the bytes, and so the
    id, depend on them); anything else is refused (``InvarianceError``), never trusted or
    replaced. Without ``scratch`` the mount is frozen in a temporary directory and removed.
    **The official evaluator must pass a scratch directory the organizer owns, never one a team
    can write to**; known limitations are recorded by the organizer.

    ``on_up`` and ``on_decision`` go to every ``run_strategy`` call the suite makes -- the base run
    and each transformed run -- so a caller sees the "up" report of every worker (its Landlock
    confinement) and the cost of every decision. So does ``require_proc_cpu``: official runs pass
    ``True``, and a worker whose CPU ``/proc`` cannot measure is then refused (``LauncherError``)
    instead of falling back to the worker's own count; the kit keeps the default.

    Refused before anything runs: an unknown or repeated check (``ValueError``), a string instead
    of a sequence of checks (``TypeError``), a store that already has a transform, Mondays that
    are not strictly increasing Mondays (``ValueError``), a window shorter than the policy's (or,
    with ``allow_short``, too short to hold the cut), and, when ``corrupt_future`` is asked, a
    policy corruption range the store does not apply (``InvarianceError``); and when a full-IS
    part will run -- ``calendar_shift`` is asked, or ``pseudonymise`` or ``magnitude_scale`` with
    a ``full_base`` -- a full window that is not consecutive Mondays or is shorter than the shift
    (``InvarianceError``), or a ``full_base`` that is not a pass over exactly it (``ValueError``).
    """

    names = _requested(checks)
    if not isinstance(store, CausalStore):
        raise TypeError(f"store must be a CausalStore, got {type(store).__name__}")
    if store.transform is not None:
        raise ValueError("the suite transforms the store itself: pass the untransformed store")
    window = _window(mondays, allow_short=allow_short)
    full: tuple[pd.Timestamp, ...] = ()
    full_books = full_base is not None and not set(_FULL_BOOK_CHECKS).isdisjoint(names)
    if "calendar_shift" in names or full_books:
        given = mondays if full_window is None else full_window
        full = _full_window(given, allow_short=allow_short)
        if full_base is not None:
            _check_full_base(full_base, full)
    if "corrupt_future" in names:
        _check_corruption_range()
    suite = _Suite(
        Path(strategy_path),
        store,
        window,
        worker=worker,
        limits=limits,
        runtime=runtime,
        scratch=None if scratch is None else Path(scratch),
        on_up=on_up,
        on_decision=on_decision,
        full_window=full,
        full_base=full_base,
        require_proc_cpu=require_proc_cpu,
    )
    guard = _null_guard(suite.base)
    if guard is not None:
        return [CheckReport(name, False, 0, guard) for name in names]
    return [_RUNNERS[name](suite) for name in names]


# --------------------------------------------------------------------------------------------------
# the inputs


def _requested(checks: Sequence[str]) -> tuple[str, ...]:
    if isinstance(checks, str):
        raise TypeError(f"checks is a sequence of check names, not one string: {checks!r}")
    names = tuple(checks)
    unknown = [name for name in names if name not in CHECKS]
    if unknown:
        raise ValueError(f"unknown check(s) {unknown}; the checks are {', '.join(CHECKS)}")
    if len(set(names)) != len(names):
        raise ValueError(f"a check is named twice: {list(names)}")
    if not names:
        raise ValueError("no check was asked for")
    return names


def _window(mondays: Sequence[pd.Timestamp], *, allow_short: bool) -> tuple[pd.Timestamp, ...]:
    """The first ``window_mondays`` of ``mondays``: all of them, or with ``allow_short`` at least
    ``cut_monday`` of them."""

    policy = POLICY.invariance
    window = check_mondays(mondays)[: policy.window_mondays]
    if not allow_short and len(window) < policy.window_mondays:
        raise InvarianceError(
            f"the suite checks {policy.window_mondays} Mondays (the first IS fold), and "
            f"{len(window)} were given; allow_short=True accepts fewer, for tests only"
        )
    if len(window) < policy.cut_monday:
        raise InvarianceError(
            f"the suite needs at least {policy.cut_monday} Mondays: future_append and "
            f"corrupt_future cut the window at its Monday number {policy.cut_monday}, and "
            f"{len(window)} were given"
        )
    return window


def _full_window(mondays: Sequence[pd.Timestamp], *, allow_short: bool) -> tuple[pd.Timestamp, ...]:
    """The full IS the long shift moves: consecutive Mondays, at least as many weeks as the shift
    (or, with ``allow_short``, at least one), so the shifted image begins where they end."""

    days = POLICY.invariance.full_shift_days
    full = check_mondays(mondays)
    gaps = [b for a, b in zip(full, full[1:], strict=False) if b - a != pd.Timedelta(weeks=1)]
    if gaps:
        raise InvarianceError(
            f"the full IS calendar_shift moves must be consecutive Mondays; it skips to {gaps[0]}"
        )
    if not full or (not allow_short and len(full) * 7 < days):
        raise InvarianceError(
            f"calendar_shift moves the full IS by {days} d, so it needs {days // 7} consecutive "
            f"Mondays for the shifted image to begin where they end, and {len(full)} were given; "
            "allow_short=True accepts fewer, for tests only"
        )
    return full


def _check_full_base(full_base: BookStream, full: tuple[pd.Timestamp, ...]) -> None:
    if not isinstance(full_base, BookStream):
        raise TypeError(f"full_base must be a BookStream, got {type(full_base).__name__}")
    decided = tuple(week.decision_time for week in full_base.weeks)
    if decided != full:
        raise ValueError(
            f"full_base must be a pass over exactly the full window ({len(full)} Mondays from "
            f"{full[0]}); it decided {len(decided)}"
        )


def _check_corruption_range() -> None:
    """The store applies the corruption; the policy names it. They must agree."""

    named = tuple(POLICY.invariance.corruption_range)
    if named != tuple(CORRUPTION_RANGE):
        raise InvarianceError(
            f"POLICY.invariance.corruption_range is {named}, but the store corrupts by "
            f"U{tuple(CORRUPTION_RANGE)}: corrupt_future would not test what the policy says"
        )


class _Suite:
    """The inputs of one suite and its base run, computed once and shared by every check."""

    def __init__(
        self,
        strategy: Path,
        store: CausalStore,
        window: tuple[pd.Timestamp, ...],
        *,
        worker: WorkerSpec,
        limits: BookLimits,
        runtime: StrategyRuntime,
        scratch: Path | None,
        on_up: Callable[[Mapping[str, object]], None] | None,
        on_decision: Callable[[pd.Timestamp, DecisionStats], None] | None,
        full_window: tuple[pd.Timestamp, ...],
        full_base: BookStream | None,
        require_proc_cpu: bool = False,
    ) -> None:
        self.strategy = strategy
        self.store = store
        self.window = window
        self.scratch = scratch
        self.full_window = full_window
        self._full_base = full_base
        # R-INVARIANCE-FULL-IS: with the caller's full base (integrity full mode), pseudonymise
        # and magnitude_scale also run over the full IS, not just the window.
        self.full_books = full_base is not None
        self._options = {
            "worker": worker,
            "limits": limits,
            "runtime": runtime,
            "on_up": on_up,
            "on_decision": on_decision,
            "require_proc_cpu": require_proc_cpu,
        }
        self.base = self.run(store, window)

    def run(self, store: CausalStore, mondays: Sequence[pd.Timestamp]) -> BookStream:
        """A fresh worker's pass of the strategy over ``mondays`` on ``store``, reporting to the
        caller's ``on_up`` and ``on_decision``."""

        return run_strategy(self.strategy, store, list(mondays), **self._options)

    def full_base(self) -> BookStream:
        """The pass over the full window: the caller's, or one run now (once)."""

        if self._full_base is None:
            self._full_base = self.run(self.store, self.full_window)
        return self._full_base

    def cut(self) -> tuple[pd.Timestamp, tuple[pd.Timestamp, ...]]:
        """The cut Monday and the Mondays before it."""

        index = POLICY.invariance.cut_monday - 1
        return self.window[index], self.window[:index]


def _null_guard(base: BookStream, which: str = "the base run") -> str | None:
    """Why every check fails when ``which`` (the base run) has a week that is not ``valid``; else
    None."""

    bad = [week for week in base.weeks if week.status != "valid"]
    if not bad:
        return None
    counts = collections.Counter(week.status for week in bad)
    tally = ", ".join(f"{counts[status]} {status}" for status in sorted(counts))
    first = bad[0]
    return (
        f"null-submission guard: {which} has {len(bad)} non-valid week(s) of "
        f"{len(base.weeks)} ({tally}); first {_day(first.decision_time)}: {first.status}"
        f"{_reason(first.detail)}; an empty or invalid book can never pass"
    )


# --------------------------------------------------------------------------------------------------
# the checks


def _future_append(suite: _Suite) -> CheckReport:
    cut, before = suite.cut()
    if suite.scratch is None:
        with tempfile.TemporaryDirectory(prefix="t8-invariance-") as directory:
            other = suite.run(_cut_mount(suite.store, cut, Path(directory)), before)
    else:
        home = _mount_home(suite.scratch, suite.store, cut)
        other = suite.run(_cut_mount(suite.store, cut, home), before)
    what = f"the {len(before)} weeks before the cut at {_day(cut)}, run on a mount cut there"
    return _exact("future_append", suite.base.weeks[: len(before)], other.weeks, what)


def _mount_home(scratch: Path, store: CausalStore, cut: pd.Timestamp) -> Path:
    """Where ``scratch`` keeps the store's mount cut at ``cut``: keyed by the store's id and the
    cut."""

    return scratch / f"{store.id}-{cut:%Y%m%dT%H%MZ}"


def _cut_mount(store: CausalStore, cut: pd.Timestamp, home: Path) -> CausalStore:
    """The store's IS mount cut at ``cut``, frozen under ``home``: the one already there, or a
    new one. A kept mount is used only if it is the only one there, verifies against its
    manifest, and was frozen from this store at this cut by the libraries now loaded."""

    kept = sorted(home.glob(f"{MOUNT_PREFIX}*"))
    if len(kept) > 1:
        names = ", ".join(root.name for root in kept)
        raise InvarianceError(f"{home} keeps {len(kept)} cut mounts ({names}), not one: remove it")
    if kept:
        (root,) = kept
        try:
            mount = CausalStore.open(root)  # re-hashes every file against its manifest
        except GenerationError as error:
            raise InvarianceError(
                f"the cut mount kept at {root} does not verify ({error}): remove it"
            ) from error
        if mount.manifest["parent"] != store.id or mount.cut != cut:
            raise InvarianceError(
                f"{root} is not this store's mount cut at {cut}: it was frozen from "
                f"{mount.manifest['parent']} at {mount.cut}; remove it"
            )
        frozen_with, loaded = dict(mount.manifest["libraries"]), _libraries()
        if frozen_with != loaded:
            raise InvarianceError(
                f"{root} was frozen with {frozen_with}, and {loaded} are loaded now: a mount "
                "built today would not be this one; remove it"
            )
        return mount
    mount_id = build_is_mount(store.root, home, cut=cut)
    root = home / f"{MOUNT_PREFIX}{mount_id}"
    return CausalStore.open(root, verify=False, expected_id=mount_id)


def _corrupt_future(suite: _Suite) -> CheckReport:
    cut, before = suite.cut()
    policy = POLICY.invariance
    transform = StoreTransform(corrupt_after=cut, corrupt_seed=policy.corrupt_seed)
    other = suite.run(suite.store.with_transform(transform), before)
    low, high = policy.corruption_range
    what = (
        f"the {len(before)} weeks before the cut at {_day(cut)}, every later row x U({low:g}, "
        f"{high:g}) under seed {policy.corrupt_seed}"
    )
    return _exact("corrupt_future", suite.base.weeks[: len(before)], other.weeks, what)


def _determinism(suite: _Suite) -> CheckReport:
    other = suite.run(suite.store, suite.window)
    count = len(suite.window)
    base_sha, other_sha = suite.base.sha256(), other.sha256()
    if base_sha == other_sha:
        detail = f"identical stream sha256 {base_sha[:16]} over {count} weeks"
        return CheckReport("determinism", True, count, detail)
    found = _found(_compare(suite.base.weeks, other.weeks, tolerance=0.0), 0.0)
    detail = f"stream sha256 differs ({base_sha[:16]} vs {other_sha[:16]}); {found}"
    return CheckReport("determinism", False, count, detail)


def _pseudonymise(suite: _Suite) -> CheckReport:
    mapping = pseudonym_mapping(sorted(suite.store.names), POLICY.invariance.pseudonym_seed)
    transform = StoreTransform(rename=mapping)
    other = suite.run(suite.store.with_transform(transform), suite.window)
    back = {alias: symbol for symbol, alias in mapping.items()}
    what = f"{len(suite.window)} weeks, {len(mapping)} symbols renamed and mapped back"
    window = _book_check("pseudonymise", suite.base.weeks, other.weeks, what, rename=back)
    return _with_full_is(suite, window, transform, rename=back)


def _calendar_shift(suite: _Suite) -> CheckReport:
    tolerance = POLICY.invariance.book_tolerance
    parts, passed = [], True
    for days in POLICY.invariance.calendar_shift_days:
        shift = pd.Timedelta(days=days)
        shifted = suite.store.with_transform(StoreTransform(shift=shift))
        other = suite.run(shifted, [t0 + shift for t0 in suite.window])
        comparison = _compare(suite.base.weeks, other.weeks, tolerance=tolerance, shift=shift)
        passed = passed and comparison.differing == 0
        parts.append(f"+{days} d: {_found(comparison, tolerance)}")
    days = POLICY.invariance.full_shift_days
    head = f"+{days} d on the full IS ({len(suite.full_window)} Mondays)"
    full = suite.full_base()
    guard = _null_guard(full, "the full base")
    if guard is not None:  # no full-IS book was compared: only the window's count
        passed = False
        parts.append(f"{head}: {guard}")
        weeks = len(suite.window)
    else:
        shift = pd.Timedelta(days=days)
        shifted = suite.store.with_transform(StoreTransform(shift=shift))
        other = suite.run(shifted, [t0 + shift for t0 in suite.full_window])
        comparison = _compare(full.weeks, other.weeks, tolerance=tolerance, shift=shift)
        passed = passed and comparison.differing == 0
        parts.append(f"{head}: {_found(comparison, tolerance)}")
        weeks = len(set(suite.window) | set(suite.full_window))
    return CheckReport("calendar_shift", passed, weeks, "; ".join(parts))


def _magnitude_scale(suite: _Suite) -> CheckReport:
    factor = POLICY.invariance.magnitude_factor
    transform = StoreTransform(price_scale=factor, volume_scale=1.0 / factor)
    other = suite.run(suite.store.with_transform(transform), suite.window)
    what = (
        f"{len(suite.window)} weeks with prices x{factor:g} and base volume and OI contracts "
        f"x{1.0 / factor:g}"
    )
    window = _book_check("magnitude_scale", suite.base.weeks, other.weeks, what)
    return _with_full_is(suite, window, transform)


def _with_full_is(
    suite: _Suite,
    window: CheckReport,
    transform: StoreTransform,
    *,
    rename: Mapping[str, str] | None = None,
) -> CheckReport:
    """A book check's window report, followed -- when the caller handed in its full base -- by
    the same transform over the full IS, compared with that base (R-INVARIANCE-FULL-IS): a rule
    on names or price levels that waits past the window's 26 calls is seen there."""

    if not suite.full_books or window.name not in _FULL_BOOK_CHECKS:
        return window
    tolerance = POLICY.invariance.book_tolerance
    head = f"full IS ({len(suite.full_window)} Mondays)"
    full = suite.full_base()
    guard = _null_guard(full, "the full base")
    if guard is not None:  # no full-IS book was compared: only the window's count
        passed, found, weeks = False, guard, window.weeks
    else:
        other = suite.run(suite.store.with_transform(transform), suite.full_window)
        comparison = _compare(full.weeks, other.weeks, tolerance=tolerance, rename=rename)
        passed, found = comparison.differing == 0, _found(comparison, tolerance)
        weeks = len(set(suite.window) | set(suite.full_window))
    detail = f"window: {window.detail}; {head}: {found}"
    return CheckReport(window.name, window.passed and passed, weeks, detail)


def _perturbation(suite: _Suite) -> CheckReport:
    policy = POLICY.invariance
    transform = StoreTransform(perturb_sigma=policy.perturb_sigma, perturb_seed=policy.perturb_seed)
    other = suite.run(suite.store.with_transform(transform), suite.window)
    _aligned(suite.base.weeks, other.weeks)
    count = len(suite.window)
    same, weight, stop = _perturbation_measures(suite.base.weeks, other.weeks)
    sets_hold = same / count >= policy.perturb_min_same_symbols
    weights_hold = weight <= policy.perturb_max_mean_abs_weight
    stops_hold = stop <= policy.perturb_max_mean_abs_stop
    detail = (
        f"symbol sets identical in {same}/{count} weeks ({same / count:.1%}, at least "
        f"{policy.perturb_min_same_symbols:.0%} needed: {_verdict(sets_hold)}); mean |dw| "
        f"{weight:.3g} (at most {policy.perturb_max_mean_abs_weight:g}: "
        f"{_verdict(weights_hold)}); mean |dstop| {stop:.3g} (at most "
        f"{policy.perturb_max_mean_abs_stop:g}: {_verdict(stops_hold)})"
    )
    passed = sets_hold and weights_hold and stops_hold
    return CheckReport("perturbation", passed, count, detail)


_RUNNERS: Mapping[str, Callable[[_Suite], CheckReport]] = {
    "future_append": _future_append,
    "corrupt_future": _corrupt_future,
    "determinism": _determinism,
    "pseudonymise": _pseudonymise,
    "calendar_shift": _calendar_shift,
    "magnitude_scale": _magnitude_scale,
    "perturbation": _perturbation,
}


# --------------------------------------------------------------------------------------------------
# comparisons


@dataclasses.dataclass(frozen=True)
class _Comparison:
    """Two runs, week by week: how many weeks differ beyond the tolerance and the first of them,
    and the largest |dw| and |dstop| over the names both runs hold in weeks of equal status."""

    weeks: int
    differing: int
    first: str | None
    max_weight: float
    max_stop: float

    @property
    def identical(self) -> bool:
        return self.differing == 0 and self.max_weight == 0.0 and self.max_stop == 0.0

    @property
    def moves(self) -> str:
        return f"max |dw| {self.max_weight:.3g}, max |dstop| {self.max_stop:.3g}"


def _exact(
    name: str, base: Sequence[WeekBook], other: Sequence[WeekBook], what: str
) -> CheckReport:
    """An exact check's report: ``==`` on every week's status and positions."""

    comparison = _compare(base, other, tolerance=0.0)
    passed = comparison.differing == 0
    detail = f"identical: {what}" if passed else _found(comparison, 0.0)
    return CheckReport(name, passed, comparison.weeks, detail)


def _book_check(
    name: str,
    base: Sequence[WeekBook],
    other: Sequence[WeekBook],
    what: str,
    *,
    rename: Mapping[str, str] | None = None,
) -> CheckReport:
    """A book check's report: every week the same status and symbol set, and every |dw| and
    |dstop| within ``POLICY.invariance.book_tolerance``."""

    tolerance = POLICY.invariance.book_tolerance
    comparison = _compare(base, other, tolerance=tolerance, rename=rename)
    passed = comparison.differing == 0
    if not passed:
        detail = _found(comparison, tolerance)
    elif comparison.identical:
        detail = f"identical: {what}"
    else:
        detail = f"within {tolerance:g}: {what} ({comparison.moves})"
    return CheckReport(name, passed, comparison.weeks, detail)


def _compare(
    base: Sequence[WeekBook],
    other: Sequence[WeekBook],
    *,
    tolerance: float,
    rename: Mapping[str, str] | None = None,
    shift: pd.Timedelta | None = None,
) -> _Comparison:
    """Each week of ``other`` against the base run's, its symbols mapped through ``rename``; a
    week differs when its status or symbol set does, or a weight or stop moves beyond
    ``tolerance`` (0 is ``==``)."""

    _aligned(base, other, shift)
    differing, first = 0, None
    max_weight = max_stop = 0.0
    for week, transformed in zip(base, other, strict=True):
        difference, weight, stop = _week_difference(week, transformed, rename, tolerance)
        max_weight, max_stop = max(max_weight, weight), max(max_stop, stop)
        if difference is not None:
            differing += 1
            if first is None:
                first = f"{_day(week.decision_time)}: {difference}"
    return _Comparison(len(base), differing, first, max_weight, max_stop)


def _aligned(
    base: Sequence[WeekBook], other: Sequence[WeekBook], shift: pd.Timedelta | None = None
) -> None:
    """A transformed run decides exactly the base run's Mondays (moved by ``shift``)."""

    offset = pd.Timedelta(0) if shift is None else shift
    if len(base) != len(other) or any(
        week.decision_time + offset != transformed.decision_time
        for week, transformed in zip(base, other, strict=False)
    ):
        raise InvarianceError(
            f"a transformed run did not decide the Mondays it was given: {len(other)} weeks for "
            f"the base run's {len(base)}"
        )


def _week_difference(
    base: WeekBook, other: WeekBook, rename: Mapping[str, str] | None, tolerance: float
) -> tuple[str | None, float, float]:
    """What differs beyond ``tolerance`` between two weeks -- status, symbols, weights or stops --
    or None; and the week's largest |dw| and |dstop| over the names both hold."""

    if base.status != other.status:
        reason = f"{base.status} in the base run, {other.status} in the transformed run"
        return reason + _reason(other.detail), 0.0, 0.0
    before, after = _positions(base, None), _positions(other, rename)
    common = before.keys() & after.keys()
    weights = {s: abs(before[s][0] - after[s][0]) for s in common}
    stops = {s: abs(before[s][1] - after[s][1]) for s in common}
    largest = (max(weights.values(), default=0.0), max(stops.values(), default=0.0))
    lost, gained = sorted(before.keys() - after.keys()), sorted(after.keys() - before.keys())
    if lost or gained:
        found = (
            f"symbols differ: {_names(lost)} only in the base run, {_names(gained)} only in the "
            "transformed run"
        )
        return found, *largest
    parts = []
    moved = [delta for delta in weights.values() if not delta <= tolerance]
    if moved:
        parts.append(f"weights differ on {len(moved)} name(s), max |dw| {max(moved):.3g}")
    moved = [delta for delta in stops.values() if not delta <= tolerance]
    if moved:
        parts.append(f"stops differ on {len(moved)} name(s), max |dstop| {max(moved):.3g}")
    return ("; ".join(parts) or None), *largest


def _positions(week: WeekBook, rename: Mapping[str, str] | None) -> dict[str, tuple[float, float]]:
    """A week's positions as ``{symbol: (weight, stop)}``, symbols mapped through ``rename``; a
    week without a book has none."""

    names = rename or {}
    positions = () if week.book is None else week.book.positions
    return {names.get(p.symbol, p.symbol): (float(p.weight), float(p.stop)) for p in positions}


def _held(week: WeekBook) -> dict[str, tuple[float, float]]:
    """What the engine holds for a week: its valid book, or nothing -- a week that is not valid
    is a cash week, whatever book it rejected."""

    if week.status != "valid":  # a valid week always carries its book
        return {}
    return {p.symbol: (float(p.weight), float(p.stop)) for p in week.book.positions}


def _perturbation_measures(
    base: Sequence[WeekBook], other: Sequence[WeekBook]
) -> tuple[int, float, float]:
    """Weeks with identical symbol sets; the mean |dw| over each week's union of names (zero
    weight where a book lacks the name); the mean |dstop| over each week's common names
    (infinite when no week has one)."""

    same = 0
    weights: list[float] = []
    stops: list[float] = []
    for week, perturbed in zip(base, other, strict=True):
        before, after = _held(week), _held(perturbed)
        same += before.keys() == after.keys()
        for symbol in before.keys() | after.keys():
            weights.append(abs(before.get(symbol, (0.0,))[0] - after.get(symbol, (0.0,))[0]))
        for symbol in before.keys() & after.keys():
            stops.append(abs(before[symbol][1] - after[symbol][1]))
    weight = math.fsum(weights) / len(weights) if weights else 0.0
    stop = math.fsum(stops) / len(stops) if stops else math.inf
    return same, weight, stop


# --------------------------------------------------------------------------------------------------
# words


def _found(comparison: _Comparison, tolerance: float) -> str:
    """``identical``; ``within <tolerance> (<the largest moves>)``; or how many weeks differ and
    the first difference -- a status or symbol-set change before any move -- followed, for a
    tolerance, by the largest moves over the names both runs held."""

    if comparison.differing:
        counted = f"{comparison.differing} of {comparison.weeks} weeks differ"
        if not tolerance:
            return f"{counted}; first {comparison.first}"
        return (
            f"{counted} beyond {tolerance:g}; first {comparison.first} "
            f"[over common names: {comparison.moves}]"
        )
    if comparison.identical:
        return "identical"
    return f"within {tolerance:g} ({comparison.moves})"


def _day(stamp: pd.Timestamp) -> str:
    return f"{stamp:%Y-%m-%d}"


def _reason(detail: str) -> str:
    """`` (<the detail's last non-empty line>)`` -- a traceback's exception, a refusal's
    violations, a limit's breach -- or nothing."""

    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    return f" ({lines[-1]})" if lines else ""


def _names(symbols: list[str]) -> str:
    if not symbols:
        return "none"
    shown = ", ".join(symbols[:3])
    return shown if len(symbols) <= 3 else f"{shown} and {len(symbols) - 3} more"


def _verdict(holds: bool) -> str:
    return "ok" if holds else "FAILED"


__all__ = [
    "CHECKS",
    "FULL_IS_CHECKS",
    "CheckReport",
    "InvarianceError",
    "pseudonym_mapping",
    "run_suite",
]
