"""Fresh V14 inventory, current qualification provenance and separate launch authorities.

The private route registry is populated by fixed organizer producers. A participant package,
an older receipt, or an unexecuted ``passed`` assertion cannot populate it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import json
import time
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
    "tests/tournament/v63",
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
            cpus=tuple(self.design["runtime"]["cpu_ids"]),
            sdk_package="t62sdk",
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
    attempts/*.json admissions) was never carried into V54/V55/V63; the review and paper_data
    call sites that import it are unreachable from the field path. Field start rests on the
    data/software/calibration routes, the conformance suite (synthetic round + paper cycle +
    append rehearsal) and the gateway preflight. Fails loudly rather than silently.
    """

    raise NotImplementedError(
        "route qualification records are not produced in the V63 lineage; see "
        "V63-FREEZE-RECEIPTS.md (field authority = data/software/calibration + check_edition + preflight)"
    )


def _authority(authorization, release, action):
    authorization = Path(authorization).absolute()
    if authorization.resolve() != authorization:
        raise ValueError("authorization must be a real path")
    record, _ = _read(authorization.parent, authorization.name)
    if record.get("schema") != "top40-v63-authorization-v1":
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
    if not isinstance(release, dict) or release.get("schema") != "top40-v63-release-v1":
        raise ValueError("not a V63 release")
    missing = [k for k in ("design", "binding", "artifacts", "identity") if k not in release]
    if missing:
        raise ValueError(f"release.json missing required keys: {missing}")
    design = release["design"]
    binding = release["binding"]
    artifacts = release["artifacts"]
    identity = release["identity"]
    synthetic = release.get("synthetic", False)
    # Pass-2 HIGH-2 / pass-4 F9: ANCHOR the file BEFORE any filesystem or design use; a
    # hand-edited release.json (identity, design, or synthetic flag) fails here first.
    from .qualification import digest as _digest
    if _digest(dict(binding=binding, artifacts=artifacts, extension=release.get("extension"),
                    synthetic=synthetic)) != identity:
        raise ValueError("release.json identity does not recompute: file was modified after sealing")
    if binding.get("design") != _digest(design):
        raise ValueError("release.json binding.design does not match the embedded design")
    ec = (design.get("data") or {}).get("evidence_class")
    if bool(synthetic) != (ec == "synthetic"):
        raise ValueError("release synthetic flag contradicts the sealed design evidence_class")
    if binding.get("evidence_class") not in (None, ec):
        raise ValueError("binding.evidence_class disagrees with the sealed design (pass-4 F9)")
    if synthetic and binding.get("classification") == "actual_executed":
        raise ValueError("synthetic release carries actual_executed classification")
    root = private_root(path, synthetic=synthetic)
    _ledger_verify(identity, binding)
    if binding.get("burned_windows"):
        snap_path = path / "registry-snapshot.json"
        if not snap_path.is_file():
            raise ValueError("release carries a burned_windows pin but no registry-snapshot.json")
        if hashlib.sha256(snap_path.read_bytes()).hexdigest() != binding["burned_windows"]:
            raise ValueError("registry-snapshot.json does not match the sealed pin: registry was "
                             "edited after this release was sealed")
    return PreparedRelease(
        path=path,
        root=root,
        design=design,
        binding=binding,
        artifacts=artifacts,
        identity=identity,
        synthetic=synthetic,
    )


SEAL_LEDGER = "tournament/top40-v63/private/seal-ledger.jsonl"


def _ledger_path():
    return ROOT / SEAL_LEDGER


def _ledger_lines():
    path = _ledger_path()
    if not path.is_file():
        return []
    return [ln for ln in path.read_text().splitlines() if ln.strip()]


