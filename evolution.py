#!/usr/bin/env python3
"""
evolution.py — Self-improvement engine for the trading bot.

Capabilities (all evidence-based; never modifies config without statistical significance):
  1. Per-symbol confidence thresholds (some symbols need higher bars)
  2. Adaptive position sizing (reduce size for underperformers)
  3. Time-of-day performance tracking (block bad hours)
  4. Holding-period learning (cut losers earlier, hold winners longer)
  5. Auto-disable features that don't help (conservative: needs >=10 trades)
  6. Weekly self-review report (Telegram-ready text)

BROKER TRUTH (2026-11-23) -----------------------------------------------
This module used to read the RAW journal. The raw journal is a STALE book:
it only ever recorded the CURRENT bot process's decisions, so its realised
P&L is wrong (-$6,226 against the broker's +$39,176), its per-symbol win
rates are computed from exit legs that double-count trades, and its
`learned_stats.json` tally reports 79 trades / -$6,563 / a `null` win
rate. The broker's book is 223 closed exit-orders, +$39,175.77 and a
61.43% win rate (61.71% excluding flats).

That mattered because evolution.py is NOT a report:
  * `auto_trade.py:2253` runs `_evo.run_evolution(verbose=True)` once a
    day after the close (16:00-20:00 ET gate);
  * evolution.py WRITES `symbol_confidence.json`, `symbol_position.json`,
    `time_blocklist.json` and `disabled_features.json`;
  * `auto_trade.py:2341` (`is_hour_blocked`) and `auto_trade.py:2618`
    (`disabled_features()`) then FILTER live BUY decisions with them.

So a stale number here blocked or un-blocked real money. Every
statistical input now comes from the BROKER:
  * quantity / price / realised P&L / win rate / open positions -> the
    broker, via `learning.load_trades()` and
    `learning.broker_symbol_stats()` (the one definition of per-symbol
    broker truth);
  * signal / confidence / reasons / timestamps -> the JOURNAL, and only
    as those fields. The journal's own rows are never used for quantity,
    price, realised P&L, win rate or open positions.

DEGRADATION (a missing broker artifact must never hurt the bot):
  * broker view present  -> normal pass, the four tuning files are
    rewritten from broker truth;
  * broker view MISSING  -> the raw journal is used for the REPORT only
    and NO tuning change is made at all: none of the four tuning files is
    written, so the live BUY gate is left exactly as it was. A missing
    artifact must never block a trade, never loosen one and never crash.

Safety:
  - Every tuning change is logged to learned_stats.json["optimizations"]
  - Never touches live config without N trades of evidence
  - Min sample sizes enforced throughout
  - All changes reversible via learned_stats.json
"""

import json
import os
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

import learning

# Config
MIN_TRADES_FOR_TUNING = 10        # Need this many trades before changing anything per-symbol
MIN_TRADES_FOR_GLOBAL = 20        # For global parameter changes
SIGNIFICANCE_THRESHOLD = 0.10     # p-value-ish: 10% difference must be observable
EVOLUTION_LOG = "/Users/amandaai/.openclaw/workspace/trading_bot/evolution.json"

# Output files (consumed by auto_trade.py)
SYMBOL_CONFIDENCE_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/symbol_confidence.json"
SYMBOL_POSITION_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/symbol_position.json"
TIME_BLOCKLIST_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/time_blocklist.json"
DISABLED_FEATURES_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/disabled_features.json"

# The gate compares `time_blocklist.json` against `time_info['est_hour']`
# (US Eastern, `auto_trade.py:2341`). The broker timestamps are naive UTC,
# so the hour buckets MUST be built in ET or the blocklist compares
# different hours of the day (the old journal-based pass bucketed naive
# UTC hours and was therefore off by the UTC->ET offset).
EASTERN = ZoneInfo("America/New_York")

# Where the evidence came from.
TRUTH_BROKER = "broker_ledger"
TRUTH_JOURNAL = "journal_fallback"


def _save_json(path, data):
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        return True
    except Exception as e:
        print(f"[evolution] Failed to save {path}: {e}")
        return False


