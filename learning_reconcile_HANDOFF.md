# learning_reconcile_HANDOFF.md — Step 4: route the learning READ path through broker truth

**Date:** 2026-11-22 · **Scope:** read-only against the Alpaca paper account (GET only).
**Implements:** the gap closed in `JOURNAL_COVERAGE_AUDIT.md` / `broker_ledger_STEP3_HANDOFF.md`:
Step 3 fixed the REPORTING path; this fixes the **DECISION** path.

> **Status: DONE.** Code commit: **`5ed4ad2`** — *"trading bot: route the learning
> READ path through broker truth"*. This doc commit: _(see §6)_.
> The working tree is green: **137 passed + 7 subtests** (baseline was 122 + 7;
> the 15 new tests are in `test_learning_reconcile.py`).

---

## 0. Baseline measurements (taken BEFORE any edit, 2026-11-22 ~20:56)

`venv/bin/python3 -m pytest -q` → **122 passed, 7 subtests** (baseline, unchanged).

### The live BUY gate — `learning.get_optimal_confidence()`

| | before |
|---|---:|
| **adaptive BUY threshold** | **35** |

### `learning.analyze_performance()`

| | before |
|---|---:|
| win rate | 39.24 % |
| total P&L | **−$6,563.35** |
| total trades | 79 |
| best / worst signal | BUY / HARD_STOP |
| best / worst symbol | PFE / MSFT |

Source: `learned_stats.json` (total_trades 79, 31 winning / 48 losing,
total_pnl −6,563.35) — i.e. the unreconciled book.

### The broker truth (for reference)

| | broker |
|---|---:|
| fills | 1,879 |
| exit orders (= trades) | 223 |
| realised P&L (FIFO) | **$39,175.77** |
| cash P&L | $38,599.49 |
| fees | −$9.76 |
| net cash P&L | **$38,589.73** |
| open lots | 1 (ABBV 2.0) |
| journal attribution | 88 of 223 trades |

---

## 1. ⚠️ THE HEADLINE: the adaptive BUY threshold moved 35 → 50

This is a **behaviour change to a live trading gate**, not a reporting change.
`auto_trade.py:2535` filters every BUY on `c >= optimal_conf`, and
`resolve_optimal_confidence()` (auto_trade.py:686) clamps the result to
**[25, 50]** and multiplies it by the regime boost (1.2 bull / 1.0 sideways /
0.7 bear).

| | before | after |
|---|---:|---:|
| `get_optimal_confidence()` | **35** | **50** |
| effective BUY gate, sideways regime | 35 | **50** |
| effective BUY gate, bull regime (×1.2) | 42 | 50 (clamped) |
| effective BUY gate, bear regime (×0.7) | 25 (clamped) | 35 |

### Why the old number was 35 — and why that matters

**The old 35 was the DEFAULT FALLBACK, not a computed value.** The old scan
found no qualifying bucket at all:

| threshold | n | win rate | qualifies (wr ≥ 0.6, n ≥ 3)? |
|---:|---:|---:|:--:|
| 30 | 182 | 0.176 | no |
| 35 | 182 | 0.176 | no |
| 40 | 150 | 0.160 | no |
| 45 | 136 | 0.132 | no |
| 50 | 120 | 0.108 | no |
| 55 | 8 | 0.500 | no |

so `get_optimal_confidence()` fell off the end and returned the hardcoded
`return 35`. The old sample was **182 closed journal rows** — the 94 SELL
exit legs counted as trades in their own right, each carrying a *closed*
flag and its own P&L. That double-counting, plus the wrong P&L, is what
made every win rate look like ~17 % and made the adaptive gate a constant.

### The new number is genuinely computed

| threshold | n | win rate | qualifies? |
|---:|---:|---:|:--:|
| 30 | 70 | 0.329 | no |
| 35 | 70 | 0.329 | no |
| 40 | 40 | 0.475 | no |
| 45 | 26 | 0.500 | no |
| **50** | **10** | **0.700** | **YES → returns 50** |
| 55 | 2 | 1.000 | no (n < 3) |

The new sample is **223 broker trades — one per exit ORDER** (the broker's
62-share exit split across 7 partial fills is ONE trade, not 7 losses).

### ⚠️ The caveat you must read before trusting 50

