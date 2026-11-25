"""Real V13-only private roots; synthetic work may use dedicated temporary trees."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .runtime import ROOT


def private_root(path, *, synthetic=False):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError("V13 roots cannot contain symlink aliases")
    anchors = (
        (Path(tempfile.gettempdir()).resolve(), ROOT / "tournament/top40-v13/private/canaries")
        if synthetic
        else (
            ROOT / "state/top40v13",
            ROOT / "data/top40v13",
            ROOT / "tournament/top40-v13/private",
            ROOT / "paper-top40v13",
            Path.home() / ".top40v13-stage",
        )
    )
    if not any(path.is_relative_to(anchor) and path != anchor for anchor in anchors):
        raise ValueError("a separate V13 organizer root is required")
    if any(re.search(r"top40-?v(?!13(?:\D|$))\d+", part) for part in path.parts):
        raise ValueError("V13 roots cannot target another edition")
    return path
