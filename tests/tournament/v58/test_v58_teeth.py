"""V58 P-layer teeth: rally participation, block sign, mechanism registry, materiality, capacity."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v58_upgrades import _tiny_tape  # registers t14data/t58sdk stubs before lab imports

# ---------------------------------------------------------------- rally judge (pure)


def test_judge_rally_teeth():
    _tiny_tape()
    from crypto_trade.tournament.v58.stress_lab import judge_rally

    weak = {
        "0.33": {"basket_gross": 0.10, "capture_2x": 0.90},
        "1.00": {"basket_gross": 0.40, "capture_2x": 0.05},
        "2.00": {"basket_gross": 0.80, "capture_2x": 0.02},
    }
    strong = {
        "0.33": {"basket_gross": 0.10, "capture_2x": 0.90},
        "1.00": {"basket_gross": 0.40, "capture_2x": 0.30},
        "2.00": {"basket_gross": 0.80, "capture_2x": 0.22},
    }
    j = judge_rally(weak, minimum_upside=0.30, minimum_capture=0.15)
    assert j["status"] == "failed" and j["worst_capture_2x"] == 0.02
    # the 0.33 rung (gross 0.10 < 0.30) must NOT rescue the verdict
    assert j["qualifying_rungs"] == 2
    j2 = judge_rally(strong, minimum_upside=0.30, minimum_capture=0.15)
    assert j2["status"] == "passed" and j2["capture_auc"] > j["capture_auc"]
    j3 = judge_rally({"1.0": {"basket_gross": 0.05, "capture_2x": 0.99}}, minimum_upside=0.30)
    assert j3["status"] == "insufficient"


def test_rally_registration_complete():
    _tiny_tape()
    from crypto_trade.tournament.v58 import stress_lab as SL

    assert len(SL.RALLY_SCENARIOS) == 4
    assert set().union(*SL.RALLY_CLASSES.values()) == set(SL.RALLY_SCENARIOS)
    assert "synth_deadcat_grind" in SL.CRISIS_SCENARIOS
    assert "synth_deadcat_grind" in SL.BEAR_SIGN_TAPES
    assert not set(SL.RALLY_SCENARIOS) & set(SL.CRISIS_SCENARIOS)
    # adversarial pool must exclude rally tapes (different judgment semantics)
    rep_pool = [n for n in SL.CRISIS_SCENARIOS if n not in SL.RALLY_SET]
    assert len(rep_pool) == len(SL.CRISIS_SCENARIOS)


def test_block_sign_discriminates():
    _tiny_tape()
    from crypto_trade.tournament.v58.stress_lab import _block_sign

    idx = pd.date_range("2023-01-02", periods=91 * 3, freq="D")
    steady = pd.Series(0.001, index=idx)
    js = _block_sign(steady)
    assert js["positive_fraction"] == 1.0 and js["blocks"] == 3
    # one huge early win followed by two grinding losses: positive fraction must expose it
    vals = np.full(91 * 3, -0.004)
    vals[:20] = 0.06
    asym = _block_sign(pd.Series(vals, index=idx))
    assert asym["positive_fraction"] < 0.5
    assert asym["worst_block_ret"] < -0.2


def test_rally_summary_class_rollup():
    _tiny_tape()
    from crypto_trade.tournament.v58.stress_lab import _rally_summary

    curves = {
        "synth_broad_momentum_rally": {
            "1.0": {"basket_gross": 0.45, "capture_2x": 0.02},
            "2.0": {"basket_gross": 0.90, "capture_2x": 0.01},
        },
        "synth_liquidity_refill_bull": {
            "1.0": {"basket_gross": 0.50, "capture_2x": 0.25},
        },
        "synth_v_reversal_rebound": {
            "1.0": {"basket_gross": 0.48, "capture_2x": 0.20},
        },
        "synth_alt_season_rotation": {
            "1.0": {"basket_gross": 0.70, "capture_2x": 0.18},
        },
    }
    s = _rally_summary(curves, minimum_upside=0.30, minimum_capture=0.15)
    assert s["participation_pass"] is False
    assert s["classes"]["breadth_grind"]["status"] == "failed"
    assert s["classes"]["v_reversal"]["status"] == "passed"
    assert s["classes"]["rotation"]["status"] == "passed"


# ---------------------------------------------------------------- mechanism registry (pure)


def test_mechanism_check_fails_unattributable_carry():
    from crypto_trade.tournament.v58.mechanism_attribution import mechanism_check

    registry = {
        "families": {
            "carry": {
                "mechanism": "carry_funding",
                "predictions": {"min_funding_pnl_share": 0.30},
            }
        }
    }
    panel = {"status": "computed", "funding_pnl_share": 0.05}
    j = mechanism_check("carry", panel, registry)
    assert j["status"] == "failed"
    assert any("funding_pnl_share" in f for f in j["failures"])
    panel_ok = {"status": "computed", "funding_pnl_share": 0.62}
    assert mechanism_check("carry", panel_ok, registry)["status"] == "passed"
    assert mechanism_check("ghost", panel_ok, registry)["status"] == "unregistered"
    assert mechanism_check("carry", {"status": "insufficient"}, registry)["status"] == "insufficient"


# ---------------------------------------------------------------- evaluate_book gates


def _full_design():
    import json
    from pathlib import Path

    d = json.loads(
        (Path(__file__).resolve().parents[3] / "tournament/top40-v58/design.json").read_text()
    )
    d["roster"]["field_denominator"] = 12
    return d


def _series(seed, excess_daily):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=400, freq="D")
    b = pd.Series(rng.normal(0.0004, 0.010, len(idx)), index=idx)
    basket = (1 + b).cumprod()
    book = (1 + (b + excess_daily)).cumprod()
    return book, basket, idx


def test_rally_failure_blocks_certification():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    book, basket, idx = _series(11, 0.0012)
    windows = [
        SimpleNamespace(start=idx[5], end=idx[200], regime="bear"),
        SimpleNamespace(start=idx[201], end=idx[399], regime="rally"),
    ]
    d = _full_design()
    weak = {"synth_broad_momentum_rally": {"1.0": {"basket_gross": 0.48, "capture_2x": 0.03}}}
    ev = FE.evaluate_book(
        book, basket, windows, d,
        development_sharpe=1.5, holdout_sharpe=1.4,
        family=None, rally_curves=weak,
    )
    assert ev["gates"]["rally_participation"]["status"] == "failed"
    assert "rally_participation" in ev["blockers"]
    assert not ev["certified"]


def test_rally_missing_artifact_blocks_when_configured():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    book, basket, idx = _series(12, 0.0012)
    windows = [SimpleNamespace(start=idx[5], end=idx[399], regime="neutral")]
    ev = FE.evaluate_book(
        book, basket, windows, _full_design(),
        development_sharpe=1.5, holdout_sharpe=1.4, rally_curves=None,
    )
    assert ev["gates"]["rally_participation"]["status"] == "missing"
    assert "rally_participation" in ev["blockers"] and not ev["certified"]


def test_sleeve_exempt_but_ineligible():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    book, basket, idx = _series(13, 0.0002)  # flat-by-design preservation book
    windows = [SimpleNamespace(start=idx[5], end=idx[399], regime="bear")]
    ev = FE.evaluate_book(
        book, basket, windows, _full_design(),
        development_sharpe=0.2, holdout_sharpe=0.1, sleeve=True,
    )
    assert ev["gates"]["rally_participation"]["status"] == "waived_sleeve"
    assert ev["gates"]["materiality"]["status"] == "waived_sleeve"
    assert ev["sleeve"] and ev["ineligible_all_weather"]
    assert not ev["certified"]  # a sleeve can never be certified all-weather


def test_materiality_floor_blocks_flat_book():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    rng = np.random.default_rng(14)
    idx = pd.date_range("2024-01-01", periods=400, freq="D")
    book = (1 + pd.Series(0.00004, index=idx)).cumprod()  # deterministic ~1.5%/yr — below the 3% bar
    basket = (1 + pd.Series(rng.normal(0.0004, 0.010, len(idx)), index=idx)).cumprod()
    windows = [SimpleNamespace(start=idx[5], end=idx[399], regime="neutral")]
    good_rally = {
        "synth_broad_momentum_rally": {"1.0": {"basket_gross": 0.48, "capture_2x": 0.30}},
        "synth_v_reversal_rebound": {"1.0": {"basket_gross": 0.49, "capture_2x": 0.25}},
    }
    ev = FE.evaluate_book(
        book, basket, windows, _full_design(),
        development_sharpe=1.2, holdout_sharpe=1.1, rally_curves=good_rally,
    )
    assert ev["gates"]["materiality"]["status"] == "failed"
    assert "materiality" in ev["blockers"] and not ev["certified"]


def test_capacity_curve_ranking_and_gap():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    curve = {
        "1.0": {"net_return": 0.20, "sharpe": 1.6},
        "0.5": {"net_return": 0.16, "sharpe": 1.3},
        "0.25": {"net_return": 0.02, "sharpe": 0.3},
    }
    m = FE._capacity_metrics(curve, {"halvings": [1.0, 0.5, 0.25], "mode": "rank_only"})
    assert m["status"] == "computed"
    assert 0.7 < m["decay"] < 0.9  # most of the edge dies at quarter depth -> visible, not gated
    assert FE._capacity_metrics(None, {})["status"] == "missing"


def test_rank_field_orders_on_new_columns():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    evs = {
        "team-01": dict(
            score=dict(score=2.0, worst_regime="bear", forward_decay=0.1),
            certification=dict(verdict="certified"), certified=True,
            gates={}, blockers=[], sleeve=False,
        ),
        "team-02": dict(
            score=dict(score=2.5, worst_regime="rally", forward_decay=0.2),
            certification=dict(verdict="certified"), certified=False,
            gates={"rally_participation": {"status": "failed"}}, blockers=["rally_participation"], sleeve=False,
        ),
    }
    ranked = FE.rank_field(evs)
    assert ranked[0]["team"] == "team-01"  # higher-scored uncertified book still loses
    assert ranked[1]["blockers"] == ["rally_participation"]
