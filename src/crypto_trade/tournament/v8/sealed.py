# Forked from src/crypto_trade/cup50v3/lifecycle.py @ 9de60361 (the top50-v4 branch's
# start_observation_batch, restart_interrupted_points and atomic_release -- the salted order, the
# private points, the all-or-nothing release -- rebuilt on the V8 journal, freeze record and
# official evaluator; no line of the original survives verbatim).
"""The sealed holdout batch, its atomic release and the user's decision table (spec §9-§10; plan
Task 32). Organizer-only: never in a team's kit (``kit_build.EXCLUDED``).

**The batch** (:func:`run_sealed_batch`) is the one look at the holdout. It opens only against a
freeze record that verifies under the organizer's key and is the very record ``field_frozen``
journaled (``SealedRefused`` otherwise: no freeze, no batch). Its points -- every finalist and the
reference books -- run serially, one at a time, in the **salted order** (:func:`sealed_order`:
sha256 of a domain, the freeze salt and the point's name), so nobody can know the order before the
release reveals the salt. Each finalist is ``official.official_evaluate`` on the holdout of the
sealed generation (``snapshot.build_sealed_partition``), with the freeze salt as its secret start
(R-OFFICIAL-SECRET-START) and its twin (R-SEALED-TWIN), integrity ``full`` and a sealed DSR
(``metrics.SEALED_TRIALS``, dispersion 0: R-DSR-INPUTS). The references (``references.REFERENCES``
over the holdout Mondays, in process, and BTC buy and hold) are a point of the same batch.

**The point of no return.** Before the first point runs, the batch journals ``sealed_observed``.
From that record on the journal refuses every amendment (``journal._LATE_AMENDMENT``): a field
re-opened after sealed evidence was seen is how a prior edition lost its result.

**Private until the release.** A point's artifacts are written under ``<out_root>/private/``
(0700), the twin's first differing week beside them (``attempt-NN.twin.json``, 0600: the scorecard
holds only its commitment). The journal records each point as ``official_evaluated`` with the
batch, the attempt, the scorecard's sha256 and the evaluator's fingerprint -- never a number.

**Every step re-checks the activations first** (ruling R-ACTIVE-CHECK): the batch and the release
take the finals lock and refuse unless A1 and A2 still hold (``activation.check_active``: the
signed records, the files and receipts they bind, the default file sets, the code fingerprints,
the pinned CLI). An edit to the code that runs the batch, picks the top or draws the table, made
after A2, stops them here.

**The user's word first** (ruling R-POINT-OF-NO-RETURN-ENFORCED, Task 38): under the same lock,
before anything else, the batch and the release refuse (``SealedRefused``: nothing run or
written, no ``sealed_observed``) when the user's latest word stops them -- a cancel, a hold in
force, or a later word that withdrew the freeze they stand on -- read by the one helper the status
advises on (``user_word.finals_problem``).

**Resumable.** A point is done when its latest record is newer than its latest organizer fault; a
restart runs the points still to do, in the salted order, and sweeps what a killed run left
(staging directories, the private temporary directory). A point a killed run computed and never
journaled stays on disk and is named in a ``sealed_orphans`` incident -- it counts for nothing, and
nothing it computed is lost from the record. Once released, the batch never runs again. An
``OrganizerFault`` is journaled as an ``incident`` and the batch goes on; it then raises
:class:`BatchFaulted`: repair and run again. A re-run of every point after a fix needs
``rerun_reason``. A batch whose points would come from different evaluators -- other code,
libraries, interpreter, policy or store than the points already run, or than the evaluator the
field was frozen under -- is refused (R-EVALUATOR-FINGERPRINT); a substitute evaluator, or an
integrity mode other than ``full``, is refused on the tournament journal.

**The release** (:func:`release`) is all or nothing. It refuses while any finalist's latest point
is missing or faulted (the R-RANK-COMPLETE analogue: an organizer fault is repaired and re-run
before the release, never released around), while the points' fingerprints differ, and for a point
whose DSR is not the sealed look's or whose commitments are not the salt's. It then reveals the
salt, ``S`` and the twin shift ``k`` with every twin's detail, tiers and ranks the holdout by the
same rule family (tier B below ``holdout_min_positive_folds`` of 5 folds; tier C over
``max_invalid_week_fraction`` invalid weeks), walks the near-duplicates for the pre-registered top
``POLICY.scoring.desks`` (the audit record) -- skipping a finalist whose holdout books
near-duplicate a reference book or a degenerate probe, which the reference point ran on the
holdout too (``reference_clone``, ruling R-REFERENCE-CLONE) -- and writes ``release.json`` -- to a
temporary name, flushed, then hard-linked into place, which refuses an existing release. A kill
before that link
leaves no ``release.json``; a kill between the link and ``release_published`` leaves one the
journal never saw -- no release: the next release names it (with its sha256) in an
``unjournaled_release`` incident, removes it and releases again.

**The decision table** (:func:`decision_table`, spec §9; built in :mod:`holdout_table`) shows
every finalist with IS and holdout side by side, with the reference and BTC rows and the
IS-versus-holdout divergence flag (R-HINDSIGHT-RESIDUAL). The user decides from it; the decision
is journaled verbatim (``top40v8_decide.py record --quote``). On the tournament journal the
official workers run on the organizer's CPUs only (R-TWO-CPUS).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8 import (
    activation,
    evaluate,
    freeze,
    journal,
    metrics,
    uniqueness,
    user_word,
)
from crypto_trade.tournament.v8.books import BookStream, run_in_process
from crypto_trade.tournament.v8.freeze_record import (
    FreezeRecord,
    FreezeRecordError,
    verify_freeze_record,
)
from crypto_trade.tournament.v8.holdout_table import TABLE_COLUMNS, decision_table, table_packet
from crypto_trade.tournament.v8.integrity import policy_limits
from crypto_trade.tournament.v8.kit import btc_benchmark
from crypto_trade.tournament.v8.official import (
    SCORECARD,
    OfficialResult,
    OrganizerFault,
    official_evaluate,
    secret_start,
    secret_start_commit,
    twin_commit,
    twin_shift_weeks,
)
from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v8.publish import sharpe_ci
from crypto_trade.tournament.v8.references import PROBES, REFERENCES
from crypto_trade.tournament.v8.scoring import rank, score, select_finalists
from crypto_trade.tournament.v8.simulation import evaluate_stream, strict_json
from crypto_trade.tournament.v8.snapshot import SealedAccessError, build_sealed_partition
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, stage_bounds, stage_mondays

STAGE = Stage.HOLDOUT
INTEGRITY_MODE = "full"
RELEASE = "release.json"
RELEASE_SCHEMA = "top40-v8-release-v1"
PRIVATE = "private"
REFERENCE_POINT = "references"
REFERENCE_FILE = "references.json"
TWIN_SUFFIX = ".twin.json"
ORDER_DOMAIN = b"t8-sealed-order|"
LOCK = ".sealed.lock"
TMP = ".tmp"
RELEASE_PUBLISHED = "release_published"
ATTEMPT = re.compile(r"attempt-([0-9]{2,})")
STAGING = re.compile(r"\.attempt-[0-9]{2,}\.staging-.+")
BTC_BENCHMARK = "btc-buy-and-hold"

journal_module = journal  # the module, under a name the ``journal=`` arguments cannot shadow


class SealedError(RuntimeError):
    """The sealed batch or its release cannot proceed as asked."""


class SealedRefused(SealedError):  # noqa: N818 - named for what it reports
    """A precondition does not hold: no verified freeze record, the wrong record, a salt that is
    not the freeze's, mixed evaluators, a point missing or faulted, a release already out."""


