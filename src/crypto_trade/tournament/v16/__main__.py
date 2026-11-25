"""V14 organizer commands; research and paper authority are separate frozen contracts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import crypto_trade.tournament.v9.loadguard

from .design import design_status, draft_design, validate_design
from .runtime import ROOT, runtime_status


def _organizer(path):
    from .release import load_release
    from .service import OrganizerService

    release = load_release(path)
    release.verify()
    return OrganizerService(
        design=release.design,
        store=release.store,
        worker=release.worker,
        root=release.root,
        classification=release.binding["classification"],
        policy=release.policy,
        release=release.path,
    )


def _bootstrap_paper(args):
    import dataclasses

    from .evidence import _read
    from .paper import bootstrap
    from .sealed import _configuration, freeze_field

    service = _organizer(args.release)
    field = freeze_field(service)
    entry = next(
        (
            row
            for row in field["entries"]
            if row["team"] == args.team and row["candidate"] == args.candidate
        ),
        None,
    )
    if entry is None:
        raise ValueError("paper selection must name the original frozen V14 candidate")
    eligibility, _ = _read(service.root, f"paper-eligible/{args.team}/{args.candidate}.json")
    configuration = _configuration(service, entry)
    return bootstrap(
        args.root,
        historical_report=Path(eligibility["catchup_report"]),
        binding=entry["binding"],
        design=service.design,
        store=service.store,
        source=Path(entry["source"]),
        worker=dataclasses.replace(service.worker, configuration=configuration),
        configuration=configuration,
        selection=args.selection,
        limits=dict(
            watermark_hours=args.watermark_hours, maximum_tick_seconds=args.maximum_tick_seconds
        ),
        release_path=args.release,
        authorization_path=args.authorization,
    )


def _account_worker(release, root):
    import dataclasses

    from .evidence import _read
    from .paths import private_root

    root = private_root(root, synthetic=release.synthetic)
    account, _ = _read(root, "release.json")
    if account.get("synthetic") is not release.synthetic or any(
        account["binding"].get(key) != value for key, value in release.binding.items()
    ):
        raise ValueError("the paper account belongs to a different frozen V14 release")
    return dataclasses.replace(release.worker, configuration=account["configuration"])


def _held_symbols(release, root):
    from . import paper
    from .paths import private_root

    root = private_root(root, synthetic=release.synthetic)
    paper._verify(root, _account_worker(release, root))
    _, committed = paper._stored(root)
    if not committed:
        raise ValueError("held-symbol collection requires the original committed full account")
    state = committed[-1]["state"]
    return tuple(
        sorted(set().union(*(state[name] for name in ("holdings", "pending", "deferred"))))
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status")
    status.add_argument("--design", type=Path, default=ROOT / "tournament/top40-v16/design.json")
    status.add_argument("--release", type=Path)
    status.add_argument("--team")
    check = commands.add_parser("check-design")
    check.add_argument("design", type=Path)
    check.add_argument("--frozen", action="store_true")
    commands.add_parser("draft-design")
    evaluate = commands.add_parser("evaluate-evidence")
    evaluate.add_argument("registration", type=Path)
    evaluate.add_argument("package", type=Path)
    evaluate.add_argument("--binding", type=Path, required=True)
    synthetic = commands.add_parser("synthetic-qualification")
    synthetic.add_argument("--out", type=Path, required=True)
    synthetic.add_argument(
        "--phase", choices=("development", "holdout", "catchup"), default="catchup"
    )
    kit = commands.add_parser("kit-build")
    kit.add_argument("design", type=Path)
    kit.add_argument("--out", type=Path, required=True)
    kit.add_argument("--synthetic", action="store_true")
    runtime = commands.add_parser("provision-runtime")
    runtime.add_argument("design", type=Path)
    runtime.add_argument("--root", type=Path, required=True)
    inventory = commands.add_parser("capture-inventory")
    inventory.add_argument("design", type=Path)
    inventory.add_argument("toolchain", type=Path)
    inventory.add_argument("--out", type=Path, required=True)
    inventory.add_argument("--team", required=True)
    data_inventory = commands.add_parser("inventory-data")
    data_inventory.add_argument("manifest", type=Path)
    data_inventory.add_argument("--synthetic", action="store_true")
    data_import = commands.add_parser("import-data")
    data_import.add_argument("manifest", type=Path)
    data_import.add_argument("design", type=Path)
    data_import.add_argument("--out", type=Path, required=True)
    data_import.add_argument("--synthetic", action="store_true")
    prepare = commands.add_parser("prepare-release")
    prepare.add_argument("inventory", type=Path)
    qualify = commands.add_parser("qualify-route")
    qualify.add_argument("release", type=Path)
    qualify.add_argument(
        "route",
        choices=("data", "software", "calibration", "paper_route", "independent_review", "native"),
    )
    qualify.add_argument("--team")
    qualify.add_argument("--authorization", type=Path)
    research = commands.add_parser("run-research")
    research.add_argument("release", type=Path)
    research.add_argument("--authorization", type=Path, required=True)
    research.add_argument("--team")
    research.add_argument("--round", type=int, default=1)
    research.add_argument("--all-rounds", action="store_true")
    freeze = commands.add_parser("freeze-field")
    freeze.add_argument("release", type=Path)
    sealed = commands.add_parser("evaluate-field")
    sealed.add_argument("release", type=Path)
    sealed.add_argument("--phase", required=True, choices=("holdout", "catchup"))
    sealed.add_argument("--authorization", type=Path)
    recover = commands.add_parser("recover")
    recover.add_argument("release", type=Path)
    recover.add_argument("--team", required=True)
    recover.add_argument("--round", type=int, required=True)
    recover.add_argument(
        "--operation",
        choices=("host", "ticket", "publication", "review-format", "integrity", "sealed"),
        required=True,
    )
    recover.add_argument("--identity")
    recover.add_argument(
        "--kind", help="review/comparison id, integrity cost multiplier, or sealed phase"
    )
    recover.add_argument("--authorization", type=Path)
    paper_bootstrap = commands.add_parser("paper-bootstrap")
    paper_bootstrap.add_argument("release", type=Path)
    paper_bootstrap.add_argument("--team", required=True)
    paper_bootstrap.add_argument("--candidate", required=True)
    paper_bootstrap.add_argument("--root", type=Path, required=True)
    paper_bootstrap.add_argument("--selection", type=Path, required=True)
    paper_bootstrap.add_argument("--watermark-hours", type=int, required=True)
    paper_bootstrap.add_argument("--maximum-tick-seconds", type=float, required=True)
    paper_bootstrap.add_argument("--authorization", type=Path, required=True)
    for name in ("paper-tick", "paper-report", "paper-serve"):
        account = commands.add_parser(name)
        account.add_argument("release", type=Path)
        account.add_argument("--root", type=Path, required=True)
        if name != "paper-report":
            account.add_argument("--store", type=Path, required=True)
        if name == "paper-serve":
            account.add_argument("--poll-seconds", type=float, required=True)
            account.add_argument("--max-cycles", type=int)
    for name in (
        "paper-data-bootstrap",
        "paper-data-update",
        "paper-data-serve",
        "observe-paper-provider",
    ):
        feed = commands.add_parser(name)
        feed.add_argument("release", type=Path)
        feed.add_argument("--root", type=Path, required=True)
        if name in ("paper-data-bootstrap", "observe-paper-provider"):
            feed.add_argument("--authorization", type=Path, required=True)
        if name == "paper-data-bootstrap":
            feed.add_argument("--limits", type=Path, required=True)
        if name in ("paper-data-update", "paper-data-serve"):
            feed.add_argument("--paper-root", type=Path, required=True)
        if name == "paper-data-serve":
            feed.add_argument("--poll-seconds", type=float, required=True)
            feed.add_argument("--max-cycles", type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == "draft-design":
            result = draft_design()
        elif args.command == "status" and args.release is not None:
            from .release import load_release

            result = load_release(args.release).status(team=args.team)
        elif args.command in ("status", "check-design"):
            value = json.loads(args.design.read_text())
            validate_design(value, require_frozen=getattr(args, "frozen", False))
            result = design_status(value)
            if args.command == "status":
                result.update(
                    runtime=runtime_status(),
                    research_started=None,
                    runtime_state_observed=False,
                    selected_team_readiness=False,
                    complete_field_readiness=False,
                    service_health=None,
                    forward_observations=None,
                )
        elif args.command == "evaluate-evidence":
            from .evidence import assess_evidence

            result = assess_evidence(
                json.loads(args.registration.read_text()),
                json.loads(args.package.read_text()),
                binding=json.loads(args.binding.read_text()),
            )
            result.update(launch_authority=False, research_authorized=False)
        elif args.command == "synthetic-qualification":
            from .synthetic import rehearse

            result = rehearse(args.out, phase=args.phase)
        elif args.command == "kit-build":
            from .export import export_kit

            result = dict(
                kit=export_kit(
                    args.out, design=json.loads(args.design.read_text()), synthetic=args.synthetic
                ),
                readiness_evidence=False,
                launch_authority=False,
            )
        elif args.command == "provision-runtime":
            from .toolchain import provision

            result = provision(args.root, design=json.loads(args.design.read_text()))
        elif args.command == "capture-inventory":
            from .native_qualification import capture_inventory

            result = capture_inventory(
                json.loads(args.design.read_text()), json.loads(args.toolchain.read_text()), out=args.out, team=args.team
            )
        elif args.command == "inventory-data":
            from .data import inventory_public_generation

            result = inventory_public_generation(args.manifest, synthetic=args.synthetic)
        elif args.command == "import-data":
            from .data import import_public_generation

            generation = import_public_generation(
                args.manifest,
                args.out,
                design=json.loads(args.design.read_text()),
                synthetic=args.synthetic,
            )
            result = dict(
                generation=str(generation),
                identity=generation.name,
                classification="synthetic" if args.synthetic else "retrospective_screening",
                qualification_evidence=False,
            )
        elif args.command == "prepare-release":
            from .release import prepare_release

            release = prepare_release(**json.loads(args.inventory.read_text()))
            result = dict(
                release=str(release.path), identity=release.identity, readiness=release.status()
            )
        elif args.command == "qualify-route":
            from .release import load_release, qualify_route

            release = load_release(args.release)
            result = qualify_route(
                release, args.route, team=args.team, authorization=args.authorization
            )
        elif args.command == "run-research":
            from .native import run_research

            result = run_research(
                args.release,
                args.authorization,
                team=args.team,
                number=args.round,
                all_rounds=args.all_rounds,
            )
        elif args.command == "freeze-field":
            from .sealed import freeze_field

            result = freeze_field(_organizer(args.release))
        elif args.command == "evaluate-field":
            from .sealed import evaluate_field

            result = evaluate_field(
                _organizer(args.release), phase=args.phase, authorization=args.authorization
            )
        elif args.command == "recover":
            from .recovery import recover

            result = recover(
                _organizer(args.release),
                team=args.team,
                number=args.round,
                operation=args.operation,
                identity=args.identity,
                kind=args.kind,
                authorization=args.authorization,
            )
        elif args.command == "paper-bootstrap":
            result = _bootstrap_paper(args)
        elif args.command.startswith("paper-data-") or args.command == "observe-paper-provider":
            from . import paper_data
            from .release import load_release

            release = load_release(args.release)
            release.verify()
            if args.command == "observe-paper-provider":
                result = paper_data.observe_provider(
                    release, root=args.root, authorization=args.authorization
                )
            elif args.command == "paper-data-bootstrap":
                result = paper_data.bootstrap(
                    release,
                    args.root,
                    limits=json.loads(args.limits.read_text()),
                    authorization=args.authorization,
                )
            elif args.command == "paper-data-update":
                result = paper_data.update(
                    release, args.root, held=_held_symbols(release, args.paper_root)
                )
            else:
                result = paper_data.serve(
                    release,
                    args.root,
                    held_provider=lambda: _held_symbols(release, args.paper_root),
                    poll_seconds=args.poll_seconds,
                    max_cycles=args.max_cycles,
                )
        else:
            from crypto_trade.tournament.v9.store import CausalStore

            from . import paper
            from .paths import private_root
            from .release import load_release

            release = load_release(args.release)
            release.verify()
            worker = _account_worker(release, args.root)
            if args.command == "paper-report":
                result = paper.report(args.root, worker=worker)
            elif args.command == "paper-serve":
                result = paper.serve(
                    args.root,
                    store_root=args.store,
                    worker=worker,
                    poll_seconds=args.poll_seconds,
                    max_cycles=args.max_cycles,
                )
            else:
                store_root = private_root(args.store, synthetic=release.synthetic)
                result = paper.tick(
                    args.root,
                    store=CausalStore.open(store_root, kind="forward", verify=True),
                    worker=worker,
                )
    except (ValueError, TypeError, KeyError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    crypto_trade.tournament.v9.loadguard.check()
    raise SystemExit(main())