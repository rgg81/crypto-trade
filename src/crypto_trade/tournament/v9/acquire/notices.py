# Forked from /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top50-v4/tournament/cup50v5/private/paper_inputs_v1.py @ 0490bfd7 (untracked there, sha256 1195633e2aaa; notices_from_article L247-313 + acquire_notices L316-382: no 60-day cutoff, four catalogs paged to `until`, recall-oriented title filter with an audit file, paced polite client, sha256 archive, parser generalised to every schedule layout)  # noqa: E501
# Forked from /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top50-v4/tournament/cup50v5/private/final_lifecycle_v1.py @ 0490bfd7 (untracked there, sha256 24c9cb23ec0a; node_text + parse_notice L61-90: evidence checks kept, the hard-coded SCHEDULES replaced by parsing every article)  # noqa: E501
"""Binance CMS lifecycle notices: crawl the announcement catalogs, archive raw articles, parse
USDⓈ-M perpetual delistings, settlements and contract swaps (spec §5 step 3, rule R8).

Why this module exists. R8 closes a position immediately after Binance *announces* a delisting and
keeps contracts with a pending delisting out of every universe, so the tournament needs, for every
USDⓈ-M contract that ever terminated, the moment the termination became public and the settlement
time. Binance publishes those only as CMS announcements. Task 7 reconciles every observed
termination against the parse, and an unmatched termination stops the build, so the crawl favours
completeness over speed:

* Four catalogs are crawled: 161 (Delisting, which only reaches back to 2022-02), 48 (listings,
  where some contract swaps and older delistings live), 157 (maintenance: token swaps,
  rebrandings, migrations) and 49 (news: the 2020-2022 delistings and swaps such as MATIC->POL).
* Every listing page is read back to ``until``; a crawl stops only when a whole page is older than
  ``until``, so one pinned or out-of-order article cannot end it early.
* Catalogs 48/49 hold thousands of unrelated articles, so detail pages are fetched only for titles
  that pass :func:`is_futures_lifecycle` (the Delisting catalog 161 is fetched in full). The filter
  is recall-oriented: a false positive costs one request, a false negative loses a delisting.
  Rejected titles that still contain a lifecycle word are written to a review file so a human can
  audit recall.
* Every listing page and every article is cached, so an interrupted crawl resumes where it stopped.
  The listing records (``refs.jsonl``) are an append-only registry merged by article code: a
  later, narrower crawl never loses what an earlier one saw.

Politeness: announcements are not market data, so they are fetched directly from
``www.binance.com/bapi`` (not through the fapi proxy), with a descriptive User-Agent, at most
:data:`MAX_CONCURRENCY` requests in flight and request starts at least :data:`PACING_SECONDS`
apart (one process-wide :data:`DEFAULT_PACER` unless a caller passes its own); 5xx and transport
errors are retried with backoff, a 429 (CloudFront's rate rule) waits a minute or more and doubles
the pacing for the rest of the crawl, and 403/418 abort the crawl at once.

Times: ``announced_at`` is the later of the article's ``publishDate`` (detail) and the
``releaseDate`` its listing first showed (ruling R-ANNOUNCED-AT: the two differ by up to ~36 s on
some articles, and only the later one is safe). Parsing reads only the Futures settlement
sentences of an article (see :func:`parse_article`) and never the notes Binance appends when it
edits an article in place: those carry later information (a revision published days afterwards)
that was not public at the article's publish time.

Identity: a notice's id is its CMS article code (ruling R-ID). Archived articles are stored as
canonical JSON, so their sha256 depends on content only; the sha is carried into the parse as
``raw_sha256``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import html
import json
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal

import httpx
import pandas as pd

from crypto_trade.tournament.v9 import datasets
from crypto_trade.tournament.v9.sdk.identifiers import validate_contract_symbol, validate_token

CMS_LIST = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
CMS_DETAIL = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
ARTICLE_URL = "https://www.binance.com/en/support/announcement/detail/{code}"
CATALOGS = (161, 48, 157, 49)
CATALOG_NAMES = {
    161: "Delisting",
    48: "New Cryptocurrency Listing",
    157: "Maintenance Updates",
    49: "Latest Binance News",
}

# Crawl etiquette (operational, not tournament policy): global constraint "<= 2 for bapi".
# The CMS sits behind CloudFront, whose rate rule answered 429 (no Retry-After) after ~130
# requests in ~2 minutes on 2026-10-04 and lifted ~5 minutes later; a 429 therefore waits long
# and doubles the pacing for the rest of the crawl.
DELISTING_CATALOG = 161  # every article there is a removal notice: fetched in full
PAGE_SIZE = 50
MAX_CONCURRENCY = 2
PACING_SECONDS = 0.5  # the floor: request starts are never closer than this
MAX_PACING_SECONDS = 10.0
RETRIES = 6
BACKOFF_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 60.0
RATE_LIMIT_BACKOFF_SECONDS = 60.0
RATE_LIMIT_BACKOFF_CAP_SECONDS = 300.0
TIMEOUT_SECONDS = 30.0
MAX_PAGES = 1_000
USER_AGENT = (
    "crypto-trade-top40v9-notices/1.0 "
    "(public announcement crawler; <=2 concurrent requests, >=0.5 s apart)"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "clienttype": "web",
    "lang": "en",
    "Accept": "application/json",
}
_RETRYABLE = frozenset({408, 425, 429, 500, 502, 503, 504})
_FATAL = frozenset({403, 418})  # WAF refusal / IP ban: stop at once, the crawl is resumable
_CODE = re.compile(r"[0-9A-Za-z]{6,64}")  # 32-hex today; 12-digit before ~2021

NoticeKind = Literal["delist", "swap", "settlement"]


class CrawlError(RuntimeError):
    """The CMS refused a request, or answered with something that is not what was asked for."""


class CrawlRefusedError(CrawlError):
    """403/418, or 429 that outlasted every retry: the whole crawl stops (it is resumable)."""


class NoticeArchiveError(RuntimeError):
    """An archived article changed, or a write would change one."""


def _sleep(seconds: float) -> None:  # indirection so tests can record sleeps instead of sleeping
    time.sleep(seconds)


def check_code(code: str) -> str:
    """Return ``code`` if it is a CMS article code (safe alphanumerics); it becomes a file name."""

    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise ValueError(f"not a CMS article code: {code!r}")
    return code


def article_url(code: str) -> str:
    return ARTICLE_URL.format(code=check_code(code))


def make_client(
    *, timeout: float = TIMEOUT_SECONDS, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    """An httpx client that sends the crawler's polite headers."""

    return httpx.Client(timeout=timeout, headers=HEADERS, transport=transport)


class Pacer:
    """Spaces request *starts* at least ``interval`` seconds apart, across threads.

    The interval never drops below :data:`PACING_SECONDS`; :meth:`slow_down` (called on a 429)
    doubles it, up to :data:`MAX_PACING_SECONDS`, for the rest of the crawl.
    """

    def __init__(
        self, interval: float = PACING_SECONDS, *, clock: Callable[[], float] | None = None
    ):
        if not interval >= PACING_SECONDS:
            raise ValueError(f"pacing below the polite floor of {PACING_SECONDS} s: {interval}")
        self._interval = float(interval)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._next = float("-inf")

    @property
    def interval(self) -> float:
        return self._interval

    def slow_down(self) -> None:
        with self._lock:
            self._interval = min(MAX_PACING_SECONDS, self._interval * 2)

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + self._interval
        if start > now:
            self.sleep(start - now)

    def sleep(self, seconds: float) -> None:
        """Every wait of a paced request goes through here: the spacing and the retry back-offs.
        A subclass may refuse a sleep (a caller's deadline)."""

        _sleep(seconds)


# Every request without an explicit pacer shares this one, so separate calls of the public
# functions (``fetch_detail`` in a loop, a live detector) are paced as one client.
DEFAULT_PACER = Pacer()


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", "0")))
    except ValueError:
        return 0.0


