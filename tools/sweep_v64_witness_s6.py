"""V64 I1 sweep-6 — thread the 2x-cost drawdown cap on the mom-168 tilt line (SDK knobs only).

sweep-6 left tlF/tlJ fully clean at 1x costs and failing ONLY full-path drawdown at 2x (12.67 /
12.32 vs the 12.00 cap); dd scales with vol_target. The feasibility certificate needs at least
TWO witnesses clean at BOTH cost tiers. Variants interpolate the 168h/stop-1.5 line at vt
0.17-0.18 and test diversification (per_side 14) as an alternative dd lever. No criteria moved,
no sealed data touched. Passing legs go into WITNESS_SOURCES before re-cert f5.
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
    # Sweep-6 (R5-B law): sweep-6 closed to knife-edge misses -- tlF (vt 0.20) and tlJ (vt 0.19)
    # PASS EVERYTHING at cost 1x (empty non-advisory fail lists) and die at cost 2x ONLY on the
    # 12% drawdown cap (12.670 / 12.322). dd scales with vol_target, not momentum_hours; mom 336
    # re-opens the fold-2 crisis wall (tlH/tlI -3.4/-3.5 vs -2.25). Interpolate the 168h/stop-1.5
    # line under the 2x dd headroom (vt 0.17/0.175/0.18) and probe whether diversification
    # (per_side 14 at vt 0.19) buys the cap without shrinking the footprint. SDK knobs only.
    ("tlK", "momentum_tilt", {"vol_target": 0.18, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlL", "momentum_tilt", {"vol_target": 0.17, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlM", "momentum_tilt", {"vol_target": 0.175, "stop_multiple": 1.5, "momentum_hours": 168}),
    ("tlN", "momentum_tilt", {"vol_target": 0.19, "stop_multiple": 1.25, "momentum_hours": 168}),
    ("tlO", "momentum_tilt", {"vol_target": 0.19, "stop_multiple": 1.5, "momentum_hours": 168,
                              "per_side": 14}),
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
        work_root=root / "state/top40v64/sweep-6", cpus=(18,),
    )
    (root / "state/top40v64/sweep-6.json").write_text(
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