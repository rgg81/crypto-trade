"""Fresh V14 inventory, current qualification provenance and separate launch authorities.

The private route registry is populated by fixed organizer producers. A participant package,
an older receipt, or an unexecuted ``passed`` assertion cannot populate it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import json
import os
import stat
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import canonical, digest, atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.snapshot import _fsync
from crypto_trade.tournament.v9.store import CausalStore

from .design import validate_design
from .evidence import _read, _write_once
from .export import verify_kit
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity, integrity_prefix_store, _burned_registry_digest
from .runtime import ROOT, require_runtime

ARTIFACTS = {"kit", "generation", "exposures", "calibration", "toolchain"}
COMMON_ROUTES = ("data", "software", "calibration", "paper_route", "independent_review")
PRODUCERS = dict(
    data=("data", "qualify_release"),
    software=("release", "qualify_software"),
    calibration=("calibration", "qualify_release"),
    independent_review=("review", "qualify_release"),
    native=("native", "qualify_provider"),
    paper_route=("paper_data", "qualify_release"),
)
SOFTWARE_TEST_PATHS = (
    "tests/tournament/v16",
    "tests/tournament/v58",
    "tests/tournament/v9/test_execution.py",
    "tests/tournament/v9/test_host_and_workflow.py",
    "tests/tournament/v9/test_ipc_mailbox.py",
    "tests/tournament/v9/test_inherited_snapshot.py",
    "tests/tournament/v9/test_inherited_source_review.py",
    "tests/tournament/v9/test_native_qualification.py",
    "tests/tournament/v9/test_runtime_qualification.py",
    "tests/tournament/v9/test_resource_epoch.py",
    "tests/tournament/v9/test_resource_snapshots.py",
    "tests/tournament/v9/test_context_efficiency.py",
    "tests/tournament/v9/test_context_maintenance.py",
    "tests/tournament/v9/test_pipeline_parameters.py",
    "tests/tournament/v10/test_inner.py",
    "tests/tournament/v10/test_execution_layer.py",
    "tests/tournament/v10/test_native_ledger.py",
    "tests/tournament/v10/test_recovery.py",
    "tests/tournament/v11/test_budgets.py",
    "tests/tournament/v12/test_budgets.py",
)


def artifact(entry, *, synthetic=False):
    if type(entry) is not dict or set(entry) != {"path", "sha256"}:
        raise ValueError("an exact private artifact path and digest are required")
    path = private_root(entry["path"], synthetic=synthetic)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("V14 release artifacts must be regular real files without aliases")
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != entry["sha256"]:
        raise ValueError("release artifact changed after its original qualification")
    return path


def criterion_identity(design):
    """Pin every consequential criterion, but not the data instance.

    The generation identity and the store's coverage extent are instance facts, not criteria: a
    byte-identical-prefix extension changes both yet leaves the policy (market, evidence class, prior
    exposure, calendar windows, universe rule, costs) untouched, so it inherits the calibration binding.
    The release proves the inheritance with a declared extension; this identity alone must not admit an
    arbitrary refetched generation.
    """

    criteria = json.loads(canonical(design))
    criteria.pop("calibration")
    criteria.pop("state")
    if criteria["evidence_policy"] is not None:
        criteria["evidence_policy"].pop("calibration")
    if criteria["data"] is not None:
        criteria["data"].pop("identity", None)
        criteria["data"].pop("coverage", None)
    return digest(criteria)


@dataclasses.dataclass(frozen=True)
class PreparedRelease:
    path: Path
    root: Path
    design: dict
    binding: dict
    artifacts: dict
    identity: str
    synthetic: bool
    extension: dict | None = None

    @property
    def store(self):
        """Open the causal store from the generation artifact."""
        from crypto_trade.tournament.v9.store import CausalStore
        gen_entry = self.artifacts.get("generation")
        if gen_entry is None:
            raise ValueError("release missing generation artifact")
        # gen_entry["path"] points to manifest.json, need its parent directory
        gen_root = Path(gen_entry["path"]).parent
        return CausalStore.open(gen_root)

    @property
    def policy(self):
        """Get the engine policy from design."""
        from .policy import engine_policy
        return engine_policy(self.design)

    @property
    def worker(self):
        """The reviewed V14 worker for this release's kit and toolchain."""
        from crypto_trade.tournament.v9.broker import WorkerSpec

        kit = artifact(self.artifacts["kit"], synthetic=self.synthetic).parent
        python = (
            ROOT / ".venv/bin/python"
            if self.synthetic
            else artifact(self.artifacts["toolchain"], synthetic=False).parent / "venv/bin/python"
        )
        return WorkerSpec(
            python=python,
            sdk_parent=kit,
            sandbox="plain" if self.synthetic else "bwrap",
            cpus=(18,),
            sdk_package="t58sdk",
        )

    def status(self):
        return dict(
            ready=all(a is not None for a in self.artifacts.values()),
            artifacts=self.artifacts,
            identity=self.identity,
            classification="synthetic" if self.synthetic else "actual_executed",
        )

    def verify(self):
        for name, entry in self.artifacts.items():
            artifact(entry, synthetic=self.synthetic)
        if self.design["calibration"] is not None:
            from .calibration import qualify_release
            qualify_release(self)
        if self.synthetic:
            from .synthetic import rehearse
            rehearse(self.root / "synthetic-calibration", phase="development")


