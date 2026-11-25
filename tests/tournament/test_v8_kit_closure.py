"""Task 22: the team kit as materialised for a jail (``kit_build.materialise``).

The kit ships the import closure of ``kit`` and ``kit_eda`` -- computed with ``ast``, function-level
imports included -- and nothing else from the organizer's code. ``integrity`` and ``simulation``
are in it (ruling R-KIT-INTEGRITY: team-side checks run the same code); ``official`` and every
other organizer module (runtime, jail, journal, registry, evaluate, publish, rank, decide,
activation, freeze, sealed, catchup, desk, acquire) and every v6 module are not, and a closure
that reaches one is refused. The SDK ships twice, byte for byte: as ``t8sdk`` for strategies and
inside the package for the kit's own imports.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.tournament.test_v8_kit import write_budget, write_strategy
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import kit_build
from crypto_trade.tournament.v8.kit_build import (
    EXCLUDED,
    KitBuildError,
    KitClosureError,
    check_closure,
    closure,
    materialise,
    verify_kit,
)
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.trial_service import TrialService
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, stage_mondays

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
V8 = SRC / "crypto_trade" / "tournament" / "v8"
SDK = V8 / "sdk"
PACKAGE = "crypto_trade.tournament.v8"
DOC_NAMES = ("RULES.md", "API.md", "DATA.md", "TAXONOMY.md", "PLAYBOOK.md", "REFERENCES.md")
_, IS_END = stage_bounds(Stage.IS)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def module_path(lib: Path, module: str) -> Path:
    relative = Path(*module.split("."))
    single = lib / relative.with_name(relative.name + ".py")
    return single if single.exists() else lib / relative / "__init__.py"


def files_under(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.fixture(scope="module")
def kit_dir(tmp_path_factory) -> Path:
    dest = tmp_path_factory.mktemp("kit") / "kit"
    # the shared worktree may hold another task's uncommitted edits: tests allow a dirty tree
    manifest = materialise(dest, allow_missing_docs=True, allow_dirty=True)
    assert manifest.root == dest
    return dest


# --------------------------------------------------------------------------------------------------
# the closure


def test_the_exclusion_list_is_the_briefs() -> None:
    assert set(EXCLUDED) == {
        "runtime",
        "codex_rpc", "model_relay", "model_transport", "jail_wrapper", "trial_service",
        "host_server", "responses_review", "toolchain", "monitor_review",
        "build_chain", "provenance",
        "jail",
        "journal",
        "registry",
        "evaluate",
        "publish",
        "rank",
        "decide",
        "activation",
        "activation_check",
        "freeze",
        "sealed",
        "holdout_table",
        "catchup",
        "official",
        "desk",
        "acquire",
    }


def test_the_closure_holds_the_kit_and_the_shared_checks() -> None:
    modules = closure()
    for name in (
        "kit",
        "kit_eda",
        "thesis",
        "integrity",
        "simulation",
        "broker",
        "ledger",
        "clock",
        "tearsheet",
        "source_review",
        "invariance",
        "store",
        "sdk",
        "sdk.worker",
        "sdk.landlock",
    ):
        assert f"{PACKAGE}.{name}" in modules, name
    assert PACKAGE in modules  # the package's own __init__
    assert f"{PACKAGE}.kit_build" not in modules  # the organizer's builder stays home


def test_the_closure_reaches_no_organizer_module() -> None:
    modules = closure()
    for name in modules:
        assert name == PACKAGE or name.startswith(PACKAGE + "."), name
        parts = name.split(".")
        assert len(parts) == 3 or parts[3] not in EXCLUDED, name
    check_closure(modules)


def _source_tree(tmp_path: Path) -> Path:
    """A copy of the v8 sources under ``tmp_path/src``, beside empty parent packages."""

    src = tmp_path / "src"
    shutil.copytree(V8, src / "crypto_trade" / "tournament" / "v8", ignore=_no_cache)
    (src / "crypto_trade" / "__init__.py").write_text("", encoding="utf-8")
    (src / "crypto_trade" / "tournament" / "__init__.py").write_text("", encoding="utf-8")
    return src


def _no_cache(directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name == "__pycache__"}


@pytest.mark.parametrize(
    ("module", "sneak", "caught"),
    [
        ("simulation.py", "from crypto_trade.tournament.v8 import official\n", "official"),
        (
            "integrity.py",
            "\n\ndef _late():\n    from crypto_trade.tournament.v8.official import secret_start\n"
            "    return secret_start\n",
            "official",
        ),
        ("ledger.py", "import crypto_trade.tournament.v6.journal\n", "v6"),
        ("thesis.py", "from crypto_trade.tournament.v8.jail import JAIL_LANE\n", "jail"),
        ("clock.py", "from crypto_trade.tournament.v8.acquire import proxy\n", "acquire"),
        ("kit_eda.py", "from .runtime import session_env\n", "runtime"),
        ("sdk/helpers.py", "from ..journal import Journal\n", "journal"),
        ("tearsheet.py", "from crypto_trade.tournament import top40\n", "top40"),
    ],
)
def test_a_forbidden_module_sneaking_in_is_refused(tmp_path, module, sneak, caught) -> None:
    src = _source_tree(tmp_path)
    target = src / "crypto_trade" / "tournament" / "v8" / module
    target.write_text(target.read_text(encoding="utf-8") + sneak, encoding="utf-8")
    with pytest.raises(KitClosureError, match=caught):
        check_closure(closure(src=src))
    dest = tmp_path / "kit"
    with pytest.raises(KitClosureError, match=caught):
        materialise(dest, src=src, allow_missing_docs=True)
    assert not dest.exists()


def test_an_unchanged_copy_of_the_sources_closes_cleanly(tmp_path) -> None:
    src = _source_tree(tmp_path)
    assert closure(src=src) == closure()


# --------------------------------------------------------------------------------------------------
# the materialised kit


def test_the_layout(kit_dir) -> None:
    lib = kit_dir / "lib"
    shim = kit_dir / "bin" / "t8"
    text = shim.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n")
    # -P: the working directory (the team's lane) never goes on sys.path (I1)
    assert 'exec "$T8_PYTHON" -B -s -P -m crypto_trade.tournament.v8.kit "$@"' in text
    assert 'PYTHONPATH="$kit/lib"' in text and "export PYTHONPATH" in text
    assert shim.stat().st_mode & stat.S_IXUSR
    assert (lib / "crypto_trade" / "__init__.py").read_bytes() == b""
    assert (lib / "crypto_trade" / "tournament" / "__init__.py").read_bytes() == b""
    eda = (lib / "t8eda" / "__init__.py").read_text(encoding="utf-8")
    assert "crypto_trade.tournament.v8.kit_eda" in eda

    modules = closure()
    shipped = {
        p.relative_to(lib).as_posix()
        for p in (lib / "crypto_trade" / "tournament" / "v8").rglob("*")
    }
    expected = {module_path(lib, name).relative_to(lib).as_posix() for name in modules} | {
        "crypto_trade/tournament/v8/sdk"
    }
    assert shipped == expected
    for name in modules:
        shipped_file = module_path(lib, name)
        source = module_path(SRC, name)
        assert shipped_file.read_bytes() == source.read_bytes(), name
    for organizer in ("official", "runtime", "jail", "journal", "kit_build", "streams"):
        assert not (lib / "crypto_trade" / "tournament" / "v8" / f"{organizer}.py").exists()
    assert not list(kit_dir.rglob("__pycache__"))
    assert (kit_dir / "docs").is_dir()


def test_the_sdk_ships_byte_identical_twice(kit_dir) -> None:
    source = {p.name: p.read_bytes() for p in SDK.glob("*.py")}
    assert source
    for copy in (kit_dir / "lib" / "t8sdk", kit_dir / "lib" / "crypto_trade/tournament/v8/sdk"):
        assert {p.name for p in copy.iterdir()} == set(source)
        assert {p.name: p.read_bytes() for p in copy.glob("*.py")} == source


# Ruling R-NO-SHIPPED-EVASION-CATALOG: what ships to a team carries prohibitions, never a list of
# what slips past a check. The lists live in an organizer record the kit never copies.
RESIDUALS_RECORD = ROOT / "docs" / "superpowers" / "notes" / "2026-10-04-top40-v8-residuals.md"
CATALOG_MARKERS = (
    "Accepted residuals",
    "accepted residual",
    "slips past",
    "slips through",
    "stays open",
    "does not mediate",
    "UNIX-domain",
    "is not caught",
    "Backstop:",
    "backstop for a",
    "What no check",
    "invisible to every",
    "not guaranteed to be seen here",
    # R-OFF-LEDGER-EVAL: the ledger, kit and invariance passages moved in fix round 3
    "not a boundary",
    "skip the kit",
    "can mint",
    "object.__new__",
    "crafted pickle",
    "between two witness",
    "without the kit",
    "lower bound and is disclosed",
    "not a proof: the team",
    "owns the file and can write",
    "could plant a mount",
    "re-chained",
)


def test_no_shipped_file_carries_a_residual_catalog(kit_dir) -> None:
    shipped = sorted(files_under(kit_dir))
    assert any(name.endswith("source_review.py") for name in shipped)  # the scan sees the kit
    assert any(name.startswith("docs/") for name in shipped)
    found = [
        (name, marker)
        for name in shipped
        for marker in CATALOG_MARKERS
        if marker in (kit_dir / name).read_text(encoding="utf-8", errors="replace")
    ]
    assert found == []


@pytest.mark.skipif(
    not RESIDUALS_RECORD.is_file(),
    reason="Original V8 organizer record is archived and intentionally not imported into V11",
)
def test_the_residual_catalog_moved_to_the_organizer_record() -> None:
    """The markers are real phrases of the moved lists, so the scan above is not vacuous; the
    record names the rulings and is not part of the kit."""

    record = RESIDUALS_RECORD.read_text(encoding="utf-8")
    for marker in ("Historical validation", "lower bound on search", "self-reported",
                   "future observations", "native-tool confinement", "untrusted evidence"):
        assert marker in record, marker
    assert not RESIDUALS_RECORD.resolve().is_relative_to(kit_build.DEFAULT_DOCS.resolve())


def test_the_manifest_hashes_every_file(kit_dir) -> None:
    manifest = json.loads((kit_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == kit_build.KIT_SCHEMA
    files = files_under(kit_dir) - {"MANIFEST.json"}
    assert set(manifest["files"]) == files
    for name, digest in manifest["files"].items():
        assert digest == sha256(kit_dir / name), name
    assert manifest["modules"] == list(closure())
    verified = verify_kit(kit_dir)
    assert verified.kit_sha256 == manifest["kit_sha256"]
    assert manifest["kit_sha256"] == kit_build.kit_digest(manifest)


def test_verify_kit_finds_a_changed_or_an_extra_file(tmp_path) -> None:
    dest = tmp_path / "kit"
    materialise(dest, allow_missing_docs=True, allow_dirty=True)
    target = dest / "lib" / "crypto_trade" / "tournament" / "v8" / "kit.py"
    _writable(dest)
    target.write_bytes(target.read_bytes() + b"\n")
    with pytest.raises(KitBuildError, match="kit.py"):
        verify_kit(dest)
    target.write_bytes(target.read_bytes()[:-1])
    _sealed(dest)
    verify_kit(dest)
    _writable(dest)
    (dest / "lib" / "extra.py").write_text("", encoding="utf-8")
    with pytest.raises(KitBuildError, match="extra.py"):
        verify_kit(dest)


def test_verify_kit_checks_each_files_mode_and_refuses_links(tmp_path) -> None:
    """Gaps fix round 4, R5: the manifest records each file's mode (so the kit's content digest
    covers ``bin/t8``'s executable bit), and ``verify_kit`` checks the files on disk have them --
    regular files, never links."""

    dest = tmp_path / "kit"
    materialise(dest, allow_missing_docs=True, allow_dirty=True)
    manifest = json.loads((dest / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["modes"] == {
        name: "0555" if name.startswith("bin/") else "0444" for name in manifest["files"]
    }
    assert manifest["modes"]["bin/t8"] == "0555"
    shim = dest / "bin" / "t8"
    shim.chmod(0o444)  # the executable bit gone, the bytes untouched
    with pytest.raises(KitBuildError, match="bin/t8 has mode 0444, not the 0555"):
        verify_kit(dest)
    shim.chmod(0o755)
    with pytest.raises(KitBuildError, match="bin/t8 has mode 0755"):
        verify_kit(dest)
    shim.chmod(0o555)
    verify_kit(dest)
    # a link to the very same bytes in place of a file
    target = dest / "lib" / "t8eda" / "__init__.py"
    outside = tmp_path / "outside.py"
    outside.write_bytes(target.read_bytes())
    target.parent.chmod(0o755)
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(KitBuildError, match="t8eda/__init__.py is not a regular file"):
        verify_kit(dest)
    # a manifest that records no mode for a file it lists
    target.unlink()
    target.write_bytes(outside.read_bytes())
    target.chmod(0o444)
    verify_kit(dest)
    path = dest / "MANIFEST.json"
    del manifest["modes"]["bin/t8"]
    manifest["kit_sha256"] = kit_build.kit_digest(manifest)
    dest.chmod(0o755)
    path.chmod(0o644)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(KitBuildError, match="does not record every file's mode"):
        verify_kit(dest)


def _writable(root: Path) -> None:
    for directory, _, names in os.walk(root):
        os.chmod(directory, 0o755)
        for name in names:
            os.chmod(Path(directory) / name, 0o644)


def _sealed(root: Path) -> None:
    """The modes ``materialise`` gives a kit, back."""

    for directory, _, names in os.walk(root, topdown=False):
        for name in names:
            path = Path(directory) / name
            os.chmod(path, kit_build.file_mode(path.relative_to(root).as_posix()))
        os.chmod(directory, 0o555)


def test_the_kit_is_read_only_and_reproducible(kit_dir, tmp_path) -> None:
    for path in kit_dir.rglob("*"):
        assert not path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH), path
    again = materialise(tmp_path / "again", allow_missing_docs=True, allow_dirty=True)
    first = json.loads((kit_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert again.kit_sha256 == first["kit_sha256"]


def test_materialise_refuses_without_the_generated_docs(tmp_path) -> None:
    dest = tmp_path / "kit"
    with pytest.raises(KitBuildError, match="docs"):
        materialise(dest, docs=tmp_path / "no-docs")
    assert not dest.exists()
    partial = tmp_path / "some-docs"
    partial.mkdir()
    (partial / "RULES.md").write_text("# rules\n", encoding="utf-8")
    with pytest.raises(KitBuildError, match="API.md"):
        materialise(dest, docs=partial)
    docs = tmp_path / "docs"
    docs.mkdir()
    for name in DOC_NAMES:
        (docs / name).write_text(f"# {name}\n", encoding="utf-8")
    manifest = materialise(dest, docs=docs, allow_dirty=True)
    assert {p.name for p in (dest / "docs").iterdir()} == set(DOC_NAMES)
    assert all(f"docs/{name}" in manifest.files for name in DOC_NAMES)


def test_materialise_refuses_an_occupied_destination(tmp_path) -> None:
    dest = tmp_path / "kit"
    dest.mkdir()
    (dest / "something").write_text("x", encoding="utf-8")
    with pytest.raises(KitBuildError, match="empty"):
        materialise(dest, allow_missing_docs=True)
    empty = tmp_path / "empty"
    empty.mkdir()
    materialise(empty, allow_missing_docs=True, allow_dirty=True)
    verify_kit(empty)


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t8", "-c", "user.email=t8@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_materialise_refuses_a_dirty_tree_and_records_its_commit(tmp_path) -> None:
    """M5: the kit is built from committed sources -- a closure file with uncommitted changes
    (or untracked) is refused unless ``allow_dirty`` (tests) -- and MANIFEST.json records the
    commit and any dirty file."""

    repo = tmp_path / "repo"
    src = _source_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")
    head = _git(repo, "rev-parse", "HEAD")
    clean = materialise(tmp_path / "clean", src=src, allow_missing_docs=True)
    source = json.loads((tmp_path / "clean" / "MANIFEST.json").read_text())["source"]
    assert source == {"commit": head, "dirty": []}
    verify_kit(clean.root)

    kit_file = src / "crypto_trade" / "tournament" / "v8" / "kit.py"
    kit_file.write_text(kit_file.read_text(encoding="utf-8") + "\n# local edit\n")
    (src / "crypto_trade" / "tournament" / "v8" / "scratch_notes.txt").write_text(
        "x"
    )  # not shipped
    with pytest.raises(KitBuildError, match="kit.py"):
        materialise(tmp_path / "dirty", src=src, allow_missing_docs=True)
    assert not (tmp_path / "dirty").exists()
    materialise(tmp_path / "dirty", src=src, allow_missing_docs=True, allow_dirty=True)
    source = json.loads((tmp_path / "dirty" / "MANIFEST.json").read_text())["source"]
    assert source == {"commit": head, "dirty": ["src/crypto_trade/tournament/v8/kit.py"]}

    _git(repo, "checkout", "--", ".")
    (src / "crypto_trade" / "tournament" / "v8" / "thesis.py").rename(
        src / "crypto_trade" / "tournament" / "v8" / "thesis_old.py"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "rename away")
    (src / "crypto_trade" / "tournament" / "v8" / "thesis.py").write_bytes(
        (src / "crypto_trade" / "tournament" / "v8" / "thesis_old.py").read_bytes()
    )  # the closure needs it, but it is untracked now
    with pytest.raises(KitBuildError, match="thesis.py"):
        materialise(tmp_path / "untracked", src=src, allow_missing_docs=True)


def test_the_kit_ships_the_committed_bytes(tmp_path) -> None:
    """O3: every closure file is copied from ``git show HEAD:<path>``, so a working-tree edit git
    does not report (``--assume-unchanged``) -- or one landing between the check and the copy --
    never ships."""

    repo = tmp_path / "repo"
    src = _source_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")
    relative = "src/crypto_trade/tournament/v8/thesis.py"
    committed = (repo / relative).read_bytes()
    (repo / relative).write_bytes(committed + b"\nSHIPPED_FROM_THE_WORKING_TREE = True\n")
    _git(repo, "update-index", "--assume-unchanged", relative)
    manifest = materialise(tmp_path / "kit", src=src, allow_missing_docs=True)
    assert json.loads((tmp_path / "kit" / "MANIFEST.json").read_text())["source"]["dirty"] == []
    shipped = tmp_path / "kit" / "lib" / "crypto_trade" / "tournament" / "v8" / "thesis.py"
    assert shipped.read_bytes() == committed
    assert manifest.files["lib/crypto_trade/tournament/v8/thesis.py"] == sha256(shipped)


def test_the_default_docs_come_from_the_sources_checkout(tmp_path) -> None:
    """Without ``docs``, the kit ships the docs of the checkout ``src`` belongs to -- never this
    repository's -- read from the recorded commit like every other shipped file."""

    repo = tmp_path / "repo"
    src = _source_tree(repo)
    docs = repo / "tournament" / "top40-v8" / "team-kit" / "docs"
    docs.mkdir(parents=True)
    for name in DOC_NAMES:
        (docs / name).write_text(f"# {name} of the other checkout\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture with docs")
    committed = (docs / "RULES.md").read_bytes()
    (docs / "RULES.md").write_bytes(committed + b"edited after the commit\n")
    _git(repo, "update-index", "--assume-unchanged", "tournament/top40-v8/team-kit/docs/RULES.md")
    materialise(tmp_path / "kit", src=src)  # no docs given, no allow_missing_docs
    shipped = tmp_path / "kit" / "docs"
    assert {p.name for p in shipped.iterdir()} == set(DOC_NAMES)
    assert (shipped / "RULES.md").read_bytes() == committed
    assert (shipped / "API.md").read_text(encoding="utf-8") == "# API.md of the other checkout\n"