class BatchFaulted(SealedError):  # noqa: N818 - named for what it reports
    """Some points met an organizer fault: each is journaled as an ``incident``, nothing of it
    counted. Repair, then run the batch again: the done points are kept."""

    def __init__(self, faults: Mapping[str, OrganizerFault]) -> None:
        self.faults = dict(faults)
        super().__init__(
            f"organizer faults in the sealed batch ({', '.join(sorted(self.faults))}): journaled "
            "as incidents, nothing of them counted; repair and run the batch again"
        )


@dataclasses.dataclass(frozen=True)
class Batch:
    """A verified freeze record and its journal entry: what a batch, its release and the
    catch-up open against. ``id`` is the sha256 of the record file's bytes."""

    path: Path
    record: FreezeRecord
    id: str
    frozen: Mapping[str, Any]

    @property
    def teams(self) -> list[str]:
        return [str(entry["team"]) for entry in self.record.finalists]

    def finalist(self, team: str) -> Mapping[str, Any]:
        for entry in self.record.finalists:
            if entry["team"] == team:
                return entry
        raise SealedRefused(f"{team} is not a finalist of this freeze")


@dataclasses.dataclass(frozen=True)
class PointState:
    """A point as the journal tells it: its latest record (``None`` before it ran), and whether
    that record is current -- newer than the point's latest organizer fault."""

    name: str
    latest: Mapping[str, Any] | None
    current: bool
    faulted: bool


# --------------------------------------------------------------------------------------------------
# the gate and the order


def open_batch(
    freeze_record: Path,
    journal_path: Path,
    *,
    key: bytes | None = None,
    records: Sequence[journal.Record] | None = None,
) -> Batch:
    """The batch of ``freeze_record``: the record verified under ``key`` (default: the
    organizer's key file) and the very file ``field_frozen`` journaled. ``SealedRefused``
    otherwise -- no freeze record, no sealed anything."""

    path = Path(freeze_record)
    try:
        data = path.read_bytes()
        record = verify_freeze_record(path, organizer_key(key, journal_path))
    except (FreezeRecordError, OSError) as error:
        raise SealedRefused(
            f"the holdout stays sealed: no verified freeze record at {path} ({error})"
        ) from None
    try:
        frozen = freeze.frozen(
            journal_module.read(Path(journal_path)) if records is None else records
        )
    except freeze.FreezeError as error:
        raise SealedRefused(str(error)) from None
    batch = hashlib.sha256(data).hexdigest()
    if frozen is None or frozen.get("record_sha256") != batch:
        raise SealedRefused(
            f"{path} is not the freeze record the journal's field_frozen names: no batch opens "
            "against a record the journal never froze"
        )
    return Batch(path, record, batch, frozen)


def sealed_order(points: Sequence[str], salt: bytes) -> list[str]:
    """The batch's order: ``points`` sorted by sha256(``ORDER_DOMAIN`` || salt || name)."""

    if not isinstance(salt, bytes) or not salt:
        raise SealedRefused("the sealed order needs the freeze salt")
    return sorted(
        points, key=lambda name: hashlib.sha256(ORDER_DOMAIN + salt + name.encode()).digest()
    )


def batch_points(batch: Batch) -> list[str]:
    """Every point of the batch: each finalist and the references."""

    return [*batch.teams, REFERENCE_POINT]


def point_states(records: Sequence[journal.Record], batch: Batch) -> dict[str, PointState]:
    """Each point's state in the batch (see :class:`PointState`)."""

    latest: dict[str, tuple[int, Mapping[str, Any]]] = {}
    faults: dict[str, int] = {}
    for index, record in enumerate(records):
        payload = record.payload
        if payload.get("batch") != batch.id or payload.get("stage") != STAGE.value:
            continue
        point = str(payload.get("point"))
        if record.event_type == evaluate.OFFICIAL_EVALUATED:
            latest[point] = (index, payload)
        elif record.event_type == journal_module.INCIDENT and payload.get("kind") == (
            "organizer_fault"
        ):
            faults[point] = index
    states = {}
    for name in batch_points(batch):
        found = latest.get(name)
        fault = faults.get(name, -1)
        current = found is not None and found[0] > fault
        states[name] = PointState(name, None if found is None else found[1], current, fault >= 0)
    return states


# --------------------------------------------------------------------------------------------------
# the batch


