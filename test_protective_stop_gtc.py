"""Offline tests for the protective-stop STALE-ENTRY GUARD and the GTC lifetime.

Background (2026-11-23)
------------------------
Two holes in the broker-side protective-stop lifecycle were closed:

* **STALE STOP ON A RE-ENTRY** - the bot only cancelled a symbol's resting
  protective stop before a reduce_only SELL.  If the bot later BUYs the same
  symbol again while the old stop is still resting, that stop (sized for an
  older position) could fire against the FRESH position.  The guard cancels a
  resting stop for a symbol that has NO position, and KEEPS the stop when a
  position exists (it still protects it).

* **OVERNIGHT PROTECTION** - the stop was a DAY order, so it expired at the
  close (21:00 UTC) and the position was unprotected overnight (the bot does
  no exit checks while it sleeps).  A stop may now be GTC (no same-session
  expiry), and a re-arm PRESERVES the time in force of the stop it replaced:
  a cancelled ``gtc`` stop comes back as ``gtc``, a cancelled ``day`` stop
  comes back as ``day``.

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
import protective_stop as ps  # noqa: E402


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------
def _position(symbol="ABBV", qty="2", entry="288.14", price="286.00"):
    return {"symbol": symbol, "qty": qty, "qty_available": qty,
            "avg_entry_price": entry, "current_price": price, "side": "long"}


def _stop(symbol="ABBV", order_id="stop-1", stop_price="282.38", qty="2",
          side="sell", otype="stop", intent="sell_to_close", status="new",
          tif="day"):
    return {"id": order_id, "symbol": symbol, "side": side, "type": otype,
            "position_intent": intent, "status": status, "stop_price": stop_price,
            "qty": qty, "time_in_force": tif}


class FakeBroker:
    """Stands in for protective_stop.AlpacaClient (and the bot's client)."""

    def __init__(self, position=None, open_orders=None, fail_place=False,
                 fail_position=False):
        self.position = position
        self.open_orders = list(open_orders or [])
        self.fail_place = fail_place
        self.fail_position = fail_position
        self.placed = []
        self.cancelled = []
        self.open_order_calls = []
        self.position_calls = []

    # -- read ---------------------------------------------------------
    def get_position(self, symbol):
        self.position_calls.append(symbol)
        if self.fail_position:
            raise RuntimeError("broker unreachable")
        if not self.position:
            return None
        if str(self.position.get("symbol", "")).upper() != str(symbol).upper():
            return None
        return self.position

    def get_open_orders(self, symbol=None):
        self.open_order_calls.append(symbol)
        return list(self.open_orders)

    # -- write --------------------------------------------------------
    def place_order(self, payload):
        if self.fail_place:
            raise RuntimeError("broker refused the stop")
        self.placed.append(payload)
        return {"id": "new-stop-1", "status": "new",
                "symbol": payload["symbol"], "type": payload["type"],
                "qty": payload["qty"], "stop_price": payload["stop_price"],
                "time_in_force": payload.get("time_in_force"),
                "position_intent": payload.get("position_intent")}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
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
        self.calls = []
        self.posts = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("post", url, json))
        self.posts.append((url, json))
        if self.on_post:
            self.on_post(json)
        if self.payload is not None:
            return FakeResponse(self.payload, self.status_code)
        return FakeResponse({
            "id": "order-1", "status": "filled", "filled_qty": json.get("qty"),
            "symbol": json.get("symbol"), "filled_avg_price": "289.00"},
            self.status_code)

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("get", url, params))
        if "/v2/account" in url:
            return FakeResponse({"buying_power": 100000})
        return FakeResponse({})

    def delete(self, url, headers=None, timeout=None):
        self.calls.append(("delete", url, None))
        return FakeResponse({"status": "canceled"})


@pytest.fixture(autouse=True)
def clean_registry():
    """The cancelled-stop registry is module state - isolate every test."""
    at._CANCELLED_PROTECTIVE_STOPS.clear()
    yield
    at._CANCELLED_PROTECTIVE_STOPS.clear()


