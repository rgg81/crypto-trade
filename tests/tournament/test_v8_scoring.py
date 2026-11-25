"""Tiers, the ranking rule and the finalist walk of Top-40 V8 (spec §9; plan Task 14).

The rule the user approved, pinned case by case:

- rank by full-window net Sharpe at 2x costs, compared at three decimals;
- fewer than 4 of the 6 IS folds with a positive 1x Sharpe demotes a team to tier B, below every
  tier A team (fewer than 3 of 5 on the holdout);
- ties go to the worst-fold 2x Sharpe, then the lower 2x max drawdown, then the candidate hash;
- tier C is ruin, a strategy-linked integrity failure or, from the holdout on, more than 5 %
  invalid weeks, as the run's own summaries count them.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import math

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import metrics, scoring
from crypto_trade.tournament.v8.engine import (
    EngineConfig,
    EngineState,
    Recorder,
    SimResult,
    WeekBook,
    simulate,
)
from crypto_trade.tournament.v8.market import MarketData
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.scoring import Score, rank, score, select_finalists
from crypto_trade.tournament.v8.sdk import Book, Position
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, stage_bounds, stage_mondays

NAN = float("nan")
SHA = "a" * 64
INF_CAP = dataclasses.replace(EngineConfig.from_policy(), participation=math.inf)
IS_3_OF_6 = [0.4, -0.2, 0.3, -0.1, 0.0, 0.6]  # 0.0 is not positive
IS_4_OF_6 = [0.4, -0.2, 0.3, 0.1, 0.0, 0.6]


def _summary(
    stage=Stage.IS, *, m=1.0, sharpe=1.0, folds=None, max_dd=0.2, cagr=0.1, invalid=0, **extra
):
    """The keys ``score`` reads, shaped as ``metrics.summary`` writes them for a full-stage run
    with ``invalid`` cash weeks among the stage's Mondays."""

    bounds = fold_bounds(stage)
    folds = [0.5] * len(bounds) if folds is None else list(folds)
    days = [(end - start).days for start, end in bounds]
    weeks = len(stage_mondays(stage))
    return {
        "stage": Stage(stage).value,
        "cost_multiplier": m,
        "days": sum(days),
        "sharpe": sharpe,
        "cagr": cagr,
        "max_dd": max_dd,
        "fold_sharpes": folds,
        "fold_days": days,
        "positive_folds": metrics.positive_folds(folds),
        "weeks": weeks,
        "invalid_weeks": invalid,
        "invalid_fraction": invalid / weeks,
        "ruined": False,
        **extra,
    }


def _score(
    team="team-01",
    sha=SHA,
    *,
    stage=Stage.IS,
    s1=None,
    s2=None,
    integrity_ok=True,
    ruined=False,
    invalid_fraction=None,
) -> Score:
    s1 = _summary(stage) if s1 is None else s1
    s2 = _summary(stage, m=2.0) if s2 is None else s2
    return score(
        team,
        sha,
        s1,
        s2,
        stage=stage,
        integrity_ok=integrity_ok,
        ruined=ruined,
        invalid_fraction=invalid_fraction,
    )


def _s(team, *, tier="A", sharpe=1.0, worst=0.1, dd=0.2, sha=None) -> Score:
    return Score(
        team=team,
        candidate_sha=sha or team.encode().hex().ljust(64, "0"),
        tier=tier,
        sharpe_rank=sharpe,
        worst_fold_rank=worst,
        max_dd_rank=dd,
        positive_folds=6 if tier == "A" else 3,
        sharpe_1x=sharpe,
        cagr_1x=0.1,
        dsr=None,
        reason="" if tier == "A" else "demoted",
    )


def _never(a: str, b: str) -> bool:
    return False


# --------------------------------------------------------------------------------------------------
# tiers


def test_three_of_six_positive_is_folds_is_tier_b():
    s = _score(s1=_summary(folds=IS_3_OF_6))
    assert (s.tier, s.positive_folds) == ("B", 3)
    assert "3 of 6" in s.reason and "needs 4" in s.reason


