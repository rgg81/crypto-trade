#!/usr/bin/env python
"""V64 I1 sweep-4 — witness configs sized under the R5-B law's binding walls (configs only).

f4 (R5-B grader, sweep-3 configs) census: underwater and fold-positivity walls are gone;
the binding clauses are the 12% full-path drawdown cap (carry 13.2 / nrv 13.7 / tilt 15.1),
breakout activity/footprint starvation, and net-exposure breaches on oversized tilts. The
rally bans ride the scorecard, which is ADVISORY on the visible slice under wall law. A
gate-puppet profitability probe (108 causal rules) found 34 net-profitable shapes — the
honest tape does pay for correctly sized books. Variants below use existing SDK knobs only
(vol_target, stop_multiple, momentum_hours, per_side, breakout/squeeze days); no criteria
moved, no sealed data touched. If a leg passes, its knobs go into WITNESS_SOURCES before
re-cert f5.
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
    # Sweep-4 (R5-B law, f4 anatomy): the binding walls in f4 were the 12% full-path drawdown
    # cap (carry 13.2 / nrv 13.7 / tilt 15.1) and breakout activity/footprint — NOT the rally
    # bans (scorecard is advisory on the visible slice under wall law). Gate-puppet evidence:
    # 34/108 causal short-gate rules are net-profitable on the corrected tape. Size every legal
    # family UNDER the dd cap and give breakout enough symbols/crossings to stay active.
    ("cryC", "carry_harvest", {"vol_target": 0.18, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("cryD", "carry_harvest", {"vol_target": 0.14, "stop_multiple": 2.0, "momentum_hours": 336,
                               "per_side": 8}),
    ("nrvC", "template_nrv", {"vol_target": 0.18, "stop_multiple": 1.5, "momentum_hours": 168,
                              "per_side": 6}),
    ("nrvD", "template_nrv", {"vol_target": 0.22, "stop_multiple": 2.0, "momentum_hours": 504,
                              "per_side": 8}),
    ("tlC", "momentum_tilt", {"vol_target": 0.22, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlD", "momentum_tilt", {"vol_target": 0.26, "stop_multiple": 2.0, "momentum_hours": 336}),
    ("tlE", "momentum_tilt", {"vol_target": 0.18, "stop_multiple": 1.5, "momentum_hours": 504}),
    ("boC", "breakout_rider", {"vol_target": 0.30, "breakout_days": 10, "squeeze_days": 3,
                               "stop_multiple": 2.0, "per_side": 12}),
    ("boD", "breakout_rider", {"vol_target": 0.40, "breakout_days": 10, "squeeze_days": 3,
                               "stop_multiple": 2.5, "per_side": 12}),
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
        work_root=root / "state/top40v64/sweep-4", cpus=(18,),
    )
    (root / "state/top40v64/sweep-4.json").write_text(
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