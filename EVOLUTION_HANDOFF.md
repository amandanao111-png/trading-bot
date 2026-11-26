# EVOLUTION_HANDOFF.md — rewiring evolution.py onto BROKER TRUTH

**Owner:** subagent #4 (label `evolution-broker-truth`)
**Started:** Mon 2026-11-23 02:07 GMT (Europe/London)
**Repo:** /Users/amandaai/.openclaw/workspace/trading_bot
**Branch:** main — HEAD at start `5f90eba` (13 commits ahead of origin/main) — **NEVER PUSH**
**Status:** ✅ DONE

---

## 1. What this was

evolution.py was the LAST consumer still reading the STALE raw book. It is a
LIVE gate: `auto_trade.py:2253` runs `_evo.run_evolution(verbose=True)` once a
day after the close (16:00-20:00 ET gate), and evolution.py WRITES
`symbol_confidence.json`, `symbol_position.json`, `time_blocklist.json` and
`disabled_features.json`. `auto_trade.py:2341` (`is_hour_blocked`) and
`auto_trade.py:2618` (`disabled_features()`) then FILTER live BUY decisions
with them. So a stale number here blocked or un-blocked real money.

Plan (as written BEFORE any change):
1. Capture BEFORE artifacts + BEFORE per-symbol numbers (broker vs journal).
2. Rewire evolution.py so EVERY statistical input comes from BROKER truth via
   `learning.load_trades()` / `learning.broker_symbol_stats()`, falling back to
   the raw journal ONLY when the broker view is unavailable.
3. Journal rows used ONLY for journal-only fields (signal, confidence, reasons,
   timestamp). Never for qty / price / realised P&L / win rate / open positions.
4. A missing broker artifact degrades CONSERVATIVELY (no tuning change),
   never blocks a trade, never crashes.
5. Measure BEFORE vs AFTER.
6. Add `test_evolution_broker_truth.py`; keep the existing suite green.
7. Restart the bot; prove new PID start epoch > evolution.py mtime; prove
   trades.err.log md5 and trade_journal.json md5 unchanged.
8. Commit ONLY evolution.py, the new test, this handoff, and the small
   `learning.py` additive change. NEVER PUSH.

---

## 2. Baselines captured (BEFORE any change)

| Item | Value |
|---|---|
| HEAD | `5f90ebaf62928d83fdb89ed4e02f9d63526110e2` |
| Bot PID (before) | **98365**, started `Mon Nov 23 00:58:45 2026`, start epoch **1795395525** |
| evolution.py mtime (before) | epoch **1794312732** |
| md5 trades.err.log (before) | `d0824e9eeb499326f02f019141a719da` (mtime Oct 24 14:42 — untouched) |
| md5 trade_journal.json (before) | `3e57f7e7125a09067c9259c31cf94668` |

Before-artifact copies: `/tmp/evo_before/` (also `/tmp/evo_after_dir_before/`).
Measurement harness: `/tmp/evo_measure.py` — it redirects all four output
paths into a temp dir, so the live files are never touched by a measurement
run. It reproduces the live artifacts **byte-for-byte apart from the
`updated` stamp** (verified with `diff`).

---

## 3. What the evidence was: the stale book vs the broker's book

| | stale (raw journal) | broker truth |
|---|---|---|
| closed trades | 182 journal rows / a 79-trade tally | **223 closed exit-orders** |
| realised P&L | **-$6,226.29** | **+$39,175.77** |
| win rate | `null` | **61.43%** (137/223; 61.71% excluding flats) |
| per-symbol n | entry row + exit leg = counted twice | one row per exit ORDER |
| hour buckets | naive UTC, compared against an **ET** gate | ET, same zone as the gate |

`learning.load_trades()` now returns 223 rows, all `source=broker_ledger`.

---

## 4. The change

### `evolution.py` (rewired)

