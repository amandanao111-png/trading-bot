#!/usr/bin/env python3
"""Broker-side protective stop helper for the Alpaca **paper** account.

Why this exists
---------------
``auto_trade.py`` only ever posts ``{"type": "market"}`` orders and enforces
its hard cut (``STOP_LOSS_PCT``) *in process*, so the stop only fires when the
bot wakes up (every ``LOOP_INTERVAL_MINUTES`` = 30 minutes). A stop that only
lives inside the bot's head is not a stop: a gap at the US open or a broker
outage leaves the position unprotected.

This module places a **resting broker-side sell stop** for an already-open
position, so the exchange carries the exit even if the bot is asleep.

Safety rules baked into this module
-----------------------------------
* **Dry-run by default.**  Nothing is POSTed or DELETEd unless the caller
  passes ``live=True`` (CLI: ``--live``).
* **Paper account only.**  ``live=True`` against a non-paper base URL raises
  :class:`ProtectiveStopError`.
* **Never oversell.**  A stop qty larger than the held position is rejected.
* **Never duplicate.**  Placing a second stop for a symbol that already has an
  open order is rejected.
* **Never flip to short.**  The payload carries ``position_intent``
  ``sell_to_close`` (Alpaca Order Classification System) so that if the bot's
  own in-process hard stop sells the shares first, the resting stop is
  cancelled by the broker instead of opening a short position.

This module is a standalone operator tool AND the broker-side HTTP helper
used by ``auto_trade.py`` (see ``cancel_protective_stops_for_symbol``): the
bot must be able to take its OWN protective stop back off the book before it
can place an exit, so the HTTP lives here and ``auto_trade.py`` only calls it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

try:  # pragma: no cover - requests is present in the bot venv
    import requests
except Exception:  # pragma: no cover
    requests = None  # type: ignore

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
LIVE_BASE_URL = "https://api.alpaca.markets"

# The bot's own hard cut: auto_trade.py -> STOP_LOSS_PCT = 0.02
DEFAULT_STOP_LOSS_PCT = 0.02

_HERE = Path(__file__).resolve().parent
_ENV_CANDIDATES = (_HERE.parent / ".env", _HERE / ".env")

# Alpaca order types we are willing to emit.
ALLOWED_ORDER_TYPES = {"stop", "stop_limit"}
ALLOWED_TIME_IN_FORCE = {"day", "gtc"}

# The order types a broker-side PROTECTIVE stop may use.  A protective stop
# is recognised by its shape, not by where it came from: sell side, one of
# these types, and the sell-to-close intent.
PROTECTIVE_STOP_TYPES = {"stop", "stop_limit"}

# An order in one of these states is finished - it can no longer reserve
# shares, so it is never a candidate for cancellation.
TERMINAL_ORDER_STATUSES = {"filled", "canceled", "expired", "rejected"}


class ProtectiveStopError(RuntimeError):
    """Raised when a protective stop request is unsafe or invalid."""


# --------------------------------------------------------------------------
# credentials / plumbing
# --------------------------------------------------------------------------
def load_env_file(path=None):
    """Return a dict of KEY=VALUE pairs from the first .env file found."""
    candidates = [Path(path)] if path else list(_ENV_CANDIDATES)
    out = {}
    for candidate in candidates:
        try:
            text = Path(candidate).read_text()
        except Exception:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in out:
                out[key] = value
        if out:
            return out
    return out


def credentials(env=None):
    """Return ``(api_key, api_secret)`` from the environment or .env file."""
    env = env if env is not None else os.environ
    key = env.get("ALPACA_API_KEY")
    secret = env.get("ALPACA_API_SECRET")
    if not key or not secret:
        filed = load_env_file()
        key = key or filed.get("ALPACA_API_KEY")
        secret = secret or filed.get("ALPACA_API_SECRET")
    if not key or not secret:
        raise ProtectiveStopError(
            "ALPACA_API_KEY / ALPACA_API_SECRET not found in env or .env")
    return key, secret


def headers(key, secret):
    return {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Content-Type": "application/json",
    }


def _assert_paper(base_url):
    """Refuse to touch the live trading endpoint."""
    if not base_url or "paper-api.alpaca.markets" not in base_url:
        raise ProtectiveStopError(
            "refusing to use a non-paper base URL: %r (paper only)" % (base_url,))


# --------------------------------------------------------------------------
# payload
# --------------------------------------------------------------------------
def stop_price_from_entry(entry_price, stop_pct=DEFAULT_STOP_LOSS_PCT):
    """The bot's hard cut price: ``entry * (1 - stop_pct)`` for a long."""
    entry_price = float(entry_price)
    if entry_price <= 0:
        raise ProtectiveStopError("entry price must be > 0")
    if not (0 < float(stop_pct) < 1):
        raise ProtectiveStopError("stop_pct must be between 0 and 1")
    # Round to the penny, matching the broker's sub-penny rule (>= $1 -> 2dp).
    return round(entry_price * (1.0 - float(stop_pct)), 2)


