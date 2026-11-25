"""Shared paper continuation: replay from the original freeze, prove the seam, publish the forward.

The platform refuses checkpoint continuation — ``run_coupled`` raises "continuation requires
deterministic replay from the original source freeze" — so a paper cycle replays the judged book from
the same origin, over the same source bytes, configuration, cost view and engine policy as the
backtest, and continues into hours the backtest never saw. Parity is therefore structural, not hoped
for: every cycle proves the seam (account checkpoint, hourly equity, weekly books and fills) against
the qualified report and withholds forward numbers on any mismatch.

This module is the single, edition-agnostic implementation of that core. An edition supplies a small
adapter — a worker loader, a report-frame reader and its bundle layout — and names a release and a
team; it writes no continuation code of its own. The frame helpers and the parity proof here are the
ones the desk tools call, so a second implementation cannot drift.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.coupled import run_coupled


def book_signals(frame: pd.DataFrame) -> dict:
    """Every weekly book as (status, has_book, sorted (symbol, weight) pairs), keyed by decision time.

    The comparison is over the signal itself, not over how a CSV rendered an absent value: an empty
    string and NaN both mean "no field", and a parity check that failed on that would cry wolf every
    cycle.

    Group on ``decision_time`` (the real Monday timestamp), NOT the ``week`` column: ``to_frame`` emits
    ``week`` as an integer index, and parsing that as a date yields 1970 timestamps, so a ``week < seam``
    filter would never exclude forward weeks — a spurious parity failure the moment the forward store
    crosses a new Monday.
    """

    frame = frame.copy()
    key = "decision_time" if "decision_time" in frame.columns else "week"
    frame["week"] = pd.to_datetime(frame[key], utc=True)
    signals = {}
    for week, group in frame.groupby("week", sort=True):
        rows = group[group["symbol"].notna() & group["weight"].notna()]
        pairs = tuple(
            sorted((str(symbol), float(weight)) for symbol, weight in zip(rows["symbol"], rows["weight"]))
        )
        signals[week] = (str(group["status"].iloc[0]), bool(group["has_book"].iloc[0]), pairs)
    return signals


def fill_rows(frame: pd.DataFrame) -> list:
    """Fills in order, exact: a fill that moved must never survive a parity check."""

    frame = frame.copy()
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    frame = frame.sort_values(["time", "symbol"], kind="stable")
    return [
        (
            row.time.isoformat(),
            str(row.symbol),
            float(row.quantity),
            float(row.price),
            float(row.notional),
            float(row.cost),
            str(row.reason),
        )
        for row in frame.itertuples()
    ]


def clean_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Drop a persisted index column so two representations compare on their fields alone."""

    return frame[[column for column in frame.columns if not column.startswith("Unnamed")]]


def normalize_frame(value, name: str | None) -> pd.DataFrame:
    """Normalise a run frame (Series or DataFrame) to the persisted ``time`` + column shape."""

    if isinstance(value, pd.Series):
        index = pd.to_datetime(value.index, utc=True)
        return pd.DataFrame({"time": index, name or value.name or "value": value.to_numpy()})
    frame = value.copy()
    if "time" not in frame.columns:
        first = frame.columns[0]
        frame["time"] = pd.to_datetime(frame[first], utc=True)
    return frame