* New `load_truth()` — the single evidence base for the whole module.
  * `learning.load_trades()` → only rows with `source == "broker_ledger"` and
    `closed` count as broker truth.
  * `learning.broker_symbol_stats()` → the per-symbol numbers.
  * The raw journal is read **only** in the fallback branch
    (`learning.load_journal()`), and **only** for the report.
  * Never raises; a missing artifact degrades, it does not crash.
* New `_save_tuning()` + `_is_degraded()` — on a broker outage **none** of the
  four tuning files is written and every tuning pass returns "no change", so
  the live BUY gate is left exactly as it was. No tuning change, no crash, no
  blocked trade, no loosened trade.
* `tune_symbol_confidence()` — n / win rate from the broker; `confidence`
  (journal-only) is applied to the broker's trades. **Added an evidence
  requirement**: a threshold is only tuned when ≥3 broker-truth trades carry
  that confidence. The old code emitted a bogus `threshold: 35, win_rate: 0`
  entry for a symbol with no attribution at all — that is fixed.
* `tune_position_sizing()` — win rate and average P&L from the broker, over
  the symbol's last 20 closed trades in exit-time order.
* `tune_time_blocks()` — the broker's exit hour **converted to US Eastern**
  (`_et_hour()`), because the gate compares `time_info['est_hour']`. The old
  pass bucketed naive UTC hours and was therefore off by the UTC→ET offset.
  One broker exit ORDER = one trade (the journal counted each trade twice).
* `analyze_holding_period()` — hold time from the broker's own
  `entry_timestamp`/`exit_timestamp`, P&L from the broker.
* `detect_disabled_features()` — the journal's `reasons` (LEFT JOINed onto the
  broker's trades) scored against the **broker's** realised P&L. Same policy
  (≥10 observations AND WR < 35% → disabled).
* `generate_weekly_review()` — no longer reads `learned_stats.json` (the stale
  tally); it reads the broker's trades for the last 7 days.
* `run_evolution()` — loads the truth ONCE and shares it with every pass, so
  all four tables come from the same view. Records `source` and `degraded` in
  the run log.

### `learning.py` (small, additive)

`_broker_trades()` now also carries the broker's own `entry_timestamp` and
`exit_timestamp` through, so the hold-time analysis can measure hold time from
broker truth. **Purely additive** — no existing key changes meaning, and the
write path (`record_trade` / `save_journal`, which must keep writing the RAW
journal) is untouched.

### Not touched

`auto_trade.py` (blacklist/Kelly code and the gates), `learned_stats.json`'s
write path, `pnl_*.py` scratch files, `broker_ledger_step2_draft.py`, any cron
job, any order. Nothing was pushed.

---

## 5. BEFORE / AFTER — the four tuning artifacts

### 5.1 symbol_confidence.json — the per-symbol confidence gate

**BEFORE**
```json
{}
```

**AFTER**
```json
{}
```

Unchanged, and that is the point: with broker truth there is **no**
confidence evidence to tune on. The broker book only carries the journal's
`confidence` for the trades whose journal row matched the broker's entry leg
(67 of 223 carry journal `reasons`, 85 of 223 carry a journal match), so no
symbol reaches "≥3 broker-truth trades at this confidence" **and** a ≥10pp win
over the default 35 bar. The old code wrote 5 entries (`AMD, JPM, META, SLV,
UNH`) with a meaningless `win_rate: 0`; that artefact is fixed.

### 5.2 symbol_position.json — the per-symbol size multiplier

**BEFORE (2 entries)**
```json
{
  "PFE": {"multiplier": 0.6, "win_rate": 80.0, "avg_pnl": -65.03, "trades": 5},
  "BAC": {"multiplier": 1.0, "win_rate": 60.0, "avg_pnl": 67.38, "trades": 5}
}
```

**AFTER (25 entries)** — see the per-symbol table in §5.6.

### 5.3 time_blocklist.json — the blocked-hours gate

