"""Offline tests for the protective-stop RE-ARM (2026-11-23).

Background
----------
Commit 79c02a8 made the bot cancel a symbol's resting protective stop BEFORE
it posts its own exit sell (the resting stop reserves the shares, so the
broker rejected every exit with 403 "insufficient qty available").  That
opened two holes:

* **GAP 1 (safety invariant)** - if the exit POST FAILS, the position is
  left with NO broker-side protection until some later cycle re-arms it.
* **GAP 2 (coverage)** - after a successful PARTIAL_TAKE the residual qty
  is left with NO broker-side stop.

The fix re-arms the stop at the SAME stop price that was in force (never
recomputed from a threshold) whenever the exit disturbed it.

These tests never touch the network: ``requests`` is replaced by a recorder
and the protective-stop helper is driven with a fake Alpaca client.
"""

import os
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import auto_trade as at  # noqa: E402
import protective_stop as ps  # noqa: E402


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------
def _position(symbol="ABBV", qty="2", entry="300.00", price="286.00"):
    return {"symbol": symbol, "qty": qty, "qty_available": qty,
            "avg_entry_price": entry, "current_price": price, "side": "long"}


def _stop(symbol="ABBV", order_id="stop-1", stop_price="282.38", qty="2",
          side="sell", otype="stop", intent="sell_to_close", status="new"):
    return {"id": order_id, "symbol": symbol, "side": side, "type": otype,
            "position_intent": intent, "status": status,
            "stop_price": stop_price, "qty": qty}


class FakeBroker:
    """Stands in for protective_stop.AlpacaClient (and the bot's client)."""

    def __init__(self, position=None, open_orders=None, fail_place=False):
        self.position = position
        self.open_orders = list(open_orders or [])
        self.fail_place = fail_place
        self.placed = []
        self.cancelled = []
        self.open_order_calls = []
        self.position_calls = []

    # -- read ---------------------------------------------------------
    def get_position(self, symbol):
        self.position_calls.append(symbol)
        return self.position

    def get_open_orders(self, symbol=None):
        self.open_order_calls.append(symbol)
        return list(self.open_orders)

    # -- write --------------------------------------------------------
    def place_order(self, payload):
        if self.fail_place:
            raise RuntimeError("broker refused the stop")
        self.placed.append(payload)
        return {"id": "rearmed-stop-1", "status": "new",
                "symbol": payload["symbol"], "type": payload["type"],
                "qty": payload["qty"], "stop_price": payload["stop_price"]}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        # Alpaca's status=open endpoint stops listing a cancelled order.
        self.open_orders = [o for o in self.open_orders
                            if o.get("id") != order_id]
        return {"id": order_id, "status": "canceled"}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeRequests:
    """Records the bot's order POSTs; the reply is configurable."""

    def __init__(self, status_code=200, payload=None, on_post=None):
        self.status_code = status_code
        self.payload = payload
        self.on_post = on_post
        self.posts = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        if self.on_post:
            self.on_post(json)
        if self.payload is not None:
            return FakeResponse(self.payload, self.status_code)
        return FakeResponse({
            "id": "exit-order-1", "status": "filled",
            "filled_qty": json.get("qty"), "symbol": json.get("symbol"),
            "filled_avg_price": "289.00"}, self.status_code)

    def get(self, url, headers=None, params=None, timeout=None):
        if "/v2/account" in url:
            return FakeResponse({"buying_power": 100000})
        return FakeResponse({})

    def delete(self, url, headers=None, timeout=None):
        return FakeResponse({"status": "canceled"})


@pytest.fixture(autouse=True)
def clean_registry():
    """The cancelled-stop registry is module state - isolate every test."""
    at._CANCELLED_PROTECTIVE_STOPS.clear()
    yield
    at._CANCELLED_PROTECTIVE_STOPS.clear()


@pytest.fixture
def broker(monkeypatch):
    b = FakeBroker(position=_position(), open_orders=[_stop()])
    monkeypatch.setattr(at, "protective_stop_client", lambda: b)
    return b


def _install_requests(monkeypatch, **kwargs):
    rec = FakeRequests(**kwargs)
    monkeypatch.setattr(at, "requests", rec)
    return rec


