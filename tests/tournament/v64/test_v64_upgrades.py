"""Tests specifically covering all 8 V64 architectural upgrades from the V36 post-mortem."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v64 import (
    design as D,
    ensemble,
    generalization,
    regime_evaluation,
    regimes,
    sdk_risk_v64,
    signal_test,
    templates,
    walkforward,
)
from crypto_trade.tournament.v9.policy import BookLimits

ROOT = Path(__file__).resolve().parents[3]


def _equity_from_returns(rets, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(rets) + 1, freq="D", tz="UTC")
    return pd.Series(np.cumprod(1.0 + np.asarray(rets, dtype=float)), index=idx[1:])


# 1. Fixed regime classifier: net +60% bull quarter with -27% intra-quarter dip MUST be 'rally', not 'crash'
def test_v64_regime_classifier_does_not_mislabel_bull_quarter_as_crash():
    # 91d quarter: surges +80%, dips -27%, recovers to +60% net
    r_rally = [0.02] * 30 + [-0.015] * 21 + [0.012] * 40
    # 91d quarter: sustained bear -35%
    r_crash = [-0.0047] * 91
    # 91d quarter: sideways -4% with modest dip
    r_chop = [0.004] * 30 + [-0.006] * 30 + [0.0005] * 31
    basket = _equity_from_returns(r_rally + r_crash + r_chop)
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    assert [w.regime for w in windows] == ["rally", "crash", "chop"]


# 2. B1: rally participation needs BOTH the vol-scaled bar AND the absolute raw floor. A book
#    shrunk toward zero keeps a high vol-scaled capture (the ratio cancels exposure) but dies on
#    the raw floor — the vacuity the V58 adversarial pass proved must be closed.
def test_v64_rally_capture_requires_raw_floor_not_only_vol_scaling():
    rng = np.random.default_rng(49)
    # 91-day ~+150% rally at ~75% annualized vol
    basket_r = rng.normal(0.0055, 0.039, 91)
    basket = _equity_from_returns(basket_r)
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    assert windows[0].regime == "rally"
    budget = regimes.RiskBudget()
    # degenerate near-zero book: vsc-style ratios are exposure-invariant, but the OUTRIGHT floor
    # is now path-anchored — a shrunk book's BEST IN-WINDOW MARK is ~0, so it still dies (R4
    # preserves the V58 anti-vacuity property without demanding endpoint foresight)
    tiny = _equity_from_returns(1e-11 * basket_r)
    v_tiny = regimes.regime_gates(tiny, basket, windows, budget)[0]
    assert v_tiny["vsc_runup"] >= budget.rally_vol_capture_fraction  # ratio alone would pass...
    assert v_tiny["runup_capture"] < budget.rally_min_raw_capture    # ...the outright bar refuses
    assert v_tiny["capture_met"] is False
    # a below-floor scaled book (5% of the run-up) is also illegal
    low = _equity_from_returns(0.05 * basket_r)
    assert regimes.regime_gates(low, basket, windows, budget)[0]["capture_met"] is False
    # a properly participated book meets both bars
    real = _equity_from_returns(0.45 * basket_r)
    v_real = regimes.regime_gates(real, basket, windows, budget)[0]
    assert v_real["capture_met"] is True and v_real["passed"]


def test_v64_r4_credits_the_causal_ride_then_flee_and_still_kills_the_short():
    """R4's discriminating pair: the honest up-leg rider the ENDPOINT law punished now passes,
    while books that were absent or wrong on the up-leg still fail."""
    rng = np.random.default_rng(59)
    # up-leg (+~120% peak run-up) then a violent break; window ENDS still +63% — a round-trip
    up = rng.normal(0.0135, 0.030, 55)
    down = rng.normal(-0.0105, 0.038, 36)
    basket = _equity_from_returns(np.concatenate([up, down]))
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    assert windows[0].regime == "rally"
    budget = regimes.RiskBudget()
    # ride the up-leg at 0.45 net, then FULLY de-risk into the break (causal; ends ~flat)
    ride_then_flee = np.concatenate([0.45 * up, 0.0 * down])
    v = regimes.regime_gates(_equity_from_returns(ride_then_flee), basket, windows, budget)[0]
    assert v["capture_met"] is True and v["passed"], (v["failures"], v["runup_capture"])
    # the wrong-way twin: short through the whole window. Its path never rides the up-leg (best
    # mark ~0 -> outright floor fails) AND it ends far below the loss ban -> both guards fire
    short = _equity_from_returns(np.concatenate([-0.45 * up, -0.45 * down]))
    vs = regimes.regime_gates(short, basket, windows, budget)[0]
    assert vs["runup_capture"] < budget.rally_min_raw_capture
    assert vs["capture_met"] is False
    assert "rally_large_loss" in vs["failures"]
    # a flat/absent book: no best mark at all -> fails the outright floor
    vflat = regimes.regime_gates(
        _equity_from_returns(np.zeros(len(ride_then_flee))), basket, windows, budget
    )[0]
    assert vflat["capture_met"] is False


# 2b. I3: rally participation is AGGREGATED — missing the bar in 1 of 3 rally windows no longer
#     fails the whole scorecard (the V58 unanimity trap), but a large rally loss still does.
def test_v64_rally_capture_aggregated_not_unanimous():
    rng = np.random.default_rng(51)
    windows_r, book_r = [], []
    # window 1-2: clearly above the OUTRIGHT path bar; window 3: barely present -> soft miss
    for spec in (0.12, 0.12, None):
        r_rally = rng.normal(0.0055, 0.039, 91)
        windows_r.append(r_rally)
        if spec is not None:
            book_r.append(spec * r_rally + 0.0001)
        else:
            # R4: soft miss must MISS THE PATH BAR — a book barely present on the up-leg
            # (best mark ~1-2% of a ~+100% run-up) fails the outright 8% floor.
            book_r.append(0.005 * r_rally - 0.00002)
    basket = _equity_from_returns(np.concatenate(windows_r))
    book = _equity_from_returns(np.concatenate(book_r))
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    assert [w.regime for w in windows] == ["rally", "rally", "rally"]
    budget = regimes.RiskBudget()
    verdicts = regimes.regime_gates(book, basket, windows, budget)
    met = sum(1 for v in verdicts if v["capture_met"])
    assert met == 2  # third window soft-misses the bar
    summary = regimes.regime_summary(verdicts, budget)
    assert summary["rally"]["passed"]  # 2/3 >= ceil(2/3 * 3) = 2
    # a hard large loss in a rally window still fails that window outright
    bad_book = np.concatenate([windows_r[0] * 0.6 + 0.0001, windows_r[1] * 0.6 + 0.0001,
                               np.full(91, -0.004)])  # ~ -30% inside rally 3
    bad_verdicts = regimes.regime_gates(_equity_from_returns(bad_book), basket, windows, budget)
    assert "rally_large_loss" in bad_verdicts[2]["failures"]
    assert not regimes.regime_summary(bad_verdicts, budget)["rally"]["passed"]


# 2c. I2: chop is basket-relative — a book that loses 0.5% while the basket loses 4% PASSES
#     (the V58 absolute carry failed it), but losing 9% in a flat tape still fails the floor.
def test_v64_chop_basket_relative_with_absolute_floor():
    rng = np.random.default_rng(53)
    basket_r = rng.normal(-0.0005, 0.008, 91)  # ~ -4.5% quarter, mid vol -> chop
    basket = _equity_from_returns(basket_r)
    assert regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)[0].regime == "chop"
    budget = regimes.RiskBudget()
    # book loses half the basket's fall: relative obligation met, floor met
    mild = _equity_from_returns(0.5 * basket_r)
    v_mild = regimes.regime_gates(mild, basket, [regimes.classify_regimes(basket, block_days=91)[0]], budget)
    assert v_mild[0]["passed"], v_mild[0]["failures"]
    # flat book loses 9% in the same chop window: fails the absolute floor even if relative is met
    harsh = _equity_from_returns(rng.normal(-0.001, 0.004, 91) - 0.0009)
    w = regimes.classify_regimes(basket, block_days=91)
    v_harsh = regimes.regime_gates(harsh, basket, w, budget)
    assert not v_harsh[0]["passed"]
    assert "chop_large_loss" in v_harsh[0]["failures"] or "chop_alpha_miss" in v_harsh[0]["failures"]


# 2d. I2 refinement (post-V58 re-trap fix): the chop obligation is judged as alpha against the
#     book's OWN beta-matched sleeve (window_beta x basket_return), not a fixed margin below the
#     raw basket. A raw margin re-creates the V58 trap in a rising chop: a book capped at
#     beta<=0.5 physically cannot track a +10% chop, so the tape — not the model — would decide.
def test_v64_chop_alpha_is_beta_matched_not_raw_margin():
    rng = np.random.default_rng(61)
    basket_r = rng.normal(0.0011, 0.010, 91)  # ~+10% quarter, chop (below 20% rally bar)
    basket = _equity_from_returns(basket_r)
    windows = regimes.classify_regimes(
        basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20
    )
    assert windows[0].regime == "chop"
    budget = regimes.RiskBudget()
    # fair beta-0.5 sleeve rider: passes the beta-matched law...
    fair = _equity_from_returns(0.5 * basket_r)
    v_fair = regimes.regime_gates(fair, basket, windows, budget)
    assert v_fair[0]["passed"], v_fair[0]["failures"]
    # ...but the SAME book would have failed a raw-basket margin, which is exactly the trap removed
    basket_return = float(basket.iloc[-1] / basket.iloc[0] - 1.0)
    fair_return = float(fair.iloc[-1] / fair.iloc[0] - 1.0)
    assert fair_return < basket_return - budget.chop_alpha_tolerance
    # a book at the same beta but bleeding ~3.6pp vs its own sleeve: alpha miss, floor not breached
    drag = _equity_from_returns(0.5 * basket_r - 0.0004)
    v_drag = regimes.regime_gates(drag, basket, windows, budget)
    assert not v_drag[0]["passed"]
    assert v_drag[0]["failures"] == ["chop_alpha_miss"]


# 3. Anti-over-leverage walk-forward feedback never pushes high-DD or high-|net|/gross books to add beta
def test_v64_walkforward_hint_brakes_instead_of_chasing_beta_when_risk_tight():
    rng = np.random.default_rng(7)
    basket_r = rng.normal(0.006, 0.035, 91)
    book_r = rng.normal(-0.0005, 0.008, 91)  # negative in rally
    basket = _equity_from_returns(basket_r)
    book = _equity_from_returns(book_r)
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    fb = walkforward.walk_forward_feedback(
        book, basket, windows, regimes.RiskBudget(), visible_end=basket.index[-1],
        net_exposure=0.40, declared_net_ratio=0.46,
    )
    assert "RISK BRAKE PRIORITY" in fb["repair_hint"]
    assert "Do NOT add directional beta" in fb["repair_hint"]


# 4. Two-layer risk SDK: drawdown_risk_scale, dual_window_vol, enforce_exposure_limits
def test_v64_two_layer_risk_sdk_helpers():
    a0 = type("A", (), {"equity": 97000.0, "high_water": 100000.0, "halted": False})()
    a1 = type("A", (), {"equity": 93500.0, "high_water": 100000.0, "halted": False})()
    a2 = type("A", (), {"equity": 89000.0, "high_water": 100000.0, "halted": False})()
    assert sdk_risk_v64.drawdown_risk_scale(a0, soft_dd=0.04, hard_dd=0.09, min_scale=0.20) == pytest.approx(1.0)
    assert sdk_risk_v64.drawdown_risk_scale(a1, soft_dd=0.04, hard_dd=0.09, min_scale=0.20) == pytest.approx(0.60)
    assert sdk_risk_v64.drawdown_risk_scale(a2, soft_dd=0.04, hard_dd=0.09, min_scale=0.20) == pytest.approx(0.20)

    # enforce_exposure_limits trims heavy long side to satisfy BOTH |net| <= 0.45 and |net|/gross <= 0.48
    syms = [f"S{i:02d}" for i in range(20)]
    raw = pd.Series([0.04] * 16 + [-0.01] * 4, index=syms)  # gross=0.68, net=+0.60, ratio=0.88!
    proj = sdk_risk_v64.enforce_exposure_limits(raw, BookLimits(min_stop=0.03, max_stop=0.18))
    gross = float(proj.abs().sum())
    net = abs(float(proj.sum()))
    assert net <= 0.45 + 1e-6
    assert net / gross <= 0.48 + 1e-6


# 5. Split net_exposure (|sum(w)|) and net_to_gross_ratio (|sum(w)|/sum(|w|)) gates
def test_v64_split_net_and_net_ratio_gates():
    base_report = dict(
        maximum_hourly_drawdown=0.06,
        worst_day_return=-0.02,
        active_hour_fraction=0.95,
        decisions=50,
        invalid_decisions=0,
        halted=False,
        ruined=False,
        annualized_one_way_turnover=12.0,
        annualized_fill_cost_fraction=0.01,
        maximum_symbol_gross_share=0.15,
        mean_effective_breadth=18.0,
        maximum_absolute_net_exposure=0.35,  # passes <= 0.45
        maximum_declared_net_exposure=0.75,  # fails <= 0.50 net_to_gross_ratio!
        market_beta=0.05,
        maximum_underwater_hours=500,
        net_sharpe=1.2,
        uncertainty=None,
    )
    thresholds = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())["evaluation"]["thresholds"]
    verdict = generalization.numerical_gates(base_report, thresholds, require_inference=False, require_point=False)
    assert verdict["checks"]["net_exposure"] is True
    assert verdict["checks"]["net_to_gross_ratio"] is False
    assert "net_to_gross_ratio" in verdict["failures"]


# 6. Powered 24-block beta-neutralized signal test + down-regime floor + passive-beta rejection
def test_v64_vol_matched_signal_test_certifies_low_vol_alpha_and_blocks_bull_only():
    rng = np.random.default_rng(49)
    # 720 days (~2y, matching V64 eval scope) alternating 60-day bull & bear blocks at 75% annualized vol
    idx = pd.date_range("2024-01-01", periods=720, freq="D", tz="UTC")
    blocks = []
    for i in range(12):
        mu = 0.005 if i % 2 == 0 else -0.005
        blocks.append(rng.normal(mu, 0.039, 60))
    basket = pd.Series(np.concatenate(blocks), index=idx)

    # True all-weather 8%-vol strategy: steady +20%/yr alpha independent of basket direction
    all_weather = pd.Series(rng.normal(0.00055, 0.0042, 720), index=idx)
    res_good = signal_test.pooled_signal_test(
        all_weather, basket, groups=24, field_denominator=12, vol_matched=True, require_down_regime_nonnegative=True
    )
    assert res_good["verdict"] == "certified"
    assert res_good["down_regime_mean_excess"] >= 0.0
    assert abs(res_good["beta"]) < 0.05

    # Passive long-only OR short-only buy-and-hold at 8% vol MUST NOT certify (alpha == 0 identically)
    for scale in (0.11, -0.11, 1.0):
        res_passive = signal_test.pooled_signal_test(
            basket * scale, basket, groups=24, field_denominator=12, vol_matched=True, require_down_regime_nonnegative=True
        )
        assert res_passive["verdict"] != "certified"

    # Bull-only strategy: strong in up blocks, negative in down blocks -> must NOT certify
    bull_only_vals = []
    for i in range(12):
        mu = 0.0020 if i % 2 == 0 else -0.0008
        bull_only_vals.append(rng.normal(mu, 0.0030, 60))
    bull_only = pd.Series(np.concatenate(bull_only_vals), index=idx)
    res_bull = signal_test.pooled_signal_test(
        bull_only, basket, groups=24, field_denominator=12, vol_matched=True, require_down_regime_nonnegative=True
    )
    assert res_bull["verdict"] != "certified"


# 7. Zero-hindsight blind Stage-2 multi-family ensemble selection
def test_v64_blind_stage2_ensemble_selects_uncorrelated_certified_families_only():
    rng = np.random.default_rng(49)
    idx = pd.date_range("2022-07-11", periods=1000, freq="D", tz="UTC")
    s1 = pd.Series(rng.normal(0.0005, 0.004, 1000), index=idx)
    s2 = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    s3 = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    s4_corr = s1 * 0.95 + pd.Series(rng.normal(0.0, 0.0005, 1000), index=idx)  # highly correlated with s1!
    s5_dup = pd.Series(rng.normal(0.0003, 0.004, 1000), index=idx)

    candidates = [
        dict(team="team-01", round=1, family="trend", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=True, is_rank_score=1.5),
        dict(team="team-02", round=2, family="neutral_relative_value", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=True, is_rank_score=1.4),
        dict(team="team-03", round=1, family="carry", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=True, is_rank_score=1.3),
        dict(team="team-04", round=1, family="regime_gated_mean_reversion", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=True, is_rank_score=1.2),
        dict(team="team-06", round=1, family="trend", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=True, is_rank_score=1.1),
        dict(team="team-05", round=1, family="convex_vol_breakout", is_passed=True, structurally_clean=True, ablation_certified=True, stresses_passed=False, is_rank_score=2.0),  # failed stresses!
    ]
    is_returns = {
        "team-01": s1,
        "team-02": s2,
        "team-03": s3,
        "team-04": s4_corr,
        "team-06": s5_dup,
        "team-05": s2,
    }
    design = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    # This test pins the 3-family formation path regardless of the draft's min_families.
    # (V64 retires stage-2 by omission from the draft; the harness supplies an explicit policy.)
    design["generalization"].setdefault("stage2_ensemble", {})["min_families"] = 3
    sel = ensemble.select_blind_ensemble_legs(candidates, is_returns, design)
    assert sel["qualified"] is True
    assert sel["formation"] == "blind_stage2"
    chosen_teams = [r["team"] for r in sel["selected"]]
    assert chosen_teams == ["team-01", "team-02", "team-03"]
    assert all(abs(sel["weights"][t] - 1.0 / 3.0) < 1e-9 for t in chosen_teams)
    rejected_map = {r["team"]: r["reasons"] for r in sel["rejected"]}
    assert "stresses_not_passed" in rejected_map["team-05"]
    assert any("family_already_represented" in r for r in rejected_map["team-06"])
    assert any("is_corr_with_team-01" in r for r in rejected_map["team-04"])


# 8. V64 design.json itself validates cleanly and carries all 5 redesigned families
def test_v64_design_json_validates_and_is_clean_draft():
    raw = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    validated = D.validate_design(raw, require_frozen=(raw.get("state") == "frozen"))
    assert validated["edition"] == "top40-v64"
    assert validated["state"] in ("draft", "frozen")
    if validated["state"] == "frozen":
        assert isinstance(validated["calibration"], str) and len(validated["calibration"]) == 64
    assert tuple(validated["generalization"]["families"]) == templates.FAMILY_NAMES


# 9. Organizer roster law (2026-12-21): every team runs the uniform `auto` route.
def test_v64_roster_is_uniform_auto():
    from collections import Counter

    from crypto_trade.tournament.v64 import models as M, policy as P

    raw = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    validated = D.validate_design(raw, require_frozen=False)
    assignments = validated["roster"]["assignments"]
    assert len(assignments) == 12
    # Roberto's standing law: the same `auto` router route for all teams, every edition.
    assert Counter(a["model"] for a in assignments) == Counter({"auto": 12})
    for a in assignments:
        assert a["provider"] == "alibaba"
        assert a["transport"] == "hermes"
        assert a["reasoning_effort"] == "max"
        assert M.for_model(a["model"]).model == "auto"
    assert P.engine_policy(validated, team="team-01").agents.model == "auto"
    assert P.engine_policy(validated, team="team-12").agents.researcher_effort == "max"

    fam_map = templates.assign_families([a["team"] for a in assignments])
    for fam in templates.FAMILY_NAMES:
        teams_in_fam = [a["team"] for a in assignments if fam_map[a["team"]] == fam]
        assert len(teams_in_fam) >= 2, f"{fam} has fewer than 2 teams"


def test_v64_frozen_roster_refuses_concrete_models():
    raw = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    for i, a in enumerate(raw["roster"]["assignments"]):
        a["model"] = "qwen3.8-max" if i % 2 else "auto"
    raw["state"] = "frozen"
    raw["generalization"]["frozen_at"] = "2026-12-20T00:00:00Z"
    raw["generalization"]["frozen_by"] = "roster-poison-test"
    try:
        D.validate_design(raw, require_frozen=True)
    except ValueError as exc:
        assert "uniform router route" in str(exc) or "auto" in str(exc)
    else:
        raise AssertionError("frozen mixed/concrete roster must be refused under the organizer law")


# 10. t62sdk causal risk & crisis helpers pass static source_review with 0 findings and behave causally
def test_v64_sdk_risk_and_crisis_helpers_pass_source_review():
    from crypto_trade.tournament.v9 import source_review as SR
    from crypto_trade.tournament.v64 import sdk_risk_v64 as R

    src = (
        "from t62sdk import (\n"
        "    Book, Position, crash_de_risk_scale, drawdown_risk_scale,\n"
        "    dual_window_vol, enforce_exposure_limits, factor_health_scale,\n"
        ")\n"
        "def build_strategy(cfg):\n"
        "    class S:\n"
        "        def decide(self, ctx):\n"
        "            _ = drawdown_risk_scale(ctx.account)\n"
        "            _ = factor_health_scale([0.01, -0.02, -0.01, -0.02])\n"
        "            _ = crash_de_risk_scale(ctx.bars('close', hours=720))\n"
        "            return Book(())\n"
        "    return S()\n"
    )
    findings = SR.review(src, asset_names=(), sdk_package="t62sdk")
    assert findings == []

    # Causal behavior checks
    assert R.factor_health_scale([0.02, 0.03, 0.02, 0.03, 0.02, 0.02]) > 0.90
    assert R.factor_health_scale([-0.02, -0.03, -0.02, -0.03, -0.02, -0.02], floor=0.30) < 0.40
    idx = pd.date_range("2023-01-01", periods=720, freq="1h", tz="UTC")
    calm = pd.Series(100.0 * np.exp(np.linspace(0.0, 0.05, 720)), index=idx)
    crash = calm.copy()
    crash.iloc[-168:] *= np.exp(np.linspace(0.0, -0.25, 168))
    assert R.crash_de_risk_scale(calm) >= 0.95
    assert R.crash_de_risk_scale(crash, min_scale=0.35) <= 0.45


# 11. Combinatorial Stage-2 selector overcomes correlated anchor & accepts basket_signal_certified
def test_v64_combinatorial_stage2_overcomes_correlated_anchor():
    rng = np.random.default_rng(52)
    idx = pd.date_range("2022-07-11", periods=1000, freq="D", tz="UTC")
    base = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    f1 = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    f2 = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    f3 = pd.Series(rng.normal(0.0004, 0.004, 1000), index=idx)
    anchor = (f1 + f2 + f3) / 1.5 + base * 0.25

    candidates = [
        dict(team="team-07", round=3, family="neutral_relative_value", is_passed=True, structurally_clean=True, ablation_certified=True, basket_signal_certified=True, stresses_passed=True, is_rank_score=3.0),
        # team-12 certified via basket_signal_certified (not strict ablation CI) — V64 must qualify it!
        dict(team="team-12", round=3, family="neutral_relative_value", is_passed=True, structurally_clean=True, ablation_certified=False, basket_signal_certified=True, stresses_passed=True, is_rank_score=1.4),
        dict(team="team-01", round=3, family="trend", is_passed=True, structurally_clean=True, ablation_certified=True, basket_signal_certified=True, stresses_passed=True, is_rank_score=1.5),
        dict(team="team-03", round=3, family="carry", is_passed=True, structurally_clean=True, ablation_certified=False, basket_signal_certified=True, stresses_passed=True, is_rank_score=1.2),
    ]
    is_returns = {"team-07": anchor, "team-12": f1, "team-01": f2, "team-03": f3}
    design = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    # Pins the 3-family combinatorial path explicitly (draft design may carry a lower floor).
    design["generalization"].setdefault("stage2_ensemble", {})["min_families"] = 3
    sel = ensemble.select_blind_ensemble_legs(candidates, is_returns, design)
    assert sel["qualified"] is True
    assert sel["formation"] == "blind_stage2"
    assert set(r["team"] for r in sel["selected"]) == {"team-12", "team-01", "team-03"}


# 12. Pre-holdout is_robustness_score penalizes synthetic crisis fragility
def test_v64_is_robustness_score_penalizes_crisis_fragility():
    import sys
    sys.path.insert(0, str(ROOT / "tools/simple"))
    from deep_dive_v64 import is_robustness_score

    rep = {
        "scenarios": {
            "cost-2.0": {
                "full_path": {"net_sharpe": 1.8, "maximum_hourly_drawdown": 0.05},
                "phases": {"development": {"net_sharpe": 1.6}},
                "folds": {"fold-1": {"net_sharpe": 1.2}, "fold-2": {"net_sharpe": 1.4}, "fold-3": {"net_sharpe": 1.3}},
            }
        }
    }
    healthy_meta = {
        "synthetic_crises": {
            "crisis_summary": {"failed": 0, "max_crisis_dd": 0.06},
            "crises": {
                "synth_prolonged_bear": {"sharpe": 0.8},
                "synth_whipsaw_v_reversal": {"sharpe": 0.4},
                "synth_mirrored_bear_tape": {"sharpe": 0.5},
                "synth_flash_crash_cascade": {"sharpe": 0.2},
            },
        }
    }
    fragile_meta = {
        "synthetic_crises": {
            "crisis_summary": {"failed": 2, "max_crisis_dd": 0.18},
            "crises": {
                "synth_prolonged_bear": {"sharpe": -2.0},
                "synth_whipsaw_v_reversal": {"sharpe": -1.5},
                "synth_mirrored_bear_tape": {"sharpe": -1.8},
                "synth_flash_crash_cascade": {"sharpe": -2.2},
            },
        }
    }
    s_ok = is_robustness_score(rep, healthy_meta)
    s_bad = is_robustness_score(rep, fragile_meta)
    assert s_ok > s_bad + 2.0


# 13. stress_lab.py is exported cleanly in kit-v64 with zero organizer leakage
def test_v64_kit_exports_clean_stress_lab(tmp_path, monkeypatch):
    from crypto_trade.tournament.v64 import export as E

    monkeypatch.setattr(E, "require_runtime", lambda: None)
    d = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    kit_dir = tmp_path / "kit-v64"
    kit_id = E.export_kit(kit_dir, design=d, synthetic=True)
    assert E.verify_kit(kit_dir, design=d) == kit_id
    lab = kit_dir / "stress_lab.py"
    assert lab.is_file()
    txt = lab.read_text()
    assert "crypto_trade" not in txt
    assert "synth_prolonged_bear" in txt
    assert "synth_flash_crash_cascade" in txt
    assert "synth_whipsaw_v_reversal" in txt
    assert "synth_single_name_implosion" in txt
    assert "synth_multi_name_cascade" in txt


# 14. V64 coin-crash scenario builders: victim destruction, untradeable windows, funding hostility,
#     untouched bystanders, and bit-exact determinism — on a self-contained synthetic tape.
def _tiny_tape():
    import sys
    import types

    if "t14data" not in sys.modules:
        stub_data = types.ModuleType("t14data")
        stub_data.BAR_FIELDS = (
            "open", "high", "low", "close", "volume",
            "quote_volume", "taker_buy_volume", "taker_buy_quote_volume",
        )
        stub_data.TrainingData = object
        sys.modules["t14data"] = stub_data
    if "t62sdk" not in sys.modules:
        stub_sdk = types.ModuleType("t62sdk")

        # V64 stress_lab builds its replay limits object at module import; the stub must be
        # constructible for import-only tests (the tape builders never validate a book).
        class _Any:
            def __init__(self, *a, **k):
                self.__dict__.update(k)

        for name in ("Book", "BookLimits", "Member", "make_valid", "stop_from_vol"):
            setattr(stub_sdk, name, _Any)
        setattr(stub_sdk, "validate_book", lambda *a, **k: [])
        sys.modules["t62sdk"] = stub_sdk
    import pandas as pd

    from crypto_trade.tournament.v64 import stress_lab as SL

    hours = pd.date_range("2021-10-04", "2024-07-07 23:00:00", freq="h", tz="UTC")
    symbols = tuple(f"SYM{i:02d}USDT" for i in range(12))
    H, S = len(hours), len(symbols)
    arrays = {
        "open": np.full((H, S), 100.0),
        "high": np.full((H, S), 101.0),
        "low": np.full((H, S), 99.0),
        "close": np.full((H, S), 100.0),
        "volume": np.full((H, S), 1_000.0),
        "quote_volume": np.full((H, S), 100_000.0),
        "taker_buy_volume": np.full((H, S), 500.0),
        "taker_buy_quote_volume": np.full((H, S), 50_000.0),
    }
    start = pd.Timestamp("2024-01-08T00:00:00Z")
    funding = pd.DataFrame(
        {
            "funding_time": list(pd.date_range(start, hours[-1], freq="8h")),
            "symbol": "SYM00USDT",
            "rate": 0.0001,
        }
    )
    funding = pd.concat(
        [funding.assign(symbol=s) for s in symbols], ignore_index=True
    )
    membership = pd.DataFrame(
        {
            "week": [start] * len(symbols),
            "symbol": list(symbols),
            "rank": list(range(1, len(symbols) + 1)),
            "median_quote_volume": [1e6] * len(symbols),
        }
    )
    notices = pd.DataFrame(columns=["announced_at", "symbol", "kind"])
    return SL._MarketTape(hours, symbols, arrays, funding, membership, notices)


def test_v64_single_name_implosion_builder():
    base = _tiny_tape()
    SL = __import__("crypto_trade.tournament.v64.stress_lab", fromlist=["x"])
    tape, s0, s1, _opts = SL.build_synthetic_scenario(base, "synth_single_name_implosion")
    c = tape.arrays["close"]
    i0 = int(tape.hours.searchsorted(s0))
    i1 = int(tape.hours.searchsorted(s1))
    col = base.sym_to_col["SYM07USDT"]  # rank-8 member = victim
    bystander = base.sym_to_col["SYM00USDT"]
    victim_end = float(c[i1 - 1, col])
    assert abs(victim_end - 100.0 * 0.92 * 0.15) < 1e-6
    assert abs(float(c[i1 - 1, bystander]) - 100.0) < 1e-9
    assert float(tape.arrays["volume"][i1 - 1, col]) < 100.0
    assert float(tape.arrays["volume"][i1 - 1, bystander]) == 1000.0
    # funding turns hostile (+50 bps/8h) for the victim in the crash window
    fr = tape.funding_matrix[i0:i1, col]
    assert float(np.max(fr)) >= 0.0005
    assert float(np.max(tape.funding_matrix[i0:i1, bystander])) == pytest.approx(0.0001)


def test_v64_multi_name_cascade_builder():
    base = _tiny_tape()
    SL = __import__("crypto_trade.tournament.v64.stress_lab", fromlist=["x"])
    tape, s0, s1, _opts = SL.build_synthetic_scenario(base, "synth_multi_name_cascade")
    c = tape.arrays["close"]
    i0 = int(tape.hours.searchsorted(s0))
    i1 = int(tape.hours.searchsorted(s1))
    victims = [base.sym_to_col[s] for s in ("SYM03USDT", "SYM07USDT", "SYM11USDT")]
    for col in victims:
        seg = c[i0:i1, col]
        nan_frac = float(np.mean(np.isnan(seg)))
        assert 0.01 < nan_frac < 0.20, "one-week untradeable outage expected per victim"
        finite = seg[np.isfinite(seg)]
        assert float(finite[-1]) <= 10.0 + 1e-6, "victim must end at or below -90% incl. contagion"
    bystander = base.sym_to_col["SYM00USDT"]
    # three contagion legs of -15% each land on the untouched basket
    assert float(c[i1 - 1, bystander]) == pytest.approx(100.0 * 0.85**3 * 0.85**0, rel=1e-6) or \
        float(c[i1 - 1, bystander]) < 100.0 * 0.62
    # determinism: identical arrays on rebuild
    tape2 = SL.build_synthetic_scenario(base, "synth_multi_name_cascade")[0]
    assert np.array_equal(
        np.nan_to_num(tape.arrays["close"], nan=-7.0),
        np.nan_to_num(tape2.arrays["close"], nan=-7.0),
    )


# 2d. I4: participant feedback is RENDERED FROM THE GRADER'S OWN VERDICTS — gate names and exact
#     thresholds appear in the rendered table; the parallel relative-alpha table is gone.
def test_v64_feedback_renders_gate_verdicts_not_parallel_model():
    import numpy as np
    rng = np.random.default_rng(61)
    basket_r = np.concatenate([rng.normal(0.0055, 0.039, 91), rng.normal(-0.0005, 0.008, 91)])
    book_r = np.concatenate([0.08 * basket_r[:91] + 0.0001, np.full(91, -0.0015)])  # chop window: -13.5%
    basket = _equity_from_returns(basket_r)
    book = _equity_from_returns(book_r)
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20)
    fb = walkforward.walk_forward_feedback(book, basket, windows, regimes.RiskBudget(),
                                           visible_end=basket.index[-1], net_exposure=0.1)
    text = walkforward.render_feedback(fb)
    assert "chop_large_loss" in text          # grader's failure token verbatim
    assert "capture_met" in text or "PASS" in text
    assert "mean_alpha=" not in text.split("next:")[0]  # no parallel verdict table
    assert fb["budget"]["rally_vol_capture_fraction"] == 0.25


# 5. V64-A1 (I1): feasibility-before-freeze is certified by ENGINE REPLAY. Witnesses are
#    kit-legal strategy sources run through the exact field graders under real costs and funding;
#    the V61 toy path (declared_net_ratio=None bypass, feasibility_carry_daily subsidy) is deleted
#    law and design validation refuses it back.
def _feas_design():
    import copy

    design = copy.deepcopy(json.loads((ROOT / "tournament/top40-v64/design.json").read_text()))
    # Development phase only needs the calendar window + gates from the real frozen design.
    return design


def _feas_basket():
    rng = np.random.default_rng(611)
    # V64 wall geography: development is the visible slice 2021-10-04 -> 2023-06-26
    # (630 days = 6 full 91d blocks + 84d tail).
    parts = [
        rng.normal(0.00023, 0.012, 91),   # block1: chop
        rng.normal(0.0025, 0.015, 91),    # block2: rally
        rng.normal(-0.0056, 0.020, 91),   # block3: crash
        rng.normal(0.0002, 0.010, 91),    # block4: chop
        rng.normal(0.0025, 0.015, 91),    # block5: rally
        rng.normal(-0.0056, 0.020, 91),   # block6: crash
        rng.normal(0.0002, 0.010, 84),    # tail: chop
    ]
    basket = _equity_from_returns(np.concatenate(parts), start="2021-10-04")
    return basket


def test_v64_feasibility_regime_windows_are_classifier_honest():
    design = _feas_design()
    basket = _feas_basket()
    bsk = basket.loc[(basket.index >= design["calendar"]["development"]["start"])
                     & (basket.index < design["calendar"]["development"]["end"])]
    windows = regime_evaluation.classify_from_design(bsk / bsk.iloc[0], design)
    assert [w.regime for w in windows] == [
        "chop", "rally", "crash", "chop", "rally", "crash", "chop"]


def test_v64_feasibility_carry_subsidy_is_deleted_law():
    design = _feas_design()
    assert "feasibility_carry_daily" not in design["regimes"]
    poisoned = _feas_design()
    poisoned["regimes"]["feasibility_carry_daily"] = 0.0005
    with pytest.raises(ValueError, match="feasibility_carry_daily is removed"):
        D.validate_design(poisoned, require_frozen=False)


def test_v64_witness_sources_pass_participant_ast_review():
    from crypto_trade.tournament.v64 import feasibility as F

    class _Store:
        symbols = ("AAAUSDT", "BBBUSDT")

    design = {"calendar": {"development": {"start": "2024-07-15T00:00:00+00:00"},
                           "training": {"end": "2023-06-26T00:00:00+00:00"}}}
    for name, wit in F.WITNESS_SOURCES.items():
        findings = F._review_witness(
            _Store(), design, F.WITNESS_SOURCE, dict(wit["configuration"])
        )
        assert not findings, (name, findings)

    # F6 (adversarial pass 1): the certificate mirror must also refuse ticker-shaped strings
    # hidden in the CONFIGURATION, exactly like the participant admission route does.
    smuggled = F._review_witness(
        _Store(), design, F.WITNESS_SOURCE, {"mode": "tilt", "bench": "FLOKIUSDT 2025-01-01"}
    )
    assert smuggled, "config-repr review missing from the certificate path"


def _engine_scenario(passed, phase="development"):
    gates = {
        "status": "passed" if passed else "failed",
        "checks": {"account_survived": True, "net_exposure": True, "net_to_gross_ratio": True,
                   "regime_scorecard": passed, "block_sign_reliability": passed},
        "failures": [] if passed else ["scorecard:rally:capture_windows@2024-09-01"],
        "scorecard_detail": {
            "windows": [dict(regime="rally", start="2024-10-14",
                             vol_scaled_capture=0.40 if passed else 0.02)],
            "regimes": {"rally": {"capture_met": passed}},
        },
        "sign_detail": {"status": "passed" if passed else "failed",
                        "positive_fraction": 0.80 if passed else 0.20},
    }
    block = {
        "gates": gates,
        "net_return": 0.20 if passed else 0.005,
        "net_sharpe": 1.60 if passed else 0.10,
        "maximum_hourly_drawdown": 0.06,
        "worst_day_return": -0.02,
        "maximum_absolute_net_exposure": 0.40,
        "market_beta": 0.30,
    }
    # Pass-2 anchored verifier: every DESIGN-DECLARED fold must be present with a finite net,
    # crisis-passing gates and drawdown — the fixture mirrors the real receipt shape (fold-1..10).
    fold_blocks = {
        fid: {
            "gates": {"status": "passed" if (passed or not fid.endswith("-2")) else "failed"},
            "net_return": 0.02 if passed else -0.05,
            "maximum_hourly_drawdown": 0.05,
        }
        for fid in [f["id"] for f in _feas_design()["evaluation"]["folds"]]
    }
    return dict(
        folds=fold_blocks,
        phases={phase: block},
        generalization=dict(
            status="passed" if passed else "failed",
            checks={
                "all_fold_risk_activity_costs": True,
                "positive_fold_fraction": passed,
                "crisis_fold_resilience": passed,
                "bear_fold_resilience": passed,
                "full_account_safety": True,
                "carried_account_drawdown": True,
                "complete_account_survived": True,
                "development": passed,
            },
        ),
        account_halted=False, account_ruined=False, operational_halt=False,
    )


def test_v64_certificate_cost_aware_positive_fold_floor():
    # V64-B: base-cost scenario keeps the 62.5% bar; a doubled-cost scenario clears at the
    # explicit 50% stress floor and still refuses at 3/8. The anchored verifier must mirror the
    # grader exactly here, or a tamper-free receipt re-derives to a different verdict than the
    # grader issued.
    from crypto_trade.tournament.v64 import feasibility as F

    design = _feas_design()
    th = design["evaluation"]["thresholds"]
    assert th["minimum_positive_fold_fraction"] == 0.625
    assert th["minimum_positive_fold_fraction_stress"] == 0.5

    ids = [f["id"] for f in design["evaluation"]["folds"]]
    assert len(ids) == 10

    def scen(mult, positives):
        nets = [0.010 if (i + 1) in positives else -0.010 for i in range(len(ids))]
        folds = {
            ids[i]: {
                "gates": {"status": "passed"},
                "net_return": nets[i],
                "maximum_hourly_drawdown": 0.05,
            }
            for i in range(len(ids))
        }
        return {
            "cost_multiplier": mult,
            "folds": folds,
            "phases": {"development": {"gates": {"status": "passed"}}},
            "generalization": {"status": "passed",
                               "checks": {"positive_fold_fraction": True,
                                          "crisis_fold_resilience": True}},
            "account_halted": False,
            "account_ruined": False,
            "operational_halt": False,
        }

    def artifact(scenarios):
        return {"numerical_status": "passed", "scenarios": scenarios}

    # 7/10 positive at 1x (exactly the 62.5% base bar; every crisis fold -1.0% is inside the
    # 2.25% per-fold budget and the set lands well inside the 3% crisis-set budget).
    ok1 = scen(1.0, {1, 2, 3, 4, 6, 8, 10})
    assert F._derive_artifact_verdict(artifact({"cost-1.0": ok1}), design) is True
    # 5/10 positive at 2x: passes the explicit 50% stress floor.
    ok2 = scen(2.0, {1, 3, 5, 7, 9})
    assert F._derive_artifact_verdict(artifact({"cost-1.0": ok1, "cost-2.0": ok2}), design) is True
    # 4/10 positive at 2x: below even the stress floor.
    bad2 = scen(2.0, {1, 3, 5})
    assert F._derive_artifact_verdict(artifact({"cost-1.0": ok1, "cost-2.0": bad2}), design) is False
    # 6/10 at 1x: the stress floor never leaks into the base-cost scenario (0.60 < 0.625).
    bad1 = scen(1.0, {1, 2, 3, 5, 7, 9})
    assert F._derive_artifact_verdict(artifact({"cost-1.0": bad1}), design) is False


def test_v64_feasibility_engine_certificate_verdicts_and_bindings(tmp_path):
    from crypto_trade.tournament.v64 import feasibility as F

    design = _feas_design()
    seen = []

    def fake_evaluate(source_path, configuration, root, sleeve_family, phase):
        seen.append((sleeve_family, phase, configuration.get("mode")))
        # The two legal archetypes (tilt + carry) pass at BOTH costs; degeneracies fail the
        # scorecard; the NRV shape misses the cost-2.0 sign block.
        passed = configuration.get("mode") in ("tilt", "carry")
        return {
            "scenarios": {sc: _engine_scenario(passed, phase)
                          for sc in ("cost-1.0", "cost-2.0")},
            "numerical_status": "passed" if passed else "failed",
            "stresses": {"shock-1": {"status": "passed"}},
        }

    report = F.feasibility_report(design, None, phases=("development",), evaluate=fake_evaluate)
    assert report["schema"] == "v64.feasibility.engine-1"
    assert report["engine_replay"] is True and report["feasible"] is True
    assert report["nontrivial"] is True  # flat_cash and near_zero failed
    dev = report["books"]["development"]
    assert dev["momentum_tilt"]["passed"] is True
    assert dev["flat_cash"]["passed"] is False and dev["near_zero"]["passed"] is False
    assert report["development_passing_books"] == [
        "carry_harvest",
        "momentum_tilt",
        "momentum_tilt_fast",
    ]
    assert ("trend", "development", "tilt") in seen  # family + phase plumbing reached the grader
    assert dev["momentum_tilt"]["source_review_passed"] is True
    assert dev["momentum_tilt"]["scorecard_status"] == "passed"
    assert dev["flat_cash"]["scorecard_failures"]  # grader's own failure tokens ride the cert

    path = tmp_path / "feasibility.json"
    path.write_text(json.dumps(report))
    ok = F.verify_certificate(design, path, require_artifacts=False)
    assert ok["ok"] is True, ok
    assert ok["passing_books"] == sorted(
        {"carry_harvest", "momentum_tilt", "momentum_tilt_fast"}
    )
    # A1 ≥2 law: exactly one legal passing witness must NOT certify the ladder.
    # (R6: the witness set carries two tilt shapes; only one is made to pass here.)
    def _one_tilt(cfg):
        return cfg.get("mode") == "tilt" and cfg.get("vol_target") == 0.18

    only_one = F.feasibility_report(
        design, None, phases=("development",),
        evaluate=lambda sp, cfg, root, fam, ph: {
            "scenarios": {sc: _engine_scenario(_one_tilt(cfg), ph)
                          for sc in ("cost-1.0", "cost-2.0")},
            "numerical_status": "passed" if _one_tilt(cfg) else "failed"})
    assert only_one["feasible"] is False and only_one["nontrivial"] is True
    one_path = tmp_path / "feasibility-one.json"
    one_path.write_text(json.dumps(only_one))
    one_check = F.verify_certificate(design, one_path, require_artifacts=False)
    assert one_check["ok"] is False and any(
        p.startswith("fewer_than_two_legal_witnesses_pass") for p in one_check["problems"]
    ), one_check
    # B8: any hand-edit of the verdict fields unbinds via the digest-free content checks below
    tampered = json.loads(path.read_text())
    tampered["engine_replay"] = False
    path.write_text(json.dumps(tampered))
    assert "certificate_is_not_engine_replay" in F.verify_certificate(design, path)["problems"]
    tampered["engine_replay"] = True
    tampered["books"]["development"]["near_zero"]["passed"] = True
    path.write_text(json.dumps(tampered))
    assert "near_zero_degeneracy_passes_the_law" in F.verify_certificate(design, path)["problems"]
    tampered["books"]["development"]["near_zero"]["passed"] = False
    tampered["books"]["development"]["momentum_tilt"]["source_review_passed"] = False
    path.write_text(json.dumps(tampered))
    assert "witness_failed_ast_review:momentum_tilt" in \
        F.verify_certificate(design, path)["problems"]
    tampered["books"]["development"]["momentum_tilt"]["source_review_passed"] = True
    tampered["feasible"] = False
    path.write_text(json.dumps(tampered))
    assert "not_feasible" in F.verify_certificate(design, path)["problems"]
    # stale design (any budget tweak) unbinds the certificate
    stale = json.loads(json.dumps(design))
    stale["regimes"]["risk_budget"]["net_ceiling"] = 0.44
    path.write_text(json.dumps(report))
    assert "digest_not_bound_to_this_design" in F.verify_certificate(stale, path)["problems"]
    # missing certificate blocks the freeze
    assert F.verify_certificate(design, tmp_path / "nope.json")["ok"] is False


def test_v64_envelope_publishes_law_constants_only():
    from crypto_trade.tournament.v64 import feasibility as F

    report = {
        "feasible": True,
        "books": {"development": {
            "hybrid_gated_vol": {"passed": True, "sharpe": 1.3, "rally_capture_max": 0.83},
            "flat_cash": {"passed": False, "sharpe": 0.0},
        }},
    }
    env = F.envelope_from_report(_feas_design(), report)
    # leakage review: the envelope is ONLY frozen law constants — no verdict, no book identity,
    # no demonstrated tape headroom (those live in the organizer-side certificate, never prompts).
    assert "feasible" not in env and "reference_book" not in env
    assert "demonstrated_rally_capture_max" not in env
    assert env["max_net_exposure"] == 0.45 and env["max_beta"] == 0.5
    assert env["rally_capture_required"] == 0.25
    assert env["rally_raw_capture_floor"] == 0.08 and env["min_vol_footprint"] == 0.05
    assert set(env) == {
        "max_net_exposure", "max_beta", "rally_capture_required", "rally_raw_capture_floor",
        "rally_windows_required_fraction", "rally_hard_loss_floor", "min_vol_footprint",
        "chop_alpha_tolerance", "chop_absolute_floor", "crash_dd_limit", "crash_worst_day_limit",
    }


# 6. I5: the round prompt publishes the achievable envelope from the SAME RiskBudget the grader
#    uses, and the stale V58 absolute 'ret >= 0' rally phrasing must be gone.
def test_v64_round_prompt_publishes_envelope_from_live_budget():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "run_v64", ROOT / "tools/run_v64_hermes_tournament.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    blk = mod._envelope_block()
    # B5: the envelope must render the DESIGN's budget, not the code defaults — assert equality
    # with risk_budget_from_design on the real frozen design.json of this edition.
    import dataclasses
    import json as _json
    design = _json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    b = regime_evaluation.risk_budget_from_design(design)
    assert mod._live_budget() == b
    assert f"{b.net_ceiling * 100:g}%" in blk
    assert f"{b.rally_min_raw_capture * 100:g}%" in blk  # B1 floor published
    assert f"{b.min_vol_footprint * 100:g}%" in blk  # B2 footprint published
    assert "AGGREGATED" in blk and "beta-matched ALPHA" in blk
    assert "ret >= 0" not in blk  # no phantom absolute rally bar
    # leakage review M2: no feasibility verdict, no reference-book recipe in participant prompts
    low = blk.lower()
    for banned in ("proven", "satisfiable", "dual_window_vol", "reference book",
                   "sufficient to satisfy"):
        assert banned not in low, banned
    fam = mod.templates.STRATEGY_FAMILIES[0].name
    p = mod.build_prompt("team-01", fam, "SCOPE TEST", 1, 3, 90)
    assert "ACHIEVABLE ENVELOPE" in p and "ret >= 0" not in p


# 7. B2: a book that barely moves must fail the risk budget (participation is an obligation).
def test_v64_near_zero_book_fails_vol_footprint_floor():
    rng = np.random.default_rng(57)
    basket = _equity_from_returns(rng.normal(0.0002, 0.02, 365))
    near = _equity_from_returns(rng.normal(1e-7, 1e-8, 365))
    win = regimes.RegimeWindow(near.index[0], near.index[120], "chop", 0.0, 0.0)
    result = regimes.qualify_regimes(near, basket, [win], regimes.RiskBudget(), net_exposure=0.0)
    assert "vol_footprint_floor" in result["risk"]["failures"]
    assert result["risk"]["vol_footprint"] < regimes.RiskBudget().min_vol_footprint
    assert not result["passed"]


# 8. B3: the chop sleeve clamps the per-window beta to the period budget, so a book cannot bank
#    an unbounded window regression to excuse a large losing position in rising chop.
def test_v64_chop_sleeve_clamps_window_beta_to_budget():
    rng = np.random.default_rng(59)
    b_r = rng.normal(0.002, 0.01, 91)  # rising chop block: basket ~ +20%
    basket = _equity_from_returns(b_r)
    # leveraged short-ish construction: per-window beta far above the cap, badly negative return
    book = _equity_from_returns(-3.0 * b_r)
    win = regimes.RegimeWindow(basket.index[0], basket.index[85], "chop", 0.0, 0.0)
    budget = regimes.RiskBudget()  # beta_ceiling 0.50
    v = regimes.regime_gates(book, basket, [win], budget)[0]
    expected = -budget.beta_ceiling * v["basket_return"]  # clamped, not -3.0x
    assert v["chop_expected_sleeve"] == pytest.approx(expected)
    assert "chop_alpha_miss" in v["failures"]  # the clamp keeps the obligation binding
    # and the raw (unclamped) sleeve would have excused the loss: prove the difference binds
    assert v["book_return"] < -budget.chop_alpha_tolerance * max(v["basket_return"], 0.0)


# 9. B4: rally aggregation under the FROZEN DESIGN budget (0.667): 3 windows -> 2 required, a
#    single soft miss survives. ceil() semantics would demand 3/3 (the V58 trap).
def test_v64_rally_aggregation_uses_frozen_design_budget_rounding():
    import json as _json
    design = _json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    budget = regime_evaluation.risk_budget_from_design(design)
    rows = [
        dict(regime="rally", passed=True, capture_met=True),
        dict(regime="rally", passed=True, capture_met=True),
        dict(regime="rally", passed=True, capture_met=False),  # one soft miss
    ]
    summary = regimes.regime_summary(rows, budget)
    assert summary["rally"]["capture_required"] == 2
    assert summary["rally"]["passed"] is True
    # 2 soft misses out of 3 -> fails
    rows[1]["capture_met"] = False
    assert regimes.regime_summary(rows, budget)["rally"]["passed"] is False


# 10. B6: a not_run scorecard must hard-fail the phase gate (no silent pass on missing data).
def test_v64_not_run_scorecard_fails_phase_gate():
    from crypto_trade.tournament.v64 import generalization

    structural = {"checks": {}, "failures": []}
    sign = {"status": "passed"}
    for status in ("not_run", "missing-any"):
        gate = generalization.scorecard_gate(
            structural, {"status": status, "failures": []}, sign
        )
        assert gate["status"] == "failed"
        assert f"scorecard:{status}" in gate["failures"]
        assert gate["checks"]["regime_scorecard"] is False


# 10b. B6: NaN-sparsified reporting inside a phase can no longer dodge the scorecard.
def test_v64_sparse_phase_book_fails_coverage_floor():
    import pandas as _pd
    from crypto_trade.tournament.v64 import regime_evaluation as RE

    design = _feas_design()
    period = design["calendar"]["development"]
    idx = _pd.date_range(period["start"], period["end"], freq="D", inclusive="left")
    rng = np.random.default_rng(61)
    basket = _pd.Series((1.0 + _pd.Series(rng.normal(0.001, 0.02, len(idx)))).cumprod(), index=idx)
    sparse = _pd.Series(np.nan, index=idx)
    sparse.iloc[:20] = rng.normal(0.001, 0.02, 20)  # reports only ~6% of the phase
    card = RE.phase_scorecard(None, design, sparse, period=period, basket=basket)
    assert card["status"] == "not_run"
    gate = _scorecard_gate_stub(card)
    assert gate["status"] == "failed"


def _scorecard_gate_stub(card):
    from crypto_trade.tournament.v64 import generalization

    return generalization.scorecard_gate(
        {"checks": {}, "failures": []}, card, {"status": "passed"}
    )


# (V64-A1) The old B7 test of the toy ``_completed_labels`` helper is deleted WITH the toy: in the
# engine-replay law, causality is structural — the coupled engine feeds every decision only
# bars available at t-1 from the causal store, so no feasibility-side label helper exists to test.
# Causal-labelling of the tape itself remains covered by regime_evaluation's window/classifier tests.



# B3: crash-like chop waiver — a chop block whose basket V (rise then deep slide) must not
# demand impossible alpha from a book that legally de-risked into the slide.
def _waiver_tape():
    import numpy as np
    rng = np.random.default_rng(63)
    flat = rng.normal(0.0, 0.004, 20)            # block 1 day 1-20:  sideways
    up = rng.normal(0.0074, 0.011, 30)           # day 21-50:        +25%
    down = rng.normal(-0.0058, 0.011, 41)        # day 51-91:        -27% -> net ~+8.6%, dd ~21% -> chop
    basket_r = np.concatenate([flat, up, down])
    # Book rides 0.30 beta through the rise, then de-risks to a flat slide and finishes ~-1%:
    # ~2pp BELOW its beta-matched sleeve (a pure alpha miss) but far inside the -5% floor.
    book_r = np.concatenate([0.30 * flat, 0.30 * up, np.full(41, -0.0028) + rng.normal(0, 0.0015, 41)])
    basket = _equity_from_returns(basket_r)
    book = _equity_from_returns(book_r)
    windows = regimes.classify_regimes(basket, block_days=91, crash_drawdown=0.35,
                                       crash_return=-0.15, rally_gain=0.20)
    return book, basket, windows


def test_v64_chop_crash_like_waiver_binds_and_proves():
    book, basket, windows = _waiver_tape()
    assert windows[0].regime == "chop"
    budget = regimes.RiskBudget()
    assert budget.chop_crash_like_drawdown == 0.15
    fb = walkforward.walk_forward_feedback(book, basket, windows, budget,
                                           visible_end=basket.index[-1], net_exposure=0.10)
    cw = [w for w in fb["windows"] if w["regime"] == "chop"][0]
    assert cw["basket_drawdown"] >= budget.chop_crash_like_drawdown
    assert cw["chop_alpha_waived"] is True
    assert cw["passed"] is True
    assert "chop_alpha_miss" not in cw["failures"]
    assert "chop_large_loss" not in cw["failures"]
    # Control: with the waiver disabled (threshold above this tape's V) the same book FAILS alpha.
    strict = regimes.RiskBudget(chop_crash_like_drawdown=0.40)
    fb2 = walkforward.walk_forward_feedback(book, basket, windows, strict,
                                            visible_end=basket.index[-1], net_exposure=0.10)
    cw2 = [w for w in fb2["windows"] if w["regime"] == "chop"][0]
    assert cw2["chop_alpha_waived"] is False
    assert "chop_alpha_miss" in cw2["failures"]
    # The rendered feedback must show the waiver explicitly (I4: grader path, visible).
    assert "WAIVED" in walkforward.render_feedback(fb)


def test_v64_waiver_never_escapes_large_loss_floor():
    import numpy as np
    book, basket, windows = _waiver_tape()
    rng = np.random.default_rng(64)
    br = book.pct_change().fillna(0).to_numpy()
    # Same rise, but the slide keeps bleeding: book finishes ~-6% — under the -5% floor.
    bad_r = np.concatenate([br[:50], np.full(41, -0.0042) + rng.normal(0, 0.0015, 41)])
    bad = _equity_from_returns(bad_r)
    fb = walkforward.walk_forward_feedback(bad, basket, windows, regimes.RiskBudget(),
                                           visible_end=basket.index[-1], net_exposure=0.10)
    cw = [w for w in fb["windows"] if w["regime"] == "chop"][0]
    assert cw["chop_alpha_waived"] is True
    assert "chop_large_loss" in cw["failures"]


# --------------------------------------------------------------------------- pass-1 F2/F3
def test_v64_certificate_f2_grader_verdict_is_the_law(tmp_path):
    """The run7/run8 false-positive shape: every per-scenario obligation the certificate used to
    read passes, yet the grader's own numerical_status says FAILED. That witness must NOT pass."""
    from crypto_trade.tournament.v64 import feasibility as F

    design = _feas_design()

    def grader_says_no(sp, cfg, root, fam, ph):
        ok = cfg.get("mode") in ("tilt", "carry")
        return {
            "scenarios": {sc: _engine_scenario(ok, ph) for sc in ("cost-1.0", "cost-2.0")},
            "numerical_status": "failed",  # the exact divergence: subset green, summary red
            "stresses": {"shock-1": {"status": "passed"}},
        }

    report = F.feasibility_report(design, None, phases=("development",), evaluate=grader_says_no)
    assert report["feasible"] is False
    row = report["books"]["development"]["momentum_tilt"]
    assert row["passed"] is False
    assert row["obligations"]["folds"] and row["obligations"]["phase_gate"]
    assert row["obligations"]["grader"] is False


