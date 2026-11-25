# Forked from src/crypto_trade/tournament/v6/desk/parity.py @ 0490bfd7 (the states and the rule that
# an operational failure is never a parity break are kept; what changed: two parities instead of
# one -- path parity replays the engine from the published books over the whole ledger, every tick,
# and decision parity replays decide() over every past week, as its own daily job -- each a
# ``ParityReport``; the frozen-reference check becomes the catch-up bridge's; ``desk_parity`` reads
# the V8 status file).
"""One definition of "does the paper desk still agree with the backtest" (spec §10; Task 34).

Two parities, one module. The tick, the CLI, the healthcheck and the digest all import these
functions -- the same functions, not independently-derived opinions -- so the integrity report and
the performance report cannot disagree about whether a desk has diverged from the engine it is
supposed to *be*. A second implementation of "what counts as a parity break" is precisely how the
guarantee stops holding.

**Path parity** (every tick; cheap: ``decide()`` is not called). The engine is replayed in one
batch, ``engine.simulate`` -- in segments at the adopted forward terminations
(``paper.simulate_member``) -- from the launch, every member flat at its share of the initial
equity, over the published books and the adopted forward exits and terminations, through the
checkpoint. Every published row must be what the batch produces: each member's hourly mark and
cash, daily return, fill, funding charge, event (both sides stably sorted by time, symbol and kind)
and position, to ``POLICY.paper.parity_tolerance`` (relative); the final engine states exactly;
the desk's rows the exact ``math.fsum`` of its members' (the sleeves sum exactly). The ``exits`` and
``terminations`` ledgers must follow their adoption rules against the published hours, their
recorded facts must be the store's and the detector's, and every forward fact available by the
checkpoint must be adopted. And V6's frozen-reference check: the catch-up bridge, re-simulated from
the frozen books (a vetoed sleeve's: flat cash), must still be the bridge ledger.

**Decision parity** (``decision_parity``: its own daily job, with its own budget; every Monday's
decision replays it too). Every member's ``decide()`` is replayed in one worker session from the
secret start through the last published Monday -- the Monday decision through the shared cache when
it holds that replay, the daily proof never (it re-calls ``decide()``: fix round 2) -- and each
published-valid week must reproduce its book exactly (vetoed weeks skipped; a member vetoed
throughout is not replayed). A week whose worker was lost (a timeout, a memory death, any death:
rulings R-TIMEOUT-SKIP and R-WORKER-LOST; ``worker_lost`` in the books, the broker's own words in
the frozen stream) is final, a cash week: every replay skips it and never calls ``decide()`` for it,
as the live worker's restart did (the broker's ``skip``), so the strategy's state evolves through
the same calls live and in replay; a week whose ``decide()`` returned is replayed. Any difference is
BROKEN -- there is no waiver -- and blocks publishing (``decision.json`` BROKEN) until a full proof
-- this replay, passing -- clears it. A replay that times out on a published-valid week is retried
``POLICY.paper.flip_retries`` times, never from the cache, then recorded UNVERIFIED (cause
``timeout-flip``): publishing continues, and the proof alerts once
``POLICY.paper.unverified_alert_days`` consecutive days were UNVERIFIED.

**BROKEN is sticky** (ruling R-BROKEN-STICKY). Only a passing proof (OK) replaces a BROKEN
``decision.json``: a proof cut short by its budget, a timeout flip, anything incomplete is recorded
in the status file's ``proof`` and leaves BROKEN -- and the block -- in force
(``record_decision``).

States
------
``OK``
    The replay reproduced the record through ``verified_through``.
``BROKEN``
    The replay genuinely disagreed with the record. **The worst state a desk can report.** It
    outranks every other class; escalate above an ordinary failed tick.
``UNVERIFIED``
    Nothing published yet (path), no proof yet, or a proof that could not finish (a timeout flip
    twice, its budget spent): an operational state, never a break.

An operational failure -- a busy lock, a worker that did not start, a proof out of time -- is never
parity-broken. Conflating a transient failure with a genuine divergence would make the strongest
signal in the system noisy, and a noisy alarm is the one that gets ignored on the day it matters.
"""

from __future__ import annotations