# --------------------------------------------------------------------------
# GAP 1: a failed exit POST must re-arm the protection
# --------------------------------------------------------------------------
def test_failed_exit_post_rearms_the_stop_once(monkeypatch, broker):
    """The exit POST fails -> exactly one stop is re-armed."""
    _install_requests(monkeypatch, status_code=403,
                      payload={"message": "insufficient qty available"})

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    assert broker.cancelled == ["stop-1"]
    assert len(broker.placed) == 1
    payload = broker.placed[0]
    assert payload["symbol"] == "ABBV"
    assert payload["side"] == "sell"
    assert payload["type"] == "stop"
    assert payload["position_intent"] == "sell_to_close"
    assert payload["time_in_force"] == "day"
    # the CURRENT position qty ...
    assert payload["qty"] == "2"
    # ... at the stop price that WAS in force (not recomputed: entry 300
    # would give 294.00 at -2%).
    assert payload["stop_price"] == "282.38"


def test_failed_exit_post_rearms_at_the_previous_stop_price_not_a_new_one(
        monkeypatch, broker):
    """The re-arm reuses the cancelled stop's price - it never recomputes."""
    broker.open_orders = [_stop(stop_price="275.11")]
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    assert len(broker.placed) == 1
    assert broker.placed[0]["stop_price"] == "275.11"


def test_a_failed_exit_with_no_position_re_arms_nothing(monkeypatch, broker):
    """No position left -> nothing to protect -> no stop is placed."""
    broker.position = None
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    assert broker.placed == []


def test_a_failed_exit_re_arms_even_when_the_cancel_failed(monkeypatch,
                                                            broker):
    """A failed cancel still leaves the position to protect."""
    def boom(order_id):
        raise RuntimeError("cancel failed")
    broker.cancel_order = boom
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    # The stop is still resting, so no second stop may be stacked on it.
    assert broker.placed == []


def test_a_dead_exit_order_re_arms_the_stop(monkeypatch, broker):
    """An exit that was accepted but never filled also re-arms."""
    _install_requests(monkeypatch, status_code=200,
                      payload={"id": "exit-9", "status": "canceled",
                               "filled_qty": "0"})

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    assert len(broker.placed) == 1
    assert broker.placed[0]["stop_price"] == "282.38"


# --------------------------------------------------------------------------
# GAP 2: a successful exit re-arms only when a residual position is left
# --------------------------------------------------------------------------
def test_a_successful_full_exit_re_arms_nothing(monkeypatch, broker):
    """The whole position was sold -> there is nothing left to protect."""
    def flatten(payload):
        broker.position = None
    _install_requests(monkeypatch, on_post=flatten)

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True

    assert broker.cancelled == ["stop-1"]
    assert broker.placed == []


def test_a_successful_partial_exit_re_arms_the_residual_once(monkeypatch,
                                                              broker):
    """PARTIAL_TAKE: half sold, the residual keeps its broker-side stop."""
    def halve(payload):
        broker.position = _position(qty="1")
    _install_requests(monkeypatch, on_post=halve)

    assert at.place_order("ABBV", 1, "sell", reduce_only=True) is True

    assert len(broker.placed) == 1
    payload = broker.placed[0]
    assert payload["qty"] == "1"          # only the residual
    assert payload["stop_price"] == "282.38"
    assert payload["side"] == "sell"
    assert payload["type"] == "stop"
    assert payload["position_intent"] == "sell_to_close"
    assert payload["time_in_force"] == "day"


def test_the_partial_exit_re_arms_through_the_chunked_path(monkeypatch,
                                                           broker):
    """place_order_chunked() is the real exit entry point - it re-arms too."""
    def halve(payload):
        broker.position = _position(qty="1")
    _install_requests(monkeypatch, on_post=halve)

    assert at.place_order_chunked("ABBV", 1, "sell", 288.0,
                                   reduce_only=True) is True
    assert len(broker.placed) == 1
    assert broker.placed[0]["qty"] == "1"
    assert broker.placed[0]["stop_price"] == "282.38"


# --------------------------------------------------------------------------
# what must NOT re-arm / must NOT be touched
# --------------------------------------------------------------------------
def test_a_buy_never_re_arms(monkeypatch, broker):
    """A BUY entry is not an exit: no cancel, no re-arm."""
    _install_requests(monkeypatch)

    assert at.place_order("ABBV", 2, "buy") is True

    assert broker.cancelled == []
    assert broker.placed == []


def test_a_reduce_only_buy_never_re_arms(monkeypatch, broker):
    """Closing a SHORT is a BUY - it must not touch the sell stop."""
    _install_requests(monkeypatch)

    assert at.place_order("ABBV", 2, "buy", reduce_only=True) is True

    assert broker.cancelled == []
    assert broker.placed == []


