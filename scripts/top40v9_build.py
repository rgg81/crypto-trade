"""Top-40 V9 canonical datasets under data/top40v9/canonical, one subcommand each (Tasks 6-12).

    uv run python scripts/top40v9_build.py bars --end 2026-10-04T00:00Z

Every subcommand is a pair, ``add_<name>_arguments(parser)`` and ``cmd_<name>(args) -> int``,
registered by one entry in ``COMMANDS``: a later task adds its pair and its entry.

``bars`` (Task 6) builds ``bars_1h.parquet`` from the verified archives under data/top40v9/raw.
Monthly 1h archives come first. Each hole is then filled from the day's daily archive, fetched when
the store lacks it, and after that from the proxy's REST klines. Settlements and dead-feed tails are
clipped.

The settlements come from ``--settlements``, by default ``<out>/settlements.json`` (Task 7).
Without that file the command refuses, unless ``--no-settlements`` says to clip dead feeds only.

The command also writes:

- ``gaps.parquet``: the gap audit, one row per hour missing from the monthly archives;
- ``clip.parquet``: what clipping removed, and ``clip_dropped_1h.parquet``, the rows it removed;
- ``oracle.parquet``: our unclipped bars aggregated to 8h against V6's snapshot-v6, each difference
  with a reason;
- ``bars_report.json``: counts, provenance, the symbols whose bars stop early without a reason, and
  file digests.

The outputs are written under temporary names first. They are moved into place only when the build
commits (ruling R-BARS-COMMIT, below), one rename each, with ``bars_report.json`` last. A build that
raises, or that does not commit, leaves the canonical files as they were.

**The bootstrap pass.** R-BUILD-ORDER starts with ``bars`` before any ``settlements.json`` exists,
so the first pass runs with ``--no-settlements``: it clips dead-feed tails only, and the lifecycle
build reads its bars to write the settlements. Symbols that end by a settlement then have no reason
for their early end yet, so this pass is expected to exit 4. On the 2026-10 data it names five:
BZRX, DODO, EOS, KEEP and YFII. The second pass, with the settlements, must exit 0.

``oracle`` re-runs the V6 8h oracle on the canonical files, without rebuilding them:

1. It rebuilds the unclipped bars from ``bars_1h.parquet`` and ``clip_dropped_1h.parquet``.
2. It reads each later life of a relisted ticker (``<SYMBOL>@<YYYYMMDD>``, rulings
   R-RELISTED-LIVES and R-LIFE-NAMES) as its ticker again, with Task 7's ``lifecycle.merge_lives``.
3. It writes ``oracle.parquet`` and ``oracle_report.json`` the same way, temporary names first.

With ``--write-explained`` (either command) the allowlist is first rewritten from this run. Each
entry keeps its note only if its difference is unchanged; every other entry gets an empty note, for
a human to write.

Both commands check the differences that need a note against the allowlist,
tournament/top40-v9/oracle-explained.json (ruling R-ORACLE-ALLOWLIST). Exit codes:

- 0: every oracle difference is explained, by its reason or by an entry with a note, and (for
  ``bars``) every symbol that stops early has a reason. ``bars`` commits.
- 3: some oracle differences are new, changed, or listed without a note. They are printed.
  - This includes the rows only Binance's live klines can explain, when the proxy fails during the
    oracle's adjudication: the gate fails closed.
  - ``bars`` commits nothing, whatever else it found (an early end too). Explain the differences
    (``bars --write-explained`` lists them for their notes), then build again. The standalone
    ``oracle`` writes its own two files.
- 4 (``bars``): a symbol's bars stop before ``--end`` with no settlement and no dead feed to explain
  it. The log names it.
  - With settlements, nothing is committed.
  - In the bootstrap pass (``--no-settlements``) the outputs are committed, and ``bars_report.json``
    records ``"status": "bootstrap"`` and the early ends. A build with settlements records
    ``"status": "ok"``.
- 2: refused before writing anything. The archive store is busy, the proxy is unavailable during
  the build, or the settlements file is missing; for ``oracle``, the canonical files are missing.

Anything that raises changes nothing on disk: a malformed archive, a settlement followed by
trading, or an oracle that crashes.
"""

# ruff: noqa: E402, I001 -- the source guard must precede all build imports
from __future__ import annotations

from crypto_trade.tournament.v9 import loadguard as _loadguard  # noqa: F401

import argparse
import datetime as dt
import hashlib
import io
import json
import math
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

_SCRIPT_AT_IMPORT = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

import pandas as pd

from crypto_trade.tournament.v9 import lifecycle
from crypto_trade.tournament.v9.acquire.archives import (
    MAX_CONCURRENCY,
    ArchiveKey,
    ArchiveStore,
    StoreBusyError,
)
from crypto_trade.tournament.v9.acquire.proxy import ProxyClient, ProxyUnavailableError
from crypto_trade.tournament.v9.bars import (
    BUCKET_FIELD,
    DAILY_KIND,
    DEAD_FEED_MIN_RUN,
    EXPLAINED_REASONS,
    MONTHLY_KIND,
    Settlement,
    adjudicate_rest,
    aggregate_8h,
    build_bars_1h,
    check_allowlist,
    clip,
    clipped_rows,
    dead_feed_tail,
    early_ends,
    explain_oracle,
    load_allowlist,
    oracle_compare,
    oracle_entries,
    read_v6_bars_8h,
    write_allowlist,
)
from crypto_trade.tournament.v9.datasets import validate_frame
from crypto_trade.tournament.v9.lifecycle import lifecycle_command, lives_command
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.windows import utc

REPO = Path(__file__).resolve().parents[1]
RAW = REPO / "data" / "top40v9" / "raw"
CANONICAL = REPO / "data" / "top40v9" / "canonical"
LOG_DIR = REPO / "logs"
# The V6 worktree sits beside this one; its snapshot holds Binance's own 8h klines.
V6_SNAPSHOT = REPO / "data" / "top40v9" / "reference-observations"
# The allowlist of oracle differences a human has explained (ruling R-ORACLE-ALLOWLIST).
EXPLAINED = REPO / "tournament" / "top40-v9" / "oracle-explained.json"
# How long after a bar's close the proxy counts it as closed (acquire.proxy.CLOSED_GRACE), plus 1 s.
CLOSED_MARGIN = pd.Timedelta(seconds=61)


class Log:
    """Timestamped lines to ``path`` (appended) and to stdout, written once if they are the same."""

    def __init__(self, path: Path | None, tag: str) -> None:
        self._tag = tag
        self._file: TextIO | None = None
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a", encoding="utf-8", buffering=1)
        try:
            same = os.path.samestat(os.fstat(sys.stdout.fileno()), os.fstat(handle.fileno()))
        except (OSError, ValueError, AttributeError):
            same = False
        if same:
            handle.close()  # stdout is the log: write through it, so stderr shares its offset
        else:
            self._file = handle

    def __call__(self, message: str) -> None:
        stamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = f"{stamp} [{self._tag}] {message}"
        print(line, flush=True)
        if self._file is not None:
            self._file.write(line + "\n")

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def load_symbols(path: Path) -> list[str]:
    """Symbols from a candidates JSON (``{"symbols": [...]}``), a JSON list, or one per line."""

    text = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        lines = (line.split("#", 1)[0].strip() for line in text.splitlines())
        return [line for line in lines if line]
    symbols = payload["symbols"] if isinstance(payload, dict) else payload
    if not isinstance(symbols, list) or not all(isinstance(symbol, str) for symbol in symbols):
        raise ValueError(f"{path} holds no list of symbols")
    return symbols


def write_parquet(frame: pd.DataFrame, path: Path) -> dict[str, Any]:
    """Write ``frame`` (zstd, no index) through a temporary file; return its receipt."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.part")
    frame.to_parquet(temporary, compression="zstd", index=False)
    os.replace(temporary, path)
    return {"rows": len(frame), "bytes": path.stat().st_size, "sha256": sha256_file(path)}


class Staged:
    """Outputs written under temporary names in ``directory`` and moved into place by ``commit``,
    one rename each, in the order staged. ``discard`` deletes them instead."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._parts: list[tuple[Path, Path]] = []

    def parquet(self, frame: pd.DataFrame, name: str) -> dict[str, Any]:
        """Stage ``frame`` (zstd, no index) as ``name``; return its receipt."""

        part = self._part(name)
        frame.to_parquet(part, compression="zstd", index=False)
        return {"rows": len(frame), "bytes": part.stat().st_size, "sha256": sha256_file(part)}

    def json(self, payload: Any, name: str) -> None:
        part = self._part(name)
        part.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    def commit(self) -> None:
        for part, target in self._parts:
            os.replace(part, target)
        self._parts.clear()

    def discard(self) -> None:
        for part, _ in self._parts:
            part.unlink(missing_ok=True)
        self._parts.clear()

    def _part(self, name: str) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        part = self.directory / f".{name}.part"
        self._parts.append((part, self.directory / name))
        return part


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.part")
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iso(value: Any) -> str | None:
    return None if value is None or pd.isna(value) else pd.Timestamp(value).isoformat()


# --- bars (Task 6) -------------------------------------------------------------------------------


def add_bars_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=str(RAW), help="the archive store (default %(default)s)")
    parser.add_argument("--out", default=str(CANONICAL), help="default %(default)s")
    parser.add_argument("--symbols-file", default=str(RAW / "candidates.json"))
    parser.add_argument("--start", default=POLICY.windows.warmup_start, help="a whole UTC hour")
    parser.add_argument(
        "--end", help="exclusive, a whole UTC hour; default the hour after the last closed bar"
    )
    parser.add_argument(
        "--oracle",
        action="append",
        help=f"V6 8h bars directory or file (repeatable, later wins); default {V6_SNAPSHOT}",
    )
    parser.add_argument("--no-oracle", action="store_true", help="skip the V6 8h oracle")
    parser.add_argument(
        "--explained", default=str(EXPLAINED), help="the oracle allowlist (default %(default)s)"
    )
    parser.add_argument(
        "--write-explained",
        action="store_true",
        help="rewrite the allowlist from this run first; changed or new entries get empty notes",
    )
    parser.add_argument("--no-rest", action="store_true", help="never ask the proxy")
    parser.add_argument(
        "--no-fetch-daily", action="store_true", help="read only daily archives already stored"
    )
    settlements = parser.add_mutually_exclusive_group()
    settlements.add_argument(
        "--settlements",
        help='JSON {"SYMBOL": "ISO time" | [[settled_at, resumed_at|null], ...]}; default '
        "<out>/settlements.json, which must exist unless --no-settlements",
    )
    settlements.add_argument(
        "--no-settlements", action="store_true", help="clip dead-feed tails only"
    )
    parser.add_argument(
        "--min-dead-run", type=int, default=DEAD_FEED_MIN_RUN, help="dead-feed tail length"
    )
    parser.add_argument("--concurrency", type=int, default=MAX_CONCURRENCY)
    parser.add_argument("--log", help="default logs/top40v9_build_bars.log")


def cmd_bars(args: argparse.Namespace) -> int:
    log = Log(Path(args.log) if args.log else LOG_DIR / "top40v9_build_bars.log", "top40v9-bars")
    try:
        return _bars(args, log)
    finally:
        log.close()