def test_four_of_six_positive_is_folds_is_tier_a():
    s = _score(s1=_summary(folds=IS_4_OF_6))
    assert (s.tier, s.positive_folds, s.reason) == ("A", 4, "")


def test_positive_folds_are_counted_on_the_1x_run():
    two_at_2x = _summary(m=2.0, folds=[0.1, -0.1, -0.2, -0.3, -0.4, 0.2])
    assert _score(s1=_summary(folds=IS_4_OF_6), s2=two_at_2x).tier == "A"
    six_at_2x = _summary(m=2.0, folds=[0.1] * 6)
    assert _score(s1=_summary(folds=IS_3_OF_6), s2=six_at_2x).tier == "B"


def test_the_holdout_needs_three_of_five_positive_folds():
    def holdout(folds):
        s1 = _summary(Stage.HOLDOUT, folds=folds)
        return _score(stage=Stage.HOLDOUT, s1=s1, s2=_summary(Stage.HOLDOUT, m=2.0))

    demoted = holdout([0.2, -0.1, 0.3, -0.4, 0.0])
    assert (demoted.tier, demoted.positive_folds) == ("B", 2)
    assert "2 of 5" in demoted.reason and "needs 3" in demoted.reason
    assert holdout([0.2, -0.1, 0.3, 0.4, -0.2]).tier == "A"


def test_ruin_is_tier_c():
    s = _score(ruined=True)
    assert (s.tier, s.reason) == ("C", "ruin")


def test_a_run_ruined_at_either_multiplier_is_ruin():
    assert _score(s1=_summary(ruined=True)).tier == "C"
    assert _score(s2=_summary(m=2.0, ruined=True)).tier == "C"


def test_an_integrity_failure_is_tier_c():
    s = _score(integrity_ok=False)
    assert s.tier == "C" and "integrity" in s.reason


def _holdout(invalid: int, **kw) -> Score:
    s1 = _summary(Stage.HOLDOUT, invalid=invalid)
    s2 = _summary(Stage.HOLDOUT, m=2.0, invalid=invalid)
    return _score(stage=Stage.HOLDOUT, s1=s1, s2=s2, **kw)


def test_more_than_five_percent_invalid_holdout_weeks_is_tier_c():
    """The holdout has 109 Mondays: 5 invalid weeks are 4.59 %, 6 are 5.50 %."""

    assert _holdout(5).tier == "A"
    over = _holdout(6)
    assert over.tier == "C"
    assert over.reason == "6 of 109 weeks invalid (5.50%), more than 5%"


def test_a_fraction_exactly_at_the_limit_is_not_more(monkeypatch):
    """No count of 109 weeks lands on 5 % exactly, so the strict comparison is pinned with the
    limit moved onto a count: 6 of 109 is not more than 6/109, 7 is."""

    runtime = dataclasses.replace(POLICY.runtime, max_invalid_week_fraction=6 / 109)
    monkeypatch.setattr(scoring, "POLICY", dataclasses.replace(POLICY, runtime=runtime))
    assert _holdout(6).tier == "A"
    assert _holdout(7).tier == "C"


def test_the_invalid_week_rule_starts_at_the_holdout():
    """On IS every week must be valid, which integrity enforces (spec §4: submit refuses an
    invalid IS week); the fraction itself is a tier rule from the holdout on."""

    s = _score(s1=_summary(invalid=78), s2=_summary(m=2.0, invalid=78))  # half of 156
    assert s.tier == "A"


def test_tier_c_comes_before_tier_b_and_names_every_cause():
    s = _score(s1=_summary(folds=IS_3_OF_6), ruined=True, integrity_ok=False)
    assert s.tier == "C"
    causes = s.reason.split("; ")
    assert causes[0] == "ruin" and "integrity" in causes[1] and len(causes) == 2


# --------------------------------------------------------------------------------------------------
# rank keys


def test_rank_keys_come_from_the_2x_run_and_cagr_from_the_1x_run():
    s1 = _summary(sharpe=2.5, folds=IS_4_OF_6, max_dd=0.1, cagr=0.3)
    s2 = _summary(m=2.0, sharpe=1.23456, folds=[0.9, 0.31234, 0.5, 0.7, 0.8, 0.6], max_dd=0.25)
    s = _score(s1=s1, s2=s2)
    assert (s.sharpe_rank, s.worst_fold_rank, s.max_dd_rank) == (1.235, 0.312, 0.25)
    assert (s.sharpe_1x, s.cagr_1x, s.positive_folds) == (2.5, 0.3, 4)


