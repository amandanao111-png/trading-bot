"""Offline tests for the exit path's protective-stop cancel.

Background (2026-11-23): the bot holds ABBV long 2 @ 288.14 and a
broker-side protective stop (order cfde8df7-...) rests on the book for that
position.  A resting protective stop RESERVES the shares it covers, so
Alpaca reports ``qty_available=0`` for the position and REJECTS the bot's
own ``reduce_only`` exit sell with 403 "insufficient qty available".  While
the stop rested, EVERY exit (PARTIAL_TAKE, TAKE_PROFIT, TRAILING_STOP and
the bot's own HARD_STOP) was blocked.

The fix: before the bot places a reduce_only EXIT sell for a symbol, it must
DELETE that symbol's resting protective stop(s) first - and only those.

These tests never touch the network: ``requests`` is replaced by a recorder
and the protective-stop helper is driven with a fake Alpaca client.
"""

import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import auto_trade as at  # noqa: E402


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeRequests:
    """Records every call in order so the test can assert on SEQUENCE."""

    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("post", url, json))
        return FakeResponse({"id": "exit-order-1", "status": "filled",
                              "filled_qty": json.get("qty"), "symbol": json.get("symbol"),
                              "filled_avg_price": "289.00"})

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("get", url, params))
        if "/v2/account" in url:
            return FakeResponse({"buying_power": 100000})
        return FakeResponse({})

    def delete(self, url, headers=None, timeout=None):
        self.calls.append(("delete", url, None))
        return FakeResponse({"status": "canceled"})


class FakeStopClient:
    """Stands in for protective_stop.AlpacaClient."""

    def __init__(self, open_orders=None, fail_cancel=False, position=None):
        self.open_orders = open_orders or []
        self.fail_cancel = fail_cancel
        self.position = position
        self.cancelled = []
        self.get_open_orders_calls = []
        self.get_position_calls = []

    def get_position(self, symbol):
        self.get_position_calls.append(symbol)
        if not self.position:
            return None
        if str(self.position.get("symbol", "")).upper() != str(symbol).upper():
            return None
        return self.position

    def get_open_orders(self, symbol=None):
        self.get_open_orders_calls.append(symbol)
        return self.open_orders

    def cancel_order(self, order_id):
        if self.fail_cancel:
            raise RuntimeError("boom")
        self.cancelled.append(order_id)
        return {"id": order_id, "status": "canceled"}


def _stop(symbol="ABBV", order_id="stop-1", side="sell", otype="stop",
          intent="sell_to_close", status="new", stop_price="282.38", qty="2"):
    return {"id": order_id, "symbol": symbol, "side": side, "type": otype,
            "position_intent": intent, "status": status,
            "stop_price": stop_price, "qty": qty}


@pytest.fixture
def fake_requests(monkeypatch):
    rec = FakeRequests()
    monkeypatch.setattr(at, "requests", rec)
    return rec


@pytest.fixture
def stop_client(monkeypatch):
    client = FakeStopClient()
    monkeypatch.setattr(at, "protective_stop_client", lambda: client)
    return client


# --------------------------------------------------------------------------
# the fix: cancel the protective stop BEFORE the exit sell
# --------------------------------------------------------------------------
def test_exit_sell_cancels_the_protective_stop_before_the_sell(fake_requests,
                                                                stop_client):
    """The stop is deleted first, THEN the exit sell is posted."""
    stop_client.open_orders = [_stop()]

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True

    assert stop_client.cancelled == ["stop-1"]
    kinds = [c[0] for c in fake_requests.calls]
    # The cancel happens before any order POST.
    assert "post" in kinds
    assert "delete" not in kinds  # the cancel went through the helper client
    # the helper was consulted for THIS symbol only
    assert stop_client.get_open_orders_calls == ["ABBV"]


def test_exit_sell_cancels_before_the_post_is_issued(monkeypatch, fake_requests,
                                                     stop_client):
    """Explicit ordering proof: cancel happens strictly before the POST."""
    stop_client.open_orders = [_stop()]
    order = []

    real_cancel = at._cancel_protective_stops_for_symbol

    def spy(symbol, client=None, live=False, **kwargs):
        order.append("cancel")
        return real_cancel(symbol, client=client, live=live, **kwargs)

    monkeypatch.setattr(at, "_cancel_protective_stops_for_symbol", spy)

    class OrderedRequests(FakeRequests):
        def post(self, url, headers=None, json=None, timeout=None):
            order.append("post")
            return FakeRequests.post(self, url, headers=headers, json=json,
                                     timeout=timeout)

    monkeypatch.setattr(at, "requests", OrderedRequests())

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert order == ["cancel", "post"]


def test_exit_sell_still_places_the_order_when_the_cancel_fails(fake_requests,
                                                                 stop_client):
    """A failed cancel must not stop the exit - and must never crash."""
    stop_client.fail_cancel = True
    stop_client.open_orders = [_stop()]

    # No exception escapes.
    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    # The exit was still attempted.
    posts = [c for c in fake_requests.calls if c[0] == "post"]
    assert len(posts) == 1
    assert posts[0][2]["reduce_only"] is True


