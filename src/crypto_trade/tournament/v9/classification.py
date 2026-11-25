"""Top-40 V9 contract classification and the canonical ``contracts`` table (spec §5 step 1; Task 7).

A contract may enter a universe only if it is a native crypto USDT-margined perpetual. The rules
are V6's pure-crypto rules, copied here (V9 imports nothing outside ``tournament.v9``):

- **Name rules** (``symbol_policy_violations``, ``is_eligible_usdt_perpetual``): an exact NFC
  letter/number ``<BASE>USDT`` symbol whose base is not a stablecoin, a direct non-crypto exposure
  (tokenised gold and other commodities) or a leveraged token. Bases match exactly, never by suffix:
  JUP and SYRUP
  end in "UP" and are native tokens.
- **Contract rules** (``current_contract_violations``), from the contract's exchangeInfo entry:
  ``contractType`` PERPETUAL, ``underlyingType`` COIN, USDT quote and margin, the symbol's own base,
  and no forbidden ``underlyingSubType``. The roughly 200 ``TRADIFI_PERPETUAL`` contracts (stocks,
  commodities, FX, pre-IPO) fail on type, underlying and subtype. Index perpetuals (BTCDOM, ALL,
  DEFI) fail on their INDEX underlying. Binance's ``RWA`` subtype is a crypto sector label, so it
  is not forbidden: tokenised gold (PAXG, XAUT) fails on its base instead.

A contract that has left exchangeInfo (delisted long enough ago) is **archive-only**: it has bars
but no entry to check. Each must be reviewed by hand, in ``REVIEWED_ARCHIVE_ONLY`` (native crypto)
or ``REVIEWED_ARCHIVE_ONLY_NON_CRYPTO`` (index contracts). An unreviewed one stops the build
(``UnreviewedSymbolError``).

``contracts_frame`` builds one independently classified row per reconciled instrument life.
Metadata is versioned by its instrument onboarding: a newer reused ticker's stock metadata
cannot describe its older crypto life. Historical lives without matching public metadata fail
closed. The organizer supplies older raw snapshots explicitly; the build pins those inputs.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import SPECS, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.sdk.identifiers import validate_contract_symbol

# Forked from src/crypto_trade/tournament/pure_crypto_universe_v6.py @ 0490bfd7 (constants L73-262:
# STABLE_BASES, NON_CRYPTO_BASES, LEVERAGED_BASES, FORBIDDEN_UNDERLYING_TYPES and
# FORBIDDEN_UNDERLYING_SUBTYPES copied unchanged; REVIEWED_ARCHIVE_ONLY_CRYPTO became the annotated
# REVIEWED_ARCHIVE_ONLY below; the snapshot file bindings and the amendment machinery are dropped).

# Exact bases, never suffixes. Exact matching avoids rejecting legitimate native crypto tokens
# such as S, M, FRAX, ENA, SKY, STBL, USUAL, and RESOLV.
STABLE_BASES = frozenset(
    {
        "ALUSD",
        "BFUSD",
        "BUSD",
        "CEUR",
        "CRVUSD",
        "CUSD",
        "DAI",
        "DOLA",
        "EURC",
        "EURS",
        "FDUSD",
        "FRXUSD",
        "GHO",
        "GUSD",
        "HUSD",
        "LUSD",
        "MIM",
        "MUSD",
        "OUSD",
        "PYUSD",
        "RLUSD",
        "SFRXUSD",
        "SUSD",
        "SUSDE",
        "TUSD",
        "USDC",
        "USDD",
        "USDE",
        "USD0",
        "USD1",
        "USDJ",
        "USDP",
        "USDQ",
        "USDS",
        "USDT",
        "USDTB",
        "USDX",
        "UST",
        "USTC",
        "XUSD",
    }
)

# Direct economic exposures that Binance has classified as COIN at least once. The subtype and
# underlying-type checks remain primary for newly listed TradFi contracts; this exact base list is
# a defense against tokenized commodities and classification drift.
NON_CRYPTO_BASES = frozenset(
    {
        "BZ",
        "CL",
        "COPPER",
        "NATGAS",
        "PAXG",
        "XAG",
        "XAU",
        "XAUT",
        "XPD",
        "XPT",
    }
)

LEVERAGED_BASES = frozenset(
    {
        "1INCHDOWN",
        "1INCHUP",
        "AAVEDOWN",
        "AAVEUP",
        "ADADOWN",
        "ADAUP",
        "BCHDOWN",
        "BCHUP",
        "BNBDOWN",
        "BNBUP",
        "BTCDOWN",
        "BTCUP",
        "DOTDOWN",
        "DOTUP",
        "EOSDOWN",
        "EOSUP",
        "ETHBEAR",
        "ETHBULL",
        "ETHDOWN",
        "ETHUP",
        "FILDOWN",
        "FILUP",
        "LINKDOWN",
        "LINKUP",
        "LTCDOWN",
        "LTCUP",
        "SUSHIDOWN",
        "SUSHIUP",
        "SXPDOWN",
        "SXPUP",
        "TRXDOWN",
        "TRXUP",
        "UNIDOWN",
        "UNIUP",
        "XLMDOWN",
        "XLMUP",
        "XRPDOWN",
        "XRPUP",
        "YFIDOWN",
        "YFIUP",
    }
)

FORBIDDEN_UNDERLYING_TYPES = frozenset(
    {
        "COMMODITY",
        "EQUITY",
        "ETF",
        "FOREX",
        "INDEX",
        "KR_EQUITY",
        "METAL",
        "PREMARKET",
        "STOCK",
        "TRADFI",
    }
)

# Binance's ``RWA`` subtype is a crypto sector label as well as a possible source of ambiguity.
# It is intentionally not forbidden: native protocol tokens such as CFG and MANTRA remain crypto.
# Direct commodity-backed tokens are rejected by NON_CRYPTO_BASES, and direct TradFi contracts
# fail the exact PERPETUAL/COIN requirements before subtype inspection.
FORBIDDEN_UNDERLYING_SUBTYPES = frozenset(
    {
        "commodity",
        "equity",
        "etf",
        "forex",
        "fx",
        "index",
        "metal",
        "metals",
        "preipo",
        "preciousmetal",
        "stock",
        "tradfi",
    }
)


def _contract_base(symbol: object) -> str | None:
    try:
        return validate_contract_symbol(symbol)[:-4]
    except ValueError:
        return None


# Delisted contracts absent from exchangeInfo, reviewed by hand as native crypto tokens. The first
# 26 are V6's REVIEWED_ARCHIVE_ONLY_CRYPTO; AERGO and BTCST are added. Each note names the token
# and the notice (CMS article code prefix, kept in data/top40v9/raw/notices) that settled it.
REVIEWED_ARCHIVE_ONLY: Mapping[str, str] = {
    "1000BTTCUSDT": "BitTorrent (new BTT) in 1000-unit contracts; delisted 2022-04-11 09:00, "
    "notice 4baf8d70.",
    "AERGOUSDT": "Aergo, a layer-1 token; delisted 2025-03-27 09:00 (notice db7ad1c7), relisted, "
    "delisted again 2026-07-24 06:30 (notice f0e3fc83).",
    "AKROUSDT": "Akropolis, a DeFi token; delisted 2022-05-27 07:00 (notice d1cb9596 revised by "
    "185001cd).",
    "ANCUSDT": "Anchor Protocol, a Terra DeFi token; delisted 2022-05-13 04:00, notice 0bfb6cfd.",
    "ANTUSDT": "Aragon, a DAO-tooling token; delisted 2024-04-01 09:00, notice ce74360a.",
    "AUDIOUSDT": "Audius, a music-streaming protocol token; delisted 2024-05-16 09:00, "
    "notice cb525a5f.",
    "BDXNUSDT": "Bondex, a web3 talent-network token; delisted 2026-03-17 09:00, notice f6ebc17e.",
    "BTCSTUSDT": "BTC Standard Hashrate Token; settled 2021-03-12 02:00 for its 1:10 "
    "redenomination, notice 2c08ba9e.",
    "BTSUSDT": "BitShares, a layer-1 token; delisted 2022-08-18 09:00, notice 90498d8e.",
    "BTTUSDT": "BitTorrent (old BTT); settled 2022-01-14 02:00 for its migration to BTTC, "
    "notice 2722e6da.",
    "BZRXUSDT": "bZx Protocol; settled 2021-12-19 02:00 for its swap to OOKI, notice dff27dc6.",
    "COCOSUSDT": "Cocos-BCX; settled 2023-05-25 09:00 for its swap to COMBO, notice 45852dc1.",
    "DODOUSDT": "DODO, a DEX token; delisted 2022-05-27 09:00, notice d1cb9596.",
    "EOSUSDT": "EOS, a layer-1 token; settled 2025-05-21 09:00 for its swap to Vaulta (A), "
    "notice 1e89a9ca.",
    "FRONTUSDT": "Frontier; settled 2024-08-23 09:00 for its swap to Self Chain (SLF), "
    "notice 3ab5488a.",
    "GALUSDT": "Galxe; settled 2024-07-11 09:00 for its swap to Gravity (G), notice 27449abd.",
    "HNTUSDT": "Helium, a wireless-network token; delisted 2023-03-20 09:00, notice f1a8aa29.",
    "KEEPUSDT": "Keep Network; settled 2022-02-15 02:00 for its merge with NU into T, "
    "notice 96698a6a.",
    "LENDUSDT": "Aave's LEND; settled 2020-10-10 00:00 for its swap to AAVE, notice 17595222.",
    "LUNAUSDT": "Terra (now LUNC), a layer-1 token; delisted 2022-05-12 15:30 in the Terra "
    "collapse, notice ef3ce76d.",
    "MATICUSDT": "Polygon; settled 2024-09-04 09:00 for its swap to POL, notice 6a6de383.",
    "MBLUSDT": "MovieBloc, a film-distribution token; delisted 2024-05-13 09:00, notice a58cc13f.",
    "NUUSDT": "NuCypher; settled 2022-02-15 02:00 for its merge with KEEP into T, notice 96698a6a.",
    "RNDRUSDT": "Render; settled 2024-07-16 09:00 for its swap to RENDER, notice d1f2ae8d.",
    "SRMUSDT": "Serum, a Solana DEX token; delisted 2022-11-15 04:30 after FTX, notice 9a667666.",
    "SXPUSDT": "Solar (formerly Swipe), a layer-1 token; delisted 2025-12-05 09:00, "
    "notice 746056ce.",
    "TOMOUSDT": "TomoChain; settled 2023-11-14 09:00 for its rebranding to Viction (VIC), "
    "notice 034eee22.",
    "YFIIUSDT": "DFI.Money, a DeFi token; delisted 2022-04-12 09:00, notice 4baf8d70.",
}

# Archive-only contracts reviewed as not native crypto: composite index perpetuals (V6's
# _KNOWN_ARCHIVE_ONLY_INDEXES in tournament/snapshot.py @ 0490bfd7, plus DEFI, whose exchangeInfo
# entry says INDEX while it lasts).
REVIEWED_ARCHIVE_ONLY_NON_CRYPTO: Mapping[str, str] = {
    "BLUEBIRDUSDT": "Bluebird composite index (social tokens); delisted 2024-03-26 09:00, "
    "notice 673183dd.",
    "DEFIUSDT": "DeFi composite index (underlyingType INDEX); delisted 2025-08-11 09:00, "
    "notice 21e399dc.",
    "DOTECOUSDT": "Polkadot-ecosystem composite index; delisted 2021-02-19 09:00, notice b2871bc4.",
    "FOOTBALLUSDT": "Football fan-token composite index; delisted 2024-03-26 09:00, "
    "notice 673183dd.",
}


class UnreviewedSymbolError(RuntimeError):
    """An archive-only contract (bars, but no exchangeInfo entry) that nobody reviewed."""


class MissingLifeMetadataError(UnreviewedSymbolError):
    """No suitable metadata exists; a source-bound independent identity review may supplement it."""


class MetadataOnboardTimeConflictError(UnreviewedSymbolError):
    """A metadata onboarding falls inside the observed, unreconciled trading life."""


ONBOARD_TIME_DISCREPANCY_KIND = "official_launch_onboard_time_discrepancy"


@dataclasses.dataclass(frozen=True)
class Classification:
    symbol: str
    eligible: bool
    reasons: tuple[str, ...]  # empty when eligible


@dataclasses.dataclass(frozen=True)
class ContractLife:
    """A reconciled life, with the preceding settlement bounding a new instrument identity."""

    name: str
    start: pd.Timestamp | None = None
    end: pd.Timestamp | None = None
    prior_settlement: pd.Timestamp | None = None


def _normalize_classification(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


# Forked from src/crypto_trade/tournament/pure_crypto_universe_v6.py @ 0490bfd7 (unchanged:
# symbol_policy_violations L417, _subtype_violations and current_contract_violations L454).
def symbol_policy_violations(symbol: object) -> tuple[str, ...]:
    """Return deterministic name-level reasons that a symbol is not a pure crypto USDT pair."""

    base = _contract_base(symbol)
    if base is None:
        return ("symbol-format",)
    reasons: list[str] = []
    if base in STABLE_BASES:
        reasons.append("stablecoin-base")
    if base in LEVERAGED_BASES:
        reasons.append("leveraged-token-base")
    if base in NON_CRYPTO_BASES:
        reasons.append("direct-non-crypto-base")
    return tuple(reasons)


def _subtype_violations(raw: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not isinstance(raw, list):
        return (), ("underlying-subtypes-not-list",)
    normalized: list[str] = []
    reasons: list[str] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, str) or not value or value != value.strip() or not value.isascii():
            reasons.append("underlying-subtype-invalid")
            continue
        token = _normalize_classification(value)
        if not token or token in seen:
            reasons.append("underlying-subtype-invalid")
            continue
        seen.add(token)
        normalized.append(token)
        if token in FORBIDDEN_UNDERLYING_SUBTYPES:
            reasons.append(f"forbidden-underlying-subtype:{token}")
    return tuple(normalized), tuple(reasons)


def current_contract_violations(
    contract: Mapping[str, Any], *, expected_symbol: str | None = None
) -> tuple[str, ...]:
    """Return exact reasons a current exchangeInfo contract is not native crypto."""

    symbol = contract.get("symbol")
    reasons = list(symbol_policy_violations(symbol))
    if expected_symbol is not None and symbol != expected_symbol:
        reasons.append("symbol-mismatch")
    base = _contract_base(symbol)
    if contract.get("contractType") != "PERPETUAL":
        reasons.append("contract-type-not-perpetual")
    underlying_type = contract.get("underlyingType")
    if underlying_type != "COIN":
        normalized = str(underlying_type).upper()
        reason = (
            "forbidden-underlying-type"
            if normalized in FORBIDDEN_UNDERLYING_TYPES
            else "underlying-type-not-coin"
        )
        reasons.append(reason)
    if contract.get("quoteAsset") != "USDT":
        reasons.append("quote-asset-not-usdt")
    if contract.get("marginAsset") != "USDT":
        reasons.append("margin-asset-not-usdt")
    if base is not None and contract.get("baseAsset") != base:
        reasons.append("base-asset-mismatch")
    _normalized, subtype_reasons = _subtype_violations(contract.get("underlyingSubType"))
    reasons.extend(subtype_reasons)
    return tuple(dict.fromkeys(reasons))


# Forked from src/crypto_trade/tournament/data.py @ 0490bfd7 (is_eligible_usdt_perpetual L78; it
# reads the V6 pure-crypto sets above, which contain data.py's own STABLE, NON_CRYPTO and LEVERAGED
# sets; the tests check the containment).
def is_eligible_usdt_perpetual(symbol: str) -> bool:
    """Apply deterministic name-level exclusions before point-in-time liquidity selection."""

    return not symbol_policy_violations(symbol)


def _name_reasons(symbol: str) -> list[str]:
    reasons = list(symbol_policy_violations(symbol))
    if not reasons and not is_eligible_usdt_perpetual(symbol):
        reasons.append("symbol-format")  # unreachable while the two rules agree; kept fail-closed
    return reasons


def classify(symbol: str, exchange_info_entry: Mapping[str, object] | None) -> Classification:
    """Whether ``symbol`` is a native crypto USDT perpetual, with every reason it is not.

    ``exchange_info_entry`` is the contract's exchangeInfo object, or ``None`` for an archive-only
    contract. An archive-only contract must be in ``REVIEWED_ARCHIVE_ONLY`` (eligible unless a name
    rule says otherwise) or ``REVIEWED_ARCHIVE_ONLY_NON_CRYPTO`` (never eligible); any other raises
    ``UnreviewedSymbolError``.
    """

    if exchange_info_entry is None:
        reasons = _name_reasons(symbol)
        if symbol in REVIEWED_ARCHIVE_ONLY_NON_CRYPTO:
            reasons.append("reviewed-non-crypto")
        elif symbol not in REVIEWED_ARCHIVE_ONLY:
            raise UnreviewedSymbolError(
                f"{symbol} is archive-only (no exchangeInfo entry) and has not been reviewed: add "
                "it to REVIEWED_ARCHIVE_ONLY (native crypto) or REVIEWED_ARCHIVE_ONLY_NON_CRYPTO "
                "in tournament/v9/classification.py, with the evidence"
            )
    else:
        reasons = list(current_contract_violations(exchange_info_entry, expected_symbol=symbol))
        if symbol in REVIEWED_ARCHIVE_ONLY_NON_CRYPTO:
            reasons.append("reviewed-non-crypto")
        reasons.extend(reason for reason in _name_reasons(symbol) if reason not in reasons)
    unique = tuple(dict.fromkeys(reasons))
    return Classification(symbol=symbol, eligible=not unique, reasons=unique)


# --- the contracts table --------------------------------------------------------------------------


def exchange_index(exchange_info: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """``{symbol: entry}`` for a raw exchangeInfo payload (an object with a ``symbols`` list)."""

    entries = exchange_info.get("symbols") if isinstance(exchange_info, Mapping) else None
    if not isinstance(entries, list):
        raise ValueError("an exchangeInfo payload needs a 'symbols' list")
    index: dict[str, Mapping[str, Any]] = {}
    for item in entries:
        if not isinstance(item, Mapping) or not isinstance(item.get("symbol"), str):
            raise ValueError(f"an exchangeInfo entry has no symbol: {item!r:.200}")
        if item["symbol"] in index:
            raise ValueError(f"exchangeInfo lists {item['symbol']} twice")
        index[item["symbol"]] = item
    return index


def _epoch_ms(value: object, what: str) -> pd.Timestamp:
    if isinstance(value, bool) or not isinstance(value, int | np.integer):
        raise ValueError(f"{what} is not an integer epoch in ms: {value!r}")
    return pd.Timestamp(int(value) * 1000, unit="us", tz="UTC")


def _life_metadata(symbol, versions, life, first, last):
    """Select an onboarded instrument version, never a later reused ticker's metadata."""
    candidates = {}
    for source, info in versions:
        onboard = _epoch_ms(info.get("onboardDate"), f"{symbol} onboardDate")
        if life.end is not None and onboard >= life.end:
            continue
        if life.prior_settlement is not None and onboard <= life.prior_settlement:
            continue
        # Hourly bars cover a launch partway through their opening hour.
        if onboard.floor("h") > first.floor("h"):
            if not pd.isna(last) and onboard.floor("h") <= last.floor("h"):
                raise MetadataOnboardTimeConflictError(
                    f"{symbol}: a new instrument onboarded at {onboard} inside life "
                    f"{life.name}; reconcile and split its lives before classification"
                )
            continue
        verdict = classify(symbol, info)
        identity = (str(info.get("baseAsset", "")), verdict.eligible, verdict.reasons)
        previous = candidates.get(onboard)
        if previous is not None and previous[3] != identity:
            raise UnreviewedSymbolError(
                f"{symbol}: conflicting classification metadata for instrument onboarding "
                f"{onboard}; an explicit historical evidence review is required"
            )
        candidates.setdefault(onboard, (source, info, verdict, identity))
    if not candidates:
        raise MissingLifeMetadataError(
            f"{symbol}: no historical metadata identifies life {life.name} at {first}; "
            "supply a verified public exchangeInfo copy for this instrument"
        )
    onboard = max(candidates)
    source, info, verdict, _identity = candidates[onboard]
    return source, info, verdict, onboard