def _bars(args: argparse.Namespace, log: Log) -> int:
    root = Path(args.root)
    store = ArchiveStore(root, log=log)
    busy = [kind for kind in (MONTHLY_KIND, DAILY_KIND) if store.is_busy(kind)]
    if busy:
        log(f"another process is writing {', '.join(busy)} under {root}; not building")
        return 2
    symbols = load_symbols(Path(args.symbols_file))
    if args.no_settlements:
        settlements_file: Path | None = None
        settlements: dict[str, Settlement] = {}
    else:
        settlements_file = (
            Path(args.settlements) if args.settlements else Path(args.out) / "settlements.json"
        )
        if not settlements_file.exists():
            log(
                f"not built: no settlements at {settlements_file}; pass --settlements FILE, or "
                "--no-settlements to clip dead-feed tails only"
            )
            return 2
        settlements = plain_bars_settlements(load_settlements(settlements_file))
    start = utc(args.start)
    end = utc(args.end) if args.end else (pd.Timestamp.now(tz="UTC") - CLOSED_MARGIN).floor("h")
    log(
        f"bars: {len(symbols)} symbols from {args.symbols_file}, [{start}, {end}), store {root}, "
        f"rest {'off' if args.no_rest else 'on'}, daily fetch "
        f"{'off' if args.no_fetch_daily else 'on'}, settlements "
        f"{settlements_file or 'none (dead-feed tails only)'}"
    )
    proxy = None if args.no_rest else ProxyClient()
    try:
        return _build(args, log, store, symbols, start, end, proxy, settlements, settlements_file)
    finally:
        if proxy is not None:
            proxy.close()