def run_sealed_batch(
    freeze_record: Path,
    *,
    store_root: Path,
    out_root: Path,
    journal: Path,
    key: bytes | None = None,
    salt: bytes | None = None,
    salt_dir: Path | None = None,
    evaluator: Callable[..., OfficialResult] = official_evaluate,
    cpus: tuple[int, ...] | None = None,
    integrity_mode: str = INTEGRITY_MODE,
    rerun_reason: str | None = None,
    policy: Policy = POLICY,
) -> None:
    """Run the sealed batch of ``freeze_record`` (see the module docstring): every point still to
    do, serially, in the salted order, into ``out_root/private``. ``store_root`` is the
    generation the record binds; ``salt`` the freeze salt (default: the stored one, from
    ``salt_dir``); ``cpus`` defaults to ``POLICY.host.organizer_cpus``. Raises
    :class:`BatchFaulted` after the last point when any point met an organizer fault."""

    journal_path, out_root = Path(journal), Path(os.path.abspath(out_root))  # journaled paths
    tournament = evaluate.is_tournament_journal(journal_path)
    if tournament and (evaluator is not official_evaluate or integrity_mode != INTEGRITY_MODE):
        raise SealedRefused(  # before the journal is so much as read
            "a substitute evaluator or a quick integrity serves tests and the rehearsal only, "
            "never the tournament journal"
        )
    cpus = organizer_cpus(cpus, tournament=tournament, policy=policy)
    if rerun_reason is not None and (not isinstance(rerun_reason, str) or not rerun_reason.strip()):
        raise SealedRefused("a re-run of the batch needs its reason")
    key = organizer_key(key, journal_path)
    with finals(journal_path):
        records = journal_module.read(journal_path)
        refuse_on_the_users_word(records, "holdout")  # before sealed_observed, before anything
        activation.check_active(journal_path, key, ("A1", "A2"), records=records, policy=policy)
        batch = open_batch(freeze_record, journal_path, key=key, records=records)
        if released(records, batch):
            raise SealedRefused("the batch is released: the sealed batch never runs again")
        salt = batch_salt(batch, journal_path, salt, salt_dir)
        try:
            sealed_root = build_sealed_partition(Path(store_root), batch.path, key=key)
        except SealedAccessError as error:
            raise SealedRefused(str(error)) from None
        env = live_evaluator()
        check_evaluator(env, batch.frozen.get("evaluator") or {}, "the field was frozen under")
        order = sealed_order(batch_points(batch), salt)
        with _batch_lock(out_root), _private_tmp(out_root / TMP) as scratch:
            states = point_states(records, batch)
            done = [s.latest for s in states.values() if s.current and s.name != REFERENCE_POINT]
            for payload in done:
                if rerun_reason is None:
                    check_evaluator(env, payload.get("evaluator") or {}, "earlier points ran under")
            pending = [p for p in order if rerun_reason is not None or not states[p].current]
            swept = _sweep(out_root / PRIVATE, scratch)
            if swept:
                _incident(journal_path, batch, None, "sealed_leftovers", "swept", swept=swept)
            orphans = _orphans(out_root / PRIVATE, records, batch)
            if orphans:  # computed by a killed run, never journaled: kept, and named
                _incident(
                    journal_path,
                    batch,
                    None,
                    "sealed_orphans",
                    "attempts a killed run computed and never journaled; they count for nothing",
                    orphans=orphans,
                )
            if not any(r.event_type == journal_module.SEALED_OBSERVED for r in records):
                # The point of no return, journaled before the first point runs.
                journal_module.append(
                    journal_path,
                    journal_module.SEALED_OBSERVED,
                    {
                        "batch": batch.id,
                        "freeze_record": str(batch.path),
                        "points": len(order),
                        "order_commitment": _order_commitment(order, salt),
                        "generation_id": batch.record.generation_id,
                        "evaluator": env,
                    },
                )
            faults: dict[str, OrganizerFault] = {}
            for point in pending:
                if point == REFERENCE_POINT:
                    _run_references(batch, sealed_root, out_root, journal_path, rerun_reason)
                    continue
                fault = _run_team(
                    batch,
                    point,
                    store_root=Path(store_root),
                    out_root=out_root,
                    journal_path=journal_path,
                    key=key,
                    salt=salt,
                    evaluator=evaluator,
                    cpus=cpus,
                    integrity_mode=integrity_mode,
                    rerun_reason=rerun_reason,
                )
                if fault is not None:
                    faults[point] = fault
    if faults:
        raise BatchFaulted(faults)


def refuse_on_the_users_word(records: Sequence[journal.Record], step: str) -> None:
    """Ruling R-POINT-OF-NO-RETURN-ENFORCED: ``SealedRefused`` -- nothing run, nothing written, no
    ``sealed_observed`` -- when the user's latest word stops ``step`` (``"holdout"`` or
    ``"release"``): a cancel, a hold in force, or a later word that withdrew the freeze it stands
    on (``user_word.finals_problem``, the status's own reading). The way on is the user's."""

    word = user_word.finals_problem(records, step)
    if word is not None:
        raise SealedRefused(
            f"the user's word stops {user_word.IRREVERSIBLE[step]}: {word} -- stop and tell the "
            "user; nothing was run or written"
        )


def organizer_key(key: bytes | None, journal_path: Path) -> bytes:
    """The key of ``journal_path``'s finals (``activation.resolve_key``): ``key``, else the
    organizer's key file checked as ``activation.load_key`` checks it (0600, ours, long enough) --
    on the tournament and rehearsal journals their own fixed key, never the other's."""

    try:
        return activation.resolve_key(Path(journal_path), key)
    except activation.ActivationError as error:
        raise SealedRefused(str(error)) from None


def parse_cpus(text: str) -> tuple[int, ...]:
    """``"18,19"`` as CPU numbers; ``ValueError`` for anything else (a CLI's ``--cpus`` type:
    argparse refuses it with exit 2)."""

    cpus = tuple(int(part) for part in str(text).split(",") if part.strip())
    if not cpus or any(cpu < 0 for cpu in cpus):
        raise ValueError(f"CPU numbers, comma-separated: {text!r}")
    return cpus


def organizer_cpus(
    cpus: Sequence[int] | None, *, tournament: bool, policy: Policy = POLICY
) -> tuple[int, ...]:
    """The CPUs the official workers are pinned to: the policy's organizer CPUs by default; on
    the tournament journal never others (R-TWO-CPUS)."""

    chosen = tuple(policy.host.organizer_cpus) if cpus is None else tuple(cpus)
    if tournament and not set(chosen) <= set(policy.host.organizer_cpus):
        raise SealedRefused(
            f"on the tournament journal the workers run on {list(policy.host.organizer_cpus)} "
            f"only (R-TWO-CPUS), not {list(chosen)}"
        )
    return chosen


