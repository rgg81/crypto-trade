"""SDK helpers (spec §6): ``make_valid``'s projection of raw scores into the book rules, then the
signal-free frame helpers on tiny hand-checked frames.

Expected weights are derived by hand in the comments. The property test then checks the book rules
on heavy-tailed random scores, where caps and floors bind together.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.sdk import (
    BAR_FIELDS,
    BookInvalid,
    BookLimits,
    Member,
    ewm_vol,
    funding_annualised,
    log_returns,
    make_valid,
    realized_vol,
    resample_ohlcv,
    stop_from_vol,
    winsorize,
    xs_rank,
    xs_zscore,
)
from crypto_trade.tournament.v8.sdk.helpers import _project

UNIVERSE = tuple(f"S{i:02d}USDT" for i in range(1, 41))
MEMBERS = tuple(Member(s, i + 1, 1e9 / (i + 1)) for i, s in enumerate(UNIVERSE))
NAN = float("nan")


def _weights(book) -> dict[str, float]:
    return {p.symbol: p.weight for p in book.positions}


def _codes(caught) -> list[str]:
    return [v.code for v in caught.value.violations]


# ---------------------------------------------------------------- make_valid: refusals


def test_make_valid_too_few():
    """Review Focus 5: a week with fewer tradable names than the book needs fails cleanly."""

    universe = UNIVERSE[:9]
    with pytest.raises(BookInvalid) as caught:
        make_valid({s: 1.0 for s in universe}, universe, n=10, stops=0.1)
    assert _codes(caught) == ["TOO_FEW"]


def test_make_valid_counts_only_finite_nonzero_universe_scores():
    scores = {s: 1.0 for s in UNIVERSE[:9]}
    unusable = {UNIVERSE[9]: NAN, UNIVERSE[10]: 0.0, UNIVERSE[11]: math.inf, UNIVERSE[12]: -0.0}
    scores |= unusable | {"ZZZUSDT": 5.0, UNIVERSE[13]: None}
    with pytest.raises(BookInvalid) as caught:
        make_valid(scores, MEMBERS, n=10, stops=0.1)
    assert _codes(caught) == ["TOO_FEW"]

    scores[UNIVERSE[14]] = -2.0  # one more usable name completes the book
    book = make_valid(scores, MEMBERS, n=10, stops=0.1)
    assert set(book.symbols()) == set(UNIVERSE[:9]) | {UNIVERSE[14]}


@pytest.mark.parametrize(("n", "code"), [(9, "TOO_FEW"), (21, "TOO_MANY")])
def test_make_valid_refuses_a_book_size_outside_the_limits(n, code):
    with pytest.raises(BookInvalid) as caught:
        make_valid({s: 1.0 for s in UNIVERSE}, MEMBERS, n=n, stops=0.1)
    assert _codes(caught) == [code]


def test_make_valid_never_returns_an_invalid_book():
    # two names can hold at most 2 x 0.30 = 0.60 of the gross: no projection reaches 1.0
    limits = BookLimits(min_positions=2)
    with pytest.raises(BookInvalid) as caught:
        make_valid({s: 1.0 for s in UNIVERSE[:2]}, UNIVERSE, n=2, stops=0.1, limits=limits)
    assert "GROSS" in _codes(caught)


def test_make_valid_rejects_an_unknown_weighting():
    with pytest.raises(ValueError):
        make_valid({s: 1.0 for s in UNIVERSE}, MEMBERS, n=10, stops=0.1, weighting="rank")


def test_make_valid_refuses_scores_with_a_repeated_symbol():
    scores = pd.Series([1.0] * 11, index=list(UNIVERSE[:10]) + [UNIVERSE[0]])
    with pytest.raises(ValueError):
        make_valid(scores, MEMBERS, n=10, stops=0.1)


# ---------------------------------------------------------------- make_valid: the projection


def test_make_valid_caps_a_dominant_name_and_spreads_the_excess():
    # raw |s|/sum: 10/19 and 1/19 (x9). 10/19 is capped at 0.30; the nine uncapped names share the
    # remaining 0.70 in proportion to their (equal) weights: 0.70/9 each.
    scores = {UNIVERSE[0]: 10.0} | {s: 1.0 for s in UNIVERSE[1:10]}
    weights = _weights(make_valid(scores, MEMBERS, n=10, stops=0.1))
    assert weights[UNIVERSE[0]] == pytest.approx(0.30, abs=1e-15)
    for symbol in UNIVERSE[1:10]:
        assert weights[symbol] == pytest.approx(0.70 / 9, abs=1e-15)


def test_make_valid_floors_a_tiny_name_and_takes_the_deficit_from_the_rest():
    # raw 0.01/9.01 is lifted to the 0.05 floor; the other nine give back the excess and share the
    # remaining 0.95: 0.95/9 each.
    scores = {s: 1.0 for s in UNIVERSE[:9]} | {UNIVERSE[9]: 0.01}
    weights = _weights(make_valid(scores, MEMBERS, n=10, stops=0.1))
    assert weights[UNIVERSE[9]] == pytest.approx(0.05, abs=1e-15)
    for symbol in UNIVERSE[:9]:
        assert weights[symbol] == pytest.approx(0.95 / 9, abs=1e-15)


@pytest.mark.parametrize(
    ("scores", "want"),
    [
        ([24.0, 4, 4] + [1] * 8, [0.30, 0.15, 0.15] + [0.05] * 8),
        ([16.0, 8, 8] + [1] * 8, [0.30, 0.15, 0.15] + [0.05] * 8),
        ([24.0, 6, 3] + [1] * 7, [0.30, 7 / 30, 7 / 60] + [0.05] * 7),
        ([16.0, 10, 6] + [1] * 8, [0.30, 0.1875, 0.1125] + [0.05] * 8),
    ],
    ids=["missing-equal", "surplus-equal", "missing-prop", "surplus-prop"],
)
def test_make_valid_spreads_the_residual_over_interior_names_only(scores, want):
    # Raw sizes are |s|/40 in every case. The first clip caps the top name at 0.30 and lifts the
    # 1s (0.025) to the 0.05 floor, so only the two middle names are strictly inside the bounds.
    # They absorb the whole residual in proportion to their sizes; the clipped names keep their
    # bound:
    #   24,4,4: +0.10 over 0.10 and 0.10 -> 0.15 each   16,8,8: -0.10 over 0.20 and 0.20 -> 0.15
    #   24,6,3: +0.125 over 0.15 and 0.075 -> x 14/9    16,10,6: -0.10 over 0.25 and 0.15 -> x 3/4
    # Spreading over every name that can move (the fallback, used everywhere) gave
    # [0.30, 0.117, 0.117, 0.058 x 8] and [0.257, 0.171, 0.171, 0.05 x 8] for the first two: the
    # top name fell below the cap.
    symbols = UNIVERSE[: len(scores)]
    book = make_valid(dict(zip(symbols, scores, strict=True)), MEMBERS, n=len(scores), stops=0.1)
    assert _weights(book) == pytest.approx(dict(zip(symbols, want, strict=True)), abs=1e-15)


def test_make_valid_lets_floored_names_absorb_the_capped_excess():
    # raw 0.91 is capped at 0.30 and nine raw 0.01 are lifted to 0.05 by the same clip, so no name
    # is strictly inside the bounds to absorb the residual. Only then does it go to the names that
    # can move its way: the missing 0.25 lifts the nine floored names to 0.70/9 each.
    scores = {UNIVERSE[0]: -91.0} | {s: 1.0 for s in UNIVERSE[1:10]}
    weights = _weights(make_valid(scores, MEMBERS, n=10, stops=0.1))
    assert weights[UNIVERSE[0]] == pytest.approx(-0.30, abs=1e-15)
    for symbol in UNIVERSE[1:10]:
        assert weights[symbol] == pytest.approx(0.70 / 9, abs=1e-15)


@pytest.mark.parametrize(
    "magnitudes",
    [
        [10.0, 17, 19, 3, 25, 20, 7, 15, 15, 21, 5, 6, 18],
        [9.0, 3, 3, 9, 3, 9, 12, 9, 6, 12, 12, 15, 9],
    ],
    ids=["13-names-a", "13-names-b"],
)
def test_make_valid_rounding_never_pushes_a_weight_past_a_bound(magnitudes):
    # Integer scores give exact-fraction sizes. On these two (found by a random search), the first
    # spread leaves the |s| = 10 (or 6) name one ulp above the 0.05 floor, so it is still interior,
    # and its share of the last rounding residual (about -2e-16) takes it one ulp under 0.05.
    # Without the final clip of the projection, make_valid would refuse its own book as
    # WEIGHT_TOO_SMALL.
    scores = dict(zip(UNIVERSE[: len(magnitudes)], magnitudes, strict=True))
    book = make_valid(scores, MEMBERS, n=len(magnitudes), stops=0.1)
    assert all(0.05 <= abs(p.weight) <= 0.30 for p in book.positions)
    assert abs(math.fsum(abs(p.weight) for p in book.positions) - 1.0) <= 1e-12


def test_projection_ends_inside_the_bounds_after_a_rounding_overshoot():
    # make_valid step 5, driven directly: the public path reaches this only on rare bit patterns
    # (above). Every name is interior: one sits an ulp under the cap and the residual is ~7e-16, so
    # the spread lifts it ~1.7e-16 over 0.30 while every size moves less than 1e-15 and the rounds
    # stop. The final clip must bring it back inside.
    sizes = np.array([math.nextafter(0.30, 0.0)] + [(0.70 - 5e-16) / 9] * 9)
    projected = _project(sizes, BookLimits())
    assert projected.max() <= 0.30 and projected.min() >= 0.05
    assert abs(math.fsum(projected) - 1.0) <= 1e-12


def test_make_valid_handles_finite_scores_at_the_edges_of_the_float_range():
    # |s| near the float maximum: their plain sum overflows; the sizes are still 1/10 each
    huge = {s: 1e308 * (-1) ** i for i, s in enumerate(UNIVERSE[:10])}
    for position in make_valid(huge, MEMBERS, n=10, stops=0.1).positions:
        assert abs(position.weight) == pytest.approx(0.1, abs=1e-15)
    # subnormal |s| = k * 5e-324 for k = 1..10: the sizes are still k/55. The floor lifts k = 1
    # and k = 2 to 0.05; the other eight shrink in proportion and keep their order.
    tiny = {s: 5e-324 * (i + 1) for i, s in enumerate(UNIVERSE[:10])}
    weights = _weights(make_valid(tiny, MEMBERS, n=10, stops=0.1))
    assert weights[UNIVERSE[0]] == pytest.approx(0.05, abs=1e-15)
    assert weights[UNIVERSE[1]] == pytest.approx(0.05, abs=1e-15)
    assert weights[UNIVERSE[9]] > weights[UNIVERSE[8]] > weights[UNIVERSE[2]] > 0.05


def test_make_valid_all_equal_scores_give_equal_weights():
    scores = {s: (0.3 if i % 3 else -0.3) for i, s in enumerate(UNIVERSE[:15])}
    magnitudes = [abs(w) for w in _weights(make_valid(scores, MEMBERS, n=15, stops=0.1)).values()]
    assert max(magnitudes) - min(magnitudes) <= 1e-15
    assert magnitudes[0] == pytest.approx(1 / 15, abs=1e-15)


def test_make_valid_equal_weighting_ignores_magnitudes_but_keeps_signs():
    scores = {s: (i + 1.0) * (-1) ** i for i, s in enumerate(UNIVERSE)}  # |s| = 1..40
    book = make_valid(scores, MEMBERS, n=12, stops=0.1, weighting="equal")
    assert set(book.symbols()) == set(UNIVERSE[28:])  # the twelve largest |score|
    for position in book.positions:
        assert abs(position.weight) == pytest.approx(1 / 12, abs=1e-15)
        assert (position.weight > 0) == (scores[position.symbol] > 0)


def test_make_valid_breaks_ties_by_rank_not_by_list_or_mapping_order():
    scores = {s: (1.0 if i % 2 else -1.0) for i, s in enumerate(UNIVERSE[:12])}  # all |s| = 1
    shuffled = (MEMBERS[11], MEMBERS[3], MEMBERS[0], *MEMBERS[4:11], MEMBERS[2], MEMBERS[1])
    book = make_valid(scores, shuffled, n=10, stops=0.1)
    assert book.symbols() == UNIVERSE[:10]  # ranks 1..10 win, listed by symbol
    reordered = dict(reversed(list(scores.items())))
    assert make_valid(reordered, shuffled, n=10, stops=0.1) == book


def test_make_valid_string_universe_breaks_ties_by_list_order():
    scores = {s: 1.0 for s in UNIVERSE[:12]}
    book = make_valid(scores, list(reversed(UNIVERSE[:12])), n=10, stops=0.1)
    assert book.symbols() == UNIVERSE[2:12]


def test_make_valid_clips_stops_and_reads_them_per_symbol():
    scores = {s: 1.0 for s in UNIVERSE[:10]}
    assert {p.stop for p in make_valid(scores, MEMBERS, n=10, stops=0.5).positions} == {0.30}
    assert {p.stop for p in make_valid(scores, MEMBERS, n=10, stops=0.001).positions} == {0.02}

    per_symbol = {s: 0.01 * (i + 1) for i, s in enumerate(UNIVERSE[:10])}  # 0.01 .. 0.10
    per_symbol |= {UNIVERSE[0]: 0.9, UNIVERSE[20]: 0.2}  # one too wide; one name not chosen
    expected = {s: min(max(d, 0.02), 0.30) for s, d in per_symbol.items() if s in scores}
    for stops in (per_symbol, pd.Series(per_symbol)):
        book = make_valid(scores, MEMBERS, n=10, stops=stops)
        assert {p.symbol: p.stop for p in book.positions} == expected


def test_make_valid_requires_a_stop_for_every_chosen_symbol():
    scores = {s: 1.0 for s in UNIVERSE[:10]}
    stops = {s: 0.1 for s in UNIVERSE[:9]}  # nothing for UNIVERSE[9]
    with pytest.raises(KeyError):
        make_valid(scores, MEMBERS, n=10, stops=stops)


def test_make_valid_takes_stops_from_stop_from_vol():
    vol = pd.Series({s: 0.01 * (i + 1) for i, s in enumerate(UNIVERSE[:10])})
    stops = stop_from_vol(vol, 2.0)
    book = make_valid({s: 1.0 for s in UNIVERSE[:10]}, MEMBERS, n=10, stops=stops)
    assert {p.symbol: p.stop for p in book.positions} == stops.to_dict()


@pytest.mark.parametrize("seed", range(40))
def test_make_valid_always_lands_inside_the_book_rules(seed):
    rng = np.random.default_rng(seed)
    raw = rng.standard_cauchy(len(UNIVERSE)) * 10.0 ** rng.integers(-3, 4, len(UNIVERSE))
    scores = dict(zip(UNIVERSE, raw.tolist(), strict=True))
    n = int(rng.integers(10, 21))
    weighting = "equal" if seed % 5 == 0 else "score"
    universe = MEMBERS if seed % 2 else list(UNIVERSE)
    given = pd.Series(scores) if seed % 3 == 0 else scores

    book = make_valid(given, universe, n=n, stops=0.12, weighting=weighting)

    weights = _weights(book)
    magnitudes = {s: abs(w) for s, w in weights.items()}
    assert len(weights) == n
    assert list(book.symbols()) == sorted(weights)
    assert abs(math.fsum(magnitudes.values()) - 1.0) <= 1e-12
    assert all(0.05 <= m <= 0.30 for m in magnitudes.values())
    assert all((w > 0) == (scores[s] > 0) for s, w in weights.items())
    assert all(p.stop == 0.12 for p in book.positions)
    chosen = sorted(UNIVERSE, key=lambda s: (-abs(scores[s]), UNIVERSE.index(s)))[:n]
    assert set(weights) == set(chosen)
    for a in weights:  # a larger |score| never receives a smaller weight
        for b in weights:
            if abs(scores[a]) > abs(scores[b]):
                assert magnitudes[a] >= magnitudes[b] - 1e-15


# ---------------------------------------------------------------- stop_from_vol


def test_stop_from_vol_scales_by_root_horizon_and_clips():
    vol = pd.Series({"A": 0.01, "B": 0.05, "C": 0.2, "D": NAN, "E": 0.001})
    stops = stop_from_vol(vol, 2.0)
    assert stops["A"] == pytest.approx(2 * 0.01 * math.sqrt(7), abs=1e-15)  # 0.0529
    assert stops["B"] == pytest.approx(2 * 0.05 * math.sqrt(7), abs=1e-15)  # 0.2646
    assert stops["C"] == 0.30  # 1.058 clipped to the widest stop
    assert math.isnan(stops["D"])
    assert stops["E"] == 0.02  # 0.0053 clipped to the tightest stop
    assert stop_from_vol(vol, 2.0, horizon_days=1.0)["B"] == pytest.approx(0.10, abs=1e-15)


# ---------------------------------------------------------------- resample_ohlcv

HOURS = pd.date_range("2024-01-01 02:00", periods=12, freq="h", tz="UTC", unit="us")  # 02..13h
COLUMNS = {
    "open": [10.0, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21],
    "high": [12.0, 13, 14, 15, 16, 30, 18, 19, 20, 40, 22, 23],
    "low": [8.0, 9, 1, 11, 12, 13, 14, 15, 3, 17, 18, 19],
    "close": [10.5, 11.5, 12.5, 13.5, 14.5, 15.5, 16.5, 17.5, 18.5, 19.5, 20.5, 21.5],
    "volume": [1.0, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048],
    "trades": [1.0, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3],
}


def _bars(index=HOURS) -> dict[str, pd.DataFrame]:
    """Two symbols: S01 trades all twelve hours; S02 only from 08:00, at twice S01's values."""

    frames = {}
    for field, values in COLUMNS.items():
        s01 = pd.Series(values, index=HOURS)
        s02 = (2 * s01).where(HOURS >= pd.Timestamp("2024-01-01 08:00", tz="UTC"))
        frames[field] = pd.DataFrame({"S01USDT": s01, "S02USDT": s02}).loc[index]
    return frames


