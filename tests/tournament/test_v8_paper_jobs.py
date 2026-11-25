"""Task 36, fix round 1: the decide and proof jobs are their own cron jobs (ruling R-JOBS-OWN-CRON),
and what the watchdog reads from them and from the desks' status files.

Every script is the real one, run with ``bash`` against a real tree, with only the engine and the
append faked through their seams (the bench of ``test_v8_watchdog``). Locks held "by another
process" are held by a real ``flock -x PATH sleep`` process, found through ``/proc/locks``. The
real crontab is guarded by the same autouse fixture (imported below, so it applies here too).
"""

# The bench and the crontab guard are pytest fixtures imported by name, then taken as parameters:
# ruff reads that as a redefinition.
# ruff: noqa: F811

from __future__ import annotations

import json
import subprocess
import threading
import time

import pandas as pd
import pytest
from tests.tournament.test_v8_watchdog import (  # noqa: F401 -- fixtures used by name
    FAKE_TIMEOUT,
    HOUR,
    MINUTE,
    NOW,
    SCRIPTS,
    WATCHDOG,
    Bench,
    _write_executable,
    bench,
    crontab_untouched,
    held_elsewhere,
    holding,
)

from crypto_trade.tournament.v8 import paper_monitor
from crypto_trade.tournament.v8.policy import POLICY

JOB = SCRIPTS / "top40v8_paper_job.sh"
QUICK = {"TOP40V8_JOB_BUDGET": "2s", "TOP40V8_KILL_GRACE": "1s"}


def run_job(bench: Bench, job: str, **overrides: object) -> subprocess.CompletedProcess[str]:
    return bench.run(JOB, job, **overrides)


def job_state(bench: Bench, job: str) -> dict:
    return json.loads((bench.root / paper_monitor.job_state(job)).read_text())


def engine_calls(bench: Bench) -> list[dict]:
    return [call for call in bench.calls if call["script"] == "engine"]


# ==================================================================================================
# the jobs themselves


@pytest.mark.parametrize(
    ("job", "argv", "budget"),
    [
        ("decide", ["decide", "--desk", "{desk}", "--store", "data/top40v8/live/forward"], "120m"),
        (
            "proof",
            [
                "parity",
                "--desk",
                "{desk}",
                "--decision",
                "--store",
                "data/top40v8/live/forward",
                "--notices-log",
                "data/top40v8/live/notices/notices.jsonl",
                "--armed",
            ],
            "180m",
        ),
    ],
)
def test_a_job_runs_every_desk_under_its_own_budget(
    bench: Bench, job: str, argv: list[str], budget: str
) -> None:
    """One engine process per desk, each under ``timeout -k 60s <the policy's budget>``; the
    job's state file says DONE; no tick, no append."""

    minutes = {
        "decide": POLICY.paper.decision_timeout_minutes,
        "proof": POLICY.paper.proof_timeout_minutes,
    }
    assert budget == f"{minutes[job]}m"
    _write_executable(bench.home / ".local" / "bin" / "timeout", FAKE_TIMEOUT)
    calls = bench.root / "timeout-calls.txt"
    bench.ready("desk-1", "ensemble-sleeves")

    result = run_job(bench, job, FAKE_TIMEOUT_CALLS=str(calls))

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"JOB {job} DONE" in result.stdout
    assert [(c["job"], c["desk"]) for c in engine_calls(bench)] == [
        (job, "desk-1"),
        (job, "ensemble-sleeves"),
    ]
    for call, desk in zip(engine_calls(bench), ("desk-1", "ensemble-sleeves"), strict=True):
        assert call["argv"] == [a.format(desk=f"paper-top40v8/{desk}") for a in argv]
    bounded = [line for line in calls.read_text().splitlines() if "fake_engine.py" in line]
    assert len(bounded) == 2
    assert all(
        line.startswith(f"-k {POLICY.paper.tick_kill_grace_seconds}s {budget} ") for line in bounded
    )
    state = job_state(bench, job)
    assert state["state"] == "DONE" and state["exit"] == 0 and state["desks"] == 2
    assert not (bench.root / paper_monitor.job_running(job)).exists(), "the record is removed"


@pytest.mark.parametrize("job", ["decide", "proof"])
def test_a_job_runs_while_the_watchdog_holds_its_locks(bench: Bench, job: str) -> None:
    """Its own lock, never the watchdog's or the engine's: a long decision or proof never waits
    on, nor holds up, the hourly ticks."""

    bench.ready()

    with holding(bench.paper / "watchdog.lock"), holding(bench.paper / "engine.lock"):
        result = run_job(bench, job)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [c["job"] for c in engine_calls(bench)] == [job]


