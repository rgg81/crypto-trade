"""The launch: the one ``launch`` record that opens the official paper record (spec §10; gap G1,
which closes checkpoint C5). Organizer-only, finals code (A2 binds the ``desk`` package).

Two records, both journaled by ``scripts/top40v8_paper_deploy.py``:

- **``desk_deployed``**, one per desk the deploy writes (:func:`journal_deployed`): the desk's
  name, its directory, its construction, members and weights, its bundle digest, its launch Monday
  and base generation, and ``desk_json_sha256`` -- the sha256 of its ``desk.json``, the deployment's
  identity that the monitor keys its cursor by (``paper_monitor.desk_identity``, Task 36). It is
  idempotent: a desk whose ``desk.json`` the journal already names is never journaled again.
  Deploying the same desk again is refused (its directory is occupied) and journals nothing new; a
  deploy that crashed between the desk's commit and its record is completed by ``verify --desk
  ... --journal ...``, which journals the deployment the journal lacks, once.
- **``launch``**, once (R-ONCE-ONLY-EVENTS: the journal refuses a second), written by
  :func:`launch` only when **all** of these hold, else nothing is written
  (:class:`LaunchRefused`, exit 3):

  1. A1 and A2 are active (``activation.check_active`` A1+A2: the signed records, their files and
     fingerprints, A1's amendments, A2 binding the chain head);
  2. the user chose the desks (C4: the latest ``user_decision`` carrying ``desks``) and the
     catch-up that followed is complete (``catchup.complete_verdicts``: one verdict per desk of
     one attempt, the ensemble included), with a verdict for every chosen desk naming exactly the
     team chosen for it;
  3. the user's **latest** action is the go to launch (C5: ``{"action": "launch", "launch":
     "YYYY-MM-DD"}``, the user's words verbatim -- ``top40v8_decide.py record --quote-file``,
     R-QUOTE-VERBATIM), given after the C4 selection and the catch-up verdicts it answers, for the
     verdicts' launch Monday (a later hold, say, withdraws it);
  4. every desk of the selection and of the catch-up -- each ``desk-N`` and the ensemble -- has a
     ``desk_deployed`` record after the selection, for that Monday, with the members its verdict
     names, and its ``desk.json`` still hashes to the journaled identity (a desk deployed again
     since is another deployment: deploy it with its record first); and every member's
     ``strategy.py`` still hashes to its team's frozen candidate (R-DESK-IS-FROZEN, Task 38:
     ``catchup.frozen_candidates``, the freeze record and the catch-up agreeing).

  The ``launch`` payload lists the desks and their digests (bundle, ``desk.json``, the
  ``desk_deployed`` record), the launch Monday and the records it rests on (C4, C5, A1, A2).

  And the user's word (ruling R-POINT-OF-NO-RETURN-ENFORCED, Task 38): a cancel of the tournament,
  a hold still in force (one given before the go and never lifted by a resume) or a later word
  that withdrew the go refuses the launch -- ``user_word.finals_problem``, the one reading the
  status advises on.

Task 36's watchdog (NEVER-STARTED until this record exists) and ``top40v8_rearm_check.sh
--install`` (refused before it) read the record through ``paper_monitor.launch_records``.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from crypto_trade.tournament.v8 import activation, catchup, journal, user_word
from crypto_trade.tournament.v8.desk import records
from crypto_trade.tournament.v8.desk.manifest import DeskRefusalError, lane_key, strategy_path
from crypto_trade.tournament.v8.desk.paper import Desk

DESK_DEPLOYED = "desk_deployed"
LAUNCH = "launch"
LAUNCH_ACTION = "launch"  # decide.LAUNCH: checkpoint C5's action
DESKS = "desks"  # decide.DESKS: checkpoint C4's decision


class LaunchRefused(DeskRefusalError):  # noqa: N818 - named for what it reports
    """The launch record is not written: a precondition does not hold (exit 3)."""


def desk_json_sha256(desk_root: Path) -> str:
    """A deployment's identity: the sha256 of its ``desk.json``, as the monitor keys it
    (``paper_monitor.desk_identity``)."""

    return hashlib.sha256((Path(desk_root) / records.DESK_FILE).read_bytes()).hexdigest()


def deployed_payload(desk: Desk) -> dict[str, Any]:
    """The ``desk_deployed`` payload of an opened desk (``paper.open_desk``)."""

    return {
        "desk": desk.spec.name,
        "path": os.path.abspath(desk.root),
        "construction": desk.spec.construction,
        "members": list(desk.spec.members),
        "weights": list(desk.spec.weights),
        "bundle_digest": desk.spec.bundle_digest,
        "desk_json_sha256": desk_json_sha256(desk.root),
        "launch": desk.launch.date().isoformat(),
        "base": desk.base,
    }


def journal_deployed(journal_path: Path, desk: Desk) -> journal.Record | None:
    """Journal ``desk_deployed`` for ``desk`` unless the journal already names its ``desk.json``
    (idempotent); the record, or ``None`` when nothing new was journaled."""

    payload = deployed_payload(desk)
    for record in journal.read(journal_path):
        if (
            record.event_type == DESK_DEPLOYED
            and record.payload.get("desk_json_sha256") == payload["desk_json_sha256"]
        ):
            return None
    return journal.append(journal_path, DESK_DEPLOYED, payload)


def _decision(record: journal.Record) -> Mapping[str, Any] | None:
    if record.event_type != journal.USER_DECISION:
        return None
    decision = record.payload.get("decision")
    return decision if isinstance(decision, Mapping) else None


def launch_payload(
    records_: Sequence[journal.Record], *, a1_sha256: str, a2_sha256: str
) -> dict[str, Any]:
    """The ``launch`` payload, or :class:`LaunchRefused` naming the first condition that fails
    (conditions 2-4 of the module docstring; :func:`launch` checks the activations first)."""

    if any(record.event_type == LAUNCH for record in records_):
        raise LaunchRefused("the journal already holds the launch record: the launch happens once")
    chosen = [
        (index, record)
        for index, record in enumerate(records_)
        if isinstance((_decision(record) or {}).get(DESKS), Mapping)
    ]
    if not chosen:
        raise LaunchRefused("the user has not chosen the desks (C4): no user_decision with desks")
    c4_index, c4 = chosen[-1]
    selection = {str(k): str(v) for k, v in dict(_decision(c4)[DESKS]).items()}  # type: ignore[index]
    verdicts = catchup.complete_verdicts(records_[c4_index + 1 :])
    if not verdicts:
        raise LaunchRefused(
            "the catch-up after the user's desk selection (C4) is not complete: no attempt has a "
            "verdict for every desk it names"
        )
    days = {str(payload.get("launch") or "")[:10] for payload in verdicts.values()}
    if len(days) != 1 or not next(iter(days)):
        raise LaunchRefused(f"the catch-up verdicts name no single launch Monday: {sorted(days)}")
    (day,) = days
    unverdicted = sorted(set(selection) - set(verdicts))
    if unverdicted:
        raise LaunchRefused(
            f"the selected desks {unverdicted} have no verdict in the complete catch-up: every "
            "chosen desk is caught up (its bridge and its vetoes) before it launches"
        )
    for name, team in sorted(selection.items()):
        named = [
            lane_key(str(member.get("team")))
            for member in verdicts[name].get("members") or []
            if isinstance(member, Mapping)
        ]
        if named != [lane_key(team)]:
            raise LaunchRefused(
                f"desk {name}'s catch-up verdict names {named}, but the user chose {team} for it"
            )
    last_verdict = max(
        index
        for index, record in enumerate(records_)
        if record.event_type == catchup.CATCHUP_VERDICT
    )
    actions = [
        (index, record)
        for index, record in enumerate(records_)
        if "action" in (_decision(record) or {})
    ]
    if not actions or (_decision(actions[-1][1]) or {}).get("action") != LAUNCH_ACTION:
        latest = "none" if not actions else repr((_decision(actions[-1][1]) or {}).get("action"))
        raise LaunchRefused(
            "the user's latest action is not the go to launch (C5): journal their reply verbatim "
            "with top40v8_decide.py record --quote-file ... --decision "
            f'\'{{"action": "launch", "launch": "{day}"}}\' (latest action: {latest})'
        )
    c5_index, c5 = actions[-1]
    if c5_index < max(c4_index, last_verdict):
        raise LaunchRefused(
            "the go to launch (C5) was given before the desk selection or the catch-up verdicts "
            "it would answer: ask the user again"
        )
    if (_decision(c5) or {}).get(LAUNCH_ACTION) != day:
        raise LaunchRefused(
            f"the go to launch names {(_decision(c5) or {}).get(LAUNCH_ACTION)!r}, but the "
            f"catch-up is for the launch Monday {day}"
        )
    deployed: dict[str, journal.Record] = {}
    for record in records_[c4_index + 1 :]:
        if record.event_type == DESK_DEPLOYED:
            deployed[str(record.payload.get("desk"))] = record  # the latest deployment wins
    desks = []
    for name in sorted(verdicts):  # the selection's desks among them
        record = deployed.get(name)
        if record is None:
            raise LaunchRefused(
                f"desk {name} has no desk_deployed record after the desk selection: deploy it "
                "(top40v8_paper_deploy.py deploy --journal ...) first"
            )
        payload = record.payload
        path = Path(str(payload.get("path")))
        try:
            now = desk_json_sha256(path)
        except OSError:
            now = None
        if now != payload.get("desk_json_sha256"):
            raise LaunchRefused(
                f"desk {name}'s desk.json at {path} is not the deployment its desk_deployed "
                "record names (gone, or deployed again since): journal its deployment first"
            )
        if payload.get("launch") != day:
            raise LaunchRefused(f"desk {name} was deployed for {payload.get('launch')}, not {day}")
        lanes = {  # every desk has a verdict: the selection's are checked above
            lane_key(str(member.get("team")))
            for member in verdicts[name].get("members") or []
            if isinstance(member, Mapping)
        }
        if lanes != set(map(str, payload.get("members") or ())):
            raise LaunchRefused(
                f"desk {name} deploys {sorted(payload.get('members') or ())}, but its "
                f"catch-up verdict names {sorted(lanes)}"
            )
        _check_frozen_members(records_, name, verdicts[name], path)
        desks.append(
            {
                "desk": name,
                "path": str(path),
                "construction": payload.get("construction"),
                "members": list(payload.get("members") or ()),
                "bundle_digest": payload.get("bundle_digest"),
                "desk_json_sha256": payload.get("desk_json_sha256"),
                "desk_deployed_sha256": record.record_sha256,
            }
        )
    return {
        "launch": day,
        "desks": desks,
        "selection": {"sequence": c4.sequence, "record_sha256": c4.record_sha256},
        "decision": {"sequence": c5.sequence, "record_sha256": c5.record_sha256},
        "a1_sha256": a1_sha256,
        "a2_sha256": a2_sha256,
    }


def _check_frozen_members(
    records_: Sequence[journal.Record], name: str, verdict: Mapping[str, Any], path: Path
) -> None:
    """Ruling R-DESK-IS-FROZEN (Task 38): every member of the deployed desk at ``path`` still runs
    its team's frozen candidate -- its ``strategy.py`` hashes to the candidate sha the freeze
    record and the catch-up bind (``catchup.frozen_candidates``) -- so a file swapped after the
    deploy is refused before the once-only launch record, never found at the first decision."""

    try:
        frozen = catchup.frozen_candidates(records_, verdict)
    except catchup.CatchupRefused as error:
        raise LaunchRefused(f"desk {name}: {error}") from None
    for team, expected in sorted(frozen.items()):
        source = strategy_path(path, lane_key(team))
        try:
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
        except OSError as error:
            raise LaunchRefused(f"desk {name}: {source} cannot be read: {error}") from None
        if digest != expected:
            raise LaunchRefused(
                f"desk {name}: {source} (sha256 {digest[:12]}) is not {team}'s frozen candidate "
                f"({expected[:12]}): the desk no longer runs what was frozen"
            )


def launch(journal_path: Path, *, key: bytes | None = None) -> journal.Record:
    """Journal the one ``launch`` record (see the module docstring), under the finals lock;
    :class:`LaunchRefused` (or the activation's ``ActivationError``) when a condition fails, and
    nothing is written. ``key`` signs nothing: it checks the activations (on the tournament and
    rehearsal journals their fixed key, ``activation.resolve_key``)."""

    journal_path = Path(journal_path)
    with activation.finals_lock(journal_path):
        records_ = journal.read(journal_path)
        if any(record.event_type == LAUNCH for record in records_):
            raise LaunchRefused(
                "the journal already holds the launch record: the launch happens once"
            )
        try:
            activation.check_active(journal_path, key, ("A1", "A2"), records=records_)
        except activation.ActivationError as error:
            raise LaunchRefused(f"A1 and A2 must be active to launch: {error}") from None
        a1 = activation.journaled(records_, "A1")[0]
        a2 = activation.journaled(records_, "A2")[0]
        payload = launch_payload(
            records_, a1_sha256=str(a1["record_sha256"]), a2_sha256=str(a2["record_sha256"])
        )
        # R-POINT-OF-NO-RETURN-ENFORCED: the go being the latest action is not enough -- a hold
        # given before it and never lifted by a resume, or a cancel of the tournament, stands
        word = user_word.finals_problem(records_, "launch-record")
        if word is not None:
            raise LaunchRefused(f"the user's word stops the launch: {word}")
        return journal.append(journal_path, LAUNCH, payload)


__all__ = [
    "DESK_DEPLOYED",
    "DESKS",
    "LAUNCH",
    "LAUNCH_ACTION",
    "LaunchRefused",
    "deployed_payload",
    "desk_json_sha256",
    "journal_deployed",
    "launch",
    "launch_payload",
]