**BEFORE** — buckets were naive **UTC** hours, compared against an **ET** gate:
```json
{"blocked_hours": [15, 18],
 "by_hour": {"15": {"win_rate": 10.5, "trades": 19, "pnl": -3045.07, "blocked": true},
             "16": {"win_rate": 42.9, "trades": 21, "pnl": -2114.76, "blocked": false},
             "17": {"win_rate": 72.2, "trades": 18, "pnl": 513.47, "blocked": false},
             "18": {"win_rate": 33.3, "trades": 9,  "pnl": -841.07, "blocked": true},
             "19": {"win_rate": 50.0, "trades": 8,  "pnl": -242.48, "blocked": false}}}
```

**AFTER** — US Eastern hours, broker truth, one row per exit order:
```json
{"blocked_hours": [], "timezone": "America/New_York",
 "by_hour": {"9":  {"win_rate": 66.7, "trades": 36, "pnl": 2720.32},
             "10": {"win_rate": 38.9, "trades": 54, "pnl": 38597.56},
             "11": {"win_rate": 58.8, "trades": 34, "pnl": -2134.85},
             "12": {"win_rate": 61.3, "trades": 31, "pnl": -1082.61},
             "13": {"win_rate": 84.8, "trades": 33, "pnl": 800.92},
             "14": {"win_rate": 81.8, "trades": 11, "pnl": 65.32},
             "15": {"win_rate": 69.6, "trades": 23, "pnl": 209.11}}}
```

**LIVE GATE CHANGE:** the old list blocked ET hours 10 and 13 (the old UTC
buckets 15 and 18 landed on ET 10 and 13). On broker truth **no hour** has a
win rate below 35%, so the blocked-hours gate goes from 2 hours to 0. Hour 10
is the account's best hour (+$38,598).

### 5.4 disabled_features.json — THE LIVE BUY GATE

**BEFORE** — one feature disabled, scored on the journal's wrong P&L:
```json
{"disabled": ["Trend: UP"],
 "feature_stats": {"Trend: BULL": {"total": 51, "wins": 24, "losses": 27, "win_rate": 47.1},
                   "Above VWAP":  {"total": 62, "wins": 28, "losses": 34, "win_rate": 45.2},
                   "RSI overbought": {"total": 16, "wins": 7, "losses": 9, "win_rate": 43.8},
                   "Trend: UP":   {"total": 18, "wins": 5, "losses": 13, "win_rate": 27.8},
                   "RSI oversold": {"total": 20, "wins": 10, "losses": 10, "win_rate": 50.0}}}
```

**AFTER** — three features disabled, scored on the BROKER's realised P&L:
```json
{"disabled": ["Trend: BULL", "Trend: UP", "RSI oversold"],
 "feature_stats": {"Trend: BULL": {"total": 44, "wins": 15, "losses": 29, "win_rate": 34.1},
                   "Above VWAP":  {"total": 55, "wins": 21, "losses": 34, "win_rate": 38.2},
                   "RSI overbought": {"total": 16, "wins": 7, "losses": 9, "win_rate": 43.8},
                   "Trend: UP":   {"total": 18, "wins": 6, "losses": 12, "win_rate": 33.3},
                   "RSI oversold": {"total": 15, "wins": 5, "losses": 10, "win_rate": 33.3}}}
```

**LIVE GATE CHANGE (read this one):** `Trend: BULL` and `RSI oversold` are
NEWLY disabled. In the live journal's BUY reasons, `Trend: BULL` is 29.2% of
mentions and `RSI oversold` 13.4% — together ~43% of live BUY mentions carry
a now-disabled reason, and `auto_trade.py:2618` skips a BUY if **any** of its
reasons is disabled. The policy was NOT changed (same ≥10 observations and
WR < 35% rule); the **numbers** became true. `Above VWAP` sits at 38.2% on 55
observations — close enough to the 35% cut that a future run with a
regenerated ledger artifact could flip it; that is worth watching.

To restore the previous single-feature list:
```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot
python3 - <<'PY'
import json
p = "disabled_features.json"
d = json.load(open(p))
d["disabled"] = ["Trend: UP"]
json.dump(d, open(p, "w"), indent=2)
print("restored:", d["disabled"])
PY
```

