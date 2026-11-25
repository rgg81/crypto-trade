"""Organizer implementation of embargoed training views; never copied into the SDK."""

from __future__ import annotations

import numpy as np
import pandas as pd

from .partitions import training_mask
from .policy import POLICY
from .sdk.api import BAR_FIELDS
from .sdk.rpc import encode_answer


class HostTrainingView:
    def __init__(
        self,
        store,
        *,
        fit_time,
        training_start,
        warmup_start,
        horizon_days=7,
        transform=None,
        runtime=POLICY.runtime,
    ):
        if type(horizon_days) is not int or horizon_days < 1:
            raise ValueError("positive label horizon required")
        self.store = store
        self.runtime = runtime
        self.transform = transform
        self.view = store.with_transform(transform) if transform is not None else store
        self.shift = (
            pd.Timedelta(0) if transform is None or transform.shift is None else transform.shift
        )
        self.rename = (
            {} if transform is None or transform.rename is None else dict(transform.rename)
        )
        self.fit_time = pd.Timestamp(fit_time)
        self.start = pd.Timestamp(training_start)
        self.history_start = pd.Timestamp(warmup_start)
        self.end = self.fit_time - pd.Timedelta(days=max(7, horizon_days))
        self.horizon_days = horizon_days
        if self.history_start > self.start or self.start >= self.end or self.end >= self.fit_time:
            raise ValueError("invalid causal training interval")
        # The ordering contains only symbols already exposed at the embargoed cutoff.
        self.symbols = tuple(s for s in store.symbols if s in store.exposed_symbols(self.end))
        self.metadata = {
            "symbols": [self.rename.get(s, s) for s in self.symbols],
            "fit_time": (self.fit_time + self.shift).isoformat(),
            "start": (self.start + self.shift).isoformat(),
            "end": (self.end + self.shift).isoformat(),
            "horizon_days": horizon_days,
            "history_hours": int((self.end - self.history_start) / pd.Timedelta(hours=1)),
        }

    def answer(self, kind, args):
        if kind == "training_labels":
            if args:
                raise ValueError("labels have no caller-selected horizon")
            return encode_answer(self.labels())
        if kind != "training_bars" or set(args) != {"field", "hours", "symbols"}:
            raise ValueError("unknown training request")
        field, hours = args["field"], args["hours"]
        if (
            field not in BAR_FIELDS
            or type(hours) is not int
            or not 0 < hours <= self.metadata["history_hours"]
        ):
            raise ValueError("training request exceeds declared scope")
        reverse = {new: old for old, new in self.rename.items()}
        symbols = (
            self.symbols
            if args["symbols"] is None
            else tuple(reverse.get(s, s) for s in args["symbols"])
        )
        if (
            not symbols
            or len(set(symbols)) != len(symbols)
            or not set(symbols) <= set(self.symbols)
        ):
            raise ValueError("training symbol not exposed")
        if hours * len(symbols) > self.runtime.max_rows_per_request:
            raise ValueError("training row ceiling exceeded")
        index = pd.date_range(
            self.end - pd.Timedelta(hours=hours), periods=hours, freq="h", unit="us"
        )
        mapped = [self.rename.get(s, s) for s in symbols]
        chunks = []
        for first in range(0, hours, self.runtime.max_lookback_hours):
            count = min(self.runtime.max_lookback_hours, hours - first)
            end = index[first] + pd.Timedelta(hours=count)
            exposed = self.store.exposed_symbols(end)
            visible = [self.rename.get(s, s) for s in symbols if s in exposed]
            if visible:
                frame = self.view.bars(field, end + self.shift, count, visible).reindex(
                    columns=mapped
                )
            else:
                frame = pd.DataFrame(
                    np.nan, index=index[first : first + count] + self.shift, columns=mapped
                )
            chunks.append(frame)
        return encode_answer(pd.concat(chunks))

    def labels(self):
        rows = []
        horizon = pd.Timedelta(days=self.horizon_days)
        for when in pd.date_range(self.start, self.end, freq="W-MON", unit="us"):
            end = when + horizon
            if end > self.end:
                continue
            members = [m.symbol for m in self.store.membership(when) if m.symbol in self.symbols]
            if not members:
                continue
            names = [self.rename.get(s, s) for s in members]
            firsts = self.view.bars("close", when + self.shift, 1, names).iloc[-1]
            lasts = self.view.bars("close", end + self.shift, 1, names).iloc[-1]
            for name in names:
                first, last = firsts[name], lasts[name]
                if np.isfinite(first) and first > 0 and np.isfinite(last) and last > 0:
                    rows.append(
                        (
                            when + self.shift,
                            end + self.shift,
                            end + self.shift,
                            name,
                            last / first - 1,
                        )
                    )
        frame = pd.DataFrame(rows, columns=["start", "end", "available_time", "symbol", "target"])
        for column in ("start", "end", "available_time"):
            frame[column] = pd.to_datetime(frame[column], utc=True).astype("datetime64[us, UTC]")
        if not frame.empty:
            frame = frame.loc[
                training_mask(
                    frame,
                    fit_time=self.fit_time + self.shift,
                    horizon_days=self.horizon_days,
                    next_block_start=self.fit_time + self.shift,
                )
            ].reset_index(drop=True)
        return frame
