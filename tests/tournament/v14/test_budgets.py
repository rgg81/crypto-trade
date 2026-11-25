from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v14.budgets import ResearchLedger
from crypto_trade.tournament.v14.service import OrganizerService
from crypto_trade.tournament.v14.synthetic import fixture_design


def plan(number):
    kinds = ["main", *(["robustness"] * 4), "ablation", "simple", "negative"]
    return dict(
        registration=digest(dict(registration=number)),
        configurations=[
            dict(identity=digest(dict(plan=number, index=index)), kind=kind)
            for index, kind in enumerate(kinds)
        ],
    )


def ledger(tmp_path):
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: 1000.0,
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)
    return instance, design


def complete(instance, specification, *, number=1):
    identity = instance.register_plan("team-01", number, specification)
    for entry in specification["configurations"]:
        ticket = instance.begin_configuration("team-01", number, entry["identity"], entry["kind"])
        if ticket["status"] == "begun":
            instance.finish_configuration(
                "team-01", number, entry["identity"], status="complete", result_sha256="c" * 64
            )
    instance.complete_plan("team-01", number, identity)


def test_pending_plan_is_scoped_to_its_round_and_can_be_released(tmp_path):
    """One refused evaluation must not refuse every later one.

    The pending-plan guard was not scoped by team or round, so a plan left pending by a failed
    evaluate made every later evaluate of every later round raise BudgetExceeded. That ended a
    full three-round series with no feedback and no identity.
    """
    instance, _ = ledger(tmp_path)
    instance.register_plan("team-01", 1, plan(0))

    # Within its own round the unfinished plan still protects preregistration.
    with pytest.raises(BudgetExceeded):
        instance.register_plan("team-01", 1, plan(1))

    # A later round must not be blocked by an earlier round's pending plan.
    instance.close_round("team-01", 1)
    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    instance.register_plan("team-01", 2, plan(1))

    # A failed evaluate releases its own plan so the participant can try again.
    instance.abandon_pending_plan("team-01", 2)
    instance.register_plan("team-01", 2, plan(2))


def test_all_diagnostics_are_reserved_inside_original_24_distinct_tickets(tmp_path):
    instance, _ = ledger(tmp_path)
    for number in range(3):
        complete(instance, plan(number))
    with pytest.raises(BudgetExceeded, match="original 24 tickets"):
        instance.register_plan("team-01", 1, plan(4))
    with instance.transaction() as db:
        assert db.execute("SELECT count(DISTINCT identity) FROM tickets").fetchone()[0] == 24


def test_completed_variant_can_become_main_using_original_ticket_bytes_count_and_clock(tmp_path):
    instance, _ = ledger(tmp_path)
    first = plan(0)
    complete(instance, first)
    clock = [1007.0]
    instance.now = lambda: clock[0]
    instance.reserve_inference(
        "team-01", 1, "original-request", input_bound=100, maximum_output=100
    )
    instance.settle_inference("original-request", input_tokens=40, output_tokens=10)
    promoted = first["configurations"][1]["identity"]
    with instance.transaction() as db:
        original = dict(
            db.execute("SELECT * FROM tickets WHERE identity=?", (promoted,)).fetchone()
        )
    before = instance.snapshot("team-01")
    second = dict(
        registration=digest(dict(registration="promoted")),
        configurations=[dict(entry) for entry in first["configurations"]],
    )
    second["configurations"][0]["kind"] = "robustness"
    second["configurations"][1]["kind"] = "main"
    identity = instance.register_plan("team-01", 1, second)
    cached = instance.begin_configuration("team-01", 1, promoted, "main")
    assert cached == original and cached["kind"] == "robustness"
    for entry in second["configurations"]:
        assert (
            instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])["status"]
            == "complete"
        )
    instance.complete_plan("team-01", 1, identity)
    instance.freeze_main("team-01", 1, promoted)
    assert instance.frozen_main("team-01", 1)["identity"] == promoted
    after = instance.snapshot("team-01")
    assert before["distinct_evaluation_identities"] == after["distinct_evaluation_identities"] == 8
    assert (
        before["reserved_distinct_configurations"] == after["reserved_distinct_configurations"] == 8
    )
    assert before["active_seconds"] == after["active_seconds"] == 7
    assert before["tokens_used"] == after["tokens_used"] == 50
    with instance.transaction() as db:
        assert (
            dict(db.execute("SELECT * FROM tickets WHERE identity=?", (promoted,)).fetchone())
            == original
        )
        assert [row[0] for row in db.execute("SELECT status FROM diagnostic_plans")] == [
            "complete",
            "complete",
        ]


