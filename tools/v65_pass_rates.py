"""How often a book of known skill passes V65's rules, simulated with the real verdict code.

    taskset -c 0,1 uv run python tools/v65_pass_rates.py          # print
    taskset -c 0,1 uv run python tools/v65_pass_rates.py --write  # store in design.json

Daily returns have fat tails (Student t, 4 degrees) and 10% yearly volatility. The two exams
correlate 0.17, as measured for a simple momentum signal. No volatility clusters are simulated.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from crypto_trade.tournament.v65 import design, verdict

BOOKS = 4000
CORRELATION = 0.17
DAYS = pd.date_range("2025-01-06", periods=verdict.HOLDOUT_DAYS, tz="UTC")
# The holdout's 13-week blocks: crash, flat, rally, crash, crash, flat, rally, crash.
BLOCKS = np.repeat([-0.20, 0.0, 0.25, -0.20, -0.20, 0.0, 0.25, -0.20], verdict.BLOCK_DAYS)
BASKET = pd.Series(np.where(np.arange(len(DAYS)) % verdict.BLOCK_DAYS, 0.0, BLOCKS), DAYS)


def _tails(rng: np.random.Generator) -> np.ndarray:
    return rng.standard_t(4, len(DAYS)) / 2**0.5


def _daily(sharpe: float, noise: np.ndarray) -> pd.Series:
    return pd.Series(0.10 / 365**0.5 * (noise + sharpe / 365**0.5), DAYS)


def _advances(sharpe: float, rng: np.random.Generator) -> bool:
    common = _tails(rng) * CORRELATION**0.5
    exam_a, exam_b = (
        _daily(sharpe, common + _tails(rng) * (1 - CORRELATION) ** 0.5) for _ in range(2)
    )
    equity = np.r_[1.0, (1 + exam_a).cumprod()]
    drawdown = (1 - equity / np.maximum.accumulate(equity)).max()
    return verdict.screen(
        exam_a,
        exam_b,
        basket=BASKET,
        safety={"drawdown": drawdown < verdict.MAXIMUM_DRAWDOWN},
        visible_volatility=0.10,
        start=DAYS[0],
    )["advances"]


def holdout_rate(sharpe: float) -> float:
    rng = np.random.default_rng(65)
    return float(np.mean([_advances(sharpe, rng) for _ in range(BOOKS)]))


def catchup_rates(sharpe: float) -> tuple[float, float]:
    """Still running after week 26, and confirmed at week 104. Leaves out the 15% loss stop."""

    rng = np.random.default_rng(66)
    states = [verdict.catchup(_daily(sharpe, _tails(rng)), halted=False) for _ in range(BOOKS)]
    return 1 - states.count("failed") / BOOKS, states.count("confirmed") / BOOKS


def main() -> None:
    holdout, catchup = (-0.5, 0.0, 0.5, 1.0, 1.5), (0.0, 0.5, 1.0, 1.5, 2.0)
    with ProcessPoolExecutor(2) as pool:
        screened = pool.map(holdout_rate, holdout)
        tested = list(pool.map(catchup_rates, catchup))
        rates = {
            "books_per_level": BOOKS,
            "advances_from_holdout": {str(s): round(r, 3) for s, r in zip(holdout, screened)},
            "running_after_week_26": {str(s): round(r[0], 3) for s, r in zip(catchup, tested)},
            "confirmed_at_week_104": {str(s): round(r[1], 3) for s, r in zip(catchup, tested)},
        }
    print(json.dumps(rates, indent=2))
    if "--write" in sys.argv:
        path = design.ROOT / design.DESIGN
        value = json.loads(path.read_text()) | {"pass_rates": rates}
        path.write_text(json.dumps(value, indent=2) + "\n")


if __name__ == "__main__":
    main()
