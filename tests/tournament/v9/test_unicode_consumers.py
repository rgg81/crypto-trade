"""Organizer-only identifier/parser controls; no live market or participant state is read."""

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import classification, lifecycle, source_review
from crypto_trade.tournament.v9.acquire import candidates, notices
from crypto_trade.tournament.v9.desk import common, delist_watch

NAMES = ("哈基米USDT", "币安人生USDT", "我踏马来了USDT", "牛来USDT", "龙虾USDT")


def metadata(symbol, **changes):
    return (
        dict(
            symbol=symbol,
            baseAsset=symbol[:-4],
            quoteAsset="USDT",
            marginAsset="USDT",
            contractType="PERPETUAL",
            underlyingType="COIN",
            underlyingSubType=["Crypto"],
        )
        | changes
    )


def article(body, *, title="Binance Futures Will Delist Contracts"):
    return dict(
        success=True,
        data=dict(code="a" * 32, title=title, publishDate=1792134007611, body=body),
    )


@pytest.mark.parametrize("symbol", [*NAMES, "ÉTOILEUSDT", "ＢＴＣUSDT"])
def test_exact_unicode_contracts_keep_metadata_and_economic_classification(symbol):
    info = metadata(symbol)
    assert classification.classify(symbol, info).eligible
    assert classification.symbol_policy_violations(symbol) == ()
    assert classification.is_eligible_usdt_perpetual(symbol)
    assert candidates.exclusion_reasons(symbol, info) == ()
    assert common.is_usdt_perpetual_symbol(symbol)
    assert common._universe_products([info]) == ({symbol}, set())
    assert not classification.classify(symbol, metadata(symbol, underlyingType="INDEX")).eligible
    assert not classification.classify(symbol, metadata(symbol, marginAsset="USDC")).eligible
    assert not classification.classify(symbol, metadata(symbol, baseAsset="BTC")).eligible
    assert candidates.exclusion_reasons(symbol, metadata(symbol, underlyingType="EQUITY"))


@pytest.mark.parametrize("symbol", ["USDCUSDT", "PAXGUSDT", "BTCUPUSDT"])
def test_unicode_support_does_not_change_exact_economic_exclusions(symbol):
    assert not classification.classify(symbol, metadata(symbol)).eligible
    assert candidates.exclusion_reasons(symbol, metadata(symbol))


@pytest.mark.parametrize(
    "symbol", ["E\u0301TOILEUSDT", "币/安USDT", "币安\u200bUSDT", "币安USDT_260101", "币安usdt"]
)
def test_unsafe_or_noncanonical_raw_spellings_fail_without_renaming(symbol):
    assert classification.symbol_policy_violations(symbol) == ("symbol-format",)
    assert not classification.classify(symbol, metadata(symbol)).eligible
    assert candidates.exclusion_reasons(symbol, metadata(symbol))
    assert not common.is_usdt_perpetual_symbol(symbol)


def test_unicode_life_and_adjudication_names_preserve_exact_identity():
    symbol = NAMES[0]
    resumed = pd.Timestamp("2026-02-28T09:00Z")
    alias = lifecycle.life_name(symbol, resumed)
    assert alias == symbol + "@20260228"
    assert lifecycle.life_ticker(alias) == symbol
    entry = dict(
        symbol=symbol, notice_id="a" * 32, decision="not_a_termination", evidence="fixture source"
    )
    assert lifecycle.check_adjudications([entry])[0]["symbol"] == symbol
    assert lifecycle._adjudicated_id(alias, resumed) == f"adj-{alias}-202602280900"
    for bad in (symbol + "@20260230", symbol + "@２０２６０２２８", "币/安USDT@20260228"):
        with pytest.raises(ValueError):
            lifecycle.life_ticker(bad)


@pytest.mark.parametrize(
    "contracts,expected",
    [
        ("哈基米USDT and 币安人生USDT Perpetual Contracts", NAMES[:2]),
        ("哈基米 and 币安人生 USDT-Margined Perpetual Contracts", NAMES[:2]),
        ("USDⓈ-M 哈基米 and 币安人生 Perpetual Contracts", NAMES[:2]),
        ("哈基米/USDT and 币安人生/ USDT futures contracts", NAMES[:2]),
    ],
)
def test_full_bare_and_slash_futures_references_do_not_swallow_prose(contracts, expected):
    raw = article(
        "Binance Futures will close all positions and conduct an automatic settlement on the "
        f"{contracts} at 2026-10-28 09:00 (UTC)."
    )
    assert tuple(row.symbol for row in notices.parse_article(raw)) == expected


def test_unicode_title_tokens_and_nearest_futures_reference_keep_other_products_separate():
    raw = article(
        "Binance Futures will restrict opening new positions for USDⓈ-M 哈基米USDT "
        "Perpetual Contract. Binance Margin will remove 牛来USDT. At 2026-10-28 09:00 "
        "(UTC), Binance Futures will close all positions and conduct an automatic "
        "settlement on the aforementioned contract. The trading function of "
        "币安人生USDT Perpetual Contract will be unaffected."
    )
    assert [row.symbol for row in notices.parse_article(raw)] == [NAMES[0]]
    raw = article(
        "Binance Futures will close all positions and conduct an automatic settlement on "
        "the contracts of the aforementioned tokens at 2026-10-28 09:00 (UTC).",
        title="Binance Will Delist 哈基米, 币安人生 on 2026-10-30",
    )
    assert [row.symbol for row in notices.parse_article(raw)] == list(NAMES[:2])


def test_unicode_title_only_lifecycle_fallback_and_invalid_boundaries():
    title = "Binance Will Offboard 牛来USDT on 2026-10-28"
    assert notices.has_contract_symbol(title) and notices.is_futures_lifecycle(title)
    assert not delist_watch._FUTURES_TITLE.search(title)
    assert notices._priority(title) == 0
    for bad in ("币安USDT_261001", "E\u0301USDT", "币安USDT\u0301", "币安\u200bUSDT"):
        assert not notices.has_contract_symbol(bad)
    assert (
        notices.parse_article(article("Binance Spot will delist 哈基米USDT on 2026-10-28.")) == []
    )


@pytest.mark.parametrize(
    "expression",
    [
        "'币安人生USDT'",
        "'币安人生'",
        "'币安' + '人生USDT'",
        "'prefix_币安人生USDT_suffix'",
        "'prefix_BTCUSDT_suffix'",
        "'币安人生USDT_suffix'",
        "'BTCUSDT_suffix'",
        "'prefix_币安人生USDT'",
        "'prefix_BTCUSDT'",
    ],
)
def test_source_review_refuses_unicode_full_base_folded_and_embedded_asset_names(expression):
    findings = source_review.review(f"VALUE = {expression}\n", asset_names={"BTC", "币安人生"})
    assert "asset-literal" in {finding.kind for finding in findings}


def test_source_review_keeps_exact_benchmark_role_carveout():
    allowed = source_review.review("ctx.benchmark('BTC', 'close')\n", asset_names={"BTC", "ＢＴＣ"})
    assert "asset-literal" not in {finding.kind for finding in allowed}
    denied = source_review.review(
        "ctx.benchmark('ＢＴＣ', 'close')\n", asset_names={"BTC", "ＢＴＣ"}
    )
    assert "asset-literal" in {finding.kind for finding in denied}
