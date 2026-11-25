"""Near-duplicate metrics (spec §8.3): the weekly holdings cosine, the residual daily-return
correlation net of the reference book, the near-duplicate rule at its thresholds, and the pairwise
table the round evaluation reads.

Expected values are derived by hand in the comments, or recomputed independently of the code under
test (numpy least squares, the partial-correlation formula, ``np.corrcoef``).
"""

from __future__ import annotations

import dataclasses
import json
import math

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.policy import POLICY, Similarity
from crypto_trade.tournament.v8.sdk import Book, Position
from crypto_trade.tournament.v8.similarity import (
    PAIRWISE_COLUMNS,
    holdings_cosine,
    near_duplicate,
    pairwise,
    residual_correlation,
)

MONDAYS = pd.date_range("2021-04-05", periods=8, freq="7D", tz="UTC")
DAYS = pd.date_range("2021-04-05", periods=400, freq="D", tz="UTC", unit="us")
SYMBOLS = tuple(f"S{i:02d}USDT" for i in range(1, 41))


def _equal(symbols, sign: float = 1.0) -> dict[str, float]:
    return {s: sign / len(symbols) for s in symbols}


def _week(t, weights: dict[str, float] | None, status: str = "valid") -> WeekBook:
    book = None if weights is None else Book(tuple(Position(s, w, 0.1) for s, w in weights.items()))
    lost = status == "timeout"  # a timeout week is always lost (Task 34 polish)
    return WeekBook(t, status, book, "", lost, "timeout" if lost else "")


def _stream(books: list[dict[str, float]], mondays=MONDAYS) -> list[WeekBook]:
    return [_week(t, weights) for t, weights in zip(mondays, books, strict=True)]


def _rotating(sign: float = 1.0) -> list[dict[str, float]]:
    """Eight different ten-name books: week k holds names k .. k+9, equal weight."""

    return [_equal(SYMBOLS[k : k + 10], sign) for k in range(len(MONDAYS))]


def _random_books(seed: int, weeks: int = len(MONDAYS)) -> list[dict[str, float]]:
    rng = np.random.default_rng(seed)
    books = []
    for _ in range(weeks):
        n = int(rng.integers(10, 21))
        names = rng.choice(len(SYMBOLS), size=n, replace=False)
        raw = rng.uniform(0.5, 2.0, size=n) * rng.choice((-1.0, 1.0), size=n)
        books.append({SYMBOLS[i]: float(w) for i, w in zip(names, raw / np.abs(raw).sum())})
    return books


def _series(values, index=DAYS) -> pd.Series:
    return pd.Series(np.asarray(values, dtype=float), index=index[: len(values)])


def _ols_residual(y: np.ndarray, x: np.ndarray) -> np.ndarray:
    design = np.column_stack([np.ones_like(x), x])
    beta, *_ = np.linalg.lstsq(design, y, rcond=None)
    return y - design @ beta


# ---------------------------------------------------------------- holdings cosine


def test_identical_books_have_cosine_one():
    books = _rotating()
    assert holdings_cosine(_stream(books), _stream(books)) == 1.0
    random = _random_books(seed=3)
    assert holdings_cosine(_stream(random), _stream(random)) == 1.0


def test_opposite_books_have_cosine_minus_one():
    assert holdings_cosine(_stream(_rotating()), _stream(_rotating(sign=-1.0))) == -1.0
    random = _random_books(seed=4)
    flipped = [{s: -w for s, w in book.items()} for book in random]
    assert holdings_cosine(_stream(random), _stream(flipped)) == -1.0


def test_cosine_does_not_read_position_order_or_stops():
    books = _random_books(seed=5)
    reordered = [
        WeekBook(t, "valid", Book(tuple(Position(s, w, 0.29) for s, w in reversed(b.items()))))
        for t, b in zip(MONDAYS, books, strict=True)
    ]
    assert holdings_cosine(_stream(books), reordered) == 1.0


