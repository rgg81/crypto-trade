"""Task 34 (and fix round 1): the paper desk's engine -- the backtest engine run forward with a 2 h
watermark.

Every test runs on the fixture generation plus synthetic forward hours
(``tests/fixtures/top40v8/forward_hours.py``) in tmp dirs, with ``decide()`` in a plain worker:

- ticking hour by hour equals a batch ``simulate`` (the whole point), and the desk is the backtest
  on the frozen generation;
- the watermark holds back hours later than ``now - 2 h``; the Monday decision is its own job,
  taken from ``t0 + 2 h``; a tick never decides and waits for the book, alerting when it is late
  (R-REPLAY-BUDGET); replays are shared across desks through the cache, which is read;
- a job that dies at any write commits everything or nothing, and the next job derives the rest
  again exactly (I1); a committed row edited, a checkpoint edited or rolled back, a clock that goes
  backwards are refusals; a missing chain entry is repaired;
- the sleeves sum their members exactly; the lock refuses a concurrent job; a hung ``decide()`` is
  bounded, each desk by its own deadline; armed desks refuse a stale or missing detector;
- the CLI scripts as subprocesses, with their exit codes 0/2/3/4 (never 1).
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import math
import operator
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import forward_hours as fh

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.desk import engine, paper, parity, records
from crypto_trade.tournament.v8.desk.ledger import AppendInvarianceError
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    CheckpointError,
    DeploymentDriftError,
    DeskRefusalError,
    DeskTransientError,
    DetectorRefusalError,
    HistoricalParityError,
)
from crypto_trade.tournament.v8.engine import EngineConfig, Recorder, simulate
from crypto_trade.tournament.v8.integrity import policy_limits
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.simulation import load_market
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, mondays, stage_bounds, utc

ROOT = Path(__file__).resolve().parents[2]
ENGINE_SCRIPT = ROOT / "scripts" / "top40v8_paper_engine.py"
DEPLOY_SCRIPT = ROOT / "scripts" / "top40v8_paper_deploy.py"
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)
LAUNCH = fh.LAUNCH
MONDAY2 = LAUNCH + pd.Timedelta(weeks=1)
FIRST = LAUNCH + 2 * HOUR + 5 * MINUTE  # the launch Monday's decision is due
TOL = POLICY.paper.parity_tolerance


# --------------------------------------------------------------------------------------------------
# the world


@pytest.fixture(scope="module")
def world(tmp_path_factory) -> fh.DeskWorld:
    return fh.desk_world(tmp_path_factory.mktemp("desk-world"))


def decide(world: fh.DeskWorld, desk: Path, now: pd.Timestamp, **kwargs) -> engine.DecideReport:
    kwargs.setdefault("cache", world.root / "replay-cache")
    store = kwargs.pop("store", None) or world.store
    return engine.decide(desk, store_root=store, now=now, worker=world.worker, **kwargs)


def tick(world: fh.DeskWorld, desk: Path, now: pd.Timestamp, **kwargs) -> engine.TickReport:
    store = kwargs.pop("store", None) or world.store
    return engine.tick(desk, store_root=store, now=now, **kwargs)


def advance(world: fh.DeskWorld, desk: Path, now: pd.Timestamp, **kwargs) -> engine.TickReport:
    """Publish on time in the synthetic timeline, then account through ``now``.

    Late-decision tests call decide/job directly; batching accounting must not backdate books.
    """

    published = set(ledger(desk, "books")["decision_time"])
    for monday in mondays(LAUNCH, now):
        due = monday + 2 * HOUR + 4 * MINUTE
        if monday not in published and due <= now - MINUTE:
            decide(world, desk, due, store=kwargs.get("store"))
    return tick(world, desk, now, **kwargs)


def ledger(desk: Path, name: str) -> pd.DataFrame:
    return records.load_ledger(desk, name)


def cli(script: Path, *args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    """A script as a subprocess, with this interpreter and environment (``PYTHONPATH`` included:
    an isolated copy under mutation runs its own scripts)."""

    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def job_args(
    world: fh.DeskWorld,
    command: str,
    desk: Path | list[Path],
    now: pd.Timestamp,
    *extra: str,
    store: Path | None = None,
    log: Path | None = None,
    cache: Path | None = None,
) -> list[str]:
    desks = [desk] if isinstance(desk, Path) else desk
    return [
        "--now",
        now.isoformat(),
        command,
        *[arg for d in desks for arg in ("--desk", str(d))],
        "--store",
        str(world.store if store is None else store),
        "--sandbox",
        "plain",
        "--notices-log",
        str(world.root / "no-such-log.jsonl" if log is None else log),
        "--replay-cache",
        str(world.root / "replay-cache" if cache is None else cache),
        *extra,
    ]


def job(world, command, desk, now, *extra, timeout: float = 300, **kwargs):
    args = job_args(world, command, desk, now, *extra, **kwargs)
    return cli(ENGINE_SCRIPT, *args, timeout=timeout)


def lines(result: subprocess.CompletedProcess) -> list[dict]:
    return [json.loads(line) for line in result.stdout.strip().splitlines()]


def status_of(desk: Path) -> dict:
    return json.loads((desk / records.STATUS).read_text())


# --------------------------------------------------------------------------------------------------
# the secret start and the deploy


def test_the_replay_starts_s_mondays_before_the_is_start(world, tmp_path) -> None:
    is_start = stage_bounds(Stage.IS)[0]
    assert paper.pass_start(0) == is_start
    assert paper.pass_start(fh.SECRET_START) == is_start - pd.Timedelta(weeks=fh.SECRET_START)
    for bad in (-1, POLICY.official.secret_start_max_weeks + 1, True, 1.0):
        with pytest.raises(ValueError):
            paper.pass_start(bad)
    desk = world.deploy(tmp_path / "desk")
    record = json.loads((desk / records.DESK_FILE).read_text())
    assert record["binding"]["secret_start"] == fh.SECRET_START
    cache = tmp_path / "cache"
    decide(world, desk, FIRST, cache=cache)
    replayed = json.loads((desk / records.REPLAY_DIR / "m1.json").read_text())
    stream = BookStream.from_frame(pd.read_parquet(cache / f"{replayed['key']}.parquet"))
    assert stream.weeks[0].decision_time == paper.pass_start(fh.SECRET_START)
    assert stream.weeks[-1].decision_time == LAUNCH
    # a stream of another S is not this desk's: refused at deploy (S comes from the release record)
    other = BookStream(tuple(world.streams["m1"].weeks[1:]))  # starts a Monday later: S = 1
    with pytest.raises(ValueError, match="pass start"):
        engine.deploy(
            tmp_path / "other",
            name="x",
            construction="single",
            members={"m1": world.submissions["m1"]},
            streams={"m1": other},
            secret_start=fh.SECRET_START,
            launch=LAUNCH,
            store_root=world.store,
            now=LAUNCH - HOUR,
            bridge_start=fh.BRIDGE_START,
            journal_path=fh.ok_journal(
                tmp_path / "x.journal.jsonl", "x", ["m1"], candidates=world.submissions
            ),
        )
    # the freeze salt, when given, must draw this S
    with pytest.raises(ValueError, match="salt"):
        world.deploy(tmp_path / "salted", salt=_salt_not_drawing(fh.SECRET_START))


def _salt_not_drawing(secret: int) -> bytes:
    from crypto_trade.tournament.v8.official import secret_start

    for i in range(1000):
        salt = f"salt-{i}".encode()
        if secret_start(salt) != secret:
            return salt
    raise AssertionError("no salt")


def test_a_desk_is_deployed_once_and_drift_is_refused(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    with pytest.raises(FileExistsError):
        world.deploy(desk)
    advance(world, desk, FIRST)
    # a frozen source edited after deploy
    source = desk / "frozen" / "m1" / "strategy.py"
    source.parent.chmod(0o755)
    source.chmod(0o644)
    original = source.read_bytes()
    source.write_bytes(original + b"\n# edited\n")
    with pytest.raises(DeploymentDriftError, match="m1/strategy.py"):
        tick(world, desk, LAUNCH + 4 * HOUR)
    status = status_of(desk)
    assert status["state"] == "REFUSED" and status["error"]["type"] == "DeploymentDriftError"
    refused = job(world, "decide", desk, LAUNCH + 4 * HOUR)
    assert refused.returncode == 3 and "DeploymentDriftError" in refused.stderr
    assert status_of(desk)["decide"]["state"] == "REFUSED"
    source.write_bytes(original)
    # a binding edited in the record (the files still match)
    record = json.loads((desk / records.DESK_FILE).read_text())
    record["binding"]["secret_start"] = 3
    (desk / records.DESK_FILE).write_text(json.dumps(record))
    with pytest.raises(DeploymentDriftError, match="bundle digest"):
        tick(world, desk, LAUNCH + 4 * HOUR)


# --------------------------------------------------------------------------------------------------
# the whole point: ticking is the batch, and the desk is the backtest


def _frames_equal(ours: pd.DataFrame, theirs: pd.DataFrame) -> None:
    assert len(ours) == len(theirs)
    for column in theirs.columns:
        a, b = ours[column].tolist(), theirs[column].tolist()
        if pd.api.types.is_float_dtype(theirs[column]):
            assert all(paper.tolerance_equal(float(x), float(y)) for x, y in zip(a, b, strict=True))
        else:
            assert [None if pd.isna(x) else x for x in a] == [None if pd.isna(y) else y for y in b]


def _published(desk: Path, name: str, member: str = "m1") -> pd.DataFrame:
    frame = ledger(desk, name)
    rows = frame[frame["member"] == member]
    if "seq" in rows.columns:
        rows = rows.sort_values("seq")
    drop = [c for c in ("member", "seq", "available_time") if c in rows.columns]
    return rows.drop(columns=drop).reset_index(drop=True)


def test_ticking_hour_by_hour_equals_a_batch_simulate(world, tmp_path) -> None:
    hourly = world.deploy(tmp_path / "hourly")
    oneshot = world.deploy(tmp_path / "oneshot")
    times = [FIRST + k * HOUR for k in range(30)]
    times.append(MONDAY2 - 2 * HOUR + 5 * MINUTE)  # a jump to Sunday night
    times += [MONDAY2 + 2 * HOUR + 5 * MINUTE + k * HOUR for k in range(8)]
    reports = [advance(world, hourly, now) for now in times]
    assert [r.hours for r in reports[:3]] == [0, 1, 1]  # the decision at t0 + 2h; then an hour
    assert all(r.path.state in ("OK", "UNVERIFIED") for r in reports)
    end = reports[-1].end
    assert end == (times[-1] - 2 * HOUR).floor("h")
    # One tick over the same hours, with both books published at the same actual times.
    # A decision first computed at the final tick cannot fill at an earlier price.
    first = decide(world, oneshot, FIRST - MINUTE)
    second = decide(world, oneshot, MONDAY2 + 2 * HOUR + 4 * MINUTE)
    assert first.decisions + second.decisions == (
        ("m1", LAUNCH, "valid"), ("m1", MONDAY2, "valid")
    )
    tick(world, oneshot, times[-1])
    for name in ("hourly", "daily", "fills", "funding", "events", "positions", "books"):
        a = ledger(hourly, name).drop(columns="available_time")
        b = ledger(oneshot, name).drop(columns="available_time")
        pd.testing.assert_frame_equal(a, b, check_exact=True)

    # the batch: engine.simulate over [launch, end) on the frozen generation, books from an
    # in-process pass on it -- the backtest -- reproduces every published row
    full = CausalStore.open(world.full)
    stream = run_in_process(
        load_strategy(fh.STRATEGIES / "desk_momentum.py"),
        full,
        mondays(paper.pass_start(fh.SECRET_START), end),
        limits=policy_limits(),
        run_seed=POLICY.runtime.run_seed,
    )
    weeks = [w for w in stream.weeks if w.decision_time >= LAUNCH]
    published = paper.member_weeks(ledger(hourly, "books"), "m1")
    assert BookStream(published).sha256() == BookStream(tuple(weeks)).sha256()  # bit for bit
    symbols = sorted(paper.book_symbols(weeks) | {"BTCUSDT"})
    market = load_market(full, LAUNCH, end, symbols)
    batch = simulate(
        weeks, market, start=LAUNCH, end=end, cost_multiplier=1.0, config=EngineConfig.from_policy()
    )
    marks = _published(hourly, "hourly")
    assert list(marks["time"]) == list(batch.hourly_equity.index)
    for ours, theirs in zip(marks["equity"], batch.hourly_equity, strict=True):
        assert abs(ours - theirs) <= TOL * max(1.0, abs(theirs))
    assert np.array_equal(marks["equity"].to_numpy(), batch.hourly_equity.to_numpy())  # exact
    _frames_equal(_published(hourly, "fills"), batch.fills)
    _frames_equal(_published(hourly, "funding"), batch.funding)
    _frames_equal(_published(hourly, "positions"), batch.weekly_positions)
    events = _published(hourly, "events").sort_values(["time", "symbol", "kind"], kind="mergesort")
    _frames_equal(events.reset_index(drop=True), batch.events)
    daily = _published(hourly, "daily")
    assert list(daily["day"]) == list(batch.daily_returns.index) and len(daily) >= 7
    _frames_equal(daily[["return"]], batch.daily_returns.to_frame("return").reset_index(drop=True))
    checkpoint = paper.open_desk(hourly).checkpoint()
    assert checkpoint.engine_states()["m1"].to_json() == batch.final_state.to_json()
    assert batch.fills["reason"].str.startswith("stop").any()  # intra-week stops are in the window
    assert (batch.fills["reason"] == "rebalance").sum() > 10
    # On-time decisions fill at the policy's three-hour delayed open.
    fills = ledger(hourly, "fills")
    rebalances = fills[fills["reason"] == "rebalance"]["time"]
    assert set(rebalances) == {LAUNCH + 3 * HOUR, MONDAY2 + 3 * HOUR}


def test_the_watermark_holds_back_hours_later_than_now_minus_2h(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    store = CausalStore.open(world.store, verify="appendlog")
    assert store.end > LAUNCH + pd.Timedelta(days=5)  # the store holds far more than is processed
    # before t0 + 2h: no decision, nothing processed, the tick waits for the book
    early = LAUNCH + 2 * HOUR - MINUTE
    waiting = tick(world, desk, early)
    assert waiting.end == LAUNCH and waiting.state == "WAITING" and "book" in waiting.waiting
    not_yet = decide(world, desk, early)
    assert not_yet.decisions == () and not_yet.state == "IDLE"
    assert "taken from" in not_yet.waiting
    # at t0 + 2h exactly: the decision, still no hour (hour t0 ends at t0 + 1h > now - 2h)
    first = decide(world, desk, LAUNCH + 2 * HOUR)
    assert first.decisions == (("m1", LAUNCH, "valid"),) and first.state == "DECIDED"
    assert tick(world, desk, LAUNCH + 2 * HOUR + MINUTE).end == LAUNCH
    # at t0 + 50h30: the hours that ended by now - 2h, and not one more
    now = LAUNCH + pd.Timedelta(hours=50, minutes=30)
    report = tick(world, desk, now)
    assert report.end == (now - 2 * HOUR).floor("h") == LAUNCH + pd.Timedelta(hours=48)
    marks = ledger(desk, "hourly")
    assert marks["time"].max() == LAUNCH + pd.Timedelta(hours=48)  # an hour's end, h + 1h
    assert (marks["time"] <= now - 2 * HOUR).all()
    # a minute later: nothing new
    again = tick(world, desk, now + MINUTE)
    assert again.hours == 0 and again.end == report.end
    # the real path: the CLI holds back the same way
    cli_desk = world.deploy(tmp_path / "cli")
    assert job(world, "decide", cli_desk, now - MINUTE).returncode == 0
    result = job(world, "tick", cli_desk, now)
    assert result.returncode == 0, result.stderr
    assert lines(result)[-1]["to"] == (LAUNCH + pd.Timedelta(hours=48)).isoformat()
    checkpoint = json.loads((cli_desk / records.CHECKPOINT).read_text())
    assert utc(checkpoint["time"]) == LAUNCH + pd.Timedelta(hours=48)


# --------------------------------------------------------------------------------------------------
# sleeves


def test_the_sleeves_ensemble_sums_its_members_exactly(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk", lanes=("m1", "m2", "m3"), construction="sleeves")
    record = json.loads((desk / records.DESK_FILE).read_text())
    assert record["weights"] == [1 / 3] * 3
    first = decide(world, desk, FIRST)
    assert sorted(m for m, _, _ in first.decisions) == ["m1", "m2", "m3"]
    report = advance(world, desk, MONDAY2 + pd.Timedelta(hours=26, minutes=5))
    assert report.path.state == "OK"
    hourly = ledger(desk, "hourly")
    members = hourly[hourly["member"] != DESK_MEMBER]
    totals = hourly[hourly["member"] == DESK_MEMBER].set_index("time")
    assert len(totals) == (report.end - LAUNCH) // HOUR
    for at, group in members.groupby("time"):
        assert len(group) == 3
        assert totals.at[at, "equity"] == math.fsum(group["equity"])  # exactly
        assert totals.at[at, "cash"] == math.fsum(group["cash"])
    # each sleeve starts at a third of the stage's capital, and keeps its own path
    opened = paper.open_desk(desk)
    shares = [opened.config(member).initial_equity for member in ("m1", "m2", "m3")]
    assert math.fsum(shares) == POLICY.costs.initial_equity  # each stage resets to 100k, exactly
    assert all(abs(share - POLICY.costs.initial_equity / 3) < 1e-9 for share in shares)
    paths = {m: g.sort_values("time")["equity"].to_numpy() for m, g in members.groupby("member")}
    assert not np.array_equal(paths["m1"], paths["m2"])
    daily = ledger(desk, "daily")
    for day, group in daily[daily["member"] != DESK_MEMBER].groupby("day"):
        row = daily[(daily["member"] == DESK_MEMBER) & (daily["day"] == day)].iloc[0]
        opens, closes = group["equity_open"].tolist(), group["equity_close"].tolist()
        pnl = math.fsum(c - o for o, c in zip(opens, closes, strict=True))
        assert row["return"] == pnl / math.fsum(opens)  # the sleeves' P&L over the total, exactly
        assert row["equity_open"] == math.fsum(opens)
    # every sleeve keeps its own constraints and stops
    positions = ledger(desk, "positions")
    for member in ("m1", "m2", "m3"):
        rows = positions[positions["member"] == member]
        assert len(rows) and (rows["quantity"] != 0).all()
        weights = rows.groupby("week")["weight_at_entry"].apply(lambda w: w.abs().sum())
        assert (weights <= 1.0 + 1e-9).all()
    m1 = positions[positions["member"] == "m1"]
    stops = (m1["entry_price"] - m1["stop_price"]).abs() / m1["entry_price"]
    assert set(np.round(stops, 9)) <= {0.05, 0.06}  # desk_momentum's own stops, not another's


def test_the_desk_rows_are_the_exact_sums_of_their_members(world, tmp_path) -> None:
    """``math.fsum``, never a running (left-to-right) sum: with members marked at 1e16, 1 and
    -1e16 the desk is worth exactly 1 (a running sum says 0); a day's return is the members' P&L
    over their equity, each summed exactly."""

    desk = paper.open_desk(
        world.deploy(tmp_path / "desk", lanes=("m1", "m2", "m3"), construction="sleeves")
    )
    at = LAUNCH + HOUR
    runs = {}
    for member, equity in zip(desk.members, (1e16, 1.0, -1e16), strict=True):
        out = Recorder()
        out.equity.append((at, equity))
        runs[member] = paper.HoursRun(member, out, [(at, equity)])
    hourly = paper.hourly_rows(desk, runs, LAUNCH)
    total = hourly[hourly["member"] == DESK_MEMBER].iloc[0]
    assert total["equity"] == 1.0 and total["cash"] == 1.0
    assert functools.reduce(operator.add, (1e16, 1.0, -1e16)) == 0.0  # a running sum's answer
    day = LAUNCH + pd.Timedelta(days=1)
    # sleeve marks for which every other way of summing gives another float
    opens = (31165.422251, 31154.332708, 31093.905187)
    closes = (31039.52474622395, 30499.411355961343, 29606.029813453475)
    rows = []
    for member, start, close in zip(desk.members, opens, closes, strict=True):
        rows.append(
            {"member": member, "time": day, "equity": start, "cash": 0.0, "available_time": LAUNCH}
        )
        rows.append(
            {
                "member": member,
                "time": day + pd.Timedelta(days=1),
                "equity": close,
                "cash": 0.0,
                "available_time": LAUNCH,
            }
        )
    daily = paper.daily_rows(desk, records.rows_frame("hourly", rows), [day], LAUNCH)
    row = daily[daily["member"] == DESK_MEMBER].iloc[0]
    expected = math.fsum(c - o for o, c in zip(opens, closes, strict=True)) / math.fsum(opens)
    assert row["return"] == expected
    assert expected != (math.fsum(closes) - math.fsum(opens)) / math.fsum(opens)
    running = functools.reduce(operator.add, (c - o for o, c in zip(opens, closes, strict=True)))
    assert expected != running / functools.reduce(operator.add, opens)


def test_cli_ticks_are_the_batch_and_the_sleeves_sum_exactly(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk", lanes=("m1", "m2", "m3"), construction="sleeves")
    for now in (FIRST, LAUNCH + 9 * HOUR + 5 * MINUTE, MONDAY2 + 3 * HOUR + 5 * MINUTE):
        decided = job(world, "decide", desk, now - MINUTE)
        assert decided.returncode == 0, decided.stderr
        result = job(world, "tick", desk, now)
        assert result.returncode == 0, result.stderr
    assert lines(result)[-1]["path_parity"] == "OK"
    hourly = ledger(desk, "hourly")
    for _, group in hourly.groupby("time"):
        members = group[group["member"] != DESK_MEMBER]["equity"]
        assert group[group["member"] == DESK_MEMBER]["equity"].iloc[0] == math.fsum(members)
    # m2's sleeve is the batch of its books at its share of the capital
    opened = paper.open_desk(desk)
    end = opened.checkpoint().time
    weeks = paper.member_weeks(ledger(desk, "books"), "m2")
    full = CausalStore.open(world.full)
    market = load_market(full, LAUNCH, end, sorted(paper.book_symbols(weeks) | {"BTCUSDT"}))
    batch = simulate(
        weeks, market, start=LAUNCH, end=end, cost_multiplier=1.0, config=opened.config("m2")
    )
    marks = hourly[hourly["member"] == "m2"].sort_values("time")
    assert np.array_equal(marks["equity"].to_numpy(), batch.hourly_equity.to_numpy())


# --------------------------------------------------------------------------------------------------
# the lock, the hung decide(), the deadlines, the detector


def _hold_lock(desk: Path):
    handle = os.open(desk / records.LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def test_the_lock_refuses_a_concurrent_job(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, FIRST)
    before = (desk / records.STATUS).read_bytes()
    handle = _hold_lock(desk)
    try:
        with pytest.raises(parity.DeskBusyError) as caught:
            tick(world, desk, LAUNCH + 4 * HOUR)
        assert caught.value.exit_code == 2
        with pytest.raises(parity.DeskBusyError):
            decide(world, desk, LAUNCH + 4 * HOUR)
        with pytest.raises(parity.DeskBusyError):
            parity.path_parity(desk, world.store)
        assert (desk / records.STATUS).read_bytes() == before  # the other job owns the status
        for command in ("tick", "decide", "parity"):
            result = job(world, command, desk, LAUNCH + 4 * HOUR)
            assert result.returncode == 2, result.stderr
            assert "DeskBusyError" in result.stderr
    finally:
        os.close(handle)
    assert tick(world, desk, LAUNCH + 4 * HOUR).end == LAUNCH + 2 * HOUR


def _hang_desk(world: fh.DeskWorld, root: Path, name: str = "hang") -> Path:
    source = fh.submission(root / f"{name}-src", "desk_momentum.py", {"hang": LAUNCH.isoformat()})
    engine.deploy(
        root / name,
        name=name,
        construction="single",
        members={"m1": source},
        streams={"m1": world.streams["m1"]},  # the earlier weeks book as desk_momentum's
        secret_start=fh.SECRET_START,
        launch=LAUNCH,
        store_root=world.store,
        now=LAUNCH - HOUR,
        bridge_start=fh.BRIDGE_START,
        journal_path=fh.ok_journal(
            root / f"{name}.journal.jsonl", name, ["m1"], candidates={"m1": source}
        ),
    )
    return root / name


def test_a_hung_decide_is_bounded_by_the_runtime_limit(world, tmp_path) -> None:
    """A cash week (R-STREAM-HASH-CASH) whose record is deterministic: the timeout's measured
    seconds are not in it, so two desks that timed out book the same row (I1)."""

    limits = StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0)
    desks = [_hang_desk(world, tmp_path, name) for name in ("hang", "hang2")]
    started = time.monotonic()
    report = decide(world, desks[0], FIRST, runtime=limits, cache=None)
    assert time.monotonic() - started < 60
    assert report.decisions == (("m1", LAUNCH, "timeout"),)
    assert report.exit_code == 4 and [i["kind"] for i in report.incidents] == ["BOOK-INVALID"]
    books = ledger(desks[0], "books")
    assert books["status"].tolist() == ["timeout"]
    assert "s)" not in books["detail"].iloc[0]  # no measured seconds
    decide(world, desks[1], FIRST + MINUTE, runtime=limits, cache=None)
    pd.testing.assert_frame_equal(
        books.drop(columns="available_time"),
        ledger(desks[1], "books").drop(columns="available_time"),
        check_exact=True,
    )
    later = tick(world, desks[0], LAUNCH + 10 * HOUR)
    assert later.hours == 8 and ledger(desks[0], "fills").empty  # cash all week
    assert later.path.state == "OK"


def test_cli_a_live_timeout_is_final_and_the_next_week_matches_the_restart(world, tmp_path):
    """Probe H, live (R-TIMEOUT-SKIP): the stateful desk_momentum times out at the launch Monday
    and books cash. The next decision replays the history skipping that week -- decide() is never
    called for it again, so the hang never recurs -- and its book is the one the broker's
    restarted worker (state rebuilt by replay) books in one continuous run; the proof agrees."""

    from crypto_trade.tournament.v8.broker import run_strategy
    from crypto_trade.tournament.v8.integrity import policy_limits

    desk = _hang_desk(world, tmp_path)
    short = ("--cpu-seconds", "2", "--wall-seconds", "10")
    assert job(world, "decide", desk, FIRST, *short).returncode == 4  # BOOK-INVALID: a timeout
    assert job(world, "tick", desk, MONDAY2 - HOUR).returncode == 0
    second = job(world, "decide", desk, MONDAY2 + 2 * HOUR + 5 * MINUTE, *short)
    assert second.returncode == 0, second.stderr
    assert lines(second)[-1]["decisions"] == [["m1", MONDAY2.isoformat(), "valid"]]
    books = paper.member_weeks(ledger(desk, "books"), "m1")
    assert [w.status for w in books] == ["timeout", "valid"]
    record = json.loads((desk / records.REPLAY_DIR / "m1.json").read_text())
    assert record["skipped"] == [LAUNCH.isoformat()]
    assert record["workers"] == 1  # decide() never called at the launch again: no hang, no restart
    continuous = run_strategy(
        desk / "frozen" / "m1" / "strategy.py",
        CausalStore.open(world.store, verify="appendlog"),
        list(mondays(paper.pass_start(fh.SECRET_START), MONDAY2 + pd.Timedelta(weeks=1))),
        limits=policy_limits(),
        runtime=StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0),
        worker=world.worker,
    )
    assert [w.status for w in continuous.weeks[-2:]] == ["timeout", "valid"]
    assert BookStream(books).sha256() == BookStream(continuous.weeks[-2:]).sha256()
    proof = job(world, "parity", desk, MONDAY2 + 3 * HOUR, "--decision", *short)
    assert proof.returncode == 0, proof.stdout + proof.stderr


def test_cli_a_hung_decide_is_a_cash_week_within_the_runtime_limit(world, tmp_path) -> None:
    desk = _hang_desk(world, tmp_path)
    started = time.monotonic()
    result = job(world, "decide", desk, FIRST, "--cpu-seconds", "2", "--wall-seconds", "10")
    assert result.returncode == 4, result.stderr
    assert time.monotonic() - started < 90
    status = status_of(desk)
    assert status["decide"]["decisions"] == [
        {"member": "m1", "monday": LAUNCH.isoformat(), "status": "timeout"}
    ]
    assert [item["kind"] for item in status["decide"]["incidents"]] == ["BOOK-INVALID"]
    assert status["decide"]["exit_code"] == 4


def _workers_of(source_dir: Path) -> list[int]:
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            command = Path(f"/proc/{name}/cmdline").read_bytes()
        except OSError:
            continue
        if str(source_dir).encode() in command:
            found.append(int(name))
    return found


def test_cli_the_job_guard_ends_a_hung_decision(world, tmp_path) -> None:
    desk = _hang_desk(world, tmp_path)
    started = time.monotonic()
    result = job(
        world,
        "decide",
        desk,
        FIRST,
        "--deadline-seconds",
        "8",  # under the runtime's 120 CPU seconds: only the deadline ends the hung decide()
        timeout=90,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 2, result.stderr
    assert "HUNG-ENGINE" in result.stderr
    assert elapsed < 120
    time.sleep(0.5)
    assert _workers_of(desk / "frozen" / "m1") == []  # the worker was killed, not orphaned
    handle = _hold_lock(desk)  # the lock died with the process
    os.close(handle)
    checkpoint = json.loads((desk / records.CHECKPOINT).read_text())
    assert checkpoint["seq"] == 0  # nothing half-written was committed
    status = status_of(desk)
    assert status["decide"]["state"] == "TRANSIENT" and status["decide"]["exit_code"] == 2
    assert status["decide"]["error"]["type"] == "OutOfTimeError"
    assert status["state"] == "DEPLOYED" and status.get("error") is None  # not the tick's


def test_cli_a_path_parity_cut_short_is_its_own_job(world, tmp_path) -> None:
    """Minor 6: a ``parity`` (path) job ended by its deadline is recorded as the ``path`` job, exit
    2; the tick's state is untouched."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, MONDAY2 - 2 * HOUR)
    before = status_of(desk)
    assert before["state"] == "TICKED"
    cut = job(world, "parity", desk, MONDAY2, "--deadline-seconds", "0.05")
    assert cut.returncode == 2, cut.stdout + cut.stderr
    assert "HUNG-ENGINE: the path of" in cut.stderr
    after = status_of(desk)
    assert after["path"]["state"] == "TRANSIENT" and after["path"]["exit_code"] == 2
    assert after["path"]["error"]["type"] == "OutOfTimeError"
    assert after["state"] == "TICKED" and after["exit_code"] == before["exit_code"]
    assert after.get("error") is None and after["checked_at"] == before["checked_at"]


