"""Rehearse V65's grading with the last books of V62 and V63 on the correct data.

    taskset -c 19 uv run python tools/v65_rehearsal.py            # finished books are skipped
    taskset -c 19 uv run python tools/v65_rehearsal.py --summary  # only the table

Those editions were graded on coins that all survived to 2026, so the engine never met a delisting.
Here it does. Only visible dates are replayed: 2021 to 2022, then 2023 and 2024 as the holdout.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections import Counter

import v65_controls as controls

from crypto_trade.tournament.v65 import design, exam

OUT = design.ROOT / "state/top40v65/rehearsal"
WORKTREES = design.ROOT.parent
ROUNDS = {
    62: "quant-portfolio-blind-top40-v62/state/top40v62/paper-view/simple",
    63: "quant-portfolio-blind-top40-v63/state/top40v63/*/*/simple",
}


def books() -> dict:
    """Each team's third round, copied here: the engine must not write in another worktree."""

    found = {}
    for edition, pattern in ROUNDS.items():
        kit = design.ROOT / f"tournament/top40-v{edition}/private/kit-v{edition}"
        for source in sorted(WORKTREES.glob(f"{pattern}/team-*-r3/bundles/*/strategy.py")):
            team = source.parents[2].name.removesuffix("-r3")
            name = f"v{edition}-{team}"
            if name in found:
                raise ValueError(f"{name} has more than one bundle")
            copy = OUT / "books" / name / "strategy.py"
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, copy)
            bundle = json.loads(source.parent.with_suffix(".json").read_text())
            found[name] = (copy, kit, bundle["configuration"])
    return found


def recorder(runs: list):
    """Keep what the engine reports beyond the exam's own numbers."""

    original = exam.run_coupled

    def recorded(*args, **kwargs):
        result = original(*args, **kwargs)
        runs.append(result)
        return result

    exam.run_coupled = recorded

    def after() -> dict:
        kinds = ("visible", "exam_a", "exam_b")
        if len(runs) != len(kinds):
            raise ValueError(f"expected {len(kinds)} replays, saw {len(runs)}")
        engine = {
            kind: {
                "events": dict(Counter(r.simulation.events.kind)),
                "fills": dict(Counter(r.simulation.fills.reason)),
                "decisions": dict(Counter(week.status for week in r.stream.weeks)),
            }
            for kind, r in zip(kinds, runs)
        }
        runs.clear()
        return {"engine": engine}

    return after


def summary() -> None:
    results = {p.stem: json.loads(p.read_text()) for p in sorted(OUT.glob("v*.json"))}
    total: dict[str, Counter] = {"events": Counter(), "fills": Counter(), "decisions": Counter()}
    for name, r in results.items():
        for replay in r["engine"].values():
            for kind, counts in total.items():
                counts.update(replay[kind])
        score = "none" if r["score"] is None else f"{r['score']:+.2f}"
        print(
            f"{name:12} visible {r['visible_sharpe']:+.2f}  score {score}  "
            f"advances {r['advances']!s:5}  {', '.join(r['failed'])}"
        )
    for kind, counts in total.items():
        print(f"{kind}: {dict(counts)}")


if __name__ == "__main__":
    if "--summary" not in sys.argv:
        controls.run(books(), OUT, after=recorder([]))
    summary()