def _metadata_onboard_discrepancy(symbol, versions, life, first_positive, last):
    """Retain unanimous native metadata; independently reviewed evidence may correct time only."""
    if pd.isna(first_positive) or pd.isna(last):
        raise UnreviewedSymbolError("onboard-time review requires actual positive trading")
    applicable = []
    evidence = []
    for source, info in versions:
        onboard = _epoch_ms(info.get("onboardDate"), f"{symbol} onboardDate")
        if life.end is not None and onboard >= life.end:
            continue
        if life.prior_settlement is not None and onboard <= life.prior_settlement:
            continue
        verdict = classify(symbol, info)
        if not verdict.eligible:
            raise UnreviewedSymbolError(
                "onboard-time review cannot override a metadata classification or exclusion"
            )
        identity = tuple(
            info.get(key)
            for key in ("baseAsset", "contractType", "underlyingType", "quoteAsset", "marginAsset")
        )
        applicable.append((source, info, verdict, onboard, identity))
        evidence.append(
            dict(
                metadata_input=source,
                onboard_time=onboard.isoformat(),
                base=info.get("baseAsset"),
                contract_type=info.get("contractType"),
                underlying_type=info.get("underlyingType"),
                underlying_subtypes=info.get("underlyingSubType"),
                quote_asset=info.get("quoteAsset"),
                margin_asset=info.get("marginAsset"),
                eligible=verdict.eligible,
                reasons=list(verdict.reasons),
            )
        )
    if (
        not applicable
        or len({row[3] for row in applicable}) != 1
        or len({row[4] for row in applicable}) != 1
    ):
        raise UnreviewedSymbolError(
            "onboard-time review requires one unchanged native instrument across metadata versions"
        )
    source, info, verdict, onboard, _identity = applicable[0]
    if not first_positive.floor("h") < onboard.floor("h") <= last.floor("h"):
        raise UnreviewedSymbolError(
            "onboard-time review requires a genuine metadata conflict inside positive trading"
        )
    return source, info, verdict, onboard, evidence


