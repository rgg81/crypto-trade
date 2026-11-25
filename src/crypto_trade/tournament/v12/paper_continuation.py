"""Full-account V12 continuation; historical, bridge and forward evidence remain separate."""

import dataclasses
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec, cancellation
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.desk import delist_watch, live_append
from crypto_trade.tournament.v9.engine import EngineConfig, execution_time
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.store import APPEND_LOG, CausalStore
from crypto_trade.tournament.v12 import paper, paper_data
from crypto_trade.tournament.v12.paths import exclusive, private_root
from crypto_trade.tournament.v12.policy import ENGINE_POLICY, ROOT, require_runtime
from crypto_trade.tournament.v12.release import artifact
from crypto_trade.tournament.v12.reporting import paper_returns, performance
from crypto_trade.tournament.v12.service import file_entry


def prepare(research, evidence_root, selection_path, *, team, data_root):
    from crypto_trade.tournament.v9.artifacts import digest

    from .data import verify_retained_universe
    from .readiness import require_ready
    from .service import candidate_identity

    require_runtime()
    require_ready(research, evidence_root)
    selection_path = private_root(selection_path)
    selection = json.loads(artifact(file_entry(selection_path)).read_text())
    if (
        selection.get("schema") != "top40-v12-paper-selection-v1"
        or selection.get("release") != research.identity
        or selection.get("user_selected") is not True
        or selection.get("account_reset") is not False
        or not selection.get("user_words")
        or team not in selection.get("teams", ())
    ):
        raise PermissionError("Explicit user selection with full account continuity is required")
    batch_path = research.root / "outer-batch.json"
    batch = json.loads(artifact(file_entry(batch_path)).read_text())
    if selection.get("batch") != batch["identity"] or batch["candidates"] != 8:
        raise ValueError("Paper selection must bind the complete eight-team field")
    entry = next(row for row in batch["entries"] if row["team"] == team)
    if not entry["eligible_for_outer"]:
        raise ValueError("An unsafe or unqualified development candidate cannot enter observation")
    candidate_path = research.root / "candidates" / team / f"round-{entry['round']}.json"
    candidate = json.loads(artifact(file_entry(candidate_path)).read_text())
    if (
        candidate["identity"] != entry["identity"]
        or candidate["identity"]
        != candidate_identity(
            research, team, candidate["source_sha256"], candidate["configuration"]
        )
        or candidate["release"] != research.identity
        or candidate["bundle"]
        != digest(dict(source=candidate["source_sha256"], configuration=candidate["configuration"]))
    ):
        raise ValueError("Selected candidate source or configuration changed")
    if "catchup_study" in selection:
        catchup_path = artifact(selection["catchup_study"])
    else:
        catchup_path = research.root / "catchup-results" / f"{team}-round-{entry['round']}.json"
    catchup = json.loads(artifact(file_entry(catchup_path)).read_text())
    if (
        catchup.get("candidate") != candidate["identity"]
        or catchup.get("batch") != batch["identity"]
        or catchup.get("status") not in ("eligible_for_paper_selection", "user_selected_study")
        or catchup.get("continuous_prefix_verified") is not True
        or catchup.get("result_identity")
        != digest({k: v for k, v in catchup.items() if k != "result_identity"})
        or catchup.get("period")
        != dict(start=research.plan.catchup.start, end=research.plan.catchup.end)
        or catchup.get("end_exclusive") is not True
    ):
        raise ValueError("Authentic completed catch-up evidence is required")
    for paths in catchup["paths"].values():
        for item in paths.values():
            artifact(item)
    strategy = research.root / "bundles" / candidate["bundle"] / "strategy.py"
    if file_entry(strategy)["sha256"] != candidate["source_sha256"]:
        raise ValueError("Selected source changed")
    data_root = private_root(data_root)
    store = CausalStore.open(data_root / "forward", kind="forward", verify=True)
    bootstrap_path = data_root / "bootstrap.json"
    bootstrap = json.loads(artifact(file_entry(bootstrap_path)).read_text())
    if (
        bootstrap["generation"] != research.artifacts["generation"]
        or store.manifest["base"] != research.plan.data_sha256
    ):
        raise ValueError("Continuation data must descend from the V12 generation")
    verify_retained_universe(store)
    root = private_root(ROOT / "state/top40v12/paper" / team)
    with exclusive(research.root / "paper-preparation.lock"):
        if root.exists():
            raise ValueError("Never replace or reset an existing continuous account")
        stamp = paper.now()
        activation = pd.Timestamp(selection["forward_start"])
        if (
            activation.tzinfo is None
            or activation.utcoffset().total_seconds()
            or activation <= stamp
        ):
            raise ValueError("The user-selected forward boundary must still be in the future UTC")
        if activation != activation.floor("h"):
            raise ValueError("Forward activation must be a whole hour")
        owner = paper.claim_data(data_root, root, research.identity, team)
        root.mkdir(parents=True, mode=0o700)
        configuration = root / "configuration.json"
        atomic_json(configuration, candidate["configuration"])
        selection_copy = root / "selection.json"
        selection_copy.write_bytes(selection_path.read_bytes())
        selection_copy.chmod(0o400)
        paths = catchup["paths"]["1.0"]
        body = dict(
            schema="top40-v12-continuation-release-v1",
            team=team,
            mode="paper_only",
            synthetic=False,
            research_release=research.identity,
            research_implementation=research.implementation,
            paper_implementation=paper.code_inventory(),
            source=candidate["source_sha256"],
            data_root=str(data_root),
            sdk_parent=str(artifact(research.artifacts["kit"]).parent),
            initial_equity=100000.0,
            initial_equity_basis="original account at replay_start",
            account_reset=False,
            cost_multiplier=1.0,
            minimum_paper_weeks=13,
            selection_basis="explicit_user_selection",
            statistical_eligibility=catchup.get("statistical_eligibility", "outer_selection_pass"),
            outcome_horizon_days=research.plan.outcome_horizon_days,
            training_start=research.plan.training.start,
            warmup_start=research.plan.warmup_start.isoformat(),
            replay_start=research.plan.inner.start,
            catchup_end=research.plan.catchup.end,
            prepared_at=stamp.isoformat(),
            start=activation.isoformat(),
            artifacts=dict(
                strategy=file_entry(strategy),
                configuration=file_entry(configuration),
                selection=file_entry(selection_copy),
                catchup=file_entry(catchup_path),
                catchup_account=paths["account"],
                catchup_hourly=paths["hourly"],
                catchup_daily=paths["daily"],
                kit=research.artifacts["kit"],
                data_owner=owner,
            ),
        )
        atomic_json(root / "release.json", body)
        paper.verify_release(root, continuation=True)
        # Replay parity is established before publication authority or a process is created.
        worker = WorkerSpec(
            ROOT / ".venv/bin/python",
            Path(body["sdk_parent"]),
            "bwrap",
            cpus=(18,),
            configuration=candidate["configuration"],
            sdk_package="t12sdk",
        )
        result = run_coupled(
            strategy,
            store,
            start=research.plan.inner.bounds[0],
            end=research.plan.catchup.bounds[1],
            worker=worker,
            cost_multiplier=1.0,
            training_start=research.plan.training.bounds[0],
            warmup_start=research.plan.warmup_start,
            horizon_days=candidate["configuration"]
            .get("training", {})
            .get("horizon_days", research.plan.outcome_horizon_days),
            refit_weeks=candidate["configuration"].get("training", {}).get("refit_weeks", 13),
            config=EngineConfig.from_policy(ENGINE_POLICY),
            checkpoint_times=[research.plan.catchup.bounds[1]],
            on_up=paper.confined,
            failure_root=root / "preparation-failures",
        )
        check_catchup(body, result)
        atomic_json(
            root / "qualification.json",
            dict(
                schema="top40-v12-continuation-qualification-v1",
                passed=True,
                release_sha256=file_entry(root / "release.json")["sha256"],
                activation_performed=False,
                checks=dict.fromkeys(
                    (
                        "source_and_configuration",
                        "research_release",
                        "sealed_evidence",
                        "retained_history",
                        "selected_by_user",
                        "exact_catchup_parity",
                        "continuous_account",
                        "adapter_review",
                    ),
                    True,
                ),
                evidence=dict(
                    selection=file_entry(selection_copy),
                    candidate=file_entry(candidate_path),
                    catchup=file_entry(catchup_path),
                    bootstrap=file_entry(bootstrap_path),
                    review=file_entry(Path(evidence_root) / "independent-review.json"),
                ),
            ),
        )
        return body


