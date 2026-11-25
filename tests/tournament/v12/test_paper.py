import pandas as pd
import pytest

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig, simulate
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v12 import paper as runner
from crypto_trade.tournament.v12.export import export_kit
from crypto_trade.tournament.v12.paper import (
    FRAMES,
    committed_holdings,
    confined,
    extend,
    persist_books,
    publications,
    rows,
)
from crypto_trade.tournament.v12.paper_data import PaperProxy
from crypto_trade.tournament.v12.policy import ENGINE_POLICY, ROOT, OuterPolicy, ResearchLimits


def test_published_history_cannot_be_changed_or_repeated():
    old = {name: [{"time": "t0", "value": 1.0}] for name in FRAMES}
    new = {name: [*old[name], {"time": "t1", "value": 2.0}] for name in FRAMES}
    assert all(len(value) == 1 for value in extend(old, new).values())
    assert all(not value for value in extend(new, new).values())
    new["fills"][0] = {"time": "t0", "value": 3.0}
    with pytest.raises(RuntimeError, match="parity"):
        extend(old, new)


def test_duplicate_weekly_publication_is_refused():
    entry = {"books": [{"decision_time": "2026-11-02T00:00:00Z", "published_at": "p"}]}
    assert len(publications([entry])) == 1
    with pytest.raises(RuntimeError, match="twice"):
        publications([entry, entry])


def test_publication_acknowledgement_follows_durable_write_across_hour(tmp_path, monkeypatch):
    clock = [pd.Timestamp("2026-11-02T05:59:58Z")]
    append = hashchain.append

    def slow_append(*args, **kwargs):
        result = append(*args, **kwargs)
        clock[0] = pd.Timestamp("2026-11-02T06:00:01Z")
        return result

    monkeypatch.setattr(hashchain, "append", slow_append)
    monkeypatch.setattr(runner, "now", lambda: clock[0])
    book = dict(decision_time="2026-11-02T00:00:00Z", positions=[])
    path = tmp_path / "books.jsonl"
    acknowledged = persist_books(path, [book])
    assert pd.Timestamp(acknowledged) == clock[0]
    assert pd.Timestamp(acknowledged).ceil("h") == pd.Timestamp("2026-11-02T07:00:00Z")
    original = path.read_bytes()
    persist_books(path, [book])
    assert path.read_bytes() == original
    with pytest.raises(RuntimeError, match="staged paper book changed"):
        persist_books(path, [dict(book, positions=[{"symbol": "OLDUSDT"}])])


def test_committed_holdings_survive_restart_and_leave_the_universe(tmp_path):
    assert committed_holdings(tmp_path) == []
    chain = hashchain.append(tmp_path / "paper.jsonl", [dict(positions={"OLDUSDT": {}})], chain=[])
    assert committed_holdings(tmp_path) == ["OLDUSDT"]
    hashchain.append(tmp_path / "paper.jsonl", [dict(positions={})], chain=chain)
    assert committed_holdings(tmp_path) == []


