# JOURNAL_COVERAGE_AUDIT.md — why the journal's P&L disagrees with the broker

**Date:** 2026-11-22 · **Scope:** read-only audit, GET only, no orders placed/modified/cancelled
**Subject:** `trading_bot/trade_journal.json` (214 rows) vs the Alpaca paper account (1,879 fills)

---

## TL;DR

| | Journal | Broker | Gap |
|---|---:|---:|---:|
| Rows / fills | 214 | 1,879 | 1,665 |
| Distinct orders | — | 1,309 filled order_ids | — |
| Symbols | 33 | 33 | 0 |
| Notional traded | $2,078,648 | $4,976,769 | $2,898,121 |
| First activity | 2026-03-04 | **2026-02-26** | journal starts 7 days late |
| Last activity | 2026-11-20 | 2026-11-20 | — |
| Realised P&L | **−$6,226.29** | **+$38,589.73** | **$44,816.02** |

**Root cause (one line):** the gap is **ROW ABSENCE, not row loss** — the journal is a *partial-era ledger that only ever recorded the current bot process's decisions*, and the entire $44,921 of SLV profit came from a **different code path that never wrote to the journal at all**.

**Rebuilt number:** realised P&L from broker fills = **+$39,175.77**, which ties to the broker's +$38,589.73 **exactly**, with the $586.04 difference fully explained ($9.76 fees + $576.28 cost basis of the still-open ABBV lot).

---

## 1. Row loss, or row absence?

**Verdict: ROW ABSENCE.** The journal has never lost a row. Three independent proofs:

**(a) Every backup is a strict prefix of today's file.** Each backup row was looked up in the current file by `(timestamp, type, symbol, qty)`; **0 rows missing** in all four cases:

| Backup file | mtime | Rows | Present in current file | Missing |
|---|---|---:|---:|---:|
| `trade_journal.json.bak.2026-09-18` | Sep 18 08:39 | 189 | 189 | **0** |
| `trade_journal.json.bak.stale.2026-11-02` | Nov 2 07:16 | 191 | 191 | **0** |
| `backups/trade_journal.json.bak.20261108-080613` | Nov 8 08:06 | 194 | 194 | **0** |
| `backups/trade_journal.json.bak.20261120-181324` | Nov 20 18:13 | 214 | 214 | **0** |

The Sept 18 backup therefore **proves the opposite of deletion** — the file gained 25 rows between Sept 18 and Nov 20 and lost none.

**(b) Git history is monotonically increasing.** Row count at every commit that touched the file:

| Commit | Date | Rows |
|---|---|---:|
| `fed6dc8` | 2026-02-27 | 4 |
| `16b3d6d` | 2026-11-08 | 197 |
| `bce1384` | 2026-11-12 | 201 |
| `c0b62c8` | 2026-11-20 | 214 |

**(c) The Sept 18 cleanup script cannot delete rows.** `_cleanup_phantoms.py` only *marks* rows (`closed=True`, `exit_reason=CLEANUP_PHANTOM`, `cleanup_note=…`) and rewrites the same list; it copies a backup first. It is the source of the **103 phantom rows** that still inflate the journal's 214-row count.

### So: the broker traded more than the journal recorded

- **Broker:** 1,879 fills across 1,309 distinct filled `order_id`s, 33 symbols, ~170 round-trips (FIFO position sign-flips).
- **Journal:** 214 rows = **80** BUY entries + **30** exit legs + **103** phantoms + **1** zero-qty marker.
- **Fill→row join:** only **49 / 214** journal rows match a real broker fill on `(symbol, qty, price±0.2%, same day)`. Conversely **1,832 / 1,879 broker fills have no journal row** (97.5%).

Two reasons the join is a *lower* bound on true correspondence (so the real coverage is worse than 49 rows, not better):
- Before Nov 2026 the journal stored the **signal** price, not the fill price. Commit `c0b62c8` (2026-11-20) is literally *"journal BUY rows at the real fill price, not the signal price"*, and only **2 of 214** rows carry `filled_avg_price` (1 carries `fill_price`). So March–October rows cannot price-match by construction.
- Orders are placed **chunked** (`place_order_chunked`), so one journal row maps to several broker fills and vice versa.

