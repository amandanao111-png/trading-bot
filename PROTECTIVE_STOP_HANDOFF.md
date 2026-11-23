# PROTECTIVE STOP HANDOFF — ABBV (Alpaca **paper**)

Date: 2026-11-23, ~11:46–12:10 London (06:46–07:10 ET).
Repo: `/Users/amandaai/.openclaw/workspace/trading_bot` @ `890b4f9` (branch `main`, ~17 ahead of origin, **nothing pushed**).
Scope: read-only probes only. **No order was placed, modified or cancelled.** No live order was touched.

---

## 1. Verified position facts (raw probe values)

`GET https://paper-api.alpaca.markets/v2/positions` (11:46 London / 06:46 ET):

```json
[{"asset_id":"09a51104-980a-47b6-ad4d-e4f04059be4a","symbol":"ABBV","exchange":"NYSE",
  "asset_class":"us_equity","qty":"2","qty_available":"2","avg_entry_price":"288.14",
  "side":"long","market_value":"578","cost_basis":"576.28","unrealized_pl":"1.72",
  "unrealized_plpc":"0.00298","current_price":"289","lastday_price":"286.2",
  "change_today":"0.00978"}]
```

Re-probed 11:08 ET / 12:08 London (`protective_stop.py status --symbol ABBV`):
`qty=2, qty_available=2, avg_entry_price=288.14, current_price=288.55, unrealized_pl=0.82`.

| Fact | Value |
|---|---|
| Symbol / side | ABBV / long |
| Qty | **2 shares** (`qty_available` = 2 → nothing reserved by open orders) |
| Avg entry price (broker truth) | **288.14** |
| Current price | 289.00 → 288.55 (moving) |
| Last day price | 286.20 |
| Open orders | **`[]` — zero open orders, confirmed twice** |
| Account | `PA3MZ1E22NWF`, equity 139,167.94, cash 138,589.94, `trading_blocked:false`, **`shorting_enabled:true`** |
| Entry fill | order `7a5723fc-18d4-49cd-99ac-4c45cc9e8a34`, buy market 2 @ 288.14, filled 2026-11-20T17:33:53Z |

**The hard cut:** `auto_trade.py:177` `STOP_LOSS_PCT = 0.02`; applied in `check_exit()` at `auto_trade.py:1940-1945` (`pl_pct <= -(STOP_LOSS_PCT*100)` → `"HARD_STOP"`), where `pl_pct` is computed from the **broker `avg_entry_price`** (`check_exit`, `auto_trade.py:1926-1931`).
→ **288.14 × 0.98 = 282.38** (rounded to the penny).
Trailing does not apply: `TRAILING_START = 0.03` (3%) and the position is at ~0%.

---

## 2. The bot's exit path, precisely

```
run_trading()  ->  do_trading_cycle()            auto_trade.py:2302
   check_exit(symbol, position)                    auto_trade.py:1894
     HARD_STOP when pl_pct <= -2%                  auto_trade.py:1940-1945
   place_order_chunked(symbol, close_qty, "sell", ref_price,
                       reduce_only=True, exit_reason=...)   auto_trade.py:2526
     place_order(symbol, chunk, side, reduce_only=True)    auto_trade.py:2066
       POST /v2/orders  {"symbol","qty","side","type":"market",
                         "time_in_force":"day", "reduce_only":true}   auto_trade.py:2116-2125
```

Confirmed by grep over the whole repo (excluding `.bak.*` and `venv/`):

* `place_order()` **only ever posts `"type": "market"`** — `auto_trade.py:2119`.
* **No `stop`, `stop_limit`, `limit`, `bracket`, `oco`, `oto` order type anywhere.** No `stop_price` / `limit_price` is ever sent.
* **No generic cancel-order capability.** The single `requests.delete` is `auto_trade.py:2199`, inside `place_order()`'s own dead-order branch — it cancels **only the order id it just created**, and only when that order came back `canceled/expired/rejected`. It can never cancel an externally-placed stop.
* `broker_ledger.py` / `broker_view.py` are explicitly **GET-only** and never write.
* The bot wakes every `LOOP_INTERVAL_MINUTES = 30` (`auto_trade.py:201`) → the in-process stop is only checked every 30 min during market hours.

**So today the only thing standing between ABBV and an unbounded loss is a `while True: sleep(1800)` loop.** A gap at the 09:30 ET open, a 09:45 ET flash PMI shock, or a bot crash leaves the position wide open.

