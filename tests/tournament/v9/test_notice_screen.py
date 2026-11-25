"""Exact reviewed notice screening, using only synthetic organizer-owned temporary inputs."""

import copy

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import lifecycle
from crypto_trade.tournament.v9.datasets import validate_frame


def parsed():
    return validate_frame(
        "notices",
        pd.DataFrame(
            dict(
                notice_id=pd.Series(["a" * 32, "a" * 32, "b" * 32], dtype="str"),
                symbol=pd.Series(["ALPHAUSDT", "BETAUSDT", "ALPHAUSDT"], dtype="str"),
                kind=pd.Series(["settlement"] * 3, dtype="str"),
                announced_at=pd.Series(pd.DatetimeIndex(["2024-01-01T00:00Z"] * 3).as_unit("us")),
                settlement_at=pd.Series(pd.DatetimeIndex(["2024-01-10T09:00Z"] * 3).as_unit("us")),
                source=pd.Series(["organizer-fixture"] * 3, dtype="str"),
                title=pd.Series(["Synthetic source-backed contract notice"] * 3, dtype="str"),
                url=pd.Series(["https://example.invalid/organizer-source"] * 3, dtype="str"),
                raw_sha256=pd.Series(["0" * 64] * 3, dtype="str"),
            )
        ),
    )


def ruling(**changes):
    entry = dict(
        symbol="ALPHAUSDT",
        notice_id="a" * 32,
        decision="not_a_termination",
        evidence="Explicit organizer-only source-review fixture",
    )
    entry.update(changes)
    return entry


def test_exact_pair_screen_preserves_other_symbols_and_other_notices():
    frame = parsed()
    before = frame.copy(deep=True)
    adjudications = [ruling()]
    original_rulings = copy.deepcopy(adjudications)
    screen = lifecycle.screen_notices(frame, adjudications)
    assert {(n.notice_id, n.symbol) for n in screen.notices} == {
        ("a" * 32, "BETAUSDT"),
        ("b" * 32, "ALPHAUSDT"),
    }
    assert [(n.notice_id, n.symbol) for n in screen.nonterminations] == [("a" * 32, "ALPHAUSDT")]
    assert screen.remaining_adjudications == ()
    assert screen.dropped.reason.tolist() == ["not_a_termination"]
    dropped = screen.dropped.iloc[0]
    assert dropped.url == frame.iloc[0].url
    assert dropped.raw_sha256 == frame.iloc[0].raw_sha256
    assert dropped.source == frame.iloc[0].source
    assert dropped.announced_at == frame.iloc[0].announced_at
    assert dropped.settlement_at == frame.iloc[0].settlement_at
    pd.testing.assert_frame_equal(frame, before)
    assert adjudications == original_rulings


@pytest.mark.parametrize("change", [dict(notice_id="c" * 32), dict(symbol="GAMMAUSDT")])
def test_orphan_or_wrong_symbol_ruling_cannot_disappear_during_screening(change):
    entry = ruling()
    entry.update(change)
    with pytest.raises(lifecycle.AdjudicationError, match="exact parsed"):
        lifecycle.screen_notices(parsed(), [entry], symbols=set())


def test_termination_time_rulings_are_not_notice_screens_or_silently_consumed():
    temporal = dict(
        symbol="BETAUSDT",
        terminated_at="2024-01-10T09:00Z",
        decision="not_a_termination",
        evidence="Organizer-only termination-specific ruling",
    )
    screen = lifecycle.screen_notices(parsed(), [ruling(), temporal])
    assert screen.remaining_adjudications == (temporal,)
    assert ("a" * 32, "BETAUSDT") in {(n.notice_id, n.symbol) for n in screen.notices}
    # Existing downstream authority still refuses a term-time ruling naming no actual termination.
    market = pd.DataFrame(
        dict(
            symbol=["BETAUSDT"] * 48,
            open_time=pd.date_range("2024-01-01", periods=48, freq="h", tz="UTC").as_unit("us"),
            volume=1.0,
        )
    )
    terms = lifecycle.terminations(market, dict(symbols=[]))
    with pytest.raises(lifecycle.AdjudicationError, match="names no termination"):
        lifecycle.reconcile(screen.notices, terms, {"BETAUSDT"}, screen.remaining_adjudications)
