"""Organizer-only CMS parser samples; no live archives or prior adjudications are read."""

import pytest

from crypto_trade.tournament.v9.acquire.notices import NoticeParseError, parse_article


def article(body, *, title="Binance Will Support a Token Merge and Contract Swap"):
    return dict(
        success=True,
        data=dict(
            code="a" * 32,
            title=title,
            publishDate=1792134007611,
            body=body,
        ),
    )


def test_actual_merge_notice_antecedent_excludes_explicitly_unaffected_contract():
    # Faithful schedule excerpt from public CMS a88495062d5947e895999cf73fa8bce1,
    # current V9 raw SHA256 66220cbfb2930cf5e2d3fd72c21ff2dbb114a2b5d3abddeba139ec7132443943.
    # It is a parser regression, never a participant strategy or a historical-version receipt.
    raw = article(
        "Futures Starting from 2026-10-28 08:30 (UTC), users are not allowed to open new "
        "positions for the USDⓈ-M VELODROMEUSDT Perpetual Futures Contract. "
        "At 2026-10-28 09:00 (UTC), Binance Futures will close all positions and conduct an "
        "automatic settlement on the aforementioned contract(s). The aforementioned "
        "contract(s) will be removed after the settlement is complete. "
        "Binance Funding Rate Arbitrage Bot will close all arbitrage strategies and conduct "
        "an automatic settlement on the VELODROMEUSDT symbol(s). "
        "The trading function of USDⓈ-M AEROUSDT Perpetual Futures Contract will be unaffected.",
        title="Binance Will Support the Velodrome Finance (VELODROME) Token Merge to "
        "Aerodrome (AERO) and the AERO Contract Swap",
    )
    notices = parse_article(raw)
    assert [(notice.symbol, notice.settlement_at.isoformat()) for notice in notices] == [
        ("VELODROMEUSDT", "2026-10-28T09:00:00+00:00")
    ]


def test_nearest_antecedent_preserves_multiple_contracts_without_later_name_contamination():
    raw = article(
        "Binance Futures will restrict opening new positions on USDⓈ-M ALPHAUSDT and "
        "BETAUSDT Perpetual Contracts from 2026-10-28 08:30 (UTC). "
        "At 2026-10-28 09:00 (UTC), Binance Futures will close all positions and conduct "
        "an automatic settlement on the aforementioned contracts. "
        "The trading function of USDⓈ-M GAMMAUSDT Perpetual Contract will be unaffected."
    )
    assert [notice.symbol for notice in parse_article(raw)] == ["ALPHAUSDT", "BETAUSDT"]


def test_no_explicit_prior_antecedent_keeps_loka_style_single_contract_fallback():
    raw = article(
        "Futures Starting from 2026-10-28 08:30 (UTC), users are not allowed to open new "
        "positions for the aforementioned contract(s). At 2026-10-28 09:00 (UTC), Binance "
        "Futures will close all positions and conduct an automatic settlement on the "
        "aforementioned contract(s). Binance Funding Rate Arbitrage Bot will close all "
        "arbitrage strategies and conduct an automatic settlement on the LOKAUSDT symbol(s)."
    )
    assert [notice.symbol for notice in parse_article(raw)] == ["LOKAUSDT"]


def test_title_token_reference_remains_distinct_from_contract_antecedents():
    raw = article(
        "Binance Futures will close all positions and conduct an automatic settlement on "
        "the contracts of the aforementioned tokens at 2026-10-28 09:00 (UTC).",
        title="Binance Will Delist ALPHA, BETA on 2026-10-30",
    )
    assert [notice.symbol for notice in parse_article(raw)] == ["ALPHAUSDT", "BETAUSDT"]


@pytest.mark.parametrize(
    "wording", ["will be unaffected", "will remain unaffected", "is unaffected"]
)
def test_explicit_settlement_and_explicit_unaffected_trading_fail_closed(wording):
    raw = article(
        "Binance Futures will close all positions and conduct an automatic settlement on "
        "the USDⓈ-M ALPHAUSDT Perpetual Contract at 2026-10-28 09:00 (UTC). "
        f"The trading function of USDⓈ-M ALPHAUSDT Perpetual Contract {wording}."
    )
    with pytest.raises(NoticeParseError, match="unaffected Futures trading conflicts"):
        parse_article(raw)


def test_spot_trading_unaffected_does_not_cancel_futures_settlement():
    raw = article(
        "Binance Futures will close all positions and conduct an automatic settlement on "
        "the USDⓈ-M ALPHAUSDT Perpetual Contract at 2026-10-28 09:00 (UTC). "
        "The trading function of ALPHAUSDT Spot Trading Pair will be unaffected."
    )
    assert [notice.symbol for notice in parse_article(raw)] == ["ALPHAUSDT"]


def test_editorial_and_other_product_mentions_are_not_new_contract_antecedents():
    raw = article(
        "Binance Futures will restrict opening new positions on USDⓈ-M ALPHAUSDT "
        "Perpetual Contract from 2026-10-28 08:30 (UTC). "
        "Note: USDⓈ-M BETAUSDT Perpetual Contract has been revised in another announcement. "
        "Binance Funding Rate Arbitrage Bot will change USDⓈ-M GAMMAUSDT Perpetual Contract. "
        "At 2026-10-28 09:00 (UTC), Binance Futures will close all positions and conduct an "
        "automatic settlement on the aforementioned contract."
    )
    assert [notice.symbol for notice in parse_article(raw)] == ["ALPHAUSDT"]