---

## 3. THE HAZARD — the most important part of this document

### 3.1 What the hazard is

> **If a plain (standalone) resting SELL stop for 2 ABBV shares exists and the bot's own in-process HARD_STOP fires first and sells the 2 shares at market, the resting stop is NOT cancelled by the broker. It stays live. If ABBV then trades at/below 282.38, that stop is elected, becomes a market sell, and — with no long position left — it opens a 2-share SHORT in an account with `shorting_enabled: true`.**

### 3.2 Evidence

**(a) Alpaca only auto-cancels legs *inside an advanced order group*.**
From the official docs (`https://docs.alpaca.markets/us/docs/orders-at-alpaca`, "Bracket Orders"):

> "A bracket order is a chain of three orders… Importantly, only one of the two exit orders can be executed. **Once one of the exit orders is filled, the other is canceled.**"
> "If any one of the orders is canceled, any remaining open order in the group is canceled."

That cancellation is **intra-group** (parent↔legs of a bracket/OCO/OTO). There is **no documented behaviour anywhere in the Alpaca order docs in which a *standalone* (`order_class: ""`) stop is auto-cancelled because some *other, unrelated* order flattened the position.** The only documented cancellations are: (i) end-of-day expiry of a `day` order, (ii) intra-group bracket/OCO/OTO leg cancellation, (iii) an explicit `DELETE /v2/orders/{id}`.

**(b) The bot's exit is a plain market sell, so it is *not* a group member of anything.** It cannot cancel a stop it does not know about — and it has no cancel path for a foreign order id (see §2).

**(c) The account is on Alpaca's Order Classification System (OCS), so a bare sell on a flat book opens a short.** The broker's own order objects carry `position_intent`:

```json
{"id":"7a5723fc-...","symbol":"ABBV","type":"market","side":"buy",
 "qty":"2","filled_qty":"2","filled_avg_price":"288.14",
 "position_intent":"buy_to_open","order_class":"","time_in_force":"day",
 "status":"filled","expires_at":"2026-11-20T21:00:00Z"}
```

`position_intent` exists on this account ⇒ OCS is live ⇒ the *default* intent for a sell with no long position is "sell to open" (short), not "reject". Combined with `shorting_enabled: true`, the short is permitted.

**(d) Conditional exit orders reserve position quantity.** Same docs:

> "…even if you had an open position, you would not be able to submit two conditional closing orders since **Alpaca's system would view one of the two orders as exceeding the available position quantity**."

This has a second-order consequence, discussed in §3.4.

### 3.3 The mitigation (and why the naive payload is WRONG)

| Payload | Result if the bot's market sell flattens the position first |
|---|---|
| `{"type":"stop","side":"sell","qty":"2","stop_price":"282.38"}` — **no intent** | ❌ **UNSAFE.** Stop stays live; later trigger opens a 2-share SHORT. |
| `{"type":"stop","side":"sell","qty":"2","stop_price":"282.38","position_intent":"sell_to_close"}` | ✅ **SAFE.** On OCS a sell-to-close order may only *reduce* a long. With no long left the broker cancels the stop instead of shorting. |
| `{"type":"stop","side":"sell","qty":"2","stop_price":"282.38","reduce_only":true}` | ✅ Safe by the same semantics (the legacy equivalent). The bot already uses `reduce_only:true` on its market exits and those orders are accepted by this account. |
| `order_class:"oco"` (take-profit + stop-loss) | ❌ **Does NOT fix it.** The OCO legs cancel *each other*, not an unrelated market sell by the bot. The same short-flip hazard remains. |

**⇒ The safe payload MUST carry `position_intent: "sell_to_close"` (or `reduce_only: true`). A bare stop is not acceptable.**

### 3.4 Residual, smaller risks (bookkeeping, not exposure)

1. **The bot's own HARD_STOP market sell may be *rejected* rather than doubled.** Because a conditional exit order reserves position quantity (§3.2d), `qty_available` may drop to 0 while the stop rests. The bot's `reduce_only` market sell for 2 shares could then fail with a 422 ("insufficient shares"). In that branch the position is still protected — the broker stop is the exit — but **the bot will not journal the exit**, so `trade_journal.json` will miss the ABBV close and PnL/learning figures will drift until reconciled from `broker_ledger` (broker fill truth). That is a bookkeeping repair, not a loss of control. Verify with `GET /v2/positions` + `GET /v2/orders?symbol=ABBV` after the exit.
2. **Both could fill** in a violent gap: the bot's market sell fills *and* the stop is elected in the same burst. `sell_to_close` still prevents the short flip, but you can get 0 or 1 extra share of oversell in the classic netted model. Mitigation: `qty_available` after placing the stop; if the bot's sell is rejected, that is the *desired* outcome — let the broker stop work.
3. `day` TIF expires at the close. If you want the stop to survive past today's session use `gtc`; `day` is the right choice for an intraday protective stop and it self-cleans overnight.

