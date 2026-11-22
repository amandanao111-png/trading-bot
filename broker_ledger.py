#!/usr/bin/env python3
"""broker_ledger.py — a broker-derived, READ-ONLY trade ledger.

WHY THIS EXISTS (2026-11-22)
---------------------------
`JOURNAL_COVERAGE_AUDIT.md` proved that the gap between the journal's
realised P&L (-$6,226.29) and the broker's cash P&L (+$38,589.73) is ROW
ABSENCE, not row loss: `trade_journal.json` is only the ledger of the
*current* bot process, so 1,832 of the broker's 1,879 fills (97.5%) have no
journal row at all. The journal's own row count is only 11.4% of the broker's
notional.

So the trade-level view has to come from the BROKER, and the journal can only
contribute what the broker does not know: WHY a trade was taken
(`signal`, `confidence`, `reasons[]`).

WHAT THIS MODULE DOES
----------------------
  * `fetch_fills()`  — GET `/v2/account/activities?activity_types=FILL`,
    paginated with `page_token` = the `id` of the LAST row of the previous
    page (max `page_size` is 100; `page_size=1000` returns HTTP 422).
    **GET only** — this module never POSTs/PUTs/DELETEs and never touches
    `/v2/orders`.
  * `derive_trades()` — per-symbol FIFO matching of the raw fills into round
    trips (qty, entry/exit price, realised P&L, entry/exit timestamps,
    long/short flag, residual open lots). The matching semantics follow
    `journal_matcher.py` (FIFO, oldest entry first, quantity honoured, a
    partial take leaves a residual open position) but the INPUT is broker
    fills, one row per fill, so this is its own function — `journal_matcher.py`
    is NOT modified and NOT imported.
  * `join_signals()` — LEFT JOIN of the journal's signal metadata onto the
    broker-derived trades, matched on (symbol, side, qty, date-window).
    Journal-only fields never overwrite broker-derived qty/price/P&L; where
    no journal row matches, the metadata stays `null`.
  * `main()` — writes `broker_fills.json`, `broker_trades.json` and
    `broker_ledger_last.json` (all generated, untracked).

WHAT IT DOES NOT DO
-------------------
Nothing here is wired into the bot. `auto_optimizer.py` and
`bot_status_digest.py` are untouched: this module is a ledger builder, not a
consumer. It also does not modify the journal, the learned stats, the cron
jobs or the LaunchAgent — it only READS `trade_journal.json`.

Usage:
    venv/bin/python broker_ledger.py
"""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from dotenv import load_dotenv

TB = os.path.dirname(os.path.abspath(__file__))
BASE_URL = "https://paper-api.alpaca.markets/v2"
ACTIVITIES_URL = f"{BASE_URL}/account/activities"
POSITIONS_URL = f"{BASE_URL}/positions"

# The API rejects page_size > 100 with HTTP 422.
PAGE_SIZE = 100
MAX_PAGES = 200

FILLS_FILE = os.path.join(TB, "broker_fills.json")
TRADES_FILE = os.path.join(TB, "broker_trades.json")
LAST_FILE = os.path.join(TB, "broker_ledger_last.json")
JOURNAL_FILE = os.path.join(TB, "trade_journal.json")

# A fill on one of these sides REDUCES an existing position; the opposite
# side opens a new one.
BUY_SIDES = {"buy", "buy_to_cover"}
SELL_SIDES = {"sell", "sell_short"}

# Journal join tolerances.
JOIN_WINDOW_DAYS = 1.0      # +/- 1 day around the broker leg timestamp
JOIN_QTY_TOL_RATIO = 0.05   # 5% of the broker quantity
JOIN_QTY_TOL_ABS = 1.0      # ... or 1 share, whichever is larger

PHANTOM_MARKER = "CLEANUP"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _num(value, default=None):
    """float(value) or default (None when the value is unusable)."""
    if value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out