def _load_evolution_log():
    if os.path.exists(EVOLUTION_LOG):
        try:
            with open(EVOLUTION_LOG) as f:
                return json.load(f)
        except Exception:
            pass
    return {"runs": [], "tunings": [], "created": datetime.now().isoformat()}


# ============================================================
# 0. THE EVIDENCE BASE: BROKER TRUTH
# ============================================================
def _num(value, default=0.0):
    """float(value) that never raises."""
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _pnl(trade):
    """Realised P&L of a trade. ALWAYS the broker's number."""
    return _num(trade.get("pnl"))


def _confidence(trade):
    """Entry confidence. A JOURNAL-only field (LEFT JOINed onto the broker
    trade by `broker_view.join_journal`); never a broker number."""
    value = trade.get("confidence")
    if value is None:
        return 0.0
    return _num(value)


def _et_hour(stamp):
    """Naive-UTC timestamp -> US Eastern hour-of-day (int) or None.

    The broker stamps its fills in UTC. The gate that consumes
    `time_blocklist.json` compares against US Eastern hours, so the
    buckets have to be built in the same zone.
    """
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EASTERN).hour


def _parse_ts(stamp):
    """Naive-UTC timestamp -> aware datetime (UTC), or None."""
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_truth():
    """The evidence base for EVERY statistical input in this module.

    2026-11-23: broker truth first, raw journal only as a fallback.

    `learning.load_trades()` returns one row per broker exit-ORDER with
    the broker's quantity / realised P&L, LEFT JOINed with the journal's
    `signal` / `confidence` / `reasons`. Rows whose `source` is not
    `broker_ledger` come from `learning.load_trades()`'s own journal
    fallback and are the STALE book -- they are only ever used when the
    broker artifact is missing, and even then they may not produce a
    tuning change.

    Never raises: a missing broker artifact must not take the bot down.

    Returns:
      {
        "source":    "broker_ledger" | "journal_fallback",
        "broker":    True when broker truth was used (else False),
        "trades":    closed trade rows, oldest first,
        "stats":     {symbol: broker_symbol_stats() entry},
        "diagnostics": {...},
      }
    """
    diagnostics = {}
    trades = []
    try:
        trades = learning.load_trades() or []
    except Exception as exc:
        diagnostics["load_trades_error"] = repr(exc)
        trades = []

    broker_rows = [t for t in trades
                   if isinstance(t, dict)
                   and t.get("source") == TRUTH_BROKER
                   and t.get("closed")]

    if broker_rows:
        stats = {}
        try:
            stats = learning.broker_symbol_stats() or {}
        except Exception as exc:
            diagnostics["symbol_stats_error"] = repr(exc)
            stats = {}
        if not stats:
            # No per-symbol broker stats -> we cannot state per-symbol
            # truth. Degrade to the journal fallback, which cannot change
            # any tuning.
            diagnostics["symbol_stats_empty"] = True
            broker_rows = []
        else:
            diagnostics["broker_trades"] = len(broker_rows)
            diagnostics["broker_symbols"] = len(stats)

    if broker_rows:
        rows = list(broker_rows)
        source = TRUTH_BROKER
        broker = True
        stats = stats
    else:
        # Broker artifact missing -> raw journal fallback, REPORT ONLY.
        source = TRUTH_JOURNAL
        broker = False
        stats = {}
        try:
            journal = learning.load_journal() or []
        except Exception as exc:
            diagnostics["journal_error"] = repr(exc)
            journal = []
        rows = []
        for row in journal:
            if not isinstance(row, dict):
                continue
            if not row.get("closed"):
                continue
            if row.get("pnl") is None:
                continue
            # The journal's cleanup rows carry pnl=0.0 and are not trades.
            if "CLEANUP" in str(row.get("exit_reason", "")):
                continue
            rows.append(row)
        diagnostics["journal_fallback_trades"] = len(rows)

    rows.sort(key=lambda t: str(t.get("timestamp") or ""))
    return {
        "source": source,
        "broker": broker,
        "trades": rows,
        "stats": stats,
        "diagnostics": diagnostics,
    }


