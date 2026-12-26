#!/usr/bin/env python
"""V64 I1 sweep-2 — causal RISK-TIMING knobs on the corrected tape (configs only).

Sweep-1 proved sizing alone clears the footprint floor (0.051-0.083) but books still die
inside the corrected rally V-traps (31-54% intra-window drawdowns): the failure moved to
drawdown/account_survived/rally_large_loss. This pass tests the kit-legal timing levers:
tighter per-position trailing stops (stop_multiple), faster and slower signal horizons
(momentum_hours), and the existing cascade vetoes — all existing SDK knobs, no criteria
moved, no new mechanisms. If a config shows the corridor exists, the winning knobs go into
the frozen witness fixtures BEFORE the re-cert (sequence law: all src edits first).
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
    ("tilt_A", "momentum_tilt", {"vol_target": 0.30, "stop_multiple": 2.0, "momentum_hours": 504}),
    ("tilt_B", "momentum_tilt", {"vol_target": 0.30, "stop_multiple": 2.0, "momentum_hours": 168}),
    ("carry_A", "carry_harvest", {"vol_target": 0.25, "stop_multiple": 2.0, "momentum_hours": 168}),
    ("nrv_A", "template_nrv", {"vol_target": 0.25, "stop_multiple": 2.0}),
    ("bo_A", "breakout_rider", {"vol_target": 0.30, "stop_multiple": 2.0, "breakout_days": 30}),
    ("bo_B", "breakout_rider", {"vol_target": 0.25, "stop_multiple": 2.5}),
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
        work_root=root / "state/top40v64/sweep-2", cpus=(18,),
    )
    (root / "state/top40v64/sweep-2.json").write_text(
        json.dumps(report, indent=1, sort_keys=True) + "\n"
    )
    for name, r in sorted(report["books"]["development"].items()):
        summ = (r.get("scenarios_summary") or {}).get("cost-1.0") or {}
        print(
            f"{name:26s} {'PASS' if r['passed'] else 'fail':4s} "
            f"{str(r.get('numerical_status')):7s} pos={summ.get('positive_fraction')} "
            f"Sh={summ.get('sharpe')} fails={(r.get('failures') or [])[:5]}"
        )
    print("__SWEEP2_DONE__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
