"""Synthetic trusted-clock credit, using real temporary clocks and SQLite guards."""

import json
import math
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import coordinator
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    ResearchLedger,
)
from crypto_trade.tournament.v9.clock import BudgetClock, ClockError
from crypto_trade.tournament.v9.policy import POLICY

TEAM = "team-01"
SEGMENT = "accepted-segment"
CREDIT = 1.5145199298858643
START = 1_793_285_000.0


def pair(tmp_path):
    now = SimpleNamespace(value=START)
    ledger = ResearchLedger(tmp_path / "ledger.sqlite", now=lambda: now.value)
    ledger.preregister(
        TEAM,
        dict(
            hypothesis="synthetic", falsifier="synthetic", robustness=[{}] * 4, ablations=[{}] * 2
        ),
    )
    ledger.approve_preregistration(TEAM, "synthetic review")
    ledger.start(TEAM)
    clock = BudgetClock(
        tmp_path / "clock.json", team=TEAM, round_id="research", budget_seconds=3600, policy=POLICY
    )
    clock.start_segment(SEGMENT, now.value)
    return now, ledger, clock


def incidents(ledger):
    with ledger.transaction() as db:
        return [dict(row) for row in db.execute("SELECT * FROM incidents ORDER BY rowid")]


def synchronize(ledger, clock):
    return coordinator._synchronize_clock_credit(ledger, TEAM, clock, SEGMENT)


def test_actual_inference_and_evaluation_guards_keep_exact_credited_tail(tmp_path):
    now, ledger, clock = pair(tmp_path)
    actor = ledger.inference_context(TEAM, "researcher")
    now.value += 3600
    clock.heartbeat(now.value, stall_seconds=0, suspend_seconds=CREDIT)
    with pytest.raises(InferenceAdmissionRefused):
        ledger.admit_inference(TEAM, "before", input_bound=5, maximum_output=5, context=actor)
    with pytest.raises(BudgetExceeded):
        ledger.begin_configuration(TEAM, "before", "main")

    assert synchronize(ledger, clock) == CREDIT
    ledger.admit_inference(TEAM, "tail", input_bound=5, maximum_output=5, context=actor)
    ledger.reconcile_inference("tail", input_tokens=3, output_tokens=2)
    ledger.begin_configuration(TEAM, "tail", "main")
    assert ledger.status(TEAM)["tokens_used"] == 5
    assert ledger.status(TEAM)["tokens_reserved"] == 0
    before = incidents(ledger)
    assert synchronize(ledger, clock) == CREDIT
    assert incidents(ledger) == before

    now.value = START + 3600 + CREDIT
    clock.heartbeat(now.value, stall_seconds=0, suspend_seconds=CREDIT)
    assert clock.remaining(now.value) == 0
    with pytest.raises(InferenceAdmissionRefused):
        ledger.admit_inference(TEAM, "late", input_bound=5, maximum_output=5, context=actor)
    with pytest.raises(BudgetExceeded):
        ledger.begin_configuration(TEAM, "late", "main")
    clock.end_segment(now.value, stall_seconds=0, suspend_seconds=CREDIT)
    ledger.stop(TEAM, ended_at=now.value)
    assert synchronize(ledger, clock) == CREDIT
    assert synchronize(ledger, clock) == CREDIT
    assert incidents(ledger) == before
    assert clock.segments[-1].charged_s == 3600


def test_fractional_overlap_is_clamped_and_only_new_credit_is_published(tmp_path):
    now, ledger, clock = pair(tmp_path)
    for elapsed, stall, suspend in ((5, 1.1, 0.75), (6, 2.2, 2.6), (6, 4, 4)):
        now.value = START + elapsed
        clock.heartbeat(now.value, stall_seconds=stall, suspend_seconds=suspend)
        synchronize(ledger, clock)
        before = incidents(ledger)
        synchronize(ledger, clock)
        assert incidents(ledger) == before
        assert math.fsum(row["credited_seconds"] for row in before) == clock.open_segment.credited_s
    now.value = START + 7
    closed = clock.end_segment(now.value, stall_seconds=4, suspend_seconds=4)
    ledger.stop(TEAM, ended_at=now.value)
    synchronize(ledger, clock)
    before = incidents(ledger)
    synchronize(ledger, clock)
    assert incidents(ledger) == before
    assert math.fsum(row["credited_seconds"] for row in before) == closed.credited_s == 7
    assert ledger.status(TEAM)["active_seconds"] == 0