@pytest.mark.parametrize("job", ["decide", "proof"])
def test_a_job_defers_to_its_own_lock_and_writes_nothing(bench: Bench, job: str) -> None:
    bench.ready()
    before = (bench.root / paper_monitor.job_state(job)).read_text()

    with held_elsewhere(bench.root / paper_monitor.job_lock(job)):
        result = run_job(bench, job)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"JOB {job} DEFERRED" in result.stdout
    assert engine_calls(bench) == []
    assert (bench.root / paper_monitor.job_state(job)).read_text() == before


def test_a_job_whose_lock_is_held_past_its_bound_is_hung(bench: Bench) -> None:
    bench.ready()

    with held_elsewhere(bench.root / paper_monitor.job_lock("decide")) as pid:
        bench.running_record("decide", pid=pid, started=NOW - 5 * HOUR, bound=pd.Timedelta(hours=1))
        result = run_job(bench, "decide")

    assert result.returncode == 7, result.stdout + result.stderr
    assert job_state(bench, "decide")["state"] == "HUNG-ENGINE"
    assert "for 300 min, bound 60 min" in job_state(bench, "decide")["detail"]
    assert engine_calls(bench) == []


@pytest.mark.parametrize(
    ("job", "spec", "code", "state"),
    [
        ("decide", {"exit": 3}, 5, "FAILED"),
        ("proof", {"exit": 3}, 5, "FAILED"),  # BROKEN in force
        ("decide", {"exit": 4}, 4, "REVIEW"),  # BOOK-INVALID written
        ("proof", {"exit": 4}, 4, "REVIEW"),  # UNVERIFIED three days running
        ("decide", {"sleep": 60}, 7, "HUNG-ENGINE"),  # the outer timeout
        ("proof", {"sleep": 60, "ignore_term": True}, 7, "HUNG-ENGINE"),  # the kill
        ("decide", {"hung_mark": True, "exit": 2}, 7, "HUNG-ENGINE"),  # the decision's own guard
        ("proof", {"hung_mark": True, "exit": 4}, 4, "REVIEW"),  # out of budget: an alert (M2)
        ("decide", {"exit": 2}, 0, "DONE"),  # transient: an alert, never a failure
    ],
)
def test_each_job_outcome(bench: Bench, job: str, spec: dict, code: int, state: str) -> None:
    bench.ready("desk-1", "desk-2")

    result = run_job(bench, job, FAKE_ENGINE={f"{job}:desk-1": spec}, **QUICK)

    assert result.returncode == code, result.stdout + result.stderr
    body = job_state(bench, job)
    assert body["state"] == state
    assert [c["desk"] for c in engine_calls(bench)] == ["desk-1", "desk-2"], "every desk runs"
    if spec == {"exit": 2}:
        assert any(a.startswith("DECIDE-TRANSIENT(desk-1") for a in body["alerts"])
    if spec.get("hung_mark") and job == "proof":
        assert "out-of-budget" in body["detail"]


def test_a_losing_desk_outcome_stays_an_alert(bench: Bench) -> None:
    bench.ready("desk-1", "desk-2")

    result = run_job(
        bench,
        "decide",
        FAKE_ENGINE={"decide:desk-1": {"sleep": 60}, "decide:desk-2": {"exit": 3}},
        **QUICK,
    )

    assert result.returncode == 7
    assert any(
        a.startswith("FAILED(decide of desk-2 exited 3")
        for a in job_state(bench, "decide")["alerts"]
    )


def test_the_decide_job_stops_on_a_stale_detector_and_the_proof_does_not(bench: Bench) -> None:
    bench.ready()
    bench.detector(completed=pd.Timedelta(minutes=45))

    decide = run_job(bench, "decide")
    proof = run_job(bench, "proof")

    assert decide.returncode == 8 and job_state(bench, "decide")["state"] == "DETECTOR-STALE"
    assert proof.returncode == 0, proof.stdout + proof.stderr
    assert [c["job"] for c in engine_calls(bench)] == ["proof"]


