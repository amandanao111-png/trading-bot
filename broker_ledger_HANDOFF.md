# broker_ledger_HANDOFF.md — broker-derived ledger (Step 1 + Step 2)

**Date:** 2026-11-22 · **Scope:** read-only. GET only against the Alpaca paper account.
**Implements:** Step 1 (broker-derived fill ledger) + Step 2 (trade-level view + journal LEFT JOIN)
of `JOURNAL_COVERAGE_AUDIT.md` §5.

---

## What was built

### `broker_ledger.py` — new module, nothing else in the repo was modified

| Function | What it does |
|---|---|
| `fetch_fills()` | GET `/v2/account/activities?direction=asc&page_size=100&activity_types=FILL`, paginated with `page_token` = the **`id` of the LAST row** of the previous page. Returns one normalised row per fill. |
| `fetch_fees()` | GET the FEE activities (same pagination) → total fees (`net_amount`). |
| `fetch_positions()` | GET `/v2/positions` → the broker's own open book, used to cross-check the derived open position. |
| `derive_trades(fills)` | Per-symbol **FIFO** matching of fills into round trips: `qty`, `entry_price`, `exit_price`, `realised_pnl`, `entry_timestamp`, `exit_timestamp`, `side` (`long`/`short`), residual open lots, `closed` / `open_qty`. |
| `join_signals(trades, journal_rows)` | **LEFT JOIN** of the journal's signal metadata (`signal`, `confidence`, `reasons`, `exit_reason`) onto the derived trades, matched on `(symbol, side, qty, date-window)` (±1 day, qty within max(1 share, 5%)). Journal-only fields never overwrite broker-derived qty/price/P&L; where no journal row matches, the metadata stays `null`. |
| `cash_pnl(fills)` | Σ(sell notional) − Σ(buy notional) — the cash-flow tie-out line. |
| `main()` | Writes the three artifacts and prints the tie-out. |

`journal_matcher.py` is **not modified and not imported** — the fill-level matcher is a
separate function, because the input there is one row per journal entry/exit leg and here it
is one row per broker fill. The matching *semantics* (FIFO, oldest entry first, quantity
honoured, a partial take leaves a residual open position, unmatchable exits are flagged
rather than dropped) follow it.

**Read-only guarantees:** GET only. No POST/PUT/PATCH/DELETE anywhere, no `/v2/orders`
access at all, no order placement, modification or cancellation. Credentials are read with
`load_dotenv('.env', override=True)` and sent as `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY`,
the same style as `pnl_reconciled.py`.

### Generated artifacts (NOT committed — `.gitignore`d)

| File | Content |
|---|---|
| `broker_fills.json` | JSON array, **one row per fill** (1,879 rows). |
| `broker_trades.json` | JSON array, **one row per derived round trip** (1,693 rows = 1,692 closed round trips + 1 residual open lot). |
| `broker_ledger_last.json` | Small summary: counts, tie-out, per-symbol realised P&L, derived vs broker open positions, journal-join coverage. |

### `test_broker_ledger.py` — pytest, **no network**

Synthetic fill set only: long round trip (+100), short round trip (+200), partial close
(+50 realised / 5 residual open), two entries for one symbol matched oldest-first (FIFO),
cash P&L, the journal LEFT JOIN (broker numbers untouched, `null` where no journal row
matches, phantom rows ignored) and two static read-only guards.

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot
venv/bin/python -m pytest test_broker_ledger.py -q
# 10 passed in 0.02s
```

---

## How to run it

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot
venv/bin/python broker_ledger.py
```

Read-only against the live paper account; it fetches ~19 pages of fills, then writes the
three artifacts and prints the tie-out. It can be re-run at any time — it touches no
shared state.

---

## The numbers it reproduces (all verified, run of 2026-11-22)

| Line | Value |
|---|---:|
| Fills | **1,879** |
| Distinct filled `order_id`s | **1,309** |
| Symbols | **33** |
| First fill → last fill | **2026-02-26 → 2026-11-20** |
| `cash_pnl` = Σ(sell notional) − Σ(buy notional) | **$38,599.49** |
| fees | **−$9.76** |
| `net_cash_pnl` (= `pnl_reconciled_last.json`) | **$38,589.73** |
| FIFO realised over all fills | **$39,175.77** (1,692 round trips) |
| Cost basis of the still-open ABBV lot (2 sh @ $288.14) | **$576.28** |
| Open position after derivation | **ABBV +2, one lot** — matches `GET /v2/positions` |
| SLV realised | **$44,921.28** |
| All other 32 symbols | **−$5,745.51** |

**Identity, exact to the cent:** `38,589.73 + 9.76 + 576.28 = 39,175.77`
(cash P&L + fees + open-lot cost basis = FIFO realised P&L; both residuals print as
`0.000000`).

---

## What it does NOT yet do

- **No consumer is wired to it.** `auto_optimizer.py` and `bot_status_digest.py` are
  untouched — they still read `trade_journal.json`. This is a *ledger builder*, not a
  reporting change. Step 3 of the audit (report from the broker) is a separate decision.
- **It does not rewrite `trade_journal.json`.** The journal stays the metadata source
  (`signal`, `confidence`, `reasons`, `exit_reason`); the broker stays the source of
  quantity, price and P&L. Nothing writes to the journal, `v7_journal.json`,
  `trade_journal_v6.json`, `learned_stats.json` or the backups.
- **It does not touch the bot.** `auto_trade.py`, `learning.py`, `journal_matcher.py`,
  `auto_optimizer.py`, `bot_status_digest.py`, the cron jobs and the LaunchAgent are
  unchanged; the bot was not restarted (PID 73698 left running).
- **No orders were placed, modified or cancelled** — the module issues GET requests only.
- **Phantom rows are not yet excluded from statistics.** `join_signals()` ignores
  `CLEANUP_PHANTOM` / `cleanup_note` rows when joining, but Step 4 of the audit (excluding
  them from *all* statistics) belongs to the consumers, which are not wired yet.
- **Journal join coverage is low by construction:** 29 of 1,693 trades carry journal
  metadata; 1,664 have `null`. That is the audit's point, not a defect — the journal only
  ever recorded the current bot process's decisions. The journal rows are also matched
  one-to-one (a row is never reused), so coverage is a lower bound.
- **The join's qty tolerance is heuristic** (max of 1 share and 5%) because orders are
  placed chunked: one journal row can map to several broker fills and vice versa.

---

## Next step (not taken here)

Step 3: point `bot_status_digest` / `auto_optimizer` at `broker_trades.json` for realised
P&L, position and notional, keeping the journal for signal attribution only — and extend
the live read-time reconciliation pattern committed in `2d4fc35` the same way, never
writing to the raw journal file.