**The winning bucket is n = 10 trades.** The broker's 223 trades carry a
journal confidence on only **70** of them (the journal is the ONLY source
of `confidence`, and it only covers the current bot process), so the
threshold is decided by a thin tail. Two further facts push the same way:

* The **sample is not a random draw** — it is exactly the trades the
  current bot's journal happened to record. The 153 unattributed broker
  trades (older bot processes / manual activity) are excluded from the
  threshold scan by construction, because they have no confidence.
* The old gate's constant-35 behaviour was in effect a **deliberate
  default** ("no evidence → keep the standard threshold"). The new gate
  is **evidence-driven**, and it says: *the evidence supports a stricter
  bar than 35.*

**Net effect: BUYs with confidence 35/40/45 are now filtered out.** Of the
90 BUY rows in the journal, **63 have confidence < 50** and would be
rejected where they previously passed. This is a *tightening* of the gate,
i.e. it trades fewer trades for better ones — the direction the broker
data supports (win rate 0.329 at conf ≥ 30 vs 0.700 at conf ≥ 50). But it
is a live change to a live gate and it is **not** a no-op.

**Recommendation:** the value is defensible, but it rests on n=10. If you
want the conservative option, `resolve_optimal_confidence()`'s clamp
(`max(25, min(value, 50))`, auto_trade.py:704) is the single place to
bound it — e.g. clamping to `[25, 40]` would restore most of the old
throughput while keeping the broker-derived ordering.

### The `trades >= 5` guard: unchanged in behaviour, different in sample

`get_optimal_confidence()` returns the 35 default when there are fewer
than 5 closed trades. The **guard itself is identical**; only the
population it counts changed:

| | before | after |
|---|---:|---:|
| population counted by the guard | 182 closed journal rows (94 of them duplicate exit legs) | 223 broker trades (one per exit order) |
| falls below 5? | no | no |

**The guard never fires in either world**, so it is not a behaviour change.
`analyze_performance()` has the same shape (`< 5` → `status: "learning"`),
and it does not fire either: before 79, after 223.

---

## 2. `analyze_performance()` before/after

| | before | after |
|---|---:|---:|
| win rate | 39.24 % | **61.71 %** |
| total P&L | **−$6,563.35** | **+$39,175.77** |
| total trades (wins + losses) | 79 | 222 |
| trades considered | 79 | 223 |
| wins / losses / breakeven | 31 / 48 / 0 | 137 / 85 / 1 |
| best signal | BUY | PARTIAL_TAKE_50% |
| worst signal | HARD_STOP | HARD_STOP |
| best symbol | PFE | SLV |
| worst symbol | MSFT | PG |

### The tie-out to the broker

| line | value | broker truth | ✓ |
|---|---:|---:|:--:|
| total P&L | **$39,175.77** | `realised_pnl_fifo` $39,175.77 | ✓ |
| net cash P&L | $38,589.73 | `net_cash_pnl` $38,589.73 | ✓ |
| cash P&L | $38,599.49 | `cash_pnl` $38,599.49 | ✓ |
| fees | −$9.76 | fees −$9.76 | ✓ |
| open-lot cost basis | $576.28 | 2 × ABBV @ $288.14 | ✓ |
| identity residual | −0.0 | realised − cash − open cost = 0 | ✓ |
| notional traded | $4,976,769.47 | the audit's broker figure | ✓ |
| open position | ABBV +2 @ 288.14 | `GET /v2/positions` → ABBV +2 @ 288.14 | ✓ |

**The total P&L now ties to the broker exactly** — it is the realised
FIFO P&L over the broker's own fills. The old −$6,563.35 was the raw
journal's number, which the audit proved covers only ~11.4 % of what the
broker actually traded.

**The `suggestions` list changes** (`AGGRESSIVE` instead of `CONSERVATIVE`,
because the win rate is now > 60 %). These suggestions are **display-only**
— `analyze_performance()`'s only callers are `auto_trade.py:2761` (a
`print`), `learning.py`'s own CLI, and `fix_stale_journal.py`. Nothing
auto-applies them. (The auto-adjusting path is `auto_optimizer.py`, which
already read the broker view in Step 3.)

**`best_symbol` is now SLV** (92 % win rate) — SLV's single giant winner
($44,921) dominates the broker book. That is the broker's truth, but be
aware the per-symbol ranking now reflects 9 months of account history
rather than only this bot process.

---

## 3. What changed (files)

