"""A real temporary bootstrap/relisting path; never market or participant evidence."""

import hashlib
import json
from types import SimpleNamespace

import pandas as pd
import pytest
from tests.tournament.v9.test_contract_life_classification import metadata
from tests.tournament.v9.unobserved_fixture import make_unobserved_store

from crypto_trade.tournament.v9 import lifecycle, unobserved
from crypto_trade.tournament.v9.acquire import notice_availability as availability
from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.bars import clip
from crypto_trade.tournament.v9.datasets import TIMESTAMP


@pytest.fixture
def bootstrap_case(tmp_path):
    base = make_unobserved_store(tmp_path / "source")
    symbol = base.symbol
    actual = base.frames["bars_1h"]
    current = actual[actual.symbol == symbol]
    resumed = current.open_time.min()
    assert current.loc[current.volume > 0, "open_time"].min() == resumed
    settled = resumed - pd.Timedelta(days=10)
    first = settled - pd.Timedelta(days=10)
    old_hours = pd.date_range(first, settled, freq="h")
    gap_hours = pd.date_range(settled + pd.Timedelta(hours=1), resumed, freq="h", inclusive="left")
    template = current.iloc[[0]]
    old = pd.concat([template] * len(old_hours), ignore_index=True)
    old["open_time"] = old_hours.as_unit("us")
    gap = pd.concat([template] * len(gap_hours), ignore_index=True)
    gap["open_time"] = gap_hours.as_unit("us")
    gap.loc[
        :, ["volume", "quote_volume", "trades", "taker_buy_volume", "taker_buy_quote_volume"]
    ] = 0
    market = (
        pd.concat([actual, old, gap]).sort_values(["symbol", "open_time"]).reset_index(drop=True)
    )
    archive = notices.NoticeArchive(tmp_path / "source/raw/notices")
    code = "b" * 32
    archive.put(
        code,
        dict(
            success=True,
            data=dict(
                code=code,
                title=f"Binance Futures Will Delist {symbol} Perpetual Contract",
                publishDate=int((settled - pd.Timedelta(days=2)).value // 1_000_000),
                body=(
                    f"Binance Futures will conduct an automatic settlement on the {symbol} "
                    f"Perpetual Contract at {settled.strftime('%Y-%m-%d %H:%M')} (UTC), "
                    "and delist the contract after the settlement."
                ),
            ),
        ),
    )
    parsed_report = notices.parse_archive(archive)
    parsed = parsed_report.frame
    input_path = archive.root / "bootstrap-parsed.parquet"
    parsed.to_parquet(input_path, index=False)
    entries = []
    for case in parsed_report.review:
        article_code = case["code"]
        quote = notices.article_text(archive.get(article_code)["data"])
        entries.append(
            dict(
                notice_id=article_code,
                raw_sha256=archive.sha256(article_code),
                operative_projection_sha256=availability.projection_sha256(
                    parsed[parsed.notice_id == article_code]
                ),
                method="publisher_scoped_unchanged_projection",
                available_at=None,
                bound=None,
                scope_quote=quote,
                scope_quote_sha256=hashlib.sha256(quote.encode()).hexdigest(),
                assumption=(
                    "Organizer-only synthetic publisher fixtures supply nominal metadata and "
                    "their unchanged operative bodies together. This synthetic reconstruction "
                    "never certifies real original-body visibility or production readiness."
                ),
                evidence=[
                    dict(
                        path=str(archive.root / (article_code + ".json")),
                        sha256=archive.sha256(article_code),
                        url=notices.article_url(article_code),
                    )
                ],
                related_notice=None,
            )
        )
    overrides = archive.root / "bootstrap-availability-review.json"
    atomic_json(
        overrides,
        dict(
            schema=availability.OVERRIDE_SCHEMA,
            input_sha256=hashlib.sha256(input_path.read_bytes()).hexdigest(),
            entries=entries,
        ),
    )
    notice_path = archive.root / "bootstrap-notices.parquet"
    availability.apply_overrides(archive, input_path, overrides, notice_path)
    parsed = pd.read_parquet(notice_path)
    canonical = tmp_path / "bootstrap-canonical"
    canonical.mkdir()
    bars_path = canonical / "bars_1h.parquet"
    market.to_parquet(bars_path, index=False)
    current_metadata = []
    for row in base.frames["contracts"].itertuples(index=False):
        item = metadata(str(row.symbol))
        item.update(
            onboardDate=int(
                (resumed if str(row.symbol) == symbol else row.onboard_time).value // 1_000_000
            ),
            deliveryDate=4133404800000,
            status="TRADING",
        )
        current_metadata.append(item)
    historical = metadata(symbol)
    historical.update(
        onboardDate=int(first.value // 1_000_000), deliveryDate=int(settled.value // 1_000_000)
    )
    paths = []
    for name, entries in (("current", current_metadata), ("historical", [historical])):
        path = tmp_path / f"{name}-exchange-info.json"
        atomic_json(path, dict(symbols=entries))
        paths.append(path)
    pool = tmp_path / "pool.json"
    atomic_json(pool, dict(symbols=sorted(actual.symbol.unique())))
    rulings = tmp_path / "adjudications.json"
    atomic_json(rulings, [])
    inputs = lifecycle.LifecycleInputs(
        bars_1h=bars_path,
        notices=notice_path,
        adjudications=rulings,
        exchange_info=tuple(paths),
        archive_symbols=pool,
        pool=pool,
    )
    spans = {symbol: [(settled, resumed), (base.active_end, None)]}
    dead = pd.DataFrame(
        dict(symbol=pd.Series([], dtype="str"), first_dead_hour=pd.Series([], dtype=TIMESTAMP))
    )
    effective, cut_report = clip(market, spans, dead)
    return SimpleNamespace(
        base=base,
        symbol=symbol,
        raw=market,
        effective=effective,
        cuts=cut_report,
        notices=parsed,
        spans=spans,
        canonical=canonical,
        inputs=inputs,
        settled=settled,
        resumed=resumed,
    )


def test_real_bootstrap_then_clipped_and_renamed_lifecycle_preserves_receipt(bootstrap_case):
    value = bootstrap_case
    raw_bytes = value.inputs.bars_1h.read_bytes()
    first = lifecycle.build_lifecycle(value.inputs, value.canonical, log=lambda message: None)
    assert first.status == 0, first.report["errors"]
    assert value.inputs.bars_1h.read_bytes() == raw_bytes
    projection = first.report["unobserved_trade_data"]["bar_life_projection"]
    assert projection["bootstrap_projection"] is True
    assert projection["actual_bars_rewritten"] is False
    assert projection["bars_dropped"] == int(value.cuts.bars_dropped.sum()) > 0
    assert projection["traded_bars_dropped"] == 1  # permitted settlement-boundary candle
    receipt_path = value.canonical / unobserved.CANONICAL_NAME
    receipt = json.loads(receipt_path.read_text())
    original_notices = pd.read_parquet(value.canonical / "notices.parquet")
    with pytest.raises(ValueError, match="settled->resumed gap"):
        unobserved.load_canonical(value.canonical, value.raw, original_notices)
    value.effective.to_parquet(value.inputs.bars_1h, index=False)
    second = lifecycle.build_lifecycle(value.inputs, value.canonical, log=lambda message: None)
    assert second.status == 0, second.report["errors"]
    assert json.loads(receipt_path.read_text()) == receipt
    assert second.report["unobserved_trade_data"]["bar_life_projection"]["bars_dropped"] == 0
    assert lifecycle.lives_command(value.canonical, log=lambda message: None) == 0
    renamed = pd.read_parquet(value.inputs.bars_1h)
    assigned_notices = pd.read_parquet(value.canonical / "notices.parquet")
    assert unobserved.load_canonical(value.canonical, renamed, assigned_notices) == receipt
    assert json.loads(receipt_path.read_text()) == receipt
    assert (
        unobserved.canonical_receipt(value.base.review, renamed, assigned_notices, value.spans)
        == receipt
    )
    bad_alias = renamed.copy()
    selected = bad_alias.symbol.str.contains("@")
    bad_alias.loc[selected, "symbol"] = value.symbol
    with pytest.raises(ValueError, match="wrong contract life alias"):
        unobserved.load_canonical(value.canonical, bad_alias, assigned_notices)
    after_final = renamed[renamed.symbol == receipt["intervals"][0]["symbol"]].iloc[[-1]].copy()
    after_final["open_time"] = pd.DatetimeIndex([value.base.active_end.ceil("h")]).as_unit("us")
    after_final.loc[
        :, ["volume", "quote_volume", "trades", "taker_buy_volume", "taker_buy_quote_volume"]
    ] = 0
    with pytest.raises(ValueError, match="already-clipped settlement bars"):
        unobserved.load_canonical(
            value.canonical,
            pd.concat([renamed, after_final], ignore_index=True)
            .sort_values(["symbol", "open_time"])
            .reset_index(drop=True),
            assigned_notices,
        )
    changed = {
        value.symbol: [
            (value.settled, value.resumed),
            (value.base.active_end + pd.Timedelta(hours=1), None),
        ]
    }
    atomic_json(value.canonical / "settlements.json", lifecycle.settlements_json(changed))
    with pytest.raises(ValueError):
        unobserved.load_canonical(value.canonical, renamed, assigned_notices)


@pytest.mark.parametrize("bad", ["late_positive_gap", "recovered_unknown_tail"])
def test_bootstrap_projection_cannot_hide_unapproved_observations(bootstrap_case, bad):
    value = bootstrap_case
    altered = value.raw.copy()
    if bad == "late_positive_gap":
        row = (altered.symbol == value.symbol) & (
            altered.open_time == value.settled + pd.Timedelta(hours=1)
        )
        altered.loc[row, "volume"] = 1.0
        message = "trades inside its settlement interval"
    else:
        extra = altered[altered.symbol == value.symbol].iloc[[0]].copy()
        extra["open_time"] = pd.DatetimeIndex([value.base.start]).as_unit("us")
        altered = (
            pd.concat([altered, extra]).sort_values(["symbol", "open_time"]).reset_index(drop=True)
        )
        message = "overlaps an actual observed trade bar"
    with pytest.raises(ValueError, match=message):
        unobserved.canonical_receipt(
            value.base.review, altered, value.notices, value.spans, bootstrap_projection=True
        )


def test_only_explicit_unsplit_checked_bootstrap_can_request_projection(bootstrap_case):
    value = bootstrap_case
    with pytest.raises(ValueError, match="explicit boolean"):
        unobserved.canonical_receipt(
            value.base.review, value.raw, value.notices, value.spans, bootstrap_projection="true"
        )
    split = lifecycle.split_lives(
        {"bars_1h": value.effective, "notices": value.notices}, value.spans
    )
    with pytest.raises(ValueError, match="unsplit ticker"):
        unobserved.canonical_receipt(
            value.base.review,
            split.frames["bars_1h"],
            split.frames["notices"],
            value.spans,
            bootstrap_projection=True,
        )
    result = lifecycle.build_lifecycle(
        value.inputs, value.canonical, log=lambda message: None, check_clip=False
    )
    assert result.status != 0
    assert not (value.canonical / "settlements.json").exists()
    assert not (value.canonical / unobserved.CANONICAL_NAME).exists()