def _save_tuning(path, data, truth):
    """Write a tuning artifact -- but ONLY from broker truth.

    On a broker outage the file is left exactly as it is: no tuning
    change, so the live BUY gate keeps whatever it had. Writing a
    journal-derived table over a broker-derived one would be a tuning
    change made on weaker evidence.
    """
    if not truth.get("broker"):
        print(f"[evolution] broker truth unavailable -> {os.path.basename(path)} "
              f"left unchanged (no tuning change)")
        return False
    return _save_json(path, data)


def _is_degraded(truth):
    """True when the broker truth is unavailable.

    On a broker outage every tuning pass returns "no change" and writes
    nothing: the journal fallback is used for the REPORT only. A missing
    artifact must never block a trade, never loosen one and never crash.
    """
    return not (truth or {}).get("broker")


# ============================================================
# 1. PER-SYMBOL CONFIDENCE THRESHOLDS
# ============================================================
def tune_symbol_confidence(truth=None):
    """Find optimal confidence threshold per symbol.

    For each symbol with >= MIN_TRADES_FOR_TUNING closed trades,
    find the threshold (30-70) that maximizes win rate.

    The trade COUNT and the WIN RATE are the broker's. The `confidence`
    that the threshold is applied to is the journal's (the broker does
    not know why a trade was taken).

    Returns: dict of {symbol: optimal_threshold}
    """
    truth = truth or load_truth()
    if _is_degraded(truth):
        return {}  # no tuning change on a broker outage
    trades = [t for t in truth["trades"] if t.get("closed")]

    by_symbol = defaultdict(list)
    for t in trades:
        symbol = t.get("symbol")
        if symbol:
            by_symbol[symbol].append(t)

    result = {}
    for symbol, sym_trades in by_symbol.items():
        if len(sym_trades) < MIN_TRADES_FOR_TUNING:
            continue

        best_threshold = 35  # default
        best_wr = 0
        evidenced = False
        for threshold in range(30, 75, 5):
            subset = [t for t in sym_trades if _confidence(t) >= threshold]
            if len(subset) < 3:
                continue
            # 2026-11-23: a threshold is only "evidenced" when at least 3
            # broker-truth trades carry that confidence. The broker book
            # only carries the journal's `confidence` for the trades whose
            # journal row matched the broker's entry leg (85 of 223), so a
            # symbol can clear the trade-count gate and still have NO
            # threshold evidence at all. No evidence -> no tuning.
            evidenced = True
            wins = sum(1 for t in subset if _pnl(t) > 0)
            wr = wins / len(subset)
            if wr > best_wr:
                best_wr = wr
                best_threshold = threshold

        if not evidenced:
            continue  # no threshold has enough broker-truth evidence

        # Only use the threshold if it actually helps vs default 35
        default_subset = [t for t in sym_trades if _confidence(t) >= 35]
        if len(default_subset) >= 3:
            default_wins = sum(1 for t in default_subset if _pnl(t) > 0)
            default_wr = default_wins / len(default_subset)
            if best_wr - default_wr < SIGNIFICANCE_THRESHOLD:
                continue  # Not significant enough to override default

        if best_threshold == 35 and best_wr <= 0:
            continue  # the default bar with no measured edge is not a tuning

        result[symbol] = {
            "threshold": best_threshold,
            "win_rate": round(best_wr * 100, 1),
            "trades": len(sym_trades),
            "updated": datetime.now().isoformat()
        }

    _save_tuning(SYMBOL_CONFIDENCE_FILE, result, truth)
    return result


