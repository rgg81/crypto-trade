"""V9 organizer entrypoints. Persistent roots and calendars are explicit."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from .artifacts import atomic_json
from .export import export_kit, verify_kit
from .jail import STAGE_ROOT
from .partitions import WindowPlan, bind_windows
from .readiness import status
from .snapshot import build_is_mount


def main(argv=None):
    parser = argparse.ArgumentParser(description="Top-40 V9 organizer platform")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("status")
    check.add_argument(
        "--evidence-root", type=Path, default=Path("tournament/top40-v9/private/evidence")
    )
    windows = commands.add_parser("windows")
    windows.add_argument("--catchup-end", required=True)
    windows.add_argument("--out", required=True, type=Path)
    kit = commands.add_parser("kit-build")
    kit.add_argument("--out", required=True, type=Path)
    kit.add_argument("--python", type=Path, default=STAGE_ROOT / "venv/bin/python")
    verify = commands.add_parser("kit-verify")
    verify.add_argument("root", type=Path)
    train = commands.add_parser("training-view")
    train.add_argument("--generation", required=True, type=Path)
    train.add_argument("--windows", required=True, type=Path)
    train.add_argument("--out", required=True, type=Path)
    build = commands.add_parser("build")
    build.add_argument("--windows", required=True, type=Path)
    build.add_argument("arguments", nargs=argparse.REMAINDER)
    calibration = commands.add_parser("calibrate-diversity")
    calibration.add_argument("--generation", required=True, type=Path)
    calibration.add_argument("--windows", required=True, type=Path)
    calibration.add_argument("--out", required=True, type=Path)
    for name in (
        "prepare",
        "run-research",
        "freeze-field",
        "evaluate-final",
        "continue",
        "qualify-forward",
    ):
        action = commands.add_parser(name)
        action.add_argument("--config", required=True, type=Path)
        if name in ("run-research", "evaluate-final", "continue", "qualify-forward"):
            action.add_argument("--decision", required=True, type=Path)
        if name == "run-research":
            action.add_argument("--specs", required=True, type=Path)
        if name == "freeze-field":
            action.add_argument("--families", required=True, type=Path)
            action.add_argument("--calibration", required=True, type=Path)
            action.add_argument("--pair-reviews", type=Path)
        if name in ("continue", "qualify-forward"):
            action.add_argument("--team", required=True)
        if name == "continue":
            action.add_argument("--through", required=True)
            action.add_argument("--publications", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(status(args.evidence_root), indent=2))
    elif args.command == "windows":
        plan = WindowPlan(args.catchup_end)
        atomic_json(args.out, dataclasses.asdict(plan))
        print(plan.sha256)
    elif args.command == "kit-build":
        print(export_kit(args.out, python=args.python))
    elif args.command == "kit-verify":
        print(verify_kit(args.root))
    elif args.command == "training-view":
        plan = WindowPlan(**json.loads(args.windows.read_text()))
        print(build_is_mount(args.generation, args.out, cut=plan.edges["development"]))
    elif args.command == "calibrate-diversity":
        from .diversity import run_calibration
        from .store import CausalStore

        plan = WindowPlan(**json.loads(args.windows.read_text()))
        result = run_calibration(CausalStore.open(args.generation), plan)
        atomic_json(args.out, result)
        print(str(args.out))
    elif args.command == "build":
        import runpy

        plan = WindowPlan(**json.loads(args.windows.read_text()))
        script = Path(__file__).resolve().parents[4] / "scripts/top40v9_build.py"
        sys.argv = [str(script), *args.arguments]
        with bind_windows(plan):
            runpy.run_path(str(script), run_name="__main__")
    else:
        from .configuration import load_service
        from .workflow import Tournament

        service, settings = load_service(args.config)
        tournament = Tournament(service)
        decision = json.loads(args.decision.read_text()) if hasattr(args, "decision") else None
        if args.command == "prepare":
            service.prepare_validation()
            result = {"validation_ready": True, "activation_authorized": False}
        elif args.command == "run-research":
            from .coordinator import ResearchCoordinator
            from .workspace import read_spec

            paths = json.loads(args.specs.read_text())
            pin = Path(settings["toolchain"])
            metadata = json.loads(pin.read_text())
            runner = ResearchCoordinator(
                service,
                toolchain=pin,
                cli=metadata["cli"]["path"],
                venv=metadata["venv"]["path"],
                evidence_root=Path(settings["evidence_root"]),
            )
            result = runner.run(
                {team: read_spec(path) for team, path in paths.items()}, decision=decision
            )
        elif args.command == "freeze-field":
            result = tournament.freeze_field(
                families=json.loads(args.families.read_text()),
                calibration=json.loads(args.calibration.read_text()),
                pair_reviews=json.loads(args.pair_reviews.read_text())
                if args.pair_reviews
                else None,
            )
        elif args.command == "evaluate-final":
            result = tournament.evaluate_final(decision=decision)
        elif args.command == "continue":
            result = tournament.continue_frozen(
                args.team,
                end=args.through,
                decision=decision,
                publication_times=json.loads(args.publications.read_text()),
            )
        else:
            result = tournament.qualify_forward(args.team, decision=decision)
        print(json.dumps(result, indent=2))
    return 0
