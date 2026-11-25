"""Binance CMS lifecycle notices: crawl, archive, filter and parse (spec §5 step 3, R8).

The notices drive the "close immediately after the announcement" rule and the exclusion of
pending delistings, and Task 7 reconciles every termination against them, so the tests pin
completeness (pagination reaches `until`, the title filter is recall-oriented, cached pages make a
crawl resumable) and exactness (real articles parse to hand-written expectations).
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import httpx
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import datasets
from crypto_trade.tournament.v8.acquire import notices

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "top40v8" / "notices"
UNTIL = pd.Timestamp("2024-01-01", tz="UTC")
MS = 1_000


def _ms(stamp: str) -> int:
    return int(pd.Timestamp(stamp, tz="UTC").value // 1_000_000)


def _code(n: int) -> str:
    return f"{n:032x}"


def _listing(catalog: int, articles: list[dict], *, total: int) -> dict:
    return {
        "code": "000000",
        "message": None,
        "messageDetail": None,
        "data": {
            "catalogs": [
                {
                    "catalogId": catalog,
                    "parentCatalogId": None,
                    "catalogName": "Delisting",
                    "catalogType": 1,
                    "total": total,
                    "articles": articles,
                    "catalogs": [],
                }
            ]
        },
        "success": True,
    }


def _article(n: int, released: str, title: str = "Binance Futures Will Delist XUSDT") -> dict:
    return {"id": n, "code": _code(n), "title": title, "type": 1, "releaseDate": _ms(released)}


def _detail(
    code: str,
    title: str = "t",
    body: str = "",
    published: str = "2024-05-01",
    updated: str | None = None,
) -> dict:
    root = {"node": "root", "child": [{"node": "text", "text": body}]}
    return {
        "code": "000000",
        "message": None,
        "messageDetail": None,
        "data": {
            "id": 1,
            "code": code,
            "title": title,
            "body": json.dumps(root),
            "publishDate": _ms(published),
            "lastUpdateTime": _ms(updated) if updated else 0,
        },
        "success": True,
    }


class _Server:
    """A MockTransport CMS: list pages keyed by (catalog, page), details keyed by code."""

    def __init__(self, pages: dict[tuple[int, int], dict], details: dict[str, dict] | None = None):
        self.pages = pages
        self.details = details or {}
        self.requests: list[httpx.Request] = []
        self.failures: dict[str, list[httpx.Response]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queued = self.failures.get(request.url.path)
        if queued:
            return queued.pop(0)
        if request.url.path.endswith("/list/query"):
            key = (int(request.url.params["catalogId"]), int(request.url.params["pageNo"]))
            page = self.pages.get(key) or _listing(key[0], [], total=0)
            return httpx.Response(200, json=page)
        code = request.url.params["articleCode"]
        if code not in self.details:
            return httpx.Response(200, json={"code": "000000", "data": None, "success": True})
        return httpx.Response(200, json=self.details[code])

    def client(self) -> httpx.Client:
        return notices.make_client(transport=httpx.MockTransport(self))

    def pages_requested(self) -> list[tuple[int, int]]:
        return [
            (int(r.url.params["catalogId"]), int(r.url.params["pageNo"]))
            for r in self.requests
            if r.url.path.endswith("/list/query")
        ]


@pytest.fixture(autouse=True)
def _fresh_default_pacer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module-wide pacer keeps state between calls by design; each test starts afresh."""

    monkeypatch.setattr(notices, "DEFAULT_PACER", notices.Pacer())


@pytest.fixture
def no_pacing(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the module's sleeps instead of sleeping."""

    slept: list[float] = []
    monkeypatch.setattr(notices, "_sleep", slept.append)
    return slept


# --- crawl_catalog -------------------------------------------------------------------------------


def _three_pages(catalog: int = 161) -> dict[tuple[int, int], dict]:
    return {
        (catalog, 1): _listing(
            catalog, [_article(1, "2024-06-03"), _article(2, "2024-05-01")], total=8
        ),
        (catalog, 2): _listing(
            catalog, [_article(3, "2024-02-01"), _article(4, "2023-12-31")], total=8
        ),
        (catalog, 3): _listing(
            catalog, [_article(5, "2023-11-01"), _article(6, "2023-10-01")], total=8
        ),
        (catalog, 4): _listing(
            catalog, [_article(7, "2023-09-01"), _article(8, "2023-08-01")], total=8
        ),
    }


def test_crawl_catalog_pages_until_a_whole_page_is_older_than_until(no_pacing: list[float]):
    server = _Server(_three_pages())
    with server.client() as client:
        refs = notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2)

    assert [r.code for r in refs] == [_code(1), _code(2), _code(3)]
    assert refs[0] == notices.ArticleRef(
        code=_code(1),
        title="Binance Futures Will Delist XUSDT",
        release_ms=_ms("2024-06-03"),
        catalog=161,
    )
    # Page 2 crosses `until`; page 3 is entirely older, which ends the crawl; page 4 is never read.
    assert server.pages_requested() == [(161, 1), (161, 2), (161, 3)]
    params = server.requests[0].url.params
    assert params["type"] == "1" and params["pageSize"] == "2" and params["catalogId"] == "161"


def test_crawl_catalog_is_not_stopped_by_an_out_of_order_old_article(no_pacing: list[float]):
    pages = _three_pages()
    # A pinned/out-of-order old article on page 1 must not end the crawl early.
    pages[(161, 1)]["data"]["catalogs"][0]["articles"].append(_article(9, "2019-01-01"))
    server = _Server(pages)
    with server.client() as client:
        refs = notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2)
    assert _code(3) in {r.code for r in refs}
    assert _code(9) not in {r.code for r in refs}


def test_crawl_catalog_stops_at_the_catalog_total_and_on_an_empty_page(no_pacing: list[float]):
    pages = {(48, 1): _listing(48, [_article(1, "2024-06-03"), _article(2, "2024-05-01")], total=2)}
    server = _Server(pages)
    with server.client() as client:
        refs = notices.crawl_catalog(48, until=UNTIL, client=client, page_size=2)
    assert len(refs) == 2 and server.pages_requested() == [(48, 1)]

    pages = {(48, 1): _listing(48, [_article(1, "2024-06-03")], total=99)}
    server = _Server(pages)
    with server.client() as client:
        refs = notices.crawl_catalog(48, until=UNTIL, client=client, page_size=1)
    assert len(refs) == 1 and server.pages_requested() == [(48, 1), (48, 2)]


