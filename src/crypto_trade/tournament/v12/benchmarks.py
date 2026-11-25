"""Fixed organizer references, evaluated once per exact data/engine/period identity."""

from __future__ import annotations

import dataclasses
import json

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.calibration import reference_source
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.references import REFERENCES
from crypto_trade.tournament.v9.simulation import strict_json

from .export import public_source
from .policy import ENGINE_POLICY
from .release import artifact
from .reporting import performance
from .service import file_entry


def btc_returns(store, start, end):
    symbol = store.benchmarks["BTC"]
    column = store.symbols.index(symbol)
    boundaries = list(pd.date_range(start.normalize(), end.ceil("D"), freq="D", inclusive="left"))
    boundaries.append(end)
    values = []
    for stamp in boundaries:
        index = store.hours.get_indexer([stamp])[0]
        if index >= 0:
            value = store.raw_array("bars/open")[index, column]
        else:
            index = store.hours.get_indexer([stamp - pd.Timedelta(hours=1)])[0]
            if index < 0:
                raise ValueError("BTC benchmark has no price at the report boundary")
            value = store.raw_array("bars/close")[index, column]
        if not np.isfinite(value) or value <= 0:
            raise ValueError("BTC benchmark has missing or nonpositive prices")
        values.append(float(value))
    return pd.Series(
        np.asarray(values[1:]) / values[:-1] - 1,
        index=pd.DatetimeIndex(boundaries[:-1]),
        dtype=float,
    )


def references(
    service, *, phase, start, end, account_start=None, evidence_class="retrospective_out_of_sample"
):
    account_start = service.release.plan.inner.bounds[0] if account_start is None else account_start
    output = {}
    index = pd.date_range(start, end, inclusive="left", freq="D", unit="us")
    for name, returns in (
        ("cash", pd.Series(0.0, index=index)),
        ("btc-price", btc_returns(service.store, start, end)),
    ):
        identity = digest(
            dict(
                reference=name,
                data=service.store.id,
                start=start.isoformat(),
                end=end.isoformat(),
                implementation=service.release.implementation,
            )
        )
        root = service._path("benchmarks", identity)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = root / "report.json"
        value = dict(
            identity=identity,
            reference=name,
            eligible_to_win=False,
            convention=(
                "Uninvested original simulated account; no yield or costs"
                if name == "cash"
                else "Passive unlevered BTC price opportunity cost; no funding, stops or "
                "governors; not executable futures"
            ),
            initial_account=100_000.0,
            account_origin=start.isoformat(),
            costs={
                str(cost): performance(
                    returns,
                    start=start,
                    end=end,
                    cost=cost,
                    evidence_class=evidence_class,
                )
                for cost in (1.0, 2.0)
            },
        )
        value["result_identity"] = digest(value)
        from .recovery import publish_exact

        publish_exact(target, lambda path: atomic_json(path, value))
        output[name] = file_entry(target)
    for name in REFERENCES:
        text = public_source(reference_source(name).decode())
        identity = digest(
            dict(
                source=text,
                data=service.store.id,
                implementation=service.release.implementation,
                plan=service.release.plan.identity,
                start=start.isoformat(),
                end=end.isoformat(),
                account_start=account_start.isoformat(),
                evidence_class=evidence_class,
            )
        )
        root = service._path("benchmarks", identity)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = root / "report.json"
        if target.exists():
            value = json.loads(
                artifact(file_entry(target), synthetic=service.release.synthetic).read_text()
            )
            if value["identity"] != identity or value["result_identity"] != digest(
                {k: v for k, v in value.items() if k != "result_identity"}
            ):
                raise ValueError("fixed reference cache changed")
        else:
            attempt = root / "attempt.json"
            if attempt.exists() and not getattr(service, "_publication_recovery_active", False):
                raise ValueError("unfinished fixed reference requires reconciliation")
            if not attempt.exists():
                atomic_json(attempt, dict(identity=identity, phase=phase))
            source = root / "source/strategy.py"
            source.parent.mkdir(exist_ok=True)
            if source.exists() and source.read_text() != text:
                raise ValueError("fixed reference source changed during recovery")
            if not source.exists():
                source.write_text(text)
            costs = {}
            for cost in (1.0, 2.0):
                run = run_coupled(
                    source,
                    service.store,
                    worker=dataclasses.replace(service.worker, configuration={}),
                    cost_multiplier=cost,
                    start=account_start,
                    end=end,
                    training_start=service.release.plan.training.bounds[0],
                    warmup_start=service.release.plan.warmup_start,
                    config=EngineConfig.from_policy(ENGINE_POLICY),
                    failure_root=service._path("integrity-failures"),
                )
                costs[str(cost)] = performance(
                    run.simulation.daily_returns,
                    start=start,
                    end=end,
                    cost=cost,
                    evidence_class=evidence_class,
                    exposures=run.simulation.exposures,
                    btc=btc_returns(service.store, start, end),
                )
                costs[str(cost)]["invalid_weeks"] = run.measurements.invalid_weeks
                costs[str(cost)]["halted"] = run.measurements.halted
                costs[str(cost)]["account_events"] = strict_json(
                    run.simulation.events.to_dict("records")
                )
            value = dict(
                identity=identity,
                reference=name,
                eligible_to_win=False,
                costs=costs,
                initial_account=100_000.0,
                account_origin=account_start.isoformat(),
                convention="Same futures execution, participation, stops and account governors "
                "as candidates",
            )
            value["result_identity"] = digest(value)
            atomic_json(target, value)
        output[name] = file_entry(target)
    return output
