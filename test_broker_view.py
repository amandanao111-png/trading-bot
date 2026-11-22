#!/usr/bin/env python3
"""test_broker_view.py — offline tests for the broker-derived read-time view.

NO NETWORK: every test drives the pure functions of `broker_view` with a
small SYNTHETIC fill set. The live Alpaca fetch is never called here.

Run:
    venv/bin/python -m pytest test_broker_view.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import broker_ledger as bl    # noqa: E402
import broker_view as bv      # noqa: E402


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


def journal_row(**kw):
    row = {"timestamp": "2026-11-18T15:52:18", "type": "BUY", "symbol": "SLV",
           "qty": 62, "price": 100.0, "signal": "BUY", "confidence": 50,
           "reasons": ["Trend: BULL"], "pnl": 0.0, "closed": True}
    row.update(kw)
    return row


# --------------------------------------------------------------------------
# aggregation: one trade per EXIT ORDER
# --------------------------------------------------------------------------
def test_partial_fills_of_one_exit_order_are_one_trade():
    """7 partial fills of ONE exit order = ONE trade, not 7 losing trades.

    This is the defect that would otherwise trip the optimiser's
    auto-blacklist rule (a single 62-share SLV exit split into 7 fills
    looks like 7 trades with a 0% win rate).
    """
    fills = [fill(f"b{i}", "2026-11-17T15:52:18Z", "buy", "SLV", qty, 100.0,
                  order_id="ord-entry")
             for i, qty in enumerate([4, 44, 1, 3, 7, 1, 2])]
    fills += [fill(f"s{i}", "2026-11-18T14:55:37Z", "sell", "SLV", qty, 90.0,
                   order_id="ord-exit")
              for i, qty in enumerate([4, 44, 1, 3, 7, 1, 2])]

    fill_level, _summary = bl.derive_trades(fills)
    assert len(fill_level) == 7, "the raw fill-level view is one row per fill"

    trades, positions = bv.aggregate_orders(fill_level)
    assert len(trades) == 1, "one exit order must be ONE trade"
    trade = trades[0]
    assert trade["qty"] == pytest.approx(62.0)
    assert trade["realised_pnl"] == pytest.approx(-620.0)   # 62 x (90-100)
    assert trade["legs"] == 7
    assert positions == {}, "a closed trade leaves nothing open"


def test_residual_open_lot_becomes_an_open_position():
    fills = [
        fill("f1", "2026-11-20T17:33:53Z", "buy", "ABBV", 2, 288.14),
    ]
    trades, positions = bv.aggregate_orders(bl.derive_trades(fills)[0])
    assert trades == []
    assert set(positions) == {"ABBV"}
    assert positions["ABBV"]["qty"] == pytest.approx(2.0)
    assert positions["ABBV"]["avg_price"] == pytest.approx(288.14)
    assert positions["ABBV"]["opened_at"] == "2026-11-20T17:33:53"


# --------------------------------------------------------------------------
# the journal LEFT JOIN
# --------------------------------------------------------------------------
def test_journal_metadata_is_joined_without_touching_broker_numbers():
    fills = [
        fill("f1", "2026-11-17T15:52:18Z", "buy", "SLV", 62, 100.0),
        fill("f2", "2026-11-18T14:55:37Z", "sell", "SLV", 62, 90.0),
    ]
    trades, positions, summary = bv.build_view(
        fills,
        [journal_row(),
         journal_row(type="SELL", timestamp="2026-11-18T14:55:40",
                     signal="HARD_STOP", exit_reason="HARD_STOP")])

    assert len(trades) == 1
    trade = trades[0]
    assert trade["realised_pnl"] == pytest.approx(-620.0)
    assert trade["pnl"] == pytest.approx(-620.0)
    assert trade["entry_signal"] == "BUY"
    assert trade["confidence"] == 50
    assert trade["exit_reason"] == "HARD_STOP"
    assert trade["signal"] == "HARD_STOP"
    assert trade["journal_matched"] is True
    assert summary["journal_join"]["trades_with_journal_signal"] == 1


def test_no_journal_row_leaves_the_metadata_empty():
    fills = [
        fill("f1", "2026-05-01T13:32:27Z", "sell_short", "SLV", 10, 120.0),
        fill("f2", "2026-05-14T13:32:27Z", "buy", "SLV", 10, 100.0),
    ]
    trades, _positions, summary = bv.build_view(fills, [])
    trade = trades[0]
    assert trade["entry_signal"] is None
    assert trade["exit_reason"] is None
    assert trade["signal"] == "unknown"
    assert trade["journal_matched"] is False
    assert summary["journal_join"]["trades_without_journal_signal"] == 1
    # the broker's P&L is untouched
    assert trade["realised_pnl"] == pytest.approx(200.0)


def test_phantom_journal_rows_are_never_attribution():
    fills = [
        fill("f1", "2026-11-17T15:52:18Z", "buy", "SLV", 62, 100.0),
        fill("f2", "2026-11-18T14:55:37Z", "sell", "SLV", 62, 90.0),
    ]
    phantom = journal_row(exit_reason="CLEANUP_PHANTOM", cleanup_note="phantom")
    trades, _positions, summary = bv.build_view(fills, [phantom])
    assert trades[0]["entry_signal"] is None
    assert summary["journal_join"]["trades_with_journal_signal"] == 0


# --------------------------------------------------------------------------
# the identity: realised = cash + open-lot cost basis
# --------------------------------------------------------------------------
def test_identity_realised_minus_cash_equals_open_lot_cost_basis():
    fills = [
        fill("f1", "2026-11-17T15:52:18Z", "buy", "SLV", 62, 100.0),
        fill("f2", "2026-11-18T14:55:37Z", "sell", "SLV", 60, 90.0),
        fill("f3", "2026-11-20T17:33:53Z", "buy", "ABBV", 2, 288.14),
    ]
    _trades, _positions, summary = bv.build_view(fills, [])
    # realised 60 x (90-100) = -600 ; cash = 5400 - 6200 - 576.28 = -1376.28
    # open lots = SLV 2 x 100 + ABBV 2 x 288.14 = 776.28
    #   ->  -600 = -1376.28 + 776.28
    assert summary["realised_pnl"] == pytest.approx(-600.0)
    assert summary["cash_pnl"] == pytest.approx(-1376.28)
    assert summary["open_lot_cost_basis"] == pytest.approx(776.28)
    assert summary["identity_realised_minus_cash_equals_open_cost"] \
        == pytest.approx(0.0, abs=1e-6)


# --------------------------------------------------------------------------
# the read-time entry point never raises
# --------------------------------------------------------------------------
def test_load_view_never_raises_when_the_artifacts_are_missing(tmp_path):
    trades, positions, summary = bv.load_view(
        fills_path=str(tmp_path / "nope_fills.json"),
        trades_path=str(tmp_path / "nope_trades.json"),
        last_path=str(tmp_path / "nope_last.json"),
        journal_path=str(tmp_path / "nope_journal.json"))
    assert trades == []
    assert positions == {}
    assert summary["ok"] is False
    assert "error" in summary


def test_module_never_writes_anything():
    """The view is read-only: it must not open a file for writing and must
    not touch an order endpoint."""
    source = open(os.path.abspath(bv.__file__)).read()
    for forbidden in ("requests.post", "requests.put", "requests.delete",
                      "requests.patch", "v2/orders", "json.dump(", ".write(",
                      "os.replace", "shutil"):
        assert forbidden not in source, f"write path found: {forbidden}"
    # exactly ONE file open in the module, and it is a read
    assert source.count("open(") == 1
    assert "with open(path) as fh:" in source
    assert "trade_journal.json" in source
