"""The V68 design file and its freeze (PLAN.md)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v65.design import interval

ROOT = Path(__file__).resolve().parents[4]
HOME = ROOT / "tournament/top40-v73"
# Which market each part of the calendar replays.
MARKET = {"spot": "spot", "futures": "futures", "holdout": "futures", "catchup": "futures"}
VISIBLE = ("spot", "futures")
_CODE = "src/crypto_trade/tournament/"
# Everything that decides a verdict. A change after the freeze shows up in changed_since_freeze.
LAW = (
    "tournament/top40-v73/design.json",
    "tournament/top40-v73/data-spot.json",
    "tournament/top40-v73/data-futures.json",
    "tournament/top40-v73/controls/strategy.py",
    *(_CODE + "v73/" + name for name in ("design.py", "data.py", "exam.py", "verdict.py")),
    *(_CODE + "v66/" + name for name in ("data.py", "verdict.py")),
    *(_CODE + "v65/" + name for name in ("design.py", "exam.py", "verdict.py")),
    *(_CODE + "v63/" + name for name in ("generalization.py", "regime_evaluation.py")),
    *(_CODE + "v9/" + name for name in ("coupled.py", "engine.py", "broker.py")),
)


def load() -> dict:
    return check(json.loads((HOME / "design.json").read_text()))


def check(design: dict) -> dict:
    """Refuse a calendar in which the teams' data touches a hidden period.

    V73 inverts the usual order: the field tunes on the recent tape (2024-26) and the two sealed
    periods are EARLIER — the 2021-23 blow-up era that no verdict on the corrected, delisting-
    carrying universe has ever rendered. The same blindness laws apply, mirrored: the teams'
    replayed history must start after the catchup ends, not before the holdout starts.
    """

    periods = {k: v for k, v in design["calendar"].items() if k != "visible_history"}
    calendar = {part: interval(period) for part, period in periods.items()}
    gap = pd.Timedelta(days=design["engine"]["label_horizon_days"])
    if set(calendar) != set(MARKET) or "visible_history" not in design["calendar"]:
        raise ValueError(f"the calendar must hold {sorted(MARKET)} plus visible_history")
    history = pd.Timestamp(design["calendar"]["visible_history"])
    if calendar["futures"][0] < history:
        raise ValueError("the graded futures years must start after the teams' history floor")
    if calendar["catchup"][1] + gap > history:
        raise ValueError("the teams' history must begin a label horizon after the catchup ends")
    if calendar["holdout"][1] + gap > calendar["catchup"][0]:
        raise ValueError("a maturity gap must separate the two sealed periods (V68 law V4)")
    if calendar["spot"][1] > calendar["holdout"][0]:
        raise ValueError("the spot intro years must precede the sealed years")
    if not calendar["spot"][0] < calendar["spot"][1] <= history < calendar["futures"][1]:
        raise ValueError("visible_history must sit between the spot years and the futures end")
    return design


# The five weather years of V73's visible tape: 130 graded futures weeks, five exactly equal
# 26-week eras (2024-07-01 .. 2026-12-28). Round 1 measures an idea era by era: the effect must
# show in at least four of them, and the era-minimum — not the average — is the visible score.
ERAS = (
    ("the melt-up and the December dump", "2024-07-01", "2024-12-30"),
    ("the blow-off top and the spring flush", "2024-12-30", "2025-06-30"),
    ("the summer rally and the autumn cascade", "2025-06-30", "2025-12-29"),
    ("the 2026 bleed", "2025-12-29", "2026-06-29"),
    ("the whipsaw finish", "2026-06-29", "2026-12-28"),
)


def store_id(market: str) -> str:
    return json.loads((HOME / f"data-{market}.json").read_text())


def _hashes(root: Path) -> dict[str, str]:
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in LAW}


def freeze(reason: str) -> None:
    """Record the law as it is now. Each later freeze is added with its reason, never replaced."""

    path = HOME / "FROZEN.json"
    history = json.loads(path.read_text()) if path.exists() else []
    at = pd.Timestamp.now(tz="UTC").floor("s").isoformat()
    history.append(dict(at=at, reason=reason, files=_hashes(ROOT)))
    path.write_text(json.dumps(history, indent=2) + "\n")


def changed_since_freeze() -> list[str]:
    frozen = json.loads((HOME / "FROZEN.json").read_text())[-1]["files"]
    return [name for name, value in _hashes(ROOT).items() if frozen.get(name) != value]