def test_v64_certificate_f3_artifact_chain_blocks_self_attestation(tmp_path):
    """A passing row must walk back to a sealed replay receipt; hand-written certificates die."""
    from crypto_trade.tournament.v64 import feasibility as F
    from crypto_trade.tournament.v9.artifacts import digest

    design = _feas_design()

    def good(sp, cfg, root, fam, ph):
        ok = cfg.get("mode") in ("tilt", "carry")
        rep = {
            "phase": "development",
            "scenarios": {sc: _engine_scenario(ok, ph) for sc in ("cost-1.0", "cost-2.0")},
            "numerical_status": "passed" if ok else "failed",
            "stresses": {"shock-1": {"status": "passed"}},
        }
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
            # Real receipts carry per-book identity and bind the exact design/generation,
            # so the fixture respects the pass-2 uniqueness + anchoring laws.
            rep["book_identity"] = {"witness": root.name}
            rep["binding"] = {
                "design": F.design_digest(design),
                "data": design["data"]["identity"],
            }
            rep["identity"] = digest(rep)
            (root / "report.json").write_text(json.dumps(rep))
            # Mirror the production receipt seal (replay writer seals report.json 0o400).
            os.chmod(root / "report.json", 0o400)
        return rep

    work = tmp_path / "work"
    report = F.feasibility_report(design, None, phases=("development",), evaluate=good,
                                  work_root=work)
    cert = tmp_path / "feasibility.json"
    cert.write_text(json.dumps(report))
    checked = F.verify_certificate(design, cert)  # default: artifacts REQUIRED
    assert checked["ok"] is True, checked

    # (1) hand-written: strip the artifact bindings -> refused.
    hand = json.loads(cert.read_text())
    for row in hand["books"]["development"].values():
        for key in ("report_rel", "report_sha256", "report_identity"):
            row.pop(key, None)
    hand["work_root"] = None
    hp = tmp_path / "hand.json"
    hp.write_text(json.dumps(hand))
    hc = F.verify_certificate(design, hp)
    assert hc["ok"] is False
    # Pass-2 anchoring names the failure per family: an unbound row (no report_rel) dies even
    # earlier than the artifact walk. Either way the hand-written certificate must be refused.
    assert any(
        p.startswith(("witness_row_unbound", "witness_artifact_unverified"))
        for p in hc["problems"]
    ), hc

    # (2) tampered receipt bytes -> sha mismatch on the walk. The seal normally refuses this
    # write outright; emulate a full-privilege replacement to pin the digest layer too.
    victim = work / "replay" / "development" / "momentum_tilt" / "report.json"
    victim.chmod(0o600)
    victim.write_text(victim.read_text().replace("passed", "pasSed"))
    victim.chmod(0o400)
    tc = F.verify_certificate(design, cert)
    assert tc["ok"] is False
    assert any("artifact_sha256_mismatch" in p for p in tc["problems"]), tc


