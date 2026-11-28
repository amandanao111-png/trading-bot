# STALE-BAR FIX STATUS — 2026-11-28

**Commit:** `c0cf169` — *fix: anchor every bar request in time and fail closed on a stale series*
**Push:** `16c3bb0..c0cf169  main -> main` (origin/main == c0cf169, local == origin, ahead 0 / behind 0)
**Done:** code committed + pushed, service restarted and proved, broker flat and unchanged, docs written.

## Root cause (one line)
`get_bars()` sent `?timeframe=5Min&limit=100` with **no start/end**; Alpaca applies `limit` from the
START of the range, so the response held the OLDEST 100 bars of the day and the newest bars were
never returned — the bot's price froze on the 12:15 bar from ~12:20 ET to the close.

## Before / after (live paper API, Fri 2026-11-25)
| symbol | frozen bar/px (old) | newest bar/px (new) | real close | error |
|---|---|---|---|---|
| SPY | 12:15 ET 709.33 | 19:55 ET 720.43 | 717.83 | **+1.20 %** |
| QQQ | 12:15 ET 622.33 | 19:55 ET 636.57 | 635.04 | **+2.04 %** |
| SLV | 12:15 ET 35.91  | 19:55 ET 37.25  | 37.07  | **+3.23 %** |
| GLD | 12:15 ET 321.34 | 19:55 ET 326.48 | 327.23 | **+1.83 %** |
| ABBV| 15:30 ET 293.83 | 19:55 ET 294.00 | 294.48 | +0.22 % |

Anchored 100-bar window on the same session: last bar 2026-11-25T23:00Z (18:00 ET) 716.50 vs the
frozen 709.33 → **+1.01 %**; whole session = 192 bars to 19:55 ET (720.43).

## Tests
- full suite **before 325 passed / 7 subtests** → **after 343 passed / 7 subtests** (`venv/bin/python3 -m pytest -q`).
- new `test_stale_bar_guard.py`: **18/18** — anchored request returns the newest bars of a >100-bar
  session; staleness **blocks an entry** (end-to-end cycle: no BUY placed); staleness **does not block
  a protective exit** (stop fires, priced from the broker quote; REVERSE_SIGNAL still fires); the
  other call sites (1 h/100, 5 m/10, 1 h/50, 1 d/50) all send start+end.
- runtime artifacts md5-identical before the suite, after the suite and after the restart
  (the new suite's journal append was fixed by pointing `V7_JOURNAL_FILE` at a temp file; the live
  `v7_journal.json` was restored to md5 `659407f3ffd548a958dc2dd4249e87c6`).

## Restart proof
- old PID **80749** (Thu Nov 26 11:00:13) → gone; new PID **61097**, `auto_trade.lock` = 61097.
- new PID start **Sat Nov 28 09:24:36 2026** > `auto_trade.py` mtime **09:22:25**.
- `trades.err.log` md5 **d0824e9eeb499326f02f019141a719da**, mtime **2026-10-24 14:42:04** — unchanged.
- new-only marker in `trades.log` (line 21696): `🧭 BARS ANCHORED: newest bars only (window ends
  now-15m); entries blocked when the newest bar is >30m old`.
- broker after restart: equity **$139,165.95** = cash, buying power $556,663.80, **positions 0**,
  **open orders 0**, day P&L $0.00, MV $0.00 → the restart moved nothing.

## Changed files
`auto_trade.py` · `test_stale_bar_guard.py` (new) · `test_reverse_signal.py` (stub now carries a bar
timestamp; pure-source loader keeps literal assignments) · `test_safety.py` (mocked MR series carries
a timestamp) · `STALE_BAR_FIX_HANDOFF.md` (new) · `STALE_BAR_FIX_STATUS.md` (new) · `CHANGELOG.md`.
The overnight-optimiser artifacts (`auto_blacklist.json`, `evolution.json`, `disabled_features.json`,
`learned_stats.json`, `symbol_position.json`, `position_state.json`, `time_blocklist.json`,
`earnings_sentiment.json`, `v7_journal.json`) were already dirty before this task and were **not**
staged; the untracked `pnl_*.py` / `*_draft.py` scratch files were **not** committed.

## Behaviour changes the owner must know
1. **Entries stop when the newest bar is >30 min old** (2 x 5-min interval + 20-min feed-delay
   allowance; the SIP feed is 15 min delayed so the newest bar is normally 15-20 min old).
2. **Mean-reversion entries can now be placed** (MR was dead twice over: the 1 h series never had 30
   bars, and the 5 m fill-price window was rejected by the 30-bar floor). Biggest behavioural change.
3. **The market regime can now be BULL/BEAR** (it was permanently SIDEWAYS — 293 log lines, never once
   BULL/BEAR) → the confidence boost (1.2x/0.7x) and the MR path now react to it.
4. **ATR volatility sizing is live** (was always 1.0x) → position sizes can change.
5. **The 5-min series is a rolling 2-day window** → early in a session it may include the previous
   session's after-hours bars; the VWAP is not strictly single-session.
6. **Protective exits deliberately still work**: HARD_STOP, TAKE_PROFIT, PARTIAL_TAKE_50%,
   TRAILING_STOP, profit alerts and REVERSE_SIGNAL are never gated by staleness; on stale data the
   price-based exits are priced from the broker's live position quote. Only RSI_EXIT/MACD_EXIT are
   skipped while the series is stale.
7. Untouched (owner decisions): the disabled gates `Trend: BULL`/`Trend: UP`/`RSI oversold`, the traded
   universe, and the 15-minute SIP feed delay (plan upgrade / `feed=iex` still open).

## Not completed / still open
- The 15-minute SIP feed delay is unchanged (owner decision: upgrade the plan or `feed=iex`).
- The free SIP plan refuses *recent daily* data (403) → the daily series is anchored but cannot
  include a same-day daily bar; it uses the newest completed session's bar.
- Morning-planning §7.2 (measure stale-bar cycles over the last 20 sessions as a regression metric)
  is still open — now measurable against a fixed bot.
