"""What an activation binds, and whether it still holds (spec §10; plan Task 32, ruling
R-ACTIVE-CHECK). Organizer-only: never in a team's kit (``kit_build.EXCLUDED``).

The reading half of :mod:`activation`, kept apart so the round runner can check A1 without its
import closure -- and so the decision pipeline's fingerprint -- reaching the finals code A2 binds.
This module is A1 code: it is bound by A1, and changes after it only through an amendment
(R-A1-AMENDMENT, below). :mod:`activation` writes the records; this module reads them back and
re-checks them:

- :func:`default_files` -- what A1 and A2 bind by default;
- :func:`read_record` -- a record whose canonical bytes and HMAC verify under the organizer's key;
- :func:`record_problems` -- every way a record no longer describes what runs: a bound file or
  receipt changed, a default file added or removed, another policy, and for A1 the evaluator,
  pipeline or kit closure fingerprints moved or the pinned CLI re-pinned;
- :func:`context_problems` -- whether a record was made for this journal (its name and genesis
  record) and in the checkout that runs (R-ACTIVATION-BINDS-CONTEXT): a record made for the
  rehearsal's journal, or over another worktree, activates nothing here;
- :func:`check_active` -- exactly one journaled record per kind, the very file journaled, signed,
  described by its payload, made for this journal and this checkout, with no problem: what the
  round runner checks before a real round (A1) and every finals step checks before it acts (A1
  and A2);
- :func:`resolve_key` -- the one key a journal's records are signed with: on the tournament and
  rehearsal journals their own fixed key file, and never the other's (R-REHEARSAL-ACTIVATION);
- :func:`amendment_chain` and :func:`effective_record` -- A1 and its amendments, read in journal
  order (ruling R-A1-AMENDMENT, gap G6).

**R-A1-AMENDMENT** (supersedes Task 32's M13 immutability). After A1 and before the first sealed
read, a code, kit or policy fix -- an engine or kit bug found after activation (spec §7) -- is an
**amendment**, so one real bug never halts the tournament. Each one rests on the user's verbatim
approval, a ``user_decision`` ``{"action": "amend", "reason": ...}`` journaled after the previous
link of the chain (A1, or the amendment before it); then ``top40v8_activate.py amend`` writes a
signed record (the journal's key, HMAC as A1's) naming the new sha256 of every A1-bound file that
changed, the files added to and removed from the default set, the policy and the new code bindings
(evaluator, pipeline, kit closure), chained to the previous link and to its approval, and journals
``amendment {"kind": "a1_rebind", "record_sha256": ...}``. :func:`check_active` and
``evaluate.a1_code_problems`` read A1 and the chain in journal order -- every amendment's signature,
record sha256, link and preceding approval checked -- and **the latest bindings win**
(:func:`effective_record`). A2 binds the chain head (``a1_chain_head``), and an amendment after A2
is refused: A2 would have to be taken again, and it is taken once (R-ONCE-ONLY-EVENTS) -- so
"amend before A2, or not at all". The journal itself refuses any amendment after
``sealed_observed``. An amendment moves the evaluator's fingerprint, so every official evaluation
of the round runs again (R-EVALUATOR-FINGERPRINT refuses mixed fingerprints). A2's own files stay
immutable until the finals end.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from crypto_trade.tournament.v8 import evaluate, jail, journal, kit_build, probes, rank
from crypto_trade.tournament.v8 import freeze_record as freeze_record_module
from crypto_trade.tournament.v8 import round as rounds  # the rehearsal's paths: the runner's
from crypto_trade.tournament.v8.freeze_record import MINIMUM_KEY_BYTES
from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_sha256

SCHEMA = "top40-v8-activation-v1"
FILE_SCHEMA = "top40-v8-activation-file-v1"
AMENDMENT_SCHEMA = "top40-v8-amendment-v1"  # R-A1-AMENDMENT (gap G6)
A1_REBIND = "a1_rebind"  # the amendment record's kind, and its journal payload's
AMEND_ACTION = "amend"  # the user's approval of an amendment: user_decision {"action": "amend"}
AMEND_AFTER_A2 = (
    "amend before A2, or not at all: A2 binds the head of A1's amendment chain and is taken once "
    "(R-ONCE-ONLY-EVENTS), so it can never be taken again over a later amendment"
)
KINDS = ("A1", "A2")
TOURNAMENT, REHEARSAL, OTHER = "tournament", "rehearsal", "other"  # journal_kind
ACTIVATE_ACTION = "activate"  # checkpoint C1: the user's green light, journaled verbatim
RESUME_ACTION = "resume"  # lifts the user's hold; never withdraws a green light (decide.RESUME)
CANCEL_ACTION, TOURNAMENT_SCOPE = "cancel", "tournament"  # decide.CANCEL, decide.TOURNAMENT
REHEARSAL_KEY_NAME = "rehearsal-signing.key"  # beside the tournament's, never the same key
EVENT = {"A1": "activated_a1", "A2": "activated_a2"}
DEFAULT_SET, GIVEN_SET = "default", "given"
REPO_ROOT = kit_build.REPO_ROOT
SRC_ROOT = kit_build.SRC_ROOT
PACKAGE_DIR = Path("src") / "crypto_trade" / "tournament" / "v8"
PROMPTS_RELATIVE = Path("tournament") / "top40-v8" / "prompts"
SCHEMAS_RELATIVE = Path("tournament") / "top40-v8" / "schemas"
# The generated documents (docs.DOCS_RELATIVE, docs.TEAM_DOCS, docs.CHARTER_NAME; a test pins them
# equal), named without importing ``docs``.
DOCS_RELATIVE = kit_build.DEFAULT_DOCS.relative_to(kit_build.REPO_ROOT)
TEAM_DOCS = kit_build.DOC_NAMES
CHARTER_NAME = "TOURNAMENT-CHARTER-TOP40-V8.md"
# The finals code A2 binds: the holdout, catch-up and desk modules (Tasks 32, 34, 35, 36) and the
# scripts that run them. Everything else of v8 -- this module included -- is A1's.
A2_MODULES = ("activation.py", "freeze.py", "sealed.py", "holdout_table.py", "catchup.py")
A2_PACKAGES = ("desk",)
A2_SCRIPT_PREFIXES = (
    "top40v8_activate",
    "top40v8_freeze",
    "top40v8_holdout",
    "top40v8_catchup",
    "top40v8_paper",
    "top40v8_live",
    "top40v8_delist",
    "top40v8_watchdog",
    "top40v8_desk",
)
_SHA = re.compile(r"[0-9a-f]{64}")
_FILE_KEYS = frozenset({"schema", "record", "hmac_sha256"})
_EVALUATOR_KEYS = ("code_sha256", "uv_lock_sha256", "python")


class ActivationError(RuntimeError):
    """An activation the rules refuse, or a record that does not verify or no longer holds."""


Kind = Literal["A1", "A2"]


def default_files(kind: Kind, root: Path = REPO_ROOT) -> list[Path]:
    """The files ``kind`` binds by default, under the checkout ``root`` (see the module
    docstring): A2 the finals code, A1 everything else of v8 the tournament runs on."""

    root = Path(root)
    package = root / PACKAGE_DIR
    modules = sorted(path for path in package.rglob("*.py") if "__pycache__" not in path.parts)
    scripts = sorted((root / "scripts").glob("top40v8_*"))

    def finals_module(path: Path) -> bool:
        relative = path.relative_to(package)
        return relative.parts[0] in A2_PACKAGES or relative.as_posix() in A2_MODULES

    def finals_script(path: Path) -> bool:
        return path.name.startswith(A2_SCRIPT_PREFIXES)

    if kind == "A2":
        finals = [p for p in modules if finals_module(p)]
        return [*finals, *(p for p in scripts if p.is_file() and finals_script(p))]
    if kind != "A1":
        raise ActivationError(f"an activation is one of {KINDS}, not {kind!r}")
    documents = [root / DOCS_RELATIVE / name for name in TEAM_DOCS]
    documents.append(root / CHARTER_NAME)
    trees = [root / PROMPTS_RELATIVE, root / SCHEMAS_RELATIVE]
    tree_files = sorted(
        path for tree in trees if tree.is_dir() for path in tree.rglob("*") if path.is_file()
    )
    return [
        *(p for p in modules if not finals_module(p)),
        *(p for p in scripts if p.is_file() and not finals_script(p)),
        *tree_files,
        *documents,
        root / "uv.lock",
        root / "pyproject.toml",
    ]


def file_digests(paths: Sequence[Path], root: Path) -> dict[str, str]:
    """``{name: sha256}`` of every path: its path relative to ``root`` (posix) when inside it,
    else its absolute path. A path that is missing, a link or not a regular file is refused, as
    is one named twice."""

    found: dict[str, str] = {}
    for path in paths:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            raise ActivationError(f"a bound file is missing or not a regular file: {path}")
        name = _name(path, root)
        if name in found:
            raise ActivationError(f"{name} is bound twice")
        found[name] = _sha256_file(path)
    return dict(sorted(found.items()))


def file_set(kind: Kind, files: Sequence[Path], root: Path) -> str:
    """``"default"`` when ``files`` are exactly :func:`default_files` of ``kind`` under ``root``
    (by name), else ``"given"`` (a scratch tree in tests)."""

    given = {_name(Path(path), root) for path in files}
    defaults = {_name(path, root) for path in default_files(kind, root)}
    return DEFAULT_SET if given == defaults else GIVEN_SET


def drift(record: Mapping[str, object], root: Path = REPO_ROOT) -> list[str]:
    """Every file and receipt of ``record`` whose bytes are not the bound ones now (missing,
    replaced by a link, or edited), named as the record names it."""

    changed: list[str] = []
    for section in ("files", "receipts"):
        for name, digest in dict(record.get(section) or {}).items():  # type: ignore[arg-type]
            path = Path(name) if Path(name).is_absolute() else Path(root) / name
            if path.is_symlink() or not path.is_file() or _sha256_file(path) != digest:
                changed.append(str(name))
    return changed


def record_problems(
    record: Mapping[str, object],
    *,
    root: Path | None = None,
    src: Path | None = None,
    policy: Policy = POLICY,
) -> list[str]:
    """Every way ``record`` no longer describes what runs (empty: it still does), over the
    checkout ``root`` and ``src`` it recorded unless given:

    - a bound file or receipt changed (:func:`drift`);
    - for a record of the default set, a default file added or removed (a new SDK module, prompt,
      schema or script that would have been bound);
    - the policy in force is another;
    - for A1: the evaluator's, the pipeline's or the kit closure's fingerprint moved, or the
      pinned CLI no longer hashes as bound.
    """

    bindings = dict(record.get("bindings") or {})  # type: ignore[call-overload]
    kind = record.get("kind")
    root = Path(str(bindings.get("root") or REPO_ROOT)) if root is None else Path(root)
    src = Path(str(bindings.get("src") or root / "src")) if src is None else Path(src)
    problems = [f"changed since {kind}: {name}" for name in drift(record, root)]
    if bindings.get("file_set") == DEFAULT_SET:
        now = {_name(path, root) for path in default_files(kind, root)}  # type: ignore[arg-type]
        bound = set(dict(record.get("files") or {}))  # type: ignore[call-overload]
        problems += [f"added since {kind}: {name}" for name in sorted(now - bound)]
        problems += [f"removed since {kind}: {name}" for name in sorted(bound - now)]
    if record.get("policy_sha256") != policy_sha256(policy):
        problems.append(f"the policy in force is not the one {kind} bound")
    if kind == "A1":
        synthetic = bindings.get("synthetic_rehearsal")
        if synthetic is not None:
            evidence = rounds.REHEARSAL_JOURNAL.resolve().parent / "SOURCE.json"
            try:
                if (
                    not isinstance(synthetic, dict)
                    or dict(bindings.get("journal") or {}).get("kind") != REHEARSAL
                    or root.resolve() != evidence.parent / "checkout"
                    or synthetic.get("source_receipt") != str(evidence)
                    or evidence.is_symlink()
                    or not evidence.is_file()
                    or synthetic.get("source_receipt_sha256") != _sha256_file(evidence)
                ):
                    problems.append("synthetic rehearsal SOURCE evidence changed since A1")
            except OSError as error:
                problems.append(f"synthetic rehearsal SOURCE evidence cannot be read: {error}")
        try:
            now_code = code_bindings(src)
        except ActivationError as error:
            problems.append(f"the code cannot be fingerprinted: {error}")
            now_code = {}
        problems += [
            f"the {what} fingerprint moved since A1"
            for what, then, current in _fingerprints(bindings, now_code)
            if then != current
        ]
        cli = dict(record.get("cli") or {})  # type: ignore[call-overload]
        try:
            jail.verify_cli(Path(str(cli.get("path"))), str(cli.get("sha256")))
        except (jail.JailError, OSError) as error:
            problems.append(f"the pinned CLI A1 bound changed: {error}")
    return problems


def _fingerprints(
    then: Mapping[str, object], now: Mapping[str, object]
) -> list[tuple[str, object, object]]:
    """``(what, recorded, current)`` for each fingerprint A1 binds."""

    def evaluator(bindings: Mapping[str, object]) -> list[object]:
        found = dict(bindings.get("evaluator") or {})  # type: ignore[call-overload]
        return [found.get(key) for key in _EVALUATOR_KEYS]

    def pipeline(bindings: Mapping[str, object]) -> object:
        return dict(bindings.get("pipeline") or {}).get("fingerprint")  # type: ignore[call-overload]

    return [
        ("evaluator", evaluator(then), evaluator(now)),
        ("pipeline", pipeline(then), pipeline(now)),
        ("kit closure", then.get("kit_closure_sha256"), now.get("kit_closure_sha256")),
    ]


def moved_fingerprints(then: Mapping[str, object], now: Mapping[str, object]) -> list[str]:
    """Which of the fingerprints A1 binds -- ``"evaluator"``, ``"pipeline"``, ``"kit closure"``
    -- differ between the bindings ``then`` and ``now``."""

    return [what for what, before, after in _fingerprints(then, now) if before != after]


def code_bindings(src: Path) -> dict[str, object]:
    """The evaluator's, the decision pipeline's and the kit closure's fingerprints over ``src``
    (``evaluate.environment``, ``rank.pipeline``, ``evaluate.closure_fingerprint``). The pipeline
    must be what this process loaded (``RankError`` otherwise, refused here)."""

    try:
        pipeline = rank.pipeline(Path(src))
    except rank.RankError as error:
        raise ActivationError(str(error)) from None
    return {
        "evaluator": evaluate.environment(Path(src)),
        "pipeline": dict(pipeline),
        "kit_closure_sha256": evaluate.closure_fingerprint(kit_build.ROOTS, Path(src)),
    }


def read_record(path: Path, key: bytes) -> dict:
    """The record at ``path`` if its bytes are canonical and its signature verifies under
    ``key``; ``ActivationError`` otherwise, whatever is wrong."""

    record = _read_signed(path, key)
    if record.get("schema") != SCHEMA or record.get("kind") not in KINDS:
        raise ActivationError(f"{path} holds no {SCHEMA} record")
    return record


def read_amendment(path: Path, key: bytes) -> dict:
    """The amendment record at ``path`` (R-A1-AMENDMENT) if its bytes are canonical and its
    signature verifies under ``key``; ``ActivationError`` otherwise."""

    record = _read_signed(path, key)
    if record.get("schema") != AMENDMENT_SCHEMA or record.get("kind") != A1_REBIND:
        raise ActivationError(f"{path} holds no {AMENDMENT_SCHEMA} record")
    return record


def _read_signed(path: Path, key: bytes) -> dict:
    """A signed record file (an activation's or an amendment's): canonical bytes, an HMAC that
    verifies under ``key``; ``ActivationError`` otherwise."""

    try:
        data = Path(path).read_bytes()
        stored = json.loads(data, object_pairs_hook=_unique, parse_constant=_no_constant)
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise ActivationError(f"no readable activation record at {path}: {error}") from None
    if not isinstance(stored, dict) or set(stored) != _FILE_KEYS:
        raise ActivationError(f"{path} is not an activation record")
    record, tag = stored["record"], stored["hmac_sha256"]
    if stored["schema"] != FILE_SCHEMA or not isinstance(record, dict):
        raise ActivationError(f"{path} is not an activation record of {FILE_SCHEMA}")
    if not (isinstance(tag, str) and _SHA.fullmatch(tag)):
        raise ActivationError(f"{path}'s signature is not a sha256 digest")
    if _file_bytes(record, tag) != data:
        raise ActivationError(f"{path} is not in canonical form: edited")
    if not hmac.compare_digest(_tag(record, key), tag):
        raise ActivationError(f"{path}'s signature does not verify under this key")
    return record


def journaled(records: Sequence[journal.Record], kind: Kind) -> list[Mapping[str, object]]:
    """The payloads of every ``activated_a1`` (or ``activated_a2``) record, in journal order."""

    return [r.payload for r in records if r.event_type == EVENT[kind]]


def journal_payload(kind: Kind, record: Mapping[str, object], out: Path, sha: str) -> dict:
    """The ``activated_a1`` / ``activated_a2`` payload of ``record`` written at ``out``: what the
    journal says of the record, every field of it taken from the record (:func:`check_active`
    recomputes it, so a payload that misdescribes its record is refused)."""

    bindings = dict(record.get("bindings") or {})  # type: ignore[call-overload]
    payload: dict[str, object] = {
        "kind": kind,
        "record": str(out),
        "record_sha256": sha,
        "policy_sha256": record["policy_sha256"],
        "files": len(dict(record["files"])),  # type: ignore[call-overload]
        "receipts": len(dict(record["receipts"])),  # type: ignore[call-overload]
        "commit": bindings.get("commit"),
    }
    if kind == "A1":
        payload.update(
            generation_id=bindings["generation_id"],
            mount_id=bindings["mount_id"],
            cli_sha256=dict(record["cli"])["sha256"],  # type: ignore[call-overload]
            evaluator=bindings["evaluator"],
            pipeline_fingerprint=dict(bindings["pipeline"])["fingerprint"],  # type: ignore[call-overload]
        )
    else:
        payload["a1_sha256"] = bindings["a1_sha256"]
    return payload


# --------------------------------------------------------------------------------------------------
# A1's amendments (ruling R-A1-AMENDMENT, gap G6)


@dataclasses.dataclass(frozen=True)
class Link:
    """One amendment of A1's chain: its journal ``index``, its signed ``record``, the file it
    lies in (``path``), that file's ``sha256`` and the journal's ``payload``."""

    index: int
    record: Mapping[str, object]
    path: Path
    sha256: str
    payload: Mapping[str, object]


def amendment_payload(record: Mapping[str, object], out: Path, sha: str) -> dict:
    """The ``amendment`` payload of ``record`` written at ``out``: every field taken from the
    record (:func:`amendment_chain` recomputes it, so a payload that misdescribes its record is
    refused)."""

    bindings = dict(record.get("bindings") or {})  # type: ignore[call-overload]
    approval = dict(record.get("approval") or {})  # type: ignore[call-overload]
    return {
        "kind": A1_REBIND,
        "record": str(out),
        "record_sha256": sha,
        "number": record.get("number"),
        "a1_sha256": record.get("a1_sha256"),
        "previous_sha256": record.get("previous_sha256"),
        "approval_sha256": approval.get("record_sha256"),
        "policy_sha256": record.get("policy_sha256"),
        "evaluator": bindings.get("evaluator"),
        "pipeline_fingerprint": dict(bindings.get("pipeline") or {}).get("fingerprint"),
        "kit_closure_sha256": bindings.get("kit_closure_sha256"),
        "changed": sorted(dict(record.get("changed") or {})),  # type: ignore[call-overload]
        "added": sorted(dict(record.get("added") or {})),  # type: ignore[call-overload]
        "removed": sorted(record.get("removed") or ()),  # type: ignore[call-overload]
        "commit": bindings.get("commit"),
        # the data a policy fix rebinds (None: A1's, or an earlier amendment's, stand)
        "generation_id": bindings.get("generation_id"),
        "mount_id": bindings.get("mount_id"),
        "kit_content_sha256": bindings.get("kit_content_sha256"),
    }


def is_amendment(record: journal.Record) -> bool:
    """Whether ``record`` is one of A1's amendments (``amendment`` of kind ``a1_rebind``; the
    journal's other amendments -- a collision ruling changed, say -- are not)."""

    return record.event_type == journal.AMENDMENT and record.payload.get("kind") == A1_REBIND


