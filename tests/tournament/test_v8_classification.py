"""Task 7: contract classification and the canonical ``contracts`` table.

The rules are copies of ``pure_crypto_universe_v6.py`` and ``data.is_eligible_usdt_perpetual``
(never imports). Parity uses independent archived literal fixtures, without keeping or
importing the old sources.
The exchangeInfo entries below copy the fields of real 2026 entries.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pandas as pd
import pytest

from crypto_trade.tournament.v8 import classification as cls
from crypto_trade.tournament.v8.classification import (
    REVIEWED_ARCHIVE_ONLY,
    REVIEWED_ARCHIVE_ONLY_NON_CRYPTO,
    Classification,
    UnreviewedSymbolError,
    classify,
    contracts_frame,
    is_eligible_usdt_perpetual,
)
from crypto_trade.tournament.v8.datasets import validate_frame

REPO = Path(__file__).resolve().parents[2]
V6_EXCHANGE_INFO = (
    REPO.parent
    / "quant-portfolio-blind-top40-v6"
    / "data"
    / "top40"
    / "snapshot-v6"
    / "exchange_info.json"
)
PLACEHOLDER = 4133404800000


def entry(
    symbol: str,
    *,
    base: str | None = None,
    contract_type: str = "PERPETUAL",
    underlying_type: str = "COIN",
    subtypes: tuple[str, ...] = ("Layer-1",),
    quote: str = "USDT",
    margin: str = "USDT",
    status: str = "TRADING",
    onboard_ms: int = 1_600_000_000_000,
    delivery_ms: int = PLACEHOLDER,
) -> dict:
    return {
        "symbol": symbol,
        "pair": symbol,
        "baseAsset": base if base is not None else symbol.removesuffix("USDT"),
        "quoteAsset": quote,
        "marginAsset": margin,
        "contractType": contract_type,
        "underlyingType": underlying_type,
        "underlyingSubType": list(subtypes),
        "status": status,
        "onboardDate": onboard_ms,
        "deliveryDate": delivery_ms,
    }


# --- classify -------------------------------------------------------------------------------------


def test_a_native_crypto_perpetual_is_eligible():
    result = classify("BTCUSDT", entry("BTCUSDT", subtypes=("PoW",)))
    assert result == Classification(symbol="BTCUSDT", eligible=True, reasons=())


def test_a_crypto_sector_rwa_label_is_not_a_tradfi_exclusion():
    # Binance labels native protocol tokens (CFG, MANTRA) "RWA": a crypto sector, not TradFi.
    assert classify("CFGUSDT", entry("CFGUSDT", subtypes=("RWA",))).eligible


@pytest.mark.parametrize(
    ("symbol", "info", "expected"),
    [
        ("USDCUSDT", entry("USDCUSDT"), "stablecoin-base"),
        ("FDUSDUSDT", entry("FDUSDUSDT"), "stablecoin-base"),
        # Tokenised gold is underlyingType COIN on Binance: the base rule catches it.
        ("PAXGUSDT", entry("PAXGUSDT", subtypes=("RWA", "Crypto")), "direct-non-crypto-base"),
        ("XAUTUSDT", entry("XAUTUSDT", subtypes=("RWA", "Crypto")), "direct-non-crypto-base"),
        ("BTCUPUSDT", entry("BTCUPUSDT"), "leveraged-token-base"),
        ("ETHBULLUSDT", entry("ETHBULLUSDT"), "leveraged-token-base"),
    ],
)
def test_names_that_are_not_native_crypto_are_ineligible(symbol, info, expected):
    result = classify(symbol, info)
    assert not result.eligible
    assert expected in result.reasons


def test_tradfi_perpetuals_are_ineligible_by_contract_type_underlying_and_subtype():
    gold = classify(
        "XAUUSDT",
        entry(
            "XAUUSDT",
            contract_type="TRADIFI_PERPETUAL",
            underlying_type="COMMODITY",
            subtypes=("TradFi",),
        ),
    )
    assert not gold.eligible
    assert set(gold.reasons) >= {
        "direct-non-crypto-base",
        "contract-type-not-perpetual",
        "forbidden-underlying-type",
        "forbidden-underlying-subtype:tradfi",
    }
    stock = classify(
        "TSLAUSDT",
        entry(
            "TSLAUSDT",
            contract_type="TRADIFI_PERPETUAL",
            underlying_type="EQUITY",
            subtypes=("TradFi",),
        ),
    )
    assert not stock.eligible
    assert "forbidden-underlying-type" in stock.reasons
    # An underlying type the forbidden list does not name is still not COIN.
    hong_kong = classify(
        "HK700USDT",
        entry(
            "HK700USDT",
            contract_type="TRADIFI_PERPETUAL",
            underlying_type="HK_EQUITY",
            subtypes=("TradFi",),
        ),
    )
    assert "underlying-type-not-coin" in hong_kong.reasons
    pre_ipo = classify(
        "OPENAIUSDT",
        entry(
            "OPENAIUSDT",
            contract_type="TRADIFI_PERPETUAL",
            underlying_type="PREMARKET",
            subtypes=("Pre-IPO", "TradFi"),
        ),
    )
    assert "forbidden-underlying-subtype:preipo" in pre_ipo.reasons


def test_index_perpetuals_are_ineligible():
    result = classify(
        "BTCDOMUSDT", entry("BTCDOMUSDT", underlying_type="INDEX", subtypes=("Index", "Crypto"))
    )
    assert not result.eligible
    assert "forbidden-underlying-type" in result.reasons


def test_other_margins_and_quotes_and_a_mismatched_base_are_ineligible():
    assert (
        "quote-asset-not-usdt"
        in classify("BTCUSDT", entry("BTCUSDT", quote="USDC", margin="USDC")).reasons
    )
    assert "margin-asset-not-usdt" in classify("BTCUSDT", entry("BTCUSDT", margin="BTC")).reasons
    assert "base-asset-mismatch" in classify("BTCUSDT", entry("BTCUSDT", base="WBTC")).reasons
    assert "symbol-mismatch" in classify("BTCUSDT", entry("ETHUSDT")).reasons
    assert "symbol-format" in classify("BTCUSDC", entry("BTCUSDC", quote="USDC")).reasons


def test_malformed_subtypes_are_reasons_not_crashes():
    info = entry("BTCUSDT")
    info["underlyingSubType"] = "Layer-1"
    assert "underlying-subtypes-not-list" in classify("BTCUSDT", info).reasons


def test_an_unreviewed_archive_only_symbol_stops_the_build():
    with pytest.raises(UnreviewedSymbolError, match="NEVERSEENUSDT"):
        classify("NEVERSEENUSDT", None)


def test_a_reviewed_archive_only_symbol_is_classified_by_its_review():
    tomo = classify("TOMOUSDT", None)
    assert tomo == Classification(symbol="TOMOUSDT", eligible=True, reasons=())
    index = classify("DOTECOUSDT", None)
    assert not index.eligible
    assert index.reasons == ("reviewed-non-crypto",)


def test_every_review_names_a_usdt_symbol_with_a_note_and_the_two_reviews_are_disjoint():
    for reviews in (REVIEWED_ARCHIVE_ONLY, REVIEWED_ARCHIVE_ONLY_NON_CRYPTO):
        for symbol, note in reviews.items():
            assert symbol.endswith("USDT") and symbol.isascii()
            assert isinstance(note, str) and len(note) > 20
    assert not set(REVIEWED_ARCHIVE_ONLY) & set(REVIEWED_ARCHIVE_ONLY_NON_CRYPTO)


def test_the_reviews_cover_every_archive_only_symbol_v6_reviewed():
    # V6 reviewed these 26 delisted contracts as native crypto (REVIEWED_ARCHIVE_ONLY_CRYPTO).
    v6 = _literal(
        REPO / "src/crypto_trade/tournament/pure_crypto_universe_v6.py",
        "REVIEWED_ARCHIVE_ONLY_CRYPTO",
    )
    assert v6 <= set(REVIEWED_ARCHIVE_ONLY)


def test_is_eligible_usdt_perpetual_applies_the_name_rules():
    assert is_eligible_usdt_perpetual("BTCUSDT")
    assert is_eligible_usdt_perpetual("1000PEPEUSDT")
    assert not is_eligible_usdt_perpetual("USDT")
    assert not is_eligible_usdt_perpetual("BTCUSDC")
    assert not is_eligible_usdt_perpetual("USDCUSDT")
    assert not is_eligible_usdt_perpetual("PAXGUSDT")
    assert not is_eligible_usdt_perpetual("BNBUPUSDT")
    # Exact bases, never suffixes: JUP and SYRUP end in "UP" and are native tokens.
    assert is_eligible_usdt_perpetual("JUPUSDT")
    assert is_eligible_usdt_perpetual("SYRUPUSDT")


# --- parity with the forked sources ---------------------------------------------------------------


def _literal(path: Path, name: str) -> frozenset[str]:
    """The string elements of the module-level ``name = frozenset({...})`` in ``path``."""

    fixture = REPO / "tests/fixtures/top40v8/classification-golden.json"
    sources = json.loads(fixture.read_text())["sources"]
    return frozenset(sources[path.name]["constants"][name])


@pytest.mark.parametrize(
    "name",
    [
        "STABLE_BASES",
        "NON_CRYPTO_BASES",
        "LEVERAGED_BASES",
        "FORBIDDEN_UNDERLYING_TYPES",
        "FORBIDDEN_UNDERLYING_SUBTYPES",
    ],
)
def test_copied_constants_equal_the_v6_pure_crypto_source(name):
    source = _literal(REPO / "src/crypto_trade/tournament/pure_crypto_universe_v6.py", name)
    assert getattr(cls, name) == source


@pytest.mark.parametrize("name", ["STABLE_BASES", "NON_CRYPTO_BASES", "LEVERAGED_BASES"])
def test_the_v6_pure_crypto_sets_contain_the_older_data_py_name_sets(name):
    # is_eligible_usdt_perpetual is copied onto the V6 sets, which contain data.py's own.
    older = _literal(REPO / "src/crypto_trade/tournament/data.py", name)
    assert older <= getattr(cls, name)


def test_classification_imports_nothing_outside_v8():
    tree = ast.parse(Path(cls.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("crypto_"):
            assert node.module.startswith("crypto_trade.tournament.v8")
        if isinstance(node, ast.Import):
            assert not any(alias.name.startswith("crypto_trade") for alias in node.names)


@pytest.mark.skipif(not V6_EXCHANGE_INFO.is_file(), reason="the V6 worktree is not beside this one")
def test_every_tradfi_contract_in_the_frozen_v6_exchange_info_is_ineligible():
    symbols = json.loads(V6_EXCHANGE_INFO.read_text(encoding="utf-8"))["symbols"]
    tradfi = [item for item in symbols if item["contractType"] == "TRADIFI_PERPETUAL"]
    assert len(tradfi) >= 150
    for item in tradfi:
        assert not classify(item["symbol"], item).eligible, item["symbol"]
    for item in symbols:
        if item["underlyingType"] != "COIN":
            assert not classify(item["symbol"], item).eligible, item["symbol"]


# --- the contracts table --------------------------------------------------------------------------


def _bars(rows: list[tuple[str, str, float]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=["symbol", "open_time", "volume"])
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True).astype("datetime64[us, UTC]")
    frame["symbol"] = frame["symbol"].astype("str")
    return frame


def _ms(text: str) -> int:
    return int(pd.Timestamp(text, tz="UTC").value // 1_000_000)


def test_contracts_frame_is_canonical_and_onboards_at_the_tickers_first_life():
    bars = _bars(
        [
            ("BTCUSDT", "2020-01-01 00:00", 5.0),
            ("BTCUSDT", "2020-01-01 01:00", 4.0),
            # A relisted ticker: exchangeInfo carries the new contract's onboard date.
            ("CTKUSDT", "2020-11-19 07:00", 1.0),
            ("CTKUSDT", "2024-04-01 08:00", 1.0),
            ("CTKUSDT", "2025-04-30 10:00", 2.0),
            ("CTKUSDT", "2025-04-30 11:00", 0.0),
            # Archive-only, reviewed as native crypto.
            ("TOMOUSDT", "2020-10-12 07:00", 3.0),
            ("TOMOUSDT", "2023-11-14 08:00", 3.0),
            ("TOMOUSDT", "2023-11-14 09:00", 0.0),
            ("PAXGUSDT", "2021-01-01 00:00", 1.0),
        ]
    )
    exchange_info = {
        "symbols": [
            entry("BTCUSDT", onboard_ms=_ms("2019-09-25 08:00")),
            entry("CTKUSDT", onboard_ms=_ms("2025-04-30 10:15")),
            entry("PAXGUSDT", subtypes=("RWA",), onboard_ms=_ms("2020-12-30 00:00")),
        ]
    }
    frame = contracts_frame(bars, [exchange_info])
    validate_frame("contracts", frame)
    rows = frame.set_index("symbol")
    assert list(frame["symbol"]) == ["BTCUSDT", "CTKUSDT", "PAXGUSDT", "TOMOUSDT"]
    assert rows.loc["BTCUSDT", "onboard_time"] == pd.Timestamp("2019-09-25 08:00", tz="UTC")
    assert rows.loc["CTKUSDT", "onboard_time"] == pd.Timestamp("2020-11-19 07:00", tz="UTC")
    assert rows.loc["TOMOUSDT", "onboard_time"] == pd.Timestamp("2020-10-12 07:00", tz="UTC")
    assert rows.loc["CTKUSDT", "last_real_bar"] == pd.Timestamp("2025-04-30 10:00", tz="UTC")
    assert rows.loc["TOMOUSDT", "last_real_bar"] == pd.Timestamp("2023-11-14 08:00", tz="UTC")
    assert rows.loc["CTKUSDT", "first_bar"] == pd.Timestamp("2020-11-19 07:00", tz="UTC")
    assert rows["archive_only"].to_dict() == {
        "BTCUSDT": False,
        "CTKUSDT": False,
        "PAXGUSDT": False,
        "TOMOUSDT": True,
    }
    assert rows.loc["TOMOUSDT", "base"] == "TOMO"
    assert bool(rows.loc["BTCUSDT", "eligible"]) and rows.loc["BTCUSDT", "reasons"] == ""
    assert not rows.loc["PAXGUSDT", "eligible"]
    assert rows.loc["PAXGUSDT", "reasons"] == "direct-non-crypto-base"


def test_contracts_frame_reads_older_exchange_info_copies_after_the_first():
    bars = _bars([("OLDUSDT", "2021-01-01 00:00", 1.0)])
    newer = {"symbols": [entry("BTCUSDT")]}
    older = {"symbols": [entry("OLDUSDT", onboard_ms=_ms("2020-12-31 00:00"))]}
    frame = contracts_frame(bars, [newer, older])
    assert not frame["archive_only"].iat[0]
    assert frame["onboard_time"].iat[0] == pd.Timestamp("2020-12-31", tz="UTC")


def test_contracts_frame_stops_on_an_unreviewed_archive_only_symbol():
    bars = _bars([("NEVERSEENUSDT", "2021-01-01 00:00", 1.0)])
    with pytest.raises(UnreviewedSymbolError, match="NEVERSEENUSDT"):
        contracts_frame(bars, [{"symbols": [entry("BTCUSDT")]}])
