import dataclasses

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.partitions import (
    WindowPlan,
    bind_windows,
    current_windows,
    training_mask,
)
from crypto_trade.tournament.v9.qualification import (
    Scenario,
    catchup_decision,
    check_robustness,
    lower_confidence_bound,
    qualify,
    select,
)
from crypto_trade.tournament.v9.sdk import Book, BookLimits, Position, portfolio, validate_book


def good(**changes):
    values = dict(
        growth=0.1,
        cagr=0.1,
        drawdown=0.08,
        turnover=4.0,
        cost_drag=0.01,
        sharpe=1.0,
        worst_quarter=0.01,
    )
    return Scenario(**(values | changes))


def verdict(**kwargs):
    return qualify(
        "team-01",
        "a" * 64,
        good(),
        good(),
        stage="development",
        integrity_ok=True,
        provenance_ok=True,
        **kwargs,
    )


def test_calendar_is_explicit_and_week_lengths_authoritative():
    with pytest.raises(ValueError):
        current_windows()
    plan = WindowPlan("2026-10-26T00:00:00Z")
    assert [
        int((b - a) / pd.Timedelta(weeks=1))
        for a, b in (
            plan.bounds(s) for s in ("warmup", "training", "development", "holdout", "catchup")
        )
    ] == [52, 104, 52, 52, 8]
    with bind_windows(plan):
        assert len(current_windows().is_fold_starts) == 4
    with pytest.raises(ValueError):
        WindowPlan("2026-10-27T00:00:00Z")


def test_mature_label_can_still_violate_embargo():
    fit = pd.Timestamp("2026-01-19", tz="UTC")
    frame = pd.DataFrame(
        {
            "start": [fit - pd.Timedelta(days=10), fit - pd.Timedelta(days=2)],
            "end": [fit - pd.Timedelta(days=7), fit - pd.Timedelta(days=1)],
        }
    )
    frame["available_time"] = frame["end"]
    assert training_mask(frame, fit_time=fit, horizon_days=1).tolist() == [True, False]
    assert not training_mask(frame, fit_time=fit, horizon_days=14).any()


def test_cash_and_small_allocations_are_valid_without_full_gross_projection():
    assert validate_book(Book(()), [], BookLimits()) == Book(())
    book = portfolio({"A": 1, "B": -2}, ["A", "B"], gross=0.02, n=2)
    assert sum(abs(p.weight) for p in book.positions) == pytest.approx(0.02)
    assert validate_book(Book((Position("A", 0.001, 0.1),)), ["A"], BookLimits())
    with pytest.raises(ValueError):
        portfolio({"A": 1}, ["A"], gross=2)


@pytest.mark.parametrize(
    "change",
    [
        dict(growth=0.0),
        dict(growth=-0.1),
        dict(drawdown=0.15),
        dict(turnover=12.01),
        dict(cost_drag=0.061),
        dict(halted=True),
        dict(invalid_weeks=1),
    ],
)
def test_economic_gates_bind_before_ranking(change):
    result = qualify(
        "team-01",
        "a" * 64,
        good(),
        good(**change),
        stage="development",
        integrity_ok=True,
        provenance_ok=True,
    )
    assert not result.passed


def test_score_floor_and_no_winners():
    a = qualify(
        "team-01",
        "a" * 64,
        good(drawdown=0.04),
        good(drawdown=0.03),
        stage="development",
        integrity_ok=True,
        provenance_ok=True,
    )
    b = qualify(
        "team-01",
        "a" * 64,
        good(drawdown=0.01),
        good(drawdown=0.02),
        stage="development",
        integrity_ok=True,
        provenance_ok=True,
    )
    assert a.score == b.score == pytest.approx(2)
    failed = dataclasses.replace(a, status="ineligible")
    assert select([failed], maximum=4, families={"team-01": "F01"}) == []


def test_bootstrap_is_deterministic_field_corrected_and_complete():
    returns = np.random.default_rng(4).normal(0.001, 0.002, 364)
    assert lower_confidence_bound(returns, 4) == lower_confidence_bound(returns, 4)
    assert lower_confidence_bound(returns, 4) <= lower_confidence_bound(returns, 1)
    with pytest.raises(ValueError):
        lower_confidence_bound(returns[:56], 4)
    assert lower_confidence_bound(np.zeros(364), 4) == 0


def test_historical_pass_is_never_fresh_qualification():
    args = dict(
        stage="holdout",
        integrity_ok=True,
        provenance_ok=True,
        daily_2x=np.full(364, 0.001),
        frozen_finalists=4,
    )
    result = qualify("team-01", "a" * 64, good(), good(), **args)
    assert result.status == "historically_screened"
    assert (
        qualify("team-01", "a" * 64, good(), good(), fresh=True, **args).status
        == "economically_qualified"
    )


def test_robustness_uses_four_distinct_configurations_of_same_source():
    main = verdict()
    variants = [dataclasses.replace(main, score=main.score * 0.8) for _ in range(4)]
    assert check_robustness(main, variants, configuration_identities=list("abcd"))
    assert not check_robustness(main, variants, configuration_identities=list("aaaa"))
    assert not check_robustness(
        main,
        [dataclasses.replace(v, score=main.score * 0.7) for v in variants],
        configuration_identities=list("abcd"),
    )
    assert not check_robustness(
        main,
        [dataclasses.replace(v, source_sha256="b" * 64) for v in variants],
        configuration_identities=list("abcd"),
    )


def test_catchup_can_only_remove_or_pause_promotion():
    values = dict(same_source=True, integrity_ok=True, execution_ok=True, halted=False)
    assert catchup_decision(**values, incremental_growth=-0.01) == "promotion_paused"
    assert catchup_decision(**(values | dict(halted=True)), incremental_growth=0.1) == "removed"
