"""Task 22 (ruling R-THESIS): the thesis schema the kit validates, shared with Task 30's registry.

``thesis.py`` ships in the team kit (``t8 thesis check|register``) and is imported by the
organizer-only ``registry.py``, which never re-implements it. The committed JSON Schema
(``tournament/top40-v8/schemas/thesis.schema.json``) is generated from the module, so the two can
never disagree, and its numbers and vocabularies come from ``POLICY``.
"""

from __future__ import annotations

import copy
import json
import unicodedata
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import thesis
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.regimes import LABELS
from crypto_trade.tournament.v8.thesis import (
    DATA_SOURCES,
    DIRECTIONS,
    THESIS_FIELDS,
    schema_dict,
    signal_tokens,
    validate_thesis,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = ROOT / "tournament" / "top40-v8" / "schemas" / "thesis.schema.json"
FAMILY_IDS = [family for family, _ in POLICY.taxonomy.families]

VALID = {
    "primary_family": "F01",
    "secondary_families": ["F08"],
    "direction": "long-short",
    "mechanism": "Retail flow chases recent winners for weeks; the cross-section of 28-day "
    "returns persists, and the losers keep losing while funding stays rich.",
    "signals": [
        {"inputs": ["close"], "horizon": "28d", "transform": "xs_rank of summed log returns"},
        {"inputs": ["funding"], "horizon": "7d", "transform": "xs_rank"},
    ],
    "data_used": ["bars", "funding"],
    "selection_rule": "long the top 10 and short the bottom 10 of the composite rank",
    "stop_logic": "stops at twice the weekly volatility, clipped to the policy range",
    "regime_expectations": {
        "bull": "works: winners keep winning",
        "bear": "works on the short side",
        "chop": "flat to slightly negative",
        "stress": "loses on reversals",
    },
    "falsifier": "a 1x Sharpe at or below zero in four of the six IS folds",
}


def valid() -> dict:
    return copy.deepcopy(VALID)


def test_fields_are_the_spec_fields_in_order() -> None:
    assert THESIS_FIELDS == (
        "primary_family",
        "secondary_families",
        "direction",
        "mechanism",
        "signals",
        "data_used",
        "selection_rule",
        "stop_logic",
        "regime_expectations",
        "falsifier",
    )


def test_a_valid_thesis_has_no_errors() -> None:
    assert validate_thesis(valid()) == []
    assert validate_thesis(valid(), POLICY) == []  # the registry passes the policy (Task 30)


def test_a_thesis_is_a_json_object() -> None:
    for value in (None, [], "thesis", 3):
        errors = validate_thesis(value)
        assert errors and "object" in errors[0]


@pytest.mark.parametrize("field", THESIS_FIELDS)
def test_a_missing_field_is_named(field: str) -> None:
    doc = valid()
    del doc[field]
    errors = validate_thesis(doc)
    assert any(field in error and "missing" in error for error in errors), errors


def test_an_unknown_field_is_refused() -> None:
    doc = valid()
    doc["family"] = "F01"
    errors = validate_thesis(doc)
    assert any("family" in error and "unknown" in error for error in errors), errors


def test_the_primary_family_is_a_taxonomy_id() -> None:
    doc = valid()
    doc["primary_family"] = "cross-sectional momentum"  # the label, not the id
    errors = validate_thesis(doc)
    assert any("primary_family" in error for error in errors)
    assert any("F01" in error and "F14" in error for error in errors)  # the ids are listed
    for family in FAMILY_IDS:
        doc["primary_family"] = family
        doc["secondary_families"] = []
        assert validate_thesis(doc) == []


def test_secondary_families_are_distinct_taxonomy_ids_other_than_the_primary() -> None:
    for secondary in (["F01"], ["F08", "F08"], ["F99"], "F08", [8]):
        doc = valid()
        doc["secondary_families"] = secondary
        assert any("secondary_families" in e for e in validate_thesis(doc)), secondary
    doc = valid()
    doc["secondary_families"] = []
    assert validate_thesis(doc) == []


def test_direction_is_one_of_the_directions() -> None:
    doc = valid()
    for direction in DIRECTIONS:
        doc["direction"] = direction
        assert validate_thesis(doc) == []
    doc["direction"] = "sideways"
    assert any("direction" in e for e in validate_thesis(doc))


def test_the_mechanism_is_capped_by_the_policy() -> None:
    cap = POLICY.taxonomy.mechanism_max_chars
    doc = valid()
    doc["mechanism"] = "x" * cap
    assert validate_thesis(doc) == []
    doc["mechanism"] = "x" * (cap + 1)
    errors = validate_thesis(doc)
    assert any("mechanism" in e and str(cap) in e for e in errors), errors
    doc["mechanism"] = "   "
    assert any("mechanism" in e for e in validate_thesis(doc))


@pytest.mark.parametrize(
    "signals",
    [
        [],
        "close",
        [{"inputs": ["close"], "horizon": "7d"}],
        [{"inputs": ["close"], "horizon": "7d", "transform": "rank", "weight": 1}],
        [{"inputs": [], "horizon": "7d", "transform": "rank"}],
        [{"inputs": "close", "horizon": "7d", "transform": "rank"}],
        [{"inputs": ["close", ""], "horizon": "7d", "transform": "rank"}],
        [{"inputs": ["close"], "horizon": "", "transform": "rank"}],
        [{"inputs": ["close"], "horizon": "7d", "transform": 3}],
        ["close"],
    ],
)
def test_signals_have_inputs_a_horizon_and_a_transform(signals: object) -> None:
    doc = valid()
    doc["signals"] = signals
    assert any("signals" in e for e in validate_thesis(doc)), signals


def test_data_used_is_a_nonempty_set_of_known_sources() -> None:
    for data in ([], ["bars", "bars"], ["klines"], "bars"):
        doc = valid()
        doc["data_used"] = data
        assert any("data_used" in e for e in validate_thesis(doc)), data
    doc = valid()
    doc["data_used"] = list(DATA_SOURCES)
    assert validate_thesis(doc) == []


def test_regime_expectations_name_every_btc_regime() -> None:
    assert set(VALID["regime_expectations"]) == set(LABELS)
    doc = valid()
    del doc["regime_expectations"]["stress"]
    assert any("regime_expectations" in e and "stress" in e for e in validate_thesis(doc))
    doc = valid()
    doc["regime_expectations"]["sideways"] = "?"
    assert any("regime_expectations" in e for e in validate_thesis(doc))
    doc = valid()
    doc["regime_expectations"] = "works everywhere"
    assert any("regime_expectations" in e for e in validate_thesis(doc))


@pytest.mark.parametrize("field", ["selection_rule", "stop_logic", "falsifier"])
def test_text_fields_are_nonempty_strings(field: str) -> None:
    for value in ("", "  ", None, 7, ["a"]):
        doc = valid()
        doc[field] = value
        assert any(field in e for e in validate_thesis(doc)), (field, value)


def test_every_error_is_reported_at_once() -> None:
    doc = valid()
    doc["direction"] = "up"
    doc["data_used"] = []
    doc["falsifier"] = ""
    errors = validate_thesis(doc)
    assert len(errors) == 3, errors


def test_signal_tokens_are_normalised_input_transform_horizon_triples() -> None:
    tokens = signal_tokens(valid())
    assert tokens == frozenset({"close|xs_rank_of_summed_log_returns|672h", "funding|xs_rank|168h"})
    doc = valid()
    doc["signals"] = [
        {"inputs": [" Close ", "QUOTE volume"], "horizon": "1 week", "transform": "XS-Rank"},
        {"inputs": ["close"], "horizon": "168h", "transform": "xs rank"},
    ]
    # the same horizon in other units, the same input and transform spelled differently
    assert signal_tokens(doc) == frozenset({"close|xs_rank|168h", "quote_volume|xs_rank|168h"})
    doc["signals"] = [{"inputs": ["close"], "horizon": "until the regime flips", "transform": "z"}]
    assert signal_tokens(doc) == frozenset({"close|z|until_the_regime_flips"})


def test_signal_tokens_refuse_an_invalid_thesis() -> None:
    doc = valid()
    doc["signals"] = []
    with pytest.raises(ValueError, match="signals"):
        signal_tokens(doc)


def test_the_committed_schema_is_the_generated_one() -> None:
    committed = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert committed == schema_dict()
    assert SCHEMA_FILE.read_text(encoding="utf-8") == thesis.schema_text()


def test_the_schema_follows_the_policy_and_the_module() -> None:
    schema = schema_dict()
    assert schema["required"] == list(THESIS_FIELDS)
    assert list(schema["properties"]) == list(THESIS_FIELDS)
    assert schema["additionalProperties"] is False
    properties = schema["properties"]
    assert properties["primary_family"]["enum"] == FAMILY_IDS
    assert properties["secondary_families"]["items"]["enum"] == FAMILY_IDS
    assert properties["mechanism"]["maxLength"] == POLICY.taxonomy.mechanism_max_chars
    assert properties["direction"]["enum"] == list(DIRECTIONS)
    assert properties["data_used"]["items"]["enum"] == list(DATA_SOURCES)
    assert properties["regime_expectations"]["required"] == list(LABELS)
    signal = properties["signals"]["items"]
    assert signal["required"] == ["inputs", "horizon", "transform"]


def test_a_policy_change_moves_the_schema() -> None:
    import dataclasses

    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, mechanism_max_chars=10)
    )
    assert schema_dict(policy)["properties"]["mechanism"]["maxLength"] == 10
    doc = valid()
    assert any("mechanism" in e for e in validate_thesis(doc, policy))