def test_a_candidate_abandoned_in_a_closed_round_is_evaluable_again(tmp_path):
    """Closed-round work cannot be recovered, so it must not block the candidate forever.

    The anti-cherry-pick rule protects a single round from mixing partially measured evidence
    with fresh evidence. Past that round nothing can be recovered at all, and refusing the same
    source forever is what left round 3 of release f48cdacd with eight refusals and no
    assessment: a deadline-abandoned ticket in round 1 blocked every later round.
    """
    instance, _ = ledger(tmp_path)
    clock = [1000.0]
    instance.now = lambda: clock[0]
    first = plan(0)
    instance.register_plan("team-01", 1, first)
    original = first["configurations"][0]["identity"]
    instance.begin_configuration("team-01", 1, original, "main")
    clock[0] += 6000  # the genuine round deadline
    expired = BudgetExceeded("the original cumulative research deadline expired")
    expired.deadline_expired, expired.ticket_identity = True, original
    instance.finish_budget_attempt("team-01", 1, expired)
    instance.close_round("team-01", 1)

    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    again = plan(1)
    again["configurations"][0]["identity"] = original
    instance.register_plan("team-01", 2, again)
    assert instance.begin_configuration("team-01", 2, original, "main")["status"] == "begun"
    with instance.transaction() as db:
        assert db.execute("SELECT count(*) FROM diagnostic_plans").fetchone()[0] == 2


def test_unplanned_and_incomplete_research_never_get_free_feedback(tmp_path):
    instance, _ = ledger(tmp_path)
    specification = plan(0)
    identity = instance.register_plan("team-01", 1, specification)
    with pytest.raises(BudgetExceeded, match="no free evaluations"):
        instance.begin_configuration("team-01", 1, "d" * 64, "main")
    with pytest.raises(BudgetExceeded, match="all mandatory"):
        instance.complete_plan("team-01", 1, identity)
    with pytest.raises(BudgetExceeded, match="original diagnostic plan"):
        instance.register_plan("team-01", 1, plan(1))


def test_faults_preserve_original_ticket_and_block_private_retries(tmp_path):
    instance, _ = ledger(tmp_path)
    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    entry = specification["configurations"][0]
    instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])
    instance.finish_configuration("team-01", 1, entry["identity"], status="failed")
    with pytest.raises(BudgetExceeded, match="canonical recovery"):
        instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])
    with instance.transaction() as db:
        assert db.execute("SELECT status FROM tickets").fetchone()[0] == "failed"


def test_unknown_request_charge_is_retained_and_blocks_research_without_token_ceiling(tmp_path):
    instance, design = ledger(tmp_path)
    instance.reserve_inference("team-01", 1, "request-1", input_bound=100, maximum_output=200)
    instance.mark_unknown("request-1")
    with pytest.raises(BudgetExceeded, match="unknown usage"):
        instance.check_active("team-01", 1)
    with pytest.raises(PermissionError, match="canonical recovery"):
        instance.quarantine_inference("request-1", evidence={})
    assert design["research_budget"]["aggregate_token_ceiling"] is None
    with instance.transaction() as db:
        request = db.execute("SELECT * FROM requests WHERE id='request-1'").fetchone()
        assert request["status"] == "unknown" and request["used"] is None
        assert request["reserved"] == 300
    instance.settle_inference("request-1", input_tokens=99, output_tokens=150)
    instance.start("team-01", 1)
    instance.check_active("team-01", 1)


def test_same_design_ledger_reopens_without_resetting_request_or_ticket_history(tmp_path):
    instance, design = ledger(tmp_path)
    complete(instance, plan(0))
    instance.reserve_inference("team-01", 1, "request-1", input_bound=100, maximum_output=200)
    instance.settle_inference("request-1", input_tokens=90, output_tokens=110)
    instance.stop("team-01", 1)
    reopened = ResearchLedger(
        instance.root,
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: 1000.0,
    )
    with reopened.transaction() as db:
        assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 8
        assert db.execute("SELECT used FROM requests").fetchone()[0] == 200
    assert reopened.limits.configurations == 24


