"""Shared fixtures for the finals tests (Task 32): spike and rehearsal receipts, a fake pinned
CLI, a ranked final round with stand-in IS evaluations, an in-process stand-in for the official
sealed evaluator, and a mirror of the sources for the CLI's real path.

``InProcessOfficial`` keeps ``official.official_evaluate``'s contract for the holdout and catch-up
-- the stage gate (``build_sealed_partition`` against the freeze record), one continuous pass from
the secret start, the scored stage weeks, every artifact with its sha256 in the scorecard, the
sealed DSR and the salt's commitments -- but runs the trusted fixture strategy in this process
(``books.run_in_process``) instead of the bwrap worker, and skips integrity and the twin (both
reported as passed). Every gate tested with it has a sibling on the real path.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import (
    activation,
    activation_check,
    evaluate,
    freeze,
    jail,
    journal,
    kit,
    metrics,
    probes,
    rank,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.engine import EVENT_COLUMNS
from crypto_trade.tournament.v8.evaluate import Submission
from crypto_trade.tournament.v8.freeze_record import verify_freeze_record
from crypto_trade.tournament.v8.integrity import IntegrityReport, policy_limits
from crypto_trade.tournament.v8.official import (
    ARTIFACTS,
    OfficialResult,
    OrganizerFault,
    TwinCheck,
    pass_start,
    secret_start_commit,
    twin_commit,
)
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.scoring import Score, score
from crypto_trade.tournament.v8.simulation import evaluate_stream, strict_json
from crypto_trade.tournament.v8.snapshot import build_sealed_partition
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, mondays, stage_bounds

ROOT = Path(__file__).resolve().parents[3]
STRATEGIES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
KEY = hashlib.sha256(b"top40-v8 finals test key").digest()
ROUND = "r2"
ROUND_SALT = "5a" * 16
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}

CHEAP = """import t8sdk

HOURS = 24 * 7
SIGN = 1.0


