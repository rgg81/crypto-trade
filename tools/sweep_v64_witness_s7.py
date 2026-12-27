"""V64 I1 sweep-7 — busy-breakout witnesses: the family that clears execution_liquidity.

Stress anatomy (sweeps 5-6): execution_liquidity replays the WHOLE path with bps x3 and +2h
delay (coherent-stress-v1 by design); on the corrected tape this chronically halts every
tilt/carry/nrv book (all sizes tested: vt 0.17-0.40, stress dd pinned 15.01-15.15% vs 15.00
cap), while the OTHER seven stresses pass for those books. Breakouts pass el untouched and
failed previously only on activity/concentration/breadth starvation. Variants densify the
breakout shape (bd 3-5d, sd 2-3d, per_side 12) via SDK knobs only; judged at THREE levels:
per-scenario checks (1x AND 2x costs), root stresses, aggregate numerical_status. No criteria
moved, no sealed data touched. Passing legs seed WITNESS_SOURCES for re-cert f5.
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
    # Sweep-7 (R5-B law, three-level audit): the stress anatomy settles the family question.
    # execution_liquidity applies bps x3 + delay +2h to the ENTIRE replay (by design, coherent
    # stress v1), not just the 8h episode: on the corrected tape its chronic damage (~1.6%/yr at
    # ~5.9x annual one-way turnover) pushes every tilt/carry/nrv book past the 15% governor halt
    # at ANY size vt 0.17-0.40 -> el is structurally fatal for high-turnover families, while
    # fold-2 crisis losses floor at ~-2.3% below vt 0.18 -> empty window for tilt. Breakouts PASS
    # el outright (sparse engagement) and failed in f4 ONLY on activity/concentration/breadth.
    # Denser crossing (shorter breakout window, wider per_side) is the untried lever: same
    # family, same SDK knobs, more engagement. If a busy breakout stays under el/fold walls,
    # it becomes the cert witness alongside any surviving line.
    ("boE", "breakout_rider", {"vol_target": 0.30, "breakout_days": 5, "squeeze_days": 2,
                               "stop_multiple": 2.0, "per_side": 12}),
    ("boF", "breakout_rider", {"vol_target": 0.40, "breakout_days": 5, "squeeze_days": 2,
                               "stop_multiple": 2.0, "per_side": 12}),
    ("boG", "breakout_rider", {"vol_target": 0.35, "breakout_days": 5, "squeeze_days": 3,
                               "stop_multiple": 2.0, "per_side": 12}),
    ("boH", "breakout_rider", {"vol_target": 0.35, "breakout_days": 3, "squeeze_days": 2,
                               "stop_multiple": 2.0, "per_side": 12}),
    ("boI", "breakout_rider", {"vol_target": 0.45, "breakout_days": 5, "squeeze_days": 2,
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
        work_root=root / "state/top40v64/sweep-7", cpus=(18,),
    )
    (root / "state/top40v64/sweep-7.json").write_text(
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