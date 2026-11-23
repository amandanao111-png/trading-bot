# BLACKLIST_KELLY_HANDOFF — broker-backed blacklist + Kelly

**Status:** COMPLETE
**Repo:** /Users/amandaai/.openclaw/workspace/trading_bot
**Code commit:** `3861927f0862dbaa03e6b5e066cd80afcadb8b04` — *trading bot: route the blacklist and Kelly sizing through broker truth*
**Docs commit:** this file (see §8)
**Branch:** main, nothing pushed. HEAD was `00ef34a` at the start.

---

## 1. What changed

Two LIVE BUY-path consumers were still reading the STALE book
(`learned_stats.json` — a running tally of the RAW journal: 79 trades,
-$6,563.35 of P&L, `win_rate: null` — plus the RAW journal itself):

| Consumer | Read before | Now reads |
|---|---|---|
| `auto_trade.get_auto_blacklist()` (`auto_trade.py:1068`) | `load_stats()` + raw `load_journal()` | `learning.broker_symbol_stats()` |
| `auto_trade.kelly_position_pct()` (`auto_trade.py:121`) | `load_stats()` + raw `load_journal()` | `learning.broker_symbol_stats()` |

### The one definition of broker truth

`learning.broker_symbol_stats()` (new, `learning.py`) is the **only**
place the per-symbol broker numbers are computed. It calls
`learning.load_trades()` — which is already broker-backed:
`broker_view.load_view()` → `journal_matcher` → raw journal, rebuilt
at READ time — and aggregates **closed broker rows only**
(`source == "broker_ledger"`).

`auto_trade.py` does **not** import `broker_view`. It imports
`broker_symbol_stats` from `learning` only.

Per-symbol output:

```
symbol -> {n, wins, losses, flat, pnl, win_rate, avg_win, avg_loss, max_loss}
```

### The journal's role is unchanged

* The journal remains the ONLY source of `signal` / `confidence` /
  `reasons`. Neither new function reads or writes them.
* `learning.save_journal()` still **refuses** broker/reconciled rows
  (`FOREIGN_ROW_KEYS` check). The raw journal can never be overwritten
  with broker rows.
* `trade_journal.json` was not opened for writing at any point.

### Rules, unchanged in shape, re-sourced

* **Standard rule** — `win_rate < 0.50 AND pnl < -$100 AND n >= 3`, now
  on the broker's per-symbol total / wins / P&L.
* **Loss-outlier rule** (Tier 1.2) — `max_loss > 3 x avg_win`, now on
  the broker's avg win vs max loss **per symbol**, not the raw journal's.

### Degradation (a missing artifact can never block a trade)

`learning.broker_symbol_stats()` returns `{}` when the broker view is
unavailable — including when `load_trades()` has fallen back to the
reconciled/raw journal, because that fallback *is* the stale book.
Then:

* `get_auto_blacklist()` → **empty set** (blocks nothing).
* `kelly_position_pct()` → **0.005** (the conservative 0.5% probe).

Neither raises. `learning.LAST_LEDGER` carries the diagnostics:
`symbol_stats_ok`, `symbol_stats_symbols`, `symbol_stats_trades`,
`symbol_stats_error`.

---

## 2. The before/after blacklist

Measured **in one process** (`/tmp/bk_measure_after.py`): the BEFORE
column is the pre-change code path reproduced verbatim (it still reads
`learned_stats.json` + the raw journal); the AFTER column is the live
`auto_trade.get_auto_blacklist()`.

### BEFORE (stale book) — 8 symbols

```
DIA  GOOGL  IWM  MA  NVDA  PFE  SLV  XLE
```

### AFTER (broker book) — 22 symbols

```
AAPL AMD BAC COST DIA GOOGL INTC IWM JNJ JPM KO MA MSFT NVDA PFE PG
TSLA V WMT XLE XLK XLV
```

### The two rule components

