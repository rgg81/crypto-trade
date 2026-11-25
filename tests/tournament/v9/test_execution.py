import dataclasses
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v9_fixtures import make_fixture_store

from crypto_trade.tournament.v9 import engine
from crypto_trade.tournament.v9.artifacts import evaluation_key, snapshot_bundle
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.export import export_kit, verify_kit
from crypto_trade.tournament.v9.market import MarketData
from crypto_trade.tournament.v9.sdk import Book, Position
from crypto_trade.tournament.v9.source_review import review
from crypto_trade.tournament.v9.store import CausalStore


def market(closes, opens=None, *, traded=None, volume=1e12):
    opens = opens if opens is not None else closes
    high = np.maximum(opens, closes)
    low = np.minimum(opens, closes)
    n = len(closes)
    return MarketData(
        hours=pd.date_range("2026-01-05", periods=n, freq="h", tz="UTC", unit="us"),
        symbols=("AAA",),
        open=np.array(opens, dtype=float)[:, None],
        high=high[:, None],
        low=low[:, None],
        close=np.array(closes, dtype=float)[:, None],
        traded=np.ones((n, 1), bool) if traded is None else np.array(traded)[:, None],
        quote_volume=np.full((n, 1), volume),
        funding_hour=np.array([], dtype=int),
        funding_symbol=np.array([], dtype=int),
        funding_rate=np.array([]),
        funding_mark=np.array([]),
        exits=(),
        minutes=(),
        terminations={},
    )


def test_governor_marks_initial_peak_exits_next_open_and_cannot_reenter():
    data = market([100.0, 80.0, 81.0, 82.0], opens=[100.0, 100.0, 79.0, 81.0])
    cfg = dataclasses.replace(
        engine.EngineConfig.from_policy(), execution_delay_hours=0, participation=math.inf
    )
    books = [engine.WeekBook(data.hours[0], "valid", Book((Position("AAA", 1.0, 0.3),)))]
    result = engine.simulate(
        books,
        data,
        start=data.hours[0],
        end=data.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=1.0,
        config=cfg,
    )
    assert result.final_state.halted
    assert result.final_state.maximum_drawdown >= 0.20
    assert result.final_state.high_water == 100000.0
    exits = result.fills[result.fills.reason == "portfolio_stop"]
    assert len(exits) == 1 and exits.iloc[0].time == data.hours[2]
    assert exits.iloc[0].price == 79.0
    assert exits.iloc[0].cost / exits.iloc[0].notional == pytest.approx(0.00125)
    checkpoint = result.final_state.to_json()
    assert engine.EngineState.from_json(checkpoint).to_json() == checkpoint
    checkpoint["high_water"] = (-1.0).hex()
    with pytest.raises(ValueError):
        engine.EngineState.from_json(checkpoint)


def test_pending_governor_exit_survives_boundary_and_empty_liquidity():
    data = market([100.0, 80.0, 80.0, 80.0], opens=[100.0, 100.0, 80.0, 80.0], volume=1e12)
    cfg = dataclasses.replace(
        engine.EngineConfig.from_policy(), execution_delay_hours=0, participation=math.inf
    )
    book = engine.WeekBook(data.hours[0], "valid", Book((Position("AAA", 1.0, 0.3),)))
    first = engine.simulate(
        [book], data, start=data.hours[0], end=data.hours[2], cost_multiplier=2.0, config=cfg
    )
    assert first.final_state.pending and first.final_state.halted
    second = engine.simulate(
        [],
        data,
        start=data.hours[2],
        end=data.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=2.0,
        config=cfg,
        state=first.final_state,
    )
    whole = engine.simulate(
        [book],
        data,
        start=data.hours[0],
        end=data.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=2.0,
        config=cfg,
    )
    assert second.final_state.to_json() == whole.final_state.to_json()
    assert second.final_state.high_water == first.final_state.high_water


def test_cache_requires_account_learned_and_random_state():
    fields = dict(
        bundle="bundle",
        configuration={},
        data="data",
        policy="policy",
        runtime="runtime",
        scenario=1.0,
        stage="holdout",
        start="start",
        end="end",
        account={"cash": 100},
        learned_state="learned",
        random_state="rng",
    )
    initial = evaluation_key(**fields)
    for change in (
        dict(account={"cash": 99}),
        dict(learned_state="new"),
        dict(random_state="new"),
        dict(scenario=2.0),
    ):
        assert evaluation_key(**(fields | change)) != initial


def test_snapshot_is_immutable_and_rejects_symlinks(tmp_path):
    source = tmp_path / "strategy.py"
    source.write_text("def build_strategy():\n    return None\n")
    identity, path = snapshot_bundle(source, tmp_path / "bundles", {})
    old = path.read_bytes()
    source.write_text("raise RuntimeError\n")
    assert path.read_bytes() == old
    assert {p.name for p in path.parent.iterdir()} == {"strategy.py"}
    link = tmp_path / "link.py"
    link.symlink_to(source)
    with pytest.raises(OSError):
        snapshot_bundle(link, tmp_path / "bundles", {})


def test_kit_has_no_organizer_closure_or_fixtures_and_new_sdk_is_allowed(tmp_path):
    kit = tmp_path / "kit"
    identity = export_kit(kit, python=Path.cwd() / ".venv/bin/python")
    assert verify_kit(kit) == identity
    assert not any(p.name in (".git", "crypto_trade", "tests") for p in kit.rglob("*"))
    assert not review(
        "from t9sdk import Feature, FeatureSet, PipelineStrategy, portfolio",
        asset_names=frozenset(),
    )
    kit.chmod(0o755)
    (kit / "extra.py").write_text("pass")
    with pytest.raises(ValueError):
        verify_kit(kit)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    return CausalStore.open(make_fixture_store(tmp_path_factory.mktemp("v9-coupled"), weeks=12))