def _get(
    client: httpx.Client, url: str, params: Mapping[str, object], pacer: Pacer | None
) -> httpx.Response:
    """GET with pacing and retries; returns a 200 response or raises :class:`CrawlError`."""

    pacer = pacer or DEFAULT_PACER
    failure = "no attempt"
    limited = False
    for attempt in range(RETRIES):
        pacer.wait()
        delay = min(BACKOFF_CAP_SECONDS, BACKOFF_SECONDS * 2**attempt)
        try:
            response = client.get(url, params=dict(params))
        except httpx.RequestError as error:  # transport, decoding, redirect loops ...
            failure = f"{type(error).__name__}: {error}"
        else:
            if response.status_code == 200:
                return response
            failure = f"HTTP {response.status_code}"
            if response.status_code in _FATAL:
                raise CrawlRefusedError(f"{url} {dict(params)}: {failure} (refused; crawl stopped)")
            if response.status_code not in _RETRYABLE:
                raise CrawlError(f"{url} {dict(params)}: {failure}")
            if response.status_code == 429:
                limited = True
                pacer.slow_down()
                delay = min(RATE_LIMIT_BACKOFF_CAP_SECONDS, RATE_LIMIT_BACKOFF_SECONDS * 2**attempt)
            delay = max(delay, _retry_after(response))
        if attempt + 1 < RETRIES:
            pacer.sleep(delay)
    error = CrawlRefusedError if limited else CrawlError
    raise error(f"{url} {dict(params)}: {failure} after {RETRIES} attempts")


def _json(response: httpx.Response | bytes, what: str) -> dict:
    content = response.content if isinstance(response, httpx.Response) else response
    try:
        payload = json.loads(content)
    except ValueError as error:
        raise CrawlError(f"{what}: response is not JSON ({error})") from error
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise CrawlError(f"{what}: unsuccessful CMS response")
    return payload


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_jsonl(path: Path, rows: Iterable[Mapping]) -> None:
    """Replace ``path`` atomically with one JSON object per line."""

    body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    _atomic_write(Path(path), body.encode("utf-8"))


def write_json(path: Path, value: object) -> None:
    """Replace ``path`` atomically with ``value`` as indented JSON."""

    _atomic_write(Path(path), (json.dumps(value, indent=1, sort_keys=True) + "\n").encode())


