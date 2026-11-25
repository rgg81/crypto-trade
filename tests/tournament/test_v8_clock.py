"""The budget clock is the account of each team's research time.

Teams are never eliminated for the organizer's failures, so every second the clock credits must be
exact and auditable. Charged time is wall time minus stalls, counted only while a segment is open.
Credits restore time lost to infrastructure and never exceed it, and no time is credited twice.
The deadline the team is shown never moves earlier and stops once the budget is spent, and the
kill grace is never charged. The team-visible budget.json is the schema the kit reads exactly, and
a stale one is refused. Every write is atomic, so a crash at any instant leaves a whole account.
Every ``now`` is injected, so no test sleeps.

The tests named after the review's probes P1-P11 pin each finding of review round 1.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
import math
import os
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import clock
from crypto_trade.tournament.v8.clock import BudgetClock, ClockError, Credit, Segment
from crypto_trade.tournament.v8.policy import POLICY

T0 = dt.datetime(2026, 10, 4, 8, 0, tzinfo=dt.UTC).timestamp()
HOUR = 3600.0
BUDGET = POLICY.budget.research_hours_per_round * HOUR
BONUS = POLICY.budget.organizer_bug_credit_minutes * 60.0
GRACE = float(POLICY.budget.kill_grace_seconds)
MAX_AGE = float(POLICY.budget.public_max_age_seconds)
TEAM = "team-07"
ROUND = "R1"


def _clock(tmp_path: Path, *, budget: float = BUDGET, round_id: str = ROUND) -> BudgetClock:
    """The same path every time, so a second call reopens the first clock's file."""

    return BudgetClock(
        tmp_path / "organizer" / "clock.json", team=TEAM, round_id=round_id, budget_seconds=budget
    )


def _public_path(tmp_path: Path) -> Path:
    return tmp_path / "stage" / "clock" / clock.PUBLIC_NAME


def _wall(segment: Segment) -> float:
    assert segment.ended is not None
    return max(0.0, segment.ended - segment.started)


def _temporaries(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.endswith(".tmp"))


def _eio(directory: Path) -> None:
    raise OSError(5, "Input/output error")


# --- charged and credited arithmetic ---------------------------------------------------------


def test_three_segments_charge_wall_minus_stall_and_credit_the_stall(tmp_path):
    c = _clock(tmp_path)

    c.start_segment("s1", T0)
    one = c.end_segment(T0 + HOUR, stall_seconds=120.0)
    assert one == Segment(
        segment_id="s1",
        started=T0,
        ended=T0 + HOUR,
        charged_s=3480.0,
        credited_s=120.0,
        cause=clock.RATE_LIMIT,
        stall_s=120.0,
        overrun_s=0.0,
        deadline=T0 + 120 + BUDGET,
        grace_excess_s=0.0,
    )
    # Between segments the clock is stopped: a probe or a 10-minute gap costs nothing.
    assert c.remaining(T0 + HOUR) == c.remaining(T0 + HOUR + 600) == BUDGET - 3480

    c.start_segment("s2", T0 + HOUR + 600)
    two = c.end_segment(T0 + 3 * HOUR + 600, stall_seconds=0.0)
    assert (two.charged_s, two.credited_s, two.cause) == (7200.0, 0.0, "")

    c.start_segment("s3", T0 + 4 * HOUR)
    c.heartbeat(T0 + 4 * HOUR + 600, stall_seconds=100.0)
    three = c.end_segment(T0 + 4.5 * HOUR, stall_seconds=300.5)
    assert (three.charged_s, three.credited_s, three.stall_s) == (1499.5, 300.5, 300.5)
    assert three.deadline == T0 + 4 * HOUR + 300.5 + BUDGET - 3480 - 7200

    assert c.segments == (one, two, three)
    assert c.open_segment is None
    assert c.credits == ()
    assert c.remaining(T0 + 10 * HOUR) == BUDGET - 3480 - 7200 - 1499.5 == 9420.5
    for segment in c.segments:
        assert segment.charged_s + segment.credited_s + segment.overrun_s == _wall(segment)


