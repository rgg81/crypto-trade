"""Frozen field, atomic final release, catch-up and continuous prospective observation.

This is an organizer API. Nothing here is reachable from the participant kit. Constructing the
infrastructure does not supply authorization to open final observations or deploy a paper desk.
"""

from __future__ import annotations

import dataclasses
import fcntl
import functools
import hashlib
import json

import numpy as np
import pandas as pd

from . import metrics
from .artifacts import atomic_json, digest
from .coupled import run_coupled
from .diversity import assess
from .partitions import bind_windows
from .policy import POLICY, policy_sha256
from .qualification import Qualification, Scenario, catchup_decision, qualify, select
from .reports import joint_downside, write_report
from .store import CausalStore
from .verification import implementation_identity


def serialized(method):
    @functools.wraps(method)
    def invoke(self, *args, **kwargs):
        if method.__name__ in ("continue_frozen", "qualify_forward"):
            team = args[0] if args else kwargs["team"]
            if team not in POLICY.teams:
                raise ValueError("unknown V9 team")
            name = "continuation-" + team
        else:
            name = "field"
        path = self.root / (name + ".lock")
        with path.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            return method(self, *args, **kwargs)

    return invoke


class Tournament:
    def __init__(self, service):
        self.service = service
        self.root = service.root / "tournament"
        self.root.mkdir(exist_ok=True, mode=0o700)

    @serialized
    def freeze_field(
        self, *, families, duplicates=(), unresolved=(), calibration=None, pair_reviews=None
    ):
        path = self.root / "field.json"
        if path.exists():
            return json.loads(path.read_text())
        candidates = {}
        for team in POLICY.teams:
            receipt = self.service.root / "frozen" / (team + ".json")
            if not receipt.is_file():
                continue
            frozen = json.loads(receipt.read_text())
            if (
                not frozen["robustness_passed"]
                or frozen["implementation"] != implementation_identity()
            ):
                continue
            if not self.service.synthetic and (
                not frozen["integrity"]
                or not all(r["passed"] and r["readiness_evidence"] for r in frozen["integrity"])
            ):
                continue
            main = json.loads(
                (self.service.root / "results" / (frozen["main"] + ".json")).read_text()
            )
            candidates[team] = (frozen, Qualification(**main["qualification"]))
        if any(
            team not in families or families[team] not in dict(POLICY.taxonomy.families)
            for team in candidates
        ):
            raise ValueError("family classification must be resolved before field freeze")
        pairs = assess(self.service, candidates, calibration=calibration) if candidates else []
        reviewed_duplicates = list(duplicates)
        for pair in pairs:
            if not pair["flagged"]:
                continue
            if pair["exact_clone"]:
                reviewed_duplicates.append((pair["a"], pair["b"]))
                continue
            review = (pair_reviews or {}).get(pair["identity"])
            if (
                not review
                or review.get("decision") not in ("distinct", "duplicate")
                or not review.get("reason")
                or not review.get("review_receipt")
            ):
                raise ValueError(
                    "flagged mechanism/behavior overlap requires a resolved organizer review"
                )
            if review["decision"] == "duplicate":
                reviewed_duplicates.append((pair["a"], pair["b"]))
        selected = select(
            [q for _, q in candidates.values()],
            maximum=POLICY.scoring.finalists,
            families=families,
            duplicates=reviewed_duplicates,
            unresolved=unresolved,
        )
        entries = [
            dict(team=q.team, frozen=candidates[q.team][0], family=families[q.team])
            for q in selected
        ]
        now = pd.Timestamp.now(tz="UTC")
        next_monday = now.normalize() + pd.Timedelta(days=(7 - now.weekday()) % 7)
        if next_monday <= now:
            next_monday += pd.Timedelta(weeks=1)
        field = dict(
            frozen_at=now.isoformat(),
            prospective_start=next_monday.isoformat(),
            prospective_end=(next_monday + pd.Timedelta(weeks=52)).isoformat(),
            schema="top40-v9-frozen-field-v1",
            entries=entries,
            frozen_finalists=len(entries),
            diversity=pairs,
            pair_reviews=pair_reviews or {},
            policy=policy_sha256(),
            implementation=implementation_identity(),
            windows=self.service.windows.sha256,
            data=self.service.store.id,
            runtime=self.service.runtime_identity,
            classification="synthetic" if self.service.synthetic else "actual_executed",
        )
        field["identity"] = digest(field)
        atomic_json(path, field)
        return field

    def _check_field(self, field, *, continuation=False):
        body = {key: value for key, value in field.items() if key != "identity"}
        if digest(body) != field["identity"] or field["frozen_finalists"] != len(field["entries"]):
            raise ValueError("frozen field receipt was modified")
        if (
            field["windows"] != self.service.windows.sha256
            or field["runtime"] != self.service.runtime_identity
            or field["policy"] != policy_sha256()
            or field["implementation"] != implementation_identity()
        ):
            raise ValueError("frozen window, runtime, policy or implementation changed")
        if self.service.store.id != field["data"]:
            if (
                not continuation
                or self.service.store.kind != "forward"
                or self.service.store.manifest["base"] != field["data"]
            ):
                raise ValueError(
                    "current data is not the frozen generation "
                    "or its verified forward append lineage"
                )
            CausalStore.open(self.service.store.root, verify="appendlog")

    def _authorize(self, decision, action, identity):
        if (
            not isinstance(decision, dict)
            or decision.get("action") != action
            or decision.get("field") != identity
        ):
            raise PermissionError(
                "a separately recorded user decision for this exact frozen field is required"
            )
        if (
            not isinstance(decision.get("user_words"), str)
            or not decision["user_words"].strip()
            or not decision.get("journal_receipt")
        ):
            raise PermissionError("actual user words and their journal receipt are required")
        if not self.service.synthetic and not self.service.provenance_verified:
            raise ValueError("executed data provenance is not qualified")

    @serialized
    def evaluate_final(self, *, decision):
        field = json.loads((self.root / "field.json").read_text())
        self._check_field(field)
        self._authorize(decision, "evaluate_frozen_final", field["identity"])
        if field["implementation"] != implementation_identity():
            raise ValueError("implementation changed after field freeze")
        release = self.root / "release.json"
        if release.exists():
            return json.loads(release.read_text())
        # Opening is durable before any final performance is computed. No new source may enter.
        atomic_json(
            self.root / "final-opened.json", dict(field=field["identity"], decision=decision)
        )
        results = []
        for entry in field["entries"]:
            frozen = entry["frozen"]
            bundle = digest(
                {"source": frozen["source_sha256"], "configuration": frozen["configuration"]}
            )
            source = self.service.root / "bundles" / bundle / "strategy.py"
            if hashlib.sha256(source.read_bytes()).hexdigest() != frozen["source_sha256"]:
                raise ValueError("frozen source was modified")
            identity = self.service._identity(
                frozen["source_sha256"],
                frozen["configuration"],
                stage="holdout",
                team=entry["team"],
            )
            private = self.root / "final-private" / (entry["team"] + ".json")
            if private.exists():
                result = json.loads(private.read_text())
                if result["identity"] != identity:
                    raise ValueError("cached final identity changed")
            else:
                result = self.service._run(
                    entry["team"],
                    source,
                    frozen["configuration"],
                    identity,
                    stage="holdout",
                    frozen_finalists=field["frozen_finalists"],
                )
                atomic_json(private, result)
            results.append(result)
        candidates = [
            Qualification(**result["qualification"])
            for result in results
            if "qualification" in result
        ]
        chosen = select(
            candidates,
            maximum=POLICY.scoring.desks,
            families={entry["team"]: entry["family"] for entry in field["entries"]},
        )
        packet = dict(
            schema="top40-v9-final-release-v1",
            field=field["identity"],
            results=results,
            selected=[item.team for item in chosen],
            frozen_finalists=field["frozen_finalists"],
            mode=self.service.windows.mode,
            qualification_label="historically_screened_frozen_for_forward_observation"
            if self.service.windows.mode != "fresh_holdout"
            else "economic_qualification",
            replacements_permitted=False,
        )
        daily = {}
        for result in results:
            curve = self.service.root / "private-results" / result["identity"] / "daily_2.0.csv"
            if curve.exists():
                daily[result["qualification"]["team"]] = pd.read_csv(
                    curve, index_col=0, parse_dates=True
                ).iloc[:, 0]
        packet["joint_downside_diagnostic"] = joint_downside(daily)
        atomic_json(release, packet)
        write_report(packet, self.root / "final-release.html")
        return packet

    @serialized
    def continue_frozen(
        self, team, *, end, decision, publication_times=None, review_disposition=None
    ):
        """Replay the original continuous path, preserving risk, learned state and executions.

        Replay can be cached by the full dependency/state identity. A bare account checkpoint
        never resets an arbitrary model. Actual paper publication times must be supplied.
        """
        field = json.loads((self.root / "field.json").read_text())
        self._check_field(field, continuation=True)
        self._authorize(decision, "continue_frozen_observation", field["identity"])
        release = json.loads((self.root / "release.json").read_text())
        if team not in release["selected"]:
            raise ValueError("continuation cannot promote a replacement")
        entry = next(entry for entry in field["entries"] if entry["team"] == team)
        frozen = entry["frozen"]
        bundle = digest(
            {"source": frozen["source_sha256"], "configuration": frozen["configuration"]}
        )
        source = self.service.root / "bundles" / bundle / "strategy.py"
        if (
            hashlib.sha256(source.read_bytes()).hexdigest() != frozen["source_sha256"]
            or field["implementation"] != implementation_identity()
        ):
            raise ValueError("frozen source or executable implementation changed")
        end = pd.Timestamp(end)
        boundary = self.service.windows.edges["catchup"]
        if end <= boundary:
            raise ValueError("continuation must include catch-up or later observations")
        if end > self.service.windows.edges["end"] and publication_times is None:
            raise ValueError("prospective replay requires actual recorded publication eligibility")
        prior_path = self.root / "continuation" / (team + ".json")
        prior = json.loads(prior_path.read_text()) if prior_path.exists() else None
        if prior is not None and end < pd.Timestamp(prior["through"]):
            raise ValueError("continuation cannot rewind its committed account history")
        publication_path = self.root / "publications" / (team + ".json")
        committed = json.loads(publication_path.read_text()) if publication_path.exists() else {}
        proposed = publication_times or {}
        if any(key in proposed and proposed[key] != value for key, value in committed.items()):
            raise ValueError("a historical publication record cannot be rewritten")
        for key, value in proposed.items():
            when = pd.Timestamp(key)
            if (
                when.tzinfo is None
                or when.weekday()
                or when != when.normalize()
                or when < self.service.windows.edges["end"]
                or when >= end
            ):
                raise ValueError("publication record is outside the live decision interval")
            if (
                isinstance(value, dict)
                and set(value) == {"status", "recorded_at"}
                and value["status"] == "missed"
            ):
                published = pd.Timestamp(value["recorded_at"])
            elif isinstance(value, str):
                published = pd.Timestamp(value)
            else:
                raise ValueError("a real publication or missed-decision record is required")
            if (
                published.tzinfo is None
                or published < when
                or published < pd.Timestamp(field["frozen_at"])
            ):
                raise ValueError("publication predates its decision or source freeze")
            if published > pd.Timestamp.now(tz="UTC"):
                raise ValueError("a future timestamp cannot attest actual publication")
        publications = committed | proposed
        if prior is not None and end == pd.Timestamp(prior["through"]):
            if publications != committed:
                raise ValueError("a committed continuation cannot acquire retroactive publications")
            return prior
        if end > self.service.windows.edges["end"]:
            future = pd.date_range(
                self.service.windows.edges["end"], end - pd.Timedelta(microseconds=1), freq="W-MON"
            )
            if any(when.isoformat() not in publications for when in future):
                raise ValueError("every prospective Monday needs an actual publication record")
        atomic_json(publication_path, publications)
        reports = {}
        with bind_windows(self.service.windows):
            for cost in (1.0, 2.0):
                run = run_coupled(
                    source,
                    self.service.store,
                    start=self.service.windows.edges["holdout"],
                    end=end,
                    worker=dataclasses.replace(
                        self.service.worker, configuration=frozen["configuration"]
                    ),
                    cost_multiplier=cost,
                    training_start=self.service.windows.edges["training"],
                    warmup_start=self.service.windows.edges["warmup"],
                    publication_times=publications,
                    checkpoint_times=(field["prospective_end"],)
                    if prior is None
                    else (prior["through"], field["prospective_end"]),
                    horizon_days=frozen["configuration"].get("training", {}).get("horizon_days", 7),
                    refit_weeks=frozen["configuration"].get("training", {}).get("refit_weeks", 13),
                    failure_root=self.root / "integrity-failures",
                )
                equity = run.simulation.hourly_equity
                beginning = float(equity.loc[equity.index <= boundary].iloc[-1])
                growth = float(equity.iloc[-1] / beginning - 1)
                if prior is not None:
                    checkpoint = (
                        run.simulation.final_state.to_json()
                        if end == pd.Timestamp(prior["through"])
                        else run.checkpoints.get(pd.Timestamp(prior["through"]).isoformat())
                    )
                    if checkpoint != prior["scenarios"][str(cost)]["account"]:
                        raise ValueError(
                            "continuous replay changed a previously committed account prefix"
                        )
                disposition = catchup_decision(
                    same_source=True,
                    integrity_ok=run.measurements.invalid_weeks == 0,
                    execution_ok=True,
                    halted=run.simulation.final_state.halted
                    or run.simulation.final_state.operational_halt,
                    incremental_growth=growth,
                )
                previous = None if prior is None else prior["scenarios"][str(cost)]["decision"]
                reviewed = (
                    isinstance(review_disposition, dict)
                    and review_disposition.get("team") == team
                    and review_disposition.get("field") == field["identity"]
                    and review_disposition.get("action") == "continue_frozen_observation"
                    and review_disposition.get("independent_review_receipt")
                )
                if previous == "removed":
                    disposition = "removed"
                elif previous == "promotion_paused" and not reviewed and disposition != "removed":
                    disposition = "promotion_paused"
                data_root = self.root / "continuation-data" / team / str(cost)
                data_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                run.simulation.hourly_equity.to_csv(data_root / "hourly.csv")
                run.simulation.daily_returns.to_csv(data_root / "daily.csv")
                run.simulation.fills.to_parquet(data_root / "fills.parquet", index=False)
                fresh_end = pd.Timestamp(field["prospective_end"])
                if end >= fresh_end:
                    fresh_state = (
                        run.simulation.final_state.to_json()
                        if end == fresh_end
                        else run.checkpoints[fresh_end.isoformat()]
                    )
                    state_path = data_root / "qualification-account.json"
                    if state_path.exists() and json.loads(state_path.read_text()) != fresh_state:
                        raise ValueError("fresh-evaluation account checkpoint changed")
                    atomic_json(state_path, fresh_state)
                reports[str(cost)] = dict(
                    incremental_growth=growth,
                    account=run.simulation.final_state.to_json(),
                    decision=disposition,
                    diagnostics=run.diagnostics,
                )
        output = dict(
            schema="top40-v9-continuation-v1",
            team=team,
            field=field["identity"],
            through=str(end),
            scenarios=reports,
            ranking_unchanged=True,
            source_unchanged=True,
            annualized_catchup_trade_gate=False,
        )
        atomic_json(self.root / "continuation" / (team + ".json"), output)
        return output

    @serialized
    def qualify_forward(self, team, *, decision):
        field = json.loads((self.root / "field.json").read_text())
        self._check_field(field, continuation=True)
        self._authorize(decision, "continue_frozen_observation", field["identity"])
        release = json.loads((self.root / "release.json").read_text())
        if team not in release["selected"]:
            raise ValueError("fresh evaluation cannot promote a replacement")
        start, end = (
            pd.Timestamp(field["prospective_start"]),
            pd.Timestamp(field["prospective_end"]),
        )
        path = self.root / "continuation" / (team + ".json")
        if not path.exists() or pd.Timestamp(json.loads(path.read_text())["through"]) < end:
            return dict(
                status="pending_fresh_52_week_evidence",
                start=str(start),
                end=str(end),
                eight_week_checkpoint_is_operational=True,
            )
        continuation = json.loads(path.read_text())
        dispositions = {value["decision"] for value in continuation["scenarios"].values()}
        if dispositions & {"removed", "promotion_paused"}:
            return dict(
                status="removed" if "removed" in dispositions else "promotion_paused",
                independent_disposition_required="removed" not in dispositions,
                start=str(start),
                end=str(end),
                original_ranking_unchanged=True,
            )
        scenarios = {}
        daily_2x = None
        for cost in (1.0, 2.0):
            root = self.root / "continuation-data" / team / str(cost)
            curve = pd.read_csv(root / "hourly.csv", index_col=0, parse_dates=True).iloc[:, 0]
            daily = pd.read_csv(root / "daily.csv", index_col=0, parse_dates=True).iloc[:, 0]
            daily = daily.loc[(daily.index >= start) & (daily.index < end)]
            if len(daily) != 364:
                raise ValueError("fresh window is incomplete")
            account = json.loads((root / "qualification-account.json").read_text())
            from .engine import EngineState

            state = EngineState.from_json(account)
            fills = pd.read_parquet(root / "fills.parquet")
            fills = fills.loc[(fills.time >= start) & (fills.time < end)]
            turnover = expense = 0.0
            if not fills.empty:
                at = np.maximum(
                    curve.index.searchsorted(pd.DatetimeIndex(fills.time).floor("h"), side="right")
                    - 1,
                    0,
                )
                references = curve.to_numpy()[at]
                if (references <= 0).any():
                    raise ValueError("nonpositive fresh trading reference equity")
                annual = 365 / ((end - start) / pd.Timedelta(days=1))
                turnover = float(0.5 * np.sum(fills.notional.to_numpy() / references) * annual)
                expense = float(np.sum(fills.cost.to_numpy() / references) * annual)
            quarters = [float(np.prod(1 + daily.iloc[i : i + 91]) - 1) for i in range(0, 364, 91)]
            scenarios[cost] = Scenario(
                float(np.prod(1 + daily) - 1),
                metrics.cagr(daily),
                state.maximum_drawdown,
                turnover,
                expense,
                metrics.sharpe(daily),
                min(quarters),
                state.halted or state.operational_halt,
                int(continuation["scenarios"][str(cost)]["decision"] == "removed"),
            )
            if cost == 2.0:
                daily_2x = daily.to_numpy()
        entry = next(e for e in field["entries"] if e["team"] == team)
        result = qualify(
            team,
            entry["frozen"]["source_sha256"],
            scenarios[1.0],
            scenarios[2.0],
            stage="prospective",
            integrity_ok=all(
                v["decision"] != "removed" for v in continuation["scenarios"].values()
            ),
            provenance_ok=self.service.provenance_verified,
            daily_2x=daily_2x,
            frozen_finalists=field["frozen_finalists"],
            fresh=not self.service.synthetic,
        )
        output = dict(
            qualification=result.as_dict(),
            start=str(start),
            end=str(end),
            original_ranking_unchanged=True,
            source_unchanged=True,
        )
        atomic_json(self.root / "fresh-qualification" / (team + ".json"), output)
        return output
