"""Organizer-only native timestamp discrepancies; no real source or market is a fixture."""

import copy
import json

import pandas as pd
import pytest
from tests.tournament.v9.test_contract_life_classification import OLD_START, bars, metadata
from tests.tournament.v9.test_life_identity import approve, bundle, load, write

from crypto_trade.tournament.v9 import classification, lifecycle
from crypto_trade.tournament.v9 import life_identity as identity


def discrepancy(tmp_path, *, symbol="ORBITUSDT", zero_prefix=False):
    initial = bars(symbol).iloc[[0]]
    market = pd.concat([initial] * 8, ignore_index=True)
    market["open_time"] = pd.date_range(OLD_START, periods=8, freq="h").as_unit("us")
    if zero_prefix:
        market.loc[
            0, ["volume", "quote_volume", "trades", "taker_buy_volume", "taker_buy_quote_volume"]
        ] = 0
    first_positive = market.loc[market.volume > 0, "open_time"].min()
    launch = first_positive + pd.Timedelta(minutes=30)
    original = OLD_START + pd.Timedelta(hours=4)
    info = {**metadata(symbol), "onboardDate": int(original.value // 1_000_000)}
    value = bundle(
        tmp_path,
        symbol=symbol,
        market=market,
        spans={},
        payloads=[dict(symbols=[info]), dict(symbols=[copy.deepcopy(info)])],
        launch_at=launch,
    )
    value.launch, value.original, value.symbol = launch, original, symbol
    body = json.loads(value.review.read_bytes())
    facts = body["entries"][0]["facts"]
    facts["evidence_kind"] = classification.ONBOARD_TIME_DISCREPANCY_KIND
    _source, _info, _verdict, onboard, evidence = classification._metadata_onboard_discrepancy(
        symbol,
        [(number, payload["symbols"][0]) for number, payload in enumerate(value.payloads)],
        classification.ContractLife(symbol),
        first_positive,
        market.open_time.max(),
    )
    facts["metadata_onboard_at"] = onboard.isoformat()
    facts["metadata_versions"] = evidence
    write(value.review, body)
    approve(value)
    return value


def rebind(value):
    """A synthetic reviewer cannot authorize an unsafe classification by updating hashes."""
    for path, payload in zip(value.files, value.payloads, strict=True):
        write(path, payload)
    body = json.loads(value.review.read_bytes())
    body["context"] = identity.context(value.market, value.spans, value.files, [value.symbol])
    body["entries"][0]["binding"] = body["context"]["lives"][value.symbol]
    write(value.review, body)
    approve(value)


@pytest.mark.parametrize("zero_prefix", [False, True])
def test_explicit_time_review_preserves_metadata_and_actual_partial_hour_launch(
    tmp_path, zero_prefix
):
    value = discrepancy(tmp_path, zero_prefix=zero_prefix)
    with pytest.raises(classification.MetadataOnboardTimeConflictError):
        classification.contracts_frame(value.market, value.payloads)
    reviews = load(value)
    trace = []
    result = classification.contracts_frame(
        value.market,
        value.payloads,
        identity_reviews=reviews,
        on_classified=trace.append,
    )
    assert result.iloc[0].onboard_time == value.launch
    assert result.iloc[0].first_bar == OLD_START
    assert bool(result.iloc[0].eligible) and result.iloc[0].reasons == ""
    assert trace[0]["metadata_input"] == 0
    assert trace[0]["metadata_onboard_time"] == value.original.isoformat()
    assert (
        trace[0]["identity_review"]["source_kind"] == classification.ONBOARD_TIME_DISCREPANCY_KIND
    )
    assert trace[0]["identity_review"]["publisher_launch_at"] == value.launch.isoformat()
    receipt = reviews.receipt()
    facts = receipt["entries"][0]["facts"]
    assert facts["metadata_onboard_at"] == value.original.isoformat()
    assert [row["metadata_input"] for row in facts["metadata_versions"]] == [0, 1]
    assert receipt["fresh_holdout_eligible"] is False
    assert all(
        info["onboardDate"] == int(value.original.value // 1_000_000)
        for payload in value.payloads
        for info in payload["symbols"]
    )


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("underlyingType", "EQUITY"),
        ("underlyingSubType", ["Stock"]),
        ("contractType", "TRADIFI_PERPETUAL"),
        ("quoteAsset", "USDC"),
        ("marginAsset", "BUSD"),
        ("baseAsset", "ANOTHER"),
    ],
)
def test_independent_time_review_cannot_change_any_native_metadata_exclusion(
    tmp_path, field, replacement
):
    value = discrepancy(tmp_path)
    value.payloads[1]["symbols"][0][field] = replacement
    rebind(value)
    with pytest.raises(classification.UnreviewedSymbolError, match="cannot override"):
        load(value)


def test_two_actual_onboardings_remain_an_unreconciled_identity_conflict(tmp_path):
    value = discrepancy(tmp_path)
    value.payloads[1]["symbols"][0]["onboardDate"] += 3_600_000
    rebind(value)
    with pytest.raises(classification.UnreviewedSymbolError, match="one unchanged"):
        load(value)


def test_time_review_requires_exact_first_positive_hour_not_a_tolerance(tmp_path):
    value = discrepancy(tmp_path)
    value.market.loc[0, "volume"] = 0.0
    rebind(value)
    with pytest.raises(ValueError, match="first-positive hour"):
        load(value)


@pytest.mark.parametrize("change", ["time", "version", "missing"])
def test_even_reapproved_review_retains_every_actual_metadata_version(tmp_path, change):
    value = discrepancy(tmp_path)
    body = json.loads(value.review.read_bytes())
    facts = body["entries"][0]["facts"]
    if change == "time":
        facts["metadata_onboard_at"] = value.launch.isoformat()
    elif change == "version":
        facts["metadata_versions"] = facts["metadata_versions"][:1]
    else:
        del facts["metadata_versions"]
    write(value.review, body)
    approve(value)
    with pytest.raises(ValueError, match="original metadata"):
        load(value)


def test_missing_identity_review_cannot_be_repurposed_to_correct_existing_metadata(tmp_path):
    value = discrepancy(tmp_path)
    body = json.loads(value.review.read_bytes())
    body["entries"][0]["facts"]["evidence_kind"] = "official_launch"
    write(value.review, body)
    approve(value)
    with pytest.raises(ValueError, match="evidence kind"):
        classification.contracts_frame(value.market, value.payloads, identity_reviews=load(value))


def test_direct_classification_cannot_swap_unbound_metadata_after_loading_review(tmp_path):
    value = discrepancy(tmp_path)
    reviews = load(value)
    altered = copy.deepcopy(value.payloads)
    for payload in altered:
        payload["symbols"][0]["onboardDate"] += 3_600_000
    with pytest.raises(classification.UnreviewedSymbolError, match="does not bind"):
        classification.contracts_frame(value.market, altered, identity_reviews=reviews)


def test_generation_replays_time_correction_and_exposes_only_opaque_classification(tmp_path):
    value = discrepancy(tmp_path / "review-inputs")
    reviews = load(value)
    contracts = classification.contracts_frame(
        value.market, value.payloads, identity_reviews=reviews
    )
    canonical = tmp_path / "canonical"
    write(canonical / "settlements.json", {})
    write(canonical / identity.CANONICAL_NAME, reviews.receipt())
    write(
        canonical / "lifecycle_report.json",
        dict(
            contract_identity=True,
            inputs=dict(exchange_info=[identity.artifact(path)[1] for path in value.files]),
        ),
    )
    frames = dict(bars_1h=value.market, contracts=contracts)
    marker = identity.generation_marker(canonical, frames)[identity.MARKER_KEY]
    assert set(marker) == {"classification", "fresh_holdout_eligible", "receipt_sha256"}
    assert marker["fresh_holdout_eligible"] is False
    assert value.symbol not in json.dumps(marker) and "metadata" not in json.dumps(marker)
    altered = contracts.copy()
    altered.loc[0, "onboard_time"] = value.original
    with pytest.raises(ValueError, match="contract identity"):
        identity.generation_marker(canonical, {**frames, "contracts": altered})


def test_time_review_preserves_the_separate_later_equity_life(tmp_path):
    from tests.tournament.v9.test_contract_life_classification import intervals

    symbol = "REUSEDUSDT"
    original = OLD_START + pd.Timedelta(hours=4)
    payloads = [
        dict(symbols=[metadata(symbol, equity=True)]),
        dict(symbols=[{**metadata(symbol), "onboardDate": int(original.value // 1_000_000)}]),
    ]
    value = bundle(
        tmp_path,
        symbol=symbol,
        payloads=payloads,
        launch_at=OLD_START + pd.Timedelta(minutes=30),
    )
    body = json.loads(value.review.read_bytes())
    binding = body["entries"][0]["binding"]
    life = lifecycle.classification_lives(intervals(symbol))[symbol][0]
    _source, _info, _verdict, onboard, evidence = classification._metadata_onboard_discrepancy(
        symbol,
        [(i, payload["symbols"][0]) for i, payload in enumerate(payloads)],
        life,
        pd.Timestamp(binding["first_positive_bar"]),
        pd.Timestamp(binding["last_positive_bar"]),
    )
    body["entries"][0]["facts"].update(
        evidence_kind=classification.ONBOARD_TIME_DISCREPANCY_KIND,
        metadata_onboard_at=onboard.isoformat(),
        metadata_versions=evidence,
    )
    write(value.review, body)
    approve(value)
    result = classification.contracts_frame(
        value.market,
        payloads,
        lives=lifecycle.classification_lives(value.spans),
        identity_reviews=load(value),
    ).set_index("symbol")
    assert bool(result.loc[symbol, "eligible"])
    assert not bool(result.loc[result.index != symbol, "eligible"].iloc[0])
    assert "forbidden-underlying-type" in result.loc[result.index != symbol, "reasons"].iloc[0]


def test_one_planning_pass_reports_all_time_and_unreviewable_metadata_gates(tmp_path):
    values = [
        discrepancy(tmp_path / str(i), symbol=s) for i, s in enumerate(("ORBITUSDT", "NOVAUSDT"))
    ]
    stock = copy.deepcopy(values[0].payloads[0]["symbols"][0])
    stock.update(symbol="SPECTRAUSDT", baseAsset="SPECTRA", underlyingType="EQUITY")
    stock_market = values[0].market.copy()
    stock_market["symbol"] = "SPECTRAUSDT"
    empty = values[0].market.copy()
    empty["symbol"], empty["volume"] = "EMPTYUSDT", 0.0
    market = pd.concat(
        [value.market for value in values] + [stock_market, empty], ignore_index=True
    )
    bars_path = tmp_path / "bars_1h.parquet"
    market.to_parquet(bars_path)
    payload = dict(symbols=[value.payloads[0]["symbols"][0] for value in values] + [stock])
    metadata_path = write(tmp_path / "all-metadata.json", payload)
    report = write(
        tmp_path / "lifecycle_report.json",
        dict(
            reconciliation=dict(matched=[], unmatched=[], outside_pool=[], no_notice=[]),
            settlements=dict(intervals=0),
            inputs=dict(
                bars_1h=identity.artifact(bars_path)[1],
                exchange_info=[identity.artifact(metadata_path)[1]],
            ),
        ),
    )
    result = identity.plan_from_report(report)
    assert result["required_lives"] == ["NOVAUSDT", "ORBITUSDT"]
    assert set(result["required_evidence"].values()) == {
        classification.ONBOARD_TIME_DISCREPANCY_KIND
    }
    assert {row["life"] for row in result["gate_diagnostics"]} == {"NOVAUSDT", "ORBITUSDT"}
    assert {row["life"] for row in result["unreviewable_gates"]} == {"SPECTRAUSDT", "EMPTYUSDT"}
    assert result["counts"]["populated_lives"] == 4
    assert result["planning_only"] is True and result["readiness_registered"] is False
