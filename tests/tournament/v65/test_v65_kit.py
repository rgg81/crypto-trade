"""The kit: same rules as the freeze, no leak, and a simulator that agrees with the engine."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design as d
from crypto_trade.tournament.v65 import exam

KIT = d.ROOT / "tournament/top40-v65/kit"
CONTROLS = d.ROOT / "tournament/top40-v65/controls/strategy.py"
MOUNTS = sorted((Path.home() / ".top40v65-stage/training").glob("is-*"))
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
    yield module("v65_backtest", KIT / "backtest.py"), module("v65_check", KIT / "check_lane.py")
    sys.path.remove(str(KIT))


@pytest.fixture(scope="module")
def tape(kit):
    return kit[0].Tape(MOUNTS[0])


def test_the_kit_carries_the_frozen_rules(kit):
    from t62sdk import BookLimits

    build = module("v65_build_kit", d.ROOT / "tools/v65_build_kit.py")
    assert json.loads((KIT / "docs/RULES.json").read_text()) == build.rules()
    assert BookLimits() == BookLimits(**d.load()["engine"]["book_limits"])


def test_the_kit_reveals_nothing_about_sealed_dates_or_other_editions():
    for path in sorted(KIT.rglob("*")):
        if path.suffix not in (".py", ".md", ".json"):
            continue
        text = path.read_text()
        editions = r"\b[vV](?!30)[1-6]\d\b"  # v30 is a 30-day volatility
        for leak in (editions, r"202[5-9]", r"(?i)holdout|catch-?up", r"(?i)team-\d"):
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
    configuration = {"family": "carry", "a": 1, "b": [2, 3], "c": "x=4,y=5", "d": True}
    (tmp_path / "configuration.json").write_text(json.dumps(configuration))
    problems = " ".join(check.file_problems(tmp_path, "trend", coins, 5))
    assert '"family": "trend"' in problems and "6 parameters" in problems


@needs_data
def test_the_starter_book_passes_the_lane_check():
    done = subprocess.run(
        [sys.executable, "-B", KIT / "check_lane.py", KIT / "templates", "--family", "trend"],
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
    with pytest.raises(ValueError, match="never in the universe"):
        context.bars("close", hours=24, symbols=["MEWUSDT"])


BROKEN = """

_carry = build_strategy


def build_strategy(configuration):
    carry = _carry({"book": "carry"})

    class Broken:
        weeks = 0

        def decide(self, ctx):
            self.weeks += 1
            book = carry.decide(ctx)
            return Book((Position("NOSUCHUSDT", 0.1, 0.1),)) if self.weeks == 5 else book

    return Broken()
"""


@needs_data
@pytest.mark.skipif(19 not in os.sched_getaffinity(0), reason="the engine needs CPU 19")
@pytest.mark.parametrize("broken", [False, True])
def test_the_simulator_agrees_with_the_engine_through_a_crash(kit, tape, tmp_path, broken):
    """Carry, over the quarter in which LUNA collapsed: it needs funding, stops and short sales.
    One invalid book closes the account for good in both."""

    design = d.load()
    period = {"start": "2022-04-18T00:00:00Z", "end": "2022-07-18T00:00:00Z"}
    generation = repo.generations_root() / design["data"]["visible"]["exam_a"]
    source = tmp_path / "strategy.py"
    source.write_text(CONTROLS.read_text() + (BROKEN if broken else ""))
    official = exam.exam(
        source,
        {"book": "carry"},
        CausalStore.open(generation, verify=False),
        design,
        worker=WorkerSpec(Path(sys.executable), KIT, "plain", cpus=(19,), sdk_package="t62sdk"),
        period=period,
    )
    names: dict = {}
    exec(source.read_text(), names)
    local = kit[0].simulate(tape, names["build_strategy"], {"book": "carry"}, **period)
    assert len(local["errors"]) == official["report"]["invalid_decisions"] == broken
    assert (local["daily"][40:] == 0).all() == (official["daily"][40:] == 0).all() == broken
    assert local["stops"] > (5 if broken else 20)
    np.testing.assert_allclose(local["daily"], official["daily"], atol=5e-4)
    assert local["turnover"] == pytest.approx(
        official["report"]["annualized_one_way_turnover"], rel=0.01
    )
