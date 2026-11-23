#!/usr/bin/env python3
"""
test_journal_live_agreement.py — the journal must agree with the broker LIVE.

Defect (2026-11-22, follow-up): the entry/exit matcher fix produced a
correct ledger, but only as a STATIC snapshot
(trade_journal_matched.json). No live code read it and nothing regenerated
it, so the agreement was:

  * not LIVE — bot_status_digest.derive_open_positions() and
    auto_optimizer.load_journal() both read the RAW trade_journal.json;
  * not SELF-MAINTAINING — after the next trade the raw ledger
    re-accumulates phantom open legs and the snapshot goes stale.

On the raw journal derive_open_positions() returned an EMPTY book while the
broker held ABBV +2.

These tests cover the LIVE wiring:
  1. the digest's book equals the broker's book (read-only Alpaca);
  2. the optimiser's DECISIONS are unchanged by the reconciled view
     (same changes list, same blacklist) — a regression guard so the
     switch can never silently alter trading behaviour;
  3. DURABILITY — a FUTURE trade, written exactly the way
     learning.record_trade() writes it, still reconciles to ZERO open
     positions for that symbol. The fix must hold for the next trade, not
     just for today's file;
  4. reconcile() does not mutate the caller's rows (the digest and the
     optimiser now call it on live-loaded rows);
  5. the consumers fall back to raw rows if the matcher fails — a matcher
     bug must never take the digest or the optimiser down.

No order is ever placed; Alpaca is only ever read.

2026-11-23: the broker's book is read LIVE (read-only GETs, see
live_book_truth.py) instead of from the snapshot recorded on 2026-11-22
(`BROKER_OPEN_POSITIONS = {"ABBV": 2.0}`). ABBV was sold on 2026-11-23, so
that recorded snapshot had become a false expectation. The tests below now
compare against whatever the broker actually holds, and skip cleanly when
the broker is unreachable.

Run with:
    python3 -m pytest test_journal_live_agreement.py -v
"""
import copy
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import auto_optimizer as ao          # noqa: E402
import bot_status_digest as digest   # noqa: E402
import journal_matcher as jm         # noqa: E402
import live_book_truth as lbt        # noqa: E402

JOURNAL = HERE / "trade_journal.json"

# The broker's book is NEVER a recorded snapshot here: it is read live,
# read-only, by live_book_truth.snapshot(). See the module docstring.


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _journal_rows():
    if not JOURNAL.exists():
        pytest.skip("trade_journal.json not present")
    return json.loads(JOURNAL.read_text())


def _write_learning_trade(rows, symbol, qty, entry_price, exit_price, pnl,
                          ts_entry, ts_exit, sell_qty=None):
    """Append a trade exactly the way learning.record_trade() writes it.

    learning.record_trade() appends the row with closed=False, and for a
    SELL it then finds the OLDEST OPEN BUY of that symbol and sets
    closed=True + pnl on it. The exit leg itself is left with closed=False
    and entry_price=None — that is the defect this whole workstream is
    about, faithfully reproduced here so the fix is tested against the real
    write shape rather than a convenient one.

    `sell_qty` differs from `qty` for a partial take: auto_trade.py records
    the SELL with the CLOSED quantity (half the position), not the position
    size. The BUY row is still closed by record_trade with the leg's P&L.
    """
    sell_qty = qty if sell_qty is None else sell_qty
    buy = {
        "timestamp": ts_entry, "type": "BUY", "symbol": symbol, "qty": qty,
        "price": entry_price, "signal": "BUY", "confidence": 50,
        "reasons": ["Test"], "pnl": 0, "closed": False,
    }
    sell = {
        "timestamp": ts_exit, "type": "SELL", "symbol": symbol,
        "qty": sell_qty,
        "price": exit_price, "signal": "HARD_STOP", "confidence": 50,
        "reasons": ["HARD_STOP"], "pnl": pnl, "closed": False,
    }
    rows.append(buy)
    rows.append(sell)
    # record_trade() then closes the oldest open BUY of that symbol.
    for row in rows:
        if (row.get("symbol") == symbol and row.get("type") == "BUY"
                and not row.get("closed")):
            row["closed"] = True
            row["pnl"] = pnl if pnl else 0
            break
    return buy, sell