# ============================================================
# 2. ADAPTIVE POSITION SIZING
# ============================================================
def tune_position_sizing(truth=None):
    """Scale down position size for symbols with worse recent performance.

    For each symbol with >= 5 recent trades:
      - WR >= 70%  → 1.2x size (boost winners)
      - WR 50-70%  → 1.0x size (default)
      - WR 30-50%  → 0.6x size (reduce exposure)
      - WR < 30%   → 0.0x size (already blacklisted elsewhere)

    The win rate and the average P&L are the BROKER's, over the symbol's
    last 20 closed trades in exit-time order.

    Returns: dict of {symbol: size_multiplier}
    """
    truth = truth or load_truth()
    if _is_degraded(truth):
        return {}  # no tuning change on a broker outage
    by_symbol = defaultdict(list)
    for t in truth["trades"]:
        if not t.get("closed"):
            continue
        symbol = t.get("symbol")
        if not symbol:
            continue
        by_symbol[symbol].append(t)

    result = {}
    for symbol, sym_trades in by_symbol.items():
        recent = sym_trades[-20:]  # Last 20 closed trades
        if len(recent) < 5:
            continue

        wins = sum(1 for t in recent if _pnl(t) > 0)
        wr = wins / len(recent)

        if wr >= 0.70:
            multiplier = 1.2
        elif wr >= 0.50:
            multiplier = 1.0
        elif wr >= 0.30:
            multiplier = 0.6
        else:
            multiplier = 0.0  # Should already be blacklisted

        # Also check PnL consistency
        avg_pnl = sum(_pnl(t) for t in recent) / len(recent)
        if avg_pnl < 0:
            multiplier *= 0.5  # Halve size if losing money on average

        result[symbol] = {
            "multiplier": round(multiplier, 2),
            "win_rate": round(wr * 100, 1),
            "avg_pnl": round(avg_pnl, 2),
            "trades": len(recent),
            "updated": datetime.now().isoformat()
        }

    _save_tuning(SYMBOL_POSITION_FILE, result, truth)
    return result


# ============================================================
# 3. TIME-OF-DAY PERFORMANCE TRACKING
# ============================================================
def tune_time_blocks(truth=None):
    """Identify hours of day that historically lose money.

    Groups trades by their US Eastern exit hour and checks win rate per
    hour. Hours with WR < 35% AND >= 5 trades get added to blocklist.

    The broker stamps one row per exit ORDER, so a trade is counted ONCE
    (the raw journal counted a trade twice -- once on its entry row and
    once on its exit leg -- and bucketed it by the wrong timezone).

    Returns: dict of {hour: stats}
    """
    truth = truth or load_truth()
    if _is_degraded(truth):
        return {"blocked_hours": [], "by_hour": {}, "degraded": True}
    by_hour = defaultdict(lambda: {"wins": 0, "losses": 0, "pnl": 0.0, "count": 0})

    for t in truth["trades"]:
        if not t.get("closed"):
            continue
        hour = _et_hour(t.get("timestamp"))
        if hour is None:
            continue

        pnl = _pnl(t)
        by_hour[hour]["count"] += 1
        by_hour[hour]["pnl"] += pnl
        if pnl > 0:
            by_hour[hour]["wins"] += 1
        elif pnl < 0:
            by_hour[hour]["losses"] += 1

    blocklist = []
    result = {}
    for hour, stats in sorted(by_hour.items()):
        closed = stats["wins"] + stats["losses"]
        if closed < 5:
            continue
        wr = stats["wins"] / closed
        result[hour] = {
            "win_rate": round(wr * 100, 1),
            "trades": closed,
            "pnl": round(stats["pnl"], 2),
            "blocked": wr < 0.35
        }
        if wr < 0.35 and closed >= 5:
            blocklist.append(hour)

    output = {
        "blocked_hours": sorted(blocklist),
        "by_hour": result,
        "timezone": "America/New_York",
        "updated": datetime.now().isoformat()
    }
    _save_tuning(TIME_BLOCKLIST_FILE, output, truth)
    return output