def test_v64_certificate_pass2_forgery_families_all_refused(tmp_path):
    """Adversarial pass-2 F1/F2 verbatim: genuine receipts + flipped row flags, fabricated
    receipts whose digest is recomputed, and shared identities must ALL die."""
    from crypto_trade.tournament.v64 import feasibility as F
    from crypto_trade.tournament.v9.artifacts import digest

    design = _feas_design()

    def good(sp, cfg, root, fam, ph):
        ok = cfg.get("mode") in ("tilt", "carry")
        rep = {
            "phase": "development",
            "scenarios": {sc: _engine_scenario(ok, ph) for sc in ("cost-1.0", "cost-2.0")},
            "numerical_status": "passed" if ok else "failed",
            "stresses": {"shock-1": {"status": "passed"}},
        }
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
            rep["book_identity"] = {"witness": root.name}
            rep["binding"] = {
                "design": F.design_digest(design),
                "data": design["data"]["identity"],
            }
            rep["identity"] = digest(rep)
            (root / "report.json").write_text(json.dumps(rep))
            # Mirror the production receipt seal (replay writer seals report.json 0o400).
            os.chmod(root / "report.json", 0o400)
        return rep

    work = tmp_path / "work"
    report = F.feasibility_report(design, None, phases=("development",), evaluate=good,
                                  work_root=work)
    cert = tmp_path / "feasibility.json"
    cert.write_text(json.dumps(report))
    assert F.verify_certificate(design, cert)["ok"] is True  # genuine baseline

    # F1: flip `passed` on the FAILED witnesses without touching receipts.
    flip = json.loads(cert.read_text())
    flipped = 0
    for name, row in flip["books"]["development"].items():
        if name in ("template_nrv", "momentum_tilt"):
            row["passed"] = True
            row["numerical_status"] = "passed"
            flipped += 1
    assert flipped == 2
    fp = tmp_path / "flip.json"
    fp.write_text(json.dumps(flip))
    fc = F.verify_certificate(design, fp)
    assert fc["ok"] is False, fc
    assert any("row_passed_flag_not_reproducible_from_artifact" in p for p in fc["problems"]), fc

    # F2a: one genuine passing receipt backing BOTH passing rows (identity reuse).
    reuse = json.loads(cert.read_text())
    tilt_row = reuse["books"]["development"]["momentum_tilt"]
    carry_row = reuse["books"]["development"]["carry_harvest"]
    for key in ("report_rel", "report_sha256", "report_identity"):
        carry_row[key] = tilt_row[key]
    rp = tmp_path / "reuse.json"
    rp.write_text(json.dumps(reuse))
    rc = F.verify_certificate(design, rp)
    assert rc["ok"] is False, rc
    assert any("artifact_identity_reused_across_rows" in p for p in rc["problems"]), rc

    # F2b: fabricated receipt for a failing witness.
    fab = json.loads(cert.read_text())
    nrv_path = work / "replay" / "development" / "template_nrv" / "report.json"
    # (i) the seal itself: a direct overwrite of a sealed 0o400 receipt fails at the FS layer
    # (this is the write-once law that killed run5's silent-rewrite bug).
    with pytest.raises(PermissionError):
        nrv_path.write_text(json.dumps(fab))
    # (ii) delete-and-recreate with a recomputed digest: the replacement is a plain writable
    # file, and the verifier's seal law rejects it.
    nrv_path.unlink()
    forged = {
        "phase": "development",
        "numerical_status": "passed",
        "scenarios": {sc: _engine_scenario(True, "development")
                      for sc in ("cost-1.0", "cost-2.0")},
        "stresses": {"shock-1": {"status": "passed"}},
        "book_identity": {"witness": "template_nrv"},
    }
    forged["binding"] = {"design": fab["design_digest"], "data": design["data"]["identity"]}
    forged["identity"] = digest(forged)
    nrv_path.write_text(json.dumps(forged))  # 0o600 fresh write — NOT the seal shape
    import hashlib
    nrv = fab["books"]["development"]["template_nrv"]
    nrv["passed"] = True
    nrv["numerical_status"] = "passed"
    nrv["report_identity"] = forged["identity"]
    nrv["report_sha256"] = hashlib.sha256(nrv_path.read_bytes()).hexdigest()
    fp2 = tmp_path / "fab.json"
    fp2.write_text(json.dumps(fab))
    vc = F.verify_certificate(design, fp2)
    assert vc["ok"] is False, vc
    assert any("artifact_unsealed" in p for p in vc["problems"]), vc
    # Residual class (documented law): a forger with FULL write access to work_root could
    # recreate the whole tree sealed and consistent; that class is refused operationally by the
    # freeze-time receipt replay re-derivation and by the certificate digest landing in git.


