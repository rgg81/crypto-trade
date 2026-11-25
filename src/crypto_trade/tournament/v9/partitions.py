"""Explicit chronological windows, access decisions and interval-based outcome purging."""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses

import pandas as pd

from .artifacts import digest
from .policy import POLICY, Windows


@dataclasses.dataclass(frozen=True)
class WindowPlan:
    catchup_end: str
    mode: str = "historical_screening_then_forward"
    lineage_receipt: str = ""

    def __post_init__(self):
        value = pd.Timestamp(self.catchup_end)
        if (
            value.tzinfo is None
            or value.utcoffset().total_seconds()
            or value.weekday()
            or value != value.normalize()
        ):
            raise ValueError("catchup_end must be Monday midnight UTC")
        if self.mode not in ("historical_screening_then_forward", "fresh_holdout"):
            raise ValueError("unknown evidence mode")
        if self.mode == "fresh_holdout" and not self.lineage_receipt:
            raise ValueError("fresh holdout requires a documented exposure-lineage receipt")

    @property
    def edges(self):
        end = pd.Timestamp(self.catchup_end).tz_convert("UTC").as_unit("us")
        e = POLICY.evidence
        catchup = end - pd.Timedelta(weeks=e.catchup_weeks)
        holdout = catchup - pd.Timedelta(weeks=e.holdout_weeks)
        development = holdout - pd.Timedelta(weeks=e.development_weeks)
        training = development - pd.Timedelta(weeks=e.training_weeks)
        warmup = training - pd.Timedelta(weeks=e.warmup_weeks)
        return dict(
            warmup=warmup,
            training=training,
            development=development,
            holdout=holdout,
            catchup=catchup,
            end=end,
        )

    def bounds(self, stage):
        keys = tuple(self.edges)
        stage = getattr(stage, "value", stage)
        stage = {"is": "development", "train": "training"}.get(stage, stage)
        if stage not in keys[:-1]:
            raise ValueError("a finite canonical stage is required")
        i = keys.index(stage)
        return self.edges[keys[i]], self.edges[keys[i + 1]]

    def folds(self, stage):
        start, end = self.bounds(stage)
        if stage not in ("development", "holdout", "is"):
            raise ValueError("only development and holdout have ranking folds")
        step = pd.Timedelta(weeks=POLICY.evidence.fold_weeks)
        return tuple((start + i * step, min(end, start + (i + 1) * step)) for i in range(4))

    def legacy_windows(self):
        edges = self.edges
        return Windows(
            warmup_start=edges["warmup"].isoformat(),
            first_monday=edges["warmup"].isoformat(),
            is_start=edges["development"].isoformat(),
            holdout_start=edges["holdout"].isoformat(),
            catchup_start=edges["catchup"].isoformat(),
            is_fold_starts=tuple(a.isoformat() for a, _ in self.folds("development")),
            holdout_fold_starts=tuple(a.isoformat() for a, _ in self.folds("holdout")),
        )

    @property
    def sha256(self):
        return digest(dataclasses.asdict(self))


_CURRENT = contextvars.ContextVar("top40v9_windows", default=None)


@contextlib.contextmanager
def bind_windows(plan: WindowPlan):
    if not isinstance(plan, WindowPlan):
        raise TypeError("an explicit WindowPlan is required")
    token = _CURRENT.set(plan)
    try:
        yield plan
    finally:
        _CURRENT.reset(token)


def current_windows():
    plan = _CURRENT.get()
    if plan is None:
        raise ValueError("V9 calendar is unbound; supply a frozen WindowPlan")
    return plan.legacy_windows()


def training_mask(outcomes, *, fit_time, horizon_days, next_block_start=None):
    """Every eligible outcome is mature, outside the gap, and disjoint from evaluation."""
    if type(horizon_days) is not int or horizon_days < 1:
        raise ValueError("positive integer outcome horizon required")
    fit_time = pd.Timestamp(fit_time)
    gap_end = fit_time - pd.Timedelta(days=max(POLICY.evidence.minimum_gap_days, horizon_days))
    required = {"start", "end", "available_time"}
    if not required <= set(outcomes):
        raise ValueError("outcomes require start, end and available_time")
    times = {key: pd.to_datetime(outcomes[key], utc=True) for key in required}
    if any(value.isna().any() for value in times.values()):
        raise ValueError("missing outcome timestamps")
    if (times["end"] <= times["start"]).any() or (times["available_time"] < times["end"]).any():
        raise ValueError("invalid outcome intervals or maturity times")
    mask = (times["end"] <= gap_end) & (times["available_time"] <= gap_end)
    if next_block_start is not None:
        mask &= times["end"] <= pd.Timestamp(next_block_start)
    return mask