def released(records: Sequence[journal.Record], batch: Batch) -> bool:
    """Whether ``batch`` has been released."""

    return any(
        r.event_type == RELEASE_PUBLISHED and r.payload.get("batch") == batch.id for r in records
    )


def _orphans(private: Path, records: Sequence[journal.Record], batch: Batch) -> list[str]:
    """The ``<point>/attempt-NN`` directories holding a computed run that no record of the batch
    names -- neither a point, nor an organizer fault, nor an earlier ``sealed_orphans``."""

    named: set[str] = set()
    for record in records:
        payload = record.payload
        if payload.get("batch") != batch.id:
            continue
        if record.event_type == evaluate.OFFICIAL_EVALUATED:
            named.add(str(payload.get("out_dir")))
        elif record.event_type == journal_module.INCIDENT:
            if payload.get("kind") == "organizer_fault":
                named.add(
                    str(private / str(payload.get("point")) / f"attempt-{payload['attempt']:02d}")
                )
            named.update(str(private / name) for name in payload.get("orphans") or ())
    found = []
    if private.is_dir():
        for point in sorted(private.iterdir()):
            if not point.is_dir() or point.is_symlink():
                continue
            for entry in sorted(point.iterdir()):
                if ATTEMPT.fullmatch(entry.name) and entry.is_dir() and any(entry.iterdir()):
                    if str(entry) not in named:
                        found.append(f"{point.name}/{entry.name}")
    return found


def _run_team(
    batch: Batch,
    team: str,
    *,
    store_root: Path,
    out_root: Path,
    journal_path: Path,
    key: bytes | None,
    salt: bytes,
    evaluator: Callable[..., OfficialResult],
    cpus: tuple[int, ...],
    integrity_mode: str,
    rerun_reason: str | None,
) -> OrganizerFault | None:
    entry = batch.finalist(team)
    candidate = Path(str(entry["candidate_dir"]))
    check_candidate(candidate, str(entry["candidate_sha"]), team)
    out_dir = _next_attempt(out_root / PRIVATE / team)
    attempt = int(ATTEMPT.fullmatch(out_dir.name).group(1))  # type: ignore[union-attr]
    before = evaluate.environment()
    try:
        result = evaluator(
            candidate,
            stage=STAGE,
            store_root=store_root,
            out_dir=out_dir,
            freeze_record=batch.path,
            team=team,
            key=key,
            cpus=cpus,
            integrity_mode=integrity_mode,
            secret_start_salt=salt,
        )
    except OrganizerFault as fault:
        _incident(
            journal_path,
            batch,
            team,
            "organizer_fault",
            fault.reason,
            attempt=attempt,
            stderr=clip(fault.stderr),
        )
        return fault
    after = evaluate.environment()
    changed = sorted(key_ for key_ in after if str(before[key_]) != str(after[key_]))
    if changed:
        _incident(
            journal_path,
            batch,
            team,
            "evaluator_changed",
            f"{', '.join(changed)} changed during the sealed run: the batch is mixed",
            attempt=attempt,
        )
    twin = result.twin
    twin_file = out_dir.with_name(out_dir.name + TWIN_SUFFIX)
    _write_private(
        twin_file,
        _json_bytes(
            {
                "team": team,
                "passed": None if twin is None else twin.passed,
                "weeks": None if twin is None else twin.weeks,
                "differing_weeks": None if twin is None else twin.differing_weeks,
                "first_difference": None if twin is None else twin.first_difference,
                "detail": None if twin is None else twin.detail,
            }
        ),
    )
    journal_module.append(
        journal_path,
        evaluate.OFFICIAL_EVALUATED,
        {
            "batch": batch.id,
            "stage": STAGE.value,
            "sealed": True,
            "point": team,
            "team": team,
            "attempt": attempt,
            "out_dir": str(out_dir),
            "candidate_sha": result.candidate_sha,
            "scorecard_sha256": _sha256_file(Path(result.artifacts[SCORECARD])),
            "twin_file": str(twin_file),
            "twin_sha256": _sha256_file(twin_file),
            "integrity_mode": integrity_mode,
            "durability_warning": result.durability_warning,
            "rerun_reason": rerun_reason,
            "evaluator": evaluate.evaluator_record(after, result, changed=bool(changed)),
        },
    )
    return None


def _run_references(
    batch: Batch,
    sealed_root: Path,
    out_root: Path,
    journal_path: Path,
    rerun_reason: str | None,
) -> None:
    """The reference point: each reference book over the holdout Mondays, in process on the
    sealed generation, scored by the engine at every cost multiplier and tiered as a team would
    be (informative only), and BTC buy and hold; written privately with each book's 1x daily
    returns, and journaled."""

    out_dir = _next_attempt(out_root / PRIVATE / REFERENCE_POINT)
    attempt = int(ATTEMPT.fullmatch(out_dir.name).group(1))  # type: ignore[union-attr]
    store = CausalStore.open(sealed_root)
    books: dict[str, tuple[BookStream, pd.Series]] = {}
    rows, daily = reference_rows(store, books=books)
    files = {}
    for name, series in daily.items():
        path = out_dir / f"daily_{name}.csv"
        series.rename("return").to_csv(path, index_label="day")
        files[name] = {"path": path.name, "sha256": _sha256_file(path)}
    partners = {}  # R-REFERENCE-CLONE: every reference and probe, a pair partner of the finalists
    for name, (stream, series) in books.items():
        stream_file, daily_file = out_dir / f"books_{name}.parquet", out_dir / f"partner_{name}.csv"
        stream.to_frame().to_parquet(stream_file, index=False)
        series.rename("return").to_csv(daily_file, index_label="day")
        partners[name] = {
            "books": {"path": stream_file.name, "sha256": _sha256_file(stream_file)},
            "daily": {"path": daily_file.name, "sha256": _sha256_file(daily_file)},
            "stream_sha": stream.sha256(),
        }
    body = {"store_id": store.id, "rows": rows, "daily": files, "books": partners}
    _write_private(out_dir / REFERENCE_FILE, _json_bytes(body))
    journal_module.append(
        journal_path,
        evaluate.OFFICIAL_EVALUATED,
        {
            "batch": batch.id,
            "stage": STAGE.value,
            "sealed": True,
            "point": REFERENCE_POINT,
            "attempt": attempt,
            "out_dir": str(out_dir),
            "artifact_sha256": _sha256_file(out_dir / REFERENCE_FILE),
            "rerun_reason": rerun_reason,
        },
    )


