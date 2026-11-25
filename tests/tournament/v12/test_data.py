import hashlib
import json

import pandas as pd
import pytest
from tests.tournament.v12.helpers import fixture_generation

from crypto_trade.tournament.v9.desk.forward_store import notices_available_frame
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v12 import data
from crypto_trade.tournament.v12.plan import Plan


def test_public_copy_resumes_the_verified_partial_file_without_linking(tmp_path):
    source, target = tmp_path / "source", tmp_path / "copy"
    content = b"public fixture bytes" * 100
    source.write_bytes(content)
    target.with_name("copy.part").write_bytes(content[:111])
    expected = hashlib.sha256(content).hexdigest()
    data._copy(source, target, expected)
    assert target.read_bytes() == content
    assert target.stat().st_ino != source.stat().st_ino
    assert not target.with_name("copy.part").exists()
    data._copy(source, target, expected)


def test_corrupt_partial_input_is_retained_and_never_overwritten(tmp_path):
    source, target = tmp_path / "source", tmp_path / "copy"
    source.write_bytes(b"original")
    partial = target.with_name("copy.part")
    partial.write_bytes(b"changed")
    with pytest.raises(ValueError, match="partial input differs"):
        data._copy(source, target, hashlib.sha256(b"original").hexdigest())
    assert partial.read_bytes() == b"changed" and not target.exists()


def test_existing_hardlinked_copy_is_refused(tmp_path):
    import os

    source, target = tmp_path / "source", tmp_path / "copy"
    source.write_bytes(b"public")
    os.link(source, target)
    with pytest.raises(ValueError, match="staged public input changed"):
        data._copy(source, target, hashlib.sha256(b"public").hexdigest())


def test_strategy_and_other_nonmarket_files_cannot_be_imported(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "manifest.json").write_text(
        json.dumps(dict(kind="generation", files={"strategy.py": {}}))
    )
    monkeypatch.setattr(
        data, "verify_generation", lambda *a: pytest.fail("opened unallowlisted data")
    )
    with pytest.raises(ValueError, match="allowlisted public market"):
        data.import_generation(
            source, tmp_path / "destination", plan=Plan.default(), synthetic=True
        )
    assert not (tmp_path / "destination").exists()


def test_bootstrap_preserves_observed_notice_availability_before_append(tmp_path, monkeypatch):
    generation = fixture_generation(tmp_path, n_symbols=3, weeks=20)
    store = CausalStore.open(generation)
    notice = store.raw_table("notices").iloc[0]
    observed = notices_available_frame(
        [
            dict(
                notice_id=notice.notice_id,
                symbol=notice.symbol,
                available_time=notice.announced_at + pd.Timedelta(hours=3),
            )
        ]
    )
    path = tmp_path / "availability.parquet"
    observed.to_parquet(path, index=False)
    checked = []
    monkeypatch.setattr(
        data,
        "verify_retained_universe",
        lambda store: checked.append(store.kind) or {"organizer_fixture": True},
    )
    root = tmp_path / "paper-data"
    first = data.bootstrap_paper(generation, root, observed_availability=path, synthetic=True)
    forward = CausalStore.open(root / "forward", kind="forward", verify=True)
    pd.testing.assert_frame_equal(forward.raw_table("notices_available"), observed)
    assert checked == ["generation", "forward"]
    assert not first["readiness_evidence"]
    assert (
        data.bootstrap_paper(generation, root, observed_availability=path, synthetic=True) == first
    )