def _build(
    args: argparse.Namespace,
    log: Log,
    store: ArchiveStore,
    symbols: list[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    proxy: ProxyClient | None,
    settlements: Mapping[str, Settlement],
    settlements_file: Path | None,
) -> int:
    out = Path(args.out)

    def fetch_daily(keys: list[ArchiveKey], *, recheck_absent: bool) -> None:
        report = store.fetch(keys, concurrency=args.concurrency, recheck_absent=recheck_absent)
        log(f"daily fetch{' (absent keys rechecked)' if recheck_absent else ''}: {report}")

    try:
        raw, gaps = build_bars_1h(
            store,
            symbols,
            start=start,
            end=end,
            proxy=proxy,
            fetch_daily=None if args.no_fetch_daily else fetch_daily,
            log=log,
        )
    except (StoreBusyError, ProxyUnavailableError) as error:
        log(f"not built: {type(error).__name__}: {error}")
        return 2

    dead = dead_feed_tail(raw, min_run=args.min_dead_run)
    bars, clipped = clip(raw, settlements, dead)
    early = early_ends(bars, clipped, end=end)
    from crypto_trade.tournament.v9.unobserved import filter_early_ends, load_review

    unknown_review = load_review(store.root)
    early, unknown_sources = filter_early_ends(unknown_review, bars, early)
    args.unobserved_trade_data = (
        None
        if unknown_review is None
        else dict(declaration=unknown_review["descriptor"], source_cases=unknown_sources)
    )
    staged = Staged(out)
    try:
        status = _stage_build(
            args,
            log,
            store,
            symbols,
            start,
            end,
            proxy,
            raw,
            gaps,
            dead,
            bars,
            clipped,
            early,
            settlements_file,
            staged,
        )
    except BaseException:
        staged.discard()
        raise
    if not bars_commits(status, bootstrap=settlements_file is None):
        staged.discard()
        log(
            f"NOT COMMITTED: exit {status}; the canonical files under {out} are unchanged "
            "(ruling R-BARS-COMMIT)"
        )
        return status
    staged.commit()
    log(f"wrote {out}: bars_1h, gaps, clip, clip_dropped_1h, oracle and bars_report; exit {status}")
    return status


def bars_commits(status: int, *, bootstrap: bool) -> bool:
    """Whether a ``bars`` build with exit ``status`` replaces the canonical files (R-BARS-COMMIT).

    A pass commits; an oracle failure (3) never does; an unexplained early end (4) commits only in
    the bootstrap pass, which has no settlements to explain it yet.
    """

    return status == 0 or (status == 4 and bootstrap)


def _stage_build(
    args: argparse.Namespace,
    log: Log,
    store: ArchiveStore,
    symbols: list[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    proxy: ProxyClient | None,
    raw: pd.DataFrame,
    gaps: Any,
    dead: pd.DataFrame,
    bars: pd.DataFrame,
    clipped: pd.DataFrame,
    early: pd.DataFrame,
    settlements_file: Path | None,
    staged: Staged,
) -> int:
    """Stage every output of ``bars``, the oracle's included; return the exit status."""

    root = Path(args.root)
    outputs = {
        "bars_1h.parquet": staged.parquet(bars, "bars_1h.parquet"),
        "gaps.parquet": staged.parquet(gaps.missing, "gaps.parquet"),
        "clip.parquet": staged.parquet(clipped, "clip.parquet"),
        "clip_dropped_1h.parquet": staged.parquet(
            clipped_rows(raw, clipped), "clip_dropped_1h.parquet"
        ),
    }
    log(
        f"staged bars_1h: {len(bars)} bars of {bars['symbol'].nunique()} symbols "
        f"({len(raw) - len(bars)} clipped)"
    )
    summarise_gaps(gaps, log)
    for row in clipped.itertuples():
        log(
            f"clip {row.symbol}: {row.reason} from {row.cut_at}"
            + ("" if pd.isna(row.resume_at) else f" to {row.resume_at}")
            + f", {row.bars_dropped} bars dropped ({row.traded_bars_dropped} with volume)"
        )
    for row in early.itertuples():
        log(
            f"EARLY END {row.symbol}: its bars stop at {row.last_bar}, before the last hour of the "
            "window, with no settlement and no dead feed to explain it"
        )

    status, oracle_receipt = 0, None
    if not args.no_oracle:
        sources = [Path(path) for path in (args.oracle or [V6_SNAPSHOT])]
        oracle, oracle_receipt, status = run_oracle(
            raw, sources, log, proxy, Path(args.explained), write=args.write_explained
        )
        outputs["oracle.parquet"] = staged.parquet(oracle, "oracle.parquet")
    if not early.empty:
        status = status or 4  # an oracle failure (3) stands: it never commits
        log(
            f"EARLY ENDS: {len(early)} symbol(s) stop early without a reason; settle them in "
            "the settlements file or explain the missing data"
        )

    report = {
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        # committed only as a pass or a bootstrap pass (R-BARS-COMMIT)
        "status": "bootstrap" if settlements_file is None else "ok",
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "store": str(root.resolve()),
        "symbols_file": str(Path(args.symbols_file).resolve()),
        "symbols": {
            "requested": len(set(symbols)),
            "built": int(raw["symbol"].nunique()),
            "without_monthly_bars": sorted(set(symbols) - set(raw["symbol"])),
        },
        "monthly_archives": archive_census(store, symbols, start, end),
        "rest": not args.no_rest,
        "fetch_daily": not args.no_fetch_daily,
        "rows": {"raw": len(raw), "bars_1h": len(bars)},
        "sources": {str(k): int(v) for k, v in raw["source"].value_counts().sort_index().items()},
        "gaps": gap_receipt(gaps, raw),
        "unobserved_trade_data": getattr(args, "unobserved_trade_data", None),
        "dead_feed": [
            {
                "symbol": row.symbol,
                "first_dead_hour": iso(row.first_dead_hour),
                "dead_bars": int(row.dead_bars),
            }
            for row in dead.itertuples()
        ],
        "settlements": None if settlements_file is None else str(settlements_file.resolve()),
        "settlements_sha256": None if settlements_file is None else sha256_file(settlements_file),
        "clip": [
            {
                "symbol": row.symbol,
                "reason": row.reason,
                "cut_at": iso(row.cut_at),
                "resume_at": iso(row.resume_at),
                "bars_dropped": int(row.bars_dropped),
                "traded_bars_dropped": int(row.traded_bars_dropped),
            }
            for row in clipped.itertuples()
        ],
        "early_ends": [
            {"symbol": row.symbol, "last_bar": iso(row.last_bar)} for row in early.itertuples()
        ],
        "oracle": oracle_receipt,
        "outputs": outputs,
    }
    staged.json(report, "bars_report.json")
    return status


def load_settlements(path: Path) -> dict[str, Settlement]:
    """``{"SYMBOL": "ISO time"}`` or ``{"SYMBOL": [["ISO settled_at", "ISO resumed_at" or null],
    ...]}`` (a relisted ticker), as ``bars.clip`` takes them."""

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"{path} must hold a JSON object of symbol -> settlement")
    settlements: dict[str, Settlement] = {}
    for symbol, value in payload.items():
        if isinstance(value, list):
            settlements[str(symbol)] = [
                (utc(str(start)), None if stop is None else utc(str(stop))) for start, stop in value
            ]
        else:
            settlements[str(symbol)] = utc(str(value))
    return settlements


def plain_bars_settlements(
    settlements: Mapping[str, Settlement],
) -> dict[str, list[tuple[pd.Timestamp, pd.Timestamp | None]]]:
    """``settlements`` as the bars build reads them: by plain ticker, through Task 7's
    ``lifecycle.plain_settlements``.

    The build holds one series per ticker, and the lives are split after it (R-RELISTED-LIVES), so
    a post-``lives`` file clips exactly as the pre-``lives`` one. An instant becomes an open-ended
    interval.
    """

    return lifecycle.plain_settlements(
        {
            symbol: [(value, None)] if isinstance(value, pd.Timestamp) else list(value)
            for symbol, value in settlements.items()
        }
    )


def run_oracle(
    raw: pd.DataFrame,
    sources: list[Path],
    log: Callable[[str], None],
    proxy: ProxyClient | None,
    explained: Path,
    *,
    write: bool,
) -> tuple[pd.DataFrame, dict[str, Any], int]:
    """Our unclipped bars aggregated to 8h against V6's 8h bars: the oracle, its receipt, and the
    exit status (0 pass, 3 differences new, changed or listed without a note).

    Every difference gets a reason. With a proxy, the open ones are settled against Binance's live
    klines. What still needs a note is checked against the allowlist at ``explained``. With
    ``write``, the allowlist is first rewritten from this run, keeping notes only for unchanged
    differences.
    """

    symbols = set(raw["symbol"])
    frames = [read_v6_bars_8h(source, symbols=symbols) for source in sources]
    v6 = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
    if len(frames) > 1:
        v6 = v6.drop_duplicates(["symbol", "open_time"], keep="last")
        v6 = v6.sort_values(["symbol", "open_time"], kind="stable", ignore_index=True)
    ours = aggregate_8h(raw)
    oracle = explain_oracle(oracle_compare(ours, v6), raw, v6)
    adjudicated = False
    if proxy is not None:
        try:
            oracle = adjudicate_rest(oracle, raw, proxy, log=log)
            adjudicated = True
        except ProxyUnavailableError as error:
            log(f"oracle: not adjudicated, the proxy is unavailable: {error}")
    common = symbols & set(v6["symbol"])
    by_reason = oracle["reason"].value_counts().sort_index()
    open_rows = oracle[~oracle["reason"].isin(EXPLAINED_REASONS)]
    log(
        f"oracle: {len(ours)} complete 8h buckets of ours vs {len(v6)} V6 bars over "
        f"{len(common)} common symbols: {len(oracle)} differences"
        + "".join(f"; {reason} {count}" for reason, count in by_reason.items())
    )

    if explained.exists():
        listed = load_allowlist(explained)
        log(f"oracle: allowlist {explained} holds {len(listed)} entries")
    else:
        listed = []
        log(f"oracle: no allowlist at {explained}")
    if write:
        listed = write_allowlist(explained, oracle_entries(oracle), previous=listed)
        unnoted = sum(1 for entry in listed if not entry["note"].strip())
        log(f"oracle: wrote {len(listed)} entries to {explained} ({unnoted} without a note)")
    check = check_allowlist(oracle, listed)
    for entry in check.new[:60]:
        log(f"  NEW      {_difference(entry)}")
    for found, known in check.changed[:60]:
        log(f"  CHANGED  {_difference(found)}  (listed: {_difference(known, key=False)})")
    for entry in check.stale[:60]:
        log(f"  STALE    {_difference(entry)}")
    if check.stale:
        log(f"oracle: {len(check.stale)} allowlist entries no longer match a difference (stale)")
    failing = {(entry["symbol"], entry["open_time"]) for entry in check.new}
    failing |= {(found["symbol"], found["open_time"]) for found, _ in check.changed}
    status = 0 if check.passed else 3
    if status:
        log(
            f"ORACLE: {len(check.new)} new and {len(check.changed)} changed difference(s) in "
            f"{len(failing)} bucket(s): explain them in tournament/top40-v9/data-notes.md and "
            f"list them in {explained}"
        )
    else:
        log(
            f"ORACLE: pass ({len(oracle)} differences: {len(oracle) - len(open_rows)} explained by "
            f"their reason, {len(open_rows)} by {len(check.accepted)} allowlist entries)"
        )
    receipt = {
        "sources": [str(source.resolve()) for source in sources],
        "compared_symbols": len(common),
        "ours_buckets": len(ours),
        "v6_bars": len(v6),
        "rows": len(oracle),
        "by_issue": {
            str(k): int(v) for k, v in oracle["issue"].value_counts().sort_index().items()
        },
        "by_reason": {str(k): int(v) for k, v in by_reason.items()},
        "explained_reasons": list(EXPLAINED_REASONS),
        "adjudicated_with_rest": adjudicated,
        "open_rows": len(open_rows),
        "needs_note": len(failing),
        "allowlist": {
            "path": str(explained.resolve()),
            "sha256": sha256_file(explained) if explained.exists() else None,
            "entries": len(listed),
            "accepted": len(check.accepted),
            "new": len(check.new),
            "changed": len(check.changed),
            "stale": len(check.stale),
        },
    }
    return oracle, receipt, status


def _difference(entry: dict[str, Any], *, key: bool = True) -> str:
    def brief(value: Any) -> str:
        if value is None:
            return "-"
        if isinstance(value, dict):
            return "bucket"
        return repr(value)

    text = f"{entry['reason']} ours={brief(entry['ours'])} v6={brief(entry['v6'])}"
    if not key:
        return text
    field = entry["field"] if entry["field"] != BUCKET_FIELD else "(whole bucket)"
    return f"{entry['symbol']:16s} {entry['open_time']} {field:24s} {text}"


def summarise_gaps(gaps: Any, log: Callable[[str], None]) -> None:
    runs = gaps.runs()
    log(
        f"gaps: {len(gaps.missing)} hours missing from the monthly archives in {len(runs)} runs; "
        + ", ".join(
            f"{origin or 'unfilled'} {count}"
            for origin, count in gaps.missing["filled_from"].value_counts().sort_index().items()
        )
    )
    for row in gap_windows(runs).head(60).itertuples():
        log(
            f"  {row.first_hour} .. {row.last_hour} {row.filled_from or 'UNFILLED':8s} "
            f"{row.symbols:4d} symbols: {row.names}"
        )


def gap_windows(runs: pd.DataFrame) -> pd.DataFrame:
    """Runs grouped by (first hour, last hour, origin): how many symbols share each window."""

    if runs.empty:
        return pd.DataFrame(columns=["first_hour", "last_hour", "filled_from", "symbols", "names"])
    grouped = runs.groupby(["first_hour", "last_hour", "filled_from"], sort=True, observed=True)
    windows = grouped["symbol"].agg(
        symbols="size",
        names=lambda names: ",".join(sorted(names)[:12]) + (" ..." if len(names) > 12 else ""),
    )
    return windows.reset_index()


def gap_receipt(gaps: Any, raw: pd.DataFrame) -> dict[str, Any]:
    runs = gaps.runs()
    windows = gap_windows(runs)
    return {
        "unfilled": unfilled_context(runs[runs["filled_from"] == ""], raw),
        "hours": len(gaps.missing),
        "runs": len(runs),
        "filled_from": {
            str(k or "unfilled"): int(v)
            for k, v in gaps.missing["filled_from"].value_counts().sort_index().items()
        },
        "windows": [
            {
                "first_hour": iso(row.first_hour),
                "last_hour": iso(row.last_hour),
                "filled_from": row.filled_from,
                "symbols": int(row.symbols),
                "names": row.names,
            }
            for row in windows.itertuples()
        ],
    }


def unfilled_context(runs: pd.DataFrame, raw: pd.DataFrame) -> list[dict[str, Any]]:
    """Each unfilled run with the bars either side of it. A dead feed before (zero volume) and new
    prices after mark a ticker that came back as a new contract."""

    held = raw[raw["symbol"].isin(set(runs["symbol"]))]
    context: list[dict[str, Any]] = []
    for row in runs.itertuples():
        bars = held[held["symbol"] == row.symbol]
        before = bars[bars["open_time"] < row.first_hour].tail(1)
        after = bars[bars["open_time"] > row.last_hour].head(1)
        context.append(
            {
                "symbol": row.symbol,
                "first_hour": iso(row.first_hour),
                "last_hour": iso(row.last_hour),
                "hours": int(row.hours),
                "before": _bar_brief(before),
                "after": _bar_brief(after),
            }
        )
    return context


def _bar_brief(frame: pd.DataFrame) -> dict[str, Any] | None:
    if frame.empty:
        return None
    bar = frame.iloc[0]
    return {
        "open_time": iso(bar["open_time"]),
        "close": float(bar["close"]),
        "volume": float(bar["volume"]),
    }


def archive_census(
    store: ArchiveStore, symbols: list[str], start: pd.Timestamp, end: pd.Timestamp
) -> dict[str, Any]:
    """The store's status of every monthly archive of ``symbols`` in the window."""

    periods = pd.period_range(
        start.strftime("%Y-%m"), (end - pd.Timedelta(microseconds=1)).strftime("%Y-%m"), freq="M"
    )
    counts: dict[str, int] = {}
    problems: dict[str, list[str]] = {"failed": [], "absent": []}
    for symbol in sorted(set(symbols)):
        for period in periods:
            key = ArchiveKey(MONTHLY_KIND, symbol, period.strftime("%Y-%m"))
            status = store.status(key)
            counts[status] = counts.get(status, 0) + 1
            if status in problems:
                problems[status].append(str(key))
    return {"counts": dict(sorted(counts.items())), **problems}


# --- oracle (Task 6, ruling R-ORACLE-ALLOWLIST) -----------------------------------------------


def add_oracle_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--canonical", default=str(CANONICAL), help="default %(default)s")
    parser.add_argument(
        "--oracle",
        action="append",
        help=f"V6 8h bars directory or file (repeatable, later wins); default {V6_SNAPSHOT}",
    )
    parser.add_argument(
        "--explained", default=str(EXPLAINED), help="the oracle allowlist (default %(default)s)"
    )
    parser.add_argument(
        "--write-explained",
        action="store_true",
        help="rewrite the allowlist from this run first; changed or new entries get empty notes",
    )
    parser.add_argument("--no-rest", action="store_true", help="do not adjudicate with the proxy")
    parser.add_argument("--log", help="default logs/top40v9_build_oracle.log")


def cmd_oracle(args: argparse.Namespace) -> int:
    log = Log(
        Path(args.log) if args.log else LOG_DIR / "top40v9_build_oracle.log", "top40v9-oracle"
    )
    try:
        return _oracle(args, log)
    finally:
        log.close()


def _oracle(args: argparse.Namespace, log: Log) -> int:
    canonical = Path(args.canonical)
    inputs = [canonical / "bars_1h.parquet", canonical / "clip_dropped_1h.parquet"]
    missing = [str(path) for path in inputs if not path.exists()]
    if missing:
        log(f"not checked: {', '.join(missing)} missing; run `bars` first")
        return 2
    raw = pd.concat([pd.read_parquet(path) for path in inputs], ignore_index=True)
    raw = validate_frame(
        "bars_1h", raw.sort_values(["symbol", "open_time"], kind="stable", ignore_index=True)
    )
    lives = int(raw["symbol"].str.contains(lifecycle.LIFE_SEPARATOR, regex=False).sum())
    merged, _ = lifecycle.merge_lives(raw)  # V6's 8h bars never split a ticker's lives
    raw = validate_frame("bars_1h", merged)
    log(
        f"oracle: {len(raw)} unclipped bars of {raw['symbol'].nunique()} symbols from {canonical}"
        + (f" ({lives} bars of later lives read as their tickers again)" if lives else "")
    )
    sources = [Path(path) for path in (args.oracle or [V6_SNAPSHOT])]
    proxy = None if args.no_rest else ProxyClient()
    try:
        oracle, receipt, status = run_oracle(
            raw, sources, log, proxy, Path(args.explained), write=args.write_explained
        )
    finally:
        if proxy is not None:
            proxy.close()
    staged = Staged(canonical)
    try:
        receipt = {
            "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "inputs": {path.name: sha256_file(path) for path in inputs},
            **receipt,
            "oracle.parquet": staged.parquet(oracle, "oracle.parquet"),
        }
        staged.json(receipt, "oracle_report.json")
    except BaseException:
        staged.discard()
        raise
    staged.commit()
    log(f"wrote {canonical / 'oracle_report.json'}; exit {status}")
    return status


# --- funding (Task 9) ----------------------------------------------------------------------------


def add_funding_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=str(RAW), help="the archive store (default %(default)s)")
    parser.add_argument("--out", default=str(CANONICAL), help="default %(default)s")
    parser.add_argument("--symbols-file", default=str(RAW / "candidates.json"))
    parser.add_argument("--start", default=POLICY.windows.warmup_start, help="a whole UTC hour")
    parser.add_argument(
        "--end",
        help="exclusive, a whole UTC hour; default the hour after the last hour whose funding "
        "has settled",
    )
    parser.add_argument("--no-rest", action="store_true", help="never ask the proxy")
    settlements = parser.add_mutually_exclusive_group()
    settlements.add_argument(
        "--settlements",
        help="Task 7's settlements.json, for relisted contracts (ruling R-FUNDING-RELIST); "
        "default <out>/settlements.json, which must exist unless --no-settlements",
    )
    settlements.add_argument(
        "--no-settlements",
        action="store_true",
        help="no relisting resets (an interval over 8 hours still refuses the build)",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_funding.log")
    parser.add_argument(
        "--inactive-funding-review",
        help="independently reviewed fixed-window inactive reference domains",
    )
    parser.add_argument(
        "--inactive-funding-approval",
        help="independent approval of that exact inactive-domain review",
    )


def cmd_funding(args: argparse.Namespace) -> int:
    """``funding.parquet`` and ``funding_report.json``: every funding event of the symbols, with
    its mark. Exit codes; nothing is written unless 0:

    - 0: written.
    - 2: the archive store is busy, the proxy is unavailable, ``--end`` lies past the last hour
      whose funding has settled, or the settlements file (``--settlements``, by default
      ``<out>/settlements.json``) is missing without ``--no-settlements``.
    - 3: an interval over 8 hours remains inside a contract life after relisting resets
      (R-FUNDING-RELIST) and the existing lifecycle/snapshot exclusions. Without canonical
      bars, every long interval remains blocking.
    """

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_funding.log"
    log = Log(path, "top40v9-funding")
    try:
        return _funding(args, log)
    finally:
        log.close()


def _funding(args: argparse.Namespace, log: Log) -> int:
    # Imported here, so that this subcommand stays one block of a file other tasks extend.
    from crypto_trade.tournament.v9.funding import (
        DEFAULT_INTERVAL_HOURS,
        FundingLifeScope,
        MARK_KIND,
        MONTHLY_KIND,
        UnfilledSpan,
        archive_horizon,
        blocking_long_intervals,
        build_funding,
        build_mark_1h,
        settled_end,
    )
    from crypto_trade.tournament.v9.funding_capture import FundingRestCapture
    from crypto_trade.tournament.v9 import inactive_funding

    root, out = Path(args.root), Path(args.out)
    store = ArchiveStore(root, log=log)
    busy = [kind for kind in (MONTHLY_KIND, MARK_KIND) if store.is_busy(kind)]
    if busy:
        log(f"another process is writing {', '.join(busy)} under {root}; not building")
        return 2
    symbols = load_symbols(Path(args.symbols_file))
    start, settled = utc(args.start), settled_end()
    end = utc(args.end) if args.end else settled
    if end > settled:
        log(f"end {end} is after {settled}, the last hour whose funding has settled; not building")
        return 2
    named: Path | None = None
    settlements: dict[str, Settlement] | None = None
    if not args.no_settlements:
        named = Path(args.settlements) if args.settlements else out / "settlements.json"
        if not named.exists():
            log(
                f"not built: no settlements at {named}; pass --settlements FILE, or "
                "--no-settlements to build without relisting resets"
            )
            return 2
        settlements = load_settlements(named)
    scope, scope_inputs = None, None
    contracts_path = out / "contracts.parquet"
    if not args.no_settlements and contracts_path.exists():
        contracts_bytes = contracts_path.read_bytes()
        contracts = pd.read_parquet(io.BytesIO(contracts_bytes))
        contracts_sha = hashlib.sha256(contracts_bytes).hexdigest()
        lifecycle_path = out / "lifecycle_report.json"
        if not lifecycle_path.exists():
            raise ValueError("funding scope requires this canonical lifecycle receipt")
        lifecycle_bytes = lifecycle_path.read_bytes()
        lifecycle_report = json.loads(lifecycle_bytes)
        expected_outputs = lifecycle_report.get("outputs", {})
        if (
            lifecycle_report.get("status") != 0
            or expected_outputs.get("contracts.parquet", {}).get("sha256") != contracts_sha
            or expected_outputs.get("settlements.json", {}).get("sha256") != sha256_file(named)
        ):
            raise ValueError("funding scope canonical inputs differ from their lifecycle receipt")
        domains = (
            inactive_funding.load_domains(
                args.inactive_funding_review,
                args.inactive_funding_approval,
                raw_root=root,
                frames={
                    "contracts": contracts,
                    "bars_1h": pd.read_parquet(out / "bars_1h.parquet", columns=["symbol"]),
                },
                metadata_paths=[
                    Path(row["path"])
                    for row in lifecycle_report.get("inputs", {}).get("exchange_info", [])
                ],
                start=start,
                end=end,
            )
            if args.inactive_funding_review or args.inactive_funding_approval
            else None
        )
        scope = FundingLifeScope(contracts, settlements or {}, inactive_domains=domains)
        scope_inputs = {
            "contracts": {"path": str(contracts_path.resolve()), "sha256": contracts_sha},
            "settlements": {"path": str(named.resolve()), "sha256": sha256_file(named)},
            "lifecycle": {
                "path": str(lifecycle_path.resolve()),
                "sha256": hashlib.sha256(lifecycle_bytes).hexdigest(),
                "inputs": lifecycle_report.get("inputs"),
            },
        }
        if domains is not None:
            scope_inputs["inactive_funding_review"] = domains.review
            scope_inputs["inactive_funding_approval"] = domains.approval_held
    elif args.inactive_funding_review or args.inactive_funding_approval:
        raise ValueError("inactive funding requires this canonical reconciled life scope")
    log(
        f"funding: {len(symbols)} symbols from {args.symbols_file}, [{start}, {end}), store "
        f"{root}, rest {'off' if args.no_rest else 'on'}, settlements {named or 'none'}"
    )
    marks = build_mark_1h(store, symbols, start=start, end=end, log=log)
    unfilled: list[UnfilledSpan] = []
    scope_report = {}
    rest_capture = None
    proxy: ProxyClient | None = None
    try:
        if not args.no_rest:
            if scope is not None:
                rest_capture = FundingRestCapture(root / "funding_rest")
                proxy = rest_capture.wrap(ProxyClient(transport=rest_capture.transport()))
            else:
                proxy = ProxyClient()  # strict standalone API, without canonical scope
        funding = build_funding(
            store,
            symbols,
            start=start,
            end=end,
            proxy=proxy,
            mark_1h=marks,
            settlements=settlements,
            life_scope=scope,
            scope_report=scope_report,
            unfilled=unfilled,
            log=log,
        )
    except ProxyUnavailableError as error:
        log(f"not built: {type(error).__name__}: {error}")
        return 2
    finally:
        if proxy is not None:
            proxy.close()
        elif rest_capture is not None:
            rest_capture.finish()
    raw_long = funding[funding["interval_hours"] > DEFAULT_INTERVAL_HOURS]
    bars_path = out / "bars_1h.parquet"
    bars, bars_binding = None, None
    if len(raw_long) and bars_path.exists():
        bars_bytes = bars_path.read_bytes()
        bars_binding = {
            "path": str(bars_path.resolve()),
            "sha256": hashlib.sha256(bars_bytes).hexdigest(),
        }
        bars = pd.read_parquet(io.BytesIO(bars_bytes))
    long, excluded = blocking_long_intervals(funding, bars=bars, settlements=settlements or {})
    excluded_counts = dict.fromkeys(
        ("settled_gap", "after_final", "before_first_bar", "after_last_real_bar"), 0
    )
    for row in excluded:
        excluded_counts[row["reason"]] += 1
    if excluded:
        log(
            f"funding interval gate: {len(excluded)} long intervals already excluded by "
            f"lifecycle/snapshot rules {excluded_counts}; original rows and intervals retained"
        )
    if len(long):
        for row in long.head(20).itertuples(index=False):
            log(f"  {row.symbol} {row.funding_time}: {row.interval_hours:g} h")
        log(
            f"not written: {len(long)} events read an interval over {DEFAULT_INTERVAL_HOURS:g} "
            "hours after the relisting resets and existing lifecycle/snapshot exclusions"
        )
        return 3
    requested = set(symbols)
    relisted = sorted(
        symbol
        for symbol, value in (settlements or {}).items()
        if symbol in requested
        and isinstance(value, list)
        and any(stop is not None for _, stop in value)
    )
    horizon = archive_horizon(store, symbols, start=start, end=end)
    outputs = {"funding.parquet": write_parquet(funding, out / "funding.parquet")}
    if scope is not None and scope.inactive_domains is not None:
        write_json(out / inactive_funding.RECEIPT_NAME, scope.inactive_domains.receipt())
        outputs[inactive_funding.RECEIPT_NAME] = {
            "sha256": sha256_file(out / inactive_funding.RECEIPT_NAME)
        }
    report = {
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "store": str(root.resolve()),
        "symbols_file": str(Path(args.symbols_file).resolve()),
        "rest": not args.no_rest,
        "life_scope": None if scope is None else {"inputs": scope_inputs, **scope_report},
        "rest_capture": None if rest_capture is None else rest_capture.receipt(),
        "settlements": None
        if named is None or settlements is None
        else {
            "path": str(named.resolve()),
            "sha256": sha256_file(named),
            "keys": len(settlements),
            "relisted": relisted,
        },
        "rest_holes_unfilled": [
            {
                "symbol": span.symbol,
                "start": iso(span.start),
                "end": iso(span.end),
                "reason": span.reason,
            }
            for span in unfilled
        ],
        "archive_horizon": horizon,
        **funding_receipt(funding, symbols, horizon),
        "long_interval_gate": {
            "bars": bars_binding,
            "rules": ["R-LIVES-GAP", "R-FUNDING-AFTER-FINAL", "R-SNAPSHOT-PRELAUNCH-FUNDING"],
            "raw_long_intervals": len(raw_long),
            "blocking_long_intervals": len(long),
            "excluded": excluded,
            "excluded_counts": excluded_counts,
        },
        "outputs": outputs,
    }
    write_json(out / "funding_report.json", report)
    log(
        f"wrote {out / 'funding.parquet'}: {len(funding)} events of "
        f"{report['symbols']['with_events']} symbols, {report['mark_price']['nan']} without a "
        f"mark; interval hours {report['interval_hours']}"
    )
    return 0


def funding_receipt(
    funding: pd.DataFrame, symbols: list[str], horizon: str | None
) -> dict[str, Any]:
    """The report's view of the frame: counts by source, mark and interval, the intervals longer
    than the default (relistings, long halts), and the REST rows split into hole fills (before the
    end of the archive horizon's month) and the tail (after it)."""

    from crypto_trade.tournament.v9.funding import DEFAULT_INTERVAL_HOURS

    def counts(values: pd.Series) -> dict[str, int]:
        return {str(k): int(v) for k, v in values.value_counts().sort_index().items()}

    rest = funding[funding["source"] == "rest"]
    if horizon is None:
        in_tail = pd.Series(True, index=rest.index)
    else:
        in_tail = rest["hour"] >= utc(f"{horizon}-01") + pd.offsets.MonthBegin(1)
    holes, tail = rest[~in_tail], rest[in_tail]
    long = funding[funding["interval_hours"] > DEFAULT_INTERVAL_HOURS]
    unmarked = funding[funding["mark_price"].isna()]
    return {
        "symbols": {
            "requested": len(set(symbols)),
            "with_events": int(funding["symbol"].nunique()),
            "without_events": sorted(set(symbols) - set(funding["symbol"])),
        },
        "rows": {"funding": len(funding), "by_source": counts(funding["source"])},
        "first_funding_time": iso(funding["funding_time"].min()),
        "last_funding_time": iso(funding["funding_time"].max()),
        "mark_price": {"nan": len(unmarked), "nan_by_symbol": counts(unmarked["symbol"])},
        "interval_hours": {
            str(float(k)): int(v)
            for k, v in funding["interval_hours"].value_counts().sort_index().items()
        },
        "long_intervals": [
            {
                "symbol": str(row.symbol),
                "funding_time": iso(row.funding_time),
                "interval_hours": float(row.interval_hours),
            }
            for row in long.itertuples(index=False)
        ],
        "rest_holes": {
            str(symbol): {
                "events": len(group),
                "first": iso(group["funding_time"].min()),
                "last": iso(group["funding_time"].max()),
            }
            for symbol, group in holes.groupby("symbol", sort=True)
        },
        "rest_tail": {
            "events": len(tail),
            "symbols": int(tail["symbol"].nunique()),
            "first": iso(tail["funding_time"].min()),
            "last": iso(tail["funding_time"].max()),
        },
    }


# --- lifecycle (Task 7) -------------------------------------------------------------------------


def add_lifecycle_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--identity-reviews", type=Path)
    parser.add_argument("--identity-review-approval", type=Path)
    parser.add_argument(
        "--canonical",
        default=str(CANONICAL),
        help="reads bars_1h.parquet here, writes the lifecycle tables here (default %(default)s)",
    )
    parser.add_argument("--raw", default=str(RAW), help="the raw store (default %(default)s)")
    parser.add_argument(
        "--notices", default=str(RAW / "notices" / "parsed.parquet"), help="default %(default)s"
    )
    parser.add_argument(
        "--adjudications",
        default=str(REPO / "tournament" / "top40-v9" / "lifecycle-adjudications.json"),
        help="default %(default)s",
    )
    parser.add_argument(
        "--exchange-info",
        action="append",
        help="exchangeInfo JSON, newest first (repeatable); default: every copy stored under "
        "<raw>/exchange_info, newest first",
    )
    parser.add_argument(
        "--fetch-exchange-info",
        action="store_true",
        help="first store one fresh exchangeInfo from the proxy under <raw>/exchange_info",
    )
    parser.add_argument(
        "--archive-symbols",
        help="the archive symbol listing; default: the newest under <raw>/exchange_info",
    )
    parser.add_argument(
        "--fetch-archive-symbols",
        action="store_true",
        help="first list the USD-M kline symbols of data.binance.vision into <raw>/exchange_info",
    )
    parser.add_argument(
        "--pool",
        default=str(RAW / "candidates.json"),
        help="the symbols whose terminations must reconcile (default %(default)s: the top-80 "
        "candidates, a superset of every weekly top-60 pool)",
    )
    parser.add_argument(
        "--no-check-clip",
        action="store_true",
        help="do not try the settlement intervals on the bars with bars.clip",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_lifecycle.log")


def cmd_lifecycle(args: argparse.Namespace) -> int:
    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_lifecycle.log"
    log = Log(path, "top40v9-lifecycle")
    try:
        return lifecycle_command(
            raw=Path(args.raw),
            canonical=Path(args.canonical),
            notices=Path(args.notices),
            adjudications=Path(args.adjudications),
            exchange_info=[Path(item) for item in args.exchange_info or ()],
            identity_reviews=args.identity_reviews,
            identity_review_approval=args.identity_review_approval,
            fetch_fresh_exchange_info=args.fetch_exchange_info,
            archive_symbols=Path(args.archive_symbols) if args.archive_symbols else None,
            fetch_fresh_archive_symbols=args.fetch_archive_symbols,
            pool=Path(args.pool),
            check_clip=not args.no_check_clip,
            log=log,
        )
    finally:
        log.close()


# --- lives (Task 7, rulings R-RELISTED-LIVES, R-LIFE-NAMES) ---------------------------------------


def add_lives_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--canonical",
        default=str(CANONICAL),
        help="the canonical tables and settlements.json, split in place (default %(default)s)",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_lives.log")


def cmd_lives(args: argparse.Namespace) -> int:
    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_lives.log"
    log = Log(path, "top40v9-lives")
    try:
        return lives_command(Path(args.canonical), log=log)
    finally:
        log.close()


# --- open interest (Task 10) ---------------------------------------------------------------------

# The parity check's default symbols: the five largest contracts.
OI_PARITY_SYMBOLS = "BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT"


def add_oi_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=str(RAW), help="the archive store (default %(default)s)")
    parser.add_argument("--out", default=str(CANONICAL), help="default %(default)s")
    parser.add_argument("--symbols-file", default=str(RAW / "candidates.json"))
    parser.add_argument(
        "--scope-canonical",
        help="bind full-history OI to this final canonical exposure surface (same as --out)",
    )
    parser.add_argument(
        "--scope-catalog", help="independent fresh metrics catalog including prior day"
    )
    parser.add_argument("--start", default=POLICY.windows.warmup_start, help="a whole UTC hour")
    parser.add_argument(
        "--end", help="exclusive, a whole UTC hour; default today 00:00 UTC (no archive is later)"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(8, os.cpu_count() or 1),
        help="processes reading archives, a symbol at a time (default %(default)s)",
    )
    parser.add_argument("--no-build", action="store_true", help="run only the API parity check")
    parser.add_argument("--no-parity", action="store_true", help="skip the API parity check")
    parser.add_argument(
        "--parity-symbols", default=OI_PARITY_SYMBOLS, help="comma-separated (default %(default)s)"
    )
    parser.add_argument("--parity-days", type=int, default=7, help="default %(default)s")
    parser.add_argument(
        "--parity-end",
        help="YYYY-MM-DD, exclusive; default today (UTC): the last archived complete days before "
        "it are compared, per symbol",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_oi.log")


def cmd_oi(args: argparse.Namespace) -> int:
    """``open_interest_1h.parquet`` and ``open_interest_report.json`` from the daily metrics
    archives; then the API parity check, ``open_interest_parity.parquet`` (the differing 5-minute
    rows) and ``open_interest_parity.json``. Exit 0 when built and the parity passed; 3 when the
    listing names archives of the window that the store lacks, or the parity found a difference or
    lacked coverage (a requested symbol not compared over exactly ``--parity-days`` days; the files
    are still written); 2 when the metrics archives are being fetched (nothing is built) or the
    proxy is unavailable (no parity is written)."""

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_oi.log"
    log = Log(path, "top40v9-oi")
    try:
        return _oi(args, log)
    finally:
        log.close()


def _oi(args: argparse.Namespace, log: Log) -> int:
    # Imported here, so that this subcommand stays one block of a file other tasks extend.
    from crypto_trade.tournament.v9.open_interest import KIND

    root = Path(args.root)
    store = ArchiveStore(root, log=log)
    today = pd.Timestamp.now(tz="UTC").floor("D")
    status = 0
    if not args.no_build:
        if store.is_busy(KIND):
            log(f"another process is writing {KIND} under {root}; not building")
            return 2
        status = _oi_build(args, log, store, today)
    if not args.no_parity:
        checked = _oi_parity(args, log, store, today)
        status = 2 if checked == 2 else max(status, checked)
    return status


def _oi_build(args: argparse.Namespace, log: Log, store: ArchiveStore, today: pd.Timestamp) -> int:
    from crypto_trade.tournament.v9.open_interest import (
        KIND,
        SLOT,
        assemble_open_interest,
        listing_census,
    )

    root, out = Path(args.root), Path(args.out)
    symbols = load_symbols(Path(args.symbols_file))
    start = utc(args.start)
    end = utc(args.end) if args.end else today
    oi_plan = acquisition = None
    if getattr(args, "scope_canonical", None):
        from crypto_trade.tournament.v9.oi_scope import acquisition_identity, plan_scope

        scope_root = Path(args.scope_canonical)
        if scope_root.resolve() != out.resolve() or not args.scope_catalog:
            raise ValueError(
                "OI scope must bind the output canonical root and an explicit fresh catalog"
            )
        oi_plan, keys = plan_scope(
            scope_root, Path(args.scope_catalog), start=start, end=end, symbols=symbols
        )
        acquisition = acquisition_identity(store, keys)
    log(f"oi: {len(symbols)} symbols from {args.symbols_file}, [{start}, {end}), store {root}")
    build = assemble_open_interest(
        store, symbols, start=start, end=end, workers=args.workers, log=log
    )
    frame = build.frame
    listing_path = root / KIND / "listing.json"
    listing = None
    if listing_path.exists():
        census = listing_census(
            json.loads(listing_path.read_text(encoding="utf-8")),
            store,
            symbols,
            start=start,
            end=end,
        )
        missing = census["not_stored"]
        listing = {
            "path": str(listing_path.resolve()),
            "sha256": sha256_file(listing_path),
            "listed_in_window": census["listed_in_window"],
            "not_stored_count": len(missing),
            "not_stored": missing[:1000],
            "symbols_not_listed": census["symbols_not_listed"],
        }
        log(
            f"oi: the listing holds {census['listed_in_window']} archives of the window's days; "
            f"{len(missing)} are not stored" + (f", first {missing[0]}" if missing else "")
        )
    full = int(pd.Timedelta(hours=1) // SLOT)
    n_obs = frame["n_obs"]
    grouped = frame.groupby("symbol", sort=True)
    coverage = {
        str(symbol): {
            "first_hour": iso(group["hour"].iat[0]),
            "last_hour": iso(group["hour"].iat[-1]),
            "buckets": len(group),
            "blank": int((group["n_obs"] == 0).sum()),
            "archives": build.by_symbol[str(symbol)]["archives"],
        }
        for symbol, group in grouped
    }
    outputs = {"open_interest_1h.parquet": write_parquet(frame, out / "open_interest_1h.parquet")}
    if oi_plan is not None:
        from crypto_trade.tournament.v9.oi_scope import write_coverage

        write_coverage(
            out, oi_plan, acquisition, store, frame, symbols_file=Path(args.symbols_file)
        )
    report = {
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "store": str(root.resolve()),
        "symbols_file": str(Path(args.symbols_file).resolve()),
        "lag_minutes": POLICY.lifecycle.oi_available_lag_minutes,
        "archives": {"read": build.archives},
        "rows": {
            "open_interest_1h": len(frame),
            "blank": int((n_obs == 0).sum()),
            "partial": int(((n_obs > 0) & (n_obs < full)).sum()),
            "full": int((n_obs == full).sum()),
        },
        "n_obs": {str(k): int(v) for k, v in n_obs.value_counts().sort_index().items()},
        "dedup": build.counts,
        "files": build.files,
        "period_end_days": build.period_end_days,
        "symbols": {
            "requested": len(set(symbols)),
            "with_buckets": len(coverage),
            "without_buckets": sorted(set(symbols) - set(coverage)),
        },
        "coverage": coverage,
        "listing": listing,
        "outputs": outputs,
    }
    write_json(out / "open_interest_report.json", report)
    log(
        f"wrote {out / 'open_interest_1h.parquet'}: {len(frame)} buckets of {len(coverage)} "
        f"symbols ({report['rows']['blank']} blank, {report['rows']['partial']} partial); "
        f"{build.files['period_end']} archives stamp period ends, on "
        f"{len(build.period_end_days)} symbols"
    )
    if listing is not None and listing["not_stored_count"]:
        log(f"OI: {listing['not_stored_count']} listed archives are not stored; exit 3")
        return 3
    return 0


def _oi_parity(args: argparse.Namespace, log: Log, store: ArchiveStore, today: pd.Timestamp) -> int:
    from crypto_trade.tournament.v9.open_interest import api_parity_check

    out = Path(args.out)
    symbols = [symbol.strip() for symbol in args.parity_symbols.split(",") if symbol.strip()]
    end = utc(args.parity_end) if args.parity_end else today
    proxy = ProxyClient()  # one client for the whole check
    try:
        check = api_parity_check(store, proxy, symbols, days=args.parity_days, end=end, log=log)
    except ProxyUnavailableError as error:
        log(f"parity not checked: {type(error).__name__}: {error}")
        return 2
    finally:
        proxy.close()
    outputs = {
        "open_interest_parity.parquet": write_parquet(
            check.differences, out / "open_interest_parity.parquet"
        )
    }
    receipt = {
        "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        **check.receipt,
        "outputs": outputs,
    }
    write_json(out / "open_interest_parity.json", receipt)
    for row in check.differences.head(40).itertuples(index=False):
        log(
            f"  {row.symbol:14s} {row.create_time} {row.issue:18s} api {row.api_oi!r} / "
            f"{row.api_oi_value!r}, archive {row.archive_oi!r} / {row.archive_oi_value!r}"
        )
    coverage = check.receipt["coverage"]
    log(
        f"PARITY: {'pass' if check.passed else 'FAIL'}: {check.receipt['compared_symbols']} of "
        f"{len(set(symbols))} symbols compared over {coverage['required_days']} days "
        f"(coverage {'complete' if coverage['complete'] else 'INCOMPLETE'}: skipped "
        f"{coverage['skipped']}, short {coverage['short']}), {check.receipt['differences']} "
        f"differing 5-minute rows, {check.receipt['bucket_differences']} differing buckets"
    )
    return 0 if check.passed else 3


# --- universe (Task 8) ---------------------------------------------------------------------------


def add_universe_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--canonical",
        default=str(CANONICAL),
        help="reads bars_1h, contracts, notices and settlements here, after `lives`; writes "
        "membership.parquet, membership_v6_diff.parquet and universe_report.json here "
        "(default %(default)s)",
    )
    parser.add_argument(
        "--start",
        default=POLICY.windows.first_monday,
        help="the first Monday (default %(default)s)",
    )
    parser.add_argument(
        "--end", help="exclusive; default: through the last Monday whose previous day the bars hold"
    )
    parser.add_argument(
        "--candidates",
        default=str(RAW / "candidates.json"),
        help="every member's ticker must be one of these (Task 3; default %(default)s)",
    )
    parser.add_argument(
        "--v6",
        action="append",
        help="V6 membership parquet to diff against (repeatable; a later file's weeks replace an "
        f"earlier's); default {V6_SNAPSHOT / 'membership.parquet'} then the forward-v6 one",
    )
    parser.add_argument("--no-v6", action="store_true", help="skip the V6 diff")
    parser.add_argument("--log", help="default logs/top40v9_build_universe.log")


def cmd_universe(args: argparse.Namespace) -> int:
    """``membership.parquet``: the seasoned weekly Top-40 of every Monday (ruling R-RELISTED-LIVES:
    run after ``lives``). Exit 0 when the full build equals the incremental build at every Monday
    and every member's ticker is a candidate; 3 otherwise, with no ``membership.parquet``; 2, with
    no table written, when an input is missing, the contracts table lacks a symbol of the bars, the
    incremental check refuses its inputs, or a symbol's bars span a settlement and the relisting
    after it (the ``lives`` split is missing). The incremental check gives each Monday's append only
    the notices announced before it.

    Every run first removes the earlier outputs (``UNIVERSE_OUTPUTS``), so none outlives a run that
    replaces it, whatever its exit; ``universe_report.json`` records every run, the removed outputs
    included (an exit 2 records its reason and writes no table)."""

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_universe.log"
    log = Log(path, "top40v9-universe")
    try:
        return _universe(args, log)
    finally:
        log.close()


UNIVERSE_OUTPUTS = (
    "membership.parquet",
    "membership_v6_diff.parquet",
    "universe_incremental_diff.parquet",
    "universe_report.json",
    "unobserved_trade_data.membership.json",
)


def _universe(args: argparse.Namespace, log: Log) -> int:
    # Imported here, so that this subcommand stays one block of a file other tasks extend.
    import dataclasses

    from crypto_trade.tournament.v9.lifecycle import (
        life_ticker,
        notices_from_frame,
        read_settlements,
    )
    from crypto_trade.tournament.v9.universe import (
        SeasonedUniverseError,
        covered_mondays,
        diff_vs_v6,
        exclusions_for,
        exclusions_known_at,
        incremental_equals_full,
        membership_shape,
        seasoned_membership,
    )

    canonical = Path(args.canonical)
    names = ("bars_1h.parquet", "contracts.parquet", "notices.parquet", "settlements.json")
    inputs = {name: canonical / name for name in names}
    candidates_path = Path(args.candidates)
    # No earlier output outlives this run, whatever its exit (a stale membership never reads as
    # current); the report records what was removed.
    removed = [name for name in UNIVERSE_OUTPUTS if (canonical / name).exists()]
    for name in removed:
        (canonical / name).unlink()
        log(f"removed the earlier {canonical / name}")

    def refuse(reason: str) -> int:
        log(f"not built: {reason}")
        if canonical.is_dir():
            sources = [*inputs.items(), ("candidates", candidates_path)]
            report = {
                "status": 2,
                "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "error": reason,
                "inputs": {
                    name: {
                        "path": str(path.resolve()),
                        "sha256": sha256_file(path) if path.is_file() else None,
                    }
                    for name, path in sources
                },
                "removed_stale_outputs": removed,
                "outputs": {},
            }
            write_json(canonical / "universe_report.json", report)
            log(f"wrote {canonical / 'universe_report.json'}; exit 2")
        return 2

    missing = [str(path) for path in [*inputs.values(), candidates_path] if not path.exists()]
    if missing:
        return refuse(f"{', '.join(missing)} missing; run bars, lifecycle and lives first")
    bars = validate_frame("bars_1h", pd.read_parquet(inputs["bars_1h.parquet"]))
    bars_8h = aggregate_8h(bars)
    contracts = validate_frame("contracts", pd.read_parquet(inputs["contracts.parquet"]))
    notice_frame = pd.read_parquet(inputs["notices.parquet"])
    notices = notices_from_frame(notice_frame)
    from crypto_trade.tournament.v9.unobserved import (
        MEMBERSHIP_NAME,
        load_canonical,
        membership_proof,
    )

    try:
        unknown = load_canonical(canonical, bars, notice_frame)
    except (ValueError, OSError) as error:
        return refuse(str(error))
    unknown_args = {} if unknown is None else {"unobserved": unknown}
    # A relisted ticker's lives must be separate symbols (rulings R-RELISTED-LIVES, R-LIFE-NAMES):
    # no symbol's bars may span a settlement that the ticker resumed after. The life names are
    # never read here; lifecycle.life_ticker groups the symbols of one ticker, whatever the scheme.
    relistings: dict[str, set[tuple[pd.Timestamp, pd.Timestamp]]] = {}
    for key, spans in read_settlements(inputs["settlements.json"]).items():
        gaps = {(settled, resumed) for settled, resumed in spans if resumed is not None}
        relistings.setdefault(life_ticker(key), set()).update(gaps)
    extent = bars_8h.groupby(bars_8h["symbol"].astype(str), sort=True)["open_time"].agg(
        ["min", "max"]
    )
    lives: dict[str, list[str]] = {}
    for symbol in extent.index:
        lives.setdefault(life_ticker(symbol), []).append(symbol)
    unsplit = sorted(
        symbol
        for symbol, first, last in extent.itertuples()
        if any(
            first < settled and last >= resumed
            for settled, resumed in relistings.get(life_ticker(symbol), ())
        )
    )
    if unsplit:
        return refuse(
            f"the bars of {unsplit} span a settlement and the relisting after it; "
            "run `lives` first (ruling R-RELISTED-LIVES)"
        )
    start = utc(args.start)
    weeks = covered_mondays(bars_8h, start)
    if args.end:
        weeks = weeks[weeks < utc(args.end)]
    rule = POLICY.universe
    exclusions = exclusions_for(contracts, notices)
    log(
        f"universe: {len(bars_8h)} 8h buckets of {bars_8h['symbol'].nunique()} symbols, "
        f"{len(contracts)} contracts ({int((~contracts['eligible']).sum())} ineligible), "
        f"{len(notices)} notices; {len(weeks)} Mondays "
        + (f"{weeks[0].date()} .. {weeks[-1].date()}" if len(weeks) else "(none)")
    )
    try:
        unknown_pool_proof = membership_proof(canonical, unknown, contracts, weeks, rule)
        membership = seasoned_membership(
            bars_8h, contracts, weeks, rule=rule, exclusions=exclusions, **unknown_args
        )
    except (SeasonedUniverseError, ValueError, OSError) as error:
        return refuse(str(error))
    shape = membership_shape(membership, weeks, size=rule.size)
    log(
        f"membership: {len(membership)} rows; {shape['full_weeks']} full weeks, "
        f"{shape['short_weeks']} short ({shape['empty_weeks']} empty), first members "
        f"{shape['first_week_with_members']}, first full week {shape['first_full_week']}"
    )
    # Ineligible contracts never enter the pool (ruling R-UNIVERSE-ELIGIBLE-FIRST); what the
    # exclusions still remove, after persistence, are the delistings pending at each Monday.
    ineligible = sorted(contracts.loc[~contracts["eligible"], "symbol"].astype(str))
    log(f"ineligible, kept out of the pool: {len(ineligible)} {ineligible}")
    unexcluded = seasoned_membership(
        bars_8h, contracts, weeks, rule=rule, exclusions=lambda t: frozenset(), **unknown_args
    )
    pending = unexcluded.merge(membership, on=["week", "symbol"], how="left", indicator=True)
    pending = pending[pending["_merge"] == "left_only"]
    for row in pending.itertuples(index=False):
        log(
            f"pending delisting at {row.week.date()}: {row.symbol} (would have ranked {row.rank_x})"
        )

    log(
        f"incremental check: rebuilding each of {len(weeks)} Mondays from its own history and the "
        "notices announced before it"
    )
    try:
        differences = incremental_equals_full(
            bars_8h,
            contracts,
            weeks,
            rule=rule,
            exclusions=exclusions,
            exclusions_as_of=exclusions_known_at(contracts, notices),
        )
    except SeasonedUniverseError as error:
        return refuse(f"the incremental check refused its inputs: {error}")
    log(f"incremental check: {len(differences)} rows differ from the full build")
    for row in differences.head(20).itertuples(index=False):
        log(
            f"  {row.week.date()} rank {row.rank}: full {row.symbol_full} "
            f"{row.median_quote_volume_full}, incremental {row.symbol_incremental} "
            f"{row.median_quote_volume_incremental}"
        )

    tickers = {str(symbol): life_ticker(str(symbol)) for symbol in membership["symbol"].unique()}
    candidates = set(load_symbols(candidates_path))
    outside = sorted(symbol for symbol, ticker in tickers.items() if ticker not in candidates)
    log(
        f"candidates: {len(tickers)} member symbols over {len(set(tickers.values()))} tickers, "
        f"{len(outside)} outside {candidates_path}" + (f": {outside}" if outside else "")
    )

    outputs: dict[str, Any] = {}
    v6_receipt: dict[str, Any] | None = None
    if not args.no_v6:
        sources = (
            [Path(item) for item in args.v6]
            if args.v6
            else [
                V6_SNAPSHOT / "membership.parquet",
                V6_SNAPSHOT.parent / "forward-v6" / "membership.parquet",
            ]
        )
        present = [path for path in sources if path.exists()]
        if present:
            frames = [pd.read_parquet(path) for path in present]
            v6 = frames[0]
            for later in frames[1:]:
                replaced = v6["reconstitution_time"].isin(set(later["reconstitution_time"]))
                v6 = pd.concat([v6[~replaced], later], ignore_index=True)
            aliases = {symbol: ticker for symbol, ticker in tickers.items() if symbol != ticker}
            v6_diff = diff_vs_v6(membership, v6, aliases=aliases)
            outputs["membership_v6_diff.parquet"] = write_parquet(
                v6_diff, canonical / "membership_v6_diff.parquet"
            )
            v6_receipt = universe_v6_summary(v6_diff, membership, v6, aliases, present)
            log(
                f"V6 diff: {v6_receipt['weeks_compared']} weeks compared, "
                f"{v6_receipt['weeks_with_the_same_members']} with the same members; "
                f"rows by issue {v6_receipt['rows_by_issue']}"
            )
        else:
            log(f"V6 diff skipped: none of {[str(path) for path in sources]} exists")

    status = 0 if differences.empty and not outside else 3
    target = canonical / "membership.parquet"
    if status == 0:
        outputs["membership.parquet"] = write_parquet(membership, target)
        log(f"wrote {target}")
        if unknown_pool_proof is not None:
            write_json(canonical / MEMBERSHIP_NAME, unknown_pool_proof)
            outputs[MEMBERSHIP_NAME] = {"sha256": sha256_file(canonical / MEMBERSHIP_NAME)}
    else:
        outputs["universe_incremental_diff.parquet"] = write_parquet(
            differences, canonical / "universe_incremental_diff.parquet"
        )
        log(f"NOT written: {target} (exit 3)")
    report = {
        "status": status,
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "rule": dataclasses.asdict(rule),
        "inputs": {
            name: {"path": str(path.resolve()), "sha256": sha256_file(path)}
            for name, path in [*inputs.items(), ("candidates", candidates_path)]
        },
        "weeks": {
            "first": iso(weeks[0]) if len(weeks) else None,
            "last": iso(weeks[-1]) if len(weeks) else None,
            "count": len(weeks),
        },
        "shape": shape,
        "rows": len(membership),
        "symbols": int(membership["symbol"].nunique()),
        "ineligible_contracts": ineligible,
        "excluded_members": {
            "pending_delisting": [
                {"week": iso(row.week), "symbol": str(row.symbol), "rank": int(row.rank_x)}
                for row in pending.itertuples(index=False)
            ],
        },
        "incremental": {
            "weeks": len(weeks),
            "differing_rows": len(differences),
            "first": [
                {
                    "week": iso(row.week),
                    "rank": int(row.rank),
                    "full": None if pd.isna(row.symbol_full) else str(row.symbol_full),
                    "incremental": None
                    if pd.isna(row.symbol_incremental)
                    else str(row.symbol_incremental),
                }
                for row in differences.head(20).itertuples(index=False)
            ],
        },
        "candidates": {
            "path": str(candidates_path.resolve()),
            "symbols": len(candidates),
            "member_symbols": len(tickers),
            "outside": outside,
        },
        "lives": {ticker: names for ticker, names in lives.items() if len(names) > 1},
        "v6": v6_receipt,
        "removed_stale_outputs": removed,
        "outputs": outputs,
    }
    write_json(canonical / "universe_report.json", report)
    log(f"wrote {canonical / 'universe_report.json'}; exit {status}")
    return status


def universe_v6_summary(
    diff: pd.DataFrame,
    membership: pd.DataFrame,
    v6: pd.DataFrame,
    aliases: Mapping[str, str],
    sources: list[Path],
) -> dict[str, Any]:
    """The report's view of the V6 diff: the weeks both memberships cover, how many have the same
    members, the rows by issue, and each week's one-sided members (our symbol, V6's ticker)."""

    ours = set(membership["week"])
    theirs = set(pd.to_datetime(v6["reconstitution_time"], utc=True))
    if not ours or not theirs:
        span: list[Any] = [None, None]
        compared: set[Any] = set()
    else:
        lo, hi = max(min(ours), min(theirs)), min(max(ours), max(theirs))
        span = [iso(lo), iso(hi)]
        compared = {week for week in ours | theirs if lo <= week <= hi}
    one_sided = diff[diff["issue"].isin(["only_ours", "only_v6"])]
    by_week: dict[str, dict[str, list[str]]] = {}
    for week, group in one_sided.groupby("week", sort=True):
        by_week[str(iso(week))] = {
            "only_ours": sorted(
                str(name) for name in group.loc[group["issue"] == "only_ours", "our_symbol"]
            ),
            "only_v6": sorted(
                str(name) for name in group.loc[group["issue"] == "only_v6", "symbol"]
            ),
        }
    return {
        "sources": [{"path": str(path), "sha256": sha256_file(path)} for path in sources],
        "aliases": dict(sorted(aliases.items())),
        "span": span,
        "weeks_compared": len(compared),
        "weeks_with_the_same_members": len(compared) - len(by_week),
        "rows_by_issue": {
            str(issue): int(count)
            for issue, count in diff["issue"].value_counts().sort_index().items()
        },
        "one_sided": by_week,
    }


# --- events (Task 11) ----------------------------------------------------------------------------


def add_events_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--raw", default=str(RAW), help="the archive store (default %(default)s)")
    parser.add_argument(
        "--canonical",
        default=str(CANONICAL),
        help="reads notices.parquet and membership.parquet, after `lives` and `universe`; writes "
        "klines_1m_events.parquet, exits.parquet and events_1m_report.json here "
        "(default %(default)s)",
    )
    parser.add_argument(
        "--recent-weeks",
        type=int,
        help="Mondays back, the one at or before a notice included, whose members get a window "
        "(default: POLICY.lifecycle.event_recent_weeks, 5)",
    )
    parser.add_argument("--no-rest", action="store_true", help="never ask the proxy")
    parser.add_argument("--log", help="default logs/top40v9_build_events.log")


def cmd_events(args: argparse.Namespace) -> int:
    """``klines_1m_events.parquet`` and ``exits.parquet``: the 1m windows around the delisting
    notices of recent members, and each notice's exit quote. Exit 0, or 4 when a window lacks
    minutes before its notice's settlement (written, for review); 2 when an input is missing, the
    store is busy, the proxy is unavailable, or a failed archive day cannot be read from REST
    either; 3 when the proxy rejects a request or an input is not canonical. On 2 and 3 no table is
    written, the earlier outputs are removed and ``events_1m_report.json`` records the refusal. See
    ``events_1m.events_command``."""

    # Imported here, so that this subcommand stays one block of a file other tasks extend.
    from crypto_trade.tournament.v9.events_1m import RECENT_WEEKS, events_command

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_events.log"
    log = Log(path, "top40v9-events")
    try:
        return events_command(
            raw=Path(args.raw),
            canonical=Path(args.canonical),
            rest=not args.no_rest,
            recent_weeks=RECENT_WEEKS if args.recent_weeks is None else args.recent_weeks,
            log=log,
        )
    finally:
        log.close()


# --- snapshot, mount, kit (Task 37: the generation, the IS mount, the team kit) -----------------

GENERATIONS = REPO / "data" / "top40v9" / "gen"
MOUNTS = REPO / "data" / "top40v9" / "mounts"


def _frozen_summary(root: Path, manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": manifest["id"],
        "kind": manifest["kind"],
        "path": str(root),
        "start": manifest["start"],
        "end": manifest["end"],
        "cut": manifest["cut"],
        "shape": manifest["shape"],
        "policy_sha256": manifest["policy_sha256"],
        "bytes": sum(path.stat().st_size for path in root.rglob("*") if path.is_file()),
    }


def _table_max(path: Path, column: str) -> pd.Timestamp | None:
    import pyarrow.parquet as pq

    values = pq.read_table(path, columns=[column], use_threads=False)[column].to_pandas()
    return None if values.empty else pd.Timestamp(values.max())


def snapshot_coverage(canonical: Path, end: pd.Timestamp) -> list[str]:
    """Why the canonical tables do not cover every hour before ``end`` (empty when they do): the
    1h bars and the OI buckets must reach ``end - 1h``, funding must have an event within
    ``POLICY.live.funding_halt_hours`` of ``end`` (its longest regular interval), and the
    membership must hold the week before ``end``. A generation never ends past its data."""

    from crypto_trade.tournament.v9.snapshot import CANONICAL_INPUTS

    problems = [
        f"the canonical input {name}.parquet is missing from {canonical}"
        for name in CANONICAL_INPUTS
        if not (canonical / f"{name}.parquet").is_file()
    ]
    if problems:
        return problems
    hour = pd.Timedelta(hours=1)
    checks = (
        ("bars_1h", "open_time", end - hour),
        ("open_interest_1h", "hour", end - hour),
        ("funding", "funding_time", end - pd.Timedelta(hours=POLICY.live.funding_halt_hours)),
    )
    for name, column, needed in checks:
        last = _table_max(canonical / f"{name}.parquet", column)
        if last is None or last < needed:
            problems.append(f"{name} ends at {last}, before {needed}: it does not cover {end}")
    weeks = pd.read_parquet(canonical / "membership.parquet", columns=["week"])["week"]
    if not (weeks == end - pd.Timedelta(weeks=1)).any():
        problems.append(f"the membership has no week {end - pd.Timedelta(weeks=1)}")
    return problems


def add_snapshot_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--canonical", default=str(CANONICAL), help="the canonical tables (default %(default)s)"
    )
    parser.add_argument("--out", default=str(GENERATIONS), help="default %(default)s")
    parser.add_argument(
        "--end",
        required=True,
        help="the generation's end, exclusive: a Monday 00:00 UTC the canonical tables cover",
    )
    parser.add_argument(
        "--start", help="the grid's first hour (default POLICY.windows.warmup_start)"
    )
    parser.add_argument("--log", help="default logs/top40v9_build_snapshot.log")


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Freeze the canonical tables through ``--end`` into ``<out>/<generation id>``
    (``snapshot.build_generation``) and verify it. The id is the sha256 of the manifest, which
    names the policy in force: the same inputs under another policy are another generation, in
    another directory, and an existing generation is never overwritten (an identical one is
    verified and kept). Exit 0 built and verified; 2 refused before anything is written (``--end``
    not a Monday 00:00 UTC, an input missing, or tables that do not cover ``--end``); 3 the
    builder refused the tables (``GenerationError``: its cross-checks)."""

    from crypto_trade.tournament.v9.snapshot import build_generation, verify_generation
    from crypto_trade.tournament.v9.store import GenerationError

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_snapshot.log"
    log = Log(path, "top40v9-snapshot")
    try:
        canonical, out = Path(args.canonical), Path(args.out)
        try:
            end = utc(args.end)
            start = None if args.start is None else utc(args.start)
        except (TypeError, ValueError) as error:
            log(f"REFUSED: {error}")
            return 2
        if end != end.normalize() or end.weekday() != 0:
            log(f"REFUSED: --end {end} is not a Monday 00:00 UTC")
            return 2
        problems = snapshot_coverage(canonical, end)
        if problems:
            for problem in problems:
                log(f"REFUSED: {problem}")
            return 2
        log(f"freezing {canonical} through {end} into {out}")
        try:
            generation_id = build_generation(canonical, out, end=end, start=start)
            manifest = verify_generation(out / generation_id)
        except (GenerationError, ValueError, TypeError) as error:
            log(f"REFUSED by the builder: {error}")
            return 3
        log(f"generation {json.dumps(_frozen_summary(out / generation_id, manifest))}")
        args.generation_built = (out / generation_id).resolve()
        return 0
    finally:
        log.close()


def add_mount_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--generation", required=True, help="the generation, data/top40v9/gen/<generation id>"
    )
    parser.add_argument("--out", default=str(MOUNTS), help="default %(default)s")
    parser.add_argument(
        "--cut",
        default=POLICY.windows.holdout_start,
        help="the IS mount's cut, a whole UTC hour (default the holdout start %(default)s)",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_mount.log")


def cmd_mount(args: argparse.Namespace) -> int:
    """Cut the IS mount ``<out>/is-<mount id>`` from a generation (``snapshot.build_is_mount``)
    and verify it. Exit 0 built and verified; 2 refused before anything is written: the generation
    does not verify (every file re-hashed, the id anchored to its directory name), is not a
    generation, or was built under another policy than the one in force (rebuild it first: a
    mount and its generation name one policy), or the cut is not a whole UTC hour; 3 the builder
    refused (the cut outside the generation)."""

    from crypto_trade.tournament.v9.policy import policy_sha256
    from crypto_trade.tournament.v9.snapshot import build_is_mount, verify_generation
    from crypto_trade.tournament.v9.store import GenerationError

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_mount.log"
    log = Log(path, "top40v9-mount")
    try:
        generation, out = Path(args.generation), Path(args.out)
        try:
            manifest = verify_generation(generation)
        except (GenerationError, OSError, ValueError, KeyError, TypeError) as error:
            log(f"REFUSED: the generation {generation} does not verify: {error}")
            return 2
        if manifest.get("kind") != "generation":
            log(f"REFUSED: {generation} is a {manifest.get('kind')}, not a generation")
            return 2
        if manifest["policy_sha256"] != policy_sha256():
            log(
                f"REFUSED: {generation} was built under the policy {manifest['policy_sha256']}, "
                f"not the one in force {policy_sha256()}: rebuild the generation first"
            )
            return 2
        try:
            cut = utc(args.cut)
        except (TypeError, ValueError) as error:
            log(f"REFUSED: {error}")
            return 2
        if cut != cut.floor("h"):
            log(f"REFUSED: the cut {cut} is not a whole UTC hour")
            return 2
        log(f"cutting the IS mount of {generation.name} at {cut} into {out}")
        try:
            mount_id = build_is_mount(generation, out, cut=cut)
            mount = out / f"is-{mount_id}"
            mounted = verify_generation(mount)
        except (GenerationError, ValueError, TypeError) as error:
            log(f"REFUSED by the builder: {error}")
            return 3
        log(f"mount {json.dumps(_frozen_summary(mount, mounted))}")
        return 0
    finally:
        log.close()


def add_kit_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dest", required=True, help="where the kit goes: absent or empty")
    parser.add_argument(
        "--docs",
        help="the generated documents (default: the checkout's tournament/top40-v9/team-kit/docs)",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="TESTS AND REHEARSALS ONLY: ship the working tree's uncommitted sources; the "
        "manifest names every dirty file",
    )
    parser.add_argument("--log", help="default logs/top40v9_build_kit.log")


def cmd_kit(args: argparse.Namespace) -> int:
    """Materialise the team kit at ``--dest`` (``kit_build.materialise``: the kit's import closure
    and the SDK at the checkout's commit, the generated docs, ``bin/t9``, ``MANIFEST.json``) and
    verify it (``kit_build.verify_kit``). Exit 0 built and verified; 2 refused before anything
    is written (an occupied ``--dest``, missing docs, uncommitted sources without
    ``--allow-dirty``, a closure reaching an organizer module)."""

    from crypto_trade.tournament.v9 import kit_build

    path = Path(args.log) if args.log else LOG_DIR / "top40v9_build_kit.log"
    log = Log(path, "top40v9-kit")
    try:
        dest = Path(args.dest)
        try:
            built = kit_build.materialise(
                dest,
                docs=None if args.docs is None else Path(args.docs),
                allow_dirty=args.allow_dirty,
            )
            verified = kit_build.verify_kit(dest)
        except kit_build.KitBuildError as error:
            log(f"REFUSED: {error}")
            return 2
        manifest = json.loads((dest / kit_build.MANIFEST).read_text(encoding="utf-8"))
        summary = {
            "dest": str(dest),
            "kit_sha256": verified.kit_sha256,
            "files": len(built.files),
            "modules": len(built.modules),
            "source": "explicit_allowlist",
            "policy_sha256": manifest["policy"],
        }
        log(f"kit {json.dumps(summary, sort_keys=True)}")
        return 0
    finally:
        log.close()


# --- the registry ------------------------------------------------------------------------------

COMMANDS: dict[
    str,
    tuple[str, Callable[[argparse.ArgumentParser], None], Callable[[argparse.Namespace], int]],
] = {
    "bars": (
        "canonical 1h bars, gap audit, dead-feed clip and the V6 8h oracle (Task 6)",
        add_bars_arguments,
        cmd_bars,
    ),
    "oracle": (
        "re-run the V6 8h oracle on the canonical bars, against the allowlist (Task 6)",
        add_oracle_arguments,
        cmd_oracle,
    ),
    "funding": (
        "canonical funding events with mark prices, from archives and REST (Task 9)",
        add_funding_arguments,
        cmd_funding,
    ),
    "lifecycle": (
        "notices, contracts, terminations and the delisting reconciliation gate (Task 7)",
        add_lifecycle_arguments,
        cmd_lifecycle,
    ),
    "lives": (
        "give each life of a relisted ticker its own name in every canonical table (Task 7)",
        add_lives_arguments,
        cmd_lives,
    ),
    "oi": (
        "open interest: 5-minute metrics archives as 1h buckets, and the API parity check "
        "(Task 10)",
        add_oi_arguments,
        cmd_oi,
    ),
    "universe": (
        "the point-in-time weekly Top-40 membership and its full-versus-incremental check (Task 8)",
        add_universe_arguments,
        cmd_universe,
    ),
    "events": (
        "1m windows around delisting notices of recent members, and the exit quotes (Task 11)",
        add_events_arguments,
        cmd_events,
    ),
    "snapshot": (
        "freeze the canonical tables through a Monday into a generation (Tasks 12, 37)",
        add_snapshot_arguments,
        cmd_snapshot,
    ),
    "mount": (
        "cut a generation's IS mount, by default at the holdout start (Tasks 12, 37)",
        add_mount_arguments,
        cmd_mount,
    ),
    "kit": (
        "materialise and verify the team kit from the committed sources and docs (Tasks 22, 37)",
        add_kit_arguments,
        cmd_kit,
    ),
}


def pipeline_steps(plan: object, generation: Path | None) -> list[argparse.Namespace]:
    """Derive all artifact paths from parsed commands, never from caller claims."""
    from crypto_trade.tournament.v9 import build_chain

    expected_commands = (
        "bars",
        "lifecycle",
        "bars",
        "lifecycle",
        "funding",
        "lives",
        "universe",
        "events",
        "oi",
        "lives",
        "snapshot",
    )
    if not isinstance(plan, list) or len(plan) != len(build_chain.STAGES):
        raise ValueError("plan must specify every full-build stage")
    parsed = []
    for stage, command, step in zip(build_chain.STAGES, expected_commands, plan, strict=True):
        if (
            not isinstance(step, dict)
            or set(step) != {"stage", "argv"}
            or step["stage"] != stage
            or not isinstance(step["argv"], list)
            or not all(isinstance(a, str) for a in step["argv"])
            or not step["argv"]
            or step["argv"][0] != command
        ):
            raise ValueError(f"invalid full-build step {stage}; artifacts come from argv")
        try:
            part = build_parser().parse_args(step["argv"])
        except SystemExit as error:
            raise ValueError(f"invalid arguments for {stage}") from error
        part.stage = stage
        part.pipeline_argv = list(step["argv"])
        parsed.append(part)
    canonical = Path(parsed[0].out).resolve()
    raw = Path(parsed[0].root).resolve()
    if canonical == raw or canonical.is_relative_to(raw) or raw.is_relative_to(canonical):
        raise ValueError("canonical and raw roots must be separate")
    if canonical.exists() and (not canonical.is_dir() or any(canonical.iterdir())):
        raise ValueError("a complete build requires a fresh, empty canonical root")
    end = utc(parsed[-1].end)
    for part in parsed:
        actual = Path(part.out if part.command in ("bars", "funding", "oi") else part.canonical)
        if actual.resolve() != canonical:
            raise ValueError(f"{part.stage} points to a different canonical root")
        raw_arg = getattr(part, "root", getattr(part, "raw", None))
        if raw_arg is not None and Path(raw_arg).resolve() != raw:
            raise ValueError(f"{part.stage} points to a different raw root")
        if hasattr(part, "end") and (not part.end or utc(part.end) != end):
            raise ValueError(f"{part.stage} must use the snapshot's explicit end")
        if part.command in ("bars", "funding"):
            bootstrap = part.stage == "bars_raw"
            if part.no_settlements != bootstrap:
                raise ValueError("only the initial bars stage may omit settlements")
            if (
                part.settlements
                and Path(part.settlements).resolve() != canonical / "settlements.json"
            ):
                raise ValueError("settlements must come from this run's lifecycle stage")
        if part.command == "oi" and part.no_build:
            raise ValueError("open interest must actually build")
        if part.command == "lifecycle" and part.no_check_clip:
            raise ValueError("lifecycle clipping must be verified")
        if part.command == "bars" and not part.no_oracle and not part.oracle:
            raise ValueError("a pipeline oracle must name explicit --oracle inputs or --no-oracle")
        if part.command == "universe" and not part.no_v6 and not part.v6:
            raise ValueError("a pipeline comparison must name explicit --v6 inputs or --no-v6")
        part.pipeline_inputs = [raw, canonical]
        # Explicit auxiliary inputs are included even when they live outside the raw root.
        for name in (
            "symbols_file",
            "notices",
            "adjudications",
            "pool",
            "archive_symbols",
            "candidates",
            "explained",
            "identity_reviews",
            "identity_review_approval",
            "inactive_funding_review",
            "inactive_funding_approval",
        ):
            value = getattr(part, name, None)
            if value and not (name == "explained" and getattr(part, "no_oracle", False)):
                part.pipeline_inputs.append(Path(value).resolve())
        for name in ("exchange_info", "oracle", "v6"):
            values = getattr(part, name, None) or []
            if name == "oracle" and getattr(part, "no_oracle", False):
                continue
            if name == "v6" and getattr(part, "no_v6", False):
                continue
            part.pipeline_inputs.extend(Path(v).resolve() for v in values)
        if part.command == "lifecycle":
            from crypto_trade.tournament.v9.life_identity import input_paths

            part.pipeline_inputs.extend(
                input_paths(part.identity_reviews, part.identity_review_approval)
            )
        part.pipeline_outputs = [raw, canonical]
    if generation and Path(parsed[-1].out).resolve() != Path(generation).resolve().parent:
        raise ValueError("snapshot output root differs from the claimed generation")
    if generation and Path(generation).exists():
        raise ValueError("a complete build cannot restamp an existing generation")
    snapshot_root = Path(parsed[-1].out).resolve()
    if (
        snapshot_root == canonical
        or snapshot_root.is_relative_to(canonical)
        or snapshot_root.is_relative_to(raw)
    ):
        raise ValueError("snapshot output must be separate from the canonical and raw inputs")
    if snapshot_root.exists() and (not snapshot_root.is_dir() or any(snapshot_root.iterdir())):
        raise ValueError("a complete build requires a fresh snapshot output root")
    canonical.mkdir(parents=True, exist_ok=True)
    return parsed


def _receipt_parameter(value: object, *, location: str) -> object:
    """Copy typed paths into lexical JSON strings without changing handler arguments."""
    if isinstance(value, Path):
        return str(value)
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{location}: nonfinite receipt parameter")
        return value
    if type(value) is list:
        return [
            _receipt_parameter(item, location=f"{location}[{index}]")
            for index, item in enumerate(value)
        ]
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError(f"{location}: receipt dictionary keys must be strings")
        return {
            key: _receipt_parameter(item, location=f"{location}.{key}")
            for key, item in value.items()
        }
    raise ValueError(f"{location}: unsupported receipt parameter {type(value).__name__}")


def _pipeline_receipt_parameters(
    parsed: list[argparse.Namespace], plan_sha: str
) -> list[dict[str, Any]]:
    """Validate every receipt before any stage can mutate canonical data."""
    return [
        {
            "argv": list(part.pipeline_argv),
            "plan_sha256": plan_sha,
            "effective": _receipt_parameter(
                {
                    key: value
                    for key, value in vars(part).items()
                    if key != "handler" and not key.startswith("pipeline_")
                },
                location=part.stage,
            ),
        }
        for part in parsed
    ]


def cmd_pipeline(args: argparse.Namespace) -> int:
    """Execute a full build with artifact identities derived from the command arguments."""
    from crypto_trade.tournament.v9 import build_chain, provenance

    try:
        build_chain.check_loaded_script(_SCRIPT_AT_IMPORT)
        plan_bytes = args.plan.read_bytes()
        parsed = pipeline_steps(json.loads(plan_bytes), args.generation)
        plan_sha = hashlib.sha256(plan_bytes).hexdigest()
        parameters = _pipeline_receipt_parameters(parsed, plan_sha)
        chain = build_chain.BuildChain(args.receipt)

        def execute(part):
            status = part.handler(part)
            # The documented bootstrap writes a complete initial bars set before returning 4.
            if part.stage == "bars_raw" and status == 4:
                report = json.loads((Path(part.out) / "bars_report.json").read_text())
                if report.get("status") == "bootstrap":
                    status = 0
            if status == 0 and part.command == "snapshot":
                actual = getattr(part, "generation_built", None)
                if actual is None or (args.generation and actual != args.generation.resolve()):
                    raise ValueError("the executed snapshot built a different generation")
                part.pipeline_outputs.append(actual)
            return status

        for part, receipt_parameters in zip(parsed, parameters, strict=True):
            chain.run_stage(
                part.stage,
                part.pipeline_inputs,
                part.pipeline_outputs,
                lambda part=part: execute(part),
                parameters=receipt_parameters,
            )
        provenance.record_build(parsed[-1].generation_built, chain=args.receipt)
    except (OSError, ValueError, provenance.ProvenanceError) as error:
        print(f"REFUSED pipeline: {error}", file=sys.stderr)
        return 3
    print(f"Complete build recorded: {args.receipt}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("pipeline", help="execute a complete build with stage receipts")
    command.add_argument("--plan", required=True, type=Path)
    command.add_argument("--receipt", required=True, type=Path)
    command.add_argument(
        "--generation", type=Path, help="optional expected content-addressed generation path"
    )
    command.set_defaults(handler=cmd_pipeline)
    for name, (summary, add_arguments, handler) in COMMANDS.items():
        command = commands.add_parser(name, help=summary, description=summary)
        add_arguments(command)
        command.set_defaults(handler=handler)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler: Callable[[argparse.Namespace], int] = args.handler
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
