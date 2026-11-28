# STALE-BAR FIX HANDOFF — 2026-11-28

**Commit:** `c0cf169` — *fix: anchor every bar request in time and fail closed on a stale series*
(pushed to `origin/main`: `16c3bb0..c0cf169`)
**Status:** shipped, pushed, service restarted and proved, broker flat and unchanged.

---

## 1. Root cause

`auto_trade.get_bars()` asked Alpaca for

```
GET /v2/stocks/{symbol}/bars?timeframe=5Min&limit=100      <-- no start/end
```

Alpaca applies `limit` **from the START of the range**. The unanchored range
is the current trading day, so once a session held more than 100 five-minute
bars the response was capped at the **first 100 bars of the day** and the
newest bars were never returned.

100 bars x 5 min from the 04:00 ET session start = **12:20 ET**. From that
moment the bot's price was pinned to the 12:15 bar for the rest of the
session, and every indicator derived from that series (RSI, Stoch-RSI,
EMA20/50, MACD, ATR, VWAP, Bollinger) froze with it.

The **same defect killed two more features outright**, because the unanchored
range only ever holds the current day:

| series | unanchored bars/day | `get_bars` needs 30 | result |
|---|---|---|---|
| 1-hour (`check_mean_reversion_signal`, `get_volatility_adjustment`) | ~17 | 30 | **always `None`** → mean reversion dead, volatility sizing always 1.0x |
| 1-day (`detect_market_regime`) | 1 | 30 | **always `None`** → market regime permanently `SIDEWAYS` |

Confirmed in the log: 293 `Market regime: SIDEWAYS` lines and **not one**
`BULL`/`BEAR`, and 293 `Checking mean reversion` lines with **zero**
`Mean Reversion BUY`.

## 2. Before / after (measured against the live paper API)

Same session — Fri 2026-11-25. "frozen" = the bar the old request stopped
at; "newest" = the bar the anchored request returns; "close" = the real
16:00 ET close.

| symbol | frozen bar (ET) | frozen px | newest bar (ET) | newest px | real close | error |
|---|---|---|---|---|---|---|
| SPY  | 12:15 | 709.33 | 19:55 | 720.43 | 717.83 | **+1.20 %** |
| QQQ  | 12:15 | 622.33 | 19:55 | 636.57 | 635.04 | **+2.04 %** |
| SLV  | 12:15 |  35.91 | 19:55 |  37.25 |  37.07 | **+3.23 %** |
| GLD  | 12:15 | 321.34 | 19:55 | 326.48 | 327.23 | **+1.83 %** |
| ABBV | 15:30 | 293.83 | 19:55 | 294.00 | 294.48 | +0.22 % |

ABBV froze later because its bar series is sparse — every symbol freezes at a
time set by its own bar count, and the liquid ETFs (the traded universe) freeze
earliest.

Live proof of the anchored window (SPY, 2026-11-25):

```
old shape, limit only      -> 100 bars, last 2026-11-25T17:15Z (12:15 ET) close 709.33
anchored, 100-bar room      -> 100 bars, last 2026-11-25T23:00Z (18:00 ET) close 716.50
whole session              -> 192 bars, last 2026-11-26T00:55Z (19:55 ET) close 720.43
=> the frozen price was off by +1.01 %
```

## 3. The code changes (`auto_trade.py`)

1. **Anchored requests.** `get_bars()` now sends an explicit
   `start`/`end` window that ends just before "now", and takes the **newest
   `limit` bars** from that window locally. `limit` is never relied on alone
   again. The window per timeframe (`BAR_WINDOW`) is sized so the response
   can hold at least `limit` bars, and the API `limit` is set so the API can
   never truncate the newest bar out of the window.
2. **Truncation guard.** If a window still overflows the API limit, it is
   halved and re-requested (up to 3 attempts) rather than handing back the
   oldest bars.
3. **"Recent SIP data" refusal.** The free plan refuses any `end` younger
   than 15 minutes (`403 subscription does not permit querying recent SIP
   data`). The window ends at `now - 15 min` and a refusal is retried with a
   wider margin (15/30/60 min).
4. **Stale flag.** `get_bars()` now reports `last_bar_ts` / `last_bar_utc`;
   `analyze_symbol()` returns `stale`, `stale_age_seconds`, `last_bar_ts`,
   `last_bar_utc`.