### 3.5 Bracket / OCO — is it available on paper, and does it help?

* **Bracket** (`order_class:"bracket"`): ❌ **not usable here.** The entry order (buy 2 @ 288.14 on 2026-11-20) is already filled and is not part of any group. A bracket order *creates a new entry* plus two exits; you cannot graft a stop onto a position that already exists. Confirmed by the docs: "Without a bracket order, you would not be able to submit both entry and exit orders simultaneously since Alpaca's system only accepts exit orders for existing positions."
* **OCO** (`order_class:"oco"`): ✅ **supported on paper, and it *is* the "entry already filled" case** — the docs say: "OCO … is currently only exit order is supported. In other words, **this is the second part of the bracket orders where the entry order is already filled**, and you can submit the take-profit and stop-loss in one order submission." So the framing "OCO is unusable because the entry does not exist" is **incorrect** — OCO is exactly designed for a legacy open position.
  **However OCO still does not mitigate the §3.1 hazard** (its legs cancel each other, not the bot's unrelated market sell), and it *requires* a take-profit leg with a `limit_price` above the stop. **Recommendation: do not use OCO here.** A single `stop` order with `position_intent: sell_to_close` is simpler, has one fewer leg to go wrong, and is the only version that is protected against the bot's own exit.
* **OTO** (`order_class:"oto"`): attaches only a stop-loss to an *entry* order — same problem as bracket (there is no entry order to attach to). Not usable.

---

## 4. The exact safe order payload

```json
{
  "symbol": "ABBV",
  "qty": "2",
  "side": "sell",
  "type": "stop",
  "stop_price": "282.38",
  "time_in_force": "day",
  "position_intent": "sell_to_close"
}
```

Field-by-field justification:

| Field | Value | Why |
|---|---|---|
| `symbol` | `ABBV` | the only open position |
| `qty` | `"2"` | exactly the held position — never more |
| `side` | `sell` | closing order |
| `type` | `stop` | Alpaca: a stop becomes a **market** order once elected. Sell stops are **not** converted to stop-limit. It guarantees the *trigger*, not the *fill price* — a gap can fill worse than 282.38. |
| `stop_price` | `"282.38"` | `288.14 × 0.98`, the bot's own hard cut. 2 decimals (Alpaca's sub-penny rule: ≥ $1 → max 2 dp). |
| `time_in_force` | `day` | expires at the close; no overnight ghost. (`gtc` is the alternative if you want it to persist.) |
| `position_intent` | `sell_to_close` | **the safety field.** On OCS a sell-to-close may only reduce a long; with no long the broker cancels it instead of opening a short. |
| `reduce_only` | *omit* (or `true`) | legacy equivalent of the above; the bot already uses it successfully on this account. Left out of the default payload to avoid sending two mutually-exclusive intent fields. |

Rejected on purpose: `order_class:"oco"` / `"bracket"` / `"oto"` (see §3.5), `extended_hours:true` (not supported for stop orders), a `limit_price` (turns it into a stop-limit that can sit unfilled through the very move you are protecting against), and any `qty` > 2.

---

## 5. THE ONE-LINERS (for the USER to run — I did not run them)

Both operate on **paper-api.alpaca.markets** only.

### 5.1 Place the protective stop (this is the one that matters)

```bash
cd /Users/amandaai/.openclaw/workspace && K=$(grep -m1 '^ALPACA_API_KEY=' .env | cut -d= -f2- | tr -d '"'"'" | tr -d "'") && S=$(grep -m1 '^ALPACA_API_SECRET=' .env | cut -d= -f2- | tr -d '"'"'" | tr -d "'") && curl -s -u "$K:$S" -X POST https://paper-api.alpaca.markets/v2/orders -H 'Content-Type: application/json' -d '{"symbol":"ABBV","qty":"2","side":"sell","type":"stop","stop_price":"282.38","time_in_force":"day","position_intent":"sell_to_close"}'
```

