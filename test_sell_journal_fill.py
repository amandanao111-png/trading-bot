"""Offline tests for the SELL journal row's FILL price.

Background (2026-11-23): the bot's ABBV exit was journalled at the DECISION
QUOTE (288.0818) instead of the price Alpaca actually charged (288.02), so
the row's realised P&L was -0.1164 instead of the true -0.24.  The row also
lost order_id / filled_avg_price / exit_reason / announced, which the older
SELL rows carry.

The journal is the source of truth for realised P&L (journal_matcher
reconciled_view, bot_status_digest), so a SELL row must carry the broker's
fill price.  These tests never touch the network.
"""

import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import auto_trade as at  # noqa: E402


# --------------------------------------------------------------------------
# resolve_sell_fill_price
# --------------------------------------------------------------------------
def test_resolve_sell_fill_price_uses_the_broker_fill():
    price, filled_avg, fill_price = at.resolve_sell_fill_price(
        288.0818, {"filled_avg_price": 288.02, "filled_qty": 2})
    assert price == 288.02
    assert filled_avg == 288.02
    assert fill_price == 288.02


def test_resolve_sell_fill_price_accepts_a_string_fill():
    """Alpaca returns filled_avg_price as a STRING."""
    price, filled_avg, fill_price = at.resolve_sell_fill_price(
        288.0818, {"filled_avg_price": "288.02"})
    assert (price, filled_avg, fill_price) == (288.02, 288.02, 288.02)


def test_resolve_sell_fill_price_prefers_the_chunked_weighted_average():
    price, _, _ = at.resolve_sell_fill_price(
        288.0818, {"filled_avg_price_total": 288.50, "filled_avg_price": 288.02})
    assert price == 288.50


def test_resolve_sell_fill_price_falls_back_to_the_quote():
    """No fill facts -> the quote is used, but the fill fields stay None."""
    price, filled_avg, fill_price = at.resolve_sell_fill_price(288.0818, {})
    assert price == 288.0818
    assert filled_avg is None
    assert fill_price is None


def test_resolve_sell_fill_price_ignores_a_zero_fill():
    price, filled_avg, fill_price = at.resolve_sell_fill_price(
        288.0818, {"filled_avg_price": 0})
    assert price == 288.0818
    assert filled_avg is None and fill_price is None


# --------------------------------------------------------------------------
# exit_realised_pnl
# --------------------------------------------------------------------------
def test_exit_realised_pnl_long_uses_the_fill():
    assert at.exit_realised_pnl(288.02, 288.14, 2) == pytest.approx(-0.24)


def test_exit_realised_pnl_short_uses_the_fill():
    assert at.exit_realised_pnl(288.02, 288.14, 2, is_short=True) == pytest.approx(0.24)


def test_exit_realised_pnl_survives_garbage():
    assert at.exit_realised_pnl(None, 288.14, 2) == 0


# --------------------------------------------------------------------------
# exit_row_confidence
# --------------------------------------------------------------------------
def test_exit_row_confidence_uses_the_signal_confidence_for_a_reverse_signal():
    """The bot logs 'REVERSE_SIGNAL SELL signal @ 65% confidence' - the row
    must carry the same 65, not a hard-coded 50."""
    conf = at.exit_row_confidence("REVERSE_SIGNAL", {"confidence": 65})
    assert conf == 65


def test_exit_row_confidence_falls_back_to_the_position_confidence():
    assert at.exit_row_confidence("HARD_STOP", None, {"confidence": 42}) == 42


def test_exit_row_confidence_defaults_to_50():
    assert at.exit_row_confidence("HARD_STOP", None, {}) == 50
    assert at.exit_row_confidence("REVERSE_SIGNAL", {"confidence": 0}, {}) == 50


