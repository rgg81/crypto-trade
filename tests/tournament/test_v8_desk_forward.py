"""Task 34 (fix round 1): the forward facts a paper desk adopts, and the vetoed sleeve.

- Delisting notices observed live: late -> ``DELIST-LATE`` at ``observed_at + 5 min``; on time ->
  the backtest's exit; the boundary (the backtest exit's hour is the first unpublished hour) is on
  time; a late notice nobody holds is recorded, never escalated (minor 3).
- Forward no-notice terminations (ruling R-FORWARD-TERMINATION): adopted at their availability,
  executed by the engine's rule 3d at the worst adverse traded price over the last 7 days of real
  bars, never retroactively; path parity holds; an unheld symbol's row is recorded only.
- A catch-up-vetoed sleeve (ruling R-VETOED-SLEEVE): its cash bridge is accepted only with the
  journaled verdict; it books cash weeks without ``decide()`` and stays cash until a journaled
  user decision re-enables it.

Every gate runs through the CLI scripts as subprocesses, with their exit codes.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import forward_hours as fh

from crypto_trade.tournament.v8 import catchup
from crypto_trade.tournament.v8.books import load_strategy, run_in_process
from crypto_trade.tournament.v8.desk import engine, forward, paper, parity, records
from crypto_trade.tournament.v8.desk.manifest import DESK_MEMBER, HistoricalParityError
from crypto_trade.tournament.v8.engine import EngineConfig, simulate
from crypto_trade.tournament.v8.integrity import policy_limits
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.simulation import load_market
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import mondays, utc

ROOT = Path(__file__).resolve().parents[2]
ENGINE_SCRIPT = ROOT / "scripts" / "top40v8_paper_engine.py"
DEPLOY_SCRIPT = ROOT / "scripts" / "top40v8_paper_deploy.py"
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)
DAY = pd.Timedelta(days=1)
LAUNCH = fh.LAUNCH
MONDAY2 = LAUNCH + pd.Timedelta(weeks=1)
FIRST = LAUNCH + 2 * HOUR + 5 * MINUTE
LATE_AT = utc("2021-09-29 10:00")  # the late notice on a held symbol
ON_TIME_AT = utc("2021-09-30 10:00")  # the on-time notice on a held symbol
BOUNDARY = (
    LAUNCH + 2 * DAY
)  # the boundary notice: its backtest exit's hour is the first unpublished
UNHELD_LATE_AT = LAUNCH + 3 * DAY + 10 * HOUR  # a late notice on a symbol nobody holds
ENDED_AT = LAUNCH + 30 * HOUR  # a held symbol's last real bar
ENDED_KNOWN = ENDED_AT + pd.Timedelta(days=7, hours=2, minutes=30)  # its terminations row


# --------------------------------------------------------------------------------------------------
# the world


def _books_on_the_frozen_generation(full: Path, through: pd.Timestamp):
    store = CausalStore.open(full)
    stream = run_in_process(
        load_strategy(fh.STRATEGIES / "desk_momentum.py"),
        store,
        mondays(paper.pass_start(fh.SECRET_START), through),
        limits=policy_limits(),
        run_seed=POLICY.runtime.run_seed,
    )
    return store, [w for w in stream.weeks if w.decision_time >= LAUNCH]


def _held_at(full: Path, at: pd.Timestamp) -> list[str]:
    """What desk_momentum holds at ``at`` in the backtest on the frozen generation."""

    store, weeks = _books_on_the_frozen_generation(full, at)
    market = load_market(store, LAUNCH, at, sorted(paper.book_symbols(weeks) | {"BTCUSDT"}))
    result = simulate(
        weeks, market, start=LAUNCH, end=at, cost_multiplier=1.0, config=EngineConfig.from_policy()
    )
    return sorted(set(result.final_state.holdings) - {"BTCUSDT", "ETHUSDT"})


def _never_held(full: Path) -> list[str]:
    """Symbols desk_momentum never names from the launch to the forward store's end."""

    store, weeks = _books_on_the_frozen_generation(full, fh.THROUGH)
    named = paper.book_symbols(weeks) | {"BTCUSDT", "ETHUSDT"}
    return [s for s in store.symbols if s not in named]


@pytest.fixture(scope="module")
def probe(tmp_path_factory) -> dict:
    full = fh.make_fixture_store(tmp_path_factory.mktemp("probe"))
    late = _held_at(full, LATE_AT + 6 * HOUR)[0]
    on_time = [s for s in _held_at(full, ON_TIME_AT + 3 * HOUR) if s != late][0]
    unheld = _never_held(full)
    ended = _held_at(full, ENDED_AT)[0]
    return {"late": late, "on_time": on_time, "unheld": unheld[:2], "ended": ended}


@pytest.fixture(scope="module")
def world(tmp_path_factory, probe) -> fh.DeskWorld:
    notices = (
        fh.ForwardNotice(
            "late-1",
            probe["late"],
            LATE_AT,
            LATE_AT + 5 * HOUR,
            LATE_AT + 5 * HOUR + MINUTE,
        ),
        fh.ForwardNotice(
            "ontime-1",
            probe["on_time"],
            ON_TIME_AT,
            ON_TIME_AT + 2 * MINUTE,
            ON_TIME_AT + 3 * MINUTE,
        ),
        fh.ForwardNotice(
            "boundary-1",
            probe["unheld"][0],
            BOUNDARY + 10 * MINUTE,
            BOUNDARY + 2 * HOUR + 40 * MINUTE,
            BOUNDARY + 2 * HOUR + 50 * MINUTE,
        ),
        fh.ForwardNotice(
            "unheld-late-1",
            probe["unheld"][1],
            UNHELD_LATE_AT,
            UNHELD_LATE_AT + 6 * HOUR,
            UNHELD_LATE_AT + 6 * HOUR + MINUTE,
        ),
    )
    return fh.desk_world(tmp_path_factory.mktemp("forward-world"), notices=notices)