import dataclasses
import json
import math
import time as clock_
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8.broker import WorkerSpec
from crypto_trade.tournament.v8.desk import forward, paper, records, replay
from crypto_trade.tournament.v8.desk.common import exclusive
from crypto_trade.tournament.v8.desk.ledger import AVAILABLE, AppendInvarianceError
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    CheckpointError,
    DecisionParityError,
    DeploymentDriftError,
    DeskParityError,
    DeskRefusalError,
    DeskTransientError,
    HistoricalParityError,
    PathParityError,
)
from crypto_trade.tournament.v8.desk.paper import (
    LATENCY,
    WEEK,
    Desk,
    bridge_reference,
    cash_path,
    member_weeks,
    open_desk,
    simulate_member,
    tolerance_equal,
    vetoed_weeks,
)
from crypto_trade.tournament.v8.engine import EngineState, SimResult
from crypto_trade.tournament.v8.lifecycle import life_ticker
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.store import CausalStore, GenerationError
from crypto_trade.tournament.v8.windows import mondays, utc

OK = "OK"
BROKEN = "BROKEN"
UNVERIFIED = "UNVERIFIED"
TIMEOUT_FLIP = "timeout-flip"  # an UNVERIFIED replay: it timed out on a published-valid week
OUT_OF_BUDGET = "out-of-budget"  # an UNVERIFIED proof: its job's deadline ended it
PATH = "path"
DECISION = "decision"
# Exception names that mean a replay disagreed with the record, as opposed to failing.
PARITY_BREAKING = frozenset(
    {
        DeskParityError.__name__,
        PathParityError.__name__,
        DecisionParityError.__name__,
        HistoricalParityError.__name__,
        AppendInvarianceError.__name__,
    }
)
_MAX_LISTED = 20  # mismatches kept in a report


class DeskBusyError(DeskTransientError):
    """Another job holds the desk's lock: refused, never queued."""


@dataclasses.dataclass(frozen=True)
class ParityReport:
    """One parity verdict."""

    kind: str  # PATH or DECISION
    state: str  # OK, BROKEN or UNVERIFIED
    verified_through: pd.Timestamp | None  # the checkpoint time (path), the last Monday (decision)
    detail: str
    mismatches: tuple[str, ...] = ()
    streams: Mapping[str, str] = dataclasses.field(default_factory=dict)  # member -> replay sha
    cause: str = ""  # an UNVERIFIED verdict's: TIMEOUT_FLIP or OUT_OF_BUDGET

    @property
    def broken(self) -> bool:
        return self.state == BROKEN

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "state": self.state,
            "verified_through": records.iso(self.verified_through),
            "detail": self.detail,
            "mismatches": list(self.mismatches),
            "streams": dict(self.streams),
            "cause": self.cause,
        }

    def line(self) -> str:
        through = "—" if self.verified_through is None else self.verified_through.isoformat()
        return f"{self.kind} parity {self.state:<10} verified_through {through}  {self.detail}"


def locked(desk_root: Path):
    """Hold the desk's lock (fcntl, non-blocking), or raise ``DeskBusyError``. A directory that
    holds no deployed desk is ``DeploymentDriftError``: no lock file is ever created for it."""

    root = Path(desk_root)
    if not (root / records.DESK_FILE).is_file():
        raise DeploymentDriftError(f"{root} holds no {records.DESK_FILE}: not a deployed desk")
    return exclusive(root / records.LOCK, DeskBusyError, "job")


# --------------------------------------------------------------------------------------------------
# path parity


def _same(a: object, b: object) -> bool:
    missing_a, missing_b = bool(pd.isna(a)), bool(pd.isna(b))
    if missing_a or missing_b:
        return missing_a and missing_b
    return bool(a == b)


def _frame_problems(name: str, ours: pd.DataFrame, theirs: pd.DataFrame) -> list[str]:
    """Row-by-row differences of two frames with the same columns: numbers to the tolerance,
    everything else exactly."""

    if len(ours) != len(theirs):
        return [f"{name}: {len(ours)} published rows, the batch replay has {len(theirs)}"]
    problems = []
    for column in theirs.columns:
        mine, batch = ours[column].tolist(), theirs[column].tolist()
        numeric = pd.api.types.is_float_dtype(theirs[column])
        for row, (a, b) in enumerate(zip(mine, batch, strict=True)):
            same = tolerance_equal(float(a), float(b)) if numeric else _same(a, b)
            if not same:
                problems.append(f"{name} row {row} {column}: published {a!r}, replay {b!r}")
                break
    return problems


