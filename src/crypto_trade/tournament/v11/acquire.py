"""Bounded V11 public archive acquisition under an explicit exposed-history scope."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import stat
from pathlib import Path

import httpx
import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveStore,
    enumerate_keys,
    list_archive_symbols,
    symbols_prefix,
)
from crypto_trade.tournament.v9.artifacts import atomic_json, digest

from .paths import private_root
from .plan import sha256, utc
from .policy import require_runtime


@dataclasses.dataclass(frozen=True)
class ResearchScope:
    schema: str
    market: str
    start: str
    end: str
    purpose: str
    evaluation_mode: str
    user_words: str
    exposure_evidence_sha256: str

    def __post_init__(self):
        if (
            self.schema != "top40-v11-research-data-scope-v1"
            or self.market != "binance-usdm"
            or self.purpose != "exposed_history_research"
            or self.evaluation_mode != "historical_screening_then_forward"
            or not isinstance(self.user_words, str)
            or not self.user_words.strip()
        ):
            raise ValueError("explicit exposed-history research authority is required")
        sha256(self.exposure_evidence_sha256)
        start, end = utc(self.start), utc(self.end)
        if (
            start >= end
            or end > pd.Timestamp.now(tz="UTC")
            or any(value.day != 1 or value != value.normalize() for value in (start, end))
        ):
            raise ValueError("research archives require complete settled UTC calendar months")

    @property
    def identity(self):
        return digest(dataclasses.asdict(self))

    def periods(self):
        return utc(self.start).strftime("%Y-%m"), (utc(self.end) - pd.Timedelta(days=1)).strftime(
            "%Y-%m"
        )


def catalog(scope, root, *, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    target = private_root(root / "catalog.json", synthetic=synthetic)
    if target.exists():
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not 0 < info.st_size <= 1_048_576
            ):
                raise ValueError("catalog must be a bounded regular file without aliases")
            saved = json.loads(stream.read(1_048_577))
        if saved["scope"] != scope.identity:
            raise ValueError("archive catalog belongs to another research scope")
        return saved
    with httpx.Client(timeout=30) as client:
        symbols = [
            symbol
            for symbol in list_archive_symbols(symbols_prefix("klines_1h_monthly"), client=client)
            if symbol.endswith("USDT")
        ]
    value = dict(
        schema="top40-v11-research-catalog-v1",
        scope=scope.identity,
        purpose="research_only",
        source="Binance public archive catalog",
        performance_selection=False,
        symbols=sorted(symbols),
    )
    atomic_json(target, value)
    return value


def fetch(scope, root, kind, *, synthetic=False):
    if kind not in ("klines_1h_monthly", "mark_1h_monthly", "funding_monthly"):
        raise ValueError("this path accepts only complete monthly research archives")
    root = private_root(root, synthetic=synthetic)
    inventory = catalog(scope, root, synthetic=synthetic)
    start, end = scope.periods()
    keys, listing = enumerate_keys(kind, inventory["symbols"], start=start, end=end, concurrency=8)
    # Validate every period before ArchiveStore creates a file or makes a download request.
    if any(not start <= key.period <= end or key.kind != kind for key in keys):
        raise ValueError("archive selection crosses the authorized research boundary")
    atomic_json(
        private_root(root / (kind + "-listing.json"), synthetic=synthetic),
        dict(scope=scope.identity, listing=listing),
    )
    report = ArchiveStore(
        private_root(root / "archives", synthetic=synthetic),
        log=lambda line: print(line, flush=True),
    ).fetch(
        keys,
        concurrency=8,
        retries=1,
        progress_seconds=30,
    )
    result = dict(
        schema="top40-v11-research-fetch-v1",
        scope=scope.identity,
        kind=kind,
        report=dataclasses.asdict(report),
        evaluation_observations=False,
    )
    atomic_json(private_root(root / (kind + "-fetch.json"), synthetic=synthetic), result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="V11 exposed-history archive preparation")
    parser.add_argument("command", choices=("catalog", "fetch"))
    parser.add_argument("--scope", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument(
        "--kind", choices=("klines_1h_monthly", "mark_1h_monthly", "funding_monthly")
    )
    args = parser.parse_args(argv)
    require_runtime()
    scope = ResearchScope(**json.loads(args.scope.read_text()))
    if args.command == "fetch" and not args.kind:
        parser.error("fetch requires an explicit archive kind")
    result = (
        catalog(scope, args.root)
        if args.command == "catalog"
        else fetch(scope, args.root, args.kind)
    )
    print(json.dumps({key: value for key, value in result.items() if key != "symbols"}, indent=2))
    if "symbols" in result:
        print(f"catalog_symbols={len(result['symbols'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
