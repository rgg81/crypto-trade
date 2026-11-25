"""A5: the check-edition conformance gate runs green on synthetic roots, and rejects a broken roster.

The gate exercises the single implementations together (acceptance, continuation, reporting) plus a
synthetic round, so a coupling defect is found here in minutes rather than on a live field.
"""

from __future__ import annotations

import copy

import pytest

from crypto_trade.tournament.v16 import conformance
from crypto_trade.tournament.v16.synthetic import fixture_design


def test_check_edition_green(tmp_path):
    result = conformance.check_edition(tmp_path / "edition")
    assert result["passed"], result
    for name in ("round", "paper_cycle", "append_rehearsal", "roster", "report"):
        assert result["parts"][name]["passed"], (name, result["parts"][name])
    assert result["parts"]["paper_cycle"]["forward_hours"] > 0
    assert result["parts"]["append_rehearsal"]["extension"]["verified"] is True


def test_roster_rejects_duplicate_team():
    design = fixture_design("1" * 64)
    design["roster"]["assignments"].append(copy.deepcopy(design["roster"]["assignments"][0]))
    result = conformance.check_roster(design)
    assert result["passed"] is False
    assert any("duplicate" in problem for problem in result["problems"])


def test_roster_rejects_empty_field():
    design = fixture_design("1" * 64)
    design["roster"]["assignments"] = []
    result = conformance.check_roster(design)
    assert result["passed"] is False