"""Top-40 V9 candidate symbols: the acquisition margin around every weekly liquidity pool (Task 3).

Archives are fetched for a superset of every symbol the V9 universe could ever admit. For each
decision Monday the pool is the top ``pool_rank`` eligible symbols by median daily quote volume
over the ``trailing_days`` UTC days before that Monday; the candidate set is the union of those
pools over every Monday, plus BTCUSDT and ETHUSDT.

The volumes come from the V6 8h bars (``snapshot-v6`` then ``forward-v6`` in the V6 worktree; where
both hold a bar, the later directory wins). A day's volume is the sum of its bars' quote volume, so
a placeholder bar (the zero-volume bar a dormant contract keeps publishing) adds nothing, and a day
without bars counts as zero: the median always spans the full ``trailing_days`` grid, so a contract
listed a few days before a Monday has a zero median and cannot push a seasoned contract out of the
margin.

Eligibility is a local filter until Task 7's classification exists: names with a stablecoin,
tokenised-gold or leveraged-token base, unsafe or non-USDT names, known index
contracts, and anything exchangeInfo calls ``TRADIFI_PERPETUAL`` or gives a non-``COIN``
underlying. Ranking runs on eligible symbols only, which widens the margin rather than narrowing
it; the provenance names every ineligible symbol that a pool would otherwise have held.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.sdk.identifiers import validate_contract_symbol
from crypto_trade.tournament.v9.windows import mondays

FORCED_SYMBOLS = ("BTCUSDT", "ETHUSDT")
_BAR = pd.Timedelta(hours=8)

# Forked from src/crypto_trade/tournament/data.py @ 0490bfd7 (STABLE_BASES, NON_CRYPTO_BASES and
# LEVERAGED_BASES, unchanged; is_eligible_usdt_perpetual's name rules return reasons below).
STABLE_BASES = frozenset(
    {
        "BUSD",
        "DAI",
        "FDUSD",
        "TUSD",
        "USDC",
        "USDP",
        "USDT",
        # TerraClassicUSD remains a stablecoin base for universe-classification purposes even
        # after its depeg; volatility or a broken peg does not turn it into an alpha asset.
        "USTC",
    }
)
# Binance classifies tokenized precious metals as ``underlyingType=COIN``; the tournament excludes
# them because their economic underlying is not crypto.
NON_CRYPTO_BASES = frozenset({"PAXG", "XAUT"})
# Exact legacy leveraged-token bases; suffix matching would wrongly catch JUP or SYRUP.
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
# Forked from src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_KNOWN_ARCHIVE_ONLY_INDEXES,
# unchanged): composite/index contracts, some already gone from today's exchangeInfo.
INDEX_SYMBOLS = frozenset({"BLUEBIRDUSDT", "BTCDOMUSDT", "DEFIUSDT", "DOTECOUSDT", "FOOTBALLUSDT"})


@dataclasses.dataclass(frozen=True)
class CandidateSet:
    """``symbols`` sorted; ``first_seen`` maps each to the first Monday (ISO date) it was pooled
    (forced symbols that never were: the first Monday of the grid); ``provenance`` says how."""

    symbols: tuple[str, ...]
    first_seen: dict[str, str]
    provenance: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols),
            "first_seen": dict(sorted(self.first_seen.items())),
            "provenance": self.provenance,
        }


def exclusion_reasons(symbol: str, info: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Why ``symbol`` can never be a V9 member (empty if it can), from its name and, when known,
    its exchangeInfo entry. A stand-in for Task 7's classification."""

    reasons: list[str] = []
    try:
        validate_contract_symbol(symbol)
    except ValueError:
        reasons.append("not a USDT perpetual name")
    else:
        base = symbol[: -len("USDT")]
        if not base:
            reasons.append("empty base asset")
        if base in STABLE_BASES:
            reasons.append(f"stablecoin base {base}")
        if base in NON_CRYPTO_BASES:
            reasons.append(f"tokenised commodity base {base}")
        if base in LEVERAGED_BASES:
            reasons.append(f"leveraged-token base {base}")
    if symbol in INDEX_SYMBOLS:
        reasons.append("index contract")
    if info is not None:
        if info.get("contractType") == "TRADIFI_PERPETUAL":
            reasons.append("exchangeInfo contractType TRADIFI_PERPETUAL")
        underlying = info.get("underlyingType")
        if underlying is not None and underlying != "COIN":
            reasons.append(f"exchangeInfo underlyingType {underlying}")
    return tuple(reasons)