def test_cancellation_checks_every_deadline_but_throttles_durable_clock_io(monkeypatch):
    import crypto_trade.tournament.v14.service as service_module

    now, durable = [10.0], []
    monkeypatch.setattr(service_module.time, "monotonic", lambda: now[0])
    budget = SimpleNamespace(
        transaction=lambda: nullcontext(None),
        _row=lambda *_: {},
        _research=lambda *_: None,
        _seconds=lambda *_: 0.0,
        _round_seconds=lambda *_: 0.0,
        limits=SimpleNamespace(active_seconds=5.0, round_seconds=5.0),
        check_active=lambda *_: durable.append(now[0]),
    )
    host = object.__new__(OrganizerService)
    host.ledger = budget
    check = host._cancellation("team-01", 1)
    check(force=True)
    for _ in range(1000):
        now[0] = 10.1
        check()
    assert durable == [10.0]
    now[0] = 11.1
    check()
    assert durable == [10.0, 11.1]
    now[0] = 15.0
    with pytest.raises(BudgetExceeded, match="original cumulative research deadline"):
        check()


def test_snapshot_keeps_both_original_rounds_and_all_v14_comparison_tickets(tmp_path):
    instance, _ = ledger(tmp_path)
    assert instance.snapshot("team-01")["round_history"][1]["status"] == "not_run"
    complete(instance, plan(0))
    instance.close_round("team-01", 1)
    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    complete(instance, plan(1), number=2)
    instance.close_round("team-01", 2)
    summary = instance.snapshot("team-01")
    assert summary["schema"] == "top40-v14-search-summary-v1"
    assert [row["status"] for row in summary["round_history"]] == ["closed", "closed"]
    assert summary["category_ticket_counts"] == dict(
        main=2, robustness=8, ablation=2, simple=2, negative=2
    )
    assert summary["distinct_evaluation_identities"] == 16
    assert summary["status_counts"] == dict(complete=16)
    assert not summary["unresolved"] and summary["actual_total_tokens_known"]


def test_organizer_canary_snapshot_keeps_usage_and_original_round_denominator(tmp_path):
    design = fixture_design("a" * 64)
    instance = ResearchLedger(
        tmp_path / "canary",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        organizer_canary=True,
        now=lambda: 1000.0,
    )
    instance.start("canary-01", 1)
    instance.reserve_inference(
        "canary-01", 1, "original-canary", input_bound=100, maximum_output=200
    )
    instance.settle_inference("original-canary", input_tokens=90, output_tokens=110)
    instance.close_round("canary-01", 1)
    summary = instance.snapshot("canary-01")
    assert summary["rounds"] == 2 and summary["round_history"][1]["status"] == "not_run"
    assert summary["known_tokens_lower_bound"] == 200
    assert summary["maximum_unsettled_tokens"] == 0
    assert summary["round_history"][0]["requests"][0]["id"] == "original-canary"


def test_genuine_deadline_retains_failed_ticket_and_terminal_incomplete_plan(tmp_path):
    clock = [1000.0]
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock[0],
    )
    instance.start("team-01", 1)
    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    identity = specification["configurations"][0]["identity"]
    instance.begin_configuration("team-01", 1, identity, "main")
    clock[0] += 3600
    error = BudgetExceeded("the original cumulative research deadline expired")
    error.deadline_expired, error.ticket_identity = True, identity
    instance.finish_budget_attempt("team-01", 1, error)
    instance.close_round("team-01", 1)
    summary = instance.snapshot("team-01")
    assert summary["active_seconds"] == 3600
    assert summary["status_counts"] == dict(failed=1)
    assert summary["incomplete_budget_attempts"][0]["ticket"]["identity"] == identity
    with instance.transaction() as db:
        assert (
            db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == "incomplete_budget"
        )


