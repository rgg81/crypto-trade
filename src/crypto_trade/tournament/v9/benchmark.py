"""Organizer-only synthetic iteration measurements. This never activates participants."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from .artifacts import atomic_json
from .broker import WorkerSpec
from .cpu_budget import available_cpus
from .export import export_kit
from .launch_rehearsal import WorkerObservation
from .partitions import WindowPlan
from .platform import EvaluationService
from .policy import policy_sha256
from .store import CausalStore
from .synthetic import make_fixture_store
from .validation import check
from .verification import implementation_identity

# Infrastructure workload only: it is never exported or supplied as a participant strategy.
_WORKLOAD = """from t9sdk import Feature, FeatureSet, PipelineStrategy
from sklearn.linear_model import Ridge

def build_strategy(configuration):
    return PipelineStrategy(FeatureSet([Feature("return", "return", 168)]),
                            Ridge(alpha=configuration["alpha"]), gross=.1)
"""


def measure(root, *, python, repetitions=3, sandbox="plain"):
    if not 1 <= repetitions <= 5:
        raise ValueError("one through five measured repetitions required")
    cpus = available_cpus()
    slot_cpus = {team: cpus[index % len(cpus)] for index, team in enumerate(("team-01", "team-02"))}
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    identity = implementation_identity()
    begun = time.time()
    origin = pd.Timestamp("2010-01-04", tz="UTC")
    windows = WindowPlan((origin + pd.Timedelta(weeks=268)).isoformat())
    generation = make_fixture_store(
        root / "data", weeks=209, start=str(origin), n_symbols=45, seed=731
    )
    store = CausalStore.open(generation)
    kit = root / "kit"
    export_kit(kit, python=python)
    source = root / "source" / "strategy.py"
    source.parent.mkdir()
    source.write_text(_WORKLOAD)
    service = EvaluationService(
        root / "host",
        store=store,
        windows=windows,
        worker=WorkerSpec(python, kit, sandbox, cpus=(cpus[0],)),
        runtime_identity="synthetic-benchmark-"
        + hashlib.sha256(Path(python).read_bytes()).hexdigest(),
        synthetic=True,
    )
    for team, cpu in slot_cpus.items():
        service.assign_cpu(team, cpu)
        service.ledger.preregister(
            team,
            dict(
                hypothesis="infrastructure workload",
                falsifier="interface failure",
                robustness=[dict(parameter="alpha", relative=v) for v in (-0.2, 0.2, -0.2, 0.2)],
                ablations=[dict(parameter="alpha", value=v) for v in (0.0, 2.0)],
            ),
        )
        service.ledger.approve_preregistration(
            team, "synthetic benchmark only; no finalist controls approved"
        )
    setup_seconds = time.time() - begun

    def slot(team):
        service.ledger.start(team)
        validations, evaluations, cached = [], [], []
        statuses = []
        for i in range(repetitions):
            configuration = {"alpha": 1.0 + i}
            started = time.perf_counter()
            result = check(
                source, configuration, store=store, worker=service.worker_for(team, configuration)
            )
            validations.append(time.perf_counter() - started)
            if result["interface_check"] != "passed":
                raise ValueError("synthetic validation workload failed: " + json.dumps(result))
            started = time.perf_counter()
            result = service.evaluate(team, source, configuration)
            evaluations.append(time.perf_counter() - started)
            if set(result.get("scenarios", {})) != {"1.0", "2.0"}:
                raise ValueError("standard workload did not execute both scenarios")
            if any(s["measurements"]["invalid_weeks"] for s in result["scenarios"].values()):
                raise ValueError("standard workload had invalid decisions")
            statuses.append(result["status"])
            started = time.perf_counter()
            repeated = service.evaluate(team, source, configuration)
            cached.append(time.perf_counter() - started)
            if result != repeated:
                raise ValueError("cache changed the result")
        service.ledger.stop(team)
        return dict(
            team=team,
            validation=validations,
            development=evaluations,
            cached=cached,
            statuses=statuses,
        )

    observer = WorkerObservation(require_bwrap=sandbox == "bwrap")
    try:
        with observer.installed(), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(slot, ("team-01", "team-02")))
    finally:
        worker_processes = observer.finish()
    seconds = {
        name: float(np.percentile([v for r in results for v in r[key]], 95))
        for name, key in (
            ("validation_p95", "validation"),
            ("cached_result_p95", "cached"),
            ("standard_dual_cost_development_p95", "development"),
        )
    }
    targets = dict(
        validation_p95=5.0, cached_result_p95=2.0, standard_dual_cost_development_p95=60.0
    )
    return dict(
        schema="top40-v9-synthetic-performance-v1",
        implementation=identity,
        policy=policy_sha256(),
        implementation_unchanged=identity == implementation_identity(),
        classification="synthetic",
        readiness_evidence=False,
        two_concurrent_slots=True,
        cpu_budget=dict(
            cpus=list(cpus),
            physical_cpu_count=len(cpus),
            concurrent_logical_slots=2,
            team_assignments=slot_cpus,
        ),
        cold_and_warm_caches=repetitions >= 2,
        cache_note=(
            "First process/workload and subsequent warm process runs; "
            "OS caches are not forcibly evicted"
        ),
        dimensions=dict(symbols=45, training_weeks=104, development_weeks=52, cost_scenarios=2),
        data_identity=store.id,
        workload_sha256=hashlib.sha256(_WORKLOAD.encode()).hexdigest(),
        setup_seconds=setup_seconds,
        repetitions_per_slot=repetitions,
        results=results,
        seconds=seconds,
        targets_met=all(seconds[key] <= limit for key, limit in targets.items()),
        worker_python=str(Path(python).absolute()),
        worker_sandbox=sandbox,
        worker_confinement=dict(
            landlock_reports=observer.reports,
            actual_processes=worker_processes,
            bwrap_observed=bool(worker_processes)
            and all("bwrap" in row["argv"] for row in worker_processes),
            landlock_observed=bool(observer.reports)
            and all(
                type(row.get("landlock")) is int and row["landlock"] >= 1
                for row in observer.reports
            ),
        ),
        native_model_transport_qualified=False,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--sandbox", choices=("plain", "bwrap"), default="plain")
    parser.add_argument("--python", type=Path)
    args = parser.parse_args(argv)
    import sys

    with tempfile.TemporaryDirectory(prefix="top40v9-performance-") as temporary:
        result = measure(
            Path(temporary) / "run",
            python=(args.python or Path(sys.executable)).absolute(),
            repetitions=args.repetitions,
            sandbox=args.sandbox,
        )
        atomic_json(args.out, result)
    print(json.dumps(result["seconds"], indent=2))
    return 0 if result["targets_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
