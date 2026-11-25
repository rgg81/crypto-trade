"""``StoreContext``: a ``WeekContext`` over a ``CausalStore`` at one decision time (spec §4, §6).

It is the in-process context (references, probes, tests) and the layer the broker serves a worker
from (``StoreContext.answer``), so a strategy is served by the same code either way. The decision
time ``t0`` is fixed when the context is built; a request names only a kind and its arguments,
never a time. Every answer goes through these steps before a strategy sees it:

1. ``request_args`` normalises the arguments (or refuses them).
2. Exposure: every named symbol must be in ``store.exposed_symbols(t0)`` -- the universe, past
   members, symbols a notice has named and the benchmarks -- else ``CausalityError``. ``None``
   means this week's universe in rank order.
3. The store answers at ``t0``, within the policy's lookback caps (R-FIXED-LOOKBACK): a request
   reaching further back is refused (``LookbackLimitError``).
4. The answer is checked again, so a store bug cannot leak: wide frames hold exactly the columns
   asked for; bars and benchmarks opened before ``t0``; OI buckets available before ``t0``
   (``hour + 1h + lag < t0``); funding before ``t0``; notices announced before ``t0`` and naming
   exposed symbols only; membership of weeks up to ``t0``. Every answer has the shape of its
   request (R-FIXED-LOOKBACK): an hourly frame is exactly the ``hours`` hours ending at the last
   one visible, and funding, membership history and notices hold nothing older than their
   window -- an answer clipped to the data would count the hours since the data began. A
   failure is a ``LeakError``: the store answered something it must not, an organizer fault
   (R-LEAK-IS-FAULT). It never reaches the strategy as a refusal; it stops the run.
5. Size: at most ``max_rows`` rows, counting a wide frame as hours x symbols (``RowLimitError``).
   The store does not enforce the cap; this is where it is enforced.
6. The answer is encoded as Arrow IPC bytes. The broker sends those bytes to the worker; the
   in-process methods decode them right here. Either way the strategy receives the output of the
   same ``decode_answer`` on the same bytes.

Refusals of a request reach the strategy as ``DataRequestError`` (kind ``CausalityError`` for a
symbol it may not ask for, ``TypeError``, ``ValueError``, ``LookbackLimitError``,
``RowLimitError`` or ``ContextClosed``). Any other exception from steps 3 to 6 -- a
``LeakError`` from the re-check, the store, the row count, the encoding -- is an organizer
fault, not the strategy's: it is recorded in ``fault`` and re-raised, and both the broker and
``run_in_process`` abort the run on it rather than score a week against the strategy.

In-process, causality is by convention: a strategy running in this process could reach past the
context to the store it holds (kept name-mangled, so no strategy stumbles on it). That is why only
trusted organizer code runs in-process; team code runs in a worker, which holds no data at all.

The context has no week number. Nor does its generator count weeks
(R-RNG-FROM-DATA): ``rng()`` is seeded from the run's seed and the week's universe -- its ranks
and volumes, which every invariance transform leaves alone -- so honest draws stay the same under
a rename, a calendar shift, a rescale or a perturbation, and no draw gives a week number away.
"""

# Forked from /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top50-v4/src/crypto_trade/cup50v5/causal_store.py @ untracked:sha256:09409e52f3fb (the decision view that exposes only strictly earlier, released, final rows, kept as an independent re-check of every Task 12 store answer, plus exposure and the row cap)  # noqa: E501

from __future__ import annotations

from collections.abc import Collection, Mapping

import pandas as pd

from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk.api import Book, BookLimits
from crypto_trade.tournament.v9.sdk.remote import ContextBase
from crypto_trade.tournament.v9.sdk.rpc import (
    DataRequestError,
    encode_answer,
    request_args,
    utc_us,
)
from crypto_trade.tournament.v9.store import CausalityError, CausalStore, LookbackError
from crypto_trade.tournament.v9.windows import assert_monday

_HOUR = pd.Timedelta(hours=1)
_DAY = pd.Timedelta(days=1)
_WEEK = pd.Timedelta(weeks=1)
_TICK = pd.Timedelta(microseconds=1)


