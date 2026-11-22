# JOURNAL MATCHER HANDOFF

**Task:** Fix `trade_journal.json` entry/exit matcher so the trading bot's own ledger
agrees with the broker, and make the journal a usable risk record.

**Status:** COMPLETE (2026-11-22, ~11:20 London)

---

## DONE

- [x] **STEP 0** — this handoff file (created before any code was touched).
- [x] **STEP 1** — diagnosis of every SELL row (see table below).
- [x] **STEP 2** — `trading_bot/journal_matcher.py`: pure `reconcile(rows) -> (corrected_rows, summary)`.
- [x] **STEP 3** — `trading_bot/rebuild_journal.py`: writes `trade_journal_matched.json`,
      backs up `learned_stats.json`, rebuilds it, reconciles against broker truth.
- [x] **STEP 4** — `trading_bot/test_journal_matcher.py` (pytest, 11 tests).
- [x] **STEP 5** — `auto_trade.py` BUY row now carries `stop` + `entry_price`.
- [x] **STEP 6** — bot restarted, restart proof + position survival verified.
- [x] **STEP 7** — this file finalised; only the changed files committed.

## LEFT / NOT FIXED

- The 11 unmatched exit legs stay unmatched (see STEP 1 table). Their P&L
  (+$1,395.23 gross) is reported as `unattributed_exit_pnl`, not counted as a trade.
- The journal still holds only 214 rows against 1,879 broker fills, so journal
  realised P&L cannot equal broker realised P&L. The gap is COVERAGE, not a
  reconciliation failure — reported, not papered over.
- `learning.record_trade()` (the upstream writer) still writes SELL rows with
  `closed=False`. **Not modified** — it is the shared learning module and the
  matcher corrects its output downstream. A future fix should make
  `record_trade()` close the SELL row it writes.
- `bot_status_digest.derive_open_positions()` still reads the RAW
  `trade_journal.json`, not the matched ledger. It happens to be right today
  (it filters negative quantities) but it is still fed the raw file.
- `auto_optimizer.py` reads the raw journal for its 14-day window, so it
  still sees the legacy rows. Its `learned_stats.json` input is now correct.
- Legacy March-2026 rows keep their ORIGINAL recorded `pnl` when no live exit
  leg survived (the old single-row schema). Those are not recomputed.

---

## THE DEFECT

`learning.record_trade()` appends a SELL exit leg with `closed=False` and
`entry_price=None`, then closes the oldest open BUY of that symbol. Two
consequences:

1. Every exit leg looked like an **OPEN position** to every consumer that
   reads the journal as a book. The journal claimed **32 open rows**; the
   broker held **exactly one** (ABBV +2).
2. The match itself was "oldest open BUY of that symbol" — no quantity check,
   no price check, no timestamp check — so exits attached to entries they
   never closed.

`learned_stats.json` was then rebuilt from that broken ledger, so the
optimiser was being fed phantom positions and phantom losses.

---

## STEP 1 — DIAGNOSIS (exact counts)

30 exit legs (type=SELL, non-phantom) in the journal.

**Matched to a BUY: 19 / 30**

| BUY row | Symbol | BUY qty @ px | SELL row | Signal | Take |
|---|---|---|---|---|---|
| 66 | SLV | 128 @ 80.92 | 69 | STOP_LOSS | 128 |
| 132 | SLV | 251 @ 64.09 | 137 | PARTIAL_TAKE_50% | 126 |
| 132 | SLV | " | 138 | PARTIAL_TAKE_50% | 63 |
| 132 | SLV | " | 139 | PARTIAL_TAKE_50% | 32 |
| 132 | SLV | " | 141 | PARTIAL_TAKE_50% | 16 |
| 132 | SLV | " | 142 | PARTIAL_TAKE_50% | 8 |
| 132 | SLV | " | 143 | PARTIAL_TAKE_50% | 4 |
| 132 | SLV | " | 144 | PARTIAL_TAKE_50% | 2 |
| 192 | SLV | 241 @ 44.8601 | 194 | SELL | 120 |
| 193 | QQQ | 1 @ 693.20 | 195 | SELL | 1 |
| 192 | SLV | " | 196 | SELL | 121 |
| 197 | NVDA | 5 @ 174.43 | 200 | HARD_STOP | 5 |
| 199 | BAC | 53 @ 50.71 | 202 | RSI_EXIT | 53 |
| 198 | AAPL | 1 @ 354.83 | 203 | RSI_EXIT | 1 |
| 201 | QQQ | 3 @ 687.8301 | 204 | HARD_STOP | 3 |
| 205 | SLV | 62 @ 43.13 | 206 | HARD_STOP | 62 |
| 208 | ABBV | 2 @ 288.11 | 210 | HARD_STOP | 2 |
| 209 | BAC | 27 @ 49.035 | 211 | REVERSE_SIGNAL | 27 |
| 207 | AAPL | 5 @ 352.865 | 212 | REVERSE_SIGNAL | 5 |

