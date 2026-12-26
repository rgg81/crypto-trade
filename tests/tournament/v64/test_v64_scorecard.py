"""V64 mechanism tests: regime scorecard gates, block sign test, all-auto roster design
invariants, stress-lab severity ladder + draws, and the median-of-blocks deep-dive ranker.

All tests are fast and self-contained (no data mount, no kit directory, no engine replay).
"""

from __future__ import annotations

import copy
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v64 import design as D, generalization

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v64_upgrades import _tiny_tape  # shared synthetic tape fixture (stubbed kit modules)


# ---------------------------------------------------------------- block sign reliability

def _daily(start, days, value):
    idx = pd.date_range(start, periods=days, freq="D", tz="UTC")
    return pd.Series([value] * days, index=idx)


def test_block_sign_pass_majority_and_drops_short_tail():
    rule = {"block_weeks": 13, "minimum_positive_fraction": 0.6}
    period = {"start": "2025-07-21T00:00:00Z", "end": "2026-07-21T00:00:00Z"}
    daily = pd.concat([
        _daily("2025-07-21", 91, 0.001),
        _daily("2025-10-20", 91, 0.001),
        _daily("2026-01-19", 91, -0.001),
        _daily("2026-04-19", 91, 0.001),
        _daily("2026-07-19", 2, 0.001),   # trailing stub inside window edge
    ])
    out = generalization.block_sign_reliability(daily, period=period, rule=rule)
    assert out["status"] == "passed"
    assert out["positive_blocks"] >= out["blocks"] * 0.6


def test_block_sign_fails_minority_positive():
    rule = {"block_weeks": 13, "minimum_positive_fraction": 0.6}
    period = {"start": "2025-07-21T00:00:00Z", "end": "2026-07-21T00:00:00Z"}
    daily = pd.concat([
        _daily("2025-07-21", 91, 0.001),
        _daily("2025-10-20", 91, -0.001),
        _daily("2026-01-19", 91, -0.001),
        _daily("2026-04-19", 91, -0.001),
    ])
    out = generalization.block_sign_reliability(daily, period=period, rule=rule)
    assert out["status"] == "failed"


def test_block_sign_requires_majority_rule():
    with pytest.raises(ValueError):
        generalization.block_sign_reliability(
            _daily("2025-07-21", 400, 0.001),
            period={"start": "2025-07-21T00:00:00Z", "end": "2026-07-21T00:00:00Z"},
            rule={"block_weeks": 13, "minimum_positive_fraction": 0.5},
        )


# ---------------------------------------------------------------- scorecard gate

_STRUCTURAL = {"checks": {"drawdown": True, "worst_day": True}, "failures": [], "status": "passed"}
_SIGN_PASS = {"status": "passed", "positive_blocks": 4, "blocks": 4,
              "minimum_positive_fraction": 0.6}


def test_scorecard_gate_all_pass_carries_details():
    card = {"status": "passed", "failures": [], "windows": [{"start": "2025-07-21",
            "end": "2025-10-20", "regime": "chop", "passed": True}]}
    out = generalization.scorecard_gate(_STRUCTURAL, card, _SIGN_PASS,
                                        concentration={"best_block": 2})
    assert out["status"] == "passed"
    assert out["model"] == "regime_scorecard"
    # details ride on PASS too (ranker needs the block table)
    assert out["scorecard_detail"]["windows"]
    assert out["sign_detail"]["positive_blocks"] == 4
    assert out["concentration"] == {"best_block": 2}


def test_scorecard_gate_prefixes_card_and_sign_failures():
    card = {"status": "failed", "failures": ["crash block 2025-10:dd"], "windows": []}
    sign = {"status": "failed", "positive_blocks": 2, "blocks": 5,
            "minimum_positive_fraction": 0.6}
    out = generalization.scorecard_gate(_STRUCTURAL, card, sign)
    assert out["status"] == "failed"
    assert "scorecard:crash block 2025-10:dd" in out["failures"]
    assert any(f.startswith("sign_test:2/5") for f in out["failures"])


