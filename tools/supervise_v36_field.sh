#!/bin/bash
# Supervise the V36 field runner against silent host kills.
#
# Evidence for this wrapper: on 2026-12-04 the detached runner died between probe cycles with no
# log line while dmesg recorded "fork rejected by pids controller" bursts in sibling projects'
# cgroups — a WSL user-slice process limit reaping processes under load. The runner itself is
# idempotent (closed rounds are skipped; preflight holds when the gateway is down), so a restart
# after a kill is safe; a DESIGNED stop is not restarted:
#   exit 0  = every round closed ("TOURNAMENT COMPLETE")          -> stop
#   exit 1  = gateway past its wait budget / fast-close breaker   -> stop
#   anything else (e.g. 137 = SIGKILL from the pids controller)   -> wait 5 min, run again
#
# Usage: ./tools/supervise_v36_field.sh <release-path> [max-restarts] [first-team] [last-team]
set -uo pipefail

RELEASE="${1:?release path required}"
MAX_RESTARTS="${2:-20}"
FIRST="${3:-01}"
LAST="${4:-12}"
LOG="/home/roberto/.hermes/cache/scratch/tournament-v36-relaunch.log"
STOP_MARKER="${TMPDIR:-/tmp}/v36-field-designed-stop"

# A designed stop (gateway budget exhausted / fast-close breaker) is terminal for this
# supervisor: without the marker, systemd's Restart=always would relaunch the runner every
# 300s and cascade one burned round per cycle through the whole pending range.
if [ -f "$STOP_MARKER" ]; then
  echo "===== SUPERVISOR: designed-stop marker present — staying down (remove $STOP_MARKER to relaunch) =====" | tee -a "$LOG"
  exit 0
fi

restarts=0
while true; do
  V36_PREFLIGHT_BUDGET="${V36_PREFLIGHT_BUDGET:-86400}" \
    ./tools/run_v36_tournament.sh "$RELEASE" "$FIRST" "$LAST"
  status=$?
  case "$status" in
    0)
      echo "===== SUPERVISOR: field completed (exit 0) — no restart =====" | tee -a "$LOG"
      exit 0
      ;;
    1)
      touch "$STOP_MARKER"
      echo "===== SUPERVISOR: designed stop (exit 1) — marker set, no restart =====" | tee -a "$LOG"
      exit 1
      ;;
    *)
      restarts=$((restarts + 1))
      if [ "$restarts" -gt "$MAX_RESTARTS" ]; then
        echo "===== SUPERVISOR: restart budget exhausted ($MAX_RESTARTS) — giving up =====" | tee -a "$LOG"
        exit 1
      fi
      echo "===== SUPERVISOR: runner died with exit $status (likely a host kill) — restart $restarts/$MAX_RESTARTS in 300s $(date -u +%H:%M:%SZ) =====" | tee -a "$LOG"
      sleep 300
      ;;
  esac
done
