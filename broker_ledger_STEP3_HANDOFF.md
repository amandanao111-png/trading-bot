# broker_ledger_STEP3_HANDOFF.md — Step 3: report P&L from the broker, not the journal

**Date:** 2026-11-22 · **Scope:** read-only against the Alpaca paper account (GET only).
**Implements:** Step 3 of `JOURNAL_COVERAGE_AUDIT.md` §5 — *"report from the broker"*.

> **Status: DONE.** Code commit: **`15744e0`** — *"trading bot: report realised P&L,
> positions and notional from the broker"*.
> The working tree is green: **122 passed + 7 subtests** (baseline was 114 + 7;
> the 8 new tests are in `test_broker_view.py`).

---

## What changed

| File | Change |
|---|---|
| `broker_view.py` | **NEW.** The read-time view of the broker-derived ledger: aggregate → join → report. |
| `test_broker_view.py` | **NEW.** 8 offline tests (no network). |
| `bot_status_digest.py` | Open positions now fall back to the **broker ledger** (not the journal); new **"P&L (broker-derived)"** section. |
| `auto_optimizer.py` | Realised P&L / win-rate / per-symbol stats now come from the **broker-derived trades**; the journal supplies the signal attribution. |
| `trade_journal.json` | **NOT TOUCHED.** Not a byte. |
| `auto_trade.py` | **NOT TOUCHED.** Not needed — see "Runtime" below. |

---

## 1. `broker_view.py` — the read-time view

The broker's ledger is **one row per FILL**, so a 62-share exit that arrived
in 7 partial fills is 7 fill-level round trips. One trade is one *exit
order*, so `aggregate_orders()` merges the fill-level rows by
`(symbol, exit_order_id)` before anything is reported. **Without this the
optimiser would have auto-blacklisted SLV** (7 "trades", 0% win rate,
−$132) — a silent change of trading behaviour. With it, SLV is 1 trade.

| Function | What it does |
|---|---|
| `aggregate_orders(trades)` | fill-level round trips → one trade per exit order (+ the residual open lots per symbol). |
| `join_journal(trades, rows)` | LEFT JOIN of the journal's `signal`/`confidence`/`reasons`/`exit_reason` onto the aggregated trades. Broker numbers are never overwritten. |
| `build_view(fills, journal_rows)` | the whole view + the tie-out summary. |
| `load_view()` | **the READ-TIME entry point**: loads the ledger artifact and the journal and rebuilds the view on every read — the same live-not-snapshot pattern as `journal_matcher.load_reconciled()` (commit `2d4fc35`). Never raises; falls back cleanly. |
| `open_positions()`, `realised_pnl()`, `notional()` | the numbers the consumers report. |

**Read-only:** the module contains exactly **one** `open()` and it is a read;
no `requests`, no `json.dump`, no `/v2/orders`, no `os.replace`, no `shutil`.
It never writes `trade_journal.json` — the journal is READ for attribution only.

### The trade-level join is better than the fill-level one

The committed `broker_ledger.join_signals()` joins at FILL level and covers
29 of 1,693 rows. Joining at **order** level (after aggregation) covers
**88 of 223** trades — because the journal records the *order's* quantity
while the broker ledger splits it into partial fills.

---

## 2. `bot_status_digest.py`

* Open positions: **live Alpaca → broker ledger → journal** (the journal is
  now the last resort and only supplies the open timestamp).
* The open timestamp comes from the broker's own fill timestamp
  (`2026-11-20T17:33:53`), stamped only when the two sources agree on the
  direction of the holding.
* **New "## P&L (broker-derived)" section**: realised P&L, cash P&L, fees,
  net cash P&L, open-lot cost basis, notional traded, journal-attribution
  coverage, and a staleness warning.

`derive_open_positions()` (the journal fallback) is **unchanged** — it is
covered by `test_journal_live_agreement.py` and `test_safety.py`, and the
journal must keep working as the last-resort source.

---

## 3. `auto_optimizer.py`

* `load_trades()` reads the **broker-derived** trade view; `load_journal()`
  (the reconciled journal) stays as the fallback when the ledger artifact is
  missing. `main()` now optimises over `load_trades()`.
* The journal is still the **only** source of `signal` / `confidence` /
  `reasons`; it is LEFT JOINed onto the broker's trades.
* The per-signal bucket is the trade's **exit reason** (what the journal's
  SELL rows carried), so the `RSI_EXIT` / `PARTIAL_TAKE_50%` warning rule
  keeps its meaning. The entry attribution is kept in `entry_signal`.
* Each trade is counted **once**: the old journal path counted an entry row
  *and* its exit leg, double counting every P&L.
* `auto_config.json` now also records `pnl_source` and `realised_pnl_broker`.

---

## Verification (all run, all real)

### a) The suite is green

```
$ venv/bin/python3 -m pytest -q
122 passed, 7 subtests passed in 13.44s
```

(baseline before this change: 114 passed + 7 subtests; +8 from
`test_broker_view.py`.)

### b) The digest == the broker

`venv/bin/python3 bot_status_digest.py` → `dashboard/bot_digest_latest.txt`:

