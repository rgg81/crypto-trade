# V56 reflection → V57 brief (2026-12-17)

Evidence base: full V56 lifecycle — freeze chain, blind field (12 teams × 3 rounds),
holdout + catchup reveal, paper desks. All numbers in V56-HOLDOUT-REVEAL.md; identities
in V56-FREEZE-RECEIPTS.md.

## What V56 proved

1. Gates have teeth and the field reacts. 2/12 IS passes (vs 0/12 in V54), 1/12 holdout —
   team-12 r3 (+9.7% / Sh 1.29 in a −64.7% basket, beta ≈ 0) is the first book in the
   lineage to clear a sealed window, and its improvement trajectory (r2→r3 after curve
   feedback) shows the feedback loop works when it names the book's own deficit.
2. The binding constraint is now identified, not guessed: rally_participation blocks 12/12
   in the final law and was the worst regime for 11/12 books. Crash defense is solved
   field-wide (crisis folds 8–10/10 passes); re-risking into upside is not.
3. Identity machinery earned its keep: the V10 ledger guard refused to reopen the field
   ledger after an organizer src edit changed the implementation digest mid-disclosure;
   the kit audit caught __pycache__ residue before it could ship in a release. Both found
   real problems by design, not incident.
4. IS pass ≠ transfer: team-02 passed IS with team-12 and died in holdout (−8.1%). Any
   single-window pass must be treated as screening until forward paper confirms.

## What cost us (process failures, organizer-side)

1. Two organizer tool crashes during the ONE-SHOT reveal: pandas ≥2.2 rejects non-fixed
   W-offset floor (fix 3b13ea62), then RegimeWindow attribute-vs-dict typing (3d1a67a2).
   Consequence: team-01 catchup measured 3× (disclosed), two extra release rebuilds,
   ~5 h of wall time. Root cause: the holdout tool's catchup artifact path had never
   executed against real data — the 85-test suite stubbed the store. LAW for V57: every
   sealed-window tool gets one full dry run on shadow artifacts (real store + synthetic
   or displaced-window report dirs) BEFORE the release is built, same stage as deep-dive.
2. Identity granularity: implementation_identity() hashes every .py under
   src/crypto_trade, so an organizer REPORTING fix re-identifies the ENGINE. V57: split
   into engine_digest (decision paths; frozen at field start, any change = new edition)
   and organizer_tools_digest (bound in each report artifact; changes recorded per report).
3. Release build is not idempotent: rerun after a partial success dies on FileExistsError
   (twice). V57: build_v57_release.py verifies-and-resumes on an existing identity dir.
4. Field supervisor idles in a skip-all loop for hours after IS completion (same as V54).
   V57: exit(0) on "IS RESEARCH COMPLETE" + a completion notification hook.
5. Reveal measurement is serialized on one core (~5 h for 24 window-books). Lanes are
   independent processes; V57: parallelize book measurement (2 pinned cores), gated by a
   bit-identical re-derivation proof on one book before trusting it.

## Design findings for V57 criteria (frozen before the field, per the law)

1. Make rally participation a scored objective, not just a floor. Books know their own
   capture curves; the after-round feedback named the deficit but not the pass path.
   V57: publish the exact participation ladder required (own-curve only, blind-safe) and
   score capture continuously in the ranker so partial credit breaks ties honestly.
2. Reconsider what the ensemble clause means. min_families=3 has never formed (V54 0/12,
   V56 1/3). Either give the ensemble lane its own reachable qualification (correlation-
   based leg selection) or state plainly that "composite" is an organizer hypothesis, not
   a team-achievable deliverable.
3. Sealed windows are structurally exhausted (V56 opened knowing both were double-burned
   from V54's reveal). V57 should minimize further one-shot burns: shorter sealed phase,
   earlier and WIDER paper admission — stand up paper desks for the top-3 IS books (not
   only gate-passers) so forward evidence accrues on multiple families simultaneously.
   Forward paper is the certification tier; V56's 24h of desk runtime already extended
   the honest sample past any window we could seal.
4. Keep as-is: blind starts, exposures ledger, frozen-criteria law, honest route failures,
   staged kit/runtime/release chain, deep-dive-before-reveal, one-thread determinism.

## V56 end-state (after this cleanup)

- Kept: release 1f37332a (paper-active, complete evidence), paper desks (567 h forward,
  parity PASS post-trim), private docs + archive (88 KB tars: field ledger + field.log,
  discarded-attempt manifests, team-01 2nd-measure JSONs).
- Deleted after byte-identical diff proof: releases 47ca09fa / 8f27885a / 7cf20095,
  kit-smoke, /tmp/v56smoke, caches. Worktree 5.7 G → 2.2 G.
- Paper desks live: team-12 r3 + team-11 r3, hourly :49 UTC, no capital.
