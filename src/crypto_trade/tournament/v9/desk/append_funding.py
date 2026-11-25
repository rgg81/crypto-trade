"""The live append's funding stage (Task 35): new funding events, their revisions and halts.

**Lives.** Each event of an exchange ticker belongs to the life trading at its ``funding_time``
(``LifeCut``): the latest life until its known settlement, nothing from the settlement until the
ticker resumes trading (R-FUNDING-AFTER-FINAL, R-LIVES-GAP: such an event is dropped and counted),
and the new life from its first traded bar on (R-LIFE-NAMES).

**Inside a life,** an event is kept from the life's first bar on (R-SNAPSHOT-PRELAUNCH-FUNDING:
Binance's pre-launch placeholders are dropped and counted). This is the canonical rule (the
snapshot keeps an event between a life's first bar and its last real bar) as far as a live append
can know it: a life's end is its settlement, and an event in a mid-life hour without a bar (a halt)
is kept, as a canonical rebuild keeps it.

**Revisions.** Events of the window already committed are fetched again: a stored event Binance no
longer reports, an event inside its life that is not stored, or another rate, is a ``REVISION``
alert; the stored row stands. A second event in one symbol-hour is a ``FUNDING-CLASH`` alert, and a
symbol that trades without an event for ``funding_halt_hours`` is a ``FUNDING-HALT`` incident.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.desk.common import Recorder
from crypto_trade.tournament.v9.desk.forward_store import (
    SEGMENT_COLUMNS,
    ForwardWriter,
    empty_frame,
)
from crypto_trade.tournament.v9.funding import DEFAULT_INTERVAL_HOURS, _check_events
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.store import to_us

_HOUR = pd.Timedelta(hours=1)
_US_PER_HOUR = 3_600_000_000


@dataclasses.dataclass(frozen=True)
class LifeCut:
    """Which store life a row of one exchange ticker, fetched this run, belongs to."""

    ticker: str
    name: str  # the ticker's latest life (its store name, or a new symbol's)
    settled_us: int | None = None  # the latest life's settlement: rows at or after it are not its
    new_name: str | None = None  # a relisting: the new life, from its first traded bar
    resumed_us: int | None = None

    def life(self, at_us: int) -> str | None:
        """The life trading at ``at_us``, or None inside a settled-to-resumed gap."""

        if self.resumed_us is not None and at_us >= self.resumed_us:
            return self.new_name
        if self.settled_us is not None and at_us >= self.settled_us:
            return None
        return self.name


@dataclasses.dataclass(frozen=True)
class FundingStage:
    rows: pd.DataFrame  # the new events, with available_time (the segment's)
    table: pd.DataFrame  # the funding table with them
    horizon: pd.Timestamp  # the new funding_end


def with_available(frame: pd.DataFrame, at: pd.Timestamp) -> pd.DataFrame:
    out = frame.copy()
    out["available_time"] = pd.Series([at] * len(out), index=out.index, dtype=TIMESTAMP)
    return out


def stage_funding(
    writer: ForwardWriter,
    record: Recorder,
    *,
    events: pd.DataFrame | None,
    fetched_at: pd.Timestamp | None,
    window: tuple[pd.Timestamp, pd.Timestamp],
    cuts: Mapping[str, LifeCut],
    rows_new: int,
    first_rows: Mapping[str, int],
) -> FundingStage:
    """The new funding events of ``events`` (``ProxyClient.funding(None, ...)``'s frame)."""

    stored = writer.table("funding")
    if events is None or fetched_at is None:
        return FundingStage(empty_frame(SEGMENT_COLUMNS["funding"]), stored, writer.funding_end)
    horizon = max(writer.funding_end, window[1])
    start_us = int(writer.start.value // 1000)
    stamps_all = to_us(events["funding_time"])
    names: list[str | None] = []
    reasons: list[str | None] = []
    owners: list[LifeCut | None] = []  # the cut whose settlement an event may come after
    for ticker, stamp in zip(events["symbol"].astype(str), stamps_all.tolist(), strict=True):
        cut = cuts.get(ticker)
        owners.append(cut)
        if cut is None:
            names.append(None)
            reasons.append("funding_not_fetched")
            continue
        name = cut.life(int(stamp))
        names.append(name)
        if name is None:
            reasons.append("funding_after_settlement")  # R-FUNDING-AFTER-FINAL, R-LIVES-GAP
            continue
        hour = int(stamp - stamp % _US_PER_HOUR)
        row = (hour - start_us) // _US_PER_HOUR
        if writer.column(name) is None or not 0 <= row < rows_new:
            reasons.append("funding_outside_bars")
        elif name not in first_rows or row < first_rows[name]:
            reasons.append("funding_before_first_bar")  # Binance's pre-launch placeholders
        else:
            reasons.append(None)
    frame = events.assign(
        symbol=pd.array([name or "" for name in names], dtype=STRING),
    )
    old = stamps_all < int(writer.funding_end.value // 1000)
    known = np.array([name is not None for name in names], dtype=bool)
    in_life = np.array([reason is None for reason in reasons], dtype=bool)
    # Validate the complete requested active-life domain before old-window, revision or clash
    # handling can hide a late native event. Exact actual timestamps remain unchanged.
    timing = frame[in_life].copy()
    timing["hour"] = timing["funding_time"].dt.floor("h")
    _check_events(timing)
    funding_revisions(
        record,
        stored,
        frame[old & known],
        in_life[old & known],
        (window[0], writer.funding_end),
        {cut_name for cut in cuts.values() for cut_name in (cut.name, cut.new_name) if cut_name},
    )

    last_hour = {
        str(symbol): int(hour)
        for symbol, hour in zip(stored["symbol"].astype(str), to_us(stored["hour"]), strict=True)
    }  # rows are sorted by symbol, then time: the last one wins
    taken = set(zip(stored["symbol"].astype(str), to_us(stored["hour"]).tolist(), strict=True))
    codes, _ = pd.factorize(frame["symbol"].astype(str), sort=True)
    order = np.lexsort((stamps_all, codes))
    keep = np.zeros(len(frame), dtype=bool)
    intervals = np.full(len(frame), np.nan)
    for position in order:
        if old[position]:
            continue
        reason = reasons[position]
        name, stamp = names[position], int(stamps_all[position])
        hour = stamp - stamp % _US_PER_HOUR
        if reason is None and (name, hour) in taken:
            record.alert(
                "FUNDING-CLASH",
                f"{name}|{pd.Timestamp(hour, unit='us', tz='UTC').isoformat()}",
                {"funding_time": pd.Timestamp(stamp, unit="us", tz="UTC")},
            )
            reason = "funding_clash"
        if reason is not None:
            record.drop(reason)
            owner = owners[position]
            if reason == "funding_after_settlement" and owner is not None:
                record.lose(owner.name, int(owner.settled_us or 0), "funding", [stamp])
            continue
        previous = last_hour.get(name)
        intervals[position] = (
            DEFAULT_INTERVAL_HOURS if previous is None else (hour - previous) / _US_PER_HOUR
        )
        last_hour[name] = hour
        taken.add((name, hour))
        keep[position] = True
    kept = frame[keep]
    times = pd.DatetimeIndex(kept["funding_time"])
    mark = kept["mark_price"].to_numpy(dtype=np.float64)
    with np.errstate(invalid="ignore"):
        mark = np.where(np.isfinite(mark) & (mark > 0), mark, np.nan)
    canonical = pd.DataFrame(
        {
            "funding_time": times,
            "hour": times.floor("h"),
            "symbol": pd.array(kept["symbol"].astype(str).tolist(), dtype=STRING),
            "rate": kept["rate"].to_numpy(dtype=np.float64),
            "mark_price": mark,
            "interval_hours": intervals[keep],
            "source": pd.array(["rest"] * len(kept), dtype=STRING),
        }
    )
    canonical = canonical.sort_values(["symbol", "funding_time"], kind="mergesort")
    canonical = canonical.reset_index(drop=True)
    table = pd.concat([stored, canonical], ignore_index=True)
    table = table.sort_values(["symbol", "funding_time"], kind="mergesort").reset_index(drop=True)
    return FundingStage(
        with_available(canonical, fetched_at), validate_frame("funding", table), horizon
    )


def funding_revisions(
    record: Recorder,
    stored: pd.DataFrame,
    events: pd.DataFrame,
    in_life: np.ndarray,
    window: tuple[pd.Timestamp, pd.Timestamp],
    names: set[str],
) -> None:
    """Re-fetched events of the committed window against the stored ones (see the module
    docstring). An event outside its life was dropped before and is dropped again."""

    lo, hi = (int(stamp.value // 1000) for stamp in window)
    times = to_us(stored["funding_time"])
    inside = (times >= lo) & (times < hi) & stored["symbol"].astype(str).isin(names).to_numpy()
    mine = stored[inside]
    before = {
        (str(symbol), int(stamp)): float(rate)
        for symbol, stamp, rate in zip(
            mine["symbol"], to_us(mine["funding_time"]), mine["rate"], strict=True
        )
    }
    after = {
        (str(symbol), int(stamp)): (float(rate), bool(life))
        for symbol, stamp, rate, life in zip(
            events["symbol"], to_us(events["funding_time"]), events["rate"], in_life, strict=True
        )
    }
    for key in sorted(before.keys() | after.keys()):
        symbol, stamp = key
        label = f"funding|{symbol}|{pd.Timestamp(stamp, unit='us', tz='UTC').isoformat()}"
        if key not in after:
            record.alert("REVISION", label, {"issue": "vanished"})
        elif key not in before:
            if after[key][1]:
                record.alert(
                    "REVISION", label, {"issue": "appeared after its window was committed"}
                )
        elif before[key] != after[key][0]:
            record.alert(
                "REVISION", label, {"issue": "changed", "rate": [before[key], after[key][0]]}
            )


def funding_halts(
    writer: ForwardWriter,
    record: Recorder,
    *,
    names: set[str],
    table: pd.DataFrame,
    rows_new: int,
    first_rows: Mapping[str, int],
    resumed: Mapping[str, int] | None = None,
) -> None:
    """``FUNDING-HALT``: a fetched life that traded in the last hour, with no funding event in the
    last ``funding_halt_hours`` (plus the hour a settlement lands in), nor since its first bar --
    nor since it traded again after a contradicted settlement (``resumed``, µs: the events of the
    gap before were dropped, and SETTLEMENT-CONTRADICTED counts them)."""

    if rows_new <= 0:
        return
    limit = pd.Timedelta(hours=POLICY.live.funding_halt_hours) + _HOUR
    end = writer.start + rows_new * _HOUR
    last = table.groupby(table["symbol"].astype(str), sort=False)["hour"].max()
    for name in sorted(names):
        column = writer.column(name)
        if column is None or name not in first_rows:
            continue
        if not bool(writer.arrays["traded"][rows_new - 1, column]):
            continue
        listed = writer.start + first_rows[name] * _HOUR
        latest = last.get(name)
        since = listed if latest is None or pd.isna(latest) else max(listed, pd.Timestamp(latest))
        if resumed and name in resumed:
            since = max(since, pd.Timestamp(resumed[name], unit="us", tz="UTC"))
        if end - since > limit:
            record.alert(
                "FUNDING-HALT",
                f"{name}|{since.isoformat()}",
                {"since": since, "end": end, "error": "trading without a funding event"},
            )


__all__ = [
    "FundingStage",
    "LifeCut",
    "funding_halts",
    "funding_revisions",
    "stage_funding",
    "with_available",
]
