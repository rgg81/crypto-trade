"""The stores: no hidden coin reaches a team, and spot prices are honest dollars."""

from __future__ import annotations

import io
import json
import zipfile

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v66 import data, design

FOUND = json.loads((design.HOME / "data.json").read_text())
HOURS = pd.date_range("2018-01-01", periods=24 * 60, freq="h", tz="UTC", unit="us")


def bars(price, volume=10.0, hours=HOURS):
    frame = pd.DataFrame(index=hours, columns=list(BAR_FIELDS), dtype=float)
    frame[["open", "close"]] = price
    frame["high"], frame["low"] = price * 1.01, price * 0.99
    frame["volume"], frame["trades"], frame["taker_buy_volume"] = volume, 5.0, volume / 2
    frame["quote_volume"] = volume * price
    frame["taker_buy_quote_volume"] = volume * price / 2
    return frame


BITCOIN = bars(10_000.0)


def test_the_split_is_fixed_and_keeps_all_lives_of_a_ticker_together():
    assert not data.hidden("BTCUSDT") and not data.hidden("ETHUSDT")
    sides = {name: data.hidden(name) for name in ("SOLUSDT", "DOGEUSDT", "XRPUSDT", "ADAUSDT")}
    assert sides == {"SOLUSDT": False, "DOGEUSDT": False, "XRPUSDT": False, "ADAUSDT": False}
    assert data.hidden("AERGOUSDT@20250416") == data.hidden("AERGOUSDT")


def test_a_bitcoin_pair_becomes_dollars_and_volumes_are_added():
    found, by_btc = data.dollar_bars(bars(0.001), None, BITCOIN)
    assert found["close"].eq(10.0).all() and by_btc.all()
    assert found["quote_volume"].iloc[0] == pytest.approx(100.0)
    usdt = bars(10.2)
    found, by_btc = data.dollar_bars(bars(0.001), usdt, BITCOIN)
    settled = HOURS >= HOURS[0] + data.SETTLED_IN
    assert found["close"][~settled].eq(10.0).all() and found["close"][settled].eq(10.2).all()
    assert (by_btc.to_numpy() == ~settled).all()
    assert found["volume"].eq(20.0).all()
    assert found["quote_volume"].iloc[0] == pytest.approx(100.0 + 102.0)


def test_a_missing_hour_stays_missing_and_a_dollar_only_coin_works():
    btc = bars(0.001)
    btc.iloc[5] = np.nan
    found, _ = data.dollar_bars(btc, None, BITCOIN)
    assert found.iloc[5].isna().all() and found.iloc[4].notna().all()
    found, by_btc = data.dollar_bars(None, bars(3.0), BITCOIN)
    assert found["close"].eq(3.0).all() and not by_btc.any()


def test_a_stray_hour_after_the_end_of_trading_is_dropped():
    dead = bars(0.001)
    dead.iloc[200:900] = np.nan
    stray, restart = dead.copy(), dead.copy()
    stray.iloc[901:] = np.nan
    found, _ = data.dollar_bars(stray, None, BITCOIN)
    assert found["close"].last_valid_index() == HOURS[199]
    found, _ = data.dollar_bars(restart, None, BITCOIN)
    assert found["close"].last_valid_index() == HOURS[-1]


def test_high_and_low_always_contain_open_and_close():
    rng = np.random.default_rng(3)
    moving = bars(10_000.0)
    moving["close"] = 10_000 * np.exp(rng.normal(0, 0.03, len(HOURS)))
    found, _ = data.dollar_bars(bars(0.001), None, moving)
    assert (found["high"] >= found[["open", "close"]].max(axis=1)).all()
    assert (found["low"] <= found[["open", "close"]].min(axis=1)).all()


def archive(folder, pair, frame):
    rows = io.StringIO()
    columns = [f for f in BAR_FIELDS]
    for when, row in frame.iterrows():
        opened = int(when.value // 10**6)
        first, rest = row[columns[:5]].tolist(), row[columns[5:]].tolist()
        rows.write(",".join(map(str, [opened, *first, opened + 3_599_999, *rest, 0])) + "\n")
    with zipfile.ZipFile(folder / f"{pair}-1h-2018-01.zip", "w") as out:
        out.writestr(f"{pair}-1h-2018-01.csv", rows.getvalue())


def test_a_bar_that_starts_inside_an_hour_joins_that_hour(tmp_path):
    frame = bars(2.0).iloc[:4]
    frame.index = frame.index[:3].append(pd.DatetimeIndex([frame.index[2] + pd.Timedelta("28min")]))
    frame.iloc[3, frame.columns.get_loc("close")] = 2.5
    archive(tmp_path, "XUSDT", frame)
    found = data.read_pair(tmp_path, "XUSDT", HOURS)
    assert found["close"].iloc[2] == 2.5 and found["volume"].iloc[2] == 20.0
    assert found["open"].iloc[2] == 2.0 and found["close"].iloc[3:].isna().all()
    assert data.read_pair(tmp_path, "YUSDT", HOURS) is None


needs_stores = pytest.mark.skipif(
    not (repo.generations_root() / FOUND["visible"]).is_dir(), reason="needs the shared data"
)


def opened(part):
    return CausalStore.open(repo.generations_root() / FOUND[part], verify=False)


@needs_stores
def test_no_hidden_coin_is_in_the_teams_store():
    visible, secret = opened("visible"), opened("hidden")
    assert not any(map(data.hidden, visible.symbols))
    assert set(visible.symbols) & set(secret.symbols) == {"BTCUSDT", "ETHUSDT"}
    for name in ("membership", "funding", "notices", "contracts", "terminations", "exits"):
        assert set(visible.raw_table(name)["symbol"]) <= set(visible.symbols)
    assert set(secret.raw_table("membership")["symbol"]) <= set(filter(data.hidden, secret.symbols))
    assert str(visible.start.date()) == "2020-07-06" and str(visible.end.date()) == "2026-12-21"


@needs_stores
def test_prices_are_the_live_stores_own():
    from tools.v66_build_data import LIVE

    live, visible = CausalStore.open(LIVE, verify="appendlog"), opened("visible")
    shift = int((visible.start - live.start) / pd.Timedelta(hours=1))
    for symbol in ("BTCUSDT", visible.symbols[100], visible.symbols[-1]):
        ours = visible.raw_array("bars/close")[:, visible.symbols.index(symbol)]
        theirs = live.raw_array("bars/close")[shift:, live.symbols.index(symbol)][: len(ours)]
        np.testing.assert_array_equal(ours, theirs)


@needs_stores
def test_both_lists_have_40_coins_in_the_hidden_coins_period():
    period = design.interval(design.load()["calendar"]["hidden"])
    size = opened("hidden").raw_table("membership").groupby("week").size()
    size = size[(size.index >= period[0]) & (size.index < period[1])]
    assert len(size) == 246 and (size >= 39).all()
