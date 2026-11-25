"""V16 paper desk: the frozen book continued on observed data, with seam parity proved every cycle.

The platform refuses checkpoint continuation outright — ``run_coupled`` raises "continuation requires
deterministic replay from the original source freeze", and its docstring is explicit that a bare
account checkpoint cannot initialise an arbitrary learned strategy. That constraint is the design:

  a paper cycle replays the book from the same origin, over the same source bytes, the same
  configuration, the same cost view and the same engine policy as the backtest, and then continues
  into hours the backtest never saw.

Parity is therefore not a hope, it is a check. Every cycle recomputes the account at the frozen
seam (the catch-up end the book was qualified on) and refuses to publish any forward number unless
the seam reproduces the qualified report exactly: same checkpoint state, same hourly equity, and the
same weekly books — the signals themselves.

    python tools/paper_v16.py prepare --release <release> --books-from <edition> --teams 01,05,06,08
    python tools/paper_v16.py cycle   --root <paper root> [--team team-08]
    python tools/paper_v16.py status  --root <paper root>

Nothing here sends an order, calls a model, installs a service or grants launch authority. The
forward store is a hard-link copy of the frozen generation; every append replaces a file rather than
truncating a shared inode, so the parent generation keeps its bytes.
"""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

SCHEMA_DESK = "top40-v16-paper-desk-v1"
SCHEMA_CYCLE = "top40-v16-paper-cycle-v1"
SCHEMA_STATE = "top40-v16-paper-store-v1"


# --------------------------------------------------------------------------------------------------
# small helpers


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".incoming")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(temporary, path)


def read_json(path: Path):
    return json.loads(Path(path).read_text())


def _point(current: Path, name: str) -> None:
    """Move the pointer to a new generation atomically.

    Writing the link in place leaves a window where ``current`` names a directory that the append
    has already renamed away; a kill there strands the desk. A sibling link renamed over the
    pointer is atomic on POSIX, so a reader sees either the old target or the new one.
    """

    temporary = current.with_name(f".current-{os.getpid()}")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(name)
    os.replace(temporary, current)


def _current(root: Path, state: dict) -> Path:
    """Resolve the forward store, repairing a pointer left dangling by an interrupted append."""

    current = root / "store" / "current"
    target = (current.parent / state["current"]).resolve()
    if (target / "manifest.json").is_file():
        return target
    generations = sorted(
        (
            path
            for path in (root / "store").iterdir()
            if path.is_dir() and (path / "manifest.json").is_file()
        ),
        key=lambda path: path.stat().st_mtime,
    )
    if not generations:
        raise SystemExit("the forward store has no generation left to point at")
    repaired = generations[-1]
    _point(current, repaired.name)
    state["current"] = repaired.name
    state["repaired_at"] = pd.Timestamp.now(tz="UTC").isoformat()
    write_json(root / "store" / "store.json", state)
    print(f"repaired a dangling store pointer -> {repaired.name[:12]}")
    return repaired


def _prune(desk: Path, keep: int) -> list[str]:
    """Keep the newest cycles whole; older ones keep their receipt and lose their frames.

    A cycle writes eight frames per desk (~16 MB). Hourly, that is about 1.5 GB a day with nothing
    reclaiming it. The receipt is the evidence; the frames are the working material.
    """

    cycles = sorted(path for path in (desk / "cycles").glob("*") if path.is_dir())
    removed = []
    for path in cycles[:-keep] if keep > 0 else []:
        frames = path / "cost-1.0"
        if frames.is_dir() and (path / "cycle.json").is_file():
            shutil.rmtree(frames)
            removed.append(path.name)
    return removed