@pytest.fixture
def broker(monkeypatch):
    b = FakeBroker()
    monkeypatch.setattr(at, "protective_stop_client", lambda: b)
    return b


@pytest.fixture
def requests_rec(monkeypatch):
    rec = FakeRequests()
    monkeypatch.setattr(at, "requests", rec)
    return rec


# ==========================================================================
# PART 1 - stale-stop guard on BUY entries
# ==========================================================================
def test_buy_with_no_position_cancels_the_stale_stop(broker, requests_rec):
    """No position -> a resting stop is STALE and must be cleared first."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stale-1")]

    assert at.place_order("ABBV", 2, "buy") is True

    assert broker.cancelled == ["stale-1"]
    # Only THIS symbol was consulted.
    assert broker.position_calls == ["ABBV"]
    assert broker.open_order_calls == ["ABBV"]


def test_the_stale_stop_is_cancelled_BEFORE_the_entry_is_posted(broker,
                                                                requests_rec):
    """Ordering proof: the cancel happens strictly before the BUY POST."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stale-1")]
    order = []

    real_cancel = at._cancel_protective_stops_for_symbol

    def spy(symbol, client=None, live=False, **kwargs):
        order.append("cancel")
        return real_cancel(symbol, client=client, live=live, **kwargs)

    at._cancel_protective_stops_for_symbol = spy
    try:
        class OrderedRequests(FakeRequests):
            def post(self, url, headers=None, json=None, timeout=None):
                order.append("post")
                return FakeRequests.post(self, url, headers=headers, json=json,
                                         timeout=timeout)

        at.requests = OrderedRequests()
        assert at.place_order("ABBV", 2, "buy") is True
    finally:
        at.requests = requests_rec
        at._cancel_protective_stops_for_symbol = real_cancel

    assert order == ["cancel", "post"]


def test_buy_with_an_existing_position_does_NOT_cancel_its_stop(broker,
                                                                 requests_rec,
                                                                 capsys):
    """The stop still protects that position -> it is KEPT."""
    broker.position = _position(qty="2")
    broker.open_orders = [_stop(order_id="keep-1")]

    assert at.place_order("ABBV", 2, "buy") is True

    assert broker.cancelled == []
    assert broker.open_order_calls == []
    out = capsys.readouterr().out
    # ... and the operator is told the qty may under-cover the new position.
    assert "under-cover" in out


def test_a_buy_of_another_symbol_touches_nothing(broker, requests_rec):
    """BUY ABBV must not cancel MSFT's stop (and vice versa)."""
    broker.position = None
    broker.open_orders = [
        _stop(symbol="MSFT", order_id="stop-msft"),
        _stop(symbol="ABBV", order_id="stop-abbv")]

    assert at.place_order("ABBV", 2, "buy") is True

    # Only ABBV's stop is stale - MSFT's is not even looked at.
    assert broker.cancelled == ["stop-abbv"]
    assert broker.open_order_calls == ["ABBV"]


def test_a_buy_with_no_position_and_no_stop_is_a_no_op(broker, requests_rec):
    """Nothing resting -> nothing is cancelled, the entry still goes out."""
    broker.position = None
    broker.open_orders = []

    assert at.place_order("ABBV", 2, "buy") is True

    assert broker.cancelled == []
    posts = [c for c in requests_rec.calls if c[0] == "post"]
    assert len(posts) == 1
    assert posts[0][2]["side"] == "buy"


def test_the_stale_guard_never_raises_when_the_broker_errors(broker,
                                                             requests_rec):
    """A broker failure on the guard must not stop the entry."""
    broker.position = None
    broker.fail_position = True
    broker.open_orders = [_stop(order_id="stale-1")]

    assert at.place_order("ABBV", 2, "buy") is True

    posts = [c for c in requests_rec.calls if c[0] == "post"]
    assert len(posts) == 1