def test_crawl_catalog_refuses_a_listing_for_another_catalog(no_pacing: list[float]):
    server = _Server({(161, 1): _listing(49, [_article(1, "2024-06-03")], total=1)})
    with server.client() as client, pytest.raises(notices.CrawlError, match="catalog"):
        notices.crawl_catalog(161, until=UNTIL, client=client)


def test_crawl_catalog_caches_every_page_and_resumes_without_requests(
    tmp_path: Path, no_pacing: list[float]
):
    server = _Server(_three_pages())
    with server.client() as client:
        first = notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2, cache=tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "catalog-161-size2-p0001.json",
        "catalog-161-size2-p0002.json",
        "catalog-161-size2-p0003.json",
    ]
    offline = _Server({})
    with offline.client() as client:
        again = notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2, cache=tmp_path)
    assert again == first and offline.requests == []


def test_requests_send_polite_headers_and_are_paced(monkeypatch: pytest.MonkeyPatch):
    now = [0.0]
    starts: list[float] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds

    def clock() -> float:
        now[0] += 0.1  # each request takes 0.1 s
        return now[0]

    monkeypatch.setattr(notices, "_sleep", sleep)
    server = _Server(_three_pages())

    def handler(request: httpx.Request) -> httpx.Response:
        starts.append(now[0])
        return server(request)

    pacer = notices.Pacer(0.5, clock=clock)
    with notices.make_client(transport=httpx.MockTransport(handler)) as client:
        notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2, pacer=pacer)
    headers = server.requests[0].headers
    assert "crypto-trade-top40v8" in headers["user-agent"]
    assert headers["clienttype"] == "web" and headers["lang"] == "en"
    assert len(starts) == 3
    assert all(b - a >= 0.5 - 1e-9 for a, b in zip(starts, starts[1:], strict=False))
    assert notices.MAX_CONCURRENCY <= 2 and notices.PACING_SECONDS >= 0.5


def test_429_backs_off_long_and_slows_the_pacer_then_succeeds(no_pacing: list[float]):
    server = _Server(_three_pages())
    server.failures["/bapi/composite/v1/public/cms/article/list/query"] = [
        httpx.Response(429, headers={"Retry-After": "700"}),
        httpx.Response(429),
        httpx.Response(503),
    ]
    pacer = notices.Pacer(0.5)
    with server.client() as client:
        refs = notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2, pacer=pacer)
    assert len(refs) == 3
    # CloudFront's 429 carries no Retry-After and lifts ~5 min after a burst: waits are long.
    assert 700.0 in no_pacing  # Retry-After honoured when present (first attempt)
    assert 2 * notices.RATE_LIMIT_BACKOFF_SECONDS in no_pacing  # second 429: doubled long wait
    assert 8.0 in no_pacing  # the 503 (third attempt) only gets the ordinary backoff
    assert pacer.interval == 2.0  # each 429 doubles the spacing for the rest of the crawl


def test_pacer_refuses_an_interval_below_the_polite_floor():
    with pytest.raises(ValueError, match="0.5"):
        notices.Pacer(0.1)
    pacer = notices.Pacer(4.0)
    for _ in range(10):
        pacer.slow_down()
    assert pacer.interval == notices.MAX_PACING_SECONDS


def test_a_ban_status_is_fatal_and_not_retried(no_pacing: list[float]):
    server = _Server(_three_pages())
    server.failures["/bapi/composite/v1/public/cms/article/list/query"] = [httpx.Response(418)]
    with server.client() as client, pytest.raises(notices.CrawlError, match="418"):
        notices.crawl_catalog(161, until=UNTIL, client=client, page_size=2)
    assert len(server.requests) == 1


# --- is_futures_lifecycle ------------------------------------------------------------------------

