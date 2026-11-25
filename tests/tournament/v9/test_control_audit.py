"""Organizer-only response/cache contract checks; no provider or participant run."""

import json

import pytest
from tests.tournament.v9.test_host_and_workflow import service

from crypto_trade.tournament.v9 import control_audit, coordinator
from crypto_trade.tournament.v9.artifacts import atomic_json

TEAM = "team-01"


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    host, rules, _ = service(tmp_path, monkeypatch)
    source = tmp_path / "synthetic.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    main = host.evaluate(TEAM, source, dict(horizon=100, span=100, componentA=1, componentB=1))
    host.freeze(TEAM, main["identity"])
    result = dict(
        approved=True,
        findings=[],
        controls=[
            dict(parameter=rule["parameter"], evidence="Synthetic active-code evidence")
            for rule in rules["robustness"] + rules["ablations"]
        ],
    )
    provider = dict(model="gpt-6.1-sol", effort="max", tools=[], response_id="synthetic-response")
    return host, main["identity"], result, provider


def paths(host):
    return (
        host.root / "control-audits" / (TEAM + ".json"),
        host.root / "control-audit-attempts" / TEAM / "0.json",
    )


def invalid(result, provider, change):
    if change == "positive_with_findings":
        result["findings"] = ["Synthetic observation"]
    elif change == "negative_without_findings":
        result["approved"] = False
    elif change == "findings_not_list":
        result["findings"] = "Synthetic defect"
    elif change == "blank_finding":
        result.update(approved=False, findings=[" "])
    elif change == "evidence_not_text":
        result["controls"][0]["evidence"] = True
    elif change == "extra_control_field":
        result["controls"][0]["unreviewed"] = True
    elif change == "response_id_not_text":
        provider["response_id"] = True
    elif change == "wrong_effort":
        provider["effort"] = "low"
    else:
        raise AssertionError(change)


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("location", ["final", "attempt"])
def test_first_consistent_verdict_is_final_and_valid_cache_never_revotes(
    frozen, approved, location
):
    host, identity, result, provider = frozen
    result.update(approved=approved, findings=[] if approved else ["Synthetic blocking defect"])
    calls = []

    def reviewer(prompt):
        calls.append(prompt)
        assert len(calls) == 1
        return json.dumps(result), provider

    receipt = control_audit.review_frozen_controls(host, TEAM, identity, reviewer=reviewer)
    final, attempt = paths(host)
    if location == "attempt":
        final.unlink()  # Temporary fixture: recover a valid persisted review without a new call.
    before = {path: path.read_bytes() for path in (final, attempt) if path.exists()}
    assert receipt["result"] == result
    assert control_audit.review_frozen_controls(host, TEAM, identity, reviewer=reviewer) == receipt
    assert all(path.read_bytes() == content for path, content in before.items())
    assert len(calls) == 1
    assert sorted(p.name for p in attempt.parent.iterdir()) == ["0.json"]


@pytest.mark.parametrize(
    "change",
    [
        "positive_with_findings",
        "negative_without_findings",
        "findings_not_list",
        "blank_finding",
        "evidence_not_text",
        "extra_control_field",
        "response_id_not_text",
        "wrong_effort",
    ],
)
@pytest.mark.parametrize("location", ["fresh", "final", "attempt"])
def test_same_strict_contract_applies_to_fresh_and_preserved_cached_records(
    frozen, change, location
):
    host, identity, result, provider = frozen
    final, attempt = paths(host)
    if location != "fresh":
        control_audit.review_frozen_controls(
            host, TEAM, identity, reviewer=lambda prompt: (json.dumps(result), provider)
        )
    invalid(result, provider, change)
    if location == "final":
        cached = json.loads(final.read_text())
        cached.update(result=result, provider=provider)
        atomic_json(final, cached)
    elif location == "attempt":
        cached = json.loads(attempt.read_text())
        cached.update(text=json.dumps(result), provider=provider)
        atomic_json(attempt, cached)
        final.unlink()  # Temporary fixture: replay only a persisted attempt, never a real audit.
    before = (
        {path: path.read_bytes() for path in attempt.parent.glob("*.json")}
        if attempt.parent.exists()
        else {}
    )
    if final.exists():
        before[final] = final.read_bytes()
    calls = []

    def reviewer(prompt):
        calls.append(prompt)
        return json.dumps(result), provider

    with pytest.raises(ValueError):
        control_audit.review_frozen_controls(host, TEAM, identity, reviewer=reviewer)
    assert len(calls) == (3 if location == "fresh" else 0)
    assert all(path.read_bytes() == content for path, content in before.items())
    if location == "fresh":
        assert not final.exists()
        attempts = sorted(attempt.parent.glob("*.json"))
        assert [path.name for path in attempts] == ["0.json", "1.json", "2.json"]
        assert all(json.loads(path.read_text())["text"] == json.dumps(result) for path in attempts)
    elif location == "attempt":
        assert not final.exists()
        assert sorted(p.name for p in attempt.parent.iterdir()) == ["0.json"]


def test_fresh_malformed_response_can_retry_but_valid_negative_stops_the_bound(frozen):
    host, identity, result, provider = frozen
    calls = []

    def reviewer(prompt):
        calls.append(prompt)
        return (
            "not JSON"
            if len(calls) == 1
            else json.dumps(dict(result, approved=False, findings=["Synthetic blocking defect"])),
            provider,
        )

    receipt = control_audit.review_frozen_controls(host, TEAM, identity, reviewer=reviewer)
    assert receipt["result"]["approved"] is False
    assert len(calls) == 2
    _, attempt = paths(host)
    assert json.loads(attempt.read_text())["text"] == "not JSON"
    assert sorted(p.name for p in attempt.parent.iterdir()) == ["0.json", "1.json"]


@pytest.mark.parametrize("location", ["final", "attempt"])
def test_foreign_cache_binding_fails_without_reviewer_or_cache_rewrite(frozen, location):
    host, identity, result, provider = frozen
    control_audit.review_frozen_controls(
        host, TEAM, identity, reviewer=lambda prompt: (json.dumps(result), provider)
    )
    final, attempt = paths(host)
    target = final if location == "final" else attempt
    cached = json.loads(target.read_text())
    cached["binding"]["implementation"] = "foreign-source"
    atomic_json(target, cached)
    if location == "attempt":
        final.unlink()
    before = target.read_bytes()

    def forbidden(prompt):
        raise AssertionError("a cached identity mismatch cannot request a new verdict")

    with pytest.raises(ValueError, match="identity"):
        control_audit.review_frozen_controls(host, TEAM, identity, reviewer=forbidden)
    assert target.read_bytes() == before


def test_consistent_blocking_audit_still_withdraws_before_diagnostic_evaluations(
    frozen, tmp_path, monkeypatch
):
    host, identity, result, provider = frozen
    result.update(approved=False, findings=["Synthetic unresolved blocking defect"])

    def review(service, team, main):
        return control_audit.review_frozen_controls(
            service, team, main, reviewer=lambda prompt: (json.dumps(result), provider)
        )

    def forbidden(*args):
        raise AssertionError("a blocking finding cannot authorize diagnostics")

    monkeypatch.setattr(host, "freeze_and_check", forbidden)
    runner = coordinator.ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        control_reviewer=review,
    )
    held = host.ledger.status(TEAM)
    state = runner._frozen_checks(TEAM, held, {}, host.root / "sessions" / (TEAM + ".json"))
    assert state["status"] == "withdrawn_control_audit"
    assert host.ledger.status(TEAM)["frozen"] is True
    assert host.ledger.status(TEAM)["configurations"] == {"main": 1}