def test_v64_f5_numeric_tokens_in_strings_count_against_the_cap():
    from crypto_trade.tournament.v64.anti_overfit import count_tunable_params

    smuggled = {"family": "trend",
                "recipe": "lookback=672,horizon=168,per_side=8,stop=3.0,soft_dd=0.04"}
    assert count_tunable_params(smuggled) == 5
    clean = {"family": "trend", "mode": "tilt", "vol_target": 0.12}
    assert count_tunable_params(clean) == 1
    # The kit-side duplicate (check_lane embedded script) must keep the same rule.
    from crypto_trade.tournament.v64 import export as _ex
    src = _ex.CHECK_LANE_SCRIPT
    assert "count_tunable(value)" in src and r"-?\d+(?:\.\d+)?" in src


def test_v64_f7_sign_not_run_is_a_failure_not_a_pass():
    from crypto_trade.tournament.v64.generalization import scorecard_gate

    structural = {"checks": {"account_safety": True, "turnover": True}, "failures": []}
    card = {
        "status": "passed",
        "windows": [dict(regime="chop", passed=True, failures=[]),
                    dict(regime="crash", passed=True, failures=[])],
        "regimes": {"chop": {"passed": True, "windows": 1},
                    "crash": {"passed": True, "windows": 1},
                    "rally": {"passed": True, "windows": 0}},
        "risk": {"passed": True, "failures": []},
    }
    sign_not_run = {"status": "not_run", "blocks": 1, "positive_blocks": 0,
                    "positive_fraction": None, "minimum_positive_fraction": 0.6}
    out = scorecard_gate(structural, card, sign_not_run)
    assert out["status"] == "failed"
    assert any(f.startswith("sign_test:not_run") for f in out["failures"])
    # A genuinely failed sign block keeps its detailed token, without duplicating the generic one.
    sign_failed = {"status": "failed", "blocks": 4, "positive_blocks": 2,
                   "positive_fraction": 0.5, "minimum_positive_fraction": 0.6}
    out2 = scorecard_gate(structural, card, sign_failed)
    assert out2["status"] == "failed"
    assert [f for f in out2["failures"] if f.startswith("sign_test:")] == ["sign_test:2/4<0.60"]