def test_rank_keys_are_rounded_before_they_are_compared():
    # 1.2344 and 1.2341 are both 1.234: the worst fold decides, not the fourth decimal
    a = _score("team-01", "1" * 64, s2=_summary(m=2.0, sharpe=1.2344, folds=[0.1] * 6))
    b = _score("team-02", "2" * 64, s2=_summary(m=2.0, sharpe=1.2341, folds=[0.2] * 6))
    assert a.sharpe_rank == b.sharpe_rank == 1.234
    assert [x.team for x in rank([a, b])] == ["team-02", "team-01"]
    # the worst folds 0.1004 and 0.1001 are both 0.100: the lower drawdown decides
    c = _score("team-03", "3" * 64, s2=_summary(m=2.0, folds=[0.1004] * 6, max_dd=0.3))
    d = _score("team-04", "4" * 64, s2=_summary(m=2.0, folds=[0.1001] * 6, max_dd=0.2))
    assert c.worst_fold_rank == d.worst_fold_rank == 0.1
    assert [x.team for x in rank([c, d])] == ["team-04", "team-03"]


def test_a_rounded_negative_zero_is_zero():
    s = _score(s2=_summary(m=2.0, sharpe=-0.0001, folds=[-0.0004] * 6))
    assert (s.sharpe_rank, s.worst_fold_rank) == (0.0, 0.0)
    assert math.copysign(1.0, s.sharpe_rank) == math.copysign(1.0, s.worst_fold_rank) == 1.0


def _is_daily(seed: int = 11, shift: float = 0.0) -> pd.Series:
    start, end = stage_bounds(Stage.IS)
    index = pd.date_range(start, end, freq="D", inclusive="left", unit="us", name="day")
    values = np.random.default_rng(seed).normal(0.0006, 0.02, len(index)) + shift
    return pd.Series(values, index=index, name="return")


def test_score_reads_the_dsr_filed_in_the_1x_summary():
    daily = _is_daily()
    record = metrics.deflated_sharpe(daily, trial_count=12, trial_sharpe_dispersion=0.4)
    s = _score(s1=_summary(sharpe=metrics.sharpe(daily), dsr=record))
    assert s.dsr == record["probability"] and 0.0 < s.dsr < 1.0
    assert _score().dsr is None
    assert _score(s1=_summary(dsr=None)).dsr is None


def test_score_refuses_a_dsr_that_is_not_the_1x_runs_own():
    daily = _is_daily()
    sharpe = metrics.sharpe(daily)
    with pytest.raises(ValueError, match="deflated_sharpe record"):
        _score(s1=_summary(sharpe=sharpe, dsr=0.97))  # a bare number is not the record
    other = metrics.deflated_sharpe(daily - 0.0002, trial_count=12, trial_sharpe_dispersion=0.4)
    with pytest.raises(ValueError, match="not computed on the 1x summary"):
        _score(s1=_summary(sharpe=sharpe, dsr=other))  # e.g. the 2x run's
    shorter = metrics.deflated_sharpe(daily.iloc[:-1], trial_count=12, trial_sharpe_dispersion=0.4)
    with pytest.raises(ValueError, match="not computed on the 1x summary"):
        _score(s1=_summary(sharpe=metrics.sharpe(daily.iloc[:-1]), dsr=shorter))
    record = metrics.deflated_sharpe(daily, trial_count=12, trial_sharpe_dispersion=0.4)
    for bad in (1.5, -0.1, NAN, None):
        with pytest.raises(ValueError, match="probability"):
            _score(s1=_summary(sharpe=sharpe, dsr=record | {"probability": bad}))


def test_a_score_is_strict_json():
    s = _score(s1=_summary(folds=IS_3_OF_6))
    payload = json.loads(json.dumps(s.as_dict(), allow_nan=False))
    assert payload["tier"] == "B" and payload["candidate_sha"] == SHA


