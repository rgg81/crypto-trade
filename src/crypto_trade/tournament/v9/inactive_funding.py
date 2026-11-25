"""Independently reviewed, fixed-window inactive reference streams; never instrument identities.

Public exchanges may keep publishing funding and price-index stubs after a perpetual closes.
An absent canonical life supplies no exemption. This module requires an exact primary closure,
complete captured price catalogues, verified observations and an independent source-bound review.
Its authority ends at the frozen exclusive end and never follows a ticker into a new life.
"""

from __future__ import annotations

import io
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import pandas as pd

from crypto_trade.tournament.v9 import life_identity, lifecycle
from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    _parse_checksum,
    read_kline_zip,
)
from crypto_trade.tournament.v9.acquire.notices import _stamps
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.sdk.identifiers import validate_contract_symbol
from crypto_trade.tournament.v9.windows import utc

SCHEMA = "top40-v9-inactive-funding-review-v1"
APPROVAL_SCHEMA = "top40-v9-inactive-funding-approval-v1"
RECEIPT_SCHEMA = "top40-v9-inactive-funding-receipt-v1"
MARKER_KEY = "inactive_funding_domain_classification"
RECEIPT_NAME = "inactive_funding_domains.json"


def _json(path):
    data, held = life_identity.artifact(path)
    return json.loads(data), held


def _inside(path, raw):
    absolute = Path(os.path.abspath(path))
    if absolute.resolve() != absolute or not absolute.is_relative_to(raw):
        raise ValueError("inactive funding source escapes the real own raw root")
    return absolute


def _context_start(start):
    from .funding import _context

    return _context(utc(start))


def _target_index(path, raw, ticker):
    path = _inside(path, raw)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > 64 * 1024 * 1024
        ):
            raise ValueError("inactive price index is not a bounded independent regular file")
        records = {}
        with os.fdopen(fd, "rb", closefd=False) as stream:
            for line in stream:
                if len(line) > 32768:
                    raise ValueError("inactive price index has an oversized record")
                row = json.loads(line)
                if row["key"].split("/")[1] == ticker:
                    records[row["key"]] = row
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError("inactive price index changed during observation")
        return records
    finally:
        os.close(fd)


def _catalogue(catalogue, raw, ticker, end):
    path = _inside(catalogue, raw)
    body, held = _json(path)
    if (
        body.get("schema") != "top40-v9-primary-price-archive-catalogue-review-v1"
        or body.get("source_capture_only") is not True
        or body.get("historical_first_availability_established") is not False
    ):
        raise ValueError("inactive price catalogue is not an honest current primary capture")
    results = body.get("results", [])
    periods, pages = {}, []
    for label, kind in (("monthly", "klines_1h_monthly"), ("daily", "klines_1h_daily")):
        matches = [
            row for row in results if row.get("symbol") == ticker and row.get("kind") == label
        ]
        if len(matches) != 1 or matches[0].get("complete") is not True:
            raise ValueError("inactive funding requires complete unique price catalogues")
        result = matches[0]
        prefix = f"data/futures/um/{label}/klines/{ticker}/1h/"
        if result.get("prefix") != prefix or not result.get("pages"):
            raise ValueError("inactive price catalogue prefix or pages are missing")
        keys, continuation = [], None
        for number, page in enumerate(result["pages"]):
            captured = utc(page["captured_at"])
            if captured < end or captured > pd.Timestamp.now(tz="UTC"):
                raise ValueError("inactive price catalogue does not observe the full frozen window")
            page_path = _inside(page["path"], raw)
            data, actual = life_identity.artifact(page_path)
            if actual["sha256"] != page.get("sha256") or actual["bytes"] != page.get("bytes"):
                raise ValueError("inactive price catalogue bytes changed")
            url = urlsplit(page.get("url", ""))
            query = parse_qs(url.query)
            if (
                url.scheme != "https"
                or url.hostname != "s3-ap-northeast-1.amazonaws.com"
                or url.path != "/data.binance.vision"
                or query.get("prefix") != [prefix]
                or query.get("list-type") != ["2"]
                or query.get("max-keys") != ["1000"]
                or query.get("continuation-token")
                != (None if continuation is None else [continuation])
            ):
                raise ValueError("inactive price catalogue is not the declared primary S3 query")
            tree = ElementTree.fromstring(data)
            fields = {}
            for element in tree:
                local = element.tag.rsplit("}", 1)[-1]
                if local != "Contents":
                    fields[local] = element.text
            if fields.get("Prefix") != prefix:
                raise ValueError("inactive price catalogue response has another prefix")
            page_keys = [
                element.text for element in tree.iter() if element.tag.rsplit("}", 1)[-1] == "Key"
            ]
            if any(not isinstance(key, str) or not key.startswith(prefix) for key in page_keys):
                raise ValueError("inactive price catalogue contains a foreign key")
            keys.extend(page_keys)
            truncated = fields.get("IsTruncated")
            if number + 1 < len(result["pages"]):
                continuation = fields.get("NextContinuationToken")
                if truncated != "true" or not continuation:
                    raise ValueError("inactive price catalogue has an incomplete page chain")
            elif truncated != "false":
                raise ValueError("inactive price catalogue is truncated")
            pages.append(actual)
        if len(keys) != len(set(keys)):
            raise ValueError("inactive price catalogue repeats source keys")
        zips = {key for key in keys if key.endswith(".zip")}
        sums = {key.removesuffix(".CHECKSUM") for key in keys if key.endswith(".CHECKSUM")}
        if zips != sums or len(zips) != result.get("zip_count"):
            raise ValueError("inactive price catalogue has unverified or orphan archives")
        selected = []
        for key in sorted(zips):
            filename = key.removeprefix(prefix)
            period = filename.removeprefix(ticker + "-1h-").removesuffix(".zip")
            archive = ArchiveKey(kind, ticker, period)
            if archive.filename != filename:
                raise ValueError("inactive price catalogue has a different archive identity")
            selected.append(period)
        periods[kind] = sorted(selected)
    return periods, {"catalogue": held, "pages": pages}