LIFECYCLE_TITLES = (
    # Real titles (CMS catalogs 161/48/157/49).
    "Binance Futures Will Delist USDⓈ-M AERGOUSDT Perpetual Contract (2026-07-24)",
    "Binance Futures Will Delist Multiple Perpetual Contracts (2026-04-08 & 2026-04-09)",
    "Binance Futures Will Delist 1000BTTC and YFII USDT-Margined Contracts",
    "Delisting of USDⓈ-M OMGUSDT Perpetual Contract Postponed",
    "Delisting of AKRO USDT-Margined Contract Postponed",
    "Binance Will Delist ALPACA, PDA, VIB, WING on 2025-05-02",  # spot title, Futures section
    "Binance Margin & Binance Futures Will Delist BUSD",
    "Binance Will Support the Polygon (MATIC) Token Swap to Polygon (POL)",
    "Binance Will Support the TomoChain (TOMO) Rebranding to Viction (VIC)",
    "Binance Will Support the Fetch.ai (FET), Ocean Protocol (OCEAN) and SingularityNET (AGIX) "
    "Token Merge",
    "Binance Will Support the Stargate Finance (STG) Token Merge to LayerZero (ZRO)",
    "Binance Will Support the Sei (SEI) Network Migration",
    "Binance Will Support the SUN (SUN) Token Migration & Redenomination Plan",
    "USDⓈ-Margined PUMPUSDT Perpetual Contract Will Be Renamed to USDⓈ-Margined PUMPBTCUSDT "
    "Perpetual Contract (2025-06-13)",
    "Binance Futures Will Cancel USDⓈ-M FTTBUSD Delisting and Launch Multiple USDⓈ-M  Perpetual "
    "Contracts",
    "Binance Futures Will Convert USDⓈ-Margined PUMPUSDT Perpetual Contract Pre-Market Trading to "
    "Standard Perpetual Futures Contract (2025-07-14)",
    "Binance Futures Will Relaunch BCHUSD Coin-Margined Perpetual Contracts, and Will Adjust the "
    "Maximum Leverage for the BCHUSDT Perpetual Contract",
    "Binance Will Update the Ticker of XZC to FIRO",
    "Eidoo (EDO) Token Upgrade to pNetwork Token (PNT) Supported on Binance",
    "Binance Futures to Suspend Trading on USDT-Margined MINA Perpetual Contract",
    # Plausible wordings the filter must not miss (review probes of fix round 1).
    "Binance Futures Will Close All Positions on XYZUSDT Perpetual Contract",
    "Binance Futures Will Conduct an Automatic Settlement of ABCUSDT",
    "Binance Futures Will Remove USDⓢ-M ABCUSDT Perpetual Contract",
    "Binance Futures Will Terminate the Coin-M ABCUSD Perpetual Contract",
    "Binance Futures Will Halt Trading on LUNA Futures",
    "Binance Futures Will Suspend Trading of XYZ",
    "Binance Futures Will Stop Trading on USDⓈ-M XYZUSDT Perpetual Contract",
    "Binance Futures Will Discontinue XYZ Trading",
    "Binance Will Cease Support for XYZ (XYZ) on Futures",
    "Binance Futures Will Update the Ticker of XYZUSDT Perpetual Contract to ABCUSDT",
    "Binance Will Support the XYZ (XYZ) Token Conversion to ABC (ABC)",
    "Binance Will Support the XYZ (XYZ) Token Upgrade and Ticker Change to ABC (ABC)",
    "Binance Will Support the XYZ (XYZ) 1:10 Token Split",
    "Binance Futures Will Offboard USDⓈ-M XYZUSDT Perpetual Contract",
    "Binance Futures Will Retire the XYZUSDT Perpetual Contract",
    "Binance Futures Will Expire the USDⓈ-M XYZUSDT Perpetual Contract",
    "Binance Futures Will Close XYZ Positions",
    "Binance Futures Will De-list XYZUSDT Perpetual Contract",
    "Binance Futures Will Wind Down USDⓈ-M XYZUSDT Perpetual Contract",
    "Binance Will Halt Trading for TerraUSD (UST) and Terra (LUNA)",
)

# "Futures" counts as a contract word (review ruling), so listings such as "Binance Will Add X on
# Earn, Buy Crypto, Convert, Margin & Futures" are now fetched too: an accepted false positive.
UNRELATED_TITLES = (
    "Binance Futures Will Launch USDⓈ-Margined CTUSDT Perpetual Contract (2026-10-01)",
    "Updates on Funding Rate Settlement Frequency of USDⓈ-M ORCAUSDT Perpetual Contract "
    "(2025-03-21)",
    "Binance Liquid Swap Adds CTSI/BNB Liquidity Pool",
    "Binance Will List Polygon (POL) in the Innovation Zone",
    "Updates on Tick Size for Multiple USDⓈ-M Perpetual Futures Contracts (2026-09-01)",
    "Network Upgrade for Ethereum Network (ETH) - 2026-03-10",
    "Emerging Builders: Binance Labs Report",
    "Notice of Removal of Spot Trading Pairs - 2026-10-02",  # no contract context in the title
)


@pytest.mark.parametrize("title", LIFECYCLE_TITLES)
def test_is_futures_lifecycle_keeps_every_lifecycle_title(title: str):
    assert notices.is_futures_lifecycle(title)


@pytest.mark.parametrize("title", UNRELATED_TITLES)
def test_is_futures_lifecycle_drops_unrelated_titles(title: str):
    assert not notices.is_futures_lifecycle(title)


def test_the_delisting_catalog_is_fetched_in_full():
    removal = "Notice of Removal of Spot Trading Pairs - 2026-10-02"
    assert notices.wants_detail(notices.ArticleRef(_code(1), removal, 0, 161))
    assert not notices.wants_detail(notices.ArticleRef(_code(1), removal, 0, 49))


# --- crawl (orchestration) -----------------------------------------------------------------------


def _crawl_server() -> _Server:
    delist = "Binance Futures Will Delist USDⓈ-M ABCUSDT Perpetual Contract (2024-05-10)"
    pages = {
        (161, 1): _listing(
            161,
            [
                _article(1, "2024-05-06", delist),
                _article(2, "2024-05-02", "Notice of Removal of Spot Trading Pairs - 2024-05-09"),
            ],
            total=2,
        ),
        (49, 1): _listing(
            49,
            [
                _article(3, "2024-04-01", "Binance Will Support the Foo (FOO) Token Swap to BAR"),
                _article(4, "2024-03-01", "Binance Futures Will Launch USDⓈ-M XYZUSDT Perpetual"),
                _article(5, "2024-02-01", "Binance Earn Launches a Promotion"),
                _article(6, "2024-01-15", "Binance Will Delist GONE on 2024-01-20"),
            ],
            total=4,
        ),
    }
    details = {_code(n): _detail(_code(n), published="2024-05-01") for n in (1, 2, 3)}
    return _Server(pages, details)  # article 6 is selected but has vanished (no detail)


def test_crawl_fetches_selected_articles_audits_rejections_and_resumes(
    tmp_path: Path, no_pacing: list[float]
):
    archive = notices.NoticeArchive(tmp_path / "notices")
    lists = tmp_path / "notices" / "lists" / "20240601"
    server = _crawl_server()
    with server.client() as client:
        report = notices.crawl(
            archive, until=UNTIL, client=client, catalogs=(161, 49), lists_dir=lists
        )

    assert archive.codes() == [_code(1), _code(2), _code(3)]
    assert report.listed == {161: 2, 49: 4}
    assert report.selected == 4 and report.fetched == 3 and report.already == 0
    assert [code for code, _ in report.failed] == [_code(6)]
    refs = [json.loads(line) for line in (tmp_path / "notices" / "refs.jsonl").open()]
    assert [(r["code"], r["catalog"]) for r in refs] == [
        (_code(1), 161),
        (_code(2), 161),
        (_code(3), 49),
        (_code(4), 49),
        (_code(5), 49),
        (_code(6), 49),
    ]
    assert archive.listing(_code(3))["release_ms"] == _ms("2024-04-01")
    review = [json.loads(line) for line in (tmp_path / "notices" / "filter_review.jsonl").open()]
    assert [r["code"] for r in review] == [_code(4)]  # a rejected "Futures" title, kept for audit

    again = _Server(_crawl_server().pages, {})  # nothing new may be requested on a re-run
    with again.client() as client:
        rerun = notices.crawl(
            archive, until=UNTIL, client=client, catalogs=(161, 49), lists_dir=lists
        )
    assert rerun.fetched == 0 and rerun.already == 3
    assert again.pages_requested() == []
    assert [r.url.params["articleCode"] for r in again.requests] == [_code(6)]
    assert len((tmp_path / "notices" / "refs.jsonl").read_text().splitlines()) == 6  # no repeats