def test_cosine_spans_the_union_of_symbols():
    t = MONDAYS[:1]
    top10, top20 = _equal(SYMBOLS[:10]), _equal(SYMBOLS[:20])
    # dot = 10 * 0.10 * 0.05 = 0.05; |top10| = sqrt(10 * 0.01); |top20| = sqrt(20 * 0.0025)
    # cos = 0.05 / sqrt(0.1 * 0.05) = 1 / sqrt(2): the ten names only top20 holds count as zeros
    assert holdings_cosine(_stream([top10], t), _stream([top20], t)) == pytest.approx(
        1 / math.sqrt(2), abs=1e-15
    )
    half = _equal(SYMBOLS[:5] + SYMBOLS[20:25])  # shares 5 of top10's names at 0.10 each
    # dot = 5 * 0.01 = 0.05; both norms sqrt(0.1): cos = 0.5
    assert holdings_cosine(_stream([top10], t), _stream([half], t)) == pytest.approx(0.5, abs=1e-15)
    disjoint = _equal(SYMBOLS[30:40])
    assert holdings_cosine(_stream([top10], t), _stream([disjoint], t)) == 0.0


def test_cosine_is_the_mean_over_common_mondays_only():
    same, flipped = _rotating(), _rotating(sign=-1.0)
    other = _random_books(seed=6)
    # a holds Mondays 0..5, b Mondays 2..7. Common: 2, 3 (identical: +1) and 4, 5 (opposite: -1).
    a = _stream(same[:6], MONDAYS[:6])
    b = _stream([same[2], same[3], flipped[4], flipped[5], other[6], other[7]], MONDAYS[2:])
    assert holdings_cosine(a, b) == 0.0
    # Mondays only one side holds never count: a union mean with zeros would give 2/6, not 1
    b = _stream([same[2], same[3]] + other[4:6], MONDAYS[2:6])
    a = _stream(same[:4], MONDAYS[:4])
    assert holdings_cosine(a, b) == 1.0


@pytest.mark.parametrize("status", ["invalid", "error", "timeout"])
def test_cash_weeks_are_skipped_not_scored(status):
    books = _rotating()
    b = _stream(books)
    a = _stream(books)
    # weeks 1 and 2 of a are cash weeks: skipped, so the mean stays 1 (a zero would pull it down)
    a[1] = _week(MONDAYS[1], None, status)
    a[2] = dataclasses.replace(
        _week(MONDAYS[2], None, status),
        book=Book(tuple(Position(s, -w, 0.1) for s, w in books[2].items())),
    )
    assert holdings_cosine(a, b) == 1.0
    assert holdings_cosine(b, a) == 1.0


def test_cosine_without_a_common_valid_week_is_none():
    books = _rotating()
    assert holdings_cosine(_stream(books[:4], MONDAYS[:4]), _stream(books[4:], MONDAYS[4:])) is None
    cash = [_week(t, None, "error") for t in MONDAYS]
    assert holdings_cosine(cash, _stream(books)) is None
    assert holdings_cosine([], _stream(books)) is None
    assert holdings_cosine([], []) is None


def test_cosine_is_symmetric_and_free_of_week_order():
    a, b = _stream(_random_books(seed=7)), _stream(_random_books(seed=8))
    forward = holdings_cosine(a, b)
    assert forward is not None and -1.0 < forward < 1.0
    assert holdings_cosine(b, a) == forward
    assert holdings_cosine(list(reversed(a)), b[3:] + b[:3]) == forward
    # independent recomputation: per-week cosine with numpy on the union of symbols, then the mean
    expected = []
    for wa, wb in zip(_random_books(seed=7), _random_books(seed=8), strict=True):
        names = sorted(set(wa) | set(wb))
        va = np.array([wa.get(s, 0.0) for s in names])
        vb = np.array([wb.get(s, 0.0) for s in names])
        expected.append(va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb)))
    assert forward == pytest.approx(float(np.mean(expected)), abs=1e-14)


