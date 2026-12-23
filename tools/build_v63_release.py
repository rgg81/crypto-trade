#!/usr/bin/env python3
"""Build the V63 release from current artifacts, preserving the frozen design.

The generation is read by reference from the shared data repository (zero edition-owned market
bytes); the kit, exposures, calibration binding and stage toolchain are resolved against the
current tree so a source-level fix produces a fresh release without re-freezing the design.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v63.release import prepare_release
from crypto_trade.tournament.v63.runtime import ROOT

PRIVATE = ROOT / "tournament/top40-v63/private"


def descriptor(path):
    path = Path(path)
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def main():
    design = json.loads((ROOT / "tournament/top40-v63/design.json").read_text())

    # V63 adversarial pass-2 (task-2 readiness): no release/kit is built against a design whose
    # I1 certificate is missing, stale (design/implementation rebind) or forged. The anchored
    # verifier is the same law check_edition applies at freeze.
    from crypto_trade.tournament.v63 import feasibility as v63_feasibility

    cert_path = Path(ROOT) / "state/top40v63/feasibility.json"
    cert = v63_feasibility.verify_certificate(design, cert_path)
    if not cert.get("ok"):
        problems = "; ".join(cert.get("problems", [])[:6]) or "certificate missing"
        sys.exit(f"build_v63_release: I1 certificate REFUSED — {problems}")
    print(f"build_v63_release: I1 certificate bound (books: {','.join(cert['passing_books'])})")

    kit_dir = PRIVATE / "kit-v63"
    kit = dict(
        path=str(kit_dir / "manifest.json"),
        sha256=descriptor(kit_dir / "manifest.json")["sha256"],
        source=None,
        configuration=None,
    )

    generation_dir = repo.resolve_generation(design["data"]["identity"])
    generation = dict(
        path=str(generation_dir / "manifest.json"),
        sha256=design["data"]["identity"],
        identity=design["data"]["identity"],
    )

    exposures_path = PRIVATE / "exposures.json"
    exposures = dict(path=str(exposures_path), sha256=descriptor(exposures_path)["sha256"])

    bindings = sorted(PRIVATE.glob("calibration-*/binding.json"))
    matches = [path for path in bindings if descriptor(path)["sha256"] == design["calibration"]]
    if len(matches) != 1:
        raise SystemExit(
            f"expected exactly one calibration binding matching design.calibration "
            f"{design['calibration'][:12]}, found {len(matches)} of {len(bindings)}"
        )
    calibration = dict(path=str(matches[0]), sha256=descriptor(matches[0])["sha256"])

    toolchain_path = Path.home() / ".top40v63-stage/toolchain.json"
    toolchain = dict(path=str(toolchain_path), sha256=descriptor(toolchain_path)["sha256"])

    release = prepare_release(
        inventory=None,
        kit=kit,
        generation=generation,
        exposures=exposures,
        calibration=calibration,
        toolchain=toolchain,
        design=design,
    )
    print(json.dumps(dict(
        release=str(release.path),
        identity=release.identity,
        data=release.binding["data"],
        implementation=release.binding["implementation"],
    ), indent=1))

    audit = subprocess.run(
        [str(ROOT / ".venv/bin/python"), str(ROOT / "tools/audit_v63_kit.py"),
         str(Path(release.artifacts["kit"]["path"]).parent)],
        text=True, capture_output=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    print(audit.stdout.strip())
    if audit.returncode != 0:
        print(audit.stderr.strip(), flush=True)
        raise SystemExit("release kit audit failed: the participant kit carries organizer material")


if __name__ == "__main__":
    main()