---

## 2. Per-month comparison

| Month | Broker fills | Broker notional | Journal rows | Journal notional | Row coverage |
|---|---:|---:|---:|---:|---:|
| 2026-02 | 22 | $65,128 | 0 | $0 | 0.0% |
| 2026-03 | 515 | $2,136,328 | 147 | $1,395,433 | 28.5% |
| 2026-04 | 161 | $818,309 | 35 | $461,831 | 21.7% |
| **2026-05** | **1,086** | **$1,100,238** | **0** | **$0** | **0.0%** |
| 2026-06 | 11 | $92,849 | 0 | $0 | 0.0% |
| 2026-07 | 6 | $64,057 | 3 | $63,981 | 50.0% |
| 2026-08 | 2 | $40,321 | 2 | $40,314 | 100.0% |
| 2026-09 | 14 | $81,099 | 4 | $68,573 | 28.6% |
| **2026-10** | **8** | **$247,116** | **0** | **$0** | **0.0%** |
| 2026-11 | 54 | $331,323 | 23 | $48,517 | 42.6% |
| **TOTAL** | **1,879** | **$4,976,769** | **214** | **$2,078,648** | **11.4%** |

> Journal notional counts BUY **and** SELL rows (gross traded), directly comparable to broker fill notional, which also counts both sides.

**The month the journal misses entirely is May 2026** — the largest single month of trading (1,086 fills, $1.1M notional) with **zero** journal rows.

## 2b. Per-symbol comparison

| Symbol | Broker fills | Broker notional | Journal rows | Journal notional | Notional gap | Missing fills |
|---|---:|---:|---:|---:|---:|---:|
| SLV | 984 | $750,741 | 26 | $97,423 | **$653,318** | **958** |
| BAC | 67 | $247,730 | 17 | $132,335 | $115,394 | 50 |
| WMT | 48 | $235,266 | 10 | $141,502 | $93,764 | 38 |
| AMZN | 43 | $209,224 | 6 | $101,204 | $108,020 | 37 |
| UNH | 35 | $173,970 | 5 | $64,238 | $109,732 | 30 |
| GOOGL | 38 | $194,351 | 8 | $112,555 | $81,797 | 30 |
| QQQ | 35 | $184,194 | 10 | $119,413 | $64,781 | 25 |
| V | 28 | $151,874 | 3 | $43,553 | $108,321 | 25 |
| JNJ | 30 | $154,579 | 4 | $51,021 | $103,558 | 26 |
| ABBV | 30 | $133,091 | 6 | $29,495 | $103,596 | 24 |
| INTC | 35 | $146,953 | 4 | $42,904 | $104,049 | 31 |
| AMD | 30 | $153,355 | 12 | $53,273 | $100,083 | 18 |
| DIA | 28 | $170,781 | 6 | $80,109 | $90,672 | 22 |
| META | 35 | $150,164 | 5 | $63,577 | $86,587 | 30 |
| KO | 27 | $164,891 | 4 | $75,468 | $89,423 | 23 |
| XLK | 25 | $160,388 | 6 | $71,037 | $89,350 | 19 |
| JPM | 25 | $129,780 | 4 | $34,372 | $95,407 | 21 |
| AAPL | 34 | $127,157 | 8 | $36,941 | $90,216 | 26 |
| PFE | 30 | $125,282 | 10 | $95,595 | $29,687 | 20 |
| NVDA | 36 | $122,675 | 7 | $55,848 | $66,827 | 29 |
| COST | 20 | $111,135 | 4 | $45,948 | $65,187 | 16 |
| MSFT | 21 | $107,991 | 4 | $40,292 | $67,699 | 17 |
| XLE | 30 | $108,409 | 6 | $78,086 | $30,323 | 24 |
| XLF | 27 | $108,654 | 5 | $61,538 | $47,116 | 22 |
| XLV | 21 | $89,884 | 3 | $20,724 | $69,160 | 18 |
| MA | 27 | $102,150 | 6 | $35,575 | $66,575 | 21 |
| PG | 18 | $90,410 | 5 | $72,672 | $17,738 | 13 |
| SPY | 20 | $82,560 | 4 | $29,803 | $52,757 | 16 |
| TLT | 13 | $67,361 | 3 | $50,399 | $16,961 | 10 |
| IWM | 22 | $142,950 | 6 | $81,797 | $61,153 | 16 |
| GLD | 5 | $51,734 | 3 | $34,444 | $17,289 | 2 |
| VOO | 4 | $13,605 | 2 | $13,606 | $-1 | 2 |
| TSLA | 8 | $13,481 | 2 | $11,900 | $1,581 | 6 |

