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
from .release import ARTIFACTS, implementation_identity, load_release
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
            schema="top40-v11-preparation-v1",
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
        raise ValueError("supply the complete current V11 dependency inventory")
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
    request = json.loads(private_root(authorization).read_text())
    if (
        request.get("action") != "open_v11_" + phase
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
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t11sdk"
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