def _verify_route(release, name, value):
    """Route-qualification record verification is not part of this lineage.

    The V13-era `top40-v13-route-qualification-v1` record machinery (PRODUCERS registry,
    attempts/*.json admissions) was never carried into V54/V55/V58; the review and paper_data
    call sites that import it are unreachable from the field path. Field start rests on the
    data/software/calibration routes, the conformance suite (synthetic round + paper cycle +
    append rehearsal) and the gateway preflight. Fails loudly rather than silently.
    """

    raise NotImplementedError(
        "route qualification records are not produced in the V58 lineage; see "
        "V58-FREEZE-RECEIPTS.md (field authority = data/software/calibration + check_edition + preflight)"
    )


def _authority(authorization, release, action):
    authorization = Path(authorization).absolute()
    if authorization.resolve() != authorization:
        raise ValueError("authorization must be a real path")
    record, _ = _read(authorization.parent, authorization.name)
    if record.get("schema") != "top40-v58-authorization-v1":
        raise ValueError("authorization must be V14-native")
    if record.get("release") != release.identity:
        raise ValueError("authorization binds a different release")
    if action not in record.get("actions", []):
        raise ValueError(f"authorization does not permit {action}")
    return record


def _authorize(authorization, release, action):
    return _authority(authorization, release, action)


def require_admission(release_path, authorization, *, team, binding):
    """Verify admission authority for a V14 research round."""
    from .release import load_release, _authority
    release = load_release(Path(release_path))
    return _authority(authorization, release, f"run_v14_research_{team}")


