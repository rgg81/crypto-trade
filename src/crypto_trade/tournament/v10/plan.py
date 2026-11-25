"""Validate a proposed calendar and known exposure; never certify data freshness."""

from __future__ import annotations

import dataclasses
import re

import pandas as pd

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.partitions import training_mask as _training_mask


def sha256(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("a SHA-256 artifact reference is required")
    return value


def utc(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None or stamp.utcoffset().total_seconds():
        raise ValueError("an explicit UTC timestamp is required")
    return stamp.tz_convert("UTC")


@dataclasses.dataclass(frozen=True)
class Interval:
    start: str
    end: str

    def __post_init__(self):
        start, end = self.bounds
        if end <= start:
            raise ValueError("intervals must be nonempty and half-open")

    @property
    def bounds(self):
        return utc(self.start), utc(self.end)

    def overlaps(self, other):
        start, end = self.bounds
        other_start, other_end = other.bounds
        return start < other_end and other_start < end


@dataclasses.dataclass(frozen=True)
class Exposure:
    market: str
    window: Interval
    actor: str
    purpose: str
    observed_at: str
    evidence_sha256: str

    def __post_init__(self):
        if self.market != "binance-usdm" or not all(
            isinstance(value, str) and value.strip() for value in (self.actor, self.purpose)
        ):
            raise ValueError("exposure requires canonical market scope, actor and purpose")
        utc(self.observed_at)
        sha256(self.evidence_sha256)


@dataclasses.dataclass(frozen=True)
class Plan:
    schema: str
    market: str
    calendar_rule: str
    data_sha256: str
    training: Interval
    inner: Interval
    outer: tuple[Interval, ...]
    final: Interval
    outcome_horizon_days: int
    research_rounds: int
    exposures: tuple[Exposure, ...]

    def __post_init__(self):
        if self.schema != "top40-v10-plan-v1":
            raise ValueError("an explicit V10 preparation plan is required")
        if self.market != "binance-usdm" or not (
            isinstance(self.calendar_rule, str) and self.calendar_rule.strip()
        ):
            raise ValueError("canonical market scope and calendar selection rule are required")
        sha256(self.data_sha256)
        if any(
            type(value) is not int or value < 1
            for value in (self.outcome_horizon_days, self.research_rounds)
        ):
            raise ValueError("positive integer outcome horizon and round count are required")
        if len(self.outer) < 2:
            raise ValueError("multiple chronological outer blocks are required")
        windows = (self.training, self.inner, *self.outer, self.final)
        for window in windows:
            if any(stamp.weekday() or stamp != stamp.normalize() for stamp in window.bounds):
                raise ValueError("calendar boundaries must be Monday midnight UTC")
        gap = pd.Timedelta(days=max(7, self.outcome_horizon_days))
        for before, after in (
            (self.training, self.inner),
            (self.inner, self.outer[0]),
            (self.outer[-1], self.final),
        ):
            if before.bounds[1] + gap > after.bounds[0]:
                raise ValueError("research, selection and final stages require an outcome gap")
        if any(a.bounds[1] != b.bounds[0] for a, b in zip(self.outer, self.outer[1:])):
            raise ValueError("outer blocks must describe one contiguous chronological path")
        for exposure in self.exposures:
            # Market/time scope survives a changed generation hash or renamed edition.
            if exposure.market == self.market and any(
                exposure.window.overlaps(window) for window in (*self.outer, self.final)
            ):
                raise ValueError("known exposure overlaps reserved selection or final evidence")

    @classmethod
    def from_dict(cls, value):
        fields = dict(value)
        for name in ("training", "inner", "final"):
            fields[name] = Interval(**fields[name])
        fields["outer"] = tuple(Interval(**window) for window in fields["outer"])
        fields["exposures"] = tuple(
            Exposure(**(exposure | {"window": Interval(**exposure["window"])}))
            for exposure in fields["exposures"]
        )
        return cls(**fields)

    @property
    def identity(self):
        return digest(dataclasses.asdict(self))

    def require_prospective_freeze(self, frozen_at):
        if utc(frozen_at) >= self.outer[0].bounds[0]:
            raise ValueError("sources must freeze before the first prospective outer observation")


def training_mask(outcomes, *, fit_time, horizon_days, next_block_start=None):
    """Reuse the inherited outcome purger with an explicit UTC fit boundary and V10 gap."""
    fit_time = utc(fit_time)
    if next_block_start is not None:
        next_block_start = utc(next_block_start)
        if fit_time > next_block_start:
            raise ValueError("a fit cannot occur after its evaluation boundary")
    return _training_mask(
        outcomes,
        fit_time=fit_time,
        horizon_days=horizon_days,
        next_block_start=next_block_start,
    )
