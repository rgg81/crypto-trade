"""Task 36: the healthcheck, the digest and the tearsheets on real desks.

A real field, built once per module: the fixture generation, a forward store appended daily
(``tests/fixtures/top40v8/forward_hours.py``), two desks deployed through Task 34's own ``deploy``
-- ``desk-1`` (one member) and ``ensemble-sleeves`` (two sleeves at half the capital each) -- and
decided and ticked through Task 34's ``engine.decide``/``engine.tick`` for twelve paper days, with
the catch-up bridge before the launch. The scripts run as subprocesses against it.

Every number the digest prints is checked against an oracle that does not go through
``paper_monitor``: the desks' ledgers read with ``records.load_ledger``, the members' own bridge
returns compounded by hand, and BTC's 00:00 opens read from the store's raw arrays. Integrity
classes are checked on copies of the real desks, each damaged one way.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import forward_hours as fh
from tests.tournament.test_v8_watchdog import (  # noqa: F401 -- the crontab guard applies here
    FAKE_CRONTAB,
    FAKE_PGREP,
    RUNNER,
    _write_executable,
    crontab_untouched,
    held_elsewhere,
    run_script,
    stage_pinned_cli,
)

from crypto_trade.tournament.v8 import catchup, journal, metrics, monitor_review, paper_monitor
from crypto_trade.tournament.v8.desk import delist_watch, engine, records
from crypto_trade.tournament.v8.desk import notices_log as log_file
from crypto_trade.tournament.v8.desk.manifest import DESK_MEMBER
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.store import CausalStore

REPO = Path(__file__).resolve().parents[2]
HEALTHCHECK = REPO / "scripts" / "top40v8_paper_healthcheck.py"
DIGEST = REPO / "scripts" / "top40v8_paper_digest.py"
TEARSHEETS = REPO / "scripts" / "top40v8_desk_tearsheets.py"
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)
DESKS = ("desk-1", "ensemble-sleeves")
# The last tick: the launch plus twelve days (each tick processes through now - 2 h).
LAST = fh.LAUNCH + pd.Timedelta(days=12) + 2 * HOUR + 5 * MINUTE
# The report's time: half an hour after the last tick, inside the hour.
NOW = LAST + pd.Timedelta(minutes=25)


# --------------------------------------------------------------------------------------------------
# the field


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> fh.DeskWorld:
    base = tmp_path_factory.mktemp("paper-world")
    return fh.desk_world(base / "world", members={"m1": "desk_momentum.py", "m2": "stateless.py"})


def new_root(world: fh.DeskWorld, root: Path, desks: tuple[str, ...]) -> Path:
    """A checkout-shaped root on the world's store: the store linked, the journal's launch
    record, a healthy detector at NOW, both heartbeats and both jobs' states fresh at NOW."""

    forward = root / paper_monitor.FORWARD
    forward.parent.mkdir(parents=True)
    forward.symlink_to(world.store)
    path = root / paper_monitor.JOURNAL
    journal.initialize(path)
    journal.append(path, "launch", {"desks": list(desks)})
    healthy_detector(root, NOW)
    (root / "logs").mkdir(exist_ok=True)
    beats = {
        paper_monitor.WATCHDOG_STATE: {"state": "TICKED"},
        paper_monitor.MONITOR_STATE: {"state": "RAN", "exit": 0},
        **{paper_monitor.job_state(job): {"state": "DONE"} for job in paper_monitor.JOBS},
    }
    for heartbeat, body in beats.items():
        (root / heartbeat).write_text(json.dumps(body))
        os.utime(root / heartbeat, (NOW.timestamp(), NOW.timestamp()))
    return root


def advance(
    world: fh.DeskWorld, desk: Path, cache: Path, start: pd.Timestamp, last: pd.Timestamp
) -> None:
    """Decide (a minute before) and tick every three days from ``start`` through ``last``."""

    now = start
    while now <= last:
        engine.decide(
            desk, store_root=world.store, now=now - MINUTE, worker=world.worker, cache=cache
        )
        report = engine.tick(desk, store_root=world.store, now=now)
        assert report.exit_code == 0, report
        now += pd.Timedelta(days=3)


