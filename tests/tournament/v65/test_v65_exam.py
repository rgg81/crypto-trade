"""The exam: a fresh account on exactly the given days, and nothing visible in the verdict."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design as d
from crypto_trade.tournament.v65 import exam as e

DESIGN = d.load()
KIT = d.ROOT / "tournament/top40-v63/private/kit-v63"
SEALED = pd.date_range("2025-01-06", periods=728, freq="D", tz="UTC")
VISIBLE_DAYS = pd.date_range("2021-01-18", "2024-12-29", freq="D", tz="UTC")
GOOD = dict(
    decisions=104,
    invalid_decisions=1,
    ruined=False,
    halted=False,
    maximum_hourly_drawdown=0.149,
    annualized_one_way_turnover=104.0,
    annualized_fill_cost_fraction=0.05,
    maximum_absolute_net_exposure=0.45,
    maximum_declared_net_exposure=0.5,
    market_beta=-0.5,
    maximum_symbol_gross_share=0.25,
    mean_effective_breadth=12.0,
)


def series(sharpe: float, days: pd.DatetimeIndex, seed: int = 0) -> pd.Series:
    noise = np.random.default_rng(seed).normal(size=len(days))
    noise = (noise - noise.mean()) / noise.std(ddof=1)
    return pd.Series(0.10 / 365**0.5 * (noise + sharpe / 365**0.5), index=days)


def graded(monkeypatch, visible: float, sealed: float) -> dict:
    """The verdict of a book with these two Sharpe ratios; only the engine run is replaced."""

    def fake(*_, period, **__):
        assert period == DESIGN["calendar"]["holdout"]
        return dict(daily=series(sealed, SEALED), safety={"drawdown": True}, report={})

    monkeypatch.setattr(e, "exam", fake)
    return e.holdout(
        Path("strategy.py"),
        {},
        None,
        None,
        DESIGN,
        worker=None,
        basket=pd.Series(0.0, index=SEALED),
        visible_daily=series(visible, VISIBLE_DAYS, seed=1),
    )


def test_only_the_sealed_result_decides(monkeypatch):
    assert graded(monkeypatch, visible=-2.0, sealed=1.5)["advances"]
    assert not graded(monkeypatch, visible=2.0, sealed=-0.5)["advances"]


def test_the_holdout_refuses_rules_that_changed_after_the_freeze(monkeypatch):
    monkeypatch.setattr(e, "changed_since_freeze", lambda: ["verdict.py"])
    with pytest.raises(ValueError, match="after the rules were frozen"):
        graded(monkeypatch, visible=1.0, sealed=1.5)


def test_each_safety_limit_can_fail_alone():
    assert all(e.safety(GOOD, DESIGN["safety"]).values())
    for change, name in (
        (dict(invalid_decisions=2), "valid replay"),
        (dict(ruined=True), "valid replay"),
        (dict(maximum_hourly_drawdown=0.15), "drawdown"),
        (dict(halted=True), "drawdown"),
        (dict(annualized_one_way_turnover=104.1), "turnover"),
        (dict(annualized_fill_cost_fraction=0.051), "costs"),
        (dict(maximum_absolute_net_exposure=0.46), "net exposure"),
        (dict(maximum_declared_net_exposure=0.51), "net to gross"),
        (dict(market_beta=-0.51), "market beta"),
        (dict(market_beta=None), "market beta"),
        (dict(maximum_symbol_gross_share=0.26), "largest coin"),
        (dict(mean_effective_breadth=11.9), "breadth"),
    ):
        checks = e.safety(GOOD | change, DESIGN["safety"])
        assert [key for key, passed in checks.items() if not passed] == [name]


@pytest.mark.skipif(
    not all((repo.generations_root() / g).is_dir() for g in DESIGN["data"]["visible"].values())
    or not KIT.is_dir()
    or 19 not in os.sched_getaffinity(0),
    reason="needs the shared data, V63's kit and organizer CPU 19",
)
def test_a_real_book_runs_through_both_exams_on_a_fresh_account(tmp_path):
    period = {"start": "2024-07-01T00:00:00Z", "end": "2024-09-30T00:00:00Z"}
    source = tmp_path / "strategy.py"
    source.write_text((KIT / "templates/strategy.py").read_text())
    configuration = json.loads((KIT / "templates/configuration.json").read_text())
    worker = WorkerSpec(Path(sys.executable), KIT, "plain", cpus=(19,), sdk_package="t62sdk")
    stores = [
        CausalStore.open(repo.generations_root() / DESIGN["data"]["visible"][name], verify=False)
        for name in ("exam_a", "exam_b")
    ]
    results = [
        e.exam(source, configuration, store, DESIGN, worker=worker, period=period)
        for store in stores
    ]
    days = pd.date_range(period["start"], period["end"], freq="D", inclusive="left")
    for result in results:
        assert result["daily"].index.equals(days)
        assert result["report"]["opening_equity"] == 100_000
        assert (result["daily"] != 0).mean() > 0.9
    assert not results[0]["daily"].equals(results[1]["daily"])
    assert e.basket_returns(stores[0], period).index.equals(days)
