"""Adversarial characterisation of the reviewer's JSON boundary.

The reviewer is a language model writing free prose into a JSON document. Every input here is a
plausible formatting failure, and the distinction that matters operationally is not "valid/invalid"
but **retryable/fatal**: a retryable failure costs one bounded attempt, while a fatal one ends the
round with no feedback at all.

These tests record what the parser does today so a change to it cannot silently move a case from
one column to the other.
"""

from __future__ import annotations

import json

import pytest

from crypto_trade.tournament.v14.review import _review_json

FENCED = '```json\n{"schema": "x", "verdict": "passed"}\n```'
LEADING_PROSE = 'Here is my review as requested:\n{"schema": "x", "verdict": "passed"}'
TRAILING_PROSE = '{"schema": "x", "verdict": "passed"}\nLet me know if you need anything else.'


@pytest.mark.parametrize(
    "text",
    [
        FENCED,
        LEADING_PROSE,
        TRAILING_PROSE,
        '{"schema": "x", "verdict": "passed"',  # truncated
        "",  # empty completion
        "\ufeff" + '{"schema": "x"}',  # byte-order mark
    ],
    ids=["fenced", "leading-prose", "trailing-prose", "truncated", "empty", "bom"],
)
def test_unparseable_documents_are_the_retryable_class(text):
    """These raise JSONDecodeError, which the caller converts into a bounded retry."""
    with pytest.raises(json.JSONDecodeError):
        _review_json(text)


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"outer": {"a": 1, "a": 2}}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
    ],
    ids=["duplicate-key", "nested-duplicate-key", "nan", "infinity", "negative-infinity"],
)
def test_formatting_violations_raise_valueerror_not_jsondecodeerror(text):
    """KNOWN GAP.

    These are formatting failures of the reviewer, exactly like a truncated document, but they
    raise bare ``ValueError``. The caller catches only ``json.JSONDecodeError``, so a reviewer
    that repeats a key or writes ``NaN`` ends the round instead of consuming one of the three
    bounded retries. That is a robustness hole, not a safety property: the document is never
    accepted either way.

    This test pins the current behaviour. When the parse stage starts raising a dedicated
    formatting error that the caller retries, this test should be updated to assert that the
    caller retries instead.
    """
    with pytest.raises(ValueError) as caught:
        _review_json(text)
    assert not isinstance(caught.value, json.JSONDecodeError)


def test_a_top_level_array_parses_and_must_be_rejected_by_the_schema_layer():
    """The parser is not the schema layer: a list is syntactically valid JSON."""
    assert _review_json('[{"schema": "x"}]') == [{"schema": "x"}]


def test_valid_documents_are_returned_unchanged_including_unicode_and_prose():
    text = json.dumps(
        {"schema": "x", "finding": "volatility estimate — “too flat” — 78 %", "score": 0.5}
    )
    assert _review_json(text)["finding"].startswith("volatility estimate")


def test_numeric_precision_is_preserved_for_small_effects():
    """Reviewer verdicts quote tiny pooled effects; rounding them would corrupt the record."""
    value = _review_json('{"effect": -0.0001942}')
    assert value["effect"] == -0.0001942