def _normalise_time_in_force(value, default="day"):
    """Return a safe, lower-cased time-in-force string.

    Used to PRESERVE the lifetime of a cancelled protective stop: a ``gtc``
    stop must come back as ``gtc`` (it is the only thing that survives
    overnight), a ``day`` stop comes back as ``day``.  Anything unknown falls
    back to ``default`` so a malformed field can never raise here.
    """
    try:
        tif = str(value or "").strip().lower()
    except Exception:
        tif = ""
    if tif not in ALLOWED_TIME_IN_FORCE:
        return default
    return tif


def build_stop_payload(symbol, qty, stop_price, side="sell",
                       time_in_force="day", order_type="stop",
                       position_intent="sell_to_close", reduce_only=None,
                       limit_price=None, extended_hours=False):
    """Build the Alpaca order payload for a broker-side protective stop.

    ``position_intent="sell_to_close"`` is the key safety field: on Alpaca's
    Order Classification System a sell-to-close order may only reduce a long
    position.  If the bot's own hard stop has already flattened the position
    and the stop is later triggered, the broker cancels the order instead of
    opening a short.
    """
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        raise ProtectiveStopError("symbol is required")
    qty = int(qty)
    if qty <= 0:
        raise ProtectiveStopError("qty must be > 0")
    stop_price = float(stop_price)
    if stop_price <= 0:
        raise ProtectiveStopError("stop_price must be > 0")
    side = str(side).lower()
    if side not in ("buy", "sell"):
        raise ProtectiveStopError("side must be 'buy' or 'sell'")
    time_in_force = str(time_in_force).lower()
    if time_in_force not in ALLOWED_TIME_IN_FORCE:
        raise ProtectiveStopError(
            "time_in_force must be one of %s" % (sorted(ALLOWED_TIME_IN_FORCE),))
    order_type = str(order_type).lower()
    if order_type not in ALLOWED_ORDER_TYPES:
        raise ProtectiveStopError(
            "order_type must be one of %s" % (sorted(ALLOWED_ORDER_TYPES),))

    payload = {
        "symbol": symbol,
        "qty": str(qty),
        "side": side,
        "type": order_type,
        "stop_price": "%.2f" % stop_price,
        "time_in_force": time_in_force,
        "position_intent": position_intent,
        "extended_hours": bool(extended_hours),
    }
    if order_type == "stop_limit":
        if limit_price is None:
            raise ProtectiveStopError("stop_limit requires limit_price")
        payload["limit_price"] = "%.2f" % float(limit_price)
    if reduce_only is not None:
        payload["reduce_only"] = bool(reduce_only)
    return payload