def reference_rows(
    store: CausalStore,
    *,
    policy: Policy = POLICY,
    books: dict[str, tuple[BookStream, pd.Series]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, pd.Series]]:
    """The holdout's reference rows (the IS ranking's, ``rank.reference_rows``, on the holdout
    window) and each reference book's 1x daily returns. Given ``books``, every reference and
    degenerate probe is added to it as a pair partner of the finalists: its holdout book stream
    and 1x daily returns (ruling R-REFERENCE-CLONE)."""

    mondays = list(stage_mondays(STAGE))
    fold, ranked = policy.scoring.fold_cost_multiplier, policy.scoring.rank_cost_multiplier
    rows: list[dict[str, Any]] = []
    daily: dict[str, pd.Series] = {}
    for name, book in {**REFERENCES, **(PROBES if books is not None else {})}.items():
        stream = run_in_process(
            book(), store, mondays, limits=policy_limits(), run_seed=policy.runtime.run_seed
        )
        runs, summaries = evaluate_stream(stream, store, stage=STAGE)
        if books is not None:
            books[name] = (stream, runs[fold].daily_returns)
        if name not in REFERENCES:  # a probe: a pair partner only, never a row
            continue
        s1, s2 = summaries[fold], summaries[ranked]
        tiered = score(
            name,
            f"reference:{name}",
            s1,
            s2,
            stage=STAGE,
            integrity_ok=True,
            ruined=bool(runs[fold].final_state.ruined or runs[ranked].final_state.ruined),
        )
        daily[name] = runs[fold].daily_returns
        rows.append(
            {
                "name": name,
                "kind": "reference",
                "tier": tiered.tier,
                "sharpe_2x": tiered.sharpe_rank,
                "worst_fold_2x": tiered.worst_fold_rank,
                "max_dd_2x": tiered.max_dd_rank,
                "positive_folds": tiered.positive_folds,
                "sharpe_1x": tiered.sharpe_1x,
                "cagr_1x": tiered.cagr_1x,
                "max_dd_1x": s1["max_dd"],
                "fold_sharpes_1x": list(s1["fold_sharpes"]),
                "regime_cells": s1.get("regime_cells"),
                "stops": s1.get("stops"),
            }
        )
    start, end = stage_bounds(STAGE)
    btc, filled = btc_benchmark(store, start, end)
    if btc is not None:
        btc = btc.loc[(btc.index >= start) & (btc.index < end)]
        growth = metrics.cagr(btc)
        rows.append(
            {
                "name": BTC_BENCHMARK,
                "kind": "benchmark",
                "tier": None,
                "sharpe_1x": metrics.sharpe(btc),
                "cagr_1x": growth if math.isfinite(growth) else None,
                "max_dd_1x": metrics.max_drawdown(btc),
                "fold_sharpes_1x": metrics.fold_sharpes(btc, fold_bounds(STAGE)),
                "filled_midnights": filled,
            }
        )
    return strict_json(rows), daily  # type: ignore[return-value]


# --------------------------------------------------------------------------------------------------
# the release


def release(
    freeze_record: Path,
    out_root: Path,
    journal: Path,
    *,
    key: bytes | None = None,
    salt: bytes | None = None,
    salt_dir: Path | None = None,
    policy: Policy = POLICY,
) -> Path:
    """Release the sealed batch (see the module docstring): ``out_root/release.json``, written
    whole or not at all, then ``release_published``. Returns its path."""

    journal_path, out_root = Path(journal), Path(os.path.abspath(out_root))  # journaled paths
    target = out_root / RELEASE
    key = organizer_key(key, journal_path)
    with finals(journal_path):
        records = journal_module.read(journal_path)
        refuse_on_the_users_word(records, "release")
        activation.check_active(journal_path, key, ("A1", "A2"), records=records, policy=policy)
        batch = open_batch(freeze_record, journal_path, key=key, records=records)
        if any(r.event_type == RELEASE_PUBLISHED for r in records):
            raise SealedRefused("the batch is released already: the release is written once")
        if not any(
            r.event_type == journal_module.SEALED_OBSERVED and r.payload.get("batch") == batch.id
            for r in records
        ):
            raise SealedRefused("the sealed batch never ran: there is nothing to release")
        salt = batch_salt(batch, journal_path, salt, salt_dir)
        body = release_body(batch, records, salt, policy=policy)
        _clear_release(target, journal_path, batch)
        data = _json_bytes(body, indent=True)
        _link_once(data, target)  # the release appears here, whole, or not at all
        try:
            journal_module.append(
                journal_path,
                RELEASE_PUBLISHED,
                {
                    "batch": batch.id,
                    "release": str(target),
                    "release_sha256": hashlib.sha256(data).hexdigest(),
                    "secret_start": body["secret_start"],
                    "twin_shift_weeks": body["twin_shift_weeks"],
                    "salt_sha256": batch.record.salt_sha256,
                    "ranked": [row["team"] for row in body["ranking"]],
                    "top": list(body["top"]),
                },
            )
        except BaseException:
            _unlink(target)  # a release the journal never saw is no release
            raise
    return target


def _clear_release(target: Path, journal_path: Path, batch: Batch) -> None:
    """What a killed release left -- its temporary files, and a ``release.json`` linked into
    place but never journaled (no ``release_published``: no release) -- is removed, the
    unjournaled release named in an ``incident`` with its sha256 (its numbers may have been
    seen). Anything else at ``target`` is refused, never removed."""

    for entry in target.parent.glob(f".{RELEASE}.*"):
        _unlink(entry)
    if not (target.exists() or target.is_symlink()):
        return
    try:
        body = None if target.is_symlink() else json.loads(target.read_bytes())
    except (OSError, ValueError):
        body = None
    if (
        not isinstance(body, dict)
        or body.get("schema") != RELEASE_SCHEMA
        or body.get("batch") != batch.id
    ):
        raise SealedRefused(f"{target} exists: the release is written once")
    _incident(
        journal_path,
        batch,
        None,
        "unjournaled_release",
        "a killed release linked it and never journaled it: removed, released again",
        release_sha256=_sha256_file(target),
    )
    _unlink(target)