def test_cosine_refuses_malformed_streams():
    books = _rotating()
    twice = _stream(books) + [_week(MONDAYS[0], books[1])]
    with pytest.raises(ValueError, match="twice"):
        holdings_cosine(twice, _stream(books))
    duplicated = [_week(MONDAYS[0], books[0])]
    duplicated[0] = WeekBook(
        MONDAYS[0], "valid", Book((Position(SYMBOLS[0], 0.5, 0.1), Position(SYMBOLS[0], 0.5, 0.1)))
    )
    with pytest.raises(ValueError, match="more than once"):
        holdings_cosine(duplicated, _stream(books))
    with pytest.raises(ValueError, match="no weight"):
        holdings_cosine([WeekBook(MONDAYS[0], "valid", Book(()))], _stream(books))
    nonfinite = [_week(MONDAYS[0], {SYMBOLS[0]: math.nan, SYMBOLS[1]: 0.5})]
    with pytest.raises(ValueError, match="finite"):
        holdings_cosine(nonfinite, _stream(books))
    with pytest.raises(TypeError, match="WeekBook"):
        holdings_cosine([books[0]], _stream(books))


# ---------------------------------------------------------------- residual correlation


def _factor_world(seed: int = 11, n: int = 400):
    rng = np.random.default_rng(seed)
    market = rng.normal(0.0005, 0.03, n)
    own_a, own_b = rng.normal(0.0, 0.004, n), rng.normal(0.0, 0.004, n)
    shared = rng.normal(0.0, 0.02, n)
    return market, own_a, own_b, shared


def test_residual_correlation_removes_a_common_factor():
    market, own_a, own_b, _ = _factor_world()
    a = 0.001 + 1.2 * market + own_a
    b = -0.0005 + 0.8 * market + own_b
    assert np.corrcoef(a, b)[0, 1] > 0.95  # raw returns look alike: both ride the market
    rho = residual_correlation(_series(a), _series(b), _series(market))
    expected = np.corrcoef(_ols_residual(a, market), _ols_residual(b, market))[0, 1]
    assert rho == pytest.approx(expected, abs=1e-12)
    assert abs(rho) < 0.15  # net of the market, nothing is shared
    assert not near_duplicate(0.5, rho)


def test_residual_correlation_keeps_a_shared_bet_beyond_the_reference():
    market, own_a, own_b, shared = _factor_world()
    a = 1.1 * market + shared + own_a
    b = 0.6 * market + shared + own_b
    rho = residual_correlation(_series(a), _series(b), _series(market))
    # the partial correlation of a and b given the market, from the plain correlations
    c = np.corrcoef(np.vstack([a, b, market]))
    partial = (c[0, 1] - c[0, 2] * c[1, 2]) / math.sqrt((1 - c[0, 2] ** 2) * (1 - c[1, 2] ** 2))
    assert rho == pytest.approx(partial, abs=1e-12)
    assert rho > POLICY.similarity.residual_correlation_threshold


def test_residual_correlation_uses_the_days_all_three_series_share():
    market, own_a, own_b, shared = _factor_world()
    a_full, b_full = market + shared + own_a, market + shared + own_b
    a = _series(a_full[:300])  # days 0..299
    b = pd.Series(b_full[50:], index=DAYS[50:])  # days 50..399
    ref = pd.Series(market[20:380], index=DAYS[20:380])  # days 20..379
    window = slice(50, 300)
    expected = residual_correlation(
        pd.Series(a_full[window], index=DAYS[window]),
        pd.Series(b_full[window], index=DAYS[window]),
        pd.Series(market[window], index=DAYS[window]),
    )
    assert residual_correlation(a, b, ref) == expected
    shuffled = a.sample(frac=1.0, random_state=1)
    assert residual_correlation(shuffled, b, ref) == expected
    independent = np.corrcoef(
        _ols_residual(a_full[window], market[window]), _ols_residual(b_full[window], market[window])
    )[0, 1]
    assert expected == pytest.approx(independent, abs=1e-12)


def test_residual_correlation_is_symmetric():
    market, own_a, own_b, shared = _factor_world(seed=12)
    a, b = _series(market + shared + own_a), _series(0.3 * market + 0.5 * shared + own_b)
    assert residual_correlation(a, b, _series(market)) == residual_correlation(
        b, a, _series(market)
    )


