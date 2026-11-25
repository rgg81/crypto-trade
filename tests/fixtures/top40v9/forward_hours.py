"""Synthetic forward hours for Task 34's desk tests.

A paper desk reads a forward store (ruling R-FORWARD-STORE): a frozen generation copied once, then
extended hour by hour by the live append. Here the live append is replaced by a writer that copies
the rows of the *full* fixture generation (``tests/tournament/v9_fixtures.py``) into a forward store
seeded from the same fixture cut at ``cut``:

- ``base_generation(tmp, cut)``: the fixture generation built through ``cut`` (cached per cut);
- ``build_forward_store(root, full=..., base=..., through=...)``: the forward store, seeded from the
  base and appended through ``through`` in ``step_hours`` commits through ``forward_store``'s own
  writer (``prepare``, ``stage_rows``, ``replace_table``, ``commit``): bars and OI rows, funding,
  the membership of each Monday at ``Monday + 2 h`` (as the append writes it), new listings as new
  columns, and the synthetic ``ForwardNotice`` rows with their ``notices_available`` row once
  available.

So over ``[cut, through)`` the forward store answers exactly as the full generation does, but for
the forward notices -- which is what lets a test compare ticking on the forward store with a batch
``simulate`` on the frozen generation. A test may also write the detector's notices log
(``write_notices_log``) for the notices' ``observed_at``.
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import numpy as np
import pandas as pd
from tests.tournament.v9_fixtures import (
    fixture_facts,
    make_fixture_store,
    write_fixture_canonical,
)

from crypto_trade.tournament.v9 import sdk as sdk_package
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.broker import WorkerSpec, run_strategy
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP
from crypto_trade.tournament.v9.desk import forward_store
from crypto_trade.tournament.v9.desk import notices_log as log_file
from crypto_trade.tournament.v9.desk.forward_store import ForwardWriter, oi_rows_at
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import BAR_ARRAYS, OI_ARRAYS, CausalStore
from crypto_trade.tournament.v9.windows import mondays, utc

HOUR = pd.Timedelta(hours=1)
WATERMARK = pd.Timedelta(hours=2)
_CACHE: list[Path] = []


def _cache_root() -> Path:
    """This module's own build cache (one temporary directory per process)."""

    if not _CACHE:
        root = Path(tempfile.mkdtemp(prefix="t8-forward-fixture-"))
        _CACHE.append(root)
        atexit.register(_remove_tree, root)
    return _CACHE[0]


def _remove_tree(root: Path) -> None:
    for directory, _, _ in os.walk(root):
        os.chmod(directory, stat.S_IRWXU)
    shutil.rmtree(root, ignore_errors=True)


@dataclasses.dataclass(frozen=True)
class ForwardNotice:
    """A delisting notice the detector observed live: it joins the forward store's ``notices``
    and ``notices_available`` at the first append at or after ``available_at``."""

    notice_id: str
    symbol: str
    announced_at: pd.Timestamp
    observed_at: pd.Timestamp
    available_at: pd.Timestamp
    settlement_at: pd.Timestamp | None = None
    kind: str = "delist"


@dataclasses.dataclass(frozen=True)
class ForwardTermination:
    """A no-notice termination the live append detects after the termination gap (ruling
    R-FORWARD-TERMINATION): ``symbol`` trades no more after ``last_real_bar`` (its later bars,
    OI buckets and funding events are dropped), and the row joins the store's ``terminations`` --
    in the segment of the append at or after ``available_at``, with that ``available_time``.

    Every row goes through the real ``forward_store.check_segment`` (Task 35), which refuses a row
    available before ``last_real_bar + 1 h + termination_gap_days``. ``synthetic=True`` is a
    WAIVER for two engine tests only (``test_v8_desk_forward``'s ``KEPT_KNOWN`` and ``KEPT_LATE``):
    a termination executing in, or just after, a Monday rebalance hour whose book keeps the symbol.
    The real rules never reach that case -- a symbol with no bar for the gap is no Monday member,
    so no book can keep it -- so its row is known early, and the check is skipped for it alone; the
    tests defend the engine's fill rule around that hour."""

    symbol: str
    last_real_bar: pd.Timestamp
    available_at: pd.Timestamp
    synthetic: bool = False


