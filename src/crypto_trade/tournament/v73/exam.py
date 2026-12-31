"""V68 replays: V65's exam, unchanged, on one part of the calendar with a fresh account."""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.engine import _daily_returns
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import exam as v65
from crypto_trade.tournament.v65.feedback import engine_runs

from .design import MARKET, ROOT, interval, store_id

SDK = "booksdk"


def store(market: str) -> CausalStore:
    return CausalStore.open(repo.generations_root() / store_id(market), verify=False)


def replay(
    source: Path, kit: Path, configuration: dict, market: CausalStore, design: dict, part: str
) -> dict:
    """A book over ``part``: V65's exam, and the hourly equity starting at 1."""

    engine, period = design["engine"], design["calendar"][part]
    if MARKET[part] == "spot":  # so small that the volume of 2018 does not limit it
        engine = engine | {"config": engine["config"] | {"initial_equity": design["spot_equity"]}}
    floor = pd.Timestamp(market.start)
    if part == "futures":  # V71 seal is EARLIER: the tuned book may not train on sealed history
        floor = max(floor, pd.Timestamp(design["calendar"]["visible_history"]))
    settings = design | {"engine": engine, "calendar": {"data_start": str(floor)}}
    cpu = max(os.sched_getaffinity(0))
    worker = WorkerSpec(ROOT / ".venv/bin/python", kit, "bwrap", cpus=(cpu,), sdk_package=SDK)
    with engine_runs() as runs:
        result = v65.exam(source, configuration, market, settings, worker=worker, period=period)
    weeks = [week for week in runs[0].stream.weeks if week.status != "valid"]
    errors = [f"{w.decision_time.date()}: {w.detail or w.status}" for w in weeks]
    equity = runs[0].simulation.hourly_equity / engine["config"]["initial_equity"]
    return result | {"equity": equity, "errors": errors}


def daily(equity: pd.Series, period: dict) -> pd.Series:
    """Daily returns of an hourly equity curve that starts at 1."""

    return _daily_returns(equity, 1.0, *interval(period))


def average(market: CausalStore, period: dict) -> pd.Series:
    """The daily returns of the average of the week's 40 coins. It earns a book nothing."""

    return v65.basket_returns(market, period).rename("market")