def is_approval(record: journal.Record) -> bool:
    """Whether ``record`` is the user's approval of an amendment: a ``user_decision`` whose
    decision is ``{"action": "amend", "reason": <non-empty text>}``."""

    if record.event_type != journal.USER_DECISION:
        return False
    decision = record.payload.get("decision")
    if not isinstance(decision, Mapping) or decision.get("action") != AMEND_ACTION:
        return False
    reason = decision.get("reason")
    return isinstance(reason, str) and bool(reason.strip())


def is_action(record: journal.Record) -> bool:
    """Whether ``record`` is a decision of the user's that takes an action (a ``user_decision``
    whose decision names an ``action``): what an approval must be the latest of."""

    if record.event_type != journal.USER_DECISION:
        return False
    decision = record.payload.get("decision")
    return isinstance(decision, Mapping) and "action" in decision


def withdrawn_by(records: Sequence[journal.Record], approval: int, end: int) -> str | None:
    """The action of the first decision of the user's after the approval at ``approval`` and
    before ``end`` -- one that withdraws it (the approval must be the user's latest word: a later
    cancel, hold or any other action revokes it) -- or ``None``."""

    for record in records[approval + 1 : end]:
        if is_action(record):
            return str(record.payload["decision"]["action"])
    return None


def green_light_problem(records: Sequence[journal.Record], end: int) -> str | None:
    """Why the user's green light (C1) does not stand before ``records[end]`` -- ``None`` when it
    does. The latest green light (``{"action": "activate"}``) before ``end`` is in force unless a
    later decision of the user's that takes an action (:func:`is_action`) withdrew it: a hold, a
    cancel or any other action -- but never a ``resume``, which lifts a hold and withdraws nothing
    (so green -> hold -> green -> resume stands, and green -> hold -> resume does not: the hold
    withdrew it). Only a new green light restores a withdrawn one -- and none ever follows a
    cancel of the whole tournament, which is final (ruling R-CANCEL-FINAL: a new tournament needs
    a new journal)."""

    cancels = [
        i
        for i in range(min(end, len(records)))
        if is_action(records[i])
        and records[i].payload["decision"]["action"] == CANCEL_ACTION
        and records[i].payload["decision"].get("scope") == TOURNAMENT_SCOPE
    ]
    if cancels:
        return (
            f"the user cancelled the tournament at journal record {cancels[0]}: a cancel of the "
            "tournament is final (R-CANCEL-FINAL), whatever green light follows -- a new "
            "tournament needs a new journal; this one stays archived, never deleted"
        )
    lights = [i for i in range(min(end, len(records))) if _green_light(records[i])]
    if not lights:
        return f"no user_decision with action '{ACTIVATE_ACTION}' precedes it (C1)"
    withdrawn = next(
        (
            str(record.payload["decision"]["action"])
            for record in records[lights[-1] + 1 : end]
            if is_action(record) and record.payload["decision"]["action"] != RESUME_ACTION
        ),
        None,
    )
    if withdrawn is not None:
        return (
            f"the green light at journal record {lights[-1]} was withdrawn by a later decision of "
            f"the user's, {withdrawn!r}: only a resume leaves a green light standing (C1) -- "
            "journal it again, verbatim, once they give it (top40v8_decide.py record "
            f'--quote-file ... --decision \'{{"action": "{ACTIVATE_ACTION}"}}\')'
        )
    return None


