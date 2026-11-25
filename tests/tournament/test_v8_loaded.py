"""What an organizer process loaded (re-review N7): the import guard and the loaded digests.

Every probe runs in a subprocess on an isolated copy of the sources: the guard changes how a
process imports, and the probes edit sources and bytecode files.
"""

from __future__ import annotations

import hashlib
import os
import py_compile
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import loaded

ROOT = Path(__file__).resolve().parents[2]
V8 = Path("src") / "crypto_trade" / "tournament" / "v8"
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}


@pytest.mark.parametrize("kind", ["source", "bytecode", "zip", "extension"])
def test_the_guard_refuses_code_from_outside_the_checkout(tmp_path, kind: str) -> None:
    """A module without checkout source must never execute before the fingerprint check."""

    root = mirror(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "executed"
    source = outside / "escaped_probe.py"
    source.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    search = outside
    if kind == "bytecode":
        py_compile.compile(str(source), cfile=str(source.with_suffix(".pyc")), doraise=True)
        source.unlink()
    elif kind == "zip":
        search = outside / "probe.zip"
        with zipfile.ZipFile(search, "w") as archive:
            archive.write(source, "escaped_probe.py")
        source.unlink()
    elif kind == "extension":
        source.rename(outside / "escaped_probe.so")
    result = run(
        root,
        """
        import sys
        import crypto_trade.tournament.v8.loadguard
        import crypto_trade.tournament.v8 as package
        package.__path__.insert(0, sys.argv[1])
        try:
            import crypto_trade.tournament.v8.escaped_probe
        except ImportError as error:
            print("refused", error)
        else:
            print("accepted")
        """,
        str(search),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("refused"), result.stdout
    assert "checkout source" in result.stdout, result.stdout
    assert not marker.exists(), "unbound code must never execute"


def mirror(tmp_path: Path) -> Path:
    root = tmp_path / "mirror"
    shutil.copytree(ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(ROOT / "uv.lock", root / "uv.lock")
    return root


def run(root: Path, code: str, *args: str, bytecode: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, **THREADS, "PYTHONPATH": str(root / "src")}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    if not bytecode:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        capture_output=True, text=True, env=env, cwd=root, check=False, timeout=600,
    )  # fmt: skip


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_the_guard_never_runs_a_stale_bytecode_file(tmp_path) -> None:
    """The R-PYC-SAFE-MUTATION incident: an edit and a revert of the same size within one second
    leave a ``.pyc`` CPython accepts (it checks the mtime and the size). Without the guard the
    stale bytes run; under it the source's bytes run, and their sha256 is what is recorded."""

    root = mirror(tmp_path)
    probe = root / V8 / "stale_probe.py"
    probe.write_text("VALUE = 1\n")
    os.utime(probe, (1_700_000_000, 1_700_000_000))
    py_compile.compile(str(probe), doraise=True)  # the bytecode of VALUE = 1
    probe.write_text("VALUE = 2\n")  # same size, same mtime: the .pyc still validates
    os.utime(probe, (1_700_000_000, 1_700_000_000))
    imported = "import crypto_trade.tournament.v8.stale_probe as m; print(m.VALUE)"
    assert run(root, imported).stdout.strip() == "1"  # the stale bytecode ran
    guarded = run(
        root,
        """
        import crypto_trade.tournament.v8.loadguard
        from crypto_trade.tournament.v8 import loaded
        import crypto_trade.tournament.v8.stale_probe as m
        print(m.VALUE, loaded.RECORDED["crypto_trade.tournament.v8.stale_probe"])
        """,
    )
    value, digest = guarded.stdout.split()
    assert value == "2" and digest == sha(b"VALUE = 2\n"), guarded.stderr


def test_the_guard_writes_no_bytecode_here_or_in_its_children(tmp_path) -> None:
    root = mirror(tmp_path)
    done = run(
        root,
        """
        import os, subprocess, sys
        import crypto_trade.tournament.v8.loadguard
        import crypto_trade.tournament.v8.scoring
        print(sys.dont_write_bytecode, os.environ["PYTHONDONTWRITEBYTECODE"])
        subprocess.run([sys.executable, "-c", "import crypto_trade.tournament.v8.windows"],
                       check=True)
        """,
        bytecode=True,
    )
    assert done.returncode == 0 and done.stdout.split() == ["True", "1"], done.stderr
    caches = list((root / V8).glob("__pycache__/*.pyc"))
    names = {p.name.split(".")[0] for p in caches}
    assert "scoring" not in names and "windows" not in names  # nothing written under the guard
    assert names <= {"__init__", "loaded", "loadguard"}  # what the guard itself needs first


def test_the_loaded_environment_is_the_bytes_imported_not_a_later_read(tmp_path) -> None:
    """Under the guard the evaluator's loaded fingerprint is the bytes that ran, even when the
    file changes before ``evaluate`` finishes importing; without it the module is read once when
    its digest is first asked for -- the residual window the organizer record names."""

    root = mirror(tmp_path)
    script = """
        import sys
        from pathlib import Path
        if sys.argv[1] == "guard":
            import crypto_trade.tournament.v8.loadguard
        import crypto_trade.tournament.v8.engine as engine
        target = Path(engine.__file__)
        original = target.read_bytes()
        target.write_bytes(original + b"\\n# committed while the evaluator was importing\\n")
        from crypto_trade.tournament.v8 import evaluate, loaded
        name = "crypto_trade.tournament.v8.engine"
        print(evaluate.LOADED_ENVIRONMENT["code_sha256"] == evaluate.code_fingerprint())
        print(loaded.module_digest(name) == __import__("hashlib").sha256(original).hexdigest())
        target.write_bytes(original)
    """
    guarded = run(root, script, "guard")
    assert guarded.stdout.split() == ["False", "True"], guarded.stderr  # the code that ran
    unguarded = run(root, script, "none")
    assert unguarded.stdout.split() == ["True", "False"], unguarded.stderr  # the residual


def test_a_v8_module_imported_before_the_guard_is_refused(tmp_path) -> None:
    root = mirror(tmp_path)
    late = run(
        root,
        """
        import crypto_trade.tournament.v8.rank
        from crypto_trade.tournament.v8 import loadguard
        try:
            loadguard.check()
        except loadguard.GuardError as error:
            print("refused", error)
        """,
    )
    assert late.stdout.startswith("refused") and "before the import guard" in late.stdout
    first = run(
        root,
        """
        import crypto_trade.tournament.v8.loadguard as loadguard
        import crypto_trade.tournament.v8.rank
        import crypto_trade.tournament.v8.critic
        loadguard.check()
        print("ok")
        """,
    )
    assert first.stdout.strip() == "ok", first.stderr


@pytest.mark.parametrize("script", ["top40v8_evaluate.py", "top40v8_decide.py"])
def test_the_organizer_clis_refuse_without_the_guard_first(tmp_path, script) -> None:
    root = mirror(tmp_path)
    journal = tmp_path / "journal.jsonl"
    journal.write_bytes(b"")
    command = "publish" if script == "top40v8_evaluate.py" else "packet"
    extra = [] if command == "publish" else ["--out", str(tmp_path / "p.json")]
    code = """
        import runpy, sys
        import crypto_trade.tournament.v8.rank  # before the script's own guard import
        sys.argv = sys.argv[1:]
        runpy.run_path(sys.argv[0], run_name="__main__")
    """
    late = run(root, code, str(ROOT / "scripts" / script), command, "--round", "r1",
               "--journal", str(journal), *extra)  # fmt: skip
    assert late.returncode == 3 and "import guard" in late.stderr, late.stderr
    direct = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), command, "--round", "r1",
         "--journal", str(journal), *extra],
        capture_output=True, text=True, check=False, timeout=600,
        env={**os.environ, **THREADS, "PYTHONPATH": str(root / "src")},
    )  # fmt: skip
    assert direct.returncode == 3 and "import guard" not in direct.stderr, direct.stderr


def test_a_module_digest_is_read_once_and_none_before_import(tmp_path, monkeypatch) -> None:
    package = tmp_path / "loaded_probe_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    module = package / "probe.py"
    module.write_text("X = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    name = "loaded_probe_pkg.probe"
    assert loaded.module_digest(name) is None  # not imported: it would load from disk
    __import__(name)
    try:
        assert loaded.module_digest(name) == sha(b"X = 1\n")
        module.write_text("X = 2\n")
        assert loaded.module_digest(name) == sha(b"X = 1\n")  # read once, never again
    finally:
        sys.modules.pop(name, None)
        sys.modules.pop("loaded_probe_pkg", None)
        loaded._READ.pop(name, None)