# ---------------------------------------------------------------- design invariants

def _frozen_design():
    return json.loads((ROOT / "tournament/top40-v64/design.json").read_text())


def _cal_dates(cal, name):
    block = cal[name]
    if isinstance(block, dict):
        return str(block["start"])[:10], str(block["end"])[:10]
    return str(block[0])[:10], str(block[1])[:10]


def test_design_frozen_calendar_and_scorecard_gates():
    validated = D.validate_design(_frozen_design(), require_frozen=False)
    cal = validated["calendar"]
    assert _cal_dates(cal, "training") == ("2021-10-04", "2026-12-21")
    assert _cal_dates(cal, "development") == _cal_dates(cal, "training"), (
        "V64 wall geography: development IS the visible slice")
    # V64 FORWARD ladder: the sealed gate is entirely future tape (corrected generation
    # a51f2dae ends at the wall 2026-12-21; nothing sealed existed at criteria freeze).
    assert _cal_dates(cal, "holdout") == ("2027-01-18", "2029-01-15")
    assert _cal_dates(cal, "catchup")[0] == "2029-01-22"
    assert _cal_dates(cal, "catchup")[1] == "2029-05-14"
    for name in ("development", "holdout", "catchup"):
        gate = validated["evaluation"]["phase_gates"][name]
        assert gate["model"] == "regime_scorecard"
        assert gate["minimum_net_sharpe"] is None
        assert gate["require_inference"] is False
        assert gate["sign_test"]["block_weeks"] == 13
    th = validated["evaluation"]["thresholds"]
    # R5-B (organizer ruling 2026-12-26, option B): fold-outcome crisis tiering on the corrected
    # generation — a fold is crisis when its basket outcome satisfies the frozen crash rule
    # (return <= -15% OR drawdown >= 35% and net down). On a51f2dae exactly folds 1,2,6,7,8,9
    # qualify; every net-down fold qualifies, so the visible bear set is empty. Fold/block
    # positivity and the underwater clause run sleeve-relative; the crisis-set cap follows the
    # V63 formula 0.0225 x 6 x 2/3 = 0.09.
    assert th["crisis_fold_ids"] == ["fold-1", "fold-2", "fold-6", "fold-7", "fold-8", "fold-9"]
    assert th["bear_fold_ids"] == []
    assert th["fold_reference"] == "sleeve"
    assert th["underwater_reference"] == "sleeve"
    assert float(th["crisis_set_maximum_loss"]) == pytest.approx(0.09)
    for name in ("development", "holdout", "catchup"):
        assert validated["evaluation"]["phase_gates"][name]["sign_test"]["reference"] == "sleeve"
    assert float(th["crisis_fold_maximum_drawdown"]) <= 0.10
    assert Counter(a["model"] for a in validated["roster"]["assignments"]) == Counter(
        {"auto": 12}
    ), "organizer law: every team runs the uniform 'auto' route"


def test_design_scorecard_rejects_absolute_hurdles():
    raw = _frozen_design()
    raw["evaluation"]["phase_gates"]["holdout"]["minimum_net_sharpe"] = 0.5
    with pytest.raises(ValueError, match="forbid absolute Sharpe"):
        D.validate_design(raw, require_frozen=False)


def test_design_scorecard_rejects_ci_inference():
    raw = _frozen_design()
    raw["evaluation"]["phase_gates"]["holdout"]["require_inference"] = True
    with pytest.raises(ValueError, match="forbid absolute Sharpe"):
        D.validate_design(raw, require_frozen=False)


def test_design_crisis_fold_ids_must_exist():
    raw = _frozen_design()
    raw["evaluation"]["thresholds"]["crisis_fold_ids"] = ["fold-99"]
    with pytest.raises(ValueError):
        D.validate_design(raw, require_frozen=False)


