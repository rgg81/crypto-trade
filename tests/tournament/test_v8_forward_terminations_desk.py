"""R-FORWARD-TERMINATION end to end (Task 35's data half meets Task 34's desk half).

Task 34's desk tests write their forward ``terminations`` rows through the fixture's emulation
(``forward_hours._terminations_segment``). Here the same world -- Task 34's fixtures, CLI helpers
and oracles, imported from ``test_v8_desk_forward`` -- runs on a forward store whose terminations
segment was written by Task 35's real stage: ``append_terminations.stage_terminations`` on a
``ForwardWriter``, run after every daily append as the live append runs it, with that run's own
time and an exchangeInfo, and committed through the real ``forward_store.check_segment``. The rule
decides which lives end, and when; the desk then closes what it holds.

**Why the bars still come from the fixture's appender, not ``append_live``** (T-3): ``append_live``
reads Binance through the proxy, and Task 34's world is a fixture generation with no API behind it.
Serving it would need a proxy emulation that reproduces the generation's rows exactly -- its 1h OI
buckets from ``openInterestHist``'s 5-minute readings through ``aggregate_1h``, its funding marks,
its contracts as exchangeInfo -- or the desk's decisions (and Task 34's oracles on the frozen
generation) would drift. So ``forward_hours._append`` copies the rows (the two symbols' rows after
their last real bar left empty, and no terminations row of its own), and only the terminations
stage is the live append's own. Its ``available_time`` is the run's own time (the daily append's
end), and its exchangeInfo lists every contract of the store as TRADING but the two that left.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from tests.fixtures.top40v8 import forward_hours as fh
from tests.tournament.test_v8_desk_forward import (  # noqa: F401 (probe, world: Task 34's fixtures)
    DAY,
    ENDED_AT,
    FIRST,
    HOUR,
    MINUTE,
    MONDAY2,
    _opened,
    _worst,
    job,
    ledger,
    probe,
    step,
    world,
)

from crypto_trade.tournament.v8.desk import forward_store, paper
from crypto_trade.tournament.v8.desk.append_terminations import stage_terminations
from crypto_trade.tournament.v8.desk.common import Recorder
from crypto_trade.tournament.v8.desk.forward_store import ForwardWriter
from crypto_trade.tournament.v8.lifecycle import notices_from_frame
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import mondays

NEVER = pd.Timestamp("2100-01-01", tz="UTC")  # the fixture blanks the rows, writes no row
# The first daily run whose horizon completes the gap: the first day boundary at or after the end
# of the last real bar plus termination_gap_days (Task 34's emulation chose ENDED_KNOWN instead).
KNOWN = (ENDED_AT + HOUR + pd.Timedelta(days=POLICY.lifecycle.termination_gap_days)).ceil("D")


def _exchange_info(writer: ForwardWriter, gone: set[str]) -> dict[str, dict]:
    """exchangeInfo as the exchange would show it: every contract of the store TRADING with its
    own onboardDate, but the ones that left (delisted without a notice)."""

    contracts = writer.table("contracts")
    return {
        str(symbol): {
            "symbol": str(symbol),
            "status": "TRADING",
            "onboardDate": int(pd.Timestamp(onboard).value // 1_000_000),
        }
        for symbol, onboard in zip(contracts["symbol"], contracts["onboard_time"], strict=True)
        if str(symbol) not in gone
    }


def _terminate(fwd: Path, *, gone: set[str]) -> pd.DataFrame | None:
    """The live append's terminations stage after one run, at that run's own time (the store's
    end): a commit of the rows it finds, if any."""

    with forward_store.locked(fwd):
        writer = ForwardWriter(fwd)
        record = Recorder(known=frozenset(), say=lambda line: None)
        writer.prepare(rows=writer.rows, oi_rows=writer.oi_rows, symbols=[])
        staged = stage_terminations(
            writer,
            record,
            rows=writer.rows,
            notices=notices_from_frame(writer.table("notices")),
            index=_exchange_info(writer, gone),
            at=writer.end,
        )
        if staged.table is None:
            assert record.alerts == []
            return None
        writer.replace_table("terminations", staged.table)
        writer.commit(
            funding_end=writer.funding_end,
            membership_through=writer.membership_through,
            segment={"terminations": staged.rows},
            meta={"terminations": "append_terminations.stage_terminations"},
            at=writer.end,
        )
        assert {a.alert for a in record.alerts} == {"TERMINATION-WITHOUT-NOTICE"}
        return staged.rows


def _task34(request: pytest.FixtureRequest) -> tuple[fh.DeskWorld, dict]:
    """Task 34's module fixtures (``world``, ``probe``), imported above."""

    return request.getfixturevalue("world"), request.getfixturevalue("probe")