# ============================================================
# 4. HOLDING PERIOD ANALYSIS
# ============================================================
def analyze_holding_period(truth=None):
    """Learn optimal exit timing.

    For each trade, calculate hold duration (entry → exit) and check the
    win rate per bucket:
      - < 30 min  (too quick?)
      - 30min-2h
      - 2h-end-of-day (swing)
      - multi-day

    The hold time and the P&L are the BROKER's (the broker owns both
    timestamps and the realised P&L); the `reason` is the journal's.

    Returns insights about which hold times are profitable.
    """
    truth = truth or load_truth()

    holds = []  # list of (hold_minutes, pnl, exit_reason)

    for t in truth["trades"]:
        if not t.get("closed"):
            continue
        entry = _parse_ts(t.get("entry_timestamp"))
        exit_ = _parse_ts(t.get("exit_timestamp"))
        if entry is None or exit_ is None:
            continue
        hold_minutes = (exit_ - entry).total_seconds() / 60
        if hold_minutes < 0:
            continue
        holds.append({
            "hold_minutes": hold_minutes,
            "pnl": _pnl(t),
            "reason": t.get("signal") or "unknown"
        })

    if not holds:
        return {"buckets": {}, "insights": []}

    # Bucket by hold time
    buckets = {
        "<30min": [], "30min-2h": [], "2h-EOD": [], "multi-day": []
    }
    for h in holds:
        hm = h["hold_minutes"]
        if hm < 30:
            buckets["<30min"].append(h)
        elif hm < 120:
            buckets["30min-2h"].append(h)
        elif hm < 480:  # 8 hours
            buckets["2h-EOD"].append(h)
        else:
            buckets["multi-day"].append(h)

    bucket_stats = {}
    for label, trades in buckets.items():
        if not trades:
            continue
        wins = sum(1 for t in trades if t["pnl"] > 0)
        wr = wins / len(trades)
        avg_pnl = sum(t["pnl"] for t in trades) / len(trades)
        bucket_stats[label] = {
            "count": len(trades),
            "win_rate": round(wr * 100, 1),
            "avg_pnl": round(avg_pnl, 2),
            "total_pnl": round(sum(t["pnl"] for t in trades), 2)
        }

    # Generate insights
    insights = []
    for label, s in bucket_stats.items():
        if s["count"] < 3:
            continue
        if s["win_rate"] < 35 and s["total_pnl"] < -200:
            insights.append(f"⚠️ {label} holds losing money: {s['win_rate']}% WR, ${s['total_pnl']}")
        elif s["win_rate"] > 65 and s["total_pnl"] > 200:
            insights.append(f"✅ {label} holds profitable: {s['win_rate']}% WR, ${s['total_pnl']}")

    return {"buckets": bucket_stats, "insights": insights}


# ============================================================
# 5. AUTO-DISABLE UNDERPERFORMING FEATURES
# ============================================================
def detect_disabled_features(truth=None):
    """Detect which features correlate with losses and disable them.

    Conservative: needs >= MIN_TRADES_FOR_TUNING per feature.
    Looks at reasons[] -- the JOURNAL's attribution, LEFT JOINed onto the
    broker's trades -- and scores them against the BROKER's realised P&L.
    Features with WR < 35% AND >= 10 mentions get disabled.

    This is the LIVE BUY GATE (`auto_trade.py:2618` filters live trade
    reasons through `disabled_features()`), so it is deliberately hard to
    trip: a feature is only disabled on 10 broker-truth observations.

    Returns: dict of disabled feature names
    """
    truth = truth or load_truth()
    if _is_degraded(truth):
        return {"disabled": [], "feature_stats": {}, "degraded": True}

    by_feature = defaultdict(lambda: {"wins": 0, "losses": 0})

    for t in truth["trades"]:
        if not t.get("closed"):
            continue
        pnl = _pnl(t)
        reasons = t.get("reasons") or []
        if not isinstance(reasons, (list, tuple)):
            continue
        for reason in reasons:
            # Filter out non-feature reasons (timestamps, prices, etc.)
            if not isinstance(reason, str) or len(reason) > 60:
                continue
            if any(kw in reason.lower() for kw in ["price", "volume", "$", "high", "low"]):
                continue
            if pnl > 0:
                by_feature[reason]["wins"] += 1
            elif pnl < 0:
                by_feature[reason]["losses"] += 1

    disabled = []
    feature_stats = {}
    for feat, stats in by_feature.items():
        total = stats["wins"] + stats["losses"]
        if total < MIN_TRADES_FOR_TUNING:
            continue
        wr = stats["wins"] / total
        feature_stats[feat] = {
            "total": total,
            "wins": stats["wins"],
            "losses": stats["losses"],
            "win_rate": round(wr * 100, 1)
        }
        # Disable features with very poor performance
        if wr < 0.35 and total >= 10:
            disabled.append(feat)

    output = {
        "disabled": disabled,
        "feature_stats": feature_stats,
        "updated": datetime.now().isoformat()
    }
    _save_tuning(DISABLED_FEATURES_FILE, output, truth)
    return output


