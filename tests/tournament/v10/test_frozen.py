import hashlib
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.qualification import Qualification
from crypto_trade.tournament.v9.responses_review import ReviewError
from crypto_trade.tournament.v10.frozen import run_checks


@pytest.fixture
def frozen(tmp_path):
    configuration = dict(a=10, b=10, c=10, d=10, e=True, f=True)
    specification = dict(
        robustness=[dict(parameter=key, relative=0.2) for key in "abcd"],
        ablations=[dict(parameter=key, value=False) for key in "ef"],
    )
    source = tmp_path / "bundles/main/strategy.py"
    source.parent.mkdir(parents=True)
    source.write_text("# Organizer-only control-flow fixture\n")
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    qualification = Qualification(
        "team-01", sha, "development_pass", (), 1.0, 0.01, 0.0, 2.0
    ).as_dict()
    main = dict(
        identity="main",
        status="development_pass",
        source_sha256=sha,
        configuration=configuration,
        qualification=qualification,
        bundle="main",
    )
    results = dict(main=main)
    calls = []

    def evaluate(team, source, configuration, *, kind, automatic):
        assert team == "team-01" and automatic
        identity = digest(configuration)
        calls.append(kind)
        report = dict(identity=identity, qualification=qualification)
        results[identity] = report
        return report

    plan = SimpleNamespace(
        inner=SimpleNamespace(
            bounds=(pd.Timestamp("2020-01-06", tz="UTC"), pd.Timestamp("2020-02-03", tz="UTC"))
        ),
        training=SimpleNamespace(bounds=(pd.Timestamp("2019-01-07", tz="UTC"), None)),
        outcome_horizon_days=3,
    )
    organizer = SimpleNamespace(
        _current=lambda: None,
        _path=lambda *parts: tmp_path.joinpath(*parts),
        store=object(),
        release=SimpleNamespace(identity="a" * 64, implementation="b" * 64, plan=plan),
    )
    host = SimpleNamespace(
        root=tmp_path,
        synthetic=True,
        organizer=organizer,
        freeze=lambda *a: None,
        result=lambda team, identity: results[identity],
        ledger=SimpleNamespace(registration=lambda team: specification),
        evaluate=evaluate,
        worker_for=lambda *a: object(),
    )

    def reviewer(prompt):
        result = dict(
            approved=True,
            findings=[],
            controls=[
                dict(parameter=key, evidence="Organizer fixture evidence") for key in "abcdef"
            ],
        )
        return json.dumps(result), dict(
            model="gpt-6.1-sol", effort="max", tools=[], response_id="fixture"
        )

    def verifier(*args, **kwargs):
        assert kwargs["horizon_days"] == 3
        assert not kwargs["require_confinement"]
        return dict(passed=True)

    return SimpleNamespace(host=host, main=main, calls=calls, reviewer=reviewer, verifier=verifier)


def test_all_frozen_checks_execute_and_exact_cache_avoids_new_votes_or_replays(frozen):
    result = run_checks(
        frozen.host, "team-01", "main", reviewer=frozen.reviewer, verifier=frozen.verifier
    )
    assert result["eligible_for_outer"]
    assert frozen.calls == ["robustness"] * 4 + ["ablation"] * 2
    assert len(set(result["diagnostics"])) == 6

    def fail(*a, **kw):
        pytest.fail("cache repeated a review or evaluation")

    frozen.host.evaluate = fail
    assert run_checks(frozen.host, "team-01", "main", reviewer=fail, verifier=fail) == result
    from pathlib import Path

    Path(result["artifacts"][-1]["path"]).write_text("changed")
    with pytest.raises(ValueError, match="digest"):
        run_checks(frozen.host, "team-01", "main", reviewer=fail, verifier=fail)


def test_ineligible_main_withdraws_without_paid_control_review(frozen):
    frozen.main["status"] = "ineligible"

    def fail(*a, **kw):
        pytest.fail("reviewed a main that already failed development")

    result = run_checks(frozen.host, "team-01", "main", reviewer=fail, verifier=fail)
    assert not result["eligible_for_outer"]
    assert result["withdrawal_reason"] == "main_failed_development"
    assert not frozen.calls


def test_incomplete_control_review_is_retained_and_never_automatically_repeated(frozen):
    calls = []

    def reviewer(prompt):
        calls.append(prompt)
        raise ReviewError(
            "fixture timeout",
            receipt=dict(usage=dict(input_tokens=12, output_tokens=3, total_tokens=15)),
        )

    with pytest.raises(ReviewError):
        run_checks(frozen.host, "team-01", "main", reviewer=reviewer)
    with pytest.raises(ValueError, match="reconciliation"):
        run_checks(frozen.host, "team-01", "main", reviewer=reviewer)
    assert len(calls) == 1
    receipt = json.loads((frozen.host.root / "control-audit-attempts/team-01/0.json").read_text())
    assert receipt["provider_failure"]["usage"]["total_tokens"] == 15
    assert receipt["usage_unknown"] is False
