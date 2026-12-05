#!/bin/bash
# Run the complete V36 tournament: twelve teams, three rounds each, sequentially.
#
# The design fixes `mode: sequential` and `field_denominator: 12`, so teams run one after another
# against the same release. Every team gets its own jailed stage, its own three rounds and its own
# research clock. Round 1 of the edition shipped with a neutral template that already clears the
# gates, so a team that changes nothing still produces a measured, comparable book.
#
# Usage: ./tools/run_v36_tournament.sh <release-path> [first-team] [last-team]
set -uo pipefail

ROOT="/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v36"
RELEASE="${1:?release path required}"
FIRST="${2:-01}"
LAST="${3:-12}"
LOG="${V36_TOURNAMENT_LOG:-/home/roberto/.hermes/cache/scratch/tournament-v36.log}"
FILTER='conda|environment|channel|package|solver|virtual|platform|uid:gid|netrc|offline|plugins|install|^\s*$'

cd "$ROOT" || exit 1
# One runner per edition. Two directors over the same ledger produce rounds that fail with
# "earlier rounds must remain present and closed", which looks like a data fault and is really a
# second director racing the first.
exec 9>"${TMPDIR:-/tmp}/top40v36-runner.lock"
if ! flock -n 9; then
  echo "another V36 runner holds the lock; exiting" >&2
  exit 0
fi
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1
export NVIDIA_API_KEY=$(cat /home/roberto/.nvidia_api_key | tr -d '\r\n')

echo "=== TOURNAMENT START $(date -u +%Y-%m-%dT%H:%M:%SZ) release=$(basename "$RELEASE")" | tee -a "$LOG"

ROUND_WALL="${V36_ROUND_WALL:-12600}"
# Default is the edition's own module. Teams 11-12 need two research scopes that the source is
# missing; the patched launcher supplies them without touching the hashed implementation.
RESEARCH_ENTRY="${V36_RESEARCH_ENTRY:--m crypto_trade.tournament.v36}"

round_state() {
  taskset -c 18 .venv/bin/python tools/v36_round_state.py "$RELEASE" "$1" "$2"
}

