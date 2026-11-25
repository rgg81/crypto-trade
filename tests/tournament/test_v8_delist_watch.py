"""Task 35: the delisting detector (``desk/delist_watch.py``, ``scripts/top40v8_delist_watch.py``).

Every test drives the real cycle against a synthetic Binance served by ``httpx.MockTransport``
(``tests/fixtures/top40v8/live_market.py``): the CMS listing and detail endpoints, exchangeInfo and
the price ticker through the local proxy. The CLI tests run the script as a subprocess whose every
``httpx.Client`` answers from the same synthetic market. The review probes of fix round 1
(``probe_relist``, ``probe_cms_abort``, ``probe_cms_429``) are tests here.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pandas as pd
import pytest
from tests.fixtures.top40v8 import live_market as lm

from crypto_trade.tournament.v8 import hashchain
from crypto_trade.tournament.v8.acquire import notices
from crypto_trade.tournament.v8.desk import delist_watch, notices_log
from crypto_trade.tournament.v8.desk.delist_watch import NoticesLogError, watch_once
from crypto_trade.tournament.v8.lifecycle import Notice, canonical_notices
from crypto_trade.tournament.v8.policy import POLICY

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "top40v8_delist_watch.py"
NOW = lm.BASE_END + pd.Timedelta(hours=1, minutes=5)
CODE_A = "aaaa0000aaaa0000aaaa0000aaaa0000"
CODE_B = "bbbb1111bbbb1111bbbb1111bbbb1111"
CODE_C = "cccc2222cccc2222cccc2222cccc2222"
CODE_D = "dddd3333dddd3333dddd3333dddd3333"
OLD = "0ld0ld0ld0ld0ld0ld0ld0ld0ld0ld00"
NEW = "new0new0new0new0new0new0new0new0"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notices, "_sleep", lambda seconds: None)


@pytest.fixture
def market() -> lm.Market:
    return lm.Market(now=NOW)


def cycle(market: lm.Market, log: Path, now: pd.Timestamp | None = None, **kwargs):
    if now is not None:
        market.now = now
    kwargs.setdefault("clock", lambda: market.now)
    with market.proxy_client() as proxy, market.cms_client() as cms_client:
        return watch_once(log, proxy=proxy, cms_client=cms_client, now=market.now, **kwargs)


def cms_requests(market: lm.Market) -> list[str]:
    return [str(r.url) for r in market.requests if r.url.host == "www.binance.com"]


def entries(log: Path, kind: str) -> list[dict]:
    return [entry for entry in delist_watch.read_notices_log(log) if entry["kind"] == kind]


def publish_delisting(
    market: lm.Market,
    code: str,
    symbol: str,
    *,
    catalog: int = 161,
    settles=None,
    published=None,
    lag="20s",
) -> tuple[pd.Timestamp, pd.Timestamp]:
    published = published if published is not None else market.now - pd.Timedelta(hours=2)
    settles = settles if settles is not None else market.now + pd.Timedelta(days=3)
    release = published + pd.Timedelta(lag)
    market.publish(
        catalog,
        lm.delisting_article(code, symbol, published, settles.floor("h")),
        release_ms=lm.ms(release),
    )
    return release, settles.floor("h")


# --------------------------------------------------------------------------------------------------
# signals, revisions, the heartbeat


def test_the_first_signal_wins_and_later_notices_are_revisions(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    release, settles = publish_delisting(market, CODE_A, "AAAUSDT")
    first = cycle(market, log, clock=lambda: NOW + pd.Timedelta(seconds=40))
    assert [s.symbol for s in first.signals] == ["AAAUSDT"]
    signal = first.signals[0]
    assert (signal.notice_id, signal.source, signal.kind) == (CODE_A, "cms", "delist")
    # R-ANNOUNCED-AT: the listing's releaseDate (20 s after publishDate) wins, via record_listing
    assert signal.announced_at == release
    assert signal.observed_at == NOW
    assert signal.written_at == NOW + pd.Timedelta(seconds=40)  # R-NOTICE-WRITTEN-AT
    assert signal.available_at == signal.written_at
    assert signal.settlement_at == settles
    assert first.exit_code == 0 and first.alerts == () and first.complete
    archive = notices.NoticeArchive(tmp_path / "cms")
    assert archive.listing(CODE_A)["release_ms"] == lm.ms(release)
    [beat] = entries(log, "cycle")
    assert (beat["started_at"], beat["completed_at"], beat["complete"]) == (
        NOW.isoformat(),
        (NOW + pd.Timedelta(seconds=40)).isoformat(),
        True,
    )

    # Five minutes later: a second notice names AAAUSDT (a new date) and exchangeInfo shows the
    # matching deliveryDate. First signal wins for the exit; the notice is logged as a revision.
    later = settles + pd.Timedelta(days=2)
    publish_delisting(market, CODE_B, "AAAUSDT", catalog=48, settles=later)
    market.delivery["AAAUSDT"] = lm.ms(later)
    second = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert second.signals == ()
    assert [(r.notice_id, r.entry, r.settlement_at) for r in second.revisions] == [
        (CODE_B, "revision", later)
    ]
    assert second.repeats == 2  # the first notice again (still on page 1), and exchangeInfo
    assert second.alerts == ()  # the revision matches the new deliveryDate
    chain = delist_watch.read_notices_log(log)
    assert [(s.symbol, s.notice_id) for s in delist_watch.signals(chain)] == [("AAAUSDT", CODE_A)]
    assert [s.notice_id for s in delist_watch.notices_of(chain)] == [CODE_A, CODE_B]
    assert len(delist_watch.cycles(chain)) == 2

    # Five minutes later both notices are still on page 1: each is logged once, never again
    third = cycle(market, log, now=NOW + pd.Timedelta(minutes=10))
    assert third.signals == () and third.revisions == () and third.repeats == 3
    chain = delist_watch.read_notices_log(log)
    assert [s.notice_id for s in delist_watch.notices_of(chain)] == [CODE_A, CODE_B]


def test_exchange_info_status_and_delivery_signal_without_a_notice(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    market.status["BBBUSDT"] = "SETTLING"
    report = cycle(market, log)
    [signal] = report.signals
    assert signal.symbol == "BBBUSDT" and signal.source == "exchange_info"
    assert signal.notice_id == f"exinfo-BBBUSDT-{NOW:%Y%m%d%H%M}"
    assert signal.announced_at == signal.observed_at == NOW
    assert signal.settlement_at is None
    # NEWUSDT is PENDING_TRADING (not onboarded yet): a listing, never a delisting
    assert "NEWUSDT" not in {s.symbol for s in report.signals}
    onboards = {e["symbol"]: e["onboard_ms"] for e in entries(log, "onboard")}
    assert onboards["NEWUSDT"] == lm.ms(lm.NEW_ONBOARD)


# --------------------------------------------------------------------------------------------------
# R-NOTICE-LIFE (probe_relist)


def relisted_market(t0: pd.Timestamp) -> lm.Market:
    market = lm.Market(now=t0)
    market.listed["EEEUSDT"] = t0 - pd.Timedelta(days=5)  # relisted 5 days ago
    return market


def test_an_earlier_lifes_notice_is_history_never_a_signal(tmp_path: Path) -> None:
    """Probe (a): a fresh log, the old delisting notice still on page 1, the ticker trading again:
    no false exit signal for the trading contract."""

    t0 = lm.BASE_END
    market = relisted_market(t0)
    old_settle = (t0 - pd.Timedelta(days=17)).floor("h")
    publish_delisting(
        market, OLD, "EEEUSDT", published=t0 - pd.Timedelta(days=20), settles=old_settle
    )
    log = tmp_path / "notices.jsonl"
    report = cycle(market, log)
    assert report.signals == () and report.history == 1
    [history] = entries(log, "history")
    assert (history["notice_id"], history["symbol"]) == (OLD, "EEEUSDT")
    again = cycle(market, log, now=t0 + pd.Timedelta(minutes=5))
    assert again.history == 0 and again.repeats >= 1  # logged once

    # probe (b): the real delisting of the current life, ten days later, is signalled
    new_pub = t0 + pd.Timedelta(days=10)
    new_settle = (t0 + pd.Timedelta(days=13)).floor("h")
    market.now = new_pub + pd.Timedelta(minutes=1)
    publish_delisting(market, NEW, "EEEUSDT", published=new_pub, settles=new_settle)
    market.delivery["EEEUSDT"] = lm.ms(new_settle)
    report = cycle(market, log, now=new_pub + pd.Timedelta(minutes=2))
    assert [(s.symbol, s.notice_id) for s in report.signals] == [("EEEUSDT", NEW)]
    assert report.alerts == ()


def test_a_relisted_ticker_signals_again_from_the_cms_alone(tmp_path: Path) -> None:
    """Probe (c): a continuous log signals the first delisting; the ticker relists and is delisted
    again. The CMS signals the second one even when exchangeInfo says nothing new."""

    t0 = lm.BASE_END
    old_pub = t0 - pd.Timedelta(days=20)
    market = lm.Market(now=old_pub + pd.Timedelta(minutes=1))
    publish_delisting(
        market,
        OLD,
        "EEEUSDT",
        published=old_pub,
        settles=(t0 - pd.Timedelta(days=17)).floor("h"),
    )
    log = tmp_path / "notices.jsonl"
    first = cycle(market, log, now=old_pub + pd.Timedelta(minutes=2))
    assert [(s.symbol, s.notice_id) for s in first.signals] == [("EEEUSDT", OLD)]

    market.listed["EEEUSDT"] = t0 - pd.Timedelta(days=5)  # relisted after the settlement
    market.server_lag = pd.Timedelta(hours=64)  # serverTime as live today: recorded, not judged
    new_pub = t0 + pd.Timedelta(days=10)
    publish_delisting(
        market,
        NEW,
        "EEEUSDT",
        published=new_pub,
        settles=(t0 + pd.Timedelta(days=13)).floor("h"),
    )
    report = cycle(market, log, now=new_pub + pd.Timedelta(minutes=2))
    assert [(s.symbol, s.notice_id) for s in report.signals] == [("EEEUSDT", NEW)]
    assert (
        report.server_time
        == (new_pub + pd.Timedelta(minutes=2) - pd.Timedelta(hours=64)).isoformat()
    )


def test_exchange_info_signals_a_relisted_ticker_again(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    market.status["CCCUSDT"] = "SETTLING"
    assert [s.symbol for s in cycle(market, log).signals] == ["CCCUSDT"]
    later = NOW + pd.Timedelta(days=20)
    market.listed["CCCUSDT"] = later - pd.Timedelta(days=1)  # onboarded again after the signal
    assert [s.symbol for s in cycle(market, log, now=later).signals] == ["CCCUSDT"]
    market.listed["CCCUSDT"] = lm.START  # no relisting: a repeat
    again = cycle(market, log, now=later + pd.Timedelta(minutes=5))
    assert again.signals == () and again.repeats == 1


# --------------------------------------------------------------------------------------------------
# R-EXCHANGEINFO-CONTENT-FRESHNESS


def test_a_stale_server_time_with_fresh_content_is_read_and_never_alerts(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    market.server_lag = pd.Timedelta(hours=64)  # live today
    market.delivery["AAAUSDT"] = lm.ms(NOW + pd.Timedelta(days=2))
    market.status["BBBUSDT"] = "SETTLING"
    for k in range(4):
        report = cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k))
        assert report.exchange_info_mismatch == 0
        assert "STALE-EXCHANGE-INFO" not in {a.alert for a in report.alerts}
    signals = delist_watch.signals(delist_watch.read_notices_log(log))
    assert {s.symbol for s in signals} == {"AAAUSDT", "BBBUSDT"}
    assert [e["key"] for e in entries(log, "alert")] == [  # the STG check is alive
        f"AAAUSDT|{lm.ms(NOW + pd.Timedelta(days=2))}"
    ]


def test_a_content_mismatch_for_three_cycles_is_exactly_one_alert(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    market.ticker_missing = {"CCCUSDT"}  # TRADING in exchangeInfo, gone from the live ticker
    market.status["BBBUSDT"] = "SETTLING"
    reports = [cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k)) for k in range(5)]
    assert [s.symbol for s in reports[0].signals] == ["BBBUSDT"]  # never skipped over freshness
    assert [r.exchange_info_mismatch for r in reports] == [1, 2, 3, 4, 5]
    # R-DETECTOR-HEALTH: a cycle completes only while the content is judged fresh
    assert [r.complete for r in reports] == [True, True, False, False, False]
    stale = [[a for a in r.alerts if a.alert == "STALE-EXCHANGE-INFO"] for r in reports]
    assert [len(found) for found in stale] == [0, 0, 1, 0, 0]
    assert stale[2][0].detail["only_in_exchange_info"] == ["CCCUSDT"]
    market.ticker_missing = set()
    healed = cycle(market, log, now=NOW + pd.Timedelta(minutes=30))
    assert healed.exchange_info_mismatch == 0
    market.ticker_missing = {"CCCUSDT"}
    episode = [cycle(market, log, now=NOW + pd.Timedelta(minutes=35 + 5 * k)) for k in range(3)]
    assert [len([a for a in r.alerts if a.alert == "STALE-EXCHANGE-INFO"]) for r in episode] == [
        0,
        0,
        1,
    ]  # a new episode, a new alert


def test_an_old_newest_price_time_is_a_mismatch(tmp_path: Path, market: lm.Market) -> None:
    market.ticker_lag = pd.Timedelta(minutes=30)
    report = cycle(market, tmp_path / "notices.jsonl")
    assert report.exchange_info_mismatch == 1


# --------------------------------------------------------------------------------------------------
# alerts


def test_a_delivery_date_moved_without_a_notice_raises_an_alert(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    first_date = lm.ms((NOW + pd.Timedelta(days=2)).floor("h"))
    market.delivery["CCCUSDT"] = first_date
    market.delivery["EEEUSDT"] = lm.ms(NOW - pd.Timedelta(days=30))  # settled long ago: history
    report = cycle(market, log)
    keys = [(a.alert, a.key) for a in report.alerts]
    assert keys == [("DELIVERY-WITHOUT-NOTICE", f"CCCUSDT|{first_date}")]
    assert report.exit_code == 4
    assert {s.symbol for s in report.signals} == {"CCCUSDT", "EEEUSDT"}

    again = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert again.alerts == () and again.exit_code == 0  # logged once

    moved = lm.ms((NOW + pd.Timedelta(days=4)).floor("h"))  # the date moves again: STG
    market.delivery["CCCUSDT"] = moved
    report = cycle(market, log, now=NOW + pd.Timedelta(minutes=10))
    assert [(a.alert, a.key) for a in report.alerts] == [
        ("DELIVERY-WITHOUT-NOTICE", f"CCCUSDT|{moved}")
    ]

    del market.delivery["CCCUSDT"]  # withdrawn: a cancellation is an alert too
    report = cycle(market, log, now=NOW + pd.Timedelta(minutes=15))
    assert [a.key for a in report.alerts] == [f"CCCUSDT|cancelled|{moved}"]
    moves = [(e["symbol"], e["delivery_ms"]) for e in entries(log, "delivery")]
    assert ("CCCUSDT", lm.PLACEHOLDER_MS) in moves


def test_a_reference_notice_matches_a_delivery_date(tmp_path: Path, market: lm.Market) -> None:
    settles = (NOW + pd.Timedelta(days=2)).floor("h")
    market.delivery["DDDUSDT"] = lm.ms(settles)
    reference = canonical_notices(
        [
            Notice(
                notice_id=CODE_D,
                symbol="DDDUSDT",
                kind="delist",
                announced_at=NOW - pd.Timedelta(days=1),
                settlement_at=settles,
                source="cms",
                title="t",
                url="u",
                raw_sha256="0" * 64,
            )
        ]
    )
    report = cycle(market, tmp_path / "notices.jsonl", reference_notices=reference)
    assert report.alerts == ()


def test_an_unparseable_futures_notice_raises_an_alert(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    published = NOW - pd.Timedelta(hours=1)
    title = "Binance Futures Will Delist USDⓈ-M GGGUSDT Perpetual Contract"
    no_contract = (
        "<p>Binance Futures will close all positions and conduct an automatic settlement at "
        "2026-06-20 09:00 (UTC).</p>"
    )
    no_schedule = "<p>Binance Futures will share more details about this soon.</p>"
    spot_only = "<p>Binance will delist and cease trading on the XYZ/BTC spot trading pair.</p>"
    release = lm.ms(published)
    market.publish(161, lm.article(CODE_A, title, no_contract, published), release_ms=release)
    other = "Binance Futures Will Delist USDⓈ-M HHHUSDT Perpetual Contract"
    market.publish(161, lm.article(CODE_B, other, no_schedule, published), release_ms=release)
    spot = "Binance Will Delist XYZ on 2026-06-30"
    market.publish(161, lm.article(CODE_C, spot, spot_only, published), release_ms=release)
    report = cycle(market, log)
    alerts = {(a.alert, a.key) for a in report.alerts}
    assert alerts == {("UNPARSEABLE-NOTICE", CODE_A), ("UNPARSEABLE-NOTICE", CODE_B)}
    assert "names no contract" in next(a for a in report.alerts if a.key == CODE_A).detail["error"]
    assert report.signals == () and report.exit_code == 4

    details = sum("detail" in url for url in cms_requests(market))
    again = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert again.alerts == () and again.exit_code == 0  # archived: not fetched, not re-alerted
    assert sum("detail" in url for url in cms_requests(market)) == details


# --------------------------------------------------------------------------------------------------
# CMS failures: isolated, retried, alerted (probe_cms_abort, probe_cms_429)


def test_one_unserved_article_never_blinds_the_other_catalogs(
    tmp_path: Path, market: lm.Market
) -> None:
    dead = "deadbeefdeadbeefdeadbeefdeadbeef"
    market.articles.setdefault(161, []).insert(
        0, {"code": dead, "title": "Binance Will Delist XYZ", "releaseDate": lm.ms(NOW)}
    )
    publish_delisting(market, CODE_A, "AAAUSDT", catalog=48)
    log = tmp_path / "notices.jsonl"
    reports = [cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k)) for k in range(4)]
    assert [s.symbol for s in reports[0].signals] == ["AAAUSDT"]  # catalog 48 was still read
    assert all(r.complete and r.cms_complete for r in reports)  # every listing page read
    assert [[f[0] for f in r.failures] for r in reports] == [[f"article:{dead}"]] * 4
    unavailable = [
        [a.key for a in r.alerts if a.alert == "CMS-ARTICLE-UNAVAILABLE"] for r in reports
    ]
    assert unavailable == [[], [], [f"article:{dead}|{NOW.isoformat()}"], []]
    assert [r.exit_code for r in reports] == [2, 2, 4, 2]


def test_a_broken_archive_entry_is_an_article_failure_never_an_exit_1(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    publish_delisting(market, CODE_A, "AAAUSDT")
    publish_delisting(market, CODE_B, "BBBUSDT", catalog=48)
    cycle(market, log)
    (tmp_path / "cms" / f"{CODE_A}.json").write_text('{"tampered": true}')
    report = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert [f[0] for f in report.failures] == [f"article:{CODE_A}"]
    assert "NoticeArchiveError" in report.failures[0][1]
    assert report.complete and report.exit_code == 2


def test_a_failing_listing_page_is_retried_and_alerted(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    real = market._cms

    def no_157(request):
        if request.url.params.get("catalogId") == "157":
            return httpx.Response(200, json={"success": False})
        return real(request)

    market._cms = no_157  # type: ignore[method-assign]
    market.status["BBBUSDT"] = "SETTLING"
    reports = [cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k)) for k in range(3)]
    # R-DETECTOR-HEALTH: exchangeInfo was read fresh, so each cycle completes; the CMS's own
    # completeness is false, and its failure alerts on its own
    assert all(r.complete and not r.cms_complete for r in reports)
    assert [s.symbol for s in reports[0].signals] == ["BBBUSDT"]
    beats = delist_watch.cycles(delist_watch.read_notices_log(log))
    assert all(beat["listed"] == [48, 49, 161] for beat in beats)  # the others still read
    assert [a.alert for a in reports[2].alerts] == ["CMS-UNAVAILABLE"]
    assert reports[2].alerts[0].key == f"catalog:157|{NOW.isoformat()}"


def test_a_429_storm_never_starves_exchange_info_nor_outlives_the_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Probe I3: CloudFront answers 429. exchangeInfo is read first, every CMS wait is capped by
    the CMS phase's deadline, the cycle writes before any alarm, and the failures streak into an
    alert."""

    clock = {"t": 0.0}
    monkeypatch.setattr(notices, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    market = lm.Market(now=NOW)
    market.status["BBBUSDT"] = "SETTLING"
    market.cms_429 = 10**6
    log = tmp_path / "notices.jsonl"
    reports = []
    for k in range(3):
        clock["t"] = 0.0
        deadline = delist_watch.WATCH_DEADLINE.total_seconds()
        reports.append(
            cycle(
                market,
                log,
                now=NOW + pd.Timedelta(minutes=5 * k),
                deadline_monotonic=deadline,
                monotonic=lambda: clock["t"],
            )
        )
        assert clock["t"] <= deadline - delist_watch.CMS_RESERVE.total_seconds()
    assert [s.symbol for s in reports[0].signals] == ["BBBUSDT"]
    hosts = [request.url.host for request in market.requests]
    assert hosts.index("127.0.0.1") < hosts.index("www.binance.com")  # exchangeInfo first
    assert all("CycleDeadlineError" in r.failures[0][1] for r in reports)
    assert [a.alert for a in reports[2].alerts] == ["CMS-UNAVAILABLE"] * 4  # every catalog
    assert len(delist_watch.cycles(delist_watch.read_notices_log(log))) == 3


def test_the_cms_phase_ends_its_reserve_before_the_cycle_deadline(
    tmp_path: Path, market: lm.Market
) -> None:
    """I3: inside the last ``CMS_RESERVE`` of the cycle no CMS request starts (the reserve is the
    cycle's time to log); exchangeInfo, read first, still is."""

    market.status["BBBUSDT"] = "SETTLING"
    reserve = delist_watch.CMS_RESERVE.total_seconds()
    report = cycle(
        market,
        tmp_path / "notices.jsonl",
        deadline_monotonic=1000.0,
        monotonic=lambda: 1000.0 - reserve / 2,
    )
    assert [s.symbol for s in report.signals] == ["BBBUSDT"]
    assert cms_requests(market) == []
    assert sorted(key for key, _ in report.failures) == sorted(
        f"catalog:{catalog}" for catalog in notices.CATALOGS
    )
    assert all(text.startswith("CycleDeadlineError") for _, text in report.failures)
    assert report.complete and not report.cms_complete and report.exit_code == 2


# --------------------------------------------------------------------------------------------------
# bans, the pacer and the deadline


def test_a_cms_403_is_a_ban_that_backs_the_cms_off(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    market.cms_forbidden = True
    market.status["BBBUSDT"] = "SETTLING"
    report = cycle(market, log)
    assert [i["source"] for i in report.incidents] == ["cms"]
    assert report.exit_code == 2 and report.complete and not report.cms_complete
    assert [s.symbol for s in report.signals] == ["BBBUSDT"]  # exchangeInfo still read
    asked = len(cms_requests(market))
    assert asked == 1  # refused at once: no retry against a 403

    market.cms_forbidden = False
    backing = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert backing.backing_off["cms"] == NOW + delist_watch.BAN_BACKOFF
    assert len(cms_requests(market)) == asked  # not asked while backing off
    assert backing.exit_code == 2
    after = cycle(market, log, now=NOW + delist_watch.BAN_BACKOFF + pd.Timedelta(minutes=1))
    assert after.backing_off == {} and after.exit_code == 0
    assert len(cms_requests(market)) > asked


def test_a_proxy_403_is_a_ban(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    market.forbidden = {"/fapi/v1/exchangeInfo"}
    report = cycle(market, log)
    assert [i["source"] for i in report.incidents] == ["exchange_info"]
    assert report.exit_code == 2
    state = delist_watch.log_state(delist_watch.read_notices_log(log))
    assert state.backoff["exchange_info"] == NOW + delist_watch.BAN_BACKOFF


def test_the_cms_pacer_is_made_per_cycle(tmp_path: Path, market: lm.Market) -> None:
    market.cms_429 = 1
    report = cycle(market, tmp_path / "notices.jsonl")
    assert report.failures == ()
    assert notices.DEFAULT_PACER.interval == notices.PACING_SECONDS  # never slowed for good


def test_the_deadline_stops_requests_but_the_cycle_reports(
    tmp_path: Path, market: lm.Market
) -> None:
    report = cycle(market, tmp_path / "notices.jsonl", deadline_monotonic=time.monotonic() - 1)
    assert {source.split(":")[0] for source, _ in report.failures} == {"exchange_info", "catalog"}
    assert report.exit_code == 2 and not report.complete
    assert market.requests == []


def test_the_detector_deadline_is_shorter_than_the_delisting_latency() -> None:
    latency = pd.Timedelta(minutes=POLICY.lifecycle.delisting_latency_minutes)
    assert delist_watch.WATCH_DEADLINE < latency
    assert delist_watch.CMS_RESERVE < delist_watch.WATCH_DEADLINE


# --------------------------------------------------------------------------------------------------
# the hash chain


@pytest.mark.parametrize("tamper", ["edit", "drop", "swap", "torn", "rehash"])
def test_the_notices_log_chain_verifies(tmp_path: Path, market: lm.Market, tamper: str) -> None:
    log = tmp_path / "notices.jsonl"
    publish_delisting(market, CODE_A, "AAAUSDT")
    market.status["BBBUSDT"] = "SETTLING"
    market.delivery["CCCUSDT"] = lm.ms(NOW + pd.Timedelta(days=2))
    cycle(market, log)
    chain = delist_watch.read_notices_log(log)
    assert len(chain) >= 4
    assert [entry["seq"] for entry in chain] == list(range(len(chain)))
    lines = log.read_bytes().splitlines(keepends=True)
    if tamper == "edit":
        lines[0] = lines[0].replace(b"AAAUSDT", b"AAXUSDT")
    elif tamper == "drop":
        del lines[1]
    elif tamper == "swap":
        lines[1], lines[2] = lines[2], lines[1]
    elif tamper == "torn":
        lines[-1] = lines[-1][:-10]
    else:  # a consistent re-hash of an edited entry still breaks the next entry's prev
        entry = json.loads(lines[0])
        entry["symbol"] = "AAXUSDT"
        entry["hash"] = hashchain.entry_hash(entry)
        lines[0] = hashchain.canonical(entry) + b"\n"
    log.write_bytes(b"".join(lines))
    with pytest.raises(NoticesLogError):
        delist_watch.read_notices_log(log)
    if tamper == "torn":  # without the checkpoint, a torn last line is simply not an entry
        assert len(delist_watch.read_notices_log(log, full=True)) == len(chain) - 1
    else:  # every line, without the checkpoint
        with pytest.raises(NoticesLogError, match="does not verify"):
            delist_watch.read_notices_log(log, full=True)
    before = log.read_bytes()
    with pytest.raises(NoticesLogError):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert log.read_bytes() == before  # nothing written over a broken chain


def test_one_cycle_at_a_time(tmp_path: Path) -> None:
    log = tmp_path / "notices.jsonl"
    with delist_watch.locked(log):
        with pytest.raises(delist_watch.DetectorBusyError):
            with delist_watch.locked(log):
                pass
    with delist_watch.locked(log):
        pass


def test_the_hash_chain_refuses_a_second_writer_and_non_json(tmp_path: Path) -> None:
    path = tmp_path / "chain.jsonl"
    chain = hashchain.append(path, [{"kind": "x", "n": 1}], chain=[])
    stale = list(chain)
    hashchain.append(path, [{"kind": "x", "n": 2}], chain=chain)
    with pytest.raises(hashchain.ChainError, match="another writer"):
        hashchain.append(path, [{"kind": "x", "n": 3}], chain=stale)
    with pytest.raises(ValueError):
        hashchain.seal({"kind": "x", "value": float("nan")}, chain)
    with pytest.raises(ValueError):
        hashchain.seal({"seq": 9}, chain)
    assert [entry["n"] for entry in hashchain.read_chain(path)] == [1, 2]
    assert len(hashchain.read_chain(path, limit=1)) == 1
    with pytest.raises(hashchain.ChainError):
        hashchain.read_chain(path, limit=3)


# --------------------------------------------------------------------------------------------------
# fix round 2: the log on disk (N1, N6), the detector's health (R-DETECTOR-HEALTH), the content
# check's scope (N5), a first cycle without exchangeInfo (N8)


def test_the_log_is_appended_to_never_rewritten(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    cycle(market, log)
    first, inode = log.read_bytes(), log.stat().st_ino
    market.status["BBBUSDT"] = "SETTLING"
    cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert log.stat().st_ino == inode and log.read_bytes().startswith(first)
    chain = delist_watch.read_notices_log(log, full=True)
    mark = json.loads(notices_log.checkpoint_path(log).read_bytes())
    assert (mark["offset"], mark["entries"], mark["head"]) == (
        log.stat().st_size,
        len(chain),
        chain[-1]["hash"],
    )
    assert mark["sha256"] == hashlib.sha256(log.read_bytes()).hexdigest()


def test_a_read_verifies_every_line_even_under_a_checkpoint(
    tmp_path: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "notices.jsonl"
    for k in range(3):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k))
    saved = notices_log.checkpoint_path(log).read_bytes()
    cycle(market, log, now=NOW + pd.Timedelta(minutes=15))
    notices_log.checkpoint_path(log).write_bytes(saved)  # as if killed before its checkpoint
    seen: list[int] = []
    real = hashchain.verify_line

    def counting(line: bytes, **kwargs):
        seen.append(kwargs["seq"])
        return real(line, **kwargs)

    monkeypatch.setattr(hashchain, "verify_line", counting)
    read = notices_log.read_log(log)
    assert seen == list(range(len(read.entries))) and read.verified == len(seen) > 0
    seen.clear()
    assert len(notices_log.read_log(log, full=True).entries) == len(seen) == len(read.entries)


def test_a_prefix_changed_under_its_checkpoint_is_refused(
    tmp_path: Path, market: lm.Market
) -> None:
    """A rewrite that re-seals every entry still verifies as a chain; the checkpoint's digest of
    the verified bytes does not."""

    log = tmp_path / "notices.jsonl"
    market.status["BBBUSDT"] = "SETTLING"
    cycle(market, log)
    resealed: list[dict] = []
    for entry in delist_watch.read_notices_log(log):
        payload = {k: v for k, v in entry.items() if k not in ("seq", "prev", "hash")}
        if payload.get("symbol") == "BBBUSDT" and payload["kind"] == "signal":
            payload["observed_at"] = (NOW - pd.Timedelta(hours=1)).isoformat()  # backdated
        resealed.append(hashchain.seal(payload, resealed))
    hashchain.write_chain(log, resealed)
    assert len(delist_watch.read_notices_log(log, full=True)) == len(resealed)
    with pytest.raises(NoticesLogError, match="changed below its verified offset"):
        delist_watch.read_notices_log(log)
    before = log.read_bytes()
    with pytest.raises(NoticesLogError):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert log.read_bytes() == before


def test_a_second_writer_a_cut_log_and_another_schema_version(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    cycle(market, log)
    read = notices_log.read_log(log)
    notices_log.append_entries(read, [lm.heartbeat(NOW + pd.Timedelta(minutes=1))])
    with pytest.raises(NoticesLogError, match="another writer"):
        notices_log.append_entries(read, [lm.heartbeat(NOW + pd.Timedelta(minutes=2))])
    entries = len(delist_watch.read_notices_log(log))
    path = notices_log.checkpoint_path(log)
    mark = json.loads(path.read_bytes())
    path.write_bytes(hashchain.canonical({**mark, "schema": "an older one"}))
    assert notices_log.read_log(log).verified == entries  # every line, under today's schemas
    path.write_bytes(hashchain.canonical(mark))
    data = log.read_bytes()
    log.write_bytes(data[: data.rstrip(b"\n").rfind(b"\n") + 1])  # the last entry removed
    with pytest.raises(NoticesLogError, match="it was cut"):
        delist_watch.read_notices_log(log)


def _edit_signal(log: Path, **change) -> None:
    """Edit the logged BBBUSDT signal in place, its ``hash`` left as it was."""

    lines = log.read_bytes().splitlines(keepends=True)
    target = next(i for i, line in enumerate(lines) if b'"signal"' in line and b"BBBUSDT" in line)
    entry = json.loads(lines[target])
    for key, value in change.items():
        if value is None:
            del entry[key]
        else:
            entry[key] = value
    lines[target] = hashchain.canonical(entry) + b"\n"
    log.write_bytes(b"".join(lines))


def test_a_forged_checkpoint_hides_no_malformed_or_unreadable_entry(
    tmp_path: Path, market: lm.Market
) -> None:
    """R2-3, the incremental read: under a checkpoint forged to match, the prefix is still
    schema-checked and parsed into typed errors, and an offset that splits a line is refused."""

    log = tmp_path / "notices.jsonl"
    market.status["BBBUSDT"] = "SETTLING"
    cycle(market, log)
    good = log.read_bytes()
    _edit_signal(log, written_at=None)  # an older detector's entry, below the checkpoint
    lm.forge_checkpoint(log)
    with pytest.raises(NoticesLogError, match="malformed"):
        delist_watch.read_notices_log(log)
    before = log.read_bytes()
    with pytest.raises(NoticesLogError, match="malformed"):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert log.read_bytes() == before

    log.write_bytes(good.replace(b'{"', b'{"\x00', 1))  # the first line is no longer JSON
    lm.forge_checkpoint(log)
    with pytest.raises(NoticesLogError, match="is not JSON"):
        delist_watch.read_notices_log(log)

    log.write_bytes(good)
    lm.forge_checkpoint(log)
    path = notices_log.checkpoint_path(log)
    mark = json.loads(path.read_bytes())
    mark.update(offset=mark["offset"] - 5, sha256=hashlib.sha256(good[:-5]).hexdigest())
    path.write_bytes(hashchain.canonical(mark))
    with pytest.raises(NoticesLogError, match="splits a line"):
        delist_watch.read_notices_log(log)


def test_a_forged_checkpoint_cannot_hide_an_edit_until_the_next_day(
    tmp_path: Path, market: lm.Market
) -> None:
    """A matching prefix digest never waives verification of the chain beneath it."""

    log = tmp_path / "notices.jsonl"
    market.status["BBBUSDT"] = "SETTLING"
    assert cycle(market, log).reverified  # a first cycle
    assert not cycle(market, log, now=NOW + pd.Timedelta(minutes=5)).reverified
    _edit_signal(log, observed_at=(NOW - pd.Timedelta(hours=1)).isoformat())  # backdated
    lm.forge_checkpoint(log)
    before = log.read_bytes()
    with pytest.raises(NoticesLogError, match="hash mismatch"):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=10))
    assert log.read_bytes() == before
    status = json.loads(notices_log.status_path(log).read_bytes())
    assert status["state"] == "REFUSED"


def test_a_torn_last_line_is_never_an_entry_and_the_next_cycle_cuts_it(
    tmp_path: Path, market: lm.Market
) -> None:
    log = tmp_path / "notices.jsonl"
    cycle(market, log)
    good = log.read_bytes()
    entries = len(delist_watch.read_notices_log(log))
    with log.open("ab") as stream:
        stream.write(b'{"kind":"cycle","complete":tr')  # a writer killed in the middle of a line
    assert len(delist_watch.read_notices_log(log)) == entries
    cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    data = log.read_bytes()
    assert data.startswith(good) and b'"complete":tr{' not in data and data.endswith(b"\n")
    assert len(delist_watch.read_notices_log(log, full=True)) > entries


MALFORMED = {
    "a heartbeat without started_at": {
        k: v for k, v in lm.heartbeat(NOW).items() if k != "started_at"
    },
    "a signal without written_at (an older detector's)": {
        "kind": "signal",
        "notice_id": CODE_D,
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
    "a time without its offset": lm.heartbeat(NOW, started_at="2026-06-15T01:05:00"),
    "an unknown kind": {"kind": "note", "text": "hello"},
    "a streak that is not one": lm.heartbeat(NOW, failing={"catalog:161": 3}),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_the_detector_refuses_a_malformed_log_and_writes_nothing_after_it(
    tmp_path: Path, market: lm.Market, name: str
) -> None:
    """N1: a chain that verifies but holds a malformed entry is refused before any request; the
    status file says REFUSED with its alert."""

    log = tmp_path / "notices.jsonl"
    cycle(market, log)
    hashchain.append(log, [MALFORMED[name]], chain=hashchain.read_chain(log))
    before, asked = log.read_bytes(), len(market.requests)
    with pytest.raises(NoticesLogError, match="malformed"):
        cycle(market, log, now=NOW + pd.Timedelta(minutes=5))
    assert log.read_bytes() == before and len(market.requests) == asked
    status = json.loads(notices_log.status_path(log).read_bytes())
    assert status["state"] == "REFUSED" and "malformed" in status["reasons"][0]
    assert [alert["alert"] for alert in status["alerts"]] == ["NOTICES-LOG-MALFORMED"]


def test_a_malformed_payload_is_never_written(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    cycle(market, log)
    before = log.read_bytes()
    read = notices_log.read_log(log)
    with pytest.raises(NoticesLogError, match="a new entry"):
        notices_log.append_entries(read, [lm.heartbeat(NOW), {"kind": "cycle", "complete": True}])
    assert log.read_bytes() == before


def test_a_cms_outage_alone_never_stops_complete_cycles(tmp_path: Path, market: lm.Market) -> None:
    """R-DETECTOR-HEALTH: exchangeInfo read fresh completes a cycle whatever the CMS did."""

    log = tmp_path / "notices.jsonl"
    market.cms_forbidden = True
    report = cycle(market, log)
    assert report.complete and not report.cms_complete and report.health.state == "OK"
    [beat] = entries(log, "cycle")
    assert (beat["complete"], beat["cms_complete"], beat["cms_outage_since"]) == (
        True,
        False,
        NOW.isoformat(),
    )
    status = json.loads(notices_log.status_path(log).read_bytes())
    stale = pd.Timedelta(minutes=POLICY.live.detector_stale_minutes)
    assert status["state"] == "OK" and status["stale_after"] == (NOW + stale).isoformat()


def test_a_cms_outage_past_its_hours_is_detector_stale(tmp_path: Path, market: lm.Market) -> None:
    log = tmp_path / "notices.jsonl"
    since = NOW - pd.Timedelta(hours=POLICY.live.cms_outage_hours, minutes=1)
    beat = lm.heartbeat(
        NOW - pd.Timedelta(minutes=5), cms_complete=False, cms_outage_since=since.isoformat()
    )
    notices_log.append_entries(notices_log.read_log(log), [beat])
    market.cms_forbidden = True
    report = cycle(market, log)
    assert not report.complete and not report.cms_complete
    assert [(a.alert, a.key) for a in report.alerts] == [
        ("DETECTOR-STALE", f"cms|{since.isoformat()}")
    ]
    assert report.health.state == "STALE" and "CMS" in report.health.reasons[0]
    status = json.loads(notices_log.status_path(log).read_bytes())
    assert (status["state"], status["cms_outage_since"]) == ("STALE", since.isoformat())
    again = cycle(market, log, now=NOW + pd.Timedelta(minutes=5))  # backing off the CMS
    assert again.alerts == () and not again.complete  # one alert per outage
    market.cms_forbidden = False
    healed = cycle(market, log, now=NOW + delist_watch.BAN_BACKOFF + pd.Timedelta(minutes=1))
    assert healed.complete and healed.cms_complete and healed.health.state == "OK"


def test_the_health_of_a_log_at_a_time() -> None:
    stale = pd.Timedelta(minutes=POLICY.live.detector_stale_minutes)
    beat = lm.heartbeat(NOW)
    ok = delist_watch.detector_health(beat, beat, NOW + stale)
    assert (ok.state, ok.stale_after) == ("OK", NOW + stale)
    late = delist_watch.detector_health(beat, beat, NOW + stale + pd.Timedelta(seconds=1))
    assert late.state == "STALE" and "minutes" in late.reasons[0]
    assert delist_watch.detector_health(None, None, NOW).state == "STALE"
    hours = pd.Timedelta(hours=POLICY.live.cms_outage_hours)
    outage = lm.heartbeat(NOW, cms_complete=False, cms_outage_since=(NOW - hours).isoformat())
    assert delist_watch.detector_health(outage, outage, NOW).state == "OK"  # not longer yet
    later = delist_watch.detector_health(outage, outage, NOW + pd.Timedelta(seconds=1))
    assert later.state == "STALE" and "CMS" in later.reasons[0]


def test_the_content_check_compares_only_the_universe_products(
    tmp_path: Path, market: lm.Market
) -> None:
    """N5: a TRADING TradFi perpetual the ticker does not quote, a USDC perpetual and a quarterly
    are never a mismatch; an eligible USDT perpetual is, and so is a quoted name exchangeInfo
    does not describe."""

    def product(symbol: str, **change) -> dict:
        entry = {
            "symbol": symbol,
            "pair": symbol,
            "contractType": "PERPETUAL",
            "status": "TRADING",
            "baseAsset": symbol[:3],
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "underlyingType": "COIN",
            "underlyingSubType": [],
            "onboardDate": lm.ms(lm.START),
            "deliveryDate": lm.PLACEHOLDER_MS,
        }
        return {**entry, **change}

    market.products = {
        "XAUUSDT": product("XAUUSDT", contractType="TRADIFI_PERPETUAL", underlyingType="COMMODITY"),
        "BTCUSDC": product("BTCUSDC", quoteAsset="USDC", marginAsset="USDC"),
        "BTCUSDT_261225": product(
            "BTCUSDT_261225", contractType="CURRENT_QUARTER", deliveryDate=lm.ms(NOW)
        ),
    }
    market.ticker_extra = {"BTCUSDT_261225", "ETHUSDC"}
    log = tmp_path / "notices.jsonl"
    reports = [cycle(market, log, now=NOW + pd.Timedelta(minutes=5 * k)) for k in range(3)]
    assert [r.exchange_info_mismatch for r in reports] == [0, 0, 0]
    assert all(r.complete for r in reports) and all(r.alerts == () for r in reports)
    market.ticker_missing = {"CCCUSDT"}
    assert cycle(market, log, now=NOW + pd.Timedelta(minutes=15)).exchange_info_mismatch == 1
    market.ticker_missing = set()
    assert cycle(market, log, now=NOW + pd.Timedelta(minutes=20)).exchange_info_mismatch == 0
    market.ticker_extra = {"ZZZUSDT"}  # a contract that settled, still quoted
    assert cycle(market, log, now=NOW + pd.Timedelta(minutes=25)).exchange_info_mismatch == 1


def test_a_cycle_without_exchange_info_defers_an_unknown_lifes_notices(tmp_path: Path) -> None:
    """N8: a first cycle cannot read exchangeInfo, and an earlier life's notice is on page 1. Not
    a signal: deferred to the next cycle, which reads the onboard and logs it as history."""

    t0 = lm.BASE_END
    market = relisted_market(t0)
    publish_delisting(
        market,
        OLD,
        "EEEUSDT",
        published=t0 - pd.Timedelta(days=20),
        settles=(t0 - pd.Timedelta(days=17)).floor("h"),
    )
    log = tmp_path / "notices.jsonl"
    market.custom["/fapi/v1/exchangeInfo"] = (400, {"code": -1100, "msg": "unreadable"})
    first = cycle(market, log)
    assert first.signals == () and first.deferred == 1 and entries(log, "history") == []
    del market.custom["/fapi/v1/exchangeInfo"]
    publish_delisting(market, CODE_C, "QQQUSDT")  # a ticker exchangeInfo does not list at all
    second = cycle(market, log, now=t0 + pd.Timedelta(minutes=5))
    assert second.history == 1 and second.deferred == 0
    assert [s.symbol for s in second.signals] == ["QQQUSDT"]  # judged once exchangeInfo was read


# --------------------------------------------------------------------------------------------------
# the CLI, as a subprocess against the synthetic market


def run_cli(tmp_path: Path, *args: str, **config) -> subprocess.CompletedProcess:
    config.setdefault("now", NOW.isoformat())
    path = lm.write_config(tmp_path / "market.json", **config)
    return subprocess.run(
        [sys.executable, "-c", lm.BOOTSTRAP, str(SCRIPT), "--now", config["now"], *args],
        capture_output=True,
        text=True,
        env=lm.environment(REPO, path),
        cwd=REPO,
        timeout=180,
        check=False,
    )


def test_cli_exit_codes(tmp_path: Path) -> None:
    log = tmp_path / "live" / "notices.jsonl"
    clean = run_cli(tmp_path, "--log", str(log), "watch", status={"BBBUSDT": "SETTLING"})
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "SIGNAL BBBUSDT" in clean.stdout

    published = NOW - pd.Timedelta(hours=1)
    unparseable = lm.article(
        CODE_A,
        "Binance Futures Will Delist USDⓈ-M GGGUSDT Perpetual Contract",
        "<p>Binance Futures will close all positions and conduct an automatic settlement at "
        "2026-06-20 09:00 (UTC).</p>",
        published,
    )
    review = run_cli(
        tmp_path,
        "--log",
        str(log),
        "watch",
        articles=[{"catalog": 161, "envelope": unparseable, "release_ms": lm.ms(published)}],
    )
    assert review.returncode == 4, review.stdout + review.stderr
    assert "ALERT UNPARSEABLE-NOTICE" in review.stdout

    banned = run_cli(tmp_path, "--log", str(log), "watch", cms_forbidden=True)
    assert banned.returncode == 2, banned.stdout + banned.stderr

    assert run_cli(tmp_path, "--log", str(log), "verify").returncode == 0
    lines = log.read_bytes().splitlines(keepends=True)
    target = next(i for i, line in enumerate(lines) if b"BBBUSDT" in line)
    lines[target] = lines[target].replace(b"BBBUSDT", b"BBXUSDT")
    log.write_bytes(b"".join(lines))
    broken = run_cli(tmp_path, "--log", str(log), "watch")
    assert broken.returncode == 3, broken.stdout + broken.stderr
    assert run_cli(tmp_path, "--log", str(log), "verify").returncode == 3


def test_cli_an_unreadable_archive_is_a_refusal_never_an_exit_1(tmp_path: Path) -> None:
    log = tmp_path / "live" / "notices.jsonl"
    archive = tmp_path / "live" / "cms"
    archive.mkdir(parents=True)
    (archive / "index.jsonl").write_text("{not json\n")
    result = run_cli(tmp_path, "--log", str(log), "watch")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "REFUSED" in result.stdout


def test_cli_verify_and_reverify_check_every_line(tmp_path: Path) -> None:
    """Every CLI read refuses edits hidden beneath a matching checkpoint."""

    log = tmp_path / "live" / "notices.jsonl"
    first = run_cli(tmp_path, "--log", str(log), "watch", status={"BBBUSDT": "SETTLING"})
    assert first.returncode == 0, first.stdout + first.stderr
    data = log.read_bytes().replace(b"BBBUSDT", b"BBXUSDT", 1)
    log.write_bytes(data)
    path = notices_log.checkpoint_path(log)
    mark = json.loads(path.read_bytes())
    mark["sha256"] = hashlib.sha256(data[: mark["offset"]]).hexdigest()
    path.write_bytes(hashchain.canonical(mark))
    with pytest.raises(NoticesLogError, match="hash mismatch"):
        delist_watch.read_notices_log(log)
    assert run_cli(tmp_path, "--log", str(log), "watch").returncode == 3
    assert run_cli(tmp_path, "--log", str(log), "verify").returncode == 3
    reverify = run_cli(tmp_path, "--log", str(log), "watch", "--reverify")
    assert reverify.returncode == 3 and "REFUSED" in reverify.stdout


def test_cli_status_exits_4_when_the_detector_is_stale(tmp_path: Path) -> None:
    log = tmp_path / "live" / "notices.jsonl"
    assert run_cli(tmp_path, "--log", str(log), "watch").returncode == 0
    wall = pd.Timestamp.now(tz="UTC")  # the CLI stamps completed_at with the wall clock
    fresh = run_cli(tmp_path, "--log", str(log), "status", now=wall.isoformat())
    assert fresh.returncode == 0 and json.loads(fresh.stdout)["health"]["state"] == "OK"
    later = wall + pd.Timedelta(minutes=POLICY.live.detector_stale_minutes + 1)
    stale = run_cli(tmp_path, "--log", str(log), "status", now=later.isoformat())
    assert stale.returncode == 4 and json.loads(stale.stdout)["health"]["state"] == "STALE"


def test_cli_a_bad_now_is_a_refusal_never_an_exit_1(tmp_path: Path) -> None:
    log = tmp_path / "live" / "notices.jsonl"
    result = run_cli(tmp_path, "--now", "not-a-time", "--log", str(log), "watch")
    assert result.returncode == 3 and "REFUSED: " in result.stdout, result.stdout + result.stderr