def release_body(
    batch: Batch,
    records: Sequence[journal.Record],
    salt: bytes,
    *,
    policy: Policy = POLICY,
) -> dict[str, Any]:
    """Everything the release publishes, checked first: every finalist's latest point current
    and verified, one evaluator, the sealed DSR, the salt's commitments."""

    states = point_states(records, batch)
    missing = [
        f"{name} ({'faulted' if state.faulted else 'not run'})"
        for name, state in states.items()
        if not state.current
    ]
    if missing:
        raise SealedRefused(
            f"the batch is not complete: {', '.join(missing)} -- an organizer fault is repaired "
            "and the point run again before the release, never released around"
        )
    results: dict[str, OfficialResult] = {}
    twins: dict[str, Mapping[str, Any]] = {}
    prints: dict[str, list[str]] = {}
    commit_s, commit_k = secret_start_commit(salt), twin_commit(salt)
    for team in batch.teams:
        payload = states[team].latest
        assert payload is not None  # current
        evaluator = payload.get("evaluator") or {}
        if evaluator.get("changed_during_run"):
            raise SealedRefused(f"{team}'s evaluator changed during its sealed run: run it again")
        prints.setdefault(str(evaluator.get("fingerprint")), []).append(team)
        try:
            result = evaluate.load_result(
                Path(str(payload["out_dir"])), scorecard_sha256=payload["scorecard_sha256"]
            )
            twin_file = Path(str(payload["twin_file"]))
            if _sha256_file(twin_file) != payload.get("twin_sha256"):
                raise SealedRefused(f"{team}'s twin detail is not the one journaled")
            twins[team] = json.loads(twin_file.read_text(encoding="utf-8"))
        except (evaluate.EvaluationError, OSError, ValueError) as error:
            raise SealedRefused(f"{team}'s sealed point does not verify: {error}") from None
        card = json.loads(Path(result.artifacts[SCORECARD]).read_text(encoding="utf-8"))
        if result.stage is not STAGE or result.score is None:
            raise SealedRefused(f"{team}'s point is not a scored holdout run")
        if result.candidate_sha != batch.finalist(team)["candidate_sha"]:
            raise SealedRefused(f"{team}'s point ran another candidate than the frozen one")
        inputs = card.get("dsr_inputs") or {}
        if (
            inputs.get("trial_count") != metrics.SEALED_TRIALS
            or inputs.get("trial_sharpe_dispersion") != 0.0
        ):
            raise SealedRefused(f"{team}'s DSR is not the sealed look's (R-DSR-INPUTS)")
        if (
            card.get("secret_start_commit") != commit_s
            or (card.get("twin") or {}).get("commit") != commit_k
        ):
            raise SealedRefused(f"{team}'s run did not start from this freeze salt")
        if card.get("freeze_record_sha256") != batch.id:
            raise SealedRefused(f"{team}'s run opened another freeze record")
        results[team] = result
    if len(prints) > 1:
        groups = {fp[:12]: teams for fp, teams in sorted(prints.items())}
        raise SealedRefused(
            f"mixed evaluator fingerprints in the sealed batch ({groups}): re-run every point "
            "under one evaluator before the release"
        )
    references = _load_references(states[REFERENCE_POINT].latest)
    scores = {team: result.score for team, result in results.items()}
    ranked = rank([s for s in scores.values() if s is not None])
    reference_daily = references["daily"][policy.similarity.residual_reference]
    partners = references["books"]
    absent = sorted(({*REFERENCES, *PROBES}) - set(partners))
    if absent:
        raise SealedRefused(
            f"the reference point holds no holdout books of {absent}: every reference and probe "
            "is a pair partner of the finalists (R-REFERENCE-CLONE); run the point again"
        )
    try:
        found = uniqueness.pairs(results, reference_daily)
        against = uniqueness.reference_pairs(results, partners, reference_daily)
    except uniqueness.UniquenessError as error:
        raise SealedRefused(f"the holdout runs cannot be compared: {error}") from None
    clones = uniqueness.reference_clones(against)
    top = select_finalists(
        ranked,
        uniqueness.near_dup_lookup(found),
        k=policy.scoring.desks,
        ineligible=set(clones),  # R-REFERENCE-CLONE: a clone of a reference is never a desk
    )
    is_side = _is_side(batch, policy)
    is_references = _is_references(records, batch)
    finalists = []
    for position, item in enumerate(ranked, start=1):
        result = results[item.team]
        holdout = _side(result, policy)
        holdout["twin"] = dict(twins[item.team])
        holdout["scorecard_sha256"] = states[item.team].latest["scorecard_sha256"]  # type: ignore[index]
        holdout["out_dir"] = states[item.team].latest["out_dir"]  # type: ignore[index]
        finalists.append(
            {
                "team": item.team,
                "candidate_sha": item.candidate_sha,
                "holdout_position": position,
                "top": item.team in {s.team for s in top},
                "reference_clone": clones.get(item.team, []),
                "is": is_side[item.team],
                "holdout": holdout,
            }
        )
    k = twin_shift_weeks(salt)
    return strict_json(
        {
            "schema": RELEASE_SCHEMA,
            "edition": policy.edition,
            "released_at": _utc_now(),
            "batch": batch.id,
            "freeze_record": str(batch.path),
            "freeze_record_sha256": batch.id,
            "a1_sha256": batch.record.a1_sha256,
            "a2_sha256": batch.record.a2_sha256,
            "generation_id": batch.record.generation_id,
            "mount_id": batch.record.mount_id,
            "salt": salt.hex(),
            "salt_sha256": batch.record.salt_sha256,
            "secret_start": secret_start(salt),
            "twin_shift_weeks": k,
            "order": sealed_order(batch_points(batch), salt),
            "evaluator_fingerprint": next(iter(prints)),
            "rule": (
                f"holdout: tiers A/B/C (B below {policy.scoring.holdout_min_positive_folds} of "
                f"{len(fold_bounds(STAGE))} positive 1x folds; C ruin, a strategy-linked "
                f"integrity failure or more than {policy.runtime.max_invalid_week_fraction:.0%} "
                "invalid weeks); inside a tier the 2x Sharpe, the worst-fold 2x Sharpe, the 2x "
                f"max drawdown, the candidate hash; top {policy.scoring.desks} by the "
                "near-duplicate walk, a near-duplicate of a reference book or a probe "
                "(reference_clone) never among them"
            ),
            "divergence_sharpe": policy.scoring.divergence_sharpe,
            "ranking": [item.as_dict() for item in ranked],
            "top": [item.team for item in top],
            "pairs": [pair.as_dict() for pair in found],
            "reference_pairs": [pair.as_dict() for pair in against],
            "reference_clones": clones,
            "finalists": finalists,
            "references": {"holdout": references["rows"], "is": is_references},
        }
    )  # type: ignore[return-value]


