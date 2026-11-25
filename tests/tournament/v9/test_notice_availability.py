"""Organizer-only historical source reviews; all raw/data roots and evidence are temporary."""

import copy
import hashlib
import json
from email.utils import format_datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import lifecycle, snapshot, synthetic
from crypto_trade.tournament.v9.acquire import notice_availability as availability
from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.store import CausalStore

CODE = "a" * 32


def milliseconds(value):
    return int(pd.Timestamp(value).value // 1_000_000)


def add_article(
    archive,
    *,
    code=CODE,
    symbol="ALPHAUSDT",
    published="2024-01-01T00:00Z",
    settlement="2024-01-10T09:00Z",
    updated="2024-01-02T03:39Z",
    title=None,
):
    date = str(pd.Timestamp(updated).date())
    quote = f"This announcement was last updated on {date} to clarify Spot Margin information."
    schedule = (
        f"Binance Futures will conduct an automatic settlement on the {symbol} Perpetual "
        f"Contract at {pd.Timestamp(settlement).strftime('%Y-%m-%d %H:%M')} (UTC), "
        "and delist the contract after the settlement."
    )
    raw = dict(
        success=True,
        data=dict(
            code=code,
            title=title or f"Binance Futures Will Delist {symbol} Perpetual Contract",
            publishDate=milliseconds(published),
            lastUpdateTime=milliseconds(updated),
            body=f"<p>{schedule}</p><p>{quote}</p>",
        ),
    )
    archive.put(code, raw)
    return quote, schedule


def reviewed(archive, frame, code, quote):
    raw = archive.root / (code + ".json")
    return dict(
        notice_id=code,
        raw_sha256=archive.sha256(code),
        operative_projection_sha256=availability.projection_sha256(frame[frame.notice_id == code]),
        method="publisher_scoped_unchanged_projection",
        available_at=None,
        bound=None,
        scope_quote=quote,
        scope_quote_sha256=hashlib.sha256(quote.encode()).hexdigest(),
        assumption=(
            "Publisher scopes this edit to another product; "
            "operative projection inferred unchanged."
        ),
        evidence=[dict(path=str(raw), sha256=archive.sha256(code), url=notices.article_url(code))],
        related_notice=None,
    )


def prepare(tmp_path, *, updated="2024-01-02T03:39Z"):
    archive = notices.NoticeArchive(tmp_path / "raw")
    quote, schedule = add_article(archive, updated=updated)
    frame = notices.parse_archive(archive).frame
    input_path = archive.root / "parsed.parquet"
    frame.to_parquet(input_path, index=False)
    entry = reviewed(archive, frame, CODE, quote)
    return archive, input_path, frame, entry, schedule


def apply(archive, input_path, entries, *, name="effective.parquet"):
    overrides = archive.root / "review.json"
    atomic_json(
        overrides,
        dict(
            schema=availability.OVERRIDE_SCHEMA,
            input_sha256=hashlib.sha256(input_path.read_bytes()).hexdigest(),
            entries=entries,
        ),
    )
    out = archive.root / name
    receipt = availability.apply_overrides(archive, input_path, overrides, out)
    return out, receipt


def minute_bound(entry, when="2024-01-02T03:40Z"):
    entry.update(
        method="operative_version_upper_bound",
        available_at=when,
        bound=dict(
            method="cms_update_minute_ceiling",
            value=None,
            precision="minute",
            timezone="UTC",
        ),
    )


@pytest.mark.parametrize("updated", ["2024-01-02T03:39:00Z", "2024-01-02T03:39:59.999Z"])
def test_reported_minute_bound_uses_end_of_minute_even_at_exact_minute(tmp_path, updated):
    archive, input_path, original, entry, _ = prepare(tmp_path, updated=updated)
    original_bytes = input_path.read_bytes()
    minute_bound(entry)
    out, receipt = apply(archive, input_path, [entry])
    effective = pd.read_parquet(out)
    assert effective.announced_at.tolist() == [pd.Timestamp("2024-01-02T03:40Z")]
    assert effective.source.tolist() == [availability.SOURCE]
    assert input_path.read_bytes() == original_bytes
    assert original.announced_at.tolist() == [pd.Timestamp("2024-01-01T00:00Z")]
    assert receipt["classification"] == "reconstructed_historical"
    assert receipt["fresh_holdout_eligible"] is False
    assert receipt["entries"][0]["original_publish_at"] == "2024-01-01T00:00:00+00:00"
    assert availability.verify_effective(out, effective) == receipt


def test_date_only_note_uses_anywhere_on_earth_day_end(tmp_path):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    entry.update(
        method="operative_version_upper_bound",
        available_at="2024-01-03T12:00Z",
        bound=dict(
            method="aoe_date_end",
            value="2024-01-02",
            precision="day",
            timezone="UTC-12",
        ),
    )
    out, _ = apply(archive, input_path, [entry])
    assert pd.read_parquet(out).announced_at.iloc[0] == pd.Timestamp("2024-01-03T12:00Z")


def test_scoped_other_product_edit_retains_nominal_projection_as_explicit_inference(tmp_path):
    archive, input_path, original, entry, _ = prepare(tmp_path)
    out, receipt = apply(archive, input_path, [entry])
    effective = pd.read_parquet(out)
    assert effective.announced_at.equals(original.announced_at)
    facts = receipt["entries"][0]
    assert facts["original_body_unavailable"] is True
    assert facts["original_body_captured"] is False
    assert facts["exact_original_publication_visibility_verified"] is False


@pytest.mark.parametrize(
    "mutation",
    [
        "raw",
        "projection",
        "quote",
        "quote_hash",
        "assumption",
        "method",
        "precision",
        "timezone",
        "late",
        "available",
        "duplicate",
        "missing",
        "path",
        "url",
        "capture_claim",
    ],
)
def test_changed_missing_or_unsupported_source_review_refuses_before_output(tmp_path, mutation):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    minute_bound(entry)
    entries = [entry]
    if mutation == "raw":
        entry["raw_sha256"] = "0" * 64
    elif mutation == "projection":
        entry["operative_projection_sha256"] = "0" * 64
    elif mutation == "quote":
        entry["scope_quote"] = "a note that the actual publisher did not write"
        entry["scope_quote_sha256"] = hashlib.sha256(entry["scope_quote"].encode()).hexdigest()
    elif mutation == "quote_hash":
        entry["scope_quote_sha256"] = "0" * 64
    elif mutation == "assumption":
        entry["assumption"] = ""
    elif mutation == "method":
        entry["method"] = "manually_verified"
    elif mutation in ("precision", "timezone"):
        entry["bound"][mutation] = "guessed"
    elif mutation == "late":
        entry.update(
            available_at="2024-01-20T00:00Z",
            bound=dict(
                method="capture_time",
                value="2024-01-20T00:00Z",
                precision="second",
                timezone="UTC",
            ),
        )
    elif mutation == "available":
        entry["available_at"] = "2024-01-02T03:39Z"
    elif mutation == "duplicate":
        entries.append(copy.deepcopy(entry))
    elif mutation == "missing":
        entries.clear()
    elif mutation == "path":
        other = tmp_path / "outside-archive.json"
        other.write_bytes((archive.root / (CODE + ".json")).read_bytes())
        entry["evidence"][0]["path"] = str(other)
    elif mutation == "url":
        entry["evidence"][0]["url"] = "https://example.invalid/claim"
    else:
        entry["method"] = (
            "retained_capture_upper_bound"  # A CMS edit cannot claim an original capture.
        )
    with pytest.raises(ValueError):
        apply(archive, input_path, entries)
    assert not (archive.root / "effective.parquet").exists()


def test_late_primary_version_cannot_be_moved_before_its_settlement(tmp_path):
    archive, input_path, _, entry, _ = prepare(tmp_path, updated="2024-01-11T00:00Z")
    entry.update(
        method="operative_version_upper_bound",
        available_at="2024-01-12T12:00Z",
        bound=dict(
            method="aoe_date_end",
            value="2024-01-11",
            precision="day",
            timezone="UTC-12",
        ),
    )
    with pytest.raises(ValueError, match="before its settlement"):
        apply(archive, input_path, [entry])


def test_review_requires_the_complete_raw_parser_projection_and_exact_input_bytes(tmp_path):
    archive, input_path, original, entry, _ = prepare(tmp_path)
    altered = original.copy()
    altered.loc[0, "settlement_at"] += pd.Timedelta(hours=1)
    altered.to_parquet(input_path, index=False)
    with pytest.raises(ValueError, match="raw-source nominal projection"):
        apply(archive, input_path, [entry])
    original.to_parquet(input_path, index=False)
    review = archive.root / "wrong-input.json"
    atomic_json(
        review, dict(schema=availability.OVERRIDE_SCHEMA, input_sha256="0" * 64, entries=[entry])
    )
    with pytest.raises(ValueError, match="exact parsed input"):
        availability.apply_overrides(
            archive, input_path, review, archive.root / "effective.parquet"
        )


def test_ambiguous_duplicate_json_review_keys_and_symlinked_evidence_are_refused(tmp_path):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    review = archive.root / "duplicate.json"
    review.write_text('{"schema":"first","schema":"second"}')
    with pytest.raises(ValueError, match="duplicate key"):
        availability.apply_overrides(
            archive, input_path, review, archive.root / "effective.parquet"
        )
    alias = archive.root / "alias.json"
    alias.symlink_to(archive.root / (CODE + ".json"))
    entry["evidence"][0]["path"] = str(alias)
    with pytest.raises(ValueError, match="symlinks"):
        apply(archive, input_path, [entry])


def captured_entry(archive, entry, schedule):
    captured = archive.root / "provenance/original.html"
    captured.parent.mkdir()
    captured.write_text("<html><p>" + schedule + "</p></html>")
    sha = hashlib.sha256(captured.read_bytes()).hexdigest()
    url = f"https://web.archive.org/web/20240101000607id_/https://www.binance.com/en/support/announcement/{CODE}"
    receipt = captured.with_suffix(".receipt.json")
    instant = pd.Timestamp("2024-01-01T00:06:07Z")
    atomic_json(
        receipt,
        dict(
            url=url,
            sha256=sha,
            http_status=200,
            memento_datetime=format_datetime(instant.to_pydatetime(), usegmt=True),
        ),
    )
    entry.update(
        method="retained_capture_upper_bound",
        available_at=instant.isoformat(),
        bound=dict(
            method="capture_time",
            value=instant.isoformat(),
            precision="second",
            timezone="UTC",
        ),
        scope_quote=schedule,
        scope_quote_sha256=hashlib.sha256(schedule.encode()).hexdigest(),
        evidence=[
            dict(
                path=str(captured),
                sha256=sha,
                url=url,
                receipt_path=str(receipt),
                receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(),
            )
        ],
    )
    return captured, receipt


def test_actual_retained_original_capture_is_distinct_from_exact_publication_visibility(tmp_path):
    archive, input_path, _, entry, schedule = prepare(tmp_path)
    captured_entry(archive, entry, schedule)
    out, receipt = apply(archive, input_path, [entry])
    assert pd.read_parquet(out).announced_at.iloc[0] == pd.Timestamp("2024-01-01T00:06:07Z")
    facts = receipt["entries"][0]
    assert facts["original_body_captured"] is True and facts["original_body_unavailable"] is False
    assert facts["exact_original_publication_visibility_verified"] is False


@pytest.mark.parametrize("mutation", ["receipt_time", "receipt_sha", "missing_quote"])
def test_retained_capture_requires_its_actual_bytes_time_and_operative_quote(tmp_path, mutation):
    archive, input_path, _, entry, schedule = prepare(tmp_path)
    captured, receipt = captured_entry(archive, entry, schedule)
    if mutation == "receipt_time":
        body = json.loads(receipt.read_text())
        body["memento_datetime"] = "Mon, 01 Jan 2024 00:07:07 GMT"
        atomic_json(receipt, body)
        entry["evidence"][0]["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
    elif mutation == "receipt_sha":
        entry["evidence"][0]["receipt_sha256"] = "0" * 64
    else:
        captured.write_text("<html>different original version</html>")
        body = json.loads(receipt.read_text())
        body["sha256"] = hashlib.sha256(captured.read_bytes()).hexdigest()
        atomic_json(receipt, body)
        entry["evidence"][0].update(
            sha256=body["sha256"], receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest()
        )
    with pytest.raises(ValueError):
        apply(archive, input_path, [entry])


@pytest.mark.parametrize("mutation", ["missing", "cleared_labels", "entry", "table", "fresh"])
def test_lifecycle_cannot_silently_lose_or_change_availability_provenance(tmp_path, mutation):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    out, receipt = apply(archive, input_path, [entry])
    effective = pd.read_parquet(out)
    sidecar = availability.receipt_path(out)
    if mutation in ("missing", "cleared_labels"):
        sidecar.unlink()
        if mutation == "cleared_labels":
            effective.loc[:, "source"] = "cms"
    elif mutation == "entry":
        receipt["entries"].clear()
        atomic_json(sidecar, receipt)
    elif mutation == "table":
        effective.loc[0, "announced_at"] += pd.Timedelta(minutes=1)
    else:
        receipt["fresh_holdout_eligible"] = True
        atomic_json(sidecar, receipt)
    with pytest.raises(ValueError):
        availability.verify_effective(out, effective)


def test_nontermination_screen_is_required_and_cannot_leave_an_acting_notice(tmp_path):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    entry["method"] = "required_nontermination_screen"
    out, body = apply(archive, input_path, [entry])
    effective = pd.read_parquet(out)
    with pytest.raises(ValueError, match="nontermination screen"):
        availability.canonical_provenance(body, effective, settlements={})
    rulings = [
        dict(
            symbol="ALPHAUSDT",
            notice_id=CODE,
            decision="not_a_termination",
            evidence="Organizer-only source-backed nontermination fixture",
        )
    ]
    screen = lifecycle.screen_notices(effective, rulings, symbols={"ALPHAUSDT"})
    screened = lifecycle.canonical_notices(screen.notices)
    assert screen.dropped.reason.tolist() == ["not_a_termination"]
    assert screen.dropped.raw_sha256.tolist() == effective.raw_sha256.tolist()
    assert screen.remaining_adjudications == ()
    assert lifecycle.pending_at(screen.notices, pd.Timestamp("2024-01-05T00:00Z")) == frozenset()
    canonical = availability.canonical_provenance(body, screened, settlements={})
    assert canonical["required_nontermination_screens"] == [CODE]
    root = tmp_path / "canonical"
    root.mkdir()
    atomic_json(root / "settlements.json", {})
    atomic_json(root / availability.CANONICAL_RECEIPT, canonical)
    assert (
        availability.generation_marker(root, screened)[availability.MANIFEST_KEY][
            "fresh_holdout_eligible"
        ]
        is False
    )


def test_real_lifecycle_keeps_required_nontermination_out_of_actions_but_in_diagnostics(tmp_path):
    from tests.tournament.v9.test_contract_life_classification import bars, metadata

    archive, input_path, _, entry, _ = prepare(tmp_path)
    entry["method"] = "required_nontermination_screen"
    out, _receipt = apply(archive, input_path, [entry])
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    initial = bars("ALPHAUSDT").iloc[[0]]
    # Reverse diagnostics mature only after settlement + the seven-day gap + match tolerance.
    market = pd.concat([initial] * (24 * 24), ignore_index=True)
    market["open_time"] = pd.date_range(
        "2024-01-01", periods=len(market), freq="h", tz="UTC"
    ).as_unit("us")
    market.to_parquet(canonical / "bars_1h.parquet", index=False)
    info = metadata("ALPHAUSDT")
    info.update(
        onboardDate=milliseconds("2024-01-01T00:00Z"),
        deliveryDate=4133404800000,
        status="TRADING",
    )
    metadata_path = tmp_path / "exchange-info.json"
    atomic_json(metadata_path, dict(symbols=[info]))
    pool = tmp_path / "pool.json"
    atomic_json(pool, dict(symbols=["ALPHAUSDT"]))
    rulings = tmp_path / "adjudications.json"
    atomic_json(
        rulings,
        [
            dict(
                symbol="ALPHAUSDT",
                notice_id=CODE,
                decision="not_a_termination",
                evidence="Synthetic reviewed source decision",
            )
        ],
    )
    ruling_bytes = rulings.read_bytes()
    result = lifecycle.build_lifecycle(
        lifecycle.LifecycleInputs(
            bars_1h=canonical / "bars_1h.parquet",
            notices=out,
            exchange_info=(metadata_path,),
            archive_symbols=None,
            adjudications=rulings,
            pool=pool,
        ),
        canonical,
        log=lambda message: None,
    )
    assert result.status == 0, result.report["errors"]
    assert rulings.read_bytes() == ruling_bytes
    assert result.report["inputs"]["adjudications"]["entries"] == 1
    assert result.report["notices"]["acting"] == 0
    assert result.report["notices"]["dropped"] == {"not_a_termination": 1}
    dropped = result.report["notices"]["dropped_rows"][0]
    assert dropped["notice_id"] == CODE and dropped["symbol"] == "ALPHAUSDT"
    assert dropped["raw_sha256"] == archive.sha256(CODE)
    assert dropped["url"] == notices.article_url(CODE)
    assert result.report["notices_without_termination"][0]["explanation"] == "adjudicated"
    assert result.report["reconciliation"]["counts"]["terminations"] == 0
    assert json.loads((canonical / "settlements.json").read_text()) == {}
    acting = pd.read_parquet(canonical / "notices.parquet")
    assert acting.empty
    receipt = json.loads((canonical / availability.CANONICAL_RECEIPT).read_text())
    assert receipt["canonical_screen_verified"] is True
    assert receipt["required_nontermination_screens"] == [CODE]
    assert (
        availability.generation_marker(canonical, acting)[availability.MANIFEST_KEY][
            "fresh_holdout_eligible"
        ]
        is False
    )


@pytest.mark.parametrize("mutation", ["labels", "projection", "receipt_and_labels", "upstream"])
def test_snapshot_refuses_dropped_or_changed_classification_and_bound_source_provenance(
    tmp_path, mutation
):
    archive, input_path, _, entry, _ = prepare(tmp_path)
    out, receipt = apply(archive, input_path, [entry])
    effective = pd.read_parquet(out)
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    body = availability.canonical_provenance(receipt, effective, settlements={})
    atomic_json(canonical / "settlements.json", {})
    path = canonical / availability.CANONICAL_RECEIPT
    atomic_json(path, body)
    atomic_json(
        canonical / "lifecycle_report.json",
        dict(
            outputs={
                availability.CANONICAL_RECEIPT: availability._file(path),
            }
        ),
    )
    if mutation in ("labels", "receipt_and_labels"):
        effective.loc[:, "source"] = "cms"
        if mutation == "receipt_and_labels":
            path.unlink()
    elif mutation == "projection":
        effective.loc[0, "settlement_at"] += pd.Timedelta(hours=1)
    else:
        availability.receipt_path(out).unlink()
    with pytest.raises(ValueError):
        availability.generation_marker(canonical, effective)


def test_editorial_future_schedule_does_not_replace_distinct_original_and_successor(tmp_path):
    archive, input_path, _, entry, _ = prepare(tmp_path, updated="2024-01-20T00:00Z")
    other = "b" * 32
    quote, _ = add_article(
        archive,
        code=other,
        published="2024-01-05T00:00Z",
        settlement="2024-01-31T09:00Z",
        updated="2024-01-06T00:00Z",
    )
    frame = notices.parse_archive(archive).frame
    frame.to_parquet(input_path, index=False)
    entry["method"] = "editorial_exclusion_and_distinct_successor"
    entry["related_notice"] = dict(
        notice_id=other,
        raw_sha256=archive.sha256(other),
        operative_projection_sha256=availability.projection_sha256(frame[frame.notice_id == other]),
    )
    second = reviewed(archive, frame, other, quote)
    out, _ = apply(archive, input_path, [entry, second])
    effective = pd.read_parquet(out).set_index("notice_id")
    assert effective.loc[CODE, "announced_at"] == pd.Timestamp("2024-01-01T00:00Z")
    assert effective.loc[CODE, "settlement_at"] == pd.Timestamp("2024-01-10T09:00Z")
    assert effective.loc[other, "announced_at"] == pd.Timestamp("2024-01-05T00:00Z")
    assert effective.loc[other, "settlement_at"] == pd.Timestamp("2024-01-31T09:00Z")


@pytest.mark.parametrize("mutation", ["wrong_life", "cleared_alias", "mapping"])
def test_notice_aliases_are_bound_to_the_actual_split_lives_mapping(tmp_path, mutation):
    archive = notices.NoticeArchive(tmp_path / "raw")
    quote, _ = add_article(
        archive,
        published="2024-01-22T00:00Z",
        settlement="2024-01-30T09:00Z",
        updated="2024-01-23T00:00Z",
    )
    nominal = notices.parse_archive(archive).frame
    input_path = archive.root / "parsed.parquet"
    nominal.to_parquet(input_path, index=False)
    out, receipt = apply(archive, input_path, [reviewed(archive, nominal, CODE, quote)])
    effective = pd.read_parquet(out)
    spans = {
        "ALPHAUSDT": [
            (pd.Timestamp("2024-01-10T09:00Z"), pd.Timestamp("2024-01-20T00:00Z")),
            (pd.Timestamp("2024-01-30T09:00Z"), None),
        ]
    }
    body = availability.canonical_provenance(receipt, effective, settlements=spans)
    correct = lifecycle.split_lives({"notices": effective}, spans).frames["notices"]
    assert correct.symbol.tolist() == ["ALPHAUSDT@20240120"]
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    atomic_json(canonical / "settlements.json", lifecycle.settlements_json(spans))
    atomic_json(canonical / availability.CANONICAL_RECEIPT, body)
    assert availability.generation_marker(canonical, correct)
    wrong = correct.copy()
    if mutation == "mapping":
        atomic_json(canonical / "settlements.json", {})
    else:
        wrong.loc[:, "symbol"] = "ALPHAUSDT@20240130" if mutation == "wrong_life" else "ALPHAUSDT"
        # Even a copied normalized projection or restamped alias digest cannot override
        # the independently bound canonical lifecycle mapping.
        body["canonical_projection_sha256"] = availability.projection_sha256(wrong)
        atomic_json(canonical / availability.CANONICAL_RECEIPT, body)
    with pytest.raises(ValueError):
        availability.generation_marker(canonical, wrong)


def test_snapshot_and_mount_bind_reconstruction_and_production_fresh_gate_refuses(tmp_path):
    frames = synthetic.fixture_frames(n_symbols=3, weeks=4, start="2024-01-01")
    row = frames["notices"].iloc[0]
    archive = notices.NoticeArchive(tmp_path / "raw")
    quote, _ = add_article(
        archive,
        code=row.notice_id,
        symbol=row.symbol,
        published=row.announced_at.isoformat(),
        settlement=row.settlement_at.isoformat(),
        updated=(row.announced_at + pd.Timedelta(minutes=20)).isoformat(),
        title=row.title,
    )
    nominal = notices.parse_archive(archive).frame
    input_path = archive.root / "parsed.parquet"
    nominal.to_parquet(input_path, index=False)
    entry = reviewed(archive, nominal, row.notice_id, quote)
    out, receipt = apply(archive, input_path, [entry])
    frames["notices"] = pd.read_parquet(out)
    canonical = synthetic.write_canonical(tmp_path / "canonical", frames)
    spans = {row.symbol: [(row.settlement_at, None)]}
    atomic_json(canonical / "settlements.json", lifecycle.settlements_json(spans))
    body = availability.canonical_provenance(receipt, frames["notices"], settlements=spans)
    atomic_json(canonical / availability.CANONICAL_RECEIPT, body)
    start = frames["bars_1h"].open_time.min()
    end = start + pd.Timedelta(weeks=4)
    identity = snapshot.build_generation(canonical, tmp_path / "generations", start=start, end=end)
    generation = tmp_path / "generations" / identity
    full = CausalStore.open(generation)
    marker = full.manifest["sources"][availability.MANIFEST_KEY]
    assert marker["classification"] == "reconstructed_historical"
    mount_id = snapshot.build_is_mount(
        generation, tmp_path / "mounts", cut=start + pd.Timedelta(weeks=1)
    )
    mount = CausalStore.open(tmp_path / "mounts" / (snapshot.MOUNT_PREFIX + mount_id))
    assert mount.manifest["sources"][availability.MANIFEST_KEY] == marker
    assert mount.raw_table(
        "notices"
    ).empty  # Its cutoff does not erase the parent source classification.
    for store in (full, mount):
        with pytest.raises(ValueError, match="fresh holdout"):
            availability.require_fresh_eligible(store)
    missing = SimpleNamespace(manifest=dict(sources={}), raw_table=lambda _: frames["notices"])
    with pytest.raises(ValueError, match="provenance"):
        availability.require_fresh_eligible(missing)
    (canonical / availability.CANONICAL_RECEIPT).unlink()
    with pytest.raises(ValueError, match="provenance"):
        availability.generation_marker(canonical, frames["notices"])
