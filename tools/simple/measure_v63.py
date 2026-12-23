"""Measure one lane candidate outside the ticket/budget machinery.

This is the whole host side of a simple round: give it a source and a configuration, get the same
engine verdict the tournament uses. No plan, no ticket, no clock, no reservation — the objects that
produced every operational failure of the last two days are simply not involved.

The engine is the released one, opened through ``_organizer`` so it validates exactly as the
organizer does. Nothing here is a reimplementation.

    python tools/simple/measure.py --release <release> --lane <dir> --out <dir>

The lane must contain ``strategy.py`` and ``configuration.json``. Output is a JSON summary on
stdout and the full report under ``<out>/report.json``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v63.reporting import summarise, invalid_reason  # noqa: E402,F401


def measure(release_path, lane, out, *, phase="development", stresses=False, family=None):
    from crypto_trade.tournament.v63.__main__ import _organizer
    from crypto_trade.tournament.v63.qualification import evaluate_numerical

    lane, out = Path(lane), Path(out)
    source = lane / "strategy.py"
    configuration_path = lane / "configuration.json"
    for required in (source, configuration_path):
        if not required.is_file():
            raise SystemExit(f"lane is missing {required.name}")
    configuration = json.loads(configuration_path.read_text())
    service = _organizer(str(Path(release_path)))
    out.mkdir(parents=True, exist_ok=True)
    report = evaluate_numerical(
        str(source),
        service.store,
        design=service.design,
        worker=dataclasses.replace(service.worker, configuration=configuration),
        root=out,
        configuration=configuration,
        classification=service.classification,
        phase=phase,
        policy=service.policy,
        stress_runner=service.stress_runner if stresses else None,
        run_stresses=stresses,
        # A2 two-tier mandate: the grader refuses measurement without the team's assigned sleeve
        # family when the design tiers mandates (field defect 2026-12-21: harness dropped it).
        sleeve_family=family,
    )
    return report


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--lane", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--phase", default="development", choices=("training", "development", "holdout", "catchup")
    )
    parser.add_argument("--family", default=None, help="assigned sleeve family (required when the design tiers mandates)")
    args = parser.parse_args(argv[1:])
    report = measure(args.release, args.lane, args.out, phase=args.phase, family=args.family)
    summary = summarise(report)
    print(json.dumps(summary, indent=2, sort_keys=True))
    # Exit status reports whether the MEASUREMENT completed, not whether the book passed. A book that
    # fails its gates is a successful measurement with a negative verdict, and the runner must not
    # retry it or record it as unmeasured.
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))