def test_a_constant_reference_leaves_the_plain_correlation():
    market, own_a, own_b, shared = _factor_world(seed=13)
    a, b = market + shared + own_a, -market + shared + own_b
    for flat in (np.zeros(len(a)), np.full(len(a), 0.0123)):
        rho = residual_correlation(_series(a), _series(b), _series(flat))
        assert rho == pytest.approx(np.corrcoef(a, b)[0, 1], abs=1e-12)


def test_undefined_residual_correlation_is_none():
    market, own_a, own_b, _ = _factor_world(seed=14)
    a, b, ref = _series(market + own_a), _series(market + own_b), _series(market)
    assert residual_correlation(a[:2], b[:2], ref[:2]) is None  # fewer than three common days
    # ... even when a flat reference would leave two points a perfect plain correlation of +-1
    assert residual_correlation(a[:2], b[:2], _series(np.zeros(2))) is None
    assert residual_correlation(a[:3], b[:3], _series(np.zeros(3))) is not None
    disjoint = pd.Series(b.to_numpy(), index=DAYS + pd.Timedelta(days=1000))
    assert residual_correlation(a, disjoint, ref) is None  # no common day
    explained = _series(2.0 * market + 0.001)  # the reference explains it exactly
    assert residual_correlation(explained, b, ref) is None
    assert residual_correlation(b, explained, ref) is None
    assert residual_correlation(_series(np.full(len(market), 0.002)), b, ref) is None  # constant
    assert residual_correlation(_series(np.zeros(len(market))), b, ref) is None  # never traded


def test_residual_correlation_needs_two_residual_degrees_of_freedom():
    """Three days and a moving reference leave one residual degree of freedom: the residuals lie
    on one line and rho would be +-1 whatever the series (Task 15 minor). Four days leave two."""

    market, own_a, own_b, _ = _factor_world(seed=15)
    a, b, ref = _series(market + own_a), _series(market + own_b), _series(market)
    seen = set()
    for start in range(0, 60, 3):  # any three days give an exact +-1 without the guard
        window = slice(start, start + 3)
        ra = _ols_residual(a.to_numpy()[window], ref.to_numpy()[window])
        rb = _ols_residual(b.to_numpy()[window], ref.to_numpy()[window])
        seen.add(round(abs(float(np.corrcoef(ra, rb)[0, 1])), 9))
        assert residual_correlation(a[window], b[window], ref[window]) is None
    assert seen == {1.0}
    four = slice(0, 4)
    rho = residual_correlation(a[four], b[four], ref[four])
    ra = _ols_residual(a.to_numpy()[four], ref.to_numpy()[four])
    rb = _ols_residual(b.to_numpy()[four], ref.to_numpy()[four])
    assert rho == pytest.approx(float(np.corrcoef(ra, rb)[0, 1]), abs=1e-12)
    assert abs(rho) < 1.0 - 1e-6
    # a constant reference fits the intercept only: three days are enough
    assert residual_correlation(a[:3], b[:3], _series(np.zeros(3))) is not None


def test_an_overflowing_sum_is_refused_not_clamped_to_minus_one():
    """NaN from an overflow is undefined; min/max would have read it as -1 (opposite books)."""

    big = {s: 1e200 for s in SYMBOLS[:10]}  # finite weights whose squares overflow: inf / inf
    with pytest.raises(ValueError, match="NaN"):
        holdings_cosine(_stream([big] * len(MONDAYS)), _stream([big] * len(MONDAYS)))