def _sorted_events(frame: pd.DataFrame) -> pd.DataFrame:
    """The carries' rule: concatenate, then a stable re-sort by (time, symbol, kind)."""

    return frame.sort_values(["time", "symbol", "kind"], kind="mergesort").reset_index(drop=True)


def _member_rows(frame: pd.DataFrame, member: str, drop: Sequence[str]) -> pd.DataFrame:
    rows = frame[frame["member"] == member]
    if "seq" in rows.columns:
        rows = rows.sort_values("seq", kind="mergesort")
    return rows.drop(columns=[*drop, AVAILABLE]).reset_index(drop=True)


def _member_problems(
    desk: Desk,
    member: str,
    result: SimResult,
    ledgers: Mapping[str, pd.DataFrame],
    state: EngineState | None,
) -> list[str]:
    problems: list[str] = []
    where = f"{member}"
    hourly = ledgers["hourly"]
    rows = hourly[hourly["member"] == member].sort_values("time", kind="mergesort")
    marks = result.hourly_equity
    if list(rows["time"]) != list(marks.index):
        problems.append(
            f"{where} hourly: published {len(rows)} hours, the batch replay has {len(marks)}"
        )
    else:
        cash = [value for _, value in cash_path(result, desk.config(member).initial_equity)]
        for time, equity, held, batch, derived in zip(
            rows["time"], rows["equity"], rows["cash"], marks.to_numpy(), cash, strict=True
        ):
            if not tolerance_equal(float(equity), float(batch)):
                problems.append(f"{where} hourly {time}: equity {equity!r}, replay {batch!r}")
                break
            if not tolerance_equal(float(held), float(derived)):
                problems.append(f"{where} hourly {time}: cash {held!r}, replay {derived!r}")
                break
    batch = {
        "fills": result.fills,
        "funding": result.funding,
        "events": _sorted_events(result.events),
        "positions": result.weekly_positions,
    }
    for name in records.ENGINE_LEDGERS:
        ours = _member_rows(ledgers[name], member, ["member", "seq"])
        if name == "events":
            ours = _sorted_events(ours)
        problems += _frame_problems(f"{where} {name}", ours, batch[name].reset_index(drop=True))
    daily = ledgers["daily"]
    days = daily[daily["member"] == member].sort_values("day", kind="mergesort")
    returns = result.daily_returns
    if list(days["day"]) != list(returns.index):
        problems.append(f"{where} daily: published {len(days)} days, the replay has {len(returns)}")
    else:
        for day, value, batch_value in zip(
            days["day"], days["return"], returns.to_numpy(), strict=True
        ):
            if not tolerance_equal(float(value), float(batch_value)):
                problems.append(f"{where} daily {day}: return {value!r}, replay {batch_value!r}")
                break
    if state is not None and result.final_state.to_json() != state.to_json():
        problems.append(f"{where}: the checkpoint's engine state is not the batch replay's")
    return problems


