from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v14.budgets import ResearchLedger
from crypto_trade.tournament.v14.sealed import (
    _publish_paper_eligibility,
    _selection_score,
    evaluate_field,
    freeze_field,
)
from crypto_trade.tournament.v14.synthetic import fixture_design


def service(tmp_path, *, canary=False):
    design = fixture_design("a" * 64)
    ledger = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=dict(runtime="b" * 64),
        synthetic=True,
        organizer_canary=canary,
        now=lambda: 1000.0,
    )
    return SimpleNamespace(
        root=tmp_path,
        design=design,
        ledger=ledger,
        synthetic=True,
        context=dict(
            design="a" * 64, data="b" * 64, implementation="c" * 64, classification="synthetic"
        ),
        _current=lambda: None,
    )


def test_no_qualifiers_remains_valid_and_the_original_field_denominator_is_preserved(tmp_path):
    host = service(tmp_path)
    for team in host.ledger.teams:
        for number in (1, 2):
            host.ledger.prepare_round(team, number)
            host.ledger.start(team, number)
            host.ledger.stop(team, number)
            host.ledger.close_round(team, number)
    field = freeze_field(host)
    assert field["original_field_denominator"] == 8 and len(field["entries"]) == 8
    assert all(entry["candidate"] is None for entry in field["entries"])
    assert field == freeze_field(host)
    holdout = evaluate_field(host, phase="holdout")
    catchup = evaluate_field(host, phase="catchup")
    assert all(row["status"] == "not_run" for row in holdout["results"])
    assert all(not row["statistical_eligibility"] for row in catchup["results"])
    assert not catchup["launch_authority"] and catchup["zero_qualifiers_valid"]


def test_paper_eligibility_publication_retries_preserve_the_exact_original_account(tmp_path):
    release = SimpleNamespace(root=tmp_path)
    value = dict(
        schema="top40-v14-paper-eligibility-v1",
        team="team-01",
        candidate="a" * 64,
        historical_identity="b" * 64,
        statistical_eligibility=True,
        launch_authority=False,
    )
    _publish_paper_eligibility(release, value)
    path = tmp_path / "paper-eligible/team-01" / ("a" * 64 + ".json")
    original = path.read_bytes()
    _publish_paper_eligibility(release, value)
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="original continuous account"):
        _publish_paper_eligibility(release, value | dict(historical_identity="c" * 64))
    assert path.read_bytes() == original


def test_selected_team_readiness_and_canary_cannot_freeze_complete_field(tmp_path):
    host = service(tmp_path)
    host.ledger.prepare_round("team-01", 1)
    host.ledger.start("team-01", 1)
    host.ledger.stop("team-01", 1)
    host.ledger.close_round("team-01", 1)
    with pytest.raises(BudgetExceeded, match="complete round history"):
        freeze_field(host)
    canary = service(tmp_path / "canary", canary=True)
    with pytest.raises(BudgetExceeded, match="selected team or organizer canary"):
        freeze_field(canary)


def test_unknown_provider_charges_remain_a_sealed_opening_blocker(tmp_path):
    host = service(tmp_path)
    host.ledger.prepare_round("team-01", 1)
    host.ledger.start("team-01", 1)
    host.ledger.reserve_inference("team-01", 1, "unknown", input_bound=100, maximum_output=200)
    host.ledger.mark_unknown("unknown")
    with pytest.raises(BudgetExceeded, match="charges must be reconciled"):
        freeze_field(host)


def test_development_selection_uses_sharpe_reliability_instead_of_cagr():
    period = dict(uncertainty=dict(sharpe_lower_bound=0.3), maximum_hourly_drawdown=0.02)
    report = dict(
        scenarios={
            "cost-1.0": dict(folds={"a": period}, phases=dict(development=period)),
            "cost-2.0": dict(
                folds={"a": dict(period, uncertainty=dict(sharpe_lower_bound=0.1))},
                phases=dict(development=dict(period, uncertainty=dict(sharpe_lower_bound=0.1))),
            ),
        }
    )
    assert _selection_score(report) == (0.1, 0.02)