@pytest.fixture(scope="module")
def ended_store(world, probe, tmp_path_factory) -> Path:
    """The world's data with a held symbol terminated without notice at ``ENDED_AT`` (its row
    appended after the gap) and an unheld one terminated too."""

    root = tmp_path_factory.mktemp("ended")
    return fh.build_forward_store(
        root / "forward",
        full=world.full,
        base=fh.base_generation(root, fh.CUT),
        through=fh.THROUGH,
        terminations=(
            fh.ForwardTermination(probe["ended"], ENDED_AT, ENDED_KNOWN),
            fh.ForwardTermination(probe["unheld"][0], ENDED_AT, ENDED_KNOWN),
        ),
    )


def cli(script: Path, *args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "OMP_NUM_THREADS": "1"}
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def job(
    world: fh.DeskWorld,
    command: str,
    desk: Path | list[Path],
    now: pd.Timestamp,
    *extra: str,
    store: Path | None = None,
    log: Path | None = None,
) -> subprocess.CompletedProcess:
    desks = [desk] if isinstance(desk, Path) else desk
    args = ["--now", now.isoformat(), command, *[a for d in desks for a in ("--desk", str(d))]]
    if command in ("tick", "decide", "parity"):
        args += [
            "--store",
            str(world.store if store is None else store),
            "--sandbox",
            "plain",
            "--notices-log",
            str(log if log is not None else world.root / "no-such-log.jsonl"),
            "--replay-cache",
            str(world.root / "replay-cache"),
        ]
    return cli(ENGINE_SCRIPT, *args, *extra)


def step(world, desk: Path, now: pd.Timestamp, store: Path | None = None) -> int:
    """The decide job, then a tick a minute later, both through the CLI; the worst exit."""

    decided = job(world, "decide", desk, now, store=store)
    assert decided.returncode in (0, 4), decided.stderr
    ticked = job(world, "tick", desk, now + MINUTE, store=store)
    assert ticked.returncode in (0, 4), ticked.stderr
    return max(decided.returncode, ticked.returncode)


def ledger(desk: Path, name: str) -> pd.DataFrame:
    return records.load_ledger(desk, name)