### 5.5 How many tuning changes evolution makes, before vs after

| artifact | BEFORE (journal) | AFTER (broker) |
|---|---|---|
| symbol_confidence entries | 0 | 0 |
| symbol_position entries | 2 | 25 (21 non-1.0, 1 of them 0.0) |
| blocked hours | 2 | 0 |
| disabled features | 1 | 3 |
| **total tuning changes** | **5** | **28** |

The evidence did NOT drop — the book went from 79 trades / -$6,563 to 223
trades / +$39,175.77, and 23 of the 25 symbols now clear the ≥5-trade floor
that the journal's double-counted, incomplete rows could not. The change
count rises because the COVERAGE rises, not because the evidence thinned.

Where the evidence DID drop, the change count fell with it:
* confidence thresholds: the broker's `confidence` attribution covers far
  fewer trades → 5 spurious entries before → **0** after (and the 0 entries
  are real, not artefacts).
* The live sizing effect is much smaller than 21 suggests: `auto_trade`
  already forces 0.0 for the 22 broker-truth blacklisted names, so the only
  symbols whose live size actually changes are **QQQ 1.0 → 1.2, SLV → 1.2 and
  UNH → 1.2** — the three best symbols in the book.

### 5.6 Per-symbol n / win_rate / pnl, BEFORE vs AFTER, for every symbol evolution touches

BEFORE = the journal's stale numbers. AFTER = the broker's numbers. The
journal's win rate was worse than the broker's for **every single symbol**.

| symbol | BEFORE n | BEFORE WR% | BEFORE pnl | AFTER n | AFTER WR% | AFTER pnl | mult before | mult after |
|---|---|---|---|---|---|---|---|---|
| AAPL | 6 | 33.33 | 97.73 | 7 | 42.86 | -545.31 | – | 0.3 |
| ABBV | 4 | 0.00 | -161.64 | 6 | 50.00 | 160.38 | – | 1.0 |
| AMD | 12 | 8.33 | 68.65 | 12 | 75.00 | 259.77 | – | 1.2 |
| AMZN | 6 | 16.67 | -182.25 | 6 | 50.00 | 150.80 | – | 1.0 |
| BAC | 15 | 20.00 | 336.88 | 18 | 77.78 | 635.14 | 1.0 | 1.2 |
| DIA | 6 | 33.33 | -277.94 | 6 | 66.67 | -108.69 | – | 0.5 |
| GOOGL | 8 | 12.50 | -899.13 | 7 | 57.14 | -179.64 | – | 0.5 |
| INTC | 4 | 0.00 | -948.16 | 5 | 20.00 | -1780.65 | – | 0.0 |
| IWM | 6 | 33.33 | -83.25 | 5 | 60.00 | -556.76 | – | 0.5 |
| JNJ | 4 | 0.00 | -380.76 | 5 | 40.00 | -361.20 | – | 0.3 |
| JPM | 4 | 25.00 | 15.27 | 10 | 80.00 | 492.87 | – | 1.2 |
| KO | 4 | 25.00 | -422.42 | 5 | 60.00 | -334.70 | – | 0.5 |
| MA | 6 | 16.67 | -466.99 | 5 | 40.00 | -455.77 | – | 0.3 |
| META | 5 | 20.00 | -397.48 | 10 | 70.00 | 583.20 | – | 1.2 |
| MSFT | 4 | 0.00 | -476.94 | 5 | 40.00 | -238.95 | – | 0.3 |
| NVDA | 6 | 33.33 | -45.00 | 7 | 57.14 | -432.20 | – | 0.5 |
| PFE | 10 | 40.00 | -325.16 | 6 | 33.33 | -1007.70 | 0.6 | 0.3 |
| QQQ | 8 | 25.00 | 531.61 | 8 | 75.00 | 779.73 | – | 1.2 |
| SLV | 4 | 50.00 | 139.19 | 25 | 92.00 | 44921.28 | – | 1.2 |
| SPY | 3 | 0.00 | -45.35 | 5 | 60.00 | 5.59 | – | 1.0 |
| UNH | 5 | 20.00 | 16.55 | 12 | 83.33 | 1884.25 | – | 1.2 |
| V | 3 | 0.00 | -392.16 | 5 | 40.00 | -763.62 | – | 0.3 |
| WMT | 10 | 20.00 | -577.11 | 8 | 62.50 | -1005.09 | – | 0.5 |
| XLF | 5 | 0.00 | -244.98 | 6 | 50.00 | 332.02 | – | 1.0 |
| XLK | 6 | 16.67 | 97.92 | 6 | 33.33 | -848.41 | – | 0.3 |

