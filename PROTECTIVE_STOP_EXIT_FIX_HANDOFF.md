# PROTECTIVE STOP → EXIT PATH FIX (handoff)

**Started:** 2026-11-23 12:10 UTC
**Repo:** /Users/amandaai/.openclaw/workspace/trading_bot (branch `main`, HEAD at start `21a744b`)
**Requester:** parent session `agent:main:main:heartbeat`
**Time budget:** 75 minutes. Restart proof only if finished before **13:45 UTC**.

---

## The defect

At **11:54:35 UTC today** the parent placed a broker-side protective stop on the Alpaca
PAPER account:

| field | value |
|---|---|
| order id | `cfde8df7-69f0-4184-bbb0-afc8c07cbd12` |
| symbol | ABBV |
| side / type | sell / `stop` |
| qty | 2 |
| stop_price | 282.38 |
| time_in_force | day |
| position_intent | `sell_to_close` |
| status | `new` (LIVE — must stay live, untouched) |

That resting stop **reserves** the 2 ABBV shares: `GET /v2/positions/ABBV` reports
`qty=2` but **`qty_available=0`** (held_for_orders). Alpaca rejects any close whose
shares are held by another open sell order → `403 insufficient qty available`.

`auto_trade.py` posts **all** exits as `reduce_only` **market sells**
(`place_order()` @ ~2096 → `POST /v2/orders`, reached via `place_order_chunked()`
@ ~2023 from the exit block @ ~2526). There is **no cancel-order logic anywhere in
the repo** (`grep cancel_order|cancel_all|delete_order` → nothing in `auto_trade.py`).

⇒ While `cfde8df7` rests, the bot **cannot exit ABBV at all**: `PARTIAL_TAKE` (+5%),
`TAKE_PROFIT` (+8%), `TRAILING_STOP` and the bot's own `HARD_STOP` (-2%) all POST a
sell the broker rejects. Downside is still covered (the broker stop itself fills),
but upside exits are blocked and no `trade_journal` exit row is written for a
broker-side fill.

## The fix (one narrowly-scoped change)

Before the bot places a `reduce_only` **exit sell** for a symbol, it must first
**DELETE that symbol's resting protective stop(s)**, then place the exit.

Hard rules:
* cancel ONLY the same symbol's protective stops —
  `side=sell` AND `type in {stop, stop_limit}` AND `position_intent=sell_to_close`;
* never a buy, never another symbol's order, never a non-protective order;
* log every cancellation (symbol, order id, stop_price);
* a failed cancel is logged and the exit is **still attempted** — never crash the bot;
* HTTP logic lives in `protective_stop.py` (commit `22fcd7c`), **not** duplicated in
  `auto_trade.py`;
