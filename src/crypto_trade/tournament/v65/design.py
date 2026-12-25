"""The V65 design file and its freeze (PLAN.md section 4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
DESIGN = "tournament/top40-v65/design.json"
FROZEN = "tournament/top40-v65/FROZEN.json"
_CODE = "src/crypto_trade/tournament/"
# Everything that decides a verdict. A change after the freeze shows up in changed_since_freeze.
LAW = (
    DESIGN,
    *(_CODE + "v65/" + name for name in ("design.py", "exam.py", "exam_b.py", "verdict.py")),
    *(_CODE + "v63/" + name for name in ("generalization.py", "regime_evaluation.py")),
    *(_CODE + "v9/" + name for name in ("coupled.py", "engine.py")),
)


def load() -> dict:
    return check(json.loads((ROOT / DESIGN).read_text()))


def interval(period: dict) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The first day and the exclusive last day, both midnight UTC."""

    start, end = (pd.Timestamp(period[key]) for key in ("start", "end"))
    if any(str(t.tz) != "UTC" or t != t.normalize() for t in (start, end)) or start >= end:
        raise ValueError(f"not a period of whole UTC days: {period}")
    return start, end


def check(design: dict) -> dict:
    """Refuse a calendar in which teams could see a sealed day, or labels could reach into one."""

    calendar = design["calendar"]
    visible, holdout = interval(calendar["visible"]), interval(calendar["holdout"])
    gap = pd.Timedelta(days=design["engine"]["label_horizon_days"])
    if visible[1] + gap > holdout[0]:
        raise ValueError("the visible period must end at least one label before the holdout")
    if holdout[1] + gap > pd.Timestamp(calendar["catchup"]["earliest_start"]):
        raise ValueError("the holdout must end at least one label before the catchup")
    return design


def _hashes(root: Path) -> dict[str, str]:
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in LAW}


def freeze(reason: str) -> None:
    """Record the law as it is now. Each later freeze is added with its reason, never replaced."""

    path = ROOT / FROZEN
    history = json.loads(path.read_text()) if path.exists() else []
    at = pd.Timestamp.now(tz="UTC").floor("s").isoformat()
    history.append(dict(at=at, reason=reason, files=_hashes(ROOT)))
    path.write_text(json.dumps(history, indent=2) + "\n")


def changed_since_freeze(root: Path = ROOT) -> list[str]:
    """The files that differ from the last freeze."""

    frozen = json.loads((root / FROZEN).read_text())[-1]["files"]
    return [name for name, value in _hashes(root).items() if frozen.get(name) != value]
