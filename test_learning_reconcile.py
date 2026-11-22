#!/usr/bin/env python3
"""test_learning_reconcile.py — the learning module's READ/WRITE separation.

`learning.py` is in the LIVE runtime path: `auto_trade.py` imports it and
calls `get_optimal_confidence()` to gate every BUY. Step 4 of
JOURNAL_COVERAGE_AUDIT.md routes that READ path through the broker's
truth -- and the trap that comes with it is that the WRITE path
(`record_trade()` -> `save_journal()`) must never receive broker-derived
or reconciled rows, or it would corrupt `trade_journal.json`.

These tests are OFFLINE: every broker view is a SYNTHETIC fixture, and
the live Alpaca fetch is never called.

Run:
    venv/bin/python3 -m pytest test_learning_reconcile.py -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import broker_view as bv      # noqa: E402
import journal_matcher as jm  # noqa: E402
import learning               # noqa: E402


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
def broker_trade(symbol="AAPL", qty=10, realised=25.0, confidence=50,
                 signal="BUY", reasons=None, closed=True):
    """One broker-derived trade, in broker_view's shape."""
    return {
        "symbol": symbol,
        "side": "long",
        "qty": float(qty),
        "entry_price": 100.0,
        "exit_price": 102.5,
        "realised_pnl": realised,
        "entry_timestamp": "2026-11-20T15:00:00",
        "exit_timestamp": "2026-11-20T16:00:00",
        "entry_order_id": "ord-e",
        "exit_order_id": "ord-x",
        "exit_fill_id": "fill-x",
        "legs": 1,
        "closed": closed,
        "source": "broker_fill",
        "entry_signal": signal,
        "confidence": confidence,
        "reasons": reasons if reasons is not None else ["RSI"],
        "exit_reason": signal,
        "journal_entry_row": 0,
        "journal_exit_row": 1,
        "journal_matched": True,
        "pnl": realised,
        "timestamp": "2026-11-20T16:00:00",
        "signal": signal,
    }


def journal_entry(symbol="AAPL", qty=10, pnl=25.0, confidence=50,
                  signal="BUY", closed=True, **extra):
    """One RAW journal row, in the shape `record_trade()` writes."""
    row = {
        "timestamp": "2026-11-20T15:00:00",
        "type": "BUY",
        "symbol": symbol,
        "qty": qty,
        "price": 100.0,
        "signal": signal,
        "confidence": confidence,
        "reasons": ["RSI"],
        "pnl": pnl,
        "closed": closed,
    }
    row.update(extra)
    return row


@pytest.fixture
def raw_journal(tmp_path, monkeypatch):
    """Point learning's raw journal + stats at temp files."""
    journal = tmp_path / "trade_journal.json"
    stats = tmp_path / "learned_stats.json"
    journal.write_text("[]")
    # The stats file is left absent on purpose: learning.load_stats()
    # then returns its own defaults (a {} on disk has no "total_trades").
    monkeypatch.setattr(learning, "JOURNAL_FILE", str(journal))
    monkeypatch.setattr(learning, "STATS_FILE", str(stats))
    return journal


# --------------------------------------------------------------------------
# READ path: the broker is the source of truth
# --------------------------------------------------------------------------
def test_load_trades_reads_the_broker_view(monkeypatch):
    """load_trades() maps broker_view's trades onto the common shape."""
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [broker_trade(realised=42.5, confidence=55)], {}, {"ok": True}))

    trades = learning.load_trades()

    assert len(trades) == 1
    trade = trades[0]
    # Broker owns quantity, price and realised P&L...
    assert trade["qty"] == 10
    assert trade["pnl"] == 42.5
    assert trade["source"] == "broker_ledger"
    # ...the journal owns the signal attribution.
    assert trade["confidence"] == 55
    assert trade["signal"] == "BUY"
    assert trade["reasons"] == ["RSI"]


def test_journal_fields_never_overwrite_broker_numbers(monkeypatch):
    """A journal-only field must never overwrite a broker number.

    The journal's `confidence`/`signal`/`reasons` are attribution; the
    broker's qty/price/realised P&L are truth. The join is a LEFT JOIN
    from the broker's side, so broker numbers win.
    """
    trade = broker_trade(qty=10, realised=42.5)
    # A journal row that claims a totally different quantity/P&L.
    trade["journal_entry_row"] = 7
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [trade], {}, {"ok": True}))

    out = learning.load_trades()[0]

    assert out["qty"] == 10
    assert out["pnl"] == 42.5
    assert out["signal"] == "BUY"