def last_tick(result: subprocess.CompletedProcess) -> dict:
    return json.loads(result.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------------------------------------------
# delisting notices observed live


def _heartbeat(log: Path, at: pd.Timestamp, notices=()) -> Path:
    return fh.write_notices_log(log, notices, cycles=[at])


def test_a_late_delisting_notice_exits_at_observed_plus_five_minutes(world, probe, tmp_path):
    late, on_time = world.notices[0], world.notices[1]
    log = _heartbeat(tmp_path / "notices.jsonl", LAUNCH + HOUR, world.notices)
    desk = world.deploy(tmp_path / "desk")

    def run(now: pd.Timestamp) -> subprocess.CompletedProcess:
        _heartbeat(log, now - MINUTE)
        published = set(ledger(desk, "books")["decision_time"])
        for monday in mondays(LAUNCH, now):
            if monday not in published:
                decided = job(world, "decide", desk, monday + 2 * HOUR + 5 * MINUTE, log=log)
                assert decided.returncode == 0, decided.stderr
        return job(world, "tick", desk, now, log=log)

    assert run(FIRST + 30 * MINUTE).returncode == 0
    published = run(LATE_AT + pd.Timedelta(hours=3, minutes=5))
    assert published.returncode == 0, published.stderr
    assert last_tick(published)["to"] == (LATE_AT + HOUR).isoformat()
    assert late.symbol in paper.open_desk(desk).checkpoint().engine_states()["m1"].holdings
    assert ledger(desk, "exits")["notice_id"].tolist() == ["boundary-1", "unheld-late-1"]
    # seen at 15:00 (available 15:01): DELIST-LATE, the exit at observed + 5 min (exit 4)
    seen = run(LATE_AT + pd.Timedelta(hours=5, minutes=5))
    assert seen.returncode == 4, seen.stderr
    assert last_tick(seen)["incidents"] == ["DELIST-LATE"]
    status = json.loads((desk / records.STATUS).read_text())
    detail = json.loads(status["incidents"][0]["detail"])
    assert detail["held_by"] == ["m1"] and detail["observed_from"] == "log"
    exits = ledger(desk, "exits")
    row = exits[exits["notice_id"] == "late-1"].iloc[0]
    assert bool(row["late"]) and row["observed_at"] == late.observed_at
    assert row["exit_time"] == late.observed_at + 5 * MINUTE
    assert row["adopted_through"] == LATE_AT + HOUR
    assert status["exits"][0]["notice_id"] == "late-1" and not status["exits"][0]["due"]
    # the close: no 1m price, so the next traded 1h open after the exit (or a stop)
    assert run(LATE_AT + pd.Timedelta(hours=9, minutes=5)).returncode == 0
    fills = ledger(desk, "fills")
    closing = fills[(fills["symbol"] == late.symbol) & (fills["time"] > LATE_AT)]
    assert len(closing) == 1 and closing["time"].iloc[0] >= row["exit_time"].floor("h")
    assert closing["reason"].iloc[0] in ("delisting_1h", "stop", "stop_gap")
    assert late.symbol not in paper.open_desk(desk).checkpoint().engine_states()["m1"].holdings
    # an on-time notice: the backtest's exit, no incident
    assert run(ON_TIME_AT + pd.Timedelta(hours=3, minutes=5)).returncode == 0
    exits = ledger(desk, "exits")
    row = exits[exits["notice_id"] == "ontime-1"].iloc[0]
    assert not bool(row["late"]) and row["exit_time"] == on_time.announced_at + 5 * MINUTE
    assert run(ON_TIME_AT + pd.Timedelta(hours=4, minutes=5)).returncode == 0
    fills = ledger(desk, "fills")
    closing = fills[(fills["symbol"] == on_time.symbol) & (fills["time"] > ON_TIME_AT)]
    assert len(closing) == 1 and closing["time"].iloc[0] == ON_TIME_AT + HOUR
    parity_run = job(world, "parity", desk, ON_TIME_AT + 5 * HOUR, log=log)
    assert parity_run.returncode == 0, parity_run.stdout + parity_run.stderr
    # probe D: the CLI-ticked desk, across the late and the on-time exits, is the batch -- exactly
    opened = paper.open_desk(desk)
    checkpoint = opened.checkpoint()
    committed = opened.ledgers(checkpoint).committed
    weeks = {"m1": paper.member_weeks(committed["books"], "m1")}
    store = CausalStore.open(world.store, verify="appendlog")
    market = forward.desk_market(
        opened, store, checkpoint.time, weeks, committed["exits"], committed["terminations"]
    )
    batch = paper.simulate_member(opened, "m1", market, weeks["m1"], checkpoint.time)
    marks = committed["hourly"]
    marks = marks[marks["member"] == "m1"].sort_values("time")
    assert np.array_equal(marks["equity"].to_numpy(), batch.hourly_equity.to_numpy())
    assert batch.final_state.to_json() == checkpoint.engine_states()["m1"].to_json()
    assert len(batch.fills) == len(committed["fills"])


def test_the_boundary_an_exit_in_the_first_unpublished_hour_is_on_time(world, tmp_path) -> None:
    """Minor 1: the backtest exit's hour is exactly the first unpublished hour -> on time."""

    boundary = world.notices[2]
    desk = world.deploy(tmp_path / "desk")
    assert step(world, desk, FIRST) == 0
    before = job(world, "tick", desk, BOUNDARY + 2 * HOUR + 5 * MINUTE)
    assert before.returncode == 0 and last_tick(before)["to"] == BOUNDARY.isoformat()
    adopted = job(world, "tick", desk, BOUNDARY + 3 * HOUR + 5 * MINUTE)
    assert adopted.returncode == 0, adopted.stderr
    row = ledger(desk, "exits").set_index("notice_id").loc["boundary-1"]
    assert row["adopted_through"] == BOUNDARY  # floor(exit) == the first unpublished hour
    assert not bool(row["late"]) and row["exit_time"] == boundary.announced_at + 5 * MINUTE
    checked = job(world, "parity", desk, BOUNDARY + 3 * HOUR + 10 * MINUTE)
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_a_late_notice_nobody_holds_is_recorded_not_escalated(world, tmp_path) -> None:
    """Minor 3: late, but no member holds the symbol -> the ledger says late, exit 0."""

    desk = world.deploy(tmp_path / "desk")
    assert step(world, desk, FIRST) == 0
    assert job(world, "tick", desk, UNHELD_LATE_AT + 3 * HOUR + 5 * MINUTE).returncode == 0
    seen = job(world, "tick", desk, UNHELD_LATE_AT + 6 * HOUR + 5 * MINUTE)
    assert seen.returncode == 0, seen.stderr
    assert last_tick(seen)["incidents"] == []
    row = ledger(desk, "exits").set_index("notice_id").loc["unheld-late-1"]
    assert bool(row["late"])
    assert ledger(desk, "incidents").empty


def test_path_parity_checks_the_recorded_facts_of_an_exit(world, tmp_path) -> None:
    """Minor 4: a store-observed exit's ``observed_at`` is the store's availability, and its
    settlement is the notice's own (or none)."""

    desk = world.deploy(tmp_path / "desk")
    assert step(world, desk, FIRST) == 0
    assert job(world, "tick", desk, UNHELD_LATE_AT + 6 * HOUR + 5 * MINUTE).returncode == 0
    for column, value in (
        ("observed_at", UNHELD_LATE_AT + 6 * HOUR),
        ("settlement_at", UNHELD_LATE_AT + 9 * DAY),
    ):
        copy = fh.copy_desk(desk, tmp_path / f"copy-{column}")
        fh.reseal(
            copy,
            "exits",
            lambda f, c=column, v=value: f.assign(
                **{c: f[c].where(f["notice_id"] != "unheld-late-1", v)}
            ),
        )
        result = job(world, "parity", copy, UNHELD_LATE_AT + 7 * HOUR)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "exit unheld-late-1" in result.stdout


# --------------------------------------------------------------------------------------------------
# forward no-notice terminations


def test_a_forward_termination_closes_at_the_worst_price_of_its_last_7_days(
    world, probe, ended_store, tmp_path
):
    symbol = probe["ended"]
    desk = world.deploy(tmp_path / "desk", store=ended_store)
    assert step(world, desk, FIRST, store=ended_store) == 0
    for monday in mondays(MONDAY2, ENDED_KNOWN):
        decided = job(world, "decide", desk, monday + 2 * HOUR + 5 * MINUTE, store=ended_store)
        assert decided.returncode in (0, 4), decided.stderr
    # before the gap: nothing known, the position marks at its last close
    waited = job(world, "tick", desk, ENDED_KNOWN - HOUR, store=ended_store)
    assert waited.returncode in (0, 4), waited.stderr
    assert ledger(desk, "terminations").empty
    state = paper.open_desk(desk).checkpoint().engine_states()["m1"]
    assert symbol in state.holdings, "the probe's symbol must still be held"
    held_since = state.holdings[symbol].held_since
    quantity = state.holdings[symbol].quantity
    # known at ENDED_KNOWN: adopted, executed at the first unpublished hour at or after it
    adopted = job(world, "tick", desk, ENDED_KNOWN + 4 * HOUR + 5 * MINUTE, store=ended_store)
    assert adopted.returncode == 4, adopted.stderr  # SETTLEMENT_WITHOUT_NOTICE
    terminations = ledger(desk, "terminations").set_index("symbol")
    row = terminations.loc[symbol]
    assert row["exec_time"] == ENDED_KNOWN.ceil("h") and row["available_at"] == ENDED_KNOWN
    assert probe["unheld"][0] in terminations.index  # recorded, nothing to close
    fills = ledger(desk, "fills")
    closed = fills[(fills["symbol"] == symbol) & (fills["reason"] == "no_notice")]
    assert len(closed) == 1 and closed["time"].iloc[0] == row["exec_time"]
    # the worst adverse traded price over [max(held since, L - 7d), L] of real bars (ruling
    # R-NO-NOTICE-WINDOW): the holding's start, whatever a later Monday re-based
    assert held_since == _opened(desk, symbol, ENDED_AT)
    anchor = max(held_since, ENDED_AT - 7 * DAY)
    assert closed["price"].iloc[0] == _worst(ended_store, symbol, quantity, anchor, ENDED_AT)
    events = ledger(desk, "events")
    assert (events["kind"] == "SETTLEMENT_WITHOUT_NOTICE").sum() == 1
    status = json.loads((desk / records.STATUS).read_text())
    assert {t["symbol"] for t in status["terminations"]} == {symbol, probe["unheld"][0]}
    # path parity: the appended row never breaks it
    checked = job(world, "parity", desk, ENDED_KNOWN + 5 * HOUR, store=ended_store)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    # ... and checks the ledger's adoption rule: a row moved or dropped is BROKEN (exit 3)
    unheld = probe["unheld"][0]
    for label, mutate, said in (
        (
            "moved",
            lambda f: f.assign(
                exec_time=f["exec_time"].where(f["symbol"] != unheld, f["exec_time"] + HOUR)
            ),
            f"termination {unheld}",
        ),
        ("dropped", lambda f: f[f["symbol"] != unheld], f"forward termination {unheld}"),
    ):
        copy = fh.copy_desk(desk, tmp_path / f"copy-{label}")
        fh.reseal(copy, "terminations", mutate)
        broken = job(world, "parity", copy, ENDED_KNOWN + 5 * HOUR, store=ended_store)
        assert broken.returncode == 3, broken.stdout + broken.stderr
        assert said in broken.stdout


def _opened(desk: Path, symbol: str, last: pd.Timestamp) -> pd.Timestamp:
    """When m1's holding of ``symbol`` held at ``last`` opened, read from its published fills (an
    independent reading of ``held_since``): the last fill at or before ``last`` that took the
    position from flat, or from the other side, to the side it has."""

    fills = ledger(desk, "fills")
    rows = fills[(fills["member"] == "m1") & (fills["symbol"] == symbol)].sort_values("seq")
    quantity, opened = 0.0, None
    for when, traded in zip(rows["time"], rows["quantity"], strict=True):
        if when > last:
            break
        before, quantity = quantity, quantity + traded
        if abs(quantity) <= 1e-9 * max(abs(before), abs(traded)):
            quantity = 0.0  # closed (the engine snaps dust to zero)
        if quantity != 0.0 and (before == 0.0 or (before > 0.0) != (quantity > 0.0)):
            opened = when
    return opened


def _worst(store_root: Path, symbol: str, quantity: float, since, last) -> float:
    store = CausalStore.open(store_root, verify="appendlog")
    column = list(store.symbols).index(symbol)
    window = np.asarray((store.hours >= since) & (store.hours <= last))
    traded = np.asarray(store.raw_array("traded"))[window, column]
    if quantity > 0:
        return float(np.asarray(store.raw_array("bars/low"))[window, column][traded].min())
    return float(np.asarray(store.raw_array("bars/high"))[window, column][traded].max())


def test_a_forward_termination_ticks_as_the_batch(world, probe, ended_store, tmp_path) -> None:
    """Hour by hour across the execution hour, or at once: the same rows (batch == ticking)."""

    hourly, once = (world.deploy(tmp_path / n, store=ended_store) for n in ("hourly", "once"))
    for desk in (hourly, once):
        engine.decide(desk, store_root=ended_store, now=FIRST, worker=world.worker)
        engine.tick(desk, store_root=ended_store, now=FIRST + MINUTE)
        for monday in mondays(MONDAY2, ENDED_KNOWN):
            engine.decide(
                desk,
                store_root=ended_store,
                now=monday + 2 * HOUR + 5 * MINUTE,
                worker=world.worker,
            )
    start = ENDED_KNOWN - HOUR
    for k in range(8):
        engine.tick(hourly, store_root=ended_store, now=start + k * HOUR)
    engine.tick(once, store_root=ended_store, now=start + 7 * HOUR)
    for name in ("hourly", "fills", "events", "positions", "terminations"):
        a = ledger(hourly, name).drop(columns="available_time")
        b = ledger(once, name).drop(columns="available_time")
        if name == "terminations":
            a, b = a.drop(columns="adopted_through"), b.drop(columns="adopted_through")
        pd.testing.assert_frame_equal(a, b, check_exact=True)
    assert (ledger(hourly, "fills")["reason"] == "no_notice").sum() == 1
    assert parity.path_parity(hourly, ended_store).state == "OK"


# --------------------------------------------------------------------------------------------------
# a forward termination executing on a Monday rebalance hour (fix round 2, N2; probe B)

KEPT_END = MONDAY2 - HOUR  # the kept symbol's last real bar: Sunday 23:00
# its row: it executes at the Monday 00:00 rebalance hour. Known 50 minutes after its last bar,
# not after the termination gap: a WAIVER (fh.ForwardTermination.synthetic), since the real rules
# never let a book keep a symbol in its termination hour; the test pins that the real check
# refuses this row (test_the_kept_row_is_a_waiver_the_real_check_refuses)
KEPT_KNOWN = MONDAY2 - 10 * MINUTE


@pytest.fixture(scope="module")
def kept(world) -> tuple[str, float]:
    """A symbol desk_momentum holds into MONDAY2 whose MONDAY2 book keeps it on the same side (the
    rebalance re-bases its entry in the very hour its termination executes), and its quantity."""

    store, weeks = _books_on_the_frozen_generation(world.full, MONDAY2 + HOUR)
    market = load_market(store, LAUNCH, MONDAY2, sorted(paper.book_symbols(weeks) | {"BTCUSDT"}))
    before = simulate(
        weeks,
        market,
        start=LAUNCH,
        end=MONDAY2,
        cost_multiplier=1.0,
        config=EngineConfig.from_policy(),
    ).final_state.holdings
    book = {
        p.symbol: p.weight for w in weeks if w.decision_time == MONDAY2 for p in w.book.positions
    }
    same = sorted(s for s, h in before.items() if s in book and (book[s] > 0) == (h.quantity > 0))
    assert same, "the fixture must keep a held symbol across MONDAY2"
    return same[0], before[same[0]].quantity


@pytest.fixture(scope="module")
def kept_store(world, kept, tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("kept")
    return fh.build_forward_store(
        root / "forward",
        full=world.full,
        base=fh.base_generation(root, fh.CUT),
        through=fh.THROUGH,
        terminations=(fh.ForwardTermination(kept[0], KEPT_END, KEPT_KNOWN, synthetic=True),),
    )


def test_the_kept_row_is_a_waiver_the_real_check_refuses(kept) -> None:
    """The KEPT_KNOWN row is known before the termination gap has passed: the real segment check
    (Task 35) refuses it, which is why it is the fixture's one waiver; a row known after the gap
    -- every other termination of these tests -- passes the same check."""

    from crypto_trade.tournament.v8.datasets import TIMESTAMP, DatasetError
    from crypto_trade.tournament.v8.desk import forward_store
    from crypto_trade.tournament.v8.policy import POLICY

    def row(available: pd.Timestamp) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "symbol": pd.array([kept[0]], dtype="str"),
                "last_real_bar": pd.Series([KEPT_END], dtype=TIMESTAMP),
                "available_time": pd.Series([available], dtype=TIMESTAMP),
            }
        )

    with pytest.raises(DatasetError, match="available before its event"):
        forward_store.check_segment("terminations", row(KEPT_KNOWN))
    gap = pd.Timedelta(days=POLICY.lifecycle.termination_gap_days)
    assert not forward_store.check_segment("terminations", row(KEPT_END + HOUR + gap)).empty
    assert ENDED_KNOWN >= ENDED_AT + HOUR + gap  # the other rows are realistic


