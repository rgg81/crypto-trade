"""Book streams: one strategy pass, a ``WeekBook`` per Monday (spec §4, §6; plan Task 16).

A strategy pass yields a ``BookStream``: per decision Monday its status -- ``valid``, ``invalid``
(the book broke a rule), ``error`` (``decide`` raised, or the worker died or broke the protocol)
or ``timeout`` -- and its book. Books never depend on costs, fills or P&L, so one pass serves
every cost multiplier, and the stream alone pins what a strategy decided.

``BookStream.sha256()`` is the parity criterion between an in-process run, a plain worker (team
side) and a sandboxed worker (organizer side). It hashes what the engine trades: one strict-JSON
line per week, each followed by a newline::

    [decision_time.isoformat(), "valid", sorted([symbol, weight.hex(), stop.hex()] ...)]
    [decision_time.isoformat(), "cash", []]

A ``valid`` week contributes its book. Every other week -- ``invalid``, ``error`` (memory
included) or ``timeout`` -- is a cash week to the engine and hashes as ``"cash"`` with no
positions (R-STREAM-HASH-CASH): which of those a failure becomes can depend on the sandbox (a
strategy that closes its own protocol pipes is an ``error`` in a plain worker and a ``timeout``
under bwrap, whose monitor keeps the pipe open), and that must not break kit/official parity.
The statuses, details and rejected books stay in the stream and in its frame.

Both paths judge a decision with ``judge``: the worker sends ``encode_result(decide(ctx))``, and
``run_in_process`` applies the same ``encode_result`` to the object ``decide`` returned, so a book
is normalised identically (plain ``str`` and ``float``, rebuilt from ``float.hex()``) and checked
by the one validator. ``previous_book`` is always the strategy's last *valid* book.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import itertools
import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.context import StoreContext
from crypto_trade.tournament.v8.engine import WEEK_STATUSES, WeekBook
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk.api import Book, BookLimits, Member, Position
from crypto_trade.tournament.v8.sdk.rpc import (
    ProtocolError,
    book_from_rows,
    encode_result,
    utc_us,
)
from crypto_trade.tournament.v8.sdk.validate import BookInvalid, Violation, validate_book
from crypto_trade.tournament.v8.sdk.worker import (
    build_strategy,
    failure_message,
    show_strategy,
    strategy_module,
)
from crypto_trade.tournament.v8.windows import assert_monday

FRAME_COLUMNS = (
    "week",
    "decision_time",
    "status",
    "detail",
    "has_book",
    "symbol",
    "weight",
    "stop",
    "lost",
    "lost_cause",
)
"""``BookStream.to_frame()`` columns: one row per position, in book order; a week without
positions has one row with a missing symbol and NaN weight and stop. ``has_book`` tells a week
with no book from one with an empty ``Book``. ``lost`` and ``lost_cause`` are the broker's
explicit record of a week whose worker was lost (R-LOST-EXPLICIT; outside the stream hash)."""

LEGACY_FRAME_COLUMNS = FRAME_COLUMNS[:8]
"""The columns of a frame written before R-LOST-EXPLICIT: read with ``lost=None`` (no record)."""

MEMORY_DETAIL = "memory"
"""The detail of an ``error`` week whose decision ran out of memory (R-WORKER-MEMORY)."""
CASH = "cash"
"""How ``BookStream.sha256()`` writes every week that is not ``valid``."""

_SDK_PACKAGE = "crypto_trade.tournament.v8.sdk"
_SDK_MODULES = ("api", "validate", "helpers", "rpc", "remote", "worker")
_LOADED: dict[int, tuple[ModuleType, list[str]]] = {}
"""Every strategy module ``load_strategy`` ran, with its source lines, by ``id`` of its globals."""


@dataclasses.dataclass(frozen=True)
class BookStream:
    """The weeks of one strategy pass, in strictly increasing decision time."""

    weeks: tuple[WeekBook, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.weeks, tuple):
            raise TypeError(f"weeks must be a tuple of WeekBook, got {type(self.weeks).__name__}")
        for week in self.weeks:
            if not isinstance(week, WeekBook):
                raise TypeError(f"weeks must hold WeekBook only, got {type(week).__name__}")
        for earlier, later in itertools.pairwise(self.weeks):
            if not earlier.decision_time < later.decision_time:
                raise ValueError(
                    f"decision times must be strictly increasing: {later.decision_time} follows "
                    f"{earlier.decision_time}"
                )

    def sha256(self) -> str:
        """The stream's canonical hash: each valid week's book, every other week as cash (see
        the module docstring)."""

        digest = hashlib.sha256()
        for week in self.weeks:
            if week.status == "valid":
                rows = sorted(
                    [p.symbol, float(p.weight).hex(), float(p.stop).hex()]
                    for p in week.book.positions
                )
                line = [week.decision_time.isoformat(), "valid", rows]
            else:
                line = [week.decision_time.isoformat(), CASH, []]
            digest.update(
                json.dumps(line, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
            )
        return digest.hexdigest()

    def to_frame(self) -> pd.DataFrame:
        """The stream as a long frame (``FRAME_COLUMNS``); ``from_frame`` inverts it exactly."""

        rows: list[tuple] = []
        for number, week in enumerate(self.weeks):
            head = (number, week.decision_time, week.status, week.detail, week.book is not None)
            tail = (week.lost, week.lost_cause)
            positions = () if week.book is None else week.book.positions
            if not positions:
                rows.append((*head, None, math.nan, math.nan, *tail))
            for p in positions:
                rows.append((*head, p.symbol, float(p.weight), float(p.stop), *tail))
        columns = list(zip(*rows, strict=True)) if rows else [()] * len(FRAME_COLUMNS)
        return pd.DataFrame(
            {
                "week": np.array(columns[0], dtype=np.int64),
                "decision_time": pd.DatetimeIndex(columns[1], dtype="datetime64[us, UTC]"),
                "status": pd.array(columns[2], dtype="str"),
                "detail": pd.array(columns[3], dtype="str"),
                "has_book": np.array(columns[4], dtype=np.bool_),
                "symbol": pd.array(columns[5], dtype="str"),
                "weight": np.array(columns[6], dtype=np.float64),
                "stop": np.array(columns[7], dtype=np.float64),
                "lost": pd.array(columns[8], dtype="boolean"),
                "lost_cause": pd.array(columns[9], dtype="str"),
            }
        )

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> BookStream:
        """The stream ``to_frame`` wrote. A frame that is not one is a ``ValueError``. A frame
        written before R-LOST-EXPLICIT (``LEGACY_FRAME_COLUMNS``) reads with ``lost=None`` on every
        week: it carries no record of lost workers."""

        if list(frame.columns) == list(LEGACY_FRAME_COLUMNS):
            frame = frame.assign(lost=pd.array([None] * len(frame), dtype="boolean"), lost_cause="")
        if list(frame.columns) != list(FRAME_COLUMNS):
            raise ValueError(f"a book-stream frame has the columns {list(FRAME_COLUMNS)}")
        if frame.empty:
            return cls(())
        numbers = frame["week"].to_numpy()
        breaks = np.flatnonzero(numbers[1:] != numbers[:-1]) + 1
        starts = [0, *breaks.tolist()]
        stops = [*breaks.tolist(), len(frame)]
        if numbers[starts].tolist() != list(range(len(starts))):
            raise ValueError("the weeks must be numbered 0, 1, 2, ... in order")
        return cls(
            tuple(
                _week_from_rows(number, frame.iloc[a:b])
                for number, (a, b) in enumerate(zip(starts, stops, strict=True))
            )
        )


def _week_from_rows(number: int, block: pd.DataFrame) -> WeekBook:
    for column in ("decision_time", "status", "detail", "has_book", "lost", "lost_cause"):
        if block[column].nunique(dropna=False) != 1:
            raise ValueError(f"week {number}: rows disagree on {column}")
    first = block.iloc[0]
    symbols = block["symbol"].tolist()
    placeholder = len(block) == 1 and not isinstance(symbols[0], str)
    if not placeholder and not all(isinstance(symbol, str) for symbol in symbols):
        raise ValueError(f"week {number}: a position without a symbol")
    book = None
    if bool(first["has_book"]):
        positions = (
            ()
            if placeholder
            else tuple(
                Position(symbol, float(weight), float(stop))
                for symbol, weight, stop in zip(
                    symbols, block["weight"].tolist(), block["stop"].tolist(), strict=True
                )
            )
        )
        book = Book(positions)
    elif not placeholder:
        raise ValueError(f"week {number}: positions without a book")
    status = str(first["status"])
    if status not in WEEK_STATUSES:
        raise ValueError(f"week {number}: unknown status {status!r}")
    lost = None if pd.isna(first["lost"]) else bool(first["lost"])
    cause = "" if pd.isna(first["lost_cause"]) else str(first["lost_cause"])
    return WeekBook(utc_us(first["decision_time"]), status, book, str(first["detail"]), lost, cause)


# --------------------------------------------------------------------------------------------------
# judging one decision


def judge(
    decision_time: pd.Timestamp,
    message: Mapping,
    universe: Sequence[Member] | Sequence[str],
    limits: BookLimits,
) -> WeekBook:
    """The week a worker's (or ``run_in_process``'s) answer to ``decide`` makes.

    - ``{"op": "failed", "error": text}``: ``error``, with the text as detail; with
      ``"memory": true`` the decision ran out of memory and the detail is ``"memory"``;
    - ``{"op": "book", "positions": null, "malformed": [...]}``: ``invalid`` with the
      ``NOT_A_BOOK`` violations, no book;
    - ``{"op": "book", "positions": [[symbol, weight_hex, stop_hex], ...]}``: the book, checked
      by ``validate_book`` -- ``valid``, or ``invalid`` keeping the rejected book.

    Anything else is a ``ProtocolError``.
    """

    op = message.get("op")
    detail = failure_detail(message)
    if detail is not None:
        return WeekBook(decision_time, "error", None, detail)
    if op != "book":
        raise ProtocolError(f"a decision ends with book or failed, got {op!r}")
    if set(message) == {"op", "positions", "malformed"} and message["positions"] is None:
        malformed = message["malformed"]
        if not (
            isinstance(malformed, list)
            and malformed
            and all(isinstance(item, str) for item in malformed)
        ):
            raise ProtocolError(
                f"malformed must be a non-empty list of strings, got a {type(malformed).__name__}"
            )
        refusal = BookInvalid(tuple(Violation("NOT_A_BOOK", item) for item in malformed))
        return WeekBook(decision_time, "invalid", None, str(refusal))
    if set(message) != {"op", "positions"}:
        raise ProtocolError(f"a book message has op and positions, got {sorted(message)}")
    book = book_from_rows(message["positions"])
    try:
        valid = validate_book(book, universe, limits)
    except BookInvalid as refusal:
        return WeekBook(decision_time, "invalid", book, str(refusal))
    return WeekBook(decision_time, "valid", valid)


def failure_detail(message: Mapping) -> str | None:
    """The detail of a well-formed ``failed`` message -- ``"memory"`` when it ran out of memory,
    else its traceback -- or None for any other message."""

    if message.get("op") != "failed" or set(message) not in (
        {"op", "error"},
        {"op", "error", "memory"},
    ):
        return None
    error, memory = message["error"], message.get("memory", False)
    if not (isinstance(error, str) and isinstance(memory, bool)):
        return None
    return MEMORY_DETAIL if memory else error


# --------------------------------------------------------------------------------------------------
# the in-process pass


def check_mondays(mondays: Iterable[pd.Timestamp]) -> tuple[pd.Timestamp, ...]:
    """Decision Mondays (00:00 UTC), strictly increasing, as UTC microsecond timestamps."""

    checked: list[pd.Timestamp] = []
    for monday in mondays:
        stamp = utc_us(monday) if isinstance(monday, pd.Timestamp) else monday
        assert_monday(stamp)
        if checked and not checked[-1] < stamp:
            raise ValueError(
                f"decision Mondays must be strictly increasing: {stamp} after {checked[-1]}"
            )
        checked.append(stamp)
    return tuple(checked)


def run_in_process(
    strategy: object,
    store: object,
    mondays: Iterable[pd.Timestamp],
    *,
    limits: BookLimits,
    run_seed: int,
    max_rows: int = POLICY.runtime.max_rows_per_request,
    on_week: Callable[[WeekBook], None] | None = None,
) -> BookStream:
    """Run a built strategy over ``mondays`` in this process, each week on a ``StoreContext``.

    Trusted organizer code only -- team code never runs in-process. Here causality is by
    convention: the strategy shares the process with the store (the context keeps it private,
    name-mangled), no time, memory or CPU limit applies, nothing restarts after a failure (so
    state survives where a worker would lose it), and the organizer's hash seed and BLAS threads
    are in force. References, probes and tests use it; a team strategy goes to ``run_strategy``.

    Any exception from ``decide`` makes an ``error`` week, ``SystemExit`` included, as in the
    worker (a ``MemoryError`` makes ``detail="memory"``); ``KeyboardInterrupt`` stops the run. An
    exception the store raised while serving (``StoreContext.fault``) aborts the run instead,
    even when the strategy swallowed it.
    """

    if not callable(getattr(strategy, "decide", None)):
        raise TypeError(f"a strategy has a decide(ctx) method; got a {type(strategy).__name__}")
    identity = _loaded_identity(strategy)
    weeks: list[WeekBook] = []
    previous: Book | None = None
    for t0 in check_mondays(mondays):
        ctx = StoreContext(
            store,  # type: ignore[arg-type]
            t0,
            previous_book=previous,
            limits=limits,
            run_seed=run_seed,
            max_rows=max_rows,
        )
        if identity is not None:  # another load may have taken the name since
            show_strategy(*identity)
        try:
            message = encode_result(strategy.decide(ctx))  # type: ignore[attr-defined]
        except KeyboardInterrupt:
            raise
        except BaseException as error:  # SystemExit included, as in the worker
            message = failure_message(error)
        finally:
            ctx.close()
        if ctx.fault is not None:
            raise ctx.fault
        week = judge(ctx.decision_time, message, ctx.universe, limits)
        if week.status == "valid":
            previous = week.book
        weeks.append(week)
        if on_week is not None:
            on_week(week)
    return BookStream(tuple(weeks))


def load_strategy(path: Path) -> object:
    """Run a strategy file in this process and build it, with ``t8sdk`` resolving to this SDK --
    so the strategy's ``Book`` is the organizer's ``Book`` and ``run_in_process`` can judge it.

    Each call runs the file afresh through the worker's own loader, so the module has the
    identity it has in a worker (R-STRATEGY-IDENTITY): ``__name__`` ``strategy``, ``__file__``
    and code file name ``strategy.py``, its source in ``linecache``. Loads share that name; the
    latest holds ``sys.modules["strategy"]`` and the ``linecache`` entry, and ``run_in_process``
    gives them back to the strategy it runs before each decision.

    Trusted organizer code only -- team code never runs in-process: a file loaded here runs with
    the organizer's privileges, next to the store (see ``run_in_process``).
    """

    _alias_t8sdk()
    module, lines = strategy_module(Path(path))
    _LOADED[id(module.__dict__)] = (module, lines)
    return build_strategy(module)


def _loaded_identity(strategy: object) -> tuple[ModuleType, list[str]] | None:
    """The module and source lines of a strategy ``load_strategy`` built (found through its
    ``decide``'s globals), or None for any other strategy."""

    decide = getattr(type(strategy), "decide", None)
    namespace = getattr(decide, "__globals__", None)
    found = _LOADED.get(id(namespace))
    return found if found is not None and found[0].__dict__ is namespace else None


def _alias_t8sdk() -> None:
    """Make ``import t8sdk`` (and ``t8sdk.<module>``) return this package's modules."""

    package = importlib.import_module(_SDK_PACKAGE)
    current = sys.modules.get("t8sdk")
    if current is not None and current is not package:
        raise RuntimeError(
            f"t8sdk is already imported from {getattr(current, '__file__', '?')}; an in-process "
            "run needs it to be this process's SDK"
        )
    sys.modules["t8sdk"] = package
    for name in _SDK_MODULES:
        sys.modules[f"t8sdk.{name}"] = importlib.import_module(f"{_SDK_PACKAGE}.{name}")


__all__ = [
    "FRAME_COLUMNS",
    "LEGACY_FRAME_COLUMNS",
    "MEMORY_DETAIL",
    "BookStream",
    "check_mondays",
    "failure_detail",
    "judge",
    "load_strategy",
    "run_in_process",
]
