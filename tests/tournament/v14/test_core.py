import copy
import gzip
import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v14.design import draft_design, validate_design
from crypto_trade.tournament.v14.generalization import (
    daily_statistics,
    holdout_consistency,
    numerical_gates,
    period_statistics,
    uncertainty,
)
from crypto_trade.tournament.v14.paths import private_root
from crypto_trade.tournament.v14.qualification import (
    integrity_prefix_store,
    verify_prefix,
    verify_report,
)
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.synthetic import fixture_design, rehearse


def test_draft_preserves_user_resources_and_cannot_freeze_without_evidence():
    draft = draft_design()
    assert validate_design(draft) == draft
    assert draft["roster"]["field_denominator"] == 8
    assert draft["research_budget"]["evaluation_tickets_per_team"] == 24
    assert draft["research_budget"]["aggregate_token_ceiling"] is None
    with pytest.raises(ValueError, match="freeze"):
        validate_design(draft, require_frozen=True)
    draft["state"] = "frozen"
    with pytest.raises(ValueError, match="freeze"):
        validate_design(draft)


def test_integrity_prefix_cache_reuses_bytes_and_recovers_only_its_original_published_mount(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v9 import verification
    from crypto_trade.tournament.v14 import qualification

    generation = make_fixture_store(
        tmp_path / "generated", start="2000-01-03", weeks=8, n_symbols=3
    )
    store = CausalStore.open(generation)
    start, end = store.start + pd.Timedelta(weeks=2), store.start + pd.Timedelta(weeks=6)
    arguments = dict(
        start=start, end=end, root=tmp_path / "prefix-cache", classification="synthetic"
    )
    first = integrity_prefix_store(store, **arguments)
    assert first.cut == store.start + pd.Timedelta(weeks=4)
    assert first.manifest["parent"] == store.id and first.root != store.root

    def no_rebuild(*args, **kwargs):
        raise AssertionError("the original committed prefix must be reused")

    monkeypatch.setattr(qualification, "build_is_mount", no_rebuild)
    assert integrity_prefix_store(store, **arguments).root == first.root
    receipt = next((tmp_path / "prefix-cache").glob("*.json"))
    receipt.unlink()  # The market rename committed, but its immutable index publication crashed.
    assert integrity_prefix_store(store, **arguments).root == first.root
    assert receipt.exists()
    assert len(list((tmp_path / "prefix-cache").glob("*/is-*"))) == 1

    source = tmp_path / "source.py"
    source.write_text(
        "from t9sdk import Book\nclass Null:\n def decide(self,ctx): return Book(())\n"
    )
    monkeypatch.setattr(verification, "run_coupled", no_rebuild)
    with pytest.raises(ValueError, match="exact original data"):
        verification.verify_strategy(
            source,
            store,
            worker=WorkerSpec(ROOT / ".venv/bin/python", tmp_path, "plain"),
            start=start,
            end=end + pd.Timedelta(weeks=2),
            training_start=store.start,
            warmup_start=store.start,
            scratch=tmp_path / "verification",
            runtime_identity="fixture",
            require_confinement=False,
            prefix_store=first,
        )


def test_execution_and_calibration_cannot_acquire_silent_defaults():
    design = fixture_design("a" * 64)
    assert validate_design(design) == design
    del design["execution"]["engine_config"]["execution_delay_hours"]
    with pytest.raises(ValueError, match="EngineConfig"):
        validate_design(design)
    design = fixture_design("a" * 64)
    design["calibration"] = {"passed": True}
    with pytest.raises(ValueError, match="SHA-256"):
        validate_design(design)


def test_return_statistics_reject_missing_day_and_zero_dispersion_is_inconclusive():
    period = dict(start="2000-01-03T00:00:00Z", end="2000-01-17T00:00:00Z")
    inference = dict(alpha=0.1, bootstrap_samples=200, block_days=3, seed=13)
    daily = pd.Series(np.zeros(14), index=pd.date_range(period["start"], periods=14, freq="D"))
    report = daily_statistics(daily, period=period, inference=inference, field_denominator=8)
    assert report["net_sharpe"] is None and report["uncertainty"] is None
    assert report["weeks"][0]["partial"] is False
    with pytest.raises(ValueError, match="every UTC day"):
        daily_statistics(
            daily.drop(daily.index[3]), period=period, inference=inference, field_denominator=8
        )


def test_dependence_bounds_are_deterministic_and_field_denominator_is_retained():
    rng = np.random.default_rng(23)
    values = rng.normal(0.0002, 0.01, 400)
    for i in range(1, len(values)):
        values[i] += 0.8 * values[i - 1]
    settings = dict(alpha=0.05, bootstrap_samples=2000, seed=17, field_denominator=8)
    dependent = uncertainty(values, block_days=14, **settings)
    independent = uncertainty(values, block_days=1, **settings)
    assert dependent == uncertainty(values, block_days=14, **settings)
    assert dependent["individual_alpha"] == 0.05 / 8
    assert (
        dependent["mean_interval"][1] - dependent["mean_interval"][0]
        > independent["mean_interval"][1] - independent["mean_interval"][0]
    )
    with pytest.raises(ValueError, match="resolve"):
        uncertainty(
            values, alpha=0.001, bootstrap_samples=100, seed=0, field_denominator=8, block_days=14
        )


def test_exposure_uses_closing_hour_boundary_and_marks_partial_weeks():
    start = pd.Timestamp("2000-01-04", tz="UTC")
    end = start + pd.Timedelta(days=1)
    hours = pd.date_range(start, end, freq="h", inclusive="right")
    sim = SimpleNamespace(
        hourly_equity=pd.Series(100.0, index=hours),
        daily_returns=pd.Series([0.0], index=pd.DatetimeIndex([start])),
        fills=pd.DataFrame(columns=["time", "notional", "cost"]),
        funding=pd.DataFrame(columns=["time", "amount"]),
        exposures=pd.DataFrame(
            [dict(time=start, symbol="OLD", weight=1.0), dict(time=end, symbol="NEW", weight=0.1)]
        ),
        events=pd.DataFrame(columns=["time", "kind"]),
    )
    for frame in (sim.fills, sim.funding, sim.events):
        frame["time"] = pd.to_datetime(frame["time"], utc=True)
    run = SimpleNamespace(simulation=sim, stream=SimpleNamespace(weeks=[]))
    report = period_statistics(
        run,
        period=dict(start=start.isoformat(), end=end.isoformat()),
        origin=start,
        initial_equity=100.0,
        inference=dict(alpha=0.1, bootstrap_samples=200, block_days=3, seed=13),
        field_denominator=8,
    )
    assert report["maximum_gross_exposure"] == 0.1
    assert report["active_hour_fraction"] == pytest.approx(1 / 24)
    assert report["weeks"][0]["partial"]


def test_ruin_before_a_phase_is_a_measured_failure_without_account_reset():
    origin = pd.Timestamp("2000-01-03", tz="UTC")
    start, end = origin + pd.Timedelta(days=1), origin + pd.Timedelta(days=2)
    empty = pd.DataFrame({"time": pd.DatetimeIndex([], tz="UTC")})
    sim = SimpleNamespace(
        hourly_equity=pd.Series(0.0, index=pd.date_range(origin, end, freq="h")),
        daily_returns=pd.Series([-1.0, 0.0], index=pd.date_range(origin, periods=2, freq="D")),
        fills=empty.assign(notional=[], cost=[]),
        funding=empty.assign(amount=[]),
        exposures=empty.assign(symbol=[], weight=[]),
        events=empty.assign(kind=[]),
    )
    report = period_statistics(
        SimpleNamespace(simulation=sim, stream=SimpleNamespace(weeks=[])),
        period=dict(start=start.isoformat(), end=end.isoformat()),
        origin=origin,
        initial_equity=100,
        inference=dict(alpha=0.1, bootstrap_samples=200, block_days=3, seed=13),
        field_denominator=8,
    )
    assert report["opening_account_ruined"] and report["ruined"]
    assert report["opening_equity"] == report["closing_equity"] == 0
    assert report["maximum_hourly_drawdown"] == 1
    gates = numerical_gates(
        report,
        fixture_design("a" * 64)["evaluation"]["thresholds"],
        require_inference=False,
        require_point=False,
    )
    assert gates["status"] == "failed" and not gates["checks"]["account_survived"]


def test_synthetic_real_route_persists_every_frame_and_cannot_grant_readiness(tmp_path):
    result = rehearse(tmp_path / "v14-rehearsal")
    assert result["real_coupled_engine_executed"]
    assert not result["readiness_evidence"] and not result["launch_authority"]
    path = tmp_path / "v14-rehearsal/numerical/report.json"
    raw = json.loads(path.read_text())
    report = verify_report(path, binding=raw["binding"])
    assert report["continuous_accounts"]
    assert report["scenarios"]["cost-1.0"]["full_path"]["fills"] > 0
    assert set(report["scenarios"]["cost-1.0"]["phases"]) == {
        "training",
        "development",
        "holdout",
        "catchup",
    }
    assert set(report["scenarios"]["cost-1.0"]["bridges"]) == {
        "before-development",
        "before-holdout",
        "before-catchup",
    }
    assert all(
        stress["evidence_kind"] in ("market_run", "fault_refusal", "not_run")
        for stress in report["stresses"].values()
    )
    assert any(stress["evidence_kind"] == "fault_refusal" for stress in report["stresses"].values())
    assert any(stress["evidence_kind"] == "market_run" for stress in report["stresses"].values())
    labels = {item["path"].split("/")[-1] for item in report["artifacts"]}
    assert {
        "fills.csv",
        "fill_cost_breakdown.csv",
        "funding.csv",
        "events.csv",
        "exposures.csv",
        "positions.csv",
        "books.csv",
        "final_account.json",
        "checkpoints.json",
    } <= labels
    artifact = path.parent / report["artifacts"][0]["path"]
    artifact.chmod(0o600)
    artifact.write_text("tampered")
    with pytest.raises(ValueError, match="artifact changed"):
        verify_report(path, binding=raw["binding"])


@pytest.mark.parametrize("compressed", [False, True])
def test_prefix_compares_text_without_suffix_dependent_dtype_inference(tmp_path, compressed):
    binding = dict(
        design="a" * 64,
        source="b" * 64,
        configuration="c" * 64,
        data="d" * 64,
        implementation="e" * 64,
        classification="synthetic",
    )
    paths = []
    for number in (1, 2):
        root = tmp_path / f"v14-prefix-{number}"
        directory = root / "cost-1.0"
        directory.mkdir(parents=True)
        artifacts = []
        for label in (
            "hourly_equity",
            "daily_returns",
            "fills",
            "funding",
            "events",
            "positions",
            "exposures",
            "books",
        ):
            path = directory / (label + (".csv.gz" if compressed else ".csv"))
            text = "time,symbol,detail\n2000-01-03,,\n" + (
                "2000-01-10,ASSET,error\n" if number == 2 else ""
            )
            if compressed:
                path.write_bytes(gzip.compress(text.encode(), mtime=0))
            else:
                path.write_text(text)
            artifacts.append(
                dict(
                    path=str(path.relative_to(root)),
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    bytes=path.stat().st_size,
                    format="csv_utf8_gzip" if compressed else "csv_utf8",
                )
            )
        atomic_json(directory / "checkpoints.json", {"2000-01-10": dict(cash=100)})
        report = dict(
            schema="top40-v14-numerical-v1",
            binding=binding,
            artifacts=artifacts,
            period=dict(
                start="2000-01-03T00:00:00Z", end=f"2000-01-{10 if number == 1 else 17}T00:00:00Z"
            ),
            scenarios={"cost-1.0": {}},
        )
        report["identity"] = digest(report)
        atomic_json(root / "report.json", report)
        paths.append(root / "report.json")
    assert verify_prefix(*paths, previous_binding=binding, continuation_binding=binding)[
        "prefix_verified"
    ]


@pytest.mark.parametrize(
    "path", ["/tmp/top40-v12/private/new", "/tmp/top40v11/new", "/home/roberto/crypto-trade/new"]
)
def test_path_guard_preserves_other_editions(path):
    with pytest.raises(ValueError):
        private_root(path, synthetic=True)


def test_synthetic_flag_never_allows_actual_v14_state_or_stage():
    from pathlib import Path

    from crypto_trade.tournament.v14.runtime import ROOT

    for path in (
        ROOT / "state/top40v14/fake",
        ROOT / "data/top40v14/fake",
        ROOT / "paper-top40v14/fake",
        Path.home() / ".top40v14-stage/fake",
    ):
        with pytest.raises(ValueError):
            private_root(path, synthetic=True)


def test_actual_phase_uses_its_own_predeclared_point_and_inference_rules():
    report = dict(
        net_sharpe=0.6,
        uncertainty=dict(mean_lower_bound=-0.001, sharpe_lower_bound=-1.0),
        maximum_hourly_drawdown=0.02,
        worst_day_return=-0.01,
        active_hour_fraction=0.5,
        invalid_decisions=0,
        halted=False,
        ruined=False,
        annualized_one_way_turnover=1.0,
        annualized_fill_cost_fraction=0.001,
        maximum_symbol_gross_share=0.1,
        funding_income_share=0.5,
        maximum_underwater_hours=24,
    )
    thresholds = fixture_design("a" * 64)["evaluation"]["thresholds"]
    assert (
        numerical_gates(report, thresholds, minimum_net_sharpe=0.5, require_inference=False)[
            "status"
        ]
        == "passed"
    )
    holdout = numerical_gates(report, thresholds, minimum_net_sharpe=0.75, require_inference=True)
    assert holdout["status"] == "failed" and not holdout["checks"]["mean_reliability"]
    report["net_sharpe"] = -0.5
    assert (
        numerical_gates(report, thresholds, require_point=False, require_inference=False)["status"]
        == "passed"
    )


def test_fixed_holdout_blocks_reject_profit_concentration_without_quarter_significance():
    start = pd.Timestamp("2000-01-03", tz="UTC")
    end = start + pd.Timedelta(weeks=104)
    rule = dict(
        block_weeks=13,
        blocks=8,
        minimum_block_net_return=-0.1,
        minimum_remainder_net_return=0,
    )

    def assess(block_returns):
        values = np.repeat(np.power(1 + np.asarray(block_returns), 1 / 91) - 1, 91)
        return holdout_consistency(
            pd.Series(values, index=pd.date_range(start, end, freq="D", inclusive="left")),
            period=dict(start=start.isoformat(), end=end.isoformat()),
            rule=rule,
        )

    concentrated = assess([0.2, -0.01, -0.01, -0.01, -0.01, -0.01, -0.01, -0.01])
    assert concentrated["status"] == "failed"
    assert concentrated["checks"]["fixed_block_loss"]
    assert not concentrated["checks"]["net_economics_without_best_block"]
    stable = assess([0.05, 0.01, -0.01, 0.01, 0.01, 0.01, 0.01, 0.01])
    assert stable["status"] == "passed" and not stable["individual_block_significance_required"]
    assert assess([0.1, 0.1, -0.11, 0.1, 0.1, 0.1, 0.1, 0.1])["status"] == "failed"
    assert (
        holdout_consistency(
            pd.Series(dtype=float),
            period=dict(start=start.isoformat(), end=(start + pd.Timedelta(weeks=13)).isoformat()),
            rule=rule,
        )["status"]
        == "not_run"
    )


def test_grouped_mean_bound_uses_fixed_quarters_df_and_field_tail():
    from scipy.stats import t as student_t

    from crypto_trade.tournament.v14.generalization import grouped_mean_t

    partition = dict(blocks=8, block_weeks=13)
    rule = dict(
        method="fixed_chronological_group_mean_t_v1", alpha=0.05, minimum_mean_lower_bound=0
    )
    means = np.asarray([0.001, 0.0012, 0.0011, 0.0009, 0.0013, 0.0012, 0.001, 0.0011])
    report = grouped_mean_t(
        np.repeat(means, 91), partition=partition, rule=rule, field_denominator=8
    )
    expected = means.mean() - student_t.isf(0.05 / 8, 7) * means.std(ddof=1) / np.sqrt(8)
    assert report["degrees_of_freedom"] == 7 and report["individual_alpha"] == 0.05 / 8
    assert report["mean_lower_bound"] == pytest.approx(expected)
    assert report["status"] == "passed"
    repeated = np.tile(0.001 + np.linspace(-0.0005, 0.0005, 91), 8)
    zero = grouped_mean_t(repeated, partition=partition, rule=rule, field_denominator=8)
    assert zero["status"] == "inconclusive" and zero["mean_lower_bound"] is None
    assert (
        grouped_mean_t(repeated[:91], partition=partition, rule=rule, field_denominator=8)["status"]
        == "not_run"
    )


def test_grouped_rule_cannot_relax_the_global_alpha_or_mean_bound():
    design = fixture_design("a" * 64)
    for key, value in (("alpha", 0.2), ("minimum_mean_lower_bound", 0.0001)):
        changed = copy.deepcopy(design)
        changed["evaluation"]["grouped_mean_inference"][key] = value
        with pytest.raises(ValueError, match="global field alpha and mean hurdle"):
            validate_design(changed)


def test_full_account_safety_rejects_a_bridge_only_concentration_violation(monkeypatch):
    import crypto_trade.tournament.v14.qualification as module

    design = fixture_design("a" * 64)
    design["evaluation"]["thresholds"]["maximum_symbol_gross_share"] = 0.25
    origin = pd.Timestamp(design["evaluation"]["folds"][0]["start"])
    end = pd.Timestamp(design["calendar"]["development"]["end"])
    bridge_start = pd.Timestamp(design["calendar"]["training"]["end"])
    bridge_end = pd.Timestamp(design["calendar"]["development"]["start"])
    calls = []

    def measure(_run, *, period, **_):
        lo, hi = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
        calls.append((lo, hi))
        return dict(
            period=period,
            net_sharpe=1.0,
            net_return=0.01,
            uncertainty=None,
            maximum_hourly_drawdown=0.01,
            worst_day_return=-0.001,
            active_hour_fraction=0.5,
            invalid_decisions=0,
            halted=False,
            ruined=False,
            annualized_one_way_turnover=1.0,
            annualized_fill_cost_fraction=0.001,
            maximum_underwater_hours=2,
            maximum_symbol_gross_share=0.6 if lo < bridge_end and hi > bridge_start else 0.2,
        )

    monkeypatch.setattr(module, "period_statistics", measure)
    state = SimpleNamespace(
        halted=False, operational_halt=False, ruined=False, maximum_drawdown=0.01
    )
    report = module._report_run(
        SimpleNamespace(
            simulation=SimpleNamespace(final_state=state),
            learned_identity="a" * 64,
            stream=SimpleNamespace(sha256=lambda: "b" * 64),
        ),
        design,
        origin,
        end,
        100_000.0,
    )
    assert (
        report["generalization"]["checks"]["development"]
        and report["generalization"]["checks"]["all_fold_risk_activity_costs"]
    )
    assert not report["generalization"]["checks"]["full_account_safety"]
    assert report["bridges"]["before-development"]["maximum_symbol_gross_share"] == 0.6
    assert report["full_path"]["gates"]["failures"] == ["concentration"]
    assert calls.count((origin, end)) == 1
