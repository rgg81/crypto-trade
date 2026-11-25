# Top 40 V9 infrastructure

This directory retains reusable design, policy, prompts, schema and configuration examples.
The runtime is under `src/crypto_trade/tournament/v9`; its synthetic verification is under
`tests/tournament/v9`. Market data, team submissions, research results, execution roots and
old readiness registries have been removed from the worktree at the user's request.

The private planning directory retains only the organizer postmortem and V10 startup plan.
They are excluded from Git and participant exports. A compact historical audit is held outside
this checkout; its producer records do not certify a new edition or recreate deleted bulk data.

Use the locked local Python 3.13 environment on CPU 18, with numeric threads one:

```bash
taskset -c 18 env OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  PYTHONPATH=src .venv/bin/python -B -m crypto_trade.tournament.v9.cli --help
```

`organizer.example.json` is a template, not a runnable activation configuration. New execution
requires separate edition roots, verified data/windows, clean kits/jails and current evidence.
Do not run inherited V8 commands or install its service templates.

See [design](DESIGN.md), [coverage](REQUIREMENTS.md), [implementation](IMPLEMENTATION.md) and
[verification boundary](VERIFICATION.md). The startup plan is a proposal, not an implemented
15-minute launcher or a measured startup result.
