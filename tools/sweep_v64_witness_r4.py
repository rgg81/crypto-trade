#!/usr/bin/env python
"""V64 I1 sweep-3 — witness configs re-tuned to the R4 path law (configs only).

f3 (R4 grader, base configs) census: rally traps are gone from the leader list — the
binding clauses are now vol_footprint_floor (base vt 0.08-0.12 realize below 0.05 ratio on
the 85%-vol corrected basket), rally_large_loss@2022-01 (squeeze releases through carry/NRV
shorts), underwater_duration and positive-folds on a -87% tape, and breakout starvation.
A basket-puppet search (144 causal weekly rules, R4 grader exact) found ZERO clean rules —
so the remaining question is whether REAL 40-coin books (dispersion, funding, stops) can
clear what basket-following cannot. Variants below use existing SDK knobs only (vol_target,
stop_multiple, momentum_hours, per_side, breakout/squeeze days); no criteria moved, no
sealed data touched. If a leg passes, its knobs go into WITNESS_SOURCES before re-cert.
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
    # NRV: dispersion book — the family most able to print new highs on a falling tape.
    # Tight stops (1.5x) cap squeeze damage at the 2022-01 release; size for footprint.
    ("nrvA", "template_nrv", {"vol_target": 0.30, "stop_multiple": 1.5, "momentum_hours": 504,
                              "per_side": 8}),
    ("nrvB", "template_nrv", {"vol_target": 0.25, "stop_multiple": 1.5, "momentum_hours": 168,
                              "per_side": 6}),
    # Carry: funding basis with fast exit + tight stop to survive melt-up releases.
    ("cryA", "carry_harvest", {"vol_target": 0.25, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("cryB", "carry_harvest", {"vol_target": 0.35, "stop_multiple": 2.0, "momentum_hours": 336,
                               "per_side": 10}),
    # Trend tilt: bigger size for footprint, fast horizon for the violent regime flips.
    ("tlA", "momentum_tilt", {"vol_target": 0.40, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlB", "momentum_tilt", {"vol_target": 0.45, "stop_multiple": 2.0, "momentum_hours": 336,
                              "lookback_hours": 2016}),
    # Breakout: short windows so the weekly decision grid actually sees crossings.
    ("boA", "breakout_rider", {"vol_target": 0.35, "breakout_days": 20, "squeeze_days": 7,
                               "stop_multiple": 2.0}),
    ("boB", "breakout_rider", {"vol_target": 0.45, "breakout_days": 15, "squeeze_days": 5,
                               "stop_multiple": 2.5}),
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
        work_root=root / "state/top40v64/sweep-3", cpus=(18,),
    )
    (root / "state/top40v64/sweep-3.json").write_text(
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
