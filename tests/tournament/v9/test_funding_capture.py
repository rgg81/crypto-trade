"""Real parser and filesystem receipts, with a synthetic HTTP transport and no network."""

from __future__ import annotations

import hashlib
import json

import httpx
import pandas as pd
import pytest
from tests.tournament.v9.test_inherited_funding import Event, FakeFunding, utc

from crypto_trade.tournament.v9 import funding_capture
from crypto_trade.tournament.v9.acquire import proxy as proxy_module
from crypto_trade.tournament.v9.acquire.proxy import ProxyClient


def capture(tmp_path, events, monkeypatch=None):
    recorded = funding_capture.FundingRestCapture(tmp_path / "captures")
    fake = FakeFunding(events)
    proxy = recorded.wrap(
        ProxyClient(transport=recorded.transport(httpx.MockTransport(fake.handler)), pace_seconds=0)
    )
    first, end = utc("2024-01-01"), utc("2024-02-01")
    try:
        frame = proxy.funding(None, first, end)
    finally:
        proxy.close()
    return recorded, frame


def test_overlap_safe_capture_beyond_old_120_page_diagnostic_bound_replays_without_network(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(proxy_module, "MAX_LIMIT", 2)
    events = [
        Event("AAAUSDT", hour + pd.Timedelta(milliseconds=3), i / 100000, 1, str(25 + i))
        for i, hour in enumerate(pd.date_range(utc("2024-01-01"), periods=125, freq="h"))
    ]
    recorded, frame = capture(tmp_path, events)
    body = json.loads(recorded.path.read_text())
    assert body["state"] == "closed" and body["calls"][0]["state"] == "parsed"
    assert len(body["pages"]) > 120
    for page in body["pages"]:
        raw = (recorded.directory / page["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == page["sha256"]
        assert page["requested_at"] <= page["captured_at"]
        assert "startTime=" in page["url"] and page["status"] == 200
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: pytest.fail("replay attempted network"))
    replayed = funding_capture.replay_funding_capture(recorded.path, 0)
    pd.testing.assert_frame_equal(frame, replayed, check_exact=True)
    assert frame.funding_time.tolist() == [event.time for event in events]


def test_partial_capture_retains_received_page_and_refuses_successful_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_module, "MAX_LIMIT", 2)
    monkeypatch.setattr(funding_capture, "MAX_PAGES", 1)
    recorded = funding_capture.FundingRestCapture(tmp_path / "captures")
    events = [
        Event("AAAUSDT", utc("2024-01-01") + pd.Timedelta(hours=i), 0.0001, 1) for i in range(3)
    ]
    fake = FakeFunding(events)
    proxy = recorded.wrap(
        ProxyClient(transport=recorded.transport(httpx.MockTransport(fake.handler)), pace_seconds=0)
    )
    try:
        with pytest.raises(ValueError, match="admitted page"):
            proxy.funding(None, utc("2024-01-01"), utc("2024-01-02"))
    finally:
        proxy.close()
    body = json.loads(recorded.path.read_text())
    assert len(body["pages"]) == 1 and body["calls"][0]["state"] == "failed"
    assert (recorded.directory / body["pages"][0]["file"]).exists()
    with pytest.raises(ValueError, match="did not complete"):
        funding_capture.replay_funding_capture(recorded.path, 0)


@pytest.mark.parametrize("tamper", ["body", "query", "traversal", "symlink", "hardlink", "parsed"])
def test_replay_refuses_tampered_bytes_queries_or_files(tmp_path, tamper):
    recorded, _ = capture(tmp_path, [Event("AAAUSDT", utc("2024-01-01 00:00:00.003"), 0.0001, 8)])
    body = json.loads(recorded.path.read_text())
    page = recorded.directory / body["pages"][0]["file"]
    if tamper == "body":
        page.chmod(0o600)
        page.write_bytes(b"[]")
    elif tamper == "query":
        body["calls"][0]["start"] = utc("2024-01-01 01:00").isoformat()
    elif tamper == "traversal":
        body["pages"][0]["file"] = "../outside.body"
    elif tamper in ("symlink", "hardlink"):
        outside = tmp_path / "outside.body"
        outside.write_bytes(page.read_bytes())
        page.unlink()
        if tamper == "symlink":
            page.symlink_to(outside)
        else:
            page.hardlink_to(outside)
    else:
        parsed = recorded.directory / body["calls"][0]["parsed"]["file"]
        parsed.chmod(0o600)
        parsed.write_bytes(b"changed")
    recorded.path.chmod(0o600)
    recorded.path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        funding_capture.replay_funding_capture(recorded.path, 0)


def test_capture_refuses_symlinked_root_and_unapproved_endpoint_before_request(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="symlink"):
        funding_capture.FundingRestCapture(linked / "capture")
    assert list(elsewhere.iterdir()) == []
    recorded = funding_capture.FundingRestCapture(tmp_path / "captures")
    recorded.begin(None, utc("2024-01-01"), utc("2024-01-02"))
    transport = recorded.transport(
        httpx.MockTransport(lambda _: pytest.fail("unexpected transport"))
    )
    with pytest.raises(ValueError, match="approved funding endpoint"):
        transport.handle_request(httpx.Request("GET", "http://127.0.0.1:9999/fapi/v1/fundingRate"))
    recorded.finish()
    assert json.loads(recorded.path.read_text())["state"] == "partial"


def test_raw_page_size_bound_leaves_no_success_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(funding_capture, "MAX_PAGE_BYTES", 2)
    recorded = funding_capture.FundingRestCapture(tmp_path / "captures")
    transport = recorded.transport(
        httpx.MockTransport(lambda _: httpx.Response(200, content=b"[123]"))
    )
    proxy = recorded.wrap(ProxyClient(transport=transport, pace_seconds=0))
    try:
        with pytest.raises(ValueError, match="bounded capture envelope"):
            proxy.funding(None, utc("2024-01-01"), utc("2024-01-02"))
    finally:
        proxy.close()
    body = json.loads(recorded.path.read_text())
    assert body["pages"] == [] and body["calls"][0]["state"] == "failed"
    assert not list(recorded.directory.glob("*.parquet"))
