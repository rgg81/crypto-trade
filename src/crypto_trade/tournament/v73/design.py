"""The V73 design file and its freeze (PLAN.md)."""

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

    V73 returns to the forward arrow of time: the field designs on 2021-2024 and the two
    sealed periods are LATER — 2024-07..2026-07 (holdout) and 2026-07..2026-12 (catchup),
    2.5 hidden years. A live desk only ever trades the future of its training tape, and V71
    showed the inverted geometry's visible score anti-predicts its seal (rho -0.23). The
    blindness laws: the teams' mount ends before the holdout starts, a maturity gap separates
    each graded window from the next, and the spot intro years precede the graded futures.
    """

    periods = {k: v for k, v in design["calendar"].items() if k != "visible_history"}
    calendar = {part: interval(period) for part, period in periods.items()}
    gap = pd.Timedelta(days=design["engine"]["label_horizon_days"])
    if set(calendar) != set(MARKET) or "visible_history" not in design["calendar"]:
        raise ValueError(f"the calendar must hold {sorted(MARKET)} plus visible_history")
    history = pd.Timestamp(design["calendar"]["visible_history"])
    if not history <= calendar["futures"][0] < calendar["futures"][1]:
        raise ValueError("the teams' history floor must precede the graded futures window")
    if calendar["futures"][1] + gap > calendar["holdout"][0]:
        raise ValueError("a maturity gap must separate the visible years from the holdout")
    if calendar["holdout"][1] + gap > calendar["catchup"][0]:
        raise ValueError("a maturity gap must separate the two sealed periods (V68 law V4)")
    if calendar["spot"][1] > calendar["futures"][0]:
        raise ValueError("the spot intro years must precede the graded futures years")
    if not calendar["spot"][0] < calendar["spot"][1] <= calendar["holdout"][0]:
        raise ValueError("the spot intro years must precede the sealed years")
    return design


# The five 36-week blocks of V73's graded futures window (2021-01-18 .. 2024-07-01, 180
# weeks, every week 40/40 coins). The visible score (law P3-V73) is the CERTAINTY-ADJUSTED
# SEASONALITY: mean minus std of the blocks' unique Sharpes — not the average (V68, rho
# -0.17) and not the minimum (V71, rho -0.23), both of which the seals falsified as
# generalization predictors.
ERAS = (
    ("the 2021 mania and the May crash", "2021-01-18", "2021-09-27"),
    ("the autumn mania, the December top and the LUNA collapse", "2021-09-27", "2022-06-06"),
    ("the 2022 unwind and the FTX implosion", "2022-06-06", "2023-02-13"),
    ("the winter and the range after FTX", "2023-02-13", "2023-10-23"),
    ("the ETF run and the March 2024 top", "2023-10-23", "2024-07-01"),
)

# The structural gate beside the score: no season may be catastrophic. Mirrored in
# design.json's visible_score.gates; v73_lint_design keeps the two in step.
WORST_BLOCK_FLOOR = -1.0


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
