"""Real local IPC/ledger tests; adversarial files never escape temporary V9 stages."""

import hashlib
import json
import os
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9 import ipc_mailbox as ipc
from crypto_trade.tournament.v9 import jail, runtime
from crypto_trade.tournament.v9.budgets import ResearchLedger
from crypto_trade.tournament.v9.sdk import client


def wait_for(condition, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError("bounded mailbox operation did not complete")


def publish(endpoint, data, identity=None):
    identity = identity or uuid.uuid4().hex
    temporary = endpoint.inbox / ("." + identity + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(endpoint.inbox / (identity + ".json"))
    return identity


def response(endpoint, identity):
    path = endpoint.outbox / (identity + ".json")
    wait_for(path.exists)
    return json.loads(path.read_bytes())


def count_requests(ledger, team="team-01"):
    with ledger.transaction() as db:
        row = db.execute("SELECT requests FROM service_usage WHERE team=?", (team,)).fetchone()
        return 0 if row is None else row[0]


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    root = tmp_path / "stages"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    ledger = ResearchLedger(tmp_path / "organizer/research.sqlite", now=lambda: 1000.0)
    ledger.start("team-01")
    ledger.start("team-02")
    servers = []

    def create(name="stage-one", team="team-01", *, start=True):
        stage = root / name
        stage.mkdir(mode=0o700)
        for part in ("lane", "home"):
            (stage / part).mkdir(mode=0o700)
        endpoint = ipc.prepare_mailbox(stage)
        server = ipc.MailboxServer(endpoint, SimpleNamespace(ledger=ledger), team)
        servers.append(server)
        if start:
            server.start()
        return endpoint, server

    endpoint, server = create()
    monkeypatch.setenv("T9_HOST_MAILBOX", str(endpoint.root))
    monkeypatch.setenv("T9_HOST_SOCKET", str(tmp_path / "must-not-be-used.sock"))
    yield SimpleNamespace(
        endpoint=endpoint, server=server, ledger=ledger, create=create, root=root, tmp=tmp_path
    )
    for item in servers:
        item.stop(timeout=2)


def test_sdk_mailbox_uses_actual_team_ledger_and_exact_operation_boundary(mailbox):
    result = client.request("budget")
    assert result["team"] == "team-01" and result["running"]
    assert result["active_seconds"] == 0 and result["tokens_used"] == 0
    assert client.request("handoff", role="engineer", message="Continue research") == {
        "queued": True
    }
    with pytest.raises(RuntimeError, match="invalid_request"):
        client.request("budget", team="team-02")
    with pytest.raises(RuntimeError, match="invalid_request"):
        client.request("frozen_audit", source="organizer-only")
    assert count_requests(mailbox.ledger) == 4
    assert count_requests(mailbox.ledger, "team-02") == 0
    assert not (mailbox.endpoint.root / "accepted").exists()
    assert not (mailbox.endpoint.root / "processing").exists()


@pytest.mark.parametrize(
    "data", [b"{}\n", b"[]\n", b"not-json\n", b"{}", b"X" * (ipc.MAX_MESSAGE + 1)]
)
def test_malformed_and_oversize_attempts_are_counted_and_bounded(mailbox, data):
    identity = publish(mailbox.endpoint, data)
    held = response(mailbox.endpoint, identity)
    assert held["response"] == dict(ok=False, error="invalid_request")
    assert count_requests(mailbox.ledger) == 1
    assert (mailbox.endpoint.outbox / (identity + ".json")).stat().st_size < 1024


@pytest.mark.parametrize("kind", ["symlink", "fifo", "hardlink"])
def test_unsafe_inodes_never_follow_read_pipes_or_modify_an_outside_file(mailbox, kind):
    outside = mailbox.tmp / "outside"
    original = b'{"operation":"budget"}\n'
    outside.write_bytes(original)
    identity = uuid.uuid4().hex
    target = mailbox.endpoint.inbox / (identity + ".json")
    if kind == "symlink":
        target.symlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(target)
    else:
        os.link(outside, target)
    held = response(mailbox.endpoint, identity)
    assert held["response"] == dict(ok=False, error="invalid_request")
    assert outside.read_bytes() == original
    assert count_requests(mailbox.ledger) == 1


def test_directory_flood_stops_admission_without_retaining_or_traversing_trees(mailbox):
    outside = mailbox.tmp / "outside"
    outside.write_text("unchanged")
    with mailbox.server._lifecycle:
        for number in range(12):
            directory = mailbox.endpoint.inbox / (uuid.uuid4().hex + ".json")
            directory.mkdir()
            (directory / "outside-link").symlink_to(outside)
            (directory / str(number)).write_text("untrusted tree")
    wait_for(mailbox.server._stop.is_set)
    assert mailbox.server.stop(timeout=2)["state"] == "drained"
    assert outside.read_text() == "unchanged"
    assert not (mailbox.endpoint.host_root / "rejected").exists()
    assert not any((mailbox.endpoint.host_root / "processing").iterdir())
    assert sum(path.is_dir() for path in mailbox.endpoint.inbox.iterdir()) == 12
    assert 1 <= count_requests(mailbox.ledger) <= ipc.WORKERS
    with pytest.raises(ipc.MailboxError, match="reconciliation"):
        ipc.MailboxServer(mailbox.endpoint, SimpleNamespace(ledger=mailbox.ledger), "team-01")


def test_held_original_fd_cannot_change_host_snapshot_or_decoded_operation(mailbox, monkeypatch):
    data = b'{"operation":"handoff","role":"engineer","message":"original"}\n'
    identity = uuid.uuid4().hex
    temporary = mailbox.endpoint.inbox / ("." + identity + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("w+b") as original:
        original.write(data)
        original.flush()
        snapshot = mailbox.server._snapshot

        def mutate_after_copy(request_id, captured):
            result = snapshot(request_id, captured)
            original.seek(0)
            original.write(b'{"operation":"forbidden"}\n')
            original.truncate()
            original.flush()
            return result

        monkeypatch.setattr(mailbox.server, "_snapshot", mutate_after_copy)
        temporary.replace(mailbox.endpoint.inbox / (identity + ".json"))
        held = response(mailbox.endpoint, identity)
    assert held["response"] == dict(ok=True, result=dict(queued=True))
    accepted = mailbox.endpoint.host_root / "accepted" / (identity + ".request")
    assert accepted.read_bytes() == data and accepted.stat().st_mode & 0o222 == 0
    assert held["request_sha256"] == hashlib.sha256(data).hexdigest()
    with mailbox.ledger.transaction() as db:
        row = db.execute("SELECT role,message FROM handoffs").fetchone()
        assert tuple(row) == ("engineer", "original")


def test_reused_uuid_never_executes_again_and_old_response_binds_original_bytes(mailbox):
    data = b'{"operation":"handoff","role":"engineer","message":"once"}\n'
    identity = publish(mailbox.endpoint, data)
    first = response(mailbox.endpoint, identity)
    publish(mailbox.endpoint, data, identity)
    wait_for(lambda: count_requests(mailbox.ledger) == 2)
    publish(mailbox.endpoint, b'{"operation":"freeze","identity":"different"}\n', identity)
    wait_for(lambda: count_requests(mailbox.ledger) == 3)
    assert response(mailbox.endpoint, identity) == first
    assert first["request_sha256"] == hashlib.sha256(data).hexdigest()
    with mailbox.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM handoffs").fetchone()[0] == 1
    assert not mailbox.ledger.status("team-01")["frozen"]


def test_transport_quota_refusal_preserves_ledger_counts_and_error_vocabulary(mailbox):
    for _ in range(8):
        held = response(mailbox.endpoint, publish(mailbox.endpoint, b"{}\n"))
        assert held["response"]["error"] == "invalid_request"
    held = response(mailbox.endpoint, publish(mailbox.endpoint, b'{"operation":"budget"}\n'))
    assert held["response"] == dict(ok=False, error="budget_or_freeze_refusal")
    assert count_requests(mailbox.ledger) == 8


@pytest.mark.parametrize("limit", ["files", "bytes"])
def test_full_response_spool_prevents_admission_and_any_side_effect(mailbox, monkeypatch, limit):
    if limit == "files":
        monkeypatch.setattr(ipc, "MAX_RESPONSE_FILES", 0)
    else:
        monkeypatch.setattr(ipc, "MAX_RESPONSE_BYTES", ipc.MAX_MESSAGE - 1)
    publish(mailbox.endpoint, b'{"operation":"handoff","role":"engineer","message":"no"}\n')
    wait_for(lambda: mailbox.server.status["spool_full"])
    assert count_requests(mailbox.ledger) == 0
    with mailbox.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM handoffs").fetchone()[0] == 0
    assert not any(mailbox.endpoint.outbox.iterdir())


def test_concurrency_queue_and_parked_shutdown_keep_exclusive_operation_ownership(
    mailbox, monkeypatch
):
    entered, release = threading.Event(), threading.Event()
    active, maximum = 0, 0
    lock = threading.Lock()
    operation = mailbox.server.dispatcher.operation

    def delayed(message):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
        try:
            assert release.wait(4)
            return operation(message)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(mailbox.server.dispatcher, "operation", delayed)
    identities = [publish(mailbox.endpoint, b'{"operation":"budget"}\n') for _ in range(6)]
    try:
        assert entered.wait(3)
        wait_for(lambda: mailbox.server.status["queued"] == 4)
        assert maximum == 2
        assert mailbox.server.stop(timeout=0.01)["state"] == "parked"
        with pytest.raises(ipc.MailboxError, match="live or parked"):
            ipc.MailboxServer(mailbox.endpoint, SimpleNamespace(ledger=mailbox.ledger), "team-01")
        assert count_requests(mailbox.ledger) == 2
    finally:
        release.set()
    wait_for(lambda: mailbox.server.status["state"] == "drained")
    assert maximum == 2 and count_requests(mailbox.ledger) == 2
    results = [response(mailbox.endpoint, identity)["response"] for identity in identities]
    assert sum(item["ok"] for item in results) == 2
    assert all(item["ok"] or item["error"] == "budget_or_freeze_refusal" for item in results)
    # A clean resumed owner can start only after the actual operations have drained.
    successor = ipc.MailboxServer(
        mailbox.endpoint, SimpleNamespace(ledger=mailbox.ledger), "team-01"
    )
    successor.stop()


def test_pinned_outbox_fd_survives_parent_replacement_without_outside_writes(mailbox):
    pinned = mailbox.endpoint.root / "pinned-outbox"
    mailbox.endpoint.outbox.rename(pinned)
    outside = mailbox.tmp / "outside-outbox"
    outside.mkdir()
    mailbox.endpoint.outbox.symlink_to(outside, target_is_directory=True)
    identity = publish(mailbox.endpoint, b'{"operation":"budget"}\n')
    wait_for(lambda: (pinned / (identity + ".json")).exists())
    assert not any(outside.iterdir())
    with pytest.raises(OSError):
        client.request("budget")


def test_separate_team_endpoints_cannot_select_another_ledger_identity(mailbox, monkeypatch):
    second, _ = mailbox.create("stage-two", "team-02")
    first_result = client.request("budget")
    monkeypatch.setenv("T9_HOST_MAILBOX", str(second.root))
    second_result = client.request("budget")
    assert first_result["team"] == "team-01" and second_result["team"] == "team-02"
    with pytest.raises(RuntimeError, match="invalid_request"):
        client.request("budget", team="team-01")
    assert count_requests(mailbox.ledger) == 1
    assert count_requests(mailbox.ledger, "team-02") == 2
    assert len(list(mailbox.endpoint.outbox.iterdir())) == 1
    assert len(list(second.outbox.iterdir())) == 2


def test_client_timeout_never_falls_back_to_unix(mailbox, monkeypatch):
    mailbox.server.stop()
    monkeypatch.setattr(client, "REQUEST_TIMEOUT", 0.04)
    with pytest.raises(TimeoutError, match="host_mailbox_timeout"):
        client.request("budget")
    assert not any(mailbox.endpoint.inbox.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "fifo", "oversize", "wrong-digest"])
def test_client_rejects_unsafe_or_unbound_response_without_unix_fallback(
    mailbox, monkeypatch, kind
):
    mailbox.server.stop()
    identity = uuid.uuid4()
    monkeypatch.setattr(client.uuid, "uuid4", lambda: identity)
    path = mailbox.endpoint.outbox / (identity.hex + ".json")
    if kind == "symlink":
        outside = mailbox.tmp / "outside-response"
        outside.write_text("private")
        path.symlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "oversize":
        path.write_bytes(b"X" * (ipc.MAX_MESSAGE + 1))
        path.chmod(0o400)
    else:
        path.write_text(
            json.dumps(
                dict(
                    schema=ipc.RESPONSE_SCHEMA,
                    request_id=identity.hex,
                    request_sha256="0" * 64,
                    response=dict(ok=True, result={}),
                )
            )
            + "\n"
        )
        path.chmod(0o400)
    with pytest.raises((OSError, ValueError)):
        client.request("budget")
    assert count_requests(mailbox.ledger) == 0


def test_accepted_request_without_response_requires_reconciliation_never_reexecution(mailbox):
    identity = uuid.uuid4().hex
    data = b'{"operation":"handoff","role":"engineer","message":"unknown completion"}\n'
    accepted = mailbox.endpoint.host_root / "accepted" / (identity + ".request")
    accepted.write_bytes(data)
    accepted.chmod(0o400)
    publish(mailbox.endpoint, data, identity)
    wait_for(lambda: count_requests(mailbox.ledger) == 1)
    wait_for(lambda: not any((mailbox.endpoint.host_root / "processing").iterdir()))
    assert not (mailbox.endpoint.outbox / (identity + ".json")).exists()
    with mailbox.ledger.transaction() as db:
        assert db.execute("SELECT count(*) FROM handoffs").fetchone()[0] == 0


def test_client_refuses_full_inbox_before_publishing_more_work(mailbox):
    mailbox.server.stop()
    for _ in range(client.MAILBOX_QUEUE_SIZE):
        (mailbox.endpoint.inbox / (uuid.uuid4().hex + ".json")).write_bytes(b"{}\n")
    with pytest.raises(RuntimeError, match="host_mailbox_busy"):
        client.request("budget")
    assert count_requests(mailbox.ledger) == 0
    assert len(list(mailbox.endpoint.inbox.iterdir())) == client.MAILBOX_QUEUE_SIZE


def test_host_exception_details_never_enter_public_feedback(mailbox, monkeypatch):
    def fail(message):
        raise RuntimeError("PRIVATE ORGANIZER /host/path")

    monkeypatch.setattr(mailbox.server.dispatcher, "operation", fail)
    held = response(mailbox.endpoint, publish(mailbox.endpoint, b'{"operation":"budget"}\n'))
    assert held["response"] == dict(ok=False, error="organizer_incident")
    assert "PRIVATE" not in json.dumps(held) and "/host/path" not in json.dumps(held)


def test_prepare_refuses_symlinked_feedback_before_any_external_write(mailbox):
    stage = mailbox.root / "unsafe-stage"
    stage.mkdir(mode=0o700)
    (stage / "lane").mkdir(mode=0o700)
    outside = mailbox.tmp / "outside-feedback"
    outside.mkdir(mode=0o700)
    (stage / "feedback").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        ipc.prepare_mailbox(stage)
    assert not any(outside.iterdir())


def test_jail_accepts_only_exact_own_mailbox_mount_set(mailbox):
    endpoint = mailbox.endpoint
    lane = jail.Bind(endpoint.stage / "lane", jail.JAIL_LANE, True)
    home = jail.Bind(endpoint.stage / "home", jail.JAIL_HOME, True)
    spec = jail.JailSpec("team-01", endpoint.stage, (18,), "1G", "100%", (lane, *endpoint.binds))
    binds = jail._team_binds(spec, home)
    checked = jail._mailbox_sources(spec, binds)
    assert checked == endpoint
    jail._check_writable_sources(
        spec.stage,
        writable=[home.source, *(b.source for b in binds if b.writable)],
        read_only=[b.source for b in binds if not b.writable],
        lane_binds=[b.source for b in binds if b.writable],
        mailbox=checked,
    )
    for changed in (
        binds[:-1],
        [*binds, jail.Bind(endpoint.host_root / "accepted", "/work/accepted", False)],
        [*binds, jail.Bind(endpoint.inbox, "/work/lane/alias", True)],
        [
            b if not b.writable else jail.Bind(endpoint.stage / "feedback", b.target, True)
            for b in binds
        ],
    ):
        with pytest.raises(jail.JailError):
            jail._mailbox_sources(spec, changed)
    other, _ = mailbox.create("other-stage", "team-02")
    with pytest.raises(jail.JailError):
        jail._mailbox_sources(spec, [lane, *other.binds])
    environment = runtime.session_env(runtime.POLICY)
    assert environment["T9_HOST_MAILBOX"] == ipc.MAILBOX_TARGET
    assert "T9_HOST_SOCKET" not in environment
