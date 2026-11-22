#!/usr/bin/env python3
"""journal_matcher.py — reconcile trade_journal.json entry/exit rows.

WHY THIS EXISTS (2026-11-22)
---------------------------
`learning.record_trade()` appends a SELL row with `closed=False` and then
closes the oldest open BUY of that symbol. Two defects fall out of that:

  1. The SELL row itself stays `closed=False` forever. Every consumer that
     reads the journal as a book (bot_status_digest.derive_open_positions)
     treats a non-closed row as live, so each exit leg looks like an OPEN
     position. 30 phantom "open" rows existed while the broker held exactly
     one (ABBV +2).
  2. The matching is "oldest open BUY of that symbol", with no qty check and
     no price check, so an exit can be attached to a BUY it never closed.
     Rows whose BUY predates the journal (or whose qty does not line up) are
     attached anyway.

The result was a ledger that disagreed with the broker in BOTH directions:
phantom open positions AND a phantom realised loss (the stats were built
from rows that no longer described a real trade).

WHAT THIS MODULE DOES
---------------------
`reconcile(rows)` is a PURE function: it takes the raw journal rows and
returns `(corrected_rows, summary)`. It never writes anything and never
mutates its input.

  * Every non-phantom SELL row is treated as an EXIT LEG.
  * Every non-phantom BUY row with qty > 0 is treated as an ENTRY.
  * Exit legs are matched to entries FIFO by timestamp, oldest entry first,
    honouring quantity (a leg may consume only what is left of the entry).
  * A matched entry gets `closed=True` plus `exit_reason`, `exit_timestamp`,
    `exit_price` and a realised `pnl` computed from REAL fill prices
    (`filled_avg_price` / `fill_price` / `price`) — never `signal_price`,
    which is the decision price and was the source of the P&L drift.
  * An exit leg that cannot be matched is flagged
    (`unmatched_exit=True`, `unmatched_reason=...`) and closed, so it can
    never be mistaken for an open position.
  * An entry that is only partially exited stays OPEN with the residual
    quantity exposed as `open_qty`.
  * Phantom rows (`exit_reason` starts with CLEANUP, or a `cleanup_note`)
    are left exactly as they are — they are evidence, not trades.

Usage:
    python3 journal_matcher.py            # print the reconciliation summary
"""
from __future__ import annotations

import copy
import json
import os
from collections import Counter, defaultdict

TB = os.path.dirname(os.path.abspath(__file__))
JOURNAL = os.path.join(TB, "trade_journal.json")

# Never treat these as a fill: `signal_price` is the DECISION price, not the
# price Alpaca charged. Using it is what made the journal's P&L drift.
FILL_KEYS = ("filled_avg_price", "fill_price")
PRICE_KEY = "price"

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


def fill_price(row):
    """(price, source) for a row's REAL fill price.

    Priority: filled_avg_price -> fill_price -> price. `signal_price` is
    deliberately excluded. Returns (None, None) when nothing usable exists.
    """
    if not isinstance(row, dict):
        return None, None
    for key in FILL_KEYS:
        val = _num(row.get(key))
        if val is not None and val > 0:
            return val, key
    val = _num(row.get(PRICE_KEY))
    if val is not None and val > 0:
        return val, PRICE_KEY
    return None, None


def _ts(row):
    """Sortable timestamp string ('' sorts first)."""
    return str(row.get("timestamp") or "")


def is_phantom(row):
    """True for cleanup/phantom rows: evidence, never a trade."""
    if not isinstance(row, dict):
        return False
    reason = str(row.get("exit_reason") or "").upper()
    if reason.startswith(PHANTOM_MARKER):
        return True
    return "cleanup_note" in row


def is_exit_leg(row):
    """True when the row is a real exit leg (SELL, not a phantom)."""
    return (isinstance(row, dict)
            and str(row.get("type") or "").upper() == "SELL"
            and not is_phantom(row))


def is_entry(row):
    """True when the row is a real entry (BUY with quantity, not phantom)."""
    if not isinstance(row, dict):
        return False
    if str(row.get("type") or "").upper() != "BUY":
        return False
    if is_phantom(row):
        return False
    qty = _num(row.get("qty"), 0.0) or 0.0
    return qty != 0.0


def _abs_qty(row):
    return abs(_num(row.get("qty"), 0.0) or 0.0)


def _sign(row):
    """+1 long, -1 short (the journal does not carry a side field)."""
    qty = _num(row.get("qty"), 0.0) or 0.0
    return -1 if qty < 0 else 1


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------
def classify(rows):
    """Split rows into (entries, exit_legs, markers, phantoms).

    markers  = zero-quantity BUY rows (e.g. ADOPTED_EXISTING) — an adoption
               note, never a position.
    phantoms = cleanup rows; left untouched.
    """
    entries, exits, markers, phantoms = [], [], [], []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if is_phantom(row):
            phantoms.append(idx)
            continue
        kind = str(row.get("type") or "").upper()
        if kind == "BUY":
            if (_num(row.get("qty"), 0.0) or 0.0) == 0.0:
                markers.append(idx)
            else:
                entries.append(idx)
        elif kind == "SELL":
            exits.append(idx)
    return entries, exits, markers, phantoms


