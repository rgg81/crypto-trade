"""How V66's rules behave for fields of known skill, simulated with the real verdict code.

    taskset -c 0,19 uv run python tools/v66_pass_rates.py          # print
    taskset -c 0,19 uv run python tools/v66_pass_rates.py --write  # store in design.json

Daily returns have fat tails (Student t, 4 degrees) and 10% yearly volatility. The two groups of the
hidden era correlate 0.56, as V65's final book did on its two groups. No volatility clusters.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from crypto_trade.tournament.v66 import design, verdict

BOOKS, FIELDS, TEAMS, CORRELATION = 3000, 4000, 12, 0.56
SKILLS = {"none": (0.0, 0.0), "a quarter": (0.25, 0.6), "half": (0.5, 0.6), "strong": (0.4, 0.9)}


def _noise(rng: np.random.Generator, *shape: int) -> np.ndarray:
    return rng.standard_t(4, shape) / 2**0.5


def proof_rate(sharpe: float) -> dict[str, float]:
    """Verdicts of the hidden era for a final book of this true Sharpe ratio."""

    rng = np.random.default_rng(66)
    period = design.load()["calendar"]["era"]
    days = pd.date_range(period["start"], period["end"], freq="D", inclusive="left")
    kinds = np.resize(np.repeat([-0.20, 0.0, 0.25, -0.20], 91), len(days))
    basket = pd.Series(np.where(np.arange(len(days)) % 91, 0.0, kinds), days)
    ends = days + pd.Timedelta(days=1)
    counts: dict[str, int] = {}
    for _ in range(BOOKS):
        shared = _noise(rng, len(days)) * CORRELATION**0.5
        own = _noise(rng, 2, len(days)) * (1 - CORRELATION) ** 0.5
        returns = 0.10 / 365**0.5 * (shared + own + sharpe / 365**0.5)
        equity = pd.Series((1 + returns).cumprod(axis=1).mean(axis=0), ends)
        found = verdict.proof(equity, basket, volatility=0.10)["verdict"]
        counts[found] = counts.get(found, 0) + 1
    names = ("proven there", "positive", "failed")
    return {name: round(counts.get(name, 0) / BOOKS, 3) for name in names}


def field_result(skill: str) -> dict[str, dict[str, float]]:
    """The final book's true Sharpe ratio under several ways to choose it."""

    rng = np.random.default_rng(66)
    period = design.load()["calendar"]["hidden"]
    years = (pd.Timestamp(period["end"]) - pd.Timestamp(period["start"])).days / 365
    share, level = SKILLS[skill]
    true = np.where(rng.random((FIELDS, TEAMS)) < share, level, 0.0)
    measured = true + rng.normal(size=true.shape) / years**0.5
    rank = np.argsort(np.argsort(-measured, axis=1), axis=1)
    rules = {f"best {k}": (rank < k) * (measured > 0.0) for k in (1, 3, 6)}
    rules |= {"all that pass": measured > 0, "V66: by unique Sharpe": np.maximum(measured, 0)}
    found = {}
    for name, size in rules.items():
        size = size.astype(float)
        some = size.sum(axis=1) > 0
        value = (size * true).sum(axis=1)[some] / np.sqrt((size**2).sum(axis=1)[some])
        found[name] = round(float(value.mean()), 2)
    return found


def main() -> None:
    sharpes = (-0.5, 0.0, 0.5, 1.0, 1.5)
    with ProcessPoolExecutor(2) as pool:
        proofs = dict(zip(map(str, sharpes), pool.map(proof_rate, sharpes)))
        chosen = dict(zip(SKILLS, pool.map(field_result, SKILLS)))
    rates = {"hidden_era": proofs, "true_sharpe_of_the_final_book": chosen}
    print(json.dumps(rates, indent=1))
    if "--write" in sys.argv:
        path = design.HOME / "design.json"
        value = json.loads(path.read_text()) | {"pass_rates": rates}
        path.write_text(json.dumps(value, indent=2) + "\n")


if __name__ == "__main__":
    main()