def test_cli_each_desk_has_its_own_deadline(world, tmp_path) -> None:
    """R-REPLAY-BUDGET: with several desks, each job runs in its own process with its own
    deadline: a hung desk is ended, and the next desk still decides."""

    hung = _hang_desk(world, tmp_path)
    fine = world.deploy(tmp_path / "fine")
    decide(world, world.deploy(tmp_path / "warm"), FIRST)  # the shared cache holds m1's replay
    result = job(
        world,
        "decide",
        [hung, fine],
        FIRST + MINUTE,
        "--deadline-seconds",
        "25",  # under the runtime's 120 CPU seconds: only the deadline ends the hung decide()
        timeout=200,
    )
    assert result.returncode == 2, result.stderr  # the worst: the hung desk's
    assert "HUNG-ENGINE" in result.stderr
    assert status_of(hung)["decide"]["state"] == "TRANSIENT"
    assert status_of(fine)["decide"]["state"] == "DECIDED"
    assert set(ledger(fine, "books")["decision_time"]) == {LAUNCH}
    assert json.loads((hung / records.CHECKPOINT).read_text())["seq"] == 0


def _heartbeat(log: Path, at: pd.Timestamp, notices=()) -> Path:
    """The detector's log: ``notices``' signals, then a complete cycle that ended at ``at``."""

    return fh.write_notices_log(log, notices, cycles=[at])


