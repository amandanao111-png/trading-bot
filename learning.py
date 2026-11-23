#!/usr/bin/env python3
"""
Trading Bot Learning Module
Self-learning and evolution system
"""

import json
import os
import sys
from datetime import datetime, timedelta
from collections import defaultdict

JOURNAL_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/trade_journal.json"
STATS_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/learned_stats.json"

# broker_view / journal_matcher live next to this file. Put this directory on
# the path so the broker-derived read works no matter the working directory.
TB = os.path.dirname(os.path.abspath(__file__))
if TB not in sys.path:
    sys.path.insert(0, TB)

# Diagnostics for the last broker-ledger read (ok / error / source).
LAST_LEDGER = {}

# Keys that only ever appear on a BROKER-derived or RECONCILED row. A row
# carrying any of them is NOT a raw journal row and must never be written
# back into trade_journal.json -- `save_journal()` refuses them.
FOREIGN_ROW_KEYS = frozenset({
    # broker_view / broker_ledger
    "realised_pnl", "entry_order_id", "exit_order_id", "exit_fill_id",
    "journal_matched", "journal_entry_row", "journal_exit_row",
    "entry_signal", "legs", "entry_timestamp", "exit_timestamp",
    # journal_matcher (reconciled journal rows)
    "pnl_source", "open_qty", "exit_leg_rows", "matched_entry_row",
    "matched_qty", "unmatched_exit", "unmatched_reason", "exit_pnl",
    "exit_qty", "entry_price_source", "exit_price_source", "marker_reason",
})


