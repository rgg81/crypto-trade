"""V62 improvement tests: generalization scoring, walk-forward feedback, signal test, anti-overfit."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v62 import regimes
from crypto_trade.tournament.v62 import anti_overfit, regime_scoring as generalization, signal_test, templates, walkforward


def _equity(returns, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(returns) + 1, freq="D")
    return pd.Series(np.cumprod(1.0 + np.asarray(returns)), index=idx[1:])


def _windows(basket):
    return regimes.classify_regimes(basket, block_days=30, crash_drawdown=0.10, rally_gain=0.10)


# --- improvement 6: per-regime alpha ---

def test_per_regime_alpha_is_beta_adjusted():
    rng = np.random.default_rng(2)
    basket_daily = rng.normal(0.001, 0.01, 90)
    basket = _equity(basket_daily)
    book = _equity(0.5 * basket_daily)  # pure 0.5 beta, zero skill
    windows = _windows(basket)
    metrics = generalization.per_regime_metrics(book, basket, windows)
    assert metrics
    for row in metrics:
        assert row["alpha"] == pytest.approx(row["book_return"] - row["beta"] * row["basket_return"])
        assert abs(row["alpha"]) < 0.02  # pure beta -> ~zero skill alpha
        if row["basket_return"] > 0:  # in a rally, raw excess wrongly penalizes the beta
            assert row["raw_alpha"] < 0


def test_leverage_is_not_credited_as_alpha():
    rng = np.random.default_rng(4)
    basket_daily = rng.normal(0.002, 0.01, 90)  # rally
    basket = _equity(basket_daily)
    book = _equity(2.0 * basket_daily)  # 2x leverage, no skill
    windows = _windows(basket)
    metrics = generalization.per_regime_metrics(book, basket, windows)
    for row in metrics:
        assert row["raw_alpha"] > 0  # leverage looks like raw excess...
        assert abs(row["alpha"]) < 0.05  # ...but beta-adjusted alpha is ~zero (not skill)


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
    feedback = walkforward.walk_forward_feedback(book, basket, windows, budget, visible_end=basket.index[-1])
    assert "crash" in feedback["failing_regimes"]
    assert "Crash failure" in feedback["repair_hint"]
    assert not feedback["all_pass"]


def test_walk_forward_feedback_all_pass_hint():
    basket = _equity([0.0005] * 90)
    book = _equity([0.001] * 90)
    windows = _windows(basket)
    budget = regimes.RiskBudget()
    feedback = walkforward.walk_forward_feedback(book, basket, windows, budget, visible_end=basket.index[-1])
    rendered = walkforward.render_feedback(feedback)
    assert "Regime feedback" in rendered


def test_walk_forward_never_leaks_holdout_windows():
    # 120 days; research visible only through day 60. Windows beyond day 60 must not be shown.
    basket = _equity([0.001] * 120)
    book = _equity([0.002] * 120)
    windows = _windows(basket)  # 30-day blocks -> 4 windows
    visible_end = basket.index[59]
    feedback = walkforward.walk_forward_feedback(book, basket, windows, regimes.RiskBudget(), visible_end=visible_end)
    assert all(pd.Timestamp(w["end"]) <= visible_end for w in feedback["windows"])
    assert len(feedback["windows"]) == 2  # only the first two 30-day blocks are research-visible


def test_walk_forward_requires_visible_end():
    basket = _equity([0.001] * 60)
    book = _equity([0.001] * 60)
    with pytest.raises(ValueError):
        walkforward.walk_forward_feedback(book, basket, _windows(basket), regimes.RiskBudget(), visible_end=None)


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


# --- adversarial regressions (the defects the review found) ---

def test_generalization_score_uses_commensurate_sharpe_units():
    # The old return-alpha vs Sharpe-decay mix let a no-decay tiny-alpha book beat a high-alpha book.
    alphas = {"chop": dict(mean_alpha=0.02, worst_alpha=0.01, mean_sharpe=1.5, worst_sharpe=1.2, windows=3)}
    r = generalization.generalization_score(development_sharpe=3.0, holdout_sharpe=1.0, regime_alphas=alphas)
    assert "worst_regime_sharpe" in r
    assert r["score"] == pytest.approx(1.5 - 0.5 * 2.0)  # Sharpe units, not return units


def test_signal_test_rejects_economically_negligible_alpha():
    rng = np.random.default_rng(0)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket + 0.00002  # ~0.73%/yr: statistically consistent, economically negligible
    r = signal_test.pooled_signal_test(book, basket, field_denominator=1)
    assert r["verdict"] == "inconclusive"
    assert r["lower_bound"] > 0  # statistically positive...
    assert "materiality" in r["reason"]  # ...but below the floor
    assert not signal_test.certify(book, basket, field_denominator=1)


def test_signal_test_materiality_floor_is_a_design_parameter():
    rng = np.random.default_rng(0)
    basket = pd.Series(rng.normal(0.0005, 0.01, 365))
    book = basket + 0.00002
    r = signal_test.pooled_signal_test(book, basket, field_denominator=1, min_annual_excess=0.0)
    assert r["verdict"] == "certified"  # floor removed -> significance alone certifies


def test_param_cap_counts_nested_dicts():
    budget = anti_overfit.OverfitBudget(max_tunable_params=4)
    nested = anti_overfit.check_parameter_budget({"params": {f"p{i}": i for i in range(10)}}, budget)
    assert nested["tunable_params"] == 10
    assert not nested["passed"]  # the nested-dict bypass is closed


def test_family_declaration_must_match_assignment():
    teams = [f"team-{i:02d}" for i in range(1, 13)]
    assignment = templates.assign_families(teams)
    team = teams[0]
    assigned = assignment[team]
    assert templates.check_family_declaration(team, assigned, assignment)["passed"]
    other = next(f for f in templates.FAMILY_NAMES if f != assigned)
    assert not templates.check_family_declaration(team, other, assignment)["passed"]
    assert not templates.check_family_declaration(team, "not_a_family", assignment)["passed"]

def test_final_evaluation_certifies_and_ranks():
    from crypto_trade.tournament.v62 import final_evaluation, design as D
    rng = np.random.default_rng(7)
    idx = pd.date_range("2024-01-01", periods=365, freq="D")
    basket_daily = pd.Series(rng.normal(0.0005, 0.01, 365), index=idx)
    basket = (1 + basket_daily).cumprod()
    robust = (1 + (basket_daily + 0.001)).cumprod()  # consistent material excess
    design = D.draft_design()
    design["roster"]["field_denominator"] = 12
    ev = final_evaluation.evaluate_book(
        robust, basket, _windows(basket), design,
        development_sharpe=1.5, holdout_sharpe=1.4,
    )
    assert ev["certified"]
    ranked = final_evaluation.rank_field({"team-01": ev})
    assert ranked[0]["team"] == "team-01" and ranked[0]["certified"]


def test_final_evaluation_uncertified_book_cannot_win():
    from crypto_trade.tournament.v62 import final_evaluation, design as D
    rng = np.random.default_rng(8)
    idx = pd.date_range("2024-01-01", periods=365, freq="D")
    basket_daily = pd.Series(rng.normal(0.0005, 0.01, 365), index=idx)
    basket = (1 + basket_daily).cumprod()
    negligible = (1 + (basket_daily + 0.00002)).cumprod()  # below materiality floor
    design = D.draft_design()
    design["roster"]["field_denominator"] = 12
    ev = final_evaluation.evaluate_book(
        negligible, basket, _windows(basket), design,
        development_sharpe=3.0, holdout_sharpe=3.0,  # dev-brilliant, no decay...
    )
    assert not ev["certified"]  # ...but no material edge -> not a strategy
    ranked = final_evaluation.rank_field({"team-01": ev})
    assert not ranked[0]["certified"]


def test_gemini_neon_model_and_policy():
    from crypto_trade.tournament.v62 import design as D, models as M, policy as P

    fam = M.for_model("gemini-4-neon-xhigh")
    assert fam.key == "gemini_neon"
    assert fam.provider == "antigravity"
    d = D.draft_design()
    d["execution"] = json.loads(
        (__import__("pathlib").Path(__file__).resolve().parents[3] / "tournament/top40-v62/design.json").read_text()
    )["execution"]
    d["roster"]["assignments"] = [
        dict(team=f"team-{i:02d}", provider="antigravity", model="gemini-4-neon-xhigh", reasoning_effort="xhigh", transport="agy")
        for i in range(1, 13)
    ]
    pol = P.engine_policy(d, team="team-01")
    assert pol.agents.model == "gemini-4-neon-xhigh"
    assert pol.agents.researcher_effort == "xhigh"


def test_research_scopes_align_with_assigned_families():
    from crypto_trade.tournament.v62 import native

    teams = [f"team-{i:02d}" for i in range(1, 13)]
    assigned = templates.assign_families(teams)
    keywords = {
        "trend": ("trend", "momentum", "breakout", "leader-laggard"),
        "neutral_relative_value": ("relative value", "neutral", "statistical arbitrage"),
        "carry": ("carry", "funding"),
        "regime_gated_mean_reversion": ("mean reversion", "reversal", "exhaustion"),
        "convex_vol_breakout": ("convex", "volatility", "vol"),
    }
    for team, fam in assigned.items():
        scope = native.RESEARCH_SCOPES[team].lower()
        assert any(k in scope for k in keywords[fam]), f"{team} assigned {fam} but scope is: {scope}"



def test_v62_minimum_regime_windows_neutralizes_single_window_rally_law():
    """V62-A3: fraction gates over n < minimum_regime_windows are coin flips, not laws.

    V58 and V61 both rejected whole fields on ONE catchup rally window (required=1, captured=0).
    Below the minimum the participation bar must report `underpowered` and never bind — while the
    hard per-window loss ban keeps binding.
    """
    from crypto_trade.tournament.v62 import regimes as R

    b = R.RiskBudget()
    assert b.minimum_regime_windows == 3

    def row(ok=True, cap=True, regime="rally"):
        return {"regime": regime, "passed": ok, "capture_met": cap}

    # n=1, captured 0: participation bar NOT binding, but not a failure.
    s = R.regime_summary([row(cap=False)], b)["rally"]
    assert s["underpowered"] is True and s["passed"] is True and s["capture_required"] == 0

    # n=2 still underpowered; hard loss ban (passed=False window) still kills the regime.
    s2 = R.regime_summary([row(cap=False), row(cap=False)], b)["rally"]
    assert s2["underpowered"] is True and s2["passed"] is True
    s3 = R.regime_summary([row(cap=False), row(ok=False, cap=False)], b)["rally"]
    assert s3["passed"] is False, "hard per-window failure must bind regardless of n"

    # n>=3 binds exactly as V61 did: 3 windows need 2 (round, not ceil).
    s4 = R.regime_summary([row(), row(cap=False), row(cap=False)], b)["rally"]
    assert s4["underpowered"] is False and s4["capture_required"] == 2 and s4["passed"] is False
    s5 = R.regime_summary([row(), row(), row(cap=False)], b)["rally"]
    assert s5["passed"] is True
