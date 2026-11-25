import dataclasses
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from crypto_trade.tournament.v9.acquire.archives import ArchiveKey, ArchiveStore
from crypto_trade.tournament.v10.acquire import ResearchScope
from crypto_trade.tournament.v10.build import KINDS, build, file_entry


@pytest.fixture
def inputs(tmp_path):
    scope = ResearchScope(
        schema="top40-v10-research-data-scope-v1",
        market="binance-usdm",
        start="2020-01-01T00:00:00Z",
        end="2020-02-01T00:00:00Z",
        purpose="exposed_history_research",
        evaluation_mode="prospective",
        user_words="organizer fixture",
        exposure_evidence_sha256="a" * 64,
    )
    raw = tmp_path / "raw"
    store = ArchiveStore(raw / "archives")
    audit = dict(
        schema="top40-v10-raw-archive-audit-v1",
        scope=scope.identity,
        purpose="exposed_history_research",
        kinds={},
    )
    for kind in KINDS:
        key = ArchiveKey(kind, "BTCUSDT", "2020-01")
        path = store.path(key)
        path.parent.mkdir(parents=True)
        if kind == "funding_monthly":
            text = "calc_time,funding_interval_hours,last_funding_rate\n1577836800000,8,0.0001\n"
        else:
            text = "\n".join(
                f"{stamp},100,101,99,100,1,{stamp + 3599999},100,1,0.5,50,0"
                for stamp in (1577836800000, 1577844000000)
            )
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data.csv", text)
        sha = file_entry(path)["sha256"]
        sidecar = store.checksum_path(key)
        sidecar.write_text(sha + " " + key.filename + "\n")
        store.index_path(kind).write_text("fixture index")
        manifest = tmp_path / (kind + ".json")
        manifest.write_text(
            json.dumps({str(key): dict(zip=sha, checksum=file_entry(sidecar)["sha256"])})
        )
        audit["kinds"][kind] = dict(
            summary=dict(ok=1),
            index=file_entry(store.index_path(kind)),
            audited_inputs=file_entry(manifest),
        )
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit))
    return scope, raw, audit_path, tmp_path / "tables"


def test_real_parsers_build_and_resume_exact_tables(inputs, monkeypatch):
    import crypto_trade.tournament.v10.build as module

    report = build(*inputs, synthetic=True)
    assert report["rows"] == dict(bars_1h=2, mark_1h=2, funding_archived=1)
    assert report["interior_missing_hours"] == dict(bars_1h=1, mark_1h=1)
    assert not report["executable_generation"]
    monkeypatch.setattr(module, "_read", lambda *a, **kw: pytest.fail("cached symbol reparsed"))
    assert build(*inputs, synthetic=True) == report
    path = inputs[-1] / "symbols/BTCUSDT/bars_1h.parquet"
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        build(*inputs, synthetic=True)


def test_cross_boundary_refused_before_output_creation(inputs):
    scope, raw, audit_path, out = inputs
    narrower = ResearchScope(
        **(
            dataclasses.asdict(scope)
            | dict(end="2020-01-01T00:00:00Z", start="2019-12-01T00:00:00Z")
        )
    )
    audit = json.loads(audit_path.read_text())
    audit["scope"] = narrower.identity
    audit_path.write_text(json.dumps(audit))
    with pytest.raises(ValueError, match="research boundary"):
        build(narrower, raw, audit_path, out, synthetic=True)
    assert not out.exists()


def test_changed_archive_fails_without_publishing_partial_symbol(inputs):
    scope, raw, audit, out = inputs
    store = ArchiveStore(raw / "archives")
    key = ArchiveKey("mark_1h_monthly", "BTCUSDT", "2020-01")
    store.path(key).write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        build(scope, raw, audit, out, synthetic=True)
    assert not (out / "symbols/BTCUSDT").exists()
    assert not (out / "report.json").exists()


def test_aliases_and_raw_overlap_are_refused(inputs, tmp_path):
    scope, raw, audit, out = inputs
    alias = tmp_path / "alias"
    alias.symlink_to(raw, target_is_directory=True)
    with pytest.raises(ValueError, match="aliases"):
        build(scope, alias, audit, out, synthetic=True)
    with pytest.raises(ValueError, match="separate"):
        build(scope, raw, audit, raw / "tables", synthetic=True)


def test_funding_event_outside_archive_month_is_not_published(inputs):
    scope, raw, audit, out = inputs
    store = ArchiveStore(raw / "archives")
    key = ArchiveKey("funding_monthly", "BTCUSDT", "2020-01")
    path = store.path(key)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("data.csv", "1580515200000,8,0.0001\n")
    payload = json.loads(audit.read_text())
    entry = payload["kinds"][key.kind]["audited_inputs"]
    manifest = Path(entry["path"])
    held = json.loads(manifest.read_text())
    held[str(key)]["zip"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(held))
    payload["kinds"][key.kind]["audited_inputs"] = file_entry(manifest)
    audit.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="outside its archive month"):
        build(scope, raw, audit, out, synthetic=True)
    assert not (out / "symbols/BTCUSDT").exists()
