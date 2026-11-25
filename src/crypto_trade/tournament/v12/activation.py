"""Bind existing user authorization to one qualified release and its isolated team stages."""

from __future__ import annotations

import dataclasses
import hashlib
import json

from crypto_trade.tournament.v9.artifacts import atomic_json, digest

from .paths import private_root
from .policy import ENGINE_POLICY
from .readiness import binding, require_ready
from .release import artifact
from .service import file_entry
from .workspace import verify_stage


@dataclasses.dataclass(frozen=True)
class Activation:
    release: object
    evidence_root: object
    receipt: dict

    def verify(self, service, spec):
        release = self.release
        require_ready(release, self.evidence_root, teams=(spec.team,))
        release.roster.require_transport(spec.team)
        if release.synthetic or service.organizer.release.identity != release.identity:
            raise PermissionError(
                "participant activation requires the qualified production release"
            )
        body = json.loads(artifact(self.receipt, synthetic=False).read_text())
        if (
            body.get("schema") != "top40-v12-activation-v1"
            or body.get("binding") != binding(release)
            or body.get("round") != service.number
            or body.get("action") != "start_v12_research"
            or not body.get("stages")
            or not set(body["stages"]) <= set(ENGINE_POLICY.teams)
            or spec.team not in body["stages"]
        ):
            raise PermissionError("activation identity changed")
        request = json.loads(artifact(body["request"], synthetic=False).read_text())
        if (
            request.get("schema") != "top40-v12-launch-authorization-v1"
            or request.get("action") != "start_v12_research"
            or request.get("release") != release.identity
            or request.get("user_launch_authorized") is not True
            or not request.get("user_words")
            or set(request.get("teams", ())) != set(body["stages"])
            or service.number not in request.get("rounds", ())
        ):
            raise PermissionError("recorded V12 release-bound launch authorization is required")
        artifact(
            dict(
                path=str(spec.stage_root / "toolchain.json"),
                sha256=release.artifacts["toolchain"]["sha256"],
            ),
            synthetic=False,
        )
        verify_stage(release, spec, service.number, body["stages"][spec.team])
        return body


def authorized_request(release, request_path, teams, number):
    if release.synthetic or type(number) is not int or not 1 <= number <= release.limits.rounds:
        raise PermissionError("a qualified production research round is required")
    if not teams or not set(teams) <= set(ENGINE_POLICY.teams):
        raise ValueError("an explicit nonempty set of V12 teams is required")
    request_path = private_root(request_path)
    request_entry = file_entry(request_path)
    raw = artifact(request_entry, synthetic=False).read_bytes()
    if hashlib.sha256(raw).hexdigest() != request_entry["sha256"]:
        raise ValueError("launch request changed while being snapshotted")
    request = json.loads(raw)
    if (
        request.get("schema") != "top40-v12-launch-authorization-v1"
        or request.get("action") != "start_v12_research"
        or request.get("release") != release.identity
        or request.get("user_launch_authorized") is not True
        or not request.get("user_words")
    ):
        raise PermissionError("recorded V12 release-bound launch authorization is required")
    if set(request.get("teams", ())) != set(teams) or number not in request.get("rounds", ()):
        raise PermissionError("launch scope exceeds the authorized teams or rounds")
    for team in teams:
        release.roster.require_transport(team)
    root = private_root(release.root / "activations")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    snapshot = private_root(root / ("request-" + request_entry["sha256"] + ".json"))
    if snapshot.exists():
        artifact(dict(path=str(snapshot), sha256=request_entry["sha256"]), synthetic=False)
    else:
        # Preserve the exact authorization bytes while ordinary launch status keeps changing.
        snapshot.write_bytes(raw)
        snapshot.chmod(0o400)
        artifact(dict(path=str(snapshot), sha256=request_entry["sha256"]), synthetic=False)
    return dict(path=str(snapshot), sha256=request_entry["sha256"])


def authorize(release, evidence_root, request_path, specs, number):
    require_ready(release, evidence_root, teams=tuple(specs))
    request_entry = authorized_request(release, request_path, specs, number)
    stages = {}
    for team, spec in specs.items():
        if team != spec.team:
            raise ValueError("stage map crosses participant identities")
        stages[team] = verify_stage(release, spec, number)
    root = private_root(release.root / "activations")
    body = dict(
        schema="top40-v12-activation-v1",
        action="start_v12_research",
        binding=binding(release),
        round=number,
        request=request_entry,
        stages=stages,
    )
    path = private_root(root / (digest(body) + ".json"))
    if path.exists():
        if json.loads(path.read_text()) != body:
            raise ValueError("immutable activation changed")
    else:
        atomic_json(path, body)
        path.chmod(0o400)
    return Activation(release, evidence_root, file_entry(path))