def verify(root, *, synthetic=False):
    release = paper.verify_release(root, synthetic=synthetic, continuation=True)
    qualification = json.loads(
        artifact(file_entry(root / "qualification.json"), synthetic=synthetic).read_text()
    )
    if (
        qualification.get("schema") != "top40-v12-continuation-qualification-v1"
        or qualification.get("passed") is not True
        or qualification.get("release_sha256") != file_entry(root / "release.json")["sha256"]
        or (
            not all(
                qualification.get("checks", {}).get(k) is True
                for k in (
                    "source_and_configuration",
                    "research_release",
                    "sealed_evidence",
                    "retained_history",
                    "selected_by_user",
                    "exact_catchup_parity",
                    "continuous_account",
                    "adapter_review",
                )
            )
        )
    ):
        raise ValueError("Continuous paper qualification is missing or changed")
    for entry in qualification["evidence"].values():
        artifact(entry, synthetic=synthetic)
    return release


def require_acknowledged(initial, chain, head, through):
    if head == hashchain.ZERO:
        if not through == initial["through"]:
            raise ValueError("Acknowledged baseline boundary changed")
    else:
        matches = [entry for entry in chain if entry["hash"] == head]
        if not (len(matches) == 1 and matches[0]["through"] == through):
            raise ValueError("Acknowledged execution journal is missing or rolled back")


