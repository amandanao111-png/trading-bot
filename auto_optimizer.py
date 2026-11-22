#!/usr/bin/env python3
"""
Trading Bot Auto-Optimizer
Runs after market close, analyzes performance, auto-adjusts parameters
"""

import json
import os
import sys
from datetime import datetime, timedelta
from collections import defaultdict

# Paths
WORK_DIR = "/Users/amandaai/.openclaw/workspace/trading_bot"
AUTO_TRADE = f"{WORK_DIR}/auto_trade.py"
JOURNAL_FILE = f"{WORK_DIR}/trade_journal.json"
V6_STATS = f"{WORK_DIR}/v6_stats.json"
AUTO_CONFIG = f"{WORK_DIR}/auto_config.json"

# journal_matcher lives next to this file. Put it on the path so the
# reconciled view is available no matter the working directory.
if WORK_DIR not in sys.path:
    sys.path.insert(0, WORK_DIR)

# Thresholds for auto-adjustment
MIN_SIGNAL_WR = 0.45       # Disable signal if WR drops below 45%
MIN_SYMBOL_WR = 0.40       # Blacklist symbol if WR drops below 40%
MIN_TRADES_FOR_STATS = 5   # Need at least 5 trades before acting
LOOKBACK_DAYS = 14         # Only look at last 14 days of trades

# Diagnostics for the last journal reconciliation (reconciled / error).
LAST_RECONCILE = {}

# Diagnostics for the last broker-ledger view (ok / error / stale).
LAST_LEDGER = {}


def load_journal():
    """The trade journal as a RECONCILED view, computed at READ TIME.

    2026-11-22: `learning.record_trade()` writes every SELL exit leg with
    ``closed=False``, so the raw journal contains phantom exit legs that
    the optimiser counted as real trades inside its 14-day window. The
    reconciliation is done here, on freshly loaded rows, so the optimiser
    sees a clean ledger for the NEXT trade too — not just for the snapshot
    taken on 2026-11-22. trade_journal_matched.json is only an audit
    artifact; correctness never depends on it.

    Falls back to the RAW rows if the matcher cannot be imported or fails:
    a matcher bug must never stop the optimiser from running.
    """
    global LAST_RECONCILE
    rows = []
    if os.path.exists(JOURNAL_FILE):
        try:
            with open(JOURNAL_FILE, 'r') as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                rows = loaded
        except Exception:
            pass
    try:
        import journal_matcher
    except Exception as exc:
        LAST_RECONCILE = {"reconciled": False, "error": repr(exc)}
        return rows
    try:
        out, summary = journal_matcher.reconciled_view(rows)
        LAST_RECONCILE = summary
        return out
    except Exception as exc:
        LAST_RECONCILE = {"reconciled": False, "error": repr(exc)}
        return rows


def load_trades():
    """The broker-derived trade view, computed at READ TIME.

    2026-11-22 (Step 3 of JOURNAL_COVERAGE_AUDIT.md): the optimiser's
    realised P&L must come from the BROKER. The journal is the ledger of
    the current bot process only — 214 rows, 11.4% of the broker's
    notional — so it cannot answer "what did this account realise?".

    `broker_view.load_view()` rebuilds the whole view on every read (the
    same live-not-snapshot pattern as `journal_matcher.load_reconciled()`),
    from the broker's fills plus the journal's signal metadata. The
    journal is still the ONLY source of `signal` / `confidence` /
    `reasons`; the broker is the source of quantity, price and P&L.

    Falls back to the reconciled journal when the ledger artifact is
    missing or unreadable: a missing ledger must never stop the optimiser
    from running.
    """
    global LAST_LEDGER
    try:
        import broker_view as bv
    except Exception as exc:
        LAST_LEDGER = {"ok": False, "error": repr(exc)}
        return load_journal()
    try:
        trades, _positions, summary = bv.load_view()
        if not trades:
            LAST_LEDGER = summary
            return load_journal()
        LAST_LEDGER = summary
        return trades
    except Exception as exc:
        LAST_LEDGER = {"ok": False, "error": repr(exc)}
        return load_journal()


