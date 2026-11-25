"""Temporary generated feeds exercise the actual parsers, detector, append and account routes."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as cms_market

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.desk import forward_store
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v14 import paper, paper_data
from crypto_trade.tournament.v14.paper_data import PaperProxy
from crypto_trade.tournament.v14.policy import engine_policy
from crypto_trade.tournament.v14.runtime import ROOT

pytestmark = pytest.mark.usefixtures("real_paths_unread", "real_paths_untouched")


class FrameMarket:
    def __init__(self, canonical, clock):
        self.clock = clock
        self.bars = pd.read_parquet(canonical / "bars_1h.parquet")
        self.funding = pd.read_parquet(canonical / "funding.parquet")
        self.contracts = pd.read_parquet(canonical / "contracts.parquet")
        self.cms = cms_market.Market()
        self.requests = []
        self.unreachable = False

    def handler(self, request):
        self.requests.append(str(request.url))
        if self.unreachable:
            raise httpx.ConnectError("synthetic unavailable public feed", request=request)
        if request.url.host == "www.binance.com":
            self.cms.now = self.clock[0]
            return self.cms.handler(request)
        path, query = request.url.path, request.url.params
        stamp = self.clock[0] - pd.Timedelta(seconds=1)
        names = list(self.contracts.symbol)
        if path == "/fapi/v1/exchangeInfo":
            symbols = []
            for row in self.contracts.itertuples():
                symbols.append(
                    dict(
                        symbol=row.symbol,
                        pair=row.symbol,
                        contractType="PERPETUAL",
                        status="TRADING",
                        baseAsset=row.base,
                        quoteAsset="USDT",
                        marginAsset="USDT",
                        underlyingType="COIN",
                        underlyingSubType=[],
                        onboardDate=row.onboard_time.value // 1_000_000,
                        deliveryDate=4133404800000,
                    )
                )
            return httpx.Response(
                200, json=dict(serverTime=stamp.value // 1_000_000, symbols=symbols)
            )
        if path == "/fapi/v1/ticker/price":
            values = [
                dict(symbol=name, price="1.5", time=stamp.value // 1_000_000) for name in names
            ]
            return httpx.Response(
                200,
                json=values
                if "symbol" not in query
                else next(row for row in values if row["symbol"] == query["symbol"]),
            )
        if path == "/fapi/v1/klines":
            assert query["interval"] == "1h"
            symbol = query["symbol"]
            if symbol not in names:
                return httpx.Response(400, json=dict(code=-1121, msg="Invalid symbol."))
            first, last = (
                pd.Timestamp(int(query[key]), unit="ms", tz="UTC")
                for key in ("startTime", "endTime")
            )
            frame = self.bars[
                (self.bars.symbol == symbol)
                & (self.bars.open_time >= first)
                & (self.bars.open_time <= last)
            ].head(int(query["limit"]))
            rows = []
            for row in frame.itertuples():
                opened = row.open_time.value // 1_000_000
                rows.append(
                    [
                        opened,
                        str(row.open),
                        str(row.high),
                        str(row.low),
                        str(row.close),
                        str(row.volume),
                        opened + 3_600_000 - 1,
                        str(row.quote_volume),
                        int(row.trades),
                        str(row.taker_buy_volume),
                        str(row.taker_buy_quote_volume),
                        "0",
                    ]
                )
            return httpx.Response(200, json=rows)
        if path == "/fapi/v1/fundingRate":
            first, last = (
                pd.Timestamp(int(query[key]), unit="ms", tz="UTC")
                for key in ("startTime", "endTime")
            )
            frame = self.funding[
                (self.funding.funding_time >= first) & (self.funding.funding_time <= last)
            ]
            if "symbol" in query:
                frame = frame[frame.symbol == query["symbol"]]
            rows = [
                dict(
                    symbol=row.symbol,
                    fundingTime=row.funding_time.value // 1_000_000,
                    fundingRate=str(row.rate),
                    markPrice=str(row.mark_price),
                )
                for row in frame.itertuples()
            ]
            return httpx.Response(
                200, json=sorted(rows, key=lambda row: row["fundingTime"])[: int(query["limit"])]
            )
        raise AssertionError("unexpected generated-feed request: " + str(request.url))


@pytest.fixture
def route(account, tmp_path, monkeypatch):
    monkeypatch.setattr(paper_data.notices, "_sleep", lambda seconds: None)
    root = tmp_path / "release"
    root.mkdir()
    binding = {
        key: value
        for key, value in account["kwargs"]["binding"].items()
        if key not in ("source", "configuration")
    }
    release = SimpleNamespace(
        root=root,
        synthetic=True,
        identity=digest(binding),
        binding=binding,
        design=account["kwargs"]["design"],
        policy=engine_policy(account["kwargs"]["design"]),
        store=account["store"],
        artifacts=dict(generation=paper._file(account["store"].root / "manifest.json")),
        verify=lambda: None,
    )
    market = FrameMarket(account["canonical"], account["clock"])
    proxy = PaperProxy(
        "http://127.0.0.1:18080", pace_seconds=0, transport=httpx.MockTransport(market.handler)
    )
    proxy._wall_now = lambda: account["clock"][0]
    proxy._sleep = lambda duration: None
    cms = httpx.Client(transport=httpx.MockTransport(market.handler))
    monkeypatch.setattr(paper_data, "now", lambda: account["clock"][0])
    limits = dict(
        proxy_url="http://127.0.0.1:18080",
        request_timeout_seconds=15,
        maximum_update_seconds=120,
        detector_seconds=90,
        pace_seconds=0,
        minimum_free_bytes=0,
        maximum_gap_hours=24,
    )
    result = dict(
        release=release,
        root=tmp_path / "feed",
        limits=limits,
        market=market,
        proxy=proxy,
        cms=cms,
        clock=lambda: account["clock"][0],
        account=account,
    )
    yield result
    result["proxy"].close()
    cms.close()


def update(route, held=("BTCUSDT", "ETHUSDT")):
    return paper_data.update(
        route["release"],
        route["root"],
        held=held,
        provider=route["proxy"],
        cms_client=route["cms"],
        clock=route["clock"],
    )


def test_seed_is_owned_bound_and_recovered_without_replacing_base(route):
    first = paper_data.bootstrap(route["release"], route["root"], limits=route["limits"])
    second = paper_data.bootstrap(route["release"], route["root"], limits=route["limits"])
    assert first == second and not first["service_started"]
    assert first["v14_policy"] == digest(dataclasses.asdict(route["release"].policy))
    with pytest.raises(ValueError, match="changed"):
        paper_data.bootstrap(
            route["release"], route["root"], limits=route["limits"] | dict(maximum_gap_hours=25)
        )


@pytest.mark.parametrize("account", ["default", "seasoned"], indirect=True)
def test_full_protocol_receipt(route, tmp_path):
    desk = route["account"]
    paper.bootstrap(desk["root"], **desk["kwargs"])
    paper_data.bootstrap(route["release"], route["root"], limits=route["limits"])
    desk["clock"][0] = desk["end"] + pd.Timedelta(hours=2, minutes=10)
    first = update(route)
    store = CausalStore.open(route["root"] / "forward", kind="forward", verify=True)
    initial = paper.tick(desk["root"], store=store, worker=desk["worker"])
    assert initial["account"] == desk["historical"].simulation.final_state.to_json()
    assert all(first["held_coverage"].values()) and first["detector"]["complete"]
    assert (
        paper_data.require_current(
            route["release"], route["root"], data=store.id, held=("BTCUSDT", "ETHUSDT")
        )
        == first
    )
    desk["clock"][0] = desk["end"] + pd.Timedelta(hours=8, minutes=5)
    second = update(route)
    store = CausalStore.open(route["root"] / "forward", kind="forward", verify=True)
    advanced = paper.tick(desk["root"], store=store, worker=desk["worker"])
    assert advanced["account"]["holdings"]
    _, entries = paper._stored(desk["root"])
    assert entries[0]["state"] == desk["historical"].simulation.final_state.to_json()
    assert set(entries[-1]["prefixes"]) == set(paper.FRAMES)
    original = store.id
    route["market"].unreachable = True
    desk["clock"][0] += pd.Timedelta(minutes=1)
    with pytest.raises((RuntimeError, ValueError)):
        update(route)
    assert CausalStore.open(route["root"] / "forward", kind="forward", verify=True).id == original
    assert paper._stored(desk["root"])[1][-1]["state"] == advanced["account"]
    with pytest.raises(ValueError, match="incomplete or refused"):
        paper_data.require_current(
            route["release"], route["root"], data=original, held=("BTCUSDT",)
        )
    route["market"].unreachable = False
    route["proxy"].close()
    route["proxy"] = PaperProxy(
        "http://127.0.0.1:18080",
        pace_seconds=0,
        transport=httpx.MockTransport(route["market"].handler),
    )
    route["proxy"]._wall_now = route["clock"]
    route["proxy"]._sleep = lambda duration: None
    writer = forward_store.ForwardWriter(route["root"] / "forward")
    writer.arrays["bars/open"][writer.rows, 0] = 12345.0
    writer.arrays["bars/open"].flush()
    desk["clock"][0] = desk["end"] + pd.Timedelta(hours=10, minutes=5)
    recovery_input = route["root"] / "process-restart-input.json"
    atomic_json(
        recovery_input,
        dict(
            parent_pid=os.getpid(),
            feed=str(route["root"]),
            desk=str(desk["root"]),
            canonical=str(desk["canonical"]),
            base=str(desk["store"].root),
            clock=desk["clock"][0].isoformat(),
            release_root=str(route["release"].root),
            release=route["release"].identity,
            binding=route["release"].binding,
            design=route["release"].design,
            worker_sdk=str(desk["worker"].sdk_parent),
        ),
    )
    child = subprocess.run(
        [
            str(ROOT / ".venv/bin/python"),
            "-m",
            "pytest",
            "-q",
            "tests/tournament/v14/test_paper_data.py::test_resume_protocol_checkpoint",
        ],
        cwd=ROOT,
        env=dict(os.environ, V14_PAPER_RESTART_INPUT=str(recovery_input)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
        check=False,
    )
    atomic_json(
        route["root"] / "process-restart-process.json",
        dict(exit_code=child.returncode, stdout=child.stdout.decode(errors="replace")),
    )
    assert child.returncode == 0, child.stdout.decode(errors="replace")
    restarted = json.loads((route["root"] / "status.json").read_text())
    current = CausalStore.open(route["root"] / "forward", kind="forward", verify=True)
    resumed = json.loads((desk["root"] / "status.json").read_text())
    assert resumed["account"]["holdings"]
    assert current.raw_array("bars/open")[writer.rows, 0] != 12345.0
    new_oi = current.raw_array("oi/oi")[len(desk["store"].hours) :]
    assert np.isnan(new_oi).all()
    assert not any(
        "openInterestHist" in url or "markPriceKlines" in url for url in route["market"].requests
    )
    proof = dict(
        status="passed",
        classification="generated_mock_feed_and_real_account_execution",
        binding=json.loads(os.environ.get("V14_PAPER_ROUTE_BINDING", "{}")),
        checks=dict(
            owned_seed=True,
            real_proxy_parser=True,
            observed_detector_order=True,
            native_append_lineage=True,
            held_coverage=True,
            full_account_prefixes=True,
            stale_refusal_preserved_account=True,
            restart_preserved_account=True,
            no_oi_acquisition=True,
            no_unused_hourly_marks=True,
        ),
        api_observation_actual=False,
        full_computer_reboot=False,
        process_restart=True,
        operating_policy=digest(dataclasses.asdict(route["release"].policy)),
        first=first["data"],
        second=second["data"],
        restart=restarted["data"],
    )
    if "V14_PAPER_ROUTE_OUT" in os.environ:
        destination = Path(os.environ["V14_PAPER_ROUTE_OUT"])
        (destination / "evidence").mkdir()
        shutil.copytree(route["root"], destination / "evidence/feed")
        shutil.copytree(desk["root"], destination / "evidence/account")
        atomic_json(destination / "protocol.json", proof)


def test_resume_protocol_checkpoint(monkeypatch):
    if "V14_PAPER_RESTART_INPUT" not in os.environ:
        pytest.skip("the fixed generated protocol canary owns this separate-process phase")
    value = json.loads(Path(os.environ["V14_PAPER_RESTART_INPUT"]).read_text())
    assert os.getpid() != value["parent_pid"]
    clock = [pd.Timestamp(value["clock"])]
    monkeypatch.setattr(paper_data.notices, "_sleep", lambda seconds: None)
    monkeypatch.setattr(paper_data, "now", lambda: clock[0])
    monkeypatch.setattr(paper, "now", lambda: clock[0])
    release = SimpleNamespace(
        root=Path(value["release_root"]),
        synthetic=True,
        identity=value["release"],
        binding=value["binding"],
        design=value["design"],
        policy=engine_policy(value["design"]),
        store=CausalStore.open(value["base"]),
        artifacts=dict(generation=paper._file(Path(value["base"]) / "manifest.json")),
        verify=lambda: None,
    )
    market = FrameMarket(Path(value["canonical"]), clock)
    with (
        PaperProxy(
            "http://127.0.0.1:18080", pace_seconds=0, transport=httpx.MockTransport(market.handler)
        ) as proxy,
        httpx.Client(transport=httpx.MockTransport(market.handler)) as cms,
    ):
        proxy._wall_now = lambda: clock[0]
        proxy._sleep = lambda seconds: None
        paper_data.update(
            release,
            Path(value["feed"]),
            held=("BTCUSDT", "ETHUSDT"),
            provider=proxy,
            cms_client=cms,
            clock=lambda: clock[0],
        )
    desk = Path(value["desk"])
    selected = json.loads((desk / "release.json").read_text())
    monkeypatch.setattr(
        paper, "implementation_identity", lambda **kwargs: selected["binding"]["implementation"]
    )
    worker = WorkerSpec(
        ROOT / ".venv/bin/python",
        Path(value["worker_sdk"]),
        "plain",
        cpus=(18,),
        configuration=selected["configuration"],
        sdk_package="t14sdk",
    )
    store = CausalStore.open(Path(value["feed"]) / "forward", kind="forward", verify=True)
    status = paper.tick(desk, store=store, worker=worker)
    assert status["account"]["holdings"]
    atomic_json(
        Path(value["feed"]) / "process-restart-receipt.json",
        dict(
            status="passed",
            pid=os.getpid(),
            parent_pid=value["parent_pid"],
            current_account_through=status["current_account_through"],
            account_state=status["account"],
            execution_head=status["execution_head"],
            full_computer_reboot=False,
            generated_feed=True,
        ),
    )


def test_missing_held_dependency_and_provider_outage_remain_refusals(route):
    paper_data.bootstrap(route["release"], route["root"], limits=route["limits"])
    route["account"]["clock"][0] += pd.Timedelta(hours=1)
    with pytest.raises(RuntimeError, match="held symbol"):
        update(route, held=("MISSINGUSDT",))
    status = json.loads((route["root"] / "status.json").read_text())
    assert status["successful_update"] is False and status["original_clock_preserved"]
    assert hashchain.read_chain(route["root"] / "attempts.jsonl")[-1]["status"] == "refused"


def test_seed_disk_budget_and_alias_refuse_before_any_requests(route, tmp_path, monkeypatch):
    alias = tmp_path / "alias"
    alias.symlink_to(route["root"], target_is_directory=True)
    with pytest.raises(ValueError):
        paper_data.bootstrap(route["release"], alias, limits=route["limits"])
    monkeypatch.setattr(paper_data.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="free space"):
        paper_data.bootstrap(route["release"], route["root"], limits=route["limits"])
    assert route["market"].requests == []


def test_synthetic_provider_cannot_mint_actual_api_observation(route, tmp_path):
    with pytest.raises(ValueError, match="mock feeds"):
        paper_data.observe_provider(
            route["release"], root=tmp_path / "observation", authorization=None
        )


@pytest.mark.parametrize("defect", ["oversized", "dribbling", "stalled"])
def test_raw_public_body_has_bounded_size_and_original_deadline(tmp_path, defect):
    elapsed = [0.0]

    class Stream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            if defect == "stalled":
                time.sleep(0.5)
                yield b"late"
            elif defect == "oversized":
                for _ in range(33):
                    yield b"x" * (1 << 16)
            else:
                for _ in range(4):
                    elapsed[0] += 0.4
                    yield b"x"

        def close(self):
            self.closed = True

    stream = Stream()
    response = httpx.Response(
        200, request=httpx.Request("GET", "http://127.0.0.1:18080/public"), stream=stream
    )
    recorder = paper_data._Requests(
        tmp_path,
        classification="generated_mock_feed",
        clock=lambda: pd.Timestamp("2000-01-01", tz="UTC"),
        deadline=1.0,
        monotonic=lambda: elapsed[0],
    )
    started = time.monotonic()
    with pytest.raises((ValueError, TimeoutError)):
        if defect == "stalled":
            with paper_data._absolute_deadline(time.monotonic() + 0.02):
                recorder.response(response)
        else:
            recorder.response(response)
    assert stream.closed and len(recorder.artifacts) == 1
    retained = json.loads(Path(recorder.artifacts[0]["path"]).read_text())
    assert retained["body_complete"] is False and retained["error_type"]
    if defect == "stalled":
        assert time.monotonic() - started < 0.4


def test_missing_api_observation_preflight_is_read_only(tmp_path):
    release = SimpleNamespace(root=tmp_path, synthetic=False)
    assert "no current" in paper_data.qualification_preflight(release)
    assert list(tmp_path.iterdir()) == []
