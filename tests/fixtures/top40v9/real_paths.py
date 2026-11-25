"""The real tournament paths no test may create or modify anything under (Task 38, the probe
incident).

A reviewer's probe once called production code without overrides: its defaults wrote two fake stages
into the real stage root (``~/.top40v9-stage``) and a priority-salt directory into the tournament's
``private/``. Every production entry point defaults to the real paths -- the stage root
(``jail.STAGE_ROOT``), the private directory (``probes.PRIVATE_DIR``: the tournament journal, the
stage map, the rounds, the witness, the priority and freeze salts, the activations, the official and
holdout runs, the decisions), the rehearsal and its archive (``round.REHEARSAL_DIR``) and the paper
desks (``paper-top40v9``) -- so a test must always pass its own.

:func:`real_paths_untouched` is the guard, made autouse for every tournament test by
``tests/tournament/conftest.py``: it takes a :func:`snapshot` of every real path when the session
starts and again when it ends, and fails the run (an error at the session's teardown) naming
every entry created, removed or modified (:func:`differences`). The entries already there before
the session -- the probe's stray stages and salts among them, which only the user may remove --
are part of the first snapshot and never reported. A path is compared by its type, mode, size,
mtime, inode and link target: reading never moves any of them.

The paths are computed here, independently of the modules a test may monkeypatch, from the same
definitions (``test_v8_real_paths`` pins them to the production constants).

:func:`real_paths_unread` is the read guard (R-TEST-REAL-READS), autouse the same way: a test that
opens or lists anything under the real paths depends on the tournament's state, and passes or fails
as the tournament moves (a test once read the real stage map, empty until the stages were
provisioned). An audit hook (:data:`READ_EVENTS`), active only while a test and its function
fixtures run, fails that test, naming each read; the session's snapshots and other sessions'
fixtures are never watched. It sees this process only: a test's subprocess is the write guard's.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
TOURNAMENT_DIR = REPO_ROOT / "tournament" / "top40-v9"


def real_paths() -> tuple[Path, ...]:
    """The real paths a test never writes under: the stage root, the private directory (with the
    tournament journal), the rehearsal and its archive, the paper desks' root."""

    return (
        Path.home() / ".top40v9-stage",
        Path.home() / ".top40v8-stage",
        TOURNAMENT_DIR / "private",
        TOURNAMENT_DIR / "rehearsal",
        TOURNAMENT_DIR / "rehearsal-archive",
        REPO_ROOT / "paper-top40v9",
        Path.home() / ".top40v10-stage",
        REPO_ROOT / "tournament/top40-v10/private",
        REPO_ROOT / "tournament/top40-v10/rehearsal",
        REPO_ROOT / "tournament/top40-v10/rehearsal-archive",
        REPO_ROOT / "state/top40v10",
        REPO_ROOT / "data/top40v10",
        REPO_ROOT / "paper-top40v10",
        Path.home() / ".top40v11-stage",
        REPO_ROOT / "tournament/top40-v11/private",
        REPO_ROOT / "state/top40v11",
        REPO_ROOT / "data/top40v11",
        REPO_ROOT / "paper-top40v11",
        Path.home() / ".top40v12-stage",
        REPO_ROOT / "tournament/top40-v12/private",
        REPO_ROOT / "state/top40v12",
        REPO_ROOT / "data/top40v12",
        REPO_ROOT / "paper-top40v12",
        Path.home() / ".top40v13-stage",
        REPO_ROOT / "tournament/top40-v13/private",
        REPO_ROOT / "state/top40v13",
        REPO_ROOT / "data/top40v13",
        REPO_ROOT / "paper-top40v13",
    )


Entry = tuple[str, int, int, int, int, str]


def _entry(path: Path, status: os.stat_result) -> Entry:
    if stat.S_ISLNK(status.st_mode):
        kind, target = "link", os.readlink(path)
    elif stat.S_ISDIR(status.st_mode):
        kind, target = "dir", ""
    else:
        kind, target = "file", ""
    size = 0 if kind == "dir" else status.st_size
    return (kind, status.st_mode, size, status.st_mtime_ns, status.st_ino, target)