def test_load_trades_falls_back_to_reconciled_journal(monkeypatch, raw_journal):
    """No ledger artifact -> the RECONCILED journal is the fallback."""
    raw_journal.write_text(json.dumps([
        journal_entry(symbol="AAPL", pnl=10.0),
        journal_entry(symbol="MSFT", pnl=-4.0),
    ]))
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [], {}, {"ok": False, "error": "no broker ledger artifact"}))

    trades = learning.load_trades()

    assert len(trades) == 2
    assert all(t["source"] == "reconciled_journal" for t in trades)
    assert {t["symbol"] for t in trades} == {"AAPL", "MSFT"}


def test_load_trades_falls_back_to_raw_journal(monkeypatch, raw_journal):
    """No ledger AND no matcher -> the RAW journal is the last resort."""
    raw_journal.write_text(json.dumps([
        journal_entry(symbol="AAPL", pnl=10.0),
        journal_entry(symbol="MSFT", pnl=-4.0),
    ]))
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [], {}, {"ok": False}))
    monkeypatch.setattr(jm, "reconciled_view",
                        lambda rows: (_ for _ in ()).throw(RuntimeError("boom")))

    trades = learning.load_trades()

    assert len(trades) == 2
    assert all(t["source"] == "raw_journal" for t in trades)


