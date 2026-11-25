"""Declared versus read data (Task 31). Organizer-only.

A thesis declares the ``WeekContext`` sources its strategy reads (``data_used``); the official run
records what the strategy actually asked the broker for (``broker.record_requests``). This module
compares the two:

- **read** is what the broker *answered*. A refused request (a malformed one, a lookback past the
  limit) reads nothing, so it never makes a source "read": declaring an unused source to dodge
  the collision clause cannot be paid for with one bad request (review M11). The refused counts
  stay visible beside the answered ones in ``requests``.
- **declared but unread** and **read but undeclared** are the two differences, each in
  ``thesis.DATA_SOURCES`` order.
- Sources a decision is handed whether or not the strategy asks (``DELIVERED``: the universe, in
  every ``decide`` message) cannot be observed, so they are never judged.

No deterministic check can tell "requested" from "used": a source read and then ignored is the
critic's to find (its ``declared_unread_source`` kind says so).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from typing import Any

from crypto_trade.tournament.v8.thesis import DATA_SOURCES

REQUEST_SOURCES = {
    "bars": "bars",
    "funding": "funding",
    "oi": "open_interest",
    "benchmark": "benchmark",
    "membership": "membership_history",
    "notices": "notices",
}
"""The thesis ``data_used`` source each broker request kind reads (``sdk.rpc.REQUEST_KINDS``)."""
DELIVERED = ("universe",)
"""Sources every decision is handed whether or not the strategy asks (the ``decide`` message
carries the universe): no request shows them, so the data check never judges them."""


@dataclasses.dataclass(frozen=True)
class DataCheck:
    """A thesis's declared ``data_used`` against what the official run read. ``requests`` holds,
    per source, the answered and the refused request counts."""

    declared: tuple[str, ...]
    read: tuple[str, ...]
    declared_unread: tuple[str, ...]
    read_undeclared: tuple[str, ...]
    requests: Mapping[str, Mapping[str, int]]

    def as_dict(self) -> dict[str, object]:
        return {
            "declared": list(self.declared),
            "read": list(self.read),
            "declared_unread": list(self.declared_unread),
            "read_undeclared": list(self.read_undeclared),
            "requests": {source: dict(counts) for source, counts in self.requests.items()},
            "unobserved": list(DELIVERED),
        }


def data_check(declared: Iterable[str], data_read: Mapping[str, Any]) -> DataCheck:
    """Compare ``declared`` (a thesis's ``data_used``) with ``data_read`` (an official run's
    ``RequestRecord.as_dict()``, as journaled): a source is read when the broker answered at least
    one request for it."""

    declared_set = set(declared)
    unknown = sorted(declared_set - set(DATA_SOURCES))
    if unknown:
        raise ValueError(f"{unknown} are not thesis data sources")
    counts: dict[str, dict[str, int]] = {}
    for bucket in ("answered", "refused"):
        for kind, count in (data_read.get(bucket) or {}).items():
            source = REQUEST_SOURCES.get(kind)
            if source is not None:
                row = counts.setdefault(source, {"answered": 0, "refused": 0})
                row[bucket] += int(count)
    read_set = {source for source, row in counts.items() if row["answered"] > 0}
    observed = {source for source in DATA_SOURCES if source not in DELIVERED}

    def ordered(names: Iterable[str]) -> tuple[str, ...]:
        chosen = set(names)
        return tuple(source for source in DATA_SOURCES if source in chosen)

    return DataCheck(
        declared=ordered(declared_set),
        read=ordered(read_set),
        declared_unread=ordered((declared_set & observed) - read_set),
        read_undeclared=ordered(read_set - declared_set),
        requests={source: counts[source] for source in ordered(counts)},
    )


__all__ = ["DELIVERED", "REQUEST_SOURCES", "DataCheck", "data_check"]
