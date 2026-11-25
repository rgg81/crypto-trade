"""The shared data repository: written once, read by id, a second edition adds zero bytes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.synthetic import make_fixture_store


@pytest.fixture
def repo_root(tmp_path, monkeypatch):
    monkeypatch.setenv("CRYPTO_DATA_ROOT", str(tmp_path / "crypto-data"))
    return tmp_path / "crypto-data"


def test_register_resolve_and_reuse(repo_root, tmp_path):
    gen = make_fixture_store(tmp_path / "gen", n_symbols=10, weeks=16, start="2000-01-03")
    first = repo.register_generation(gen)
    assert first["reused"] is False
    resolved = repo.resolve_generation(first["id"])
    assert resolved == repo.generations_root() / first["id"]
    # a second edition registering the same generation reuses it; no second copy
    second = repo.register_generation(gen)
    assert second["reused"] is True
    assert second["id"] == first["id"]
    assert len(list(repo.generations_root().iterdir())) == 1
    index = repo.load_index()
    assert first["id"] in index


def test_resolve_refuses_unknown_id(repo_root):
    with pytest.raises(ValueError, match="not in the shared repository"):
        repo.resolve_generation("f" * 64)


def test_gc_keeps_referenced_and_reclaims_the_rest(repo_root, tmp_path):
    gen_a = make_fixture_store(tmp_path / "a", n_symbols=10, weeks=16, start="2000-01-03", seed=1)
    gen_b = make_fixture_store(tmp_path / "b", n_symbols=10, weeks=16, start="2000-01-03", seed=2)
    a = repo.register_generation(gen_a)
    b = repo.register_generation(gen_b)
    result = repo.gc(keep=[a["id"]])
    assert a["id"] in result["kept"]
    assert b["id"] in result["removed"]
    assert result["bytes_reclaimed"] > 0
    assert (repo.generations_root() / a["id"]).exists()
    assert not (repo.generations_root() / b["id"]).exists()