@pytest.mark.parametrize("case", ["not deployed", "not launched", "no engine"])
def test_a_job_that_cannot_run(bench: Bench, case: str) -> None:
    if case == "not launched":
        bench.deploy("desk-1")
    elif case == "no engine":
        bench.ready()
    overrides = {"TOP40V8_ENGINE": str(bench.root / "gone.py")} if case == "no engine" else {}

    result = run_job(bench, "decide", **overrides)

    expected = {"not deployed": (2, "NEVER-STARTED"), "not launched": (2, "NEVER-STARTED")}
    code, state = expected.get(case, (6, "MISSING-SCRIPTS"))
    assert result.returncode == code, result.stdout + result.stderr
    assert job_state(bench, "decide")["state"] == state
    assert engine_calls(bench) == []


def test_a_job_keeps_a_record_while_it_runs_and_no_desk_inherits_its_lock(bench: Bench) -> None:
    bench.ready()
    record = bench.root / paper_monitor.job_running("decide")
    seen: dict = {}

    def watch() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "body" not in seen:
            if record.exists():
                seen["body"] = json.loads(record.read_text())
            time.sleep(0.05)

    watcher = threading.Thread(target=watch)
    watcher.start()
    result = run_job(bench, "decide", FAKE_ENGINE={"decide": {"sleep": 2}})
    watcher.join()

    assert result.returncode == 0, result.stdout + result.stderr
    assert seen["body"]["started_at"] == int(NOW.timestamp())
    budget = POLICY.paper.decision_timeout_minutes * 60 + POLICY.paper.tick_kill_grace_seconds
    assert seen["body"]["bound_seconds"] == budget + 3 * 300
    assert seen["body"]["bound_seconds"] == paper_monitor.job_bound_seconds("decide", 1), (
        "the bound the watchdog holds a record-less holder to is the runner's own"
    )
    assert not record.exists()
    held = [p for p in engine_calls(bench)[0]["fds"] if p.endswith(".lock")]
    assert held == []


# ==================================================================================================
# what the watchdog reads from the jobs


def test_the_watchdog_reports_a_job_that_never_ran(bench: Bench) -> None:
    bench.deploy("desk-1")
    bench.launch()
    bench.detector()

    result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    alerts = bench.state["alerts"]
    assert any(a.startswith("DECIDE-NEVER-RAN(") for a in alerts)
    assert any(a.startswith("PROOF-NEVER-RAN(") for a in alerts)


@pytest.mark.parametrize(
    ("job", "age", "stale"),
    [
        ("decide", pd.Timedelta(hours=3), False),
        ("decide", pd.Timedelta(hours=3, minutes=30), True),
        ("proof", pd.Timedelta(hours=26), False),
        ("proof", pd.Timedelta(hours=27), True),
    ],
)
def test_the_watchdog_reports_a_stale_job(
    bench: Bench, job: str, age: pd.Timedelta, stale: bool
) -> None:
    """One missed run plus two hours: the decide job (hourly) 3 h, the proof (daily) 26 h."""

    bench.ready()
    bench.job_state(job, age=age)

    assert bench.run().returncode == 0
    found = [a for a in bench.state["alerts"] if a.startswith(f"{job.upper()}-STALE(")]
    assert bool(found) is stale, bench.state["alerts"]


@pytest.mark.parametrize("outcome", ["FAILED", "HUNG-ENGINE", "REVIEW", "DETECTOR-STALE"])
def test_the_watchdog_reports_each_job_outcome(bench: Bench, outcome: str) -> None:
    bench.ready()
    bench.job_state("proof", state=outcome, detail="proof of desk-1 exited 3: BROKEN")

    result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PROOF-{outcome}(proof of desk-1 exited 3: BROKEN)" in bench.state["alerts"]


def test_the_watchdog_reports_the_real_jobs_outcome(bench: Bench) -> None:
    """End to end: the real job runner refuses, then the real watchdog reads its state file."""

    bench.ready()
    assert run_job(bench, "decide", FAKE_ENGINE={"decide": {"exit": 3}}).returncode == 5

    bench.run()

    assert any(
        a.startswith("DECIDE-FAILED(decide of desk-1 exited 3") for a in bench.state["alerts"]
    )


def test_a_job_that_died_mid_run_is_an_alert(bench: Bench) -> None:
    bench.ready()
    bench.running_record("decide", pid=999999, started=NOW - HOUR, bound=pd.Timedelta(hours=3))

    bench.run()

    assert any(a.startswith("DECIDE-DIED(") for a in bench.state["alerts"])