def test_a_termination_on_a_rebalance_monday_fills_as_the_batch_engine(
    world, kept, kept_store, tmp_path
) -> None:
    """N2 (probe B): the termination executes at MONDAY2 00:00, whose book keeps the symbol on the
    same side; the rebalance re-bases the entry in that hour, but the fill is still the worst
    adverse traded price over ``[max(entry at L, L - 7d), L]`` -- what the batch engine fills when
    it knows the termination at L -- not the last close. Batch == ticking across it."""

    symbol, quantity = kept
    hourly, once = (world.deploy(tmp_path / n, store=kept_store) for n in ("hourly", "once"))
    for desk in (hourly, once):
        assert step(world, desk, FIRST, store=kept_store) == 0
        assert (
            job(world, "tick", desk, MONDAY2 - 2 * HOUR + 5 * MINUTE, store=kept_store).returncode
            == 0
        )
        assert step(world, desk, MONDAY2 + 2 * HOUR + 5 * MINUTE, store=kept_store) == 0
    held = paper.open_desk(once).checkpoint().engine_states()["m1"].holdings[symbol]
    assert held.quantity == quantity and held.held_since == _opened(once, symbol, KEPT_END)
    for k in range(3):
        ticked = job(world, "tick", hourly, MONDAY2 + (3 + k) * HOUR + 5 * MINUTE, store=kept_store)
        assert ticked.returncode == (4 if k == 0 else 0), ticked.stderr
    ticked = job(world, "tick", once, MONDAY2 + 5 * HOUR + 5 * MINUTE, store=kept_store)
    assert ticked.returncode == 4, ticked.stderr  # SETTLEMENT_WITHOUT_NOTICE
    row = ledger(once, "terminations").set_index("symbol").loc[symbol]
    assert row["exec_time"] == MONDAY2
    books = ledger(once, "books")
    kept_row = books[(books["decision_time"] == MONDAY2) & (books["symbol"] == symbol)]
    assert len(kept_row) == 1 and np.sign(kept_row["weight"].iloc[0]) == np.sign(quantity)
    fills = ledger(once, "fills")
    closed = fills[(fills["symbol"] == symbol) & (fills["reason"] == "no_notice")]
    assert len(closed) == 1 and closed["time"].iloc[0] == MONDAY2
    anchor = max(held.held_since, KEPT_END - 7 * DAY)
    worst = _worst(kept_store, symbol, quantity, anchor, KEPT_END)
    assert closed["price"].iloc[0] == worst
    store = CausalStore.open(kept_store, verify="appendlog")
    last_close = float(
        np.asarray(store.raw_array("bars/close"))[
            store.hours.get_loc(KEPT_END), list(store.symbols).index(symbol)
        ]
    )
    assert worst != last_close  # the case the review found: the last close was filled
    # the batch engine, knowing the termination at L, fills the same price
    opened = paper.open_desk(once)
    weeks = paper.member_weeks(books, "m1")
    market = forward.desk_market(
        opened,
        store,
        MONDAY2 + HOUR,
        {"m1": weeks},
        ledger(once, "exits"),
        records.empty_ledger("terminations"),
    )
    market = dataclasses.replace(market, terminations={**market.terminations, symbol: KEPT_END})
    batch = simulate(
        weeks,
        market,
        start=LAUNCH,
        end=MONDAY2 + HOUR,
        cost_multiplier=1.0,
        config=opened.config("m1"),
    )
    known = batch.fills[(batch.fills["symbol"] == symbol) & (batch.fills["reason"] == "no_notice")]
    assert known["time"].tolist() == [KEPT_END] and known["price"].iloc[0] == worst
    # batch == ticking
    for name in ("hourly", "fills", "events", "positions", "funding"):
        a = ledger(hourly, name).drop(columns="available_time")
        b = ledger(once, name).drop(columns="available_time")
        pd.testing.assert_frame_equal(a, b, check_exact=True)
    for desk in (hourly, once):
        checked = job(world, "parity", desk, MONDAY2 + 6 * HOUR, store=kept_store)
        assert checked.returncode == 0, checked.stdout + checked.stderr


