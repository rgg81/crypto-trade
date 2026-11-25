"""The IS ranking and the finalist walk of a round (spec §9, rule R10; plan Task 31).

Organizer-only. ``scoring`` holds the rule; this module applies it to a round's official results:

- **Tiers.** Each official result carries its ``scoring.Score``: tier C for ruin or a
  strategy-linked integrity failure, tier B for fewer than ``is_min_positive_folds`` positive 1x
  IS folds, tier A otherwise. A tier C team's reason is *shown*: the failed integrity parts are
  named (``evaluate.integrity_failures``). A strategy-linked failure found after the run -- a critic
  finding the orchestrator confirmed, journaled as ``integrity_checked`` with ``source: critic`` --
  demotes the team to tier C the same way, with the orchestrator's reason (``demotions``). An
  organizer-linked failure never reaches here: it is repaired and the run repeated (no procedural
  elimination).
- **Order inside a tier** (``scoring.rank``): 2x Sharpe at ``sharpe_decimals``, worst-fold 2x
  Sharpe, 2x max drawdown lower first, candidate hash.
- **Finalists** (``scoring.select_finalists``): walk the ranking, skip tier C and any team that
  near-duplicates a finalist already chosen; up to ``POLICY.scoring.finalists``, the quorum being
  however many are eligible.
- **References** are scored beside the ranking on the same IS window and never ranked or winnable
  (``reference_rows``): the two reference books (run in process, as Task 15 built them) and BTC
  buy and hold (``kit.btc_benchmark``, no costs). They tell every rank what doing nothing clever
  earns there.

``record_ranking`` journals all of it as ``is_ranked``: the pre-registered result, which stays the
audit record whatever the user then decides. It records the state the ranking was made on -- the
current evaluations, the critic rulings in force, the unscored and repaired teams -- and its
digest (ruling R-RANK-STATE): ``check_ranked`` refuses to publish or decide on a ranking whose
state has moved since.

**The decision pipeline is part of that state** (ruling R-PIPELINE-FINGERPRINT): ``pipeline``
fingerprints the sources of ``PIPELINE`` -- the modules that turn evaluations into tiers, the walk
and what is published (``rank``, ``similarity``, ``uniqueness``, ``references``, ``critic``,
``publish``, ``scoring``, ``metrics``, ``statistics``) and everything they import from the
package -- with ``uv.lock`` and the interpreter, as this process loaded them (``loaded``) and only
when that is what is on disk now. A ranking made under other pipeline code has another
``state_digest``; publishing or deciding under other pipeline code than the ranking's is refused
("ranking code changed: rank again").
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import critic, evaluate, kit_build, metrics
from crypto_trade.tournament.v9 import journal as journal_module
from crypto_trade.tournament.v9.books import BookStream, run_in_process
from crypto_trade.tournament.v9.integrity import policy_limits
from crypto_trade.tournament.v9.kit import btc_benchmark
from crypto_trade.tournament.v9.official import OfficialResult
from crypto_trade.tournament.v9.policy import POLICY, Policy
from crypto_trade.tournament.v9.references import PROBES, REFERENCES
from crypto_trade.tournament.v9.scoring import Score, rank, score, select_finalists
from crypto_trade.tournament.v9.simulation import evaluate_stream, strict_json
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.windows import Stage, fold_bounds, stage_bounds, stage_mondays

IS_RANKED = "is_ranked"
REFERENCE_CLONES = "reference_clones"  # is_ranked: team -> the references/probes it near-duplicates
PIPELINE = tuple(
    f"crypto_trade.tournament.v9.{name}"
    for name in (
        "rank",
        "similarity",
        "uniqueness",
        "references",
        "critic",
        "publish",
        "scoring",
        "metrics",
        "statistics",
    )
)
BTC_BENCHMARK = "btc-buy-and-hold"
STRATEGY_LINKED = "strategy-linked integrity failure"
CONFIRMED = "confirmed critic finding"


class RankError(ValueError):
    """The results cannot be ranked as given."""


@dataclasses.dataclass(frozen=True)
class References:
    """The reference rows shown beside a ranking, and each reference book's 1x daily returns
    (the residual reference of the near-duplicate check is one of them). ``books`` holds every
    reference and degenerate probe as a pair partner of the teams (ruling R-REFERENCE-CLONE):
    its name -> its in-process book stream and 1x daily returns
    (``uniqueness.reference_pairs``)."""

    rows: tuple[dict[str, object], ...]
    daily: Mapping[str, pd.Series]
    books: Mapping[str, tuple[BookStream, pd.Series]] = dataclasses.field(default_factory=dict)


def round_scores(
    results: Mapping[str, OfficialResult], *, demotions: Mapping[str, str] | None = None
) -> dict[str, Score]:
    """Each team's score as ranked: the official one, with a tier C reason that names what failed,
    and tier C for a confirmed strategy-linked failure in ``demotions`` (team -> the
    orchestrator's reason, shown verbatim)."""

    demotions = dict(demotions or {})
    strangers = sorted(set(demotions) - set(results))
    if strangers:
        raise RankError(f"{strangers} are demoted but have no result")
    scores: dict[str, Score] = {}
    for team, result in sorted(results.items()):
        official = result.score
        if official is None or result.stage is not Stage.IS:
            raise RankError(f"{team}'s result is not a scored official IS result")
        if official.team != team:
            raise RankError(f"the result filed under {team} is scored for {official.team}")
        reasons = [shown_reason(result)] if official.tier == "C" else []
        if team in demotions:
            why = demotions[team]
            if not isinstance(why, str) or not why.strip():
                raise RankError(f"{team}'s demotion needs its reason")
            reasons.append(f"{STRATEGY_LINKED} ({CONFIRMED}): {why}")
        if reasons:
            scores[team] = dataclasses.replace(official, tier="C", reason="; ".join(reasons))
        else:
            scores[team] = official
    return scores


def shown_reason(result: OfficialResult) -> str:
    """A tier C result's reason as shown: the official reason, with the failed integrity parts
    named after a strategy-linked failure."""

    reason = result.score.reason if result.score is not None else ""
    if STRATEGY_LINKED in reason:
        failed = evaluate.integrity_failures(result)
        if failed:
            reason = reason.replace(STRATEGY_LINKED, f"{STRATEGY_LINKED}: {', '.join(failed)}", 1)
    return reason


def is_ranking(
    results: Mapping[str, OfficialResult],
    near_dup: Callable[[str, str], bool],
    policy: Policy = POLICY,
    *,
    demotions: Mapping[str, str] | None = None,
    clones: Mapping[str, Sequence[str]] | None = None,
    ineligible: Sequence[str] = (),
) -> tuple[list[Score], list[Score]]:
    """``(ranked, finalists)`` of a round's official IS results: R10's tiers and order, then the
    near-duplicate walk for up to ``policy.scoring.finalists`` (``near_dup(team, finalist)``),
    which skips every team of ``clones`` -- a team whose books near-duplicate a reference book or
    a degenerate probe, by the names it matched (``uniqueness.reference_clones``, ruling
    R-REFERENCE-CLONE). The flag never changes a tier or an order: only eligibility."""

    if not results:
        raise RankError("there is nothing to rank")
    strangers = sorted(set(clones or {}) - set(results))
    if strangers:
        raise RankError(f"{strangers} are flagged reference clones but have no result")
    scores = round_scores(results, demotions=demotions)
    ranked = rank(list(scores.values()))
    finalists = select_finalists(
        ranked, near_dup, k=policy.scoring.finalists, ineligible=set(clones or {}) | set(ineligible)
    )
    return ranked, finalists


# --------------------------------------------------------------------------------------------------
# references


def reference_rows(
    store_root: Path, *, expected_store_id: str | None = None, policy: Policy = POLICY
) -> References:
    """The references on the IS window of the IS mount ``store_root``: each reference book run in
    process over the IS Mondays and scored by the engine at every cost multiplier, tiered as a
    team would be (informative only), and BTC buy and hold (no costs, no tier). Every reference
    and degenerate probe is kept as a pair partner too (``books``, R-REFERENCE-CLONE): a team
    whose books near-duplicate one of them is flagged and never a finalist.

    ``expected_store_id`` is the mount the round's official runs read (their scorecards'
    ``store.id``): another mount is refused, so the residual reference never comes from another
    generation than the teams' runs (review M9)."""

    store = CausalStore.open(Path(store_root))
    if expected_store_id is not None and store.id != expected_store_id:
        raise RankError(
            f"{store_root} is the mount {store.id[:12]}, but the round's official runs read "
            f"{str(expected_store_id)[:12]}: the references must be scored on the same mount"
        )
    mondays = list(stage_mondays(Stage.IS))
    fold, ranked = policy.scoring.fold_cost_multiplier, policy.scoring.rank_cost_multiplier
    rows: list[dict[str, object]] = []
    daily: dict[str, pd.Series] = {}
    books: dict[str, tuple[BookStream, pd.Series]] = {}
    for name, book in {**REFERENCES, **PROBES}.items():
        stream = run_in_process(
            book(), store, mondays, limits=policy_limits(), run_seed=policy.runtime.run_seed
        )
        runs, summaries = evaluate_stream(stream, store, stage=Stage.IS)
        books[name] = (stream, runs[fold].daily_returns)
        if name not in REFERENCES:  # a probe: a pair partner only, never a row
            continue
        s1, s2 = summaries[fold], summaries[ranked]
        tiered = score(
            name,
            f"reference:{name}",
            s1,
            s2,
            stage=Stage.IS,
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
            }
        )
    start, end = stage_bounds(Stage.IS)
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
                "fold_sharpes_1x": metrics.fold_sharpes(btc, fold_bounds(Stage.IS)),
                "filled_midnights": filled,
            }
        )
    return References(tuple(strict_json(rows)), daily, books)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------------