def test_lower_authoritative_final_stall_fails_without_rewriting_credit(tmp_path):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=5)
    synchronize(ledger, clock)
    before = incidents(ledger)
    clock.end_segment(now.value, stall_seconds=2)
    ledger.stop(TEAM, ended_at=now.value)
    with pytest.raises(ValueError):
        synchronize(ledger, clock)
    assert incidents(ledger) == before


def test_zero_credit_and_repeated_close_publication_issue_no_incidents(tmp_path):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=0)
    assert synchronize(ledger, clock) == 0
    clock.end_segment(now.value, stall_seconds=0)
    ledger.stop(TEAM, ended_at=now.value)
    assert synchronize(ledger, clock) == 0
    assert synchronize(ledger, clock) == 0
    assert incidents(ledger) == []


@pytest.mark.parametrize("value", [-1, 11, float("inf"), float("nan"), True])
def test_invalid_clock_credit_input_never_issues_credit(tmp_path, value):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    with pytest.raises(ClockError):
        clock.heartbeat(now.value, stall_seconds=value)
    assert incidents(ledger) == []


@pytest.mark.parametrize("closed", [False, True])
def test_foreign_ledger_epoch_cannot_receive_clock_credit(tmp_path, closed):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=1)
    if closed:
        clock.end_segment(now.value, stall_seconds=1)
        ledger.stop(TEAM, ended_at=now.value - 1)
    else:
        with ledger.transaction() as db:
            db.execute("UPDATE teams SET running=running+1 WHERE team=?", (TEAM,))
    with pytest.raises(ValueError, match="actual research segment"):
        synchronize(ledger, clock)
    assert incidents(ledger) == []


@pytest.mark.parametrize(
    "field,value",
    [("team", "team-02"), ("round_id", "catchup"), ("budget_seconds", 3599), ("policy", None)],
)
def test_other_clock_identity_cannot_credit_current_research(tmp_path, field, value):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=1)
    if field == "policy":
        clock.policy = value
    else:
        arguments = dict(team=TEAM, round_id="research", budget_seconds=3600, policy=POLICY)
        arguments[field] = value
        clock = BudgetClock(tmp_path / "foreign-clock.json", **arguments)
    with pytest.raises(ValueError, match="current research clock"):
        synchronize(ledger, clock)
    assert incidents(ledger) == []


@pytest.mark.parametrize(
    "change",
    [
        "legacy",
        "gap",
        "foreign",
        "extra",
        "revision_zero",
        "revision_bool",
        "revision_future",
        "accepted_less",
        "accepted_nan",
        "through_bool",
        "through_nan",
    ],
)
def test_malformed_or_foreign_incident_is_not_accepted_clock_credit(tmp_path, change):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=1)
    synchronize(ledger, clock)
    before = incidents(ledger)[0]
    reason = json.loads(before["reason"])
    identity = before["id"]
    if change == "legacy":
        identity = SEGMENT
    elif change == "gap":
        identity = SEGMENT + ":clock-credit:1"
    elif change == "foreign":
        reason["source"] = "foreign clock"
    elif change == "extra":
        reason["unreviewed"] = 1
    elif change == "revision_zero":
        reason["clock_revision"] = 0
    elif change == "revision_bool":
        reason["clock_revision"] = True
    elif change == "revision_future":
        reason["clock_revision"] = clock.revision + 1
    elif change == "accepted_less":
        reason["accepted_credit"] = 0.5
    elif change == "accepted_nan":
        reason["accepted_credit"] = float("nan")
    elif change == "through_bool":
        reason["credited_through"] = True
    elif change == "through_nan":
        reason["credited_through"] = float("nan")
    with ledger.transaction() as db:
        db.execute(
            "UPDATE incidents SET id=?,reason=? WHERE id=?",
            (identity, json.dumps(reason), before["id"]),
        )
    malformed = incidents(ledger)
    with pytest.raises(ValueError):
        synchronize(ledger, clock)
    assert incidents(ledger) == malformed


@pytest.mark.parametrize("amount", [0, -1, 3601, float("inf")])
def test_recorded_invalid_credit_is_refused_without_any_additional_credit(tmp_path, amount):
    now, ledger, clock = pair(tmp_path)
    now.value += 10
    clock.heartbeat(now.value, stall_seconds=1)
    synchronize(ledger, clock)
    with ledger.transaction() as db:
        db.execute("UPDATE incidents SET credited_seconds=?", (amount,))
    before = incidents(ledger)
    with pytest.raises(ValueError, match="invalid recorded"):
        synchronize(ledger, clock)
    assert incidents(ledger) == before


