#!/usr/bin/env bash
# Rebuild the extended generation with the edition's own universe rule, then re-derive the whole
# binding chain: design -> calibration -> kit -> release -> catch-up measurement -> paper desks.
set -uo pipefail
cd /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16 || exit 1
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
       NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 ARROW_NUM_THREADS=1
PY=.venv/bin/python
RUN="taskset -c 18 $PY"

log() { echo "== $*"; }
fail() { echo "FAILED: $*"; exit 1; }

log "extend the frozen generation with the edition universe rule"
chmod -R u+w data/top40v16/generations/45b06abc* 2>/dev/null
rm -rf data/top40v16/generations/45b06abc* data/top40v16/generations/.extend-*
$RUN tools/extend_generation.py \
  --generation data/top40v16/generations/b5e0ca863d20eb52ef6654de7300564cc06416c467407da5a435049dce2a7549 \
  --out-root data/top40v16/generations \
  --end 2026-11-24T00:00:00Z > /home/roberto/.hermes/cache/scratch/ext-universe.log 2>&1 || fail "extend"
NEW=$(grep -o 'extended generation [a-f0-9]\{64\}' /home/roberto/.hermes/cache/scratch/ext-universe.log | awk '{print $3}')
[ -n "$NEW" ] || fail "no generation id"
echo "generation $NEW"

log "rebind the design"
$PY - "$NEW" <<'PY' || exit 1
import json, sys
from pathlib import Path
new = sys.argv[1]
p = Path('tournament/top40-v16/design.json'); d = json.loads(p.read_text())
d['data']['identity'] = new
for entry in d['data']['prior_exposure']:
    if entry.get('period', {}).get('start') == '2026-10-26T00:00:00Z':
        entry['evidence'] = new
p.write_text(json.dumps(d, indent=2, sort_keys=True) + '\n')
print('design names', new[:12])
PY

log "calibrate"
rm -rf tournament/top40-v16/private/calibration-v16
$RUN tools/calibrate_v16.py > /home/roberto/.hermes/cache/scratch/cal-u.log 2>&1 || fail "calibrate"
H=$(sha256sum tournament/top40-v16/private/calibration-v16/binding.json | cut -d' ' -f1)
$PY -c "
import json
from pathlib import Path
p=Path('tournament/top40-v16/design.json'); d=json.loads(p.read_text())
d['calibration']=d['evidence_policy']['calibration']='$H'
p.write_text(json.dumps(d, indent=2, sort_keys=True)+'\n')" || fail "rebind"
echo "binding $H"

log "kit and release"
rm -rf tournament/top40-v16/private/kit-v16
$RUN -m crypto_trade.tournament.v16 kit-build --out tournament/top40-v16/private/kit-v16 \
  tournament/top40-v16/design.json > /home/roberto/.hermes/cache/scratch/kit-u.log 2>&1 || fail "kit"
$RUN tools/build_v16_release.py > /home/roberto/.hermes/cache/scratch/build-u.log 2>&1
grep -E '"identity"|full path failures|template check|failed' /home/roberto/.hermes/cache/scratch/build-u.log | tail -3
RELEASE=$(grep -oE '"identity": "[a-f0-9]{64}"' /home/roberto/.hermes/cache/scratch/build-u.log | head -1 | cut -d'"' -f4)
[ -n "$RELEASE" ] || fail "no release"
[ -d "$(ls -dt state/top40v16/*/$RELEASE | head -1)" ] || fail "release directory missing"
grep -q 'template check: PASSED' /home/roberto/.hermes/cache/scratch/build-u.log || fail "template check"
echo "release $RELEASE"

log "measure the four books on the corrected catch-up"
R=$(ls -dt state/top40v16/*/$RELEASE | head -1)
OLD=$(ls -dt state/top40v16/*/60203dac* | head -1)
$RUN tools/simple/holdout_field_v16.py --release "$R" --phase catchup \
  --candidates "$OLD/deep-dive/candidates.json" --books-from "$OLD" \
  > /home/roberto/.hermes/cache/scratch/catchup-u.log 2>&1 || fail "measure"
grep -viE "conda|environment|channel|package|solver|virtual|platform|uid|netrc|offline|plugins|install|^ *$" \
  /home/roberto/.hermes/cache/scratch/catchup-u.log | tail -6

log "reset and re-seed the paper desks"
chmod -R u+w state/top40v16/paper 2>/dev/null
rm -rf state/top40v16/paper
$RUN tools/paper_v16.py prepare --release "$R" --books-from "$OLD" --teams 01,05,06,08 \
  > /home/roberto/.hermes/cache/scratch/paper-prepare-u.log 2>&1 || fail "prepare"
tail -3 /home/roberto/.hermes/cache/scratch/paper-prepare-u.log
$RUN tools/paper_v16.py cycle > /home/roberto/.hermes/cache/scratch/paper-cycle-u.log 2>&1 || fail "paper cycle"
grep -viE "conda|environment|channel|package|solver|virtual|platform|uid|netrc|offline|plugins|install|^ *$" \
  /home/roberto/.hermes/cache/scratch/paper-cycle-u.log | tail -6
echo "DONE release=$RELEASE generation=$NEW"