def _num(value, default=0.0):
    """float(value) that never raises."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_foreign_row(row):
    """True for a broker-derived or reconciled row (never a raw journal row)."""
    if not isinstance(row, dict):
        return True
    if row.get("source") == "broker_fill":
        return True
    return bool(FOREIGN_ROW_KEYS.intersection(row.keys()))


def load_raw_journal():
    """Load the RAW trade journal -- the only writable form of the journal.

    The journal is the ONLY source of `signal` / `confidence` / `reasons`
    and the only form that may ever be written back to disk. The
    broker-derived truth lives in `load_trades()`; mixing the two would
    corrupt the journal (and the journal is the live writer's only record
    of what this bot process decided).
    """
    if os.path.exists(JOURNAL_FILE):
        try:
            with open(JOURNAL_FILE, 'r') as f:
                rows = json.load(f)
            if isinstance(rows, list):
                return rows
        except Exception:
            pass
    return []


def load_journal():
    """Load the trade journal as raw rows.

    Kept as the public raw accessor for the consumers that need the
    journal's own rows (`evolution.py`, `auto_trade.py`). The BROKER-derived
    truth -- the source of quantity, price, realised P&L, position and
    notional -- is `load_trades()`.
    """
    return load_raw_journal()


def _is_phantom_row(row):
    """True for cleanup/phantom rows: evidence, never a trade.

    Mirrors `journal_matcher.is_phantom` so the raw-journal fallback
    agrees with the reconciled view (the raw journal holds 9 phantom
    BUY rows that the matcher classifies out).
    """
    if not isinstance(row, dict):
        return False
    if str(row.get("exit_reason") or "").upper().startswith("CLEANUP"):
        return True
    return "cleanup_note" in row


def _entry_trades(rows, source):
    """Journal ENTRY rows -> the common trade shape (one row per trade).

    Only closed BUY entries with a quantity count: they are the journal's
    one-row-per-trade view. An exit leg is the SAME trade counted twice,
    and a phantom cleanup row is not a trade at all.
    """
    trades = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("type") or "").upper() != "BUY":
            continue
        if not row.get("closed"):
            continue
        if _num(row.get("qty")) <= 0:
            continue
        if _is_phantom_row(row):
            continue
        trades.append({
            "symbol": row.get("symbol"),
            "qty": _num(row.get("qty")),
            "pnl": _num(row.get("pnl")),
            "closed": True,
            "timestamp": row.get("timestamp"),
            "confidence": row.get("confidence"),
            "signal": row.get("exit_reason") or row.get("signal") or "unknown",
            "reasons": row.get("reasons") or [],
            "source": source,
        })
    return trades


def _broker_trades(trades):
    """Broker-derived trades -> the common trade shape.

    The broker owns quantity, price and realised P&L. The journal owns
    `signal` / `confidence` / `reasons`, which arrive via the LEFT JOIN in
    broker_view. Journal-only fields never overwrite broker numbers and
    broker numbers are never overwritten by journal numbers.
    """
    out = []
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        out.append({
            "symbol": trade.get("symbol"),
            "qty": _num(trade.get("qty")),
            "pnl": _num(trade.get("realised_pnl", trade.get("pnl"))),
            "closed": bool(trade.get("closed")),
            "timestamp": trade.get("timestamp") or trade.get("exit_timestamp"),
            # 2026-11-23 (EVOLUTION_HANDOFF.md): the broker's OWN entry and
            # exit stamps, carried through additively so a consumer can
            # measure hold time from broker truth. `timestamp` above is the
            # exit stamp; these two are the pair. Purely additive -- no
            # existing key changes meaning, and the write path
            # (`record_trade` / `save_journal`) is untouched.
            "entry_timestamp": trade.get("entry_timestamp"),
            "exit_timestamp": trade.get("exit_timestamp"),
            "confidence": trade.get("confidence"),
            "signal": trade.get("signal") or "unknown",
            "reasons": trade.get("reasons") or [],
            "source": "broker_ledger",
        })
    return out


def _journal_trades():
    """Fallback read: the reconciled journal, then the raw journal."""
    global LAST_LEDGER
    rows = load_raw_journal()
    try:
        import journal_matcher as jm
    except Exception as exc:
        LAST_LEDGER = dict(LAST_LEDGER or {})
        LAST_LEDGER.update({"reconciled": False, "error": repr(exc)})
        return _entry_trades(rows, "raw_journal")
    try:
        out, summary = jm.reconciled_view(rows)
        trades = _entry_trades(out, "reconciled_journal")
        if trades:
            LAST_LEDGER = dict(LAST_LEDGER or {})
            LAST_LEDGER.update({"reconciled": True, "reconcile": summary})
            return trades
    except Exception as exc:
        LAST_LEDGER = dict(LAST_LEDGER or {})
        LAST_LEDGER.update({"reconciled": False, "error": repr(exc)})
    return _entry_trades(rows, "raw_journal")


def load_trades():
    """The BROKER-derived trade list, computed at READ TIME.

    2026-11-22 (Step 4 of JOURNAL_COVERAGE_AUDIT.md): this module is in
    the LIVE runtime path -- `auto_trade.py` imports it and calls
    `get_optimal_confidence()` to gate every BUY. That threshold was
    computed from the RAW journal, whose realised P&L is wrong (-$6,226
    against the broker's +$39,176) and whose exit legs double-counted
    every trade.

    Order of preference:
      1. `broker_view.load_view()` -- one trade per exit ORDER, broker
         quantity/price/realised P&L, journal signal attribution LEFT
         JOINed onto it. Rebuilt on every read (live, not a snapshot).
      2. the RECONCILED journal (`journal_matcher.reconciled_view`).
      3. the RAW journal's closed entries (last resort).

    Never raises: a missing ledger must never stop the bot from trading.
    `LAST_LEDGER` carries the diagnostics of the last read.
    """
    global LAST_LEDGER
    try:
        import broker_view as bv
    except Exception as exc:
        LAST_LEDGER = {"ok": False, "error": repr(exc)}
        return _journal_trades()
    try:
        trades, _positions, summary = bv.load_view()
    except Exception as exc:
        LAST_LEDGER = {"ok": False, "error": repr(exc)}
        return _journal_trades()
    if not trades:
        LAST_LEDGER = dict(summary or {})
        LAST_LEDGER.setdefault("ok", False)
        return _journal_trades()
    LAST_LEDGER = dict(summary or {})
    return _broker_trades(trades)


def broker_symbol_stats():
    """Per-symbol performance stats, from the BROKER view only.

    2026-11-23 (BLACKLIST_KELLY_HANDOFF.md): this is the ONE definition
    of broker truth for the per-symbol numbers. `auto_trade.py` calls
    this instead of importing `broker_view` itself, so the broker's
    P&L is read in exactly one place.

    Why it exists: the LIVE BUY path had two consumers that were still
    reading the STALE book -- `auto_trade.get_auto_blacklist()` (which
    skips a symbol's entries entirely) and `auto_trade.kelly_position_pct()`
    (which sizes EVERY live BUY). Both read `learned_stats.json`, a
    running tally of the RAW journal: 79 trades, -$6,563 of P&L and a
    `null` win rate. The broker's book is 223 closed exit-orders,
    +$39,175.77 and a 61.71% win rate.

    The broker owns quantity, price and realised P&L; the journal owns
    `signal` / `confidence` / `reasons`. This function only ever reads
    the broker's numbers -- it never writes anything back.

    Returns a dict: symbol -> {
        "n", "wins", "losses", "flat", "pnl", "win_rate",
        "avg_win", "avg_loss", "max_loss",
    }

    Returns {} when the broker view is unavailable. The caller MUST
    then degrade conservatively (empty blacklist, probe-sized entries)
    rather than size or block on the stale journal -- a missing
    artifact must never silently block a trade and must never take the
    bot down. `LAST_LEDGER` carries the diagnostics of the last read.
    """
    global LAST_LEDGER
    try:
        trades = load_trades()
    except Exception as exc:
        LAST_LEDGER = dict(LAST_LEDGER or {})
        LAST_LEDGER.update({"symbol_stats_ok": False,
                             "symbol_stats_error": repr(exc)})
        return {}

    # Only BROKER-derived rows count. `load_trades()` falls back to the
    # reconciled / raw journal when the ledger artifact is missing, and
    # that fallback is exactly the stale book this function exists to
    # replace -- so it is excluded rather than silently used.
    broker_trades = [t for t in trades
                     if isinstance(t, dict)
                     and t.get("source") == "broker_ledger"
                     and t.get("closed")]
    if not broker_trades:
        LAST_LEDGER = dict(LAST_LEDGER or {})
        LAST_LEDGER.update({"symbol_stats_ok": False,
                             "symbol_stats_error": "no broker trades"})
        return {}

    buckets = defaultdict(lambda: {"n": 0, "wins": 0, "losses": 0, "flat": 0,
                                   "pnl": 0.0, "win_sum": 0.0,
                                   "loss_sum": 0.0, "max_loss": 0.0})
    for trade in broker_trades:
        symbol = trade.get("symbol")
        if not symbol:
            continue
        pnl = _num(trade.get("pnl"))
        bucket = buckets[symbol]
        bucket["n"] += 1
        bucket["pnl"] += pnl
        if pnl > 0:
            bucket["wins"] += 1
            bucket["win_sum"] += pnl
        elif pnl < 0:
            bucket["losses"] += 1
            bucket["loss_sum"] += abs(pnl)
            if abs(pnl) > bucket["max_loss"]:
                bucket["max_loss"] = abs(pnl)
        else:
            bucket["flat"] += 1

    stats = {}
    for symbol, bucket in buckets.items():
        n = bucket["n"]
        stats[symbol] = {
            "n": n,
            "wins": bucket["wins"],
            "losses": bucket["losses"],
            "flat": bucket["flat"],
            "pnl": round(bucket["pnl"], 6),
            "win_rate": (bucket["wins"] / n) if n else 0.0,
            "avg_win": (bucket["win_sum"] / bucket["wins"]) if bucket["wins"] else 0.0,
            "avg_loss": (bucket["loss_sum"] / bucket["losses"]) if bucket["losses"] else 0.0,
            "max_loss": round(bucket["max_loss"], 6),
        }

    LAST_LEDGER = dict(LAST_LEDGER or {})
    LAST_LEDGER.update({
        "symbol_stats_ok": True,
        "symbol_stats_symbols": len(stats),
        "symbol_stats_trades": sum(s["n"] for s in stats.values()),
    })
    return stats


def save_journal(journal):
    """Save the RAW trade journal.

    Only raw journal rows may be written back. A broker-derived or
    reconciled row is REFUSED: writing one back would corrupt the
    journal, which is the live writer's record of what this bot decided.
    """
    rows = list(journal or [])
    for row in rows:
        if _is_foreign_row(row):
            keys = sorted(set(row.keys()) & FOREIGN_ROW_KEYS) \
                if isinstance(row, dict) else "not-a-row"
            raise ValueError(
                "refusing to write a non-raw journal row "
                f"(foreign keys: {keys})")
    with open(JOURNAL_FILE, 'w') as f:
        json.dump(rows, f, indent=2)


def load_stats():
    """Load learned statistics"""
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "total_pnl": 0,
        "signal_stats": defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0}),
        "symbol_stats": defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0}),
        "optimizations": []
    }


def save_stats(stats):
    """Save learned statistics"""
    with open(STATS_FILE, 'w') as f:
        json.dump(stats, f, indent=2)


def record_trade(trade_type, symbol, qty, price, signal, confidence, reasons, pnl=0):
    """Record a trade for learning.

    WRITE PATH: this reads and writes the RAW journal only. It must never
    touch the broker-derived view -- that would write broker rows (or
    reconciled rows) back into trade_journal.json and corrupt it.
    """
    journal = load_raw_journal()
    
    entry = {
        "timestamp": datetime.now().isoformat(),
        "type": trade_type,  # BUY or SELL
        "symbol": symbol,
        "qty": qty,
        "price": price,
        "signal": signal,
        "confidence": confidence,
        "reasons": reasons,
        "pnl": pnl,
        "closed": False
    }
    
    journal.append(entry)
    save_journal(journal)
    
    # Update stats
    stats = load_stats()
    stats["total_trades"] += 1
    
    if trade_type == "SELL":
        if pnl and pnl != 0:
            if pnl > 0:
                stats["winning_trades"] += 1
                win = True
            else:
                stats["losing_trades"] += 1
                win = False
            
            stats["total_pnl"] += pnl
            
            # Update symbol stats
            if symbol not in stats["symbol_stats"]:
                stats["symbol_stats"][symbol] = {"total": 0, "wins": 0, "losses": 0}
            stats["symbol_stats"][symbol]["total"] += 1
            if win:
                stats["symbol_stats"][symbol]["wins"] += 1
            else:
                stats["symbol_stats"][symbol]["losses"] += 1
            # === FIX: Track per-symbol P&L so auto-blacklist works ===
            stats["symbol_stats"][symbol]["pnl"] = stats["symbol_stats"][symbol].get("pnl", 0) + pnl

            # Update signal stats for each reason
            for reason in reasons:
                if reason not in stats["signal_stats"]:
                    stats["signal_stats"][reason] = {"total": 0, "wins": 0, "losses": 0}
                stats["signal_stats"][reason]["total"] += 1
                if win:
                    stats["signal_stats"][reason]["wins"] += 1
                else:
                    stats["signal_stats"][reason]["losses"] += 1
        
        # Mark journal entry as closed - find oldest open BUY for this symbol
        for j, je in enumerate(journal):
            if je.get("symbol") == symbol and je.get("type") == "BUY" and not je.get("closed", False):
                journal[j]["closed"] = True
                journal[j]["pnl"] = pnl if pnl else 0
                break  # Only close the oldest open position
        save_journal(journal)
    
    save_stats(stats)
    return stats


def _decided(trades):
    """Split trades into (wins, losses, breakeven) by BROKER P&L."""
    wins = [t for t in trades if (t.get("pnl") or 0) > 0]
    losses = [t for t in trades if (t.get("pnl") or 0) < 0]
    flat = [t for t in trades if (t.get("pnl") or 0) == 0]
    return wins, losses, flat


def _signal_buckets(trades):
    """Per-signal win rate, from the journal's signal attribution.

    The journal is the ONLY source of `signal`; the P&L inside each bucket
    is the BROKER's. Trades with no journal attribution (signal
    "unknown") are EXCLUDED: there is no signal to rank them by.
    """
    buckets = defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0, "pnl": 0.0})
    for t in trades:
        signal = t.get("signal")
        if not signal or signal == "unknown":
            continue
        bucket = buckets[signal]
        bucket["total"] += 1
        bucket["pnl"] += (t.get("pnl") or 0)
        if (t.get("pnl") or 0) > 0:
            bucket["wins"] += 1
        elif (t.get("pnl") or 0) < 0:
            bucket["losses"] += 1
    return buckets


def _symbol_buckets(trades):
    """Per-symbol win rate. The symbol comes from the broker's fills."""
    buckets = defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0, "pnl": 0.0})
    for t in trades:
        symbol = t.get("symbol")
        if not symbol:
            continue
        bucket = buckets[symbol]
        bucket["total"] += 1
        bucket["pnl"] += (t.get("pnl") or 0)
        if (t.get("pnl") or 0) > 0:
            bucket["wins"] += 1
        elif (t.get("pnl") or 0) < 0:
            bucket["losses"] += 1
    return buckets