# the record


def pipeline(src: Path = kit_build.SRC_ROOT) -> dict[str, object]:
    """The decision pipeline this process runs (ruling R-PIPELINE-FINGERPRINT): the fingerprint
    of ``PIPELINE``'s import closure as loaded (``evaluate.closure_fingerprint``), ``uv.lock``'s
    sha256 and the interpreter's version, with their joint ``fingerprint``. Refused
    (``RankError``) when the sources on disk are not what this process loaded."""

    on_disk, loaded = evaluate.closure_fingerprints(PIPELINE, src)
    if loaded != on_disk:
        raise RankError(
            "ranking code changed: rank again (the decision pipeline on disk is not what this "
            "process loaded)"
        )
    record = {
        "code_sha256": loaded,
        "uv_lock_sha256": evaluate.uv_lock_sha256(src),
        "python": sys.version,
    }
    body = json.dumps(record, sort_keys=True, separators=(",", ":"))
    return {**record, "fingerprint": hashlib.sha256(body.encode()).hexdigest()}


def unresolved_theses(path: Path, round_id: str) -> tuple[str, ...]:
    """Standing thesis flags at the journal head, including for a later research round.

    ``round_id`` identifies the ranking; the registry remains in force across rounds until
    another frozen registry replaces it. Opening a research round never clears its flags.
    """
    from crypto_trade.tournament.v9 import round as rounds
    from crypto_trade.tournament.v9.registry import Registry, RegistryError

    frozen = [r for r in journal_module.read(path) if r.event_type == "registry_frozen"]
    if not frozen:
        return ()
    try:
        return Registry.from_payload(rounds._strip(frozen[-1].payload)).unresolved
    except RegistryError as error:
        raise RankError(f"the standing frozen registry does not rebuild: {error}") from error


