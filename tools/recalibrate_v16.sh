#!/bin/bash
# Recalibrate, rebind, rebuild and repoint. Run this after any edit to a producer source
# (calibration.py, generalization.py, qualification.py, evidence.py): the calibration binding
# covers those files, so a release built from edited producers fails verification with
# "release calibration must bind the exact frozen criteria and current host producer".
set -uo pipefail
cd /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16 || exit 1
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 ARROW_NUM_THREADS=1
STAMP=$(date -u +%H%M)
SCRATCH=/home/roberto/.hermes/cache/scratch

rm -rf tournament/top40-v16/private/calibration-v16 state/top40v16
taskset -c 18 .venv/bin/python tools/calibrate_v16.py > "$SCRATCH/calibrate-v16-$STAMP.log" 2>&1
echo "calibrate exit=$?"
grep -E "^plan:|^binding" "$SCRATCH/calibrate-v16-$STAMP.log" | tail -2

H=$(sha256sum tournament/top40-v16/private/calibration-v16/binding.json | cut -d' ' -f1)
echo "binding $H"
.venv/bin/python -c "
import json
from pathlib import Path
p = Path('tournament/top40-v16/design.json'); d = json.loads(p.read_text())
d['calibration'] = d['evidence_policy']['calibration'] = '$H'
p.write_text(json.dumps(d, indent=2, sort_keys=True) + '\n')
print('design rebound')"

# The kit embeds the design hash, so a design change invalidates the shipped kit and the round
# refuses to start with "participant kit differs from the frozen rules". Rebuild it here.
rm -rf tournament/top40-v16/private/kit-v16
taskset -c 18 .venv/bin/python -m crypto_trade.tournament.v16 kit-build \
    --out tournament/top40-v16/private/kit-v16 tournament/top40-v16/design.json \
    > "$SCRATCH/kit-v16-$STAMP.log" 2>&1
echo "kit exit=$?"

taskset -c 18 .venv/bin/python tools/build_v16_release.py > "$SCRATCH/build-v16-$STAMP.log" 2>&1
echo "build exit=$?"
grep -E '"identity"|full path failures|template check|failed' "$SCRATCH/build-v16-$STAMP.log" | tail -4

.venv/bin/python - "$H" <<'PY'
import hashlib, json, sys
from pathlib import Path
binding = sys.argv[1]
releases = sorted(Path('state/top40v16').glob('*/*/release.json'), key=lambda p: p.stat().st_mtime)
identity = json.loads(releases[-1].read_text())['identity']
n = 0
for p in sorted(Path('tournament/top40-v16/private/authorizations').glob('*-auth.json')):
    record = json.loads(p.read_text())
    record['release'] = identity
    body = {k: v for k, v in record.items() if k != 'sha256'}
    record['sha256'] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    p.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    n += 1
print('identity', identity)
print('authorisations repointed:', n)
print('release', releases[-1].parent)
PY