# --------------------------------------------------------------------------
# broker client (thin, injectable)
# --------------------------------------------------------------------------
class AlpacaClient:
    """Minimal read/write wrapper around the Alpaca v2 trading API."""

    def __init__(self, base_url=PAPER_BASE_URL, key=None, secret=None, timeout=15):
        _assert_paper(base_url)
        self.base_url = base_url.rstrip("/")
        if requests is None:
            raise ProtectiveStopError("the 'requests' package is required")
        if key is None or secret is None:
            key, secret = credentials()
        self._headers = headers(key, secret)
        self.timeout = timeout

    def _get(self, path, params=None):
        r = requests.get(self.base_url + path, headers=self._headers,
                         params=params, timeout=self.timeout)
        if r.status_code != 200:
            raise ProtectiveStopError(
                "GET %s failed: %s %s" % (path, r.status_code, r.text[:200]))
        return r.json()

    def _post(self, path, payload):
        r = requests.post(self.base_url + path, headers=self._headers,
                          json=payload, timeout=self.timeout)
        if r.status_code not in (200, 201):
            raise ProtectiveStopError(
                "POST %s failed: %s %s" % (path, r.status_code, r.text[:300]))
        return r.json()

    def _delete(self, path):
        r = requests.delete(self.base_url + path, headers=self._headers,
                            timeout=self.timeout)
        if r.status_code not in (200, 204):
            raise ProtectiveStopError(
                "DELETE %s failed: %s %s" % (path, r.status_code, r.text[:200]))
        try:
            return r.json()
        except Exception:
            return {"status_code": r.status_code}

    # -- read ------------------------------------------------------------
    def get_position(self, symbol):
        positions = self._get("/v2/positions")
        symbol = symbol.upper()
        for pos in positions:
            if str(pos.get("symbol", "")).upper() == symbol:
                return pos
        return None

    def get_open_orders(self, symbol=None):
        params = {"status": "open", "limit": 100}
        if symbol:
            params["symbol"] = symbol.upper()
        return self._get("/v2/orders", params=params)

    def get_order(self, order_id):
        return self._get("/v2/orders/%s" % order_id)

    # -- write -----------------------------------------------------------
    def place_order(self, payload):
        return self._post("/v2/orders", payload)

    def cancel_order(self, order_id):
        return self._delete("/v2/orders/%s" % order_id)


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------
def validate_stop(position, payload, open_orders=None):
    """Refuse to place a stop that could over-sell or flip to short.

    Raises :class:`ProtectiveStopError` with a human-readable reason.
    """
    if position is None:
        raise ProtectiveStopError(
            "no open position for %s - a protective stop needs a live long "
            "position to protect" % payload.get("symbol"))

    qty = int(float(position.get("qty", 0) or 0))
    if qty <= 0:
        raise ProtectiveStopError(
            "position for %s is flat/short (qty=%s) - refusing to place a sell "
            "stop" % (payload.get("symbol"), qty))

    stop_qty = int(payload["qty"])
    if stop_qty > qty:
        raise ProtectiveStopError(
            "stop qty %d exceeds the held position qty %d for %s - refusing "
            "(a stop larger than the position can open a short)"
            % (stop_qty, qty, payload.get("symbol")))

    side = payload["side"]
    stop_price = float(payload["stop_price"])
    current_price = position.get("current_price")
    if side == "sell" and current_price:
        if stop_price >= float(current_price):
            raise ProtectiveStopError(
                "sell stop_price %.2f is not below the current price %.2f for "
                "%s - it would execute immediately"
                % (stop_price, float(current_price), payload.get("symbol")))

    if open_orders:
        for order in open_orders:
            if str(order.get("symbol", "")).upper() == payload["symbol"]:
                raise ProtectiveStopError(
                    "an open order already exists for %s (id=%s, type=%s, "
                    "qty=%s) - refusing to stack a second exit"
                    % (payload["symbol"], order.get("id"), order.get("type"),
                       order.get("qty")))

    if side == "sell" and payload.get("position_intent") != "sell_to_close":
        raise ProtectiveStopError(
            "a sell protective stop must carry position_intent=sell_to_close "
            "so it can never open a short position")
    return True


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------
def place_protective_stop(symbol, qty, stop_price, client=None,
                          time_in_force="day", order_type="stop",
                          position_intent="sell_to_close", reduce_only=None,
                          limit_price=None, live=False, base_url=PAPER_BASE_URL):
    """Place (or dry-run) a broker-side protective sell stop.

    Returns a dict describing what happened.  When ``live`` is False the
    broker is never POSTed to; the returned dict carries ``mode="dry-run"``
    and the exact ``payload`` that *would* be sent.
    """
    payload = build_stop_payload(
        symbol=symbol, qty=qty, stop_price=stop_price, side="sell",
        time_in_force=time_in_force, order_type=order_type,
        position_intent=position_intent, reduce_only=reduce_only,
        limit_price=limit_price)

    if live:
        _assert_paper(base_url)
    client = client or AlpacaClient(base_url=base_url)

    position = client.get_position(payload["symbol"])
    open_orders = client.get_open_orders(payload["symbol"])
    validate_stop(position, payload, open_orders=open_orders)

    result = {
        "mode": "live" if live else "dry-run",
        "action": "place",
        "symbol": payload["symbol"],
        "payload": payload,
        "position": {
            "qty": position.get("qty"),
            "avg_entry_price": position.get("avg_entry_price"),
            "current_price": position.get("current_price"),
        },
    }
    if not live:
        return result

    order = client.place_order(payload)
    result["order"] = order
    result["order_id"] = order.get("id")
    result["status"] = order.get("status")
    return result


