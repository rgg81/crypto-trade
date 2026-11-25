"""The live append's universe stage (Task 35): a due week's membership, computed incrementally and
diffed against a from-scratch rebuild (the V5 lesson; spec §5 step 6).

**When a week is due.** Week w's membership is computed at the first run at or after the Monday's
decision time, ``w + paper_watermark_hours``, and -- when the delisting detector's log is read --
only once the log shows a *complete* detector cycle that started at or after that time (ruling
R-NOTICE-WRITTEN-AT). Every notice the detector wrote before then is in the log, and a notice it
writes later is, by its ``available_time``, not part of week w on either side.

**Incremental.** The Monday alone, from what a run at the Monday can see: the bars before it, the
contracts onboarded by it, and the notices available by its decision time (a frozen notice when
announced; a forward one at ``notices_available.available_time``) -- ``universe.incremental_
equals_full``'s incremental side, one week.

**From scratch.** ``seasoned_membership`` over every Monday from the store's start, from the bars,
contracts and notices alone, under the same point-in-time exclusions; it is diffed with the stored
weeks plus the new ones (``membership_diff``). Any difference raises ``UniverseDivergenceError``
before anything is committed.
"""

from __future__ import annotations

import bisect
import dataclasses
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.datasets import SPECS, STRING, validate_frame
from crypto_trade.tournament.v9.desk.common import Recorder, UniverseDivergenceError
from crypto_trade.tournament.v9.desk.forward_store import ForwardWriter, empty_frame
from crypto_trade.tournament.v9.lifecycle import Notice
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule
from crypto_trade.tournament.v9.universe import (
    exclusions_for,
    membership_diff,
    seasoned_membership,
)
from crypto_trade.tournament.v9.windows import mondays

_HOUR = pd.Timedelta(hours=1)
_US_PER_HOUR = 3_600_000_000
_BAR_COLUMNS = [column for column, _ in SPECS["bars_1h"].columns]
_BAR_FIELDS = tuple(c for c in _BAR_COLUMNS if c not in ("open_time", "symbol", "source"))


@dataclasses.dataclass(frozen=True)
class UniverseStage:
    weeks: tuple[pd.Timestamp, ...]  # appended this run
    through: pd.Timestamp | None  # the store's membership_through after this run
    checked: bool  # the from-scratch rebuild ran
    rows: pd.DataFrame  # the membership rows appended (the segment's)
    table: pd.DataFrame | None  # the new membership table, when weeks were appended


def due_weeks(
    writer: ForwardWriter, now: pd.Timestamp, *, gate: pd.Timestamp | None, gated: bool
) -> list[pd.Timestamp]:
    """The Mondays whose membership is due: after ``membership_through``, covered by the staged
    bars, past their decision time ``w + watermark`` and, when ``gated``, no later than ``gate``
    minus the watermark (``gate``: the start of the detector's last complete cycle)."""

    watermark = pd.Timedelta(hours=POLICY.lifecycle.paper_watermark_hours)
    through = writer.membership_through
    first = through + pd.Timedelta(weeks=1) if through is not None else writer.start
    last = min(writer.start + writer.staged_rows * _HOUR, now - watermark)
    if gated:
        if gate is None:
            return []
        last = min(last, gate - watermark)
    if last < first:
        return []
    return list(mondays(first, last + pd.Timedelta(microseconds=1)))


