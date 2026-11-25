import dataclasses
import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v12 import readiness
from crypto_trade.tournament.v12.data import funding_mark_coverage
from crypto_trade.tournament.v12.policy import ROOT
from crypto_trade.tournament.v12.providers import Roster, TeamModel
from crypto_trade.tournament.v12.service import file_entry


def test_synthetic_runs_cannot_register_production_readiness(tmp_path):
    with pytest.raises(ValueError, match="production qualification"):
        readiness.register(SimpleNamespace(synthetic=True), tmp_path, "isolation", {}, [])


def test_a_qualification_payload_cannot_replace_its_binding(tmp_path):
    release = SimpleNamespace(
        synthetic=False,
        identity="r",
        implementation="s",
        policy="p",
        plan=SimpleNamespace(identity="d"),
    )
    with pytest.raises(ValueError, match="execution binding"):
        readiness.register(release, tmp_path, "isolation", {"passed": True}, [])


def store():
    stamp = pd.Timestamp("2025-05-16T08:00:00Z")
    tables = dict(
        funding=pd.DataFrame(
            dict(
                symbol=["NEW", "BTC"],
                funding_time=[stamp, stamp],
                mark_price=[np.nan, 100.0],
                rate=[0.0001, 0.0001],
                interval_hours=[8.0, 8.0],
            )
        ),
        contracts=pd.DataFrame(
            dict(
                symbol=["NEW", "BTC"],
                onboard_time=[stamp + pd.Timedelta(minutes=30), stamp - pd.Timedelta(days=365)],
            )
        ),
        membership=pd.DataFrame(dict(symbol=["BTC"], week=[stamp - pd.Timedelta(days=4)])),
    )
    return SimpleNamespace(raw_table=lambda name: tables[name]), tables


def test_prelisting_missing_mark_is_preserved_without_fabricating_a_price():
    subject, _ = store()
    result = funding_mark_coverage(subject)
    assert result["invalid_executable_events"] == 0
    assert result["finite_positive_marks"] == 1
    assert result["non_executable_observations"][0]["actual_mark"] is None
    assert result["hourly_marks_consumed"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("mark_price", np.nan),
        ("mark_price", -1.0),
        ("mark_price", np.inf),
        ("rate", np.nan),
        ("interval_hours", 0.0),
    ],
)
def test_bad_reachable_funding_data_cannot_pass_the_audit(field, value):
    subject, tables = store()
    tables["funding"].loc[1, field] = value
    assert funding_mark_coverage(subject)["invalid_executable_events"] == 1


def test_a_prior_allowed_position_prevents_prelisting_exemption():
    subject, tables = store()
    tables["membership"].loc[1] = ["NEW", pd.Timestamp("2025-05-12T00:00:00Z")]
    assert funding_mark_coverage(subject)["invalid_executable_events"] == 1


def test_only_the_selected_provider_must_be_qualified(tmp_path, monkeypatch):
    sol = TeamModel("openai", "gpt-6.1-sol", "max", "codex")
    flash = TeamModel("deepseek", "deepseek-flash", "max", "deepseek", "DeepSeek-V4.1-Flash-1017")
    roster = Roster(Roster.empty().assignments | {"team-01": sol, "team-02": flash})

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return file_entry(path)

    pin = write(
        "pin.json",
        dict(
            schema="top40-v12-toolchain-v1",
            model="gpt-6.1-sol",
            reasoning_effort="max",
            cpu_ids=[18],
            numeric_threads=1,
            tool_inventory_sha256="inventory",
            lock_sha256=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
            files=[],
        ),
    )
    canary = write(
        "canary.json",
        dict(
            provider_pin=dataclasses.asdict(sol),
            passed=True,
            participant=False,
            implementation="current-source",
            classification="actual_executed",
            toolchain=pin,
            provider_records=write("provider.json", []),
            native_proofs=[
                dict(phase=p, artifact=write(p + ".json", {}))
                for p in ("fresh", "resume", "compact")
            ],
        ),
    )
    release = SimpleNamespace(
        synthetic=True, roster=roster, artifacts={"toolchain": pin}, implementation="current-source"
    )
    monkeypatch.setattr(readiness, "provider_proof", lambda *a, **k: None)
    monkeypatch.setattr(readiness, "native_proof", lambda **k: None)
    receipt = dict(provider_records=write("records.json", []), provider_canaries={"openai": canary})
    readiness.gate("runtime-pin", receipt, release, teams=("team-01",))
    with pytest.raises(ValueError, match="selected V12 provider"):
        readiness.gate("runtime-pin", receipt, release, teams=("team-02",))
