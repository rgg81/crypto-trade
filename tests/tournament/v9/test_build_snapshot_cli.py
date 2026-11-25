"""Snapshot and mount commands report the verified generation manifest successfully."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from tests.tournament.v9_fixtures import fixture_facts, fixture_frames, write_canonical

from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.snapshot import verify_generation


def test_snapshot_and_mount_cli_report_verified_policy_and_keep_existing_bytes(tmp_path):
    facts = fixture_facts(n_symbols=4, weeks=8)
    source = write_canonical(tmp_path / "canonical", fixture_frames(n_symbols=4, weeks=8))
    windows = tmp_path / "windows.json"
    windows.write_text(json.dumps({"catchup_end": facts.end.isoformat()}))

    def command(kind, *args):
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "crypto_trade.tournament.v9.cli",
                "build",
                "--windows",
                str(windows),
                kind,
                *map(str, args),
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
            },
        )
        assert done.returncode == 0, done.stdout + done.stderr
        label = "generation" if kind == "snapshot" else "mount"
        match = re.search(rf"\] {label} (\{{.*\}})$", done.stdout, re.MULTILINE)
        assert match, done.stdout + done.stderr
        summary = json.loads(match.group(1))
        assert summary["policy_sha256"] == policy_sha256()
        return summary

    args = (
        "--canonical",
        source,
        "--out",
        tmp_path / "generations",
        "--start",
        facts.start.isoformat(),
        "--end",
        facts.end.isoformat(),
        "--log",
        tmp_path / "snapshot.log",
    )
    first = command("snapshot", *args)
    generation = tmp_path / "generations" / first["id"]
    verified = verify_generation(generation)
    assert first["kind"] == "generation"
    assert first["shape"] == verified["shape"]
    before = {
        p.relative_to(generation): (p.stat().st_ino, p.stat().st_mtime_ns)
        for p in generation.rglob("*")
    }
    assert command("snapshot", *args) == first
    assert before == {
        p.relative_to(generation): (p.stat().st_ino, p.stat().st_mtime_ns)
        for p in generation.rglob("*")
    }
    mounted = command(
        "mount",
        "--generation",
        generation,
        "--out",
        tmp_path / "mounts",
        "--cut",
        (facts.start + (facts.end - facts.start) / 2).isoformat(),
        "--log",
        tmp_path / "mount.log",
    )
    assert mounted["kind"] == "mount"
    assert mounted["cut"] is not None
