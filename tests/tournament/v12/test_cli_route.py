"""The real organizer CLI accepts a complete synthetic zero-qualifier field."""

import json
import os
import subprocess

from tests.tournament.v12.helpers import fixture_generation, prepared_file

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v12.export import export_kit
from crypto_trade.tournament.v12.plan import Plan
from crypto_trade.tournament.v12.policy import ENGINE_POLICY, ROOT, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v12.release import load_release
from crypto_trade.tournament.v12.service import OrganizerService


def test_actual_cli_keeps_all_eight_failed_teams_in_the_frozen_field(tmp_path):
    generation = fixture_generation(tmp_path, start="2024-01-01", weeks=148, n_symbols=3)
    kit = tmp_path / "kit"
    export_kit(
        kit,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(bootstrap_samples=100),
        synthetic=True,
    )
    path = prepared_file(
        tmp_path, plan=Plan.default(data_sha256=generation.name), generation=generation, kit=kit
    )
    release = load_release(path)
    service = OrganizerService(
        release,
        store=CausalStore.open(generation),
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    for team in ENGINE_POLICY.teams:
        for number in (1, 2):
            service.ledger.prepare_round(team, number)
            service.ledger.close_round(team, number)
    batch = service.freeze_batch()
    request = tmp_path / "authorization.json"
    atomic_json(
        request,
        dict(
            action="open_v12_holdout",
            release=release.identity,
            batch=batch["identity"],
            user_authorized=True,
            user_words="organizer synthetic route test",
        ),
    )
    process = subprocess.run(
        [
            str(ROOT / ".venv/bin/python"),
            "-m",
            "crypto_trade.tournament.v12",
            "run-holdout",
            str(path),
            "--evidence-root",
            str(tmp_path / "evidence"),
            "--authorization",
            str(request),
        ],
        cwd=ROOT,
        env=dict(os.environ),
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert len(result["results"]) == 8
    assert all(row["status"] == "ineligible" for row in result["results"])
    assert all(row["classification"] == "synthetic" for row in result["results"])
    assert not result["activation_authorized"]
