"""Task 35: the hourly live append (``desk/live_append.py``, ``scripts/top40v8_live_append.py``).

Every test seeds a forward store from a small frozen generation of a synthetic market
(``tests/fixtures/top40v8/live_market.py``) and appends through the real ``ProxyClient`` over
``httpx.MockTransport``: the same numbers continue past the generation's end, so the seam is
seamless and every alert a test sees is one it caused. The CLI tests run the script as a subprocess
whose every ``httpx.Client`` answers from the same market.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import live_market as lm

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.acquire import notices
from crypto_trade.tournament.v8.acquire.archives import ArchiveKey, archive_url, checksum_url
from crypto_trade.tournament.v8.bars import clip
from crypto_trade.tournament.v8.books import run_in_process
from crypto_trade.tournament.v8.datasets import STRING, TIMESTAMP, DatasetError
from crypto_trade.tournament.v8.desk import delist_watch, forward_store, live_append, notices_log
from crypto_trade.tournament.v8.desk.append_funding import LifeCut
from crypto_trade.tournament.v8.desk.append_terminations import stage_terminations
from crypto_trade.tournament.v8.desk.common import Recorder
from crypto_trade.tournament.v8.desk.forward_store import INCIDENTS, empty_frame
from crypto_trade.tournament.v8.desk.live_append import (
    RefusalError,
    TransientError,
    UniverseDivergenceError,
    append_live,
)
from crypto_trade.tournament.v8.lifecycle import (
    Notice,
    no_notice_terminations,
    notices_from_frame,
    split_lives,
    terminations,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk.api import Book, BookLimits, Position
from crypto_trade.tournament.v8.store import (
    APPEND_LOG,
    MANIFEST,
    OI_ARRAYS,
    CausalStore,
    GenerationError,
)

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "top40v8_live_append.py"
NOW = lm.BASE_END + pd.Timedelta(hours=1, minutes=5)
HOUR = pd.Timedelta(hours=1)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notices, "_sleep", lambda seconds: None)


@pytest.fixture
def market() -> lm.Market:
    return lm.Market(now=NOW)


@pytest.fixture
def gen(tmp_path: Path) -> Path:
    return lm.generation(tmp_path)


def append(gen: Path, fwd: Path, market: lm.Market, now: pd.Timestamp | None = None, **kwargs):
    if now is not None:
        market.now = now
    with market.proxy_client() as proxy:
        return append_live(
            gen, fwd, proxy=proxy, now=market.now, clock=lambda: market.now, **kwargs
        )


def column(store: CausalStore, symbol: str) -> int:
    return list(store.symbols).index(symbol)


def row(store: CausalStore, at: pd.Timestamp) -> int:
    return int((at - store.start) // HOUR)


def files(fwd: Path) -> dict[str, bytes]:
    return {name: (fwd / name).read_bytes() for name in (MANIFEST, APPEND_LOG)}


# --------------------------------------------------------------------------------------------------
# seeding and appending


def test_the_first_run_seeds_the_store_and_appends_the_closed_hour(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market)
    assert report.seeded and report.committed and report.exit_code == 0
    assert (report.previous_end, report.end) == (lm.BASE_END, lm.BASE_END + HOUR)
    assert report.oi_end == lm.BASE_END  # the 23:00 bucket became available at 00:10
    assert report.funding_end == lm.BASE_END + HOUR
    assert report.appended["bars_1h"] == len(lm.SYMBOLS)
    assert report.appended["funding"] == len(lm.SYMBOLS)  # the 00:00:00.005 settlements
    assert report.alerts == () and report.skipped == {}

    store = CausalStore.open(fwd, verify="appendlog")
    assert store.kind == "forward" and store.end == lm.BASE_END + HOUR
    expected = lm.bar_values("AAAUSDT", lm.BASE_END)
    for field in ("open", "high", "low", "close", "volume", "quote_volume", "trades"):
        got = store.raw_array(f"bars/{field}")[row(store, lm.BASE_END), column(store, "AAAUSDT")]
        assert got == expected[field], field

    # one more hour, then the causal answers: the hour before the seam and the first forward bar
    append(gen, fwd, market, now=NOW + HOUR)
    store = CausalStore.open(fwd, verify="appendlog")
    bars = store.bars("close", lm.BASE_END + HOUR, 2, ["AAAUSDT"])
    assert bars["AAAUSDT"].tolist() == [
        lm.bar_values("AAAUSDT", lm.BASE_END - HOUR)["close"],
        expected["close"],
    ]
    funding = store.funding(lm.BASE_END + HOUR, 1, ["AAAUSDT"])
    last = funding.iloc[-1]
    assert last["funding_time"] == lm.BASE_END + pd.Timedelta(milliseconds=5)
    assert last["interval_hours"] == 8.0
    assert last["rate"] == lm.funding_rate("AAAUSDT", lm.BASE_END)
    assert last["mark_price"] == lm.price("AAAUSDT", lm.BASE_END)
    # the seam: the API's OI bucket (period ends, converted) is the archive's (period starts)
    oi = store.raw_array("oi/oi")[row(store, lm.BASE_END - HOUR), column(store, "AAAUSDT")]
    assert oi == lm.oi_reading("AAAUSDT", lm.BASE_END)[0]

    bars_rows = forward_store.read_segments(fwd, "bars_1h")
    assert len(bars_rows) == 2 * len(lm.SYMBOLS)
    first_hour = bars_rows["open_time"] == lm.BASE_END
    assert (bars_rows.loc[first_hour, "available_time"] == NOW).all()
    assert (bars_rows.loc[~first_hour, "available_time"] == NOW + HOUR).all()
    oi_rows = forward_store.read_segments(fwd, "open_interest_1h")
    assert set(oi_rows["available_time"]) == {NOW, NOW + HOUR}  # the fetch, not hour + 1h + lag
    status = forward_store.read_segments(fwd, "contract_status").set_index("symbol")
    assert status.loc[lm.NEW_LISTING, "status"] == "PENDING_TRADING"


def test_append_is_idempotent(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    first = append(gen, fwd, market)
    before = files(fwd)
    segments = sorted(p.name for p in (fwd / forward_store.SEGMENT_DIR).iterdir())
    again = append(gen, fwd, market)
    assert not again.committed
    assert again.forward_id == first.forward_id
    assert files(fwd) == before
    assert sorted(p.name for p in (fwd / forward_store.SEGMENT_DIR).iterdir()) == segments
    assert set(again.appended.values()) == {0} and again.exit_code == 0

    later = append(gen, fwd, market, now=NOW + HOUR)
    assert later.committed and later.end == lm.BASE_END + 2 * HOUR
    snapshot = files(fwd)
    assert not append(gen, fwd, market).committed
    assert files(fwd) == snapshot
    CausalStore.open(fwd, kind="forward", verify=True)


def test_a_revision_is_never_rewritten_and_raises_an_alert(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    seam = lm.BASE_END - HOUR
    market.revised[("CCCUSDT", lm.ms(seam))] = {"volume": 1.0}  # a frozen bar, re-fetched
    first = append(gen, fwd, market)
    assert [(a.alert, a.key) for a in first.alerts] == [
        ("REVISION", f"bars|CCCUSDT|{seam.isoformat()}")
    ]
    assert first.exit_code == 4 and first.committed

    original = lm.bar_values("AAAUSDT", lm.BASE_END)["close"]
    market.revised[("AAAUSDT", lm.ms(lm.BASE_END))] = {"close": 99.0}
    market.rates[("BBBUSDT", lm.ms(lm.BASE_END))] = 0.5
    report = append(gen, fwd, market, now=NOW + HOUR)
    alerts = {(a.alert, a.key): a.detail for a in report.alerts}
    bar_key = ("REVISION", f"bars|AAAUSDT|{lm.BASE_END.isoformat()}")
    funding_key = (
        "REVISION",
        f"funding|BBBUSDT|{(lm.BASE_END + pd.Timedelta(milliseconds=5)).isoformat()}",
    )
    assert set(alerts) == {bar_key, funding_key}
    assert alerts[bar_key]["fields"] == {"close": [original, 99.0]}
    assert alerts[funding_key]["rate"] == [lm.funding_rate("BBBUSDT", lm.BASE_END), 0.5]
    assert report.exit_code == 4 and report.committed

    store = CausalStore.open(fwd, kind="forward", verify=True)
    assert store.raw_array("bars/close")[row(store, lm.BASE_END), column(store, "AAAUSDT")] == (
        original
    )
    funding = store.raw_table("funding")
    stored = funding[(funding["symbol"] == "BBBUSDT") & (funding["hour"] == lm.BASE_END)]
    assert stored["rate"].tolist() == [lm.funding_rate("BBBUSDT", lm.BASE_END)]
    logged = live_append.read_incidents(fwd)
    assert {(e["alert"], e["key"]) for e in logged} >= {bar_key, funding_key}

    # still revised next hour: known alerts are ongoing, not new
    again = append(gen, fwd, market, now=NOW + 2 * HOUR)
    assert again.alerts == () and again.exit_code == 0
    assert {(a.alert, a.key) for a in again.ongoing} >= {bar_key, funding_key}


def test_a_new_listing_becomes_a_column_with_nothing_before_it(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market, now=lm.NEW_ONBOARD + pd.Timedelta(hours=2, minutes=5))
    assert report.symbols_added == (lm.NEW_LISTING,)
    store = CausalStore.open(fwd, kind="forward", verify=True)
    assert store.symbols[-1] == lm.NEW_LISTING
    opens = np.asarray(store.raw_array("bars/open")[:, column(store, lm.NEW_LISTING)])
    first = row(store, lm.NEW_ONBOARD)
    assert np.isnan(opens[:first]).all() and np.isfinite(opens[first:]).all()
    contracts = store.raw_table("contracts").set_index("symbol")
    assert contracts.loc[lm.NEW_LISTING, "eligible"]
    assert contracts.loc[lm.NEW_LISTING, "onboard_time"] == lm.NEW_ONBOARD


def test_an_unknown_symbol_is_skipped_only_on_http_400(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    market.delisted = {"EEEUSDT"}
    report = append(gen, fwd, market)
    assert report.skipped == {"EEEUSDT": "invalid_symbol"}
    store = CausalStore.open(fwd, verify="appendlog")
    assert np.isnan(store.raw_array("bars/open")[row(store, lm.BASE_END), column(store, "EEEUSDT")])

    other = tmp_path / "other"
    market.delisted = set()
    market.custom["/fapi/v1/klines"] = (404, {"code": -1121, "msg": "Invalid symbol."})
    with pytest.raises(RefusalError):
        append(gen, other, market)


def test_a_relisted_ticker_starts_a_new_life(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    market.delisted = {"EEEUSDT"}
    append(gen, fwd, market)
    relisted = lm.BASE_END + pd.Timedelta(days=9)
    append(gen, fwd, market, now=relisted - HOUR)
    market.delisted = set()
    market.listed["EEEUSDT"] = relisted  # onboarded again, after the 7-day termination gap
    report = append(gen, fwd, market, now=relisted + pd.Timedelta(hours=3, minutes=5))
    life = f"EEEUSDT@{relisted:%Y%m%d}"
    assert report.symbols_added == (life,)
    assert report.fetched.count("EEEUSDT") == 1 and life not in report.fetched  # one per ticker
    store = CausalStore.open(fwd, verify="appendlog")
    old, new = column(store, "EEEUSDT"), column(store, life)
    opens = np.asarray(store.raw_array("bars/open"))
    assert np.isnan(opens[row(store, lm.BASE_END) :, old]).all()
    assert np.isnan(opens[: row(store, relisted), new]).all()
    assert np.isfinite(opens[row(store, relisted) :, new]).all()
    contracts = store.raw_table("contracts").set_index("symbol")
    assert contracts.loc[life, "eligible"] and contracts.loc[life, "onboard_time"] == relisted
    funding = store.raw_table("funding")
    assert (funding.loc[funding["symbol"] == life, "funding_time"] >= relisted).all()
    # the old life ended without a notice: terminated once its own contract no longer trades
    # (R-FORWARD-TERMINATION), as a canonical rebuild's gap termination ends it
    last = lm.BASE_END - HOUR
    assert [(a.alert, a.key) for a in report.alerts] == [
        ("TERMINATION-WITHOUT-NOTICE", f"EEEUSDT|{last.isoformat()}")
    ]
    ended = store.raw_table("terminations")
    assert list(zip(ended["symbol"], ended["last_real_bar"], strict=True)) == [("EEEUSDT", last)]


def test_pre_launch_funding_is_dropped_never_a_revision(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    market.prelaunch[lm.NEW_LISTING] = pd.Timedelta(hours=16)  # settles 16:00 and 00:00 before
    nine = lm.NEW_ONBOARD + pd.Timedelta(hours=3, minutes=5)  # 09:05: the 08:00 bar has closed

    direct = append(gen, tmp_path / "direct", market, now=nine)
    assert direct.symbols_added == (lm.NEW_LISTING,)
    assert direct.dropped["funding_before_first_bar"] == 2
    funding = CausalStore.open(tmp_path / "direct", verify="appendlog").raw_table("funding")
    times = funding.loc[funding["symbol"] == lm.NEW_LISTING, "funding_time"].tolist()
    assert times == [lm.NEW_ONBOARD + pd.Timedelta(hours=2, milliseconds=5)]

    # seen first while NEWUSDT was pending; re-fetched in the overlap, the 00:00 placeholder is
    # outside the contract's life: not an "appeared" revision
    fwd = tmp_path / "forward"
    pending = append(gen, fwd, market, now=lm.NEW_ONBOARD - pd.Timedelta(hours=2, minutes=55))
    assert pending.dropped["funding_not_fetched"] >= 1
    later = append(gen, fwd, market, now=nine)
    assert later.alerts == ()


# --------------------------------------------------------------------------------------------------
# the universe


def test_a_due_week_is_appended_and_agrees_with_a_full_rebuild(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    early = append(gen, fwd, market)
    assert early.membership_weeks == () and not early.universe_checked
    report = append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=2, minutes=5))
    assert report.membership_weeks == (lm.BASE_END,) and report.universe_checked
    store = CausalStore.open(fwd, verify="appendlog")
    members = [member.symbol for member in store.membership(lm.BASE_END)]
    assert members[:2] == ["BTCUSDT", "ETHUSDT"] and len(members) == len(lm.SYMBOLS)
    assert report.membership_through == lm.BASE_END


def test_universe_divergence_refuses_and_commits_nothing(tmp_path: Path, market: lm.Market) -> None:
    gen = lm.generation(tmp_path, "tampered")
    fwd = tmp_path / "forward"
    append(gen, fwd, market)  # no week due yet: no rebuild, a normal commit
    before = files(fwd)
    with pytest.raises(UniverseDivergenceError) as raised:
        append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=2, minutes=5))
    assert raised.value.exit_code == 3
    assert "UNIVERSE-DIVERGENCE" in str(raised.value)
    weeks = set(raised.value.differences["week"])
    assert weeks == {lm.BASE_END - pd.Timedelta(weeks=1)}  # the tampered stored week
    assert files(fwd) == before
    with pytest.raises(UniverseDivergenceError):
        append(gen, fwd, market, now=NOW, check_universe=True)


def watch(market: lm.Market, log: Path, observed: pd.Timestamp, written=None, **kwargs):
    """One detector cycle observed at ``observed`` and written at ``written`` (default the same)."""

    market.now = observed
    with market.proxy_client() as proxy, market.cms_client() as cms_client:
        return delist_watch.watch_once(
            log,
            proxy=proxy,
            cms_client=cms_client,
            now=observed,
            clock=lambda: written if written is not None else observed,
            **kwargs,
        )


def incomplete_watch(market: lm.Market, log: Path, observed: pd.Timestamp):
    """A detector cycle that cannot read the price ticker, so cannot judge exchangeInfo's content
    (R-DETECTOR-HEALTH): logged, never complete."""

    market.custom["/fapi/v1/ticker/price"] = (400, {"code": -1100, "msg": "unreadable"})
    try:
        report = watch(market, log, observed)
    finally:
        del market.custom["/fapi/v1/ticker/price"]
    assert not report.complete and report.cms_complete
    return report


def publish(market: lm.Market, code: str, symbol: str, published, settles) -> None:
    market.publish(
        161, lm.delisting_article(code, symbol, published, settles), release_ms=lm.ms(published)
    )


def test_detector_signals_join_the_notices_and_the_exclusions_when_available(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices" / "notices.jsonl"
    early, late = "aaaa0000aaaa0000aaaa0000aaaa0000", "bbbb1111bbbb1111bbbb1111bbbb1111"
    settles = (lm.BASE_END + pd.Timedelta(days=3)).floor("h")
    # announced on the Sunday, seen at once: pending at the Monday, known by its decision (02:00)
    publish(market, early, "AAAUSDT", lm.BASE_END - pd.Timedelta(hours=2), settles)
    watch(
        market,
        log,
        lm.BASE_END - HOUR / 2,
        written=lm.BASE_END - HOUR / 2 + pd.Timedelta(seconds=9),
    )
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market, now=NOW, notices_log=log)
    assert report.appended["notices"] == 1 and report.membership_weeks == ()
    available = CausalStore.open(fwd, verify="appendlog").raw_table("notices_available")
    assert available["notice_id"].tolist() == [early]
    # R-NOTICE-WRITTEN-AT: available when written, the later of observed and written
    assert available["available_time"].tolist() == [
        lm.BASE_END - HOUR / 2 + pd.Timedelta(seconds=9)
    ]

    # announced on the Sunday too, but seen only at 02:30: after the decision, so not excluded
    publish(market, late, "BBBUSDT", lm.BASE_END - HOUR, settles)
    watch(market, log, lm.BASE_END + pd.Timedelta(hours=2, minutes=30))
    week = append(
        gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=3, minutes=5), notices_log=log
    )
    assert week.membership_weeks == (lm.BASE_END,) and week.appended["notices"] == 1
    store = CausalStore.open(fwd, verify="appendlog")
    members = {m.symbol for m in store.membership(lm.BASE_END)}
    assert "AAAUSDT" not in members and "BBBUSDT" in members  # the rebuild agreed with both

    lines = log.read_bytes().splitlines(keepends=True)
    target = next(i for i, line in enumerate(lines) if b"AAAUSDT" in line)
    lines[target] = lines[target].replace(b"AAAUSDT", b"AAXUSDT")
    log.write_bytes(b"".join(lines))
    with pytest.raises(RefusalError):
        append(
            gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=4, minutes=5), notices_log=log
        )


def test_the_parity_defaults_to_the_latest_universe(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=2, minutes=5))
    store = CausalStore.open(fwd, verify="appendlog")
    members = {member.symbol for member in store.membership(lm.BASE_END)}
    assert live_append.default_parity_symbols(fwd) == sorted(members | {"BTCUSDT", "ETHUSDT"})


def test_a_week_waits_for_a_detector_cycle_that_started_after_its_decision(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    watch(market, log, lm.BASE_END + pd.Timedelta(hours=1, minutes=55))  # before 02:00
    incomplete_watch(market, log, lm.BASE_END + pd.Timedelta(hours=2, minutes=30))  # incomplete
    fwd = tmp_path / "forward"
    waiting = append(
        gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=3, minutes=5), notices_log=log
    )
    assert waiting.membership_weeks == () and waiting.membership_through < lm.BASE_END
    watch(market, log, lm.BASE_END + pd.Timedelta(hours=3, minutes=8))
    due = append(
        gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=4, minutes=5), notices_log=log
    )
    assert due.membership_weeks == (lm.BASE_END,)


def test_a_notice_written_after_the_decision_never_diverges(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe I2 (probe_race): a cycle observed at 01:58 writes its notice at 02:04, after the
    Monday's append read the log. Its availability is 02:04, after the decision: no week includes
    it on either side, so every later run agrees with the rebuild."""

    week = lm.BASE_END
    log = tmp_path / "notices" / "notices.jsonl"
    fwd = tmp_path / "forward"
    append(gen, fwd, market, now=week + pd.Timedelta(hours=1, minutes=5), notices_log=log)
    first = append(gen, fwd, market, now=week + pd.Timedelta(hours=2, minutes=3), notices_log=log)
    assert first.membership_weeks == (week,)  # no log yet: not gated
    publish(
        market,
        "eeee4444eeee4444eeee4444eeee4444",
        "AAAUSDT",
        week - pd.Timedelta(hours=2),
        week + pd.Timedelta(days=3),
    )
    watch(
        market,
        log,
        week + pd.Timedelta(hours=1, minutes=58),
        written=week + pd.Timedelta(hours=2, minutes=4),
    )
    later = append(gen, fwd, market, now=week + pd.Timedelta(hours=3, minutes=5), notices_log=log)
    assert later.appended["notices"] == 1
    append(
        gen,
        fwd,
        market,
        now=week + pd.Timedelta(hours=4, minutes=5),
        notices_log=log,
        check_universe=True,
    )
    watch(market, log, week + pd.Timedelta(weeks=1, hours=2, minutes=1))
    nxt = append(
        gen, fwd, market, now=week + pd.Timedelta(weeks=1, hours=2, minutes=5), notices_log=log
    )
    assert nxt.membership_weeks == (week + pd.Timedelta(weeks=1),)
    members = {m.symbol for m in CausalStore.open(fwd, verify="appendlog").membership(week)}
    assert "AAAUSDT" in members  # stored without the late notice, rebuilt without it


