"""Actual service cycles with a public-feed fixture, a real jailed worker and restart replay."""

import json
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as market_fixture

from crypto_trade.tournament.v12 import paper, paper_data
from crypto_trade.tournament.v12.data import bootstrap_paper
from crypto_trade.tournament.v12.export import export_kit
from crypto_trade.tournament.v12.paths import exclusive, private_root
from crypto_trade.tournament.v12.policy import ROOT, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v12.release import artifact, implementation_identity
from crypto_trade.tournament.v12.service import file_entry


@pytest.mark.parametrize(
    "continuation,crash_after_publication", [(False, False), (True, False), (True, True)]
)
def test_actual_paper_service_append_worker_publication_and_restart(
    tmp_path, monkeypatch, continuation, crash_after_publication
):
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
        "from t12sdk import Book, Position\n"
        "class Fixture:\n"
        " def decide(self, ctx): return Book((Position(ctx.universe[0].symbol, 0.1, 0.2),))\n"
        "def build_strategy(configuration): return Fixture()\n"
    )
    configuration = desk / "configuration.json"
    configuration.write_text("{}")
    owner = paper.claim_data(data_root, desk, "organizer-fixture", "team-01", synthetic=True)
    release = dict(
        schema="top40-v12-paper-release-v1",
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
    if continuation:
        from crypto_trade.tournament.v9.broker import WorkerSpec
        from crypto_trade.tournament.v9.coupled import run_coupled
        from crypto_trade.tournament.v9.engine import EngineConfig
        from crypto_trade.tournament.v9.store import CausalStore
        from crypto_trade.tournament.v12 import paper_continuation as continuous
        from crypto_trade.tournament.v12.policy import ENGINE_POLICY

        replay_start = market_fixture.BASE_END - pd.Timedelta(weeks=1)
        catchup_end = market_fixture.BASE_END - pd.Timedelta(days=1)
        historical = run_coupled(
            strategy,
            CausalStore.open(generation),
            worker=WorkerSpec(
                ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
            ),
            start=replay_start,
            cost_multiplier=1.0,
            end=catchup_end,
            training_start=market_fixture.START,
            warmup_start=market_fixture.START,
            config=EngineConfig.from_policy(ENGINE_POLICY),
            checkpoint_times=[catchup_end],
        )
        for name, series in (
            ("hourly", historical.simulation.hourly_equity),
            ("daily", historical.simulation.daily_returns),
        ):
            path = desk / ("catchup-" + name + ".csv")
            series.to_csv(path)
            release["artifacts"]["catchup_" + name] = file_entry(path)
        account = desk / "catchup-account.json"
        account.write_text(json.dumps(historical.simulation.final_state.to_json()))
        release["artifacts"]["catchup_account"] = file_entry(account)
        release.update(
            schema="top40-v12-continuation-release-v1",
            replay_start=replay_start.isoformat(),
            catchup_end=catchup_end.isoformat(),
            account_reset=False,
            source=file_entry(strategy)["sha256"],
            start=(market_fixture.BASE_END + pd.Timedelta(hours=1)).isoformat(),
        )
    (desk / "release.json").write_text(json.dumps(release))
    # Organizer-only context. This never registers real-team eligibility or launch readiness.
    (desk / "qualification.json").write_text(
        json.dumps(
            dict(
                schema=(
                    "top40-v12-continuation-qualification-v1"
                    if continuation
                    else "top40-v12-paper-qualification-v1"
                ),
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
                        *(
                            ("exact_catchup_parity", "continuous_account", "adapter_review")
                            if continuation
                            else ()
                        ),
                    ),
                    True,
                ),
                evidence=dict(organizer_fixture=file_entry(configuration)),
            )
        )
    )

    original_verify = paper.verify_release
    monkeypatch.setattr(
        paper, "verify_release", lambda p, **k: original_verify(p, **(k | {"synthetic": True}))
    )
    monkeypatch.setattr(paper, "private_root", lambda p, **k: private_root(p, synthetic=True))
    monkeypatch.setattr(paper, "exclusive", lambda p, **k: exclusive(p, synthetic=True))
    monkeypatch.setattr(paper_data, "private_root", lambda p, **k: private_root(p, synthetic=True))
    monkeypatch.setattr(paper, "artifact", lambda e, **k: artifact(e, synthetic=True))
    if continuation:
        monkeypatch.setattr(continuous, "artifact", lambda e, **k: artifact(e, synthetic=True))
    # paper_data imports these two helpers locally; retain actual validation with temporary roots.
    import crypto_trade.tournament.v12.release as releases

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
    if crash_after_publication:
        append_chain = continuous.hashchain.append
        crashed = []

        def interrupted(path, payloads, **kwargs):
            if path == desk / "execution.jsonl" and not crashed:
                crashed.append(True)
                raise RuntimeError("synthetic crash after durable publication acknowledgement")
            return append_chain(path, payloads, **kwargs)

        monkeypatch.setattr(continuous.hashchain, "append", interrupted)
    acknowledged_before_crash = None
    for hours in (2, 6, 10) if continuation else (6, 10, 12):
        market.now = market_fixture.BASE_END + pd.Timedelta(hours=hours, minutes=5)
        if continuation:
            actual_update(root=data_root, held=continuous.holdings(desk))
            if crash_after_publication and hours == 6:
                with pytest.raises(RuntimeError, match="synthetic crash"):
                    continuous.tick(desk, synthetic=True)
                acknowledged_before_crash = continuous.publication_state(desk, [])[1]
                continue
            else:
                continuous.tick(desk, synthetic=True)
        else:
            with pytest.raises(CycleFinished):
                paper.serve(desk)
        assert not (desk / "error.json").exists()
        state = json.loads((desk / "status.json").read_text())["state"]
        assert state == (
            "waiting_for_first_completed_paper_hour" if continuation and hours == 2 else "running"
        )
        if continuation and hours == 2:
            assert not (desk / "performance.json").exists()
    assert len(held_requests) == 3 and held_requests[-1]
    assert continuous.holdings(desk) if continuation else paper.committed_holdings(desk)
    chain = paper.hashchain.read_chain(
        desk / ("execution.jsonl" if continuation else "paper.jsonl")
    )
    assert len(chain) == (1 if crash_after_publication else 2 if continuation else 3)
    assert len(paper.publications(chain)) == 1
    if crash_after_publication:
        assert continuous.publication_state(desk, chain)[1] == acknowledged_before_crash
    report = json.loads((desk / "performance.json").read_text())
    assert report["evidence_class"] == "forward_paper"
    assert report["period"]["end_exclusive"]
    assert not any(request.url.path.endswith("openInterestHist") for request in market.requests)