def _desk_problems(desk: Desk, ledgers: Mapping[str, pd.DataFrame]) -> list[str]:
    """The desk's rows are the exact sums of its members' (spec §10: the sleeves sum exactly)."""

    problems = []
    hourly = ledgers["hourly"]
    members = hourly[hourly["member"] != DESK_MEMBER]
    totals = hourly[hourly["member"] == DESK_MEMBER].set_index("time")
    grouped = members.groupby("time", sort=True)
    if len(totals) != grouped.ngroups:
        problems.append(f"desk hourly: {len(totals)} desk rows for {grouped.ngroups} hours")
        return problems
    for time, group in grouped:
        if time not in totals.index or len(group) != len(desk.members):
            problems.append(f"desk hourly {time}: not every member was marked")
            break
        equity, cash = math.fsum(group["equity"]), math.fsum(group["cash"])
        if totals.at[time, "equity"] != equity or totals.at[time, "cash"] != cash:
            problems.append(
                f"desk hourly {time}: {totals.at[time, 'equity']!r} is not the exact sum of its "
                f"members, {equity!r}"
            )
            break
    daily = ledgers["daily"]
    members = daily[daily["member"] != DESK_MEMBER]
    totals = daily[daily["member"] == DESK_MEMBER].set_index("day")
    for day, group in members.groupby("day", sort=True):
        if day not in totals.index:
            problems.append(f"desk daily {day}: no desk row")
            break
        opens, closes = group["equity_open"].tolist(), group["equity_close"].tolist()
        total = math.fsum(opens)
        pnl = math.fsum(c - o for o, c in zip(opens, closes, strict=True))
        expected = pnl / total if total > 0.0 else 0.0
        row = totals.loc[day]
        if (
            row["equity_open"] != total
            or row["equity_close"] != math.fsum(closes)
            or row["return"] != expected
        ):
            problems.append(
                f"desk daily {day}: return {row['return']!r} is not the members' P&L over their "
                f"equity, {expected!r}"
            )
            break
    return problems


def _exit_problems(
    desk: Desk,
    store: CausalStore,
    ledgers: Mapping[str, pd.DataFrame],
    *,
    now: pd.Timestamp,
    chain: Sequence[Mapping[str, Any]] | None,
) -> list[str]:
    """The adoption rule of the ``exits`` ledger, checked against the published hours: a row was
    late exactly when the hour of its backtest exit was published before it was adopted, its exit
    is the rule's, and its recorded facts are the store's and the detector's."""

    problems = []
    exits = ledgers["exits"]
    observed = forward.observed_times(chain)
    available = forward.notice_availability(store)
    notices = store.raw_table("notices")
    own = {
        (str(n), str(s)): (None if pd.isna(t) else pd.Timestamp(t))
        for n, s, t in zip(
            notices["notice_id"], notices["symbol"], notices["settlement_at"], strict=True
        )
    }
    for row in exits.itertuples(index=False):
        name = f"exit {row.notice_id}/{row.symbol}"
        through = forward.published_through(ledgers["hourly"], row.available_time, desk.launch)
        if row.adopted_through != through:
            problems.append(f"{name}: adopted through {row.adopted_through}, published {through}")
        on_time = row.announced_at + LATENCY
        late = on_time.floor("h") < row.adopted_through
        if bool(row.late) != late:
            problems.append(f"{name}: late is {row.late}, the published hours say {late}")
        expected = max(row.observed_at + LATENCY, row.adopted_through) if late else on_time
        if row.exit_time != expected:
            problems.append(f"{name}: exit {row.exit_time}, the rule says {expected}")
        key = (row.notice_id, row.symbol)
        if row.observed_from == "log" and chain is not None:
            logged = observed.get((row.notice_id, life_ticker(row.symbol)))
            if logged != row.observed_at:
                problems.append(f"{name}: observed {row.observed_at}, the detector's log {logged}")
        elif row.observed_from == "store" and available.get(key) != row.observed_at:
            problems.append(
                f"{name}: observed {row.observed_at}, the store's availability {available.get(key)}"
            )
        settlement = None if pd.isna(row.settlement_at) else row.settlement_at
        if key not in own or settlement not in (None, own[key]):
            problems.append(f"{name}: settlement {settlement} is not the notice's {own.get(key)}")
    adopted = set(zip(exits["notice_id"], exits["symbol"], strict=True))
    for (notice_id, symbol), when in available.items():
        if when <= now and (notice_id, symbol) not in adopted:
            problems.append(f"forward notice {notice_id}/{symbol} (available {when}) not adopted")
    return problems[:_MAX_LISTED]


