"""Extend an existing generation with new hours, without touching a single historical byte.

The catch-up window in any edition ends at the generation's last bar, because the calendar may only
claim data that exists. Extending means appending hours, not refetching: a refetch would re-rank the
universe on today's volumes and silently change which symbols every earlier week contains, so the
new numbers would no longer be comparable with the published ones.

What this does, in order:

  1. copies the generation's arrays and tables and appends the new hours to them;
  2. fetches 1h bars and funding for every symbol already in the generation, from the proxy;
  3. ranks the universe for each new week by median daily quote volume, top 40, the same
     population the edition traded;
  4. rebuilds the manifest, names the directory by the new manifest's sha256, seals it 0444/0555;
  5. proves the history is intact by re-hashing the overlap against the source generation.

Usage:
    python tools/extend_generation.py --generation <dir> --out-root <dir> --end 2026-11-24T00:00:00Z
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

import os
import time

import httpx
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402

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
UNIVERSE = 40
HOUR_US = 3_600_000_000


def _replace(path: Path, write) -> None:
    """Write beside the file and rename over it, so a hard-linked parent keeps its own bytes."""

    temporary = path.with_name(path.name + ".incoming")
    write(temporary)
    os.replace(temporary, path)


def _save_npy(path: Path, array) -> None:
    # np.save appends ".npy" to a path that lacks the suffix, which would leave the temporary under
    # the wrong name and break the replace. Write through a handle so the name is exact.
    def write(target: Path) -> None:
        with target.open("wb") as handle:
            np.save(handle, array)

    _replace(path, write)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_klines(client, symbol, start_ms, end_ms):
    rows = []
    cursor = start_ms
    while cursor < end_ms:
        response = client.get(
            "/fapi/v1/klines",
            params={
                "symbol": symbol,
                "interval": "1h",
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 1500,
            },
        )
        if response.status_code == 400:
            return rows
        response.raise_for_status()
        batch = response.json()
        if not batch:
            break
        rows.extend(batch)
        cursor = batch[-1][6] + 1
        if len(batch) < 1500:
            break
    return rows


def _get(client, path, **params):
    """GET with a bounded retry; the proxy answers 503 for contracts it cannot serve right now."""

    last = None
    for attempt in range(6):
        response = client.get(path, params=params)
        if response.status_code == 400:
            return None
        if response.status_code < 500 and response.status_code != 429:
            response.raise_for_status()
            return response
        last = response
        try:
            wait = float(response.headers.get("Retry-After") or 2**attempt)
        except ValueError:
            wait = 2.0**attempt
        time.sleep(min(60.0, max(0.5, wait)))
    # Fail loud: returning None here dropped the settlement from the replayed record for good (the caller
    # reads None as "no data") and the print below goes to a stdout the runner discards on success.
    raise RuntimeError(
        f"{path} {params.get('symbol')}: still {last.status_code} after retries; the append is refused, "
        "the next run retries from the unchanged store"
    )


def fetch_funding(client, symbol, start_ms, end_ms):
    response = _get(
        client,
        "/fapi/v1/fundingRate",
        symbol=symbol,
        startTime=start_ms,
        endTime=end_ms - 1,
        limit=1000,
    )
    return [] if response is None else response.json()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generation", required=True, type=Path)
    parser.add_argument("--out-root", required=True, type=Path)
    parser.add_argument("--proxy", default="http://127.0.0.1:8000")
    parser.add_argument("--end", required=True, help="exclusive end, ISO-8601 UTC")
    parser.add_argument("--work", type=Path, default=None)
    parser.add_argument(
        "--admit-symbols",
        type=int,
        default=0,
        help="admit at most this many pool-qualifying contracts that the store does not carry",
    )
    parser.add_argument(
        "--frozen-past-weeks",
        action="store_true",
        help="when live metadata makes the rebuilt past differ from the parent's stored weeks, "
        "keep the parent's weeks before the seam and take rebuilt membership for forward weeks "
        "only (paper desks: the past is frozen, the future rolls); default off keeps the strict "
        "refusal every other edition relies on",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="the named directory is the desk's forward copy: extend a copy beside it and, once "
        "verified, remove the superseded directory; never touches the frozen parent",
    )
    args = parser.parse_args(argv[1:])

    source = args.generation.resolve()
    end = pd.Timestamp(args.end).tz_convert("UTC")
    old_hours = pd.to_datetime(np.load(source / "hours.npy"), unit="us", utc=True)
    start = old_hours[-1] + pd.Timedelta(hours=1)
    if end <= start:
        raise SystemExit(f"end {end} is not after the generation's last bar {old_hours[-1]}")
    new_hours = pd.date_range(start, end, freq="h", inclusive="left")
    if not len(new_hours):
        raise SystemExit("no new hours to add")
    symbols = json.loads((source / "symbols.json").read_text())
    print(f"extending {source.name[:12]} by {len(new_hours)} hours "
          f"({new_hours[0]} -> {new_hours[-1]}), {len(symbols)} symbols", flush=True)

    if True:
        # --in-place used to write straight into the forward store (work was source): a failure between
        # the first array and the manifest (a proxy 503 on funding, a kill at the service's timeout) left
        # the live store half extended, and reading `source` after its own writes counted the new hours
        # twice. The extension now ALWAYS works on a copy and renames it into place only when verified;
        # --in-place then removes the superseded forward directory (coordinator session, 2026-11-24).
        work = args.work or (args.out_root / f".extend-{source.name[:12]}")
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(source, work)
        # rglob("*") yields children only; the copy's own root is still the sealed read-only mode
        # and every temporary file is created beside the top-level arrays.
        work.chmod(0o755)
        for path in work.rglob("*"):
            if path.is_file():
                path.chmod(0o644)
            elif path.is_dir():
                path.chmod(0o755)

    # ---- bars ---------------------------------------------------------------------------------
    start_ms = int(new_hours[0].timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    grid_us = np.asarray([int(stamp.timestamp() * 1_000_000) for stamp in new_hours], dtype=np.int64)
    positions = {stamp: index for index, stamp in enumerate(grid_us)}

    original = list(symbols)

    def widen(old: np.ndarray, columns: list[str], fill) -> np.ndarray:
        """Scatter an old (rows, symbols) array into the new column order.

        Admission inserts names in sorted order, so the frozen columns move: appending them at the
        end would silently relabel every series. ``symbols.json`` must be sorted and unique or the
        store refuses the generation.
        """

        if old.shape[1] == len(columns) and original == columns:
            return old
        out = np.full((old.shape[0], len(columns)), fill, dtype=old.dtype)
        index = {name: position for position, name in enumerate(columns)}
        for position, name in enumerate(original):
            out[:, index[name]] = old[:, position]
        return out

    # A contract listed after the freeze has no column, so it can never enter the universe. Admit
    # the qualifying ones as empty columns: their history is unknown, so they cannot change any
    # earlier week, and they season into the universe as this desk's own bars accumulate.
    exchange, admitted = {}, []
    with httpx.Client(base_url=args.proxy, timeout=60.0) as probe:
        # Fail loud: an empty map marked every contract ineligible in the work copy and relied on a later check to
        # refuse; a listing that is missing symbols would terminate them for good.
        response = probe.get("/fapi/v1/exchangeInfo")
        response.raise_for_status()
        exchange = {row["symbol"]: row for row in response.json()["symbols"]}
        if not exchange:
            raise RuntimeError("exchangeInfo listed no symbols; the append is refused")
        if args.admit_symbols and exchange:
            response = probe.get("/fapi/v1/ticker/24hr")
            response.raise_for_status()
            volume = {row["symbol"]: float(row["quoteVolume"]) for row in response.json()}
            if not volume:
                raise RuntimeError("ticker/24hr listed nothing; the append is refused")
            known = set(symbols)
            ranked = sorted(
                (
                    (volume.get(symbol, 0.0), symbol)
                    for symbol, row in exchange.items()
                    if row.get("status") == "TRADING"
                    and row.get("contractType") == "PERPETUAL"
                    and row.get("quoteAsset") == "USDT"
                ),
                reverse=True,
            )
            # The pool was built as the top `2 * UNIVERSE` by volume; admitting anything below that rank would
            # grow the store with contracts the edition would never select. The rank is taken over ALL tradable
            # contracts BEFORE the known ones are dropped: ranking only the unknown ones made every append admit
            # the next dozen, without end (review, 2026-11-24).
            pool = [symbol for _, symbol in ranked[: 2 * UNIVERSE]]
            admitted = [symbol for symbol in pool if symbol not in known][: args.admit_symbols]
            if admitted:
                print(f"  admitting {len(admitted)} contracts with empty history: {admitted[:6]}", flush=True)

    columns = sorted(symbols + admitted)
    width = len(columns)
    fresh = {name: np.full((len(new_hours), width), np.nan) for name in BAR_ARRAYS}

    with httpx.Client(base_url=args.proxy, timeout=60.0) as client:
        for column, symbol in enumerate(columns):
            rows = fetch_klines(client, symbol, start_ms, end_ms)
            for row in rows:
                index = positions.get(int(row[0]) * 1000)
                if index is None:
                    continue
                fresh["open"][index, column] = float(row[1])
                fresh["high"][index, column] = float(row[2])
                fresh["low"][index, column] = float(row[3])
                fresh["close"][index, column] = float(row[4])
                fresh["volume"][index, column] = float(row[5])
                fresh["quote_volume"][index, column] = float(row[7])
                fresh["trades"][index, column] = float(row[8])
                fresh["taker_buy_volume"][index, column] = float(row[9])
                fresh["taker_buy_quote_volume"][index, column] = float(row[10])
            if column % 10 == 0:
                print(f"  bars {column + 1}/{len(columns)} {symbol}", flush=True)

        for name in BAR_ARRAYS:
            path = work / "bars" / f"{name}.npy"
            old = widen(np.load(source / "bars" / f"{name}.npy"), columns, np.nan)
            combined = np.concatenate([old, fresh[name]], axis=0)
            _save_npy(path, combined)
            print(f"  {name}.npy -> {combined.shape}", flush=True)

        hours_path = work / "hours.npy"
        _save_npy(hours_path, np.concatenate([np.load(source / "hours.npy"), grid_us]))

        # Derived masks carry the same time axis and must be extended too, or the store refuses the
        # generation outright: "traded.npy is bool (44352, 80), not (45048, 80)".
        traded = widen(np.load(source / "traded.npy"), columns, False)
        _save_npy(work / "traded.npy", np.concatenate([traded, np.isfinite(fresh["close"])]))
        # Open interest is not available in this edition (upstream retains 30 days); the arrays stay
        # all-NaN so the shape is honest and the accessor keeps raising.
        for name in ("oi.npy", "oi_value.npy"):
            path = work / "oi" / name
            if path.is_file():
                old_oi = widen(np.load(source / "oi" / name), columns, np.nan)
                _save_npy(path, np.concatenate([old_oi, np.full((len(new_hours), width), np.nan)]))
        print("  traded.npy and oi arrays extended", flush=True)

        symbols = columns
        _replace(
            work / "symbols.json",
            lambda target: target.write_text(json.dumps(symbols, indent=2) + "\n"),
        )

    # ---- funding -------------------------------------------------------------------------
        funding = pd.read_parquet(source / "funding.parquet")
        added = []
        for column, symbol in enumerate(symbols):
            for event in fetch_funding(client, symbol, start_ms, end_ms):
                stamp = pd.Timestamp(int(event["fundingTime"]), unit="ms", tz="UTC")
                added.append(
                    dict(
                        funding_time=stamp,
                        hour=stamp.floor("h"),
                        symbol=symbol,
                        rate=float(event["fundingRate"]),
                        mark_price=float(event["markPrice"]) if event.get("markPrice") else np.nan,
                        interval_hours=8.0,
                        source="binance",
                    )
                )
        if added:
            funding = pd.concat([funding, pd.DataFrame(added)], ignore_index=True)
        # The fetch window starts at the first new hour, which is the hour of the last event the
        # parent generation already holds. The market index charges each (symbol, hour) once and
        # refuses duplicates, so the original row wins.
        funding = funding.drop_duplicates(subset=["symbol", "hour"], keep="first")
        # The store documents this frame as "rows sorted by symbol, then time" and builds each
        # symbol's row span from contiguous runs of the same symbol. Sorting globally by time
        # interleaves symbols, every span collapses to a handful of rows, and funding lookups
        # return nothing at any date -- which silently empties every funding-driven book.
        funding = funding.sort_values(["symbol", "funding_time"], kind="stable").reset_index(drop=True)
        for column, dtype in (
            ("funding_time", "datetime64[us, UTC]"),
            ("hour", "datetime64[us, UTC]"),
        ):
            funding[column] = pd.to_datetime(funding[column], utc=True).astype(dtype)
        _replace(work / "funding.parquet", lambda t: funding.to_parquet(t, index=False))
        print(f"  funding rows {len(funding)} (+{len(added)})", flush=True)

    # ---- contracts and terminations -----------------------------------------------------------
    # A contract that ends upstream must be recorded, or a held position is never closed: the
    # engine's no-notice termination path reads this table and nothing else. `exits` stays empty
    # because there is no announcement feed here, which is exactly the case that path is for.
    contracts = pd.read_parquet(source / "contracts.parquet")
    combined_close = np.load(work / "bars/close.npy")
    hours_us = np.load(work / "hours.npy")
    last_bar = {}
    for column, symbol in enumerate(symbols):
        finite = np.flatnonzero(np.isfinite(combined_close[:, column]))
        last_bar[symbol] = (
            pd.Timestamp(int(hours_us[finite[-1]]), unit="us", tz="UTC") if finite.size else None
        )
    missing_rows = [symbol for symbol in symbols if symbol not in set(contracts["symbol"])]
    for symbol in missing_rows:
        upstream = exchange.get(symbol, {})
        onboard = upstream.get("onboardDate")
        contracts = pd.concat(
            [
                contracts,
                pd.DataFrame(
                    [
                        dict(
                            symbol=symbol,
                            base=str(upstream.get("baseAsset", symbol.replace("USDT", ""))),
                            onboard_time=(
                                pd.Timestamp(int(onboard), unit="ms", tz="UTC")
                                if onboard
                                else pd.Timestamp(int(hours_us[0]), unit="us", tz="UTC")
                            ),
                            first_bar=new_hours[0],
                            last_real_bar=new_hours[0],
                            eligible=True,
                            reasons="admitted_prospectively",
                            archive_only=False,
                        )
                    ]
                ),
            ],
            ignore_index=True,
        )
    if missing_rows:
        # The contracts table is a keyed dataset: canonical dtypes and (symbol) order, or the
        # universe refuses it outright.
        for column in ("onboard_time", "first_bar", "last_real_bar"):
            contracts[column] = pd.to_datetime(contracts[column], utc=True).astype(
                "datetime64[us, UTC]"
            )
        for column in ("symbol", "base", "reasons"):
            contracts[column] = contracts[column].astype("str")
        contracts = contracts.sort_values("symbol").reset_index(drop=True)
    ended = []
    for index, row in contracts.iterrows():
        symbol = str(row["symbol"])
        upstream = exchange.get(symbol)
        trading = upstream is not None and upstream.get("status") == "TRADING"
        if not trading and exchange:
            ended.append(symbol)
        contracts.at[index, "last_real_bar"] = last_bar.get(symbol) or row["last_real_bar"]
        contracts.at[index, "eligible"] = bool(row["eligible"]) and trading
        contracts.at[index, "reasons"] = (
            row["reasons"] if trading else "ended_upstream"
        )
    _replace(work / "contracts.parquet", lambda t: contracts.to_parquet(t, index=False))

    terminations = pd.read_parquet(source / "terminations.parquet")
    known = set(terminations["symbol"]) if len(terminations) else set()
    added_terminations = []
    for symbol in ended:
        when = last_bar.get(symbol)
        if when is None or symbol in known:
            continue
        added_terminations.append(dict(symbol=symbol, last_real_bar=when.floor("h")))
    if added_terminations:
        terminations = pd.concat(
            [terminations, pd.DataFrame(added_terminations)], ignore_index=True
        )
        terminations["last_real_bar"] = pd.to_datetime(
            terminations["last_real_bar"], utc=True
        ).astype("datetime64[us, UTC]")
        terminations["symbol"] = terminations["symbol"].astype("str")
        terminations = terminations.sort_values(["symbol"]).reset_index(drop=True)
        _replace(work / "terminations.parquet", lambda t: terminations.to_parquet(t, index=False))
    print(
        f"  contracts refreshed ({len(ended)} ended upstream); "
        f"terminations +{len(added_terminations)}",
        flush=True,
    )

    # ---- membership ---------------------------------------------------------------------------
    # The universe is the edition's seasoned rule, not a volume shortcut. It is rebuilt over the
    # whole history with the same UniverseRule and 8h bars the generation was built from, and the
    # weeks the parent already holds must come back identical: a rule that only looks right on new
    # data would silently change who is tradable in the forward window.
    from crypto_trade.tournament.v9.policy import UniverseRule
    from crypto_trade.tournament.v9.universe import build_membership

    quote = np.load(work / "bars/quote_volume.npy")
    all_hours_us = np.load(work / "hours.npy")
    n8 = len(all_hours_us) // 8
    q8 = np.asarray(quote[: n8 * 8], dtype="float64").reshape(n8, 8, len(symbols)).sum(axis=1)
    bars_8h = pd.DataFrame(
        {
            "open_time": pd.to_datetime(
                np.repeat(all_hours_us[::8][:n8], len(symbols)), unit="us", utc=True
            ),
            "symbol": np.tile(symbols, n8),
            "quote_volume": q8.reshape(-1),
        }
    )
    # Use the refreshed table (it carries any admitted contract); re-reading the parent here would
    # silently drop the rows just added.
    contracts = contracts.sort_values("symbol").reset_index(drop=True)
    rule = UniverseRule(
        size=UNIVERSE,
        trailing_days=90,
        minimum_history_days=90,
        persistence_rank=60,
        persistence_window_weeks=10,
        persistence_minimum_weeks=8,
        minimum_completeness=0.95,
        candidate_pool_rank=80,
    )
    mondays = pd.date_range(
        pd.Timestamp(int(all_hours_us[0]), unit="us", tz="UTC"),
        end,
        freq="W-MON",
        tz="UTC",
        inclusive="left",
    )
    membership = build_membership(bars_8h, contracts, [], mondays, rule=rule)
    membership["week"] = pd.to_datetime(membership["week"], utc=True)
    stored = pd.read_parquet(source / "membership.parquet")
    stored["week"] = pd.to_datetime(stored["week"], utc=True)
    existing = {
        (week, symbol): int(rank)
        for week, symbol, rank in zip(stored["week"], stored["symbol"], stored["rank"])
    }
    # Compare over exactly the weeks the PARENT built: its Mondays are those before its exclusive end,
    # which is ``start`` here (the parent's last hour + 1h). The filter used to be
    # ``week < new_hours[0].normalize()``: right while the parent's newest week was an earlier
    # Monday, but once an append had added the new Monday's week (2026-11-30 01:00Z) the parent held a
    # week the filter excluded from the rebuild, every later run read it as a difference, and the
    # store could not advance for the rest of that day, nor ever, since its end could not move.
    # (Not ``stored.max()``: a parent that had lost its newest weeks, or an empty one, would pass.)
    rebuilt = {
        (week, symbol): int(rank)
        for week, symbol, rank in zip(
            membership["week"], membership["symbol"], membership["rank"]
        )
        if week < start
    }
    if rebuilt != existing:
        missing = sorted(set(existing) ^ set(rebuilt))[:5]
        if not args.frozen_past_weeks:
            raise SystemExit(
                "the rebuilt universe does not reproduce the parent's stored weeks "
                f"(symmetric difference starts {missing}); refusing to append"
            )
        # Opt-in: live contract metadata aged (terminations land upstream), so a full rebuild
        # reinterprets HISTORY the sealed parent already froze. The parent's stored weeks are the
        # past's authority: keep every parent week with week < start, take rebuilt membership only
        # for weeks >= start (strictly forward). Bar arrays already carry over verbatim, and any
        # desk that still disagrees with its frozen equity must refuse on its own parity check.
        drift = len(set(existing) ^ set(rebuilt))
        print(
            f"  WARNING --frozen-past-weeks: past membership drifted ({drift} week/symbol pairs, "
            f"starting {missing[0] if missing else '?'}); keeping the parent's stored weeks before "
            "the seam, rebuilt membership for forward weeks only",
            flush=True,
        )
        membership = pd.concat(
            [stored[stored["week"] < start], membership[membership["week"] >= start]],
            ignore_index=True,
        )
    columns = ["week", "symbol", "rank", "median_quote_volume"]
    membership = membership[[column for column in columns if column in membership.columns]]
    membership["week"] = membership["week"].astype("datetime64[us, UTC]")
    _replace(work / "membership.parquet", lambda t: membership.to_parquet(t, index=False))
    print(
        f"  universe rebuilt with the edition rule: {len(membership)} rows "
        f"(+{len(membership) - len(stored)} vs parent)",
        flush=True,
    )

    # ---- manifest -----------------------------------------------------------------------------
    manifest = json.loads((source / "manifest.json").read_text())
    manifest["end"] = end.isoformat()
    manifest["shape"] = [int(len(all_hours_us)), len(symbols)]
    # A generation has no parent field (that belongs to a mount); lineage is recorded in sources.
    manifest.setdefault("sources", {})["extension"] = {
        "parent_generation": source.name,
        "from": old_hours[-1].isoformat(),
        "to": new_hours[-1].isoformat(),
        "proxy": args.proxy,
        "note": "appended hours; every earlier row is byte-identical to the parent generation",
    }
    files = {}
    for path in sorted(work.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        relative = str(path.relative_to(work))
        entry = {"bytes": path.stat().st_size, "sha256": sha256_file(path)}
        if path.suffix == ".npy":
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        files[relative] = entry
    manifest["files"] = files
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    identity = hashlib.sha256(body).hexdigest()
    _replace(work / "manifest.json", lambda target: target.write_bytes(body))

    # ---- seal and verify ----------------------------------------------------------------------
    from crypto_trade.tournament.v9.snapshot import _seal

    destination = args.out_root / identity
    if destination.exists():
        # a sealed (0555/0444) leftover of a run that failed after `_seal` in the same hour
        for item in destination.rglob("*"):
            if item.is_dir():
                item.chmod(0o755)
        destination.chmod(0o755)
        shutil.rmtree(destination)
    work.rename(destination)

    # Read it back through the same accessors the engine uses before it is sealed. A table in the
    # wrong row order passes every shape and hash check and still serves nothing, so the lookup,
    # not the manifest, is the real acceptance test.
    probe = CausalStore.open(destination, verify=False, kind="generation")
    for stamp in ("2022-07-11", "2024-08-12", "2026-10-26"):
        t0 = pd.Timestamp(stamp, tz="UTC")
        members = [m.symbol for m in probe.membership(t0)]
        events = probe.funding(t0, 16, members) if members else None
        got = 0 if events is None else len(events)
        if not members or got == 0:
            shutil.rmtree(destination, ignore_errors=True)
            raise SystemExit(
                f"the extension serves no funding for {stamp}: {got} rows, {len(members)} members"
            )
        print(f"  lookup {stamp}: {len(members)} members, {got} funding rows", flush=True)

    _seal(destination)
    store = CausalStore.open(destination, verify=True, expected_id=identity, kind="generation")
    print(f"\nextended generation {identity}")
    print(f"  shape {store.manifest['shape']}  end {store.manifest['end']}")

    # The overlap must be byte-identical: the extension may not rewrite history.
    # Compare by symbol, not by column position: an admission inserts names in sorted order, so the
    # frozen series sit at different offsets in the new generation.
    before_symbols = json.loads((source / "symbols.json").read_text())
    after_symbols = json.loads((destination / "symbols.json").read_text())
    position = {symbol: index for index, symbol in enumerate(after_symbols)}
    for name in BAR_ARRAYS:
        before = np.load(source / "bars" / f"{name}.npy")
        after = np.load(destination / "bars" / f"{name}.npy")[: len(before)]
        for column, symbol in enumerate(before_symbols):
            if not np.array_equal(
                before[:, column], after[:, position[symbol]], equal_nan=True
            ):
                raise SystemExit(
                    f"{name}: the historical rows of {symbol} changed, refusing the extension"
                )
    print("  history intact: every original bar row is unchanged")
    if args.in_place and source.parent == args.out_root.resolve() and source != destination.resolve():
        # The forward desk keeps ONE live store: the superseded directory goes only now that the
        # extension is verified (the frozen parent generation lives elsewhere and is never touched).
        for item in source.rglob("*"):
            if item.is_dir():
                item.chmod(0o755)
        source.chmod(0o755)
        shutil.rmtree(source)
        print(f"  superseded forward store {source.name[:12]} removed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))