# --------------------------------------------------------------------------------------------------
# refusals


def test_score_refuses_swapped_multipliers():
    with pytest.raises(ValueError, match="cost multiplier"):
        _score(s1=_summary(m=2.0), s2=_summary(m=1.0))


def test_score_refuses_a_partial_run():
    """The kit's one-fold eval summarises part of IS; a score needs every fold whole."""

    partial = _summary(m=2.0) | {"fold_days": [182, 182, 0, 0, 0, 0]}
    with pytest.raises(ValueError, match="fold"):
        _score(s2=partial)
    with pytest.raises(ValueError, match="fold"):
        _score(s1=_summary() | {"fold_sharpes": [0.5] * 5})


def test_score_refuses_a_summary_of_another_stage():
    with pytest.raises(ValueError, match="stage"):
        _score(s1=_summary(Stage.HOLDOUT))
    with pytest.raises(ValueError, match="fold"):
        score(
            "team-01",
            SHA,
            _summary(),
            _summary(m=2.0),
            stage=Stage.CATCHUP,
            integrity_ok=True,
            ruined=False,
            invalid_fraction=0.0,
        )


def test_score_refuses_an_inconsistent_positive_fold_count():
    with pytest.raises(ValueError, match="positive"):
        _score(s1=_summary(folds=IS_3_OF_6) | {"positive_folds": 4})


@pytest.mark.parametrize("bad", [0.0, 0.05, -0.01, 1.01, NAN, math.inf, True, "0.055"])
def test_score_refuses_a_caller_fraction_that_is_not_the_summaries(bad):
    """The summaries are the record: 6 of 109 weeks. A caller value is checked, never trusted."""

    with pytest.raises(ValueError, match="invalid_fraction"):
        _holdout(6, invalid_fraction=bad)


def test_score_accepts_the_summaries_own_fraction():
    assert _holdout(6, invalid_fraction=6 / 109).tier == "C"
    assert _holdout(0, invalid_fraction=0.0).tier == "A"
    with pytest.raises(ValueError, match="invalid_fraction"):
        _holdout(0, invalid_fraction=False)  # False == 0.0, but it is not a fraction


def test_score_refuses_summaries_that_disagree_on_the_invalid_weeks():
    """One stream of books serves both multipliers, so their invalid weeks cannot differ."""

    s1 = _summary(Stage.HOLDOUT, invalid=6)
    s2 = _summary(Stage.HOLDOUT, m=2.0, invalid=5)
    with pytest.raises(ValueError, match="invalid weeks"):
        _score(stage=Stage.HOLDOUT, s1=s1, s2=s2)


def test_score_refuses_a_run_with_a_dropped_monday():
    """A missing decision changes the denominator. Worse, a stream that lost one of 6 timed-out
    Mondays would record 5 of 108 (4.63 %, tier A) where the stage had 6 of 109 (tier C), and
    both summaries would agree on it: the count is checked against the stage's Mondays."""

    def dropped(m: float, invalid: int) -> dict:
        record = {"weeks": 108, "invalid_fraction": invalid / 108}
        return _summary(Stage.HOLDOUT, m=m, invalid=invalid) | record

    with pytest.raises(ValueError, match="Mondays"):
        _score(stage=Stage.HOLDOUT, s1=dropped(1.0, 5), s2=dropped(2.0, 5))
    with pytest.raises(ValueError, match="Mondays"):
        _score(
            stage=Stage.HOLDOUT, s1=dropped(1.0, 6), s2=_summary(Stage.HOLDOUT, m=2.0, invalid=6)
        )
    with pytest.raises(ValueError, match="Mondays"):
        _score(s2=_summary(m=2.0) | {"weeks": 157})


def test_score_refuses_an_inconsistent_invalid_record():
    understated = _summary(Stage.HOLDOUT, invalid=6) | {"invalid_fraction": 0.0}
    with pytest.raises(ValueError, match="invalid_fraction"):
        _score(stage=Stage.HOLDOUT, s1=understated, s2=_summary(Stage.HOLDOUT, m=2.0, invalid=6))
    for bad in (-1, 157, 6.0, True, None):  # IS has 156 Mondays
        with pytest.raises(ValueError, match="invalid_weeks"):
            _score(s1=_summary() | {"invalid_weeks": bad})