def cancel_protective_stop(order_id, client=None, live=False,
                           base_url=PAPER_BASE_URL):
    """Cancel a resting protective stop.

    When ``live`` is False nothing is DELETEd; the returned dict reports the
    order id and the endpoint that *would* be called.
    """
    order_id = str(order_id or "").strip()
    if not order_id:
        raise ProtectiveStopError("order id is required")

    if live:
        _assert_paper(base_url)
    client = client or AlpacaClient(base_url=base_url)

    result = {
        "mode": "live" if live else "dry-run",
        "action": "cancel",
        "order_id": order_id,
        "method": "DELETE",
        "endpoint": "/v2/orders/%s" % order_id,
    }
    if not live:
        return result

    result["order"] = client.cancel_order(order_id)
    result["status"] = (result["order"] or {}).get("status")
    return result


# --------------------------------------------------------------------------
# taking a protective stop back off the book (used by the bot's exit path)
# --------------------------------------------------------------------------
def find_protective_stops(orders, symbol=None):
    """Return the protective stops found in ``orders`` (a list of order dicts).

    A protective stop is recognised by its SHAPE, never by who placed it:

    * ``side == "sell"``  - a buy is an entry, never a stop;
    * ``type`` in {stop, stop_limit};
    * ``position_intent == "sell_to_close"`` - it can only ever close a long.

    ``symbol`` (optional) restricts the result to one symbol; without it every
    protective stop in ``orders`` is returned.

    The TIME IN FORCE is deliberately NOT part of the shape: a protective stop
    is matched whether it is ``day`` or ``gtc``.  A ``gtc`` stop has no
    same-session expiry, so it is exactly the kind of order that has to be
    taken off the book before an exit - the exit path's cancel must reach it
    too.

    Terminal orders (filled/canceled/expired/rejected) are skipped: they can
    no longer reserve shares.
    """
    wanted = str(symbol or "").strip().upper() or None
    out = []
    for order in (orders or []):
        if not isinstance(order, dict):
            continue
        if str(order.get("status", "") or "").lower() in TERMINAL_ORDER_STATUSES:
            continue
        if str(order.get("side", "") or "").lower() != "sell":
            continue
        if str(order.get("type", "") or "").lower() not in PROTECTIVE_STOP_TYPES:
            continue
        if str(order.get("position_intent", "") or "").lower() != "sell_to_close":
            continue
        if wanted and str(order.get("symbol", "") or "").strip().upper() != wanted:
            continue
        out.append(order)
    return out


def cancel_protective_stops_for_symbol(symbol, client=None, live=False,
                                       base_url=PAPER_BASE_URL, logger=None):
    """Cancel every resting protective stop that protects ``symbol``.

    This is the exit path's counterpart to :func:`place_protective_stop`: a
    resting protective stop RESERVES the shares it covers, so the broker
    reports ``qty_available=0`` for the position and rejects the bot's own
    ``reduce_only`` exit sell with 403 "insufficient qty available".  The bot
    therefore has to take its own stop off the book before it can exit.

    Only protective stops for THIS symbol are touched - a buy, another
    symbol's order, or any non-protective order is never cancelled.

    Returns a list of result dicts (one per protective stop found), each with
    ``symbol``, ``order_id``, ``stop_price``, ``qty``, ``time_in_force``,
    ``status`` and, on failure, ``error``.  A failed cancel is reported, never
    raised: the caller still attempts the exit.

    ``time_in_force`` is carried through from the cancelled order so that a
    re-arm can bring the stop back with the SAME lifetime it had (``gtc``
    comes back as ``gtc``, ``day`` comes back as ``day``).
    """
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        raise ProtectiveStopError("symbol is required")

    client = client or AlpacaClient(base_url=base_url)

    open_orders = client.get_open_orders(symbol)
    stops = find_protective_stops(open_orders, symbol)

    results = []
    for order in stops:
        order_id = order.get("id")
        record = {
            "symbol": symbol,
            "order_id": order_id,
            "stop_price": order.get("stop_price"),
            "qty": order.get("qty"),
            "time_in_force": _normalise_time_in_force(order.get("time_in_force")),
            "mode": "live" if live else "dry-run",
        }
        if not live:
            record["status"] = "dry-run"
            results.append(record)
            if logger:
                logger(record)
            continue
        try:
            response = client.cancel_order(order_id)
            record["status"] = (response or {}).get("status", "canceled")
            record["order"] = response
        except Exception as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
        results.append(record)
        if logger:
            logger(record)
    return results


