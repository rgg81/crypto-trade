import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk import client
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v9.validation import check


@pytest.mark.parametrize(
    "response,code",
    [
        ({"source_valid": True, "interface_check": "passed"}, 0),
        ({"source_valid": True, "interface_check": "error"}, 1),
        ({"source_valid": False, "findings": ["forbidden_import"]}, 1),
    ],
)
def test_validate_exit_status_matches_structural_result(
    tmp_path, monkeypatch, capsys, response, code
):
    source = tmp_path / "strategy.py"
    source.write_text("# organizer-only interface fixture\n")
    monkeypatch.setattr(client, "request", lambda *a, **kw: response)
    assert client.main(["validate", str(source)]) == code
    assert json.loads(capsys.readouterr().out) == response


@pytest.mark.parametrize("source_valid", [True, False])
def test_evaluate_never_spends_ticket_after_failed_structural_check(
    tmp_path, monkeypatch, capsys, source_valid
):
    source, config, output = [
        tmp_path / name for name in ("strategy.py", "config.json", "report.json")
    ]
    source.write_text("# organizer-only interface fixture\n")
    config.write_text("{}")
    output.write_text("retained previous report")
    calls = []

    def request(operation, **payload):
        calls.append((operation, payload))
        assert operation == "validate"
        return {
            "source_valid": source_valid,
            "interface_check": "error",
            "detail": "synthetic error",
        }

    monkeypatch.setattr(client, "request", request)
    assert (
        client.main(["evaluate", str(source), "--configuration", str(config), "--out", str(output)])
        == 1
    )
    assert calls == [("validate", {"source": source.read_text(), "configuration": {}})]
    assert output.read_text() == "retained previous report"
    assert json.loads(capsys.readouterr().out)["detail"] == "synthetic error"


def test_evaluate_preflights_exact_source_and_configuration(tmp_path, monkeypatch, capsys):
    source, config, output = [
        tmp_path / name for name in ("strategy.py", "config.json", "report.json")
    ]
    source.write_text("# organizer-only interface fixture\n")
    config.write_text('{"control": 3}')
    calls = []

    def request(operation, **payload):
        calls.append((operation, payload))
        if operation == "validate":
            return {"source_valid": True, "interface_check": "passed"}
        return {"identity": "synthetic", "status": "ineligible"}

    monkeypatch.setattr(client, "request", request)
    assert (
        client.main(
            [
                "evaluate",
                str(source),
                "--configuration",
                str(config),
                "--kind",
                "baseline",
                "--out",
                str(output),
            ]
        )
        == 0
    )
    common = {"source": source.read_text(), "configuration": {"control": 3}}
    assert calls == [("validate", common), ("evaluate", {**common, "kind": "baseline"})]
    assert json.loads(output.read_text()) == json.loads(capsys.readouterr().out)


def test_synthetic_validation_reports_actual_api_type_error_without_market_feedback(tmp_path):
    store = CausalStore.open(make_fixture_store(tmp_path / "data", weeks=158, n_symbols=3))
    kit = tmp_path / "kit"
    export_kit(kit, python=Path(sys.executable))
    submission = tmp_path / "submission"
    submission.mkdir()
    source = submission / "strategy.py"
    source.write_text(
        "from t9sdk import Book\n"
        "class Strategy:\n"
        "    def decide(self, ctx):\n"
        "        ctx.funding(days=28.0)\n"
        "        return Book(())\n"
        "def build_strategy(configuration):\n"
        "    return Strategy()\n"
    )
    result = check(
        source, {}, store=store, worker=WorkerSpec(Path(sys.executable), kit, "plain", cpus=(18,))
    )
    assert result["interface_check"] == "error"
    assert "days must be an integer, got 28.0" in result["detail"]
    assert len(result["detail"]) <= 512 and "Traceback" not in result["detail"]
    assert not result["performance_ticket_spent"] and not result["market_performance_exposed"]


def test_mandatory_preflight_accepts_the_declared_worker_resource_envelope(tmp_path, monkeypatch):
    import crypto_trade.tournament.v9.validation as validation

    def run_strategy(*args, runtime, **kwargs):
        # A mandatory preflight cannot reject work allowed by the published runtime contract.
        assert runtime.cpu_seconds_per_decision == POLICY.runtime.cpu_seconds_per_decision
        assert runtime.wall_seconds_per_decision == POLICY.runtime.wall_seconds_per_decision
        return SimpleNamespace(weeks=[SimpleNamespace(status="valid", detail="")])

    monkeypatch.setattr(validation, "run_strategy", run_strategy)
    result = check(
        tmp_path / "strategy.py",
        {},
        store=SimpleNamespace(start=pd.Timestamp("2010-01-04", tz="UTC")),
        worker=WorkerSpec(Path(sys.executable), tmp_path / "kit", "plain", cpus=(18,)),
    )
    assert result["interface_check"] == "passed"
    assert not result["performance_ticket_spent"] and not result["market_performance_exposed"]