def _observations(raw, ticker, catalogue, closed, end):
    periods, catalogues = _catalogue(catalogue, raw, ticker, end)
    monthly = [period for period in periods["klines_1h_monthly"] if utc(period + "-01") < end]
    daily = [day for day in periods["klines_1h_daily"] if day[:7] not in monthly and utc(day) < end]
    expected = [ArchiveKey("klines_1h_monthly", ticker, period) for period in monthly]
    expected += [ArchiveKey("klines_1h_daily", ticker, day) for day in daily]
    if not expected:
        raise ValueError("inactive domain needs actual historical price observations")
    store = ArchiveStore(raw)
    index_records = {}
    extra = []
    for kind in ("klines_1h_monthly", "klines_1h_daily"):
        records = {}
        index = store.index_path(kind)
        if index.exists():
            records = _target_index(index, raw, ticker)
        for key, record in records.items():
            tag, symbol, period = key.split("/")
            if (
                symbol != ticker
                or utc(period + "-01" if tag.endswith("monthly") else period) >= end
            ):
                continue
            if record.get("status") != "ok":
                raise ValueError("inactive price source has an unresolved raw record")
            archive = ArchiveKey(tag, symbol, period)
            if period not in periods[tag]:
                raise ValueError("inactive raw price key is absent from the complete catalogue")
            index_records[key] = record
            if archive not in expected:
                extra.append(archive)
        directory = raw / kind / ticker
        if directory.exists():
            for path in directory.iterdir():
                if path.suffix != ".zip":
                    continue
                period = path.name.removeprefix(ticker + "-1h-").removesuffix(".zip")
                archive = ArchiveKey(kind, ticker, period)
                if (
                    utc(period + "-01" if kind.endswith("monthly") else period) < end
                    and str(archive) not in index_records
                ):
                    raise ValueError("inactive price source has an unindexed archive")
    frames, checked = [], []
    for key in [*expected, *extra]:
        record = index_records.get(str(key))
        if record is None:
            raise ValueError("inactive price catalogue coverage is not fully acquired")
        data, held = life_identity.artifact(store.path(key))
        checksum, checksum_held = life_identity.artifact(store.checksum_path(key))
        expected_sha = _parse_checksum(checksum.decode(), key.filename)
        if (
            held["sha256"] != record.get("sha256")
            or held["bytes"] != record.get("bytes")
            or expected_sha != held["sha256"]
        ):
            raise ValueError("inactive price source checksum or accepted index changed")
        source = "monthly" if key.kind.endswith("monthly") else "daily"
        frame = read_kline_zip(io.BytesIO(data), ticker, source=source)
        start = utc(key.period + "-01" if source == "monthly" else key.period)
        stop = start + (pd.offsets.MonthBegin(1) if source == "monthly" else pd.Timedelta(days=1))
        if not (
            (frame.open_time >= start)
            & (frame.open_time < stop)
            & (frame.open_time == frame.open_time.dt.floor("h"))
        ).all():
            raise ValueError("inactive price observation has a wrong period or hour")
        within = frame[frame.open_time < end]
        post = within[within.open_time >= closed]
        if ((post.volume > 0) | (post.quote_volume > 0) | (post.trades > 0)).any():
            raise ValueError(
                "inactive domain has positive trade/quote/volume evidence after closure"
            )
        if key in expected:
            frames.append(within)
        checked.append(
            dict(
                key=str(key),
                artifact=held,
                checksum=checksum_held,
                rows=len(within),
                nonduplicate=key in expected,
            )
        )
    prices = pd.concat(frames, ignore_index=True).sort_values("open_time").reset_index(drop=True)
    if prices.open_time.duplicated().any():
        raise ValueError("inactive price projection duplicates an hour")
    positive = (prices.volume > 0) | (prices.quote_volume > 0) | (prices.trades > 0)
    last = prices.loc[positive, "open_time"].max()
    if pd.isna(last) or last + pd.Timedelta(hours=1) != closed:
        raise ValueError("inactive domain closure does not match its last actual positive hour")
    return dict(
        catalogues=catalogues,
        index_records=index_records,
        prices=checked,
        monthly_archives=len(monthly),
        daily_archives=len(daily),
        nonduplicate_rows=len(prices),
        first=prices.open_time.min().isoformat(),
        last=prices.open_time.max().isoformat(),
        last_positive=last.isoformat(),
        last_positive_end=closed.isoformat(),
        post_closure_positive_rows=0,
    )