def analyze_performance():
    """Analyze trading performance and suggest optimizations.

    2026-11-22 (Step 4 of JOURNAL_COVERAGE_AUDIT.md): the numbers come
    from the BROKER-derived trade view, not from `learned_stats.json`.
    `learned_stats.json` is a running tally of the RAW journal, so it
    inherits the journal's wrong P&L (-$6,563) and its phantom exit legs
    (a trade counted twice). The broker is the source of truth for
    quantity, price and realised P&L; the journal stays the only source
    of `signal` / `confidence` / `reasons`.
    """
    trades = load_trades()
    closed = [t for t in trades if t.get("closed")]
    
    if len(closed) < 5:
        return {
            "status": "learning",
            "message": "Not enough trades for analysis yet",
            "trades": len(closed)
        }
    
    wins, losses, flat = _decided(closed)
    total_closed = len(wins) + len(losses)
    win_rate = (len(wins) / total_closed * 100) if total_closed > 0 else 0
    total_pnl = round(sum((t.get("pnl") or 0) for t in closed), 2)
    
    # Find best/worst signals
    best_signal = None
    worst_signal = None
    best_rate = 0
    worst_rate = 100
    
    for signal, data in _signal_buckets(closed).items():
        if data["total"] >= 3:
            rate = data["wins"] / data["total"] * 100
            if rate > best_rate:
                best_rate = rate
                best_signal = signal
            if rate < worst_rate:
                worst_rate = rate
                worst_signal = signal
    
    # Find best/worst symbols
    best_symbol = None
    worst_symbol = None
    best_symbol_rate = 0
    worst_symbol_rate = 100
    
    for symbol, data in _symbol_buckets(closed).items():
        if data["total"] >= 2:
            rate = data["wins"] / data["total"] * 100
            if rate > best_symbol_rate:
                best_symbol_rate = rate
                best_symbol = symbol
            if rate < worst_symbol_rate:
                worst_symbol_rate = rate
                worst_symbol = symbol
    
    suggestions = []
    
    # Suggest parameter adjustments
    if win_rate > 60:
        suggestions.append({
            "type": "AGGRESSIVE",
            "message": f"Win rate {win_rate:.1f}% is good! Consider increasing position size."
        })
    elif win_rate < 40:
        suggestions.append({
            "type": "CONSERVATIVE",
            "message": f"Win rate {win_rate:.1f}% is low. Consider being more selective."
        })
    
    if best_signal:
        suggestions.append({
            "type": "SIGNAL",
            "message": f"Best signal: {best_signal} ({best_rate:.1f}% win rate)"
        })
    
    if worst_signal:
        suggestions.append({
            "type": "AVOID",
            "message": f"Avoid: {worst_signal} ({worst_rate:.1f}% win rate)"
        })
    
    if best_symbol:
        suggestions.append({
            "type": "FOCUS",
            "message": f"Best performer: {best_symbol} ({best_symbol_rate:.1f}%)"
        })
    
    if worst_symbol:
        suggestions.append({
            "type": "SKIP",
            "message": f"Underperformer: {worst_symbol} ({worst_symbol_rate:.1f}%)"
        })
    
    return {
        "status": "analyzed",
        "win_rate": win_rate,
        "total_pnl": total_pnl,
        "total_trades": total_closed,
        "best_signal": best_signal,
        "worst_signal": worst_signal,
        "best_symbol": best_symbol,
        "worst_symbol": worst_symbol,
        "suggestions": suggestions,
        # Diagnostics: where the numbers came from.
        "pnl_source": LAST_LEDGER.get("source") or "unknown",
        "trades_considered": len(closed),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": len(flat),
    }


