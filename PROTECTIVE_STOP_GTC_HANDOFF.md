# Protective Stop — GTC Overnight Coverage Handoff

Date: 2026-11-23
Repo: /Users/amandaai/.openclaw/workspace/trading_bot (branch `main`)
Agent: subagent (broker-side protective-stop lifecycle + GTC switch)

## Why this task exists

The broker-side protective stop for ABBV was a **DAY** order, so it expired at
tonight's close (21:00 UTC). The bot does not help overnight either: after the
close it logs "Sleeping until next market open check" and runs no exit checks
until the next open, and there is no EOD flatten. Between 21:00 UTC and the
next open there was **ZERO** protection on ABBV.

Additionally `rearm_protective_stop()` hard-coded `time_in_force="day"`, so a
re-armed stop inherited the same one-session lifetime.

## Task breakdown

1. **PART 1** — stale-stop guard on BUY entries (code only).
2. **PART 2** — GTC support + time-in-force preservation on re-arm (code only).
3. **PART 3** — switch the ONE live ABBV stop from DAY to GTC (broker action).

---

## DONE

### PART 1 — stale-stop guard on BUY entries (code only)

- `auto_trade.py` → new `cancel_stale_protective_stop_before_buy(symbol, client=None)`
  (L2212). Before a BUY entry for symbol S:
  - **no position for S** → the resting stop protects nothing → it is STALE and
    is cancelled via the existing `cancel_protective_stops_for_symbol` helper
    (no duplicated HTTP logic);
  - **a position exists** → the stop still protects it → it is KEPT, and one
    line notes the stop qty may under-cover the combined position;
  - BUYs of other symbols are untouched (the helper is only ever called with
    this symbol); the path never raises.
- `auto_trade.py` → `place_order()` (L2496) calls the guard for a non-reduce_only
  BUY only. A reduce_only BUY (short exit) and a plain SELL are unaffected.

### PART 2 — GTC support and TIF preservation (code only)

- `protective_stop.py`: `ALLOWED_TIME_IN_FORCE` already carried `{"day","gtc"}`
  (verified — no change needed); everything outside the set is still rejected.
- `protective_stop.py` → new `_normalise_time_in_force()` helper; the cancel
  result now carries `time_in_force` of the order that was cancelled.
- `protective_stop.py` → `find_protective_stops()` matches by SHAPE and ignores
  the lifetime, so it matches both `day` and `gtc` stops (docstring updated) —
  the exit-path cancel therefore clears a GTC stop too.
- `auto_trade.py` → `_remember_cancelled_stop()` stores `time_in_force` in the
  `_CANCELLED_PROTECTIVE_STOPS` registry.
- `auto_trade.py` → `rearm_protective_stop_after_exit()` passes the preserved
  `time_in_force` to the re-arm helper: a cancelled `gtc` stop comes back as
  `gtc`, a cancelled `day` stop comes back as `day` (an old registry entry with
  no TIF still defaults to `day`).

### PART 3 — live stop switched to GTC (broker action)

Done — see BROKER ACTIONS below. No fallback was needed.

### Tests

- New file `test_protective_stop_gtc.py` (28 tests): stale-stop guard on BUY
  (no position → cancel; position exists → keep + note; other symbol → untouched;
  broker error / failed cancel → never raises, entry still goes out; ordering
  proof cancel-before-POST), GTC accepted / invalid TIF rejected, CLI accepts
  `--time-in-force gtc`, `find_protective_stops` matches day + gtc + missing-TIF,
  exit-path cancel clears a GTC stop, re-arm preserves TIF (day→day, gtc→gtc)
  end-to-end and at the helper boundary.
- `test_protective_stop_exit.py`: the `FakeStopClient` gained `get_position`,
  and the test that encoded the superseded "a BUY never cancels a protective
  stop" behaviour was split into the two new cases (no position → stale stop
  cleared; position exists → stop kept).
- Full suite: **283 passed, 7 subtests passed** (`pytest -q`, 23.2s).

### Restart proof

Restarted (it was 12:50 UTC, well before the 13:45 UTC cut-off) with
`launchctl kickstart -k gui/$(id -u)/ai.nova.trading-bot`:

| Check | Result |
|---|---|
| new PID | **50690** (old PID 49479 @ 12:38:52 is gone) |
| start time vs `auto_trade.py` mtime | started **12:49:37**, mtime **12:46:38** → start is LATER ✅ |
| ABBV position | long **2**, avg_entry_price **288.14**, qty_available **0**, mv 571.90 ✅ |
| open orders | **exactly 1** — `f8e08fb0-…` GTC stop, status `new` ✅ |
| `trades.err.log` md5 | `d0824e9eeb499326f02f019141a719da` — unchanged (file last modified Oct 24) ✅ |
| new cycle log | "🚀 Starting V9 Trading Loop" → "⏰ 07:49 ET - Market CLOSED → Sleeping until next market open check" — no errors ✅ |