def test_a_forward_termination_reads_the_window_the_engine_reads_at_l() -> None:
    """``paper.drive_hour`` (the tick's and the batch's termination hour) on a synthetic market:
    AAA held long since hour 0, re-based by Monday 2 (hour 168), last real bar L = 240, its row
    executed at E = L + 7 d + 1 h. The window is [max(held since, L - 7d), L] = [72, 240]: the low
    85 at hour 100 -- not 95 from the Monday re-base on, not 70 at hour 62 that a window reaching
    back whole days from E would add, not the last close."""

    from crypto_trade.tournament.v8.engine import Recorder, WeekBook
    from crypto_trade.tournament.v8.market import MarketData
    from crypto_trade.tournament.v8.sdk.api import Book, Position

    n, last = 420, 240
    hours = pd.date_range("2021-04-05", periods=n, freq="h", tz="UTC", unit="us")
    executed = last + 7 * 24 + 1
    traded = np.array([k <= last for k in range(n)]).reshape(-1, 1)
    low = np.full((n, 1), 95.0)
    low[100], low[62] = 85.0, 70.0
    prices = np.where(traded, 100.0, np.nan)
    market = MarketData(
        hours=hours,
        symbols=("AAA",),
        open=prices,
        high=np.where(traded, 105.0, np.nan),
        low=np.where(traded, low, np.nan),
        close=prices,
        quote_volume=np.full((n, 1), 1e12),
        traded=traded,
        funding_hour=np.zeros(0, int),
        funding_symbol=np.zeros(0, int),
        funding_rate=np.zeros(0),
        funding_mark=np.zeros(0),
        exits=(),
        minutes=(),
        terminations={"AAA": hours[executed]},
    )
    config = dataclasses.replace(
        EngineConfig.from_policy(), participation=math.inf, execution_delay_hours=0
    )
    books = [
        WeekBook(hours[0], "valid", Book((Position("AAA", 0.5, 0.4),)), ""),
        WeekBook(hours[168], "valid", Book((Position("AAA", 0.5, 0.4),)), ""),
    ]
    state = simulate(
        books, market, start=hours[0], end=hours[executed], cost_multiplier=1.0, config=config
    ).final_state
    held = state.holdings["AAA"]
    assert (held.held_since, held.entry_time) == (hours[0], hours[168])
    out = Recorder()
    termination = paper.Termination("AAA", hours[last], hours[executed])
    paper.drive_hour(state, market, executed, None, [termination], config, out)
    fills = out.fills_frame()
    assert fills["reason"].tolist() == ["no_notice"] and fills["price"].tolist() == [85.0]
    assert "AAA" not in state.holdings