Read the `"id"` from the response — **that is the order id you need to cancel it.**

Equivalent via the new helper module (dry-run unless `--live`):

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot && ./venv/bin/python protective_stop.py place --symbol ABBV --qty 2 --stop-price 282.38 --live
```

### 5.2 Cancel the protective stop

```bash
cd /Users/amandaai/.openclaw/workspace && K=$(grep -m1 '^ALPACA_API_KEY=' .env | cut -d= -f2- | tr -d '"'"'" | tr -d "'") && S=$(grep -m1 '^ALPACA_API_SECRET=' .env | cut -d= -f2- | tr -d '"'"'" | tr -d "'") && curl -s -u "$K:$S" -X DELETE https://paper-api.alpaca.markets/v2/orders/<ORDER_ID>
```

Equivalent via the helper:

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot && ./venv/bin/python protective_stop.py cancel --order-id <ORDER_ID> --live
```

### 5.3 Verify (read-only, safe to run at any time)

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot && ./venv/bin/python protective_stop.py status --symbol ABBV
```

### 5.4 Order of operations (important)

1. **Place the broker stop FIRST**, before the 09:30 ET open / 09:45 ET PMI.
2. Check `qty_available` afterwards. If it drops to 0, the bot's own in-process HARD_STOP market sell may start failing with a 422 — **that is the intended, safe outcome** (the broker stop becomes the only exit), but expect the bot to log a failed exit and to miss the journal row (§3.4.1).
3. If the bot closes the position first, **cancel the resting stop manually** — `sell_to_close` should already neutralise it, but cancelling removes all doubt.
4. Re-check at the close; a `day` stop expires by itself.

---

## 6. Deliverable B — `protective_stop.py` (new module, NOT wired in)

Added (new files only, nothing in `auto_trade.py` touched, bot not restarted, nothing auto-enabled):

* `trading_bot/protective_stop.py` — `place_protective_stop()` / `cancel_protective_stop()`, plus `build_stop_payload()`, `stop_price_from_entry()`, `validate_stop()`, a thin `AlpacaClient`, and a CLI (`place` / `cancel` / `status`).
  * **Dry-run by default** — no POST/DELETE unless `live=True` (`--live`).
  * **Paper-only** — a non-paper base URL raises.
  * Rejects: stop qty > position qty, flat/short position, sell stop at/above the current price, a second exit order already resting on the symbol, and any sell stop that is not `sell_to_close`.
* `trading_bot/test_protective_stop.py` — 14 pytest tests, no network (fake client injected).

Commit: **`22fcd7cd8d4d496883d51b6d5f88dc4a0c05fecf`** — `trading bot: add broker-side protective stop helper (dry-run by default)`

Test command and result:

```
cd /Users/amandaai/.openclaw/workspace/trading_bot && ./venv/bin/python -m pytest test_protective_stop.py -q
..............                                                           [100%]
14 passed in 0.04s
```

---

## 7. Verdict / blockers

* **Is a broker-side protective stop safely placeable today?** **YES — at 282.38**, as a `stop` / `sell` / qty `2` / TIF `day` order carrying `position_intent: "sell_to_close"`.
* **Hazard verdict (one sentence):** A *bare* standalone sell stop is **not** safe — Alpaca does not auto-cancel it when the bot's own in-process hard stop sells the position first, so it would stay live and open a 2-share SHORT; the `sell_to_close` intent is what makes it safe.
* **Hard blockers:** none for placing the stop. **Named caveats:**
  1. **I could not empirically verify** that Alpaca's paper engine honours `position_intent: "sell_to_close"` on a *stop* order — placing a probe order was out of scope for me (order placement was explicitly forbidden). The evidence is (i) the account demonstrably runs OCS (`position_intent` present on its own order objects) and (ii) the bot's `reduce_only: true` market exits are accepted by this same account. **If the POST returns 422 on `position_intent`, re-send with `"reduce_only":true` instead** (semantically equivalent, and proven accepted on this account).
  2. The bot's own market exit may start failing while the stop rests (share reservation). This is the *safe* failure, but it will leave a gap in `trade_journal.json` → reconcile from `broker_ledger`.
  3. A stop guarantees the *trigger*, not the *fill price* — a gap through 282.38 fills worse. With VIX ~36 and a 09:45 ET flash PMI print, a 2–5% gap through the level is plausible.
  4. **No bracket/OCO mitigation exists** — §3.5. The `sell_to_close` intent is the only protection.
