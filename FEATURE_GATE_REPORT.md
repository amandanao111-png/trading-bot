# FEATURE_GATE_REPORT.md — what the disable list costs the live BUY gate

**Repo:** `/Users/amandaai/.openclaw/workspace/trading_bot` (git, branch `main`)
**Measured:** 2026-11-23 05:50 GMT, from the BROKER-TRUTH book
(`learning.load_trades()` → 223 rows, all `source == "broker_ledger"`,
all closed, realised P&L **+$39,175.77**, 1,879 fills).
**Evidence base:** the broker book, never the raw journal. The journal owns
`reasons` (the broker does not know why a trade was taken) and is LEFT
JOINed onto the broker's trades; every quantity, price, realised P&L, win
and loss below is the broker's.

---

## 1. The live-tradable universe

The same chain `auto_trade.py` applies, in the same order:

| step | source | count | symbols left |
|---|---|---|---|
| raw universe | `auto_trade._raw_universe` (`STOCKS + ETFS`, deduped) | 33 | — |
| − static blacklist | `auto_trade.SYMBOL_BLACKLIST` (14) | 19 | `auto_trade.ALL_SYMBOLS` |
| − dynamic broker blacklist | `auto_trade.get_auto_blacklist()` (22, broker-derived) | 8 | ABBV, QQQ, SPY, VOO, GLD, SLV, TLT, XLF |
| − whitelist filter | `auto_trade.SYMBOL_WHITELIST` (9) | **3** | **ABBV, QQQ, SLV** |

**Live-tradable universe = 3 symbols: `ABBV`, `QQQ`, `SLV`.**

The whitelist filter is applied on the signal BUY path
(`auto_trade.py:2671`) and on the mean-reversion path
(`auto_trade.py:783`); the dynamic broker blacklist on both paths too
(`auto_trade.py:775`, `:2621`).

### Broker truth for those 3 symbols

| symbol | broker trades | wins | losses | win rate | realised P&L |
|---|---|---|---|---|---|
| ABBV | 6 | 3 | 3 | 50.0% | +$160.38 |
| QQQ | 8 | 6 | 2 | 75.0% | +$779.73 |
| SLV | 25 | 23 | 2 | 92.0% | **+$44,921.28** |
| **total** | **39** | **32** | **7** | **82.1%** | **+$45,861.39** |

SLV alone is the account's biggest winner. It is one of the three names
the gate can still trade.

---

## 2. Per-reason statistics (whole broker book, 223 closed rows)

Scored exactly as `evolution.detect_disabled_features()` scores them:
reason strings longer than 60 chars and any reason containing
`price`/`volume`/`$`/`high`/`low` are excluded; a trade is a win when the
BROKER's realised P&L > 0.

| reason | n | wins | losses | win rate | realised P&L | state |
|---|---|---|---|---|---|---|
| Above VWAP | 55 | 21 | 34 | 38.2% | −$4,583.55 | kept |
| Trend: BULL | 44 | 15 | 29 | **34.1%** | −$4,364.59 | **DISABLED** |
| Trend: UP | 18 | 6 | 12 | **33.3%** | −$1,985.61 | **DISABLED** |
| RSI overbought | 16 | 7 | 9 | 43.8% | −$438.03 | kept |
| RSI oversold | 15 | 5 | 10 | **33.3%** | −$1,389.17 | **DISABLED** |
| Trend: SIDEWAYS (mean-reversion baseline) | 6 | 1 | 5 | 16.7% | −$118.60 | kept — below the `>= 10` floor |
| At upper BB | 4 | 2 | 2 | 50.0% | −$168.88 | kept — below the `>= 10` floor |

The three disabled reasons are exactly the ones the broker book puts under
the 35% win-rate cut at `n >= 10`. The two weakest-looking reasons by win
rate (`Trend: SIDEWAYS`, 16.7%) never get disabled because they have only
6 observations — the `>= 10` floor, unchanged.

**Which reasons are disabled stays exactly as it is on disk:**
`["Trend: BULL", "Trend: UP", "RSI oversold"]`.

---

## 3. The surviving-entry fraction

The gate (`auto_trade.py:2616-2623`) skips a BUY when **ANY** of
`analysis["reasons"]` is in `disabled_features()`. So a BUY entry survives
only when **NONE** of its reasons is disabled. Reasons co-occur, so one
weak reason vetoes an entry whose other reasons are fine.

### Population