# --------------------------------------------------------------------------------------------------
# R-THESIS-CANONICAL (Task 30 fix round 3)


@pytest.mark.parametrize(
    ("where", "char"),
    [
        ("mechanism", "\u200b"),  # zero-width space (Cf)
        ("falsifier", "\u00ad"),  # soft hyphen (Cf)
        ("stop_logic", "\u202e"),  # right-to-left override (Cf, bidi)
        ("selection_rule", "\x07"),  # bell (Cc)
        ("input", "\ufeff"),  # byte-order mark (Cf)
        ("horizon", "\x1b"),  # escape (Cc)
        ("regime", "\u2060"),  # word joiner (Cf)
        ("mechanism", "\u0430"),  # Cyrillic a, a Latin homoglyph
        ("mechanism", "\u2265"),  # greater-than or equal
        ("transform", "\u03c3"),  # Greek sigma
        ("mechanism", "\u0301"),  # a combining acute accent (NFKC composes it with its letter)
        ("mechanism", "\u034f"),  # combining grapheme joiner (Mn, default-ignorable)
        ("falsifier", "\ufe0f"),  # variation selector (Mn)
        ("selection_rule", "\u3164"),  # Hangul filler (Lo)
        ("stop_logic", "\u2800"),  # braille blank, which renders as a space
        ("input", "\x7f"),  # delete
    ],
)
def test_text_must_be_printable_ascii_after_nfkc(where: str, char: str) -> None:
    """R-THESIS-ASCII: one rule refuses invisible and control characters, homoglyphs, combining
    marks and bidi controls, naming the code point."""

    doc = valid()
    if where == "input":
        doc["signals"][0]["inputs"][0] = "clo" + char + "se"
    elif where in ("horizon", "transform"):
        doc["signals"][0][where] = "28d" + char if where == "horizon" else "xs" + char
    elif where == "regime":
        doc["regime_expectations"]["bull"] += char
    else:
        doc[where] = "e" + char + doc[where]
    errors = validate_thesis(doc)
    normalised = unicodedata.normalize("NFKC", "e" + char)  # the rule reads the NFKC text
    shown = next(c for c in normalised if not " " <= c <= "~")
    code = f"U+{ord(shown):04X}"
    assert any(code in error and "printable ASCII" in error for error in errors), errors


