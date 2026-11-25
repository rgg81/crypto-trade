"""Publishing a round to the teams (spec §3 R11, §9; plan Task 31). Organizer-only.

Between rounds every team sees two files in its lane's ``feedback/``:

- ``SCORECARD-<round>.json``: its **own** full scorecard -- the ranked keys and why its tier is
  what it is, and everything **reported, never ranked** (``REPORTED_FIELDS``, which RULES §6
  renders): CAGR beside the Sharpe, the DSR on the witnessed trial count, a bootstrap Sharpe CI
  (``sharpe_ci``: the v9 stationary bootstrap), the cost ladder, BTC regime cells, stop analytics
  with the no-stop counterfactual, delisting and no-notice events, cash drag, breadth and
  turnover; then both summaries, the integrity verdict, the declared-vs-read data check, the
  ledger disclosures and the reference rows. A team without a counted submission gets a
  scorecard saying so.
- ``LEADERBOARD-<round>.json``: the **anonymous** board. Every scored team is one row holding the
  ``LEADERBOARD_KEYS`` and nothing else, plus ``you`` (``ROW_KEYS``), true on the reader's own row
  only. The rows are shuffled for every file with the operating system's randomness, so a row's
  place says nothing about whose it is. Beside the rows, ``references``: the reference books and
  BTC buy and hold under their public names, with the same metric keys (``REFERENCE_KEYS``) --
  scored beside the teams, never ranked.

**Anonymity.** No published byte names a team or holds a stage token: the team ids are refused
(``POLICY.teams`` and any ``team-NN``/``canary-NN`` spelling), so are the tokens of every stage
of the round and the organizer's paths (``organizer_paths``), before anything is written for
anyone. The integrity texts of a scorecard quote the team's own code (a source finding shows the
offending line); they are scrubbed first (``scrub``: paths, tokens, team words), so nothing a team
writes can stop the round's publication. The lanes are written in a random order.
Nothing published is ever keyed by a stage token either (a team reads its own token in
``/proc/self/mountinfo``): the file names carry only the round, which never names a team. The
organizer's journal, which is never published, records each file's sha256 by team.

**Writing into a lane.** The lane is the team's: ``feedback`` is opened ``O_NOFOLLOW`` under the
lane's directory fd, the file is written to a fresh ``O_EXCL`` name beside it and renamed over the
target name, which replaces whatever entry is there (a planted link included) and never follows
it. A lane whose ``feedback`` is not a directory is an invalid team artifact: an ``incident``
(``lane_artifact``), and that team's files are skipped -- the others are still published.

Directives (thesis re-thesis directives, the near-duplicate "diverge" directive of
``uniqueness``) are written into ``feedback/`` by the step that issues them, not here.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import math
import os
import random
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import evaluate, jail, kit, metrics, probes, statistics
from crypto_trade.tournament.v9 import journal as journal_module
from crypto_trade.tournament.v9.datacheck import DataCheck
from crypto_trade.tournament.v9.official import OfficialResult
from crypto_trade.tournament.v9.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v9.rank import round_scores
from crypto_trade.tournament.v9.reported import REPORTED_FIELDS, reported_labels
from crypto_trade.tournament.v9.scoring import Score, rank
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.windows import Stage, stage_bounds
from crypto_trade.tournament.v9.workspace import TeamStage

SCORECARD_SCHEMA = "top40-v9-team-scorecard-v1"
LEADERBOARD_SCHEMA = "top40-v9-leaderboard-v1"
LEADERBOARD_KEYS = (
    "tier",
    "sharpe_2x",
    "worst_fold_2x",
    "max_dd_2x",
    "positive_folds",
    "sharpe_1x",
    "cagr_1x",
)
"""The only metrics a leaderboard row carries."""
YOU = "you"
ROW_KEYS = (*LEADERBOARD_KEYS, YOU)
"""Every key a leaderboard row may hold: the metrics and the reader's own-row mark."""
REFERENCE_KEYS = ("name", *LEADERBOARD_KEYS)
"""Every key of a reference row: the reference's public name and the board's metrics (``None``
where a reference has no such number: BTC buy and hold has no costs and no tier)."""
BOARD_KEYS = ("schema", "round", "final", "rows", "references")
"""Every key of a leaderboard file."""