def test_score_refuses_flags_that_are_not_booleans():
    with pytest.raises(TypeError, match="integrity_ok"):
        _score(integrity_ok="yes")
    with pytest.raises(TypeError, match="ruined"):
        _score(ruined=1)


def test_score_refuses_non_finite_metrics():
    with pytest.raises(ValueError, match="sharpe"):
        _score(s2=_summary(m=2.0, sharpe=NAN))
    with pytest.raises(ValueError, match="cagr"):
        _score(s1=_summary(cagr=None))


@pytest.mark.parametrize(
    "field",
    [
        {"tier": "D"},
        {"sharpe_rank": NAN},
        {"worst_fold_rank": math.inf},
        {"max_dd_rank": NAN},
        {"team": ""},
        {"candidate_sha": ""},
        {"positive_folds": -1},
    ],
)
def test_a_score_refuses_values_that_would_corrupt_the_order(field):
    with pytest.raises(ValueError):
        Score(**(dataclasses.asdict(_s("team-01")) | field))


# --------------------------------------------------------------------------------------------------
# rank


def _field() -> list[Score]:
    return [
        _s("c-best", tier="C", sharpe=9.0),
        _s("b-best", tier="B", sharpe=5.0),
        _s("a-negative-small", sharpe=-0.2),
        _s("a-negative-large", sharpe=-0.5),
        _s("a-low", sharpe=0.5),
        _s("a-top", sharpe=1.5),
        _s("a-tie-best-fold", sharpe=1.2, worst=0.5),
        _s("a-tie-low-dd", sharpe=1.2, worst=0.3, dd=0.1),
        # the same sharpe, worst fold and drawdown: the candidate hash decides, not the team name
        _s("team-09", sharpe=1.2, worst=0.3, dd=0.2, sha="1" * 64),
        _s("team-02", sharpe=1.2, worst=0.3, dd=0.2, sha="2" * 64),
    ]


EXPECTED = [
    "a-top",
    "a-tie-best-fold",
    "a-tie-low-dd",
    "team-09",
    "team-02",
    "a-low",
    "a-negative-small",
    "a-negative-large",
    "b-best",
    "c-best",
]


def test_rank_orders_by_tier_then_sharpe_worst_fold_drawdown_and_hash():
    assert [s.team for s in rank(list(reversed(_field())))] == EXPECTED


def test_rank_does_not_depend_on_the_input_order():
    field = _field()
    for seed in range(5):
        shuffled = [field[i] for i in np.random.default_rng(seed).permutation(len(field))]
        assert [s.team for s in rank(shuffled)] == EXPECTED


def test_rank_refuses_a_team_twice():
    with pytest.raises(ValueError, match="team-01"):
        rank([_s("team-01"), _s("team-01", sharpe=2.0)])


# --------------------------------------------------------------------------------------------------
# finalists


def test_select_finalists_stops_at_k():
    ranked = rank([_s(f"team-{i:02d}", sharpe=2.0 - i / 10) for i in range(1, 9)])
    finalists = select_finalists(ranked, _never, k=POLICY.scoring.finalists)
    assert [s.team for s in finalists] == [f"team-{i:02d}" for i in range(1, 7)]


def test_select_finalists_skips_a_near_duplicate_of_a_chosen_finalist():
    ranked = rank([_s(f"team-{i:02d}", sharpe=2.0 - i / 10) for i in range(1, 5)])
    pairs = {frozenset({"team-01", "team-02"})}

    def near(a: str, b: str) -> bool:
        return frozenset({a, b}) in pairs

    assert [s.team for s in select_finalists(ranked, near, k=3)] == [
        "team-01",
        "team-03",
        "team-04",
    ]


