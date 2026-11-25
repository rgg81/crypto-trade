"""A synthetic Binance for Task 35's tests (the live append and the delisting watch).

``Market`` is a deterministic market: 1h klines, funding every 8 hours (``hh:00:00.005``), 5-minute
open-interest readings, exchangeInfo, the BTCUSDT price ticker and the CMS announcements. It serves
them through ``httpx.MockTransport`` as the local proxy (``proxy_client``) and as bapi
(``cms_client``), with Binance's conventions: klines up to the bar open at ``now`` (the client drops
it), openInterestHist stamped at period ends, ``-1121`` with HTTP 400 for an unknown symbol.

``build_generation`` freezes a generation of the same numbers through ``BASE_END``: canonical bars,
funding, OI buckets (the archive's labels: period starts), contracts from exchangeInfo, and the
membership ``universe.build_membership`` computes, so a forward store seeded from it continues the
market seamlessly and its from-scratch universe agrees.

The subprocess tests import this module from a bootstrap that installs ``Market.handler`` as every
``httpx.Client``'s transport (``bootstrap_code``), configured by a JSON file.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import math
import os
import shutil
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.acquire import notices as cms
from crypto_trade.tournament.v8.acquire.proxy import ProxyClient
from crypto_trade.tournament.v8.bars import aggregate_8h
from crypto_trade.tournament.v8.classification import contracts_frame
from crypto_trade.tournament.v8.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v8.lifecycle import canonical_notices
from crypto_trade.tournament.v8.open_interest import aggregate_1h
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.snapshot import EXTRA_TABLES, build_generation
from crypto_trade.tournament.v8.universe import build_membership
from crypto_trade.tournament.v8.windows import mondays

START = pd.Timestamp("2025-12-29", tz="UTC").as_unit("us")  # a Monday
BASE_END = pd.Timestamp("2026-06-15", tz="UTC").as_unit("us")  # a Monday: the generation's end
SYMBOLS = ("BTCUSDT", "ETHUSDT", "AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "EEEUSDT")
NEW_LISTING = "NEWUSDT"  # onboards after the generation's end
HIDDEN = "HIDUSDT"  # trades, but no exchangeInfo entry (an unreviewed symbol) when hidden
NEW_ONBOARD = BASE_END + pd.Timedelta(hours=30)
PLACEHOLDER_MS = POLICY.lifecycle.perpetual_delivery_placeholder_ms
HOUR = pd.Timedelta(hours=1)
FIVE = pd.Timedelta(minutes=5)
_EPOCH = pd.Timestamp("1970-01-01", tz="UTC")


def ms(stamp: pd.Timestamp) -> int:
    return int((stamp - _EPOCH) // pd.Timedelta(milliseconds=1))


def stamp_of(value: int) -> pd.Timestamp:
    return pd.Timestamp(int(value) * 1000, unit="us", tz="UTC")


def _index(symbol: str) -> int:
    return (*SYMBOLS, NEW_LISTING, HIDDEN).index(symbol)


# --------------------------------------------------------------------------------------------------
# the numbers


def price(symbol: str, at: pd.Timestamp) -> float:
    """A smooth, positive price path per symbol (rounded, so its decimal string is exact)."""

    return _price(symbol, (at - START) / HOUR)


@functools.cache
def _price(symbol: str, hours: float) -> float:
    k = _index(symbol)
    level = (60_000.0, 3_000.0, 12.0, 4.0, 0.9, 25.0, 0.05, 2.0, 7.0)[k]
    return round(level * math.exp(0.03 * math.sin(hours / (9.0 + k)) + 0.00002 * hours), 6)


def bar_values(symbol: str, at: pd.Timestamp) -> dict[str, float | int]:
    """The 1h bar of ``symbol`` opening at ``at`` (quote volumes rank BTC, ETH, then the alts)."""

    k = _index(symbol)
    hours = (at - START) / HOUR
    o, c = price(symbol, at), price(symbol, at + HOUR)
    scale = (9e8, 4e8, 9e7, 7e7, 5e7, 3e7, 2e7, 6e7, 4e7)[k]
    quote = round(scale * (1.2 + math.sin(hours / 5.0 + k)), 2)
    volume = round(quote / ((o + c) / 2.0), 6)
    return {
        "open": o,
        "high": round(max(o, c) * 1.002, 6),
        "low": round(min(o, c) * 0.998, 6),
        "close": c,
        "volume": volume,
        "quote_volume": quote,
        "trades": int(1_000 + 400 * (1 + math.sin(hours / 3.0 + k))),
        "taker_buy_volume": round(volume * 0.5, 6),
        "taker_buy_quote_volume": round(quote * 0.5, 2),
    }


def funding_rate(symbol: str, at: pd.Timestamp) -> float:
    k = _index(symbol)
    return round(0.0001 * (1.0 + math.sin((at - START) / HOUR / 17.0 + k)), 8)


def oi_reading(symbol: str, at: pd.Timestamp) -> tuple[float, float]:
    """The open interest read at ``at`` (a 5-minute period's end): contracts and USDT value."""

    return _oi(symbol, (at - START) / FIVE, (at.floor("h") - START) / HOUR)


def _oi(symbol: str, slots: float, hours: float) -> tuple[float, float]:
    k = _index(symbol)
    contracts = round(1e6 * (1.0 + 0.1 * math.sin(slots / 37.0 + k)), 4)
    return contracts, round(contracts * _price(symbol, hours), 4)


# --------------------------------------------------------------------------------------------------
# the market


@dataclasses.dataclass
class Market:
    """The synthetic Binance. ``now`` is the server's clock; every other field shapes answers."""

    now: pd.Timestamp = BASE_END + pd.Timedelta(hours=1, minutes=5)
    listed: dict[str, pd.Timestamp] = dataclasses.field(
        default_factory=lambda: {**{s: START for s in SYMBOLS}, NEW_LISTING: NEW_ONBOARD}
    )
    delisted: set[str] = dataclasses.field(default_factory=set)  # answer -1121
    status: dict[str, str] = dataclasses.field(default_factory=dict)
    delivery: dict[str, int] = dataclasses.field(default_factory=dict)  # ms
    revised: dict[tuple[str, int], dict[str, float]] = dataclasses.field(default_factory=dict)
    halted: set[tuple[str, int]] = dataclasses.field(default_factory=set)  # (symbol, open ms)
    server_lag: pd.Timedelta = pd.Timedelta(seconds=1)  # exchangeInfo serverTime behind now
    ticker_lag: pd.Timedelta = pd.Timedelta(seconds=1)  # ticker time behind now
    forbidden: set[str] = dataclasses.field(default_factory=set)  # paths answering 403
    articles: dict[int, list[dict[str, Any]]] = dataclasses.field(default_factory=dict)
    details: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    cms_forbidden: bool = False
    rates: dict[tuple[str, int], float] = dataclasses.field(default_factory=dict)  # revised
    unfunded: set[str] = dataclasses.field(default_factory=set)  # no settlements (a halt)
    # settlements published this long before a listing's first bar (Binance's placeholders)
    prelaunch: dict[str, pd.Timedelta] = dataclasses.field(default_factory=dict)
    custom: dict[str, tuple[int, Any]] = dataclasses.field(default_factory=dict)  # path -> answer
    unreachable: bool = False
    hidden: set[str] = dataclasses.field(default_factory=set)  # served, but not in exchangeInfo
    ticker_extra: set[str] = dataclasses.field(default_factory=set)  # quoted, not TRADING
    ticker_missing: set[str] = dataclasses.field(default_factory=set)  # TRADING, not quoted
    # exchangeInfo entries served as they are, beside the listed contracts (TradFi, USDC, ...)
    products: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    extra_funding: list[tuple[str, pd.Timestamp, float]] = dataclasses.field(default_factory=list)
    oi_revised: dict[tuple[str, int], tuple[float, float]] = dataclasses.field(default_factory=dict)
    cms_429: int = 0  # the next CMS requests answer 429
    cms_unserved: set[str] = dataclasses.field(default_factory=set)  # details answer success=false
    requests: list[httpx.Request] = dataclasses.field(default_factory=list)

    # -- the proxy ---------------------------------------------------------------------------------

    def proxy_client(self, **kwargs: Any) -> ProxyClient:
        client = ProxyClient(transport=httpx.MockTransport(self.handler), pace_seconds=0, **kwargs)
        client._sleep = lambda seconds: None
        client._wall_now = lambda: self.now
        return client

    def cms_client(self) -> httpx.Client:
        return cms.make_client(transport=httpx.MockTransport(self.handler))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = request.url
        if url.host == "www.binance.com":
            return self._cms(request)
        assert (url.host, url.port) == ("127.0.0.1", 8000), url
        path = url.path
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        if path in self.forbidden:
            return httpx.Response(403, text="<html>403 Forbidden</html>")
        if path in self.custom:
            status, body = self.custom[path]
            return httpx.Response(status, json=body)
        query = url.params
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=self.exchange_info())
        if path == "/fapi/v1/ticker/price":
            return httpx.Response(200, json=self.ticker(query.get("symbol")))
        symbol = query.get("symbol")
        if symbol is not None and (symbol in self.delisted or symbol not in self.listed):
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        if path == "/fapi/v1/klines":
            assert int(query["limit"]) <= 1000
            return httpx.Response(200, json=self.klines(symbol, query))
        if path == "/fapi/v1/fundingRate":
            return httpx.Response(200, json=self.funding(symbol, query))
        if path == "/futures/data/openInterestHist":
            return httpx.Response(200, json=self.open_interest(symbol, query))
        return httpx.Response(404, json={"code": -1, "msg": f"no route {path}"})

    def status_of(self, symbol: str) -> str:
        onboard = self.listed[symbol]
        return self.status.get(symbol, "TRADING" if onboard <= self.now else "PENDING_TRADING")

    def ticker(self, symbol: str | None) -> Any:
        """``ticker/price``: every TRADING symbol (plus ``ticker_extra``, minus ``ticker_missing``)
        at ``now - ticker_lag``."""

        time_ms = ms(self.now - self.ticker_lag)
        names = {s for s in self.listed if self.status_of(s) == "TRADING" and s not in self.hidden}
        names = (names | self.ticker_extra) - self.ticker_missing
        rows = [{"symbol": s, "price": "1.5", "time": time_ms} for s in sorted(names)]
        if symbol is not None:
            return next(row for row in rows if row["symbol"] == symbol)
        return rows

    def exchange_info(self) -> dict[str, Any]:
        symbols = []
        for symbol, onboard in sorted(self.listed.items()):
            if symbol in self.hidden:
                continue
            symbols.append(
                {
                    "symbol": symbol,
                    "pair": symbol,
                    "contractType": "PERPETUAL",
                    "status": self.status_of(symbol),
                    "baseAsset": symbol[:-4],
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "underlyingType": "COIN",
                    "underlyingSubType": [],
                    "onboardDate": ms(onboard),
                    "deliveryDate": self.delivery.get(symbol, PLACEHOLDER_MS),
                }
            )
        symbols.extend(dict(entry) for _, entry in sorted(self.products.items()))
        return {"serverTime": ms(self.now - self.server_lag), "symbols": symbols}

    def bar_row(self, symbol: str, at: pd.Timestamp) -> list[Any]:
        values = dict(bar_values(symbol, at))
        values.update(self.revised.get((symbol, ms(at)), {}))
        return [
            ms(at),
            repr(float(values["open"])),
            repr(float(values["high"])),
            repr(float(values["low"])),
            repr(float(values["close"])),
            repr(float(values["volume"])),
            ms(at + HOUR) - 1,
            repr(float(values["quote_volume"])),
            int(values["trades"]),
            repr(float(values["taker_buy_volume"])),
            repr(float(values["taker_buy_quote_volume"])),
            "0",
        ]

    def klines(self, symbol: str, query: Mapping[str, str]) -> list[list[Any]]:
        assert query["interval"] == "1h"
        lo, hi = stamp_of(int(query["startTime"])), stamp_of(int(query["endTime"]))
        first = max(lo.ceil("h"), self.listed[symbol])
        rows = []
        at = first
        while at <= hi and at <= self.now and len(rows) < int(query["limit"]):
            if (symbol, ms(at)) not in self.halted:
                rows.append(self.bar_row(symbol, at))
            at += HOUR
        return rows

    def funding_events(self, symbol: str, lo: pd.Timestamp, hi: pd.Timestamp) -> list[dict]:
        """Every settlement of ``symbol`` in ``[lo, hi]`` that has happened by ``now``."""

        out = []
        first = self.listed[symbol] - self.prelaunch.get(symbol, pd.Timedelta(0))
        at = max(lo.floor("8h"), first.ceil("8h"))
        while at <= hi:
            event = at + pd.Timedelta(milliseconds=5)
            live = symbol not in self.delisted and symbol not in self.unfunded
            if lo <= event <= hi and event <= self.now and live:
                rate = self.rates.get((symbol, ms(at)), funding_rate(symbol, at))
                out.append(
                    {
                        "symbol": symbol,
                        "fundingTime": ms(event),
                        "fundingRate": repr(rate),
                        "markPrice": repr(price(symbol, at)),
                    }
                )
            at += pd.Timedelta(hours=8)
        return out

    def funding(self, symbol: str | None, query: Mapping[str, str]) -> list[dict]:
        lo, hi = stamp_of(int(query["startTime"])), stamp_of(int(query["endTime"]))
        names = [symbol] if symbol else sorted(self.listed)
        rows = [row for name in names for row in self.funding_events(name, lo, hi)]
        for name, at, rate in self.extra_funding:
            if name in names and lo <= at <= hi and at <= self.now:
                rows.append(
                    {
                        "symbol": name,
                        "fundingTime": ms(at),
                        "fundingRate": repr(rate),
                        "markPrice": repr(price(name, at.floor("h"))),
                    }
                )
        rows.sort(key=lambda row: (row["fundingTime"], row["symbol"]))
        return rows[: int(query["limit"])]

    def open_interest(self, symbol: str, query: Mapping[str, str]) -> list[dict]:
        assert query["period"] == "5m"
        lo, hi = stamp_of(int(query["startTime"])), stamp_of(int(query["endTime"]))
        at = max(lo.ceil("5min"), self.listed[symbol] + FIVE)
        rows = []
        while at <= hi and at <= self.now and len(rows) < int(query["limit"]):
            contracts, value = self.oi_revised.get((symbol, ms(at)), oi_reading(symbol, at))
            rows.append(
                {
                    "symbol": symbol,
                    "sumOpenInterest": f"{contracts:.8f}",
                    "sumOpenInterestValue": f"{value:.8f}",
                    "timestamp": ms(at),
                }
            )
            at += FIVE
        return rows

    # -- the CMS -----------------------------------------------------------------------------------

    def publish(self, catalog: int, envelope: dict[str, Any], *, release_ms: int) -> None:
        """Put an article on page 1 of ``catalog`` (newest first) and serve its detail."""

        article = envelope["data"]
        self.details[article["code"]] = envelope
        listing = {"code": article["code"], "title": article["title"], "releaseDate": release_ms}
        self.articles.setdefault(catalog, []).insert(0, listing)

    def _cms(self, request: httpx.Request) -> httpx.Response:
        if self.cms_forbidden:
            return httpx.Response(403, text="forbidden")
        if self.cms_429 > 0:
            self.cms_429 -= 1
            return httpx.Response(429, headers={"Retry-After": "0"})
        query = request.url.params
        if request.url.path.endswith("/article/list/query"):
            catalog = int(query["catalogId"])
            articles = self.articles.get(catalog, [])
            size, page = int(query["pageSize"]), int(query["pageNo"])
            chunk = articles[(page - 1) * size : page * size]
            body = {
                "success": True,
                "data": {
                    "catalogs": [{"catalogId": catalog, "articles": chunk, "total": len(articles)}]
                },
            }
            return httpx.Response(200, json=body)
        if request.url.path.endswith("/article/detail/query"):
            envelope = self.details.get(query["articleCode"])
            if envelope is None or query["articleCode"] in self.cms_unserved:
                return httpx.Response(200, json={"success": False, "data": None})
            return httpx.Response(200, json=envelope)
        return httpx.Response(404)