| Set | Symbols |
|---|---|
| **Broker, standard rule only** (10) | AAPL INTC JNJ MA MSFT PFE PG V XLE XLK |
| **Broker, outlier rule only** (18) | AAPL AMD BAC COST DIA GOOGL IWM JNJ JPM KO MA NVDA PFE TSLA V WMT XLK XLV |
| **Broker, combined = the live blacklist** (22) | AAPL AMD BAC COST DIA GOOGL INTC IWM JNJ JPM KO MA MSFT NVDA PFE PG TSLA V WMT XLE XLK XLV |

### Wrongly blocked / wrongly allowed

| | Symbols |
|---|---|
| **Wrongly blocked before** (was blocked, now tradeable) | **SLV** only |
| **Wrongly allowed before** (now correctly blocked) | AAPL AMD BAC COST INTC JNJ JPM KO MSFT PG TSLA V WMT XLK XLV (15) |
| vs the **standard rule** — wrongly blocked | DIA GOOGL IWM NVDA SLV (5) |
| vs the **standard rule** — wrongly allowed | AAPL INTC JNJ MSFT PG V XLK (7) |

**The headline fix: SLV is unblocked.** The stale book blacklisted it
(4 trades, 1 win, -$206). The broker says 25 closed trades, 92.0% win
rate, **+$44,921.28** — the account's single biggest winner, and the
one the stale book was blocking hardest. It also carried a 1.3x tier
multiplier, so it was the biggest sizing opportunity in the book being
thrown away.

**And every one of the brief's "wrongly allowed" names is now blocked
by the standard rule:** AAPL (n=7, wr .429, -545), INTC (n=5, wr .200,
-1,781), JNJ, MSFT, PG (n=3, wr .000, -1,052), V, XLK.

---

## 3. The before/after Kelly table

`kelly_position_pct()` — fractional position size. 20 of 33 symbols
change. `broker` columns are the broker's own numbers.

| Symbol | broker n | broker wr | broker pnl | avg win | avg loss | max loss | BEFORE | AFTER |
|---|---|---|---|---|---|---|---|---|
| AAPL | 7 | .429 | -545.31 | 107.53 | 216.97 | 827.12 | 0.03000 | **0.00500** |
| ABBV | 6 | .500 | +160.38 | 115.38 | 61.92 | 158.12 | 0.01000 | **0.03000** |
| AMD | 12 | .750 | +259.77 | 154.08 | 375.64 | 824.58 | 0.02869 | **0.03000** |
| AMZN | 6 | .500 | +150.80 | 501.47 | 451.20 | 793.26 | 0.01000 | **0.02506** |
| BAC | 18 | .778 | +635.14 | 137.86 | 323.71 | 753.85 | 0.03000 | 0.03000 |
| COST | 4 | .500 | -679.26 | 6.27 | 345.90 | 657.90 | 0.01000 | **0.00500** |
| DIA | 6 | .667 | -108.69 | 77.35 | 209.04 | 385.66 | 0.00500 | 0.00500 |
| GLD | 2 | .500 | +2.00 | 136.26 | 134.26 | 134.26 | 0.01000 | 0.01000 |
| GOOGL | 7 | .571 | -179.64 | 211.03 | 341.26 | 633.48 | 0.00500 | 0.00500 |
| INTC | 5 | .200 | -1780.65 | 587.26 | 591.98 | 1434.86 | 0.01000 | **0.00500** |
| IWM | 5 | .600 | -556.76 | 57.60 | 364.78 | 521.40 | 0.00500 | 0.00500 |
| JNJ | 5 | .400 | -361.20 | 24.96 | 137.04 | 254.91 | 0.01000 | **0.00500** |
| JPM | 10 | .800 | +492.87 | 108.37 | 187.03 | 371.67 | 0.01000 | **0.03000** |
| KO | 5 | .600 | -334.70 | 37.37 | 223.41 | 444.70 | 0.01000 | **0.00500** |
| MA | 5 | .400 | -455.77 | 27.32 | 170.14 | 468.25 | 0.00500 | 0.00500 |
| META | 10 | .700 | +583.20 | 202.56 | 278.25 | 419.31 | 0.01000 | **0.03000** |
| MSFT | 5 | .400 | -238.95 | 177.44 | 197.94 | 352.65 | 0.01000 | **0.00500** |
| NVDA | 7 | .571 | -432.20 | 65.51 | 231.41 | 612.03 | 0.00500 | 0.00500 |
| PFE | 6 | .333 | -1007.70 | 22.10 | 262.98 | 538.65 | 0.00500 | 0.00500 |
| PG | 3 | .000 | -1051.88 | 0.00 | 350.63 | 600.99 | 0.01000 | **0.00500** |
| QQQ | 8 | .750 | +779.73 | 142.83 | 38.63 | 47.31 | 0.03000 | 0.03000 |
| **SLV** | **25** | **.920** | **+44921.28** | 1974.11 | 241.59 | 350.84 | 0.00500 | **0.03000** |
| SPY | 5 | .600 | +5.59 | 19.94 | 27.11 | 41.75 | 0.01000 | **0.02804** |
| TLT | 2 | .500 | -15.52 | 67.90 | 83.42 | 83.42 | 0.01000 | 0.01000 |
| TSLA | 3 | .667 | -198.30 | 0.81 | 199.91 | 199.91 | 0.01000 | **0.00500** |
| UNH | 12 | .833 | +1884.25 | 216.57 | 140.75 | 180.65 | 0.01000 | **0.03000** |
| V | 5 | .400 | -763.62 | 70.89 | 301.80 | 458.96 | 0.01000 | **0.00500** |
| VOO | 1 | .000 | -43.23 | 0.00 | 43.23 | 43.23 | 0.01000 | 0.01000 |
| WMT | 8 | .625 | -1005.09 | 117.07 | 530.15 | 718.44 | 0.00500 | 0.00500 |
| XLE | 4 | .250 | -221.19 | 330.44 | 183.88 | 469.10 | 0.00500 | 0.00500 |
| XLF | 6 | .500 | +332.02 | 192.35 | 81.68 | 172.87 | 0.01000 | **0.03000** |
| XLK | 6 | .333 | -848.41 | 155.79 | 290.00 | 470.68 | 0.01000 | **0.00500** |
| XLV | 4 | .500 | -203.19 | 1.60 | 206.39 | 206.39 | 0.01000 | **0.00500** |