The two symbols the old table actually touched, corrected:
* **BAC** 1.0 → 1.2 (broker: 18 trades, 77.78% WR, +$635 — the journal said
  15 trades, 20% WR).
* **PFE** 0.6 → 0.3 (broker: 6 trades, 33.33% WR, **-$1,008** — the journal
  said 10 trades, 40% WR, -$325).

### 5.7 Confirmation that evolution now sees the broker's book

```
learning.load_trades()      -> 223 rows, all source=broker_ledger
realised P&L                 -> +39175.77
wins / win rate              -> 137 / 61.43%  (61.71% excluding flats)
evolution.load_truth()       -> source='broker_ledger', 223 closed trades, +39175.77
```

Not 79 trades / -$6,563.

---

## 6. Tests

New file `test_evolution_broker_truth.py` (14 tests, all OFFLINE — every
broker view is a synthetic fixture and every written file is redirected into a
tmp dir):

* the broker's win rate / count / average P&L drive the size multiplier;
* a journal that disagrees with the broker cannot move the numbers;
* the live BUY gate (`disabled_features`) is scored on the broker's P&L;
* a feature below the 10-observation floor is not disabled;
* hour buckets are **ET** hours, and a trade is counted **once**;
* confidence tuning needs evidence (no more `win_rate: 0` entries);
* a broker outage makes **no tuning change** (all four files left byte-identical);
* a broker outage never disables a feature;
* a broken broker reader does not crash the pass;
* journal-only rows are not broker truth;
* two identity tests against the live book (223 / +$39,175.77 / ~61%).

```
$ cd trading_bot && venv/bin/python3 -m pytest -q
173 passed, 7 subtests passed in 13.68s
```

**BEFORE this change the suite was `159 passed, 7 subtests`. It is now
`173 passed, 7 subtests`** — the +14 are the new tests; nothing regressed.

---

## 7. The restart proof

Method: the repo's established one —
`launchctl kickstart -k gui/501/ai.nova.trading-bot`
(a restart of the running `ai.nova.trading-bot` job; **no plist, schedule,
cron or scheduler was modified** — the job's `StartCalendarInterval` at 14:35
on weekdays is unchanged).

```
OLD PID    : 98365   started Mon Nov 23 00:58:45 2026   epoch 1795395525
restart    : launchctl kickstart -k gui/501/ai.nova.trading-bot
NEW PID    : 2240    started Mon Nov 23 02:15:38 2026   epoch 1795400138

evolution.py mtime : 1795400029  (2026-11-23 02:13:49 GMT)
learning.py   mtime : 1795399900  (2026-11-23 02:11:40 GMT)
NEW PID start epoch : 1795400138  (2026-11-23 02:15:38 GMT)

PROOF: 1795400138 > 1795400029   (PID start time > evolution.py mtime)  ✅
PROOF: 1795400138 > 1795399900   (PID start time > learning.py   mtime)  ✅
OLD PID 98365: gone ✅
```

**`trades.err.log` — byte-identical before and after:**
```
before : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
after  : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
```
Unchanged since Oct 24 — the restart produced **zero** stderr.

**`trade_journal.json` — byte-identical:**
```
before : mtime 1795198407  size 77569  md5 3e57f7e7125a09067c9259c31cf94668
after  : mtime 1795198407  size 77569  md5 3e57f7e7125a09067c9259c31cf94668
```