# known after the Monday re-based it: the waiver of KEPT_KNOWN (fh.ForwardTermination.synthetic)
KEPT_LATE = MONDAY2 + pd.Timedelta(hours=6, minutes=50)


@pytest.fixture(scope="module")
def kept_late_store(world, kept, tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("kept-late")
    return fh.build_forward_store(
        root / "forward",
        full=world.full,
        base=fh.base_generation(root, fh.CUT),
        through=fh.THROUGH,
        terminations=(fh.ForwardTermination(kept[0], KEPT_END, KEPT_LATE, synthetic=True),),
    )


def test_a_termination_after_a_monday_that_re_based_the_entry_reads_held_since(
    world, kept, kept_late_store, tmp_path
) -> None:
    """N2 and R-NO-NOTICE-WINDOW: the MONDAY2 rebalance re-based the kept symbol's entry past L
    before its termination was known; ``held_since`` is not re-based, so the fill is the worst
    price over ``[max(held since, L - 7d), L]``, as the batch engine knowing at L fills it --
    never the last close."""

    symbol, quantity = kept
    store_root = kept_late_store
    desk = world.deploy(tmp_path / "desk", store=store_root)
    assert step(world, desk, FIRST, store=store_root) == 0
    assert step(world, desk, MONDAY2 + 2 * HOUR + 5 * MINUTE, store=store_root) == 0
    rebased = job(world, "tick", desk, MONDAY2 + 6 * HOUR + 5 * MINUTE, store=store_root)
    assert rebased.returncode == 0, rebased.stderr
    held = paper.open_desk(desk).checkpoint().engine_states()["m1"].holdings[symbol]
    assert held.entry_time == MONDAY2 + 3 * HOUR > KEPT_END
    assert held.held_since == LAUNCH + 3 * HOUR == _opened(desk, symbol, KEPT_END)
    adopted = job(world, "tick", desk, MONDAY2 + 7 * HOUR + 5 * MINUTE, store=store_root)
    assert adopted.returncode == 0, adopted.stderr
    row = ledger(desk, "terminations").set_index("symbol").loc[symbol]
    assert row["exec_time"] == MONDAY2 + 7 * HOUR
    closed_tick = job(world, "tick", desk, MONDAY2 + 10 * HOUR + 5 * MINUTE, store=store_root)
    assert closed_tick.returncode == 4, closed_tick.stderr
    fills = ledger(desk, "fills")
    closed = fills[(fills["symbol"] == symbol) & (fills["reason"] == "no_notice")]
    assert closed["time"].tolist() == [MONDAY2 + 7 * HOUR]
    worst = _worst(
        store_root, symbol, quantity, max(LAUNCH + 3 * HOUR, KEPT_END - 7 * DAY), KEPT_END
    )
    assert closed["price"].iloc[0] == worst
    checked = job(world, "parity", desk, MONDAY2 + 11 * HOUR, store=store_root)
    assert checked.returncode == 0, checked.stdout + checked.stderr


# --------------------------------------------------------------------------------------------------
# the vetoed sleeve


def _vetoed_desk(world, tmp_path: Path, *, journaled: bool = True, cli_deploy: bool = False):
    """An ensemble of m1 and m2 with m2 vetoed by the catch-up: deployed with its cash bridge."""

    shares = catchup.member_shares(2, POLICY.costs.initial_equity)
    journal_path = tmp_path / "journal.jsonl"
    batch = fh.frozen_field(journal_path, world.submissions)  # R-DESK-IS-FROZEN
    fh.write_journal(
        journal_path,
        [
            fh.catchup_verdict(
                "ens",
                {"m1": [], "m2": ["PARITY"] if journaled else []},
                share=shares[1],
                batch=batch,
            )
        ],
    )
    cash = catchup.cash_rows(shares[1], fh.BRIDGE_START, LAUNCH)
    desk = tmp_path / "ens"
    if not cli_deploy:
        world.deploy(
            desk,
            lanes=("m1", "m2"),
            construction="sleeves",
            name="ens",
            bridge={"m2": cash},
            journal_path=journal_path,
        )
    return desk, journal_path, cash


def test_a_vetoed_sleeve_deploys_with_its_cash_bridge_only_when_journaled(world, tmp_path) -> None:
    desk, journal_path, cash = _vetoed_desk(world, tmp_path / "ok")
    record = json.loads((desk / records.DESK_FILE).read_text())
    assert list(record["binding"]["vetoes"]) == ["m2"]
    assert record["binding"]["vetoes"]["m2"]["codes"] == ["PARITY"]
    bridge = ledger(desk, "bridge_hourly")
    m2 = bridge[bridge["member"] == "m2"]
    assert (m2["equity"] == catchup.member_shares(2, POLICY.costs.initial_equity)[1]).all()
    # the desk's own cash bridge is Task 32's, exactly
    shares = catchup.member_shares(2, POLICY.costs.initial_equity)
    mine = paper.cash_bridge(shares[1], fh.BRIDGE_START, LAUNCH)
    pd.testing.assert_series_equal(mine[0], cash[0], check_names=False, check_freq=False)
    pd.testing.assert_series_equal(mine[1], cash[1], check_names=False, check_freq=False)
    # without the veto journaled, the same cash rows are refused, and nothing is left
    with pytest.raises(HistoricalParityError):
        _vetoed_desk(world, tmp_path / "unjournaled", journaled=False)
    assert not (tmp_path / "unjournaled" / "ens").exists()
    # journaled, the cash is the share exactly: a row inside the parity tolerance is still refused
    nudged = (cash[0].where(cash[0].index != cash[0].index[-1], cash[0] * (1 + 1e-13)), cash[1])
    assert paper.tolerance_equal(float(nudged[0].iloc[-1]), float(cash[0].iloc[-1]))
    with pytest.raises(HistoricalParityError, match="exactly"):
        world.deploy(
            tmp_path / "nudged",
            lanes=("m1", "m2"),
            construction="sleeves",
            name="ens",
            bridge={"m2": nudged},
            journal_path=journal_path,
        )
    # the real path: the deploy CLI with and without --journal
    stream = tmp_path / "streams"
    stream.mkdir()
    for lane in ("m1", "m2"):
        world.streams[lane].to_frame().to_parquet(stream / f"{lane}.parquet", index=False)
    pd.DataFrame(
        {"time": cash[0].index, "equity": cash[0].to_numpy(), "official": False}
    ).to_parquet(stream / "hourly.parquet")
    pd.DataFrame(
        {"day": cash[1].index, "return": cash[1].to_numpy(), "official": False}
    ).to_parquet(stream / "daily.parquet")

    def deploy(target: Path, *extra: str) -> subprocess.CompletedProcess:
        return cli(
            DEPLOY_SCRIPT,
            "--now",
            (LAUNCH - HOUR).isoformat(),
            "deploy",
            "--desk",
            str(target),
            "--name",
            "ens",
            "--construction",
            "sleeves",
            "--member",
            f"m1={world.submissions['m1']}",
            "--member",
            f"m2={world.submissions['m2']}",
            "--stream",
            f"m1={stream / 'm1.parquet'}",
            "--stream",
            f"m2={stream / 'm2.parquet'}",
            "--secret-start",
            str(fh.SECRET_START),
            "--launch",
            LAUNCH.date().isoformat(),
            "--store",
            str(world.store),
            "--bridge-start",
            fh.BRIDGE_START.date().isoformat(),
            "--bridge",
            f"m2={stream / 'hourly.parquet'}:{stream / 'daily.parquet'}",
            *extra,
        )

    # no journal: refused, never a desk that ignores a veto (fix round 2, minor 1)
    missing = deploy(tmp_path / "cli-missing")
    assert missing.returncode == 3 and "--journal is required" in missing.stderr
    # a journal whose verdict vetoes nothing: the cash rows are not the desk's reference
    files = {lane: stream / f"{lane}.parquet" for lane in ("m1", "m2")}
    clean = fh.ok_journal(
        tmp_path / "clean.jsonl", "ens", ["m1", "m2"], streams=files, candidates=world.submissions
    )
    refused = deploy(tmp_path / "cli-refused", "--journal", str(clean))
    assert refused.returncode == 3 and "HistoricalParityError" in refused.stderr
    vetoed = fh.write_journal(
        tmp_path / "cli.jsonl",
        [
            fh.catchup_verdict(
                "ens",
                {"m1": [], "m2": ["PARITY"]},
                share=catchup.member_shares(2, POLICY.costs.initial_equity)[1],
                streams=files,
                batch=fh.frozen_field(tmp_path / "cli.jsonl", world.submissions),
            )
        ],
    )
    accepted = deploy(tmp_path / "cli-ok", "--journal", str(vetoed))
    assert accepted.returncode == 0, accepted.stderr
    for path in ("cli-missing", "cli-refused"):
        assert not (tmp_path / path).exists()
    # the bound verdict replaced in the journal: drift at the next decision (exit 3)
    replaced = fh.copy_desk(desk, tmp_path / "replaced")
    record = json.loads((replaced / records.DESK_FILE).read_text())
    other = tmp_path / "rewritten.jsonl"
    fh.write_journal(
        other, [fh.catchup_verdict("ens", {"m1": [], "m2": ["DATA_INTEGRITY"]}, share=0.0)]
    )
    record["journal"] = str(other)
    (replaced / records.DESK_FILE).write_text(json.dumps(record))
    drifted = job(world, "decide", replaced, FIRST)
    assert drifted.returncode == 3 and "no longer holds the catch-up verdict" in drifted.stderr
    # the veto is bound: an edit of it is drift
    record = json.loads((desk / records.DESK_FILE).read_text())
    record["binding"]["vetoes"] = {}
    (desk / records.DESK_FILE).write_text(json.dumps(record))
    drifted = job(world, "tick", desk, FIRST)
    assert drifted.returncode == 3 and "DeploymentDriftError" in drifted.stderr


def test_a_vetoed_sleeve_stays_cash_until_a_journaled_reenable(world, tmp_path) -> None:
    desk, journal_path, _ = _vetoed_desk(world, tmp_path)
    shares = catchup.member_shares(2, POLICY.costs.initial_equity)
    first = job(world, "decide", desk, FIRST)
    assert first.returncode == 0, first.stderr
    decided = json.loads(first.stdout.strip().splitlines()[-1])
    assert decided["decisions"] == [
        ["m1", LAUNCH.isoformat(), "valid"],
        ["m2", LAUNCH.isoformat(), paper.VETOED],
    ]
    assert "m2" not in decided["replays"]  # never decided: no replay
    assert job(world, "tick", desk, MONDAY2 - HOUR).returncode == 0
    second = job(world, "decide", desk, MONDAY2 + 2 * HOUR + 5 * MINUTE)
    assert second.returncode == 0
    assert json.loads(second.stdout)["decisions"][1] == ["m2", MONDAY2.isoformat(), paper.VETOED]
    assert job(world, "tick", desk, MONDAY2 + 9 * HOUR).returncode == 0
    hourly = ledger(desk, "hourly")
    m2 = hourly[hourly["member"] == "m2"]
    assert (m2["equity"] == shares[1]).all() and (m2["cash"] == shares[1]).all()  # cash, flat
    for _, group in hourly.groupby("time"):
        members = group[group["member"] != DESK_MEMBER]["equity"]
        assert group[group["member"] == DESK_MEMBER]["equity"].iloc[0] == math.fsum(members)
    proof = job(world, "parity", desk, MONDAY2 + 10 * HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    states = [json.loads(line) for line in proof.stdout.strip().splitlines()]
    assert states[0]["state"] == "OK" and states[1]["state"] == "OK"
    assert set(states[1]["streams"]) == {"m1"}  # the vetoed sleeve is skipped
    # the user re-enables m2 from the third Monday
    third = MONDAY2 + pd.Timedelta(weeks=1)
    fh.write_journal(journal_path, [fh.reenable("ens", "m2", third)])
    assert job(world, "tick", desk, third - HOUR).returncode == 0
    back = job(world, "decide", desk, third + 2 * HOUR + 5 * MINUTE)
    assert back.returncode == 0, back.stderr
    statuses = dict((m, s) for m, _, s in json.loads(back.stdout)["decisions"])
    assert statuses == {"m1": "valid", "m2": "valid"}
    assert job(world, "tick", desk, third + 9 * HOUR).returncode == 0
    books = ledger(desk, "books")
    assert books[(books["member"] == "m2")]["status"].tolist()[:2] == [paper.VETOED] * 2
    proof = job(world, "parity", desk, third + 10 * HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    assert set(json.loads(proof.stdout.strip().splitlines()[-1])["streams"]) == {"m1", "m2"}
