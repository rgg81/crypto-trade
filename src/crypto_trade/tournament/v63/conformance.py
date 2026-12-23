"""check-edition: the conformance gate that must pass before any paid work.

One command on synthetic roots exercises the whole surrounding system so a coupling defect is found
here, in minutes, rather than on a live field at the cost of a restart. Five parts:

1. a synthetic round end to end — measure a fixture lane with the released engine and write feedback;
2. a paper cycle on a synthetic generation with a seam-parity assertion (the continuation library);
3. a data-append rehearsal — append hours, prove the parent byte-identical and the accessors serve;
4. roster checks — the field is internally consistent before any team is admitted;
5. the report generator over the release, so a label bug surfaces before publication.

Every part reuses the single implementation (acceptance, continuation, reporting); none reimplements
an invariant. A green gate is the edition's plumbing proven, not a launch authority.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import acceptance as acc
from crypto_trade.tournament.v9 import continuation as cont
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import UniverseRule
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import fixture_frames, write_canonical
from crypto_trade.tournament.v9.universe import build_membership
from crypto_trade.tournament.v63 import reporting
from crypto_trade.tournament.v63.export import export_kit
from crypto_trade.tournament.v63.policy import engine_policy
from crypto_trade.tournament.v63.qualification import _persist_run, evaluate_numerical, read_frame
from crypto_trade.tournament.v63.runtime import ROOT, require_runtime
from crypto_trade.tournament.v63.synthetic import fixture_design

_STRATEGY = (
    "from t62sdk import Book, Position\n"
    "class Fixture:\n"
    "    def __init__(self, w): self.w = w\n"
    "    def decide(self, ctx):\n"
    "        allowed = {m.symbol for m in ctx.universe}\n"
    "        positions = (Position('BTCUSDT', self.w, .12), Position('ETHUSDT', .03, .12))\n"
    "        return Book(tuple(p for p in positions if p.symbol in allowed))\n"
    "def build_strategy(configuration): return Fixture(float(configuration.get('weight', 0.04)))\n"
)


def build_edition(root: Path) -> dict:
    """A synthetic edition: historical + extended stores from one canonical frame set (byte-identical
    prefix), a frozen fixture design, a kit, a worker and a trading fixture book."""

    require_runtime()
    root = Path(root)
    start = pd.Timestamp("2000-01-03", tz="UTC")
    prototype = fixture_design("1" * 64)
    rule = engine_policy(prototype).universe
    frames = fixture_frames(start=start.isoformat(), weeks=20, n_symbols=2, seed=13)
    frames["membership"] = build_membership(
        aggregate_8h(frames["bars_1h"]),
        frames["contracts"],
        notices_from_frame(frames["notices"]),
        pd.date_range(start, start + pd.Timedelta(weeks=20), freq="W-MON", inclusive="left", unit="us"),
        rule=rule,
    )
    canonical = write_canonical(root / "canonical", frames)
    historical_id = build_generation(
        canonical, root / "generations", start=start, end=start + pd.Timedelta(weeks=16)
    )
    historical_path = _normalize_membership(root / "generations" / historical_id, rule)
    extended_id = build_generation(
        canonical, root / "generations", start=start, end=start + pd.Timedelta(weeks=20)
    )
    store = CausalStore.open(historical_path)
    extended = CausalStore.open(root / "generations" / extended_id)
    design = fixture_design(store.id)
    design["state"] = "frozen"
    export_kit(root / "kit", design=design, python=ROOT / ".venv/bin/python", synthetic=True)
    source = root / "source" / "strategy.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(_STRATEGY)
    worker = WorkerSpec(
        ROOT / ".venv/bin/python", root / "kit", "plain",
        cpus=tuple(design["runtime"]["cpu_ids"]),
        configuration={"weight": 0.04}, sdk_package="t62sdk",
    )
    return dict(
        root=root, store=store, extended=extended, design=design, source=source, worker=worker,
        policy=engine_policy(design), origin=pd.Timestamp(design["evaluation"]["folds"][0]["start"]),
        seam=store.end, config=EngineConfig(**design["execution"]["engine_config"]), start=start,
        appended=_append_empty(store.root, root / "appended-work", extra_hours=168),
    )


def _normalize_membership(store_root: Path, rule: UniverseRule) -> Path:
    """Rewrite the store's membership via the acceptance rebuild path and reseal.

    The fixture's membership is built by ``aggregate_8h`` (a groupby sum) while the acceptance rebuild
    sums the 8h grid directly; the two differ in the last float digit, and ``membership_diff`` compares
    volumes exactly. Normalizing puts the stored universe on the same arithmetic as the check, as the
    acceptance tests do. Real appender-built generations already match and need no normalization.
    """

    store_root.chmod(0o755)
    for path in store_root.rglob("*"):
        path.chmod(0o644 if path.is_file() else 0o755)
    end = pd.Timestamp(json.loads((store_root / "manifest.json").read_text())["end"])
    rebuilt = acc.rebuild_membership(store_root, rule, end=end)
    columns = [c for c in ("week", "symbol", "rank", "median_quote_volume") if c in rebuilt.columns]
    rebuilt = rebuilt[columns]
    rebuilt["week"] = rebuilt["week"].astype("datetime64[us, UTC]")
    rebuilt.to_parquet(store_root / "membership.parquet", index=False)
    manifest = json.loads((store_root / "manifest.json").read_text())
    files = {}
    for path in sorted(store_root.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        entry = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if path.suffix == ".npy":
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        files[str(path.relative_to(store_root))] = entry
    manifest["files"] = files
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    identity = hashlib.sha256(body).hexdigest()
    (store_root / "manifest.json").write_bytes(body)
    final = store_root.parent / identity
    store_root.rename(final)
    return final


def _append_empty(store_root: Path, dest: Path, extra_hours: int = 168) -> Path:
    """A true appender-style extension: copy the parent and append empty hours, preserving every
    parent byte (including the horizon-dependent boundary ``oi`` NaN). A fresh ``build_generation``
    to a later end would re-derive that boundary ``oi`` as finite, so it is not byte-identical."""

    import shutil

    shutil.copytree(store_root, dest)
    dest.chmod(0o755)
    for path in dest.rglob("*"):
        path.chmod(0o644 if path.is_file() else 0o755)
    hours = np.load(dest / "hours.npy")
    symbols = json.loads((dest / "symbols.json").read_text())
    width = len(symbols)
    hour_us = 3_600_000_000
    new = np.arange(hours[-1] + hour_us, hours[-1] + hour_us * (extra_hours + 1), hour_us, dtype=np.int64)
    for name in acc.BAR_ARRAYS:
        old = np.load(dest / "bars" / f"{name}.npy")
        np.save(dest / "bars" / f"{name}.npy", np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    np.save(dest / "hours.npy", np.concatenate([hours, new]))
    traded = np.load(dest / "traded.npy")
    np.save(dest / "traded.npy", np.concatenate([traded, np.zeros((extra_hours, width), dtype=bool)]))
    for name in ("oi.npy", "oi_value.npy"):
        path = dest / "oi" / name
        if path.is_file():
            old = np.load(path)
            np.save(path, np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    manifest = json.loads((dest / "manifest.json").read_text())
    manifest["end"] = (pd.Timestamp(int(new[-1]), unit="us", tz="UTC") + pd.Timedelta(hours=1)).isoformat()
    manifest["shape"] = [len(hours) + extra_hours, width]
    files = {}
    for path in sorted(dest.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        entry = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if path.suffix == ".npy":
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        files[str(path.relative_to(dest))] = entry
    manifest["files"] = files
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    identity = hashlib.sha256(body).hexdigest()
    (dest / "manifest.json").write_bytes(body)
    final = dest.parent / identity
    dest.rename(final)
    return final


def check_round(edition: dict) -> dict:
    """Part 1: measure a fixture lane with the released engine and write feedback the next round finds."""

    root = edition["root"]
    lane = root / "lane"
    lane.mkdir(parents=True, exist_ok=True)
    (lane / "strategy.py").write_text(_STRATEGY)
    configuration = {"weight": 0.04}
    (lane / "configuration.json").write_text(json.dumps(configuration))
    out = root / "simple" / "team-01-r1"
    from .templates import assign_families
    report = evaluate_numerical(
        str(lane / "strategy.py"),
        edition["store"],
        design=edition["design"],
        worker=dataclasses.replace(edition["worker"], configuration=configuration),
        root=out,
        configuration=configuration,
        classification="synthetic",
        phase="development",
        policy=edition["policy"],
        sleeve_family=assign_families(
            [a["team"] for a in edition["design"]["roster"]["assignments"]]
        ).get("team-01"),
    )
    summary = reporting.summarise(report)
    feedback = dict(
        team="team-01", round=1, numerical_status=summary["numerical_status"],
        identity=summary["identity"], measured=True,
        note="book measurement only; the signal test has NOT been run on it",
    )
    (lane / "feedback.json").write_text(json.dumps(feedback, indent=2))
    (lane / "feedback.md").write_text(f"numerical_status: {summary['numerical_status']}\n")
    assert (lane / "feedback.json").is_file() and (lane / "feedback.md").is_file()
    assert (out / "report.json").is_file()
    return dict(passed=True, numerical_status=summary["numerical_status"], report=out / "report.json")


def check_paper_cycle(edition: dict) -> dict:
    """Part 2: a paper cycle replays from origin and proves the seam against the qualified run."""

    worker, store = edition["worker"], edition["store"]
    qualified = run_coupled(
        edition["source"], store, start=edition["origin"], end=edition["seam"], worker=worker,
        cost_multiplier=1.0, training_start=edition["start"], warmup_start=edition["start"],
        horizon_days=7, refit_weeks=edition["design"]["execution"]["refit_weeks"],
        config=edition["config"], policy=edition["policy"], checkpoint_times=[edition["seam"]],
    )
    historical = edition["root"] / "qualified"
    historical.mkdir(parents=True, exist_ok=True)
    _persist_run(qualified, historical, "cost-1.0")
    published = historical / "cost-1.0"
    paper = cont.replay(
        edition["source"], edition["extended"], worker=worker, origin=edition["origin"],
        end=edition["extended"].end, training_start=edition["start"], warmup_start=edition["start"],
        horizon_days=7, refit_weeks=edition["design"]["execution"]["refit_weeks"], cost_multiplier=1.0,
        config=edition["config"], checkpoint_times=[edition["seam"]], policy=edition["policy"],
    )
    verdict = cont.seam_parity(
        paper, seam=edition["seam"],
        expected_checkpoints=json.loads((published / "checkpoints.json").read_text()),
        equity_frame=read_frame(published, "hourly_equity"),
        books_frame=read_frame(published, "books"),
        fills_frame=read_frame(published, "fills"),
    )
    forward = cont.forward_summary(paper, edition["seam"], decisions=0)
    return dict(passed=bool(verdict["passed"]), parity=verdict, forward_hours=forward["hours"])


def check_append_rehearsal(edition: dict) -> dict:
    """Part 3: the extension is byte-identical to the parent and the accessors serve the new rows."""

    rule = UniverseRule(**edition["design"]["execution"]["universe_rule"])
    record = acc.declare_extension(edition["store"].root, edition["appended"])
    report = acc.accept_generation(edition["appended"], parent=edition["store"].root, rule=rule)
    return dict(passed=True, extension=record, serving=report["serving"])


def check_roster(design: dict) -> dict:
    """Part 4: the field is internally consistent — every assignment unique, denominator matches."""

    roster = design["roster"]
    assignments = roster["assignments"]
    names = [a["team"] for a in assignments]
    problems = []
    if len(names) != len(set(names)):
        problems.append("duplicate team in roster.assignments")
    if not names:
        problems.append("roster.assignments is empty")
    if len(names) > roster["field_denominator"]:
        problems.append("more assignments than field_denominator")
    for assignment in assignments:
        if not assignment.get("team"):
            problems.append("an assignment lacks a team")
    return dict(passed=not problems, problems=problems, teams=len(names))


def check_report(edition: dict, round_result: dict) -> dict:
    """Part 5: the single report generator runs over the release and labels phases from the calendar."""

    root = edition["root"]
    release = root / "release"
    (release / "simple" / "team-01-r1").mkdir(parents=True, exist_ok=True)
    design = edition["design"]
    (release / "release.json").write_text(
        json.dumps(dict(identity="x" * 64, binding=dict(data=edition["store"].id), design=design))
    )
    report_src = round_result["report"]
    (release / "simple" / "team-01-r1" / "report.json").write_text(report_src.read_text())
    text = reporting.render(release, design)
    labels = [label["phase"] for label in reporting.phase_labels(design["calendar"])]
    ok = all(label in text for label in labels) and "team-01" in text
    return dict(passed=ok, phases=labels)


def check_edition(root: Path) -> dict:
    """Run all five conformance parts on a fresh synthetic root; green means the plumbing is proven."""

    edition = build_edition(Path(root))
    parts = {}
    parts["round"] = check_round(edition)
    parts["paper_cycle"] = check_paper_cycle(edition)
    parts["append_rehearsal"] = check_append_rehearsal(edition)
    parts["roster"] = check_roster(edition["design"])
    parts["report"] = check_report(edition, parts["round"])
    return dict(
        schema="top40-v63-check-edition-v1",
        passed=all(part["passed"] for part in parts.values()),
        parts=parts,
    )