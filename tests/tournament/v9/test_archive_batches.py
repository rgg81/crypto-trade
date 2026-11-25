"""Bounded grouped durability, immutable source validation and restart behavior."""

import hashlib
import os
import threading
from pathlib import Path

import httpx
import pytest
from tests.tournament.v9.test_archives import fixture, sidecar_for, write_zip, zip_bytes

from crypto_trade.tournament.v9.acquire import archives as module
from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    archive_url,
    checksum_url,
)


def inputs(root, count=5):
    return [
        write_zip(
            root / f"ASSET{number}USDT" / f"ASSET{number}USDT-fundingRate-2020-01.zip",
            fixture("BTCUSDT-fundingRate-2020-01.csv"),
        )
        for number in range(count)
    ]


def test_batch_syncs_all_payloads_sidecars_and_directories_before_grouped_index_commit(
    tmp_path, monkeypatch
):
    sources = inputs(tmp_path / "public")
    store = ArchiveStore(tmp_path / "own-v9")
    original_sync = os.fsync
    synced, index_syncs = set(), []

    def sync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path.name == "index.jsonl":
            index_syncs.append(path)
        synced.add(path)
        original_sync(descriptor)

    monkeypatch.setattr(module.os, "fsync", sync)
    original_append = store._append_batch
    groups = []

    def append(records):
        records = list(records)
        groups.append(records)
        for key, record in records:
            path, sidecar = store.path(key), store.checksum_path(key)
            assert path.parent in synced and path.parent.parent in synced
            # Each immutable temporary inode was synced before its final rename.
            assert any(held.name.startswith("." + path.name + ".") for held in synced)
            assert any(held.name.startswith("." + sidecar.name + ".") for held in synced)
            assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
            assert module._parse_checksum(sidecar.read_text(), path.name) == record["sha256"]
            assert store.record(key) is None  # No early in-memory acknowledgement.
        original_append(records)

    monkeypatch.setattr(store, "_append_batch", append)
    report = store.adopt(sources, kind="funding_monthly", batch_size=3)
    assert report.adopted == 5 and report.rejected == 0
    assert [len(group) for group in groups] == [3, 2]
    assert len(index_syncs) == 2
    assert all(
        store.status(ArchiveKey.parse(record["key"])) == "ok"
        for group in groups
        for _, record in group
    )


