"""Content-verified preparation inventory. Hash checks alone never confer launch readiness."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
from pathlib import Path

from crypto_trade.tournament.v9 import loaded
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.verification import implementation_identity as inherited_identity

from .paths import private_root
from .plan import Plan, sha256
from .policy import ROOT, OuterPolicy, ResearchLimits, policy_identity

ARTIFACTS = (
    "generation",
    "provenance",
    "kit",
    "toolchain",
    "exposures",
    "calibration",
    "roster",
    "paper_route",
)
GATES = (
    "data-provenance",
    "runtime-pin",
    "isolation",
    "rehearsal",
    "launch-path",
    "paper-route",
    "independent-review",
    "full-test-suite",
)


def implementation_identity():
    for edition in ("v9", "v10", "v12"):
        package = Path(__file__).parent.parent / edition
        for path in package.rglob("*.py"):
            suffix = path.relative_to(package).with_suffix("").parts
            module = ".".join(("crypto_trade", "tournament", edition, *suffix))
            current = hashlib.sha256(path.read_bytes()).hexdigest()
            if loaded.module_digest(module) not in (None, current):
                raise ValueError("loaded tournament implementation differs from disk")
    return digest(
        dict(
            inherited=inherited_identity(),
            shared_v10={
                str(path.relative_to(Path(__file__).parent.parent / "v10")): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in sorted((Path(__file__).parent.parent / "v10").rglob("*.py"))
            },
            v12={
                str(path.relative_to(Path(__file__).parent)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in sorted(Path(__file__).parent.rglob("*.py"))
            },
            lock=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        )
    )


def artifact(entry, *, synthetic=False):
    path = private_root(entry["path"], synthetic=synthetic)
    expected = sha256(entry["sha256"])
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise ValueError("release inventory requires regular private files without aliases")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
    finally:
        os.close(fd)
    if actual != expected:
        raise ValueError("prepared artifact digest changed")
    return path


@dataclasses.dataclass(frozen=True)
class PreparedRelease:
    plan: Plan
    limits: ResearchLimits
    outer: OuterPolicy
    root: Path
    artifacts: dict
    synthetic: bool
    identity: str
    implementation: str
    artifacts_sha256: str
    evaluation_mode: str = "historical_screening_then_forward"

    @property
    def policy(self):
        return policy_identity(self.limits, self.outer)

    def verify(self):
        if self.evaluation_mode != "historical_screening_then_forward":
            raise ValueError("V12 uses sealed historical screening followed by forward paper")
        if self.plan.data_sha256 is None:
            raise ValueError("bind existing data before preparing a release")
        self.roster  # Team pins precede admission; the complete field precedes outer opening.
        if not self.synthetic:
            if self.outer != OuterPolicy():
                raise ValueError(
                    "V12 production outer thresholds, 100,000 draws and seed are frozen"
                )
            expected = Plan.default()
            if any(
                getattr(self.plan, name) != getattr(expected, name)
                for name in ("training", "inner", "holdout", "catchup")
            ):
                raise ValueError("V12 production dates are frozen")
        private_root(self.root, synthetic=self.synthetic)
        if digest(self.artifacts) != self.artifacts_sha256:
            raise ValueError("prepared artifact inventory changed")
        if implementation_identity() != self.implementation:
            raise ValueError("prepared implementation changed")
        for entry in self.artifacts.values():
            artifact(entry, synthetic=self.synthetic)
        calibration = json.loads(
            artifact(self.artifacts["calibration"], synthetic=self.synthetic).read_text()
        )
        if (
            calibration.get("schema") != "top40-v12-training-calibration-v1"
            or calibration.get("outer_policy") != self.outer.identity
            or calibration.get("training") != dataclasses.asdict(self.plan.training)
            or calibration.get("data") != self.plan.data_sha256
            or calibration.get("synthetic") is not self.synthetic
            or calibration.get("evaluation_returns_used") is not False
            or not calibration.get("method")
            or not calibration.get("experiment_artifacts")
        ):
            raise ValueError("training-only threshold calibration binding is missing or changed")
        for entry in calibration["experiment_artifacts"]:
            artifact(entry, synthetic=self.synthetic)
        exposures = json.loads(
            artifact(self.artifacts["exposures"], synthetic=self.synthetic).read_text()
        )
        if exposures != [dataclasses.asdict(value) for value in self.plan.exposures]:
            raise ValueError("prepared exposure inventory differs from the frozen plan")

    @property
    def roster(self):
        from .providers import Roster, enrolled_roster

        initial = Roster.from_dict(
            json.loads(artifact(self.artifacts["roster"], synthetic=self.synthetic).read_text())
        )
        return enrolled_roster(self, initial)

    def status(self):
        self.verify()
        return dict(
            edition="top40-v12",
            release=self.identity,
            referenced_files_verified=True,
            classification="synthetic" if self.synthetic else "prepared_inventory",
            evaluation_mode=self.evaluation_mode,
            ready=False,
            activation_authorized=False,
            remaining_evidence=list(GATES),
            next_action="qualify the composed V12 runtime and verify original execution receipts",
        )


def load_release(path):
    value = json.loads(Path(path).read_text())
    if (
        value.get("schema") != "top40-v12-prepared-release-v1"
        or type(value.get("synthetic")) is not bool
    ):
        raise ValueError("an explicit V12 prepared-release inventory is required")
    synthetic = value["synthetic"]
    if value.get("evaluation_mode") != "historical_screening_then_forward":
        raise ValueError("the prepared release must declare historical screening and forward paper")
    plan = Plan.from_dict(value["plan"])
    limits = ResearchLimits(**value["research"])
    outer = OuterPolicy(**value["outer_policy"])
    if limits.rounds != plan.research_rounds:
        raise ValueError("calendar and cumulative research round mandate disagree")
    if value["policy"] != policy_identity(limits, outer):
        raise ValueError("prepared policy binding changed")
    if set(value["artifacts"]) != set(ARTIFACTS):
        raise ValueError("complete prepared dependency inventory required")
    release = PreparedRelease(
        plan,
        limits,
        outer,
        private_root(value["root"], synthetic=synthetic),
        value["artifacts"],
        synthetic,
        digest(value),
        value["implementation"],
        digest(value["artifacts"]),
        value["evaluation_mode"],
    )
    release.verify()
    return release
