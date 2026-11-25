"""Task 7: delisting notices, terminations, the reconciliation gate and the pending set.

Every case is synthetic, but each copies a real one found in the 2020-2026 data:

- AKRO 2022-05: a two-symbol notice whose settlement for one symbol a later notice moved;
- OMG 2024-12: two revisions in a row;
- BLZ 2022-08: a delisting "postponed until further notice", then a real one 2.3 years later;
- MINA 2023-02: a "settlement" notice for what was a trading suspension that resumed;
- BNX, ICP, CTK, ...: tickers that came back as new contracts after a settlement;
- the spot-delisting articles that name tokens without a USD-M perpetual (PDA, VIB).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import httpx
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import classification, datasets, lifecycle, snapshot
from crypto_trade.tournament.v8.bars import clip
from crypto_trade.tournament.v8.lifecycle import (
    AdjudicationError,
    LifecycleInputs,
    Notice,
    NoticeError,
    UnreconciledTerminationError,
    adopt_snapshot,
    build_lifecycle,
    build_lives,
    canonical_notices,
    check_adjudications,
    current_life,
    exit_time,
    fetch_archive_symbols,
    fetch_exchange_info,
    life_name,
    life_settlements,
    life_ticker,
    lifecycle_command,
    lives_of,
    load_adjudications,
    load_notices,
    merge_lives,
    newest_snapshot,
    no_notice_terminations,
    notices_from_frame,
    notices_without_termination,
    pending_at,
    plain_settlements,
    read_settlements,
    reconcile,
    screen_notices,
    settlement_intervals,
    split_lives,
    store_snapshot,
    stored_snapshots,
    terminations,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.snapshot import validate_table

REPO = Path(__file__).resolve().parents[2]
HOUR = pd.Timedelta(hours=1)
PLACEHOLDER = POLICY.lifecycle.perpetual_delivery_placeholder_ms


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def _ms(text: str) -> int:
    return int(utc(text).value // 1_000_000)


# --- builders -------------------------------------------------------------------------------------


def nrow(
    code: str,
    symbol: str,
    announced: str,
    settlement: str | None,
    *,
    kind: str = "delist",
    title: str | None = None,
) -> dict:
    return {
        "notice_id": code,
        "symbol": symbol,
        "kind": kind,
        "announced_at": utc(announced),
        "settlement_at": None if settlement is None else utc(settlement),
        "source": "cms",
        "title": title or f"Binance Futures Will Delist USDⓈ-M {symbol} Perpetual Contract",
        "url": f"https://www.binance.com/en/support/announcement/detail/{code}",
        "raw_sha256": hashlib.sha256(code.encode()).hexdigest(),
    }


def parsed(*rows: dict) -> pd.DataFrame:
    spec = datasets.SPECS["notices"]
    frame = pd.DataFrame(list(rows), columns=[column for column, _ in spec.columns])
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(datasets.TIMESTAMP)
        else:
            frame[column] = frame[column].astype("str")
    frame = frame.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
    return datasets.validate_frame("notices", frame)


def trading(symbol: str, first: str, last: str, *, volume: float = 1.0) -> pd.DataFrame:
    """Hourly bars of ``symbol`` from ``first`` to ``last`` inclusive, each with ``volume``."""

    stamps = pd.date_range(utc(first), utc(last), freq="h", unit="us")
    return pd.DataFrame({"symbol": symbol, "open_time": stamps, "volume": volume})


def bars(*parts: pd.DataFrame) -> pd.DataFrame:
    """Canonical ``bars_1h`` from ``trading`` parts: flat prices, one trade per traded bar."""

    frame = pd.concat(parts, ignore_index=True)
    frame = frame.sort_values(["symbol", "open_time"], kind="stable").reset_index(drop=True)
    traded = frame["volume"].to_numpy() > 0
    out = pd.DataFrame(
        {
            "open_time": frame["open_time"].astype(datasets.TIMESTAMP),
            "symbol": frame["symbol"].astype("str"),
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": frame["volume"].astype("float64"),
            "quote_volume": frame["volume"].astype("float64"),
            "trades": traded.astype("int64"),
            "taker_buy_volume": 0.0,
            "taker_buy_quote_volume": 0.0,
            "source": "monthly",
        }
    )
    out["source"] = out["source"].astype("str")
    return datasets.validate_frame("bars_1h", out)


def contract(
    symbol: str,
    *,
    status: str = "TRADING",
    delivery: str | None = None,
    onboard: str = "2020-01-01",
) -> dict:
    return {
        "symbol": symbol,
        "pair": symbol,
        "baseAsset": symbol.removesuffix("USDT"),
        "quoteAsset": "USDT",
        "marginAsset": "USDT",
        "contractType": "PERPETUAL",
        "underlyingType": "COIN",
        "underlyingSubType": ["Layer-1"],
        "status": status,
        "onboardDate": _ms(onboard),
        "deliveryDate": PLACEHOLDER if delivery is None else _ms(delivery),
    }


def exchange_info(*entries: dict) -> dict:
    return {"symbols": list(entries)}


def adjudication(**fields: object) -> dict:
    return {"evidence": "checked by hand against the bars and the notice archive", **fields}


# --- exit time ------------------------------------------------------------------------------------


def test_exit_time_adds_the_delisting_latency():
    notice = Notice(
        notice_id="abc",
        symbol="XUSDT",
        kind="delist",
        announced_at=utc("2024-05-06 10:26:13"),
        settlement_at=utc("2024-05-13 09:00"),
        source="cms",
        title="t",
        url="u",
        raw_sha256="0" * 64,
    )
    assert POLICY.lifecycle.delisting_latency_minutes == 5
    assert exit_time(notice) == utc("2024-05-06 10:31:13")
    assert exit_time(notice).unit == "us"


def test_a_notice_refuses_naive_or_non_microsecond_times():
    with pytest.raises(ValueError, match="announced_at"):
        Notice("a", "XUSDT", "delist", pd.Timestamp("2024-01-01"), None, "cms", "t", "u", "0")
    with pytest.raises(ValueError, match="settlement_at"):
        Notice(
            "a",
            "XUSDT",
            "delist",
            utc("2024-01-01"),
            pd.Timestamp("2024-01-02", tz="UTC").as_unit("ns"),
            "cms",
            "t",
            "u",
            "0",
        )


# --- Review Focus 4 -------------------------------------------------------------------------------


def test_multi_symbol_revision_relisting():
    """Notice A names X and Y, both settling at T1; a later revision B moves X to T2. The
    pending set reads the latest revision visible at t, X terminates at T2 and comes back as a
    new contract, and the relisted X is not pending."""

    a0, t1 = "2024-03-01 08:00:05", "2024-03-08 09:00"
    b0, t2 = "2024-03-05 10:00:00", "2024-03-15 09:00"
    notices = load_notices(
        parsed(
            nrow("aaaa", "XUSDT", a0, t1),
            nrow("aaaa", "YUSDT", a0, t1),
            nrow("bbbb", "XUSDT", b0, t2, title="Delisting of USDⓈ-M XUSDT Postponed"),
        ),
        [],
    )

    assert pending_at(notices, utc(a0)) == frozenset()  # visible only once announced_at < t
    assert pending_at(notices, utc(a0) + pd.Timedelta(microseconds=1)) == {"XUSDT", "YUSDT"}
    assert pending_at(notices, utc("2024-03-04")) == {"XUSDT", "YUSDT"}  # the Monday between
    assert pending_at(notices, utc("2024-03-06")) == {"XUSDT", "YUSDT"}
    assert pending_at(notices, utc(t1)) == {"XUSDT"}  # Y settled at T1; X now settles at T2
    assert pending_at(notices, utc("2024-03-11")) == {"XUSDT"}  # the Monday after T1
    assert pending_at(notices, utc(t2)) == frozenset()
    assert pending_at(notices, utc("2024-03-18")) == frozenset()

    # X stops at T2 and is relisted as a new contract on 2024-04-10 10:00; Y stops at T1.
    market = bars(
        trading("XUSDT", "2024-02-01", "2024-03-15 08:00"),
        trading("XUSDT", "2024-03-15 09:00", "2024-03-20 23:00", volume=0.0),  # dead feed
        trading("XUSDT", "2024-04-10 10:00", "2024-05-31 23:00"),
        trading("YUSDT", "2024-02-01", "2024-03-08 08:00"),
        trading("ZUSDT", "2024-02-01", "2024-05-31 23:00"),
    )
    info = exchange_info(
        contract("XUSDT", onboard="2024-04-10 09:45"),
        contract("YUSDT", status="SETTLING", delivery=t1),
        contract("ZUSDT"),
    )
    terms = terminations(market, info)
    assert terms[["symbol", "last_real_bar", "resumed_at"]].to_dict("records") == [
        {
            "symbol": "XUSDT",
            "last_real_bar": utc("2024-03-15 08:00"),
            "resumed_at": utc("2024-04-10 10:00"),
        },
        {"symbol": "YUSDT", "last_real_bar": utc("2024-03-08 08:00"), "resumed_at": pd.NaT},
    ]
    report = reconcile(notices, terms, {"XUSDT", "YUSDT", "ZUSDT"}, [])
    matched = report.matched.set_index("symbol")["notice_id"].to_dict()
    assert matched == {"XUSDT": "bbbb", "YUSDT": "aaaa"}  # X matches the revision in force
    assert settlement_intervals(terms, notices, []) == {
        "XUSDT": [(utc(t2), utc("2024-04-10 10:00"))],
        "YUSDT": [(utc(t1), None)],
    }
    # After its new onboard the relisted X is eligible again: nothing keeps it pending.
    assert pending_at(notices, utc("2024-04-15")) == frozenset()
    assert pending_at(notices, utc("2024-06-03")) == frozenset()

    # A fresh notice for the new X makes it pending again, until its own settlement only.
    renewed = (
        *notices,
        *load_notices(parsed(nrow("cccc", "XUSDT", "2024-05-20", "2024-05-27 09:00")), []),
    )
    assert pending_at(renewed, utc("2024-05-27")) == {"XUSDT"}
    assert pending_at(renewed, utc("2024-06-03")) == frozenset()


def test_a_revision_can_also_bring_a_settlement_forward():
    notices = load_notices(
        parsed(
            nrow("aaaa", "XUSDT", "2024-03-01", "2024-03-20 09:00"),
            nrow("aaaa", "YUSDT", "2024-03-01", "2024-03-20 09:00"),
            nrow("bbbb", "XUSDT", "2024-03-05", "2024-03-08 09:00"),
        ),
        [],
    )
    assert pending_at(notices, utc("2024-03-11")) == {"YUSDT"}


def test_two_notices_announced_together_keep_the_later_settlement():
    notices = load_notices(
        parsed(
            nrow("aaaa", "XUSDT", "2024-03-01 08:00", "2024-03-08 09:00"),
            nrow("bbbb", "XUSDT", "2024-03-01 08:00", "2024-03-15 09:00"),
        ),
        [],
    )
    assert pending_at(notices, utc("2024-03-11")) == {"XUSDT"}


def test_a_notice_without_a_settlement_time_keeps_its_symbol_pending():
    # Only a notice built elsewhere can lack a date (screen_notices sets dateless ones aside).
    undated = Notice("abc", "XUSDT", "delist", utc("2024-03-01"), None, "cms", "t", "u", "0" * 64)
    assert pending_at((undated,), utc("2025-01-06")) == {"XUSDT"}
    assert pending_at((undated,), utc("2024-03-01")) == frozenset()


# --- BLZ: a delisting postponed until further notice ---------------------------------------------


def blz() -> pd.DataFrame:
    return parsed(
        nrow("b312", "BLZUSDT", "2022-08-17 09:55:27", "2022-08-25 09:00"),
        nrow(
            "ebe0",
            "BLZUSDT",
            "2022-08-25 03:25:00",
            None,
            title="Delisting of USDT-Margined BLZ Perpetual Contract Postponed",
        ),
        nrow("b140", "BLZUSDT", "2024-12-18 08:01:12", "2024-12-23 09:00"),
    )


def test_a_dateless_postponement_never_keeps_a_symbol_pending():
    screen = screen_notices(blz(), [])
    assert [notice.notice_id for notice in screen.notices] == ["b140", "b312"]
    assert screen.dropped[["notice_id", "reason"]].to_dict("records") == [
        {"notice_id": "ebe0", "reason": "postponed"}
    ]
    assert [notice.notice_id for notice in screen.postponements] == ["ebe0"]

    notices = screen.notices
    assert pending_at(notices, utc("2022-08-22")) == {"BLZUSDT"}  # announced, not yet postponed
    assert pending_at(notices, utc("2022-08-29")) == frozenset()  # not pending for 2.3 years
    assert pending_at(notices, utc("2023-06-05")) == frozenset()
    assert pending_at(notices, utc("2024-12-16")) == frozenset()
    assert pending_at(notices, utc("2024-12-23")) == {"BLZUSDT"}  # the real delisting
    assert pending_at(notices, utc("2024-12-30")) == frozenset()

    # The 2022 notice's settlement passed and BLZ kept trading: the postponement explains it.
    market = bars(trading("BLZUSDT", "2022-07-01", "2024-12-23 08:00"))
    terms = terminations(
        market,
        exchange_info(contract("BLZUSDT", status="SETTLING", delivery="2024-12-23 09:00")),
        horizon=utc("2025-01-06"),
    )
    reverse = notices_without_termination(
        notices, terms, market, adjudications=[], postponements=screen.postponements
    )
    assert reverse[["notice_id", "explanation"]].to_dict("records") == [
        {"notice_id": "b312", "explanation": "postponed"}
    ]


def test_a_dateless_notice_that_is_not_a_postponement_is_refused():
    frame = parsed(nrow("dddd", "XUSDT", "2024-01-01", None, title="Binance Futures Will Delist X"))
    with pytest.raises(NoticeError, match="dddd"):
        load_notices(frame, [])


# --- MINA: a "settlement" that was a suspension ---------------------------------------------------


def test_a_suspension_that_resumed_is_neither_a_termination_nor_pending():
    frame = parsed(
        nrow(
            "303a",
            "MINAUSDT",
            "2023-02-06 03:26:23",
            "2023-02-06 03:30",
            kind="settlement",
            title="Binance Futures to Suspend Trading on USDT-Margined MINA Perpetual Contract",
        )
    )
    notices = load_notices(frame, [])
    assert [notice.notice_id for notice in notices] == ["303a"]  # an announcement, as made
    market = bars(
        trading("MINAUSDT", "2023-02-03 07:00", "2023-02-06 03:00"),
        trading("MINAUSDT", "2023-02-07 11:00", "2023-03-31 23:00"),
    )
    info = exchange_info(contract("MINAUSDT", onboard="2023-02-03 07:00"))

    terms = terminations(market, info)
    assert terms.empty  # a 32-hour halt is no termination
    assert pending_at(notices, utc("2023-02-06 03:28")) == {"MINAUSDT"}
    assert pending_at(notices, utc("2023-02-06 03:30")) == frozenset()
    assert pending_at(notices, utc("2023-02-13")) == frozenset()  # not a permanent pending
    assert settlement_intervals(terms, notices, []) == {}  # nothing to clip

    # The reverse check flags a settlement that passed while the contract kept trading ...
    reverse = notices_without_termination(notices, terms, market, adjudications=[])
    assert reverse["explanation"].tolist() == ["unexplained"]
    # ... until an adjudication says it terminated nothing.
    ruling = [adjudication(symbol="MINAUSDT", notice_id="303a", decision="not_a_termination")]
    reverse = notices_without_termination(notices, terms, market, adjudications=ruling)
    assert reverse["explanation"].tolist() == ["adjudicated"]
    assert reconcile(notices, terms, {"MINAUSDT"}, ruling).unmatched.empty


def test_a_notice_on_a_contract_that_was_not_trading_needs_no_termination():
    # MINA in the archives: the suspended contract's bars moved to MINAUSDTSETTLED, so the
    # MINAUSDT series starts after the notice. SXP 2026: a token whose perpetual was long gone.
    frame = parsed(
        nrow("303a", "MINAUSDT", "2023-02-06 03:26:23", "2023-02-06 03:30", kind="settlement"),
        nrow("746a", "SXPUSDT", "2025-12-01 08:14", "2025-12-05 09:00"),
        nrow("ddac", "SXPUSDT", "2026-03-18 09:00", "2026-03-24 09:00"),
    )
    notices = load_notices(frame, [])
    market = bars(
        trading("MINAUSDT", "2023-02-07 11:00", "2026-04-30 23:00"),
        trading("SXPUSDT", "2025-06-01", "2025-12-05 08:00"),
        trading("SXPUSDT", "2025-12-05 09:00", "2026-04-30 23:00", volume=0.0),
    )
    terms = terminations(market, exchange_info(contract("MINAUSDT")))
    assert terms[["symbol", "reason"]].to_dict("records") == [
        {"symbol": "SXPUSDT", "reason": "gap"}
    ]
    reverse = notices_without_termination(notices, terms, market, adjudications=[])
    assert reverse.set_index("notice_id")["explanation"].to_dict() == {
        "303a": "no_contract",
        "ddac": "no_contract",
    }


def test_superseded_revisions_need_no_termination():
    notices = load_notices(
        parsed(
            nrow("27ea", "OMGUSDT", "2024-12-06 03:00", "2024-12-16 09:00"),
            nrow("eeda", "OMGUSDT", "2024-12-14 13:53", "2024-12-30 09:00"),
            nrow("1e43", "OMGUSDT", "2024-12-20 07:00", "2025-01-31 09:00"),
        ),
        [],
    )
    market = bars(trading("OMGUSDT", "2024-11-01", "2025-01-31 08:00"))
    terms = terminations(market, exchange_info(), horizon=utc("2025-03-01"))
    assert reconcile(notices, terms, {"OMGUSDT"}, []).matched["notice_id"].tolist() == ["1e43"]
    reverse = notices_without_termination(notices, terms, market, adjudications=[])
    assert reverse.set_index("notice_id")["explanation"].to_dict() == {
        "27ea": "superseded",
        "eeda": "superseded",
    }


def test_the_reverse_check_waits_until_a_termination_could_be_seen():
    notices = load_notices(parsed(nrow("aaaa", "XUSDT", "2024-03-01", "2024-03-08 09:00")), [])
    market = bars(trading("XUSDT", "2024-02-01", "2024-03-12 23:00"))  # horizon 03-13 00:00
    reverse = notices_without_termination(
        notices, terminations(market, exchange_info(contract("XUSDT"))), market, adjudications=[]
    )
    assert reverse.empty  # the gap rule cannot confirm anything yet


# --- terminations ---------------------------------------------------------------------------------


def test_terminations_detects_gaps_delivery_dates_statuses_and_absences():
    horizon = "2024-06-30 23:00"
    market = bars(
        # A: an 8-day silence mid-life, then trading again (a relisting).
        trading("AUSDT", "2024-01-01", "2024-03-01 08:00"),
        trading("AUSDT", "2024-03-09 09:00", horizon),
        # B: stops 10 days before the horizon.
        trading("BUSDT", "2024-01-01", "2024-06-20 08:00"),
        # C: stops 2 days before the horizon, settled per exchangeInfo.
        trading("CUSDT", "2024-01-01", "2024-06-29 08:00"),
        # D: stops 2 days before the horizon, status SETTLING, placeholder delivery.
        trading("DUSDT", "2024-01-01", "2024-06-29 08:00"),
        # E: stops a day before the horizon, gone from exchangeInfo.
        trading("EUSDT", "2024-01-01", "2024-06-30 00:00"),
        # F: trading, with a delisting scheduled after the horizon: not terminated yet.
        trading("FUSDT", "2024-01-01", horizon),
        # G: a 6-day halt, then trading: no termination.
        trading("GUSDT", "2024-01-01", "2024-04-01 00:00"),
        trading("GUSDT", "2024-04-07 00:00", horizon),
        # H: a dead feed (zero volume) is not trading.
        trading("HUSDT", "2024-01-01", "2024-06-01 00:00"),
        trading("HUSDT", "2024-06-01 01:00", horizon, volume=0.0),
    )
    info = exchange_info(
        contract("AUSDT"),
        contract("BUSDT"),
        contract("CUSDT", status="SETTLING", delivery="2024-06-29 09:00"),
        contract("DUSDT", status="SETTLING"),
        contract("FUSDT", delivery="2024-07-05 09:00"),
        contract("GUSDT"),
        contract("HUSDT"),
    )
    terms = terminations(market, info)
    assert list(terms.columns) == ["symbol", "last_real_bar", "reason", "resumed_at"]
    got = {
        (row.symbol, row.last_real_bar, row.reason, row.resumed_at)
        for row in terms.itertuples(index=False)
    }
    assert got == {
        ("AUSDT", utc("2024-03-01 08:00"), "gap", utc("2024-03-09 09:00")),
        ("BUSDT", utc("2024-06-20 08:00"), "gap", pd.NaT),
        ("CUSDT", utc("2024-06-29 08:00"), "delivery_date", pd.NaT),
        ("DUSDT", utc("2024-06-29 08:00"), "status", pd.NaT),
        ("EUSDT", utc("2024-06-30 00:00"), "absent", pd.NaT),
        ("HUSDT", utc("2024-06-01 00:00"), "gap", pd.NaT),
    }
    # Sorted by symbol, then last real bar.
    assert terms["symbol"].tolist() == sorted(terms["symbol"].tolist())


def test_the_reconciliation_thresholds_live_in_the_policy():
    # R-LIFECYCLE-CONSTANTS: one source for the gap and the tolerance. The IS mount keeps a
    # no-notice termination once the same gap has passed (R-MOUNT-TERMINATIONS).
    assert POLICY.lifecycle.termination_gap_days == 7
    assert POLICY.lifecycle.match_tolerance_hours == 2
    assert lifecycle.TERMINATION_GAP_DAYS == POLICY.lifecycle.termination_gap_days
    assert lifecycle.MATCH_TOLERANCE == pd.Timedelta(hours=POLICY.lifecycle.match_tolerance_hours)


@pytest.mark.parametrize("status", ["SETTLING", "DELIVERED"])
def test_later_exchange_status_does_not_move_a_future_settlement_before_the_horizon(status):
    market = bars(trading("XUSDT", "2024-06-01", "2024-06-30 23:00"))
    info = exchange_info(contract("XUSDT", status=status, delivery="2024-07-05 09:00"))
    assert terminations(market, info).empty
    # An actual long silence remains a termination even before that scheduled date.
    short = bars(trading("XUSDT", "2024-06-01", "2024-06-20 23:00"))
    found = terminations(short, info, horizon=utc("2024-07-01"))
    assert found["reason"].tolist() == ["gap"]
    # Once the known date has passed, the delivery signal is preserved.
    found = terminations(market, info, horizon=utc("2024-07-06"))
    assert found["reason"].tolist() == ["delivery_date"]


@pytest.mark.parametrize("entry", [None, "SETTLING", "DELIVERED"])
def test_a_life_still_trading_at_the_horizon_is_not_ended_by_a_later_snapshot(entry):
    market = bars(trading("XUSDT", "2024-06-01", "2024-06-30 23:00"))
    info = exchange_info() if entry is None else exchange_info(contract("XUSDT", status=entry))
    assert terminations(market, info).empty
    assert terminations(market, info, horizon=utc("2024-07-01")).empty
    # A dated settlement in the final hourly bar remains observed evidence.
    dated = exchange_info(contract("XUSDT", status="SETTLING", delivery="2024-06-30 23:30"))
    assert terminations(market, dated)["reason"].tolist() == ["delivery_date"]
    assert snapshot.TERMINATION_GAP_DAYS == POLICY.lifecycle.termination_gap_days
    for module in (lifecycle, snapshot):  # read from POLICY, never written as a number
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        values = [
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(getattr(target, "id", "") == "TERMINATION_GAP_DAYS" for target in node.targets)
        ]
        assert len(values) == 1 and not isinstance(values[0], ast.Constant), module.__name__


def test_a_gap_is_measured_from_the_end_of_the_last_real_bar():
    # Silence = next open - (last open + 1h): 7 days exactly is a gap, one hour less is not.
    market = bars(
        trading("XUSDT", "2024-01-01", "2024-01-10 00:00"),
        trading("XUSDT", "2024-01-17 01:00", "2024-03-01"),
        trading("YUSDT", "2024-01-01", "2024-01-10 00:00"),
        trading("YUSDT", "2024-01-17 00:00", "2024-03-01"),
    )
    info = exchange_info(contract("XUSDT"), contract("YUSDT"))
    terms = terminations(market, info, gap_days=7)
    assert terms["symbol"].tolist() == ["XUSDT"]
    # The same at the horizon: a last bar opening 7 days + 1h before it ends 7 days before it.
    market = bars(
        trading("XUSDT", "2024-01-01", "2024-02-22 23:00"),
        trading("YUSDT", "2024-01-01", "2024-02-23 00:00"),
    )
    terms = terminations(market, info, gap_days=7, horizon=utc("2024-03-01"))
    assert terms["symbol"].tolist() == ["XUSDT"]


def test_terminations_takes_only_traded_hours_and_rejects_naive_times():
    frame = pd.DataFrame(
        {"symbol": ["XUSDT"], "open_time": [pd.Timestamp("2024-01-01")], "volume": [1.0]}
    )
    with pytest.raises(ValueError, match="UTC"):
        terminations(frame, exchange_info())


# --- reconcile ------------------------------------------------------------------------------------


def akro() -> tuple[tuple[Notice, ...], pd.DataFrame]:
    notices = load_notices(
        parsed(
            nrow("d1cb", "AKROUSDT", "2022-05-18 10:59", "2022-05-26 09:00"),
            nrow("d1cb", "DODOUSDT", "2022-05-18 10:59", "2022-05-27 09:00"),
            nrow("1850", "AKROUSDT", "2022-05-26 08:58", "2022-05-27 07:00"),
        ),
        [],
    )
    market = bars(
        trading("AKROUSDT", "2022-04-01", "2022-05-27 06:00"),
        trading("DODOUSDT", "2022-04-01", "2022-05-27 08:00"),
    )
    return notices, terminations(market, exchange_info(), horizon=utc("2022-07-01"))


def test_reconcile_matches_the_revision_in_force():
    notices, terms = akro()
    report = reconcile(notices, terms, {"AKROUSDT", "DODOUSDT"}, [])
    assert report.unmatched.empty
    assert report.matched[["symbol", "notice_id", "decision"]].to_dict("records") == [
        {"symbol": "AKROUSDT", "notice_id": "1850", "decision": "notice"},
        {"symbol": "DODOUSDT", "notice_id": "d1cb", "decision": "notice"},
    ]


def test_a_superseded_revision_does_not_explain_a_termination():
    # AKRO stopped at the original time although the revision in force moved it: unexplained.
    notices, _ = akro()
    market = bars(trading("AKROUSDT", "2022-04-01", "2022-05-26 08:00"))
    terms = terminations(market, exchange_info(), horizon=utc("2022-07-01"))
    with pytest.raises(UnreconciledTerminationError) as caught:
        reconcile(notices, terms, {"AKROUSDT"}, [])
    assert caught.value.report.unmatched["symbol"].tolist() == ["AKROUSDT"]


@pytest.mark.parametrize(
    ("settlement", "matches"),
    [
        ("2024-05-01 09:00", True),  # last real bar 08:00 ends at 09:00
        ("2024-05-01 11:00", True),  # 2 h after the end of the last real bar
        ("2024-05-01 07:00", True),  # 2 h before it
        ("2024-05-01 11:00:00.000001", False),
        ("2024-05-01 06:59:59.999999", False),
    ],
)
def test_a_match_needs_the_settlement_within_two_hours_of_the_last_real_bar_end(
    settlement: str, matches: bool
):
    notices = load_notices(parsed(nrow("aaaa", "XUSDT", "2024-04-20", settlement)), [])
    market = bars(trading("XUSDT", "2024-04-01", "2024-05-01 08:00"))
    terms = terminations(market, exchange_info(), horizon=utc("2024-06-01"))
    if matches:
        assert reconcile(notices, terms, {"XUSDT"}, []).matched["notice_id"].tolist() == ["aaaa"]
    else:
        with pytest.raises(UnreconciledTerminationError):
            reconcile(notices, terms, {"XUSDT"}, [])


def unnoticed() -> pd.DataFrame:
    market = bars(trading("ZZZUSDT", "2024-04-01", "2024-05-01 10:00"))
    return terminations(market, exchange_info(), horizon=utc("2024-06-01"))


def test_reconcile_raises_on_an_unmatched_pool_termination_and_passes_with_an_adjudication():
    terms = unnoticed()
    with pytest.raises(UnreconciledTerminationError, match="ZZZUSDT") as caught:
        reconcile((), terms, {"ZZZUSDT"}, [])
    unmatched = caught.value.report.unmatched
    assert unmatched[["symbol", "terminated_at"]].to_dict("records") == [
        {"symbol": "ZZZUSDT", "terminated_at": utc("2024-05-01 11:00")}
    ]
    # Outside the pool the same termination is reported, never fatal.
    report = reconcile((), terms, {"BTCUSDT"}, [])
    assert report.unmatched.empty
    assert report.outside_pool["symbol"].tolist() == ["ZZZUSDT"]
    # Unexplained, it is a termination without notice for the engine all the same.
    assert no_notice_terminations(terms, (), [])["symbol"].tolist() == ["ZZZUSDT"]

    ruling = [
        adjudication(symbol="ZZZUSDT", terminated_at="2024-05-01T11:00:00Z", decision="no_notice")
    ]
    report = reconcile((), terms, {"ZZZUSDT"}, ruling)
    assert report.unmatched.empty
    assert report.no_notice["symbol"].tolist() == ["ZZZUSDT"]
    table = no_notice_terminations(terms, (), ruling)
    validate_table("terminations", table)
    assert table.to_dict("records") == [
        {"symbol": "ZZZUSDT", "last_real_bar": utc("2024-05-01 10:00")}
    ]
    assert settlement_intervals(terms, (), ruling) == {"ZZZUSDT": [(utc("2024-05-01 11:00"), None)]}


def test_an_adjudicated_notice_gets_an_adj_id_and_explains_its_termination():
    terms = unnoticed()
    ruling = [
        adjudication(
            symbol="ZZZUSDT",
            terminated_at="2024-05-01T11:00:00Z",
            decision="notice",
            notice={
                "announced_at": "2024-04-25T10:15:30Z",
                "settlement_at": "2024-05-01T11:00:00Z",
                "url": "https://www.binance.com/en/support/announcement/detail/xyz",
            },
        )
    ]
    notices = load_notices(parsed(nrow("aaaa", "XUSDT", "2024-04-20", "2024-04-27 09:00")), ruling)
    adjudicated = [notice for notice in notices if notice.source == "adjudication"]
    assert [notice.notice_id for notice in adjudicated] == ["adj-ZZZUSDT-202404251015"]
    assert adjudicated[0].announced_at == utc("2024-04-25 10:15:30")
    assert adjudicated[0].settlement_at == utc("2024-05-01 11:00")
    assert len(adjudicated[0].raw_sha256) == 64
    report = reconcile(notices, terms, {"ZZZUSDT"}, ruling)
    assert report.matched[["notice_id", "decision"]].to_dict("records") == [
        {"notice_id": "adj-ZZZUSDT-202404251015", "decision": "adjudicated_notice"}
    ]
    assert no_notice_terminations(terms, notices, ruling).empty
    assert pending_at(notices, utc("2024-04-29")) == {"ZZZUSDT"}


def test_an_adjudication_can_name_a_crawled_notice():
    notices = load_notices(parsed(nrow("aaaa", "ZZZUSDT", "2024-04-20", "2024-04-29 09:00")), [])
    terms = unnoticed()  # stops 2 days after that settlement: no match by the rule
    ruling = [
        adjudication(
            symbol="ZZZUSDT",
            terminated_at="2024-05-01T11:00:00Z",
            decision="notice",
            notice_id="aaaa",
        )
    ]
    report = reconcile(notices, terms, {"ZZZUSDT"}, ruling)
    assert report.matched["notice_id"].tolist() == ["aaaa"]
    missing = [{**ruling[0], "notice_id": "nope"}]
    with pytest.raises(AdjudicationError, match="nope"):
        reconcile(notices, terms, {"ZZZUSDT"}, missing)


def test_not_a_termination_dismisses_a_detected_termination():
    terms = unnoticed()
    ruling = [
        adjudication(
            symbol="ZZZUSDT", terminated_at="2024-05-01T11:00:00Z", decision="not_a_termination"
        )
    ]
    report = reconcile((), terms, {"ZZZUSDT"}, ruling)
    assert report.unmatched.empty
    assert report.dismissed["symbol"].tolist() == ["ZZZUSDT"]
    assert no_notice_terminations(terms, (), ruling).empty
    assert settlement_intervals(terms, (), ruling) == {}


def test_a_ruling_on_a_notice_that_does_not_exist_stops_the_build():
    ruling = [adjudication(symbol="ZZZUSDT", notice_id="nope", decision="not_a_termination")]
    with pytest.raises(AdjudicationError, match="nope"):
        reconcile((), unnoticed(), {"ZZZUSDT"}, ruling)


def test_a_notice_published_just_after_trading_stopped_still_explains_it():
    # Trading ends at 09:00; a notice published 30 minutes later says it settled at 09:00. One
    # published two hours or more after the end is no notice the rule can use.
    market = bars(trading("XUSDT", "2024-04-01", "2024-05-01 08:00"))
    terms = terminations(market, exchange_info(), horizon=utc("2024-06-01"))
    soon = load_notices(parsed(nrow("aaaa", "XUSDT", "2024-05-01 09:30", "2024-05-01 09:00")), [])
    assert reconcile(soon, terms, {"XUSDT"}, []).matched["notice_id"].tolist() == ["aaaa"]
    late = load_notices(parsed(nrow("bbbb", "XUSDT", "2024-05-01 11:00", "2024-05-01 09:00")), [])
    with pytest.raises(UnreconciledTerminationError):
        reconcile(late, terms, {"XUSDT"}, [])


def test_an_adjudication_that_names_no_termination_stops_the_build():
    ruling = [
        adjudication(symbol="ZZZUSDT", terminated_at="2024-05-01T12:00:00Z", decision="no_notice")
    ]
    with pytest.raises(AdjudicationError, match="names no termination"):
        reconcile((), unnoticed(), {"ZZZUSDT"}, ruling)


# --- adjudications --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (
            {"symbol": "XUSDT", "terminated_at": "2024-05-01T11:00:00Z", "decision": "no_notice"},
            "evidence",
        ),
        (
            adjudication(symbol="XUSDT", terminated_at="2024-05-01T11:00:00Z", decision="maybe"),
            "decision",
        ),
        (
            adjudication(
                symbol="XUSDT", terminated_at="2024-05-01T11:30:00Z", decision="no_notice"
            ),
            "whole hour",
        ),
        (
            adjudication(symbol="XUSDT", terminated_at="2024-05-01 11:00", decision="no_notice"),
            "UTC",
        ),
        (adjudication(symbol="XUSDT", decision="no_notice"), "terminated_at"),
        (
            adjudication(symbol="XUSDT", terminated_at="2024-05-01T11:00:00Z", decision="notice"),
            "notice",
        ),
        (
            adjudication(
                symbol="XUSDT",
                terminated_at="2024-05-01T11:00:00Z",
                decision="no_notice",
                colour="red",
            ),
            "colour",
        ),
        (
            adjudication(
                symbol="XUSDT",
                terminated_at="2024-05-01T11:00:00Z",
                decision="notice",
                notice={"announced_at": "2024-04-25T10:00:00Z", "url": ""},
            ),
            "settlement_at",
        ),
        (
            adjudication(
                symbol="xusdt", terminated_at="2024-05-01T11:00:00Z", decision="no_notice"
            ),
            "symbol",
        ),
        (
            adjudication(
                symbol="XUSDT",
                terminated_at="2024-05-01T11:00:00Z",
                decision="no_notice",
                evidence="  ",
            ),
            "evidence",
        ),
    ],
)
def test_adjudication_entries_are_checked(entry: dict, message: str):
    with pytest.raises(AdjudicationError, match=message):
        check_adjudications([entry])


def test_adjudications_are_unique():
    one = adjudication(symbol="XUSDT", terminated_at="2024-05-01T11:00:00Z", decision="no_notice")
    with pytest.raises(AdjudicationError, match="twice"):
        check_adjudications([one, dict(one)])


def test_an_adjudications_file_is_strict_json(tmp_path: Path):
    path = tmp_path / "adjudications.json"
    path.write_text('[{"symbol": "XUSDT", "terminated_at": NaN}]', encoding="utf-8")
    with pytest.raises(AdjudicationError):
        load_adjudications(path)
    path.write_text('{"symbol": "XUSDT"}', encoding="utf-8")
    with pytest.raises(AdjudicationError, match="list"):
        load_adjudications(path)


@pytest.mark.skipif(
    not (REPO / "tournament/top40-v8/lifecycle-adjudications.json").is_file(),
    reason="Original V8 lifecycle adjudications are archived; V11 metadata is prepared separately",
)
def test_the_repository_adjudications_file_is_valid():
    entries = load_adjudications(REPO / "tournament" / "top40-v8" / "lifecycle-adjudications.json")
    assert isinstance(entries, tuple)


# --- notices --------------------------------------------------------------------------------------


def test_load_notices_drops_symbols_that_never_existed_and_round_trips():
    frame = parsed(
        nrow("0274", "ALPACAUSDT", "2025-04-24 04:00:05.257", "2025-04-30 09:00"),
        nrow("0274", "PDAUSDT", "2025-04-24 04:00:05.257", "2025-04-30 09:00"),
        nrow("0274", "VIBUSDT", "2025-04-24 04:00:05.257", "2025-04-30 09:00"),
    )
    screen = screen_notices(frame, [], symbols={"ALPACAUSDT", "BTCUSDT"})
    assert [notice.symbol for notice in screen.notices] == ["ALPACAUSDT"]
    assert screen.dropped[["symbol", "reason"]].to_dict("records") == [
        {"symbol": "PDAUSDT", "reason": "no_contract"},
        {"symbol": "VIBUSDT", "reason": "no_contract"},
    ]
    table = canonical_notices(screen.notices)
    datasets.validate_frame("notices", table)
    assert notices_from_frame(table) == screen.notices
    # Without a symbol list nothing is dropped.
    assert len(load_notices(frame, [])) == 3


def test_an_adjudicated_notice_for_an_unknown_contract_is_refused():
    ruling = [
        adjudication(
            symbol="QQQUSDT",
            terminated_at="2024-05-01T11:00:00Z",
            decision="notice",
            notice={
                "announced_at": "2024-04-25T10:00:00Z",
                "settlement_at": "2024-05-01T11:00:00Z",
                "url": "",
            },
        )
    ]
    with pytest.raises(AdjudicationError, match="QQQUSDT"):
        load_notices(parsed(), ruling, symbols={"BTCUSDT"})


def test_canonical_notices_of_nothing_is_an_empty_canonical_table():
    table = canonical_notices(())
    datasets.validate_frame("notices", table)
    assert table.empty


# --- settlement intervals feed the bars clip ------------------------------------------------------


def test_settlement_intervals_let_clip_keep_a_relisted_contract():
    notices = load_notices(
        parsed(
            nrow("af46", "ICPUSDT", "2022-06-02 10:18", "2022-06-10 09:00"),
            nrow("3b4c", "SRMUSDT", "2022-11-14 07:00", "2022-11-15 04:30"),
        ),
        [],
    )
    market = bars(
        trading("ICPUSDT", "2022-05-01", "2022-06-10 08:00"),
        trading("ICPUSDT", "2022-06-10 09:00", "2022-09-21 23:00", volume=0.0),
        trading("ICPUSDT", "2022-09-27 02:00", "2022-12-31 23:00"),
        trading("SRMUSDT", "2022-10-01", "2022-11-15 04:00"),
    )
    terms = terminations(market, exchange_info(contract("ICPUSDT")))
    intervals = settlement_intervals(terms, notices, [])
    assert intervals == {
        "ICPUSDT": [(utc("2022-06-10 09:00"), utc("2022-09-27 02:00"))],
        "SRMUSDT": [(utc("2022-11-15 04:30"), None)],
    }
    dead = pd.DataFrame(
        {
            "symbol": pd.Series([], dtype="str"),
            "first_dead_hour": pd.Series([], dtype=datasets.TIMESTAMP),
        }
    )
    clipped, report = clip(market, intervals, dead)
    icp = clipped[clipped["symbol"] == "ICPUSDT"]
    assert (icp["volume"] > 0).all()  # the dead feed between the two contracts is gone
    assert icp["open_time"].max() == utc("2022-12-31 23:00")  # the new contract is kept
    assert report["traded_bars_dropped"].sum() == 0
    # A bare settlement would have cut the relisted contract: clip refuses it.
    with pytest.raises(ValueError, match="relisted"):
        clip(market, {"ICPUSDT": utc("2022-06-10 09:00")}, dead)


# --- raw snapshots --------------------------------------------------------------------------------


def test_store_and_find_the_newest_raw_snapshot(tmp_path: Path):
    assert newest_snapshot(tmp_path, "exchange_info") is None
    first = store_snapshot(
        tmp_path,
        "exchange_info",
        {"symbols": [contract("BTCUSDT")], "serverTime": 1},
        fetched_at=utc("2026-10-04 04:32:11"),
        source="test",
    )
    second = store_snapshot(
        tmp_path,
        "exchange_info",
        {"symbols": [], "serverTime": 2},
        fetched_at=utc("2026-10-05 00:00:00"),
        source="test",
    )
    assert first.name == "exchange_info-20261004T043211Z.json"
    assert newest_snapshot(tmp_path, "exchange_info") == second
    assert newest_snapshot(tmp_path, "archive_symbols") is None
    receipts = [json.loads(line) for line in (tmp_path / "index.jsonl").read_text().splitlines()]
    assert [receipt["file"] for receipt in receipts] == [first.name, second.name]
    assert receipts[0]["sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        store_snapshot(
            tmp_path, "exchange_info", {}, fetched_at=utc("2026-10-04 04:32:11"), source="test"
        )


# --- the build ------------------------------------------------------------------------------------


def lifecycle_inputs(tmp_path: Path, *, adjudications: list[dict] | None = None) -> LifecycleInputs:
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    bars(
        trading("BTCUSDT", "2024-01-01", "2024-06-30 23:00"),
        trading("XUSDT", "2024-01-01", "2024-03-15 08:00"),
        trading("XUSDT", "2024-04-10 10:00", "2024-06-30 23:00"),
        trading("YUSDT", "2024-01-01", "2024-03-08 08:00"),
        trading("TOMOUSDT", "2024-01-01", "2024-05-14 08:00"),
    ).to_parquet(canonical / "bars_1h.parquet", index=False)
    notices = tmp_path / "parsed.parquet"
    parsed(
        nrow("aaaa", "XUSDT", "2024-03-01 08:00", "2024-03-08 09:00"),
        nrow("aaaa", "YUSDT", "2024-03-01 08:00", "2024-03-08 09:00"),
        nrow("aaaa", "PDAUSDT", "2024-03-01 08:00", "2024-03-08 09:00"),
        nrow("bbbb", "XUSDT", "2024-03-05 10:00", "2024-03-15 09:00"),
    ).to_parquet(notices, index=False)
    raw = tmp_path / "exchange_info"
    store_snapshot(
        raw,
        "exchange_info",
        exchange_info(
            contract("BTCUSDT"),
            contract("XUSDT", onboard="2024-04-10 09:45"),
            contract("YUSDT", status="SETTLING", delivery="2024-03-08 09:00"),
        ),
        fetched_at=utc("2024-07-01 01:00"),
        source="test",
    )
    store_snapshot(
        raw,
        "archive_symbols",
        {"symbols": ["BTCUSDT", "TOMOUSDT", "XUSDT", "YUSDT"]},
        fetched_at=utc("2024-07-01 01:00"),
        source="test",
    )
    rulings = tmp_path / "adjudications.json"
    rulings.write_text(json.dumps(adjudications or []), encoding="utf-8")
    pool = tmp_path / "candidates.json"
    pool.write_text(json.dumps({"symbols": ["BTCUSDT", "TOMOUSDT", "XUSDT", "YUSDT"]}))
    return LifecycleInputs(
        bars_1h=canonical / "bars_1h.parquet",
        notices=notices,
        adjudications=rulings,
        exchange_info=(newest_snapshot(raw, "exchange_info"),),
        archive_symbols=newest_snapshot(raw, "archive_symbols"),
        pool=pool,
    )


def test_build_lifecycle_stops_on_an_unmatched_pool_termination(tmp_path: Path):
    inputs = lifecycle_inputs(tmp_path)
    lines: list[str] = []
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lines.append)
    assert result.status == 3
    assert result.report["reconciliation"]["unmatched"] == [
        {
            "symbol": "TOMOUSDT",
            "last_real_bar": "2024-05-14T08:00:00+00:00",
            "terminated_at": "2024-05-14T09:00:00+00:00",
            "reason": "gap",
            "nearest_notice": None,
        }
    ]
    assert any("TOMOUSDT" in line for line in lines)
    out = tmp_path / "canonical"
    for name in ("notices.parquet", "contracts.parquet", "terminations.parquet"):
        assert not (out / name).exists()
    assert json.loads((out / "lifecycle_report.json").read_text())["status"] == 3


def test_build_lifecycle_stops_on_a_settlement_that_terminated_nothing(tmp_path: Path):
    ruling = adjudication(
        symbol="TOMOUSDT", terminated_at="2024-05-14T09:00:00Z", decision="no_notice"
    )
    inputs = lifecycle_inputs(tmp_path, adjudications=[ruling])
    frame = pd.read_parquet(inputs.notices)
    extra = parsed(nrow("cccc", "BTCUSDT", "2024-03-12 08:00", "2024-03-20 09:00"))
    pd.concat([frame, extra], ignore_index=True).sort_values(
        ["notice_id", "symbol"], kind="stable"
    ).to_parquet(inputs.notices, index=False)
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lambda line: None)
    assert result.status == 3
    assert [
        (row["notice_id"], row["explanation"])
        for row in result.report["notices_without_termination"]
    ] == [("cccc", "unexplained"), ("aaaa", "superseded")]  # by symbol: BTCUSDT, then XUSDT
    assert not (tmp_path / "canonical" / "notices.parquet").exists()


def test_build_lifecycle_writes_the_canonical_tables_once_reconciled(tmp_path: Path):
    ruling = adjudication(
        symbol="TOMOUSDT", terminated_at="2024-05-14T09:00:00Z", decision="no_notice"
    )
    inputs = lifecycle_inputs(tmp_path, adjudications=[ruling])
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lambda line: None)
    assert result.status == 0, result.report
    out = tmp_path / "canonical"
    notices = datasets.validate_frame("notices", pd.read_parquet(out / "notices.parquet"))
    assert sorted(notices["symbol"]) == ["XUSDT", "XUSDT", "YUSDT"]  # PDAUSDT never existed
    contracts = datasets.validate_frame("contracts", pd.read_parquet(out / "contracts.parquet"))
    assert contracts["symbol"].tolist() == ["BTCUSDT", "TOMOUSDT", "XUSDT", "YUSDT"]
    assert contracts.set_index("symbol")["archive_only"].to_dict()["TOMOUSDT"]
    table = validate_table("terminations", pd.read_parquet(out / "terminations.parquet"))
    assert table.to_dict("records") == [
        {"symbol": "TOMOUSDT", "last_real_bar": utc("2024-05-14 08:00")}
    ]
    settlements = json.loads((out / "settlements.json").read_text())
    assert settlements == {
        "TOMOUSDT": [["2024-05-14T09:00:00+00:00", None]],
        "XUSDT": [["2024-03-15T09:00:00+00:00", "2024-04-10T10:00:00+00:00"]],
        "YUSDT": [["2024-03-08T09:00:00+00:00", None]],
    }
    report = json.loads((out / "lifecycle_report.json").read_text())
    assert report["status"] == 0
    assert report["notices"]["dropped"] == {"no_contract": 1}
    assert report["reconciliation"]["counts"] == {
        "terminations": 3,
        "pool": 3,
        "notice": 2,
        "adjudicated_notice": 0,
        "no_notice": 1,
        "not_a_termination": 0,
        "unmatched": 0,
        "outside_pool": 0,
    }
    assert report["relistings"] == [
        {
            "symbol": "XUSDT",
            "settled_at": "2024-03-15T09:00:00+00:00",
            "resumed_at": "2024-04-10T10:00:00+00:00",
            "notice_id": "bbbb",
        }
    ]
    assert report["clip_check"]["traded_bars_dropped"] == 0
    for name, receipt in report["outputs"].items():
        assert receipt["sha256"] == hashlib.sha256((out / name).read_bytes()).hexdigest()
    assert set(report["inputs"]) == {
        "bars_1h",
        "notices",
        "adjudications",
        "exchange_info",
        "archive_symbols",
        "pool",
    }
    assert (
        report["inputs"]["bars_1h"]["sha256"]
        == hashlib.sha256(inputs.bars_1h.read_bytes()).hexdigest()
    )


OUTPUTS = ("notices.parquet", "contracts.parquet", "terminations.parquet", "settlements.json")
TOMO_RULING = {
    "symbol": "TOMOUSDT",
    "terminated_at": "2024-05-14T09:00:00Z",
    "decision": "no_notice",
    "evidence": "checked by hand against the bars and the notice archive",
}


def test_a_failed_build_removes_the_tables_it_would_have_written(tmp_path: Path):
    inputs = lifecycle_inputs(tmp_path)  # TOMO stops without a notice: status 3
    out = tmp_path / "canonical"
    for name in OUTPUTS:
        (out / name).write_bytes(b"from an earlier build")
    result = build_lifecycle(inputs, out, log=lambda line: None)
    assert result.status == 3
    for name in OUTPUTS:
        assert not (out / name).exists(), name  # never left behind to be read stale
    assert sorted(result.report["removed_stale_outputs"]) == sorted(OUTPUTS)
    assert (out / "bars_1h.parquet").is_file()
    report = json.loads((out / "lifecycle_report.json").read_text())
    assert report["status"] == 3 and report["outputs"] == {}


def test_the_report_holds_receipts_of_every_input(tmp_path: Path):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    report = build_lifecycle(inputs, tmp_path / "canonical", log=lambda line: None).report

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    assert report["inputs"]["bars_1h"]["sha256"] == digest(inputs.bars_1h)
    assert report["inputs"]["notices"]["sha256"] == digest(inputs.notices)
    assert [item["sha256"] for item in report["inputs"]["exchange_info"]] == [
        digest(path) for path in inputs.exchange_info
    ]
    assert report["inputs"]["archive_symbols"]["sha256"] == digest(inputs.archive_symbols)


def test_bars_that_change_during_the_build_stop_it(tmp_path: Path, monkeypatch):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    real = lifecycle._sha256_file
    seen: list[Path] = []

    def drifting(path: Path) -> str:
        seen.append(Path(path))
        digest = real(path)
        return digest if seen.count(Path(path)) == 1 else "0" * 64  # rebuilt mid-build

    monkeypatch.setattr(lifecycle, "_sha256_file", drifting)
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lambda line: None)
    assert result.status == 3
    assert any("changed while" in error for error in result.report["errors"])
    for name in OUTPUTS:
        assert not (tmp_path / "canonical" / name).exists()


def test_a_settlement_interval_error_is_a_clean_stop(tmp_path: Path, monkeypatch):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])

    def overlapping(*args: object, **kwargs: object) -> dict:
        raise ValueError("XUSDT: settlement intervals overlap at 2024-03-15 and 2024-03-20")

    monkeypatch.setattr(lifecycle, "settlement_intervals", overlapping)
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lambda line: None)
    assert result.status == 3
    assert any("overlap" in error for error in result.report["errors"])
    assert not (tmp_path / "canonical" / "notices.parquet").exists()
    lines: list[str] = []
    status = lifecycle_command(
        raw=tmp_path,
        canonical=tmp_path / "canonical",
        notices=inputs.notices,
        adjudications=inputs.adjudications,
        exchange_info=list(inputs.exchange_info),
        fetch_fresh_exchange_info=False,
        archive_symbols=inputs.archive_symbols,
        fetch_fresh_archive_symbols=False,
        pool=inputs.pool,
        check_clip=True,
        log=lines.append,
    )
    assert status == 3 and any("overlap" in line for line in lines)


def test_an_unexpected_value_error_is_a_clean_stop_of_the_command(tmp_path: Path, monkeypatch):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])

    def broken(*args: object, **kwargs: object) -> pd.DataFrame:
        raise ValueError("exchangeInfo lists XUSDT twice")

    monkeypatch.setattr(lifecycle, "terminations", broken)
    lines: list[str] = []
    status = lifecycle_command(
        raw=tmp_path,
        canonical=tmp_path / "canonical",
        notices=inputs.notices,
        adjudications=inputs.adjudications,
        exchange_info=None,
        fetch_fresh_exchange_info=False,
        archive_symbols=None,
        fetch_fresh_archive_symbols=False,
        pool=inputs.pool,
        check_clip=True,
        log=lines.append,
    )
    assert status == 3
    assert any("STOP" in line and "twice" in line for line in lines)


@pytest.mark.parametrize("kind", [ValueError, KeyError, TypeError])
def test_an_unexpected_error_in_the_build_is_a_clean_stop(
    tmp_path: Path, monkeypatch, kind: type[Exception]
):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    out = tmp_path / "canonical"
    for name in OUTPUTS:
        (out / name).write_bytes(b"from an earlier build")

    def broken(*args: object, **kwargs: object) -> pd.DataFrame:
        raise kind("exchangeInfo lists XUSDT twice")

    monkeypatch.setattr(lifecycle, "terminations", broken)
    lines: list[str] = []
    result = build_lifecycle(inputs, out, log=lines.append)
    assert result.status == 3
    assert result.report["errors"] == [f"{kind.__name__}: {kind('exchangeInfo lists XUSDT twice')}"]
    assert any(line.startswith("STOP") and "twice" in line for line in lines)
    for name in OUTPUTS:
        assert not (out / name).exists(), name
    assert json.loads((out / "lifecycle_report.json").read_text())["status"] == 3


def test_the_build_deletes_its_tables_before_it_starts(tmp_path: Path, monkeypatch):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    out = tmp_path / "canonical"
    for name in OUTPUTS:
        (out / name).write_bytes(b"from an earlier build")
    seen: list[bool] = []
    real = lifecycle.terminations

    def watching(*args: object, **kwargs: object) -> pd.DataFrame:
        seen.append(any((out / name).exists() for name in OUTPUTS))  # mid-build: none left
        return real(*args, **kwargs)

    monkeypatch.setattr(lifecycle, "terminations", watching)
    result = build_lifecycle(inputs, out, log=lambda line: None)
    assert seen == [False]
    assert result.status == 0
    assert sorted(result.report["removed_stale_outputs"]) == sorted(OUTPUTS)
    for name in OUTPUTS:
        assert (out / name).is_file()


@pytest.mark.parametrize(
    ("listing", "payload"),
    [
        ("archive_symbols", {"listed_at": "2024-07-01"}),  # N5: no 'symbols' list
        ("pool", {"top": ["XUSDT"]}),
        ("exchange_info", [{"symbol": "XUSDT"}]),  # a list, not an exchangeInfo object
    ],
)
def test_a_listing_without_symbols_is_a_clean_stop(tmp_path: Path, listing: str, payload: object):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    path = getattr(inputs, listing)
    path = path[0] if isinstance(path, tuple | list) else path
    path.write_text(json.dumps(payload), encoding="utf-8")
    lines: list[str] = []
    result = build_lifecycle(inputs, tmp_path / "canonical", log=lines.append)
    assert result.status == 3
    assert any("symbols" in error for error in result.report["errors"])
    assert any(line.startswith("STOP") for line in lines)
    status = lifecycle_command(
        raw=tmp_path,
        canonical=tmp_path / "canonical",
        notices=inputs.notices,
        adjudications=inputs.adjudications,
        exchange_info=list(inputs.exchange_info),
        fetch_fresh_exchange_info=False,
        archive_symbols=inputs.archive_symbols,
        fetch_fresh_archive_symbols=False,
        pool=inputs.pool,
        check_clip=True,
        log=lambda line: None,
    )
    assert status == 3


def test_adopt_snapshot_stores_a_copy_with_the_digest_of_its_source(tmp_path: Path):
    source = tmp_path / "v6" / "exchange_info.json"
    source.parent.mkdir()
    payload = exchange_info(contract("OLDUSDT", status="SETTLING", delivery="2022-01-01"))
    source.write_text(json.dumps(payload, indent=2), encoding="utf-8")  # not canonical JSON
    raw = tmp_path / "raw"
    path = adopt_snapshot(
        raw, "exchange_info", source, fetched_at=utc("2026-09-06 01:44:42.526646")
    )
    assert path.name == "exchange_info-20260906T014442Z.json"
    assert json.loads(path.read_text()) == payload
    receipt = json.loads((raw / "index.jsonl").read_text())
    assert receipt["source"] == str(source)
    assert receipt["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert receipt["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    # Adopting the same copy again changes nothing; a different one under the same time refuses.
    assert (
        adopt_snapshot(raw, "exchange_info", source, fetched_at=utc("2026-09-06 01:44:42")) == path
    )
    assert len((raw / "index.jsonl").read_text().splitlines()) == 1
    source.write_text(json.dumps(exchange_info()), encoding="utf-8")
    with pytest.raises(FileExistsError):
        adopt_snapshot(raw, "exchange_info", source, fetched_at=utc("2026-09-06 01:44:42"))


def test_the_command_reads_every_stored_exchange_info_newest_first(tmp_path: Path):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    snapshots = tmp_path / "exchange_info"
    older = store_snapshot(
        snapshots,
        "exchange_info",
        exchange_info(contract("TOMOUSDT", status="SETTLING", delivery="2024-05-14 09:00")),
        fetched_at=utc("2024-06-01"),
        source="an older copy that still lists TOMO",
    )
    assert stored_snapshots(snapshots, "exchange_info") == (inputs.exchange_info[0], older)
    status = lifecycle_command(
        raw=tmp_path,
        canonical=tmp_path / "canonical",
        notices=inputs.notices,
        adjudications=inputs.adjudications,
        exchange_info=None,
        fetch_fresh_exchange_info=False,
        archive_symbols=None,
        fetch_fresh_archive_symbols=False,
        pool=inputs.pool,
        check_clip=True,
        log=lambda line: None,
    )
    assert status == 0
    contracts = pd.read_parquet(tmp_path / "canonical" / "contracts.parquet").set_index("symbol")
    assert not contracts.loc["TOMOUSDT", "archive_only"]  # described by the older copy
    report = json.loads((tmp_path / "canonical" / "lifecycle_report.json").read_text())
    assert [item["path"] for item in report["inputs"]["exchange_info"]] == [
        str(inputs.exchange_info[0]),
        str(older),
    ]


# --- fetching the raw snapshots -------------------------------------------------------------------


class _FakeProxy:
    def __init__(self) -> None:
        self.calls = 0

    def exchange_info(self) -> dict:
        self.calls += 1
        return {"symbols": [contract("BTCUSDT")], "serverTime": 1_790_941_589_238}


def test_fetch_exchange_info_stores_one_answer_with_its_receipt(tmp_path: Path):
    proxy = _FakeProxy()
    path = fetch_exchange_info(tmp_path, client=proxy)
    assert proxy.calls == 1
    assert path == newest_snapshot(tmp_path, "exchange_info")
    assert json.loads(path.read_text())["symbols"][0]["symbol"] == "BTCUSDT"
    receipt = json.loads((tmp_path / "index.jsonl").read_text())
    assert receipt["symbols"] == 1 and receipt["serverTime"] == 1_790_941_589_238
    assert receipt["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_fetch_archive_symbols_lists_monthly_and_daily_kline_symbols(tmp_path: Path):
    listed = {
        "data/futures/um/monthly/klines/": ["BTCUSDT", "TOMOUSDT"],
        "data/futures/um/daily/klines/": ["BTCUSDT", "NEWUSDT"],
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prefix = request.url.params["prefix"]
        seen.append(prefix)
        body = "".join(
            f"<CommonPrefixes><Prefix>{prefix}{symbol}/</Prefix></CommonPrefixes>"
            for symbol in listed[prefix]
        )
        return httpx.Response(
            200, text=f"<ListBucketResult><IsTruncated>false</IsTruncated>{body}</ListBucketResult>"
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        path = fetch_archive_symbols(tmp_path, client=client)
    payload = json.loads(path.read_text())
    assert payload["symbols"] == ["BTCUSDT", "NEWUSDT", "TOMOUSDT"]
    assert sorted(seen) == sorted(listed)
    assert path == newest_snapshot(tmp_path, "archive_symbols")


# --- the CLI --------------------------------------------------------------------------------------


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v8_build.py"
    spec = importlib.util.spec_from_file_location("top40v8_build_lifecycle_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_lifecycle_builds_the_tables_and_refuses_missing_inputs(tmp_path: Path):
    ruling = adjudication(
        symbol="TOMOUSDT", terminated_at="2024-05-14T09:00:00Z", decision="no_notice"
    )
    inputs = lifecycle_inputs(tmp_path, adjudications=[ruling])
    cli = load_cli()
    assert "lifecycle" in cli.COMMANDS
    arguments = [
        "lifecycle",
        "--canonical",
        str(tmp_path / "canonical"),
        "--raw",
        str(tmp_path),
        "--notices",
        str(inputs.notices),
        "--adjudications",
        str(inputs.adjudications),
        "--exchange-info",
        str(inputs.exchange_info[0]),
        "--pool",
        str(inputs.pool),
        "--log",
        str(tmp_path / "lifecycle.log"),
    ]
    assert cli.main(arguments) == 0  # the archive listing: the newest under <raw>/exchange_info
    out = tmp_path / "canonical"
    for name in ("notices.parquet", "contracts.parquet", "terminations.parquet"):
        assert (out / name).is_file()
    assert "status 0" in (tmp_path / "lifecycle.log").read_text()

    missing = [*arguments]
    missing[missing.index("--notices") + 1] = str(tmp_path / "nowhere.parquet")
    assert cli.main(missing) == 2


# --- relisted tickers: one name per life (rulings R-RELISTED-LIVES, R-LIFE-NAMES, R-LIVES-GAP) ----


def table(name: str, rows: list[dict]) -> pd.DataFrame:
    """A canonical ``name`` table (``datasets.SPECS`` or ``snapshot.EXTRA_TABLES``) of ``rows``."""

    spec = datasets.SPECS[name] if name in datasets.SPECS else snapshot.EXTRA_TABLES[name]
    frame = pd.DataFrame(rows, columns=[column for column, _ in spec.columns])
    casts = {"str": "str", "f8": "float64", "i8": "int64", "bool": "bool"}
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(datasets.TIMESTAMP)
        else:
            frame[column] = frame[column].astype(casts[kind])
    frame = frame.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
    return validate_table(name, frame)


X_SETTLED, X_RESUMED = "2024-03-15 09:00", "2024-04-10 10:00"
Z_SETTLED, Z_RESUMED = ("2024-02-01 09:00", "2024-03-20 09:00"), ("2024-02-20 00:00", "2024-04-01")
# R-LIFE-NAMES: the first life keeps the ticker; a later life is named for the day it began.
X_LIVES = ((None, "XUSDT"), (X_RESUMED, "XUSDT@20240410"))
Z_LIVES = ((None, "ZUSDT"), (Z_RESUMED[0], "ZUSDT@20240220"), (Z_RESUMED[1], "ZUSDT@20240401"))
GAPS = {
    "XUSDT": ((X_SETTLED, X_RESUMED),),
    "ZUSDT": tuple(zip(Z_SETTLED, Z_RESUMED, strict=True)),
}
TIMES = {
    "bars_1h": "open_time",
    "funding": "funding_time",
    "open_interest_1h": "hour",
    "klines_1m_events": "open_time",
    "notices": "announced_at",
    "contracts": "onboard_time",
    "terminations": "last_real_bar",
    "exits": "exit_time",
    "membership": "week",
}
X_GAP_MINUTE, Z_GAP_MINUTE = "2024-03-20 00:00", "2024-03-25 00:00"  # 1m rows in a gap
ADJ_X = "adj-XUSDT-202405200800"  # an adjudicated notice of X's later life (N6)


def life_of(symbol: str, when: pd.Timestamp) -> str:
    """The test's own reading of R-LIFE-NAMES: the life a row of ``symbol`` at ``when`` is in."""

    name = symbol
    for start, life in {"XUSDT": X_LIVES, "ZUSDT": Z_LIVES}.get(symbol, ()):
        if start is None or when >= utc(start):
            name = life
    return name


