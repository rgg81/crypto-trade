# Correct market data for the promoted desks

2026-12-25, from the V65 session, for the session that repairs the desks.

## Which desks are wrong

| Desks | Data they run on | Action |
|---|---|---|
| V16, V36, V49, V51, V52, V53, V54, V56, V57, V58, V59, V60, V62, V63 | `3766c1c6` and their own extensions of it: 80 coins that survived to 2026 | **Repair** |
| V13, V17, V18, V20-V23, V26, V29, V30, V35, V37-V39, V41, V43, V46, V48, V50 | full-universe live stores (V13, V17 and V18) | None. Checked V13 and V18: identical weekly lists in all 251 shared weeks |

## What is ready

In `~/crypto-trade-data`:

| | Id or file | Covers |
|---|---|---|
| Sealed snapshot | `a51f2dae5bf535c16bbb56aa64be6575eef06fafffe9c44b9c8c4e3a1ab94438` | 2021-10-04 to 2026-12-21, 806 coins |
| V13's original | `9b69b2cc3bab28970c414327d6df6fed1952cbe122dd299a9ed4a4d87869670a` | 2021-10-04 to 2026-11-01, 805 coins |
| **Live store** | path in `live.json` | 2021-10-04 to the last closed hour, updated hourly |

Same start hour as `3766c1c6`, 40 members in every week, delisted coins included, no open interest.
`3766c1c6` is marked with a `defect` in `index.json`. Its files are untouched.

## How a desk reads the live store

The code of V16, V57 and V63 was tested with this; the other eleven have the same `v9/store.py`:

```python
root = json.loads((Path.home() / "crypto-trade-data/live.json").read_text())["root"]
store = CausalStore.open(Path(root), verify="appendlog")  # about 5 seconds, read-only
if store.end < needed_end:
    raise RuntimeError("live store is behind: do not trade")
```

## Rules

1. **Remove `tools/extend_generation.py` from the desk cycle. Do not point it at the new data.** It marks every
   coin that stopped trading as ineligible for all of history, so it cannot reproduce the correct weeks and
   refuses to append. It also asks Binance for `LITUSDT@20251223`, which is our name for a relisted coin.
2. Read the live store, never write to it, and never copy it per desk. Its only writer is
   `top40v13-four-desks.timer`. **Do not stop or move that timer:** every repaired desk will depend on it.
3. It commits at minute 54 with data up to that hour's start: at 17:54 UTC it holds everything before 17:00.
   A desk that runs at 18:14 therefore sees data to 17:00. Run the desk after minute 54, or accept that hour.
4. Look for coin lists fixed at 80 names in the release, calibration, stress and bundle files.
5. Keep each desk's old track record, marked "wrong universe", and start a new one at the switch. Do not join
   the two curves.
6. The correct universe changes past weeks, so a replay from the origin will not match the old replay. That
   difference is the repair, not a parity failure. Check parity on the new data only.

## What this does not repair

These books were chosen on the wrong universe. The right data makes their paper results honest; it does not
make their old holdout and catchup results valid. Each needs a replay on `a51f2dae` before anyone calls it
promoted.
