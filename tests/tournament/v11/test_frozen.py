from types import SimpleNamespace

import pytest
from tests.tournament.v10.test_frozen import frozen as shared_fixture

from crypto_trade.tournament.v11.frozen import run_checks


@pytest.fixture
def frozen(tmp_path):
    value = shared_fixture.__wrapped__(tmp_path)
    value.host.number = 1
    value.host.organizer.release.plan.warmup_start = (
        value.host.organizer.release.plan.training.bounds[0]
    )
    return value


def test_complete_checks_are_reused_when_checkpoint_becomes_final(frozen):
    begun, finalized = [], []
    frozen.host.organizer.ledger = SimpleNamespace(
        checkpoint_main=lambda *args: begun.append(args),
    )
    frozen.host.freeze = lambda *args: finalized.append(args)
    first = run_checks(
        frozen.host,
        "team-01",
        "main",
        final=False,
        reviewer=frozen.reviewer,
        verifier=frozen.verifier,
    )
    assert first["eligible_for_outer"] and len(begun) == 1 and not finalized
    assert frozen.calls == ["robustness"] * 4 + ["ablation"] * 2

    def fail(*a, **k):
        pytest.fail("final freeze repeated the qualified checkpoint")

    frozen.host.evaluate = fail
    second = run_checks(frozen.host, "team-01", "main", reviewer=fail, verifier=fail)
    assert second == first and len(finalized) == 1


def test_failed_development_does_not_call_a_paid_reviewer(frozen):
    frozen.main["status"] = "ineligible"

    def fail(*args):
        pytest.fail("a known failed candidate started a paid review")

    result = run_checks(frozen.host, "team-01", "main", reviewer=fail)
    assert result["withdrawal_reason"] == "main_failed_development"
    assert not result["eligible_for_outer"]


def test_default_control_review_pins_v11_max_and_retains_provider_events(frozen, monkeypatch):
    def review(prompt, **kwargs):
        assert kwargs["policy"].edition == "top40-v11"
        assert kwargs["policy"].agents.organizer_effort == "max"
        assert kwargs["max_output_tokens"] == 65536 and kwargs["timeout"] == 600
        kwargs["event_sink"](dict(type="synthetic_review_event"))
        return frozen.reviewer(prompt)

    monkeypatch.setattr("crypto_trade.tournament.v11.frozen.review", review)
    result = run_checks(frozen.host, "team-01", "main", verifier=frozen.verifier)
    assert result["eligible_for_outer"]
    path = frozen.host.root / "frozen/team-01/main/control-review-events.jsonl"
    assert "synthetic_review_event" in path.read_text()
