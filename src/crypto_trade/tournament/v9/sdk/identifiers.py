"""Exact, bounded market identifiers shared by the host and standalone SDK.

Identifiers are never normalized or case converted: consumers use the exact name supplied by
their context. NFC is a validation requirement, so alternate normalization spellings cannot
create ambiguous file or ledger keys. Only Unicode letters and numbers form a raw token.
"""

from __future__ import annotations

import datetime as dt
import unicodedata

MAX_TOKEN_BYTES = 128
MAX_SYMBOL_BYTES = MAX_TOKEN_BYTES + 9


def validate_token(value: object) -> str:
    """Return an exact NFC letter/number token safe as one bounded path component."""

    if not isinstance(value, str) or not value:
        raise ValueError("a market token must be a nonempty string")
    if len(value) > MAX_TOKEN_BYTES or len(value.encode("utf-8")) > MAX_TOKEN_BYTES:
        raise ValueError(f"a market token exceeds {MAX_TOKEN_BYTES} UTF-8 bytes")
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError("a market token must already be NFC")
    if any(unicodedata.category(char)[0] not in "LN" for char in value):
        raise ValueError("a market token contains a character other than a letter or number")
    return value


def split_life_symbol(value: object) -> tuple[str, str | None]:
    """Return the exact token and its optional canonical ASCII calendar life suffix."""

    if not isinstance(value, str) or len(value) > MAX_SYMBOL_BYTES:
        raise ValueError("a market symbol must be a bounded string")
    if "@" not in value:
        return validate_token(value), None
    token, separator, day = value.partition("@")
    if separator != "@" or len(day) != 8 or any(char not in "0123456789" for char in day):
        raise ValueError("a life suffix must be @YYYYMMDD in ASCII")
    try:
        dt.date(int(day[:4]), int(day[4:6]), int(day[6:]))
    except ValueError as error:
        raise ValueError("a life suffix must be a calendar date") from error
    return validate_token(token), day


def validate_symbol(value: object, *, allow_life: bool = True) -> str:
    """Validate a context symbol, optionally allowing its explicit contract-life suffix."""

    _, day = split_life_symbol(value)
    if day is not None and not allow_life:
        raise ValueError("a raw market symbol cannot have a life suffix")
    return value


def validate_contract_symbol(value: object, *, allow_life: bool = False) -> str:
    """Validate an exact USDT contract identity; economic metadata is checked separately."""

    validate_symbol(value, allow_life=allow_life)
    token, _ = split_life_symbol(value)
    if not token.endswith("USDT") or len(token) <= len("USDT"):
        raise ValueError("a contract symbol must have a nonempty base and terminal ASCII USDT")
    return value
