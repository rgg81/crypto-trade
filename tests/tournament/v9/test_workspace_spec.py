"""Real temporary provisioning/serialization, with unchanged jail path guards."""

import dataclasses
import json

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import jail, workspace
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.partitions import WindowPlan
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.synthetic import make_fixture_store


def test_prepared_spec_serialization_preserves_lane_cwd_in_actual_jail_argv(tmp_path, monkeypatch):
    root = tmp_path / "stages"
    root.mkdir()
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    windows = WindowPlan("2026-10-26T00:00:00Z")
    cut = windows.edges["development"]
    generation = make_fixture_store(
        tmp_path / "synthetic",
        n_symbols=2,
        weeks=2,
        start=str((cut - pd.Timedelta(weeks=1)).date()),
    )
    mount_id = build_is_mount(generation, root / "training", cut=cut)
    kit = root / "kits/production-fixture"
    export_kit(kit, python=root / "venv/bin/python")
    prepared = workspace.prepare_team(
        "team-01",
        token="a" * 24,
        kit=kit,
        training=root / "training" / ("is-" + mount_id),
        windows=windows,
    )
    payload = dataclasses.asdict(prepared)
    payload.update(schema="top40-v9-jail-spec-v1", stage=str(prepared.stage))
    payload["binds"] = [
        dict(source=str(bind.source), target=bind.target, writable=bind.writable)
        for bind in prepared.binds
    ]
    path = tmp_path / "spec.json"
    atomic_json(path, payload)
    restored = workspace.read_spec(path)
    assert restored == prepared and restored.workdir == jail.JAIL_LANE
    venv = root / "venv"
    venv.mkdir()
    python_home = root / "python/fixture"
    python_home.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = " + str(python_home / "bin") + "\n")
    cli = root / "bin/codex"
    cli.parent.mkdir()
    cli.write_text("organizer-only argv fixture; never executed")
    argv = jail.jail_argv(restored, ["/fixture/never-executed"], cli=cli, venv=venv)
    assert argv[argv.index("--chdir") + 1] == "/work/lane"


@pytest.mark.parametrize(
    "workdir",
    [None, 1, False, "relative", "/etc", "/work-other", "/work/../lane", "/work//lane", "missing"],
)
def test_serialized_missing_or_invalid_workdir_fails_closed(tmp_path, workdir):
    payload = dict(
        schema="top40-v9-jail-spec-v1",
        team="team-01",
        stage=str(tmp_path / "stage"),
        cpus=[18],
        memory_max="12G",
        cpu_quota="100%",
        binds=[],
    )
    if workdir != "missing":
        payload["workdir"] = workdir
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(payload))
    with pytest.raises((workspace.WorkspaceError, ValueError), match="workdir"):
        workspace.read_spec(path)
