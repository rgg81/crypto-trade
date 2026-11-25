"""V11 organizer CLI; status is read-only and activation is always explicit."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path

import crypto_trade.tournament.v9.loadguard

from .plan import Plan
from .policy import ENGINE_POLICY, ROOT, OuterPolicy, ResearchLimits, require_runtime
from .providers import Roster

CONFIG = ROOT / "tournament/top40-v11"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    status_command = commands.add_parser("status")
    status_command.add_argument("--release", type=Path)
    calendar = commands.add_parser("calendar")
    calendar.add_argument("--plan", type=Path)
    check = commands.add_parser("check-plan")
    check.add_argument("plan", type=Path)
    roster = commands.add_parser("check-roster")
    roster.add_argument("roster", type=Path)
    calibration = commands.add_parser("calibrate")
    calibration.add_argument("generation", type=Path)
    calibration.add_argument("--root", required=True, type=Path)
    calibration.add_argument("--plan", required=True, type=Path)
    native = commands.add_parser("qualify-provider")
    native.add_argument("--out", required=True, type=Path)
    native.add_argument("--toolchain", required=True, type=Path)
    native.add_argument("--timeout", type=int, default=180)
    prepared = commands.add_parser("check-release")
    prepared.add_argument("release", type=Path)
    readiness = commands.add_parser("check-readiness")
    readiness.add_argument("release", type=Path)
    readiness.add_argument("--evidence-root", required=True, type=Path)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--root", required=True, type=Path)
    build_release = commands.add_parser("prepare-release")
    build_release.add_argument("inventory", type=Path)
    build_release.add_argument("--out", required=True, type=Path)
    research = commands.add_parser("run-research")
    research.add_argument("release", type=Path)
    research.add_argument("--evidence-root", required=True, type=Path)
    research.add_argument("--authorization", required=True, type=Path)
    research.add_argument("--round", type=int, default=1)
    research.add_argument("--all-rounds", action="store_true")
    research.add_argument("--team", choices=ENGINE_POLICY.teams)
    assignment = commands.add_parser("assign-team")
    assignment.add_argument("release", type=Path)
    assignment.add_argument("--authorization", required=True, type=Path)
    for name in ("run-holdout", "run-catchup"):
        evaluation = commands.add_parser(name)
        evaluation.add_argument("release", type=Path)
        evaluation.add_argument("--evidence-root", required=True, type=Path)
        evaluation.add_argument("--authorization", required=True, type=Path)
    build = commands.add_parser("kit-build")
    build.add_argument("--out", required=True, type=Path)
    build.add_argument("--python", required=True, type=Path)
    build.add_argument("--synthetic", action="store_true")
    verify = commands.add_parser("kit-verify")
    verify.add_argument("root", type=Path)
    verify.add_argument("--synthetic", action="store_true")
    public = commands.add_parser("import-public")
    public.add_argument("source", type=Path)
    public.add_argument("--destination", required=True, type=Path)
    public.add_argument("--plan", required=True, type=Path)
    bootstrap = commands.add_parser("bootstrap-paper")
    bootstrap.add_argument("generation", type=Path)
    bootstrap.add_argument("--root", required=True, type=Path)
    bootstrap.add_argument("--observed-availability", type=Path)
    args = parser.parse_args(argv)
    result = dict(
        edition="top40-v11",
        ready=False,
        activation_authorized=False,
        research_started=None,
        services_armed=None,
        runtime_status_observed=False,
    )
    try:
        if args.command in ("status", "calendar", "check-plan"):
            path = getattr(args, "plan", None) or CONFIG / "plan.json"
            plan = Plan.from_dict(json.loads(path.read_text()))
            result.update(plan.summary(), plan_valid=True, freshness_certified=False)
            if args.command == "status":
                roster = Roster.from_dict(json.loads((CONFIG / "roster.json").read_text()))
                try:
                    require_runtime()
                    runtime_prepared = True
                except ValueError:
                    runtime_prepared = False
                result.update(
                    research=dataclasses.asdict(ResearchLimits()),
                    provider_slots={
                        team: None if pin is None else dataclasses.asdict(pin)
                        for team, pin in roster.assignments.items()
                    },
                    local_environment_valid=runtime_prepared,
                    paper_selection="user_decides",
                    minimum_paper_weeks=13,
                    launch_targets_seconds=dict(prepared=900, fresh_lanes=1800, blocker_report=300),
                    required_runtime=dict(python="3.13", cpu_ids=[18], numeric_threads=1),
                    remaining=[
                        "qualify prepared V11 public data"
                        if plan.data_sha256
                        else "bind and qualify V11 public data",
                        "assign each remaining model slot before admitting that team",
                        "qualify selected provider runtimes and isolation",
                        "complete current release and paper-route evidence",
                        "independent adversarial review",
                    ],
                )
            if args.command == "status" and args.release is not None:
                from .release import load_release
                from .status import research_status

                result.update(research_status(load_release(args.release)))
        elif args.command == "check-roster":
            roster = Roster.from_dict(json.loads(args.roster.read_text()))
            roster.require_complete()
            result.update(roster_valid=True, roster=roster.identity)
        elif args.command == "calibrate":
            from .calibration import calibrate

            plan = Plan.from_dict(json.loads(args.plan.read_text()))
            result.update(calibrate(args.generation, args.root, plan=plan, policy=OuterPolicy()))
        elif args.command == "qualify-provider":
            from .native_qualification import qualify

            result.update(qualify(out=args.out, pin=args.toolchain, timeout=args.timeout))
        elif args.command == "prepare":
            from .preparation import prepare

            result.update(prepare(args.root))
        elif args.command == "prepare-release":
            from .preparation import prepare_release

            result.update(prepare_release(args.inventory, args.out))
        elif args.command in ("check-release", "check-readiness"):
            from .release import load_release

            release = load_release(args.release)
            if args.command == "check-readiness":
                from .readiness import status

                result.update(status(release, args.evidence_root))
            else:
                result.update(release.status())
        elif args.command == "run-research":
            from .coordinator import TERMINAL
            from .launch import start

            outcome = start(
                args.release,
                args.evidence_root,
                args.authorization,
                number=args.round,
                all_rounds=args.all_rounds,
                team=args.team,
            )
            print(json.dumps(outcome, indent=2))
            if args.all_rounds:
                return 0 if outcome["status"] == "research_rounds_complete" else 2
            return 0 if all(state["status"] in TERMINAL for state in outcome.values()) else 2
        elif args.command == "assign-team":
            from .providers import enroll
            from .release import load_release

            result.update(enroll(load_release(args.release), args.authorization))
        elif args.command in ("run-holdout", "run-catchup"):
            from .preparation import evaluate

            result.update(
                evaluate(
                    args.release,
                    args.evidence_root,
                    args.authorization,
                    phase="holdout" if args.command == "run-holdout" else "catchup",
                )
            )
        elif args.command == "kit-build":
            from .export import export_kit

            require_runtime()
            result["kit"] = export_kit(
                args.out,
                python=args.python,
                limits=ResearchLimits(),
                outer=OuterPolicy(),
                synthetic=args.synthetic,
            )
        elif args.command == "kit-verify":
            from .export import verify_kit

            result["kit"] = verify_kit(args.root, synthetic=args.synthetic)
        elif args.command == "import-public":
            from .data import import_generation

            plan = Plan.from_dict(json.loads(args.plan.read_text()))
            result["generation"] = str(import_generation(args.source, args.destination, plan=plan))
        elif args.command == "bootstrap-paper":
            from .data import bootstrap_paper

            result.update(
                bootstrap_paper(
                    args.generation, args.root, observed_availability=args.observed_availability
                )
            )
    except (OSError, ValueError, TypeError, KeyError, PermissionError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    return 2 if args.command == "qualify-provider" and not result.get("passed") else 0


if __name__ == "__main__":
    crypto_trade.tournament.v9.loadguard.check()
    raise SystemExit(main())
