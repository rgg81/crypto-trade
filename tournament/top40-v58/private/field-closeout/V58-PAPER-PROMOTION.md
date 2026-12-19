# V58 paper promotion — organizer discretion (team-11 r3)

Date: 2026-12-19 (UTC). Authorized directly by the organizer (Roberto):
"just promote the winner team please, I guess was 11, right?"

## Status of the promoted book — read first

- No team passed the frozen V58 ladder. IS 0/12, holdout 0/12 (team-11 r3 was the
  best OOS book: +5.9%, Sharpe 0.87/0.68, failing only `net_ratio_ceiling`),
  catchup 0/12 final (team-11 r3 catchup slice: -0.55 Sharpe, FAILED).
- team-11 r3 is nonetheless the edition's strongest evidence book:
  top P1 sealed-qualification score (3.42) and the only CERTIFIED signal in the
  deep dive (+14.56%/yr ablation effect, positive CI floor, +16.27%/yr
  vol-matched excess, +16.66%/yr down-regime).
- This desk is therefore promoted under `promotion_basis =
  organizer_discretion_non_qualifying`. It is NOT a qualified V58 desk, is NOT
  comparable to the V56 qualified desks (team-12 r3, team-11 r3), and its
  forward tape never counts as ladder evidence. Paper only: no real orders,
  no capital, no launch authority.

## Desk identity

- Desk: `team-11` round r3, family `trend`
- Bundle (frozen, snapshot-verified): `666c84b79e58`
- Measurement release: `c13f8c6fe8b20913…` under design `3257c85b…`
- Seam (catchup end, exclusive): `2026-11-24T00:00:00Z`
- Forward store: shared generation `3766c1c65111…` extended additively (no copies)
- Engine law: CPU 18 pinned, single numerical thread (sealed ledger identity —
  off-core measurement is refused as binding drift; verified live 2026-12-19)
- Evidence class for all V58 windows: `retrospective_screening` (burned)

## Scheduling

- `~/.config/systemd/user/top40v58-paper.service` + `.timer`, hourly `:57` UTC
  (unique among desks: V49 :07, V36 :12, V51 :17, V57 :03, V53 :29, V54 :33,
  V56 :49), Monday 02:57 skipped, gated by the coordinator desk-gate
  (`roster_window.sh`), `Nice=19`, `TimeoutStartSec=4h`.
- Timer enabled only after cycle-1 parity proof; until then run cycles
  manually.
- Flags: `--also-2x --admit-symbols 12 --keep-cycles 8`, proxy
  `http://127.0.0.1:8000`.

## Parity rule

Every cycle replays from origin 2022-07-11 and must reproduce the sealed
catch-up seam checkpoint, seam hourly equity, all pre-seam weekly books and all
pre-seam fills identically; any drift withholds forward numbers
(`evidence_class = "refused"`). Forward rows are appended to
`state/top40v58/paper/` only.
