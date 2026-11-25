# V16 private diary (organizer only)

New file at the close of V16: this edition never had one, so the earlier decisions live in the
commit history and in `private/V17-IMPROVEMENTS.md`. Entries below start with the close-out.

## 2026-11-24 — extended catch-up and paper promotion

Extended the frozen generation `b5e0ca86` to `2026-11-24` so the catch-up ends at "now" instead of
a month behind the edition close.

Three data defects were found and fixed in sequence, each of which had already produced published or
measured numbers:

1. `funding.parquet` was written sorted by time across symbols. The store documents and depends on
   "sorted by symbol, then time"; it derives each symbol's row span from contiguous runs. Every
   funding lookup returned zero rows at every date, which emptied team-08's book (carry strategy,
   no funding, no positions) and reduced team-06 to a near-cash book (Sharpe 2.68 on +0.2% return at
   0.21% annualised volatility). Fixed by sorting `(symbol, funding_time)` and by probing
   `membership()`/`funding()` at three dates before sealing.
2. The seam hour 2026-10-26T00:00 appeared in both the parent table and the fetch, so the
   generation carried duplicate `(symbol, hour)` rows and the market index refused it. Deduplicated
   at the seam, original row wins.
3. The appended weeks' universe was built by an ad-hoc "median daily quote volume" rule instead of
   the edition's `build_membership` + `UniverseRule` (seasoned, 90-day, completeness 0.95). It
   reproduced neither the parent's stored weeks nor its own. Rebuilt with the edition rule and
   guarded: the appender now refuses to seal unless every pre-existing week reproduces exactly. All
   8,806 pre-cut rows reproduce, ranks included.

Corrected extended catch-up (generation `3766c1c6`, release `4afb55f4`, 120 days to 2026-11-24),
replacing the earlier table:

| team | Sharpe | return | dd | worst day | vol | gates |
|---|---|---|---|---|---|---|
| team-05 | +3.06 | +9.9% | 3.6% | −1.5% | 9.5% | clear |
| team-06 | +1.30 | +2.6% | 2.3% | −1.0% | 6.2% | clear |
| team-08 | +0.99 | +0.9% | 2.0% | −0.5% | 3.0% | clear |
| team-01 | −0.23 | −0.3% | 2.2% | −0.5% | 3.8% | clear |

The earlier numbers (2.15 / 1.27 / 1.38 / −0.43) came from the wrong universe and are withdrawn.

## 2026-11-24 — paper desks

The inherited `v16/paper.py` was a stub ("simplified tick", "placeholder"): it would have produced a
desk that never trades. Wrote `tools/paper_v16.py` (prepare / cycle / status) against the V16 engine.

Design follows the platform's own constraint: `run_coupled` raises "continuation requires
deterministic replay from the original source freeze", so a cycle replays from the qualification
origin with the judged bytes and configuration and continues into new hours. Parity is therefore a
check, not a hope: every cycle compares the seam checkpoint, seam hourly equity, all weekly books
and every fill against the qualified report, and withholds forward numbers on any mismatch.

Desks: team-01 `7ddaa9e8`, team-05 `b7e1d9bf`, team-06 `8abed043`, team-08 `571f1480`, all four
reproducing 229 weeks of books and 4,030–7,549 fills exactly. `top40v16-paper.timer` runs hourly at
:52 on CPU 18; first run 4m05s, clean.

Adversarial review findings: the universe-rule defect above (critical, would have contaminated every
forward week while seam parity passed); funding order (high); the hard-link seed giving the frozen
release's manifest a second name, which the release refuses (high). Verified after the fixes: both
generations hash-verify, desk bundle ids match the measured reports, two independent cycles agree,
a second cycle refuses while the lock is held, and an append against a dead proxy fails with the
store byte-identical.

## 2026-11-24 — close-out

Assessment written to `tournament/top40-v16/NEXT-EDITION.md`. Headline: the engine is mature, the
surrounding system (data lineage, paper, publication, roster plumbing) is rebuilt per edition and
untested, and that is where the edition's time went. The single most expensive pattern is a defect
found at the end invalidating numbers produced at the start; V17's conformance gate exists to move
those discoveries before the first paid run.

Open: V16 work is uncommitted in the worktree; no delisting watcher on the paper desks; a revision
of a closed hour would shift the forward path on the next replay.