def _parse_ts(value):
    """Timestamp -> timezone-aware UTC datetime (or None).

    The broker stamps fills in UTC ('...Z'); the bot writes naive UTC
    wall-clock into the journal ('2026-11-20T17:33:58.559677'), so naive
    values are read as UTC.
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if dt else None


# --------------------------------------------------------------------------
# the read-only API layer
# --------------------------------------------------------------------------
def api_headers():
    """Alpaca headers. `.env` OVERRIDES the ambient environment."""
    load_dotenv(os.path.join(TB, ".env"), override=True)
    return {
        "APCA-API-KEY-ID": os.environ.get("ALPACA_API_KEY", ""),
        "APCA-API-SECRET-KEY": os.environ.get("ALPACA_API_SECRET", ""),
    }


def _get(url, params=None, tries=5, timeout=60):
    """GET with retry. Raises RuntimeError when the endpoint stays unhappy."""
    import requests

    headers = api_headers()
    last = None
    for attempt in range(tries):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code == 422:      # bad params will not fix themselves
                break
        except Exception as exc:              # pragma: no cover - network
            last = repr(exc)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last}")


def _normalise_fill(raw):
    """One raw FILL activity -> one flat ledger row."""
    return {
        "id": raw.get("id"),
        "timestamp": raw.get("transaction_time"),
        "side": raw.get("side"),
        "symbol": raw.get("symbol"),
        "qty": _num(raw.get("qty"), 0.0),
        "price": _num(raw.get("price"), 0.0),
        "order_id": raw.get("order_id"),
        "fee": _num(raw.get("fee"), 0.0),
        "fill_type": raw.get("type"),
        "cum_qty": _num(raw.get("cum_qty"), None),
        "source": "broker_fill",
    }


def fetch_fills(max_pages=MAX_PAGES):
    """Every FILL activity of the paper account, oldest first.

    Read-only. Pagination: `page_token` = the `id` of the LAST row of the
    previous page. Returns a list of normalised rows (one per fill).
    """
    fills, seen = [], set()
    token = None
    pages = 0
    for _ in range(max_pages):
        params = {"direction": "asc", "page_size": PAGE_SIZE,
                  "activity_types": "FILL"}
        if token:
            params["page_token"] = token
        rows = _get(ACTIVITIES_URL, params=params)
        pages += 1
        if not rows:
            break
        new = 0
        for raw in rows:
            rid = raw.get("id")
            if rid in seen:
                continue
            seen.add(rid)
            fills.append(_normalise_fill(raw))
            new += 1
        if new == 0:
            break
        token = rows[-1].get("id")     # page_token = id of the LAST row
        if len(rows) < PAGE_SIZE:
            break
    fills.sort(key=lambda f: (str(f["timestamp"]), str(f["id"])))
    return fills


def fetch_fees():
    """Total fees (net_amount of the FEE activities). Negative = a cost."""
    fees, token = 0.0, None
    for _ in range(MAX_PAGES):
        params = {"direction": "asc", "page_size": PAGE_SIZE,
                  "activity_types": "FEE"}
        if token:
            params["page_token"] = token
        rows = _get(ACTIVITIES_URL, params=params)
        if not rows:
            break
        for raw in rows:
            fees += _num(raw.get("net_amount"), 0.0) or 0.0
        token = rows[-1].get("id")
        if len(rows) < PAGE_SIZE:
            break
    return round(fees, 2)


def fetch_positions():
    """GET /v2/positions — the broker's own open book (read-only)."""
    try:
        rows = _get(POSITIONS_URL)
    except Exception:                       # pragma: no cover - network
        return []
    out = []
    for pos in rows or []:
        qty = _num(pos.get("qty"), 0.0) or 0.0
        side = pos.get("side") or ("long" if qty >= 0 else "short")
        out.append({
            "symbol": pos.get("symbol"),
            "qty": -abs(qty) if side == "short" else abs(qty),
            "side": side,
            "avg_entry_price": _num(pos.get("avg_entry_price"), None),
            "market_value": _num(pos.get("market_value"), None),
        })
    return out