def stored(root):
    baseline = root / "replay-baseline.json"
    initial = json.loads(baseline.read_text()) if baseline.exists() else None
    chain = hashchain.read_chain(root / "execution.jsonl")
    if not (initial is not None or not chain):
        raise ValueError("Continuation identity or prefix changed")
    marker = root / "execution-acknowledgement.json"
    status = root / "status.json"
    if marker.exists():
        value = json.loads(marker.read_text())
        if not initial is not None:
            raise ValueError("Continuation identity or prefix changed")
        require_acknowledged(initial, chain, value["head"], value["through"])
    elif not not chain:
        raise ValueError("Execution journal lost its durable acknowledgement")
    if status.exists():
        value = json.loads(status.read_text())
        if not initial is not None:
            raise ValueError("Continuation identity or prefix changed")
        require_acknowledged(
            initial, chain, value["execution_log_head"], value["current_account_through"]
        )
    return (initial, chain)


def holdings(root):
    verify(root)
    initial, chain = stored(root)
    publication_state(root, chain)
    authority = root / "baseline-authority.json"
    if authority.exists():
        artifact(json.loads(authority.read_text())["baseline"])
    if chain:
        return sorted(chain[-1]["state"]["holdings"])
    if initial:
        return sorted(initial["state"]["holdings"])
    release = verify(root)
    return sorted(
        json.loads(
            artifact(
                release["artifacts"]["catchup_account"], synthetic=release["synthetic"]
            ).read_text()
        )["holdings"]
    )


def prefix_frames(initial, chain):
    return {
        name: initial["rows"][name] + [row for entry in chain for row in entry["rows"][name]]
        for name in paper.FRAMES
    }


