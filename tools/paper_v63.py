"""V63 paper desk: frozen tournament books + coupled ensemble continued on observed data with seam parity.

Every paper cycle replays each frozen desk from the V63 design fold origin (read from
``design.evaluation.folds[0].start``, never hardcoded), over the exact frozen source bytes,
configuration, cost view, and V63 engine policy (incl. per-phase account overlay resets), and
continues into observed hours past the catch-up seam (design ``calendar.catchup.end`` =
``2026-11-24T00:00:00Z``).

Parity is proved every cycle: the replay must reproduce the qualified catch-up report's seam
checkpoint, seam hourly equity, every pre-seam weekly book, and every pre-seam fill identically, or
forward numbers are withheld (``evidence_class = "refused"``).

Paper authority permits NO real orders and NO live capital. Historical and forward evidence are
strictly separated.

    python tools/paper_v63.py prepare --release <release-root> --desks team-02
    python tools/paper_v63.py cycle   --root state/top40v63/paper [--desk team-02] [--proxy http://127.0.0.1:8000]
    python tools/paper_v63.py status  --root state/top40v63/paper

Promotion basis: organizer discretion (Roberto, 2026-12-25) — NON-QUALIFYING desk.
V63 team-02 r3 (neutral_relative_value) failed the binding sealed fold-cadence law, so it
never qualified on the ladder; its forward tape never counts as ladder evidence.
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

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v9 import continuation as _cont  # noqa: E402

SCHEMA_DESK = "top40-v63-paper-desk-v1"
SCHEMA_CYCLE = "top40-v63-paper-cycle-v1"
SCHEMA_STATE = "top40-v63-paper-store-v1"
DEFAULT_PAPER_ROOT = ROOT / "state" / "top40v63" / "paper"


# --------------------------------------------------------------------------------------------------
# helpers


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


def normalize_desk_name(token: str) -> str:
    value = token.strip()
    if value.startswith(("team-", "ensemble-")):
        return value
    if value.isdigit():
        return f"team-{value.zfill(2)}"
    return value


def _point(current: Path, name: str) -> None:
    temporary = current.with_name(f".current-{os.getpid()}")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(name)
    os.replace(temporary, current)


def _current(root: Path, state: dict) -> Path:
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
    cycles = sorted(path for path in (desk / "cycles").glob("*") if path.is_dir())
    removed = []
    for path in cycles[:-keep] if keep > 0 else []:
        for name in ("cost-1.0", "cost-2.0"):
            frames = path / name
            if frames.is_dir() and (path / "cycle.json").is_file():
                shutil.rmtree(frames)
                removed.append(f"{path.name}/{name}")
    return removed


class Owner:
    """One cycle at a time over a shared paper store; refuses overlapping runs."""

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
    from crypto_trade.tournament.v63.__main__ import _organizer

    return _organizer(Path(release))


def windows(design: dict) -> dict:
    from crypto_trade.tournament.v63.design import interval, utc

    calendar, evaluation = design["calendar"], design["evaluation"]
    return dict(
        origin=utc(evaluation["folds"][0]["start"]),
        fit_start=interval(calendar["training"])[0],
        warmup_start=interval(design["data"]["coverage"])[0],
        seam=interval(calendar["catchup"])[1],
        horizon_days=calendar["label_horizon_days"],
        refit_weeks=design["execution"]["refit_weeks"],
    )


def qualified_desk_bundle(release: Path, desk_name: str):
    """Locate the exact bundle measured in ``<release>/catchup/<desk_name>/report/report.json``.

    Unlike V16's ``rounds[-1]`` lookup, this resolves the exact round/ensemble bundle named by the
    catch-up report itself (so team-05 gets r2, team-06 gets r1, team-03 gets r3, and coupled
    ensembles resolve identically).
    """

    report_path = Path(release) / "catchup" / desk_name / "report" / "report.json"
    if not report_path.is_file():
        raise SystemExit(f"{desk_name} has no qualified catch-up report at {report_path}")
    bound = read_json(report_path)
    bundle_id = str(bound.get("bundle") or "")
    if not bundle_id:
        raise SystemExit(f"{desk_name}: catch-up report names no bundle identity")
    bundle_dir = report_path.parent / "bundles" / bundle_id
    source_path = bundle_dir / "strategy.py"
    sidecar = report_path.parent / "bundles" / f"{bundle_id}.json"
    if not (source_path.is_file() and sidecar.is_file()):
        raise SystemExit(f"{desk_name}: measured bundle files missing under {bundle_dir}")
    configuration = read_json(sidecar).get("configuration") or {}

    round_label = "ens" if desk_name.startswith("ensemble-") else "n/a"
    family = str(configuration.get("family") or "unknown")
    field_path = Path(release) / "catchup" / "field.json"
    if field_path.is_file():
        for row in read_json(field_path):
            if row.get("team") == desk_name:
                round_label = f"r{row.get('round')}"
                family = str(row.get("family") or family)
                break
    return source_path, configuration, report_path, bound, round_label, family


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


def prepare(args) -> int:
    release = Path(args.release).resolve()
    root = Path(args.root).resolve()
    service = organizer(release)
    design = service.design
    window = windows(design)
    generation = Path(service.store.root)

    store_root = root / "store"
    store_root.mkdir(parents=True, exist_ok=True)
    forward = store_root / generation.name
    if not forward.exists():
        subprocess.run(["cp", "-al", str(generation), str(forward)], check=True)
        for path in forward.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        forward.chmod(0o755)
        for path in forward.rglob("*"):
            if path.is_file():
                path.chmod(0o644)
        # Unlink manifest hard-link so future appends never touch the frozen parent inode.
        manifest = forward / "manifest.json"
        body = manifest.read_bytes()
        manifest.unlink()
        manifest.write_bytes(body)
        manifest.chmod(0o644)

    current = store_root / "current"
    if not (store_root / "store.json").is_file() or args.force_store:
        _point(current, forward.name)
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
    for desk_name in args.desks:
        directory = root / desk_name
        if directory.exists() and any(directory.iterdir()) and not args.force:
            raise SystemExit(f"{directory} is not empty; pass --force to rebuild the desk")
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)

        source, configuration, report_path, bound, round_label, family = qualified_desk_bundle(
            release, desk_name
        )
        identity, path, source_sha = snapshot(directory, source, configuration)
        if bound.get("bundle") != identity:
            raise SystemExit(
                f"{desk_name}: measured bundle {bound.get('bundle')} differs from snapshot {identity}"
            )
        desk = dict(
            schema=SCHEMA_DESK,
            desk=desk_name,
            team=desk_name,
            round=round_label,
            family=family,
            edition=design["edition"],
            measurement_release=release.name,
            measurement_release_path=str(release),
            bundle=identity,
            bundle_source_sha=source_sha,
            configuration_sha=hashlib.sha256(
                json.dumps(configuration, sort_keys=True).encode()
            ).hexdigest(),
            snapshot=str(path),
            historical_report=str(report_path),
            historical_report_identity=bound["identity"],
            store=str(current),
            windows={
                key: value.isoformat() if hasattr(value, "isoformat") else value
                for key, value in window.items()
            },
            cost_multiplier=1.0,
            paper_only=True,
            real_orders=False,
            capital_authorized=False,
            launch_authority=False,
            promotion_basis=args.promotion_basis,
            activated_at=pd.Timestamp.now(tz="UTC").isoformat(),
        )
        write_json(directory / "desk.json", desk)
        prepared.append(desk)
        print(
            f"{desk_name:18} [{family:22}] {round_label:4} bundle={identity[:12]} "
            f"seam={window['seam'].isoformat()}"
        )

    print(f"\n{len(prepared)} V63 paper desks prepared under {root}")
    print(f"forward store {current} -> {read_json(store_root / 'store.json')['current']}")
    return 0


# --------------------------------------------------------------------------------------------------
# cycle


def extend(store_dir: Path, end: pd.Timestamp, *, proxy: str, admit: int = 0) -> Path:
    command = [
        sys.executable,
        str(ROOT / "tools" / "extend_generation.py"),
        "--generation",
        str(store_dir),
        "--in-place",
        "--out-root",
        str(store_dir.parent),
        "--proxy",
        proxy,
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


def parity(run, published: Path, seam: pd.Timestamp) -> dict:
    from crypto_trade.tournament.v63.qualification import read_frame

    return _cont.seam_parity(
        run,
        seam=seam,
        expected_checkpoints=read_json(published / "checkpoints.json"),
        equity_frame=read_frame(published, "hourly_equity"),
        books_frame=read_frame(published, "books"),
        fills_frame=read_frame(published, "fills"),
    )


def forward_summary(run, seam: pd.Timestamp, decisions: int) -> dict:
    base = _cont.forward_summary(run, seam, decisions)
    equity = _cont.normalize_frame(run.simulation.hourly_equity, "equity")
    times = pd.to_datetime(equity["time"], utc=True)
    tail = equity[times > seam]
    if len(tail) > 0:
        eq_vals = np.concatenate(
            [[float(equity[times <= seam]["equity"].iloc[-1])], tail["equity"].to_numpy(dtype=float)]
        )
        peaks = np.maximum.accumulate(eq_vals)
        dd = float(np.max(1.0 - eq_vals / np.where(peaks > 0.0, peaks, 1.0)))
        base["max_hourly_drawdown"] = dd
    else:
        base["max_hourly_drawdown"] = 0.0
    state = run.simulation.final_state
    base["open_positions"] = len(state.holdings)
    base["halted"] = bool(state.halted or state.operational_halt)
    base["ruined"] = bool(state.ruined)
    daily = run.simulation.daily_returns
    daily_tail = daily.loc[daily.index > seam]
    base["worst_day_return"] = float(daily_tail.min()) if len(daily_tail) else 0.0
    return base


def evaluate_watchdog(
    forward: dict,
    *,
    parity_result: dict,
    forward_2x: dict | None = None,
    max_dd_alert: float = 0.08,
    max_day_loss_alert: float = 0.03,
    max_slippage_drift: float = 0.015,
) -> dict:
    """Automated live paper risk watchdog: flags DD, daily tail, halt, parity, or cost drift."""
    alerts: list[str] = []
    if not parity_result.get("passed"):
        alerts.append("PARITY_FAIL")
    if forward.get("halted") or forward.get("ruined"):
        alerts.append("ACCOUNT_HALT")
    if float(forward.get("max_hourly_drawdown") or 0.0) > max_dd_alert:
        alerts.append(f"FWD_DD>{max_dd_alert*100:.0f}%")
    if float(forward.get("worst_day_return") or 0.0) < -max_day_loss_alert:
        alerts.append(f"WORST_DAY<-{max_day_loss_alert*100:.0f}%")
    if isinstance(forward_2x, dict) and forward.get("hours", 0) > 0 and forward_2x.get("hours", 0) > 0:
        drift = float(forward.get("net_return", 0.0)) - float(forward_2x.get("net_return", 0.0))
        if drift > max_slippage_drift:
            alerts.append(f"COST_DRIFT>{max_slippage_drift*100:.1f}%")
    return dict(ok=not alerts, alerts=alerts)


def _discover_desks(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.iterdir()
        if path.is_dir() and path.name != "store" and (path / "desk.json").is_file()
    )


def cycle(args) -> int:
    from crypto_trade.tournament.v63.qualification import _persist_run
    from crypto_trade.tournament.v9.engine import EngineConfig
    from crypto_trade.tournament.v9.store import CausalStore

    root = Path(args.root).resolve()
    desks = _discover_desks(root)
    if args.desk:
        wanted = {normalize_desk_name(tok) for tok in args.desk.split(",")}
        desks = [path for path in desks if path.name in wanted]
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
        current_end = CausalStore.open(store_dir).end
        target = (
            pd.Timestamp(args.end).tz_convert("UTC").floor("h")
            if args.end
            else pd.Timestamp.now(tz="UTC").floor("h")
        )
        appended = False
        if not args.no_extend and target > current_end:
            print(f"extending forward store {store_dir.name[:12]} ({current_end} -> {target})...", flush=True)
            moved = extend(store_dir, target, proxy=args.proxy, admit=args.admit_symbols)
            _point(root / "store" / "current", moved.name)
            state["current"] = moved.name
            state["extended_at"] = pd.Timestamp.now(tz="UTC").isoformat()
            write_json(root / "store" / "store.json", state)
            store_dir = moved
            appended = True
        store = CausalStore.open(store_dir)
        # V63-A5 parity law (mirrors qualification.py:432-449): the harness injects per-phase
        # account overlay resets into EngineConfig; the desk fork originally omitted this, so the
        # drawdown throttle carried across phase boundaries (cycle 20261223T085652Z parity FAIL:
        # uniform 0.844977 book scaling from the first development week = residual holdout dd scale).
        from crypto_trade.tournament.v63.design import interval as _interval

        account_policy = design["evaluation"].get("account_policy") or {}
        if account_policy.get("reset_per_phase"):
            config = dataclasses.replace(
                config,
                account_reset_times=tuple(
                    sorted(
                        {
                            _interval(design["calendar"][key])[0].isoformat()
                            for key in account_policy["phases"]
                            if _interval(design["calendar"][key])[0] <= store.end
                        }
                    )
                ),
            )

        results = []
        for directory in desks:
            desk = read_json(directory / "desk.json")
            desk_name = desk["desk"]
            source = Path(desk["snapshot"])
            sidecar = Path(desk["snapshot"]).parent.with_suffix(".json")
            configuration = read_json(sidecar)["configuration"]
            if (
                hashlib.sha256(json.dumps(configuration, sort_keys=True).encode()).hexdigest()
                != desk["configuration_sha"]
            ):
                raise SystemExit(f"{desk_name}: desk configuration changed since prepare")

            worker = dataclasses.replace(service.worker, configuration=configuration)
            checkpoints = sorted(
                {seam} | {value for value in window.values() if isinstance(value, pd.Timestamp)}
            )
            run = _cont.replay(
                source,
                store,
                worker=worker,
                origin=window["origin"],
                end=store.end,
                training_start=window["fit_start"],
                warmup_start=window["warmup_start"],
                horizon_days=window["horizon_days"],
                refit_weeks=window["refit_weeks"],
                cost_multiplier=float(desk["cost_multiplier"]),
                config=config,
                checkpoint_times=checkpoints,
                failure_root=directory / "failures",
                policy=service.policy,
            )
            published = Path(desk["historical_report"]).parent / "cost-1.0"
            verdict = parity(run, published, seam)
            books_df = run.stream.to_frame()
            key_col = "decision_time" if "decision_time" in books_df.columns else "week"
            decisions = 0
            if len(books_df):
                dec_times = pd.to_datetime(books_df[key_col], utc=True)
                decisions = int(dec_times[dec_times >= seam].nunique())
            forward = forward_summary(run, seam, decisions)

            stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
            cycle_dir = directory / "cycles" / stamp
            cycle_dir.mkdir(parents=True, exist_ok=False)
            artifacts = _persist_run(run, cycle_dir, "cost-1.0", config=config, compressed=True)

            forward_2x = None
            if args.also_2x:
                run2 = _cont.replay(
                    source,
                    store,
                    worker=worker,
                    origin=window["origin"],
                    end=store.end,
                    training_start=window["fit_start"],
                    warmup_start=window["warmup_start"],
                    horizon_days=window["horizon_days"],
                    refit_weeks=window["refit_weeks"],
                    cost_multiplier=2.0,
                    config=config,
                    checkpoint_times=checkpoints,
                    failure_root=directory / "failures",
                    policy=service.policy,
                )
                artifacts.extend(
                    _persist_run(run2, cycle_dir, "cost-2.0", config=config, compressed=True)
                )
                forward_2x = forward_summary(run2, seam, decisions)

            watchdog = evaluate_watchdog(forward, parity_result=verdict, forward_2x=forward_2x)
            receipt = dict(
                schema=SCHEMA_CYCLE,
                cycle=stamp,
                desk=desk_name,
                team=desk_name,
                family=desk.get("family"),
                round=desk.get("round"),
                store=store.id,
                store_end=store.end.isoformat(),
                timezone="UTC",
                end_exclusive=True,
                cost_multiplier=float(desk["cost_multiplier"]),
                appended=bool(appended),
                paper_only=True,
                real_orders=False,
                parity=verdict,
                forward=forward,
                forward_2x=forward_2x,
                watchdog=watchdog,
                evidence_class="paper" if verdict["passed"] else "refused",
                artifacts=[str(path) for path in artifacts],
                sealed_at=pd.Timestamp.now(tz="UTC").isoformat(),
            )
            write_json(cycle_dir / "cycle.json", receipt)
            write_json(directory / "status.json", receipt)
            results.append(receipt)
            pruned = _prune(directory, args.keep_cycles)
            if pruned:
                print(f"  pruned {len(pruned)} old cycle frame sets", flush=True)
            ret_txt = f"{forward.get('net_return', 0.0) * 100:+.2f}%"
            dd_txt = f"{forward.get('max_hourly_drawdown', 0.0) * 100:.2f}%"
            two_txt = (
                f" | 2x {forward_2x.get('net_return', 0.0) * 100:+.2f}%"
                if isinstance(forward_2x, dict) and forward_2x.get("hours", 0) > 0
                else ""
            )
            print(
                f"{desk_name:18} parity={'PASS' if verdict['passed'] else 'FAIL'} "
                f"| seam={seam.date()} | fwd={forward['hours']}h ret={ret_txt} dd={dd_txt}{two_txt} "
                f"| dec={decisions} fills={forward.get('fills', 0)} pos={forward.get('open_positions', 0)} "
                f"| {cycle_dir.name}",
                flush=True,
            )
            if not verdict["passed"]:
                detail = (
                    verdict.get("checkpoint_detail")
                    or verdict.get("equity_detail")
                    or verdict.get("books_detail")
                    or verdict.get("fills_detail")
                )
                print(f"  refused: {detail}", flush=True)

        failed = [row for row in results if not row["parity"]["passed"]]
        if failed:
            raise SystemExit(
                f"{len(failed)} of {len(results)} desks failed seam parity; forward numbers withheld"
            )
    return 0


# --------------------------------------------------------------------------------------------------
# status


def _subaccount_blend_forward(root: Path, team_desks: list[str], cost_dir: str = "cost-1.0") -> dict | None:
    """Compute the equal-capital sub-account forward blend across standalone parity-passed desks."""
    curves = []
    seam_ref = None
    end_ref = None
    for name in team_desks:
        directory = root / name
        status_path = directory / "status.json"
        if not status_path.is_file():
            return None
        last = read_json(status_path)
        if not (last.get("parity") or {}).get("passed"):
            return None
        cycle_id = last.get("cycle")
        eq_path = directory / "cycles" / str(cycle_id) / cost_dir / "hourly_equity.csv.gz"
        if not eq_path.is_file():
            return None
        desk = read_json(directory / "desk.json")
        seam = pd.Timestamp(desk["windows"]["seam"])
        frame = pd.read_csv(eq_path)
        time_col = "time" if "time" in frame.columns else frame.columns[0]
        val_col = "equity" if "equity" in frame.columns else frame.columns[-1]
        s = frame.set_index(pd.to_datetime(frame[time_col], utc=True))[val_col].astype(float)
        base = float(s.loc[s.index <= seam].iloc[-1])
        tail = s.loc[s.index >= seam] / base
        curves.append(tail.rename(name))
        seam_ref = seam
        end_ref = tail.index[-1]
    if not curves:
        return None
    aligned = pd.concat(curves, axis=1).dropna()
    if len(aligned) <= 1:
        return None
    blend_eq = aligned.mean(axis=1)
    peaks = blend_eq.cummax()
    dd = float((1.0 - blend_eq / peaks).max())
    return dict(
        legs=team_desks,
        hours=len(aligned) - 1,
        seam=seam_ref.isoformat(),
        end=end_ref.isoformat(),
        net_return=float(blend_eq.iloc[-1] / blend_eq.iloc[0] - 1.0),
        max_hourly_drawdown=dd,
    )


def status(args) -> int:
    root = Path(args.root).resolve()
    desks = _discover_desks(root)
    if not desks:
        print(f"no desks under {root}")
        return 0
    print(
        f"{'desk':18} {'family':28} {'rnd':4} {'bundle':12} {'seam':10} {'store end (UTC)':16} "
        f"{'parity':6} {'fwd h':>5} {'fwd 1x':>8} {'fwd 2x':>8} {'fwd DD':>7} {'pos':>4}  watchdog"
    )
    standalone = []
    for directory in desks:
        record = read_json(directory / "desk.json")
        last = read_json(directory / "status.json") if (directory / "status.json").is_file() else {}
        fwd = last.get("forward") or {}
        fwd2 = last.get("forward_2x") or {}
        wd = last.get("watchdog") or {}
        wd_txt = "OK" if wd.get("ok", True) else ",".join(wd.get("alerts") or ["ALERT"])
        f1 = f"{fwd.get('net_return', 0.0) * 100:+7.2f}%" if fwd.get("hours", 0) > 0 else "     n/a"
        f2 = f"{fwd2.get('net_return', 0.0) * 100:+7.2f}%" if fwd2.get("hours", 0) > 0 else "     n/a"
        dd = f"{fwd.get('max_hourly_drawdown', 0.0) * 100:6.2f}%" if fwd.get("hours", 0) > 0 else "    n/a"
        par = "PASS" if (last.get("parity") or {}).get("passed") else "none"
        print(
            f"{record['desk']:18} {str(record.get('family', '?')):28} {str(record.get('round', '?')):4} "
            f"{record['bundle'][:12]:12} {record['windows']['seam'][:10]:10} "
            f"{(last.get('store_end') or '')[:16]:16} {par:6} {fwd.get('hours', 0):5} "
            f"{f1:>8} {f2:>8} {dd:>7} {fwd.get('open_positions', 0):4}  {wd_txt}"
        )
        if record["desk"].startswith("team-"):
            standalone.append(record["desk"])

    if len(standalone) >= 2:
        b1 = _subaccount_blend_forward(root, standalone, "cost-1.0")
        b2 = _subaccount_blend_forward(root, standalone, "cost-2.0")
        if b1:
            b2_txt = f" | 2x {b2['net_return']*100:+.2f}%" if b2 else ""
            print(
                f"\nEqual-capital sub-account blend ({' + '.join(standalone)}): "
                f"{b1['hours']}h ({b1['seam'][:16]} -> {b1['end'][:16]} UTC) | "
                f"1x {b1['net_return']*100:+.2f}%{b2_txt} | max DD {b1['max_hourly_drawdown']*100:.2f}% | paper_only"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("prepare", help="freeze one paper desk per named team/ensemble")
    one.add_argument("--release", required=True)
    one.add_argument(
        "--desks",
        "--teams",
        dest="desks",
        required=True,
        help="comma-separated desks, e.g. team-03,team-05,team-06,ensemble-03-05-06",
    )
    one.add_argument("--root", default=str(DEFAULT_PAPER_ROOT))
    one.add_argument("--promotion-basis", default="user_paper_waiver_retrospective_screening")
    one.add_argument("--force", action="store_true")
    one.add_argument("--force-store", action="store_true")
    one.set_defaults(call=prepare)

    two = sub.add_parser("cycle", help="append observed hours, replay from origin, prove seam parity")
    two.add_argument("--root", default=str(DEFAULT_PAPER_ROOT))
    two.add_argument("--desk", "--team", dest="desk", default=None)
    two.add_argument("--proxy", default="http://127.0.0.1:8000")
    two.add_argument("--end", default=None, help="explicit UTC exclusive end hour")
    two.add_argument("--no-extend", action="store_true")
    two.add_argument("--also-2x", action="store_true", help="also log 2x-cost forward replay")
    two.add_argument("--admit-symbols", type=int, default=0)
    two.add_argument("--keep-cycles", type=int, default=24)
    two.set_defaults(call=cycle)

    three = sub.add_parser("status", help="summarize all V63 paper desks")
    three.add_argument("--root", default=str(DEFAULT_PAPER_ROOT))
    three.set_defaults(call=status)

    args = parser.parse_args(argv)
    if args.command == "prepare":
        args.desks = [normalize_desk_name(token) for token in args.desks.split(",") if token.strip()]
    return args.call(args)


if __name__ == "__main__":
    raise SystemExit(main())