def candidate_symbols(
    v6_bars_8h_dirs: Sequence[Path],
    *,
    pool_rank: int,
    trailing_days: int,
    start: str,
    end: str,
    exchange_info: Path | Mapping[str, Any] | None = None,
    forced: Sequence[str] = FORCED_SYMBOLS,
) -> CandidateSet:
    """The union over every Monday in ``[start, end)`` of the top-``pool_rank`` eligible symbols by
    trailing median daily quote volume, plus ``forced``.

    ``v6_bars_8h_dirs`` are directories holding a V6 ``bars.parquet`` (or the files themselves),
    later ones winning overlapping bars. Mondays whose ranking window the bars do not cover are
    left out. ``exchange_info`` is an exchangeInfo payload or a path to one.
    """

    if pool_rank < 1 or trailing_days < 1:
        raise ValueError("pool_rank and trailing_days must be positive")
    bars, inputs, overlap = _load_bars(v6_bars_8h_dirs)
    if bars.empty:
        raise ValueError("the V6 bars hold no rows")
    info, info_provenance = _exchange_info(exchange_info)
    covered_until = bars["open_time"].max() + _BAR
    grid = mondays(start, end)
    grid = grid[grid <= covered_until]
    if grid.empty:
        raise ValueError(f"no Monday in [{start}, {end}) is covered by bars ending {covered_until}")

    daily = bars.groupby([bars["open_time"].dt.floor("D"), "symbol"], observed=True)[
        "quote_volume"
    ].sum()
    days = pd.date_range(
        grid[0] - pd.Timedelta(days=trailing_days),
        grid[-1] - pd.Timedelta(days=1),
        freq="D",
        unit="us",
    )
    matrix = daily.unstack("symbol", fill_value=0.0).reindex(days, fill_value=0.0)
    matrix = matrix.reindex(columns=sorted(matrix.columns))
    symbols = matrix.columns.to_numpy(dtype=object)
    volumes = matrix.to_numpy(dtype=np.float64)
    reasons = {symbol: exclusion_reasons(symbol, info.get(symbol)) for symbol in symbols}
    eligible = np.array([not reasons[symbol] for symbol in symbols], dtype=bool)
    everyone = np.ones(len(symbols), dtype=bool)

    first_seen: dict[str, str] = {}
    unfiltered: set[str] = set()
    pool_sizes: list[int] = []
    for monday in grid:
        offset = (monday - pd.Timedelta(days=trailing_days) - days[0]).days
        medians = np.median(volumes[offset : offset + trailing_days], axis=0)
        pooled = _top(medians, eligible, pool_rank)
        pool_sizes.append(len(pooled))
        for symbol in symbols[pooled]:
            first_seen.setdefault(str(symbol), monday.date().isoformat())
        unfiltered.update(str(symbol) for symbol in symbols[_top(medians, everyone, pool_rank)])
    for symbol in forced:
        first_seen.setdefault(symbol, grid[0].date().isoformat())

    excluded = {
        symbol: list(reasons[symbol]) for symbol in sorted(unfiltered) if reasons.get(symbol)
    }
    provenance = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "rule": (
            "weekly Monday pool = top pool_rank eligible symbols by the median, over the "
            "trailing_days UTC days before the Monday, of daily quote volume summed from the V6 "
            "8h bars; a day without bars counts as 0 (placeholder bars add 0); the candidate set "
            "is the union of the pools over every Monday, plus the forced symbols"
        ),
        "pool_rank": pool_rank,
        "trailing_days": trailing_days,
        "start": str(start),
        "end": str(end),
        "mondays": len(grid),
        "first_monday": grid[0].date().isoformat(),
        "last_monday": grid[-1].date().isoformat(),
        "bars_cover_until": covered_until.isoformat(),
        "pool_size": {"min": min(pool_sizes), "max": max(pool_sizes)},
        "inputs": inputs,
        "overlap": overlap,
        "eligibility": {
            "rules": (
                "local stand-in for Task 7: exact safe NFC ...USDT names; no stablecoin, tokenised "
                "commodity or leveraged-token base; no known index contract; no exchangeInfo "
                "contractType TRADIFI_PERPETUAL or non-COIN underlyingType"
            ),
            "forked_from": [
                "src/crypto_trade/tournament/data.py @ 0490bfd7 (is_eligible_usdt_perpetual)",
                "src/crypto_trade/tournament/snapshot.py @ 0490bfd7 (_KNOWN_ARCHIVE_ONLY_INDEXES)",
            ],
            "exchange_info": info_provenance,
            "stable_bases": sorted(STABLE_BASES),
            "non_crypto_bases": sorted(NON_CRYPTO_BASES),
            "leveraged_bases": sorted(LEVERAGED_BASES),
            "index_symbols": sorted(INDEX_SYMBOLS),
        },
        "excluded": excluded,
        "forced": list(forced),
        "symbols": len(first_seen),
    }
    return CandidateSet(
        symbols=tuple(sorted(first_seen)),
        first_seen=dict(sorted(first_seen.items())),
        provenance=provenance,
    )


