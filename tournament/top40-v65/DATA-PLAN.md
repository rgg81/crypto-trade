# Correct Top-40 Data Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** One correct, current, shared Top-40 market data source for V65, V64 and the promoted desks of past editions.

**Architecture:** V13's sealed generation is the base. V13's hourly live store extends it with every tradable coin, delistings included. A new function freezes that live store into a sealed generation; the shared repository serves snapshots and the live store by reference. No desk or edition fetches its own universe.

**Tech Stack:** Python 3.13, numpy, pandas, pyarrow, pytest; the existing `tournament/v9` store code.

**Spec:** `tournament/top40-v65/PLAN.md` (2.1 and steps 1a, 1b)

## Global Constraints

- Coins: 40 members in every scored week; ranks 41-80 kept as a separate list for exam B.
- Universe rule: 90-day median quote volume, at least 90 days of history, rank <= 60 in 8 of 10 weeks.
- No open interest and no other new data type.
- Never delete or rewrite `3766c1c6`; running desks read it.
- Never write in another edition's worktree or state. V13's live store is opened read-only.
- At most two CPUs. Commit only when Roberto asks.

## Review Focus

- The live writer commits while a snapshot is being taken: the snapshot must hold only hours before its cut.
- A coin that was delisted must stay eligible for the weeks when it traded.
- A relisted coin (`LITUSDT@20251223`) must keep its data past the relisting.
- A desk opens a snapshot older than the hour it needs: it must refuse, not trade on stale prices.
- An edition design still names `3766c1c6`: the repository must say why it is refused.

## Findings that shaped this plan (2026-12-25, all measured)

- V13's live store holds the base's 44,514 hours x 805 coins and every base table row unchanged, reaches the
  current hour, and misses none of the 517 USDT perpetuals trading now.
- `tools/extend_generation.py`, the updater of the later desks (identical in the eight editions sampled),
  marks every coin that stopped trading as ineligible for all of history. On the correct data that removes
  4 to 5 of the 40 members in the 2022 weeks tested. Its own history check then refuses the append, so a
  desk that is only pointed at the correct generation stalls.
- It also asks Binance for `LITUSDT@20251223`, which is our name, not Binance's.

---

### Task 1: Publish V13's generation unchanged

**Files:** Test: `tests/tournament/v65/test_v65_data.py`

- [x] Test that `9b69b2cc` is in the shared index and passes the universe check, and that `3766c1c6` fails it
- [x] See it fail, publish with `data_repository.register_generation`, see it pass

### Task 2: Freeze a live store into a sealed generation

**Files:** Modify: `src/crypto_trade/tournament/v9/snapshot.py`; Test: `tests/tournament/v65/test_v65_data.py`

**Interfaces:** Produces `freeze_forward(forward_root: Path, out_root: Path, *, end: pd.Timestamp) -> str` (the generation id)

- [x] Tests on the synthetic live market: the snapshot equals the store on every hour before `end`; it holds
  nothing at or after `end`; an `end` past the store's end raises `ValueError`; freezing twice gives one id
- [x] Implement with `_Panel`, `_restrict`, `_cut_array` and `_freeze`; keep every column and table; record
  the base id and the append log head in `sources`
- [x] `pytest tests/tournament/v65` passes

### Task 3: Publish the current snapshot

**Interfaces:** Produces a generation ending 2026-12-21 00:00 UTC in `~/crypto-trade-data`

- [x] Freeze V13's live store at 2026-12-21, register it
- [x] The universe check passes; the overlap with `9b69b2cc` is identical; a sample of the new hours equals Binance

### Task 4: Mark the survivor list and serve the live store

**Files:** Modify: `src/crypto_trade/tournament/v9/data_repository.py`; Test: `tests/tournament/v65/test_v65_data.py`

**Interfaces:** Produces `mark_defective(generation_id, reason)`, `live_store() -> Path`; `resolve_generation`
raises `ValueError` with the reason for a marked generation

- [x] Tests: a marked generation is refused with its reason; `live_store()` refuses a store whose end is
  older than three hours
- [x] Implement; mark `3766c1c6`; record V13's live store in `~/crypto-trade-data/live.json`

### Task 5: Hand over to the desk session

- [x] `tournament/top40-v65/DESK-DATA-HANDOVER.md`: ids, paths, how a desk opens the live store, what not to do

### Task 6: V65's own snapshots

- [x] Visible: `e39b36aa`, 2020-01-01 to 2024-12-30, frozen from V18's live store, which already starts in
  2020 (no archive rebuild needed). 40 members from 2021-01-18; lists, ranks and prices equal `a51f2dae`
- [x] Ranks 41-80 for exam B: `exam_b_generation` in `v65/exam_b.py`, practice store `6be11eda` (2020 to 2024)
- [ ] Holdout: freeze the same store when the field ends