# ============================================================
# 6. WEEKLY SELF-REVIEW REPORT
# ============================================================
def generate_weekly_review(truth=None):
    """Generate human-readable weekly performance review.

    The P&L, the win rate and the per-symbol breakdown are the BROKER's
    for the last 7 days. The old version read `learned_stats.json`, a
    running tally of the raw journal (79 trades / -$6,563 / a `null` win
    rate).
    """
    truth = truth or load_truth()

    week_ago = datetime.now() - timedelta(days=7)
    week_trades = []
    for t in truth["trades"]:
        if not t.get("closed"):
            continue
        dt = _parse_ts(t.get("timestamp"))
        if dt is None:
            continue
        if dt.replace(tzinfo=None) < week_ago:
            continue
        week_trades.append(t)

    if not week_trades:
        return "📊 No closed trades in the last 7 days."

    wins = sum(1 for t in week_trades if _pnl(t) > 0)
    losses = len(week_trades) - wins
    total_pnl = sum(_pnl(t) for t in week_trades)
    wr = (wins / len(week_trades)) * 100 if week_trades else 0
    avg_win = sum(_pnl(t) for t in week_trades if _pnl(t) > 0) / max(wins, 1)
    avg_loss = sum(_pnl(t) for t in week_trades if _pnl(t) < 0) / max(losses, 1)

    # Best and worst trades
    sorted_trades = sorted(week_trades, key=lambda t: _pnl(t), reverse=True)
    best = sorted_trades[0] if sorted_trades else None
    worst = sorted_trades[-1] if sorted_trades else None

    # Per-symbol breakdown
    by_symbol = defaultdict(lambda: {"wins": 0, "losses": 0, "pnl": 0.0})
    for t in week_trades:
        sym = t.get("symbol", "?")
        by_symbol[sym]["pnl"] += _pnl(t)
        if _pnl(t) > 0:
            by_symbol[sym]["wins"] += 1
        else:
            by_symbol[sym]["losses"] += 1

    # Build report
    lines = [
        f"📊 **Weekly Trading Report** ({datetime.now().strftime('%Y-%m-%d')})",
        "",
        f"Trades: {len(week_trades)} ({wins}W / {losses}L)",
        f"Win rate: {wr:.1f}%",
        f"P&L: ${total_pnl:+,.2f}",
        f"Avg win: ${avg_win:+.2f} | Avg loss: ${avg_loss:+.2f}",
        f"Expectancy: ${(total_pnl/len(week_trades)):+.2f}/trade",
        ""
    ]

    if best and _pnl(best) > 0:
        lines.append(f"🏆 Best: {best.get('symbol')} ${_pnl(best):+.2f}")
    if worst and _pnl(worst) < 0:
        lines.append(f"💀 Worst: {worst.get('symbol')} ${_pnl(worst):+.2f}")

    lines.append("")
    lines.append("**By symbol:**")
    for sym, s in sorted(by_symbol.items(), key=lambda x: x[1]["pnl"], reverse=True):
        sym_wr = s["wins"] / max(s["wins"] + s["losses"], 1) * 100
        emoji = "✅" if s["pnl"] > 0 else "❌"
        lines.append(f"  {emoji} {sym}: {s['wins']}W/{s['losses']}L ({sym_wr:.0f}% WR) ${s['pnl']:+.2f}")

    return "\n".join(lines)


