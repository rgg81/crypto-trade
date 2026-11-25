"""Task 22: ``kit_eda``, shipped in the team kit as ``t8eda``: the researcher's look at the mount.

EDA only. It reads the IS mount directly -- every hour of it, as the mount holds it -- so it is
never something a strategy may import: source review allows ``t8sdk`` alone, and refuses
``t8eda`` like any other module off its list.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import kit_eda, source_review
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds

IS_START, IS_END = stage_bounds(Stage.IS)


@pytest.fixture(scope="module")
def mount(tmp_path_factory):
    generation = make_fixture_store(tmp_path_factory.mktemp("eda"), weeks=331, start="2020-01-06")
    return make_fixture_mount(generation, IS_END)


@pytest.fixture(scope="module")
def store(mount) -> CausalStore:
    return CausalStore.open(mount)


def test_resolve_mount_takes_the_mount_or_a_directory_holding_exactly_one(mount, tmp_path) -> None:
    assert kit_eda.resolve_mount(mount) == mount
    assert kit_eda.resolve_mount(mount.parent) == mount  # mounts/ holds exactly one is-<id>
    assert kit_eda.mount_id(mount) == mount.name.removeprefix("is-")
    empty = tmp_path / "data"
    empty.mkdir()
    with pytest.raises(kit_eda.MountError, match="is-<id>"):
        kit_eda.resolve_mount(empty)
    assert kit_eda.mount_id(tmp_path / "nowhere") == "unresolved"


def test_open_mount_refuses_a_generation(mount) -> None:
    generation = next((mount.parent.parent / "gen").iterdir())
    with pytest.raises(kit_eda.MountError, match="IS mount"):
        kit_eda.open_mount(generation)


def test_panel_1h_is_the_mount_grid_with_untraded_hours_blank(mount, store) -> None:
    close = kit_eda.panel("close", root=mount)
    assert list(close.columns) == list(store.symbols)
    assert close.index.equals(store.hours)
    traded = np.asarray(store.raw_array("traded"))
    raw = np.asarray(store.raw_array("bars/close"))
    values = close.to_numpy()
    assert np.isnan(values[~traded]).all()
    np.testing.assert_array_equal(values[traded], raw[traded])
    assert close.index[-1] < IS_END  # never past the cut


@pytest.mark.parametrize(("freq", "rule"), [("8h", "8h"), ("1d", "1D")])
def test_panel_resamples_each_field_by_its_own_rule(mount, freq, rule) -> None:
    hourly = {field: kit_eda.panel(field, root=mount) for field in ("open", "high", "low", "close")}
    volume = kit_eda.panel("quote_volume", root=mount)
    coarse = {field: kit_eda.panel(field, freq, root=mount) for field in hourly}
    coarse_volume = kit_eda.panel("quote_volume", freq, root=mount)
    symbol = "BTCUSDT"  # traded from the first hour: every bucket has its bars
    bucket = coarse["close"].index[10]
    hours = hourly["close"].loc[bucket : bucket + pd.Timedelta(rule) - pd.Timedelta(hours=1)]
    rows = hours.index
    assert coarse["open"].loc[bucket, symbol] == hourly["open"].loc[rows, symbol].dropna().iloc[0]
    assert coarse["high"].loc[bucket, symbol] == hourly["high"].loc[rows, symbol].max()
    assert coarse["low"].loc[bucket, symbol] == hourly["low"].loc[rows, symbol].min()
    assert (
        coarse["close"].loc[bucket, symbol] == hourly["close"].loc[rows, symbol].dropna().iloc[-1]
    )
    assert coarse_volume.loc[bucket, symbol] == pytest.approx(volume.loc[rows, symbol].sum())
    step = coarse["close"].index[1] - coarse["close"].index[0]
    assert step == pd.Timedelta(rule)


def test_panel_refuses_unknown_fields_and_frequencies(mount) -> None:
    with pytest.raises(ValueError, match="field"):
        kit_eda.panel("vwap", root=mount)
    with pytest.raises(ValueError, match="freq"):
        kit_eda.panel("close", "4h", root=mount)


def test_open_interest_funding_universe_notices(mount, store) -> None:
    oi = kit_eda.open_interest("oi", root=mount)
    assert oi.shape == (len(store.hours), len(store.symbols))
    with pytest.raises(ValueError, match="field"):
        kit_eda.open_interest("long_short_ratio", root=mount)
    funding = kit_eda.funding(root=mount)
    assert {"funding_time", "symbol", "rate"} <= set(funding.columns)
    assert (funding["funding_time"] < IS_END).all()
    week = store.weeks[60]
    members = kit_eda.universe(week, root=mount)
    assert list(members.columns) == ["symbol", "rank", "median_quote_volume"]
    assert members["rank"].is_monotonic_increasing and len(members) > 0
    assert kit_eda.universe(str(week.date()), root=mount).equals(members)
    with pytest.raises(ValueError, match="Monday"):
        kit_eda.universe(week + pd.Timedelta(days=1), root=mount)
    notices = kit_eda.notices(root=mount)
    assert {"notice_id", "symbol", "announced_at"} <= set(notices.columns)


def test_the_default_root_is_t8_data(mount, monkeypatch) -> None:
    monkeypatch.setenv("T8_DATA", str(mount))
    kit_eda.clear_cache()
    try:
        assert kit_eda.panel("close").shape[0] > 0
    finally:
        kit_eda.clear_cache()
    monkeypatch.delenv("T8_DATA")
    with pytest.raises(kit_eda.MountError, match="T8_DATA"):
        kit_eda.panel("close")


def test_t8eda_is_refused_by_source_review() -> None:
    source = (
        "import t8eda\nimport t8sdk\n\n\nclass S:\n    def decide(self, ctx):\n"
        "        return t8eda.panel('close')\n\n\ndef build_strategy():\n    return S()\n"
    )
    findings = source_review.review(source, asset_names=frozenset())
    assert not source_review.passed(findings)
    assert any(f.kind == "forbidden-import" and "t8eda" in f.detail for f in findings)
    assert "t8eda" not in source_review.ALLOWED_IMPORT_ROOTS
