# Top 40 V36 organizer workspace

This worktree is the clean base for designing and preparing the next edition. It carries the
reusable tournament infrastructure and the accumulated lessons, and **no team data**: no team
submissions, selected parameter sets, learned state, accounts, raw return series, paper desks,
market-store generations, or launch authorizations were imported. `state/` starts empty.

Start here:
- `tournament/top40-v16/NEXT-EDITION.md` — the current improvement plan. **Section 3 is the spine:**
  the V27 reflection on why no book generalized, and the seven priorities for building generic models
  (walk-forward regime research, generalization scoring, strategy-family diversity, a mandatory signal
  test, structural anti-overfitting, per-regime alpha vs the basket, a robustness-first clock).
  Sections 1–2 carry the earlier V16→V17 lessons (all-weather evaluation, research-first clock).
- `tournament/top40-v16/private/DIARY.md` and `V17-IMPROVEMENTS.md` — provenance and earlier lessons.
- `tournament/top40-v16/private/v27-evidence/` — the preserved V27 final report, holdout field and
  catch-up summary (the evidence behind the Section 3 reflection).
- `tournament/top40-v27/design.json` and participant docs — the most recent edition's frozen criteria
  and regime/risk-budget design, kept as a reference.

Infrastructure:
- `src/crypto_trade/tournament/` — the engine and edition logic. `v9` is the mature core
  (store, coupled engine, universe, market, runtime); `v16` and `v27` are the qualification/reporting
  layers and depend on `v9` and `v10`. Older namespaces are kept as reference.
- `tools/` — generation append (`extend_generation.py`), paper continuation (`paper_v16.py`),
  calibration/release builders, measurement and reporting (`tools/simple/`, incl. the V27 holdout
  tool `holdout_field_v27.py`), the shared-data repository (`v9/data_repository.py`), and trim/rebuild
  scripts.
- `tests/tournament/` — the tournament test suite.

Rules carried forward:
- Participants start blind: fresh source, empty lanes, no leakage of this checkout, organizer notes,
  lessons, prior outcomes, or another team's lane. Review every export for leakage.
- Freeze criteria before feedback; do not tune gates to make previous failures pass. Distinguish
  retrospective screening from unseen confirmation.
- Market data is shared by reference across editions (`~/crypto-trade-data`, read by generation id);
  do not duplicate it per edition. Append additively; never silently change the universe or invalidate
  published numbers. Accept data products by the engine's own accessors, not manifest hashes alone.
- Every performance report states its actual UTC period, exclusive end, costs and evidence class.
  Keep historical / bridge / forward returns separate. Paper authority permits no real orders or capital.
- Use one numerical-library thread and the assigned CPU only. Do not link or execute with another
  edition's environment, data, or runtime.

This is a design/improvement workspace, not a launched tournament. Nothing here is launch authority.
Pin and qualify V36's own identities, calendar, criteria and execution routes before any future run.