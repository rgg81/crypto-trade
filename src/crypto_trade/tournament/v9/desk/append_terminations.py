"""The live append's no-notice terminations (ruling R-FORWARD-TERMINATION, the data half).

A paper desk closes a position whose contract stopped trading without a delisting notice the way
the backtest does: by the engine's rule 3d, at the worst adverse traded price of its last days,
once the store's ``terminations`` table names it (Task 34 reads the rows from the append log's
``terminations`` segments). The canonical lifecycle finds such a termination when a contract has
had no traded bar for ``termination_gap_days`` (``lifecycle.terminations``, reason ``gap``,
measured from the end of its last traded bar to the horizon) and no notice explains it
(``lifecycle.no_notice_terminations``). ``stage_terminations`` applies the same rule to the forward
store at the end of each run, so a canonical rebuild of the same weeks finds the same
``(symbol, last_real_bar)``:

- a life (store column, named per R-LIFE-NAMES) whose last traded bar ``L`` ended ``gap`` or more
  before the run's horizon, ``L + 1h + gap <= horizon``, is terminated with ``last_real_bar = L``;
  its row is written with ``available_time``, the run's own time (R-NOTICE-WRITTEN-AT: never
  before the gap completed);
- **only once**: a life the table already names (a frozen row, or an earlier run's) is never
  terminated again -- a later trade on the ticker is a new life (R-LIFE-FROM-GAP);
- **never a life whose end a notice explains** (ruling R-TERMINATION-CANONICAL-MATCH), by the
  canonical build's own rule, ``lifecycle.explaining_notice``: the notice in force when trading
  ended, with a settlement within ``match_tolerance_hours`` of that end. The notice path settles
  it (``live_append._settlement``). A life notices name without explaining its end -- a
  settlement elsewhere, a status-only exchangeInfo signal, an old cancelled delisting -- is
  terminated as the canonical rebuild lists it (``unmatched``), with ``TERMINATION-UNMATCHED``
  for the adjudication the canonical build would stop for;
- **never a life whose gap completed by the generation's end**: the generation's lifecycle build
  already decided it (a row, a notice, or an adjudication);
- **never while exchangeInfo shows the life's own contract TRADING** (R-LIVE-WINS): the
  ``SILENT-BUT-TRADING`` alert asks for a look instead (a canonical build would also stop on it,
  unreconciled, until adjudicated).

Each row raises ``TERMINATION-WITHOUT-NOTICE`` -- or ``TERMINATION-UNMATCHED``, with the nearest
notice -- (exit 4, for review) with the symbol and its ``last_real_bar``, and names what the
forward store kept that a canonical rebuild clips (T-2): the span ``[L + 1h, horizon)`` and the
life's bars, funding events and OI buckets committed in it (the gap's dead-feed rows, appended
while nothing was known). Once written, the life's settlement is the end of that bar
(``live_append._settlement``), as ``lifecycle.settlement_intervals`` starts a no-notice interval.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP
from crypto_trade.tournament.v9.desk.common import Recorder, trading_as_before
from crypto_trade.tournament.v9.desk.forward_store import (
    SEGMENT_COLUMNS,
    ForwardWriter,
    empty_frame,
    table_rows,
)
from crypto_trade.tournament.v9.lifecycle import Notice, explaining_notice, life_ticker
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.snapshot import validate_table
from crypto_trade.tournament.v9.store import OI_ARRAYS, to_us
from crypto_trade.tournament.v9.windows import utc

_US_PER_HOUR = 3_600_000_000
ALERTS = ("TERMINATION-WITHOUT-NOTICE", "TERMINATION-UNMATCHED", "SILENT-BUT-TRADING")


@dataclasses.dataclass(frozen=True)
class TerminationStage:
    rows: pd.DataFrame  # the segment rows: symbol, last_real_bar, available_time
    table: pd.DataFrame | None  # the new terminations table, when rows were added


def stage_terminations(
    writer: ForwardWriter,
    record: Recorder,
    *,
    rows: int,
    notices: Sequence[Notice],
    index: Mapping[str, Mapping[str, Any]],
    at: pd.Timestamp,
    funding: pd.DataFrame | None = None,
    oi_rows: int | None = None,
) -> TerminationStage:
    """The no-notice terminations the store's first ``rows`` hours show (see the module
    docstring), with ``available_time`` ``at``; the caller stages the table and the segment.
    ``funding`` (the run's staged funding table; default the committed one) and ``oi_rows`` (the
    OI rows staged; default the committed ones) count what the alert names as kept."""

    at = utc(at)
    start_us = int(writer.start.value // 1000)
    horizon_us = start_us + rows * _US_PER_HOUR
    gap_us = POLICY.lifecycle.termination_gap_days * 24 * _US_PER_HOUR
    decided_us = int(utc(writer.chain[0]["end"]).value // 1000)  # the generation's end
    width = len(writer.symbols)
    traded = np.asarray(writer.arrays["traded"][:rows, :width])
    stored = writer.table("terminations")
    terminated = set(stored["symbol"].astype(str))
    named: dict[str, list[Notice]] = {}
    for notice in notices:
        named.setdefault(notice.symbol, []).append(notice)
    funding = writer.table("funding") if funding is None else funding
    oi_rows = writer.oi_rows if oi_rows is None else oi_rows
    onboards = writer.table("contracts").set_index("symbol")["onboard_time"].to_dict()
    seen = traded.any(axis=0)
    last_rows = rows - 1 - np.argmax(traded[::-1], axis=0)
    names, lasts = [], []
    for column in np.flatnonzero(seen).tolist():
        name = writer.symbols[column]
        last_us = start_us + int(last_rows[column]) * _US_PER_HOUR
        ended_us = last_us + _US_PER_HOUR
        if not decided_us < ended_us + gap_us <= horizon_us:
            continue  # still inside the gap, or decided by the generation's lifecycle build
        if name in terminated:
            continue  # once
        ended = pd.Timestamp(ended_us, unit="us", tz="UTC")
        candidates = named.get(name, [])
        if explaining_notice(candidates, ended) is not None:
            continue  # its end is explained: the notice path settles it
        last = pd.Timestamp(last_us, unit="us", tz="UTC")
        key = f"{name}|{last.isoformat()}"
        if trading_as_before(index.get(life_ticker(name)), onboards.get(name)):
            record.alert(
                "SILENT-BUT-TRADING",
                key,
                {
                    "symbol": name,
                    "last_real_bar": last,
                    "error": "no traded bar for termination_gap_days, but exchangeInfo shows its "
                    "own contract TRADING (R-LIVE-WINS): not terminated; look",
                },
            )
            continue
        detail = {
            "symbol": name,
            "last_real_bar": last,
            **_kept(writer, column, ended, rows=rows, oi_rows=oi_rows, funding=funding),
        }
        if candidates:  # named, never explained: listed ``unmatched`` by the canonical build
            nearest = min(
                (n for n in candidates if n.settlement_at is not None),
                key=lambda n: (abs(n.settlement_at - ended), n.notice_id),
                default=candidates[-1],
            )
            detail["nearest_notice_id"] = nearest.notice_id
            detail["nearest_settlement_at"] = nearest.settlement_at
            record.alert("TERMINATION-UNMATCHED", key, detail)
        else:
            record.alert("TERMINATION-WITHOUT-NOTICE", key, detail)
        names.append(name)
        lasts.append(last)
    if not names:
        return TerminationStage(empty_frame(SEGMENT_COLUMNS["terminations"]), None)
    added = pd.DataFrame(
        {
            "symbol": pd.array(names, dtype=STRING),
            "last_real_bar": pd.Series(lasts, dtype=TIMESTAMP),
        }
    )
    added = table_rows("terminations", added)
    table = table_rows("terminations", pd.concat([stored, added], ignore_index=True))
    segment = added.assign(available_time=pd.Series([at] * len(added), dtype=TIMESTAMP))
    return TerminationStage(segment, validate_table("terminations", table))


def _kept(
    writer: ForwardWriter,
    column: int,
    ended: pd.Timestamp,
    *,
    rows: int,
    oi_rows: int,
    funding: pd.DataFrame,
) -> dict[str, Any]:
    """What the store holds of the life in ``[ended, horizon)`` that a canonical rebuild clips:
    the span, and its bars, funding events and OI buckets (T-2)."""

    first = writer.hour_row(ended)
    bars = np.isfinite(np.asarray(writer.arrays["bars/open"][first:rows, column]))
    oi = np.isfinite(np.asarray(writer.arrays[OI_ARRAYS[0]][first:oi_rows, column]))
    name = writer.symbols[column]
    horizon = writer.start + rows * pd.Timedelta(hours=1)
    times = to_us(funding["funding_time"])
    mine = (funding["symbol"].astype(str) == name).to_numpy()
    inside = (times >= int(ended.value // 1000)) & (times < int(horizon.value // 1000))
    return {
        "kept_from": ended,
        "kept_to": horizon,
        "kept_bars": int(bars.sum()),
        "kept_funding": int((mine & inside).sum()),
        "kept_oi": int(oi.sum()),
    }


__all__ = ["ALERTS", "TerminationStage", "stage_terminations"]
