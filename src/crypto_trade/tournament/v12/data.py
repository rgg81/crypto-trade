"""Copy allowlisted public market files and check retained-history reconstruction once."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.desk.append_universe import bars_8h_of, known_exclusions
from crypto_trade.tournament.v9.desk.forward_store import seed
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.snapshot import verify_generation
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore
from crypto_trade.tournament.v9.universe import membership_diff, seasoned_membership
from crypto_trade.tournament.v9.unobserved import MARKER_KEY, intervals_from_manifest
from crypto_trade.tournament.v9.windows import mondays

from .paths import exclusive, private_root
from .policy import ENGINE_POLICY, require_runtime
from .service import file_entry

PUBLIC_FILES = frozenset(
    {
        *(name + ".npy" for name in ARRAYS),
        *(name + ".parquet" for name in TABLES),
        "hours.npy",
        "symbols.json",
    }
)


def _copy(source, target, expected):
    if target.exists():
        info = target.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or target.is_symlink()
            or file_entry(target)["sha256"] != expected
        ):
            raise ValueError("a staged public input changed; preserve it for reconciliation")
        return
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    temporary = target.with_name(target.name + ".part")
    with os.fdopen(fd, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("public inputs must be regular independent files")
        value = hashlib.sha256()
        if temporary.exists():
            partial_fd = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(partial_fd, "rb") as partial:
                partial_info = os.fstat(partial.fileno())
                if not stat.S_ISREG(partial_info.st_mode) or partial_info.st_nlink != 1:
                    raise ValueError("partial public inputs must be independent regular files")
                while chunk := partial.read(1024 * 1024):
                    if reader.read(len(chunk)) != chunk:
                        raise ValueError("the retained partial input differs from its source")
                    value.update(chunk)
            mode = "ab"
        else:
            mode = "xb"
        with temporary.open(mode) as writer:
            while chunk := reader.read(1024 * 1024):
                value.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
    if value.hexdigest() != expected:
        raise ValueError("public source checksum changed during copy")
    temporary.chmod(0o400)
    temporary.rename(target)


def import_generation(source, destination, *, plan, synthetic=False):
    require_runtime()
    source = Path(source).absolute()
    if source.resolve() != source:
        raise ValueError("public source aliases are forbidden")
    manifest_path = source / "manifest.json"
    fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not 0 < info.st_size <= 4_194_304
        ):
            raise ValueError("public manifest must be a bounded independent regular file")
        raw = stream.read(4_194_305)
    manifest_entry = dict(path=str(manifest_path), sha256=hashlib.sha256(raw).hexdigest())
    manifest = json.loads(raw)
    if manifest.get("kind") != "generation" or set(manifest.get("files", ())) != PUBLIC_FILES:
        raise ValueError("only the complete allowlisted public market generation may be copied")
    plan.require_coverage(manifest)
    manifest = verify_generation(source)
    identity = manifest["id"]
    destination = private_root(destination, synthetic=synthetic)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(destination / ".import.lock", synthetic=synthetic):
        target = destination / identity
        if target.exists():
            verify_generation(target, expected_id=identity)
            return target
        staged = destination / (".import-" + identity)
        staged.mkdir(exist_ok=True, mode=0o700)
        for name, entry in manifest["files"].items():
            _copy(source / name, staged / name, entry["sha256"])
        _copy(source / "manifest.json", staged / "manifest.json", manifest_entry["sha256"])
        verify_generation(staged, expected_id=identity)
        staged.rename(target)
        atomic_json(
            destination / (identity + "-import.json"),
            dict(
                schema="top40-v12-public-import-v1",
                original_manifest=manifest_entry,
                generation=identity,
                copied_files=sorted(PUBLIC_FILES),
                independent_copies=True,
                inherited_readiness=False,
                prior_exposure_preserved=True,
                cross_edition_independent=False,
            ),
        )
        return target


def verify_retained_universe(store):
    membership = store.raw_table("membership")
    if membership.empty:
        raise ValueError("retained history has no published universe")
    writer = SimpleNamespace(
        start=store.start,
        symbols=tuple(store.symbols),
        arrays={name: store.raw_array(name) for name in ARRAYS if name.startswith("bars/")},
    )
    bars = bars_8h_of(writer, len(store.hours))
    notices = notices_from_frame(store.raw_table("notices"))
    available = {(n.notice_id, n.symbol): n.announced_at for n in notices}
    if store.manifest["kind"] == "forward":
        for row in store.raw_table("notices_available").itertuples(index=False):
            available[(row.notice_id, row.symbol)] = row.available_time
    exclusions = known_exclusions(
        store.raw_table("contracts"),
        notices,
        available,
        pd.Timedelta(hours=ENGINE_POLICY.lifecycle.paper_watermark_hours),
    )
    intervals = intervals_from_manifest(store.manifest)
    extra = (
        {}
        if not intervals
        else dict(
            unobserved=dict(
                intervals=intervals,
                final_closures=store.manifest[MARKER_KEY].get("final_closures", []),
            )
        )
    )
    full = seasoned_membership(
        bars,
        store.raw_table("contracts"),
        mondays(store.start, membership.week.max() + pd.Timedelta(microseconds=1)),
        rule=ENGINE_POLICY.universe,
        exclusions=exclusions,
        **extra,
    )
    differences = membership_diff(full, membership)
    if len(differences):
        raise ValueError("retained history cannot reconstruct every published universe")
    return dict(
        checked_weeks=int(membership.week.nunique()),
        first_published=membership.week.min().isoformat(),
        last_published=membership.week.max().isoformat(),
    )


def funding_mark_coverage(store):
    import numpy as np

    funding = store.raw_table("funding")
    contracts = store.raw_table("contracts").set_index("symbol")
    membership = store.raw_table("membership")
    marks = funding.mark_price.to_numpy()
    missing = np.isnan(marks)
    invalid_values = (
        np.isinf(marks)
        | (np.isfinite(marks) & (marks <= 0))
        | ~np.isfinite(funding.rate.to_numpy())
        | ~np.isfinite(funding.interval_hours.to_numpy())
        | (funding.interval_hours.to_numpy() <= 0)
    )
    unreachable = []
    required_missing = 0
    for row in funding.loc[missing].itertuples(index=False):
        onboard = contracts.loc[row.symbol, "onboard_time"]
        prior = membership.loc[
            (membership.symbol == row.symbol) & (membership.week <= row.funding_time)
        ]
        # A distinct contract cannot be held before listing or any permitted universe entry.
        if pd.notna(onboard) and row.funding_time < onboard and prior.empty:
            unreachable.append(
                dict(
                    symbol=row.symbol,
                    funding_time=row.funding_time.isoformat(),
                    onboard_time=onboard.isoformat(),
                    actual_mark=None,
                    reason="before_contract_onboard_and_no_prior_universe_entry",
                )
            )
        else:
            required_missing += 1
    return dict(
        events=len(funding),
        finite_positive_marks=int((np.isfinite(marks) & (marks > 0)).sum()),
        invalid_executable_events=int(invalid_values.sum()) + required_missing,
        non_executable_observations=unreachable,
        hourly_marks_consumed=False,
        account_valuation="last_traded_bar_close",
        missing_mark_engine_convention="hour_open_then_last_traded_close",
        observed_marks_fabricated=False,
    )


def audit_generation(generation, output, *, plan, synthetic=False):
    """Audit public feed coverage and disclose gaps without opening any strategy return."""
    import numpy as np

    from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS
    from crypto_trade.tournament.v9.snapshot import validate_table

    require_runtime()
    generation = private_root(generation, synthetic=synthetic)
    output = private_root(output, synthetic=synthetic)
    manifest = verify_generation(generation, expected_id=plan.data_sha256)
    plan.require_coverage(manifest)
    store = CausalStore.open(generation, verify=False)
    universe = verify_retained_universe(store)
    hours = pd.date_range(store.start, store.end, inclusive="left", freq="h", unit="us")
    if not store.hours.equals(hours):
        raise ValueError("missing or unordered retained hours")
    tables = {}
    for name in TABLES:
        frame = validate_table(name, store.raw_table(name))
        tables[name] = dict(rows=len(frame))
    bars = {}
    traded = store.raw_array("traded")
    for field in BAR_FIELDS:
        values = store.raw_array("bars/" + field)
        missing = traded & ~np.isfinite(values)
        bars[field] = dict(missing_traded_cells=int(missing.sum()))
    # Exceptions are evidence, never filled prices or silently waived execution requirements.
    exceptions = [
        dict(feed=name, **record) for name, record in bars.items() if record["missing_traded_cells"]
    ]
    funding_marks = funding_mark_coverage(store)
    if funding_marks["invalid_executable_events"]:
        exceptions.append(
            dict(
                feed="funding_event_mark_prices",
                invalid_executable_events=funding_marks["invalid_executable_events"],
            )
        )
    source = manifest.get("sources", {})
    receipt = dict(
        schema="top40-v12-public-data-audit-v1",
        generation=manifest["id"],
        manifest=file_entry(generation / "manifest.json"),
        plan=plan.identity,
        actual_period=dict(
            start=store.start.isoformat(),
            end=store.end.isoformat(),
            end_exclusive=True,
            timezone="UTC",
        ),
        retained_universe=universe,
        hours=len(hours),
        symbols=len(store.symbols),
        bars=bars,
        tables=tables,
        funding_marks=funding_marks,
        non_executable_exceptions=exceptions,
        reconstructed_information={
            name: value
            for name, value in source.items()
            if isinstance(value, dict) and value.get("classification")
        },
        cross_edition_independent=False,
        strategy_performance_opened=False,
        independent_observed_availability_proven=False,
        readiness_evidence=False,
        executable_feed_cells_complete=not exceptions,
    )
    atomic_json(output, receipt)
    return receipt


def bootstrap_paper(generation, root, *, observed_availability=None, synthetic=False):
    require_runtime()
    root = private_root(root, synthetic=synthetic)
    generation = private_root(generation, synthetic=synthetic)
    store = CausalStore.open(generation)
    proof = verify_retained_universe(store)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / ".bootstrap.lock", synthetic=synthetic):
        target = root / "bootstrap.json"
        if target.exists():
            body = json.loads(target.read_text())
            if body["generation"] != file_entry(generation / "manifest.json"):
                raise ValueError("paper bootstrap cannot change its seed generation")
            return body
        if not (root / "forward/manifest.json").exists():
            seed(generation, root / "forward", now=pd.Timestamp.now(tz="UTC"))
        if observed_availability is not None:
            from crypto_trade.tournament.v9.desk.forward_store import ForwardWriter, locked

            original = Path(observed_availability)
            copied = root / "observed-availability.parquet"
            _copy(original, copied, file_entry(original)["sha256"])
            frame = pd.read_parquet(copied)
            with locked(root / "forward"):
                writer = ForwardWriter(root / "forward")
                previous = writer.table("notices_available")
                if not previous.equals(frame):
                    if not previous.empty:
                        raise ValueError("observed notice availability cannot be rewritten")
                    writer.replace_table("notices_available", frame)
                    writer.commit(
                        funding_end=pd.Timestamp(writer.manifest["funding_end"]),
                        membership_through=writer.membership_through,
                        segment={"notices_available": frame},
                        meta={"purpose": "preserve_observed_notice_availability"},
                        at=pd.Timestamp.now(tz="UTC"),
                    )
        verify_retained_universe(CausalStore.open(root / "forward", kind="forward", verify=True))
        body = dict(
            schema="top40-v12-paper-bootstrap-v1",
            generation=file_entry(generation / "manifest.json"),
            retained_history=proof,
            readiness_evidence=False,
            observed_availability=None
            if observed_availability is None
            else file_entry(Path(observed_availability)),
        )
        atomic_json(target, body)
        return body