def in_gap(symbol: str, when: pd.Timestamp) -> bool:
    return any(utc(start) <= when < utc(stop) for start, stop in GAPS.get(symbol, ()))


def expected_split(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` (plain tickers) as the split must leave it: funding's gap rows dropped, every
    other row named for its life (a gap row for the life before the gap), adjudicated notice ids
    following the name."""

    column = TIMES[name]
    rows = frame.copy()
    if name == "funding":
        keep = [not in_gap(s, t) for s, t in zip(rows["symbol"], rows[column], strict=True)]
        rows = rows[keep]
    rows["symbol"] = pd.Series(
        [life_of(s, t) for s, t in zip(rows["symbol"], rows[column], strict=True)],
        index=rows.index,
        dtype="str",
    )
    if "notice_id" in rows.columns:
        rows["notice_id"] = pd.Series(
            [
                f"adj-{symbol}-{notice_id[-12:]}" if notice_id.startswith("adj-") else notice_id
                for notice_id, symbol in zip(rows["notice_id"], rows["symbol"], strict=True)
            ],
            index=rows.index,
            dtype="str",
        )
    spec = datasets.SPECS[name] if name in datasets.SPECS else snapshot.EXTRA_TABLES[name]
    return rows.sort_values(list(spec.key), kind="stable").reset_index(drop=True)


def relisted() -> tuple[dict[str, pd.DataFrame], dict]:
    """X relisted once, Z twice, Y never: every table a relisting touches, plain tickers, with
    funding, open-interest and zero-trade 1m rows in the settled->resumed gaps, and the
    settlements."""

    market = bars(
        trading("XUSDT", "2024-01-01", "2024-03-15 08:00"),
        trading("XUSDT", X_RESUMED, "2024-05-31 23:00"),
        trading("YUSDT", "2024-01-01", "2024-05-31 23:00"),
        trading("ZUSDT", "2024-01-01", "2024-02-01 08:00"),
        trading("ZUSDT", "2024-02-20", "2024-03-20 08:00"),
        trading("ZUSDT", "2024-04-01", "2024-05-31 23:00"),
    )
    info = exchange_info(
        contract("XUSDT", onboard="2024-04-10 09:45"),
        contract("YUSDT"),
        contract("ZUSDT", onboard="2024-04-01"),
    )
    adjudicated = {
        "notice_id": ADJ_X,
        "symbol": "XUSDT",
        "kind": "delist",
        "announced_at": utc("2024-05-20 08:00"),
        "settlement_at": utc("2024-05-27 09:00"),
        "source": "adjudication",
        "title": "Adjudicated notice: XUSDT",
        "url": "",
        "raw_sha256": "0" * 64,
    }
    notices = table(
        "notices",
        [
            nrow("aaaa", "XUSDT", "2024-03-08 08:00", X_SETTLED),
            nrow("aaaa", "YUSDT", "2024-03-08 08:00", "2024-06-30 09:00"),
            nrow("z000", "ZUSDT", "2024-01-25 08:00", Z_SETTLED[0]),
            nrow("z111", "ZUSDT", "2024-03-13 08:00", Z_SETTLED[1]),
            adjudicated,
        ],
    )
    funding = table(
        "funding",
        [
            {
                "funding_time": utc(when) + pd.Timedelta(milliseconds=5),
                "hour": utc(when),
                "symbol": symbol,
                "rate": 0.0001,
                "mark_price": 1.0,
                "interval_hours": 8.0,
                "source": "archive",
            }
            for symbol, when in [
                ("XUSDT", "2024-03-15 08:00"),
                ("XUSDT", "2024-03-20 00:00"),  # in X's gap: a phantom settlement
                ("XUSDT", "2024-04-10 16:00"),
                ("YUSDT", "2024-03-15 08:00"),
                ("ZUSDT", "2024-02-01 08:00"),
                ("ZUSDT", "2024-02-10 00:00"),  # in Z's first gap
                ("ZUSDT", "2024-03-01 00:00"),
                ("ZUSDT", "2024-03-25 00:00"),  # in Z's second gap
                ("ZUSDT", "2024-04-01 08:00"),
            ]
        ],
    )
    oi = table(
        "open_interest_1h",
        [
            {
                "hour": utc(hour),
                "symbol": symbol,
                "oi": 10.0,
                "oi_value": 10.0,
                "n_obs": 12,
                "available_time": utc(hour) + pd.Timedelta(minutes=70),
            }
            for symbol, hour in [
                ("XUSDT", "2024-03-01 00:00"),
                ("XUSDT", "2024-03-25 00:00"),  # in X's gap
                ("XUSDT", "2024-05-01 00:00"),
                ("YUSDT", "2024-03-01 00:00"),
                ("ZUSDT", "2024-03-01 00:00"),
                ("ZUSDT", "2024-03-28 00:00"),  # in Z's second gap
            ]
        ],
    )
    minutes = table(
        "klines_1m_events",
        [
            {
                "notice_id": notice_id,
                "open_time": utc(first) + pd.Timedelta(minutes=k),
                "symbol": symbol,
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": float(trades),
                "trades": trades,
            }
            for notice_id, symbol, first, trades in [
                ("aaaa", "XUSDT", "2024-03-08 08:00", 1),
                ("aaaa", "XUSDT", X_GAP_MINUTE, 0),  # in X's gap: a zero-trade minute, kept
                ("aaaa", "YUSDT", "2024-03-08 08:00", 1),
                ("z111", "ZUSDT", "2024-03-13 08:00", 1),
                ("z111", "ZUSDT", Z_GAP_MINUTE, 0),  # in Z's second gap, kept
                (ADJ_X, "XUSDT", "2024-05-20 08:00", 1),
            ]
            for k in range(3)
        ],
    )
    exits = table(
        "exits",
        [
            {"notice_id": notice_id, "symbol": symbol, "exit_time": utc(when), "price": 1.0}
            for notice_id, symbol, when in [
                ("aaaa", "XUSDT", "2024-03-08 08:05"),
                ("aaaa", "YUSDT", "2024-03-08 08:05"),
                (ADJ_X, "XUSDT", "2024-05-20 08:05"),
            ]
        ],
    )
    membership = table(
        "membership",
        [
            {"week": utc(week), "symbol": symbol, "rank": rank, "median_quote_volume": 1.0}
            for week in ("2024-03-04", "2024-04-15")
            for rank, symbol in enumerate(("XUSDT", "YUSDT", "ZUSDT"), start=1)
        ],
    )
    terms = table("terminations", [{"symbol": "ZUSDT", "last_real_bar": utc("2024-02-01 08:00")}])
    frames = {
        "bars_1h": market,
        "funding": funding,
        "open_interest_1h": oi,
        "klines_1m_events": minutes,
        "notices": notices,
        "contracts": classification.contracts_frame(market, [info]),
        "terminations": terms,
        "exits": exits,
        "membership": membership,
    }
    settlements = {
        "XUSDT": [(utc(X_SETTLED), utc(X_RESUMED))],
        "YUSDT": [],
        "ZUSDT": [
            (utc(Z_SETTLED[0]), utc(Z_RESUMED[0])),
            (utc(Z_SETTLED[1]), utc(Z_RESUMED[1])),
        ],
    }
    return frames, settlements


def assert_no_future_names(name: str, frame: pd.DataFrame) -> None:
    """The leak invariant (R-LIFE-NAMES): no name encodes a day later than its row's own time."""

    column = TIMES[name]
    named = frame[frame["symbol"].str.contains("@", regex=False)]
    if named.empty:
        return
    days = pd.to_datetime(named["symbol"].str.split("@").str[1], format="%Y%m%d", utc=True)
    late = named[(named[column] < days).to_numpy()]
    assert late.empty, f"{name}: names dated after their rows:\n{late.head()}"
    if "notice_id" in named.columns:
        ids = named.loc[named["notice_id"].str.startswith("adj-"), "notice_id"]
        assert all(
            identifier.split("-", 1)[1].rsplit("-", 1)[0] in set(named["symbol"])
            for identifier in ids
        )


def assert_no_future_settlement_names(settlements: dict) -> None:
    for key, spans in settlements.items():
        if "@" in key:
            day = pd.Timestamp(key.split("@")[1], tz="UTC")
            assert all(start >= day for start, _ in spans), key


def test_later_lives_are_named_for_the_day_they_began():
    assert life_name("AIAUSDT", utc("2026-01-20 11:00")) == "AIAUSDT@20260120"
    assert life_name("XUSDT", utc("2024-04-10 23:30")) == "XUSDT@20240410"
    assert life_name("XUSDT", pd.Timestamp("2024-04-11 01:00", tz="Asia/Tokyo")) == "XUSDT@20240410"
    assert life_ticker("AIAUSDT@20260120") == "AIAUSDT"
    assert life_ticker("BTCUSDT") == "BTCUSDT"
    with pytest.raises(ValueError, match="life name"):
        life_ticker("BTCUSDT@2024")
    _, settlements = relisted()
    lives = lives_of(settlements)
    assert sorted(lives) == ["XUSDT", "ZUSDT"]  # Y never came back
    assert [(life.name, life.start, life.end, life.settled_at) for life in lives["ZUSDT"]] == [
        ("ZUSDT", None, utc(Z_RESUMED[0]), utc(Z_SETTLED[0])),
        ("ZUSDT@20240220", utc(Z_RESUMED[0]), utc(Z_RESUMED[1]), utc(Z_SETTLED[1])),
        ("ZUSDT@20240401", utc(Z_RESUMED[1]), None, None),
    ]
    # A final settlement without a resumption ends the latest life; it opens no new one.
    final = {
        "BUSDT": [
            (utc("2023-02-11 04:00"), utc("2023-02-22 14:00")),
            (utc("2025-03-17 09:00"), None),
        ]
    }
    assert [(life.name, life.settled_at) for life in lives_of(final)["BUSDT"]] == [
        ("BUSDT", utc("2023-02-11 04:00")),
        ("BUSDT@20230222", utc("2025-03-17 09:00")),
    ]


def test_current_life_is_the_latest_lifes_name():
    _, settlements = relisted()
    assert current_life("XUSDT", settlements) == "XUSDT@20240410"
    assert current_life("ZUSDT", settlements) == "ZUSDT@20240401"
    assert current_life("ZUSDT@20240220", settlements) == "ZUSDT@20240401"
    assert current_life("YUSDT", settlements) == "YUSDT"
    assert current_life("BTCUSDT", settlements) == "BTCUSDT"  # never settled at all


def test_split_lives_keeps_the_first_life_plain_and_names_each_later_life():
    frames, settlements = relisted()
    split = split_lives(frames, settlements)
    for name, frame in split.frames.items():
        validate_table(name, frame)
        if name != "contracts":
            pd.testing.assert_frame_equal(
                frame, expected_split(name, frames[name]), check_names=False
            )
        assert_no_future_names(name, frame)
    assert split.dropped["funding"] == {"XUSDT": 1, "ZUSDT": 2}
    assert not any(split.dropped[name] for name in split.dropped if name != "funding")
    # Funding only: open interest and the 1m minutes inside a gap keep the earlier life's name.
    oi = split.frames["open_interest_1h"]
    assert oi.loc[oi["hour"] == utc("2024-03-25"), "symbol"].tolist() == ["XUSDT"]
    assert oi.loc[oi["hour"] == utc("2024-03-28"), "symbol"].tolist() == ["ZUSDT@20240220"]
    minutes = split.frames["klines_1m_events"]
    gap = minutes[minutes["trades"] == 0]
    assert len(gap) == 6
    assert gap.groupby("notice_id")["symbol"].unique().map(list).to_dict() == {
        "aaaa": ["XUSDT"],
        "z111": ["ZUSDT@20240220"],
    }
    # N6: an adjudicated notice id carries the name of the life it belongs to, in every table.
    for name in ("notices", "exits", "klines_1m_events"):
        frame = split.frames[name]
        rows = frame[frame["notice_id"].str.startswith("adj-")]
        assert set(rows["notice_id"]) == {"adj-XUSDT@20240410-202405200800"}
        assert set(rows["symbol"]) == {"XUSDT@20240410"}

    contracts = split.frames["contracts"].set_index("symbol")
    assert contracts.index.tolist() == [
        "XUSDT",
        "XUSDT@20240410",
        "YUSDT",
        "ZUSDT",
        "ZUSDT@20240220",
        "ZUSDT@20240401",
    ]
    expected = {  # onboard, first bar, last real bar, archive only
        "XUSDT": ("2024-01-01", "2024-01-01", "2024-03-15 08:00", True),
        "XUSDT@20240410": (X_RESUMED, X_RESUMED, "2024-05-31 23:00", False),
        "ZUSDT": ("2024-01-01", "2024-01-01", "2024-02-01 08:00", True),
        "ZUSDT@20240220": (Z_RESUMED[0], Z_RESUMED[0], "2024-03-20 08:00", True),
        "ZUSDT@20240401": (Z_RESUMED[1], Z_RESUMED[1], "2024-05-31 23:00", False),
    }
    for symbol, (onboard, first, last, archive_only) in expected.items():
        row = contracts.loc[symbol]
        assert (row["onboard_time"], row["first_bar"], row["last_real_bar"]) == (
            utc(onboard),
            utc(first),
            utc(last),
        ), symbol
        assert bool(row["archive_only"]) is archive_only and bool(row["eligible"]), symbol
        assert row["base"] == symbol[0]
    pd.testing.assert_series_equal(
        contracts.loc["YUSDT"], frames["contracts"].set_index("symbol").loc["YUSDT"]
    )

    assert split.settlements == {
        "XUSDT": [(utc(X_SETTLED), utc(X_RESUMED))],
        "XUSDT@20240410": [],
        "YUSDT": [],
        "ZUSDT": [
            (utc(Z_SETTLED[0]), utc(Z_RESUMED[0])),
            (utc(Z_SETTLED[1]), utc(Z_RESUMED[1])),
        ],
        "ZUSDT@20240220": [(utc(Z_SETTLED[1]), utc(Z_RESUMED[1]))],
        "ZUSDT@20240401": [],
    }
    assert_no_future_settlement_names(split.settlements)
    # A builder over the raw (plain-ticker) archives reads every ticker's intervals back.
    assert plain_settlements(split.settlements) == settlements
    notices = notices_from_frame(split.frames["notices"])
    assert pending_at(notices, utc("2024-03-14")) == {"XUSDT", "YUSDT", "ZUSDT@20240220"}
    assert pending_at(notices, utc("2024-05-21")) == {"XUSDT@20240410", "YUSDT"}


def test_split_lives_is_idempotent():
    frames, settlements = relisted()
    # The first life keeps the ticker's original onboarding, even before its first bar.
    contracts = frames["contracts"].copy()
    contracts.loc[contracts["symbol"] == "XUSDT", "onboard_time"] = utc("2023-12-25")
    frames["contracts"] = contracts
    once = split_lives(frames, settlements)
    assert once.frames["contracts"].set_index("symbol").loc["XUSDT", "onboard_time"] == utc(
        "2023-12-25"
    )
    twice = split_lives(once.frames, once.settlements)
    for name, frame in once.frames.items():
        pd.testing.assert_frame_equal(twice.frames[name], frame)
        assert twice.frames[name] is frame, name  # nothing to change: the same frame back
    assert twice.settlements == once.settlements
    assert set(twice.renamed.values()) == {0}
    assert not any(twice.dropped.values())


def old_scheme(frames: dict[str, pd.DataFrame], settlements: dict) -> tuple[dict, dict]:
    """The same tables split the way round 1 did (R-RELISTED-LIVES before R-LIFE-NAMES): each
    EARLIER life named for the day it SETTLED, the current life plain, gap rows kept."""

    old = {
        "XUSDT": ((X_RESUMED, "XUSDT@20240315"),),
        "ZUSDT": ((Z_RESUMED[0], "ZUSDT@20240201"), (Z_RESUMED[1], "ZUSDT@20240320")),
    }

    def name(symbol: str, when: pd.Timestamp) -> str:
        for stop, life in old.get(symbol, ()):
            if when < utc(stop):
                return life
        return symbol

    out = {}
    for table_name, frame in frames.items():
        if table_name == "contracts":
            continue
        column = TIMES[table_name]
        rows = frame.copy()
        rows["symbol"] = pd.Series(
            [name(s, t) for s, t in zip(rows["symbol"], rows[column], strict=True)],
            index=rows.index,
            dtype="str",
        )
        spec = (
            datasets.SPECS[table_name]
            if table_name in datasets.SPECS
            else snapshot.EXTRA_TABLES[table_name]
        )
        out[table_name] = validate_table(
            table_name, rows.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
        )
    plain = frames["contracts"].set_index("symbol")
    rows = []
    for symbol, row in plain.iterrows():
        base = {"symbol": symbol, **row.to_dict()}
        if symbol == "XUSDT":
            rows.append(
                {
                    **base,
                    "onboard_time": utc(X_RESUMED),
                    "first_bar": utc(X_RESUMED),
                    "last_real_bar": utc("2024-05-31 23:00"),
                }
            )
            rows.append(
                {
                    **base,
                    "symbol": "XUSDT@20240315",
                    "first_bar": utc("2024-01-01"),
                    "last_real_bar": utc("2024-03-15 08:00"),
                    "archive_only": True,
                }
            )
        elif symbol == "ZUSDT":
            rows.append(
                {
                    **base,
                    "onboard_time": utc(Z_RESUMED[1]),
                    "first_bar": utc(Z_RESUMED[1]),
                    "last_real_bar": utc("2024-05-31 23:00"),
                }
            )
            rows.append(
                {
                    **base,
                    "symbol": "ZUSDT@20240201",
                    "first_bar": utc("2024-01-01"),
                    "last_real_bar": utc("2024-02-01 08:00"),
                    "archive_only": True,
                }
            )
            rows.append(
                {
                    **base,
                    "symbol": "ZUSDT@20240320",
                    "onboard_time": utc(Z_RESUMED[0]),
                    "first_bar": utc(Z_RESUMED[0]),
                    "last_real_bar": utc("2024-03-20 08:00"),
                    "archive_only": True,
                }
            )
        else:
            rows.append(base)
    out["contracts"] = table("contracts", rows)
    old_settlements = {
        **settlements,
        "XUSDT@20240315": [(utc(X_SETTLED), utc(X_RESUMED))],
        "ZUSDT@20240201": [(utc(Z_SETTLED[0]), utc(Z_RESUMED[0]))],
        "ZUSDT@20240320": [(utc(Z_SETTLED[1]), utc(Z_RESUMED[1]))],
    }
    return out, old_settlements


def test_round_one_names_migrate_to_the_new_names():
    frames, settlements = relisted()
    old_frames, old_settlements = old_scheme(frames, settlements)
    assert "XUSDT@20240315" in set(old_frames["bars_1h"]["symbol"])
    new = split_lives(frames, settlements)
    migrated = split_lives(old_frames, old_settlements)
    for name, frame in new.frames.items():
        pd.testing.assert_frame_equal(migrated.frames[name], frame, check_names=False)
    assert migrated.settlements == new.settlements
    assert migrated.dropped == new.dropped
    again = split_lives(migrated.frames, migrated.settlements)
    assert set(again.renamed.values()) == {0} and not any(again.dropped.values())


def test_the_gap_runs_from_the_settlement_to_the_resumption():
    """R-LIVES-GAP's interval is ``[settled_at, resumed_at)``: a funding row at the settlement
    instant is dropped, one at the resumption is the later life's first."""

    _, settlements = relisted()
    before = utc(X_SETTLED) - pd.Timedelta(microseconds=1)
    times = [before, utc(X_SETTLED), utc(X_RESUMED)]
    funding = table(
        "funding",
        [
            {
                "funding_time": when,
                "hour": when.floor("h"),
                "symbol": "XUSDT",
                "rate": 0.0001,
                "mark_price": 1.0,
                "interval_hours": 8.0,
                "source": "archive",
            }
            for when in times
        ],
    )
    split = split_lives({"funding": funding}, settlements)
    assert split.dropped["funding"] == {"XUSDT": 1}
    kept = split.frames["funding"]
    assert kept["funding_time"].tolist() == [before, utc(X_RESUMED)]
    assert kept["symbol"].tolist() == ["XUSDT", "XUSDT@20240410"]


def funding_rows(rows: list[tuple[str, str]]) -> pd.DataFrame:
    return table(
        "funding",
        [
            {
                "funding_time": utc(when),
                "hour": utc(when).floor("h"),
                "symbol": symbol,
                "rate": 0.0001,
                "mark_price": 1.0,
                "interval_hours": 8.0,
                "source": "archive",
            }
            for symbol, when in rows
        ],
    )


X_FINAL, W_FINAL = "2024-05-20 09:00", "2024-03-01 09:00"


def test_funding_after_a_final_settlement_is_dropped():
    """R-FUNDING-AFTER-FINAL: a final settlement (no resumption) opens ``[settled_at, +inf)``.
    Funding rows there are phantoms of archives that ran on: dropped and counted for every ticker,
    relisted (X's later life) or not (W). Funding only: open interest there is kept."""

    settlements = {
        "XUSDT": [(utc(X_SETTLED), utc(X_RESUMED)), (utc(X_FINAL), None)],
        "WUSDT": [(utc(W_FINAL), None)],
        "YUSDT": [],
    }
    funding = funding_rows(
        [
            ("XUSDT", "2024-03-15 08:00:00.005"),
            ("XUSDT", "2024-03-20 00:00"),  # in X's gap
            ("XUSDT", "2024-05-20 08:00:00.005"),  # X's later life, before its final settlement
            ("XUSDT", "2024-05-20 16:00:00.005"),  # after it
            ("XUSDT", "2024-06-19 08:00:00.003"),
            ("WUSDT", "2024-03-01 08:59:59.999"),
            ("WUSDT", W_FINAL),  # at the settlement instant: [settled_at, ...
            ("WUSDT", "2024-03-01 16:00:00.004"),
            ("YUSDT", "2024-06-19 08:00:00.003"),  # never settled: kept
        ]
    )
    oi = table(
        "open_interest_1h",
        [
            {
                "hour": utc(hour),
                "symbol": symbol,
                "oi": 1.0,
                "oi_value": 1.0,
                "n_obs": 12,
                "available_time": utc(hour) + pd.Timedelta(minutes=70),
            }
            for symbol, hour in [("WUSDT", "2024-03-02 00:00"), ("XUSDT", "2024-06-01 00:00")]
        ],
    )
    split = split_lives({"funding": funding, "open_interest_1h": oi}, settlements)
    assert split.dropped["funding"] == {"WUSDT": 2, "XUSDT": 3}  # X: 1 in the gap, 2 after
    assert split.dropped_after_final["funding"] == {"WUSDT": 2, "XUSDT": 2}
    kept = split.frames["funding"]
    assert list(zip(kept["symbol"], kept["funding_time"], strict=True)) == [
        ("WUSDT", utc("2024-03-01 08:59:59.999")),
        ("XUSDT", utc("2024-03-15 08:00:00.005")),
        ("XUSDT@20240410", utc("2024-05-20 08:00:00.005")),
        ("YUSDT", utc("2024-06-19 08:00:00.003")),
    ]
    assert split.dropped["open_interest_1h"] == {}  # funding only
    assert split.frames["open_interest_1h"]["symbol"].tolist() == ["WUSDT", "XUSDT@20240410"]
    again = split_lives(dict(split.frames), split.settlements)
    assert again.frames["funding"] is split.frames["funding"]
    assert not any(again.dropped.values()) and not any(again.dropped_after_final.values())


def test_build_lives_logs_funding_dropped_after_a_final_settlement(tmp_path: Path):
    settlements = {"WUSDT": [(utc(W_FINAL), None)], "YUSDT": []}
    funding = funding_rows(
        [
            ("WUSDT", "2024-03-01 08:00:00.005"),
            ("WUSDT", "2024-03-01 16:00:00.004"),
            ("WUSDT", "2024-03-02 00:00:00.004"),
            ("YUSDT", "2024-03-02 00:00:00.004"),
        ]
    )
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"funding": funding}, settlements)
    before = sha256(canonical / "funding.parquet")
    lines: list[str] = []
    first = build_lives(canonical, log=lines.append)
    assert first.status == 0 and first.report["changed"] == ["funding"]
    entry = first.report["tables"]["funding"]
    assert entry["dropped"] == entry["dropped_after_final"] == {"WUSDT": 2}
    assert (entry["rows_before"], entry["rows_after"]) == (4, 2)
    assert entry["sha256_before"] == before != entry["sha256_after"]
    assert any("after a final settlement: 2" in line for line in lines)
    assert read_log(canonical)[0]["tables"]["funding"]["dropped_after_final"] == {"WUSDT": 2}
    second = build_lives(canonical, log=lambda line: None)
    assert second.report["changed"] == []
    assert second.report["tables"]["funding"]["dropped_after_final"] == {}
    assert sha256(canonical / "funding.parquet") == entry["sha256_after"]


def test_a_life_entry_holds_only_the_settlement_that_ended_that_life():
    s1, r1, s2, r2, s3 = (
        utc(when) for when in ("2023-01-10", "2023-02-01", "2023-06-10", "2023-07-01", "2024-01-10")
    )
    settled = life_settlements({"CUSDT": [(s1, r1), (s2, r2), (s3, None)]})
    assert settled == {
        "CUSDT": [(s1, r1), (s2, r2), (s3, None)],
        "CUSDT@20230201": [(s2, r2)],
        "CUSDT@20230701": [(s3, None)],
    }
    assert plain_settlements(settled) == {"CUSDT": [(s1, r1), (s2, r2), (s3, None)]}
    assert current_life("CUSDT", settled) == "CUSDT@20230701"


def test_merge_lives_reads_every_life_as_its_ticker_again():
    frames, settlements = relisted()
    plain = frames["bars_1h"]
    split = split_lives({"bars_1h": plain}, settlements).frames["bars_1h"]
    merged, had_lives = merge_lives(split)
    assert had_lives
    pd.testing.assert_frame_equal(merged, plain)
    same, had_lives = merge_lives(plain)
    assert same is plain and not had_lives
    clash = pd.concat([split, split[split["symbol"] == "XUSDT@20240410"].head(1)])
    clash.loc[clash.index[-1], "symbol"] = "XUSDT"  # the ticker and its life at one hour
    with pytest.raises(ValueError, match="same hour"):
        merge_lives(clash.reset_index(drop=True))


def test_bars_inside_a_settled_resumed_gap_are_refused():
    frames, settlements = relisted()
    market = bars(
        trading("XUSDT", "2024-01-01", "2024-03-15 08:00"),
        trading("XUSDT", "2024-03-20 00:00", "2024-03-20 00:00", volume=0.0),  # a placeholder
        trading("XUSDT", X_RESUMED, "2024-05-31 23:00"),
    )
    with pytest.raises(ValueError, match="gap"):
        split_lives({"bars_1h": market}, settlements)


def test_plain_settlements_merges_either_naming_back():
    span = (utc(X_SETTLED), utc(X_RESUMED))
    assert plain_settlements({"XUSDT@20240315": [span]}) == {"XUSDT": [span]}  # round 1
    assert plain_settlements({"XUSDT": [span], "XUSDT@20240410": []}) == {"XUSDT": [span]}
    with pytest.raises(ValueError, match="overlap"):
        plain_settlements({"XUSDT": [(utc(X_SETTLED), None), span]})


def test_contracts_split_needs_the_bars():
    frames, settlements = relisted()
    with pytest.raises(ValueError, match="bars_1h"):
        split_lives({"contracts": frames["contracts"]}, settlements)


def write_canonical(directory: Path, frames: dict[str, pd.DataFrame], settlements: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, frame in frames.items():  # as the builds write them
        frame.to_parquet(directory / f"{name}.parquet", compression="zstd", index=False)
    (directory / "settlements.json").write_text(
        json.dumps(lifecycle.settlements_json(settlements)), encoding="utf-8"
    )


def read_log(directory: Path) -> list[dict]:
    return [json.loads(line) for line in (directory / "lives_log.jsonl").read_text().splitlines()]


def test_build_lives_rewrites_what_exists_skips_what_does_not_and_logs_every_run(tmp_path: Path):
    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    present = {
        name: frames[name]
        for name in ("bars_1h", "funding", "notices", "contracts", "terminations")
    }
    write_canonical(canonical, present, settlements)
    before = {
        name: hashlib.sha256((canonical / f"{name}.parquet").read_bytes()).hexdigest()
        for name in present
    }
    first = build_lives(canonical, log=lambda line: None)
    assert first.status == 0, first.report
    assert first.report["skipped"] == [
        "open_interest_1h",
        "klines_1m_events",
        "exits",
        "membership",
    ]
    assert sorted(first.report["changed"]) == [
        "bars_1h",
        "contracts",
        "funding",
        "notices",
        "settlements.json",
    ]  # Z's termination lies in its first life: it keeps the plain ticker
    expected = split_lives(present, settlements)
    for name in present:
        written = validate_table(name, pd.read_parquet(canonical / f"{name}.parquet"))
        pd.testing.assert_frame_equal(written, expected.frames[name])
    assert read_settlements(canonical / "settlements.json") == expected.settlements
    assert first.report["tables"]["funding"]["dropped"] == {"XUSDT": 1, "ZUSDT": 2}
    digests = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in canonical.iterdir()
        if path.suffix in (".parquet", ".json") and path.name != "lives_report.json"
    }
    second = build_lives(canonical, log=lambda line: None)
    assert second.status == 0 and second.report["changed"] == []
    assert digests == {
        name: hashlib.sha256((canonical / name).read_bytes()).hexdigest() for name in digests
    }
    # The provenance log keeps every run, and never rewrites an earlier record.
    log = read_log(canonical)
    assert [record["changed"] for record in log] == [first.report["changed"], []]
    bars_record = log[0]["tables"]["bars_1h"]
    assert bars_record["sha256_before"] == before["bars_1h"]
    assert bars_record["sha256_after"] == digests["bars_1h.parquet"] != before["bars_1h"]
    assert log[1]["tables"]["bars_1h"]["sha256_before"] == digests["bars_1h.parquet"]
    assert log[0]["tables"]["funding"]["dropped"] == {"XUSDT": 1, "ZUSDT": 2}
    assert log[0]["skipped"] == first.report["skipped"]
    first_line = (canonical / "lives_log.jsonl").read_text().splitlines()[0]
    build_lives(canonical, log=lambda line: None)
    assert (canonical / "lives_log.jsonl").read_text().splitlines()[0] == first_line


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def clipped_receipt(directory: Path, digest: str) -> None:
    """A ``bars_report.json`` recording the clipped bars the bars build wrote."""

    receipt = {"outputs": {"bars_1h.parquet": {"rows": 1, "sha256": digest}}}
    (directory / "bars_report.json").write_text(json.dumps(receipt), encoding="utf-8")


def test_build_lives_records_the_funding_chain_first_link(tmp_path: Path):
    """The first lives run after a funding build records that it read exactly the file the funding
    build's report names; later runs link through the log (Task 7 M5)."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"funding": frames["funding"]}, settlements)
    built = sha256(canonical / "funding.parquet")
    assert build_lives(canonical, log=lambda line: None).report["funding_chain"] == {
        "reported": None,
        "before": built,
        "reported_is_input": False,
    }  # no funding_report.json: nothing to link to

    write_canonical(canonical, {"funding": frames["funding"]}, settlements)
    receipt = {"outputs": {"funding.parquet": {"rows": 1, "sha256": built}}}
    (canonical / "funding_report.json").write_text(json.dumps(receipt), encoding="utf-8")
    first = build_lives(canonical, log=lambda line: None).report
    assert first["funding_chain"] == {
        "reported": built,
        "before": built,
        "reported_is_input": True,
    }
    second = build_lives(canonical, log=lambda line: None).report
    assert second["funding_chain"]["reported_is_input"] is False
    assert second["funding_chain"]["before"] == first["tables"]["funding"]["sha256_after"]
    records = read_log(canonical)
    assert [record["funding_chain"]["reported_is_input"] for record in records] == [
        False,
        True,
        False,
    ]


def test_build_lives_records_the_bars_chain(tmp_path: Path):
    """N5: raw -> clipped -> split. The record ties the bars it leaves to the clipped bars of
    ``bars_report.json``: merged back to their tickers, they are those bars byte for byte."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"bars_1h": frames["bars_1h"]}, settlements)
    clipped = sha256(canonical / "bars_1h.parquet")
    clipped_receipt(canonical, clipped)
    lines: list[str] = []
    report = build_lives(canonical, log=lines.append).report
    split = sha256(canonical / "bars_1h.parquet")
    assert split != clipped
    assert report["bars_chain"] == {
        "clipped": clipped,
        "before": clipped,
        "after": split,
        "clipped_is_input": True,
        "merged": clipped,
        "merged_is_clipped": True,
    }
    assert read_log(canonical)[0]["bars_chain"] == report["bars_chain"]
    assert any(line.startswith("bars chain:") and clipped in line for line in lines)
    # A run on split bars holds the chain all the same: nothing in between needs a record.
    again = build_lives(canonical, log=lambda line: None).report["bars_chain"]
    assert again == {**report["bars_chain"], "before": split, "clipped_is_input": False}


def test_the_bars_chain_survives_the_migration_from_round_one_names(tmp_path: Path):
    """The real canonical bars were split under round-one names before the log existed. The
    migration's record still ties them to the clipped bars."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    old_frames, old_settlements = old_scheme(frames, settlements)
    write_canonical(canonical, {"bars_1h": frames["bars_1h"]}, settlements)
    clipped = sha256(canonical / "bars_1h.parquet")
    write_canonical(canonical, {"bars_1h": old_frames["bars_1h"]}, old_settlements)
    round_one = sha256(canonical / "bars_1h.parquet")
    clipped_receipt(canonical, clipped)
    chain = build_lives(canonical, log=lambda line: None).report["bars_chain"]
    assert chain["before"] == round_one and not chain["clipped_is_input"]
    assert chain["merged"] == clipped and chain["merged_is_clipped"]


def test_bars_changed_after_the_clip_break_the_chain(tmp_path: Path):
    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    market = frames["bars_1h"].copy()
    market.loc[0, "close"] = market.loc[0, "close"] + 1.0  # edited after the bars build
    write_canonical(canonical, {"bars_1h": frames["bars_1h"]}, settlements)
    clipped = sha256(canonical / "bars_1h.parquet")
    write_canonical(canonical, {"bars_1h": market}, settlements)
    clipped_receipt(canonical, clipped)
    lines: list[str] = []
    result = build_lives(canonical, log=lines.append)
    chain = result.report["bars_chain"]
    assert result.status == 0  # the snapshot build decides; the record says
    assert chain["clipped"] == clipped and chain["merged"] != clipped
    assert not chain["merged_is_clipped"] and not chain["clipped_is_input"]
    assert any(line.startswith("WARNING bars chain") for line in lines)
    (canonical / "bars_report.json").write_text(json.dumps({"outputs": []}), encoding="utf-8")
    chain = build_lives(canonical, log=lambda line: None).report["bars_chain"]
    assert chain["clipped"] is None and not chain["merged_is_clipped"]
    (canonical / "bars_report.json").unlink()
    chain = build_lives(canonical, log=lambda line: None).report["bars_chain"]
    assert chain["clipped"] is None and not chain["clipped_is_input"]


def test_lives_after_late_tables_splits_only_their_rows(tmp_path: Path):
    """R-EVENTS-AFTER-UNIVERSE: the 1m events and open interest are built after the first lives
    run. That run skips them and says so; the next run splits only their rows (an OI row in a gap
    keeps the earlier life's name) and leaves every table already split exactly as it was."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    early = {
        name: frames[name]
        for name in ("bars_1h", "funding", "notices", "contracts", "terminations")
    }
    write_canonical(canonical, early, settlements)
    lines: list[str] = []
    first = build_lives(canonical, log=lines.append)
    assert first.status == 0
    assert {"open_interest_1h", "klines_1m_events"} <= set(first.report["skipped"])
    assert any(
        "skipped" in line and "open_interest_1h" in line and "klines_1m_events" in line
        for line in lines
    )
    split = {
        name: hashlib.sha256((canonical / f"{name}.parquet").read_bytes()).hexdigest()
        for name in early
    }
    settled = (canonical / "settlements.json").read_bytes()
    for name in ("open_interest_1h", "klines_1m_events"):  # built later, under plain tickers
        frames[name].to_parquet(canonical / f"{name}.parquet", index=False)
    second = build_lives(canonical, log=lambda line: None)
    assert second.status == 0
    assert sorted(second.report["changed"]) == ["klines_1m_events", "open_interest_1h"]
    assert {
        name: hashlib.sha256((canonical / f"{name}.parquet").read_bytes()).hexdigest()
        for name in early
    } == split
    assert (canonical / "settlements.json").read_bytes() == settled
    assert second.report["tables"]["open_interest_1h"]["dropped"] == {}  # funding only
    for name in ("open_interest_1h", "klines_1m_events"):
        written = validate_table(name, pd.read_parquet(canonical / f"{name}.parquet"))
        pd.testing.assert_frame_equal(
            written, expected_split(name, frames[name]), check_names=False
        )
        assert_no_future_names(name, written)
    assert build_lives(canonical, log=lambda line: None).report["changed"] == []


def test_lives_after_the_events_build_leaves_the_minutes_alone(tmp_path: Path):
    """R-LIVES-GAP drops funding rows only. The events build runs after ``lives`` and names each
    fetched minute for the (split) notice that requested it; a zero-trade minute inside a
    settled->resumed gap stays on the earlier life's name, the plain ticker for a first life. The
    next ``lives`` run changes nothing in ``klines_1m_events``."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    early = {
        name: frames[name]
        for name in ("bars_1h", "funding", "notices", "contracts", "terminations")
    }
    write_canonical(canonical, early, settlements)
    assert build_lives(canonical, log=lambda line: None).status == 0

    def plain_id(notice_id: str) -> str:
        if not notice_id.startswith("adj-"):
            return notice_id
        symbol, stamp = notice_id.removeprefix("adj-").rsplit("-", 1)
        return f"adj-{life_ticker(symbol)}-{stamp}"

    notices = pd.read_parquet(canonical / "notices.parquet")
    owner = {
        (plain_id(notice_id), life_ticker(symbol)): (notice_id, symbol)
        for notice_id, symbol in zip(notices["notice_id"], notices["symbol"], strict=True)
    }
    events = frames["klines_1m_events"].copy()
    named = [
        owner[(notice_id, symbol)]
        for notice_id, symbol in zip(events["notice_id"], events["symbol"], strict=True)
    ]
    events["notice_id"] = pd.Series([n for n, _ in named], index=events.index, dtype="str")
    events["symbol"] = pd.Series([s for _, s in named], index=events.index, dtype="str")
    key = list(datasets.SPECS["klines_1m_events"].key)
    events = validate_table(
        "klines_1m_events", events.sort_values(key, kind="stable").reset_index(drop=True)
    )
    gap = events[events["trades"] == 0]
    assert gap.groupby("notice_id")["symbol"].unique().map(list).to_dict() == {
        "aaaa": ["XUSDT"],  # X's first life: the plain ticker
        "z111": ["ZUSDT@20240220"],  # Z's second life, which the gap ended
    }
    events.to_parquet(canonical / "klines_1m_events.parquet", compression="zstd", index=False)
    before = sha256(canonical / "klines_1m_events.parquet")
    result = build_lives(canonical, log=lambda line: None)
    assert result.status == 0 and result.report["changed"] == []
    entry = result.report["tables"]["klines_1m_events"]
    assert (entry["renamed"], entry["dropped"], entry["rows_after"]) == (0, {}, len(events))
    assert sha256(canonical / "klines_1m_events.parquet") == before
    pd.testing.assert_frame_equal(
        events, expected_split("klines_1m_events", frames["klines_1m_events"]), check_names=False
    )


def test_build_lives_stops_cleanly_on_a_bar_inside_a_gap(tmp_path: Path):
    """Bars inside a settled->resumed gap mean the bars were not clipped: the run stops with
    status 3, records why and rewrites nothing."""

    frames, settlements = relisted()
    market = bars(
        trading("XUSDT", "2024-01-01", "2024-03-15 08:00"),
        trading("XUSDT", "2024-03-20 00:00", "2024-03-20 00:00", volume=0.0),  # not clipped
        trading("XUSDT", X_RESUMED, "2024-05-31 23:00"),
    )
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"bars_1h": market, "funding": frames["funding"]}, settlements)
    before = {path.name: sha256(path) for path in canonical.iterdir()}
    lines: list[str] = []
    result = build_lives(canonical, log=lines.append)
    assert result.status == 3
    assert any("gap" in error for error in result.report["errors"])
    assert any(line.startswith("STOP") for line in lines)
    assert {name: sha256(canonical / name) for name in before} == before
    assert [record["status"] for record in read_log(canonical)] == [3]
    assert json.loads((canonical / "lives_report.json").read_text())["status"] == 3
    cli = load_cli()
    arguments = ["lives", "--canonical", str(canonical), "--log", str(tmp_path / "lives.log")]
    assert cli.main(arguments) == 3


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"), TypeError("bad")])
def test_build_lives_records_a_run_that_fails_after_rewriting_a_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
):
    """A failure after the bars were rewritten (a full disk, say) still leaves the run's report and
    log record, naming the table it rewrote, so the next record's sha256_before has its link."""

    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    write_canonical(
        canonical, {"bars_1h": frames["bars_1h"], "funding": frames["funding"]}, settlements
    )
    real = lifecycle._write_parquet
    calls: list[str] = []

    def write(frame: pd.DataFrame, path: Path) -> dict:
        calls.append(path.name)
        if path.name == "funding.parquet":
            raise failure
        return real(frame, path)

    monkeypatch.setattr(lifecycle, "_write_parquet", write)
    lines: list[str] = []
    result = build_lives(canonical, log=lines.append)

    assert calls == ["bars_1h.parquet", "funding.parquet"]
    assert result.status == 3
    assert result.report["errors"] == [f"{type(failure).__name__}: {failure}"]
    assert result.report["changed"] == ["bars_1h"]
    bars_entry = result.report["tables"]["bars_1h"]
    assert bars_entry["sha256_after"] == sha256(canonical / "bars_1h.parquet")
    assert any(line.startswith("STOP") for line in lines)
    assert json.loads((canonical / "lives_report.json").read_text())["status"] == 3
    (record,) = read_log(canonical)
    assert record["status"] == 3 and record["changed"] == ["bars_1h"]


def test_build_lifecycle_records_an_os_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An OSError inside the lifecycle build is a status-3 report, not an escape that leaves the
    previous report naming tables the build just deleted."""

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(lifecycle, "_build_lifecycle", fail)
    inputs = lifecycle_inputs(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "lifecycle_report.json").write_text(json.dumps({"status": 0}), encoding="utf-8")
    result = build_lifecycle(inputs, out, log=lambda line: None)
    assert result.status == 3
    assert result.report["errors"] == ["OSError: [Errno 5] Input/output error"]
    assert json.loads((out / "lifecycle_report.json").read_text())["status"] == 3


def test_build_lives_needs_the_bars_to_split_contracts(tmp_path: Path):
    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"contracts": frames["contracts"]}, settlements)
    before = sha256(canonical / "contracts.parquet")
    result = build_lives(canonical, log=lambda line: None)
    assert result.status == 2
    assert result.report["errors"] == ["contracts without bars_1h"]
    assert result.report["changed"] == []
    assert sha256(canonical / "contracts.parquet") == before


def test_build_lives_without_settlements_says_so_in_its_report(tmp_path: Path):
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    # The report of a run made before the log existed opens the log, marked as recovered.
    (canonical / "lives_report.json").write_text(json.dumps({"status": 0}), encoding="utf-8")
    result = build_lives(canonical, log=lambda line: None)
    assert result.status == 2
    assert json.loads((canonical / "lives_report.json").read_text())["status"] == 2  # not stale
    log = [(record.get("recovered_from"), record["status"]) for record in read_log(canonical)]
    assert log == [("lives_report.json", 0), (None, 2)]
    build_lives(canonical, log=lambda line: None)  # the log exists: nothing is recovered again
    assert [record["status"] for record in read_log(canonical)] == [0, 2, 2]


def test_lifecycle_after_lives_keeps_the_split(tmp_path: Path):
    inputs = lifecycle_inputs(tmp_path, adjudications=[TOMO_RULING])
    canonical = tmp_path / "canonical"
    assert build_lifecycle(inputs, canonical, log=lambda line: None).status == 0
    assert build_lives(canonical, log=lambda line: None).status == 0
    split = {
        name: pd.read_parquet(canonical / name)
        for name in ("notices.parquet", "contracts.parquet", "terminations.parquet")
    }
    assert set(split["contracts.parquet"]["symbol"]) >= {"XUSDT", "XUSDT@20240410"}
    assert set(split["notices.parquet"]["symbol"]) == {"XUSDT", "YUSDT"}  # both in X's first life
    settled = read_settlements(canonical / "settlements.json")
    # The bars now hold life names; a second lifecycle build reads them and writes the same split.
    assert build_lifecycle(inputs, canonical, log=lambda line: None).status == 0
    for name, frame in split.items():
        pd.testing.assert_frame_equal(pd.read_parquet(canonical / name), frame)
    assert read_settlements(canonical / "settlements.json") == settled
    assert build_lives(canonical, log=lambda line: None).report["changed"] == []


def test_cli_lives_splits_the_canonical_tables_once(tmp_path: Path):
    frames, settlements = relisted()
    canonical = tmp_path / "canonical"
    write_canonical(canonical, {"bars_1h": frames["bars_1h"]}, settlements)
    cli = load_cli()
    assert {"lifecycle", "lives"} <= set(cli.COMMANDS)
    arguments = ["lives", "--canonical", str(canonical), "--log", str(tmp_path / "lives.log")]
    assert cli.main(arguments) == 0
    names = set(pd.read_parquet(canonical / "bars_1h.parquet")["symbol"])
    assert names == {
        "XUSDT",
        "XUSDT@20240410",
        "YUSDT",
        "ZUSDT",
        "ZUSDT@20240220",
        "ZUSDT@20240401",
    }
    assert cli.main(arguments) == 0
    report = json.loads((canonical / "lives_report.json").read_text())
    assert report["changed"] == [] and report["status"] == 0


CANONICAL = REPO / "data" / "top40v8" / "canonical"


@pytest.mark.skipif(
    not (CANONICAL / "settlements.json").is_file(), reason="no canonical data in this checkout"
)
def test_no_canonical_name_encodes_a_date_after_its_row():
    """The leak invariant on the real canonical tables: every life name is the latest-known
    naming of R-LIFE-NAMES, and no name is dated after its row's own time."""

    settlements = read_settlements(CANONICAL / "settlements.json")
    names = {
        life.name
        for ticker_lives in lives_of(settlements).values()
        for life in ticker_lives
        if life.start is not None
    }
    assert_no_future_settlement_names(settlements)
    assert {key for key in settlements if "@" in key} == names
    for name, column in TIMES.items():
        path = CANONICAL / f"{name}.parquet"
        if not path.is_file():
            continue
        columns = ["symbol", column] + (
            ["notice_id"] if name in ("notices", "exits", "klines_1m_events") else []
        )
        frame = pd.read_parquet(path, columns=columns)
        assert set(frame.loc[frame["symbol"].str.contains("@", regex=False), "symbol"]) <= names, (
            name
        )
        assert_no_future_names(name, frame)


@pytest.mark.skipif(
    not (CANONICAL / "settlements.json").is_file(), reason="no canonical data in this checkout"
)
def test_no_canonical_funding_lies_in_a_gap_or_after_a_final_settlement():
    """R-LIVES-GAP and R-FUNDING-AFTER-FINAL on the real canonical funding."""

    plain = plain_settlements(read_settlements(CANONICAL / "settlements.json"))
    funding = pd.read_parquet(CANONICAL / "funding.parquet", columns=["symbol", "funding_time"])
    tickers = funding["symbol"].str.split("@").str[0]
    for ticker, spans in plain.items():
        times = funding.loc[(tickers == ticker).to_numpy(), "funding_time"]
        for settled, resumed in spans:
            inside = (times >= settled) & (True if resumed is None else times < resumed)
            assert not inside.any(), (ticker, settled, resumed, times[inside].head(3).tolist())