def test_files_outside_the_checkout_are_refused(tmp_path) -> None:
    """O3: a shipped file the checkout does not hold -- docs from elsewhere -- is refused."""

    repo = tmp_path / "repo"
    src = _source_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")
    docs = tmp_path / "elsewhere"
    docs.mkdir()
    for name in DOC_NAMES:
        (docs / name).write_text(f"# {name}\n", encoding="utf-8")
    with pytest.raises(KitBuildError, match="outside"):
        materialise(tmp_path / "kit", src=src, docs=docs)
    assert not (tmp_path / "kit").exists()
    with pytest.raises(KitBuildError, match="outside"):
        kit_build.source_state([docs / "RULES.md"], src=src, allow_dirty=False)


def test_materialise_outside_a_repository_needs_allow_dirty(tmp_path) -> None:
    src = _source_tree(tmp_path / "plain")
    with pytest.raises(KitBuildError, match="commit"):
        materialise(tmp_path / "kit", src=src, allow_missing_docs=True)
    materialise(tmp_path / "kit", src=src, allow_missing_docs=True, allow_dirty=True)
    source = json.loads((tmp_path / "kit" / "MANIFEST.json").read_text())["source"]
    assert source["commit"] is None


# --------------------------------------------------------------------------------------------------
# the kit, run as a jail runs it