def amendment_chain(
    journal_path: Path,
    records: Sequence[journal.Record],
    key: bytes,
    *,
    a1_index: int,
    a1_sha256: str,
) -> list[Link]:
    """A1's amendments in journal order, each verified (``ActivationError`` naming the first that
    does not hold):

    - it comes after A1 and before any A2 (:data:`AMEND_AFTER_A2`);
    - its record verifies under ``key``, hashes to the journaled ``record_sha256``, and the
      journal's payload is the one the record makes (:func:`amendment_payload`);
    - it is the next of the chain: its ``number``, the A1 it amends and the ``previous_sha256`` of
      the link before it (A1's record, or the amendment before);
    - the user approved it: the ``user_decision`` it names (``approval``: journal sequence and
      record sha256) is an approval (:func:`is_approval`) journaled after the previous link and
      before it -- one approval per amendment -- and nothing withdrew it: no other decision of the
      user's that takes an action lies between the two (:func:`withdrawn_by`);
    - it was made for this journal and in the checkout that runs (:func:`context_problems`)."""

    a2 = [i for i, r in enumerate(records) if r.event_type == EVENT["A2"]]
    links: list[Link] = []
    previous, previous_index = a1_sha256, a1_index
    for index, entry in enumerate(records):
        if not is_amendment(entry):
            continue
        number = len(links) + 1
        where = f"A1's amendment {number} (journal record {index})"
        if index < a1_index:
            raise ActivationError(f"{where} comes before A1: there is nothing to amend")
        if a2 and index > a2[0]:
            raise ActivationError(f"{where} comes after A2: {AMEND_AFTER_A2}")
        payload = entry.payload
        path = Path(str(payload.get("record")))
        record = read_amendment(path, key)
        sha = _sha256_file(path)
        if sha != payload.get("record_sha256"):
            raise ActivationError(f"{path} is not the record {where} journaled")
        if dict(payload) != amendment_payload(record, path, sha):
            raise ActivationError(f"the journal's {where} does not describe {path}")
        if (
            record.get("number") != number
            or record.get("a1_sha256") != a1_sha256
            or record.get("previous_sha256") != previous
        ):
            raise ActivationError(
                f"{where} does not chain to A1 {a1_sha256[:12]} after "
                f"{previous[:12]} (its number, its A1 or its previous link)"
            )
        approval = dict(record.get("approval") or {})  # type: ignore[call-overload]
        sequence = approval.get("sequence")
        if (
            isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or not previous_index < sequence < index
            or not is_approval(records[sequence])
            or records[sequence].record_sha256 != approval.get("record_sha256")
        ):
            raise ActivationError(
                f"{where} has no approval of the user's before it: a user_decision "
                f'{{"action": "{AMEND_ACTION}", "reason": ...}} journaled after the previous link '
                "of the chain, named by the amendment"
            )
        withdrawn = withdrawn_by(records, sequence, index)
        if withdrawn is not None:
            raise ActivationError(
                f"{where}: the user's approval was withdrawn before it (a later decision, "
                f"{withdrawn!r}, comes between them): the approval must be the user's latest word"
            )
        context = context_problems("A1", record, journal_path, records)
        if context:
            raise ActivationError(f"{where}: " + "; ".join(context))
        links.append(Link(index, record, path, sha, payload))
        previous, previous_index = sha, index
    return links


