#!/bin/bash
# Keep the V14 edition running until every team's every round is closed and measured.
#
# The coordinator is a long chain of model turns and engine runs; anything can end it early (a
# provider outage, a kill, a machine suspend). Because the runner skips rounds that are already
# closed in the ledger, restarting costs only the round that was in flight — so the right response to
# a dead coordinator is simply to start it again, not to wait for a human.
#
# Usage: ./tools/v14_supervise.sh <release> [first-team] [last-team]
set -uo pipefail

ROOT="/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16"
RELEASE="${1:?release path required}"
FIRST="${2:-01}"
LAST="${3:-10}"
LOG="${V14_SUPERVISOR_LOG:-/home/roberto/.hermes/cache/scratch/supervisor-v16.log}"
MAX_RESTARTS="${V14_MAX_RESTARTS:-40}"

cd "$ROOT" || exit 1

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$LOG"; }

rounds_closed() {
  taskset -c 18 .venv/bin/python tools/v16_round_state.py "$RELEASE" "$1" "$2" | grep -qx closed
}

remaining() {
  local team number
  for index in $(seq -w "$FIRST" "$LAST"); do
    team="team-$index"
    for number in 1 2 3; do
      if ! rounds_closed "$team" "$number"; then echo "$team r$number"; fi
    done
  done
}

coordinator_alive() {
  ps -eo cmd | grep -q "[r]un_v16_tournament.sh"
}

restarts=0
log "supervisor start release=$(basename "$RELEASE") teams=$FIRST..$LAST"

while true; do
  pending="$(remaining)"
  if [ -z "$pending" ]; then
    log "every round is closed; producing the final table"
    taskset -c 18 .venv/bin/python tools/simple/report_v16.py --release "$RELEASE" 2>&1 | tee -a "$LOG"
    log "running the signal test on every team's best gate-passing book"
    taskset -c 18 .venv/bin/python tools/simple/deep_dive_v16.py --release "$RELEASE" --all-passing 2>&1 \
      | grep -viE "conda|environment|channel|package|solver|virtual|platform|uid:gid|netrc|offline|plugins|install|^\s*$" \
      | tee -a "$LOG"
    log "writing the final review document"
    taskset -c 18 .venv/bin/python tools/simple/final_report_v16.py --release "$RELEASE" 2>&1 | tail -5 | tee -a "$LOG"
    # A closed round without a measurement has no feedback; say so rather than assume it exists.
    missing=""
    while read -r who which; do
      if [ ! -f "$RELEASE/simple/$who-r$which/report.json" ]; then missing="$missing $who r$which"; fi
    done < <(for i in $(seq -w "$FIRST" "$LAST"); do for n in 1 2 3; do echo "team-$i $n"; done; done)
    if [ -n "$missing" ]; then
      log "WARNING rounds closed without a measurement:$missing"
    else
      log "every closed round has a measurement"
    fi
    log "supervisor done after $restarts restart(s)"
    exit 0
  fi

  if coordinator_alive; then
    sleep 120
    continue
  fi

  if [ "$restarts" -ge "$MAX_RESTARTS" ]; then
    log "giving up after $restarts restarts; still pending: $(echo "$pending" | tr '\n' ' ')"
    exit 1
  fi
  restarts=$((restarts + 1))
  log "coordinator is not running; restart #$restarts (pending: $(echo "$pending" | tr '\n' ' '))"
  ./tools/run_v16_tournament.sh "$RELEASE" "$FIRST" "$LAST" >>"$LOG" 2>&1
  log "coordinator exited with status $?"
done