# ---------------------------------------------------------------- R5-B (2026-12-26, option B)


def _r5_thr(**over):
    thr = dict(
        maximum_drawdown=0.12,
        maximum_worst_day_loss=0.04,
        minimum_active_hour_fraction=0.10,
        maximum_annual_turnover=104.0,
        maximum_annual_fill_cost_fraction=0.05,
        maximum_symbol_gross_share=0.15,
        minimum_effective_breadth=4.0,
        maximum_absolute_net_exposure=0.5,
        maximum_market_beta=0.5,
        maximum_underwater_hours=13140.0,
    )
    thr.update(over)
    return thr


def _r5_block(**over):
    rep = dict(
        maximum_hourly_drawdown=0.05,
        worst_day_return=-0.01,
        active_hour_fraction=0.5,
        halted=False,
        ruined=False,
        annualized_one_way_turnover=10.0,
        annualized_fill_cost_fraction=0.01,
        maximum_symbol_gross_share=0.10,
        mean_effective_breadth=10.0,
        maximum_absolute_net_exposure=0.3,
        maximum_declared_net_exposure=0.3,
        market_beta=None,
        maximum_underwater_hours=1000.0,
        net_return=0.0,
        net_sharpe=0.0,
        uncertainty=None,
    )
    rep.update(over)
    return rep