def test_resample_ohlcv_keeps_only_complete_left_closed_buckets():
    out = resample_ohlcv(_bars(), "4h")
    # [00,04) holds 02h and 03h only and [12,16) holds 12h and 13h only: both partial, dropped.
    # [04,08) is rows 04h..07h and [08,12) is rows 08h..11h, each labelled by its left edge.
    labels = [pd.Timestamp(f"2024-01-01 {hour}:00", tz="UTC") for hour in ("04", "08")]
    want = {
        "open": [12.0, 16.0],
        "high": [30.0, 40.0],
        "low": [1.0, 3.0],
        "close": [15.5, 19.5],
        "volume": [60.0, 960.0],
        "trades": [6.0, 10.0],
    }
    assert list(out) == list(COLUMNS)
    for field, values in want.items():
        assert list(out[field].index) == labels
        assert out[field]["S01USDT"].tolist() == values
        assert math.isnan(out[field]["S02USDT"].iloc[0])  # no S02 bar at all in [04,08)
        assert out[field]["S02USDT"].iloc[1] == 2 * values[1]


def test_resample_ohlcv_drops_a_bucket_with_a_missing_hour():
    out = resample_ohlcv(_bars(HOURS.delete(7)), "4h")  # 09:00 is gone, so [08,12) is incomplete
    assert list(out["close"].index) == [pd.Timestamp("2024-01-01 04:00", tz="UTC")]