@contextlib.contextmanager
def _terminations_segment(terminations: Sequence[ForwardTermination] = ()) -> Iterator[None]:
    """The writer's segment check: the real one for every ``terminations`` row but a
    ``synthetic`` one (the waiver above), which is checked for its columns only."""

    original = forward_store.check_segment
    waived = {(t.symbol, t.last_real_bar) for t in terminations if t.synthetic}

    def check(name: str, frame: pd.DataFrame) -> pd.DataFrame:
        if name != "terminations" or not waived:
            return original(name, frame)
        if list(frame.columns) != ["symbol", "last_real_bar", "available_time"]:
            raise ValueError(f"a terminations segment has the wrong columns {list(frame.columns)}")
        keys = list(zip(frame["symbol"], frame["last_real_bar"], strict=True))
        real = frame[[key not in waived for key in keys]]
        if not real.empty:
            original(name, real.reset_index(drop=True))
        return frame

    forward_store.check_segment = check
    try:
        yield
    finally:
        forward_store.check_segment = original


@functools.lru_cache(maxsize=8)
def _cached_base(cut: str, n_symbols: int, weeks: int, start: str, seed: int) -> Path:
    root = _cache_root() / f"base-{n_symbols}-{weeks}-{start}-{seed}-{cut}"
    canonical = write_fixture_canonical(
        root / "canonical", n_symbols=n_symbols, weeks=weeks, start=start, seed=seed
    )
    facts = fixture_facts(n_symbols=n_symbols, weeks=weeks, start=start, seed=seed)
    generation_id = build_generation(canonical, root / "gen", end=utc(cut), start=facts.start)
    return root / "gen" / generation_id


def base_generation(
    tmp_path: Path,
    cut: str,
    *,
    n_symbols: int = 45,
    weeks: int = 60,
    start: str = "2021-01-04",
    seed: int = 0,
) -> Path:
    """The fixture generation built through ``cut`` (the same canonical frames as the full
    fixture), copied under ``tmp_path/base/<id>``."""

    cached = _cached_base(str(cut), n_symbols, weeks, str(start), seed)
    destination = Path(tmp_path) / "base" / cached.name
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(cached, destination)
    return destination


def _notice_rows(notices: Sequence[ForwardNotice]) -> tuple[pd.DataFrame, pd.DataFrame]:
    columns = [column for column, _ in SPECS["notices"].columns]
    rows = pd.DataFrame(
        {
            "notice_id": pd.array([n.notice_id for n in notices], dtype=STRING),
            "symbol": pd.array([n.symbol for n in notices], dtype=STRING),
            "kind": pd.array([n.kind for n in notices], dtype=STRING),
            "announced_at": pd.Series([n.announced_at for n in notices], dtype=TIMESTAMP),
            "settlement_at": pd.Series([n.settlement_at for n in notices], dtype=TIMESTAMP),
            "source": pd.array(["cms"] * len(notices), dtype=STRING),
            "title": pd.array([f"delist {n.symbol}" for n in notices], dtype=STRING),
            "url": pd.array(["https://example.invalid/"] * len(notices), dtype=STRING),
            "raw_sha256": pd.array(["0" * 64] * len(notices), dtype=STRING),
        }
    )[columns]
    available = forward_store.notices_available_frame(
        [
            {"notice_id": n.notice_id, "symbol": n.symbol, "available_time": n.available_at}
            for n in notices
        ]
    )
    return rows, available


