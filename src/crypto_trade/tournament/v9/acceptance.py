"""Accessor-level acceptance of a generation: the lookup, not the manifest, is the test.

A data product can pass every shape, dtype and hash check and still serve nothing: a funding table
sorted time-major instead of symbol-major collapses every per-symbol row span, so ``funding()``
returns zero rows at every date while the manifest verifies. A universe rebuilt by the wrong rule
passes every check and silently changes who is tradable. A derived array left unextended fails only
when the engine reads it. These are the V16 defects, and each was found late, after numbers had been
published. This module is the single implementation of the acceptance invariants, reused by the data
appender, the paper cycle and the ``check-edition`` conformance gate — a second implementation would
be a future bug.

Every check calls the engine's own accessors (``CausalStore``) or the edition's own ``build_membership``
and ``UniverseRule``; none reimplements them. ``accept_generation`` runs them all and raises
``AcceptanceError`` naming the first invariant that fails. The adversarial proof lives in the tests:
each past defect is reconstructed as a hash-valid store and must be rejected here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.policy import UniverseRule
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.universe import build_membership, membership_diff

HOUR_US = 3_600_000_000
BAR_ARRAYS = (
    "close",
    "high",
    "low",
    "open",
    "quote_volume",
    "taker_buy_quote_volume",
    "taker_buy_volume",
    "trades",
    "volume",
)


class AcceptanceError(ValueError):
    """A generation failed a named acceptance invariant. ``invariant`` says which one."""

    def __init__(self, invariant: str, message: str) -> None:
        super().__init__(f"[{invariant}] {message}")
        self.invariant = invariant


def _symbols(root: Path) -> list[str]:
    return json.loads((root / "symbols.json").read_text())


def check_derived_shapes(root: Path) -> None:
    """Every time-indexed array shares the hours axis and the symbol axis.

    Catches the unextended derived panel (``traded.npy is bool (44352, 80), not (45048, 80)``): a
    forgotten ``traded``/``oi`` array passes the manifest until the engine reads it.
    """

    root = Path(root)
    hours = np.load(root / "hours.npy")
    symbols = _symbols(root)
    n, s = len(hours), len(symbols)
    for name in BAR_ARRAYS:
        array = np.load(root / "bars" / f"{name}.npy", mmap_mode="r")
        if array.shape != (n, s):
            raise AcceptanceError(
                "derived_shapes", f"bars/{name}.npy is {array.shape}, not ({n}, {s})"
            )
    traded = np.load(root / "traded.npy", mmap_mode="r")
    if traded.shape != (n, s):
        raise AcceptanceError("derived_shapes", f"traded.npy is {traded.shape}, not ({n}, {s})")
    for name in ("oi.npy", "oi_value.npy"):
        path = root / "oi" / name
        if path.is_file():
            array = np.load(path, mmap_mode="r")
            if array.shape != (n, s):
                raise AcceptanceError("derived_shapes", f"oi/{name} is {array.shape}, not ({n}, {s})")


def check_funding_order(root: Path) -> None:
    """Funding rows sorted ``(symbol, funding_time)`` and unique on ``(symbol, hour)``.

    The store derives each symbol's row span from contiguous runs of the same symbol, so a time-major
    sort serves zero rows at every date. The seam hour belongs to both the parent and the fetch, so a
    duplicate ``(symbol, hour)`` is refused by the market index; the original row must win.
    """

    root = Path(root)
    funding = pd.read_parquet(root / "funding.parquet")
    if not len(funding):
        raise AcceptanceError("funding_order", "funding.parquet is empty")
    ordered = funding.sort_values(["symbol", "funding_time"], kind="stable")
    if not np.array_equal(ordered.index.to_numpy(), funding.index.to_numpy()):
        raise AcceptanceError(
            "funding_order",
            "funding.parquet is not sorted by (symbol, funding_time); every per-symbol row span "
            "collapses and funding lookups serve nothing",
        )
    duplicated = funding.duplicated(subset=["symbol", "hour"], keep=False)
    if bool(duplicated.any()):
        examples = funding.loc[duplicated, ["symbol", "hour"]].head(3).to_dict("records")
        raise AcceptanceError(
            "funding_order", f"duplicate (symbol, hour) funding rows at the seam: {examples}"
        )


def sample_weeks(store: CausalStore, count: int = 3) -> list[pd.Timestamp]:
    """``count`` weeks spread across the store's history that actually have members.

    Early weeks can legitimately be empty while the universe seasons, so a serving probe must target
    weeks that should serve; deriving them from the store keeps the check reusable across editions and
    synthetic fixtures instead of hardcoding real-data dates.
    """

    populated = [week for week in store.weeks if len(store.membership(week)) > 0]
    if len(populated) < count:
        raise AcceptanceError(
            "serving", f"only {len(populated)} weeks have members; need {count} to probe serving"
        )
    positions = np.linspace(0, len(populated) - 1, count).round().astype(int)
    return [populated[int(p)] for p in positions]


def check_serving(store: CausalStore, weeks: Sequence[pd.Timestamp], *, funding_days: int = 16) -> list[dict]:
    """``membership(t0)`` and ``funding(t0, days, members)`` both non-empty at each sample week.

    This is the accessor-level acceptance: a mis-ordered funding table opens cleanly and serves
    nothing here, which is exactly the defect a manifest check cannot see.
    """

    probes = []
    for week in weeks:
        members = [m.symbol for m in store.membership(week)]
        if not members:
            raise AcceptanceError("serving", f"membership({week.date()}) serves no members")
        events = store.funding(week, funding_days, members)
        got = 0 if events is None else len(events)
        if got == 0:
            raise AcceptanceError(
                "serving",
                f"funding({week.date()}, {funding_days}d, {len(members)} members) serves 0 rows; "
                "the table verifies but the lookup is empty",
            )
        probes.append({"week": str(week.date()), "members": len(members), "funding_rows": got})
    return probes


def rebuild_membership(root: Path, rule: UniverseRule, *, end: pd.Timestamp) -> pd.DataFrame:
    """Rebuild the universe over the whole history with the edition's own rule and 8h bars.

    The single construction shared with the appender: 8h quote-volume sums, the refreshed contracts
    table, the Monday grid, and ``build_membership``. A rule that only looks right on new data would
    silently change who is tradable in the forward window.
    """

    root = Path(root)
    symbols = _symbols(root)
    quote = np.load(root / "bars/quote_volume.npy")
    hours_us = np.load(root / "hours.npy")
    n8 = len(hours_us) // 8
    q8 = np.asarray(quote[: n8 * 8], dtype="float64").reshape(n8, 8, len(symbols)).sum(axis=1)
    bars_8h = pd.DataFrame(
        {
            "open_time": pd.to_datetime(np.repeat(hours_us[::8][:n8], len(symbols)), unit="us", utc=True),
            "symbol": np.tile(symbols, n8),
            "quote_volume": q8.reshape(-1),
        }
    )
    contracts = pd.read_parquet(root / "contracts.parquet").sort_values("symbol").reset_index(drop=True)
    mondays = pd.date_range(
        pd.Timestamp(int(hours_us[0]), unit="us", tz="UTC"), end, freq="W-MON", tz="UTC", inclusive="left"
    )
    membership = build_membership(bars_8h, contracts, [], mondays, rule=rule)
    membership["week"] = pd.to_datetime(membership["week"], utc=True)
    return membership


def _membership_columns(frame: pd.DataFrame) -> list[str]:
    return [c for c in ("week", "symbol", "rank", "median_quote_volume") if c in frame.columns]


def check_membership_rule(child: Path, rule: UniverseRule) -> None:
    """The child's stored membership is the edition's rule applied to the child's own bars.

    Rebuilds with ``build_membership`` + ``rule`` and compares to the stored frame on the weeks the
    store holds, using the engine's ``membership_diff``. A universe written by an ad-hoc volume rule
    (or a different ``UniverseRule``) passes every structural check and differs here.
    """

    child = Path(child)
    store = CausalStore.open(child, verify=False, kind="generation")
    stored = pd.read_parquet(child / "membership.parquet")
    stored["week"] = pd.to_datetime(stored["week"], utc=True)
    rebuilt = rebuild_membership(child, rule, end=store.end)
    stored_weeks = set(stored["week"])
    rebuilt = rebuilt.loc[rebuilt["week"].isin(stored_weeks)].reset_index(drop=True)
    columns = _membership_columns(stored)
    differs = membership_diff(stored[columns], rebuilt[[c for c in columns if c in rebuilt.columns]])
    if len(differs):
        head = differs.head(3).to_dict("records")
        raise AcceptanceError(
            "membership_rule",
            f"the stored universe is not the edition rule on this data: {len(differs)} (week, rank) "
            f"rows differ from the rebuild; first differences: {head}",
        )


def check_universe_reproduction(child: Path, parent: Path, rule: UniverseRule) -> None:
    """Every week the parent stored reproduces exactly under the edition's rule on the child's data.

    Reuses the engine's ``membership_diff`` comparator (symbol and median volume per ``(week, rank)``).
    Catches a child whose bars were refetched or re-ranked so the historical universe drifted.
    """

    child, parent = Path(child), Path(parent)
    parent_store = CausalStore.open(parent, verify=True, kind="generation")
    stored = pd.read_parquet(parent / "membership.parquet")
    stored["week"] = pd.to_datetime(stored["week"], utc=True)
    rebuilt = rebuild_membership(child, rule, end=parent_store.end)
    parent_weeks = set(stored["week"])
    rebuilt = rebuilt.loc[rebuilt["week"].isin(parent_weeks)].reset_index(drop=True)
    columns = _membership_columns(stored)
    differs = membership_diff(stored[columns], rebuilt[[c for c in columns if c in rebuilt.columns]])
    if len(differs):
        head = differs.head(3).to_dict("records")
        raise AcceptanceError(
            "universe_reproduction",
            f"the rebuilt universe does not reproduce {len(differs)} parent (week, rank) rows; "
            f"first differences: {head}",
        )


def check_history_intact(child: Path, parent: Path) -> None:
    """Every original bar row is byte-identical, compared by symbol name, not column position.

    An admission inserts names in sorted order, so the frozen series sit at different offsets in the
    child; comparing by position would relabel every series. Catches a permuted-column or displaced
    first-bar rewrite that a manifest hash alone cannot see once the manifest is rebuilt.
    """

    child, parent = Path(child), Path(parent)
    before_symbols = _symbols(parent)
    after_symbols = _symbols(child)
    position = {symbol: index for index, symbol in enumerate(after_symbols)}
    missing = [s for s in before_symbols if s not in position]
    if missing:
        raise AcceptanceError("history_intact", f"the child dropped parent symbols: {missing[:5]}")
    parent_hours = len(np.load(parent / "hours.npy"))
    for name in BAR_ARRAYS:
        before = np.load(parent / "bars" / f"{name}.npy")
        after = np.load(child / "bars" / f"{name}.npy", mmap_mode="r")[:parent_hours]
        for column, symbol in enumerate(before_symbols):
            if not np.array_equal(before[:, column], after[:, position[symbol]], equal_nan=True):
                raise AcceptanceError(
                    "history_intact", f"bars/{name}: the historical rows of {symbol} changed"
                )
    before_traded = np.load(parent / "traded.npy")
    after_traded = np.load(child / "traded.npy", mmap_mode="r")[:parent_hours]
    for column, symbol in enumerate(before_symbols):
        if not np.array_equal(before_traded[:, column], after_traded[:, position[symbol]]):
            raise AcceptanceError("history_intact", f"traded: the historical rows of {symbol} changed")
    # Funding history is original rows too: a rewrite of a parent rate (same symbol/hour) passes every
    # structural check and silently changes every carry book. Compare the overlap by (symbol, hour).
    parent_funding = pd.read_parquet(parent / "funding.parquet")
    child_funding = pd.read_parquet(child / "funding.parquet")
    merged = parent_funding.merge(child_funding, on=["symbol", "hour"], how="left", suffixes=("_p", "_c"))
    if merged["rate_c"].isna().any():
        missing = merged.loc[merged["rate_c"].isna(), ["symbol", "hour"]].head(3).to_dict("records")
        raise AcceptanceError("history_intact", f"the child dropped parent funding rows: {missing}")
    if not np.array_equal(merged["rate_p"].to_numpy(), merged["rate_c"].to_numpy()):
        raise AcceptanceError("history_intact", "a parent funding rate changed in the child")
    if not np.array_equal(
        merged["mark_price_p"].to_numpy(), merged["mark_price_c"].to_numpy(), equal_nan=True
    ):
        raise AcceptanceError("history_intact", "a parent funding mark_price changed in the child")


def accept_generation(
    child: Path,
    *,
    parent: Path | None = None,
    rule: UniverseRule | None = None,
    sample_dates: Sequence[pd.Timestamp] | None = None,
    funding_days: int = 16,
) -> dict:
    """Accept a generation by the engine's own accessors, not by its manifest alone.

    Runs, in order: open with full hash/inventory verification; derived-array shapes; funding order
    and seam uniqueness; accessor serving at sample weeks; and, when a parent is given, universe
    reproduction and byte-identical history. Raises ``AcceptanceError`` naming the first invariant
    that fails. Returns a report of what was proven.
    """

    child = Path(child)
    rule = rule if rule is not None else UniverseRule()
    store = CausalStore.open(child, verify=True, kind="generation")
    check_derived_shapes(child)
    check_funding_order(child)
    check_membership_rule(child, rule)
    weeks = list(sample_dates) if sample_dates is not None else sample_weeks(store)
    probes = check_serving(store, weeks, funding_days=funding_days)
    report = {
        "id": store.id,
        "shape": [len(store.hours), len(store.symbols)],
        "end": str(store.manifest["end"]),
        "serving": probes,
        "parent": None,
    }
    if parent is not None:
        parent = Path(parent)
        CausalStore.open(parent, verify=True, kind="generation")  # parent verifies by hash
        check_universe_reproduction(child, parent, rule)
        check_history_intact(child, parent)
        report["parent"] = CausalStore.open(parent, verify=False, kind="generation").id
    return report


def prefix_hash(root: Path, n_hours: int, symbols: Sequence[str] | None = None) -> str:
    """A fingerprint of the first ``n_hours`` rows, keyed by symbol name, not column position.

    Name-keyed so an admission (which inserts new columns in sorted order) does not change the
    fingerprint of the original series. This is the deterministic prefix the calibration binds: an
    extension whose prefix hashes equal the parent's inherits the binding without a recalibration.
    """

    root = Path(root)
    present = _symbols(root)
    position = {symbol: index for index, symbol in enumerate(present)}
    names = sorted(symbols) if symbols is not None else sorted(present)
    missing = [s for s in names if s not in position]
    if missing:
        raise AcceptanceError("extension", f"prefix symbols absent from the store: {missing[:5]}")
    digest = hashlib.sha256()
    digest.update(np.load(root / "hours.npy")[:n_hours].tobytes())
    for name in BAR_ARRAYS:
        array = np.load(root / "bars" / f"{name}.npy", mmap_mode="r")
        for symbol in names:
            digest.update(symbol.encode())
            digest.update(np.ascontiguousarray(array[:n_hours, position[symbol]]).tobytes())
    traded = np.load(root / "traded.npy", mmap_mode="r")
    for symbol in names:
        digest.update(symbol.encode())
        digest.update(np.ascontiguousarray(traded[:n_hours, position[symbol]]).tobytes())
    for name in ("oi.npy", "oi_value.npy"):
        path = root / "oi" / name
        if path.is_file():
            array = np.load(path, mmap_mode="r")
            for symbol in names:
                digest.update(symbol.encode())
                digest.update(np.ascontiguousarray(array[:n_hours, position[symbol]]).tobytes())
    return digest.hexdigest()


def declare_extension(parent: Path, child: Path) -> dict:
    """Prove ``child`` is a byte-identical-prefix extension of ``parent`` and record the inheritance.

    The child must add hours and leave every original bar, traded and funding row unchanged (the
    acceptance history invariant), and its prefix fingerprint over the parent's symbols must equal the
    parent's. Returns both generation ids, the prefix hash and the hour counts — the record the release
    carries so a data extension re-derives the release with the calibration binding unchanged.
    """

    parent, child = Path(parent), Path(child)
    parent_store = CausalStore.open(parent, verify=True, kind="generation")
    child_store = CausalStore.open(child, verify=True, kind="generation")
    n = len(parent_store.hours)
    if len(child_store.hours) <= n:
        raise AcceptanceError(
            "extension", f"the child adds no hours ({len(child_store.hours)} <= {n}); not an extension"
        )
    check_history_intact(child, parent)
    symbols = list(parent_store.symbols)
    parent_prefix = prefix_hash(parent, n, symbols)
    child_prefix = prefix_hash(child, n, symbols)
    if parent_prefix != child_prefix:
        raise AcceptanceError("extension", "the child's prefix is not byte-identical to the parent")
    return {
        "parent_id": parent_store.id,
        "child_id": child_store.id,
        "parent_hours": n,
        "child_hours": len(child_store.hours),
        "prefix_hash": parent_prefix,
        "verified": True,
    }


def extension_record(parent: Path, child: Path) -> dict:
    """The declared-extension proof a release carries: ``declare_extension`` plus the parent's path.

    The parent path lets qualification re-verify the byte-identical prefix on the actual generations,
    so a source-neutral binding cannot admit an arbitrary refetched generation — only a proven extension.
    """

    record = declare_extension(parent, child)
    record["parent_path"] = str(Path(parent).resolve())
    return record