5. **Entry gate.** `stale_entry_block()` is consulted on the **entry path
   only**. A stale series can never open a new position.
6. **Exit path untouched by the guard.** In `check_exit()` a stale series is
   detected and the **broker's live position quote** is used to price the
   exit; the indicator exits (RSI_EXIT / MACD_EXIT) are skipped because they
   need a fresh series; the exit itself is never blocked. `REVERSE_SIGNAL`
   still fires on a stale analysis (it is a protective exit).
7. **Other call sites anchored:** `check_mean_reversion_signal` (1 h/100),
   `execute_mean_reversion_entries` (5 m/10 — the entry fill price),
   `get_volatility_adjustment` (1 h/50), `detect_market_regime` (1 d/50).
8. **Minimum series length** is now `min(30, limit)` — the mean-reversion
   fill-price window asks for 10 bars and was previously rejected by the
   30-bar floor.
9. **Log/restart marker:** the symbol line now carries the newest bar's
   timestamp and a `⚠️ STALE BAR` tag, and startup prints
   `🧭 BARS ANCHORED: newest bars only (window ends now-15m); entries blocked
   when the newest bar is >30m old`.
10. `V7_JOURNAL_FILE` is now a module constant so the test suite cannot
    rewrite the live journal.

**Stale threshold:** `2 x bar interval + feed-delay allowance` — 30 min for
5-minute bars (2x5 min + 20 min), 140 min for 1-hour, 5 days for 1-day.
The allowance is not decoration: the SIP feed is 15 minutes delayed, so the
newest bar is normally 15-20 min old, and a bare "2 bar intervals" rule would
fire on **every** cycle and silently disable the bot. Overridable with
`STALE_BAR_INTERVALS`, `STALE_BAR_DELAY_ALLOWANCE_SECONDS`,
`BAR_FETCH_END_MARGIN_SECONDS`.

## 4. Test results

| | before | after |
|---|---|---|
| full suite (`venv/bin/python3 -m pytest -q`) | **325 passed, 7 subtests** | **343 passed, 7 subtests** |
| new file | — | `test_stale_bar_guard.py`, **18 tests, all pass** |

The new tests prove, offline (no network, `requests` replaced by a recorder):
(a) an anchored request returns the **newest** bars of a 169-bar session
(not bar #100); (b) the staleness guard **blocks a new entry** on a stale
series — end-to-end through `do_trading_cycle()`, no BUY order is placed;
(c) the guard **does not block a protective exit** — a position below its
stop is closed on stale data, priced from the broker quote, and
`REVERSE_SIGNAL` still fires; (d) the other call sites issue anchored
requests (1 h / 1 d / 5 m all carry `start`+`end`). Plus: the truncation
guard, the 403 retry, the daily "newest 50 bars" slice, the MR fill-price
window, and the guard's position in the source (entry branch only, never the
exit branch).

Two existing tests were updated because the code now reads the newest bar's
timestamp: `test_reverse_signal.py` (the `get_bars` stub carries a
timestamp; its pure-source loader now keeps literal assignments and seeds
`os`/`time`/`datetime`) and `test_safety.py` (the mocked MR series carries a
timestamp). Their assertions are unchanged.

**No live runtime artifact is rewritten by the suite.**
`auto_blacklist.json`, `v7_journal.json`, `position_state.json`,
`symbol_position.json`, `disabled_features.json`, `time_blocklist.json`,
`evolution.json`, `learned_stats.json`, `earnings_sentiment.json` were
md5-identical before the suite, after the suite and after the restart. (The
first version of the new suite appended 131 lines to `v7_journal.json`; the
journal write is now redirected by the test and the file was restored to its
exact original content, md5 `659407f3ffd548a958dc2dd4249e87c6`.)

## 5. Restart proof

| marker | value |
|---|---|
| old PID | 80749 (started Thu Nov 26 11:00:13 2026) — **gone** |
| new PID | **61097**, `auto_trade.lock` = `61097` |
| new PID start | **Sat Nov 28 09:24:36 2026** |
| `auto_trade.py` mtime | 2026-11-28 09:22:25 → **the process started 2 min after the code changed** |
| `trades.err.log` | md5 `d0824e9eeb499326f02f019141a719da`, mtime **2026-10-24 14:42:04** — unchanged (still zero stderr) |
| new-only marker in `trades.log` | line 21696: `🧭 BARS ANCHORED: newest bars only (window ends now-15m); entries blocked when the newest bar is >30m old` |