def test_armed_desks_refuse_a_stale_or_missing_detector(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    decide(world, desk, FIRST - MINUTE)
    missing = tmp_path / "missing.jsonl"
    with pytest.raises(DetectorRefusalError, match="DETECTOR-MISSING"):
        tick(world, desk, FIRST, notices_log=missing, armed=True)
    stale = _heartbeat(tmp_path / "stale.jsonl", FIRST - pd.Timedelta(minutes=31))
    with pytest.raises(DetectorRefusalError, match="DETECTOR-STALE"):
        tick(world, desk, FIRST, notices_log=stale, armed=True)
    status = status_of(desk)
    assert status["state"] == "REFUSED" and status["exit_code"] == 3
    assert json.loads((desk / records.CHECKPOINT).read_text())["seq"] == 1  # the decision only
    # unarmed: the same stale log is an incident, and the tick goes on
    report = tick(world, desk, FIRST, notices_log=stale)
    assert report.exit_code == 4 and [i["kind"] for i in report.incidents] == ["DETECTOR-STALE"]
    # armed with a healthy detector: ticks
    healthy = _heartbeat(tmp_path / "healthy.jsonl", FIRST + 50 * MINUTE)
    assert tick(world, desk, FIRST + HOUR, notices_log=healthy, armed=True).hours
    # the real path: --armed without a log, then with a stale one
    for log in (missing, stale):
        result = job(world, "tick", desk, FIRST + 2 * HOUR, "--armed", log=log)
        assert result.returncode == 3, result.stderr
        assert "DetectorRefusalError" in result.stderr


def _bind(store: Path, log: Path) -> None:
    """A no-op append that records the notices log it read, as the live append does."""

    from crypto_trade.tournament.v8.desk import forward_store
    from crypto_trade.tournament.v8.desk.notices_log import read_log

    chain = read_log(log).entries
    with forward_store.locked(store):
        writer = forward_store.ForwardWriter(store)
        writer.prepare(rows=writer.rows, oi_rows=writer.oi_rows, symbols=[])
        writer.commit(
            funding_end=writer.funding_end,
            membership_through=writer.membership_through,
            segment={},
            meta={},
            at=writer.end,
            extra={"notices_log": {"entries": len(chain), "head": hashchain.head(chain)}},
        )


def test_a_store_bound_to_a_notices_log_refuses_without_it(world, tmp_path) -> None:
    store = tmp_path / "forward"
    shutil.copytree(world.store, store)
    log = _heartbeat(tmp_path / "notices.jsonl", LAUNCH + 2 * HOUR)
    _bind(store, log)
    desk = world.deploy(tmp_path / "desk", store=store)
    decide(world, desk, FIRST - MINUTE, store=store)
    moved = tmp_path / "moved.jsonl"
    log.rename(moved)
    with pytest.raises(DetectorRefusalError, match="NOTICES-LOG-REWRITTEN"):
        tick(world, desk, FIRST, store=store)
    # the real path (minor 13): the CLI refuses with 3, the status says why
    refused = job(world, "tick", desk, FIRST, store=store, log=tmp_path / "notices.jsonl")
    assert refused.returncode == 3 and "NOTICES-LOG-REWRITTEN" in refused.stderr
    assert status_of(desk)["error"]["type"] == "DetectorRefusalError"
    moved.rename(log)
    passed = job(world, "tick", desk, FIRST, store=store, log=log)
    assert passed.returncode == 0, passed.stderr


# --------------------------------------------------------------------------------------------------
# the record: rows are final once committed, and a job commits everything or nothing (I1)


def test_a_committed_row_is_never_rewritten(tmp_path) -> None:
    def hourly(*marks: tuple[int, float]) -> pd.DataFrame:
        return records.rows_frame(
            "hourly",
            [
                {
                    "member": "m1",
                    "time": LAUNCH + k * HOUR,
                    "equity": equity,
                    "cash": 1.0,
                    "available_time": LAUNCH,
                }
                for k, equity in marks
            ],
        )

    empty = records.empty_ledger("hourly")
    committed = records.combine("hourly", empty, hourly((1, 1.0), (2, 2.0)))
    assert len(committed) == 2
    same = records.combine(
        "hourly", committed, hourly((1, 1.0), (2, 2.0)).assign(available_time=LAUNCH + HOUR)
    )
    pd.testing.assert_frame_equal(same, committed)  # the same rows again: nothing new
    with pytest.raises(AppendInvarianceError, match="equity"):
        records.combine("hourly", committed, hourly((2, 2.0 + 1e-13)))
    more = records.combine("hourly", committed, hourly((1, 1.0), (2, 2.0), (3, 3.0)))
    assert more["equity"].tolist() == [1.0, 2.0, 3.0]


CRASH_WRAPPER = textwrap.dedent(
    '''
    """Run a CLI job that dies (os._exit(9)) at its k-th write: a ledger, the checkpoint, the
    commit chain entry, decision.json or the status file -- the write is not made."""

    import os
    import runpy
    import sys

    from crypto_trade.tournament.v8 import hashchain
    from crypto_trade.tournament.v8.desk import records

    limit, script = int(sys.argv[1]), sys.argv[2]
    count = [0]


    def counted(function):
        def write(*args, **kwargs):
            count[0] += 1
            if count[0] == limit:
                sys.stdout.flush()
                os._exit(9)
            return function(*args, **kwargs)

        return write


    records.write_atomic = counted(records.write_atomic)
    records.write_json_atomic = counted(records.write_json_atomic)
    hashchain.append = counted(hashchain.append)
    sys.argv = [script, *sys.argv[3:]]
    runpy.run_path(script, run_name="__main__")
    '''
)


def _crash_runs(world, base: Path, root: Path, command: str, at, recover_at, **kwargs):
    """For k = 1, 2, ...: a copy of ``base`` whose ``command`` job at ``at`` dies at its k-th
    write, then the next job (a CLI tick or decision at ``recover_at``); until the job writes
    everything. Yields (k, the crashed desk, whether its checkpoint was written, the recovery)."""

    wrapper = root / "crash_wrapper.py"
    wrapper.write_text(CRASH_WRAPPER)
    seq = json.loads((base / records.CHECKPOINT).read_text())["seq"]
    for k in range(1, 40):
        desk = fh.copy_desk(base, root / f"crash-{k}")
        args = job_args(world, command, desk, at, **kwargs)
        died = cli(wrapper, str(k), str(ENGINE_SCRIPT), *args)
        if died.returncode != 9:
            assert died.returncode in (0, 4), died.stderr
            return
        committed = json.loads((desk / records.CHECKPOINT).read_text())["seq"] == seq + 1
        recovered = job(world, command, desk, recover_at, **kwargs)
        yield k, desk, committed, recovered
    raise AssertionError("the job never completed")


def _same_record(a: Path, b: Path) -> None:
    for name in records.LEDGERS:
        pd.testing.assert_frame_equal(ledger(a, name), ledger(b, name), check_exact=True)
    assert (a / records.CHECKPOINT).read_bytes() == (b / records.CHECKPOINT).read_bytes()
    chain_a, chain_b = records.read_commits(a), records.read_commits(b)
    assert [e["checkpoint"] for e in chain_a] == [e["checkpoint"] for e in chain_b]


def test_cli_a_tick_that_dies_at_any_write_commits_everything_or_nothing(world, tmp_path) -> None:
    """I1 (and the re-review's probe C): the tick adopts a *late* delisting notice -- a
    DELIST-LATE incident -- and processes hours; killed before each of its writes in turn, the next
    tick discards what it left (never a parity or append-invariance break) and the record is
    exactly the one of a tick that never ran, or of one that finished."""

    store = tmp_path / "forward"
    shutil.copytree(world.store, store)
    probe = world.deploy(tmp_path / "probe", store=store)
    advance(world, probe, LAUNCH + 10 * HOUR + 5 * MINUTE, store=store)
    held = sorted(paper.open_desk(probe).checkpoint().engine_states()["m1"].holdings)
    notice_at = LAUNCH + HOUR  # late: its hour is published; seen at 7 h
    notice = fh.ForwardNotice(
        "crash-1", held[0], notice_at, LAUNCH + 7 * HOUR, LAUNCH + 7 * HOUR + MINUTE
    )
    fh.add_notice(store, notice)
    base = world.deploy(tmp_path / "base", store=store)
    advance(world, base, LAUNCH + 6 * HOUR + 5 * MINUTE, store=store)
    crash_at, recover_at = LAUNCH + 12 * HOUR + 5 * MINUTE, LAUNCH + 13 * HOUR + 5 * MINUTE
    never = fh.copy_desk(base, tmp_path / "never")
    tick(world, never, recover_at, store=store)
    finished = fh.copy_desk(base, tmp_path / "finished")
    done = tick(world, finished, crash_at, store=store)
    assert done.hours == 6 and len(ledger(finished, "exits")) == 1
    assert [i["kind"] for i in done.incidents] == ["DELIST-LATE"]
    assert bool(ledger(finished, "exits")["late"].iloc[0])
    fills = ledger(finished, "fills")
    closing = fills[
        (fills["symbol"] == held[0]) & (fills["time"] > notice_at)
        & (fills["reason"] != "rebalance")
    ]
    assert len(closing) == 1  # the delisting exit, at the next traded open (or a stop)
    tick(world, finished, recover_at, store=store)
    seen = {True: 0, False: 0}
    for k, desk, committed, recovered in _crash_runs(
        world, base, tmp_path, "tick", crash_at, recover_at, store=store
    ):
        # the recovery adopts the notice again (DELIST-LATE, 4) unless the dead tick committed
        assert recovered.returncode == (0 if committed else 4), (k, recovered.stderr)
        assert lines(recovered)[-1]["path_parity"] == "OK"
        _same_record(desk, finished if committed else never)
        seen[committed] += 1
        assert parity.path_parity(desk, store).state == "OK"
    assert seen[False] >= 5 and seen[True] == 2  # each ledger, the marker; the chain, the status


def test_cli_a_decision_that_dies_at_any_write_commits_everything_or_nothing(world, tmp_path):
    base = world.deploy(tmp_path / "base")
    decide(world, world.deploy(tmp_path / "warm"), FIRST)  # the shared cache holds the replay
    never = fh.copy_desk(base, tmp_path / "never")
    decide(world, never, FIRST + MINUTE)
    finished = fh.copy_desk(base, tmp_path / "finished")
    decide(world, finished, FIRST)
    decide(world, finished, FIRST + MINUTE)
    seen = {True: 0, False: 0}
    for k, desk, committed, recovered in _crash_runs(
        world, base, tmp_path, "decide", FIRST, FIRST + MINUTE
    ):
        assert recovered.returncode == 0, (k, recovered.stderr)
        _same_record(desk, finished if committed else never)
        seen[committed] += 1
        assert set(ledger(desk, "books")["decision_time"]) == {LAUNCH}
    # the replay record, the books, the marker; the chain entry, decision.json, the status
    assert seen[False] == 3 and seen[True] == 3


def test_a_dead_jobs_rows_are_discarded_never_compared(world, tmp_path) -> None:
    """Rows written after the checkpoint's ``now`` are a dead job's: tampered or not, the next
    job discards them, even at an earlier clock than the dead job's, and derives them again."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 5 * HOUR + 5 * MINUTE)
    saved = {name: (desk / name).read_bytes() for name in (records.CHECKPOINT, records.COMMITS)}
    tick(world, desk, LAUNCH + 9 * HOUR + 5 * MINUTE)
    for name, data in saved.items():  # as if it died before its marker
        (desk / name).write_bytes(data)
    path = records.ledger_path(desk, "hourly")
    frame = pd.read_parquet(path)
    dead = frame["time"] > LAUNCH + 3 * HOUR
    frame.loc[dead, "equity"] = frame.loc[dead, "equity"] + 1.0
    frame.to_parquet(path, index=False)
    recovered = tick(world, desk, LAUNCH + 7 * HOUR + 5 * MINUTE)  # before the dead job's now
    assert recovered.dropped_residue > 0 and recovered.path.state == "OK"
    marks = ledger(desk, "hourly")
    assert (marks["available_time"] <= LAUNCH + 7 * HOUR + 5 * MINUTE).all()
    assert marks["time"].max() == LAUNCH + 5 * HOUR
    assert tick(world, desk, LAUNCH + 10 * HOUR + 5 * MINUTE).path.state == "OK"


def test_cli_a_job_that_touches_other_ledgers_still_discards_a_dead_jobs_rows(world, tmp_path):
    """The next commit rewrites every ledger holding a dead job's rows, even one it adds nothing
    to: a decision after a dead tick leaves no hourly row that a later commit's ``now`` would
    turn into a published one."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 5 * HOUR + 5 * MINUTE)
    clean = fh.copy_desk(desk, tmp_path / "clean")
    saved = {name: (desk / name).read_bytes() for name in (records.CHECKPOINT, records.COMMITS)}
    tick(world, desk, LAUNCH + 9 * HOUR + 5 * MINUTE)
    for name, data in saved.items():  # it died before its marker
        (desk / name).write_bytes(data)
    for target in (desk, clean):
        decided = job(world, "decide", target, MONDAY2 + 2 * HOUR + 5 * MINUTE)
        assert decided.returncode == 0, decided.stderr
        ticked = job(world, "tick", target, MONDAY2 + 3 * HOUR)
        assert ticked.returncode == 0, ticked.stderr
        assert lines(ticked)[-1]["path_parity"] == "OK"
    for name in records.LEDGERS:
        pd.testing.assert_frame_equal(ledger(desk, name), ledger(clean, name), check_exact=True)


def test_cli_a_committed_row_or_checkpoint_edited_is_refused(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 6 * HOUR + 5 * MINUTE)
    path = records.ledger_path(desk, "fills")
    original = path.read_bytes()
    frame = pd.read_parquet(path)
    frame.loc[0, "price"] = frame.loc[0, "price"] * 1.01
    frame.to_parquet(path, index=False)
    with pytest.raises(CheckpointError, match="fills"):
        tick(world, desk, LAUNCH + 7 * HOUR + 5 * MINUTE)
    refused = job(world, "tick", desk, LAUNCH + 7 * HOUR + 10 * MINUTE)
    assert refused.returncode == 3 and "CheckpointError" in refused.stderr
    assert "ledger fills" in refused.stderr
    assert status_of(desk)["error"]["type"] == "CheckpointError"
    path.write_bytes(original)
    body = json.loads((desk / records.CHECKPOINT).read_text())
    body["time"] = (LAUNCH + 3 * HOUR).isoformat()  # an edited checkpoint
    (desk / records.CHECKPOINT).write_text(json.dumps(body))
    with pytest.raises(CheckpointError, match="hash"):
        tick(world, desk, LAUNCH + 7 * HOUR + 5 * MINUTE)
    refused = job(world, "decide", desk, LAUNCH + 7 * HOUR + 10 * MINUTE)
    assert refused.returncode == 3 and "hash does not check" in refused.stderr


def test_cli_a_rolled_back_checkpoint_is_refused_and_a_lost_chain_entry_repaired(world, tmp_path):
    """Minor 12: the checkpoint must end the commit chain. One restored from an earlier commit
    (with its ledgers) is refused; one a job wrote before dying without its chain entry is the
    chain's next entry, appended by the next job."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 4 * HOUR + 5 * MINUTE)
    backup = fh.copy_desk(desk, tmp_path / "backup")
    tick(world, desk, LAUNCH + 8 * HOUR + 5 * MINUTE)
    rolled = fh.copy_desk(desk, tmp_path / "rolled")
    shutil.copy(backup / records.CHECKPOINT, rolled / records.CHECKPOINT)
    shutil.rmtree(rolled / records.LEDGER_DIR)
    shutil.copytree(backup / records.LEDGER_DIR, rolled / records.LEDGER_DIR)
    refused = job(world, "tick", rolled, LAUNCH + 9 * HOUR + 5 * MINUTE)
    assert refused.returncode == 3 and "rolled back" in refused.stderr
    assert "CheckpointError" in refused.stderr
    # the chain's last entry lost: the checkpoint is one ahead, and the next job repairs it
    lost = fh.copy_desk(desk, tmp_path / "lost")
    chain = (lost / records.COMMITS).read_text().splitlines(keepends=True)
    (lost / records.COMMITS).write_text("".join(chain[:-1]))
    repaired = job(world, "tick", lost, LAUNCH + 9 * HOUR + 5 * MINUTE)
    assert repaired.returncode == 0, repaired.stderr
    entries = records.read_commits(lost)
    assert [e["job"] for e in entries][-2:] == ["repaired", "tick"]
    assert entries[-2]["checkpoint"] == records.read_commits(desk)[-1]["checkpoint"]
    # two entries lost: no longer the next one -- refused
    gone = fh.copy_desk(desk, tmp_path / "gone")
    (gone / records.COMMITS).write_text("".join(chain[:-2]))
    assert job(world, "tick", gone, LAUNCH + 9 * HOUR + 5 * MINUTE).returncode == 3


def test_cli_a_clock_that_goes_backwards_is_refused(world, tmp_path) -> None:
    """A clock behind the last commit by a minute or more is a refusal (3); a step under a minute
    -- a job whose clock was read before a concurrent commit -- is transient (2, retry; minor 3);
    a commit at the last commit's instant is transient too (every commit is strictly later)."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 5 * HOUR)
    with pytest.raises(CheckpointError, match="before the last commit"):
        tick(world, desk, LAUNCH + 4 * HOUR)
    backwards = job(world, "tick", desk, LAUNCH + 4 * HOUR)
    assert backwards.returncode == 3 and "before the last commit" in backwards.stderr
    edge = job(world, "tick", desk, LAUNCH + 5 * HOUR - MINUTE)  # exactly a minute: a refusal
    assert edge.returncode == 3 and "CheckpointError" in edge.stderr
    step = job(world, "decide", desk, LAUNCH + 5 * HOUR - 30 * pd.Timedelta(seconds=1))
    assert step.returncode == 2 and "clock step" in step.stderr
    assert status_of(desk)["decide"]["state"] == "TRANSIENT"
    same = tick(world, desk, LAUNCH + 5 * HOUR)  # the same instant: nothing to commit
    assert same.state == "IDLE" and same.hours == 0
    other = world.deploy(tmp_path / "other", now=FIRST)  # deployed when the decision is due
    with pytest.raises(DeskTransientError, match="not after the last commit"):
        decide(world, other, FIRST)
    refused = job(world, "decide", other, FIRST)
    assert refused.returncode == 2 and "not after the last commit" in refused.stderr
    assert decide(world, other, FIRST + MINUTE).decisions == (("m1", LAUNCH, "valid"),)


def test_a_job_without_a_clock_reads_it_under_the_lock(world, tmp_path) -> None:
    """Minor 3: with no ``now`` a job reads the wall clock once it holds the lock."""

    desk = world.deploy(tmp_path / "desk")
    before = pd.Timestamp.now(tz="UTC")
    report = engine.tick(desk, store_root=world.store)
    after = pd.Timestamp.now(tz="UTC")
    assert before <= report.now <= after
    assert before <= utc(status_of(desk)["checked_at"]) <= after


def test_cli_an_unexpected_failure_is_a_refusal_with_its_status(world, tmp_path) -> None:
    """Minor 5: anything unexpected is exit 3 (never 1), written to the status under the lock."""

    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, LAUNCH + 4 * HOUR + 5 * MINUTE)
    records.ledger_path(desk, "fills").write_bytes(b"PAR1 not a parquet file")
    for command in ("tick", "decide"):
        result = job(world, command, desk, LAUNCH + 5 * HOUR + 5 * MINUTE)
        assert result.returncode == 3, (command, result.stderr)
    status = status_of(desk)
    assert status["state"] == "REFUSED" and status["error"]["type"]
    assert status["decide"]["state"] == "REFUSED"