latest_stage() {
  ls -dt "$HOME"/.top40v36-stage/*/ 2>/dev/null | head -1
}

measure_lane() {
  local stage="$1" team="$2" number="$3"
  # The round map names the stage the round actually used. "Newest directory" is not the same
  # thing: a resumed attempt creates a second, empty stage, and measuring that one reports "the
  # lane has no strategy.py" while the team's work sits in the earlier lane. Prefer the map when
  # its lane actually holds a strategy.
  local mapped
  mapped="$(taskset -c 18 .venv/bin/python - "$RELEASE" "$number" "$team" <<'PYEOF'
import json, sys
from pathlib import Path
release, number, team = sys.argv[1], sys.argv[2], sys.argv[3]
path = Path(release) / "native-stages" / f"{number}.json"
try:
    stage = json.loads(path.read_text())["stages"].get(team, {}).get("stage", "")
except Exception:
    stage = ""
print(stage if stage and (Path(stage) / "lane" / "strategy.py").is_file() else "")
PYEOF
)"
  if [ -n "$mapped" ]; then stage="$mapped"; fi
  if [ -z "$stage" ]; then
    printf '===== %s ROUND %s NOT MEASURED: no new stage was created =====\n' "$team" "$number" | tee -a "$LOG"
    return 1
  fi
  taskset -c 18 .venv/bin/python tools/simple/after_round_v36.py \
      --release "$RELEASE" --stage "$stage" --team "$team" --round "$number" 2>&1 \
      | grep -viE "$FILTER" | tee -a "$LOG"
  return "${PIPESTATUS[0]}"
}

FAILED_ROUNDS=()

# The 2026-12-03 collapse: a ~30-minute gateway outage made every round's first turn fail (the
# relay wraps upstream failures as 503 to codex), each round closed organizer_recovery_required in
# ~50 seconds, and the runner cascaded through 33 empty rounds. Two guards, proven against that
# failure: a gateway preflight before every round (never spend a round into a dead gateway), and a
# fast-close breaker (a round that closes in under 5 minutes on a recovery state is never a
# research outcome — stop the field instead of walking it into the same wall).
PREFLIGHT_WAIT="${V36_PREFLIGHT_WAIT:-60}"
PREFLIGHT_BUDGET="${V36_PREFLIGHT_BUDGET:-7200}"

gateway_wait() {
  waited=0
  until taskset -c 18 .venv/bin/python tools/v36_gateway_probe.py "$RELEASE" "$team"; do
    if [ "$waited" -ge "$PREFLIGHT_BUDGET" ]; then
      printf '===== GATEWAY DOWN for %ss — STOPPING THE FIELD (probe: tools/v36_gateway_probe.py) =====\n' \
        "$waited" | tee -a "$LOG"
      exit 1
    fi
    printf '===== gateway probe failed — waiting %ss (%ss of %ss spent) %s =====\n' \
      "$PREFLIGHT_WAIT" "$waited" "$PREFLIGHT_BUDGET" "$(date -u +%H:%M:%SZ)" | tee -a "$LOG"
    sleep "$PREFLIGHT_WAIT"
    waited=$((waited + PREFLIGHT_WAIT))
  done
}

round_verdict() {
  # $1 = per-round capture file, $2 = team. Prints "close_status measured" parsed from the round's
  # own records (the runner's old exit-code-based measured flag reported measured=1 for empty
  # lanes; the JSON is the truth). The coordinator prints pretty-printed JSON blocks, so this
  # sweeps balanced objects rather than trusting lines.
  taskset -c 18 .venv/bin/python - "$1" "$2" <<'PYEOF'
import json, sys
capture, team = sys.argv[1], sys.argv[2]
status, measured = "unknown", ""
decoder = json.JSONDecoder()
try:
    text = open(capture, encoding="utf-8", errors="replace").read()
except OSError:
    text = ""
index = 0
while True:
    start = text.find("{", index)
    if start < 0:
        break
    try:
        record, end = decoder.raw_decode(text, start)
    except ValueError:
        index = start + 1
        continue
    index = end
    if not isinstance(record, dict):
        continue
    if record.get("team") == team and "measured" in record:
        value = record.get("measured")
        measured = {True: "1", False: "0"}.get(value, str(value))
    for value in record.values():
        if isinstance(value, dict) and value.get("status") in (
            "organizer_recovery_required", "retry_limit_reached", "closed", "completed",
        ):
            status = value["status"]
print(f"{status} {measured or '0'}")
PYEOF
}

for index in $(seq -w "$FIRST" "$LAST"); do
  team="team-$index"
  auth="tournament/top40-v36/private/authorizations/$team-auth.json"
  for number in 1 2 3; do
    if [ "$(round_state "$team" "$number")" = "closed" ]; then
      printf '===== %s ROUND %s ALREADY CLOSED — skipping =====\n' "$team" "$number" | tee -a "$LOG"
      continue
    fi
    gateway_wait
    prep="$(taskset -c 18 .venv/bin/python tools/v36_prepare_round.py "$RELEASE" "$team" "$number" 2>&1)"
    prep_status=$?
    printf '%s\n' "$prep" | grep -viE "$FILTER" | tee -a "$LOG"
    if [ "$prep_status" -ne 0 ]; then
      printf '===== %s ROUND %s CLEANUP FAILED — skipping this round =====\n' "$team" "$number" | tee -a "$LOG"
      FAILED_ROUNDS+=("$team r$number")
      continue
    fi
    stage_before="$(latest_stage)"
    round_started=$(date -u +%s)
    round_capture="${TMPDIR:-/tmp}/top40v36-round-$team-$number.json"
    : > "$round_capture"
    printf '===== %s ROUND %s START %s =====\n' "$team" "$number" "$(date -u +%H:%M:%SZ)" | tee -a "$LOG"
    timeout -k 30 "$ROUND_WALL" taskset -c 18 .venv/bin/python $RESEARCH_ENTRY run-research \
        "$RELEASE" --authorization "$auth" --team "$team" --round "$number" 2>&1 \
        | grep -viE "$FILTER" | tee "$round_capture" | tee -a "$LOG"
    status=${PIPESTATUS[0]}
    stage_after="$(latest_stage)"
    measured=0
    if [ -n "$stage_after" ] && [ "$stage_after" != "$stage_before" ]; then
      if measure_lane "$stage_after" "$team" "$number"; then
        measured=1
      fi
    fi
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
      verdict="$(round_verdict "$round_capture" "$team")"
      close_status="${verdict%% *}"
      round_seconds=$(( $(date -u +%s) - round_started ))
      if [ "$round_seconds" -lt 300 ] && [ "$close_status" != "unknown" ] \
         && [ "$close_status" != "closed" ] && [ "$close_status" != "completed" ]; then
        printf '===== FAST-CLOSE BREAKER: %s ROUND %s closed in %ss with %s — STOPPING THE FIELD =====\n' \
          "$team" "$number" "$round_seconds" "$close_status" | tee -a "$LOG"
        exit 1
      fi
      printf '===== %s ROUND %s DONE (measured=%s, close=%s) %s =====\n' \
        "$team" "$number" "${verdict##* }" "$close_status" "$(date -u +%H:%M:%SZ)" | tee -a "$LOG"
      continue
    fi
    printf '===== %s ROUND %s FAILED (exit %s, round open) — continuing with the field =====\n' \
      "$team" "$number" "$status" | tee -a "$LOG"
    FAILED_ROUNDS+=("$team r$number")
  done
done

if [ "${#FAILED_ROUNDS[@]}" -gt 0 ]; then
  printf '===== TOURNAMENT COMPLETE WITH %s FAILED ROUND(S): %s =====\n' \
    "${#FAILED_ROUNDS[@]}" "${FAILED_ROUNDS[*]}" | tee -a "$LOG"
else
  printf '===== TOURNAMENT COMPLETE: every round closed =====\n' | tee -a "$LOG"
fi