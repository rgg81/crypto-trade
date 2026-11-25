import copy
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v14.evidence import _write_once
from crypto_trade.tournament.v14.review import (
    IMPLEMENTATION_CHECKS,
    REVIEWER,
    _deadline_error,
    _process_identity,
    _retained_usage,
    _supervised_provider,
    closed_request_usage,
    implementation_inventory,
    qualify_release,
    reviewers_for,
)


def descriptor(path):
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def implementation_record(root, *, findings=None):
    root.mkdir()
    binding = dict(
        design="a" * 64, data="b" * 64, implementation="c" * 64, classification="synthetic"
    )
    closure = root / "closure.json"
    closure.write_text(json.dumps(dict(synthetic_engineering_fixture=True)))
    findings = findings or []
    inventory = implementation_inventory()
    raw = dict(
        session="independent-review-session",
        reviewer=REVIEWER,
        binding=binding,
        source_inventory=inventory,
        analysis="Fixture independent substantive review.",
        findings=findings,
    )
    _write_once(root, "independent-review/raw.json", raw)
    now = datetime.now(UTC).isoformat()
    value = dict(
        schema="top40-v14-implementation-review-v1",
        binding=binding,
        reviewer=REVIEWER,
        session=raw["session"],
        implementation_sessions=["engineering-session"],
        source_inventory=inventory,
        started_at=now,
        completed_at=now,
        raw_review=descriptor(root / "independent-review/raw.json"),
        findings=findings,
        checks={
            name: dict(
                status="passed",
                explanation="Fixture concrete closure.",
                evidence=[descriptor(closure)],
            )
            for name in IMPLEMENTATION_CHECKS
        },
    )
    _write_once(root, "independent-review/review.json", value)
    _write_once(root, "qualified/software.json", dict(status="passed"))
    return SimpleNamespace(root=root, binding=binding, synthetic=True), value


def test_release_review_requires_independent_current_source_and_material_closure(
    tmp_path, monkeypatch
):
    # Route authentication is tested separately; isolate substantive review validation here.
    monkeypatch.setattr("crypto_trade.tournament.v14.release._verify_route", lambda *_: None)
    release, value = implementation_record(tmp_path / "review")
    assert qualify_release(release)["status"] == "passed"
    path = release.root / "independent-review/review.json"
    changed = copy.deepcopy(value)
    changed["session"] = changed["implementation_sessions"][0]
    path.chmod(0o600)
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="independent"):
        qualify_release(release)
    changed = copy.deepcopy(value)
    changed["source_inventory"][next(iter(changed["source_inventory"]))] = "d" * 64
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="current reviewed source"):
        qualify_release(release)
    release, _ = implementation_record(
        tmp_path / "material",
        findings=[
            dict(
                id="boundary",
                severity="high",
                finding="Fixture unresolved trust boundary.",
                disposition="accepted",
                evidence=[],
            )
        ],
    )
    result = qualify_release(release)
    assert result["status"] == "failed"
    assert result["unresolved_findings"] == ["boundary"]


class Ledger:
    teams = ("team-01", "team-02")

    def __init__(self):
        self.reservations, self.settlements, self.unknown = [], [], []
        self.stops = []

    def check_active(self, *_):
        pass

    def reserve_inference(self, *args, **kwargs):
        self.reservations.append((args, kwargs))

    def settle_inference(self, *args, **kwargs):
        self.settlements.append((args, kwargs))

    def mark_unknown(self, request):
        self.unknown.append(request)

    def stop(self, *args):
        self.stops.append(args)


def deadline_check(seconds=30):
    deadline = time.monotonic() + seconds

    def check(*, force=False):
        if time.monotonic() >= deadline:
            raise _deadline_error("fixture original active deadline expired")

    check.deadline = deadline
    return check