def test_v64_r5b_fold_sleeve_cuts_both_ways():
    """Sleeve fold wins must punish tape-luck AND free absolute-negative passes."""
    from crypto_trade.tournament.v64.generalization import fold_gates

    thr = _r5_thr(fold_reference="sleeve")
    thr_legacy = dict(thr)
    thr_legacy.pop("fold_reference")
    crash_fold = _r5_block(net_return=-0.10, net_sharpe=-1.0, market_beta=0.3,
                           basket_net_return=-0.578)
    # sleeve 0.3 x -57.8% = -17.34%: losing 10% BEATS the sleeve your beta rode.
    assert fold_gates(crash_fold, thr)["positive"] is True
    assert fold_gates(crash_fold, thr_legacy)["positive"] is False  # legacy absolute
    short_ride = _r5_block(net_return=0.08, net_sharpe=1.0, market_beta=-0.25,
                           basket_net_return=-0.578)
    # sleeve -0.25 x -57.8% = +14.45%: +8% on a book that was short the crash LAGS its beta.
    assert fold_gates(short_ride, thr)["positive"] is False
    assert fold_gates(short_ride, thr_legacy)["positive"] is True
    missing = _r5_block(net_return=0.05, net_sharpe=1.0, market_beta=0.0)
    assert fold_gates(missing, thr)["positive"] is False  # fail-closed without basket evidence
    assert fold_gates(missing, thr)["fold_reference"] == "sleeve"


