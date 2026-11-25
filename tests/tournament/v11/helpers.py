"""Organizer-only synthetic inventories; these never certify native readiness."""

import dataclasses
import json
import shutil

from crypto_trade.tournament.v11.plan import Plan
from crypto_trade.tournament.v11.policy import OuterPolicy, ResearchLimits, policy_identity
from crypto_trade.tournament.v11.providers import Roster, TeamModel
from crypto_trade.tournament.v11.release import ARTIFACTS, implementation_identity
from crypto_trade.tournament.v11.service import file_entry


def prepared_file(tmp_path, *, plan=None, generation=None, kit=None):
    plan = plan or Plan.default(data_sha256="a" * 64)
    outer, limits = OuterPolicy(bootstrap_samples=100), ResearchLimits()
    artifacts = {}
    experiment = tmp_path / "experiment.json"
    experiment.write_text(json.dumps(dict(classification="organizer_synthetic_fixture")))
    pin = TeamModel("openai", "gpt-6.1-sol", "max", "codex")
    for role in ARTIFACTS:
        path = tmp_path / f"{role}.json"
        if role == "calibration":
            value = dict(
                schema="top40-v11-training-calibration-v1",
                synthetic=True,
                outer_policy=outer.identity,
                training=dataclasses.asdict(plan.training),
                data=plan.data_sha256,
                evaluation_returns_used=False,
                method="organizer synthetic interface fixture only",
                experiment_artifacts=[file_entry(experiment)],
            )
        elif role == "exposures":
            value = [dataclasses.asdict(e) for e in plan.exposures]
        elif role == "roster":
            value = Roster(dict.fromkeys(Roster.empty().assignments, pin)).as_dict()
        else:
            value = dict(classification="organizer_synthetic_fixture", role=role)
        path.write_text(json.dumps(value))
        artifacts[role] = file_entry(path)
    if generation:
        artifacts["generation"] = file_entry(generation / "manifest.json")
    if kit:
        artifacts["kit"] = file_entry(kit / "manifest.json")
    value = dict(
        schema="top40-v11-prepared-release-v1",
        evaluation_mode="historical_screening_then_forward",
        synthetic=True,
        plan=dataclasses.asdict(plan),
        research=dataclasses.asdict(limits),
        outer_policy=dataclasses.asdict(outer),
        policy=policy_identity(limits, outer),
        root=str(tmp_path / "state"),
        artifacts=artifacts,
        implementation=implementation_identity(),
    )
    path = tmp_path / "release.json"
    path.write_text(json.dumps(value))
    return path


def fixture_generation(tmp_path, **kwargs):
    from crypto_trade.tournament.v9.synthetic import make_fixture_store

    original = make_fixture_store(tmp_path / "raw-fixture", **kwargs)
    target = tmp_path / "generation" / original.name
    shutil.copytree(original, target)
    return target