def review_service(
    tmp_path,
    monkeypatch,
    *,
    unknown=False,
    team="team-01",
    number=1,
    remaining_seconds=30,
    process_mode=None,
):
    import crypto_trade.tournament.v14.review as module

    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "source.py"
    source.write_text("def fixture(): return None\n")
    bundle = dict(
        source=source,
        source_identity=hashlib.sha256(source.read_bytes()).hexdigest(),
        configuration={},
        configuration_identity=digest({}),
    )
    binding = dict(
        design="a" * 64,
        source=bundle["source_identity"],
        configuration=bundle["configuration_identity"],
        data="b" * 64,
        implementation="c" * 64,
        classification="synthetic",
    )
    registration = dict(
        components=[
            dict(
                id="forecast",
                tests=[
                    dict(
                        id="ablation",
                        control=dict(
                            source=bundle["source_identity"],
                            configuration=bundle["configuration_identity"],
                        ),
                    )
                ],
            )
        ]
    )
    ledger = Ledger()
    service = SimpleNamespace(
        synthetic=False,
        root=tmp_path,
        ledger=ledger,
        _current=lambda: None,
        _cancellation=lambda *_: deadline_check(remaining_seconds),
        design=dict(
            research_budget=dict(
                request_input_token_bound=1_000_000,
                request_output_token_bound=8192,
                active_seconds_per_round=3600,
            ),
            evidence_policy={},
        ),
        policy=SimpleNamespace(
            agents=SimpleNamespace(
                model="deepseek-flash", organizer_effort="max", mode=process_mode,
                review_attempts=3,
            ),
        ),
    )
    monkeypatch.setattr(module, "private_root", lambda path, **_: Path(path).resolve())
    monkeypatch.setattr(module, "_registry", lambda *_: (tmp_path, dict(registration=registration)))
    monkeypatch.setattr(module, "_executed", lambda *_: dict(host_fixture_measurement=True))
    result = dict(
        schema="top40-v14-evidence-review-v1",
        binding=binding,
        registration=digest(registration),
        kind="economic",
        status="passed",
        findings=[],
        components=dict(forecast="Traced actual source, matched control and measurements."),
        reviewer=REVIEWER,
    )

    def provider(root, **kwargs):
        original = json.loads((root / "request.json").read_text())
        assert original["deadline_monotonic"] == kwargs["check"].deadline
        assert 0 < kwargs["check"].deadline - time.monotonic() <= remaining_seconds
        prompt = original["prompt"]
        request = json.loads(prompt)
        assert request["main"]["source"] == source.read_text()
        assert request["comparators"]["ablation"]["source_sha256"] == binding["source"]
        assert kwargs["maximum_output"] == 8192
        (root / "events.jsonl").write_text(json.dumps(dict(type="fixture-provider-event")) + "\n")
        if unknown:
            raise OSError("fixture transport closed before complete usage")
        text, receipt = (
            json.dumps(result),
            dict(
                usage=dict(input_tokens=200, output_tokens=30),
                model="deepseek-flash",
                cost_known=False,
            ),
        )
        _write_once(
            root,
            "response.json",
            dict(
                text=text,
                receipt=receipt,
                request=digest(original),
                completed_at=datetime.now(UTC).isoformat(),
                cost_known=False,
            ),
        )
        return text, receipt

    monkeypatch.setattr(module, "_supervised_provider", provider)
    callbacks = reviewers_for(
        service,
        team=team,
        number=number,
        binding=binding,
        registry=tmp_path / "registry",
        main=bundle,
        comparators=dict(ablation=bundle),
    )
    return callbacks, registration, ledger


def test_actual_reviewer_factory_meters_known_usage_and_retains_raw_evidence(tmp_path, monkeypatch):
    callbacks, registration, ledger = review_service(tmp_path, monkeypatch)
    assert not ledger.reservations
    result = callbacks["economic"](registration)
    assert result["reviewer"] == REVIEWER
    assert len(ledger.reservations) == len(ledger.settlements) == 1
    assert not ledger.unknown
    raw = tmp_path / "registry/provider-reviews/economic"
    assert (raw / "events.jsonl").read_text()
    assert not json.loads((raw / "response.json").read_text())["cost_known"]
    request = json.loads((raw / "request.json").read_text())
    assert request["team"] == "team-01" and request["round"] == 1
    # A second call must not collide on the preserved O_EXCL request: the closed attempt is
    # archived under its own name and the retry takes a fresh admitted request identity.
    callbacks["economic"](registration)
    archived = tmp_path / "registry/provider-reviews/economic-attempt-1"
    assert (archived / "request.json").exists()
    retried = json.loads((raw / "request.json").read_text())
    assert retried["id"] != request["id"] and retried["id"].endswith("-a2")
    assert len(ledger.reservations) == len(ledger.settlements) == 2