def test_v64_r5b_underwater_is_relative_to_the_tape():
    from crypto_trade.tournament.v64.generalization import _underwater_check

    sleeve = _r5_thr(underwater_reference="sleeve")
    legacy = dict(sleeve)
    legacy.pop("underwater_reference")
    assert _underwater_check({"maximum_underwater_hours": 60000.0,
                              "basket_underwater_hours": 59000.0}, sleeve) is True
    assert _underwater_check({"maximum_underwater_hours": 40000.0,
                              "basket_underwater_hours": 1000.0}, sleeve) is False
    assert _underwater_check({"maximum_underwater_hours": 40000.0}, sleeve) is False
    assert _underwater_check({"maximum_underwater_hours": 12000.0}, legacy) is True
    assert _underwater_check({"maximum_underwater_hours": 14000.0}, legacy) is False
    assert _underwater_check({"maximum_underwater_hours": 14000.0,
                              "basket_underwater_hours": 99000.0}, legacy) is False  # ignored


def test_v64_r5b_block_sign_sleeve_vs_absolute():
    """A positive-alpha book on a collapsing tape: absolute FAILS, vol-matched sleeve PASSES."""
    from crypto_trade.tournament.v64.generalization import block_sign_reliability

    rng = np.random.default_rng(20261226)
    idx = pd.date_range("2024-01-01", periods=273, freq="D", tz="UTC")
    m = rng.normal(-0.02, 0.02, size=273)  # basket: hard crash tape
    b = 0.5 * m + 0.004  # book: half-beta, REAL positive daily alpha -> absolute-negative blocks
    book = pd.Series(b, index=idx)
    basket = pd.Series(m, index=idx)
    period = {"start": "2024-01-01T00:00:00Z", "end": "2024-10-01T00:00:00Z"}
    rule_abs = {"block_weeks": 13, "minimum_positive_fraction": 0.6}
    rule_sleeve = dict(rule_abs, reference="sleeve")
    absolute = block_sign_reliability(book, period=period, rule=rule_abs)
    sleeve = block_sign_reliability(book, period=period, rule=rule_sleeve, basket_daily=basket)
    assert absolute["status"] == "failed" and absolute["positive_blocks"] == 0
    assert sleeve["status"] == "passed" and sleeve["positive_blocks"] == sleeve["blocks"]
    assert sleeve["reference"] == "sleeve"
    naked = block_sign_reliability(book, period=period, rule=rule_sleeve)
    assert naked["status"] == "failed"  # sleeve mode without a basket fails closed