def test_armed_desks_refuse_a_missing_or_stale_notices_log(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    log = tmp_path / "notices.jsonl"
    with pytest.raises(RefusalError, match="DETECTOR-MISSING"):
        append(gen, fwd, market, notices_log=log, armed=True)
    with pytest.raises(RefusalError, match="DETECTOR-MISSING"):
        append(gen, fwd, market, notices_log=None, armed=True)
    stale = POLICY.live.detector_stale_minutes
    watch(market, log, NOW - pd.Timedelta(minutes=stale + 1))
    with pytest.raises(RefusalError, match="DETECTOR-STALE"):
        append(gen, fwd, market, now=NOW, notices_log=log, armed=True)
    incomplete_watch(market, log, NOW - pd.Timedelta(minutes=4))  # recent, but not complete
    with pytest.raises(RefusalError, match="DETECTOR-STALE"):
        append(gen, fwd, market, now=NOW, notices_log=log, armed=True)
    kinds = [e["alert"] for e in live_append.read_incidents(fwd) if e.get("kind") == "alert"]
    assert kinds == ["DETECTOR-MISSING", "DETECTOR-STALE"]
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    assert append(gen, fwd, market, now=NOW, notices_log=log, armed=True).committed


def test_a_postponement_keeps_the_symbol_pending(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe I5: the first notice settles on Thursday; a revision postpones it by two weeks. The
    desks exit on the first signal; the universe reads the latest revision visible at t."""

    log = tmp_path / "notices.jsonl"
    first, revised = "aaaa0000aaaa0000aaaa0000aaaa0000", "bbbb1111bbbb1111bbbb1111bbbb1111"
    publish(
        market,
        first,
        "AAAUSDT",
        lm.BASE_END - pd.Timedelta(hours=2),
        lm.BASE_END + pd.Timedelta(days=3),
    )
    watch(market, log, lm.BASE_END - HOUR / 2)
    fwd = tmp_path / "forward"
    append(gen, fwd, market, now=NOW, notices_log=log)
    publish(
        market,
        revised,
        "AAAUSDT",
        lm.BASE_END + pd.Timedelta(days=2),
        lm.BASE_END + pd.Timedelta(days=20),
    )
    report = watch(market, log, lm.BASE_END + pd.Timedelta(days=2, minutes=5))
    assert [r.notice_id for r in report.revisions] == [revised]
    monday = lm.BASE_END + pd.Timedelta(weeks=1)
    watch(market, log, monday + pd.Timedelta(hours=2, minutes=10))
    week = append(gen, fwd, market, now=monday + pd.Timedelta(hours=2, minutes=35), notices_log=log)
    assert week.membership_weeks == (lm.BASE_END, monday)
    store = CausalStore.open(fwd, verify="appendlog")
    assert {n for n in store.raw_table("notices")["notice_id"]} >= {first, revised}
    for t0 in (lm.BASE_END, monday):
        assert "AAAUSDT" not in {m.symbol for m in store.membership(t0)}
    # the bars of AAAUSDT were not cut at the first notice's settlement: postponed
    opens = store.raw_array("bars/open")[:, column(store, "AAAUSDT")]
    assert np.isfinite(opens[row(store, lm.BASE_END + pd.Timedelta(days=4))])


class _AvoidNoticed:
    """A toy strategy: equal weight on the universe, without any symbol a notice names."""

    def decide(self, ctx):
        noticed = set(ctx.notices()["symbol"])
        names = [m.symbol for m in ctx.universe if m.symbol not in noticed][:4]
        weight = 1.0 / len(names)
        return Book(tuple(Position(name, weight, 0.1) for name in names))


def test_a_late_notice_never_changes_a_past_decision(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe I6: a notice announced before Monday t0 but observed after the decision (t0 + 2h).
    Re-calling decide() for t0 after it was merged gives the same book (decision parity)."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    t0 = lm.BASE_END
    watch(market, log, t0 + pd.Timedelta(hours=2, minutes=10))
    append(gen, fwd, market, now=t0 + pd.Timedelta(hours=2, minutes=15), notices_log=log)
    limits = BookLimits(min_positions=2, max_positions=7, max_abs_weight=0.6)
    before_store = CausalStore.open(fwd, verify="appendlog")
    before = run_in_process(_AvoidNoticed(), before_store, [t0], limits=limits, run_seed=7)
    exposed = before_store.exposed_symbols(t0)
    publish(
        market, "cccc2222cccc2222cccc2222cccc2222", "CCCUSDT", t0 - HOUR, t0 + pd.Timedelta(days=3)
    )
    watch(market, log, t0 + pd.Timedelta(hours=2, minutes=30))
    merged = append(gen, fwd, market, now=t0 + pd.Timedelta(hours=3, minutes=5), notices_log=log)
    assert merged.appended["notices"] == 1
    after_store = CausalStore.open(fwd, verify="appendlog")
    after = run_in_process(_AvoidNoticed(), after_store, [t0], limits=limits, run_seed=7)
    assert before.weeks[0].status == "valid"
    assert after.weeks[0].book == before.weeks[0].book
    assert after_store.notices(t0)["notice_id"].tolist() == []
    assert after_store.exposed_symbols(t0) == exposed
    # a decision after it became available sees it
    assert "CCCUSDT" in set(after_store.notices(t0 + pd.Timedelta(hours=1))["symbol"])


def test_a_late_notice_never_exposes_a_symbol_before_it_is_available(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe I6, the exposure side: NEWUSDT lists after the generation and is no member at the
    next Monday t1; a notice naming it, announced before t1, is observed after t1's decision. The
    symbols a request at t1 may name stay the same after the merge; a later decision's include
    it."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    t1 = lm.BASE_END + pd.Timedelta(weeks=1)
    watch(market, log, t1 + pd.Timedelta(hours=2, minutes=10))
    append(gen, fwd, market, now=t1 + pd.Timedelta(hours=2, minutes=15), notices_log=log)
    before = CausalStore.open(fwd, verify="appendlog")
    assert lm.NEW_LISTING in before.symbols
    assert lm.NEW_LISTING not in {m.symbol for m in before.membership(t1)}
    exposed = before.exposed_symbols(t1)
    assert lm.NEW_LISTING not in exposed
    publish(
        market, "ffff5555ffff5555ffff5555ffff5555", lm.NEW_LISTING, t1 - HOUR, t1 + 3 * 24 * HOUR
    )
    watch(market, log, t1 + pd.Timedelta(hours=2, minutes=30))
    merged = append(gen, fwd, market, now=t1 + pd.Timedelta(hours=3, minutes=5), notices_log=log)
    assert merged.appended["notices"] == 1
    after = CausalStore.open(fwd, verify="appendlog")
    assert after.exposed_symbols(t1) == exposed
    assert lm.NEW_LISTING in after.exposed_symbols(t1 + HOUR)


def test_a_settled_contract_matches_a_canonical_rebuild(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe I4 (probe_deadfeed): DDDUSDT settles at 02:00, then its klines run on as a dead feed
    (volume 0, a constant price) and the funding query still lists stub settlements. The forward
    rows equal a canonical rebuild: bars.clip at the settlement, lifecycle.split_lives dropping the
    funding after the final settlement; both counted in the manifest."""

    fwd = tmp_path / "forward"
    settle = lm.BASE_END + pd.Timedelta(hours=2)
    market.status["DDDUSDT"] = "SETTLING"
    market.delivery["DDDUSDT"] = lm.ms(settle)
    frozen = lm.price("DDDUSDT", settle)
    for k in range(40):
        market.revised[("DDDUSDT", lm.ms(settle + k * HOUR))] = {
            "open": frozen,
            "high": frozen,
            "low": frozen,
            "close": frozen,
            "volume": 0.0,
            "quote_volume": 0.0,
            "trades": 0,
            "taker_buy_volume": 0.0,
            "taker_buy_quote_volume": 0.0,
        }
    # 09:05 still fetches DDDUSDT (its settlement is inside the revision overlap), bars and the
    # 08:00 settlement past it with them; from 12:05 on the settled life is no longer fetched
    for hours in (1, 9, 12, 20, 26):
        last = append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=hours, minutes=5))
    assert last.skipped.get("DDDUSDT") == "settled"  # no longer fetched
    store = CausalStore.open(fwd, kind="forward", verify=True)
    raw = lm.canonical_bars(["DDDUSDT"], lm.BASE_END - 3 * HOUR, store.end, market)
    expected, _ = clip(
        raw, {"DDDUSDT": settle}, empty_frame((("symbol", "str"), ("first_dead_hour", "ts")))
    )
    opens = np.asarray(store.raw_array("bars/open")[:, column(store, "DDDUSDT")])
    hours = store.hours[np.isfinite(opens)]
    kept = hours[hours >= lm.BASE_END - 3 * HOUR]
    assert list(kept) == list(expected["open_time"])
    assert not (kept >= settle).any()
    funding = store.raw_table("funding")
    forward = funding[(funding["symbol"] == "DDDUSDT") & (funding["funding_time"] >= lm.BASE_END)]
    canonical = lm.canonical_funding(["DDDUSDT"], store.end, market)
    canonical = canonical[canonical["funding_time"] >= lm.BASE_END].reset_index(drop=True)
    rebuilt = split_lives({"funding": canonical}, {"DDDUSDT": [(settle, None)]}).frames["funding"]
    assert forward.reset_index(drop=True).equals(rebuilt.reset_index(drop=True))
    dropped = store.manifest["dropped"]
    assert dropped["bars_after_settlement"] >= 1
    assert dropped["funding_after_settlement"] == 1  # 08:00, fetched with the life's last run
    assert dropped["funding_not_fetched"] >= 2  # 16:00 and 00:00, after it