def test_the_stale_guard_never_raises_when_the_cancel_fails(broker,
                                                            requests_rec):
    """A failed cancel is logged, not raised; the entry still goes out."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stale-1")]

    def boom(order_id):
        raise RuntimeError("cancel failed")
    broker.cancel_order = boom

    assert at.place_order("ABBV", 2, "buy") is True

    posts = [c for c in requests_rec.calls if c[0] == "post"]
    assert len(posts) == 1


def test_a_reduce_only_buy_exit_is_not_an_entry(broker, requests_rec):
    """A reduce_only BUY (short exit) is not an entry - no stale-stop guard."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stop-1")]

    assert at.place_order("ABBV", 2, "buy", reduce_only=True) is True

    assert broker.cancelled == []


def test_a_sell_entry_is_not_an_entry_buy(broker, requests_rec):
    """A plain (non reduce_only) SELL is not an entry buy - guard is inert."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stop-1")]

    assert at.place_order("ABBV", 2, "sell") is True

    assert broker.cancelled == []


def test_the_guard_reports_the_stale_stop_it_cleared(broker, requests_rec,
                                                      capsys):
    """The operator sees what was cleared and why."""
    broker.position = None
    broker.open_orders = [_stop(order_id="stale-1", stop_price="282.38")]

    at.place_order("ABBV", 2, "buy")

    out = capsys.readouterr().out
    assert "STALE" in out
    assert "stale-1" in out
    assert "282.38" in out


# ==========================================================================
# PART 2 - GTC support and time-in-force preservation
# ==========================================================================
def test_gtc_is_an_allowed_time_in_force():
    """The allowed set carries gtc next to day."""
    assert "gtc" in ps.ALLOWED_TIME_IN_FORCE
    assert "day" in ps.ALLOWED_TIME_IN_FORCE


def test_a_gtc_stop_payload_is_accepted():
    """A gtc stop builds a valid payload."""
    payload = ps.build_stop_payload(symbol="ABBV", qty=2, stop_price=282.38,
                                     time_in_force="gtc")
    assert payload["time_in_force"] == "gtc"
    assert payload["side"] == "sell"
    assert payload["type"] == "stop"
    assert payload["position_intent"] == "sell_to_close"


def test_an_invalid_time_in_force_is_still_rejected():
    """Anything outside the allowed set is still refused."""
    for bad in ("ioc", "fok", "opg", "", None, "DAY-TOMORROW"):
        with pytest.raises(ps.ProtectiveStopError):
            ps.build_stop_payload(symbol="ABBV", qty=2, stop_price=282.38,
                                  time_in_force=bad)


def test_the_cli_accepts_gtc():
    """The operator CLI can ask for a gtc stop."""
    args = ps._build_parser().parse_args(
        ["place", "--symbol", "ABBV", "--qty", "2", "--stop-price", "282.38",
         "--time-in-force", "gtc"])
    assert args.time_in_force == "gtc"


def test_find_protective_stops_matches_both_day_and_gtc():
    """The shape, not the lifetime, decides what a protective stop is."""
    orders = [_stop(order_id="stop-day", tif="day"),
              _stop(order_id="stop-gtc", tif="gtc")]
    stops = ps.find_protective_stops(orders, "ABBV")
    assert {s["id"] for s in stops} == {"stop-day", "stop-gtc"}


def test_find_protective_stops_matches_a_gtc_stop_without_a_tif_field():
    """A missing time_in_force field must not hide a protective stop."""
    order = _stop(order_id="stop-1")
    order.pop("time_in_force")
    assert [s["id"] for s in ps.find_protective_stops([order], "ABBV")] == ["stop-1"]


def test_the_exit_path_cancel_clears_a_gtc_stop(broker, requests_rec):
    """A GTC stop reserves the shares too -> the exit must cancel it."""
    broker.position = _position(qty="2")
    broker.open_orders = [_stop(order_id="stop-gtc", tif="gtc")]

    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is True

    assert broker.cancelled == ["stop-gtc"]


def test_the_cancel_helper_records_the_time_in_force(broker):
    """The cancel result carries the lifetime of the cancelled stop."""
    broker.open_orders = [_stop(order_id="stop-gtc", tif="gtc")]

    results = ps.cancel_protective_stops_for_symbol("ABBV", client=broker,
                                                     live=True)

    assert len(results) == 1
    assert results[0]["time_in_force"] == "gtc"
    assert results[0]["order_id"] == "stop-gtc"


def test_the_registry_remembers_the_time_in_force():
    """_remember_cancelled_stop stores the lifetime for the re-arm."""
    entry = at._remember_cancelled_stop(
        "abbv", {"order_id": "stop-gtc", "stop_price": "282.38", "qty": "2",
                 "time_in_force": "gtc"})
    assert entry["time_in_force"] == "gtc"
    assert at.cancelled_protective_stop("ABBV")["time_in_force"] == "gtc"


def test_the_rearm_passes_the_cancelled_time_in_force_to_the_helper(monkeypatch):
    """day -> day, gtc -> gtc."""
    seen = []

    def spy(symbol, stop_price, client=None, live=False, qty=None,
            time_in_force="day", **kwargs):
        seen.append(time_in_force)
        return {"status": "placed", "qty": qty, "stop_price": stop_price,
                "order_id": "rearmed-1"}

    monkeypatch.setattr(at, "_rearm_protective_stop", spy)

    for tif in ("day", "gtc"):
        at.rearm_protective_stop_after_exit(
            "ABBV", "test", cancelled=[{"symbol": "ABBV", "order_id": "s1",
                                        "stop_price": 282.38, "qty": "2",
                                        "time_in_force": tif}],
            require_residual=False)
    assert seen == ["day", "gtc"]


def test_a_rearmed_gtc_stop_keeps_its_lifetime_end_to_end(broker, requests_rec):
    """Exit POST fails -> the stop comes back as gtc, at the same price."""
    broker.position = _position(qty="2")
    broker.open_orders = [_stop(order_id="stop-gtc", tif="gtc",
                                stop_price="282.38")]

    at.requests = FakeRequests(status_code=403,
                               payload={"message": "insufficient qty available"})
    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    assert broker.cancelled == ["stop-gtc"]
    assert len(broker.placed) == 1
    placed = broker.placed[0]
    assert placed["time_in_force"] == "gtc"
    assert placed["stop_price"] == "282.38"
    assert placed["side"] == "sell"
    assert placed["type"] == "stop"
    assert placed["position_intent"] == "sell_to_close"


def test_a_rearmed_day_stop_keeps_its_lifetime_end_to_end(broker, requests_rec):
    """The day -> day case must not regress into a hard-coded gtc."""
    broker.position = _position(qty="2")
    broker.open_orders = [_stop(order_id="stop-day", tif="day",
                                stop_price="282.38")]

    at.requests = FakeRequests(status_code=403,
                               payload={"message": "insufficient qty available"})
    assert at.place_order("ABBV", 2, "sell", reduce_only=True) is False

    assert len(broker.placed) == 1
    assert broker.placed[0]["time_in_force"] == "day"


def test_a_rearm_with_no_remembered_time_in_force_defaults_to_day(monkeypatch):
    """An old registry entry (no time_in_force) still re-arms as day."""
    seen = []

    def spy(symbol, stop_price, client=None, live=False, qty=None,
            time_in_force="day", **kwargs):
        seen.append(time_in_force)
        return {"status": "placed", "qty": qty, "stop_price": stop_price}

    monkeypatch.setattr(at, "_rearm_protective_stop", spy)

    at.rearm_protective_stop_after_exit(
        "ABBV", "test", cancelled=[{"symbol": "ABBV", "order_id": "s1",
                                    "stop_price": 282.38, "qty": "2"}],
        require_residual=False)
    assert seen == ["day"]


def test_the_rearm_helper_defaults_to_day_but_accepts_gtc():
    """rearm_protective_stop() keeps day as its default but takes gtc."""
    import inspect
    sig = inspect.signature(ps.rearm_protective_stop)
    assert sig.parameters["time_in_force"].default == "day"

    broker = FakeBroker(position=_position(qty="2"))
    result = ps.rearm_protective_stop("ABBV", 282.38, client=broker, live=False,
                                      qty=2, time_in_force="gtc")
    assert result["status"] == "dry-run"
    assert result["payload"]["time_in_force"] == "gtc"
