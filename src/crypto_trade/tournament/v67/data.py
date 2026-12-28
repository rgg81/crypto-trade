"""V67's two markets as ordinary V9 generations: spot 2017-2020 and futures 2020-2026."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v66 import data as base


def bridged(quote_volume: np.ndarray) -> np.ndarray:
    """An hour that is missing on the whole exchange counts as no volume, not as missing data.

    Without this one such hour empties the next week's list: the rule wants complete days.
    """

    volume = quote_volume.copy()
    for row in np.flatnonzero(np.isnan(volume).all(axis=1)):
        if row:
            volume[row] = np.where(np.isfinite(volume[row - 1]), 0.0, np.nan)
    return volume


def spot(folder: Path, out_root: Path, start: pd.Timestamp, end: pd.Timestamp) -> str:
    """V66's spot market with the weekly lists of ``bridged`` volumes; the 40 largest coins."""

    original = base.weekly_list
    base.weekly_list = lambda hours, symbols, volume, *rest: original(
        hours, symbols, bridged(volume), *rest
    )
    try:
        return base.spot(folder, out_root, start, end)["top"]
    finally:
        base.weekly_list = original