# --------------------------------------------------------------------------------------------------
# alerts and failures


def test_a_stale_server_time_with_fresh_content_never_alerts(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    market.server_lag = pd.Timedelta(hours=64)  # live today: recorded, never judged
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market)
    assert report.alerts == () and report.committed and report.exchange_info_mismatch == 0
    meta = json.loads(next((fwd / "segments").glob("*/meta.json")).read_bytes())
    assert meta["exchange_info_server_time"] == (NOW - pd.Timedelta(hours=64)).isoformat()


def test_a_content_mismatch_for_three_runs_is_exactly_one_alert(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    market.ticker_extra = {"ZZZUSDT"}  # quoted live, absent from exchangeInfo's TRADING set
    reports = [append(gen, fwd, market, now=NOW + k * HOUR) for k in range(5)]
    assert [r.exchange_info_mismatch for r in reports] == [1, 2, 3, 4, 5]
    stale = [[a for a in r.alerts if a.alert == "STALE-EXCHANGE-INFO"] for r in reports]
    assert [len(found) for found in stale] == [0, 0, 1, 0, 0]
    assert stale[2][0].detail["only_in_ticker"] == ["ZZZUSDT"]
    assert all(r.committed for r in reports)  # the data still flows


def test_clock_skew_waits_longer_for_a_bar_to_close(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    market.ticker_lag = pd.Timedelta(minutes=5)
    report = append(
        gen, tmp_path / "forward", market, now=lm.BASE_END + pd.Timedelta(hours=2, minutes=3)
    )
    # 02:03 minus a 300 s bound: the 01:00 bar might still be open by Binance's clock
    assert report.end == lm.BASE_END + HOUR
    assert report.skew_bound_seconds == 300.0
    assert [a.alert for a in report.alerts] == ["CLOCK-SKEW"]


def test_a_cached_ticker_widens_the_wait_without_an_alert(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    market.ticker_lag = pd.Timedelta(seconds=90)  # a cached answer: explicable, no alert
    report = append(gen, tmp_path / "forward", market)
    assert report.skew_bound_seconds == 90.0 and report.alerts == ()


def test_an_unmeasured_clock_is_an_alert(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    market.custom["/fapi/v1/ticker/price"] = (404, {"code": -5000, "msg": "Path not found"})
    report = append(gen, tmp_path / "forward", market)
    assert report.skew_bound_seconds is None and report.committed
    assert [(a.alert, a.detail["bound_seconds"]) for a in report.alerts] == [("CLOCK-SKEW", None)]


def test_a_funding_halt_is_an_incident_never_a_block(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    market.unfunded = {"DDDUSDT"}
    report = append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=10, minutes=5))
    assert report.committed
    assert [(a.alert, a.key.split("|")[0]) for a in report.alerts] == [("FUNDING-HALT", "DDDUSDT")]
    funding = CausalStore.open(fwd, kind="forward", verify=False).raw_table("funding")
    hours = funding.loc[funding["symbol"] == "BBBUSDT", "hour"]
    assert lm.BASE_END + pd.Timedelta(hours=8) in set(hours)


def test_alerts_are_logged_before_the_commit(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    market.ticker_lag = pd.Timedelta(minutes=4)  # a CLOCK-SKEW alert this run

    def die(self, **kwargs):
        raise OSError("killed before the commit")

    monkeypatch.setattr(forward_store.ForwardWriter, "commit", die)
    with pytest.raises(RefusalError, match="OSError: killed before the commit"):  # typed (N1)
        append(gen, fwd, market, now=NOW + HOUR)
    logged = [e["alert"] for e in live_append.read_incidents(fwd) if e.get("kind") == "alert"]
    assert logged == ["CLOCK-SKEW"]


def test_read_segments_reads_only_a_verified_store(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    assert len(forward_store.read_segments(fwd, "bars_1h")) == len(lm.SYMBOLS)
    layout = json.loads((fwd / MANIFEST).read_bytes())["layout"]
    array = np.load(fwd / layout / "bars" / "close.npy", mmap_mode="r+")
    array[row(CausalStore.open(fwd, kind="forward", verify=False), lm.BASE_END), 0] += 1.0
    array.flush()
    del array
    with pytest.raises(GenerationError):
        forward_store.read_segments(fwd, "bars_1h")


def test_a_mid_life_halt_keeps_its_funding_event(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """M13: an event in an hour without a bar, inside the life, is kept, as a canonical rebuild
    keeps it (the snapshot drops only before the first bar and after the last real bar)."""

    fwd = tmp_path / "forward"
    halt = lm.BASE_END + pd.Timedelta(hours=8)
    market.halted = {("AAAUSDT", lm.ms(halt))}
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    funding = CausalStore.open(fwd, verify="appendlog").raw_table("funding")
    aaa = funding[(funding["symbol"] == "AAAUSDT") & (funding["hour"] == halt)]
    assert len(aaa) == 1


def test_vanished_and_appeared_bars_and_funding_are_revisions(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    market.halted.add(("CCCUSDT", lm.ms(lm.BASE_END)))  # no bar yet: committed as none
    append(gen, fwd, market)
    market.halted = {("AAAUSDT", lm.ms(lm.BASE_END))}  # AAA's bar vanishes, CCC's appears
    market.unfunded = {"BBBUSDT"}  # BBB's 00:00 settlement vanishes
    report = append(gen, fwd, market, now=NOW + HOUR)
    alerts = {(a.key, a.detail["issue"]) for a in report.alerts if a.alert == "REVISION"}
    stamp = lm.BASE_END.isoformat()
    assert (f"bars|AAAUSDT|{stamp}", "vanished") in alerts
    assert (f"bars|CCCUSDT|{stamp}", "appeared after its hour was committed") in alerts
    funding_key = f"funding|BBBUSDT|{(lm.BASE_END + pd.Timedelta(milliseconds=5)).isoformat()}"
    assert (funding_key, "vanished") in alerts
    store = CausalStore.open(fwd, verify="appendlog")
    assert np.isnan(store.raw_array("bars/open")[row(store, lm.BASE_END), column(store, "CCCUSDT")])


def test_an_oi_revision_is_an_alert(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    reading = lm.BASE_END - pd.Timedelta(minutes=30)  # inside the committed 23:00 bucket
    market.oi_revised[("AAAUSDT", lm.ms(reading))] = (1.0, 2.0)
    market.oi_revised[("AAAUSDT", lm.ms(lm.BASE_END))] = (3.0, 4.0)  # its last reading
    report = append(gen, fwd, market, now=NOW + HOUR)
    keys = {a.key: a.detail for a in report.alerts if a.alert == "REVISION"}
    detail = keys[f"oi|AAAUSDT|{(lm.BASE_END - HOUR).isoformat()}"]
    assert detail["issue"] == "changed" and detail["fields"]["oi"][1] == 3.0


def test_a_late_new_listing_is_late_rows(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    market.status[lm.NEW_LISTING] = "PENDING_TRADING"  # trading, but exchangeInfo lags
    append(gen, fwd, market, now=lm.NEW_ONBOARD + pd.Timedelta(hours=1, minutes=5))
    del market.status[lm.NEW_LISTING]
    report = append(gen, fwd, market, now=lm.NEW_ONBOARD + pd.Timedelta(hours=2, minutes=5))
    assert report.symbols_added == (lm.NEW_LISTING,)
    assert [a.alert for a in report.alerts] == ["LATE-ROWS"]
    assert report.dropped["bars_before_new_column"] == 1


def test_a_second_settlement_in_one_hour_is_a_clash(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    market.extra_funding = [("CCCUSDT", lm.BASE_END + pd.Timedelta(hours=8, seconds=30), 0.0002)]
    report = append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    assert [a.alert for a in report.alerts] == ["FUNDING-CLASH"]
    assert report.dropped["funding_clash"] == 1
    funding = CausalStore.open(fwd, verify="appendlog").raw_table("funding")
    eight = funding[(funding["symbol"] == "CCCUSDT") & (funding["hour"] == lm.BASE_END + 8 * HOUR)]
    assert len(eight) == 1


def test_an_oi_gap_beyond_the_api_reach_is_an_alert(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    report = append(
        gen, tmp_path / "forward", market, now=lm.BASE_END + pd.Timedelta(days=30, hours=1)
    )
    assert "OI-GAP" in {a.alert for a in report.alerts}


def test_an_unreviewed_new_symbol_is_an_alert_and_no_column(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    market.listed[lm.HIDDEN] = lm.BASE_END  # its first bar is a new hour
    market.hidden = {lm.HIDDEN}  # trades, but exchangeInfo has no entry: nobody reviewed it
    report = append(gen, tmp_path / "forward", market, held=[lm.HIDDEN])
    assert [(a.alert, a.key) for a in report.alerts] == [("UNREVIEWED-SYMBOL", lm.HIDDEN)]
    assert report.skipped[lm.HIDDEN] == "unreviewed" and report.symbols_added == ()


def test_a_403_is_a_ban_that_backs_off(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    market.forbidden = {"/fapi/v1/klines"}
    with pytest.raises(TransientError, match="BAN"):
        append(gen, fwd, market)
    [ban] = [e for e in live_append.read_incidents(fwd) if e.get("incident") == "BAN"]
    assert pd.Timestamp(ban["until"]) == NOW + live_append.BAN_BACKOFF
    assert CausalStore.open(fwd, verify="appendlog").end == lm.BASE_END  # the seed only

    market.forbidden = set()
    sent = len(market.requests)
    with pytest.raises(TransientError, match="backing off"):
        append(gen, fwd, market, now=NOW + pd.Timedelta(minutes=10))
    assert len(market.requests) == sent  # nothing asked while backing off
    after = append(gen, fwd, market, now=NOW + live_append.BAN_BACKOFF + pd.Timedelta(minutes=1))
    assert after.committed


def test_an_unavailable_proxy_is_transient_and_commits_nothing(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    before = files(fwd)
    market.unreachable = True
    with pytest.raises(TransientError):
        append(gen, fwd, market, now=NOW + HOUR)
    assert files(fwd) == before


def test_a_store_seeded_from_another_generation_is_refused(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    other = lm.generation(tmp_path / "x", "tampered")
    with pytest.raises(RefusalError, match="BASE-MISMATCH"):
        append(other, fwd, market, now=NOW + HOUR)


# --------------------------------------------------------------------------------------------------
# the nightly OI parity


def metrics_zip(symbol: str, day: str, *, bump: float = 0.0) -> bytes:
    header = (
        "create_time,symbol,sum_open_interest,sum_open_interest_value,"
        "count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,count_long_short_ratio,"
        "sum_taker_long_short_vol_ratio"
    )
    lines = [header]
    stamp = pd.Timestamp(day, tz="UTC")
    for _ in range(288):
        contracts, value = lm.oi_reading(symbol, stamp + lm.FIVE)
        lines.append(f"{stamp:%Y-%m-%d %H:%M:%S},{symbol},{contracts + bump!r},{value!r},1,1,1,1")
        stamp += lm.FIVE
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        name = ArchiveKey("metrics_daily", symbol, day).filename.removesuffix(".zip") + ".csv"
        archive.writestr(name, "\n".join(lines) + "\n")
    return buffer.getvalue()


def test_oi_parity_against_the_archives_and_the_alert(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    now = lm.BASE_END + pd.Timedelta(days=8, hours=1)
    append(gen, fwd, market, now=now)
    objects: dict[str, bytes] = {}
    days = [(now.floor("D") - pd.Timedelta(days=k)).strftime("%Y-%m-%d") for k in range(1, 8)]

    def publish(bump_day: str | None) -> None:
        for symbol in ("AAAUSDT", "BBBUSDT"):
            for day in days:
                key = ArchiveKey("metrics_daily", symbol, day)
                payload = metrics_zip(symbol, day, bump=1.0 if day == bump_day else 0.0)
                objects[archive_url(key)] = payload
                digest = hashlib.sha256(payload).hexdigest()
                objects[checksum_url(key)] = f"{digest}  {key.filename}\n".encode()

    def factory() -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            body = objects.get(str(request.url))
            return httpx.Response(404) if body is None else httpx.Response(200, content=body)

        return httpx.Client(transport=httpx.MockTransport(handler))

    publish(None)
    with market.proxy_client() as proxy:
        check = live_append.oi_parity(
            tmp_path / "archives", proxy, ["AAAUSDT", "BBBUSDT"], now=now, client_factory=factory
        )
    assert check.passed, check.receipt
    assert live_append.log_parity(fwd, check, now=now) is None

    publish(days[2])
    with market.proxy_client() as proxy:
        check = live_append.oi_parity(
            tmp_path / "other", proxy, ["AAAUSDT", "BBBUSDT"], now=now, client_factory=factory
        )
    assert not check.passed
    alert = live_append.log_parity(fwd, check, now=now)
    assert alert is not None and alert.alert == "OI-PARITY"
    assert any(e.get("alert") == "OI-PARITY" for e in live_append.read_incidents(fwd))
    CausalStore.open(fwd, verify="appendlog")  # nothing rewritten


# --------------------------------------------------------------------------------------------------
# fix round 2: typed refusals for malformed logs (N1), the detector's health (R-DETECTOR-HEALTH),
# lives only from a trading gap (R-LIFE-FROM-GAP)


MALFORMED = {
    "a heartbeat without started_at": {
        k: v for k, v in lm.heartbeat(NOW).items() if k != "started_at"
    },
    "a signal without written_at (an older detector's)": {
        "kind": "signal",
        "notice_id": "dddd3333dddd3333dddd3333dddd3333",
        "symbol": "DDDUSDT",
        "announced_at": NOW.isoformat(),
        "observed_at": NOW.isoformat(),
        "source": "cms",
        "settlement_at": None,
        "notice_kind": "delist",
        "title": "Binance Futures Will Delist DDDUSDT",
        "url": "",
        "raw_sha256": "0" * 64,
    },
    "a time that is not ISO": lm.heartbeat(NOW, completed_at="yesterday"),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_a_malformed_notices_log_entry_is_a_typed_refusal(
    tmp_path: Path, gen: Path, market: lm.Market, name: str
) -> None:
    """N1: ``append_live`` raises only typed errors (Task 34 calls it directly)."""

    log = tmp_path / "notices.jsonl"
    hashchain.append(log, [lm.heartbeat(NOW - pd.Timedelta(minutes=3)), MALFORMED[name]], chain=[])
    with pytest.raises(RefusalError, match="malformed"):
        append(gen, tmp_path / "forward", market, notices_log=log)


def test_a_malformed_incident_entry_is_a_typed_refusal(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    ban = {"kind": "incident", "incident": "BAN", "source": "proxy", "observed_at": "x"}
    hashchain.append(fwd / INCIDENTS, [ban], chain=live_append.read_incidents(fwd))
    with pytest.raises(RefusalError, match="malformed"):
        append(gen, fwd, market, now=NOW + HOUR)
    with pytest.raises(RefusalError, match="malformed incident entry"):
        live_append._log(fwd, [{"kind": "alert", "alert": "X"}])


def test_a_cms_outage_never_halts_armed_desks(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    """R-DETECTOR-HEALTH (N3): with the CMS banned, exchangeInfo read fresh completes the cycle,
    and armed desks keep appending."""

    log = tmp_path / "notices.jsonl"
    market.cms_forbidden = True
    beat = watch(market, log, NOW - pd.Timedelta(minutes=3))
    assert beat.complete and not beat.cms_complete
    report = append(gen, tmp_path / "forward", market, now=NOW, notices_log=log, armed=True)
    assert report.committed and report.alerts == ()


def test_a_stale_detector_alerts_on_every_run_and_the_week_never_waits_silently(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-DETECTOR-HEALTH (N2): unarmed, the week waits for a healthy detector, with a
    DETECTOR-STALE alert (exit 4) on each run until it is back."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    watch(market, log, lm.BASE_END + HOUR)  # complete, but before the Monday's decision (02:00)
    reports = [
        append(
            gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=h, minutes=5), notices_log=log
        )
        for h in (2, 3)
    ]
    for report in reports:
        assert report.committed and report.membership_weeks == () and report.exit_code == 4
        assert [a.alert for a in report.alerts] == ["DETECTOR-STALE"]
    watch(market, log, lm.BASE_END + pd.Timedelta(hours=4, minutes=2))  # healthy again
    due = append(
        gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=4, minutes=5), notices_log=log
    )
    assert due.membership_weeks == (lm.BASE_END,) and due.alerts == ()


def test_a_long_cms_outage_is_detector_stale_for_the_append(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-DETECTOR-HEALTH: a CMS outage past ``cms_outage_hours`` is DETECTOR-STALE although the
    last complete cycle is minutes old: an alert unarmed, a refusal armed."""

    log = tmp_path / "notices.jsonl"
    since = NOW - pd.Timedelta(hours=POLICY.live.cms_outage_hours, minutes=1)
    beat = lm.heartbeat(
        NOW - pd.Timedelta(minutes=3), cms_complete=False, cms_outage_since=since.isoformat()
    )
    notices_log.append_entries(notices_log.read_log(log), [beat])
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market, now=NOW, notices_log=log)
    assert report.committed and [a.alert for a in report.alerts] == ["DETECTOR-STALE"]
    assert "CMS" in report.alerts[0].detail["reasons"][0]
    with pytest.raises(RefusalError, match="the CMS has not listed every catalog"):
        append(gen, fwd, market, now=NOW, notices_log=log, armed=True)


def test_a_cancelled_delisting_stays_one_life(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    """R-LIFE-FROM-GAP (N7): a notice settles AAAUSDT at 03:00, and it trades on. One life:
    nothing cut, every bar and funding event kept, one SETTLEMENT-CONTRADICTED alert."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    settles = lm.BASE_END + pd.Timedelta(hours=3)
    publish(market, "aaaa0000aaaa0000aaaa0000aaaa0000", "AAAUSDT", lm.BASE_END - 2 * HOUR, settles)
    reports = []
    for hours in (1, 9, 10):
        at = lm.BASE_END + pd.Timedelta(hours=hours, minutes=5)
        watch(market, log, at - pd.Timedelta(minutes=3))
        reports.append(append(gen, fwd, market, now=at, notices_log=log))
    contradicted = [
        [a.key for a in r.alerts if a.alert == "SETTLEMENT-CONTRADICTED"] for r in reports
    ]
    assert contradicted == [[], [f"AAAUSDT|{settles.isoformat()}"], []]  # once
    [alert] = [a for a in reports[1].alerts if a.alert == "SETTLEMENT-CONTRADICTED"]
    assert (alert.detail["dropped_from"], alert.detail["dropped_to"]) == (settles, settles)
    assert (alert.detail["dropped_bars"], alert.detail["dropped_funding"]) == (0, 0)
    store = CausalStore.open(fwd, verify="appendlog")
    assert [name for name in store.symbols if name.startswith("AAAUSDT")] == ["AAAUSDT"]
    opens = np.asarray(store.raw_array("bars/open")[:, column(store, "AAAUSDT")])
    assert np.isfinite(opens[row(store, lm.BASE_END) : row(store, store.end)]).all()
    funding = store.raw_table("funding")
    mine = funding[funding["symbol"] == "AAAUSDT"]
    assert (mine["funding_time"] >= lm.BASE_END + pd.Timedelta(hours=8)).any()
    assert "bars_after_settlement" not in store.manifest["dropped"]


def test_a_rewrite_of_merged_notices_breaks_the_forward_binding(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R2-3: each append records the notices log's entry count and head. A rewrite of merged
    lines re-sealed to the end, under a forged checkpoint, passes the log's own checks -- even a
    full one -- but not the binding: the append refuses, and so does ``verify --notices-log``."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    settles = (lm.BASE_END + pd.Timedelta(days=3)).floor("h")
    publish(market, "aaaa0000aaaa0000aaaa0000aaaa0000", "AAAUSDT", lm.BASE_END - HOUR, settles)
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    append(gen, fwd, market, now=NOW, notices_log=log)
    bound = hashchain.read_chain(fwd / APPEND_LOG)[-1]["notices_log"]
    chain = delist_watch.read_notices_log(log)
    assert bound == {"entries": len(chain), "head": chain[-1]["hash"]}
    verify = ("--forward", str(fwd), "verify", "--notices-log", str(log))
    assert run_cli(tmp_path, *verify).returncode == 0
    resealed: list[dict] = []
    for entry in chain:
        payload = {k: v for k, v in entry.items() if k not in ("seq", "prev", "hash")}
        if payload["kind"] == "signal":
            payload["observed_at"] = (NOW - pd.Timedelta(hours=5)).isoformat()  # backdated
        resealed.append(hashchain.seal(payload, resealed))
    hashchain.write_chain(log, resealed)
    lm.forge_checkpoint(log)
    assert len(delist_watch.read_notices_log(log, full=True)) == len(chain)  # it cannot see it
    watch(market, log, NOW + HOUR - pd.Timedelta(minutes=3))
    with pytest.raises(RefusalError, match="NOTICES-LOG-REWRITTEN"):
        append(gen, fwd, market, now=NOW + HOUR, notices_log=log)
    refused = run_cli(tmp_path, *verify)
    assert refused.returncode == 3 and "NOTICES-LOG-REWRITTEN" in refused.stdout

    hashchain.write_chain(log, chain[:-1])  # cut below what the append merged
    lm.forge_checkpoint(log)
    with pytest.raises(RefusalError, match="NOTICES-LOG-REWRITTEN"):
        append(gen, fwd, market, now=NOW + HOUR, notices_log=log)


def test_a_bound_store_refuses_without_its_notices_log(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R3-1 (probe_binding 3a): once an append bound the store to a notices log, a run that finds
    no log -- moved, deleted, or never passed -- refuses (NOTICES-LOG-REWRITTEN, exit 3), armed or
    not; it never commits silently without notices or the due-week gate."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    append(gen, fwd, market, now=NOW, notices_log=log)
    log.rename(tmp_path / "moved.jsonl")
    before = files(fwd)
    for kwargs in (
        {"notices_log": log},
        {"notices_log": None},
        {"notices_log": log, "armed": True},
    ):
        with pytest.raises(RefusalError, match="NOTICES-LOG-REWRITTEN.*the log is missing"):
            append(gen, fwd, market, now=NOW + HOUR, **kwargs)
    assert files(fwd) == before  # nothing committed
    other = tmp_path / "unbound"
    append(gen, other, market, now=NOW + HOUR)  # a store never bound runs without a log


def test_a_plain_verify_checks_the_standard_notices_log_and_its_binding(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R3-2: ``verify`` with no ``--notices-log`` reads the standard log, as ``append`` does, and
    checks every head the appends merged: a re-sealed log, or none under a bound store, is exit 3.
    The script runs from a copy whose repository root is ``tmp_path``, so the standard paths are
    the test's own."""

    script = tmp_path / "scripts" / SCRIPT.name
    script.parent.mkdir()
    shutil.copy(SCRIPT, script)
    live = tmp_path / "data" / "top40v8" / "live"
    log, fwd = live / "notices" / "notices.jsonl", live / "forward"
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    append(gen, fwd, market, now=NOW, notices_log=log)
    plain = run_cli(tmp_path, "verify", script=script)
    assert plain.returncode == 0, plain.stdout + plain.stderr
    good, mark = log.read_bytes(), notices_log.checkpoint_path(log).read_bytes()
    log.write_bytes(good.replace(b'"complete":true', b'"complete":false', 1))  # hash left as it was
    lm.forge_checkpoint(log)
    edited = run_cli(tmp_path, "verify", script=script)  # every line, not from the checkpoint
    assert edited.returncode == 3 and "hash mismatch" in edited.stdout
    log.write_bytes(good)
    notices_log.checkpoint_path(log).write_bytes(mark)
    chain = delist_watch.read_notices_log(log)
    resealed: list[dict] = []
    for entry in chain:
        payload = {k: v for k, v in entry.items() if k not in ("seq", "prev", "hash")}
        if payload["kind"] == "cycle":
            payload["completed_at"] = (NOW + pd.Timedelta(minutes=1)).isoformat()
        resealed.append(hashchain.seal(payload, resealed))
    hashchain.write_chain(log, resealed)
    lm.forge_checkpoint(log)
    rewritten = run_cli(tmp_path, "verify", script=script)
    assert rewritten.returncode == 3 and "NOTICES-LOG-REWRITTEN" in rewritten.stdout
    log.unlink()
    notices_log.checkpoint_path(log).unlink()
    gone = run_cli(tmp_path, "verify", script=script)
    assert gone.returncode == 3 and "the log is missing" in gone.stdout


def test_the_life_s_own_contract_still_trading(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-LIVE-WINS, ``_trading_as_before``: only the life's own contract (its ``onboardDate``)
    shown TRADING keeps a settled life on the fetch list."""

    onboard = lm.START
    entry = {"symbol": "AAAUSDT", "status": "TRADING", "onboardDate": lm.ms(onboard)}
    assert live_append._trading_as_before(entry, onboard)
    assert not live_append._trading_as_before({**entry, "status": "SETTLING"}, onboard)
    assert not live_append._trading_as_before(entry, onboard + pd.Timedelta(days=1))
    assert not live_append._trading_as_before(None, onboard)
    assert not live_append._trading_as_before(entry, None)


def test_a_contradiction_counts_only_its_own_settlement_s_drops(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R2-2: SETTLEMENT-CONTRADICTED sums the append log's ``after_settlement`` records of its own
    settlement, and this run's, never an earlier settlement's of the same life."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    writer = forward_store.ForwardWriter(fwd)
    record = live_append.Recorder(known=frozenset(), say=lambda line: None)
    run = live_append._Run(writer=writer, record=record, now=NOW, clock=lambda: NOW)
    settles, earlier = lm.BASE_END + HOUR, lm.BASE_END - HOUR
    resumed = settles + pd.Timedelta(days=2)

    def lost(at, bars):
        stamp = at.isoformat()
        entry = {"settlement": stamp, "bars": bars, "funding": 1, "oi": 2}
        return {"after_settlement": {"AAAUSDT": {**entry, "first": stamp, "last": stamp}}}

    writer.chain = [*writer.chain, lost(settles, 3), lost(earlier, 50)]
    record.lose("AAAUSDT", int(settles.value // 1000), "bars", [int(resumed.value // 1000) - 1])
    live_append._contradicted(
        run, "AAAUSDT", int(settles.value // 1000), int(resumed.value // 1000)
    )
    [alert] = record.alerts
    assert (alert.alert, alert.detail["dropped_from"], alert.detail["dropped_to"]) == (
        "SETTLEMENT-CONTRADICTED",
        settles,
        resumed,
    )
    counts = [alert.detail[f"dropped_{kind}"] for kind in ("bars", "funding", "oi")]
    assert counts == [4, 1, 2]


def dead_feed(market: lm.Market, symbol: str, start: pd.Timestamp, stop: pd.Timestamp) -> None:
    """Zero-volume bars at a constant price in [start, stop), as Binance serves a settled
    contract."""

    frozen = lm.price(symbol, start)
    at = start
    while at < stop:
        market.revised[(symbol, lm.ms(at))] = {
            "open": frozen,
            "high": frozen,
            "low": frozen,
            "close": frozen,
            "volume": 0.0,
            "quote_volume": 0.0,
            "trades": 0,
            "taker_buy_volume": 0.0,
            "taker_buy_quote_volume": 0.0,
        }
        at += HOUR


def test_a_contract_that_stops_at_a_settlement_and_trades_again_is_never_skipped(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-LIVE-WINS (R2-1, probe_shortgap B): a notice settles CCCUSDT at S; it stops there and
    trades again at R = S + 2 days, the same contract TRADING in exchangeInfo throughout. It is
    never skipped: the 48 dead bars of [S, R) are clipped and counted, the 26 resumed bars to the
    store's end and their funding are kept in one life, and SETTLEMENT-CONTRADICTED names the
    dropped span and counts (R2-2)."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    settles = lm.BASE_END + pd.Timedelta(hours=6)
    resumed = settles + pd.Timedelta(days=2)
    publish(market, "cccc9999cccc9999cccc9999cccc9999", "CCCUSDT", lm.BASE_END - HOUR, settles)
    dead_feed(market, "CCCUSDT", settles, resumed)
    # four quiet hours after R (no trade): still the resumed life, never clipped again
    dead_feed(market, "CCCUSDT", resumed + 3 * HOUR, resumed + 7 * HOUR)
    reports = []
    for hours in (1, 9, 30, 52, 56, 60, 66, 80):
        at = lm.BASE_END + pd.Timedelta(hours=hours, minutes=5)
        watch(market, log, at - pd.Timedelta(minutes=3))
        reports.append(append(gen, fwd, market, now=at, notices_log=log))
        if hours == 56:  # a resumed bar revised once committed: still compared
            market.revised[("CCCUSDT", lm.ms(resumed + HOUR))] = {"close": 1.0}
    assert all("CCCUSDT" not in report.skipped for report in reports)  # never skipped
    contradicted = [[a for a in r.alerts if a.alert == "SETTLEMENT-CONTRADICTED"] for r in reports]
    assert [len(found) for found in contradicted] == [0, 0, 0, 0, 1, 0, 0, 0]  # once, at R
    revised = f"bars|CCCUSDT|{(resumed + HOUR).isoformat()}"
    assert [(a.alert, a.key) for a in reports[5].alerts] == [("REVISION", revised)]
    assert [a.alert for a in reports[4].alerts] == ["SETTLEMENT-CONTRADICTED"]  # no FUNDING-HALT
    detail = contradicted[4][0].detail
    assert (detail["dropped_from"], detail["dropped_to"]) == (settles, resumed)
    gap_funding = market.funding_events("CCCUSDT", settles, resumed - pd.Timedelta(microseconds=1))
    assert (detail["dropped_bars"], detail["dropped_funding"]) == (48, len(gap_funding))
    assert len(gap_funding) == 6 and detail["dropped_oi"] > 0
    store = CausalStore.open(fwd, verify="appendlog")
    assert [name for name in store.symbols if name.startswith("CCCUSDT")] == ["CCCUSDT"]
    opens = np.asarray(store.raw_array("bars/open")[:, column(store, "CCCUSDT")])
    assert np.isnan(opens[row(store, settles) : row(store, resumed)]).all()  # clipped (R2-2)
    kept = opens[row(store, resumed) : row(store, store.end)]
    assert len(kept) == 26 and np.isfinite(kept).all()  # 48 dropped + 26 kept: all 74 fetched
    funding = store.raw_table("funding")
    mine = funding[funding["symbol"] == "CCCUSDT"]["funding_time"]
    assert not ((mine >= settles) & (mine < resumed)).any()
    assert (mine >= resumed).sum() == 3  # 56h, 64h and 72h


def test_a_new_life_starts_only_after_a_trading_gap(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-LIFE-FROM-GAP on a real writer: ``_cut`` starts a new life only after
    ``termination_gap_days`` without a traded bar, and ends the old one where
    ``lifecycle.settlement_intervals`` would; trading on past a settlement contradicts it."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    writer = forward_store.ForwardWriter(fwd)
    last = lm.BASE_END - HOUR  # AAAUSDT's last traded bar in the store
    gap = pd.Timedelta(days=POLICY.lifecycle.termination_gap_days)
    tolerance = pd.Timedelta(hours=POLICY.lifecycle.match_tolerance_hours)

    def us(stamp: pd.Timestamp) -> int:
        return int(stamp.value // 1000)

    def cut(settled, *opens, resumed=None):
        frame = pd.DataFrame(
            {"open_time": pd.DatetimeIndex(list(opens)).as_unit("us"), "volume": 1.0}
        )
        plan = live_append._Plan(
            "AAAUSDT",
            "AAAUSDT",
            None if settled is None else us(settled),
            us(last),
            None if resumed is None else us(resumed),
        )
        return live_append._cut(writer, plan, frame)

    resumed = lm.BASE_END + gap  # a silence of exactly the gap, from the end of the last bar
    life = f"AAAUSDT@{resumed:%Y%m%d}"
    assert cut(None, resumed) == (
        LifeCut("AAAUSDT", "AAAUSDT", us(lm.BASE_END), life, us(resumed)),
        None,
    )
    assert cut(lm.BASE_END + tolerance, resumed)[0].settled_us == us(lm.BASE_END + tolerance)
    late = lm.BASE_END + tolerance + HOUR  # beyond the tolerance: the last bar's end
    assert cut(late, resumed)[0].settled_us == us(lm.BASE_END)
    settles = lm.BASE_END + HOUR
    # trading on through the settlement: one life, nothing between to clip
    on = LifeCut("AAAUSDT", "AAAUSDT", us(settles), "AAAUSDT", us(settles))
    assert cut(settles, lm.BASE_END, settles) == (on, us(settles))
    assert on.life(us(settles)) == on.life(us(settles - HOUR)) == "AAAUSDT"
    # a silence shorter than the gap: still one life, clipped from the settlement to the bar
    short = resumed - HOUR
    again = LifeCut("AAAUSDT", "AAAUSDT", us(settles), "AAAUSDT", us(short))
    assert cut(settles, short) == (again, us(short))
    assert again.life(us(short - HOUR)) is None and again.life(us(short)) == "AAAUSDT"
    # a contradiction already in the store keeps its clip, and is not returned again
    assert cut(settles, short, resumed=short) == (again, None)
    assert cut(settles + HOUR, lm.BASE_END) == (
        LifeCut("AAAUSDT", "AAAUSDT", us(settles + HOUR)),
        None,
    )


def test_a_contradiction_already_in_the_generation_alerts_once(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """A notice settled within ``termination_gap_days`` of the generation's end, on a contract the
    generation shows trading on: the first forward run finds the contradiction in the store (not
    in its own bars) and alerts once, nothing dropped."""

    log = tmp_path / "notices.jsonl"
    fwd = tmp_path / "forward"
    settles = lm.BASE_END - pd.Timedelta(days=2)
    publish(
        market,
        "bbbb1111bbbb1111bbbb1111bbbb1111",
        "AAAUSDT",
        settles - pd.Timedelta(days=3),
        settles,
    )
    reports = []
    for at in (NOW, NOW + HOUR):
        watch(market, log, at - pd.Timedelta(minutes=3))
        reports.append(append(gen, fwd, market, now=at, notices_log=log))
    [alerts, again] = [
        [a for a in r.alerts if a.alert == "SETTLEMENT-CONTRADICTED"] for r in reports
    ]
    assert [a.key for a in alerts] == [f"AAAUSDT|{settles.isoformat()}"] and again == []
    detail = alerts[0].detail
    assert (detail["dropped_from"], detail["dropped_to"], detail["dropped_bars"]) == (
        settles,
        settles,
        0,
    )


def test_a_settlement_the_generation_reconciled_is_never_contradicted(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """A notice settled ``termination_gap_days`` or more before the generation's end, on a
    contract that still trades, was reconciled by the generation's lifecycle build: no alert."""

    log = tmp_path / "notices.jsonl"
    settles = lm.BASE_END - pd.Timedelta(days=POLICY.lifecycle.termination_gap_days + 1)
    publish(
        market,
        "bbbb1111bbbb1111bbbb1111bbbb1111",
        "AAAUSDT",
        settles - pd.Timedelta(days=3),
        settles,
    )
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    report = append(gen, tmp_path / "forward", market, now=NOW, notices_log=log)
    assert report.committed and report.alerts == ()
    assert "AAAUSDT" in report.fetched


# --------------------------------------------------------------------------------------------------
# R-FORWARD-TERMINATION, the data half: no-notice terminations after the termination gap

GAP = pd.Timedelta(days=POLICY.lifecycle.termination_gap_days)


def silent(market: lm.Market, *symbols: str, hide: bool = True) -> None:
    """``symbols`` trade no more from now on (klines answer -1121); hidden from exchangeInfo
    (delisted without a notice) unless ``hide`` is false (exchangeInfo still TRADING)."""

    market.delisted |= set(symbols)
    if hide:
        market.hidden |= set(symbols)


def canonical_terminations(store: CausalStore, info: dict) -> pd.DataFrame:
    """What a canonical rebuild of the forward store's weeks finds: ``lifecycle.terminations``
    over its bars at its horizon, then ``no_notice_terminations`` with the store's notices (T-3)
    and no adjudication."""

    opens = np.asarray(store.raw_array("bars/open"))
    volumes = np.asarray(store.raw_array("bars/volume"))
    parts = []
    for column, symbol in enumerate(store.symbols):
        present = np.isfinite(opens[:, column])
        parts.append(
            pd.DataFrame(
                {
                    "symbol": symbol,
                    "open_time": store.hours[present],
                    "volume": volumes[present, column],
                }
            )
        )
    bars = pd.concat(parts, ignore_index=True)
    terms = terminations(bars, info, horizon=store.end)
    return no_notice_terminations(terms, notices_from_frame(store.raw_table("notices")), ())


def test_cli_a_silent_life_is_terminated_after_the_gap_as_a_canonical_rebuild_finds(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-FORWARD-TERMINATION: DDDUSDT stops trading without a notice and leaves exchangeInfo.
    The run whose horizon completes the termination gap writes the terminations row (segment
    with its ``available_time``), raises TERMINATION-WITHOUT-NOTICE (exit 4), and a canonical
    rebuild of the store's weeks finds the same ``(symbol, last_real_bar)``; the next run writes
    no second one, and the terminated life is settled where its last bar ended."""

    fwd = tmp_path / "forward"
    log = tmp_path / "notices.jsonl"
    run = ("--forward", str(fwd), "append", "--generation", str(gen), "--notices-log", str(log))
    watch(market, log, NOW - pd.Timedelta(minutes=3))
    assert run_cli(tmp_path, *run).returncode == 0
    last = lm.BASE_END  # DDDUSDT's last traded bar: the one the first run appended
    silent(market, "DDDUSDT")
    before = last + HOUR + GAP - HOUR  # one hour short of the gap
    for at, code in ((before, 0), (last + HOUR + GAP, 4)):
        now = at + pd.Timedelta(minutes=5)
        watch(market, log, now - pd.Timedelta(minutes=3))
        result = run_cli(tmp_path, *run, now=now, delisted=["DDDUSDT"], hidden=["DDDUSDT"])
        assert result.returncode == code, result.stdout + result.stderr
    assert f"TERMINATION-WITHOUT-NOTICE DDDUSDT|{last.isoformat()}" in result.stdout
    store = CausalStore.open(fwd, kind="forward", verify=True)
    table = store.raw_table("terminations")
    assert list(zip(table["symbol"], table["last_real_bar"], strict=True)) == [("DDDUSDT", last)]
    pd.testing.assert_frame_equal(
        table.reset_index(drop=True), canonical_terminations(store, market.exchange_info())
    )
    segment = forward_store.read_segments(fwd, "terminations")
    assert list(segment.columns) == ["symbol", "last_real_bar", "available_time"]
    assert len(segment) == 1 and segment["available_time"].iloc[0] >= last + HOUR + GAP
    again = last + HOUR + GAP + HOUR + pd.Timedelta(minutes=5)
    watch(market, log, again - pd.Timedelta(minutes=3))
    after = run_cli(tmp_path, *run, now=again, delisted=["DDDUSDT"], hidden=["DDDUSDT"])
    assert after.returncode == 0, after.stdout + after.stderr  # terminated once
    assert '"DDDUSDT": "settled"' in after.stdout
    assert len(CausalStore.open(fwd, verify="appendlog").raw_table("terminations")) == 1


def _notice_case(
    tmp_path: Path,
    gen: Path,
    market: lm.Market,
    symbol: str,
    *,
    notice: tuple[pd.Timestamp, pd.Timestamp] | None = None,
    during: tuple[pd.Timestamp, pd.Timestamp] | None = None,
    cancelled: bool = False,
) -> tuple[CausalStore, list[list], pd.DataFrame]:
    """Review probe ``probe_terminations``: ``symbol`` falls silent (and leaves exchangeInfo) at
    its last traded bar; ``notice`` is published before it stops, ``during`` in the gap;
    ``cancelled``: it first trades on through the notice's settlement for two days. Runs every
    hour around the gap; returns the store, each run's alerts, and the canonical rebuild with the
    store's notices."""

    log, fwd = tmp_path / "notices.jsonl", tmp_path / "forward"
    if notice is not None:
        publish(market, "dddd3333dddd3333dddd3333dddd3333", symbol, *notice)

    def run(at: pd.Timestamp) -> list:
        watch(market, log, at - pd.Timedelta(minutes=3))
        return list(append(gen, fwd, market, now=at, notices_log=log).alerts)

    alerts = [run(NOW)]
    stop = lm.BASE_END  # the last traded bar the first run appends
    if cancelled:
        alerts += [run(lm.BASE_END + pd.Timedelta(hours=h, minutes=5)) for h in (3, 48)]
        stop = lm.BASE_END + pd.Timedelta(hours=47)
    silent(market, symbol)
    if during is not None:
        publish(market, "eeee5555eeee5555eeee5555eeee5555", symbol, *during)
    for hours in (72, 168, 169, 170):  # 169 h after the last bar opened: the gap is complete
        alerts.append(run(stop + pd.Timedelta(hours=hours, minutes=5)))
    store = CausalStore.open(fwd, verify="appendlog")
    return store, alerts, canonical_terminations(store, market.exchange_info())


def _terminations_of(store: CausalStore) -> pd.DataFrame:
    return store.raw_table("terminations").reset_index(drop=True)


def test_a_life_whose_end_a_notice_explains_is_never_terminated_here(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """Probe N3 (R-TERMINATION-CANONICAL-MATCH): a notice settling where DDDUSDT's last bar ends
    explains its end; the notice path settles it, no row on either side."""

    last = lm.BASE_END
    store, alerts, canonical = _notice_case(
        tmp_path, gen, market, "DDDUSDT", notice=(last - 5 * HOUR, last + HOUR)
    )
    assert canonical.empty and _terminations_of(store).empty
    assert not {a.alert for run in alerts for a in run} & {
        "TERMINATION-WITHOUT-NOTICE",
        "TERMINATION-UNMATCHED",
    }


@pytest.mark.parametrize(
    ("case", "symbol", "kwargs"),
    [
        (  # N1: announced before the stop, settling 30 days later: it explains nothing
            "N1",
            "DDDUSDT",
            {"notice": (lm.BASE_END - HOUR, lm.BASE_END + pd.Timedelta(days=30))},
        ),
        (  # N2: announced during the gap: not in force when trading ended
            "N2",
            "DDDUSDT",
            {"during": (lm.BASE_END + pd.Timedelta(days=3), lm.BASE_END + pd.Timedelta(days=20))},
        ),
        (  # N4: an old cancelled delisting, then a silent death with no new notice
            "N4",
            "CCCUSDT",
            {"notice": (lm.BASE_END - 5 * HOUR, lm.BASE_END + 2 * HOUR), "cancelled": True},
        ),
    ],
)
def test_a_life_notices_name_without_explaining_its_end_is_terminated_unmatched(
    tmp_path: Path, gen: Path, market: lm.Market, case: str, symbol: str, kwargs: dict
) -> None:
    """Probes N1, N2 and N4 (R-TERMINATION-CANONICAL-MATCH): the row is written exactly as a
    canonical rebuild given the store's notices lists it (``unmatched``), with one
    TERMINATION-UNMATCHED naming the nearest notice; N4's dead contract no longer goes
    unterminated."""

    store, alerts, canonical = _notice_case(tmp_path, gen, market, symbol, **kwargs)
    table = _terminations_of(store)
    pd.testing.assert_frame_equal(table, canonical)
    assert list(table["symbol"]) == [symbol]
    last = table["last_real_bar"].iloc[0]
    unmatched = [a for run in alerts for a in run if a.alert == "TERMINATION-UNMATCHED"]
    assert [a.key for a in unmatched] == [f"{symbol}|{last.isoformat()}"]
    assert unmatched[0].detail["nearest_notice_id"] in set(store.raw_table("notices")["notice_id"])
    assert "TERMINATION-WITHOUT-NOTICE" not in {a.alert for run in alerts for a in run}
    if case == "N4":
        assert "SETTLEMENT-CONTRADICTED" in {a.alert for a in alerts[1]}  # the cancellation


def test_a_termination_names_the_gap_rows_a_canonical_rebuild_clips(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """T-2: DDDUSDT is served as a dead feed (zero-volume bars, funding and OI going on) and has
    left exchangeInfo. The alert names the span from the end of its last bar to the run's horizon
    and the bars, funding events and OI buckets the store kept there."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    last = lm.BASE_END
    dead_feed(market, "DDDUSDT", last + HOUR, last + 2 * GAP)
    market.hidden.add("DDDUSDT")
    report = append(gen, fwd, market, now=last + HOUR + GAP + pd.Timedelta(minutes=5))
    [alert] = [a for a in report.alerts if a.alert == "TERMINATION-WITHOUT-NOTICE"]
    detail = alert.detail
    horizon = last + HOUR + GAP
    assert (detail["kept_from"], detail["kept_to"]) == (last + HOUR, horizon)
    store = CausalStore.open(fwd, verify="appendlog")
    column = list(store.symbols).index("DDDUSDT")
    span = np.asarray((store.hours >= last + HOUR) & (store.hours < horizon))
    bars = int(np.isfinite(np.asarray(store.raw_array("bars/open"))[span, column]).sum())
    oi_span = np.asarray(store.raw_array(OI_ARRAYS[0]))[span, column]
    funding = store.raw_table("funding")
    events = funding[
        (funding["symbol"] == "DDDUSDT")
        & (funding["funding_time"] >= last + HOUR)
        & (funding["funding_time"] < horizon)
    ]
    assert detail["kept_bars"] == bars == int(GAP // HOUR)  # every dead hour of the gap
    assert detail["kept_funding"] == len(events) == 21
    assert detail["kept_oi"] == int(np.isfinite(oi_span).sum()) > 0


def test_a_silent_life_whose_contract_still_trades_is_never_terminated(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """R-LIVE-WINS: exchangeInfo still shows DDDUSDT's own contract TRADING: no row, one
    SILENT-BUT-TRADING alert for a look."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    silent(market, "DDDUSDT", hide=False)
    reports = [
        append(gen, fwd, market, now=lm.BASE_END + HOUR + GAP + pd.Timedelta(hours=h, minutes=5))
        for h in (0, 1)
    ]
    key = f"DDDUSDT|{lm.BASE_END.isoformat()}"
    assert [(a.alert, a.key) for a in reports[0].alerts] == [("SILENT-BUT-TRADING", key)]
    assert reports[1].alerts == ()  # once
    assert reports[1].skipped["DDDUSDT"] == "invalid_symbol"  # still asked for, never "settled"
    assert CausalStore.open(fwd, verify="appendlog").raw_table("terminations").empty


def test_the_terminations_stage_on_a_real_writer(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    """``stage_terminations`` at its boundaries: the gap complete exactly at the horizon, one hour
    short, a life already terminated, a life a notice names, and a gap the generation's end
    already decided."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    writer = forward_store.ForwardWriter(fwd)
    last = writer.end - HOUR  # every life's last traded bar
    gap_rows = writer.rows + int(GAP // HOUR)  # horizon = last + 1h + gap

    def stage(rows: int, *, notices=(), at=None):
        record = Recorder(known=frozenset(), say=lambda line: None)
        staged = stage_terminations(
            writer, record, rows=rows, notices=notices, index={}, at=at or NOW + GAP
        )
        return staged, record

    short, record = stage(gap_rows - 1)
    assert short.table is None and record.alerts == []
    full, record = stage(gap_rows)
    names = sorted(full.rows["symbol"])
    assert names == sorted(writer.symbols)  # nothing traded since: every life, once
    assert (full.rows["last_real_bar"] == last).all()
    assert (full.rows["available_time"] == NOW + GAP).all()  # the run's own time
    assert [a.alert for a in record.alerts] == ["TERMINATION-WITHOUT-NOTICE"] * len(names)
    assert list(full.table["symbol"]) == names

    def notice(settles, announced=last, notice_id="n1") -> Notice:
        return Notice(
            notice_id=notice_id,
            symbol="AAAUSDT",
            kind="delist",
            announced_at=announced,
            settlement_at=settles,
            source="cms",
            title="t",
            url="",
            raw_sha256="0" * 64,
        )

    tolerance = pd.Timedelta(hours=POLICY.lifecycle.match_tolerance_hours)
    ended = last + HOUR
    for explains in (notice(ended), notice(ended + tolerance), notice(ended - tolerance)):
        some, record = stage(gap_rows, notices=(explains,))  # the notice path's: no row
        assert "AAAUSDT" not in set(some.rows["symbol"]) and len(some.rows) == len(names) - 1
    for unexplained in (
        notice(None),  # a status-only signal: never in force
        notice(ended + tolerance + pd.Timedelta(microseconds=1)),
        notice(ended, announced=ended + tolerance),  # announced too late to be in force
    ):
        some, record = stage(gap_rows, notices=(unexplained,))
        assert len(some.rows) == len(names)
        [unmatched] = [a for a in record.alerts if a.alert == "TERMINATION-UNMATCHED"]
        assert unmatched.key == f"AAAUSDT|{last.isoformat()}"
        assert unmatched.detail["nearest_notice_id"] == "n1"
    later = notice(ended + 5 * tolerance, announced=last - HOUR, notice_id="n0")
    some, record = stage(gap_rows, notices=(later, notice(ended)))  # the latest is in force
    assert "AAAUSDT" not in set(some.rows["symbol"])
    real = writer.table
    writer.table = lambda name: full.table if name == "terminations" else real(name)  # written
    again, record = stage(gap_rows + 5)
    assert again.table is None and record.alerts == []  # each life once
    del writer.table
    writer.chain = [{**writer.chain[0], "end": (last + HOUR + GAP).isoformat()}, *writer.chain[1:]]
    decided, record = stage(gap_rows)
    assert decided.table is None and record.alerts == []  # the generation's build decided it


def test_a_terminations_segment_row_is_never_available_before_its_gap() -> None:
    last = lm.BASE_END
    frame = pd.DataFrame(
        {
            "symbol": pd.array(["DDDUSDT"], dtype=STRING),
            "last_real_bar": pd.Series([last], dtype=TIMESTAMP),
            "available_time": pd.Series([last + HOUR + GAP], dtype=TIMESTAMP),
        }
    )
    assert forward_store.check_segment("terminations", frame) is frame
    early = frame.assign(available_time=frame["available_time"] - pd.Timedelta(microseconds=1))
    with pytest.raises(DatasetError, match="available before its event"):
        forward_store.check_segment("terminations", early)
    with pytest.raises(DatasetError, match="columns"):
        forward_store.check_segment("terminations", frame.drop(columns="available_time"))


# --------------------------------------------------------------------------------------------------
# the CLI, as a subprocess against the synthetic market


def run_cli(
    tmp_path: Path, *args: str, now: pd.Timestamp = NOW, script: Path = SCRIPT, **config
) -> subprocess.CompletedProcess:
    path = lm.write_config(tmp_path / "market.json", now=now.isoformat(), **config)
    return subprocess.run(
        [sys.executable, "-c", lm.BOOTSTRAP, str(script), "--now", now.isoformat(), *args],
        capture_output=True,
        text=True,
        env=lm.environment(REPO, path),
        cwd=REPO,
        timeout=300,
        check=False,
    )


def test_cli_exit_codes(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    log = tmp_path / "notices.jsonl"  # explicit: the repository's default log is never read
    watch(market, log, NOW - pd.Timedelta(minutes=2))
    common = ("--forward", str(fwd))
    run = ("append", "--generation", str(gen), "--notices-log", str(log))
    ok = run_cli(tmp_path, *common, *run)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert '"committed": true' in ok.stdout

    watch(market, log, NOW + HOUR - pd.Timedelta(minutes=2))  # a healthy detector each run
    stale = run_cli(tmp_path, *common, *run, now=NOW + HOUR, ticker_missing=["CCCUSDT"])
    assert stale.returncode == 0, stale.stdout + stale.stderr  # one run of mismatch: no alert

    banned = run_cli(tmp_path, *common, *run, now=NOW + 2 * HOUR, forbidden=["/fapi/v1/klines"])
    assert banned.returncode == 2, banned.stdout + banned.stderr
    assert "BAN" in banned.stdout
    backing = run_cli(tmp_path, *common, *run, now=NOW + 2 * HOUR)
    assert backing.returncode == 2 and "backing off" in backing.stdout

    assert run_cli(tmp_path, *common, "verify", "--notices-log", str(log)).returncode == 0
    assert run_cli(tmp_path, *common, "status").returncode == 0
    layout = json.loads((fwd / MANIFEST).read_bytes())["layout"]
    path = fwd / layout / "bars" / "close.npy"
    array = np.load(path, mmap_mode="r+")
    array[row(CausalStore.open(fwd, kind="forward", verify=False), lm.BASE_END), 0] += 1.0
    array.flush()
    del array
    tampered = run_cli(tmp_path, *common, "verify", "--notices-log", str(log))
    assert tampered.returncode == 3, tampered.stdout + tampered.stderr
    refused = run_cli(tmp_path, *common, *run, now=NOW + 3 * HOUR)
    assert refused.returncode == 3, refused.stdout + refused.stderr  # never an exit 1


def test_cli_revision_alerts_exit_4(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    log = tmp_path / "notices.jsonl"
    watch(market, log, NOW - pd.Timedelta(minutes=2))
    base = ("--forward", str(fwd), "append", "--generation", str(gen))
    run = (*base, "--notices-log", str(log))
    assert run_cli(tmp_path, *run).returncode == 0
    revised = [{"symbol": "AAAUSDT", "open_ms": lm.ms(lm.BASE_END), "values": {"close": 99.0}}]
    review = run_cli(tmp_path, *run, now=NOW + HOUR, revised=revised)
    assert review.returncode == 4, review.stdout + review.stderr
    missing = tmp_path / "missing.jsonl"
    armed = run_cli(tmp_path, *base, "--armed", "--notices-log", str(missing), now=NOW + 2 * HOUR)
    assert armed.returncode == 3 and "NOTICES-LOG-REWRITTEN" in armed.stdout  # bound (R3-1)
    unbound = ("--forward", str(tmp_path / "unbound"), "append", "--generation", str(gen))
    fresh = run_cli(tmp_path, *unbound, "--armed", "--notices-log", str(missing), now=NOW)
    assert fresh.returncode == 3 and "DETECTOR-MISSING" in fresh.stdout


def test_cli_a_malformed_log_entry_or_argument_is_a_refusal_never_an_exit_1(
    tmp_path: Path, gen: Path
) -> None:
    log = tmp_path / "notices.jsonl"
    hashchain.append(log, [{"kind": "cycle", "complete": True}], chain=[])
    run = ("--forward", str(tmp_path / "forward"), "append", "--generation", str(gen))
    result = run_cli(tmp_path, *run, "--notices-log", str(log))
    assert result.returncode == 3, result.stdout + result.stderr
    assert "REFUSED" in result.stdout and "malformed" in result.stdout
    bad = run_cli(tmp_path, "--now", "not-a-time", *run)
    assert bad.returncode == 3 and "REFUSED: " in bad.stdout, bad.stdout + bad.stderr


def test_cli_universe_divergence_exits_3(tmp_path: Path, market: lm.Market) -> None:
    gen = lm.generation(tmp_path, "tampered")
    fwd = tmp_path / "forward"
    log = tmp_path / "notices.jsonl"
    later = lm.BASE_END + pd.Timedelta(hours=2, minutes=5)
    watch(market, log, lm.BASE_END + pd.Timedelta(hours=2, minutes=1))
    result = run_cli(
        tmp_path,
        "--forward",
        str(fwd),
        "append",
        "--generation",
        str(gen),
        "--notices-log",
        str(log),
        now=later,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "UNIVERSE-DIVERGENCE" in result.stdout