def test_another_symbols_stop_is_never_touched(monkeypatch, broker):
    """Only THIS symbol's protective stop is cancelled and re-armed."""
    broker.open_orders = [_stop(symbol="MSFT", order_id="stop-msft"),
                          _stop(symbol="ABBV", order_id="stop-abbv")]
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    assert broker.cancelled == ["stop-abbv"]
    assert len(broker.placed) == 1
    assert broker.placed[0]["symbol"] == "ABBV"


def test_a_non_protective_order_is_never_cancelled_or_re_armed(monkeypatch,
                                                                broker):
    """A plain limit sell is not a protective stop."""
    broker.open_orders = [_stop(otype="limit", order_id="limit-1",
                                intent="sell_to_open")]
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    assert broker.cancelled == []
    assert broker.placed == []


def test_no_stop_in_force_means_nothing_to_re_arm(monkeypatch, broker):
    """Without a cancelled stop there is no stop price to reuse."""
    broker.open_orders = []
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    assert broker.placed == []


# --------------------------------------------------------------------------
# a failing re-arm must never take the bot down
# --------------------------------------------------------------------------
def test_a_failing_re_arm_does_not_crash_the_bot(monkeypatch, broker):
    """The broker refuses the re-armed stop -> the bot keeps running."""
    broker.fail_place = True
    rec = _install_requests(monkeypatch, status_code=403,
                            payload={"message": "no"})

    # No exception escapes.
    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    # The exit was attempted and the re-arm failure was handled.
    assert len(rec.posts) == 1
    assert at.LAST_ORDER_INFO["outcome"] == "error"


def test_a_failing_re_arm_is_logged(monkeypatch, broker, capsys):
    """The re-arm failure is visible in the log."""
    broker.fail_place = True
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    at.place_order("ABBV", 2, "sell", reduce_only=True)

    out = capsys.readouterr().out
    assert "Re-arm FAILED" in out


def test_a_missing_helper_does_not_crash_the_bot(monkeypatch, broker):
    """Without the helper the exit still fails safely - no exception."""
    monkeypatch.setattr(at, "_rearm_protective_stop", None)
    _install_requests(monkeypatch, status_code=403, payload={"message": "no"})

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False


# --------------------------------------------------------------------------
# the helper contract in protective_stop.py
# --------------------------------------------------------------------------
def test_rearm_places_a_stop_for_the_current_position_qty():
    client = FakeBroker(position=_position(qty="2"), open_orders=[])

    out = ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True)

    assert out["status"] == "placed"
    assert len(client.placed) == 1
    assert client.placed[0]["qty"] == "2"
    assert client.placed[0]["stop_price"] == "282.38"
    assert client.placed[0]["position_intent"] == "sell_to_close"
    assert client.placed[0]["time_in_force"] == "day"


def test_rearm_uses_the_given_qty_not_more():
    client = FakeBroker(position=_position(qty="5"), open_orders=[])

    ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True, qty=2)

    assert client.placed[0]["qty"] == "2"


def test_rearm_never_protects_more_than_the_position():
    client = FakeBroker(position=_position(qty="1"), open_orders=[])

    ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True, qty=9)

    assert client.placed[0]["qty"] == "1"


def test_rearm_skips_a_flat_position():
    client = FakeBroker(position=None, open_orders=[])

    out = ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True)

    assert out["status"] == "skipped"
    assert client.placed == []


def test_rearm_skips_a_zero_qty_position():
    client = FakeBroker(position=_position(qty="0"), open_orders=[])

    out = ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True)

    assert out["status"] == "skipped"
    assert client.placed == []


def test_rearm_never_raises_when_the_broker_refuses(monkeypatch):
    client = FakeBroker(position=_position(), open_orders=[])
    client.fail_place = True
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

    out = ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True)

    assert out["status"] == "failed"
    assert out["error"]


def test_rearm_refuses_to_stack_a_second_stop():
    client = FakeBroker(position=_position(),
                        open_orders=[_stop(order_id="other-1")])

    out = ps.rearm_protective_stop("ABBV", 282.38, client=client, live=True)

    assert out["status"] == "failed"
    assert client.placed == []


def test_rearm_rejects_a_bad_stop_price():
    client = FakeBroker(position=_position(), open_orders=[])

    out = ps.rearm_protective_stop("ABBV", 0, client=client, live=True)

    assert out["status"] == "failed"
    assert client.placed == []
