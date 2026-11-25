"""Neutral API discovery, never a participant economic example."""

import json
import subprocess
import sys

import pytest

from crypto_trade.tournament.v9 import runtime
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.platform import validate_preregistration
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk import client


def test_exact_schema_is_local_and_matches_host_field_and_rule_contract(monkeypatch, capsys):
    monkeypatch.setattr(client, "request", lambda *a, **kw: pytest.fail("schema reached host"))
    assert client.main(["preregister", "--schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"hypothesis", "falsifier", "robustness", "ablations"}
    assert set(schema["properties"]) == set(schema["required"])
    assert schema["properties"]["robustness"]["minItems"] == 4
    assert schema["properties"]["ablations"]["minItems"] == 2
    specification = dict(
        hypothesis="organizer parser fixture",
        falsifier="organizer parser fixture",
        robustness=[dict(parameter=f"control{n}", relative=0.2) for n in range(4)],
        ablations=[dict(parameter=f"control{n}", value=False) for n in range(2)],
    )
    assert validate_preregistration(specification) is specification
    with pytest.raises(ValueError, match="complete preregistration"):
        validate_preregistration({**specification, "fitting_schedule": "unsupported field"})


def test_actual_exported_cli_exposes_contract_and_consistent_signature_without_host(tmp_path):
    from pathlib import Path

    kit = tmp_path / "kit"
    export_kit(kit, python=Path(sys.executable))
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(kit / "t9"), "preregister", "--schema"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == client.preregistration_schema()
    help_text = subprocess.run(
        [sys.executable, "-I", "-B", str(kit / "t9"), "preregister", "--help"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "automatic approval" in help_text and "--schema" in help_text
    assert "build_strategy(configuration)" in (kit / "t9sdk/api.py").read_text()
    workflow = (kit / "docs/WORKFLOW.md").read_text()
    assert "no fifth" in workflow and "before implementation" in workflow
    assert "automatic" in workflow and "no interactive approval" in workflow
    researcher, engineer = (
        runtime.role_prompt(role, POLICY) for role in ("researcher", "engineer")
    )
    assert "BEFORE implementation" in researcher and "preregister --schema" in researcher
    assert "then own implementation" in engineer