# --------------------------------------------------------------------------
# 1. the digest agrees with the broker
# --------------------------------------------------------------------------
def test_digest_book_equals_broker_book():
    """The digest's journal-derived book must equal the broker's book.

    The broker's book is read LIVE (read-only GETs). It may be one
    position, none, or five: the digest has to agree with whatever the
    broker holds, today and after the next trade.
    """
    rows = _journal_rows()
    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")

    live = digest.derive_open_positions()
    broker = {s: float(q) for s, q in snap["open_positions"].items()}

    assert set(live) == set(broker)
    for sym, qty in broker.items():
        assert live[sym]["qty"] == pytest.approx(qty)
        assert live[sym]["avg_price"] > 0
        assert live[sym]["opened_at"]

    # The digest's book is derived from the JOURNAL, so it must also equal
    # the journal's own reconciled book -- otherwise an empty digest book
    # would pass silently on a flat account.
    _out, summary = jm.reconcile(rows)
    journal_book = {p["symbol"]: float(p["qty"])
                    for p in summary["open_positions"]}
    assert {s: float(v["qty"]) for s, v in live.items()} == journal_book


def test_digest_book_matches_live_alpaca_positions():
    """Same check against a read-only Alpaca /v2/positions call."""
    rows = _journal_rows()
    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")

    live = digest.derive_open_positions()
    broker = {s: float(q) for s, q in snap["open_positions"].items()}
    assert set(live) == set(broker)
    for sym, qty in broker.items():
        assert live[sym]["qty"] == pytest.approx(qty)


def test_consumers_do_not_depend_on_the_static_snapshot():
    """Correctness must not come from trade_journal_matched.json.

    The snapshot is an audit artifact. If the digest or the optimiser
    silently started reading it, the agreement would freeze at today's file
    and go stale after the next trade.

    Proved BEHAVIOURALLY: move the snapshot away and check both consumers
    still work and still agree with the broker.
    """
    rows = _journal_rows()
    snapshot = HERE / "trade_journal_matched.json"
    if not snapshot.exists():
        pytest.skip("trade_journal_matched.json not present")

    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")
    broker = {s: float(q) for s, q in snap["open_positions"].items()}

    hidden = snapshot.with_suffix(".json.hidden-for-test")
    os.rename(snapshot, hidden)
    try:
        live = digest.derive_open_positions()
        assert set(live) == set(broker), (
            f"digest book {sorted(live)} != broker book {sorted(broker)} "
            "without the static snapshot")
        for sym, qty in broker.items():
            assert live[sym]["qty"] == pytest.approx(qty)

        journal = ao.load_journal()
        assert isinstance(journal, list) and journal
        open_exits = [r for r in journal
                      if isinstance(r, dict) and r.get("type") == "SELL"
                      and not r.get("closed")]
        assert open_exits == []
    finally:
        os.rename(hidden, snapshot)


# --------------------------------------------------------------------------
# 2. the optimiser's DECISIONS are unchanged
# --------------------------------------------------------------------------
def test_optimizer_decisions_are_unchanged_by_the_reconciled_view():
    """REGRESSION GUARD: the reconciled view must not change any decision.

    The optimiser's input changed (raw journal -> reconciled view). Its
    DECISIONS must not: same auto-adjustment changes, same blacklist. This
    is the guard that keeps the wiring from silently altering trading
    behaviour.
    """
    rows = _journal_rows()
    reconciled, _summary = jm.reconcile(rows)
    cfg = ao.load_current_config()

    def decisions(data):
        recent = ao.get_recent_trades(data, ao.LOOKBACK_DAYS)
        sig = ao.analyze_signal_stats(recent)
        sym = ao.analyze_symbol_stats(recent)
        changes, blacklist = ao.apply_auto_adjustments(sig, sym, cfg)
        return changes, sorted(blacklist), recent

    raw_changes, raw_blacklist, raw_recent = decisions(rows)
    rec_changes, rec_blacklist, rec_recent = decisions(reconciled)

    assert raw_changes == rec_changes, (
        f"auto-adjustments changed: {raw_changes} -> {rec_changes}")
    assert raw_blacklist == rec_blacklist, (
        f"blacklist changed: {raw_blacklist} -> {rec_blacklist}")
    # The measured baseline: no auto-adjustments, a 14-symbol blacklist.
    assert raw_changes == []
    assert rec_changes == []
    assert len(raw_blacklist) == 14
    assert len(rec_blacklist) == 14
    # The same set of trades is analysed either way.
    assert len(raw_recent) == len(rec_recent)


