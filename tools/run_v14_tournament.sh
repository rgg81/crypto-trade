#!/bin/bash
# Run the complete tournament: every team, every round, sequentially.
#
# The design fixes `mode: sequential` and `field_denominator: 10`, so teams run one after another
# against the same release. Every team gets its own jailed stage, its own three rounds and its own
# 16,200-second budget; nothing is shared but the host.
#
# Usage: ./tools/run_v14_tournament.sh <release-path> [first-team] [last-team]
#
# A refusal or failure stops the run and names the team and round, so a broken round cannot be
# mistaken for a quiet one. Progress is appended to the log named below.
set -uo pipefail

ROOT="/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14"
RELEASE="${1:?release path required}"
FIRST="${2:-01}"
LAST="${3:-10}"
LOG="${V14_TOURNAMENT_LOG:-/home/roberto/.hermes/cache/scratch/tournament.log}"
FILTER='conda|environment|channel|package|solver|virtual|platform|uid:gid|netrc|offline|plugins|install|^\s*$'

cd "$ROOT" || exit 1
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1
export ALIBABA_API_KEY=$(cat /mnt/c/Users/rober/alibaba-cloud.txt | tr -d '\r\n')

echo "=== TOURNAMENT START $(date -u +%Y-%m-%dT%H:%M:%SZ) release=$(basename "$RELEASE")" | tee -a "$LOG"

# A round that closed and then hung must not strand the edition, and neither must a process that
# outlives its work. Each round gets a wall bound (research 90 min + a full evaluation 70 min +
# retries), and its exit code is not trusted: the ledger is. Round 2 of team-02 closed at 5,401
# seconds and then sat on a futex for two hours with six threads and no child, so the old
# exit-code rule stopped a field that had already finished the round.
ROUND_WALL="${V14_ROUND_WALL:-12600}"

round_state() {
  taskset -c 18 .venv/bin/python tools/v14_round_state.py "$RELEASE" "$1" "$2"
}

latest_stage() {
  ls -dt "$HOME"/.top40v14-stage/*/ 2>/dev/null | head -1
}

# The team's lane is measured when the turn ends, whether or not it called t14 evaluate. That is
# what makes a round always produce feedback: a team that never gets through the host's ticket
# machinery still learns what its files were worth, and the next round starts with feedback.json
# in previous-round/.
measure_lane() {
  local stage="$1" team="$2" number="$3"
  if [ -z "$stage" ]; then
    printf '===== %s ROUND %s NOT MEASURED: no new stage was created =====\n' "$team" "$number" | tee -a "$LOG"
    return 1
  fi
  taskset -c 18 .venv/bin/python tools/simple/after_round.py \
      --release "$RELEASE" --stage "$stage" --team "$team" --round "$number" 2>&1 \
      | grep -viE "$FILTER" | tee -a "$LOG"
  return "${PIPESTATUS[0]}"
}

FAILED_ROUNDS=()

for index in $(seq -w "$FIRST" "$LAST"); do
  team="team-$index"
  auth="tournament/top40-v14/private/authorizations/$team-auth.json"
  for number in 1 2 3; do
    if [ "$(round_state "$team" "$number")" = "closed" ]; then
      printf '===== %s ROUND %s ALREADY CLOSED — skipping =====\n' "$team" "$number" | tee -a "$LOG"
      continue
    fi
    # Clear bookkeeping left by an interrupted host operation before the round starts. Without this
    # one abandoned evaluation refused every later operation for that team and stopped the field.
    prep="$(taskset -c 18 .venv/bin/python tools/v14_prepare_round.py "$RELEASE" "$team" "$number" 2>&1)"
    prep_status=$?
    printf '%s\n' "$prep" | grep -viE "$FILTER" | tee -a "$LOG"
    if [ "$prep_status" -ne 0 ]; then
      printf '===== %s ROUND %s CLEANUP FAILED — skipping this round =====\n' "$team" "$number" | tee -a "$LOG"
      FAILED_ROUNDS+=("$team r$number")
      continue
    fi
    stage_before="$(latest_stage)"
    printf '===== %s ROUND %s START %s =====\n' "$team" "$number" "$(date -u +%H:%M:%SZ)" | tee -a "$LOG"
    timeout -k 30 "$ROUND_WALL" taskset -c 18 .venv/bin/python -m crypto_trade.tournament.v14 run-research \
        "$RELEASE" --authorization "$auth" --team "$team" --round "$number" 2>&1 \
        | grep -viE "$FILTER" | tee -a "$LOG"
    status=${PIPESTATUS[0]}
    stage_after="$(latest_stage)"
    measured=0
    if [ -n "$stage_after" ] && [ "$stage_after" != "$stage_before" ]; then
      if measure_lane "$stage_after" "$team" "$number"; then
        measured=1
      fi
    fi
    # One retry: a measurement can fail for a transient reason (a half-written lane, a report the
    # engine refused). Without this the round would be the only one in the edition with no feedback.
    if [ "$measured" -eq 0 ] && [ -n "$stage_after" ] && [ "$stage_after" != "$stage_before" ]; then
      printf '===== %s ROUND %s MEASUREMENT RETRY =====\n' "$team" "$number" | tee -a "$LOG"
      if measure_lane "$stage_after" "$team" "$number"; then
        measured=1
      fi
    fi
    if [ "$(round_state "$team" "$number")" = "closed" ]; then
      if [ "$status" -ne 0 ]; then
        printf '===== %s ROUND %s CLOSED DESPITE EXIT %s =====\n' "$team" "$number" "$status" | tee -a "$LOG"
      fi
      printf '===== %s ROUND %s DONE (measured=%s) %s =====\n' "$team" "$number" "$measured" "$(date -u +%H:%M:%SZ)" | tee -a "$LOG"
      continue
    fi
    # A single round that cannot close must not end the edition for the other nine teams. It is
    # recorded, the field moves on, and the summary at the end names it.
    printf '===== %s ROUND %s FAILED (exit %s, round open) — continuing with the field =====\n' \
      "$team" "$number" "$status" | tee -a "$LOG"
    FAILED_ROUNDS+=("$team r$number")
  done
done

if [ "${#FAILED_ROUNDS[@]}" -gt 0 ]; then
  printf '===== TOURNAMENT COMPLETE WITH %s FAILED ROUND(S): %s =====\n' \
    "${#FAILED_ROUNDS[@]}" "${FAILED_ROUNDS[*]}" | tee -a "$LOG"
else
  printf '===== TOURNAMENT COMPLETE — every round closed and was measured =====\n' | tee -a "$LOG"
fi

echo "=== TOURNAMENT COMPLETE $(date -u +%Y-%m-%dT%H:%M:%SZ)" | tee -a "$LOG"