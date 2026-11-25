"""Integrity: is a strategy file fit to be scored? (spec §6; plan Task 20).

Shared by the team kit (``check``, ``integrity``, ``submit``) and the official evaluator (ruling
R-KIT-INTEGRITY): it imports only modules the kit ships, never ``official``. Every failure it
reports is strategy-linked; an organizer fault (``broker.LauncherError``: the worker failed before
any strategy code ran; ``context.LeakError``: the store served a row it may not) is never a
verdict and propagates.

The file's bytes are read once. Those bytes are reviewed, and those bytes run: they are staged as
``strategy.py``, alone in a temporary directory of the caller's (the broker refuses a submission
directory holding anything else, R-STRATEGY-FROM-SOURCE), for every pass and the suite.

``quick``
    The source review (``source_review.review``, with the base assets a strategy could see by the
    last IS Monday) and one pass of the strategy over every IS Monday, every book of which must be
    ``valid``.
``full``
    ``quick``, the invariance suite on its default sub-range (``invariance.run_suite`` takes the
    first ``POLICY.invariance.window_mondays`` of the IS Mondays: the first IS fold), and
    determinism over the *whole* IS: a second complete pass whose stream must hash the same as the
    first (``DETERMINISM_IS``). The quick pass is handed to the suite as its ``full_base``, so
    every check of ``invariance.FULL_IS_CHECKS`` also runs over the whole IS and compares with it:
    ``calendar_shift`` moves the whole IS by ``POLICY.invariance.full_shift_days``, and
    ``pseudonymise`` and ``magnitude_scale`` rename and rescale it (R-CALENDAR-FULL-SHIFT,
    R-INVARIANCE-FULL-IS). The suite's own ``determinism`` sees only its window; a strategy that
    turns nondeterministic later fails those full-IS parts and ``DETERMINISM_IS``.

**CPU.** ``cpu_seconds_max`` is the most CPU one decision took, in seconds: the largest
``DecisionStats.cpu_seconds`` the broker reported (``on_decision``) for the decisions integrity
ran -- the passes over the IS Mondays and, in ``full``, every run of the invariance suite -- the
quantity ``cpu_seconds_per_decision`` limits. A pass handed in (``is_pass``) brings only its IS
decisions. ``NaN`` when no decision ran (``null`` in JSON).

**Landlock.** ``on_up`` is handed to every worker this module starts, the suite's included; the
broker calls it before any strategy byte runs. Integrity itself only reports the ABIs (the kit
is informative); a caller that requires confinement raises from ``on_up``.
"""

from __future__ import annotations

import dataclasses
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal

import pandas as pd

from crypto_trade.tournament.v9 import source_review
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.broker import (
    STRATEGY_FILE,
    DecisionStats,
    WorkerSpec,
    run_strategy,
)
from crypto_trade.tournament.v9.engine import WeekBook
from crypto_trade.tournament.v9.invariance import CheckReport, run_suite
from crypto_trade.tournament.v9.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v9.sdk.api import BookLimits
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.source_review import Finding
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.windows import Stage, stage_bounds, stage_mondays

MODES = ("quick", "full")
DETERMINISM_IS = "determinism_is"
"""The name of the full-IS determinism check, after the suite's own checks in ``checks``."""

UNPARSEABLE = "unparseable"
"""The finding of a source that does not parse (or decode): nothing about it can be reviewed."""

QUOTE_ASSET = "USDT"