def test_ascii_spellings_and_nfkc_mapped_characters_pass() -> None:
    doc = valid()
    doc["mechanism"] = "Funding >= 0.01% while sigma(returns) <= 2; \uff26ullwidth and \u00a0NBSP"
    doc["signals"][0]["transform"] = "x\u00b2 rank"  # superscript two: NFKC writes x2
    assert validate_thesis(doc) == []
    canonical, errors = thesis.check(doc)
    assert errors == [] and canonical is not None
    assert (
        canonical["mechanism"] == "Funding >= 0.01% while sigma(returns) <= 2; Fullwidth and NBSP"
    )
    assert all(" " <= c <= "~" for c in json.dumps(canonical, ensure_ascii=False))


def test_ordinary_whitespace_is_allowed() -> None:
    doc = valid()
    doc["mechanism"] = "Line one.\nLine two,\twith a tab.\r\n"
    assert validate_thesis(doc) == []


def test_the_canonical_form_ignores_what_a_reader_cannot_see() -> None:
    doc = valid()
    canonical = thesis.canonical_thesis(doc)
    assert thesis.canonical_thesis(canonical) == canonical  # idempotent
    assert validate_thesis(canonical) == []
    variants = [
        {**doc, "mechanism": "\uff32" + doc["mechanism"][1:]},  # fullwidth R, NFKC-equal
        {**doc, "mechanism": doc["mechanism"].replace(" ", "  \n ", 2) + "   "},
        {**doc, "data_used": list(reversed(doc["data_used"]))},
        {**doc, "signals": list(reversed(doc["signals"]))},
        {**doc, "signals": [*doc["signals"], copy.deepcopy(doc["signals"][0])]},  # repeated
        {
            **doc,
            "regime_expectations": {
                **doc["regime_expectations"],
                "bull": doc["regime_expectations"]["bull"] + " ",
            },
        },
    ]
    for variant in variants:
        assert thesis.canonical_thesis(variant) == canonical, variant
        assert thesis.check(variant) == (canonical, [])
    repeated = copy.deepcopy(doc)
    repeated["signals"][0]["inputs"] = ["quote_volume", "close", "close"]
    assert thesis.canonical_thesis(repeated)["signals"] == sorted(
        [{**doc["signals"][0], "inputs": ["close", "quote_volume"]}, doc["signals"][1]],
        key=lambda signal: json.dumps(signal, sort_keys=True),
    )
    hidden = {**doc, "mechanism": doc["mechanism"][:6] + "\u200b" + doc["mechanism"][6:]}
    assert thesis.check(hidden)[0] is None  # refused, never hidden
    changed = {**doc, "mechanism": doc["mechanism"].replace("weeks", "days")}
    assert thesis.canonical_thesis(changed) != canonical
    assert thesis.canonical_thesis({"signals": "x", "data_used": 3}) == {
        "signals": "x",
        "data_used": 3,
    }  # an unknown shape is left for validate_thesis to report
    with pytest.raises(ValueError, match="object"):
        thesis.canonical_thesis(["not", "a", "thesis"])  # type: ignore[arg-type]
    assert thesis.check(["not", "a", "thesis"])[0] is None