def _append(
    fwd: Path,
    full: CausalStore,
    end: pd.Timestamp,
    notices: Sequence[ForwardNotice],
    terminations: Sequence[ForwardTermination] = (),
) -> None:
    """One commit: the full generation's rows of ``[store end, end)`` (a terminated symbol's
    rows after its last real bar left empty), and what became due."""

    ended = {t.symbol: t.last_real_bar for t in terminations}
    with forward_store.locked(fwd), _terminations_segment(terminations):
        writer = ForwardWriter(fwd)
        start = writer.end
        rows = writer.hour_row(end)
        oi_rows = oi_rows_at(writer.start, end)
        lo, hi = full.hours.get_loc(start), full.hours.get_loc(end)
        traded = np.asarray(full.raw_array("traded")[lo:hi])
        added = [
            symbol
            for j, symbol in enumerate(full.symbols)
            if symbol not in writer.symbols and traded[:, j].any()
        ]
        writer.prepare(rows=rows, oi_rows=oi_rows, symbols=added)
        bar_rows = np.arange(writer.rows, rows)
        oi_range = np.arange(writer.oi_rows, oi_rows)
        hours = writer.start + pd.to_timedelta(np.arange(writer.rows, rows), unit="h")
        oi_hours = writer.start + pd.to_timedelta(np.arange(writer.oi_rows, oi_rows), unit="h")
        for column, symbol in enumerate(writer.symbols):
            if symbol not in full.symbols:
                continue
            j = full.symbols.index(symbol)
            bars = {name: np.array(full.raw_array(name)[bar_rows, j]) for name in BAR_ARRAYS}
            oi = {name: np.array(full.raw_array(name)[oi_range, j]) for name in OI_ARRAYS}
            if symbol in ended:  # no real bar after the last one
                dead = np.asarray(hours > ended[symbol])
                for name, values in bars.items():
                    values[dead] = False if name == "traded" else np.nan
                dead_oi = np.asarray(oi_hours > ended[symbol])
                for values in oi.values():
                    values[dead_oi] = np.nan
            writer.stage_rows(BAR_ARRAYS, column, bar_rows, bars)
            writer.stage_rows(OI_ARRAYS, column, oi_range, oi)
        segment: dict[str, pd.DataFrame] = {}
        funding = full.raw_table("funding")
        due = funding[
            (funding["funding_time"] >= writer.funding_end)
            & (funding["funding_time"] < end)
            & funding["symbol"].isin(writer.symbols)
        ]
        alive = [
            symbol not in ended or when <= ended[symbol]
            for symbol, when in zip(due["symbol"], due["funding_time"], strict=True)
        ]
        due = due[alive]
        if len(due):
            table = pd.concat([writer.table("funding"), due], ignore_index=True)
            table = table.sort_values(["symbol", "funding_time"], kind="mergesort")
            writer.replace_table("funding", table.reset_index(drop=True))
            rows_with_time = due.reset_index(drop=True).copy()
            rows_with_time["available_time"] = (
                rows_with_time["funding_time"].dt.floor("h") + HOUR
            ).astype(TIMESTAMP)
            segment["funding"] = rows_with_time
        through = writer.membership_through
        membership = full.raw_table("membership")
        weeks = membership[membership["week"] + WATERMARK <= end]
        if through is not None:
            weeks = weeks[weeks["week"] > through]
        if len(weeks):
            table = pd.concat([writer.table("membership"), weeks], ignore_index=True)
            writer.replace_table("membership", table.reset_index(drop=True))
            segment["membership"] = weeks.reset_index(drop=True)
            through = weeks["week"].max()
        known = set(
            zip(
                writer.table("notices_available")["notice_id"].astype(str),
                writer.table("notices_available")["symbol"].astype(str),
                strict=True,
            )
        )
        fresh = [
            n for n in notices if n.available_at <= end and (n.notice_id, n.symbol) not in known
        ]
        if fresh:
            rows_n, rows_a = _notice_rows(fresh)
            table = pd.concat([writer.table("notices"), rows_n], ignore_index=True)
            table = table.sort_values(["notice_id", "symbol"], kind="mergesort")
            writer.replace_table("notices", table.reset_index(drop=True))
            available = pd.concat([writer.table("notices_available"), rows_a], ignore_index=True)
            available = available.sort_values(["notice_id", "symbol"], kind="mergesort")
            writer.replace_table("notices_available", available.reset_index(drop=True))
            segment["notices"] = rows_n.sort_values(["notice_id", "symbol"]).reset_index(drop=True)
            segment["notices_available"] = rows_a
        stored = writer.table("terminations")
        have = set(zip(stored["symbol"].astype(str), stored["last_real_bar"], strict=True))
        due_ends = [
            t
            for t in terminations
            if t.available_at <= end and (t.symbol, t.last_real_bar) not in have
        ]
        if due_ends:
            added_rows = pd.DataFrame(
                {
                    "symbol": pd.array([t.symbol for t in due_ends], dtype=STRING),
                    "last_real_bar": pd.Series(
                        [t.last_real_bar for t in due_ends], dtype=TIMESTAMP
                    ),
                }
            )
            table = pd.concat([stored, added_rows], ignore_index=True)
            table = table.sort_values(["symbol", "last_real_bar"], kind="mergesort")
            writer.replace_table("terminations", table.reset_index(drop=True))
            segment["terminations"] = (
                added_rows.assign(
                    available_time=pd.Series([t.available_at for t in due_ends], dtype=TIMESTAMP)
                )
                .sort_values(["symbol", "last_real_bar"], kind="mergesort")
                .reset_index(drop=True)
            )  # canonical order, as the real check (Task 35) demands
        writer.commit(
            funding_end=end,
            membership_through=through,
            segment=segment,
            meta={"synthetic": True},
            at=end,
        )