def forge_checkpoint(log: Path) -> None:
    """Rewrite the notices log's checkpoint to cover the log as it is now -- what anyone who can
    write the log can do (re-review 2, Q1)."""

    data = log.read_bytes()
    lines = data.splitlines()
    path = log.with_name(f"{log.name}.verified.json")
    mark = json.loads(path.read_bytes())
    mark.update(
        offset=len(data),
        entries=len(lines),
        head=json.loads(lines[-1])["hash"],
        sha256=hashlib.sha256(data).hexdigest(),
    )
    path.write_text(json.dumps(mark, sort_keys=True, separators=(",", ":")))


def heartbeat(at: pd.Timestamp, **change: Any) -> dict[str, Any]:
    """A well-formed, complete detector heartbeat at ``at``, with ``change`` applied."""

    beat: dict[str, Any] = {
        "kind": "cycle",
        "started_at": at.isoformat(),
        "completed_at": at.isoformat(),
        "written_at": at.isoformat(),
        "complete": True,
        "cms_complete": True,
        "cms_outage_since": None,
        "server_time": None,
        "exchange_info_mismatch": 0,
        "exchange_info_mismatch_since": None,
        "failing": {},
        "listed": sorted(cms.CATALOGS),
    }
    beat.update(change)
    return beat


def article(code: str, title: str, body: str, published: pd.Timestamp) -> dict[str, Any]:
    """A CMS detail envelope with an HTML body."""

    return {
        "success": True,
        "data": {
            "code": code,
            "title": title,
            "body": body,
            "publishDate": ms(published),
            "lastUpdateTime": ms(published),
        },
    }