class LeakError(RuntimeError):
    """A store answer that failed the context's causality re-check: a row not yet available at
    the decision time, or a symbol nobody asked for or may see. An organizer fault
    (R-LEAK-IS-FAULT): the run stops; the strategy is never scored on it."""


_WIDE = frozenset({"bars", "oi"})


class StoreContext(ContextBase):
    """A ``WeekContext`` over ``store`` at ``t0`` (a Monday 00:00 UTC of the store's weeks)."""

    def __init__(
        self,
        store: CausalStore,
        t0: pd.Timestamp,
        *,
        previous_book: Book | None,
        limits: BookLimits,
        run_seed: int,
        max_rows: int = POLICY.runtime.max_rows_per_request,
    ) -> None:
        t0 = utc_us(t0)
        assert_monday(t0)
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 0:
            raise ValueError(f"max_rows must be a non-negative integer, got {max_rows!r}")
        super().__init__(
            decision_time=t0,
            universe=store.membership(t0),
            previous_book=previous_book,
            limits=limits,
            seed=run_seed,
        )
        self.__store = store
        self._exposed = store.exposed_symbols(t0)
        self._max_rows = max_rows
        self._oi_lag = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
        self.fault: BaseException | None = None
        self.account_payload = None
        self.training_view = None

    def answer(self, kind: object, args: object) -> bytes:
        """The Arrow IPC bytes of one request's causal answer: the broker's entry point.

        Raises ``DataRequestError`` for a request the strategy may not have; any other exception
        is an organizer fault, recorded in ``fault``."""

        if self.closed:
            raise DataRequestError(
                "ContextClosed", "this decision is over: ask the context of the current decision"
            )
        if kind in ("training_bars", "training_labels"):
            if self.training_view is None:
                raise DataRequestError("CausalityError", "no fitting scheduled at this decision")
            try:
                return self.training_view.answer(kind, args)
            except ValueError:
                raise DataRequestError(
                    "ValueError", "training request outside declared scope"
                ) from None
        normal = request_args(kind, args)
        try:
            answer = self._slice(str(kind), normal)
            rows = answer.size if kind in _WIDE else len(answer)
            if rows > self._max_rows:
                raise DataRequestError(
                    "RowLimitError",
                    f"the answer holds {rows} rows (hours x symbols for a wide frame); one "
                    f"request returns at most {self._max_rows}: ask for fewer hours, days or "
                    "symbols",
                )
            return encode_answer(answer)
        except CausalityError as error:
            raise DataRequestError("CausalityError", str(error)) from None
        except LookbackError as error:
            raise DataRequestError("LookbackLimitError", str(error)) from None
        except DataRequestError:
            raise
        except BaseException as error:
            self.fault = error
            raise

    def _fetch(self, kind: str, args: dict[str, object]) -> bytes:
        return self.answer(kind, args)

    # -- slicing ---------------------------------------------------------------------------------

    def _slice(self, kind: str, args: Mapping[str, object]) -> pd.DataFrame | pd.Series:
        store, t0 = self.__store, self.decision_time
        if kind == "bars":
            names = self._names(args["symbols"])
            frame = store.bars(args["field"], t0, args["hours"], names)
            check_columns(frame, names)
            check_before(frame.index, t0, "a bar opened")
            check_hours(frame.index, t0 - _HOUR, args["hours"])
            return frame
        if kind == "oi":
            names = self._names(args["symbols"])
            frame = store.open_interest(args["field"], t0, args["hours"], names)
            check_columns(frame, names)
            check_before(frame.index + _HOUR + self._oi_lag, t0, "an OI bucket available")
            check_hours(frame.index, (t0 - _HOUR - self._oi_lag - _TICK).floor("h"), args["hours"])
            return frame
        if kind == "funding":
            names = self._names(args["symbols"])
            frame = store.funding(t0, args["days"], names)
            check_before(frame["funding_time"], t0, "a funding event")
            check_not_before(frame["funding_time"], t0 - _DAY * args["days"], "a funding event")
            check_symbols(frame["symbol"], frozenset(names))
            return frame
        if kind == "benchmark":
            series = store.benchmark(args["role"], args["field"], t0, args["hours"])
            check_before(series.index, t0, "a benchmark bar opened")
            check_hours(series.index, t0 - _HOUR, args["hours"])
            return series
        if kind == "membership":
            frame = store.membership_history(t0, args["weeks"])
            check_not_after(frame["week"], t0, "the membership of a week")
            first = t0 - _WEEK * (args["weeks"] - 1)
            check_not_before(frame["week"], first, "the membership of a week")
            check_symbols(frame["symbol"], self._exposed)
            return frame
        if kind == "notices":
            frame = store.notices(t0)
            check_before(frame["announced_at"], t0, "a notice announced")
            window = _WEEK * POLICY.runtime.notices_window_weeks
            check_not_before(frame["announced_at"], t0 - window, "a notice announced")
            check_symbols(frame["symbol"], self._exposed)
            return frame
        raise AssertionError(f"request_args let through an unknown kind {kind!r}")

    def _names(self, symbols: object) -> list[str]:
        """The symbols asked for (``None``: the universe in rank order), each exposed at t0."""

        if symbols is None:
            names = [member.symbol for member in self.universe]
        else:
            names = list(symbols)  # type: ignore[call-overload]
        for name in names:
            if name not in self._exposed:
                raise CausalityError(
                    f"{name!r} is not exposed at {self.decision_time}: a context serves the "
                    "universe, past members, symbols named by a notice so far and the benchmarks"
                )
        return names


