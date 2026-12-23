"""Produce V63's own calibration: declare the criteria, run the experiment, bind it.

Mirrors tools/calibrate_v16.py. The edition re-runs this whenever the design's identity-bearing
content changes (a roster/model switch included: the criteria and statistical identities hash the
whole design minus instance facts), because _validated_experiment refuses a binding whose plan was
declared under a different design. The experiment is the bounded fixture Monte Carlo - a re-run is
seconds, not a paid field re-run - and each freeze iteration gets its own directory so the previous
bindings remain as provenance.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v63.calibration import bind_calibration, declare, execute
from crypto_trade.tournament.v63.runtime import ROOT

DESIGN = ROOT / "tournament/top40-v63/design.json"


def main():
    root_dir = ROOT / sys.argv[1] if len(sys.argv) > 1 else ROOT / "tournament/top40-v63/private/calibration-v63"
    design = json.loads(DESIGN.read_text())
    plan = declare(root_dir, design=design, experiments=512, maximum_seconds=900)
    print("plan:", plan["sha256"][:16])
    experiment = execute(root_dir, design=design)
    print("experiment:", experiment["sha256"][:16])
    binding = bind_calibration(root_dir, design=design, experiment=experiment)
    print("binding:", binding["sha256"][:16])
    print(json.dumps({"binding": binding, "plan": plan, "experiment": experiment}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
