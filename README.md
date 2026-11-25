# Top 40 V27 — tournament improvement workspace

A clean base for designing the next edition of the blind crypto-portfolio tournament. It carries the
reusable infrastructure and the lessons learned; it carries **no team data** (no submissions, learned
state, raw returns, paper desks, market-store generations, or launch authorizations).

## Where to start

1. `AGENTS.md` — workspace scope and the rules carried forward.
2. `tournament/top40-v16/NEXT-EDITION.md` — the improvement plan. Section 2 is the spine:
   - **2.1** all-weather performance: regime-conditional evaluation and a risk budget in place of the
     hard neutrality cap (the V16 gates structurally forbade rally participation);
   - **2.2** spend the clock on research: fast feedback, cached deterministic prefix, decoupled
     calibration;
   - **2.3** avoid bugs by construction: one implementation per invariant, accessor-level acceptance,
     compute-then-judge ordering, no stubs.
3. `tournament/top40-v16/private/DIARY.md`, `V17-IMPROVEMENTS.md` — provenance and earlier lessons.

## Layout

- `src/crypto_trade/tournament/` — engine (`v9`) and edition logic (`v16`, depends on `v9`/`v10`);
  older namespaces kept as reference.
- `tools/` — data append, paper continuation, calibration/release builders, measurement, reporting.
- `tests/tournament/` — tournament test suite.
- `tournament/top40-v16/` — current edition design, participant docs, strategy template, lessons.
- `tournament/top40-v14/`, `top40-v9/` — historical design docs (team artifacts excluded).
- `state/` — empty; edition artifacts go here at run time.

## Setup

```bash
uv sync            # create the locked Python 3.13 environment
uv run pytest tests/tournament -q
```

Use one numerical-library thread and the assigned CPU only. This is a design workspace, not a launched
tournament; nothing here is launch authority. See `AGENTS.md` before any future run.