def test_design_crisis_folds_require_explicit_loss_budget():
    # V64 redesign: declaring crisis folds without a stated per-fold loss budget is a
    # silent-drift vector — the wall must say what surviving means.
    raw = _frozen_design()
    del raw["evaluation"]["thresholds"]["crisis_fold_maximum_loss"]
    with pytest.raises(ValueError, match="crisis_fold_maximum_loss"):
        D.validate_design(raw, require_frozen=False)
    raw = _frozen_design()
    raw["evaluation"]["thresholds"]["crisis_fold_maximum_loss"] = 0.9
    with pytest.raises(ValueError, match="crisis_fold_maximum_loss"):
        D.validate_design(raw, require_frozen=False)


def test_design_positive_fold_stress_floor_must_be_explicit_and_below_base():
    # V64-B: a doubled-cost scenario may relax the positive-fold bar only through an explicit,
    # lower, in-range stress floor — never implicitly, never above the base floor.
    raw = _frozen_design()
    raw["evaluation"]["thresholds"]["minimum_positive_fold_fraction_stress"] = 0.9
    with pytest.raises(ValueError, match="minimum_positive_fold_fraction_stress"):
        D.validate_design(raw, require_frozen=False)
    raw = _frozen_design()
    raw["evaluation"]["thresholds"]["minimum_positive_fold_fraction_stress"] = 0
    with pytest.raises(ValueError, match="minimum_positive_fold_fraction_stress"):
        D.validate_design(raw, require_frozen=False)
    raw = _frozen_design()
    raw["evaluation"]["thresholds"]["minimum_positive_fold_fraction_stress"] = 0.5
    D.validate_design(raw, require_frozen=False)


def test_design_sign_rule_requires_majority():
    raw = _frozen_design()
    raw["evaluation"]["phase_gates"]["development"]["sign_test"][
        "minimum_positive_fraction"] = 0.5
    with pytest.raises(ValueError, match="majority-positive"):
        D.validate_design(raw, require_frozen=False)


# ---------------------------------------------------------------- stress lab v2

def test_stress_scenarios_and_classes_are_complete():
    _tiny_tape()  # registers t14data/t62sdk stubs before the lab import (order-safe with paper)
    from crypto_trade.tournament.v64 import stress_lab as SL

    assert len(SL.CRISIS_SCENARIOS) == 19  # + P3 synth_deadcat_grind; +B3 four generic_symmetric (V64)
    covered = set().union(*SL.CRISIS_CLASSES.values())
    assert covered == set(SL.CRISIS_SCENARIOS)
    assert set(SL.RALLY_SCENARIOS).isdisjoint(SL.CRISIS_SCENARIOS)
    assert set().union(*SL.RALLY_CLASSES.values()) == set(SL.RALLY_SCENARIOS)


def test_stress_severity_ladder_deepens_and_is_deterministic():
    base = _tiny_tape()
    from crypto_trade.tournament.v64 import stress_lab as SL

    name = "synth_grinding_altcoin_winter"
    t1a, s0, s1, _ = SL.build_synthetic_scenario(base, name)
    t1b = SL.build_synthetic_scenario(base, name)[0]
    assert np.array_equal(t1a.arrays["close"], t1b.arrays["close"], equal_nan=True)

    def depth(tape):
        b = base.arrays["close"]
        s = tape.arrays["close"]
        m = np.isfinite(b) & np.isfinite(s) & (b > 0) & (s > 0)
        return float(np.max(np.abs(np.log(s[m] / b[m]))))

    d1 = depth(t1a)
    d15 = depth(SL.build_synthetic_scenario(base, name, severity=1.5)[0])
    d20 = depth(SL.build_synthetic_scenario(base, name, severity=2.0)[0])
    assert d1 < d15 < d20


