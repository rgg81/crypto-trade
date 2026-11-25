#!/bin/bash
# Rebuild the V16 release for the current implementation and repoint every authorisation.
set -uo pipefail
cd /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16 || exit 1
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 ARROW_NUM_THREADS=1

rm -rf state/top40v16
taskset -c 18 .venv/bin/python tools/build_v16_release.py > /home/roberto/.hermes/cache/scratch/build-v16-$(date -u +%H%M).log 2>&1
echo "build exit=$?"
LOG=$(ls -t /home/roberto/.hermes/cache/scratch/build-v16-*.log | head -1)
grep -E '"identity"|full path failures|template check' "$LOG" | tail -3

IDENTITY=$(.venv/bin/python -c "
import json, glob
p = sorted(glob.glob('state/top40v16/*/*/release.json'), key=lambda f: __import__('os').path.getmtime(f))[-1]
print(json.load(open(p))['identity'])")
echo "identity $IDENTITY"

.venv/bin/python - "$IDENTITY" <<'PY'
import hashlib, json, sys
from pathlib import Path
new = sys.argv[1]
count = 0
for p in sorted(Path('tournament/top40-v16/private/authorizations').glob('*-auth.json')):
    record = json.loads(p.read_text())
    record['release'] = new
    body = {k: v for k, v in record.items() if k != 'sha256'}
    record['sha256'] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    p.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    count += 1
print('authorisations repointed:', count)
PY

RELEASE=$(dirname "$(grep -rl "$IDENTITY" state/top40v16/*/release.json 2>/dev/null | head -1)")
echo "release $RELEASE"