"""Temporary organizer infrastructure data, with genuine missing rows and source validation.

This fixture is never a strategy example, real market performance or production provenance.
"""

from types import SimpleNamespace

import pandas as pd

from crypto_trade.tournament.v9 import events_1m, lifecycle, snapshot, synthetic, unobserved
from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.universe import covered_mondays


def make_unobserved_store(tmp_path, *, weeks=8, n_symbols=3):
    frames = synthetic.fixture_frames(n_symbols=n_symbols, weeks=weeks, start="2024-01-01")
    original = frames["notices"].iloc[0]
    settled = original.settlement_at
    first = settled.floor("D")
    archive = notices.NoticeArchive(tmp_path / "raw/notices")
    raw = dict(
        success=True,
        data=dict(
            code=original.notice_id,
            title=original.title,
            publishDate=int(original.announced_at.value // 1_000_000),
            releaseDate=int(original.announced_at.value // 1_000_000),
            body=(
                f"Binance Futures will conduct an automatic settlement on the {original.symbol} "
                f"Perpetual Contract at {settled.strftime('%Y-%m-%d %H:%M')} (UTC), "
                "and delist the contract after the settlement."
            ),
        ),
    )
    archive.put(original.notice_id, raw)
    frames["notices"] = notices.notices_frame(
        notices.parse_article(raw), {original.notice_id: archive.sha256(original.notice_id)}
    )
    affected = (
        (frames["bars_1h"].symbol == original.symbol)
        & (frames["bars_1h"].open_time >= first)
        & (frames["bars_1h"].open_time < settled)
    )
    frames["bars_1h"] = frames["bars_1h"].loc[~affected].reset_index(drop=True)
    last = frames["bars_1h"].loc[frames["bars_1h"].symbol == original.symbol, "open_time"].max()
    frames["contracts"].loc[frames["contracts"].symbol == original.symbol, "last_real_bar"] = last
    minute_gap = (
        (frames["klines_1m_events"].symbol == original.symbol)
        & (frames["klines_1m_events"].open_time >= first)
        & (frames["klines_1m_events"].open_time <= settled)
    )
    frames["klines_1m_events"] = frames["klines_1m_events"].loc[~minute_gap].reset_index(drop=True)
    evidence = unobserved.artifact(archive.root / (original.notice_id + ".json"))
    review_path = tmp_path / "independent-organizer-fixture-review.json"
    atomic_json(
        review_path,
        dict(
            schema=unobserved.CONTRACT_SCHEMA,
            decision="approved_in_principle_pending_implementation_independent_review_and_actual_verification",
            classification="synthetic_organizer_fixture",
            fresh_holdout_eligible=False,
            data_qualified=False,
            readiness_registered=False,
            pre_performance=dict(
                strategy_returns_examined=False, selection_or_ranking_performance_examined=False
            ),
            source_case=dict(
                exchange_ticker=str(original.symbol),
                official_notice_id=str(original.notice_id),
                raw_sha256=evidence["sha256"],
                announced_at=original.announced_at.isoformat(),
                official_settlement_at=settled.isoformat(),
                unknown_observations_start=first.isoformat(),
                unknown_observations_end=settled.isoformat(),
                last_observed_trade_hour_reported_by_root=last.isoformat(),
                evidence=[{**evidence, "scope": "organizer-only synthetic source envelope"}],
            ),
        ),
    )
    unobserved.declare_review(review_path, tmp_path / "raw" / unobserved.REVIEW_NAME)
    review = unobserved.load_review(tmp_path / "raw")
    spans = {str(original.symbol): [(settled, None)]}
    canonical = synthetic.write_canonical(tmp_path / "canonical", frames)
    atomic_json(canonical / "settlements.json", lifecycle.settlements_json(spans))
    body = unobserved.canonical_receipt(review, frames["bars_1h"], frames["notices"], spans)
    atomic_json(canonical / unobserved.CANONICAL_NAME, body)
    start = frames["bars_1h"].open_time.min()
    end = start + pd.Timedelta(weeks=weeks)
    mondays = covered_mondays(aggregate_8h(frames["bars_1h"]), start)
    mondays = mondays[mondays < end]
    pool = unobserved.membership_proof(
        canonical, body, frames["contracts"], mondays, POLICY.universe
    )
    atomic_json(canonical / unobserved.MEMBERSHIP_NAME, pool)
    atomic_json(
        canonical / "universe_report.json",
        dict(
            status=0,
            weeks=dict(
                first=mondays[0].isoformat(),
                last=mondays[-1].isoformat(),
                count=len(mondays),
            ),
        ),
    )
    acting = lifecycle.notices_from_frame(frames["notices"])
    windows = events_1m.event_windows(acting, frames["membership"])
    build = dict(unavailable=[], provenance=[])
    atomic_json(
        canonical / "events_1m_report.json",
        dict(
            status=0,
            build=build,
            review=events_1m._review(build, acting, unobserved=body),
            unobserved_trade_data=unobserved.minute_coverage(
                canonical, body, windows, [], frames["klines_1m_events"]
            ),
        ),
    )
    identity = snapshot.build_generation(canonical, tmp_path / "generations", start=start, end=end)
    store = CausalStore.open(tmp_path / "generations" / identity)
    return SimpleNamespace(
        store=store,
        frames=frames,
        canonical=canonical,
        review=review,
        source_receipt=body,
        interval=body["intervals"][0],
        symbol=str(original.symbol),
        start=first,
        active_end=settled,
        last_observed=last,
        begin=start,
        end=end,
    )