def _ledger_append(identity, binding):
    """Append-only, hash-chained seal ledger (pass-3 MEDIUM-6; pass-4 F2 hardened). Serialized
    with flock; a torn FINAL line (crash mid-append) is repaired by rewriting the valid prefix,
    so a half-written seal can never lock out the edition. Mid-history breaks still raise."""
    import fcntl
    import hashlib as _hl

    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        raw = [ln for ln in fh.read().splitlines() if ln.strip()]
        prev = "GENESIS"
        valid = []
        dropped = []
        rewrote = False
        for i, ln in enumerate(raw):
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                break
            if rec.get("prev") != prev:
                last = i == len(raw) - 1
                if not (last and isinstance(rec, dict) and rec.get("identity")):
                    raise ValueError(
                        f"seal ledger chain broken at line {i} "
                        f"(identity {str(rec.get('identity'))[:12] if isinstance(rec, dict) else '?'}); "
                        "entries were deleted/reordered — recover by restoring the ledger from git "
                        "history (it is tracked) or an off-box copy, then re-run")
                # pass-5 F3: a well-formed LAST line with a foreign prev is a forked append
                # (e.g. a pre-flock writer). Re-link it: identity and pin are kept verbatim,
                # only the prev pointer is corrected; the original line is archived, never lost.
                rec = dict(rec, prev=prev, relinked_at=time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()), relinked_from=raw[i])
                ln = json.dumps(rec, sort_keys=True)
                dropped.append("RELINK:" + raw[i])
                valid.append(ln)
                prev = _hl.sha256(ln.encode()).hexdigest()
                rewrote = True
                break  # re-linked tail is the new chain head
            valid.append(ln)
            prev = _hl.sha256(ln.encode()).hexdigest()
        if len(valid) < len(raw):
            if len(valid) != len(raw) - 1:
                raise ValueError("multiple corrupt seal ledger tail lines; recover from git "
                                 "history or an off-box copy, then re-run")
            dropped.append("TORN:" + raw[len(valid)])
            rewrote = True
        if rewrote:  # persist the repaired/re-linked prefix before appending
            fh.seek(0)
            fh.truncate()
            if valid:
                fh.write("\n".join(valid) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if dropped:  # never silently: quarantine what the repair removed/re-linked
            rej = path.with_name(path.name + ".rejected")
            with open(rej, "a") as rf:
                rf.write("\n".join(dropped) + "\n")
            os.chmod(rej, 0o600)
        os.chmod(path, 0o600)
        seen = {json.loads(ln).get("identity") for ln in valid}
        if identity in seen:
            fcntl.flock(fh, fcntl.LOCK_UN)
            return  # idempotent rebuild: already recorded
        line = json.dumps(dict(prev=prev, identity=identity,
                               burned_windows=binding.get("burned_windows"),
                               sealed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                          sort_keys=True)
        fh.seek(0, 2)
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())
        fcntl.flock(fh, fcntl.LOCK_UN)


def _ledger_verify(identity, binding=None):
    """Load-time anchor (pass-4 hardened). The identity must sit in an INTACT chain PREFIX: a
    fork/corruption AFTER our own seal does not retroactively invalidate it (no edition-wide
    lockout); one BEFORE or OVER it fails closed. The recorded burned_windows must match the
    binding pin. Accident-detecting, NOT adversary-proof: anyone who can append can extend the
    chain — the external witness is git history/off-box backups of this file."""
    import hashlib as _hl

    lines = _ledger_lines()
    if not lines:
        raise ValueError(f"release {identity[:12]} sealed without a seal ledger; refusing to load")
    prev = "GENESIS"
    found_rec = None
    for i, ln in enumerate(lines):
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError as exc:
            if i == len(lines) - 1:
                break  # torn tail after everything checked: tolerated; repaired on next append
            raise ValueError(f"seal ledger line {i} corrupt ({exc}); ledger was edited") from exc
        if rec.get("prev") != prev:
            if found_rec is not None:
                break  # divergence after our seal: our lineage is intact
            raise ValueError(f"seal ledger chain broken at line {i}: entries were deleted/reordered")
        if rec.get("identity") == identity:
            found_rec = rec
        prev = _hl.sha256(ln.encode()).hexdigest()
    if found_rec is None:
        raise ValueError(
            f"release identity {identity[:12]} is absent from the seal ledger: a forged or "
            "self-consistent regenerated release.json is NOT a sealed release"
        )
    if binding is not None and "burned_windows" in found_rec:
        if found_rec.get("burned_windows") != binding.get("burned_windows"):
            raise ValueError("seal ledger's burned_windows pin disagrees with the release binding")


def _registry_snapshot_bytes():
    from .qualification import BURNED_REGISTRY
    path = ROOT / BURNED_REGISTRY
    return path.read_bytes() if path.is_file() else None


def prepare_release(*, inventory, kit, generation, exposures, calibration, toolchain, design, extension=None):
    """Build a fresh V14 release from qualified artifacts."""
    design = validate_design(design)
    # C1 (adversarial review): no edition may be sealed on a burned window. Synthetic canaries
    # run on fixture calendars and are exempt; every real release must pass the registry check.
    from .design import sealed_window_authority
    offenders = sealed_window_authority(design)
    if offenders:
        raise ValueError("SEALED WINDOW BURNED — refusing to build release:\n  " + "\n  ".join(offenders))
    synthetic = design["data"]["evidence_class"] == "synthetic"
    root_base = ROOT / "tournament/top40-v63/private/canaries" if synthetic else ROOT / "state/top40v63"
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
        # pass-3 LOW: reports must state their real evidence class, not a collapsed label.
        evidence_class=design["data"]["evidence_class"],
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
        schema="top40-v63-release-v1",
        binding=binding,
        design=design,
        artifacts=artifacts,
        extension=extension,
        # pass-3 MEDIUM-5: the synthetic flag itself belongs INSIDE the sealed identity.
        identity=digest(dict(binding=binding, artifacts=artifacts, extension=extension,
                             synthetic=design["data"]["evidence_class"] == "synthetic")),
        synthetic=design["data"]["evidence_class"] == "synthetic",
    )
    release_path = root / release["identity"]
    # V63 I2: idempotent rebuild. Re-running a build whose computed identity already exists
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
            # pass-4 F1: registry-snapshot.json left by a crash between snapshot-write and
            # release.json is OUR OWN partial seal — the rebuild below rewrites it
            # deterministically. Anything else remains a hard stop.
            foreign = sorted(str(x.name) for x in release_path.iterdir()
                             if x.name != "registry-snapshot.json")
            if foreign:
                raise FileExistsError(
                    f"release dir {release_path} holds unreleased material {foreign[:6]} with no "
                    "release.json; investigate provenance before rebuilding (never silently adopted)"
                )
    release_path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(release_path, 0o700)  # pass-2 LOW: adopted pre-existing dirs get tightened
    # pass-3 HIGH: the registry that authorized THIS seal is snapshotted byte-for-byte next to
    # release.json; binding.burned_windows (inside the sealed identity) is its digest, so the
    # snapshot can neither be quietly rewritten nor deleted.
    snap = _registry_snapshot_bytes()
    if snap is not None and binding.get("burned_windows"):
        snap_path = release_path / "registry-snapshot.json"
        # pass-4 F7: snapshot must BE the bytes the binding digested; a registry append in the
        # middle of this seal aborts before anything is written — the operator re-runs.
        if hashlib.sha256(snap).hexdigest() != binding["burned_windows"]:
            raise ValueError("registry changed mid-seal; nothing was written — re-run the build")
        if snap_path.exists():
            if snap_path.read_bytes() != snap:
                raise ValueError("registry-snapshot.json differs from the live registry mid-seal")
        else:
            snap_path.write_bytes(snap)
            snap_path.chmod(0o600)
    _ledger_append(release["identity"], binding)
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
        # The record machinery behind these routes never existed in the V54/V55/V63 lineage
        # (paper_data has no qualify_release; review expects producer records the CLI never
        # writes). Field authority in this lineage is data/software/calibration + conformance
        # + preflight; do not silently half-run these. See V63-FREEZE-RECEIPTS.md.
        raise NotImplementedError(f"route {route} is not implemented in the V63 lineage")
    elif route == "native":
        from .native_qualification import qualify_provider
        return qualify_provider(release, team=team, authorization=authorization)
    else:
        raise ValueError(f"unknown route: {route}")