def test_remaining_and_deadline_follow_the_stall_during_a_segment(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    assert c.deadline(T0) == T0 + BUDGET
    assert c.remaining(T0 + 600) == BUDGET - 600

    c.heartbeat(T0 + 900, stall_seconds=120.0)  # a rate-limit stall pushes the deadline back
    assert c.remaining(T0 + 900) == BUDGET - 780
    assert c.deadline(T0 + 900) == T0 + 120 + BUDGET
    for now in (T0 + 900, T0 + 1800, T0 + 5 * HOUR):
        assert c.deadline(now) == now + c.remaining(now)
    assert c.open_segment == Segment(
        "s1", T0, None, 0.0, 120.0, clock.RATE_LIMIT, 120.0, 0.0, T0 + 120 + BUDGET, 0.0
    )

    # The receipt's final stall decides the charge, even below a heartbeat's estimate (an event
    # still queued when the heartbeat ran is stamped with its true arrival time).
    segment = c.end_segment(T0 + 1000, stall_seconds=90.0)
    assert (segment.charged_s, segment.credited_s) == (910.0, 90.0)
    # Stopped between segments: the deadline is where it would fall if a segment started now.
    assert c.remaining(T0 + 5 * HOUR) == BUDGET - 910
    assert c.deadline(T0 + 5 * HOUR) == T0 + 5 * HOUR + BUDGET - 910


def test_remaining_never_goes_negative_and_the_overrun_is_not_a_debt(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    assert c.remaining(T0 + HOUR) == 0.0
    assert c.remaining(T0 + HOUR + 100) == 0.0
    # Once the budget is spent the deadline stays where it was; it does not follow ``now``.
    assert c.deadline(T0 + HOUR + 100) == T0 + HOUR

    # The runner stops the session up to kill_grace_seconds after the deadline.
    killed = T0 + HOUR + GRACE
    segment = c.end_segment(killed, stall_seconds=30.0)
    assert segment.charged_s == HOUR  # the whole budget, and no more
    assert segment.credited_s == 30.0
    assert segment.overrun_s == GRACE - 30.0
    assert (segment.deadline, segment.grace_excess_s) == (T0 + HOUR, 0.0)
    assert segment.charged_s + segment.credited_s + segment.overrun_s == _wall(segment)
    assert c.remaining(killed) == c.remaining(killed + 10 * HOUR) == 0.0

    with pytest.raises(ClockError, match="no budget left"):
        c.start_segment("s2", killed + 60)

    # A later organizer-bug credit is paid in full: the kill grace is not owed back out of it.
    c.credit(0.0, clock.ORGANIZER_BUG, now=killed + 30, ref="journal-1")
    assert c.remaining(killed + 60) == BONUS
    c.start_segment("s2", killed + 60)


def test_a_wall_clock_stepped_back_never_charges_negative_time(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    assert c.remaining(T0 - 30) == BUDGET
    segment = c.end_segment(T0 - 5, stall_seconds=0.0)
    assert segment.ended == T0  # never before the last heartbeat, which the start counts as
    assert (segment.charged_s, segment.credited_s, segment.overrun_s) == (0.0, 0.0, 0.0)
    assert c.remaining(T0) == BUDGET


# --- the deadline only moves later -----------------------------------------------------------


def test_p2_a_heartbeat_never_moves_the_deadline_earlier(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 900, stall_seconds=120.0)
    published = c.public_payload(T0 + 900)["deadline_utc"]
    assert published == "2026-10-04T14:02:00.000Z"
    c.heartbeat(T0 + 930, stall_seconds=90.0)  # a later reading below the last one
    assert c.public_payload(T0 + 930)["deadline_utc"] == published
    c.heartbeat(T0 + 500, stall_seconds=50.0)  # a stale reading, or a clock stepped back
    assert c.deadline(T0 + 940) == T0 + 120 + BUDGET
    assert c.open_segment.stall_s == 120.0

    # The receipt still decides the charge; the segment keeps the deadline the team was shown.
    segment = c.end_segment(T0 + 1000, stall_seconds=90.0)
    assert (segment.charged_s, segment.stall_s) == (910.0, 90.0)
    assert segment.deadline == T0 + 120 + BUDGET


def test_p3_a_stall_reported_after_the_budget_ran_out_never_moves_the_deadline(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    assert c.deadline(T0 + HOUR + 10) == T0 + HOUR  # found spent: the deadline stops here
    c.heartbeat(T0 + HOUR + 70, stall_seconds=50.0)  # a stall in the kill grace
    assert c.deadline(T0 + HOUR + 70) == T0 + HOUR  # so the kill point does not move either
    assert c.remaining(T0 + HOUR + 70) == 0.0
    assert c.open_segment.deadline == T0 + HOUR

    segment = c.end_segment(T0 + HOUR + GRACE, stall_seconds=50.0)
    assert segment.deadline == T0 + HOUR  # "the last receipt at or before it counts" is decidable
    assert (segment.charged_s, segment.credited_s, segment.overrun_s) == (HOUR, 50.0, GRACE - 50)
    assert _clock(tmp_path, budget=HOUR).segments[0].deadline == T0 + HOUR


def test_a_heartbeat_that_finds_the_budget_spent_fixes_the_deadline(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + HOUR + 5, stall_seconds=0.0)
    c.heartbeat(T0 + HOUR + 50, stall_seconds=100.0)  # more stall than time past the deadline
    assert c.deadline(T0 + HOUR + 50) == T0 + HOUR
    assert c.remaining(T0 + HOUR + 50) == 0.0  # spent stays spent until the segment closes
    assert _clock(tmp_path, budget=HOUR).open_segment.deadline == T0 + HOUR  # persisted


def test_a_stall_still_running_at_the_deadline_extends_it(tmp_path):
    # Freezing never cuts off a team that is stalled when its deadline comes: the heartbeat that
    # reports the stall, taken before the deadline is acted on, moves the deadline first.
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 3570, stall_seconds=0.0)
    c.heartbeat(T0 + 3600, stall_seconds=20.0)  # stalled since T0 + 3580
    assert (c.remaining(T0 + 3600), c.deadline(T0 + 3600)) == (20.0, T0 + 3620)
    c.heartbeat(T0 + 3630, stall_seconds=20.0)  # the stall ended at 3600; now 10 s past
    assert (c.remaining(T0 + 3700), c.deadline(T0 + 3700)) == (0.0, T0 + 3620)


def test_publishing_is_an_observation_too(tmp_path):
    # The runner's publish is what the team sees, so it fixes the deadline like any query.
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    assert c.public_payload(T0 + HOUR + 10)["deadline_utc"] == "2026-10-04T09:00:00.000Z"
    c.heartbeat(T0 + HOUR + 70, stall_seconds=50.0)
    assert c.deadline(T0 + HOUR + 70) == T0 + HOUR


def test_n1_peek_never_writes_so_a_status_reader_never_disturbs_the_runner(tmp_path):
    runner = _clock(tmp_path, budget=HOUR)
    runner.start_segment("s1", T0)
    runner.heartbeat(T0 + HOUR - 10, stall_seconds=0.0)
    assert runner.peek(T0 + 600) == runner.public_payload(T0 + 600)  # same view while running
    before, revision = runner.path.read_bytes(), runner.revision

    # A status tool reads in the kill grace, past the deadline, on an instance of its own.
    status = BudgetClock.load(runner.path)
    view = status.peek(T0 + HOUR + 60)
    assert list(view) == list(clock.PUBLIC_KEYS)
    assert (view["remaining_seconds"], view["deadline_utc"]) == (0.0, "2026-10-04T09:00:00.000Z")
    assert clock.PublicBudget.from_dict(view).expired(T0 + HOUR + 60)
    assert runner.peek(T0 + HOUR + 60) == view
    assert runner.path.read_bytes() == before and status.revision == revision  # nothing written

    # So the runner carries on, and its own heartbeat is still the one to find the budget spent:
    # with the 20 s stall it reports, the deadline stops at +3620, not where peek saw it.
    runner.heartbeat(T0 + HOUR + 65, stall_seconds=20.0)
    assert runner.deadline(T0 + HOUR + 65) == T0 + HOUR + 20
    assert runner.end_segment(T0 + HOUR + GRACE, stall_seconds=20.0).deadline == T0 + HOUR + 20


def test_n2_a_deadline_frozen_ahead_of_time_still_counts_down_to_itself(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    assert c.deadline(T0 + HOUR + 100) == T0 + HOUR  # a look-ahead observation freezes it
    # At the real time, the time before the frozen deadline is still there to use.
    assert c.remaining(T0 + 3010) == 590.0
    assert c.public_payload(T0 + 3010)["remaining_seconds"] == 590.0
    assert c.remaining(T0 + HOUR) == c.remaining(T0 + HOUR + 1) == 0.0
    c.heartbeat(T0 + 3100, stall_seconds=300.0)  # and a later stall no longer moves it
    assert (c.deadline(T0 + 3100), c.remaining(T0 + 3100)) == (T0 + HOUR, 500.0)


# --- credits never exceed the time lost, nor count it twice ----------------------------------


def test_a_stall_longer_than_its_segment_is_refused_and_changes_nothing(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    before = c.path.read_bytes()
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.end_segment(T0 + 60, stall_seconds=60.5)
    assert c.path.read_bytes() == before
    assert c.open_segment is not None and c.segments == ()

    # The same holds when the clock stepped back: there is no wall time for a stall to fill.
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.end_segment(T0 - 5, stall_seconds=1.0)


def test_float_dust_on_a_whole_segment_stall_is_clamped_not_refused(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    segment = c.end_segment(T0 + 60, stall_seconds=60.0 + 1e-9)
    assert (segment.charged_s, segment.credited_s, segment.stall_s) == (0.0, 60.0, 60.0)


def test_heartbeat_refuses_a_stall_longer_than_the_elapsed_time(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.heartbeat(T0 + 30, stall_seconds=31.0)
    assert c.open_segment.stall_s == 0.0


def test_p1_time_credited_inside_a_segment_cannot_be_credited_again(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.end_segment(T0 + HOUR, stall_seconds=120.0)  # the stall is already left uncharged
    c.start_segment("s2", T0 + 2 * HOUR, boot_id="boot-a")
    c.heartbeat(T0 + 2 * HOUR + 3000, stall_seconds=0.0)
    c.recover(T0 + 3 * HOUR, boot_id="boot-b")  # so is this 600 s reboot gap
    before = c.remaining(T0 + 4 * HOUR)
    for cause, seconds, segment_id in (
        (clock.RATE_LIMIT, 120.0, "s1"),
        (clock.REBOOT, 600.0, "s2"),
        (clock.RESTART, 600.0, "s2"),
    ):
        with pytest.raises(ClockError, match="would count it twice"):
            c.credit(seconds, cause, now=T0 + 4 * HOUR, ref=f"j-{cause}", segment_id=segment_id)
    assert c.credits == ()
    assert c.remaining(T0 + 4 * HOUR) == before


def test_a_credit_never_exceeds_the_charged_time_it_restores(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 1000, stall_seconds=0.0)
    c.start_segment("s2", T0 + 2000)
    c.end_segment(T0 + 2500, stall_seconds=0.0)
    now = T0 + 3000

    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(1500.5, clock.CRASH, now=now, ref="j-1")  # 1500 s were charged in all
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(500.5, clock.INIT_GATE, now=now, ref="j-2", segment_id="s2")  # s2 charged 500

    c.credit(400.0, clock.CRASH, now=now, ref="j-3", segment_id="s1")
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(600.5, clock.PROBE, now=now, ref="j-4", segment_id="s1")  # 600 s left in s1
    c.credit(600.0, clock.PROBE, now=now, ref="j-5", segment_id="s1")
    c.credit(500.0, clock.CRASH, now=now, ref="j-6")
    assert c.remaining(now) == BUDGET
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(0.5, clock.CRASH, now=now, ref="j-7")  # nothing charged is left uncredited

    with pytest.raises(ClockError, match="no closed segment"):
        c.credit(1.0, clock.CRASH, now=now, ref="j-8", segment_id="s9")
    with pytest.raises(ClockError, match="negative"):
        c.credit(-1.0, clock.CRASH, now=now, ref="j-9")


def test_a_credit_needs_charged_time_and_cannot_name_an_open_segment(tmp_path):
    c = _clock(tmp_path)
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(1.0, clock.PROBE, now=T0, ref="j-1")  # nothing has been charged yet
    c.start_segment("s1", T0)
    with pytest.raises(ClockError, match="still open"):
        c.credit(1.0, clock.CRASH, now=T0 + 10, ref="j-2", segment_id="s1")


def test_a_segment_refused_at_its_init_gate_is_credited_in_full(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    segment = c.end_segment(T0 + 90, stall_seconds=0.0)
    credit = c.credit(segment.charged_s, clock.INIT_GATE, now=T0 + 95, ref="j-1", segment_id="s1")
    assert credit == Credit(
        seconds=90.0, cause=clock.INIT_GATE, ref="j-1", granted=T0 + 95, segment_id="s1"
    )
    assert c.remaining(T0 + 100) == BUDGET


def test_an_organizer_bug_is_credited_the_loss_plus_the_policy_bonus(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 2 * HOUR, stall_seconds=0.0)
    credit = c.credit(1200.0, clock.ORGANIZER_BUG, now=T0 + 3 * HOUR, ref="journal-41")
    assert credit == Credit(1200.0, clock.ORGANIZER_BUG, "journal-41", T0 + 3 * HOUR, BONUS)
    assert credit.total_s == 1200.0 + BONUS
    assert c.remaining(T0 + 3 * HOUR) == BUDGET - 2 * HOUR + 1200.0 + BONUS
    # Only the loss is bounded by the time lost; the bonus is the policy's fixed allowance.
    with pytest.raises(ClockError, match="can never exceed the time lost"):
        c.credit(6000.5, clock.ORGANIZER_BUG, now=T0 + 3 * HOUR, ref="journal-42")


def test_a_credit_during_a_segment_moves_its_deadline(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 1000, stall_seconds=0.0)
    c.start_segment("s2", T0 + 2000)
    before = c.deadline(T0 + 2100)
    assert before == T0 + 2000 + BUDGET - 1000
    credit = c.credit(400.0, clock.CRASH, now=T0 + 2100, ref="j-1")  # restores time from s1
    assert credit.deferred_to is None  # s2's budget is not spent: the credit applies at once
    assert c.deadline(T0 + 2100) == before + 400


def test_credit_causes_are_a_closed_vocabulary(tmp_path):
    assert clock.SEGMENT_CAUSES == ("rate_limit", "suspend", "reboot", "restart")
    assert clock.CREDIT_CAUSES == ("probe", "init_gate", "crash", "organizer_bug")
    assert clock.CAUSES == clock.SEGMENT_CAUSES + clock.CREDIT_CAUSES
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 100, stall_seconds=0.0)
    with pytest.raises(ClockError, match="unknown credit cause"):
        c.credit(10.0, "crahs", now=T0 + 200, ref="j-1")
    assert c.credits == ()


def test_a_credit_ref_applies_once(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 1000, stall_seconds=0.0)
    first = c.credit(100.0, clock.CRASH, now=T0 + 1100, ref="journal-17")
    revision = c.revision
    # Replaying the journal after a restart cannot credit twice, whenever the replay runs.
    assert c.credit(100.0, clock.CRASH, now=T0 + 1200, ref="journal-17") == first
    assert _clock(tmp_path).credit(100.0, clock.CRASH, now=T0 + 1300, ref="journal-17") == first
    assert c.credits == (first,) and c.revision == revision
    with pytest.raises(ClockError, match="'journal-17' was already applied"):
        c.credit(200.0, clock.CRASH, now=T0 + 1400, ref="journal-17")
    with pytest.raises(ClockError, match="'journal-17' was already applied"):
        c.credit(100.0, clock.PROBE, now=T0 + 1400, ref="journal-17")


def test_p11_every_credit_needs_a_ref_so_one_bug_earns_one_bonus(tmp_path):
    c = _clock(tmp_path)
    with pytest.raises(TypeError, match="ref"):
        c.credit(0.0, clock.ORGANIZER_BUG, now=T0)  # type: ignore[call-arg]
    with pytest.raises(ClockError, match="ref"):
        c.credit(0.0, clock.ORGANIZER_BUG, now=T0, ref=None)  # type: ignore[arg-type]
    for _ in range(3):  # the same bug, journaled once and replayed twice
        c.credit(0.0, clock.ORGANIZER_BUG, now=T0, ref="bug-7")
    assert c.remaining(T0) == BUDGET + BONUS
    assert [credit.ref for credit in c.credits] == ["bug-7"]


# --- the kill grace is never charged -----------------------------------------------------------


@pytest.mark.parametrize("order", ["end then credit", "credit then end"])
def test_p4_a_credit_landing_in_the_kill_grace_never_pays_for_the_grace(tmp_path, order):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    killed = T0 + HOUR + GRACE + 2  # killed at the deadline plus the grace, reaped 2 s later
    if order == "end then credit":
        segment = c.end_segment(killed, stall_seconds=0.0)
        credit = c.credit(0.0, clock.ORGANIZER_BUG, now=killed + 1, ref="bug-1")
        assert credit.deferred_to is None
    else:
        credit = c.credit(0.0, clock.ORGANIZER_BUG, now=killed - 1, ref="bug-1")
        # Granted while the budget is spent: it waits for the segment to close.
        assert credit.deferred_to == "s1"
        assert (c.remaining(killed - 1), c.deadline(killed - 1)) == (0.0, T0 + HOUR)
        segment = c.end_segment(killed, stall_seconds=0.0)
    assert (segment.charged_s, segment.overrun_s, segment.deadline) == (HOUR, GRACE + 2, T0 + HOUR)
    assert c.remaining(killed + 5) == BONUS  # the same balance in both orders


def test_a_deferred_credit_counts_once_a_recovered_segment_closes(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + HOUR + 30, stall_seconds=0.0)  # spent: the deadline stops at T0 + HOUR
    credit = c.credit(0.0, clock.ORGANIZER_BUG, now=T0 + HOUR + 40, ref="bug-1")
    assert credit.deferred_to == "s1"
    assert c.remaining(T0 + HOUR + 40) == 0.0
    again = _clock(tmp_path, budget=HOUR)
    segment = again.recover(T0 + HOUR + 500, boot_id="boot-b")
    assert (segment.charged_s, segment.overrun_s, segment.credited_s) == (HOUR, 30.0, 470.0)
    assert again.remaining(T0 + HOUR + 500) == BONUS


INCIDENT = float(POLICY.budget.grace_incident_seconds)


@pytest.mark.parametrize(
    ("past_the_grace", "incident"),
    [
        (0.0, False),  # killed on time
        (1.0, False),  # reaped a second late: normal latency, no incident
        (INCIDENT, False),  # exactly the threshold: still not an incident
        (INCIDENT + 0.5, True),  # beyond it: the kill failed
        (3 * HOUR, True),  # the kill failed for hours
    ],
)
def test_n4_an_overrun_past_the_kill_grace_is_an_incident_only_beyond_the_threshold(
    tmp_path, past_the_grace, incident
):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    segment = c.end_segment(T0 + HOUR + GRACE + past_the_grace, stall_seconds=0.0)
    assert segment.charged_s == HOUR
    assert (segment.overrun_s, segment.grace_excess_s) == (GRACE + past_the_grace, past_the_grace)
    assert segment.grace_incident is incident
    assert BudgetClock.load(c.path).segments == (segment,)  # persisted for the journal


# --- reboots and runner crashes --------------------------------------------------------------


def test_a_boot_id_change_credits_the_gap_since_the_last_heartbeat(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=60.0)

    # The machine reboots. The restarted runner reopens the clock and closes the dead segment.
    again = _clock(tmp_path)
    assert again.open_segment.segment_id == "s1"
    segment = again.recover(T0 + 1500, boot_id="boot-b")
    assert segment == Segment(
        segment_id="s1",
        started=T0,
        ended=T0 + 1500,
        charged_s=540.0,  # heartbeat - start - stall
        credited_s=960.0,  # the stall, plus the 900 s since the last heartbeat
        cause="rate_limit+reboot",
        stall_s=60.0,
        overrun_s=0.0,
        deadline=T0 + 60 + BUDGET,
        grace_excess_s=0.0,
    )
    assert again.open_segment is None
    assert again.remaining(T0 + 2000) == BUDGET - 540
    assert _clock(tmp_path).segments == (segment,)


def test_a_runner_restart_on_the_same_boot_is_credited_as_a_restart(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=0.0)
    segment = _clock(tmp_path).recover(T0 + 630, boot_id="boot-a")
    assert (segment.charged_s, segment.credited_s, segment.cause) == (600.0, 30.0, clock.RESTART)


def test_a_segment_that_never_heartbeat_is_credited_whole(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    segment = _clock(tmp_path).recover(T0 + 300, boot_id="boot-b")
    assert (segment.charged_s, segment.credited_s, segment.cause) == (0.0, 300.0, clock.REBOOT)
    assert _clock(tmp_path).remaining(T0 + 400) == BUDGET


def test_the_boot_id_defaults_to_this_boot(tmp_path, monkeypatch):
    boot = {"id": "boot-1"}
    monkeypatch.setattr(clock, "current_boot_id", lambda path=clock.BOOT_ID_PATH: boot["id"])
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    assert c.recover(T0 + 60).cause == clock.RESTART  # same boot: the runner restarted
    c.start_segment("s2", T0 + 100)
    boot["id"] = "boot-2"
    assert c.recover(T0 + 160).cause == clock.REBOOT


def test_start_segment_records_the_kernel_boot_id(tmp_path):
    if not clock.BOOT_ID_PATH.exists():
        pytest.skip("no /proc boot id on this host")
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    body = json.loads(c.path.read_text(encoding="utf-8"))
    assert body["open"]["boot_id"] == clock.current_boot_id()


def test_a_reboot_after_the_deadline_credits_only_unspent_budget(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + HOUR + 60, stall_seconds=0.0)  # inside the kill grace
    segment = c.recover(T0 + 2 * HOUR, boot_id="boot-b")
    assert segment.charged_s == HOUR
    assert segment.overrun_s == 60.0
    assert segment.credited_s == HOUR - 60
    assert segment.deadline == T0 + HOUR
    assert c.remaining(T0 + 3 * HOUR) == 0.0


def test_a_heartbeat_never_moves_back_so_recovery_never_credits_live_time(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=0.0)
    c.heartbeat(T0 + 500, stall_seconds=0.0)  # a stale reading, or a clock stepped back
    segment = c.recover(T0 + 700, boot_id="boot-b")
    assert (segment.charged_s, segment.credited_s) == (600.0, 100.0)


def test_recovery_before_the_last_heartbeat_credits_nothing(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=0.0)
    segment = c.recover(T0 + 550, boot_id="boot-b")  # the wall clock stepped back since
    assert segment == Segment("s1", T0, T0 + 600, 600.0, 0.0, "", 0.0, 0.0, T0 + BUDGET, 0.0)


def test_p5_a_gap_or_stall_of_float_dust_is_charged_not_credited(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=0.0)
    segment = c.recover(T0 + 600 + 5e-7, boot_id="boot-b")  # half a microsecond later
    assert (segment.credited_s, segment.cause) == (0.0, "")
    assert segment.charged_s == _wall(segment)

    c.start_segment("s2", T0 + 1000, boot_id="boot-b")
    c.heartbeat(T0 + 1010, stall_seconds=5e-7)
    assert c.open_segment.stall_s == 0.0
    segment = c.end_segment(T0 + 1060, stall_seconds=5e-7)
    assert (segment.charged_s, segment.credited_s, segment.stall_s, segment.cause) == (
        60.0,
        0.0,
        0.0,
        "",
    )


def test_p10_an_end_before_the_last_heartbeat_closes_at_the_heartbeat(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=0.0)
    segment = c.end_segment(T0 + 550, stall_seconds=0.0)  # the session was seen alive at +600
    assert (segment.ended, segment.charged_s) == (T0 + 600, 600.0)

    d = _clock(tmp_path / "second")
    d.start_segment("s1", T0, boot_id="boot-a")
    d.heartbeat(T0 + 600, stall_seconds=100.0)
    segment = d.end_segment(T0 + 40, stall_seconds=100.0)  # a valid receipt after a step back
    assert (segment.ended, segment.charged_s, segment.credited_s) == (T0 + 600, 500.0, 100.0)


def test_recover_without_an_open_segment_does_nothing(tmp_path):
    c = _clock(tmp_path)
    revision = c.revision
    assert c.recover(T0, boot_id="boot-a") is None
    assert c.revision == revision


def test_current_boot_id_reads_the_kernel_file(tmp_path):
    path = tmp_path / "boot_id"
    path.write_text("0f6c2b7e-4d5a-4b8f-9c3d-2e1f0a9b8c7d\n", encoding="ascii")
    assert clock.current_boot_id(path) == "0f6c2b7e-4d5a-4b8f-9c3d-2e1f0a9b8c7d"
    path.write_text("\n", encoding="ascii")
    with pytest.raises(ClockError, match="boot id"):
        clock.current_boot_id(path)
    with pytest.raises(ClockError, match="boot id"):
        clock.current_boot_id(tmp_path / "absent")
    if clock.BOOT_ID_PATH.exists():
        assert clock.current_boot_id() == clock.current_boot_id()


_KILL_SCRIPT = textwrap.dedent(
    """
    import os
    import sys

    from crypto_trade.tournament.v8.clock import BudgetClock

    clock = BudgetClock.load(sys.argv[1])
    clock.end_segment(float(sys.argv[2]), stall_seconds=30.0)
    os._exit(9)  # killed after the state write, before budget.json is republished
    """
)


def test_p6_a_kill_between_the_state_write_and_the_publish(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=30.0)
    c.write_public(public, T0 + 600)

    done = subprocess.run(
        [sys.executable, "-c", _KILL_SCRIPT, str(c.path), repr(T0 + 700)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 9, done.stderr

    again = BudgetClock.load(c.path)
    summary = [(s.segment_id, s.charged_s, s.credited_s, s.cause) for s in again.segments]
    assert summary == [("s1", 670.0, 30.0, clock.RATE_LIMIT)]  # closed once, nothing lost
    assert again.recover(T0 + 800, boot_id="boot-a") is None  # and never closed twice
    # The file left behind still shows the dead segment's deadline, and the kit stops trusting
    # it once it is older than the policy allows.
    assert clock.read_public(public, now=T0 + 700).deadline_utc is not None
    with pytest.raises(clock.StaleBudgetError):
        clock.read_public(public, now=T0 + 600 + MAX_AGE + 1)
    again.write_public(public, T0 + 800)
    budget = clock.read_public(public, now=T0 + 800)
    assert (budget.deadline_utc, budget.revision) == (None, again.revision)


# --- inputs ----------------------------------------------------------------------------------


def test_segment_lifecycle_refusals(tmp_path):
    c = _clock(tmp_path)
    with pytest.raises(ClockError, match="no segment is open"):
        c.end_segment(T0, stall_seconds=0.0)
    with pytest.raises(ClockError, match="no segment is open"):
        c.heartbeat(T0, stall_seconds=0.0)
    c.start_segment("s1", T0)
    with pytest.raises(ClockError, match="still open"):
        c.start_segment("s2", T0 + 1)
    c.end_segment(T0 + 10, stall_seconds=0.0)
    with pytest.raises(ClockError, match="already used"):
        c.start_segment("s1", T0 + 30)
    with pytest.raises(ClockError, match="segment_id"):
        c.start_segment(" s2", T0 + 30)
    with pytest.raises(ClockError, match="boot_id"):
        c.start_segment("s2", T0 + 30, boot_id="")


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True, "1", None, 10**400])
def test_non_finite_and_non_numeric_inputs_are_refused(tmp_path, bad):
    c = _clock(tmp_path)
    with pytest.raises(ClockError):
        c.start_segment("s1", bad)
    with pytest.raises(ClockError):
        c.remaining(bad)
    with pytest.raises(ClockError):
        c.deadline(bad)
    c.start_segment("s1", T0)
    with pytest.raises(ClockError):
        c.heartbeat(T0 + 1, stall_seconds=bad)
    with pytest.raises(ClockError):
        c.end_segment(T0 + 1, stall_seconds=bad)
    c.end_segment(T0 + 100, stall_seconds=0.0)
    with pytest.raises(ClockError):
        c.credit(bad, clock.CRASH, now=T0 + 200, ref="j-1")
    with pytest.raises(ClockError):
        c.credit(1.0, clock.CRASH, now=bad, ref="j-2")
    with pytest.raises(ClockError):
        BudgetClock(tmp_path / "other.json", team=TEAM, round_id=ROUND, budget_seconds=bad)
    # Nothing that failed reached the file, which is strict JSON throughout.
    json.loads(c.path.read_text(encoding="utf-8"), parse_constant=pytest.fail)


def test_now_must_be_wall_clock_epoch_seconds(tmp_path):
    c = _clock(tmp_path)
    with pytest.raises(ClockError, match=r"time\.time"):
        c.start_segment("s1", 12_345.0)  # a time.monotonic() reading: seconds since boot
    with pytest.raises(ClockError, match=r"time\.time"):
        c.start_segment("s1", T0 * 1e9)  # a time.time_ns() reading
    with pytest.raises(ClockError, match=r"time\.time"):
        c.remaining(1_000.0)
    with pytest.raises(ClockError, match=r"time\.time"):
        c.credit(0.0, clock.ORGANIZER_BUG, now=12_345.0, ref="j-1")


@pytest.mark.parametrize("budget", [0.0, -1.0])
def test_the_budget_must_be_positive(tmp_path, budget):
    with pytest.raises(ClockError, match="budget_seconds"):
        _clock(tmp_path, budget=budget)


def test_a_round_id_that_names_the_team_is_refused(tmp_path):
    # budget.json publishes the round inside the team's stage, which never names the team.
    with pytest.raises(ClockError, match="names the team"):
        _clock(tmp_path, round_id=f"{TEAM}-R1")


# --- warnings --------------------------------------------------------------------------------


@pytest.mark.parametrize("minutes", POLICY.budget.warning_minutes)
def test_warnings_flip_at_each_threshold(tmp_path, minutes):
    c = _clock(tmp_path, budget=2 * HOUR)
    c.start_segment("s1", T0)
    flip = T0 + 2 * HOUR - minutes * 60  # the instant exactly ``minutes`` are left
    assert c.remaining(flip) == minutes * 60
    assert c.warnings(flip - 0.5)[str(minutes)] is False
    reached = c.warnings(flip)
    assert reached == {str(m): m >= minutes for m in POLICY.budget.warning_minutes}
    assert c.public_payload(flip)["warnings"] == reached


def test_warning_keys_are_the_kit_schema(tmp_path):
    c = _clock(tmp_path)
    assert c.warnings(T0) == {"60": False, "30": False, "15": False, "5": False}
    c.start_segment("s1", T0)
    assert c.warnings(T0 + BUDGET) == {"60": True, "30": True, "15": True, "5": True}
    assert c.warnings(T0 + BUDGET + HOUR) == {"60": True, "30": True, "15": True, "5": True}


# --- budget.json -----------------------------------------------------------------------------


def test_budget_json_is_exactly_the_kit_schema(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.write_public(public, T0)
    assert json.loads(public.read_text(encoding="utf-8")) == {
        "schema": "top40-v8-budget-v2",
        "remaining_seconds": BUDGET,
        "deadline_utc": None,  # no segment open: the clock is stopped
        "warnings": {"60": False, "30": False, "15": False, "5": False},
        "round": ROUND,
        "written_utc": "2026-10-04T08:00:00.000Z",
        "revision": 1,
    }
    assert list(json.loads(public.read_text(encoding="utf-8"))) == list(clock.PUBLIC_KEYS)

    c.start_segment("s1", T0)
    c.write_public(public, T0 + 2 * HOUR)
    body = json.loads(public.read_text(encoding="utf-8"))
    assert body["remaining_seconds"] == BUDGET - 2 * HOUR
    assert body["deadline_utc"] == "2026-10-04T14:00:00.000Z"
    assert (body["written_utc"], body["revision"]) == ("2026-10-04T10:00:00.000Z", c.revision)

    c.end_segment(T0 + 2 * HOUR, stall_seconds=0.0)
    c.write_public(public, T0 + 3 * HOUR)
    assert json.loads(public.read_text(encoding="utf-8"))["deadline_utc"] is None

    text = public.read_text(encoding="utf-8")
    assert TEAM not in text  # the stage never names the team
    assert stat.S_IMODE(public.stat().st_mode) == 0o644
    assert _temporaries(public.parent) == []


def test_a_published_deadline_is_rounded_down_to_the_millisecond(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0 + 0.0009)
    c.heartbeat(T0 + 1, stall_seconds=0.0)
    assert c.public_payload(T0 + 1)["deadline_utc"] == "2026-10-04T14:00:00.000Z"
    assert clock.format_utc(T0 + 0.9999) == "2026-10-04T08:00:00.999Z"
    assert clock.format_utc(T0 + 0.9999, timespec="seconds") == "2026-10-04T08:00:00Z"
    assert clock.parse_utc("2026-10-04T08:00:00.999Z") == T0 + 0.999


def test_budget_json_round_trips_through_the_kit_reader(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 600, stall_seconds=90.0)
    public = _public_path(tmp_path)
    c.write_public(public, T0 + 600)

    budget = clock.read_public(public, now=T0 + 600)
    assert budget.to_dict() == json.loads(public.read_text(encoding="utf-8"))
    assert budget.to_dict() == c.public_payload(T0 + 600)
    assert clock.PublicBudget.from_dict(budget.to_dict()) == budget
    assert (budget.round_id, budget.revision) == (ROUND, c.revision)
    assert budget.remaining_seconds == BUDGET - 510
    assert budget.deadline_utc == "2026-10-04T14:01:30.000Z"
    assert budget.deadline == T0 + 90 + BUDGET
    assert (budget.written, budget.age(T0 + 630)) == (T0 + 600, 30.0)
    # The kit counts down from the deadline between two writes of the file, and a reading taken
    # before the write never shows more than the file says.
    assert budget.remaining_at(T0 + 600) == BUDGET - 510
    assert budget.remaining_at(T0 + 1600) == BUDGET - 1510
    assert budget.remaining_at(T0 + 500) == BUDGET - 510
    assert not budget.expired(budget.deadline - 0.001)
    assert budget.expired(budget.deadline)  # t8 submit refuses at <= 0
    assert budget.expired(budget.deadline + HOUR)


def test_i1_a_stale_budget_file_is_refused(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.start_segment("s1", T0)
    written = T0 + 600
    c.write_public(public, written)

    budget = clock.read_public(public, now=written + MAX_AGE)  # exactly the maximum age: fresh
    assert budget.age(written + MAX_AGE) == MAX_AGE
    assert not budget.stale(written + MAX_AGE)
    assert budget.stale(written + MAX_AGE + 0.001)
    with pytest.raises(clock.StaleBudgetError, match="stale"):
        clock.read_public(public, now=written + MAX_AGE + 0.001)
    # Dated further in the future than the same margin: the organizer's clock is not to be
    # trusted either.
    assert not budget.stale(written - MAX_AGE)
    assert budget.stale(written - MAX_AGE - 0.001)
    with pytest.raises(clock.StaleBudgetError, match="in the future"):
        clock.read_public(public, now=written - MAX_AGE - 1)
    assert issubclass(clock.StaleBudgetError, ClockError)  # t8 submit refuses on any ClockError


def test_i1_a_clock_stopped_file_goes_stale_too(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.write_public(public, T0)  # between segments: the deadline is null
    assert clock.read_public(public, now=T0 + MAX_AGE).deadline is None
    with pytest.raises(clock.StaleBudgetError):
        clock.read_public(public, now=T0 + MAX_AGE + 1)


def test_a_budget_read_between_segments_does_not_count_down(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.write_public(public, T0)
    budget = clock.read_public(public, now=T0)
    assert budget.deadline is None
    assert budget.remaining_at(T0 + 5 * HOUR) == BUDGET
    assert not budget.expired(T0 + 5 * HOUR)


def test_the_kit_budget_line(tmp_path):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    c.write_public(public, T0)
    assert (
        clock.read_public(public, now=T0 + 99).line(T0 + 99)
        == "[budget] 6h00m left (clock stopped: no session is running)"
    )

    c.start_segment("s1", T0)
    c.write_public(public, T0 + 2 * HOUR)
    budget = clock.read_public(public, now=T0 + 2 * HOUR)
    deadline = "deadline 2026-10-04T14:00:00Z"
    assert budget.line(T0 + 2 * HOUR) == f"[budget] 4h00m left ({deadline})"
    assert budget.line(T0 + 2 * HOUR + 750) == f"[budget] 3h47m left ({deadline})"
    for now in (T0 + BUDGET - 899, T0 + BUDGET - 899.5):  # rounded down, never up
        assert budget.line(now) == (
            f"[budget] 14m59s left ({deadline}) -- WARNING: 15 minutes or less left"
        )
    assert budget.line(T0 + BUDGET - 300) == (
        f"[budget] 5m00s left ({deadline}) -- WARNING: 5 minutes or less left"
    )
    assert budget.line(T0 + BUDGET) == f"[budget] time is up ({deadline})"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(21600.0, "6h00m"), (3600.0, "1h00m"), (3599.9, "59m59s"), (59.9, "0m59s"), (-5.0, "0m00s")],
)
def test_durations_are_rounded_down(seconds, text):
    assert clock.format_duration(seconds) == text


WRITTEN = T0 + BUDGET - 600  # 13:50Z, ten minutes before a 14:00Z deadline


def _valid_public() -> dict:
    return {
        "schema": "top40-v8-budget-v2",
        "remaining_seconds": 600.0,
        "deadline_utc": "2026-10-04T14:00:00.000Z",
        "warnings": {"60": True, "30": True, "15": True, "5": False},
        "round": ROUND,
        "written_utc": "2026-10-04T13:50:00.000Z",
        "revision": 3,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "top40-v8-budget-v1"},
        {"remaining_seconds": -1.0},
        {"remaining_seconds": "600"},
        {"remaining_seconds": True},
        {"deadline_utc": "2026-10-04T14:00:00+00:00"},
        {"deadline_utc": "tomorrow Z"},
        {"deadline_utc": 1_791_122_400.0},
        {"warnings": [60, 30, 15, 5]},
        {"round": ""},
        {"written_utc": "2026-10-04T13:50:00+00:00"},
        {"written_utc": None},
        {"revision": 0},
        {"revision": True},
        {"revision": "3"},
        {"team": TEAM},
    ],
)
def test_read_public_refuses_anything_but_the_schema(tmp_path, change):
    path = tmp_path / clock.PUBLIC_NAME
    assert clock.read_public(_write_json(path, _valid_public()), now=WRITTEN).revision == 3
    with pytest.raises(ClockError):
        clock.read_public(_write_json(path, {**_valid_public(), **change}), now=WRITTEN)
    with pytest.raises(ClockError):  # the parsed form is refused as such, freshness apart
        clock.PublicBudget.from_dict({**_valid_public(), **change})


def _write_json(path: Path, body: dict) -> Path:
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "flags",
    [
        {},
        {"7": True},
        {"60": True, "30": True, "15": True},
        {"60": True, "30": True, "15": True, "5": False, "1": False},
        {"60": True, "30": True, "15": True, "5": True},  # 600 s left: not yet 5 minutes
        {"60": False, "30": True, "15": True, "5": False},  # 600 s left: well past 60 minutes
        {"60": 1, "30": True, "15": True, "5": False},
    ],
)
def test_p9_read_public_pins_the_warnings_to_the_policy(tmp_path, flags):
    path = _write_json(tmp_path / clock.PUBLIC_NAME, {**_valid_public(), "warnings": flags})
    with pytest.raises(ClockError, match="warning"):
        clock.read_public(path, now=WRITTEN)


def test_read_public_refuses_a_missing_key_a_non_json_file_and_nan(tmp_path):
    path = tmp_path / clock.PUBLIC_NAME
    with pytest.raises(ClockError, match="no budget has been published"):
        clock.read_public(path, now=WRITTEN)
    body = _valid_public()
    del body["written_utc"]
    with pytest.raises(ClockError):
        clock.read_public(_write_json(path, body), now=WRITTEN)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ClockError):
        clock.read_public(path, now=WRITTEN)
    _write_json(path, {**_valid_public(), "remaining_seconds": math.nan})
    with pytest.raises(ClockError, match="not strict JSON"):  # refused by the parser itself
        clock.read_public(path, now=WRITTEN)
    assert clock.read_public(_write_json(path, _valid_public()), now=WRITTEN).remaining_seconds


def test_write_public_never_overwrites_the_state(tmp_path):
    c = _clock(tmp_path)
    before = c.path.read_bytes()
    with pytest.raises(ClockError, match="state"):
        c.write_public(c.path, T0)
    with pytest.raises(ClockError, match="state"):
        c.write_public(c.path.with_name(c.path.name + ".lock"), T0)
    assert c.path.read_bytes() == before


# --- the state file --------------------------------------------------------------------------


def test_state_round_trips_through_json(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 10, stall_seconds=2.0)
    c.end_segment(T0 + 100.5, stall_seconds=3.25)
    c.credit(50.0, clock.CRASH, now=T0 + 150, ref="journal-1", segment_id="s1")
    c.credit(0.0, clock.ORGANIZER_BUG, now=T0 + 160, ref="journal-2")
    c.start_segment("s2", T0 + 200, boot_id="boot-a")
    c.heartbeat(T0 + 260, stall_seconds=5.0)

    again = _clock(tmp_path)
    assert again.segments == c.segments
    assert again.credits == c.credits
    assert again.open_segment == c.open_segment
    assert again.revision == c.revision == 8
    for now in (T0 + 300, T0 + 5 * HOUR):
        assert again.remaining(now) == c.remaining(now)
        assert again.deadline(now) == c.deadline(now)
    # The recovery data travel too.
    assert again.recover(T0 + 400, boot_id="boot-b").cause == "rate_limit+reboot"

    body = json.loads(c.path.read_text(encoding="utf-8"), parse_constant=pytest.fail)
    assert body["schema"] == clock.STATE_SCHEMA == "top40-v8-clock-v4"
    assert (body["team"], body["round"], body["budget_seconds"]) == (TEAM, ROUND, BUDGET)
    assert stat.S_IMODE(c.path.stat().st_mode) == 0o600


def test_segment_and_credit_dicts_round_trip(tmp_path):
    c = _clock(tmp_path, budget=HOUR)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 30, stall_seconds=7.5)
    assert Segment.from_dict(c.open_segment.to_dict()) == c.open_segment
    open_view = c.open_segment.to_dict()
    for change in (
        {"charged_s": 5.0},
        {"overrun_s": 5.0},
        {"cause": "rate_limit+reboot", "credited_s": 17.5},
    ):
        with pytest.raises(ClockError):  # an open segment has charged and lost nothing yet
            Segment.from_dict({**open_view, **change})
    c.end_segment(T0 + 100.25, stall_seconds=7.5)
    c.credit(10.0, clock.PROBE, now=T0 + 110, ref="journal-3", segment_id="s1")
    c.start_segment("s2", T0 + 200)
    c.credit(0.0, clock.ORGANIZER_BUG, now=T0 + 2 * HOUR, ref="journal-4")  # deferred
    c.end_segment(T0 + 2 * HOUR + 60, stall_seconds=0.0)
    for segment in c.segments:
        assert Segment.from_dict(json.loads(json.dumps(segment.to_dict()))) == segment
    for credit in c.credits:
        assert Credit.from_dict(json.loads(json.dumps(credit.to_dict()))) == credit
    assert [credit.deferred_to for credit in c.credits] == [None, "s2"]


def test_load_reads_identity_from_the_file(tmp_path):
    c = _clock(tmp_path, budget=1800.0, round_id="R2-thesis")
    c.start_segment("s1", T0)
    loaded = BudgetClock.load(c.path)
    assert (loaded.team, loaded.round_id, loaded.budget_seconds) == (TEAM, "R2-thesis", 1800.0)
    assert loaded.open_segment == c.open_segment
    with pytest.raises(ClockError, match="no clock"):
        BudgetClock.load(tmp_path / "absent.json")


@pytest.mark.parametrize(
    ("team", "round_id", "budget"),
    [("team-08", ROUND, BUDGET), (TEAM, "R2", BUDGET), (TEAM, ROUND, 1800.0)],
)
def test_reopening_with_another_team_round_or_budget_is_refused(tmp_path, team, round_id, budget):
    c = _clock(tmp_path)
    with pytest.raises(ClockError, match="belongs to"):
        BudgetClock(c.path, team=team, round_id=round_id, budget_seconds=budget)


def _open(segment_id: str, **changes) -> dict:
    record = {
        "segment_id": segment_id,
        "started": T0 + 4000,
        "heartbeat": T0 + 4010,
        "stall_s": 0.0,
        "suspend_s": 0.0,
        "boot_id": "boot-a",
        "exhausted_at": None,
    }
    return {**record, **changes}


def _tamper(body: dict, how: str) -> dict:
    first, credit = body["segments"][0], body["credits"][0]
    if how == "inflated charge":
        first["charged_s"] += 10.0
    elif how == "negative charge":
        first.update(charged_s=-10.0, overrun_s=990.0)
    elif how == "credit beyond charge":
        credit["seconds"] = 5000.0
    elif how == "credit beyond its segment's charge":
        credit["seconds"] = 1500.0  # s1 charged 980; the round charged 1980
    elif how == "credit beyond the round's charge":
        credit.update(seconds=2500.0, segment_id=None)
    elif how == "overdrawn":
        body["segments"][1].update(ended=T0 + 32_000, charged_s=30_000.0)  # beyond the budget
    elif how == "unknown cause":
        credit["cause"] = "crahs"
    elif how == "credit with an in-segment cause":
        credit["cause"] = clock.RATE_LIMIT
    elif how == "credit without a ref":
        credit["ref"] = None
    elif how == "credit without a time":
        credit["granted"] = None
    elif how == "bonus on a crash":
        credit["bonus_s"] = 60.0
    elif how == "credit for no segment":
        credit["segment_id"] = "s9"
    elif how == "credit deferred to no segment":
        credit["deferred_to"] = "s9"
    elif how == "credit waiting on a live segment":
        body["open"] = _open("s3")
        credit["deferred_to"] = "s3"
    elif how == "duplicate ref":
        body["credits"].append(dict(credit, seconds=1.0))
    elif how == "reused segment id":
        body["open"] = _open("s1")
    elif how == "stall beyond heartbeat":
        body["open"] = _open("s3", stall_s=20.0)
    elif how == "open segment without a boot id":
        body["open"] = _open("s3", boot_id=None)
    elif how == "open segment spent before it started":
        body["open"] = _open("s3", exhausted_at=T0 + 3990)
    elif how == "segment cause mismatch":
        first["cause"] = ""
    elif how == "non-canonical segment cause":
        first["cause"] = "rate_limit+rate_limit"
    elif how == "segment cause not a string":
        first["cause"] = 5
    elif how == "two lost causes":  # with a lost gap, so only the cause count is wrong
        first.update(cause="rate_limit+reboot+restart", credited_s=120.0, charged_s=880.0)
    elif how == "a stall of float dust":
        first.update(stall_s=5e-7, credited_s=5e-7, charged_s=1000.0 - 5e-7)
    elif how == "closed segment without a deadline":
        first["deadline"] = None
    elif how == "deadline before the start":
        first["deadline"] = T0 - 10
    elif how == "grace excess beyond the overrun":
        first["grace_excess_s"] = 5.0
    elif how == "grace incident without an excess":
        first["grace_incident"] = True
    elif how == "grace incident not a bool":
        first["grace_incident"] = 0  # falsy, so only the type check can refuse it
    elif how == "open segment in the closed list":
        # A record valid as an open segment, in the list of closed ones.
        first.update(ended=None, charged_s=0.0, credited_s=20.0, overrun_s=0.0)
        credit["segment_id"] = None
    elif how == "extra key":
        body["note"] = "hand edited"
    elif how == "schema":
        body["schema"] = "top40-v8-clock-v1"
    elif how == "revision":
        body["revision"] = True
    elif how == "nan budget":
        body["budget_seconds"] = math.nan
    else:
        raise AssertionError(how)
    return body


@pytest.mark.parametrize(
    "how",
    [
        "inflated charge",
        "negative charge",
        "credit beyond charge",
        "credit beyond its segment's charge",
        "credit beyond the round's charge",
        "overdrawn",
        "unknown cause",
        "credit with an in-segment cause",
        "credit without a ref",
        "credit without a time",
        "bonus on a crash",
        "credit for no segment",
        "credit deferred to no segment",
        "credit waiting on a live segment",
        "duplicate ref",
        "reused segment id",
        "stall beyond heartbeat",
        "open segment without a boot id",
        "open segment spent before it started",
        "segment cause mismatch",
        "non-canonical segment cause",
        "segment cause not a string",
        "two lost causes",
        "a stall of float dust",
        "closed segment without a deadline",
        "deadline before the start",
        "grace excess beyond the overrun",
        "grace incident without an excess",
        "grace incident not a bool",
        "open segment in the closed list",
        "extra key",
        "schema",
        "revision",
        "nan budget",
    ],
)
def test_a_tampered_state_file_is_refused(tmp_path, how):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.end_segment(T0 + 1000, stall_seconds=20.0)
    c.start_segment("s2", T0 + 2000, boot_id="boot-a")
    c.end_segment(T0 + 3000, stall_seconds=0.0)
    c.credit(100.0, clock.CRASH, now=T0 + 3500, ref="journal-5", segment_id="s1")
    assert BudgetClock.load(c.path).credits == c.credits  # untouched, it loads
    body = _tamper(json.loads(c.path.read_text(encoding="utf-8")), how)
    c.path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ClockError):
        BudgetClock.load(c.path)


@pytest.mark.parametrize(
    "broken",
    [
        "one segment twice",
        "negative charge",
        "wall time not split",
        "unknown credit cause",
        "negative open stall",
        "credit waiting on a live segment",
    ],
)
def test_a_state_that_breaks_an_invariant_is_never_written(tmp_path, broken):
    # Each case breaks one rule that no operation's own check would have stopped first.
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    segment = c.end_segment(T0 + 100, stall_seconds=0.0)
    before = c.path.read_bytes()
    live = clock._Open("s2", T0 + 200, T0 + 200, 0.0, "boot-a")
    changes = {
        "one segment twice": {"segments": (segment, segment)},
        "negative charge": {
            "segments": (dataclasses.replace(segment, charged_s=-1.0, overrun_s=101.0),)
        },
        "wall time not split": {"segments": (dataclasses.replace(segment, charged_s=50.0),)},
        "unknown credit cause": {"credits": (Credit(1.0, "crahs", "j-1", T0 + 150),)},
        "negative open stall": {"open": dataclasses.replace(live, stall_s=-1.0)},
        "credit waiting on a live segment": {
            "open": live,
            "credits": (Credit(0.0, clock.PROBE, "j-1", T0 + 250, deferred_to="s2"),),
        },
    }[broken]
    with pytest.raises(ClockError):
        c._commit(**changes)
    assert c.path.read_bytes() == before
    assert c.segments == (segment,) and c.credits == () and c.open_segment is None


def test_a_second_writer_cannot_overwrite_newer_charges(tmp_path):
    first = _clock(tmp_path)
    second = _clock(tmp_path)  # say, a second runner started by mistake
    first.start_segment("s1", T0)
    with pytest.raises(ClockError, match="another writer"):
        second.start_segment("s1", T0 + 5)
    assert second.open_segment is None
    assert _clock(tmp_path).open_segment.started == T0
    first.end_segment(T0 + 100, stall_seconds=0.0)  # the first writer carries on


@pytest.mark.parametrize("pause", ["before _commit", "inside _commit"])
def test_m1_p8_threads_sharing_one_clock_take_turns_and_lose_no_update(
    tmp_path, monkeypatch, pause
):
    # Thread B stops after building its change: either at the _commit boundary (the re-review's
    # probe_m1 interleaving) or inside it, after the proposed state is built (review probe P8).
    # Thread A credits meanwhile. The instance lock makes A wait for B, so both credits survive.
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 1000, stall_seconds=0.0)
    paused, release = threading.Event(), threading.Event()

    def stop_b() -> None:
        if threading.current_thread().name == "B" and not paused.is_set():
            paused.set()
            release.wait(30)

    if pause == "before _commit":
        real_commit = BudgetClock._commit

        def gated_commit(self, **changes):
            stop_b()
            return real_commit(self, **changes)

        monkeypatch.setattr(BudgetClock, "_commit", gated_commit)
    else:
        real_check = clock._check

        def gated_check(state):
            stop_b()
            return real_check(state)

        monkeypatch.setattr(clock, "_check", gated_check)
    errors: list[BaseException] = []

    def credit(ref: str, seconds: float) -> None:
        try:
            c.credit(seconds, clock.CRASH, now=T0 + 2000, ref=ref)
        except BaseException as error:  # noqa: BLE001 -- any outcome is the finding
            errors.append(error)

    thread_b = threading.Thread(target=credit, args=("b", 10.0), name="B")
    thread_b.start()
    assert paused.wait(30)
    thread_a = threading.Thread(target=credit, args=("a", 20.0), name="A")
    thread_a.start()
    thread_a.join(0.5)
    assert thread_a.is_alive()  # A waits: B holds the lock from the state it read to its write
    release.set()
    thread_b.join(30)
    thread_a.join(30)

    assert errors == []
    on_disk = BudgetClock.load(c.path).credits
    assert sorted(credit.ref for credit in on_disk) == ["a", "b"]
    assert c.credits == on_disk  # the object holds what the file holds


_RACE_SCRIPT = textwrap.dedent(
    """
    import sys

    from crypto_trade.tournament.v8.clock import BudgetClock, ClockError

    path, team, round_id, budget, now, worker, count = sys.argv[1:]


    def reopen():
        return BudgetClock(path, team=team, round_id=round_id, budget_seconds=float(budget))


    clock, applied, conflicts = reopen(), 0, 0
    for index in range(int(count)):
        while True:
            try:
                clock.credit(1.0, "crash", now=float(now), ref=f"{worker}-{index}")
            except ClockError as error:
                if "another writer" not in str(error):
                    raise
                conflicts += 1
                clock = reopen()  # the other runner wrote: carry on from its revision
            else:
                applied += 1
                break
    print(applied, conflicts)
    """
)


def test_two_runner_processes_on_one_clock_lose_no_credit(tmp_path):
    # Two separate processes, because the flock is what makes check-then-write atomic between
    # them; a test inside one process would pass without it.
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + HOUR, stall_seconds=0.0)
    count = 40
    argv = [str(c.path), TEAM, ROUND, repr(BUDGET), repr(T0 + 2 * HOUR)]
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", _RACE_SCRIPT, *argv, name, str(count)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for name in ("a", "b")
    ]
    applied = 0
    for worker in workers:
        out, err = worker.communicate(timeout=300)
        assert worker.returncode == 0, err
        applied += int(out.split()[0])
    credits = BudgetClock.load(c.path).credits
    assert applied == len(credits) == 2 * count
    assert {credit.ref for credit in credits} == {f"{w}-{i}" for w in "ab" for i in range(count)}


def test_a_deleted_state_file_is_not_silently_recreated(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.path.unlink()
    with pytest.raises(ClockError, match="disappeared"):
        c.end_segment(T0 + 100, stall_seconds=0.0)
    assert not c.path.exists()


# --- atomic writes ---------------------------------------------------------------------------


def test_a_failed_replace_leaves_the_old_state_on_disk_and_in_memory(tmp_path, monkeypatch):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    before = c.path.read_bytes()

    def no_space(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", no_space)
    with pytest.raises(OSError, match="No space left"):
        c.end_segment(T0 + 60, stall_seconds=0.0)
    monkeypatch.undo()

    assert c.path.read_bytes() == before
    assert c.open_segment.segment_id == "s1" and c.segments == ()
    assert _temporaries(c.path.parent) == []
    segment = c.end_segment(T0 + 60, stall_seconds=0.0)  # and the clock carries on
    assert _clock(tmp_path).segments == (segment,)


def test_p7_a_failed_directory_fsync_after_the_rename_reports_a_committed_change(
    tmp_path, monkeypatch
):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 1000, stall_seconds=0.0)
    monkeypatch.setattr(clock, "_fsync_directory", _eio)
    with pytest.raises(clock.DurabilityError, match="was committed") as raised:
        c.credit(100.0, clock.CRASH, now=T0 + 1100, ref="journal-9")
    monkeypatch.undo()
    assert not isinstance(raised.value, ClockError)  # nothing was refused
    assert raised.value.segment is None  # a credit's retry under its ref is enough

    # The object and the file agree, so the same object carries on, and a retry is a no-op.
    assert c.credits == BudgetClock.load(c.path).credits
    assert len(c.credits) == 1
    assert c.credit(100.0, clock.CRASH, now=T0 + 1200, ref="journal-9") == c.credits[0]
    c.credit(50.0, clock.PROBE, now=T0 + 1200, ref="journal-10")
    assert [credit.seconds for credit in BudgetClock.load(c.path).credits] == [100.0, 50.0]


@pytest.mark.parametrize("closing", ["end_segment", "recover"])
def test_n5_a_durability_error_from_closing_a_segment_carries_the_segment(
    tmp_path, monkeypatch, closing
):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 600, stall_seconds=30.0)
    monkeypatch.setattr(clock, "_fsync_directory", _eio)
    with pytest.raises(clock.DurabilityError, match="was committed") as raised:
        if closing == "end_segment":
            c.end_segment(T0 + 700, stall_seconds=30.0)
        else:
            c.recover(T0 + 700, boot_id="boot-b")
    monkeypatch.undo()

    # The segment was committed, so a retry finds nothing open; the error carries the record.
    segment = raised.value.segment
    assert segment is not None and segment.segment_id == "s1" and segment.ended == T0 + 700
    assert c.segments == BudgetClock.load(c.path).segments == (segment,)
    assert c.open_segment is None
    assert c.recover(T0 + 800, boot_id="boot-b") is None


def test_a_failed_directory_fsync_after_publishing_is_reported(tmp_path, monkeypatch):
    c = _clock(tmp_path)
    public = _public_path(tmp_path)
    monkeypatch.setattr(clock, "_fsync_directory", _eio)
    with pytest.raises(clock.DurabilityError, match="budget.json was committed"):
        c.write_public(public, T0)
    monkeypatch.undo()
    assert clock.read_public(public, now=T0).revision == c.revision  # published nonetheless


_CRASH_SCRIPT = textwrap.dedent(
    """
    import os
    import sys

    from crypto_trade.tournament.v8.clock import BudgetClock

    path, team, round_id, budget, now, crash_at = sys.argv[1:]
    clock = BudgetClock(path, team=team, round_id=round_id, budget_seconds=float(budget))
    real = getattr(os, crash_at)

    def crash(*args, **kwargs):
        os._exit(9)  # a power cut: no finally, no cleanup, no flush

    setattr(os, crash_at, crash)
    clock.end_segment(float(now), stall_seconds=0.0)
    """
)


@pytest.mark.parametrize("crash_at", ["fsync", "replace"])
def test_a_hard_crash_mid_write_keeps_the_previous_state(tmp_path, crash_at):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    before = c.path.read_bytes()

    argv = [str(c.path), TEAM, ROUND, repr(BUDGET), repr(T0 + 60), crash_at]
    done = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT, *argv], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 9, done.stderr

    # The crash left its temporary file behind, and the account untouched.
    assert c.path.read_bytes() == before
    assert len(_temporaries(c.path.parent)) == 1
    again = _clock(tmp_path)
    assert again.open_segment.segment_id == "s1"
    segment = again.end_segment(T0 + 60, stall_seconds=0.0)
    assert _clock(tmp_path).segments == (segment,)


def test_writes_fsync_the_file_then_replace_then_fsync_the_directory(tmp_path, monkeypatch):
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(descriptor):
        kind = "directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file"
        events.append(f"fsync {kind}")
        real_fsync(descriptor)

    def replace(source, target):
        events.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    expected = ["fsync file", "replace", "fsync directory"]

    c = _clock(tmp_path)  # creating the file
    assert events == expected
    events.clear()
    c.start_segment("s1", T0)
    assert events == expected
    events.clear()
    c.write_public(_public_path(tmp_path), T0)
    assert events == expected


def test_a_reader_never_sees_a_torn_budget_file(tmp_path, monkeypatch):
    # The property under test is the rename, not durability; skipping fsync keeps the test fast.
    monkeypatch.setattr(os, "fsync", lambda descriptor: None)
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    public = _public_path(tmp_path)
    c.write_public(public, T0)

    stop = threading.Event()
    reads: list[float] = []
    errors: list[BaseException] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                reads.append(clock.read_public(public, now=T0 + 30).remaining_seconds)
            except BaseException as error:  # noqa: BLE001 -- any failure is the finding
                errors.append(error)
                return

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        writes = 0
        while (len(reads) < 300 or writes < 300) and writes < 20_000 and not errors:
            writes += 1
            c.write_public(public, T0 + writes % 60)  # always fresh for the reader
    finally:
        stop.set()
        thread.join(timeout=60)
    assert errors == []
    assert len(reads) >= 300
    assert all(BUDGET - 60 <= value <= BUDGET for value in reads)


# --- self-containment ------------------------------------------------------------------------


def test_the_clock_imports_only_the_standard_library_and_the_policy():
    # The module ships in the team kit, which reads budget.json through it.
    tree = ast.parse(Path(clock.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    outside = {name for name in imported if name.split(".")[0] not in sys.stdlib_module_names}
    assert outside == {"crypto_trade.tournament.v8.policy"}


# --- the host's sleep (R-HOST-SUSPEND) -----------------------------------------------------------
#
# Live finding, rehearsal 7 (2026-10-13): Windows standby paused WSL's VM for 7.6 h some nine
# minutes into two 25-minute research segments. The clock charged both their whole budgets and the
# runner journaled "the kill failed". A sleep is credited as ``suspend``, never charged, never an
# overrun.

SLEEP = 7.6 * HOUR


def test_a_host_sleep_is_credited_not_charged(tmp_path):
    c = _clock(tmp_path, budget=1500.0)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 540, stall_seconds=0.0, suspend_seconds=0.0)
    c.heartbeat(T0 + 540 + SLEEP + 5, stall_seconds=0.0, suspend_seconds=SLEEP)
    assert c.remaining(T0 + 540 + SLEEP + 5) == pytest.approx(1500.0 - 545.0)
    assert c.deadline(T0 + 540 + SLEEP + 5) == pytest.approx(T0 + SLEEP + 1500.0)
    segment = c.end_segment(T0 + 600 + SLEEP, stall_seconds=0.0, suspend_seconds=SLEEP)
    assert segment.cause == clock.SUSPEND
    assert segment.suspend_s == pytest.approx(SLEEP)
    assert segment.credited_s == pytest.approx(SLEEP)
    assert segment.charged_s == pytest.approx(600.0)
    assert segment.overrun_s == 0.0 and not segment.grace_incident
    assert segment.deadline == pytest.approx(T0 + SLEEP + 1500.0)
    assert c.remaining(T0 + 700 + SLEEP) == pytest.approx(900.0)


def test_the_rehearsal_7_segment_is_charged_its_awake_time(tmp_path):
    """canary-03 s001 as it happened: opened 09:37:06, the VM paused 09:46:13, woke 17:21:44,
    the session killed at 17:21:48. Charged the nine awake minutes, not 25, and no incident."""

    started = 1791884226.4920776
    paused, woke, ended = started + 547.0, 1791912104.0, 1791912108.932943
    asleep = woke - paused
    c = _clock(tmp_path, budget=1500.0)
    c.start_segment("s001", started)
    c.heartbeat(paused - 7.0, stall_seconds=0.0, suspend_seconds=0.0)
    c.heartbeat(woke + 1.0, stall_seconds=0.0, suspend_seconds=asleep)
    segment = c.end_segment(ended, stall_seconds=0.0, suspend_seconds=asleep)
    assert segment.charged_s == pytest.approx(ended - started - asleep)
    assert segment.charged_s < 560.0
    assert segment.overrun_s == 0.0 and not segment.grace_incident


def test_a_sleep_after_the_budget_is_spent_is_no_overrun(tmp_path):
    c = _clock(tmp_path, budget=600.0)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 601, stall_seconds=0.0, suspend_seconds=0.0)  # spent: frozen at T0 + 600
    assert c.deadline(T0 + 601) == T0 + 600
    c.heartbeat(T0 + 601 + SLEEP, stall_seconds=0.0, suspend_seconds=SLEEP)
    assert c.deadline(T0 + 601 + SLEEP) == T0 + 600  # never moves once spent
    segment = c.end_segment(T0 + 640 + SLEEP, stall_seconds=0.0, suspend_seconds=SLEEP)
    assert segment.charged_s == pytest.approx(600.0)
    assert segment.suspend_s == pytest.approx(SLEEP)
    assert segment.overrun_s == pytest.approx(40.0)
    assert segment.grace_excess_s == 0.0 and not segment.grace_incident
    assert segment.deadline == T0 + 600


def test_an_overrun_past_the_grace_is_still_an_incident_beside_a_sleep(tmp_path):
    c = _clock(tmp_path, budget=600.0)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 601, stall_seconds=0.0)
    late = POLICY.budget.grace_incident_seconds * 3
    segment = c.end_segment(T0 + 600 + 3600 + GRACE + late, stall_seconds=0.0, suspend_seconds=3600)
    assert segment.grace_excess_s == pytest.approx(late)
    assert segment.grace_incident


