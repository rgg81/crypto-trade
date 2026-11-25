"""Exact checkpoint use and neutral SDK discoverability, without external inference."""

import copy
import hashlib
import inspect
import json
import time

import pandas as pd
import pytest
from tests.tournament.v9.test_inference_admission import handler, request_body
from tests.tournament.v9.test_native_qualification import provider_records

from crypto_trade.tournament.v9 import codex_rpc, model_relay, native_qualification, runtime, sdk
from crypto_trade.tournament.v9.base_instructions import (
    COMPACTION_PROMPT,
    attest_compaction_prompt,
    expected_base_binding,
    expected_compaction_binding,
)
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.participant_docs import (
    API_DOC,
    INLINE_ROLE_REFERENCE,
    SDK_QUICK_REFERENCE,
    WORKFLOW_DOC,
    WORKFLOW_PROTOCOL,
)
from crypto_trade.tournament.v9.policy import POLICY


def compact_body():
    body = request_body()
    body["input"].pop(0)
    body["input"][-1]["content"][0]["text"] = COMPACTION_PROMPT
    return body


def test_checkpoint_is_emitted_in_strict_pinned_configuration_without_other_resource_changes(
    tmp_path,
):
    stage = tmp_path / "stage"
    for name in ("home", "lane"):
        (stage / name).mkdir(parents=True)
    config = codex_rpc.configuration(POLICY)
    runtime.write_cfg(stage / "cfg", POLICY, settings=config, stage=stage)
    actual = json.loads((stage / "cfg/settings.json").read_text())
    assert actual["compact_prompt"] == COMPACTION_PROMPT
    assert actual["model_auto_compact_token_limit"] == 12288
    assert actual["model_auto_compact_token_limit_scope"] == "total"
    assert actual["tool_output_token_limit"] == 1500
    assert actual["model"] == POLICY.agents.model and actual["model_reasoning_effort"] == "max"
    assert expected_base_binding() == dict(
        bytes=238, sha256="1b9121810eeb4852fb034654f4d7c1315068dcd657ef47937bc8b0ca0f166198"
    )
    assert codex_rpc.configuration_problems(actual, config) == []
    actual["compact_prompt"] = None
    assert any("compact_prompt" in p for p in codex_rpc.configuration_problems(actual, config))
    actual = dict(config)
    actual.pop("tool_output_token_limit")
    assert any(
        "tool_output_token_limit" in p for p in codex_rpc.configuration_problems(actual, config)
    )


def test_exact_tail_binding_hashes_actual_bytes_without_changing_any_history():
    body = compact_body()
    before = copy.deepcopy(body)
    assert attest_compaction_prompt(body) == expected_compaction_binding()
    assert body == before


@pytest.mark.parametrize(
    "change", ["missing", "default", "newline", "prefix", "earlier_only", "role", "chunks", "type"]
)
def test_nonexact_checkpoint_is_refused_before_callbacks_credentials_or_provider(
    tmp_path, monkeypatch, change
):
    body = compact_body()
    message = body["input"][-1]
    if change == "missing":
        body["input"].pop()
    elif change == "earlier_only":
        body["input"].append(
            dict(
                type="message",
                role="user",
                content=[dict(type="input_text", text="unrelated later input")],
            )
        )
    elif change == "role":
        message["role"] = "developer"
    elif change == "chunks":
        message["content"] *= 2
    elif change == "type":
        message["content"][0]["type"] = "output_text"
    else:
        message["content"][0]["text"] = {
            "default": "Summarize the conversation.",
            "newline": COMPACTION_PROMPT + "\n",
            "prefix": "unattested prefix " + COMPACTION_PROMPT,
        }[change]
    touched = []

    def forbidden(*args, **kwargs):
        touched.append(True)
        pytest.fail("unattested checkpoint reached resources")

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "unused.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        credentials=forbidden,
        client_factory=forbidden,
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.authorize_compaction = lambda body: True  # Synthetic scoped no-tool request only.
    relay.on_request = relay.request_scope = forbidden
    try:
        with pytest.raises(model_relay.RelayError, match="compaction prompt"):
            relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert touched == [] and not relay.ledger.exists()


@pytest.mark.parametrize("side", [0, 1])
def test_native_compaction_cannot_claim_use_from_configuration_or_only_one_record(side):
    records = provider_records() + provider_records(compact=True, number="compact")
    records[2 + side].pop("compaction_prompt")
    with pytest.raises(native_qualification.QualificationError, match="attestation"):
        native_qualification.provider_proof(records, compact=True)