# --------------------------------------------------------------------------------------------------
# the status file, the bridge, the CLIs


def test_the_status_file_tells_the_watchdog_what_happened(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    status = status_of(desk)
    assert status["state"] == "DEPLOYED" and status["parity"]["path"]["state"] == "UNVERIFIED"
    advance(world, desk, FIRST)
    now = LAUNCH + 9 * HOUR + 5 * MINUTE
    tick(world, desk, now)
    status = status_of(desk)
    assert status["state"] == "TICKED" and status["exit_code"] == 0
    assert status["checked_at"] == now.isoformat()
    assert status["checkpoint"]["time"] == (LAUNCH + 7 * HOUR).isoformat()
    assert status["lag_hours"] == 0
    assert status["parity"]["path"]["state"] == "OK"
    assert set(status["held"]) == {"m1"} and status["held"]["m1"]
    assert status["deferred"] == {"m1": {}} and status["exits"] == []
    assert status["terminations"] == [] and status["vetoed"] == []
    assert set(status["equity"]) == {"m1", DESK_MEMBER}
    assert status["detector"]["state"] == "MISSING"
    assert status["decide"]["state"] == "DECIDED"
    assert parity.desk_parity(desk)["path"]["state"] == "OK"
    assert engine.held_symbols([desk]) == status["held"]["m1"]
    # each job's timing (I2)
    parity.decision_parity(desk, world.store, world.worker, now=now + MINUTE)
    timings = status_of(desk)["timings"]
    assert set(timings) == {"tick", "decide", "proof"}
    assert timings["tick"]["total"] >= timings["tick"]["hours"] >= 0
    assert timings["decide"]["seconds"] > 0 and "m1" in timings["decide"]["replays"]
    assert timings["proof"]["seconds"] > 0
    assert status_of(desk)["proof"]["state"] == "OK"
    # the status CLI
    shown = cli(ENGINE_SCRIPT, "status", "--desk", str(desk))
    assert shown.returncode == 0 and json.loads(shown.stdout)["desk"] == "desk-test"


def test_the_bridge_is_loaded_once_and_never_rewritten(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    bridge = ledger(desk, "bridge_hourly")
    assert len(bridge) == (LAUNCH - fh.BRIDGE_START) // HOUR
    assert not bridge["official"].any() and set(bridge["source"]) == {"desk-reference"}
    # the deploy is one commit: the bridge is in its checkpoint
    assert [e["job"] for e in records.read_commits(desk)] == ["deploy"]
    body = json.loads((desk / records.CHECKPOINT).read_text())
    assert body["seq"] == 0 and body["ledgers"]["bridge_hourly"]["rows"] == len(bridge)
    store = CausalStore.open(world.store, verify="appendlog")
    marks, returns = paper.bridge_reference(paper.open_desk(desk), store, "m1")
    loaded = engine.load_bridge(
        desk, "m1", marks, returns, now=LAUNCH, source="desk-reference", store_root=world.store
    )
    assert loaded == 0
    with pytest.raises(AppendInvarianceError):
        engine.load_bridge(
            desk, "m1", marks * 1.001, returns, now=LAUNCH, source="x", store_root=world.store
        )
    # the real path: the deploy script's bridge loader
    hourly = tmp_path / "hourly.parquet"
    daily = tmp_path / "daily.parquet"
    pd.DataFrame({"time": marks.index, "equity": marks.to_numpy() * 1.001}).to_parquet(hourly)
    pd.DataFrame({"day": returns.index, "return": returns.to_numpy()}).to_parquet(daily)
    result = cli(
        DEPLOY_SCRIPT,
        "--now",
        LAUNCH.isoformat(),
        "bridge",
        "--desk",
        str(desk),
        "--member",
        "m1",
        "--hourly",
        str(hourly),
        "--daily",
        str(daily),
        "--store",
        str(world.store),
    )
    assert result.returncode == 3, result.stderr
    assert "AppendInvarianceError" in result.stderr
    # Task 32's rows that are not the desk's frozen reference are refused at deploy: nothing left
    with pytest.raises(HistoricalParityError):
        world.deploy(tmp_path / "other", bridge={"m1": (marks * 1.001, returns)})
    assert not (tmp_path / "other").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".other.deploy-")]


