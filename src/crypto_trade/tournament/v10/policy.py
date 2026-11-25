"""Explicit V10 composition of unchanged execution rules and edition resource limits."""

from __future__ import annotations

import dataclasses
import math
import os
import sys
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.policy import POLICY as V9_POLICY

ROOT = Path(__file__).resolve().parents[4]
THREAD_VARIABLES = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)
MODEL = "gpt-6.1-sol"
EFFORT = "max"
DATA_FEATURES = (
    "hourly_trade_prices_and_volume",
    "hourly_marks",
    "actual_funding_events",
    "contract_lives",
    "causal_top40_membership",
    "notices_and_minute_exit_quotes",
)
ENGINE_POLICY = dataclasses.replace(
    V9_POLICY,
    edition="top40-v10",
    agents=dataclasses.replace(V9_POLICY.agents, cli_version="0.166.0"),
    evidence=dataclasses.replace(V9_POLICY.evidence, field_error=0.01),
    budget=dataclasses.replace(V9_POLICY.budget, concurrency=1),
    host=dataclasses.replace(
        V9_POLICY.host, organizer_cpus=(18,), organizer_max_cpus=1, team_cpu_sets=((18,),)
    ),
)


@dataclasses.dataclass(frozen=True)
class ResearchLimits:
    rounds: int = 1
    active_seconds: int = 3600
    tokens: int | None = None
    configurations: int = 12

    @property
    def round_seconds(self):
        return min(3600, self.active_seconds)

    def __post_init__(self):
        values = (self.rounds, self.active_seconds, self.configurations)
        if self.tokens is not None:
            values += (self.tokens,)
        if any(type(value) is not int or value < 1 for value in values):
            raise ValueError("research ceilings must be positive integers")
        if self.configurations > 12 * self.rounds:
            raise ValueError("configuration ceiling exceeds the per-round category allocation")


@dataclasses.dataclass(frozen=True)
class OuterPolicy:
    minimum_block_days: int
    maximum_block_loss: float
    minimum_leave_best_growth: float
    bootstrap_samples: int = 5000
    bootstrap_block_days: int = 14
    bootstrap_seed: int = 20261030

    def __post_init__(self):
        for value in (self.minimum_block_days, self.bootstrap_block_days, self.bootstrap_samples):
            if type(value) is not int or value < 1:
                raise ValueError("positive integer outer evidence sizes are required")
        if not 100 <= self.bootstrap_samples <= 20_000:
            raise ValueError("bootstrap sample count outside the bounded evidence envelope")
        if type(self.bootstrap_seed) is not int or self.bootstrap_seed < 0:
            raise ValueError("a fixed nonnegative bootstrap seed is required")
        for value in (self.maximum_block_loss, self.minimum_leave_best_growth):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("finite evidence thresholds are required")
        if not 0 < self.maximum_block_loss <= ENGINE_POLICY.evidence.governor_drawdown:
            raise ValueError("outer block loss cannot relax the account drawdown mandate")
        if self.minimum_leave_best_growth < 0:
            raise ValueError("leave-best-block evidence must require nonnegative economics")

    @property
    def identity(self):
        return digest(dataclasses.asdict(self))


def policy_identity(limits, outer):
    return digest(
        dict(
            schema="top40-v10-policy-v1",
            engine=dataclasses.asdict(ENGINE_POLICY),
            research=dataclasses.asdict(limits),
            outer=dataclasses.asdict(outer),
            model=MODEL,
            reasoning_effort=EFFORT,
            data_features=DATA_FEATURES,
            open_interest="not_collected",
        )
    )


def runtime_policy(limits):
    return dataclasses.replace(
        ENGINE_POLICY,
        budget=dataclasses.replace(
            ENGINE_POLICY.budget,
            research_hours_per_round=limits.round_seconds / 3600,
            rounds=limits.rounds,
        ),
        evidence=dataclasses.replace(
            ENGINE_POLICY.evidence,
            input_output_tokens=limits.tokens,
            experiment_limit=limits.configurations,
        ),
    )


def require_runtime():
    if sys.version_info[:2] != (3, 13) or Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        raise ValueError("V10 requires this worktree's locked Python 3.13 environment")
    if os.sched_getaffinity(0) != {18}:
        raise ValueError("V10 execution requires CPU 18 only")
    if any(os.environ.get(name) != "1" for name in THREAD_VARIABLES):
        raise ValueError("V10 execution requires one numeric thread")