def get_optimal_confidence():
    """Get optimized confidence threshold based on historical performance.

    2026-11-22 (Step 4 of JOURNAL_COVERAGE_AUDIT.md): this threshold GATES
    EVERY LIVE BUY (`auto_trade.resolve_optimal_confidence` ->
    `auto_trade.py:2535`, `c >= optimal_conf`). It used to be computed from
    the RAW journal, whose realised P&L is wrong (-$6,226 vs the broker's
    +$39,176) and whose exit legs double-counted every trade. It now
    comes from the BROKER-derived trade view: the broker owns the P&L,
    the journal owns the `confidence` that is LEFT JOINed onto it.
    """
    trades = load_trades()
    
    # Only consider closed trades
    closed_trades = [t for t in trades if t.get("closed", False)]
    
    if len(closed_trades) < 5:
        return 35  # Default
    
    # Find optimal confidence threshold
    for threshold in range(30, 60, 5):
        trades_at_threshold = [t for t in closed_trades
                               if (t.get("confidence") or 0) >= threshold]
        if len(trades_at_threshold) >= 3:
            wins = sum(1 for t in trades_at_threshold if (t.get("pnl") or 0) > 0)
            win_rate = wins / len(trades_at_threshold)
            if win_rate >= 0.6:
                return threshold
    
    return 35  # Default