def effective_record(a1: Mapping[str, object], links: Sequence[Link]) -> dict:
    """A1 as its amendments leave it -- the latest bindings win: each amendment's changed and
    added files' sha256 replace or join A1's, its removed files leave, and its policy and code
    bindings (evaluator, pipeline, kit closure, commit) replace the earlier ones; so do the
    generation and IS mount a policy fix rebinds (built under the new policy, when the amendment
    names them). Receipts, the pinned CLI and the context stay A1's. ``amendments`` lists the
    chain's record sha256s (empty without one)."""

    effective = json.loads(json.dumps(dict(a1)))
    files = dict(effective.get("files") or {})
    bindings = dict(effective.get("bindings") or {})
    for link in links:
        record = link.record
        for name in record.get("removed") or ():  # type: ignore[union-attr]
            files.pop(str(name), None)
        files.update(dict(record.get("changed") or {}))  # type: ignore[call-overload]
        files.update(dict(record.get("added") or {}))  # type: ignore[call-overload]
        effective["policy_sha256"] = record.get("policy_sha256")
        amended = dict(record.get("bindings") or {})  # type: ignore[call-overload]
        for field in ("evaluator", "pipeline", "kit_closure_sha256", "commit"):
            bindings[field] = amended.get(field)
        for field in ("generation_id", "mount_id", "mount_cut", "kit_content_sha256"):
            if amended.get(field) is not None:  # the data a policy or data fix rebinds; the kit
                bindings[field] = amended[field]
    effective["files"] = dict(sorted(files.items()))
    effective["bindings"] = bindings
    effective["amendments"] = [link.sha256 for link in links]
    return effective


