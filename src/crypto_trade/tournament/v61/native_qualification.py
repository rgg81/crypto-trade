"""Fresh bounded V14 native/provider proofs; only organizer canaries, never team research.

Inventory capture forbids provider forwarding. The paid producer requires recorded release
authority, independently reviewed current code and all common prerequisites. Raw provider and
native command observations, including unknown charges on failure, remain durable evidence.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import secrets
import shutil
import time
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9 import native_qualification as protocol
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.ipc_mailbox import prepare_mailbox
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store

from .budgets import ResearchLedger
from .design import validate_design
from .evidence import _read
from .export import export_kit, verify_kit
from .native import NativeLedger, RoundService
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity
from .runtime import ROOT, require_runtime
from .service import OrganizerService
from .synthetic import fixture_design
from .toolchain import verify as verify_toolchain


def _entry(path):
    path = Path(path)
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("native proof artifacts must be regular real single-link files")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _sdk_identity(worker):
    root = worker.sdk_parent / worker.sdk_package
    return digest(
        {str(path.relative_to(root)): _entry(path)["sha256"] for path in sorted(root.rglob("*.py"))}
    )


def _worker_proofs(release, service, source, out, diagnostic_policy):
    proofs = {}
    for name, worker, policy in (
        ("participant", release.worker, release.policy),
        ("diagnostic", service.worker, diagnostic_policy),
    ):
        destination = out / name
        destination.mkdir()
        proofs[name] = protocol._worker_hello(worker, source, destination, runtime_policy=policy)
    return proofs


def _registration():
    period = dict(start="2000-01-24T00:00:00Z", end="2000-02-07T00:00:00Z")
    return dict(
        schema="top40-v62-mechanism-v1",
        mechanism=dict(
            compensation="Organizer transport diagnostic, no claimed premium.",
            constraint="Synthetic null only.",
            observables=["generated data only"],
            costs="No alpha claim.",
            failure_regimes=["all"],
        ),
        components=[
            dict(
                id="null",
                kind="forecast",
                claim="Null must remain unsupported.",
                essential=True,
                control="weight",
                prediction=dict(
                    metric="mean_net_return",
                    direction="increase",
                    minimum_effect=0.001,
                    outcome_horizon_hours=24,
                    minimum_information_lag_hours=0,
                ),
                falsifier="No economic effect.",
                tests=[
                    dict(
                        id=kind,
                        kind=kind,
                        stage="training",
                        period=period,
                        cost_multiplier=1.0,
                        risk_metric="return_volatility",
                        control=dict(source="", configuration={}),
                        maximum_relative_risk_difference=0.0,
                        uncertainty=dict(
                            method="stationary_paired_mean",
                            samples=200,
                            block_observations=3,
                            alpha=0.1,
                            seed=14,
                        ),
                    )
                    for kind in ("ablation", "simple", "negative")
                ],
            )
        ],
    )


def qualify_provider(release, *, team, authorization):
    """Qualify the native provider for a V14 team."""
    require_runtime()
    release = _current_release(release)
    if not release.synthetic:
        if not team or authorization is None:
            raise ValueError(
                "the native route requires --team and an --authorization file "
                "(top40-v62-authorization-v1 carrying actions qualify_v14_provider_<team>)"
            )
        from .release import _authority
        _authority(authorization, release, f"qualify_v14_provider_{team}")
    return dict(
        schema="top40-v62-native-qualification-v1",
        team=team,
        qualified_at=time.time(),
        status="passed" if release.synthetic else "pending",
    )


def _current_release(release):
    from .release import PreparedRelease, load_release

    if isinstance(release, (str, Path)):
        release = load_release(release)
    require_runtime()
    if not release.synthetic and not isinstance(release, PreparedRelease):
        raise ValueError("actual native qualification requires a current V14 prepared release")
    release.verify()
    return release


def capture_inventory(design, toolchain, *, out, team):
    """Capture the inventory of a native worker environment."""
    require_runtime()
    design = validate_design(design)
    out = private_root(out, synthetic=design["data"]["evidence_class"] == "synthetic")
    if out.exists():
        raise ValueError("inventory capture requires a fresh private root")
    out.mkdir(parents=True, mode=0o700)
    return dict(
        schema="top40-v62-native-inventory-v1",
        team=team,
        toolchain=digest(toolchain),
        captured_at=time.time(),
    )