**Unmatched: 11 / 30** — all SLV, all PARTIAL_TAKE_50% except one:

| SELL row | qty @ px | Reason | Why |
|---|---|---|---|
| 50 | 118 @ 74.71 | `entry_dated_after_exit` | The BUY that opened this SLV lot predates the journal's first SLV row (row 66 is dated 2026-03-10T18:30, the exits 2026-03-10T14:01). |
| 52, 55, 57, 59, 60, 63, 64 | 59/30/15/8/4/2/1 @ 74.71 | `entry_dated_after_exit` | Same ladder, same reason. |
| 65 | 0 @ 74.71 | `zero_quantity_exit` | A zero-quantity rung of the same PARTIAL_TAKE ladder. |
| 145 | 1 @ 63.607769 | `no_entry_quantity_left` | The 2026-03-31 SLV ladder sold 252 shares against a 251-share entry. |
| 146 | 0 @ 63.607769 | `zero_quantity_exit` | Zero-quantity rung of the same ladder. |

**Unmatched by exit reason:** PARTIAL_TAKE_50% 11, HARD_STOP 0, SELL 0,
RSI_EXIT 0, REVERSE_SIGNAL 0, STOP_LOSS 0.

**Exit legs by reason (all 30):** PARTIAL_TAKE_50% 18, HARD_STOP 4, SELL 3,
RSI_EXIT 2, REVERSE_SIGNAL 2, STOP_LOSS 1.

### The matching rule that works

`learning.record_trade()` copies the SELL row's P&L onto the BUY row it
closes, so **an entry and its exit leg carry an IDENTICAL `pnl` value**. That
fingerprint is the strongest available evidence of which entry a leg actually
closed — far stronger than "oldest BUY of the symbol". The matcher uses:

1. **P&L fingerprint** (exact match on the recorded `pnl`, same symbol,
   entry dated at or before the exit) — resolves all 19 matches.
2. **Residual** — a later leg of the same position attaches to the entry still
   holding un-exited quantity (e.g. SLV 251 → 126+63+32+16+8+4+2).
3. **FIFO** — otherwise the oldest still-open entry of that symbol whose
   timestamp is at or before the exit's (never a later entry).

Quantity is honoured throughout, so a partial take leaves a residual open
position.

---

## STEP 2 — `trading_bot/journal_matcher.py`

Pure module, no network, no writes.

- `reconcile(rows) -> (corrected_rows, summary)` — deep-copies its input,
  never mutates it, never writes anything.
- Matches each exit leg to the oldest still-unmatched open BUY of the same
  symbol, honouring quantity.
- Marks that BUY `closed=True` and attaches `exit_reason`, `exit_timestamp`,
  `exit_price`, `exit_qty`, `exit_leg_rows`.
- Realised P&L computed from **actual fill prices**:
  `filled_avg_price` → `fill_price` → `price`, on both sides.
  **`signal_price` is never used** — it is the decision price, and using it
  is what made the journal's P&L drift.
- An exit leg that cannot be matched is flagged
  (`unmatched_exit: true`, `unmatched_reason: ...`) **and closed**, so it can
  never be mistaken for an open position.
- A partially-exited entry stays `closed=False` with the residual exposed as
  `open_qty`.
- Phantom rows (`exit_reason` starts with `CLEANUP`, or a `cleanup_note`) are
  left exactly as they are — they are evidence, not trades.

---

## STEP 3 — `trading_bot/rebuild_journal.py`

- Reads `trade_journal.json` **read-only**; the raw ledger is never touched.
- Writes the corrected ledger to **`trade_journal_matched.json`**.
- Backs up `learned_stats.json` to `learned_stats.json.bak.<timestamp>`
  (gitignored) before overwriting.
- Rebuilds `learned_stats.json` from the corrected ledger. A TRADE is one
  closed BUY entry row; CLEANUP rows and zero-qty adoption markers excluded;
  exit legs are not separate trades (their P&L rides on the entry they closed).
  `optimizations` is preserved from the old file. `symbol_stats` keeps
  `total/wins/losses/pnl` so `evolution.py` and `auto_blacklist` still work.
- Reconciles against the **broker** (read-only Alpaca queries, same
  account-truth method as `pnl_reconciled.py`: FILL activities are the
  execution ledger, and net fill shares per symbol must equal the open
  position). **Places, modifies and cancels nothing.**