# --------------------------------------------------------------------------
# FIFO matching
# --------------------------------------------------------------------------
def _same_pnl(a, b, tol=0.005):
    """True when two recorded P&L values are the same trade's P&L.

    `learning.record_trade()` copies the SELL row's P&L onto the BUY row it
    closes, so an entry and its exit leg carry an IDENTICAL pnl value. That
    fingerprint is the strongest available evidence of which entry an exit
    leg actually closed — far stronger than "oldest BUY of the symbol",
    which is what the old matcher used.
    """
    pa = _num(a, None)
    pb = _num(b, None)
    if pa is None or pb is None:
        return False
    if abs(pa) < 1e-9 or abs(pb) < 1e-9:
        return False
    return abs(pa - pb) <= tol


def _entry_pnl_matches(entry_row, exit_row):
    """Fingerprint test between an entry row and an exit leg.

    An entry that a previous reconcile pass already closed carries the
    RECOMPUTED pnl in `pnl` and the ORIGINAL recorded pnl in `pnl_recorded`.
    The leg still carries its original recorded pnl, so the fingerprint has
    to be tested against both — that is what makes reconcile() idempotent.
    """
    if _same_pnl(entry_row.get("pnl"), exit_row.get("pnl")):
        return True
    return _same_pnl(entry_row.get("pnl_recorded"), exit_row.get("pnl"))


def match_entries_to_exits(rows, entries, exits):
    """Match exit legs to the entries they closed.

    Three signals, in order of trust:
      1. P&L FINGERPRINT — `learning.record_trade()` copies the SELL row's
         P&L onto the BUY row it closes, so an entry and its exit leg carry
         an IDENTICAL pnl value. That is the strongest available evidence of
         which entry a leg actually closed (far stronger than "oldest BUY of
         the symbol", which is what the old matcher used).
      2. RESIDUAL — a later leg of the SAME position (a partial take that
         leaves the position open, or the second leg of a multi-leg exit)
         attaches to the entry that is still holding un-exited quantity.
      3. FIFO — otherwise the oldest still-open entry of that symbol whose
         timestamp is at or before the exit leg's (never a later entry).

    Quantity is honoured throughout: a leg consumes only what is left of the
    entry, so a partial take leaves a residual open position.

    reconcile() is IDEMPOTENT: a leg that a previous pass already matched is
    re-used as-is (via `matched_entry_row` / `matched_qty`), and a leg that
    a previous pass already flagged as unmatched keeps that verdict.

    Returns (matches, unmatched, remaining):
      matches   = [(entry_idx, exit_idx, qty), ...] in exit-chronological order
      unmatched = [(exit_idx, reason), ...]
      remaining = {entry_idx: qty still open}
    """
    pools = defaultdict(list)
    for idx in entries:
        pools[rows[idx].get("symbol")].append(idx)
    for sym in pools:
        pools[sym].sort(key=lambda i: (_ts(rows[i]), i))

    remaining = {i: _abs_qty(rows[i]) for i in entries}
    matches, unmatched = [], []

    def _usable(i, exit_ts):
        return remaining[i] > 0 and _ts(rows[i]) <= exit_ts

    for exit_idx in sorted(exits, key=lambda i: (_ts(rows[i]), i)):
        row = rows[exit_idx]
        symbol = row.get("symbol")
        exit_ts = _ts(row)
        exit_qty = _abs_qty(row)

        # Idempotency: this leg was already adjudicated by an earlier pass.
        prev_entry = row.get("matched_entry_row")
        prev_qty = _num(row.get("matched_qty"), None)
        if prev_entry is not None and prev_qty:
            try:
                prev_entry = int(prev_entry)
            except (TypeError, ValueError):
                prev_entry = None
            if prev_entry in remaining and remaining[prev_entry] >= prev_qty:
                matches.append((prev_entry, exit_idx, prev_qty))
                remaining[prev_entry] -= prev_qty
                continue
        if row.get("unmatched_exit"):
            unmatched.append((exit_idx, row.get("unmatched_reason")
                              or "previously_unmatched"))
            continue

        if exit_qty <= 0:
            unmatched.append((exit_idx, "zero_quantity_exit"))
            continue

        same_symbol = pools.get(symbol, [])

        # 1) P&L fingerprint: the entry this leg actually closed.
        fingerprinted = [i for i in same_symbol
                         if _entry_pnl_matches(rows[i], row)
                         and _usable(i, exit_ts)
                         and remaining[i] >= exit_qty]
        if fingerprinted:
            exact = [i for i in fingerprinted if _abs_qty(rows[i]) == exit_qty]
            entry_idx = (exact or fingerprinted)[0]
        else:
            # 2) Residual: another leg of a position already being closed.
            residual = [i for i in same_symbol
                        if _usable(i, exit_ts) and remaining[i] >= exit_qty
                        and i in {m[0] for m in matches}]
            if residual:
                entry_idx = residual[0]
            else:
                # 3) FIFO: the oldest still-open entry of the symbol.
                fifo = [i for i in same_symbol
                        if _usable(i, exit_ts) and not rows[i].get("closed")]
                if fifo:
                    entry_idx = fifo[0]
                else:
                    fifo_any = [i for i in same_symbol if _usable(i, exit_ts)]
                    if fifo_any:
                        entry_idx = fifo_any[0]
                    else:
                        if not same_symbol:
                            reason = "no_entry_for_symbol"
                        elif all(_ts(rows[i]) > exit_ts for i in same_symbol):
                            reason = "entry_dated_after_exit"
                        else:
                            reason = "no_entry_quantity_left"
                        unmatched.append((exit_idx, reason))
                        continue

        take = min(exit_qty, remaining[entry_idx])
        matches.append((entry_idx, exit_idx, take))
        remaining[entry_idx] -= take

    return matches, unmatched, remaining


