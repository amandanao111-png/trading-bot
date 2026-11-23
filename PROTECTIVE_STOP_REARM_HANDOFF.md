# Protective-stop re-arm handoff (2026-11-23)

Task: close two gaps left by commit `79c02a8` ("cancel the symbol's protective
stop before placing an exit sell").

- GAP 1 (safety invariant): the exit POST now happens AFTER the protective
  stop was cancelled. If that POST fails, the position is left with NO
  broker-side protection until the next cycle re-arms it. Fix: re-arm on a
  failed exit.
- GAP 2 (coverage): after a successful PARTIAL_TAKE the residual qty has no
  broker-side stop. Fix: re-arm for the residual qty after a filled exit.

Constraints honoured: no trading-policy change, no live broker order touched,
offline tests only, no push.

## DONE

### protective_stop.py (new helper, +133 lines)

- `rearm_protective_stop(symbol, stop_price, client=None, live=False, qty=None,
  time_in_force="day", order_type="stop", position_intent="sell_to_close",
  reduce_only=None, base_url=PAPER_BASE_URL, attempts=3, retry_delay=1.0,
  sleep=None)` (L489-620):
  places a FRESH protective sell stop for the symbol's CURRENT broker
  position qty at the GIVEN stop price (never recomputed from a threshold).
  Reuses `place_protective_stop` / `validate_stop` - no HTTP duplicated.
  Never raises: returns `status` = `placed` / `skipped` / `failed`.
  * `skipped` when the position is flat/absent ("no position left -> do not
    re-arm").
  * `qty` is clamped to the position qty (never over-sells).
  * `attempts=3` / `retry_delay=1.0` so a broker that has not yet released
    the shares the cancelled stop reserved does not permanently leave the
    position unprotected.
  * `validate_stop` still refuses to stack a second stop while an order for
    the symbol is open.

### auto_trade.py

- import `rearm_protective_stop as _rearm_protective_stop` (L72-79), guarded
  exactly like the other helper imports.
- `_CANCELLED_PROTECTIVE_STOPS` registry (L2046-2052): symbol ->
  {symbol, order_id, stop_price, qty}. This is how the stop price that was
  in force is carried from the cancel into the re-arm.
- `cancel_protective_stops_before_exit()` (L2151-2207): unchanged behaviour,
  but it now records what it cancelled via `_remember_cancelled_stop()`
  (L2210-2231) - the stop price is surfaced, not recomputed.
- `cancelled_protective_stop(symbol)` (L2234-2236): registry read.
- `current_position_qty(symbol, client=None)` (L2239-2256): the broker's
  CURRENT qty (0 = flat, None = unreachable).
- `rearm_protective_stop_after_exit(symbol, reason, cancelled=None,
  client=None, require_residual=True)` (L2259-2337): the re-arm entry point.
  Never raises; every failure is logged.
  * `require_residual=False` (GAP 1): re-arms for the position's current
    qty; nothing is re-armed when the position is flat.
  * `require_residual=True` (GAP 2): re-arms only when a residual position
    is left, for the residual qty.
- `place_order(..., rearm_on_fill=True)` (L2340+):
  * captures the cancel result (`cancelled_stops`);
  * `_rearm(reason, require_residual)` helper closure - never raises;
  * **GAP 1**: re-arms on a failed exit POST (non-200/201), on a dead order
    (canceled/expired/rejected) and on an exception;
  * **GAP 2**: after a filled/partial-filled exit re-arms for the residual;
  * a "working" order (still live at the exchange) is NOT re-armed - a
    resting stop would reserve the shares the pending exit still has to
    sell (documented in the code).
- `place_order_chunked()` (L2096-2103): passes `rearm_on_fill=is_last_chunk`
  so an intermediate chunk never leaves a stop that would block the next
  chunk of the same exit.

### Tests

- NEW `test_protective_stop_rearm.py` (24 tests): failed exit POST -> exactly
  one re-arm at the previous stop_price and the current position qty;
  successful full exit -> nothing re-armed; successful partial exit -> one
  re-arm for the residual qty (incl. via `place_order_chunked`); a BUY never
  re-arms; a reduce_only BUY never re-arms; another symbol's stop is never
  touched; a non-protective order is never cancelled/re-armed; a failing
  re-arm does not crash the bot and is logged; a missing helper does not
  crash the bot; helper-level tests for `rearm_protective_stop` (qty from the
  position, clamped qty, flat -> skipped, broker refusal -> failed, no
  stacking, bad stop price).
- Test counts (uv + pytest, python 3.14):
  * full suite: **258 passed, 7 subtests passed** (0 failed), 23.08s;
  * the three protective-stop files: **59 passed** (0 failed), 9.60s.

### Live state - read-only verified 12:38Z, UNCHANGED

- cfde8df7-69f0-4184-bbb0-afc8c07cbd12 = ABBV sell stop qty 2 @ 282.38,
  sell_to_close, day, status=new, expires 2026-11-23T21:00:00Z - still the
  ONLY open order. NOT cancelled, modified or replaced.
- ABBV long 2 @ 288.14, qty_available 0 (reserved by that stop), last 285.
- trades.err.log md5 d0824e9eeb499326f02f019141a719da (no new stderr).

### Restart proof (done 12:38:52Z, before the 13:50Z deadline and before the
14:30Z US open)

Restarted exactly the way the bot is restarted today:
`launchctl kickstart -k gui/$(id -u)/ai.nova.trading-bot` (LaunchAgent
`ai.nova.trading-bot` -> `run_bot.sh` -> `python -u auto_trade.py`).

- old PID 48536 (started 12:28:37Z) -> **new PID 49479, started 12:38:52Z**
- the new start time is LATER than the mtime of the changed `auto_trade.py`
  (2026-11-23T12:35:58Z) -> the new code is what is running
- `trades.err.log` md5 still **d0824e9eeb499326f02f019141a719da** (no new
  stderr)
- the new cycle logs no errors: only
  "🚀 Starting V9 Trading Loop / Checking every 30 minutes during market
  hours / 🔎 Pending-exit reconcile enabled / ⏰ 07:38 ET - Market CLOSED /
  Sleeping until next market open check" - an error/traceback/⚠️ scan of the
  new output returns nothing
- read-only re-check right after the restart: **cfde8df7 is still the ONLY
  open order** (open order count = 1, status=new) and ABBV is still long 2
  @ 288.14 with qty_available 0

## LEFT

- Nothing for the two gaps: both are closed, tested and live.
- Not done (out of scope, deliberately): the bot still does not place a
  protective stop on its OWN for a position that never had one - the re-arm
  only restores a stop that was in force before the exit, because the stop
  price must never be recomputed from a threshold (that would be a trading
  policy change).
- A "working" exit order (left live at the exchange) is deliberately NOT
  re-armed: a resting stop would reserve the shares the pending exit still
  has to sell.  Documented in `place_order()`.

## COMMIT HASH

- **edc9f5a** - `fix: re-arm the protective stop when an exit fails or only
  partially fills` (auto_trade.py, protective_stop.py,
  test_protective_stop_rearm.py, PROTECTIVE_STOP_REARM_HANDOFF.md)
- (this handoff update is a follow-up `docs:` commit)
- NOT pushed. 22 commits ahead of origin/main before this work; +2 now.
