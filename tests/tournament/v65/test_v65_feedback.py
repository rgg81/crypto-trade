"""Feedback: the right numbers per condition, and every problem is named."""

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v65 import feedback, verdict

DAYS = pd.date_range("2021-01-18", periods=3 * verdict.BLOCK_DAYS, freq="D", tz="UTC")


def result(**changed):
    noise = np.tile([0.006, -0.005], len(DAYS))[: len(DAYS)]
    noise[: verdict.BLOCK_DAYS] -= 0.002  # loses in the first quarter
    report = dict(
        maximum_hourly_drawdown=0.09, halted=False, annualized_one_way_turnover=9.0,
        annualized_fill_cost_fraction=0.02, maximum_absolute_net_exposure=0.3,
        maximum_declared_net_exposure=0.2, market_beta=None, maximum_symbol_gross_share=0.1,
        mean_effective_breadth=15.0, invalid_decisions=0,
    )  # fmt: skip
    safety = {"valid replay": True, "net exposure": True}
    return dict(daily=pd.Series(noise, DAYS), report=report | changed, safety=safety)


def basket():
    quarter = [(1 + move) ** (1 / verdict.BLOCK_DAYS) - 1 for move in (-0.4, 0.5, 0.0)]
    return pd.Series(np.repeat(quarter, verdict.BLOCK_DAYS), DAYS)


def test_each_quarter_counts_in_its_own_condition():
    m = feedback.measure(result(), basket())
    assert [q["condition"] for q in m["quarters"]] == ["crash", "rally", "flat"]
    assert m["quarters"][0]["coins"] == pytest.approx(-0.4)
    assert m["conditions"]["crash"]["sharpe"] < 0 < m["conditions"]["rally"]["sharpe"]
    # the loss is scaled to 10% volatility, as in the hidden exam
    raw = (1 + result()["daily"].iloc[:91] * 0.10 / m["volatility"]).prod() - 1
    assert m["conditions"]["crash"]["total"] == pytest.approx(raw)
    assert m["failed"] == ["loss in crash"]


def test_the_text_names_every_problem_and_every_reference():
    broken = result(halted=True, invalid_decisions=3)
    broken["safety"]["net exposure"] = False
    broken["daily"] *= 3
    m = feedback.measure(broken, basket()) | {"round": 2}
    text = feedback.text([m | {"round": 1}, m], {"carry": m}, ["2022-05-09: ValueError: x"])
    for part in (
        "net exposure", "loss in crash", "aim for 10%", "15% drawdown", "3 weeks", "ValueError: x",
        "round 1", "round 2", "| carry |",
    ):  # fmt: skip
        assert part in text, part


def test_a_book_that_never_trades_is_measured_too():
    idle = result()
    idle["daily"] *= 0.0
    m = feedback.measure(idle, basket()) | {"round": 1}
    assert m["sharpe"] == 0 and m["volatility"] == 0
    assert "Volatility is 0.0%" in feedback.text([m], {})


def test_the_basket_must_cover_the_same_days():
    with pytest.raises(ValueError, match="basket"):
        feedback.measure(result(), basket().iloc[1:])