Reading the table:

* **AAPL: 3.0% → 0.5%.** The stale book sized a broker loser (n=7,
  wr .429) at the 3% cap; the broker's numbers put it at the minimal
  probe. It is also now blacklisted, so it will not be entered at all.
* **SLV: 0.5% → 3.0%.** 25 trades, 92% win rate, +$44,921 — the capped
  half-Kelly size, and now reachable at all.
* **The winners get sized up** (ABBV, AMD, AMZN, JPM, META, SPY, UNH,
  XLF, SLV) and **the losers get sized down** (AAPL, COST, INTC, JNJ,
  KO, MSFT, PG, TSLA, V, XLK, XLV).
* The unchanged ones were already at the 1% / 3% / 0.5% defaults or
  the cap in both books.

**Runtime cost:** `get_auto_blacklist()` went from ~2 ms to **7.2 ms**,
`kelly_position_pct()` is **6.9 ms** (both rebuild the broker view at
read time). `get_auto_blacklist()` is called per symbol at
`auto_trade.py:640`, so the worst case for a 33-symbol cycle is
**~465 ms** — one broker-view rebuild per call. No caching was added,
because the "rebuilt at read time, live not a snapshot" property is the
point.

---

## 4. Verification — the decision path still ties to the broker

All measured in one process against the current artifacts (regenerated
2026-11-23 00:50:15Z, 1,879 fills, 1,309 distinct orders, 33 symbols).

| Check | Expected | Measured | |
|---|---|---|---|
| `get_optimal_confidence()` | 50 | **50** | ✅ |
| `analyze_performance()` win rate | 61.71% | **61.711711711711715%** | ✅ |
| `analyze_performance()` total P&L | +$39,175.77 | **+39175.77** | ✅ |
| `analyze_performance()` trades | 222 | **222** (223 considered, 1 breakeven) | ✅ |
| realised FIFO == cash + open-lot cost | 39175.77 | cash 38599.49 + 576.28 = **39175.77** | ✅ |
| net cash | 38,589.73 | 38599.49 + fees(-9.76) = **38589.73** | ✅ |
| fees | -9.76 | **-9.76** | ✅ |
| open position == broker | ABBV 2.0 | **ABBV 2.0** (`open_positions_match: true`) | ✅ |
| open lot | ABBV 2 @ 288.14, cost 576.28 | **qty 2.0, avg_price 288.14, cost_basis 576.28** | ✅ |
| `pnl_source` | broker | **broker_fills.json** | ✅ |
| broker view freshness | not stale | `ledger_gap_seconds 4.571`, **`stale: false`** | ✅ |

