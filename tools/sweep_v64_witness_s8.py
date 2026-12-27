"""V64 I1 sweep-8 — the overlap band: stop-1.25 tilts between the fold-2 floor and el halt.

Measured pinch: execution_liquidity stress passes unhalted through vt ~0.12-0.16 (f2-era 13.19%)
and pins at the 15% halt for vt >= 0.17; fold-2 crisis loss floors at -2.36% at vt 0.17 but
clears the -2.25% cap at 0.18 and improves with stop_multiple 1.25. Five legs interpolate that
band on the tighter-stop line plus per_side 7 turnover relief. Judged at THREE levels:
per-scenario checks (1x AND 2x), root stresses, root numerical_status. SDK knobs only; no
criteria moved, no sealed data touched.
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
    # Sweep-8 (R5-B law): the two surviving walls have MEASURED curves that overlap in a thin
    # band. execution_liquidity (whole-path bps x3 + 2h delay): f2-era tilt at vt 0.12 passed at
    # dd 13.19% unhalted; everything vt >= 0.17 halts pinned at 15.0x% vs the 15.00 cap. Fold-2
    # crisis loss: -2.36% at vt 0.17 / -2.28 at 0.175 (fails -2.25 cap) but -2.19 at vt 0.18 and
    # -2.17 with stop 1.25 at vt 0.19. Interpolate vt 0.15-0.17 on the stop-1.25 line (tighter
    # stops pulled fold-2 under the cap at 0.19) and test per_side 7 for lower turnover -> less
    # chronic el damage. If >=2 legs are three-level clean (checks 1x+2x, stresses, root
    # numerical_status) they seed WITNESS_SOURCES for re-cert f5. SDK knobs only; no criteria
    # moved, no sealed data touched. If 0 -> the el-spec-vs-governor collision goes to Roberto
    # WITH these measured curves.
    ("tlP", "momentum_tilt", {"vol_target": 0.16, "stop_multiple": 1.25, "momentum_hours": 168}),
    ("tlQ", "momentum_tilt", {"vol_target": 0.15, "stop_multiple": 1.25, "momentum_hours": 168}),
    ("tlR", "momentum_tilt", {"vol_target": 0.165, "stop_multiple": 1.25, "momentum_hours": 168}),
    ("tlS", "momentum_tilt", {"vol_target": 0.16, "stop_multiple": 1.25, "momentum_hours": 168,
                              "per_side": 7}),
    ("tlT", "momentum_tilt", {"vol_target": 0.17, "stop_multiple": 1.25, "momentum_hours": 168,
                              "per_side": 7}),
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
        work_root=root / "state/top40v64/sweep-8", cpus=(18,),
    )
    (root / "state/top40v64/sweep-8.json").write_text(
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