def known_exclusions(
    contracts: pd.DataFrame,
    notices: Sequence[Notice],
    available: Mapping[tuple[str, str], pd.Timestamp],
    watermark: pd.Timedelta,
) -> Callable[[pd.Timestamp], frozenset[str]]:
    """``t -> exclusions_for(contracts, the notices available by t + watermark)(t)``: the
    exclusions of the week ``t``, from what its decision could know."""

    timed = sorted(
        ((int(available[(n.notice_id, n.symbol)].value // 1000), n) for n in notices),
        key=lambda item: item[0],
    )
    stamps = [stamp for stamp, _ in timed]
    ordered = [notice for _, notice in timed]

    def at(week: pd.Timestamp) -> frozenset[str]:
        count = bisect.bisect_right(stamps, int((week + watermark).value // 1000))
        return exclusions_for(contracts, ordered[:count])(week)

    return at


def stage_universe(
    writer: ForwardWriter,
    record: Recorder,
    *,
    now: pd.Timestamp,
    contracts: pd.DataFrame,
    notices: Sequence[Notice],
    available: Mapping[tuple[str, str], pd.Timestamp],
    rule: UniverseRule,
    check: bool,
    gate: pd.Timestamp | None,
    gated: bool,
) -> UniverseStage:
    """Compute the due weeks and diff stored + incremental against a from-scratch rebuild
    (``UniverseDivergenceError`` on any difference). Returns the new weeks' rows and the new table
    for the caller to stage (``writer.replace_table`` and the segment)."""

    through = writer.membership_through
    due = due_weeks(writer, now, gate=gate, gated=gated)
    horizon = due[-1] if due else through
    empty = empty_frame(SPECS["membership"].columns)
    if (not due and not check) or horizon is None:
        return UniverseStage((), through, False, empty, None)
    watermark = pd.Timedelta(hours=POLICY.lifecycle.paper_watermark_hours)
    bars_8h = bars_8h_of(writer, writer.staged_rows)
    from ..unobserved import MARKER_KEY, intervals_from_manifest

    intervals = intervals_from_manifest(writer.manifest)
    unknown_args = (
        {}
        if not intervals
        else {
            "unobserved": {
                "intervals": intervals,
                "final_closures": writer.manifest[MARKER_KEY].get("final_closures", []),
            }
        }
    )
    exclusions = known_exclusions(contracts, notices, available, watermark)
    onboard = contracts["onboard_time"]
    opens = bars_8h["open_time"]
    pieces = []
    for week in due:  # what a run at the Monday can see: incremental_equals_full, one week
        known = contracts.loc[(onboard <= week).to_numpy()].reset_index(drop=True)
        seen = (opens < week).to_numpy() & bars_8h["symbol"].isin(known["symbol"]).to_numpy()
        pieces.append(
            seasoned_membership(
                bars_8h.loc[seen], known, [week], rule=rule, exclusions=exclusions, **unknown_args
            )
        )
    added = pd.concat([empty, *pieces], ignore_index=True)
    added = validate_frame("membership", added.sort_values(["week", "rank"], kind="mergesort"))
    combined = pd.concat([writer.table("membership"), added], ignore_index=True)
    combined = combined.sort_values(["week", "rank"], kind="mergesort").reset_index(drop=True)
    combined = validate_frame("membership", combined)
    grid = mondays(writer.start, horizon + pd.Timedelta(microseconds=1))
    full = seasoned_membership(
        bars_8h, contracts, grid, rule=rule, exclusions=exclusions, **unknown_args
    )
    differences = membership_diff(full, combined)
    if len(differences):
        row = differences.iloc[0]
        raise UniverseDivergenceError(
            f"UNIVERSE-DIVERGENCE: {len(differences)} (week, rank) rows differ between the stored "
            f"+ incremental membership and a from-scratch rebuild; the first, {row['week']} rank "
            f"{row['rank']}: rebuilt {row['symbol_full']}, stored {row['symbol_incremental']}. "
            "Nothing was committed.",
            differences,
        )
    record.say(f"universe: {len(due)} week(s) due; the rebuild of {len(grid)} Mondays agrees")
    if not due:
        return UniverseStage((), through, True, empty, None)
    return UniverseStage(tuple(due), horizon, True, added.reset_index(drop=True), combined)


def bars_8h_of(writer: ForwardWriter, rows: int) -> pd.DataFrame:
    """The complete 8h buckets (``bars.aggregate_8h``) of the store's first ``rows`` hours, every
    staged symbol: ``open_time``, ``symbol``, ``quote_volume``; built 64 symbols at a time."""

    start_us = int(writer.start.value // 1000)
    hours = start_us + np.arange(rows, dtype=np.int64) * _US_PER_HOUR
    names = sorted(writer.symbols)
    pieces = []
    for begin in range(0, len(names), 64):
        chunk = names[begin : begin + 64]
        columns = [writer.symbols.index(name) for name in chunk]
        present = np.isfinite(np.asarray(writer.arrays["bars/open"][:rows, columns]))
        if not present.any():
            continue
        col_index, row_index = np.nonzero(present.T)  # by symbol, then by hour
        data: dict[str, Any] = {
            "open_time": pd.DatetimeIndex(hours[row_index].view("datetime64[us]")).tz_localize(
                "UTC"
            ),
            "symbol": pd.array([chunk[i] for i in col_index], dtype=STRING),
        }
        for field in _BAR_FIELDS:
            block = np.asarray(writer.arrays[f"bars/{field}"][:rows, columns])
            data[field] = block[row_index, col_index]
        data["trades"] = data["trades"].astype(np.int64)
        data["source"] = pd.array(["rest"] * len(row_index), dtype=STRING)
        eight = aggregate_8h(pd.DataFrame(data)[_BAR_COLUMNS])
        pieces.append(eight.loc[:, ["open_time", "symbol", "quote_volume"]])
    if not pieces:
        return empty_frame((("open_time", "ts"), ("symbol", "str"), ("quote_volume", "f8")))
    return pd.concat(pieces, ignore_index=True)


__all__ = ["UniverseStage", "bars_8h_of", "due_weeks", "known_exclusions", "stage_universe"]
