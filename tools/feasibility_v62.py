#!/usr/bin/env python3
"""I1 feasibility-before-freeze CLI, V62-A1 engine-replay form (organizer-side).

Proves the V62 organizer law is satisfiable on the frozen tape BEFORE the release is built: every
witness is a kit-legal strategy.py (same AST source review participants face) replayed through the
EXACT field graders — coupled engine, real fees, slipping, funding, participation caps, account
governor — over the development phase at 1x and 2x costs. Exit 0 only when feasible (>=1 legal
witness passes everything) AND nontrivial (flat cash and the near-zero degeneracy FAIL — a law
everything passes is no law).

Run on the freeze-DRAFT design (state="frozen"): the certificate digest binds the exact design, so
any later law edit invalidates it and the tool must be rerun before release. There is NO carry
subsidy: this replaces the withdrawn V61 toy certificate (review addendum F1).

Read-only against the shared sealed generation. Organizer-side artifact; never kit-visible.
Replay is expensive (each witness runs folds->development per cost scenario) — budget ~1h/core.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v62 import feasibility  # noqa: E402
from crypto_trade.tournament.v9.data_repository import resolve_generation  # noqa: E402
from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--design", type=Path, default=Path("tournament/top40-v62/design.json"))
    ap.add_argument("--out", type=Path, default=Path("state/top40v62/feasibility.json"))
    ap.add_argument("--work", type=Path, default=Path("state/top40v62/feasibility-work"),
                    help="scratch kit + per-witness replay lanes/reports (organizer-side; "
                         "MUST be under an organizer root — the replay runs on the real sealed "
                         "generation as actual_executed, so private_root() forbids temp paths)")
    ap.add_argument("--cpus", default="15", help="comma list of authorized worker CPUs")
    ap.add_argument("--all-phases", action="store_true",
                    help="also report holdout/catchup diagnostics (retrospective_screening only; "
                         "never design feedback, never participant-visible)")
    args = ap.parse_args()

    design = json.loads(args.design.read_text())
    gen_root = resolve_generation(design["data"]["identity"])
    store = CausalStore.open(gen_root)
    phases = ("development", "holdout", "catchup") if args.all_phases else ("development",)
    cpus = tuple(int(x) for x in args.cpus.split(",") if x.strip())
    report = feasibility.feasibility_report(
        design, store, phases=phases, work_root=args.work, cpus=cpus
    )
    report["envelope"] = feasibility.envelope_from_report(design, report)
    report["design_file"] = str(args.design)
    report["generation"] = design["data"]["identity"]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")

    for phase in report["phases"]:
        print(f"== {phase} ==")
        if phase == "development" and report.get("windows"):
            print("  windows: " + " ".join(f"{w['start']}:{w['regime']}" for w in report["windows"]))
        print(f"  {'book':22s} {'pass':5s} {'nstat':7s} {'card':7s} {'sign':7s} {'pos_frac':8s} "
              f"{'dd':6s} {'worst':6s} {'beta':6s} {'net':7s} {'Sh':6s} failures")
        for name, r in sorted(report["books"][phase].items()):
            print(f"  {name:22s} {'PASS' if r['passed'] else 'fail':5s} "
                  f"{str(r.get('numerical_status')):7s} "
                  f"{str(r['scorecard_status']):7s} {str(r['sign_status']):7s} "
                  f"{('' if r['positive_fraction'] is None else format(r['positive_fraction'], '.2f')):8s} "
                  f"{r['max_drawdown']*100:5.1f}% {r['worst_day']*100:5.2f}% "
                  f"{r['realized_beta']:6.2f} {r['net_return']*100:6.2f}% {r['sharpe']:6.2f} "
                  + ",".join(r["scorecard_failures"][:4]))
    print(f"\nengine_replay={report['engine_replay']} "
          f"passing={','.join(report['development_passing_books']) or '-'}")
    print(f"written: {args.out}")
    if not (report["feasible"] and report["nontrivial"]):
        print("VERDICT: LAW NOT CERTIFIED — fix criteria before release (I1).")
        return 1
    print("VERDICT: LAW CERTIFIED — ≥2 kit-legal witnesses pass the exact engine grader on development.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