# --------------------------------------------------------------------------------------------------
# the context a record was made in (ruling R-ACTIVATION-BINDS-CONTEXT)


def journal_kind(journal_path: Path) -> str:
    """``"tournament"`` for the tournament journal (``probes.JOURNAL``), ``"rehearsal"`` for the
    dress rehearsal's (``round.REHEARSAL_JOURNAL``) -- each through any alias, both read at the
    call -- and ``"other"`` for any other journal (tests)."""

    if evaluate.is_tournament_journal(Path(journal_path)):
        return TOURNAMENT
    if _same_file(Path(journal_path), Path(rounds.REHEARSAL_JOURNAL)):
        return REHEARSAL
    return OTHER


def journal_identity(journal_path: Path) -> str:
    """The one name of a journal, whatever path reaches it: the tournament's or the rehearsal's
    own real path when it is that file, else its real path."""

    kind = journal_kind(journal_path)
    if kind == TOURNAMENT:
        return os.path.realpath(probes.JOURNAL)
    if kind == REHEARSAL:
        return os.path.realpath(rounds.REHEARSAL_JOURNAL)
    return os.path.realpath(journal_path)


def journal_binding(journal_path: Path, records: Sequence[journal.Record]) -> dict[str, str]:
    """What a record binds of the journal it is made for: its kind, its one name
    (:func:`journal_identity`) and the sha256 of its genesis record -- the first one, so a
    journal begun again at the same path is another journal. An empty journal binds nothing."""

    if not records:
        raise ActivationError(
            "an activation binds its journal's genesis record: the journal is empty"
        )
    return {
        "kind": journal_kind(journal_path),
        "path": journal_identity(journal_path),
        "genesis_sha256": records[0].record_sha256,
    }