def test_residual_correlation_refuses_bad_series():
    market, own_a, own_b, _ = _factor_world(seed=15)
    a, b, ref = _series(market + own_a), _series(market + own_b), _series(market)
    for bad in (math.nan, math.inf, -math.inf):
        broken = a.copy()
        broken.iloc[17] = bad
        with pytest.raises(ValueError, match="finite"):
            residual_correlation(broken, b, ref)
        with pytest.raises(ValueError, match="finite"):
            residual_correlation(a, b, ref.where(ref.index != ref.index[3], bad))
    doubled = pd.concat([a, a.iloc[:1]])
    with pytest.raises(ValueError, match="more than once"):
        residual_correlation(doubled, b, ref)
    with pytest.raises(TypeError, match="Series"):
        residual_correlation(a.to_numpy(), b, ref)
    # a naive or positional index would share no day with the others and leave every rho
    # silently undefined: refused instead
    for index in (DAYS.tz_localize(None), pd.RangeIndex(len(DAYS))):
        with pytest.raises(ValueError, match="tz-aware"):
            residual_correlation(a, b, pd.Series(ref.to_numpy(), index=index))
    # another time zone names the same instants: aligned, not refused
    tokyo = pd.Series(ref.to_numpy(), index=DAYS.tz_convert("Asia/Tokyo"))
    assert residual_correlation(a, b, tokyo) == residual_correlation(a, b, ref)


# ---------------------------------------------------------------- the near-duplicate rule

SIM = POLICY.similarity
C, R, F = SIM.cosine_threshold, SIM.residual_correlation_threshold, SIM.residual_cosine_floor


def _below(x: float) -> float:
    return math.nextafter(x, -math.inf)


def test_policy_thresholds_are_ordered_as_the_rule_assumes():
    assert -1.0 < F < C <= 1.0 and -1.0 < R <= 1.0


@pytest.mark.parametrize(
    ("cos", "rho", "expected"),
    [
        (C, None, True),  # the cosine alone, at its threshold
        (_below(C), None, False),
        (C, -1.0, True),  # the cosine needs no residual correlation
        (1.0, None, True),
        (F, R, True),  # the residual branch, both at their thresholds
        (_below(F), R, False),  # ... below the cosine floor
        (F, _below(R), False),  # ... below the residual threshold
        (_below(C), 1.0, True),
        (_below(F), 1.0, False),  # a perfect residual correlation still needs the floor
        (-1.0, 1.0, False),
        (None, 1.0, False),  # an undefined cosine never makes a near-duplicate
        (None, None, False),
        (0.0, None, False),
    ],
)
def test_near_duplicate_truth_table(cos, rho, expected):
    assert near_duplicate(cos, rho) is expected


def test_near_duplicate_reads_the_similarity_it_is_given():
    loose = Similarity(
        cosine_threshold=0.5, residual_correlation_threshold=0.5, residual_cosine_floor=0.1
    )
    assert near_duplicate(0.5, None, loose) and not near_duplicate(0.5, None)
    assert near_duplicate(0.1, 0.5, loose) and not near_duplicate(0.1, 0.5)


def test_near_duplicate_refuses_values_that_are_not_similarities():
    for bad in (math.nan, math.inf, 1.5, -1.5, 60.0):
        with pytest.raises(ValueError):
            near_duplicate(bad, None)
        with pytest.raises(ValueError):
            near_duplicate(0.5, bad)
    for bad in (True, "0.7", [0.7]):
        with pytest.raises(TypeError):
            near_duplicate(bad, None)
    # a cosine computed elsewhere may round one ulp past 1
    assert near_duplicate(math.nextafter(1.0, 2.0), np.float64(math.nextafter(-1.0, -2.0)))


# ---------------------------------------------------------------- the pairwise table


def _candidates():
    """Four teams with known relations.

    - ``team-a`` and ``team-b`` hold the same books (cosine 1): near-duplicates on holdings alone.
    - ``team-d`` shares half of ``team-a``'s names (cosine 0.5, between the floor and the
      threshold) and the same bet beyond the market (rho > 0.85): a near-duplicate through the
      residual branch.
    - ``team-c`` holds names nobody else does (cosine 0) on the same bet: never a near-duplicate,
      whatever its returns, because it is below the cosine floor.
    """

    market, own_a, own_b, shared = _factor_world(seed=21)
    rng = np.random.default_rng(22)
    top = [_equal(SYMBOLS[:10]) for _ in MONDAYS]
    half = [_equal(SYMBOLS[:5] + SYMBOLS[20:25]) for _ in MONDAYS]
    other = [_equal(SYMBOLS[30:40]) for _ in MONDAYS]
    return {
        "team-d": (_stream(half), _series(0.7 * market + shared + rng.normal(0, 0.004, 400))),
        "team-c": (_stream(other), _series(1.3 * market + shared + rng.normal(0, 0.004, 400))),
        "team-b": (_stream(top), _series(market + shared + own_b)),
        "team-a": (_stream(top), _series(market + shared + own_a)),
    }, _series(market)