def delisting_article(
    code: str, symbol: str, published: pd.Timestamp, settles: pd.Timestamp
) -> dict[str, Any]:
    title = f"Binance Futures Will Delist USDⓈ-M {symbol} Perpetual Contract"
    body = (
        "<p>Binance Futures will close all positions and conduct an automatic settlement on the "
        f"USDⓈ-M {symbol} Perpetual Contract at {settles:%Y-%m-%d %H:%M} (UTC). The contract "
        "will be delisted afterwards.</p>"
    )
    return article(code, title, body, published)


# --------------------------------------------------------------------------------------------------
# the frozen generation


def canonical_bars(symbols, start: pd.Timestamp, end: pd.Timestamp, market: Market) -> pd.DataFrame:
    rows = []
    for symbol in sorted(symbols):
        at = max(start, market.listed[symbol])
        while at < end:
            if (symbol, ms(at)) not in market.halted:
                values = dict(bar_values(symbol, at))
                values.update(market.revised.get((symbol, ms(at)), {}))
                rows.append({"open_time": at, "symbol": symbol, **values, "source": "monthly"})
            at += HOUR
    frame = pd.DataFrame(rows)[[column for column, _ in SPECS["bars_1h"].columns]]
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True).astype(TIMESTAMP)
    frame["symbol"] = frame["symbol"].astype("str")
    frame["source"] = frame["source"].astype("str")
    frame["trades"] = frame["trades"].astype(np.int64)
    return validate_frame("bars_1h", frame)