def test_a_near_duplicate_of_a_skipped_team_is_still_eligible():
    """team-02 is skipped as a near-duplicate of team-01; team-03 resembles only team-02, which is
    not a finalist, so team-03 is chosen."""

    ranked = rank([_s(f"team-{i:02d}", sharpe=2.0 - i / 10) for i in range(1, 5)])
    pairs = {frozenset({"team-01", "team-02"}), frozenset({"team-02", "team-03"})}

    def near(a: str, b: str) -> bool:
        return frozenset({a, b}) in pairs

    assert [s.team for s in select_finalists(ranked, near, k=2)] == ["team-01", "team-03"]


def test_select_finalists_skips_tier_c_and_keeps_the_quorum_below_k():
    ranked = rank(
        [
            _s("team-01"),
            _s("team-02", tier="B", sharpe=3.0),
            _s("team-03", tier="C", sharpe=4.0),
            _s("team-04", tier="C", sharpe=0.1),
        ]
    )
    finalists = select_finalists(ranked, _never, k=POLICY.scoring.finalists)
    assert [s.team for s in finalists] == ["team-01", "team-02"]
    assert select_finalists(rank([_s("team-03", tier="C")]), _never, k=6) == []


def test_select_finalists_refuses_an_unranked_list_and_a_bad_k():
    ranked = rank([_s("team-01", sharpe=2.0), _s("team-02", sharpe=1.0)])
    with pytest.raises(ValueError, match="rank"):
        select_finalists(list(reversed(ranked)), _never, k=2)
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="k"):
            select_finalists(ranked, _never, k=bad)


# --------------------------------------------------------------------------------------------------
# from engine results to a score


def _result(daily: pd.Series, *, m: float) -> SimResult:
    """A run whose equity followed ``daily``: marks inside day d sit at E(d + 1)."""

    equity = 100_000.0 * np.concatenate(([1.0], np.cumprod(1.0 + daily.to_numpy())))
    hours = pd.date_range(
        daily.index[0] + pd.Timedelta(hours=1),
        periods=24 * len(daily),
        freq="h",
        tz="UTC",
        unit="us",
        name="time",
    )
    rec = Recorder()
    return SimResult(
        hourly_equity=pd.Series(np.repeat(equity[1:], 24), index=hours, name="equity"),
        daily_returns=daily,
        fills=rec.fills_frame(),
        events=rec.events_frame(),
        weekly_positions=rec.positions_frame(),
        final_state=EngineState(time=hours[-1], cash=float(equity[-1]), holdings={}, pending={}),
        cost_multiplier=m,
        funding=rec.funding_frame(),
    )


def _flat_market(stage: Stage) -> MarketData:
    """AAA at 100 (high 101, low 99) on every hour of ``stage``."""

    start, end = stage_bounds(stage)
    hours = pd.date_range(start, end, freq="h", inclusive="left", unit="us")
    ones = np.ones((len(hours), 1))
    return MarketData(
        hours=hours,
        symbols=("AAA",),
        open=100.0 * ones,
        high=101.0 * ones,
        low=99.0 * ones,
        close=100.0 * ones,
        quote_volume=1e12 * ones,
        traded=np.ones((len(hours), 1), dtype=bool),
        funding_hour=np.zeros(0, dtype=np.int64),
        funding_symbol=np.zeros(0, dtype=np.int64),
        funding_rate=np.zeros(0),
        funding_mark=np.zeros(0),
        exits=(),
        minutes=(),
        terminations={},
    )


