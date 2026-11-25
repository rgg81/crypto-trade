"""Task 31: the user's decision -- recorded verbatim, never without the user's words -- and the C2
decision packet it is made from."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import decide, journal
from crypto_trade.tournament.v8.decide import DecisionError, decision_packet, record_decision
from crypto_trade.tournament.v8.integrity import IntegrityReport
from crypto_trade.tournament.v8.official import OfficialResult
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.windows import Stage

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "top40v8_decide.py"
QUOTE = "  Take team-03 and team-11 to paper — not the ensemble.\nThat's my call.  "
CONFIRMED = {
    "record_sha256": "a" * 64,
    "finding": {"kind": "counter_threshold"},
    "critic_record": "b" * 64,
    "reason": "line 4 counts calls",
    "rescinded_by": None,
}
RESCINDED = {**CONFIRMED, "record_sha256": "d" * 64, "rescinded_by": {"reason": "kit bug"}}
DECISION = {"action": "select_desks", "teams": ["team-03", "team-11"]}


def journal_at(tmp_path: Path) -> Path:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    return path


def cli(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        check=False,
        timeout=120,
    )


# --------------------------------------------------------------------------------------------------
# the record


@pytest.mark.parametrize("quote", [None, "", "   ", "\n\t", 7, b"bytes"])
def test_record_decision_requires_a_quote(tmp_path, quote) -> None:
    path = journal_at(tmp_path)
    with pytest.raises(DecisionError, match="verbatim"):
        record_decision(path, quote=quote, decision=DECISION)  # type: ignore[arg-type]
    assert journal.read(path) == []


@pytest.mark.parametrize("decision", [{}, None, ["select"], "select"])
def test_record_decision_requires_what_was_decided(tmp_path, decision) -> None:
    path = journal_at(tmp_path)
    with pytest.raises(DecisionError, match="what was decided"):
        record_decision(path, quote="go", decision=decision)  # type: ignore[arg-type]
    assert journal.read(path) == []


def test_the_quote_is_journaled_verbatim(tmp_path) -> None:
    path = journal_at(tmp_path)
    record = record_decision(path, quote=QUOTE, decision=DECISION)
    stored = journal.read(path)[0]
    assert stored.event_type == journal.USER_DECISION == record.event_type
    assert stored.payload["quote"] == QUOTE  # untrimmed, unnormalised, unparaphrased
    assert stored.payload["decision"] == DECISION


def test_the_cli_refuses_a_decision_without_the_users_words(tmp_path) -> None:
    path = journal_at(tmp_path)
    done = cli("record", "--journal", str(path), "--decision", json.dumps(DECISION))
    assert done.returncode == 2 and "--quote" in done.stderr
    for empty in ("", "   "):
        done = cli("record", "--journal", str(path), "--quote", empty, "--decision", "{}")
        assert done.returncode == 3
        done = cli(
            "record", "--journal", str(path), f"--quote={empty}",
            "--decision", json.dumps(DECISION),
        )  # fmt: skip
        assert done.returncode == 3 and "verbatim" in done.stderr
    for bad in ("not json", "[1, 2]"):
        done = cli("record", "--journal", str(path), "--quote", "go", "--decision", bad)
        assert done.returncode == 3
    assert journal.read(path) == []


def test_the_cli_journals_the_quote_verbatim(tmp_path) -> None:
    path = journal_at(tmp_path)
    done = cli(
        "record", "--journal", str(path), f"--quote={QUOTE}",
        "--decision", json.dumps(DECISION), "--packet-sha256", "ab" * 32,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    quote_file = tmp_path / "quote.txt"
    words = "Ship it.\r\nBut watch the drawdown.\n"
    quote_file.write_bytes(words.encode("utf-8"))
    done = cli(
        "record", "--journal", str(path), "--quote-file", str(quote_file),
        "--decision", json.dumps(DECISION),
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    first, second = journal.read(path)
    assert first.payload["quote"] == QUOTE
    assert first.payload["decision"] == {**DECISION, "packet_sha256": "ab" * 32}
    assert second.payload["quote"] == words


# --------------------------------------------------------------------------------------------------
# the packet


def result(tmp_path: Path, team: str, *, mean: float, sharpe: float, tier: str = "A"):
    rng = np.random.default_rng(int(hashlib.sha256(team.encode()).hexdigest()[:8], 16))
    days = pd.date_range("2021-04-05", periods=300, freq="D", tz="UTC")
    artifacts = {}
    directory = tmp_path / team
    directory.mkdir()
    for multiplier, shift in ((1.0, 0.0), (2.0, -0.0002)):
        daily = pd.Series(rng.normal(mean + shift, 0.02, len(days)), index=days)
        path = directory / f"daily_{multiplier:g}x.csv"
        daily.rename("return").to_csv(path, index_label="day")
        artifacts[path.name] = str(path)
    score = Score(team, team.replace("-", "") * 8, tier, sharpe, sharpe / 2, 0.2, 4, sharpe + 0.1,
                  0.1, 0.7, "")  # fmt: skip
    summary = {
        "sharpe": sharpe + 0.1,
        "max_dd": 0.15,
        "fold_sharpes": [0.1, 0.2],
        "regime_cells": {"bull": {"sharpe": 1.0}},
        "dsr": {"probability": 0.7},
        "stops": {"hit_rate": 0.1},
    }
    integrity = IntegrityReport(True, (), (), (), 0.1, "passed")
    return OfficialResult(
        Stage.IS, score.candidate_sha, "s" * 64, summary, {**summary, "sharpe": sharpe}, score,
        integrity, artifacts,
    )  # fmt: skip


def test_the_packet_shows_every_team_every_positive_sharpe_and_the_finalists(tmp_path) -> None:
    results = {
        "team-01": result(tmp_path, "team-01", mean=0.002, sharpe=1.5),
        "team-02": result(tmp_path, "team-02", mean=0.001, sharpe=0.8),
        "team-03": result(tmp_path, "team-03", mean=-0.001, sharpe=-0.4, tier="B"),
        "team-04": result(tmp_path, "team-04", mean=0.0005, sharpe=-0.05, tier="C"),
    }
    ranked = [results[team].score for team in ("team-01", "team-02", "team-03", "team-04")]
    finalists = ranked[:2]
    pairs = [
        {"a": "team-01", "b": "team-02", "cosine": 0.2, "rho": 0.1, "near_duplicate": False},
        {"a": "team-01", "b": "team-03", "cosine": 0.7, "rho": 0.9, "near_duplicate": True},
        {"a": "team-02", "b": "team-04", "cosine": 0.1, "rho": None, "near_duplicate": False},
    ]
    references = [
        {"name": "ref-long-top10", "kind": "reference", "sharpe_1x": 0.2},
        {"name": "btc-buy-and-hold", "kind": "benchmark", "sharpe_1x": 0.9},
    ]
    packet = decision_packet(
        "r2",
        ranked=ranked,
        finalists=finalists,
        results=results,
        pairs=pairs,
        references=references,
        final=True,
        ledgers={"team-01": {"evaluations": 7, "tampered": False, "oversized": False}},
        witness_findings=[{"kind": "witness_findings", "tampered": ["team-03"], "bits": 4}],
        unscored={"team-05": "no counted submission in this round"},
        faults={"team-02": [{"kind": "organizer_fault", "detail": "bwrap", "attempt": 1}]},
        evaluations={"team-01": {"scorecard_sha256": "c" * 64}},
        rulings={"team-04": [CONFIRMED, RESCINDED]},
        violations={"team-02": [{"critic_record": "e" * 64, "finding": {"kind": "other"}}]},
        organizer_findings=[{"kind": "critic_organizer_finding", "team": "team-03"}],
    )
    json.dumps(packet, allow_nan=False)  # strict JSON
    assert packet["teams"][0]["ledger"] == {"evaluations": 7, "tampered": False, "oversized": False}
    assert packet["teams"][1]["ledger"] is None
    assert packet["witness_findings"][0]["tampered"] == ["team-03"]
    # every team of the round: the unscored and the repaired faults listed, never missing
    assert packet["unscored"] == {"team-05": "no counted submission in this round"}
    assert packet["faults"] == {"team-02": [{"kind": "organizer_fault", "detail": "bwrap",
                                             "attempt": 1}]}  # fmt: skip
    assert packet["teams"][0]["scorecard_sha256"] == "c" * 64  # pinned to what was ranked
    # the critic's record as fields of their own, not only inside the reason
    assert packet["demotions"] == {"team-04": [CONFIRMED]}
    assert packet["rescinds"] == [RESCINDED]
    fourth = packet["teams"][3]["critic"]
    assert fourth["confirmations"] == [CONFIRMED] and fourth["rescinded"] == [RESCINDED]
    assert packet["teams"][1]["critic"]["unconfirmed_violations"][0]["critic_record"] == "e" * 64
    assert packet["organizer_findings"] == [{"kind": "critic_organizer_finding", "team": "team-03"}]
    assert [row["team"] for row in packet["teams"]] == ["team-01", "team-02", "team-03", "team-04"]
    assert [row["position"] for row in packet["teams"]] == [1, 2, 3, 4]
    assert [row["finalist"] for row in packet["teams"]] == [True, True, False, False]
    first = packet["teams"][0]
    for key in ("fold_sharpes_1x", "regime_cells", "dsr", "stops", "max_dd_1x", "sharpe_ci"):
        assert first[key] is not None, key
    assert first["sharpe_ci"]["1x"][0] <= first["sharpe_ci"]["1x"][1]
    assert all(row["divergence"] is None for row in packet["teams"])  # Task 32 fills it
    # every positive Sharpe, at 1x or 2x: team-04 is tier C yet its 1x Sharpe is positive
    assert [row["team"] for row in packet["positive_sharpes"]] == ["team-01", "team-02", "team-04"]
    assert packet["finalists"] == ["team-01", "team-02"]
    assert packet["finalist_correlations"] == [pairs[0]]
    assert packet["near_duplicates"] == [pairs[1]]
    assert packet["teams"][0]["near_duplicates"] == ["team-03"]
    assert packet["references"] == references
    assert decide.packet_sha256(packet) == decide.packet_sha256(json.loads(json.dumps(packet)))
    assert decide.packet_sha256(packet) != decide.packet_sha256({**packet, "final": False})


def test_the_packet_cli_needs_a_ranked_round(tmp_path) -> None:
    path = journal_at(tmp_path)
    done = cli("packet", "--round", "r1", "--journal", str(path), "--out", str(tmp_path / "p"))
    assert done.returncode == 3 and "is_ranked" in done.stderr