The new process is healthy (`trades.log`: "🚀 Starting V9 Trading Loop",
21:15 ET, market closed, sleeping on the 30-minute check).

---

## 8. Commit

* **Code + tests + this file: `7aeac5f` — "trading bot: route the evolution pass
  through broker truth"** (files: `evolution.py`, `learning.py`,
  `test_evolution_broker_truth.py`, `EVOLUTION_HANDOFF.md`).
* This docs-only commit (recording the hash) follows it.
* Runtime JSON artifacts (evolution.json, disabled_features.json,
  symbol_confidence.json, symbol_position.json, time_blocklist.json,
  position_state.json, auto_blacklist.json, *_journal*.json, _fills_cache.json,
  broker_fills.json …) were **NOT** committed — they change on every run.

---

## 9. DONE / LEFT

**DONE**
* evolution.py reads broker truth for every statistical input (n, win rate,
  realised P&L, open/closed, quantity); the journal only supplies
  signal/confidence/reasons/timestamps.
* The journal fallback is used for the REPORT only, and a broker outage
  produces **no tuning change** at all (all four files left untouched).
* The time-block gate now buckets in the same timezone the gate compares
  (US Eastern) and counts each trade once.
* The bogus `win_rate: 0` confidence entries are fixed.
* 14 new tests; full suite 173 passed + 7 subtests.
* Bot restarted and proven; `trades.err.log` and `trade_journal.json`
  byte-identical.

**LEFT / FOR THE OWNER TO DECIDE**
1. **`Trend: BULL` and `RSI oversold` are newly disabled** (~43% of live BUY
   mentions carry one of them). The policy was not changed — the numbers
   became true. Restore command in §5.4 if that is not wanted.
2. **`Above VWAP` is at 38.2% WR on 55 observations**, close to the 35% cut.
   The journal-attribution counts move by a few whenever the broker ledger
   artifact is regenerated (the book totals — 223 trades / +$39,175.77 — do
   not). If it crosses 35%, it gets disabled automatically.
3. The journal's attribution coverage is 67 of 223 broker trades for `reasons`
   (85 of 223 for a journal match), because the journal records the ORDER's
   quantity while the ledger holds partial fills. The feature gate and the
   confidence gate are therefore evidence-limited, not book-limited.
4. The broker's own `entry_timestamp`/`exit_timestamp` are now exposed by
   `learning._broker_trades()`. They are used only by the hold-time analysis
   (report only — nothing downstream consumes it).

---

## 10. Exchange-calendar-aware session hours (2026-11-26)

### 10.1 What was wrong

`get_current_time_info()` computed every intraday risk gate from a
**hardcoded** `market_open = 9:30`, `market_close = 16:00` ET:

* **close danger zone** = `current_minutes > market_close - 30`
* **kill zone** = `14 <= hour <= 16` (a literal clock-hour test, not a
  session-relative one)

On a **half day** (Fri 2026-11-27 closes at **13:00 ET**) both windows are
wrong: the close danger window sat at 15:30-16:00 ET — *after* the market
had already shut — and the kill zone (14:00-16:00) could never fire at all
because the session ended at 13:00. The bot would have treated 12:00-13:00
ET, exactly the hour a half-day gap hits, as an ordinary trading hour.

On a **holiday** (Thu 2026-11-26 Thanksgiving) there is no session at all,
yet the windows were computed as if there were.

### 10.2 What changed

**New file `market_calendar.py`** — resolves the real session open/close
(minutes from midnight ET) for a date. Resolution order:

1. **PRIMARY** — Alpaca calendar API
   `GET https://paper-api.alpaca.markets/v2/calendar?start=…&end=…`
   (plain `urllib`, `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY` headers from
   `trading_bot/.env`; no new dependency). Alpaca **omits closed days**, so
   a date missing from a window that contains later trading days is closed.
2. **FALLBACK 1** — static table of US holidays / early closes
   (`STATIC_HOLIDAYS`, `STATIC_EARLY_CLOSES`), sourced from Alpaca's own
   calendar for 2025-2029. Weekends are closed on this path too, so the
   offline answer always agrees with the API answer.