def _termination_problems(
    desk: Desk, store: CausalStore, ledgers: Mapping[str, pd.DataFrame], *, now: pd.Timestamp
) -> list[str]:
    """The adoption rule of the ``terminations`` ledger (R-FORWARD-TERMINATION): every forward
    terminations row available by ``now`` adopted, with the store's availability, at the first
    unpublished hour at or after it."""

    problems = []
    appended = {
        (row.symbol, row.last_real_bar): row.available_at
        for row in forward.forward_terminations(store).itertuples(index=False)
    }
    ledger = ledgers["terminations"]
    for row in ledger.itertuples(index=False):
        name = f"termination {row.symbol}/{row.last_real_bar}"
        key = (row.symbol, row.last_real_bar)
        if appended.get(key) != row.available_at:
            problems.append(
                f"{name}: available {row.available_at}, the store's {appended.get(key)}"
            )
        through = forward.published_through(ledgers["hourly"], row.available_time, desk.launch)
        if row.adopted_through != through:
            problems.append(f"{name}: adopted through {row.adopted_through}, published {through}")
        expected = forward.termination_exec_time(row.available_at, row.adopted_through)
        if row.exec_time != expected:
            problems.append(f"{name}: executes at {row.exec_time}, the rule says {expected}")
    adopted = set(zip(ledger["symbol"], ledger["last_real_bar"], strict=True))
    for key, when in appended.items():
        if when <= now and key not in adopted:
            problems.append(f"forward termination {key[0]}/{key[1]} (available {when}) not adopted")
    return problems[:_MAX_LISTED]


def bridge_problems(
    desk: Desk, store: CausalStore, ledgers: Mapping[str, pd.DataFrame]
) -> list[str]:
    """V6's frozen-reference check: the catch-up bridge re-simulated from the frozen books (a
    vetoed sleeve's: flat cash) must still be the bridge ledger."""

    problems = []
    hourly, daily = ledgers["bridge_hourly"], ledgers["bridge_daily"]
    for member in desk.members:
        marks, returns = bridge_reference(desk, store, member)
        rows = hourly[hourly["member"] == member].sort_values("time", kind="mergesort")
        days = daily[daily["member"] == member].sort_values("day", kind="mergesort")
        if list(rows["time"]) != list(marks.index) or list(days["day"]) != list(returns.index):
            problems.append(f"bridge {member}: the bridge ledger does not cover the bridge window")
            continue
        for time, equity, batch in zip(rows["time"], rows["equity"], marks.to_numpy(), strict=True):
            if not tolerance_equal(float(equity), float(batch)):
                problems.append(f"bridge {member} {time}: equity {equity!r}, reference {batch!r}")
                break
        for day, value, batch in zip(days["day"], days["return"], returns.to_numpy(), strict=True):
            if not tolerance_equal(float(value), float(batch)):
                problems.append(f"bridge {member} {day}: return {value!r}, reference {batch!r}")
                break
    return problems


def check_path(
    desk: Desk,
    store: CausalStore,
    ledgers: Mapping[str, pd.DataFrame],
    *,
    through: pd.Timestamp,
    now: pd.Timestamp,
    states: Mapping[str, EngineState] | None = None,
    chain: Sequence[Mapping[str, Any]] | None = None,
) -> ParityReport:
    """Path parity of the record ``ledgers`` (committed rows) published through ``through`` (the
    checkpoint time), see the module docstring."""

    problems: list[str] = []
    if through > desk.launch:
        weeks = {
            member: member_weeks(
                ledgers["books"],
                member,
                live_from=desk.launch,
                publications=paper.publication_schedule(desk.root, ledgers["books"]),
            )
            for member in desk.members
        }
        market = forward.desk_market(
            desk, store, through, weeks, ledgers["exits"], ledgers["terminations"]
        )
        ended = forward.adopted_terminations(ledgers["terminations"])
        for member in desk.members:
            result = simulate_member(desk, member, market, weeks[member], through, ended)
            state = None if states is None else states[member]
            problems += _member_problems(desk, member, result, ledgers, state)
        problems += _desk_problems(desk, ledgers)
    elif any(len(ledgers[name]) for name in ("hourly", "daily", *records.ENGINE_LEDGERS)):
        problems.append("rows are published, but the checkpoint is still at the launch")
    problems += _exit_problems(desk, store, ledgers, now=now, chain=chain)
    problems += _termination_problems(desk, store, ledgers, now=now)
    problems += bridge_problems(desk, store, ledgers)
    if problems:
        detail = f"{len(problems)} mismatches; first: {problems[0]}"
        return ParityReport(PATH, BROKEN, through, detail, tuple(problems[:_MAX_LISTED]))
    if through <= desk.launch:
        return ParityReport(PATH, UNVERIFIED, None, "nothing published yet")
    return ParityReport(PATH, OK, through, "the batch replay reproduces every published row")