@dataclasses.dataclass(frozen=True)
class IntegrityReport:
    """The verdict on one strategy file. ``invalid_weeks`` are the ISO decision times of the IS
    weeks that were not ``valid``; ``checks`` are the suite's reports then ``DETERMINISM_IS``
    (``full`` only); ``detail`` says what was checked and what was found."""

    passed: bool
    source_findings: tuple[Finding, ...]
    invalid_weeks: tuple[str, ...]
    checks: tuple[CheckReport, ...]
    cpu_seconds_max: float
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise TypeError(f"passed must be a bool, got {self.passed!r}")
        for name in ("source_findings", "invalid_weeks", "checks"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(self, "cpu_seconds_max", float(self.cpu_seconds_max))

    def as_dict(self) -> dict[str, object]:
        """Strict JSON (ruling R-JOURNAL-NAN): an unmeasured CPU is ``None``."""

        return strict_json(
            {
                "passed": self.passed,
                "source_findings": [finding.as_dict() for finding in self.source_findings],
                "invalid_weeks": list(self.invalid_weeks),
                "checks": [dataclasses.asdict(check) for check in self.checks],
                "cpu_seconds_max": self.cpu_seconds_max,
                "detail": self.detail,
            }
        )  # type: ignore[return-value]


@dataclasses.dataclass(frozen=True)
class StrategyPass:
    """One worker pass of a strategy: its stream, the broker's ``DecisionStats`` of every decision
    a worker ran, by decision time (``broker.run_strategy``'s ``on_decision``), and the Landlock
    report of every worker that came up, in start order (its ``on_up``)."""

    stream: BookStream
    decisions: tuple[tuple[pd.Timestamp, DecisionStats], ...]
    landlock: tuple[object, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "landlock", tuple(self.landlock))

    @property
    def cpu_seconds_max(self) -> float:
        """The most CPU one decision took; ``NaN`` when no decision ran."""

        return max(
            (stats.cpu_seconds for _, stats in self.decisions if not math.isnan(stats.cpu_seconds)),
            default=math.nan,
        )

    def before(self, end: pd.Timestamp) -> StrategyPass:
        """The weeks and decision stats before ``end`` (the official pass cut at the IS end); the
        Landlock reports are kept whole."""

        return StrategyPass(
            BookStream(tuple(week for week in self.stream.weeks if week.decision_time < end)),
            tuple((t0, stats) for t0, stats in self.decisions if t0 < end),
            self.landlock,
        )


def policy_limits() -> BookLimits:
    """``POLICY.limits`` as the SDK's ``BookLimits``, the type the broker and validator take."""

    return BookLimits(**dataclasses.asdict(POLICY.limits))


def is_mondays(store: CausalStore) -> tuple[pd.Timestamp, ...]:
    """The IS Mondays, once ``store`` is known to hold the whole IS stage."""

    start, end = stage_bounds(Stage.IS)
    if store.start > start or store.end < end:
        raise ValueError(
            f"integrity runs over the whole IS stage [{start}, {end}), but the store holds "
            f"[{store.start}, {store.end})"
        )
    return tuple(stage_mondays(Stage.IS))


def asset_names(store: CausalStore) -> frozenset[str]:
    """The base assets of every symbol a strategy could see by the last IS Monday: past members,
    noticed symbols and the benchmarks. The IS mount and the full generation answer it alike, so
    the kit and every official stage review a source against the same names."""

    last = is_mondays(store)[-1]
    return frozenset(_base_asset(symbol) for symbol in store.exposed_symbols(last))


def strategy_pass(
    strategy_path: Path,
    store: CausalStore,
    mondays: Sequence[pd.Timestamp],
    *,
    worker: WorkerSpec,
    limits: BookLimits | None = None,
    runtime: StrategyRuntime | None = None,
    stderr: Path | None = None,
    on_up: Callable[[Mapping[str, object]], None] | None = None,
    require_proc_cpu: bool = False,
) -> StrategyPass:
    """``broker.run_strategy`` over ``mondays``, keeping the broker's ``DecisionStats`` of every
    decision and every worker's Landlock report. A ``LauncherError`` or ``LeakError`` propagates:
    it is the organizer's fault, never a week. ``on_up`` sees each worker's "up" report, before
    any strategy byte runs, after it is recorded; whatever it raises stops the pass."""

    decisions: list[tuple[pd.Timestamp, DecisionStats]] = []
    landlock: list[object] = []

    def started(report: Mapping[str, object]) -> None:
        landlock.append(report.get("landlock"))
        if on_up is not None:
            on_up(report)

    def decided(t0: pd.Timestamp, stats: DecisionStats) -> None:
        decisions.append((t0, stats))

    stream = run_strategy(
        Path(strategy_path),
        store,
        list(mondays),
        limits=policy_limits() if limits is None else limits,
        runtime=POLICY.runtime if runtime is None else runtime,
        worker=worker,
        stderr=stderr,
        on_up=started,
        on_decision=decided,
        require_proc_cpu=require_proc_cpu,
    )
    return StrategyPass(stream, tuple(decisions), tuple(landlock))


def run_integrity(
    strategy_path: Path,
    store: CausalStore,
    *,
    mode: Literal["quick", "full"],
    worker: WorkerSpec,
    limits: BookLimits | None = None,
    runtime: StrategyRuntime | None = None,
    scratch: Path | None = None,
    is_pass: StrategyPass | None = None,
    on_up: Callable[[Mapping[str, object]], None] | None = None,
    require_proc_cpu: bool = False,
) -> IntegrityReport:
    """Check the strategy file at ``strategy_path`` on ``store``, which must hold the whole IS.

    The file's bytes are read once, reviewed, and staged as ``strategy.py`` alone in a temporary
    directory for every run here. ``is_pass`` is a pass of these bytes over exactly the IS Mondays
    on this store with this worker that the caller already ran (the official evaluator's
    continuous pass, cut at the IS end): it is the ``quick`` pass, and the first of ``full``'s two
    determinism runs, instead of another.
    ``scratch`` is handed to ``invariance.run_suite`` (it keeps the suite's cut mount). ``limits``
    and ``runtime`` default to the policy's. ``on_up`` sees the "up" report of every worker started
    here, the suite's included, before any strategy byte runs; the Landlock reports are only
    described in ``detail``, never judged: confinement is the caller's requirement, not the
    strategy's fault. ``require_proc_cpu`` goes to the broker for every run made here, the IS
    passes and each of the suite's (``invariance.run_suite``): official runs pass ``True``
    (``/proc`` unreadable: ``LauncherError``); the kit keeps the default and falls back to the
    worker's own CPU where ``/proc`` is hidden.
    """

    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    source = Path(strategy_path).read_bytes()
    limits = policy_limits() if limits is None else limits
    runtime = POLICY.runtime if runtime is None else runtime
    mondays = is_mondays(store)
    findings, source_ok = _review(source, store)
    if is_pass is not None:
        _check_pass(is_pass, mondays)

    with tempfile.TemporaryDirectory(prefix="t9-integrity-") as directory:
        strategy = stage_source(source, Path(directory))

        def run() -> StrategyPass:
            return strategy_pass(
                strategy,
                store,
                mondays,
                worker=worker,
                limits=limits,
                runtime=runtime,
                on_up=on_up,
                require_proc_cpu=require_proc_cpu,
            )

        first = run() if is_pass is None else is_pass
        _check_pass(first, mondays)
        timed = [first.cpu_seconds_max]
        landlock = list(first.landlock)
        checks: list[CheckReport] = []
        suite_cpu: list[float] = []
        if mode == "full":
            checks.extend(
                run_suite(
                    strategy,
                    store,
                    list(mondays),
                    worker=worker,
                    limits=limits,
                    runtime=runtime,
                    scratch=None if scratch is None else Path(scratch),
                    on_up=on_up,
                    on_decision=lambda t0, stats: suite_cpu.append(stats.cpu_seconds),
                    # R-CALENDAR-FULL-SHIFT, R-INVARIANCE-FULL-IS: every full-IS part of the suite
                    # (invariance.FULL_IS_CHECKS: the +1092 d shift, the full-IS rename and
                    # rescale) compares with the IS pass already run here, so the suite runs no
                    # second base for them.
                    full_window=list(mondays),
                    full_base=first.stream,
                    require_proc_cpu=require_proc_cpu,
                )
            )
            timed.append(max((c for c in suite_cpu if not math.isnan(c)), default=math.nan))
            second = run()
            _check_pass(second, mondays)
            checks.append(_determinism(first.stream, second.stream))
            timed.append(second.cpu_seconds_max)
            landlock.extend(second.landlock)
    bad = [week for week in first.stream.weeks if week.status != "valid"]
    observed = [value for value in timed if not math.isnan(value)]
    cpu = max(observed) if observed else math.nan
    passed = source_ok and not bad and all(check.passed for check in checks)
    return IntegrityReport(
        passed=passed,
        source_findings=tuple(findings),
        invalid_weeks=tuple(week.decision_time.isoformat() for week in bad),
        checks=tuple(checks),
        cpu_seconds_max=cpu,
        detail=_detail(mode, passed, findings, source_ok, bad, len(mondays), checks, cpu, landlock),
    )


def stage_source(source: bytes, directory: Path) -> Path:
    """Write ``source`` as ``directory/strategy.py``, the directory's only entry, and return its
    path: the one shape of submission the broker runs (R-STRATEGY-FROM-SOURCE)."""

    directory = Path(directory)
    if any(directory.iterdir()):
        raise ValueError(f"{directory} must be empty: {STRATEGY_FILE} is staged alone")
    path = directory / STRATEGY_FILE
    path.write_bytes(source)
    return path


# --------------------------------------------------------------------------------------------------
# helpers


def _base_asset(symbol: str) -> str:
    """``BTCUSDT`` -> ``BTC``; a later life ``XUSDT@20240115`` -> ``X``."""

    ticker = symbol.split("@", 1)[0]
    if ticker.endswith(QUOTE_ASSET) and len(ticker) > len(QUOTE_ASSET):
        return ticker[: -len(QUOTE_ASSET)]
    return ticker


def _review(source: bytes, store: CausalStore) -> tuple[list[Finding], bool]:
    """The source review's findings and verdict. A source that does not parse or decode is one
    ``UNPARSEABLE`` finding and fails (it is not a review kind, so ``source_review.passed`` would
    not see it)."""

    try:
        text = source.decode("utf-8")
        findings = source_review.review(text, asset_names=asset_names(store))
    except (source_review.SourceReviewError, UnicodeDecodeError) as error:
        return [Finding(UNPARSEABLE, 0, str(error))], False
    return findings, source_review.passed(findings)


def _check_pass(run: StrategyPass, mondays: Sequence[pd.Timestamp]) -> None:
    if not isinstance(run, StrategyPass):
        raise TypeError(f"a pass is a StrategyPass, got {type(run).__name__}")
    found = [week.decision_time for week in run.stream.weeks]
    if found != list(mondays):
        raise ValueError(
            f"a pass for integrity covers exactly the {len(mondays)} IS Mondays; this one has "
            f"{len(found)} decisions from {found[0] if found else 'none'}"
        )
    stray = sorted({t0 for t0, _ in run.decisions} - set(mondays))
    if stray:
        raise ValueError(
            f"a pass for integrity has decision stats only for IS Mondays; {len(stray)} are not "
            f"(first {stray[0]})"
        )


def _determinism(first: BookStream, second: BookStream) -> CheckReport:
    a, b = first.sha256(), second.sha256()
    if a == b:
        detail = (
            f"two complete passes over the {len(first.weeks)} IS Mondays gave the same stream "
            f"(sha256 {a[:12]})"
        )
        return CheckReport(DETERMINISM_IS, True, len(first.weeks), detail)
    differ = next(
        (
            x.decision_time
            for x, y in zip(first.weeks, second.weeks, strict=True)
            if BookStream((x,)).sha256() != BookStream((y,)).sha256()
        ),
        None,
    )
    day = "an unknown week" if differ is None else differ.date().isoformat()
    detail = (
        f"two complete passes over the {len(first.weeks)} IS Mondays differ (sha256 {a[:12]} vs "
        f"{b[:12]}), first on {day}: the strategy is not deterministic"
    )
    return CheckReport(DETERMINISM_IS, False, len(first.weeks), detail)


def _detail(
    mode: str,
    passed: bool,
    findings: Sequence[Finding],
    source_ok: bool,
    bad: Sequence[WeekBook],
    weeks: int,
    checks: Sequence[CheckReport],
    cpu: float,
    landlock: Sequence[object],
) -> str:
    lines = [f"integrity {mode}: {'passed' if passed else 'FAILED'}"]
    if source_ok:
        lines.append("source review: passed")
    else:
        lines.append(f"source review: refused ({source_review.describe(findings)})")
    if not bad:
        lines.append(f"IS weeks: all {weeks} valid")
    else:
        first = bad[0]
        reason = first.detail.strip().splitlines()[0] if first.detail.strip() else first.status
        lines.append(
            f"IS weeks: {len(bad)} of {weeks} not valid; first {first.decision_time.date()} "
            f"{first.status}: {reason}"
        )
    for check in checks:
        lines.append(f"{check.name}: {'passed' if check.passed else 'FAILED'} ({check.detail})")
    measured = "no decision ran" if math.isnan(cpu) else f"{cpu:.2f} s"
    lines.append(
        f"cpu_seconds_max: {measured} (the broker's per-decision CPU, the largest over the IS "
        "passes and the invariance suite's runs)"
    )
    reports = list(dict.fromkeys(str(report) for report in landlock))
    confinement = ", ".join(f"ABI {r}" if r.isdigit() else r for r in reports) or "no worker ran"
    lines.append(f"worker landlock: {confinement} (informative)")
    return "\n".join(lines)


__all__ = [
    "DETERMINISM_IS",
    "MODES",
    "QUOTE_ASSET",
    "UNPARSEABLE",
    "IntegrityReport",
    "StrategyPass",
    "asset_names",
    "is_mondays",
    "policy_limits",
    "run_integrity",
    "stage_source",
    "strategy_pass",
]