def test_a_stream_without_the_lost_record_is_refused_for_deploy(world, tmp_path) -> None:
    """R-LOST-EXPLICIT: a frozen stream written before the broker recorded lost workers carries no
    record (its frame lacks the columns): the deploy refuses it, library and CLI (3), and says to
    re-run the catch-up; nothing is left."""

    from crypto_trade.tournament.v8.books import LEGACY_FRAME_COLUMNS

    frame = world.streams["m1"].to_frame()[list(LEGACY_FRAME_COLUMNS)]
    old = BookStream.from_frame(frame)
    assert old.sha256() == world.streams["m1"].sha256()
    with pytest.raises(ValueError, match="re-run the catch-up"):
        world.deploy(tmp_path / "library", streams={"m1": old})
    assert not (tmp_path / "library").exists()
    path = tmp_path / "old.parquet"
    frame.to_parquet(path, index=False)
    journal_path = fh.ok_journal(
        tmp_path / "journal.jsonl", "old", ["m1"], candidates=world.submissions
    )
    refused = cli(
        DEPLOY_SCRIPT,
        "--now",
        (LAUNCH - HOUR).isoformat(),
        "deploy",
        "--desk",
        str(tmp_path / "cli"),
        "--name",
        "old",
        "--construction",
        "single",
        "--member",
        f"m1={world.submissions['m1']}",
        "--stream",
        f"m1={path}",
        "--secret-start",
        str(fh.SECRET_START),
        "--launch",
        LAUNCH.date().isoformat(),
        "--store",
        str(world.store),
        "--bridge-start",
        fh.BRIDGE_START.date().isoformat(),
        "--journal",
        str(journal_path),
    )
    assert refused.returncode == 3 and "re-run the catch-up" in refused.stderr
    assert not (tmp_path / "cli").exists()