def path_parity(
    desk_root: Path, store_root: Path, *, notices_log: Path | None = None
) -> ParityReport:
    """Path parity of the desk at ``desk_root`` as published on disk (its committed rows), on the
    forward store at ``store_root``. Takes the desk's lock (``DeskBusyError`` while a job runs).
    A desk whose checkpoint or ledgers do not verify is BROKEN, named."""

    with locked(desk_root):
        desk = open_desk(desk_root)
        try:
            checkpoint = desk.checkpoint()
            ledgers = desk.ledgers(checkpoint)
        except CheckpointError as error:
            return ParityReport(PATH, BROKEN, None, str(error), (str(error),))
        store = open_store(desk, store_root)
        return check_path(
            desk,
            store,
            ledgers.committed,
            through=checkpoint.time,
            now=checkpoint.now,
            states=checkpoint.engine_states(),
            chain=forward.detector_chain(notices_log),
        )


def open_store(desk: Desk, store_root: Path) -> CausalStore:
    """The forward store, its append log verified, and seeded from the desk's base generation."""

    try:
        store = CausalStore.open(Path(store_root), verify="appendlog")
    except GenerationError as error:
        raise DeskRefusalError(f"the forward store does not verify: {error}") from error
    if store.manifest["base"] != desk.base:
        raise DeploymentDriftError(
            f"the forward store was seeded from {str(store.manifest['base'])[:12]}, the desk was "
            f"deployed on {desk.base[:12]}"
        )
    return store


# --------------------------------------------------------------------------------------------------
# decision parity


def last_published(desk: Desk, books: pd.DataFrame) -> pd.Timestamp:
    """The last Monday whose books are published, or the week before the launch (frozen only)."""

    weeks = books["decision_time"]
    return desk.launch - WEEK if weeks.empty else weeks.max()


def replay_member(
    desk: Desk,
    member: str,
    store: CausalStore,
    *,
    through: pd.Timestamp,
    reference: Sequence[Any],
    worker: WorkerSpec,
    runtime: StrategyRuntime | None,
    cache: Path | None,
    skip: Mapping[pd.Timestamp, str] | None = None,
) -> replay.Replay:
    """``replay.replay``, retried ``POLICY.paper.flip_retries`` times -- never from the cache --
    when the replay timed out on a published-valid week (``operational``); the last such failure
    raises again, still ``operational``. Any other difference raises at once."""

    attempts = 1 + POLICY.paper.flip_retries
    for attempt in range(attempts):
        try:
            return replay.replay(
                desk,
                member,
                store,
                through=through,
                reference=reference,
                worker=worker,
                runtime=runtime,
                cache=cache if attempt == 0 else None,
                skip=skip,
            )
        except DecisionParityError as error:
            if not error.operational or attempt == attempts - 1:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def check_decisions(
    desk: Desk,
    store: CausalStore,
    books: pd.DataFrame,
    *,
    worker: WorkerSpec,
    runtime: StrategyRuntime | None = None,
    cache: Path | None = None,
) -> tuple[ParityReport, dict[str, replay.Replay]]:
    """Replay every member's ``decide()`` from the secret start through the last published Monday
    and compare every week with the frozen and published books. A member vetoed throughout is
    skipped; a week published as a timeout is skipped, never decided again (R-TIMEOUT-SKIP); a
    published-valid week the replay times out on is UNVERIFIED after the retries, never BROKEN,
    never waived. The journal is read for its bound verdict (drift otherwise)."""

    through = last_published(desk, books)
    replay.read_journal(desk)
    replays: dict[str, replay.Replay] = {}
    for member in desk.members:
        published = [w.decision_time for w in member_weeks(books, member)]
        if member in desk.vetoes and set(published) <= vetoed_weeks(books, member):
            continue  # vetoed throughout: never decided, nothing to prove
        reference = replay.reference_weeks(desk, member, books, through + WEEK)
        try:
            replays[member] = replay_member(
                desk,
                member,
                store,
                through=through,
                reference=reference,
                worker=worker,
                runtime=runtime,
                cache=cache,
                skip=replay.lost_reference(desk, member, books, through + WEEK),
            )
        except DecisionParityError as error:
            if error.operational:
                report = ParityReport(
                    DECISION, UNVERIFIED, through, str(error), (str(error),), cause=TIMEOUT_FLIP
                )
                return report, replays
            return ParityReport(DECISION, BROKEN, through, str(error), (str(error),)), replays
    streams = {member: run.stream.sha256() for member, run in replays.items()}
    weeks = len(mondays(desk.pass_start, through + WEEK))
    detail = f"every decided member reproduces its {weeks} weeks through {through.date()}"
    return ParityReport(DECISION, OK, through, detail, (), streams), replays


