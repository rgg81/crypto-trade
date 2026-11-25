"""Synthetic organizer fixtures; none is an authorized participant strategy or measurement."""

from __future__ import annotations

import json

import pytest

from crypto_trade.tournament.v14.review import _review_json


def test_review_json_tolerates_raw_control_characters_inside_strings():
    # A reviewer that emits a literal newline inside a JSON string still yields a usable
    # verdict: the document remains schema-validated immediately afterwards.
    text = '{"schema":"x","finding":"line one\nline two"}'
    with pytest.raises(json.JSONDecodeError):
        json.loads(text)
    assert _review_json(text) == {"schema": "x", "finding": "line one\nline two"}


def test_review_json_still_refuses_duplicate_keys_and_nonfinite_values():
    with pytest.raises(ValueError, match="duplicate"):
        _review_json('{"a":1,"a":2}')
    with pytest.raises(ValueError, match="nonfinite"):
        _review_json('{"a":NaN}')


def test_review_json_does_not_invent_verdicts_from_truncated_prose():
    # The live failure was a string truncated without its closing quote. No tolerant parse
    # can recover a semantic verdict from that; the bounded retry path must handle it.
    truncated = '{"schema":"x","findings":["a truncated sentence.\n    "next item",]}'
    with pytest.raises(json.JSONDecodeError):
        _review_json(truncated)