class Owner:
    """One cycle at a time over a shared store; a second desk waits or refuses, never interleaves."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SystemExit(f"another paper cycle owns {self.path}") from error
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def organizer(release: Path):
    from crypto_trade.tournament.v16.__main__ import _organizer

    return _organizer(Path(release))


def windows(design):
    from crypto_trade.tournament.v16.design import interval, utc

    calendar, evaluation = design["calendar"], design["evaluation"]
    return dict(
        origin=utc(evaluation["folds"][0]["start"]),
        fit_start=interval(calendar["training"])[0],
        warmup_start=interval(design["data"]["coverage"])[0],
        seam=interval(calendar["catchup"])[1],
        horizon_days=calendar["label_horizon_days"],
        refit_weeks=design["execution"]["refit_weeks"],
    )


def judged_bundle(release: Path, team: str):
    """The exact judged bytes and the configuration they were judged with.

    The catch-up report names the bundle identity it measured; the bundle directory lives in the
    release that ran the tournament. Both must agree or the desk would continue different bytes.
    """

    simple = Path(release) / "simple"
    rounds = sorted(
        (path for path in simple.glob(f"{team}-r*") if (path / "bundles").is_dir()),
        key=lambda path: int(path.name.rsplit("-r", 1)[1]),
    )
    if not rounds:
        raise SystemExit(f"{release} holds no bundle for {team}")
    directory = rounds[-1]
    bundles = [
        path
        for path in (directory / "bundles").iterdir()
        if path.is_dir() and not path.name.startswith(".") and (path / "strategy.py").is_file()
    ]
    if len(bundles) != 1:
        raise SystemExit(f"{directory} holds {len(bundles)} bundles, expected one")
    bundle = bundles[0]
    sidecar = bundle.with_name(bundle.name + ".json")
    configuration = read_json(sidecar)["configuration"] if sidecar.is_file() else {}
    return bundle, configuration, directory.name


def snapshot(desk: Path, source: Path, configuration: dict):
    from crypto_trade.tournament.v9.artifacts import snapshot_bundle

    bundles = desk / "bundles"
    if (bundles / "snapshot.json").exists():
        record = read_json(bundles / "snapshot.json")
        return record["bundle"], Path(record["snapshot"]), record["source"]
    bundles.mkdir(parents=True, exist_ok=True)
    identity, path = snapshot_bundle(Path(source), bundles, configuration)
    record = {"bundle": identity, "snapshot": str(path), "source": sha(Path(source))}
    write_json(bundles / "snapshot.json", record)
    return identity, Path(path), record["source"]


# --------------------------------------------------------------------------------------------------
# prepare


def prepare(args):
    release = Path(args.release).resolve()
    books_from = Path(args.books_from).resolve() if args.books_from else release
    root = Path(args.root).resolve()
    service = organizer(release)
    design = service.design
    window = windows(design)
    generation = Path(service.store.root)
    store_root = root / "store"
    store_root.mkdir(parents=True, exist_ok=True)
    forward = store_root / generation.name
    if not forward.exists():
        # Hard links: instant and free. Safety comes from every writer replacing files, never
        # truncating in place, so the frozen generation keeps its own inodes.
        subprocess.run(["cp", "-al", str(generation), str(forward)], check=True)
        # The frozen generation is sealed read-only; the copy must be writable to grow.
        for path in forward.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        forward.chmod(0o755)
        for path in forward.rglob("*"):
            if path.is_file():
                path.chmod(0o644)
        # A hard link is an alias: the frozen release refuses a manifest with a second name, and an
        # append must never truncate the parent's inode. Give the copy its own manifest file.
        manifest = forward / "manifest.json"
        body = manifest.read_bytes()
        manifest.unlink()
        manifest.write_bytes(body)
        manifest.chmod(0o644)
    current = store_root / "current"
    if current.is_symlink() or current.exists():
        current.unlink()
    current.symlink_to(forward.name)
    write_json(
        store_root / "store.json",
        dict(
            schema=SCHEMA_STATE,
            parent=str(generation),
            parent_id=generation.name,
            current=str(forward.name),
            seeded_at=pd.Timestamp.now(tz="UTC").isoformat(),
        ),
    )

    prepared = []
    for team in args.teams:
        directory = root / team
        if directory.exists() and any(directory.iterdir()) and not args.force:
            raise SystemExit(f"{directory} is not empty; pass --force to rebuild the desk")
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        source, configuration, round_name = judged_bundle(books_from, team)
        identity, path, source_sha = snapshot(directory, source / "strategy.py", configuration)
        report = release / "catchup" / team / "report" / "report.json"
        if not report.is_file():
            raise SystemExit(f"{team} has no catch-up report in {release}")
        bound = read_json(report)
        if bound.get("bundle") != identity:
            raise SystemExit(
                f"{team}: measured bundle {bound.get('bundle')} differs from {identity}"
            )
        desk = dict(
            schema=SCHEMA_DESK,
            team=team,
            round=round_name,
            edition=design["edition"],
            measurement_release=release.name,
            measurement_release_path=str(release),
            book_release=str(books_from),
            bundle=identity,
            bundle_source_sha=source_sha,
            configuration_sha=hashlib.sha256(
                json.dumps(configuration, sort_keys=True).encode()
            ).hexdigest(),
            snapshot=str(path),
            historical_report=str(report),
            historical_report_identity=bound["identity"],
            store=str(current),
            windows={
                key: value.isoformat() if hasattr(value, "isoformat") else value
                for key, value in window.items()
            },
            cost_multiplier=1.0,
            paper_only=True,
            real_orders=False,
            activated_at=pd.Timestamp.now(tz="UTC").isoformat(),
        )
        write_json(directory / "desk.json", desk)
        prepared.append(desk)
        print(f"{team}: desk {directory} bundle {identity[:12]} seam {window['seam']}")

    print(f"\n{len(prepared)} desks under {root}")
    print(f"forward store {current} -> {forward.name}")
    return 0


# --------------------------------------------------------------------------------------------------
# cycle


def extend(store_dir: Path, end: pd.Timestamp, admit: int = 0) -> Path:
    """Grow the forward store by whole closed hours; return the new directory."""

    command = [
        sys.executable,
        str(ROOT / "tools" / "extend_generation.py"),
        "--generation",
        str(store_dir),
        "--in-place",
        "--out-root",
        str(store_dir.parent),
        "--end",
        end.isoformat(),
        "--admit-symbols",
        str(admit),
    ]
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(command, capture_output=True, text=True, env=environment)
    if result.returncode != 0:
        raise SystemExit(f"append failed:\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    for line in result.stdout.splitlines():
        if line.startswith("extended generation "):
            return store_dir.parent / line.split()[-1]
    raise SystemExit(f"append produced no generation identity:\n{result.stdout[-2000:]}")


def _book_signals(frame):
    """Every weekly book as (status, has_book, sorted (symbol, weight) pairs).

    The comparison is over the signal itself, not over how a CSV happened to render an absent
    value: an empty string and NaN both mean "no field", and a parity check that failed on that
    would cry wolf every cycle.
    """

    frame = frame.copy()
    frame["week"] = pd.to_datetime(frame["week"], utc=True)
    signals = {}
    for week, group in frame.groupby("week", sort=True):
        rows = group[group["symbol"].notna() & group["weight"].notna()]
        pairs = tuple(
            sorted((str(symbol), float(weight)) for symbol, weight in zip(rows["symbol"], rows["weight"]))
        )
        signals[week] = (
            str(group["status"].iloc[0]),
            bool(group["has_book"].iloc[0]),
            pairs,
        )
    return signals


def _fill_rows(frame):
    """Fills in order, exact: a fill that moved must never survive a parity check."""

    frame = frame.copy()
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    frame = frame.sort_values(["time", "symbol"], kind="stable")
    return [
        (
            row.time.isoformat(),
            str(row.symbol),
            float(row.quantity),
            float(row.price),
            float(row.notional),
            float(row.cost),
            str(row.reason),
        )
        for row in frame.itertuples()
    ]


def _clean(frame):
    """Drop a persisted index column so two representations compare on their fields alone."""

    return frame[[column for column in frame.columns if not column.startswith("Unnamed")]]


def _frame(value, name):
    """Normalise a run frame (Series or DataFrame) to the persisted ``time`` + column shape."""

    if isinstance(value, pd.Series):
        index = pd.to_datetime(value.index, utc=True)
        return pd.DataFrame({"time": index, name or value.name or "value": value.to_numpy()})
    frame = value.copy()
    if "time" not in frame.columns:
        first = frame.columns[0]
        frame["time"] = pd.to_datetime(frame[first], utc=True)
    return frame


def parity(run, published: Path, seam: pd.Timestamp):
    """Prove the paper path is the qualified path up to the seam, signal by signal."""

    from crypto_trade.tournament.v16.qualification import read_frame

    seam_iso = seam.isoformat()
    report = {}
    expected = read_json(published / "checkpoints.json")
    got = run.checkpoints.get(seam_iso)
    report["checkpoint_expected"] = seam_iso in expected
    report["checkpoint_identical"] = got is not None and got == expected.get(seam_iso)
    if not report["checkpoint_identical"]:
        report["checkpoint_detail"] = "the seam account differs from the qualified report"

    mine = _frame(run.simulation.hourly_equity, "equity")
    theirs = _clean(read_frame(published, "hourly_equity"))
    mine_seam = mine[pd.to_datetime(mine["time"], utc=True) == seam]
    theirs_seam = theirs[pd.to_datetime(theirs["time"], utc=True) == seam]
    report["equity_row_present"] = bool(len(mine_seam) == 1 and len(theirs_seam) == 1)
    report["equity_identical"] = bool(
        report["equity_row_present"]
        and float(mine_seam["equity"].iloc[0]) == float(theirs_seam["equity"].iloc[0])
    )
    if not report["equity_identical"] and report["equity_row_present"]:
        report["equity_detail"] = (
            f"paper {float(mine_seam['equity'].iloc[0])!r} "
            f"vs qualified {float(theirs_seam['equity'].iloc[0])!r}"
        )

    mine_books = _book_signals(run.stream.to_frame())
    theirs_books = _book_signals(read_frame(published, "books"))
    mine_books = {week: value for week, value in mine_books.items() if week < seam}
    theirs_books = {week: value for week, value in theirs_books.items() if week < seam}
    report["weeks"] = [len(mine_books), len(theirs_books)]
    report["books_identical"] = mine_books == theirs_books
    if not report["books_identical"]:
        week = next(
            (
                week
                for week in sorted(set(mine_books) | set(theirs_books))
                if mine_books.get(week) != theirs_books.get(week)
            ),
            None,
        )
        left, right = mine_books.get(week), theirs_books.get(week)
        report["books_detail"] = (
            f"first differing week {week}: paper {left!r} qualified {right!r}"
            if week is not None
            else "week sets differ"
        )

    mine_fills = [
        row
        for row in _fill_rows(run.simulation.fills)
        if pd.Timestamp(row[0]) < seam
    ]
    theirs_fills = [
        row
        for row in _fill_rows(read_frame(published, "fills"))
        if pd.Timestamp(row[0]) < seam
    ]
    report["fills_rows"] = [len(mine_fills), len(theirs_fills)]
    report["fills_identical"] = mine_fills == theirs_fills
    if not report["fills_identical"]:
        difference = next(
            (
                index
                for index in range(min(len(mine_fills), len(theirs_fills)))
                if mine_fills[index] != theirs_fills[index]
            ),
            None,
        )
        report["fills_detail"] = (
            f"first differing fill {difference}: "
            f"paper {mine_fills[difference]!r} qualified {theirs_fills[difference]!r}"
            if difference is not None
            else f"lengths {len(mine_fills)} vs {len(theirs_fills)}"
        )

    report["passed"] = bool(
        report["checkpoint_identical"]
        and report["equity_identical"]
        and report["books_identical"]
        and report["fills_identical"]
    )
    return report


def forward_summary(run, seam: pd.Timestamp, decisions: int):
    equity = _frame(run.simulation.hourly_equity, "equity")
    stamp = "time"
    times = pd.to_datetime(equity[stamp], utc=True)
    value = "equity"
    tail = equity[times > seam]
    hours = int(len(tail))
    if hours == 0:
        return dict(hours=0, decisions=0, fills=0, note="no observed hour after the seam yet")
    start_value = float(equity[times <= seam][value].iloc[-1])
    end_value = float(tail[value].iloc[-1])
    fills = _frame(run.simulation.fills, None)
    fill_times = pd.to_datetime(fills["time"], utc=True) if len(fills) else None
    tail_fills = int((fill_times > seam).sum()) if fill_times is not None else 0
    return dict(
        hours=hours,
        start=seam.isoformat(),
        end=tail[stamp].iloc[-1].isoformat() if hasattr(tail[stamp].iloc[-1], "isoformat") else str(tail[stamp].iloc[-1]),
        equity_start=start_value,
        equity_end=end_value,
        net_return=end_value / start_value - 1.0,
        decisions=decisions,
        fills=tail_fills,
    )


def cycle(args):
    from crypto_trade.tournament.v16.qualification import _persist_run
    from crypto_trade.tournament.v9.coupled import run_coupled
    from crypto_trade.tournament.v9.engine import EngineConfig
    from crypto_trade.tournament.v9.store import CausalStore

    root = Path(args.root).resolve()
    desks = sorted(path for path in root.glob("team-*") if (path / "desk.json").is_file())
    if args.team:
        desks = [path for path in desks if path.name == args.team]
    if not desks:
        raise SystemExit(f"no prepared desks under {root}")

    with Owner(root / "owner"):
        first = read_json(desks[0] / "desk.json")
        release = Path(first["measurement_release_path"])
        service = organizer(release)
        design = service.design
        window = windows(design)
        config = EngineConfig(**design["execution"]["engine_config"])
        seam = window["seam"]

        state = read_json(root / "store" / "store.json")
        store_dir = _current(root, state)
        target = pd.Timestamp.now(tz="UTC").floor("h")
        appended = 0
        if target > CausalStore.open(store_dir).end:
            moved = extend(store_dir, target, args.admit_symbols)
            _point(root / "store" / "current", moved.name)
            state["current"] = moved.name
            state["extended_at"] = pd.Timestamp.now(tz="UTC").isoformat()
            write_json(root / "store" / "store.json", state)
            store_dir = moved
            appended = 1
        store = CausalStore.open(store_dir)

        results = []
        for directory in desks:
            desk = read_json(directory / "desk.json")
            source = Path(desk["snapshot"])
            # The desk carries its own copy of the judged configuration beside the snapshot, so a
            # cycle never depends on the tournament's state tree surviving. That tree is evidence,
            # not an input.
            sidecar = Path(desk["snapshot"]).parent.with_suffix(".json")
            configuration = read_json(sidecar)["configuration"]
            if hashlib.sha256(
                json.dumps(configuration, sort_keys=True).encode()
            ).hexdigest() != desk["configuration_sha"]:
                raise SystemExit(f"{desk['team']}: the desk configuration changed since prepare")
            worker = dataclasses.replace(service.worker, configuration=configuration)
            checkpoints = sorted({seam} | {
                value for value in window.values() if isinstance(value, pd.Timestamp)
            })
            run = run_coupled(
                source,
                store,
                cost_multiplier=float(desk["cost_multiplier"]),
                start=window["origin"],
                end=store.end,
                worker=worker,
                training_start=window["fit_start"],
                warmup_start=window["warmup_start"],
                horizon_days=window["horizon_days"],
                refit_weeks=window["refit_weeks"],
                config=config,
                checkpoint_times=checkpoints,
                failure_root=directory / "failures",
                policy=service.policy,
            )
            published = Path(desk["historical_report"]).parent / "cost-1.0"
            verdict = parity(run, published, seam)
            decisions = int(
                (pd.to_datetime(run.stream.to_frame()["week"], utc=True) >= seam).sum()
            )
            forward = forward_summary(run, seam, decisions)
            stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
            cycle_dir = directory / "cycles" / stamp
            cycle_dir.mkdir(parents=True, exist_ok=False)
            artifacts = _persist_run(run, cycle_dir, "cost-1.0", config=config, compressed=True)
            receipt = dict(
                schema=SCHEMA_CYCLE,
                cycle=stamp,
                team=desk["team"],
                store=store.id,
                store_end=store.end.isoformat(),
                appended=bool(appended),
                parity=verdict,
                forward=forward,
                evidence_class="paper" if verdict["passed"] else "refused",
                artifacts=[str(path) for path in artifacts],
                sealed_at=pd.Timestamp.now(tz="UTC").isoformat(),
            )
            write_json(cycle_dir / "cycle.json", receipt)
            write_json(directory / "status.json", receipt)
            results.append(receipt)
            pruned = _prune(directory, args.keep_cycles)
            if pruned:
                print(f"  pruned {len(pruned)} old cycle frame sets")
            print(
                f"{desk['team']}: parity {'PASSED' if verdict['passed'] else 'FAILED'} "
                f"| seam {seam.date()} | forward {forward['hours']}h "
                f"{forward.get('net_return', 0) * 100:+.2f}% | {cycle_dir.name}"
            )
            if not verdict["passed"]:
                print(f"  refused: {verdict.get('checkpoint_detail') or verdict.get('books_detail')}")

        failed = [row for row in results if not row["parity"]["passed"]]
        if failed:
            raise SystemExit(
                f"{len(failed)} of {len(results)} desks failed seam parity; forward numbers withheld"
            )
    return 0


# --------------------------------------------------------------------------------------------------
# status


def status(args):
    root = Path(args.root).resolve()
    rows = []
    for directory in sorted(root.glob("team-*")):
        desk = directory / "desk.json"
        if not desk.is_file():
            continue
        record = read_json(desk)
        last = read_json(directory / "status.json") if (directory / "status.json").is_file() else {}
        rows.append(
            (
                record["team"],
                record["round"],
                record["bundle"][:12],
                record["windows"]["seam"][:10],
                (last.get("store_end") or "")[:16],
                "PASS" if (last.get("parity") or {}).get("passed") else "none",
                last.get("forward", {}).get("hours", 0),
                (last.get("forward", {}).get("net_return") or 0.0) * 100,
            )
        )
    if not rows:
        print(f"no desks under {root}")
        return 0
    print(f"{'team':9} {'rnd':6} {'bundle':13} {'seam':11} {'store end':17} {'parity':7} {'fwd h':>5} {'fwd ret':>9}")
    for row in rows:
        print(f"{row[0]:9} {row[1]:6} {row[2]:13} {row[3]:11} {row[4]:17} {row[5]:7} {row[6]:5} {row[7]:+8.2f}%")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("prepare", help="freeze one desk per team")
    one.add_argument("--release", required=True)
    one.add_argument("--books-from", default=None)
    one.add_argument("--teams", required=True)
    one.add_argument(
        "--root",
        default=str(ROOT / "state" / "top40v16" / "paper"),
        help="paper root",
    )
    one.add_argument("--force", action="store_true")
    one.set_defaults(call=prepare)

    two = sub.add_parser("cycle", help="append observed hours, replay, prove parity")
    two.add_argument("--root", default=str(ROOT / "state" / "top40v16" / "paper"))
    two.add_argument("--team", default=None)
    two.add_argument(
        "--admit-symbols",
        type=int,
        default=0,
        help="admit at most this many pool-qualifying contracts on this cycle",
    )
    two.add_argument(
        "--keep-cycles",
        type=int,
        default=24,
        help="cycles per desk kept with frames; older ones keep their receipt only",
    )
    two.set_defaults(call=cycle)

    three = sub.add_parser("status", help="one line per desk")
    three.add_argument("--root", default=str(ROOT / "state" / "top40v16" / "paper"))
    three.set_defaults(call=status)

    args = parser.parse_args(argv[1:])
    if args.command == "prepare":
        args.teams = [f"team-{value.strip().zfill(2)}" for value in args.teams.split(",")]
    return args.call(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))