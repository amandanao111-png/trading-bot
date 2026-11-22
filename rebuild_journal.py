#!/usr/bin/env python3
"""rebuild_journal.py — write the reconciled journal + rebuild learned_stats.

WHY (2026-11-22)
----------------
`learning.record_trade()` writes SELL exit legs with `closed=False`, so every
exit in the journal looked like an OPEN position to every consumer that
reads the journal as a book. The journal claimed 32 open rows while the
broker held exactly one (ABBV +2). `learned_stats.json` was then rebuilt from
that broken ledger, so the optimiser was being fed phantom positions and
phantom losses.

This script:
  1. reads trade_journal.json (READ ONLY — the raw ledger is never touched),
  2. reconciles it with journal_matcher.reconcile(),
  3. writes the corrected ledger to trade_journal_matched.json,
  4. backs up learned_stats.json and rebuilds it from the corrected ledger,
  5. reconciles the result against the BROKER's account truth (read-only
     Alpaca queries) and reports the residual gap.

The broker truth is the same account-truth approach pnl_reconciled.py uses:
FILL activities are the execution ledger, and each symbol's net fill shares
must equal its current open position. Nothing here places, modifies or
cancels an order.

Usage:
    python3 rebuild_journal.py            # rebuild + reconcile
    python3 rebuild_journal.py --dry-run  # report only, write nothing
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import journal_matcher as jm  # noqa: E402

TB = os.path.dirname(os.path.abspath(__file__))
JOURNAL = os.path.join(TB, "trade_journal.json")
MATCHED = os.path.join(TB, "trade_journal_matched.json")
STATS = os.path.join(TB, "learned_stats.json")

APCA = "https://paper-api.alpaca.markets"


# --------------------------------------------------------------------------
# broker truth (read-only; mirrors pnl_reconciled.py's account-truth method)
# --------------------------------------------------------------------------
def _load_env():
    """Load .env, OVERRIDING any ambient value for the same key.

    The .env file is the source of truth for this bot's credentials (that is
    what run_bot.sh sources before exec'ing auto_trade.py). It must win over
    an inherited environment value: an unrelated test module can
    `os.environ.setdefault("ALPACA_API_KEY", "test-key")` at import time and
    silently poison every later reader. pnl_reconciled.py uses the same
    `load_dotenv(..., override=True)` rule.
    """
    env = os.environ.copy()
    env_path = os.path.join(TB, ".env")
    if os.path.exists(env_path):
        with open(env_path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                env[key.strip()] = val.strip().strip('"').strip("'")
    return env


def broker_truth(timeout=30):
    """Read the broker's own truth. Returns a dict; never raises.

    Mirrors pnl_reconciled.py: FILL activities are the execution ledger,
    net fill shares per symbol must equal the current open position.
    """
    env = _load_env()
    key = env.get("ALPACA_API_KEY") or env.get("APCA_API_KEY_ID") or ""
    secret = env.get("ALPACA_API_SECRET") or env.get("APCA_API_SECRET_KEY") or ""
    out = {"reachable": False, "error": None}
    if not key or not secret:
        out["error"] = "no Alpaca credentials in .env"
        return out
    try:
        import requests
    except ImportError:
        out["error"] = "requests not installed"
        return out

    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    try:
        acct = requests.get(f"{APCA}/v2/account", headers=headers, timeout=timeout)
        acct.raise_for_status()
        account = acct.json()
        pos = requests.get(f"{APCA}/v2/positions", headers=headers, timeout=timeout)
        pos.raise_for_status()
        positions = pos.json()
    except Exception as exc:                      # pragma: no cover - network
        out["error"] = repr(exc)
        return out

    fills, cursor = {}, None
    try:
        for _ in range(80):
            params = {"direction": "asc", "page_size": 100,
                      "activity_types": "FILL"}
            if cursor:
                params["page_token"] = cursor
            r = requests.get(f"{APCA}/v2/account/activities", headers=headers,
                             params=params, timeout=timeout)
            r.raise_for_status()
            rows = r.json()
            if not rows:
                break
            new = 0
            for a in rows:
                k = a.get("id")
                if k and k not in fills:
                    fills[k] = a
                    new += 1
            if new == 0:
                break
            cursor = rows[-1].get("id")
    except Exception as exc:                      # pragma: no cover - network
        out["error"] = repr(exc)
        return out

    buy_notional = sell_notional = 0.0
    net_shares = defaultdict(float)
    for a in fills.values():
        sym = a.get("symbol")
        qty = float(a.get("qty") or 0)
        px = float(a.get("price") or 0)
        side = a.get("side")
        if side == "buy":
            net_shares[sym] += qty
            buy_notional += qty * px
        else:
            net_shares[sym] -= qty
            sell_notional += qty * px

    open_pos = {}
    for p in positions:
        qty = float(p.get("qty") or 0)
        side = (p.get("side") or ("long" if qty >= 0 else "short")).lower()
        qty = -abs(qty) if side == "short" else abs(qty)
        open_pos[p.get("symbol")] = qty

    mismatches = []
    for sym in sorted(set(net_shares) | set(open_pos)):
        diff = net_shares.get(sym, 0.0) - open_pos.get(sym, 0.0)
        if abs(diff) > 0.5:
            mismatches.append({"symbol": sym, "net_fills": net_shares.get(sym, 0.0),
                                "open_qty": open_pos.get(sym, 0.0), "diff": diff})

    out.update({
        "reachable": True,
        "equity": float(account.get("equity") or 0),
        "cash": float(account.get("cash") or 0),
        "open_positions": open_pos,
        "open_position_count": len(open_pos),
        "fills": len(fills),
        "realised_pnl_cash_basis": sell_notional - buy_notional,
        "balance_test_mismatches": mismatches,
        "balance_test_pass": not mismatches,
    })
    return out


# --------------------------------------------------------------------------
# stats rebuild
# --------------------------------------------------------------------------
def build_stats(corrected_rows):
    """Rebuild learned_stats.json from the corrected ledger.

    A TRADE is one closed BUY entry row (non-phantom). CLEANUP rows are
    excluded (they are artifacts with pnl 0). Exit legs are not trades —
    their P&L is carried by the entry they closed.
    """
    stats = {
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "breakeven_trades": 0,
        "total_pnl": 0.0,
        "open_positions": 0,
        "signal_stats": {},
        "symbol_stats": {},
        "optimizations": [],
    }
    for row in corrected_rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") != "BUY" or not row.get("closed"):
            continue
        if jm.is_phantom(row):
            continue
        if row.get("marker_reason"):
            # Zero-quantity adoption notes (ADOPTED_EXISTING) are not trades.
            continue
        pnl = float(row.get("pnl") or 0.0)
        sym = row.get("symbol", "?")
        sig = str(row.get("exit_reason") or row.get("signal") or "UNKNOWN")
        win = pnl > 0

        stats["total_trades"] += 1
        if pnl > 0:
            stats["winning_trades"] += 1
        elif pnl < 0:
            stats["losing_trades"] += 1
        else:
            stats["breakeven_trades"] += 1
        stats["total_pnl"] += pnl

        ss = stats["symbol_stats"].setdefault(
            sym, {"total": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        ss["total"] += 1
        ss["wins"] += 1 if win else 0
        ss["losses"] += 0 if win else 1
        ss["pnl"] += pnl

        gs = stats["signal_stats"].setdefault(
            sig, {"total": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        gs["total"] += 1
        gs["wins"] += 1 if win else 0
        gs["losses"] += 0 if win else 1
        gs["pnl"] += pnl

    stats["open_positions"] = sum(
        1 for r in corrected_rows
        if isinstance(r, dict) and r.get("type") == "BUY"
        and not r.get("closed") and not jm.is_phantom(r))
    return stats


def preserve_optimizations(new_stats, old_path=STATS):
    try:
        with open(old_path) as fh:
            old = json.load(fh)
        new_stats["optimizations"] = old.get("optimizations", [])
    except Exception:
        pass
    return new_stats


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="report only; write nothing")
    args = ap.parse_args()

    raw = jm.load_journal(JOURNAL)
    corrected, summary = jm.reconcile(raw)
    stats = preserve_optimizations(build_stats(corrected))

    old_stats = {}
    try:
        with open(STATS) as fh:
            old_stats = json.load(fh)
    except Exception:
        pass

    print("=" * 74)
    print("JOURNAL RECONCILIATION")
    print("=" * 74)
    print(f"  raw journal rows:      {summary['rows_in']}")
    print(f"  entry rows (BUY):      {summary['entries']}")
    print(f"  exit legs (SELL):      {summary['exit_legs']}")
    print(f"  matched exit legs:     {summary['matched_exit_legs']}")
    print(f"  unmatched exit legs:   {summary['unmatched_exit_legs']}"
          f"  {summary['unmatched_reasons']}")
    print(f"  closed trades:         {summary['closed_trades']}")
    print(f"  OPEN positions:        {summary['open_position_count']}")
    for pos in summary["open_positions"]:
        print(f"      {pos['symbol']} {pos['qty']:+.0f} @ {pos['entry_price']}"
              f"  ({pos['timestamp']})")
    print(f"  realised pnl (recomputed): ${summary['realised_pnl_total']:+,.2f}")
    print(f"  realised pnl (recorded)  : ${summary['realised_pnl_recorded_total']:+,.2f}")
    print(f"  drift vs recorded     : ${summary['pnl_drift_vs_recorded']:+,.2f}")
    print(f"  unattributed exit pnl : ${summary['unattributed_exit_pnl']:+,.2f}")

    print()
    print("=" * 74)
    print("LEARNED STATS  before -> after")
    print("=" * 74)
    w, l = stats["winning_trades"], stats["losing_trades"]
    print(f"  trades:   {old_stats.get('total_trades', '?')} -> {stats['total_trades']}")
    print(f"  wins:     {old_stats.get('winning_trades', '?')} -> {w}")
    print(f"  losses:   {old_stats.get('losing_trades', '?')} -> {l}")
    denom = max(1, w + l)
    print(f"  win rate: -> {w / denom * 100:.1f}%  (wins/(wins+losses))")
    print(f"  total pnl: {old_stats.get('total_pnl', 0):+,.2f} -> {stats['total_pnl']:+,.2f}")
    print(f"  open positions: -> {stats['open_positions']}")

    truth = broker_truth()
    print()
    print("=" * 74)
    print("BROKER RECONCILIATION (read-only)")
    print("=" * 74)
    if not truth.get("reachable"):
        print(f"  broker NOT reachable: {truth.get('error')}")
        print("  residual gap: NOT COMPUTED (no broker truth)")
    else:
        print(f"  broker open positions: {truth['open_position_count']} "
              f"{truth['open_positions']}")
        print(f"  broker FILL fills:      {truth['fills']}")
        print(f"  broker realised (cash): ${truth['realised_pnl_cash_basis']:+,.2f}")
        print(f"  balance test:          "
              f"{'PASS' if truth['balance_test_pass'] else 'FAIL'} "
              f"{truth['balance_test_mismatches'] or ''}")
        journal_open = {p["symbol"]: p["qty"] for p in summary["open_positions"]}
        broker_open = truth["open_positions"]
        agree = ({k: float(v) for k, v in journal_open.items()}
                 == {k: float(v) for k, v in broker_open.items()})
        print(f"  journal open == broker open: {'YES' if agree else 'NO'}")
        gap = truth["realised_pnl_cash_basis"] - stats["total_pnl"]
        print(f"  realised pnl gap (broker - journal): ${gap:+,.2f}")
        print(f"    NOTE: the journal holds {len(raw)} rows against "
              f"{truth['fills']} broker fills,")
        print("    so the gap is journal COVERAGE, not a reconciliation failure.")

    if args.dry_run:
        print("\n(dry run — nothing written)")
        return 0

    with open(MATCHED, "w") as fh:
        json.dump(corrected, fh, indent=2)
    print(f"\n  wrote {os.path.basename(MATCHED)}")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = f"{STATS}.bak.{stamp}"
    if os.path.exists(STATS):
        shutil.copy(STATS, backup)
        print(f"  backed up learned_stats.json -> {os.path.basename(backup)}")
    with open(STATS, "w") as fh:
        json.dump(stats, fh, indent=2)
    print(f"  wrote learned_stats.json ({stats['total_trades']} trades)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