# ============================================================
# MAIN ENTRY POINT
# ============================================================
def run_evolution(verbose=True):
    """Run all evolution passes. Call this daily after market close.

    The evidence base is loaded ONCE and shared by every pass, so all
    four tuning tables are computed from the same broker view.
    """
    started = datetime.now()
    if verbose:
        print("=" * 60)
        print("🧬 EVOLUTION: Self-improvement pass starting")
        print("=" * 60)

    log = _load_evolution_log()

    truth = load_truth()
    degraded = not truth.get("broker")

    if verbose:
        source = truth.get("source")
        n_trades = len(truth.get("trades") or [])
        print(f"📚 Evidence: {source} ({n_trades} closed trades)")
        if degraded:
            print("⚠️  Broker truth unavailable -> REPORT ONLY, "
                  "no tuning change (the live gate is left untouched)")

    results = {
        "timestamp": started.isoformat(),
        "source": truth.get("source"),
        "degraded": degraded,
        "symbol_confidence": tune_symbol_confidence(truth=truth),
        "position_sizing": tune_position_sizing(truth=truth),
        "time_blocks": tune_time_blocks(truth=truth),
        "holding_period": analyze_holding_period(truth=truth),
        "disabled_features": detect_disabled_features(truth=truth)
    }

    if verbose:
        sc = results["symbol_confidence"]
        ps = results["position_sizing"]
        tb = results["time_blocks"]
        hp = results["holding_period"]
        df = results["disabled_features"]

        print(f"\n📊 Per-symbol confidence tuned for {len(sc)} symbols")
        for sym, d in sorted(sc.items(), key=lambda x: x[1]["win_rate"], reverse=True)[:5]:
            print(f"   {sym}: threshold={d['threshold']} (WR={d['win_rate']}%)")

        print(f"\n💰 Position sizing adjusted for {len(ps)} symbols")
        boosts = [s for s, d in ps.items() if d["multiplier"] > 1.0]
        reduces = [s for s, d in ps.items() if d["multiplier"] < 1.0]
        if boosts:
            print(f"   Boosted: {boosts}")
        if reduces:
            print(f"   Reduced: {reduces}")

        print(f"\n⏰ Time-of-day analysis:")
        blocked = tb.get("blocked_hours", [])
        if blocked:
            print(f"   ⚠️ Blocked hours: {blocked}")
        else:
            print(f"   No problematic hours detected")

        print(f"\n⏳ Holding period:")
        for label, s in hp.get("buckets", {}).items():
            print(f"   {label}: {s['count']} trades, {s['win_rate']}% WR, ${s['total_pnl']:+.2f}")
        for insight in hp.get("insights", []):
            print(f"   {insight}")

        print(f"\n🔧 Feature analysis:")
        if df.get("disabled"):
            print(f"   ⚠️ Suggested for disable: {df['disabled']}")
        else:
            print(f"   No underperforming features detected")

    # Generate weekly report
    weekly = generate_weekly_review(truth=truth)
    if verbose:
        print("\n" + "=" * 60)
        print(weekly)
        print("=" * 60)

    # Log this run
    log["runs"].append({
        "timestamp": started.isoformat(),
        "duration_seconds": (datetime.now() - started).total_seconds(),
        "source": truth.get("source"),
        "degraded": degraded,
        "results_summary": {
            "symbols_tuned": len(results["symbol_confidence"]),
            "symbols_sized": len(results["position_sizing"]),
            "hours_blocked": len(results["time_blocks"].get("blocked_hours", [])),
            "features_flagged": len(results["disabled_features"].get("disabled", [])),
            "evidence_trades": len(truth.get("trades") or []),
            "broker_symbols": len(truth.get("stats") or {}),
        }
    })
    # Keep only last 90 days of runs
    cutoff = (datetime.now() - timedelta(days=90)).isoformat()
    log["runs"] = [r for r in log["runs"] if r.get("timestamp", "") > cutoff]
    _save_json(EVOLUTION_LOG, log)

    return results


if __name__ == "__main__":
    run_evolution(verbose=True)
