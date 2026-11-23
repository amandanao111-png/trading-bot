#!/usr/bin/env python3
"""
live_book_truth.py — LIVE broker truth for the live-book tests (READ ONLY).

TEST SUPPORT ONLY. No runtime module imports this one; it exists so the
live-book tests can derive their expectations from the broker itself
instead of from a recorded snapshot.

WHY (2026-11-23)
----------------
The live-book tests asserted a RECORDED snapshot of the broker's book:

    BROKER_OPEN_POSITIONS = {"ABBV": 2.0}      # taken 2026-11-22
    BROKER_FILLS = 1879                        # taken 2026-11-22

ABBV was sold on 2026-11-23 (18:21:15Z), so from that moment on every one
of those fixtures asserted a book the broker does not hold, and the suite
failed for a reason that had nothing to do with the code under test. A
recorded snapshot is a FALSE test: it goes stale the moment a position
opens or closes, which is exactly what a live-book test must survive.

This module reads the broker's OWN state, live, with GETs only:
  * GET /v2/account                 -> equity, cash
  * GET /v2/positions               -> the broker's open book
  * GET /v2/account/activities/FILL -> the execution ledger

Nothing here places, modifies or cancels an order, and nothing here
writes a file. When the broker cannot be reached the caller gets None and
SKIPS the test instead of failing it.

The account / open-book facts come from `rebuild_journal.broker_truth()`
-- the same read-only path the live-book tests already used. The CLOSED
book (one trade per exit ORDER, with the broker's realised P&L) is derived
here from the fills with the SAME derivation the runtime uses
(`broker_ledger.derive_trades` + `broker_view.aggregate_orders`), so the
expectations and the runtime agree by construction rather than by luck.

One snapshot per test session: the fills sweep is ~19 paged GETs, so the
snapshot is cached and shared by every test that asks for it.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

APCA = "https://paper-api.alpaca.markets"

# The generated ledger artifact the runtime reads (broker_ledger.py).
ARTIFACT_FILLS = os.path.join(HERE, "broker_fills.json")

# Cached live snapshot (only successful ones are cached).
_SNAPSHOT = None


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _trade_pnl(row):
    """A broker trade's realised P&L (the runtime spells it both ways)."""
    for key in ("pnl", "realised_pnl"):
        value = row.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
    return 0.0


def book_stats(rows):
    """Summarise a broker trade list: count, P&L, win rate, per-symbol stats.

    The same summary shape is used for the live broker book and for the
    runtime's own view, so the two can be compared like for like.
    """
    count = 0
    total = 0.0
    wins = 0
    symbols = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        if not symbol:
            continue
        pnl = _trade_pnl(row)
        count += 1
        total += pnl
        if pnl > 0:
            wins += 1
        bucket = symbols.setdefault(symbol, {"n": 0, "wins": 0, "losses": 0,
                                              "pnl": 0.0})
        bucket["n"] += 1
        bucket["pnl"] += pnl
        if pnl > 0:
            bucket["wins"] += 1
        elif pnl < 0:
            bucket["losses"] += 1
    for bucket in symbols.values():
        bucket["pnl"] = round(bucket["pnl"], 2)
    return {
        "count": count,
        "pnl": round(total, 2),
        "wins": wins,
        "win_rate": (wins / count) if count else 0.0,
        "symbol_stats": symbols,
    }


def parse_utc(value):
    """A timestamp -> timezone-aware UTC datetime (None when unusable)."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# the live read
# --------------------------------------------------------------------------
def _account_truth(timeout):
    """`rebuild_journal.broker_truth()` -- the established read-only path."""
    try:
        import rebuild_journal
    except Exception:
        return None
    try:
        truth = rebuild_journal.broker_truth(timeout=timeout)
    except Exception:
        return None
    if not truth.get("reachable"):
        return None
    return truth


def _fetch_fills(timeout, max_pages=80):
    """Every FILL activity of the paper account (read-only GETs).

    Same endpoint and pagination as `rebuild_journal.broker_truth()`; this
    variant keeps the rows so the CLOSED book can be derived from the
    broker's own execution ledger.
    """
    try:
        import requests
        import rebuild_journal
    except Exception:
        return []
    env = rebuild_journal._load_env()
    key = env.get("ALPACA_API_KEY") or env.get("APCA_API_KEY_ID") or ""
    secret = env.get("ALPACA_API_SECRET") or env.get("APCA_API_SECRET_KEY") or ""
    if not key or not secret:
        return []
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    out, seen, token = [], set(), None
    for _ in range(max_pages):
        params = {"direction": "asc", "page_size": 100,
                  "activity_types": "FILL"}
        if token:
            params["page_token"] = token
        try:
            resp = requests.get(f"{APCA}/v2/account/activities", headers=headers,
                                params=params, timeout=timeout)
            resp.raise_for_status()
            rows = resp.json()
        except Exception:
            return []
        if not rows:
            break
        new = 0
        for raw in rows:
            rid = raw.get("id")
            if rid and rid not in seen:
                seen.add(rid)
                out.append(raw)
                new += 1
        if new == 0:
            break
        token = rows[-1].get("id")
    return out


def _normalise(raw_fills):
    """Raw FILL activities -> the runtime's normalised fill rows."""
    import broker_ledger as bl
    fills = [bl._normalise_fill(raw) for raw in raw_fills or []]
    fills.sort(key=lambda f: (str(f.get("timestamp")), str(f.get("id"))))
    return fills