def test_stress_draw_reshuffles_victims_and_onsets():
    base = _tiny_tape()
    from crypto_trade.tournament.v64 import stress_lab as SL

    for name in ("synth_single_name_implosion", "synth_grinding_altcoin_winter"):
        t_none = SL.build_synthetic_scenario(base, name)[0].arrays["close"]
        differs = any(
            not np.array_equal(
                t_none,
                SL.build_synthetic_scenario(base, name, draw=d)[0].arrays["close"],
                equal_nan=True,
            )
            for d in (1, 2, 3, 7, 13)
        )
        assert differs, name


def test_stress_unit_severity_reproduces_frozen_tape():
    base = _tiny_tape()
    from crypto_trade.tournament.v64 import stress_lab as SL

    a = SL.build_synthetic_scenario(base, "synth_carry_unwind_stagflation")[0]
    b = SL.build_synthetic_scenario(base, "synth_carry_unwind_stagflation",
                                    severity=1.0)[0]
    assert np.array_equal(a.arrays["close"], b.arrays["close"], equal_nan=True)


# ---------------------------------------------------------------- deep-dive ranker

def _rank_rep(block_returns, book_vol=0.01):
    start = pd.Timestamp("2024-07-15", tz="UTC")
    wins = [
        {
            "start": (start + pd.Timedelta(days=91 * i)).isoformat(),
            "end": (start + pd.Timedelta(days=91 * (i + 1))).isoformat(),
            "regime": "chop",
            "book_return": r,
            "book_vol": book_vol,
            "passed": True,
        }
        for i, r in enumerate(block_returns)
    ]
    return {
        "scenarios": {"cost-2.0": {
            "full_path": {"net_sharpe": 3.0, "maximum_hourly_drawdown": 0.03},
            "phases": {"development": {"net_sharpe": 3.0}},
            "folds": {},
        }},
        "phases": {"development": {"gates": {"scorecard_detail": {"windows": wins}}}},
    }


def test_ranker_prefers_flat_blocks_over_spiky():
    sys.path.insert(0, str(ROOT / "tools/simple"))
    from deep_dive_v64 import is_robustness_score

    flat = is_robustness_score(_rank_rep([0.006] * 6), None)
    spiky = is_robustness_score(
        _rank_rep([0.030, 0.0007, 0.0006, 0.0006, 0.0006, 0.0005]), None
    )
    assert flat > spiky + 0.3


def test_ranker_penalizes_steep_severity_degradation():
    sys.path.insert(0, str(ROOT / "tools/simple"))
    from deep_dive_v64 import is_robustness_score

    rep = _rank_rep([0.006] * 6)
    meta_base = {"synthetic_crises": {
        "crisis_summary": {"failed": 0, "max_crisis_dd": 0.05},
        "crises": {},
    }}
    stable = copy.deepcopy(meta_base)
    stable["synthetic_crises"]["crisis_curves_summary"] = {"mean_slope": -0.2}
    steep = copy.deepcopy(meta_base)
    steep["synthetic_crises"]["crisis_curves_summary"] = {"mean_slope": -4.0}
    s_stable = is_robustness_score(rep, stable)
    s_steep = is_robustness_score(rep, steep)
    assert s_stable > s_steep + 1.0


def test_ranker_boundary_perturbation_caps_lucky_block_books():
    sys.path.insert(0, str(ROOT / "tools/simple"))
    from deep_dive_v64 import is_robustness_score

    rep = {"scenarios": {"cost-2.0": {
        "full_path": {"net_sharpe": 3.0, "maximum_hourly_drawdown": 0.03},
        "phases": {"development": {"net_sharpe": 3.0}},
        "folds": {},
    }}, "phases": {}}
    idx = pd.date_range("2024-07-15", periods=91 * 6, freq="D", tz="UTC")
    rng = np.random.default_rng(5)
    noise = rng.normal(0.0, 0.0002, size=len(idx))
    flat_daily = pd.Series(0.0004 + noise, index=idx)
    # one lucky 13-week burst on an otherwise slowly bleeding book
    lucky_vals = -0.0001 + noise.copy()
    lucky_vals[200:291] += 0.0021
    lucky = pd.Series(lucky_vals, index=idx)
    s_flat = is_robustness_score(rep, None, flat_daily)
    s_lucky = is_robustness_score(rep, None, lucky)
    assert s_flat == pytest.approx(3.0, abs=1e-9)
    assert s_lucky < 1.0