def test_optimizer_load_journal_returns_a_reconciled_view():
    _journal_rows()
    loaded = ao.load_journal()
    assert isinstance(loaded, list) and loaded
    # Every exit leg in the loaded view is closed: no phantom exit legs
    # for the optimiser's 14-day window to count as trades.
    open_exits = [r for r in loaded
                  if isinstance(r, dict) and r.get("type") == "SELL"
                  and not r.get("closed")]
    assert open_exits == [], f"phantom exit legs still open: {open_exits}"


# --------------------------------------------------------------------------
# 3. DURABILITY — the fix must hold for the NEXT trade
# --------------------------------------------------------------------------
def test_future_trade_reconciles_to_zero_open_positions():
    """A trade written the way learning.record_trade() writes it.

    The BUY row is closed by record_trade and the SELL exit leg is left
    with closed=False and entry_price=None. The reconciled view must show
    ZERO open positions for that symbol.
    """
    rows = _journal_rows()
    # The book that is open BEFORE the future trade (live, not a snapshot).
    _before, before_summary = jm.reconcile(rows)
    before_book = {p["symbol"]: float(p["qty"])
                   for p in before_summary["open_positions"]}

    symbol = "ZZTEST"
    _write_learning_trade(rows, symbol, qty=10, entry_price=100.0,
                          exit_price=110.0, pnl=100.0,
                          ts_entry="2026-11-23T15:00:00",
                          ts_exit="2026-11-23T16:00:00")

    out, summary = jm.reconcile(rows)

    assert not any(p["symbol"] == symbol for p in summary["open_positions"])
    # The book that was open before the new trade is untouched by it.
    after_book = {p["symbol"]: float(p["qty"])
                  for p in summary["open_positions"]}
    assert after_book == before_book
    assert summary["open_position_count"] == len(before_book)

    # The exit leg itself is closed and attributed to its entry.
    sell = next(r for r in out
                if r.get("symbol") == symbol and r.get("type") == "SELL")
    assert sell["closed"] is True
    assert sell["unmatched_exit"] is False
    assert sell["matched_qty"] == pytest.approx(10.0)
    assert sell["exit_pnl"] == pytest.approx(100.0)

    # The entry is closed with the recomputed fill-price P&L.
    buy = next(r for r in out
               if r.get("symbol") == symbol and r.get("type") == "BUY")
    assert buy["closed"] is True
    assert buy["open_qty"] == pytest.approx(0.0)
    assert buy["pnl"] == pytest.approx(100.0)