def test_crawl_merges_the_registry_and_never_loses_an_earlier_record(
    tmp_path: Path, no_pacing: list[float]
):
    archive = notices.NoticeArchive(tmp_path)
    with _crawl_server().client() as client:
        notices.crawl(archive, until=UNTIL, client=client, catalogs=(161, 49))

    # A later, narrower crawl: only catalog 49 page 1, re-dated and retitled for article 4.
    later = {
        (49, 1): _listing(
            49,
            [_article(4, "2024-03-02", "Binance Futures Will Launch USDⓈ-M XYZUSDT (Updated)")],
            total=1,
        )
    }
    with _Server(later, {}).client() as client:
        report = notices.crawl(archive, until=UNTIL, client=client, catalogs=(49,))

    assert report.listed == {49: 1} and report.selected == 4
    reopened = notices.NoticeArchive(tmp_path)
    assert sorted(reopened.listings()) == [_code(n) for n in range(1, 7)]  # nothing lost
    four = reopened.listing(_code(4))
    assert four["release_ms"] == _ms("2024-03-01")  # the first-seen releaseDate is kept
    assert four["titles"] == [
        "Binance Futures Will Launch USDⓈ-M XYZUSDT Perpetual",
        "Binance Futures Will Launch USDⓈ-M XYZUSDT (Updated)",
    ]
    review = [json.loads(line) for line in (tmp_path / "filter_review.jsonl").open()]
    assert [r["code"] for r in review] == [_code(4)]  # still audited after the narrow crawl


def test_crawl_cancels_queued_fetches_after_an_unexpected_error(
    tmp_path: Path, no_pacing: list[float], monkeypatch: pytest.MonkeyPatch
):
    pages = {
        (161, 1): _listing(161, [_article(n, "2024-05-06") for n in range(1, 13)], total=12),
    }
    server = _Server(pages, {_code(n): _detail(_code(n)) for n in range(1, 13)})
    archive = notices.NoticeArchive(tmp_path)

    def broken_put(*args: object, **kwargs: object) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(archive, "put", broken_put)
    with server.client() as client, pytest.raises(OSError, match="disk full"):
        notices.crawl(archive, until=UNTIL, client=client, catalogs=(161,))
    detail_requests = [r for r in server.requests if r.url.path.endswith("/detail/query")]
    assert len(detail_requests) <= 2 * notices.MAX_CONCURRENCY  # not the 12 queued


def test_crawl_stops_at_once_when_the_cms_refuses(tmp_path: Path, no_pacing: list[float]):
    server = _crawl_server()
    server.failures["/bapi/composite/v1/public/cms/article/detail/query"] = [
        httpx.Response(403) for _ in range(10)
    ]
    archive = notices.NoticeArchive(tmp_path)
    with server.client() as client, pytest.raises(notices.CrawlError, match="403"):
        notices.crawl(archive, until=UNTIL, client=client, catalogs=(161, 49))
    detail_requests = [r for r in server.requests if r.url.path.endswith("/detail/query")]
    assert len(detail_requests) <= notices.MAX_CONCURRENCY


# --- fetch_detail --------------------------------------------------------------------------------


def test_fetch_detail_returns_the_envelope_and_checks_the_code(no_pacing: list[float]):
    code = _code(42)
    server = _Server({}, {code: _detail(code)})
    with server.client() as client:
        payload = notices.fetch_detail(code, client=client)
        assert payload["data"]["code"] == code and payload["success"] is True
        assert server.requests[-1].url.params["articleCode"] == code
        with pytest.raises(notices.CrawlError, match="no article"):
            notices.fetch_detail(_code(43), client=client)
        with pytest.raises(ValueError, match="code"):
            notices.fetch_detail("../../etc/passwd", client=client)

    wrong = _Server({}, {code: _detail(_code(7))})
    with wrong.client() as client, pytest.raises(notices.CrawlError, match="code"):
        notices.fetch_detail(code, client=client)


def test_fetch_detail_is_paced_by_the_shared_default_pacer(no_pacing: list[float]):
    code = _code(42)
    server = _Server({}, {code: _detail(code)})
    with server.client() as client:
        notices.fetch_detail(code, client=client)
        notices.fetch_detail(code, client=client)  # no pacer passed: still 0.5 s after the first
    assert no_pacing and no_pacing[-1] > 0.4


