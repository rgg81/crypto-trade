# Top 40 V27 organizer workspace

This worktree is the clean base for designing and improving the next edition. It carries the
reusable tournament infrastructure and the accumulated lessons, and **no team data**: no team
submissions, selected parameter sets, learned state, accounts, raw return series, paper desks,
market-store generations, or launch authorizations were imported. `state/` starts empty.

Start here:
- `tournament/top40-v16/NEXT-EDITION.md` — the current improvement plan. Section 2 is the spine:
  all-weather (regime-conditional) evaluation, spending the clock on research, and avoiding bugs by
  construction. Sections 4–7 are the concrete infrastructure changes and the launch checklist.
- `tournament/top40-v16/private/DIARY.md` and `V17-IMPROVEMENTS.md` — provenance and earlier lessons.
- `tournament/top40-v16/V16-CHARTER.md` and `design.json` — the edition the lessons came from.

Infrastructure:
- `src/crypto_trade/tournament/` — the engine and edition logic. `v9` is the mature core
  (store, coupled engine, universe, market, runtime); `v16` is the current qualification/reporting
  layer and depends on `v9` and `v10`. Older namespaces are kept as reference.
- `tools/` — generation append (`extend_generation.py`), paper continuation (`paper_v16.py`),
  calibration/release builders, measurement and reporting (`tools/simple/`), and trim/rebuild scripts.
- `tests/tournament/` — the tournament test suite.

Rules carried forward:
- Participants start blind: fresh source, empty lanes, no leakage of this checkout, organizer notes,
  lessons, prior outcomes, or another team's lane. Review every export for leakage.
- Freeze criteria before feedback; do not tune gates to make previous failures pass. Distinguish
  retrospective screening from unseen confirmation.
- Append data additively; never silently change the universe or invalidate published numbers. Accept
  data products by the engine's own accessors, not by manifest hashes alone.
- Every performance report states its actual UTC period, exclusive end, costs and evidence class.
  Keep historical / bridge / forward returns separate. Paper authority permits no real orders or capital.
- Use one numerical-library thread and the assigned CPU only. Do not link or execute with another
  edition's environment, data, or runtime.

This is a design/improvement workspace, not a launched tournament. Nothing here is launch authority.
Pin and qualify V27's own identities, calendar, criteria and execution routes before any future run.