@pytest.mark.parametrize(("started", "hung"), [(5 * HOUR, True), (30 * MINUTE, False)])
def test_a_job_lock_held_past_its_bound_makes_the_watchdog_hung(
    bench: Bench, started: pd.Timedelta, hung: bool
) -> None:
    """Ruling R-JOBS-OWN-CRON: a job whose lock is stale beyond its budget counts as HUNG-ENGINE;
    a job still inside its bound is just running, and the watchdog ticks."""

    bench.ready()

    with held_elsewhere(bench.root / paper_monitor.job_lock("proof")) as pid:
        bench.running_record("proof", pid=pid, started=NOW - started, bound=pd.Timedelta(hours=1))
        result = bench.run()

    assert ("tick", "desk-1") in bench.jobs(), "the ticks never wait for a job"
    if hung:
        assert result.returncode == 7, result.stdout + result.stderr
        assert "the proof job's lock is held by pid" in bench.state["detail"]
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert bench.state["state"] == "TICKED"


def _ready_at(bench: Bench, now: pd.Timestamp) -> None:
    """The bench ready, its detector and both jobs' last runs fresh at ``now``."""

    bench.ready()
    bench.detector(now=now)
    for job in paper_monitor.JOBS:
        bench.job_state(job, now=now)


@pytest.mark.parametrize("job", ["decide", "proof"])
@pytest.mark.parametrize(
    ("after", "hung"), [(5 * HOUR, True), (HOUR, False)], ids=["past its bound", "inside it"]
)
def test_a_job_lock_held_by_hand_is_held_to_the_jobs_bound(
    bench: Bench, job: str, after: pd.Timedelta, hung: bool
) -> None:
    """Review C1-r2: a job run by hand under its lock (``flock -n paper-top40v8/proof.lock ...``)
    writes no running record. The watchdog holds that holder to the job's own bound -- every
    desk's budget and kill grace, and three helpers (one desk: 2 h 16 min for the decide, 3 h 16
    min for the proof) -- and past it HUNG-ENGINE is the watchdog's STATE, not an alert. The
    holder's age is measured at the time judged (``now``), as every other age."""

    paper = POLICY.paper
    minutes = {"decide": paper.decision_timeout_minutes, "proof": paper.proof_timeout_minutes}[job]
    bound = minutes * 60 + paper.tick_kill_grace_seconds + 3 * 300
    assert paper_monitor.job_bound_seconds(job, 1) == bound
    assert paper_monitor.job_bound_seconds(job, 4) == 4 * (bound - 900) + 900

    with held_elsewhere(bench.root / paper_monitor.job_lock(job)) as pid:
        now = pd.Timestamp.now(tz="UTC").floor("h") + after + 12 * MINUTE
        _ready_at(bench, now)
        late = (paper_monitor.JOB_STALE_AFTER_HOURS[job] + 1) * HOUR
        bench.job_state(job, now=now, age=late)  # its last run's state file is late too
        result = bench.run(now=now)

    name = job.upper()
    assert not (bench.root / paper_monitor.job_running(job)).exists(), "no record: a hand's hold"
    if hung:
        assert result.returncode == 7, result.stdout + result.stderr
        assert bench.state["state"] == "HUNG-ENGINE"
        detail = bench.state["detail"]
        assert f"the {job} job's lock is held by pid {pid} for " in detail
        assert f"bound {bound / 60:.0f} min" in detail
        assert any(a.startswith(f"{name}-STALE(") for a in bench.state["alerts"]), "late, hung"
        assert bench.state["notes"] == [], "a hung job is not running"
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert bench.state["state"] == "TICKED"
        assert not any("HUNG" in a for a in bench.state["alerts"]), bench.state["alerts"]
        assert not any(a.startswith(name) for a in bench.state["alerts"]), bench.state["alerts"]
        assert [n for n in bench.state["notes"] if n.startswith(f"{name}-RUNNING(")]


@pytest.mark.parametrize("job", ["decide", "proof"])
@pytest.mark.parametrize("last", ["stale", "never"])
def test_a_long_job_inside_its_bound_is_running_not_late(bench: Bench, job: str, last: str) -> None:
    """Review C1-r1: a cold Monday decision of four desks may run for hours (its bound is about
    8 h 20 min) while every :22 run defers. While its lock is held inside its bound the watchdog
    NOTES <JOB>-RUNNING where STALE or NEVER-RAN would stand, and raises no alert about it."""

    bench.ready()
    limit = paper_monitor.JOB_STALE_AFTER_HOURS[job]
    if last == "stale":
        bench.job_state(job, age=(limit + 1) * HOUR)
    else:
        (bench.root / paper_monitor.job_state(job)).unlink()

    with held_elsewhere(bench.root / paper_monitor.job_lock(job)) as pid:
        bench.running_record(job, pid=pid, started=NOW - 4 * HOUR, bound=pd.Timedelta(hours=12))
        result = bench.run()

    name = job.upper()
    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"
    assert not [a for a in bench.state["alerts"] if a.startswith(name)], bench.state["alerts"]
    notes = [n for n in bench.state["notes"] if n.startswith(f"{name}-RUNNING(")]
    assert len(notes) == 1, bench.state["notes"]
    assert f"its lock is held by pid {pid} for 240 min, bound 720 min" in notes[0]
    assert ("h old" if last == "stale" else f"no v8_{job}_state.json") in notes[0]
    assert "notes: " + notes[0] in bench.state["detail"]