def window_report(hourly, exposures, start, end, *, evidence):
    if not (start in hourly.index and end in hourly.index and (end > start)):
        raise ValueError("Continuation identity or prefix changed")
    values = hourly.loc[(hourly.index > start) & (hourly.index <= end)]
    opening = float(hourly.loc[start])
    return performance(
        paper_returns(values, start=start, end=end, initial_equity=opening),
        start=start,
        end=end,
        cost=1.0,
        evidence_class=evidence,
        exposures=exposures,
    )


def check_catchup(release, result):
    for name, current in (
        ("hourly", result.simulation.hourly_equity),
        ("daily", result.simulation.daily_returns),
    ):
        entry = release["artifacts"]["catchup_" + name]
        prior = pd.read_csv(
            artifact(entry, synthetic=release["synthetic"]),
            index_col=0,
            float_precision="round_trip",
        ).iloc[:, 0]
        prior.index = pd.to_datetime(prior.index, utc=True)
        if not np.array_equal(prior.to_numpy(), current.reindex(prior.index).to_numpy()):
            raise ValueError("Catch-up path changed")
    seam = pd.Timestamp(release["catchup_end"])
    expected = json.loads(
        artifact(
            release["artifacts"]["catchup_account"], synthetic=release["synthetic"]
        ).read_text()
    )
    if not result.checkpoints[seam.isoformat()] == expected:
        raise ValueError("Catch-up portfolio/cash/stops/risk state changed")


def forward_calendar(replay_start, activation, stop):
    delay = pd.Timedelta(hours=ENGINE_POLICY.lifecycle.execution_delay_hours)
    return [
        week
        for week in pd.date_range(
            replay_start, stop - pd.Timedelta(microseconds=1), freq="W-MON", unit="us"
        )
        if week + delay >= activation
    ]


def publication_state(root, execution_chain):
    chain = hashchain.read_chain(root / "publication.jsonl")
    intents = hashchain.read_chain(root / "book-intents.jsonl")
    marker = root / "publication-acknowledgement.json"
    authority = {}
    positions = {hashchain.ZERO: -1, **{entry["hash"]: index for index, entry in enumerate(chain)}}
    acknowledged = hashchain.ZERO
    if marker.exists():
        acknowledgement = json.loads(marker.read_text())
        acknowledged = acknowledgement["head"]
        authority = acknowledgement.get("books", {})
        if acknowledged != hashchain.ZERO and acknowledged not in {
            entry["hash"] for entry in chain
        }:
            raise ValueError("Acknowledged publication journal is missing or rolled back")
    elif chain:
        raise ValueError("Publication journal lost its acknowledgement")
    status = root / "status.json"
    if status.exists():
        head = json.loads(status.read_text()).get("publication_log_head")
        if head and head != hashchain.ZERO and head not in {entry["hash"] for entry in chain}:
            raise ValueError("Publication journal rolled back beyond published status")
        if head in positions and positions[head] > positions[acknowledged]:
            raise ValueError("Publication acknowledgement rolled back beyond published status")
    books = {}
    for key, head in authority.items():
        found = [entry for entry in chain if entry["hash"] == head]
        if len(found) != 1 or found[0]["book"]["decision_time"] != key:
            raise ValueError("An acknowledged book mapping is missing or rolled back")
        if positions[head] > positions[acknowledged]:
            raise ValueError("A staged publication cannot acquire execution authority")
        intent = [row for row in intents if row["hash"] == found[0].get("intent")]
        if len(intent) != 1 or intent[0]["book"] != found[0]["book"]:
            raise ValueError("An acknowledged publication lost its durable book intent")
        books[key] = dict(**found[0]["book"], published_at=found[0]["published_at"])
    for entry in execution_chain:
        for book in entry["books"]:
            if books.get(book["decision_time"]) != book:
                raise ValueError("Execution lost its exact acknowledged publication")
    return chain, books


