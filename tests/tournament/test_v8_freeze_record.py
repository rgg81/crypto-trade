"""The signed field-freeze record (spec §10; plan Task 12).

The record binds the finalists to the policy, both activations, the data generation and IS mount,
the salt and the journal head. It is HMAC-SHA256 signed with the organizer's key, written once,
and any change to any byte is refused. The holdout partition opens only against a record that
verifies (see ``test_v8_snapshot``).
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import stat

import pytest

from crypto_trade.tournament.v8 import freeze_record as module
from crypto_trade.tournament.v8.freeze_record import (
    SCHEMA,
    FreezeRecord,
    FreezeRecordError,
    load_signing_key,
    verify_freeze_record,
    write_freeze_record,
)
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256

KEY = bytes(range(32))


def _record(**overrides) -> FreezeRecord:
    fields = {
        "edition": POLICY.edition,
        "created_at": "2026-10-04T12:00:00Z",
        "finalists": (
            {"team": "team-03", "candidate_sha256": "c" * 64, "stream_sha256": "d" * 64},
            {"team": "team-07", "candidate_sha256": "e" * 64, "stream_sha256": "f" * 64},
        ),
        "policy_sha256": policy_sha256(),
        "a1_sha256": "1" * 64,
        "a2_sha256": "2" * 64,
        "generation_id": "3" * 64,
        "mount_id": "4" * 64,
        "salt_sha256": "5" * 64,
        "journal_head": "6" * 64,
    }
    fields.update(overrides)
    return FreezeRecord(**fields)


def test_round_trip(tmp_path):
    record = _record()
    path = tmp_path / "private" / "freeze.json"
    signature = write_freeze_record(record, path, KEY)
    assert verify_freeze_record(path, KEY) == record
    stored = json.loads(path.read_text())
    assert set(stored) == {"schema", "record", "hmac_sha256"} and stored["schema"] == SCHEMA
    assert signature == stored["hmac_sha256"]
    body = json.dumps(
        {"record": stored["record"], "schema": SCHEMA},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    assert signature == hmac.new(KEY, body, hashlib.sha256).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert verify_freeze_record(path, KEY).finalists[1]["team"] == "team-07"


def test_write_once(tmp_path):
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_freeze_record(_record(journal_head="7" * 64), path, KEY)
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["freeze.json"]  # no temporary left behind


def _rewrite(path, edit):
    data = json.loads(path.read_text())
    edit(data)
    path.chmod(0o644)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n")


def _set(*keys, value):
    def edit(data):
        target = data
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        _set("record", "generation_id", value="9" * 64),
        _set("record", "finalists", 0, "team", value="team-04"),
        _set("record", "created_at", value="2026-10-04T12:00:01Z"),
        _set("hmac_sha256", value="0" * 64),
        _set("schema", value="top40-v8-freeze-record-v0"),
        _set("extra", value=1),
        _set("record", "extra", value=1),
        lambda data: data["record"].pop("salt_sha256"),
    ],
    ids=[
        "generation",
        "finalist",
        "created",
        "signature",
        "schema",
        "top-key",
        "record-key",
        "missing-field",
    ],
)
def test_any_edit_is_refused(tmp_path, edit):
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    _rewrite(path, edit)
    with pytest.raises(FreezeRecordError):
        verify_freeze_record(path, KEY)


def test_byte_level_tampering_is_refused(tmp_path):
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    original = path.read_bytes()
    path.chmod(0o644)
    for tampered in (
        original.replace(b"\n", b"\r\n"),
        original + b"\n",
        original.replace(b"  ", b"   ", 1),
        original[:-10],
        b"",
        b"[]",
        original.replace(b'"team-03"', b'"team-03", "team": "team-09"', 1),  # duplicate key
    ):
        path.write_bytes(tampered)
        with pytest.raises(FreezeRecordError):
            verify_freeze_record(path, KEY)
    path.write_bytes(original)
    assert verify_freeze_record(path, KEY) == _record()


def test_another_key_is_refused(tmp_path):
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    with pytest.raises(FreezeRecordError, match="signature"):
        verify_freeze_record(path, os.urandom(32))
    forged = tmp_path / "forged.json"
    write_freeze_record(_record(generation_id="8" * 64), forged, os.urandom(32))
    with pytest.raises(FreezeRecordError, match="signature"):
        verify_freeze_record(forged, KEY)


def test_verification_raises_only_freeze_record_errors(tmp_path):
    """Review round 1: a key passed as ``str`` and a non-ASCII tag (``hmac.compare_digest``
    refuses non-ASCII strings with TypeError) escaped as TypeError."""

    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    for key in (KEY.hex(), 12345, ["k"]):
        with pytest.raises(FreezeRecordError, match="bytes"):
            verify_freeze_record(path, key)  # type: ignore[arg-type]
    stored = json.loads(path.read_text())
    for tag in ("é" * 64, "\u0000" * 64, "F" * 64, "0" * 63, None, 1.5):
        odd = tmp_path / "odd.json"
        odd.unlink(missing_ok=True)
        payload = {**stored, "hmac_sha256": tag}
        odd.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n")
        with pytest.raises(FreezeRecordError, match="tag"):
            verify_freeze_record(odd, KEY)


def test_missing_record_is_refused(tmp_path):
    with pytest.raises(FreezeRecordError, match="no freeze record"):
        verify_freeze_record(tmp_path / "absent.json", KEY)


def test_default_key_comes_from_the_private_key_file(tmp_path, monkeypatch):
    key_path = tmp_path / "private" / "signing.key"
    monkeypatch.setattr(module, "DEFAULT_KEY_PATH", key_path)
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(), path, KEY)
    with pytest.raises(FreezeRecordError, match="signing key"):
        verify_freeze_record(path)
    key_path.parent.mkdir()
    key_path.write_bytes(KEY)
    assert load_signing_key() == KEY
    assert verify_freeze_record(path) == _record()
    key_path.write_bytes(b"short")
    with pytest.raises(FreezeRecordError, match="32 bytes"):
        verify_freeze_record(path)


def test_the_real_key_path_is_the_gitignored_private_directory():
    assert module.DEFAULT_KEY_PATH.parts[-4:] == (
        "tournament",
        "top40-v8",
        "private",
        "signing.key",
    )
    assert (module.DEFAULT_KEY_PATH.parents[3] / "pyproject.toml").is_file()


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"edition": "top40-v6"}, "edition"),
        ({"created_at": "2026-10-04 12:00:00"}, "created_at"),
        ({"created_at": "2026-10-04T12:00:00+02:00"}, "created_at"),
        ({"finalists": ()}, "finalist"),
        ({"finalists": ({},)}, "finalist"),
        ({"finalists": ({"team": float("nan")},)}, "finalist"),
        ({"finalists": ({1: "team-01"},)}, "finalist"),
        ({"finalists": ("team-01",)}, "finalist"),
        ({"policy_sha256": "A" * 64}, "policy_sha256"),
        ({"generation_id": "3" * 63}, "generation_id"),
        ({"journal_head": None}, "journal_head"),
    ],
)
def test_fields_are_checked(overrides, match):
    with pytest.raises(ValueError, match=match):
        _record(**overrides)


def test_finalists_are_frozen_as_plain_json():
    record = _record(finalists=[{"team": "team-01", "scores": (1.5, 2)}])
    assert record.finalists == ({"team": "team-01", "scores": [1.5, 2]},)
    assert isinstance(record.finalists, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.mount_id = "0" * 64  # type: ignore[misc]


def test_a_short_key_is_refused(tmp_path):
    with pytest.raises(ValueError, match="32 bytes"):
        write_freeze_record(_record(), tmp_path / "freeze.json", b"too-short")
    with pytest.raises(TypeError):
        write_freeze_record(_record(), tmp_path / "freeze.json", "a-string-key" * 4)  # type: ignore[arg-type]
    assert not (tmp_path / "freeze.json").exists()
