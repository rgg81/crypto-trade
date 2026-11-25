#!/bin/bash
# Run rounds 1, 2 and 3 on ONE release, with no rebuild between them.
#
# This is the continuity test: round N+1 is admitted only if round N closed, no token
# reservations are held, and the cumulative 16,200 s budget still has room. Any refusal stops
# the series and leaves the exact error in the log rather than starting another round.
set -uo pipefail

ROOT="/home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v14"
RELEASE="$1"
AUTH="tournament/top40-v14/private/authorizations/team-01-auth.json"

cd "$ROOT" || exit 1
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1
export ALIBABA_API_KEY=$(cat /mnt/c/Users/rober/alibaba-cloud.txt | tr -d '\r\n')

for number in 1 2 3; do
  echo "===== ROUND $number START $(date -u +%H:%M:%SZ) ====="
  if ! taskset -c 18 .venv/bin/python -m crypto_trade.tournament.v14 run-research \
      "$RELEASE" --authorization "$AUTH" --team team-01 --round "$number" 2>&1 \
      | grep -viE "conda|environment|channel|package|solver|virtual|platform|uid:gid|netrc|offline|report|plugins|install|^\s*$"; then
    echo "===== ROUND $number REFUSED OR FAILED ====="
    exit 1
  fi
  echo "===== ROUND $number DONE $(date -u +%H:%M:%SZ) ====="
done

echo "===== SERIES COMPLETE ====="