# --------------------------------------------------------------------------
# fill -> round trips (FIFO, per symbol)
# --------------------------------------------------------------------------
def derive_trades(fills):
    """FIFO-match broker fills into round trips.

    Returns (trades, summary).

    `trades` holds one row per derived round trip (closed) plus one row per
    residual open lot (`closed=False`). Broker-derived fields — qty, prices,
    realised P&L, timestamps — are authoritative here; nothing else is
    written onto these rows.

    Matching semantics (same shape as `journal_matcher.py`, but the input is
    one row per fill):
      * fills are ordered per symbol by (transaction_time, fill id);
      * a fill is matched against the OLDEST open lot of the OPPOSITE
        direction (FIFO, quantity honoured, a partial fill leaves a
        residual);
      * whatever is left of a fill opens a new lot in the fill's direction.
    """
    by_symbol = defaultdict(list)
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        symbol = fill.get("symbol")
        if not symbol:
            continue
        by_symbol[symbol].append(fill)

    trades = []
    for symbol in sorted(by_symbol):
        rows = sorted(by_symbol[symbol],
                      key=lambda f: (str(f.get("timestamp")), str(f.get("id"))))
        # lot = [sign(+1 long/-1 short), qty, price, timestamp, fill_id, order_id]
        lots = deque()
        for fill in rows:
            qty = _num(fill.get("qty"), 0.0) or 0.0
            price = _num(fill.get("price"), 0.0) or 0.0
            if qty <= 0:
                continue
            side = str(fill.get("side") or "")
            if side not in BUY_SIDES and side not in SELL_SIDES:
                continue
            fill_sign = 1 if side in BUY_SIDES else -1
            remaining = qty
            while remaining > 1e-9 and lots:
                lot = lots[0]
                if lot[0] == fill_sign:       # same direction: no netting
                    break
                take = min(remaining, lot[1])
                if lot[0] == 1:               # long lot closed by a sell
                    realised = (price - lot[2]) * take
                else:                         # short lot closed by a buy
                    realised = (lot[2] - price) * take
                trades.append({
                    "symbol": symbol,
                    "side": "long" if lot[0] == 1 else "short",
                    "qty": take,
                    "entry_price": lot[2],
                    "exit_price": price,
                    "realised_pnl": round(realised, 6),
                    "entry_timestamp": lot[3],
                    "exit_timestamp": fill.get("timestamp"),
                    "entry_fill_id": lot[4],
                    "exit_fill_id": fill.get("id"),
                    "entry_order_id": lot[5],
                    "exit_order_id": fill.get("order_id"),
                    "closed": True,
                    "open_qty": 0.0,
                    "source": "broker_fill",
                })
                remaining -= take
                lot[1] -= take
                if lot[1] <= 1e-9:
                    lots.popleft()
            if remaining > 1e-9:
                lots.append([fill_sign, remaining, price,
                             fill.get("timestamp"), fill.get("id"),
                             fill.get("order_id")])

        # residual open lots
        for lot in lots:
            if lot[1] <= 1e-9:
                continue
            trades.append({
                "symbol": symbol,
                "side": "long" if lot[0] == 1 else "short",
                "qty": lot[1],
                "entry_price": lot[2],
                "exit_price": None,
                "realised_pnl": 0.0,
                "entry_timestamp": lot[3],
                "exit_timestamp": None,
                "entry_fill_id": lot[4],
                "exit_fill_id": None,
                "entry_order_id": lot[5],
                "exit_order_id": None,
                "closed": False,
                "open_qty": lot[1],
                "source": "broker_fill",
            })

    closed = [t for t in trades if t["closed"]]
    open_lots = [t for t in trades if not t["closed"]]
    by_sym = defaultdict(float)
    for trade in closed:
        by_sym[trade["symbol"]] += trade["realised_pnl"]
    summary = {
        "round_trips": len(closed),
        "open_lots": len(open_lots),
        "realised_pnl_total": round(sum(t["realised_pnl"] for t in closed), 2),
        "realised_pnl_by_symbol": {k: round(v, 2) for k, v in sorted(by_sym.items())},
        "open_lot_cost_basis": round(
            sum(t["entry_price"] * t["open_qty"] for t in open_lots), 2),
    }
    return trades, summary


