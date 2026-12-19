#!/usr/bin/env python3
"""I1 feasibility-before-freeze CLI (organizer-side).

Proves the frozen V61 organizer law is satisfiable on the frozen tape BEFORE criteria freeze:
reference books (flat cash, capped beta, regime-gated rider, long/short band) run through the
exact field graders (phase_scorecard + block_sign_reliability + structural ceilings) over the
development phase. Exit 0 only when feasible AND nontrivial (flat cash must fail something —
a law everything passes is no law).

Read-only against the shared sealed generation. Organizer-side artifact; never kit-visible.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v61 import feasibility  # noqa: E402
from crypto_trade.tournament.v9.data_repository import resolve_generation  # noqa: E402
from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--design", type=Path, default=Path("tournament/top40-v61/design.json"))
    ap.add_argument("--out", type=Path, default=Path("state/top40v61/feasibility.json"))
    ap.add_argument("--all-phases", action="store_true",
                    help="also report holdout/catchup diagnostics (retrospective_screening only; "
                         "never design feedback, never participant-visible)")
    args = ap.parse_args()

    design = json.loads(args.design.read_text())
    gen_root = resolve_generation(design["data"]["identity"])
    store = CausalStore.open(gen_root)
    phases = ("development", "holdout", "catchup") if args.all_phases else ("development",)
    report = feasibility.feasibility_report(design, store, phases=phases)
    report["envelope"] = feasibility.envelope_from_report(design, report)
    report["design_file"] = str(args.design)
    report["generation"] = design["data"]["identity"]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")

    for phase in report["phases"]:
        print(f"== {phase} ==")
        if phase == "development":
            print("  windows: " + " ".join(f"{w['start']}:{w['regime']}" for w in report["windows"] or []))
        print(f"  {'book':16s} {'pass':5s} {'card':7s} {'sign':7s} {'pos_frac':8s} "
              f"{'dd':6s} {'worst':6s} {'beta':6s} {'net':7s} {'Sh':6s} failures")
        for name, r in sorted(report["books"][phase].items()):
            print(f"  {name:16s} {'PASS' if r['passed'] else 'fail':5s} "
                  f"{str(r['scorecard_status']):7s} {str(r['sign_status']):7s} "
                  f"{('' if r['positive_fraction'] is None else format(r['positive_fraction'], '.2f')):8s} "
                  f"{r['max_drawdown']*100:5.1f}% {r['worst_day']*100:5.2f}% "
                  f"{r['realized_beta']:6.2f} {r['net_return']*100:6.2f}% {r['sharpe']:6.2f} "
                  + ",".join(r["scorecard_failures"][:4]))
    env = report["envelope"]
    print(f"\nenvelope: feasible={report['feasible']} nontrivial={report['nontrivial']} "
          f"reference_book={env.get('reference_book')} "
          f"demonstrated_rally_capture_max="
          f"{'' if env.get('demonstrated_rally_capture_max') is None else format(env['demonstrated_rally_capture_max'], '.3f')}")
    print(f"written: {args.out}")
    if not (report["feasible"] and report["nontrivial"]):
        print("VERDICT: LAW NOT CERTIFIED — fix criteria before freeze (I1).")
        return 1
    print("VERDICT: LAW CERTIFIED — at least one legal book passes the exact grader on development.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
