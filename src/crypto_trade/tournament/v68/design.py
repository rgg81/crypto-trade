"""The V68 design file and its freeze (PLAN.md)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v65.design import interval

ROOT = Path(__file__).resolve().parents[4]
HOME = ROOT / "tournament/top40-v68"
# Which market each part of the calendar replays.
MARKET = {"spot": "spot", "futures": "futures", "holdout": "futures", "catchup": "futures"}
VISIBLE = ("spot", "futures")
_CODE = "src/crypto_trade/tournament/"
# Everything that decides a verdict. A change after the freeze shows up in changed_since_freeze.
LAW = (
    "tournament/top40-v68/design.json",
    "tournament/top40-v68/data-spot.json",
    "tournament/top40-v68/data-futures.json",
    "tournament/top40-v68/controls/strategy.py",
    *(_CODE + "v68/" + name for name in ("design.py", "data.py", "exam.py", "verdict.py")),
    *(_CODE + "v66/" + name for name in ("data.py", "verdict.py")),
    *(_CODE + "v65/" + name for name in ("design.py", "exam.py", "verdict.py")),
    *(_CODE + "v63/" + name for name in ("generalization.py", "regime_evaluation.py")),
    *(_CODE + "v9/" + name for name in ("coupled.py", "engine.py", "broker.py")),
)


def load() -> dict:
    return check(json.loads((HOME / "design.json").read_text()))


def check(design: dict) -> dict:
    """Refuse a calendar in which the teams' data touches a hidden period."""

    calendar = {part: interval(period) for part, period in design["calendar"].items()}
    gap = pd.Timedelta(days=design["engine"]["label_horizon_days"])
    if set(calendar) != set(MARKET):
        raise ValueError(f"the calendar must hold {sorted(MARKET)}")
    if calendar["futures"][1] + gap > calendar["holdout"][0]:
        raise ValueError("the teams' data must end at least one label before the holdout")
    if calendar["holdout"][1] + gap > calendar["catchup"][0]:
        raise ValueError("a maturity gap must separate the two sealed periods (V68 law V4)")
    if calendar["spot"][1] > calendar["futures"][0]:
        raise ValueError("the futures years must follow the spot years")
    return design


# The five market eras of the deep tape (PLAN.md). Round 1 measures an idea era by era: the effect
# must show in at least four of them, and no single year may carry most of it.
ERAS = (
    ("the 2017-18 mania and crash", "2017-09-01", "2018-12-31"),
    ("the 2019 grind", "2019-01-01", "2020-02-29"),
    ("the 2020 flash crash and revival", "2020-03-01", "2021-01-17"),
    ("the 2021-22 top and the blow-ups", "2021-01-18", "2022-12-31"),
    ("the 2023-24 flat recovery", "2023-01-01", "2024-06-24"),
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
