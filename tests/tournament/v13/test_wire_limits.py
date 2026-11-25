"""The exact frozen public policy crosses the strict exported SDK protocol without data access."""

import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from crypto_trade.tournament.v9 import broker, native_qualification
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.native_qualification import _worker_hello
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk.api import BookLimits
from crypto_trade.tournament.v9.sdk.rpc import (
    ProtocolError,
    decode_limits,
    dump_json,
    encode_limits,
    load_json,
)
from crypto_trade.tournament.v13.export import export_kit
from crypto_trade.tournament.v13.policy import engine_policy
from crypto_trade.tournament.v13.runtime import ROOT


def test_integer_valued_real_limits_have_canonical_float_wire_types_without_mutation():
    limits = BookLimits(min_abs_weight=0, gross=1, gross_tolerance=0)
    before = dataclasses.asdict(limits)
    encoded = encode_limits(limits)
    for field in dataclasses.fields(BookLimits):
        expected_type = int if isinstance(field.default, int) else float
        assert type(encoded[field.name]) is expected_type
        assert encoded[field.name] == before[field.name]
    assert decode_limits(load_json(dump_json(encoded))) == limits
    assert dataclasses.asdict(limits) == before and type(limits.gross) is int
    with pytest.raises(ProtocolError, match="gross must be a float"):
        decode_limits(encoded | dict(gross=1))
    with pytest.raises(ProtocolError, match="min_positions must be a int"):
        decode_limits(encoded | dict(min_positions=0.0))


@pytest.mark.parametrize(
    "field,value",
    [
        ("gross", True),
        ("gross", "1"),
        ("gross", None),
        ("gross", complex(1, 0)),
        ("gross", float("nan")),
        ("gross", float("inf")),
        ("gross", float("-inf")),
        ("gross", 2**53 + 1),
        ("min_positions", True),
        ("max_positions", 20.0),
        ("max_positions", "20"),
    ],
)
def test_limit_encoding_rejects_invalid_or_inexact_wire_values(field, value):
    with pytest.raises(ProtocolError):
        encode_limits(dataclasses.replace(BookLimits(), **{field: value}))


@pytest.mark.parametrize("caller", ["broker", "native_qualification"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("gross", True),
        ("gross", "1"),
        ("gross", float("nan")),
        ("gross", float("inf")),
        ("max_positions", 20.0),
    ],
)
def test_invalid_hello_limits_are_rejected_before_a_worker_can_spawn(
    tmp_path, monkeypatch, caller, field, value
):
    limits = dataclasses.replace(BookLimits(), **{field: value})
    spawn = Mock(side_effect=AssertionError("invalid limits must not start a waiting child"))
    if caller == "broker":
        monkeypatch.setattr(broker, "_Session", spawn)
        with pytest.raises(ProtocolError):
            broker._start(None, None, limits, POLICY.runtime, None)
    else:
        monkeypatch.setattr(native_qualification.subprocess, "Popen", spawn)
        policy = SimpleNamespace(limits=limits, runtime=POLICY.runtime)
        with pytest.raises(ProtocolError):
            _worker_hello(None, None, tmp_path, runtime_policy=policy)
    spawn.assert_not_called()


def test_broker_serializes_the_complete_hello_before_spawning(monkeypatch):
    spawn = Mock(side_effect=AssertionError("invalid configuration must not start a child"))
    monkeypatch.setattr(broker, "_Session", spawn)
    with pytest.raises(ValueError):
        broker._start(
            None, None, BookLimits(), POLICY.runtime, None, configuration={"invalid": float("nan")}
        )
    spawn.assert_not_called()


def test_exact_frozen_public_policy_reaches_exported_worker_hello_before_strategy_load(tmp_path):
    path = ROOT / "tournament/top40-v13/design.json"
    original = path.read_bytes()
    design = json.loads(original)
    policy = engine_policy(design)
    limits = BookLimits(**dataclasses.asdict(policy.limits))
    assert type(limits.min_abs_weight) is int and limits.min_abs_weight == 0
    assert type(limits.gross) is int and limits.gross == 1
    assert decode_limits(load_json(dump_json(encode_limits(limits)))) == limits

    kit = tmp_path / "public-kit"
    export_kit(kit, design=design, synthetic=True)
    source = tmp_path / "strategy.py"
    source.write_text("raise AssertionError('the hello check must not load a strategy')\n")
    out = tmp_path / "worker-proof"
    out.mkdir()
    worker = WorkerSpec(ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), sdk_package="t13sdk")
    proof = _worker_hello(worker, source, out, runtime_policy=policy)
    assert proof["exit_code"] == 0 and proof["up"]["op"] == "up"
    assert proof["up"]["landlock"] >= 1 and proof["strategy_loaded"] is False
    assert path.read_bytes() == original