def get_weekly_report():
    """Generate weekly performance report.

    2026-11-22: same rule as the rest of the learning module -- the P&L
    comes from the BROKER-derived trade view, the journal's signal
    attribution is LEFT JOINed onto it.
    """
    trades = load_trades()
    
    # Get trades from last 7 days
    week_ago = datetime.now() - timedelta(days=7)
    recent_trades = []
    
    for entry in trades:
        try:
            trade_date = datetime.fromisoformat(str(entry.get("timestamp")))
            if trade_date >= week_ago and entry.get("closed", False):
                recent_trades.append(entry)
        except:
            pass
    
    if not recent_trades:
        return "No closed trades this week."
    
    wins = sum(1 for t in recent_trades if (t.get("pnl") or 0) > 0)
    losses = sum(1 for t in recent_trades if (t.get("pnl") or 0) < 0)
    total_pnl = sum((t.get("pnl") or 0) for t in recent_trades)
    win_rate = wins / len(recent_trades) * 100 if recent_trades else 0
    
    report = f"""
📊 Weekly Trading Report
========================
Trades: {len(recent_trades)}
Wins: {wins} | Losses: {losses}
Win Rate: {win_rate:.1f}%
Total P&L: ${total_pnl:.2f}
"""
    
    return report


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) < 2:
        print("Usage: learning.py [record|analyze|optimal|report]")
        sys.exit(1)
    
    command = sys.argv[1]
    
    if command == "record":
        # record BUY AAPL 10 150.50 "BUY" 45 "RSI,MACD"
        trade_type = sys.argv[2]
        symbol = sys.argv[3]
        qty = int(sys.argv[4])
        price = float(sys.argv[5])
        signal = sys.argv[6]
        confidence = int(sys.argv[7])
        reasons = sys.argv[8].split(",")
        pnl = float(sys.argv[9]) if len(sys.argv) > 9 else 0
        
        stats = record_trade(trade_type, symbol, qty, price, signal, confidence, reasons, pnl)
        print(f"Recorded trade. Total: {stats['total_trades']}")
    
    elif command == "analyze":
        result = analyze_performance()
        print(json.dumps(result, indent=2))
    
    elif command == "optimal":
        threshold = get_optimal_confidence()
        print(f"Optimal confidence threshold: {threshold}")
    
    elif command == "report":
        print(get_weekly_report())