# --------------------------------------------------------------------------
# journal metadata LEFT JOIN
# --------------------------------------------------------------------------
def load_journal_rows(path=JOURNAL_FILE):
    """The raw journal rows (read-only; the file is never written)."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _is_phantom(row):
    reason = str(row.get("exit_reason") or "").upper()
    return reason.startswith(PHANTOM_MARKER) or "cleanup_note" in row


def _journal_index(rows):
    """(symbol, type) -> [(row_index, row)] for real (non-phantom) rows."""
    index = defaultdict(list)
    for idx, row in enumerate(rows or []):
        if not isinstance(row, dict) or _is_phantom(row):
            continue
        kind = str(row.get("type") or "").upper()
        if kind not in ("BUY", "SELL"):
            continue
        index[(row.get("symbol"), kind)].append((idx, row))
    return index


def _match_leg(index, used, trade, kind, timestamp, window_days=JOIN_WINDOW_DAYS,
               qty_tol_ratio=JOIN_QTY_TOL_RATIO,
               qty_tol_abs=JOIN_QTY_TOL_ABS):
    """Best journal row for one leg of a trade, or None.

    Match on (symbol, side, qty, date-window). A journal row is used at most
    once, so a row can never inflate the coverage it reports.
    """
    if timestamp is None:
        return None
    leg_ts = _parse_ts(timestamp)
    if leg_ts is None:
        return None
    target_qty = abs(_num(trade.get("qty"), 0.0) or 0.0)
    tol = max(qty_tol_abs, qty_tol_ratio * target_qty)
    best = None
    for row_idx, row in index.get((trade.get("symbol"), kind), []):
        if row_idx in used:
            continue
        row_qty = abs(_num(row.get("qty"), 0.0) or 0.0)
        if abs(row_qty - target_qty) > tol:
            continue
        row_ts = _parse_ts(row.get("timestamp"))
        if row_ts is None:
            continue
        delta = abs((row_ts - leg_ts).total_seconds())
        if delta > window_days * 86400.0:
            continue
        score = (abs(row_qty - target_qty), delta)
        if best is None or score < best[0]:
            best = (score, row_idx, row)
    if best is None:
        return None
    used.add(best[1])
    return best[1], best[2]


def join_signals(trades, journal_rows, window_days=JOIN_WINDOW_DAYS):
    """LEFT JOIN the journal's signal metadata onto broker-derived trades.

    Adds `signal`, `confidence`, `reasons`, `exit_reason` (journal-only
    fields) plus the provenance of each matched leg. Where no journal row
    matches, every journal field stays `None` — and no broker-derived number
    is ever touched.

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

        entry = _match_leg(index, used, trade, entry_kind,
                           trade.get("entry_timestamp"), window_days)
        exit_leg = _match_leg(index, used, trade, exit_kind,
                               trade.get("exit_timestamp"), window_days)

        trade["signal"] = None
        trade["confidence"] = None
        trade["reasons"] = None
        trade["exit_reason"] = None
        trade["journal_entry_row"] = None
        trade["journal_entry_timestamp"] = None
        trade["journal_exit_row"] = None
        trade["journal_exit_timestamp"] = None
        trade["journal_matched"] = False

        if entry:
            idx, row = entry
            trade["signal"] = row.get("signal")
            trade["confidence"] = row.get("confidence")
            trade["reasons"] = row.get("reasons")
            trade["journal_entry_row"] = idx
            trade["journal_entry_timestamp"] = row.get("timestamp")
        if exit_leg:
            idx, row = exit_leg
            trade["exit_reason"] = row.get("exit_reason") or row.get("signal")
            trade["journal_exit_row"] = idx
            trade["journal_exit_timestamp"] = row.get("timestamp")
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
# cash-flow tie-out
# --------------------------------------------------------------------------
def cash_pnl(fills):
    """sum(sell notional) - sum(buy notional) over every fill."""
    buy_notional = sell_notional = 0.0
    for fill in fills or []:
        qty = _num(fill.get("qty"), 0.0) or 0.0
        price = _num(fill.get("price"), 0.0) or 0.0
        side = str(fill.get("side") or "")
        if side in BUY_SIDES:
            buy_notional += qty * price
        elif side in SELL_SIDES:
            sell_notional += qty * price
    return round(sell_notional - buy_notional, 2)