def _walk(root: Path) -> Iterator[tuple[Path, Entry]]:
    try:
        status = root.lstat()
    except FileNotFoundError:
        return
    yield root, _entry(root, status)
    if not stat.S_ISDIR(status.st_mode):
        return
    try:
        children = sorted(os.scandir(root), key=lambda item: item.name)
    except PermissionError:
        return
    for child in children:
        yield from _walk(Path(child.path))


def snapshot(roots: tuple[Path, ...] | None = None) -> dict[str, Entry]:
    """Every entry under ``roots`` (default :func:`real_paths`), never following a link, by its
    absolute path: type, mode, size, mtime (ns), inode and link target."""

    found: dict[str, Entry] = {}
    for root in real_paths() if roots is None else roots:
        for path, entry in _walk(Path(root)):
            found[str(path)] = entry
    return found


def differences(before: Mapping[str, Entry], after: Mapping[str, Entry]) -> list[str]:
    """Every entry created, removed or modified between two snapshots, named."""

    out = [f"created {path}" for path in sorted(set(after) - set(before))]
    out += [f"removed {path}" for path in sorted(set(before) - set(after))]
    out += [
        f"modified {path}"
        for path in sorted(set(before) & set(after))
        if before[path] != after[path]
    ]
    return out


@pytest.fixture(scope="session", autouse=True)
def real_paths_untouched() -> Iterator[None]:
    """Fail the test run if anything under the real tournament paths was created, removed or
    modified while it ran (see the module docstring)."""

    before = snapshot()
    yield
    changed = differences(before, snapshot())
    if changed:
        shown = "\n  ".join(changed[:40])
        more = f"\n  ... and {len(changed) - 40} more" if len(changed) > 40 else ""
        pytest.fail(
            "a test wrote under the real tournament paths (pass explicit overrides: the stage "
            f"root, the journal, the private directory):\n  {shown}{more}",
            pytrace=False,
        )


# --------------------------------------------------------------------------------------------------
# the read guard (R-TEST-REAL-READS)

READ_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "sqlite3.connect"})


class RealPathReadError(AssertionError):
    """A test opened or listed something under the real tournament paths."""


_GUARD: dict = {"active": False, "roots": (), "reads": []}


def _roots() -> tuple[str, ...]:
    found: list[str] = []
    for root in real_paths():
        for form in (os.path.abspath(root), os.path.realpath(root)):
            if form not in found:
                found.append(form)
    return tuple(found)


def _audit(event: str, args: tuple) -> None:
    if not _GUARD["active"] or event not in READ_EVENTS or not args:
        return
    target = args[0]
    if target is None or isinstance(target, int):
        return
    try:
        path = os.path.normpath(os.path.join(os.getcwd(), os.fsdecode(os.fspath(target))))
    except TypeError:
        return
    if any(path == root or path.startswith(root + os.sep) for root in _GUARD["roots"]):
        _GUARD["reads"].append(f"{event} {path}")
        raise RealPathReadError(f"a test read the real tournament path {path} ({event})")


sys.addaudithook(_audit)  # inert until a test runs (it cannot be removed)


@pytest.fixture(autouse=True)
def real_paths_unread() -> Iterator[None]:
    """Fail a test that opened or listed anything under the real tournament paths while it and
    its function fixtures ran (see the module docstring)."""

    _GUARD.update(roots=_roots(), reads=[], active=True)
    try:
        yield
    finally:
        _GUARD["active"] = False
    reads = list(dict.fromkeys(_GUARD["reads"]))
    if reads:
        pytest.fail(
            "a test read the real tournament paths (pass explicit overrides: the stage root, the "
            "stage map, the journal, the private directory):\n  " + "\n  ".join(reads[:20]),
            pytrace=False,
        )
