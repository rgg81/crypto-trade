"""Real-path guards for V10 state; previous editions and symlink aliases are refused."""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import tempfile
from pathlib import Path

from .policy import ROOT


def private_root(path, *, synthetic=False):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError("V10 roots cannot contain symlink or traversal aliases")
    anchors = (
        (Path(tempfile.gettempdir()).resolve(),)
        if synthetic
        else (
            ROOT / "state/top40v10",
            ROOT / "data/top40v10",
            ROOT / "tournament/top40-v10/private",
            Path.home() / ".top40v10-stage",
        )
    )
    if not any(path == anchor or path.is_relative_to(anchor) for anchor in anchors):
        raise ValueError("a separate V10 persistent root is required")
    if synthetic and any("top40v9" in part or "top40-v9" in part for part in path.parts):
        raise ValueError("synthetic roots cannot target another edition")
    return path


@contextlib.contextmanager
def exclusive(path, *, synthetic=False):
    path = private_root(path, synthetic=synthetic)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "a") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("V10 lock requires an owned regular file without aliases")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
