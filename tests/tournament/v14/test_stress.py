"""Only temporary generated markets and an organizer-written synthetic strategy are executed."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import io
import json
import shutil

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule
from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS, OI_FIELDS
from crypto_trade.tournament.v9.simulation import load_market
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore, verify_root
from crypto_trade.tournament.v9.synthetic import fixture_frames, write_canonical
from crypto_trade.tournament.v14.qualification import _persist_run, read_frame, verify_report
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.stress import (
    build_stressed_store,
    cached_stressed_store,
    execute_stress,
    fixture_stresses,
    validate_stress_spec,
)
from crypto_trade.tournament.v14.stress_store import open_stress_store, verify_stress_store


@pytest.fixture
def market(tmp_path):
    start = pd.Timestamp("2000-01-03", tz="UTC")
    canonical = write_canonical(
        tmp_path / "canonical", fixture_frames(start="2000-01-03", weeks=4, n_symbols=3, seed=13)
    )
    identity = build_generation(
        canonical, tmp_path / "base", start=start, end=start + pd.Timedelta(weeks=4)
    )
    return CausalStore.open(tmp_path / "base" / identity)


@pytest.fixture
def setup_run(tmp_path, market):
    sdk = tmp_path / "organizer-sdk/t9sdk"
    shutil.copytree(
        ROOT / "src/crypto_trade/tournament/v9/sdk",
        sdk,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    source = tmp_path / "source/strategy.py"
    source.parent.mkdir()
    source.write_text(
        "from t9sdk import Book,Position\n"
        "class Fixture:\n"
        " def decide(self,ctx):\n"
        "  return Book((Position('BTCUSDT',.1,.3),))\n"
        "def build_strategy(configuration): return Fixture()\n"
    )
    config = EngineConfig(
        fee_bps=2.0,
        slippage_bps=3.0,
        stop_extra_bps=4.0,
        delisting_extra_bps=5.0,
        participation=0.001,
        participation_lookback_hours=24,
        dust_fraction=1e-9,
        initial_equity=100_000.0,
        no_notice_lookback_days=7,
        execution_delay_hours=3,
    )
    start, end = market.start + pd.Timedelta(weeks=2), market.start + pd.Timedelta(weeks=3)
    arguments = dict(
        source=source,
        store=market,
        start=start,
        end=end,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", sdk.parent, "plain", cpus=(18,), configuration={}
        ),
        cost_multiplier=2.0,
        training_start=market.start,
        warmup_start=market.start,
        horizon_days=7,
        refit_weeks=1,
        config=config,
        checkpoint_times=[end],
        failure_root=tmp_path / "failures",
        policy=dataclasses.replace(
            POLICY,
            universe=UniverseRule(
                trailing_days=7,
                minimum_history_days=7,
                persistence_window_weeks=1,
                persistence_minimum_weeks=1,
            ),
        ),
    )
    binding = dict(
        design="1" * 64,
        source=hashlib.sha256(source.read_bytes()).hexdigest(),
        configuration=digest({}),
        data=market.id,
        implementation="2" * 64,
        classification="synthetic",
    )
    specs = {spec["family"]: spec for spec in fixture_stresses(start, end, ["BTCUSDT", "ETHUSDT"])}
    return arguments, binding, specs


@pytest.mark.parametrize(
    "family",
    [
        "directional_gap",
        "trend_reversal_whipsaw",
        "correlation_concentration",
        "adverse_funding",
        "execution_liquidity",
        "lifecycle_universe_exit",
        "missing_stale_information",
        "joint_shock_restart",
    ],
)
def test_each_registry_family_freezes_an_actual_executable_transformation(
    tmp_path, market, setup_run, family
):
    arguments, binding, specs = setup_run
    stressed, receipt = build_stressed_store(
        specs[family], market, root=tmp_path / (family + "-market"), policy=POLICY, binding=binding
    )
    assert stressed.id != market.id
    assert receipt["changes"] and all(receipt["domain_checks"].values())
    assert verify_root(market.root)["id"] == market.id
    assert verify_stress_store(stressed.root, expected_id=stressed.id)["id"] == stressed.id
    assert stressed.transform is None
    start, end = arguments["start"], arguments["end"]
    loaded = load_market(stressed, start, end, list(market.symbols))
    at = pd.Timestamp(
        specs[family]["parameters"].get("at", specs[family]["parameters"].get("start"))
    )
    when = at + pd.Timedelta(hours=1)
    observed = stressed.bars("close", when, 1, ["BTCUSDT"]).iloc[0, 0]
    raw = loaded.close[loaded.hour_index(at), loaded.symbol_index("BTCUSDT")]
    assert observed == raw or (np.isnan(observed) and np.isnan(raw))
    if family == "directional_gap":
        k, si = int(market.hours.get_loc(at)), market.symbols.index("BTCUSDT")
        assert np.array_equal(
            stressed.raw_array("bars/close")[:k], market.raw_array("bars/close")[:k], equal_nan=True
        )
        assert stressed.raw_array("bars/open")[k, si] == pytest.approx(
            market.raw_array("bars/open")[k, si] * np.exp(-0.15)
        )
    if family == "correlation_concentration":
        hi = pd.Timestamp(specs[family]["parameters"]["end"])
        lo, k = int(market.hours.get_loc(at)), int(market.hours.get_loc(hi))
        closes = stressed.raw_array("bars/close")[lo - 1 : k]
        changes = np.diff(np.log(closes), axis=0)
        assert np.ptp(changes[:, market.symbols.index("ETHUSDT")]) < 1e-12
    if family == "lifecycle_universe_exit":
        assert any(exit_.symbol == "BTCUSDT" for exit_ in loaded.exits)
        settlement = pd.Timestamp(specs[family]["parameters"]["settlement_at"])
        assert not stressed.raw_array("traded")[
            market.hours >= settlement, market.symbols.index("BTCUSDT")
        ].any()


@pytest.mark.parametrize(
    "defect", ["callback", "executor", "no_op", "unknown_parameter", "unsafe_id", "bad_time"]
)
def test_arbitrary_or_invalid_stress_cannot_pass(setup_run, defect):
    spec = copy.deepcopy(setup_run[2]["directional_gap"])
    if defect == "callback":
        spec["parameters"] = {"fixture_only": True}
    elif defect == "executor":
        spec["parameters"]["executor"] = "baseline-pass-through"
    elif defect == "no_op":
        spec["parameters"]["log_gap"] = 0
    elif defect == "unknown_parameter":
        spec["parameters"]["callback"] = "baseline"
    elif defect == "unsafe_id":
        spec["id"] = "../escape"
    else:
        spec["parameters"]["at"] = "2000-01-11"
    with pytest.raises(ValueError):
        validate_stress_spec(spec)


def test_market_executor_runs_the_real_shocked_engine_and_commits_receipt(tmp_path, setup_run):
    arguments, binding, specs = setup_run
    result = execute_stress(
        specs["directional_gap"], arguments, root=tmp_path / "gap", binding=binding
    )
    assert (
        result.kind == "market_run"
        and result.coupled.simulation.final_state.time == arguments["end"]
    )
    assert all(result.checks.values())
    assert result.receipt["transformation"]["changes"]["bars/open"]
    assert result.receipt["stressed_data"] != binding["data"]
    assert len(result.coupled.simulation.fills) > 0
    assert (tmp_path / "gap/receipt.json").is_file()
    entries = _persist_run(
        result.coupled, tmp_path, "compressed", config=arguments["config"], compressed=True
    )
    _persist_run(
        result.coupled, tmp_path, "compressed-repeat", config=arguments["config"], compressed=True
    )
    assert not list((tmp_path / "compressed").glob("*.csv"))
    for path in (tmp_path / "compressed").glob("*.csv.gz"):
        assert path.read_bytes() == (tmp_path / "compressed-repeat" / path.name).read_bytes()
    pd.testing.assert_frame_equal(
        read_frame(tmp_path / "compressed", "fills", dtype=str, keep_default_na=False),
        pd.read_csv(
            io.StringIO(result.coupled.simulation.fills.to_csv()), dtype=str, keep_default_na=False
        ),
    )
    (tmp_path / "compressed/fills.csv").write_text("competing frame")
    with pytest.raises(ValueError, match="exactly one"):
        read_frame(tmp_path / "compressed", "fills")
    report = dict(schema="top40-v14-numerical-v1", binding=binding, artifacts=entries)
    report["identity"] = digest(report)
    atomic_json(tmp_path / "report.json", report)
    assert (
        verify_report(tmp_path / "report.json", binding=binding)["identity"] == report["identity"]
    )
    target = tmp_path / "compressed/fills.csv.gz"
    target.chmod(0o600)
    target.write_bytes(b"tampered compressed bytes")
    with pytest.raises(ValueError, match="committed numerical artifact changed"):
        verify_report(tmp_path / "report.json", binding=binding)
    with pytest.raises(ValueError, match="overwrite"):
        execute_stress(specs["directional_gap"], arguments, root=tmp_path / "gap", binding=binding)


@pytest.mark.parametrize(
    "family",
    [
        "trend_reversal_whipsaw",
        "correlation_concentration",
        "adverse_funding",
        "execution_liquidity",
        "lifecycle_universe_exit",
    ],
)
def test_other_market_families_run_real_accounting_and_lifecycle(tmp_path, setup_run, family):
    arguments, binding, specs = setup_run
    result = execute_stress(specs[family], arguments, root=tmp_path / family, binding=binding)
    assert result.kind == "market_run" and all(result.checks.values())
    assert result.coupled.simulation.final_state.time == arguments["end"]
    if family == "lifecycle_universe_exit":
        fills = result.coupled.simulation.fills
        assert (fills["reason"] == "delisting").any()
        assert "BTCUSDT" not in result.coupled.simulation.final_state.holdings
    if family == "adverse_funding":
        assert result.coupled.simulation.funding["amount"].sum() < 0
    if family == "execution_liquidity":
        effective = result.receipt["effective_engine_config"]
        assert effective["fee_bps"] == arguments["config"].fee_bps * 3
        assert effective["execution_delay_hours"] == arguments["config"].execution_delay_hours + 2


def test_missing_data_refuses_with_actual_holdings_and_restores_complete_account(
    tmp_path, setup_run
):
    arguments, binding, specs = setup_run
    result = execute_stress(
        specs["missing_stale_information"], arguments, root=tmp_path / "fault", binding=binding
    )
    assert result.kind == "fault_refusal"
    assert all(result.checks.values())
    protected = result.receipt["protected_account"]
    assert protected["holdings"]["BTCUSDT"]["quantity"] != float(0).hex()
    assert result.receipt["recovery"]["restored_account"] == protected
    assert result.receipt["failure"]["receipt"]
    assert json.loads((tmp_path / "fault/receipt.json").read_text())["status"] == "passed"


@pytest.mark.parametrize("flat", [False, True])
def test_joint_restart_replays_prices_cash_positions_costs_funding_and_seam(
    tmp_path, setup_run, flat
):
    arguments, binding, specs = setup_run
    if flat:
        source = arguments["source"]
        source.write_text(source.read_text().replace("Position('BTCUSDT',.1,.3),", ""))
        binding = binding | dict(source=hashlib.sha256(source.read_bytes()).hexdigest())
    result = execute_stress(
        specs["joint_shock_restart"], arguments, root=tmp_path / "restart", binding=binding
    )
    assert result.kind == "market_run" and all(result.checks.values())
    assert result.receipt["recovery"]["restored_account"] == result.receipt["protected_account"]
    assert bool(result.receipt["protected_account"]["holdings"]) is not flat
    assert result.receipt["open_holdings_at_fixed_restart"] == (0 if flat else 1)
    assert {"bars/open", "funding", "bars/quote_volume"} <= set(
        result.receipt["transformation"]["changes"]
    )


def test_never_held_fault_is_not_run_and_cannot_claim_behavior_pass(tmp_path, setup_run):
    arguments, binding, specs = setup_run
    spec = copy.deepcopy(specs["missing_stale_information"])
    spec["parameters"]["symbol"] = "ETHUSDT"
    result = execute_stress(spec, arguments, root=tmp_path / "unused", binding=binding)
    assert result.kind == "not_run" and result.receipt["status"] == "not_run"
    assert "held symbol" in result.receipt["reason"]


def test_generation_output_cannot_follow_symlink_or_write_another_edition(
    tmp_path, market, setup_run
):
    _, binding, specs = setup_run
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    for root in (alias / "generation", tmp_path / "top40-v12/generation"):
        with pytest.raises(ValueError):
            build_stressed_store(
                specs["directional_gap"], market, root=root, policy=POLICY, binding=binding
            )
    assert list(outside.iterdir()) == []


def test_cached_market_is_shared_across_distinct_candidate_bindings(tmp_path, setup_run):
    arguments, binding, specs = setup_run
    first, _ = cached_stressed_store(
        specs["directional_gap"],
        arguments["store"],
        root=tmp_path / "cache",
        policy=arguments["policy"],
        binding=binding,
    )
    second, _ = cached_stressed_store(
        specs["directional_gap"],
        arguments["store"],
        root=tmp_path / "cache",
        policy=arguments["policy"],
        binding=binding | dict(source="3" * 64, configuration="4" * 64),
    )
    assert first.id == second.id and first.root == second.root
    assert len(list((tmp_path / "cache").glob("*.started.json"))) == 1
    assert len(list((tmp_path / "cache").glob("*.json"))) == 2


@pytest.mark.parametrize("family", ["directional_gap", "missing_stale_information"])
def test_cached_generation_publication_can_finish_after_receipt_interruption(
    tmp_path, setup_run, monkeypatch, family
):
    import crypto_trade.tournament.v14.stress as stress

    arguments, binding, specs = setup_run
    original = stress.atomic_json
    interrupted = []

    def once(path, value):
        if "generation" in value and "transformation" in value and not interrupted:
            interrupted.append(str(value["generation"]))
            raise RuntimeError("synthetic interruption after generation publication")
        return original(path, value)

    monkeypatch.setattr(stress, "atomic_json", once)
    cache = tmp_path / "cache"
    with pytest.raises(RuntimeError, match="after generation"):
        cached_stressed_store(
            specs[family],
            arguments["store"],
            root=cache,
            policy=arguments["policy"],
            binding=binding,
        )
    attempt = next(cache.glob("*.started.json"))
    original_clock = attempt.read_bytes()

    def never_build(*args, **kwargs):
        raise AssertionError("already published generation must not be rebuilt")

    monkeypatch.setattr(stress, "build_stressed_store", never_build)
    restored, _ = cached_stressed_store(
        specs[family], arguments["store"], root=cache, policy=arguments["policy"], binding=binding
    )
    assert str(restored.root) == interrupted[0]
    assert attempt.read_bytes() == original_clock


def test_partial_cache_attempt_is_archived_with_its_original_clock(
    tmp_path, setup_run, monkeypatch
):
    import crypto_trade.tournament.v14.stress as stress

    arguments, binding, specs = setup_run
    original = stress.build_stressed_store
    failed = []

    def interrupted(specification, store, *, root, **kwargs):
        if not failed:
            root.mkdir()
            (root / "unfinished.txt").write_text("original interrupted evidence")
            failed.append(True)
            raise RuntimeError("synthetic interrupted build")
        return original(specification, store, root=root, **kwargs)

    monkeypatch.setattr(stress, "build_stressed_store", interrupted)
    cache = tmp_path / "cache"
    with pytest.raises(RuntimeError, match="interrupted build"):
        cached_stressed_store(
            specs["directional_gap"],
            arguments["store"],
            root=cache,
            policy=arguments["policy"],
            binding=binding,
        )
    attempt = next(cache.glob("*.started.json"))
    original_clock = attempt.read_bytes()
    restored, _ = cached_stressed_store(
        specs["directional_gap"],
        arguments["store"],
        root=cache,
        policy=arguments["policy"],
        binding=binding,
    )
    assert restored.id and attempt.read_bytes() == original_clock
    archived = next(path for path in cache.glob("*.incomplete-*") if path.is_dir())
    assert (archived / "unfinished.txt").read_text() == "original interrupted evidence"


def test_joint_restart_compares_every_row_of_a_two_position_book(tmp_path, setup_run):
    arguments, binding, specs = setup_run
    source = arguments["source"]
    source.write_text(
        "from t9sdk import Book,Position\nclass Fixture:\n def decide(self,ctx):\n"
        "  return Book((Position('BTCUSDT',.1,.3),Position('ETHUSDT',.1,.3)))\n"
        "def build_strategy(configuration): return Fixture()\n"
    )
    binding = binding | dict(source=hashlib.sha256(source.read_bytes()).hexdigest())
    result = execute_stress(
        specs["joint_shock_restart"], arguments, root=tmp_path / "two-position", binding=binding
    )
    assert result.kind == "market_run" and all(result.checks.values())
    assert len(result.receipt["protected_account"]["holdings"]) == 2


def test_cache_key_keeps_full_candidate_independent_implementation(
    tmp_path, setup_run, monkeypatch
):
    import crypto_trade.tournament.v14.qualification as qualification

    arguments, binding, specs = setup_run
    cache = tmp_path / "cache"
    monkeypatch.setattr(qualification, "implementation_identity", lambda: "1" * 64)
    first, _ = cached_stressed_store(
        specs["directional_gap"],
        arguments["store"],
        root=cache,
        policy=arguments["policy"],
        binding=binding,
    )
    monkeypatch.setattr(qualification, "implementation_identity", lambda: "2" * 64)
    second, _ = cached_stressed_store(
        specs["directional_gap"],
        arguments["store"],
        root=cache,
        policy=arguments["policy"],
        binding=binding,
    )
    assert first.root.parent != second.root.parent


@pytest.mark.parametrize("family", ["missing_stale_information", "lifecycle_universe_exit"])
def test_sparse_stress_matches_materialized_raw_causal_and_execution_views(
    tmp_path, setup_run, family
):
    arguments, binding, specs = setup_run
    sparse, _ = build_stressed_store(
        specs[family],
        arguments["store"],
        root=tmp_path / "sparse",
        policy=arguments["policy"],
        binding=binding,
    )
    physical, _ = build_stressed_store(
        specs[family],
        arguments["store"],
        root=tmp_path / "physical",
        policy=arguments["policy"],
        binding=binding,
        materialize=True,
    )
    restored = open_stress_store(sparse.root, expected_id=sparse.id)
    for name in ARRAYS:
        assert np.array_equal(restored.raw_array(name), physical.raw_array(name), equal_nan=True)
    for name in TABLES:
        pd.testing.assert_frame_equal(restored.raw_table(name), physical.raw_table(name))
    for when in (arguments["start"], arguments["start"] + pd.Timedelta(weeks=1)):
        assert restored.membership(when) == physical.membership(when)
        assert restored.exposed_symbols(when) == physical.exposed_symbols(when)
        for field in BAR_FIELDS:
            pd.testing.assert_frame_equal(
                restored.bars(field, when, 24, ["BTCUSDT", "ETHUSDT"]),
                physical.bars(field, when, 24, ["BTCUSDT", "ETHUSDT"]),
            )
            for role in ("BTC", "ETH"):
                pd.testing.assert_series_equal(
                    restored.benchmark(role, field, when, 24),
                    physical.benchmark(role, field, when, 24),
                )
        for field in OI_FIELDS:
            pd.testing.assert_frame_equal(
                restored.open_interest(field, when, 24, ["BTCUSDT", "ETHUSDT"]),
                physical.open_interest(field, when, 24, ["BTCUSDT", "ETHUSDT"]),
            )
        pd.testing.assert_frame_equal(
            restored.funding(when, days=7, symbols=["BTCUSDT"]),
            physical.funding(when, days=7, symbols=["BTCUSDT"]),
        )
        pd.testing.assert_frame_equal(
            restored.membership_history(when, weeks=2),
            physical.membership_history(when, weeks=2),
        )
        pd.testing.assert_frame_equal(restored.notices(when), physical.notices(when))
    one = load_market(restored, arguments["start"], arguments["end"], list(restored.symbols))
    two = load_market(physical, arguments["start"], arguments["end"], list(physical.symbols))
    for field in dataclasses.fields(one):
        if not field.init or field.name == "minutes":
            continue
        left, right = getattr(one, field.name), getattr(two, field.name)
        if isinstance(left, np.ndarray):
            assert np.array_equal(left, right, equal_nan=True), field.name
        elif isinstance(left, pd.DatetimeIndex):
            pd.testing.assert_index_equal(left, right)
        else:
            assert left == right, field.name
    assert len(one.minutes) == len(two.minutes)
    for left, right in zip(one.minutes, two.minutes, strict=True):
        for field in dataclasses.fields(left):
            value, expected = getattr(left, field.name), getattr(right, field.name)
            if isinstance(value, np.ndarray):
                assert np.array_equal(value, expected, equal_nan=True), field.name
            else:
                assert value == expected, field.name
    assert sum(path.stat().st_size for path in sparse.root.rglob("*") if path.is_file()) < sum(
        path.stat().st_size for path in physical.root.rglob("*") if path.is_file()
    )


@pytest.mark.parametrize("family", ["missing_stale_information", "lifecycle_universe_exit"])
def test_predeclared_held_symbol_rule_is_causal_and_never_requires_a_benchmark(
    tmp_path, setup_run, family
):
    arguments, binding, specs = setup_run
    source = arguments["source"]
    source.write_text(source.read_text().replace("'BTCUSDT'", "'ETHUSDT'"))
    binding = binding | dict(source=hashlib.sha256(source.read_bytes()).hexdigest())
    old = specs[family]["parameters"]
    selection = dict(
        method="first_causal_nonzero_holding",
        start=(arguments["start"] + pd.Timedelta(hours=4)).isoformat(),
        end=(arguments["end"] - pd.Timedelta(days=1)).isoformat(),
        tie_break="symbol_ascending",
    )
    parameters = dict(executor=old["executor"], selection=selection)
    if family == "missing_stale_information":
        parameters.update(hours=2, fault="missing_bars")
    else:
        parameters.update(settlement_delay_hours=24, exit_gap_log=-0.1)
    spec = specs[family] | dict(parameters=parameters)
    result = execute_stress(spec, arguments, root=tmp_path / "selected", binding=binding)
    assert result.kind in ("fault_refusal", "market_run") and all(result.checks.values())
    proof = result.receipt["selection"]
    assert proof["resolved_symbol"] == "ETHUSDT" and proof["baseline_cost_multiplier"] == 2.0
    assert (
        proof["selection_uses_profit"] is False and proof["protected_prefault_account"]["holdings"]
    )


def test_correlation_shock_preserves_a_staggered_listing_without_fabricating_bars(tmp_path):
    start = pd.Timestamp("2000-01-03", tz="UTC")
    shock_start = start + pd.Timedelta(weeks=2, days=1)
    listing = shock_start + pd.Timedelta(hours=12)
    frames = fixture_frames(start="2000-01-03", weeks=4, n_symbols=3, seed=13)
    for name, timestamp in (
        ("bars_1h", "open_time"),
        ("funding", "funding_time"),
        ("open_interest_1h", "hour"),
    ):
        frame = frames[name]
        frames[name] = frame[(frame.symbol != "ETHUSDT") | (frame[timestamp] >= listing)]
    contracts = frames["contracts"]
    contracts.loc[contracts.symbol == "ETHUSDT", ["onboard_time", "first_bar"]] = listing
    canonical = write_canonical(tmp_path / "canonical", frames)
    identity = build_generation(
        canonical, tmp_path / "base", start=start, end=start + pd.Timedelta(weeks=4)
    )
    base = CausalStore.open(tmp_path / "base" / identity)
    spec = next(
        item
        for item in fixture_stresses(start + pd.Timedelta(weeks=2), base.end, ["BTCUSDT"])
        if item["family"] == "correlation_concentration"
    )
    stressed, receipt = build_stressed_store(
        spec,
        base,
        root=tmp_path / "shock",
        policy=POLICY,
        binding=dict(design="1" * 64, data=base.id, classification="synthetic"),
    )
    for field in BAR_FIELDS:
        assert np.array_equal(
            np.isnan(base.raw_array("bars/" + field)),
            np.isnan(stressed.raw_array("bars/" + field)),
        )
    assert np.array_equal(base.raw_array("traded"), stressed.raw_array("traded"))
    provenance = stressed.manifest["sources"]["v14_stress"]
    assert provenance["identity"] == receipt["identity"]
    assert provenance["observation_rule"].endswith("preserve missingness")
    hi = base.hours.searchsorted(pd.Timestamp(spec["parameters"]["end"]))
    lo = base.hours.get_loc(listing)
    values = stressed.raw_array("bars/close")[lo:hi, base.symbols.index("ETHUSDT")]
    assert len(values) > 2 and np.ptp(np.diff(np.log(values))) < 1e-12
