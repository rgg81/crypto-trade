"""Unknown observations remain missing; source, life and pool claims are independently bound."""

import copy
import json

import pandas as pd
import pytest
from tests.tournament.v9.unobserved_fixture import make_unobserved_store

from crypto_trade.tournament.v9 import events_1m, lifecycle, snapshot, universe, unobserved
from crypto_trade.tournament.v9.acquire.notice_availability import require_fresh_eligible
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.desk import append_universe, forward_store
from crypto_trade.tournament.v9.desk.common import Recorder
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.store import CausalStore


def test_real_temporary_source_build_preserves_missing_rows_and_exact_venue_endpoint(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    body = unobserved.load_canonical(
        fixture.canonical, fixture.frames["bars_1h"], fixture.frames["notices"]
    )
    assert body == fixture.source_receipt and body["history_complete"] is False
    assert fixture.last_observed + pd.Timedelta(hours=1) == fixture.start
    missing = fixture.frames["bars_1h"][
        (fixture.frames["bars_1h"].symbol == fixture.symbol)
        & (fixture.frames["bars_1h"].open_time >= fixture.start)
        & (fixture.frames["bars_1h"].open_time < fixture.active_end)
    ]
    assert missing.empty
    terms = lifecycle.terminations(fixture.frames["bars_1h"], {"symbols": []}, horizon=fixture.end)
    terms, proof = unobserved.apply_lifecycle_ends(
        fixture.review, fixture.frames["bars_1h"], fixture.frames["notices"], terms
    )
    acting = lifecycle.notices_from_frame(fixture.frames["notices"])
    reconciled = lifecycle.reconcile(acting, terms, {fixture.symbol}, [])
    row = reconciled.matched.iloc[0]
    assert row.last_real_bar == fixture.last_observed
    assert row.terminated_at == row.settlement_at == fixture.active_end
    assert proof[0]["observed_stop"] == fixture.start.isoformat()
    assert lifecycle.no_notice_terminations(terms, acting, []).empty
    assert lifecycle.settlement_intervals(terms, acting, [])[fixture.symbol] == [
        (fixture.active_end, None)
    ]


@pytest.mark.parametrize("mutation", ["new_bar", "resumption", "notice", "source_bytes"])
def test_source_exception_rejects_recovered_conflicting_or_changed_observations(tmp_path, mutation):
    fixture = make_unobserved_store(tmp_path)
    bars, notices = fixture.frames["bars_1h"].copy(), fixture.frames["notices"].copy()
    if mutation in ("new_bar", "resumption"):
        extra = bars[bars.symbol == fixture.symbol].tail(1).copy()
        extra.loc[:, "open_time"] = (
            fixture.start + pd.Timedelta(hours=1)
            if mutation == "new_bar"
            else fixture.active_end + pd.Timedelta(hours=1)
        )
        bars = pd.concat([bars, extra], ignore_index=True)
    elif mutation == "notice":
        notices.loc[0, "settlement_at"] += pd.Timedelta(hours=1)
    else:
        source = fixture.review["gaps"][0]["evidence"][0]["path"]
        with open(source, "ab") as stream:
            stream.write(b" ")
        with pytest.raises(ValueError, match="evidence changed"):
            unobserved.load_review(tmp_path / "raw")
        return
    with pytest.raises(ValueError):
        unobserved.verify_tail_sources(fixture.review, bars, notices)


def test_only_exact_declared_early_tail_is_accounted_not_other_missing_contracts(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    early = pd.DataFrame(
        dict(
            symbol=[fixture.symbol, "UNREVIEWEDUSDT"],
            last_bar=[fixture.last_observed, fixture.last_observed],
        )
    )
    remaining, proof = unobserved.filter_early_ends(
        fixture.review, fixture.frames["bars_1h"], early
    )
    assert remaining.symbol.tolist() == ["UNREVIEWEDUSDT"]
    assert len(proof) == 1 and proof[0]["missing_hour_openings"]


def test_pool_proof_uses_all_armed_mondays_before_volume_ranks_or_exclusions(tmp_path, monkeypatch):
    fixture = make_unobserved_store(tmp_path)
    monday = fixture.start + pd.Timedelta(weeks=1)
    checks = unobserved.pool_dependencies(
        fixture.source_receipt, fixture.frames["contracts"], [monday], POLICY.universe
    )
    assert (
        checks
        and checks[0]["reason"] == "official_final_life_closed_before_mandatory_complete_sunday"
    )
    unsafe = copy.deepcopy(fixture.source_receipt)
    unsafe["final_closures"] = []  # An internal gap end is never evidence of venue closure.
    monkeypatch.setattr(
        universe, "_complete_days", lambda *a: pytest.fail("volume read before source gate")
    )
    with pytest.raises(ValueError, match="persistence pool"):
        universe.seasoned_membership(
            aggregate_8h(fixture.frames["bars_1h"]),
            fixture.frames["contracts"],
            [monday],
            rule=POLICY.universe,
            exclusions=lambda _: frozenset({fixture.symbol}),
            unobserved=unsafe,
        )


def test_shortened_restamped_monday_proof_cannot_change_frozen_generation_scope(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    path = fixture.canonical / unobserved.MEMBERSHIP_NAME
    original = json.loads(path.read_text())
    short = original["requested_mondays"][1:]
    proof = unobserved.membership_proof(
        fixture.canonical,
        fixture.source_receipt,
        fixture.frames["contracts"],
        short,
        POLICY.universe,
    )
    atomic_json(path, proof)
    atomic_json(
        fixture.canonical / "universe_report.json",
        dict(
            status=0,
            weeks=dict(
                first=short[0],
                last=short[-1],
                count=len(short),
            ),
        ),
    )
    with pytest.raises(ValueError, match="Monday grid"):
        unobserved.generation_marker(
            fixture.canonical, fixture.frames, start=fixture.begin, end=fixture.end
        )


def test_unknown_future_metadata_is_hidden_and_visible_prefix_masks_are_clipped(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    with pytest.raises(ValueError, match="unobserved historical trade data"):
        require_fresh_eligible(fixture.store)
    full = fixture.store.manifest["sources"][unobserved.MARKER_KEY]
    assert unobserved.intervals_from_manifest(fixture.store.manifest) == (fixture.interval,)
    gen = fixture.store.root
    first_cut = fixture.start - pd.Timedelta(days=1)
    early_id = snapshot.build_is_mount(gen, tmp_path / "mounts", cut=first_cut)
    early = CausalStore.open(tmp_path / "mounts" / (snapshot.MOUNT_PREFIX + early_id))
    marker = early.manifest["sources"][unobserved.MARKER_KEY]
    assert marker["intervals"] == marker["final_closures"] == []
    encoded = json.dumps(marker)
    assert fixture.symbol not in encoded and fixture.active_end.isoformat() not in encoded
    visible_cut = fixture.start + pd.Timedelta(hours=2)
    visible_id = snapshot.build_is_mount(gen, tmp_path / "visible", cut=visible_cut)
    visible = CausalStore.open(tmp_path / "visible" / (snapshot.MOUNT_PREFIX + visible_id))
    shown = unobserved.intervals_from_manifest(visible.manifest)
    assert shown[0]["active_end"] == shown[0]["end"] == visible_cut.isoformat()
    assert visible.manifest["sources"][unobserved.MARKER_KEY]["final_closures"] == []
    earlier_cut = fixture.start + pd.Timedelta(hours=1)
    nested_id = snapshot.build_is_mount(visible.root, tmp_path / "nested", cut=earlier_cut)
    nested = CausalStore.open(tmp_path / "nested" / (snapshot.MOUNT_PREFIX + nested_id))
    assert unobserved.intervals_from_manifest(nested.manifest)[0]["end"] == earlier_cut.isoformat()
    assert full["receipt_sha256"] == marker["receipt_sha256"]


@pytest.mark.parametrize("table", ["bars_1h", "notices"])
def test_valid_but_wrong_life_alias_cannot_reuse_a_base_symbol_source_review(tmp_path, table):
    fixture = make_unobserved_store(tmp_path)
    frames = {name: frame.copy() for name, frame in fixture.frames.items()}
    rows = frames[table].symbol == fixture.symbol
    frames[table].loc[rows, "symbol"] = fixture.symbol + "@20240101"
    with pytest.raises(ValueError, match="wrong contract life alias"):
        unobserved.load_canonical(fixture.canonical, frames["bars_1h"], frames["notices"])


@pytest.mark.parametrize("incremental", [False, True])
def test_real_forward_seed_passes_unknown_mask_into_both_universe_rebuild_paths(
    tmp_path, monkeypatch, incremental
):
    fixture = make_unobserved_store(tmp_path)
    root = tmp_path / "forward"
    forward_store.seed(fixture.store.root, root, now=fixture.end)
    writer = forward_store.ForwardWriter(root)
    marker = writer.manifest[unobserved.MARKER_KEY]
    assert marker == fixture.store.manifest["sources"][unobserved.MARKER_KEY]
    # An interval without its independently evidenced final-life closure must fail before any
    # pool rank, even when a pending notice would later remove the asset from final membership.
    marker["final_closures"] = []
    if incremental:
        writer.manifest["membership_through"] = fixture.start.isoformat()
    monkeypatch.setattr(
        universe, "_complete_days", lambda *args: pytest.fail("unproved volume reached ranking")
    )
    acting = lifecycle.notices_from_frame(fixture.frames["notices"])
    with pytest.raises(ValueError, match="persistence pool"):
        append_universe.stage_universe(
            writer,
            Recorder(frozenset(), lambda message: None),
            now=fixture.end - pd.Timedelta(hours=1),
            contracts=fixture.frames["contracts"],
            notices=acting,
            available={(n.notice_id, n.symbol): n.announced_at for n in acting},
            rule=POLICY.universe,
            check=True,
            gate=None,
            gated=False,
        )


def test_minute_planner_is_unchanged_and_only_exact_approved_suffix_is_typed(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    notice = lifecycle.notices_from_frame(fixture.frames["notices"])[0]
    windows = events_1m.event_windows([notice], fixture.frames["membership"])
    assert all(
        window.start == notice.announced_at.floor("h")
        and window.end == window.start + pd.Timedelta(hours=24)
        for window in windows
    )
    item = dict(
        notice_id=notice.notice_id,
        symbol=fixture.symbol,
        **{"from": fixture.start.isoformat()},
        reason="confirmed_absent",
    )
    build = dict(
        unavailable=[item],
        provenance=[
            dict(
                notice_id=notice.notice_id,
                symbol=fixture.symbol,
                end=(fixture.active_end + pd.Timedelta(hours=1)).isoformat(),
            )
        ],
    )
    review = events_1m._review(build, [notice], unobserved=fixture.source_receipt)
    assert review["before_settlement"] == [] and review["reviewed_unobserved_trade_data"] == [
        {**item, "settlement_at": fixture.active_end.isoformat()}
    ]
    build["unavailable"][0]["from"] = (fixture.start - pd.Timedelta(minutes=1)).isoformat()
    assert events_1m._review(build, [notice], unobserved=fixture.source_receipt)[
        "before_settlement"
    ]


def test_restamped_minute_status_zero_cannot_hide_an_unapproved_missing_window(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    notices = lifecycle.notices_from_frame(fixture.frames["notices"])
    notice = notices[0]
    window = events_1m.EventWindow(
        notice.notice_id,
        notice.symbol,
        notice.announced_at.floor("h"),
        notice.announced_at.floor("h") + pd.Timedelta(hours=24),
    )
    item = dict(
        notice_id=notice.notice_id,
        symbol=fixture.symbol,
        **{"from": window.start.isoformat()},
        reason="confirmed_absent",
    )
    build = dict(
        unavailable=[item],
        provenance=[
            dict(notice_id=notice.notice_id, symbol=fixture.symbol, end=window.end.isoformat())
        ],
    )
    atomic_json(
        fixture.canonical / "events_1m_report.json",
        dict(
            status=0,
            build=build,
            review=events_1m._review(build, notices, unobserved=fixture.source_receipt),
            unobserved_trade_data=unobserved.minute_coverage(
                fixture.canonical,
                fixture.source_receipt,
                [window],
                [item],
                fixture.frames["klines_1m_events"],
            ),
        ),
    )
    with pytest.raises(ValueError, match="minute coverage failure"):
        unobserved.generation_marker(
            fixture.canonical, fixture.frames, start=fixture.begin, end=fixture.end
        )


@pytest.mark.parametrize("mutation", ["source", "membership", "minutes", "life_map"])
def test_missing_or_changed_gap_provenance_refuses_snapshot(tmp_path, mutation):
    fixture = make_unobserved_store(tmp_path)
    if mutation == "source":
        atomic_json(
            fixture.canonical / "lifecycle_report.json",
            dict(unobserved_trade_data={"expected": True}),
        )
        (fixture.canonical / unobserved.CANONICAL_NAME).unlink()
    elif mutation == "membership":
        (fixture.canonical / unobserved.MEMBERSHIP_NAME).unlink()
    elif mutation == "minutes":
        (fixture.canonical / "events_1m_report.json").unlink()
    else:
        atomic_json(fixture.canonical / "settlements.json", {})
    with pytest.raises(ValueError):
        unobserved.generation_marker(
            fixture.canonical, fixture.frames, start=fixture.begin, end=fixture.end
        )
