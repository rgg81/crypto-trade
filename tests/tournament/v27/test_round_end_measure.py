"""The mandatory round-end measurement: a lane entry with no researcher main is still measured."""

from __future__ import annotations

import json
import types

from crypto_trade.tournament.v27 import conformance
from crypto_trade.tournament.v27.native import ResearchCoordinator
from crypto_trade.tournament.v27.service import OrganizerService


def test_round_end_auto_measure_produces_a_measured_book(tmp_path):
    edition = conformance.build_edition(tmp_path / "edition")
    organizer = OrganizerService(
        design=edition["design"],
        store=edition["store"],
        worker=edition["worker"],
        root=tmp_path / "service",
        classification="synthetic",
    )
    organizer.admit("team-01", 1)
    stage = tmp_path / "stage"
    lane = stage / "lane"
    lane.mkdir(parents=True)
    template = (edition["root"] / "kit" / "templates" / "strategy.py").read_text()
    (lane / "strategy.py").write_text(template)
    (lane / "configuration.json").write_text(
        json.dumps(
            dict(
                per_side=1,
                lookback_hours=168,
                momentum_hours=24,
                stop_multiple=3.0,
                vol_target=0.05,
                max_gross=0.8,
            )
        )
    )
    spec = types.SimpleNamespace(team="team-01", stage=str(stage))
    service = types.SimpleNamespace(organizer=organizer, number=1, root=organizer.root)
    coord = types.SimpleNamespace(service=service)

    state = ResearchCoordinator._measure_lane_entry(coord, spec)

    assert state is not None, "the host must measure a lane entry left without a main"
    assert state["status"] == "finished"
    assert state["main"]
    assert state["stopping_reason"] == "host_round_end_measurement"
    assert "measurement" in state
    assert (lane / "feedback.json").is_file()
    assert (lane / "feedback.md").is_file()
    feedback = json.loads((lane / "feedback.json").read_text())
    assert feedback["identity"] == state["main"]
    assert feedback["evidence_scope"] == "training_only"
    # the measured book is recorded as the round's main
    with organizer.ledger.transaction() as db:
        row = db.execute(
            "SELECT main FROM rounds WHERE team='team-01' AND number=1"
        ).fetchone()
    assert row["main"] == state["main"]


def test_round_end_auto_measure_none_when_lane_empty(tmp_path):
    edition = conformance.build_edition(tmp_path / "edition")
    organizer = OrganizerService(
        design=edition["design"],
        store=edition["store"],
        worker=edition["worker"],
        root=tmp_path / "service",
        classification="synthetic",
    )
    organizer.admit("team-01", 1)
    stage = tmp_path / "stage"
    (stage / "lane").mkdir(parents=True)
    spec = types.SimpleNamespace(team="team-01", stage=str(stage))
    service = types.SimpleNamespace(organizer=organizer, number=1, root=organizer.root)
    coord = types.SimpleNamespace(service=service)
    assert ResearchCoordinator._measure_lane_entry(coord, spec) is None