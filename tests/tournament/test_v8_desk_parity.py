"""Task 34 (and fix round 1): the paper desk's two parities.

- **Path parity** (every tick): the batch replay of the published books reproduces every published
  row -- hourly marks and cash, daily returns, fills, funding, events, positions, the desk's exact
  sums, the exits ledger's adoption rule and the frozen-reference bridge. A tampered row is found
  and named, and a tick refuses to publish on top of it.
- **Decision parity** (at every Monday's decision, and the daily proof -- its own job, its own
  budget, R-REPLAY-BUDGET): replaying ``decide()`` over every past week reproduces the frozen and
  published books. A changed book is BROKEN and blocks publishing until a full proof passes; a
  proof out of time, or a difference a timeout explains (retried once), is UNVERIFIED: an alert,
  never a block.

Each tamper below re-seals the checkpoint and the commit chain over the edited ledger, so the
checkpoint's own digest check passes and the parity is what has to catch it.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest
from tests.fixtures.top40v8 import forward_hours as fh

from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.desk import engine, paper, parity, records, replay
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    DecisionParityError,
    DeskTransientError,
    PathParityError,
)
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime

ROOT = Path(__file__).resolve().parents[2]
ENGINE_SCRIPT = ROOT / "scripts" / "top40v8_paper_engine.py"
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)
DAY = pd.Timedelta(days=1)
LAUNCH = fh.LAUNCH
MONDAY2 = LAUNCH + pd.Timedelta(weeks=1)
FIRST = LAUNCH + 2 * HOUR + 5 * MINUTE


@pytest.fixture(scope="module")
def world(tmp_path_factory) -> fh.DeskWorld:
    return fh.desk_world(tmp_path_factory.mktemp("parity-world"))


def decide(world, desk: Path, now: pd.Timestamp, **kwargs) -> engine.DecideReport:
    kwargs.setdefault("cache", world.root / "replay-cache")
    store = kwargs.pop("store", None) or world.store
    return engine.decide(desk, store_root=store, now=now, worker=world.worker, **kwargs)


def tick(world, desk: Path, now: pd.Timestamp, **kwargs) -> engine.TickReport:
    store = kwargs.pop("store", None) or world.store
    return engine.tick(desk, store_root=store, now=now, **kwargs)


def advance(world, desk: Path, now: pd.Timestamp, **kwargs) -> engine.TickReport:
    decide(world, desk, now - MINUTE, store=kwargs.get("store"))
    return tick(world, desk, now, **kwargs)


@pytest.fixture(scope="module")
def ticked(world, tmp_path_factory) -> Path:
    """A sleeves desk through the second Monday's decision and a day after it: the pristine record
    each test copies before it tampers."""

    desk = world.deploy(
        tmp_path_factory.mktemp("ticked") / "desk", lanes=("m1", "m2"), construction="sleeves"
    )
    advance(world, desk, FIRST)
    advance(world, desk, MONDAY2 + pd.Timedelta(hours=26, minutes=5))
    return desk


def cli(*args: str, timeout: float = 600) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    return subprocess.run(
        [sys.executable, str(ENGINE_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def job(world, command: str, desk: Path, now: pd.Timestamp, *extra: str, **kwargs):
    store = kwargs.get("store") or world.store
    cache = kwargs.get("cache") or world.root / "replay-cache"
    return cli(
        "--now",
        now.isoformat(),
        command,
        "--desk",
        str(desk),
        "--store",
        str(store),
        "--sandbox",
        "plain",
        "--notices-log",
        str(world.root / "no-such-log.jsonl"),
        "--replay-cache",
        str(cache),
        *extra,
        timeout=kwargs.get("timeout", 600),
    )


def lines(result: subprocess.CompletedProcess) -> list[dict]:
    return [json.loads(line) for line in result.stdout.strip().splitlines()]


def status_of(desk: Path) -> dict:
    return json.loads((desk / records.STATUS).read_text())


# --------------------------------------------------------------------------------------------------
# path parity


def test_path_parity_reproduces_a_healthy_desk(world, ticked, tmp_path) -> None:
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    report = parity.path_parity(desk, world.store)
    checkpoint = paper.open_desk(desk).checkpoint()
    assert report.state == "OK" and report.verified_through == checkpoint.time
    result = job(world, "parity", desk, MONDAY2 + 30 * HOUR)
    assert result.returncode == 0, result.stderr
    assert lines(result)[-1]["state"] == "OK"


def _member(frame: pd.DataFrame, member: str = "m1") -> pd.Series:
    return frame["member"] == member


TAMPERS = {
    "hourly equity": (
        "hourly",
        "m1 hourly",
        lambda f: f.assign(
            equity=f["equity"].where(
                ~(_member(f) & (f["time"] == f["time"].max())), f["equity"] * (1 + 1e-9)
            )
        ),
    ),
    "hourly cash": (
        "hourly",
        "m2 hourly",
        lambda f: f.assign(
            cash=f["cash"].where(
                ~(_member(f, "m2") & (f["time"] == f["time"].min())), f["cash"] + 1.0
            )
        ),
    ),
    "a fill's price": (
        "fills",
        "m1 fills row",
        lambda f: f.assign(price=f["price"].where(f.index != f.index[3], f["price"] * 1.0001)),
    ),
    "a funding charge": (
        "funding",
        " funding row",
        lambda f: f.assign(amount=f["amount"].where(f.index != f.index[0], f["amount"] * 2)),
    ),
    "an event": (
        "events",
        " events row",
        lambda f: f.assign(kind=f["kind"].where(f.index != f.index[0], "no_fill")),
    ),
    "a position's stop": (
        "positions",
        " positions row",
        lambda f: f.assign(
            stop_price=f["stop_price"].where(f.index != f.index[1], f["stop_price"] * 0.99)
        ),
    ),
    "a daily return": (
        "daily",
        "m1 daily",
        lambda f: f.assign(
            **{
                "return": f["return"].where(
                    ~(_member(f) & (f["day"] == f["day"].min())), f["return"] + 1e-6
                )
            }
        ),
    ),
    "the desk's sum": (
        "hourly",
        "desk hourly",
        lambda f: f.assign(
            equity=f["equity"].where(
                ~(_member(f, DESK_MEMBER) & (f["time"] == f["time"].max())), f["equity"] + 1e-6
            )
        ),
    ),
    "the desk's daily return": (
        "daily",
        "desk daily",
        lambda f: f.assign(
            **{
                "return": f["return"].where(
                    ~(_member(f, DESK_MEMBER) & (f["day"] == f["day"].max())), f["return"] + 1e-9
                )
            }
        ),
    ),
    "the bridge": (
        "bridge_hourly",
        "bridge m",
        lambda f: f.assign(equity=f["equity"].where(f.index != f.index[-1], f["equity"] * 1.001)),
    ),
}


@pytest.mark.parametrize("what", sorted(TAMPERS))
def test_path_parity_detects_a_tampered_row(world, ticked, tmp_path, what: str) -> None:
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    name, expected, mutate = TAMPERS[what]
    fh.reseal(desk, name, mutate)
    report = parity.path_parity(desk, world.store)
    assert report.state == "BROKEN", report
    assert any(expected in mismatch for mismatch in report.mismatches), report.mismatches
    # a tick refuses to publish on top of it: nothing written
    before = (desk / records.CHECKPOINT).read_bytes()
    with pytest.raises(PathParityError):
        tick(world, desk, MONDAY2 + pd.Timedelta(hours=30))
    assert (desk / records.CHECKPOINT).read_bytes() == before
    status = status_of(desk)
    assert status["parity"]["path"]["state"] == "BROKEN" and status["exit_code"] == 3


def test_path_parity_detects_a_checkpoint_state_that_is_not_the_batch(world, ticked, tmp_path):
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    body = json.loads((desk / records.CHECKPOINT).read_text())
    state = body["states"]["m1"]
    state["cash"] = (float.fromhex(state["cash"]) + 1.0).hex()
    fh.reseal_checkpoint(desk, body)
    report = parity.path_parity(desk, world.store)
    assert report.state == "BROKEN"
    assert any("engine state" in mismatch for mismatch in report.mismatches)


def test_cli_path_parity_exits_3_on_a_tampered_row(world, ticked, tmp_path) -> None:
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    name, _, mutate = TAMPERS["a fill's price"]
    fh.reseal(desk, name, mutate)
    result = job(world, "parity", desk, MONDAY2 + 30 * HOUR)
    assert result.returncode == 3, result.stderr
    assert lines(result)[-1]["state"] == "BROKEN"
    ticked_ = job(world, "tick", desk, MONDAY2 + 30 * HOUR)
    assert ticked_.returncode == 3 and "PathParityError" in ticked_.stderr


def test_path_parity_checks_the_adoption_rule_of_the_exits_ledger(world, tmp_path) -> None:
    late = fh.ForwardNotice(
        notice_id="late-x",
        symbol="BTCUSDT",
        announced_at=LAUNCH + pd.Timedelta(hours=3),
        observed_at=LAUNCH + pd.Timedelta(hours=9),
        available_at=LAUNCH + pd.Timedelta(hours=9, minutes=1),
    )
    store = tmp_path / "forward"
    shutil.copytree(world.store, store)
    fh.add_notice(store, late)
    desk = world.deploy(tmp_path / "desk", store=store)
    for now in (FIRST, LAUNCH + 6 * HOUR, LAUNCH + 10 * HOUR):
        advance(world, desk, now, store=store)
    exits = records.load_ledger(desk, "exits")
    assert exits["late"].tolist() == [True]
    assert parity.path_parity(desk, store).state == "OK"
    for column, value in (
        ("late", False),
        ("exit_time", late.announced_at + 5 * MINUTE),
        ("adopted_through", LAUNCH + 5 * HOUR),
    ):
        copy = fh.copy_desk(desk, tmp_path / f"desk-{column}")
        fh.reseal(copy, "exits", lambda f, c=column, v=value: f.assign(**{c: v}))
        report = parity.path_parity(copy, store)
        assert report.state == "BROKEN"
        assert "exit late-x/BTCUSDT" in " ".join(report.mismatches)
    # a forward notice the desk never adopted
    copy = fh.copy_desk(desk, tmp_path / "desk-dropped")
    fh.reseal(copy, "exits", lambda f: f.iloc[0:0])
    report = parity.path_parity(copy, store)
    assert report.state == "BROKEN" and "not adopted" in " ".join(report.mismatches)


def test_path_parity_re_sorts_the_events_before_it_compares(world, ticked, tmp_path) -> None:
    """The carries: concatenate the desk's events, then a stable re-sort by (time, symbol, kind)
    before any comparison. The same events stored in another order are the same record."""

    desk = fh.copy_desk(ticked, tmp_path / "desk")

    def reorder(frame: pd.DataFrame) -> pd.DataFrame:
        parts = []
        for member, rows in frame.groupby("member", sort=True):
            keys = ["time", "symbol", "kind"]
            stored = rows.sort_values(keys, ascending=False, kind="mergesort")  # ties keep order
            stored = stored.assign(seq=range(len(stored)))
            assert len(stored.drop_duplicates(keys)) > 1, member  # a real reordering
            parts.append(stored)
        return pd.concat(parts, ignore_index=True)

    fh.reseal(desk, "events", reorder)
    assert records.load_ledger(desk, "events")["time"].is_monotonic_increasing is False
    assert parity.path_parity(desk, world.store).state == "OK"


def test_desk_parity_reads_the_status_file(world, ticked, tmp_path) -> None:
    empty = tmp_path / "nothing"
    empty.mkdir()
    assert parity.desk_parity(empty)["path"]["state"] == "UNVERIFIED"
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    assert parity.desk_parity(desk)["path"]["state"] == "OK"
    (desk / records.STATUS).write_text("{not json")
    assert parity.desk_parity(desk)["path"]["state"] == "BROKEN"


# --------------------------------------------------------------------------------------------------
# decision parity


def test_decision_parity_reproduces_every_past_week(world, ticked, tmp_path) -> None:
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    report = parity.decision_parity(desk, world.store, world.worker, now=MONDAY2 + 30 * HOUR)
    assert report.state == "OK" and report.verified_through == MONDAY2
    assert set(report.streams) == {"m1", "m2"}
    weeks = len(list(pd.date_range(paper.pass_start(fh.SECRET_START), MONDAY2, freq="W-MON")))
    assert f"{weeks} weeks" in report.detail
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["state"] == "OK" and recorded["date"] == str((MONDAY2 + 30 * HOUR).date())
    status = status_of(desk)
    assert status["parity"]["decision"]["state"] == "OK" and status["proof"]["exit_code"] == 0
    assert status["timings"]["proof"]["seconds"] > 0
    # the brief's call: dated by the wall clock
    assert parity.decision_parity(desk, world.store, world.worker).state == "OK"
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["date"] == str(pd.Timestamp.now(tz="UTC").date())


def _change_a_book(desk: Path, member: str, monday: pd.Timestamp) -> None:
    def mutate(frame: pd.DataFrame) -> pd.DataFrame:
        rows = (frame["member"] == member) & (frame["decision_time"] == monday)
        first = frame.index[rows][0]
        return frame.assign(stop=frame["stop"].where(frame.index != first, frame["stop"] + 0.001))

    fh.reseal(desk, "books", mutate)


def test_decision_parity_detects_a_changed_book_and_blocks_publishing(
    world, ticked, tmp_path
) -> None:
    desk = fh.copy_desk(ticked, tmp_path / "desk")
    original = records.load_ledger(desk, "books")
    _change_a_book(desk, "m2", LAUNCH)
    report = parity.decision_parity(desk, world.store, world.worker, now=MONDAY2 + 30 * HOUR)
    assert report.state == "BROKEN"
    assert "m2" in report.detail and str(LAUNCH) in report.detail
    assert json.loads((desk / records.DECISION).read_text())["state"] == "BROKEN"
    # publishing is blocked until a full proof passes: the tick and the decision job
    with pytest.raises(DecisionParityError, match="blocked"):
        tick(world, desk, MONDAY2 + 31 * HOUR)
    with pytest.raises(DecisionParityError, match="blocked"):
        decide(world, desk, MONDAY2 + 31 * HOUR)
    fh.reseal(desk, "books", lambda frame: original)
    proof = parity.decision_parity(desk, world.store, world.worker, now=MONDAY2 + 32 * HOUR)
    assert proof.state == "OK"
    assert tick(world, desk, MONDAY2 + 33 * HOUR).hours > 0


def test_a_monday_decision_replays_and_checks_every_earlier_week(world, tmp_path) -> None:
    desk = world.deploy(tmp_path / "desk")
    advance(world, desk, FIRST)
    tick(world, desk, MONDAY2 - HOUR)
    _change_a_book(desk, "m1", LAUNCH)
    before = records.load_ledger(desk, "books")
    with pytest.raises(DecisionParityError, match=re.escape(str(LAUNCH))):
        decide(world, desk, MONDAY2 + 2 * HOUR + 5 * MINUTE)
    pd.testing.assert_frame_equal(records.load_ledger(desk, "books"), before)  # nothing published
    assert json.loads((desk / records.DECISION).read_text())["state"] == "BROKEN"
    assert status_of(desk)["decide"]["state"] == "REFUSED"


def test_cli_the_daily_proof_exits_3_on_a_changed_book_and_blocks(world, ticked, tmp_path) -> None:
    """The proof job (``parity --decision``) on demand: OK exits 0; a changed book is BROKEN,
    exits 3, and blocks the tick and the decision job (3) until a proof passes."""

    desk = fh.copy_desk(ticked, tmp_path / "desk")
    healthy = job(world, "parity", desk, MONDAY2 + 30 * HOUR, "--decision")
    assert healthy.returncode == 0, healthy.stderr
    assert [line["state"] for line in lines(healthy)] == ["OK", "OK"]
    assert status_of(desk)["proof"]["state"] == "OK"
    original = records.load_ledger(desk, "books")
    original_rows = original[original["decision_time"] == MONDAY2]
    publications = desk / "book-publications"
    publication = publications / (paper._publication_key(original_rows) + ".json")
    receipt = json.loads(publication.read_text())
    _change_a_book(desk, "m1", MONDAY2)
    # This organizer-corruption fixture already reseals the book checkpoint. Also forge its
    # publication binding so the independent replay, beyond the publication guard, is tested.
    altered = records.load_ledger(desk, "books")
    altered_rows = altered[altered["decision_time"] == MONDAY2]
    key = paper._publication_key(altered_rows)
    receipt["book_rows_sha256"] = key
    forged = publications / (key + ".json")
    forged.write_text(json.dumps(receipt))
    forged.chmod(0o400)
    result = job(world, "parity", desk, MONDAY2 + 31 * HOUR, "--decision")
    assert result.returncode == 3, result.stderr
    assert lines(result)[-1]["state"] == "BROKEN"
    assert status_of(desk)["proof"]["exit_code"] == 3
    for command in ("tick", "decide"):
        blocked = job(world, command, desk, MONDAY2 + 32 * HOUR)
        assert blocked.returncode == 3 and "DecisionParityError" in blocked.stderr
    fh.reseal(desk, "books", lambda frame: original)
    cleared = job(world, "parity", desk, MONDAY2 + 33 * HOUR, "--decision")
    assert cleared.returncode == 0, cleared.stderr
    assert job(world, "tick", desk, MONDAY2 + 34 * HOUR).returncode == 0


def _slow_desk(
    world, root: Path, params: dict | None, name: str = "slow", stream: BookStream | None = None
) -> Path:
    source = fh.submission(root / f"{name}-src", "desk_momentum.py", params)
    engine.deploy(
        root / name,
        name=name,
        construction="single",
        members={"m1": source},
        streams={"m1": world.streams["m1"] if stream is None else stream},  # desk_momentum's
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


def test_cli_a_proof_out_of_time_is_unverified_and_publishing_goes_on(world, tmp_path) -> None:
    """R-REPLAY-BUDGET: the proof's own deadline ends it; the verdict is UNVERIFIED with an alert
    (exit 4), never a block: the next tick publishes."""

    desk = _slow_desk(world, tmp_path, {"sleep": 0.4})
    assert job(world, "decide", desk, FIRST).returncode == 0
    assert job(world, "tick", desk, FIRST + 4 * HOUR).returncode == 0
    started = time.monotonic()
    proof = job(
        world,
        "parity",
        desk,
        FIRST + 5 * HOUR,
        "--decision",
        "--deadline-seconds",
        "4",
        cache=tmp_path / "cold-cache",  # a replay, not a cache read
        timeout=120,
    )
    assert time.monotonic() - started < 60
    assert proof.returncode == 4, proof.stdout + proof.stderr
    assert "HUNG-ENGINE" in proof.stderr
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["state"] == "UNVERIFIED"
    status = status_of(desk)
    assert status["parity"]["decision"]["state"] == "UNVERIFIED"
    assert status["proof"]["exit_code"] == 4
    assert status["proof"]["error"]["type"] == "OutOfTimeError"
    assert status["timings"]["proof"]["seconds"] >= 4
    published = job(world, "tick", desk, FIRST + 6 * HOUR)
    assert published.returncode == 0, published.stderr
    assert lines(published)[-1]["hours"] == 2


def test_a_timeout_flip_is_retried_then_unverified_never_broken(world, tmp_path) -> None:
    """R-TIMEOUT-SKIP: a replay that times out on a published-valid week (the frozen pass decided
    it) is retried ``flip_retries`` times, never from the cache, then UNVERIFIED (cause
    ``timeout-flip``): the decision is not published (exit 2), nothing is blocked, and the proof
    exits 2 until ``unverified_alert_days`` consecutive UNVERIFIED days, then alerts (4). With
    BROKEN in force a flip leaves it BROKEN (3). It never becomes BROKEN and is never waived."""

    hung_at = paper.pass_start(fh.SECRET_START) + pd.Timedelta(weeks=3)
    desk = _slow_desk(world, tmp_path, {"hang": hung_at.isoformat()}, name="flip")
    limits = StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0)
    with pytest.raises(DeskTransientError, match="not published"):
        decide(world, desk, FIRST, runtime=limits)
    assert records.load_ledger(desk, "books").empty
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["state"] == "UNVERIFIED" and recorded["cause"] == "timeout-flip"
    assert status_of(desk)["decide"]["state"] == "TRANSIENT"
    short = ("--cpu-seconds", "2", "--wall-seconds", "10")
    flipped = job(world, "decide", desk, FIRST + MINUTE, *short)
    assert flipped.returncode == 2, flipped.stderr
    assert "timeout explains" in flipped.stderr
    # never blocked: the tick goes on (waiting for the book)
    waits = job(world, "tick", desk, FIRST + 2 * MINUTE)
    assert waits.returncode == 0, waits.stderr
    assert lines(waits)[-1]["state"] == "WAITING"
    # the proof: transient (2) on the first days of the streak, an alert (4) from the third
    days = POLICY.paper.unverified_alert_days
    for day in range(days):
        proof = job(world, "parity", desk, FIRST + day * DAY + 3 * MINUTE, "--decision", *short)
        expected = 4 if day == days - 1 else 2
        assert proof.returncode == expected, (day, proof.stdout + proof.stderr)
        assert lines(proof)[-1]["state"] == "UNVERIFIED"
        status = status_of(desk)["proof"]
        assert status["unverified_days"] == day + 1 and status["alert"] is (expected == 4)
        assert status["cause"] == "timeout-flip"
    # N1: with BROKEN in force, a proof that only flips leaves it BROKEN (3)
    broken = parity.ParityReport(parity.DECISION, parity.BROKEN, None, "a changed book")
    parity.record_decision(paper.open_desk(desk), broken, FIRST + days * DAY)
    kept = job(world, "parity", desk, FIRST + days * DAY + MINUTE, "--decision", *short)
    assert kept.returncode == 3, kept.stdout + kept.stderr
    assert lines(kept)[-1]["state"] == "BROKEN"
    assert json.loads((desk / records.DECISION).read_text())["state"] == "BROKEN"


def test_a_cached_timeout_is_retried_live(world, tmp_path) -> None:
    """Minor 6: a difference a timeout explains is retried once, never from the cache: a cache
    entry holding a timed-out week (sealed with its own sha) is replayed live and decides."""

    cache = tmp_path / "cache"
    first = world.deploy(tmp_path / "first")
    decide(world, first, FIRST, cache=cache)
    meta = json.loads((first / records.REPLAY_DIR / "m1.json").read_text())
    entry = json.loads((cache / f"{meta['key']}.json").read_text())
    stream = BookStream.from_frame(pd.read_parquet(cache / f"{meta['key']}.parquet"))
    weeks = list(stream.weeks)
    weeks[3] = dataclasses.replace(
        weeks[3], status="timeout", book=None, detail="cached", lost=True, lost_cause="timeout"
    )
    fields = {k: v for k, v in entry.items() if k not in ("sha256", "weeks")}
    replay.write_cache(cache, meta["key"], fields, BookStream(tuple(weeks)))
    second = world.deploy(tmp_path / "second")
    report = decide(world, second, FIRST, cache=cache)
    assert report.decisions == (("m1", LAUNCH, "valid"),)
    assert report.replays["m1"]["cached"] is False  # the retry ran live
    pd.testing.assert_frame_equal(
        records.load_ledger(second, "books").drop(columns="available_time"),
        records.load_ledger(first, "books").drop(columns="available_time"),
    )


# --------------------------------------------------------------------------------------------------
# fix rounds 2 and 4: BROKEN is sticky (N1), the proof bypasses the cache, timeouts are skipped


def test_an_unverified_proof_never_replaces_broken(world, ticked, tmp_path) -> None:
    """R-BROKEN-STICKY in ``record_decision``, the one writer of ``decision.json``: UNVERIFIED (a
    flip, a proof cut short) never replaces BROKEN; OK does; BROKEN replaces BROKEN."""

    desk = paper.open_desk(fh.copy_desk(ticked, tmp_path / "desk"))
    at = MONDAY2 + 30 * HOUR
    broken = parity.ParityReport(parity.DECISION, parity.BROKEN, MONDAY2, "m1 changed")
    unverified = parity.ParityReport(parity.DECISION, parity.UNVERIFIED, None, "a timeout flip")
    assert parity.record_decision(desk, broken, at) == broken
    kept = parity.record_decision(desk, unverified, at + HOUR)
    assert kept.state == parity.BROKEN and "still BROKEN (m1 changed)" in kept.detail
    on_disk = parity.read_decision(desk)
    assert on_disk["state"] == "BROKEN" and on_disk["checked_at"] == at.isoformat()
    again = parity.ParityReport(parity.DECISION, parity.BROKEN, MONDAY2, "m2 changed too")
    assert parity.record_decision(desk, again, at + 2 * HOUR) == again
    passed = parity.ParityReport(parity.DECISION, parity.OK, MONDAY2, "every week")
    assert parity.record_decision(desk, passed, at + 3 * HOUR) == passed
    assert parity.record_decision(desk, unverified, at + 4 * HOUR) == unverified  # not BROKEN


def test_cli_a_proof_out_of_time_never_clears_broken(world, tmp_path) -> None:
    """N1 (probe A): a published book decide() no longer reproduces -> the full proof is BROKEN
    (3) and blocks the tick; a proof out of its budget on a cold replay exits 3 (BROKEN still in
    force) and the next tick still refuses -- nothing is published on the failed book."""

    # every decide() sleeps 0.4 s, so a cold replay of the ~27 weeks takes over 10 s: the 1 s
    # budget below is always exhausted, whatever the host's load (polish: deterministic)
    desk = _slow_desk(world, tmp_path, {"sleep": 0.4})
    assert job(world, "decide", desk, FIRST).returncode == 0
    assert job(world, "tick", desk, FIRST + MINUTE).returncode == 0
    _change_a_book(desk, "m1", LAUNCH)  # before it trades
    full = job(world, "parity", desk, FIRST + HOUR, "--decision")
    assert full.returncode == 3, full.stdout + full.stderr
    blocked = job(world, "tick", desk, FIRST + 2 * HOUR)
    assert blocked.returncode == 3 and "DecisionParityError" in blocked.stderr
    broken_at = json.loads((desk / records.DECISION).read_text())["checked_at"]
    cut = job(
        world,
        "parity",
        desk,
        FIRST + 3 * HOUR,
        "--decision",
        "--deadline-seconds",
        "1",
        cache=tmp_path / "cold-cache",  # a replay, never a cache read
    )
    assert cut.returncode == 3, cut.stdout + cut.stderr
    assert "HUNG-ENGINE" in cut.stderr
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["state"] == "BROKEN" and recorded["checked_at"] == broken_at
    status = status_of(desk)
    assert status["parity"]["decision"]["state"] == "BROKEN"
    assert status["proof"]["state"] == "UNVERIFIED" and status["proof"]["in_force"] == "BROKEN"
    assert status["proof"]["exit_code"] == 3
    after = job(world, "tick", desk, FIRST + 4 * HOUR)
    assert after.returncode == 3 and "DecisionParityError" in after.stderr
    assert records.load_ledger(desk, "fills").empty
    shown = cli("status", "--desk", str(desk))
    assert shown.returncode == 3


SLOW_STATUS = """
import runpy, sys, time
from crypto_trade.tournament.v8.desk import parity