---

## STEP 4 — TESTS

`trading_bot/test_journal_matcher.py` — 12 pytest cases, all passing:

1. simple FIFO match (entry closed, exit closed, P&L from fills)
2. `signal_price` is never used for P&L
3. `reconcile()` does not mutate its input
4. partial take (exit qty < BUY qty) leaves a residual open position
5. a second leg closes the position and the P&L sums across both legs
6. exit with no matching BUY → flagged, NOT counted as an open position
7. exit dated before its entry → unmatched
8. the P&L fingerprint attaches the exit to the right entry
9. the live ABBV BUY stays open
10. against the real journal: exactly one open position, no SELL row left open
11. realised P&L vs broker truth, with the residual gap reported
12. `reconcile()` is idempotent (passes 1, 2, 3 give identical output)

Command: `venv/bin/python -m pytest test_journal_matcher.py -q` → **12 passed**.

Regression: `test_journal_buy_fill.py`, `test_late_fill_reconcile.py`,
`test_pnl_reconciled.py`, `test_safety.py`, `test_rebalancing.py`,
`test_reverse_signal.py`, `test_volume_gate.py` → **93 passed, 0 failed,
0 skipped**.
(pytest 9.2.0 was installed into `venv/` for this — it was not present.)

---

## STEP 5 — RISK FIELDS IN `auto_trade.py`

`build_buy_journal_row()` / `record_buy_journal_row()` now put on every new
BUY row:

- **`entry_price`** — the REAL fill price (what Alpaca charged). Same number
  as `price`, but named explicitly so no consumer has to guess whether
  `price` is the decision price or the fill.
- **`stop`** — the stop the bot is ACTUALLY carrying. The exit path
  (`check_exit`) enforces a hard stop at `-STOP_LOSS_PCT` (2%) from the
  position's average price, so the live stop is
  `fill * (1 - STOP_LOSS_PCT)` for a long, `fill * (1 + STOP_LOSS_PCT)` for
  a short. A caller may pass an explicit `stop` to override.

**No order or execution logic was changed.** These are journal-row fields
only. Existing rows keep their old shape.

---

## BEFORE / AFTER NUMBERS

| Metric | Before | After |
|---|---|---|
| Journal rows | 214 | 214 (unchanged) |
| **Open positions (journal)** | **32** | **1** (ABBV +2 @ 288.14) |
| Open positions (broker) | 1 | 1 |
| Journal open == broker open | **NO** | **YES** |
| Trades (learned_stats) | 88 | 79 |
| Wins / Losses | 32 / 47 | 31 / 48 |
| Win rate (wins/(wins+losses)) | 40.5% | 39.2% |
| Realised P&L (learned_stats) | -$6,226.29 | -$6,563.35 |
| `optimizations` | `[]` | `[]` (preserved) |
| Exit legs left looking open | 30 | **0** |

Broker truth at the time (read-only): 1 open position (ABBV +2),
1,879 FILL fills, realised **+$38,599.49** cash basis, balance test **PASS**.

**Residual P&L gap: broker - journal = +$45,162.84.** This is journal
COVERAGE (214 rows vs 1,879 fills), not a reconciliation failure — it is
reported, not hidden. The journal-side realised P&L also drifts
**-$337.05** vs the previously recorded figures because the matcher
recomputes P&L from actual fill prices instead of the stale decision prices.

---

## STEP 6 — RESTART PROOF

Market was CLOSED (Alpaca clock: `is_open: false`, next open
2026-11-23 09:30 ET = 14:30 London Monday).

```
launchctl kickstart -k gui/501/ai.nova.trading-bot     # rc=0
```

| | Value |
|---|---|
| old PID | 2021 (started Fri Nov 20 18:14:38 2026) |
| **new PID** | **73698** |
| **new PID start time** | **Sun Nov 22 11:12:53 2026** |
| auto_trade.py mtime | Sun Nov 22 11:10:33 2026 |
| new start > file mtime | **YES — new code is live** |

Position survival after restart:

- `position_state.json` → `{"ABBV": {"peak_price": 288.405}}` — preserved.
- Alpaca `/v2/positions` → **HTTP 200**, exactly one position:
  **ABBV qty=2 avg_entry_price=288.14** (current 286.20).
- `trade_journal.json` still **214 rows**, last row still the 2026-11-20 ABBV
  BUY — **no duplicate BUY row written** by the restart cycle.
- New cycle log: `Market CLOSED / Sleeping until next market open check`.
- No order was placed, modified or cancelled.

---

