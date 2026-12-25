"""One exam: a book on a fresh account over exactly one period (PLAN.md 4.4).

Rounds call it on the visible period and the holdout calls it on the sealed one, so the code that
decides the edition runs from the first round on. No day outside the period is replayed.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.policy import POLICY, BookLimits, StrategyRuntime
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v63.generalization import market_beta, period_statistics
from crypto_trade.tournament.v63.regime_evaluation import basket_daily_equity

from . import verdict
from .design import changed_since_freeze, interval

# period_statistics bootstraps only periods at least this long. V65 judges no confidence interval.
_NO_BOOTSTRAP = {"block_days": 10**6}


def safety(report: dict, limits: dict) -> dict[str, bool]:
    """A replay that ran to the end, inside V63's limits on turnover, cost, exposure and spread."""

    allowed = max(1, int(limits["maximum_invalid_decision_share"] * report["decisions"]))
    beta = report["market_beta"]
    return {
        "valid replay": report["invalid_decisions"] <= allowed and not report["ruined"],
        "drawdown": report["maximum_hourly_drawdown"] < verdict.MAXIMUM_DRAWDOWN
        and not report["halted"],
        "turnover": report["annualized_one_way_turnover"] <= limits["maximum_annual_turnover"],
        "costs": report["annualized_fill_cost_fraction"]
        <= limits["maximum_annual_fill_cost_fraction"],
        "net exposure": report["maximum_absolute_net_exposure"]
        <= limits["maximum_absolute_net_exposure"],
        "net to gross": report["maximum_declared_net_exposure"]
        <= limits["maximum_net_to_gross_ratio"],
        "market beta": beta is not None and abs(beta) <= limits["maximum_market_beta"],
        "largest coin": report["maximum_symbol_gross_share"]
        <= limits["maximum_symbol_gross_share"],
        "breadth": report["mean_effective_breadth"] >= limits["minimum_effective_breadth"],
    }


def exam(
    source: Path,
    configuration: dict,
    store: CausalStore,
    design: dict,
    *,
    worker: WorkerSpec,
    period: dict,
) -> dict:
    """Replay a book over ``period`` at doubled costs: daily returns, safety and measurements."""

    start, end = interval(period)
    data_start = pd.Timestamp(design["calendar"]["data_start"])
    engine = design["engine"]
    config = EngineConfig(**engine["config"])
    run = run_coupled(
        source,
        store,
        start=start,
        end=end,
        worker=dataclasses.replace(worker, configuration=configuration),
        cost_multiplier=engine["cost_multiplier"],
        training_start=data_start,
        warmup_start=data_start,
        horizon_days=engine["label_horizon_days"],
        refit_weeks=engine["refit_weeks"],
        config=config,
        policy=dataclasses.replace(
            POLICY,
            limits=BookLimits(**engine["book_limits"]),
            runtime=StrategyRuntime(**engine["strategy_runtime"]),
        ),
    )
    daily = run.simulation.daily_returns
    report = period_statistics(
        run,
        period=period,
        origin=start,
        initial_equity=config.initial_equity,
        inference=_NO_BOOTSTRAP,
        field_denominator=design["field"]["teams"],
    )
    report["market_beta"] = market_beta(daily, store, period=period)
    return dict(daily=daily, safety=safety(report, design["safety"]), report=report)


def basket_returns(store: CausalStore, period: dict) -> pd.Series:
    """The equal-weight top 40's daily returns, which decide each block's condition."""

    start, end = interval(period)
    returns = basket_daily_equity(store).pct_change()
    return returns.loc[(returns.index >= start) & (returns.index < end)]


def holdout(
    source: Path,
    configuration: dict,
    exam_a: CausalStore,
    exam_b: CausalStore,
    design: dict,
    *,
    worker: WorkerSpec,
    basket: pd.Series,
    visible_daily: pd.Series,
) -> dict:
    """One book's holdout verdict. ``visible_daily`` only sets the volatility scale of rule 3."""

    if changed := changed_since_freeze():
        raise ValueError(f"changed after the rules were frozen: {changed}")
    period = design["calendar"]["holdout"]
    results = [
        exam(source, configuration, store, design, worker=worker, period=period)
        for store in (exam_a, exam_b)
    ]
    screened = verdict.screen(
        results[0]["daily"],
        results[1]["daily"],
        basket=basket,
        safety=results[0]["safety"],
        visible_volatility=verdict.visible_volatility(visible_daily),
        start=interval(period)[0],
    )
    return dict(screened, exams=results)