def write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """Replace ``path`` atomically with ``frame`` as Parquet (no index)."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        frame.to_parquet(temporary, index=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


# --- listing -------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ArticleRef:
    code: str
    title: str
    release_ms: int
    catalog: int


def _ms(stamp: pd.Timestamp | str) -> int:
    stamp = pd.Timestamp(stamp)
    if stamp.tzinfo is None:
        raise ValueError(f"timestamp needs an explicit timezone: {stamp}")
    return int(stamp.tz_convert("UTC").value // 1_000_000)  # `.value` is ns whatever the unit


def _listing_page(
    catalog: int,
    page: int,
    *,
    page_size: int,
    client: httpx.Client,
    cache: Path | None,
    pacer: Pacer | None,
) -> dict:
    what = f"catalog {catalog} page {page}"
    path = cache / f"catalog-{catalog}-size{page_size}-p{page:04d}.json" if cache else None
    if path is not None and path.exists():
        return _json(path.read_bytes(), what)
    params = {"type": 1, "catalogId": catalog, "pageNo": page, "pageSize": page_size}
    response = _get(client, CMS_LIST, params, pacer)
    payload = _json(response, what)
    if path is not None:
        _atomic_write(path, response.content)
    return payload


def _catalog_entry(payload: dict, catalog: int, what: str) -> dict:
    data = payload.get("data")
    entries = data.get("catalogs") if isinstance(data, dict) else None
    matching = [
        entry
        for entry in entries or ()
        if isinstance(entry, dict) and entry.get("catalogId") == catalog
    ]
    if len(matching) != 1 or not isinstance(matching[0].get("articles"), list):
        raise CrawlError(f"{what}: the listing does not hold catalog {catalog}")
    return matching[0]


def _page_refs(
    catalog: int,
    page: int,
    *,
    page_size: int,
    client: httpx.Client,
    cache: Path | None,
    pacer: Pacer | None,
) -> tuple[list[ArticleRef], int | None]:
    """The articles of one listing page, in the CMS's order, and the catalog's ``total``."""

    what = f"catalog {catalog} page {page}"
    payload = _listing_page(
        catalog, page, page_size=page_size, client=client, cache=cache, pacer=pacer
    )
    entry = _catalog_entry(payload, catalog, what)
    refs = [
        ArticleRef(
            code=check_code(article["code"]),
            title=str(article["title"]),
            release_ms=int(article["releaseDate"]),
            catalog=catalog,
        )
        for article in entry["articles"]
    ]
    total = entry.get("total")
    return refs, total if isinstance(total, int) else None


def list_page(
    catalog: int,
    page: int = 1,
    *,
    client: httpx.Client,
    pacer: Pacer | None = None,
    page_size: int = PAGE_SIZE,
    cache: Path | None = None,
) -> list[ArticleRef]:
    """The articles of one listing page of ``catalog``, newest first (the live detector reads
    page 1 of each catalog; ``crawl_catalog`` reads on until ``until``)."""

    return _page_refs(catalog, page, page_size=page_size, client=client, cache=cache, pacer=pacer)[
        0
    ]


def crawl_catalog(
    catalog: int,
    *,
    until: pd.Timestamp,
    client: httpx.Client,
    cache: Path | None = None,
    page_size: int = PAGE_SIZE,
    pacer: Pacer | None = None,
    max_pages: int = MAX_PAGES,
) -> list[ArticleRef]:
    """Every article of ``catalog`` released at or after ``until``, newest first.

    Pages are read until one lies *entirely* before ``until`` (robust to a pinned or out-of-order
    article), the listing is exhausted (an empty page, or ``page * page_size >= total``), or
    ``max_pages`` is reached -- which raises, because a silently truncated crawl loses notices.
    With ``cache``, each page's raw response is kept there and re-used, so a re-run is resumable.
    """

    until_ms = _ms(until)
    refs: list[ArticleRef] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        found, total = _page_refs(
            catalog, page, page_size=page_size, client=client, cache=cache, pacer=pacer
        )
        if not found:
            return refs
        for ref in found:
            if ref.release_ms >= until_ms and ref.code not in seen:
                seen.add(ref.code)
                refs.append(ref)
        released = [ref.release_ms for ref in found]
        if max(released) < until_ms or (total is not None and page * page_size >= total):
            return refs
    raise CrawlError(f"catalog {catalog}: more than {max_pages} pages before {until}")


# --- detail --------------------------------------------------------------------------------------


def _check_envelope(payload: Mapping, code: str, what: str) -> dict:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise CrawlError(f"{what}: no article in the response")
    if data.get("code") != code:
        raise CrawlError(f"{what}: response carries article code {data.get('code')!r}")
    return dict(payload)


def _fetch_detail(code: str, client: httpx.Client, pacer: Pacer | None) -> tuple[dict, bytes]:
    check_code(code)
    what = f"article {code}"
    response = _get(client, CMS_DETAIL, {"articleCode": code}, pacer)
    return _check_envelope(_json(response, what), code, what), response.content


def fetch_detail(code: str, *, client: httpx.Client, pacer: Pacer | None = None) -> dict:
    """The CMS detail envelope (``{"success": true, "data": {<article>}, ...}``) for ``code``.

    Paced by :data:`DEFAULT_PACER` unless ``pacer`` is given.
    """

    return _fetch_detail(code, client, pacer)[0]


# --- archive -------------------------------------------------------------------------------------


def canonical_bytes(raw: Mapping) -> bytes:
    """Content-only serialisation: key order and whitespace never change an article's sha256."""

    return json.dumps(
        raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _append_lines(path: Path, rows: Sequence[Mapping]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


class NoticeArchive:
    """Raw CMS articles at ``root/<code>.json`` (canonical JSON) plus ``root/index.jsonl``, and the
    listing registry ``root/refs.jsonl``.

    The index is append-only, one line per article: code, sha256 of the stored bytes, size,
    source (``cms`` or the adopted file) and the sha256 of the bytes as received. Articles are
    immutable: re-putting identical content is a no-op, different content raises.

    The listing registry is append-only too: one line per (code, catalog, releaseDate, title) a
    listing ever showed. :meth:`listings` merges it by code, keeping the *first-seen* releaseDate
    (the one public first) and every catalog and title, so no later crawl can lose a record.
    """

    INDEX = "index.jsonl"
    LISTINGS = "refs.jsonl"

    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._index: dict[str, dict] = {}
        self._listings: dict[str, dict] = {}
        self._listed: set[tuple[str, int, int, str]] = set()
        path = self.root / self.INDEX
        if path.exists():
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if not line.strip():
                    continue
                entry = json.loads(line)
                code = check_code(entry["code"])
                known = self._index.get(code)
                if known is not None and known["sha256"] != entry["sha256"]:
                    raise NoticeArchiveError(f"{path}:{number}: {code} indexed twice, differently")
                self._index.setdefault(code, entry)
        listings = self.root / self.LISTINGS
        if listings.exists():
            for line in listings.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._merge_listing(json.loads(line))

    # -- articles

    def __contains__(self, code: object) -> bool:
        return code in self._index

    def codes(self) -> list[str]:
        return sorted(self._index)

    def sha256(self, code: str) -> str:
        return self._entry(code)["sha256"]

    def entry(self, code: str) -> dict:
        return dict(self._entry(code))

    def _entry(self, code: str) -> dict:
        try:
            return self._index[check_code(code)]
        except KeyError:
            raise NoticeArchiveError(f"{code} is not archived") from None

    def put(
        self,
        code: str,
        raw: Mapping,
        *,
        source: str = "cms",
        source_sha256: str | None = None,
    ) -> str:
        check_code(code)
        data = raw.get("data") if isinstance(raw, Mapping) else None
        if not isinstance(data, Mapping) or data.get("code") != code:
            raise NoticeArchiveError(f"the article does not belong to code {code}")
        body = canonical_bytes(raw)
        sha = hashlib.sha256(body).hexdigest()
        with self._lock:
            known = self._index.get(code)
            if known is not None:
                if known["sha256"] != sha:
                    raise NoticeArchiveError(f"{code}: archived articles are immutable")
                return sha
            path = self.root / f"{code}.json"
            if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                raise NoticeArchiveError(f"{path}: unindexed file differs; refusing to overwrite")
            _atomic_write(path, body)
            entry = {
                "code": code,
                "sha256": sha,
                "bytes": len(body),
                "source": source,
                "source_sha256": source_sha256 or sha,
                "stored_at": pd.Timestamp.now(tz="UTC").isoformat(),
            }
            _append_lines(self.root / self.INDEX, [entry])
            self._index[code] = entry
        return sha

    def get(self, code: str) -> dict:
        entry = self._entry(code)
        body = (self.root / f"{code}.json").read_bytes()
        if hashlib.sha256(body).hexdigest() != entry["sha256"]:
            raise NoticeArchiveError(f"{code}: stored bytes do not match the indexed sha256")
        return json.loads(body)

    # -- listing registry

    def _merge_listing(self, row: Mapping) -> None:
        code = check_code(row["code"])
        catalog, release_ms, title = int(row["catalog"]), int(row["release_ms"]), str(row["title"])
        self._listed.add((code, catalog, release_ms, title))
        entry = self._listings.get(code)
        if entry is None:
            self._listings[code] = {
                "code": code,
                "release_ms": release_ms,  # first seen: the one that was public first
                "catalogs": [catalog],
                "titles": [title],
                "first_seen": row.get("seen_at"),
            }
            return
        if catalog not in entry["catalogs"]:
            entry["catalogs"].append(catalog)
        if title not in entry["titles"]:
            entry["titles"].append(title)

    def record_listing(self, refs: Iterable[ArticleRef], *, seen_at: str | None = None) -> int:
        """Append the listing records not seen before; returns how many were new."""

        seen_at = seen_at or pd.Timestamp.now(tz="UTC").isoformat()
        rows = []
        with self._lock:
            for ref in refs:
                key = (check_code(ref.code), ref.catalog, ref.release_ms, ref.title)
                if key in self._listed:
                    continue
                row = {
                    "code": ref.code,
                    "catalog": ref.catalog,
                    "release_ms": ref.release_ms,
                    "released": pd.Timestamp(ref.release_ms, unit="ms", tz="UTC").isoformat(),
                    "title": ref.title,
                    "seen_at": seen_at,
                }
                self._merge_listing(row)
                rows.append(row)
            _append_lines(self.root / self.LISTINGS, rows)
        return len(rows)

    def listings(self) -> dict[str, dict]:
        """code -> {code, release_ms (first seen), catalogs, titles, first_seen}."""

        return {
            code: {**entry, "catalogs": list(entry["catalogs"]), "titles": list(entry["titles"])}
            for code, entry in self._listings.items()
        }

    def listing(self, code: str) -> dict | None:
        entry = self._listings.get(code)
        if entry is None:
            return None
        return {**entry, "catalogs": list(entry["catalogs"]), "titles": list(entry["titles"])}


# --- title filter --------------------------------------------------------------------------------

# Phrases that contain a lifecycle word but name something that never terminates a contract.
_TITLE_NOISE = re.compile(r"funding (?:rate|fee)s? settlement|liquid swap|swap farming", re.I)
# A title with one of these is fetched whatever else it says: delistings (spot titles can carry a
# Futures section), settlements, the token events that settle a contract (swap, migration,
# rebranding, merge, redenomination, renaming, ticker change, split, token upgrade or conversion)
# and trading halts.
_TITLE_LIFECYCLE = re.compile(
    r"de-?list|settl|swap|migrat|rebrand|\bmerg(?:e|er|ers|ed|es|ing)\b|redenominat|\brenam"
    r"|ticker|split|token\s+(?:upgrade|conversion)|\bhalt|suspen\w*\s+(?:\w+\s+){0,3}?trading"
    r"|trading\s+(?:halt|suspension)",
    re.I,
)
# Weaker verbs count only next to a contract word: "Binance Futures Will Remove ...USDT", not
# "Notice of Removal of Spot Trading Pairs".
_TITLE_TERMINATION = re.compile(
    r"remov|\bclos(?:e|es|ed|ing|ure)\b|terminat|\bceas|suspen|\bhalt|discontinu|convert"
    r"|conversion|replac|relaunch|upgrade|\bstop|offboard|retir|expir|wind(?:s|ing)?\s+down",
    re.I,
)
_TITLE_CONTRACT = re.compile(
    r"futures|perpetual|contract|usd[Ⓢⓢs]?-m\b|usdt-m\b|coin-m\b|margined",
    re.I,
)
# Rejected titles that still say one of these go to the review file (recall audit).
_TITLE_REVIEW = re.compile(
    r"de-?list|settl|swap|migrat|futures|ticker|upgrade|split|\bstop|offboard|retir|expir|halt"
    r"|suspen",
    re.I,
)


def is_futures_lifecycle(title: str) -> bool:
    """Whether a CMS title may announce the end of a USDⓈ-M contract (fetch its detail page).

    Recall-oriented: a false positive costs one request, a false negative loses a delisting.
    """

    text = _TITLE_NOISE.sub(" ", title)
    if _TITLE_LIFECYCLE.search(text):
        return True
    return bool(
        _TITLE_TERMINATION.search(text)
        and (_TITLE_CONTRACT.search(text) or has_contract_symbol(text))
    )


def _priority(title: str) -> int:
    if _TITLE_CONTRACT.search(title) or has_contract_symbol(title):
        return 0
    return 1 if is_futures_lifecycle(title) else 2


def wants_detail(ref: ArticleRef) -> bool:
    """The Delisting catalog is fetched in full; elsewhere the title filter decides."""

    return ref.catalog == DELISTING_CATALOG or is_futures_lifecycle(ref.title)


def wants_listing(listing: Mapping) -> bool:
    """:func:`wants_detail` for a merged registry entry (any of its catalogs or titles)."""

    return DELISTING_CATALOG in listing["catalogs"] or any(
        is_futures_lifecycle(title) for title in listing["titles"]
    )


# --- crawl ---------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CrawlReport:
    listed: dict[int, int]  # catalog -> articles this crawl listed at/after `until`
    selected: int  # codes in the merged registry whose detail is wanted
    fetched: int  # newly archived
    already: int  # wanted and archived before this crawl
    failed: tuple[tuple[str, str], ...]  # (code, error): detail unavailable; retried next run
    review: int  # rejected titles in filter_review.jsonl


def _review_row(listing: Mapping) -> dict:
    return {
        "code": listing["code"],
        "catalogs": sorted(listing["catalogs"]),
        "release_ms": listing["release_ms"],
        "released": pd.Timestamp(listing["release_ms"], unit="ms", tz="UTC").isoformat(),
        "titles": listing["titles"],
    }


def crawl(
    archive: NoticeArchive,
    *,
    until: pd.Timestamp,
    client: httpx.Client,
    catalogs: Sequence[int] = CATALOGS,
    lists_dir: Path | None = None,
    pacer: Pacer | None = None,
    log: Callable[[str], None] | None = None,
) -> CrawlReport:
    """List every catalog back to ``until``, then archive the detail of every wanted article.

    The listing records are appended to the archive's registry (``refs.jsonl``, merged by code).
    ``filter_review.jsonl`` is rebuilt from the whole registry: every listed article the filter
    rejects whose title still mentions a lifecycle word or Futures. Wanted articles are those of
    the whole registry, so a re-run also retries earlier failures; archived ones are never
    requested again and listing pages are cached in ``lists_dir``. 403/418 or a 429 that outlasts
    every retry stops the crawl at once (:class:`CrawlRefusedError`), as does any unexpected
    error (queued fetches are cancelled); an article the CMS no longer serves is reported in
    ``failed``.
    """

    log = log or (lambda message: None)
    pacer = pacer or DEFAULT_PACER
    listed: dict[int, int] = {}
    refs: list[ArticleRef] = []
    for catalog in catalogs:
        found = crawl_catalog(catalog, until=until, client=client, cache=lists_dir, pacer=pacer)
        listed[catalog] = len(found)
        refs.extend(found)
        log(f"catalog {catalog} ({CATALOG_NAMES.get(catalog, '?')}): {len(found)} articles")
    new = archive.record_listing(refs)
    listings = archive.listings()
    wanted = {code for code, listing in listings.items() if wants_listing(listing)}
    review = [
        _review_row(listing)
        for code, listing in sorted(listings.items(), key=lambda item: item[1]["release_ms"])
        if code not in wanted and any(_TITLE_REVIEW.search(title) for title in listing["titles"])
    ]
    write_jsonl(archive.root / "filter_review.jsonl", review)

    # Contract-level titles first, then token events, then the rest of the Delisting catalog: an
    # interrupted crawl has already archived what matters most.
    todo = sorted(
        (code for code in wanted if code not in archive),
        key=lambda code: (_priority(listings[code]["titles"][0]), -listings[code]["release_ms"]),
    )
    already = len(wanted) - len(todo)
    log(
        f"registry: {len(listings)} articles ({new} new listing records); selected "
        f"{len(wanted)}: {already} archived, {len(todo)} to fetch"
    )
    stop = threading.Event()
    failed: list[tuple[str, str]] = []
    refused: list[CrawlRefusedError] = []
    lock = threading.Lock()
    done = [0]

    def fetch(code: str) -> None:
        if stop.is_set():
            return
        try:
            payload, content = _fetch_detail(code, client, pacer)
            source_sha256 = hashlib.sha256(content).hexdigest()
            archive.put(code, payload, source="cms", source_sha256=source_sha256)
        except CrawlRefusedError as error:
            stop.set()
            with lock:
                refused.append(error)
            return
        except CrawlError as error:
            with lock:
                failed.append((code, str(error)))
            return
        except BaseException:
            stop.set()  # an unexpected error ends the crawl: no further request starts
            raise
        with lock:
            done[0] += 1
            if done[0] % 25 == 0:
                log(f"fetched {done[0]}/{len(todo)} (pacing {pacer.interval:.1f} s)")

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as pool:
        futures = [pool.submit(fetch, code) for code in todo]
        try:
            for _ in as_completed(futures):
                if stop.is_set():  # refused or failed: nothing queued may start
                    break
        except BaseException:  # e.g. an interrupt of the main thread
            stop.set()
            raise
        finally:
            if stop.is_set():
                for future in futures:
                    future.cancel()
    # The pool has drained: every future still standing is done.
    errors = [f.exception() for f in futures if not f.cancelled() and f.exception() is not None]
    if errors:
        raise errors[0]
    if refused:
        raise refused[0]
    log(f"fetched {done[0]} new articles; {len(failed)} unavailable")
    return CrawlReport(
        listed=listed,
        selected=len(wanted),
        fetched=done[0],
        already=already,
        failed=tuple(sorted(failed)),
        review=len(review),
    )


# --- parsing -------------------------------------------------------------------------------------


class NoticeParseError(ValueError):
    """An article that looks like a Futures lifecycle notice but cannot be read unambiguously."""


@dataclasses.dataclass(frozen=True)
class ParsedNotice:
    code: str
    symbol: str
    kind: NoticeKind
    announced_at: pd.Timestamp
    settlement_at: pd.Timestamp | None
    title: str
    url: str


def node_text(node: object) -> str:
    """Flatten a CMS body node tree (fork of ``final_lifecycle_v1.node_text``; text and children
    are now separated by a space)."""

    if isinstance(node, list):
        return " ".join(node_text(item) for item in node)
    if isinstance(node, Mapping):
        text = node.get("text", "")
        children = " ".join(node_text(item) for item in node.get("child", []) or [])
        return f"{text if isinstance(text, str) else ''} {children}"
    return ""


_SPACES = str.maketrans({" ": " ", "​": "", "　": " ", "（": "(", "）": ")", "：": ":"})


def article_text(article: Mapping) -> str:
    """The article body as one line of plain text (JSON node tree, or HTML for old articles)."""

    body = article.get("body") or ""
    if isinstance(body, str) and body.lstrip().startswith(("{", "[")):
        text = node_text(json.loads(body))
    elif isinstance(body, str):
        text = re.sub(r"<[^>]+>", " ", body)
    else:
        text = node_text(body)
    return " ".join(html.unescape(text).translate(_SPACES).split())


def _utc_ms(value: object) -> pd.Timestamp:
    return pd.Timestamp(int(value), unit="ms", tz="UTC").as_unit("us")


# A date-time ("2024-09-04 09:00", "2020/03/27 12:00 PM", "2020/03/28 at 16:00"), and the zone
# that must follow it -- directly, or after a run of date-times joined by "and" / "," ("at
# 2022-11-15 04:00 and 2022-11-15 04:30 (UTC) respectively": one zone covers both).
_DATETIME = re.compile(
    r"(?P<y>\d{4})[-/](?P<m>\d{1,2})[-/](?P<d>\d{1,2})\s*(?:,\s*)?(?:at\s+)?"
    r"(?P<H>\d{1,2}):(?P<M>\d{2})(?::\d{2})?(?:\s*(?P<ampm>[AaPp]\.?[Mm]\.?))?"
)
_ZONE = re.compile(
    r"\s*\(?\s*UTC\b(?:\s*(?P<sign>[+-])\s*(?P<oh>\d{1,2})(?::?(?P<om>\d{2}))?)?\s*\)?"
)
_JOINER = re.compile(r"\s*(?:,\s*and|,|and|&)\s*")
# Unicode candidates are validated without changing their spelling. Bare ASCII tickers keep
# the source's upper-case notation so English words beside a margined-contract phrase do not
# become inferred assets. Explicit full symbols have the unambiguous terminal ASCII USDT.
_WORD_TOKEN = r"[^\W_]+"
_ITEM = r"[^\W_a-z]+"
_SYMBOL = re.compile(rf"(?<!\w)({_WORD_TOKEN}USDT)(?!\w)")
_NOT_PERPETUAL = re.compile(r"\s*(?:_\d|quarterly|delivery|\d{4}(?![-/:\d]))", re.I)
_QUARTERLY = re.compile(r"quarterly|delivery contract|_\d{6}\b", re.I)
_ANCHOR = re.compile(
    r"close all (?:open )?positions|automatic(?:ally)? settle|conduct (?:an )?(?:automatic )?"
    r"settlement|be settled|settle (?:all|the)|delist|terminat",
    re.I,
)
_ADVICE = re.compile(r"\b(?:avoid|advised|recommend|encourage|not (?:be )?allowed)", re.I)
_OTHER_PRODUCT = re.compile(
    r"Margin|Copy Trading|Trading Bots?|Arbitrage|Grid|Earn|Options|Convert|Loan|Pay\b|Gift Card"
    r"|Spot|Alpha|Wallet|Staking|Launchpool|Megadrop|Dual Investment",
)
# "Perpetual" alone is not Futures context: "Perpetual Protocol (PERP)" is a token's name.
_FUTURES = re.compile(r"Futures|USD[ⓈⓢS]-M|USDT-M|perpetual\s+(?:futures\s+)?contracts?", re.I)
_SENTENCE_END = re.compile(
    r"\s?[.!?](?=\s+[A-Z0-9(\"“])|\bPlease [Nn]ote\b|\bUsers (?:are|will|should|may)\b"
    r"|\bDuring the final hour\b|\bIn order to protect\b"
)
_AFOREMENTIONED = re.compile(r"aforementioned|above[- ]mentioned|mentioned above", re.I)
_COMPLETED = re.compile(
    r"\bhas completed\b|\bhave completed\b|\bcompletes?\b|\bis now complete\b", re.I
)
_SWAP_TITLE = re.compile(
    r"swap|rebrand|migrat|\bmerg(?:e|er|ers|ed|es|ing)\b|redenominat|\brenam", re.I
)
_DELIST_TITLE = re.compile(r"delist|remov|terminat|ceas", re.I)
# The LAST "Delist <tokens> on <date>" of a title ("... Vote to Delist Results and Will Delist A, B
# on 2025-04-16").
_TITLE_TOKENS = re.compile(r".*\bDelist\s+(?P<tokens>.+?)\s+(?:on|at|from)\s+\d{4}[-/]\d", re.I)
_POSTPONED = re.compile(
    r"postpone|further notice|to be (?:announced|determined)|separate announcement|later date",
    re.I,
)
# Sentences added after publication ("Note: ... has been revised to <time>. Please refer to ...")
# carry information that was not public at the publish time: never read as the article's schedule.
_EDITORIAL = re.compile(
    r"^\s*(?:Note|Update|Updated)\s*:|\b(?:has|have) been (?:revised|updated|amended|changed)\b"
    r"|\b(?:was|were) (?:updated|amended|revised) on\b|\bPlease refer to\b",
    re.I,
)
# Link lists ("For more information: Binance Futures Will Delist ...") quote other articles' titles.
_LINKS = re.compile(
    r"\bFor (?:the )?(?:more information|more details|original announcement|reference)\b"
    r"|\bFurther information\b|\bRelated (?:articles|announcements)\b",
    re.I,
)
# Contracts margined in something other than USDT (out of scope: the universe is USDT perpetuals).
_OTHER_MARGIN = re.compile(
    rf"BUSD-Margined|USDC-Margined|COIN-M\b|Coin-Margined|\b{_WORD_TOKEN}(?:BUSD|USDC|USD)\b"
)
_AMENDED = re.compile(r"\b(?:was|were|has been) (?:updated|amended|revised)\b", re.I)
# A schedule list item ends with "... Perpetual Contract(s)" and no period; the next clause starts
# with a capitalised word.
_LIST_BREAK = re.compile(
    r"(?i:perpetual (?:futures )?contracts?)\s+"
    r"(?=(?:At|Binance|The|Users|Please|We|Starting|From)\b)"
)
_CANCELLATION = re.compile(r"\bcancel(?!\w*\s+(?:all\s+)?(?:open\s+|pending\s+)?orders)", re.I)
# An explicit unchanged trading function is evidence against a settlement target. A conflict
# with an actual settlement sentence is adjudicated, never silently discarded.
_UNAFFECTED_TRADING = re.compile(
    r"\btrading(?:\s+function)?\s+(?:of|on|for)\s+"
    r"(?P<contracts>[^.!?]{1,1024}?)\s+"
    r"(?:will\s+(?:be|remain)|remains?|is|are)\s+(?:unaffected|not\s+affected)\b",
    re.I,
)
# Bare tokens in a USDT-margined enumeration: "the 1000BTTC and YFII USDT-Margined Contracts",
# "the USDT-Margined ANC Perpetual Contract", "USDⓈ-M DEFIUSDT and MEMEFI perpetual contracts".
_ITEMS = rf"{_ITEM}(?:\s*(?:,\s*(?:and\s+|&\s*)?|and\s+|&\s*){_ITEM})*"
_USDT_MARGIN = r"(?:USDT-Margined|USDT-M|USD[ⓈⓢS]-Margined|USD[ⓈⓢS]-M)"
_CONTRACT_WORDS = r"(?i:(?:perpetual\s+)?(?:futures\s+)?contracts?|perpetual)"
_ENUMERATIONS = (
    re.compile(rf"(?<!\w)(?P<items>{_ITEMS})\s+{_USDT_MARGIN}\s+{_CONTRACT_WORDS}"),
    re.compile(rf"{_USDT_MARGIN}\s+(?P<items>{_ITEMS})\s+{_CONTRACT_WORDS}"),
)
_NOT_USDT_SUFFIX = ("BUSD", "USDC", "USD", "FDUSD", "TUSD")
# A contract margined in something else, named in full ("FTTBUSD", "MATICUSDC", COIN-M "MATICUSD").
_OTHER_CONTRACT = re.compile(rf"(?<!\w){_WORD_TOKEN}(?:BUSD|USDC|USD)(?!\w)")
# 2020-22 wording writes the contract with a slash: "BTCST/ USDT contract", "NU/USDT and
# KEEP/USDT futures contracts", "LEND/USDT perpetual contract positions" (margin pairs end in
# "trading pairs").
_SLASH_ITEM = rf"{_WORD_TOKEN}/\s?USDT"
_SLASH_CONTRACTS = re.compile(
    rf"(?<!\w)(?P<items>{_SLASH_ITEM}(?:\s*(?:,\s*(?:and\s+|&\s*)?|and\s+|&\s*)"
    rf"{_SLASH_ITEM})*)\s+(?i:(?:perpetual\s+|futures\s+)*contracts?|perpetual)"
)


def _local(match: re.Match) -> pd.Timestamp:
    """The date-time as written (UTC-labelled; the zone offset is applied by the caller)."""

    hour = int(match["H"])
    ampm = (match["ampm"] or "").lower().replace(".", "")
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    try:
        return pd.Timestamp(
            year=int(match["y"]),
            month=int(match["m"]),
            day=int(match["d"]),
            hour=hour,
            minute=int(match["M"]),
            tz="UTC",
        ).as_unit("us")
    except ValueError as error:
        raise NoticeParseError(f"not a date-time: {match.group(0)!r} ({error})") from error


def _offset(zone: re.Match) -> pd.Timedelta:
    """The offset of "UTC", "UTC+8", "(UTC+08:00)", "UTC+0800", "UTC-5" as a Timedelta."""

    if zone["sign"] is None:
        return pd.Timedelta(0)
    hours, minutes = int(zone["oh"]), int(zone["om"] or 0)
    if hours > 14 or minutes >= 60:
        raise NoticeParseError(f"not a UTC offset: {zone.group(0)!r}")
    sign = 1 if zone["sign"] == "+" else -1
    return sign * pd.Timedelta(hours=hours, minutes=minutes)


def _stamps(text: str, start: int, end: int) -> list[tuple[int, pd.Timestamp]]:
    """(position, UTC time) of every zoned date-time in ``text[start:end]``.

    A date-time counts only with a zone: its own ("09:00 (UTC)", "16:00 (UTC+8)" -> 08:00 UTC)
    or the one closing a run of date-times joined by "and" / "," ("04:00 and 04:30 (UTC)").
    """

    found: list[tuple[int, pd.Timestamp]] = []
    run: list[re.Match] = []
    for match in _DATETIME.finditer(text, start, end):
        if run and not _JOINER.fullmatch(text, run[-1].end(), match.start()):
            run = []  # an unzoned date-time not joined to a zoned one: not a settlement time
        run.append(match)
        zone = _ZONE.match(text, match.end())
        if zone:
            offset = _offset(zone)
            found.extend((item.start(), (_local(item) - offset).as_unit("us")) for item in run)
            run = []
    return found


def _sentence_start(text: str, position: int) -> int:
    boundary = max(text.rfind(". ", 0, position), text.rfind("! ", 0, position))
    start = 0 if boundary < 0 else boundary + 2
    for match in _LIST_BREAK.finditer(text, start, position):
        start = match.end()
    return start


_SUBJECT = re.compile(r"\bBinance\b")
_TIME_PREFIX = re.compile(
    r"\s*(?:(?:At|From|Starting from|On)\s+)?(?:[^,]{0,40}?\(\s*UTC\s*\)|[^,]{0,40}?UTC)?\s*,?\s*"
)


def _clause_start(text: str, sentence_start: int, anchor: int) -> int:
    """Where the clause of ``anchor`` starts: its own "Binance <product> will ..." subject (a
    sentence may join "Binance Margin will ..." and "Binance Futures will ..."), keeping a leading
    time ("At <time> (UTC), Binance Futures will ...")."""

    subjects = list(_SUBJECT.finditer(text, sentence_start, anchor))
    if not subjects:
        return sentence_start
    subject = subjects[-1].start()
    if _TIME_PREFIX.fullmatch(text, sentence_start, subject):
        return sentence_start
    return subject


def _sentence_end(text: str, position: int) -> int:
    match = _SENTENCE_END.search(text, position)
    return match.start() if match else len(text)


def _title_tokens(title: str) -> list[str]:
    """Tokens of a "Binance Will Delist A, B and C on <date>" title (tickers in parentheses win:
    "Delist Insolar (INS) on ...")."""

    match = _TITLE_TOKENS.match(title)
    if not match:
        return []
    listed = match["tokens"]
    tickers = [
        match.group(1)
        for match in re.finditer(rf"\(({_ITEM})\)", listed)
        if _valid_named_token(match.group(1))
    ]
    if tickers:
        return tickers
    parts = re.split(r",|&|\band\b", listed)
    return [
        part.strip()
        for part in parts
        if re.fullmatch(_ITEM, part.strip()) and _valid_named_token(part.strip())
    ]


def _kind(title: str) -> NoticeKind:
    if re.search(r"delist", title, re.I):
        return "delist"
    if _SWAP_TITLE.search(title):
        return "swap"
    if _DELIST_TITLE.search(title):
        return "delist"
    return "settlement"


def _valid_named_token(token: str) -> bool:
    try:
        validate_token(token)
        return True
    except ValueError:
        return False


def _valid_contract(symbol: str) -> bool:
    try:
        validate_contract_symbol(symbol)
        return True
    except ValueError:
        return False


def _token_boundary(text: str, start: int, end: int) -> bool:
    # Python's Unicode \w excludes combining marks and format controls. Do not accept a
    # truncated spelling immediately beside either; exact NFC identity must remain intact.
    neighbors = (text[start - 1] if start else "", text[end] if end < len(text) else "")
    return all(
        not char or unicodedata.category(char)[0] not in "M" and unicodedata.category(char) != "Cf"
        for char in neighbors
    )


def _explicit_symbols(text: str, start: int, end: int) -> list[tuple[int, str]]:
    return [
        (match.start(), match.group(1))
        for match in _SYMBOL.finditer(text, start, end)
        if _valid_contract(match.group(1))
        and _token_boundary(text, match.start(), match.end())
        and not _NOT_PERPETUAL.match(text, match.end())
    ]


def has_contract_symbol(text: str) -> bool:
    """Whether a title names an exact safe USDT contract, including a Unicode base."""

    return bool(_explicit_symbols(text, 0, len(text)))


def _perpetual_symbols(text: str, start: int, end: int) -> list[tuple[int, str]]:
    """(position, symbol) of every USDT perpetual named in ``text[start:end]``, in text order.

    Explicit symbols (``XUSDT``; not ``XUSDT_240628`` or quarterly ones), bare tokens of a
    USDT-margined enumeration (``AKRO`` in "the AKRO USDT-Margined Contract" -> ``AKROUSDT``) and
    slash-written contracts (``BTT/USDT futures contract`` -> ``BTTUSDT``).
    """

    found = dict(_explicit_symbols(text, start, end))
    for pattern in _ENUMERATIONS:
        for match in pattern.finditer(text, start, end):
            for item in re.finditer(_ITEM, match["items"]):
                token = item.group(0)
                position = match.start("items") + item.start()
                if not _valid_named_token(token) or not _token_boundary(
                    text, position, position + len(token)
                ):
                    continue
                if position in found or token in ("USDT", "AND"):
                    continue
                if _valid_contract(token):
                    found[position] = token
                elif not token.endswith(_NOT_USDT_SUFFIX):
                    symbol = f"{token}USDT"
                    if _valid_contract(symbol):
                        found[position] = symbol
    for match in _SLASH_CONTRACTS.finditer(text, start, end):
        for item in re.finditer(rf"({_WORD_TOKEN})/\s?USDT", match["items"]):
            position = match.start("items") + item.start()
            symbol = f"{item.group(1)}USDT"
            if _valid_contract(symbol) and _token_boundary(text, position, position + len(item[0])):
                found.setdefault(position, symbol)
    return sorted(found.items())


def _clause_schedule(
    text: str, start: int, end: int, referents: Callable[[str, int], list[str]]
) -> list[tuple[str, pd.Timestamp | None]]:
    """(symbol, settlement) pairs of one Futures settlement sentence; ``None`` = no time given.

    A sentence with a settlement time must name the contracts it settles (explicitly, or as "the
    aforementioned contract(s)/token(s)") unless it is about other margins or quarterly
    contracts; one that names none raises, so an unrecognised wording is never dropped silently.
    """

    clause = text[start:end]
    stamps = _stamps(text, start, end)
    symbols = _perpetual_symbols(text, start, end)
    if not symbols:
        if not stamps or _OTHER_MARGIN.search(clause) or _QUARTERLY.search(clause):
            return []
        reference = _AFOREMENTIONED.search(text, start, end)
        named = referents(text[reference.start() : end], start) if reference else []
        if not named:
            raise NoticeParseError(
                f"a Futures settlement with a time names no contract: {clause[:300]!r}"
            )
        return [(symbol, stamps[0][1]) for symbol in named]
    if not stamps:
        return [(symbol, None) for _, symbol in symbols]
    # "on the A and B contracts at t1 and t2 respectively": every contract named takes its time,
    # including other margins ("FTTUSDT and FTTBUSD ... at t1 and t2"); the USDT ones are kept.
    if re.search(r"\brespectively\b", clause):
        others = [(m.start(), None) for m in _OTHER_CONTRACT.finditer(text, start, end)]
        contracts = sorted([*symbols, *others], key=lambda item: item[0])
        if len(contracts) != len(stamps) or contracts[-1][0] > stamps[0][0]:
            raise NoticeParseError(
                f"'respectively' pairs {len(contracts)} contracts with {len(stamps)} times: "
                f"{clause[:300]!r}"
            )
        return [
            (symbol, stamp)
            for (_, symbol), (_, stamp) in zip(contracts, stamps, strict=True)
            if symbol is not None
        ]
    schedule: list[tuple[str, pd.Timestamp | None]] = []
    if symbols[0][0] < stamps[0][0]:  # inline: "... on XUSDT and YUSDT ... at <time>"
        for position, symbol in symbols:
            later = [stamp for at, stamp in stamps if at > position]
            if not later:
                raise NoticeParseError(
                    f"{symbol} follows the last settlement time in an inline clause: "
                    f"{clause[:300]!r}"
                )
            schedule.append((symbol, later[0]))
    else:  # list: "<time>: USDⓈ-M XUSDT, YUSDT ... <time>: ..."
        for position, symbol in symbols:
            earlier = [stamp for at, stamp in stamps if at < position]
            schedule.append((symbol, earlier[-1]))
    return schedule


def _prior_futures_referents(text: str, before: int) -> list[str]:
    """The nearest preceding explicit Futures contract sentence, excluding notes and products.

    An opening restriction can introduce the contracts settled in the next sentence. Later
    references elsewhere in a token-swap announcement are not antecedents of that sentence.
    """
    previous = _perpetual_symbols(text, 0, before)
    seen = set()
    for position, _ in reversed(previous):
        start = _sentence_start(text, position)
        if start in seen:
            continue
        seen.add(start)
        end = min(before, _sentence_end(text, position))
        sentence = text[start:end]
        if (
            _EDITORIAL.search(sentence)
            or _LINKS.search(sentence)
            or _OTHER_PRODUCT.search(sentence)
            or not _FUTURES.search(sentence)
        ):
            continue
        return sorted({symbol for _, symbol in _perpetual_symbols(text, start, end)})
    return []


def _unaffected_contracts(text: str) -> set[str]:
    names = set()
    for match in _UNAFFECTED_TRADING.finditer(text):
        if _FUTURES.search(match.group()) and not _OTHER_PRODUCT.search(match.group()):
            names.update(
                symbol
                for _, symbol in _perpetual_symbols(
                    text, match.start("contracts"), match.end("contracts")
                )
            )
    return names


def announcement_time(article: Mapping, release_ms: int | None = None) -> pd.Timestamp:
    """When an article became public: the later of its ``publishDate`` (detail), any
    ``releaseDate`` it carries, and the listing's first-seen ``release_ms`` (R-ANNOUNCED-AT)."""

    times = [
        int(value)
        for value in (article.get("publishDate"), article.get("releaseDate"), release_ms)
        if value is not None
    ]
    if not times:
        raise NoticeParseError(f"{article.get('code')}: article has no publish time")
    return _utc_ms(max(times))


def parse_article(raw: Mapping, *, release_ms: int | None = None) -> list[ParsedNotice]:
    """Every USDⓈ-M USDT perpetual a CMS article schedules for settlement, with its time.

    ``raw`` is the detail envelope and ``release_ms`` the ``releaseDate`` its listing showed
    first (``announced_at`` is the later of that and the article's ``publishDate``; without it,
    the ``publishDate``). The parse reads only Futures settlement sentences: those whose subject
    is Binance Futures (not Margin, bots, Earn, spot ...) and that announce closing all positions,
    an automatic settlement, a delisting or a termination. Two schedule layouts exist: inline
    ("... on the XUSDT and YUSDT Perpetual Contracts at <time> (UTC)") and list ("as below: <time>
    (UTC): USDⓈ-M XUSDT, YUSDT ... <time> (UTC): ..."). A clause that only refers to "the contracts
    of the aforementioned token(s)" takes the tokens from a "Delist A, B on <date>" title
    (<TOKEN>USDT; a multiplier-prefixed contract such as 1000XUSDT is not inferred). A settlement
    at or before the announcement is refused unless the article reports a completed event.
    Returns ``[]`` for articles without a Futures settlement; raises :class:`NoticeParseError`
    when one is present but ambiguous.
    """

    if not isinstance(raw, Mapping) or raw.get("success") is not True:
        raise NoticeParseError("not a successful CMS detail envelope")
    article = raw.get("data")
    if not isinstance(article, Mapping):
        raise NoticeParseError("the envelope holds no article")
    code = check_code(str(article.get("code")))
    title = " ".join(str(article.get("title", "")).split())
    announced = announcement_time(article, release_ms)
    text = article_text(article)

    article_symbols = sorted({symbol for _, symbol in _perpetual_symbols(text, 0, len(text))})
    title_symbols = sorted({symbol for _, symbol in _perpetual_symbols(title, 0, len(title))})
    token_symbols = [f"{token}USDT" for token in _title_tokens(title)]

    def referents(reference: str, before: int) -> list[str]:
        # "contracts of the aforementioned token(s)" -> the title's token list; "the
        # aforementioned contract(s)" -> the nearest earlier explicit Futures sentence.
        if "token" in reference[:40]:
            return token_symbols or title_symbols or article_symbols
        return (
            _prior_futures_referents(text, before)
            or title_symbols
            or article_symbols
            or token_symbols
        )

    completed = bool(_COMPLETED.search(title))
    schedule: dict[str, set[pd.Timestamp | None]] = {}
    postponed: set[str] = set()
    seen_spans: set[tuple[int, int]] = set()
    for anchor in _ANCHOR.finditer(text):
        sentence = _sentence_start(text, anchor.start())
        start = _clause_start(text, sentence, anchor.start())
        end = _sentence_end(text, anchor.end())
        if (start, end) in seen_spans:
            continue
        seen_spans.add((start, end))
        subject = text[start : anchor.start()]
        if _ADVICE.search(subject) or _OTHER_PRODUCT.search(subject):
            continue
        if _EDITORIAL.search(text[sentence:end]) or _LINKS.search(text, sentence, anchor.start()):
            continue
        if not (_FUTURES.search(subject) or _FUTURES.search(text, anchor.end(), end)):
            continue
        if _CANCELLATION.search(subject):
            cancelled = sorted({symbol for _, symbol in _perpetual_symbols(text, start, end)})
            if cancelled:
                raise NoticeParseError(
                    f"{code}: a cancelled delisting of {cancelled} needs adjudication: "
                    f"{text[start:end][:300]!r}"
                )
            continue
        for symbol, settlement in _clause_schedule(text, start, end, referents):
            if settlement is None and _POSTPONED.search(text, start, end):
                postponed.add(symbol)
            if settlement is not None and settlement <= announced:
                if completed:
                    continue
                raise NoticeParseError(
                    f"{code}: settlement {settlement} of {symbol} is not after the announcement "
                    f"{announced}"
                )
            schedule.setdefault(symbol, set()).add(settlement)

    resolved: dict[str, pd.Timestamp | None] = {}
    for symbol, times in schedule.items():
        timed = times - {None}
        if len(timed) > 1:
            raise NoticeParseError(
                f"{code}: several settlement times for {symbol}: {sorted(timed)}"
            )
        if timed:
            resolved[symbol] = next(iter(timed))
        elif symbol in postponed:
            resolved[symbol] = None  # pending without a date ("postponed until further notice")
        else:
            raise NoticeParseError(f"{code}: {symbol} is to be settled but no time is given")
    if conflict := set(resolved) & _unaffected_contracts(text):
        raise NoticeParseError(
            f"{code}: explicitly unaffected Futures trading conflicts with settlement of "
            f"{sorted(conflict)}; adjudication is required"
        )
    kind = _kind(title)
    url = article_url(code)
    return [
        ParsedNotice(code, symbol, kind, announced, settlement, title, url)
        for symbol, settlement in sorted(resolved.items())
    ]


def was_amended(raw: Mapping) -> bool:
    """Whether the article says it was edited after publication (its text may then hold
    information that was not public at ``announced_at``)."""

    article = raw.get("data") if isinstance(raw, Mapping) else None
    return isinstance(article, Mapping) and bool(_AMENDED.search(article_text(article)))


def review_reasons(raw: Mapping, listing: Mapping | None) -> list[str]:
    """Why a parsed article needs a human look: edited after publication (its text says so, or
    ``lastUpdateTime`` is after ``publishDate``), or no listing record to date it."""

    article = raw.get("data", {}) if isinstance(raw, Mapping) else {}
    reasons = []
    if was_amended(raw):
        reasons.append("its text says it was edited after publication")
    published, updated = article.get("publishDate"), article.get("lastUpdateTime")
    if published and updated and int(updated) > int(published):
        reasons.append(
            f"lastUpdateTime {_utc_ms(updated).isoformat()} is after publishDate "
            f"{_utc_ms(published).isoformat()}"
        )
    if listing is None:
        reasons.append("no listing record: announced_at is the publishDate")
    return reasons


# --- canonical frame -----------------------------------------------------------------------------

NOTICE_SOURCE = "cms"


def notices_frame(
    parsed: Iterable[ParsedNotice], shas: Mapping[str, str], *, source: str = NOTICE_SOURCE
) -> pd.DataFrame:
    """The canonical ``notices`` dataset (``datasets.SPECS["notices"]``) for parsed notices.

    ``notice_id`` is the CMS article code (ruling R-ID) and ``raw_sha256`` the archived article's
    sha256 from ``shas``; ``settlement_at`` is NaT for a delisting postponed without a date.
    """

    spec = datasets.SPECS["notices"]
    rows = [
        {
            "notice_id": notice.code,
            "symbol": notice.symbol,
            "kind": notice.kind,
            "announced_at": notice.announced_at,
            "settlement_at": notice.settlement_at,
            "source": source,
            "title": notice.title,
            "url": notice.url,
            "raw_sha256": shas[notice.code],
        }
        for notice in parsed
    ]
    columns = [column for column, _ in spec.columns]
    frame = pd.DataFrame(rows, columns=columns)
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(datasets.TIMESTAMP)
        else:
            frame[column] = frame[column].astype("str")
    frame = frame.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
    return datasets.validate_frame("notices", frame)


@dataclasses.dataclass(frozen=True)
class ParseReport:
    frame: pd.DataFrame  # canonical notices
    failures: tuple[dict, ...]  # {"code", "title", "error"}: Futures notices that did not parse
    review: tuple[dict, ...]  # {"code", "title", "symbols", "reasons"}: parsed, check by hand


def parse_archive(archive: NoticeArchive, codes: Iterable[str] | None = None) -> ParseReport:
    """Parse every archived article (or ``codes``) into the canonical notices frame, dating each
    with its listing record (R-ANNOUNCED-AT) and flagging what needs a human look."""

    listings = archive.listings()
    parsed: list[ParsedNotice] = []
    failures: list[dict] = []
    review: list[dict] = []
    for code in sorted(codes) if codes is not None else archive.codes():
        raw = archive.get(code)
        listing = listings.get(code)
        title = raw.get("data", {}).get("title", "") if isinstance(raw, Mapping) else ""
        try:
            found = parse_article(raw, release_ms=listing["release_ms"] if listing else None)
        except NoticeParseError as error:
            failures.append({"code": code, "title": title, "error": str(error)})
            continue
        if found and (reasons := review_reasons(raw, listing)):
            symbols = sorted(notice.symbol for notice in found)
            review.append({"code": code, "title": title, "symbols": symbols, "reasons": reasons})
        parsed.extend(found)
    shas = {notice.code: archive.sha256(notice.code) for notice in parsed}
    return ParseReport(notices_frame(parsed, shas), tuple(failures), tuple(review))


# --- CUP-50 adoption -----------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class AdoptReport:
    adopted: tuple[str, ...]  # codes newly archived from the CUP-50 copy
    already: tuple[str, ...]  # codes archived before, with an identical parse
    rejected: tuple[tuple[str, str], ...]  # (file name, reason)


def _cup50_receipts(raw_dir: Path) -> tuple[dict[str, set[str]], dict[str, dict[str, set]]]:
    """CUP-50's own receipts: file -> recorded sha256s, and code -> {symbol: {(announced,
    settled)}}.

    Two layouts exist: ``<dir>/manifest-v1.json`` (final lifecycle: ``files`` + ``notices`` with
    ``article_code``) and ``<dir>/../lifecycle*.json`` beside a paper ``notices`` directory
    (``raw_sha256`` + ``notices`` with ``source_url``).
    """

    documents = [raw_dir / "manifest-v1.json", *sorted(raw_dir.parent.glob("lifecycle*.json"))]
    shas: dict[str, set[str]] = {}
    recorded: dict[str, dict[str, set]] = {}
    for path in documents:
        if not path.is_file() or path.is_symlink():
            continue
        body = json.loads(path.read_bytes())
        if path.name == "manifest-v1.json":
            pairs = [(item["file"], item["sha256"]) for item in body.get("files", [])]
        elif raw_dir.name == "notices":
            pairs = list(body.get("raw_sha256", {}).items())
        else:
            continue
        for name, sha in pairs:
            shas.setdefault(name, set()).add(sha)
        for item in body.get("notices", []):
            code = item.get("article_code") or str(item.get("source_url", "")).rsplit("/", 1)[-1]
            when = (pd.Timestamp(item["announced_at"]), pd.Timestamp(item["settlement_time"]))
            recorded.setdefault(code, {}).setdefault(item["symbol"], set()).add(when)
    return shas, recorded


def adopt_cup50(raw_dir: Path, archive: NoticeArchive) -> AdoptReport:
    """Archive CUP-50's raw CMS articles from ``raw_dir``, but only those that are provably the
    article CUP-50 used and that V9 reads the same way.

    A file is adopted when (1) its bytes hash to the sha256 CUP-50's own receipt recorded for it,
    (2) it is a successful detail envelope for the code in its name, (3) V9's ``parse_article``
    reproduces every (symbol, announced_at, settlement) CUP-50 recorded from it, and (4) if the
    archive already holds the code, both copies parse identically. CUP-50 recorded only the
    symbols its universe needed, so V9 may find more symbols in an article, never different ones.
    The comparison dates articles by ``publishDate``, as CUP-50 did (R-ANNOUNCED-AT applies when
    the archive is parsed).
    """

    shas, recorded = _cup50_receipts(Path(raw_dir))
    adopted: list[str] = []
    already: list[str] = []
    rejected: list[tuple[str, str]] = []
    for path in sorted(Path(raw_dir).glob("*.json")):
        code = path.stem
        if not _CODE.fullmatch(code) or path.name == "manifest-v1.json":
            continue
        if path.is_symlink():
            rejected.append((path.name, "symlink"))
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        receipts = shas.get(path.name)
        if not receipts:
            rejected.append((path.name, "no CUP-50 receipt records this file"))
            continue
        if receipts != {digest}:
            rejected.append((path.name, "sha256 differs from the CUP-50 receipt"))
            continue
        try:
            raw = json.loads(data)
            if not isinstance(raw, dict):
                raise NoticeParseError("not a JSON object")
            _check_envelope(raw, code, path.name)
            ours = parse_article(raw)
        except (ValueError, CrawlError) as error:
            rejected.append((path.name, f"unreadable: {error}"))
            continue
        got = {notice.symbol: (notice.announced_at, notice.settlement_at) for notice in ours}
        differs = sorted(
            symbol for symbol, whens in recorded.get(code, {}).items() if whens != {got.get(symbol)}
        )
        if differs:
            rejected.append((path.name, f"re-parse differs from CUP-50 for {differs}"))
            continue
        if code in archive:
            if archive.sha256(code) == hashlib.sha256(canonical_bytes(raw)).hexdigest():
                already.append(code)
            elif parse_article(archive.get(code)) == ours:
                already.append(code)  # different bytes (edited), identical reading: keep ours
            else:
                rejected.append((path.name, "re-parse differs from the archived copy"))
            continue
        archive.put(code, raw, source=f"cup50:{path}", source_sha256=digest)
        adopted.append(code)
    return AdoptReport(tuple(adopted), tuple(already), tuple(rejected))
