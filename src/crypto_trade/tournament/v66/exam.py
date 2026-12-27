"""V66 replays: V65's exam, unchanged, on the visible coins, the hidden coins or the hidden era."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.engine import _daily_returns
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import exam as v65
from crypto_trade.tournament.v65.feedback import engine_runs

from . import verdict
from .design import ROOT, interval

V65_HOME = ROOT / "tournament/top40-v65"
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


def common(v65_equity: pd.Series, market: CausalStore, period: dict) -> pd.DataFrame:
    """What a book must add to: V65's final book, and the average of the week's coins."""

    basket = v65.basket_returns(market, period)
    frame = pd.DataFrame({"v65": daily(v65_equity, period), "market": basket})
    if not frame.index.equals(basket.index):
        raise ValueError("V65's book and the market cover different days")
    return frame


def v65_final_book(market: CausalStore, design: dict, part: str) -> tuple[pd.Series, list[str]]:
    """Hourly equity of V65's final book, with the shares fixed in its catchup.json."""

    shares = json.loads((V65_HOME / "catchup.json").read_text())["weights"]
    fixed = json.loads((V65_HOME / "holdout.json").read_text())["books"]
    runs = {
        team: replay(
            V65_HOME / "entries" / team / "strategy.py",
            V65_HOME / "kit",
            fixed[team]["configuration"],
            market,
            design,
            part,
        )
        for team in shares
    }
    errors = [f"{team} {error}" for team, run in runs.items() for error in run["errors"]]
    return verdict.combine({team: run["equity"] for team, run in runs.items()}, shares), errors