def get_recent_trades(journal, lookback_days=14):
    cutoff = datetime.now() - timedelta(days=lookback_days)
    recent = []
    for t in journal:
        try:
            ts = t.get('timestamp', t.get('date', ''))
            if ts:
                trade_date = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                if trade_date >= cutoff:
                    recent.append(t)
        except:
            pass
    return recent


def analyze_signal_stats(trades):
    """Calculate win rate per signal from recent trades"""
    sig_stats = defaultdict(lambda: {'wins': 0, 'losses': 0, 'total': 0, 'pnl': 0})
    for t in trades:
        sig = t.get('signal', 'unknown')
        pnl = t.get('pnl', 0)
        sig_stats[sig]['total'] += 1
        sig_stats[sig]['pnl'] += pnl
        if pnl > 0:
            sig_stats[sig]['wins'] += 1
        elif pnl < 0:
            sig_stats[sig]['losses'] += 1
    return sig_stats


def analyze_symbol_stats(trades):
    """Calculate win rate per symbol from recent trades"""
    sym_stats = defaultdict(lambda: {'wins': 0, 'losses': 0, 'total': 0, 'pnl': 0})
    for t in trades:
        sym = t.get('symbol', 'unknown')
        pnl = t.get('pnl', 0)
        sym_stats[sym]['total'] += 1
        sym_stats[sym]['pnl'] += pnl
        if pnl > 0:
            sym_stats[sym]['wins'] += 1
        elif pnl < 0:
            sym_stats[sym]['losses'] += 0  # fix: should be losses not 0
            sym_stats[sym]['losses'] += 1
    return sym_stats


def load_current_config():
    """Load current whitelist/blacklist from auto_trade.py source"""
    with open(AUTO_TRADE, 'r') as f:
        source = f.read()
    
    config = {'whitelist': [], 'blacklist': []}
    
    # Extract whitelist
    import re
    wl_match = re.search(r"SYMBOL_WHITELIST\s*=\s*\[(.*?)\]", source, re.DOTALL)
    if wl_match:
        items = re.findall(r"'(\w+)'", wl_match.group(1))
        config['whitelist'] = items
    
    bl_match = re.search(r"SYMBOL_BLACKLIST\s*=\s*\[(.*?)\]", source, re.DOTALL)
    if bl_match:
        items = re.findall(r"'(\w+)'", bl_match.group(1))
        config['blacklist'] = items
    
    return config


def apply_auto_adjustments(sig_stats, sym_stats, current_config):
    """Decide what to auto-adjust based on recent performance"""
    changes = []
    
    # Check signals
    for sig, stats in sig_stats.items():
        if sig in ['RSI_EXIT', 'PARTIAL_TAKE_50%'] and stats['total'] >= MIN_TRADES_FOR_STATS:
            wr = stats['wins'] / stats['total'] if stats['total'] > 0 else 0
            if wr < MIN_SIGNAL_WR:
                changes.append(f"⚠️ SIGNAL WARNING: {sig} WR dropped to {wr*100:.0f}% ({stats['total']} trades). Monitor closely.")
    
    # Check symbols - add bad ones to blacklist
    new_blacklist = set(current_config['blacklist'])
    for sym, stats in sym_stats.items():
        if stats['total'] >= MIN_TRADES_FOR_STATS:
            wr = stats['wins'] / stats['total'] if stats['total'] > 0 else 0
            pnl = stats['pnl']
            # Auto-blacklist if WR < 40% AND negative P&L
            if wr < MIN_SYMBOL_WR and pnl < -100:
                if sym not in new_blacklist:
                    new_blacklist.add(sym)
                    changes.append(f"🚫 AUTO-BLACKLIST: {sym} (WR {wr*100:.0f}%, P&L ${pnl:.0f})")
    
    # Check symbols - if whitelist member has bad performance, warn
    for sym in current_config['whitelist']:
        if sym in sym_stats:
            stats = sym_stats[sym]
            if stats['total'] >= MIN_TRADES_FOR_STATS:
                wr = stats['wins'] / stats['total'] if stats['total'] > 0 else 0
                pnl = stats['pnl']
                if wr < 0.40 or pnl < -200:
                    changes.append(f"⚠️ WHITELIST WARNING: {sym} (WR {wr*100:.0f}%, P&L ${pnl:.0f})")
    
    return changes, list(new_blacklist)


