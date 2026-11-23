"""Tests for the broker-side protective stop helper.

These tests never touch the network: a fake Alpaca client is injected, and
every write path is asserted to be a no-op unless ``live=True`` is passed.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import protective_stop as ps  # noqa: E402


class FakeClient:
    """Records every call; returns canned position / order data."""

    def __init__(self, position=None, open_orders=None):
        self.position = position
        self.open_orders = open_orders or []
        self.placed = []
        self.cancelled = []
        self.get_position_calls = 0
        self.get_open_orders_calls = 0

    # -- read ---------------------------------------------------------
    def get_position(self, symbol):
        self.get_position_calls += 1
        return self.position

    def get_open_orders(self, symbol=None):
        self.get_open_orders_calls += 1
        return self.open_orders

    # -- write --------------------------------------------------------
    def place_order(self, payload):
        self.placed.append(payload)
        return {"id": "order-abc", "status": "new", "symbol": payload["symbol"],
                "type": payload["type"], "qty": payload["qty"],
                "stop_price": payload["stop_price"]}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return {"id": order_id, "status": "canceled"}


@pytest.fixture
def position():
    return {
        "symbol": "ABBV",
        "qty": "2",
        "qty_available": "2",
        "avg_entry_price": "288.14",
        "current_price": "289.00",
        "side": "long",
    }


# --------------------------------------------------------------------------
# 1. dry-run emits the right payload and never writes
# --------------------------------------------------------------------------
def test_dry_run_emits_the_right_payload_and_never_writes(position):
    client = FakeClient(position=position)

    out = ps.place_protective_stop(
        symbol="ABBV", qty=2, stop_price=282.38, client=client)

    assert out["mode"] == "dry-run"
    assert client.placed == []                      # nothing POSTed
    assert out["payload"] == {
        "symbol": "ABBV",
        "qty": "2",
        "side": "sell",
        "type": "stop",
        "stop_price": "282.38",
        "time_in_force": "day",
        "position_intent": "sell_to_close",
        "extended_hours": False,
    }
    # the broker-side stop must never be able to flip the position to short
    assert out["payload"]["position_intent"] == "sell_to_close"
    assert out["payload"]["side"] == "sell"
    assert out["payload"]["type"] == "stop"
    assert out["payload"]["time_in_force"] == "day"


def test_dry_run_does_not_write_even_with_live_false_explicit(position):
    client = FakeClient(position=position)
    out = ps.place_protective_stop(
        symbol="ABBV", qty=2, stop_price=282.38, client=client, live=False)
    assert out["mode"] == "dry-run"
    assert client.placed == []


def test_live_mode_places_the_order(position):
    client = FakeClient(position=position)
    out = ps.place_protective_stop(
        symbol="ABBV", qty=2, stop_price=282.38, client=client, live=True)
    assert out["mode"] == "live"
    assert len(client.placed) == 1
    assert client.placed[0]["stop_price"] == "282.38"
    assert out["order_id"] == "order-abc"


def test_stop_price_from_entry_matches_the_bot_hard_cut():
    # auto_trade.py: STOP_LOSS_PCT = 0.02 -> 288.14 * 0.98
    assert ps.stop_price_from_entry(288.14) == 282.38
    assert ps.stop_price_from_entry(288.14, 0.02) == 282.38


# --------------------------------------------------------------------------
# 2. cancel targets the right order id
# --------------------------------------------------------------------------
def test_cancel_dry_run_targets_the_right_order_id():
    client = FakeClient()
    out = ps.cancel_protective_stop("7a5723fc-18d4-49cd-99ac-4c45cc9e8a34",
                                    client=client)
    assert out["mode"] == "dry-run"
    assert out["order_id"] == "7a5723fc-18d4-49cd-99ac-4c45cc9e8a34"
    assert out["method"] == "DELETE"
    assert out["endpoint"] == "/v2/orders/7a5723fc-18d4-49cd-99ac-4c45cc9e8a34"
    assert client.cancelled == []                  # nothing DELETEd


def test_cancel_live_deletes_the_exact_order_id():
    client = FakeClient()
    out = ps.cancel_protective_stop("order-xyz", client=client, live=True)
    assert out["mode"] == "live"
    assert client.cancelled == ["order-xyz"]
    assert out["status"] == "canceled"


def test_cancel_requires_an_order_id():
    client = FakeClient()
    with pytest.raises(ps.ProtectiveStopError):
        ps.cancel_protective_stop("", client=client)


# --------------------------------------------------------------------------
# 3. a stop qty larger than the position is rejected
# --------------------------------------------------------------------------
def test_stop_qty_larger_than_position_is_rejected(position):
    client = FakeClient(position=position)
    with pytest.raises(ps.ProtectiveStopError) as exc:
        ps.place_protective_stop(symbol="ABBV", qty=3, stop_price=282.38,
                                 client=client, live=True)
    assert "exceeds the held position qty" in str(exc.value)
    assert client.placed == []


def test_stop_qty_larger_than_position_is_rejected_in_dry_run_too(position):
    """A dry run must refuse an unsafe payload too - it is a rehearsal."""
    client = FakeClient(position=position)
    with pytest.raises(ps.ProtectiveStopError):
        ps.place_protective_stop(symbol="ABBV", qty=5, stop_price=282.38,
                                 client=client)
    assert client.placed == []


def test_flat_position_is_rejected():
    client = FakeClient(position=None)
    with pytest.raises(ps.ProtectiveStopError):
        ps.place_protective_stop(symbol="ABBV", qty=2, stop_price=282.38,
                                 client=client, live=True)
    assert client.placed == []


# --------------------------------------------------------------------------
# extra guards
# --------------------------------------------------------------------------
def test_sell_stop_above_current_price_is_rejected(position):
    client = FakeClient(position=position)
    with pytest.raises(ps.ProtectiveStopError) as exc:
        ps.place_protective_stop(symbol="ABBV", qty=2, stop_price=295.00,
                                 client=client, live=True)
    assert "not below the current price" in str(exc.value)
    assert client.placed == []


def test_stacking_a_second_exit_order_is_rejected(position):
    client = FakeClient(position=position, open_orders=[
        {"id": "x", "symbol": "ABBV", "type": "stop", "qty": "2"}])
    with pytest.raises(ps.ProtectiveStopError) as exc:
        ps.place_protective_stop(symbol="ABBV", qty=2, stop_price=282.38,
                                 client=client, live=True)
    assert "already exists" in str(exc.value)
    assert client.placed == []


def test_non_paper_base_url_is_refused():
    with pytest.raises(ps.ProtectiveStopError):
        ps.AlpacaClient(base_url=ps.LIVE_BASE_URL, key="k", secret="s")
    with pytest.raises(ps.ProtectiveStopError):
        ps.place_protective_stop(symbol="ABBV", qty=2, stop_price=282.38,
                                 live=True, base_url=ps.LIVE_BASE_URL)


def test_sell_stop_without_sell_to_close_intent_is_rejected(position):
    """Belt-and-braces: never emit a sell stop that could open a short."""
    client = FakeClient(position=position)
    with pytest.raises(ps.ProtectiveStopError):
        ps.place_protective_stop(symbol="ABBV", qty=2, stop_price=282.38,
                                 client=client, live=True,
                                 position_intent="sell_to_open")
    assert client.placed == []
