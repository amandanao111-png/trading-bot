#!/usr/bin/env python3
"""test_broker_ledger.py — offline tests for the broker-derived ledger.

NO NETWORK: every test drives the pure functions (`derive_trades`,
`join_signals`) with a small SYNTHETIC fill set. The Alpaca fetch is never
called here; `test_module_is_read_only` checks that statically instead.

Run:
    venv/bin/python -m pytest test_broker_ledger.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import broker_ledger as bl  # noqa: E402


# --------------------------------------------------------------------------
# synthetic fill helpers
# --------------------------------------------------------------------------
def fill(fid, ts, side, symbol, qty, price, order_id=None):
    """One synthetic broker FILL, in the ledger's normalised shape."""
    return {
        "id": fid,
        "timestamp": ts,
        "side": side,
        "symbol": symbol,
        "qty": float(qty),
        "price": float(price),
        "order_id": order_id or f"ord-{fid}",
        "fee": 0.0,
        "source": "broker_fill",
    }


def closed_trades(trades):
    return [t for t in trades if t["closed"]]


def open_lots(trades):
    return [t for t in trades if not t["closed"]]


# --------------------------------------------------------------------------
# the four round-trip shapes
# --------------------------------------------------------------------------
def test_long_round_trip_realises_exactly_100():
    """buy 10 @ 100 -> sell 10 @ 110  =>  +100 realised, nothing left open."""
    fills = [
        fill("f1", "2026-03-02T14:00:00Z", "buy", "AAPL", 10, 100.0),
        fill("f2", "2026-03-05T14:00:00Z", "sell", "AAPL", 10, 110.0),
    ]
    trades, summary = bl.derive_trades(fills)

    closed = closed_trades(trades)
    assert len(closed) == 1
    trade = closed[0]
    assert trade["side"] == "long"
    assert trade["qty"] == pytest.approx(10)
    assert trade["entry_price"] == pytest.approx(100.0)
    assert trade["exit_price"] == pytest.approx(110.0)
    assert trade["realised_pnl"] == pytest.approx(100.0)
    assert trade["entry_timestamp"] == "2026-03-02T14:00:00Z"
    assert trade["exit_timestamp"] == "2026-03-05T14:00:00Z"
    assert trade["open_qty"] == pytest.approx(0.0)
    assert open_lots(trades) == []
    assert summary["realised_pnl_total"] == pytest.approx(100.0)
    assert summary["open_lots"] == 0


def test_short_round_trip_realises_exactly_200():
    """sell_short 10 @ 120 -> buy 10 @ 100  =>  +200 realised."""
    fills = [
        fill("f1", "2026-05-01T13:32:27Z", "sell_short", "SLV", 10, 120.0),
        fill("f2", "2026-05-14T13:32:27Z", "buy", "SLV", 10, 100.0),
    ]
    trades, summary = bl.derive_trades(fills)

    closed = closed_trades(trades)
    assert len(closed) == 1
    trade = closed[0]
    assert trade["side"] == "short"
    assert trade["qty"] == pytest.approx(10)
    assert trade["entry_price"] == pytest.approx(120.0)
    assert trade["exit_price"] == pytest.approx(100.0)
    assert trade["realised_pnl"] == pytest.approx(200.0)
    assert open_lots(trades) == []
    assert summary["realised_pnl_total"] == pytest.approx(200.0)


def test_partial_close_realises_50_and_leaves_5_open():
    """buy 10 @ 100 -> sell 5 @ 110  =>  +50 realised, residual 5 open."""
    fills = [
        fill("f1", "2026-06-01T14:00:00Z", "buy", "INTC", 10, 100.0),
        fill("f2", "2026-06-02T14:00:00Z", "sell", "INTC", 5, 110.0),
    ]
    trades, summary = bl.derive_trades(fills)

    closed = closed_trades(trades)
    assert len(closed) == 1
    assert closed[0]["realised_pnl"] == pytest.approx(50.0)
    assert closed[0]["qty"] == pytest.approx(5)
    assert closed[0]["open_qty"] == pytest.approx(0.0)

    residual = open_lots(trades)
    assert len(residual) == 1
    lot = residual[0]
    assert lot["symbol"] == "INTC"
    assert lot["side"] == "long"
    assert lot["open_qty"] == pytest.approx(5)
    assert lot["qty"] == pytest.approx(5)
    assert lot["entry_price"] == pytest.approx(100.0)
    assert lot["exit_price"] is None
    assert lot["realised_pnl"] == pytest.approx(0.0)
    assert lot["closed"] is False

    assert summary["realised_pnl_total"] == pytest.approx(50.0)
    assert summary["open_lots"] == 1
    assert summary["open_lot_cost_basis"] == pytest.approx(500.0)


def test_two_entries_same_symbol_match_oldest_first():
    """FIFO: the exit takes the OLDEST entry first."""
    fills = [
        fill("f1", "2026-07-01T14:00:00Z", "buy", "QQQ", 10, 100.0),
        fill("f2", "2026-07-02T14:00:00Z", "buy", "QQQ", 10, 90.0),
        fill("f3", "2026-07-03T14:00:00Z", "sell", "QQQ", 20, 95.0),
    ]
    trades, summary = bl.derive_trades(fills)

    closed = closed_trades(trades)
    assert len(closed) == 2
    # oldest entry first: 100 -> 95 loses 50, then 90 -> 95 gains 50
    assert closed[0]["entry_price"] == pytest.approx(100.0)
    assert closed[0]["exit_price"] == pytest.approx(95.0)
    assert closed[0]["entry_timestamp"] == "2026-07-01T14:00:00Z"
    assert closed[0]["realised_pnl"] == pytest.approx(-50.0)
    assert closed[1]["entry_price"] == pytest.approx(90.0)
    assert closed[1]["exit_price"] == pytest.approx(95.0)
    assert closed[1]["entry_timestamp"] == "2026-07-02T14:00:00Z"
    assert closed[1]["realised_pnl"] == pytest.approx(50.0)
    assert closed[0]["qty"] == pytest.approx(10)
    assert closed[1]["qty"] == pytest.approx(10)
    assert open_lots(trades) == []
    assert summary["realised_pnl_total"] == pytest.approx(0.0)


