"""Organizer CPU scheduling; two-CPU metadata cases never widen this test process."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import (
    benchmark,
    broker,
    configuration,
    coordinator,
    cpu_budget,
    jail,
)
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.partitions import WindowPlan
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v9.verification import implementation_identity


@pytest.mark.parametrize(
    "affinity,expected", [({18}, (18,)), ({19}, (19,)), ({0, 18, 19, 40}, (18, 19))]
)
def test_selector_only_intersects_the_existing_authorized_affinity(monkeypatch, affinity, expected):
    monkeypatch.setattr(cpu_budget.os, "sched_getaffinity", lambda _: affinity)
    assert cpu_budget.available_cpus() == expected


def test_empty_authorized_affinity_refuses(monkeypatch):
    monkeypatch.setattr(cpu_budget.os, "sched_getaffinity", lambda _: {0, 1, 20})
    with pytest.raises(ValueError, match="no authorized"):
        cpu_budget.available_cpus()


@pytest.mark.parametrize("requested", [(19,), (18, 19), (0,), (18, 18), ()])
def test_explicit_worker_and_native_jail_cannot_expand_cpu18(monkeypatch, tmp_path, requested):
    monkeypatch.setattr(cpu_budget.os, "sched_getaffinity", lambda _: {18})
    with pytest.raises(ValueError, match="expand"):
        broker._taskset(requested)
    # The CPU guard runs before native path preparation or any command can start.
    if requested and len(set(requested)) == len(requested):
        spec = jail.JailSpec("team-01", tmp_path / "stage", requested, "12G", "100%", ())
        with pytest.raises(ValueError, match="expand"):
            jail.jail_argv(spec, ["/never-executed"], cli=tmp_path / "cli", venv=tmp_path / "venv")


def test_actual_child_inherits_the_single_cpu_and_a_valid_taskset_stays_inside_it():
    assert os.sched_getaffinity(0) == {18}
    command = broker._taskset((18,)) + [
        sys.executable,
        "-B",
        "-c",
        "import json,os;print(json.dumps(sorted(os.sched_getaffinity(0))))",
    ]
    completed = subprocess.run(command, check=True, capture_output=True, text=True)
    assert json.loads(completed.stdout) == [18]
    assert broker._taskset(None) == []


@dataclasses.dataclass
class Lane:
    team: str
    cpus: tuple[int, ...] = (18,)


@pytest.mark.parametrize("available", [(18,), (18, 19)])
def test_actual_coordinator_queues_eight_lanes_with_only_available_slots(
    tmp_path, monkeypatch, available
):
    # The second branch is scheduler metadata only: no process is assigned to CPU19.
    monkeypatch.setattr(cpu_budget.os, "sched_getaffinity", lambda _: set(available))
    monkeypatch.setattr(coordinator, "readiness", lambda _: {"ready": True})
    assigned, active, peak = {}, 0, 0
    lock = threading.Lock()
    barrier = threading.Barrier(len(available))
    host = SimpleNamespace(
        synthetic=False,
        prepare_validation=lambda: None,
        assign_cpu=lambda team, cpu: assigned.update({team: cpu}),
    )
    runner = coordinator.ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
    )

    def run_team(spec):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait(timeout=5)
            assert spec.cpus == (assigned[spec.team],)
            assert spec.cpus[0] in available
            return {"team": spec.team, "cpus": spec.cpus}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(runner, "run_team", run_team)
    decision = dict(
        action="start_v9_research",
        policy=policy_sha256(),
        implementation=implementation_identity(),
        user_words="organizer fixture",
        journal_receipt="temporary fixture only",
    )
    result = runner.run({team: Lane(team) for team in POLICY.teams}, decision=decision)
    assert len(result) == len(assigned) == 8
    assert peak == len(available)
    assert set(assigned.values()) == set(available)


def test_real_synthetic_configuration_binds_worker_to_current_cpu18(tmp_path):
    assert os.sched_getaffinity(0) == {18}
    data = make_fixture_store(tmp_path / "synthetic", weeks=2, n_symbols=3)
    kit = tmp_path / "kit"
    export_kit(kit, python=Path(sys.executable))
    windows = tmp_path / "windows.json"
    windows.write_text(json.dumps(dataclasses.asdict(WindowPlan("2026-10-26T00:00:00Z"))))
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            dict(
                schema="top40-v9-organizer-v1",
                synthetic=True,
                data=str(data),
                kit=str(kit),
                windows=str(windows),
                root=str(tmp_path / "service"),
                python=sys.executable,
            )
        )
    )
    host, _ = configuration.load_service(config)
    assert host.worker.cpus == (18,)
    assert host.synthetic is True


@pytest.mark.parametrize("available", [(18,), (18, 19)])
def test_benchmark_keeps_two_logical_slots_and_reports_the_physical_budget(
    tmp_path, monkeypatch, available
):
    monkeypatch.setattr(cpu_budget.os, "sched_getaffinity", lambda _: set(available))
    monkeypatch.setattr(benchmark, "make_fixture_store", lambda *a, **k: tmp_path / "unused-data")
    monkeypatch.setattr(
        benchmark.CausalStore, "open", lambda *a, **k: SimpleNamespace(id="fixture")
    )
    monkeypatch.setattr(benchmark, "export_kit", lambda root, **k: root.mkdir())
    barrier = threading.Barrier(2)
    services, checked_cpus = [], []

    class Service:
        def __init__(self, *args, worker, **kwargs):
            self.worker, self.cpus = worker, {}
            self.ledger = SimpleNamespace(
                preregister=lambda *a: None,
                approve_preregistration=lambda *a: None,
                start=lambda *a: None,
                stop=lambda *a: None,
            )
            services.append(self)

        def assign_cpu(self, team, cpu):
            self.cpus[team] = cpu

        def worker_for(self, team, configuration):
            return dataclasses.replace(
                self.worker, cpus=(self.cpus[team],), configuration=configuration
            )

        def evaluate(self, *args):
            return dict(
                status="synthetic fixture",
                scenarios={cost: {"measurements": {"invalid_weeks": 0}} for cost in ("1.0", "2.0")},
            )

    def check(*args, worker, **kwargs):
        checked_cpus.append(worker.cpus)
        barrier.wait(timeout=5)
        return {"interface_check": "passed"}

    monkeypatch.setattr(benchmark, "EvaluationService", Service)
    monkeypatch.setattr(benchmark, "check", check)
    python = tmp_path / "never-executed-python"
    python.write_bytes(b"organizer-only synthetic planning fixture")
    result = benchmark.measure(tmp_path / "run", python=python, repetitions=2, sandbox="plain")
    mapping = {"team-01": available[0], "team-02": available[1 % len(available)]}
    assert services[0].cpus == mapping
    assert result["two_concurrent_slots"] is True
    assert result["cpu_budget"] == dict(
        cpus=list(available),
        physical_cpu_count=len(available),
        concurrent_logical_slots=2,
        team_assignments=mapping,
    )
    assert {mask[0] for mask in checked_cpus} == set(available)
    assert len(checked_cpus) == 4
    assert result["classification"] == "synthetic" and result["readiness_evidence"] is False
    assert result["native_model_transport_qualified"] is False
    assert result["worker_confinement"]["actual_processes"] == []
