"""V64 improvement tests: generalization scoring, walk-forward feedback, signal test, anti-overfit."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v64 import regimes
from crypto_trade.tournament.v64 import anti_overfit, regime_scoring as generalization, signal_test, templates, walkforward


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
    from crypto_trade.tournament.v64 import final_evaluation, design as D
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
    from crypto_trade.tournament.v64 import final_evaluation, design as D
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
    from crypto_trade.tournament.v64 import design as D, models as M, policy as P

    fam = M.for_model("gemini-4-neon-xhigh")
    assert fam.key == "gemini_neon"
    assert fam.provider == "antigravity"
    d = D.draft_design()
    d["execution"] = json.loads(
        (__import__("pathlib").Path(__file__).resolve().parents[3] / "tournament/top40-v64/design.json").read_text()
    )["execution"]
    d["roster"]["assignments"] = [
        dict(team=f"team-{i:02d}", provider="antigravity", model="gemini-4-neon-xhigh", reasoning_effort="xhigh", transport="agy")
        for i in range(1, 13)
    ]
    pol = P.engine_policy(d, team="team-01")
    assert pol.agents.model == "gemini-4-neon-xhigh"
    assert pol.agents.researcher_effort == "xhigh"


def test_research_scopes_align_with_assigned_families():
    from crypto_trade.tournament.v64 import native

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



def test_v64_minimum_regime_windows_neutralizes_single_window_rally_law():
    """V64-A3: fraction gates over n < minimum_regime_windows are coin flips, not laws.

    V58 and V61 both rejected whole fields on ONE catchup rally window (required=1, captured=0).
    Below the minimum the participation bar must report `underpowered` and never bind — while the
    hard per-window loss ban keeps binding.
    """
    from crypto_trade.tournament.v64 import regimes as R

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


def _a5_market(closes, opens):
    import math as _m
    import numpy as np
    from crypto_trade.tournament.v9.market import MarketData
    n = len(closes)
    high = np.maximum(opens, closes); low = np.minimum(opens, closes)
    return MarketData(
        hours=pd.date_range("2026-01-05", periods=n, freq="h", tz="UTC", unit="us"),
        symbols=("AAA",),
        open=np.array(opens, float)[:, None], high=high[:, None], low=low[:, None],
        close=np.array(closes, float)[:, None],
        traded=np.ones((n, 1), bool), quote_volume=np.full((n, 1), 1e12),
        funding_hour=np.array([], int), funding_symbol=np.array([], int),
        funding_rate=np.array([]), funding_mark=np.array([]),
        exits=(), minutes=(), terminations={},
    )


def test_v64_account_phase_reset_unhalts_governor_at_boundary():
    """V64-A5 (F4.3): a drawdown halt earned in one phase must not zero the next phase's book.

    The desk keeps its holdings path; only the risk overlay (halt, pending exits, HWM anchor)
    restarts at the boundary. Ruin stays terminal; no-reset replay reproduces the V61 behavior.
    """
    import dataclasses
    import math
    from crypto_trade.tournament.v9 import engine
    from crypto_trade.tournament.v9.sdk import Book, Position

    n = 96
    closes = [100.0, 70.0] + [70.0] * 46 + [100.0] * 48
    opens = [100.0, 100.0, 70.0] + [70.0] * 45 + [70.0] + [100.0] * 47
    data = _a5_market(closes[:n], opens[:n])
    base = dataclasses.replace(
        engine.EngineConfig.from_policy(), execution_delay_hours=0, participation=math.inf
    )
    book1 = engine.WeekBook(data.hours[0], "valid", Book((Position("AAA", 1.0, 0.3),)))
    book2 = engine.WeekBook(data.hours[48], "valid", Book((Position("AAA", 1.0, 0.3),)))
    end = data.hours[-1] + pd.Timedelta(hours=1)

    continuous = engine.simulate([book1, book2], data, start=data.hours[0], end=end,
                                 cost_multiplier=1.0, config=base)
    assert continuous.final_state.halted, "no-reset replay must reproduce V61 sticky halt"
    late_fills = continuous.fills[continuous.fills.time >= data.hours[48]] if len(continuous.fills) else continuous.fills
    assert late_fills.empty, "a halted account must not trade the new phase without the reset law"

    boundary = data.hours[48].isoformat()
    cfg = dataclasses.replace(base, account_reset_times=(boundary,))
    reset = engine.simulate([book1, book2], data, start=data.hours[0], end=end,
                            cost_multiplier=1.0, config=cfg)
    ev = reset.events_frame() if hasattr(reset, "events_frame") else reset.events
    kinds = list(ev["kind"]) if hasattr(ev, "columns") else [e[2] for e in ev]
    assert kinds.count("account_phase_reset") == 1, "boundary applies exactly once"
    assert not reset.final_state.halted, "phase-2 account must be alive"
    late = reset.fills[reset.fills.time >= data.hours[48]]
    assert not late.empty, "book2 must execute in the fresh phase"
    # HWM re-anchored at the boundary mark (~70k cash), not the old 100k peak
    assert reset.final_state.high_water < 100_000.0 * 1.2

    # validation: naive and unsorted boundaries are refused; tuples normalize to ISO strings
    import pytest
    with pytest.raises(ValueError):
        dataclasses.replace(base, account_reset_times=("2026-01-06T00:00:00",))
    with pytest.raises(ValueError):
        dataclasses.replace(base, account_reset_times=(boundary, "2026-01-05T01:00:00+00:00"))
    ok = dataclasses.replace(base, account_reset_times=[data.hours[48]])  # list + Timestamp in
    assert ok.account_reset_times == (boundary,)


def test_v64_a6_fold_layers_are_transparent_minimax():
    """V64-A6 (addendum F4.2): the hidden sealed/research fold split is deleted law. All folds are
    the validation layer, the ranker scores the minimax, and any design still naming hidden layers
    is refused at validation."""
    import copy
    import json as _json
    from pathlib import Path

    import pytest

    from crypto_trade.tournament.v64 import design as D
    from crypto_trade.tournament.v64 import fold_layers as FL

    root = Path(__file__).resolve().parents[3]
    design = _json.loads((root / "tournament/top40-v64/design.json").read_text())
    D.validate_design(design, require_frozen=False)  # the live working design validates unfenced

    ids = [f["id"] for f in design["evaluation"]["folds"]]
    assert FL.layer_ids(design, "all") == ids
    with pytest.raises(ValueError):
        FL.layer_ids(design, "sealed")  # hidden layer names are deleted law

    folds = {}
    for i, fid in enumerate(ids):
        folds[fid] = {
            "net_sharpe": float(i) * 0.1,
            "net_return": 0.01,
            "period": {"start": "2022-07-11", "end": "2022-10-10"},
            "maximum_hourly_drawdown": 0.03,
            "gates": {"status": "passed"},
        }
    summary = FL.layer_summary({"scenarios": {"cost-1.0": {"folds": folds}}}, design,
                               cost="cost-1.0", layer="all")
    assert summary["n"] == len(ids)
    assert summary["min_sharpe"] == 0.0 and summary["worst_fold"] == ids[0]
    assert summary["spread"] == round(0.1 * (len(ids) - 1), 3)
    assert summary["all_gates_passed"] is True

    def poison_hidden_folds(d):
        d["evaluation"]["folds"][0]["layer"] = "sealed"

    def poison_threshold_ids(d):
        d["evaluation"]["thresholds"]["sealed_fold_ids"] = ["fold-2"]

    def poison_v1_layers(d):
        d["generalization"]["fold_layers"] = {
            "schema": "top40-v64-fold-layers-v1",
            "sealed_fold_ids": ["fold-2"],
            "rationale": "old law",
        }

    for poison in (poison_hidden_folds, poison_threshold_ids, poison_v1_layers):
        bad = copy.deepcopy(design)
        poison(bad)
        with pytest.raises(ValueError):
            D.validate_design(bad, require_frozen=True)

# ----------------------------------------------------------- V64-B1/B2/C3 proof tests

ROOT = Path(__file__).resolve().parents[3]


def test_v64_b1_degrees_of_freedom_cut_and_deflation_bar():
    from pathlib import Path as _P

    import json as _json

    raw = _json.loads((_P(ROOT) / "tournament/top40-v64/design.json").read_text())
    ob = raw["generalization"]["overfit_budget"]
    assert ob["max_tunable_params"] == 5, "V64-B1 halves the graded-tape degrees of freedom"
    rb = raw["research_budget"]
    assert rb["evaluation_tickets_per_team"] == 12
    assert rb["mandatory_diagnostic_tickets"] < rb["evaluation_tickets_per_team"]
    budget = anti_overfit.OverfitBudget(**ob)
    six = {"a": 1, "b": 2.0, "c": True, "d": 3, "e": 4.5, "f": 6}
    assert anti_overfit.check_parameter_budget(six, budget)["passed"] is False
    five = {k: v for k, v in six.items() if k != "f"}
    assert anti_overfit.check_parameter_budget(five, budget)["passed"] is True
    # deflation arithmetic: no search -> no haircut; search grows the hurdle as sqrt(2 ln N)
    import math

    assert anti_overfit.deflated_sharpe(1.5, 1)["survives"] is True
    assert anti_overfit.deflated_sharpe(1.5, 1)["hurdle"] == 0.0
    d36 = anti_overfit.deflated_sharpe(1.5, 36, years=1.0)
    assert d36["hurdle"] == round(math.sqrt(2 * math.log(36)), 3)
    assert d36["survives"] is False, "Sharpe 1.5 after 36 tried configs is search noise"
    assert anti_overfit.deflated_sharpe(3.0, 36, years=1.0)["survives"] is True
    # years scales the statistic: a 4-year window halves the required Sharpe
    assert anti_overfit.deflated_sharpe(1.5, 36, years=4.0)["survives"] is True


def test_v64_b2_weekly_rank_ic_measures_own_decision_quality():
    from types import SimpleNamespace

    from crypto_trade.tournament.v64 import rank_ic as RI

    weeks, days_per_week, symbols = 10, 7, ["AUSDT", "BUSDT", "CUSDT", "DUSDT"]
    hours = pd.date_range("2024-01-01", periods=weeks * days_per_week * 24, freq="1h", tz="UTC")
    rng = np.random.default_rng(11)
    closes = pd.DataFrame(index=hours, columns=symbols, dtype=float)
    drift = np.zeros(len(hours))
    daily_rate = {}
    for w in range(weeks):
        # each week, a different name has the highest forward drift
        order = np.roll(np.arange(4), w)
        for name, rank in zip(symbols, order):
            daily_rate[(w, name)] = 0.002 * (3 - rank)
    for name in symbols:
        vals = [100.0]
        for w in range(weeks):
            step = (1 + daily_rate[(w, name)]) ** (1 / 24)
            for _ in range(days_per_week * 24):
                vals.append(vals[-1] * step * float(np.exp(rng.normal(0, 0.001))))
        closes[name] = np.asarray(vals[1:])
    rows = []
    for w in range(weeks):
        week_stamp = hours[w * days_per_week * 24].floor("D")
        for name in symbols:
            # weight PROPORTIONAL to that week's realized forward drift -> IC near +1
            # (strictly positive: the engine also records short books, but this fixture tests ranking)
            rows.append((week_stamp, name, 1.0, 0.0, 0.0, daily_rate[(w, name)] + 0.0021))
    positions = pd.DataFrame(
        rows, columns=["week", "symbol", "quantity", "stop_price", "entry_price", "weight_at_entry"]
    )

    class _Store:
        hours = closes.index
        symbols = tuple(closes.columns)
        traded = np.ones(closes.shape, dtype=bool)

        def raw_array(self, name):
            if name == "bars/close":
                return closes.to_numpy()
            if name == "traded":
                return np.ones(closes.shape, dtype=bool)
            raise KeyError(name)

    run = SimpleNamespace(simulation=SimpleNamespace(weekly_positions=positions))
    good = RI.weekly_rank_ic(run, _Store())
    assert good is not None and good["weeks"] >= 8  # the last week has no forward window by design
    assert good["mean"] > 0.7 and good["positive_fraction"] == 1.0
    assert good["t_stat"] is None or good["t_stat"] > 3

    # inverted weights -> strongly negative IC (the book is systematically wrong)
    inv = positions.copy()
    inv["weight_at_entry"] = -inv["weight_at_entry"]
    run_inv = SimpleNamespace(simulation=SimpleNamespace(weekly_positions=inv))
    bad = RI.weekly_rank_ic(run_inv, _Store())
    assert bad is not None and bad["mean"] < -0.7

    # too few names -> refuses to speak
    thin = positions[positions["symbol"].isin(["AUSDT", "BUSDT"])]
    run_thin = SimpleNamespace(simulation=SimpleNamespace(weekly_positions=thin))
    assert RI.weekly_rank_ic(run_thin, _Store()) is None


def test_v64_c3_clean_signal_basis_makes_stage2_reachable():
    import copy as _copy

    from crypto_trade.tournament.v64 import ensemble

    design = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    # V64 retires stage-2 by omission from the draft; the harness pins an explicit clean-signal
    # policy to keep the selector's reachability law regression-tested (defense-in-depth).
    design["generalization"]["stage2_ensemble"] = {
        "leg_basis": "clean_signal", "require_is_passed": False, "min_families": 2,
    }
    assert design["generalization"]["stage2_ensemble"]["leg_basis"] == "clean_signal"
    rng = np.random.default_rng(19)
    # V64 wall geography: legs ride the visible slice (wall at 2023-06-26).
    idx = pd.date_range("2022-01-03", periods=600, freq="D", tz="UTC")
    series = {
        f"team-0{i}": pd.Series(rng.normal(0.0004, 0.004, 600), index=idx) for i in (1, 2, 3)
    }
    # V61 reality: ZERO legs passed the IS ladder, yet all three here are clean and certified.
    cands = [
        dict(team="team-01", round=3, family="trend", is_passed=False, structurally_clean=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.4),
        dict(team="team-02", round=3, family="carry", is_passed=False, structurally_clean=True,
             basket_signal_certified=True, stresses_passed=True, is_rank_score=1.2),
        dict(team="team-03", round=3, family="neutral_relative_value", is_passed=False,
             structurally_clean=False, ablation_certified=True, stresses_passed=True,
             is_rank_score=2.0),  # best score but structurally BROKEN -> must not enter
    ]
    sel = ensemble.select_blind_ensemble_legs(cands, series, design)
    assert sel["leg_basis"] == "clean_signal"
    assert sel["formation"] == "blind_stage2", sel["rejected"]
    chosen = {r["team"] for r in sel["selected"]}
    assert chosen == {"team-01", "team-02"}
    rejected_map = {r["team"]: r["reasons"] for r in sel["rejected"]}
    assert "structurally_broken" in rejected_map["team-03"]

    # legacy basis reproducibility: the V61 law still refuses to form from 0 IS passes
    legacy = _copy.deepcopy(design)
    legacy["generalization"]["stage2_ensemble"]["leg_basis"] = "is_passed"
    legacy["generalization"]["stage2_ensemble"]["require_is_passed"] = True
    sel2 = ensemble.select_blind_ensemble_legs(cands, series, legacy)
    assert sel2["formation"] == "not_formed"
    assert all("is_gates_failed" in r["reasons"] for r in sel2["rejected"])


def test_v64_b3_generic_symmetric_stresses_are_transforms_not_shapes():
    """B3 proof: the four generic stresses are window-independent scale/sign transforms.

    Prices untouched by funding compression; pure vol rescaling preserves every name's window
    mean log-return EXACTLY and scales dispersion by exactly 0.5x / 2.0x; the correlation spike
    shrinks residuals-to-common-factor dispersion to 0.32x while preserving the median path.
    Nothing in these tapes encodes any calendar episode shape.
    """
    import sys as _sys
    from pathlib import Path as _P
    _sys.path.insert(0, str(_P(__file__).resolve().parent))
    from test_v64_upgrades import _tiny_tape

    base = _tiny_tape()  # registers the sdk stubs before the lab import
    from crypto_trade.tournament.v64 import stress_lab as SL
    rng = np.random.default_rng(7)
    H, S = base.arrays["close"].shape
    base.arrays["close"] = 100.0 * np.exp(
        np.cumsum(rng.normal(0.0, 0.01, size=(H, S)), axis=0)
    )

    # comparison window is design-independent (the tape is synthetic); it must overlap the
    # fixture's funding history, so it stays late on the tape.
    w0 = pd.Timestamp("2023-10-09T00:00:00Z")
    w1 = pd.Timestamp("2024-07-08T00:00:00Z")
    i0 = int(base.hours.searchsorted(w0))
    i1 = int(base.hours.searchsorted(w1))

    def _window_lr(tape):
        c = np.log(np.where(tape.arrays["close"] > 0, tape.arrays["close"], np.nan))
        d = np.zeros_like(c)
        d[1:] = c[1:] - c[:-1]
        return np.nan_to_num(d[i0:i1])

    base_lr = _window_lr(base)

    # give the fixture funding history BEFORE the stress window so the out-of-window
    # invariant below is actually exercised
    pre = base.funding_df.copy()
    pre["funding_time"] = pd.to_datetime(pre["funding_time"], utc=True) - pd.Timedelta(days=120)
    base.funding_df = pd.concat([pre, base.funding_df], ignore_index=True)

    # registration + determinism across builds
    for name in SL.CRISIS_CLASSES["generic_symmetric"]:
        assert name in SL.CRISIS_SCENARIOS
        t1 = SL.build_synthetic_scenario(base, name)[0]
        t2 = SL.build_synthetic_scenario(base, name)[0]
        assert np.array_equal(t1.arrays["close"], t2.arrays["close"])

    # funding compression: identical prices, in-window rates x0.2, out-of-window untouched
    tape, s0, s1, _ = SL.build_synthetic_scenario(base, "synth_funding_compression")
    assert np.array_equal(tape.arrays["close"], base.arrays["close"])
    ft = pd.to_datetime(tape.funding_df["funding_time"], utc=True)
    inw = (ft >= s0) & (ft < s1)
    assert inw.any() and (~inw).any()
    assert np.allclose(tape.funding_df.loc[inw, "rate"].astype(float),
                       0.2 * base.funding_df.loc[inw, "rate"].astype(float))
    assert np.allclose(tape.funding_df.loc[~inw, "rate"].astype(float),
                       base.funding_df.loc[~inw, "rate"].astype(float))

    # pure vol scaling: mean preserved exactly, std scaled by 0.5 / 2.0
    half_lr = _window_lr(SL.build_synthetic_scenario(base, "synth_vol_scaling_half")[0])
    dbl_lr = _window_lr(SL.build_synthetic_scenario(base, "synth_vol_scaling_double")[0])
    assert np.allclose(half_lr.mean(axis=0), base_lr.mean(axis=0), atol=1e-9)
    assert np.allclose(dbl_lr.mean(axis=0), base_lr.mean(axis=0), atol=1e-9)
    assert np.allclose(half_lr.std(axis=0) / base_lr.std(axis=0), 0.5, rtol=1e-4)
    assert np.allclose(dbl_lr.std(axis=0) / base_lr.std(axis=0), 2.0, rtol=1e-4)

    # correlation spike: residual dispersion around the common median path -> 0.32x
    cs_lr = _window_lr(SL.build_synthetic_scenario(base, "synth_correlation_spike")[0])
    mkt = np.median(base_lr, axis=1, keepdims=True)
    assert np.allclose((cs_lr - mkt).std(axis=0), 0.32 * (base_lr - mkt).std(axis=0), rtol=1e-3)


def test_v64_a2_sleeve_family_threads_into_post_beta_refresh():
    """Regression (found by the A1 feasibility replay, not by unit fixtures): the tier-aware
    scorecard refresh inside _attach_market_beta references `sleeve_family`, so the parameter
    must exist on the function and the evaluate_numerical call site must pass it. A missing
    thread is a NameError that only fires on a REAL store (beta attaches once per scenario),
    i.e. it would have crashed the field, not the certificate. Pin the signature and the
    call site directly."""
    import inspect
    from pathlib import Path as _P

    from crypto_trade.tournament.v64 import qualification as Q

    params = inspect.signature(Q._attach_market_beta).parameters
    assert "sleeve_family" in params
    src = (_P(Q.__file__)).read_text()
    assert "_attach_market_beta(reports[name], run, store, design, sleeve_family)" in src
    # the A2 reference inside the function body must resolve to the parameter, not a free name
    body = inspect.getsource(Q._attach_market_beta)
    assert "family=sleeve_family" in body
