"""V10 frozen-batch preparation and synthetic replay on the inherited causal engine."""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest, snapshot_bundle
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.metrics import cagr, sharpe
from crypto_trade.tournament.v9.platform import validate_configuration
from crypto_trade.tournament.v9.qualification import Scenario
from crypto_trade.tournament.v9.source_review import review
from crypto_trade.tournament.v9.store import OI_ARRAYS, CausalStore, read_forward_manifest

from .budgets import ResearchLedger
from .export import verify_kit
from .paths import private_root
from .plan import sha256
from .policy import ENGINE_POLICY, ROOT, require_runtime
from .qualification import qualify_outer
from .release import artifact, implementation_identity


def retain_outer_failure(function):
    @functools.wraps(function)
    def retained(self, team, number, **kwargs):
        if (
            team not in ENGINE_POLICY.teams
            or type(number) is not int
            or not 1 <= number <= self.release.limits.rounds
        ):
            raise ValueError("explicit V10 team and round required")
        try:
            return function(self, team, number, **kwargs)
        except BaseException as error:
            attempt = self._path("outer-attempts", f"{team}-round-{number}.json")
            target = self._path("outer-results", f"{team}-round-{number}.json")
            if attempt.is_file() and not target.exists():
                original = json.loads(attempt.read_text())
                result = dict(
                    schema="top40-v10-outer-failure-v1",
                    team=team,
                    round=number,
                    batch=original["batch"],
                    candidate=original["candidate"],
                    status="organizer_incident",
                    error_type=type(error).__name__,
                    classification="synthetic" if self.release.synthetic else "actual_executed",
                    readiness_evidence=False,
                    attempt=file_entry(attempt),
                )
                result["result_identity"] = digest(result)
                atomic_json(target, result)
            raise

    return retained


def file_entry(path):
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


