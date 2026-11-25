"""Actual service cycles with a public-feed fixture, a real jailed worker and restart replay."""

import json
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as market_fixture

from crypto_trade.tournament.v11 import paper, paper_data
from crypto_trade.tournament.v11.data import bootstrap_paper
from crypto_trade.tournament.v11.export import export_kit
from crypto_trade.tournament.v11.paths import exclusive, private_root
from crypto_trade.tournament.v11.policy import ROOT, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v11.release import artifact, implementation_identity
from crypto_trade.tournament.v11.service import file_entry


def test_actual_paper_service_append_worker_publication_and_restart(tmp_path, monkeypatch):
    generation = market_fixture.generation(tmp_path)
    market = market_fixture.Market(now=market_fixture.BASE_END + pd.Timedelta(hours=6, minutes=5))
    data_root, desk, kit = (tmp_path / name for name in ("market", "desk", "kit"))
    desk.mkdir()
    bootstrap_paper(generation, data_root, synthetic=True)
    export_kit(
        kit,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(),
        synthetic=True,
    )
    bundle = desk / "bundle"
    bundle.mkdir()
    strategy = bundle / "strategy.py"
    strategy.write_text(
        "from t11sdk import Book, Position\n"
        "class Fixture:\n"
        " def decide(self, ctx): return Book((Position(ctx.universe[0].symbol, 0.1, 0.2),))\n"
        "def build_strategy(configuration): return Fixture()\n"
    )
    configuration = desk / "configuration.json"
    configuration.write_text("{}")
    owner = paper.claim_data(data_root, desk, "organizer-fixture", "team-01", synthetic=True)
    release = dict(
        schema="top40-v11-paper-release-v1",
        team="team-01",
        mode="paper_only",
        synthetic=True,
        research_release="organizer-fixture",
        research_implementation=implementation_identity(),
        paper_implementation=paper.code_inventory(),
        start=market_fixture.BASE_END.isoformat(),
        training_start=market_fixture.START.isoformat(),
        warmup_start=market_fixture.START.isoformat(),
        outcome_horizon_days=7,
        initial_equity=100000.0,
        cost_multiplier=1.0,
        data_root=str(data_root),
        sdk_parent=str(kit),
        artifacts=dict(
            strategy=file_entry(strategy),
            configuration=file_entry(configuration),
            kit=file_entry(kit / "manifest.json"),
            data_owner=owner,
        ),
    )
    (desk / "release.json").write_text(json.dumps(release))
    # Organizer-only context. This never registers real-team eligibility or launch readiness.
    (desk / "qualification.json").write_text(
        json.dumps(
            dict(
                schema="top40-v11-paper-qualification-v1",
                passed=True,
                synthetic_fixture_only=True,
                release_sha256=file_entry(desk / "release.json")["sha256"],
                checks=dict.fromkeys(
                    (
                        "source_and_configuration",
                        "research_release",
                        "sealed_evidence",
                        "retained_history",
                        "selected_by_user",
                    ),
                    True,
                ),
                evidence=dict(organizer_fixture=file_entry(configuration)),
            )
        )
    )

    original_verify = paper.verify_release
    monkeypatch.setattr(paper, "verify_release", lambda p, **k: original_verify(p, synthetic=True))
    monkeypatch.setattr(paper, "private_root", lambda p, **k: private_root(p, synthetic=True))
    monkeypatch.setattr(paper, "exclusive", lambda p, **k: exclusive(p, synthetic=True))
    monkeypatch.setattr(paper_data, "private_root", lambda p, **k: private_root(p, synthetic=True))
    monkeypatch.setattr(paper, "artifact", lambda e, **k: artifact(e, synthetic=True))
    # paper_data imports these two helpers locally; retain actual validation with temporary roots.
    import crypto_trade.tournament.v11.release as releases

    monkeypatch.setattr(releases, "private_root", lambda p, **k: private_root(p, synthetic=True))
    monkeypatch.setattr(paper, "now", lambda: market.now)

    class Timestamp(pd.Timestamp):
        @classmethod
        def now(cls, **kwargs):
            return market.now

    monkeypatch.setattr(paper_data, "pd", SimpleNamespace(Timestamp=Timestamp))
    original_proxy = paper_data.PaperProxy

    def proxy(**kwargs):
        value = original_proxy(
            transport=httpx.MockTransport(market.handler), pace_seconds=0, **kwargs
        )
        value._wall_now = lambda: market.now
        return value

    monkeypatch.setattr(paper_data, "PaperProxy", proxy)
    make_client = paper_data.notices.make_client
    monkeypatch.setattr(
        paper_data.notices,
        "make_client",
        lambda **k: make_client(transport=httpx.MockTransport(market.handler), **k),
    )
    watch, append = paper_data.delist_watch.watch_once, paper_data.live_append.append_live
    monkeypatch.setattr(
        paper_data.delist_watch,
        "watch_once",
        lambda *a, **k: watch(*a, **k, clock=lambda: market.now),
    )
    monkeypatch.setattr(
        paper_data.live_append,
        "append_live",
        lambda *a, **k: append(*a, **k, clock=lambda: market.now),
    )
    held_requests = []
    update = paper_data.update

    def actual_update(**kwargs):
        held_requests.append(kwargs["held"])
        return update(**kwargs)

    monkeypatch.setattr(paper_data, "update", actual_update)

    class CycleFinished(BaseException):
        pass

    def stop(seconds):
        raise CycleFinished

    monkeypatch.setattr(
        paper, "time", SimpleNamespace(sleep=stop, monotonic=__import__("time").monotonic)
    )
    for hours in (6, 10, 12):
        market.now = market_fixture.BASE_END + pd.Timedelta(hours=hours, minutes=5)
        with pytest.raises(CycleFinished):
            paper.serve(desk)
        assert not (desk / "error.json").exists()
        assert json.loads((desk / "status.json").read_text())["state"] == "running"
    assert len(held_requests) == 3 and held_requests[-1]
    assert paper.committed_holdings(desk)
    chain = paper.hashchain.read_chain(desk / "paper.jsonl")
    assert len(chain) == 3 and len(paper.publications(chain)) == 1
    report = json.loads((desk / "performance.json").read_text())
    assert report["evidence_class"] == "forward_paper"
    assert report["period"]["end_exclusive"]
    assert not any(request.url.path.endswith("openInterestHist") for request in market.requests)