def test_unparseable_review_is_retried_and_the_verdict_reaches_the_participant(
    tmp_path, monkeypatch
):
    """A malformed first completion must not cost the round its feedback.

    The live failure was a reviewer that omitted a closing quote inside a JSON string. No
    parser can recover that document, so the host retries with a fresh admitted identity and
    the second attempt's verdict is what the participant receives.
    """
    import crypto_trade.tournament.v14.review as module

    callbacks, registration, ledger = review_service(tmp_path, monkeypatch)
    original = module._supervised_provider
    seen = []

    def flaky(root, **kwargs):
        text, receipt = original(root, **kwargs)
        seen.append(root)
        if len(seen) == 1:
            stored = json.loads((root / "response.json").read_text())
            malformed = text.replace('"findings": []', '"findings": ["truncated')
            stored["text"] = malformed
            (root / "response.json").unlink()
            module._write_once(root, "response.json", stored)
            return malformed, receipt
        return text, receipt

    monkeypatch.setattr(module, "_supervised_provider", flaky)
    result = callbacks["economic"](registration)
    assert result["status"] == "passed"
    assert len(seen) == 2
    # The first attempt is preserved verbatim; the retry decided.
    archived = tmp_path / "registry/provider-reviews/economic-attempt-1"
    assert (archived / "response.json").exists()
    assert len(ledger.reservations) == len(ledger.settlements) == 2


def test_review_transport_failure_preserves_unknown_reservation(tmp_path, monkeypatch):
    callbacks, registration, ledger = review_service(tmp_path, monkeypatch, unknown=True)
    with pytest.raises(OSError):
        callbacks["economic"](registration)
    assert len(ledger.reservations) == len(ledger.unknown) == 1
    assert not ledger.settlements
    failure = json.loads((tmp_path / "registry/provider-reviews/economic/failed.json").read_text())
    assert not failure["usage_settled"] and not failure["cost_known"]