def _absences(frames, tickers):
    result = {}
    for name in ("bars_1h", "contracts"):
        names = set(str(value) for value in frames[name]["symbol"])
        # Normalization is only a rejection test. Even a wrong valid life alias means the
        # ticker is populated and cannot receive an inactive-reference exemption.
        present = {lifecycle.life_ticker(name) for name in names}
        if present & tickers:
            raise ValueError("inactive funding domain now has canonical bars or a classified life")
        result[name] = sorted(tickers)
    return result


def _primary_inventory(raw, tickers):
    """Bind every retained relevant primary body, including index and spot references."""
    from .acquire.notices import article_text

    terms = []
    for ticker in sorted(tickers):
        base = ticker[:-4]
        terms.extend((re.escape(ticker), re.escape(base) + r"\s*/\s*USDT", re.escape(base)))
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(terms) + r")(?!\w)")
    inventory, inspected = [], 0
    for directory in (raw / "notices", raw / "contract_identity"):
        if not directory.exists():
            continue
        for path in directory.rglob("*"):
            if path.is_symlink():
                raise ValueError("inactive primary reference inventory traverses a symlink")
            if not path.is_file() or path.suffix not in (".json", ".html"):
                continue
            inspected += 1
            if inspected > 10000:
                raise ValueError("inactive primary reference inventory exceeds its bound")
            data, held = life_identity.artifact(_inside(path, raw))
            if path.suffix == ".html":
                text = life_identity._plain(data.decode("utf-8"))
                relevance = pattern.search(text)
                if relevance is None:
                    continue
                capture_path = path.with_suffix(".capture.json")
                if not capture_path.exists():
                    raise ValueError("inactive domain has relevant HTML without capture provenance")
                capture, capture_held = _json(capture_path)
                if (
                    capture.get("schema") != life_identity.CAPTURE_SCHEMA
                    or capture.get("kind") != "html"
                    or capture.get("artifact") != held
                ):
                    raise ValueError("inactive domain has relevant HTML with mismatched capture")
                life_identity.source_projection(
                    dict(artifact=held, capture=capture_held, quotes=[relevance.group(0)])
                )
                kind = "captured_primary_html"
            else:
                payload = json.loads(data)
                source = payload.get("data", payload) if isinstance(payload, dict) else None
                if not isinstance(source, dict) or not isinstance(source.get("code"), str):
                    continue
                title = str(source.get("title", ""))
                if not source.get("body"):
                    if pattern.search(title):
                        raise ValueError("inactive domain has an incomplete relevant primary body")
                    continue
                text = title + " " + article_text(source)
                kind = "retained_primary_cms"
            if pattern.search(text):
                item = dict(artifact=held, kind=kind)
                if path.suffix == ".html":
                    item["capture"] = capture_held
                inventory.append(item)
    return sorted(inventory, key=lambda row: row["artifact"]["path"])


