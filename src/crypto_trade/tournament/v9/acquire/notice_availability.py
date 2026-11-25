"""Reviewed historical availability of operative notice projections.

This organizer-only preprocessing never claims untouched historical observations or exact
original publication visibility. It changes the canonical effective ``announced_at`` once,
before lifecycle, universe, minute-event and strategy-context consumers.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd

from ..artifacts import atomic_json, digest
from ..datasets import validate_frame
from . import notices

OVERRIDE_SCHEMA = "top40-v9-notice-availability-overrides-v1"
RECEIPT_SCHEMA = "top40-v9-notice-availability-v1"
SOURCE = "cms_reconstructed_historical"
CANONICAL_RECEIPT = "notice_availability.json"
MANIFEST_KEY = "notice_availability_classification"
CLASSIFICATION = "reconstructed_historical"
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_METHODS = {
    "operative_version_upper_bound",
    "retained_capture_upper_bound",
    "publisher_scoped_unchanged_projection",
    "required_nontermination_screen",
    "editorial_exclusion_and_distinct_successor",
}
_ENTRY_KEYS = {
    "notice_id",
    "raw_sha256",
    "operative_projection_sha256",
    "method",
    "available_at",
    "bound",
    "scope_quote",
    "scope_quote_sha256",
    "assumption",
    "evidence",
    "related_notice",
}
_RECEIPT_KEYS = {
    "schema",
    "classification",
    "fresh_holdout_eligible",
    "input",
    "overrides",
    "archive_root",
    "output",
    "entries",
}


def receipt_path(path):
    return Path(path).with_suffix(".availability.json")


def _file(path, *, within=None):
    path = Path(path).absolute()
    if path.resolve() != path or not path.is_file():
        raise ValueError("notice evidence must be a real regular file without symlinks")
    if within is not None and not path.is_relative_to(Path(within).resolve()):
        raise ValueError("notice evidence must be adopted into this current notice archive")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _sha(value, label):
    if not isinstance(value, str) or _HASH.fullmatch(value) is None:
        raise ValueError(label + " must be an exact SHA256")
    return value


def _json(path):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate key in notice availability provenance")
            value[key] = item
        return value

    def no_constant(value):
        raise ValueError("nonfinite number in notice availability provenance")

    value = json.loads(Path(path).read_text(), object_pairs_hook=unique, parse_constant=no_constant)
    if not isinstance(value, dict):
        raise ValueError("notice availability provenance must be a JSON object")
    return value


def _time(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("availability times must be explicit timezone-aware instants")
    return stamp.tz_convert("UTC").as_unit("us")


def _iso(value):
    return None if value is None or pd.isna(value) else _time(value).isoformat()


def operative_projection(frame):
    """Bind symbols, kind/cancellation semantics, times and title, excluding dynamic footers."""
    columns = [name for name, _ in notices.datasets.SPECS["notices"].columns if name != "source"]
    # DatasetSpec deliberately exposes its schema as (name,type) pairs, not dataframe metadata.
    rows = []
    for row in frame.sort_values(["notice_id", "symbol"], kind="stable").to_dict("records"):
        rows.append(
            {
                name: _iso(row[name]) if name in ("announced_at", "settlement_at") else row[name]
                for name in columns
            }
        )
    return rows


def projection_sha256(frame):
    return digest(operative_projection(frame))


def _base(archive, input_path):
    held = _file(input_path)
    frame = validate_frame("notices", pd.read_parquet(input_path))
    report = notices.parse_archive(archive)
    if report.failures:
        raise ValueError("availability preprocessing requires a completely parsed raw archive")
    if projection_sha256(frame) != projection_sha256(report.frame) or not frame["source"].equals(
        report.frame["source"]
    ):
        raise ValueError("input notices differ from this parser's raw-source nominal projection")
    return held, frame, report


def inspect(archive, input_path):
    held, frame, report = _base(archive, input_path)
    cases = []
    for review in report.review:
        code = review["code"]
        raw = archive.get(code)
        selected = frame[frame.notice_id == code]
        cases.append(
            {
                **review,
                "raw_sha256": archive.sha256(code),
                "operative_projection_sha256": projection_sha256(selected),
                "operative_projection": operative_projection(selected),
                "body_sha256": digest(raw["data"].get("body")),
                "normalized_article_text": notices.article_text(raw["data"]),
            }
        )
    return {
        "schema": "top40-v9-notice-availability-inspection-v1",
        "input": held,
        "reviewed": False,
        "cases": cases,
    }


def _primary_url(value):
    if not isinstance(value, str):
        raise ValueError("primary source URL must be a string")
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or not (
            host == "binance.com"
            or host.endswith(".binance.com")
            or (host == "web.archive.org" and "/https://www.binance.com/" in parsed.path)
        )
    ):
        raise ValueError("notice availability needs an exact primary Binance source URL")


def _evidence(entries, archive):
    if not isinstance(entries, list) or not entries:
        raise ValueError("every reviewed notice requires primary evidence")
    verified = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) not in (
            {"path", "sha256", "url"},
            {"path", "sha256", "url", "receipt_path", "receipt_sha256"},
        ):
            raise ValueError("malformed notice evidence record")
        held = _file(entry["path"], within=archive.root)
        if held["sha256"] != _sha(entry["sha256"], "evidence digest"):
            raise ValueError("notice source evidence bytes changed")
        _primary_url(entry["url"])
        value = {**held, "url": entry["url"]}
        if "receipt_path" in entry:
            receipt = _file(entry["receipt_path"], within=archive.root)
            if receipt["sha256"] != _sha(entry["receipt_sha256"], "source receipt digest"):
                raise ValueError("notice source receipt bytes changed")
            payload = _json(receipt["path"])
            if payload.get("sha256") != held["sha256"] or payload.get("url") != entry["url"]:
                raise ValueError("source receipt does not bind this exact evidence and URL")
            value["receipt"] = receipt
        verified.append(value)
    return verified


def _bound(entry, raw, evidence):
    bound = entry["bound"]
    if not isinstance(bound, dict) or set(bound) != {"method", "value", "precision", "timezone"}:
        raise ValueError("availability correction needs an explicit bound method and precision")
    method = bound["method"]
    if entry["method"] == "retained_capture_upper_bound" and method != "capture_time":
        raise ValueError("retained original body requires an actual captured-version receipt")
    if method == "aoe_date_end":
        if (
            bound["precision"] != "day"
            or bound["timezone"] != "UTC-12"
            or not isinstance(bound["value"], str)
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}", bound["value"]) is None
            or bound["value"] not in entry["scope_quote"]
        ):
            raise ValueError("date-only evidence needs its literal date and anywhere-on-Earth end")
        return pd.Timestamp(dt.date.fromisoformat(bound["value"]), tz="UTC") + pd.Timedelta(
            hours=36
        )
    if method == "cms_update_minute_ceiling":
        if bound != dict(method=method, value=None, precision="minute", timezone="UTC"):
            raise ValueError("CMS minute bound is derived from its actual raw update time")
        updated = raw["data"].get("lastUpdateTime")
        if type(updated) is not int:
            raise ValueError("raw CMS envelope has no exact lastUpdateTime")
        return pd.Timestamp(updated, unit="ms", tz="UTC").floor("min") + pd.Timedelta(minutes=1)
    if method == "capture_time":
        if (
            entry["method"] != "retained_capture_upper_bound"
            or bound["precision"] != "second"
            or bound["timezone"] != "UTC"
        ):
            raise ValueError("retained capture needs its explicit UTC capture instant")
        capture = _time(bound["value"])
        matches = []
        for item in evidence:
            if "receipt" not in item:
                continue
            payload = _json(item["receipt"]["path"])
            if payload.get("http_status") != 200 or not payload.get("memento_datetime"):
                continue
            observed = _time(parsedate_to_datetime(payload["memento_datetime"]))
            if observed == capture:
                text = html.unescape(re.sub(r"<[^>]+>", " ", Path(item["path"]).read_text()))
                if " ".join(entry["scope_quote"].split()) not in " ".join(text.split()):
                    raise ValueError(
                        "retained original capture does not contain its operative quote"
                    )
                matches.append(item)
        if len(matches) != 1:
            raise ValueError("capture instant needs one exact retained original-version receipt")
        return capture
    raise ValueError("unsupported availability bound method")


def _prepare_overrides(archive, input_path, overrides_path):
    held, frame, report = _base(archive, input_path)
    overrides_file = _file(overrides_path)
    body = _json(overrides_path)
    if (
        not isinstance(body, dict)
        or set(body) != {"schema", "input_sha256", "entries"}
        or body["schema"] != OVERRIDE_SCHEMA
        or body["input_sha256"] != held["sha256"]
        or not isinstance(body["entries"], list)
    ):
        raise ValueError("availability review does not bind this exact parsed input")
    required = {review["code"] for review in report.review}
    entries = {}
    for entry in body["entries"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != _ENTRY_KEYS
            or entry.get("notice_id") in entries
        ):
            raise ValueError("availability review has malformed or duplicate same-ID entries")
        entries[entry["notice_id"]] = entry
    if set(entries) != required:
        raise ValueError("every flagged article requires exactly one explicit reviewed projection")
    effective = frame.copy()
    reviewed = []
    for code, entry in sorted(entries.items()):
        raw = archive.get(code)
        selected = frame[frame.notice_id == code]
        text = notices.article_text(raw["data"])
        if entry["raw_sha256"] != archive.sha256(code) or entry[
            "operative_projection_sha256"
        ] != projection_sha256(selected):
            raise ValueError("reviewed raw or operative notice projection changed")
        quote = entry["scope_quote"]
        if (
            not isinstance(quote, str)
            or not quote.strip()
            or quote not in text
            or hashlib.sha256(quote.encode()).hexdigest() != entry["scope_quote_sha256"]
            or not isinstance(entry["assumption"], str)
            or not entry["assumption"].strip()
        ):
            raise ValueError(
                "reviewed publisher scope requires exact text/hash and explicit assumption"
            )
        if entry["method"] not in _METHODS:
            raise ValueError("unsupported notice availability review method")
        evidence = _evidence(entry["evidence"], archive)
        if not any(code in item["url"] for item in evidence):
            raise ValueError("primary evidence must identify the exact reviewed article")
        nominal = selected.announced_at.unique()
        if len(nominal) != 1:
            raise ValueError("one article cannot have conflicting nominal availability versions")
        available = _time(nominal[0])
        if entry["method"] in ("operative_version_upper_bound", "retained_capture_upper_bound"):
            available = max(available, _bound(entry, raw, evidence))
            if _time(entry["available_at"]) != available:
                raise ValueError("reviewed effective availability disagrees with its exact bound")
        elif entry["bound"] is not None or entry["available_at"] is not None:
            raise ValueError("unchanged projection/screens cannot invent an availability override")
        settlements = selected.settlement_at.dropna()
        if any(available >= settlement for settlement in settlements):
            raise ValueError("operative version was not evidenced before its settlement")
        related = entry["related_notice"]
        if entry["method"] == "editorial_exclusion_and_distinct_successor":
            if (
                not isinstance(related, dict)
                or set(related) != {"notice_id", "raw_sha256", "operative_projection_sha256"}
                or related["notice_id"] == code
                or related["notice_id"] not in set(frame.notice_id)
            ):
                raise ValueError(
                    "supersession needs a distinct parsed, hash-bound successor article"
                )
            other = frame[frame.notice_id == related["notice_id"]]
            if (
                archive.sha256(related["notice_id"]) != related["raw_sha256"]
                or projection_sha256(other) != related["operative_projection_sha256"]
            ):
                raise ValueError("distinct successor notice projection changed")
        elif related is not None:
            raise ValueError("only an explicit supersession may claim a related notice")
        mask = effective.notice_id == code
        effective.loc[mask, "announced_at"] = available
        effective.loc[mask, "source"] = SOURCE
        listing = archive.listing(code)
        reviewed.append(
            {
                **entry,
                "evidence": evidence,
                "original_publish_at": None
                if raw["data"].get("publishDate") is None
                else _iso(notices._utc_ms(raw["data"]["publishDate"])),
                "original_release_at": None
                if raw["data"].get("releaseDate") is None
                else _iso(notices._utc_ms(raw["data"]["releaseDate"])),
                "listing_release_at": None
                if listing is None
                else _iso(notices._utc_ms(listing["release_ms"])),
                "nominal_announced_at": _iso(nominal[0]),
                "effective_announced_at": _iso(available),
                "body_sha256": digest(raw["data"].get("body")),
                "original_body_captured": entry["method"] == "retained_capture_upper_bound",
                "original_body_unavailable": entry["method"] != "retained_capture_upper_bound",
                "exact_original_publication_visibility_verified": False,
                "effective_projection_sha256": projection_sha256(effective[mask]),
            }
        )
    effective = validate_frame("notices", effective)
    return held, overrides_file, effective, reviewed


def apply_overrides(archive, input_path, overrides_path, out):
    held, overrides_file, effective, reviewed = _prepare_overrides(
        archive, input_path, overrides_path
    )
    out = Path(out).absolute()
    sidecar = receipt_path(out)
    if out.exists() or sidecar.exists() or out.parent.resolve() != out.parent:
        raise ValueError("availability preprocessing requires a new real output and receipt")
    if _file(input_path) != held or _file(overrides_path) != overrides_file:
        raise ValueError("notice input or review changed during preprocessing")
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_name("." + out.name + ".availability-part")
    try:
        effective.to_parquet(temporary, compression="zstd", index=False)
        os.replace(temporary, out)
    finally:
        temporary.unlink(missing_ok=True)
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "classification": CLASSIFICATION,
        "fresh_holdout_eligible": False,
        "input": held,
        "overrides": overrides_file,
        "archive_root": str(archive.root.resolve()),
        "output": {
            **_file(out),
            "rows": len(effective),
            "projection_sha256": projection_sha256(effective),
        },
        "entries": reviewed,
    }
    atomic_json(sidecar, receipt)
    return receipt


def verify_effective(path, frame):
    """Required lifecycle input provenance, before any screen or life-name transformation."""
    path = Path(path)
    sidecar = receipt_path(path)
    reconstructed = frame.source.eq(SOURCE).any()
    if not sidecar.exists():
        required = False
        if (path.parent / "index.jsonl").is_file():
            archive = notices.NoticeArchive(path.parent)
            required = any(
                notices.review_reasons(archive.get(code), archive.listing(code))
                for code in set(frame.notice_id)
                if code in set(archive.codes())
            )
        if reconstructed or required:
            raise ValueError(
                "reconstructed notices are missing their reviewed availability receipt"
            )
        return None
    body = _json(_file(sidecar)["path"])
    if (
        set(body) != _RECEIPT_KEYS
        or body.get("schema") != RECEIPT_SCHEMA
        or body.get("classification") != CLASSIFICATION
        or body.get("fresh_holdout_eligible") is not False
        or body.get("output", {}).get("sha256") != _file(path)["sha256"]
        or body["output"].get("projection_sha256") != projection_sha256(frame)
        or not isinstance(body.get("entries"), list)
    ):
        raise ValueError("effective notice table does not match its availability provenance")
    archive = notices.NoticeArchive(Path(body["archive_root"]))
    original, overrides, expected, entries = _prepare_overrides(
        archive,
        Path(body["input"]["path"]),
        Path(body["overrides"]["path"]),
    )
    if (
        original != body["input"]
        or overrides != body["overrides"]
        or entries != body["entries"]
        or projection_sha256(expected) != projection_sha256(frame)
        or not expected.source.equals(frame.source)
    ):
        raise ValueError(
            "effective notice provenance no longer reproduces its complete source review"
        )
    reviewed = {entry["notice_id"] for entry in body["entries"]}
    actual = set(frame.loc[frame.source.eq(SOURCE), "notice_id"])
    if reviewed != actual or len(reviewed) != len(body["entries"]):
        raise ValueError("effective notice table dropped or duplicated reviewed availability cases")
    return body


def _life_projection(frame, settlements):
    from ..lifecycle import plain_settlements, settlements_json, split_lives

    plain = plain_settlements(settlements)
    expected = split_lives({"notices": frame}, plain).frames["notices"]
    return projection_sha256(expected), digest(settlements_json(plain))


def canonical_provenance(body, frame, *, settlements):
    if body is None:
        return None
    acting = set(frame.notice_id)
    required = {
        entry["notice_id"]
        for entry in body["entries"]
        if entry["method"] == "required_nontermination_screen"
    }
    if required & acting:
        raise ValueError("required source-backed nontermination screen was omitted or changed")
    projection, mapping = _life_projection(frame, settlements)
    return {
        **body,
        "required_nontermination_screens": sorted(required),
        "acting_notice_ids": sorted(acting),
        "canonical_screen_verified": True,
        "upstream_receipt": _file(receipt_path(body["output"]["path"])),
        "canonical_projection_sha256": projection,
        "life_mapping_sha256": mapping,
    }


def generation_marker(directory, frame):
    """A receipt and row label must agree; neither may silently disappear at snapshot time."""
    path = Path(directory) / CANONICAL_RECEIPT
    lifecycle_report = Path(directory) / "lifecycle_report.json"
    expected = None
    if lifecycle_report.is_file():
        expected = _json(lifecycle_report).get("outputs", {}).get(CANONICAL_RECEIPT)
    if not path.exists():
        if frame.source.eq(SOURCE).any() or expected is not None:
            raise ValueError("snapshot lost reconstructed-notice provenance")
        return {}
    held = _file(path)
    body = _json(path)
    from ..lifecycle import read_settlements

    mapping = read_settlements(Path(directory) / "settlements.json")
    projection, mapping_sha = _life_projection(frame, mapping)
    if (
        body.get("schema") != RECEIPT_SCHEMA
        or body.get("classification") != CLASSIFICATION
        or body.get("fresh_holdout_eligible") is not False
        or body.get("canonical_screen_verified") is not True
        or body.get("canonical_projection_sha256") != projection_sha256(frame)
        or projection != projection_sha256(frame)
        or body.get("life_mapping_sha256") != mapping_sha
        or (expected is not None and expected.get("sha256") != held["sha256"])
    ):
        raise ValueError("snapshot notice availability provenance is malformed or unverified")
    upstream = body.get("upstream_receipt", {})
    if (
        not isinstance(upstream, dict)
        or set(upstream) != {"path", "sha256"}
        or _file(upstream["path"]) != upstream
        or digest({key: body[key] for key in _RECEIPT_KEYS}) != upstream["sha256"]
    ):
        raise ValueError(
            "snapshot lost or changed its complete upstream notice availability review"
        )
    reviewed = {entry["notice_id"] for entry in body.get("entries", [])}
    acting = set(frame.notice_id)
    if (reviewed & acting) != set(frame.loc[frame.source.eq(SOURCE), "notice_id"]) or set(
        body.get("required_nontermination_screens", [])
    ) & acting:
        raise ValueError("snapshot notice availability labels or required screens disagree")
    return {
        MANIFEST_KEY: {
            "classification": CLASSIFICATION,
            "fresh_holdout_eligible": False,
            "receipt_sha256": held["sha256"],
        }
    }


def require_fresh_eligible(store):
    from ..unobserved import CANONICAL_NAME
    from ..unobserved import MARKER_KEY as UNKNOWN_MARKER

    manifest = store.manifest
    sources = manifest.get("sources", {})
    if not isinstance(sources, dict):
        raise ValueError("fresh qualification lacks complete source provenance")
    if (
        "contract_identity_classification" in sources
        or manifest.get("contract_identity_classification") is not None
        or "contract_life_identity.json" in sources
    ):
        raise ValueError(
            "reconstructed historical contract identity cannot qualify a fresh holdout"
        )
    if MANIFEST_KEY in sources or manifest.get(MANIFEST_KEY) is not None:
        raise ValueError("reconstructed historical notices cannot qualify a fresh holdout")
    if (
        UNKNOWN_MARKER in sources
        or manifest.get(UNKNOWN_MARKER) is not None
        or CANONICAL_NAME in sources
    ):
        raise ValueError("unobserved historical trade data cannot qualify a fresh holdout")
    frame = store.raw_table("notices")
    if "source" not in frame or frame.source.eq(SOURCE).any():
        raise ValueError("fresh holdout lost or contains reconstructed-notice provenance")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inspect", "apply-overrides"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--overrides", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    archive = notices.NoticeArchive(args.root)
    if args.command == "inspect":
        atomic_json(args.out, inspect(archive, args.input))
    else:
        if args.overrides is None:
            parser.error("apply-overrides requires --overrides")
        result = apply_overrides(archive, args.input, args.overrides, args.out)
        print(
            json.dumps(
                {
                    "classification": result["classification"],
                    "reviewed_cases": len(result["entries"]),
                    "receipt": str(receipt_path(args.out)),
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