def _top(medians: np.ndarray, mask: np.ndarray, count: int) -> np.ndarray:
    """Column positions of the ``count`` largest positive medians within ``mask``; columns are in
    symbol order, so a stable sort breaks volume ties by symbol."""

    positions = np.flatnonzero(mask & (medians > 0.0))
    return positions[np.argsort(-medians[positions], kind="stable")][:count]


def _load_bars(
    sources: Sequence[Path],
) -> tuple[pd.DataFrame, list[dict[str, Any]], dict[str, Any]]:
    frames: list[pd.DataFrame] = []
    inputs: list[dict[str, Any]] = []
    for order, source in enumerate(sources):
        path = Path(source)
        if path.is_dir():
            path = path / "bars.parquet"
        frame = pd.read_parquet(path, columns=["open_time", "symbol", "quote_volume"])
        frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True).dt.as_unit("us")
        frame["symbol"] = frame["symbol"].astype("str")
        frame["quote_volume"] = pd.to_numeric(frame["quote_volume"], errors="raise").astype(
            np.float64
        )
        volumes = frame["quote_volume"].to_numpy()
        if not np.isfinite(volumes).all() or (volumes < 0.0).any():
            raise ValueError(f"negative or non-finite quote_volume in {path}")
        frame["order"] = order
        inputs.append(
            {
                "path": str(path.resolve()),
                "sha256": _sha256_file(path),
                "rows": len(frame),
                "symbols": int(frame["symbol"].nunique()),
                "first_open_time": frame["open_time"].min().isoformat() if len(frame) else None,
                "last_open_time": frame["open_time"].max().isoformat() if len(frame) else None,
            }
        )
        frames.append(frame)
    if not frames:
        raise ValueError("candidate_symbols needs at least one V6 bars directory")
    combined = pd.concat(frames, ignore_index=True)
    shared = combined.duplicated(["symbol", "open_time"], keep=False)
    differing = 0
    if shared.any():
        spread = (
            combined.loc[shared]
            .groupby(["symbol", "open_time"], observed=True)["quote_volume"]
            .nunique()
        )
        differing = int((spread > 1).sum())
    overlap = {
        "rows": int(combined.loc[shared].drop_duplicates(["symbol", "open_time"]).shape[0]),
        "differing_quote_volume": differing,
        "precedence": "a later directory's bar replaces an earlier directory's",
    }
    combined = combined.sort_values(["symbol", "open_time", "order"], kind="stable")
    combined = combined.drop_duplicates(["symbol", "open_time"], keep="last")
    return combined.drop(columns="order").reset_index(drop=True), inputs, overlap


def _exchange_info(
    source: Path | Mapping[str, Any] | None,
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Any]]:
    if source is None:
        return {}, {"path": None, "symbols": 0}
    if isinstance(source, Mapping):
        payload: Any = source
        provenance: dict[str, Any] = {"path": None}
    else:
        path = Path(source)
        payload = json.loads(path.read_text(encoding="utf-8"))
        provenance = {"path": str(path.resolve()), "sha256": _sha256_file(path)}
    entries = payload.get("symbols", []) if isinstance(payload, Mapping) else payload
    info = {str(entry["symbol"]): entry for entry in entries}
    provenance["symbols"] = len(info)
    return info, provenance


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
