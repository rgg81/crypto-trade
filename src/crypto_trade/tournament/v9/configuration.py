"""Load explicit V9 roots and bind the complete kit/runtime/data identities."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import jail
from .artifacts import digest
from .broker import WorkerSpec
from .cpu_budget import available_cpus
from .export import verify_kit
from .partitions import WindowPlan
from .platform import EvaluationService
from .store import CausalStore


def load_service(path):
    path = Path(path).absolute()
    settings = json.loads(path.read_text())
    if settings.get("schema") != "top40-v9-organizer-v1":
        raise ValueError("a V9 organizer configuration is required")
    cpus = available_cpus()

    def root(key):
        value = Path(settings[key])
        if not value.is_absolute():
            value = path.parent / value
        return value.absolute()

    windows = WindowPlan(**json.loads(root("windows").read_text()))
    data = root("data")
    kind = json.loads((data / "manifest.json").read_text())["kind"]
    store = CausalStore.open(data, verify="appendlog" if kind == "forward" else True)
    kit = root("kit")
    kit_id = verify_kit(kit)
    synthetic = settings.get("synthetic", False)
    if type(synthetic) is not bool:
        raise ValueError("synthetic mode must be explicit")
    python = root("python")
    if json.loads((kit / "manifest.json").read_text())["python"] != str(python):
        raise ValueError("kit launcher and pinned participant interpreter differ")
    if synthetic:
        runtime_identity = digest(dict(kind="synthetic", python=str(python), kit=kit_id))
    else:
        pin = root("toolchain")
        toolchain = json.loads(pin.read_text())
        cli = Path(toolchain["cli"]["path"])
        jail.verify_pinned_cli(cli, version=toolchain["cli"]["version"], toolchain=pin)
        jail.verify_runtime_release(cli, version=toolchain["cli"]["version"], toolchain=pin)
        if not toolchain.get("tool_inventory_sha256"):
            raise ValueError("fresh native-tool inventory evidence is missing")
        current = jail.venv_report(python.parent.parent)
        if current != toolchain["venv"]:
            raise ValueError("participant interpreter or dependency inventory changed")
        runtime_identity = digest(
            dict(toolchain=hashlib.sha256(pin.read_bytes()).hexdigest(), kit=kit_id, python=current)
        )
    host = root("root")
    if any(
        "top40-v8" in str(parent) or "top40v8" in str(parent) for parent in (host, *host.parents)
    ):
        raise ValueError("V9 persistent roots cannot target a prior edition")
    worker = WorkerSpec(python, kit, "plain" if synthetic else "bwrap", cpus=cpus)
    service = EvaluationService(
        host,
        store=store,
        windows=windows,
        worker=worker,
        runtime_identity=runtime_identity,
        synthetic=synthetic,
        provenance_receipt=root("provenance") if settings.get("provenance") else None,
        base_generation=root("base_generation") if settings.get("base_generation") else None,
        freshness_receipt=root("freshness") if settings.get("freshness") else None,
    )
    for key in ("toolchain", "evidence_root"):
        if key in settings:
            settings[key] = str(root(key))
    return service, settings
