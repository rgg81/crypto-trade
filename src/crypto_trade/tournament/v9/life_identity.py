"""Organizer-only source reviews for instrument lives lacking historical exchangeInfo.

These are explicit reconstructed publisher projections, never synthetic exchangeInfo records.
Approval covers identity/time/traded-observation keys, not price values or strategy returns.
The complete build chain independently binds every stage's actual source bytes.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import stat
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd

from .artifacts import atomic_json, digest
from .classification import ONBOARD_TIME_DISCREPANCY_KIND
from .policy import policy_sha256


def implementation_identity():
    from .verification import implementation_identity as current

    return current()


SCHEMA = "top40-v9-contract-life-identity-review-v1"
APPROVAL_SCHEMA = "top40-v9-contract-life-identity-approval-v1"
RECEIPT_SCHEMA = "top40-v9-contract-life-identity-receipt-v1"
CAPTURE_SCHEMA = "top40-v9-primary-identity-source-capture-v1"
CANONICAL_NAME = "contract_life_identity.json"
MARKER_KEY = "contract_identity_classification"
CLASSIFICATION = "reconstructed_historical"
SCOPE = "settlement_clipped_identity_observation_keys_without_prices"
MAX_FILE_BYTES = 8 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")


def _time(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("identity source time must be an aware instant")
    return stamp.tz_convert("UTC").as_unit("us")


def _iso(value):
    return None if value is None or pd.isna(value) else _time(value).isoformat()


def artifact(path):
    """A bounded immutable read snapshot of an independent own-copy regular file."""
    path = Path(os.path.abspath(path))
    from .kit_build import REPO_ROOT

    if not (path.is_relative_to(REPO_ROOT) or path.is_relative_to(Path(tempfile.gettempdir()))):
        raise ValueError("identity evidence requires an own-V9 or temporary independent copy")
    if path.resolve() != path:
        raise ValueError("identity evidence must not traverse a symlink")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or before.st_size > MAX_FILE_BYTES
        ):
            raise ValueError("identity evidence must be a bounded independent regular own copy")
        with os.fdopen(fd, "rb", closefd=False) as reader:
            raw = reader.read(MAX_FILE_BYTES + 1)
        after = os.fstat(fd)

        def identity(value):
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

        if identity(before) != identity(after) or len(raw) != before.st_size:
            raise ValueError("identity evidence changed while read")
    finally:
        os.close(fd)
    return raw, dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))


def _json(path):
    raw, held = artifact(path)
    return json.loads(raw), held


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain(value):
    parser = _Text()
    parser.feed(value)
    return " ".join(html.unescape(" ".join(parser.parts)).split())


def source_projection(source):
    """Verify exact captured publisher bytes and exact bounded quote substrings."""
    if not isinstance(source, dict) or not all(
        isinstance(source.get(k), dict) for k in ("artifact", "capture")
    ):
        raise ValueError("identity source requires explicit artifact and capture bindings")
    raw, held = artifact(source["artifact"]["path"])
    if held != source["artifact"]:
        raise ValueError("primary identity source bytes changed")
    capture, capture_held = _json(source["capture"]["path"])
    if capture_held != source["capture"]:
        raise ValueError("primary identity capture receipt changed")
    url = urlsplit(capture.get("url", ""))
    if (
        capture.get("schema") != CAPTURE_SCHEMA
        or url.scheme != "https"
        or url.hostname not in ("www.binance.com", "www.binance.bh")
        or re.match(r"/[a-z]{2}(?:-[A-Za-z]{2})?/(?:support/announcement|research/)", url.path)
        is None
        or capture.get("artifact") != held
        or capture.get("original_body_visibility") != "unknown"
        or capture.get("version_available_at") != capture.get("captured_at")
        or capture.get("availability_precision") != "current_capture"
    ):
        raise ValueError("identity capture is not honest primary publisher provenance")
    if _time(capture["captured_at"]) > pd.Timestamp.now(tz="UTC"):
        raise ValueError("identity capture is in the future")
    if capture.get("kind") == "cms":
        from .acquire.notices import article_text

        payload = json.loads(raw)
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("code") != capture.get("cms_code"):
            raise ValueError("identity source has a different CMS article code")
        text = " ".join(article_text(data).split())
        publisher_times = {
            key: _iso(pd.Timestamp(data[key], unit="ms", tz="UTC"))
            for key in ("publishDate", "releaseDate")
            if isinstance(data.get(key), int) and not isinstance(data[key], bool)
        }
    elif capture.get("kind") == "html":
        text = _plain(raw.decode("utf-8"))
        match = re.search(r"Published on (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
        publisher_times = (
            {}
            if match is None
            else {"displayed_utc_minute": _iso(pd.Timestamp(match[1], tz="UTC"))}
        )
    else:
        raise ValueError("unknown primary identity source encoding")
    quotes = source.get("quotes")
    if (
        not isinstance(quotes, list)
        or not 1 <= len(quotes) <= 12
        or any(not isinstance(q, str) or not 1 <= len(q) <= 4096 or q not in text for q in quotes)
    ):
        raise ValueError("identity quoted projection does not occur in captured source")
    return dict(
        artifact=held,
        capture=capture_held,
        quotes=quotes,
        publisher_times=publisher_times,
        captured_at=capture["captured_at"],
        version_available_at=capture["version_available_at"],
        original_body_visibility="unknown",
        availability_precision="current_capture",
        projection_method="existing_cms_plain_text_or_visible_html_whitespace",
    )


def observation_bindings(bars, settlements, names, *, canonical=False):
    """Stable facts across raw/clipped/life-renamed phases; aliases are checked first."""
    from .lifecycle import life_ticker, lives_of, plain_settlements

    plain = plain_settlements(settlements)
    wanted = set(names)
    lives = {life.name: life for group in lives_of(plain).values() for life in group}
    for name in wanted:
        if name not in lives:
            # A first, never-relisted instrument is also an independently reviewable life.
            ticker = life_ticker(name)
            if name != ticker:
                raise ValueError("review names a nonexistent contract life")
            from .lifecycle import Life

            ended = [start for start, _ in plain.get(ticker, ())]
            lives[name] = Life(ticker, name, None, None, ended[-1] if ended else None)
    tickers = {lives[name].ticker for name in wanted}
    held = bars[bars.symbol.map(lambda value: life_ticker(str(value))).isin(tickers)].copy()
    raw_names = held.symbol.astype("str").copy()
    held["symbol"] = held.symbol.map(lambda value: life_ticker(str(value))).astype("str")
    by_ticker = lives_of(plain)
    keep = []
    for original, ticker, stamp in zip(raw_names, held.symbol, held.open_time, strict=True):
        assigned = ticker
        for life in by_ticker.get(ticker, ()):
            if life.start is None or stamp >= life.start:
                assigned = life.name
        if (canonical and original != assigned) or (original != ticker and original != assigned):
            raise ValueError("identity observation uses the wrong valid life alias")
        keep.append(
            not any(
                stamp >= start and (stop is None or stamp < stop)
                for start, stop in plain.get(ticker, ())
            )
        )
    held = held.loc[keep]
    results = {}
    for name in sorted(wanted):
        life = lives[name]
        rows = held[held.symbol == life.ticker]
        if life.start is not None:
            rows = rows[rows.open_time >= life.start]
        if life.end is not None:
            rows = rows[rows.open_time < life.end]
        if life.settled_at is not None:
            rows = rows[rows.open_time < life.settled_at]
        rows = rows.sort_values("open_time")
        if rows.empty:
            raise ValueError("reviewed life has no effective actual observations")
        positive = rows.loc[rows.volume > 0, "open_time"]
        if positive.empty:
            raise ValueError("reviewed life has no actual positive-volume observation")
        prior = None
        for before in lives_of(plain).get(life.ticker, ()):
            if before.name == name:
                break
            prior = before.settled_at
        keys = [[_iso(row.open_time), bool(row.volume > 0)] for row in rows.itertuples()]
        results[name] = dict(
            ticker=life.ticker,
            life=name,
            start=_iso(life.start),
            next_resumption=_iso(life.end),
            prior_settlement=_iso(prior),
            settlement_at=_iso(life.settled_at),
            first_bar=_iso(rows.open_time.min()),
            first_positive_bar=_iso(positive.min()),
            last_positive_bar=_iso(positive.max()),
            rows=len(rows),
            positive_rows=len(positive),
            observation_sha256=digest(keys),
        )
    return results


def context(bars, settlements, metadata_paths, names, *, canonical=False):
    from .lifecycle import plain_settlements, settlements_json

    return dict(
        implementation=implementation_identity(),
        policy=policy_sha256(),
        scope=SCOPE,
        settlement_mapping_sha256=digest(settlements_json(plain_settlements(settlements))),
        exchange_info=[
            {key: value for key, value in artifact(path)[1].items() if key != "path"}
            for path in metadata_paths
        ],
        lives=observation_bindings(bars, settlements, names, canonical=canonical),
    )


class IdentityReviews:
    def __init__(self, body, held, approval, approval_held, sources):
        self.body, self.held = body, held
        self.approval, self.approval_held = approval, approval_held
        self.sources, self.used = sources, set()

    def has(self, name):
        return any(row["binding"]["life"] == name for row in self.body["entries"])

    def resolve(self, ticker, life, *, metadata_time=False):
        entry = next(
            (row for row in self.body["entries"] if row["binding"]["life"] == life.name), None
        )
        if entry is None or entry["binding"]["ticker"] != ticker:
            raise ValueError(f"no approved primary identity review for {life.name}")
        if (entry["facts"]["evidence_kind"] == ONBOARD_TIME_DISCREPANCY_KIND) != metadata_time:
            raise ValueError("identity evidence kind cannot replace a metadata classification")
        self.used.add(life.name)
        return entry

    def receipt(self):
        names = {row["binding"]["life"] for row in self.body["entries"]}
        if self.used != names:
            raise ValueError(
                "identity review attempts to override suitable metadata or names unused lives"
            )
        return dict(
            schema=RECEIPT_SCHEMA,
            classification=CLASSIFICATION,
            fresh_holdout_eligible=False,
            review=self.held,
            approval=self.approval_held,
            context=self.body["context"],
            entries=self.body["entries"],
            sources=self.sources,
        )


def load_reviews(path, approval_path, *, bars, settlements, metadata_paths, canonical=False):
    if path is None and approval_path is None:
        return None
    if path is None or approval_path is None:
        raise ValueError("identity review and independent approval are both required")
    body, held = _json(path)
    approval, approval_held = _json(approval_path)
    if not isinstance(body, dict) or not isinstance(approval, dict):
        raise ValueError("identity review and approval must be objects")
    entries = body.get("entries")
    if (
        body.get("schema") != SCHEMA
        or body.get("classification") != CLASSIFICATION
        or body.get("fresh_holdout_eligible") is not False
        or not isinstance(entries, list)
        or not 1 <= len(entries) <= 256
    ):
        raise ValueError("identity review is not an honest bounded reconstruction")
    names = [row["binding"]["life"] for row in entries]
    if len(set(names)) != len(names):
        raise ValueError("duplicate identity review versions")
    expected = context(bars, settlements, metadata_paths, names, canonical=canonical)
    if body.get("context") != expected:
        raise ValueError(
            "identity review implementation/policy/life/observation/metadata binding is stale"
        )
    sources = []
    metadata_indexes = None
    source_root = Path(os.path.abspath(body["source_root"]))
    if source_root.resolve() != source_root:
        raise ValueError("identity source root traverses a symlink")
    from .kit_build import REPO_ROOT

    if not (
        source_root.is_relative_to(REPO_ROOT / "data/top40v9/raw")
        or source_root.is_relative_to(REPO_ROOT / "data/top40v10/raw")
        or source_root.is_relative_to(Path(tempfile.gettempdir()))
    ):
        raise ValueError("primary identity copies require an own edition raw root")
    for row in entries:
        binding, facts = row["binding"], row["facts"]
        if binding != expected["lives"][binding["life"]]:
            raise ValueError("identity review life facts changed")
        if (
            facts.get("underlying_kind") != "native_crypto_token"
            or not isinstance(facts.get("underlying_name"), str)
            or not facts["underlying_name"]
            or facts.get("contract_kind") != "usdt_perpetual"
            or facts.get("settlement_asset") != "USDT"
            or facts.get("original_body_visibility") != "unknown"
            or facts.get("publisher_publication_precision")
            not in ("day", "minute", "second", "millisecond")
            or facts.get("publisher_launch_precision") not in ("minute", "second", "unknown")
        ):
            raise ValueError(
                "review does not establish exact native crypto USDT perpetual identity"
            )
        publication = _time(facts["publisher_publication_at"])
        if facts.get("evidence_kind") in ("official_launch", ONBOARD_TIME_DISCREPANCY_KIND):
            launch = _time(facts["publisher_launch_at"])
            if (
                facts["publisher_launch_precision"] == "unknown"
                or facts.get("preexisting_by") is not None
            ):
                raise ValueError("official launch must preserve its exact distinct publisher time")
            launch_bound = binding[
                "first_positive_bar"
                if facts["evidence_kind"] == ONBOARD_TIME_DISCREPANCY_KIND
                else "first_bar"
            ]
            if (
                launch.floor("h") > _time(launch_bound).floor("h")
                or publication > launch
                or (
                    binding["prior_settlement"] is not None
                    and launch <= _time(binding["prior_settlement"])
                )
                or (
                    binding["settlement_at"] is not None
                    and launch >= _time(binding["settlement_at"])
                )
            ):
                raise ValueError(
                    "publisher launch/publication does not identify this observed life"
                )
            if facts["evidence_kind"] == ONBOARD_TIME_DISCREPANCY_KIND:
                from .classification import (
                    ContractLife,
                    _metadata_onboard_discrepancy,
                    exchange_index,
                )
                from .lifecycle import classification_lives

                if launch.floor("h") != _time(binding["first_positive_bar"]).floor("h"):
                    raise ValueError("reviewed launch must match the actual first-positive hour")
                if metadata_indexes is None:
                    metadata_indexes = []
                    for number, metadata_path in enumerate(metadata_paths):
                        payload, metadata_held = _json(metadata_path)
                        if {
                            key: value for key, value in metadata_held.items() if key != "path"
                        } != expected["exchange_info"][number]:
                            raise ValueError("identity metadata changed during review loading")
                        metadata_indexes.append(exchange_index(payload))
                ticker = binding["ticker"]
                versions = [
                    (number, index[ticker])
                    for number, index in enumerate(metadata_indexes)
                    if ticker in index
                ]
                life = next(
                    (
                        life
                        for life in classification_lives(settlements).get(
                            ticker, (ContractLife(ticker),)
                        )
                        if life.name == binding["life"]
                    ),
                    None,
                )
                if life is None:
                    raise ValueError("onboard-time review names an unreconciled life")
                _source, _info, _verdict, onboard, evidence = _metadata_onboard_discrepancy(
                    ticker,
                    versions,
                    life,
                    _time(binding["first_positive_bar"]),
                    _time(binding["last_positive_bar"]),
                )
                if (
                    facts.get("metadata_onboard_at") != _iso(onboard)
                    or facts.get("metadata_versions") != evidence
                ):
                    raise ValueError("review must retain every original metadata time and verdict")
        elif facts.get("evidence_kind") == "preexisting_before_window":
            launch = None
            bound = _time(facts["preexisting_by"])
            if (
                facts.get("publisher_launch_at") is not None
                or facts["publisher_launch_precision"] != "unknown"
                or publication > bound
                or bound > _time(binding["first_bar"])
                or (
                    binding["prior_settlement"] is not None
                    and bound <= _time(binding["prior_settlement"])
                )
            ):
                raise ValueError(
                    "preexisting identity requires a distinct proven pre-observation bound"
                )
        else:
            raise ValueError("identity evidence kind is not explicitly supported")
        projections = row.get("sources")
        if not isinstance(projections, list) or not 1 <= len(projections) <= 8:
            raise ValueError("identity requires primary quoted source projections")
        if any(
            not Path(source[key]["path"]).is_relative_to(source_root)
            for source in projections
            for key in ("artifact", "capture")
        ):
            raise ValueError("identity source or capture escapes its own raw root")
        checked = [source_projection(source) for source in projections]
        quoted = " ".join(q for source in checked for q in source["quotes"])
        from .acquire.notices import _stamps

        base = binding["ticker"][:-4]
        explicit_contract = any(
            re.search("perpetual", " ".join(source["quotes"]), re.I)
            and "USDT" in " ".join(source["quotes"])
            and (
                binding["ticker"] in " ".join(source["quotes"])
                or re.search(r"(?<!\w)" + re.escape(base) + r"(?!\w)", " ".join(source["quotes"]))
            )
            for source in checked
        )
        if (
            not explicit_contract
            or facts["underlying_name"] not in quoted
            or not re.search(r"perpetual", quoted, re.I)
            or "USDT" not in quoted
            or (
                launch is not None
                and launch not in [stamp for _, stamp in _stamps(quoted, 0, len(quoted))]
            )
        ):
            raise ValueError("quoted identity projection omits its exact ticker/asset/launch facts")
        if any(publication > _time(source["captured_at"]) for source in checked):
            raise ValueError("publisher publication is later than its observed capture")
        precision = facts["publisher_publication_precision"]
        unit = {"day": "D", "minute": "min", "second": "s", "millisecond": "ms"}[precision]
        if publication.floor(unit) not in [
            _time(value).floor(unit)
            for source in checked
            for value in source["publisher_times"].values()
        ]:
            raise ValueError("publisher publication time is not established by the captured source")
        if launch is None and bound not in (
            [publication] + [stamp for _, stamp in _stamps(quoted, 0, len(quoted))]
        ):
            raise ValueError("preexisting bound is not established by its publisher projection")
        sources.extend(checked)
    unique = {digest(source): source for source in sources}
    sources = [unique[key] for key in sorted(unique)]
    if (
        approval.get("schema") != APPROVAL_SCHEMA
        or approval.get("decision") != "approved"
        or approval.get("review_sha256") != held["sha256"]
        or approval.get("context_sha256") != digest(expected)
        or approval.get("sources_sha256") != digest(sources)
        or approval.get("unresolved_findings") != []
        or approval.get("independent") is not True
        or not isinstance(approval.get("reviewer"), str)
        or not approval["reviewer"]
    ):
        raise ValueError("independent identity approval is missing, stale or unresolved")
    return IdentityReviews(body, held, approval, approval_held, sources)


def capture_source(root, *, code=None, url=None, client=None):
    """Retain actual primary bytes and an honest current-version availability receipt."""
    from .acquire import notices
    from .kit_build import REPO_ROOT

    target = Path(os.path.abspath(root))
    if target.resolve() != target or not (
        target.is_relative_to(REPO_ROOT / "data/top40v9/raw")
        or target.is_relative_to(REPO_ROOT / "data/top40v10/raw")
        or target.is_relative_to(Path(tempfile.gettempdir()))
    ):
        raise ValueError("identity capture requires a real own raw or temporary root")
    if code is None:
        parsed = urlsplit(url or "")
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ("www.binance.com", "www.binance.bh")
            or not re.match(
                r"/[a-z]{2}(?:-[A-Za-z]{2})?/(?:support/announcement/detail/|research/)",
                parsed.path,
            )
        ):
            raise ValueError("identity capture URL must identify an official primary article")
        kind, endpoint, parameters = "html", url, {}
        name = hashlib.sha256(url.encode()).hexdigest()
    else:
        code = notices.check_code(code)
        kind, endpoint, parameters = "cms", notices.CMS_DETAIL, {"articleCode": code}
        url, name = notices.article_url(code), code
    own = client is None
    client = client or notices.make_client()
    try:
        with client.stream("GET", endpoint, params=parameters) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise ValueError("primary identity source exceeds byte bound")
                chunks.append(chunk)
            raw = b"".join(chunks)
        if kind == "cms":
            data = json.loads(raw).get("data")
            if not isinstance(data, dict) or data.get("code") != code:
                raise ValueError("primary CMS capture does not contain its requested article")
    finally:
        if own:
            client.close()
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = target / (name + ".json" if kind == "cms" else name + ".html")
    capture_path = path.with_suffix(".capture.json")
    if path.exists() or capture_path.exists():
        raise ValueError("identity captures require fresh artifact names; never replace evidence")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    _, held = artifact(path)
    now = dt.datetime.now(dt.UTC).isoformat()
    capture = dict(
        schema=CAPTURE_SCHEMA,
        kind=kind,
        url=url,
        cms_code=code,
        artifact=held,
        captured_at=now,
        version_available_at=now,
        availability_precision="current_capture",
        original_body_visibility="unknown",
    )
    atomic_json(capture_path, capture)
    capture_path.chmod(0o400)
    return dict(artifact=held, capture=artifact(capture_path)[1])


def generation_marker(directory, frames):
    path = Path(directory) / CANONICAL_NAME
    if not path.exists():
        report = Path(directory) / "lifecycle_report.json"
        if report.exists() and json.loads(report.read_bytes()).get("contract_identity"):
            raise ValueError("canonical build lost its required identity review receipt")
        return {}
    receipt, held = _json(path)
    from .lifecycle import read_settlements

    settlements = read_settlements(Path(directory) / "settlements.json")
    report = json.loads((Path(directory) / "lifecycle_report.json").read_bytes())
    metadata = [row["path"] for row in report["inputs"]["exchange_info"]]
    reviews = load_reviews(
        receipt["review"]["path"],
        receipt["approval"]["path"],
        bars=frames["bars_1h"],
        settlements=settlements,
        metadata_paths=metadata,
        canonical=True,
    )
    if reviews.held != receipt["review"] or reviews.approval_held != receipt["approval"]:
        raise ValueError("canonical identity review bytes changed")
    from .classification import contracts_frame
    from .lifecycle import classification_lives, life_ticker

    tickers = {row["binding"]["ticker"] for row in reviews.body["entries"]}
    local = frames["bars_1h"][
        frames["bars_1h"].symbol.map(lambda value: life_ticker(str(value))).isin(tickers)
    ].copy()
    local["symbol"] = local.symbol.map(lambda value: life_ticker(str(value))).astype("str")
    expected = contracts_frame(
        local,
        [_json(path)[0] for path in metadata],
        lives=classification_lives(settlements),
        identity_reviews=reviews,
    )
    names = {row["binding"]["life"] for row in reviews.body["entries"]}
    actual = frames["contracts"][frames["contracts"].symbol.isin(names)].reset_index(drop=True)
    selected = expected[expected.symbol.isin(names)].reset_index(drop=True)
    if not actual.equals(selected):
        raise ValueError(
            "canonical contract identity rows disagree with their approved source facts"
        )
    if reviews.receipt() != receipt:
        raise ValueError("canonical identity review receipt changed")
    return {
        MARKER_KEY: dict(
            classification=CLASSIFICATION,
            fresh_holdout_eligible=False,
            receipt_sha256=held["sha256"],
        )
    }


def input_paths(review_path, approval_path):
    """Every external input the real eleven-stage chain must hash independently."""
    if review_path is None and approval_path is None:
        return []
    if review_path is None or approval_path is None:
        raise ValueError("identity reviews require their independent approval")
    body, _ = _json(review_path)
    _json(approval_path)
    paths = [Path(review_path), Path(approval_path)]
    for row in body["entries"]:
        for source in row["sources"]:
            for key in ("artifact", "capture"):
                path = Path(source[key]["path"])
                artifact(path)
                paths.append(path)
    return list(dict.fromkeys(paths))


def plan_from_report(report_path):
    """Reconstruct a source-only planning context from a retained reconciliation report.

    This never changes canonical files or promotes a provisional report into build evidence.
    The subsequent real lifecycle stage recomputes all facts from its own actual inputs.
    """
    from .classification import (
        ContractLife,
        MetadataOnboardTimeConflictError,
        MissingLifeMetadataError,
        UnreviewedSymbolError,
        _life_metadata,
        _metadata_onboard_discrepancy,
        classify,
        exchange_index,
    )
    from .lifecycle import _sha256_file, classification_lives

    report, held = _json(report_path)
    reconciliation = report["reconciliation"]
    if any(reconciliation.get(key) for key in ("unmatched", "outside_pool", "no_notice")):
        raise ValueError("identity planning requires an entirely notice-matched reconciliation")
    spans = {}
    for row in reconciliation["matched"]:
        spans.setdefault(row["symbol"], []).append(
            (
                _time(row["settlement_at"]),
                None if row.get("resumed_at") is None else _time(row["resumed_at"]),
            )
        )
    if sum(map(len, spans.values())) != report["settlements"]["intervals"]:
        raise ValueError(
            "provisional reconciliation does not uniquely recover its settlement mapping"
        )
    metadata = [Path(item["path"]) for item in report["inputs"]["exchange_info"]]
    for path, expected in zip(metadata, report["inputs"]["exchange_info"], strict=True):
        if artifact(path)[1]["sha256"] != expected["sha256"]:
            raise ValueError("planning metadata changed since reconciliation")
    lives = classification_lives(spans)
    bars_path = Path(report["inputs"]["bars_1h"]["path"])
    if (
        bars_path.resolve() != bars_path
        or _sha256_file(bars_path) != report["inputs"]["bars_1h"]["sha256"]
    ):
        raise ValueError("planning actual bars changed since reconciliation")
    bars = pd.read_parquet(
        bars_path,
        columns=["symbol", "open_time", "volume"],
    )
    indexes = [exchange_index(_json(path)[0]) for path in metadata]
    names = []
    required_evidence = {}
    diagnostics = []
    unreviewable = []
    counts = dict(populated_lives=0, metadata=0, archive_review=0)
    for ticker, ticker_bars in bars.groupby("symbol", observed=True, sort=True):
        ticker = str(ticker)
        group = lives.get(ticker, (ContractLife(ticker),))
        versions = [(i, index[ticker]) for i, index in enumerate(indexes) if ticker in index]
        for life in group:
            rows = ticker_bars
            if life.start is not None:
                rows = rows[rows.open_time >= life.start]
            if life.end is not None:
                rows = rows[rows.open_time < life.end]
            if rows.empty:
                continue
            counts["populated_lives"] += 1
            positive = rows.loc[rows.volume > 0, "open_time"]
            diagnostic = dict(
                ticker=ticker,
                life=life.name,
                first_bar=_iso(rows.open_time.min()),
                first_positive_bar=None if positive.empty else _iso(positive.min()),
                last_positive_bar=None if positive.empty else _iso(positive.max()),
            )
            if positive.empty:
                diagnostic.update(category="no_positive_trading")
                unreviewable.append(diagnostic)
                continue
            if not versions:
                if len(group) == 1:
                    try:
                        classify(ticker, None)
                    except UnreviewedSymbolError:
                        pass
                    else:
                        counts["archive_review"] += 1
                        continue
                names.append(life.name)
                required_evidence[life.name] = "missing_identity"
                diagnostic.update(category="missing_identity")
                diagnostics.append(diagnostic)
                continue
            try:
                _life_metadata(
                    ticker,
                    versions,
                    life,
                    rows.open_time.min(),
                    positive.max(),
                )
            except MissingLifeMetadataError:
                names.append(life.name)
                required_evidence[life.name] = "missing_identity"
                diagnostic.update(category="missing_identity")
                diagnostics.append(diagnostic)
            except MetadataOnboardTimeConflictError as exc:
                try:
                    _source, _info, _verdict, onboard, evidence = _metadata_onboard_discrepancy(
                        ticker, versions, life, positive.min(), positive.max()
                    )
                except UnreviewedSymbolError as unsafe:
                    diagnostic.update(category="metadata_conflict", error=str(unsafe))
                    unreviewable.append(diagnostic)
                else:
                    names.append(life.name)
                    required_evidence[life.name] = ONBOARD_TIME_DISCREPANCY_KIND
                    diagnostic.update(
                        category=ONBOARD_TIME_DISCREPANCY_KIND,
                        error=str(exc),
                        metadata_onboard_at=_iso(onboard),
                        metadata_versions=evidence,
                    )
                    diagnostics.append(diagnostic)
            except UnreviewedSymbolError as exc:
                diagnostic.update(category="metadata_conflict", error=str(exc))
                unreviewable.append(diagnostic)
            else:
                counts["metadata"] += 1
    return dict(
        schema="top40-v9-contract-life-identity-plan-v1",
        planning_only=True,
        readiness_registered=False,
        reconciliation_report=held,
        context=context(bars, spans, metadata, names),
        required_lives=sorted(names),
        required_evidence=dict(sorted(required_evidence.items())),
        gate_diagnostics=diagnostics,
        unreviewable_gates=unreviewable,
        counts=counts,
    )
