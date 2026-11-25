"""The thesis a team registers before it researches (spec §8.1; ruling R-THESIS).

One module validates a thesis for both sides: the team kit (``t8 thesis check|register``) and
the organizer's registry (Task 30), which imports it and never re-implements it. The committed
JSON Schema, ``tournament/top40-v8/schemas/thesis.schema.json``, is generated from this module
(``schema_text``), so the published schema and the validator cannot drift apart; its family ids
and the mechanism cap come from ``POLICY``.

A thesis is a JSON object holding exactly ``THESIS_FIELDS``:

- ``primary_family``: a family id of ``POLICY.taxonomy`` (``F01`` .. ``F14``);
- ``secondary_families``: distinct family ids, the primary not among them (may be empty);
- ``direction``: one of ``DIRECTIONS``;
- ``mechanism``: why it should work, at most ``POLICY.taxonomy.mechanism_max_chars`` characters;
- ``signals``: one or more ``{inputs, horizon, transform}`` -- what is read, over what horizon,
  and what is done to it;
- ``data_used``: the ``WeekContext`` sources it reads (``DATA_SOURCES``), at least one;
- ``selection_rule``, ``stop_logic``, ``falsifier``: plain statements;
- ``regime_expectations``: what it expects in each BTC regime of ``regimes.LABELS``.

**One path** (ruling R-ONE-THESIS-PATH). ``check`` canonicalises a thesis and then validates the
canonical form. The kit's ``t8 thesis check|register`` and the organizer's registry both call it, so
a thesis gets one verdict on both sides. ``validate_thesis`` is ``check``'s error list. It returns
every error at once (an empty list is a pass).

**Printable ASCII** (ruling R-THESIS-ASCII). After NFKC every string is printable ASCII (space to
``~``); anything else is refused, with its code point named. That one rule covers invisible and
control characters, homoglyphs, combining marks and bidi controls: write ``>=``, not U+2265, and
``sigma``, not U+03C3.
``signal_tokens`` turns the signals into the normalised ``input|transform|horizon`` tokens the
registry compares by Jaccard: case, spacing and punctuation are dropped, and a horizon written in
hours, days or weeks becomes hours (``7d``, ``1 week`` and ``168h`` are one token).

``canonical_thesis`` is the one form the organizer compares, keys its reviewers' verdicts by, and
shows its reviewers (ruling R-THESIS-CANONICAL).
- Every string is NFKC-normalised, and its whitespace runs are collapsed and trimmed.
- The set-like lists are sorted: ``secondary_families``, ``data_used``, each signal's ``inputs``,
  and the signals themselves, compared by their canonical JSON (a thesis gives its signals no
  order). A repeated input or signal is collapsed to one. A repeated data source or secondary
  family is not collapsed: validation refuses it.
- Edits a reader cannot see leave it unchanged: a fullwidth letter, a trailing or doubled space, a
  reordered list, a repeated input or signal.
- Every length limit applies to this canonical form, and ``check`` is authoritative. The published
  schema's ``maxLength`` counts raw characters and only approximates the limits.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping

from crypto_trade.tournament.v8.policy import POLICY, Policy
from crypto_trade.tournament.v8.regimes import LABELS

SCHEMA_ID = "top40-v8-thesis-v1"
THESIS_FIELDS = (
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
SIGNAL_FIELDS = ("inputs", "horizon", "transform")
DIRECTIONS = ("long", "short", "long-short", "market-neutral")
DATA_SOURCES = (
    "bars",
    "funding",
    "open_interest",
    "benchmark",
    "membership_history",
    "notices",
    "universe",
)
"""The ``WeekContext`` sources a strategy reads (spec §6)."""

# Format bounds, candidates for POLICY in a later batch (as the ledger's are): they keep a thesis
# small enough to read whole. The mechanism's own cap is a tournament rule and lives in POLICY.
MAX_TEXT_CHARS = 1000
MAX_SIGNALS = 12
MAX_INPUTS = 12
MAX_TOKEN_CHARS = 80

_HOURS_PER_UNIT = {
    "h": 1,
    "hr": 1,
    "hrs": 1,
    "hour": 1,
    "hours": 1,
    "d": 24,
    "day": 24,
    "days": 24,
    "w": 168,
    "wk": 168,
    "wks": 168,
    "week": 168,
    "weeks": 168,
}
_HORIZON = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)")
_WHITESPACE_CONTROLS = frozenset("\t\n")
_SEPARATORS = re.compile(r"[^a-z0-9]+")


def family_ids(policy: Policy = POLICY) -> tuple[str, ...]:
    return tuple(family for family, _ in policy.taxonomy.families)


def check(obj: object, policy: Policy = POLICY) -> tuple[dict | None, list[str]]:
    """The one path a thesis takes, in the kit and in the registry (R-ONE-THESIS-PATH). It
    canonicalises the thesis, then validates the canonical form. The result is the canonical thesis
    (None when it is not valid) and every error."""

    if not isinstance(obj, Mapping):
        return None, [f"a thesis is a JSON object holding {', '.join(THESIS_FIELDS)}"]
    canonical = canonical_thesis(obj)
    errors = _validate(canonical, policy)
    return (None if errors else canonical), errors


def validate_thesis(obj: object, policy: Policy = POLICY) -> list[str]:
    """Every way ``obj`` is not a thesis, on the one path (``check``): one message each, ``[]``
    when it is one."""

    return check(obj, policy)[1]


def _validate(obj: Mapping[str, object], policy: Policy) -> list[str]:
    errors: list[str] = []
    missing = [field for field in THESIS_FIELDS if field not in obj]
    errors += [f"{field}: missing" for field in missing]
    errors += [
        f"{key!s:.80}: unknown field (a thesis holds exactly {', '.join(THESIS_FIELDS)})"
        for key in obj
        if key not in THESIS_FIELDS
    ]
    families = family_ids(policy)
    listed = ", ".join(f"{fid} ({label})" for fid, label in policy.taxonomy.families)
    checks = {
        "primary_family": lambda v: _family(v, families, listed),
        "secondary_families": lambda v: _secondary(v, obj.get("primary_family"), families),
        "direction": lambda v: _choice(v, DIRECTIONS),
        "mechanism": lambda v: _text(v, policy.taxonomy.mechanism_max_chars),
        "signals": _signals,
        "data_used": _data_used,
        "selection_rule": lambda v: _text(v, MAX_TEXT_CHARS),
        "stop_logic": lambda v: _text(v, MAX_TEXT_CHARS),
        "regime_expectations": _regimes,
        "falsifier": lambda v: _text(v, MAX_TEXT_CHARS),
    }
    for field in THESIS_FIELDS:
        if field in obj:
            problem = checks[field](obj[field])
            if problem is not None:
                errors.append(f"{field}: {problem}")
    return errors


def canonical_thesis(thesis: Mapping[str, object]) -> dict:
    """The thesis's canonical form (see the module docstring). It is idempotent, and it leaves a
    shape it does not recognise as it is, for ``validate_thesis`` to report."""

    if not isinstance(thesis, Mapping):
        raise ValueError("a thesis is a JSON object")
    out = _canonical_value(dict(thesis))
    for field in ("secondary_families", "data_used"):
        if _strings(out.get(field)):
            out[field] = sorted(out[field])
    signals = out.get("signals")
    if isinstance(signals, list) and all(isinstance(signal, dict) for signal in signals):
        for signal in signals:
            if _strings(signal.get("inputs")):
                signal["inputs"] = sorted(set(signal["inputs"]))
        unique = {json.dumps(signal, sort_keys=True, default=str): signal for signal in signals}
        out["signals"] = [unique[key] for key in sorted(unique)]
    return out


def signal_tokens(thesis: Mapping[str, object]) -> frozenset[str]:
    """The thesis's signals as normalised ``input|transform|horizon`` tokens, one per input of each
    signal of its canonical form. A thesis that does not validate is a ``ValueError``."""

    canonical, errors = check(thesis)
    if canonical is None:
        raise ValueError(f"not a valid thesis: {'; '.join(errors)}")
    tokens = set()
    for signal in canonical["signals"]:  # type: ignore[union-attr]
        transform = _normalise(signal["transform"])
        horizon = _horizon(signal["horizon"])
        for name in signal["inputs"]:
            tokens.add(f"{_normalise(name)}|{transform}|{horizon}")
    return frozenset(tokens)


# --------------------------------------------------------------------------------------------------
# the schema


def schema_dict(policy: Policy = POLICY) -> dict:
    """The thesis as a JSON Schema (draft 2020-12). Rules a schema cannot state -- the primary
    family absent from the secondaries -- are ``validate_thesis``'s, and the description says so."""

    families = list(family_ids(policy))
    text = _limited(MAX_TEXT_CHARS)
    token = _limited(MAX_TOKEN_CHARS)
    labels = "; ".join(f"{fid}: {label}" for fid, label in policy.taxonomy.families)
    properties = {
        "primary_family": {"enum": families, "description": f"A taxonomy family id ({labels})."},
        "secondary_families": {
            "type": "array",
            "items": {"enum": families},
            "uniqueItems": True,
            "description": "Further family ids; never the primary family.",
        },
        "direction": {"enum": list(DIRECTIONS)},
        "mechanism": _limited(policy.taxonomy.mechanism_max_chars),
        "signals": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_SIGNALS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(SIGNAL_FIELDS),
                "properties": {
                    "inputs": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_INPUTS,
                        "items": token,
                    },
                    "horizon": token,
                    "transform": token,
                },
            },
        },
        "data_used": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {"enum": list(DATA_SOURCES)},
        },
        "selection_rule": text,
        "stop_logic": text,
        "regime_expectations": {
            "type": "object",
            "additionalProperties": False,
            "required": list(LABELS),
            "properties": {label: text for label in LABELS},
        },
        "falsifier": text,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Top-40 V8 thesis",
        "description": (
            "Validated by crypto_trade.tournament.v8.thesis.validate_thesis, which also requires "
            "the primary family to be absent from the secondary families. It validates "
            "canonical_thesis: NFKC text with whitespace collapsed, and secondary_families, "
            "data_used, each signal's inputs and the signals sorted (a repeated input or signal "
            "counts once; a repeated source or family is refused). After NFKC every string must "
            f"be printable ASCII (space to ~). {LIMITS_NOTE}"
        ),
        "type": "object",
        "additionalProperties": False,
        "required": list(THESIS_FIELDS),
        "properties": properties,
    }