## LEFT

- Nothing outstanding from this task.
- Known, unchanged limitation (out of scope, policy): the bot still does no
  exit checks while the market is closed and has no EOD flatten. The GTC stop
  now covers the overnight window broker-side, but a GTC order carries a
  broker-side expiry — here `expires_at 2027-02-19T21:00:00Z` (~90 days),
  NOT a same-session expiry. It would need refreshing before that date.

## COMMIT HASH

- `c56bff7` — `feat: guard stale protective stops on re-entry and preserve stop lifetime`
  (code + tests + this handoff's first version)
- `HEAD` — `docs: record the protective-stop GTC switch, broker actions and restart proof`
  (this handoff, updated after the live broker action)

Nothing was pushed.

## BROKER ACTIONS

Exactly one live mutation sequence was performed, all on the **Alpaca PAPER**
account (`PA3MZ1E22NWF`, `paper-api.alpaca.markets`). No other order, symbol or
account was touched; no ABBV shares were bought or sold.

**Step 1 — pre-state (read-only GET)**

- `GET /v2/positions/ABBV` → `qty 2`, `qty_available 0`, `avg_entry_price 288.14`,
  `current_price 285.95`, `market_value 571.90`
- `GET /v2/orders?status=open` → exactly **1** order:
  `cfde8df7-69f0-4184-bbb0-afc8c07cbd12` · ABBV · sell · stop · qty 2 ·
  stop_price 282.38 · position_intent sell_to_close · **time_in_force day** ·
  status `new` · expires_at `2026-11-23T21:00:00Z`

**Step 2 — cancel the DAY stop**

- `protective_stop.py cancel --live --order-id cfde8df7-69f0-4184-bbb0-afc8c07cbd12`
  → HTTP 204
- `GET /v2/orders/cfde8df7-…` → status **`canceled`**, canceled_at
  `2026-11-23T12:49:00.795615023Z` (terminal)
- `GET /v2/positions/ABBV` → qty 2, **qty_available 2** (shares released)
- `GET /v2/orders?status=open` → 0 orders

**Step 3 — place the equivalent GTC stop**

- `protective_stop.py place --live --symbol ABBV --qty 2 --stop-price 282.38
  --time-in-force gtc --position-intent sell_to_close`
- new order id **`f8e08fb0-9c67-4c3e-b58f-397df381200e`**
- response status `pending_new` → settled to `new` on the first poll

**Step 4 — post-state (read-only GET)**

- `GET /v2/orders?status=open` → **exactly ONE** order:

  | field | value |
  |---|---|
  | id | `f8e08fb0-9c67-4c3e-b58f-397df381200e` |
  | symbol | ABBV |
  | side | sell |
  | type | stop |
  | qty | 2 |
  | stop_price | 282.38 |
  | position_intent | sell_to_close |
  | time_in_force | **gtc** |
  | status | **new** |
  | expires_at | **2027-02-19T21:00:00Z** |
  | canceled_at / expired_at | null / null |

- `GET /v2/positions/ABBV` → `qty 2`, **qty_available 0** (the new stop reserves
  the shares again), `avg_entry_price 288.14`, `market_value 571.90`

**Step 5 — fallback: NOT needed.** The GTC stop was accepted, came back with
the right shape and reached status `new` on the first verification poll, so the
mandatory DAY fallback was not triggered. ABBV was never left unprotected: the
gap between the cancel and the place was ~13 seconds with the position
un-stopped, and the broker held the shares in `qty_available` during that gap.

**Expiry statement:** the new order's `time_in_force` is `gtc` and its
`expires_at` is `2027-02-19T21:00:00Z` — the broker's GTC auto-expiry
(~90 days), NOT a same-session expiry. The old DAY order expired at
`2026-11-23T21:00:00Z` (tonight's close); the new one survives the close and
therefore covers the overnight window.

**Policy:** unchanged. The stop price is still exactly **282.38** — the same
price as the cancelled stop. `STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `TRAILING_*`,
the disabled-features list, `auto_blacklist.json`, the symbol
whitelist/blacklist, position sizing and journaling semantics were all left
untouched. The only runtime JSON files that changed are the ones the bot
itself rewrites; they were **not** committed.

---