def test_resample_ohlcv_daily_buckets_need_all_24_hours():
    hours = pd.date_range("2024-01-01", periods=60, freq="h", tz="UTC", unit="us")
    out = resample_ohlcv({"volume": pd.DataFrame({"S01USDT": 1.0}, index=hours)}, "1D")["volume"]
    assert list(out.index) == [pd.Timestamp(day, tz="UTC") for day in ("2024-01-01", "2024-01-02")]
    assert out["S01USDT"].tolist() == [24.0, 24.0]


def test_resample_ohlcv_accepts_every_bar_field_and_nothing_else():
    frame = pd.DataFrame({"S01USDT": 1.0}, index=HOURS)
    assert list(resample_ohlcv({f: frame for f in BAR_FIELDS}, "4h")) == list(BAR_FIELDS)
    with pytest.raises(ValueError):
        resample_ohlcv({"vwap": frame}, "4h")


# ---------------------------------------------------------------- returns and volatility


def test_log_returns():
    close = pd.DataFrame({"A": [100.0, 110.0, NAN, 121.0], "B": [10.0, 5.0, 5.0, 10.0]})
    out = log_returns(close)
    assert math.isnan(out["A"][0]) and math.isnan(out["A"][2]) and math.isnan(out["A"][3])
    assert out["A"][1] == pytest.approx(math.log(1.1), abs=1e-15)
    assert out["B"].tolist()[1:] == pytest.approx([math.log(0.5), 0.0, math.log(2.0)], abs=1e-15)