def test_participant_reclaim_preserves_inflight_review_reservation(tmp_path):
    """A reviewer's admission must survive the participant relay's stale reclaim.

    The review reservation is made before the provider call and settled after it, while
    the participant keeps admitting its own inference. Reclaiming every non-settled row
    deleted the review admission mid-flight, so its settlement raised
    "missing admission or conflicting actual usage" and burned the round.
    """
    instance = ResearchLedger(
        tmp_path / "ledger", design=fixture_design("a" * 64), binding=dict(runtime="b" * 64),
        synthetic=True,
    )
    instance.start("team-01", 1)
    review = "v14-review-team-01-r1-economic-" + "a" * 64
    stale = "f" * 32
    instance.reserve_inference("team-01", 1, review, input_bound=275976, maximum_output=65536)
    instance.reserve_inference("team-01", 1, stale, input_bound=1000, maximum_output=100)
    with instance.transaction() as db:
        db.execute(
            "DELETE FROM requests WHERE team = ? AND round = ? AND status != 'settled'"
            " AND length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'",
            ("team-01", 1),
        )
    with instance.transaction() as db:
        survivors = {row[0] for row in db.execute("SELECT id FROM requests")}
    assert review in survivors and stale not in survivors
    instance.settle_inference(review, input_tokens=275976, output_tokens=22694)
    summary = instance.snapshot("team-01")
    assert summary["known_tokens_lower_bound"] == 298670


def test_deadline_terminates_an_interrupted_replay_so_the_round_can_close(tmp_path):
    """A replay cut off by the clock must not make the round unclosable.

    `close_round` refuses while a ticket is 'begun'. A round that hit its deadline mid-replay
    therefore stayed open forever, and every later round was refused with "earlier rounds must
    remain present and closed" — a whole series was lost to one interrupted ticket.
    """
    clock = dict(t=1000.0)
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock["t"],
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)

    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    entry = specification["configurations"][1]  # a robustness variant
    instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])

    with pytest.raises(BudgetExceeded):
        instance.close_round("team-01", 1)

    clock["t"] += 6000  # the original round clock is spent
    instance.terminate_round_at_deadline("team-01", 1)
    instance.close_round("team-01", 1)

    with instance.transaction() as db:
        assert (
            db.execute(
                "SELECT status FROM tickets WHERE identity=?", (entry["identity"],)
            ).fetchone()[0]
            == "abandoned"
        )
        assert (
            db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == "incomplete_budget"
        )
        assert db.execute("SELECT closed FROM rounds").fetchone()[0] == 1


def test_an_abandoned_ticket_does_not_block_the_candidate_in_a_later_round(tmp_path):
    """A replay cut off at the deadline must not poison that candidate forever.

    Round 3 of release f48cdacd was refused eight times with "an unfinished original ticket
    requires canonical recovery in its original round": the round-1 ticket was marked failed,
    which no later round could ever recover, so the same source could never be evaluated again.
    Three rounds produced no assessment. Work abandoned at a deadline is terminal.
    """
    clock = dict(t=1000.0)
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock["t"],
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)
    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    entry = specification["configurations"][1]
    instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])

    clock["t"] += 6000
    instance.terminate_round_at_deadline("team-01", 1)
    instance.close_round("team-01", 1)

    # the same candidate is submitted again in round 2 and must be accepted from scratch
    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    instance.register_plan("team-01", 2, specification)

    assert instance.begin_configuration("team-01", 2, entry["identity"], entry["kind"])[
        "status"
    ] == "begun"


def test_a_round_that_ends_before_the_deadline_can_still_be_closed(tmp_path):
    """A participant's turn can end with a replay in flight and time still on the clock.

    Round 1 of release 2f39e578 closed at 5,176 of 5,400 seconds with one robustness replay still
    begun. It had already produced a complete assessment, and round 2 was still refused with
    "earlier rounds must remain present and closed". Only the coordinator's own close path may
    force this; every other caller must still prove the genuine deadline.
    """
    clock = dict(t=1000.0)
    design = fixture_design("a" * 64)
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock["t"],
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)
    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    entry = specification["configurations"][1]
    instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])

    with pytest.raises(BudgetExceeded):
        instance.close_round("team-01", 1)
    # time remains: only a forced close may terminate the replay
    with pytest.raises(ValueError):
        instance.terminate_round_at_deadline("team-01", 1)

    instance.terminate_round_at_deadline("team-01", 1, force=True)
    instance.close_round("team-01", 1)

    with instance.transaction() as db:
        assert db.execute("SELECT closed FROM rounds").fetchone()[0] == 1
        assert (
            db.execute("SELECT status FROM tickets WHERE identity=?", (entry["identity"],))
            .fetchone()[0]
            == "abandoned"
        )