def running_checkout() -> dict[str, str]:
    """The checkout this process runs: ``REPO_ROOT`` and ``SRC_ROOT``, read at the call and
    resolved -- what an activation is made in and every check compares it with."""

    return {"root": os.path.realpath(REPO_ROOT), "src": os.path.realpath(SRC_ROOT)}


def context_problems(
    kind: Kind,
    record: Mapping[str, object],
    journal_path: Path,
    records: Sequence[journal.Record],
) -> list[str]:
    """How ``record`` was made for another context than this one (empty: none): another journal
    (another name or another genesis record), or another checkout than the one running -- a
    record made for the rehearsal's journal, or over another worktree, never activates this one
    (R-ACTIVATION-BINDS-CONTEXT)."""

    bindings = dict(record.get("bindings") or {})  # type: ignore[call-overload]
    bound = dict(bindings.get("journal") or {})
    problems: list[str] = []
    if not records or bound != journal_binding(journal_path, records):
        problems.append(
            f"{kind} was made for another journal ({bound.get('path')}, genesis "
            f"{str(bound.get('genesis_sha256'))[:12]}), not {journal_identity(journal_path)}"
        )
    running = running_checkout()
    made_in = {
        "root": os.path.realpath(str(bindings.get("root"))),
        "src": os.path.realpath(str(bindings.get("src"))),
    }
    if made_in != running:
        problems.append(
            f"{kind} was made in another checkout ({made_in['root']}, {made_in['src']}), not the "
            f"one running ({running['root']}, {running['src']})"
        )
    return problems


