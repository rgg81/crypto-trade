"""The book validator (spec §4 "Validation"), the one rule set the SDK, engine, kit and official
runs share.

Every minimal case breaks exactly one rule and so must report exactly that code, once. Then come the
inclusive bounds, a book that breaks many rules at once (all of them are reported, not just the
first), the exception contract, and hostile inputs that must come back as violations, never as a
crash: an exception inside the engine's validator would be an organizer failure, not a cash week.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from crypto_trade.tournament.v8.sdk import (
    VIOLATION_CODES,
    Book,
    BookInvalid,
    BookLimits,
    Member,
    Position,
    Violation,
    validate_book,
    violations,
)

UNIVERSE = tuple(f"S{i:02d}USDT" for i in range(1, 26))
LIMITS = BookLimits()
NAN = float("nan")
INF = float("inf")
TEN = [0.1, -0.1] * 5  # ten names, |w| = 0.1 each: gross exactly 1


def _book(weights, stops=0.10, symbols=None) -> Book:
    """A book over the first ``len(weights)`` universe symbols, or over ``symbols``."""

    symbols = UNIVERSE[: len(weights)] if symbols is None else symbols
    stops = [stops] * len(weights) if isinstance(stops, float) else stops
    return Book(tuple(Position(s, w, d) for s, w, d in zip(symbols, weights, stops, strict=True)))


def _codes(book, universe=UNIVERSE, limits=LIMITS) -> list[str]:
    return [v.code for v in violations(book, universe, limits)]


CASES = [
    pytest.param("NOT_A_BOOK", None, LIMITS, id="none"),
    pytest.param("NOT_A_BOOK", list(_book(TEN).positions), LIMITS, id="bare-list"),
    pytest.param("NOT_A_BOOK", Book(list(_book(TEN).positions)), LIMITS, id="positions-list"),
    pytest.param(
        "NOT_A_BOOK",
        Book(_book(TEN).positions[:9] + (("S10USDT", 0.1, 0.1),)),
        LIMITS,
        id="raw-tuple-position",
    ),
    pytest.param("NOT_A_BOOK", _book(TEN[:9] + ["0.1"]), LIMITS, id="string-weight"),
    pytest.param("NOT_A_BOOK", _book(TEN[:9] + [True]), LIMITS, id="bool-weight"),
    pytest.param("NOT_A_BOOK", _book(TEN, stops=[0.1] * 9 + [None]), LIMITS, id="none-stop"),
    pytest.param("NOT_A_BOOK", _book(TEN, symbols=UNIVERSE[:9] + (10,)), LIMITS, id="int-symbol"),
    pytest.param("TOO_FEW", _book([0.1] * 8 + [0.2]), LIMITS, id="nine-names"),
    pytest.param(
        "TOO_MANY", _book(TEN), dataclasses.replace(LIMITS, max_positions=9), id="ten-of-nine"
    ),
    pytest.param(
        "DUPLICATE",
        _book([0.1] * 9 + [0.05, 0.05], symbols=UNIVERSE[:10] + ("S10USDT",)),
        LIMITS,
        id="same-symbol-twice",
    ),
    pytest.param(
        "NOT_IN_UNIVERSE",
        _book(TEN, symbols=UNIVERSE[:9] + ("ZZZUSDT",)),
        LIMITS,
        id="outsider",
    ),
    pytest.param("WEIGHT_NONFINITE", _book(TEN[:9] + [NAN]), LIMITS, id="nan-weight"),
    pytest.param("WEIGHT_NONFINITE", _book(TEN[:9] + [-INF]), LIMITS, id="inf-weight"),
    pytest.param("WEIGHT_TOO_SMALL", _book([0.1] * 8 + [0.04, 0.16]), LIMITS, id="small-long"),
    pytest.param("WEIGHT_TOO_SMALL", _book([0.1] * 8 + [-0.04, 0.16]), LIMITS, id="small-short"),
    pytest.param("WEIGHT_TOO_SMALL", _book([0.1] * 8 + [0.0, 0.2]), LIMITS, id="zero-weight"),
    pytest.param("WEIGHT_TOO_LARGE", _book([0.31, 0.09] + [0.075] * 8), LIMITS, id="large-long"),
    pytest.param("WEIGHT_TOO_LARGE", _book([-0.31, 0.09] + [0.075] * 8), LIMITS, id="large-short"),
    pytest.param("GROSS", _book([0.11] * 10), LIMITS, id="gross-1.1"),
    pytest.param("GROSS", _book([-0.09] * 10), LIMITS, id="gross-0.9-all-short"),
    pytest.param("STOP_NONFINITE", _book(TEN, stops=[0.1] * 9 + [NAN]), LIMITS, id="nan-stop"),
    pytest.param("STOP_NONFINITE", _book(TEN, stops=[0.1] * 9 + [INF]), LIMITS, id="inf-stop"),
    pytest.param("STOP_RANGE", _book(TEN, stops=[0.1] * 9 + [0.31]), LIMITS, id="wide-stop"),
    pytest.param("STOP_RANGE", _book(TEN, stops=[0.1] * 9 + [0.019]), LIMITS, id="tight-stop"),
    pytest.param("STOP_RANGE", _book(TEN, stops=[0.1] * 9 + [-0.1]), LIMITS, id="negative-stop"),
]


@pytest.mark.parametrize(("code", "book", "limits"), CASES)
def test_minimal_case_reports_exactly_its_code(code, book, limits):
    assert _codes(book, limits=limits) == [code]


def test_minimal_cases_cover_the_whole_vocabulary():
    assert {case.values[0] for case in CASES} == set(VIOLATION_CODES)


def test_a_valid_book_has_no_violations_and_is_returned():
    book = _book(TEN)
    assert violations(book, UNIVERSE, LIMITS) == ()
    assert validate_book(book, UNIVERSE, LIMITS) == book


def test_every_bound_is_inclusive():
    # ten names (the fewest allowed): the weight cap twice, the floor eight times, both stop bounds
    edge = _book([0.30, -0.30] + [0.05, -0.05] * 4, stops=[0.02, 0.30] * 5)
    assert _codes(edge) == []
    assert _codes(_book([0.05] * 20)) == []  # twenty names (the most allowed), all on the floor


def test_book_size_counts_unique_symbols():
    # ten positions but only nine distinct symbols: too few names, and a duplicate
    book = _book([0.1] * 10, symbols=UNIVERSE[:9] + ("S09USDT",))
    assert _codes(book) == ["TOO_FEW", "DUPLICATE"]


def test_gross_tolerance_is_one_part_in_a_billion():
    assert _codes(_book([0.1] * 9 + [0.1 + 5e-10])) == []
    assert _codes(_book([0.1] * 9 + [0.1 + 2e-9])) == ["GROSS"]


def test_every_violation_is_reported_not_just_the_first():
    book = Book(
        (
            Position("S01USDT", 0.40, 0.10),  # WEIGHT_TOO_LARGE
            Position("S02USDT", 0.10, 0.50),  # STOP_RANGE
            Position("ZZZUSDT", 0.10, 0.10),  # NOT_IN_UNIVERSE
            Position("YYYUSDT", -0.10, 0.10),  # NOT_IN_UNIVERSE
            Position("S03USDT", NAN, 0.10),  # WEIGHT_NONFINITE (so the gross is undefined)
            Position("S04USDT", 0.10, INF),  # STOP_NONFINITE
            Position("S04USDT", 0.10, 0.10),  # DUPLICATE; six unique names: TOO_FEW
        )
    )
    assert sorted(_codes(book)) == sorted(
        [
            "TOO_FEW",
            "DUPLICATE",
            "NOT_IN_UNIVERSE",
            "NOT_IN_UNIVERSE",
            "WEIGHT_NONFINITE",
            "WEIGHT_TOO_LARGE",
            "STOP_NONFINITE",
            "STOP_RANGE",
        ]
    )


def test_violations_are_listed_in_vocabulary_order():
    crowded = _book([0.05] * 21, stops=[0.5] + [0.1] * 20, symbols=UNIVERSE[:21])
    assert _codes(crowded) == ["TOO_MANY", "GROSS", "STOP_RANGE"]


def test_validate_book_raises_with_every_violation():
    book = _book([0.11] * 9)  # nine names, gross 0.99
    with pytest.raises(BookInvalid) as caught:
        validate_book(book, UNIVERSE, LIMITS)
    assert isinstance(caught.value, ValueError)
    assert caught.value.violations == violations(book, UNIVERSE, LIMITS)
    assert [v.code for v in caught.value.violations] == ["TOO_FEW", "GROSS"]
    assert "TOO_FEW" in str(caught.value) and "GROSS" in str(caught.value)


def test_validate_book_returns_plain_floats():
    book = Book(tuple(Position(s, np.float64(w), np.float32(0.25)) for s, w in zip(UNIVERSE, TEN)))
    valid = validate_book(book, UNIVERSE, LIMITS)
    assert [p.symbol for p in valid.positions] == list(UNIVERSE[:10])
    assert [p.weight for p in valid.positions] == TEN
    assert all(type(p.weight) is float and type(p.stop) is float for p in valid.positions)


@pytest.mark.parametrize(
    "weight",
    [1e308, 10**400, -(10**400), np.float32(np.inf), np.int64(2**62)],
    ids=["1e308", "int-1e400", "negative-int-1e400", "float32-inf", "int64-2e62"],
)
def test_huge_weights_are_violations_not_crashes(weight):
    codes = _codes(_book(TEN[:8] + [weight, weight]))
    assert codes and set(codes) <= {"WEIGHT_NONFINITE", "WEIGHT_TOO_LARGE", "GROSS"}


def test_universe_may_be_given_as_members():
    members = [Member(s, i + 1, 1e6) for i, s in enumerate(UNIVERSE)]
    assert _codes(_book(TEN), universe=members) == []
    assert _codes(_book(TEN), universe=members[:9]) == ["NOT_IN_UNIVERSE"]


def test_a_bare_string_is_not_a_universe():
    with pytest.raises(TypeError):
        violations(_book(TEN), "S01USDT", LIMITS)


def test_violation_codes_are_a_closed_vocabulary():
    with pytest.raises(ValueError):
        Violation("TOO_BIG", "not one of the codes")


def test_book_rows_are_sorted_by_symbol_and_symbols_keep_book_order():
    book = Book(
        (
            Position("S03USDT", -0.2, 0.1),
            Position("S01USDT", 0.3, 0.05),
            Position("S02USDT", 0.5, 0.2),
        )
    )
    assert book.symbols() == ("S03USDT", "S01USDT", "S02USDT")
    assert book.as_rows() == [
        ("S01USDT", 0.3, 0.05),
        ("S02USDT", 0.5, 0.2),
        ("S03USDT", -0.2, 0.1),
    ]


def test_value_types_are_immutable():
    position = Position("S01USDT", 0.1, 0.1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        position.weight = 0.2
    with pytest.raises(dataclasses.FrozenInstanceError):
        Book((position,)).positions = ()
    with pytest.raises(dataclasses.FrozenInstanceError):
        LIMITS.gross = 2.0
