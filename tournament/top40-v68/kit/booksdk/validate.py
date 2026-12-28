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
_REAL_TYPES = (int, float, np.integer, np.floating)


@dataclass(frozen=True, slots=True)
class Violation:
    code: str
    detail: str

    def __post_init__(self) -> None:
        if self.code not in VIOLATION_CODES:
            raise ValueError(f"unknown violation code {self.code!r}; codes: {VIOLATION_CODES}")


class BookInvalid(ValueError):
    def __init__(self, violations: tuple[Violation, ...]) -> None:
        self.violations = tuple(violations)
        super().__init__(self.violations)

    def __str__(self) -> str:
        return "invalid book: " + "; ".join((f"{v.code}: {v.detail}" for v in self.violations))


def violations(
    book: object, universe: Sequence[str] | Sequence[Member], limits: BookLimits
) -> tuple[Violation, ...]:
    allowed = frozenset(_universe_symbols(universe))
    malformed = _malformed(book)
    if malformed:
        return tuple((Violation("NOT_A_BOOK", detail) for detail in malformed))
    assert isinstance(book, Book)
    found: dict[str, list[str]] = {code: [] for code in VIOLATION_CODES}
    counts = Counter((position.symbol for position in book.positions))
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
    if all((math.isfinite(weight) for weight in weights)):
        gross = _gross(weights)
        if gross > limits.gross + limits.gross_tolerance:
            found["GROSS"].append(
                f"sum(|weight|) is {gross!r}; it must be at most {limits.gross!r} within {limits.gross_tolerance!r}"
            )
    for position in book.positions:
        stop = _to_float(position.stop)
        if not math.isfinite(stop):
            found["STOP_NONFINITE"].append(f"{position.symbol}: stop {stop!r} is not finite")
        elif not limits.min_stop <= stop <= limits.max_stop:
            found["STOP_RANGE"].append(
                f"{position.symbol}: stop {stop!r} is outside [{limits.min_stop!r}, {limits.max_stop!r}]"
            )
    return tuple((Violation(code, detail) for code in VIOLATION_CODES for detail in found[code]))


def validate_book(
    book: object, universe: Sequence[str] | Sequence[Member], limits: BookLimits
) -> Book:
    found = violations(book, universe, limits)
    if found:
        raise BookInvalid(found)
    assert isinstance(book, Book)
    return Book(
        tuple((Position(str(p.symbol), float(p.weight), float(p.stop)) for p in book.positions))
    )


def _universe_symbols(universe: Sequence[str] | Sequence[Member]) -> list[str]:
    if isinstance(universe, str):
        raise TypeError("universe must be a sequence of symbols or Members, not a single string")
    return [member.symbol if isinstance(member, Member) else member for member in universe]


def _is_real(value: object) -> bool:
    return isinstance(value, _REAL_TYPES) and (not isinstance(value, bool))


def _to_float(value: object) -> float:
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _real(value: object) -> float | None:
    return _to_float(value) if _is_real(value) else None


def _gross(weights: list[float]) -> float:
    try:
        return math.fsum((abs(weight) for weight in weights))
    except OverflowError:
        return math.inf


def _malformed(book: object) -> list[str]:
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