**Broker after the restart:** equity **$139,165.95**, cash **$139,165.95**,
buying power $556,663.80, **positions 0**, **open orders 0**, day P&L $0.00,
long/short market value $0.00. The restart moved nothing it should not have.

## 6. Behaviour changes you must know about

**Entry-side (money-affecting) — review before Monday's open:**

1. **Entries stop when the newest bar is more than 30 minutes old** (2 x
   5-minute interval + the 20-minute feed-delay allowance). On the delayed
   SIP feed the newest bar is normally 15-20 min old, so this does not fire
   in normal operation — but if the feed dies or the session ends, entries
   stop instead of trading on a frozen price.
2. **Mean-reversion ENTRIES can now be placed.** The MR path was dead for
   *two* independent reasons: the 1-hour series never had 30 bars, and the
   5-minute fill-price window was rejected by the 30-bar floor. Both are
   fixed, so MR signals can fire and MR orders can be placed for the first
   time in the bot's life. This is the biggest behavioural change in the
   commit — the MR sizing rule is `buying_power * 3%` and it has never been
   exercised live.
3. **The market regime can now be BULL or BEAR** instead of always
   `SIDEWAYS`. That changes the confidence boost (1.2x BULL / 0.7x BEAR) and
   re-enables the MR path outside a BEAR regime.
4. **The ATR-based volatility sizing is live** (it was permanently 1.0x): a
   symbol whose 1-hour ATR exceeds 3 % is now capped at 10 % of a position and
   a sub-1 % ATR symbol is boosted. Position sizes can therefore change.
5. **The indicator inputs move again**: RSI/Stoch/EMA/MACD/ATR/VWAP/Bollinger
   now follow the tape instead of freezing. The "Above VWAP" gate (live,
   37.5 %/56) and the RSI/MACD exits see a moving series for the first time.
6. **The 5-minute series is a rolling window.** It is the newest 100 bars of
   a 2-day window, so before the current session has 100 bars it may include
   the previous session's after-hours bars. The VWAP over that window is
   therefore not strictly a single-session VWAP.
7. **The 30-bar floor is now `min(30, limit)`** — a caller asking for 10
   bars gets 10.

**Protective paths that deliberately still work (never gated by staleness):**

- `HARD_STOP` (-2 %), `TAKE_PROFIT` (+8 %), `PARTIAL_TAKE_50%` (+5 %),
  `TRAILING_STOP`, the profit alerts, and `REVERSE_SIGNAL`.
- When the series is stale these price-based exits use the **broker's live
  position quote** instead of the frozen bar, so a stop cannot be defeated
  by a stale price.
- The broker-side protective stop (cancel before an exit, re-arm after it),
  the pending-exit reconcile and the late-fill bookkeeping are untouched.
- The indicator exits `RSI_EXIT` / `MACD_EXIT` are **skipped** while the
  series is stale (they need a fresh series) — they are the only exit
  behaviour that changes, and only on stale data.
- The entry-side gates (evolution's disabled features, whitelist, blacklist,
  sector cooldown, danger/kill zone, event guard, volume gate, daily-loss
  breaker) are unchanged.

**Not changed (owner decisions, deliberately left alone):**

- The disabled gates `"Trend: BULL"`, `"Trend: UP"`, `"RSI oversold"` are
  untouched (`EVOLUTION_HANDOFF.md` §5.4).
- The traded universe is untouched.
- The 15-minute SIP feed delay is **still there** — the bot now acts on data
  that is 15-20 minutes old. Upgrading the plan or switching to `feed=iex`
  is an owner decision (morning-planning §3.3/§8). If the feed becomes
  real-time, lower `STALE_BAR_DELAY_ALLOWANCE_SECONDS`.
- The free SIP plan refuses *recent daily* data (403). The daily series is
  anchored and now returns the newest 50 daily bars (SPY's newest daily bar
  is Friday's close, 728.32 — cross-checked against the daily series), but
  it cannot include a same-day daily bar.

**Follow-up worth doing (not in this commit):** the volume gate
(`volume_gate.py`) already fetches with explicit `start`/`end` and is
unaffected; the stale-bar regression test the morning planning asked for
(§7.2 — measure how many cycles per session had a stale last bar over the
last 20 sessions) is still open and can now be measured against a fixed
bot.
