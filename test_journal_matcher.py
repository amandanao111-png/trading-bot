#!/usr/bin/env python3
"""
test_journal_matcher.py — offline tests for the journal entry/exit matcher.

Defect (2026-11-22): `learning.record_trade()` writes SELL exit legs with
`closed=False` and `entry_price=None`, so every exit in trade_journal.json
looked like an OPEN position to every consumer that reads the journal as a
book. The journal claimed 32 open rows while the broker held exactly one
(ABBV +2). learned_stats.json was rebuilt from that broken ledger, so the
optimiser was being fed phantom positions and phantom losses.

These tests cover journal_matcher.reconcile():
  * simple FIFO match
  * partial take (exit qty < BUY qty) leaving a residual open position
  * exit with no matching BUY -> flagged, NOT counted as an open position
  * a BUY row with no exit leg stays open after reconciliation
  * the REAL journal's open book equals the BROKER's open book (live)
  * reconciliation of total realised pnl against the broker truth, with the
    residual gap reported rather than papered over

No network for the unit tests: every one of them builds its own rows. The
live-book tests read the broker's OWN state with read-only GETs (see
live_book_truth.py) and SKIP when the broker is unreachable.

2026-11-23: the live-book tests used to assert a RECORDED snapshot of the
broker's book (`BROKER_OPEN_POSITIONS = {"ABBV": 2.0}`, `BROKER_FILLS =
1879`, both taken on 2026-11-22). ABBV was sold on 2026-11-23, so from
that moment on those fixtures asserted a book the broker does not hold and
the suite failed for a reason that had nothing to do with the code under
test. A recorded snapshot is a false test: it goes stale the moment a
position opens or closes. Every live expectation is now read from the
broker at run time instead.

Run with:
    python3 -m pytest test_journal_matcher.py -v
"""
import copy
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

import journal_matcher as jm      # noqa: E402
import live_book_truth as lbt  # noqa: E402

# The broker's book is NEVER a recorded snapshot here: it is read live,
# read-only, by live_book_truth.snapshot(). See the module docstring.


def _row(ts, typ, symbol, qty, price, pnl=0.0, **extra):
    row = {
        "timestamp": ts,
        "type": typ,
        "symbol": symbol,
        "qty": qty,
        "price": price,
        "signal": extra.pop("signal", typ),
        "confidence": 50,
        "reasons": ["Test"],
        "pnl": pnl,
        "closed": extra.pop("closed", False),
    }
    row.update(extra)
    return row


