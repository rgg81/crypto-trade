"""Task 37: the build CLIs that freeze a generation, cut its IS mount and materialise the team kit
(``scripts/top40v8_build.py snapshot | mount | kit``), on the real CLI path (subprocesses) over
fixture data.

``snapshot`` and ``mount`` are the Task 12 builders behind a command line: what they freeze must be
exactly what the builders freeze in process, an existing generation is never overwritten, and
each refusal leaves nothing behind. ``kit`` runs ``kit_build.materialise`` in a clean checkout of
its own (a throwaway git repository holding this tree's sources and docs), so a dirty source is a
fact of the test, never of the worktree it happens to run in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
from tests.tournament.v8_fixtures import (
    fixture_facts,
    fixture_frames,
    make_fixture_store,
    write_canonical,
)

from crypto_trade.tournament.v8 import kit_build, snapshot
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.snapshot import build_generation, build_is_mount

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "top40v8_build.py"
FACTS = fixture_facts()
CUT = "2021-07-05"  # a Monday inside the default fixture's grid (2021-01-04 .. 2022-02-28)


def build(
    *argv: str, script: Path = SCRIPT, env: dict | None = None
) -> subprocess.CompletedProcess:
    environment = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    return subprocess.run(
        [sys.executable, str(script), *argv],
        capture_output=True,
        text=True,
        cwd=script.parents[1],
        env={**environment, **(env or {})},
        check=False,
    )


def logged(done: subprocess.CompletedProcess, kind: str) -> dict:
    match = re.search(rf"\] {kind} (\{{.*\}})$", done.stdout, re.MULTILINE)
    assert match, done.stdout + done.stderr
    return json.loads(match.group(1))


def canonical(tmp_path: Path, **changes: pd.DataFrame | None) -> Path:
    """The fixture's canonical directory, with tables replaced (or left out, for ``None``)."""

    frames = fixture_frames()
    for name, frame in changes.items():
        if frame is None:
            frames.pop(name)
        else:
            frames[name] = frame
    return write_canonical(tmp_path / "canonical", frames)