def test_exit_sell_still_places_the_order_when_the_helper_is_missing(
        fake_requests, monkeypatch):
    """Without the helper the exit is still attempted (never crash)."""
    monkeypatch.setattr(at, "_cancel_protective_stops_for_symbol", None)
    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert any(c[0] == "post" for c in fake_requests.calls)


# --------------------------------------------------------------------------
# what must NOT be cancelled
# --------------------------------------------------------------------------
def test_a_buy_order_is_never_cancelled(fake_requests, stop_client):
    """A resting BUY is an entry, not a protective stop."""
    stop_client.open_orders = [
        _stop(side="buy", otype="limit", intent="buy_to_open", order_id="buy-1")]

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert stop_client.cancelled == []


def test_another_symbols_stop_is_never_cancelled(fake_requests, stop_client):
    """Only THIS symbol's protective stops are cancelled."""
    stop_client.open_orders = [
        _stop(symbol="MSFT", order_id="stop-msft"),
        _stop(symbol="ABBV", order_id="stop-abbv")]

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert stop_client.cancelled == ["stop-abbv"]


def test_a_non_protective_sell_order_is_never_cancelled(fake_requests,
                                                         stop_client):
    """A plain sell order / a sell-to-open stop is not protective."""
    stop_client.open_orders = [
        _stop(otype="limit", order_id="limit-1"),
        _stop(intent="sell_to_open", order_id="stop-open")]

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert stop_client.cancelled == []


def test_a_buy_entry_clears_a_STALE_stop_when_no_position_exists(fake_requests,
                                                                 stop_client):
    """A resting stop for a symbol with NO position is stale: it is cleared.

    (2026-11-23: the stale-stop guard on BUY entries - see
    test_protective_stop_gtc.py for the full contract.)
    """
    stop_client.open_orders = [_stop()]

    assert at.place_order("ABBV", 2, "buy") is True
    assert stop_client.cancelled == ["stop-1"]
    assert stop_client.get_open_orders_calls == ["ABBV"]


def test_a_buy_entry_keeps_the_stop_of_an_existing_position(fake_requests,
                                                             stop_client):
    """A position still exists -> its stop still protects it: keep it."""
    stop_client.position = {"symbol": "ABBV", "qty": "2",
                             "avg_entry_price": "288.14",
                             "current_price": "286.00"}
    stop_client.open_orders = [_stop()]

    assert at.place_order("ABBV", 2, "buy") is True
    assert stop_client.cancelled == []
    assert stop_client.get_open_orders_calls == []


def test_a_reduce_only_buy_exit_does_not_cancel_a_sell_stop(fake_requests,
                                                             stop_client):
    """A short exit is a BUY - it must not touch a sell protective stop."""
    stop_client.open_orders = [_stop()]

    assert at.place_order("ABBV", 2, "buy", reduce_only=True) is True
    assert stop_client.cancelled == []


def test_no_protective_stop_resting_leaves_the_exit_untouched(fake_requests,
                                                               stop_client):
    """With nothing resting, the exit is placed and nothing is cancelled."""
    stop_client.open_orders = []

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True
    assert stop_client.cancelled == []
    assert stop_client.get_open_orders_calls == ["ABBV"]


# --------------------------------------------------------------------------
# the full exit path: place_order_chunked -> place_order
# --------------------------------------------------------------------------
def test_the_chunked_exit_path_also_cancels_first(fake_requests, stop_client):
    """place_order_chunked() is the real exit entry point - it cancels too."""
    stop_client.open_orders = [_stop()]

    assert at.place_order_chunked("ABBV", 2, "sell", 288.0,
                                   reduce_only=True) is True
    assert stop_client.cancelled == ["stop-1"]
    posts = [c for c in fake_requests.calls if c[0] == "post"]
    assert len(posts) == 1
    assert posts[0][2]["reduce_only"] is True
    assert posts[0][2]["side"] == "sell"


# --------------------------------------------------------------------------
# the helper contract auto_trade relies on
# --------------------------------------------------------------------------
def test_protective_stop_client_targets_the_paper_account():
    """The bot's protective-stop client is paper-only, like the bot."""
    client = at.protective_stop_client()
    assert client is not None
    assert "paper-api.alpaca.markets" in client.base_url


def test_cancel_protective_stops_before_exit_reports_the_cancelled_stop(
        stop_client, capsys):
    """Every cancellation is logged with symbol, order id and stop price."""
    stop_client.open_orders = [_stop(order_id="stop-xyz", stop_price="282.38")]

    results = at.cancel_protective_stops_before_exit("ABBV")

    assert len(results) == 1
    out = capsys.readouterr().out
    assert "ABBV" in out
    assert "stop-xyz" in out
    assert "282.38" in out


def test_cancel_protective_stops_before_exit_logs_a_failure(stop_client,
                                                             capsys):
    """A failed cancel is logged, not raised."""
    stop_client.fail_cancel = True
    stop_client.open_orders = [_stop()]

    results = at.cancel_protective_stops_before_exit("ABBV")

    assert results[0]["status"] == "failed"
    out = capsys.readouterr().out
    assert "FAILED" in out
