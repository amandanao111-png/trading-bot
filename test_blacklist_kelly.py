#!/usr/bin/env python3
"""test_blacklist_kelly.py — the LIVE BUY path's blacklist and Kelly sizing.

2026-11-23 (BLACKLIST_KELLY_HANDOFF.md). Two LIVE BUY-path consumers
were still reading the STALE book:

  * `auto_trade.get_auto_blacklist()` — read `learned_stats.json` (79
    trades, -$6,563 of P&L, a `null` win rate) plus the RAW journal for
    the loss-outlier rule. It SKIPS a symbol's entries entirely
    (`auto_trade.py:640`, `:758`, `:2390`, `:2399`). The stale book
    blacklisted SLV — the account's single biggest winner (25 broker
    trades, +$44,921) — while letting through names the broker says
    are losers.
  * `auto_trade.kelly_position_pct()` — read the same stale book for the
    win rate, the sample size, the average win and the average loss. It
    sizes EVERY live BUY (`auto_trade.py:2663`).

Both now read the BROKER's truth through ONE definition
(`learning.broker_symbol_stats()`), which reads
`broker_view.load_view()` -> `journal_matcher` -> the raw journal and
rebuilds the whole view on every read.

These tests are OFFLINE: every broker view is a SYNTHETIC fixture, and
the live Alpaca fetch is never called. The one live test only asserts
IDENTITIES that hold for any regenerated ledger.

Run:
    venv/bin/python3 -m pytest test_blacklist_kelly.py -q
"""
import hashlib
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import broker_view as bv      # noqa: E402
import learning               # noqa: E402
import auto_trade as at       # noqa: E402


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------
def broker_trade(symbol="AAPL", realised=100.0, confidence=50, closed=True):
    """One broker-derived trade, in broker_view's shape."""
    return {
        "symbol": symbol,
        "side": "long",
        "qty": 10.0,
        "entry_price": 100.0,
        "exit_price": 110.0,
        "realised_pnl": realised,
        "entry_timestamp": "2026-11-20T15:00:00",
        "exit_timestamp": "2026-11-20T16:00:00",
        "entry_order_id": "ord-e",
        "exit_order_id": "ord-x",
        "exit_fill_id": "fill-x",
        "legs": 1,
        "closed": closed,
        "source": "broker_fill",
        "entry_signal": "BUY",
        "confidence": confidence,
        "reasons": ["RSI"],
        "exit_reason": "BUY",
        "pnl": realised,
        "timestamp": "2026-11-20T16:00:00",
        "signal": "BUY",
    }