def test_request_errors_beyond_transport_errors_are_retried(no_pacing: list[float]):
    code = _code(42)
    server = _Server({}, {code: _detail(code)})
    calls = [0]

    def flaky(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            raise httpx.TooManyRedirects("redirect loop", request=request)
        return server(request)

    with notices.make_client(transport=httpx.MockTransport(flaky)) as client:
        assert notices.fetch_detail(code, client=client)["data"]["code"] == code
    assert calls[0] == 2


# --- NoticeArchive -------------------------------------------------------------------------------


def test_archive_sha_indexing_is_stable(tmp_path: Path):
    code = _code(5)
    raw = _detail(code, title="Binance Futures Will Delist ABCUSDT", body="Ⓢ ünïcode")
    reordered = json.loads(json.dumps(raw))
    reordered = {key: reordered[key] for key in reversed(list(reordered))}

    archive = notices.NoticeArchive(tmp_path)
    sha = archive.put(code, raw)
    assert sha == hashlib.sha256((tmp_path / f"{code}.json").read_bytes()).hexdigest()
    assert archive.put(code, reordered) == sha  # key order and whitespace do not change the sha
    assert archive.sha256(code) == sha and archive.codes() == [code] and code in archive

    lines = (tmp_path / "index.jsonl").read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["code"] == code and entry["sha256"] == sha and entry["source"] == "cms"

    reopened = notices.NoticeArchive(tmp_path)
    assert reopened.codes() == [code] and reopened.get(code) == raw

    other = notices.NoticeArchive(tmp_path / "other")
    assert other.put(code, reordered) == sha  # same content, same sha, in any archive


def test_archive_is_immutable_and_verifies_on_read(tmp_path: Path):
    code = _code(5)
    archive = notices.NoticeArchive(tmp_path)
    archive.put(code, _detail(code, body="first"))
    with pytest.raises(notices.NoticeArchiveError, match="immutable"):
        archive.put(code, _detail(code, body="edited"))
    with pytest.raises(notices.NoticeArchiveError, match="belong"):
        archive.put(_code(6), _detail(code))
    with pytest.raises(ValueError, match="code"):
        archive.put("ABC/../x", _detail(code))

    (tmp_path / f"{code}.json").write_bytes(b'{"tampered":true}')
    with pytest.raises(notices.NoticeArchiveError, match="sha256"):
        notices.NoticeArchive(tmp_path).get(code)


# --- helpers -------------------------------------------------------------------------------------


def _copy(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return dst


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fixture(code: str) -> dict:
    return json.loads((FIXTURES / f"{code}.json").read_bytes())


EXPECTED = json.loads((FIXTURES / "expected.json").read_text())
CASES = sorted(code for code in EXPECTED if not code.startswith("_"))


def _as_rows(parsed: list[notices.ParsedNotice]) -> list[dict]:
    return [
        {
            "symbol": n.symbol,
            "kind": n.kind,
            "announced_at": n.announced_at.isoformat(),
            "settlement_at": None if n.settlement_at is None else n.settlement_at.isoformat(),
        }
        for n in parsed
    ]


def _article_with(body: str, *, title: str, published: str = "2024-05-01 08:00") -> dict:
    return _detail(_code(77), title=title, body=body, published=published)


# --- parse_article: real articles against hand-written expectations ------------------------------


def test_every_fixture_has_a_hand_written_expectation():
    files = sorted(p.stem for p in FIXTURES.glob("*.json") if p.stem != "expected")
    assert files == CASES and len(CASES) >= 6


@pytest.mark.parametrize("code", CASES)
def test_fixture_parse_equals_expected(code: str):
    raw = _fixture(code)
    parsed = notices.parse_article(raw, release_ms=EXPECTED[code]["release_ms"])
    assert _as_rows(parsed) == EXPECTED[code]["notices"]
    for notice in parsed:
        assert notice.code == code
        assert notice.url == f"https://www.binance.com/en/support/announcement/detail/{code}"
        assert notice.title == raw["data"]["title"]
        assert notice.announced_at.unit == "us" and str(notice.announced_at.tz) == "UTC"
        assert notice.settlement_at is None or notice.settlement_at.unit == "us"


# --- parse_article: the branches the six articles do not reach -----------------------------------


def test_a_delisting_postponed_until_further_notice_is_pending_without_a_time():
    body = (
        "Fellow Binancians, Binance Futures will postpone the delisting of the USDT-Margined BLZ "
        "Perpetual Contract until further notice. We will notify users of the updated delisting "
        "time in a separate announcement. For original announcement: Binance Futures Will Delist "
        "USDT-Margined BLZ and XYZ Perpetual Contracts"
    )
    title = "Delisting of USDT-Margined BLZ Perpetual Contract Postponed"
    [notice] = notices.parse_article(_article_with(body, title=title))
    assert (notice.symbol, notice.kind, notice.settlement_at) == ("BLZUSDT", "delist", None)


def test_2020_to_2022_slash_written_contracts_are_usdt_perpetuals():
    # Wording of the 2021-22 swap articles (BTCST, BZRX, BTT, NU/KEEP) and LEND 2020: the contract
    # is written "BASE/USDT ... contract", the margin pairs "BASE/USDT ... trading pairs".
    body = (
        "At 2022-02-15 02:00 (UTC), we will close all NU and KEEP margin positions, conduct an "
        "automatic settlement and then delist the NU/USDT, KEEP/USDT and KEEP/BTC isolated margin "
        "trading pairs. At 2022-02-15 02:00 (UTC), Binance Futures will close all NU and KEEP "
        "futures positions, conduct an automatic settlement and cancel all pending orders on "
        "NU/USDT and KEEP/USDT futures contracts, and then delist these contracts. Binance Futures "
        "will conduct an automatic settlement and cancel all pending orders on BTCST/ USDT "
        "contract, and then delist this contract at 2022-02-16 02:00 AM (UTC). At 2022-02-17 "
        "0:00 AM (UTC), Binance will conduct an automatic settlement on the FOO/BTC margin pair, "
        "as well as settling all LEND/USDT perpetual contract positions."
    )
    title = "Binance Will Support the NuCypher (NU) and Keep Network (KEEP) Token Merge"
    parsed = notices.parse_article(_article_with(body, title=title, published="2022-02-09 10:26"))
    assert {(n.symbol, n.settlement_at.isoformat()) for n in parsed} == {
        ("NUUSDT", "2022-02-15T02:00:00+00:00"),
        ("KEEPUSDT", "2022-02-15T02:00:00+00:00"),
        ("BTCSTUSDT", "2022-02-16T02:00:00+00:00"),
        ("LENDUSDT", "2022-02-17T00:00:00+00:00"),
    }


def test_other_margins_and_other_products_are_not_usdt_perpetual_notices():
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on COIN-M "
        "MANAUSD and EGLDUSD Perpetual Contracts at 2024-05-13 09:00 (UTC). Binance Futures will "
        "close all positions on the aforementioned BUSD-Margined Perpetual Contracts at "
        "2024-05-14 06:00 (UTC): USDⓈ-M BNBBUSD Perpetual Contract. At 2024-05-15 09:00 (UTC), "
        "Binance Funding Rate Arbitrage Bot will close all arbitrage strategies and conduct an "
        "automatic settlement on the ABCUSDT symbol(s). Binance Margin will close users' "
        "positions, conduct an automatic settlement on XYZUSDT at 2024-05-16 09:00 (UTC). Binance "
        "Futures Copy Trading will close all positions on the USDⓈ-M XYZUSDT Perpetual Contract "
        "at 2024-05-16 08:00 (UTC). Binance Futures will close all positions and conduct an "
        "automatic settlement on USDⓈ-M BTCUSDT_240628 and ETHUSDT Quarterly 0628 Contracts at "
        "2024-06-28 08:00 (UTC)."
    )
    title = "Binance Futures Will Delist COIN-M MANAUSD and EGLDUSD Perpetual Contracts"
    assert notices.parse_article(_article_with(body, title=title)) == []


def test_a_cancelled_usdt_delisting_is_refused_for_adjudication():
    body = (
        "Binance Futures will cancel the USDⓈ-M ABCUSDT perpetual contract delisting plan "
        "scheduled for 2024-05-19 09:00 AM (UTC), and launch multiple perpetual contracts."
    )
    title = "Binance Futures Will Cancel USDⓈ-M ABCUSDT Delisting"
    with pytest.raises(notices.NoticeParseError, match="cancelled"):
        notices.parse_article(_article_with(body, title=title))


def test_a_settlement_before_the_announcement_is_refused_unless_reported_as_completed():
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on USDⓈ-M "
        "ABCUSDT Perpetual Contract at 2024-04-30 09:00 (UTC)."
    )
    with pytest.raises(notices.NoticeParseError, match="not after the announcement"):
        notices.parse_article(_article_with(body, title="Binance Futures Will Delist ABCUSDT"))
    done = "Binance Has Completed the Foo (FOO) Token Swap"
    assert notices.parse_article(_article_with(body, title=done)) == []