def generate_report(trades, sig_stats, sym_stats, changes, lookback_days=14):
    """Generate performance report"""
    if not trades:
        return "📊 Auto-Optimizer: No trades in last 14 days. Nothing to analyze."
    
    total_pnl = sum(t.get('pnl', 0) for t in trades)
    wins = sum(1 for t in trades if t.get('pnl', 0) > 0)
    losses = sum(1 for t in trades if t.get('pnl', 0) < 0)
    wr = round(wins / len(trades) * 100, 1) if trades else 0
    
    # Per-signal summary
    sig_lines = []
    for sig, s in sorted(sig_stats.items(), key=lambda x: -x[1]['pnl']):
        if s['total'] == 0:
            continue
        sig_wr = round(s['wins'] / s['total'] * 100, 1) if s['total'] > 0 else 0
        sig_lines.append(f"  {sig:25s} {s['total']:3d} trades WR {sig_wr:5.1f}% P&L ${round(s['pnl'], 0):>7}")
    
    # Per-symbol top/bottom
    sym_sorted = sorted(sym_stats.items(), key=lambda x: -x[1]['pnl'])
    top_syms = sym_sorted[:3]
    bot_syms = sym_sorted[-3:]
    
    report = f"""
📊 **Trading Bot Auto-Optimizer Report**
_{datetime.now().strftime('%Y-%m-%d %H:%M')} · Last {lookback_days} days_

**Overall: {len(trades)} trades | WR {wr}% | P&L ${round(total_pnl, 2)}**
Wins: {wins} | Losses: {losses}

**Signal Performance:**
""" + "\n".join(sig_lines) + f"""

**Top Symbols:**
"""
    for sym, s in top_syms:
        report += f"  🟢 {sym}: {s['total']} trades, P&L ${round(s['pnl'], 0)}\n"
    
    report += "**Worst Symbols:**\n"
    for sym, s in bot_syms:
        report += f"  🔴 {sym}: {s['total']} trades, P&L ${round(s['pnl'], 0)}\n"
    
    if changes:
        report += "\n**⚡ Auto-Adjustments:**\n"
        for c in changes:
            report += f"{c}\n"
    else:
        report += "\n✅ **No auto-adjustments needed.**"
    
    return report


def main():
    # The broker-derived ledger is the source of realised P&L, positions and
    # notional; the journal is the source of the signal attribution that is
    # LEFT JOINed onto it. Falls back to the reconciled journal.
    trades = load_trades()
    recent_trades = get_recent_trades(trades, LOOKBACK_DAYS)
    current_config = load_current_config()

    sig_stats = analyze_signal_stats(recent_trades)
    sym_stats = analyze_symbol_stats(recent_trades)
    changes, new_blacklist = apply_auto_adjustments(sig_stats, sym_stats, current_config)

    report = generate_report(recent_trades, sig_stats, sym_stats, changes, LOOKBACK_DAYS)
    print(report)

    # Save changes to auto_config.json
    config_update = {
        'last_run': datetime.now().isoformat(),
        'trades_analyzed': len(recent_trades),
        'pnl_source': 'broker_ledger' if LAST_LEDGER.get('ok') else 'trade_journal',
        'ledger_generated_at': LAST_LEDGER.get('generated_at'),
        'realised_pnl_broker': LAST_LEDGER.get('realised_pnl'),
        'changes_made': len(changes),
        'changes': changes,
        'new_blacklist': new_blacklist
    }
    with open(AUTO_CONFIG, 'w') as f:
        json.dump(config_update, f, indent=2)
    
    return 0 if not changes else 1  # Exit code 1 if changes made


if __name__ == "__main__":
    sys.exit(main())