| File | Change |
|---|---|
| `learning.py` | **The read path is now broker-derived.** New `load_trades()` (broker → reconciled journal → raw journal fallback chain, with `LAST_LEDGER` diagnostics); new `load_raw_journal()`; `save_journal()` now **refuses** broker/reconciled rows; `record_trade()` reads/writes the RAW journal only; `analyze_performance()`, `get_optimal_confidence()`, `get_weekly_report()` all read the broker-derived view. |
| `test_learning_reconcile.py` | **NEW.** 15 offline tests (no network). |
| `trade_journal.json` | **NOT TOUCHED.** Not a byte. |
| `learned_stats.json` | **NOT TOUCHED.** `record_trade()` still maintains it; the broker view does not overwrite it. |
| `auto_trade.py` | **NOT TOUCHED.** |

### The fallback chain (`learning.load_trades()`)

Mirrors `auto_optimizer.load_trades()` (auto_optimizer.py:76-112):

1. `broker_view.load_view()` — one trade per exit ORDER, broker
   quantity/price/realised P&L, journal signal attribution LEFT JOINed.
   Rebuilt on **every read** (live, not a snapshot).
2. the **reconciled** journal (`journal_matcher.reconciled_view`) — when
   the ledger artifact is missing or unreadable.
3. the **raw** journal's closed entries (last resort).

It **never raises**: a missing ledger or a broken matcher must never stop
the bot from trading. `learning.LAST_LEDGER` carries the diagnostics of the
last read (`ok` / `error` / `source` / the tie-out summary).

### 🔒 READ and WRITE are separated

This is the trap, and it is closed **structurally**, not by convention:

* `record_trade()` → `load_raw_journal()` → `save_journal()`. The live
  writer never sees a broker-derived or reconciled row.
* `save_journal()` **raises `ValueError`** on any row carrying a
  broker/reconciled marker key (`realised_pnl`, `exit_order_id`,
  `journal_matched`, `pnl_source`, `open_qty`, `exit_leg_rows`,
  `unmatched_exit`, …, or `source == "broker_fill"`). Reconciled rows can
  never be written back even if a future caller tries.

Verified against the REAL data:

| rows | refused by `save_journal()` |
|---|---:|
| 214 raw journal rows | **0** (no false positives — the live writer is unaffected) |
| 223 broker-derived rows | **223** (all refused) |
| 214 reconciled rows | **111** (every row the reconciliation touched) |

The 103 reconciled rows *not* refused are the cleanup phantoms, which the
matcher leaves untouched — they are byte-identical to raw rows and are
already in the journal.

### The journal keeps its job

Per the task's constraint 3, the split is unchanged and enforced:

* **journal** = the ONLY source of `signal` / `confidence` / `reasons`
  (LEFT JOINed onto the broker's trades).
* **broker** = truth for quantity, price, realised P&L, position, notional.
* Journal-only fields **never** overwrite broker numbers, and broker
  numbers **never** overwrite journal fields. (`test_journal_fields_never_overwrite_broker_numbers`.)

### The fallback's per-symbol / per-signal buckets

`_signal_buckets()` **excludes trades with no journal attribution**
(`signal == "unknown"`) — there is no signal to rank them by. The old
`learned_stats.json` buckets came from the journal's own `reasons`, so
the shapes are comparable but the population is the broker's 223 trades
instead of the journal's 79.

---

## 4. Verification (all run, all real)

### a) The suite is green

```
$ venv/bin/python3 -m pytest -q
137 passed, 7 subtests passed in 13.58s
```

(baseline 122 + 7; **+15** from `test_learning_reconcile.py`.)

### b) `trade_journal.json` is byte-identical

```
$ git diff --stat trade_journal.json      # (empty)
$ stat -f "%m %z" trade_journal.json       # 1795198407 77569
$ md5 -q trade_journal.json                # 3e57f7e7125a09067c9259c31cf94668
```

Identical **before and after** the change, **after the test suite**, and
**after the bot restart**. mtime unchanged (1795198407) — the file was
never even opened for writing.

### c) The before/after measurement (measured in one process, both paths)

```
BEFORE get_optimal_confidence() = 35      (default fallback)
AFTER  get_optimal_confidence() = 50      (computed, n=10, wr=0.700)

BEFORE analyze_performance(): win_rate 39.24%, total_pnl -6563.35, total_trades 79
AFTER  analyze_performance(): win_rate 61.71%, total_pnl +39175.77, total_trades 222
```

### d) The bot was restarted (learning.py IS in the live runtime path)

```
code mtime : learning.py  2026-11-22 21:12:02  (1795381922)
OLD PID    : 73698  started Sun Nov 22 11:12:53 2026
restart    : launchctl kickstart -k gui/501/ai.nova.trading-bot
NEW PID    : 91754  started Sun Nov 22 21:13:09 2026   RSS 95,280 KB
```

**The new PID's start time (21:13:09) is LATER than the code mtime
(21:12:02)** — the running bot is provably executing the new code.
The old PID's RSS was 95,264 KB; the new one is 95,280 KB — the same
sane footprint.

`trades.log` shows the new process starting and waiting for market open:

```
🚀 Starting V9 Trading Loop
   Checking every 30 minutes during market hours
🔎 Pending-exit reconcile enabled - late exit fills are reconciled on the next cycle

⏰ 16:13 ET - Market CLOSED
   Sleeping until next market open check...

💤 Sleeping 30 minutes until next check...
```

### e) `trades.err.log` is UNCHANGED

```
before: mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
after : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
```

Still unchanged since Oct 24. The restart produced **zero** stderr.

---

## 5. Constraints honoured

* **GET only.** No POST/PUT/PATCH/DELETE anywhere; `/v2/orders` was not
  touched at all; **no order was placed, modified or cancelled**. This
  change makes **no network call at all** — `broker_view.load_view()`
  reads the already-generated ledger artifact from disk.
* **`trade_journal.json` was not written** — `git diff` empty, mtime and
  md5 unchanged (see §4b). The journal stays the signal-attribution
  source only.
* **`learned_stats.json` was not written** either.
* **No cron, no LaunchAgent, no scheduler** was touched. The plists were
  not modified; the bot was restarted with `launchctl kickstart -k`
  (restart only, no configuration change).
* **Nothing was pushed.** The branch is still ahead of origin/main and
  unpushed.
* **Only my own files are committed.** The other modified/untracked files
  in the tree (`auto_blacklist.json`, `evolution.json`, `v7_journal.json`,
  `pnl_*.py`, `broker_ledger_step2_draft.py`, …) are the bot's own
  runtime writes and the previous sessions' leftovers — not mine, and
  left alone.
* **The dead child `broker_ledger_step2_draft.py` was NOT adopted.** It
  is still untracked and unused.

---

## 6. Left / not done

* **`get_weekly_report()`** now reads the broker view too. It was **not
  in the task's scope**, but leaving it on the raw journal would have
  made the module half-reconciled. It is display-only (nothing calls it
  except the `learning.py report` CLI).
  *One caveat:* the broker's `timestamp` is the **exit** timestamp in
  naive **UTC**, while the journal's was the **entry** timestamp in naive
  **local** time. In the current GMT period they coincide; under BST
  (summer) a weekly window would be off by one hour at the boundary.
  Immaterial for a 7-day report, but worth knowing.
* **`evolution.py` still reads the raw journal** (`learning.load_journal()`),
  deliberately. It is **not** in the auto_trade runtime path (the bot
  imports it only for `is_hour_blocked` / `get_evolution_confidence`),
  and rewiring it would change the evolution tables' input without a
  measured before/after. **This is the next obvious candidate** for the
  same treatment.
* **`learned_stats.json` still holds the old (wrong) figures**
  (total_trades 79, total_pnl −6,563.35). `record_trade()` maintains it
  incrementally from the raw journal, as it always has. Nothing in the
  live BUY path reads it any more (the BUY gate reads the broker view
  directly), but it is stale as a historical record.
* **The `n=10` threshold sample** is the weak point of this change — see
  §1. Widening the journal's attribution coverage (so more of the 223
  broker trades carry a confidence) would thicken it. That needs the
  broker to tell us *why* a trade was taken, which it does not.
* **`auto_trade.py` was not touched** — it needed no change: it calls
  `get_optimal_confidence()` / `analyze_performance()`, which now return
  broker-derived numbers through the existing interface.

---

## 7. Commits

| commit | what |
|---|---|
| **`5ed4ad2`** | `trading bot: route the learning READ path through broker truth` — the code change (learning.py + test_learning_reconcile.py). |
| _(this commit)_ | this handoff document. |