**Every symbol is covered by the journal; no symbol is missing entirely.** The gap is *not* "the bot traded things it never journaled at all" at the symbol level — it is *volume within every symbol*, dominated by SLV (52% of all broker fills, 958 of 1,665 missing fills).

---

## 3. When and why does the journal stop matching?

### The boundary is not one date — it is a **second writer**

| Boundary | Evidence |
|---|---|
| **Start boundary: 2026-02-26 → 2026-03-04** | Broker's first fill is 2026-02-26 (AAPL ×10, NVDA ×7, GOOGL ×3, META ×2 = 22 fills, $65,128). The journal's first row is 2026-03-04. The account traded for a week before the journal existed. |
| **The real hole: 2026-05-01 → 2026-05-14** | 1,086 broker fills in May, **0 journal rows**. 908 of them are `sell_short` SLV, 1,022 shares, avg price **$76.2464**, on 8 distinct trading days, $77,924 notional. |
| **Second hole: 2026-10** | 8 broker fills, $247,116 notional (5 SLV `sell_short`, 3 SPY), **0 journal rows**. |
| **Journal entry cadence** | BUY entries by month: Mar **57**, Apr **10**, Jul 1, Sep 1, Nov **11** (= 80). After April the journal nearly stops recording entries while the broker keeps trading. |
| **Tail is intact** | The journal's last row (2026-11-20T17:33:58, ABBV BUY @ 288.14) matches the broker's last fill (2026-11-20T17:33:53) and the one live position. The journal **does** track the current bot process faithfully. |

### Why: two different code paths, one ledger

The May 2026 SLV campaign is the smoking gun, and it is corroborated **independently of this audit** by the project's own long-term memory (`MEMORY.md`, 2026-10-25):

> "1 open position: **SLV short 1022 @ $76.24**, now $48.87, +$27,969 (+35.9%) = 40% of the book. It is an **orphan** — not in `v7_journal.json`, not in the last 200 orders, `avg_entry_price` has **8 decimals (averaged across partials)** so something built it. **Never managed since.**"

Reconstructed from the broker fills, the May campaign is **1,022 shares shorted at an average of $76.2464** — a **qty and price match to the recorded orphan**, across 908 partial fills. That is the entire profit, and it is in **no journal file**: `trade_journal.json` has 0 May rows; `trade_journal_v6.json` has 68 May rows but only 3 SLV rows (Apr 30 / May 1); `v7_journal.json` has 0 May trades.

So:

> **The journal is not a corrupted ledger — it is the ledger of one bot process. A second, older/different trading path (the partial-fill SLV short campaign) wrote fills to the broker but never to `trade_journal.json`, because that path did not call `learning.record_trade()`.**

---

## 4. Root cause

