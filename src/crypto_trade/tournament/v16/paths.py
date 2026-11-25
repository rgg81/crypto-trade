"""Real V14-only private roots; synthetic work may use dedicated temporary trees."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .runtime import ROOT


def private_root(path, *, synthetic=False):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError("V14 roots cannot contain symlink aliases")
    anchors = (
        (Path(tempfile.gettempdir()).resolve(), ROOT / "tournament/top40-v16/private/canaries")
        if synthetic
        else (
            ROOT / "state/top40v16",
            ROOT / "data/top40v16",
            ROOT / "tournament/top40-v16/private",
            ROOT / "paper-top40v16",
            Path.home() / ".top40v16-stage",
        )
    )
    if not any(path.is_relative_to(anchor) and path != anchor for anchor in anchors):
        raise ValueError("a separate V14 organizer root is required")
    if any(re.search(r"top40-?v(?!16(?:\D|$))\d+", part) for part in path.parts):
        raise ValueError("V16 roots cannot target another edition")
    return path