def tree(root: Path) -> dict[str, tuple[int, int]]:
    """Every file under ``root``: (inode, mtime_ns), to show nothing was rewritten."""

    return {
        str(path.relative_to(root)): (path.stat().st_ino, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


def snapshot_args(source: Path, out: Path, log: Path, end: pd.Timestamp = FACTS.end) -> list[str]:
    return [
        "snapshot",
        "--canonical",
        str(source),
        "--out",
        str(out),
        "--end",
        end.isoformat(),
        "--start",
        FACTS.start.isoformat(),
        "--log",
        str(log),
    ]


def empty(path: Path) -> bool:
    return not path.exists() or not any(path.iterdir())


# --------------------------------------------------------------------------------------------------
# snapshot


def test_snapshot_freezes_what_the_builder_freezes_and_never_overwrites(tmp_path) -> None:
    source = canonical(tmp_path)
    out = tmp_path / "gen"
    done = build(*snapshot_args(source, out, tmp_path / "log"))
    assert done.returncode == 0, done.stdout + done.stderr
    summary = logged(done, "generation")
    expected = build_generation(source, tmp_path / "in-process", end=FACTS.end, start=FACTS.start)
    assert summary["id"] == expected
    assert summary["kind"] == "generation" and summary["policy_sha256"] == policy_sha256()
    assert summary["end"] == "2022-02-28T00:00:00.000000Z"
    snapshot.verify_generation(out / expected)
    assert sorted(p.name for p in out.iterdir()) == [expected]

    before = tree(out)
    again = build(*snapshot_args(source, out, tmp_path / "log"))
    assert again.returncode == 0, again.stdout + again.stderr
    assert logged(again, "generation")["id"] == expected
    assert tree(out) == before  # verified and kept, never rebuilt in place


def test_snapshot_under_another_policy_is_another_generation(tmp_path, monkeypatch) -> None:
    source = canonical(tmp_path)
    out = tmp_path / "gen"
    monkeypatch.setattr(snapshot, "policy_sha256", lambda: "0" * 64)
    old = build_generation(source, out, end=FACTS.end, start=FACTS.start)
    before = tree(out / old)
    done = build(*snapshot_args(source, out, tmp_path / "log"))
    assert done.returncode == 0, done.stdout + done.stderr
    new = logged(done, "generation")["id"]
    assert new != old and sorted(p.name for p in out.iterdir()) == sorted([old, new])
    assert tree(out / old) == before


@pytest.mark.parametrize(
    "end",
    [FACTS.end + pd.Timedelta(days=1), FACTS.end + pd.Timedelta(hours=1)],
    ids=["tuesday", "monday-01h"],
)
def test_snapshot_refuses_an_end_that_is_not_a_monday_midnight(tmp_path, end) -> None:
    source, out = canonical(tmp_path), tmp_path / "gen"
    done = build(*snapshot_args(source, out, tmp_path / "log", end=end))
    assert done.returncode == 2, done.stdout + done.stderr
    assert "not a Monday 00:00 UTC" in done.stdout and empty(out)


def test_snapshot_refuses_an_end_past_the_data(tmp_path) -> None:
    source, out = canonical(tmp_path), tmp_path / "gen"
    done = build(
        *snapshot_args(source, out, tmp_path / "log", end=FACTS.end + pd.Timedelta(weeks=1))
    )
    assert done.returncode == 2, done.stdout + done.stderr
    for name in ("bars_1h", "open_interest_1h", "funding", "membership"):
        assert name in done.stdout
    assert empty(out)


@pytest.mark.parametrize("name", ["exits", "bars_1h", "membership", "funding"])
def test_snapshot_refuses_a_missing_input(tmp_path, name) -> None:
    """Every input the generation binds must be there, the ones the coverage check reads too:
    named, and refused before anything is read or written."""

    source, out = canonical(tmp_path, **{name: None}), tmp_path / "gen"
    done = build(*snapshot_args(source, out, tmp_path / "log"))
    assert done.returncode == 2, done.stdout + done.stderr
    assert f"{name}.parquet is missing" in done.stdout and empty(out)


def test_snapshot_refuses_tables_that_stop_short_one_by_one(tmp_path) -> None:
    """Each coverage check on its own: one table cut a day short, the others whole."""

    frames = fixture_frames()
    day = FACTS.end - pd.Timedelta(days=1)
    short = {
        "bars_1h": ("open_time", "bars_1h"),
        "open_interest_1h": ("hour", "open_interest_1h"),
        "funding": ("funding_time", "funding"),
        "membership": ("week", "membership"),
    }
    for name, (column, needle) in short.items():
        cut = frames[name][
            frames[name][column] < day - pd.Timedelta(days=6 if name == "membership" else 0)
        ]
        where = tmp_path / name
        source = canonical(where, **{name: cut.reset_index(drop=True)})
        out = where / "gen"
        done = build(*snapshot_args(source, out, where / "log"))
        assert done.returncode == 2, (name, done.stdout + done.stderr)
        assert needle in done.stdout and empty(out), name


def test_snapshot_reports_the_builders_refusal(tmp_path) -> None:
    funding = fixture_frames()["funding"]
    stray = funding.iloc[[0]].copy()
    stray["symbol"] = "NOBARUSDT"
    funding = pd.concat([funding, stray]).sort_values(["symbol", "funding_time"])
    source = canonical(tmp_path, funding=funding.reset_index(drop=True))
    out = tmp_path / "gen"
    done = build(*snapshot_args(source, out, tmp_path / "log"))
    assert done.returncode == 3, done.stdout + done.stderr
    assert "REFUSED by the builder" in done.stdout and "NOBARUSDT" in done.stdout
    assert empty(out) or all(p.name.startswith(".") for p in out.iterdir())


# --------------------------------------------------------------------------------------------------
# mount


def mount_args(generation: Path, out: Path, log: Path, cut: str = CUT) -> list[str]:
    return [
        "mount",
        "--generation",
        str(generation),
        "--out",
        str(out),
        "--cut",
        cut,
        "--log",
        str(log),
    ]


def test_mount_cuts_what_the_builder_cuts(tmp_path) -> None:
    generation = make_fixture_store(tmp_path)
    out = tmp_path / "mounts"
    done = build(*mount_args(generation, out, tmp_path / "log"))
    assert done.returncode == 0, done.stdout + done.stderr
    summary = logged(done, "mount")
    expected = build_is_mount(generation, tmp_path / "in-process", cut=pd.Timestamp(CUT, tz="UTC"))
    assert summary["id"] == expected and summary["kind"] == "mount"
    assert summary["cut"] == "2021-07-05T00:00:00.000000Z"
    snapshot.verify_generation(out / f"is-{expected}")
    before = tree(out)
    again = build(*mount_args(generation, out, tmp_path / "log"))
    assert again.returncode == 0 and logged(again, "mount")["id"] == expected
    assert tree(out) == before


def test_mount_defaults_to_the_holdout_start(tmp_path) -> None:
    """The default cut is the IS end; the short fixture ends before it, so the builder refuses."""

    generation = make_fixture_store(tmp_path)
    out = tmp_path / "mounts"
    done = build(
        "mount", "--generation", str(generation), "--out", str(out), "--log", str(tmp_path / "log")
    )
    assert done.returncode == 3, done.stdout + done.stderr
    assert POLICY.windows.holdout_start in done.stdout and empty(out)


def test_mount_refuses_a_generation_that_does_not_verify(tmp_path) -> None:
    generation = make_fixture_store(tmp_path)
    for directory, _, files in os.walk(generation):
        os.chmod(directory, stat.S_IRWXU)
        for name in files:
            os.chmod(Path(directory) / name, stat.S_IRUSR | stat.S_IWUSR)
    target = generation / "traded.npy"
    data = bytearray(target.read_bytes())
    data[-1] ^= 1
    target.write_bytes(bytes(data))
    out = tmp_path / "mounts"
    done = build(*mount_args(generation, out, tmp_path / "log"))
    assert done.returncode == 2 and "does not verify" in done.stdout, done.stdout + done.stderr
    assert empty(out)


def test_mount_refuses_a_mount_in_place_of_a_generation(tmp_path) -> None:
    generation = make_fixture_store(tmp_path)
    cut = pd.Timestamp("2021-10-04", tz="UTC")
    mount = tmp_path / "first" / f"is-{build_is_mount(generation, tmp_path / 'first', cut=cut)}"
    out = tmp_path / "mounts"
    done = build(*mount_args(mount, out, tmp_path / "log"))
    assert done.returncode == 2 and "not a generation" in done.stdout, done.stdout + done.stderr
    assert empty(out)


def test_mount_refuses_a_generation_built_under_another_policy(tmp_path, monkeypatch) -> None:
    source = canonical(tmp_path)
    monkeypatch.setattr(snapshot, "policy_sha256", lambda: "0" * 64)
    old = (
        tmp_path
        / "gen"
        / build_generation(source, tmp_path / "gen", end=FACTS.end, start=FACTS.start)
    )
    out = tmp_path / "mounts"
    done = build(*mount_args(old, out, tmp_path / "log"))
    assert done.returncode == 2 and "rebuild the generation first" in done.stdout, done.stdout
    assert empty(out)


@pytest.mark.parametrize(
    "cut", ["not-a-date", "2021-07-05T00:30:00Z"], ids=["garbage", "half-hour"]
)
def test_mount_refuses_a_cut_that_is_not_a_whole_hour(tmp_path, cut) -> None:
    generation = make_fixture_store(tmp_path)
    out = tmp_path / "mounts"
    done = build(*mount_args(generation, out, tmp_path / "log", cut=cut))
    assert done.returncode == 2, done.stdout + done.stderr
    assert empty(out)


# --------------------------------------------------------------------------------------------------
# kit


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def checkout(tmp_path) -> Path:
    """A throwaway clean checkout: this tree's ``src``, build script and kit docs, committed."""

    repo = tmp_path / "repo"
    shutil.copytree(
        ROOT / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    (repo / "scripts").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / SCRIPT.name)
    docs = kit_build.DEFAULT_DOCS.relative_to(kit_build.REPO_ROOT)
    shutil.copytree(ROOT / docs, repo / docs)
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a clean checkout")
    return repo


def kit(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    return build(
        "kit",
        *argv,
        script=repo / "scripts" / SCRIPT.name,
        env={"PYTHONPATH": str(repo / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
    )


def test_kit_materialises_the_committed_kit_and_verifies_it(checkout, tmp_path) -> None:
    dest = tmp_path / "kit"
    done = kit(checkout, "--dest", str(dest), "--log", str(tmp_path / "log"))
    assert done.returncode == 0, done.stdout + done.stderr
    summary = logged(done, "kit")
    manifest = json.loads((dest / kit_build.MANIFEST).read_text())
    head = git(checkout, "rev-parse", "HEAD")
    assert summary["source"] == manifest["source"] == {"commit": head, "dirty": []}
    assert summary["kit_sha256"] == kit_build.verify_kit(dest).kit_sha256
    for name in kit_build.DOC_NAMES:
        assert (dest / "docs" / name).read_bytes() == (
            ROOT / "tournament" / "top40-v8" / "team-kit" / "docs" / name
        ).read_bytes()
    assert (dest / "bin" / "t8").stat().st_mode & stat.S_IXUSR


def test_kit_refuses_an_occupied_destination(checkout, tmp_path) -> None:
    dest = tmp_path / "kit"
    dest.mkdir()
    (dest / "keep").write_text("mine")
    done = kit(checkout, "--dest", str(dest), "--log", str(tmp_path / "log"))
    assert done.returncode == 2 and "absent or an empty directory" in done.stdout, done.stdout
    assert [p.name for p in dest.iterdir()] == ["keep"]


def test_kit_refuses_an_uncommitted_source_unless_told_it_is_a_test(checkout, tmp_path) -> None:
    module = checkout / "src" / "crypto_trade" / "tournament" / "v8" / "kit.py"
    module.write_text(module.read_text(encoding="utf-8") + "\n# an edit\n", encoding="utf-8")
    dest = tmp_path / "kit"
    done = kit(checkout, "--dest", str(dest), "--log", str(tmp_path / "log"))
    assert done.returncode == 2 and "kit.py" in done.stdout, done.stdout + done.stderr
    assert not dest.exists()
    done = kit(checkout, "--dest", str(dest), "--allow-dirty", "--log", str(tmp_path / "log"))
    assert done.returncode == 0, done.stdout + done.stderr
    source = json.loads((dest / kit_build.MANIFEST).read_text())["source"]
    assert source["dirty"] == ["src/crypto_trade/tournament/v8/kit.py"]


def test_kit_refuses_missing_docs(checkout, tmp_path) -> None:
    docs = tmp_path / "no-docs"
    docs.mkdir()
    dest = tmp_path / "kit"
    done = kit(checkout, "--dest", str(dest), "--docs", str(docs), "--log", str(tmp_path / "log"))
    assert done.returncode == 2, done.stdout + done.stderr
    assert not dest.exists()