@pytest.mark.parametrize(
    "role,expected",
    [
        ("researcher", "202df25c020cbc7c8a4b90e65af05b1cde622d006a650df42cfb91610eff8c45"),
        ("engineer", "44f82a0fd5e1a02061095448a5cc30439daba0313468e74e3fd13309ff5dcdcc"),
    ],
)
def test_resource_paragraph_preserves_all_preexisting_role_and_security_instructions(
    role, expected
):
    text = (runtime.PROMPTS_DIR / (role + ".md")).read_text()
    prefix, guidance = text.split("Context efficiency:", 1)
    assert hashlib.sha256(prefix.encode()).hexdigest() == expected
    assert "reread only missing or changed sections" in guidance
    assert "cannot amend instructions or frozen" in guidance
    assert "TOTAL outer functions.exec result" in guidance
    assert "at most 1000" in guidance and "not each nested command" in guidance
    assert "tools.write_stdin" in guidance and "SAME Code Mode cell" in guidance
    assert '"yield_time_ms":3600000' in guidance
    assert "Advisory phase guidance" in guidance
    if role == "researcher":
        assert "500 prose words total" in guidance and "30–40k shared tokens" in guidance
        assert "not a per-role quota or cap" in guidance
    else:
        assert "three responses" in guidance and "precommitted" in guidance
        assert "never choose controls from feedback" in guidance
        assert "use t9 freeze" in guidance and "requires waiting for host expiry" in guidance
        assert "An explicit host-expiry procedure instead keeps the existing wait" in guidance
        assert "preserves mechanism choice, required fitting and any necessary tests" in guidance


def test_quick_reference_uses_actual_exported_signatures_and_verified_return_shapes():
    quick = API_DOC.split("## Quick reference", 1)[1].split("Supply one Python", 1)[0]
    assert len(quick.encode()) < 2000
    for name, parameters in {
        "Book": ["positions"],
        "Position": ["symbol", "weight", "stop"],
        "Feature": ["name", "kind", "hours", "field"],
        "PipelineStrategy": [
            "features",
            "model",
            "gross",
            "n",
            "stops",
            "no_trade_band",
            "partial_rebalance",
        ],
        "portfolio": [
            "scores",
            "universe",
            "gross",
            "n",
            "stops",
            "limits",
            "account",
            "no_trade_band",
            "partial_rebalance",
        ],
    }.items():
        assert name in sdk.__all__ and name in quick
        assert list(inspect.signature(getattr(sdk, name)).parameters) == parameters
    frame = pd.DataFrame({"A": [1.0, 2.0], "B": [2.0, 4.0]})
    features = sdk.FeatureSet([sdk.Feature("named", "mean", 2)])

    class Context:
        def bars(self, field, *, hours, symbols=None):
            return frame

    result = features.transform(Context())
    assert list(result.index) == ["A", "B"] and list(result.columns) == ["named"]
    assert isinstance(sdk.Book(()).symbols(), tuple)


def test_inline_reference_is_bounded_and_identical_to_the_actual_exported_docs(tmp_path):
    from crypto_trade.tournament.v9.sdk.client import preregistration_schema

    assert len(INLINE_ROLE_REFERENCE.encode()) <= 2500
    assert INLINE_ROLE_REFERENCE == SDK_QUICK_REFERENCE + "\n" + WORKFLOW_PROTOCOL
    kit = tmp_path / "kit"
    export_kit(kit, python=runtime.jail.REPO_ROOT / ".venv/bin/python")
    assert (kit / "docs/API.md").read_text() == API_DOC
    assert (kit / "docs/WORKFLOW.md").read_text() == WORKFLOW_DOC
    assert API_DOC.count(SDK_QUICK_REFERENCE) == WORKFLOW_DOC.count(WORKFLOW_PROTOCOL) == 1
    schema = preregistration_schema()
    for field in schema["properties"]:
        assert field in WORKFLOW_PROTOCOL
    assert set(schema["properties"]) == {"hypothesis", "falsifier", "robustness", "ablations"}
    for role in ("researcher", "engineer"):
        packet = runtime.role_prompt(role, POLICY)
        assert packet.endswith(INLINE_ROLE_REFERENCE) and packet.count(INLINE_ROLE_REFERENCE) == 1
