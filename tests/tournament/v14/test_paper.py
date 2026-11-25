"""Generated temporary markets only; no desk, feed, model or external service is started."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.desk.forward_store import ForwardWriter, oi_rows_at, seed
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import UniverseRule
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import BAR_ARRAYS, OI_ARRAYS, CausalStore
from crypto_trade.tournament.v9.synthetic import fixture_frames, write_canonical
from crypto_trade.tournament.v9.universe import build_membership
from crypto_trade.tournament.v14 import paper
from crypto_trade.tournament.v14.export import export_kit
from crypto_trade.tournament.v14.policy import engine_policy
from crypto_trade.tournament.v14.qualification import _persist_run, implementation_identity
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.synthetic import fixture_design

pytestmark = pytest.mark.usefixtures("real_paths_unread", "real_paths_untouched")


@pytest.fixture
def account(tmp_path, monkeypatch, request):
    start = pd.Timestamp("2000-01-03", tz="UTC")
    protocol = json.loads(os.environ.get("V14_PAPER_PROTOCOL_POLICY_SOURCE", "{}"))
    prototype = fixture_design("1" * 64)
    if getattr(request, "param", None) == "seasoned" and not protocol:
        prototype["execution"]["universe_rule"] = dataclasses.asdict(UniverseRule())
        prototype["execution"]["refit_weeks"] = 13
        protocol = {"execution": prototype["execution"]}
    for key, value in protocol.items():
        prototype[key] = value
    rule = engine_policy(prototype).universe
    prehistory = (
        (max(rule.trailing_days, rule.minimum_history_days) + 6) // 7
        + rule.persistence_window_weeks
        + 2
        if protocol
        else 0
    )
    history_start = start - pd.Timedelta(weeks=prehistory)
    frames = fixture_frames(
        start=history_start.isoformat(), weeks=20 + prehistory, n_symbols=2, seed=13
    )
    frames["membership"] = build_membership(
        aggregate_8h(frames["bars_1h"]),
        frames["contracts"],
        notices_from_frame(frames["notices"]),
        pd.date_range(
            history_start, start + pd.Timedelta(weeks=20), freq="W-MON", inclusive="left", unit="us"
        ),
        rule=rule,
    )
    canonical = write_canonical(tmp_path / "canonical", frames)
    historical_id = build_generation(
        canonical, tmp_path / "generations", start=history_start, end=start + pd.Timedelta(weeks=16)
    )
    extended_id = build_generation(
        canonical, tmp_path / "generations", start=history_start, end=start + pd.Timedelta(weeks=20)
    )
    store = CausalStore.open(tmp_path / "generations" / historical_id)
    extended = CausalStore.open(tmp_path / "generations" / extended_id)
    design = fixture_design(store.id)
    design["data"]["coverage"]["start"] = history_start.isoformat()
    for key, value in protocol.items():
        design[key] = value
    kit = tmp_path / "kit"
    export_kit(kit, design=design, synthetic=True)
    source = tmp_path / "source/strategy.py"
    source.parent.mkdir()
    source.write_text(
        "from t14sdk import Book,Position\n"
        "class Fixture:\n"
        " def __init__(self): self.n=0\n"
        " def decide(self,ctx):\n"
        "  self.n+=1\n"
        "  allowed={member.symbol for member in ctx.universe}\n"
        "  positions=(Position('BTCUSDT',.04+.001*(self.n%3),.3),Position('ETHUSDT',.03,.3))\n"
        "  return Book(tuple(position for position in positions if position.symbol in allowed))\n"
        "def build_strategy(configuration): return Fixture()\n"
    )
    worker = WorkerSpec(
        ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), configuration={}, sdk_package="t14sdk"
    )
    policy = engine_policy(design, team="team-01")
    implementation = implementation_identity(worker=worker, policy=policy)
    # The account slice can run while other engineers edit unrelated modules; a final source
    # closure qualification is separate from these temporary accounting and recovery tests.
    monkeypatch.setattr(paper, "implementation_identity", lambda **kwargs: implementation)
    binding = dict(
        design=digest(design),
        source=hashlib.sha256(source.read_bytes()).hexdigest(),
        configuration=digest({}),
        data=store.id,
        implementation=implementation,
        classification="synthetic",
    )
    origin = pd.Timestamp(design["evaluation"]["folds"][0]["start"])
    end = store.end
    checkpoints = [origin + pd.Timedelta(weeks=2), end]
    run = run_coupled(
        source,
        store,
        start=origin,
        end=end,
        worker=worker,
        cost_multiplier=1.0,
        training_start=start,
        warmup_start=history_start,
        horizon_days=7,
        refit_weeks=design["execution"]["refit_weeks"],
        config=EngineConfig(**design["execution"]["engine_config"]),
        policy=policy,
        checkpoint_times=checkpoints,
    )
    assert run.simulation.final_state.holdings
    historical = tmp_path / "historical"
    historical.mkdir()
    artifacts = _persist_run(run, historical, "cost-1.0")
    report = dict(
        schema="top40-v14-numerical-v1",
        binding=binding,
        phase="catchup",
        continuous_accounts=True,
        period=dict(start=origin.isoformat(), end=end.isoformat()),
        artifacts=artifacts,
    )
    report["identity"] = digest(report)
    atomic_json(historical / "report.json", report)
    selection = dict(
        schema="top40-v14-paper-selection-v1",
        team="team-01",
        candidate="3" * 64,
        historical_identity=report["identity"],
        forward_start=(end + pd.Timedelta(hours=3)).isoformat(),
        user_selected=True,
        user_words="Generated organizer rehearsal only.",
        statistical_eligibility=False,
        account_reset=False,
        mode="paper_only",
    )
    atomic_json(tmp_path / "selection.json", selection)
    clock = [end + pd.Timedelta(hours=1)]
    monkeypatch.setattr(paper, "now", lambda: clock[0])
    kwargs = dict(
        historical_report=historical / "report.json",
        binding=binding,
        design=design,
        store=store,
        source=source,
        worker=worker,
        configuration={},
        selection=tmp_path / "selection.json",
        limits=dict(watermark_hours=2, maximum_tick_seconds=120),
    )
    root = tmp_path / "paper"
    return dict(
        root=root,
        store=store,
        extended=extended,
        worker=worker,
        kwargs=kwargs,
        clock=clock,
        end=end,
        selection=selection,
        historical=run,
        canonical=canonical,
    )


def bootstrap(account):
    return paper.bootstrap(account["root"], **account["kwargs"])


def test_bootstrap_carries_exact_historical_cash_holdings_stops_funding_and_learned_path(account):
    result = bootstrap(account)
    marker, entries = paper._stored(account["root"])
    assert result["account_reset"] is False and not result["service_started"]
    assert entries[-1]["state"] == account["historical"].simulation.final_state.to_json()
    assert entries[-1]["learned_identity"] == account["historical"].learned_identity
    assert set(entries[-1]["prefixes"]) == set(paper.FRAMES)
    assert marker["through"] == account["end"].isoformat()
    assert (
        result["user_selected"]
        and not result["statistical_eligibility"]
        and not result["launch_authority"]
    )
    assert bootstrap(account)["release"] == result["release"]


def test_monday_boundary_publication_uses_actual_ready_time_and_defers_fills(account):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=10)
    first = paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    assert first["current_account_through"] == account["end"].isoformat()
    assert first["account"] == account["historical"].simulation.final_state.to_json()
    marker, books = paper._publications(account["root"])
    publication = books[account["end"].isoformat()]
    assert publication["published_at"] == account["clock"][0].isoformat()
    assert publication["status"] == "published" and len(publication["positions"]) == 2
    assert marker["head"] != hashchain.ZERO
    account["clock"][0] = account["end"] + pd.Timedelta(hours=8, minutes=5)
    second = paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    assert second["current_account_through"] == (account["end"] + pd.Timedelta(hours=6)).isoformat()
    assert (
        second["reports"]["bridge"]["period"]["end"]
        == (account["end"] + pd.Timedelta(hours=3)).isoformat()
    )
    assert second["reports"]["forward"]["weeks"][0]["partial"]
    assert second["reports"]["forward"]["weeks"][0]["hours"] == 3
    assert second["reports"]["forward"]["evidence_class"] == "organizer_synthetic_forward_paper"
    _, entries = paper._stored(account["root"])
    fills = []
    for entry in entries[1:]:
        for artifact in entry["artifacts"]:
            if Path(artifact["path"]).name == "fills.jsonl":
                fills.extend(
                    json.loads(line) for line in Path(artifact["path"]).read_text().splitlines()
                )
    assert any(
        pd.Timestamp(fill["time"]) == account["end"] + pd.Timedelta(hours=3) for fill in fills
    )
    assert second["account"]["holdings"]


def test_restart_replays_origin_preserves_all_eight_prefixes_and_writes_only_delta_rows(account):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=5)
    paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    account["clock"][0] = account["end"] + pd.Timedelta(hours=10)
    status = paper.tick(
        account["root"], store=CausalStore.open(account["extended"].root), worker=account["worker"]
    )
    _, entries = paper._stored(account["root"])
    assert entries[-1]["state"] == status["account"]
    for name in paper.FRAMES:
        retained = []
        for entry in entries:
            artifact = next(
                artifact
                for artifact in entry["artifacts"]
                if Path(artifact["path"]).name == name + ".jsonl"
            )
            retained.extend(Path(artifact["path"]).read_bytes().splitlines(keepends=True))
        assert len(retained) == entries[-1]["prefixes"][name]["rows"]
        assert paper._fingerprint(retained) == entries[-1]["prefixes"][name]["sha256"]


def test_missed_publication_has_no_backdated_order_and_preserves_original_account_origin(account):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=10, minutes=5)
    status = paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    _, books = paper._publications(account["root"])
    book = books[account["end"].isoformat()]
    assert book["status"] == "missed" and book["positions"] == []
    assert pd.Timestamp(book["published_at"]).ceil("h") > pd.Timestamp(
        status["current_account_through"]
    )
    assert status["account"]["holdings"]
    assert (
        paper._stored(account["root"])[1][0]["state"]
        == account["historical"].simulation.final_state.to_json()
    )


@pytest.mark.parametrize(
    "defect", ["data_prefix", "publication_rollback", "artifact", "state", "clock"]
)
def test_refusal_keeps_acknowledged_holdings_and_retains_failed_attempt(account, defect):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=10)
    paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    marker = json.loads((account["root"] / "execution-ack.json").read_text())
    _, entries = paper._stored(account["root"])
    before = entries[-1]["state"]
    account["clock"][0] = account["end"] + pd.Timedelta(hours=8)
    if defect == "data_prefix":
        target = account["extended"].root / "bars/close.npy"
        target.chmod(0o600)
        values = np.load(target).copy()
        values[0, 0] *= 2
        np.save(target, values, allow_pickle=False)
    elif defect == "publication_rollback":
        atomic_json(account["root"] / "publication-ack.json", dict(head=hashchain.ZERO, books={}))
    elif defect == "artifact":
        target = Path(entries[-1]["artifacts"][0]["path"])
        target.chmod(0o600)
        target.write_bytes(b"changed\n")
    elif defect == "state":
        atomic_json(
            account["root"] / "execution-ack.json",
            marker | dict(through=account["end"].isoformat() + "changed"),
        )
        marker = json.loads((account["root"] / "execution-ack.json").read_text())
    else:
        account["clock"][0] = account["end"]
    with pytest.raises((ValueError, RuntimeError)):
        paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    assert json.loads((account["root"] / "execution-ack.json").read_text()) == marker
    assert entries[-1]["state"] == before
    attempts = hashchain.read_chain(account["root"] / "attempts.jsonl")
    assert attempts[-1]["status"] == "refused" and attempts[-1]["original_clock_preserved"]


def test_user_selection_cannot_reset_account_or_retroactively_activate(account):
    selection = account["selection"] | dict(account_reset=True)
    atomic_json(account["kwargs"]["selection"], selection)
    with pytest.raises(PermissionError):
        bootstrap(account)
    atomic_json(account["kwargs"]["selection"], account["selection"])
    account["clock"][0] = account["end"] + pd.Timedelta(hours=4)
    with pytest.raises(ValueError, match="future"):
        bootstrap(account)


def test_foreground_serve_reads_local_store_and_never_installs_a_service(account):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=10)
    result = paper.serve(
        account["root"],
        store_root=account["extended"].root,
        worker=account["worker"],
        poll_seconds=1,
        max_cycles=1,
    )
    assert result["real_orders"] is False and result["model_calls_during_trading"] is False
    assert paper.report(account["root"], worker=account["worker"]) == result


def test_symlink_paper_root_cannot_create_files_outside_guard(account, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        paper.bootstrap(alias / "paper", **account["kwargs"])
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("interruption", ["publication", "execution"])
def test_canonical_recovery_retains_unacknowledged_attempts_without_backdating(
    account, monkeypatch, interruption
):
    bootstrap(account)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=10)
    original = paper.atomic_json
    interrupted = []

    def once(path, value):
        if Path(path).name == interruption + "-ack.json" and not interrupted:
            interrupted.append(True)
            raise RuntimeError("synthetic interruption before durable acknowledgement")
        return original(path, value)

    monkeypatch.setattr(paper, "atomic_json", once)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    old_marker = json.loads((account["root"] / "execution-ack.json").read_text())
    assert old_marker["through"] == account["end"].isoformat()
    account["clock"][0] = account["end"] + pd.Timedelta(hours=4, minutes=10)
    status = paper.tick(account["root"], store=account["extended"], worker=account["worker"])
    _, books = paper._publications(account["root"])
    book = books[account["end"].isoformat()]
    if interruption == "publication":
        assert book["published_at"] == account["clock"][0].isoformat()
        assert book["status"] == "missed"
        assert len(hashchain.read_chain(account["root"] / "publication.jsonl")) == 2
    else:
        assert (
            book["published_at"] == (account["end"] + pd.Timedelta(hours=2, minutes=10)).isoformat()
        )
        assert len(hashchain.read_chain(account["root"] / "execution.jsonl")) == 3
    assert status["account"]["holdings"]
    attempts = hashchain.read_chain(account["root"] / "attempts.jsonl")
    assert any(entry["status"] == "refused" for entry in attempts)
    assert attempts[-1]["status"] == "completed"


def test_native_forward_append_lineage_preserves_held_account_and_committed_rows(account):
    bootstrap(account)
    forward = account["root"].parent / "forward"
    seed(account["store"].root, forward, now=account["clock"][0])
    end = account["end"] + pd.Timedelta(hours=6)
    writer = ForwardWriter(forward)
    old_rows, old_oi = writer.rows, writer.oi_rows
    rows = int((end - writer.start) / pd.Timedelta(hours=1))
    oi_rows = oi_rows_at(writer.start, end)
    writer.prepare(rows=rows, oi_rows=oi_rows, symbols=[])
    for column, symbol in enumerate(writer.symbols):
        source = account["extended"].symbols.index(symbol)
        bar_rows = np.arange(old_rows, rows)
        oi_indices = np.arange(old_oi, oi_rows)
        writer.stage_rows(
            BAR_ARRAYS,
            column,
            bar_rows,
            {name: account["extended"].raw_array(name)[bar_rows, source] for name in BAR_ARRAYS},
        )
        writer.stage_rows(
            OI_ARRAYS,
            column,
            oi_indices,
            {name: account["extended"].raw_array(name)[oi_indices, source] for name in OI_ARRAYS},
        )
    segments = {}
    for name, column in (
        ("bars_1h", "open_time"),
        ("open_interest_1h", "hour"),
        ("funding", "funding_time"),
        ("membership", "week"),
    ):
        frame = pd.read_parquet(account["canonical"] / (name + ".parquet"))
        start = (
            writer.start + pd.Timedelta(hours=old_oi)
            if name == "open_interest_1h"
            else account["end"]
        )
        cutoff = writer.start + pd.Timedelta(hours=oi_rows) if name == "open_interest_1h" else end
        new = frame[(frame[column] >= start) & (frame[column] < cutoff)].reset_index(drop=True)
        if name in ("funding", "membership"):
            whole = frame[frame[column] < end].reset_index(drop=True)
            writer.replace_table(name, whole)
        if name in ("bars_1h", "funding"):
            new["available_time"] = pd.Series(
                [end + pd.Timedelta(hours=2)] * len(new), dtype="datetime64[us, UTC]"
            )
        segments[name] = new
    writer.commit(
        funding_end=end,
        membership_through=account["end"],
        segment=segments,
        meta={},
        at=end + pd.Timedelta(hours=2),
    )
    account["clock"][0] = end + pd.Timedelta(hours=2, minutes=5)
    current = CausalStore.open(forward, kind="forward", verify=True)
    status = paper.tick(account["root"], store=current, worker=account["worker"])
    assert status["account"]["holdings"]
    _, entries = paper._stored(account["root"])
    assert entries[-1]["data"]["base"] == account["store"].id
    assert entries[-1]["data"]["append_entries"] == 2
    assert entries[-1]["data"]["append_head"] == hashchain.head(
        hashchain.read_chain(forward / "appendlog.jsonl")
    )


def test_source_artifact_cannot_replace_the_original_binding_after_bootstrap(account):
    bootstrap(account)
    source = account["kwargs"]["source"]
    source.write_text(source.read_text() + "\n# synthetic source change\n")
    release = json.loads((account["root"] / "release.json").read_text())
    release["artifacts"]["source"] = paper._file(source)
    atomic_json(account["root"] / "release.json", release)
    account["clock"][0] = account["end"] + pd.Timedelta(hours=2, minutes=10)
    with pytest.raises(ValueError, match="source freeze"):
        paper.tick(account["root"], store=account["extended"], worker=account["worker"])
