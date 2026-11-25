"""Produce V16's own calibration: declare the criteria, run the experiment, bind it.

The design cannot freeze without this, and the point of it is to answer the question the new gates
raise: what can a gate at breadth 12, |net| 0.05 and |beta| 0.15 actually detect, and with what
error. Reusing V14's calibration would repeat the failure this edition exists to correct - a
threshold nobody re-derived deciding the outcome.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, "src")

from crypto_trade.tournament.v16.calibration import bind_calibration, declare, execute
from crypto_trade.tournament.v16.runtime import ROOT

DESIGN = Path("tournament/top40-v16/design.json")
ROOT_DIR = ROOT / "tournament/top40-v16/private/calibration-v16"


def main():
    design = json.loads(DESIGN.read_text())
    plan = declare(ROOT_DIR, design=design, experiments=512, maximum_seconds=900)
    print("plan:", plan["sha256"][:16])
    experiment = execute(ROOT_DIR, design=design)
    print("experiment:", experiment["sha256"][:16])
    binding = bind_calibration(ROOT_DIR, design=design, experiment=experiment)
    print("binding:", binding["sha256"][:16])
    print(json.dumps({"binding": binding, "plan": plan, "experiment": experiment}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())