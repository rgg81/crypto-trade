"""Single-desk paper runner; replay the unchanged research engine and publish only new rows."""

import argparse
import dataclasses
import hashlib
import json
import time
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec, cancellation
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.desk import delist_watch, live_append
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.store import APPEND_LOG, CausalStore
from crypto_trade.tournament.v11.build import file_entry
from crypto_trade.tournament.v11.export import verify_kit
from crypto_trade.tournament.v11.paths import exclusive, private_root
from crypto_trade.tournament.v11.policy import ENGINE_POLICY, ROOT, require_runtime
from crypto_trade.tournament.v11.release import artifact, implementation_identity

from . import paper_data as data
from .readiness import require_ready
from .release import GATES, load_release
from .reporting import paper_returns, performance
from .service import candidate_identity

FRAMES = ("hourly_equity", "fills", "events", "weekly_positions", "funding", "exposures")


def now():
    return pd.Timestamp.now(tz="UTC").as_unit("us")


def code_inventory():
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(__file__).parent.glob("paper*.py"))
    }


def confined(report):
    if type(report.get("landlock")) is not int or report["landlock"] < 1:
        raise RuntimeError("paper strategy worker lacks Landlock confinement")


def rows(result):
    out = {}
    for name in FRAMES:
        frame = getattr(result.simulation, name)
        if name == "hourly_equity":
            frame = frame.rename("equity").rename_axis("time").reset_index()
        out[name] = strict_json(frame.to_dict("records"))
    return out


def extend(previous, current):
    for name in FRAMES:
        if current[name][: len(previous[name])] != previous[name]:
            raise RuntimeError(f"published {name} changed; paper replay parity failed")
    return {name: current[name][len(previous[name]) :] for name in FRAMES}


def publications(chain):
    out = {}
    for entry in chain:
        for book in entry["books"]:
            key = book["decision_time"]
            if key in out:
                raise RuntimeError("a weekly paper decision was published twice")
            out[key] = book["published_at"]
    return out


def persist_books(path, books):
    chain = hashchain.read_chain(path)
    staged = {entry["book"]["decision_time"]: entry["book"] for entry in chain}
    additions = []
    for book in books:
        key = book["decision_time"]
        if key in staged:
            if staged[key] != book:
                raise RuntimeError("durably staged paper book changed")
        else:
            additions.append(dict(book=book))
    hashchain.append(path, additions, chain=chain)
    # Acknowledgement follows fsync+rename; an interrupted acknowledgement is delayed on recovery.
    return now().isoformat()


def committed_holdings(root):
    chain = hashchain.read_chain(root / "paper.jsonl")
    return sorted(chain[-1]["positions"]) if chain else []


def claim_data(data_root, desk, release, team, *, synthetic=False):
    data_root = private_root(data_root, synthetic=synthetic)
    desk = private_root(desk, synthetic=synthetic)
    owner = dict(
        schema="top40-v11-paper-data-owner-v1", desk=str(desk), research_release=release, team=team
    )
    path = data_root / "desk-owner.json"
    with exclusive(data_root / ".desk-owner.lock", synthetic=synthetic):
        if path.exists():
            if json.loads(artifact(file_entry(path), synthetic=synthetic).read_text()) != owner:
                raise ValueError("each paper data store belongs exclusively to one desk")
        else:
            atomic_json(path, owner)
    return file_entry(path)