RANKED_KEYS = ("tier", "reason", "sharpe_2x", "worst_fold_2x", "max_dd_2x", "positive_folds")
"""The keys of a scorecard's "ranked" section: the R10 keys and the tier with its reason."""
SCORECARD_KEYS = (
    "schema",
    "round",
    "final",
    "scored",
    "stage",
    "window",
    "candidate_sha",
    "stream_sha",
    "carried",
    "ranked",
    "reported",
    "summary_1x",
    "summary_2x",
    "integrity",
    "data",
    "ledger",
    "references",
    "reference_clone",
    "policy_sha256",
)
UNSCORED_KEYS = ("schema", "round", "final", "scored", "reason")
SCORECARD_FILE = "SCORECARD-{round}.json"
LEADERBOARD_FILE = "LEADERBOARD-{round}.json"
SCORECARDS_PUBLISHED = "scorecards_published"
LEADERBOARD_PUBLISHED = "leaderboard_published"

_TEAM_WORD = re.compile(r"\b(team|canary)[-_ ]?[0-9]{1,3}\b", re.IGNORECASE)
_ROUND = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class PublishError(RuntimeError):
    """Nothing can be published as asked: a file would name a team, hold a token or a path, or a
    round id is unsafe."""


@dataclasses.dataclass(frozen=True)
class TeamContext:
    """What a team's scorecard carries beyond its official result, all from the organizer's own
    records: ``data`` the declared-vs-read check (``datacheck.data_check``), ``ledger`` the ledger
    disclosure (``evaluate.ledger_disclosure``), ``carried`` whether an earlier round's submission
    stands."""

    data: DataCheck | None = None
    ledger: Mapping[str, object] | None = None
    carried: bool = False


# --------------------------------------------------------------------------------------------------
# the numbers


def sharpe_ci(daily: pd.Series, *, policy: Policy = POLICY) -> list[float] | None:
    """The two-sided ``POLICY.scoring.bootstrap_ci`` interval of the annualised Sharpe of
    ``daily``, by a Politis-Romano stationary bootstrap
    (``statistics.stationary_bootstrap_indices``: ``bootstrap_samples`` resamples, mean block
    ``bootstrap_block_days``, seed ``bootstrap_seed``); each resample's Sharpe is
    ``statistics.sharpe_ratio``, the convention of ``metrics.sharpe``. ``None`` with fewer than
    two days."""

    values = np.asarray(daily, dtype=np.float64)
    values = values[np.isfinite(values)]
    if values.size < 2:
        return None
    scoring = policy.scoring
    indices = statistics.stationary_bootstrap_indices(
        values.size,
        samples=scoring.bootstrap_samples,
        expected_block=scoring.bootstrap_block_days,
        seed=scoring.bootstrap_seed,
    )
    draws = np.array([statistics.sharpe_ratio(values[row], annualised=True) for row in indices])
    tail = (1.0 - scoring.bootstrap_ci) / 2.0
    low, high = np.quantile(draws, [tail, 1.0 - tail])
    return [float(low), float(high)]


def cost_ladder(result: OfficialResult, *, policy: Policy = POLICY) -> list[dict[str, object]]:
    """Sharpe, CAGR and max drawdown at every ``POLICY.costs.cost_multipliers``, from the run's
    daily returns."""

    ladder = []
    for multiplier in policy.costs.cost_multipliers:
        daily = evaluate.daily_returns(result, multiplier)
        growth = metrics.cagr(daily)
        ladder.append(
            {
                "cost_multiplier": float(multiplier),
                "sharpe": metrics.sharpe(daily),
                "cagr": growth if math.isfinite(growth) else None,
                "max_dd": metrics.max_drawdown(daily),
            }
        )
    return ladder