def schema_text(policy: Policy = POLICY) -> str:
    """The committed schema file's exact text."""

    return json.dumps(schema_dict(policy), indent=2, ensure_ascii=True) + "\n"


LIMITS_NOTE = (
    "Every limit applies to the canonical form: each maxLength here counts raw characters and only "
    "approximates it, and t8 thesis check (thesis.check) is authoritative."
)


def _limited(limit: int) -> dict:
    """A non-blank string schema of at most ``limit`` characters of the canonical form."""

    return {
        "type": "string",
        "minLength": 1,
        "maxLength": limit,
        "pattern": r"\S",
        "description": f"At most {limit} characters once canonical (NFKC, whitespace "
        f"collapsed). {LIMITS_NOTE}",
    }


# --------------------------------------------------------------------------------------------------
# helpers


def _not_ascii(value: str) -> str | None:
    """The first character of ``value`` that is not printable ASCII (space to ``~``; tab and newline
    allowed), as ``U+XXXX NAME``; None when there is none."""

    for char in value:
        if not " " <= char <= "~" and char not in _WHITESPACE_CONTROLS:
            return f"U+{ord(char):04X} {unicodedata.name(char, 'UNNAMED')}"
    return None


def _ascii_problem(value: str) -> str | None:
    found = _not_ascii(value)
    if found is None:
        return None
    return (
        f"holds {found}, which is not printable ASCII after NFKC normalisation; write it in "
        "ASCII (for example '>=' or 'sigma')"
    )


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _canonical_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _canonical_value(value: object) -> object:
    if isinstance(value, str):
        return _canonical_text(value)
    if isinstance(value, list):
        return [_canonical_value(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _canonical_value(item) for key, item in value.items()}
    return value


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "must be a non-empty string"
    problem = _ascii_problem(value)
    if problem is not None:
        return problem
    if len(value) > limit:
        return f"is {len(value)} characters once normalised (NFKC); at most {limit}"
    return None


def _family(value: object, families: tuple[str, ...], listed: str) -> str | None:
    if value not in families:
        return f"{value!r:.80} is not a family id; the families are {listed}"
    return None


def _secondary(value: object, primary: object, families: tuple[str, ...]) -> str | None:
    if not isinstance(value, list):
        return "must be a list of family ids (possibly empty)"
    unknown = [item for item in value if item not in families]
    if unknown:
        return f"{unknown!r:.120} are not family ids ({', '.join(families)})"
    if len(set(value)) != len(value):
        return "names a family twice"
    if primary in value:
        return f"holds the primary family {primary}"
    return None


def _choice(value: object, choices: tuple[str, ...]) -> str | None:
    if value not in choices:
        return f"{value!r:.80} is not one of {', '.join(choices)}"
    return None


def _token(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_TOKEN_CHARS


def _signals(value: object) -> str | None:
    if not isinstance(value, list) or not value:
        return "must be a non-empty list of {inputs, horizon, transform} objects"
    if len(value) > MAX_SIGNALS:
        return f"holds {len(value)} signals; at most {MAX_SIGNALS}"
    for number, signal in enumerate(value, start=1):
        where = f"signal {number}"
        if not isinstance(signal, Mapping) or set(signal) != set(SIGNAL_FIELDS):
            return f"{where} must hold exactly inputs, horizon and transform"
        inputs = signal["inputs"]
        if not isinstance(inputs, list) or not inputs or len(inputs) > MAX_INPUTS:
            return f"{where}: inputs must be a list of 1 to {MAX_INPUTS} names"
        for item in (*inputs, signal["horizon"], signal["transform"]):
            problem = _ascii_problem(item) if isinstance(item, str) else None
            if problem is not None:
                return f"{where} {problem}"
        if not all(_token(item) for item in inputs):
            return f"{where}: every input is a non-empty name of at most {MAX_TOKEN_CHARS} chars"
        for field in ("horizon", "transform"):
            if not _token(signal[field]):
                return f"{where}: {field} must be a non-empty string of at most {MAX_TOKEN_CHARS}"
    return None


def _data_used(value: object) -> str | None:
    if not isinstance(value, list) or not value:
        return f"must be a non-empty list of sources from {', '.join(DATA_SOURCES)}"
    unknown = [item for item in value if item not in DATA_SOURCES]
    if unknown:
        return f"{unknown!r:.120} are not sources ({', '.join(DATA_SOURCES)})"
    if len(set(value)) != len(value):
        return "names a source twice"
    return None


def _regimes(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return f"must be an object with an expectation for each of {', '.join(LABELS)}"
    missing = [label for label in LABELS if label not in value]
    extra = [str(key) for key in value if key not in LABELS]
    if missing or extra:
        return f"must name exactly {', '.join(LABELS)}: missing {missing}, unknown {extra}"
    for label in LABELS:
        problem = _text(value[label], MAX_TEXT_CHARS)
        if problem is not None:
            return f"{label} {problem}"
    return None


def _normalise(text: str) -> str:
    return _SEPARATORS.sub("_", text.lower()).strip("_")


def _horizon(text: str) -> str:
    match = _HORIZON.fullmatch(text.strip().lower())
    if match is not None and match.group(2) in _HOURS_PER_UNIT:
        hours = float(match.group(1)) * _HOURS_PER_UNIT[match.group(2)]
        if math.isfinite(hours) and hours == int(hours):
            return f"{int(hours)}h"
    return _normalise(text)


__all__ = [
    "DATA_SOURCES",
    "DIRECTIONS",
    "LIMITS_NOTE",
    "MAX_INPUTS",
    "MAX_SIGNALS",
    "MAX_TEXT_CHARS",
    "MAX_TOKEN_CHARS",
    "SCHEMA_ID",
    "SIGNAL_FIELDS",
    "THESIS_FIELDS",
    "canonical_thesis",
    "check",
    "family_ids",
    "schema_dict",
    "schema_text",
    "signal_tokens",
    "validate_thesis",
]