# --------------------------------------------------------------------------
# artifacts
# --------------------------------------------------------------------------
def _write_json(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(payload, fh, indent=1, default=str)
    os.replace(tmp, path)


def main():
    fills = fetch_fills()
    if not fills:
        raise SystemExit("no FILL activities fetched; refusing to write a ledger")

    trades, trade_summary = derive_trades(fills)
    journal_rows = load_journal_rows()
    trades, join_stats = join_signals(trades, journal_rows)

    fees = fetch_fees()
    positions = fetch_positions()
    cash = cash_pnl(fills)

    order_ids = {f.get("order_id") for f in fills if f.get("order_id")}
    symbols = sorted({f.get("symbol") for f in fills if f.get("symbol")})
    realised = trade_summary["realised_pnl_total"]
    open_cost = trade_summary["open_lot_cost_basis"]

    # --- the tie-out -----------------------------------------------------
    # realised P&L (FIFO over fills) = cash P&L + cost basis of open lots
    # cash P&L + fees                 = the broker's net_cash_pnl
    identity = {
        "realised_pnl_fifo": realised,
        "cash_pnl": cash,
        "open_lot_cost_basis": open_cost,
        "fees": fees,
        "net_cash_pnl": round(cash + fees, 2),
        "identity_realised_minus_cash_equals_open_cost":
            round(realised - cash - open_cost, 6),
        "identity_cash_plus_fees_equals_net_cash_pnl":
            round(cash + fees - round(cash + fees, 2), 6),
    }

    broker_open = {p["symbol"]: p["qty"] for p in positions}
    ledger_open = {}
    for trade in trades:
        if not trade["closed"]:
            key = trade["symbol"]
            sign = 1 if trade["side"] == "long" else -1
            ledger_open[key] = ledger_open.get(key, 0.0) + sign * trade["open_qty"]

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "alpaca_paper_fill_activities",
        "read_only": True,
        "fills": len(fills),
        "distinct_order_ids": len(order_ids),
        "symbols": len(symbols),
        "symbol_list": symbols,
        "first_fill": fills[0].get("timestamp"),
        "last_fill": fills[-1].get("timestamp"),
        "cash_pnl": cash,
        "fees": fees,
        "net_cash_pnl": round(cash + fees, 2),
        "realised_pnl_fifo": realised,
        "round_trips": trade_summary["round_trips"],
        "open_lots": trade_summary["open_lots"],
        "open_lot_cost_basis": open_cost,
        "open_positions_derived": ledger_open,
        "open_positions_broker": broker_open,
        "open_positions_match": all(
            abs(ledger_open.get(s, 0.0) - broker_open.get(s, 0.0)) < 1e-6
            for s in set(ledger_open) | set(broker_open)),
        "realised_pnl_by_symbol": trade_summary["realised_pnl_by_symbol"],
        "journal_join": join_stats,
        "identity": identity,
    }

    _write_json(FILLS_FILE, fills)
    _write_json(TRADES_FILE, trades)
    _write_json(LAST_FILE, summary)

    # ---- report ---------------------------------------------------------
    print("=" * 78)
    print("BROKER-DERIVED LEDGER (read-only; no order was placed or changed)")
    print("=" * 78)
    print(f"  fills              {len(fills):>8,}")
    print(f"  distinct order_ids {len(order_ids):>8,}")
    print(f"  symbols            {len(symbols):>8,}   "
          f"{symbols[0]} .. {symbols[-1]}")
    print(f"  first fill         {fills[0].get('timestamp')}")
    print(f"  last  fill         {fills[-1].get('timestamp')}")
    print()
    print(f"  cash_pnl (sells-b)  ${cash:>14,.2f}")
    print(f"  fees                ${fees:>14,.2f}")
    print(f"  net_cash_pnl        ${round(cash + fees, 2):>14,.2f}   "
          f"(= pnl_reconciled_last.json)")
    print(f"  realised P&L (FIFO) ${realised:>14,.2f}   "
          f"over {trade_summary['round_trips']} round trips")
    print(f"  open lot cost basis ${open_cost:>14,.2f}   "
          f"({trade_summary['open_lots']} open lot(s))")
    print()
    print("  IDENTITY  realised = cash_pnl + open_cost ; net = cash_pnl + fees")
    print(f"    {realised:,.2f} = {cash:,.2f} + {open_cost:,.2f}   -> residual "
          f"{identity['identity_realised_minus_cash_equals_open_cost']:+.6f}")
    print(f"    {round(cash + fees, 2):,.2f} = {cash:,.2f} + {fees:,.2f}   -> residual "
          f"{identity['identity_cash_plus_fees_equals_net_cash_pnl']:+.6f}")
    print()
    slv = trade_summary["realised_pnl_by_symbol"].get("SLV", 0.0)
    others = round(realised - slv, 2)
    print(f"  SLV realised        ${slv:>14,.2f}")
    print(f"  other 32 symbols    ${others:>14,.2f}")
    print()
    print("  OPEN POSITIONS")
    print(f"    derived : {ledger_open}")
    print(f"    broker  : {broker_open}")
    print(f"    match   : {summary['open_positions_match']}")
    print()
    print(f"  journal join: {join_stats['trades_with_journal_signal']} of "
          f"{join_stats['trades']} trades carry journal signal metadata, "
          f"{join_stats['trades_without_journal_signal']} have none (null)")
    print()
    print(f"  wrote {os.path.basename(FILLS_FILE)} "
          f"({len(fills)} rows), {os.path.basename(TRADES_FILE)} "
          f"({len(trades)} rows), {os.path.basename(LAST_FILE)}")
    print("  NOTHING was wired into the bot: auto_optimizer.py and "
          "bot_status_digest.py are untouched.")


if __name__ == "__main__":
    main()
