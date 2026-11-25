"""Neutral runtime text and actual provider-field binding, without external inference."""

import copy
import hashlib
import time
from types import SimpleNamespace

import pytest
from tests.tournament.v9.test_codex_raw_events import Wire
from tests.tournament.v9.test_inference_admission import handler, request_body
from tests.tournament.v9.test_launch_rehearsal import _claims
from tests.tournament.v9.test_native_qualification import provider_records

from crypto_trade.tournament.v9 import model_relay, native_qualification
from crypto_trade.tournament.v9.base_instructions import (
    BASE_INSTRUCTIONS,
    attest_base_instructions,
    attest_provider_base_instructions,
    expected_base_binding,
)
from crypto_trade.tournament.v9.budgets import InferenceContext
from crypto_trade.tournament.v9.policy import POLICY


def test_neutral_text_has_a_conservative_byte_bound_without_a_tokenizer():
    encoded = BASE_INSTRUCTIONS.encode("utf-8")
    assert encoded.isascii() and len(encoded) <= 256
    assert expected_base_binding() == dict(
        bytes=len(encoded), sha256=hashlib.sha256(encoded).hexdigest()
    )


@pytest.mark.parametrize("role", ["researcher", "engineer", "organizer"])
@pytest.mark.parametrize("resume", [False, True])
def test_fresh_and_resumed_rpc_preserve_the_entire_role_packet(role, resume):
    wire = Wire(role=role, resume=resume)
    packet = ("FULL-ROLE-AND-SECURITY-PACKET:" + role + ":") * 200
    wire.rpc.instructions = packet
    wire.reply("initialize", dict(userAgent="top40-v9/0.163.0 (Linux)"))
    wire.reply("config/read", dict(config=wire.rpc.expected))
    wire.reply("skills/list", dict(data=[dict(skills=[], errors=[])]))
    wire.reply("plugin/installed", dict(marketplaces=[], marketplaceLoadErrors=[]))
    wire.reply("mcpServerStatus/list", dict(data=[], nextCursor=None))
    method = "thread/resume" if resume else "thread/start"
    requests = [message for message in wire.sent if message.get("method") == method]
    assert len(requests) == 1
    assert requests[0]["params"]["baseInstructions"] == BASE_INSTRUCTIONS
    assert requests[0]["params"]["developerInstructions"] == packet


@pytest.mark.parametrize("mode", ["ordinary", "organizer", "explicit", "automatic"])
@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "You are Codex, an agent based on GPT-6.",
        BASE_INSTRUCTIONS + "\n",
        BASE_INSTRUCTIONS.lower(),
        {"text": BASE_INSTRUCTIONS},
        [BASE_INSTRUCTIONS],
    ],
)
def test_missing_default_or_changed_provider_field_is_refused_before_any_admission(
    tmp_path, monkeypatch, mode, bad
):
    touched = []

    def forbidden(*args, **kwargs):
        touched.append(True)
        pytest.fail("base rejection must precede callbacks, admission, credentials and forwarding")

    relay = model_relay.ModelRelay(
        tmp_path / "unused.sock",
        tmp_path / "ledger.jsonl",
        model=POLICY.agents.model,
        effort="max",
        deadline=lambda: time.time() + 60,
        allow_tools=mode != "organizer",
        credentials=forbidden,
        client_factory=forbidden,
        research_ledger=SimpleNamespace(admit_inference=forbidden),
        research_team="team-01",
        research_context=InferenceContext("team-01", "researcher", 0),
    )
    monkeypatch.setattr(relay, "_peer", lambda connection: None)
    relay.on_request = relay.request_scope = relay.authorize_compaction = forbidden
    body = request_body()
    if mode != "ordinary":
        body["input"].pop(0)
    index = 1 if mode == "ordinary" else 0
    if bad is None:
        body["input"].pop(index)
    else:
        body["input"][index]["content"][0]["text"] = bad
    try:
        with pytest.raises(model_relay.RelayError, match="base instructions"):
            relay._request(handler(relay, body))
    finally:
        relay.stop()
    assert not touched and not relay.ledger.exists()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("mutation", ["missing", "digest", "bytes"])