def test_a_contract_to_be_settled_without_any_time_is_refused():
    body = "Binance Futures will close all positions and delist the USDⓈ-M ABCUSDT contract."
    with pytest.raises(notices.NoticeParseError, match="no time"):
        notices.parse_article(_article_with(body, title="Binance Futures Will Delist ABCUSDT"))


def test_an_unnamed_contract_reference_is_refused():
    body = (
        "Futures At 2024-05-09 09:00 (UTC), Binance Futures will close all positions and conduct "
        "an automatic settlement on the aforementioned contract(s)."
    )
    title = "Binance Will Support the Foo (FOO) Token Swap"
    with pytest.raises(notices.NoticeParseError, match="names no contract"):
        notices.parse_article(_article_with(body, title=title))
    named = body + " Binance Funding Rate Arbitrage Bot will settle the FOOUSDT symbol(s)."
    [notice] = notices.parse_article(_article_with(named, title=title))
    assert (notice.symbol, notice.kind) == ("FOOUSDT", "swap")
    assert notice.settlement_at == pd.Timestamp("2024-05-09 09:00", tz="UTC")


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("Binance Futures Will Delist USDⓈ-M ABCUSDT Perpetual Contract", "delist"),
        ("Binance Will Delist UTK and Support Rebranding and Airdrop Plan", "delist"),
        ("Binance Will Support the Toncoin (TON) Rebranding to Gram (GRAM)", "swap"),
        ("Binance Will Support the Fetch.ai (FET) and Ocean (OCEAN) Token Merge", "swap"),
        (
            "Binance Futures to Suspend Trading on USDT-Margined MINA Perpetual Contract",
            "settlement",
        ),
    ],
)
def test_kind_follows_the_title(title: str, kind: str):
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        "USDⓈ-M ABCUSDT Perpetual Contract at 2024-05-09 09:00 (UTC)."
    )
    [notice] = notices.parse_article(_article_with(body, title=title))
    assert notice.kind == kind


def test_ray_and_srm_settle_at_their_own_times_under_one_shared_utc():
    # Article 9a667666 (2022-11-14): only the second time carries "(UTC)"; RAY settled at 04:00
    # (exchangeInfo deliveryDate), SRM at 04:30.
    body = (
        "Fellow Binancians, Binance Futures will conduct an automatic settlement on the RAYUSDT "
        "and SRMUSDT Perpetual Futures Contracts at 2022-11-15 04:00 and 2022-11-15 04:30 (UTC) "
        "respectively, and delist these contracts after the settlements are complete."
    )
    title = "Binance Futures Will Delist RAYUSDT and SRMUSDT Perpetual Futures Contracts"
    parsed = notices.parse_article(_article_with(body, title=title, published="2022-11-14 07:00"))
    assert [(n.symbol, n.settlement_at.isoformat()) for n in parsed] == [
        ("RAYUSDT", "2022-11-15T04:00:00+00:00"),
        ("SRMUSDT", "2022-11-15T04:30:00+00:00"),
    ]


def test_respectively_pairs_every_named_contract_before_keeping_usdt_ones():
    # Article 3b4c7c08 (2022-11-13): the BUSD-margined contract takes the second time.
    body = (
        "Binance Futures will close all positions and pending orders, and conduct an automatic "
        "settlement on the USDⓈ-M FTTUSDT and FTTBUSD Perpetual Contracts at 2022-11-14 04:00 "
        "(UTC) and 2022-11-14 04:30 (UTC) respectively. The USDⓈ-M FTTUSDT and FTTBUSD Perpetual "
        "Contracts will be delisted after the settlement is complete ."
    )
    title = "Binance Will Delist FTT Margin Pairs, USDⓈ-M Futures Contracts and Binance Flexible"
    [notice] = notices.parse_article(_article_with(body, title=title, published="2022-11-13 09:47"))
    assert (notice.symbol, notice.settlement_at.isoformat()) == (
        "FTTUSDT",
        "2022-11-14T04:00:00+00:00",
    )


