"""A reused ticker's new equity contract cannot classify its older native crypto life.

Metadata and bars below are organizer-only fixtures in temporary roots. No real exchangeInfo,
other edition, market generation, participant source or performance result is read by a test.
"""

import json

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import classification, lifecycle
from crypto_trade.tournament.v9.datasets import validate_frame


def utc(value):
    return pd.Timestamp(value, tz="UTC").as_unit("us")


OLD_START = utc("2023-06-30 12:00")
SETTLED = utc("2024-05-16 09:00")
RESUMED = utc("2026-10-21 09:00")
NEW_ONBOARD = utc("2026-10-21 09:20")


def metadata(symbol="MDTUSDT", *, equity=False):
    # Actual public MDT instrument shape: the later contract has a new onboarding and type.
    # No ticker-specific classification exception is part of the implementation.
    return dict(
        symbol=symbol,
        baseAsset=symbol[:-4],
        contractType="TRADIFI_PERPETUAL" if equity else "PERPETUAL",
        underlyingType="EQUITY" if equity else "COIN",
        underlyingSubType=["TradFi"] if equity else ["Infrastructure"],
        quoteAsset="USDT",
        marginAsset="USDT",
        onboardDate=int((NEW_ONBOARD if equity else OLD_START).value // 1_000_000),
        deliveryDate=4133404800000 if equity else int(SETTLED.value // 1_000_000),
        status="TRADING" if equity else "SETTLING",
    )


def snapshots(symbol="MDTUSDT"):
    return [dict(symbols=[metadata(symbol, equity=True)]), dict(symbols=[metadata(symbol)])]


def bars(symbol="MDTUSDT", *, continuous=False):
    old = (
        pd.date_range(OLD_START, SETTLED, freq="h", inclusive="left")
        if continuous
        else pd.DatetimeIndex([OLD_START, SETTLED - pd.Timedelta(hours=1)])
    )
    hours = old.append(pd.date_range(RESUMED, periods=3, freq="h"))
    prices = [0.06331] * len(old) + [95.03, 94.77, 94.80]
    frame = pd.DataFrame(
        dict(
            open_time=hours.as_unit("us"),
            symbol=pd.Series([symbol] * len(hours), dtype="str"),
            open=prices,
            high=prices,
            low=prices,
            close=prices,
            volume=100.0,
            quote_volume=[value * 100 for value in prices],
            trades=1,
            taker_buy_volume=50.0,
            taker_buy_quote_volume=[value * 50 for value in prices],
            source=pd.Series(["organizer-fixture"] * len(hours), dtype="str"),
        )
    )
    return validate_frame("bars_1h", frame)


def intervals(symbol="MDTUSDT"):
    return {symbol: [(SETTLED, RESUMED)]}


@pytest.mark.parametrize("symbol", ["MDTUSDT", "REUSEDUSDT", "星河USDT"])
def test_current_contracts_split_and_merge_preserve_each_instrument_type(symbol):
    market = bars(symbol)
    spans = intervals(symbol)
    evidence = []
    contracts = classification.contracts_frame(
        market,
        snapshots(symbol),
        lives=lifecycle.classification_lives(spans),
        on_classified=evidence.append,
    )
    renamed = lifecycle.life_name(symbol, RESUMED)
    rows = contracts.set_index("symbol")
    assert bool(rows.loc[symbol, "eligible"])
    assert rows.loc[symbol, "reasons"] == ""
    assert not bool(rows.loc[renamed, "eligible"])
    assert "forbidden-underlying-type" in rows.loc[renamed, "reasons"]
    assert rows.loc[symbol, "onboard_time"] == OLD_START
    assert rows.loc[renamed, "onboard_time"] == NEW_ONBOARD
    assert [entry["metadata_input"] for entry in evidence] == [1, 0]
    assert evidence[0]["metadata_onboard_time"] == OLD_START.isoformat()
    split = lifecycle.split_lives({"bars_1h": market, "contracts": contracts}, spans)
    pd.testing.assert_frame_equal(split.frames["contracts"], contracts)
    assert set(split.frames["bars_1h"]["symbol"]) == {symbol, renamed}
    twice = lifecycle.split_lives(split.frames, spans)
    pd.testing.assert_frame_equal(twice.frames["contracts"], contracts)
    merged_bars, changed = lifecycle.merge_lives(split.frames["bars_1h"])
    assert changed
    rebuilt = classification.contracts_frame(
        merged_bars, snapshots(symbol), lives=lifecycle.classification_lives(spans)
    )
    pd.testing.assert_frame_equal(rebuilt, contracts)


@pytest.mark.parametrize("symbol", ["MDTUSDT", "星河USDT"])
def test_appending_future_equity_metadata_does_not_reclassify_historical_crypto_prefix(symbol):
    market = bars(symbol)
    old = market[market["open_time"] < RESUMED].reset_index(drop=True)
    before = classification.contracts_frame(old, snapshots(symbol)[1:])
    after = classification.contracts_frame(old, snapshots(symbol))
    pd.testing.assert_frame_equal(after, before)
    full = classification.contracts_frame(
        market, snapshots(symbol), lives=lifecycle.classification_lives(intervals(symbol))
    )
    assert bool(full.set_index("symbol").loc[symbol, "eligible"])


@pytest.mark.parametrize("window", ["old", "new"])
def test_out_of_window_lives_need_no_invented_metadata_or_rows(window):
    market = bars()
    if window == "old":
        market = market[market["open_time"] < RESUMED].reset_index(drop=True)
        copies, expected, eligible = snapshots()[1:], "MDTUSDT", True
    else:
        market = market[market["open_time"] >= RESUMED].reset_index(drop=True)
        copies, expected, eligible = snapshots()[:1], "MDTUSDT@20261021", False
    contracts = classification.contracts_frame(
        market, copies, lives=lifecycle.classification_lives(intervals())
    )
    assert contracts["symbol"].tolist() == [expected]
    assert bool(contracts["eligible"].iat[0]) is eligible
    split = lifecycle.split_lives({"bars_1h": market, "contracts": contracts}, intervals())
    pd.testing.assert_frame_equal(split.frames["contracts"], contracts)
    twice = lifecycle.split_lives(split.frames, intervals())
    pd.testing.assert_frame_equal(twice.frames["contracts"], contracts)
    merged, _changed = lifecycle.merge_lives(split.frames["bars_1h"])
    rebuilt = classification.contracts_frame(
        merged, copies, lives=lifecycle.classification_lives(intervals())
    )
    pd.testing.assert_frame_equal(rebuilt, contracts)


@pytest.mark.parametrize("missing", ["historical", "new"])
def test_unknown_instrument_life_stops_instead_of_copying_another_lifes_type(missing):
    copies = snapshots()[:1] if missing == "historical" else snapshots()[1:]
    with pytest.raises(classification.UnreviewedSymbolError, match="no historical metadata"):
        classification.contracts_frame(
            bars(), copies, lives=lifecycle.classification_lives(intervals())
        )


def test_conflicting_types_for_the_same_instrument_onboarding_stop_the_build():
    original = metadata()
    conflicting = {**original, "contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY"}
    copies = [dict(symbols=[conflicting]), dict(symbols=[original])]
    with pytest.raises(classification.UnreviewedSymbolError, match="conflicting classification"):
        classification.contracts_frame(bars().query("open_time < @RESUMED"), copies)


def test_instrument_versions_inside_an_unsplit_ticker_cannot_be_silently_combined():
    with pytest.raises(classification.UnreviewedSymbolError, match="reconcile and split"):
        classification.contracts_frame(bars(), snapshots())


def test_a_plain_crypto_row_cannot_authorize_a_later_unclassified_equity_life():
    market = bars()
    old = market[market["open_time"] < RESUMED]
    contracts = classification.contracts_frame(old, snapshots()[1:])
    with pytest.raises(classification.UnreviewedSymbolError, match="independently classified"):
        lifecycle.split_lives({"contracts": contracts}, intervals(), bars=market)


def test_benign_dynamic_metadata_changes_do_not_change_instrument_classification():
    original = metadata()
    updated = {**original, "status": "TRADING", "underlyingSubType": ["Infrastructure", "RWA"]}
    market = bars().query("open_time < @RESUMED")
    before = classification.contracts_frame(market, [dict(symbols=[original])])
    after = classification.contracts_frame(
        market, [dict(symbols=[updated]), dict(symbols=[original])]
    )
    pd.testing.assert_frame_equal(before, after)


def test_lifecycle_builder_uses_pinned_old_and_new_versions_after_real_reconciliation(tmp_path):
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    market = bars(continuous=True)
    market.to_parquet(canonical / "bars_1h.parquet", index=False)
    paths = []
    for number, payload in enumerate(snapshots()):
        path = tmp_path / f"public-exchange-info-{number}.json"
        path.write_text(json.dumps(payload))
        paths.append(path)
    notice = validate_frame(
        "notices",
        pd.DataFrame(
            dict(
                notice_id=pd.Series(["a" * 32], dtype="str"),
                symbol=pd.Series(["MDTUSDT"], dtype="str"),
                kind=pd.Series(["delist"], dtype="str"),
                announced_at=pd.Series([utc("2024-05-08 05:00")]),
                settlement_at=pd.Series([SETTLED]),
                source=pd.Series(["cms-fixture"], dtype="str"),
                title=pd.Series(["Organizer synthetic lifecycle infrastructure"], dtype="str"),
                url=pd.Series(["https://example.invalid/organizer-fixture"], dtype="str"),
                raw_sha256=pd.Series(["0" * 64], dtype="str"),
            )
        ),
    )
    notice.to_parquet(tmp_path / "notices.parquet", index=False)
    (tmp_path / "adjudications.json").write_text("[]")
    (tmp_path / "archive-symbols.json").write_text(json.dumps(dict(symbols=["MDTUSDT"])))
    (tmp_path / "pool.json").write_text(json.dumps(dict(symbols=["MDTUSDT"])))
    inputs = lifecycle.LifecycleInputs(
        bars_1h=canonical / "bars_1h.parquet",
        notices=tmp_path / "notices.parquet",
        adjudications=tmp_path / "adjudications.json",
        exchange_info=tuple(paths),
        archive_symbols=tmp_path / "archive-symbols.json",
        pool=tmp_path / "pool.json",
    )
    result = lifecycle.build_lifecycle(inputs, canonical, log=lambda value: None)
    assert result.status == 0, result.report["errors"]
    versions = result.report["contracts"]["classification_versions"]
    assert [version["metadata_input"] for version in versions] == [1, 0]
    assert result.report["inputs"]["exchange_info"][1]["path"] == str(paths[1])
    contracts = pd.read_parquet(canonical / "contracts.parquet")
    split = lifecycle.split_lives({"contracts": contracts}, intervals(), bars=market)
    rows = split.frames["contracts"].set_index("symbol")
    assert bool(rows.loc["MDTUSDT", "eligible"])
    assert not bool(rows.loc["MDTUSDT@20261021", "eligible"])


def test_archive_ticker_review_cannot_guess_classifications_of_multiple_instrument_lives():
    # This ticker already has a native-crypto archive review. It still cannot identify a new life.
    market = bars("BZRXUSDT")
    with pytest.raises(classification.UnreviewedSymbolError, match="ticker-level archive review"):
        classification.contracts_frame(
            market, [], lives=lifecycle.classification_lives(intervals("BZRXUSDT"))
        )