@pytest.fixture(scope="module")
def field(world: fh.DeskWorld, tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("paper-field")
    root = base / "root"
    root.mkdir()
    deployed = [
        world.deploy(root / "paper-top40v8" / "desk-1", lanes=("m1",), name="desk-1"),
        world.deploy(
            root / "paper-top40v8" / "ensemble-sleeves",
            lanes=("m1", "m2"),
            construction="sleeves",
            name="ensemble-sleeves",
        ),
    ]
    for desk in deployed:
        advance(world, desk, base / "replay-cache", fh.LAUNCH + 2 * HOUR + 5 * MINUTE, LAST)
    new_root(world, root, DESKS)
    return root


def healthy_detector(root: Path, now: pd.Timestamp) -> None:
    done = now - MINUTE
    health = delist_watch.detector_health(
        {"started_at": (done - MINUTE).isoformat(), "cms_outage_since": None},
        {"completed_at": done.isoformat()},
        done,
    )
    log = root / paper_monitor.NOTICES_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_status(log, {**health.status(), "entries": 1, "head": "0" * 64})


def copy_field(field: Path, target: Path) -> Path:
    """A writable copy of the field (desks copied, the store linked), for one test to damage."""

    root = target / "root"
    for item in field.iterdir():
        if item.name == "paper-top40v8":
            for desk in item.iterdir():
                if (desk / "desk.json").is_file():
                    fh.copy_desk(desk, root / "paper-top40v8" / desk.name)
        elif item.name == "data":
            forward = root / paper_monitor.FORWARD
            forward.parent.mkdir(parents=True)
            forward.symlink_to((field / paper_monitor.FORWARD).resolve())
            shutil.copytree(
                field / "data" / "top40v8" / "live" / "notices", forward.parent / "notices"
            )
        else:
            shutil.copytree(item, root / item.name)
    for heartbeat in (paper_monitor.WATCHDOG_STATE, paper_monitor.MONITOR_STATE):
        os.utime(root / heartbeat, (NOW.timestamp(), NOW.timestamp()))
    return root


def script(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, str(path), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
        check=False,
    )


def healthcheck(root: Path, *args: str, now: pd.Timestamp = NOW) -> dict:
    done = script(
        HEALTHCHECK, "--root", str(root), "--now", now.isoformat(), "report", "--json", *args
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def edit_status(root: Path, desk: str, **fields: object) -> None:
    path = root / "paper-top40v8" / desk / "status.json"
    status = json.loads(path.read_text())
    status.update(fields)
    path.write_text(json.dumps(status))


# --------------------------------------------------------------------------------------------------
# the oracles: the ledgers and the store, read without paper_monitor


def ledger_returns(root: Path, desk: str, member: str = DESK_MEMBER) -> pd.Series:
    daily = records.load_ledger(root / "paper-top40v8" / desk, "daily")
    rows = daily[daily["member"] == member].sort_values("day")
    return pd.Series(rows["return"].to_numpy(), index=pd.DatetimeIndex(rows["day"]))


def bridge_oracle(root: Path, desk: str) -> pd.Series:
    """The desk's bridge returns from its members' own bridge daily returns, compounded by hand from
    each member's share of the capital."""

    record = json.loads((root / "paper-top40v8" / desk / "desk.json").read_text())
    members, weights = record["members"], record["weights"]
    shares = [100_000.0 * w for w in weights[:-1]]
    shares.append(100_000.0 - math.fsum(shares))
    daily = records.load_ledger(root / "paper-top40v8" / desk, "bridge_daily")
    returns = {
        m: daily[daily["member"] == m].sort_values("day").set_index("day")["return"]
        for m in members
    }
    days = returns[members[0]].index
    equity = dict(zip(members, shares, strict=True))
    out = []
    for day in days:
        before = math.fsum(equity.values())
        for m in members:
            equity[m] *= 1.0 + float(returns[m].loc[day])
        out.append(math.fsum(equity.values()) / before - 1.0)
    return pd.Series(out, index=pd.DatetimeIndex(days))


def btc_oracle(store_root: Path, days: pd.DatetimeIndex) -> pd.Series:
    store = CausalStore.open(store_root, kind="forward", verify=False)
    column = list(store.symbols).index("BTCUSDT")
    opens = np.asarray(store.raw_array("bars/open")[:, column], dtype=float)
    price = {store.hours[k]: opens[k] for k in range(len(store.hours))}
    return pd.Series([price[d + pd.Timedelta(days=1)] / price[d] - 1.0 for d in days], index=days)


# ==================================================================================================
# the healthcheck


def test_the_field_helper_reads_the_real_field(field: Path) -> None:
    done = script(HEALTHCHECK, "--root", str(field), "field")

    assert done.returncode == 0, done.stdout + done.stderr
    facts = [line.split("\t", 1) for line in done.stdout.splitlines()]
    assert ["state", "LAUNCHED"] in facts
    assert [["desk", f"paper-top40v8/{d}"] for d in DESKS] == [f for f in facts if f[0] == "desk"]
    store = CausalStore.open(field / paper_monitor.FORWARD, kind="forward", verify=False)
    assert ["generation", f"data/top40v8/gen/{store.manifest['base']}"] in facts


def test_a_clean_field_is_ok_with_every_desk_and_both_parities(field: Path) -> None:
    report = healthcheck(field)

    assert report["status"] == "OK", report
    assert report["field"]["classes"] == []
    assert sorted(report["desks"]) == list(DESKS)
    for desk in report["desks"].values():
        assert desk["classes"] == []
        assert desk["state"] == "TICKED"
        assert desk["parity"]["path"]["state"] == "OK"
        assert desk["parity"]["decision"]["state"] == "OK"
        assert desk["lag_hours"] == 0
        assert desk["checkpoint"] == (LAST - 2 * HOUR).floor("h").isoformat()


def test_a_job_running_inside_its_bound_leaves_the_field_ok(field: Path, tmp_path: Path) -> None:
    """Review C1-r1 in the healthcheck: a decide running for four hours inside its bound, its
    state file five hours old, is a note (DECIDE-RUNNING) -- the status stays OK."""

    root = copy_field(field, tmp_path)
    state = root / paper_monitor.job_state("decide")
    os.utime(state, ((NOW - 5 * HOUR).timestamp(), (NOW - 5 * HOUR).timestamp()))
    with held_elsewhere(root / paper_monitor.job_lock("decide")) as pid:
        record = {
            "pid": pid,
            "started_at": int((NOW - 4 * HOUR).timestamp()),
            "bound_seconds": 12 * 3600,
            "job": "decide",
        }
        (root / paper_monitor.job_running("decide")).write_text(json.dumps(record))
        report = healthcheck(root)

    assert report["status"] == "OK", report
    assert report["field"]["classes"] == [
        f"DECIDE-RUNNING(its lock is held by pid {pid} for 240 min, bound 720 min; "
        "v8_decide_state.json is 5.0 h old)"
    ]


def test_the_text_report_prints_every_desk(field: Path) -> None:
    done = script(HEALTHCHECK, "--root", str(field), "--now", NOW.isoformat())

    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.startswith("STATUS OK    field LAUNCHED")
    for desk in DESKS:
        assert f"  {desk}" in done.stdout


@pytest.mark.parametrize(
    ("damage", "label", "status"),
    [
        ("path parity broken", "PARITY-BROKEN(path", "PARITY-BROKEN"),
        ("decision parity broken", "DECISION-PARITY(BROKEN", "PARITY-BROKEN"),
        ("proof unverified", "PROOF-UNVERIFIED(timeout-flip, 3 d, ALERT)", "ATTENTION"),
        ("tick refused", "CHECKPOINT-DRIFT(tick: CheckpointError", "ATTENTION"),
        ("tick hung", "HUNG-ENGINE(tick: OutOfTimeError", "ATTENTION"),
        ("decide refused", "REFUSED(decide: LauncherError", "ATTENTION"),
        ("decision late", "REBALANCE-MISSED", "ATTENTION"),
        ("delist late", "DELIST-LAG", "ATTENTION"),
        (
            "exit pending",
            "DELIST-PENDING(XYZUSDT exit 2021-09-25T01:05:00+00:00, overdue)",
            "ATTENTION",
        ),
        ("waiting", "WAITING(the week's universe is not appended)", "OK"),
        ("a frozen file edited", "DEPLOYMENT-DRIFT(", "ATTENTION"),
        ("a ledger edited", "CHECKPOINT-DRIFT(CheckpointError", "ATTENTION"),
    ],
)
def test_each_damage_is_named_by_its_class(
    field: Path, tmp_path: Path, damage: str, label: str, status: str
) -> None:
    root = copy_field(field, tmp_path)
    desk = root / "paper-top40v8" / "ensemble-sleeves"
    broken = {"state": "BROKEN", "verified_through": None, "detail": "m1 hourly row 3"}
    if damage == "path parity broken":
        status_now = json.loads((desk / "status.json").read_text())
        edit_status(root, desk.name, parity={**status_now["parity"], "path": broken})
    elif damage == "decision parity broken":
        status_now = json.loads((desk / "status.json").read_text())
        edit_status(root, desk.name, parity={**status_now["parity"], "decision": broken})
    elif damage == "proof unverified":
        edit_status(
            root,
            desk.name,
            proof={
                "in_force": "UNVERIFIED",
                "cause": "timeout-flip",
                "unverified_days": 3,
                "alert": True,
            },
        )
    elif damage == "tick refused":
        edit_status(
            root, desk.name, state="REFUSED", error={"type": "CheckpointError", "message": "hash"}
        )
    elif damage == "tick hung":
        edit_status(
            root,
            desk.name,
            state="TRANSIENT",
            error={"type": "OutOfTimeError", "message": "HUNG-ENGINE: the tick of x was ended"},
        )
    elif damage == "decide refused":
        edit_status(
            root,
            desk.name,
            decide={"state": "REFUSED", "error": {"type": "LauncherError", "message": "bwrap"}},
        )
    elif damage == "decision late":
        edit_status(root, desk.name, incidents=[{"kind": "DECISION-LATE"}])
    elif damage == "delist late":
        edit_status(root, desk.name, incidents=[{"kind": "DELIST-LATE"}])
    elif damage == "exit pending":
        edit_status(
            root,
            desk.name,
            exits=[{"symbol": "XYZUSDT", "exit_time": "2021-09-25T01:05:00+00:00", "due": True}],
        )
    elif damage == "waiting":
        edit_status(root, desk.name, waiting="the week's universe is not appended")
    elif damage == "a frozen file edited":
        source = next((desk / "frozen").rglob("strategy.py"))
        source.write_text(source.read_text() + "\n# edited\n")
    else:
        hourly = records.ledger_path(desk, "hourly")
        frame = pd.read_parquet(hourly)
        frame.loc[0, "equity"] += 1.0
        frame.to_parquet(hourly, index=False)

    report = healthcheck(root)

    classes = report["desks"]["ensemble-sleeves"]["classes"]
    assert any(c.startswith(label) for c in classes), classes
    assert report["status"] == status
    assert report["desks"]["desk-1"]["classes"] == [], "a damaged desk never colours another"


def test_a_desk_behind_its_watermark_is_an_hourly_gap(field: Path) -> None:
    later = NOW + 3 * HOUR

    report = healthcheck(field, now=later)

    for desk in report["desks"].values():
        assert desk["lag_hours"] == 3
        assert any(c.startswith("HOURLY-GAP(3 h") for c in desk["classes"]), desk["classes"]
    on_time = healthcheck(field, now=NOW + 2 * HOUR)
    assert all(d["lag_hours"] == 2 and not d["classes"] for d in on_time["desks"].values())


def test_the_field_classes(field: Path, tmp_path: Path) -> None:
    root = copy_field(field, tmp_path)
    (root / paper_monitor.MONITOR_STATE).unlink()
    old = NOW.timestamp() - 3 * 3600
    os.utime(root / paper_monitor.WATCHDOG_STATE, (old, old))
    log_file.status_path(root / paper_monitor.NOTICES_LOG).unlink()

    report = healthcheck(root)

    classes = report["field"]["classes"]
    assert any(c.startswith("DETECTOR-STALE(no detector status file") for c in classes), classes
    assert any(c.startswith("HOURLY-GAP(the watchdog's heartbeat is 3.0 h old") for c in classes)
    assert "MONITOR-NEVER-RAN" in classes
    assert report["status"] == "ATTENTION"


def test_a_stale_store_is_data_stale(field: Path) -> None:
    store = CausalStore.open(field / paper_monitor.FORWARD, kind="forward", verify=False)
    late = store.end + 3 * HOUR + pd.Timedelta(minutes=20)
    healthy_detector(field, late)
    try:
        report = healthcheck(field, now=late)
        on_time = healthcheck(field, now=store.end + 2 * HOUR + pd.Timedelta(minutes=20))
    finally:
        healthy_detector(field, NOW)

    assert any(
        c.startswith("DATA-STALE(the forward store ends") for c in report["field"]["classes"]
    )
    assert not any(c.startswith("DATA-STALE") for c in on_time["field"]["classes"])


# ==================================================================================================
# the digest: performance and parity together, from the ledgers only


def digest(root: Path, *args: str, now: pd.Timestamp = NOW) -> subprocess.CompletedProcess[str]:
    return script(DIGEST, "--root", str(root), "--now", now.isoformat(), *args)


def test_the_digest_reports_every_desk_from_its_ledgers(field: Path) -> None:
    done = digest(field, "--json")

    assert done.returncode == 0, done.stdout + done.stderr
    payload = json.loads(done.stdout)
    assert sorted(payload["desks"]) == list(DESKS)
    for name in DESKS:
        desk = payload["desks"][name]
        paper = ledger_returns(field, name)
        assert len(paper) == 12
        expected = {
            "days": 12,
            "total": float(np.prod(1.0 + paper.to_numpy()) - 1.0),
            "cagr": metrics.cagr(paper),
            "sharpe": metrics.sharpe(paper),
            "maxdd": metrics.max_drawdown(paper),
            "vol": float(paper.std(ddof=1) * math.sqrt(365)),
        }
        assert desk["paper"] == pytest.approx(expected, rel=1e-12, abs=1e-15)
        bridge = bridge_oracle(field, name)
        assert desk["catch_up"]["days"] == len(bridge) == 14
        assert desk["catch_up"]["total"] == pytest.approx(
            float(np.prod(1.0 + bridge.to_numpy()) - 1.0), rel=1e-12
        )
        assert desk["catch_up"]["sharpe"] == pytest.approx(metrics.sharpe(bridge), rel=1e-9)
        assert desk["path"]["state"] == "OK" and desk["decision"]["state"] == "OK"
    sleeves = payload["desks"]["ensemble-sleeves"]["sleeves"]
    assert sorted(sleeves) == ["m1", "m2"]
    for member in ("m1", "m2"):
        own = ledger_returns(field, "ensemble-sleeves", member)
        assert sleeves[member]["sharpe"] == pytest.approx(metrics.sharpe(own), rel=1e-12)
    assert payload["desks"]["desk-1"]["sleeves"] == {}


def test_the_reference_line_is_btc_from_its_00_00_opens(field: Path) -> None:
    done = digest(field, "--json")

    payload = json.loads(done.stdout)
    days = pd.DatetimeIndex(ledger_returns(field, "desk-1").index)
    btc = btc_oracle(field / paper_monitor.FORWARD, days)
    reference = payload["reference"]["desk-1"]
    assert reference["days"] == 12
    assert reference["total"] == pytest.approx(
        float(np.prod(1.0 + btc.to_numpy()) - 1.0), rel=1e-12
    )
    assert reference["sharpe"] == pytest.approx(metrics.sharpe(btc), rel=1e-12)
    assert "BTCUSDT buy-and-hold" not in payload["desks"], "the reference is never a desk"


@pytest.mark.parametrize("now", [NOW, fh.LAUNCH + pd.Timedelta(days=9, hours=12)])
def test_this_weeks_stops_are_counted_from_monday(field: Path, now: pd.Timestamp) -> None:
    """From Monday 00:00 UTC of ``now``'s week: on a Saturday and on a Wednesday, the second one
    with stops in the six days before its Monday, so no other week start can give its count."""

    payload = json.loads(digest(field, "--json", now=now).stdout)
    monday = now.floor("D") - pd.Timedelta(days=now.dayofweek)
    assert monday.dayofweek == 0

    for name in DESKS:
        fills = records.load_ledger(field / "paper-top40v8" / name, "fills")
        stops = fills[fills["reason"].isin(["stop", "stop_gap"])]
        week = stops[stops["time"] >= monday]
        expected = week.groupby("member").size().to_dict()
        counted = payload["desks"][name]["stops_this_week"]
        assert {m: n for m, n in counted.items() if n} == expected
        if now.dayofweek == 2:  # the precondition: a wrong week start changes the count
            before = stops[
                (stops["time"] >= monday - pd.Timedelta(days=6)) & (stops["time"] < monday)
            ]
            assert len(before) > 0, "the fixture stops in the week before"
    assert sum(payload["desks"]["desk-1"]["stops_this_week"].values()) > 0, "the fixture stops"


def test_the_text_digest_keeps_paper_and_catch_up_apart_and_ranks_nothing(field: Path) -> None:
    done = digest(field)

    assert done.returncode == 0, done.stdout + done.stderr
    text = done.stdout
    assert text.index("desk-1  [single] m1") < text.index("ensemble-sleeves  [sleeves] m1, m2")
    for line in text.splitlines():
        if line.strip().startswith(("paper ", "catch-up", "reference ", "sleeve ")):
            assert "cagr" in line and "sharpe" in line, line
            assert line.index("cagr") < line.index("sharpe"), "CAGR beside Sharpe"
    assert text.count("  parity    path OK") == 2
    assert "(bridge 2021-08-30..2021-09-12, non-official)" in text
    assert "stop(s) since Mon" in text
    assert text.rstrip().endswith(
        "reported, not ranked: the desks are in name order and no leader is named"
    )


def test_a_desk_whose_record_does_not_verify_gets_no_number(field: Path, tmp_path: Path) -> None:
    root = copy_field(field, tmp_path)
    source = next((root / "paper-top40v8" / "desk-1" / "frozen").rglob("strategy.py"))
    source.write_text(source.read_text() + "\n# edited\n")

    done = digest(root)

    assert done.returncode == 3, done.stdout + done.stderr
    block = done.stdout[done.stdout.index("desk-1") : done.stdout.index("ensemble-sleeves")]
    assert "UNREADABLE (DeploymentDriftError" in block
    assert "sharpe" not in block
    assert "ensemble-sleeves  [sleeves]" in done.stdout, "the other desks are still reported"


def test_nothing_deployed_is_said_plainly(tmp_path: Path) -> None:
    done = digest(tmp_path)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "no desk to report: no deployed desk" in done.stdout


# ==================================================================================================
# the tearsheets


def test_the_tearsheets_draw_every_desk_and_period(field: Path, tmp_path: Path) -> None:
    out = tmp_path / "tearsheets"

    done = script(TEARSHEETS, "--root", str(field), "--out", str(out), "--now", NOW.isoformat())

    assert done.returncode == 0, done.stdout + done.stderr
    pages = sorted(path.name for path in out.glob("*.html"))
    assert pages == [
        "desk-1_catch-up.html",
        "desk-1_paper.html",
        "ensemble-sleeves_catch-up.html",
        "ensemble-sleeves_paper.html",
        "index.html",
    ]
    for page in pages:
        text = (out / page).read_text()
        assert "http://" not in text and "https://" not in text, page
    for page in ("desk-1_paper.html", "ensemble-sleeves_catch-up.html"):
        # the benchmark's own column in quantstats' metric tables: only a page drawn with one
        assert "<th>BTCUSDT buy-and-hold</th>" in (out / page).read_text(), page
    summary = pd.read_csv(out / "summary.csv")
    assert list(summary["desk"]) == [
        "desk-1",
        "desk-1",
        "ensemble-sleeves",
        "ensemble-sleeves",
        "BTCUSDT buy-and-hold",
        "BTCUSDT buy-and-hold",
    ]
    bridge = summary[(summary["desk"] == "desk-1") & (summary["period"] == "catch-up")].iloc[0]
    assert bridge["days"] == 14
    assert bridge["total"] == pytest.approx(
        float(np.prod(1.0 + bridge_oracle(field, "desk-1").to_numpy()) - 1.0), rel=1e-12
    )
    row = summary[(summary["desk"] == "desk-1") & (summary["period"] == "paper")].iloc[0]
    assert row["sharpe"] == pytest.approx(metrics.sharpe(ledger_returns(field, "desk-1")), rel=1e-9)
    assert row["cagr"] == pytest.approx(metrics.cagr(ledger_returns(field, "desk-1")), rel=1e-9)
    index = (out / "index.html").read_text()
    assert index.index("desk-1_paper.html") < index.index("ensemble-sleeves_paper.html")
    assert "reported, not ranked" in index


def test_the_tearsheets_of_nothing_deployed(tmp_path: Path) -> None:
    out = tmp_path / "tearsheets"

    done = script(TEARSHEETS, "--root", str(tmp_path), "--out", str(out))

    assert done.returncode == 0, done.stdout + done.stderr
    assert "no deployed desk" in (out / "index.html").read_text()


# ==================================================================================================
# review I2: every one-shot incident reaches the monitor once, from the incidents ledger

MONDAY2 = fh.LAUNCH + pd.Timedelta(weeks=1)


def monitor_env(tmp_path: Path, root: Path) -> dict[str, str]:
    return {"TOP40V8_ROOT": str(root)}


def monitor_run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # The production Python monitor, real deployment/incident readers, and temporary state.
    # Facts-command output is stubbed here; independent digest/healthcheck tests above verify it.
    def facts(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "fixture desk facts\n", "")

    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = monitor_review.main(
            ["--deterministic-only"], root=Path(env["TOP40V8_ROOT"]), run=facts,
            review=lambda *a: pytest.fail("deterministic monitor requested a model"),
        )
    done = subprocess.CompletedProcess([], code, output.getvalue(), errors.getvalue())
    assert code == 0, done.stdout + done.stderr
    return done


def monitor_outcome(root: Path) -> dict:
    return json.loads((root / "logs/v8_monitor_state.json").read_text())


def monitor_report(root: Path) -> str:
    return (root / monitor_outcome(root)["report"]).read_text()


def identity(root: Path, desk: str) -> str:
    """A deployment's identity, read here without ``paper_monitor``: its deploy record's sha256."""

    return hashlib.sha256((root / "paper-top40v8" / desk / "desk.json").read_bytes()).hexdigest()


def incidents_section(report: str) -> list[dict]:
    body = report.split("## Committed incidents", 1)[1].split("```json\n", 1)[1]
    return json.loads(body.split("```", 1)[0])


def test_an_incident_between_two_monitor_runs_is_reported_once(
    world: fh.DeskWorld, tmp_path: Path
) -> None:
    """A Monday left undecided past its 6 h: the tick writes DECISION-LATE (exit 4) to the
    incidents ledger; the decision is then taken and the next tick's status carries no incident.
    The monitor's next run reports it from the ledger -- and the run after that does not again."""

    root = tmp_path / "root"
    root.mkdir()
    desk = world.deploy(root / "paper-top40v8" / "desk-late", lanes=("m1",), name="desk-late")
    new_root(world, root, ("desk-late",))
    cache = tmp_path / "replay-cache"
    advance(world, desk, cache, fh.LAUNCH + 2 * HOUR + 5 * MINUTE, MONDAY2 - HOUR)
    env = monitor_env(tmp_path, root)

    monitor_run(env)
    assert incidents_section(monitor_report(root)) == []

    late = engine.tick(desk, store_root=world.store, now=MONDAY2 + 8 * HOUR + 30 * MINUTE)
    assert late.exit_code == 4 and [i["kind"] for i in late.incidents] == ["DECISION-LATE"]
    engine.decide(
        desk, store_root=world.store, now=MONDAY2 + 9 * HOUR, worker=world.worker, cache=cache
    )
    after = engine.tick(desk, store_root=world.store, now=MONDAY2 + 10 * HOUR)
    assert after.exit_code == 0
    assert json.loads((desk / "status.json").read_text())["incidents"] == [], "gone from the status"

    monitor_run(env)
    lines = incidents_section(monitor_report(root))
    assert len(lines) == 1, lines
    assert lines[0]["desk"] == "desk-late" and lines[0]["seq"] == 0
    assert lines[0]["kind"] == "DECISION-LATE" and lines[0]["class"] == "REBALANCE-MISSED"
    assert monitor_outcome(root)["incident_cursor"] == {
        "desk-late": {"desk": identity(root, "desk-late"), "seq": 0}
    }
    log = monitor_report(root)
    assert '"class": "REBALANCE-MISSED"' in log and '"kind": "DECISION-LATE"' in log

    monitor_run(env)
    assert incidents_section(monitor_report(root)) == []


def test_the_incidents_command_reads_without_advancing(
    world: fh.DeskWorld, field: Path, tmp_path: Path
) -> None:
    """The session's form (no ``--cursor-out``) prints the incidents past the cursor and writes
    nothing: only the runner advances the cursor, once its report holds them."""

    root = copy_field(field, tmp_path)
    desk = root / "paper-top40v8" / "desk-1"
    monday3 = MONDAY2 + pd.Timedelta(weeks=1)
    late = engine.tick(desk, store_root=world.store, now=monday3 + 8 * HOUR + 30 * MINUTE)
    assert [i["kind"] for i in late.incidents] == ["DECISION-LATE"]
    cursor = root / paper_monitor.INCIDENT_CURSOR
    before = {"desk-1": {"desk": identity(root, "desk-1"), "seq": -1}}
    cursor.write_text(json.dumps(before))

    done = script(HEALTHCHECK, "--root", str(root), "incidents")

    assert done.returncode == 0, done.stdout + done.stderr
    assert (
        done.stdout.startswith("desk-1 #0 ") and "REBALANCE-MISSED (DECISION-LATE)" in done.stdout
    )
    assert json.loads(cursor.read_text()) == before, "the session's form writes nothing"
    proposed = tmp_path / "cursor-out.json"
    assert (
        script(
            HEALTHCHECK, "--root", str(root), "incidents", "--cursor-out", str(proposed)
        ).returncode
        == 0
    )
    assert json.loads(proposed.read_text()) == {
        "desk-1": {"desk": identity(root, "desk-1"), "seq": 0},
        # a desk with no incident yet: its deployment is recorded, nothing reported
        "ensemble-sleeves": {"desk": identity(root, "ensemble-sleeves"), "seq": -1},
    }
    assert json.loads(cursor.read_text()) == before


def test_a_desk_redeployed_under_its_name_has_its_first_incidents_reported(
    world: fh.DeskWorld, tmp_path: Path
) -> None:
    """Review I2-a, the real path: a desk's first life reports its incident #0 and leaves the
    cursor at seq 0. The desk is then redeployed under the same name (the recovery path for a
    replaced notices log): its new ledger starts again at #0, and the monitor reports it, because
    the cursor is keyed by the deployment (its deploy record's sha256), not by the name."""

    root = tmp_path / "root"
    root.mkdir()
    desk = root / "paper-top40v8" / "desk-late"
    cache = tmp_path / "replay-cache"

    def a_late_monday() -> None:
        advance(world, desk, cache, fh.LAUNCH + 2 * HOUR + 5 * MINUTE, MONDAY2 - HOUR)
        late = engine.tick(desk, store_root=world.store, now=MONDAY2 + 8 * HOUR + 30 * MINUTE)
        assert [i["kind"] for i in late.incidents] == ["DECISION-LATE"]

    world.deploy(desk, lanes=("m1",), name="desk-late")
    first_life = identity(root, "desk-late")
    new_root(world, root, ("desk-late",))
    a_late_monday()
    env = monitor_env(tmp_path, root)
    monitor_run(env)
    assert monitor_outcome(root)["incident_cursor"] == {
        "desk-late": {"desk": first_life, "seq": 0}
    }

    for path in [desk, *desk.rglob("*")]:  # the frozen directories are read-only
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o755)
    shutil.rmtree(desk)
    world.deploy(desk, lanes=("m1",), name="desk-late", now=fh.LAUNCH - 2 * HOUR)
    second_life = identity(root, "desk-late")
    assert second_life != first_life
    a_late_monday()

    monitor_run(env)

    lines = incidents_section(monitor_report(root))
    assert len(lines) == 1, lines
    assert lines[0]["desk"] == "desk-late" and lines[0]["seq"] == 0
    assert lines[0]["kind"] == "DECISION-LATE" and lines[0]["class"] == "REBALANCE-MISSED"
    assert monitor_outcome(root)["incident_cursor"] == {
        "desk-late": {"desk": second_life, "seq": 0}
    }


def test_the_reviewers_redeploy_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review I2-a's probe, kept: a first life with incidents #0-#4, then a redeploy whose new
    ledger holds #0-#2. Every one of the new life's incidents is reported; a cursor entry that
    names no deployment (the old ``{desk: seq}`` shape) is dropped, never trusted."""

    class _Opened:
        def __init__(self, seqs: list[int]) -> None:
            self.seqs = seqs

        def checkpoint(self) -> None:
            return None

        def ledgers(self, _checkpoint: object) -> dict:
            rows = [
                {
                    "seq": seq,
                    "time": pd.Timestamp("2026-11-02T03:00Z"),
                    "kind": "BOOK-INVALID",
                    "member": "m",
                    "symbol": "",
                    "detail": f"incident {seq}",
                }
                for seq in self.seqs
            ]
            columns = ["seq", "time", "kind", "member", "symbol", "detail"]
            return {"incidents": pd.DataFrame(rows, columns=columns)}

    desk = tmp_path / "paper-top40v8" / "desk-1"
    desk.mkdir(parents=True)
    world = {"desk-1": _Opened([0, 1, 2, 3, 4])}
    monkeypatch.setattr(paper_monitor, "open_desk", lambda path: world[Path(path).name])
    desks = [Path("paper-top40v8/desk-1")]

    (desk / "desk.json").write_text('{"deployed_at": "first"}')
    rows, cursor, _ = paper_monitor.incidents_since(tmp_path, desks, {})
    assert [r["seq"] for r in rows] == [0, 1, 2, 3, 4]
    assert cursor == {"desk-1": {"desk": identity(tmp_path, "desk-1"), "seq": 4}}
    rows, again, _ = paper_monitor.incidents_since(tmp_path, desks, cursor)
    assert rows == [] and again == cursor, "the same life: nothing twice"

    (desk / "desk.json").write_text('{"deployed_at": "second"}')
    world["desk-1"] = _Opened([0, 1, 2])
    rows, after, _ = paper_monitor.incidents_since(tmp_path, desks, cursor)
    assert [r["seq"] for r in rows] == [0, 1, 2]
    assert after == {"desk-1": {"desk": identity(tmp_path, "desk-1"), "seq": 2}}

    (tmp_path / paper_monitor.INCIDENT_CURSOR).parent.mkdir(parents=True)
    (tmp_path / paper_monitor.INCIDENT_CURSOR).write_text(json.dumps({"desk-1": 4}))
    assert paper_monitor.read_cursor(tmp_path) == {}


# ==================================================================================================
# review M6: a sleeve re-enabled by the user is not reported as cash


def test_a_reenabled_sleeve_is_not_reported_as_cash(world: fh.DeskWorld, tmp_path: Path) -> None:
    shares = catchup.member_shares(2, POLICY.costs.initial_equity)
    root = tmp_path / "root"
    (root / "paper-top40v8").mkdir(parents=True)
    journal_path = tmp_path / "journal.jsonl"
    batch = fh.frozen_field(journal_path, world.submissions)  # R-DESK-IS-FROZEN
    fh.write_journal(
        journal_path,
        [
            fh.catchup_verdict("ens-v", {"m1": [], "m2": ["PARITY"]}, share=shares[1], batch=batch),
            fh.reenable("ens-v", "m2", MONDAY2),
        ],
    )
    desk = world.deploy(
        root / "paper-top40v8" / "ens-v",
        lanes=("m1", "m2"),
        construction="sleeves",
        name="ens-v",
        journal_path=journal_path,
    )
    new_root(world, root, ("ens-v",))
    cache = tmp_path / "replay-cache"
    advance(
        world, desk, cache, fh.LAUNCH + 2 * HOUR + 5 * MINUTE, fh.LAUNCH + 4 * pd.Timedelta(days=1)
    )

    vetoed = healthcheck(root)["desks"]["ens-v"]["classes"]
    assert "VETOED(m2)" in vetoed
    assert (
        "m2 (vetoed: cash)" in script(DIGEST, "--root", str(root), "--now", NOW.isoformat()).stdout
    )

    advance(world, desk, cache, MONDAY2 + 2 * HOUR + 5 * MINUTE, MONDAY2 + 3 * HOUR)
    books = records.load_ledger(desk, "books")
    assert books[books["member"] == "m2"].sort_values("decision_time")["status"].iloc[-1] == "valid"

    classes = healthcheck(root)["desks"]["ens-v"]["classes"]
    assert not any(c.startswith("VETOED") for c in classes), classes
    text = script(DIGEST, "--root", str(root), "--now", NOW.isoformat()).stdout
    assert "ens-v  [sleeves] m1, m2\n" in text and "vetoed" not in text