def rearm_protective_stop(symbol, stop_price, client=None, live=False,
                          qty=None, time_in_force="day", order_type="stop",
                          position_intent="sell_to_close", reduce_only=None,
                          base_url=PAPER_BASE_URL, attempts=3, retry_delay=1.0,
                          sleep=None):
    """Put a protective sell stop BACK on the book for ``symbol``.

    Why this exists
    ---------------
    The bot has to take its own protective stop off the book before it can
    sell (a resting stop reserves the shares it covers).  That leaves two
    holes:

    * the exit POST **fails** -> the position is left with NO protection;
    * the exit POST **partially fills** -> the residual qty is left with NO
      protection.

    Both are closed by placing a FRESH protective stop for the symbol's
    CURRENT broker position qty at the **same stop price** that was in
    force before the exit (never recomputed from a threshold - that would be
    a policy change).

    Safety
    ------
    * the stop qty is the position's own qty, so it can never over-sell;
    * ``validate_stop`` refuses to stack a second stop while an order for
      the symbol is already open;
    * a flat position -> nothing is re-armed;
    * this function NEVER raises: every failure is reported in the returned
      dict (``status`` = ``placed`` / ``skipped`` / ``failed``) so the bot
      can never crash on this path.

    Returns a result dict; ``result["status"]`` is one of
    ``"placed"``, ``"skipped"`` or ``"failed"``.
    """
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        return {"action": "rearm", "symbol": symbol, "status": "failed",
                "error": "symbol is required"}

    try:
        stop_price = float(stop_price)
    except (TypeError, ValueError):
        return {"action": "rearm", "symbol": symbol, "status": "failed",
                "error": "stop_price must be a number: %r" % (stop_price,)}
    if stop_price <= 0:
        return {"action": "rearm", "symbol": symbol, "status": "failed",
                "error": "stop_price must be > 0"}

    if live:
        _assert_paper(base_url)
    try:
        client = client or AlpacaClient(base_url=base_url)
    except Exception as exc:
        return {"action": "rearm", "symbol": symbol, "status": "failed",
                "error": str(exc)}

    napper = sleep if sleep is not None else __import__("time").sleep
    attempts = max(1, int(attempts or 1))
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            position = client.get_position(symbol)
        except Exception as exc:
            return {"action": "rearm", "symbol": symbol, "status": "failed",
                    "stop_price": stop_price, "attempts": attempt,
                    "error": "could not read position: %s" % exc}

        if not position:
            return {"action": "rearm", "symbol": symbol, "status": "skipped",
                    "stop_price": stop_price, "attempts": attempt,
                    "reason": "no open position for %s - nothing to protect"
                              % symbol}

        try:
            pos_qty = int(float(position.get("qty", 0) or 0))
        except (TypeError, ValueError):
            pos_qty = 0
        if pos_qty <= 0:
            return {"action": "rearm", "symbol": symbol, "status": "skipped",
                    "stop_price": stop_price, "attempts": attempt,
                    "reason": "position for %s is flat - nothing to protect"
                              % symbol}

        stop_qty = pos_qty
        if qty is not None:
            try:
                stop_qty = int(qty)
            except (TypeError, ValueError):
                stop_qty = pos_qty
            if stop_qty <= 0:
                return {"action": "rearm", "symbol": symbol, "status": "skipped",
                        "stop_price": stop_price, "attempts": attempt,
                        "reason": "re-arm qty %s is not positive" % (qty,)}
            # Never protect more than is held.
            stop_qty = min(stop_qty, pos_qty)

        try:
            result = place_protective_stop(
                symbol=symbol, qty=stop_qty, stop_price=stop_price,
                client=client, time_in_force=time_in_force,
                order_type=order_type, position_intent=position_intent,
                reduce_only=reduce_only, live=live)
        except Exception as exc:
            last_error = str(exc)
            if attempt < attempts:
                # The broker may still be releasing the shares the cancelled
                # stop reserved - give it a moment and try again.
                try:
                    napper(retry_delay)
                except Exception:
                    pass
                continue
            return {"action": "rearm", "symbol": symbol, "status": "failed",
                    "stop_price": stop_price, "qty": stop_qty,
                    "attempts": attempt, "error": last_error}

        result.update({
            "action": "rearm",
            "status": "placed" if live else "dry-run",
            "symbol": symbol,
            "stop_price": stop_price,
            "qty": stop_qty,
            "attempts": attempt,
        })
        return result

    return {"action": "rearm", "symbol": symbol, "status": "failed",
            "stop_price": stop_price, "attempts": attempts,
            "error": last_error or "re-arm failed"}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _build_parser():
    p = argparse.ArgumentParser(
        description="Broker-side protective stop for the Alpaca paper account "
                    "(dry-run unless --live is given).")
    sub = p.add_subparsers(dest="command", required=True)

    place = sub.add_parser("place", help="place a protective sell stop")
    place.add_argument("--symbol", required=True)
    place.add_argument("--qty", type=int, default=None,
                       help="shares to protect (default: the whole position)")
    place.add_argument("--stop-price", type=float, default=None,
                       help="stop trigger price (default: entry * (1 - pct))")
    place.add_argument("--entry-price", type=float, default=None,
                       help="entry price used to derive --stop-price")
    place.add_argument("--stop-pct", type=float, default=DEFAULT_STOP_LOSS_PCT,
                       help="stop distance as a fraction of the entry price")
    place.add_argument("--time-in-force", default="day")
    place.add_argument("--order-type", default="stop",
                       choices=sorted(ALLOWED_ORDER_TYPES))
    place.add_argument("--position-intent", default="sell_to_close")
    place.add_argument("--reduce-only", action="store_true", default=None,
                       help="also send reduce_only=true")
    place.add_argument("--live", action="store_true",
                       help="actually place the order (default: dry-run)")

    cancel = sub.add_parser("cancel", help="cancel a resting protective stop")
    cancel.add_argument("--order-id", required=True)
    cancel.add_argument("--live", action="store_true",
                        help="actually cancel the order (default: dry-run)")

    status = sub.add_parser("status", help="show position + open orders")
    status.add_argument("--symbol", required=True)

    return p