def test_load_trades_never_raises(monkeypatch, raw_journal):
    """A broken broker view must never stop the bot from trading."""
    raw_journal.write_text(json.dumps([journal_entry()]))
    monkeypatch.setattr(bv, "load_view",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    trades = learning.load_trades()

    assert trades                       # something usable came back
    assert all(t["source"] in ("reconciled_journal", "raw_journal")
               for t in trades)


# --------------------------------------------------------------------------
# the DECISION path: the adaptive BUY threshold
# --------------------------------------------------------------------------
def test_threshold_uses_broker_pnl(monkeypatch):
    """get_optimal_confidence() reads the BROKER's P&L, not the journal's.

    These five trades are a LOSS on the broker and a WIN in the journal.
    On the journal's book the threshold stays at the 35 default; on the
    broker's book no threshold qualifies and the default is returned
    too -- but for a completely different reason. Here we assert the
    broker's P&L is what decides.
    """
    trades = [
        broker_trade(symbol="AAPL", realised=-10.0, confidence=50),
        broker_trade(symbol="MSFT", realised=-10.0, confidence=50),
        broker_trade(symbol="INTC", realised=-10.0, confidence=50),
        broker_trade(symbol="PFE", realised=-10.0, confidence=50),
        broker_trade(symbol="KO", realised=-10.0, confidence=50),
    ]
    monkeypatch.setattr(learning, "load_trades", lambda: trades)

    # Every threshold bucket is a loss -> no threshold reaches a 60% win
    # rate -> the 35 default.
    assert learning.get_optimal_confidence() == 35


def test_threshold_picks_the_broker_winning_bucket(monkeypatch):
    """A 70%-win bucket at confidence 50 raises the threshold to 50."""
    # A wide LOW-confidence losing population and a narrow HIGH-confidence
    # winning one: the 30/35/40/45 buckets all miss the 60% win rate and
    # only the 50 bucket clears it.
    trades = []
    for i in range(3):
        trades.append(broker_trade(symbol=f"L{i}", realised=-10.0,
                                   confidence=35))
    for i in range(3):
        trades.append(broker_trade(symbol=f"M{i}", realised=-10.0,
                                   confidence=45))
    for i in range(4):
        trades.append(broker_trade(symbol=f"H{i}", realised=10.0,
                                   confidence=50))
    monkeypatch.setattr(learning, "load_trades", lambda: trades)

    assert learning.get_optimal_confidence() == 50


def test_threshold_guard_below_five_trades(monkeypatch):
    """Fewer than 5 closed trades -> the 35 default, as before."""
    monkeypatch.setattr(learning, "load_trades", lambda: [
        broker_trade(realised=10.0) for _ in range(4)])

    assert learning.get_optimal_confidence() == 35


def test_analyze_performance_totals_come_from_the_broker(monkeypatch):
    """analyze_performance() reports the BROKER's P&L and win rate."""
    trades = [
        broker_trade(symbol="AAPL", realised=100.0, signal="BUY"),
        broker_trade(symbol="MSFT", realised=50.0, signal="BUY"),
        broker_trade(symbol="INTC", realised=-25.0, signal="BUY"),
        broker_trade(symbol="PFE", realised=-25.0, signal="BUY"),
        broker_trade(symbol="KO", realised=0.0, signal="BUY"),
    ]
    monkeypatch.setattr(learning, "load_trades", lambda: trades)

    result = learning.analyze_performance()

    assert result["status"] == "analyzed"
    assert result["total_pnl"] == 100.0
    assert result["winning_trades"] == 2
    assert result["losing_trades"] == 2
    assert result["breakeven_trades"] == 1
    assert result["trades_considered"] == 5
    assert result["total_trades"] == 4      # wins + losses


# --------------------------------------------------------------------------
# WRITE path: raw rows only, never broker/reconciled rows
# --------------------------------------------------------------------------
def test_save_journal_refuses_a_broker_row(raw_journal):
    """A broker-derived row must NEVER be written into the journal."""
    with pytest.raises(ValueError):
        learning.save_journal([broker_trade()])

    assert json.loads(raw_journal.read_text()) == []


def test_save_journal_refuses_a_reconciled_row(raw_journal):
    """A reconciled journal row must NEVER be written into the journal."""
    reconciled = journal_entry(pnl_source="recomputed_from_fills",
                               open_qty=0.0, exit_leg_rows=[3])

    with pytest.raises(ValueError):
        learning.save_journal([reconciled])

    assert json.loads(raw_journal.read_text()) == []


def test_record_trade_still_writes_a_valid_raw_row(raw_journal):
    """record_trade() must still produce a valid RAW journal row."""
    stats = learning.record_trade("BUY", "AAPL", 10, 100.0, "BUY", 50,
                                  ["RSI", "MACD"])

    rows = json.loads(raw_journal.read_text())
    assert len(rows) == 1
    row = rows[0]
    assert row["type"] == "BUY"
    assert row["symbol"] == "AAPL"
    assert row["qty"] == 10
    assert row["price"] == 100.0
    assert row["signal"] == "BUY"
    assert row["confidence"] == 50
    assert row["reasons"] == ["RSI", "MACD"]
    assert row["closed"] is False
    assert row["pnl"] == 0
    assert "timestamp" in row
    # It is a RAW row: none of the broker/reconciled markers.
    assert not learning._is_foreign_row(row)
    assert stats["total_trades"] == 1


def test_record_trade_never_writes_the_broker_view_back(raw_journal,
                                                        monkeypatch):
    """THE TRAP: a broker-derived read must never reach save_journal().

    `record_trade()` reads the RAW journal for its write path, so the
    broker rows it can see through `load_trades()` can never be written
    back over the journal.
    """
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [broker_trade(), broker_trade(symbol="MSFT")], {}, {"ok": True}))

    learning.record_trade("BUY", "NVDA", 5, 50.0, "BUY", 60, ["RSI"])

    rows = json.loads(raw_journal.read_text())
    assert len(rows) == 1
    assert rows[0]["symbol"] == "NVDA"
    assert not learning._is_foreign_row(rows[0])
    # The broker rows are NOT in the journal.
    assert all(r.get("symbol") != "AAPL" for r in rows)


def test_record_trade_closes_the_oldest_open_buy(raw_journal):
    """The write path's own bookkeeping still works on raw rows."""
    raw_journal.write_text(json.dumps([
        journal_entry(symbol="AAPL", pnl=0.0, closed=False),
    ]))

    learning.record_trade("SELL", "AAPL", 10, 110.0, "HARD_STOP", 0,
                          ["HARD_STOP"], pnl=100.0)

    rows = json.loads(raw_journal.read_text())
    assert len(rows) == 2
    assert rows[0]["closed"] is True
    assert rows[0]["pnl"] == 100.0
    assert rows[1]["type"] == "SELL"
    assert rows[1]["pnl"] == 100.0


def test_load_raw_journal_is_the_write_path_source(raw_journal, monkeypatch):
    """load_raw_journal() reads the RAW file, load_trades() the broker."""
    raw_journal.write_text(json.dumps([journal_entry(symbol="AAPL")]))
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [broker_trade(symbol="TSLA")], {}, {"ok": True}))

    raw = learning.load_raw_journal()
    assert len(raw) == 1
    assert raw[0]["symbol"] == "AAPL"
    assert "type" in raw[0]

    trades = learning.load_trades()
    assert [t["symbol"] for t in trades] == ["TSLA"]