def read_release(path: Path, journal_path: Path) -> dict[str, Any]:
    """The release at ``path``, if it is the file ``release_published`` journaled (its sha256)."""

    data = Path(path).read_bytes()
    published = [
        r.payload
        for r in journal_module.read(Path(journal_path))
        if r.event_type == RELEASE_PUBLISHED
    ]
    if (
        len(published) != 1
        or published[0].get("release_sha256") != hashlib.sha256(data).hexdigest()
    ):
        raise SealedRefused(f"{path} is not the release the journal published")
    return json.loads(data)


# --------------------------------------------------------------------------------------------------
# helpers


def _side(result: OfficialResult, policy: Policy) -> dict[str, Any]:
    """One stage's numbers of a run, as the table shows them."""

    s1, s2, item = result.summary_1x, result.summary_2x, result.score
    assert item is not None
    fold, ranked = policy.scoring.fold_cost_multiplier, policy.scoring.rank_cost_multiplier
    return {
        "tier": item.tier,
        "reason": item.reason,
        "sharpe_2x": item.sharpe_rank,
        "worst_fold_2x": item.worst_fold_rank,
        "max_dd_2x": item.max_dd_rank,
        "sharpe_1x": item.sharpe_1x,
        "cagr_1x": item.cagr_1x,
        "max_dd_1x": s1.get("max_dd"),
        "positive_folds": item.positive_folds,
        "fold_sharpes_1x": s1.get("fold_sharpes"),
        "fold_sharpes_2x": s2.get("fold_sharpes"),
        "regime_cells": s1.get("regime_cells"),
        "dsr": s1.get("dsr"),
        "stops": s1.get("stops"),
        "invalid_fraction": s1.get("invalid_fraction"),
        "sharpe_ci_1x": sharpe_ci(evaluate.daily_returns(result, fold), policy=policy),
        "sharpe_ci_2x": sharpe_ci(evaluate.daily_returns(result, ranked), policy=policy),
        "stream_sha": result.stream_sha,
        "integrity_passed": result.integrity.passed,
        "integrity_failed": evaluate.integrity_failures(result),
    }


def _is_side(batch: Batch, policy: Policy) -> dict[str, dict[str, Any]]:
    """Each finalist's IS numbers, from the very evaluation the freeze bound."""

    found = {}
    for entry in batch.record.finalists:
        try:
            result = evaluate.load_result(
                Path(str(entry["is_out_dir"])), scorecard_sha256=entry["scorecard_sha256"]
            )
        except (evaluate.EvaluationError, OSError, ValueError) as error:
            raise SealedRefused(
                f"{entry['team']}'s IS evaluation does not verify: {error}"
            ) from None
        found[str(entry["team"])] = _side(result, policy)
    return found


def _is_references(records: Sequence[journal.Record], batch: Batch) -> list[Mapping[str, Any]]:
    """The reference rows beside the final IS ranking the freeze was made from."""

    found = freeze.final_ranking(records)
    if found is None or found[1].get("round_id") != batch.frozen.get("round_id"):
        return []
    return list(found[1].get("references") or [])