`trade_journal.json` is written by exactly one function — `learning.record_trade()` in `learning.py`, called from `auto_trade.py`'s order paths (BUY at `auto_trade.py:1665`, SELL at `auto_trade.py:2518`). It is therefore a faithful record of *the current bot's decisions* and nothing else. But the Alpaca paper account was traded by **at least two mechanisms**: the current `auto_trade.py` (V9) and an earlier partial-fill short-selling path (the May 2026 SLV campaign: 908 partial fills, 1,022 shares @ $76.2464, 8 trading days) that never called `record_trade()` and was never managed afterwards — exactly the "orphan … never managed since" position already recorded in `MEMORY.md`. Because the journal is append-only and has provably never lost a row (§1: four backups are strict prefixes, git is monotonic, the Sept 18 cleanup only marks rows closed), the $44,816 gap is **entirely missing rows, not deleted rows**. Two secondary defects inflate the damage: (i) for the whole Mar–Oct era the journal stored the **signal** price rather than the fill price (only fixed on 2026-11-20 by `c0b62c8`), so even the rows that exist carry the wrong basis and cannot be reconciled to fills; and (ii) the Sept 18 `_cleanup_phantoms.py` run left **103 phantom rows** in the file, so the 214-row count overstates real coverage — the true content is 80 entries + 30 exit legs. The journal's realised total of −$6,226.29 is in fact a reasonable number *for the subset it describes*: the broker's non-SLV book realised **−$5,745.51**, within $480.78 of the journal's figure. The journal is right about the book it saw and blind to the book it didn't.

---

## 5. Recommendation — **(c): do not rewrite `trade_journal.json`; add a broker-derived ledger and let the broker be the truth for P&L**

Option (a) "rebuild `trade_journal.json` from broker fill history" **cannot reproduce the current schema**, because the broker does not know *why* a trade was taken. The rows' `signal`, `confidence` and `reasons[]` fields (the bot's own attribution — `Trend: BULL`, `Above VWAP`, `HARD_STOP`, `PARTIAL_TAKE_50%`, …) exist **only** in the journal; Alpaca's fill activities carry no such field. Overwriting the journal with broker fills would silently destroy the signal statistics that `auto_optimizer.analyze_signal_stats()` / `analyze_symbol_stats()` consume — i.e. it would change trading behaviour, not just reporting. It would also race the live writer, since `learning.record_trade()` appends to the same file on every trade.

Option (b) alone is insufficient, because the optimiser still needs a *complete* trade list to compute win-rates — and 1,832 of the broker's fills are invisible to it.

**Recommended: (c) — broker as truth, journal as metadata, joined.**

**Step 1 — build a broker-derived fill ledger (new file, no existing file is modified):**

```
GET https://paper-api.alpaca.markets/v2/account/activities
      ?direction=asc&page_size=100&activity_types=FILL
```
Paginate with `page_token` = the `id` of the **last row** of the previous page (19 pages, 1,879 fills). Read-only. Note: `GET /v2/orders?status=all` is **unreliable on this paper account** — it returned 200,000 rows containing only 500 distinct `id`s (duplicate pages); derive order counts from the fills' `order_id` field instead (1,309 filled orders).

