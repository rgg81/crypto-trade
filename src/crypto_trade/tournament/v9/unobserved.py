"""Organizer-reviewed unavailable trade observations, never invented venue prices.

The complete source receipt stays host-only. Generation/forward metadata carries bounded
price/volume masks; participant mounts retain only causally visible mask intersections and
opaque reconstructed-history provenance. This is not a declaration of complete market data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path

import pandas as pd

from .artifacts import atomic_json, digest
from .sdk.identifiers import validate_contract_symbol, validate_symbol

MARKER_KEY = "unobserved_trade_data_classification"
MARKER_SCHEMA = "top40-v9-unobserved-trade-data-marker-v1"
REVIEW_NAME = "unobserved_trade_data.review.json"
CANONICAL_NAME = "unobserved_trade_data.json"
MEMBERSHIP_NAME = "unobserved_trade_data.membership.json"
CLASSIFICATION = "reconstructed_historical"
REVIEW_SCHEMA = "top40-v9-reviewed-unobserved-input-v1"
CONTRACT_SCHEMA = "top40-v9-unobserved-trade-data-contract-review-v1"
RECEIPT_SCHEMA = "top40-v9-unobserved-trade-data-v1"
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_INTERVAL_KEYS = {"symbol", "start", "end", "active_end"}


class UnobservedTradeDataError(RuntimeError):
    """An actual simulation dependency requires a price or volume that was not observed."""


def artifact(path):
    path = Path(path).absolute()
    if path.resolve() != path or not path.is_file():
        raise ValueError("unknown-data evidence must be a real regular file without symlinks")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate unknown-data source key")
            result[key] = value
        return result

    def nonfinite(value):
        raise ValueError("nonfinite unknown-data source value")

    value = json.loads(Path(path).read_text(), object_pairs_hook=unique, parse_constant=nonfinite)
    if not isinstance(value, dict):
        raise ValueError("unknown-data source must be a JSON object")
    return value


def _time(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("unobserved intervals need explicit timezone-aware UTC bounds")
    return stamp.tz_convert("UTC").as_unit("us")


def intervals_from_manifest(manifest):
    """Validate the immutable manifest's explicit price AND quote-volume hour masks.

    ``end`` is exclusive and on the hourly grid; ``active_end`` preserves the separately
    evidenced exact end (for example a half-hour final settlement), without a price claim.
    Absence means no reviewed exception. A present but malformed marker always refuses.
    """
    sources = manifest.get("sources", {})
    if not isinstance(sources, Mapping):
        raise ValueError("unobserved trade data has malformed source metadata")
    value = sources.get(MARKER_KEY)
    forward = manifest.get(MARKER_KEY)
    if value is not None and forward is not None and value != forward:
        raise ValueError("conflicting generation and forward unobserved-data markers")
    value = value if value is not None else forward
    if value is None:
        return ()
    if (
        not isinstance(value, Mapping)
        or set(value)
        not in (
            {
                "schema",
                "classification",
                "fresh_holdout_eligible",
                "receipt_sha256",
                "scope",
                "intervals",
            },
            {
                "schema",
                "classification",
                "fresh_holdout_eligible",
                "receipt_sha256",
                "scope",
                "intervals",
                "final_closures",
            },
        )
        or value.get("schema") != MARKER_SCHEMA
        or value.get("classification") != CLASSIFICATION
        or value.get("fresh_holdout_eligible") is not False
        or not isinstance(value.get("receipt_sha256"), str)
        or _HASH.fullmatch(value["receipt_sha256"]) is None
        or value.get("scope") not in ("generation", "causal_prefix")
        or not isinstance(value.get("intervals"), list)
    ):
        raise ValueError("unobserved trade data marker is missing or malformed")
    intervals, last = [], {}
    for entry in value["intervals"]:
        if not isinstance(entry, Mapping) or set(entry) != _INTERVAL_KEYS:
            raise ValueError("unobserved trade interval fields changed")
        name = validate_symbol(entry["symbol"])
        start, end, active = (_time(entry[field]) for field in ("start", "end", "active_end"))
        if (
            start != start.floor("h")
            or end != end.floor("h")
            or not start < active <= end
            or end != active.ceil("h")
        ):
            raise ValueError("unobserved trade bounds do not preserve their exact active end")
        if name in last and start < last[name]:
            raise ValueError("unobserved intervals overlap or are not in canonical order")
        if value["scope"] == "causal_prefix":
            if manifest.get("cut") is None or end > _time(manifest["cut"]):
                raise ValueError("participant mask exposes an interval beyond its causal cut")
        last[name] = end
        intervals.append(
            dict(
                symbol=name,
                start=start.isoformat(),
                end=end.isoformat(),
                active_end=active.isoformat(),
            )
        )
    if intervals != sorted(intervals, key=lambda item: (item["symbol"], item["start"])):
        raise ValueError("unobserved intervals are not in canonical order")
    closures = value.get("final_closures", [])
    if not isinstance(closures, list):
        raise ValueError("unknown-data final closure proof is malformed")
    seen = set()
    for closure in closures:
        if (
            not isinstance(closure, dict)
            or set(closure) != {"symbol", "settlement_at", "life_mapping_sha256"}
            or closure["symbol"] in seen
            or not isinstance(closure["life_mapping_sha256"], str)
            or _HASH.fullmatch(closure["life_mapping_sha256"]) is None
            or not any(
                entry["symbol"] == closure["symbol"]
                and _time(entry["active_end"]) == _time(closure["settlement_at"])
                for entry in intervals
            )
        ):
            raise ValueError("unknown-data final closure is not bound to its exact life interval")
        seen.add(closure["symbol"])
    return tuple(intervals)


def prefix_marker(marker, *, start, cut, symbols, parent_cut=None):
    """No future names, exact future endpoints, source paths or hidden-case counts enter a mount."""
    start, cut, visible = _time(start), _time(cut), frozenset(symbols)
    intervals = intervals_from_manifest({"sources": {MARKER_KEY: marker}, "cut": parent_cut})
    kept = []
    for entry in intervals:
        if entry["symbol"] not in visible:
            continue
        left = max(start, _time(entry["start"]))
        active = min(cut, _time(entry["active_end"]))
        if left >= active:
            continue
        kept.append(
            dict(
                symbol=entry["symbol"],
                start=left.isoformat(),
                end=active.ceil("h").isoformat(),
                active_end=active.isoformat(),
            )
        )
    value = {**dict(marker), "scope": "causal_prefix", "intervals": kept}
    if "final_closures" in marker:
        kept_names = {entry["symbol"] for entry in kept}
        value["final_closures"] = [
            entry
            for entry in marker["final_closures"]
            if entry["symbol"] in kept_names and _time(entry["settlement_at"]) <= cut
        ]
    intervals_from_manifest({"sources": {MARKER_KEY: value}, "cut": cut.isoformat()})
    return value


def declare_review(review, out):
    """Copy no prices: bind the independent pre-performance input for an actual later build."""
    held = artifact(review)
    body = _json(review)
    if (
        body.get("schema") != CONTRACT_SCHEMA
        or body.get("data_qualified") is not False
        or body.get("readiness_registered") is not False
        or not body.get("source_case")
    ):
        raise ValueError(
            "declare needs an independent, explicitly unqualified source-contract review"
        )
    out = Path(out).absolute()
    if out.exists() or out.parent.resolve() != out.parent:
        raise ValueError("unknown-data declaration requires a new real output")
    atomic_json(out, {"schema": REVIEW_SCHEMA, "review": held})
    return artifact(out)


def load_review(raw_root):
    path = Path(raw_root) / REVIEW_NAME
    if not path.exists():
        return None
    descriptor = artifact(path)
    declared = _json(path)
    if (
        set(declared) != {"schema", "review"}
        or declared["schema"] != REVIEW_SCHEMA
        or not isinstance(declared["review"], dict)
        or set(declared["review"]) != {"path", "sha256"}
        or artifact(declared["review"]["path"]) != declared["review"]
    ):
        raise ValueError("unknown-data declaration lost its exact independent review")
    review = _json(declared["review"]["path"])
    if (
        review.get("schema") != CONTRACT_SCHEMA
        or review.get("decision")
        != "approved_in_principle_pending_implementation_independent_review_and_actual_verification"
        or review.get("fresh_holdout_eligible") is not False
        or review.get("data_qualified") is not False
        or review.get("readiness_registered") is not False
        or review.get("pre_performance", {}).get("strategy_returns_examined") is not False
        or review.get("pre_performance", {}).get("selection_or_ranking_performance_examined")
        is not False
    ):
        raise ValueError("unknown-data input is not the reviewed pre-performance contract")
    cases = review.get("source_cases", [review.get("source_case")])
    if not isinstance(cases, list) or not cases:
        raise ValueError("unknown-data review has no explicit source intervals")
    gaps = []
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("unknown-data source case is malformed")
        symbol, code = case.get("exchange_ticker"), case.get("official_notice_id")
        validate_contract_symbol(symbol)
        if not isinstance(code, str):
            raise ValueError("unknown-data case lacks contract identity and official notice")
        start = _time(case["unknown_observations_start"])
        active = _time(case["unknown_observations_end"])
        settled = _time(case["official_settlement_at"])
        if start != start.floor("h") or not start < active or active != settled:
            raise ValueError("reviewed final-tail mask must preserve its exact official settlement")
        sources = case.get("evidence")
        if not isinstance(sources, list) or not sources:
            raise ValueError("unknown-data case requires retained primary source evidence")
        evidence = []
        for source in sources:
            if not isinstance(source, dict) or artifact(source["path"])["sha256"] != source.get(
                "sha256"
            ):
                raise ValueError("unknown-data primary evidence changed")
            evidence.append(dict(source))
        from .acquire.notices import parse_article

        raw_sources = [
            source
            for source in evidence
            if source["sha256"] == case.get("raw_sha256")
            and Path(source["path"]).name == code + ".json"
        ]
        if len(raw_sources) != 1:
            raise ValueError("unknown interval needs its exact retained primary notice envelope")
        parsed = parse_article(_json(raw_sources[0]["path"]))
        matching = [
            notice
            for notice in parsed
            if notice.code == code and notice.symbol == symbol and notice.settlement_at == settled
        ]
        if len(matching) != 1 or matching[0].announced_at > _time(case["announced_at"]):
            raise ValueError("reviewed unknown interval contradicts its primary published schedule")
        gaps.append(
            dict(
                exchange_symbol=symbol,
                start=start.isoformat(),
                end=active.ceil("h").isoformat(),
                active_end=active.isoformat(),
                notice_id=code,
                raw_sha256=case["raw_sha256"],
                announced_at=_time(case["announced_at"]).isoformat(),
                last_observed_trade_hour=_time(
                    case["last_observed_trade_hour_reported_by_root"]
                ).isoformat(),
                evidence=evidence,
                kind="final_settlement_tail",
            )
        )
    gaps.sort(key=lambda gap: (gap["exchange_symbol"], gap["start"]))
    if len({(gap["exchange_symbol"], gap["start"]) for gap in gaps}) != len(gaps):
        raise ValueError("unknown-data review duplicates an interval")
    return {"descriptor": descriptor, "review": declared["review"], "gaps": gaps}


def verify_tail_sources(review, bars, notices=None):
    """Verify actual missing observations and the independently published final schedule."""
    if review is None:
        return []
    from .lifecycle import life_ticker

    names = bars.symbol.map(lambda name: life_ticker(str(name)))
    proofs = []
    for gap in review["gaps"]:
        start, end, active = (_time(gap[key]) for key in ("start", "end", "active_end"))
        rows = bars[names == gap["exchange_symbol"]]
        if rows.empty:
            raise ValueError("reviewed unknown interval has no genuine observed contract history")
        if ((rows.open_time >= start) & (rows.open_time < end)).any():
            raise ValueError("reviewed unknown interval overlaps an actual observed trade bar")
        traded = rows[rows.volume > 0]
        before = traded[traded.open_time < start]
        if (
            before.empty
            or before.open_time.max() != _time(gap["last_observed_trade_hour"])
            or before.open_time.max() + pd.Timedelta(hours=1) != start
            or (traded.open_time >= active).any()
        ):
            raise ValueError(
                "reviewed final tail disagrees with actual observation bounds or resumption"
            )
        if notices is not None:
            notice_names = notices.symbol.map(lambda name: life_ticker(str(name)))
            selected = notices[
                (notices.notice_id == gap["notice_id"]) & (notice_names == gap["exchange_symbol"])
            ]
            if (
                len(selected) != 1
                or selected.raw_sha256.iloc[0] != gap["raw_sha256"]
                or selected.announced_at.iloc[0] != _time(gap["announced_at"])
                or selected.settlement_at.iloc[0] != active
            ):
                raise ValueError("unknown interval lost its exact effective official notice")
        proofs.append(
            {
                **gap,
                "observed_stop": start.isoformat(),
                "official_settlement_at": active.isoformat(),
                "missing_hour_openings": [
                    time.isoformat()
                    for time in pd.date_range(start, end, freq="h", inclusive="left")
                ],
                "no_prices_or_zero_volume_rows_created": True,
            }
        )
    return proofs


def filter_early_ends(review, bars, early):
    """Only declared source-verified missing tails can explain an early archive observation end."""
    proofs = verify_tail_sources(review, bars)
    allowed = {(gap["exchange_symbol"], _time(gap["last_observed_trade_hour"])) for gap in proofs}
    keep = [
        (str(row.symbol), _time(row.last_bar)) not in allowed
        for row in early.itertuples(index=False)
    ]
    return early.loc[keep].reset_index(drop=True), proofs


def apply_lifecycle_ends(review, bars, notices, terms):
    """Keep the last real bar; separately bind a source-evidenced official venue endpoint."""
    proofs = verify_tail_sources(review, bars, notices)
    if not proofs:
        return terms, proofs
    out = terms.copy()
    out["unobserved_settlement_at"] = pd.Series(
        pd.NaT, index=out.index, dtype="datetime64[us, UTC]"
    )
    for gap in proofs:
        selected = (out.symbol == gap["exchange_symbol"]) & (
            out.last_real_bar == _time(gap["last_observed_trade_hour"])
        )
        if int(selected.sum()) != 1 or out.loc[selected, "resumed_at"].notna().any():
            raise ValueError("reviewed final tail has no unique source-consistent termination")
        out.loc[selected, "unobserved_settlement_at"] = _time(gap["active_end"])
        out.loc[selected, "reason"] = "reviewed_unobserved_final_tail"
    return out, proofs


def canonical_receipt(
    review, bars, notices, settlements, *, bootstrap_projection=False, projection_report=None
):
    """Produce effective life-key evidence; only a checked bootstrap may project raw bars.

    The explicit producer mode never changes the input frame or authorizes consumer input.
    Default construction and load_canonical require actual bars already clipped by settlements.
    """
    if not isinstance(bootstrap_projection, bool):
        raise ValueError("bootstrap projection mode must be an explicit boolean")
    if review is None:
        return None
    from .acquire.notice_availability import projection_sha256
    from .bars import clip
    from .datasets import TIMESTAMP
    from .lifecycle import (
        life_ticker,
        merge_lives,
        plain_settlements,
        settlements_json,
        split_lives,
    )

    proofs = verify_tail_sources(review, bars, notices)
    plain = plain_settlements(settlements)
    pairs = {(gap["notice_id"], gap["exchange_symbol"]) for gap in proofs}
    selected = notices.loc[
        [
            (row.notice_id, life_ticker(str(row.symbol))) in pairs
            for row in notices.itertuples(index=False)
        ]
    ]
    assigned = split_lives({"notices": selected}, plain).frames["notices"]
    intervals = []
    for gap in proofs:
        spans = plain.get(gap["exchange_symbol"], [])
        if not spans or spans[-1] != (_time(gap["active_end"]), None):
            raise ValueError(
                "unknown tail requires independently reconciled final settlement and no resumption"
            )
        row = assigned[
            (assigned.notice_id == gap["notice_id"])
            & (assigned.symbol.map(lambda name: life_ticker(str(name))) == gap["exchange_symbol"])
        ]
        if len(row) != 1:
            raise ValueError("unknown tail did not resolve to one actual contract life")
        intervals.append(
            {key: gap[key] for key in ("start", "end", "active_end")}
            | {"symbol": str(row.symbol.iloc[0])}
        )
    intervals.sort(key=lambda value: (value["symbol"], value["start"]))
    names = bars.symbol.map(lambda name: life_ticker(str(name)))
    relevant = bars[names.isin([gap["exchange_symbol"] for gap in proofs])]
    flat, was_split = merge_lives(relevant)
    if bootstrap_projection and was_split:
        raise ValueError("bootstrap projection requires unsplit ticker observations")
    if not bootstrap_projection:
        # Preserve the real-input gap refusal independently of producer normalization.
        split_lives({"bars_1h": relevant}, plain)
    dead = pd.DataFrame(
        dict(
            symbol=pd.Series([], dtype="str"),
            first_dead_hour=pd.Series([], dtype=TIMESTAMP),
        )
    )
    effective, cuts = clip(
        flat, {name: plain[name] for name in set(flat.symbol) if name in plain}, dead
    )
    if not bootstrap_projection and len(effective) != len(flat):
        raise ValueError("canonical unknown-data history requires already-clipped settlement bars")
    assigned_bars = split_lives({"bars_1h": effective}, plain).frames["bars_1h"]
    if projection_report is not None:
        projection_report.update(
            method="existing_settlement_clip_then_reconciled_life_assignment",
            bootstrap_projection=bootstrap_projection,
            input_rows=len(relevant),
            effective_rows=len(effective),
            bars_dropped=int(cuts.bars_dropped.sum()),
            traded_bars_dropped=int(cuts.traded_bars_dropped.sum()),
            actual_bars_rewritten=False,
            life_mapping_sha256=digest(settlements_json(plain)),
        )
    bar_keys = assigned_bars.loc[:, ["symbol", "open_time"]].sort_values(["symbol", "open_time"])
    return {
        "schema": RECEIPT_SCHEMA,
        "classification": CLASSIFICATION,
        "fresh_holdout_eligible": False,
        "history_complete": False,
        "readiness_registered": False,
        "declaration": review["descriptor"],
        "contract_review": review["review"],
        "source_cases": proofs,
        "intervals": intervals,
        "final_closures": [
            dict(
                symbol=entry["symbol"],
                settlement_at=entry["active_end"],
                life_mapping_sha256=digest(settlements_json(plain)),
            )
            for entry in intervals
        ],
        "life_mapping_sha256": digest(settlements_json(plain)),
        "notice_life_projection_sha256": projection_sha256(assigned),
        "bar_life_keys_projection": "existing_settlement_clip_then_reconciled_life_assignment",
        "bar_life_keys_sha256": digest(
            [
                [str(row.symbol), _time(row.open_time).isoformat()]
                for row in bar_keys.itertuples(index=False)
            ]
        ),
    }


def load_canonical(directory, bars, notices):
    path = Path(directory) / CANONICAL_NAME
    if not path.exists():
        for name in ("bars_report.json", "lifecycle_report.json"):
            report = Path(directory) / name
            if report.exists() and _json(report).get("unobserved_trade_data"):
                raise ValueError("canonical build lost its required unknown-data receipt")
        return None
    from .lifecycle import life_ticker, read_settlements, split_lives

    body = _json(path)
    if body.get("schema") != RECEIPT_SCHEMA or not isinstance(body.get("declaration"), dict):
        raise ValueError("canonical unknown-data source receipt is malformed")
    declaration = body["declaration"]
    if artifact(declaration["path"]) != declaration:
        raise ValueError("canonical unknown-data declaration changed")
    review = load_review(Path(declaration["path"]).parent)
    settlements = read_settlements(Path(directory) / "settlements.json")
    expected = canonical_receipt(review, bars, notices, settlements)
    if expected != body:
        raise ValueError("canonical unknown-data sources or life binding changed")
    # Canonical consumers run after lives. A wrong valid alias must never pass a base-name hash.
    bases = {gap["exchange_symbol"] for gap in review["gaps"]}
    relevant = bars[bars.symbol.map(lambda name: life_ticker(str(name))).isin(bases)]
    expected_bars = split_lives({"bars_1h": relevant}, settlements).frames["bars_1h"]
    if (
        not relevant.sort_values(["symbol", "open_time"])
        .reset_index(drop=True)
        .loc[:, ["symbol", "open_time"]]
        .equals(
            expected_bars.sort_values(["symbol", "open_time"])
            .reset_index(drop=True)
            .loc[:, ["symbol", "open_time"]]
        )
    ):
        raise ValueError("canonical unknown-data history uses the wrong contract life alias")
    related = notices[notices.symbol.map(lambda name: life_ticker(str(name))).isin(bases)]
    expected_notices = split_lives({"notices": related}, settlements).frames["notices"]
    from .acquire.notice_availability import projection_sha256

    if projection_sha256(related) != projection_sha256(expected_notices):
        raise ValueError("canonical unknown-data notice uses the wrong contract life alias")
    return body


def pool_dependencies(body, contracts, mondays, rule):
    """Prove independence BEFORE any volume statistic, pool rank or persistence selection."""
    if body is None:
        return []
    table = contracts.set_index("symbol")
    closures = {
        entry["symbol"]: _time(entry["settlement_at"]) for entry in body.get("final_closures", [])
    }
    checks = []
    for monday in mondays:
        monday = _time(monday)
        lookback = monday - pd.Timedelta(days=rule.trailing_days)
        sunday = monday - pd.Timedelta(days=1)
        for gap in body["intervals"]:
            start, stop, closed = (_time(gap[key]) for key in ("start", "end", "active_end"))
            if stop <= lookback or start >= monday:
                continue
            symbol = gap["symbol"]
            if symbol not in table.index:
                raise ValueError(
                    "unknown-volume pool dependency has no point-in-time contract classification"
                )
            contract = table.loc[symbol]
            if not bool(contract.eligible):
                reason = "independently_classified_ineligible"
            elif contract.onboard_time > monday:
                reason = "independently_not_onboarded"
            elif closures.get(symbol) == closed and closed <= sunday:
                # canonical_receipt already proved the exact final settlement/no resumption.
                # No missing Friday value can create a traded Sunday for this closed LIFE.
                reason = "official_final_life_closed_before_mandatory_complete_sunday"
            else:
                raise ValueError(
                    "unknown quote-volume could change an eligible persistence pool "
                    "or completeness test"
                )
            checks.append(
                dict(
                    symbol=symbol,
                    monday=monday.isoformat(),
                    lookback_start=lookback.isoformat(),
                    required_sunday=sunday.isoformat(),
                    official_final_settlement=closed.isoformat(),
                    reason=reason,
                )
            )
    return checks


def membership_proof(directory, body, contracts, requested, rule):
    if body is None:
        return None
    import dataclasses

    from .universe import _armed_grid, monday_grid

    weeks = monday_grid(requested)
    if weeks.empty:
        raise ValueError("unknown-volume proof needs the actual complete requested Monday grid")
    complete = pd.date_range(weeks.min(), weeks.max(), freq="W-MON").as_unit("us")
    if not weeks.equals(complete):
        raise ValueError("unknown-volume proof cannot omit a requested calendar Monday")
    pools = _armed_grid(weeks, rule.persistence_window_weeks)
    metadata = [
        dict(
            symbol=str(row.symbol),
            onboard_time=_time(row.onboard_time).isoformat(),
            eligible=bool(row.eligible),
        )
        for row in contracts.sort_values("symbol").itertuples(index=False)
    ]
    return {
        "schema": "top40-v9-unobserved-membership-proof-v1",
        "canonical_source": artifact(Path(directory) / CANONICAL_NAME),
        "rule": dataclasses.asdict(rule),
        "contracts_metadata_sha256": digest(metadata),
        "requested_mondays": [week.isoformat() for week in weeks],
        "persistence_pool_mondays": [week.isoformat() for week in pools],
        "dependencies": pool_dependencies(body, contracts, pools, rule),
        "volume_values_ranks_returns_or_strategy_results_used": False,
    }


def generation_marker(directory, frames, *, start, end):
    body = load_canonical(directory, frames["bars_1h"], frames["notices"])
    if body is None:
        return {}
    from .bars import aggregate_8h
    from .policy import POLICY
    from .universe import covered_mondays

    path = Path(directory) / MEMBERSHIP_NAME
    if not path.is_file():
        raise ValueError("unknown trade data lacks its complete global pool/persistence proof")
    proof = _json(path)
    weeks = covered_mondays(aggregate_8h(frames["bars_1h"]), _time(start))
    weeks = weeks[weeks < _time(end)]
    universe_path = Path(directory) / "universe_report.json"
    if not universe_path.is_file():
        raise ValueError("unknown-volume proof lacks the actual executed universe scope")
    report = _json(universe_path)
    expected_scope = {
        "first": None if weeks.empty else weeks[0].isoformat(),
        "last": None if weeks.empty else weeks[-1].isoformat(),
        "count": len(weeks),
    }
    if (
        report.get("status") != 0
        or report.get("weeks") != expected_scope
        or proof.get("requested_mondays") != [week.isoformat() for week in weeks]
    ):
        raise ValueError("unknown-volume proof omitted the independently required Monday grid")
    expected = membership_proof(directory, body, frames["contracts"], weeks, POLICY.universe)
    if proof != expected:
        raise ValueError("unknown-volume pool/persistence proof changed or omitted dependencies")
    minute_report = Path(directory) / "events_1m_report.json"
    if not minute_report.is_file():
        raise ValueError("unknown trade data lacks typed minute-coverage accounting")
    from .events_1m import _review, event_windows
    from .lifecycle import notices_from_frame

    event_report = _json(minute_report)
    minute = event_report.get("unobserved_trade_data")
    build = event_report.get("build", {})
    actual_notices = notices_from_frame(frames["notices"])
    expected_review = (
        _review(build, actual_notices, unobserved=body)
        if isinstance(build, dict) and isinstance(build.get("unavailable"), list)
        else None
    )
    if (
        type(event_report.get("status")) is not int
        or event_report["status"] != 0
        or not isinstance(build, dict)
        or not isinstance(build.get("unavailable"), list)
        or event_report.get("review") != expected_review
        or expected_review["before_settlement"]
    ):
        raise ValueError("unknown-data build retains an unexplained minute coverage failure")
    expected_minute = minute_coverage(
        directory,
        body,
        event_windows(actual_notices, frames["membership"]),
        build["unavailable"],
        frames["klines_1m_events"],
    )
    if (
        not isinstance(minute, dict)
        or minute.get("canonical_source") != artifact(Path(directory) / CANONICAL_NAME)
        or minute != expected_minute
    ):
        raise ValueError("unknown minute coverage lost its exact source interval binding")
    verify_minute_absences(body, frames["klines_1m_events"])
    intervals = []
    left, right = _time(start), _time(end)
    symbols = set(frames["bars_1h"].symbol)
    for gap in body["intervals"]:
        first, active = max(left, _time(gap["start"])), min(right, _time(gap["active_end"]))
        if first < active and gap["symbol"] in symbols:
            intervals.append(
                dict(
                    symbol=gap["symbol"],
                    start=first.isoformat(),
                    end=active.ceil("h").isoformat(),
                    active_end=active.isoformat(),
                )
            )
    marker = {
        "schema": MARKER_SCHEMA,
        "classification": CLASSIFICATION,
        "fresh_holdout_eligible": False,
        "receipt_sha256": artifact(Path(directory) / CANONICAL_NAME)["sha256"],
        "scope": "generation",
        "intervals": intervals,
    }
    marker["final_closures"] = [
        closure
        for closure in body["final_closures"]
        if any(
            entry["symbol"] == closure["symbol"] and entry["active_end"] == closure["settlement_at"]
            for entry in intervals
        )
    ]
    intervals_from_manifest({"sources": {MARKER_KEY: marker}})
    return {MARKER_KEY: marker}


def verify_minute_absences(body, minutes):
    if body is None:
        return
    for gap in body["intervals"]:
        affected = minutes[
            (minutes.symbol == gap["symbol"])
            & (minutes.open_time >= _time(gap["start"]))
            & (minutes.open_time <= _time(gap["active_end"]))
        ]
        if not affected.empty:
            raise ValueError(
                "declared unknown minute interval contains observed prices; "
                "source review must change"
            )


def approved_minute_suffix(body, item, *, settlement, window_end):
    if body is None or settlement is None:
        return False
    first, stop = _time(item["from"]), min(_time(settlement), _time(window_end))
    return first < stop and any(
        gap["symbol"] == item["symbol"]
        and _time(gap["start"]) <= first
        and _time(gap["active_end"]) >= stop
        for gap in body["intervals"]
    )


def minute_coverage(directory, body, windows, unavailable, minutes):
    if body is None:
        return None
    verify_minute_absences(body, minutes)
    affected = []
    for window in windows:
        if any(
            gap["symbol"] == window.symbol
            and _time(gap["start"]) < window.end
            and _time(gap["active_end"]) >= window.start
            for gap in body["intervals"]
        ):
            affected.append(
                dict(
                    notice_id=window.notice_id,
                    symbol=window.symbol,
                    start=window.start.isoformat(),
                    end=window.end.isoformat(),
                )
            )
    return {
        "canonical_source": artifact(Path(directory) / CANONICAL_NAME),
        "declared_minute_intervals": body["intervals"],
        "requested_windows_affected": affected,
        "actual_unavailable_windows": list(unavailable),
        "history_complete": False,
        "unrequested_settlement_windows_claimed_complete": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("declare",))
    parser.add_argument("--review", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(declare_review(args.review, args.out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