`broker_view.load_view()` summary: `ok: true`, 1,879 fills, 223 trades,
1 open position, realised 39,175.77, cash 38,599.49, notional 4,976,769.47,
open-lot cost basis 576.28, journal join 214 rows / 223 trades / 88 with a
journal signal / 135 without.

---

## 5. The confidence bucket table — REPRODUCED

The brief flagged the earlier "67 / 38 / 24 / 9 / 2" numbers as a
measurement error. **I reproduced the corrected table independently and
it is exactly right.** Over the **223 closed broker exit-orders**, the
journal's `confidence` (LEFT JOINed onto the broker rows) gives:

| threshold | n | wins | win rate | Wilson 95% lower bound |
|---|---|---|---|---|
| 30 | 70 | 23 | 0.3286 | 0.2300 |
| 35 | 70 | 23 | 0.3286 | 0.2300 |
| 40 | 40 | 19 | 0.4750 | 0.3294 |
| 45 | 26 | 13 | 0.5000 | 0.3206 |
| 50 | 10 | 7 | 0.7000 | **0.3968** |
| 55 | 2 | 2 | 1.0000 | 0.3424 |

**70 of the 223 closed broker trades carry a journal confidence.** The
corrected table in the brief (70 / 70 / 40 / 26 / 10 / 2) matches my
measurement exactly; the earlier 67/38/24/9/2 was indeed wrong.

The gate stays at **50** — the first bucket with `n >= 3` and
`wr >= 0.6`. My measurement does not contradict it.

### ⚠️ The n=10 caveat — stated plainly, next to the gate claim

**At n=10 the Wilson 95% lower bound on that 0.700 win rate is
0.3968 — roughly 0.40.** The winning bucket is **thin**: 7 wins out of
10 trades, and a 95% confidence interval that reaches down to a 40%
win rate. **That bucket is not statistically distinguishable from a coin
flip.** The gate value 50 rests on a sample of ten trades.

What actually supports the gate is the **trend** across buckets:
**0.329 → 0.475 → 0.500 → 0.700**. Monotonically increasing win rate
as the confidence threshold rises, over 70 trades carrying a confidence
at all. That trend — not the n=10 bucket on its own — is the evidence
for the gate. Anyone quoting "70% win rate" without the n=10 and the
0.40 lower bound is overstating it.

---

## 6. Findings that CONTRADICT the brief

### 6a. The brief's "broker-truth blacklist" is the STANDARD rule only — the live blacklist is 22 symbols, not 10

The brief states the broker-truth blacklist as
`AAPL INTC JNJ MA MSFT PFE PG V XLE XLK` (10 symbols), labelled
"standard rule". That measurement **is** correct — I reproduce it
exactly. But the brief also says (item 3) to **keep the loss-outlier
rule** and base it on broker P&L (avg win vs max loss per symbol).

**Those two statements do not hold simultaneously.** Once the
loss-outlier rule is measured on the broker's P&L instead of the raw
journal's, it fires on **18 symbols** — 12 more than the standard rule
— and the live blacklist becomes **22 symbols**:

```
outlier-rule additions (12): AMD BAC COST DIA GOOGL IWM JPM KO NVDA
                              TSLA WMT XLV
```

I implemented the rule as the brief specifies it (kept, broker-sourced,
same `max_loss > 3 x avg_win` shape, same `n >= 3` gate). I did **not**
silently narrow it.