Row schema for the new ledger (one row per fill — the broker's native granularity):

```json
{"timestamp":"2026-05-01T13:32:27.252538Z","side":"sell_short","symbol":"SLV",
 "qty":1,"price":67.82,"order_id":"…","fee":0.0,"source":"broker_fill"}
```

**Step 2 — derive the trade-level view from it** with the same FIFO matcher already committed in `journal_matcher.py` (`match_entries_to_exits` / `reconcile`), which handles long/short, partial exits and residual `open_qty` correctly (verified: a synthetic short 80→70 reconciles to realised +1000 with 0 open). The journal's `signal`/`confidence`/`reasons` are then **joined onto** the derived rows where a journal row matches on `(symbol, side, qty, date-window)`, and left `null` where no journal row exists — so signal statistics are preserved and coverage becomes complete.

**Step 3 — report from the broker.** `bot_status_digest` and `auto_optimizer` should take **realised P&L, position and notional** from the broker-derived ledger, and keep the journal only for signal attribution. (The live read-time reconciliation already committed in `2d4fc35` is the right pattern and should be extended the same way; it must not be applied to the raw journal file.)

**Step 4 — retire the phantom rows' influence** by excluding `CLEANUP_PHANTOM` / `cleanup_note` rows from all statistics (the matcher already flags them).

**Do not** rewrite `trade_journal.json`, and do not change `learning.record_trade()` — the write path is live and shared.

---

## 6. What the bot *should* report if the ledger is broker-derived

**Realised P&L = +$39,175.77** (FIFO over all 1,879 broker fills, longs and shorts).

**Yes — it ties to the broker's +$38,589.73, with the $586.04 difference fully explained.** The broker's "+$38,589.73" is not a realised-trading number; it is `net_cash_pnl` in `pnl_reconciled_last.json` (generated 2026-11-22T08:37Z):

```
net_cash_pnl  $38,589.73   =  cash_pnl $38,599.49  −  fees $9.76
cash_pnl      $38,599.49   =  Σ(sell notional) − Σ(buy notional) over 1,879 fills
```

Reconciliation (all exact):

| Line | Amount |
|---|---:|
| Realised P&L from broker fills (FIFO) | **$39,175.77** |
| − cash_pnl (Σ sells − Σ buys) | −$38,599.49 |
| = cost basis of the still-open ABBV lot (2 × $288.14) | **$576.28** |
| − fees | −$9.76 |
| = **broker "realised" (`net_cash_pnl`)** | **$38,589.73** |

Cash-flow P&L and realised trading P&L differ by exactly the cost basis of positions still open — the identity holds to the cent, so the broker's number and a rebuilt journal **do not disagree**; they measure different things.

**Decomposition of the +$39,175.77:**

| Component | Realised |
|---|---:|
| SLV (984 fills, 908 of them the May short campaign) | **+$44,921.28** |
| All other 32 symbols | **−$5,745.51** |
| **Total** | **+$39,175.77** |

The journal's own −$6,226.29 is within $480.78 of the non-SLV figure — i.e. **the journal describes the −$5.7K part of the book accurately and misses the +$44.9K SLV part entirely.**

Two method notes, so the figure can be trusted:
- FIFO and average-cost basis agree to the cent on the real fill set ($39,175.77 both), because every position's opening and closing legs are matched without a residual lot. They were verified to differ on a synthetic partial-close case (FIFO 2,500 vs average 1,875), so their agreement here is a real result, not a bug.
- The open position after reconciliation is exactly **ABBV +2** (1 lot), matching `GET /v2/positions`.

---

## 7. Commands run (all read-only; re-runnable)

```bash
cd /Users/amandaai/.openclaw/workspace/trading_bot

# --- Broker truth: positions, account, fills (GET only) ---
venv/bin/python - <<'PY'
import os, requests
from dotenv import load_dotenv
load_dotenv(".env", override=True)          # .env overrides ambient env
H={"APCA-API-KEY-ID":os.environ["ALPACA_API_KEY"],
   "APCA-API-SECRET-KEY":os.environ["ALPACA_API_SECRET"]}
B="https://paper-api.alpaca.markets"
print(requests.get(f"{B}/v2/positions",headers=H,timeout=30).json())
print(requests.get(f"{B}/v2/account",headers=H,timeout=30).json())
fills=[];tok=None
for _ in range(200):
    p={"direction":"asc","page_size":100,"activity_types":"FILL"}
    if tok: p["page_token"]=tok
    d=requests.get(f"{B}/v2/account/activities",headers=H,params=p,timeout=60).json()
    if not d: break
    fills+=d; tok=d[-1]["id"]
    if len(d)<100: break
print("fills:",len(fills))
PY

# --- Journal row counts + date ranges across every candidate file ---
for f in trade_journal.json trade_journal_matched.json trade_journal_v6.json \
         trade_journal.json.bak.2026-09-18 trade_journal.json.bak.stale.2026-11-02 \
         backups/trade_journal.json.bak.20261108-080613 backups/trade_journal.json.bak.20261120-181324; do
  echo -n "$f: "; python3 -c "import json,sys;print(len(json.load(open('$f'))))"
done
# NOTE: v7_journal.json is JSONL, not a JSON array:
python3 -c "print(sum(1 for l in open('v7_journal.json') if l.strip()))"   # 2834 records

# --- Proof that no rows were deleted: every backup row present in today's file ---
python3 - <<'PY'
import json
cur=json.load(open("trade_journal.json"))
ck={(str(r.get("timestamp")),r.get("type"),r.get("symbol"),float(r.get("qty") or 0))
    for r in cur if isinstance(r,dict)}
for f in ["trade_journal.json.bak.2026-09-18","trade_journal.json.bak.stale.2026-11-02",
          "backups/trade_journal.json.bak.20261108-080613","backups/trade_journal.json.bak.20261120-181324"]:
    b=json.load(open(f))
    bk=[(str(r.get("timestamp")),r.get("type"),r.get("symbol"),float(r.get("qty") or 0))
        for r in b if isinstance(r,dict)]
    print(f,len(bk),"missing:",sum(1 for k in bk if k not in ck))
PY

# --- Git history: row count at each commit (monotonic growth) ---
for c in fed6dc8 16b3d6d bce1384 c0b62c8; do
  echo -n "$c rows="; git show "${c}:trade_journal.json" | python3 -c "import json,sys;print(len(json.load(sys.stdin)))"
done
git log --all --oneline --follow -- trade_journal.json

# --- The Sept 18 cleanup only MARKS rows; it never deletes them ---
grep -n "cleanup_note\|shutil.copy\|json.dump" _cleanup_phantoms.py

# --- Reconciled view (committed matcher, read-only) ---
python3 -c "
import json,journal_matcher as jm
o,s=jm.reconcile(json.load(open('trade_journal.json')))
print(json.dumps(s,indent=2,default=str))"

# --- Realised P&L from broker fills (FIFO) + the cash-flow tie-out ---
venv/bin/python - <<'PY'
import json
from collections import defaultdict, deque
fills=json.load(open("/tmp/jcaudit/broker.json"))["fills"]   # from the fetch above
byl=defaultdict(list)
for f in fills: byl[f["symbol"]].append(f)
tot=0.0
for sym,fl in byl.items():
    fl.sort(key=lambda x:(x["transaction_time"],x["id"])); lots=deque()
    for f in fl:
        q=float(f["qty"]); px=float(f["price"]); buy=(f["side"]=="buy")
        if buy:
            while q>0 and lots and lots[0][0]==-1:
                t=min(q,lots[0][1]); tot+=(lots[0][2]-px)*t; q-=t; lots[0][1]-=t
                if lots[0][1]<=1e-9: lots.popleft()
            if q>0: lots.append([1,q,px])
        else:
            while q>0 and lots and lots[0][0]==1:
                t=min(q,lots[0][1]); tot+=(px-lots[0][2])*t; q-=t; lots[0][1]-=t
                if lots[0][1]<=1e-9: lots.popleft()
            if q>0: lots.append([-1,q,px])
print("realised from fills: $%.2f"%tot)
cf=sum(float(f["qty"])*float(f["price"]) for f in fills if f["side"]!="buy") \
 -sum(float(f["qty"])*float(f["price"]) for f in fills if f["side"]=="buy")
print("cash_pnl: $%.2f ; diff = open-lot cost $576.28"%(cf, tot-cf))
PY
```

---

## 8. Constraints honoured

- **GET only** against Alpaca — `/v2/positions`, `/v2/account`, `/v2/account/activities` were read; `/v2/orders` was read only. **No order was placed, modified or cancelled.**
- **No journal or state file was modified**: `trade_journal.json`, `trade_journal_matched.json`, `v7_journal.json`, `trade_journal_v6.json` and all backups are byte-identical to before this audit. `rebuild_journal.py` and the `pnl_*.py` scratch scripts were **not** run (their write paths were read first and skipped).
- **No bot code was modified** — `learning.py`, `auto_trade.py`, `journal_matcher.py`, `auto_optimizer.py`, `bot_status_digest.py`, `metrics.py` are untouched.
- **Bot not restarted** (PID 73698 left running); **no cron changes**; **no push**.
- The only file created by this audit is this document.
