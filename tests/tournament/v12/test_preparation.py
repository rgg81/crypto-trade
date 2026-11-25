import ast
import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v12 import activation, native_qualification
from crypto_trade.tournament.v12.preparation import prepare
from crypto_trade.tournament.v12.reporting import joint_losses, performance
from crypto_trade.tournament.v12.status import research_status


def test_native_probe_contains_valid_source_and_preserves_continuation_checks():
    program = native_qualification._probe_program()
    tree = ast.parse(program)
    sources = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "source" for target in node.targets)
    ]
    source = ast.literal_eval(sources[0])
    ast.parse(source)
    assert "from t12sdk import Book" in source
    assert 'phase == "compact"' in program
    assert 'request("freeze"' in program and 'request("sealed_data")' in program
    assert '"T12_RELAY_CAPABILITY"' in program


def test_canary_uses_actual_host_engine_and_cash_withdraws_without_a_paid_vote(tmp_path):
    from crypto_trade.tournament.v12.frozen import run_checks

    host = native_qualification._host(tmp_path)
    registration = dict(
        hypothesis="Organizer null",
        falsifier="Cash qualifies",
        robustness=[dict(parameter=k, relative=0.2) for k in "abcd"],
        ablations=[dict(parameter=k, value=False) for k in "ef"],
    )
    host.preregister("canary-01", registration)
    source = tmp_path / "cash.py"
    source.write_text(
        "from t12sdk import Book\nclass Cash:\n def decide(self, ctx): return Book(())\n"
        "def build_strategy(configuration): return Cash()\n"
    )
    result = host.evaluate("canary-01", source, dict(a=10, b=10, c=10, d=10, e=True, f=True))
    assert result["status"] == "ineligible" and result["classification"] == "synthetic"

    def fail(*args):
        pytest.fail("the null canary triggered an unnecessary paid review")

    checks = run_checks(host, "canary-01", result["identity"], reviewer=fail)
    assert not checks["eligible_for_outer"]
    assert checks["withdrawal_reason"] == "main_failed_development"


def test_original_preparation_clock_is_not_reset(tmp_path, monkeypatch):
    monkeypatch.setattr("crypto_trade.tournament.v12.preparation.private_root", lambda p: p)
    from crypto_trade.tournament.v12.paths import exclusive

    monkeypatch.setattr(
        "crypto_trade.tournament.v12.preparation.exclusive",
        lambda path: exclusive(path, synthetic=True),
    )
    original = dict(
        first_request_observed_at="2026-11-01T22:04:34Z",
        exact_user_request_at=None,
        clock_note="First tool observation",
    )
    (tmp_path / "implementation-clock.json").write_text(json.dumps(original))
    first = prepare(tmp_path)
    assert first["edition_requested_at"] == original["first_request_observed_at"]
    assert first["original_request_at"] is None
    assert prepare(tmp_path) == first


def test_old_edition_launch_authority_cannot_activate_v12(tmp_path, monkeypatch):
    request = tmp_path / "request.json"
    request.write_text(json.dumps(dict(user_launch_authorized=True, user_words="Start V10")))
    release = SimpleNamespace(identity="v12", synthetic=False, limits=SimpleNamespace(rounds=2))
    monkeypatch.setattr(activation, "require_ready", lambda *a, **k: None)
    monkeypatch.setattr(activation, "private_root", lambda p: p)
    monkeypatch.setattr(activation, "artifact", lambda entry, **k: request)
    with pytest.raises(PermissionError, match="release-bound"):
        activation.authorize(
            release, tmp_path, request, dict.fromkeys(activation.ENGINE_POLICY.teams), 1
        )