def check_active(
    journal_path: Path,
    key: bytes | None = None,
    kinds: Sequence[Kind] = KINDS,
    *,
    records: Sequence[journal.Record] | None = None,
    policy: Policy = POLICY,
) -> dict[str, dict]:
    """Refuse (``ActivationError``) unless every activation of ``kinds`` still holds; return the
    records by kind. For each:

    - exactly one journaled record, and the journal's payload is the one the record makes;
    - the file it names verifies under the journal's key (:func:`resolve_key`: on the tournament
      and rehearsal journals their own fixed key, never the other's) and hashes to the journaled
      ``record_sha256``;
    - it was made for this journal and in the checkout that runs (:func:`context_problems`);
    - on the tournament journal: the default file set, and for A1 the user's green light (C1)
      journaled before it and the dress rehearsal bound;
    - A1's amendments, in journal order, each verified (:func:`amendment_chain`: signature,
      record sha256, link, the user's approval before it, none after A2), and A1 read as they
      leave it (:func:`effective_record`: the latest bindings win) -- the record returned for A1;
    - A2 names the A1 the journal holds, and the head of its amendment chain (``a1_chain_head``;
      absent, A1 itself);
    - nothing :func:`record_problems` names (the bound files and receipts, the default file set,
      the policy, and for A1 the code fingerprints and the pinned CLI).

    The round runner checks A1 before a real round; every finals step checks both."""

    journal_path = Path(journal_path)
    key = resolve_key(journal_path, key)
    records = journal.read(journal_path) if records is None else records
    tournament = journal_kind(journal_path) == TOURNAMENT
    found: dict[str, dict] = {}
    head: str | None = None  # the head of A1's amendment chain, once A1 is read
    for kind in kinds:
        entries = [(i, r) for i, r in enumerate(records) if r.event_type == EVENT[kind]]
        if len(entries) != 1:
            raise ActivationError(
                f"{EVENT[kind]}: the journal holds {len(entries)}; exactly one is needed"
            )
        ((index, entry),) = entries
        payload = entry.payload
        path = Path(str(payload.get("record")))
        record = read_record(path, key)
        sha = _sha256_file(path)
        if record.get("kind") != kind or sha != payload.get("record_sha256"):
            raise ActivationError(f"{path} is not the {kind} record the journal holds")
        if dict(payload) != journal_payload(kind, record, path, sha):
            raise ActivationError(f"the journal's {EVENT[kind]} does not describe {path}")
        context = context_problems(kind, record, journal_path, records)
        if context:
            raise ActivationError("; ".join(context))
        bindings = dict(record.get("bindings") or {})
        if tournament and bindings.get("file_set") != DEFAULT_SET:
            raise ActivationError(f"the tournament's {kind} must bind the default file set")
        if tournament and kind == "A1":
            light = green_light_problem(records, index)
            if light is not None:
                raise ActivationError(f"the tournament's A1 has no green light before it: {light}")
            if not bindings.get("rehearsal"):
                raise ActivationError("the tournament's A1 binds no dress rehearsal")
        if kind == "A1":  # R-A1-AMENDMENT: A1 as its amendments leave it
            links = amendment_chain(journal_path, records, key, a1_index=index, a1_sha256=sha)
            record = effective_record(record, links)
            head = links[-1].sha256 if links else sha
        if kind == "A2":
            a1 = journaled(records, "A1")
            if len(a1) != 1 or bindings.get("a1_sha256") != a1[0].get("record_sha256"):
                raise ActivationError("the A2 record does not name the A1 the journal holds")
            if head is None:
                a1_index = next(i for i, r in enumerate(records) if r.event_type == EVENT["A1"])
                a1_sha = str(a1[0].get("record_sha256"))
                links = amendment_chain(
                    journal_path, records, key, a1_index=a1_index, a1_sha256=a1_sha
                )
                head = links[-1].sha256 if links else a1_sha
            if bindings.get("a1_chain_head", bindings.get("a1_sha256")) != head:
                raise ActivationError(
                    "the A2 record does not bind the head of A1's amendment chain "
                    f"({head[:12]}): {AMEND_AFTER_A2}"
                )
        problems = record_problems(record, policy=policy)
        if problems:
            shown = "; ".join(problems[:8]) + (
                f"; and {len(problems) - 8} more" * (len(problems) > 8)
            )
            rule = (
                "an A1-bound file changes only through an amendment (R-A1-AMENDMENT: the user's "
                "approval, then top40v8_activate.py amend -- before A2)"
                if kind == "A1"
                else "A2's files are immutable until the finals end"
            )
            raise ActivationError(f"{kind} no longer holds -- {shown}. {rule}")
        found[kind] = record
    return found


# --------------------------------------------------------------------------------------------------
# the organizer's keys (R-REHEARSAL-ACTIVATION; re-review N4)


def tournament_key_path() -> Path:
    """The tournament's key: ``freeze_record.DEFAULT_KEY_PATH`` (read at the call). Tournament A1
    generates it; nothing before A1 signs with it."""

    return Path(freeze_record_module.DEFAULT_KEY_PATH)


def rehearsal_key_path() -> Path:
    """The dress rehearsal's own key, beside the tournament's: never the tournament's."""

    return tournament_key_path().with_name(REHEARSAL_KEY_NAME)


def fixed_key_path(journal_path: Path) -> Path | None:
    """The one key file a journal's steps use: the tournament's on the tournament journal, the
    rehearsal's on the rehearsal journal, none fixed on any other."""

    kind = journal_kind(journal_path)
    if kind == TOURNAMENT:
        return tournament_key_path()
    if kind == REHEARSAL:
        return rehearsal_key_path()
    return None