def test_post_beta_refresh_repairs_crisis_fold_resilience():
    """V54 FIELD INCIDENT (2026-12-15: crisis_fold_resilience was left stale at the pre-beta
    fold verdict, so it was False for every field book even when corrected folds pass.
    _refresh_post_beta_checks must recompute it from the corrected gates."""
    from crypto_trade.tournament.v64.qualification import _refresh_post_beta_checks

    passing_fold = {
        "maximum_hourly_drawdown": 0.03,
        "net_return": 0.02,
        "gates": {"status": "passed", "positive": True},
    }
    report = {
        "folds": {f"fold-{i}": dict(passing_fold) for i in (1, 2, 3)},
        "phases": {},
        "generalization": {
            "status": "failed",
            "checks": {
                "crisis_fold_resilience": False,
                "positive_fold_fraction": True,
                "bear_fold_resilience": True,
                "complete_account_survived": True,
            },
        },
    }
    thresholds = {
        "crisis_fold_ids": ["fold-1", "fold-2", "fold-3"],
        "crisis_fold_maximum_drawdown": 0.10,
        "crisis_fold_maximum_loss": 0.0225,
        "crisis_set_maximum_loss": 0.03,
        "minimum_positive_fold_fraction": 0.625,
    }
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is True
    assert report["generalization"]["status"] == "passed"

    # A fold that genuinely busts the crisis DD budget must still fail.
    report["folds"]["fold-2"]["maximum_hourly_drawdown"] = 0.25
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is False
    assert report["generalization"]["status"] == "failed"

    # V64 redesign pins: per-fold SURVIVAL replaces per-fold profitability. A defensive
    # market-neutral book that merely bleeds inside the collapse fold passes (−1.4% >= −2.25%),
    # but exceeding the loss budget fails even with pristine gates and drawdown — the wall
    # is explicitly NOT "profitable in the worst 13 weeks of the tape at 2x costs", which
    # the A1 engine replay certified as unsatisfiable (0/5 witnesses, run9 + run11).
    for f in report["folds"].values():
        f["maximum_hourly_drawdown"] = 0.03
    report["folds"]["fold-2"]["net_return"] = -0.014
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is True
    report["folds"]["fold-2"]["net_return"] = -0.024
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is False
    # A missing net reading fails closed, never vacuously.
    del report["folds"]["fold-2"]["net_return"]
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is False
    # Pass-2 F4: bleeding up to the per-fold bound in EVERY crisis fold is not resilience.
    for fid in ("fold-1", "fold-2", "fold-3"):
        report["folds"][fid] = {
            "maximum_hourly_drawdown": 0.03,
            "net_return": -0.022,
            "gates": {"status": "passed"},
        }
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is False  # ~ -6.5% set
    report["folds"]["fold-2"]["net_return"] = 0.02
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is True
    # Pass-2 F3: declared crisis folds MISSING from the report vacate nothing.
    del report["folds"]["fold-3"]
    _refresh_post_beta_checks(report, thresholds, full={"gates": {"status": "passed"}})
    assert report["generalization"]["checks"]["crisis_fold_resilience"] is False