def prepare_review(*, raw_root, frames, metadata_paths, catalogue, entries, start, end):
    """Recompute a draft's facts from primary bytes. This never supplies its own approval."""
    raw = Path(os.path.abspath(raw_root))
    if raw.resolve() != raw:
        raise ValueError("inactive funding raw root traverses a symlink")
    lo, hi = utc(start), utc(end)
    context = _context_start(lo)
    if lo != lo.floor("h") or hi != hi.floor("h") or hi <= lo:
        raise ValueError("inactive funding scope needs a fixed whole-hour window")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError("inactive funding review needs bounded explicit entries")
    tickers = {entry["ticker"] for entry in entries}
    if len(tickers) != len(entries):
        raise ValueError("inactive funding review repeats a ticker")
    for ticker in tickers:
        validate_contract_symbol(ticker)
    absent = _absences(frames, tickers)
    inventory = _primary_inventory(raw, tickers)
    metadata = []
    if not metadata_paths:
        raise ValueError("inactive funding review requires every observed metadata input")
    for path in metadata_paths:
        path = _inside(path, raw)
        data, held = life_identity.artifact(path)
        body = json.loads(data)
        if not isinstance(body.get("symbols"), list):
            raise ValueError("inactive funding metadata is malformed")
        if any(row.get("symbol") in tickers for row in body["symbols"]):
            raise ValueError("inactive funding has observed metadata; reconcile its actual life")
        if not isinstance(body.get("serverTime"), int) or isinstance(body["serverTime"], bool):
            raise ValueError("inactive funding metadata needs its actual source serverTime")
        metadata.append(
            dict(artifact=held, server_time=body.get("serverTime"), absent=sorted(tickers))
        )
    if not any(pd.Timestamp(row["server_time"], unit="ms", tz="UTC") >= hi for row in metadata):
        raise ValueError("inactive funding lacks an observed metadata snapshot through its end")
    checked = []
    for entry in entries:
        ticker = entry["ticker"]
        closed = utc(entry["closed_at"])
        if closed != closed.floor("h") or closed > context or entry.get("relaunches") != []:
            raise ValueError(
                "inactive funding requires a pre-context final closure without relaunch"
            )
        for source in [entry["closure"], *entry.get("references", [])]:
            for kind in ("artifact", "capture"):
                _inside(source[kind]["path"], raw)
        closure = life_identity.source_projection(entry["closure"])
        text = " ".join(closure["quotes"])
        spellings = (
            r"(?<!\w)(?:" + re.escape(ticker) + "|" + re.escape(ticker[:-4]) + r"\s*/\s*USDT)(?!\w)"
        )
        if (
            not re.search(spellings, text)
            or not re.search(r"perpetual|futures", text, re.I)
            or not re.search(r"settle|settlement|delist|clos", text, re.I)
            or closed not in [stamp for _, stamp in _stamps(text, 0, len(text))]
        ):
            raise ValueError("inactive closure lacks its exact primary perpetual settlement quote")
        references = [
            life_identity.source_projection(source) for source in entry.get("references", [])
        ]
        notes = entry.get("reference_notes", "")
        if not isinstance(notes, str) or len(notes) > 8192 or (references and not notes.strip()):
            raise ValueError("inactive funding reference evidence needs its bounded interpretation")
        observations = _observations(raw, ticker, catalogue, closed, hi)
        checked.append(
            dict(
                ticker=ticker,
                closed_at=closed.isoformat(),
                closure=closure,
                references=references,
                reference_notes=notes,
                relaunches=[],
                observations=observations,
            )
        )
    return dict(
        schema=SCHEMA,
        classification="reconstructed_historical",
        fresh_holdout_eligible=False,
        reference_only=True,
        context=dict(
            implementation=life_identity.implementation_identity(),
            policy=policy_sha256(),
            raw_root=str(raw),
            start=lo.isoformat(),
            funding_context_start=context.isoformat(),
            end=hi.isoformat(),
            metadata=metadata,
            canonical_absences=absent,
            relevant_primary_inventory=inventory,
        ),
        catalogue=life_identity.artifact(_inside(catalogue, raw))[1],
        entries=checked,
    )