def test_respectively_with_unequal_counts_is_refused():
    body = (
        "Binance Futures will conduct an automatic settlement on the AUSDT, BUSDT and CUSDT "
        "Perpetual Contracts at 2022-11-15 04:00 (UTC) and 2022-11-15 04:30 (UTC) respectively."
    )
    with pytest.raises(notices.NoticeParseError, match="respectively"):
        notices.parse_article(_article_with(body, title="Binance Futures Will Delist A, B, C"))


@pytest.mark.parametrize(
    ("zone", "settles"),
    [
        ("(UTC)", "2024-05-09T09:00:00+00:00"),
        ("(UTC+8)", "2024-05-09T01:00:00+00:00"),
        ("(UTC+08:00)", "2024-05-09T01:00:00+00:00"),
        ("(UTC+0800)", "2024-05-09T01:00:00+00:00"),
        ("UTC+09:00", "2024-05-09T00:00:00+00:00"),
        ("(UTC-5)", "2024-05-09T14:00:00+00:00"),
    ],
)
def test_a_zone_offset_is_applied_never_read_as_utc(zone: str, settles: str):
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        f"USDⓈ-M ABCUSDT Perpetual Contract at 2024-05-09 09:00 {zone}."
    )
    [notice] = notices.parse_article(_article_with(body, title="Binance Futures Will Delist ABC"))
    assert notice.settlement_at.isoformat() == settles


def test_a_time_without_any_zone_is_not_a_settlement_time():
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        "USDⓈ-M ABCUSDT Perpetual Contract at 2024-05-09 09:00."
    )
    with pytest.raises(notices.NoticeParseError, match="no time"):
        notices.parse_article(_article_with(body, title="Binance Futures Will Delist ABC"))


def test_a_futures_settlement_with_a_time_but_no_known_contract_is_refused():
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        "LUNA2 contract at 2024-05-09 09:00 (UTC)."
    )
    with pytest.raises(notices.NoticeParseError, match="names no contract"):
        notices.parse_article(_article_with(body, title="Binance Futures Will Delist LUNA2"))
    # A token named "Perpetual Protocol" is not Futures context (article a6c810fc).
    spot = (
        "We have decided to delist and cease trading on all spot trading pairs for the following "
        "token(s) at 2025-11-12 03:00 (UTC) : Flamingo (FLM) Kadena (KDA) Perpetual Protocol (PERP)"
    )
    title = "Binance Will Delist FLM, KDA, PERP on 2025-11-12"
    assert notices.parse_article(_article_with(spot, title=title, published="2025-10-29")) == []


def test_announced_at_is_the_later_of_publish_date_and_listing_release_date():
    waves = _fixture("f65faeeefe07417a8b6dd2900ba8da7e")  # publishDate 9.5 s before releaseDate
    [published] = notices.parse_article(waves)
    [released] = notices.parse_article(waves, release_ms=1717383620294)
    assert published.announced_at == pd.Timestamp("2024-06-03T03:00:10.753Z")
    assert released.announced_at == pd.Timestamp("2024-06-03T03:00:20.294Z")
    [earlier] = notices.parse_article(waves, release_ms=1717383600000)  # never moves earlier
    assert earlier.announced_at == published.announced_at


def test_parse_archive_flags_undated_and_later_edited_articles(tmp_path: Path):
    archive = notices.NoticeArchive(tmp_path)
    body = (
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        "USDⓈ-M ABCUSDT Perpetual Contract at 2024-05-09 09:00 (UTC)."
    )
    title = "Binance Futures Will Delist ABCUSDT"
    archive.put(_code(1), _detail(_code(1), title=title, body=body, published="2024-05-01"))
    edited = _detail(_code(2), title=title, body=body, published="2024-05-01", updated="2024-05-02")
    archive.put(_code(2), edited)
    archive.record_listing(
        [
            notices.ArticleRef(_code(2), title, _ms("2024-05-01"), 161),
            notices.ArticleRef(_code(3), title, _ms("2024-05-01"), 161),
        ]
    )
    report = notices.parse_archive(archive)
    reasons = {row["code"]: row["reasons"] for row in report.review}
    assert reasons[_code(1)] == ["no listing record: announced_at is the publishDate"]
    assert len(reasons[_code(2)]) == 1 and "lastUpdateTime" in reasons[_code(2)][0]


def test_a_non_envelope_is_refused():
    with pytest.raises(notices.NoticeParseError):
        notices.parse_article({"success": False, "data": None})
    with pytest.raises(notices.NoticeParseError):
        notices.parse_article({"success": True, "data": None})


# --- the canonical frame and the archive parse ---------------------------------------------------


def test_notices_frame_is_the_canonical_notices_dataset():
    parsed = [n for code in CASES for n in notices.parse_article(_fixture(code))]
    postponed = notices.ParsedNotice(
        _code(9), "BLZUSDT", "delist", pd.Timestamp("2022-08-25", tz="UTC"), None, "t", "u"
    )
    shas = {code: f"{code[:4]:0<64}" for code in [*CASES, _code(9)]}
    frame = notices.notices_frame([*parsed, postponed], shas)

    assert datasets.validate_frame("notices", frame) is frame
    assert len(frame) == len(parsed) + 1
    row = frame.loc[frame["symbol"] == "MATICUSDT"].iloc[0]
    assert row["notice_id"] == "6a6de383727f4659a3050f7982e1620f"  # ruling R-ID: the CMS code
    assert row["source"] == "cms" and row["raw_sha256"] == shas[row["notice_id"]]
    assert frame.loc[frame["symbol"] == "BLZUSDT", "settlement_at"].isna().all()
    empty = notices.notices_frame([], {})
    assert datasets.validate_frame("notices", empty) is empty and empty.empty