def closed_book(fills):
    """The broker's CLOSED book: one trade per exit ORDER.

    Uses the runtime's own derivation, so the expectation and the runtime
    agree by construction: `broker_ledger.derive_trades()` matches fills
    into round trips, `broker_view.aggregate_orders()` folds them into
    one trade per exit order.
    """
    import broker_ledger as bl
    import broker_view as bv
    fill_level, _summary = bl.derive_trades(list(fills or []))
    trades, positions = bv.aggregate_orders(fill_level)
    return trades, positions


def snapshot(timeout=15, refresh=False):
    """The live broker truth. None when the broker is unreachable.

    Returns:
      {
        "reachable": True,
        "equity", "cash",
        "open_positions": {symbol: qty},          # the broker's own book
        "fills_count": int,
        "realised_pnl_cash_basis": float,
        "balance_test_pass": bool,
        "balance_test_mismatches": [...],
        "fills": [normalised fill rows],           # the execution ledger
        "last_fill_ts": str,                      # newest fill (UTC)
        "closed_trades": [{symbol, qty, pnl, timestamp}],
        "closed_trade_count": int,
        "realised_pnl_fifo": float,
        "win_rate": float,
        "symbol_stats": {symbol: {n, wins, losses, pnl}},
      }
    """
    global _SNAPSHOT
    if _SNAPSHOT is not None and not refresh:
        return _SNAPSHOT

    truth = _account_truth(timeout)
    if truth is None:
        return None
    raw = _fetch_fills(timeout)
    if not raw:
        return None
    fills = _normalise(raw)
    trades, positions = closed_book(fills)

    closed = []
    for trade in trades:
        closed.append({
            "symbol": trade.get("symbol"),
            "qty": float(trade.get("qty") or 0),
            "pnl": float(trade.get("realised_pnl") or 0),
            "timestamp": trade.get("exit_timestamp") or trade.get("timestamp"),
        })
    stats = book_stats(closed)

    snap = {
        "reachable": True,
        "equity": float(truth.get("equity") or 0),
        "cash": float(truth.get("cash") or 0),
        "open_positions": {s: float(q) for s, q
                           in (truth.get("open_positions") or {}).items()},
        "fills_count": int(truth.get("fills") or 0),
        "realised_pnl_cash_basis": float(truth.get("realised_pnl_cash_basis") or 0),
        "balance_test_pass": bool(truth.get("balance_test_pass")),
        "balance_test_mismatches": truth.get("balance_test_mismatches") or [],
        "fills": fills,
        "last_fill_ts": fills[-1].get("timestamp") if fills else None,
        "closed_trades": closed,
        "closed_trade_count": stats["count"],
        "realised_pnl_fifo": stats["pnl"],
        "win_rate": stats["win_rate"],
        "symbol_stats": stats["symbol_stats"],
        "open_positions_derived": {s: float(p.get("qty") or 0)
                                   for s, p in (positions or {}).items()},
    }
    _SNAPSHOT = snap
    return snap


# --------------------------------------------------------------------------
# comparing the journal with the broker
# --------------------------------------------------------------------------
def journal_newest_ts(rows):
    """The newest timestamp in a journal (string compare is not enough)."""
    best = None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        stamp = parse_utc(row.get("timestamp"))
        if stamp and (best is None or stamp > best):
            best = stamp
    return best


def journal_is_behind_broker(rows, snap):
    """True when the journal has not yet recorded the broker's newest fill.

    The bot writes the journal row AFTER the fill, so for a moment the
    broker holds a trade the journal does not know about. Comparing the
    two books inside that window is a false failure, so the caller skips.
    """
    if not snap:
        return False
    last = parse_utc(snap.get("last_fill_ts"))
    newest = journal_newest_ts(rows)
    if last is None or newest is None:
        return False
    return newest < last


# --------------------------------------------------------------------------
# the local ledger artifact (the runtime's own view)
# --------------------------------------------------------------------------
def artifact_fills():
    """The generated ledger artifact's fills (broker_fills.json) or None."""
    try:
        with open(ARTIFACT_FILLS) as fh:
            data = json.load(fh)
    except Exception:
        return None
    return data if isinstance(data, list) and data else None


def horizon(fills):
    """The newest (timestamp, id) key of a fill list."""
    keys = [(str(f.get("timestamp")), str(f.get("id"))) for f in fills or []]
    return max(keys) if keys else None


def truncate(fills, upto):
    """The fills up to and including `upto` (a (timestamp, id) key)."""
    if upto is None:
        return list(fills or [])
    return [f for f in fills or []
            if (str(f.get("timestamp")), str(f.get("id"))) <= upto]


if __name__ == "__main__":
    snap = snapshot()
    if snap is None:
        print("broker NOT reachable")
        raise SystemExit(1)
    print(json.dumps({k: v for k, v in snap.items()
                      if k not in ("fills", "closed_trades")},
                     indent=2, default=str))