**Consequence: DIA, GOOGL, IWM and NVDA are still blocked after the
change.** The brief expected them to be unblocked. They are not, because
the loss-outlier rule catches them on broker truth:
DIA (max loss 385.66 > 3x77.35), GOOGL (633.48 > 3x211.03),
IWM (521.40 > 3x57.60), NVDA (612.03 > 3x65.51).

Note this cuts the other way too: on the broker's own numbers **all
four are net-negative** (DIA -108.69, GOOGL -179.64, IWM -556.76,
NVDA -432.20). They only escape the standard rule because their win
rate is >= 50%. So calling them "wrongly blocked" is arguable — they are
losing money on the broker, just with a high hit rate, which is
exactly the PFE pattern the outlier rule was written for. The stale
book's reason for blocking them was bogus; the new reason is not.

### 6b. Three of the twelve newly-blocked symbols are broker-net-positive

`BAC` (+$635.14, 78% win rate), `AMD` (+$259.77, 75%) and
`JPM` (+$492.87, 80%) are blocked purely by the loss-outlier rule:
each has one loss larger than 3x its average win (BAC 753.85 > 3x137.86,
AMD 824.58 > 3x154.08, JPM 371.67 > 3x108.37). Blocking a name with a
78% hit rate and positive P&L because of a single historical loss is
the rule working exactly as written — and it is worth an operator's
attention.

**Net effect on the account's own numbers:** the 12 newly-blocked
symbols are collectively **-$2,308** on the broker, while the symbol
freed (SLV) is **+$44,921** at a 92% win rate. So the change as
implemented is strongly positive by the broker's own evidence — but if
the intent was the 10-symbol set, the fix is to require the outlier
rule's symbol to be net-negative (which drops BAC/AMD/JPM and leaves
COST, DIA, GOOGL, IWM, KO, NVDA, TSLA, WMT, XLV still blocked), or to
drop the outlier rule entirely (the 10-symbol set).

**This is a policy decision, so I left it as the brief specified and
flagged it here rather than deciding it silently.** One line in
`auto_trade.get_auto_blacklist()` changes it either way.

### 6c. Everything else in the brief checked out

Every per-symbol number in the brief reproduced exactly: SLV n=25,
+$44,921.28, wr .92; AAPL n=7, wr .43, -545; INTC n=5, wr .20, -1,781;
PG n=3, wr .00, -1,052; 223 closed broker exit-orders; 70 trades
carrying a journal confidence; the identities in §4. The brief's
"wrongly allowed" list (AAPL, INTC, JNJ, MSFT, PG, V, XLK) is exactly
the standard rule's set minus what was already blocked — all seven are
now blocked.

---

## 7. Tests

New file: **`test_blacklist_kelly.py`** — 22 tests, all offline
(synthetic broker fixtures; the live Alpaca fetch is never called).

* broker-backed blacklist (SLV not blocked; AAPL/PFE blocked; the
  `n >= 3` sample gate)
* the stale stats file has **no** say over the blacklist or the Kelly
  size (the regression this change exists to kill)
* the loss-outlier rule measured on broker P&L
* broker-backed Kelly (win rate / n / avg win / avg loss), the negative
  edge probe, the unknown-symbol 1% default, the 3% cap
* **conservative fallback** when the broker artifact is missing: empty
  blacklist, 0.5% probe — tested both with a stubbed view and through
  the **real** read path with the ledger files absent
* a broker view that raises, and a stats helper that raises → still
  degrades safely, never raises
* the journal fallback is never used as broker truth
* **write-path refusal**: `save_journal()` still refuses broker rows
  and reconciled rows; the raw journal's md5 is unchanged after calling
  `get_auto_blacklist()` and `kelly_position_pct()`
* live identities: realised == cash + open-lot cost, cash + fees ==
  net cash, derived open position == the broker's, the gate is a sane
  threshold (and is 50), and the broker book is not the stale book

**Full suite (after the restart):**

```
$ cd trading_bot && venv/bin/python3 -m pytest -q
159 passed, 7 subtests passed in 13.66s
```

---

## 8. The restart proof

The suite was green **before** the restart. Restart method: the
repo's established one — `launchctl kickstart -k gui/501/ai.nova.trading-bot`
(a restart of the running `ai.nova.trading-bot` job; **no plist,
schedule, cron or scheduler was modified** — the job's
`StartCalendarInterval` at 14:35 on weekdays is unchanged).