def test_a_sleep_inside_a_stall_and_the_stall_never_exceed_the_wall_time(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 100, stall_seconds=60.0, suspend_seconds=50.0)  # 110 > 100 open: cut
    current = c.open_segment
    assert current.stall_s == pytest.approx(60.0)
    assert current.suspend_s == pytest.approx(40.0)
    assert current.credited_s == pytest.approx(100.0)
    assert current.cause == "rate_limit+suspend"
    # neither ever moves back, and what is cut later is cut to the room left
    c.heartbeat(T0 + 200, stall_seconds=10.0, suspend_seconds=10.0)
    assert (c.open_segment.stall_s, c.open_segment.suspend_s) == pytest.approx((60.0, 40.0))
    segment = c.end_segment(T0 + 300, stall_seconds=100.0, suspend_seconds=250.0)
    assert segment.stall_s + segment.suspend_s <= 300.0 + clock.SLACK_SECONDS
    assert segment.charged_s + segment.credited_s == pytest.approx(300.0)


@pytest.mark.parametrize("call", ["heartbeat", "end_segment"])
def test_a_sleep_longer_than_the_segment_is_refused(tmp_path, call):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    with pytest.raises(ClockError, match="suspension of"):
        getattr(c, call)(T0 + 100, stall_seconds=0.0, suspend_seconds=101.0)


