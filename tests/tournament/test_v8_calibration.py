"""Task 37: the calibration on real IS data (``calibration``, ``scripts/top40v8_calibrate.py``).

The organizer's own strategies -- the references, the degenerate probes and the seeded random
rank-rule fixtures -- run through the official evaluator on the IS mount; the null of the fixture
pairs re-sets the near-duplicate thresholds (max of the spec value and the 99th percentile); the
receipt's sha256 is the policy's ``calibration_receipt``. The script refuses to run, and so to
write a receipt, unless the IS mount verifies.

The script's runs are tested on the fixture mount through the real CLI (a subprocess). The
committed receipt is checked against the policy and against the code that must reproduce it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    calibration,
    docs,
    integrity,
    loaded,
    references,
    source_review,
)
from crypto_trade.tournament.v8.books import load_strategy, run_in_process
from crypto_trade.tournament.v8.integrity import policy_limits
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, stage_mondays

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "top40v8_calibrate.py"
IS_START, IS_END = stage_bounds(Stage.IS)
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")


@pytest.fixture(scope="module")
def generation(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("calibration"), weeks=331, start="2020-01-06")


@pytest.fixture(scope="module")
def mount(generation) -> Path:
    return make_fixture_mount(generation, IS_END)


def copy_tree(source: Path, target: Path) -> Path:
    """A writable copy of a frozen directory (its files 0444, directories 0555 are kept)."""

    shutil.copytree(source, target)
    return target


def writable(root: Path) -> None:
    for directory, _, files in os.walk(root):
        os.chmod(directory, stat.S_IRWXU)
        for name in files:
            os.chmod(Path(directory) / name, stat.S_IRUSR | stat.S_IWUSR)


def calibrate(*argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
    environment = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *argv],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**environment, **(env or {})},
        check=False,
    )


# --------------------------------------------------------------------------------------------------
# the strategies


@pytest.mark.parametrize("name", calibration.calibration_books())
def test_each_reference_and_probe_is_staged_as_the_module_runs_it(name, mount, tmp_path) -> None:
    """The staged file passes the source review and books, week for week, what the module's class
    books in process: the official run evaluates the reference itself."""

    source = calibration.reference_source(name)
    store = CausalStore.open(mount)
    assert source_review.review(source.decode(), asset_names=integrity.asset_names(store)) == []
    assert b"crypto_trade" not in source and b"from t8sdk import" in source
    path = tmp_path / "strategy.py"
    path.write_bytes(source)
    mondays = list(stage_mondays(Stage.IS))[:20]
    book = {**references.REFERENCES, **references.PROBES}[name]
    seed = POLICY.runtime.run_seed
    staged = run_in_process(
        load_strategy(path), store, mondays, limits=policy_limits(), run_seed=seed
    )
    module = run_in_process(book(), store, mondays, limits=policy_limits(), run_seed=seed)
    assert staged.sha256() == module.sha256()
    assert {week.status for week in staged.weeks} == {"valid"}


def test_an_unknown_book_is_refused() -> None:
    with pytest.raises(KeyError):
        calibration.reference_source("ref-long-top30")


def test_the_fixture_rules_are_a_seeded_family_of_distinct_rules() -> None:
    sim = POLICY.similarity
    rules = calibration.fixture_rules(sim.null_fixtures, sim.null_seed)
    assert rules == calibration.fixture_rules(sim.null_fixtures, sim.null_seed)
    assert rules != calibration.fixture_rules(sim.null_fixtures, sim.null_seed + 1)
    assert len({rule.key() for rule in rules}) == len(rules) == sim.null_fixtures
    assert [rule.name for rule in rules] == [f"fixture-{i:02d}" for i in range(len(rules))]
    # rule i depends on its own seed alone: a shorter family is a prefix of a longer one
    assert calibration.fixture_rules(5, sim.null_seed) == rules[:5]
    for rule in rules:
        assert 1 <= len(rule.terms) <= calibration.MAX_TERMS
        assert len({term.feature for term in rule.terms}) == len(rule.terms)
        assert POLICY.limits.min_positions <= rule.names <= POLICY.limits.max_positions
    assert {rule.side for rule in rules} == {"both", "long", "short"}
    with pytest.raises(ValueError):
        calibration.fixture_rules(1, sim.null_seed)


def test_a_repeated_draw_is_drawn_again(monkeypatch) -> None:
    calls: list[int] = []
    original = calibration._draw

    def repeating(rng, index):
        calls.append(index)
        rule = original(rng, index)
        if len(calls) <= 2:  # the first draw of rule 1 repeats rule 0
            first = original(np.random.default_rng(np.random.SeedSequence([7, 0])), 0)
            return dataclasses.replace(first, index=index)
        return rule

    monkeypatch.setattr(calibration, "_draw", repeating)
    rules = calibration.fixture_rules(2, 7)
    assert calls == [0, 1, 1]
    assert rules[0].key() != rules[1].key()


def test_every_fixture_passes_the_source_review_and_books_valid_weeks(mount, tmp_path) -> None:
    store = CausalStore.open(mount)
    names = integrity.asset_names(store)
    sim = POLICY.similarity
    rules = calibration.fixture_rules(sim.null_fixtures, sim.null_seed)
    mondays = list(stage_mondays(Stage.IS))[-8:]
    for rule in rules:
        source = calibration.fixture_source(rule)
        assert source_review.review(source.decode(), asset_names=names) == [], rule.name
        path = tmp_path / f"{rule.name}.py"
        path.write_bytes(source)
        stream = run_in_process(
            load_strategy(path), store, mondays, limits=policy_limits(), run_seed=7
        )
        assert {week.status for week in stream.weeks} == {"valid"}, rule.name
        if rule.side != "both":
            signs = {np.sign(p.weight) for week in stream.weeks for p in week.book.positions}
            assert signs == {1.0 if rule.side == "long" else -1.0}, rule.name


def test_a_rule_outside_the_family_is_refused() -> None:
    term = calibration.Term("momentum", 168, 1.0)
    with pytest.raises(ValueError):
        calibration.Term("carry", 168, 1.0)
    with pytest.raises(ValueError):
        calibration.Term("momentum", 100, 1.0)
    with pytest.raises(ValueError):
        calibration.Term("momentum", 168, 0.0)
    with pytest.raises(ValueError):
        calibration.RankRule(0, (term,), "both", 21, 0.1, "equal")
    with pytest.raises(ValueError):
        calibration.RankRule(0, (term,), "both", 12, 0.11, "equal")
    with pytest.raises(ValueError):
        calibration.RankRule(0, (term,) * 4, "both", 12, 0.1, "equal")


# --------------------------------------------------------------------------------------------------
# the null and the thresholds


def test_the_distribution_leaves_undefined_pairs_out_and_counts_them() -> None:
    values = [0.1, None, 0.3, 0.2, None, 0.4]
    stats = calibration.distribution(values, 99.0)
    numbers = np.array([0.1, 0.3, 0.2, 0.4])
    assert stats["pairs"] == 6 and stats["defined"] == 4 and stats["undefined"] == 2
    assert stats["at_percentile"] == pytest.approx(np.percentile(numbers, 99.0), abs=0)
    assert stats["p50"] == np.percentile(numbers, 50.0)
    assert stats["max"] == 0.4 and stats["min"] == 0.1
    with pytest.raises(ValueError):
        calibration.distribution([None, None], 99.0)


@pytest.mark.parametrize(
    ("value", "rounded"),
    [(0.6123, 0.613), (0.612, 0.612), (0.6120000000001, 0.612), (-0.0395, -0.039), (0.85, 0.85)],
)
def test_round_up_never_lands_below_the_percentile(value, rounded) -> None:
    assert calibration.round_up(value, 3) == rounded
    assert calibration.round_up(value, 3) >= round(value, 9)


def test_a_threshold_is_the_spec_value_or_the_null_percentile_whichever_is_higher() -> None:
    sim = POLICY.similarity
    below = calibration.calibrated_thresholds({"at_percentile": 0.41}, {"at_percentile": 0.2}, sim)
    assert below["cosine_threshold"]["calibrated"] == sim.cosine_spec
    assert below["residual_correlation_threshold"]["calibrated"] == sim.residual_correlation_spec
    above = calibration.calibrated_thresholds(
        {"at_percentile": 0.7123}, {"at_percentile": 0.9001}, sim
    )
    assert above["cosine_threshold"]["calibrated"] == 0.713
    assert above["residual_correlation_threshold"]["calibrated"] == 0.901
    assert above["cosine_threshold"]["spec"] == sim.cosine_spec
    # a threshold raised by hand is never its own floor (M4): the floor is the spec value
    raised = dataclasses.replace(sim, cosine_threshold=0.9, residual_correlation_threshold=0.95)
    again = calibration.calibrated_thresholds(
        {"at_percentile": 0.41}, {"at_percentile": 0.2}, raised
    )
    assert again["cosine_threshold"]["calibrated"] == sim.cosine_spec
    assert again["residual_correlation_threshold"]["calibrated"] == sim.residual_correlation_spec
    assert again["cosine_threshold"]["spec"] == sim.cosine_spec


def test_flag_counts_apply_the_near_duplicate_rule() -> None:
    rows = [
        {"cosine": 0.65, "rho": None},
        {"cosine": 0.35, "rho": 0.9},
        {"cosine": 0.25, "rho": 0.99},
        {"cosine": None, "rho": None},
    ]
    sim = POLICY.similarity
    looser = dataclasses.replace(sim, cosine_threshold=0.7, residual_correlation_threshold=0.95)
    assert calibration.flag_counts(rows, {"a": sim, "b": looser}) == {"a": 2, "b": 0}


# --------------------------------------------------------------------------------------------------
# the receipt


COSINE_P99, RHO_P99 = 0.4512345, 0.7012345  # a null below both spec values


def receipt_body(**changes) -> dict:
    sim = POLICY.similarity
    body = {
        "schema": calibration.RECEIPT_SCHEMA,
        "run": {"overrides": []},
        "null": {
            "fixtures": sim.null_fixtures,
            "seed": sim.null_seed,
            "percentile": sim.null_percentile,
            "cosine": {"at_percentile": COSINE_P99},
            "rho": {"at_percentile": RHO_P99},
        },
        "books": [{"name": n, "integrity_mode": "full"} for n in calibration.calibration_books()],
        "thresholds": calibration.calibrated_thresholds(
            {"at_percentile": COSINE_P99}, {"at_percentile": RHO_P99}, sim
        ),
        "residual_reference": sim.residual_reference,
    }
    body.update(changes)
    return body


def test_a_receipt_round_trips_and_is_refused_when_altered(tmp_path) -> None:
    path = tmp_path / "receipt.json"
    data = calibration.receipt_bytes(receipt_body())
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert calibration.load_receipt(path, expected_sha256=digest) == receipt_body()
    with pytest.raises(calibration.CalibrationError, match="not the receipt"):
        calibration.load_receipt(path, expected_sha256="0" * 64)
    path.write_bytes(data.replace(b"\n", b"\n ", 1))  # the same JSON, not canonical
    with pytest.raises(calibration.CalibrationError, match="canonical"):
        calibration.load_receipt(
            path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        )
    path.write_bytes(b'{"schema": NaN}')
    with pytest.raises(calibration.CalibrationError, match="strict JSON"):
        calibration.load_receipt(
            path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        )
    path.write_bytes(calibration.receipt_bytes({"schema": "other"}))
    with pytest.raises(calibration.CalibrationError, match="receipt"):
        calibration.load_receipt(
            path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        )
    with pytest.raises(calibration.CalibrationError, match="cannot be read"):
        calibration.load_receipt(tmp_path / "absent.json", expected_sha256="0" * 64)


def test_receipt_problems_name_every_departure_from_the_policy() -> None:
    assert calibration.receipt_problems(receipt_body()) == []
    sim = POLICY.similarity
    cases = {
        "overrides": receipt_body(run={"overrides": ["allow_dirty"]}),
        "fixtures": receipt_body(null={**receipt_body()["null"], "fixtures": 3}),
        "seed": receipt_body(null={**receipt_body()["null"], "seed": 1}),
        "percentile": receipt_body(null={**receipt_body()["null"], "percentile": 95.0}),
        "quick": receipt_body(
            books=[{"name": n, "integrity_mode": "quick"} for n in calibration.calibration_books()]
        ),
        "missing": receipt_body(books=[]),
        "threshold": receipt_body(
            thresholds={
                **receipt_body()["thresholds"],
                "cosine_threshold": {"spec": sim.cosine_spec, "calibrated": 0.99},
            }
        ),
        "spec": receipt_body(
            thresholds={
                **receipt_body()["thresholds"],
                "cosine_threshold": {"spec": 0.5, "calibrated": sim.cosine_threshold},
            }
        ),
        "reference": receipt_body(residual_reference="ref-long-top10"),
        # each of the next three departs in one respect only, consistent in every other
        "percentile not the null's": receipt_body(
            thresholds={
                **receipt_body()["thresholds"],
                "cosine_threshold": {
                    **receipt_body()["thresholds"]["cosine_threshold"],
                    "null_percentile": 0.5,
                    "null_percentile_rounded_up": 0.5,
                },
            }
        ),
        "threshold not max(spec, percentile)": receipt_body(
            null={**receipt_body()["null"], "cosine": {"at_percentile": 0.6999}},
            thresholds={
                **receipt_body()["thresholds"],
                "cosine_threshold": {
                    "spec": sim.cosine_spec,
                    "null_percentile": 0.6999,
                    "null_percentile_rounded_up": 0.7,
                    "calibrated": sim.cosine_threshold,
                },
            },
        ),
        "rounded to another precision": receipt_body(
            thresholds={
                **receipt_body()["thresholds"],
                "residual_correlation_threshold": {
                    **receipt_body()["thresholds"]["residual_correlation_threshold"],
                    "null_percentile_rounded_up": 0.71,
                },
            }
        ),
    }
    with_decimals = dataclasses.replace(sim, threshold_decimals=sim.threshold_decimals + 1)
    assert calibration.receipt_problems(
        receipt_body(), dataclasses.replace(POLICY, similarity=with_decimals)
    )
    for label, body in cases.items():
        assert calibration.receipt_problems(body), label


def test_the_data_digest_ignores_the_policy_and_follows_the_files(mount) -> None:
    manifest = json.loads((mount / "manifest.json").read_text())
    digest = calibration.data_digest(manifest)
    assert calibration.data_digest({**manifest, "policy_sha256": "0" * 64, "parent": "x"}) == digest
    files = dict(manifest["files"])
    first = sorted(files)[0]
    files[first] = {**files[first], "sha256": "0" * 64}
    assert calibration.data_digest({**manifest, "files": files}) != digest


# --------------------------------------------------------------------------------------------------
# the script (real CLI path)


def test_the_script_refuses_a_mount_whose_manifest_does_not_verify(mount, tmp_path) -> None:
    """The brief's test: a mount whose files no longer match its manifest -- or whose manifest was
    edited -- gets no receipt, and no run starts."""

    tampered = copy_tree(mount, tmp_path / "mounts" / mount.name)
    writable(tampered)
    target = tampered / "traded.npy"
    data = bytearray(target.read_bytes())
    data[-1] ^= 1
    target.write_bytes(bytes(data))
    out, runs = tmp_path / "out", tmp_path / "runs"
    done = calibrate(
        "--mount",
        str(tampered),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "does not verify" in done.stdout
    assert not out.exists() and not runs.exists()

    edited = copy_tree(mount, tmp_path / "edited" / mount.name)
    writable(edited)
    manifest = json.loads((edited / "manifest.json").read_text())
    manifest["cut"] = manifest["cut"]  # the same content, re-spelled: no longer canonical bytes
    (edited / "manifest.json").write_text(json.dumps(manifest, indent=1))
    done = calibrate(
        "--mount",
        str(edited),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert not out.exists() and not runs.exists()


def test_the_script_refuses_a_generation_and_a_mount_with_another_cut(generation, tmp_path) -> None:
    out, runs = tmp_path / "out", tmp_path / "runs"
    done = calibrate(
        "--mount",
        str(generation),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2 and "not the IS mount" in done.stdout, done.stdout
    early = make_fixture_mount(generation, "2023-04-03")
    done = calibrate(
        "--mount",
        str(early),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2 and "not the IS mount" in done.stdout, done.stdout
    assert not out.exists() and not runs.exists()


def test_the_script_refuses_an_existing_receipt_and_occupied_runs(mount, tmp_path) -> None:
    out, runs = tmp_path / "out", tmp_path / "runs"
    out.mkdir()
    (out / calibration.RECEIPT_NAME).write_text("{}")
    done = calibrate(
        "--mount",
        str(mount),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2 and "already holds" in done.stdout, done.stdout
    assert (out / calibration.RECEIPT_NAME).read_text() == "{}" and not runs.exists()
    (out / calibration.RECEIPT_NAME).unlink()
    runs.mkdir()
    (runs / "left-over").write_text("x")
    done = calibrate(
        "--mount",
        str(mount),
        "--out",
        str(out),
        "--runs",
        str(runs),
        "--allow-dirty",
        "--fixtures",
        "2",
        "--log",
        str(tmp_path / "log"),
    )
    assert done.returncode == 2 and "absent or empty" in done.stdout, done.stdout
    assert not (out / calibration.RECEIPT_NAME).exists()


def load_script():
    """The script in process. This test process imported the v8 package before the script's import
    guard, so its ``loadguard.check`` is a stand-in here; the CLI's own runs (the ``calibrated``
    fixture, a subprocess) are checked by the real one."""

    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import top40v8_calibrate as script
    finally:
        sys.path.remove(str(SCRIPT.parent))
    if not isinstance(script.loadguard, types.SimpleNamespace):
        guard = script.loadguard
        script.loadguard = types.SimpleNamespace(check=lambda: None, GuardError=guard.GuardError)
    return script


@pytest.fixture(scope="module")
def calibrated(mount, tmp_path_factory) -> tuple[Path, Path, dict, bytes]:
    """One real calibration of the fixture mount through the CLI (two fixtures, test overrides):
    ``(out, runs, receipt, receipt bytes)``."""

    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    root = tmp_path_factory.mktemp("calibrated")
    out, runs = root / "out", root / "runs"
    done = calibrate(
        "--mount", str(mount), "--out", str(out), "--runs", str(runs), "--fixtures", "2",
        "--allow-dirty", "--log", str(root / "log"),
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    data = (out / calibration.RECEIPT_NAME).read_bytes()
    receipt = calibration.load_receipt(
        out / calibration.RECEIPT_NAME, expected_sha256=hashlib.sha256(data).hexdigest()
    )
    return out, runs, receipt, data


def replay(runs: Path, *, damage: str | None = None):
    """A stand-in for ``official_evaluate`` that publishes the cached run of the same candidate
    (``damage``: flip a byte of that team's ``books.parquet``)."""

    def evaluate(candidate_dir: Path, *, out_dir: Path, team: str, **_: object) -> None:
        staged = (Path(candidate_dir) / "strategy.py").read_bytes()
        assert staged == (runs / "candidates" / team / "strategy.py").read_bytes()
        shutil.copytree(runs / team, out_dir)
        if team == damage:
            target = Path(out_dir) / "books.parquet"
            data = bytearray(target.read_bytes())
            data[len(data) // 2] ^= 1
            target.write_bytes(bytes(data))

    return evaluate


def replayed(script, mount: Path, root: Path, *extra: str) -> tuple[int, Path, str]:
    out, runs, log = root / "out", root / "runs", root / "log"
    code = script.main(
        ["--mount", str(mount), "--out", str(out), "--runs", str(runs), "--fixtures", "2",
         "--log", str(log), *extra]
    )  # fmt: skip
    return code, out, log.read_text() if log.exists() else ""


def test_the_script_calibrates_through_the_official_evaluator(calibrated, mount) -> None:
    out, runs, receipt, data = calibrated
    # a test receipt names its overrides and can never be the policy's
    assert receipt["run"]["overrides"] == ["fixtures=2", "allow_dirty"]
    assert calibration.receipt_problems(receipt)
    manifest = json.loads((mount / "manifest.json").read_text())
    assert receipt["mount"]["id"] == mount.name.removeprefix("is-")
    assert receipt["mount"]["data_digest"] == calibration.data_digest(manifest)
    books = {row["name"]: row for row in receipt["books"]}
    rules = calibration.fixture_rules(2, POLICY.similarity.null_seed)
    assert list(books) == [*calibration.calibration_books(), *(rule.name for rule in rules)]
    for name in calibration.calibration_books():
        source = calibration.reference_source(name)
        assert books[name]["candidate_sha"] == hashlib.sha256(source).hexdigest()
        card = (runs / name / "scorecard.json").read_bytes()
        assert books[name]["scorecard_sha256"] == hashlib.sha256(card).hexdigest()
        assert json.loads(card)["store"]["id"] == receipt["mount"]["id"]
        assert json.loads(card)["integrity_mode"] == "full"
        assert books[name]["decisions"] > len(stage_mondays(Stage.IS))  # full integrity
    for rule in rules:
        source = calibration.fixture_source(rule)
        assert books[rule.name]["candidate_sha"] == hashlib.sha256(source).hexdigest()
        assert books[rule.name]["rule"] == rule.as_dict()
    assert receipt["null"]["pairs"] == 1 and len(receipt["null"]["pair_rows"]) == 1
    for name, entry in receipt["thresholds"].items():
        assert entry["calibrated"] == max(entry["spec"], entry["null_percentile_rounded_up"]), name
    assert {row["probe"] for row in receipt["probes"]} == set(calibration.PROBE_REFERENCES)
    tight = next(row for row in receipt["probes"] if row["probe"] == "probe-min-tight")
    assert tight["cosine"] == 1.0 and tight["spec"] == 1
    assert set(receipt["tiers"]) == set(calibration.EXPECTED_TIERS)
    assert receipt["cost"]["all"]["field_teams"] == len(POLICY.teams)
    report = (out / calibration.REPORT_NAME).read_text()
    assert report == calibration.render_report(receipt, hashlib.sha256(data).hexdigest())
    assert receipt["btc"]["name"]


def test_a_replayed_calibration_writes_the_same_findings(calibrated, mount, tmp_path, monkeypatch):
    """The stand-in evaluator the refusal tests below use reproduces the real run's receipt (its
    timings aside), so each refusal is shown against a run that would otherwise succeed."""

    _, runs, receipt, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    code, out, _ = replayed(script, mount, tmp_path, "--allow-dirty")
    assert code == 0
    again = json.loads((out / calibration.RECEIPT_NAME).read_text())
    for key in ("null", "thresholds", "probes", "tiers", "btc", "mount", "in_process_check"):
        assert again[key] == receipt[key], key
    drop = ("seconds", "decisions", "seconds_per_decision", "load_average")
    for mine, theirs in zip(again["books"], receipt["books"], strict=True):
        assert {k: v for k, v in mine.items() if k not in drop} == {
            k: v for k, v in theirs.items() if k not in drop
        }


def test_the_script_refuses_uncommitted_code_without_the_override(
    calibrated, mount, tmp_path, monkeypatch
):
    _, runs, _, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    monkeypatch.setattr(script, "uncommitted", lambda paths: [" M src/crypto_trade/x.py"])
    code, out, log = replayed(script, mount, tmp_path)
    assert code == 2 and "uncommitted" in log
    assert not out.exists() and not (tmp_path / "runs").exists()


def _check_calibration_source_inventory() -> None:
    script = load_script()
    paths = script.code_paths()
    for needed in (
        "scripts/top40v8_calibrate.py",
        "pyproject.toml",
        "uv.lock",
        "src/crypto_trade/tournament/v8/official.py",
        "src/crypto_trade/tournament/v8/calibration.py",
        "src/crypto_trade/tournament/v8/sdk/worker.py",
        "src/crypto_trade/tournament/v8/policy.py",
    ):
        assert needed in paths, needed
    # every module of the v8 package, the ones this process never imported included: an
    # evaluation could still import one from disk
    package = Path(calibration.__file__).resolve().parent
    every = {path.relative_to(ROOT).as_posix() for path in package.rglob("*.py")}
    loaded = {
        Path(module.__file__).resolve().relative_to(ROOT).as_posix()
        for name, module in list(sys.modules.items())
        if name.startswith("crypto_trade.tournament.v8") and getattr(module, "__file__", None)
    }
    assert every - loaded, "the check needs a v8 module this process has not imported"
    assert every <= set(paths), sorted(every - set(paths))


def test_the_code_a_calibration_runs_is_what_it_loaded(tmp_path) -> None:
    # Full-suite collection can import every v8 module. A fresh process gives this check a
    # genuinely unimported module, as a calibration CLI has, without weakening its assertion.
    code = (
        "from tests.tournament.test_v8_calibration import _check_calibration_source_inventory; "
        "_check_calibration_source_inventory()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_code_state_is_what_this_process_loaded(calibrated, mount, tmp_path, monkeypatch):
    """Task 37 re-review N1: the code a calibration runs is the bytes its imports compiled (the
    import guard's record, ``loaded.module_digest``), never a later read of the file -- a module
    whose file changed between the import and the first hash is refused before anything runs
    (exit 2), and the script's state of a loaded module is its as-loaded digest."""

    _, runs, _, _ = calibrated
    script = load_script()
    state = script.loaded_state()
    relative = "src/crypto_trade/tournament/v8/calibration.py"
    assert state[relative] == loaded.module_digest("crypto_trade.tournament.v8.calibration")
    stale = {**state, relative: "0" * 64}  # what the process compiled, before a commit landed
    monkeypatch.setattr(script, "loaded_state", lambda: stale)
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    code, out, log = replayed(script, mount, tmp_path, "--allow-dirty")
    assert code == 2 and "not what this process loaded" in log and relative in log
    assert not out.exists() and not (tmp_path / "runs").exists()


def test_the_cli_refuses_modules_loaded_before_its_import_guard(mount, tmp_path) -> None:
    """The real path of N1's guard: the script, run with a v8 module imported before it (here by
    ``-c``), refuses at once (exit 2) -- what it would hash is not what it compiled."""

    code = (
        "import sys, runpy; import crypto_trade.tournament.v8.policy\n"
        f"sys.argv = ['calibrate', '--mount', {str(mount)!r}, '--out', {str(tmp_path / 'out')!r},"
        f" '--log', {str(tmp_path / 'log')!r}]\n"
        f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
    )
    env = {**os.environ, "OMP_NUM_THREADS": "1", "PYTHONPATH": str(ROOT / "src")}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=ROOT,
        check=False, timeout=600,
    )  # fmt: skip
    assert done.returncode == 2, done.stdout + done.stderr
    assert "imported before the import guard" in done.stdout
    assert not (tmp_path / "out").exists()


def test_code_that_changes_during_the_runs_gets_no_receipt(
    calibrated, mount, tmp_path, monkeypatch
):
    _, runs, _, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    answers = iter([[], [" M src/crypto_trade/tournament/v8/engine.py"]])
    monkeypatch.setattr(script, "uncommitted", lambda paths: next(answers))
    code, out, log = replayed(script, mount, tmp_path)
    assert code == 3 and "code changed during the calibration" in log
    assert not (out / calibration.RECEIPT_NAME).exists()


def git_in(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def code_checkout(root: Path) -> tuple[Path, list[str]]:
    """A throwaway committed checkout standing in for the code a calibration runs."""

    files = {
        "src/crypto_trade/tournament/v8/engine.py": "FILL = 'open'\n",
        "src/crypto_trade/tournament/v8/sdk/helpers.py": "def make_valid(): ...\n",
        "src/crypto_trade/tournament/v8/late.py": "LATE = 1\n",  # loaded only mid-run
        "pyproject.toml": "[project]\n",
    }
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text)
    git_in(root, "init", "-q")
    git_in(root, "add", "-A")
    git_in(root, "commit", "-q", "-m", "the code")
    return root, [name for name in files if not name.endswith("late.py")]


@pytest.mark.parametrize("change", ["none", "commit", "late-commit", "late-clean", "edit"])
def test_a_commit_during_the_runs_gets_no_receipt(calibrated, mount, tmp_path, monkeypatch, change):
    """I1: a commit that lands while the runs run leaves ``git status`` clean before and after;
    the code's bytes moved all the same, and the runs would mix two evaluators. Each code file's
    sha256 is taken before the runs and again after them; a module first loaded during the runs
    is compared with the start commit. A module loaded late but unchanged is no change."""

    _, runs, _, _ = calibrated
    script = load_script()
    repo, loaded = code_checkout(tmp_path / "repo")
    monkeypatch.setattr(script, "REPO", repo)
    monkeypatch.setattr(script, "code_paths", lambda: sorted(loaded))
    replayer = replay(runs)
    late = "src/crypto_trade/tournament/v8/late.py"

    def evaluate_and_move(candidate_dir: Path, *, out_dir: Path, team: str, **_: object) -> None:
        replayer(candidate_dir, out_dir=out_dir, team=team)
        if team != "probe-neutral":
            return
        if change == "commit":
            (repo / "src/crypto_trade/tournament/v8/engine.py").write_text("FILL = 'close'\n")
            git_in(repo, "commit", "-q", "-am", "a polish commit lands mid-run")
        elif change == "edit":
            (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        elif change.startswith("late"):
            loaded.append(late)  # imported for the first time by this run
            if change == "late-commit":
                (repo / late).write_text("LATE = 2\n")
                git_in(repo, "commit", "-q", "-am", "the late module changes")

    monkeypatch.setattr(script, "official_evaluate", evaluate_and_move)
    code, out, log = replayed(script, mount, tmp_path / "run")
    if change in ("none", "late-clean"):
        assert code == 0, log
        receipt = json.loads((out / calibration.RECEIPT_NAME).read_text())
        assert receipt["run"]["head_at_end"] == receipt["run"]["commit"]
        assert receipt["run"]["code_files"] == len(loaded)
        return
    assert code == 3 and "an edit or a commit" in log, log
    moved = {"commit": "engine.py", "edit": "pyproject.toml", "late-commit": "late.py"}[change]
    assert moved in log.split("an edit or a commit", 1)[1]
    assert not (out / calibration.RECEIPT_NAME).exists()


def test_a_mount_that_changes_during_the_runs_gets_no_receipt(
    calibrated, mount, tmp_path, monkeypatch
):
    _, runs, _, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    real = script.verified_mount
    calls: list[int] = []

    def second_differs(path: Path) -> dict:
        calls.append(1)
        manifest = real(path)
        return manifest if len(calls) == 1 else {**manifest, "id": "0" * 64}

    monkeypatch.setattr(script, "verified_mount", second_differs)
    code, out, log = replayed(script, mount, tmp_path / "a", "--allow-dirty")
    assert code == 3 and "mount changed" in log
    assert not (out / calibration.RECEIPT_NAME).exists()

    def second_fails(path: Path) -> dict:
        calls.append(1)
        if len(calls) > 3:
            raise script.Refused("the IS mount does not verify: a file changed", 2)
        return real(path)

    monkeypatch.setattr(script, "verified_mount", second_fails)
    code, out, log = replayed(script, mount, tmp_path / "b", "--allow-dirty")
    assert code == 3 and "after the runs" in log
    assert not (out / calibration.RECEIPT_NAME).exists()


def test_a_published_run_that_does_not_verify_gets_no_receipt(
    calibrated, mount, tmp_path, monkeypatch
):
    _, runs, _, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs, damage="probe-neutral"))
    code, out, log = replayed(script, mount, tmp_path, "--allow-dirty")
    assert code == 3 and "probe-neutral: the published run does not verify" in log
    assert not (out / calibration.RECEIPT_NAME).exists()


def test_official_references_that_differ_from_in_process_get_no_receipt(
    calibrated, mount, tmp_path, monkeypatch
):
    _, runs, _, _ = calibrated
    script = load_script()
    monkeypatch.setattr(script, "official_evaluate", replay(runs))
    real = script.rank.reference_rows

    def moved_daily(*args, **kwargs):
        found = real(*args, **kwargs)
        daily = dict(found.daily)
        series = daily["ref-long-top10"].copy()
        series.iloc[5] += 1e-12
        daily["ref-long-top10"] = series
        return dataclasses.replace(found, daily=daily)

    monkeypatch.setattr(script.rank, "reference_rows", moved_daily)
    code, out, log = replayed(script, mount, tmp_path / "a", "--allow-dirty")
    assert code == 3 and "ref-long-top10's official 1x daily returns differ" in log
    assert not (out / calibration.RECEIPT_NAME).exists()

    def moved_tier(*args, **kwargs):
        found = real(*args, **kwargs)
        rows = [
            {**row, "tier": "C"} if row["name"] == "ref-long-top20" else row for row in found.rows
        ]
        return dataclasses.replace(found, rows=tuple(rows))

    monkeypatch.setattr(script.rank, "reference_rows", moved_tier)
    code, out, log = replayed(script, mount, tmp_path / "b", "--allow-dirty")
    assert code == 3 and "ref-long-top20: the official tier differs" in log
    assert not (out / calibration.RECEIPT_NAME).exists()


def test_an_organizer_fault_stops_the_calibration(mount, tmp_path, monkeypatch) -> None:
    script = load_script()

    def faulty(candidate_dir: Path, *, team: str, **_: object) -> None:
        raise script.OrganizerFault("the worker never came up", stage=Stage.IS, team=team)

    monkeypatch.setattr(script, "official_evaluate", faulty)
    code, out, log = replayed(script, mount, tmp_path, "--allow-dirty")
    assert code == 4 and "organizer fault: the worker never came up" in log
    assert not (out / calibration.RECEIPT_NAME).exists()


def test_reproduce_names_every_published_number_the_evaluator_no_longer_gives(
    calibrated, mount
) -> None:
    """I2: ``reproduce`` re-runs the references and probes in process with the evaluator in force
    and scores them as the official run did; on the fixture calibration it reproduces everything,
    and every published number, altered, is named."""

    _, _, receipt, _ = calibrated
    assert calibration.reproduce(mount, receipt) == []

    def altered(edit) -> dict:
        copy = json.loads(json.dumps(receipt))
        edit(copy)
        return copy

    def book(copy: dict, name: str) -> dict:
        return next(row for row in copy["books"] if row["name"] == name)

    def shift(mapping: dict, key: str) -> None:
        mapping[key] = mapping[key] + 1e-9 if key != "cosine" else mapping[key] - 1e-6

    def pair(copy: dict, probe: str, reference: str) -> dict:
        return next(
            row for row in copy["probes"] if (row["probe"], row["reference"]) == (probe, reference)
        )

    cases = {
        "rank.reference_rows": lambda c: shift(c["in_process_check"]["rows"][0], "sharpe_1x"),
        "probe-neutral: the score": lambda c: shift(
            book(c, "probe-neutral")["score"], "sharpe_rank"
        ),
        "probe-min-tight: the score": lambda c: book(c, "probe-min-tight")["score"].update(
            tier="A"
        ),
        "ref-long-top20: the 1x summary": lambda c: shift(
            book(c, "ref-long-top20")["summary_1x"], "turnover"
        ),
        "probe-random: the 2x summary": lambda c: shift(
            book(c, "probe-random")["summary_2x"], "max_dd"
        ),
        "ref-long-top10: the books": lambda c: book(c, "ref-long-top10").update(
            stream_sha="0" * 64
        ),
        # N2: the probe pairs REFERENCES.md publishes are derived again from the in-process books
        "probe-neutral vs ref-long-top10: S": lambda c: shift(
            pair(c, "probe-neutral", "ref-long-top10"), "cosine"
        ),
        "probe-random vs ref-long-top10: the calibrated rule": lambda c: pair(
            c, "probe-random", "ref-long-top10"
        ).update(calibrated=1 - pair(c, "probe-random", "ref-long-top10")["calibrated"]),
        "does not hold the data": lambda c: c["mount"].update(data_digest="0" * 64),
    }
    data = cases.pop("does not hold the data")
    every = altered(lambda c: [edit(c) for edit in cases.values()])  # one pass names them all
    problems = calibration.reproduce(mount, every)
    for needle in cases:
        assert any(needle in problem for problem in problems), (needle, problems)
    assert len(problems) == len(cases), problems
    problems = calibration.reproduce(mount, altered(data))
    assert problems == [f"{mount} does not hold the data the receipt's runs read"]


# --------------------------------------------------------------------------------------------------
# the committed receipt


def committed_receipt() -> dict:
    digest = POLICY.similarity.calibration_receipt
    if not digest:
        assert not calibration.RECEIPT_PATH.exists(), (
            "a receipt is committed, the policy names none"
        )
        pytest.skip("not calibrated yet: the policy names no receipt")
    return calibration.load_receipt(calibration.RECEIPT_PATH, expected_sha256=digest)


def test_the_policy_is_the_committed_receipts_calibration() -> None:
    receipt = committed_receipt()
    assert calibration.receipt_problems(receipt) == []
    assert receipt["run"]["dirty"] == []


def test_the_thresholds_follow_from_the_receipts_own_pairs() -> None:
    receipt = committed_receipt()
    sim, null = POLICY.similarity, receipt["null"]
    rows = null["pair_rows"]
    fixtures = null["fixtures"]
    assert len(rows) == null["pairs"] == fixtures * (fixtures - 1) // 2
    for key, column, spec, threshold in (
        ("cosine", "cosine", sim.cosine_spec, sim.cosine_threshold),
        ("rho", "rho", sim.residual_correlation_spec, sim.residual_correlation_threshold),
    ):
        values = pd.to_numeric(pd.Series([row[column] for row in rows], dtype=object)).dropna()
        percentile = float(np.percentile(values.to_numpy(dtype=float), sim.null_percentile))
        assert null[key]["at_percentile"] == percentile
        scale = 10**sim.threshold_decimals
        expected = max(spec, math.ceil(round(percentile * scale, 9)) / scale)
        assert threshold == pytest.approx(expected, abs=1e-12)


def test_the_committed_receipt_is_reproduced_by_the_code() -> None:
    """Every candidate the receipt evaluated is what this checkout's code stages: a later change
    to a reference, a probe or the fixture family needs a new calibration."""

    receipt = committed_receipt()
    sim = POLICY.similarity
    books = {row["name"]: row for row in receipt["books"]}
    for name in calibration.calibration_books():
        source = calibration.reference_source(name)
        assert books[name]["candidate_sha"] == hashlib.sha256(source).hexdigest(), name
    for rule in calibration.fixture_rules(sim.null_fixtures, sim.null_seed):
        assert books[rule.name]["rule"] == rule.as_dict()
        source = calibration.fixture_source(rule)
        assert books[rule.name]["candidate_sha"] == hashlib.sha256(source).hexdigest(), rule.name


def test_the_committed_report_is_the_receipts() -> None:
    receipt = committed_receipt()
    report = calibration.RECEIPT_PATH.with_name(calibration.REPORT_NAME).read_text()
    assert report == calibration.render_report(receipt, POLICY.similarity.calibration_receipt)


def data_md_mount() -> Path:
    text = (ROOT / docs.DOCS_RELATIVE / "DATA.md").read_text(encoding="utf-8")
    mount_id = docs.data_mount_id(text)
    path = ROOT / docs.MOUNTS_RELATIVE / f"is-{mount_id}"
    if mount_id is None or not path.is_dir():
        pytest.skip("the IS mount DATA.md names is not in this checkout (data/)")
    return path


def test_the_evaluator_in_force_still_gives_the_receipts_numbers() -> None:
    """I2: the receipt -- and REFERENCES.md, which publishes it -- is pinned to the evaluator. The
    references and probes, run in process on the mount DATA.md names and scored by the code in
    force, must give every number the receipt holds."""

    receipt = committed_receipt()
    problems = calibration.reproduce(data_md_mount(), receipt)
    assert problems == [], (
        "the evaluator in force no longer reproduces the calibration receipt that REFERENCES.md "
        "publishes: re-run scripts/top40v8_calibrate.py and name its receipt in the policy -- "
        + "; ".join(problems)
    )


def test_the_receipts_data_is_the_mount_data_md_names() -> None:
    """The calibration ran before the final rebuild (R-FINAL-POLICY): the mount the kit's DATA.md
    names now must hold the very data the receipt's runs read."""

    receipt = committed_receipt()
    text = (ROOT / docs.DOCS_RELATIVE / "DATA.md").read_text(encoding="utf-8")
    mount_id = docs.data_mount_id(text)
    path = ROOT / docs.MOUNTS_RELATIVE / f"is-{mount_id}"
    if mount_id is None or not path.is_dir():
        pytest.skip("the IS mount DATA.md names is not in this checkout (data/)")
    manifest = json.loads((path / "manifest.json").read_text())
    assert calibration.data_digest(manifest) == receipt["mount"]["data_digest"]