def build_forward_store(
    root: Path,
    *,
    full: Path,
    base: Path,
    through: pd.Timestamp,
    step_hours: int = 24,
    notices: Sequence[ForwardNotice] = (),
    terminations: Sequence[ForwardTermination] = (),
) -> Path:
    """A forward store at ``root``: seeded from ``base``, appended through ``through`` in commits
    of ``step_hours`` from the full generation ``full``; ``notices`` and ``terminations`` join when
    available (each at the first append whose end is at or after it)."""

    root = Path(root)
    forward_store.seed(base, root, now=CausalStore.open(base, verify=False).end)
    full_store = CausalStore.open(full, verify=False)
    end = CausalStore.open(root, kind="forward", verify=False).end
    step = pd.Timedelta(hours=step_hours)
    while end < through:
        end = min(end + step, through)
        _append(root, full_store, end, notices, terminations)
    return root


def add_notice(store: Path, notice: ForwardNotice) -> None:
    """A no-row append that merges one forward notice, as the live append does."""

    with forward_store.locked(store):
        writer = ForwardWriter(store)
        rows, available = _notice_rows([notice])
        writer.prepare(rows=writer.rows, oi_rows=writer.oi_rows, symbols=[])
        notices = pd.concat([writer.table("notices"), rows], ignore_index=True)
        notices = notices.sort_values(["notice_id", "symbol"], kind="mergesort")
        writer.replace_table("notices", notices.reset_index(drop=True))
        merged = pd.concat([writer.table("notices_available"), available], ignore_index=True)
        merged = merged.sort_values(["notice_id", "symbol"], kind="mergesort")
        writer.replace_table("notices_available", merged.reset_index(drop=True))
        writer.commit(
            funding_end=writer.funding_end,
            membership_through=writer.membership_through,
            segment={"notices": rows, "notices_available": available},
            meta={},
            at=writer.end,
        )


def write_notices_log(
    path: Path,
    notices: Sequence[ForwardNotice],
    *,
    cycles: Sequence[pd.Timestamp] = (),
) -> Path:
    """The detector's notices log: a ``signal`` per notice (observed and written at its
    ``observed_at``) and a complete ``cycle`` heartbeat at each of ``cycles``, in time order."""

    events: list[tuple[pd.Timestamp, int, dict]] = []
    for notice in notices:
        events.append(
            (
                notice.observed_at,
                0,
                {
                    "kind": "signal",
                    "notice_id": notice.notice_id,
                    "symbol": notice.symbol.split("@")[0],
                    "announced_at": notice.announced_at.isoformat(),
                    "observed_at": notice.observed_at.isoformat(),
                    "written_at": notice.observed_at.isoformat(),
                    "source": "cms",
                    "settlement_at": None
                    if notice.settlement_at is None
                    else notice.settlement_at.isoformat(),
                    "notice_kind": notice.kind,
                    "title": f"delist {notice.symbol}",
                    "url": "https://example.invalid/",
                    "raw_sha256": "0" * 64,
                },
            )
        )
    for at in cycles:
        events.append(
            (
                at,
                1,
                {
                    "kind": "cycle",
                    "started_at": (at - pd.Timedelta(minutes=1)).isoformat(),
                    "completed_at": at.isoformat(),
                    "written_at": at.isoformat(),
                    "complete": True,
                    "cms_complete": True,
                    "cms_outage_since": None,
                    "server_time": None,
                    "exchange_info_mismatch": 0,
                    "exchange_info_mismatch_since": None,
                    "failing": {},
                    "listed": [161, 48, 157, 49],
                },
            )
        )
    events.sort(key=lambda item: (item[0], item[1]))
    read = log_file.read_log(Path(path))
    log_file.append_entries(read, [payload for _, _, payload in events])
    return Path(path)


