"""V64 I1 sweep-5 — last sizing/re-timing pass on the two single-wall near-clean tilt witnesses.

f4 (R5-B law, sweep-3 configs) proved the sleeve semantics work: underwater and fold walls
gone. sweep-4 (configs resized under the dd cap) left exactly two binding single walls among
legal witnesses: tlC_momentum full-path drawdown 12.53% vs the 12.00% cap (crisis wall clean at
both costs, sign/scorecard items advisory) and tlE_momentum crisis fold-2 loss -3.88% vs the
-2.25% per-fold cap (full path clean at both costs). The feasibility certificate needs at least
TWO fully clean legal witnesses. Variants below move only SDK knobs (vol_target, stop_multiple,
momentum_hours) around those two shapes; no criteria moved, no sealed data touched. Passing legs
go into WITNESS_SOURCES before re-cert f5.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v64 import feasibility  # noqa: E402
from crypto_trade.tournament.v9.data_repository import resolve_generation  # noqa: E402
from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402

VARIANTS = [
    # Sweep-5 (R5-B law): two single-wall near-misses from the resized sweep remain among legal
    # tilts -- tlC (vt 0.22, mom 168, stop 1.5) failed ONLY full-path drawdown 12.53% vs 12.00%
    # with the crisis wall clean at both costs, and tlE (vt 0.18, mom 504) failed ONLY crisis
    # fold-2 loss -3.88% vs -2.25% with full-path clean. The cert needs >=2 fully clean legal
    # witnesses, so downsize tlC's shape through the dd cap and re-time tlE's shape to exit
    # fold-2 earlier. mom 168 is the line that made tlC's crisis wall pass; 336 is backup.
    # SDK knobs only; no criteria moved, no sealed data touched.
    ("tlF", "momentum_tilt", {"vol_target": 0.20, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlG", "momentum_tilt", {"vol_target": 0.20, "stop_multiple": 2.0, "momentum_hours": 168}),
    ("tlH", "momentum_tilt", {"vol_target": 0.18, "stop_multiple": 1.5, "momentum_hours": 336}),
    ("tlI", "momentum_tilt", {"vol_target": 0.17, "stop_multiple": 2.0, "momentum_hours": 336}),
    ("tlJ", "momentum_tilt", {"vol_target": 0.19, "stop_multiple": 1.5, "momentum_hours": 168}),
]


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    design = json.loads((root / "tournament/top40-v64/design.json").read_text())
    store = CausalStore.open(resolve_generation(design["data"]["identity"]))
    base = {
        n: dict(w, configuration=dict(w["configuration"]))
        for n, w in feasibility.WITNESS_SOURCES.items()
        if n in ("momentum_tilt", "carry_harvest", "template_nrv", "breakout_rider")
    }
    variants: dict = {}
    for tag, src, over in VARIANTS:
        cfg = dict(base[src]["configuration"])
        cfg.update(over)
        variants[f"{tag}_{src.split('_')[0]}"] = dict(base[src], configuration=cfg)
    feasibility.WITNESS_SOURCES = variants

    report = feasibility.feasibility_report(
        design, store, phases=("development",),
        work_root=root / "state/top40v64/sweep-5", cpus=(18,),
    )
    (root / "state/top40v64/sweep-5.json").write_text(
        json.dumps(report, indent=1, sort_keys=True) + "\n"
    )
    for name, r in sorted(report["books"]["development"].items()):
        print(f"{name:14s} overall={'PASS' if r['passed'] else 'fail'} "
              f"net={r.get('net_return')} dd={r.get('max_drawdown')} "
              f"pos={r.get('positive_fraction')}")
        for cost in ("cost-1.0", "cost-2.0"):
            summ = (r.get("scenarios_summary") or {}).get(cost) or {}
            fails = list(summ.get("phase_gate_failures") or []) + \
                [f"gen:{x}" for x in (summ.get("generalization_failed_checks") or [])]
            print(f"    {cost:8s} {'PASS' if summ.get('passed') else 'fail':4s} alive={summ.get('account_alive')} {fails[:8]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())