#!/usr/bin/env python3
"""test_evolution_broker_truth.py — evolution.py must read the BROKER's book.

2026-11-23 (EVOLUTION_HANDOFF.md). `evolution.py` was the LAST consumer
still reading the STALE raw book (79 trades / -$6,563 / a `null` win
rate) while the broker's book is 223 closed exit-orders / +$39,175.77 /
a 61.43% win rate.

That is not a report problem: `auto_trade.py:2253` runs
`_evo.run_evolution(verbose=True)` once a day after the close and
evolution.py WRITES `symbol_confidence.json`, `symbol_position.json`,
`time_blocklist.json` and `disabled_features.json`, which
`auto_trade.py:2341` / `auto_trade.py:2618` then use to FILTER live
BUY decisions. A stale number here blocks or un-blocks real money.

These tests are OFFLINE: every broker view is a SYNTHETIC fixture, the
live Alpaca API is never called and every file the module writes is
redirected into a tmp dir.

The two LIVE-BOOK tests at the bottom are the exception: they compare the
runtime's view with the BROKER's own book, read live with read-only GETs
(see live_book_truth.py). They skip cleanly when the broker is unreachable.

2026-11-23: those two tests asserted a RECORDED snapshot of the broker's
book (223 closed exit-orders, +$39,175.77). ABBV was sold on 2026-11-23,
so the broker's book is now 224 exit-orders and the recorded numbers were
a false expectation. The expectations are now derived from the broker at
run time instead.

Run:
    venv/bin/python3 -m pytest test_evolution_broker_truth.py -q
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import learning      # noqa: E402
import evolution     # noqa: E402
import live_book_truth as lbt  # noqa: E402


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------
def broker_trade(symbol="AAPL", realised=100.0, confidence=50,
                 reasons=None, hour_utc=15, day="2026-11-20",
                 entry_day=None):
    """One broker-derived trade, in the shape `learning.load_trades()` emits.

    `hour_utc` is the hour of the exit stamp in naive UTC; the gate
    compares against US Eastern hours, so the conversion is part of what
    these tests pin down.
    """
    exit_ts = f"{day}T{hour_utc:02d}:30:00"
    entry_ts = f"{entry_day or day}T{hour_utc - 1:02d}:30:00"
    return {
        "symbol": symbol,
        "qty": 10.0,
        "pnl": realised,
        "realised_pnl": realised,
        "closed": True,
        "timestamp": exit_ts,
        "entry_timestamp": entry_ts,
        "exit_timestamp": exit_ts,
        "confidence": confidence,
        "signal": "BUY",
        "reasons": list(reasons if reasons is not None else ["RSI"]),
        "source": "broker_ledger",
    }


def journal_row(symbol="AAPL", pnl=0.0, closed=True, reasons=None,
                timestamp="2026-11-20T15:00:00", exit_reason=None):
    """One RAW journal row, in the shape `record_trade()` writes."""
    return {
        "timestamp": timestamp,
        "type": "BUY",
        "symbol": symbol,
        "qty": 10,
        "price": 100.0,
        "signal": "BUY",
        "confidence": 50,
        "reasons": list(reasons if reasons is not None else ["RSI"]),
        "pnl": pnl,
        "closed": closed,
        "exit_reason": exit_reason,
    }


def symbol_stats_from(trades):
    """The same per-symbol shape `learning.broker_symbol_stats()` returns."""
    buckets = {}
    for t in trades:
        b = buckets.setdefault(t["symbol"],
                                {"n": 0, "wins": 0, "losses": 0, "flat": 0,
                                 "pnl": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
                                 "max_loss": 0.0})
        pnl = float(t["pnl"])
        b["n"] += 1
        b["pnl"] += pnl
        if pnl > 0:
            b["wins"] += 1
            b["avg_win"] += pnl
        elif pnl < 0:
            b["losses"] += 1
            b["avg_loss"] += abs(pnl)
            b["max_loss"] = max(b["max_loss"], abs(pnl))
    for b in buckets.values():
        b["win_rate"] = b["wins"] / b["n"] if b["n"] else 0.0
        b["avg_win"] = b["avg_win"] / b["wins"] if b["wins"] else 0.0
        b["avg_loss"] = b["avg_loss"] / b["losses"] if b["losses"] else 0.0
    return buckets


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point every file evolution.py writes at a temp dir.

    The four tuning artifacts, the evolution log AND the raw journal are
    redirected, so the test can never write to the live tree.

    The persisted blacklist is redirected too. `auto_trade.get_auto_blacklist()`
    WRITES its result to a live path (`auto_trade.py:1156`), and
    `evolution.live_tradable_universe()` reaches the real `auto_trade`
    module to ask for it -- so the suite used to overwrite the LIVE
    `auto_blacklist.json` with a SYNTHETIC-fixture list (measured:
    `["AAPL"]`, while the broker truth is 22 names). The artifact is a
    record of what the bot actually gates on, so leaving a fixture's value
    in it misleads the next reader (it misled one).
    """
    paths = {
        "confidence": tmp_path / "symbol_confidence.json",
        "position": tmp_path / "symbol_position.json",
        "time": tmp_path / "time_blocklist.json",
        "features": tmp_path / "disabled_features.json",
        "log": tmp_path / "evolution.json",
        "journal": tmp_path / "trade_journal.json",
        "blacklist": tmp_path / "auto_blacklist.json",
    }
    paths["journal"].write_text("[]")
    monkeypatch.setattr(evolution, "SYMBOL_CONFIDENCE_FILE", str(paths["confidence"]))
    monkeypatch.setattr(evolution, "SYMBOL_POSITION_FILE", str(paths["position"]))
    monkeypatch.setattr(evolution, "TIME_BLOCKLIST_FILE", str(paths["time"]))
    monkeypatch.setattr(evolution, "DISABLED_FEATURES_FILE", str(paths["features"]))
    monkeypatch.setattr(evolution, "EVOLUTION_LOG", str(paths["log"]))
    monkeypatch.setattr(learning, "JOURNAL_FILE", str(paths["journal"]))

    # Redirect the persisted blacklist WITHOUT changing the import timing of
    # `auto_trade`: the module must still be imported lazily, inside the test
    # body, AFTER the test patches `learning.broker_symbol_stats` -- that
    # patch is what makes the module bind the fixture's broker view instead
    # of the real one. Importing it here would silently swap the broker
    # fixture for the live book and change what these tests assert.
    real_module = evolution._auto_trade_module

    def redirected_module():
        mod = real_module()
        if mod is None:
            return None
        try:
            monkeypatch.setattr(mod, "AUTO_BLACKLIST_FILE", str(paths["blacklist"]))
        except (AttributeError, TypeError):
            pass
        return mod

    monkeypatch.setattr(evolution, "_auto_trade_module", redirected_module)
    return paths