# --------------------------------------------------------------------------------------------------
# a world for the desk tests: the stores, a plain worker, frozen members and their streams

STRATEGIES = Path(__file__).resolve().parent / "strategies"
SECRET_START = 2  # S: the replays start 2 Mondays before the IS start (2021-03-22)
CUT = "2021-09-06"  # the forward store's base generation ends here
LAUNCH = utc("2021-09-13")  # the first paper Monday
BRIDGE_START = utc("2021-08-30")  # the catch-up bridge: [BRIDGE_START, LAUNCH)
THROUGH = utc("2021-10-11")  # the forward hours end here
MEMBERS = {"m1": "desk_momentum.py", "m2": "stateless.py", "m3": "honest_rank.py"}


@dataclasses.dataclass(frozen=True)
class DeskWorld:
    """Everything a desk test needs, built once per module."""

    root: Path
    full: Path  # the frozen fixture generation, through its end
    store: Path  # the forward store
    kit: Path  # the SDK as ``t9sdk``
    worker: WorkerSpec  # a plain worker
    submissions: dict[str, Path]  # lane -> its strategy.py, alone in its directory
    streams: dict[str, BookStream]  # lane -> its frozen stream, S .. LAUNCH
    notices: tuple[ForwardNotice, ...]

    def deploy(
        self,
        desk_root: Path,
        *,
        lanes: Sequence[str] = ("m1",),
        construction: str = "single",
        name: str = "desk-test",
        now: pd.Timestamp | None = None,
        store: Path | None = None,
        **kwargs,
    ) -> Path:
        """A desk deployed at ``desk_root`` on this world's store (or ``store``), with a journal
        whose catch-up verdict for ``name`` vetoes nothing unless ``journal_path`` is given."""

        from crypto_trade.tournament.v9.desk import engine

        if "journal_path" not in kwargs:
            kwargs["journal_path"] = ok_journal(
                Path(desk_root).parent / f"{Path(desk_root).name}.journal.jsonl",
                name,
                lanes,
                candidates={lane: self.submissions[lane] for lane in lanes},
            )
        engine.deploy(
            Path(desk_root),
            name=name,
            construction=construction,
            members={lane: self.submissions[lane] for lane in lanes},
            streams=kwargs.pop("streams", None) or {lane: self.streams[lane] for lane in lanes},
            secret_start=SECRET_START,
            launch=LAUNCH,
            store_root=self.store if store is None else store,
            now=LAUNCH - HOUR if now is None else now,
            bridge_start=BRIDGE_START,
            **kwargs,
        )
        return Path(desk_root)


def submission(directory: Path, fixture: str, params: dict | None = None) -> Path:
    """``directory/strategy.py`` holding the fixture's source, its ``PARAMS`` line filled in."""

    source = (STRATEGIES / fixture).read_text()
    if params is not None:
        line = "PARAMS: dict = {}  # filled in by the test\n"
        assert source.count(line) == 1, f"{fixture} has no PARAMS line"
        source = source.replace(line, f"PARAMS: dict = {params!r}\n")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "strategy.py").write_text(source)
    return directory / "strategy.py"


def plain_worker(kit: Path) -> WorkerSpec:
    return WorkerSpec(python=Path(sys.prefix) / "bin" / "python", sdk_parent=kit, sandbox="plain")