@pytest.mark.parametrize("first_credit", [0.0, 0.1, 1.0])
def test_coordinator_keeps_one_engineer_through_the_fractional_accepted_deadline(
    tmp_path, monkeypatch, first_credit
):
    from crypto_trade.tournament.v9 import runtime, streams

    now, ledger, _ = pair(tmp_path)
    ledger.stop(TEAM)
    ledger.handoff(TEAM, "engineer", "synthetic phase transfer")
    ledger.take_handoff(TEAM)
    service = SimpleNamespace(root=tmp_path / "host", ledger=ledger)
    stage = tmp_path / "stage"
    public = stage / "clock"
    public.mkdir(parents=True)
    spec = SimpleNamespace(
        team=TEAM,
        stage=stage,
        binds=[SimpleNamespace(target=runtime.jail.JAIL_CLOCK, source=public)],
    )
    coordinator.atomic_json(
        service.root / "sessions" / (TEAM + ".json"),
        dict(
            team=TEAM,
            role="engineer",
            sessions={},
            resumed=[],
            attempts=0,
            status="prepared",
            message="synthetic foreground wait",
        ),
    )
    monkeypatch.setattr(
        coordinator, "time", SimpleNamespace(time=lambda: now.value, monotonic=lambda: now.value)
    )
    suspension = SimpleNamespace(value=0.0)

    class Meter:
        def __init__(self, wall, monotonic):
            pass

        def reading_at(self, *args):
            return suspension.value

        def reading(self):
            return suspension.value

    monkeypatch.setattr(coordinator, "SuspendMeter", Meter)
    requests, controls, tail_guards = [], [], []
    thread = runtime.new_session_id()
    deadline = START + 3600 + CREDIT

    class Handle:
        monitor = SimpleNamespace(init_ok=True, stall=streams.StallTracker())
        ended = None
        ended_monotonic = None

        def events(self, **kwargs):
            yield dict(type="system", subtype="init", session_id=thread)
            suspension.value = first_credit
            now.value = START + 3598
            yield None
            suspension.value = CREDIT
            now.value = START + 3600
            yield None
            # The preceding actual heartbeat must update both public and ledger guards.
            actor = ledger.inference_context(TEAM, "engineer")
            ledger.admit_inference(TEAM, "tail", input_bound=5, maximum_output=5, context=actor)
            ledger.reconcile_inference("tail", input_tokens=3, output_tokens=2)
            ledger.begin_configuration(TEAM, "tail", "main")
            budget = json.loads((public / "budget.json").read_text())
            assert budget["remaining_seconds"] > 0
            tail_guards.append(now.value)
            now.value = START + 3600.25
            yield None
            assert not controls
            now.value = deadline
            yield None

        def send_prompt(self, message):
            assert not controls

        def interrupt(self):
            assert now.value == deadline
            controls.append("interrupt")

        def terminate(self, **kwargs):
            assert now.value == deadline
            self.ended = self.ended_monotonic = now.value
            controls.append("terminate")

        def wait(self, **kwargs):
            return 0

        def receipt(self):
            return streams.SessionReceipt(0, "success", START, self.ended, 0, (), (), 0, True)

        def kill(self):
            raise AssertionError("a credited tail must not enter recovery")

    def launch(request, *args, **kwargs):
        requests.append(request)
        return Handle()

    runner = coordinator.ResearchCoordinator(
        service,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        launch=launch,
    )
    result = runner.run_team(spec)
    assert result["status"] == "no_completed_main"
    assert len(requests) == 1 and requests[0].role == "engineer"
    assert tail_guards == [START + 3600]
    assert controls == ["interrupt", "terminate"]
    accepted = BudgetClock.load(stage / "clock-state.json")
    assert len(accepted.segments) == 1 and accepted.open_segment is None
    assert accepted.segments[0].charged_s == 3600
    assert accepted.segments[0].credited_s == CREDIT
    assert accepted.remaining(now.value) == 0
    assert math.fsum(row["credited_seconds"] for row in incidents(ledger)) == CREDIT
    held = ledger.status(TEAM)
    assert held["tokens_used"] == 5 and held["tokens_reserved"] == 0 and not held["running"]
    with pytest.raises(BudgetExceeded):
        ledger.begin_configuration(TEAM, "after-deadline", "main")
    with pytest.raises(BudgetExceeded):
        ledger.inference_context(TEAM, "engineer")