```
OLD PID    : 91754   started Sun Nov 22 21:13:09 2026
restart    : launchctl kickstart -k gui/501/ai.nova.trading-bot
NEW PID    : 98365   started Mon Nov 23 00:58:45 2026   RSS 95,184 KB

auto_trade.py mtime : 1795395316  (2026-11-23 00:55:16 GMT)
learning.py   mtime : 1795395291  (2026-11-23 00:54:51 GMT)
NEW PID start epoch : 1795395525  (2026-11-23 00:58:45 GMT)

PROOF: 1795395525 > 1795395316   (PID start time > auto_trade.py mtime)  ✅
PROOF: 1795395525 > 1795395291   (PID start time > learning.py   mtime)  ✅
OLD PID 91754: gone ✅
```

**`trades.err.log` — byte-identical before and after:**

```
before : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
after  : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
```

Unchanged since Oct 24 — the restart produced **zero** stderr.

**`trade_journal.json` — byte-identical:**

```
mtime 1795198407  size 77569  md5 3e57f7e7125a09067c9259c31cf94668
```

**`learned_stats.json` — byte-identical:**

```
mtime 1795346174  size 4520  md5 35ab16ce258f83ddae189e6f83c654a0
```

The live process wrote the new broker-backed blacklist on startup:

```json
{ "blacklist": ["AAPL","AMD","BAC","COST","DIA","GOOGL","INTC","IWM",
                 "JNJ","JPM","KO","MA","MSFT","NVDA","PFE","PG","TSLA",
                 "V","WMT","XLE","XLK","XLV"],
  "generated": "2026-11-23T00:55:57.267819",
  "source": "broker" }
```

`trades.log` shows the new process starting cleanly and waiting for the
market open ("🚀 Starting V9 Trading Loop … ⏰ 19:58 ET - Market CLOSED").

---

## 9. Constraints honoured

* **GET only against the broker.** No POST/PUT/PATCH/DELETE anywhere;
  `/v2/orders` was never touched; **no order was placed, modified or
  cancelled**. This change makes no network call at all — the broker
  view is read from the already-generated ledger artifact on disk.
* **`trade_journal.json` was not written** — md5, mtime and size are
  unchanged (§8). The journal remains the signal-attribution source.
* **`learned_stats.json` was not written** — md5, mtime and size are
  unchanged (§8).
* **No cron, LaunchAgent, plist or scheduler was modified.** The bot was
  restarted with `launchctl kickstart -k` (restart only, no
  configuration change) — the same mechanism the previous step used.
* **Nothing was pushed.** The branch is ahead of `origin/main` and
  unpushed.
* **Only my own files are committed:** `auto_trade.py`, `learning.py`,
  `test_blacklist_kelly.py` (code commit `3861927`) and this handoff
  (docs commit). The runtime churn in the tree (`auto_blacklist.json`,
  `position_state.json`, `symbol_position.json`, `evolution.json`,
  `equity_curve_v6.json`, `trades.log`, `disabled_features.json`,
  `earnings_sentiment.json`, `time_blocklist.json`, `v7_journal.json`)
  and the previous sessions' untracked scratch files (`pnl_*.py`,
  `broker_ledger_step2_draft.py`, `_fills_cache.json`,
  `pnl_reconciled_last.json`, `PNL_RECONCILE_HANDOFF.md`) were left
  alone.

---

## 10. Left / not done

* **The loss-outlier rule's blast radius is a policy call** (§6b). Left
  exactly as the brief specified; flagged, not decided.
* **`get_weekly_report()`** still reads the broker view (changed by the
  previous step) — not in scope here.
* **`evolution.py`** still reads the raw journal, deliberately. It is
  not in the `auto_trade` runtime path.
* **No caching.** Each blacklist/Kelly call rebuilds the broker view
  (~7 ms). If the per-cycle cost ever matters, an mtime-keyed cache on
  `broker_fills.json`/`broker_trades.json` would be the safe shape
  (still live, not a snapshot) — but it was not needed today.