```
## Active Positions
- ABBV: 2 sh @ 288.14, market $572 (opened 2026-11-20T17:33:53)

## P&L (broker-derived)
- Source: broker_fills.json — generated 2026-11-22T16:29:54.783621+00:00
- Realised P&L (FIFO over broker fills): $39,175.77
- Cash P&L (sum sells - sum buys): $38,599.49
- Fees: $-9.76
- Net cash P&L (broker's own figure): $38,589.73
- Open-lot cost basis: $576.28
- Notional traded (both sides): $4,976,769.47
- Journal attribution: 88 of 223 broker trades carry journal signal metadata
```

| Line | Digest / view | Broker truth | ✓ |
|---|---:|---:|:--:|
| Open position | ABBV +2 @ 288.14 | `GET /v2/positions` → ABBV +2 @ 288.14 | ✓ |
| Realised P&L (FIFO) | $39,175.77 | ties to net cash + open-lot cost | ✓ |
| Cash P&L | $38,599.49 | `pnl_reconciled_last.json` | ✓ |
| Fees | −$9.76 | FEE activities | ✓ |
| Net cash P&L | $38,589.73 | the broker's own figure | ✓ |
| Open-lot cost basis | $576.28 | 2 × $288.14 | ✓ |
| Identity residual | −0.0 | exact to the cent | ✓ |
| Notional traded | $4,976,769.47 | the audit's broker figure | ✓ |

### c) The optimiser still behaves the same

| | before | after |
|---|---|---|
| auto-adjustments (`changes`) | `[]` | `[]` |
| blacklist | 14 symbols | **the same 14 symbols** |
| trades analysed (14-day window) | 17 journal rows (double counted) | 8 broker trades |

Measured with both paths side by side in one process:
`SAME changes: True  SAME blacklist: True`.
The baseline was: `changes == []`, blacklist
`['AMZN','GOOGL','INTC','JNJ','KO','MA','META','MSFT','PFE','PG','TSLA','UNH','V','WMT']`.

The per-signal buckets are the **same** as the journal's exit-row buckets
(`RSI_EXIT` 2, `HARD_STOP` 4, `REVERSE_SIGNAL` 2) — only the P&L inside
them is now the broker's (e.g. `RSI_EXIT` $14.77 → $13.78) and each trade
is counted once instead of twice.

---

## Constraints honoured

* **GET only.** No POST/PUT/PATCH/DELETE anywhere; `/v2/orders` was not
  touched at all; **no order was placed, modified or cancelled**.
  `broker_view.py` makes no network call whatsoever.
* **`trade_journal.json` was not written** — `git diff trade_journal.json` is
  empty. The journal stays the signal-attribution source only.
* **No cron, no LaunchAgent, no scheduler** was touched.
* **The bot was NOT restarted** — and it does not need to be: nothing in the
  runtime path (`LaunchAgent → run_bot.sh → auto_trade.py → learning /
  event_guard / volume_gate / telegram_send / evolution`) imports
  `broker_view`, `broker_ledger`, `bot_status_digest` or `auto_optimizer`
  (verified by grep). The changed modules are read by the digest and the
  optimiser, which run on their own cron.
* **`auto_trade.py` was not touched** — it was not required: it neither
  reports P&L nor reads the journal.
* **Only my own files are committed.** The other modified/untracked files in
  the tree (`auto_blacklist.json`, `evolution.json`, `pnl_*.py`, …) are not
  mine and were left alone. **Nothing was pushed.**

---

## Left / not done

* **The fill-level allocation idea of the dead child (`broker_ledger_step2_draft.py`)
  was NOT adopted.** Its `allocate_fills` / `real_journal_rows` / `_pick_claim`
  machinery replaced the stats key set and broke
  `test_join_signals_leaves_broker_numbers_untouched` and
  `test_join_signals_ignores_phantom_journal_rows` (`KeyError:
  'trades_with_journal_signal'`). **The draft is left untracked and unused.**
  The *goal* of that idea — raising the journal's metadata coverage — was
  reached a better way: aggregating the broker's fills to one row per exit
  order **before** the join lifted coverage from 29/1,693 to **88/223**
  (39.5%), and it also fixed the optimiser's per-trade counting.
  The draft can be deleted; its approach is superseded by
  `broker_view.aggregate_orders()`.
* `broker_trades.json` (the fill-level artifact) is still written by
  `broker_ledger.py`; `broker_view.load_view()` prefers `broker_fills.json`
  and falls back to it.
* The journal's own 214 rows remain incomplete by construction (11.4% of the
  broker's notional). Raising *that* needs the broker to tell us why a
  trade was taken, which it does not — Step 4 of the audit (excluding
  `CLEANUP_PHANTOM` rows from all statistics) is still open; the matcher
  and the join already ignore them.
* The ledger artifact (`broker_fills.json` etc.) is generated and
  **gitignored**; it is refreshed with `venv/bin/python3 broker_ledger.py`
  (read-only). The digest flags itself as stale when the journal's newest
  row is more than 15 minutes newer than the ledger's last fill.
