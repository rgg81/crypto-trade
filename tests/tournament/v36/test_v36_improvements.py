"""V36 improvement tests: generalization scoring, walk-forward feedback, signal test, anti-overfit."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v27 import regimes
from crypto_trade.tournament.v36 import anti_overfit, generalization, signal_test, templates, walkforward


def _equity(returns, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(returns) + 1, freq="D")
    return pd.Series(np.cumprod(1.0 + np.asarray(returns)), index=idx[1:])


def _windows(basket):
    return regimes.classify_regimes(basket, block_days=30, crash_drawdown=0.10, rally_gain=0.10)


# --- improvement 6: per-regime alpha ---

def test_per_regime_alpha_is_excess_over_basket():
    basket = _equity([0.001] * 90)
    book = _equity([0.002] * 90)
    windows = _windows(basket)
    metrics = generalization.per_regime_metrics(book, basket, windows)
    assert metrics
    for row in metrics:
        assert row["alpha"] == pytest.approx(row["book_return"] - row["basket_return"])
        assert row["alpha"] > 0  # book outperforms basket every window


def test_regime_alpha_summary_worst_window_visible():
    basket = _equity([0.001] * 90)
    book = _equity([0.003] * 30 + [-0.002] * 30 + [0.001] * 30)
    windows = _windows(basket)
    metrics = generalization.per_regime_metrics(book, basket, windows)
    summary = generalization.regime_alpha_summary(metrics)
    for regime, row in summary.items():
        assert row["worst_alpha"] <= row["mean_alpha"]


# --- improvement 2: generalization score / ranking ---

def test_generalization_score_penalizes_forward_decay():
    alphas = {"chop": dict(mean_alpha=0.01, worst_alpha=0.005, mean_sharpe=1.0, worst_sharpe=0.8, windows=2)}
    robust = generalization.generalization_score(
        development_sharpe=1.5, holdout_sharpe=1.4, regime_alphas=alphas)
    overfit = generalization.generalization_score(
        development_sharpe=3.0, holdout_sharpe=0.2, regime_alphas=alphas)
    assert robust["forward_decay"] < overfit["forward_decay"]
    assert robust["score"] > overfit["score"]


def test_rank_books_prefers_robust_over_dev_brilliant():
    alphas = {"chop": dict(mean_alpha=0.01, worst_alpha=0.005, mean_sharpe=1.0, worst_sharpe=0.8, windows=2)}
    books = [
        dict(team="overfit", development_sharpe=3.5, holdout_sharpe=-0.5, regime_alphas=alphas),
        dict(team="robust", development_sharpe=1.5, holdout_sharpe=1.3, regime_alphas=alphas),
    ]
    ranked = generalization.rank_books(books)
    assert ranked[0]["book"]["team"] == "robust"


def test_rank_books_no_regime_evidence_sorts_last():
    books = [
        dict(team="no_evidence", development_sharpe=5.0, holdout_sharpe=4.0, regime_alphas={}),
        dict(team="has_evidence", development_sharpe=1.0, holdout_sharpe=1.0,
             regime_alphas={"chop": dict(mean_alpha=0.001, worst_alpha=0.0, mean_sharpe=0.5, worst_sharpe=0.4, windows=1)}),
    ]
    ranked = generalization.rank_books(books)
    assert ranked[0]["book"]["team"] == "has_evidence"


# --- improvement 1: walk-forward feedback ---

def test_walk_forward_feedback_names_failing_crash():
    # basket crashes in the middle block; book follows it down -> crash preservation fails
    basket = _equity([0.001] * 30 + [-0.01] * 30 + [0.001] * 30)
    book = _equity([0.001] * 30 + [-0.012] * 30 + [0.001] * 30)
    windows = _windows(basket)
    budget = regimes.RiskBudget(crash_max_drawdown=0.05, crash_worst_day=0.03)
    feedback = walkforward.walk_forward_feedback(book, basket, windows, budget)
    assert "crash" in feedback["failing_regimes"]
    assert "Crash failure" in feedback["repair_hint"]
    assert not feedback["all_pass"]


def test_walk_forward_feedback_all_pass_hint():
    basket = _equity([0.0005] * 90)
    book = _equity([0.001] * 90)
    windows = _windows(basket)
    budget = regimes.RiskBudget()
    feedback = walkforward.walk_forward_feedback(book, basket, windows, budget)
    rendered = walkforward.render_feedback(feedback)
    assert "Regime feedback" in rendered


# --- improvement 4: pooled signal test ---

def test_signal_test_certifies_consistent_excess():
    rng = np.random.default_rng(7)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket + 0.001  # consistent positive excess every day
    result = signal_test.pooled_signal_test(book, basket, field_denominator=1)
    assert result["verdict"] == "certified"
    assert result["lower_bound"] > 0


def test_signal_test_inconclusive_when_no_edge():
    rng = np.random.default_rng(11)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket + rng.normal(0.0, 0.0005, 365)  # zero-mean noise excess
    result = signal_test.pooled_signal_test(book, basket, field_denominator=12)
    assert result["verdict"] in ("inconclusive", "evidence against")
    assert not signal_test.certify(book, basket, field_denominator=12)


def test_signal_test_evidence_against_consistent_underperformance():
    rng = np.random.default_rng(3)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket - 0.001
    result = signal_test.pooled_signal_test(book, basket, field_denominator=1)
    assert result["verdict"] == "evidence against"


def test_signal_test_field_adjustment_harder_than_single():
    rng = np.random.default_rng(5)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket + 0.0004  # small positive excess
    single = signal_test.pooled_signal_test(book, basket, field_denominator=1)
    field = signal_test.pooled_signal_test(book, basket, field_denominator=12)
    assert field["lower_bound"] < single["lower_bound"]


# --- improvement 5: anti-overfitting ---

def test_parameter_budget_caps_degrees_of_freedom():
    budget = anti_overfit.OverfitBudget(max_tunable_params=4)
    small = anti_overfit.check_parameter_budget({"a": 1, "b": 2.0, "c": True}, budget)
    big = anti_overfit.check_parameter_budget({f"p{i}": i for i in range(10)}, budget)
    assert small["passed"] and not big["passed"]


def test_registration_requires_prior_and_ablation():
    good = anti_overfit.check_registration({
        "economic_prior": "Funding is the price of leveraged demand; crowded longs pay the short side.",
        "ablation": {"removes": "funding tilt", "prediction": "lower net return"},
    })
    bad = anti_overfit.check_registration({"economic_prior": "short"})
    assert good["passed"] and not bad["passed"]


def test_ablation_must_reduce_effect():
    budget = anti_overfit.OverfitBudget(min_ablation_effect_fraction=0.5)
    confirms = anti_overfit.check_ablation_confirmation(0.02, 0.005, budget)
    doesnt = anti_overfit.check_ablation_confirmation(0.02, 0.019, budget)
    assert confirms["passed"] and not doesnt["passed"]


def test_admission_combines_checks():
    budget = anti_overfit.OverfitBudget(max_tunable_params=8)
    result = anti_overfit.admission(
        {"lookback": 672, "tilt": 0.2},
        {"economic_prior": "Momentum persists because information diffuses slowly across names.",
         "ablation": {"removes": "momentum rank", "prediction": "effect collapses"}},
        budget,
    )
    assert result["passed"]


# --- improvement 3: strategy-family diversity ---

def test_assign_families_balanced_and_cover_all():
    teams = [f"team-{i:02d}" for i in range(1, 13)]
    assignment = templates.assign_families(teams)
    counts = templates.family_counts(assignment)
    assert set(counts) == set(templates.FAMILY_NAMES)
    assert min(counts.values()) >= 2  # 12 teams / 5 families -> each mechanism at least twice
    assert templates.diversity_check(assignment)["passed"]


def test_diversity_check_rejects_monoculture():
    assignment = {f"team-{i:02d}": "trend" for i in range(1, 13)}
    check = templates.diversity_check(assignment)
    assert not check["passed"]
    assert "carry" in check["missing_families"]


def test_family_assignment_is_fixed_and_deterministic():
    teams = [f"team-{i:02d}" for i in range(1, 13)]
    assert templates.assign_families(teams) == templates.assign_families(list(reversed(teams)))