def canonical_funding(symbols, end: pd.Timestamp, market: Market) -> pd.DataFrame:
    rows = []
    for symbol in sorted(symbols):
        events = market.funding_events(symbol, START, end - pd.Timedelta(microseconds=1))
        for event in events:
            when = stamp_of(event["fundingTime"])
            rows.append(
                {
                    "funding_time": when,
                    "hour": when.floor("h"),
                    "symbol": symbol,
                    "rate": float(event["fundingRate"]),
                    "mark_price": float(event["markPrice"]),
                    "interval_hours": 8.0,
                    "source": "rest",
                }
            )
    frame = pd.DataFrame(rows)
    for column in ("funding_time", "hour"):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
    for column in ("symbol", "source"):
        frame[column] = frame[column].astype("str")
    return validate_frame("funding", frame)


def canonical_oi(symbols, end: pd.Timestamp, market: Market) -> pd.DataFrame:
    """OI buckets from the archive's 5-minute rows (period starts) before ``end``: the row stamped
    at a period's start holds the reading at its end."""

    stamps, names, ois, values = [], [], [], []
    for symbol in sorted(symbols):
        first = int((market.listed[symbol] - START) / FIVE)
        last = int((end - START) / FIVE)
        for slot in range(first, last):
            contracts, value = _oi(symbol, float(slot + 1), float((slot + 1) * 5 // 60))
            stamps.append(slot)
            names.append(symbol)
            ois.append(contracts)
            values.append(value)
    start_us = int((START - _EPOCH) // pd.Timedelta(microseconds=1))
    micros = start_us + np.asarray(stamps, dtype=np.int64) * 300_000_000
    frame = pd.DataFrame(
        {
            "create_time": pd.DatetimeIndex(micros.view("datetime64[us]")).tz_localize("UTC"),
            "symbol": pd.array(names, dtype=STRING),
            "oi": np.asarray(ois, dtype=np.float64),
            "oi_value": np.asarray(values, dtype=np.float64),
        }
    )
    lag = POLICY.lifecycle.oi_available_lag_minutes
    return aggregate_1h(frame, lag_minutes=lag)


def _empty(columns) -> pd.DataFrame:
    dtypes = {"ts": TIMESTAMP, "str": STRING, "f8": np.float64, "i8": np.int64, "bool": bool}
    return pd.DataFrame({column: pd.Series([], dtype=dtypes[kind]) for column, kind in columns})


def canonical_frames(
    market: Market, *, membership_rule=POLICY.universe, notices=()
) -> dict[str, pd.DataFrame]:
    symbols = [symbol for symbol in SYMBOLS if market.listed[symbol] < BASE_END]
    bars = canonical_bars(symbols, START, BASE_END, market)
    saved = market.now
    market.now = BASE_END
    try:
        info = market.exchange_info()
    finally:
        market.now = saved
    contracts = contracts_frame(bars, [info])
    acting = tuple(notices)
    membership = build_membership(
        aggregate_8h(bars), contracts, acting, mondays(START, BASE_END), rule=membership_rule
    )
    return {
        "bars_1h": bars,
        "funding": canonical_funding(symbols, BASE_END, market),
        "open_interest_1h": canonical_oi(symbols, BASE_END, market),
        "klines_1m_events": _empty(SPECS["klines_1m_events"].columns),
        "contracts": contracts,
        "notices": canonical_notices(acting),
        "membership": membership,
        "exits": _empty(EXTRA_TABLES["exits"].columns),
        "terminations": _empty(EXTRA_TABLES["terminations"].columns),
    }


def _writable(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(stat.S_IRWXU)


def build_generation_into(frames: Mapping[str, pd.DataFrame], directory: Path) -> Path:
    canonical = directory / "canonical"
    canonical.mkdir(parents=True)
    for name, frame in frames.items():
        frame.to_parquet(canonical / f"{name}.parquet", index=False)
    gen_root = directory / "gen"
    generation_id = build_generation(canonical, gen_root, end=BASE_END, start=START)
    return gen_root / generation_id


@functools.lru_cache(maxsize=4)
def _cached(variant: str) -> Path:
    directory = Path(tempfile.mkdtemp(prefix=f"t35-{variant}-"))
    market = Market()
    if variant == "tampered":
        frames = canonical_frames(market)
        membership = frames["membership"]
        last = membership["week"].max()
        keep = ~((membership["week"] == last) & (membership["rank"] == membership["rank"].max()))
        frames["membership"] = membership[keep.to_numpy()].reset_index(drop=True)
    else:
        frames = canonical_frames(market)
    return build_generation_into(frames, directory)


def generation(tmp_path: Path, variant: str = "clean") -> Path:
    """A private copy of the cached test generation (``clean``, or ``tampered``: its last
    stored week lacks its last-ranked member, so a from-scratch rebuild disagrees)."""

    source = _cached(variant)
    target = tmp_path / "gen" / source.name
    shutil.copytree(source, target)
    return target


def remove_tree(root: Path) -> None:
    _writable(root)
    shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------------------------------------
# subprocess bootstrap: a CLI run against the synthetic market


BOOTSTRAP = r"""
import json, os, runpy, sys
import httpx
import pandas as pd
sys.path.insert(0, os.environ["T35_REPO"])
from tests.fixtures.top40v8 import live_market
config = json.loads(open(os.environ["T35_MARKET"]).read())
market = live_market.Market.from_config(config)
_init = httpx.Client.__init__
def _client(self, *args, transport=None, **kwargs):
    _init(self, *args, transport=transport or httpx.MockTransport(market.handler), **kwargs)
httpx.Client.__init__ = _client
from crypto_trade.tournament.v8.acquire import proxy as _proxy
_proxy._wall_now = lambda: market.now
script = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_path(script, run_name="__main__")
"""


def _config_time(value: str | None) -> pd.Timestamp | None:
    return None if value is None else pd.Timestamp(value).tz_convert("UTC").as_unit("us")


def _from_config(cls, config: Mapping[str, Any]) -> Market:
    market = cls()
    market.now = _config_time(config["now"])
    market.delisted = set(config.get("delisted", []))
    market.status = dict(config.get("status", {}))
    market.delivery = {k: int(v) for k, v in config.get("delivery", {}).items()}
    market.server_lag = pd.Timedelta(seconds=float(config.get("server_lag_seconds", 1)))
    market.forbidden = set(config.get("forbidden", []))
    market.cms_forbidden = bool(config.get("cms_forbidden", False))
    market.cms_unserved = set(config.get("cms_unserved", []))
    market.ticker_missing = set(config.get("ticker_missing", []))
    market.hidden = set(config.get("hidden", []))
    for item in config.get("articles", []):
        market.publish(item["catalog"], item["envelope"], release_ms=item["release_ms"])
    for item in config.get("revised", []):
        market.revised[(item["symbol"], int(item["open_ms"]))] = dict(item["values"])
    return market


Market.from_config = classmethod(_from_config)  # type: ignore[attr-defined]


def write_config(path: Path, **config: Any) -> Path:
    path.write_text(json.dumps(config, default=str))
    return path


def environment(repo: Path, config: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "T35_REPO": str(repo),
            "T35_MARKET": str(config),
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
    )
    return env
