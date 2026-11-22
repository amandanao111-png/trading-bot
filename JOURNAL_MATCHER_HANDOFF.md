# JOURNAL_MATCHER_HANDOFF.md — live journal/broker agreement (2026-11-22)

**Status: IN PROGRESS — read this first if you pick this up cold.**

## Committed so far (do NOT rewrite)
- `a963cc3` trading bot: reconcile journal entries/exits against the broker
- `db25c45` fix: matcher idempotent + `.env` overrides ambient env
- `6a2bf2f` docs: journal-matcher commit hash + restart proof
- `b82de39` docs: idempotency + env-override fixes + final commit hashes

New module `journal_matcher.py` is tracked and committed.

## Hard constraints (still in force)
- Raw `trade_journal.json` (214 rows) must NEVER be modified.
  Corrected output goes to `trade_journal_matched.json`.
- Do NOT change `learning.record_trade()` (shared live write path).
- Do NOT place/modify/cancel orders (market closed — Sunday).
- Do NOT change cron jobs. Do NOT push to origin.
- Do NOT edit anything outside `trading_bot/` except this file.

## Uncommitted working tree at hand-off time
- `M journal_matcher.py` (+34: `reconciled_view(rows)`, `load_reconciled(path)`;
  falls back to RAW rows on any failure, reports `summary["reconciled"]`/`["error"]`)
- `M auto_optimizer.py` (+35: `load_journal()` returns the reconciled view)
- `M bot_status_digest.py` (+66: `reconciled_journal_rows()`;
  `derive_open_positions()` uses the reconciled view)
- `?? test_journal_live_agreement.py` (new)

Do NOT commit the unrelated runtime JSON churn (evolution.json, v7_journal.json,
auto_blacklist.json, position_state.json, symbol_position.json,
time_blocklist.json, earnings_sentiment.json, disabled_features.json) and do
NOT commit the untracked `pnl_*.py` scratch scripts.

## FINDING (root cause of the failing test)
`test_future_partial_take_leaves_only_the_residual_open` asserts a residual of
5.0 but the helper `_write_learning_trade(...)` was called WITHOUT
`sell_qty`, so `sell_qty = qty = 10` — the SELL leg it writes is a FULL exit
of 10, and residual 0 is the CORRECT answer for that shape.

The REAL partial-take shape is proved by the live code:
- `auto_trade.py:2464-2466` — `close_qty = abs_qty` normally,
  `close_qty = max(1, abs_qty // 2)` when `PARTIAL_TAKE` is the reason.
- `auto_trade.py:2478` — `rec_qty = close_qty`, and `:2518`
  `record_trade("SELL", symbol, rec_qty, rec_price, ...)`.

So a 50% partial take of a 10-share position records a SELL leg with
**qty=5** and pnl=(110-100)*5 = 50 — exactly the pnl the test uses.
The test's pnl (50) already implied sell_qty=5; only the qty was missing.

=> The MATCHER is correct; the TEST was wrong. Fix = pass `sell_qty=5`.

## Where I stopped
(see the "FINAL STATE" section appended below — updated as work proceeded)

## FINAL STATE — DONE

**Root cause of the failing test**: the TEST was wrong, not the matcher.
`test_future_partial_take_leaves_only_the_residual_open` asserted a residual
of 5.0 but wrote the SELL leg with qty=10 (a FULL exit), because it called
`_write_learning_trade(...)` without `sell_qty`. Residual 0 is correct for a
full exit. The real partial-take shape (proved in `auto_trade.py:2464-2466`
`close_qty = max(1, abs_qty // 2)`, `:2478` `rec_qty = close_qty`, `:2518`
`record_trade("SELL", symbol, rec_qty, ...)`) records qty=5 and pnl=50.
Fix: pass `sell_qty=5`. The matcher itself needed NO change — it already
returns residual 5.0 for a true partial take.

**Changes committed** (see "Committed" below for hashes):
- `test_journal_live_agreement.py` — partial-take test now passes
  `sell_qty=5` and additionally asserts the leg's `matched_qty == 5.0`, the
  entry's `open_qty == 5.0` and `closed is False`.
- `auto_optimizer.py` — `load_journal()` returns the reconciled view via
  `journal_matcher.reconciled_view(rows)`; raw fallback; `LAST_RECONCILE`
  diagnostics.
- `bot_status_digest.py` — `reconciled_journal_rows()` same; the reconciled
  BUY contributes only its residual `open_qty`, and a reconciled exit leg
  contributes NOTHING (it is already netted out of the entry).
- `journal_matcher.py` — `reconciled_view(rows)` / `load_reconciled(path)`
  helpers (raw fallback, `summary["reconciled"]` / `["error"]`).

**Proofs** (all commands run in this repo):
- `venv/bin/pytest -q` -> **104 passed, 7 subtests passed in 13.5s**
- Broker (read-only GET /v2/positions, headers `APCA-API-KEY-ID` /
  `APCA-API-SECRET-KEY`, creds from `.env` which OVERRIDES ambient env):
  broker `{'ABBV': 2.0}` == digest `{'ABBV': 2.0}` -> EQUAL: True
  (ABBV avg_price 288.14, opened_at 2026-11-20T17:33:58.559677).
- Raw-journal baseline (the bug): 30 phantom `closed=False` SELL legs;
  the raw book derived 21 phantom symbols.
- Optimiser baseline raw vs reconciled: `changes=[]` on both, identical
  14-symbol blacklist
  (AMZN GOOGL INTC JNJ KO MA META MSFT PFE PG TSLA UNH V WMT), 17 recent
  trades on both -> DECISIONS IDENTICAL: True
- Durability: synthetic next trade (BUY + SELL closed=False, SELL pnl copied
  onto the BUY) -> open positions for that symbol `[]`; total open = 1 (ABBV).
- `reconcile()` deep-copies: caller rows unchanged True, same dict objects
  True, `out is not rows` True, all output rows are new objects True.
- Raw `trade_journal.json` untouched: 214 rows, mtime Nov 20, not in git status.
- Fallback: with `jm.reconcile` forced to raise, digest -> `{}` and optimiser
  -> 214 raw rows, `LAST_RECONCILE = {'reconciled': False, 'error': ...}`.

**RESTART: NOT DONE, and deliberately so.** The bot's runtime path is
`ai.nova.trading-bot.plist` -> `run_bot.sh` -> `python -u auto_trade.py`
-> imports `learning`, `event_guard`, `volume_gate`, `telegram_send`,
`evolution`. NONE of them import `journal_matcher`, `bot_status_digest` or
`auto_optimizer` (only `rebuild_journal.py`, a manual audit tool, imports
`journal_matcher`). The changed code is NOT in the bot's runtime path, so a
restart would change nothing and would add needless risk. PID 73698
(started Sun Nov 22 11:12:53) was left running untouched.
`run_bot.sh` has no `flock`, but the launch agent is the only launcher and
market is closed (Sunday; next US open Monday 14:30 London).

## LEFT (not done)
- No bot restart — by design, see above (not a blocker).
- The optimiser's `get_recent_trades` window still analyses the same 17
  trades on raw and reconciled input (verified identical) — no change needed.
- `rebuild_journal.py` (manual audit tool) still writes
  `trade_journal_matched.json`; it is an AUDIT ARTIFACT only. Neither the
  digest nor the optimiser reads it (proved behaviourally by
  `test_consumers_do_not_depend_on_the_static_snapshot`).
- Untouched by design: raw `trade_journal.json`, `learning.record_trade()`,
  cron jobs, origin (no push), and the unrelated runtime JSON churn.