def patch_broker(monkeypatch, trades, journal=None):
    """Make `learning.load_trades()` / `broker_symbol_stats()` see `trades`."""
    monkeypatch.setattr(learning, "load_trades", lambda: list(trades))
    monkeypatch.setattr(learning, "broker_symbol_stats",
                        lambda: symbol_stats_from(trades))
    rows = list(journal or [])
    monkeypatch.setattr(learning, "load_journal", lambda: list(rows))


# --------------------------------------------------------------------------
# 1. the broker's book is the evidence
# --------------------------------------------------------------------------
def test_position_sizing_uses_the_broker_win_rate(monkeypatch, isolated):
    """The broker's win rate decides the multiplier, not the journal's.

    SLV: 6 broker trades, 5 wins (+100 each), 1 loss (-100) -> WR 83% ->
    the 1.2x boost. The journal's stale rows for the same symbol say
    +900 / -100 on 2 trades, which would be a different table.
    """
    trades = [broker_trade(symbol="SLV", realised=100.0) for _ in range(5)]
    trades.append(broker_trade(symbol="SLV", realised=-100.0))
    journal = [journal_row(symbol="SLV", pnl=900.0),
               journal_row(symbol="SLV", pnl=-100.0)]
    patch_broker(monkeypatch, trades, journal)

    result = evolution.tune_position_sizing()

    assert "SLV" in result
    assert result["SLV"]["multiplier"] == 1.2
    assert result["SLV"]["win_rate"] == pytest.approx(83.3, abs=0.1)
    assert result["SLV"]["trades"] == 6          # the BROKER's count
    assert result["SLV"]["avg_pnl"] == pytest.approx(66.67, abs=0.01)

    written = json.loads(isolated["position"].read_text())
    assert written["SLV"]["multiplier"] == 1.2