def test_realized_vol_is_annualised_rolling_sample_std():
    returns = pd.DataFrame({"A": [0.01, -0.01, 0.02, 0.0]})
    out = realized_vol(returns, 2, periods_per_year=365)["A"]
    # the sample std of two values a, b is |a - b| / sqrt(2)
    root = math.sqrt(365) / math.sqrt(2)
    assert math.isnan(out[0])
    assert out.tolist()[1:] == pytest.approx([0.02 * root, 0.03 * root, 0.02 * root], abs=1e-12)


def test_ewm_vol_is_annualised_exponentially_weighted_std():
    returns = pd.DataFrame({"A": [0.0, 0.03, 0.0]})
    out = ewm_vol(returns, 1.0, periods_per_year=365)["A"]
    # halflife 1: weights 1, 1/2, 1/4 from the newest; bias-corrected weighted variance
    w = np.array([0.25, 0.5, 1.0])
    x = np.array([0.0, 0.03, 0.0])
    mean = (w * x).sum() / w.sum()
    variance = (w * (x - mean) ** 2).sum() / w.sum() * w.sum() ** 2 / (w.sum() ** 2 - (w**2).sum())
    assert math.isnan(out[0])
    assert out[1] == pytest.approx(0.03 / math.sqrt(2) * math.sqrt(365), abs=1e-12)
    assert out[2] == pytest.approx(math.sqrt(variance) * math.sqrt(365), abs=1e-12)