def verify_release(root, *, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    release = json.loads(
        artifact(file_entry(root / "release.json"), synthetic=synthetic).read_text()
    )
    if (
        release.get("schema") != "top40-v11-paper-release-v1"
        or release["team"] not in ENGINE_POLICY.teams
        or release["mode"] != "paper_only"
        or release["paper_implementation"] != code_inventory()
        or release["research_implementation"] != implementation_identity()
        or release["synthetic"] is not synthetic
    ):
        raise ValueError("paper release identity or runtime changed")
    for entry in release["artifacts"].values():
        artifact(entry, synthetic=synthetic)
    manifest = artifact(release["artifacts"]["kit"], synthetic=synthetic)
    if manifest.name != "manifest.json" or manifest.parent != Path(release["sdk_parent"]):
        raise ValueError("paper SDK differs from its pinned research kit")
    owner_path = artifact(release["artifacts"]["data_owner"], synthetic=synthetic)
    if owner_path != Path(release["data_root"]) / "desk-owner.json" or json.loads(
        owner_path.read_text()
    ) != dict(
        schema="top40-v11-paper-data-owner-v1",
        desk=str(root),
        research_release=release["research_release"],
        team=release["team"],
    ):
        raise ValueError("paper data ownership changed")
    verify_kit(manifest.parent, synthetic=synthetic)
    return release


def prepare(release, evidence_root, selection_path, *, team, data_root):
    require_runtime()
    require_ready(release, evidence_root)
    selection_path = private_root(selection_path)
    selection = json.loads(artifact(file_entry(selection_path)).read_text())
    if (
        selection.get("schema") != "top40-v11-paper-selection-v1"
        or selection.get("release") != release.identity
        or selection.get("user_selected") is not True
        or not selection.get("user_words")
        or team not in selection.get("teams", ())
        or not set(selection["teams"]) <= set(ENGINE_POLICY.teams)
        or len(set(selection["teams"])) != len(selection["teams"])
    ):
        raise PermissionError("the user chooses the paper field after sealed evaluation")
    batch_path = release.root / "outer-batch.json"
    batch = json.loads(artifact(file_entry(batch_path)).read_text())
    if batch["identity"] != selection.get("batch"):
        raise ValueError("paper selection belongs to a different frozen field")
    entry = next(row for row in batch["entries"] if row["team"] == team)
    number = entry["round"]
    catchup_path = release.root / "catchup-results" / f"{team}-round-{number}.json"
    catchup = json.loads(artifact(file_entry(catchup_path)).read_text())
    if (
        catchup.get("status") != "eligible_for_paper_selection"
        or catchup.get("batch") != batch["identity"]
        or catchup.get("candidate") != entry["identity"]
        or catchup.get("result_identity")
        != digest({k: v for k, v in catchup.items() if k != "result_identity"})
    ):
        raise ValueError("paper requires the frozen candidate's completed catch-up eligibility")
    candidate_path = release.root / "candidates" / team / f"round-{number}.json"
    candidate = json.loads(artifact(file_entry(candidate_path)).read_text())
    if (
        candidate.get("release") != release.identity
        or candidate.get("identity") != entry["identity"]
        or candidate.get("identity")
        != candidate_identity(release, team, candidate["source_sha256"], candidate["configuration"])
        or candidate.get("bundle")
        != digest(dict(source=candidate["source_sha256"], configuration=candidate["configuration"]))
    ):
        raise ValueError("selected source/configuration binding changed")
    strategy = release.root / "bundles" / candidate["bundle"] / "strategy.py"
    if file_entry(strategy)["sha256"] != candidate["source_sha256"]:
        raise ValueError("selected source changed")
    data_root = private_root(data_root)
    store = CausalStore.open(data_root / "forward", kind="forward", verify=True)
    bootstrap_path = data_root / "bootstrap.json"
    bootstrap = json.loads(artifact(file_entry(bootstrap_path)).read_text())
    if (
        bootstrap.get("schema") != "top40-v11-paper-bootstrap-v1"
        or bootstrap.get("generation") != release.artifacts["generation"]
        or store.manifest["base"] != release.plan.data_sha256
        or store.end < release.plan.catchup.bounds[1]
    ):
        raise ValueError("paper data must descend from the qualified V11 generation")
    from .data import verify_retained_universe

    verify_retained_universe(store)
    root = private_root(ROOT / "state/top40v11/paper" / team)
    if root.exists():
        raise ValueError("a paper account cannot be silently replaced or reset")
    owner = claim_data(data_root, root, release.identity, team)
    root.mkdir(parents=True, mode=0o700)
    configuration = root / "configuration.json"
    atomic_json(configuration, candidate["configuration"])
    selection_snapshot = root / "selection.json"
    selection_snapshot.write_bytes(selection_path.read_bytes())
    selection_snapshot.chmod(0o400)
    stamp = now()
    start = stamp.normalize() + pd.Timedelta(days=(7 - stamp.weekday()) % 7)
    if start < stamp:
        start += pd.Timedelta(weeks=1)
    body = dict(
        schema="top40-v11-paper-release-v1",
        team=team,
        mode="paper_only",
        synthetic=False,
        research_release=release.identity,
        research_implementation=release.implementation,
        paper_implementation=code_inventory(),
        source=candidate["source_sha256"],
        data_root=str(data_root),
        sdk_parent=str(artifact(release.artifacts["kit"]).parent),
        initial_equity=100_000.0,
        cost_multiplier=1.0,
        minimum_paper_weeks=13,
        outcome_horizon_days=release.plan.outcome_horizon_days,
        training_start=release.plan.training.start,
        warmup_start=release.plan.warmup_start.isoformat(),
        prepared_at=stamp.isoformat(),
        start=start.isoformat(),
        artifacts=dict(
            strategy=file_entry(strategy),
            configuration=file_entry(configuration),
            selection=file_entry(selection_snapshot),
            catchup=file_entry(catchup_path),
            kit=release.artifacts["kit"],
            data_owner=owner,
        ),
    )
    atomic_json(root / "release.json", body)
    verify_release(root)
    evidence = {
        "selection": file_entry(selection_snapshot),
        "catchup": file_entry(catchup_path),
        "candidate": file_entry(candidate_path),
        "bootstrap": file_entry(bootstrap_path),
        **{
            "research_" + name: file_entry(Path(evidence_root) / (name + ".json")) for name in GATES
        },
    }
    for entry in evidence.values():
        artifact(entry)
    atomic_json(
        root / "qualification.json",
        dict(
            schema="top40-v11-paper-qualification-v1",
            passed=True,
            release_sha256=file_entry(root / "release.json")["sha256"],
            basis="Current qualified engine/SDK, frozen candidate, catch-up and data composition",
            checks=dict(
                source_and_configuration=True,
                research_release=True,
                sealed_evidence=True,
                retained_history=True,
                selected_by_user=True,
            ),
            evidence=evidence,
            activation_performed=False,
        ),
    )
    return body


def tick(root, *, synthetic=False):
    require_runtime()
    root = private_root(root, synthetic=synthetic)
    with exclusive(root / ".engine.lock", synthetic=synthetic):
        release = verify_release(root, synthetic=synthetic)
        qualification = json.loads((root / "qualification.json").read_text())
        if (
            qualification.get("schema") != "top40-v11-paper-qualification-v1"
            or qualification.get("passed") is not True
            or any(
                qualification.get("checks", {}).get(name) is not True
                for name in (
                    "source_and_configuration",
                    "research_release",
                    "sealed_evidence",
                    "retained_history",
                    "selected_by_user",
                )
            )
            or not qualification.get("evidence")
            or qualification["release_sha256"] != file_entry(root / "release.json")["sha256"]
        ):
            raise RuntimeError("current paper release has no passing qualification")
        for entry in qualification["evidence"].values():
            artifact(entry, synthetic=synthetic)
        chain = hashchain.read_chain(root / "paper.jsonl")
        published = publications(chain)
        start = pd.Timestamp(release["start"])
        through = pd.Timestamp(chain[-1]["period"]["end"]) if chain else start
        stamp = now()
        data_root = private_root(release["data_root"], synthetic=synthetic)
        notices_path = data_root / "notices/notices.jsonl"
        notices_chain = delist_watch.read_notices_log(notices_path)
        health = delist_watch.health_of(notices_chain, stamp)
        if health.state != "OK":
            raise RuntimeError("lifecycle monitor is stale")
        live_append.check_notices_binding(
            hashchain.read_chain(data_root / "forward" / APPEND_LOG), notices_chain
        )
        store = CausalStore.open(data_root / "forward", kind="forward", verify="appendlog")
        stop = min(store.end, (stamp - pd.Timedelta(hours=2)).floor("h"))
        status = dict(
            team=release["team"],
            mode="paper_only",
            evidence_class="forward_paper",
            cost_scenario=release["cost_multiplier"],
            minimum_observation_weeks=13,
            heartbeat=stamp.isoformat(),
            period=dict(
                start=start.isoformat(), end=through.isoformat(), end_exclusive=True, timezone="UTC"
            ),
            data_through=store.end.isoformat(),
            paper_log_head=hashchain.head(chain),
            equity=chain[-1]["equity"] if chain else release["initial_equity"],
            weekly_books=len(published),
            positions=chain[-1]["positions"] if chain else {},
            state="waiting_for_first_completed_paper_hour" if not chain else "running",
        )
        if stop <= through:
            atomic_json(root / "status.json", status)
            return status
        weeks = list(
            pd.date_range(start, stop - pd.Timedelta(microseconds=1), freq="W-MON", unit="us")
        )
        pending = [week.isoformat() for week in weeks if week.isoformat() not in published]
        times = {**published, **dict.fromkeys(pending, stamp.isoformat())}
        worker = WorkerSpec(
            ROOT / ".venv/bin/python",
            Path(release["sdk_parent"]),
            "bwrap",
            cpus=(18,),
            configuration=json.loads(
                artifact(release["artifacts"]["configuration"], synthetic=synthetic).read_text()
            ),
            sdk_package="t11sdk",
        )

        def replay():
            # shortcut: replay hourly; use checkpoints if the path exceeds the tick budget.
            return run_coupled(
                artifact(release["artifacts"]["strategy"], synthetic=synthetic),
                store,
                start=start,
                end=stop,
                worker=worker,
                cost_multiplier=release["cost_multiplier"],
                training_start=pd.Timestamp(release["training_start"]),
                warmup_start=pd.Timestamp(release["warmup_start"]),
                horizon_days=worker.configuration.get("training", {}).get(
                    "horizon_days", release["outcome_horizon_days"]
                ),
                refit_weeks=worker.configuration.get("training", {}).get("refit_weeks", 13),
                on_up=confined,
                config=EngineConfig.from_policy(ENGINE_POLICY),
                publication_times=times,
                failure_root=root / "unobserved-failures",
            )

        deadline = time.monotonic() + ENGINE_POLICY.paper.tick_timeout_minutes * 60

        def check_deadline():
            if time.monotonic() >= deadline:
                raise BudgetExceeded("paper cycle deadline exceeded; published state is preserved")

        with cancellation(check_deadline):
            result = replay()
        if any(week.status != "valid" for week in result.stream.weeks):
            raise RuntimeError("strategy decision failed; paper publication withheld")
        previous = {
            name: [row for entry in chain for row in entry["rows"][name]] for name in FRAMES
        }
        delta = extend(previous, rows(result))
        books = []
        staged = []
        for week in result.stream.weeks:
            key = week.decision_time.isoformat()
            value = dict(
                decision_time=key,
                published_at=times[key],
                positions=[dataclasses.asdict(p) for p in week.book.positions],
            )
            if key in published:
                original = next(
                    book
                    for entry in chain
                    for book in entry["books"]
                    if book["decision_time"] == key
                )
                if value != original:
                    raise RuntimeError("published weekly book changed")
            else:
                staged.append(dict(decision_time=key, positions=value["positions"]))
        if staged:
            acknowledged = persist_books(root / "books.jsonl", staged)
            books = [dict(**book, published_at=acknowledged) for book in staged]
            # All newly acknowledged books execute after stop; retiming changes no past row.
            times.update(dict.fromkeys(pending, acknowledged))
        sim = result.simulation
        equity = float(sim.hourly_equity.iloc[-1])
        payload = strict_json(
            dict(
                at=now().isoformat(),
                release_sha256=file_entry(root / "release.json")["sha256"],
                period=dict(
                    start=start.isoformat(),
                    end=stop.isoformat(),
                    end_exclusive=True,
                    timezone="UTC",
                ),
                data=store.id,
                rows=delta,
                books=books,
                state=sim.final_state.to_json(),
                equity=equity,
                positions={
                    key: dataclasses.asdict(value)
                    for key, value in sim.final_state.holdings.items()
                },
            )
        )
        report = performance(
            paper_returns(
                sim.hourly_equity, start=start, end=stop, initial_equity=release["initial_equity"]
            ),
            start=start,
            end=stop,
            cost=release["cost_multiplier"],
            evidence_class="forward_paper",
            exposures=sim.exposures,
        )
        chain = hashchain.append(root / "paper.jsonl", [payload], chain=chain)
        status.update(
            state="account_halted"
            if sim.final_state.halted or sim.final_state.operational_halt
            else "running",
            heartbeat=now().isoformat(),
            period=payload["period"],
            equity=equity,
            positions=payload["positions"],
            weekly_books=len(times),
            paper_log_head=hashchain.head(chain),
        )
        atomic_json(root / "performance.json", report)
        atomic_json(root / "status.json", status)
        return status


def serve(root):
    require_runtime()
    root = private_root(root)
    with exclusive(root / ".service.lock"):
        while True:
            try:
                release = verify_release(root)
                report = data.update(
                    root=release["data_root"],
                    held=committed_holdings(root),
                )
                print(f"market append: {report}", flush=True)
                print(json.dumps(tick(root), sort_keys=True), flush=True)
                (root / "error.json").unlink(missing_ok=True)
            except Exception as error:
                failure = dict(
                    at=now().isoformat(),
                    error=type(error).__name__,
                    detail=str(error)[:1500],
                    state="blocked_retrying",
                    mode="paper_only",
                )
                atomic_json(root / "error.json", failure)
                print(json.dumps(failure, sort_keys=True), flush=True)
            time.sleep(300)


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("command", choices=("prepare", "tick", "serve", "status"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--evidence-root", type=Path)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--team")
    parser.add_argument("--data-root", type=Path)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        if not all((args.release, args.evidence_root, args.selection, args.team, args.data_root)):
            parser.error("prepare requires release, evidence-root, selection, team and data-root")
        print(
            json.dumps(
                prepare(
                    load_release(args.release),
                    args.evidence_root,
                    args.selection,
                    team=args.team,
                    data_root=args.data_root,
                ),
                sort_keys=True,
            )
        )
    else:
        if args.root is None:
            parser.error("an explicit V11 desk root is required")
        root = private_root(args.root)
        if args.command == "tick":
            print(json.dumps(tick(root), sort_keys=True))
        elif args.command == "serve":
            serve(root)
        else:
            for name in ("status.json", "error.json"):
                path = root / name
                if path.exists():
                    print(path.read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