def test_deploy_binds_each_stream_file_to_the_catch_up_record(world, tmp_path) -> None:
    """Polish (Task 34): the catch-up journals each member's frozen stream file (its sha256 covers
    the lost-worker record, which stream_sha leaves out). A forged lost mark on a cash week -- the
    same stream_sha, other bytes -- is refused, and so is a stream that is not its file; a verdict
    that journals the files needs them, and a deploy given files needs the record."""

    from crypto_trade.tournament.v8.engine import WeekBook

    weeks = list(world.streams["m1"].weeks)
    weeks[5] = WeekBook(weeks[5].decision_time, "error", None, "ValueError: boom")
    genuine = BookStream(tuple(weeks))
    weeks[5] = WeekBook(weeks[5].decision_time, "error", None, "ValueError: boom", True, "death")
    forged = BookStream(tuple(weeks))
    assert forged.sha256() == genuine.sha256()  # the record sits outside stream_sha
    files = {}
    for name, stream in (("genuine", genuine), ("forged", forged)):
        files[name] = tmp_path / f"{name}.books.parquet"
        stream.to_frame().to_parquet(files[name], index=False)
    bound = fh.ok_journal(
        tmp_path / "bound.jsonl",
        "desk-test",
        ["m1"],
        streams={"m1": files["genuine"]},
        candidates=world.submissions,
    )

    def deploy(target: str, stream: BookStream, journal_path: Path, **kwargs) -> Path:
        return world.deploy(
            tmp_path / target, streams={"m1": stream}, journal_path=journal_path, **kwargs
        )

    cases = [
        ("forged-file", forged, bound, {"m1": files["forged"]}, "not the frozen stream file"),
        ("forged-object", forged, bound, {"m1": files["genuine"]}, "not the one in"),
        ("no-files", genuine, bound, None, "pass that file"),
        (
            "no-record",
            genuine,
            fh.ok_journal(
                tmp_path / "plain.jsonl", "desk-test", ["m1"], candidates=world.submissions
            ),
            {"m1": files["genuine"]},
            "journals no frozen stream file",
        ),
    ]
    for target, stream, journal_path, stream_files, match in cases:
        with pytest.raises(DeskRefusalError, match=match):
            deploy(target, stream, journal_path, stream_files=stream_files)
        assert not (tmp_path / target).exists() or not any((tmp_path / target).iterdir())
    desk = deploy("ok", genuine, bound, stream_files={"m1": files["genuine"]})
    assert paper.open_desk(desk).spec.members == ("m1",)


