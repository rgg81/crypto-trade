"""How often V68's rules would be right: 12 simulated teams go through the real verdict code.

    uv run python tools/v71_pass_rates.py      # about half a minute

Daily returns are normal, with a correlation of 0.15 and 10% volatility. The holdout has 3 crash,
1 rally and 4 flat quarters, the catchup one rally and one crash.
"""

import numpy as np
import pandas as pd

from crypto_trade.tournament.v71 import design, verdict

VOLATILITY, SHARED, YEAR = 0.10, 0.15, 365
QUARTER = {"c": -0.004, "r": 0.004, "f": 0.0}  # the average coin's daily return
FIELDS = {
    "no team has skill": [0.0] * 12,
    "3 of 12 teams have a Sharpe of 0.7": [0.7] * 3 + [0.0] * 9,
    "3 of 12 teams have 1.0": [1.0] * 3 + [0.0] * 9,
    "6 of 12 teams have 0.7": [0.7] * 6 + [0.0] * 6,
}


def average(part: str, quarters: str, rng) -> pd.Series:
    start, end = design.interval(design.load()["calendar"][part])
    days = pd.date_range(start, end, freq="D", inclusive="left")
    daily = np.repeat([QUARTER[q] for q in quarters], 91) + rng.normal(0, 1e-4, len(days))
    return pd.Series(daily, days)


def books(rng, true, days) -> np.ndarray:
    noise = rng.standard_normal((days, len(true))) * (1 - SHARED) ** 0.5
    noise += rng.standard_normal((days, 1)) * SHARED**0.5
    return np.asarray(true) * VOLATILITY / YEAR + noise * VOLATILITY / YEAR**0.5


def tournament(rng, true, averages, luck) -> str:
    daily, parts = books(rng, true, sum(map(len, averages))), []
    teams = [str(n) for n in range(len(true))]
    for average in averages:
        parts.append(pd.DataFrame(daily[: len(average)], average.index, teams))
        daily = daily[len(average) :]
    results = {t: verdict.joins(parts[0][t], averages[0], {}, -np.inf) for t in teams}
    shares = verdict.final_book(results, dict.fromkeys(teams, VOLATILITY))
    if not shares:
        return "failed"
    periods = []
    for part, average in zip(parts, averages):
        equity = verdict.combine({t: (1 + part[t]).cumprod() for t in shares}, shares)
        returns = equity / equity.shift(fill_value=1.0) - 1
        periods.append((equity, returns, average))
    volatility = float(periods[0][1].std() * YEAR**0.5)
    return verdict.proof(*periods, volatility=volatility, luck=luck)["verdict"]


def main(times: int = 400) -> None:
    rng, value = np.random.default_rng(67), design.load()
    averages = [average("holdout", "frcffccf", rng), average("catchup", "rc", rng)]
    # The line hardly differs between fields of the same kind: the mean of five will do.
    chance = [books(rng, [0.0] * 12, sum(map(len, averages))) for _ in range(5)]
    luck = np.mean([verdict.line_of_luck(x, x, len(averages[0]), **value["luck"]) for x in chance])
    print(f"line of luck: t = {luck:.2f}\n| If in truth... | Proven | Positive | Failed |")
    for name, true in FIELDS.items():
        found = [tournament(rng, true, averages, luck) for _ in range(times)]
        shares = [found.count(v) / times for v in ("proven", "positive", "failed")]
        print(f"| {name} |", " | ".join(f"{x:.0%}" for x in shares), "|", flush=True)


if __name__ == "__main__":
    main()
