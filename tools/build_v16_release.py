#!/usr/bin/env python3
"""Rebuild the V16 release from current artifacts, preserving the frozen design.

The tracked `release-input-*.json` files hold descriptors (path + sha256) captured at an
earlier moment, but `prepare_release` needs resolved values: the design document itself and
the generation's identity. This resolves the descriptors against the current tree so a
source-level implementation fix produces a fresh release without re-freezing the design.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v16.release import prepare_release
from crypto_trade.tournament.v16.runtime import ROOT

PRIVATE = ROOT / "tournament/top40-v16/private"


def descriptor(path):
    path = Path(path)
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def main():
    design = json.loads((ROOT / "tournament/top40-v16/design.json").read_text())

    kit_dir = PRIVATE / "kit-v16"
    kit_manifest = json.loads((kit_dir / "manifest.json").read_text())
    kit = dict(
        path=str(kit_dir / "manifest.json"),
        sha256=descriptor(kit_dir / "manifest.json")["sha256"],
        source=None,
        configuration=None,
    )

    generation_dir = ROOT / "data/top40v16/generations" / design["data"]["identity"]
    generation = dict(
        path=str(generation_dir / "manifest.json"),
        sha256=design["data"]["identity"],
        identity=design["data"]["identity"],
    )

    exposures_path = PRIVATE / "exposures.json"
    exposures = dict(path=str(exposures_path), sha256=descriptor(exposures_path)["sha256"])

    # Resolve the calibration from the design's frozen hash rather than a hardcoded directory.
    # A stale literal here builds a release that looks valid and fails only at verify(), which
    # silently cost two builds and would poison a round if it ever slipped past.
    bindings = sorted(PRIVATE.glob("calibration-*/binding.json"))
    matches = [path for path in bindings if descriptor(path)["sha256"] == design["calibration"]]
    if len(matches) != 1:
        raise SystemExit(
            f"expected exactly one calibration binding matching design.calibration "
            f"{design['calibration'][:12]}, found {len(matches)} of {len(bindings)}"
        )
    calibration_path = matches[0]
    calibration = dict(
        path=str(calibration_path), sha256=descriptor(calibration_path)["sha256"]
    )

    toolchain_path = Path("/home/roberto/.top40v16-stage/toolchain.json")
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

    # A kit must not carry organizer material. Bytecode written by running anything inside the
    # kit embeds absolute organizer paths, so this is checked before the expensive replay.
    audit = subprocess.run(
        [
            str(ROOT / ".venv/bin/python"),
            str(ROOT / "tools/audit_v16_kit.py"),
            str(Path(release.artifacts["kit"]["path"]).parent),
        ],
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    print(audit.stdout.strip())
    if audit.returncode != 0:
        raise SystemExit("release kit audit failed: the participant kit carries organizer material")

    # A shipped default must not destroy its own template. This replays templates/strategy.py
    # under templates/configuration.json through the real engine on the training window only.
    # It is the gate that would have caught a stop sized for a 7-hour horizon on a 7-day book.
    if "--skip-template-check" not in sys.argv:
        root = release.root / "template-check" / release.identity
        if root.exists():
            shutil.rmtree(root)
        completed = subprocess.run(
            [
                "taskset",
                "-c",
                "18",
                str(ROOT / ".venv/bin/python"),
                str(ROOT / "tools/check_v16_template.py"),
                str(release.path),
                "--root",
                str(root),
            ],
            text=True,
            capture_output=True,
            env={
                **os.environ,
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
                "VECLIB_MAXIMUM_THREADS": "1",
            },
        )
        print(completed.stdout.strip())
        if completed.returncode != 0:
            print(completed.stderr.strip(), flush=True)
            raise SystemExit(
                "release template check failed: the shipped default does not survive its own "
                "template. Fix the default or the template before shipping this release."
            )
        print("template check: PASSED")


if __name__ == "__main__":
    main()
