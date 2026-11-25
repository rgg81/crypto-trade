#!/bin/bash
# Calibrate, build, and measure the neutral template end to end.
set -uo pipefail
cd /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v16 || exit 1
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 ARROW_NUM_THREADS=1

rm -rf tournament/top40-v16/private/calibration-v16 state/top40v16
taskset -c 18 .venv/bin/python tools/calibrate_v16.py > /home/roberto/.hermes/cache/scratch/feas-cal.log 2>&1
echo "calibrate exit=$?"
H=$(sha256sum tournament/top40-v16/private/calibration-v16/binding.json | cut -d' ' -f1)
echo "binding $H"
.venv/bin/python -c "
import json
from pathlib import Path
p = Path('tournament/top40-v16/design.json'); d = json.loads(p.read_text())
d['calibration'] = d['evidence_policy']['calibration'] = '$H'
p.write_text(json.dumps(d, indent=2, sort_keys=True) + '\n')
print('design rebound')"

taskset -c 18 .venv/bin/python tools/build_v16_release.py > /home/roberto/.hermes/cache/scratch/feas-build.log 2>&1
echo "build exit=$?"

R=$(ls -dt state/top40v16/*/*/ 2>/dev/null | grep -v template-check | head -1)
echo "release $R"
rm -rf tournament/top40-v16/private/feasibility/run-training
taskset -c 18 .venv/bin/python tools/measure_v16.py --release "$R" \
  --lane tournament/top40-v16/private/feasibility \
  --out tournament/top40-v16/private/feasibility/run-training --phase training \
  > /home/roberto/.hermes/cache/scratch/feas-measure.log 2>&1
echo "measure exit=$?"

.venv/bin/python -c "
import json, sys
sys.path.insert(0, 'tools')
from measure_v16 import summarise
path = 'tournament/top40-v16/private/feasibility/run-training/report.json'
d = json.load(open(path))
for name, sc in d['scenarios'].items():
    fp = sc['full_path']
    gates = (fp.get('gates') or {})
    print(name, 'sharpe', round(fp['net_sharpe'], 2) if fp.get('net_sharpe') else None,
          'dd', round(fp['maximum_hourly_drawdown'] * 100, 2),
          '| breadth', round(fp.get('mean_effective_breadth') or 0, 2),
          'net', round(fp.get('maximum_declared_net_exposure') or 0, 4),
          'beta', round(fp.get('market_beta') or 0, 3))
    print('   failures:', gates.get('failures'))
"