def test_pairwise_rows_match_the_metrics_and_the_rule():
    candidates, reference = _candidates()
    frame = pairwise(candidates, reference)
    assert tuple(frame.columns) == PAIRWISE_COLUMNS
    pairs = [(row.a, row.b) for row in frame.itertuples()]
    assert pairs == [
        ("team-a", "team-b"),
        ("team-a", "team-c"),
        ("team-a", "team-d"),
        ("team-b", "team-c"),
        ("team-b", "team-d"),
        ("team-c", "team-d"),
    ]
    for row in frame.itertuples():
        (books_a, daily_a), (books_b, daily_b) = candidates[row.a], candidates[row.b]
        assert row.cosine == holdings_cosine(books_a, books_b)
        assert row.rho == residual_correlation(daily_a, daily_b, reference)
        assert row.near_duplicate is near_duplicate(row.cosine, row.rho)
    flagged = {(row.a, row.b) for row in frame.itertuples() if row.near_duplicate}
    assert flagged == {("team-a", "team-b"), ("team-a", "team-d"), ("team-b", "team-d")}
    by_pair = {(row.a, row.b): row for row in frame.itertuples()}
    assert by_pair[("team-a", "team-d")].cosine == pytest.approx(0.5, abs=1e-15)
    assert by_pair[("team-a", "team-d")].rho > R  # flagged by the residual branch
    assert by_pair[("team-a", "team-c")].rho > R and by_pair[("team-a", "team-c")].cosine == 0.0
    assert frame["near_duplicate"].dtype == bool


def test_pairwise_does_not_read_insertion_order():
    candidates, reference = _candidates()
    reversed_order = dict(reversed(list(candidates.items())))
    pd.testing.assert_frame_equal(
        pairwise(candidates, reference), pairwise(reversed_order, reference)
    )


def test_pairwise_reads_the_similarity_it_is_given():
    candidates, reference = _candidates()
    strict = Similarity(
        cosine_threshold=1.0, residual_correlation_threshold=1.0, residual_cosine_floor=1.0
    )
    frame = pairwise(candidates, reference, sim=strict)
    assert set(frame.loc[frame.near_duplicate, "a"] + frame.loc[frame.near_duplicate, "b"]) == {
        "team-ateam-b"
    }


def test_pairwise_undefined_numbers_are_null_and_rows_are_strict_json():
    candidates, reference = _candidates()
    cash = [_week(t, None, "timeout") for t in MONDAYS]
    explained = 2.0 * reference + 0.001
    candidates["team-e"] = (cash, explained)  # no valid week, and returns the reference explains
    frame = pairwise(candidates, reference)
    rows = frame[(frame.a == "team-e") | (frame.b == "team-e")]
    assert len(rows) == 4
    assert all(value is None for value in rows.cosine)
    assert all(value is None for value in rows.rho)
    assert not rows.near_duplicate.any()
    json.dumps(frame.to_dict("records"), allow_nan=False)  # strict JSON: no NaN anywhere
    defined = frame[(frame.a != "team-e") & (frame.b != "team-e")]
    assert len(defined) == 6
    assert all(isinstance(value, float) for value in defined.cosine)
    assert all(isinstance(value, float) for value in defined.rho)


@pytest.mark.parametrize("count", [0, 1])
def test_pairwise_with_fewer_than_two_candidates_is_empty(count):
    candidates, reference = _candidates()
    frame = pairwise(dict(list(candidates.items())[:count]), reference)
    assert frame.empty and tuple(frame.columns) == PAIRWISE_COLUMNS
