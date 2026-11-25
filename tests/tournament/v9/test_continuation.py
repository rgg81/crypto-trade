"""A3: the shared continuation library runs a real cycle on a synthetic generation.

The historical and extended stores are built from the SAME canonical frames to two ends, so the
prefix is byte-identical. A qualified run over the historical store is the reference; a replay over
the extended store must reproduce the seam exactly (checkpoint, equity, books, fills) and continue
into the forward hours. Adversarial: a changed configuration or a tampered book must fail parity.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import continuation as cont
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import fixture_frames, write_canonical
from crypto_trade.tournament.v9.universe import build_membership
from crypto_trade.tournament.v16.export import export_kit
from crypto_trade.tournament.v16.policy import engine_policy
from crypto_trade.tournament.v16.qualification import _persist_run, read_frame
from crypto_trade.tournament.v16.runtime import ROOT
from crypto_trade.tournament.v16.synthetic import fixture_design

_STRATEGY = (
    "from t16sdk import Book, Position\n"
    "class Fixture:\n"
    "    def __init__(self, w): self.w = w\n"
    "    def decide(self, ctx):\n"
    "        allowed = {m.symbol for m in ctx.universe}\n"
    "        positions = (Position('BTCUSDT', self.w, .3), Position('ETHUSDT', .03, .3))\n"
    "        return Book(tuple(p for p in positions if p.symbol in allowed))\n"
    "def build_strategy(configuration): return Fixture(float(configuration.get('weight', 0.04)))\n"
)


@pytest.fixture(scope="module")
def account(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("continuation")
    start = pd.Timestamp("2000-01-03", tz="UTC")
    prototype = fixture_design("1" * 64)
    rule = engine_policy(prototype).universe
    frames = fixture_frames(start=start.isoformat(), weeks=20, n_symbols=2, seed=13)
    frames["membership"] = build_membership(
        aggregate_8h(frames["bars_1h"]),
        frames["contracts"],
        notices_from_frame(frames["notices"]),
        pd.date_range(start, start + pd.Timedelta(weeks=20), freq="W-MON", inclusive="left", unit="us"),
        rule=rule,
    )
    canonical = write_canonical(tmp_path / "canonical", frames)
    historical_id = build_generation(
        canonical, tmp_path / "generations", start=start, end=start + pd.Timedelta(weeks=16)
    )
    extended_id = build_generation(
        canonical, tmp_path / "generations", start=start, end=start + pd.Timedelta(weeks=20)
    )
    store = CausalStore.open(tmp_path / "generations" / historical_id)
    extended = CausalStore.open(tmp_path / "generations" / extended_id)
    design = fixture_design(store.id)
    kit = tmp_path / "kit"
    export_kit(kit, design=design, python=ROOT / ".venv/bin/python", synthetic=True)
    source = tmp_path / "source" / "strategy.py"
    source.parent.mkdir()
    source.write_text(_STRATEGY)
    worker = WorkerSpec(
        ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), configuration={"weight": 0.04},
        sdk_package="t16sdk",
    )
    policy = engine_policy(design)
    origin = pd.Timestamp(design["evaluation"]["folds"][0]["start"])
    seam = store.end
    config = EngineConfig(**design["execution"]["engine_config"])
    qualified = run_coupled(
        source, store, start=origin, end=seam, worker=worker, cost_multiplier=1.0,
        training_start=start, warmup_start=start, horizon_days=7,
        refit_weeks=design["execution"]["refit_weeks"], config=config, policy=policy,
        checkpoint_times=[seam],
    )
    assert qualified.simulation.final_state.holdings
    historical = tmp_path / "historical"
    historical.mkdir()
    _persist_run(qualified, historical, "cost-1.0")
    return dict(
        store=store, extended=extended, worker=worker, source=source, design=design, policy=policy,
        origin=origin, seam=seam, config=config, historical=historical, start=start, qualified=qualified,
    )


def _published(account):
    directory = account["historical"] / "cost-1.0"
    return dict(
        expected_checkpoints=json.loads((directory / "checkpoints.json").read_text()),
        equity_frame=read_frame(directory, "hourly_equity"),
        books_frame=read_frame(directory, "books"),
        fills_frame=read_frame(directory, "fills"),
    )


def _replay(account, worker, store):
    return cont.replay(
        account["source"], store, worker=worker, origin=account["origin"], end=store.end,
        training_start=account["start"], warmup_start=account["start"], horizon_days=7,
        refit_weeks=account["design"]["execution"]["refit_weeks"], cost_multiplier=1.0,
        config=account["config"], checkpoint_times=[account["seam"]], policy=account["policy"],
    )


def test_real_cycle_replays_prefix_and_proves_seam(account):
    paper = _replay(account, account["worker"], account["extended"])
    verdict = cont.seam_parity(paper, seam=account["seam"], **_published(account))
    assert verdict["passed"], verdict
    forward = cont.forward_summary(paper, account["seam"], decisions=0)
    assert forward["hours"] > 0
    assert forward["start"] == account["seam"].isoformat()


def test_changed_configuration_fails_parity(account):
    worker = dataclasses.replace(account["worker"], configuration={"weight": 0.08})
    paper = _replay(account, worker, account["extended"])
    verdict = cont.seam_parity(paper, seam=account["seam"], **_published(account))
    assert not verdict["passed"]
    assert not verdict["books_identical"]


def test_tampered_book_fails_parity(account):
    published = _published(account)
    books = published["books_frame"].copy()
    row = books[books["weight"].notna()].index[0]
    books.loc[row, "weight"] = float(books.loc[row, "weight"]) + 0.05
    published["books_frame"] = books
    verdict = cont.seam_parity(account["qualified"], seam=account["seam"], **published)
    assert not verdict["passed"]
    assert not verdict["books_identical"]