def test_data_store_cannot_be_claimed_by_another_paper_desk(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    first = runner.claim_data(root, tmp_path / "desk-1", "release", "team-01", synthetic=True)
    assert (
        runner.claim_data(root, tmp_path / "desk-1", "release", "team-01", synthetic=True) == first
    )
    with pytest.raises(ValueError, match="exclusively"):
        runner.claim_data(root, tmp_path / "desk-2", "release", "team-02", synthetic=True)


def test_paper_restart_refuses_a_different_internally_valid_sdk(tmp_path):
    import json

    from crypto_trade.tournament.v12.release import implementation_identity
    from crypto_trade.tournament.v12.service import file_entry

    desk, data, kit = (tmp_path / name for name in ("desk", "data", "kit"))
    desk.mkdir()
    data.mkdir()
    export_kit(
        kit,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(),
        synthetic=True,
    )
    owner = runner.claim_data(data, desk, "research", "team-01", synthetic=True)
    release = dict(
        schema="top40-v12-paper-release-v1",
        team="team-01",
        mode="paper_only",
        synthetic=True,
        paper_implementation=runner.code_inventory(),
        research_implementation=implementation_identity(),
        research_release="research",
        data_root=str(data),
        sdk_parent=str(kit),
        artifacts=dict(kit=file_entry(kit / "manifest.json"), data_owner=owner),
    )
    (desk / "release.json").write_text(json.dumps(release))
    assert runner.verify_release(desk, synthetic=True) == release
    replacement = tmp_path / "replacement"
    export_kit(
        replacement,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(maximum_block_loss=0.09),
        synthetic=True,
    )
    kit.rename(tmp_path / "original-kit")
    replacement.rename(kit)
    with pytest.raises(ValueError, match="artifact digest changed"):
        runner.verify_release(desk, synthetic=True)


@pytest.mark.parametrize("value", [None, "unavailable: EPERM", 0, True])
def test_unconfined_worker_is_refused(value):
    with pytest.raises(RuntimeError, match="confinement"):
        confined({"landlock": value})
    confined({"landlock": 6})


def test_v12_does_not_acquire_or_fabricate_open_interest():
    with PaperProxy() as proxy:
        frame = proxy.open_interest_hist("BTCUSDT", start=None, end=None)
    assert frame.empty
    assert list(frame.columns) == ["create_time", "symbol", "oi", "oi_value"]


def test_paper_replay_uses_the_frozen_training_contract(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from crypto_trade.tournament.v12.service import file_entry

    start = pd.Timestamp("2026-11-02T00:00:00Z")
    configuration = tmp_path / "configuration.json"
    configuration.write_text(json.dumps(dict(training=dict(horizon_days=3, refit_weeks=5))))
    source = tmp_path / "strategy.py"
    source.write_text("organizer mock boundary")
    (tmp_path / "release.json").write_text("{}")
    release = dict(
        start=start.isoformat(),
        data_root=str(tmp_path / "data"),
        team="team-01",
        cost_multiplier=1.0,
        initial_equity=100000,
        sdk_parent=str(tmp_path / "sdk"),
        training_start="2021-10-04T00:00:00Z",
        warmup_start="2021-10-04T00:00:00Z",
        outcome_horizon_days=7,
        artifacts=dict(configuration=file_entry(configuration), strategy=file_entry(source)),
    )
    qualification = dict(
        schema="top40-v12-paper-qualification-v1",
        passed=True,
        release_sha256=file_entry(tmp_path / "release.json")["sha256"],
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
        evidence=dict(configuration=file_entry(configuration)),
    )
    (tmp_path / "qualification.json").write_text(json.dumps(qualification))
    monkeypatch.setattr(runner, "verify_release", lambda *a, **k: release)
    monkeypatch.setattr(runner, "now", lambda: start + pd.Timedelta(hours=6))
    monkeypatch.setattr(runner.delist_watch, "read_notices_log", lambda *a: [])
    monkeypatch.setattr(runner.delist_watch, "health_of", lambda *a: SimpleNamespace(state="OK"))
    monkeypatch.setattr(runner.live_append, "check_notices_binding", lambda *a: None)
    monkeypatch.setattr(
        runner.CausalStore,
        "open",
        lambda *a, **k: SimpleNamespace(end=start + pd.Timedelta(hours=4)),
    )

    class CapturedError(Exception):
        pass

    def replay(*args, **kwargs):
        assert kwargs["horizon_days"] == 3 and kwargs["refit_weeks"] == 5
        assert kwargs["training_start"] == pd.Timestamp(release["training_start"])
        assert kwargs["warmup_start"] == pd.Timestamp(release["warmup_start"])
        assert kwargs["worker"].sdk_package == "t12sdk"
        raise CapturedError

    monkeypatch.setattr(runner, "run_coupled", replay)
    with pytest.raises(CapturedError):
        runner.tick(tmp_path, synthetic=True)


def test_real_worker_replay_preserves_publications_and_matches_engine(tmp_path):
    store = CausalStore.open(make_fixture_store(tmp_path / "fixture", n_symbols=10, weeks=20))
    kit = tmp_path / "kit"
    export_kit(
        kit,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(14, 0.10, 0.0),
        synthetic=True,
    )
    submission = tmp_path / "submission"
    submission.mkdir()
    source = submission / "strategy.py"
    source.write_text(
        "from t12sdk import Book, Position\n"
        "class Strategy:\n"
        " def decide(self, ctx):\n"
        "  return Book((Position(ctx.universe[0].symbol, 0.1, 0.2),))\n"
        "def build_strategy(configuration=None): return Strategy()\n"
    )
    worker = WorkerSpec(ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk")
    config = EngineConfig.from_policy(ENGINE_POLICY)
    start = store.start + pd.Timedelta(weeks=18)
    publication = (start + pd.Timedelta(hours=5, minutes=10)).isoformat()

    def run(hours):
        return run_coupled(
            source,
            store,
            start=start,
            end=start + pd.Timedelta(hours=hours),
            worker=worker,
            cost_multiplier=2.0,
            training_start=store.start,
            warmup_start=store.start,
            publication_times={start.isoformat(): publication},
            on_up=confined,
            config=config,
        )

    first, second = run(4), run(9)
    assert first.stream.weeks[0].status == "valid"
    assert first.simulation.fills.empty  # Actual publication was later than the simulated hours.
    delta = extend(rows(first), rows(second))
    assert delta["fills"]
    assert min(pd.Timestamp(row["time"]) for row in delta["fills"]) >= pd.Timestamp(
        publication
    ).ceil("h")
    batch = simulate(
        second.stream.weeks,
        second.market,
        start=start,
        end=start + pd.Timedelta(hours=9),
        cost_multiplier=2.0,
        config=config,
    )
    pd.testing.assert_series_equal(second.simulation.hourly_equity, batch.hourly_equity)
    pd.testing.assert_frame_equal(second.simulation.fills, batch.fills)
    pd.testing.assert_frame_equal(second.simulation.funding, batch.funding)
    assert all(not value for value in extend(rows(second), rows(second)).values())