The broker book holds **one row per broker exit ORDER**, and one entry can
be closed by several orders (SLV entries with 6 and 7 exit orders exist).
Entries are therefore deduplicated on `(symbol, entry_timestamp)`.

| population | count |
|---|---|
| broker rows in the live universe (ABBV, QQQ, SLV) | 39 |
| → distinct ENTRIES after deduplication | 24 |
| → entries that carry a reason attribution (scorable) | **8** |

The 16 unscorable entries are older broker entries whose journal
attribution did not join; they carry **no** reasons, so the veto cannot be
evaluated on them. They are **excluded**, not assumed to survive — assuming
they survive would silently inflate the fraction.

### Results

| disable list | broker-truth scorable entries | fraction | journal BUY cross-check | fraction |
|---|---|---|---|---|
| **CURRENT** `["Trend: BULL","Trend: UP","RSI oversold"]` | **1 / 8** | **12.5%** | **1 / 12** | **8.3%** |
| **PREVIOUS** `["Trend: UP"]` | 8 / 8 | 100.0% | 12 / 12 | 100.0% |
| **EMPTY** `[]` | 8 / 8 | 100.0% | 12 / 12 | 100.0% |

The journal cross-check (12 raw/reconciled journal BUY rows in the live
universe, all with reasons) reproduces the earlier headline number:
**1 of 12**. The broker-truth book is the primary measurement — the
journal's entry list is a looser population (12 rows vs the broker's 24
distinct entries) and the two agree on the substance: **a near-halt**.

### Per symbol under the CURRENT list

| symbol | broker-truth scorable | survives | journal BUY | survives |
|---|---|---|---|---|
| ABBV | 2 | **0** | 3 | **0** |
| QQQ | 4 | 1 | 5 | 1 |
| SLV | 2 | **0** | 4 | **0** |

### Live-tradable symbols left with ZERO viable entries

> **ABBV and SLV — 2 of the 3 live-tradable symbols.**

Under the current list the gate can still open exactly **one** entry in the
whole live universe, and it is a QQQ entry whose reasons are
`["RSI low", "Trend: SIDEWAYS (mean-reversion baseline)", "High volume: 1.7x", "Below VWAP"]`
— none of them disabled.

SLV, the account's biggest winner (25 broker trades, 92% WR, +$44,921),
is fully vetoed: every one of its entries carries `Trend: BULL`,
`Trend: UP` or `RSI oversold`.

---

## 4. Why this is a near-halt and not a halt

`Trend: BULL` appears on **5 of the 8** live-universe entries and
`Above VWAP` on 5. A reason with a 34.1% win rate is a WEAK signal, but
because the veto is "ANY reason disabled", disabling it removes entries
whose *other* reasons were fine. The union of the three disabled reasons
covers 7 of the 8 scorable entries.

That is the whole point of the interlock: the disable list is a **veto
list**, and a veto list can be scored before it is applied.

---

## 5. Scope note (measured, not assumed)

`disabled_features()` is consulted on **one** BUY path only:
`auto_trade.do_trading_cycle()` (`auto_trade.py:2616-2623`). The
mean-reversion entry path (`auto_trade.execute_mean_reversion_entries()`,
`auto_trade.py:745+`) filters on the event guard, the dynamic blacklist,
the static blacklist and the whitelist, but **never** consults
`disabled_features()`.

So the interlock's "zero surviving entries" test is scoped to the signal
BUY path — the path the disable list actually governs. This is stated
here so the numbers are not read as a claim about every entry path.

---

## 6. The interlock that goes with this measurement

`evolution.py` now refuses to write a disable list that would leave the
live-tradable universe with **exactly ZERO** surviving BUY entries:

- the **previous** list stays on disk, byte-for-byte in its `disabled` array;
- the refusal is recorded loudly in `evolution.json` (a
  `feature_gate_interlock_refusal` entry) **and** in the written artifact
  (`disabled_features.json` → `interlock`);
- the other three tuning artifacts (`symbol_confidence.json`,
  `symbol_position.json`, `time_blocklist.json`) are **not** touched;
- the threshold is **exactly zero**, on purpose: the current 12.5% is a
  near-halt that is **recorded**, not refused;
- if the universe or the score cannot be computed, the candidate list is
  applied **unchanged** — no behaviour change on an error path, and the
  guard never crashes the daily pass.

Tests: `test_feature_gate_guard.py` (offline, synthetic fixtures).
Details: `FEATURE_GATE_HANDOFF.md`.