class Cheap:
    def decide(self, ctx):
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = SIGN * (t8sdk.xs_rank(returns.sum(min_count=24)).fillna(0.5) - 0.5)
        return t8sdk.make_valid(score, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy():
    return Cheap()
"""
ANTI = CHEAP.replace("SIGN = 1.0", "SIGN = -1.0")
NULL_BOOK = (STRATEGIES / "null_book.py").read_text(encoding="utf-8")


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def write_key(path: Path) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(KEY)
    path.chmod(0o600)
    return path


# --------------------------------------------------------------------------------------------------
# receipts and the pinned CLI


def spike_receipt(spike: str, *, passed: bool = True, cli_sha256: str = "ab" * 32) -> dict:
    """A spike receipt that validates (``probes.validate_receipt``); ``passed=False`` fails its
    first criterion; ``cli_sha256`` is the CLI it ran under."""

    criteria = {name: True for name in probes.SPIKE_CRITERIA[spike]}
    if not passed:
        criteria[next(iter(criteria))] = False
    return {
        "schema": probes.RECEIPT_SCHEMA,
        "spike": spike,
        "passed": all(criteria.values()),
        "criteria": criteria,
        "records": {
            **probes.empty_records(spike),
            "evidence": {"runtime_sha256": probes.runtime_sha256()},
        },
        "sessions": [],
        "started_utc": "2026-10-04T12:00:00Z",
        "ended_utc": "2026-10-04T12:10:00Z",
        "cli_sha256": cli_sha256,
        "code_commit": "unknown",
        "policy_sha256": policy_sha256(),
        "notes": [],
    }


def write_receipts(
    spikes_dir: Path,
    journal_path: Path,
    *,
    failed: Iterable[str] = (),
    rehearsal: Path | None = None,
    rehearsal_passed: bool = True,
    cli_sha256: str = "ab" * 32,
    name_rehearsal: bool = True,
    mount: Path | None = None,
    source_repo: Path | None = None,
) -> list[Path]:
    """Every spike's receipt under ``spikes_dir`` (run under ``cli_sha256``), each journaled as
    ``spike_receipt`` with its sha256 (``failed`` ones fail), and a rehearsal receipt
    (``rehearsal``, beside them by default) with its rehearsal journal beside it
    (``journal.jsonl``), whose ``rehearsal_completed`` names it (``name_rehearsal``). Returns the
    receipts as A1 binds them."""

    failed = set(failed)
    spikes_dir.mkdir(parents=True, exist_ok=True)
    if not journal_path.exists():
        journal.initialize(journal_path)
    paths = []
    for spike in probes.SPIKES:
        payload = spike_receipt(spike, passed=spike not in failed, cli_sha256=cli_sha256)
        path = spikes_dir / f"{spike}.json"
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        journal.append(
            journal_path,
            "spike_receipt",
            {
                "spike": spike,
                "passed": payload["passed"],
                "criteria": payload["criteria"],
                "receipt": path.name,
                "receipt_sha256": sha(path.read_bytes()),
                "cli_sha256": payload["cli_sha256"],
                "code_commit": "unknown",
            },
        )
        paths.append(path)
    rehearsal = spikes_dir.parent / "rehearsal" / "RECEIPT.json" if rehearsal is None else rehearsal
    rehearse(
        rehearsal,
        passed=rehearsal_passed,
        cli_sha256=cli_sha256,
        named=name_rehearsal,
        mount=mount,
        source_repo=source_repo,
    )
    return [*paths, rehearsal]


PROOF_EVENTS = ("round_opened", "segment_launched", "segment_probed", "segment_ended")


def rehearse(
    receipt: Path,
    *,
    cli_sha256: str,
    passed: bool = True,
    named: bool = True,
    started: bool = True,
    gate_passed: bool = True,
    cite: Iterable[str] = PROOF_EVENTS,
    mount: Path | None = None,
    source_repo: Path | None = None,
) -> Path:
    """A dress rehearsal as Task 39 writes it (ruling R-REHEARSAL-PROOF), in the rehearsal journal
    beside ``receipt``: ``rehearsal_started``, then one whole segment of a canary round --
    ``round_opened``, ``segment_launched``, its init gate ``segment_probed`` (passed), its
    ``segment_ended`` -- then the receipt (``passed``, ``cli_sha256`` and ``events``: the
    ``record_sha256`` of each record of ``cite``) and a ``rehearsal_completed`` naming it
    (:func:`record_rehearsal`). A test's forgeries: no ``rehearsal_started``, a failed init gate,
    some records left out of the receipt. Returns the journal."""

    from crypto_trade.tournament.v8 import calibration, rehearsal_data, store

    prior = json.loads(receipt.read_text()).get("source", {}) if receipt.exists() else {}
    identity = (
        rehearsal_data.executable_identity(source_repo)
        if source_repo is not None
        else prior.get("executable", rehearsal_data.executable_identity(ROOT))
    )
    opened = store.CausalStore.open(mount) if mount is not None else None
    source = {
        "commit": "fixture",
        "executable": identity,
        "mount_id": opened.id if opened else prior.get("mount_id", "fixture"),
        "is_data_digest": (
            calibration.data_digest(opened.manifest)
            if opened
            else prior.get("is_data_digest", "fixture")
        ),
    }
    path = receipt.parent / "journal.jsonl"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        journal.initialize(path)
    if started:
        journal.append(path, "rehearsal_started", {"teams": ["canary-01"], "source": source})
    segment = {"round_id": "rehearsal-r1", "team": "canary-01", "segment_id": "seg-001"}
    records = [
        journal.append(path, "round_opened", {"round_id": "rehearsal-r1", "teams": ["canary-01"]}),
        journal.append(path, "segment_launched", {**segment, "session_id": "session-1"}),
        journal.append(
            path, "segment_probed", {**segment, "probe": "init_gate", "passed": gate_passed}
        ),
        journal.append(path, "segment_ended", {**segment, "outcome": "closed"}),
    ]
    cited = set(cite)
    body = {
        "passed": passed,
        "teams": ["canary-01"],
        "cli_sha256": cli_sha256,
        "policy_sha256": policy_sha256(),
        "source": source,
        "events": [r.record_sha256 for r in records if r.event_type in cited],
    }
    receipt.write_text(json.dumps(body))
    record_rehearsal(receipt, named=named)
    return path


def record_rehearsal(receipt: Path, *, named: bool = True) -> Path:
    """A ``rehearsal_completed`` naming ``receipt`` by sha256 (another file's when not ``named``)
    in the rehearsal journal beside it (begun, with a ``rehearsal_started``, when missing)."""

    path = receipt.parent / "journal.jsonl"
    if not path.exists():
        journal.initialize(path)
        journal.append(path, "rehearsal_started", {"teams": ["canary-01", "canary-02"]})
    digest = sha(receipt.read_bytes()) if named else sha(b"another receipt")
    journal.append(
        path,
        "rehearsal_completed",
        {"receipt": receipt.name, "receipt_sha256": digest, "passed": True},
    )
    return path


def pinned_cli(home: Path, toolchain: Path) -> Path:
    """A stand-in pinned CLI under ``home/.top40v8-stage/bin`` (never run: A1 only hashes it)
    and the toolchain record naming it."""

    cli = home / ".top40v8-stage" / "bin" / f"codex-{POLICY.agents.cli_version}"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_bytes(b"#!/bin/sh\necho never run\n")
    release = cli.parent / ("release-" + POLICY.agents.cli_version)
    (release / "bin").mkdir(parents=True, exist_ok=True)
    (release / "bin/codex").write_bytes(cli.read_bytes())
    (release / "bin/codex-code-mode-host").write_bytes(b"fixture-not-executable")
    (release / "codex-resources").mkdir(exist_ok=True)
    (release / "codex-path").mkdir(exist_ok=True)
    for name in ("model_transport.py", "jail_wrapper.py"):
        shutil.copyfile(Path(jail.__file__).parent / name, cli.parent / name)
    toolchain.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "top40-v8-toolchain-v1",
        "cli": {
            "path": str(cli),
            "sha256": sha(cli.read_bytes()),
            "version": POLICY.agents.cli_version,
            **jail.runtime_release_record(cli, POLICY.agents.cli_version),
        },
    }
    toolchain.write_text(json.dumps(record), encoding="utf-8")
    return cli


# --------------------------------------------------------------------------------------------------
# real, signed A1 and A2 records over a scratch checkout (R-ACTIVE-CHECK,
# R-ACTIVATION-BINDS-CONTEXT)

GREEN_LIGHT = {"quote": "Go: activate.", "decision": {"action": activation.ACTIVATE_ACTION}}


def scratch_checkout(root: Path) -> Path:
    """A scratch tree laid out as the checkout is -- one A1 module, one finals module (A2's), the
    documents, ``uv.lock`` and ``pyproject.toml`` -- written where missing, so worlds that share it
    share its files (a test that edits one restores it)."""

    package = root / "src" / "crypto_trade" / "tournament" / "v8"
    texts = {
        package / "a1_module.py": "BOUND_BY = 'A1'\n",
        package / "sealed.py": "BOUND_BY = 'A2'\n",  # finals code: A2's
        root / "uv.lock": "# uv.lock\n",
        root / "pyproject.toml": "# pyproject.toml\n",
    }
    for name in activation_check.TEAM_DOCS:
        texts[root / activation_check.DOCS_RELATIVE / name] = f"# {name}\n"
    texts[root / activation_check.CHARTER_NAME] = f"# {activation_check.CHARTER_NAME}\n"
    for path, text in texts.items():
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    return root


@contextlib.contextmanager
def running_checkout(root: Path, *, mirror: bool = False) -> Iterator[Path]:
    """``root`` as the checkout this process runs -- the one every activation is made in and
    checked against (``activation_check.REPO_ROOT``; and ``SRC_ROOT`` for a ``mirror``
    (:func:`make_mirror`), whose sources the code fingerprints are taken over and whose CLIs
    the tests then run) -- while the block runs. A scratch tree is laid out
    (:func:`scratch_checkout`). For module-scoped worlds; a test takes :func:`use_checkout`."""

    scratch_checkout(root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(activation_check, "REPO_ROOT", root)
        if mirror:
            patch.setattr(activation_check, "SRC_ROOT", root / "src")
        yield root


def use_checkout(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """:func:`running_checkout` for one test."""

    scratch_checkout(root)
    monkeypatch.setattr(activation_check, "REPO_ROOT", root)
    return root


STAND_IN_REHEARSAL = {"journal": "stand-in", "receipt_sha256": sha("a rehearsal")}


def activate_scratch(
    tmp: Path,
    journal_path: Path,
    *,
    generation_id: str,
    mount_id: str,
    key: bytes = KEY,
    green_light: bool = True,
    a1_bindings: Mapping[str, object] | None = None,
    a2_bindings: Mapping[str, object] | None = None,
    payloads: Callable[[str, dict], None] | None = None,
) -> dict[str, Path]:
    """Journal a real A1 and A2 for ``journal_path``: signed records (``activation.write_record``
    under ``key``) over the scratch checkout running (:func:`running_checkout`) -- so each binds
    its kind's default file set and passes on a tournament journal too -- made for this journal
    (its name and genesis record) and this checkout, after the user's green light (journaled here
    when the journal has none), with a stand-in pinned CLI and rehearsal, the generation and mount
    ids, and the code fingerprints of the sources this process runs
    (``activation.code_bindings``), so ``activation.check_active`` re-checks them for real.
    Returns the scratch root, the records, and one A1 and one A2 module.

    A test's forgeries: no green light (``green_light``), bindings set otherwise
    (``a1_bindings``, ``a2_bindings``, applied before signing), payloads changed before they are
    journaled (``payloads(kind, payload)``)."""

    root = Path(activation_check.REPO_ROOT)
    if os.path.realpath(root) == os.path.realpath(ROOT):
        raise RuntimeError("activate_scratch binds a scratch checkout: use finals.running_checkout")
    scratch_checkout(root)
    package = root / "src" / "crypto_trade" / "tournament" / "v8"
    if green_light and not any(
        r.event_type == journal.USER_DECISION
        and r.payload["decision"].get("action") == activation.ACTIVATE_ACTION
        for r in journal.read(journal_path)
    ):
        journal.append(journal_path, journal.USER_DECISION, GREEN_LIGHT)
    context = {
        "journal": activation.journal_binding(journal_path, journal.read(journal_path)),
        **activation.running_checkout(),
    }
    tmp.mkdir(parents=True, exist_ok=True)
    cli = tmp / "codex-stand-in"
    cli.write_bytes(b"#!/bin/sh\necho never run\n")
    stand_in = {
        "version": POLICY.agents.cli_version,
        "path": str(cli),
        "sha256": sha(cli.read_bytes()),
    }
    a1 = activation.activation_record(
        "A1",
        files=activation.default_files("A1", root),
        receipts=[],
        policy=POLICY,
        root=root,
        cli=stand_in,
        bindings={
            "generation_id": generation_id,
            "mount_id": mount_id,
            "policy_sha256": policy_sha256(),
            **activation.code_bindings(activation_check.SRC_ROOT),
            "rehearsal": STAND_IN_REHEARSAL,
            **context,
            "file_set": "default",
            "commit": None,
            **(a1_bindings or {}),
        },
    )
    a1_path = tmp / "activation" / "a1.json"
    a1_sha = activation.write_record(a1, a1_path, key)
    payload = activation.journal_payload("A1", a1, a1_path, a1_sha)
    if payloads is not None:
        payloads("A1", payload)
    journal.append(journal_path, "activated_a1", payload)
    a2 = activation.activation_record(
        "A2",
        files=activation.default_files("A2", root),
        receipts=[],
        policy=POLICY,
        root=root,
        bindings={
            "a1_sha256": a1_sha,
            "a1_record": str(a1_path),
            **context,
            "file_set": "default",
            "commit": None,
            **(a2_bindings or {}),
        },
    )
    a2_path = tmp / "activation" / "a2.json"
    a2_sha = activation.write_record(a2, a2_path, key)
    payload = activation.journal_payload("A2", a2, a2_path, a2_sha)
    if payloads is not None:
        payloads("A2", payload)
    journal.append(journal_path, "activated_a2", payload)
    return {
        "root": root,
        "a1": a1_path,
        "a2": a2_path,
        "a1_file": package / "a1_module.py",
        "a2_file": package / "sealed.py",
    }


# --------------------------------------------------------------------------------------------------
# worlds that share one journal path (an activation binds its journal's path)


def keep(world: dict, tmp: Path) -> dict:
    """``world`` with its journal kept: its bytes (``bytes``), a read-only view of them for
    reading (``journal``) and the one path its activations bind (``slot``). A copy of a journal
    elsewhere is another journal -- no record of this world's activates it -- so a test that acts
    on a kept world first puts its bytes back on the slot (:func:`check_out`)."""

    slot = Path(world.get("slot") or world["journal"])
    data = slot.read_bytes()
    view = tmp / f"journal-view-{sha(data)[:12]}.jsonl"
    view.write_bytes(data)
    view.chmod(0o444)
    return {**world, "slot": slot, "bytes": data, "journal": view}


def check_out(world: dict, **extra) -> dict:
    """``world`` (:func:`keep`) acting again: its journal's bytes on its slot, and the world on
    that path (one test at a time owns the slot)."""

    slot = Path(world["slot"])
    slot.write_bytes(world["bytes"])
    return {**world, "journal": slot, **extra}


# --------------------------------------------------------------------------------------------------
# a ranked final round, with stand-in IS evaluations


def fake_is(out_dir: Path, team: str, candidate: str, *, tier: str = "A", sharpe: float = 1.0):
    """An IS result as the official evaluator publishes one: every artifact, the scorecard with
    each one's sha256, and daily returns the release can read."""

    days = pd.date_range("2021-04-05", periods=30, freq="D", tz="UTC", unit="us")
    rng = np.random.default_rng(int(candidate[:8], 16))
    daily = pd.Series(rng.normal(0.001, 0.01, len(days)), index=days)
    stream = BookStream(())
    reason = "" if tier == "A" else "strategy-linked integrity failure"
    item = Score(
        team, candidate, tier, sharpe, sharpe - 0.5, 0.2, 5, sharpe + 0.1, 0.3, 0.9, reason
    )  # type: ignore[arg-type]
    integrity = IntegrityReport(tier != "C", (), (), (), 0.1, "integrity full")
    written = {}
    for name in ARTIFACTS:
        path = out_dir / name
        if name.startswith("daily_"):
            daily.rename("return").to_csv(path, index_label="day")
        elif name == "books.parquet":
            stream.to_frame().to_parquet(path, index=False)
        elif name != "scorecard.json":
            pd.DataFrame({"cost_multiplier": [], "time": []}).to_parquet(path, index=False)
        if name != "scorecard.json":
            written[name] = {"path": name, "sha256": sha(path.read_bytes())}
    summary = {"max_dd": 0.2, "fold_sharpes": [0.5] * 6, "invalid_fraction": 0.0}
    card = {
        "out_dir": str(out_dir),
        "policy_sha256": policy_sha256(),
        "stage": "is",
        "candidate_sha": candidate,
        "stream_sha": sha(f"stream-{team}-{candidate}"),
        "books_sha": stream.sha256(),
        "store": {"id": None},
        "summary_1x": summary,
        "summary_2x": summary,
        "score": item.as_dict(),
        "integrity": integrity.as_dict(),
        "artifacts": written,
    }
    (out_dir / "scorecard.json").write_text(json.dumps(card))
    paths = {name: str(out_dir / name) for name in ARTIFACTS}
    return OfficialResult(
        Stage.IS, candidate, card["stream_sha"], summary, summary, item, integrity, paths
    )


class FakeIS:
    def __init__(self, tiers: Mapping[str, str] | None = None, store_id: str | None = None):
        self.tiers = dict(tiers or {})
        self.store_id = store_id

    def __call__(self, candidate_dir: Path, **kwargs) -> OfficialResult:
        team = kwargs["team"]
        candidate = sha((Path(candidate_dir) / kit.STRATEGY).read_bytes())
        result = fake_is(kwargs["out_dir"], team, candidate, tier=self.tiers.get(team, "A"))
        if self.store_id is not None:  # the IS mount the round's runs read
            card_path = Path(result.artifacts["scorecard.json"])
            card = json.loads(card_path.read_text())
            card["store"] = {"id": self.store_id}
            card_path.write_text(json.dumps(card))
        return result


def ranked_round(
    tmp: Path,
    sources: Mapping[str, str],
    *,
    mount_id: str,
    generation_id: str,
    tiers: Mapping[str, str] | None = None,
    approve: bool = True,
    activate: bool = True,
    critic: bool = True,
    journal_path: Path | None = None,
    store_root: Path | None = None,
    tamper_ranking: Callable[[dict], None] | None = None,
) -> dict:
    """A journal holding a real A1 and A2 (:func:`activate_scratch`, unless ``activate`` is false
    or ``journal_path`` names a journal that already holds them), a closed final round whose teams
    were evaluated by :class:`FakeIS` on the mount ``mount_id``, critic reviews, the final ranking
    (no near-duplicates) and -- ``approve`` -- the user's ``{"action": "freeze"}``.

    ``store_root`` is that IS mount's directory, which ``evaluate_round`` reads (its manifest's id
    is ``mount_id``; gaps fix round 4, R3): by default ``mounts/is-<mount_id>`` beside ``tmp``."""

    paths = {
        "journal": tmp / "journal.jsonl" if journal_path is None else Path(journal_path),
        "rounds": tmp / "rounds",
        "out": tmp / "official",
        "salts": tmp / "salts",
        "freeze": tmp / "freeze" / "freeze-record.json",
        "key": write_key(tmp / "key" / "signing.key"),
    }
    path = paths["journal"]
    if store_root is None:
        store_root = _mount_beside(tmp, mount_id)
    if journal_path is None:
        journal.initialize(path)
    if activate and journal_path is None:
        paths["activation"] = activate_scratch(
            tmp, path, generation_id=generation_id, mount_id=mount_id
        )
    teams = sorted(sources)
    journal.append(
        path,
        "round_opened",
        {
            "round_id": ROUND,
            "teams": teams,
            "order": rounds.salted_order(teams, ROUND_SALT),
            "salt_hex": ROUND_SALT,
        },
    )
    submissions = {}
    for team, source in sources.items():
        digest = sha(source)
        directory = paths["rounds"] / ROUND / "harvest" / team / "candidates" / digest
        directory.mkdir(parents=True)
        (directory / kit.STRATEGY).write_text(source, encoding="utf-8")
        receipt = sha(f"receipt-{team}")
        journal.append(
            path,
            "submission_received",
            {
                "round_id": ROUND,
                "team": team,
                "receipt_sha256": receipt,
                "candidate_sha": digest,
                "valid": True,
                "harvested_at": 1.0,
                "harvested_utc": "2026-10-05T00:00:00Z",
                "confirmed": True,
                "counts": True,
            },
        )
        submissions[team] = Submission(team, digest, directory, ROUND, receipt, trial_count=2)
    journal.append(path, "round_closed", {"round_id": ROUND})
    evaluate.evaluate_round(
        ROUND,
        submissions=submissions,
        store_root=store_root,
        out_root=paths["out"],
        journal=path,
        final=True,
        evaluator=FakeIS(tiers, store_id=mount_id),
    )
    for team, submission in submissions.items() if critic else ():
        journal.append(
            path,
            "critic_reviewed",
            {
                "round_id": ROUND,
                "team": team,
                "candidate_sha": submission.candidate_sha,
                "findings": [],
            },
        )
    current = evaluate.current_results(path, ROUND, final=True)
    ranked, finalists = rank.is_ranking(current.official(), lambda a, b: False)
    payload = rank.ranking_payload(
        ROUND, ranked, finalists, final=True, current=current, journal=path
    )
    if tamper_ranking is not None:  # a ranking recorded otherwise (a test's forgery)
        tamper_ranking(payload)
    rank.record_ranking(path, payload)
    if approve:
        journal.append(
            path,
            journal.USER_DECISION,
            {"quote": "Freeze the field.", "decision": {"action": "freeze"}},
        )
    paths.update(
        current=current,
        ranked=ranked,
        finalists=finalists,
        candidates={team: s.candidate_dir for team, s in submissions.items()},
        submissions=submissions,
        generation_id=generation_id,
        mount_id=mount_id,
    )
    return paths


def _mount_beside(tmp: Path, mount_id: str) -> Path:
    """The IS mount ``mounts/is-<mount_id>`` in ``tmp`` or beside it."""

    for base in (Path(tmp), Path(tmp).parent):
        found = base / "mounts" / f"is-{mount_id}"
        if found.is_dir():
            return found
    raise ValueError(f"no mounts/is-{mount_id[:12]} in or beside {tmp}: pass store_root")


def freeze_round(paths: dict) -> Path:
    """Freeze ``ranked_round``'s field with a fresh salt; return the record."""

    salt = freeze.ensure_salt(paths["journal"], salt_dir=paths["salts"])
    return freeze.freeze_field(
        paths["finalists"],
        paths["current"].official(),
        journal=paths["journal"],
        out=paths["freeze"],
        key=KEY,
        generation_id=paths["generation_id"],
        mount_id=paths["mount_id"],
        salt_hex=salt,
        candidates=paths["candidates"],
    )


# --------------------------------------------------------------------------------------------------
# the official sealed evaluator, in process


class InProcessOfficial:
    """``official.official_evaluate``'s contract for the holdout and catch-up, in this process
    (see the module docstring). ``faults`` raise ``OrganizerFault`` for those teams; ``on_call``
    sees ``(team, stage)`` before anything runs; ``events`` adds engine events (``kind`` by team)
    to the 1x run; ``nonfinite`` writes a NaN into those teams' 1x daily returns."""

    def __init__(
        self,
        *,
        faults: Iterable[str] = (),
        on_call: Callable[[str, Stage], None] | None = None,
        events: Mapping[str, str] | None = None,
        nonfinite: Iterable[str] = (),
        key: bytes = KEY,
    ) -> None:
        self.faults = set(faults)
        self.on_call = on_call
        self.events = dict(events or {})
        self.nonfinite = set(nonfinite)
        self.key = key
        self.calls: list[tuple[str, Stage]] = []

    def __call__(
        self,
        candidate_dir: Path,
        *,
        stage: Stage,
        store_root: Path,
        out_dir: Path,
        freeze_record: Path,
        team: str,
        key: bytes | None = None,
        catchup_end: pd.Timestamp | None = None,
        cpus: object = None,
        integrity_mode: str = "full",
        secret_start_salt: bytes | None = None,
        **_: object,
    ) -> OfficialResult:
        stage = Stage(stage)
        self.calls.append((team, stage))
        if self.on_call is not None:
            self.on_call(team, stage)
        if team in self.faults:
            raise OrganizerFault("the launcher failed", stage=stage, team=team, stderr="bwrap: no")
        assert secret_start_salt is not None
        record = verify_freeze_record(Path(freeze_record), key or self.key)
        assert sha(secret_start_salt) == record.salt_sha256
        root = build_sealed_partition(Path(store_root), Path(freeze_record), key=key or self.key)
        store = CausalStore.open(root)
        code = (Path(candidate_dir) / kit.STRATEGY).read_bytes()
        start, end = stage_bounds(stage, catchup_end=catchup_end)
        decisions = list(mondays(pass_start(stage, salt=secret_start_salt), end))
        stream = run_in_process(
            load_strategy(Path(candidate_dir) / kit.STRATEGY),
            store,
            decisions,
            limits=policy_limits(),
            run_seed=POLICY.runtime.run_seed,
        )
        results, summaries = evaluate_stream(stream, store, stage=stage, catchup_end=catchup_end)
        s1, s2 = dict(summaries[1.0]), dict(summaries[2.0])
        s1["dsr"] = metrics.deflated_sharpe(
            results[1.0].daily_returns,
            trial_count=metrics.SEALED_TRIALS,
            trial_sharpe_dispersion=0.0,
        )
        item = None
        if stage is Stage.HOLDOUT:
            item = score(team, sha(code), s1, s2, stage=stage, integrity_ok=True, ruined=False)
        books = BookStream(tuple(w for w in stream.weeks if start <= w.decision_time))
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        assert not any(out_dir.iterdir())
        written = {}
        books.to_frame().to_parquet(out_dir / "books.parquet", index=False)
        for multiplier, result in results.items():
            daily = result.daily_returns.rename("return")
            if multiplier == 1.0 and team in self.nonfinite:
                daily = daily.copy()
                daily.iloc[len(daily) // 2] = np.nan
            daily.to_csv(out_dir / f"daily_{multiplier:g}x.csv", index_label="day")
        for name, field in (
            ("fills.parquet", "fills"),
            ("events.parquet", "events"),
            ("exposures.parquet", "exposures"),
        ):
            frames = []
            for multiplier, result in results.items():
                frame = getattr(result, field).assign(cost_multiplier=float(multiplier))
                if field == "events" and multiplier == 1.0 and team in self.events:
                    extra = pd.DataFrame(
                        [
                            {
                                "time": start,
                                "symbol": "BTCUSDT",
                                "kind": self.events[team],
                                "detail": "x",
                            }
                        ],
                        columns=list(EVENT_COLUMNS),
                    ).assign(cost_multiplier=1.0)
                    frame = pd.concat([frame, extra], ignore_index=True)
                frames.append(frame)
            pd.concat(frames, ignore_index=True).to_parquet(out_dir / name, index=False)
        for name in ARTIFACTS:
            if name != "scorecard.json":
                written[name] = {"path": name, "sha256": sha((out_dir / name).read_bytes())}
        integrity = IntegrityReport(True, (), (), (), 0.1, "integrity quick: passed")
        twin = TwinCheck(True, len(books.weeks), 0, None, "identical books")
        card = {
            "schema": "top40-v8-scorecard-v1",
            "policy_sha256": policy_sha256(),
            "team": team,
            "stage": stage.value,
            "candidate_sha": sha(code),
            "stream_sha": stream.sha256(),
            "books_sha": books.sha256(),
            "secret_start_commit": secret_start_commit(secret_start_salt),
            "twin": {**twin.public(), "commit": twin_commit(secret_start_salt)},
            "store": {"id": store.id, "kind": store.kind, "cut": None},
            "freeze_record_sha256": sha(Path(freeze_record).read_bytes()),
            "dsr_inputs": {
                "trial_count": metrics.SEALED_TRIALS,
                "trial_sharpe_dispersion": 0.0,
                "source": "sealed",
            },
            "summary_1x": s1,
            "summary_2x": s2,
            "score": None if item is None else item.as_dict(),
            "integrity_mode": integrity_mode,
            "integrity": integrity.as_dict(),
            "artifacts": written,
        }
        (out_dir / "scorecard.json").write_text(json.dumps(strict_json(card), sort_keys=True))
        paths = {name: str(out_dir / name) for name in ARTIFACTS}
        return OfficialResult(
            stage, sha(code), stream.sha256(), s1, s2, item, integrity, paths, None, twin
        )


def in_process_replay(candidate: Path, store: CausalStore, decisions) -> BookStream:
    """The catch-up's replay, in this process (the fixture strategies are trusted)."""

    return run_in_process(
        load_strategy(Path(candidate) / kit.STRATEGY),
        store,
        list(decisions),
        limits=policy_limits(),
        run_seed=POLICY.runtime.run_seed,
    )


# --------------------------------------------------------------------------------------------------
# a mirror of the sources, for the CLI's real path


# R-A1-CALIBRATED (Task 38): A1 and A2 refuse unless the policy's calibration receipt read the
# bound IS mount's data and reproduces there. Fixture data was never calibrated, so a mirror that
# activates on it stands the gate in with this line (``calibration_gate=False``, the default);
# ``test_v8_activation`` runs the real gate on a mirror that keeps it (``calibration_gate=True``).
CALIBRATION_GATE = "    return calibration.a1_problems(Path(mount), policy)\n"
CALIBRATION_STAND_IN = "    return []  # a test mirror on fixture data (finals.make_mirror)\n"


def make_mirror(root: Path, *, git: bool = False, calibration_gate: bool = False) -> Path:
    """An isolated copy at ``root`` of what the finals CLIs run and bind: the sources, the
    ``top40v8_*`` scripts, ``uv.lock``, ``pyproject.toml``, the prompts, schemas, generated
    documents and charter. Calibration artifacts belong to their original edition and are never
    inputs to this synthetic transition fixture.
    Its ``probes.JOURNAL`` is its own. ``git`` makes it a committed checkout (A1 binds committed
    files only). Unless ``calibration_gate``, its activations' calibration check is a stand-in
    (:data:`CALIBRATION_GATE`): fixture data has no calibration receipt."""

    shutil.copytree(ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    # Synthetic CLI transition tests do not acquire a production market-data generation.
    # Their A1 build provenance prerequisite is stood in; the actual chain and closure gates
    # are exercised independently by test_v8_adversarial and amendment provenance tests.
    a1_gate = root / "src" / "crypto_trade" / "tournament" / "v8" / "activation.py"
    original = a1_gate.read_text()
    call = (
        "            problems = provenance.provenance_problems("
        "Path(generation), policy=policy, repo=root)"
    )
    assert original.count(call) == 1
    assert original.count("require_scoring=require_committed") == 2
    a1_gate.write_text(
        original.replace(
            call, "            problems = []  # synthetic transition fixture only"
        ).replace("require_scoring=require_committed", "require_scoring=False")
    )
    if not calibration_gate:
        gate = root / "src" / "crypto_trade" / "tournament" / "v8" / "activation.py"
        text = gate.read_text(encoding="utf-8")
        if text.count(CALIBRATION_GATE) != 1:
            raise RuntimeError("activation.calibration_problems changed: update finals.py")
        gate.write_text(text.replace(CALIBRATION_GATE, CALIBRATION_STAND_IN), encoding="utf-8")
    (root / "scripts").mkdir(parents=True)
    for script in (ROOT / "scripts").glob("top40v8_*"):
        if script.is_file():
            shutil.copy2(script, root / "scripts" / script.name)
    for name in ("uv.lock", "pyproject.toml", "TOURNAMENT-CHARTER-TOP40-V8.md"):
        shutil.copyfile(ROOT / name, root / name)
    for part in (
        "tournament/top40-v8/prompts",
        "tournament/top40-v8/schemas",
        "tournament/top40-v8/team-kit/docs",
    ):
        shutil.copytree(ROOT / part, root / part)
    residuals = Path("docs/superpowers/notes/2026-10-04-top40-v8-residuals.md")
    (root / residuals).parent.mkdir(parents=True, exist_ok=True)
    (root / residuals).write_text("Synthetic organizer fixture. No historical review evidence.\n")
    if git:
        commit(root)
    return root


def commit(root: Path, message: str = "mirror") -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    if not (root / ".git").exists():
        git("init", "-q")
        (root / ".gitignore").write_text("tournament/top40-v8/private/\n__pycache__/\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", message)