def seam_parity(
    run,
    *,
    seam: pd.Timestamp,
    expected_checkpoints: dict,
    equity_frame: pd.DataFrame,
    books_frame: pd.DataFrame,
    fills_frame: pd.DataFrame,
) -> dict:
    """Prove the paper path is the qualified path up to the seam, signal by signal.

    Takes the qualified report's frames as data (the edition adapter reads them), so the proof is
    edition-agnostic. ``passed`` requires the seam checkpoint, the seam hourly equity, every weekly
    book before the seam and every fill before the seam to be identical.
    """

    seam_iso = seam.isoformat()
    report: dict = {}
    got = run.checkpoints.get(seam_iso)
    report["checkpoint_expected"] = seam_iso in expected_checkpoints
    report["checkpoint_identical"] = got is not None and got == expected_checkpoints.get(seam_iso)
    if not report["checkpoint_identical"]:
        report["checkpoint_detail"] = "the seam account differs from the qualified report"

    mine = normalize_frame(run.simulation.hourly_equity, "equity")
    theirs = clean_frame(equity_frame)
    mine_seam = mine[pd.to_datetime(mine["time"], utc=True) == seam]
    theirs_seam = theirs[pd.to_datetime(theirs["time"], utc=True) == seam]
    report["equity_row_present"] = bool(len(mine_seam) == 1 and len(theirs_seam) == 1)
    report["equity_identical"] = bool(
        report["equity_row_present"]
        and float(mine_seam["equity"].iloc[0]) == float(theirs_seam["equity"].iloc[0])
    )
    if not report["equity_identical"] and report["equity_row_present"]:
        report["equity_detail"] = (
            f"paper {float(mine_seam['equity'].iloc[0])!r} vs qualified {float(theirs_seam['equity'].iloc[0])!r}"
        )

    mine_books = book_signals(run.stream.to_frame())
    theirs_books = book_signals(books_frame)
    mine_books = {week: value for week, value in mine_books.items() if week < seam}
    theirs_books = {week: value for week, value in theirs_books.items() if week < seam}
    report["weeks"] = [len(mine_books), len(theirs_books)]
    report["books_identical"] = mine_books == theirs_books
    if not report["books_identical"]:
        week = next(
            (
                week
                for week in sorted(set(mine_books) | set(theirs_books))
                if mine_books.get(week) != theirs_books.get(week)
            ),
            None,
        )
        left, right = mine_books.get(week), theirs_books.get(week)
        report["books_detail"] = (
            f"first differing week {week}: paper {left!r} qualified {right!r}"
            if week is not None
            else "week sets differ"
        )

    mine_fills = [row for row in fill_rows(run.simulation.fills) if pd.Timestamp(row[0]) < seam]
    theirs_fills = [row for row in fill_rows(fills_frame) if pd.Timestamp(row[0]) < seam]
    report["fills_rows"] = [len(mine_fills), len(theirs_fills)]
    report["fills_identical"] = mine_fills == theirs_fills
    if not report["fills_identical"]:
        difference = next(
            (
                index
                for index in range(min(len(mine_fills), len(theirs_fills)))
                if mine_fills[index] != theirs_fills[index]
            ),
            None,
        )
        report["fills_detail"] = (
            f"first differing fill {difference}: paper {mine_fills[difference]!r} qualified {theirs_fills[difference]!r}"
            if difference is not None
            else f"lengths {len(mine_fills)} vs {len(theirs_fills)}"
        )

    report["passed"] = bool(
        report["checkpoint_identical"]
        and report["equity_identical"]
        and report["books_identical"]
        and report["fills_identical"]
    )
    return report


def forward_summary(run, seam: pd.Timestamp, decisions: int) -> dict:
    """The forward (post-seam) account summary, labelled separately from historical evidence."""

    equity = normalize_frame(run.simulation.hourly_equity, "equity")
    times = pd.to_datetime(equity["time"], utc=True)
    tail = equity[times > seam]
    hours = int(len(tail))
    if hours == 0:
        return dict(hours=0, decisions=0, fills=0, note="no observed hour after the seam yet")
    start_value = float(equity[times <= seam]["equity"].iloc[-1])
    end_value = float(tail["equity"].iloc[-1])
    fills = normalize_frame(run.simulation.fills, None)
    fill_times = pd.to_datetime(fills["time"], utc=True) if len(fills) else None
    tail_fills = int((fill_times > seam).sum()) if fill_times is not None else 0
    end_stamp = tail["time"].iloc[-1]
    return dict(
        hours=hours,
        start=seam.isoformat(),
        end=end_stamp.isoformat() if hasattr(end_stamp, "isoformat") else str(end_stamp),
        equity_start=start_value,
        equity_end=end_value,
        net_return=end_value / start_value - 1.0,
        decisions=decisions,
        fills=tail_fills,
    )


def replay(
    source,
    store,
    *,
    worker,
    origin: pd.Timestamp,
    end: pd.Timestamp,
    training_start: pd.Timestamp,
    warmup_start: pd.Timestamp,
    horizon_days: int,
    refit_weeks: int,
    cost_multiplier: float,
    config,
    checkpoint_times,
    policy,
    failure_root: Path | None = None,
):
    """Replay the judged book from the original freeze and continue to ``end``.

    The single continuation entry point: ``run_coupled`` with ``state=None`` (it refuses any learned
    state reset), so the prefix is reconstructed deterministically and only the increment is new.
    """

    return run_coupled(
        source,
        store,
        start=origin,
        end=end,
        worker=worker,
        cost_multiplier=cost_multiplier,
        training_start=training_start,
        warmup_start=warmup_start,
        horizon_days=horizon_days,
        refit_weeks=refit_weeks,
        config=config,
        checkpoint_times=checkpoint_times,
        failure_root=failure_root,
        policy=policy,
    )