def report_of(recorded: Mapping[str, Any]) -> ParityReport:
    """The ``ParityReport`` a ``decision.json`` (or a status line) holds."""

    through = recorded.get("verified_through")
    return ParityReport(
        str(recorded.get("kind", DECISION)),
        str(recorded["state"]),
        None if through is None else utc(through),
        str(recorded.get("detail", "")),
        tuple(recorded.get("mismatches") or ()),
        dict(recorded.get("streams") or {}),
        str(recorded.get("cause") or ""),
    )


def record_decision(desk: Desk, report: ParityReport, now: pd.Timestamp) -> ParityReport:
    """Write ``decision.json`` and return the verdict in force. BROKEN blocks publishing until a
    full proof -- a decision parity that passes -- overwrites it (R-BROKEN-STICKY): an UNVERIFIED
    verdict never replaces BROKEN, and never blocks either. An UNVERIFIED verdict keeps the date
    its streak of consecutive UNVERIFIED verdicts began (``unverified_since``)."""

    recorded = read_decision(desk)
    if recorded is not None and recorded.get("state") == BROKEN and report.state == UNVERIFIED:
        kept = report_of(recorded)
        return dataclasses.replace(
            kept,
            detail=f"still BROKEN ({kept.detail}); this proof is {report.state}: {report.detail}",
        )
    body: dict[str, Any] = {
        **report.as_dict(),
        "checked_at": records.iso(now),
        "date": str(now.date()),
    }
    if report.state == UNVERIFIED:
        since = None if recorded is None else recorded.get("unverified_since")
        streak = recorded is not None and recorded.get("state") == UNVERIFIED and since is not None
        body["unverified_since"] = since if streak else str(now.date())
    records.write_json_atomic(desk.root / records.DECISION, body)
    return report


