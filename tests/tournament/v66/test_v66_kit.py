"""The kit: same rules as the freeze, no leak, and a simulator that agrees with the engine."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v66 import design as d
from crypto_trade.tournament.v66 import exam, verdict

KIT = d.ROOT / "tournament/top40-v66/kit"
CONTROLS = d.ROOT / "tournament/top40-v65/controls/strategy.py"
MOUNTS = sorted((Path.home() / ".top40v66-stage/training").glob("is-*"))
needs_data = pytest.mark.skipif(not MOUNTS, reason="needs the teams' data copy")


def module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture(scope="module")
def kit():
    sys.path.insert(0, str(KIT))
    for name in [n for n in sys.modules if n.split(".")[0] in ("t62sdk", "t14data")]:
        del sys.modules[name]  # an earlier test may have imported V63's
    yield module("v66_backtest", KIT / "backtest.py"), module("v66_check", KIT / "check_lane.py")
    sys.path.remove(str(KIT))


@pytest.fixture(scope="module")
def tape(kit):
    return kit[0].Tape(MOUNTS[0])


def test_the_kit_carries_the_frozen_rules(kit):
    from t62sdk import BookLimits

    build = module("v66_build_kit", d.ROOT / "tools/v66_build_kit.py")
    assert json.loads((KIT / "docs/RULES.json").read_text()) == build.rules()
    assert BookLimits() == BookLimits(**d.load()["engine"]["book_limits"])


def test_the_kit_reveals_nothing_about_the_hidden_tests():
    for path in sorted(KIT.rglob("*")):
        if path.suffix not in (".py", ".md", ".json"):
            continue
        text = path.read_text()
        text = text.replace("top40v65-stage", "")  # the interpreter's folder
        years = r"201\d|2020-0[1-6]|(?i:\bspot\b|binance|covid)"
        for leak in (years, r"(?i)holdout|catch-?up", r"(?i)team-\d"):
            assert not re.search(leak, text), f"{path.name}: {re.search(leak, text)}"


def test_the_lane_check_refuses_each_forbidden_thing(kit, tmp_path):
    check, coins = kit[1], frozenset({"DOGE", "BTC", "ETH", "HIGH"})
    good = (KIT / "templates/strategy.py").read_text()
    assert check.source_problems(good + '\nx = "BTC", "high"\n', coins) == []
    bad = {
        'x = "DOGE"': "coin name",
        'x = "dogeusdt"': "coin name",
        'x = "2022-05-09"': "date",
        "x = 1652054400000": "date",
        "import os": "import",
        "x = open": "not allowed",
        "x = frame.open": "frame",
        "ctx.open_interest()": "open interest",
        "def fit(training): pass": "decide",
        "x = (": "syntax",
    }
    for line, reason in bad.items():
        assert reason in " ".join(check.source_problems(f"{good}\n{line}\n", coins)), line

    (tmp_path / "strategy.py").write_text(good)
    configuration = {"idea": "clock", "a": 1, "b": [2, 3], "c": "x=4,y=5", "d": True}
    (tmp_path / "configuration.json").write_text(json.dumps(configuration))
    problems = " ".join(check.file_problems(tmp_path, "coin_age", coins, 5))
    assert '"idea": "coin_age"' in problems and "6 parameters" in problems


@needs_data
def test_the_starter_book_passes_the_lane_check():
    done = subprocess.run(
        [sys.executable, "-B", KIT / "check_lane.py", KIT / "templates", "--idea", "market_trend"],
        env={"T14_TRAINING_DATA": str(MOUNTS[0]), "OPENBLAS_NUM_THREADS": "1"},
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "CHECK PASSED", done.stdout + done.stderr


@needs_data
def test_a_strategy_receives_funding_and_nothing_from_the_future(kit, tape):
    now = pd.Timestamp("2022-06-06", tz="UTC")
    context = kit[0].Context(tape, now, None, None, None)
    funding = context.funding(days=14)
    assert len(funding) > 1000 and funding["symbol"].nunique() == 40
    assert funding["funding_time"].max() < now
    assert context.bars("close", hours=48).index[-1] == now - pd.Timedelta(hours=1)
    assert (context.notices()["announced_at"] < now).all()
    first = tape.members.groupby("symbol")["week"].min()
    later = first.index[first > now][0]
    with pytest.raises(ValueError, match="never in the universe"):
        context.bars("close", hours=24, symbols=[later])


@needs_data
def test_a_book_that_needs_funding_fails_the_lane_check(tmp_path):
    source = (KIT / "templates/strategy.py").read_text()
    line = "            if ctx.account.halted:\n"
    assert source.count(line) == 1
    source = source.replace(line, "            if ctx.funding(days=7).empty:\n")
    (tmp_path / "strategy.py").write_text(source)
    shutil.copyfile(KIT / "templates/configuration.json", tmp_path / "configuration.json")
    done = subprocess.run(
        [sys.executable, "-B", KIT / "check_lane.py", tmp_path, "--idea", "market_trend"],
        env={"T14_TRAINING_DATA": str(MOUNTS[0]), "OPENBLAS_NUM_THREADS": "1"},
        capture_output=True,
        text=True,
    )
    assert "quarters without funding payments" in done.stdout and done.returncode == 1


def test_the_helper_lets_a_book_be_only_long_or_only_short(kit):
    from t62sdk import BookLimits, enforce_exposure_limits

    coins = pd.Series(0.02, [f"C{i}" for i in range(40)])
    for side in (1, -1):
        kept = enforce_exposure_limits(side * coins, BookLimits())
        assert kept.sum() == pytest.approx(side * 0.35, abs=0.001) and len(kept) == 40


DIRECTION = """
import numpy as np
from t62sdk import Book, Position


def build_strategy(configuration):
    class Direction:
        def decide(self, ctx):
            market = ctx.benchmark("BTC", "close", hours=672)
            side = np.sign(market.iloc[-1] / market.iloc[0] - 1)
            coins = sorted(member.symbol for member in ctx.universe)
            return Book(tuple(Position(c, float(side) * 0.01, 0.12) for c in coins))

    return Direction()
"""


@needs_data
@pytest.mark.skipif(19 not in os.sched_getaffinity(0), reason="the engine needs CPU 19")
def test_the_simulator_agrees_with_the_engine_on_a_directional_book(kit, tape, tmp_path):
    design = d.load()
    period = {"start": "2022-04-18T00:00:00Z", "end": "2022-10-17T00:00:00Z"}
    design["calendar"]["visible"] = period
    source = tmp_path / "strategy.py"
    source.write_text(DIRECTION)
    identity = json.loads((d.HOME / "data.json").read_text())["visible"]
    official = exam.replay(source, KIT, {}, exam.store(identity), design, "visible")
    names: dict = {}
    exec(DIRECTION, names)
    local = kit[0].simulate(tape, names["build_strategy"], {}, **period)
    assert official["errors"] == local["errors"] == []
    assert all(official["safety"].values()), official["safety"]
    np.testing.assert_allclose(local["daily"], official["daily"], atol=5e-4)
    common = pd.read_csv(KIT / "docs/common.csv", index_col=0, parse_dates=True)
    theirs = verdict.unique(official["daily"], common.loc[official["daily"].index])
    assert kit[0].summary(local)["unique_sharpe"] == pytest.approx(theirs, abs=0.03)
    assert official["equity"].iloc[-1] == pytest.approx(float((1 + official["daily"]).prod()))
