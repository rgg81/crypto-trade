import dataclasses
import json

import pytest

from crypto_trade.tournament.v9.acquire.archives import ArchiveKey
from crypto_trade.tournament.v10.acquire import ResearchScope, catalog, fetch


@pytest.fixture
def scope():
    return ResearchScope(
        schema="top40-v10-research-data-scope-v1",
        market="binance-usdm",
        start="2020-01-01T00:00:00Z",
        end="2020-03-01T00:00:00Z",
        purpose="exposed_history_research",
        evaluation_mode="prospective",
        user_words="organizer fixture",
        exposure_evidence_sha256="a" * 64,
    )


def test_scope_includes_only_complete_months_and_cannot_claim_historical_final(scope):
    assert scope.periods() == ("2020-01", "2020-02")
    for change in (
        dict(end="2020-03-02T00:00:00Z"),
        dict(evaluation_mode="fresh_history"),
        dict(purpose="final"),
        dict(exposure_evidence_sha256="unknown"),
        dict(end="2100-01-01T00:00:00Z"),
    ):
        with pytest.raises(ValueError):
            ResearchScope(**(dataclasses.asdict(scope) | change))


def test_cross_boundary_archive_refused_before_any_download(scope, tmp_path, monkeypatch):
    import crypto_trade.tournament.v10.acquire as module

    (tmp_path / "catalog.json").write_text(
        json.dumps(dict(scope=scope.identity, symbols=["BTCUSDT"]))
    )
    monkeypatch.setattr(
        module,
        "enumerate_keys",
        lambda *a, **kw: (
            [ArchiveKey("klines_1h_monthly", "BTCUSDT", "2020-03")],
            {},
        ),
    )
    monkeypatch.setattr(module, "ArchiveStore", lambda *a, **kw: pytest.fail("download opened"))
    with pytest.raises(ValueError, match="research boundary"):
        fetch(scope, tmp_path, "klines_1h_monthly", synthetic=True)
    assert not (tmp_path / "archives").exists()


def test_cached_catalog_requires_the_same_scope_and_refuses_aliases(scope, tmp_path):
    target = tmp_path / "catalog.json"
    target.write_text(json.dumps(dict(scope="b" * 64, symbols=[])))
    with pytest.raises(ValueError, match="another research scope"):
        catalog(scope, tmp_path, synthetic=True)
    target.unlink()
    actual = tmp_path / "elsewhere.json"
    actual.write_text("{}")
    target.symlink_to(actual)
    with pytest.raises(ValueError, match="aliases"):
        catalog(scope, tmp_path, synthetic=True)