def test_ambiguous_provider_json_is_rejected_after_settling_known_usage(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.review as module

    callbacks, registration, ledger = review_service(tmp_path, monkeypatch)
    original = module._supervised_provider

    def ambiguous(*args, **kwargs):
        text, receipt = original(*args, **kwargs)
        return text.replace('"status": "passed"', '"status": "failed", "status": "passed"'), receipt

    monkeypatch.setattr(module, "_supervised_provider", ambiguous)
    with pytest.raises(ValueError, match="duplicate review JSON key"):
        callbacks["economic"](registration)
    assert len(ledger.settlements) == 1 and not ledger.unknown


def test_identical_review_prompts_keep_distinct_team_and_round_request_identities(
    tmp_path, monkeypatch
):
    identities, prompts = [], []
    for team, number in (("team-01", 1), ("team-02", 1), ("team-01", 2)):
        root = tmp_path / (team + "-" + str(number))
        callbacks, registration, ledger = review_service(
            root, monkeypatch, team=team, number=number
        )
        callbacks["economic"](registration)
        request = json.loads((root / "registry/provider-reviews/economic/request.json").read_text())
        identities.append(request["id"])
        prompts.append(request["prompt"])
        assert len(request["id"]) <= 128
        assert ledger.reservations[0][0][:2] == (team, number)
    assert len(set(prompts)) == 1
    assert len(set(identities)) == 3


def fixture_provider_process(root, policy, deadline, maximum_output):
    """A real child process with no network, deliberately ignoring the parent's deadline."""
    root = Path(root)
    request = json.loads((root / "request.json").read_text())
    usage = dict(input_tokens=200, output_tokens=30, total_tokens=230)
    event = dict(
        type="response.completed",
        response=dict(
            id="fixture-response", model="deepseek-flash", reasoning=dict(effort="max"), usage=usage
        ),
    )
    with (root / "events.jsonl").open("xb") as events:
        if policy.mode in ("terminal_stall", "complete"):
            events.write((json.dumps(event) + "\n").encode())
            events.flush()
            os.fsync(events.fileno())
        if policy.mode == "complete":
            _write_once(
                root,
                "response.json",
                dict(
                    text="{}",
                    request=digest(request),
                    receipt=dict(model="deepseek-flash", effort="max", usage=usage, cost_known=False),
                    completed_monotonic=time.monotonic(),
                    completed_at=datetime.now(UTC).isoformat(),
                ),
            )
            return
        while True:
            if policy.mode == "heartbeat":
                events.write(b'{"type":"fixture-heartbeat"}\n')
                events.flush()
                os.fsync(events.fileno())
            time.sleep(0.01)


def process_request(check):
    return dict(
        schema="top40-v14-review-request-v1",
        id="fixture",
        prompt="{}",
        team="team-01",
        round=1,
        binding=dict(classification="synthetic"),
        deadline_monotonic=check.deadline,
    )


@pytest.mark.parametrize("mode", ["heartbeat", "silent", "terminal_stall"])
def test_process_supervisor_enforces_original_deadline_despite_heartbeats_or_silence(
    tmp_path, monkeypatch, mode
):
    import crypto_trade.tournament.v14.review as module

    monkeypatch.setattr(module, "_provider_child", fixture_provider_process)
    check = deadline_check(3)
    request = process_request(check)
    _write_once(tmp_path, "request.json", request)
    started = time.monotonic()
    with pytest.raises(BudgetExceeded) as stopped:
        _supervised_provider(
            tmp_path, policy=SimpleNamespace(mode=mode), check=check, maximum_output=8192
        )
    assert stopped.value.deadline_expired
    assert time.monotonic() - started < 4.5
    closed = json.loads((tmp_path / "process-closed.json").read_text())
    assert closed["closed"] and closed["deadline_exceeded"]
    with pytest.raises(ProcessLookupError):
        os.kill(closed["pid"], 0)
    if mode == "heartbeat":
        assert b"fixture-heartbeat" in (tmp_path / "events.jsonl").read_bytes()
    retained = _retained_usage(tmp_path, request)
    assert (retained is not None) == (mode == "terminal_stall")
    if retained:
        assert retained["usage"] == dict(input_tokens=200, output_tokens=30, total_tokens=230)
    proof = closed_request_usage(
        tmp_path, request_id="fixture", binding=request["binding"], team="team-01", number=1
    )
    assert (proof["usage"] is not None) == (mode == "terminal_stall")
    assert proof["billing_only"] and not proof["feedback_authorized"]


def test_completed_process_returns_only_before_the_original_deadline(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.review as module

    monkeypatch.setattr(module, "_provider_child", fixture_provider_process)
    check = deadline_check(5)
    _write_once(tmp_path, "request.json", dict(id="fixture", prompt="{}"))
    text, receipt = _supervised_provider(
        tmp_path, policy=SimpleNamespace(mode="complete"), check=check, maximum_output=8192
    )
    assert text == "{}" and receipt["usage"]["total_tokens"] == 230
    assert not json.loads((tmp_path / "process-closed.json").read_text())["deadline_exceeded"]


def test_budget_expiry_charges_genuine_late_usage_and_stops_without_feedback(tmp_path, monkeypatch):
    import crypto_trade.tournament.v14.review as module

    callbacks, registration, ledger = review_service(tmp_path, monkeypatch)

    def expired(root, **_):
        (root / "events.jsonl").write_text(
            json.dumps(
                dict(
                    type="response.completed",
                    response=dict(
                        id="fixture-response",
                        model="deepseek-flash",
                        usage=dict(input_tokens=200, output_tokens=30, total_tokens=230),
                    ),
                )
            )
            + "\n"
        )
        raise _deadline_error("fixture original budget exhausted")

    monkeypatch.setattr(module, "_supervised_provider", expired)
    with pytest.raises(BudgetExceeded):
        callbacks["economic"](registration)
    assert len(ledger.settlements) == len(ledger.stops) == 1
    assert not ledger.unknown
    failure = json.loads((tmp_path / "registry/provider-reviews/economic/failed.json").read_text())
    assert failure["deadline_exceeded"] and failure["usage_settled"]
    assert not (tmp_path / "registry/reviews/economic.json").exists()


def test_review_inventory_covers_retained_runtime_and_abi_changes(tmp_path, monkeypatch):
    from crypto_trade.tournament.v14.runtime import ROOT

    inventory = implementation_inventory()
    required = (
        "broker",
        "codex_rpc",
        "context",
        "coupled",
        "engine",
        "host",
        "ipc_mailbox",
        "jail",
        "native_qualification",
        "runtime",
        "source_review",
        "training",
        "verification",
    )
    assert all("src/crypto_trade/tournament/v9/" + name + ".py" in inventory for name in required)
    assert "src/crypto_trade/tournament/v9/sdk/client.py" in inventory
    assert "uv.lock" in inventory and "pyproject.toml" in inventory
    assert "tournament/top40-v14/PARTICIPANT-RULES.md" in inventory
    release, _ = implementation_record(tmp_path / "reviewed")
    original = Path.read_bytes
    target = ROOT / "src/crypto_trade/tournament/v9/broker.py"
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda path: original(path) + (b"\n# fixture change" if path == target else b""),
    )
    with pytest.raises(ValueError, match="current reviewed source"):
        qualify_release(release)


def test_silent_review_deadline_retains_full_unknown_reservation_and_original_clock(
    tmp_path, monkeypatch
):
    import crypto_trade.tournament.v14.review as module

    callbacks, registration, ledger = review_service(
        tmp_path, monkeypatch, remaining_seconds=3, process_mode="silent"
    )
    monkeypatch.setattr(module, "_provider_child", fixture_provider_process)
    monkeypatch.setattr(module, "_supervised_provider", _supervised_provider)
    started = time.monotonic()
    with pytest.raises(BudgetExceeded):
        callbacks["economic"](registration)
    assert time.monotonic() - started < 4.5
    assert len(ledger.reservations) == len(ledger.unknown) == len(ledger.stops) == 1
    assert not ledger.settlements
    args, reservation = ledger.reservations[0]
    assert ledger.unknown[0] == args[2]
    assert reservation["input_bound"] + reservation["maximum_output"] > 8192
    root = tmp_path / "registry/provider-reviews/economic"
    request = json.loads((root / "request.json").read_text())
    assert request["deadline_monotonic"] - started <= 3.01
    failure = json.loads((root / "failed.json").read_text())
    assert failure["deadline_exceeded"] and not failure["usage_settled"]


def test_closed_request_does_not_trust_a_claimed_dead_live_process(tmp_path):
    check = deadline_check()
    request = process_request(check)
    _write_once(tmp_path, "request.json", request)
    identity = _process_identity(os.getpid())
    _write_once(
        tmp_path,
        "process.json",
        dict(
            schema="top40-v14-review-process-v1",
            pid=os.getpid(),
            identity=identity,
            request=digest(request),
            deadline_monotonic=check.deadline,
        ),
    )
    _write_once(
        tmp_path,
        "process-closed.json",
        dict(
            schema="top40-v14-review-process-closed-v1",
            pid=os.getpid(),
            identity=identity,
            request=digest(request),
            closed=True,
        ),
    )
    with pytest.raises(PermissionError, match="still alive"):
        closed_request_usage(
            tmp_path, request_id="fixture", binding=request["binding"], team="team-01", number=1
        )
