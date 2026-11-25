"""Verified public-market import and qualification of the feeds V13 actually consumes.

Only the fixed public generation file allowlist crosses the edition boundary. Runtime uses
independent V13 files and a new manifest; original identities remain private provenance.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.simulation import load_market
from crypto_trade.tournament.v9.snapshot import _fsync, _seal
from crypto_trade.tournament.v9.store import (
    ARRAYS,
    CausalStore,
    canonical_json,
    read_manifest,
    sha256_file,
    verify_root,
)
from crypto_trade.tournament.v9.universe import (
    build_membership,
    exclusions_for,
    exclusions_known_at,
    incremental_equals_full,
)
from crypto_trade.tournament.v9.unobserved import (
    MARKER_KEY,
    intervals_from_manifest,
    pool_dependencies,
)

from .design import interval, validate_design
from .evidence import _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .runtime import ROOT, require_runtime


def _public_source(path, *, synthetic):
    path = Path(path).absolute()
    if path != path.resolve() or path.name != "manifest.json":
        raise ValueError("public import requires a real canonical generation manifest")
    allowed = (
        Path(tempfile.gettempdir()).resolve()
        if synthetic
        else ROOT.parent / "quant-portfolio-blind-top40-v12/data/top40v12/generations"
    )
    if not path.is_relative_to(allowed) or any(
        part in ("private", "state", "archive") for part in path.parts
    ):
        raise ValueError(
            "only the explicitly retained public-market generation is an import source"
        )
    manifest, identity = read_manifest(path.parent)
    if manifest["kind"] != "generation" or path.parent.name != identity:
        raise ValueError("a complete content-addressed public generation is required")
    return path, manifest, identity


def inventory_public_generation(path, *, synthetic=False):
    """Read manifest metadata only; neither returns nor feed arrays are opened."""
    path, manifest, identity = _public_source(path, synthetic=synthetic)
    return dict(
        schema="top40-v13-public-market-inventory-v1",
        source_manifest=str(path),
        source_identity=identity,
        coverage=dict(start=manifest["start"], end=manifest["end"]),
        hours=manifest["shape"][0],
        symbols=manifest["shape"][1],
        declared_bytes=sum(entry["bytes"] for entry in manifest["files"].values()),
        metadata_only=True,
        integrity_verified=False,
        runtime_authority=False,
    )


def import_public_generation(path, destination, *, design, synthetic=False):
    """Deep-verify and independently copy only canonical public feeds; never link old data."""
    require_runtime()
    design = validate_design(design)
    path, manifest, source_id = _public_source(path, synthetic=synthetic)
    destination = private_root(Path(destination) / "anchor", synthetic=synthetic).parent
    if not synthetic and not destination.is_relative_to(ROOT / "data/top40v13"):
        raise ValueError("actual market imports belong in the V13-owned data root")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    required = sum(entry["bytes"] for entry in manifest["files"].values())
    header = dict(manifest)
    header["policy_sha256"] = policy_sha256(engine_policy(design))
    header["sources"] = dict(
        **manifest["sources"],
        top40_v13_public_market_import=dict(
            source_manifest_sha256=source_id,
            independent_copy=True,
            classification="synthetic" if synthetic else "retrospective_screening",
            fresh_holdout_eligible=False,
        ),
    )
    body = canonical_json(header)
    identity = hashlib.sha256(body).hexdigest()
    target = destination / identity
    if target.exists() or (destination / ("imports/" + identity + "-ready.json")).exists():
        return _complete_public_import(destination, identity, source_id, header, recovered=True)
    if (destination / ("imports/" + identity + "-started.json")).exists():
        raise ValueError(
            "the original incomplete copy requires canonical recovery, not another copy or clock"
        )
    if shutil.disk_usage(destination).free < required * 1.2 + (512 << 20):
        raise ValueError(
            "insufficient measured space for one independent import and operating reserve"
        )
    verify_root(path.parent, expected_id=source_id)
    pending = Path(tempfile.mkdtemp(prefix=".public-import-", dir=destination))
    started = datetime.now(UTC).isoformat()
    admission = dict(
        schema="top40-v13-public-import-start-v1",
        source_identity=source_id,
        generation_identity=identity,
        started_at=started,
        pending=str(pending),
    )
    _write_once(destination, "imports/" + identity + "-started.json", admission)
    try:
        copied_files = {}
        for name, entry in sorted(manifest["files"].items()):
            source, copied = path.parent / name, pending / name
            copied.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source_stream, copied.open("xb") as output:
                info = os.fstat(source_stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("the allowlisted public source is not a regular feed file")
                shutil.copyfileobj(source_stream, output, length=1 << 20)
                output.flush()
                os.fsync(output.fileno())
            if (
                copied.stat().st_nlink != 1
                or copied.stat().st_ino == info.st_ino
                and copied.stat().st_dev == info.st_dev
                or sha256_file(copied) != entry["sha256"]
            ):
                raise ValueError("public data must be independent byte-verified V13 copies")
            copied_info = copied.stat()
            copied_files[name] = dict(
                source_device=info.st_dev,
                source_inode=info.st_ino,
                copied_device=copied_info.st_dev,
                copied_inode=copied_info.st_ino,
                initial_copied_links=copied_info.st_nlink,
            )
        (pending / "manifest.json").write_bytes(body)
        verify_root(pending, expected_id=identity)
        _seal(pending)
        _write_once(
            destination,
            "imports/" + identity + "-ready.json",
            dict(
                schema="top40-v13-public-import-ready-v1",
                source_manifest=str(path),
                source_identity=source_id,
                generation=str(target),
                generation_identity=identity,
                source_manifest_sha256=source_id,
                generation_manifest_sha256=identity,
                independent_files=True,
                copied_files=copied_files,
                copied_bytes=required,
                started_at=started,
                copied_at=datetime.now(UTC).isoformat(),
                admission_sha256=hashlib.sha256(canonical_json(admission)).hexdigest(),
                pending=str(pending),
                original_sources=manifest["sources"],
                evidence_class="synthetic" if synthetic else "retrospective_screening",
                strategy_or_account_imported=False,
                prior_authority_imported=False,
            ),
        )
        return _complete_public_import(destination, identity, source_id, header, recovered=False)
    except BaseException as error:
        _write_once(
            destination,
            "imports/" + identity + "-interrupted.json",
            dict(
                error=type(error).__name__,
                pending=str(pending),
                started_at=started,
                completed_at=datetime.now(UTC).isoformat(),
            ),
        )
        raise


def _complete_public_import(destination, identity, source_id, header, *, recovered):
    """Finish the original verified copy after a crash on either side of atomic publication."""
    ready, ready_sha = _read(destination, "imports/" + identity + "-ready.json")
    admission, admission_sha = _read(destination, "imports/" + identity + "-started.json")
    target = destination / identity
    pending = Path(ready["pending"])
    if (
        ready.get("schema") != "top40-v13-public-import-ready-v1"
        or ready["source_identity"] != source_id
        or ready["generation_identity"] != identity
        or ready["generation"] != str(target)
        or ready["generation_manifest_sha256"] != identity
        or ready["admission_sha256"] != admission_sha
        or ready["started_at"] != admission["started_at"]
        or admission["source_identity"] != source_id
        or admission["generation_identity"] != identity
        or admission["pending"] != str(pending)
        or pending.parent != destination
        or pending != pending.resolve()
        or not pending.name.startswith(".public-import-")
    ):
        raise ValueError("the original durable import admission or copied provenance changed")
    if not target.exists():
        verify_root(pending, expected_id=identity)
        _seal(pending)
        _verify_independent_files(pending, header, ready)
        os.rename(pending, target)
    _fsync(destination)
    verify_root(target, expected_id=identity)
    _verify_independent_files(target, header, ready)
    relative = "imports/" + identity + ".json"
    if (destination / relative).exists():
        completed, _ = _read(destination, relative)
        if (
            completed.get("schema") != "top40-v13-public-import-v1"
            or completed.get("ready_sha256") != ready_sha
            or any(completed.get(key) != value for key, value in ready.items() if key != "schema")
        ):
            raise ValueError("original completed import receipt changed")
    else:
        _write_once(
            destination,
            relative,
            dict(
                ready,
                schema="top40-v13-public-import-v1",
                ready_sha256=ready_sha,
                completed_at=datetime.now(UTC).isoformat(),
                publication_recovered=recovered,
            ),
        )
    return target


def _universe_buckets(store):
    """Rebuild complete 8h quote-volume buckets from the retained hourly files."""
    pieces = []
    for column, symbol in enumerate(store.symbols):
        quote = np.asarray(store.raw_array("bars/quote_volume")[:, column])
        traded = np.asarray(store.raw_array("traded")[:, column])
        if np.any((quote > 0) & ~traded):
            raise ValueError("a nontraded hour cannot contribute positive universe quote volume")
        frame = pd.DataFrame(dict(quote=quote, traded=traded), index=store.hours)
        groups = frame.groupby(frame.index.floor("8h")).agg(
            volume=("quote", "sum"), count=("quote", "count"), active=("traded", "any")
        )
        # Eight observed hours count as a bucket; zero-volume hours remain observations.
        groups = groups.loc[(groups["count"] == 8) & groups.active & (groups.volume > 0)]
        pieces.append(
            pd.DataFrame(
                dict(
                    open_time=groups.index, symbol=symbol, quote_volume=groups["volume"].to_numpy()
                )
            )
        )
    result = pd.concat(pieces, ignore_index=True)
    result["open_time"] = pd.to_datetime(result["open_time"], utc=True).astype(TIMESTAMP)
    result["symbol"] = result["symbol"].astype(STRING)
    return result


def audit_generation(store, *, design):
    """Execute actual consumer, retained-history universe and held-symbol coverage checks."""
    require_runtime()
    design = validate_design(design)
    if design["data"]["evidence_class"] == "unseen_confirmation":
        pending = [store.manifest]
        while pending:
            value = pending.pop()
            if hasattr(value, "items"):
                if (
                    value.get("fresh_holdout_eligible") is False
                    or value.get("classification") == "retrospective_screening"
                ):
                    raise ValueError("consumed manifest provenance cannot be unseen confirmation")
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
    policy = engine_policy(design)
    coverage = design["data"]["coverage"]
    lo, hi = interval(coverage)
    if store.id != design["data"]["identity"] or store.start > lo or store.end < hi:
        raise ValueError("the actual owned generation does not cover the frozen account history")
    membership = store.raw_table("membership")
    contracts = store.raw_table("contracts")
    notices = notices_from_frame(store.raw_table("notices"))
    buckets = _universe_buckets(store)
    weeks = store.weeks[store.weeks < hi]
    intervals_from_manifest(store.manifest)
    unknown = store.manifest["sources"].get(MARKER_KEY)
    armed = pd.date_range(
        weeks.min() - pd.Timedelta(weeks=policy.universe.persistence_window_weeks),
        weeks.max(),
        freq="W-MON",
    ).as_unit("us")
    unknown_pool_proof = pool_dependencies(unknown, contracts, armed, policy.universe)
    reconstructed = build_membership(buckets, contracts, notices, weeks, rule=policy.universe)
    recorded = membership.loc[membership.week < hi].reset_index(drop=True)
    keys = ["week", "symbol", "rank"]
    same_members = reconstructed[keys].equals(recorded[keys])
    same_volumes = same_members and bool(
        np.allclose(
            reconstructed.median_quote_volume, recorded.median_quote_volume, rtol=1e-12, atol=1e-6
        )
    )
    incremental = incremental_equals_full(
        buckets,
        contracts,
        weeks,
        rule=policy.universe,
        exclusions=exclusions_for(contracts, notices),
        exclusions_as_of=exclusions_known_at(contracts, notices),
    )
    availability_failures = []
    known_symbols = set(store.symbols)
    required_symbols = set(recorded.symbol) | set(store.benchmarks.values())
    missing_columns = sorted(required_symbols - known_symbols)
    market_summary, market_error = None, None
    try:
        market = load_market(
            store,
            interval(design["calendar"]["development"])[0],
            interval(design["calendar"]["catchup"])[1],
            sorted(required_symbols),
            prefix_hours=design["execution"]["engine_config"]["participation_lookback_hours"],
        )
        market_summary = dict(
            hours=len(market.hours),
            symbols=len(market.symbols),
            funding_events=len(market.funding_rate),
            delisting_exits=len(market.exits),
            minute_windows=len(market.minutes),
            terminations=len(market.terminations),
            missing_funding_event_marks=int((~np.isfinite(market.funding_mark)).sum()),
            funding_mark_fallback="engine hourly open, then last traded close",
        )
        del market
    except (ValueError, KeyError, RuntimeError) as error:
        market_error = dict(kind=type(error).__name__, reason=str(error))
    for week in weeks:
        members = tuple(member.symbol for member in store.membership(week))
        if members:
            bars = store.bars("close", week, 2, members)
            funding = store.funding(week, 7, members)
            if (
                len(bars) != 2
                or not (bars.index < week).all()
                or len(funding)
                and not (funding.funding_time < week).all()
            ):
                availability_failures.append(week.isoformat())
    held_gaps = []
    columns = {symbol: column for column, symbol in enumerate(store.symbols)}
    for symbol in sorted(required_symbols & known_symbols):
        if symbol not in columns:
            continue
        column = columns[symbol]
        closes = np.asarray(store.raw_array("bars/close")[:, column])
        traded = np.flatnonzero(
            store.raw_array("traded")[:, column] & ((store.hours >= lo) & (store.hours < hi))
        )
        if len(traded) and not np.isfinite(closes[traded[0] : traded[-1] + 1]).all():
            held_gaps.append(symbol)
    checks = dict(
        complete_retained_columns=not missing_columns,
        held_symbol_life_coverage=not held_gaps,
        reconstructed_membership=same_members and same_volumes,
        every_week_incremental_reconstruction=incremental.empty,
        actual_causal_accessor_boundaries=not availability_failures,
        current_v13_policy=store.manifest["policy_sha256"] == policy_sha256(policy),
        actual_market_consumer=market_error is None,
    )
    return dict(
        checks=checks,
        status="passed" if all(checks.values()) else "failed",
        data=store.id,
        coverage=coverage,
        period_end_exclusive=True,
        actual_consumers=dict(
            engine_arrays=[
                "bars/open",
                "bars/high",
                "bars/low",
                "bars/close",
                "bars/quote_volume",
                "traded",
            ],
            engine_tables=["funding", "notices", "exits", "klines_1m_events", "terminations"],
            participant_optional_inputs=[
                "open_interest",
                "funding",
                "membership_history",
                "notices",
            ],
            separate_hourly_mark_feed_required=False,
            funding_event_mark_prices_consumed=True,
        ),
        market_consumer_execution=market_summary,
        market_consumer_error=market_error,
        reconstructed_weeks=len(weeks),
        reconstructed_rows=len(reconstructed),
        incremental_difference_rows=len(incremental),
        volume_relative_tolerance=1e-12,
        missing_columns=missing_columns,
        held_symbols_with_internal_price_gaps=held_gaps,
        availability_failure_weeks=availability_failures,
        unobserved_pool_dependency_checks=len(unknown_pool_proof),
        preserved_semantic_markers=[
            name
            for name in store.manifest["sources"]
            if name
            in (
                MARKER_KEY,
                "notice_availability_classification",
                "contract_identity_classification",
                "inactive_funding_domain_classification",
            )
        ],
        prior_exposure=design["data"]["prior_exposure"],
        evidence_class=design["data"]["evidence_class"],
        unseen_confirmation=design["data"]["evidence_class"] == "unseen_confirmation",
        reconstruction_uses_all_retained_contracts=True,
        independent_provider_availability_verified=False,
        historical_availability_assumption=(
            "closed bar at h+1; funding before decision; "
            "reconstructed notices and contract metadata remain retrospective"
        ),
    )


def qualify_release(release, *, team=None, authorization=None):
    from .release import artifact

    generation = artifact(release.artifacts["generation"], synthetic=release.synthetic).parent
    store = CausalStore.open(generation)
    if not release.synthetic:
        private_root(generation)
        provenance, _ = _read(generation.parent, "imports/" + store.id + ".json")
        if (
            provenance.get("schema") != "top40-v13-public-import-v1"
            or provenance["generation_identity"] != store.id
            or provenance["generation"] != str(generation)
            or provenance["generation_manifest_sha256"] != release.artifacts["generation"]["sha256"]
            or provenance["independent_files"] is not True
        ):
            raise ValueError(
                "actual V13 market data lacks its independent public-feed import receipt"
            )
        _verify_independent_files(generation, store.manifest, provenance)
    report = audit_generation(store, design=release.design)
    _write_once(release.root, "data-execution.json", report)
    path = release.root / "data-execution.json"
    return dict(
        **report,
        scope="actual_consumers_retained_history_universe_and_held_symbol_coverage",
        artifacts=[
            release.artifacts["generation"],
            release.artifacts["exposures"],
            dict(path=str(path), sha256=sha256_file(path)),
        ],
    )


def _verify_independent_files(generation, manifest, provenance):
    """Initial independent copies stay identifiable when an owned stress cache links arrays."""
    copied = provenance.get("copied_files")
    if type(copied) is not dict or set(copied) != set(manifest["files"]):
        raise ValueError("retain each independently copied source and V13 file identity")
    for name, record in copied.items():
        info = (generation / name).stat()
        original = (record["source_device"], record["source_inode"])
        owned = (record["copied_device"], record["copied_inode"])
        if (
            record["initial_copied_links"] != 1
            or original == owned
            or (info.st_dev, info.st_ino) != owned
            or info.st_mode & 0o222
            or info.st_nlink != 1
            and name.removesuffix(".npy") not in ARRAYS
        ):
            raise ValueError(
                "the independently copied immutable V13 base file changed or aliases a non-array"
            )
