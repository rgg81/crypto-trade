"""The regime evaluation layer: basket daily path from the store + gates over the frozen scope."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v27 import regime_evaluation as re
from crypto_trade.tournament.v27.synthetic import fixture_design


def _design(store_id):
    design = fixture_design(store_id)
    design["regimes"] = {
        "schema": "top40-v27-regimes-v1",
        "evaluation_scope": ["development", "holdout", "catchup"],
        "classification": {"block_weeks": 13, "crash_drawdown": 0.25, "rally_gain": 0.25},
        "risk_budget": {
            "beta_ceiling": 0.5, "net_ceiling": 0.5, "rally_capture_fraction": 0.5,
            "crash_max_drawdown": 0.15, "crash_worst_day": 0.05,
            "crash_basket_margin": 0.0, "chop_min_carry": 0.0,
        },
        "frozen_at": "2026-11-25T00:00:00Z", "frozen_by": "test", "calibration": "synthetic",
    }
    return design


def test_basket_daily_equity_is_finite_and_compounded(tmp_path):
    store = CausalStore.open(make_fixture_store(tmp_path / "gen", n_symbols=10, weeks=40, start="2000-01-03"))
    basket = re.basket_daily_equity(store)
    assert len(basket) > 100
    assert np.isfinite(basket.to_numpy()).all()
    assert (basket > 0).all()


def test_evaluate_regimes_runs_over_the_frozen_scope(tmp_path):
    store = CausalStore.open(make_fixture_store(tmp_path / "gen", n_symbols=10, weeks=40, start="2000-01-03"))
    design = _design(store.id)
    basket = re.basket_daily_equity(store)
    flat = pd.Series(1.0, index=basket.index)
    result = re.evaluate_regimes(store, design, flat, net_exposure=0.0)
    assert "regimes" in result and "risk" in result and "scope" in result
    assert result["risk"]["beta"] == pytest.approx(0.0, abs=1e-9)
    # a flat book cannot capture a rally: if a rally window exists it must fail it
    if "rally" in result["regimes"]:
        assert result["regimes"]["rally"]["passed"] is False