# ---------------------------------------------------------------- cross-sectional transforms


def test_xs_rank_is_a_percentile_in_the_unit_interval_and_keeps_nan():
    out = xs_rank(pd.Series({"A": 3.0, "B": NAN, "C": 1.0, "D": 2.0}))
    assert out["A"] == 1.0 and out["C"] == pytest.approx(1 / 3) and out["D"] == pytest.approx(2 / 3)
    assert math.isnan(out["B"])
    assert xs_rank(pd.Series([1.0, 1.0, 2.0])).tolist() == [0.5, 0.5, 1.0]  # ties share the average


def test_xs_zscore_standardises_and_keeps_nan():
    out = xs_zscore(pd.Series({"A": 1.0, "B": 2.0, "C": 3.0, "D": NAN}))
    assert out[["A", "B", "C"]].tolist() == pytest.approx([-1.0, 0.0, 1.0], abs=1e-15)
    assert math.isnan(out["D"])


def test_xs_zscore_of_a_constant_row_is_nan():
    assert xs_zscore(pd.Series([0.1, 0.1, 0.1])).isna().all()
    assert xs_zscore(pd.Series([5.0])).isna().all()


def test_winsorize_clips_both_tails_at_the_quantiles():
    row = pd.Series([float(v) for v in range(1, 11)] + [NAN])
    out = winsorize(row, 0.1)
    # linear-interpolated quantiles of 1..10: 1 + 0.1 * 9 = 1.9 and 1 + 0.9 * 9 = 9.1
    assert out.tolist()[:10] == pytest.approx([1.9, 2, 3, 4, 5, 6, 7, 8, 9, 9.1], abs=1e-12)
    assert math.isnan(out.iloc[10])
    with pytest.raises(ValueError):
        winsorize(row, 0.6)
    with pytest.raises(ValueError):
        winsorize(row, -0.1)


# ---------------------------------------------------------------- funding


def test_funding_annualised_is_mean_rate_times_events_per_year():
    funding = pd.DataFrame(
        {
            "funding_time": pd.to_datetime(
                ["2024-01-01 00:00", "2024-01-01 08:00", "2024-01-01 08:00", "2024-01-01 16:00"],
                utc=True,
            ).as_unit("us"),
            "symbol": ["A", "A", "B", "A"],
            "rate": [0.0001, 0.0002, -0.0004, 0.0003],
            "mark_price": [1.0, 1.0, 2.0, 1.0],
            "interval_hours": [8.0, 8.0, 8.0, 8.0],
        }
    )
    one_day = funding_annualised(funding, days=1)
    # A: mean 0.0002 x (3 events per day x 365); B: -0.0004 x (1 event per day x 365)
    assert one_day.to_dict() == pytest.approx({"A": 0.0002 * 3 * 365, "B": -0.0004 * 365})
    two_days = funding_annualised(funding, days=2)
    assert two_days["A"] == pytest.approx(0.0002 * 1.5 * 365)
    with pytest.raises(ValueError):
        funding_annualised(funding, days=0)