def test_parse_archive_collects_notices_failures_and_in_place_amendments(tmp_path: Path):
    archive = notices.NoticeArchive(tmp_path)
    for code in CASES:
        archive.put(code, _fixture(code))
    broken = _article_with(
        "Binance Futures will close all positions and delist the USDⓈ-M ABCUSDT contract.",
        title="Binance Futures Will Delist ABCUSDT",
    )
    archive.put(_code(77), broken)

    for code in CASES:  # the listing records give each article its releaseDate
        title = _fixture(code)["data"]["title"]
        archive.record_listing([notices.ArticleRef(code, title, EXPECTED[code]["release_ms"], 161)])

    report = notices.parse_archive(archive)
    assert sorted(report.frame["notice_id"].unique()) == CASES
    assert set(report.frame["raw_sha256"]) == {archive.sha256(code) for code in CASES}
    assert [f["code"] for f in report.failures] == [_code(77)]
    assert report.failures[0]["title"] == "Binance Futures Will Delist ABCUSDT"
    waves = report.frame.loc[report.frame["symbol"] == "WAVESUSDT", "announced_at"].iloc[0]
    assert waves == pd.Timestamp("2024-06-03T03:00:20.294Z")  # the listing's releaseDate
    reasons = {row["code"]: row["reasons"] for row in report.review}
    assert any("edited" in r for r in reasons["eedac7aff5b849d58efda6c4b3cec01b"])


# --- adopt_cup50 ---------------------------------------------------------------------------------

CUP50_CODES = (
    "77d088eda9b040dc9f73bb7e57ae8e26",
    "6a6de383727f4659a3050f7982e1620f",
    "0274f9d47da1437990bc13eb17b0ec99",
)


def _cup50_dir(tmp_path: Path, *, settlement: str = "2025-09-26T09:00:00+00:00") -> Path:
    raw_dir = tmp_path / "cup50" / "lifecycle"
    for code in CUP50_CODES:
        _copy(FIXTURES / f"{code}.json", raw_dir / f"{code}.json")
    manifest = {
        "namespace": "cup50v5-final-lifecycle-authority",
        "files": [
            {"file": f"{code}.json", "sha256": _sha(raw_dir / f"{code}.json")}
            for code in CUP50_CODES
        ],
        "notices": [
            {
                "symbol": "NEIROETHUSDT",
                "announced_at": "2025-09-22T07:30:02.610000+00:00",
                "settlement_time": settlement,
                "article_code": CUP50_CODES[0],
            }
        ],
    }
    (raw_dir / "manifest-v1.json").write_text(json.dumps(manifest))
    (raw_dir / "catalog-161-list-01.json").write_text("{}")  # not an article: ignored
    return raw_dir


def test_adopt_cup50_takes_receipted_articles_whose_reparse_is_identical(tmp_path: Path):
    archive = notices.NoticeArchive(tmp_path / "archive")
    report = notices.adopt_cup50(_cup50_dir(tmp_path), archive)
    assert sorted(report.adopted) == sorted(CUP50_CODES)
    assert report.rejected == () and report.already == ()
    entry = archive.entry(CUP50_CODES[0])
    assert entry["source"].startswith("cup50:")
    assert entry["source_sha256"] == _sha(FIXTURES / f"{CUP50_CODES[0]}.json")
    assert archive.get(CUP50_CODES[0]) == _fixture(CUP50_CODES[0])

    again = notices.adopt_cup50(_cup50_dir(tmp_path), archive)
    assert sorted(again.already) == sorted(CUP50_CODES) and again.adopted == ()


def test_adopt_cup50_rejects_tampered_unreceipted_and_differently_parsed_files(tmp_path: Path):
    raw_dir = _cup50_dir(tmp_path, settlement="2025-09-26T10:00:00+00:00")  # CUP-50 said 10:00
    tampered = raw_dir / f"{CUP50_CODES[1]}.json"
    tampered.write_bytes(tampered.read_bytes().replace(b"Polygon", b"Polyg0n", 1))
    _copy(
        FIXTURES / "1d2b6970facd470dbba6a674e1595bd4.json",
        raw_dir / f"{'1d2b6970facd470dbba6a674e1595bd4'}.json",
    )

    archive = notices.NoticeArchive(tmp_path / "archive")
    report = notices.adopt_cup50(raw_dir, archive)
    reasons = dict(report.rejected)
    assert report.adopted == (CUP50_CODES[2],)
    assert "re-parse" in reasons[f"{CUP50_CODES[0]}.json"]
    assert "sha256" in reasons[f"{CUP50_CODES[1]}.json"]
    assert "receipt" in reasons["1d2b6970facd470dbba6a674e1595bd4.json"]
    assert archive.codes() == [CUP50_CODES[2]]


def test_adopt_cup50_reads_paper_lifecycle_receipts_beside_the_notices_dir(tmp_path: Path):
    raw_dir = tmp_path / "inputs" / "20261004T000000Z-v8" / "notices"
    code = "1d2b6970facd470dbba6a674e1595bd4"
    _copy(FIXTURES / f"{code}.json", raw_dir / f"{code}.json")
    lifecycle = {
        "namespace": "cup50v5-paper-lifecycle",
        "raw_sha256": {f"{code}.json": _sha(raw_dir / f"{code}.json")},
        "notices": [
            {
                "symbol": "DAMUSDT",
                "announced_at": "2026-04-23T15:00:37.768000+00:00",
                "settlement_time": "2026-04-29T09:00:00+00:00",
                "source_url": f"https://www.binance.com/en/support/announcement/detail/{code}",
            }
        ],
    }
    (raw_dir.parent / "lifecycle-v6.json").write_text(json.dumps(lifecycle))
    archive = notices.NoticeArchive(tmp_path / "archive")
    assert notices.adopt_cup50(raw_dir, archive).adopted == (code,)


# --- CLI -----------------------------------------------------------------------------------------


def _cli():
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "scripts" / "top40v8_notices.py"
    spec = importlib.util.spec_from_file_location("top40v8_notices_cli_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_adopt_fails_on_any_rejection(tmp_path: Path):
    cli = _cli()
    clean = _cup50_dir(tmp_path / "clean")
    assert cli.main(["--root", str(tmp_path / "a"), "adopt", "--from", str(clean)]) == 0
    dirty = _cup50_dir(tmp_path / "dirty", settlement="2025-09-26T10:00:00+00:00")
    assert cli.main(["--root", str(tmp_path / "b"), "adopt", "--from", str(dirty)]) == 2