class OrganizerService:
    """Production construction requires current composed-runtime qualification.

    Synthetic replays exercise the real causal engine but cannot open production observations,
    spawn research agents, issue model requests, or produce native readiness receipts.
    """

    def __init__(self, release, *, store, worker, evidence_root=None, organizer_canary=False):
        require_runtime()
        release.verify()
        if store.id != release.plan.data_sha256:
            raise ValueError("store generation differs from the frozen V10 plan")
        if worker.cpus != (18,) or worker.configuration or worker.sdk_package != "t10sdk":
            raise ValueError("an unconfigured CPU-18 worker is required")
        if worker.python != ROOT / ".venv/bin/python":
            raise ValueError("worker must use this worktree's separate locked interpreter")
        if not release.synthetic:
            from .readiness import require_ready

            if worker.sandbox != "bwrap":
                raise BudgetExceeded("native V10 evaluations require OS-confined workers")
            if evidence_root is None:
                raise BudgetExceeded("native V10 service requires current qualification evidence")
            require_ready(release, evidence_root)
        self.release, self.store, self.worker = release, store, worker
        self.root = release.root
        if (
            store.root
            != artifact(release.artifacts["generation"], synthetic=release.synthetic).parent
        ):
            raise ValueError("store root differs from the prepared generation")
        if (
            worker.sdk_parent
            != artifact(release.artifacts["kit"], synthetic=release.synthetic).parent
        ):
            raise ValueError("worker SDK differs from the prepared kit")
        verify_kit(worker.sdk_parent, expected_policy=release.policy, synthetic=release.synthetic)
        self.ledger = ResearchLedger(
            self.root,
            limits=release.limits,
            synthetic=release.synthetic,
            binding=dict(release=release.identity, implementation=release.implementation),
            organizer_canary=organizer_canary,
        )

    def _current(self):
        self.release.verify()
        verify_kit(
            self.worker.sdk_parent,
            expected_policy=self.release.policy,
            synthetic=self.release.synthetic,
        )
        if implementation_identity() != self.release.implementation:
            raise ValueError("V10 implementation changed")

    def _path(self, *parts):
        return private_root(self.root.joinpath(*parts), synthetic=self.release.synthetic)

    def for_round(self, number, *, checkpoint=0):
        from .inner import RoundService

        return RoundService(self, number, checkpoint=checkpoint)

    def _candidate_path(self, team, number, checkpoint=None):
        if checkpoint is None:
            checkpoint = self.ledger.selection_version(team, number) if number == 2 else 0
        if checkpoint not in (0, 1) or checkpoint and number != 2:
            raise ValueError("invalid candidate checkpoint")
        name = f"round-{number}" + ("-selection-1" if checkpoint else "") + ".json"
        return self._path("candidates", team, name)

    def retain_candidate(
        self, team, number, source, configuration, result_sha256, *, checkpoint=None
    ):
        """Bind a completed inner ticket to immutable source/configuration before outer data."""
        self._current()
        sha256(result_sha256)
        validate_configuration(configuration)
        if (
            configuration.get("training", {}).get(
                "horizon_days", self.release.plan.outcome_horizon_days
            )
            != self.release.plan.outcome_horizon_days
        ):
            raise ValueError("candidate label horizon differs from the frozen gap contract")
        if review(
            source.read_text(),
            asset_names=frozenset(
                self.store.exposed_symbols(
                    self.release.plan.inner.bounds[0] - pd.Timedelta(hours=1)
                )
            ),
            sdk_package="t10sdk",
        ):
            raise ValueError("candidate source failed the inherited causal source review")
        bundle, snapshot = snapshot_bundle(source, self._path("bundles"), configuration)
        source_sha = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        identity = self._identity(team, source_sha, configuration)
        frozen = self.ledger.frozen_main(team, number)
        if frozen is not None and (
            frozen["identity"] != identity or frozen["result_sha256"] != result_sha256
        ):
            raise ValueError("candidate differs from the durable main freeze")
        target = self._candidate_path(team, number, checkpoint)
        if target.exists():
            previous = self._candidate(team, number, checkpoint=checkpoint)
            if previous["identity"] != identity or previous["inner_result_sha256"] != result_sha256:
                raise ValueError("candidate freeze cannot be rewritten")
            return previous
        if frozen is None:
            with self.ledger.transaction() as db:
                done = db.execute(
                    "SELECT * FROM tickets WHERE team=? AND round=? AND identity=? "
                    "AND status IN ('complete','cached')",
                    (team, number, identity),
                ).fetchone()
            ticket = (
                dict(done)
                if done is not None
                else self.ledger.begin_configuration(team, number, identity, "main")
            )
            if ticket["status"] == "begun":
                self.ledger.finish_configuration(
                    team, number, identity, status="complete", result_sha256=result_sha256
                )
            elif ticket["result_sha256"] != result_sha256:
                raise ValueError("retained inner result changed")
            if ticket["kind"] not in ("main", "baseline"):
                raise ValueError("a diagnostic cannot become the main candidate")
            self.ledger.freeze_main(team, number, identity)
        body = dict(
            team=team,
            round=number,
            identity=identity,
            bundle=bundle,
            source_sha256=source_sha,
            configuration=configuration,
            inner_result_sha256=result_sha256,
            release=self.release.identity,
        )
        if target.exists():
            if target.is_symlink() or json.loads(target.read_text()) != body:
                raise ValueError("candidate freeze cannot be rewritten")
        else:
            atomic_json(target, body)
        return body

    def _identity(self, team, source_sha, configuration):
        return digest(
            dict(
                source=source_sha,
                configuration=configuration,
                team=team,
                plan=self.release.plan.identity,
                policy=self.release.policy,
                implementation=self.release.implementation,
                release=self.release.identity,
                account="continuous_from_inner_start",
                learned_state="deterministic_replay",
                seed=ENGINE_POLICY.runtime.run_seed,
            )
        )

    def freeze_batch(self):
        self._current()
        self.ledger.freeze_research()
        target = self._path("outer-batch.json")
        previous = (
            json.loads(target.read_text()) if target.exists() and not target.is_symlink() else None
        )
        frozen_at = (
            previous["frozen_at"]
            if previous is not None
            else pd.Timestamp.now(tz="UTC").isoformat()
        )
        if not self.release.synthetic:
            self.release.plan.require_prospective_freeze(frozen_at)
        entries = [
            entry
            for entry in self.ledger.frozen_candidates()
            if entry["round"] == self.release.limits.rounds
        ]
        for entry in entries:
            candidate = self._candidate(entry["team"], entry["round"])
            if (
                candidate["identity"] != entry["identity"]
                or candidate["inner_result_sha256"] != entry["result_sha256"]
            ):
                raise ValueError("candidate receipt differs from the durable main freeze")
            if not self.release.synthetic:
                service = self.for_round(
                    entry["round"],
                    checkpoint=self.ledger.selection_version(entry["team"], entry["round"]),
                )
                receipt = service.root / "frozen" / entry["team"] / "checks.json"
                if not receipt.exists():
                    raise BudgetExceeded("frozen checks must finish before outer selection")
                checks = service.freeze_and_check(entry["team"], entry["identity"])
                entry.update(
                    inner_checks=file_entry(receipt),
                    eligible_for_outer=checks["eligible_for_outer"],
                )
        body = dict(
            schema="top40-v10-outer-batch-v1",
            release=self.release.identity,
            entries=entries,
            candidates=len(entries),
            frozen_at=frozen_at,
        )
        body["identity"] = digest(body)
        if target.exists():
            if target.is_symlink() or json.loads(target.read_text()) != body:
                raise ValueError("the outer candidate batch is immutable")
        else:
            atomic_json(target, body)
        return body

    def _candidate(self, team, number, *, checkpoint=None):
        path = self._candidate_path(team, number, checkpoint)
        if path.resolve() != path.absolute():
            raise ValueError("candidate aliases are forbidden")
        value = json.loads(path.read_text())
        if (
            value["release"] != self.release.identity
            or value["team"] != team
            or value["round"] != number
            or value["identity"]
            != self._identity(team, value["source_sha256"], value["configuration"])
            or value["bundle"]
            != digest(dict(source=value["source_sha256"], configuration=value["configuration"]))
        ):
            raise ValueError("frozen candidate source/configuration binding changed")
        return value

    def _outer_store(self, forward_root):
        if forward_root is None:
            if self.release.synthetic:
                return self.store
            raise BudgetExceeded("outer execution requires a verified V10 forward store")
        end = self.release.plan.outer[-1].bounds[1]
        if not self.release.synthetic and pd.Timestamp.now(tz="UTC") < end:
            raise BudgetExceeded("the complete prospective outer interval has not elapsed")
        root = private_root(forward_root, synthetic=self.release.synthetic)
        manifest, identity = read_forward_manifest(root)
        # Check the final boundary before opening any forward arrays or table observations.
        if pd.Timestamp(manifest["end"]) > self.release.plan.final.bounds[0]:
            raise ValueError("forward input opens reserved final observations")
        if manifest["base"] != self.store.id:
            raise ValueError("forward input is not descended from the frozen research base")
        if (
            pd.Timestamp(manifest["start"]) > self.release.plan.inner.bounds[0]
            or pd.Timestamp(manifest["end"]) < end
            or pd.Timestamp(manifest["funding_end"]) < end
            or manifest["membership_through"] is None
            or pd.Timestamp(manifest["membership_through"]) < end - pd.Timedelta(weeks=1)
        ):
            raise BudgetExceeded("forward input does not cover the continuous account path")
        store = CausalStore.open(root, kind="forward", verify=True, expected_id=identity)
        if not self.release.synthetic and any(
            not np.isnan(store.raw_array(name)).all() for name in OI_ARRAYS
        ):
            raise ValueError("forward input changes V10's disclosed open interest scope")
        return store

    @retain_outer_failure
    def evaluate_outer(self, team, number, *, forward_root=None):
        self._current()
        batch = self.freeze_batch()
        if not any(
            entry["team"] == team and entry["round"] == number for entry in batch["entries"]
        ):
            raise ValueError("candidate is outside the original frozen outer batch")
        candidate = self._candidate(team, number)
        source = self._path("bundles", candidate["bundle"], "strategy.py")
        if (
            source.resolve() != source.absolute()
            or hashlib.sha256(source.read_bytes()).hexdigest() != candidate["source_sha256"]
        ):
            raise ValueError("frozen source changed")
        target = self._path("outer-results", f"{team}-round-{number}.json")
        if target.exists():
            if target.is_symlink():
                raise ValueError("outer result aliases are forbidden")
            cached = json.loads(target.read_text())
            if (
                cached["batch"] != batch["identity"]
                or cached["candidate"] != candidate["identity"]
                or cached.get("result_identity")
                != digest({k: v for k, v in cached.items() if k != "result_identity"})
            ):
                raise ValueError("cached outer result identity changed")
            for entries in cached.get("paths", {}).values():
                for entry in entries.values():
                    artifact(entry, synthetic=self.release.synthetic)
            artifact(cached["attempt"], synthetic=self.release.synthetic)
            if cached["status"] == "organizer_incident":
                raise BudgetExceeded("an unresolved outer attempt requires explicit repair")
            artifact(cached["data"], synthetic=self.release.synthetic)
            if forward_root is not None and cached.get("outer_observations_opened", True):
                data = json.loads(
                    artifact(cached["data"], synthetic=self.release.synthetic).read_text()
                )
                if (
                    str(private_root(forward_root, synthetic=self.release.synthetic))
                    != data["root"]
                ):
                    raise ValueError("cached outer result used a different data root")
            return cached
        attempt = self._path("outer-attempts", f"{team}-round-{number}.json")
        if attempt.exists():
            raise BudgetExceeded("an unresolved outer attempt cannot be restarted")
        entry = next(
            row for row in batch["entries"] if row["team"] == team and row["round"] == number
        )
        eligible = self.release.synthetic or entry["eligible_for_outer"]
        evaluation_store = self._outer_store(forward_root) if eligible else self.store
        data_path = self._path("outer-data.json")
        data = dict(
            base=self.store.id,
            evaluation=evaluation_store.id,
            root=str(evaluation_store.root),
            manifest=dict(evaluation_store.manifest),
        )
        if eligible:
            if data_path.exists():
                if data_path.is_symlink() or json.loads(data_path.read_text()) != data:
                    raise ValueError("all outer candidates require the same frozen data checkpoint")
            else:
                atomic_json(data_path, data)
        atomic_json(
            attempt,
            dict(
                schema="top40-v10-outer-attempt-v1",
                batch=batch["identity"],
                candidate=candidate["identity"],
                started_at=pd.Timestamp.now(tz="UTC").isoformat(),
            ),
        )
        if not self.release.synthetic:
            artifact(entry["inner_checks"], synthetic=False)
            if not entry["eligible_for_outer"]:
                result = dict(
                    status="ineligible",
                    failures=["inner_checks"],
                    team=team,
                    round=number,
                    source_sha256=candidate["source_sha256"],
                    batch=batch["identity"],
                    candidate=candidate["identity"],
                    paths={},
                    attempt=file_entry(attempt),
                    classification="actual_executed",
                    readiness_evidence=False,
                    outer_observations_opened=False,
                    data=file_entry(
                        artifact(self.release.artifacts["generation"], synthetic=False)
                    ),
                )
                result["result_identity"] = digest(result)
                atomic_json(target, result)
                return result
        plan, outer = self.release.plan, self.release.outer
        configuration = candidate["configuration"]
        horizon = configuration.get("training", {}).get("horizon_days", plan.outcome_horizon_days)
        if horizon != plan.outcome_horizon_days:
            raise ValueError("candidate label horizon differs from the frozen gap contract")
        worker = dataclasses.replace(self.worker, configuration=configuration)
        start, end = plan.outer[0].bounds[0], plan.outer[-1].bounds[1]
        scenarios, daily, paths = {}, {}, {}
        for cost in (1.0, 2.0):
            run = run_coupled(
                source,
                evaluation_store,
                worker=worker,
                cost_multiplier=cost,
                start=plan.inner.bounds[0],
                end=end,
                training_start=plan.training.bounds[0],
                warmup_start=plan.training.bounds[0] - pd.Timedelta(weeks=52),
                horizon_days=horizon,
                refit_weeks=configuration.get("training", {}).get("refit_weeks", 13),
                config=EngineConfig.from_policy(ENGINE_POLICY),
                checkpoint_times=[start, *(block.bounds[1] for block in plan.outer)],
                failure_root=self._path("integrity-failures"),
            )
            # Replay inner, embargo and all outer blocks without account or learned-state resets.
            sim = run.simulation
            directory = self._path("outer-paths", f"{team}-round-{number}")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            hourly_path, daily_path = (
                directory / f"hourly-{cost}.csv",
                directory / f"daily-{cost}.csv",
            )
            sim.hourly_equity.to_csv(hourly_path)
            sim.daily_returns.to_csv(daily_path)
            checkpoints = directory / f"checkpoints-{cost}.json"
            atomic_json(checkpoints, run.checkpoints)
            paths[str(cost)] = {
                name: dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                for name, path in (
                    ("hourly", hourly_path),
                    ("daily", daily_path),
                    ("checkpoints", checkpoints),
                )
            }
            daily[cost] = sim.daily_returns.loc[
                (sim.daily_returns.index >= start) & (sim.daily_returns.index < end)
            ]
            fills = sim.fills.loc[(sim.fills.time >= start) & (sim.fills.time < end)]
            reference = sim.hourly_equity.reindex(
                pd.DatetimeIndex(fills.time).floor("h")
            ).to_numpy()
            if not np.isfinite(reference).all() or (reference <= 0).any():
                raise ValueError("missing positive start-equity reference for outer fills")
            per_year = 365 / (end - start).days
            values = daily[cost]
            scenarios[cost] = Scenario(
                float(np.expm1(np.log1p(values).sum())),
                cagr(values),
                run.measurements.drawdown,
                0.5 * float(np.sum(fills.notional.to_numpy() / reference)) * per_year,
                float(np.sum(fills.cost.to_numpy() / reference)) * per_year,
                sharpe(values),
                run.measurements.worst_quarter,
                run.measurements.halted,
                run.measurements.invalid_weeks,
            )
        result = qualify_outer(
            plan,
            outer,
            team=team,
            source_sha256=candidate["source_sha256"],
            scenarios=scenarios,
            daily=daily,
            candidates=batch["candidates"],
            integrity_ok=True,
            provenance_ok=True,
        )
        result.update(
            batch=batch["identity"],
            candidate=candidate["identity"],
            round=number,
            classification="synthetic" if self.release.synthetic else "actual_executed",
            readiness_evidence=False,
            paths=paths,
            attempt=file_entry(attempt),
            data=file_entry(data_path),
        )
        result["result_identity"] = digest(result)
        atomic_json(target, result)
        return result
