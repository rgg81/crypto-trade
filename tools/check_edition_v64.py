"""V64 pre-launch conformance check: validates design, families, regimes, risk SDK, signal test,
Stage-2 ensemble, synthetic end-to-end round/paper/append, kit leakage audit, and starter template preflight."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v64 import (  # noqa: E402
    conformance,
    design as v64_design,
    export as v64_export,
    feasibility as v64_feasibility,
    native,
    sdk_risk_v64,
    templates,
)


_DESIGN_OVERRIDE = None


def main(argv=None) -> int:
    import argparse
    global _DESIGN_OVERRIDE
    ap = argparse.ArgumentParser(prog="check-edition-v64")
    ap.add_argument("--design", default=None,
                    help="path to design.json (default: tournament/top40-v64/design.json)")
    ap.add_argument("--feasibility", default=None,
                    help="path to the I1 feasibility certificate "
                         "(default: state/top40v64/feasibility.json)")
    args, _rest = ap.parse_known_args(argv)
    if args.design:
        _DESIGN_OVERRIDE = args.design
    # 1. Design schema & V64 contract check
    design_path = Path(_DESIGN_OVERRIDE) if _DESIGN_OVERRIDE else ROOT / "tournament/top40-v64/design.json"
    if not design_path.is_absolute():
        design_path = ROOT / design_path
    design = json.loads(design_path.read_text())
    validated = v64_design.validate_design(design, require_frozen=True)
    assert validated["execution"]["book_limits"]["max_stop"] <= 0.18
    assert validated["execution"]["book_limits"]["min_stop"] >= 0.03
    assert validated["evaluation"]["thresholds"]["maximum_net_to_gross_ratio"] == 0.5
    assert validated["evaluation"]["thresholds"]["maximum_absolute_net_exposure"] == 0.45
    assert validated["generalization"]["signal_test"]["vol_matched"] is True
    assert validated["generalization"]["signal_test"]["groups"] == 24
    # V64 I6 successor: the frozen V64 design carries NO stage-2 ensemble gate (the V63
    # ensemble plan died with its edition). The checker follows the design, not stale pins:
    # if a design ever re-adds the block, its family law must say 2.
    ens = validated["generalization"].get("stage2_ensemble")
    if ens is not None:
        assert ens["min_families"] == 2

    # 1b. I1 feasibility-before-freeze: a valid certificate bound to THIS design must exist.
    cert_path = Path(args.feasibility) if args.feasibility else ROOT / "state/top40v64/feasibility.json"
    if not cert_path.is_absolute():
        cert_path = ROOT / cert_path
    cert = v64_feasibility.verify_certificate(design, cert_path)
    if not cert["ok"]:
        print(f"FEASIBILITY (I1): NOT CERTIFIED — {cert['problems']} (path: {cert['path']})")
        print("Run tools/feasibility_v64.py against the frozen design+store, or fix criteria. "
              "No freeze/launch proceeds without a bound, feasible, nontrivial certificate.")
        return 1
    print(f"feasibility: CERTIFIED (books: {','.join(cert['passing_books'])}, "
          f"generated {cert['generated_utc']})")

    # 2. 1-to-1 family <-> RESEARCH_SCOPES alignment check
    teams = [a["team"] for a in validated["roster"]["assignments"]]
    assigned = templates.assign_families(teams)
    div = templates.diversity_check(assigned)
    assert div["passed"], f"missing families: {div['missing_families']}"
    for team, fam in assigned.items():
        scope = native.RESEARCH_SCOPES.get(team, "").lower()
        key = fam.split("_")[0]
        assert key in scope or fam.replace("_", " ") in scope, (
            f"RESEARCH_SCOPES mismatch for {team}: family={fam!r} scope={scope!r}"
        )

    # 3. Two-layer risk helper smoke check
    acct_ok = type("A", (), {"equity": 98000.0, "high_water": 100000.0, "halted": False})()
    acct_mid = type("A", (), {"equity": 93500.0, "high_water": 100000.0, "halted": False})()
    acct_hard = type("A", (), {"equity": 90000.0, "high_water": 100000.0, "halted": False})()
    assert sdk_risk_v64.drawdown_risk_scale(acct_ok) == 1.0
    assert 0.20 < sdk_risk_v64.drawdown_risk_scale(acct_mid) < 1.0
    assert sdk_risk_v64.drawdown_risk_scale(acct_hard) == 0.20

    # 4. Run full synthetic V64 conformance gate (synthetic round + synthetic paper cycle + data append)
    with tempfile.TemporaryDirectory(prefix="v49-check-edition-") as tmp:
        tmp_path = Path(tmp)
        result = conformance.check_edition(tmp_path / "edition")
        if not result.get("passed"):
            print(json.dumps(result, indent=2, default=str))
            return 1

        # 5. Export fresh blind participant kit -> verify manifest, zero leakage, and starter check_lane.py canary
        kit_dir = tmp_path / "kit-v64"
        v64_export.export_kit(kit_dir, design=validated, synthetic=True)
        assert v64_export.verify_kit(kit_dir, design=validated)

        audit = subprocess.run(
            [sys.executable, str(ROOT / "tools/audit_v64_kit.py"), str(kit_dir)],
            capture_output=True,
            text=True,
        )
        if audit.returncode != 0:
            print(audit.stdout)
            print(audit.stderr)
            return 1

        lane_dir = tmp_path / "starter-lane"
        lane_dir.mkdir()
        (lane_dir / "strategy.py").write_text((kit_dir / "templates/strategy.py").read_text())
        cfg = json.loads((kit_dir / "templates/configuration.json").read_text())
        (lane_dir / "configuration.json").write_text(json.dumps(cfg, indent=2))
        # V64 self-test law: the starter lane must ship SPLIT.json + SELF_TEST.json exactly as
        # the kit templates declare them, or the canary proves a lane that could never pass
        # after-round structural admission.
        (lane_dir / "SPLIT.json").write_text((kit_dir / "templates/split.json").read_text())
        (lane_dir / "SELF_TEST.json").write_text((kit_dir / "templates/self_test.json").read_text())

        # Build a 20-symbol synthetic clipped IS mount so check_lane.py runs live Books + 2-shock canary
        import os
        import pandas as pd
        from crypto_trade.tournament.v9.snapshot import build_is_mount
        from crypto_trade.tournament.v9.synthetic import make_fixture_store

        syn_store = make_fixture_store(tmp_path / "syn-gen", n_symbols=20, weeks=24, start="2020-01-06")
        mount_cut = pd.Timestamp("2020-01-06", tz="UTC") + pd.Timedelta(weeks=24)
        mount_id = build_is_mount(syn_store, tmp_path / "syn-mounts", cut=mount_cut)
        mount_dir = tmp_path / "syn-mounts" / f"is-{mount_id}"

        env = dict(os.environ)
        env["T14_TRAINING_DATA"] = str(mount_dir)
        lane_check = subprocess.run(
            [sys.executable, str(kit_dir / "check_lane.py"), str(lane_dir), "--family", str(cfg["family"])],
            capture_output=True,
            text=True,
            env=env,
        )
        if lane_check.returncode != 0:
            print(lane_check.stdout)
            print(lane_check.stderr)
            return 1

    print("check-edition-v64: GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
