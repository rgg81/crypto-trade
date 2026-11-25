from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v13.budgets import ResearchLedger
from crypto_trade.tournament.v13.service import OrganizerService
from crypto_trade.tournament.v13.synthetic import fixture_design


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


def test_unfinished_prior_round_identity_is_rejected_before_new_plan_mutation(tmp_path):
    instance, _ = ledger(tmp_path)
    clock = [1000.0]
    instance.now = lambda: clock[0]
    first = plan(0)
    instance.register_plan("team-01", 1, first)
    original = first["configurations"][0]["identity"]
    instance.begin_configuration("team-01", 1, original, "main")
    clock[0] += 3600
    expired = BudgetExceeded("the original cumulative research deadline expired")
    expired.deadline_expired, expired.ticket_identity = True, original
    instance.finish_budget_attempt("team-01", 1, expired)
    instance.close_round("team-01", 1)
    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    invalid = plan(1)
    invalid["configurations"][1]["identity"] = original
    with pytest.raises(
        BudgetExceeded, match="unfinished original ticket requires canonical recovery"
    ):
        instance.register_plan("team-01", 2, invalid)
    with instance.transaction() as db:
        assert db.execute("SELECT count(*) FROM diagnostic_plans").fetchone()[0] == 1
    complete(instance, plan(2), number=2)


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
    import crypto_trade.tournament.v13.service as service_module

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


def test_snapshot_keeps_both_original_rounds_and_all_v13_comparison_tickets(tmp_path):
    instance, _ = ledger(tmp_path)
    assert instance.snapshot("team-01")["round_history"][1]["status"] == "not_run"
    complete(instance, plan(0))
    instance.close_round("team-01", 1)
    instance.prepare_round("team-01", 2)
    instance.start("team-01", 2)
    complete(instance, plan(1), number=2)
    instance.close_round("team-01", 2)
    summary = instance.snapshot("team-01")
    assert summary["schema"] == "top40-v13-search-summary-v1"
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
