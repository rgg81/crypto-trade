"""Historical allocation and exposure disclosure, without opening strategy performance."""

from __future__ import annotations

import dataclasses

import pandas as pd

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v10.plan import Exposure, Interval, sha256, training_mask, utc


@dataclasses.dataclass(frozen=True)
class Plan:
    schema: str
    market: str
    calendar_rule: str
    data_sha256: str | None
    training: Interval
    inner: Interval
    holdout: Interval
    catchup: Interval
    outcome_horizon_days: int = 7
    research_rounds: int = 2
    exposures: tuple[Exposure, ...] = ()

    def __post_init__(self):
        if self.schema != "top40-v11-plan-v1" or self.market != "binance-usdm":
            raise ValueError("an explicit V11 historical plan is required")
        if not isinstance(self.calendar_rule, str) or not self.calendar_rule.strip():
            raise ValueError("the calendar allocation rule is required")
        if self.data_sha256 is not None:
            sha256(self.data_sha256)
            if self.data_sha256 == "0" * 64:
                raise ValueError("a placeholder cannot bind a market generation")
        if self.research_rounds != 2 or type(self.research_rounds) is not int:
            raise ValueError("V11 has two research rounds")
        if type(self.outcome_horizon_days) is not int or not 1 <= self.outcome_horizon_days <= 7:
            raise ValueError("V11 outcome horizons must fit the seven-day maturity gaps")
        windows = (self.training, self.inner, self.holdout, self.catchup)
        for window in windows:
            if any(stamp.weekday() or stamp != stamp.normalize() for stamp in window.bounds):
                raise ValueError("calendar boundaries must be Monday midnight UTC")
        for before, after in zip(windows, windows[1:]):
            if before.bounds[1] + pd.Timedelta(days=7) != after.bounds[0]:
                raise ValueError("research, holdout and catch-up require explicit seven-day gaps")
        for window, weeks in ((self.inner, 52), (self.holdout, 52), (self.catchup, 13)):
            if window.bounds[1] - window.bounds[0] != pd.Timedelta(weeks=weeks):
                raise ValueError("V11 requires 52 development, 52 holdout and 13 catch-up weeks")
        if self.catchup.bounds[1] > pd.Timestamp.now(tz="UTC"):
            raise ValueError("V11 holdout and catch-up must already exist in historical data")
        for exposure in self.exposures:
            if not isinstance(exposure, Exposure):
                raise ValueError("exposure entries must preserve their original evidence")

    @classmethod
    def from_dict(cls, value):
        fields = dict(value)
        for name in ("training", "inner", "holdout", "catchup"):
            fields[name] = Interval(**fields[name])
        fields["exposures"] = tuple(
            Exposure(**(entry | {"window": Interval(**entry["window"])}))
            for entry in fields.get("exposures", ())
        )
        return cls(**fields)

    @classmethod
    def default(cls, *, data_sha256=None, exposures=()):
        def interval(start, end):
            return Interval(start + "T00:00:00Z", end + "T00:00:00Z")

        return cls(
            schema="top40-v11-plan-v1",
            market="binance-usdm",
            calendar_rule="Existing history; 52-week holdout then 13-week catch-up; UTC Mondays",
            data_sha256=data_sha256,
            training=interval("2021-10-04", "2024-07-08"),
            inner=interval("2024-07-15", "2025-07-14"),
            holdout=interval("2025-07-21", "2026-07-20"),
            catchup=interval("2026-07-27", "2026-10-26"),
            exposures=tuple(exposures),
        )

    @property
    def identity(self):
        return digest(dataclasses.asdict(self))

    @property
    def outer(self):
        start = self.holdout.bounds[0]
        return tuple(
            Interval(
                (start + pd.Timedelta(weeks=13 * n)).isoformat(),
                (start + pd.Timedelta(weeks=13 * (n + 1))).isoformat(),
            )
            for n in range(4)
        )

    @property
    def final(self):
        return self.catchup

    @property
    def warmup_start(self):
        return self.training.bounds[0]

    def require_coverage(self, manifest):
        if (
            utc(manifest["start"]) > self.warmup_start
            or utc(manifest["end"]) < self.catchup.bounds[1]
        ):
            raise ValueError("existing data must cover research, holdout and catch-up")
        files = manifest.get("files", {})
        for name in ("hours.npy", "funding.parquet", "membership.parquet"):
            item = files.get(name, {})
            if item.get("min_time") is None or item.get("max_time") is None:
                raise ValueError("required historical feed coverage is missing: " + name)
        if (
            utc(files["membership.parquet"]["min_time"]) > self.inner.bounds[0]
            or utc(files["membership.parquet"]["max_time"])
            < self.catchup.bounds[1] - pd.Timedelta(weeks=1)
            or utc(files["funding.parquet"]["max_time"])
            < self.catchup.bounds[1] - pd.Timedelta(hours=8)
        ):
            raise ValueError("universe or funding coverage does not reach catch-up")

    def configuration_horizon(self, configuration):
        training = configuration.get("training", {})
        if not isinstance(training, dict):
            raise ValueError("training configuration must be an object")
        horizon = training.get("horizon_days", self.outcome_horizon_days)
        if type(horizon) is not int or not 1 <= horizon <= self.outcome_horizon_days:
            raise ValueError("label horizon exceeds the sealed maturity contract")
        refit = training.get("refit_weeks", 13)
        if type(refit) is not int or not 1 <= refit <= 104:
            raise ValueError("causal refitting requires a bounded positive week interval")
        return horizon

    def summary(self):
        return dict(
            schema=self.schema,
            plan=self.identity,
            data_bound=self.data_sha256 is not None,
            evaluation_mode="historical_screening_then_forward",
            timezone="UTC",
            end_exclusive=True,
            calendar={
                name: dataclasses.asdict(getattr(self, name))
                for name in ("training", "inner", "holdout", "catchup")
            },
            maturity_gap_days=7,
            prior_exposure=[dataclasses.asdict(entry) for entry in self.exposures],
            cross_edition_independence=False,
            participant_sealed_periods=["holdout", "catchup"],
        )


__all__ = ["Exposure", "Interval", "Plan", "sha256", "training_mask", "utc"]