def test_refresh_status_requires_true_booleans_not_truthy_strings():
    # Pass-2 F3: `all(checks.values())` once let a string verdict count as a pass.
    from crypto_trade.tournament.v64.qualification import _refresh_post_beta_checks

    report = {
        "folds": {},
        "phases": {},
        "generalization": {
            "status": "failed",
            "checks": {"crisis_fold_resilience": "yes-please", "positive_fold_fraction": True},
        },
    }
    _refresh_post_beta_checks(
        report,
        {"crisis_fold_ids": [], "crisis_fold_maximum_loss": 0.0225, "crisis_set_maximum_loss": 0.03},
        full=None,
    )
    assert report["generalization"]["status"] == "failed"


# ---------------------------------------------------------------- V64-A2 two-tier sleeve mandates

def test_design_tiers_every_family():
    validated = D.validate_design(_frozen_design(), require_frozen=False)
    tiers = validated["regimes"]["family_tiers"]
    from crypto_trade.tournament.v64.templates import FAMILY_NAMES
    assert set(tiers) == set(FAMILY_NAMES)
    assert set(k for k, v in tiers.items() if v == "market_neutral") == {
        "neutral_relative_value", "carry", "regime_gated_mean_reversion"
    }
    assert set(k for k, v in tiers.items() if v == "directional") == {
        "trend", "convex_vol_breakout"
    }


def test_design_rejects_bad_family_tiers():
    raw = _frozen_design()
    raw["regimes"]["family_tiers"] = {"trend": "directional"}
    with pytest.raises(ValueError, match="every frozen strategy family"):
        D.validate_design(raw, require_frozen=False)
    raw = _frozen_design()
    raw["regimes"]["family_tiers"]["carry"] = "sideways"
    with pytest.raises(ValueError, match="market_neutral or directional"):
        D.validate_design(raw, require_frozen=False)


def test_rally_participation_exempt_lookup_fail_tight():
    from crypto_trade.tournament.v64 import regime_evaluation as RE
    design = _frozen_design()
    assert RE.rally_participation_exempt(design, "carry") is True
    assert RE.rally_participation_exempt(design, "trend") is False
    assert RE.rally_participation_exempt(design, "not-a-family") is False
    assert RE.rally_participation_exempt(design, None) is False
    naked = copy.deepcopy(design)
    naked["regimes"].pop("family_tiers")
    assert RE.rally_participation_exempt(naked, "carry") is False  # no tiers = all bind (V61 law)


def test_rally_exempt_spares_participation_but_not_the_hard_loss_ban():
    from crypto_trade.tournament.v64 import regimes as R
    b = R.RiskBudget()

    def row(ok=True, cap=False):
        return {"regime": "rally", "passed": ok, "capture_met": cap}

    # 3 windows, zero captures: binding for directional, exempt for the neutral tier
    rows = [row(), row(), row()]
    strict = R.regime_summary(rows, b)["rally"]
    exempt = R.regime_summary(rows, b, rally_exempt=True)["rally"]
    assert strict["passed"] is False and strict["capture_required"] == 2
    assert exempt["passed"] is True and exempt["tier_exempt"] is True
    assert exempt["capture_met"] == 0  # disclosure survives the exemption
    # a hard window failure still kills the regime for an exempt sleeve
    hard = R.regime_summary([row(), row(ok=False), row()], b, rally_exempt=True)["rally"]
    assert hard["passed"] is False


def test_design_account_policy_optional_and_validated():
    raw = _frozen_design()
    assert raw["evaluation"]["account_policy"]["reset_per_phase"] is True
    # V64 wall geography: no reset is declared at the tape origin (it could never fire), so
    # the phases list names the sealed boundaries only.
    assert set(raw["evaluation"]["account_policy"]["phases"]) == {"holdout", "catchup"}
    raw = _frozen_design()
    raw["evaluation"]["account_policy"]["phases"] = ["holdout", "premarket"]
    with pytest.raises(ValueError, match="non-empty list of measured phases"):
        D.validate_design(raw, require_frozen=False)
    naked = copy.deepcopy(_frozen_design())
    naked["evaluation"].pop("account_policy")
    assert D.validate_design(naked, require_frozen=False)  # key stays optional (pre-V64 law)
