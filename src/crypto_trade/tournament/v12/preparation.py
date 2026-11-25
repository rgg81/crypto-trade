"""Persist the original preparation clock and explicitly execute qualified edition phases."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore

from .paths import exclusive, private_root
from .policy import ROOT, require_runtime
from .release import ARTIFACTS, artifact, implementation_identity, load_release
from .service import OrganizerService, file_entry


def prepare(root):
    require_runtime()
    root = private_root(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / ".prepare.lock"):
        target = root / "preparation.json"
        if target.exists():
            return json.loads(target.read_text())
        clock = root / "implementation-clock.json"
        origin = json.loads(clock.read_text()) if clock.exists() else {}
        value = dict(
            schema="top40-v12-preparation-v1",
            edition_requested_at=origin.get("first_request_observed_at")
            or pd.Timestamp.now(tz="UTC").isoformat(),
            original_request_at=origin.get("exact_user_request_at"),
            clock_note=origin.get("clock_note", "First preparation call observation"),
            phase="engineering_preparation",
            ready=False,
            research_started=False,
            services_armed=False,
            checklist=[
                "historical coverage and exposure",
                "eight-provider roster",
                "isolated participant kit and locked runtime",
                "cumulative budget recovery",
                "historical and paper lifecycle",
                "current tests and independent review",
            ],
        )
        atomic_json(target, value)
        return value


def prepare_release(inventory, output):
    require_runtime()
    value = json.loads(Path(inventory).read_text())
    output = private_root(output)
    if set(value.get("artifacts", ())) != set(ARTIFACTS):
        raise ValueError("supply the complete current V12 dependency inventory")
    if value.get("implementation") != implementation_identity():
        raise ValueError("the source must freeze before release qualification")
    release = load_release(inventory)
    if output.exists():
        if json.loads(output.read_text()) != value:
            raise ValueError("an immutable prepared release cannot be replaced")
    else:
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(output, value)
    return release.status()


def evaluate(release_path, evidence_root, authorization, *, phase):
    require_runtime()
    if phase not in ("holdout", "catchup"):
        raise ValueError("unknown sealed evaluation phase")
    release = load_release(release_path)
    request = json.loads(private_root(authorization, synthetic=release.synthetic).read_text())
    if (
        request.get("action") != "open_v12_" + phase
        or request.get("release") != release.identity
        or request.get("user_authorized") is not True
        or not request.get("user_words")
    ):
        raise PermissionError("opening reserved performance requires its explicit authorization")
    kit = Path(release.artifacts["kit"]["path"]).parent
    generation = Path(release.artifacts["generation"]["path"]).parent
    service = OrganizerService(
        release,
        store=CausalStore.open(generation),
        evidence_root=evidence_root,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    batch = service.freeze_batch()
    if request.get("batch") != batch["identity"]:
        raise PermissionError("the authorization must bind the complete frozen field")
    receipt = service._path(phase + "-authorization.json")
    body = dict(request=request, original=file_entry(Path(authorization)), batch=batch["identity"])
    body["identity"] = digest(body)
    if receipt.exists() and json.loads(receipt.read_text()) != body:
        raise PermissionError("sealed opening authorization cannot be replaced")
    atomic_json(receipt, body)
    results = []
    for entry in batch["entries"]:
        function = service.evaluate_outer if phase == "holdout" else service.evaluate_catchup
        results.append(function(entry["team"], entry["round"]))
    from .reporting import field_report

    report = service._path(phase + "-field-report.json")
    atomic_json(
        report, field_report(results, plan=release.plan, phase=phase, synthetic=release.synthetic)
    )
    return dict(
        report=file_entry(report),
        phase=phase,
        batch=batch["identity"],
        results=results,
        paper_selection="user_decides",
        minimum_paper_weeks=13,
    )


def catchup_study(release_path, evidence_root, authorization, *, team):
    require_runtime()
    release = load_release(release_path)
    kit = artifact(release.artifacts["kit"]).parent
    service = OrganizerService(
        release,
        store=CausalStore.open(artifact(release.artifacts["generation"]).parent),
        evidence_root=evidence_root,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    batch = service.freeze_batch()
    entry = next(row for row in batch["entries"] if row["team"] == team)
    proof = file_entry(private_root(authorization))
    return service.evaluate_catchup(team, entry["round"], observation=proof)


def qualify_references(release_path, output):
    from types import SimpleNamespace

    from crypto_trade.tournament.v9.snapshot import build_is_mount

    from .benchmarks import references

    require_runtime()
    release = load_release(release_path)
    output = private_root(output, synthetic=release.synthetic)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = output / "reference-qualification.json"
    if target.exists():
        proof = json.loads(artifact(file_entry(target), synthetic=release.synthetic).read_text())
        if (
            proof["implementation"] != release.implementation
            or proof["plan"] != release.plan.identity
        ):
            raise ValueError("reference qualification dependencies changed")
        for entry in proof["references"].values():
            artifact(entry, synthetic=release.synthetic)
        return proof
    generation = artifact(release.artifacts["generation"], synthetic=release.synthetic).parent
    mount = build_is_mount(generation, output / "training", cut=release.plan.training.bounds[1])
    store = CausalStore.open(output / "training" / ("is-" + mount))
    start = max(
        release.plan.training.bounds[0] + pd.Timedelta(weeks=1),
        store.raw_table("membership").week.min(),
    )
    end = release.plan.training.bounds[1]
    service = SimpleNamespace(
        release=release,
        store=store,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python",
            artifact(release.artifacts["kit"], synthetic=release.synthetic).parent,
            "bwrap",
            cpus=(18,),
            sdk_package="t12sdk",
        ),
        _path=lambda *parts: private_root(output.joinpath(*parts), synthetic=release.synthetic),
    )
    refs = references(
        service,
        phase="training-reference",
        start=start,
        end=end,
        account_start=start,
        evidence_class="organizer_training_reference",
    )
    activity = {}
    for name, entry in refs.items():
        report = json.loads(artifact(entry, synthetic=release.synthetic).read_text())
        activity[name] = {
            cost: dict(
                average_gross=values.get("exposure", {}).get("average_gross"),
                invalid_weeks=values.get("invalid_weeks"),
                halted=values.get("halted"),
            )
            for cost, values in report["costs"].items()
        }
    proof = dict(
        schema="top40-v12-training-reference-qualification-v1",
        implementation=release.implementation,
        plan=release.plan.identity,
        market_class="synthetic" if release.synthetic else "historical_training_only",
        period=dict(
            start=start.isoformat(), end=end.isoformat(), end_exclusive=True, timezone="UTC"
        ),
        references=refs,
        activity=activity,
        isolated_worker="bwrap",
        source_only_folder=True,
        reserved_performance_opened=False,
        classification="actual_executed",
        readiness_registered=False,
    )
    atomic_json(target, proof)
    return proof
