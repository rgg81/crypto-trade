#!/usr/bin/env python
"""V64 I1 evidence sweep — organizer-side witness CONFIGS only.

The corrected generation (a51f2dae) made every legal witness fail with the V63-era sizing
configs. The vol footprint floor is book_vol / basket_vol; the corrected basket is far more
volatile, so static vol_targets inherited from the inflated universe under-size every book.
This sweep tests whether ANY sanctioned sizing passes the FROZEN criteria — it moves no gate,
touches no design field, and writes only organizer diagnostics (never the official certificate).
If every config fails, that is the evidence for a principled criteria redesign, not a fit.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v64 import feasibility  # noqa: E402
from crypto_trade.tournament.v9.data_repository import resolve_generation  # noqa: E402
from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402


def _variant(base: dict, **overrides) -> dict:
    cfg = dict(base["configuration"])
    cfg.update(overrides)
    name = f"{base['_n']}_vt{cfg['vol_target']:g}"
    return {name: dict({k: v for k, v in base.items() if k != "_n"}, configuration=cfg)}


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    design = json.loads((root / "tournament/top40-v64/design.json").read_text())
    store = CausalStore.open(resolve_generation(design["data"]["identity"]))

    base = {
        n: dict(w, configuration=dict(w["configuration"]), _n=n)
        for n, w in feasibility.WITNESS_SOURCES.items()
        if n in ("momentum_tilt", "carry_harvest", "template_nrv", "breakout_rider")
    }
    variants: dict = {}
    variants.update(_variant(base["momentum_tilt"], vol_target=0.30))
    variants.update(_variant(base["momentum_tilt"], vol_target=0.55))
    variants.update(_variant(base["carry_harvest"], vol_target=0.25))
    variants.update(_variant(base["carry_harvest"], vol_target=0.45))
    variants.update(_variant(base["template_nrv"], vol_target=0.25))
    variants.update(_variant(base["breakout_rider"], vol_target=0.30))
    feasibility.WITNESS_SOURCES = variants

    report = feasibility.feasibility_report(
        design, store, phases=("development",),
        work_root=root / "state/top40v64/sweep-1", cpus=(18,),
    )
    (root / "state/top40v64/sweep-1.json").write_text(
        json.dumps(report, indent=1, sort_keys=True) + "\n"
    )
    for name, r in sorted(report["books"]["development"].items()):
        summ = (r.get("scenarios_summary") or {}).get("cost-1.0") or {}
        print(
            f"{name:26s} {'PASS' if r['passed'] else 'fail':4s} "
            f"{str(r.get('numerical_status')):7s} pos={summ.get('positive_fraction')} "
            f"Sh={summ.get('sharpe')} fails={(r.get('failures') or summ.get('phase_gate_failures') or [])[:5]}"
        )
    print("__SWEEP_DONE__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