def test_actual_request_completion_binding_is_required_in_native_proof(index, mutation):
    records = provider_records()
    if mutation == "missing":
        records[index].pop("base_instructions")
    else:
        value = dict(records[index]["base_instructions"])
        value["sha256" if mutation == "digest" else "bytes"] = "bad" if mutation == "digest" else 0
        records[index]["base_instructions"] = value
    with pytest.raises(native_qualification.QualificationError, match="attestation"):
        native_qualification.provider_proof(records, compact=False)


def test_genuine_hour_cannot_use_unattested_provider_text_even_with_settled_usage():
    from crypto_trade.tournament.v9.launch_rehearsal import assess_research

    evidence, frozen, audit = _claims()
    assert all(assess_research(evidence, frozen, audit).values())
    evidence["provider"][0].pop("base_instructions")
    checks = assess_research(evidence, frozen, audit)
    assert checks["settled_usage"] is True
    assert checks["base_instructions_attested"] is False


def test_attestation_hashes_the_supplied_utf8_value_and_refuses_normalization():
    assert attest_base_instructions(BASE_INSTRUCTIONS) == expected_base_binding()
    with pytest.raises(ValueError):
        attest_base_instructions(" " + BASE_INSTRUCTIONS)


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("ids", [False, True])
def test_exact_lite_prefix_is_attested_without_changing_any_input_or_role_content(tools, ids):
    body = request_body()
    if not tools:
        body["input"].pop(0)
    if not ids:
        for item in body["input"]:
            item.pop("id", None)
    original = copy.deepcopy(body)
    assert attest_provider_base_instructions(body) == expected_base_binding()
    assert body == original
    role = body["input"][2 if tools else 1]
    assert len(role["content"]) == 3


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_input",
        "empty_input",
        "mapping_input",
        "tool_role",
        "tool_inventory",
        "tool_id",
        "tool_extra",
        "two_tool_prefixes",
        "moved_base",
        "wrong_base_role",
        "wrong_base_type",
        "base_id",
        "base_extra",
        "content_string",
        "two_chunks",
        "wrong_chunk_type",
        "chunk_extra",
        "later_exact_match",
        "top_null",
        "top_neutral",
        "top_default",
        "classic_only",
    ],
)
def test_lite_decoder_rejects_unknown_positions_shapes_and_ambiguous_serializations(mutation):
    body = request_body()
    items, header, base = body["input"], body["input"][0], body["input"][1]
    if mutation == "missing_input":
        body.pop("input")
    elif mutation == "empty_input":
        body["input"] = []
    elif mutation == "mapping_input":
        body["input"] = {"1": base}
    elif mutation == "tool_role":
        header["role"] = "user"
    elif mutation == "tool_inventory":
        header["tools"] = {}
    elif mutation == "tool_id":
        header["id"] = False
    elif mutation == "tool_extra":
        header["unknown"] = True
    elif mutation == "two_tool_prefixes":
        items.insert(1, copy.deepcopy(header))
    elif mutation == "moved_base":
        items.insert(1, dict(type="message", role="user", content=[]))
    elif mutation == "wrong_base_role":
        base["role"] = "user"
    elif mutation == "wrong_base_type":
        base["type"] = "input_text"
    elif mutation == "base_id":
        base["id"] = ""
    elif mutation == "base_extra":
        base["unknown"] = True
    elif mutation == "content_string":
        base["content"] = BASE_INSTRUCTIONS
    elif mutation == "two_chunks":
        base["content"] *= 2
    elif mutation == "wrong_chunk_type":
        base["content"][0]["type"] = "output_text"
    elif mutation == "chunk_extra":
        base["content"][0]["annotations"] = []
    elif mutation == "later_exact_match":
        items.append(copy.deepcopy(base))
        base["content"][0]["text"] = "You are Codex, an agent based on GPT-6."
    else:
        body["instructions"] = {
            "top_null": None,
            "top_neutral": BASE_INSTRUCTIONS,
            "top_default": "You are Codex.",
            "classic_only": BASE_INSTRUCTIONS,
        }[mutation]
        if mutation == "classic_only":
            body.pop("input")
    before = copy.deepcopy(body)
    with pytest.raises(ValueError):
        attest_provider_base_instructions(body)
    assert body == before