def main(argv=None):
    args = _build_parser().parse_args(argv)

    if args.command == "status":
        client = AlpacaClient()
        print(json.dumps({
            "position": client.get_position(args.symbol),
            "open_orders": client.get_open_orders(args.symbol),
        }, indent=2))
        return 0

    if args.command == "cancel":
        out = cancel_protective_stop(args.order_id, live=args.live)
        print(json.dumps(out, indent=2, default=str))
        return 0

    # place
    client = AlpacaClient()
    position = client.get_position(args.symbol)
    qty = args.qty
    if qty is None:
        if position is None:
            raise ProtectiveStopError(
                "no position for %s - pass --qty explicitly" % args.symbol)
        qty = int(float(position.get("qty", 0) or 0))

    stop_price = args.stop_price
    if stop_price is None:
        entry = args.entry_price
        if entry is None:
            if position is None:
                raise ProtectiveStopError(
                    "no position for %s - pass --stop-price or --entry-price"
                    % args.symbol)
            entry = float(position.get("avg_entry_price", 0) or 0)
        stop_price = stop_price_from_entry(entry, args.stop_pct)

    out = place_protective_stop(
        symbol=args.symbol, qty=qty, stop_price=stop_price, client=client,
        time_in_force=args.time_in_force, order_type=args.order_type,
        position_intent=args.position_intent, reduce_only=args.reduce_only,
        live=args.live)
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProtectiveStopError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        sys.exit(2)