def contracts_frame(
    bars_1h: pd.DataFrame,
    exchange_infos: Sequence[Mapping[str, Any]],
    *,
    lives: Mapping[str, Sequence[ContractLife]] | None = None,
    identity_reviews=None,
    on_classified: Callable[[Mapping[str, Any]], None] | None = None,
) -> pd.DataFrame:
    """The canonical ``contracts`` table for every symbol in ``bars_1h``.

    ``bars_1h`` needs ``symbol``, ``open_time`` (µs UTC) and ``volume``. ``exchange_infos`` are raw
    exchangeInfo payloads, newest first. Every onboarding is a distinct instrument version.
    Reconciled ``lives`` permit independent classifications of a reused ticker; the latest stock
    contract cannot classify earlier crypto bars. Missing or conflicting historical versions
    stop the build. A ticker absent from every snapshot retains the existing archive-only review
    requirement; that ticker-level review cannot identify multiple instrument lives.
    """

    for column in ("symbol", "open_time", "volume"):
        if column not in bars_1h.columns:
            raise ValueError(f"bars_1h lacks the column {column!r}")
    if not isinstance(bars_1h["open_time"].dtype, pd.DatetimeTZDtype):
        raise ValueError("bars_1h open_time must be tz-aware UTC")
    indexes = [exchange_index(payload) for payload in exchange_infos]
    frame = pd.DataFrame(
        {
            "symbol": bars_1h["symbol"].astype("str"),
            "open_time": bars_1h["open_time"].dt.tz_convert("UTC").astype(TIMESTAMP),
            "traded": bars_1h["volume"].to_numpy(dtype=np.float64) > 0,
        }
    )
    rows = []
    for symbol in sorted(frame["symbol"].unique()):
        ticker_bars = frame[frame["symbol"] == symbol]
        versions = [
            (number, index[symbol]) for number, index in enumerate(indexes) if symbol in index
        ]
        ticker_lives = tuple((lives or {}).get(symbol, (ContractLife(symbol),)))
        if not versions and len(ticker_lives) > 1 and identity_reviews is None:
            raise UnreviewedSymbolError(
                f"{symbol}: a ticker-level archive review cannot identify its separate lives"
            )
        for life in ticker_lives:
            selected = ticker_bars
            if life.start is not None:
                selected = selected[selected["open_time"] >= life.start]
            if life.end is not None:
                selected = selected[selected["open_time"] < life.end]
            if selected.empty:
                continue
            first_bar = selected["open_time"].min()
            last_bar = selected.loc[selected["traded"], "open_time"].max()
            source = None
            reviewed = None
            if versions:
                try:
                    source, info, verdict, onboard = _life_metadata(
                        symbol, versions, life, first_bar, last_bar
                    )
                except MetadataOnboardTimeConflictError:
                    if identity_reviews is None:
                        raise
                    reviewed = identity_reviews.resolve(symbol, life, metadata_time=True)
                    first_positive = selected.loc[selected["traded"], "open_time"].min()
                    source, info, verdict, onboard, evidence = _metadata_onboard_discrepancy(
                        symbol,
                        versions,
                        life,
                        first_positive,
                        last_bar,
                    )
                    facts = reviewed["facts"]
                    if (
                        facts["metadata_versions"] != evidence
                        or facts["metadata_onboard_at"] != onboard.isoformat()
                        or pd.Timestamp(facts["publisher_launch_at"]).floor("h")
                        != first_positive.floor("h")
                    ):
                        raise UnreviewedSymbolError(
                            "onboard-time review does not bind these metadata "
                            "or trading observations"
                        )
                    base = str(info.get("baseAsset", ""))
                except MissingLifeMetadataError:
                    if identity_reviews is None:
                        raise
                    reviewed = identity_reviews.resolve(symbol, life)
                else:
                    if identity_reviews is not None and identity_reviews.has(life.name):
                        raise UnreviewedSymbolError(
                            "identity review cannot override suitable metadata"
                        )
                    base = str(info.get("baseAsset", ""))
            else:
                if identity_reviews is not None and (
                    identity_reviews.has(life.name) or len(ticker_lives) > 1
                ):
                    reviewed = identity_reviews.resolve(symbol, life)
                else:
                    verdict = classify(symbol, None)
                    onboard = first_bar
                    base = _contract_base(symbol) or symbol
            if reviewed is not None:
                facts, binding = reviewed["facts"], reviewed["binding"]
                if facts["evidence_kind"] != ONBOARD_TIME_DISCREPANCY_KIND:
                    reasons = _name_reasons(symbol)
                    if symbol in REVIEWED_ARCHIVE_ONLY_NON_CRYPTO:
                        reasons.append("reviewed-non-crypto")
                    verdict = Classification(symbol, not reasons, tuple(dict.fromkeys(reasons)))
                    base = _contract_base(symbol) or symbol
                # A canonical existence gate, with its actual source kind retained below;
                # this is never represented as an exchangeInfo onboardDate.
                onboard = pd.Timestamp(facts["publisher_launch_at"] or facts["preexisting_by"])
                first_bar = pd.Timestamp(binding["first_bar"])
                last_bar = pd.Timestamp(binding["last_positive_bar"])
            if life.start is not None:
                onboard = max(onboard, life.start)
            rows.append(
                {
                    "symbol": life.name,
                    "base": base,
                    "onboard_time": onboard,
                    "first_bar": first_bar,
                    "last_real_bar": last_bar,
                    "eligible": verdict.eligible,
                    "reasons": "; ".join(verdict.reasons),
                    "archive_only": not versions or life.end is not None,
                }
            )
            if on_classified is not None:
                on_classified(
                    dict(
                        symbol=life.name,
                        ticker=symbol,
                        metadata_input=source,
                        metadata_onboard_time=(
                            None
                            if source is None
                            else _epoch_ms(info["onboardDate"], "onboardDate").isoformat()
                        ),
                        eligible=verdict.eligible,
                        reasons=list(verdict.reasons),
                        identity_review=None
                        if reviewed is None
                        else dict(
                            source_kind=reviewed["facts"]["evidence_kind"],
                            publisher_launch_at=reviewed["facts"]["publisher_launch_at"],
                            preexisting_by=reviewed["facts"].get("preexisting_by"),
                            publisher_publication_at=reviewed["facts"]["publisher_publication_at"],
                            review_sha256=identity_reviews.held["sha256"],
                        ),
                    )
                )
    spec = SPECS["contracts"]
    frame = pd.DataFrame(rows, columns=[column for column, _ in spec.columns])
    for column, kind in spec.columns:
        if kind == "ts":
            frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
        elif kind == "str":
            frame[column] = frame[column].astype("str")
        else:
            frame[column] = frame[column].astype(bool)
    return validate_frame("contracts", frame.reset_index(drop=True))
