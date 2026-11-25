"""Read-only request/round/team accounting; estimates never stand in for invoices."""

from __future__ import annotations

import json
import sqlite3

from .paths import private_root


def decode_usage(raw):
    values = {key: raw.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")}
    values["cached_input_tokens"] = raw.get("input_tokens_details", {}).get("cached_tokens", 0)
    values["reasoning_tokens"] = raw.get("output_tokens_details", {}).get("reasoning_tokens", 0)
    if (
        any(type(value) is not int or value < 0 for value in values.values())
        or values["cached_input_tokens"] > values["input_tokens"]
        or values["reasoning_tokens"] > values["output_tokens"]
        or values["total_tokens"] != values["input_tokens"] + values["output_tokens"]
    ):
        raise ValueError("inconsistent provider usage; retain raw record for reconciliation")
    return values


def estimate(raw, tariff, *, subscription):
    values = decode_usage(raw)
    factor = 2 if tariff["model"] == "gpt-6.1-sol" and values["input_tokens"] > 272_000 else 1
    costs = []
    for rate in tariff["rates"]:
        costs.append(
            (
                (values["input_tokens"] - values["cached_input_tokens"]) * rate["input"] * factor
                + values["cached_input_tokens"] * rate["cached_input"] * factor
                + values["output_tokens"] * rate["output"] * (1.5 if factor == 2 else 1)
            )
            / 1e6
        )
    return dict(
        **values,
        raw_usage=raw,
        estimated_usd_range=[min(costs), max(costs)],
        cost_class=(
            "unknown_billing_basis_api_equivalent"
            if subscription is None
            else "subscription_api_equivalent"
            if subscription
            else "api_estimate"
        ),
        actual_billed_usd=None,
        tariff=tariff,
    )


def report(root, tariffs, *, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    records = {}
    for path in root.rglob("*.inference.jsonl"):
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row.get("id"):
                records.setdefault(row["id"], []).append(row)
    db_path = root / "research.sqlite"
    rows = []
    if db_path.exists():
        private_root(db_path, synthetic=synthetic)
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            requests = [dict(row) for row in db.execute("SELECT * FROM requests ORDER BY rowid")]
    else:
        requests = [
            dict(
                id=key,
                team="organizer",
                round="provider_canary",
                status="settled" if any(row.get("usage") for row in held) else "unknown",
                reserved=next(
                    (
                        r.get("admission", {}).get("reserved", 0)
                        for r in held
                        if r.get("event") == "request"
                    ),
                    0,
                ),
            )
            for key, held in records.items()
        ]
    groups = {}
    for request in requests:
        held = records.get(request["id"], [])
        usages = [r for r in held if r.get("usage")]
        usage = usages[-1] if usages else None
        model = next((r.get("model") for r in held if r.get("event") == "request"), None)
        item = dict(
            request=request,
            raw_records=held,
            usage=None,
            reserved_tokens=request["reserved"] if request["status"] != "settled" else 0,
            actual_billed_usd=None,
        )
        if usage:
            if model not in tariffs:
                raise ValueError("timestamped tariff missing for the observed model")
            bases = {row["billing_basis"] for row in usages if row.get("billing_basis")}
            if len(bases) > 1:
                raise ValueError("conflicting original billing-origin observations")
            basis = next(iter(bases), None)
            item["usage"] = estimate(
                usage["usage"],
                tariffs[model],
                subscription=(basis == "subscription")
                if basis in ("subscription", "api")
                else None,
            )
        rows.append(item)
        for key in (request["team"], f"{request['team']}/round-{request['round']}"):
            group = groups.setdefault(
                key,
                dict(
                    requests=0,
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    reasoning_tokens=0,
                    reserved_tokens=0,
                    estimated_usd_range=[0.0, 0.0],
                    actual_billed_usd=None,
                ),
            )
            group["requests"] += 1
            group["reserved_tokens"] += item["reserved_tokens"]
            if item["usage"]:
                for name in (
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                ):
                    group[name] += item["usage"][name]
                for n in range(2):
                    group["estimated_usd_range"][n] += item["usage"]["estimated_usd_range"][n]
    return dict(
        schema="top40-v12-spending-report-v1",
        requests=rows,
        groups=groups,
        no_aggregate_token_admission_ceiling=True,
        invoice_amounts_known=False,
        estimated_costs_exclude_unknown_reservations=True,
    )