def test_an_end_before_the_last_heartbeat_keeps_the_heartbeat_sleep(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 3600 + 30, stall_seconds=0.0, suspend_seconds=3600.0)
    segment = c.end_segment(T0 + 20, stall_seconds=0.0, suspend_seconds=0.0)
    assert segment.ended == T0 + 3630
    assert segment.suspend_s == pytest.approx(3600.0)
    assert segment.charged_s == pytest.approx(30.0)


def test_recover_keeps_the_sleep_the_last_heartbeat_saw(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0, boot_id="boot-a")
    c.heartbeat(T0 + 3700, stall_seconds=20.0, suspend_seconds=3600.0)
    segment = c.recover(T0 + 3800, boot_id="boot-a")
    assert segment.cause == "rate_limit+suspend+restart"
    assert (segment.stall_s, segment.suspend_s) == pytest.approx((20.0, 3600.0))
    assert segment.credited_s == pytest.approx(20.0 + 3600.0 + 100.0)
    assert segment.charged_s == pytest.approx(80.0)


def test_a_suspend_credit_after_the_fact_is_refused(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.end_segment(T0 + 600, stall_seconds=0.0)
    with pytest.raises(ClockError, match="credited inside its segment"):
        c.credit(60.0, clock.SUSPEND, now=T0 + 700, ref="r1", segment_id="s1")


def test_a_segment_record_and_its_sleep_cause_go_together(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    c.heartbeat(T0 + 900, stall_seconds=0.1, suspend_seconds=0.2 + 600)
    segment = c.end_segment(T0 + 1000, stall_seconds=0.1, suspend_seconds=0.2 + 600)
    body = json.loads(json.dumps(segment.to_dict()))
    assert Segment.from_dict(body) == segment  # three float parts still split exactly
    for change, why in (
        ({"cause": "rate_limit"}, "go together"),  # the sleep without its cause
        ({"cause": "rate_limit+suspend", "suspend_s": 0.0}, "go together"),  # cause, no sleep
        ({"cause": "suspend+rate_limit"}, "not canonical"),
        ({"suspend_s": -1.0}, "negative"),
        ({"suspend_s": 1e-9, "credited_s": 0.1 + 1e-9}, "float dust"),
        ({"cause": "rate_limit+suspend+reboot+restart"}, "at most one"),
    ):
        with pytest.raises(ClockError, match=why):
            Segment.from_dict({**body, **change})


def test_a_v3_clock_file_is_refused(tmp_path):
    c = _clock(tmp_path)
    c.start_segment("s1", T0)
    body = json.loads(c.path.read_text(encoding="utf-8"))
    body["schema"] = "top40-v8-clock-v3"
    del body["open"]["suspend_s"]
    c.path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ClockError, match="schema"):
        BudgetClock.load(c.path)


class _Clocks:
    """A wall and a monotonic clock for the meter: ``tick`` moves both, ``sleep`` the wall only,
    ``step`` the wall clock alone (a clock set), and ``preempt`` makes the next monotonic read
    land that much later, once."""

    def __init__(self):
        self.wall_now, self.mono_now, self._jump = T0, 1000.0, 0.0

    def wall(self) -> float:
        return self.wall_now

    def monotonic(self) -> float:
        value = self.mono_now
        if self._jump:
            self.mono_now += self._jump
            self.wall_now += self._jump
            self._jump = 0.0
        return value

    def tick(self, seconds: float) -> None:
        self.wall_now += seconds
        self.mono_now += seconds

    def sleep(self, seconds: float) -> None:
        self.wall_now += seconds

    def preempt(self, seconds: float) -> None:
        self._jump = seconds


def test_the_suspend_meter_reads_the_wall_clock_lead_gained():
    clocks = _Clocks()
    meter = clock.SuspendMeter(clocks.wall, clocks.monotonic)
    assert meter.reading() == 0.0
    clocks.tick(600.0)
    assert meter.reading() == 0.0  # awake time is no sleep
    clocks.sleep(SLEEP)
    assert meter.reading() == pytest.approx(SLEEP)
    clocks.tick(60.0)
    assert meter.reading() == pytest.approx(SLEEP)
    assert meter.reading_at(T0 + 600 + SLEEP + 60, 1000.0 + 660.0) == pytest.approx(SLEEP)
    assert meter.reading_at(T0 + 100, 1000.0 + 100) == 0.0


def test_the_suspend_meter_ignores_noise_and_steps_back():
    clocks = _Clocks()
    meter = clock.SuspendMeter(clocks.wall, clocks.monotonic)
    clocks.sleep(clock.SUSPEND_MIN_SECONDS)  # at the floor: noise or a sub-second step
    assert meter.reading() == 0.0
    clocks.sleep(0.5)  # past the floor, all of it counts
    assert meter.reading() == pytest.approx(clock.SUSPEND_MIN_SECONDS + 0.5)
    clocks.sleep(-30.0)  # the wall clock stepped back
    assert meter.reading() == 0.0


def test_the_suspend_meter_keeps_the_tightest_pair():
    """A preemption between the monotonic and the wall reads would look like a sleep of its
    length; the meter reads again and keeps the tightest pair."""

    clocks = _Clocks()
    meter = clock.SuspendMeter(clocks.wall, clocks.monotonic)
    clocks.preempt(5.0)
    assert meter.reading() == 0.0


def test_the_suspend_meter_refuses_a_monotonic_clock_that_goes_back():
    readings = iter([10.0, 5.0])
    with pytest.raises(ClockError, match="went back"):
        clock.SuspendMeter(lambda: T0, lambda: next(readings))


def test_the_suspend_meter_refuses_a_monotonic_reading_for_the_wall():
    with pytest.raises(ClockError, match="wall-clock epoch"):
        clock.SuspendMeter(lambda: 1000.0, lambda: 1000.0)
