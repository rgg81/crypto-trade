"""Temporary primary-source infrastructure only; these fixtures never enter participant kits."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from xml.sax.saxutils import escape

import httpx
import numpy as np
import pandas as pd
import pytest
from tests.tournament.v9.test_inherited_build_chain import pipeline_plan
from tests.tournament.v9.test_inherited_funding import (
    KLINE_HEADER,
    Event,
    load_cli,
    make_store,
    ms,
    no_marks,
    utc,
)
from tests.tournament.v9_fixtures import fixture_facts, fixture_frames, write_canonical

from crypto_trade.tournament.v9 import classification, funding, life_identity, lifecycle
from crypto_trade.tournament.v9 import inactive_funding as inactive
from crypto_trade.tournament.v9.acquire.archives import ArchiveKey
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.desk import forward_store
from crypto_trade.tournament.v9.snapshot import (
    BENCHMARKS,
    MOUNT_PREFIX,
    build_generation,
    build_is_mount,
)
from crypto_trade.tournament.v9.store import (
    BAR_ARRAYS,
    BAR_FIELDS,
    MANIFEST,
    CausalStore,
    GenerationError,
    canonical_json,
)

TICKER = "OLDUSDT"
CLOSED = utc("2020-10-02 02:00")


def price_csv(rows):
    lines = [KLINE_HEADER]
    for hour, volume, quote, trades in rows:
        lines.append(
            f"{ms(hour)},100,101,99,100,{volume},{ms(hour) + 3599999},{quote},{trades},0,0,0"
        )
    return "\n".join(lines) + "\n"


def primary(raw, *, code="a" * 32, title="Synthetic perpetual closure", body=None):
    text = (
        body
        or "Binance Futures will settle the OLD/USDT perpetual contract at 2020-10-02 02:00 (UTC)."
    )
    payload = dict(
        success=True,
        data=dict(code=code, title=title, publishDate=ms(CLOSED - pd.Timedelta(days=1)), body=text),
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client:
        source = life_identity.capture_source(raw / "notices/primary", code=code, client=client)
    source["quotes"] = [text]
    return source


def write_catalogue(raw, keys, end):
    directory = raw / "notices/catalogue"
    directory.mkdir(parents=True, exist_ok=True)
    results = []
    for label, kind in (("monthly", "klines_1h_monthly"), ("daily", "klines_1h_daily")):
        prefix = f"data/futures/um/{label}/klines/{TICKER}/1h/"
        names = sorted(
            prefix + key.filename + suffix
            for key in keys
            if key.kind == kind
            for suffix in ("", ".CHECKSUM")
        )
        xml = (
            "<ListBucketResult><Prefix>"
            + escape(prefix)
            + "</Prefix><IsTruncated>false</IsTruncated>"
            + "".join("<Contents><Key>" + escape(name) + "</Key></Contents>" for name in names)
            + "</ListBucketResult>"
        ).encode()
        path = directory / (label + ".xml")
        path.write_bytes(xml)
        page = dict(
            path=str(path),
            bytes=len(xml),
            sha256=hashlib.sha256(xml).hexdigest(),
            captured_at=pd.Timestamp.now(tz="UTC").isoformat(),
            url="https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?"
            + urlencode({"list-type": "2", "prefix": prefix, "max-keys": "1000"}),
        )
        results.append(
            dict(
                symbol=TICKER,
                kind=label,
                prefix=prefix,
                complete=True,
                zip_count=len(names) // 2,
                pages=[page],
            )
        )
    path = directory / "catalogue.json"
    atomic_json(
        path,
        dict(
            schema="top40-v9-primary-price-archive-catalogue-review-v1",
            source_capture_only=True,
            historical_first_availability_established=False,
            results=results,
        ),
    )
    return path


def approve(case):
    """An explicitly synthetic reviewer, usable only in this temporary organizer fixture."""
    body = json.loads(case.review.read_bytes())
    atomic_json(
        case.approval,
        dict(
            schema=inactive.APPROVAL_SCHEMA,
            decision="approved",
            independent=True,
            reviewer="synthetic-independent-source-reviewer",
            unresolved_findings=[],
            review_sha256=life_identity.artifact(case.review)[1]["sha256"],
            context_sha256=digest(body["context"]),
            sources_sha256=digest(body["entries"]),
        ),
    )


def fixture(tmp_path, *, bad_observation=None, approve_now=True):
    facts = fixture_facts(n_symbols=5, weeks=8)
    frames = fixture_frames(n_symbols=5, weeks=8)
    raw = tmp_path / "raw"
    canonical = write_canonical(tmp_path / "canonical", frames)
    atomic_json(canonical / "settlements.json", {})
    older = ArchiveKey("klines_1h_monthly", TICKER, "2020-10")
    during = ArchiveKey("klines_1h_monthly", TICKER, "2021-01")
    tail = ArchiveKey("klines_1h_daily", TICKER, "2021-02-01")
    before = [(CLOSED - pd.Timedelta(hours=1), 1, 100, 1), (CLOSED, 0, 0, 0)]
    current = dict(volume=0, quote=0, trades=0)
    if bad_observation:
        current[bad_observation] = 1
    store = make_store(
        raw,
        marks={
            older: price_csv(before),
            during: price_csv(
                [(utc("2021-01-01"), current["volume"], current["quote"], current["trades"])]
            ),
            tail: price_csv([(utc("2021-02-01"), 0, 0, 0)]),
        },
    )
    catalogue = write_catalogue(raw, [older, during, tail], facts.end)
    source = primary(raw)
    metadata = raw / "exchange_info/observed.json"
    metadata.parent.mkdir(parents=True)
    atomic_json(metadata, dict(symbols=[], serverTime=ms(facts.end + pd.Timedelta(hours=1))))
    report = dict(
        status=0,
        inputs={"exchange_info": [life_identity.artifact(metadata)[1]]},
        outputs={
            name: {"sha256": hashlib.sha256((canonical / name).read_bytes()).hexdigest()}
            for name in ("contracts.parquet", "settlements.json")
        },
    )
    atomic_json(canonical / "lifecycle_report.json", report)
    entries = [
        dict(
            ticker=TICKER,
            closed_at=CLOSED.isoformat(),
            closure=source,
            references=[],
            reference_notes="",
            relaunches=[],
        )
    ]
    args = dict(
        raw_root=raw,
        frames=frames,
        metadata_paths=[metadata],
        catalogue=catalogue,
        entries=entries,
        start=facts.start,
        end=facts.end,
    )
    case = SimpleNamespace(
        raw=raw,
        canonical=canonical,
        store=store,
        frames=frames,
        facts=facts,
        metadata=metadata,
        catalogue=catalogue,
        entries=entries,
        args=args,
        review=tmp_path / "inactive-review.json",
        approval=tmp_path / "inactive-approval.json",
    )
    body = inactive.prepare_review(**args)
    atomic_json(case.review, body)
    if approve_now:
        approve(case)
    return case


def load(case, **overrides):
    args = {key: value for key, value in case.args.items() if key not in ("catalogue", "entries")}
    args.update(overrides)
    return inactive.load_domains(case.review, case.approval, **args)


def write_receipt(case, canonical=None, frames=None, *, excluded=1):
    directory = case.canonical if canonical is None else canonical
    domain = load(case, frames=case.frames if frames is None else frames)
    atomic_json(directory / inactive.RECEIPT_NAME, domain.receipt())
    receipt = life_identity.artifact(directory / inactive.RECEIPT_NAME)[1]
    atomic_json(
        directory / "funding_report.json",
        dict(
            window={"start": case.facts.start.isoformat(), "end": case.facts.end.isoformat()},
            life_scope=dict(
                inputs={
                    "inactive_funding_review": domain.review,
                    "inactive_funding_approval": domain.approval_held,
                },
                excluded_raw_rows=[dict(reason="reviewed_inactive_domain", rows=excluded)]
                if excluded
                else [],
            ),
            outputs={inactive.RECEIPT_NAME: {"sha256": receipt["sha256"]}},
        ),
    )
    return domain


def test_actual_slash_contract_quote_keeps_identity_and_closed_stream_outside_native_domain(
    tmp_path,
):
    case = fixture(tmp_path)
    domain = load(case)
    assert domain.body["entries"][0]["closure"]["quotes"] == case.entries[0]["closure"]["quotes"]
    assert domain.body["entries"][0]["observations"]["last_positive_end"] == CLOSED.isoformat()
    native = str(case.frames["contracts"].symbol.iloc[0])
    events = [
        Event(TICKER, case.facts.start + pd.Timedelta(seconds=1, milliseconds=1), 0.0003, 8),
        Event(native, case.facts.start + pd.Timedelta(milliseconds=3), -0.0002, 8),
    ]
    make_store(
        case.raw, funding={f"{TICKER}/2021-01": [events[0]], f"{native}/2021-01": [events[1]]}
    )
    scope = funding.FundingLifeScope(case.frames["contracts"], {}, inactive_domains=domain)
    report = {}
    output = funding.build_funding(
        case.store,
        [TICKER, native],
        start=case.facts.start,
        end=case.facts.end,
        proxy=None,
        mark_1h=no_marks(),
        settlements={},
        life_scope=scope,
        scope_report=report,
    )
    assert output.symbol.tolist() == [native] and output.funding_time.tolist() == [events[1].time]
    assert output.rate.tolist() == [events[1].rate]
    assert report["excluded_raw_rows"][0]["reason"] == "reviewed_inactive_domain"
    assert report["excluded_raw_rows"][0]["life"] is None  # no invented canonical identity
    with pytest.raises(ValueError, match="no canonical life classification"):
        funding.build_funding(
            case.store,
            [TICKER, native],
            start=case.facts.start,
            end=case.facts.end,
            proxy=None,
            mark_1h=no_marks(),
            settlements={},
            life_scope=funding.FundingLifeScope(case.frames["contracts"], {}),
        )


@pytest.mark.parametrize("where", ["before_context", "at_end"])
def test_exemption_never_crosses_actual_context_or_end_timestamp(tmp_path, where):
    case = fixture(tmp_path)
    domain = load(case)
    stamp = domain.lo - pd.Timedelta(microseconds=1) if where == "before_context" else domain.hi
    with pytest.raises(ValueError, match="exact frozen funding window"):
        domain.contains(TICKER, pd.Series([stamp]))
    assert domain.contains(TICKER, pd.Series([domain.lo, domain.hi - pd.Timedelta(microseconds=1)]))
    assert not domain.contains("UNKNOWNUSDT", pd.Series([case.facts.start]))


@pytest.mark.parametrize("field", ["volume", "quote", "trades"])
def test_any_actual_positive_observation_prevents_issuing_inactive_proof(tmp_path, field):
    with pytest.raises(ValueError, match="positive trade/quote/volume"):
        fixture(tmp_path, bad_observation=field)


@pytest.mark.parametrize(
    "tamper", ["payload", "extra_key", "metadata", "catalogue", "window", "approval"]
)
def test_source_index_catalogue_metadata_window_and_approval_remain_strict(tmp_path, tamper):
    case = fixture(tmp_path)
    if tamper == "payload":
        key = ArchiveKey("klines_1h_monthly", TICKER, "2021-01")
        case.store.path(key).write_bytes(b"changed")
    elif tamper == "extra_key":
        key = ArchiveKey("klines_1h_daily", TICKER, "2021-02-02")
        make_store(case.raw, marks={key: price_csv([(utc("2021-02-02"), 1, 100, 1)])})
    elif tamper == "metadata":
        atomic_json(
            case.metadata,
            dict(
                symbols=[dict(symbol=TICKER, onboardDate=ms(case.facts.start))],
                serverTime=ms(case.facts.end),
            ),
        )
    elif tamper == "catalogue":
        data = json.loads(case.catalogue.read_bytes())
        data["results"][0]["pages"][0]["sha256"] = "0" * 64
        atomic_json(case.catalogue, data)
    elif tamper == "window":
        with pytest.raises(ValueError):
            load(case, end=case.facts.end + pd.Timedelta(hours=1))
        return
    else:
        body = json.loads(case.approval.read_bytes())
        body["independent"] = False
        atomic_json(case.approval, body)
    with pytest.raises(ValueError):
        load(case)


@pytest.mark.parametrize("kind", ["new_body", "title_only", "incomplete_title"])
def test_new_relevant_primary_relaunch_evidence_invalidates_the_review(tmp_path, kind):
    case = fixture(tmp_path)
    text = "Binance Futures will relaunch OLD/USDT perpetual contracts."
    payload = dict(
        data=dict(
            code="b" * 32,
            title=text if kind != "new_body" else "Official update",
            body=""
            if kind == "incomplete_title"
            else text
            if kind == "new_body"
            else "Schedule follows.",
        )
    )
    atomic_json(case.raw / "notices/new-primary.json", payload)
    with pytest.raises(ValueError):
        load(case)


@pytest.mark.parametrize("kind", ["missing_capture", "mismatched_capture", "valid_new_capture"])
def test_relevant_html_title_cannot_hide_behind_missing_or_changed_capture(tmp_path, kind):
    case = fixture(tmp_path)
    html = (
        b"<html><title>Binance Futures will relaunch OLD/USDT perpetual contracts</title>"
        b"<body>Official schedule follows.</body></html>"
    )
    if kind == "valid_new_capture":
        with httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=html))
        ) as client:
            life_identity.capture_source(
                case.raw / "notices/html",
                url="https://www.binance.com/en/support/announcement/detail/" + "d" * 32,
                client=client,
            )
    else:
        path = case.raw / "notices/relevant.html"
        path.write_bytes(html)
        if kind == "mismatched_capture":
            held = life_identity.artifact(path)[1]
            held["sha256"] = "0" * 64
            atomic_json(
                path.with_suffix(".capture.json"),
                dict(schema=life_identity.CAPTURE_SCHEMA, kind="html", artifact=held),
            )
    with pytest.raises(ValueError):
        load(case)


def test_declared_perpetual_relaunch_is_never_reference_only_even_with_zero_candles(tmp_path):
    case = fixture(tmp_path)
    entries = copy.deepcopy(case.entries)
    entries[0]["relaunches"] = [case.facts.start.isoformat()]
    with pytest.raises(ValueError, match="without relaunch"):
        inactive.prepare_review(**{**case.args, "entries": entries})


def test_a_different_contract_slash_spelling_cannot_supply_the_closure(tmp_path):
    case = fixture(tmp_path)
    other = primary(
        case.raw,
        code="c" * 32,
        body="Binance Futures will settle BOLD/USDT perpetual contracts at 2020-10-02 02:00 (UTC).",
    )
    entries = copy.deepcopy(case.entries)
    entries[0]["closure"] = other
    with pytest.raises(ValueError, match="exact primary perpetual"):
        inactive.prepare_review(**{**case.args, "entries": entries})


def test_canonical_funding_flags_bind_both_external_review_inputs_and_actual_output_receipt(
    tmp_path,
):
    case = fixture(tmp_path)
    native = str(case.frames["contracts"].symbol.iloc[0])
    make_store(
        case.raw,
        funding={
            f"{TICKER}/2021-01": [
                Event(TICKER, case.facts.start + pd.Timedelta(seconds=1, milliseconds=1), 0.0003, 8)
            ],
            f"{native}/2021-01": [
                Event(native, case.facts.start + pd.Timedelta(milliseconds=3), -0.0002, 8)
            ],
        },
    )
    symbols = tmp_path / "symbols.json"
    atomic_json(symbols, [TICKER, native])
    cli = load_cli()
    argv = [
        "funding",
        "--root",
        str(case.raw),
        "--out",
        str(case.canonical),
        "--symbols-file",
        str(symbols),
        "--start",
        case.facts.start.isoformat(),
        "--end",
        case.facts.end.isoformat(),
        "--no-rest",
        "--log",
        str(tmp_path / "funding.log"),
        "--inactive-funding-review",
        str(case.review),
        "--inactive-funding-approval",
        str(case.approval),
    ]
    assert cli.main(argv) == 0
    output = pd.read_parquet(case.canonical / "funding.parquet")
    assert output.symbol.tolist() == [native]
    marker = inactive.generation_marker(
        case.canonical, case.frames, start=case.facts.start, end=case.facts.end
    )
    assert marker == load(case).marker()
    # A complete pipeline's declared inputs must close over both external private files.
    plan = pipeline_plan(tmp_path / "fresh-build")
    plan[4]["argv"] += [
        "--inactive-funding-review",
        str(case.review),
        "--inactive-funding-approval",
        str(case.approval),
    ]
    steps = cli.pipeline_steps(plan, None)
    assert case.review in steps[4].pipeline_inputs
    assert case.approval in steps[4].pipeline_inputs
    assert Path(steps[4].root) in steps[4].pipeline_inputs
    assert not case.review.is_relative_to(Path(steps[4].root))


@pytest.mark.parametrize("alias", [TICKER, TICKER + "@20210104"])
def test_actual_inactive_ticker_or_any_valid_alias_cannot_be_normalized_into_absence(
    tmp_path, alias
):
    case = fixture(tmp_path)
    frames = {**case.frames, "bars_1h": case.frames["bars_1h"].copy()}
    frames["bars_1h"].loc[0, "symbol"] = alias
    with pytest.raises(ValueError, match="canonical bars or a classified life"):
        load(case, frames=frames)


@pytest.mark.parametrize(
    "tamper", ["omit_receipt", "other_inputs", "output_hash", "window", "metadata_input"]
)
def test_canonical_producer_receipt_linkage_is_mandatory_even_with_zero_exclusions(
    tmp_path, tamper
):
    case = fixture(tmp_path)
    write_receipt(case, excluded=0)
    report_path = case.canonical / "funding_report.json"
    report = json.loads(report_path.read_bytes())
    if tamper == "omit_receipt":
        (case.canonical / inactive.RECEIPT_NAME).unlink()
    elif tamper == "other_inputs":
        report["life_scope"]["inputs"]["inactive_funding_review"]["sha256"] = "0" * 64
    elif tamper == "output_hash":
        report["outputs"][inactive.RECEIPT_NAME]["sha256"] = "0" * 64
    elif tamper == "window":
        report["window"]["end"] = (case.facts.end + pd.Timedelta(hours=1)).isoformat()
    else:
        extra = case.raw / "exchange_info/later.json"
        atomic_json(extra, dict(symbols=[], serverTime=ms(case.facts.end)))
        lifecycle_path = case.canonical / "lifecycle_report.json"
        body = json.loads(lifecycle_path.read_bytes())
        body["inputs"]["exchange_info"].append(life_identity.artifact(extra)[1])
        atomic_json(lifecycle_path, body)
    atomic_json(report_path, report)
    with pytest.raises(ValueError):
        inactive.generation_marker(
            case.canonical, case.frames, start=case.facts.start, end=case.facts.end
        )


def test_pre_lives_proof_replays_after_real_split_and_in_a_fresh_canonical_root(tmp_path):
    case = fixture(tmp_path)
    domain = write_receipt(case)
    excluded = {*BENCHMARKS.values(), case.facts.delisted, case.facts.terminated}
    plain = next(
        str(symbol) for symbol in case.frames["contracts"].symbol if symbol not in excluded
    )
    middle = case.facts.start + pd.Timedelta(weeks=4)
    rows = case.frames["bars_1h"][case.frames["bars_1h"].symbol == plain].copy()
    # Use a source-backed inactive proof against unrelated correctly mapped life renaming. No
    # target aliases are normalized into approval, and full table bytes genuinely change.
    rows = rows[~((rows.open_time >= middle) & (rows.open_time < middle + pd.Timedelta(hours=1)))]
    frames = {
        **case.frames,
        "bars_1h": pd.concat([case.frames["bars_1h"][case.frames["bars_1h"].symbol != plain], rows])
        .sort_values(["symbol", "open_time"])
        .reset_index(drop=True),
    }
    spans = {plain: [(middle, middle + pd.Timedelta(hours=1))]}
    old = case.frames["contracts"].set_index("symbol").loc[plain]
    info = dict(
        symbol=plain,
        baseAsset=old["base"],
        contractType="PERPETUAL",
        underlyingType="COIN",
        underlyingSubType=[],
        quoteAsset="USDT",
        marginAsset="USDT",
        onboardDate=ms(old["onboard_time"]),
        deliveryDate=ms(middle),
        status="SETTLING",
    )
    new_info = {
        **info,
        "onboardDate": ms(middle + pd.Timedelta(hours=1)),
        "deliveryDate": 4133404800000,
        "status": "TRADING",
    }
    # The real classifier supplies both independently identified synthetic lives. The missing
    # classification refusal remains intact instead of inventing an extra contract row.
    classified = classification.contracts_frame(
        rows,
        [dict(symbols=[new_info]), dict(symbols=[info])],
        lives=lifecycle.classification_lives(spans),
    )
    frames["contracts"] = (
        pd.concat([case.frames["contracts"][case.frames["contracts"].symbol != plain], classified])
        .sort_values("symbol")
        .reset_index(drop=True)
    )
    split = lifecycle.split_lives(frames, spans)
    after = dict(split.frames)
    assert "@" in " ".join(after["bars_1h"].symbol.unique())
    assert load(case, frames=after).marker() == domain.marker()
    rebuilt = write_canonical(tmp_path / "independent-canonical", after)
    atomic_json(rebuilt / "settlements.json", lifecycle.settlements_json(split.settlements))
    for name in ("lifecycle_report.json",):
        (rebuilt / name).write_bytes((case.canonical / name).read_bytes())
    write_receipt(case, rebuilt, after)
    assert (
        inactive.generation_marker(rebuilt, after, start=case.facts.start, end=case.facts.end)
        == domain.marker()
    )
    generation = build_generation(
        rebuilt, tmp_path / "independent-generation", start=case.facts.start, end=case.facts.end
    )
    assert (
        CausalStore.open(tmp_path / "independent-generation" / generation).manifest["sources"][
            inactive.MARKER_KEY
        ]
        == domain.marker()
    )


def test_real_generation_is_mount_and_forward_seed_keep_only_opaque_fixed_generation_authority(
    tmp_path,
):
    case = fixture(tmp_path)
    domain = write_receipt(case)
    generation_id = build_generation(
        case.canonical, tmp_path / "gen", start=case.facts.start, end=case.facts.end
    )
    base = CausalStore.open(tmp_path / "gen" / generation_id)
    marker = base.manifest["sources"][inactive.MARKER_KEY]
    assert marker == domain.marker() and marker["authority"] == "frozen_generation_only"
    mount_id = build_is_mount(
        base.root, tmp_path / "mounts", cut=case.facts.end - pd.Timedelta(weeks=1)
    )
    mounted = CausalStore.open(tmp_path / "mounts" / (MOUNT_PREFIX + mount_id), kind="mount")
    assert mounted.manifest["sources"][inactive.MARKER_KEY] == marker
    opaque = json.dumps(dict(marker))
    assert TICKER not in opaque and str(case.raw) not in opaque and str(case.review) not in opaque
    with pytest.raises(ValueError, match="fresh holdout"):
        inactive.require_fresh_eligible(base)
    from crypto_trade.tournament.v9.partitions import WindowPlan
    from crypto_trade.tournament.v9.platform import EvaluationService

    with pytest.raises(ValueError, match="reconstructed inactive funding"):
        EvaluationService(
            tmp_path / "fresh-service",
            store=base,
            windows=WindowPlan(
                "2026-10-26T00:00:00Z",
                mode="fresh_holdout",
                lineage_receipt="organizer-only-synthetic-lineage-reference",
            ),
            worker=None,
            runtime_identity="synthetic-runtime",
        )
    root = tmp_path / "forward"
    forward_store.seed(base.root, root, now=case.facts.end)
    forwarded = CausalStore.open(root, kind="forward", verify="appendlog")
    assert forwarded.manifest[inactive.MARKER_KEY] == marker
    with pytest.raises(ValueError, match="fresh holdout"):
        inactive.require_fresh_eligible(forwarded)
    # Exercise the ordinary writer commit, including its second immutable-metadata carry path.
    # All prices here are explicit organizer-only synthetic observations, never live evidence.
    writer = forward_store.ForwardWriter(root)
    old_rows = writer.rows
    writer.prepare(rows=old_rows + 1, oi_rows=writer.oi_rows, symbols=[])
    added = case.frames["bars_1h"][
        case.frames["bars_1h"].open_time == case.facts.end - pd.Timedelta(hours=1)
    ].copy()
    added["open_time"] = case.facts.end
    available = case.facts.end + pd.Timedelta(hours=1, minutes=5)
    added["available_time"] = pd.Series(
        [available] * len(added), index=added.index, dtype=case.frames["bars_1h"].open_time.dtype
    )
    for row in added.itertuples(index=False):
        values = {"bars/" + field: np.array([getattr(row, field)]) for field in BAR_FIELDS}
        values["traded"] = np.array([row.volume > 0])
        writer.stage_rows(BAR_ARRAYS, writer.column(row.symbol), np.array([old_rows]), values)
    writer.commit(
        funding_end=writer.funding_end,
        membership_through=writer.membership_through,
        segment={"bars_1h": added},
        meta={"synthetic_fixture": True},
        at=available,
    )
    appended = CausalStore.open(root, kind="forward", verify="appendlog")
    assert appended.end == case.facts.end + pd.Timedelta(hours=1)
    assert appended.manifest[inactive.MARKER_KEY] == marker
    with pytest.raises(ValueError, match="exact frozen funding window"):
        domain.contains(TICKER, pd.Series([case.facts.end]))
    path = root / MANIFEST
    original = path.read_bytes()
    for tamper in ("omit", "change"):
        manifest = json.loads(original)
        if tamper == "omit":
            manifest.pop(inactive.MARKER_KEY)
        else:
            manifest[inactive.MARKER_KEY]["review_sha256"] = "0" * 64
        path.write_bytes(canonical_json(manifest))
        with pytest.raises(GenerationError, match="immutable seed"):
            CausalStore.open(root, kind="forward", verify="appendlog")
        path.write_bytes(original)