def test_confined_coupled_pipeline_trains_only_preceding_data_and_replays(tmp_path, store):
    kit = tmp_path / "kit"
    export_kit(kit, python=Path.cwd() / ".venv/bin/python")
    source = tmp_path / "source" / "strategy.py"
    source.parent.mkdir()
    source.write_text("""from t9sdk import Feature, FeatureSet, PipelineStrategy
from sklearn.linear_model import Ridge

def build_strategy(configuration):
    return PipelineStrategy(FeatureSet([Feature("return", "return", 168)]),
                            Ridge(alpha=1.), gross=.1)
""")
    worker = WorkerSpec(Path.cwd() / ".venv/bin/python", kit, "plain", cpus=(18,), configuration={})
    args = dict(
        start=pd.Timestamp("2021-02-15", tz="UTC"),
        end=pd.Timestamp("2021-03-01", tz="UTC"),
        worker=worker,
        cost_multiplier=1.0,
        training_start=pd.Timestamp("2021-01-11", tz="UTC"),
        warmup_start=pd.Timestamp("2021-01-04", tz="UTC"),
    )
    first = run_coupled(source, store, **args)
    assert first.measurements.invalid_weeks == 0, [(w.status, w.detail) for w in first.stream.weeks]
    second = run_coupled(source, store, **args)
    assert first.stream.sha256() == second.stream.sha256()
    assert first.simulation.final_state.to_json() == second.simulation.final_state.to_json()


def test_fitted_account_aware_integrity_includes_training_transforms(tmp_path, store):
    from crypto_trade.tournament.v9.verification import verify_strategy

    kit = tmp_path / "kit"
    export_kit(kit, python=Path.cwd() / ".venv/bin/python")
    source = tmp_path / "source" / "strategy.py"
    source.parent.mkdir()
    source.write_text("""from t9sdk import Feature, FeatureSet, PipelineStrategy
from sklearn.linear_model import Ridge

def build_strategy(configuration):
    return PipelineStrategy(FeatureSet([Feature("return", "return", 168)]),
                            Ridge(alpha=1.), gross=.1)
""")
    worker = WorkerSpec(Path.cwd() / ".venv/bin/python", kit, "plain", cpus=(18,), configuration={})
    receipt = verify_strategy(
        source,
        store,
        worker=worker,
        start=pd.Timestamp("2021-02-15", tz="UTC"),
        end=pd.Timestamp("2021-03-01", tz="UTC"),
        training_start=pd.Timestamp("2021-01-11", tz="UTC"),
        warmup_start=pd.Timestamp("2021-01-04", tz="UTC"),
        scratch=tmp_path / "verification",
        runtime_identity="synthetic-test",
        require_confinement=False,
    )
    assert receipt["passed"], receipt["checks"]
    assert not receipt["readiness_evidence"]


def test_operational_failure_halts_account_even_after_valid_target_arrives():
    data = market([100.0, 100.0, 100.0, 100.0])
    cfg = dataclasses.replace(
        engine.EngineConfig.from_policy(), execution_delay_hours=0, participation=math.inf
    )
    weeks = [
        engine.WeekBook(data.hours[0], "error", None),
        engine.WeekBook(data.hours[1], "valid", Book((Position("AAA", 0.3, 0.1),))),
    ]
    result = engine.simulate(
        weeks,
        data,
        start=data.hours[0],
        end=data.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=1.0,
        config=cfg,
    )
    assert result.final_state.operational_halt
    assert not result.final_state.halted
    assert result.fills.empty
    assert engine.EngineState.from_json(result.final_state.to_json()).operational_halt


def test_training_reader_resamples_ohlcv_with_availability_indexes(tmp_path):
    from crypto_trade.tournament.v9.eda import TrainingData

    reader = TrainingData.__new__(TrainingData)
    reader.root = tmp_path
    reader.hours = pd.date_range("2020-01-06", periods=4, freq="h", tz="UTC")
    reader.symbols = ("AAA",)
    reader.manifest = dict(cut="2020-01-06T04:00:00Z", oi_available_lag_minutes=10)
    (tmp_path / "bars").mkdir()
    (tmp_path / "oi").mkdir()
    for field in ("open", "high", "low", "close", "volume"):
        np.save(tmp_path / "bars" / (field + ".npy"), np.array([10.0, 30.0, 20.0, 40.0])[:, None])
    assert reader.panel("open", frequency="4h").iloc[0, 0] == 10.0
    assert reader.panel("high", frequency="4h").iloc[0, 0] == 40.0
    assert reader.panel("low", frequency="4h").iloc[0, 0] == 10.0
    assert reader.panel("close", frequency="4h").iloc[0, 0] == 40.0
    assert reader.panel("volume", frequency="4h").iloc[0, 0] == 100.0
    np.save(tmp_path / "oi/oi.npy", np.ones((4, 1)))
    interest = reader.open_interest("oi")
    assert interest.index[0] == reader.hours[0] + pd.Timedelta(hours=1, minutes=10)
    assert interest.index[-1] < pd.Timestamp(reader.manifest["cut"])
