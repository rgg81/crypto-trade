"""The field freeze: the write-once record that binds the finalists before any sealed read (spec
§9-§10; plan Task 32). Organizer-only: never in a team's kit (``kit_build.EXCLUDED``).

The freeze is the door to the holdout. ``snapshot.build_sealed_partition`` and every official
sealed run open only against a freeze record that verifies under the organizer's key, so this
module is where the field becomes final: after it, the finalists, their code and everything they
were ranked on are fixed, and the holdout partition is built against it (spec §5.8).

**What it binds** (``freeze_record.FreezeRecord``, signed, 0444, written once):

- every finalist, as a JSON object: the candidate (``candidate_sha``) and the copy the sealed
  batch will run (``candidate_dir``, whose ``strategy.py`` must hash to it: ``source_sha256``),
  its IS book stream (``stream_sha``, ``books_sha``), the scorecard and artifacts it was ranked on
  (``scorecard_sha256``, ``is_out_dir``), the critic review of that candidate (``critic_sha256``:
  the journal record of the latest ``critic_reviewed``), and the evaluator and pipeline
  fingerprints in force (R-EVALUATOR-FINGERPRINT, R-PIPELINE-FINGERPRINT) -- the record's own
  fields are Task 12's, so the fingerprints travel in each finalist's object;
- the policy, the A1 and A2 records (their sha256 as journaled), the generation and IS mount A1
  bound (their ids are their manifests' sha256), the salt's sha256 -- never the salt -- and the
  journal head before the freeze.

**What it refuses** -- each before anything is written, all under ``activation.finals_lock``:

- an empty finalist list (a quorum below ``POLICY.scoring.finalists`` is accepted: the walk's
  quorum is however many teams are eligible, pre-registered);
- finalists that are not exactly the latest final ``is_ranked`` walk (teams, order, candidates),
  a ranking made by other decision-pipeline code than is on disk now ("rank again"), a ranking
  whose state has moved since it was made -- re-checked under the finals lock
  (``rank.check_ranked``: a critic ruling, an evaluation, an unscored team; Task 38, adversarial
  review O5) -- and finalists evaluated by more than one evaluator;
- a freeze unless A1 and A2 still hold (``activation.check_active``, ruling R-ACTIVE-CHECK: one
  of each, signed, journaled, re-hashed, A2 naming A1 and the head of its amendment chain), with
  another policy than A1's, or with a generation or mount other than A1's -- A1 read with its
  amendments (R-A1-AMENDMENT), the latest bindings winning: a policy fix amended before A2, with
  the data rebuilt under it, freezes under the new policy and the rebuilt generation;
- a freeze the user has not approved: the journal must hold a ``user_decision`` after that
  ranking whose decision is ``{"action": "freeze"}`` (checkpoint C3, Task 33);
- a candidate copy that does not hash to its candidate, a finalist with no critic review;
- a salt shorter than ``MIN_SALT_BYTES``, or one the journal already holds -- a round's published
  ``salt_hex`` or a priority salt's commitment (``round_opened``, ``collision_resolved``);
- a second freeze, and a freeze after a sealed read. A record a killed freeze wrote and never
  journaled is no freeze: the next one names it in an ``incident``, removes it and freezes again.

**The freeze salt** (:func:`ensure_salt`) is fresh: ``SALT_BYTES`` from ``secrets``, minted once
per journal, stored organizer-private (``private/freeze-salt/``, 0600, written once and atomically)
and revealed only by the release. It draws the secret start ``S`` and the twin shift ``k``
(``official.secret_start``, ``twin_shift_weeks``) and orders the sealed batch.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from crypto_trade.tournament.v8 import activation, critic, evaluate, journal, probes, rank
from crypto_trade.tournament.v8.freeze_record import (
    FreezeRecord,
    FreezeRecordError,
    verify_freeze_record,
    write_freeze_record,
)
from crypto_trade.tournament.v8.official import OfficialResult
from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.windows import Stage

FIELD_FROZEN = "field_frozen"
SALT_BYTES = 32
MIN_SALT_BYTES = 16
SALT_SCHEMA = "top40-v8-freeze-salt-v1"
SALT_DIR = probes.PRIVATE_DIR / "freeze-salt"
RECORD = probes.PRIVATE_DIR / "freeze" / "freeze-record.json"
FREEZE_ACTION = "freeze"
STRATEGY = "strategy.py"
_HEX = re.compile(r"(?:[0-9a-f]{2})+")
_SALT_EVENTS = ("round_opened", "collision_resolved")

journal_module = journal  # the module, under a name ``freeze_field``'s ``journal=`` cannot shadow


class FreezeError(RuntimeError):
    """A freeze the rules refuse; nothing was written or journaled."""


# --------------------------------------------------------------------------------------------------
# the freeze salt


def salt_path(journal_path: Path, salt_dir: Path | None = None) -> Path:
    """Where the freeze salt of ``journal_path`` is kept: one organizer-private file per journal
    (named for its real path), under ``SALT_DIR``. The tournament journal's salt lives only
    there: another ``salt_dir`` with it is refused."""

    if salt_dir is not None and evaluate.is_tournament_journal(Path(journal_path)):
        raise FreezeError("the tournament's freeze salt lives in the fixed private store")
    identity = hashlib.sha256(os.path.realpath(journal_path).encode("utf-8")).hexdigest()[:16]
    return Path(SALT_DIR if salt_dir is None else salt_dir) / f"{identity}.json"


def ensure_salt(journal_path: Path, *, salt_dir: Path | None = None) -> str:
    """The freeze salt (hex): minted once (``SALT_BYTES`` from ``secrets``) and stored before it
    is used; every later call -- a freeze that died before ``field_frozen`` -- reads it back."""

    path = salt_path(journal_path, salt_dir)
    raw = _read_private(path)
    if raw is None:
        salt = secrets.token_hex(SALT_BYTES)
        body = {
            "schema": SALT_SCHEMA,
            "journal": os.path.realpath(journal_path),
            "salt": salt,
            "salt_sha256": hashlib.sha256(bytes.fromhex(salt)).hexdigest(),
            "created_utc": _utc_now(),
        }
        _create_private(path, json.dumps(body, sort_keys=True).encode("utf-8"))
        raw = _read_private(path)  # whichever write won
        if raw is None:
            raise FreezeError(f"{path} vanished as it was written")
    return _stored_salt(raw, path)


def load_salt(journal_path: Path, *, salt_dir: Path | None = None) -> bytes:
    """The stored freeze salt as bytes; ``FreezeError`` when there is none or it is not one."""

    path = salt_path(journal_path, salt_dir)
    raw = _read_private(path)
    if raw is None:
        raise FreezeError(f"no freeze salt at {path}: the field was never frozen on this journal")
    return bytes.fromhex(_stored_salt(raw, path))


def salt_problems(salt_hex: str, records: Sequence[journal.Record]) -> list[str]:
    """Why ``salt_hex`` may not be the freeze salt: too short, not lowercase hex, or a value the
    journal already holds (a round's ``salt_hex``, a priority salt or its commitment)."""

    if not isinstance(salt_hex, str) or not _HEX.fullmatch(salt_hex):
        return ["the freeze salt is lowercase hex, whole bytes"]
    if len(salt_hex) < 2 * MIN_SALT_BYTES:
        return [f"the freeze salt holds at least {MIN_SALT_BYTES} bytes"]
    known = {salt_hex, hashlib.sha256(bytes.fromhex(salt_hex)).hexdigest()}
    reused = sorted(
        {
            record.event_type
            for record in records
            if record.event_type in _SALT_EVENTS and known & set(_strings(record.payload))
        }
    )
    if reused:
        return [f"the freeze salt is not fresh: {', '.join(reused)} already holds it"]
    return []


# --------------------------------------------------------------------------------------------------
# the journal's view


def final_ranking(records: Sequence[journal.Record]) -> tuple[int, Mapping[str, object]] | None:
    """The latest ``is_ranked`` record of a final round, with its index."""

    found = None
    for index, record in enumerate(records):
        if record.event_type == rank.IS_RANKED and record.payload.get("final") is True:
            found = (index, record.payload)
    return found


def critic_digest(records: Sequence[journal.Record], team: str, candidate: str) -> str | None:
    """The record sha256 of the latest ``critic_reviewed`` of ``team``'s ``candidate``."""

    found = None
    for record in records:
        payload = record.payload
        if (
            record.event_type == critic.CRITIC_REVIEWED
            and payload.get("team") == team
            and payload.get("candidate_sha") == candidate
        ):
            found = record.record_sha256
    return found


def frozen(records: Sequence[journal.Record]) -> Mapping[str, object] | None:
    """The ``field_frozen`` payload, or ``None``."""

    found = [r.payload for r in records if r.event_type == FIELD_FROZEN]
    if len(found) > 1:
        raise FreezeError("the journal records more than one field freeze")
    return found[0] if found else None


# --------------------------------------------------------------------------------------------------
# the freeze


def freeze_field(
    finalists: Sequence[Score],
    results: Mapping[str, OfficialResult],
    *,
    journal: Path,
    out: Path,
    key: bytes,
    generation_id: str,
    mount_id: str,
    salt_hex: str,
    candidates: Mapping[str, Path],
    policy: Policy = POLICY,
) -> Path:
    """Freeze the field (see the module docstring); return the record's path.

    ``finalists`` are the final ranking's walk (``rank.check_ranked``'s), ``results`` their
    official IS results by team, ``candidates`` the organizer's copy of each candidate (a
    directory holding its ``strategy.py``), ``generation_id`` and ``mount_id`` the ids A1 bound,
    ``salt_hex`` the fresh freeze salt (:func:`ensure_salt`), ``key`` the organizer's key."""

    finalists = list(finalists)
    if not finalists:
        raise FreezeError("a freeze needs at least one finalist: the walk chose none")
    target = policy.scoring.finalists
    if len(finalists) > target:
        raise FreezeError(f"{len(finalists)} finalists, more than the policy's {target}")
    teams = [item.team for item in finalists]
    if len(set(teams)) != len(teams):
        raise FreezeError(f"a team is named twice among the finalists: {teams}")
    journal_path, out = Path(journal), Path(os.path.abspath(out))  # journaled by absolute path
    try:
        with activation.finals_lock(journal_path):
            records = journal_module.read(journal_path)
            if frozen(records) is not None:
                raise FreezeError("the field is frozen already: the freeze record is written once")
            if any(r.event_type == journal_module.SEALED_OBSERVED for r in records):
                raise FreezeError("a sealed read already happened: the field can no longer freeze")
            # the journal's own key (on the tournament journal its fixed file, never another's)
            key = activation.resolve_key(journal_path, key)
            # R-ACTIVE-CHECK: A1 and A2 still hold, as signed, journaled and re-hashed -- A1 read
            # with its amendments (R-A1-AMENDMENT): every A1 binding below is the chain's, the
            # latest winning, never the original activated_a1 payload's
            held = activation.check_active(
                journal_path, key, ("A1", "A2"), records=records, policy=policy
            )
            _clear_leftover(out, journal_path, key)
            a1, a2 = _activations(records)
            bound = dict(held["A1"]["bindings"])
            if held["A1"].get("policy_sha256") != policy_sha256(policy):
                raise FreezeError(
                    "the policy in force is not the one A1 bound (A1 read with its amendments)"
                )
            if (generation_id, mount_id) != (bound.get("generation_id"), bound.get("mount_id")):
                raise FreezeError(
                    f"the freeze binds generation {str(generation_id)[:12]} and mount "
                    f"{str(mount_id)[:12]}, but A1 bound {str(bound.get('generation_id'))[:12]} "
                    f"and {str(bound.get('mount_id'))[:12]} (A1 read with its amendments)"
                )
            chain = list(held["A1"].get("amendments") or ())
            ranking, evaluated = _ranking(records, finalists, results, mount_id)
            # R-RANK-STATE under the finals lock (Task 38, adversarial review O5): the final
            # ranking is still the state the round is in -- a critic ruling, an evaluation or an
            # unscored team since then means it is ranked again first
            try:
                rank.check_ranked(
                    journal_path,
                    evaluate.current_results(journal_path, str(ranking["round_id"]), final=True),
                )
            except (rank.RankError, evaluate.EvaluationRefused) as error:
                raise FreezeError(f"the final ranking no longer holds: {error}") from None
            problems = salt_problems(salt_hex, records)
            if problems:
                raise FreezeError("; ".join(problems))
            entries = [
                _entry(
                    item,
                    results[item.team],
                    evaluated[item.team],
                    records,
                    candidates,
                    pipeline=str(ranking["pipeline"]),
                )
                for item in finalists
            ]
            record = FreezeRecord(
                edition=policy.edition,
                created_at=_utc_now(),
                finalists=tuple(entries),
                policy_sha256=policy_sha256(policy),
                a1_sha256=str(a1["record_sha256"]),
                a2_sha256=str(a2["record_sha256"]),
                generation_id=generation_id,
                mount_id=mount_id,
                salt_sha256=hashlib.sha256(bytes.fromhex(salt_hex)).hexdigest(),
                journal_head=records[-1].record_sha256 if records else journal_module.GENESIS,
            )
            write_freeze_record(record, out, key)
            payload = {
                "record": str(out),
                "record_sha256": _sha256_file(out),
                "round_id": ranking["round_id"],
                "finalists": teams,
                "quorum": len(teams),
                "finalist_target": target,
                "a1_sha256": record.a1_sha256,
                # R-A1-AMENDMENT: the head of A1's amendment chain (A1's own record without one)
                "a1_chain_head": chain[-1] if chain else record.a1_sha256,
                "a2_sha256": record.a2_sha256,
                "generation_id": generation_id,
                "mount_id": mount_id,
                "policy_sha256": record.policy_sha256,
                "salt_sha256": record.salt_sha256,
                "journal_head": record.journal_head,
                "evaluator": dict(ranking["evaluator"]),
                "pipeline_fingerprint": ranking["pipeline"],
            }
            try:
                journal_module.append(journal_path, FIELD_FROZEN, payload)
            except BaseException:
                _unlink(out)  # a freeze the journal never saw opens nothing
                raise
    except activation.ActivationError as error:  # the finals lock is held by another step
        raise FreezeError(str(error)) from None
    return out


def _activations(
    records: Sequence[journal.Record],
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    a1, a2 = activation.journaled(records, "A1"), activation.journaled(records, "A2")
    if len(a1) != 1 or len(a2) != 1:
        raise FreezeError(
            f"the freeze needs A1 and A2 (one each); the journal holds {len(a1)} A1 and "
            f"{len(a2)} A2"
        )
    return a1[0], a2[0]


def _clear_leftover(out: Path, journal_path: Path, key: bytes) -> None:
    """``out`` may only be a record a killed freeze wrote and never journaled (the journal holds
    no ``field_frozen`` yet): one that verifies under ``key`` is named in an ``incident`` and
    removed -- it froze nothing. Anything else at ``out`` is refused, never removed."""

    if not (out.exists() or out.is_symlink()):
        return
    try:
        verify_freeze_record(out, key) if not out.is_symlink() else None
        leftover = not out.is_symlink()
    except FreezeRecordError:
        leftover = False
    if not leftover:
        raise FreezeError(f"{out} exists: a freeze record is written once")
    journal_module.append(
        journal_path,
        journal_module.INCIDENT,
        {
            "kind": "unjournaled_freeze_record",
            "record": str(out),
            "record_sha256": _sha256_file(out),
            "detail": "a killed freeze wrote it and never journaled it: removed, frozen again",
        },
    )
    _unlink(out)


def _ranking(
    records: Sequence[journal.Record],
    finalists: Sequence[Score],
    results: Mapping[str, OfficialResult],
    mount_id: str,
) -> tuple[dict[str, object], dict[str, Mapping[str, object]]]:
    """The final ranking the finalists must be, checked; and each finalist's journaled
    ``official_evaluated`` payload."""

    found = final_ranking(records)
    if found is None:
        raise FreezeError("no final is_ranked in the journal: rank the final round first")
    index, ranking = found
    round_id = str(ranking.get("round_id"))
    teams = [item.team for item in finalists]
    if list(ranking.get("finalists") or ()) != teams:  # type: ignore[call-overload]
        raise FreezeError(
            f"the finalists {teams} are not the walk of round {round_id}'s final ranking "
            f"{ranking.get('finalists')}"
        )
    if ranking.get("store_id") != mount_id:
        raise FreezeError(f"round {round_id} was ranked on another IS mount than A1's")
    # the user's latest word since the ranking stands: a later decision with another action (a
    # hold, say) revokes an earlier go-ahead
    actions = [
        (r.payload.get("decision") or {}).get("action")
        for r in records[index + 1 :]
        if r.event_type == journal_module.USER_DECISION
        and (r.payload.get("decision") or {}).get("action") is not None
    ]
    if not actions or actions[-1] != FREEZE_ACTION:
        raise FreezeError(
            f"the user has not approved the freeze (C3): the latest user_decision with an action "
            f"after round {round_id}'s final ranking is not '{FREEZE_ACTION}'"
        )
    recorded = ((ranking.get("state") or {}).get("pipeline") or {}).get("fingerprint")
    try:
        now = rank.pipeline()["fingerprint"]
    except rank.RankError as error:
        raise FreezeError(str(error)) from None
    if recorded != now:
        raise FreezeError("ranking code changed: rank again (the pipeline is not the ranking's)")
    evaluations = dict(ranking.get("evaluations") or {})  # type: ignore[call-overload]
    latest: dict[str, Mapping[str, object]] = {}
    for record in records:
        payload = record.payload
        if record.event_type == evaluate.OFFICIAL_EVALUATED and payload.get("round_id") == round_id:
            latest[str(payload.get("team"))] = payload
    prints = set()
    for item in finalists:
        result = results.get(item.team)
        chosen = (evaluations.get(item.team) or {}).get("candidate_sha")
        payload = latest.get(item.team)
        if result is None or payload is None:
            raise FreezeError(f"{item.team} has no official IS result to freeze")
        if result.stage is not Stage.IS:
            raise FreezeError(f"{item.team}'s result is not an IS result")
        if not item.candidate_sha == result.candidate_sha == chosen == payload["candidate_sha"]:
            raise FreezeError(f"{item.team}'s candidate is not the one round {round_id} ranked")
        if payload.get("scorecard_sha256") != (evaluations.get(item.team) or {}).get(
            "scorecard_sha256"
        ):
            raise FreezeError(f"{item.team} was evaluated again after the ranking: rank again")
        if result.stream_sha != payload.get("stream_sha"):
            raise FreezeError(f"{item.team}'s result is not the evaluation the journal recorded")
        prints.add(str((payload.get("evaluator") or {}).get("fingerprint")))
        latest[item.team] = payload
    if len(prints) != 1 or prints != {str(ranking.get("fingerprint"))}:
        raise FreezeError(
            f"the finalists were evaluated by {len(prints)} evaluators, or not by the ranking's: "
            "after an engine or kit change every team is evaluated again"
        )
    evaluator = dict(latest[teams[0]].get("evaluator") or {})
    return (
        {"round_id": round_id, "evaluator": evaluator, "pipeline": recorded},
        {team: latest[team] for team in teams},
    )


def _entry(
    item: Score,
    result: OfficialResult,
    payload: Mapping[str, object],
    records: Sequence[journal.Record],
    candidates: Mapping[str, Path],
    *,
    pipeline: str,
) -> dict[str, object]:
    directory = candidates.get(item.team)
    if directory is None:
        raise FreezeError(f"no candidate copy given for {item.team}")
    source = Path(directory) / STRATEGY
    try:
        digest = _sha256_file(source)
    except OSError as error:
        raise FreezeError(f"{item.team}'s candidate {source} cannot be read: {error}") from None
    if digest != item.candidate_sha:
        raise FreezeError(f"{item.team}'s candidate copy {source} does not hash to its candidate")
    reviewed = critic_digest(records, item.team, item.candidate_sha)
    if reviewed is None:
        raise FreezeError(f"{item.team}'s candidate has no critic review (critic_reviewed)")
    card = Path(result.artifacts["scorecard.json"])
    books = json.loads(card.read_text(encoding="utf-8")).get("books_sha")
    return {
        "team": item.team,
        "candidate_sha": item.candidate_sha,
        "candidate_dir": str(Path(directory)),
        "source_sha256": digest,
        "stream_sha": result.stream_sha,
        "books_sha": books,
        "scorecard_sha256": payload["scorecard_sha256"],
        "is_out_dir": str(payload["out_dir"]),
        "critic_sha256": reviewed,
        "evaluator_fingerprint": (payload.get("evaluator") or {}).get("fingerprint"),
        "pipeline_fingerprint": pipeline,
    }


# --------------------------------------------------------------------------------------------------
# helpers


def _strings(value: object) -> list[str]:
    """Every string anywhere in a JSON value (keys excluded), lowercased."""

    found: list[str] = []
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            found.append(item.lower())
        elif isinstance(item, Mapping):
            pending.extend(item.values())
        elif isinstance(item, list | tuple):
            pending.extend(item)
    return found


def _read_private(path: Path, limit: int = 1 << 16) -> bytes | None:
    """An organizer-private file, ``None`` when absent; refused unless a regular file of this user,
    0600 or tighter, not reached through a link."""

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise FreezeError(f"{path} cannot be read: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise FreezeError(f"{path} is not organizer-private (a regular file of ours, 0600)")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise FreezeError(f"{path} is larger than {limit} bytes")
    return data


def _create_private(path: Path, data: bytes) -> bool:
    """Write ``path`` once, atomically and durably, 0600; ``False`` when it exists already."""

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)  # never replaces a salt already stored
        except FileExistsError:
            return False
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _stored_salt(raw: bytes, path: Path) -> str:
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise FreezeError(f"{path} is not JSON: {error}") from None
    salt = body.get("salt") if isinstance(body, dict) else None
    good = (
        isinstance(body, dict)
        and body.get("schema") == SALT_SCHEMA
        and isinstance(salt, str)
        and _HEX.fullmatch(salt) is not None
        and len(salt) >= 2 * MIN_SALT_BYTES
        and body.get("salt_sha256") == hashlib.sha256(bytes.fromhex(salt)).hexdigest()
    )
    if not good:
        raise FreezeError(f"{path} does not hold a freeze salt")
    return str(salt)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        Path(path).unlink()


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "FIELD_FROZEN",
    "FREEZE_ACTION",
    "MIN_SALT_BYTES",
    "RECORD",
    "SALT_BYTES",
    "SALT_DIR",
    "FreezeError",
    "critic_digest",
    "ensure_salt",
    "final_ranking",
    "freeze_field",
    "frozen",
    "load_salt",
    "salt_path",
    "salt_problems",
]