def test_status_requires_provider_admission_linked_to_original_request(tmp_path):
    release = SimpleNamespace(root=tmp_path, synthetic=True, identity="release")
    database = tmp_path / "research.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE rounds(team,number,seconds,running,main,closed)")
        db.execute("CREATE TABLE requests(id,team,round,used)")
        db.execute("INSERT INTO rounds VALUES('team-01',1,0,123,NULL,0)")
    assert not research_status(release)["research_started"]
    folder = tmp_path / "admissions"
    folder.mkdir()
    receipt = dict(
        schema="top40-v12-admission-v1",
        classification="actual_executed",
        release="release",
        team="team-01",
        round=1,
        remaining_seconds=3599,
        provider=dict(transport_classification="actual_provider_transport", request_id="actual"),
    )
    (folder / "team-01-1.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="provider/budget"):
        research_status(release)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO requests VALUES('actual','team-01',1,NULL)")
    value = research_status(release)
    assert value["research_started"] and value["unknown_or_unsettled_requests"] == 1


def test_exposure_reports_include_cash_hours_and_constant_paths_have_json_nulls():
    index = pd.date_range("2026-10-26", periods=1, tz="UTC")
    exposure = pd.DataFrame(
        dict(time=[index[0] + pd.Timedelta(hours=1)], symbol=["FIXTURE"], weight=[1.0])
    )
    result = performance(
        pd.Series([0.0], index=index),
        start="2026-10-26T00:00:00Z",
        end="2026-10-27T00:00:00Z",
        cost=1.0,
        evidence_class="forward_paper",
        exposures=exposure,
    )
    assert result["exposure"]["average_gross"] == pytest.approx(1 / 24)
    joint = joint_losses(
        {"cash": pd.Series([0.0, 0.0], index=index.append(index + pd.Timedelta(days=1)))}
    )
    assert joint["return_correlation"]["cash"]["cash"] is None
    json.dumps(joint, allow_nan=False)


def test_deadline_selection_keeps_a_qualified_checkpoint_over_an_unchecked_later_main(tmp_path):
    from contextlib import contextmanager

    from crypto_trade.tournament.v9.artifacts import digest
    from crypto_trade.tournament.v12.coordinator import ResearchCoordinator

    @contextmanager
    def transaction():
        yield SimpleNamespace(
            execute=lambda *a: SimpleNamespace(
                fetchall=lambda: [dict(identity=k) for k in ("qualified", "later")]
            )
        )

    service = SimpleNamespace(
        root=tmp_path,
        number=1,
        organizer=SimpleNamespace(release=SimpleNamespace(identity="release")),
        ledger=SimpleNamespace(transaction=transaction),
        result=lambda team, key: dict(
            status="development_pass",
            qualification=dict(score=1 if key == "qualified" else 100, drawdown=0.01),
        ),
    )
    path = tmp_path / "frozen/team-01/qualified/checks.json"
    path.parent.mkdir(parents=True)
    checks = dict(binding=dict(main="qualified", release="release"), eligible_for_outer=True)
    checks["result_identity"] = digest(checks)
    path.write_text(json.dumps(checks))
    coordinator = object.__new__(ResearchCoordinator)
    coordinator.service = service
    assert coordinator._last_main("team-01") == dict(identity="qualified")


def test_inventory_bootstrap_pins_the_raw_registry_without_provider_inference(
    tmp_path, monkeypatch
):
    from crypto_trade.tournament.v9.artifacts import digest
    from crypto_trade.tournament.v9.policy import policy_sha256
    from crypto_trade.tournament.v12.policy import ENGINE_POLICY
    from crypto_trade.tournament.v12.release import artifact
    from crypto_trade.tournament.v12.service import file_entry

    pin = tmp_path / "toolchain.json"
    record = dict(tool_inventory_sha256=None, cli=dict(path="cli"), venv=dict(path="venv"))
    pin.write_text(json.dumps(record))
    actual = [dict(type="function", name="synthetic_native_tool")]
    killed = []

    class Handle:
        def events(self, **kwargs):
            yield dict(type="synthetic_capture_ready")

        def poll(self):
            return None if not killed else 0

        def kill(self):
            killed.append(True)

        def wait(self, **kwargs):
            return 0

        def receipt(self):
            import dataclasses

            @dataclasses.dataclass
            class Receipt:
                provider_inference: bool = False

            return Receipt()

    def launch(*args, **kwargs):
        assert kwargs["inventory_capture"] and kwargs["confinement_probe"]
        kwargs["inventory_capture"].write_text(
            json.dumps(
                dict(
                    schema="top40-v9-native-inventory-capture-v1",
                    policy=policy_sha256(ENGINE_POLICY),
                    provider_inference=False,
                    toolchain_sha256=file_entry(pin)["sha256"],
                    runtime_tools=actual,
                    tool_inventory_sha256=digest(actual),
                    offered_tools_sha256=digest(actual),
                )
            )
        )
        return Handle()

    monkeypatch.setattr(native_qualification.runtime, "launch", launch)
    monkeypatch.setattr(native_qualification, "artifact", lambda e: artifact(e, synthetic=True))
    account = SimpleNamespace(
        **dict.fromkeys(
            ("start_segment", "write_public", "heartbeat", "end_segment"), lambda *a, **k: None
        )
    )
    spec = SimpleNamespace(
        team="canary-01", binds=[SimpleNamespace(target="/clock", source=tmp_path)]
    )
    updated = native_qualification._inventory(spec, record, pin, account, tmp_path)
    assert killed and updated["tool_inventory_sha256"] == digest(actual)
    assert json.loads((tmp_path / "toolchain-before-inventory.json").read_text()) == record
    assert json.loads(pin.read_text()) == updated


def test_failed_provider_canary_returns_a_failed_cli_status(capsys, monkeypatch):
    from crypto_trade.tournament.v12.__main__ import main

    monkeypatch.setattr(native_qualification, "qualify", lambda **kwargs: dict(passed=False))
    assert (
        main(["qualify-provider", "--out", "/tmp/not-executed", "--toolchain", "/tmp/no-pin"]) == 2
    )
    assert json.loads(capsys.readouterr().out)["passed"] is False
