"""Organizer-only synthetic regressions for per-life funding admission and forward parity."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pandas as pd
import pytest
from tests.tournament.v9.test_inherited_funding import (
    Event,
    FakeFunding,
    archives_of,
    load_cli,
    make_store,
    no_marks,
    utc,
)

from crypto_trade.tournament.v9 import datasets, funding, lifecycle
from crypto_trade.tournament.v9.acquire.proxy import ProxyClient
from crypto_trade.tournament.v9.desk.append_funding import LifeCut, stage_funding
from crypto_trade.tournament.v9.desk.forward_store import empty_frame
from crypto_trade.tournament.v9.funding_capture import replay_funding_capture


def contracts(*specifications):
    rows = []
    for symbol, eligible in specifications:
        rows.append(
            dict(
                symbol=symbol,
                base=lifecycle.life_ticker(symbol).removesuffix("USDT"),
                onboard_time=utc("2024-01-10"),
                first_bar=utc("2024-01-10"),
                last_real_bar=utc("2024-01-11 23:00"),
                eligible=eligible,
                reasons="" if eligible else "forbidden-underlying-type",
                archive_only=False,
            )
        )
    frame = pd.DataFrame(rows).sort_values("symbol").reset_index(drop=True)
    for name, kind in datasets.SPECS["contracts"].columns:
        frame[name] = frame[name].astype(
            {"str": datasets.STRING, "ts": datasets.TIMESTAMP, "bool": bool}[kind]
        )
    return datasets.validate_frame("contracts", frame)


def build(
    tmp_path,
    events,
    classifications,
    settlements=None,
    *,
    start="2024-01-01",
    end="2024-02-01",
    rest=None,
    scoped=True,
):
    periods = sorted({event.time.strftime("%Y-%m") for event in events})
    store = make_store(tmp_path / "raw", archives_of(events, periods))
    scope = funding.FundingLifeScope(classifications, settlements or {}) if scoped else None
    report = {}
    frame = funding.build_funding(
        store,
        sorted(
            {lifecycle.life_ticker(name) for name in classifications.symbol}
            | {event.symbol for event in events}
        ),
        start=utc(start),
        end=utc(end),
        proxy=rest,
        mark_1h=no_marks(),
        settlements=settlements,
        life_scope=scope,
        scope_report=report,
    )
    return frame, report


def test_excluded_stock_does_not_change_unaffected_native_event_or_strict_default(tmp_path):
    events = [
        Event("AAAUSDT", utc("2023-12-31 20:00:00.005"), 0.0002, 8),
        Event("AAAUSDT", utc("2024-01-01 00:00:00.003"), -0.0003, 4),
        Event("STKUSDT", utc("2024-01-01 00:00:01.001"), 0.0001, 8),
    ]
    classified = contracts(("AAAUSDT", True), ("STKUSDT", False))
    frame, report = build(tmp_path / "scoped", events, classified)
    native, _ = build(tmp_path / "native", events[:2], contracts(("AAAUSDT", True)), scoped=False)
    pd.testing.assert_frame_equal(frame, native, check_exact=True)
    assert frame.interval_hours.tolist() == [4.0]  # left-censored pre-window context survives
    assert report["excluded_late_rows"] == 1
    assert report["excluded_raw_rows"][0]["reason"] == "ineligible_life"
    with pytest.raises(ValueError, match="before they happened"):
        build(tmp_path / "strict", events, classified, scoped=False)


@pytest.mark.parametrize("offset", ["00:00:01", "00:00:01.001", "06:29:00"])
def test_active_native_bad_timestamp_cannot_use_last_price_as_exemption(tmp_path, offset):
    classified = contracts(("AAAUSDT", True))
    classified.loc[0, "last_real_bar"] = utc("2024-01-10 23:00")
    settlements = {"AAAUSDT": [(utc("2024-01-12 06:30"), None)]}
    event = Event("AAAUSDT", utc("2024-01-12 " + offset), 0.0001, 8)
    with pytest.raises(ValueError, match="before they happened"):
        build(tmp_path, [event], classified, settlements)


def test_unknown_price_tail_keeps_native_funding_until_exact_official_settlement(tmp_path):
    classified = contracts(("AAAUSDT", True))
    classified.loc[0, "last_real_bar"] = utc("2024-01-10 23:00")
    end = utc("2024-01-12 06:30")
    events = [
        Event("AAAUSDT", utc("2024-01-12 06:00:00.003"), -0.0002, 8),
        Event("AAAUSDT", end, 0.0003, 8),
        Event("AAAUSDT", utc("2024-01-12 07:00:01.001"), 0.0004, 8),
    ]
    frame, report = build(tmp_path, events, classified, {"AAAUSDT": [(end, None)]})
    assert frame.funding_time.tolist() == [events[0].time]
    assert frame.rate.tolist() == [events[0].rate]
    assert report["excluded_rows"] == report["excluded_late_rows"] == 2
    assert {row["reason"] for row in report["excluded_raw_rows"]} == {"after_final"}


@pytest.mark.parametrize("old_native", [True, False])
def test_reused_ticker_classifies_each_actual_life_and_preserves_native_history(
    tmp_path, old_native
):
    settlements = {"AAAUSDT": [(utc("2024-01-02 06:30"), utc("2024-01-04 11:00"))]}
    classified = contracts(("AAAUSDT", old_native), ("AAAUSDT@20240104", not old_native))
    events = [
        Event("AAAUSDT", utc("2024-01-02 00:00:00.003"), 0.0002, 8),
        Event("AAAUSDT", utc("2024-01-03 00:00:01.001"), 0.0003, 8),
        Event("AAAUSDT", utc("2024-01-04 16:00:00.005"), -0.0004, 4),
    ]
    frame, report = build(tmp_path, events, classified, settlements)
    expected = events[0] if old_native else events[2]
    assert frame.funding_time.tolist() == [expected.time]
    assert frame.rate.tolist() == [expected.rate]
    assert frame.interval_hours.tolist() == [float(expected.interval)]
    assert {row["reason"] for row in report["excluded_raw_rows"]} == {
        "settled_gap",
        "ineligible_life",
    }


def test_native_relisting_reset_and_all_values_match_unscoped_legacy_on_active_rows(tmp_path):
    events = [
        Event("AAAUSDT", utc("2024-01-01 00:00:00.003"), 0.0002, 4),
        Event("AAAUSDT", utc("2024-01-04 16:00:00.005"), -0.0004, 4),
        Event("AAAUSDT", utc("2024-01-04 20:00:00.001"), 0.0003, 4),
    ]
    classified = contracts(("AAAUSDT", True), ("AAAUSDT@20240104", True))
    settlements = {"AAAUSDT": [(utc("2024-01-02 06:30"), utc("2024-01-04 11:00"))]}
    scoped, _ = build(tmp_path / "scope", events, classified, settlements)
    legacy, _ = build(tmp_path / "legacy", events, classified, settlements, scoped=False)
    pd.testing.assert_frame_equal(scoped, legacy, check_exact=True)
    assert scoped.interval_hours.tolist() == [4.0, 4.0, 4.0]


@pytest.mark.parametrize("end", ["2024-03-10", "2024-07-01"])
def test_eligible_resumption_reopens_tail_after_stale_stock_archive(tmp_path, end):
    old = Event("AAAUSDT", utc("2024-01-02 00:00:00.005"), 0.0002, 8)
    horizon = Event("BBBUSDT", utc("2024-02-29 16:00:00.001"), 0.0001, 8)
    new = Event("AAAUSDT", utc("2024-03-04 16:00:00.003"), -0.0003, 8, "25")
    store = make_store(tmp_path / "raw", archives_of([old, horizon], ["2024-01", "2024-02"]))
    settlements = {"AAAUSDT": [(utc("2024-01-02 09:00"), utc("2024-03-04 11:00"))]}
    scope = funding.FundingLifeScope(
        contracts(("AAAUSDT", False), ("AAAUSDT@20240304", True), ("BBBUSDT", True)), settlements
    )
    fake = FakeFunding([new])
    with fake.client() as proxy:
        frame = funding.build_funding(
            store,
            ["AAAUSDT", "BBBUSDT"],
            start=utc("2024-01-01"),
            end=utc(end),
            proxy=proxy,
            mark_1h=no_marks(),
            settlements=settlements,
            life_scope=scope,
        )
    assert frame[frame.symbol == "AAAUSDT"].funding_time.tolist() == [new.time]
    assert frame[frame.symbol == "AAAUSDT"].mark_price.tolist() == [25.0]
    assert any(
        symbol in (None, "AAAUSDT") and begin <= new.time < stop
        for symbol, begin, stop in fake.calls
    )


def test_scope_never_exempts_unknown_life_or_changed_settlement_mapping(tmp_path):
    event = Event("UNKNOWNUSDT", utc("2024-01-01 00:00:00.003"), 0.0002, 8)
    with pytest.raises(ValueError, match="no canonical life classification"):
        build(tmp_path, [event], contracts(("AAAUSDT", True)))
    with pytest.raises(ValueError, match="wrong life classification"):
        funding.FundingLifeScope(
            contracts(("AAAUSDT@20240105", True)),
            {"AAAUSDT": [(utc("2024-01-02"), utc("2024-01-04"))]},
        )
    scope = funding.FundingLifeScope(
        contracts(("AAAUSDT", True)), {"AAAUSDT": [(utc("2024-01-02"), None)]}
    )
    with pytest.raises(ValueError, match="mapping differs"):
        funding.build_funding(
            make_store(tmp_path / "other"),
            ["AAAUSDT"],
            start=utc("2024-01-01"),
            end=utc("2024-02-01"),
            proxy=None,
            mark_1h=no_marks(),
            settlements={},
            life_scope=scope,
        )


@pytest.mark.parametrize("known_new", [False, True])
def test_only_populated_life_needs_classification_but_unknown_returned_life_refuses(
    tmp_path, known_new
):
    spans = {"AAAUSDT": [(utc("2024-01-02"), utc("2024-01-04"))]}
    known_name = "AAAUSDT@20240104" if known_new else "AAAUSDT"
    known_time = "2024-01-04 08:00:00.003" if known_new else "2024-01-01 08:00:00.003"
    unknown_time = "2024-01-01 08:00:00.003" if known_new else "2024-01-04 08:00:00.003"
    classified = contracts((known_name, True))
    event = Event("AAAUSDT", utc(known_time), 0.0002, 8)
    frame, _ = build(tmp_path / "known", [event], classified, spans)
    assert frame.funding_time.tolist() == [event.time]
    unknown = Event("AAAUSDT", utc(unknown_time), 0.0002, 8)
    with pytest.raises(ValueError, match="no canonical life classification"):
        build(tmp_path / "unknown", [event, unknown], classified, spans)


def test_canonical_cli_requires_and_binds_actual_lifecycle_output_bytes(tmp_path):
    event = Event("AAAUSDT", utc("2024-01-01 00:00:00.003"), 0.0002, 8)
    make_store(tmp_path / "raw", archives_of([event], ["2024-01"]))
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    contracts(("AAAUSDT", True)).to_parquet(canonical / "contracts.parquet", index=False)
    (canonical / "settlements.json").write_text("{}")
    symbols = tmp_path / "symbols.json"
    symbols.write_text(json.dumps(["AAAUSDT"]))
    cli = load_cli()
    argv = [
        "funding",
        "--root",
        str(tmp_path / "raw"),
        "--out",
        str(canonical),
        "--symbols-file",
        str(symbols),
        "--start",
        "2024-01-01",
        "--end",
        "2024-02-01",
        "--no-rest",
        "--log",
        str(tmp_path / "log"),
    ]
    with pytest.raises(ValueError, match="lifecycle receipt"):
        cli.main(argv)
    outputs = {
        name: {"sha256": hashlib.sha256((canonical / name).read_bytes()).hexdigest()}
        for name in ("contracts.parquet", "settlements.json")
    }
    receipt = {"status": 0, "inputs": {"synthetic_fixture": True}, "outputs": outputs}
    path = canonical / "lifecycle_report.json"
    path.write_text(json.dumps(receipt))
    assert cli.main(argv) == 0
    report = json.loads((canonical / "funding_report.json").read_text())
    assert (
        report["life_scope"]["inputs"]["contracts"]["sha256"]
        == outputs["contracts.parquet"]["sha256"]
    )
    assert (
        report["life_scope"]["inputs"]["lifecycle"]["sha256"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    changed = contracts(("AAAUSDT", False))
    changed.to_parquet(canonical / "contracts.parquet", index=False)
    with pytest.raises(ValueError, match="inputs differ"):
        cli.main(argv)


def test_canonical_cli_scopes_real_rest_rows_and_retains_their_actual_pages(tmp_path, monkeypatch):
    event = Event("AAAUSDT", utc("2024-01-31 16:00:00.003"), 0.0002, 8)
    new = Event("AAAUSDT", utc("2024-02-01 00:00:00.005"), -0.0003, 8, "25")
    make_store(tmp_path / "raw", archives_of([event], ["2024-01"]))
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    contracts(("AAAUSDT", True)).to_parquet(canonical / "contracts.parquet", index=False)
    (canonical / "settlements.json").write_text("{}")
    outputs = {
        name: {"sha256": hashlib.sha256((canonical / name).read_bytes()).hexdigest()}
        for name in ("contracts.parquet", "settlements.json")
    }
    (canonical / "lifecycle_report.json").write_text(
        json.dumps({"status": 0, "inputs": {"synthetic_fixture": True}, "outputs": outputs})
    )
    symbols = tmp_path / "symbols.json"
    symbols.write_text(json.dumps(["AAAUSDT"]))
    fake = FakeFunding([new])
    cli = load_cli()

    def factory(*, transport):
        transport.inner.close()
        transport.inner = httpx.MockTransport(fake.handler)
        return ProxyClient(transport=transport, pace_seconds=0)

    monkeypatch.setattr(cli, "ProxyClient", factory)
    assert (
        cli.main(
            [
                "funding",
                "--root",
                str(tmp_path / "raw"),
                "--out",
                str(canonical),
                "--symbols-file",
                str(symbols),
                "--start",
                "2024-01-01",
                "--end",
                "2024-02-02",
                "--log",
                str(tmp_path / "log"),
            ]
        )
        == 0
    )
    report = json.loads((canonical / "funding_report.json").read_text())
    captured = report["rest_capture"]
    assert captured["state"] == "closed" and captured["pages"] == captured["calls"] == 1
    path = Path(captured["path"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == captured["sha256"]
    replayed = replay_funding_capture(path, 0)
    assert replayed.funding_time.tolist() == [new.time]
    built = pd.read_parquet(canonical / "funding.parquet")
    assert built.funding_time.tolist() == [event.time, new.time]
    assert built.rate.tolist() == [event.rate, new.rate]
    assert built.mark_price.iloc[-1] == 25.0


def forward_input(events, *, stored=None, cuts=None):
    frame = pd.DataFrame(
        {
            "funding_time": pd.DatetimeIndex(
                [event.time for event in events], dtype=datasets.TIMESTAMP
            ),
            "symbol": pd.array([event.symbol for event in events], dtype=datasets.STRING),
            "rate": np.array([event.rate for event in events], dtype=float),
            "mark_price": np.array([float(event.mark or "nan") for event in events]),
            "source": pd.array(["rest"] * len(events), dtype=datasets.STRING),
        }
    )
    writer = SimpleNamespace(
        start=utc("2024-01-01"),
        funding_end=utc("2024-01-02"),
        table=lambda _: (
            stored if stored is not None else empty_frame(datasets.SPECS["funding"].columns)
        ),
        column=lambda name: 0 if name == "AAAUSDT" else None,
    )
    observations = []
    record = SimpleNamespace(
        alert=lambda *args: observations.append(("alert", args)),
        drop=lambda *args: observations.append(("drop", args)),
        lose=lambda *args: observations.append(("lose", args)),
    )
    args = dict(
        events=frame,
        fetched_at=utc("2024-01-03"),
        window=(utc("2024-01-01"), utc("2024-01-03")),
        cuts=cuts if cuts is not None else {"AAAUSDT": LifeCut("AAAUSDT", "AAAUSDT")},
        rows_new=48,
        first_rows={"AAAUSDT": 0},
    )
    return writer, record, args, observations


@pytest.mark.parametrize("case", ["new", "old", "clash"])
def test_forward_validates_full_active_domain_before_old_window_or_clash(case):
    when = "2024-01-01 16:00:01.001" if case == "old" else "2024-01-02 00:00:01.001"
    bad = Event("AAAUSDT", utc(when), 0.0001, 8)
    events = [bad]
    if case == "clash":
        events.insert(0, Event("AAAUSDT", utc("2024-01-02 00:00:00.003"), 0.0002, 8))
    writer, record, args, observations = forward_input(events)
    with pytest.raises(ValueError, match="before they happened"):
        stage_funding(writer, record, **args)
    assert observations == []


def test_forward_keeps_exact_native_timestamp_but_ignores_excluded_and_settled_rows():
    valid = Event("AAAUSDT", utc("2024-01-02 00:00:00.003"), -0.0002, 8, "25")
    stock = Event("STKUSDT", utc("2024-01-02 00:00:01.001"), 0.0001, 8)
    closed = Event("AAAUSDT", utc("2024-01-02 06:30"), 0.0003, 8)
    cut = LifeCut("AAAUSDT", "AAAUSDT", settled_us=utc("2024-01-02 06:30").value // 1000)
    writer, record, args, observations = forward_input(
        [valid, stock, closed], cuts={"AAAUSDT": cut}
    )
    stage = stage_funding(writer, record, **args)
    assert stage.rows.funding_time.tolist() == [valid.time]
    assert stage.rows.rate.tolist() == [valid.rate]
    assert stage.rows.mark_price.tolist() == [25.0]
    assert stage.rows.interval_hours.tolist() == [8.0]
    assert {entry[1][0] for entry in observations if entry[0] == "drop"} == {
        "funding_not_fetched",
        "funding_after_settlement",
    }