# --------------------------------------------------------------------------------------------------
# the re-checks of a store answer (each raises LeakError, an organizer fault)


def check_before(stamps: object, t0: pd.Timestamp, what: str) -> None:
    """Every time strictly before ``t0`` (a missing time fails too)."""

    times = pd.DatetimeIndex(stamps)
    if len(times) and not bool((times < t0).all()):
        raise LeakError(f"the store answered {what} at or after {t0}")


def check_not_after(stamps: object, t0: pd.Timestamp, what: str) -> None:
    """Every time at or before ``t0`` (a missing time fails too)."""

    times = pd.DatetimeIndex(stamps)
    if len(times) and not bool((times <= t0).all()):
        raise LeakError(f"the store answered {what} after {t0}")


def check_not_before(stamps: object, first: pd.Timestamp, what: str) -> None:
    """Every time at or after ``first``, the start of the request's window."""

    times = pd.DatetimeIndex(stamps)
    if len(times) and not bool((times >= first).all()):
        raise LeakError(f"the store answered {what} before its window, which starts at {first}")


def check_hours(index: object, last: pd.Timestamp, hours: object) -> None:
    """An hourly answer is exactly the ``hours`` whole hours ending at ``last``, whatever data
    exists (R-FIXED-LOOKBACK)."""

    expected = pd.date_range(
        end=last, periods=int(hours), freq="h", name=getattr(index, "name", None)
    )
    if not pd.DatetimeIndex(index).equals(expected):
        raise LeakError(
            f"the store answered {len(index)} hours, not the {hours} hours ending at {last}"
        )


def check_columns(frame: pd.DataFrame, names: list[str]) -> None:
    """A wide frame holds exactly the symbols asked for, in the order asked."""

    if list(frame.columns) != names:
        raise LeakError("the store answered symbols that were not asked for")


def check_symbols(symbols: object, allowed: Collection[str]) -> None:
    """Every symbol of a long answer is one the context may serve."""

    present = pd.Series(symbols).unique().tolist()
    stray = [symbol for symbol in present if not (isinstance(symbol, str) and symbol in allowed)]
    if stray:
        raise LeakError(f"the store answered {len(stray)} symbol(s) it may not serve")


__all__ = [
    "LeakError",
    "StoreContext",
    "check_before",
    "check_columns",
    "check_hours",
    "check_not_after",
    "check_not_before",
    "check_symbols",
]
