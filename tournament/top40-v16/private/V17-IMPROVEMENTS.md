# V17 improvements, from V16 evidence

Written at the close of V16. Every item below is tied to something that actually happened in the
edition, with the numbers that make the cost visible.

---

## 1. Catch-up must end at "now", not at the end of the store

**What happened.** V16's catch-up window is `2026-07-27 -> 2026-10-26`, because the market store's
last hourly bar is `2026-10-25 23:00Z`. The edition closed on `2026-11-23`: four weeks of market
data existed upstream and were never fetched, so the freshest window any book was tested on was
already a month stale on the day the results were published.

**Change.** `catchup.end` is computed, not written by hand:

1. `data extend` fetches from the generation's last bar to `now - maturity_gap`, where the gap is
   the design's 7 days (a label needs a week of forward data before it can be scored).
2. The window is snapped to whole weeks so the fold arithmetic stays uniform.
3. The resolved dates are recorded in `design.json` together with the data generation id, and the
   build refuses a design whose catch-up end is more than `maturity_gap` behind the generation's
   last bar.

**Acceptance.** A design frozen today produces a catch-up ending within 7 days of the last complete
bar in its named generation, and `check-design` fails if it does not.

---

## 2. One data repository for every edition

**What happened.** V16 carries the market data as `data/top40v16` — **38 GB**, of which:

```
18 generations x ~305 MB        5.5 GB
stress-cache                   36.0 GB
```

1,596 of its files still had link count > 1 because the V16 store was built by hardlinking the V14
store and the V14 tree was then deleted. That worked, but only because nothing else held the links:
deleting either side of a hardlink pair is safe, deleting the *only* full copy is not, and nothing
in the tree records which is which.

**Change.** A single root outside every worktree, e.g. `~/crypto-trade-data/`:

```
generations/<sha256>/          immutable, written once, 0555, verified on open
stress-cache/<sha256>/         keyed by (source, configuration, generation, cost view)
index.json                     which generations exist, when written, byte size, file count
```

Rules:

- editions never copy and never hardlink a generation; `design.json` names it by id and
  `release.store` resolves it through the central index;
- `data verify <id>` re-hashes; `data gc --keep <ids>` prunes unlisted generations and stress-cache
  entries; nothing is deleted while any design references it;
- the stress cache is shared, so the cost-doubled view that every team's book is measured under is
  computed once per (book, generation), not once per edition;
- the build prints the bytes it will add and refuses to exceed a declared disk ceiling.

**Acceptance.** Two editions on the same generation add zero bytes of market data; the on-disk
total for a new edition is its state tree only. `data gc` never removes a referenced id, and
`release` refuses to open a generation whose hash does not match its id.

---

## 3. Roster and plumbing checks that cost V16 real time

Each of these produced zero-second rounds, forty clean restarts, or a round measured as "no
strategy.py" while the lane held one.

| Failure | Symptom | Fix to carry forward |
|---|---|---|
| `RESEARCH_SCOPES` had ten entries for a twelve-team field | `KeyError('team-11')`, 40 restarts, two teams never ran until they were patched at launch | build-time assertion: every team in `roster.assignments` has a scope; `check-design` fails otherwise |
| Edition plumbing keyed on the previous edition | eleven distinct errors: namespaces, activation branch, toolchain pin, participant service, mailbox, prompt dirs, review origin | a `check-edition` command that exercises one synthetic round in a temp root before any paid work |
| Measurement took the newest stage directory | "the lane has no strategy.py" while a 6.4 KB strategy sat in the round's real stage | resolve the stage from `native-stages/<n>.json`, prefer it when its lane holds a strategy |
| Measurement reused an output root | `numerical evaluation requires a fresh output root` | every attempt gets its own root; move into place after success |
| Control template degenerates on a team's configuration | "control produced no variation", team uncertifiable | declared fallback chain (team config → half → quarter → shipped default), and the sizing used is recorded in the verdict |
| Beta attached after the gates were judged | every fold failed on a null beta; a stale summary then reported three false failures to the team | after attaching a derived quantity, recompute every window's verdict **and** the summary that reads them |
| Restart poisons | session record resumes into `recovery_required`; clock segment "still open"; relay socket "never reuses a socket" | recover the clock (charge to the last heartbeat), unlink the socket, delete only zero-second sessions |
| Supervisor liveness named the old runner | three directors over one ledger; `BudgetExceeded: earlier rounds must remain present and closed` | liveness greps the current runner name; the runner takes a `flock` and exits if another holds it |

---

## 4. What to keep unchanged

- Twelve teams, three rounds, 5,400 s of research clock each; twelve hours of wall clock per team.
- "Use the budget, do not merely spend some of it": after this went into the prompt, the single
  early-stopping team stopped appearing — every later round used its full clock.
- Gates as they stand, including the 1% `maximum_invalid_decision_share` tolerance: the absolute
  rule rejected a Sharpe 1.20 book on one 15.3% sizing slip in 155 weeks.
- Reading the worst cost view: it is what rejected the 42.7% book whose fills broke at 2x.

---

## 5. Open items to settle before V17 launches

- The holdout phase declares `require_inference: true`, but no team runs the hosted mechanism test,
  so every holdout report carries three reliability failures that say nothing about the edge. Either
  run the inference on the organizer side for the certified books, or set the flag false and state
  what is then not measured.
- Team-08's certification rests on a control at the shipped default sizing, not the team's own,
  because that configuration drives the ablation template to hold nothing. Decide whether such a
  book is certifiable at all, and if so with which control.
- Four weeks between the store's end and the edition's close were never fetched. The V17 calendar
  rule above removes that gap by construction.