def unverified_days(recorded: Mapping[str, Any] | None, now: pd.Timestamp) -> int:
    """How many consecutive days the verdict in force has been UNVERIFIED (0 when it is not)."""

    if recorded is None or recorded.get("state") != UNVERIFIED:
        return 0
    since = pd.Timestamp(str(recorded.get("unverified_since") or now.date()))
    return int((pd.Timestamp(str(now.date())) - since) // pd.Timedelta(days=1)) + 1


def proof_code(recorded: Mapping[str, Any] | None, now: pd.Timestamp) -> int:
    """The proof job's exit code from the verdict in force: 3 BROKEN; 4 (an alert) for UNVERIFIED
    out of its budget, or a timeout flip UNVERIFIED ``POLICY.paper.unverified_alert_days``
    consecutive days; 2 (transient: tomorrow's proof retries) for a younger timeout flip; 0 OK."""

    state = None if recorded is None else recorded.get("state")
    if state == BROKEN:
        return 3
    if state != UNVERIFIED:
        return 0
    if recorded.get("cause") != TIMEOUT_FLIP:
        return 4
    return 4 if unverified_days(recorded, now) >= POLICY.paper.unverified_alert_days else 2


def read_decision(desk: Desk) -> dict[str, Any] | None:
    try:
        return records.read_json(desk.root / records.DECISION)
    except FileNotFoundError:
        return None


def decision_parity(
    desk_root: Path,
    store_root: Path,
    worker: WorkerSpec,
    *,
    now: pd.Timestamp | None = None,
    runtime: StrategyRuntime | None = None,
) -> ParityReport:
    """Decision parity of the desk at ``desk_root``: re-call ``decide()`` for every past week and
    diff the books (see the module docstring) -- never from the replay cache (minor 4: a cache hit
    would compare a stream without calling ``decide()``). Takes the desk's lock and records the
    verdict (``decision.json``, dated ``now``, the wall clock taken under the lock by default): a
    BROKEN verdict blocks the desk's publishing, an OK one -- the full proof -- unblocks it, an
    UNVERIFIED one never replaces BROKEN (R-BROKEN-STICKY). Returns the verdict in force. The CLI
    runs it as its own job, with its own budget (``POLICY.paper.proof_timeout_minutes``)."""

    clock = clock_.monotonic()
    with locked(desk_root):
        now = pd.Timestamp.now(tz="UTC").as_unit("us") if now is None else utc(now)
        desk = open_desk(desk_root)
        checkpoint = desk.checkpoint()
        ledgers = desk.ledgers(checkpoint)
        store = open_store(desk, store_root)
        report, replays = check_decisions(
            desk, store, ledgers["books"], worker=worker, runtime=runtime, cache=None
        )
        in_force = record_decision(desk, report, now)
        record_proof(
            desk.root,
            report,
            now,
            seconds=clock_.monotonic() - clock,
            replays={m: {"seconds": r.seconds, "cached": r.cached} for m, r in replays.items()},
        )
        return in_force


def record_proof(
    desk_root: Path,
    report: ParityReport,
    now: pd.Timestamp,
    *,
    seconds: float,
    replays: Mapping[str, Any] | None = None,
    error: Mapping[str, Any] | None = None,
) -> None:
    """The proof job's lines of the status file: the decision parity in force (``decision.json``),
    the job's own result and cause, the UNVERIFIED streak in days, whether it alerts, its exit
    code (``proof_code``) and its timing (I2)."""

    status = records.read_status(desk_root)
    try:
        in_force = records.read_json(Path(desk_root) / records.DECISION)
    except FileNotFoundError:
        in_force = {**report.as_dict(), "checked_at": records.iso(now)}
    state = in_force.get("state")
    code = proof_code(in_force, now)
    records.update_status(
        desk_root,
        {
            "parity": {**(status.get("parity") or {}), DECISION: in_force},
            "proof": {
                "state": report.state,
                "in_force": state,
                "cause": report.cause,
                "unverified_days": unverified_days(in_force, now),
                "alert": code == 4,
                "exit_code": code,
                "checked_at": records.iso(now),
                "error": None if error is None else dict(error),
            },
            "timings": {
                "proof": {
                    "at": records.iso(now),
                    "seconds": seconds,
                    "replays": dict(replays or {}),
                }
            },
        },
    )


# --------------------------------------------------------------------------------------------------
# the status, for whoever classifies a desk


def desk_parity(desk_root: Path) -> dict[str, Any]:
    """The desk's parity as its status file records it: ``{"path": ..., "decision": ...}``,
    each a ``ParityReport.as_dict()`` (UNVERIFIED when no job has written it yet)."""

    path = Path(desk_root) / records.STATUS
    unverified = {
        "path": ParityReport(PATH, UNVERIFIED, None, "no tick yet").as_dict(),
        "decision": ParityReport(DECISION, UNVERIFIED, None, "no proof yet").as_dict(),
    }
    try:
        status = json.loads(path.read_bytes())
    except FileNotFoundError:
        return unverified
    except ValueError:
        broken = ParityReport(PATH, BROKEN, None, f"{path.name} is unreadable").as_dict()
        return {"path": broken, "decision": unverified["decision"]}
    parity = status.get("parity") or {}
    return {key: parity.get(key) or unverified[key] for key in ("path", "decision")}


__all__ = [
    "BROKEN",
    "DECISION",
    "OK",
    "PARITY_BREAKING",
    "PATH",
    "UNVERIFIED",
    "DeskBusyError",
    "ParityReport",
    "bridge_problems",
    "check_decisions",
    "check_path",
    "decision_parity",
    "desk_parity",
    "last_published",
    "locked",
    "open_store",
    "path_parity",
    "read_decision",
    "record_proof",
    "report_of",
    "proof_code",
    "unverified_days",
    "TIMEOUT_FLIP",
    "OUT_OF_BUDGET",
    "record_decision",
    "replay_member",
]
