"""Freeze research assignments independently of the deterministic strategy runtime."""

from __future__ import annotations

import dataclasses
import json

from crypto_trade.tournament.v9.artifacts import digest

from .policy import ENGINE_POLICY, runtime_policy


@dataclasses.dataclass(frozen=True)
class TeamModel:
    provider: str
    model: str
    reasoning_effort: str
    transport: str

    def __post_init__(self):
        if self.provider not in ("openai", "deepseek"):
            raise ValueError("V11 research providers are OpenAI and DeepSeek")
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (self.model, self.reasoning_effort, self.transport)
        ) or self.model.lower() in ("latest", "auto", "default"):
            raise ValueError("exact model, explicit reasoning and transport pins are required")
        if self.provider == "openai" and (
            self.model != "gpt-6.1-sol"
            or self.reasoning_effort != "max"
            or self.transport != "codex"
        ):
            raise ValueError("the qualified Sol route requires gpt-6.1-sol with explicit max")
        if self.provider == "deepseek" and self.transport != "deepseek":
            raise ValueError("DeepSeek requires its separately qualified provider adapter")


@dataclasses.dataclass(frozen=True)
class Roster:
    assignments: dict[str, TeamModel | None]

    def __post_init__(self):
        if set(self.assignments) != set(ENGINE_POLICY.teams) or any(
            pin is not None and not isinstance(pin, TeamModel) for pin in self.assignments.values()
        ):
            raise ValueError("the roster must explicitly describe all eight V11 slots")

    @classmethod
    def empty(cls):
        return cls(dict.fromkeys(ENGINE_POLICY.teams))

    @classmethod
    def from_dict(cls, value):
        if value.get("schema") != "top40-v11-roster-v1":
            raise ValueError("an explicit V11 roster is required")
        return cls(
            {
                team: None if pin is None else TeamModel(**pin)
                for team, pin in value["assignments"].items()
            }
        )

    def as_dict(self):
        return dict(schema="top40-v11-roster-v1", **dataclasses.asdict(self))

    @property
    def identity(self):
        return digest(self.as_dict())

    def require_complete(self):
        if any(pin is None for pin in self.assignments.values()):
            raise ValueError("assign all eight provider slots before research starts")

    @property
    def assigned(self):
        return tuple(team for team, pin in self.assignments.items() if pin is not None)

    def require_team(self, team):
        if team not in self.assignments or self.assignments[team] is None:
            raise ValueError("assign this team's provider before admitting it")
        return self.assignments[team]

    def team_policy(self, team, limits):
        pin = self.require_team(team)
        policy = runtime_policy(limits)
        return dataclasses.replace(
            policy,
            agents=dataclasses.replace(
                policy.agents,
                model=pin.model,
                researcher_effort=pin.reasoning_effort,
                engineer_effort=pin.reasoning_effort,
            ),
        )

    def require_transport(self, team):
        pin = self.require_team(team)
        if pin.transport != "codex":
            raise ValueError(
                "DeepSeek model/API details are pending; its adapter must be implemented and "
                "qualified before admitting this team; no Sol fallback is permitted"
            )
        return pin


def enrolled_roster(release, initial):
    from .paths import private_root
    from .release import artifact
    from .service import file_entry

    root = private_root(release.root / "providers", synthetic=release.synthetic)
    assignments = dict(initial.assignments)
    for path in sorted(root.glob("team-*.json")):
        value = json.loads(artifact(file_entry(path), synthetic=release.synthetic).read_text())
        team = value.get("team")
        request = json.loads(artifact(value["request"], synthetic=release.synthetic).read_text())
        if (
            value.get("schema") != "top40-v11-team-assignment-v1"
            or value.get("release") != release.identity
            or team not in assignments
            or path.name != team + ".json"
            or assignments[team] is not None
            or request.get("action") != "assign_v11_team"
            or request.get("release") != release.identity
            or request.get("team") != team
            or request.get("model") != value.get("model")
            or request.get("user_selected") is not True
            or not request.get("user_words")
        ):
            raise ValueError("immutable team assignment or its original authority changed")
        assignments[team] = TeamModel(**value["model"])
    return Roster(assignments)


def enroll(release, request_path):
    from crypto_trade.tournament.v9.artifacts import atomic_json

    from .paths import exclusive, private_root
    from .release import artifact
    from .service import file_entry

    request_path = private_root(request_path, synthetic=release.synthetic)
    original = file_entry(request_path)
    request = json.loads(artifact(original, synthetic=release.synthetic).read_text())
    team = request.get("team")
    if (
        request.get("action") != "assign_v11_team"
        or request.get("release") != release.identity
        or team not in ENGINE_POLICY.teams
        or request.get("user_selected") is not True
        or not request.get("user_words")
    ):
        raise PermissionError("a release-bound user model assignment is required")
    pin = TeamModel(**request["model"])
    root = private_root(release.root / "providers", synthetic=release.synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / ".lock", synthetic=release.synthetic):
        path = root / (team + ".json")
        if path.exists():
            value = json.loads(artifact(file_entry(path), synthetic=release.synthetic).read_text())
            if (
                value["model"] != request["model"]
                or value["request"]["sha256"] != original["sha256"]
            ):
                raise ValueError("a team's frozen provider cannot be replaced")
            release.roster.require_transport(team)
            return value
        if (release.root / "outer-batch.json").exists():
            raise PermissionError("the historical field is already frozen")
        if release.roster.assignments[team] is not None:
            raise ValueError("a team's frozen provider cannot be replaced")
        Roster(release.roster.assignments | {team: pin}).require_transport(team)
        snapshot = root / ("request-" + original["sha256"] + ".json")
        if not snapshot.exists():
            snapshot.write_bytes(request_path.read_bytes())
            snapshot.chmod(0o400)
        original["path"] = str(snapshot)
        artifact(original, synthetic=release.synthetic)
        value = dict(
            schema="top40-v11-team-assignment-v1",
            release=release.identity,
            team=team,
            model=dataclasses.asdict(pin),
            request=original,
        )
        atomic_json(path, value)
        path.chmod(0o400)
        return value