def make_kit(directory: Path) -> Path:
    """The SDK copied verbatim as the package ``t9sdk``, as the kit ships it."""

    shutil.copytree(
        Path(sdk_package.__file__).resolve().parent,
        directory / "t9sdk",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return directory


def frozen_stream(path: Path, store_root: Path, worker: WorkerSpec, *, secret_start: int):
    """The official continuous pass of ``path`` from the secret start to the launch, as the
    broker runs it on the forward store."""

    from crypto_trade.tournament.v9.desk.paper import pass_start

    from crypto_trade.tournament.v9.integrity import policy_limits
    from crypto_trade.tournament.v9.policy import POLICY

    store = CausalStore.open(store_root, verify="appendlog")
    return run_strategy(
        path,
        store,
        list(mondays(pass_start(secret_start), LAUNCH)),
        limits=policy_limits(),
        runtime=POLICY.runtime,
        worker=worker,
    )


def desk_world(
    root: Path,
    *,
    notices: Sequence[ForwardNotice] = (),
    through: pd.Timestamp = THROUGH,
    members: dict[str, str] | None = None,
) -> DeskWorld:
    """Build a desk world under ``root``: the full fixture generation, a forward store seeded at
    ``CUT`` and appended daily through ``through`` (with ``notices``), a kit and a plain worker,
    and the members' submissions and frozen streams (S = ``SECRET_START``)."""

    root = Path(root)
    full = make_fixture_store(root)
    base = base_generation(root, CUT)
    store = build_forward_store(
        root / "forward", full=full, base=base, through=through, notices=notices
    )
    kit = make_kit(root / "kit")
    worker = plain_worker(kit)
    submissions = {
        lane: submission(root / "submissions" / lane, fixture)
        for lane, fixture in (MEMBERS if members is None else members).items()
    }
    streams = {
        lane: frozen_stream(path, store, worker, secret_start=SECRET_START)
        for lane, path in submissions.items()
    }
    return DeskWorld(root, full, store, kit, worker, submissions, streams, tuple(notices))


# --------------------------------------------------------------------------------------------------
# tampering with a desk's record (the parities must catch what the checkpoint's digests cannot)


def copy_desk(source: Path, target: Path) -> Path:
    """A copy of a desk, every file writable (its frozen files are read-only)."""

    shutil.copytree(source, target)
    for item in Path(target).rglob("*"):
        item.chmod(0o755 if item.is_dir() else 0o644)
    return Path(target)


def reseal_checkpoint(desk: Path, body: dict) -> None:
    """Write checkpoint ``body`` with its hash recomputed, and point the commit chain's last entry
    at it, as a writer that also rewrote the bookkeeping would."""

    from crypto_trade.tournament.v9 import hashchain
    from crypto_trade.tournament.v9.desk import records

    body = dict(body)
    body["hash"] = records.checkpoint_hash(body)
    (Path(desk) / records.CHECKPOINT).write_text(json.dumps(body))
    chain = hashchain.read_chain(Path(desk) / records.COMMITS)
    last = {k: v for k, v in chain[-1].items() if k not in ("seq", "prev", "hash")}
    last["checkpoint"] = body["hash"]
    rebuilt = list(chain[:-1])
    rebuilt.append(hashchain.seal(last, rebuilt))
    hashchain.write_chain(Path(desk) / records.COMMITS, rebuilt)


def reseal(desk: Path, name: str, mutate) -> None:
    """Edit ledger ``name`` with ``mutate`` and re-seal the checkpoint and the commit chain over
    it."""

    from crypto_trade.tournament.v9.desk.ledger import write_atomic

    from crypto_trade.tournament.v9.desk import records

    frame = mutate(records.load_ledger(desk, name).copy())
    write_atomic(records.ledger_path(desk, name), records.typed(name, frame))
    body = json.loads((Path(desk) / records.CHECKPOINT).read_text())
    body["ledgers"] = records.ledger_digests(
        {ledger: records.load_ledger(desk, ledger) for ledger in records.LEDGERS}
    )
    reseal_checkpoint(desk, body)


# --------------------------------------------------------------------------------------------------
# the journal: Task 32's catch-up verdicts and the user's re-enables (ruling R-VETOED-SLEEVE)


def write_journal(path: Path, events: Sequence[tuple[str, Mapping]]) -> Path:
    """Append ``(event, payload)`` records to the organizer journal at ``path`` (created first)."""

    from crypto_trade.tournament.v9 import journal

    path = Path(path)
    if not path.exists():
        journal.initialize(path)
    for event, payload in events:
        journal.append(path, event, payload)
    return path


def frozen_field(journal_path: Path, candidates: Mapping[str, Path], *, attempt: int = 1) -> str:
    """Journal the frozen field a catch-up verdict rests on (ruling R-DESK-IS-FROZEN): a freeze
    record beside the journal naming each team of ``candidates`` (team -> its ``strategy.py``) as a
    finalist with that file's sha256 as its candidate, its ``field_frozen`` (the record's path and
    sha256), and the catch-up's ``official_evaluated`` of each team in ``attempt`` -- what
    ``catchup.frozen_candidates`` reads, as ``freeze_field`` and ``run_catchup`` journal them. The
    record is an unsigned stand-in: a deploy binds it by its journaled sha256. Returns the batch
    (the record's sha256), which the verdicts then name; a journal frozen already keeps its field
    (the freeze happens once) and its batch is returned."""

    from crypto_trade.tournament.v9 import journal

    journal_path = Path(journal_path)
    if not journal_path.exists():
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal.initialize(journal_path)
    for done in journal.read(journal_path):
        if done.event_type == "field_frozen":
            return str(done.payload["record_sha256"])
    shas = {
        team: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        for team, path in sorted(candidates.items())
    }
    body = {
        "schema": "top40-v9-freeze-record-v1",
        "record": {
            "finalists": [{"team": team, "candidate_sha": sha} for team, sha in shas.items()]
        },
        "hmac_sha256": "0" * 64,
    }
    record = journal_path.with_name(journal_path.stem + ".freeze-record.json")
    record.write_text(json.dumps(body, sort_keys=True))
    batch = hashlib.sha256(record.read_bytes()).hexdigest()
    journal.append(
        journal_path,
        "field_frozen",
        {"record": str(record), "record_sha256": batch, "finalists": sorted(shas)},
    )
    for team, sha in shas.items():
        journal.append(
            journal_path,
            "official_evaluated",
            {
                "batch": batch,
                "stage": "catchup",
                "point": team,
                "team": team,
                "attempt": attempt,
                "candidate_sha": sha,
            },
        )
    return batch


def catchup_verdict(
    desk: str,
    members: Mapping[str, Sequence[str]],
    *,
    share: float,
    streams: Mapping[str, Path] | None = None,
    batch: str | None = None,
    attempt: int = 1,
) -> tuple:
    """A ``catchup_verdict`` record as Task 32's ``run_catchup`` journals it: ``members`` maps each
    team to its veto codes (none: ok). ``streams`` (team -> its frozen stream file) adds the
    stream records every real verdict carries -- each file's path and sha256 -- which a deploy
    then binds (the deploy CLI always passes its stream files). ``batch`` is the frozen field's
    (:func:`frozen_field`), whose candidates a deploy binds (R-DESK-IS-FROZEN)."""

    payload: dict = {
        "batch": batch,
        "attempt": attempt,
        "desk": desk,
        "launch": LAUNCH.isoformat(),
        "verdict": "partial" if any(members.values()) else "ok",
        "members": [
            {
                "team": team,
                "share": share,
                "verdict": "vetoed" if codes else "ok",
                "codes": list(codes),
                "notes": [],
            }
            for team, codes in members.items()
        ],
    }
    if streams is not None:
        payload["streams"] = {
            team: {"path": str(path), "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}
            for team, path in streams.items()
        }
    return ("catchup_verdict", payload)


def ok_journal(
    path: Path,
    desk: str,
    lanes: Sequence[str],
    *,
    candidates: Mapping[str, Path],
    streams: Mapping[str, Path] | None = None,
) -> Path:
    """A journal whose catch-up verdict for ``desk`` names every lane and vetoes none (with the
    stream records of ``streams``, when given), resting on a frozen field whose candidates are
    ``candidates`` (lane -> its ``strategy.py``: :func:`frozen_field`)."""

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    batch = frozen_field(path, candidates)
    verdict = catchup_verdict(
        desk, {lane: [] for lane in lanes}, share=0.0, streams=streams, batch=batch
    )
    return write_journal(path, [verdict])


def reenable(desk: str, lane: str, monday: pd.Timestamp) -> tuple:
    """The user's journaled decision re-enabling a vetoed sleeve from ``monday``."""

    return (
        "user_decision",
        {
            "quote": f"put {lane} back in {desk} from {monday.date()}",
            "decision": {
                "sleeve_reenabled": {"desk": desk, "lane": lane, "monday": monday.isoformat()}
            },
        },
    )


__all__ = [
    "BRIDGE_START",
    "CUT",
    "LAUNCH",
    "MEMBERS",
    "SECRET_START",
    "THROUGH",
    "DeskWorld",
    "ForwardNotice",
    "ForwardTermination",
    "add_notice",
    "catchup_verdict",
    "copy_desk",
    "reenable",
    "reseal",
    "reseal_checkpoint",
    "write_journal",
    "base_generation",
    "build_forward_store",
    "desk_world",
    "frozen_field",
    "frozen_stream",
    "make_kit",
    "ok_journal",
    "plain_worker",
    "submission",
    "write_notices_log",
]