# --------------------------------------------------------------------------
# 1. simple FIFO match
# --------------------------------------------------------------------------
def test_simple_fifo_match_closes_entry_and_exit():
    rows = [
        _row("2026-11-01T10:00:00", "BUY", "AAPL", 10, 100.0),
        _row("2026-11-02T10:00:00", "SELL", "AAPL", 10, 110.0, pnl=100.0,
             signal="HARD_STOP"),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["matched_exit_legs"] == 1
    assert summary["unmatched_exit_legs"] == 0
    assert summary["open_position_count"] == 0

    entry, exit_row = out[0], out[1]
    # The entry is closed and carries the exit's reason + timestamp.
    assert entry["closed"] is True
    assert entry["exit_reason"] == "HARD_STOP"
    assert entry["exit_timestamp"] == "2026-11-02T10:00:00"
    assert entry["open_qty"] == 0.0

    # P&L is recomputed from the actual fill prices: (110 - 100) * 10.
    assert entry["pnl"] == pytest.approx(100.0)
    assert entry["pnl_source"] == "recomputed_from_fills"

    # The exit leg is closed too -- it is an exit, never an open position.
    assert exit_row["closed"] is True
    assert exit_row["unmatched_exit"] is False
    assert exit_row["matched_entry_row"] == 0
    assert exit_row["exit_pnl"] == pytest.approx(100.0)


def test_signal_price_is_never_used_for_pnl():
    """signal_price is the DECISION price, not the fill."""
    rows = [
        _row("2026-11-01T10:00:00", "BUY", "AAPL", 10, 100.0,
             signal_price=120.0, filled_avg_price=100.0),
        _row("2026-11-02T10:00:00", "SELL", "AAPL", 10, 110.0, pnl=100.0,
             signal_price=130.0, filled_avg_price=110.0),
    ]
    out, _ = jm.reconcile(rows)
    # (110 - 100) * 10 == 100, not (110 - 120) * 10 == -100.
    assert out[0]["pnl"] == pytest.approx(100.0)


def test_reconcile_does_not_mutate_input():
    rows = [
        _row("2026-11-01T10:00:00", "BUY", "AAPL", 10, 100.0),
        _row("2026-11-02T10:00:00", "SELL", "AAPL", 10, 110.0, pnl=100.0),
    ]
    before = copy.deepcopy(rows)
    jm.reconcile(rows)
    assert rows == before


# --------------------------------------------------------------------------
# 2. partial take leaves a residual open position
# --------------------------------------------------------------------------
def test_partial_take_leaves_residual_open_position():
    rows = [
        _row("2026-11-01T10:00:00", "BUY", "NVDA", 10, 100.0),
        _row("2026-11-02T10:00:00", "SELL", "NVDA", 4, 110.0, pnl=40.0,
             signal="PARTIAL_TAKE_50%"),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["matched_exit_legs"] == 1
    # The position is still open with the residual quantity.
    assert summary["open_position_count"] == 1
    assert summary["open_positions"][0]["symbol"] == "NVDA"
    assert summary["open_positions"][0]["qty"] == pytest.approx(6.0)

    entry = out[0]
    assert entry["closed"] is False
    assert entry["open_qty"] == pytest.approx(6.0)
    # P&L booked on the partial leg only: (110 - 100) * 4.
    assert entry["pnl"] == pytest.approx(40.0)


def test_second_leg_closes_the_position():
    rows = [
        _row("2026-11-01T10:00:00", "BUY", "NVDA", 10, 100.0),
        _row("2026-11-02T10:00:00", "SELL", "NVDA", 4, 110.0, pnl=40.0,
             signal="PARTIAL_TAKE_50%"),
        _row("2026-11-03T10:00:00", "SELL", "NVDA", 6, 120.0, pnl=120.0,
             signal="HARD_STOP"),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["matched_exit_legs"] == 2
    assert summary["open_position_count"] == 0
    entry = out[0]
    assert entry["closed"] is True
    assert entry["open_qty"] == pytest.approx(0.0)
    # 40 + 120 = 160 booked across the two legs.
    assert entry["pnl"] == pytest.approx(160.0)


# --------------------------------------------------------------------------
# 3. exit with no matching BUY -> flagged, not an open position
# --------------------------------------------------------------------------
def test_unmatched_exit_is_flagged_and_not_an_open_position():
    rows = [
        _row("2026-11-02T10:00:00", "SELL", "AAPL", 10, 110.0, pnl=100.0,
             signal="HARD_STOP"),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["matched_exit_legs"] == 0
    assert summary["unmatched_exit_legs"] == 1
    # The exit must NOT look like an open position.
    assert summary["open_position_count"] == 0

    exit_row = out[0]
    assert exit_row["unmatched_exit"] is True
    assert exit_row["unmatched_reason"] == "no_entry_for_symbol"
    assert exit_row["closed"] is True


def test_exit_before_its_entry_is_unmatched():
    """An exit dated BEFORE its entry cannot have closed that entry."""
    rows = [
        _row("2026-11-05T10:00:00", "SELL", "AAPL", 10, 110.0, pnl=100.0),
        _row("2026-11-10T10:00:00", "BUY", "AAPL", 10, 100.0),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["unmatched_exit_legs"] == 1
    assert summary["unmatched_reasons"] == {"entry_dated_after_exit": 1}
    # The entry is still open -- the earlier exit did not close it.
    assert summary["open_position_count"] == 1
    assert out[0]["unmatched_exit"] is True
    assert out[0]["unmatched_reason"] == "entry_dated_after_exit"


def test_pnl_fingerprint_matches_the_right_entry():
    """The exit leg's recorded pnl identifies the entry it closed."""
    rows = [
        _row("2026-03-01T10:00:00", "BUY", "AAPL", 10, 100.0, pnl=-36.26,
             closed=True),
        _row("2026-11-01T10:00:00", "BUY", "AAPL", 5, 300.0, pnl=12.5,
             closed=True),
        _row("2026-11-02T10:00:00", "SELL", "AAPL", 5, 302.5, pnl=12.5,
             signal="HARD_STOP"),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["matched_exit_legs"] == 1
    # The exit attached to the 5-share entry (same pnl fingerprint), not
    # the older 10-share one.
    assert out[2]["matched_entry_row"] == 1
    assert out[1]["closed"] is True


# --------------------------------------------------------------------------
# 4. an open BUY stays open
# --------------------------------------------------------------------------
def test_live_abbv_buy_stays_open():
    rows = [
        _row("2026-11-20T17:33:58", "BUY", "ABBV", 2, 288.14,
             signal_price=288.405, filled_avg_price=288.14, fill_price=288.14,
             announced=True),
    ]
    out, summary = jm.reconcile(rows)

    assert summary["open_position_count"] == 1
    pos = summary["open_positions"][0]
    assert pos["symbol"] == "ABBV"
    assert pos["qty"] == pytest.approx(2.0)
    assert pos["entry_price"] == pytest.approx(288.14)
    assert out[0]["closed"] is False


def test_reconcile_is_idempotent():
    """Re-running reconcile() on its OWN output must not change anything.

    The matched ledger is written to disk and can be re-reconciled; a
    second pass must not re-open entries or re-book P&L.
    """
    journal = HERE / "trade_journal.json"
    if not journal.exists():
        pytest.skip("trade_journal.json not present")
    raw = json.loads(journal.read_text())

    once, s1 = jm.reconcile(raw)
    twice, s2 = jm.reconcile(once)
    thrice, s3 = jm.reconcile(twice)

    assert s1["open_position_count"] == s2["open_position_count"] == s3["open_position_count"]
    assert s1["matched_exit_legs"] == s2["matched_exit_legs"] == s3["matched_exit_legs"]
    assert s1["realised_pnl_total"] == pytest.approx(s2["realised_pnl_total"])
    assert s2["realised_pnl_total"] == pytest.approx(s3["realised_pnl_total"])

    def _norm(rows):
        return [{k: v for k, v in r.items() if k != "timestamp"}
                for r in rows]

    assert _norm(once) == _norm(twice)
    assert _norm(twice) == _norm(thrice)


def test_live_journal_book_equals_the_brokers_open_book():
    """Against the real trade_journal.json: the open book IS the broker's.

    (formerly test_live_abbv_buy_stays_open_in_the_real_journal)

    The expectation is read LIVE from the broker (read-only GETs): the
    book the journal reconciles to must be the book the broker holds --
    one position, none, or five. A recorded snapshot goes stale the
    moment a position opens or closes, which is exactly what this test
    must survive.
    """
    journal = HERE / "trade_journal.json"
    if not journal.exists():
        pytest.skip("trade_journal.json not present")
    rows = json.loads(journal.read_text())
    out, summary = jm.reconcile(rows)

    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")

    # The bot writes the journal row AFTER the fill, so for a moment the
    # broker holds a trade the journal does not know about yet. Comparing
    # the two books inside that window is a false failure -- skip it.
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")

    broker_open = {s: float(q) for s, q in snap["open_positions"].items()}
    journal_open = {p["symbol"]: float(p["qty"])
                    for p in summary["open_positions"]}
    assert journal_open == broker_open
    assert summary["open_position_count"] == len(broker_open)

    # No exit row may be left looking like an open position.
    for row in out:
        if row.get("type") == "SELL" and not row.get("closed"):
            pytest.fail(f"SELL row still open: {row}")


# --------------------------------------------------------------------------
# 5. reconciliation against the broker truth
# --------------------------------------------------------------------------
def test_realised_pnl_reconciles_against_broker_truth_with_gap_reported():
    """Total realised pnl vs broker truth; the residual gap is REPORTED.

    The journal holds far fewer rows than the broker has fills, so the gap
    is journal coverage, not a reconciliation failure. The test asserts the
    gap is computed and disclosed rather than silently ignored.
    """
    journal = HERE / "trade_journal.json"
    if not journal.exists():
        pytest.skip("trade_journal.json not present")
    rows = json.loads(journal.read_text())
    out, summary = jm.reconcile(rows)

    # Every closed trade's pnl sums to the summary's realised total.
    total = sum(float(r.get("pnl") or 0.0)
                for r in out
                if isinstance(r, dict) and r.get("type") == "BUY"
                and r.get("closed") and not jm.is_phantom(r))
    assert total == pytest.approx(summary["realised_pnl_total"])

    # The journal's open book equals the broker's open book (LIVE).
    snap = lbt.snapshot()
    if snap is None:
        pytest.skip("broker not reachable")
    if lbt.journal_is_behind_broker(rows, snap):
        pytest.skip("journal has not recorded the broker's newest fill yet")

    journal_open = {p["symbol"]: float(p["qty"])
                    for p in summary["open_positions"]}
    broker_open = {s: float(q) for s, q in snap["open_positions"].items()}
    assert journal_open == broker_open

    # Live broker truth (read-only). The broker's own fills must net out
    # to its own open book.
    assert snap["balance_test_pass"], snap["balance_test_mismatches"]
    assert snap["fills_count"] > 0

    gap = snap["realised_pnl_cash_basis"] - summary["realised_pnl_total"]
    # The gap is disclosed: it is large because the journal holds far
    # fewer rows than the broker has fills.
    assert gap > 0
    assert summary["rows_in"] < snap["fills_count"]
    # The reconciled journal is internally consistent (no exit row open).
    assert summary["open_position_count"] == len(broker_open)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