def resolve_key(
    journal_path: Path, key: bytes | None = None, *, key_file: Path | None = None
) -> bytes:
    """The key every signed record of ``journal_path`` is made and checked with. On the
    tournament and rehearsal journals it is their fixed key file's (:func:`fixed_key_path`):
    another ``key_file`` (``--key-file``) or other key bytes are refused, and so is a key the
    other journal's file holds -- the rehearsal's key never signs for the tournament, and the
    tournament's never for the rehearsal. On any other journal: ``key``, else the key at
    ``key_file`` (default: the tournament's path). Every file is read as :func:`load_key` reads
    it (0600, ours, long enough)."""

    fixed = fixed_key_path(journal_path)
    if fixed is None:
        if key is not None:
            return key
        return load_key(tournament_key_path() if key_file is None else Path(key_file))
    kind = journal_kind(journal_path)
    if key_file is not None and os.path.abspath(key_file) != os.path.abspath(fixed):
        raise ActivationError(
            f"on the {kind} journal the key is {fixed}: --key-file is refused (the key location "
            "is fixed)"
        )
    found = load_key(fixed)
    if key is not None and not hmac.compare_digest(key, found):
        raise ActivationError(f"on the {kind} journal the key is the one at {fixed}, never another")
    other = rehearsal_key_path() if kind == TOURNAMENT else tournament_key_path()
    if _holds_key(other, found):
        raise ActivationError(
            f"the {kind} journal's key is the one at {other}: the rehearsal and the tournament "
            "never share a key (R-REHEARSAL-ACTIVATION)"
        )
    return found


def default_key(journal_path: Path | None = None) -> bytes:
    """The organizer's key for ``journal_path`` (:func:`resolve_key`); without one, the
    tournament's key file, checked as :func:`load_key` checks it."""

    if journal_path is None:
        return load_key(tournament_key_path())
    return resolve_key(journal_path)


def load_key(path: Path) -> bytes:
    """The organizer's signing key at ``path``: a regular file of this user, 0600 or tighter, not
    reached through a link, at least ``MINIMUM_KEY_BYTES`` long; ``ActivationError`` otherwise.
    Its bytes are never printed."""

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise ActivationError(f"no signing key at {path}: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ActivationError(f"{path} is not organizer-private (a regular file of ours, 0600)")
        key = handle.read(1 << 12)
    if len(key) < MINIMUM_KEY_BYTES:
        raise ActivationError(
            f"the signing key at {path} is shorter than {MINIMUM_KEY_BYTES} bytes"
        )
    return key


def _green_light(record: journal.Record) -> bool:
    return (
        record.event_type == journal.USER_DECISION
        and dict(record.payload.get("decision") or {}).get("action") == ACTIVATE_ACTION
    )


def _same_file(path: Path, other: Path) -> bool:
    """One file through any alias (``(st_dev, st_ino)``); by real path when either is missing."""

    try:
        first, second = os.stat(path), os.stat(other)
    except OSError:
        return os.path.realpath(path) == os.path.realpath(other)
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _holds_key(path: Path, key: bytes) -> bool:
    """Whether the file at ``path`` holds ``key`` (a missing or unreadable file holds none)."""

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as handle:
        return hmac.compare_digest(handle.read(1 << 12), key)


def _tag(record: Mapping[str, object], key: bytes) -> str:
    body = json.dumps(
        {"record": record, "schema": FILE_SCHEMA},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode()
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def _file_bytes(record: Mapping[str, object], tag: str) -> bytes:
    text = json.dumps(
        {"hmac_sha256": tag, "record": record, "schema": FILE_SCHEMA},
        indent=2,
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
    )
    return (text + "\n").encode()


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys: {sorted(keys)}")
    return dict(pairs)


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _name(path: Path, root: Path) -> str:
    absolute = Path(os.path.abspath(path))
    base = Path(os.path.abspath(root))
    return absolute.relative_to(base).as_posix() if absolute.is_relative_to(base) else str(absolute)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "A1_REBIND",
    "A2_MODULES",
    "A2_PACKAGES",
    "A2_SCRIPT_PREFIXES",
    "ACTIVATE_ACTION",
    "AMENDMENT_SCHEMA",
    "AMEND_ACTION",
    "AMEND_AFTER_A2",
    "ActivationError",
    "CANCEL_ACTION",
    "CHARTER_NAME",
    "DEFAULT_SET",
    "DOCS_RELATIVE",
    "EVENT",
    "FILE_SCHEMA",
    "GIVEN_SET",
    "KINDS",
    "Kind",
    "Link",
    "OTHER",
    "PACKAGE_DIR",
    "PROMPTS_RELATIVE",
    "REHEARSAL",
    "REHEARSAL_KEY_NAME",
    "REPO_ROOT",
    "RESUME_ACTION",
    "SCHEMA",
    "SCHEMAS_RELATIVE",
    "SRC_ROOT",
    "TEAM_DOCS",
    "TOURNAMENT",
    "TOURNAMENT_SCOPE",
    "amendment_chain",
    "amendment_payload",
    "check_active",
    "code_bindings",
    "context_problems",
    "default_files",
    "default_key",
    "drift",
    "effective_record",
    "file_digests",
    "file_set",
    "fixed_key_path",
    "green_light_problem",
    "is_action",
    "is_amendment",
    "is_approval",
    "journal_binding",
    "journal_identity",
    "journal_kind",
    "journal_payload",
    "journaled",
    "load_key",
    "moved_fingerprints",
    "read_amendment",
    "read_record",
    "record_problems",
    "rehearsal_key_path",
    "resolve_key",
    "running_checkout",
    "tournament_key_path",
    "withdrawn_by",
]