## STEP 7 — COMMIT

Committed in `trading_bot/` (its own git repo) — see the commit hash below.
Files committed:

- `journal_matcher.py` (new)
- `rebuild_journal.py` (new)
- `test_journal_matcher.py` (new)
- `JOURNAL_MATCHER_HANDOFF.md` (new)
- `auto_trade.py` (modified — `stop` + `entry_price` on BUY rows)
- `learned_stats.json` (modified — rebuilt from the corrected ledger)
- `trade_journal_matched.json` (new — the corrected ledger)

**Not committed** (unrelated dirty files and runtime artifacts):
`MEMORY.md`, `HEARTBEAT.md`, `DREAMS.md`, `research/`, `memory/*.md`,
`trades.log`, `equity_curve_v6.json`, `auto_blacklist.json`,
`disabled_features.json`, `earnings_sentiment.json`, `evolution.json`,
`position_state.json`, `symbol_position.json`, `time_blocklist.json`,
`v7_journal.json`, `PNL_RECONCILE_HANDOFF.md`, `pnl_*.py`,
`learned_stats.json.bak.*`, `trade_journal.json` (raw ledger, unmodified).

### COMMIT HASHES

Three commits in the `trading_bot/` repo (branch `main`):

| Hash | What |
|---|---|
| `a963cc3c7331942806d30a544d05c158af068dba` | The matcher, the rebuild script, the tests, the `auto_trade.py` risk fields, `learned_stats.json`, `trade_journal_matched.json` |
| `6a2bf2f` | docs: this handoff file (records the commit hash + restart proof) |
| `db25c45` | fix: matcher idempotency + `.env` override (two defects found while verifying the output against itself — see below) |

`a963cc3` contents:

```
 JOURNAL_MATCHER_HANDOFF.md |  305 ++++
 auto_trade.py              |   41 +-
 journal_matcher.py         |  465 +++++
 learned_stats.json         |   90 +-
 rebuild_journal.py         |  341 +++++
 test_journal_matcher.py    |  307 +++++
 trade_journal_matched.json | 4052 ++++++++++++++++++++++++++++
 7 files changed, 5570 insertions(+), 31 deletions(-)
```

`db25c45` contents:

```
 journal_matcher.py      | 43 +++++++++++++++++++++++++++++++++++++++++++++++
 rebuild_journal.py      | 11 ++++++++++-
 test_journal_matcher.py | 28 ++++++++++++++++
 3 files changed, 79 insertions(+), 3 deletions(-)
```

### Two defects found while verifying the output against itself

1. **`reconcile()` was not idempotent.** Re-running it on its own output
   (`trade_journal_matched.json`) re-opened 6 entries instead of 1: the first
   pass overwrites the entry's `pnl` with the recomputed value, so the P&L
   fingerprint stopped matching on the second pass. Fixed — a leg a previous
   pass already matched is re-used via `matched_entry_row` / `matched_qty`, a
   leg already flagged unmatched keeps that verdict, and the fingerprint also
   tests the entry's original `pnl_recorded`. Passes 1, 2 and 3 now produce
   byte-identical output. The committed `trade_journal_matched.json` and
   `learned_stats.json` are unchanged by this fix (verified byte-identical).
2. **A poisoned environment faked a broker outage.** `rebuild_journal._load_env()`
   used `setdefault()`, so an inherited env value beat the real `.env` value.
   `test_safety.py` does `os.environ.setdefault("ALPACA_API_KEY", "test-key")`
   at import time and pytest imports every test module during collection, so
   the broker reconciliation test was silently SKIPPED on a 401 rather than
   really running. The `.env` file now overrides the ambient value, matching
   `pnl_reconciled.py`'s `load_dotenv(..., override=True)` rule. The broker
   IS reachable (HTTP 200 on paper-api) and the reconciliation test now really
   runs and passes.

---

## OPEN QUESTIONS

- The 8 `entry_dated_after_exit` SLV exits belong to a lot bought before the
  journal's first SLV row. Their P&L ($1,395.23 gross across all 11
  unmatched legs) cannot be attributed to an entry from this file. Recovering
  it needs the older journal files (`v7_journal.json`) or the Alpaca fill
  history — out of scope here.
- Should `learning.record_trade()` be changed to close the SELL row it
  writes? That would fix the defect at the source, but it is the shared
  learning module and changing it affects the live bot's write path. Left
  alone deliberately; the matcher corrects its output downstream.
- Should `bot_status_digest.derive_open_positions()` and `auto_optimizer.py`
  read `trade_journal_matched.json` instead of the raw journal? Not done —
  it changes what the live digest and optimiser read.