def journal_entry(symbol="AAPL", pnl=0.0, closed=False, **extra):
    """One RAW journal row, in the shape `record_trade()` writes."""
    row = {
        "timestamp": "2026-11-20T15:00:00",
        "type": "BUY",
        "symbol": symbol,
        "qty": 10,
        "price": 100.0,
        "signal": "BUY",
        "confidence": 50,
        "reasons": ["RSI"],
        "pnl": pnl,
        "closed": closed,
    }
    row.update(extra)
    return row


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point every file the blacklist/Kelly path touches at temp files.

    The raw journal, the stale stats file and the persisted
    auto_blacklist.json are all redirected, so the test can never write
    to the live tree.
    """
    journal = tmp_path / "trade_journal.json"
    stats = tmp_path / "learned_stats.json"
    blacklist_file = tmp_path / "auto_blacklist.json"
    journal.write_text("[]")
    monkeypatch.setattr(learning, "JOURNAL_FILE", str(journal))
    monkeypatch.setattr(learning, "STATS_FILE", str(stats))
    monkeypatch.setattr(at, "AUTO_BLACKLIST_FILE", str(blacklist_file))
    monkeypatch.setattr(bv, "JOURNAL_FILE", str(journal))
    return {"journal": journal, "stats": stats,
            "blacklist_file": blacklist_file, "tmp": tmp_path}


def md5(path):
    return hashlib.md5(open(path, "rb").read()).hexdigest()


def patch_broker(monkeypatch, trades):
    """Make `learning.load_trades()` see exactly `trades`, as broker rows."""
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        list(trades), {}, {"ok": True, "source": "broker_fills.json"}))


# --------------------------------------------------------------------------
# the broker-backed blacklist
# --------------------------------------------------------------------------
def test_blacklist_comes_from_the_broker_not_the_stale_book(monkeypatch,
                                                            isolated):
    """The broker's book decides the blacklist.

    SLV is the account's biggest winner on the broker (+5,000 over 5
    trades) and must NOT be blacklisted. AAPL (3 losses) and PFE (a
    $500 loss against $100 wins) must be.
    """
    trades = [broker_trade(symbol="SLV", realised=1000.0) for _ in range(5)]
    trades += [broker_trade(symbol="AAPL", realised=-200.0) for _ in range(3)]
    trades += [broker_trade(symbol="PFE", realised=100.0) for _ in range(2)]
    trades += [broker_trade(symbol="PFE", realised=-500.0)]
    patch_broker(monkeypatch, trades)

    blacklist = at.get_auto_blacklist()

    assert "SLV" not in blacklist          # the winner must be tradeable
    assert "AAPL" in blacklist             # wr 0.00, pnl -600
    assert "PFE" in blacklist              # loss outlier: 500 > 3 x 100
    assert "KO" not in blacklist           # below AUTO_BLACKLIST_MIN_TRADES


def test_the_stale_stats_file_cannot_blacklist_a_broker_winner(monkeypatch,
                                                                isolated):
    """`learned_stats.json` must have NO say over the blacklist.

    This is the regression the whole change exists to kill: the stale
    book blacklisted SLV (4 trades, 1 win, -$206) while the broker says
    SLV is the account's biggest winner.
    """
    stale = {
        "total_trades": 79, "winning_trades": 31, "losing_trades": 48,
        "total_pnl": -6563.35,
        "symbol_stats": {
            # The stale book: SLV looks like a loser.
            "SLV": {"total": 4, "wins": 1, "losses": 3, "pnl": -206.19},
            "MA": {"total": 3, "wins": 1, "losses": 2, "pnl": -466.99},
        },
    }
    isolated["stats"].write_text(json.dumps(stale))
    trades = [broker_trade(symbol="SLV", realised=1000.0) for _ in range(5)]
    trades += [broker_trade(symbol="MA", realised=-200.0) for _ in range(3)]
    patch_broker(monkeypatch, trades)

    blacklist = at.get_auto_blacklist()

    assert "SLV" not in blacklist
    assert "MA" in blacklist


def test_loss_outlier_rule_uses_broker_pnl(monkeypatch, isolated):
    """The outlier rule (max loss > 3 x avg win) reads the BROKER's P&L.

    The stale journal shows no loss at all for this symbol, so the raw
    journal could never fire the rule; the broker's -$500 loss against
    $100 wins does.
    """
    trades = [broker_trade(symbol="PFE", realised=100.0) for _ in range(2)]
    trades += [broker_trade(symbol="PFE", realised=-500.0)]
    patch_broker(monkeypatch, trades)

    blacklist = at.get_auto_blacklist()

    assert "PFE" in blacklist


def test_standard_rule_needs_a_real_sample(monkeypatch, isolated):
    """Fewer than AUTO_BLACKLIST_MIN_TRADES broker trades -> not blocked."""
    trades = [broker_trade(symbol="AAPL", realised=-200.0) for _ in range(2)]
    patch_broker(monkeypatch, trades)

    assert "AAPL" not in at.get_auto_blacklist()


def test_blacklist_is_persisted_for_inspection(monkeypatch, isolated):
    """`auto_blacklist.json` is still written on every call."""
    trades = [broker_trade(symbol="AAPL", realised=-200.0) for _ in range(3)]
    patch_broker(monkeypatch, trades)

    at.get_auto_blacklist()

    persisted = json.loads(isolated["blacklist_file"].read_text())
    assert persisted["blacklist"] == ["AAPL"]
    assert persisted["source"] == "broker"
    assert "generated" in persisted


# --------------------------------------------------------------------------
# the broker-backed Kelly
# --------------------------------------------------------------------------
def test_kelly_uses_the_brokers_win_rate_and_payoff(monkeypatch, isolated):
    """Kelly is computed from the broker's n / wr / avg win / avg loss.

    50 broker trades, 26 wins and 24 losses of $10 each:
        p = 0.52, b = 10/10 = 1
        kelly = (0.52 * 1 - 0.48) / 1 = 0.04
        half-Kelly = 0.02  (under the 3% cap)
    """
    trades = [broker_trade(symbol="TEST", realised=10.0) for _ in range(26)]
    trades += [broker_trade(symbol="TEST", realised=-10.0) for _ in range(24)]
    patch_broker(monkeypatch, trades)

    assert at.kelly_position_pct("TEST") == pytest.approx(0.02)


def test_kelly_ignores_the_stale_stats_file(monkeypatch, isolated):
    """`learned_stats.json` must not size a position.

    The stale book has TEST at n=2 -> the old code returned the 1%
    default. The broker's book says 0.02.
    """
    stale = {
        "total_trades": 79, "winning_trades": 31, "losing_trades": 48,
        "total_pnl": -6563.35,
        "symbol_stats": {
            "TEST": {"total": 2, "wins": 1, "losses": 1, "pnl": -5.0},
        },
    }
    isolated["stats"].write_text(json.dumps(stale))
    trades = [broker_trade(symbol="TEST", realised=10.0) for _ in range(26)]
    trades += [broker_trade(symbol="TEST", realised=-10.0) for _ in range(24)]
    patch_broker(monkeypatch, trades)

    assert at.kelly_position_pct("TEST") == pytest.approx(0.02)


def test_kelly_negative_edge_is_a_minimal_probe(monkeypatch, isolated):
    """A broker book with no wins -> the 0.5% minimal probe."""
    trades = [broker_trade(symbol="AAPL", realised=-100.0) for _ in range(5)]
    patch_broker(monkeypatch, trades)

    assert at.kelly_position_pct("AAPL") == 0.005


def test_kelly_unknown_symbol_is_the_one_percent_default(monkeypatch, isolated):
    """A symbol with no broker history -> the 1% default (not a block)."""
    trades = [broker_trade(symbol="AAPL", realised=100.0) for _ in range(5)]
    patch_broker(monkeypatch, trades)

    assert at.kelly_position_pct("NOT_IN_THE_BOOK") == 0.01


def test_kelly_is_capped_at_three_percent(monkeypatch, isolated):
    """Half-Kelly stays capped at 3%."""
    trades = [broker_trade(symbol="TEST", realised=100.0) for _ in range(40)]
    trades += [broker_trade(symbol="TEST", realised=-10.0) for _ in range(5)]
    patch_broker(monkeypatch, trades)

    assert at.kelly_position_pct("TEST") == 0.03


# --------------------------------------------------------------------------
# conservative degradation
# --------------------------------------------------------------------------
def test_missing_broker_artifact_yields_an_empty_blacklist(monkeypatch,
                                                            isolated):
    """No broker artifact -> an EMPTY blacklist (nothing is blocked).

    A missing artifact must never silently block a trade.
    """
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [], {}, {"ok": False, "error": "no broker ledger artifact"}))
    # A journal that WOULD have blacklisted things, to prove it is not used.
    isolated["journal"].write_text(json.dumps([
        journal_entry(symbol="SLV", pnl=-900.0, closed=True),
    ]))

    assert at.get_auto_blacklist() == set()


def test_missing_broker_artifact_yields_a_conservative_probe_size(monkeypatch,
                                                                   isolated):
    """No broker artifact -> the conservative 0.5% probe, never a size
    derived from the stale journal."""
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [], {}, {"ok": False, "error": "no broker ledger artifact"}))
    isolated["journal"].write_text(json.dumps([
        journal_entry(symbol="SLV", pnl=5000.0, closed=True),
    ]))

    assert at.kelly_position_pct("SLV") == 0.005


def test_absent_broker_files_do_not_take_the_bot_down(monkeypatch, isolated):
    """Point the ledger at files that do not exist -> no exception.

    This exercises the REAL read path (broker_view -> broker_ledger ->
    a missing file), not a stub. `load_view()` binds its path defaults
    at import time, so the paths are forced through the real function.
    """
    missing = str(isolated["tmp"] / "nope")
    real_load_view = bv.load_view

    def load_view_missing(*a, **k):
        return real_load_view(fills_path=f"{missing}_fills.json",
                              trades_path=f"{missing}_trades.json",
                              last_path=f"{missing}_last.json",
                              journal_path=str(isolated["journal"]))

    monkeypatch.setattr(bv, "load_view", load_view_missing)
    isolated["journal"].write_text(json.dumps([
        journal_entry(symbol="SLV", pnl=-900.0, closed=True),
    ]))

    # The real read path reports "no broker ledger artifact" ...
    _trades, _positions, summary = real_load_view(
        fills_path=f"{missing}_fills.json",
        trades_path=f"{missing}_trades.json",
        last_path=f"{missing}_last.json",
        journal_path=str(isolated["journal"]))
    assert summary.get("ok") is False

    # ... and the BUY path degrades conservatively instead of failing.
    assert at.get_auto_blacklist() == set()
    assert at.kelly_position_pct("SLV") == 0.005


def test_broken_broker_view_never_raises(monkeypatch, isolated):
    """A broker view that explodes degrades to the conservative default."""
    monkeypatch.setattr(bv, "load_view",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    assert at.get_auto_blacklist() == set()
    assert at.kelly_position_pct("AAPL") == 0.005


def test_broker_symbol_stats_failure_degrades_safely(monkeypatch, isolated):
    """Even a failure inside the stats helper degrades safely."""
    monkeypatch.setattr(at, "broker_symbol_stats",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    assert at.get_auto_blacklist() == set()
    assert at.kelly_position_pct("AAPL") == 0.005


def test_journal_fallback_is_never_used_as_broker_truth(monkeypatch, isolated):
    """`broker_symbol_stats()` returns {} when only the journal is there.

    The journal fallback inside `learning.load_trades()` is the stale
    book this change exists to replace, so it must not leak into the
    per-symbol numbers.
    """
    monkeypatch.setattr(bv, "load_view", lambda *a, **k: (
        [], {}, {"ok": False, "error": "no broker ledger artifact"}))
    isolated["journal"].write_text(json.dumps([
        journal_entry(symbol="SLV", pnl=-900.0, closed=True),
    ]))

    assert learning.broker_symbol_stats() == {}
    assert learning.LAST_LEDGER.get("symbol_stats_ok") is False


# --------------------------------------------------------------------------
# the write path: the raw journal is never touched
# --------------------------------------------------------------------------
def test_blacklist_and_kelly_never_write_to_the_raw_journal(monkeypatch,
                                                             isolated):
    """Calling the BUY-path consumers must not modify the raw journal."""
    original = json.dumps([journal_entry(symbol="AAPL")])
    isolated["journal"].write_text(original)
    before = md5(isolated["journal"])
    trades = [broker_trade(symbol="AAPL", realised=-200.0) for _ in range(3)]
    trades += [broker_trade(symbol="SLV", realised=1000.0) for _ in range(3)]
    patch_broker(monkeypatch, trades)

    at.get_auto_blacklist()
    at.kelly_position_pct("AAPL")
    at.kelly_position_pct("SLV")

    assert md5(isolated["journal"]) == before
    assert json.loads(isolated["journal"].read_text()) == json.loads(original)


def test_save_journal_still_refuses_a_broker_row(isolated):
    """The write path refusal survives: a broker row is never written."""
    original = json.dumps([journal_entry(symbol="AAPL")])
    isolated["journal"].write_text(original)
    before = md5(isolated["journal"])

    with pytest.raises(ValueError):
        learning.save_journal([broker_trade()])

    assert md5(isolated["journal"]) == before
    assert json.loads(isolated["journal"].read_text()) == json.loads(original)


def test_save_journal_still_refuses_a_reconciled_row(isolated):
    """A reconciled journal row is refused too."""
    original = json.dumps([journal_entry(symbol="AAPL")])
    isolated["journal"].write_text(original)
    before = md5(isolated["journal"])

    with pytest.raises(ValueError):
        learning.save_journal([journal_entry(pnl_source="recomputed_from_fills",
                                             open_qty=0.0, exit_leg_rows=[3])])

    assert md5(isolated["journal"]) == before


# --------------------------------------------------------------------------
# the live decision path still ties to the broker
# --------------------------------------------------------------------------
def test_live_broker_view_and_its_identities_hold():
    """The LIVE ledger's identities hold, whatever the current numbers.

    These are the properties the whole chain rests on, so they are
    asserted against the real artifacts:
      * realised FIFO == cash P&L + open-lot cost basis
      * cash P&L + fees == net cash P&L
      * the derived open position matches the broker's
    """
    trades, positions, summary = bv.load_view()

    assert summary.get("ok") is True, summary
    realised = round(summary["cash_pnl"] + summary["open_lot_cost_basis"], 2)
    assert abs(realised - summary["realised_pnl"]) < 0.01
    assert abs(round(summary["cash_pnl"] + summary["fees"], 2)
               - summary["net_cash_pnl"]) < 0.01
    assert summary.get("open_positions_match") is True
    assert bv.realised_pnl(trades) == summary["realised_pnl"]


def test_live_gate_is_a_sane_threshold():
    """The BUY gate is one of the thresholds the function can return.

    `get_optimal_confidence()` returns 35 (the default) or a threshold
    from 30..55 in steps of 5. The live value is 50 today.
    """
    gate = learning.get_optimal_confidence()
    assert gate in (35, 40, 45, 50, 55)
    assert gate == 50


def test_live_broker_book_is_not_the_stale_book():
    """The broker's P&L and the raw journal's must not agree.

    The stale journal says about -$6.5K; the broker says about +$39K.
    If these ever agreed, the whole premise of this change would be
    wrong.
    """
    trades, _positions, summary = bv.load_view()
    broker_pnl = summary["realised_pnl"]
    journal_pnl = sum(float(r.get("pnl") or 0.0)
                       for r in learning.load_raw_journal()
                       if isinstance(r, dict))
    assert abs(broker_pnl - journal_pnl) > 1000
