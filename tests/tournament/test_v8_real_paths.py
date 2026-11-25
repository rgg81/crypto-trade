"""Task 38: the real-path guard (the probe incident). No test may create or modify anything under
the real tournament paths; ``tests/tournament/conftest.py`` makes the guard autouse for every
tournament test, and these tests pin what it watches and that it fails a run."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.fixtures.top40v8 import real_paths

from crypto_trade.tournament.v8 import activation, jail, probes
from crypto_trade.tournament.v8 import round as rounds

ROOT = Path(__file__).resolve().parents[2]


def test_the_guard_watches_the_production_defaults() -> None:
    stage, private, rehearsal, archive, paper = real_paths.real_paths()
    assert stage == jail.STAGE_ROOT == Path.home() / ".top40v8-stage"
    assert private == probes.PRIVATE_DIR
    assert probes.JOURNAL.parent == private  # the tournament journal is under it
    assert rehearsal == rounds.REHEARSAL_DIR
    assert archive == activation.rehearsal_archive()
    assert paper == jail.REPO_ROOT / "paper-top40v8"


def test_differences_name_what_was_created_removed_or_modified(tmp_path) -> None:
    root = tmp_path / "stage"
    (root / "kept").mkdir(parents=True)
    (root / "kept" / "file").write_text("a")
    (root / "gone").write_text("b")
    before = real_paths.snapshot((root,))
    assert real_paths.differences(before, real_paths.snapshot((root,))) == []
    (root / "kept" / "file").write_text("changed, longer")
    (root / "gone").unlink()
    (root / "new").mkdir()
    found = real_paths.differences(before, real_paths.snapshot((root,)))
    assert f"created {root / 'new'}" in found
    assert f"removed {root / 'gone'}" in found
    assert f"modified {root / 'kept' / 'file'}" in found
    # a link is compared by its target, never followed
    (root / "link").symlink_to(root / "kept")
    again = real_paths.snapshot((root,))
    (root / "link").unlink()
    (root / "link").symlink_to(root / "new")
    relinked = real_paths.differences(again, real_paths.snapshot((root,)))
    assert f"modified {root / 'link'}" in relinked
    assert f"modified {root / 'kept'}" not in relinked  # the target itself is never followed


def _run(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    test = tmp_path / "suite" / "test_probe.py"
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text(f"from pathlib import Path\n\n\ndef test_probe():\n{body}\n")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),  # the guarded stage root is this HOME's
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "tests.fixtures.top40v8.real_paths",
            "-p",
            "no:cacheprovider",
            str(test),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def test_a_run_that_writes_the_real_stage_root_fails(tmp_path) -> None:
    """The real path: pytest with the guard, a test writing a stage under the stage root it
    defaults to (``~/.top40v8-stage``, here under a scratch HOME) -- the run fails naming it; a
    test that writes elsewhere passes."""

    stray = tmp_path / "home" / ".top40v8-stage" / "0123abcd"
    done = _run(tmp_path, f"    Path({str(stray)!r}).mkdir(parents=True)")
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"created {stray}" in done.stdout
    assert "a test wrote under the real tournament paths" in done.stdout
    clean = _run(tmp_path, f"    Path({str(tmp_path / 'elsewhere')!r}).mkdir()")
    assert clean.returncode == 0, clean.stdout + clean.stderr


def test_a_test_that_reads_or_lists_a_real_path_fails(tmp_path) -> None:
    """R-TEST-REAL-READS: a test that opens or lists anything under the real paths (here the stage
    root under a scratch HOME) fails, naming the read -- even when the code swallowed the error --
    and a test that reads elsewhere passes."""

    stage = tmp_path / "home" / ".top40v8-stage"
    (stage / "0123abcd").mkdir(parents=True)
    (stage / "0123abcd" / "manifest.json").write_text("{}")
    manifest = stage / "0123abcd" / "manifest.json"
    read = _run(tmp_path, f"    Path({str(manifest)!r}).read_text()")
    assert read.returncode == 1, read.stdout + read.stderr
    assert "a test read the real tournament paths" in read.stdout
    assert f"open {manifest}" in read.stdout
    swallowed = _run(
        tmp_path,
        "    import os\n"
        "    try:\n"
        f"        os.listdir({str(stage)!r})\n"
        "    except Exception:\n"
        "        pass",
    )
    assert swallowed.returncode == 1, swallowed.stdout + swallowed.stderr
    assert f"os.listdir {stage}" in swallowed.stdout
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("x")
    clean = _run(tmp_path, f"    Path({str(elsewhere)!r}).read_text()")
    assert clean.returncode == 0, clean.stdout + clean.stderr
