"""The worker's ``WeekContext``: every data request is a ``get`` frame to the broker.

``ContextBase`` is the machinery both contexts share -- the week's values, the one generator per
week, argument normalisation, the decision's end -- so the worker's ``RemoteContext`` and the
organizer's in-process ``StoreContext`` differ only in where an answer's bytes come from: the
broker over the protocol, or the store directly. A strategy gets identical frames, identical
draws and identical refusals from either.
"""

# Organizer note: this module ships in the team kit as ``t9sdk.remote``; it may import only the
# standard library, numpy, pandas and pyarrow, and other SDK modules relatively.

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal

import numpy as np
import pandas as pd

from .api import Book, BookLimits, Member
from .rpc import (
    ARROW_FRAME,
    JSON_FRAME,
    MAX_WORKER_FRAME_BYTES,
    DataRequestError,
    ProtocolError,
    book_from_rows,
    decode_answer,
    decode_members,
    dump_json,
    json_frame,
    load_json,
    read_frame,
    request_args,
    utc_us,
    week_rng,
)


class ContextBase:
    """A ``WeekContext`` whose answers come from ``_fetch(kind, args) -> Arrow IPC bytes``.

    Every request is normalised by ``request_args`` (a refusal is a ``DataRequestError``), sized
    against the worker's frame cap, fetched, and decoded by ``decode_answer``. ``close()`` ends
    the decision: from then on every request is refused (``ContextClosed``), so a context kept
    past its week can never be served data at another week's decision time.
    """

    def __init__(
        self,
        *,
        decision_time: pd.Timestamp,
        universe: Sequence[Member],
        previous_book: Book | None,
        limits: BookLimits,
        seed: int,
    ) -> None:
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise ValueError(f"seed must be a non-negative integer, got {seed!r}")
        if previous_book is not None and not isinstance(previous_book, Book):
            raise TypeError(f"previous_book must be a Book or None, got {previous_book!r}")
        if not isinstance(limits, BookLimits):
            raise TypeError(f"limits must be the SDK's BookLimits, got {type(limits).__name__}")
        members = tuple(universe)
        if not all(isinstance(member, Member) for member in members):
            raise TypeError("universe must be a sequence of Member")
        self._decision_time = utc_us(decision_time)
        self._universe = members
        self._previous_book = previous_book
        self._limits = limits
        self._seed = seed
        self._rng: np.random.Generator | None = None
        self._closed = False
        self.account = None
        self.training = None

    # -- the week ----------------------------------------------------------------------------------

    @property
    def decision_time(self) -> pd.Timestamp:
        return self._decision_time

    @property
    def universe(self) -> tuple[Member, ...]:
        return self._universe

    @property
    def previous_book(self) -> Book | None:
        return self._previous_book

    @property
    def limits(self) -> BookLimits:
        return self._limits

    @property
    def closed(self) -> bool:
        return self._closed

    def rng(self) -> np.random.Generator:
        """The week's one generator: every call returns the same object, so draws continue
        across calls, and every replay of the week starts it from the same seed -- the run's
        seed and this week's universe (``week_rng``, R-RNG-FROM-DATA)."""

        if self._rng is None:
            self._rng = week_rng(self._seed, self._universe)
        return self._rng

    def close(self) -> None:
        """End the decision: every later request is refused."""

        self._closed = True

    # -- data --------------------------------------------------------------------------------------

    def bars(self, field: str, *, hours: int, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        return self._request("bars", {"field": field, "hours": hours, "symbols": symbols})

    def funding(self, *, days: int, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        return self._request("funding", {"days": days, "symbols": symbols})

    def open_interest(
        self, field: str, *, hours: int, symbols: Sequence[str] | None = None
    ) -> pd.DataFrame:
        return self._request("oi", {"field": field, "hours": hours, "symbols": symbols})

    def benchmark(self, role: Literal["BTC", "ETH"], field: str, *, hours: int) -> pd.Series:
        return self._request("benchmark", {"role": role, "field": field, "hours": hours})

    def membership_history(self, *, weeks: int) -> pd.DataFrame:
        return self._request("membership", {"weeks": weeks})

    def notices(self) -> pd.DataFrame:
        return self._request("notices", {})

    def _request(self, kind: str, args: Mapping[str, object]) -> pd.DataFrame | pd.Series:
        if self._closed:
            raise DataRequestError(
                "ContextClosed", "this decision is over: ask the context of the current decision"
            )
        normal = request_args(kind, args)
        size = len(dump_json({"op": "get", "kind": kind, "args": normal})) + 1
        if size > MAX_WORKER_FRAME_BYTES:
            raise DataRequestError(
                "ValueError",
                f"the request is {size} bytes; one request is at most "
                f"{MAX_WORKER_FRAME_BYTES}: ask for fewer symbols at a time",
            )
        return decode_answer(self._fetch(kind, normal))

    def _fetch(self, kind: str, args: dict[str, object]) -> bytes:
        raise NotImplementedError


class Channel:
    """The worker's end of the protocol: blocking frames over a binary reader and writer.

    Any failure of the wire itself marks the channel ``broken``; the worker then exits rather than
    answer a decision over a channel in an unknown state.
    """

    def __init__(self, reader: object, writer: object) -> None:
        self._reader = reader
        self._writer = writer
        self.broken = False

    def send(self, message: Mapping) -> None:
        try:
            self._writer.write(json_frame(message))  # type: ignore[attr-defined]
            self._writer.flush()  # type: ignore[attr-defined]
        except BaseException:
            self.broken = True
            raise

    def send_frame(self, data: bytes) -> None:
        """Write one prepared frame. It allocates nothing new, so it still works when memory has
        run out, and it ignores ``broken``: it is the last word before the worker exits."""

        self._writer.write(data)  # type: ignore[attr-defined]
        self._writer.flush()  # type: ignore[attr-defined]

    def receive(self) -> dict:
        try:
            kind, body = read_frame(self._reader)
            if kind != JSON_FRAME:
                raise ProtocolError("expected a J frame from the broker, got an A frame")
            return load_json(body)
        except BaseException:
            self.broken = True
            raise

    def fetch(self, kind: str, args: dict[str, object]) -> bytes:
        """Send one ``get`` and return the answer's Arrow bytes; a refusal is raised as the
        broker's ``DataRequestError``."""

        if self.broken:
            raise ProtocolError("the broker channel is broken")
        self.send({"op": "get", "kind": kind, "args": args})
        reply = self.receive()
        op = reply.get("op")
        if op == "error" and set(reply) == {"op", "kind", "message"}:
            refusal, message = reply["kind"], reply["message"]
            if isinstance(refusal, str) and isinstance(message, str):
                raise DataRequestError(refusal, message)
        if op == "data" and set(reply) == {"op"}:
            try:
                frame_kind, body = read_frame(self._reader)
            except BaseException:
                self.broken = True
                raise
            if frame_kind == ARROW_FRAME:
                return body
        self.broken = True
        raise ProtocolError(f"the broker answered a data request with {reply!r}")


class RemoteContext(ContextBase):
    """The worker's ``WeekContext``: answers come from the broker over ``channel``."""

    def __init__(
        self,
        channel: Channel,
        *,
        decision_time: pd.Timestamp,
        universe: Sequence[Member],
        previous_book: Book | None,
        limits: BookLimits,
        seed: int,
    ) -> None:
        super().__init__(
            decision_time=decision_time,
            universe=universe,
            previous_book=previous_book,
            limits=limits,
            seed=seed,
        )
        self._channel = channel

    def _fetch(self, kind: str, args: dict[str, object]) -> bytes:
        return self._channel.fetch(kind, args)


def remote_context(
    channel: Channel, message: Mapping, *, limits: BookLimits, seed: int
) -> RemoteContext:
    """The context of one ``decide`` message (a malformed message is a ``ProtocolError``)."""

    expected = {"op", "decision_time", "universe", "previous_book", "account", "training"}
    if message.get("op") != "decide" or set(message) != expected:
        raise ProtocolError(f"a decide message has exactly {sorted(expected)}")
    when = message["decision_time"]
    try:
        decision_time = utc_us(when) if isinstance(when, str) else None
    except (TypeError, ValueError):
        decision_time = None
    if decision_time is None:
        raise ProtocolError(f"decision_time must be an ISO UTC time, got {when!r}")
    rows = message["previous_book"]
    ctx = RemoteContext(
        channel,
        decision_time=decision_time,
        universe=decode_members(message["universe"]),
        previous_book=None if rows is None else book_from_rows(rows),
        limits=limits,
        seed=seed,
    )
    from .research import AccountView, TrainingContext

    if message["account"] is not None:
        ctx.account = AccountView.from_dict(message["account"])
        if ctx.account.asof != ctx.decision_time:
            raise ProtocolError("account snapshot is not as of the decision cutoff")
    if message["training"] is not None:
        ctx.training = TrainingContext(
            lambda kind, args: decode_answer(channel.fetch(kind, args)), message["training"]
        )
    return ctx


__all__ = ["Channel", "ContextBase", "RemoteContext", "remote_context"]
