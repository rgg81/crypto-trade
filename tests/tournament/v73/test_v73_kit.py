"""The kit: the frozen rules, the visible data only, and a simulator that agrees with the engine."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v73 import design as d
from crypto_trade.tournament.v73 import exam, feedback

sys.path.insert(0, str(d.ROOT / "tools"))
import v73_build_kit as build  # noqa: E402
from v73_jail import STAGE  # noqa: E402

KIT, DATA = d.HOME / "kit", STAGE / "data"
needs_data = pytest.mark.skipif(not DATA.exists(), reason="needs the teams' data copy")
engine = pytest.mark.skipif(
    not DATA.exists() or 19 not in os.sched_getaffinity(0), reason="needs the data and CPU 19"
)


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture(scope="module")
def kit():
    sys.path.insert(0, str(KIT))
    os.environ["MARKET_DATA"] = str(DATA)
    yield module("v73_backtest", KIT / "backtest.py"), module("v73_check", KIT / "check_lane.py")
    sys.path.remove(str(KIT))


def test_the_kit_carries_the_frozen_rules(kit):
    from booksdk import BookLimits

    shown = {
        m: pd.read_csv(KIT / f"docs/average-{m}.csv", index_col=0, parse_dates=True)["market"]
        for m in d.VISIBLE
    }
    assert json.loads((KIT / "docs/RULES.json").read_text()) == build.rules(shown)
    assert BookLimits() == BookLimits(**d.load()["engine"]["book_limits"])
    for market, average in shown.items():
        start, end = d.interval(d.load()["calendar"][market])
        assert average.index.equals(pd.date_range(start, end, freq="D", inclusive="left"))


def test_the_lane_check_refuses_each_forbidden_thing(kit, tmp_path):
    check, coins = kit[1], frozenset({"DOGE", "BTC", "ETH", "HIGH"})
    good = (KIT / "templates/strategy.py").read_text()
    assert check.source_problems(good + '\nx = "BTC", "high"\n', coins) == []
    bad = {
        'x = "DOGE"': "coin name",
        'x = "2022-05-09"': "date",
        "x = 1652054400000": "date",
        "import os": "import",
        "x = open": "not allowed",
        "x = frame.open": "frame",
        "ctx.open_interest()": "open interest",
        "x = np.load(path)": "files",
        "x = pd.read_csv(path)": "files",
        "from numpy import fromfile": "files",
        "def fit(training): pass": "decide",
        "x = (": "syntax",
    }
    for line, reason in bad.items():
        assert reason in " ".join(check.source_problems(f"{good}\n{line}\n", coins)), line
    (tmp_path / "strategy.py").write_text(good)
    configuration = {"a": 1, "b": [2, 3], "c": "x=4,y=5", "d": True}
    (tmp_path / "configuration.json").write_text(json.dumps(configuration))
    assert "6 parameters" in " ".join(check.file_problems(tmp_path, coins, 5))


@needs_data
def test_the_teams_data_ends_before_the_hidden_periods():
    for market in d.VISIBLE:
        end = d.interval(d.load()["calendar"][market])[1]
        hours = pd.to_datetime(np.load(DATA / market / "hours.npy"), unit="us", utc=True)
        assert hours[-1] == end - pd.Timedelta("1h")
        for table in (DATA / market).glob("*.parquet"):
            for name, column in pd.read_parquet(table).items():
                if isinstance(column.dtype, pd.DatetimeTZDtype) and name != "settlement_at":
                    assert not (column >= end + pd.Timedelta("7D")).any(), (table, name)
        assert not [p for p in (DATA / market).rglob("*") if "manifest" in p.name]


@needs_data
def test_the_example_passes_the_check_and_knows_nothing():
    done = subprocess.run(
        [sys.executable, "-B", KIT / "check_lane.py", KIT / "templates"],
        env={"MARKET_DATA": str(DATA), "OPENBLAS_NUM_THREADS": "1"},
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "CHECK PASSED", done.stdout + done.stderr


@needs_data
def test_a_strategy_gets_nothing_from_the_future(kit):
    tape, now = kit[0].Tape("futures"), pd.Timestamp("2025-06-02", tz="UTC")
    context = kit[0].Context(tape, now, None, None, None)
    funding = context.funding(days=14)
    assert len(funding) > 1000 and funding["funding_time"].max() < now
    assert context.bars("close", hours=48).index[-1] == now - pd.Timedelta(hours=1)
    assert (context.notices()["announced_at"] < now).all()
    first = tape.members.groupby("symbol")["week"].min()
    with pytest.raises(ValueError, match="never in the universe"):
        context.bars("close", hours=24, symbols=[first.index[first > now][0]])


MOMENTUM = """
import numpy as np
from booksdk import Book, Position


def build_strategy(configuration):
    class Recent:
        def decide(self, ctx):
            coins = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=336, symbols=coins).dropna(axis=1)
            noise = 0.02 * ctx.rng().normal(size=close.shape[1])
            order = (close.iloc[-1] / close.iloc[0] + noise).sort_values().index
            half = len(order) // 2
            sides = dict.fromkeys(order[:half], -0.01) | dict.fromkeys(order[-half:], 0.01)
            ctx.funding(days=7), ctx.notices()
            return Book(tuple(Position(c, w, 0.12) for c, w in sorted(sides.items())))

    return Recent()
"""


@engine
@pytest.mark.parametrize(
    ("market", "start", "end"),
    [("spot", "2019-08-05", "2020-02-03"), ("futures", "2025-03-03", "2025-09-01")],
)
def test_the_simulator_agrees_with_the_engine(kit, tmp_path, market, start, end):
    value = copy.deepcopy(d.load())
    period = {"start": f"{start}T00:00:00Z", "end": f"{end}T00:00:00Z"}
    value["calendar"][market] = period
    source = tmp_path / "strategy.py"
    source.write_text(MOMENTUM)
    official = exam.replay(source, KIT, {}, exam.store(market), value, market)
    names: dict = {}
    exec(MOMENTUM, names)
    local = kit[0].simulate(kit[0].Tape(market), names["build_strategy"], {}, **period)
    assert official["errors"] == local["errors"] == []
    np.testing.assert_allclose(local["daily"], official["daily"], atol=5e-4)
    average = pd.read_csv(KIT / f"docs/average-{market}.csv", index_col=0, parse_dates=True)
    average = {market: average["market"].loc[official["daily"].index]}
    theirs = feedback.measure({market: official}, average)
    ours = kit[0].summary(local)
    here, there = ours["markets"][market], theirs["markets"][market]
    for name in ("beta", "net", "costs", "breadth", "drawdown", "largest_coin"):
        assert here[name] == pytest.approx(there[name], abs=0.02, rel=0.02), name
    assert len(here["limits_broken"]) == len(there["failed"])
    assert ours["score"] == pytest.approx(theirs["score"], abs=0.05)
    assert ours["markets"][market]["unique_sharpe"] == pytest.approx(
        theirs["markets"][market]["unique"], abs=0.03
    )
