#!/usr/bin/env bash
# Trim this worktree to what the paper desks and the next edition actually need.
#
# Kept:
#   data/top40v16/generations/b5e0ca86...  the frozen V16 generation the field's release binds
#   data/top40v16/generations/3766c1c6...  the extended generation the paper desks run on
#   state/top40v16/0b6b436c.../4afb55f4... the live release: design, kit, calibration, catch-up reports
#   state/top40v16/c3cbe39c.../60203dac... the qualifying field: the exact judged bundles the desks continue
#                                          (deleted by the first run of this script; the desks now read
#                                           their configuration from their own snapshot sidecar)
#   state/top40v16/paper/                 the desks: store copy, snapshots, cycles, receipts
#   src, tools, tests, tournament/top40-v16 (design, kit source, calibration binding, evidence)
#
# Removed:
#   data/top40v16/stress-cache            a cache, rebuilt on demand (35 GB)
#   18 superseded generations             every generation not named above
#   state/top40v16/c694119f...            the withdrawn catch-up release (de55f26a)
set -uo pipefail
cd /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16 || exit 1

KEEP_GEN=(
  b5e0ca863d20eb52ef6654de7300564cc06416c467407da5a435049dce2a7549
  3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0
)
# Both release roots are load-bearing: the live one carries the desks' qualification reports, and
# the qualifying field carries the exact judged bundles they continue. Removing the second is what
# this script got wrong on its first run.
KEEP_STATE=(
  0b6b436c8919fe8c01309ed9f4073aefe4056ad554df17509fc033e240ace14b
  c3cbe39ce10334e28060f0874367838e14f9acd4a19a9a55428eace9cbe1b1dc
)

echo "before: $(df -h . | awk 'NR==2 {print $4" free"}')   data=$(du -sh data | cut -f1)  state=$(du -sh state | cut -f1)"

echo "== stress cache"
if [ -d data/top40v16/stress-cache ]; then
  chmod -R u+w data/top40v16/stress-cache
  rm -rf data/top40v16/stress-cache
fi

echo "== superseded generations"
for path in data/top40v16/generations/*/; do
  name=$(basename "$path")
  keep=no
  for wanted in "${KEEP_GEN[@]}"; do [ "$name" = "$wanted" ] && keep=yes; done
  if [ "$keep" = no ]; then
    chmod -R u+w "$path" 2>/dev/null
    rm -rf "$path"
    echo "  removed ${name:0:12}"
  fi
done

echo "== withdrawn release"
for path in state/top40v16/*/; do
  name=$(basename "$path")
  keep=no
  for wanted in "${KEEP_STATE[@]}"; do [ "$name" = "$wanted" ] && keep=yes; done
  [ "$name" = paper ] && keep=yes
  if [ "$keep" = no ]; then
    chmod -R u+w "$path" 2>/dev/null
    rm -rf "$path"
    echo "  removed ${name:0:12}"
  fi
done

echo "== stray working copies"
chmod -R u+w data/top40v16/generations/.extend-* 2>/dev/null
rm -rf data/top40v16/generations/.extend-* state/top40v16/paper/store/.extend-* 2>/dev/null

echo "after:  $(df -h . | awk 'NR==2 {print $4" free"}')   data=$(du -sh data | cut -f1)  state=$(du -sh state | cut -f1)"
echo "kept generations:"; ls data/top40v16/generations | cut -c1-12 | sed 's/^/  /'
echo "kept state:"; ls state/top40v16 | cut -c1-12 | sed 's/^/  /'