def test_journal_pnl_never_reaches_the_tables(monkeypatch, isolated):
    """A journal that disagrees with the broker must not move the numbers.

    The broker says PFE lost money on 6 trades; the journal says it won.
    The evolution table must follow the broker.
    """
    trades = [broker_trade(symbol="PFE", realised=-100.0) for _ in range(6)]
    journal = [journal_row(symbol="PFE", pnl=+900.0) for _ in range(6)]
    patch_broker(monkeypatch, trades, journal)

    result = evolution.tune_position_sizing()

    assert result["PFE"]["win_rate"] == 0.0
    assert result["PFE"]["avg_pnl"] == pytest.approx(-100.0)
    # WR 0% -> 0.0x, then halved for a negative average -> still 0.0
    assert result["PFE"]["multiplier"] == 0.0


def test_disabled_features_are_scored_on_the_brokers_pnl(monkeypatch, isolated):
    """The LIVE BUY GATE must be scored on the broker's realised P&L.

    `auto_trade.py:2618` filters live trade reasons through
    `disabled_features()`, so a feature is only disabled on broker-truth
    evidence.
    """
    trades = [broker_trade(symbol="AAPL", realised=-100.0,
                           reasons=["Trend: BULL"]) for _ in range(12)]
    journal = [journal_row(symbol="AAPL", pnl=+500.0,
                           reasons=["Trend: BULL"]) for _ in range(12)]
    patch_broker(monkeypatch, trades, journal)

    result = evolution.detect_disabled_features()

    assert result["disabled"] == ["Trend: BULL"]
    stats = result["feature_stats"]["Trend: BULL"]
    assert stats["total"] == 12
    assert stats["wins"] == 0
    assert stats["losses"] == 12
    assert stats["win_rate"] == 0.0

    written = json.loads(isolated["features"].read_text())
    assert written["disabled"] == ["Trend: BULL"]


def test_a_feature_below_the_observation_floor_is_not_disabled(monkeypatch,
                                                                isolated):
    """The gate stays conservative: < 10 broker-truth observations is not
    enough to switch a live feature off."""
    trades = [broker_trade(symbol="AAPL", realised=-100.0,
                           reasons=["Trend: BULL"]) for _ in range(9)]
    patch_broker(monkeypatch, trades)

    result = evolution.detect_disabled_features()

    assert result["disabled"] == []
    assert "Trend: BULL" not in result["feature_stats"]


def test_time_blocks_are_bucketed_in_eastern_hours(monkeypatch, isolated):
    """The gate compares `time_info['est_hour']` (US Eastern).

    The broker stamps naive UTC; a 15:30 UTC exit on 2026-11-20 is
    10:30 ET, so the trade belongs to hour 10, not 15.
    """
    trades = [broker_trade(symbol="AAPL", realised=-100.0, hour_utc=15)
              for _ in range(6)]
    patch_broker(monkeypatch, trades)

    result = evolution.tune_time_blocks()

    # The returned dict keys the hours as ints; the JSON file keys them
    # as strings (json.dump).
    assert 10 in result["by_hour"]
    assert 15 not in result["by_hour"]
    assert result["blocked_hours"] == [10]
    assert "10" in json.loads(isolated["time"].read_text())["by_hour"]


def test_a_trade_is_counted_once_per_hour_bucket(monkeypatch, isolated):
    """One broker exit ORDER is one trade.

    The raw journal counted a trade twice (once on its entry row, once on
    its exit leg), which inflated every hour bucket.
    """
    trades = [broker_trade(symbol="AAPL", realised=-100.0, hour_utc=15)
              for _ in range(6)]
    journal = [journal_row(symbol="AAPL", pnl=-100.0) for _ in range(12)]
    patch_broker(monkeypatch, trades, journal)

    result = evolution.tune_time_blocks()

    assert result["by_hour"][10]["trades"] == 6


def test_confidence_tuning_needs_evidence(monkeypatch, isolated):
    """A symbol with no confidence attribution gets NO threshold.

    The broker book only carries the journal's `confidence` for the
    trades whose journal row matched the broker's entry leg. A symbol
    that clears the trade-count gate but has no attribution must not be
    tuned (the old code emitted a bogus `win_rate: 0` entry for it).
    """
    trades = [broker_trade(symbol="AAPL", realised=100.0, confidence=None)
              for _ in range(12)]
    patch_broker(monkeypatch, trades)

    result = evolution.tune_symbol_confidence()

    assert result == {}
    assert json.loads(isolated["confidence"].read_text()) == {}


