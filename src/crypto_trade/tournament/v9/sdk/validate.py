"""The book validator: one rule set, shared by strategies, the engine, the kit and official runs.

``violations`` lists every rule a book breaks. ``validate_book`` returns a clean copy of a valid
book or raises ``BookInvalid`` with the whole list. Both treat any input, however malformed, as
data: they report it and never crash on it.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from .api import Book, BookLimits, Member, Position
from .identifiers import validate_symbol

VIOLATION_CODES: tuple[str, ...] = (
    "NOT_A_BOOK",
    "TOO_FEW",
    "TOO_MANY",
    "DUPLICATE",
    "NOT_IN_UNIVERSE",
    "WEIGHT_NONFINITE",
    "WEIGHT_TOO_SMALL",
    "WEIGHT_TOO_LARGE",
    "GROSS",
    "STOP_NONFINITE",
    "STOP_RANGE",
)
"""Every way a book can break the rules, in the order violations are reported."""

_REAL_TYPES = (int, float, np.integer, np.floating)


@dataclass(frozen=True, slots=True)
class Violation:
    """One broken rule: ``code`` is one of ``VIOLATION_CODES``; ``detail`` says what broke it."""

    code: str
    detail: str

    def __post_init__(self) -> None:
        if self.code not in VIOLATION_CODES:
            raise ValueError(f"unknown violation code {self.code!r}; codes: {VIOLATION_CODES}")


class BookInvalid(ValueError):  # noqa: N818 - named by the task interface
    """A book that breaks the rules. ``violations`` lists every broken rule, not just the first."""

    def __init__(self, violations: tuple[Violation, ...]) -> None:
        self.violations = tuple(violations)
        super().__init__(self.violations)

    def __str__(self) -> str:
        return "invalid book: " + "; ".join(f"{v.code}: {v.detail}" for v in self.violations)


def violations(
    book: object, universe: Sequence[str] | Sequence[Member], limits: BookLimits
) -> tuple[Violation, ...]:
    """Every rule ``book`` breaks against this week's ``universe``, in ``VIOLATION_CODES`` order.

    Empty when the book is valid. ``universe`` is the week's symbols; ``ctx.universe`` itself is
    accepted too. A ``book`` that is not a ``Book`` whose ``positions`` is a tuple of ``Position``,
    each with a ``str`` symbol and a real-number weight and stop, reports only ``NOT_A_BOOK``. A
    non-finite weight leaves the gross undefined, so ``GROSS`` is checked only when every weight is
    finite.
    """

    allowed = frozenset(_universe_symbols(universe))
    malformed = _malformed(book)
    if malformed:
        return tuple(Violation("NOT_A_BOOK", detail) for detail in malformed)
    assert isinstance(book, Book)
    found: dict[str, list[str]] = {code: [] for code in VIOLATION_CODES}

    counts = Counter(position.symbol for position in book.positions)
    if len(counts) < limits.min_positions:
        found["TOO_FEW"].append(f"{len(counts)} symbols; at least {limits.min_positions} required")
    if len(counts) > limits.max_positions:
        found["TOO_MANY"].append(f"{len(counts)} symbols; at most {limits.max_positions} allowed")
    for symbol, count in counts.items():
        if count > 1:
            found["DUPLICATE"].append(f"{symbol} appears {count} times")
        if symbol not in allowed:
            found["NOT_IN_UNIVERSE"].append(f"{symbol} is not in this week's universe")

    weights = [_to_float(position.weight) for position in book.positions]
    for position, weight in zip(book.positions, weights, strict=True):
        size = abs(weight)
        if not math.isfinite(weight):
            found["WEIGHT_NONFINITE"].append(f"{position.symbol}: weight {weight!r} is not finite")
        elif size < limits.min_abs_weight:
            found["WEIGHT_TOO_SMALL"].append(
                f"{position.symbol}: |weight| {size!r} is below {limits.min_abs_weight!r}"
            )
        elif size > limits.max_abs_weight:
            found["WEIGHT_TOO_LARGE"].append(
                f"{position.symbol}: |weight| {size!r} is above {limits.max_abs_weight!r}"
            )
    if all(math.isfinite(weight) for weight in weights):
        gross = _gross(weights)
        if gross > limits.gross + limits.gross_tolerance:
            found["GROSS"].append(
                f"sum(|weight|) is {gross!r}; it must be at most {limits.gross!r} "
                f"within {limits.gross_tolerance!r}"
            )

    for position in book.positions:
        stop = _to_float(position.stop)
        if not math.isfinite(stop):
            found["STOP_NONFINITE"].append(f"{position.symbol}: stop {stop!r} is not finite")
        elif not limits.min_stop <= stop <= limits.max_stop:
            found["STOP_RANGE"].append(
                f"{position.symbol}: stop {stop!r} is outside "
                f"[{limits.min_stop!r}, {limits.max_stop!r}]"
            )
    return tuple(Violation(code, detail) for code in VIOLATION_CODES for detail in found[code])


def validate_book(
    book: object, universe: Sequence[str] | Sequence[Member], limits: BookLimits
) -> Book:
    """A clean copy of ``book`` when it satisfies every rule, else ``BookInvalid`` listing every
    violation.

    The copy keeps the position order and holds plain ``str`` symbols and ``float`` weights and
    stops, whatever numeric types the strategy used; the values are unchanged.
    """

    found = violations(book, universe, limits)
    if found:
        raise BookInvalid(found)
    assert isinstance(book, Book)
    return Book(
        tuple(Position(str(p.symbol), float(p.weight), float(p.stop)) for p in book.positions)
    )


def _universe_symbols(universe: Sequence[str] | Sequence[Member]) -> list[str]:
    """The symbols of a universe given as symbols or as ``Member`` records, in the given order."""

    if isinstance(universe, str):
        raise TypeError("universe must be a sequence of symbols or Members, not a single string")
    return [member.symbol if isinstance(member, Member) else member for member in universe]


def _is_real(value: object) -> bool:
    return isinstance(value, _REAL_TYPES) and not isinstance(value, bool)


def _to_float(value: object) -> float:
    """A real number as a float; a Python int beyond the float range becomes a signed infinity."""

    try:
        return float(value)  # type: ignore[arg-type]
    except OverflowError:
        return math.inf if value > 0 else -math.inf  # type: ignore[operator]


def _real(value: object) -> float | None:
    """``value`` as a float when it is a real number (``bool`` is not), else None."""

    return _to_float(value) if _is_real(value) else None


def _gross(weights: list[float]) -> float:
    """``sum(|w|)``, correctly rounded so the order of the positions never matters."""

    try:
        return math.fsum(abs(weight) for weight in weights)
    except OverflowError:  # finite weights whose sum leaves the float range
        return math.inf


def _malformed(book: object) -> list[str]:
    """Why ``book`` is not a well-formed ``Book``: one entry per problem, empty when well formed."""

    if not isinstance(book, Book):
        return [f"expected a Book, got a {type(book).__name__}"]
    if not isinstance(book.positions, tuple):
        return [f"Book.positions must be a tuple, got a {type(book.positions).__name__}"]
    problems = []
    for i, position in enumerate(book.positions):
        if not isinstance(position, Position):
            problems.append(f"positions[{i}] is a {type(position).__name__}, not a Position")
            continue
        if not isinstance(position.symbol, str):
            problems.append(f"positions[{i}].symbol is a {type(position.symbol).__name__}")
        else:
            try:
                validate_symbol(position.symbol)
            except ValueError as error:
                problems.append(f"positions[{i}].symbol: {error}")
        for field in ("weight", "stop"):
            value = getattr(position, field)
            if not _is_real(value):
                problems.append(f"positions[{i}].{field} is a {type(value).__name__}, not a number")
    return problems