def test_v64_r5b_tier_folds_uses_fold_outcome_crash_rule():
    import importlib.util
    from pathlib import Path as _P

    spec = importlib.util.spec_from_file_location(
        "b64d", str(_P(__file__).resolve().parents[3] / "tools" / "build_v64_design.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # fold-1 (91d): straight -20% -> crisis. fold-2 (91d): V to -37.5% dd ending +5% net ->
    # NOT crisis (the rule demands net<0 alongside the deep dd) and NOT bear (net up).
    # fold-3 (182d): drifts to -8% with shallow dd -> bear.
    f1 = np.linspace(1.0, 0.80, 91)
    f2 = np.concatenate([np.linspace(0.80, 0.50, 46), np.linspace(0.52, 0.84, 45)])
    f3 = np.linspace(0.84, 0.77, 182)
    idx = pd.date_range("2025-01-06", periods=len(f1) + len(f2) + len(f3), freq="D", tz="UTC")
    basket = pd.Series(np.concatenate([f1, f2, f3]), index=idx)
    folds = [
        {"id": "fold-1", "start": str(idx[0].date()), "end": str(idx[90].date())},
        {"id": "fold-2", "start": str(idx[91].date()), "end": str(idx[181].date())},
        {"id": "fold-3", "start": str(idx[182].date()), "end": str(idx[-1].date())},
    ]
    crisis, bear = mod.tier_folds(folds, [], basket, crash_return=-0.15, crash_drawdown=0.35)
    assert crisis == ["fold-1"]
    assert bear == ["fold-3"]  # fold-2 bounced net-positive: not crisis, not bear


def test_v64_r5b_design_rejects_bogus_reference_selectors():
    from crypto_trade.tournament.v64 import design as D

    raw = json.loads(
        (Path(__file__).resolve().parents[3] / "tournament" / "top40-v64" / "design.json").read_text()
    )
    raw["evaluation"]["thresholds"]["fold_reference"] = "vibes"
    with pytest.raises(ValueError):
        D.validate_design(raw, require_frozen=False)


# ---------------------------------------------------------------- V64 R6 (el episode scoping)

def _synthetic_stress_run(path_values, start="2022-07-29T00:00:00Z", freq="h"):
    """Minimal run stand-in exposing only simulation.hourly_equity (what R6 reads)."""
    import types

    idx = pd.date_range(start, periods=len(path_values), freq=freq, tz="UTC")
    marks = pd.Series([float(v) for v in path_values], index=idx)
    sim = types.SimpleNamespace(hourly_equity=marks)
    return types.SimpleNamespace(simulation=sim)


def test_v64_r6_episode_dd_is_window_scoped_not_chronic():
    # Reviewer-found hole, now pinned behaviorally: chronic slide to 88 BEFORE the window plus
    # exactly 10% damage INSIDE it -> whole-path dd 22% fails the old check; episode passes.
    from crypto_trade.tournament.v64.qualification import _episode_drawdown

    # Hourly marks from 2022-07-29T00:00Z. Window: 07-31T04:00 -> 08-08T12:00.
    pre = list(np.linspace(100.0, 88.0, 53))              # ..07-31T04:00 (opening mark 88)
    slide = list(np.linspace(88.0, 79.2, 169))[1:-1]      # ..08-07T04:00 (10% inside window)
    flat = [79.2] * 33                                    # ..08-08T12:00 (window end)
    tail = [78.0] * 12                                    # chronic damage AFTER the window
    run = _synthetic_stress_run(pre + slide + flat + tail)
    lo = pd.Timestamp("2022-07-31T04:00:00", tz="UTC")
    hi = pd.Timestamp("2022-08-08T12:00:00", tz="UTC")
    episode_dd = _episode_drawdown(run, lo, hi)
    assert episode_dd == pytest.approx(0.10, abs=0.001)  # window-scoped, under the frozen cap
    whole_path = run.simulation.hourly_equity
    chronic_dd = float(((whole_path.cummax() - whole_path) / whole_path.cummax()).max())
    assert chronic_dd > 0.20  # the OLD whole-path grade would fail this book


def test_v64_r6_episode_dd_still_fails_real_episode_damage():
    from crypto_trade.tournament.v64.qualification import _episode_drawdown

    pre = list(np.linspace(100.0, 100.0, 24 * 3 + 1))
    crash = list(np.linspace(100.0, 83.0, 24 * 4 + 1))[1:]  # 17% damage INSIDE the window
    rest = list(np.linspace(83.0, 84.0, 24 * 30))[1:]       # partial recovery after
    run = _synthetic_stress_run(pre + crash + rest)
    lo = pd.Timestamp("2022-07-31T04:00:00", tz="UTC")
    hi = pd.Timestamp("2022-08-08T12:00:00", tz="UTC")
    assert _episode_drawdown(run, lo, hi) > 0.15  # not vacuous: episode damage still kills


def test_v64_r6_episode_dd_is_total_on_unmeasurable_slices():
    from crypto_trade.tournament.v64.qualification import _episode_drawdown

    lo = pd.Timestamp("2022-07-31T04:00:00", tz="UTC")
    hi = pd.Timestamp("2022-08-08T12:00:00", tz="UTC")
    # Marks start after the window: unmeasurable -> None (check fails closed, never raises).
    run = _synthetic_stress_run([100.0, 101.0, 102.0], start="2022-08-05T00:00:00Z")
    assert _episode_drawdown(run, lo, hi) is None
    # Ruined opening mark: None, not a division blow-up.
    flat = _synthetic_stress_run([0.0] * (24 * 12))
    assert _episode_drawdown(flat, lo, hi) is None
    # NaN on the window slice: None. (k=100h -> 2022-08-02T04:00Z, inside the window.)
    bad = _synthetic_stress_run(
        [100.0 + (float("nan") if k == 100 else 0.0) for k in range(24 * 12)]
    )
    assert _episode_drawdown(bad, lo, hi) is None


def test_v64_r6_el_damage_window_is_episode_scoped_and_clamped():
    from crypto_trade.tournament.v64.design import utc
    from crypto_trade.tournament.v64.qualification import _el_damage_window

    o, e = utc("2021-01-02T00:00:00Z"), utc("2026-12-21T00:00:00Z")
    spec = {"parameters": {"start": "2022-08-01T04:00:00Z", "end": "2022-08-01T12:00:00Z"}}
    lo, hi = _el_damage_window(spec, o, e)
    assert lo == utc("2022-07-31T04:00:00Z")  # episode start minus the 24h lead
    assert hi == utc("2022-08-08T12:00:00Z")  # episode end plus the 168h unwind


def test_v64_r6_el_damage_window_fails_closed():
    from crypto_trade.tournament.v64.design import utc
    from crypto_trade.tournament.v64.qualification import _el_damage_window

    o, e = utc("2021-01-02T00:00:00Z"), utc("2026-12-21T00:00:00Z")
    assert _el_damage_window({}, o, e) is None
    assert _el_damage_window({"parameters": {}}, o, e) is None
    # Unparsable stamps must yield None (fail closed), never raise out of a replay.
    assert _el_damage_window({"parameters": {"start": "yesterday", "end": "today"}}, o, e) is None
    assert _el_damage_window({"parameters": {"start": "2022-08-01T04:00:00", "end": "2022-08-01T12:00:00"}}, o, e) is None
    assert _el_damage_window({"parameters": {"start": "2027-01-01T00:00:00Z",
                                             "end": "2027-01-02T00:00:00Z"}}, o, e) is None
    clamped = _el_damage_window({"parameters": {"start": "2020-12-31T00:00:00Z",
                                                "end": "2021-01-01T00:00:00Z"}}, o, e)
    assert clamped is not None and clamped[0] == o  # origin clamp, still gradeable


def test_v64_r6_live_el_spec_window_is_measurable():
    # The adversarial review's blocker: the FIRST implementation produced an hour-aligned
    # window fed to the day-granular calendar reporter, which rejects it -> every production
    # stress replay would have crashed. The window for the LIVE design spec must resolve and
    # the inline measurer must accept it on a well-formed mark series (no interval() anywhere
    # on this path).
    from crypto_trade.tournament.v64.design import interval, utc
    from crypto_trade.tournament.v64.qualification import _el_damage_window

    el = [s for s in json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
          ["evaluation"]["stresses"] if s["id"] == "execution_liquidity"][0]
    o = utc(json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
            ["calendar"]["training"]["start"])
    e = utc(json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
            ["calendar"]["catchup"]["end"])
    window = _el_damage_window(el, o, e)
    assert window is not None
    lo, hi = window
    assert lo.hour == 4 and hi.hour == 12  # hour-precise: NOT widened to midnight by design
    assert o <= lo < hi <= e
    run = _synthetic_stress_run([100.0 + k * 0.01 for k in range(24 * 400)],
                                start="2022-07-20T00:00:00Z")
    from crypto_trade.tournament.v64.qualification import _episode_drawdown
    assert _episode_drawdown(run, lo, hi) == pytest.approx(0.0, abs=1e-9)


def test_v64_r6_live_el_spec_ceilings_are_frozen_and_grading_is_episode_scoped():
    # The ruling re-scoped what is MEASURED; no published number moved.
    el = [s for s in json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
          ["evaluation"]["stresses"] if s["id"] == "execution_liquidity"][0]
    assert el["maximum_drawdown"] == 0.15
    assert el["maximum_loss"] == 0.15
    src = (ROOT / "src/crypto_trade/tournament/v64/qualification.py").read_text()
    # The el clause keys on family, grades the inline episode dd, fail-closed on unmeasurable.
    assert 'specification.get("family") == "execution_liquidity"' in src
    assert "_episode_drawdown(" in src
    assert "bounded_drawdown=damage_dd is not None" in src
    assert 'result["episode_path"] = dict(' in src
    # The repair must not have been quietly reverted to the calendar reporter for a window
    # that the day-granular reporter rejects (the crash the adversarial review caught).
    assert "period_statistics(\n                    stressed" not in src
