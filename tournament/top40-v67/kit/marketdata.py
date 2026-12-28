"""The raw tables of one market, "spot" or "futures"."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

BAR_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trades",
    "taker_buy_volume",
    "taker_buy_quote_volume",
)


class MarketData:
    def __init__(self, market="futures", root=None):
        self.root = Path(root or os.environ.get("MARKET_DATA", "/work/data")) / market
        self.symbols = tuple(json.loads((self.root / "symbols.json").read_text()))
        values = np.load(self.root / "hours.npy", allow_pickle=False)
        self.hours = pd.to_datetime(values, unit="us", utc=True).as_unit("us")

    def panel(self, field, *, frequency="1h"):
        """One bar field for all coins, 23 MB on spot, 52 on futures; ``frequency="1D"`` is less."""

        if field not in BAR_FIELDS:
            raise ValueError("unknown bar field")
        values = np.load(self.root / "bars" / f"{field}.npy", allow_pickle=False)
        frame = pd.DataFrame(values, index=self.hours, columns=self.symbols)
        if frequency != "1h":
            how = {"open": "first", "high": "max", "low": "min"}.get(field, "last")
            if "volume" in field or field == "trades":
                how = "sum"
            frame = frame.resample(frequency, label="right", closed="left").agg(how)
        return frame

    def notices(self):
        return pd.read_parquet(self.root / "notices.parquet")

    def funding(self):
        return pd.read_parquet(self.root / "funding.parquet")

    def membership(self):
        return pd.read_parquet(self.root / "membership.parquet")
