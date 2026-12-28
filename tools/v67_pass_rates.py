"""How often V67's rules would be right: 12 simulated teams, two years pick, six months test.

    uv run python tools/v67_pass_rates.py      # a few seconds

Daily returns are normal, with a correlation of 0.15 and 10% volatility. The holdout has
3 crash, 1 rally and 4 flat quarters, as in 2024-07 to 2026-06.
"""

import numpy as np

HOLDOUT, CATCHUP, YEAR, VOLATILITY, SHARED = 728, 182, 365, 0.10, 0.15
CONDITION = np.repeat(list("frcffccf"), 91)
FIELDS = {
    "No team has skill": [0.0] * 12,
    "3 of 12 teams have a true Sharpe of 0.7": [0.7] * 3 + [0.0] * 9,
    "3 of 12 teams have 1.0": [1.0] * 3 + [0.0] * 9,
    "6 of 12 teams have 0.7": [0.7] * 6 + [0.0] * 6,
}


def sharpe(x):
    return x.mean(0) / x.std(0, ddof=1) * YEAR**0.5


def drawdown(x):
    path = np.cumprod(1 + x)
    return (1 - path / np.maximum(np.maximum.accumulate(path), 1)).max()


def tournament(rng, true) -> tuple[float, float, bool]:
    """The final book's catchup Sharpe, its t-value over both periods, and whether it is safe."""

    size = (HOLDOUT + CATCHUP, len(true))
    noise = rng.standard_normal(size) * (1 - SHARED) ** 0.5
    noise += rng.standard_normal((size[0], 1)) * SHARED**0.5
    daily = np.asarray(true) * VOLATILITY / YEAR + noise * VOLATILITY / YEAR**0.5
    share = np.maximum(sharpe(daily[:HOLDOUT]), 0)
    if not share.any():
        return -9.0, -9.0, False
    book = daily @ share
    book *= VOLATILITY / YEAR**0.5 / book[:HOLDOUT].std()
    losses = [np.prod(1 + book[:HOLDOUT][CONDITION == c]) - 1 for c in "crf"]
    safe = min(losses) > -0.075 and drawdown(book) < 0.15
    return sharpe(book[HOLDOUT:]), sharpe(book) * (len(book) / YEAR) ** 0.5, safe


def main(times: int = 1500) -> None:
    rng, luck = np.random.default_rng(67), None
    for name, true in FIELDS.items():
        catchup, t, safe = np.array([tournament(rng, true) for _ in range(times)]).T
        luck = np.quantile(t, 0.95) if luck is None else luck  # the first field has no skill
        positive, proven = catchup > 0, (catchup > 0) & (t > luck) & (safe > 0)
        shares = proven.mean(), (positive & ~proven).mean(), (~positive).mean()
        print(f"| {name} |", " | ".join(f"{x:.0%}" for x in shares), "|", flush=True)
    print(f"line of luck: t = {luck:.2f}")


if __name__ == "__main__":
    main()