def test_cash_pnl_counts_sells_minus_buys():
    fills = [
        fill("f1", "2026-08-01T14:00:00Z", "buy", "SPY", 10, 100.0),
        fill("f2", "2026-08-02T14:00:00Z", "sell_short", "SPY", 4, 120.0),
    ]
    # sells 4 * 120 = 480 ; buys 10 * 100 = 1000  =>  -520
    assert bl.cash_pnl(fills) == pytest.approx(-520.0)


# --------------------------------------------------------------------------
# the journal LEFT JOIN
# --------------------------------------------------------------------------
def _journal_row(**kw):
    row = {"timestamp": "2026-03-05T14:00:10", "type": "BUY",
           "symbol": "AAPL", "qty": 10, "price": 99.0, "signal": "BUY",
           "confidence": 50, "reasons": ["RSI"], "pnl": 0.0, "closed": True}
    row.update(kw)
    return row


def test_join_signals_leaves_broker_numbers_untouched():
    """The journal contributes metadata only; the numbers stay broker-derived."""
    fills = [
        fill("f1", "2026-03-05T14:00:00Z", "buy", "AAPL", 10, 100.0),
        fill("f2", "2026-03-06T14:00:00Z", "sell", "AAPL", 10, 110.0),
    ]
    trades, _ = bl.derive_trades(fills)
    before = {k: v for k, v in trades[0].items()}
    broker_fields = ("qty", "entry_price", "exit_price", "realised_pnl",
                     "open_qty", "entry_timestamp", "exit_timestamp")

    journal = [
        _journal_row(timestamp="2026-03-05T14:00:10", type="BUY", symbol="AAPL",
                     qty=10, signal="BUY", confidence=50, reasons=["RSI"]),
        _journal_row(timestamp="2026-03-06T14:00:10", type="SELL", symbol="AAPL",
                     qty=10, signal="RSI_EXIT", confidence=50,
                     reasons=["RSI_EXIT"], exit_reason="RSI_EXIT"),
    ]
    joined, stats = bl.join_signals(trades, journal)

    trade = joined[0]
    for field in broker_fields:
        assert trade[field] == before[field], f"{field} was overwritten"

    assert trade["signal"] == "BUY"
    assert trade["confidence"] == 50
    assert trade["reasons"] == ["RSI"]
    assert trade["exit_reason"] == "RSI_EXIT"
    assert trade["journal_matched"] is True
    assert stats["trades_with_journal_signal"] == 1


def test_join_signals_leaves_null_when_no_journal_row_matches():
    """No journal row -> the metadata fields stay null, numbers unchanged."""
    fills = [
        fill("f1", "2026-02-26T14:30:04Z", "buy", "NVDA", 7, 120.0),
        fill("f2", "2026-11-20T17:33:53Z", "sell", "NVDA", 7, 130.0),
    ]
    trades, _ = bl.derive_trades(fills)
    before = {k: v for k, v in trades[0].items()}

    # a journal row for a different symbol and a different qty: no match
    journal = [_journal_row(symbol="TSLA", qty=3,
                            timestamp="2026-02-26T14:30:10")]

    joined, stats = bl.join_signals(trades, journal)
    trade = joined[0]
    assert trade["signal"] is None
    assert trade["confidence"] is None
    assert trade["reasons"] is None
    assert trade["exit_reason"] is None
    assert trade["journal_matched"] is False
    for field in ("qty", "entry_price", "exit_price", "realised_pnl"):
        assert trade[field] == before[field]
    assert stats["trades_without_journal_signal"] == 1


def test_join_signals_ignores_phantom_journal_rows():
    """CLEANUP_PHANTOM rows are evidence, never trades."""
    fills = [
        fill("f1", "2026-03-05T14:00:00Z", "buy", "AAPL", 10, 100.0),
        fill("f2", "2026-03-06T14:00:00Z", "sell", "AAPL", 10, 110.0),
    ]
    trades, _ = bl.derive_trades(fills)
    journal = [_journal_row(symbol="AAPL", qty=10, signal="BUY",
                            exit_reason="CLEANUP_PHANTOM",
                            cleanup_note="phantom")]
    joined, stats = bl.join_signals(trades, journal)
    assert joined[0]["signal"] is None
    assert joined[0]["journal_matched"] is False
    assert stats["trades_with_journal_signal"] == 0


# --------------------------------------------------------------------------
# read-only guarantees (static, no network)
# --------------------------------------------------------------------------
def test_module_is_read_only():
    """No order writes anywhere in the module, and the page size is legal."""
    source = open(os.path.abspath(bl.__file__)).read()
    for forbidden in ("requests.post", "requests.put", "requests.delete",
                      "requests.patch", "request(", '"v2/orders"', "'v2/orders'"):
        assert forbidden not in source, f"write path found: {forbidden}"
    assert bl.PAGE_SIZE == 100          # 1000 -> HTTP 422
    assert "activity_types" in source


def test_module_does_not_modify_the_protected_files():
    """The ledger must not import the bot's write path."""
    source = open(os.path.abspath(bl.__file__)).read()
    for forbidden in ("import auto_trade", "import learning",
                      "import auto_optimizer", "import bot_status_digest",
                      "import journal_matcher", "from journal_matcher"):
        assert forbidden not in source