# --------------------------------------------------------------------------
# the reconciliation
# --------------------------------------------------------------------------
def reconcile(rows):
    """Reconcile raw journal rows into a corrected ledger.

    Returns (corrected_rows, summary). The input list and its dicts are
    never modified.
    """
    out = copy.deepcopy(list(rows or []))
    summary = {
        "rows_in": len(out),
        "rows_out": len(out),
        "entries": 0,
        "exit_legs": 0,
        "matched_exit_legs": 0,
        "matched_pairs": 0,
        "unmatched_exit_legs": 0,
        "unmatched_reasons": {},
        "phantom_rows": 0,
        "marker_rows": 0,
        "open_positions": [],
        "open_position_count": 0,
        "closed_trades": 0,
        "realised_pnl_total": 0.0,
        "realised_pnl_matched": 0.0,
        "realised_pnl_recorded_total": 0.0,
        "pnl_drift_vs_recorded": 0.0,
        "unattributed_exit_pnl": 0.0,
    }

    entries, exits, markers, phantoms = classify(out)
    summary["entries"] = len(entries)
    summary["exit_legs"] = len(exits)
    summary["phantom_rows"] = len(phantoms)
    summary["marker_rows"] = len(markers)

    matches, unmatched, remaining = match_entries_to_exits(out, entries, exits)

    # ---- exit legs -------------------------------------------------------
    for exit_idx, reason in unmatched:
        row = out[exit_idx]
        row["unmatched_exit"] = True
        row["unmatched_reason"] = reason
        # An exit leg is never an open position, even when its entry is
        # missing: closing it keeps it out of the book.
        row["closed"] = True
        pnl = _num(row.get("pnl"), 0.0) or 0.0
        summary["unattributed_exit_pnl"] += pnl

    # ---- matched pairs ---------------------------------------------------
    legs = defaultdict(list)
    for entry_idx, exit_idx, qty in matches:
        legs[entry_idx].append((exit_idx, qty))

    for entry_idx, exit_idx, qty in matches:
        entry = out[entry_idx]
        exit_row = out[exit_idx]

        entry_px, entry_src = fill_price(entry)
        exit_px, exit_src = fill_price(exit_row)

        pnl = None
        if entry_px is not None and exit_px is not None:
            pnl = _sign(entry) * (exit_px - entry_px) * qty

        reason = exit_row.get("exit_reason") or exit_row.get("signal")
        exit_row["closed"] = True
        exit_row["unmatched_exit"] = False
        exit_row["matched_entry_row"] = entry_idx
        exit_row["matched_qty"] = qty
        exit_row["entry_price"] = entry_px
        exit_row["exit_price"] = exit_px
        exit_row["entry_price_source"] = entry_src
        exit_row["exit_price_source"] = exit_src
        if pnl is not None:
            exit_row["exit_pnl"] = pnl
        if reason:
            exit_row["exit_reason"] = reason

    # ---- entries ---------------------------------------------------------
    for entry_idx in entries:
        entry = out[entry_idx]
        # `pnl_recorded` holds the ORIGINAL recorded pnl. On a second pass
        # `pnl` already carries the recomputed value, so prefer the stored
        # original -- that is what keeps reconcile() idempotent.
        recorded_pnl = _num(entry.get("pnl_recorded"), None)
        if recorded_pnl is None:
            recorded_pnl = _num(entry.get("pnl"), 0.0) or 0.0
        entry["pnl_recorded"] = recorded_pnl
        entry_px, entry_src = fill_price(entry)
        entry["entry_price"] = entry_px
        entry["entry_price_source"] = entry_src

        pair_legs = legs.get(entry_idx) or []
        if pair_legs:
            total = 0.0
            computable = True
            last_exit = None
            for exit_idx, qty in pair_legs:
                exit_row = out[exit_idx]
                leg_pnl = _num(exit_row.get("exit_pnl"))
                if leg_pnl is None:
                    computable = False
                else:
                    total += leg_pnl
                last_exit = exit_row
            if computable:
                entry["pnl"] = total
                entry["pnl_source"] = "recomputed_from_fills"
            else:
                entry["pnl"] = recorded_pnl
                entry["pnl_source"] = "recorded"
            if last_exit is not None:
                entry["exit_reason"] = (last_exit.get("exit_reason")
                                        or last_exit.get("signal")
                                        or entry.get("exit_reason"))
                entry["exit_timestamp"] = last_exit.get("timestamp")
                entry["exit_price"] = last_exit.get("exit_price")
            entry["exit_leg_rows"] = [e for e, _ in pair_legs]
            entry["exit_qty"] = sum(q for _, q in pair_legs)

        left = remaining.get(entry_idx, 0.0)
        if pair_legs:
            # The entry has live exit legs: it is closed only when the legs
            # consumed all of it. A partial take leaves a residual position.
            entry["open_qty"] = left
            entry["closed"] = left <= 1e-9
        else:
            # No live exit leg. An entry that was already closed in the source
            # journal is a COMPLETED trade from the older single-row schema
            # (one closed BUY row per trade, exit leg swept into a CLEANUP
            # row). It stays closed — it is not an open position.
            entry["open_qty"] = 0.0 if entry.get("closed") else left
            entry["closed"] = bool(entry.get("closed"))
            entry.setdefault("pnl_source", "recorded")

    # ---- markers (zero-qty BUY rows: adoption notes) --------------------
    for idx in markers:
        row = out[idx]
        row["closed"] = True
        row["marker_reason"] = "zero_quantity_row"
        row.setdefault("open_qty", 0.0)

    # ---- summary ---------------------------------------------------------
    summary["matched_exit_legs"] = len(matches)
    summary["matched_pairs"] = len(matches)
    summary["unmatched_exit_legs"] = len(unmatched)
    summary["unmatched_reasons"] = dict(Counter(r for _, r in unmatched))

    for entry_idx in entries:
        entry = out[entry_idx]
        if entry.get("closed"):
            summary["closed_trades"] += 1
            summary["realised_pnl_total"] += _num(entry.get("pnl"), 0.0) or 0.0
            summary["realised_pnl_recorded_total"] += (
                _num(entry.get("pnl_recorded"), 0.0) or 0.0)
            if entry.get("pnl_source") == "recomputed_from_fills":
                summary["realised_pnl_matched"] += _num(entry.get("pnl"), 0.0) or 0.0
        else:
            summary["open_positions"].append({
                "symbol": entry.get("symbol"),
                "qty": entry.get("open_qty"),
                "entry_price": entry.get("entry_price"),
                "timestamp": entry.get("timestamp"),
                "row_index": entry_idx,
            })

    summary["open_position_count"] = len(summary["open_positions"])
    summary["pnl_drift_vs_recorded"] = (
        summary["realised_pnl_total"] - summary["realised_pnl_recorded_total"])
    return out, summary


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def load_journal(path=JOURNAL):
    with open(path) as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []


def reconciled_view(rows):
    """Return a RECONCILED view of ``rows``, never raising.

    This is the read-time entry point for every consumer that treats the
    journal as a book (bot_status_digest.derive_open_positions,
    auto_optimizer.load_journal). The agreement with the broker must be
    LIVE: computed from the raw journal on every read, so it holds for the
    next trade and not just for today's file.

    On any failure the RAW rows are returned unchanged — a matcher bug must
    never take down the digest or the optimiser. The caller gets a summary
    with ``reconciled: False`` and an ``error`` to log.

    Returns (rows, summary).
    """
    if not isinstance(rows, list):
        return rows, {"reconciled": False, "error": "not a list"}
    try:
        out, summary = reconcile(rows)
    except Exception as exc:                      # pragma: no cover - safety
        return rows, {"reconciled": False, "error": repr(exc)}
    summary["reconciled"] = True
    return out, summary


def load_reconciled(path=JOURNAL):
    """Load the raw journal and return (reconciled_rows, summary)."""
    try:
        rows = load_journal(path)
    except Exception as exc:                      # pragma: no cover - safety
        return [], {"reconciled": False, "error": repr(exc)}
    return reconciled_view(rows)


def main():
    rows = load_journal()
    corrected, summary = reconcile(rows)
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