def test_one_path_counts_lengths_on_the_canonical_text() -> None:
    """R-ONE-THESIS-PATH (P1): an ellipsis is three characters once normalised."""

    cap = POLICY.taxonomy.mechanism_max_chars
    doc = valid()
    doc["mechanism"] = "x" * (cap - 2) + "\u2026"  # cap - 1 characters as written
    errors = validate_thesis(doc)
    assert any(f"is {cap + 1} characters once normalised" in error for error in errors), errors
    doc["mechanism"] = "x" * (cap - 3) + "\u2026"
    assert validate_thesis(doc) == []
    assert thesis.check(doc)[0]["mechanism"].endswith("...")


def test_signal_tokens_come_from_the_canonical_form() -> None:
    """R-ONE-THESIS-PATH: a raw thesis's tokens are its canonical form's (x squared is x2, a
    fullwidth input is plain ASCII), whoever asks."""

    doc = valid()
    doc["signals"] = [{"inputs": ["ｃｌｏｓｅ", "close"], "horizon": "1 week", "transform": "x²"}]
    assert signal_tokens(doc) == frozenset({"close|x2|168h"})
    assert signal_tokens(doc) == signal_tokens(thesis.canonical_thesis(doc))


def test_the_schema_says_every_limit_applies_to_the_canonical_form() -> None:
    """Q3 (fix round 5): the published maxLength counts raw characters; the schema says so, and
    names t8 thesis check as authoritative, wherever a length is limited."""

    text = SCHEMA_FILE.read_text(encoding="utf-8")
    assert thesis.LIMITS_NOTE in json.loads(text)["description"]
    schema = schema_dict()
    assert thesis.LIMITS_NOTE in schema["description"]
    limited = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "maxLength" in node:
                limited.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)
    assert len(limited) >= 4  # text, mechanism, input, horizon, transform, regimes
    for node in limited:
        assert f"At most {node['maxLength']} characters once canonical" in node["description"]
        assert "t8 thesis check" in node["description"] and "authoritative" in node["description"]
    assert "maxLength here counts raw characters" in thesis.LIMITS_NOTE