THREADS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")


@pytest.fixture(scope="module")
def jail_mount(tmp_path_factory) -> Path:
    generation = make_fixture_store(
        tmp_path_factory.mktemp("jail-data"), weeks=331, start="2020-01-06"
    )
    return make_fixture_mount(generation, IS_END)


def jailed(
    kit_dir: Path, lane: Path, clock: Path, mount: Path, *command: str, timeout: int = 900,
    trial_socket: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run ``command`` (``/work/kit/bin/t8`` by default) as a team's jail would, with the
    repository out of reach: its ``src`` and ``tests`` behind empty tmpfs mounts, the venv's
    editable ``.pth`` masked, ``/tmp`` private. The kit is ``/work/kit``, the lane
    ``/work/lane`` (the cwd), the IS mount ``/work/data/is-<id>`` and the clock ``/clock``."""

    jail = ["bwrap", "--die-with-parent"]
    for directory in ("/usr", "/lib", "/lib64", "/bin", "/etc", "/home"):
        if Path(directory).exists():
            jail += ["--ro-bind", directory, directory]
    for hidden in repository_sources():
        if hidden.is_relative_to("/home"):  # under /tmp they vanish with the private /tmp
            jail += ["--tmpfs", str(hidden)]
    for pth in editable_pths():
        jail += ["--ro-bind", "/dev/null", str(pth)]
    jail += ["--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev"]
    jail += ["--ro-bind", str(kit_dir), "/work/kit", "--bind", str(lane), "/work/lane"]
    jail += ["--ro-bind", str(mount), f"/work/data/{mount.name}", "--ro-bind", str(clock), "/clock"]
    if trial_socket is not None:
        jail += ["--ro-bind", str(trial_socket), "/work/lane/.t8-trials"]
    jail += ["--chdir", "/work/lane", "--"]
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "T8_PYTHON": sys.executable,
        "T8_DATA": "/work/data",
        "T8_CLOCK": "/clock",
        **dict.fromkeys(THREADS, "1"),
    }
    argv = (
        list(command) if command and command[0].startswith("/") else ["/work/kit/bin/t8", *command]
    )
    return subprocess.run(
        [*jail, *argv], env=env, capture_output=True, text=True, timeout=timeout, check=False
    )


def editable_pths() -> list[Path]:
    return sorted(Path(sys.prefix).glob("lib/python3*/site-packages/_editable_impl_*.pth"))


def repository_sources() -> list[Path]:
    """Every directory the repository's code could be imported from: this checkout's ``src``
    and ``tests``, and whatever source directory the venv's editable install points at."""

    found = [ROOT / "src", ROOT / "tests"]
    for pth in editable_pths():
        for line in pth.read_text(encoding="utf-8").splitlines():
            if line.startswith("/") and Path(line).is_dir():
                found.append(Path(line))
    return list(dict.fromkeys(found))


def _needs_bwrap() -> None:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")


@pytest.fixture
def kit_trial_server(kit_dir, jail_mount, tmp_path):
    host = tmp_path / "organizer-only"
    host.mkdir()
    manifest = json.loads((kit_dir / "MANIFEST.json").read_text())
    service = TrialService(
        tmp_path / "s.sock", host / "official-trials.jsonl",
        kit_sha=manifest["kit_sha256"], policy_sha=policy_sha256(),
        mount_id=jail_mount.name.removeprefix("is-"),
        deadline=lambda: time.time() + 900, max_source=POLICY.review.max_source_chars,
        transport="fifo",
    )
    service.start()
    try:
        yield service
    finally:
        service.stop()


def test_eval_and_submit_run_from_the_materialised_kit_without_the_repo(
    kit_dir, jail_mount, tmp_path, kit_trial_server
) -> None:
    """``bin/t8 eval`` then ``submit`` in a jail where the repository cannot be imported: the
    shim's ``PYTHONPATH=<kit>/lib`` is all there is. The ledger is the jail's
    organizer socket; its ledger and retained source stay outside the jail. Submit reads the
    deadline from ``/clock``."""

    _needs_bwrap()
    lane = tmp_path / "lane"
    lane.mkdir()
    clock = tmp_path / "clock"
    write_strategy(lane / "strategy")
    write_budget(clock)
    done = jailed(kit_dir, lane, clock, jail_mount, "eval", "strategy/strategy.py", "--label", "j",
                  trial_socket=kit_trial_server.path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[0].startswith("[budget] 4h12m left")
    manifest = json.loads((kit_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert f"kit {manifest['kit_sha256'][:12]}" in done.stdout  # the copy's identity, not src's
    summary = json.loads((lane / "runs" / "0001" / "summary.json").read_text(encoding="utf-8"))
    assert summary["kit_sha256"] == manifest["kit_sha256"]
    assert summary["mount_id"] == jail_mount.name.removeprefix("is-")
    assert summary["decisions"] == len(stage_mondays(Stage.IS))
    ledger = kit_trial_server.ledger.verify()
    assert ledger.evaluations == 1 and ledger.completed == 1
    assert not (lane / "ledger.jsonl").exists()
    assert len(list(kit_trial_server.sources.iterdir())) == 1

    write_budget(clock)
    done = jailed(
        kit_dir, lane, clock, jail_mount, "submit", "1", trial_socket=kit_trial_server.path
    )
    assert done.returncode == 0, done.stdout + done.stderr
    receipt = json.loads((lane / "outbox" / "SUBMISSION.json").read_text(encoding="utf-8"))
    assert receipt["candidate_sha"] == summary["candidate_sha"]
    write_budget(clock, remaining=0.0)
    (lane / "outbox" / "SUBMISSION.json").chmod(0o644)
    (lane / "outbox" / "SUBMISSION.json").unlink()
    done = jailed(
        kit_dir, lane, clock, jail_mount, "submit", "1", trial_socket=kit_trial_server.path
    )
    assert done.returncode == 5, done.stdout + done.stderr
    assert not (lane / "outbox" / "SUBMISSION.json").exists()

    probe = jailed(
        kit_dir,
        lane,
        clock,
        jail_mount,
        sys.executable,
        "-B",
        "-s",
        "-c",
        # The repository's sources come FIRST on sys.path: only the jail's masks hide them (O4).
        f"import sys; sys.path[:0] = {[str(p) for p in repository_sources()]!r}\n"
        "try:\n    import crypto_trade\n    print('repo: VISIBLE', crypto_trade.__file__)\n"
        "    raise SystemExit(3)\nexcept ModuleNotFoundError:\n    print('repo: hidden')\n"
        "sys.path.insert(0, '/work/kit/lib')\n"
        "import crypto_trade, crypto_trade.tournament.v8.kit as k, t8sdk, t8eda;"
        "print(crypto_trade.__file__); print(k.__file__); print(t8sdk.__file__);"
        "print(t8eda.__file__)\n"
        "try:\n    import crypto_trade.tournament.v8.official\nexcept ImportError:\n"
        "    print('official: absent')",
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    lines = probe.stdout.splitlines()
    assert lines[0] == "repo: hidden"
    assert lines[-1] == "official: absent"
    for line in lines[1:-1]:
        assert line.startswith("/work/kit/lib/"), line


DECOYS = {
    "json.py": "raise SystemExit('DECOY json')\n",
    "random.py": "raise SystemExit('DECOY random')\n",
    "signal.py": "raise SystemExit('DECOY signal')\n",
    "numbers.py": "raise SystemExit('DECOY numbers')\n",
    "crypto_trade/__init__.py": "",
    "crypto_trade/tournament/__init__.py": "",
    "crypto_trade/tournament/v8/__init__.py": "",
    "crypto_trade/tournament/v8/kit.py": "print('DECOY kit'); raise SystemExit(99)\n",
}


def test_lane_files_never_shadow_the_kit(kit_dir, jail_mount, tmp_path) -> None:
    """I1: teams run ``t8`` from their lane. Modules named like the standard library's, or a
    copy of the kit's own package, in the working directory never replace the kit: every
    command still runs the real kit and prints the budget line first."""

    _needs_bwrap()
    from tests.tournament.test_v8_kit import COMMANDS

    lane = tmp_path / "lane"
    clock = tmp_path / "clock"
    for name, text in DECOYS.items():
        (lane / name).parent.mkdir(parents=True, exist_ok=True)
        (lane / name).write_text(text, encoding="utf-8")
    for name, args in COMMANDS.items():
        write_budget(clock)
        done = jailed(kit_dir, lane, clock, jail_mount, *args, timeout=300)
        assert "DECOY" not in done.stdout + done.stderr, (name, done.stdout, done.stderr)
        assert done.returncode != 99, name
        assert done.stdout.splitlines()[0].startswith("[budget] 4h12m left"), (name, done.stdout)
