"""Real-path guards for V11 state; previous editions and symlink aliases are refused."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import tempfile
from pathlib import Path

from .policy import ROOT


def private_root(path, *, synthetic=False):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError("V11 roots cannot contain symlink or traversal aliases")
    anchors = (
        (Path(tempfile.gettempdir()).resolve(), ROOT / "tournament/top40-v11/private/canaries")
        if synthetic
        else (
            ROOT / "state/top40v11",
            ROOT / "data/top40v11",
            ROOT / "tournament/top40-v11/private",
            Path.home() / ".top40v11-stage",
        )
    )
    if not any(path == anchor or path.is_relative_to(anchor) for anchor in anchors):
        raise ValueError("a separate V11 persistent root is required")
    if synthetic and any(re.search(r"top40-?v(?!11(?:\D|$))\d+", part) for part in path.parts):
        raise ValueError("synthetic roots cannot target another edition")
    return path


@contextlib.contextmanager
def exclusive(path, *, synthetic=False):
    path = private_root(path, synthetic=synthetic)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "a") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("V11 lock requires an owned regular file without aliases")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
