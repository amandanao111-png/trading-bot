#!/usr/bin/env python3
"""broker_view.py — the READ-TIME view of the broker-derived ledger.

WHY THIS EXISTS (2026-11-22, Step 3 of JOURNAL_COVERAGE_AUDIT.md)
------------------------------------------------------------------
The audit proved the gap between the journal's realised P&L (-$6,226.29) and
the broker's cash P&L (+$38,589.73) is ROW ABSENCE: `trade_journal.json` only
ever recorded the CURRENT bot process's decisions, so 1,832 of the broker's
1,879 fills have no journal row at all.

So the split is:

  * the BROKER owns quantity, price, realised P&L, positions and notional;
  * the JOURNAL owns WHY a trade was taken (signal / confidence / reasons).

This module is the consumer-facing layer on top of `broker_ledger.py`:

  * `aggregate_orders()` — the broker's ledger is one row per FILL, so a
    62-share exit that arrived in 7 partial fills is 7 fill-level round
    trips. ONE TRADE IS ONE EXIT ORDER, so the fill-level rows are
    aggregated by (symbol, exit_order_id) before anything is reported.
    Without this, a single SLV exit would look like 7 losing trades and
    would trip the optimiser's auto-blacklist rule.
  * `build_view()` — the aggregated trades, LEFT JOINed with the journal's
    signal metadata. Broker-derived numbers are never overwritten.
  * `load_view()` — the READ-TIME entry point. It loads the ledger artifact
    and the journal and recomputes the WHOLE view on every read, exactly
    like `journal_matcher.load_reconciled()` recomputes the reconciliation
    on every read (commit 2d4fc35). The agreement with the broker is
    therefore live, not a snapshot artifact.
  * `open_positions()`, `realised_pnl()`, `notional()` — the numbers the
    consumers (bot_status_digest, auto_optimizer) report.

READ-ONLY GUARANTEES
---------------------
This module never writes a file, never calls the broker, and never touches
an order endpoint. `trade_journal.json` is READ, never written. The only
files it reads are `broker_fills.json` / `broker_trades.json` /
`broker_ledger_last.json` (generated artifacts) and `trade_journal.json`.

Usage:
    venv/bin/python3 -c "import broker_view as bv; v,s = bv.load_view(); print(s)"
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone

import broker_ledger as bl

TB = os.path.dirname(os.path.abspath(__file__))
FILLS_FILE = os.path.join(TB, "broker_fills.json")
TRADES_FILE = os.path.join(TB, "broker_trades.json")
LAST_FILE = os.path.join(TB, "broker_ledger_last.json")
JOURNAL_FILE = os.path.join(TB, "trade_journal.json")

# Journal join tolerances (same shape as broker_ledger's).
JOIN_WINDOW_DAYS = bl.JOIN_WINDOW_DAYS
JOIN_QTY_TOL_RATIO = bl.JOIN_QTY_TOL_RATIO
JOIN_QTY_TOL_ABS = bl.JOIN_QTY_TOL_ABS

# The journal records a trade a few seconds AFTER the broker's fill, so a
# small gap between the ledger's last fill and the journal's newest row is
# the same trade. A bigger gap means the ledger predates a trade.
STALE_TOLERANCE_SECONDS = 900


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _num(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out


def _read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def _ts_naive_utc(value):
    """Timestamp -> naive UTC ISO string ('2026-11-20T17:33:53').

    The journal writes naive UTC wall-clock, the broker writes UTC with a
    'Z'. Both are normalised to the SAME naive UTC convention so the two
    sources can be compared without a timezone offset creeping in.
    """
    dt = bl._parse_ts(value)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _dt(value):
    return bl._parse_ts(value)


# --------------------------------------------------------------------------
# aggregation: fill-level round trips -> one row per EXIT ORDER
# --------------------------------------------------------------------------
def aggregate_orders(trades):
    """Aggregate fill-level round trips into one trade per exit order.

    `broker_ledger.derive_trades()` returns one row per fill-to-fill match,
    so a partially filled exit becomes many rows. A TRADE is one exit
    decision = one exit ORDER, so the rows are grouped by
    (symbol, exit_order_id) and their quantities, prices and P&L are
    summed / weighted-averaged.

    Open lots (no exit yet) are returned separately, grouped by symbol.
    """
    groups = defaultdict(list)
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        if not trade.get("closed"):
            continue
        key = (trade.get("symbol"),
               trade.get("exit_order_id") or trade.get("exit_fill_id")
               or trade.get("exit_timestamp"))
        groups[key].append(trade)

    out = []
    for key in sorted(groups, key=lambda k: (str(k[0]), str(k[1]))):
        legs = groups[key]
        qty = sum(_num(leg.get("qty")) for leg in legs)
        if qty <= 0:
            continue
        entry_cost = sum(_num(leg.get("entry_price")) * _num(leg.get("qty"))
                         for leg in legs)
        exit_notional = sum(_num(leg.get("exit_price")) * _num(leg.get("qty"))
                            for leg in legs)
        entry_stamps = [leg.get("entry_timestamp") for leg in legs
                        if leg.get("entry_timestamp")]
        exit_stamps = [leg.get("exit_timestamp") for leg in legs
                       if leg.get("exit_timestamp")]
        out.append({
            "symbol": legs[0].get("symbol"),
            "side": legs[0].get("side"),
            "qty": qty,
            "entry_price": entry_cost / qty,
            "exit_price": exit_notional / qty,
            "realised_pnl": round(sum(_num(leg.get("realised_pnl"))
                                      for leg in legs), 6),
            "entry_timestamp": min(entry_stamps) if entry_stamps else None,
            "exit_timestamp": max(exit_stamps) if exit_stamps else None,
            "entry_order_id": legs[0].get("entry_order_id"),
            "exit_order_id": legs[0].get("exit_order_id"),
            "exit_fill_id": legs[0].get("exit_fill_id"),
            "legs": len(legs),
            "closed": True,
            "source": "broker_fill",
        })

    # residual open lots, grouped per symbol
    open_lots = defaultdict(lambda: {"qty": 0.0, "cost": 0.0, "lots": 0,
                                     "side": None, "opened_at": None})
    for trade in trades or []:
        if not isinstance(trade, dict) or trade.get("closed"):
            continue
        symbol = trade.get("symbol")
        if not symbol:
            continue
        lot = open_lots[symbol]
        qty = _num(trade.get("open_qty"))
        lot["qty"] += qty
        lot["cost"] += qty * _num(trade.get("entry_price"))
        lot["lots"] += 1
        lot["side"] = trade.get("side") or lot["side"]
        stamp = trade.get("entry_timestamp")
        if stamp and (lot["opened_at"] is None or str(stamp) < str(lot["opened_at"])):
            lot["opened_at"] = stamp

    positions = {}
    for symbol, lot in open_lots.items():
        qty = lot["qty"]
        positions[symbol] = {
            "symbol": symbol,
            "side": lot["side"],
            "qty": qty if lot["side"] == "long" else -qty,
            "avg_price": (lot["cost"] / qty) if qty else 0.0,
            "cost_basis": lot["cost"],
            "opened_at": _ts_naive_utc(lot["opened_at"]),
            "lots": lot["lots"],
        }
    return out, positions


# --------------------------------------------------------------------------
# the journal LEFT JOIN (order level)
# --------------------------------------------------------------------------
def _journal_index(rows):
    """(symbol, kind) -> [(row_index, row)] for real (non-phantom) rows."""
    index = defaultdict(list)
    for idx, row in enumerate(rows or []):
        if not isinstance(row, dict) or bl._is_phantom(row):
            continue
        kind = str(row.get("type") or "").upper()
        if kind not in ("BUY", "SELL"):
            continue
        index[(row.get("symbol"), kind)].append((idx, row))
    return index


def _match_leg(index, used, symbol, kind, timestamp, candidate_qtys,
               window_days=JOIN_WINDOW_DAYS):
    """Best unused journal row for one leg of a trade, or None.

    `candidate_qtys` is tried in order (the aggregated quantity first, then
    the individual fill quantities), because the journal records the ORDER's
    quantity while the broker ledger is split into partial fills.
    """
    leg_ts = _dt(timestamp)
    if leg_ts is None:
        return None
    best = None
    for target_qty in candidate_qtys:
        target_qty = abs(_num(target_qty))
        if target_qty <= 0:
            continue
        tol = max(JOIN_QTY_TOL_ABS, JOIN_QTY_TOL_RATIO * target_qty)
        for row_idx, row in index.get((symbol, kind), []):
            if row_idx in used:
                continue
            row_qty = abs(_num(row.get("qty")))
            if abs(row_qty - target_qty) > tol:
                continue
            row_ts = _dt(row.get("timestamp"))
            if row_ts is None:
                continue
            delta = abs((row_ts - leg_ts).total_seconds())
            if delta > window_days * 86400.0:
                continue
            score = (abs(row_qty - target_qty), delta)
            if best is None or score < best[0]:
                best = (score, row_idx, row)
        if best is not None:
            break
    if best is None:
        return None
    used.add(best[1])
    return best[1], best[2]


def join_journal(trades, journal_rows, window_days=JOIN_WINDOW_DAYS):
    """LEFT JOIN the journal's signal metadata onto the aggregated trades.

    Broker-derived numbers (qty, prices, realised P&L) are NEVER touched.
    Where no journal row matches, every journal field stays None.

    Returns (trades, stats).
    """
    rows = [r for r in (journal_rows or []) if isinstance(r, dict)]
    index = _journal_index(rows)
    used = set()
    matched = 0

    for trade in trades or []:
        long_side = trade.get("side") == "long"
        entry_kind = "BUY" if long_side else "SELL"
        exit_kind = "SELL" if long_side else "BUY"

        entry = _match_leg(index, used, trade.get("symbol"), entry_kind,
                           trade.get("entry_timestamp"),
                           [trade.get("qty"), trade.get("qty")], window_days)
        exit_leg = _match_leg(index, used, trade.get("symbol"), exit_kind,
                              trade.get("exit_timestamp"),
                              [trade.get("qty")], window_days)

        trade["entry_signal"] = None
        trade["confidence"] = None
        trade["reasons"] = None
        trade["exit_reason"] = None
        trade["journal_entry_row"] = None
        trade["journal_exit_row"] = None
        trade["journal_matched"] = False

        if entry:
            idx, row = entry
            trade["entry_signal"] = row.get("signal")
            trade["confidence"] = row.get("confidence")
            trade["reasons"] = row.get("reasons")
            trade["journal_entry_row"] = idx
        if exit_leg:
            idx, row = exit_leg
            trade["exit_reason"] = row.get("exit_reason") or row.get("signal")
            trade["journal_exit_row"] = idx
        if entry or exit_leg:
            trade["journal_matched"] = True
            matched += 1

    stats = {
        "journal_rows": len(rows),
        "trades": len(trades or []),
        "trades_with_journal_signal": matched,
        "trades_without_journal_signal": len(trades or []) - matched,
    }
    return trades, stats


# --------------------------------------------------------------------------
# building the view
# --------------------------------------------------------------------------
def build_view(fills=None, journal_rows=None):
    """Build the broker-derived trade view.

    `fills` are the broker's fill rows; `journal_rows` the raw journal rows.
    Returns (trades, positions, summary).
    """
    fills = fills if fills is not None else []
    journal_rows = journal_rows if journal_rows is not None else []

    fill_level, fill_summary = bl.derive_trades(fills)
    trades, positions = aggregate_orders(fill_level)
    trades, join_stats = join_journal(trades, journal_rows)

    for trade in trades:
        trade["pnl"] = trade["realised_pnl"]
        trade["timestamp"] = _ts_naive_utc(trade.get("exit_timestamp"))
        # The optimiser buckets its per-signal stats on `signal`. The
        # journal's exit rows carry the EXIT REASON there, so the exit
        # reason is the signal of a closed trade (the entry attribution is
        # kept separately in `entry_signal`).
        trade["signal"] = trade.get("exit_reason") or trade.get("entry_signal") \
            or "unknown"

    realised = round(sum(_num(t.get("realised_pnl")) for t in trades), 2)
    cash = bl.cash_pnl(fills)
    notional = round(sum(_num(f.get("qty")) * _num(f.get("price"))
                         for f in fills), 2)
    open_cost = round(sum(_num(p.get("cost_basis")) for p in positions.values()), 2)

    summary = {
        "ok": True,
        "fills": len(fills),
        "trades": len(trades),
        "open_positions": len(positions),
        "realised_pnl": realised,
        "cash_pnl": cash,
        "notional": notional,
        "open_lot_cost_basis": open_cost,
        "identity_realised_minus_cash_equals_open_cost":
            round(realised - cash - open_cost, 6),
        "journal_join": join_stats,
    }
    return trades, positions, summary


def load_view(fills_path=FILLS_FILE, trades_path=TRADES_FILE,
              last_path=LAST_FILE, journal_path=JOURNAL_FILE):
    """The broker-derived view, computed at READ TIME. Never raises.

    Reads the generated ledger artifact and the raw journal, then rebuilds
    the whole view — the same "live, not a snapshot" pattern as
    `journal_matcher.load_reconciled()`.

    Returns (trades, positions, summary). `summary["ok"]` is False when
    the ledger artifact is missing or unusable; the callers then fall back
    to the journal.
    """
    summary = {"ok": False, "source": None}
    try:
        fills = _read_json(fills_path, None)
        source = "broker_fills.json"
        if not isinstance(fills, list) or not fills:
            # Fall back to the fill-level derived trades (same row shape as
            # derive_trades() output, plus the open lots).
            derived = _read_json(trades_path, None)
            source = "broker_trades.json"
            if not isinstance(derived, list) or not derived:
                summary["error"] = "no broker ledger artifact"
                return [], {}, summary
            fill_level = derived
            fills = []
        else:
            fill_level = None

        journal_rows = bl.load_journal_rows(journal_path)
        last = _read_json(last_path, {}) or {}

        if fill_level is None:
            trades, positions, summary = build_view(fills, journal_rows)
        else:
            trades, positions = aggregate_orders(fill_level)
            trades, join_stats = join_journal(trades, journal_rows)
            for trade in trades:
                trade["pnl"] = trade["realised_pnl"]
                trade["timestamp"] = _ts_naive_utc(trade.get("exit_timestamp"))
                trade["signal"] = trade.get("exit_reason") \
                    or trade.get("entry_signal") or "unknown"
            realised = round(sum(_num(t.get("realised_pnl")) for t in trades), 2)
            summary = {
                "ok": True,
                "fills": len(last.get("symbol_list") or []),
                "trades": len(trades),
                "open_positions": len(positions),
                "realised_pnl": realised,
                "cash_pnl": last.get("cash_pnl"),
                "notional": last.get("notional"),
                "open_lot_cost_basis": last.get("open_lot_cost_basis"),
                "journal_join": join_stats,
            }

        summary["source"] = source
        summary["generated_at"] = last.get("generated_at")
        summary["last_fill"] = last.get("last_fill")
        summary["fees"] = last.get("fees")
        summary["net_cash_pnl"] = last.get("net_cash_pnl")
        if summary.get("cash_pnl") is not None and summary.get("fees") is not None:
            summary["net_cash_pnl"] = round(summary["cash_pnl"]
                                             + summary["fees"], 2)
        summary["broker_open_positions"] = last.get("open_positions_broker")
        summary["open_positions_match"] = last.get("open_positions_match")

        # Freshness: the journal's newest row must not be newer than the
        # ledger's last fill, otherwise the ledger predates a trade.
        newest_journal = None
        for row in journal_rows or []:
            if not isinstance(row, dict):
                continue
            stamp = _dt(row.get("timestamp"))
            if stamp and (newest_journal is None or stamp > newest_journal):
                newest_journal = stamp
        ledger_last = _dt(last.get("last_fill"))
        summary["journal_newest_row"] = (
            newest_journal.isoformat() if newest_journal else None)
        # The journal records a trade a few seconds AFTER the fill, so a
        # tiny gap is the same trade, not a stale ledger. Anything bigger
        # than STALE_TOLERANCE_SECONDS means the ledger predates a trade.
        gap = ((newest_journal - ledger_last).total_seconds()
               if newest_journal and ledger_last else 0.0)
        summary["ledger_gap_seconds"] = round(gap, 3)
        summary["stale"] = bool(gap > STALE_TOLERANCE_SECONDS)
        return trades, positions, summary
    except Exception as exc:                       # pragma: no cover - safety
        summary = {"ok": False, "error": repr(exc)}
        return [], {}, summary


# --------------------------------------------------------------------------
# the numbers consumers report
# --------------------------------------------------------------------------
def open_positions(positions):
    """The broker-derived open book: {symbol: {qty, avg_price, ...}}."""
    out = {}
    for symbol, pos in (positions or {}).items():
        if not isinstance(pos, dict):
            continue
        qty = _num(pos.get("qty"))
        if abs(qty) < 1e-9:
            continue
        out[symbol] = {
            "qty": qty,
            "avg_price": _num(pos.get("avg_price")),
            "side": pos.get("side") or ("long" if qty > 0 else "short"),
            "cost_basis": _num(pos.get("cost_basis")),
            "opened_at": pos.get("opened_at"),
        }
    return out


def realised_pnl(trades):
    """Total realised P&L of the broker-derived trades."""
    return round(sum(_num(t.get("realised_pnl")) for t in trades or []), 2)


def notional(fills):
    """Gross notional traded (both sides) over the broker's fills."""
    return round(sum(_num(f.get("qty")) * _num(f.get("price"))
                     for f in fills or []), 2)


def main():
    trades, positions, summary = load_view()
    print(json.dumps(summary, indent=2, default=str))
    print("\nOPEN POSITIONS (broker-derived):")
    for symbol, pos in open_positions(positions).items():
        print(f"  {symbol}: {pos['qty']:g} @ {pos['avg_price']:.2f} "
              f"opened {pos['opened_at']}")
    print(f"\nrealised P&L (FIFO, broker fills): ${summary.get('realised_pnl'):,.2f}")
    print(f"cash P&L                        : ${summary.get('cash_pnl') or 0:,.2f}")
    print(f"net cash P&L                    : ${summary.get('net_cash_pnl') or 0:,.2f}")
    print(f"notional traded                 : ${summary.get('notional') or 0:,.2f}")
    print(f"journal attribution             : "
          f"{summary.get('journal_join', {}).get('trades_with_journal_signal')} of "
          f"{summary.get('journal_join', {}).get('trades')} trades")


if __name__ == "__main__":
    main()