def test_confidence_tuning_uses_broker_wins(monkeypatch, isolated):
    """A threshold is only tuned when broker-truth trades evidence it.

    4 trades entered at confidence 50 (all winners) and 12 at confidence
    40 or below (all losers): the 45 bar wins 100% against the default
    35 bar's 25%, so the threshold is worth raising. (45, not 50: the
    original policy keeps the FIRST threshold that reaches the best win
    rate, so the bar is never raised further than it needs to be.)
    """
    trades = [broker_trade(symbol="AAPL", realised=100.0, confidence=50)
              for _ in range(4)]
    trades += [broker_trade(symbol="AAPL", realised=-100.0, confidence=40)
               for _ in range(8)]
    trades += [broker_trade(symbol="AAPL", realised=-100.0, confidence=10)
               for _ in range(4)]
    patch_broker(monkeypatch, trades)

    result = evolution.tune_symbol_confidence()

    assert result.get("AAPL", {}).get("threshold") == 45
    assert result["AAPL"]["win_rate"] == pytest.approx(100.0)
    assert result["AAPL"]["trades"] == 16


# --------------------------------------------------------------------------
# 2. a broker outage degrades conservatively
# --------------------------------------------------------------------------
def test_broker_outage_makes_no_tuning_change(monkeypatch, isolated):
    """No broker artifact -> NO tuning change at all.

    A missing artifact must never block a trade and never crash. The
    four tuning files are left EXACTLY as they were, so the live BUY
    gate keeps whatever it had.
    """
    for name in ("confidence", "position", "time", "features"):
        isolated[name].write_text(json.dumps({"sentinel": name}))

    monkeypatch.setattr(learning, "load_trades", lambda: [])
    monkeypatch.setattr(learning, "broker_symbol_stats", lambda: {})
    monkeypatch.setattr(learning, "load_journal",
                        lambda: [journal_row(symbol="AAPL", pnl=-100.0)])

    results = evolution.run_evolution(verbose=False)

    assert results["degraded"] is True
    assert results["source"] == "journal_fallback"
    assert results["symbol_confidence"] == {}
    assert results["position_sizing"] == {}
    assert results["disabled_features"]["disabled"] == []
    assert results["time_blocks"]["blocked_hours"] == []

    for name in ("confidence", "position", "time", "features"):
        assert json.loads(isolated[name].read_text()) == {"sentinel": name}, \
            f"{name} was rewritten on a broker outage"


def test_broker_outage_never_disables_a_feature(monkeypatch, isolated):
    """The live gate must not be tightened by a degraded read."""
    monkeypatch.setattr(learning, "load_trades", lambda: [])
    monkeypatch.setattr(learning, "broker_symbol_stats", lambda: {})
    monkeypatch.setattr(learning, "load_journal", lambda: [
        journal_row(symbol="AAPL", pnl=-100.0, reasons=["Trend: BULL"])
        for _ in range(40)
    ])

    result = evolution.detect_disabled_features()

    assert result["disabled"] == []


def test_broker_outage_does_not_crash(monkeypatch, isolated):
    """A broken broker reader must not take the bot down."""
    def boom():
        raise RuntimeError("broker artifact unreadable")

    monkeypatch.setattr(learning, "load_trades", boom)
    monkeypatch.setattr(learning, "broker_symbol_stats", boom)
    monkeypatch.setattr(learning, "load_journal", boom)

    results = evolution.run_evolution(verbose=False)

    assert results["degraded"] is True
    assert results["position_sizing"] == {}


def test_journal_only_rows_are_not_broker_truth(monkeypatch, isolated):
    """`learning.load_trades()`'s own journal fallback is the STALE book.

    `broker_symbol_stats()` returns {} for it, and evolution must treat
    that as "broker unavailable" -- not as a smaller book to tune on.
    """
    monkeypatch.setattr(learning, "load_trades", lambda: [
        journal_row(symbol="AAPL", pnl=100.0),
        journal_row(symbol="AAPL", pnl=100.0),
    ])
    monkeypatch.setattr(learning, "broker_symbol_stats", lambda: {})
    monkeypatch.setattr(learning, "load_journal", lambda: [
        journal_row(symbol="AAPL", pnl=100.0),
        journal_row(symbol="AAPL", pnl=100.0),
    ])

    results = evolution.run_evolution(verbose=False)

    assert results["degraded"] is True
    assert results["position_sizing"] == {}