# --------------------------------------------------------------------------
# build_sell_journal_row
# --------------------------------------------------------------------------
def test_build_sell_journal_row_carries_the_fill_and_the_decision_quote():
    row = at.build_sell_journal_row(
        "ABBV", 2, 288.0818, "REVERSE_SIGNAL", 65, ["REVERSE_SIGNAL"],
        fill_info={"filled_avg_price": 288.02, "filled_qty": 2,
                   "order_id": "4d6a409b-f41b-42eb-9334-f4e4bb9b83b2"},
        order_id="4d6a409b-f41b-42eb-9334-f4e4bb9b83b2",
        exit_reason="REVERSE_SIGNAL", pnl=-0.24, analysis_price=287.43,
        announced=True)
    assert row["price"] == 288.02
    assert row["filled_avg_price"] == 288.02
    assert row["fill_price"] == 288.02
    assert row["fill_source"] == "broker_fill"
    assert row["signal_price"] == 288.0818      # the decision quote
    assert row["analysis_price"] == 287.43      # the ticker-line price
    assert row["order_id"] == "4d6a409b-f41b-42eb-9334-f4e4bb9b83b2"
    assert row["exit_reason"] == "REVERSE_SIGNAL"
    assert row["pnl"] == pytest.approx(-0.24)
    assert row["announced"] is True
    # The EXIT row stays open - learning.record_trade closes the ENTRY row.
    assert row["closed"] is False


def test_build_sell_journal_row_marks_a_quote_fallback():
    row = at.build_sell_journal_row("ZZZ", 1, 10.0, "HARD_STOP", 50, ["HARD_STOP"])
    assert row["price"] == 10.0
    assert row["fill_source"] == "quote_fallback"
    assert row["filled_avg_price"] is None
    assert "order_id" not in row
    assert "exit_reason" not in row


# --------------------------------------------------------------------------
# record_sell_journal_row - the write path
# --------------------------------------------------------------------------
def test_record_sell_journal_row_writes_the_fill_fields(monkeypatch):
    rows = []

    monkeypatch.setattr(at, "_journal_rows", lambda: list(rows))
    monkeypatch.setattr(at, "_write_journal_rows",
                        lambda r: rows.__setitem__(slice(None), list(r)))

    def fake_record_trade(ttype, symbol, qty, price, signal, confidence,
                          reasons, pnl=0):
        rows.append({"timestamp": "2026-11-23T18:21:18.884394", "type": ttype,
                     "symbol": symbol, "qty": qty, "price": price,
                     "signal": signal, "confidence": confidence,
                     "reasons": reasons, "pnl": pnl, "closed": False})
        return {}

    monkeypatch.setattr(at, "record_trade", fake_record_trade)

    row = at.record_sell_journal_row(
        "ABBV", 2, 288.0818, "REVERSE_SIGNAL", 65, ["REVERSE_SIGNAL"],
        fill_info={"filled_avg_price": 288.02, "filled_qty": 2,
                   "order_id": "ord-1"},
        order_id="ord-1", exit_reason="REVERSE_SIGNAL", pnl=-0.24,
        analysis_price=287.43, announced=True)

    assert row is not None
    assert len(rows) == 1
    written = rows[0]
    assert written["price"] == 288.02
    assert written["filled_avg_price"] == 288.02
    assert written["fill_price"] == 288.02
    assert written["fill_source"] == "broker_fill"
    assert written["signal_price"] == 288.0818
    assert written["order_id"] == "ord-1"
    assert written["exit_reason"] == "REVERSE_SIGNAL"
    assert written["pnl"] == pytest.approx(-0.24)
    assert written["announced"] is True
    assert written["analysis_price"] == 287.43


def test_record_sell_journal_row_survives_a_learning_failure(monkeypatch):
    monkeypatch.setattr(at, "_journal_rows", lambda: [])
    monkeypatch.setattr(at, "_write_journal_rows", lambda r: None)

    def boom(*a, **k):
        raise RuntimeError("learning is down")

    monkeypatch.setattr(at, "record_trade", boom)
    assert at.record_sell_journal_row("ABBV", 2, 288.0818, "REVERSE_SIGNAL",
                                       65, ["REVERSE_SIGNAL"]) is None
