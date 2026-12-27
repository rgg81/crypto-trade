"""V66 replays: V65's exam, unchanged, on the visible coins, the hidden coins or the hidden era."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.engine import _daily_returns
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import exam as v65
from crypto_trade.tournament.v65.feedback import engine_runs

from .design import ROOT, interval

PERIOD = {"visible": "visible", "hidden": "hidden", "era_top": "era", "era_next": "era"}


def store(identity: str) -> CausalStore:
    return CausalStore.open(repo.generations_root() / identity, verify=False)


def replay(
    source: Path, kit: Path, configuration: dict, market: CausalStore, design: dict, part: str
) -> dict:
    """A book on a fresh account: V65's exam, and the hourly equity starting at 1."""

    engine = design["engine"]
    if PERIOD[part] == "era":
        config = engine["config"] | {"initial_equity": design["era_equity"]}
        engine = engine | {"config": config}
    settings = design | {"engine": engine, "calendar": {"data_start": str(market.start)}}
    worker = WorkerSpec(ROOT / ".venv/bin/python", kit, "bwrap", cpus=(19,), sdk_package="t62sdk")
    period = design["calendar"][PERIOD[part]]
    with engine_runs() as runs:
        result = v65.exam(source, configuration, market, settings, worker=worker, period=period)
    weeks = [week for week in runs[0].stream.weeks if week.status != "valid"]
    errors = [f"{w.decision_time.date()}: {w.detail or w.status}" for w in weeks]
    equity = runs[0].simulation.hourly_equity / engine["config"]["initial_equity"]
    return result | {"equity": equity, "errors": errors}


def daily(equity: pd.Series, period: dict) -> pd.Series:
    """Daily returns of an hourly equity curve that starts at 1."""

    return _daily_returns(equity, 1.0, *interval(period))


def common(market: CausalStore, period: dict) -> pd.DataFrame:
    """What a book gets no credit for: the average of the week's coins."""

    return v65.basket_returns(market, period).to_frame("market")