@pytest.mark.parametrize("last", ["stale", "never"])
def test_without_its_lock_a_late_job_is_still_an_alert(bench: Bench, last: str) -> None:
    """The RUNNING note needs the lock held: the same state file with the lock free is late."""

    bench.ready()
    if last == "stale":
        bench.job_state("decide", age=4 * HOUR)
    else:
        (bench.root / paper_monitor.job_state("decide")).unlink()

    bench.run()

    kind = "DECIDE-STALE(" if last == "stale" else "DECIDE-NEVER-RAN("
    assert any(a.startswith(kind) for a in bench.state["alerts"]), bench.state["alerts"]
    assert bench.state["notes"] == []


def test_a_running_note_is_not_an_alert() -> None:
    assert paper_monitor.is_note("DECIDE-RUNNING(its lock is held by pid 7 for 240 min)")
    assert paper_monitor.is_note("PROOF-RUNNING(x)")
    for found in ("DECIDE-STALE(x)", "PROOF-NEVER-RAN(x)", "HUNG-ENGINE(x)", "MONITOR-FAILED(x)"):
        assert not paper_monitor.is_note(found), found


# ==================================================================================================
# what the watchdog reads from the desks' status


LATE = {"incidents": [{"kind": "DECISION-LATE"}], "waiting": "the Monday is undecided"}
BROKEN = {
    "proof": {"in_force": "BROKEN"},
    "parity": {"decision": {"state": "BROKEN", "detail": "m1 2026-10-05"}},
}
UNVERIFIED = {
    "proof": {
        "in_force": "UNVERIFIED",
        "cause": "timeout-flip",
        "unverified_days": 3,
        "alert": True,
    }
}


@pytest.mark.parametrize(
    ("status", "alert"),
    [
        (LATE, "DECISION-LATE(desk-1: the Monday is undecided)"),
        (BROKEN, "DECISION-PARITY(desk-1 BROKEN: m1 2026-10-05)"),
        (UNVERIFIED, "PROOF-UNVERIFIED(desk-1: timeout-flip, 3 d, ALERT)"),
    ],
    ids=["late", "broken", "unverified"],
)
def test_the_watchdog_names_what_the_status_says(bench: Bench, status: dict, alert: str) -> None:
    bench.ready()
    bench.desk_status("desk-1", **status)

    assert bench.run().returncode == 0
    assert alert in bench.state["alerts"], bench.state["alerts"]


@pytest.mark.parametrize(("behind", "stale"), [(2, False), (3, True)])
def test_a_store_the_desks_see_stale_is_an_alert(bench: Bench, behind: int, stale: bool) -> None:
    """Review M5: an append that exits 0 without advancing the store is still seen, from the
    store end the desks recorded at their last tick."""

    bench.ready()
    end = NOW.floor("h") - behind * HOUR
    bench.desk_status("desk-1", store={"id": "x", "end": end.isoformat()})

    assert bench.run().returncode == 0
    found = [a for a in bench.state["alerts"] if a.startswith("DATA-STALE(")]
    assert bool(found) is stale, bench.state["alerts"]


# ==================================================================================================
# review M1: nothing a worse state beat is dropped


def test_every_losing_finding_stays_an_alert(bench: Bench) -> None:
    """The reviewer's probe P2: desk-1's tick hangs, desk-2's refuses and holds a pending exit, and
    the append fails. HUNG-ENGINE wins; the refusal, the failed append and the exit are all kept."""

    bench.ready("desk-1", "desk-2")
    bench.desk_status(
        "desk-2",
        exits=[{"symbol": "XUSDT", "held_by": ["m"], "exit_time": "2026-10-06T05:00:00Z"}],
    )

    result = bench.run(
        FAKE_ENGINE={
            "tick:desk-1": {"exit": 2, "hung_mark": True},
            "tick:desk-2": {"exit": 3, "stdout": "REFUSED: CheckpointError"},
        },
        FAKE_APPEND={"exit": 1, "stdout": "boom"},
    )

    assert result.returncode == 7
    alerts = bench.state["alerts"]
    assert any(a.startswith("TICK-FAILED(tick of desk-2 exited 3") for a in alerts), alerts
    assert any(a.startswith("APPEND-FAILED(the live append exited 1") for a in alerts), alerts
    assert any(a.startswith("DELIST-PENDING(desk-2 XUSDT") for a in alerts), alerts


