"""V10 preparation commands; no inherited tournament activation dispatch."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import crypto_trade.tournament.v9.loadguard

from .plan import Plan


def main(argv=None):
    parser = argparse.ArgumentParser(description="Top-40 V10 organizer preparation")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    check = commands.add_parser("check-plan")
    check.add_argument("plan", type=Path)
    prepared = commands.add_parser("check-release")
    prepared.add_argument("release", type=Path)
    readiness = commands.add_parser("check-readiness")
    readiness.add_argument("release", type=Path)
    readiness.add_argument("--evidence-root", required=True, type=Path)
    research = commands.add_parser("run-research")
    research.add_argument("release", type=Path)
    research.add_argument("--evidence-root", required=True, type=Path)
    research.add_argument("--authorization", required=True, type=Path)
    research.add_argument("--round", type=int, default=1)
    research.add_argument("--all-rounds", action="store_true")
    research.add_argument("--selection-review", action="store_true")
    build = commands.add_parser("kit-build")
    build.add_argument("--policy", required=True, type=Path)
    build.add_argument("--python", required=True, type=Path)
    build.add_argument("--out", required=True, type=Path)
    build.add_argument("--synthetic", action="store_true")
    verify = commands.add_parser("kit-verify")
    verify.add_argument("root", type=Path)
    verify.add_argument("--synthetic", action="store_true")
    args = parser.parse_args(argv)
    result = dict(
        edition="top40-v10",
        phase="preparation",
        ready=False,
        activation_authorized=False,
        required_runtime=dict(
            model="gpt-6.1-sol", reasoning_effort="max", cpu_ids=[18], numeric_threads=1
        ),
    )
    if args.command == "run-research":
        from .launch import start

        result = start(
            args.release,
            args.evidence_root,
            args.authorization,
            number=args.round,
            all_rounds=args.all_rounds,
            selection_review=args.selection_review,
        )
        print(json.dumps(result, indent=2))
        if args.all_rounds:
            return 0 if result["status"] == "research_rounds_complete" else 2
        from .coordinator import TERMINAL

        return 0 if all(state["status"] in TERMINAL for state in result.values()) else 2
    elif args.command == "check-plan":
        try:
            plan = Plan.from_dict(json.loads(args.plan.read_text()))
        except (ValueError, TypeError, KeyError, OSError) as error:
            parser.error(str(error))
        result.update(plan_valid=True, plan_sha256=plan.identity, freshness_certified=False)
    elif args.command in ("check-release", "check-readiness"):
        from .release import load_release

        try:
            release = load_release(args.release)
            if args.command == "check-readiness":
                from .readiness import status

                result.update(status(release, args.evidence_root))
            else:
                result.update(release.status())
        except (ValueError, TypeError, KeyError, OSError) as error:
            parser.error(str(error))
    elif args.command == "kit-build":
        from .export import export_kit
        from .policy import OuterPolicy, ResearchLimits

        try:
            policy = json.loads(args.policy.read_text())
            if policy.get("schema") != "top40-v10-kit-policy-v1":
                raise ValueError("an explicit V10 kit policy is required")
            result["kit"] = export_kit(
                args.out,
                python=args.python,
                limits=ResearchLimits(**policy["research"]),
                outer=OuterPolicy(**policy["outer_policy"]),
                synthetic=args.synthetic,
            )
        except (ValueError, TypeError, KeyError, OSError) as error:
            parser.error(str(error))
    elif args.command == "kit-verify":
        from .export import verify_kit

        try:
            result["kit"] = verify_kit(args.root, synthetic=args.synthetic)
        except (ValueError, TypeError, KeyError, OSError) as error:
            parser.error(str(error))
    result["remaining"] = [
        "freeze actual split/exposure manifest and training-only evidence calibration",
        "qualify the implemented native V10 service and participant launch path",
        "qualify V10 kit, isolated roots, native admission and recovery integration",
        "qualify prepared release, independent review and measured bounded launch path",
    ]
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    crypto_trade.tournament.v9.loadguard.check()
    raise SystemExit(main())
