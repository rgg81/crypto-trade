import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.sdk import client as retained_client
from crypto_trade.tournament.v9.source_review import review
from crypto_trade.tournament.v14.export import export_kit, verify_kit
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.synthetic import fixture_design
from crypto_trade.tournament.v14.transport import RESPONSE_COMPLETION_ALLOWANCE_SECONDS


def test_v14_kit_is_git_free_compiles_and_has_its_actual_client(tmp_path):
    design = fixture_design("a" * 64)
    root = tmp_path / "v14-kit"
    identity = export_kit(root, design=design, synthetic=True)
    assert verify_kit(root, design=design) == identity
    # "strategy.py" here means a pre-filled lane strategy at the kit root. The reviewed
    # templates legitimately ship templates/strategy.py as a starting point.
    forbidden = {".git", "crypto_trade", "tests", "private"}
    assert not any(path.name in forbidden for path in root.rglob("*"))
    assert not (root / "strategy.py").exists()
    for path in (root / "t14sdk").glob("*.py"):
        compile(path.read_bytes(), str(path), "exec")
    cli = str(root / "bin" / "t14")
    child = subprocess.run(
        [str(ROOT / ".venv/bin/python"), "-B", "-s", cli, "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "preregister" in child.stdout and "evaluate" in child.stdout
    schema = subprocess.run(
        [str(ROOT / ".venv/bin/python"), "-B", "-s", cli, "preregister", "--schema"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(schema.stdout)["properties"]["schema"]["const"] == "top40-v14-mechanism-v1"
    public = json.loads((root / "docs/RULES.json").read_text())
    assert not {"prior_exposure", "calendar", "assignments"}.intersection(public)
    assert set(public["phase_gates"]) == {"development", "holdout", "catchup"}
    assert not review(
        "from t14sdk import Book, Position", asset_names=frozenset(), sdk_package="t14sdk"
    )
    assert review("from t9sdk import Book", asset_names=frozenset(), sdk_package="t14sdk")
    WorkerSpec(ROOT / ".venv/bin/python", root, "bwrap", cpus=(18,), sdk_package="t14sdk")
    (root / "extra").symlink_to(ROOT / "tournament")
    with pytest.raises(ValueError, match="symlink"):
        verify_kit(root, design=design)


def test_export_requires_complete_rules_and_never_adds_a_starting_strategy(tmp_path):
    design = fixture_design("a" * 64)
    design["execution"] = None
    with pytest.raises(ValueError, match="public rules"):
        export_kit(tmp_path / "v14-empty", design=design, synthetic=True)


@pytest.mark.parametrize("defect", ["extra_file", "changed_sdk"])
def test_self_rehashed_kit_cannot_escape_the_reviewed_export(tmp_path, defect):
    design = fixture_design("a" * 64)
    root = tmp_path / "kit"
    export_kit(root, design=design, synthetic=True)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest.pop("identity")
    name = "unexpected.py" if defect == "extra_file" else "t14sdk/client.py"
    target = root / name
    if target.exists():
        target.chmod(0o600)
    target.write_text("unreviewed_payload = 1\n")
    manifest["files"][name] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest["identity"] = digest(manifest)
    (root / "manifest.json").chmod(0o600)
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="reviewed"):
        verify_kit(root, design=design)


@pytest.mark.parametrize("round_seconds", [3600, 5400])
def test_exported_transport_waits_for_the_declared_round_without_inheriting_thirty_minutes(
    tmp_path, round_seconds
):
    design = fixture_design("a" * 64)
    design["research_budget"]["active_seconds_per_round"] = round_seconds
    # the budget must stay internally consistent: rounds x per-round must cover the
    # declared per-team allocation, or design validation rejects it before export
    design["research_budget"]["active_seconds_per_team"] = (
        design["research_budget"]["rounds"] * round_seconds
    )
    root = tmp_path / "kit"
    export_kit(root, design=design, synthetic=True)
    transport = {"__name__": "v14_transport_fixture"}
    source = root / "t14sdk/transport.py"
    exec(compile(source.read_bytes(), str(source), "exec"), transport)
    bound = round_seconds + RESPONSE_COMPLETION_ALLOWANCE_SECONDS
    assert transport["REQUEST_TIMEOUT"] == bound
    assert retained_client.REQUEST_TIMEOUT == 1800
    assert verify_kit(root, design=json.loads(json.dumps(design, sort_keys=True)))
    assert json.loads((root / "manifest.json").read_text())["transport"] == dict(
        active_round_seconds=round_seconds,
        request_timeout_seconds=bound,
        response_completion_allowance_seconds=RESPONSE_COMPLETION_ALLOWANCE_SECONDS,
    )

    mailbox = tmp_path / "mailbox"
    mailbox.mkdir(mode=0o700)
    for name in ("inbox", "outbox"):
        (mailbox / name).mkdir(mode=0o700)
    elapsed = [0]
    data = b'{"operation":"evaluate"}\n'

    def response(directory, name):
        if elapsed[0] == 0:
            elapsed[0] = 31 * 60
            raise FileNotFoundError("the healthy host is still executing its mandatory plan")
        return (
            json.dumps(
                dict(
                    schema="top40-v14-mailbox-response-v1",
                    request_id=name.removesuffix(".json"),
                    request_sha256=hashlib.sha256(data).hexdigest(),
                    response={"ok": True},
                )
            ).encode()
            + b"\n"
        )

    transport["time"] = SimpleNamespace(monotonic=lambda: elapsed[0], sleep=lambda seconds: None)
    transport["_mailbox_response"] = response
    assert transport["_mailbox_request"](
        str(mailbox), data, request_timeout=transport["REQUEST_TIMEOUT"]
    ) == {"ok": True}

    elapsed[0] = 0

    def expired(directory, name):
        elapsed[0] = bound + 1
        raise FileNotFoundError("no result before the declared request deadline")

    transport["_mailbox_response"] = expired
    with pytest.raises(TimeoutError, match="host_mailbox_timeout"):
        transport["_mailbox_request"](str(mailbox), data)