def test_future_partial_take_leaves_only_the_residual_open():
    """A future partial take must leave exactly the residual quantity.

    The partial take is written the way auto_trade.py REALLY writes it:

      * auto_trade.py:2464-2466 -- `close_qty = abs_qty` normally, but
        `close_qty = max(1, abs_qty // 2)` when the exit reason is
        PARTIAL_TAKE (a 50% take);
      * auto_trade.py:2478 -- `rec_qty = close_qty`;
      * auto_trade.py:2518 -- `record_trade("SELL", symbol, rec_qty, ...)`.

    So a 50% take of a 10-share position records a SELL leg with **qty=5**,
    and its P&L is (110.0 - 100.0) * 5 = 50.0 -- exactly the pnl used here.
    The earlier version of this test did NOT pass `sell_qty`, so it wrote a
    SELL leg with qty=10 (a FULL exit) and then asserted a residual of 5.0.
    Residual 0 is the correct answer for a full exit: the matcher was right
    and the test's expectation was wrong.
    """
    rows = _journal_rows()
    symbol = "ZZTEST2"
    _write_learning_trade(rows, symbol, qty=10, entry_price=100.0,
                          exit_price=110.0, pnl=50.0,
                          ts_entry="2026-11-23T15:00:00",
                          ts_exit="2026-11-23T16:00:00",
                          sell_qty=5)

    out, summary = jm.reconcile(rows)

    residuals = [p for p in summary["open_positions"] if p["symbol"] == symbol]
    assert len(residuals) == 1
    assert residuals[0]["qty"] == pytest.approx(5.0)

    # The exit leg closed exactly half; the entry still holds the other half.
    sell = next(r for r in out
                if r.get("symbol") == symbol and r.get("type") == "SELL")
    assert sell["closed"] is True
    assert sell["matched_qty"] == pytest.approx(5.0)
    buy = next(r for r in out
               if r.get("symbol") == symbol and r.get("type") == "BUY")
    assert buy["closed"] is False
    assert buy["open_qty"] == pytest.approx(5.0)


def test_digest_book_stays_right_after_a_future_trade():
    """The digest must agree with the broker AFTER a future trade too."""
    rows = _journal_rows()
    # The book that is open BEFORE the future trade.
    _before, before_summary = jm.reconcile(rows)
    before_book = {p["symbol"]: float(p["qty"])
                   for p in before_summary["open_positions"]}

    symbol = "ZZTEST3"
    _write_learning_trade(rows, symbol, qty=10, entry_price=100.0,
                          exit_price=110.0, pnl=100.0,
                          ts_entry="2026-11-23T15:00:00",
                          ts_exit="2026-11-23T16:00:00")

    out, summary = jm.reconcile(rows)
    assert not any(p["symbol"] == symbol for p in summary["open_positions"])
    # The position that was open before the new trade is untouched by it.
    after_book = {p["symbol"]: float(p["qty"])
                  for p in summary["open_positions"]}
    assert after_book == before_book
    assert summary["open_position_count"] == len(before_book)

    # ...and that book is the BROKER's book (read live, read-only).
    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")
    broker = {s: float(q) for s, q in snap["open_positions"].items()}
    assert before_book == broker


# --------------------------------------------------------------------------
# 4. reconcile() must not mutate the caller's rows
# --------------------------------------------------------------------------
def test_reconcile_does_not_mutate_the_callers_rows():
    """The digest and optimiser call reconcile() on live-loaded rows.

    reconcile() must not write back into the caller's list or its dicts —
    they are the caller's data, and mutating them would corrupt whatever
    the caller does with them next.
    """
    rows = _journal_rows()
    before = copy.deepcopy(rows)
    list_before = list(rows)

    out, _summary = jm.reconcile(rows)

    assert rows == before, "reconcile() mutated the caller's rows"
    assert len(rows) == len(list_before)
    # The caller's dict objects must be untouched, not merely equal.
    for original, current in zip(list_before, rows):
        assert original is current
    # The returned rows are new objects.
    assert out is not rows
    assert all(a is not b for a, b in zip(out, rows))


# --------------------------------------------------------------------------
# 5. the consumers fall back to raw rows if the matcher fails
# --------------------------------------------------------------------------
def test_digest_falls_back_to_raw_rows_when_the_matcher_fails(monkeypatch):
    """A matcher bug must never take the digest down."""
    _journal_rows()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("matcher exploded")

    monkeypatch.setattr(jm, "reconcile", _boom)
    monkeypatch.setitem(sys.modules, "journal_matcher", jm)

    positions = digest.derive_open_positions()
    assert isinstance(positions, dict)


def test_optimizer_falls_back_to_raw_rows_when_the_matcher_fails(monkeypatch):
    """A matcher bug must never stop the optimiser from running."""
    _journal_rows()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("matcher exploded")

    monkeypatch.setattr(jm, "reconcile", _boom)
    monkeypatch.setitem(sys.modules, "journal_matcher", jm)

    journal = ao.load_journal()
    assert isinstance(journal, list) and journal


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