def board_row(score: Score, *, policy: Policy = POLICY) -> dict[str, object]:
    """A leaderboard row of ``score`` (``LEADERBOARD_KEYS``): the ranked 2x keys as ranked
    (Sharpes rounded to ``POLICY.scoring.sharpe_decimals``), and the 1x Sharpe at the same
    precision."""

    return {
        "tier": score.tier,
        "sharpe_2x": score.sharpe_rank,
        "worst_fold_2x": score.worst_fold_rank,
        "max_dd_2x": score.max_dd_rank,
        "positive_folds": score.positive_folds,
        "sharpe_1x": round(score.sharpe_1x, policy.scoring.sharpe_decimals) + 0.0,
        "cagr_1x": score.cagr_1x,
    }


def board(
    scores: Mapping[str, Score], *, policy: Policy = POLICY
) -> list[tuple[str, dict[str, object]]]:
    """Every scored team's row, in ranking order (the organizer's canonical board)."""

    for team, item in scores.items():
        if item.team != team:
            raise PublishError(f"the score filed under {team} is {item.team}'s")
    return [(item.team, board_row(item, policy=policy)) for item in rank(list(scores.values()))]


def reference_rows(references: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """The reference rows a team sees beside the board and in its scorecard (``REFERENCE_KEYS``):
    the public names and the board's metrics, nothing else (``rank.reference_rows`` rows, as
    ``is_ranked`` journals them)."""

    rows = []
    for row in references:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            raise PublishError(f"a reference row needs its public name: {row!r:.80}")
        rows.append({"name": name, **{key: row.get(key) for key in LEADERBOARD_KEYS}})
    return rows


# --------------------------------------------------------------------------------------------------
# the files


def team_scorecard(
    round_id: str,
    result: OfficialResult,
    *,
    final: bool,
    score: Score | None = None,
    context: TeamContext | None = None,
    references: Sequence[Mapping[str, object]] = (),
    reference_clone: Sequence[str] = (),
    policy: Policy = POLICY,
) -> dict[str, object]:
    """The team's own full scorecard (``SCORECARD_KEYS``) for ``round_id``: never its team id.
    ``references`` are the reference rows scored beside it (``reference_rows``);
    ``reference_clone`` the public names of the reference books and probes its books
    near-duplicate (ruling R-REFERENCE-CLONE: empty unless it is flagged -- then it is not
    eligible for a finalist slot), shown to this team only.
    ``score`` is the team's score as ranked (``rank.round_scores``: a tier C reason names what
    failed, a confirmed demotion included); by default the official one."""

    context = context or TeamContext()
    score = result.score if score is None else score
    if score is None or result.stage is not Stage.IS:
        raise PublishError("only an official IS result with its score is published")
    s1, s2 = result.summary_1x, result.summary_2x
    stops = dict(s1.get("stops") or {})
    start, end = stage_bounds(result.stage)
    reported = {
        "cagr": {"1x": s1.get("cagr"), "2x": s2.get("cagr")},
        "sharpe_fold": s1.get("sharpe"),
        "dsr": s1.get("dsr"),
        "sharpe_ci": {
            "level": policy.scoring.bootstrap_ci,
            "samples": policy.scoring.bootstrap_samples,
            "block_days": policy.scoring.bootstrap_block_days,
            "1x": sharpe_ci(
                evaluate.daily_returns(result, policy.scoring.fold_cost_multiplier), policy=policy
            ),
            "2x": sharpe_ci(
                evaluate.daily_returns(result, policy.scoring.rank_cost_multiplier), policy=policy
            ),
        },
        "cost_ladder": cost_ladder(result, policy=policy),
        "regime_cells": s1.get("regime_cells"),
        "stops": stops,
        "events": {
            "delisting": s1.get("delisting_events"),
            "no_notice": s1.get("no_notice_events"),
            "residual": s1.get("residual_events"),
        },
        "cash_drag": stops.get("cash_drag"),
        "breadth": s1.get("breadth"),
        "turnover": s1.get("turnover"),
    }
    if list(reported) != [key for key, _ in REPORTED_FIELDS]:
        raise AssertionError("the reported section drifted from REPORTED_FIELDS")
    card = {
        "schema": SCORECARD_SCHEMA,
        "round": round_id,
        "final": bool(final),
        "scored": True,
        "stage": result.stage.value,
        "window": {"start": start, "end": end},
        "candidate_sha": result.candidate_sha,
        "stream_sha": result.stream_sha,
        "carried": bool(context.carried),
        "ranked": {
            "tier": score.tier,
            "reason": score.reason,
            "sharpe_2x": score.sharpe_rank,
            "worst_fold_2x": score.worst_fold_rank,
            "max_dd_2x": score.max_dd_rank,
            "positive_folds": score.positive_folds,
        },
        "reported": reported,
        "summary_1x": s1,
        "summary_2x": s2,
        "integrity": result.integrity.as_dict(),
        "data": None if context.data is None else context.data.as_dict(),
        "ledger": None if context.ledger is None else dict(context.ledger),
        "references": reference_rows(references),
        "reference_clone": sorted(str(name) for name in reference_clone),
        "policy_sha256": policy_sha256(policy),
    }
    return strict_json(card)  # type: ignore[return-value]


def unscored_card(round_id: str, reason: str, *, final: bool) -> dict[str, object]:
    """The scorecard of a team with no counted submission this round."""

    return {
        "schema": SCORECARD_SCHEMA,
        "round": round_id,
        "final": bool(final),
        "scored": False,
        "reason": str(reason),
    }


def leaderboard(
    round_id: str,
    rows: Sequence[tuple[str, Mapping[str, object]]],
    reader: str,
    *,
    final: bool,
    references: Sequence[Mapping[str, object]] = (),
    shuffle: random.Random | None = None,
) -> dict[str, object]:
    """``reader``'s anonymous board: every row's ``LEADERBOARD_KEYS`` plus ``you``, shuffled, and
    the references beside it under their public names (``reference_rows``)."""

    entries = [
        {**{key: row[key] for key in LEADERBOARD_KEYS}, YOU: team == reader} for team, row in rows
    ]
    (shuffle or random.SystemRandom()).shuffle(entries)
    return {
        "schema": LEADERBOARD_SCHEMA,
        "round": round_id,
        "final": bool(final),
        "rows": entries,
        "references": reference_rows(references),
    }


def publish(
    round_id: str,
    results: Mapping[str, OfficialResult],
    stages: Mapping[str, TeamStage],
    *,
    journal: Path,
    final: bool,
    contexts: Mapping[str, TeamContext] | None = None,
    unscored: Mapping[str, str] | None = None,
    demotions: Mapping[str, str] | None = None,
    references: Sequence[Mapping[str, object]] = (),
    forbidden: Iterable[str] = (),
    scores: Mapping[str, Score] | None = None,
    clones: Mapping[str, Sequence[str]] | None = None,
    policy: Policy = POLICY,
) -> dict[str, dict[str, str]]:
    """Publish ``round_id``: every team of ``stages`` gets ``SCORECARD-<round>.json`` (its own,
    full) and ``LEADERBOARD-<round>.json`` (anonymous) in its lane's ``feedback/``.

    ``results`` are the round's official IS results by team (the scored teams); ``unscored``
    says why each other team has none; ``demotions`` are the confirmed strategy-linked failures
    found after the run (``rank.round_scores``), so the scorecard and the board show the tier
    that ranks. ``scores``, when given, are the scores exactly as ranked (``is_ranked``'s
    ``ranked``, re-review N6): published as they are, never recomputed, and ``demotions`` is then
    ignored. ``clones`` are the teams flagged ``reference_clone`` as ranked (``is_ranked``'s
    ``reference_clones``): each one's own scorecard names what it matched, and no other file does.
    Every file is built and checked before any is written: a
    team id, any stage token of ``stages``, an organizer path or a string of ``forbidden`` in any
    file refuses the whole publication (``PublishError``). Journals ``scorecards_published`` and
    ``leaderboard_published`` with each file's sha256 by team (and a ``lane_artifact`` incident
    for a lane that cannot take its files). Returns ``{team: {file name: sha256}}``."""

    if (
        not isinstance(round_id, str)
        or not _ROUND.fullmatch(round_id)
        or _TEAM_WORD.search(round_id)
    ):
        raise PublishError(f"round id {round_id!r} is unsafe to publish (it names a team?)")
    contexts = dict(contexts or {})
    unscored = dict(unscored or {})
    missing = sorted(set(stages) - set(results) - set(unscored))
    if missing:
        raise PublishError(f"{missing} have neither a result nor an unscored reason")
    strangers = sorted((set(results) | set(unscored)) - set(stages))
    if strangers:
        raise PublishError(f"{strangers} have no stage to publish into")
    if scores is None:
        scores = round_scores(results, demotions=demotions)
    elif sorted(scores) != sorted(results):
        raise PublishError(f"the scores ranked ({sorted(scores)}) are not the results given")
    rows = board(scores, policy=policy)
    canonical = [row for _, row in rows]
    tokens = [stage.token for stage in stages.values()]
    paths = organizer_paths(stages)
    files: dict[str, dict[str, bytes]] = {}
    for team in sorted(stages):
        if team in results:
            card = team_scorecard(
                round_id,
                results[team],
                final=final,
                score=scores[team],
                context=contexts.get(team),
                references=references,
                reference_clone=(clones or {}).get(team, ()),
                policy=policy,
            )
            # the integrity texts quote the team's own code (a source finding shows the line):
            # what a team writes there must not be able to stop the round's publication
            card["integrity"] = scrub(card["integrity"], tokens, paths)
        else:
            card = unscored_card(round_id, unscored[team], final=final)
        files[team] = {
            SCORECARD_FILE.format(round=round_id): _body(card),
            LEADERBOARD_FILE.format(round=round_id): _body(
                leaderboard(round_id, rows, team, final=final, references=references)
            ),
        }
    secrets_to_hide = tokens + [str(s) for s in forbidden]
    for team, documents in files.items():
        for name, data in documents.items():
            problem = anonymity_problem(data.decode("utf-8"), secrets_to_hide, paths, policy)
            if problem is not None:
                raise PublishError(f"{name} for one team {problem}: nothing is published")

    published: dict[str, dict[str, str]] = {}
    order = list(files)
    random.SystemRandom().shuffle(order)  # the write order says nothing about the teams either
    for team in order:
        documents = files[team]
        try:
            for name, data in documents.items():
                write_feedback(stages[team], name, data)
        except LaneArtifactError as error:
            journal_module.append(
                journal,
                journal_module.INCIDENT,
                {"round_id": round_id, "team": team, "kind": "lane_artifact", "detail": str(error)},
            )
            continue
        published[team] = {name: _sha256(data) for name, data in documents.items()}
    scorecard_name = SCORECARD_FILE.format(round=round_id)
    board_name = LEADERBOARD_FILE.format(round=round_id)
    journal_module.append(
        journal,
        SCORECARDS_PUBLISHED,
        {
            "round_id": round_id,
            "final": bool(final),
            "scored": sorted(results),
            "unscored": dict(sorted(unscored.items())),
            "files": {team: digests[scorecard_name] for team, digests in sorted(published.items())},
        },
    )
    journal_module.append(
        journal,
        LEADERBOARD_PUBLISHED,
        {
            "round_id": round_id,
            "final": bool(final),
            "rows": strict_json(canonical),
            "files": {team: digests[board_name] for team, digests in sorted(published.items())},
            "references": [row["name"] for row in reference_rows(references)],
        },
    )
    return published


# --------------------------------------------------------------------------------------------------
# writing into a lane


class LaneArtifactError(PublishError):
    """The lane cannot take a feedback file: ``feedback`` (or the target name) is not what the
    organizer made -- a link, a file, a directory where a file goes. The team's own doing."""


def write_feedback(stage: TeamStage, name: str, data: bytes) -> None:
    """Write ``data`` as ``feedback/<name>`` in ``stage``'s lane without following any link the
    team could have planted (see the module docstring)."""

    if not name or "/" in name or name.startswith("."):
        raise PublishError(f"a feedback file name is one plain component: {name!r}")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        lane = os.open(stage.lane, directory)
    except OSError as error:
        raise LaneArtifactError(f"the lane cannot be opened: {error.strerror}") from None
    try:
        try:
            feedback = os.open(kit.FEEDBACK, directory, dir_fd=lane)
        except FileNotFoundError:
            os.mkdir(kit.FEEDBACK, 0o755, dir_fd=lane)
            feedback = os.open(kit.FEEDBACK, directory, dir_fd=lane)
        except OSError as error:
            raise LaneArtifactError(
                f"feedback/ is not a directory the organizer made ({error.strerror})"
            ) from None
        try:
            _replace_in(feedback, name, data)
        finally:
            os.close(feedback)
    finally:
        os.close(lane)


def _replace_in(directory_fd: int, name: str, data: bytes) -> None:
    temporary = f".{name}.{secrets.token_hex(6)}.part"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o644, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.rename(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        except OSError as error:
            if error.errno in (errno.EISDIR, errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                raise LaneArtifactError(
                    f"feedback/{name} is a directory the team made: not replaced"
                ) from None
            raise
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------------------------------
# anonymity


def organizer_paths(stages: Mapping[str, TeamStage] = MappingProxyType({})) -> list[str]:
    """The organizer's paths no published byte may hold, longest first: every stage root, the
    stage root itself, the private directory, the repository and the organizer's HOME."""

    paths = {str(stage.root) for stage in stages.values()}
    paths |= {str(jail.STAGE_ROOT), str(probes.PRIVATE_DIR), str(jail.REPO_ROOT), str(Path.home())}
    return sorted((path for path in paths if path and path != "/"), key=len, reverse=True)


def scrub(value: Any, tokens: Iterable[str], paths: Iterable[str] = ()) -> Any:
    """``value`` with every organizer path of ``paths`` replaced by ``[path]``, every one of
    ``tokens`` by ``[token]`` and every team mention by ``[team]``, recursively: for the texts of a
    scorecard that quote a team's own code. The anonymity check still reads the whole file
    afterwards."""

    hidden = [token for token in tokens if token]
    places = sorted((path for path in paths if path), key=len, reverse=True)
    if isinstance(value, str):
        for path in places:
            value = value.replace(path, "[path]")
        for token in hidden:
            value = re.sub(re.escape(token), "[token]", value, flags=re.IGNORECASE)
        return _TEAM_WORD.sub("[team]", value)
    if isinstance(value, list | tuple):
        return [scrub(item, hidden, places) for item in value]
    if isinstance(value, Mapping):
        return {key: scrub(item, hidden, places) for key, item in value.items()}
    return value


def anonymity_problem(
    text: str, hidden: Iterable[str], paths: Iterable[str], policy: Policy = POLICY
) -> str | None:
    """Why ``text`` must not be published, or ``None``: it names a team (any ``POLICY.teams`` id,
    or a ``team-NN``/``canary-NN`` spelling), holds a string of ``hidden`` (stage tokens), or holds
    an organizer path of ``paths``."""

    lowered = text.lower()
    if _TEAM_WORD.search(text) or any(team.lower() in lowered for team in policy.teams):
        return "names a team"
    if any(secret and secret.lower() in lowered for secret in hidden):
        return "holds a stage token or a forbidden string"
    if any(path and path in text for path in paths):
        return "holds an organizer path"
    return None


# --------------------------------------------------------------------------------------------------
# helpers


def _body(document: Mapping[str, Any]) -> bytes:
    text = json.dumps(strict_json(document), allow_nan=False, sort_keys=True, indent=2)
    return (text + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "BOARD_KEYS",
    "REFERENCE_KEYS",
    "LEADERBOARD_FILE",
    "LEADERBOARD_KEYS",
    "LEADERBOARD_PUBLISHED",
    "RANKED_KEYS",
    "REPORTED_FIELDS",
    "ROW_KEYS",
    "SCORECARDS_PUBLISHED",
    "SCORECARD_FILE",
    "SCORECARD_KEYS",
    "UNSCORED_KEYS",
    "YOU",
    "LaneArtifactError",
    "PublishError",
    "TeamContext",
    "anonymity_problem",
    "board",
    "board_row",
    "cost_ladder",
    "leaderboard",
    "organizer_paths",
    "publish",
    "reference_rows",
    "reported_labels",
    "scrub",
    "sharpe_ci",
    "team_scorecard",
    "unscored_card",
    "write_feedback",
]