def _deploy_args(world, tmp_path: Path, desk: str, member: Path, journal_path: Path) -> list:
    stream = tmp_path / "m1.books.parquet"
    if not stream.exists():
        world.streams["m1"].to_frame().to_parquet(stream, index=False)
    return [
        "--now", (LAUNCH - HOUR).isoformat(), "deploy", "--desk", str(tmp_path / desk),
        "--name", "desk-test", "--construction", "single", "--member", f"m1={member}",
        "--stream", f"m1={stream}", "--secret-start", str(fh.SECRET_START),
        "--launch", LAUNCH.date().isoformat(), "--store", str(world.store),
        "--bridge-start", fh.BRIDGE_START.date().isoformat(), "--journal", str(journal_path),
    ]  # fmt: skip


def test_deploy_refuses_a_member_that_is_not_its_frozen_candidate(world, tmp_path) -> None:
    """Finding 3 of the adversarial review (R-DESK-IS-FROZEN), on the real path: the deploy CLI
    given another finalist's ``strategy.py`` for a lane -- its frozen stream bound to the catch-up
    record, its team's frozen candidate another file -- refuses (exit 3) and writes nothing: no
    desk, no ``desk_deployed``. The right file deploys, and its sha256 is in the binding."""

    from crypto_trade.tournament.v8 import journal

    stream = tmp_path / "m1.books.parquet"
    world.streams["m1"].to_frame().to_parquet(stream, index=False)
    journal_path = fh.ok_journal(
        tmp_path / "journal.jsonl",
        "desk-test",
        ["m1"],
        streams={"m1": stream},
        candidates=world.submissions,
    )
    before = journal_path.read_bytes()
    other = world.submissions["m2"]  # another finalist's file in m1's lane
    swapped = cli(DEPLOY_SCRIPT, *_deploy_args(world, tmp_path, "swapped", other, journal_path))
    assert swapped.returncode == 3, swapped.stdout + swapped.stderr
    assert "is not the frozen candidate" in swapped.stderr
    assert not (tmp_path / "swapped").exists() or not any((tmp_path / "swapped").iterdir())
    assert journal_path.read_bytes() == before
    right = world.submissions["m1"]
    done = cli(DEPLOY_SCRIPT, *_deploy_args(world, tmp_path, "desk", right, journal_path))
    assert done.returncode == 0, done.stderr
    bound = json.loads((tmp_path / "desk" / records.DESK_FILE).read_text())["binding"]
    expected = hashlib.sha256(world.submissions["m1"].read_bytes()).hexdigest()
    assert bound["candidates"] == {"m1": expected}
    assert [r.event_type for r in journal.read(journal_path)][-1] == "desk_deployed"


def test_no_desk_is_deployed_while_the_users_stop_is_in_force(world, tmp_path) -> None:
    """Task 38: a hold not lifted by a resume, or a cancel of the tournament, refuses the deploy
    (``user_word.stop_problem``) before anything is written; the resume lets it deploy."""

    from crypto_trade.tournament.v8 import decide

    journal_path = fh.ok_journal(
        tmp_path / "journal.jsonl", "desk-test", ["m1"], candidates=world.submissions
    )
    decide.record_decision(journal_path, quote="Hold.", decision={"action": "hold"})
    with pytest.raises(DeskRefusalError, match=r"deploy refused: the user's hold \(#"):
        world.deploy(tmp_path / "held", journal_path=journal_path)
    assert not (tmp_path / "held").exists() or not any((tmp_path / "held").iterdir())
    decide.record_decision(journal_path, quote="Resume.", decision={"action": "resume"})
    desk = world.deploy(tmp_path / "resumed", journal_path=journal_path)
    assert paper.open_desk(desk).spec.members == ("m1",)
    cancelled = fh.ok_journal(
        tmp_path / "cancelled.jsonl", "desk-test", ["m1"], candidates=world.submissions
    )
    decide.record_decision(
        cancelled, quote="Cancel it all.", decision={"action": "cancel", "scope": "tournament"}
    )
    with pytest.raises(DeskRefusalError, match="cancelled the tournament"):
        world.deploy(tmp_path / "cancelled", journal_path=cancelled)


def test_the_frozen_candidate_is_the_freeze_records_and_the_catch_ups(world, tmp_path) -> None:
    """In process, every way the binding refuses: no frozen field, a freeze record that is not
    the journaled one, a verdict of another batch, a catch-up that evaluated another candidate than
    the frozen one -- each before anything is written."""

    from crypto_trade.tournament.v8 import journal

    def journal_with(name: str, edit) -> Path:
        path = tmp_path / f"{name}.jsonl"
        batch = fh.frozen_field(path, {"m1": world.submissions["m1"]})
        events = edit(path, batch)
        return fh.write_journal(path, events)

    verdict = functools.partial(fh.catchup_verdict, "desk-test", {"m1": []}, share=0.0)
    unfrozen = fh.write_journal(tmp_path / "unfrozen.jsonl", [verdict()])

    def edited_record(path: Path, batch: str) -> list:
        record = path.with_name(path.stem + ".freeze-record.json")
        record.write_text(record.read_text() + " ")
        return [verdict(batch=batch)]

    def other_attempt(path: Path, batch: str) -> list:
        sha = hashlib.sha256(world.submissions["m2"].read_bytes()).hexdigest()
        evaluated = {
            "batch": batch, "stage": "catchup", "point": "m1", "team": "m1", "attempt": 2,
            "candidate_sha": sha,
        }  # fmt: skip
        return [("official_evaluated", evaluated), verdict(batch=batch, attempt=2)]

    cases = [
        ("unfrozen", unfrozen, "0 field_frozen records"),
        ("edited", journal_with("edited", edited_record), "not the freeze record"),
        ("other-batch", journal_with("other", lambda p, b: [verdict(batch="c" * 64)]), "batch"),
        ("other-candidate", journal_with("attempt", other_attempt), "not the frozen"),
    ]
    for target, journal_path, match in cases:
        before = journal_path.read_bytes()
        with pytest.raises(DeskRefusalError, match=match):
            world.deploy(tmp_path / target, journal_path=journal_path)
        assert not (tmp_path / target).exists() or not any((tmp_path / target).iterdir())
        assert journal_path.read_bytes() == before
    assert [r.event_type for r in journal.read(unfrozen)] == ["catchup_verdict"]


def test_cli_deploy_writes_a_desk_and_refuses_an_occupied_directory(world, tmp_path) -> None:
    stream = tmp_path / "m1.books.parquet"
    world.streams["m1"].to_frame().to_parquet(stream, index=False)
    args = [
        "--now",
        (LAUNCH - HOUR).isoformat(),
        "deploy",
        "--desk",
        str(tmp_path / "desk"),
        "--name",
        "desk-cli",
        "--construction",
        "single",
        "--member",
        f"m1={world.submissions['m1']}",
        "--stream",
        f"m1={stream}",
        "--secret-start",
        str(fh.SECRET_START),
        "--launch",
        LAUNCH.date().isoformat(),
        "--store",
        str(world.store),
        "--bridge-start",
        fh.BRIDGE_START.date().isoformat(),
        "--stream-sha",
        f"m1={world.streams['m1'].sha256()}",
    ]
    # minor 1: the journal is required, its verdict must exist for the desk and name every lane
    missing = cli(DEPLOY_SCRIPT, *args[:4], str(tmp_path / "no-journal"), *args[5:])
    assert missing.returncode == 3 and "--journal is required" in missing.stderr
    other = fh.ok_journal(
        tmp_path / "other.jsonl", "another-desk", ["m1"], candidates=world.submissions
    )
    unnamed = cli(DEPLOY_SCRIPT, *args, "--journal", str(other))
    assert unnamed.returncode == 3 and "holds no catchup_verdict for desk-cli" in unnamed.stderr
    partial = fh.ok_journal(
        tmp_path / "partial.jsonl", "desk-cli", ["m9"], candidates={"m9": world.submissions["m1"]}
    )
    short = cli(DEPLOY_SCRIPT, *args, "--journal", str(partial))
    assert short.returncode == 3 and "does not name ['m1']" in short.stderr
    assert not (tmp_path / "desk").exists() and not (tmp_path / "no-journal").exists()
    journal_path = fh.ok_journal(
        tmp_path / "journal.jsonl",
        "desk-cli",
        ["m1"],
        streams={"m1": stream},
        candidates=world.submissions,
    )
    args += ["--journal", str(journal_path)]
    result = cli(DEPLOY_SCRIPT, *args)
    assert result.returncode == 0, result.stderr
    bound = json.loads((tmp_path / "desk" / records.DESK_FILE).read_text())["binding"]
    from crypto_trade.tournament.v8 import journal

    *_, verdict, deployed = journal.read(journal_path)  # gap G1: the deploy journals itself
    assert deployed.event_type == "desk_deployed" and deployed.payload["desk"] == "desk-cli"
    assert bound["verdict"] == {"sequence": verdict.sequence, "record": verdict.record_sha256}
    assert bound["vetoes"] == {}
    # the bound verdict, replaced in the journal, is drift at every decision (exit 3)
    replaced = fh.copy_desk(tmp_path / "desk", tmp_path / "replaced")
    journal_path.rename(tmp_path / "journal.saved.jsonl")
    fh.write_journal(journal_path, [fh.catchup_verdict("desk-cli", {"m1": ["PARITY"]}, share=0.0)])
    drift = job(world, "decide", replaced, FIRST)
    assert drift.returncode == 3 and "no longer holds the catch-up verdict" in drift.stderr
    (tmp_path / "journal.saved.jsonl").replace(journal_path)
    assert json.loads(result.stdout)["members"] == ["m1"]
    again = cli(DEPLOY_SCRIPT, *args)
    assert again.returncode == 3 and "FileExistsError" in again.stderr
    verify = cli(DEPLOY_SCRIPT, "verify", "--desk", str(tmp_path / "desk"))
    assert verify.returncode == 0, verify.stderr
    wrong = list(args)
    wrong[wrong.index(f"m1={world.streams['m1'].sha256()}")] = "m1=" + "0" * 64
    wrong[4] = str(tmp_path / "desk2")
    refused = cli(DEPLOY_SCRIPT, *wrong)
    assert refused.returncode == 3 and "stream_sha" in refused.stderr
    held = cli(ENGINE_SCRIPT, "held", "--desk", str(tmp_path / "desk"))
    assert held.returncode == 0 and held.stdout.strip() == ""