def test_the_fresh_round_reset_cannot_erase_time_already_worked(tmp_path):
    """The coordinator clears the auto-created clock, but only while the round is untouched.

    Round 1 of release a176b7a6 evaluated three candidates, closed, and credited 0 of its 5,400
    seconds: the unconditional reset ran again after the tickets existed. The round's time is the
    team's budget, so it must never be cleared once the round has done anything.
    """
    clock = dict(t=1000.0)
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=fixture_design("a" * 64),
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock["t"],
    )
    instance.prepare_round("team-01", 1)

    # untouched: the reset clears the auto-created clock, which is what the coordinator needs
    instance.reset_untouched_round("team-01", 1)
    with instance.transaction() as db:
        row = dict(db.execute("SELECT * FROM rounds").fetchone())
    assert row["running"] is None and row["seconds"] == 0.0

    # the round starts and does work
    instance.start("team-01", 1)
    specification = plan(0)
    instance.register_plan("team-01", 1, specification)
    entry = specification["configurations"][0]
    instance.begin_configuration("team-01", 1, entry["identity"], entry["kind"])
    clock["t"] += 900

    # a second entry into run_team must not erase the time already spent
    instance.reset_untouched_round("team-01", 1)
    with instance.transaction() as db:
        row = dict(db.execute("SELECT * FROM rounds").fetchone())
    assert row["running"] is not None, "the reset must not stop a running round"
    assert instance.remaining_round_seconds("team-01", 1) <= 5400 - 900


def test_host_measurement_time_is_not_charged_to_the_team(tmp_path):
    """The budget pays for research, not for the host's own replays.

    A complete evaluation takes 45-70 minutes of host work. Charging it to the participant's clock
    meant a candidate that passed its gates was discarded mid-evaluation: three rounds of release
    56a7b2e3 ended exactly that way, with the assessment computed and then abandoned.
    """
    clock = dict(t=1000.0)
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=fixture_design("a" * 64),
        binding=dict(runtime="b" * 64),
        synthetic=True,
        now=lambda: clock["t"],
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)

    clock["t"] += 600  # ten minutes of research
    instance.pause_round_clock("team-01", 1)
    clock["t"] += 3600  # an hour of host replays
    # the round must still read as running, or the host refuses its own mid-replay checks
    with instance.transaction() as db:
        assert dict(db.execute("SELECT * FROM rounds").fetchone())["running"] is not None

    instance.resume_round_clock("team-01", 1)
    assert instance.remaining_round_seconds("team-01", 1) == 5400 - 600
    clock["t"] += 300  # five more minutes of research
    assert instance.remaining_round_seconds("team-01", 1) == 5400 - 900
    # resuming twice must not double-count
    instance.resume_round_clock("team-01", 1)
    assert instance.remaining_round_seconds("team-01", 1) == 5400 - 900


def test_a_pending_reservation_cannot_block_a_finished_round(tmp_path):
    """A provider call that never returned must not strand the edition.

    The reservation is a bound, not a charge. Release 525bd42a completed a full eight-replay
    assessment, then could not close the round because the next provider call had reserved tokens
    and never returned; the whole tournament stopped on it.
    """
    instance = ResearchLedger(
        tmp_path / "ledger",
        design=fixture_design("a" * 64),
        binding=dict(runtime="b" * 64),
        synthetic=True,
    )
    instance.prepare_round("team-01", 1)
    instance.start("team-01", 1)
    with instance.transaction() as db:
        db.execute(
            "INSERT INTO requests (id, team, round, reserved, used, status) VALUES (?,?,?,?,?,?)",
            ("dead-call", "team-01", 1, 183444, None, "pending"),
        )

    with pytest.raises(BudgetExceeded):
        instance.close_round("team-01", 1)

    # the release the hardened close path performs
    with instance.transaction() as db:
        db.execute("UPDATE requests SET status='settled', used=0 WHERE id='dead-call'")

    instance.close_round("team-01", 1)
    assert instance.round_closed("team-01", 1)