real, calls = parity.record_proof, [0]


def slow(*args, **kwargs):
    calls[0] += 1
    if calls[0] == 1:  # the proof's own status write: the alarm fires here, after its verdict
        time.sleep(120)
    return real(*args, **kwargs)


parity.record_proof = slow
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_cli_a_guard_firing_after_the_proofs_verdict_keeps_it(world, tmp_path) -> None:
    """N1: the proof wrote its OK verdict and the alarm fires before the job ends: the guard keeps
    that verdict (exit 0), never an UNVERIFIED in its place."""

    desk = world.deploy(tmp_path / "desk")
    assert job(world, "decide", desk, FIRST).returncode == 0
    wrapper = tmp_path / "slow_status.py"
    wrapper.write_text(SLOW_STATUS)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "OMP_NUM_THREADS": "1"}
    args = [
        "--now", (FIRST + HOUR).isoformat(), "parity", "--desk", str(desk),
        "--store", str(world.store), "--sandbox", "plain",
        "--notices-log", str(world.root / "no-such-log.jsonl"),
        "--decision", "--deadline-seconds", "30",
    ]  # fmt: skip
    done = subprocess.run(
        [sys.executable, str(wrapper), str(ENGINE_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    assert "HUNG-ENGINE" in done.stderr, done.stderr
    assert done.returncode == 0, done.stderr
    recorded = json.loads((desk / records.DECISION).read_text())
    assert recorded["state"] == "OK" and recorded["checked_at"] == (FIRST + HOUR).isoformat()
    status = status_of(desk)
    assert status["proof"]["state"] == "OK" and status["proof"]["exit_code"] == 0


def test_cli_the_proof_re_calls_decide_never_the_cache(world, tmp_path) -> None:
    """Minor 4: the Monday decision may read the shared cache; the daily proof never does."""

    first = world.deploy(tmp_path / "first")
    second = world.deploy(tmp_path / "second")
    assert job(world, "decide", first, FIRST).returncode == 0
    decided = job(world, "decide", second, FIRST)
    assert decided.returncode == 0 and lines(decided)[-1]["replays"]["m1"]["cached"] is True
    proof = job(world, "parity", second, FIRST + HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    assert status_of(second)["timings"]["proof"]["replays"]["m1"]["cached"] is False


def test_cli_a_genuine_break_stays_broken_with_no_route_to_publish(world, tmp_path) -> None:
    """Probe G (R-TIMEOUT-SKIP): a published-valid book decide() no longer reproduces -- valid
    against valid, no timeout anywhere -- is BROKEN, and nothing journaled clears it: the round-2
    ``timeout_flip_waived`` decision is not read any more. Ticks and decisions stay refused (3)
    until a passing proof."""

    desk = world.deploy(tmp_path / "desk")
    assert job(world, "decide", desk, FIRST).returncode == 0
    assert job(world, "tick", desk, FIRST + MINUTE).returncode == 0
    _change_a_book(desk, "m1", LAUNCH)
    full = job(world, "parity", desk, FIRST + HOUR, "--decision")
    assert full.returncode == 3, full.stdout + full.stderr
    opened = paper.open_desk(desk)
    old_waiver = {
        "quote": "waive it",
        "decision": {
            "timeout_flip_waived": {"desk": opened.spec.name, "lane": "m1", "monday": str(LAUNCH)}
        },
    }
    fh.write_journal(opened.journal, [("user_decision", old_waiver)])
    again = job(world, "parity", desk, FIRST + 2 * HOUR, "--decision")
    assert again.returncode == 3, again.stdout + again.stderr
    assert lines(again)[-1]["state"] == "BROKEN"
    for command in ("tick", "decide"):
        refused = job(world, command, desk, FIRST + 3 * HOUR)
        assert refused.returncode == 3 and "DecisionParityError" in refused.stderr
    assert records.load_ledger(desk, "fills").empty


def test_cli_an_official_timeout_in_a_stateful_strategy_replays_consistently(world, tmp_path):
    """Probe H (R-TIMEOUT-SKIP): the official pass of desk_momentum (stateful) times out at one
    Monday; its restarted worker rebuilt its state by replaying the earlier Mondays. The desk's
    replay skips that published timeout without calling decide(), so every later frozen week
    reproduces: the desk decides (0) and the proof passes (0)."""

    from crypto_trade.tournament.v8.broker import run_strategy
    from crypto_trade.tournament.v8.integrity import policy_limits
    from crypto_trade.tournament.v8.store import CausalStore
    from crypto_trade.tournament.v8.windows import mondays

    start = paper.pass_start(fh.SECRET_START)
    stuck = start + pd.Timedelta(weeks=3)
    hang = fh.submission(tmp_path / "hang", "desk_momentum.py", {"hang": stuck.isoformat()})
    stream = run_strategy(
        hang,
        CausalStore.open(world.store, verify="appendlog"),
        list(mondays(start, LAUNCH)),
        limits=policy_limits(),
        runtime=StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0),
        worker=world.worker,
    )
    assert stream.weeks[3].status == "timeout"
    assert stream.sha256() != world.streams["m1"].sha256()  # the timed-out week is cash
    desk = _slow_desk(world, tmp_path, None, name="official", stream=stream)
    decided = job(world, "decide", desk, FIRST)
    assert decided.returncode == 0, decided.stderr
    assert lines(decided)[-1]["decisions"] == [["m1", LAUNCH.isoformat(), "valid"]]
    proof = job(world, "parity", desk, FIRST + HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    # the launch book is the official continuation's: the broker run through the launch
    through = run_strategy(
        hang,
        CausalStore.open(world.store, verify="appendlog"),
        list(mondays(start, LAUNCH + pd.Timedelta(weeks=1))),
        limits=policy_limits(),
        runtime=StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0),
        worker=world.worker,
    )
    published = paper.member_weeks(records.load_ledger(desk, "books"), "m1")
    assert BookStream(published).sha256() == BookStream((through.weeks[-1],)).sha256()


LOW_CAP_MB = 1024  # a worker of desk_momentum starts in well under this (about 350 MB reserved)
ALLOCATE_MB = 1536  # reserved at the launch Monday: beyond LOW_CAP_MB, far below the policy's cap


def test_cli_a_nondeterministic_worker_death_is_final_and_never_breaks_later_weeks(
    world, tmp_path
) -> None:
    """R-WORKER-LOST: the live pass of the launch Monday dies as out of memory -- its decide()
    reserves more address space than the first job's memory cap (``--memory-mb``, below the
    policy's), deterministically, while at the policy's cap the same call returns, so a later
    replay would return normally (polish: no wall-clock window). The week is published cash,
    marked ``worker_lost`` (memory) in the books and the replay record; every later replay skips
    it without calling ``decide()`` (it would now return and move the strategy's state), so the
    next Monday decides and the proof passes -- never BROKEN."""

    low = ("--memory-mb", str(LOW_CAP_MB))
    assert LOW_CAP_MB < ALLOCATE_MB < POLICY.runtime.max_memory_mb - 2048
    params = {"allocate_at": LAUNCH.isoformat(), "allocate_mb": ALLOCATE_MB}
    desk = _slow_desk(world, tmp_path, params, name="dies")
    first = job(world, "decide", desk, FIRST, *low, cache=tmp_path / "cache")
    assert first.returncode == 4, first.stderr  # BOOK-INVALID: a cash week
    books = records.load_ledger(desk, "books")
    assert books[["status", "detail", "worker_lost", "lost_cause"]].values.tolist() == [
        ["error", "memory", True, "memory"]
    ]
    record = json.loads((desk / records.REPLAY_DIR / "m1.json").read_text())
    assert record["lost"] == {LAUNCH.isoformat(): "memory"}
    incident = json.loads(records.load_ledger(desk, "incidents")["detail"].iloc[0])
    assert incident["worker_lost"] == "memory"
    # a second desk of the same member decides the launch from the shared cache: the cache keeps
    # which weeks lost their worker, so it is marked too
    twin = _slow_desk(world, tmp_path / "twin", params, name="dies")
    shared = job(world, "decide", twin, FIRST + MINUTE, *low, cache=tmp_path / "cache")
    assert shared.returncode == 4 and lines(shared)[-1]["replays"]["m1"]["cached"] is True
    twin_books = records.load_ledger(twin, "books")
    assert twin_books[["worker_lost", "lost_cause"]].values.tolist() == [[True, "memory"]]
    # from now on every job runs at the policy's cap: decide() would return for the launch
    assert job(world, "tick", desk, MONDAY2 - HOUR).returncode == 0
    second = job(world, "decide", desk, MONDAY2 + 2 * HOUR + 5 * MINUTE, cache=tmp_path / "cache")
    assert second.returncode == 0, second.stderr
    assert lines(second)[-1]["decisions"] == [["m1", MONDAY2.isoformat(), "valid"]]
    record = json.loads((desk / records.REPLAY_DIR / "m1.json").read_text())
    assert record["skipped"] == [LAUNCH.isoformat()] and record["lost"] == {}
    proof = job(world, "parity", desk, MONDAY2 + 3 * HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    assert lines(proof)[-1]["state"] == "OK"


@pytest.mark.parametrize(
    ("mode", "cause"),
    [("exit9", "catch-up"), ("exit3", "catch-up"), ("garbage", "catch-up"), ("build", "start")],
)
def test_cli_a_recorded_lost_week_of_the_official_pass_is_skipped_by_the_desk(
    world, tmp_path, mode, cause
) -> None:
    """R-LOST-EXPLICIT (the re-review's L1), on the real path: the official pass of a stateful
    strategy loses its worker at one Monday (a CPU timeout), and the restarted worker's catch-up
    then dies, runs out of memory or breaks the protocol -- or its build raises -- so the next
    Monday is lost too. The stream records both, with their causes; the desk deployed on it skips
    them, decides the launch (0) and proves it (0), never BROKEN."""

    from crypto_trade.tournament.v8.broker import run_strategy
    from crypto_trade.tournament.v8.integrity import policy_limits
    from crypto_trade.tournament.v8.store import CausalStore
    from crypto_trade.tournament.v8.windows import mondays

    start = paper.pass_start(fh.SECRET_START)
    hang_at, marker_at, failed = (start + pd.Timedelta(weeks=k) for k in (4, 2, 5))
    marker = tmp_path / "official-src" / "marker"
    params = {
        "hang": hang_at.isoformat(),
        "marker": str(marker),
        "marker_mode": mode,
        "marker_at": marker_at.isoformat(),
    }
    source = fh.submission(tmp_path / "official-src", "desk_momentum.py", params)
    arm_at = hang_at if mode == "build" else marker_at

    def on_week(week) -> None:
        if week.decision_time == arm_at:
            marker.write_text("armed")
        if week.decision_time == failed:
            marker.unlink(missing_ok=True)

    stream = run_strategy(
        source,
        CausalStore.open(world.store, verify="appendlog"),
        list(mondays(start, LAUNCH)),
        limits=policy_limits(),
        runtime=StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=10.0),
        worker=world.worker,
        on_week=on_week,
    )
    recorded = [(w.decision_time, w.lost_cause) for w in stream.weeks if w.lost]
    assert recorded == [(hang_at, "timeout"), (failed, cause)]
    desk = _slow_desk(world, tmp_path, params, name="official", stream=stream)
    decided = job(world, "decide", desk, FIRST)
    assert decided.returncode == 0, decided.stderr
    assert lines(decided)[-1]["decisions"] == [["m1", LAUNCH.isoformat(), "valid"]]
    record = json.loads((desk / records.REPLAY_DIR / "m1.json").read_text())
    assert record["skipped"] == [hang_at.isoformat(), failed.isoformat()]
    proof = job(world, "parity", desk, FIRST + HOUR, "--decision")
    assert proof.returncode == 0, proof.stdout + proof.stderr
    assert lines(proof)[-1]["state"] == "OK"