def _load_references(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        raise SealedRefused("the references never ran")
    out_dir = Path(str(payload["out_dir"]))
    try:
        data = (out_dir / REFERENCE_FILE).read_bytes()
        if hashlib.sha256(data).hexdigest() != payload.get("artifact_sha256"):
            raise SealedRefused("the references' artifact is not the one journaled")
        body = json.loads(data)
        daily = {}
        for name, entry in body["daily"].items():
            path = out_dir / entry["path"]
            if _sha256_file(path) != entry["sha256"]:
                raise SealedRefused(f"the reference {name}'s daily returns changed")
            frame = pd.read_csv(path, float_precision="round_trip")  # exactly as written
            index = pd.DatetimeIndex(pd.to_datetime(frame["day"], utc=True), name="day")
            daily[name] = pd.Series(
                frame["return"].to_numpy(dtype=float), index=index.as_unit("us")
            )
        partners = {}
        for name, entry in (body.get("books") or {}).items():
            stream_file = out_dir / entry["books"]["path"]
            daily_file = out_dir / entry["daily"]["path"]
            if (
                _sha256_file(stream_file) != entry["books"]["sha256"]
                or _sha256_file(daily_file) != entry["daily"]["sha256"]
            ):
                raise SealedRefused(f"the partner {name}'s books or daily returns changed")
            stream = BookStream.from_frame(pd.read_parquet(stream_file))
            if stream.sha256() != entry["stream_sha"]:
                raise SealedRefused(f"the partner {name}'s books are not its stream")
            frame = pd.read_csv(daily_file, float_precision="round_trip")
            index = pd.DatetimeIndex(pd.to_datetime(frame["day"], utc=True), name="day")
            partners[name] = (
                stream,
                pd.Series(frame["return"].to_numpy(dtype=float), index=index.as_unit("us")),
            )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SealedRefused(f"the references' point does not verify: {error}") from None
    return {"rows": body["rows"], "daily": daily, "books": partners}


def live_evaluator() -> dict[str, Any]:
    """The evaluator as it is now: ``evaluate.environment()`` (the official closure's code,
    ``uv.lock``, the interpreter) and the policy in force."""

    return {**evaluate.environment(), "policy_sha256": policy_sha256()}


def check_evaluator(env: Mapping[str, Any], recorded: Mapping[str, Any], what: str) -> None:
    """Refuse (``SealedRefused``, "mixed evaluators") unless ``env`` is the evaluator
    ``recorded``: the same code, libraries, interpreter and policy (R-EVALUATOR-FINGERPRINT)."""

    keys = ("code_sha256", "uv_lock_sha256", "python", "policy_sha256")
    differ = sorted(
        k for k in keys if recorded.get(k) is not None and recorded.get(k) != env.get(k)
    )
    missing = sorted(k for k in keys if recorded.get(k) is None)
    if differ or missing:
        raise SealedRefused(
            f"mixed evaluators: the evaluator now is not the one {what} "
            f"({', '.join(differ + missing)}); a sealed batch runs under one evaluator"
        )


def batch_salt(
    batch: Batch, journal_path: Path, salt: bytes | None, salt_dir: Path | None
) -> bytes:
    """The freeze salt of ``batch``: ``salt``, or the stored one; refused unless it is the salt
    the freeze record commits to."""

    if salt is None:
        try:
            salt = freeze.load_salt(journal_path, salt_dir=salt_dir)
        except freeze.FreezeError as error:
            raise SealedRefused(str(error)) from None
    if not isinstance(salt, bytes) or hashlib.sha256(salt).hexdigest() != batch.record.salt_sha256:
        raise SealedRefused("the salt is not the one the freeze record commits to")
    return salt


def _order_commitment(order: Sequence[str], salt: bytes) -> str:
    body = json.dumps(list(order), separators=(",", ":")).encode()
    return hashlib.sha256(body + salt).hexdigest()


def check_candidate(directory: Path, candidate: str, team: str) -> None:
    """Refuse a frozen candidate copy whose ``strategy.py`` no longer hashes to its candidate."""

    try:
        digest = _sha256_file(directory / "strategy.py")
    except OSError as error:
        raise SealedRefused(f"{team}'s frozen candidate cannot be read: {error}") from None
    if digest != candidate:
        raise SealedRefused(f"{team}'s candidate copy no longer hashes to its frozen candidate")


def _incident(
    journal_path: Path, batch: Batch, team: str | None, kind: str, detail: str, **extra: Any
) -> None:
    payload: dict[str, Any] = {
        "batch": batch.id,
        "stage": STAGE.value,
        "kind": kind,
        "detail": clip(detail),
    }
    if team is not None:
        payload.update(point=team, team=team)
    payload.update(extra)
    journal_module.append(journal_path, journal_module.INCIDENT, payload)


def _next_attempt(point_dir: Path) -> Path:
    """A fresh, empty ``attempt-NN`` one past every attempt of the point: never reused."""

    point_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    numbers = [
        int(match.group(1))
        for entry in point_dir.iterdir()
        if (match := ATTEMPT.fullmatch(entry.name)) is not None
    ]
    attempt = point_dir / f"attempt-{max(numbers, default=0) + 1:02d}"
    attempt.mkdir(mode=0o700)
    return attempt


@contextlib.contextmanager
def finals(journal_path: Path) -> Iterator[None]:
    """``activation.finals_lock``; an ``ActivationError`` -- the lock taken, or an activation that
    no longer holds -- is a :class:`SealedRefused`."""

    try:
        with activation.finals_lock(journal_path):
            yield
    except activation.ActivationError as error:
        raise SealedRefused(str(error)) from None


@contextlib.contextmanager
def _batch_lock(out_root: Path) -> Iterator[None]:
    out_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (out_root / PRIVATE).mkdir(mode=0o700, exist_ok=True)
    os.chmod(out_root / PRIVATE, 0o700)
    fd = os.open(out_root / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SealedRefused(f"another sealed batch holds {out_root / LOCK}") from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _private_tmp(directory: Path) -> Iterator[Path]:
    """Every temporary directory made inside the block lands in ``directory`` (the organizer's,
    0700), so what a killed batch left is exactly what the next one sweeps."""

    with contextlib.suppress(FileExistsError):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SealedRefused(f"{directory} must be the organizer's own directory, mode 0700")
    previous = tempfile.tempdir
    tempfile.tempdir = str(directory)
    try:
        yield directory
    finally:
        tempfile.tempdir = previous


def _sweep(private: Path, scratch: Path) -> list[str]:
    removed = []
    for entry in sorted(scratch.iterdir()):
        _remove(entry)
        removed.append(f"{TMP}/{entry.name}")
    if private.is_dir():
        for point in sorted(private.iterdir()):
            if point.is_dir() and not point.is_symlink():
                for entry in sorted(point.iterdir()):
                    if STAGING.fullmatch(entry.name):
                        _remove(entry)
                        removed.append(f"{point.name}/{entry.name}")
    return removed


def _link_once(data: bytes, target: Path) -> None:
    """Write ``data`` to a temporary name beside ``target``, flush it, and hard-link it into
    place: the release appears whole or not at all, and never over another."""

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o444)
        os.link(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    _fsync_dir(target.parent)


def _remove(path: Path) -> None:
    def writable_retry(function: Callable[..., object], name: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        for target in (os.path.dirname(name), name):
            with contextlib.suppress(OSError):
                os.chmod(target, stat.S_IRWXU)
        function(name)

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onexc=writable_retry)
    else:
        path.unlink(missing_ok=True)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _json_bytes(value: object, *, indent: bool = False) -> bytes:
    text = json.dumps(
        strict_json(value), allow_nan=False, sort_keys=True, indent=2 if indent else None
    )
    return (text + "\n").encode("utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        Path(path).unlink()


def clip(text: object, limit: int = evaluate.MAX_DETAIL_CHARS) -> str:
    """``text`` as a journal detail: at most ``limit`` characters, the cut said."""

    value = str(text)
    return value if len(value) <= limit else value[: limit - 20] + " ... [clipped]"


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "BTC_BENCHMARK",
    "INTEGRITY_MODE",
    "PRIVATE",
    "REFERENCE_POINT",
    "RELEASE",
    "RELEASE_PUBLISHED",
    "STAGE",
    "TABLE_COLUMNS",
    "Batch",
    "BatchFaulted",
    "PointState",
    "SealedError",
    "SealedRefused",
    "batch_points",
    "batch_salt",
    "check_candidate",
    "check_evaluator",
    "clip",
    "decision_table",
    "finals",
    "live_evaluator",
    "open_batch",
    "organizer_cpus",
    "organizer_key",
    "parse_cpus",
    "point_states",
    "read_release",
    "reference_rows",
    "release",
    "release_body",
    "released",
    "run_sealed_batch",
    "sealed_order",
    "table_packet",
]