def ranking_state(
    journal: Path, current: evaluate.CurrentRound, *, code: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Every input that decides the round's tiers (rulings R-RANK-STATE, R-PIPELINE-FINGERPRINT):
    each current evaluation (its scorecard's sha256 and its evaluator's fingerprint), the critic
    confirmations in force on the current candidates and every rescind of one (by record sha256),
    the unscored teams, the organizer faults repaired before the ranking, ``final``, and the
    decision pipeline that ranks (``code``, :func:`pipeline` when not given)."""

    chosen = {team: item.result.candidate_sha for team, item in current.results.items()}
    rulings = critic.critic_rulings(journal, chosen)
    confirmations = sorted(
        c["record_sha256"] for items in rulings.values() for c in items if not c["rescinded_by"]
    )
    rescinds = sorted(
        c["rescinded_by"]["record_sha256"]
        for items in rulings.values()
        for c in items
        if c["rescinded_by"]
    )
    return strict_json(
        {
            "evaluations": {
                team: {
                    "scorecard_sha256": item.payload.get("scorecard_sha256"),
                    "fingerprint": (item.payload.get("evaluator") or {}).get("fingerprint"),
                }
                for team, item in sorted(current.results.items())
            },
            "unresolved_theses": list(unresolved_theses(journal, current.round_id)),
            "confirmations": confirmations,
            "rescinds": rescinds,
            "unscored": dict(current.unscored),
            "faults": {team: [dict(p) for p in items] for team, items in current.faults.items()},
            "final": current.final,
            "pipeline": dict(code) if code is not None else pipeline(),
        }
    )  # type: ignore[return-value]


def state_digest(state: Mapping[str, object]) -> str:
    """The sha256 of a ``ranking_state``'s canonical JSON."""

    body = json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def check_ranked(journal: Path, current: evaluate.CurrentRound) -> Mapping[str, object]:
    """The round's latest ``is_ranked``, refused (``RankError``) unless it was made on exactly the
    state the round is in now (rulings R-RANK-STATE, R-PIPELINE-FINGERPRINT): other decision
    pipeline code ("ranking code changed: rank again"), a confirmation or a rescind, a
    re-evaluation, a team newly unscored or another ``final`` since the ranking means the round
    is ranked again before anything is published or decided."""

    ranking = latest_ranking(journal, current.round_id)
    if ranking is None:
        raise RankError(f"round {current.round_id} is not ranked: rank it first")
    recorded = (ranking.get("state") or {}).get("pipeline")  # type: ignore[union-attr]
    now = pipeline()
    if not isinstance(recorded, Mapping) or recorded.get("fingerprint") != now["fingerprint"]:
        differ = sorted(
            key
            for key in ("code_sha256", "uv_lock_sha256", "python")
            if not isinstance(recorded, Mapping) or recorded.get(key) != now[key]
        )
        raise RankError(
            f"ranking code changed: rank again (round {current.round_id} was ranked by another "
            f"decision pipeline: {', '.join(differ) or 'fingerprint'})"
        )
    if ranking.get("state_digest") != state_digest(ranking_state(journal, current, code=now)):
        raise RankError(
            f"round {current.round_id}'s ranking state changed since it was ranked (a critic "
            "ruling, an evaluation, an unscored team or the final flag): rank it again"
        )
    return ranking


def ranking_payload(
    round_id: str,
    ranked: Sequence[Score],
    finalists: Sequence[Score],
    *,
    final: bool,
    current: evaluate.CurrentRound | None = None,
    journal: Path | None = None,
    references: Sequence[Mapping[str, object]] = (),
    pairs: Sequence[Mapping[str, object]] = (),
    demotions: Mapping[str, str] | None = None,
    directives: Mapping[str, str] | None = None,
    reference_pairs: Sequence[Mapping[str, object]] = (),
    clones: Mapping[str, Sequence[str]] | None = None,
    policy: Policy = POLICY,
) -> dict[str, object]:
    """The ``is_ranked`` payload (ruling R-RANK-COMPLETE): the whole ranking in order, the
    finalists, every other team of the round and why it is unscored, the organizer faults
    repaired before the ranking, the evaluation each team was ranked on (its scorecard's sha256,
    attempt and candidate) and the evaluator's fingerprint, the references beside it, every pair
    the uniqueness check compared, the demotions applied and the diverge directives the ranking
    warrants; every team-reference pair (``reference_pairs``) and the teams flagged
    ``reference_clone`` with the references or probes they matched (``clones``, ruling
    R-REFERENCE-CLONE: ineligible for a finalist slot). With ``current`` and ``journal`` it also
    records the ranking ``state`` and its
    ``state_digest`` (ruling R-RANK-STATE), which ``check_ranked`` recomputes. After A1, a ranking
    is computed only by A1's evaluator and decision pipeline (``evaluate.a1_code_problems``,
    checked again by :func:`record_ranking`)."""

    if journal is not None:
        moved = evaluate.a1_code_problems(journal_module.read(journal), journal_path=journal)
        if moved:
            raise RankError("A1 does not hold: " + "; ".join(moved))
    blocked = unresolved_theses(journal, round_id) if journal is not None else ()
    if final and set(blocked) & {item.team for item in finalists}:
        raise RankError("unresolved thesis collision: resolve and rerank before finalist selection")
    evaluations = {}
    if current is not None:
        if sorted(current.results) != sorted(item.team for item in ranked):
            raise RankError("the ranking is not of the round's current results")
        evaluations = {
            team: {
                "scorecard_sha256": item.payload.get("scorecard_sha256"),
                "attempt": item.payload.get("attempt"),
                "candidate_sha": item.payload.get("candidate_sha"),
                "carried": (item.payload.get("submission") or {}).get("carried"),
            }
            for team, item in sorted(current.results.items())
        }
    return strict_json(
        {
            "round_id": round_id,
            "final": bool(final),
            "ranked": [item.as_dict() for item in ranked],
            "finalists": [item.team for item in finalists],
            "quorum": len(finalists),
            "unresolved_theses": list(blocked),
            "finalist_target": policy.scoring.finalists,
            "unscored": {} if current is None else dict(current.unscored),
            "faults": {}
            if current is None
            else {team: [dict(p) for p in items] for team, items in current.faults.items()},
            "evaluations": evaluations,
            "fingerprint": None if current is None else current.fingerprint,
            "store_id": None if current is None else current.store_id,
            "references": list(references),
            "pairs": list(pairs),
            "demotions": dict(sorted((demotions or {}).items())),
            "directives": dict(sorted((directives or {}).items())),
            "reference_pairs": list(reference_pairs),
            REFERENCE_CLONES: {
                team: sorted(names) for team, names in sorted((clones or {}).items())
            },
            **_state_fields(journal, current),
        }
    )  # type: ignore[return-value]


def _state_fields(journal: Path | None, current: evaluate.CurrentRound | None) -> dict:
    if journal is None or current is None:
        return {"state": None, "state_digest": None}
    state = ranking_state(journal, current)
    return {"state": state, "state_digest": state_digest(state)}


def latest_ranking(journal: Path, round_id: str) -> Mapping[str, object] | None:
    """The round's latest ``is_ranked`` payload, or ``None``."""

    found = None
    for record in journal_module.read(journal):
        if record.event_type == IS_RANKED and record.payload.get("round_id") == round_id:
            found = record.payload
    return found


def record_ranking(journal: Path, payload: Mapping[str, object]) -> journal_module.Record:
    """Journal a ``ranking_payload`` as ``is_ranked`` -- after A1, only when the evaluator and the
    decision pipeline running are A1's (``evaluate.a1_code_problems``: Task 32 re-review N5)."""

    records = journal_module.read(journal)
    moved = evaluate.a1_code_problems(records, journal_path=journal)
    if moved:
        raise RankError("A1 does not hold: " + "; ".join(moved))
    stale = evaluate.mount_problems(  # R-DATA-AMEND: ranked on the chain's IS mount only
        records, {"the ranking": payload.get("store_id")}, journal_path=journal
    )
    if stale:
        raise RankError("; ".join(stale))
    return journal_module.append(journal, IS_RANKED, payload)


__all__ = [
    "BTC_BENCHMARK",
    "IS_RANKED",
    "PIPELINE",
    "REFERENCE_CLONES",
    "RankError",
    "References",
    "check_ranked",
    "is_ranking",
    "latest_ranking",
    "pipeline",
    "ranking_payload",
    "ranking_state",
    "record_ranking",
    "reference_rows",
    "round_scores",
    "shown_reason",
    "state_digest",
]