def test_a_failed_tick_keeps_the_pending_exit(bench: Bench) -> None:
    bench.ready()
    bench.desk_status("desk-1", exits=[{"symbol": "XUSDT", "held_by": ["m"]}])

    assert bench.run(FAKE_ENGINE={"tick": {"exit": 3}}).returncode == 5
    assert any(a.startswith("DELIST-PENDING(desk-1 XUSDT") for a in bench.state["alerts"])


# ==================================================================================================
# review M3: the window before the locks, the lock's age, and a stuck run


def test_outside_the_window_a_held_lock_covers_nothing(bench: Bench) -> None:
    """The reviewer's probe P7: a run outside the window that finds a lock held must not publish
    RUNNING over the last real outcome."""

    bench.ready()
    bench.run()
    assert bench.state["state"] == "TICKED"

    with holding(bench.paper / "watchdog.lock"):
        result = bench.run(now=NOW.floor("h") + pd.Timedelta(minutes=58))

    assert result.returncode == 0
    assert "WATCHDOG OUTSIDE-WINDOW" in result.stdout
    assert bench.state["state"] == "TICKED"


def test_running_names_its_holder_and_age(bench: Bench) -> None:
    bench.ready()

    with held_elsewhere(bench.paper / "engine.lock") as pid:
        result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "RUNNING"
    assert f"held by pid {pid} for 0 min, bound " in bench.state["detail"]


@pytest.mark.parametrize(
    ("started", "state", "code"), [(6 * HOUR, "HUNG-ENGINE", 7), (HOUR, "RUNNING", 0)]
)
def test_a_watchdog_run_held_past_its_bound_is_hung(
    bench: Bench, started: pd.Timedelta, state: str, code: int
) -> None:
    """V6 failure 11a's shape: a run that holds the locks past every timeout it is under is stuck,
    not running. Its record says when it started and its bound."""

    bench.ready()

    with held_elsewhere(bench.paper / "watchdog.lock") as pid:
        bench.running_record(
            "watchdog", pid=pid, started=NOW - started, bound=pd.Timedelta(hours=2)
        )
        result = bench.run()

    assert result.returncode == code, result.stdout + result.stderr
    assert bench.state["state"] == state
    assert f"held by pid {pid}" in bench.state["detail"]
    assert bench.calls == []


def test_a_run_keeps_its_record_only_while_it_runs(bench: Bench) -> None:
    bench.ready()
    record = bench.root / paper_monitor.WATCHDOG_RUNNING
    seen: dict = {}

    def watch() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "body" not in seen:
            if record.exists():
                seen["body"] = json.loads(record.read_text())
            time.sleep(0.05)

    watcher = threading.Thread(target=watch)
    watcher.start()
    bench.run(FAKE_ENGINE={"tick": {"sleep": 2}})
    watcher.join()

    paper = POLICY.paper
    per_job = paper.tick_timeout_minutes * 60 + paper.tick_kill_grace_seconds
    assert seen["body"]["bound_seconds"] == 3 * per_job + 5 * 300  # one desk: held, append, tick
    assert seen["body"]["job"] == "watchdog"
    assert not record.exists()


def test_every_helper_runs_under_a_timeout() -> None:
    for script in (WATCHDOG, JOB):
        text = script.read_text()
        body = text[text.index("helper() {") : text.index("\n}\n", text.index("helper() {"))]
        assert 'timeout -k 10s "${HELPER_TIMEOUT_S}s"' in body, script.name


def test_every_job_state_is_in_the_skills_table() -> None:
    import re

    from tests.tournament.test_v8_watchdog import SKILL

    states = set(re.findall(r'publish "([A-Z-]+)"', JOB.read_text())) | {"DEFERRED"}
    text = SKILL.read_text()
    missing = sorted(s for s in states if not re.search(rf"^\| `{s}`", text, re.M))
    assert missing == []
    assert len(states) == 8
