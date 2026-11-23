# SELL Journal Fill Price — HANDOFF

Status: DONE (recovered in the parent session after the delegated child died
at the provider; committed, restarted, proven).

## Background

On 2026-11-23 the bot exited ABBV 2 sh on a `REVERSE_SIGNAL`. Alpaca filled the
market sell at **288.02** (order `4d6a409b-f41b-42eb-9334-f4e4bb9b83b2`),
but the journal row was written at the **288.0818 decision quote** with
`pnl -0.1164` (the true realised P&L is `(288.02 - 288.14) * 2 = -0.24`),
`confidence 50` (the bot logged 65%) and no `order_id` / `filled_avg_price` /
`exit_reason` / `announced`. The journal is the source of truth for realised
P&L (`journal_matcher.reconciled_view`, `bot_status_digest`), so the row
mattered.

## What was recovered

The delegated child (`6577cd19`, task `sell_journal_fill_fix`) died at the
PROVIDER, not in code: `429 Token Plan usage limit reached (2056)` plus a
terminal-session persistence failure (gateway.log, 2026-11-23T19:48Z). Its
patch had already landed on disk uncommitted and untested, so the work was
finished in the parent instead of re-spawning a large job on a flapping
provider.

## DONE

### Code (`auto_trade.py`)
- `resolve_sell_fill_price(signal_price, fill_info)` — returns
  `(price, filled_avg_price, fill_price)`. The broker's fill wins; the
  decision quote is only the fallback, and the row is then marked
  `fill_source="quote_fallback"` so a quote can never be mistaken for a fill.
  Accepts Alpaca's string prices and prefers the chunk-weighted average.
- `exit_realised_pnl(fill_price, entry_price, qty, is_short)` — realised P&L
  from the fill, direction-aware.
- `exit_row_confidence(exit_reason, analysis, position)` — a `REVERSE_SIGNAL`
  exit carries the ANALYSIS confidence the bot actually logged (65% on
  2026-11-23); rule-driven exits keep the position's stored confidence.
- `build_sell_journal_row()` / `record_sell_journal_row()` — mirror the
  BUY-side pair: `price`/`filled_avg_price`/`fill_price` = the fill,
  `signal_price` = the decision quote, `analysis_price` = the ticker-line
  price the signal came from, plus `order_id`, `exit_reason`, `announced`,
  `fill_source`. `closed` stays False on the exit leg (learning.record_trade
  closes the ENTRY row; the matcher closes exit legs in the reconciled view).
- `LAST_EXIT_FILL_INFO` — chunked exits aggregate their chunks' fills into a
  volume-weighted average fill price, so the row describes the WHOLE exit.
- The exit path now journals and **announces** the same numbers: the
  Telegram message reports the fill price and the fill-based P&L.

### Tests — `test_sell_journal_fill.py` (15 offline tests, no network)
`resolve_sell_fill_price` (fill / string fill / chunked average / quote
fallback / zero fill), `exit_realised_pnl` (long / short / garbage),
`exit_row_confidence` (signal / position / default), `build_sell_journal_row`
(shape + fallback), `record_sell_journal_row` (write path + learning failure).
`venv/bin/python -m pytest test_sell_journal_fill.py -q` → **15 passed**.

### Journal reconciliation to broker truth
The 2026-11-23 ABBV exit row was rewritten from the broker's own order
record (`fill 2 @ 288.02`):
`price/filled_avg_price/fill_price = 288.02`, `signal_price = 288.0818`,
`analysis_price = 287.43`, `fill_source = broker_fill`,
`order_id = 4d6a409b-f41b-42eb-9334-f4e4bb9b83b2`,
`exit_reason = REVERSE_SIGNAL`, `confidence = 65`, `pnl = -0.24`,
`announced = true`.
The 2026-11-20 BUY row's `pnl` was corrected to the same -0.24 — learning
copies the exit's P&L onto the entry it closes, and the P&L fingerprint is
how `journal_matcher` pairs an entry with its exit leg.
`learned_stats.json` had the same 0.1236 mis-tallied into `total_pnl`, the
ABBV symbol bucket and the REVERSE_SIGNAL signal bucket; all three were
corrected.

### Verification
- `journal_matcher.reconcile()` on the real journal: the ABBV pair now
  matches — `matched_qty 2.0`, `entry_price 288.14`, `exit_price 288.02`,
  `exit_price_source filled_avg_price`, `exit_pnl -0.24`, no unmatched leg.
- Full suite: `290 passed`, 8 failed. **Those 8 fail identically on HEAD
  without this patch** (verified by stashing the patch and re-running) — they
  are stale live-book expectations that today's ABBV exit invalidated
  (`test_live_abbv_buy_stays_open_in_the_real_journal` and friends assert the
  ABBV position is still open). Not regressions from this work; they need
  their own fixture update.

## LEFT / NOT DONE
- The 8 stale live-book tests above still fail — they need their fixtures
  updated for the closed ABBV position (separate task).
- Older SELL rows written before this fix still carry quote prices; they are
  handled by `journal_matcher`'s recompute-from-fills path, not rewritten.
- `Trend: BULL` / `RSI oversold` remain on the disabled-feature list — still
  open, still NOT urgent (the adaptive SIDEWAYS threshold of 50 is the
  binding gate independently).

## COMMIT
- `a0ec3aa` — `fix: journal SELL rows at the real fill price, not the decision quote`
  (`auto_trade.py`, `test_sell_journal_fill.py`, `SELL_JOURNAL_FILL_HANDOFF.md`,
  `trade_journal.json`)

## RESTART PROOF
Pre-restart, straight from the broker: `positions: []`, `open orders: []` —
the account was FLAT with ZERO open orders, so the restart could not strand a
position.

`launchctl kickstart -k gui/$(id -u)/ai.nova.trading-bot`:

| Evidence | Before | After |
|---|---|---|
| PID | 50690 (started 12:49:37) | **68470 (started 20:42:37)** |
| `auto_trade.py` mtime | 19:47:36 (uncommitted patch) | **20:41:27 (committed)** |
| process start > code mtime | n/a | **yes** (20:42:37 > 20:41:27) |
| `trades.err.log` md5 | d0824e9eeb499326f02f019141a719da | **unchanged** — zero stderr |

New cycle in the log: `⏰ Time: 15:42 ET` / `Portfolio: $139,165.98` /
`Positions: [] (0/15)` — the new process is live and reading the broker
truth (the account is flat), with the normal "Danger zone" entry guard
active at 15:42 ET.

`auto_trade.py` IS on the runtime path (it is the process's own script,
launched by `run_bot.sh` via the `ai.nova.trading-bot` LaunchAgent), so the
restart was required for the fix to take effect.