* **no** change to trading policy: `STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `TRAILING_*`,
  disabled-features list, `auto_blacklist.json`, symbol whitelist/blacklist,
  position sizing, journaling semantics.

---

## DONE

_(updated as work proceeds)_

- [x] 12:10 UTC — handoff file written first, before any code change.
- [x] Confirmed on disk: `auto_trade.py` `place_order()` (~2096) posts `type=market`,
      `reduce_only=true`; `place_order_chunked()` (~2023) is the only caller that
      passes `reduce_only=True` (line ~2526, the exit block in the main loop);
      `place_order()` is otherwise only used for BUYs (lines 805, 2726).
- [x] Confirmed on disk: no cancel logic in `auto_trade.py`
      (`grep -n cancel_order\|cancel_all\|delete_order auto_trade.py` → no hits).
- [x] Read `protective_stop.py` (commit `22fcd7c`): already has `build_stop_payload`,
      `place_protective_stop`, `cancel_protective_stop`, and `AlpacaClient` with
      `get_open_orders` / `cancel_order`.
- [x] **Broker state confirmed read-only** (12:11 UTC, no order placed/cancelled):
      `GET /v2/positions/ABBV` → `qty=2 qty_available=0 avg_entry_price=288.14
      current_price=288.00 side=long`; `GET /v2/orders?status=open` → exactly ONE
      order: `cfde8df7-69f0-4184-bbb0-afc8c07cbd12` ABBV sell stop qty=2
      stop_price=282.38 status=new position_intent=sell_to_close.
      Defect reproduced: the resting stop reserves both shares.
- [x] **Helper** (`protective_stop.py`) — added two functions, no HTTP duplicated:
      * `find_protective_stops(orders, symbol=None)` — recognises a protective
        stop purely by SHAPE: `side=sell` AND `type in {stop, stop_limit}` AND
        `position_intent=sell_to_close` (+ symbol match, + skips terminal
        statuses). A buy, a plain limit/market sell, a `sell_to_open` stop and
        another symbol's order are all rejected.
      * `cancel_protective_stops_for_symbol(symbol, client=None, live=False,
        base_url=..., logger=None)` — lists open orders for the symbol, filters
        with `find_protective_stops`, DELETEs each match via the existing
        `AlpacaClient.cancel_order`. Returns one record per stop with
        `symbol / order_id / stop_price / qty / status` (+`error` on failure).
        A failed cancel is RECORDED, never raised. Also added
        `PROTECTIVE_STOP_TYPES` and `TERMINAL_ORDER_STATUSES` constants.
- [x] **Bot integration** (`auto_trade.py`) — 3 small pieces:
      * guarded import of the helper at module level (`_ProtectiveStopClient`,
        `_cancel_protective_stops_for_symbol`), ~line 58-77;
      * `protective_stop_client()` (~2118) — builds the helper's `AlpacaClient`
        on the bot's own PAPER `BASE_URL` + credentials;
      * `cancel_protective_stops_before_exit(symbol, client=None)` (~2137) —
        calls the helper with `live=True`, logs every cancellation with
        symbol / order id / stop_price, logs (and swallows) a failure, and
        always lets the exit proceed.
      * **HOOK** in `place_order()` (~2218-2229): `if reduce_only and side ==
        "sell": cancel_protective_stops_before_exit(symbol)` — i.e. the stop is
        DELETED strictly BEFORE the exit sell is POSTed. This single point
        covers every exit (PARTIAL_TAKE, TAKE_PROFIT, TRAILING_STOP, HARD_STOP)
        because they all reach `place_order()` via `place_order_chunked()`.
      * A BUY entry (reduce_only=False) and a reduce_only **buy** exit (short
        close) never touch a protective stop.
- [x] **No trading policy changed**: `STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`,
      `TRAILING_*`, `PARTIAL_TAKE`, the disabled-features list,
      `auto_blacklist.json`, the symbol whitelist/blacklist, position sizing and
      journaling semantics are all untouched. Only `auto_trade.py`,
      `protective_stop.py` and the test files changed.
- [x] **Tests added (offline, no network)** — 21 new tests:
      * `test_protective_stop.py` (+8): shape matching (buy/limit/market/
        `sell_to_open` rejected), terminal statuses skipped, symbol filtering,
        cancel-only-that-symbol, dry-run never deletes, failure reported not
        raised, symbol required.
      * `test_protective_stop_exit.py` (new file, +13): a stub Alpaca client +
        a recording `requests` fake prove (a) the exit cancels the protective
        stop **BEFORE** the sell POST (explicit `["cancel", "post"]` ordering
        assertion), (b) a **BUY order is NOT cancelled**, (c) **another
        symbol's stop is NOT cancelled**, (d) a non-protective sell is NOT
        cancelled, (e) a bot BUY entry cancels nothing, (f) a reduce_only buy
        exit cancels nothing, (g) a failed cancel still places the exit and
        never crashes, (h) a missing helper still places the exit, (i) the
        chunked exit path cancels too, (j) the client is paper-only.
- [x] **Full suite green**: `213 passed, 7 subtests passed` (baseline) →
      **`234 passed, 7 subtests passed`** after the change (+21 new, 0 failures).
      One pre-existing AST-harness test (`test_late_fill_reconcile.py`, which
      execs only auto_trade's *function definitions*) initially hit a
      `NameError`; the helper lookup now goes through `globals().get(...)`, so
      it degrades to "no cancel" instead of raising.

## LEFT

- [x] Nothing outstanding in the fix itself.
- [x] **Restart DONE** (12:28 UTC, before the 13:45 deadline) — proof below.
- [ ] *Out of scope, noted for the parent:* the bot's own `HARD_STOP` still
      duplicates the broker-side stop (both at -2% / 282.38). Now that the exit
      path cancels the broker stop before selling, the two no longer fight —
      but the broker-side stop is also **not re-armed** after a partial exit
      (PARTIAL_TAKE sells 50% and keeps the rest). Re-arming a stop for the
      residual qty is a policy decision, so it was deliberately NOT added here.
- [ ] *Out of scope:* no `trade_journal` exit row is written when the broker
      stop itself fills (the bot never placed that order). Fixing that means
      reconciling broker fills into the journal — a separate change, and the
      task forbids changing journaling semantics.

## COMMIT HASH

**`79c02a8aae40a81cc48145f154892f7850aebb63`** — `fix: cancel the symbol's
protective stop before placing an exit sell`

Files in the commit (5 — nothing else, no runtime JSON churn):

| file | change |
|---|---|
| `auto_trade.py` | +104 (guarded import, `protective_stop_client()`, `cancel_protective_stops_before_exit()`, hook in `place_order()`) |
| `protective_stop.py` | +108/-2 (`find_protective_stops()`, `cancel_protective_stops_for_symbol()`, 2 constants, docstring) |
| `test_protective_stop.py` | +87 (8 new helper tests) |
| `test_protective_stop_exit.py` | new file, +13 exit-path tests |
| `PROTECTIVE_STOP_EXIT_FIX_HANDOFF.md` | this file |

Deliberately NOT committed: `auto_blacklist.json`, `disabled_features.json`,
`earnings_sentiment.json`, `evolution.json`, `position_state.json`,
`symbol_position.json`, `time_blocklist.json`, `v7_journal.json` (runtime
churn), and the pre-existing untracked `pnl_*.py` / `broker_ledger_step2_draft.py`
/ `evolution_feature_gate_draft.py` scratch files.

**NOT PUSHED.** Branch `main` is 21 commits ahead of `origin/main`.

---

## RESTART PROOF (12:28 UTC)

Restarted the way the previous child did: `launchctl kickstart -k
gui/501/ai.nova.trading-bot` (the LaunchAgent runs
`trading_bot/run_bot.sh` → `python -u auto_trade.py`).

| # | check | expected | observed | ✓ |
|---|---|---|---|---|
| 1 | new PID | ≠ 27029 | **48536** | ✓ |
| 2 | start time LATER than `auto_trade.py` mtime | start > 12:26:44 | start **12:28:37**, mtime **12:26:44** (+117 s) | ✓ |
| 3 | ABBV still long 2 @ 288.14 | qty=2, avg=288.14 | qty=**2**, avg_entry_price=**288.14**, side=long | ✓ |
| 4 | `qty_available` still 0 | 0 | **0** (stop still reserving) | ✓ |
| 5 | `cfde8df7` still `status=new` | new | **new** (qty=2, stop=282.38, sell_to_close, day) | ✓ |
| 6 | `GET /v2/orders?status=open` | exactly 1 order | **1** — only `cfde8df7-69f0-4184-bbb0-afc8c07cbd12` | ✓ |
| 7 | `trades.err.log` unchanged | md5 `d0824e9eeb499326f02f019141a719da` | **d0824e9eeb499326f02f019141a719da** (mtime still Oct 24 14:42) | ✓ |

Extra: `trades.log` shows the new process booting cleanly
(`🚀 Starting V9 Trading Loop` / `⏰ 07:28 ET - Market CLOSED`); the process
is alive (stat S) and `auto_trade.lock` now holds **48536**. The market is
closed (07:28 ET), so no trading cycle ran on restart — the restart itself
placed, cancelled and modified **no** order.

`cfde8df7` was **never** touched by me: only read-only `GET /v2/orders` and
`GET /v2/positions/ABBV` were issued.

---

## Live-order safety

I must **not** place, cancel or modify any live broker order. `cfde8df7` stays live
and untouched. Only read-only `GET /v2/orders?status=open` and
`GET /v2/positions/ABBV` were used.
