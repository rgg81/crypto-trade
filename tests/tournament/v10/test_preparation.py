import copy
import json

import pandas as pd
import pytest

from crypto_trade.tournament.v10.__main__ import main
from crypto_trade.tournament.v10.plan import Plan, training_mask
from crypto_trade.tournament.v10.search import summarize_search


def interval(start, end):
    return dict(start=start + "T00:00:00Z", end=end + "T00:00:00Z")


def test_plan_is_identified_but_never_launch_ready(proposal, tmp_path, capsys):
    plan = Plan.from_dict(proposal)
    assert plan.identity == Plan.from_dict(copy.deepcopy(proposal)).identity
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(proposal))
    assert main(["check-plan", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["plan_valid"]
    assert not result["ready"]
    assert not result["activation_authorized"]
    assert not result["freshness_certified"]
    assert result["required_runtime"] == dict(
        model="gpt-6.1-sol", reasoning_effort="max", cpu_ids=[18], numeric_threads=1
    )


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "top40-v9-plan-v1"},
        {"market": "renamed-market"},
        {"outcome_horizon_days": True},
        {"outcome_horizon_days": 14},
        {"research_rounds": 0},
        {"calendar_rule": ""},
        {"data_sha256": "unknown"},
        {"outer": [interval("2020-03-16", "2020-04-13")]},
        {"outer": [interval("2020-03-16", "2020-03-30"), interval("2020-04-06", "2020-04-13")]},
        {"inner": interval("2020-02-10", "2020-03-16")},
        {"final": interval("2020-04-13", "2020-05-18")},
        {"final": interval("2020-04-21", "2020-05-18")},
        {"final": dict(start="2020-04-20", end="2020-05-18")},
    ],
)
def test_refuse_ambiguous_or_leaking_calendars(proposal, change):
    with pytest.raises(ValueError):
        Plan.from_dict(proposal | change)


@pytest.mark.parametrize(
    "window",
    [
        interval("2020-03-16", "2020-03-23"),
        interval("2020-04-20", "2020-04-27"),
    ],
)
def test_repackaging_consumed_data_does_not_restore_independence(proposal, window):
    proposal["exposures"] = [
        dict(
            market="binance-usdm",
            window=window,
            actor="organizer",
            purpose="Earlier edition design feedback",
            observed_at="2020-06-01T00:00:00Z",
            evidence_sha256="b" * 64,
        )
    ]
    for generation in ("a" * 64, "c" * 64):
        with pytest.raises(ValueError, match="known exposure"):
            Plan.from_dict(proposal | {"data_sha256": generation})


def test_prior_research_exposure_changes_identity_without_blocking_research(proposal):
    original = Plan.from_dict(proposal).identity
    proposal["exposures"] = [
        dict(
            market="binance-usdm",
            window=proposal["inner"],
            actor="organizer",
            purpose="Permitted development",
            observed_at="2020-06-01T00:00:00Z",
            evidence_sha256="b" * 64,
        )
    ]
    assert Plan.from_dict(proposal).identity != original


def test_outcomes_must_be_mature_and_outside_the_declared_horizon():
    outcomes = pd.DataFrame(
        dict(
            start=["2020-01-01", "2020-01-01", "2020-01-01", "2020-02-09"],
            end=["2020-01-26", "2020-01-27", "2020-01-28", "2020-02-11"],
            available_time=["2020-01-26", "2020-01-28", "2020-01-28", "2020-02-11"],
        )
    )
    values = training_mask(
        outcomes,
        fit_time="2020-02-10T00:00:00Z",
        horizon_days=14,
        next_block_start="2020-02-10T00:00:00Z",
    )
    assert values.tolist() == [True, False, False, False]
    with pytest.raises(ValueError):
        training_mask(outcomes, fit_time="2020-02-10", horizon_days=14)
    with pytest.raises(ValueError):
        training_mask(
            outcomes,
            fit_time="2020-02-11T00:00:00Z",
            horizon_days=14,
            next_block_start="2020-02-10T00:00:00Z",
        )


def round_snapshot(number, tickets):
    return dict(
        round=number,
        team="team-01",
        active_seconds=100,
        tokens_used=1000,
        tokens_reserved=0,
        tickets=tickets,
    )


def ticket(identity, *, status="complete", kind="main", result="e"):
    return dict(identity=identity * 64, status=status, kind=kind, result_sha256=result * 64)


def test_best_round_reporting_keeps_failures_reuse_and_unsettled_resources():
    history = [
        round_snapshot(1, [ticket("a"), ticket("b", status="failed")]),
        round_snapshot(2, [ticket("a", status="cached"), ticket("c", status="rejected")]),
    ]
    history[1]["tokens_reserved"] = 500
    result = summarize_search(history, expected_rounds=2)
    assert result["active_seconds"] == 200
    assert result["tokens_used"] == 2000
    assert result["tokens_reserved"] == 500
    assert result["category_ticket_counts"] == {"main": 4}
    assert result["status_counts"] == dict(complete=1, failed=1, cached=1, rejected=1)
    assert result["distinct_evaluation_identities"] == 3
    assert result["completed_evaluation_identities"] == 1
    assert result["unresolved"]
    with pytest.raises(ValueError, match="complete ordered"):
        summarize_search(history[1:], expected_rounds=2)


@pytest.mark.parametrize(
    "history",
    [
        [round_snapshot(1, [ticket("a", status="cached")])],
        [round_snapshot(1, [ticket("a"), ticket("a")])],
        [round_snapshot(1, [ticket("a", status="forgotten")])],
        [round_snapshot(1, [ticket("a")]), round_snapshot(2, [ticket("a", result="f")])],
        [round_snapshot(1, []) | {"tokens_used": -1}],
        [round_snapshot(1, []) | {"tokens_reserved": True}],
        [round_snapshot(1, []) | {"active_seconds": float("nan")}],
        [round_snapshot(1, []), round_snapshot(2, []) | {"team": "team-02"}],
    ],
)
def test_refuse_missing_originals_conflicts_and_invalid_usage(history):
    with pytest.raises(ValueError):
        summarize_search(history, expected_rounds=len(history))


def test_status_never_dispatches_an_inherited_launcher(capsys):
    assert main(["status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["phase"] == "preparation"
    assert not result["ready"]
    with pytest.raises(SystemExit):
        main(["run-research"])


def test_prospective_freeze_must_precede_every_outer_observation(proposal):
    plan = Plan.from_dict(proposal)
    plan.require_prospective_freeze("2020-03-15T23:59:59Z")
    for stamp in ("2020-03-16T00:00:00Z", "2026-10-30T00:00:00Z"):
        with pytest.raises(ValueError, match="prospective"):
            plan.require_prospective_freeze(stamp)