class InactiveFundingDomains:
    def __init__(self, body, review, approval, approval_held):
        self.body, self.review, self.approval, self.approval_held = (
            body,
            review,
            approval,
            approval_held,
        )
        self.lo = utc(body["context"]["funding_context_start"])
        self.hi = utc(body["context"]["end"])
        self.tickers = frozenset(entry["ticker"] for entry in body["entries"])

    def contains(self, ticker, times):
        if ticker not in self.tickers:
            return False
        if not ((times >= self.lo) & (times < self.hi)).all():
            raise ValueError("inactive reference authority ends at its exact frozen funding window")
        return True

    def marker(self):
        return dict(
            schema=RECEIPT_SCHEMA,
            classification="reconstructed_historical",
            fresh_holdout_eligible=False,
            reference_only=True,
            authority="frozen_generation_only",
            review_sha256=self.review["sha256"],
            approval_sha256=self.approval_held["sha256"],
            context_sha256=digest(self.body["context"]),
        )

    def receipt(self):
        return dict(
            schema=RECEIPT_SCHEMA,
            review=self.review,
            approval=self.approval_held,
            marker=self.marker(),
        )


def load_domains(review_path, approval_path, *, raw_root, frames, metadata_paths, start, end):
    if review_path is None and approval_path is None:
        return None
    if review_path is None or approval_path is None:
        raise ValueError("inactive funding review and independent approval are both required")
    body, held = _json(review_path)
    approval, approval_held = _json(approval_path)
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        raise ValueError("inactive funding review is malformed")
    expected = prepare_review(
        raw_root=raw_root,
        frames=frames,
        metadata_paths=metadata_paths,
        catalogue=body["catalogue"]["path"],
        entries=body["entries"],
        start=start,
        end=end,
    )
    if body != expected:
        raise ValueError("inactive funding proof/source/window/observations changed")
    if (
        approval.get("schema") != APPROVAL_SCHEMA
        or approval.get("decision") != "approved"
        or approval.get("independent") is not True
        or not isinstance(approval.get("reviewer"), str)
        or not approval["reviewer"]
        or approval.get("unresolved_findings") != []
        or approval.get("review_sha256") != held["sha256"]
        or approval.get("context_sha256") != digest(body["context"])
        or approval.get("sources_sha256") != digest(body["entries"])
    ):
        raise ValueError("inactive funding independent approval is missing, stale or unresolved")
    return InactiveFundingDomains(body, held, approval, approval_held)


def input_paths(review_path, approval_path):
    paths = [Path(path) for path in (review_path, approval_path) if path]
    return paths


def generation_marker(directory, frames, *, start, end):
    path = Path(directory) / RECEIPT_NAME
    report_path = Path(directory) / "funding_report.json"
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    scope = report.get("life_scope") or {}
    inputs = scope.get("inputs") or {}
    declared = bool(
        inputs.get("inactive_funding_review") or inputs.get("inactive_funding_approval")
    )
    used = any(
        row.get("reason") == "reviewed_inactive_domain"
        for row in scope.get("excluded_raw_rows", [])
    )
    if not path.exists():
        if used or declared:
            raise ValueError("inactive funding canonical receipt was omitted")
        return None
    receipt, receipt_held = _json(path)
    if receipt.get("schema") != RECEIPT_SCHEMA:
        raise ValueError("inactive funding canonical receipt is malformed")
    if (
        inputs.get("inactive_funding_review") != receipt.get("review")
        or inputs.get("inactive_funding_approval") != receipt.get("approval")
        or report.get("window") != {"start": utc(start).isoformat(), "end": utc(end).isoformat()}
        or report.get("outputs", {}).get(RECEIPT_NAME, {}).get("sha256") != receipt_held["sha256"]
    ):
        raise ValueError("inactive funding receipt differs from the producing funding run")
    body, review_held = _json(receipt["review"]["path"])
    if review_held != receipt["review"]:
        raise ValueError("inactive funding canonical review bytes changed")
    lifecycle_path = Path(directory) / "lifecycle_report.json"
    lifecycle_report = json.loads(lifecycle_path.read_text())
    if lifecycle_report.get("status") != 0:
        raise ValueError("inactive funding needs the current successful lifecycle source inputs")
    metadata = [row["path"] for row in lifecycle_report["inputs"]["exchange_info"]]
    domain = load_domains(
        receipt["review"]["path"],
        receipt["approval"]["path"],
        raw_root=body["context"]["raw_root"],
        frames=frames,
        metadata_paths=metadata,
        start=start,
        end=end,
    )
    if domain.receipt() != receipt:
        raise ValueError("inactive funding canonical approval or marker changed")
    return domain.marker()


def require_fresh_eligible(store):
    manifest = store.manifest
    marker = manifest.get("sources", {}).get(MARKER_KEY, manifest.get(MARKER_KEY))
    if marker is not None:
        raise ValueError("reconstructed inactive funding references cannot qualify fresh holdout")
