"""Synthetic organizer-only coverage tests; no real data or readiness receipts are used."""

import json

import pandas as pd
import pytest
from tests.tournament.v9.test_inherited_open_interest import make_store, whole_days

from crypto_trade.tournament.v9 import oi_scope, provenance, snapshot
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.desk.forward_store import ForwardWriter, seed
from crypto_trade.tournament.v9.open_interest import assemble_open_interest
from crypto_trade.tournament.v9.store import (
    CausalStore,
    GenerationError,
    canonical_json,
    open_forward,
)
from crypto_trade.tournament.v9.synthetic import fixture_facts, fixture_frames, write_canonical


@pytest.fixture
def scope(tmp_path):
    settings = dict(n_symbols=4, weeks=2)
    frames, facts = fixture_frames(**settings), fixture_facts(**settings)
    canonical = write_canonical(tmp_path / "canonical", frames)
    symbols = sorted(set(frames["bars_1h"]["symbol"]))
    days = [
        (facts.start.floor("D") - pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
        facts.start.strftime("%Y-%m-%d"),
    ]
    store = make_store(tmp_path / "own-v9-raw", whole_days(["BTCUSDT"], days))
    keys = list(store.available_keys("metrics_daily"))
    entries = {
        symbol: dict(
            listed=2, first=days[0], last=days[-1], gaps=[], unverifiable=[], orphan_checksums=[]
        )
        if symbol == "BTCUSDT"
        else dict(listed=0, first=None, last=None, gaps=[], unverifiable=[], orphan_checksums=[])
        for symbol in symbols
    }
    catalog = tmp_path / "fresh-catalog.json"
    atomic_json(
        catalog,
        dict(
            kind="metrics_daily",
            start=days[0],
            end=(facts.end - pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
            keys=[str(key) for key in keys],
            symbols=entries,
        ),
    )
    symbol_file = tmp_path / "scope-symbols.json"
    atomic_json(symbol_file, dict(symbols=symbols))
    plan, required = oi_scope.plan_scope(
        canonical, catalog, start=facts.start, end=facts.end, symbols=symbols
    )
    actual = assemble_open_interest(
        store, symbols, start=facts.start, end=facts.end, workers=1
    ).frame
    actual.to_parquet(canonical / "open_interest_1h.parquet", index=False)
    frames["open_interest_1h"] = actual
    acquisition = oi_scope.acquisition_identity(store, required)
    return dict(
        root=tmp_path,
        frames=frames,
        facts=facts,
        canonical=canonical,
        symbols=symbols,
        catalog=catalog,
        store=store,
        keys=required,
        plan=plan,
        acquisition=acquisition,
        symbol_file=symbol_file,
    )


def seal(scope):
    return oi_scope.write_coverage(
        scope["canonical"],
        scope["plan"],
        scope["acquisition"],
        scope["store"],
        scope["frames"]["open_interest_1h"],
        symbols_file=scope["symbol_file"],
    )


def validate(scope):
    return oi_scope.validate_canonical(
        scope["canonical"], scope["frames"], start=scope["facts"].start, end=scope["facts"].end
    )


def generation(scope, monkeypatch=None):
    seal(scope)
    if monkeypatch is not None:
        marker = {"classification": "synthetic_reconstruction", "fresh_eligible": False}
        monkeypatch.setattr(
            snapshot,
            "_notice_availability_sources",
            lambda *args: {"notice_availability_classification": marker},
        )
    identity = snapshot.build_generation(
        scope["canonical"],
        scope["root"] / "gen",
        start=scope["facts"].start,
        end=scope["facts"].end,
    )
    return scope["root"] / "gen" / identity


def test_scope_is_all_carried_members_notices_and_benchmarks_intersect_actual_bars(scope):
    facts = scope["facts"]
    bars = scope["frames"]["bars_1h"][["symbol", "open_time"]]
    names = scope["symbols"]
    other = [name for name in names if name not in ("BTCUSDT", "ETHUSDT")]
    extra = pd.DataFrame(dict(symbol=["EXTRAUSDT"], open_time=[facts.start]))
    frames = dict(
        bars_1h=pd.concat([bars, extra], ignore_index=True),
        membership=pd.DataFrame(
            dict(symbol=[other[0]], week=[facts.start - pd.Timedelta(weeks=10)])
        ),
        notices=pd.DataFrame(dict(symbol=[other[1], "GHOSTUSDT"])),
    )
    actual = oi_scope.exposure_symbols(frames, start=facts.start, end=facts.end)
    assert actual == names
    assert "EXTRAUSDT" not in actual and "GHOSTUSDT" not in actual


def test_verified_real_local_archive_coverage_binds_full_history_and_prior_day(scope):
    assert len(scope["keys"]) == 2
    assert scope["keys"][0].period < scope["facts"].start.strftime("%Y-%m-%d")
    seal(scope)
    metadata = validate(scope)
    assert metadata["covered_symbols"] == scope["symbols"]
    assert (
        oi_scope.metadata_problems(metadata, start=scope["facts"].start, end=scope["facts"].end)
        == []
    )
    assert scope["frames"]["open_interest_1h"]["n_obs"].gt(0).any()


@pytest.mark.parametrize("omission", ["prior-boundary", "listed-key", "symbol-listing", "superset"])
def test_catalog_or_acquired_scope_omissions_fail_before_a_coverage_receipt(scope, omission):
    catalog = json.loads(scope["catalog"].read_bytes())
    symbols = scope["symbols"]
    if omission == "prior-boundary":
        catalog["start"] = scope["facts"].start.strftime("%Y-%m-%d")
    elif omission == "listed-key":
        catalog["keys"] = catalog["keys"][1:]
    elif omission == "symbol-listing":
        del catalog["symbols"][symbols[-1]]
    else:
        symbols = [name for name in symbols if name != "BTCUSDT"]
    atomic_json(scope["catalog"], catalog)
    with pytest.raises(oi_scope.OIScopeError):
        oi_scope.plan_scope(
            scope["canonical"],
            scope["catalog"],
            start=scope["facts"].start,
            end=scope["facts"].end,
            symbols=symbols,
        )
    assert not (scope["canonical"] / oi_scope.RECEIPT_NAME).exists()


def test_a_missing_listed_previous_day_archive_is_not_excused_by_current_day_coverage(scope):
    key = scope["keys"][0]
    scope["store"].path(key).unlink()
    with pytest.raises(oi_scope.OIScopeError, match="not verified/stored"):
        oi_scope.acquisition_identity(scope["store"], scope["keys"])


@pytest.mark.parametrize("artifact", ["symbols", "catalog", "input", "raw", "output"])
def test_stale_or_changed_evidence_cannot_reuse_an_old_coverage_receipt(scope, artifact):
    seal(scope)
    if artifact == "symbols":
        atomic_json(scope["symbol_file"], dict(symbols=scope["symbols"][:-1]))
    elif artifact == "catalog":
        raw = json.loads(scope["catalog"].read_bytes())
        raw["independently_changed"] = True
        atomic_json(scope["catalog"], raw)
    elif artifact == "input":
        (scope["canonical"] / "membership.parquet").write_bytes(b"changed exact input")
    elif artifact == "raw":
        path = scope["store"].path(scope["keys"][0])
        data = path.read_bytes()
        path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    else:
        changed = scope["frames"]["open_interest_1h"].copy()
        changed.loc[0, "oi"] += 1
        scope["frames"]["open_interest_1h"] = changed
    with pytest.raises(oi_scope.OIScopeError):
        validate(scope)


def test_life_alias_normalization_allows_only_relabeling_exact_oi_values(scope):
    original = scope["frames"]["open_interest_1h"]
    renamed = original.copy()
    renamed["symbol"] = renamed["symbol"].map(lambda name: name + "@20210104")
    assert oi_scope.oi_semantics_sha256(renamed) == oi_scope.oi_semantics_sha256(original)
    renamed.loc[0, "n_obs"] += 1
    assert oi_scope.oi_semantics_sha256(renamed) != oi_scope.oi_semantics_sha256(original)


def test_wrong_valid_life_alias_cannot_hide_rows_even_when_normalized_hash_matches(scope):
    seal(scope)
    original = scope["frames"]["open_interest_1h"]
    wrong = original.copy()
    wrong["symbol"] = wrong["symbol"].map(lambda name: name + "@20210105")
    assert oi_scope.oi_semantics_sha256(wrong) == oi_scope.oi_semantics_sha256(original)
    scope["frames"]["open_interest_1h"] = wrong
    with pytest.raises(oi_scope.OIScopeError, match="life assignment"):
        validate(scope)


def test_legitimate_life_assignment_is_derived_from_bound_settlement_times(scope):
    frame = scope["frames"]["open_interest_1h"].copy()
    atomic_json(
        scope["canonical"] / "settlements.json",
        {"BTCUSDT": [["2021-01-02T00:00:00Z", "2021-01-04T00:00:00Z"]]},
    )
    frame["symbol"] = "BTCUSDT@20210104"
    oi_scope._validate_life_assignment(scope["canonical"], frame)
    frame["symbol"] = "BTCUSDT@20210105"
    with pytest.raises(oi_scope.OIScopeError, match="life assignment"):
        oi_scope._validate_life_assignment(scope["canonical"], frame)


def test_snapshot_validates_final_scope_and_mount_hides_future_members_in_metadata(scope):
    gen = generation(scope)
    parent = snapshot.verify_generation(gen)
    assert parent["oi_scope"]["covered_symbols"] == scope["symbols"]
    cut = scope["facts"].start + pd.Timedelta(weeks=1)
    identity = snapshot.build_is_mount(gen, scope["root"] / "mounts", cut=cut)
    mount = scope["root"] / "mounts" / ("is-" + identity)
    # build_is_mount returns its id; the directory has the documented prefix.
    if not mount.exists():
        mount = scope["root"] / "mounts" / identity
    held = snapshot.verify_generation(mount)
    visible = CausalStore.open(mount).symbols
    metadata = held["oi_scope"]
    assert metadata["covered_symbols"] == list(visible)
    assert metadata["required_symbols"] == list(visible)
    assert set(metadata["acquired_tickers"]) == set(visible)
    for future in set(scope["symbols"]) - set(visible):
        assert future not in json.dumps(metadata)
    assert pd.Timestamp(metadata["end"]) == cut


def test_forward_seed_and_commit_preserve_both_scope_and_notice_classification(scope, monkeypatch):
    gen = generation(scope, monkeypatch)
    root = scope["root"] / "forward"
    seed(gen, root, now=scope["facts"].end)
    writer = ForwardWriter(root)
    original = writer.manifest["oi_scope"]
    marker = writer.manifest["notice_availability_classification"]
    writer.commit(
        funding_end=writer.end,
        membership_through=writer.membership_through,
        at=writer.end,
        segment={},
        meta={"synthetic_component_check": True},
    )
    actual = open_forward(root, verify="appendlog").manifest
    assert actual["oi_scope"] == original
    assert actual["notice_availability_classification"] == marker
    assert marker["fresh_eligible"] is False


def test_new_forward_exposure_refuses_before_commit_until_full_history_is_backfilled(scope):
    gen = generation(scope)
    root = scope["root"] / "forward"
    seed(gen, root, now=scope["facts"].end)
    writer = ForwardWriter(root)
    original = writer.id
    writer.prepare(rows=writer.rows, oi_rows=writer.oi_rows, symbols=["NEWUSDT"])
    members = writer.frozen.table("membership")
    row = members.iloc[[0]].copy()
    row["week"], row["symbol"], row["rank"] = writer.end, "NEWUSDT", 1
    writer.replace_table("membership", pd.concat([members, row], ignore_index=True))
    with pytest.raises(oi_scope.OIScopeError, match="backfill"):
        writer.commit(
            funding_end=writer.end,
            membership_through=writer.end,
            at=writer.end,
            segment={"membership": row},
            meta={},
        )
    assert open_forward(root, verify="appendlog").id == original


def test_forward_manifest_cannot_drop_scope_bound_to_seed(scope):
    gen = generation(scope)
    root = scope["root"] / "forward"
    seed(gen, root, now=scope["facts"].end)
    manifest = root / "manifest.json"
    body = json.loads(manifest.read_bytes())
    del body["oi_scope"]
    manifest.write_bytes(canonical_json(body))
    with pytest.raises(GenerationError, match="metadata differs"):
        open_forward(root, verify="appendlog")


def test_production_provenance_refuses_missing_oi_evidence_even_with_a_build_stamp(scope):
    identity = snapshot.build_generation(
        scope["canonical"],
        scope["root"] / "without-scope",
        start=scope["facts"].start,
        end=scope["facts"].end,
    )
    gen = scope["root"] / "without-scope" / identity
    provenance.write_build_manifest(gen, commit="0" * 40)
    problems = provenance.provenance_problems(gen, check_commit=False)
    assert any("OI exposure coverage" in problem for problem in problems)
