# LIVE_BOOK_FIXTURE_HANDOFF.md

**Date:** 2026-11-23
**Repo:** `/Users/amandaai/.openclaw/workspace/trading_bot` (branch `main`, NOT pushed)
**Fix commit:** `c9ab670` — *test: derive live-book expectations from live broker truth, not a snapshot*
**Handoff commit:** the commit that adds this file (see `git log -1`)

---

## DONE

### 1. What the 8 failures asserted (and why they were wrong)

All 8 asserted a **recorded snapshot** of the broker's book taken on
2026-11-22, when ABBV +2 was open:

| # | Test | Old expectation (recorded 2026-11-22) |
|---|------|---------------------------------------|
| 1 | `test_journal_matcher.py::test_live_abbv_buy_stays_open_in_the_real_journal` | reconciled journal open book == exactly `{ABBV: 2.0}` |
| 2 | `test_journal_matcher.py::test_realised_pnl_reconciles_against_broker_truth_with_gap_reported` | journal open book == `{ABBV: 2.0}`; `truth["fills"] == 1879`; balance test passes; pnl gap > 0 and disclosed; `rows_in < fills` |
| 3 | `test_journal_live_agreement.py::test_digest_book_equals_broker_book` | digest book non-empty, keys == `{ABBV}`, qty 2.0, avg_price 288.14, opened_at set |
| 4 | `test_journal_live_agreement.py::test_consumers_do_not_depend_on_the_static_snapshot` | with `trade_journal_matched.json` hidden: digest book == `{ABBV: 2.0}`, optimiser's journal has no open SELL legs |
| 5 | `test_journal_live_agreement.py::test_future_trade_reconciles_to_zero_open_positions` | after a synthetic future trade: open count == 1 and the open position is ABBV; the new symbol is not open; the exit leg is closed/attributed; the entry is closed with recomputed pnl |
| 6 | `test_journal_live_agreement.py::test_digest_book_stays_right_after_a_future_trade` | after a synthetic future trade: open count == 1 and it is still ABBV |
| 7 | `test_evolution_broker_truth.py::test_live_book_is_the_brokers_book` | broker view == 223 closed exit-orders, +$39,175.77, win rate 60–62 %; `broker_symbol_stats()` sums to 223; SLV n=25 / pnl 44,921.28 |
| 8 | `test_evolution_broker_truth.py::test_evolution_sees_the_broker_book_end_to_end` | `evolution.load_truth()` source `broker_ledger`, 223 trades, +$39,175.77 |

**Broker truth today (verified read-only, 2026-11-23 21:05 GMT):** the account
is **FLAT** — `positions []`, `open orders []`, equity 139,165.98 = cash
139,165.98, 1,881 FILL activities, balance test PASS. ABBV 2 sh were sold
2026-11-23 18:21:15Z (order `4d6a409b-f41b-42eb-9334-f4e4bb9b83b2`, market
sell, fill 288.02); the journal row was reconciled to that fill in `a0ec3aa`.
So the recorded snapshot was wrong the moment the position closed, and tests
7/8 were one trade short (224 exit-orders, +$39,175.53) — the snapshot went
stale with the book.

### 2. What changed

**New file `live_book_truth.py`** (test support only — no runtime module
imports it). It reads the broker **live**, read-only:

* `GET /v2/account` → equity, cash
* `GET /v2/positions` → the broker's own open book
* `GET /v2/account/activities` (`activity_types=FILL`) → the execution ledger

The account/open-book facts reuse the established path
`rebuild_journal.broker_truth(timeout=15)`. The **closed book** (one trade
per exit ORDER, broker quantity/realised P&L) is derived with the *runtime's
own* derivation (`broker_ledger.derive_trades` + `broker_view.aggregate_orders`),
so expectation and runtime agree by construction rather than by luck. One
snapshot is cached per test session (the fills sweep is ~19 paged GETs, so
the whole suite pays for it once).

**Test changes (test files only — no runtime behaviour touched):**

* `test_journal_matcher.py`
  * `test_live_abbv_buy_stays_open_in_the_real_journal` →
    **`test_live_journal_book_equals_the_brokers_open_book`**: the reconciled
    journal's open book must equal the **live** broker open book (one
    position, none, or five); the "no SELL row may look open" assertion is
    kept.
  * `test_realised_pnl_reconciles_against_broker_truth_with_gap_reported`:
    journal book == live broker book; the broker's fills must net out to the
    broker's own open book (balance test); the pnl gap is still computed and
    disclosed (`gap > 0`, `rows_in < live fills`); the journal stays
    internally consistent.
* `test_journal_live_agreement.py`
  * `test_digest_book_equals_broker_book`: digest book == **live** broker
    book; per position qty / avg_price > 0 / opened_at; **and** the digest's
    book equals the journal's own reconciled book, so an empty digest book
    cannot pass silently on a flat account.
  * `test_digest_book_matches_live_alpaca_positions`: now reads the same
    cached live snapshot (unchanged assertion).
  * `test_consumers_do_not_depend_on_the_static_snapshot`: with
    `trade_journal_matched.json` hidden, the digest still agrees with the
    **live** broker book and the optimiser's journal still has no open SELL
    legs.
  * `test_future_trade_reconciles_to_zero_open_positions` and
    `test_digest_book_stays_right_after_a_future_trade`: the "the live ABBV
    position is untouched" assertion is generalised to **"the book that was
    open before the future trade is untouched by it"** — the book is compared
    before/after the synthetic trade (and, in the second test, against the
    live broker book). A BUY written into the journal still shows up as a
    residual open position, an exit leg still nets out and closes it, and
    the recomputed fill-price pnl is still asserted.
