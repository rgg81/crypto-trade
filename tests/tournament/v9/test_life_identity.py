"""Temporary organizer-only primary-source/identity fixtures, never market or readiness evidence."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
from tests.tournament.v9.test_contract_life_classification import (
    OLD_START,
    RESUMED,
    SETTLED,
    bars,
    intervals,
    metadata,
)

from crypto_trade.tournament.v9 import classification, lifecycle
from crypto_trade.tournament.v9 import life_identity as identity
from crypto_trade.tournament.v9.artifacts import atomic_json, digest


def write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, body)
    return path


def approve(bundle):
    """Explicit synthetic independent reviewer fixture, confined to this temporary test root."""
    body = json.loads(bundle.review.read_bytes())
    checked = [
        identity.source_projection(source) for row in body["entries"] for source in row["sources"]
    ]
    unique = {digest(source): source for source in checked}
    write(
        bundle.approval,
        dict(
            schema=identity.APPROVAL_SCHEMA,
            decision="approved",
            independent=True,
            reviewer="synthetic-organizer-independent-reviewer",
            unresolved_findings=[],
            review_sha256=identity.artifact(bundle.review)[1]["sha256"],
            context_sha256=digest(body["context"]),
            sources_sha256=digest([unique[key] for key in sorted(unique)]),
        ),
    )


def bundle(
    tmp_path,
    *,
    preexisting=False,
    symbol="REUSEDUSDT",
    market=None,
    spans=None,
    payloads=None,
    names=None,
    launch_at=OLD_START,
):
    market = bars(symbol) if market is None else market
    spans = intervals(symbol) if spans is None else spans
    payloads = [dict(symbols=[metadata(symbol, equity=True)])] if payloads is None else payloads
    names = [symbol] if names is None else names
    files = [write(tmp_path / f"metadata-{i}.json", value) for i, value in enumerate(payloads)]
    publication = launch_at - pd.Timedelta(days=1)
    code = "a" * 32
    text = (
        f"{symbol} is a USDT-margined perpetual contract for Organizer Token, "
        "a native blockchain utility token. Trading will launch at "
        f"{launch_at.strftime('%Y-%m-%d %H:%M')} (UTC)."
    )
    raw = dict(
        success=True,
        data=dict(
            code=code,
            title="Organizer source fixture",
            publishDate=int(publication.value // 1_000_000),
            body=text,
        ),
    )
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=raw))
    )
    source_root = tmp_path / "raw/identity"
    with client:
        source = identity.capture_source(source_root, code=code, client=client)
    source["quotes"] = [text]
    ctx = identity.context(market, spans, files, names)
    entries = []
    for name in names:
        facts = dict(
            evidence_kind="preexisting_before_window" if preexisting else "official_launch",
            underlying_kind="native_crypto_token",
            underlying_name="Organizer Token",
            contract_kind="usdt_perpetual",
            settlement_asset="USDT",
            publisher_publication_at=publication.isoformat(),
            publisher_publication_precision="millisecond",
            publisher_launch_at=None if preexisting else launch_at.isoformat(),
            publisher_launch_precision="unknown" if preexisting else "minute",
            preexisting_by=publication.isoformat() if preexisting else None,
            original_body_visibility="unknown",
        )
        entries.append(dict(binding=ctx["lives"][name], facts=facts, sources=[source]))
    review = write(
        tmp_path / "review.json",
        dict(
            schema=identity.SCHEMA,
            classification=identity.CLASSIFICATION,
            fresh_holdout_eligible=False,
            context=ctx,
            entries=entries,
            source_root=str(source_root),
        ),
    )
    value = SimpleNamespace(
        review=review,
        approval=tmp_path / "approval.json",
        market=market,
        spans=spans,
        files=files,
        source=source,
        payloads=payloads,
        body=raw,
    )
    approve(value)
    return value


def load(value, **overrides):
    args = dict(bars=value.market, settlements=value.spans, metadata_paths=value.files)
    args.update(overrides)
    return identity.load_reviews(value.review, value.approval, **args)


def test_identity_sources_accept_own_v10_root_and_refuse_a_sibling_checkout(tmp_path, monkeypatch):
    from crypto_trade.tournament.v9 import kit_build

    repository = tmp_path / "repository"
    monkeypatch.setattr(kit_build, "REPO_ROOT", repository)
    monkeypatch.setattr(identity.tempfile, "gettempdir", lambda: str(tmp_path / "allowed-temp"))
    value = bundle(repository / "data/top40v10/raw")
    assert load(value) is not None
    with pytest.raises(ValueError, match="own raw or temporary root"):
        bundle(tmp_path / "sibling/data/top40v10/raw")


def test_missing_old_identity_is_supplemented_without_reclassifying_current_equity(tmp_path):
    value = bundle(tmp_path)
    reviews = load(value)
    trace = []
    result = classification.contracts_frame(
        value.market,
        value.payloads,
        lives=lifecycle.classification_lives(value.spans),
        identity_reviews=reviews,
        on_classified=trace.append,
    ).set_index("symbol")
    assert bool(result.loc["REUSEDUSDT", "eligible"])
    assert not bool(result.loc["REUSEDUSDT@20261021", "eligible"])
    assert "forbidden-underlying-type" in result.loc["REUSEDUSDT@20261021", "reasons"]
    assert result.loc["REUSEDUSDT", "onboard_time"] == OLD_START
    assert trace[0]["metadata_onboard_time"] is None
    assert trace[0]["identity_review"]["publisher_launch_at"] == OLD_START.isoformat()
    assert trace[0]["identity_review"]["source_kind"] == "official_launch"
    assert reviews.receipt()["fresh_holdout_eligible"] is False


@pytest.mark.parametrize("kind", ["known_crypto", "known_equity", "conflicting"])
def test_review_never_overrides_suitable_or_contradictory_metadata(tmp_path, kind):
    old = metadata("REUSEDUSDT")
    equity = {
        **old,
        "underlyingType": "EQUITY",
        "underlyingSubType": ["TradFi"],
        "contractType": "TRADIFI_PERPETUAL",
    }
    payloads = [dict(symbols=[equity if kind != "known_crypto" else old])]
    if kind == "conflicting":
        payloads.append(dict(symbols=[old]))
    value = bundle(
        tmp_path,
        payloads=payloads,
        market=bars("REUSEDUSDT").query("open_time < @RESUMED").reset_index(drop=True),
    )
    with pytest.raises(classification.UnreviewedSymbolError):
        classification.contracts_frame(
            value.market,
            payloads,
            lives=lifecycle.classification_lives(value.spans),
            identity_reviews=load(value),
        )


def test_ticker_only_archive_review_cannot_fill_an_unreviewed_other_life(tmp_path):
    value = bundle(tmp_path, symbol="AERGOUSDT", payloads=[dict(symbols=[])])
    with pytest.raises(ValueError, match="no approved primary identity review"):
        classification.contracts_frame(
            value.market,
            value.payloads,
            lives=lifecycle.classification_lives(value.spans),
            identity_reviews=load(value),
        )


def test_preexisting_bound_stays_distinct_from_unknown_launch_and_preserves_membership_gate(
    tmp_path,
):
    value = bundle(tmp_path, preexisting=True)
    trace = []
    result = classification.contracts_frame(
        value.market,
        value.payloads,
        lives=lifecycle.classification_lives(value.spans),
        identity_reviews=load(value),
        on_classified=trace.append,
    )
    bound = OLD_START - pd.Timedelta(days=1)
    assert result.iloc[0].onboard_time == bound < OLD_START
    assert trace[0]["identity_review"]["publisher_launch_at"] is None
    assert trace[0]["identity_review"]["preexisting_by"] == bound.isoformat()
    # Universe's onboarding predicate is identical at every possible observed decision.
    mondays = pd.date_range(OLD_START.ceil("D"), SETTLED, freq="W-MON")
    assert ((bound <= mondays) == ((bound - pd.Timedelta(days=365)) <= mondays)).all()


@pytest.mark.parametrize(
    "change", ["implementation", "policy", "metadata", "order", "observation", "mapping"]
)
def test_approval_is_stale_after_any_identity_relevant_input_changes(tmp_path, monkeypatch, change):
    value = bundle(tmp_path)
    args = {}
    if change == "implementation":
        monkeypatch.setattr(identity, "implementation_identity", lambda: "f" * 64)
    elif change == "policy":
        monkeypatch.setattr(identity, "policy_sha256", lambda: "f" * 64)
    elif change in ("metadata", "order"):
        extra = write(tmp_path / "extra.json", dict(symbols=[]))
        args["metadata_paths"] = [extra, *value.files] if change == "order" else [extra]
    elif change == "mapping":
        args["settlements"] = {"REUSEDUSDT": [(SETTLED + pd.Timedelta(hours=1), RESUMED)]}
    else:
        altered = value.market.copy()
        altered.loc[0, "volume"] = 0.0
        args["bars"] = altered
    with pytest.raises(ValueError, match="stale"):
        load(value, **args)


def test_phase_projection_is_stable_across_real_clipping_and_life_renaming(tmp_path):
    value = bundle(tmp_path)
    extra = value.market.iloc[[0]].copy()
    extra["open_time"] = pd.DatetimeIndex([SETTLED]).as_unit("us")
    raw = (
        pd.concat([value.market, extra]).sort_values(["symbol", "open_time"]).reset_index(drop=True)
    )
    dead = pd.DataFrame(
        dict(
            symbol=pd.Series([], dtype="str"),
            first_dead_hour=pd.Series([], dtype="datetime64[us, UTC]"),
        )
    )
    from crypto_trade.tournament.v9.bars import clip

    clipped, _ = clip(raw, value.spans, dead)
    split = lifecycle.split_lives({"bars_1h": clipped}, value.spans).frames["bars_1h"]
    expected = identity.context(value.market, value.spans, value.files, ["REUSEDUSDT"])
    assert identity.context(raw, value.spans, value.files, ["REUSEDUSDT"]) == expected
    assert identity.context(clipped, value.spans, value.files, ["REUSEDUSDT"]) == expected
    assert (
        identity.context(split, value.spans, value.files, ["REUSEDUSDT"], canonical=True)
        == expected
    )
    assert load(value, bars=split, canonical=True)
    altered = split.copy()
    altered.loc[altered.open_time >= RESUMED, "symbol"] = "REUSEDUSDT"
    assert identity.context(altered, value.spans, value.files, ["REUSEDUSDT"]) == expected
    with pytest.raises(ValueError, match="wrong valid life alias"):
        identity.context(altered, value.spans, value.files, ["REUSEDUSDT"], canonical=True)
    altered.loc[altered.open_time >= RESUMED, "symbol"] = "REUSEDUSDT@20200101"
    with pytest.raises(ValueError, match="wrong valid life alias"):
        identity.context(altered, value.spans, value.files, ["REUSEDUSDT"])


def test_price_values_are_explicitly_not_identity_review_evidence(tmp_path):
    value = bundle(tmp_path)
    altered = value.market.copy()
    altered["close"] *= 2
    assert load(value, bars=altered)  # The complete build chain independently binds those bytes.
    assert json.loads(value.review.read_bytes())["context"]["scope"] == identity.SCOPE


@pytest.mark.parametrize(
    "change", ["source", "capture", "approval", "quote", "underlying", "duplicate", "launch"]
)
def test_changed_or_unresolved_primary_projection_cannot_be_approved(tmp_path, change):
    value = bundle(tmp_path)
    body = json.loads(value.review.read_bytes())
    if change in ("source", "capture"):
        path = Path(value.source["artifact" if change == "source" else "capture"]["path"])
        path.chmod(0o600)
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "approval":
        approval = json.loads(value.approval.read_bytes())
        approval["unresolved_findings"] = ["not independently established"]
        write(value.approval, approval)
    else:
        if change == "quote":
            body["entries"][0]["sources"][0]["quotes"] = ["invented source statement"]
        elif change == "underlying":
            body["entries"][0]["facts"]["underlying_kind"] = "equity"
        elif change == "duplicate":
            body["entries"].append(copy.deepcopy(body["entries"][0]))
        else:
            body["entries"][0]["facts"]["publisher_launch_at"] = (
                OLD_START + pd.Timedelta(days=1)
            ).isoformat()
        write(value.review, body)
    with pytest.raises(ValueError):
        load(value)


@pytest.mark.parametrize("kind", ["symlink", "parent_symlink", "fifo", "hardlink", "oversize"])
def test_evidence_reads_refuse_hostile_files_without_following_or_blocking(tmp_path, kind):
    path = tmp_path / "evidence.json"
    if kind == "fifo":
        import os

        os.mkfifo(path)
    elif kind == "oversize":
        with path.open("wb") as output:
            output.truncate(identity.MAX_FILE_BYTES + 1)
    else:
        original = write(tmp_path / "original.json", dict(source="untouched"))
        if kind == "symlink":
            path.symlink_to(original)
        elif kind == "parent_symlink":
            (tmp_path / "parent").symlink_to(tmp_path, target_is_directory=True)
            path = tmp_path / "parent/original.json"
        else:
            import os

            os.link(original, path)
    with pytest.raises(ValueError):
        identity.artifact(path)


def test_full_chain_inputs_include_actual_primary_and_approval_bytes(tmp_path):
    value = bundle(tmp_path)
    inputs = set(identity.input_paths(value.review, value.approval))
    assert inputs == {
        value.review,
        value.approval,
        Path(value.source["artifact"]["path"]),
        Path(value.source["capture"]["path"]),
    }


def test_real_generation_mount_and_forward_keep_only_opaque_identity_classification(tmp_path):
    from crypto_trade.tournament.v9 import snapshot, synthetic
    from crypto_trade.tournament.v9.acquire.notice_availability import require_fresh_eligible
    from crypto_trade.tournament.v9.desk import forward_store
    from crypto_trade.tournament.v9.store import CausalStore

    options = dict(n_symbols=7, weeks=12, start="2024-01-01")
    facts = synthetic.fixture_facts(**options)
    frames = synthetic.fixture_frames(**options)
    target, launch = max(facts.listings.items(), key=lambda item: item[1])
    value = bundle(
        tmp_path / "review-inputs",
        symbol=target,
        market=frames["bars_1h"],
        spans={},
        payloads=[dict(symbols=[])],
        names=[target],
        launch_at=launch,
    )
    reviews = load(value)
    selected = frames["bars_1h"][frames["bars_1h"].symbol == target]
    reviewed = classification.contracts_frame(selected, value.payloads, identity_reviews=reviews)
    frames["contracts"] = (
        pd.concat(
            [
                frames["contracts"][frames["contracts"].symbol != target],
                reviewed,
            ]
        )
        .sort_values("symbol")
        .reset_index(drop=True)
    )
    canonical = synthetic.write_canonical(tmp_path / "canonical", frames)
    write(canonical / "settlements.json", {})
    write(canonical / identity.CANONICAL_NAME, reviews.receipt())
    write(
        canonical / "lifecycle_report.json",
        dict(
            status=0,
            classification="synthetic_organizer_fixture",
            readiness_registered=False,
            contract_identity=True,
            inputs=dict(exchange_info=[identity.artifact(path)[1] for path in value.files]),
        ),
    )
    identity_id = snapshot.build_generation(
        canonical, tmp_path / "generations", start=facts.start, end=facts.end
    )
    generation = tmp_path / "generations" / identity_id
    parent = CausalStore.open(generation)
    marker = parent.manifest["sources"][identity.MARKER_KEY]
    assert set(marker) == {"classification", "fresh_holdout_eligible", "receipt_sha256"}
    mount_id = snapshot.build_is_mount(
        generation, tmp_path / "mounts", cut=facts.start + pd.Timedelta(weeks=3)
    )
    mount = CausalStore.open(tmp_path / "mounts" / (snapshot.MOUNT_PREFIX + mount_id))
    assert mount.manifest["sources"][identity.MARKER_KEY] == marker
    assert target not in json.dumps(dict(mount.manifest)) and target not in mount.names
    assert not any(
        word in json.dumps(dict(marker))
        for word in ("review-inputs", "Organizer Token", "publisher")
    )
    forward_store.seed(generation, tmp_path / "forward", now=facts.end)
    forward = CausalStore.open(tmp_path / "forward", verify="appendlog")
    assert forward.manifest[identity.MARKER_KEY] == marker
    with pytest.raises(ValueError, match="contract identity"):
        require_fresh_eligible(forward)