def test_score_of_two_full_is_summaries():
    """Folds 0, 2 and 4 earn and folds 1, 3 and 5 lose at 1x: three of six, tier B. The rank keys
    are the 2x run's, rounded; the CAGR and the DSR beside them are the 1x run's."""

    start, end = stage_bounds(Stage.IS)
    index = pd.date_range(start, end, freq="D", inclusive="left", unit="us", name="day")
    folds = fold_bounds(Stage.IS)
    drift = np.concatenate([np.full(182, 0.003 if i % 2 == 0 else -0.003) for i in range(6)])
    noise = np.random.default_rng(5).normal(0.0, 0.01, len(index))
    daily_1x = pd.Series(drift + noise, index=index, name="return")
    daily_2x = daily_1x - 0.0002
    assert [f > 0 for f in metrics.fold_sharpes(daily_1x, folds)] == [True, False] * 3

    books = [
        WeekBook(t, "valid", Book((Position("AAA", 1.0, 0.1),))) for t in stage_mondays(Stage.IS)
    ]
    market = _flat_market(Stage.IS)
    s1, s2 = (
        metrics.summary(_result(daily, m=m), books, stage=Stage.IS, regimes=None, market=market)
        for daily, m in ((daily_1x, 1.0), (daily_2x, 2.0))
    )
    assert s1["fold_days"] == [182] * 6 and s1["weeks"] == len(books) == 156
    s1["dsr"] = metrics.deflated_sharpe(daily_1x, trial_count=30, trial_sharpe_dispersion=0.5)
    s = score(
        "team-07",
        SHA,
        s1,
        s2,
        stage=Stage.IS,
        integrity_ok=True,
        ruined=s1["ruined"] or s2["ruined"],
        invalid_fraction=s1["invalid_fraction"],
    )
    assert (s.tier, s.positive_folds) == ("B", 3)
    assert s.dsr == s1["dsr"]["probability"]
    assert s.sharpe_rank == round(metrics.sharpe(daily_2x), 3)
    assert s.worst_fold_rank == round(min(metrics.fold_sharpes(daily_2x, folds)), 3)
    assert s.max_dd_rank == metrics.max_drawdown(daily_2x)
    assert (s.sharpe_1x, s.cagr_1x) == (metrics.sharpe(daily_1x), metrics.cagr(daily_1x))
    json.dumps([s1, s2, s.as_dict()], allow_nan=False)


@pytest.mark.parametrize(("invalid", "tier"), [(5, "B"), (6, "C")])
def test_invalid_holdout_weeks_from_the_books_to_the_tier(invalid, tier):
    """End to end: timed-out holdout weeks are cash weeks in the engine, the summaries count them,
    and more than 5 % of the 109 Mondays is tier C: 6 weeks are 5.50 %, 5 are 4.59 %. A flat market
    only loses costs, so with 5 the team has no positive fold and is tier B. A caller cannot
    overrule the count."""

    mondays = stage_mondays(Stage.HOLDOUT)
    timed_out = {10 * i + 3 for i in range(invalid)}
    books = [
        WeekBook(t, "timeout", None, "wall clock", True, "timeout")
        if i in timed_out
        else WeekBook(t, "valid", Book((Position("AAA", 1.0, 0.1),)))
        for i, t in enumerate(mondays)
    ]
    market = _flat_market(Stage.HOLDOUT)
    start, end = stage_bounds(Stage.HOLDOUT)
    s1, s2 = (
        metrics.summary(
            simulate(books, market, start=start, end=end, cost_multiplier=m, config=INF_CAP),
            books,
            stage=Stage.HOLDOUT,
            regimes=None,
            market=market,
        )
        for m in (1.0, 2.0)
    )
    assert (s1["weeks"], s1["invalid_weeks"], s2["invalid_weeks"]) == (109, invalid, invalid)
    kwargs = {"stage": Stage.HOLDOUT, "integrity_ok": True, "ruined": False}
    s = score("team-05", SHA, s1, s2, **kwargs)
    assert s.tier == tier
    assert ("weeks invalid" in s.reason) == (tier == "C")
    assert s.positive_folds == 0
    with pytest.raises(ValueError, match="invalid_fraction"):
        score("team-05", SHA, s1, s2, invalid_fraction=0.0, **kwargs)


def test_rank_reorders_scores_built_by_score():
    teams = {
        "team-01": (1.0, IS_4_OF_6),
        "team-02": (2.0, IS_3_OF_6),  # best Sharpe, but tier B
        "team-03": (1.5, IS_4_OF_6),
    }
    scores = [
        _score(team, f"{i}" * 64, s1=_summary(folds=folds), s2=_summary(m=2.0, sharpe=sharpe))
        for i, (team, (sharpe, folds)) in enumerate(teams.items(), start=1)
    ]
    assert [s.team for s in rank(scores)] == ["team-03", "team-01", "team-02"]
    for perm in itertools.permutations(scores):
        assert rank(perm) == rank(scores)