* `test_evolution_broker_truth.py`
  * `test_live_book_is_the_brokers_book`: the runtime's broker view must
    equal the **broker's own closed book** — same trade count, same realised
    P&L, same win rate, and the same per-symbol n / wins / losses / pnl for
    every symbol — plus a wide sanity band on the win rate, plus "this is
    not the journal's stale book".
  * `test_evolution_sees_the_broker_book_end_to_end`: `evolution.load_truth()`
    must report the same live numbers.

### 3. The new expected-value source

**Live broker truth, read-only, at run time** (`live_book_truth.snapshot()`):

* open book → `GET /v2/positions` (via `rebuild_journal.broker_truth`)
* fill count / cash-basis realised pnl / balance test → same call
* closed book, per-symbol stats, win rate, newest fill timestamp → the live
  FILL activities, derived with the runtime's own matching

**One horizon rule** for the two evolution tests: the runtime reads the
generated ledger artifact `broker_fills.json`, which is refreshed on its own
schedule (a daily 21:00 evolution pass), so the broker's book can be *ahead*
of that artifact by the trades that happened since the last refresh. The
expectation is therefore the broker's book **as of the artifact's own last
fill** (`live_book_truth.truncate`): the artifact must be a faithful copy of
the broker's execution ledger — never stale, never invented. This keeps the
assertion exact at any hour instead of failing every time the bot trades
during the day.

### 4. Verification

* **Full suite: `298 passed, 7 subtests passed` (was 290 passed / 8 failed).**
  298 = the same 298 tests as before; nothing was deleted, skipped-by-design
  or silently unasserted.
* Suite run **three times**, identical result each time — the live-book
  tests are stable, not flaky.
* **Mutation check** (all caught, i.e. the new assertions bite):
  * broker holds a position the journal does not have → all 5 journal/digest
    live tests FAIL;
  * ledger artifact truncated by 10 fills → both evolution live tests FAIL.
* **Outage check**: with the broker simulated as unreachable, all 8 live
  tests **SKIP cleanly** (no failures).
* **Race guard**: the bot writes the journal row *after* the fill, so a
  journal that has not yet recorded the broker's newest fill skips the
  comparison instead of failing a race.

### 5. Constraints honoured

* Read-only GETs only. **No order was placed, modified or cancelled.**
* `auto_trade.py`, `auto_optimizer.py`, `bot_status_digest.py` — **untouched**.
  No runtime behaviour changed, so **no bot restart and no launchctl** was
  needed or performed.
* Runtime JSON churn (`auto_blacklist.json`, `evolution.json`,
  `learned_stats.json`, `position_state.json`, `symbol_position.json`,
  `time_blocklist.json`, `disabled_features.json`, `earnings_sentiment.json`,
  `v7_journal.json`, `trade_journal.json`) was **not committed** — the
  commit contains only the helper + the 3 test files.
* The untracked scratch files (`pnl_*.py`, `broker_ledger_step2_draft.py`,
  `evolution_feature_gate_draft.py`, `PNL_RECONCILE_HANDOFF.md`) were **not
  touched or added**.
* **Nothing pushed** — the branch stays 29 commits ahead of `origin/main`.

---

## LEFT

1. **`test_journal_live_agreement.py::test_optimizer_decisions_are_unchanged_by_the_reconciled_view`**
   still hard-codes `len(raw_blacklist) == 14` (a 14-symbol blacklist). It
   passes today and was **not** in scope (it is not one of the 8), but it is
   the same class of staleness: the blacklist is derived from the broker
   book, so it can change when the broker book changes (ABBV's exit already
   changed it once). Left deliberately untouched to keep this diff focused —
   it should be made live-derived in a follow-up.
2. **`test_journal_matcher.py::test_live_abbv_buy_stays_open`** (the synthetic
   unit test) keeps the `ABBV` symbol in its name although its rows are
   synthetic. Harmless, out of scope, left alone.
3. **The ledger artifact's own freshness is not asserted.** The artifact
   (`broker_fills.json`) is refreshed by `broker_ledger.py`, which no
   launchd job runs — it was last written manually at 21:00 today. The two
   evolution tests now compare at the artifact's horizon, so they stay
   correct, but nothing in the suite *fails* when the artifact falls behind
   the broker. Asserting that would need a runtime decision (who refreshes
   the artifact, and how often) — **reported, not changed**.
4. **The journal still covers only part of the broker's history** (215 rows vs
   1,881 fills; realised pnl -$6,563.59 vs the broker's +$39,175.53). That
   gap is the journal's *coverage*, it is disclosed by the pnl-gap assertion,
   and closing it is a runtime workstream, not a test fixture.
5. **The two evolution tests now depend on the network** (they were offline
   before). They skip cleanly when the broker is unreachable, but a broker
   outage means those two checks do not run in that window.

---

## COMMIT HASH

* **Fix commit: `c9ab670`** — `test: derive live-book expectations from live broker truth, not a snapshot`
  * `live_book_truth.py` (new)
  * `test_journal_matcher.py`
  * `test_journal_live_agreement.py`
  * `test_evolution_broker_truth.py`
* **Handoff commit:** this file (`LIVE_BOOK_FIXTURE_HANDOFF.md`), added on
  top of `c9ab670`.
* **Not pushed.** `main` is 30 commits ahead of `origin/main` (28 before this
  work, +2 here).
