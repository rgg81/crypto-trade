"""Injected host faults exercise publication/recovery, never strategy or launch qualification."""

import hashlib
import json
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v14.budgets import ResearchLedger
from crypto_trade.tournament.v14.evidence import _read, _write_once
from crypto_trade.tournament.v14.policy import engine_policy
from crypto_trade.tournament.v14.recovery import integrity_paths, outer_paths, recover
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.sealed import _outer_execution
from crypto_trade.tournament.v14.service import OrganizerService
from crypto_trade.tournament.v14.synthetic import fixture_design


def host_fixture(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.service as module

    source = tmp_path / "frozen-source.py"
    source.write_text("# organizer fault fixture\n")
    design, clock = fixture_design("a" * 64), [1000.0]
    design["research_budget"]["mandatory_diagnostic_tickets"] = 7
    host = object.__new__(OrganizerService)
    host.root, host.design, host.synthetic = tmp_path, design, True
    host.classification, host.implementation, host.release = "synthetic", "b" * 64, None
    host.context = dict(
        design=digest(design),
        data="a" * 64,
        implementation=host.implementation,
        classification="synthetic",
    )
    host.policy, host.store = engine_policy(design), SimpleNamespace(id="a" * 64)
    host.worker = WorkerSpec(
        ROOT / ".venv/bin/python",
        tmp_path,
        "plain",
        cpus=(18,),
        sdk_package="t14sdk",
        configuration={},
    )
    host._current = lambda: None
    host.ledger = ResearchLedger(
        tmp_path / "ledger",
        design=design,
        binding=host.context,
        synthetic=True,
        now=lambda: clock[0],
    )
    host.ledger.start("team-01", 1)
    bundle = dict(
        source=source,
        configuration={},
        source_identity=hashlib.sha256(source.read_bytes()).hexdigest(),
        configuration_identity=digest({}),
    )
    binding, identity = host._binding(bundle), host._identity("team-01", bundle)
    kinds = ["main", *(["robustness"] * 4), "ablation", "simple", "negative"]
    entries = [
        dict(identity=identity if i == 0 else digest(dict(index=i)), kind=kind)
        for i, kind in enumerate(kinds)
    ]
    plan = host.ledger.register_plan(
        "team-01", 1, dict(registration="c" * 64, configurations=entries)
    )
    for entry in entries:
        host.ledger.begin_configuration("team-01", 1, entry["identity"], entry["kind"])
        host.ledger.finish_configuration(
            "team-01", 1, entry["identity"], status="complete", result_sha256="d" * 64
        )
    monkeypatch.setattr(
        module, "integrity_prefix_store", lambda *_, **__: "verified-prefix-fixture"
    )
    return host, bundle, binding, identity, plan, clock


def proof(binding, cost, *, passed=True):
    return dict(
        schema="top40-v14-coupled-integrity-v1",
        passed=passed,
        checks=dict(fixture=passed),
        source=binding["source"],
        configuration={},
        data=binding["data"],
        runtime=binding["implementation"],
        cost_multiplier=cost,
    )


def test_interrupted_integrity_replays_once_with_original_ticket_clock_and_prefix(
    tmp_path, monkeypatch
):
    import crypto_trade.tournament.v14.service as module

    host, bundle, binding, identity, _, _ = host_fixture(tmp_path, monkeypatch)
    calls = []

    def execute(*_, **options):
        calls.append(options["cost_multiplier"])
        assert options["prefix_store"] == "verified-prefix-fixture"
        if len(calls) == 1:
            options["scratch"].mkdir(parents=True)
            (options["scratch"] / "original-partial.txt").write_text("retained original")
            raise OSError("injected verifier host failure")
        return proof(binding, options["cost_multiplier"])

    monkeypatch.setattr(module, "verify_strategy", execute)
    with pytest.raises(OSError):
        host._candidate_integrity("team-01", 1, bundle, binding)
    original = integrity_paths(host, "team-01", identity, 1)
    before_bytes = original["admission"].read_bytes()
    host.ledger.stop("team-01", 1)
    before = host.ledger.snapshot("team-01")
    assert (
        recover(host, team="team-01", number=1, operation="integrity", identity=identity, kind="1")[
            "maximum_replays"
        ]
        == 1
    )
    host.ledger.start("team-01", 1)
    assert host._candidate_integrity("team-01", 1, bundle, binding)["status"] == "passed"
    host.ledger.stop("team-01", 1)
    assert calls == [1.0, 1.0, 2.0]
    assert original["admission"].read_bytes() == before_bytes
    assert (original["output"] / "original-partial.txt").read_text() == "retained original"
    after = host.ledger.snapshot("team-01")
    assert before["distinct_evaluation_identities"] == after["distinct_evaluation_identities"] == 8
    assert before["active_seconds"] == after["active_seconds"]
    assert not recover(
        host, team="team-01", number=1, operation="integrity", identity=identity, kind="1"
    )["numerical_reexecuted"]


def test_failed_completed_integrity_proof_can_only_finish_original_publication(
    tmp_path, monkeypatch
):
    import crypto_trade.tournament.v14.recovery as recovery
    import crypto_trade.tournament.v14.service as module

    host, bundle, binding, identity, _, _ = host_fixture(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        module,
        "verify_strategy",
        lambda *_, **kw: (
            calls.append(kw["cost_multiplier"])
            or proof(binding, kw["cost_multiplier"], passed=False)
        ),
    )
    writer = recovery._write_once

    def interrupted(root, relative, value):
        if Path(relative).name == "cost-1.0.json":
            raise OSError("injected receipt publication failure")
        return writer(root, relative, value)

    monkeypatch.setattr(recovery, "_write_once", interrupted)
    with pytest.raises(OSError):
        host._candidate_integrity("team-01", 1, bundle, binding)
    paths = integrity_paths(host, "team-01", identity, 1)
    raw = paths["result"].read_bytes()
    monkeypatch.setattr(recovery, "_write_once", writer)
    host.ledger.stop("team-01", 1)
    result = recover(
        host, team="team-01", number=1, operation="integrity", identity=identity, kind="1"
    )
    assert result["publication_completed"] and not result["verdict_passed"]
    assert paths["result"].read_bytes() == raw and not paths["grant"].exists()
    assert not recover(
        host, team="team-01", number=1, operation="integrity", identity=identity, kind="1"
    )["verdict_passed"]
    assert calls == [1.0]


def test_late_integrity_result_is_audit_only_and_cannot_complete_the_original_plan(
    tmp_path, monkeypatch
):
    import crypto_trade.tournament.v14.service as module

    host, bundle, binding, identity, _, clock = host_fixture(tmp_path, monkeypatch)
    deadline = time.monotonic() + 0.5

    def check(*, force=False):
        if time.monotonic() >= deadline:
            clock[0] = 4600.0
            error = BudgetExceeded("the original cumulative research deadline expired")
            error.deadline_expired = True
            raise error

    check.deadline = deadline
    host._cancellation = lambda *_: check

    def late(*_, **options):
        time.sleep(0.6)
        return proof(binding, options["cost_multiplier"])

    monkeypatch.setattr(module, "verify_strategy", late)
    with pytest.raises(BudgetExceeded):
        host._candidate_integrity("team-01", 1, bundle, binding)
    host.ledger.stop("team-01", 1)
    result = recover(
        host, team="team-01", number=1, operation="integrity", identity=identity, kind="1"
    )
    assert result["verdict_passed"] and not result["completed_within_deadline"]
    assert not result["feedback_authorized"]
    with host.ledger.transaction() as db:
        assert db.execute("SELECT status FROM diagnostic_plans").fetchone()[0] == "pending"
    with pytest.raises(BudgetExceeded):
        host.ledger.check_active("team-01", 1)


def test_sigkill_without_failure_json_requires_dead_original_host_before_one_replay(
    tmp_path, monkeypatch
):

    host, bundle, binding, identity, _, _ = host_fixture(tmp_path, monkeypatch)
    paths = integrity_paths(host, "team-01", identity, 1)
    paths["root"].mkdir(parents=True)
    request = dict(
        design=host.design,
        context=host.context,
        binding=binding,
        ledger=str(host.ledger.root),
        admission=str(paths["admission"]),
        source=str(bundle["source"]),
        output=str(paths["output"]),
        operation=dict(
            kind="integrity", team="team-01", round=1, identity=identity, cost_multiplier=1.0
        ),
    )
    request_path = tmp_path / "child-operation.json"
    request_path.write_text(json.dumps(request))
    script = (
        "import json,os,signal,sys\nfrom pathlib import Path\nfrom types import SimpleNamespace\n"
        "from crypto_trade.tournament.v14.budgets import ResearchLedger\n"
        "from crypto_trade.tournament.v14.recovery import operation_started\n"
        "r=json.loads(Path(sys.argv[1]).read_text())\n"
        "ledger=ResearchLedger(r['ledger'],design=r['design'],binding=r['context'],synthetic=True,now=lambda:1000.)\n"
        "host=SimpleNamespace(ledger=ledger,synthetic=True)\n"
        "operation_started(host,Path(r['admission']),binding=r['binding'],operation=r['operation'],"
        "source=Path(r['source']),output=Path(r['output']),deadline=1e30)\n"
        "os.kill(os.getpid(),signal.SIGKILL)\n"
    )
    child = subprocess.run(
        [str(ROOT / ".venv/bin/python"), "-c", script, str(request_path)],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr.decode()
    assert paths["admission"].exists() and not paths["failure"].exists()
    host.ledger.stop("team-01", 1)
    result = recover(
        host, team="team-01", number=1, operation="integrity", identity=identity, kind="1"
    )
    assert result["maximum_replays"] == 1
    grant, _ = _read(paths["grant"].parent, paths["grant"].name)
    assert grant["closure"]["observed_host_dead"]
    with pytest.raises(BudgetExceeded, match="one original integrity replay"):
        recover(host, team="team-01", number=1, operation="integrity", identity=identity, kind="1")


def closed_field(host, bundle, binding, identity, plan):
    host.ledger.complete_plan("team-01", 1, plan)
    host.ledger.close_round("team-01", 1)
    for team in host.ledger.teams:
        for number in (1, 2):
            if (team, number) == ("team-01", 1):
                continue
            host.ledger.prepare_round(team, number)
            host.ledger.start(team, number)
            host.ledger.close_round(team, number)
    host.ledger.freeze_research()
    entry = dict(
        team="team-01", candidate=identity, round=1, binding=binding, source=str(bundle["source"])
    )
    field = dict(
        schema="top40-v14-frozen-field-v1",
        binding=host.context,
        entries=[entry] + [dict(team=team, candidate=None) for team in host.ledger.teams[1:]],
    )
    field["identity"] = digest(field)
    _write_once(host.root, "sealed/field.json", field)
    request = dict(synthetic=True, field=field["identity"], phase="holdout")
    _write_once(host.root, "sealed/holdout-opening.json", request)
    return entry, field, request


def completed_cost(root, *, changed=False):
    root.mkdir(parents=True)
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
        pd.DataFrame(dict(value=[2 if changed else 1])).to_csv(root / (label + ".csv"))
    for label in ("checkpoints", "final_account"):
        _write_once(root, label + ".json", dict(original_account=True))


@pytest.mark.parametrize("changed", [False, True])
def test_sealed_operating_replay_preserves_field_authority_partial_account_and_failed_verdict(
    tmp_path, monkeypatch, changed
):
    import crypto_trade.tournament.v14.sealed as module

    host, bundle, binding, identity, plan, _ = host_fixture(tmp_path, monkeypatch)
    entry, field, request = closed_field(host, bundle, binding, identity, plan)
    calls = []

    def execute(*_, root, **options):
        calls.append(root)
        root.mkdir(parents=True)
        _write_once(root, "started.json", dict(binding=binding, phase="holdout"))
        completed_cost(root / "cost-1.0", changed=changed and len(calls) > 1)
        if len(calls) == 1:
            raise OSError("injected sealed host interruption")
        report = dict(
            schema="top40-v14-numerical-v1",
            binding=binding,
            phase="holdout",
            period=dict(
                start=host.design["evaluation"]["folds"][0]["start"],
                end=host.design["calendar"]["holdout"]["end"],
            ),
            numerical_status="failed",
            artifacts=[],
            stresses={},
            scenarios={},
        )
        report["identity"] = digest(report)
        _write_once(root, "report.json", report)
        return report

    monkeypatch.setattr(module, "evaluate_numerical", execute)
    with pytest.raises(OSError):
        _outer_execution(
            host, entry, phase="holdout", field=field, request=request, configuration={}
        )
    before = host.ledger.snapshot("team-01")
    with pytest.raises(BudgetExceeded, match="canonical recovery"):
        _outer_execution(
            host, entry, phase="holdout", field=field, request=request, configuration={}
        )
    assert (
        recover(
            host, team="team-01", number=1, operation="sealed", identity=identity, kind="holdout"
        )["maximum_replays"]
        == 1
    )
    if changed:
        with pytest.raises(ValueError, match="original sealed cost view changed"):
            _outer_execution(
                host, entry, phase="holdout", field=field, request=request, configuration={}
            )
        with pytest.raises(ValueError, match="original sealed cost view changed"):
            recover(
                host,
                team="team-01",
                number=1,
                operation="sealed",
                identity=identity,
                kind="holdout",
            )
    else:
        path, report = _outer_execution(
            host, entry, phase="holdout", field=field, request=request, configuration={}
        )
        assert report["numerical_status"] == "failed" and "replay-1" in path.parts
        assert (
            _outer_execution(
                host, entry, phase="holdout", field=field, request=request, configuration={}
            )[1]
            == report
        )
        result = recover(
            host, team="team-01", number=1, operation="sealed", identity=identity, kind="holdout"
        )
        assert (
            result["original_numerical_status"] == "failed" and not result["numerical_reexecuted"]
        )
    assert len(calls) == 2
    original = outer_paths(host, "team-01", identity, "holdout")
    assert (original["output"] / "cost-1.0/checkpoints.json").exists()
    assert before["active_seconds"] == host.ledger.snapshot("team-01")["active_seconds"]
    with pytest.raises(ValueError, match="authority changed"):
        _outer_execution(
            host,
            entry,
            phase="holdout",
            field=field,
            request=request | dict(changed=True),
            configuration={},
        )