@pytest.fixture(scope="module")
def real_ended(request, tmp_path_factory) -> tuple[Path, pd.DataFrame]:
    """Task 34's ``ended_store``, but with the terminations rows written by the real stage, run
    after every daily append: the first run whose horizon completes the gap writes them."""

    desk_world, facts = _task34(request)
    root = tmp_path_factory.mktemp("real-ended")
    base = fh.base_generation(root, fh.CUT)
    fwd = root / "forward"
    forward_store.seed(base, fwd, now=CausalStore.open(base, verify=False).end)
    full = CausalStore.open(desk_world.full, verify=False)
    gone = {facts["ended"], facts["unheld"][0]}
    silent = tuple(fh.ForwardTermination(symbol, ENDED_AT, NEVER) for symbol in sorted(gone))
    end = CausalStore.open(fwd, kind="forward", verify=False).end
    written = []
    while end < fh.THROUGH:
        end = min(end + DAY, fh.THROUGH)
        fh._append(fwd, full, end, (), silent)
        rows = _terminate(fwd, gone=gone)
        if rows is not None:
            written.append(rows)
    assert len(written) == 1  # one run writes them; every later run finds them written
    return fwd, written[0]


def test_the_real_stage_writes_what_the_emulation_wrote(request, real_ended) -> None:
    _, facts = _task34(request)
    _, rows = real_ended
    assert list(rows.columns) == ["symbol", "last_real_bar", "available_time"]
    assert sorted(rows["symbol"]) == sorted([facts["ended"], facts["unheld"][0]])
    assert (rows["last_real_bar"] == ENDED_AT).all()
    assert (rows["available_time"] == KNOWN).all()  # the run that completed the gap


def test_a_desk_closes_a_real_forward_termination_at_the_worst_price_of_its_last_7_days(
    request, real_ended, tmp_path
) -> None:
    """Task 34's ``test_a_forward_termination_closes_at_the_worst_price_of_its_last_7_days``, on
    the real segment: adopted at its availability, executed by rule 3d at the first unpublished
    hour, at the worst adverse traded price over ``[max(held since, L - 7d), L]``."""

    desk_world, facts = _task34(request)
    store, _ = real_ended
    symbol = facts["ended"]
    desk = desk_world.deploy(tmp_path / "desk", store=store)
    assert step(desk_world, desk, FIRST, store=store) == 0
    for monday in mondays(MONDAY2, KNOWN):
        decided = job(desk_world, "decide", desk, monday + 2 * HOUR + 5 * MINUTE, store=store)
        assert decided.returncode in (0, 4), decided.stderr
    waited = job(desk_world, "tick", desk, KNOWN - HOUR, store=store)
    assert waited.returncode in (0, 4), waited.stderr
    assert ledger(desk, "terminations").empty  # not available yet
    state = paper.open_desk(desk).checkpoint().engine_states()["m1"]
    assert symbol in state.holdings
    held_since, quantity = state.holdings[symbol].held_since, state.holdings[symbol].quantity
    adopted = job(desk_world, "tick", desk, KNOWN + 4 * HOUR + 5 * MINUTE, store=store)
    assert adopted.returncode == 4, adopted.stderr  # SETTLEMENT_WITHOUT_NOTICE
    terminations = ledger(desk, "terminations").set_index("symbol")
    row = terminations.loc[symbol]
    assert row["exec_time"] == KNOWN and row["available_at"] == KNOWN
    assert facts["unheld"][0] in terminations.index  # recorded, nothing to close
    fills = ledger(desk, "fills")
    closed = fills[(fills["symbol"] == symbol) & (fills["reason"] == "no_notice")]
    assert len(closed) == 1 and closed["time"].iloc[0] == row["exec_time"]
    assert held_since == _opened(desk, symbol, ENDED_AT)
    anchor = max(held_since, ENDED_AT - 7 * DAY)
    assert closed["price"].iloc[0] == _worst(store, symbol, quantity, anchor, ENDED_AT)
    checked = job(desk_world, "parity", desk, KNOWN + 5 * HOUR, store=store)
    assert checked.returncode == 0, checked.stdout + checked.stderr