def load_release(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError("release path must be a real absolute path")
    release_file = path / "release.json"
    if not release_file.exists():
        raise ValueError("release.json not found")
    release, _ = _read(release_file.parent, release_file.name)
    if release.get("schema") != "top40-v58-release-v1":
        raise ValueError("not a V14 release")
    root = private_root(path, synthetic=release.get("synthetic", False))
    design = release["design"]
    binding = release["binding"]
    artifacts = release["artifacts"]
    identity = release["identity"]
    synthetic = release.get("synthetic", False)
    # Pass-2 HIGH-2: load_release must ANCHOR the file, not trust it. Recompute the sealed
    # identity and the design-in-binding equality; a hand-edited release.json (e.g. flipping
    # evidence_class to escape the burned-window gate) fails here, at every consumer.
    from .qualification import digest as _digest
    if _digest(dict(binding=binding, artifacts=artifacts, extension=release.get("extension"))) != identity:
        raise ValueError("release.json identity does not recompute: file was modified after sealing")
    if binding.get("design") != _digest(design):
        raise ValueError("release.json binding.design does not match the embedded design")
    return PreparedRelease(
        path=path,
        root=root,
        design=design,
        binding=binding,
        artifacts=artifacts,
        identity=identity,
        synthetic=synthetic,
    )


def prepare_release(*, inventory, kit, generation, exposures, calibration, toolchain, design, extension=None):
    """Build a fresh V14 release from qualified artifacts."""
    design = validate_design(design)
    # C1 (adversarial review): no edition may be sealed on a burned window. Synthetic canaries
    # run on fixture calendars and are exempt; every real release must pass the registry check.
    if design["data"]["evidence_class"] != "synthetic":
        from .design import sealed_window_freshness

        offenders = sealed_window_freshness(design)
        if offenders:
            raise ValueError("SEALED WINDOW BURNED — refusing to build release:\n  " + "\n  ".join(offenders))
    synthetic = design["data"]["evidence_class"] == "synthetic"
    root_base = ROOT / "tournament/top40-v58/private/canaries" if synthetic else ROOT / "state/top40v58"
    root = private_root(root_base / digest(design), synthetic=synthetic)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    binding = dict(
        design=digest(design),
        source=kit["source"],
        configuration=kit["configuration"],
        data=generation["identity"],
        implementation=implementation_identity(),
        # Pass-2 HIGH-4: pin WHICH burned-window registry authorized this seal.
        burned_windows=_burned_registry_digest(),
        classification="synthetic" if design["data"]["evidence_class"] == "synthetic" else "actual_executed",
    )
    artifacts = dict(
        kit=dict(path=kit["path"], sha256=kit["sha256"]),
        generation=dict(path=generation["path"], sha256=generation["sha256"]),
        exposures=dict(path=exposures["path"], sha256=exposures["sha256"]) if exposures else None,
        calibration=dict(path=calibration["path"], sha256=calibration["sha256"]) if calibration else None,
        toolchain=dict(path=toolchain["path"], sha256=toolchain["sha256"]),
    )
    for name, entry in artifacts.items():
        if entry is not None and "path" not in entry:
            raise ValueError(f"artifact {name} missing path")
    if extension is not None:
        if extension.get("child_id") != generation["identity"]:
            raise ValueError("the declared extension's child must be the release generation")
        if not extension.get("verified") or not extension.get("prefix_hash"):
            raise ValueError("a release extension must carry a verified byte-identical-prefix proof")
    release = dict(
        schema="top40-v58-release-v1",
        binding=binding,
        design=design,
        artifacts=artifacts,
        extension=extension,
        identity=digest(dict(binding=binding, artifacts=artifacts, extension=extension)),
        synthetic=design["data"]["evidence_class"] == "synthetic",
    )
    release_path = root / release["identity"]
    # V58 I2: idempotent rebuild. Re-running a build whose computed identity already exists
    # is a RESUME, not an error (V56 lost reveal time to FileExistsError mid-rebuild chains).
    # Reuse only on byte-identical release.json; a DIFFERENT payload under the same identity
    # path would be an integrity violation and must fail loudly.
    existing = release_path / "release.json"
    if release_path.exists():
        if existing.is_file():
            if json.loads(existing.read_text()) == release:
                pass  # identical sealed release already present: resume
            else:
                raise FileExistsError(
                    f"release {release_path} already sealed with DIFFERENT content; refusing to overwrite"
                )
        else:
            foreign = sorted(str(x.name) for x in release_path.iterdir())
            if foreign:
                raise FileExistsError(
                    f"release dir {release_path} holds unreleased material {foreign[:6]} with no "
                    "release.json; investigate provenance before rebuilding (never silently adopted)"
                )
    release_path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(release_path, 0o700)  # pass-2 LOW: adopted pre-existing dirs get tightened
    atomic_json(release_path / "release.json", release)
    return PreparedRelease(
        path=release_path,
        root=root,
        design=design,
        binding=binding,
        artifacts=artifacts,
        identity=release["identity"],
        synthetic=release["synthetic"],
        extension=extension,
    )


def qualify_software(release):
    """Run the fixed V14 software qualification suite."""
    require_runtime()
    if release.synthetic:
        return dict(status="synthetic", note="software qualification skipped for synthetic release")
    result = subprocess.run(
        ["uv", "run", "pytest", "-m", "not parity", "--tb=short", *SOFTWARE_TEST_PATHS],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    return dict(
        status="passed" if result.returncode == 0 else "failed",
        returncode=result.returncode,
        stdout=result.stdout[-10000:],
        stderr=result.stderr[-10000:],
    )


def qualify_route(release, route, *, team=None, authorization=None):
    """Qualify a specific V14 execution route."""
    require_runtime()
    if route == "data":
        from .data import import_public_generation
        from pathlib import Path
        import shutil
        import stat
        data_dest = release.root / "data"
        data_dest.mkdir(parents=True, exist_ok=True, mode=0o700)
        generation = import_public_generation(
            Path(release.artifacts["generation"]["path"]),
            data_dest,
            design=release.design,
            synthetic=release.synthetic,
        )
        return dict(status="passed", generation=str(generation))
    elif route == "software":
        return qualify_software(release)
    elif route == "calibration":
        from .calibration import qualify_release as cal_qualify
        return cal_qualify(release, team=team, authorization=authorization)
    elif route in ("paper_route", "independent_review"):
        # The record machinery behind these routes never existed in the V54/V55/V58 lineage
        # (paper_data has no qualify_release; review expects producer records the CLI never
        # writes). Field authority in this lineage is data/software/calibration + conformance
        # + preflight; do not silently half-run these. See V58-FREEZE-RECEIPTS.md.
        raise NotImplementedError(f"route {route} is not implemented in the V58 lineage")
    elif route == "native":
        from .native_qualification import qualify_provider
        return qualify_provider(release, team=team, authorization=authorization)
    else:
        raise ValueError(f"unknown route: {route}")