def test_cli_the_worst_exit_code_of_several_desks_wins(world, tmp_path) -> None:
    stale = _heartbeat(tmp_path / "stale.jsonl", FIRST - pd.Timedelta(hours=2))
    review = world.deploy(tmp_path / "review")  # a DETECTOR-STALE incident: 4
    drifted = world.deploy(tmp_path / "drifted")  # refused: 3
    record = json.loads((drifted / records.DESK_FILE).read_text())
    record["binding"]["launch"] = MONDAY2.isoformat()
    (drifted / records.DESK_FILE).write_text(json.dumps(record))
    busy = world.deploy(tmp_path / "busy")  # busy: 2
    handle = _hold_lock(busy)
    try:
        assert job(world, "tick", [review, drifted, busy], FIRST, log=stale).returncode == 3
        assert job(world, "tick", [busy, review], FIRST + HOUR, log=stale).returncode == 4
        assert job(world, "tick", [busy], FIRST + HOUR, log=stale).returncode == 2
    finally:
        os.close(handle)
    assert job(world, "tick", [busy], FIRST + 2 * HOUR, log=stale).returncode == 4


# --------------------------------------------------------------------------------------------------
# the decision job (R-REPLAY-BUDGET)


def test_cli_decide_shares_one_replay_across_desks_through_the_cache(world, tmp_path) -> None:
    """One replay per (source, S, store, through): a single desk of m1 and an ensemble whose sleeve
    is m1 replay it once; a damaged cache entry is a miss, replayed again."""

    cache = tmp_path / "cache"
    single = world.deploy(tmp_path / "single")
    ensemble = world.deploy(tmp_path / "ens", lanes=("m1", "m2"), construction="sleeves")
    result = job(world, "decide", [single, ensemble], FIRST, cache=cache)
    assert result.returncode == 0, result.stderr
    first, second = lines(result)
    assert first["replays"]["m1"]["cached"] is False
    assert second["replays"]["m1"]["cached"] is True  # read from the cache, not replayed
    assert second["replays"]["m2"]["cached"] is False
    assert second["replays"]["m1"]["key"] == first["replays"]["m1"]["key"]
    books = ledger(ensemble, "books")
    assert (
        books[books["member"] == "m1"]
        .drop(columns=["available_time"])
        .reset_index(drop=True)
        .equals(ledger(single, "books").drop(columns=["available_time"]))
    )
    # a damaged entry: a miss, replayed again, the same decision
    key = first["replays"]["m1"]["key"]
    (cache / f"{key}.parquet").write_bytes(b"damaged")
    third = world.deploy(tmp_path / "third")
    again = job(world, "decide", third, FIRST, cache=cache)
    assert again.returncode == 0, again.stderr
    assert lines(again)[0]["replays"]["m1"]["cached"] is False
    pd.testing.assert_frame_equal(
        ledger(third, "books").drop(columns="available_time"),
        ledger(single, "books").drop(columns="available_time"),
    )


def test_desks_with_different_published_timeouts_never_share_a_replay(world, tmp_path) -> None:
    """R-TIMEOUT-SKIP: identical source and runtime, different final cash histories."""
    source = fh.submission(tmp_path / "slow-src", "desk_momentum.py", {"hang": LAUNCH.isoformat()})
    source.write_text(
        source.read_text().replace("while True:\n                pass", "time.sleep(12)")
    )
    desks = []
    for name in ("timed-out", "completed"):
        path = tmp_path / name
        engine.deploy(
            path, name=name, construction="single", members={"m1": source},
            streams={"m1": world.streams["m1"]}, secret_start=fh.SECRET_START,
            launch=LAUNCH, store_root=world.store, now=LAUNCH - HOUR,
            bridge_start=fh.BRIDGE_START,
            journal_path=fh.ok_journal(
                tmp_path / f"{name}.jsonl", name, ["m1"], candidates={"m1": source}
            ),
        )
        desks.append(path)
    cache = tmp_path / "shared-cache"
    short = ("--cpu-seconds", "5", "--wall-seconds", "5")
    wide = ("--cpu-seconds", "5", "--wall-seconds", "30")
    assert job(world, "decide", desks[0], FIRST, *short, cache=cache).returncode == 4
    valid = job(world, "decide", desks[1], FIRST, *wide, cache=cache)
    assert valid.returncode == 0, valid.stdout + valid.stderr
    assert ledger(desks[0], "books")["status"].tolist() == ["timeout"]
    assert set(ledger(desks[1], "books")["status"]) == {"valid"}
    for desk in desks:
        assert job(world, "tick", desk, MONDAY2 - HOUR).returncode == 0
    next_week = job(world, "decide", desks, MONDAY2 + 2 * HOUR + 5 * MINUTE, *wide, cache=cache)
    assert next_week.returncode == 0, next_week.stdout + next_week.stderr
    reports = lines(next_week)
    assert all(r["replays"]["m1"]["cached"] is False for r in reports)
    assert reports[0]["replays"]["m1"]["key"] != reports[1]["replays"]["m1"]["key"]
    first, second = [paper.member_weeks(ledger(desk, "books"), "m1")[-1] for desk in desks]
    assert first.status == second.status == "valid"
    assert BookStream((first,)).sha256() != BookStream((second,)).sha256()


def test_cli_a_tick_never_decides_and_alerts_when_the_decision_is_late(world, tmp_path) -> None:
    """The tick processes no hour at or after a Monday whose book is not published; past
    ``decision_wait_alert_hours`` it alerts (DECISION-LATE, exit 4); a late book waits for its
    actual publication's eligible hour."""

    desk = world.deploy(tmp_path / "desk")
    assert job(world, "decide", desk, FIRST - MINUTE).returncode == 0
    waits = job(world, "tick", desk, MONDAY2 + 3 * HOUR)
    assert waits.returncode == 0, waits.stderr
    line = lines(waits)[-1]
    assert line["state"] == "WAITING" and line["to"] == MONDAY2.isoformat()
    assert "not published" in line["waiting"]
    alert = MONDAY2 + 2 * HOUR + pd.Timedelta(hours=POLICY.paper.decision_wait_alert_hours)
    on_time = job(world, "tick", desk, alert)
    assert on_time.returncode == 0 and lines(on_time)[-1]["incidents"] == []
    late = job(world, "tick", desk, alert + 5 * MINUTE)
    assert late.returncode == 4, late.stderr
    assert lines(late)[-1]["incidents"] == ["DECISION-LATE"]
    assert set(ledger(desk, "books")["decision_time"]) == {LAUNCH}
    decided = job(world, "decide", desk, alert + 10 * MINUTE)
    assert decided.returncode == 0, decided.stderr
    after = job(world, "tick", desk, alert + 15 * MINUTE)
    assert after.returncode == 0, after.stderr
    assert lines(after)[-1]["to"] == (alert + 15 * MINUTE - 2 * HOUR).floor("h").isoformat()
    fills = ledger(desk, "fills")
    assert not (fills[fills["reason"] == "rebalance"]["time"] == MONDAY2).any()
    eligible = paper.publication_schedule(desk, ledger(desk, "books"))[MONDAY2]
    assert eligible > alert + 10 * MINUTE
    filled = job(world, "tick", desk, eligible + 3 * HOUR)
    assert filled.returncode == 0, filled.stderr
    fills = ledger(desk, "fills")
    assert (fills[fills["reason"] == "rebalance"]["time"] == eligible).any()


def test_cli_processing_waits_at_a_monday_whose_universe_is_not_appended(world, tmp_path) -> None:
    """The append writes a week's membership once a detector cycle that started after
    ``t0 + 2 h`` completed; until the store has it, the desk does not decide that Monday and does
    not process past it (read from the store, never recomputed)."""

    store = fh.build_forward_store(
        tmp_path / "forward",
        full=world.full,
        base=fh.base_generation(tmp_path, fh.CUT),
        through=MONDAY2 + HOUR,  # bars through Monday 00:00, but no week of MONDAY2 yet
    )
    assert utc(CausalStore.open(store, verify="appendlog").manifest["membership_through"]) < MONDAY2
    desk = world.deploy(tmp_path / "desk", store=store)
    assert job(world, "decide", desk, FIRST, store=store).returncode == 0
    waiting = job(world, "decide", desk, MONDAY2 + 3 * HOUR + 5 * MINUTE, store=store)
    assert waiting.returncode == 0, waiting.stderr
    line = lines(waiting)[-1]
    assert line["state"] == "IDLE" and "membership" in line["waiting"] and line["decisions"] == []
    ticked = job(world, "tick", desk, MONDAY2 + 3 * HOUR + 10 * MINUTE, store=store)
    assert ticked.returncode == 0, ticked.stderr
    assert lines(ticked)[-1]["to"] == MONDAY2.isoformat()
    assert ledger(desk, "books")["decision_time"].max() == LAUNCH
