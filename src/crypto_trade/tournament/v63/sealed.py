"""Development-only field freeze, authorized outer openings and complete-account catch-up."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded

from .evidence import _read, _write_once
from .qualification import evaluate_numerical, read_frame, verify_prefix, verify_report
from .release import _authority, load_release


def _selection_score(report):
    """Legacy-geography ranking key (pre-wall editions). V63 selection never calls this."""
    bounds, drawdowns = [], []
    for scenario in report["scenarios"].values():
        periods = [scenario["phases"]["development"]]
        for period in periods:
            uncertainty = period.get("uncertainty")
            if uncertainty is None:
                raise ValueError(
                    "a candidate without measured Sharpe uncertainty cannot be retained"
                )
            bounds.append(uncertainty["sharpe_lower_bound"])
            drawdowns.append(period["maximum_hourly_drawdown"])
    return min(bounds), max(drawdowns)


def freeze_field(service):
    """The original field, every failure and every round closes before outer performance."""
    service._current()
    denominator = service.design["roster"]["field_denominator"]
    if len(service.ledger.teams) != denominator:
        raise BudgetExceeded("a selected team or organizer canary cannot freeze the complete field")
    with service.ledger.transaction() as db:
        if db.execute(
            "SELECT 1 FROM diagnostic_plans WHERE status NOT IN ('complete','incomplete_budget')"
        ).fetchone():
            raise BudgetExceeded("unresolved diagnostic operations block complete-field freeze")
        if db.execute(
            "SELECT 1 FROM tickets t WHERE t.status IN ('begun','failed') AND NOT EXISTS("
            "SELECT 1 FROM budget_expirations b WHERE b.team=t.team "
            "AND b.round=t.round AND b.identity=t.identity)"
        ).fetchone():
            raise BudgetExceeded(
                "original operating faults require canonical recovery before outer opening"
            )
        closed_unknown = {
            identity
            for team in service.ledger.teams
            for identity in service.ledger._quarantined(db, team)
        }
        unresolved = [
            dict(row)
            for row in db.execute("SELECT * FROM requests WHERE status!='settled'")
            if row["id"] not in closed_unknown
        ]
        if unresolved:
            raise BudgetExceeded(
                "known and unknown provider charges must be reconciled before outer opening"
            )
        unknown_exposure = [
            dict(row)
            for row in db.execute(
                "SELECT id,team,round,reserved,used,status FROM requests WHERE status!='settled'"
            )
        ]
    service.ledger.freeze_research()
    target = "sealed/field.json"
    if (service.root / target).exists():
        existing, _ = _read(service.root, target)
        if existing["binding"] != service.context or existing.get("identity") != digest(
            {key: value for key, value in existing.items() if key != "identity"}
        ):
            raise ValueError("the original frozen field binding changed")
        return existing
    entries, attempts = [], []
    with service.ledger.transaction() as db:
        rows = [
            dict(row)
            for row in db.execute("SELECT * FROM assessments ORDER BY team,round,identity")
        ]
        frozen_mains = {
            (row["team"], row["number"], row["main"])
            for row in db.execute("SELECT team,number,main FROM rounds WHERE main IS NOT NULL")
        }
    for team in service.ledger.teams:
        eligible = []
        for row in (entry for entry in rows if entry["team"] == team):
            relative = f"assessments/{team}/{row['round']}/{row['identity']}.json"
            assessment, actual = _read(service.root, relative)
            if actual != row["sha256"] or any(
                assessment["binding"].get(key) != value for key, value in service.context.items()
            ):
                raise ValueError("original development assessment changed before field freeze")
            attempts.append(
                dict(
                    team=team,
                    round=row["round"],
                    identity=row["identity"],
                    eligible=assessment["eligible_for_outer"],
                    assessment_sha256=actual,
                )
            )
            if (
                not assessment["eligible_for_outer"]
                or (team, row["round"], row["identity"]) not in frozen_mains
            ):
                continue
            service._verify_assessment(assessment)
            numerical_path = service.numerical_report_path(team, row["identity"])
            numerical = verify_report(numerical_path, binding=assessment["binding"])
            if numerical["identity"] != assessment["main_numerical"]:
                raise ValueError("selected development account differs from its measured evidence")
            drawdown = _selection_score(numerical)[1]
            # V63 wall geography: candidates are chosen by a deterministic NON-PERFORMANCE
            # rule — the team's LAST passing round, oldest identity first inside it. Ranking
            # by visible-slice Sharpe is exactly the dev-optimization channel the law abolishes.
            eligible.append(
                (
                    (-int(row["round"]), row["identity"], drawdown),
                    dict(
                        team=team,
                        round=row["round"],
                        candidate=row["identity"],
                        binding=assessment["binding"],
                        development_report=str(numerical_path),
                        development_identity=numerical["identity"],
                        source=str(
                            numerical_path.parent / "bundles" / numerical["bundle"] / "strategy.py"
                        ),
                        score=score,
                        hourly_drawdown=drawdown,
                    ),
                )
            )
        if eligible:
            entries.append(min(eligible, key=lambda pair: pair[0])[1])
        else:
            entries.append(
                dict(
                    team=team, candidate=None, reason="no complete qualifying development candidate"
                )
            )
    value = dict(
        schema="top40-v63-frozen-field-v1",
        binding=service.context,
        frozen_at=datetime.now(UTC).isoformat(),
        original_field_denominator=denominator,
        research_rounds=service.ledger.limits.rounds,
        entries=entries,
        attempts=attempts,
        selection_evidence="adaptive_development_only",
        outer_opened=False,
        source_replacement_allowed=False,
        closed_unknown_request_exposure=unknown_exposure,
        maximum_unknown_tokens=sum(row["reserved"] for row in unknown_exposure),
        known_usage_is_lower_bound=bool(unknown_exposure),
        launch_authority=False,
    )
    value["identity"] = digest(value)
    _write_once(service.root, target, value)
    return value


def _configuration(service, entry):
    bundle = Path(entry["source"]).parent.name
    record, _ = _read(service.root, "bundles/" + bundle + ".json")
    configuration = record["configuration"]
    if digest(configuration) != entry["binding"]["configuration"]:
        raise ValueError("selected configuration changed at the sealed boundary")
    return configuration


def _publish_paper_eligibility(release, value):
    relative = f"paper-eligible/{value['team']}/{value['candidate']}.json"
    if (release.root / relative).exists():
        if _read(release.root, relative)[0] != value:
            raise ValueError("paper eligibility cannot replace the original continuous account")
    else:
        _write_once(release.root, relative, value)


def _field_diagnostics(service, field, results, phase):
    """Describe the witnessed field; these diagnostics never replace a frozen candidate."""
    start = pd.Timestamp(service.design["calendar"][phase]["start"])
    end = pd.Timestamp(service.design["calendar"][phase]["end"])
    paths, activity = {}, {}
    for result in results:
        if "report" not in result:
            continue
        entry = next(entry for entry in field["entries"] if entry["team"] == result["team"])
        report_path = Path(result["report"])
        numerical = verify_report(report_path, binding=entry["binding"])
        name = next(
            name
            for name, scenario in numerical["scenarios"].items()
            if scenario["cost_multiplier"] == 2
        )
        values = read_frame(
            report_path.parent / name, "daily_returns", index_col=0, parse_dates=True
        ).iloc[:, 0]
        values.index = pd.to_datetime(values.index, utc=True)
        values = values.loc[(values.index >= start) & (values.index < end)]
        if not values.index.equals(pd.date_range(start, end, inclusive="left", freq="D")):
            raise ValueError("field diagnostics require complete aligned opened-period returns")
        paths[result["team"]] = values
        activity[result["team"]] = dict(
            days=len(values),
            nonzero_days=int((values != 0).sum()),
            has_dispersion=bool(values.std(ddof=1) > 1e-15),
        )
    frame = pd.DataFrame(paths)
    correlations, joint = {}, {}
    for first in frame:
        for second in frame:
            if first >= second:
                continue
            key = first + "/" + second
            correlations[key] = (
                float(frame[first].corr(frame[second]))
                if activity[first]["has_dispersion"] and activity[second]["has_dispersion"]
                else None
            )
            joint[key] = float(((frame[first] < 0) & (frame[second] < 0)).mean())
    sources = {}
    for entry in field["entries"]:
        if entry["candidate"] is not None:
            sources.setdefault(entry["binding"]["source"], []).append(entry["team"])
    return dict(
        period=service.design["calendar"][phase],
        end_exclusive=True,
        cost_multiplier=2.0,
        source_duplicates=[teams for teams in sources.values() if len(teams) > 1],
        daily_return_correlation=correlations,
        joint_losing_day_fraction=joint,
        path_activity=activity,
        original_field_denominator=field["original_field_denominator"],
        independent_economic_bets_not_established=True,
        provider_comparison=False,
        post_open_diagnostic_only=True,
        candidate_reselection_allowed=False,
    )


def _outer_execution(service, entry, *, phase, field, request, configuration):
    from .recovery import operation_failed, operation_replay, operation_started, outer_paths

    team, identity = entry["team"], entry["candidate"]
    if digest(configuration) != entry["binding"]["configuration"]:
        raise ValueError("sealed recovery cannot replace the frozen configuration")
    operation = dict(
        kind="sealed",
        team=team,
        round=entry["round"],
        identity=identity,
        phase=phase,
        field=field["identity"],
        opening=digest(request),
    )
    original = outer_paths(service, team, identity, phase)
    paths = original
    if original["admission"].exists():
        admitted, _ = _read(original["admission"].parent, original["admission"].name)
        if admitted.get("binding") != entry["binding"] or admitted.get("operation") != operation:
            raise ValueError("the original sealed phase, field, source or authority changed")
        path = paths["output"] / "report.json"
        if path.exists():
            return path, _verify_outer_report(
                path, binding=entry["binding"], phase=phase, design=service.design
            )
        if not original["grant"].exists():
            raise BudgetExceeded(
                "the interrupted original sealed phase requires canonical recovery"
            )
        paths = outer_paths(service, team, identity, phase, replay=True)
        operation_replay(
            service,
            original["grant"],
            original["admission"],
            binding=entry["binding"],
            operation=operation,
            output=paths["output"],
        )
        path = paths["output"] / "report.json"
        if path.exists():
            _verify_outer_partials(original["output"], paths["output"])
            return path, _verify_outer_report(
                path, binding=entry["binding"], phase=phase, design=service.design
            )
        if paths["admission"].exists():
            raise BudgetExceeded("the one original sealed replay is incomplete and cannot reroll")
    paths["root"].mkdir(parents=True, exist_ok=True, mode=0o700)
    operation_started(
        service,
        paths["admission"],
        binding=entry["binding"],
        operation=operation,
        source=Path(entry["source"]),
        output=paths["output"],
    )
    try:
        evaluate_numerical(
            Path(entry["source"]),
            service.store,
            design=service.design,
            worker=dataclasses.replace(service.worker, configuration=configuration),
            root=paths["output"],
            configuration=configuration,
            classification=service.classification,
            phase=phase,
            policy=service.policy,
            sleeve_family=service._sleeve_family(team),
        )
    except BaseException as error:
        operation_failed(paths["failure"], admission=paths["admission"], error=error)
        raise
    if paths["output"] != original["output"]:
        _verify_outer_partials(original["output"], paths["output"])
    path = paths["output"] / "report.json"
    return path, _verify_outer_report(
        path, binding=entry["binding"], phase=phase, design=service.design
    )


def _verify_outer_report(path, *, binding, phase, design):
    report = verify_report(path, binding=binding)
    if (
        report.get("phase") != phase
        or pd.Timestamp(report["period"]["start"])
        != pd.Timestamp(design["evaluation"]["folds"][0]["start"])
        or pd.Timestamp(report["period"]["end"]) != pd.Timestamp(design["calendar"][phase]["end"])
    ):
        raise ValueError("a sealed report cannot substitute a different phase or account period")
    return report


def _verify_outer_partials(original, replay):
    """Every fully persisted original cost view remains an exact prefix of its sole replay."""
    for directory in original.glob("cost-*"):
        if not (directory / "checkpoints.json").exists():
            continue
        current = replay / directory.name
        for label in (
            "hourly_equity",
            "daily_returns",
            "fills",
            "funding",
            "events",
            "positions",
            "exposures",
            "books",
            "fill_cost_breakdown",
        ):
            old = read_frame(directory, label, dtype=str, keep_default_na=False)
            new = read_frame(current, label, dtype=str, keep_default_na=False)
            if not old.equals(new.iloc[: len(old)].reset_index(drop=True)):
                raise ValueError("a fully persisted original sealed cost view changed on recovery")
        for name in ("checkpoints.json", "final_account.json"):
            if _read(directory, name)[0] != _read(current, name)[0]:
                raise ValueError("the original sealed account/checkpoint cannot reset on recovery")


def evaluate_field(service, *, phase, authorization=None):
    """Extend the same source, holdings, cash, governors and learned replay across every seam."""
    service._current()
    if phase not in ("holdout", "catchup"):
        raise ValueError("a sealed V14 holdout or catch-up phase is required")
    field = freeze_field(service)
    if not service.synthetic:
        if service.release is None or authorization is None:
            raise PermissionError("opening sealed V14 performance requires its recorded authority")
        release = load_release(service.release)
        if release.binding != service.context or not release.status()["ready"]:
            raise PermissionError(
                "the original complete V14 field lacks current execution readiness"
            )
        request = _authority(authorization, release, "open_v14_" + phase)
        if request.get("field") != field["identity"]:
            raise PermissionError("outer opening must bind the complete original frozen field")
    else:
        release = None
        request = dict(synthetic=True, field=field["identity"], phase=phase)
    opening = f"sealed/{phase}-opening.json"
    if (service.root / opening).exists():
        if _read(service.root, opening)[0] != request:
            raise PermissionError("the original outer opening authority cannot be replaced")
    else:
        _write_once(service.root, opening, request)
    if not service.synthetic:
        service.record_exposure(
            operation_id=f"reserved:{phase}:{field['identity']}",
            actor="V14 organizer/opened field",
            purpose="reserved_opening",
            period=service.design["calendar"][phase],
            source_evidence=digest(request),
        )
    previous = None
    if phase == "catchup":
        previous, _ = _read(service.root, "sealed/holdout-field.json")
        if previous["field"] != field["identity"] or previous.get("identity") != digest(
            {key: value for key, value in previous.items() if key != "identity"}
        ):
            raise ValueError("catch-up cannot replace the original holdout field")
    results = []
    for entry in field["entries"]:
        team, candidate = entry["team"], entry["candidate"]
        if candidate is None:
            results.append(
                dict(
                    team=team,
                    candidate=None,
                    status="not_run",
                    reason=entry["reason"],
                    statistical_eligibility=False,
                )
            )
            continue
        prior_result = (
            None
            if previous is None
            else next(row for row in previous["results"] if row["team"] == team)
        )
        if prior_result is not None and not prior_result["statistical_eligibility"]:
            results.append(
                dict(
                    team=team,
                    candidate=candidate,
                    status="not_run",
                    reason="original holdout eligibility failed",
                    statistical_eligibility=False,
                )
            )
            continue
        configuration = _configuration(service, entry)
        path, numerical = _outer_execution(
            service, entry, phase=phase, field=field, request=request, configuration=configuration
        )
        prior_path = Path(
            entry["development_report"] if phase == "holdout" else prior_result["report"]
        )
        continuity = verify_prefix(
            prior_path,
            path,
            previous_binding=entry["binding"],
            continuation_binding=entry["binding"],
        )
        passed = numerical["numerical_status"] == "passed"
        result = dict(
            team=team,
            candidate=candidate,
            status="passed" if passed else "failed",
            report=str(path),
            report_identity=numerical["identity"],
            continuity=continuity,
            phase=phase,
            statistical_eligibility=passed,
            evidence_class=service.design["data"]["evidence_class"],
            independent_market_confirmation=False,
            user_selected=False,
            launch_authority=False,
        )
        if phase == "catchup":
            result["catchup_negative_economics"] = {
                cost: scenario["phases"]["catchup"]["net_return"] < 0
                for cost, scenario in numerical["scenarios"].items()
            }
            result["catchup_role"] = "full_account_safety_and_continuity_not_new_significance"
        results.append(result)
        if phase == "catchup" and passed and release is not None:
            eligibility = dict(
                schema="top40-v63-paper-eligibility-v1",
                release=release.identity,
                binding=entry["binding"],
                team=team,
                candidate=candidate,
                historical_identity=numerical["identity"],
                field=field["identity"],
                holdout_report_identity=prior_result["report_identity"],
                catchup_report=str(path),
                statistical_eligibility=True,
                evidence_class=service.design["data"]["evidence_class"],
                user_selected=False,
                launch_authority=False,
            )
            _publish_paper_eligibility(release, eligibility)
    report = dict(
        schema="top40-v63-sealed-field-report-v1",
        binding=service.context,
        field=field["identity"],
        original_field_denominator=field["original_field_denominator"],
        phase=phase,
        period=service.design["calendar"][phase],
        timezone="UTC",
        end_exclusive=True,
        cost_multipliers=service.design["execution"]["cost_multipliers"],
        results=results,
        zero_qualifiers_valid=True,
        user_selection_separate=True,
        launch_authority=False,
    )
    report["field_diagnostics"] = _field_diagnostics(service, field, results, phase)
    target = f"sealed/{phase}-field.json"
    report["identity"] = digest(report)
    if not (service.root / target).exists():
        _write_once(service.root, target, report)
    elif _read(service.root, target)[0] != report:
        raise ValueError("the original sealed field report cannot be rewritten")
    return report