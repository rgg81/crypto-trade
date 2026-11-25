"""V12 frozen-batch preparation and synthetic replay on the inherited causal engine."""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
from pathlib import Path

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

from .budgets import ResearchLedger
from .export import verify_kit
from .paths import exclusive, private_root
from .plan import sha256
from .policy import ENGINE_POLICY, ROOT, require_runtime
from .qualification import qualify_outer
from .release import artifact, implementation_identity
from .reporting import performance


def retain_outer_failure(function):
    @functools.wraps(function)
    def retained(self, team, number, **kwargs):
        if (
            team not in ENGINE_POLICY.teams
            or type(number) is not int
            or not 1 <= number <= self.release.limits.rounds
        ):
            raise ValueError("explicit V12 team and round required")
        try:
            return function(self, team, number, **kwargs)
        except BaseException as error:
            attempt = self._path("outer-attempts", f"{team}-round-{number}.json")
            target = self._path("outer-results", f"{team}-round-{number}.json")
            if attempt.is_file() and not target.exists():
                original = json.loads(attempt.read_text())
                result = dict(
                    schema="top40-v12-outer-failure-v1",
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


def candidate_identity(release, team, source_sha, configuration):
    return digest(
        dict(
            source=source_sha,
            configuration=configuration,
            team=team,
            plan=release.plan.identity,
            policy=release.policy,
            implementation=release.implementation,
            release=release.identity,
            account="continuous_from_inner_start",
            learned_state="deterministic_replay",
            seed=ENGINE_POLICY.runtime.run_seed,
        )
    )


def catchup_decision(scenarios):
    failures = []
    policy = ENGINE_POLICY.evidence
    for cost, scenario in scenarios.items():
        for name, failed in (
            ("account_halt", scenario.halted),
            ("invalid_weeks", scenario.invalid_weeks),
            ("drawdown", scenario.drawdown >= policy.governor_drawdown),
            ("annual_turnover", scenario.turnover > policy.annual_turnover),
            (
                "annual_fill_cost",
                scenario.cost_drag
                > (policy.annual_fill_cost_1x if cost == 1.0 else policy.annual_fill_cost_2x),
            ),
        ):
            if failed:
                failures.append(f"{cost}x:{name}")
    status = (
        "removed"
        if failures
        else "promotion_paused"
        if any(s.growth < 0 for s in scenarios.values())
        else "eligible_for_paper_selection"
    )
    return dict(status=status, failures=failures)


class OrganizerService:
    """Production construction requires current composed-runtime qualification.

    Synthetic replays exercise the real causal engine but cannot open production observations,
    spawn research agents, issue model requests, or produce native readiness receipts.
    """

    def __init__(
        self,
        release,
        *,
        store,
        worker,
        evidence_root=None,
        organizer_canary=False,
        admission_teams=None,
    ):
        require_runtime()
        release.verify()
        if store.id != release.plan.data_sha256:
            raise ValueError("store generation differs from the frozen V12 plan")
        if worker.cpus != (18,) or worker.configuration or worker.sdk_package != "t12sdk":
            raise ValueError("an unconfigured CPU-18 worker is required")
        if worker.python != ROOT / ".venv/bin/python":
            raise ValueError("worker must use this worktree's separate locked interpreter")
        if not release.synthetic:
            from .readiness import require_ready

            if worker.sandbox != "bwrap":
                raise BudgetExceeded("native V12 evaluations require OS-confined workers")
            if evidence_root is None:
                raise BudgetExceeded("native V12 service requires current qualification evidence")
            require_ready(release, evidence_root, teams=admission_teams)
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
            raise ValueError("V12 implementation changed")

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
        self.release.plan.configuration_horizon(configuration)
        if review(
            source.read_text(),
            asset_names=frozenset(
                self.store.exposed_symbols(
                    self.release.plan.inner.bounds[0] - pd.Timedelta(hours=1)
                )
            ),
            sdk_package="t12sdk",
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
        return candidate_identity(self.release, team, source_sha, configuration)

    def freeze_batch(self):
        self._current()
        self.release.roster.require_complete()
        self.ledger.freeze_research()
        target = self._path("outer-batch.json")
        if target.exists():
            body = json.loads(
                artifact(file_entry(target), synthetic=self.release.synthetic).read_text()
            )
            if body["identity"] != digest({k: v for k, v in body.items() if k != "identity"}):
                raise ValueError("frozen field changed")
            if body["release"] != self.release.identity:
                raise ValueError("frozen field belongs to another release")
            return body
        retained = {}
        for entry in self.ledger.frozen_candidates():
            team, number, identity = entry["team"], entry["round"], entry["identity"]
            candidate = self._candidate(team, number)
            if candidate["identity"] != identity or (
                candidate["inner_result_sha256"] != entry["result_sha256"]
            ):
                raise ValueError("candidate differs from the durable source freeze")
            service = self.for_round(number)
            receipt = service.root / "frozen" / team / identity / "checks.json"
            if not receipt.exists():
                raise BudgetExceeded("qualification must finish before opening holdout")
            checks = service.freeze_and_check(team, identity)
            if not checks["eligible_for_outer"]:
                continue
            main = service.result(team, identity)
            key = (
                -main["qualification"]["score"],
                main["qualification"]["drawdown"],
                number,
                candidate["source_sha256"],
            )
            row = dict(**entry, inner_checks=file_entry(receipt), eligible_for_outer=True)
            if team not in retained or key < retained[team][0]:
                retained[team] = key, row
        entries = [
            retained[team][1]
            if team in retained
            else dict(
                team=team,
                round=self.release.limits.rounds,
                identity=None,
                eligible_for_outer=False,
                failures=["no_qualified_candidate"],
            )
            for team in self.ledger.teams
        ]
        body = dict(
            schema="top40-v12-historical-field-v1",
            release=self.release.identity,
            entries=entries,
            candidates=8,
            frozen_at=pd.Timestamp.now(tz="UTC").isoformat(),
            selection_evidence="development_only",
            cross_edition_independent=False,
        )
        body["identity"] = digest(body)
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

    def _require_opening(self, phase, batch):
        if self.release.synthetic:
            return
        path = self._path(phase + "-authorization.json")
        proof = json.loads(artifact(file_entry(path), synthetic=False).read_text())
        request = proof["request"]
        if (
            proof.get("identity") != digest({k: v for k, v in proof.items() if k != "identity"})
            or proof.get("batch") != batch["identity"]
            or request.get("batch") != batch["identity"]
            or request.get("release") != self.release.identity
            or request.get("action") != "open_v12_" + phase
            or request.get("user_authorized") is not True
            or not request.get("user_words")
        ):
            raise PermissionError("sealed performance opening requires its exact authorization")
        artifact(proof["original"], synthetic=False)

    def _entry(self, team, number):
        batch = self.freeze_batch()
        rows = [row for row in batch["entries"] if row["team"] == team and row["round"] == number]
        if len(rows) != 1:
            raise ValueError("only the development-selected candidate can enter sealed evaluation")
        return batch, rows[0]

    def _cached(self, path, *, batch, candidate):
        if not path.exists():
            return None
        value = json.loads(artifact(file_entry(path), synthetic=self.release.synthetic).read_text())
        if (
            value.get("batch") != batch["identity"]
            or value.get("candidate") != candidate
            or value.get("result_identity")
            != digest({k: v for k, v in value.items() if k != "result_identity"})
        ):
            raise ValueError("cached evaluation binding changed")
        if value["status"] == "organizer_incident":
            from .recovery import permit_publication_replay

            if permit_publication_replay(self, path, Path(value["attempt"]["path"])):
                return None
            raise BudgetExceeded("an unresolved evaluation requires explicit reconciliation")
        for paths in value.get("paths", {}).values():
            for entry in paths.values():
                artifact(entry, synthetic=self.release.synthetic)
        for entry in value.get("references", {}).values():
            artifact(entry, synthetic=self.release.synthetic)
        if value.get("attempt"):
            artifact(value["attempt"], synthetic=self.release.synthetic)
        return value

    def _replay(self, candidate, *, phase, start, end):
        configuration = candidate["configuration"]
        horizon = self.release.plan.configuration_horizon(configuration)
        source = self._path("bundles", candidate["bundle"], "strategy.py")
        artifact(
            dict(path=str(source), sha256=candidate["source_sha256"]),
            synthetic=self.release.synthetic,
        )
        worker = dataclasses.replace(self.worker, configuration=configuration)
        plan = self.release.plan
        scenarios, daily, paths = {}, {}, {}
        for cost in (1.0, 2.0):
            run = run_coupled(
                source,
                self.store,
                worker=worker,
                cost_multiplier=cost,
                start=plan.inner.bounds[0],
                end=end,
                training_start=plan.training.bounds[0],
                warmup_start=plan.warmup_start,
                horizon_days=horizon,
                refit_weeks=configuration.get("training", {}).get("refit_weeks", 13),
                config=EngineConfig.from_policy(ENGINE_POLICY),
                checkpoint_times=[plan.holdout.bounds[0], plan.holdout.bounds[1], start, end],
                failure_root=self._path("integrity-failures"),
            )
            sim = run.simulation
            directory = self._path(phase + "-paths", candidate["identity"])
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            files = {
                "hourly": directory / f"hourly-{cost}.csv",
                "daily": directory / f"daily-{cost}.csv",
                "checkpoints": directory / f"checkpoints-{cost}.json",
                "account": directory / f"account-{cost}.json",
            }
            from .recovery import publish_exact

            publish_exact(files["hourly"], sim.hourly_equity.to_csv)
            publish_exact(files["daily"], sim.daily_returns.to_csv)
            publish_exact(files["checkpoints"], lambda path: atomic_json(path, run.checkpoints))
            publish_exact(
                files["account"], lambda path: atomic_json(path, sim.final_state.to_json())
            )
            from .benchmarks import btc_returns

            report_path = directory / f"report-{cost}.json"
            report = performance(
                sim.daily_returns,
                start=start,
                end=end,
                cost=cost,
                evidence_class="retrospective_out_of_sample",
                exposures=sim.exposures,
                btc=btc_returns(self.store, start, end),
            )
            publish_exact(report_path, lambda path: atomic_json(path, report))
            files["report"] = report_path
            paths[str(cost)] = {key: file_entry(path) for key, path in files.items()}
            values = sim.daily_returns.loc[
                (sim.daily_returns.index >= start) & (sim.daily_returns.index < end)
            ]
            daily[cost] = values
            fills = sim.fills.loc[(sim.fills.time >= start) & (sim.fills.time < end)]
            reference = sim.hourly_equity.reindex(
                pd.DatetimeIndex(fills.time).floor("h")
            ).to_numpy()
            if not np.isfinite(reference).all() or (reference <= 0).any():
                raise ValueError("missing positive opening equity for evaluation fills")
            per_year = 365 / (end - start).days
            block_growth = [
                float(np.expm1(np.log1p(values.iloc[n : n + 91]).sum()))
                for n in range(0, len(values), 91)
            ]
            scenarios[cost] = Scenario(
                float(np.expm1(np.log1p(values).sum())),
                cagr(values),
                run.measurements.drawdown,
                0.5 * float(np.sum(fills.notional.to_numpy() / reference)) * per_year,
                float(np.sum(fills.cost.to_numpy() / reference)) * per_year,
                sharpe(values),
                min(block_growth),
                run.measurements.halted,
                run.measurements.invalid_weeks,
            )
        return scenarios, daily, paths

    @retain_outer_failure
    def evaluate_outer(self, team, number, *, forward_root=None):
        if forward_root is not None:
            raise ValueError(
                "V12 holdout uses its frozen historical generation, not a forward root"
            )
        self._current()
        with exclusive(self._path("evaluation.lock"), synthetic=self.release.synthetic):
            batch, entry = self._entry(team, number)
            self._require_opening("holdout", batch)
            target = self._path("outer-results", f"{team}-round-{number}.json")
            cached = self._cached(target, batch=batch, candidate=entry["identity"])
            if cached is not None:
                return cached
            attempt = self._path("outer-attempts", f"{team}-round-{number}.json")
            if attempt.exists():
                from .recovery import permit_publication_replay

                if not permit_publication_replay(self, target, attempt, consume=True):
                    raise BudgetExceeded(
                        "an unfinished sealed evaluation cannot be replayed silently"
                    )
            else:
                atomic_json(
                    attempt,
                    dict(
                        schema="top40-v12-holdout-attempt-v1",
                        batch=batch["identity"],
                        candidate=entry["identity"],
                        started_at=pd.Timestamp.now(tz="UTC").isoformat(),
                    ),
                )
            if not entry["eligible_for_outer"]:
                result = dict(status="ineligible", failures=entry["failures"], paths={})
            else:
                artifact(entry["inner_checks"], synthetic=self.release.synthetic)
                candidate = self._candidate(team, number)
                scenarios, daily, paths = self._replay(
                    candidate,
                    phase="holdout",
                    start=self.release.plan.holdout.bounds[0],
                    end=self.release.plan.holdout.bounds[1],
                )
                result = qualify_outer(
                    self.release.plan,
                    self.release.outer,
                    team=team,
                    source_sha256=candidate["source_sha256"],
                    scenarios=scenarios,
                    daily=daily,
                    candidates=8,
                    integrity_ok=True,
                    provenance_ok=True,
                )
                from .benchmarks import references

                result["paths"] = paths
                result["references"] = references(
                    self,
                    phase="holdout",
                    start=self.release.plan.holdout.bounds[0],
                    end=self.release.plan.holdout.bounds[1],
                )
            result.update(
                team=team,
                round=number,
                batch=batch["identity"],
                candidate=entry["identity"],
                classification="synthetic" if self.release.synthetic else "actual_executed",
                readiness_evidence=False,
                attempt=file_entry(attempt),
                period=dataclasses.asdict(self.release.plan.holdout),
                end_exclusive=True,
                cost_scenarios=[1.0, 2.0],
                evidence_class="retrospective_out_of_sample",
                cross_edition_independent=False,
            )
            result["result_identity"] = digest(result)
            atomic_json(target, result)
            return result

    def _require_complete_holdout(self, batch):
        for row in batch["entries"]:
            path = self._path("outer-results", f"{row['team']}-round-{row['round']}.json")
            result = self._cached(path, batch=batch, candidate=row["identity"])
            if result is None or result["status"] not in ("outer_selection_pass", "ineligible"):
                raise BudgetExceeded("the entire holdout field must resolve before catch-up opens")

    def evaluate_catchup(self, team, number, *, observation=None):
        self._current()
        with exclusive(self._path("evaluation.lock"), synthetic=self.release.synthetic):
            batch, entry = self._entry(team, number)
            if observation is None:
                self._require_opening("catchup", batch)
            else:
                request = json.loads(
                    artifact(observation, synthetic=self.release.synthetic).read_text()
                )
                if (
                    request.get("schema") != "top40-v12-catchup-study-authorization-v1"
                    or request.get("action") != "open_v12_catchup_study"
                    or request.get("release") != self.release.identity
                    or request.get("batch") != batch["identity"]
                    or request.get("candidate") != entry["identity"]
                    or request.get("team") != team
                    or request.get("user_selected") is not True
                    or not request.get("user_words")
                ):
                    raise PermissionError(
                        "user-selected catch-up requires its exact observation authority"
                    )
            self._require_complete_holdout(batch)
            holdout_path = self._path("outer-results", f"{team}-round-{number}.json")
            holdout = self._cached(holdout_path, batch=batch, candidate=entry["identity"])
            if holdout is None:
                raise BudgetExceeded("holdout must finish before catch-up opens")
            phase = "catchup-study" if observation else "catchup"
            target = self._path(phase + "-results", f"{team}-round-{number}.json")
            cached = self._cached(target, batch=batch, candidate=entry["identity"])
            if cached is not None:
                return cached
            if holdout["status"] != "outer_selection_pass" and observation is None:
                return dict(team=team, status="not_admitted", reason="holdout_did_not_qualify")
            attempt = self._path(phase + "-attempts", f"{team}-round-{number}.json")
            if attempt.exists():
                from .recovery import permit_publication_replay

                if not permit_publication_replay(self, target, attempt, consume=True):
                    raise BudgetExceeded("unfinished catch-up requires explicit reconciliation")
            else:
                atomic_json(
                    attempt,
                    dict(
                        batch=batch["identity"],
                        candidate=entry["identity"],
                        started_at=pd.Timestamp.now(tz="UTC").isoformat(),
                    ),
                )
            try:
                candidate = self._candidate(team, number)
                start, end = self.release.plan.catchup.bounds
                scenarios, daily, paths = self._replay(candidate, phase=phase, start=start, end=end)
                for cost in (1.0, 2.0):
                    for name in ("hourly", "daily"):
                        old = pd.read_csv(
                            holdout["paths"][str(cost)][name]["path"],
                            index_col=0,
                            float_precision="round_trip",
                        ).iloc[:, 0]
                        new = pd.read_csv(
                            paths[str(cost)][name]["path"],
                            index_col=0,
                            float_precision="round_trip",
                        ).iloc[:, 0]
                        prefix = new.reindex(old.index)
                        if not np.array_equal(old.to_numpy(), prefix.to_numpy()):
                            raise ValueError(
                                "catch-up replay changed the committed historical prefix"
                            )
                decision = catchup_decision(scenarios)
                gap_start = self.release.plan.holdout.bounds[1]
                gap_growth = {}
                for cost in (1.0, 2.0):
                    series = pd.read_csv(paths[str(cost)]["daily"]["path"], index_col=0).iloc[:, 0]
                    series.index = pd.to_datetime(series.index, utc=True)
                    gap_growth[str(cost)] = float(
                        np.expm1(
                            np.log1p(
                                series.loc[(series.index >= gap_start) & (series.index < start)]
                            ).sum()
                        )
                    )
                from .benchmarks import references

                result = dict(
                    **decision,
                    references=references(self, phase="catchup", start=start, end=end),
                    paths=paths,
                    scenarios={str(k): dataclasses.asdict(v) for k, v in scenarios.items()},
                    gap_growth=gap_growth,
                    continuous_prefix_verified=True,
                    observation_authority=observation,
                    statistical_eligibility=holdout["status"],
                )
                if observation:
                    result.update(status="user_selected_study", study_economics=decision)
            except BaseException as error:
                result = dict(
                    status="organizer_incident", error_type=type(error).__name__, paths={}
                )
                result.update(
                    batch=batch["identity"],
                    candidate=entry["identity"],
                    attempt=file_entry(attempt),
                )
                result["result_identity"] = digest(result)
                atomic_json(target, result)
                raise
            result.update(
                team=team,
                round=number,
                batch=batch["identity"],
                candidate=entry["identity"],
                source_sha256=candidate["source_sha256"],
                attempt=file_entry(attempt),
                period=dataclasses.asdict(self.release.plan.catchup),
                end_exclusive=True,
                cost_scenarios=[1.0, 2.0],
                evidence_class="retrospective_out_of_sample",
                cross_edition_independent=False,
                classification="synthetic" if self.release.synthetic else "actual_executed",
                readiness_evidence=False,
                paper_selection="user_decides",
                minimum_paper_weeks=13,
            )
            result["result_identity"] = digest(result)
            atomic_json(target, result)
            return result