def acknowledge_books(root, books, execution_chain):
    chain, existing = publication_state(root, execution_chain)
    marker = root / "publication-acknowledgement.json"
    if not marker.exists():
        atomic_json(marker, dict(head=hashchain.ZERO, books={}))
    authority = json.loads(marker.read_text()).get("books", {})
    intents = hashchain.read_chain(root / "book-intents.jsonl")
    new = []
    for book in books:
        key = book["decision_time"]
        if key in existing:
            if {k: v for k, v in existing[key].items() if k != "published_at"} != book:
                raise ValueError("Acknowledged book changed")
        else:
            intents = hashchain.append(
                root / "book-intents.jsonl", [dict(book=book)], chain=intents
            )
            # Actual publication is sampled after the complete book is durable.
            new.append(
                dict(book=book, published_at=paper.now().isoformat(), intent=intents[-1]["hash"])
            )
    chain = hashchain.append(root / "publication.jsonl", new, chain=chain)
    for entry in chain[-len(new) :] if new else []:
        authority[entry["book"]["decision_time"]] = entry["hash"]
    atomic_json(marker, dict(head=hashchain.head(chain), books=authority))
    return publication_state(root, execution_chain)


def tick(root, *, synthetic=False):
    require_runtime()
    root = private_root(root, synthetic=synthetic)
    with exclusive(root / ".engine.lock", synthetic=synthetic):
        release = verify(root, synthetic=synthetic)
        initial, chain = stored(root)
        if initial:
            authority = root / "baseline-authority.json"
            if authority.exists():
                artifact(json.loads(authority.read_text())["baseline"], synthetic=synthetic)
            elif not not chain:
                raise ValueError("An acknowledged execution journal lost its baseline authority")
        activation = pd.Timestamp(release["start"])
        replay_start = pd.Timestamp(release["replay_start"])
        catchup_end = pd.Timestamp(release["catchup_end"])
        data_root = Path(release["data_root"])
        notice_log = data_root / "notices/notices.jsonl"
        notices = delist_watch.read_notices_log(notice_log)
        stamp = paper.now()
        if not delist_watch.health_of(notices, stamp).state == "OK":
            raise ValueError("Lifecycle detector is stale")
        live_append.check_notices_binding(
            hashchain.read_chain(data_root / "forward" / APPEND_LOG), notices
        )
        store = CausalStore.open(data_root / "forward", kind="forward", verify="appendlog")
        stop = min(store.end, (stamp - pd.Timedelta(hours=2)).floor("h"))
        through = (
            pd.Timestamp(chain[-1]["through"] if chain else initial["through"]) if initial else None
        )
        if not stop > catchup_end:
            raise ValueError("Continuation identity or prefix changed")
        if not (through is None or stop >= through):
            raise ValueError("Completed boundary moved backwards")
        publication_chain, acknowledged_books = publication_state(root, chain)
        published = {key: book["published_at"] for key, book in acknowledged_books.items()}
        weeks = forward_calendar(replay_start, activation, stop)
        pending = [w.isoformat() for w in weeks if w.isoformat() not in published]
        times = {**published, **dict.fromkeys(pending, stamp.isoformat())}
        worker = WorkerSpec(
            ROOT / ".venv/bin/python",
            Path(release["sdk_parent"]),
            "bwrap",
            cpus=(18,),
            configuration=json.loads(
                artifact(
                    release["artifacts"]["configuration"], synthetic=release["synthetic"]
                ).read_text()
            ),
            sdk_package="t12sdk",
        )
        deadline = time.monotonic() + ENGINE_POLICY.paper.tick_timeout_minutes * 60

        def bounded():
            if time.monotonic() >= deadline:
                raise RuntimeError("Continuation replay exceeded its cycle deadline")

        with cancellation(bounded):
            result = run_coupled(
                artifact(release["artifacts"]["strategy"], synthetic=release["synthetic"]),
                store,
                start=replay_start,
                end=stop,
                worker=worker,
                cost_multiplier=1.0,
                training_start=pd.Timestamp(release["training_start"]),
                warmup_start=pd.Timestamp(release["warmup_start"]),
                horizon_days=worker.configuration.get("training", {}).get(
                    "horizon_days", release["outcome_horizon_days"]
                ),
                refit_weeks=worker.configuration.get("training", {}).get("refit_weeks", 13),
                on_up=paper.confined,
                config=EngineConfig.from_policy(ENGINE_POLICY),
                publication_times=times,
                checkpoint_times=[
                    catchup_end,
                    activation,
                    *([pd.Timestamp(initial["through"])] if initial else []),
                    *[pd.Timestamp(entry["through"]) for entry in chain],
                ],
                failure_root=root / "unobserved-failures",
            )
        if not all(w.status == "valid" for w in result.stream.weeks):
            raise ValueError("Strategy decision failed")
        for week in result.stream.weeks:
            if week.decision_time in weeks:
                key = week.decision_time.isoformat()
                if not (key in times and week.execution_time == pd.Timestamp(times[key]).ceil("h")):
                    raise ValueError("Forward decision lacks actual publication mapping")
                if key not in published:
                    if not execution_time(week, EngineConfig.from_policy(ENGINE_POLICY)) > stop:
                        raise ValueError("Unpublished book executed in completed history")
        check_catchup(release, result)
        for committed in ([initial] if initial else []) + chain:
            if result.checkpoints[committed["through"]] != committed["state"]:
                raise ValueError("Committed cash, holdings, stops or governor state changed")
        current = paper.rows(result)
        state = result.simulation.final_state.to_json()
        equity = float(result.simulation.hourly_equity.iloc[-1])
        if initial is None:
            if not stop < activation:
                raise ValueError("First baseline must be recorded before forward activation")
            initial = dict(
                schema="top40-v12-continuity-baseline-v1",
                evidence_class="unscored_historical_replay",
                through=stop.isoformat(),
                replay_start=replay_start.isoformat(),
                state=state,
                equity=equity,
                rows=current,
                catchup_checkpoint=result.checkpoints[catchup_end.isoformat()],
                data=store.id,
                release_sha256=file_entry(root / "release.json")["sha256"],
            )
            atomic_json(root / "replay-baseline.json", initial)
            (root / "replay-baseline.json").chmod(256)
            through = stop
        if not initial["release_sha256"] == file_entry(root / "release.json")["sha256"]:
            raise ValueError("Continuation identity or prefix changed")
        previous = prefix_frames(initial, chain)
        delta = paper.extend(previous, current)
        if not (root / "baseline-authority.json").exists():
            if not initial["catchup_checkpoint"] == result.checkpoints[catchup_end.isoformat()]:
                raise ValueError("Continuation identity or prefix changed")
            atomic_json(
                root / "baseline-authority.json",
                dict(baseline=file_entry(root / "replay-baseline.json")),
            )
        marker = root / "execution-acknowledgement.json"
        if not marker.exists():
            if not not chain:
                raise ValueError("Continuation identity or prefix changed")
            atomic_json(marker, dict(head=hashchain.ZERO, through=initial["through"]))
        books = []
        for week in result.stream.weeks:
            key = week.decision_time.isoformat()
            if week.decision_time not in weeks:
                continue
            positions = [dataclasses.asdict(p) for p in week.book.positions]
            if key in published:
                original = acknowledged_books[key]
                if not original["positions"] == positions:
                    raise ValueError("Published forward book changed")
            if key not in paper.publications(chain):
                books.append(dict(decision_time=key, positions=positions))
        if books:
            new_keys = {
                book["decision_time"] for book in books if book["decision_time"] not in published
            }
            publication_chain, acknowledged_books = acknowledge_books(root, books, chain)
            books = [acknowledged_books[book["decision_time"]] for book in books]
            if any(
                book["decision_time"] in new_keys
                and pd.Timestamp(book["published_at"]).ceil("h") <= stop
                for book in books
            ):
                raise ValueError("New publication would rewrite a completed hour")
        if stop > through or books:
            payload = strict_json(
                dict(
                    at=paper.now().isoformat(),
                    through=stop.isoformat(),
                    evidence_class="continuous_execution_journal",
                    rows=delta,
                    books=books,
                    state=state,
                    equity=equity,
                    data=store.id,
                    release_sha256=file_entry(root / "release.json")["sha256"],
                )
            )
            chain = hashchain.append(root / "execution.jsonl", [payload], chain=chain)
            atomic_json(marker, dict(head=hashchain.head(chain), through=stop.isoformat()))
        sim = result.simulation
        bridge_end = min(stop, activation)
        bridge = window_report(
            sim.hourly_equity,
            sim.exposures,
            catchup_end,
            bridge_end,
            evidence="retrospective_out_of_sample",
        )
        bridge["scope"] = "unscored_continuity_bridge"
        atomic_json(root / "bridge-performance.json", bridge)
        if stop >= activation:
            seam = dict(
                time=activation.isoformat(),
                state=result.checkpoints[activation.isoformat()],
                equity=float(sim.hourly_equity.loc[activation]),
                release_sha256=file_entry(root / "release.json")["sha256"],
            )
            seam_path = root / "activation.json"
            if seam_path.exists():
                if not json.loads(seam_path.read_text()) == seam:
                    raise ValueError("Forward opening state changed")
            else:
                atomic_json(seam_path, seam)
        if stop > activation:
            report = window_report(
                sim.hourly_equity, sim.exposures, activation, stop, evidence="forward_paper"
            )
            report.update(
                initial_equity=float(sim.hourly_equity.loc[activation]), current_equity=equity
            )
            atomic_json(root / "performance.json", report)
        status = strict_json(
            dict(
                team=release["team"],
                mode="paper_only",
                heartbeat=paper.now().isoformat(),
                state="account_halted"
                if sim.final_state.halted or sim.final_state.operational_halt
                else "running"
                if stop > activation
                else "waiting_for_first_completed_paper_hour",
                evidence_class="forward_paper",
                cost_scenario=1.0,
                source=release["source"],
                activation_time=activation.isoformat(),
                replay_start=replay_start.isoformat(),
                period=dict(
                    start=activation.isoformat(),
                    end=max(activation, stop).isoformat(),
                    end_exclusive=True,
                    timezone="UTC",
                ),
                current_account_through=stop.isoformat(),
                equity=equity,
                positions=state["holdings"],
                cash=state["cash"],
                account_state=state,
                exact_catchup_parity=True,
                complete_committed_prefix_parity=True,
                execution_log_head=hashchain.head(chain),
                publication_log_head=hashchain.head(publication_chain),
                weekly_forward_books=len(paper.publications(chain)),
                data_through=store.end.isoformat(),
                account_reset=False,
            )
        )
        atomic_json(root / "status.json", status)
        return status


def serve(root):
    require_runtime()
    root = private_root(root)
    release = verify(root)
    operation = json.loads(artifact(file_entry(root / "operation-authority.json")).read_text())
    if (
        operation.get("action") != "activate_v12_paper"
        or operation.get("release_sha256") != file_entry(root / "release.json")["sha256"]
        or operation.get("user_authorized") is not True
        or operation.get("mode") != "paper_only"
        or not operation.get("user_words")
    ):
        raise PermissionError(
            "continuous operation requires explicit paper-only activation authority"
        )
    with exclusive(root / ".service.lock"):
        while True:
            try:
                release = verify(root)
                paper_data.update(
                    root=release["data_root"],
                    held=holdings(root),
                    log=lambda value: print(value, flush=True),
                )
                print(json.dumps(tick(root), sort_keys=True), flush=True)
                (root / "error.json").unlink(missing_ok=True)
            except Exception as error:
                failure = dict(
                    at=paper.now().isoformat(),
                    error=type(error).__name__,
                    detail=str(error)[:1500],
                    state="blocked_retrying",
                    mode="paper_only",
                )
                atomic_json(root / "error.json", failure)
                print(json.dumps(failure), flush=True)
            time.sleep(300)