# --------------------------------------------------------------------------
# 3. the live book really is the broker's
# --------------------------------------------------------------------------
def _live_book_expectation():
    """The BROKER's closed book, live, at the artifact's own horizon.

    The runtime reads the generated ledger artifact (broker_fills.json),
    which is refreshed on its own schedule. The broker's book may be
    ahead of that artifact by the trades that happened since the last
    refresh, so the expectation is the broker's book AS OF the artifact's
    last fill: the artifact must be a faithful copy of the broker's
    execution ledger, never a stale or invented book.

    Returns (live_book_rows, horizon) or None when the broker or the
    artifact is unavailable.
    """
    snap = lbt.snapshot()
    if snap is None:
        return None
    artifact = lbt.artifact_fills()
    if not artifact:
        return None
    upto = lbt.horizon(artifact)
    rows, _positions = lbt.closed_book(lbt.truncate(snap["fills"], upto))
    return rows, upto


def test_live_book_is_the_brokers_book():
    """The live artifacts must agree with the broker, not the stale book.

    This is the identity the whole rewiring exists for: the broker's
    closed exit-orders, their realised P&L and their win rate -- read
    LIVE (read-only Alpaca GETs), never from a recorded snapshot.
    """
    expectation = _live_book_expectation()
    if expectation is None:
        pytest.skip("broker or broker ledger artifact not available")
    live_rows, _horizon = expectation
    live = lbt.book_stats(live_rows)

    trades = learning.load_trades()
    broker = [t for t in trades
              if t.get("source") == "broker_ledger" and t.get("closed")]
    if not broker:
        pytest.skip("broker artifact not available")
    view = lbt.book_stats(broker)

    # The artifact's book IS the broker's book: same trades, same money.
    assert view["count"] == live["count"]
    assert view["pnl"] == pytest.approx(live["pnl"], abs=0.01)
    assert view["win_rate"] == pytest.approx(live["win_rate"], abs=1e-6)
    # A sanity floor, so a broken aggregation cannot pass by agreeing
    # with a broken expectation.
    assert 40.0 < (view["win_rate"] * 100) < 80.0

    # Per symbol, the broker's numbers are the numbers that get tuned.
    assert set(view["symbol_stats"]) == set(live["symbol_stats"])
    for symbol, expected in live["symbol_stats"].items():
        got = view["symbol_stats"][symbol]
        assert got["n"] == expected["n"]
        assert got["wins"] == expected["wins"]
        assert got["losses"] == expected["losses"]
        assert got["pnl"] == pytest.approx(expected["pnl"], abs=0.01)

    stats = learning.broker_symbol_stats()
    assert sum(s["n"] for s in stats.values()) == live["count"]
    for symbol, expected in live["symbol_stats"].items():
        assert stats[symbol]["n"] == expected["n"]
        assert stats[symbol]["pnl"] == pytest.approx(expected["pnl"], abs=0.01)

    # ...and it is NOT the journal's stale book.
    import journal_matcher as jm
    _out, journal_summary = jm.reconcile(learning.load_raw_journal())
    assert round(view["pnl"], 2) != round(journal_summary["realised_pnl_total"], 2), \
        "the artifact is the journal's stale book, not the broker's"


def test_evolution_sees_the_broker_book_end_to_end():
    """A full pass over the live book must report the broker's numbers."""
    truth = evolution.load_truth()
    if not truth["broker"]:
        pytest.skip("broker artifact not available")

    expectation = _live_book_expectation()
    if expectation is None:
        pytest.skip("broker or broker ledger artifact not available")
    live_rows, _horizon = expectation
    live = lbt.book_stats(live_rows)

    assert truth["source"] == "broker_ledger"
    assert len(truth["trades"]) == live["count"]
    assert round(sum(float(t.get("pnl") or 0) for t in truth["trades"]), 2) \
        == pytest.approx(live["pnl"], abs=0.01)
