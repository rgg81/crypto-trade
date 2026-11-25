"""Fresh V13 inventory, current qualification provenance and separate launch authorities.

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

from crypto_trade.tournament.v9.artifacts import canonical, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.snapshot import _fsync
from crypto_trade.tournament.v9.store import CausalStore

from .design import validate_design
from .evidence import _read, _write_once
from .export import verify_kit
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity, integrity_prefix_store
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
    "tests/tournament/v13",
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
            raise ValueError("V13 release artifacts must be regular real files without aliases")
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != entry["sha256"]:
        raise ValueError("release artifact changed after its original qualification")
    return path


def criterion_identity(design):
    """Avoid a circular calibration hash while pinning every consequential criterion."""
    criteria = json.loads(canonical(design))
    criteria.pop("calibration")
    criteria.pop("state")
    if criteria["evidence_policy"] is not None:
        criteria["evidence_policy"].pop("calibration")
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

    @property
    def policy(self):
        return engine_policy(self.design)

    @property
    def worker(self):
        return _worker(self.artifacts, synthetic=self.synthetic)

    @property
    def store(self):
        return CausalStore.open(
            artifact(self.artifacts["generation"], synthetic=self.synthetic).parent
        )

    def verify(self):
        require_runtime()
        validate_design(self.design, require_frozen=not self.synthetic)
        if set(self.artifacts) != ARTIFACTS:
            raise ValueError("a complete fresh V13 dependency inventory is required")
        for entry in self.artifacts.values():
            artifact(entry, synthetic=self.synthetic)
        if not self.synthetic:
            from .toolchain import verify

            pin = artifact(self.artifacts["toolchain"], synthetic=False)
            if pin != Path.home() / ".top40v13-stage/toolchain.json":
                raise ValueError("actual strategy workers require the own clean V13 stage runtime")
            verify(json.loads(pin.read_text()), pin.parent, design=self.design, synthetic=False)
        if verify_kit(Path(self.artifacts["kit"]["path"]).parent, design=self.design) is None:
            raise ValueError("V13 standalone kit qualification is missing")
        expected = dict(
            design=digest(self.design),
            data=self.design["data"]["identity"],
            implementation=implementation_identity(worker=self.worker, policy=self.policy),
            classification="synthetic" if self.synthetic else "actual_executed",
        )
        if expected != self.binding:
            raise ValueError(
                "release implementation, environment, kit, policy or data binding changed"
            )
        if self.store.id != self.binding["data"]:
            raise ValueError("the V13 data generation differs from its release inventory")
        from .exposure import verify

        verify(
            self.root / "exposure",
            prefix=self.artifacts["exposures"],
            binding=self.binding,
            synthetic=self.synthetic,
        )

    def status(self, *, team=None):
        self.verify()
        teams = [entry["team"] for entry in self.design["roster"]["assignments"]]
        if team is not None and team not in teams:
            raise ValueError("unknown selected V13 team")
        required = list(COMMON_ROUTES) + [
            "native:" + value for value in (teams if team is None else [team])
        ]
        gates = {}
        for name in required:
            relative = "qualified/" + name.replace(":", "-") + ".json"
            try:
                value, _ = _read(self.root, relative)
            except FileNotFoundError:
                gates[name] = dict(status="not_run", reason="no current canonical route execution")
                continue
            _verify_route(self, name, value)
            gates[name] = dict(status=value["status"], scope=value["scope"], identity=digest(value))
            if name == "paper_route" and value["status"] == "passed" and not self.synthetic:
                from .paper_data import qualification_preflight

                reason = qualification_preflight(self)
                if reason is not None:
                    gates[name].update(
                        status="not_run", qualification_status="passed", reason=reason
                    )
        ready = all(value["status"] == "passed" for value in gates.values())
        return dict(
            edition="top40-v13",
            release=self.identity,
            ready=ready,
            selected_team=team,
            complete_field=team is None,
            gates=gates,
            activation_authorized=False,
            statistical_eligibility=False,
            user_selection=False,
            service_health=None,
            forward_observations=None,
        )


def prepare_release(root, *, design, artifacts, synthetic=False):
    require_runtime()
    design = validate_design(design, require_frozen=not synthetic)
    if (design["data"]["evidence_class"] == "synthetic") != synthetic:
        raise ValueError("release classification must match the data evidence class")
    root = private_root(root, synthetic=synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if set(artifacts) != ARTIFACTS:
        raise ValueError("supply the complete V13 dependency inventory")
    for entry in artifacts.values():
        artifact(entry, synthetic=synthetic)
    worker = _worker(artifacts, synthetic=synthetic)
    binding = dict(
        design=digest(design),
        data=design["data"]["identity"],
        implementation=implementation_identity(worker=worker, policy=engine_policy(design)),
        classification="synthetic" if synthetic else "actual_executed",
    )
    value = dict(
        schema="top40-v13-prepared-release-v1",
        root=str(root),
        design=design,
        artifacts=artifacts,
        binding=binding,
        synthetic=synthetic,
        dependency_lock=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
    )
    if (root / "release.json").exists():
        if _read(root, "release.json")[0] != value:
            raise ValueError("a prepared release cannot replace its original dependency inventory")
    else:
        _write_once(root, "release.json", value)
    release = load_release(root / "release.json")
    from .exposure import initialize

    initialize(
        root / "exposure", prefix=artifacts["exposures"], binding=binding, synthetic=synthetic
    )
    release.verify()
    return release


def _worker(artifacts, *, synthetic):
    kit = artifact(artifacts["kit"], synthetic=synthetic).parent
    python = (
        ROOT / ".venv/bin/python"
        if synthetic
        else artifact(artifacts["toolchain"], synthetic=False).parent / "venv/bin/python"
    )
    return WorkerSpec(
        python, kit, "plain" if synthetic else "bwrap", cpus=(18,), sdk_package="t13sdk"
    )


def load_release(path):
    path = Path(path).absolute()
    if path != path.resolve():
        raise ValueError("release path cannot contain traversal or symlink aliases")
    raw, _ = _read(path.parent, path.name)
    if (
        type(raw) is not dict
        or set(raw)
        != {"schema", "root", "design", "artifacts", "binding", "synthetic", "dependency_lock"}
        or raw["schema"] != "top40-v13-prepared-release-v1"
        or type(raw["synthetic"]) is not bool
    ):
        raise ValueError("a fresh V13 prepared inventory is required")
    root = private_root(raw["root"], synthetic=raw["synthetic"])
    if (
        root != path.parent
        or raw["dependency_lock"] != hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest()
    ):
        raise ValueError("release root or own locked dependency environment changed")
    return PreparedRelease(
        path,
        root,
        validate_design(raw["design"]),
        raw["binding"],
        raw["artifacts"],
        digest(raw),
        raw["synthetic"],
    )


def _verify_route(release, name, value):
    expected = {
        "schema",
        "release",
        "binding",
        "route",
        "producer",
        "started_at",
        "completed_at",
        "status",
        "scope",
        "artifacts",
        "result",
        "attempt_sha256",
    }
    if (
        type(value) is not dict
        or set(value) != expected
        or value["schema"] != "top40-v13-route-qualification-v1"
        or value["release"] != release.identity
        or value["binding"] != release.binding
        or value["route"] != name
        or value["status"] not in ("passed", "failed", "not_run")
        or type(value["result"]) is not dict
        or any(value[key] != value["result"].get(key) for key in ("status", "scope", "artifacts"))
    ):
        raise ValueError(
            "route qualification differs from the fresh release or executable identity"
        )
    kind = name.split(":", 1)[0]
    module_name, entrypoint = PRODUCERS[kind]
    module = importlib.import_module("crypto_trade.tournament.v13." + module_name)
    producer = dict(
        module=module.__name__,
        entrypoint=entrypoint,
        sha256=hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest(),
    )
    if value["producer"] != producer or not callable(getattr(module, entrypoint, None)):
        raise ValueError("qualification was not produced by the current fixed V13 route")
    attempt, actual = _read(release.root, "attempts/" + name.replace(":", "-") + "-started.json")
    if (
        actual != value["attempt_sha256"]
        or attempt.get("release") != release.identity
        or attempt.get("binding") != release.binding
        or attempt.get("producer") != producer
        or attempt.get("started_at") != value["started_at"]
        or attempt.get("route") != name
    ):
        raise ValueError("qualification lacks its original durable execution admission")
    if not value["artifacts"]:
        raise ValueError("raw executable qualification evidence is required")
    for entry in value["artifacts"]:
        artifact(entry, synthetic=release.synthetic)
    start, end = (datetime.fromisoformat(value[key]) for key in ("started_at", "completed_at"))
    if (
        start.utcoffset() is None
        or end.utcoffset() is None
        or start > end
        or end > datetime.now(UTC)
    ):
        raise ValueError("qualification execution clocks are invalid")
    if kind == "native" and (
        value["scope"] != "actual_isolated_provider_and_cli"
        or value["result"].get("classification") != "actual_executed"
    ):
        raise ValueError("synthetic work cannot qualify an actual provider or participant jail")
    if kind == "calibration" and value["scope"] != "frozen_field_evidence_gates":
        raise ValueError(
            "estimator-only calibration cannot qualify the complete frozen gate family"
        )
    if kind == "software" and value["result"].get("qualification_tests") != _software_inventory():
        raise ValueError("the qualified V13 test program or real-path guards changed")


def qualify_route(release_path, route, *, team=None, authorization=None):
    """Invoke a fixed current producer; no CLI accepts supplied passing results or callbacks."""
    release = load_release(release_path)
    release.verify()
    if route not in PRODUCERS or route == "native" and team is None:
        raise ValueError("declare a supported current qualification route and selected team")
    if team is not None and (
        route != "native"
        or team not in {entry["team"] for entry in release.design["roster"]["assignments"]}
    ):
        raise ValueError("only a declared native qualification takes an assigned V13 team")
    name = route if team is None else route + ":" + team
    target = "qualified/" + name.replace(":", "-") + ".json"
    if (release.root / target).exists():
        value, _ = _read(release.root, target)
        _verify_route(release, name, value)
        return value
    reason = _qualification_preflight(release, route, team=team, authorization=authorization)
    if reason is not None:
        return dict(
            schema="top40-v13-route-preflight-v1",
            release=release.identity,
            binding=release.binding,
            route=name,
            status="not_run",
            reason=reason,
            execution_admitted=False,
            artifacts=[],
            readiness_evidence=False,
        )
    module_name, entrypoint = PRODUCERS[route]
    module = importlib.import_module("crypto_trade.tournament.v13." + module_name)
    producer = getattr(module, entrypoint, None)
    if not callable(producer):
        raise ValueError("current executable qualification producer is not yet implemented")
    started = datetime.now(UTC).isoformat()
    producer_identity = dict(
        module=module.__name__,
        entrypoint=entrypoint,
        sha256=hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest(),
    )
    attempt = dict(
        schema="top40-v13-route-admission-v1",
        release=release.identity,
        binding=release.binding,
        route=name,
        producer=producer_identity,
        started_at=started,
    )
    _write_once(release.root, "attempts/" + name.replace(":", "-") + "-started.json", attempt)
    result = producer(release, team=team, authorization=authorization)
    release.verify()
    value = dict(
        schema="top40-v13-route-qualification-v1",
        release=release.identity,
        binding=release.binding,
        route=name,
        producer=producer_identity,
        started_at=started,
        completed_at=datetime.now(UTC).isoformat(),
        status=result["status"],
        scope=result["scope"],
        artifacts=result["artifacts"],
        result=result,
        attempt_sha256=digest(attempt),
    )
    _verify_route(release, name, value)
    _write_once(release.root, target, value)
    return value


def _qualification_preflight(release, route, *, team, authorization):
    """Absent prerequisites never consume an immutable execution or a paid attempt."""
    if route == "native":
        if release.synthetic:
            raise PermissionError("synthetic releases cannot qualify an actual provider")
        authority = _authority(authorization, release, "qualify_v13_provider")
        if team not in authority.get("teams", []):
            raise PermissionError("provider qualification exceeds the selected-team authority")
        common = release.status(team=team)["gates"]
        if any(common[name]["status"] != "passed" for name in COMMON_ROUTES):
            return "complete current common qualifications before admitting a paid canary"
        pin = artifact(release.artifacts["toolchain"], synthetic=False)
        if not json.loads(pin.read_text()).get("tool_inventory_sha256"):
            return "capture fresh no-provider inventory before freezing this release"
    elif route == "independent_review":
        if not (release.root / "independent-review/review.json").exists():
            return "complete the current independent substantive review before admission"
        if not (release.root / "qualified/software.json").exists():
            return "complete current executed software qualification before review admission"
        software, _ = _read(release.root, "qualified/software.json")
        _verify_route(release, "software", software)
        if software["status"] != "passed":
            return "current executed software qualification must pass before review admission"
    elif route == "data" and not release.synthetic:
        generation = artifact(release.artifacts["generation"], synthetic=False).parent
        if not (generation.parent / "imports" / (release.binding["data"] + ".json")).exists():
            return "retain the original independent V13 public-feed import provenance first"
    elif route == "paper_route":
        from .paper_data import qualification_preflight

        return qualification_preflight(release)
    return None


def qualify_data(release, **_):
    store = release.store
    coverage = release.design["data"]["coverage"]
    actual = store.manifest
    if pd_time(actual["start"]) > pd_time(coverage["start"]) or pd_time(actual["end"]) < pd_time(
        coverage["end"]
    ):
        raise ValueError("actual retained feeds do not cover the declared V13 account history")
    return dict(
        status="passed",
        scope="fresh_generation_deep_integrity_and_coverage",
        artifacts=[release.artifacts["generation"], release.artifacts["exposures"]],
        data=store.id,
        prior_exposure=release.design["data"]["prior_exposure"],
        dataset_freshness_claim=False,
        complete_causal_route_qualified=False,
    )


def pd_time(value):
    from .design import utc

    return utc(value)


def qualify_software(release, **_):
    """Execute current V13 engineering routes on generated inputs, without paid model calls."""
    output = release.root / "software-execution"
    output.mkdir(mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix="v13-software-validation-"))
    command = [
        str(ROOT / ".venv/bin/python"),
        "-m",
        "pytest",
        "--import-mode=importlib",
        *SOFTWARE_TEST_PATHS,
        "-q",
        "--junitxml=" + str(temporary / "junit.xml"),
    ]
    inventory = _software_inventory()
    result = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=1800, check=False)
    if _software_inventory() != inventory:
        raise ValueError("qualification test inputs changed during execution")
    entries = []
    for name, data in (("stdout.txt", result.stdout), ("stderr.txt", result.stderr)):
        entries.append(_software_artifact(output, name, data))
    if (temporary / "junit.xml").exists():
        entries.append(
            _software_artifact(output, "junit.xml", (temporary / "junit.xml").read_bytes())
        )
    if result.returncode == 0 and not release.synthetic:
        prefix = integrity_prefix_store(
            release.store,
            start=release.design["evaluation"]["folds"][0]["start"],
            end=release.design["calendar"]["development"]["end"],
            root=ROOT / "data/top40v13/integrity-prefix-cache",
            classification=release.binding["classification"],
        )
        entries.append(
            _software_artifact(
                output,
                "integrity-prefix.json",
                canonical(
                    dict(
                        data=release.store.id,
                        generation=str(prefix.root),
                        identity=prefix.id,
                        cut=prefix.cut.isoformat(),
                        account_or_learned_state=False,
                    )
                ),
            )
        )
    _fsync(output)
    return dict(
        status="passed" if result.returncode == 0 else "failed",
        scope="current_synthetic_causal_recovery_publication_paper_engineering",
        artifacts=entries,
        command=command,
        returncode=result.returncode,
        real_provider_qualified=False,
        real_market_qualified=False,
        qualification_tests=inventory,
    )


def _software_artifact(root, name, body):
    path = root / name
    with path.open("xb") as stream:
        stream.write(body)
        stream.flush()
        os.fchmod(stream.fileno(), 0o400)
        os.fsync(stream.fileno())
    return dict(path=str(path), sha256=hashlib.sha256(body).hexdigest())


def _software_inventory():
    paths = {
        *(ROOT / "tests/tournament").rglob("*.py"),
        *(ROOT / "tests/fixtures").rglob("*.py"),
        ROOT / "tests/conftest.py",
        ROOT / "tests/tournament/conftest.py",
        ROOT / "tests/fixtures/top40v9/real_paths.py",
        ROOT / "tests/fixtures/top40v8/real_paths.py",
    }
    return {
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
        if path.is_file()
    }


def _authority(path, release, action):
    value, _ = _read(private_root(path, synthetic=release.synthetic).parent, Path(path).name)
    if (
        value.get("schema") != "top40-v13-authorization-v1"
        or value.get("release") != release.identity
        or value.get("action") != action
        or value.get("user_authorized") is not True
        or not isinstance(value.get("user_words"), str)
        or not value["user_words"].strip()
    ):
        raise PermissionError("the exact fresh V13 action requires its recorded user authority")
    return value


def require_admission(release_path, authorization_path, *, team, binding):
    release = load_release(release_path)
    if release.synthetic or binding != release.binding:
        raise PermissionError("synthetic or different releases cannot authorize actual research")
    request = _authority(authorization_path, release, "start_v13_research")
    if team not in request.get("teams", []) or not release.status(team=team)["ready"]:
        raise PermissionError("selected V13 team lacks current qualification or launch authority")
    return release


def require_paper(
    release_path,
    authorization_path,
    *,
    team,
    candidate,
    historical_identity,
    binding,
    selection_identity,
):
    release = load_release(release_path)
    if release.synthetic or {key: binding.get(key) for key in release.binding} != release.binding:
        raise PermissionError("synthetic or different releases cannot authorize actual paper")
    request = _authority(authorization_path, release, "activate_v13_paper")
    expected = dict(
        team=team,
        candidate=candidate,
        historical_identity=historical_identity,
        selection_identity=selection_identity,
    )
    if (
        any(request.get(key) != value for key, value in expected.items())
        or not release.status(team=team)["ready"]
    ):
        raise PermissionError(
            "paper selection and exact continuous-account launch authority are required"
        )
    eligibility, _ = _read(release.root, f"paper-eligible/{team}/{candidate}.json")
    if (
        eligibility.get("schema") != "top40-v13-paper-eligibility-v1"
        or eligibility.get("release") != release.identity
        or eligibility.get("binding") != binding
        or eligibility.get("historical_identity") != historical_identity
        or eligibility.get("statistical_eligibility") is not True
    ):
        raise PermissionError("a failed or different sealed account cannot acquire paper authority")
    return release