3. **FALLBACK 2** — plain 09:30-16:00 (today's behaviour).

The answer is cached per calendar day. A *confirmed* answer is cached for
the whole day; an *unconfirmed* one is retried every 15 min so a transient
network failure at 09:00 cannot pin the wrong session for the rest of the
day. **Nothing in the module raises into the trading path** — a network
error, an HTTP 5xx, a non-JSON body, a missing credential or a garbage
payload all degrade to the next fallback.

**`auto_trade.py`** — `get_current_time_info()` now takes its session
bounds from the calendar instead of the literals:

* open danger zone = first `OPEN_DANGER_MINUTES` (60) of the **session**
* close danger zone = last `CLOSE_DANGER_MINUTES` (30) of the **session**
  → 12:30-13:00 ET on the 13:00 close (was a dead 15:30-16:00 window)
* `is_kill_zone` = the last `KILL_ZONE_MINUTES` (120, new constant) of the
  **session**, clamped to the session length so it is never empty:
  14:00-16:00 ET on a normal day (unchanged), **11:00-13:00 ET on
  2026-11-27** — it now actually fires
* a **closed day** (holiday) produces **no open/close windows at all** and
  forces `is_market_open = False`, so the existing "market closed —
  skipping" branch fires even if Alpaca's clock API is unreachable (the
  local weekday fallback would otherwise call Thanksgiving "open")

New read-only keys in the returned dict: `session_open`, `session_close`,
`session_closed`, `session_source`. Nothing else was touched.

### 10.3 A correction to the brief

The brief's suggested static fallback table listed **2026-07-02 = 13:00
close**, **2026-09-07 = 13:00 close** and **2026-12-31 = 13:00 close**.
Alpaca's live calendar (verified per-date, 2026-11-26) says otherwise:

| date | brief said | exchange calendar says |
|---|---|---|
| 2026-07-02 | 13:00 close | **full day 09:30-16:00** (Independence Day falls on Sat 2026-07-04, so the holiday is observed Fri **2026-07-03**, fully CLOSED) |
| 2026-09-07 | 13:00 close | **CLOSED** (Labor Day — a full holiday, not an early close) |
| 2026-12-31 | 13:00 close | **full day 09:30-16:00** (the 1pm New Year's Eve close only applies when Dec 31 is a Friday; 2026-12-31 is a Thursday) |

The static table was therefore built from Alpaca's authoritative calendar
(2025-2029) rather than from the brief's list, so the offline fallback
agrees with the primary source. Encoding the brief's three wrong entries
would have made the bot stop trading 2.5h early on 2026-07-02 and
2026-12-31, and treat the Labor Day closure as a half day.

### 10.4 Tests

New `test_market_calendar.py` — **25 tests, fully offline** (every fetch
stubbed; no network dependency): normal day → 09:30-16:00; half day
2026-11-27 → 13:00 close; 2026-11-26 Thanksgiving → closed/no session;
network error → static table; unknown date → plain 09:30-16:00; malformed
/ non-list / non-JSON / HTTP-503 payloads → no exception; kill zone fires
on a half day; close danger zone lands on 12:30-13:00 on the real close;
and the offline path is asserted to agree with the API path on every
interesting date (holiday, half day, weekend, early close, Christmas).

Full suite: **325 passed + 7 subtests** (was 300 + 7). `auto_blacklist.json`
md5 `564e76640265673fbc42b609ebd09332` before and after the suite —
**identical** (commit `a562396`'s guarantee kept).

### 10.5 NOT done / left to the owner

* The bot was **not** restarted and launchd was **not** touched — the
  parent restarts it after review.
* The feature-gate restore (`disabled_features.json`, §5.4) is **not** part
  of this change and was left exactly as it was.
* No runtime artifact (`auto_blacklist.json`, `evolution.json`,
  `time_blocklist.json`, `trade_journal.json`, `disabled_features.json`,
  …) was modified by this change.