def test_interrupted_before_index_leaves_only_resumable_verified_files(tmp_path, monkeypatch):
    sources = inputs(tmp_path / "public", 3)
    store = ArchiveStore(tmp_path / "own-v9")
    original = store._append_batch

    def interrupt(records):
        raise OSError("simulated interruption before append")

    monkeypatch.setattr(store, "_append_batch", interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        store.adopt(sources, kind="funding_monthly")
    assert not store.index_path("funding_monthly").exists()
    for source in sources:
        key = ArchiveKey("funding_monthly", source.parent.name, "2020-01")
        assert store.path(key).read_bytes() == source.read_bytes()
        assert store.record(key) is None
    monkeypatch.setattr(store, "_append_batch", original)
    resumed = store.adopt(sources, kind="funding_monthly")
    assert resumed.adopted == 3 and resumed.conflicts == 0
    assert store.adopt(sources, kind="funding_monthly").already == 3


def test_index_sync_failure_does_not_acknowledge_cache_and_never_precedes_payload_durability(
    tmp_path, monkeypatch
):
    source = inputs(tmp_path / "public", 1)[0]
    store = ArchiveStore(tmp_path / "own-v9")
    original = os.fsync

    def fail_index(descriptor):
        if Path(os.readlink(f"/proc/self/fd/{descriptor}")).name == "index.jsonl":
            raise OSError("index fsync failure")
        original(descriptor)

    monkeypatch.setattr(module.os, "fsync", fail_index)
    with pytest.raises(OSError, match="index fsync failure"):
        store.adopt([source], kind="funding_monthly")
    key = ArchiveKey("funding_monthly", source.parent.name, "2020-01")
    assert store.record(key) is None
    assert store.path(key).read_bytes() == source.read_bytes()
    assert store.checksum_path(key).exists()


@pytest.mark.parametrize("kind", ["symlink", "fifo", "sidecar-symlink"])
def test_untrusted_source_links_and_pipes_are_refused_without_touching_external_bytes(
    tmp_path, kind
):
    source = inputs(tmp_path / "public", 1)[0]
    outside = tmp_path / "outside"
    outside.write_bytes(source.read_bytes())
    sidecar = source.with_name(source.name + ".CHECKSUM")
    if kind == "sidecar-symlink":
        external_sidecar = tmp_path / "outside-checksum"
        external_sidecar.write_bytes(sidecar.read_bytes())
        sidecar.unlink()
        sidecar.symlink_to(external_sidecar)
    else:
        source.unlink()
        if kind == "symlink":
            source.symlink_to(outside)
        else:
            os.mkfifo(source)
    report = ArchiveStore(tmp_path / "own-v9").adopt([source.parent], kind="funding_monthly")
    assert report.rejected == 1 and report.adopted == 0
    assert outside.read_bytes() == zip_bytes(
        source.name.removesuffix(".zip") + ".csv", fixture("BTCUSDT-fundingRate-2020-01.csv")
    )


def test_content_validation_uses_the_same_immutable_bytes_as_the_copy(tmp_path, monkeypatch):
    source = inputs(tmp_path / "public", 1)[0]
    original = source.read_bytes()
    content_kind = module._content_kind

    def mutate(stream, *args, **kwargs):
        source.write_bytes(b"changed after checksum verification")
        return content_kind(stream, *args, **kwargs)

    monkeypatch.setattr(module, "_content_kind", mutate)
    store = ArchiveStore(tmp_path / "own-v9")
    assert store.adopt([source], kind="funding_monthly").adopted == 1
    key = ArchiveKey("funding_monthly", source.parent.name, "2020-01")
    assert store.path(key).read_bytes() == original


def test_external_public_hardlinks_are_copied_to_independent_single_link_v9_inodes(tmp_path):
    source = inputs(tmp_path / "external-public", 1)[0]
    sidecar = source.with_name(source.name + ".CHECKSUM")
    os.link(source, source.with_name("old-public-cache-copy.zip"))
    os.link(sidecar, sidecar.with_name("old-public-sidecar-copy"))
    assert source.stat().st_nlink == sidecar.stat().st_nlink == 2
    payload, checksum = source.read_bytes(), sidecar.read_bytes()
    store = ArchiveStore(tmp_path / "own-v9")
    assert store.adopt([source], kind="funding_monthly").adopted == 1
    key = ArchiveKey("funding_monthly", source.parent.name, "2020-01")
    for old, copied in ((source, store.path(key)), (sidecar, store.checksum_path(key))):
        assert old.stat().st_nlink == 2
        assert copied.stat().st_nlink == 1
        assert (old.stat().st_dev, old.stat().st_ino) != (
            copied.stat().st_dev,
            copied.stat().st_ino,
        )
    assert source.read_bytes() == payload and sidecar.read_bytes() == checksum
    source.write_bytes(b"external cache changed afterward")
    sidecar.write_bytes(b"external checksum changed afterward")
    assert store.path(key).read_bytes() == payload
    assert store.checksum_path(key).read_bytes() == checksum


def test_hardlinked_file_within_own_v9_root_is_still_refused(tmp_path):
    store = ArchiveStore(tmp_path / "own-v9")
    source = inputs(store.root / "unindexed", 1)[0]
    os.link(source, source.with_name("other-public-link"))
    result = store.adopt([source], kind="funding_monthly")
    assert result.rejected == 1 and result.adopted == 0


@pytest.mark.parametrize("destination", ["symbol", "payload", "index"])
def test_destination_symlinks_are_refused_before_external_writes(tmp_path, destination):
    source = inputs(tmp_path / "public", 1)[0]
    store = ArchiveStore(tmp_path / "own-v9")
    kind = store.root / "funding_monthly"
    kind.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    if destination == "symbol":
        (kind / source.parent.name).symlink_to(outside, target_is_directory=True)
    elif destination == "payload":
        folder = kind / source.parent.name
        folder.mkdir()
        (outside / "target").write_text("untouched")
        (folder / source.name).symlink_to(outside / "target")
    else:
        (outside / "target").write_text("untouched")
        (kind / "index.jsonl").symlink_to(outside / "target")
    with pytest.raises((OSError, ValueError)):
        store.adopt([source], kind="funding_monthly")
    assert sorted(path.name for path in outside.iterdir()) == (
        [] if destination == "symbol" else ["target"]
    )
    if destination != "symbol":
        assert (outside / "target").read_text() == "untouched"


def test_fresh_key_filter_and_duplicates_preserve_only_requested_verified_archives(tmp_path):
    sources = inputs(tmp_path / "public", 4)
    key = ArchiveKey("funding_monthly", sources[1].parent.name, "2020-01")
    store = ArchiveStore(tmp_path / "own-v9")
    result = store.adopt([sources[1], sources[1].parent, sources[0].parent.parent], keys=[key])
    assert result.scanned == 1 and result.adopted == 1
    assert list(store.available_keys("funding_monthly")) == [key]


def test_relative_root_resume_is_already_without_rewriting_index_or_destination(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    sources = inputs(Path("public"), 1)
    store = ArchiveStore(Path("own-v9"))
    assert store.adopt(sources, kind="funding_monthly").adopted == 1
    key = ArchiveKey("funding_monthly", sources[0].parent.name, "2020-01")
    files = (store.path(key), store.checksum_path(key), store.index_path(key.kind))
    before = [(path.read_bytes(), path.stat().st_dev, path.stat().st_ino) for path in files]
    report = store.adopt(sources, kind="funding_monthly")
    assert report.already == 1 and report.adopted == 0 and report.conflicts == 0
    assert [(path.read_bytes(), path.stat().st_dev, path.stat().st_ino) for path in files] == before


@pytest.mark.parametrize("kind", ["leaf", "parent"])
def test_relative_input_normalization_does_not_accept_a_symlink(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)
    Path("outside").mkdir()
    target = Path("outside/archive.zip")
    target.write_bytes(b"unchanged external bytes")
    if kind == "leaf":
        linked = Path("linked.zip")
        linked.symlink_to(target)
    else:
        Path("alias").symlink_to("outside", target_is_directory=True)
        linked = Path("alias/archive.zip")
    with pytest.raises(module._RefusedError, match="symlink"):
        module._read_adoption_input(linked, 1024)
    assert target.read_bytes() == b"unchanged external bytes"


def test_fetch_workers_share_a_durable_group_and_wait_for_its_own_acknowledgement(
    tmp_path, monkeypatch
):
    store = ArchiveStore(tmp_path / "own-v9")
    keys = [ArchiveKey("funding_monthly", f"ASSET{i}USDT", "2020-01") for i in range(4)]
    bodies = {
        key: zip_bytes("funding.csv", fixture("BTCUSDT-fundingRate-2020-01.csv")) for key in keys
    }
    barrier = threading.Barrier(4)

    def handler(request):
        for key in keys:
            if str(request.url) == checksum_url(key):
                return httpx.Response(200, content=sidecar_for(key, bodies[key]))
            if str(request.url) == archive_url(key):
                barrier.wait(timeout=3)
                return httpx.Response(200, content=bodies[key])
        raise AssertionError("unexpected network request")

    groups = []
    original = store._append_batch

    def append(records):
        records = list(records)
        groups.append(records)
        assert all(store.record(key) is None for key, _ in records)
        assert all(store.path(key).read_bytes() == bodies[key] for key, _ in records)
        original(records)

    monkeypatch.setattr(store, "_append_batch", append)
    report = store.fetch(
        keys,
        concurrency=4,
        retries=0,
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert report.ok == 4 and report.failed == 0
    assert len(groups) < 4
    assert all(store.status(key) == "ok" for key in keys)


def test_corrupt_same_size_owned_payload_is_repaired_from_fresh_verified_input(tmp_path):
    source = inputs(tmp_path / "public", 1)[0]
    store = ArchiveStore(tmp_path / "own-v9")
    assert store.adopt([source], kind="funding_monthly").adopted == 1
    key = ArchiveKey("funding_monthly", source.parent.name, "2020-01")
    payload = store.path(key).read_bytes()
    store.path(key).write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
    assert store.adopt([source], kind="funding_monthly").adopted == 1
    assert store.path(key).read_bytes() == payload


def test_batch_arguments_are_bounded_before_writing(tmp_path):
    store = ArchiveStore(tmp_path / "must-not-exist")
    for argument in (dict(concurrency=3), dict(batch_size=0), dict(batch_size=257)):
        with pytest.raises(ValueError):
            store.adopt([], **argument)
    assert not store.root.exists()


def test_failed_batch_joins_delayed_sibling_before_closing_fds_or_releasing_writer(
    tmp_path, monkeypatch
):
    sources = inputs(tmp_path / "public", 2)
    store = ArchiveStore(tmp_path / "own-v9")
    original = module._write_adopt_file
    entered, failed, release, finished = (threading.Event() for _ in range(4))
    descriptors, failures = [], []

    def persist(directory, name, payload):
        if name == sources[0].name:
            assert entered.wait(3)
            failed.set()
            raise OSError("one sibling write failed")
        if name == sources[1].name:
            descriptors.append((directory, os.fstat(directory)))
            entered.set()
            assert release.wait(3)
            before = descriptors[0][1]
            current = os.fstat(directory)
            assert (current.st_dev, current.st_ino) == (before.st_dev, before.st_ino)
        return original(directory, name, payload)

    monkeypatch.setattr(module, "_write_adopt_file", persist)

    def adopt():
        try:
            store.adopt(sources, kind="funding_monthly")
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    thread = threading.Thread(target=adopt, daemon=True)
    thread.start()
    try:
        assert failed.wait(3)
        assert not finished.wait(0.05)
        assert os.fstat(descriptors[0][0]).st_ino == descriptors[0][1].st_ino
        with pytest.raises(module.StoreBusyError):
            ArchiveStore(store.root).adopt([], kind="funding_monthly")
        assert not store.index_path("funding_monthly").exists()
    finally:
        release.set()
        thread.join(4)
    assert finished.is_set() and isinstance(failures[0], OSError)
    assert not store.index_path("funding_monthly").exists()
    with pytest.raises(OSError):
        os.fstat(descriptors[0][0])
    monkeypatch.setattr(module, "_write_adopt_file", original)
    assert store.adopt(sources, kind="funding_monthly").adopted == 2
