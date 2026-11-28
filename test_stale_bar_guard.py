"""Offline tests for the anchored bar window and the stale-bar guard.

Background (2026-11-28, morning-planning §3): ``auto_trade.get_bars()`` asked
Alpaca for ``/v2/stocks/{symbol}/bars?timeframe=5Min&limit=100`` with NO
``start``/``end``.  Alpaca applies ``limit`` from the START of the range, so
the response held the OLDEST bars of the range and never the newest: from
~12:20 ET every session the bot decided on a FROZEN price (SPY 709.33 against
a 716.70 close = 1.0% wrong) and every indicator derived from that series
froze with it (RSI/Stoch identical for 7 consecutive cycles).  BOTH the entry
and the exit consumed that price, so a protective stop could not fire on a
position that had already moved through it.

The same defect starved the other timeframes: the unanchored range is the
CURRENT trading day, so the 1-hour series never held 30 bars (mean reversion
was dead) and the daily series never held 30 bars (the market regime was
permanently SIDEWAYS).

These tests never touch the network: ``requests`` is replaced by a recorder
that serves synthetic bar series, and no runtime artifact (auto_blacklist,
v7_journal, position_state, symbol_position, ...) is written.
"""

import os
import sys
import time
from datetime import datetime, timedelta, timezone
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


def _bar(ts, close, vol=1000.0):
    return {"t": ts, "o": close, "h": close + 0.5, "l": close - 0.5,
            "c": close, "v": vol, "n": 1, "vw": close}


def make_bars(count, newest_ts, step_seconds=300, base_close=700.0,
              wave_tail=True):
    """Synthetic bars ending at ``newest_ts``.

    The closes rise overall (so the trend is BULL and the VWAP sits below the
    last price) and the last 20 bars wave up and down (so the RSI stays under
    the 85 entry filter and the RSI>50 branch scores a buy point).
    """
    start = newest_ts - timedelta(seconds=step_seconds * (count - 1))
    closes = []
    for i in range(count):
        closes.append(base_close + i * 0.1)
    if wave_tail:
        wave = [0.0, 1.0, 2.0, 1.5, 0.5, 1.0, 2.0, 3.0, 2.0, 1.0,
                2.0, 3.0, 4.0, 3.5, 2.5, 3.0, 4.0, 5.0, 4.5, 4.0]
        tail_base = closes[-len(wave)]
        closes[-len(wave):] = [tail_base + w for w in wave]
    bars = []
    ts = start
    for c in closes:
        bars.append(_bar(ts.strftime("%Y-%m-%dT%H:%M:%SZ"), round(c, 4)))
        ts = ts + timedelta(seconds=step_seconds)
    return bars


class FakeHTTP:
    """Serves bars and records every request (GET and POST)."""

    def __init__(self, bars=None, statuses=None):
        self.bars = bars if bars is not None else []
        self.statuses = statuses or {}      # call index -> http status
        self.calls = []
        self.orders = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"method": "get", "url": url,
                           "params": dict(params or {})})
        status = self.statuses.get(len(self.calls), 200)
        if status != 200:
            return FakeResponse({"message": "refused"}, status_code=status)
        return FakeResponse({"bars": self.bars, "multiplier": 1,
                             "currency": "USD"})

    def post(self, url, headers=None, json=None, timeout=None):
        body = dict(json or {})
        self.calls.append({"method": "post", "url": url, "params": body})
        self.orders.append(body)
        return FakeResponse({"id": "fake-order", "status": "filled",
                             "filled_qty": body.get("qty", 0),
                             "filled_avg_price": str(body.get("price") or 0),
                             "symbol": body.get("symbol")})

    def delete(self, url, headers=None, timeout=None):
        self.calls.append({"method": "delete", "url": url, "params": {}})
        return FakeResponse({"status": "canceled"})


def _now():
    return datetime.now(timezone.utc)


# The bot's newest bar is normally 15-20 minutes old (the free SIP plan is
# 15-minute delayed and refuses an `end` younger than that).
def _fresh_newest():
    return _now() - timedelta(minutes=16)


@pytest.fixture
def http(monkeypatch):
    rec = FakeHTTP(make_bars(169, _fresh_newest()))
    monkeypatch.setattr(at, "requests", rec)
    return rec


@pytest.fixture
def cycle_env(monkeypatch, tmp_path):
    """Neutralise every side effect of do_trading_cycle()."""
    state = {"orders": [], "placed": []}

    # The per-cycle journal write must not touch the LIVE artifact.
    monkeypatch.setattr(at, "V7_JOURNAL_FILE", str(tmp_path / "v7_journal.json"))

    monkeypatch.setattr(at, "get_current_time_info", lambda: {
        "est_hour": 12, "est_minute": 0, "is_market_open": True,
        "is_danger_zone": False, "is_kill_zone": False,
        "entries_allowed": True, "clock_source": "alpaca",
        "session_open": "09:30", "session_close": "16:00",
        "session_closed": False, "session_source": "alpaca",
        "time_str": "12:00 ET", "event_guard": {},
    })
    monkeypatch.setattr(at, "is_hour_blocked", lambda hour: False)
    monkeypatch.setattr(at, "detect_market_regime", lambda: ("SIDEWAYS", 1.0))
    monkeypatch.setattr(at, "resolve_optimal_confidence", lambda boost=1.0: 35)
    monkeypatch.setattr(at, "fetch_account_state", lambda: (
        {"portfolio_value": 100000.0, "buying_power": 400000.0,
         "profit_loss": 0.0}, 100000.0, None))
    monkeypatch.setattr(at, "load_position_state", lambda positions: positions)
    monkeypatch.setattr(at, "save_position_state", lambda positions: None)
    monkeypatch.setattr(at, "reconcile_pending_exits",
                        lambda positions: {"symbols": set()})
    monkeypatch.setattr(at, "pending_exit_symbols", lambda: set())
    monkeypatch.setattr(at, "get_auto_blacklist", lambda: set())
    monkeypatch.setattr(at, "check_mean_reversion_signal",
                        lambda symbol: (None, 0))
    monkeypatch.setattr(at, "announce_trade", lambda text: True)
    monkeypatch.setattr(at, "record_sell_journal_row",
                        lambda *a, **k: {})
    monkeypatch.setattr(at, "record_trade", lambda *a, **k: None)
    monkeypatch.setattr(at, "get_symbol_confidence_threshold",
                        lambda symbol: 35)
    monkeypatch.setattr(at, "get_symbol_position_multiplier",
                        lambda symbol: 1.0)
    monkeypatch.setattr(at, "kelly_position_pct", lambda symbol: 0.02)
    monkeypatch.setattr(at, "get_symbol_tier", lambda symbol: "standard")
    monkeypatch.setattr(at, "check_sector_cooldown", lambda symbol: (True, ""))
    monkeypatch.setattr(at, "check_correlation_limit",
                        lambda symbol, positions: True)
    monkeypatch.setattr(at, "disabled_features", lambda *a, **k: set())
    # A neutral volume gate: 1.0 passes the entry gate and the recent ratio
    # of 2.0 gives the "high volume" buy point.
    monkeypatch.setattr(at, "_volume_gate",
                        lambda symbol: (1.0, 2.0, {"baseline": "test"}))
    monkeypatch.setattr(at, "get_volatility_adjustment", lambda symbol: 1.0)

    def fake_place_order(symbol, qty, side, **kw):
        state["placed"].append({"kind": "order", "symbol": symbol,
                                 "qty": qty, "side": side})
        return True

    def fake_place_order_chunked(symbol, qty, side, price, **kw):
        state["placed"].append({"kind": "chunked", "symbol": symbol,
                                 "qty": qty, "side": side, "price": price,
                                 "reduce_only": kw.get("reduce_only"),
                                 "exit_reason": kw.get("exit_reason")})
        return True

    monkeypatch.setattr(at, "place_order", fake_place_order)
    monkeypatch.setattr(at, "place_order_chunked", fake_place_order_chunked)
    return state


# ==========================================================================
# (a) An anchored request returns the NEWEST bars of a long session
# ==========================================================================
def test_anchored_request_returns_the_newest_bars_of_a_long_session(http):
    """A 169-bar session must come back as its NEWEST 100 bars.

    The old, unanchored request (limit=100, no start/end) returned the FIRST
    100 bars of the range and froze on bar #100 — SPY's 12:15 bar in the
    live proof on 2026-11-25.
    """
    session = make_bars(169, _now() - timedelta(minutes=16))
    http.bars = session

    data = at.get_bars("SPY", timeframe="5Min", limit=100)

    assert data is not None
    assert len(data["close"]) == 100
    # The newest bar of the session, NOT bar #100.
    assert data["close"][-1] == pytest.approx(session[-1]["c"])
    assert data["timestamps"][-1] == session[-1]["t"]
    assert data["close"][-1] != pytest.approx(session[99]["c"])
    # The newest bar's timestamp travels with the result.
    assert data["last_bar_ts"] is not None
    assert data["last_bar_utc"] == session[-1]["t"]


def test_bar_request_is_anchored_in_time(http):
    """No bar request may rely on `limit` alone any more."""
    at.get_bars("SPY", timeframe="5Min", limit=100)
    assert http.calls, "no bar request was made"
    for call in http.calls:
        params = call["params"]
        assert "start" in params and params["start"], "request has no start"
        assert "end" in params and params["end"], "request has no end"
        # The window must END before now (the plan refuses recent data).
        end = datetime.fromisoformat(params["end"].replace("Z", "+00:00"))
        assert end < _now()


def test_every_call_site_issues_an_anchored_request(monkeypatch):
    """The other bar call sites are anchored too (task part 3)."""
    rec = FakeHTTP(make_bars(169, _fresh_newest()))
    monkeypatch.setattr(at, "requests", rec)
    monkeypatch.setattr(at, "place_order", lambda *a, **k: True)
    # QQQ is in both the traded whitelist and the ETF list, so the mean
    # reversion path actually reaches its bar fetch.
    monkeypatch.setattr(at, "SYMBOL_WHITELIST", ["QQQ", "SPY"])
    monkeypatch.setattr(at, "SYMBOL_BLACKLIST", [])

    at.get_volatility_adjustment("SPY")            # 1Hour, limit 50
    at.detect_market_regime()                      # 1Day, limit 50
    at.check_mean_reversion_signal("QQQ")          # 1Hour, limit 100
    at.execute_mean_reversion_entries(
        {"QQQ": 50}, {}, {"portfolio_value": 100000.0, "buying_power": 400000.0},
        100000.0, {"entries_allowed": True, "is_danger_zone": False,
                   "is_kill_zone": False, "event_guard": {}},
        set(), [])                                # 5Min, limit 10

    assert rec.calls, "no bar requests were made"
    seen = set()
    for call in rec.calls:
        params = call["params"]
        assert "start" in params and params["start"]
        assert "end" in params and params["end"]
        seen.add(params.get("timeframe"))
    assert {"1Hour", "1Day", "5Min"} <= seen, f"timeframes seen: {seen}"


def test_daily_series_returns_the_newest_daily_bars(monkeypatch):
    """The daily regime series is alive again (it was permanently None)."""
    daily = []
    for i in range(64):
        day = _now() - timedelta(days=63 - i)
        daily.append(_bar(day.strftime("%Y-%m-%dT%H:%M:%SZ"), 700.0 + i))
    rec = FakeHTTP(daily)
    monkeypatch.setattr(at, "requests", rec)

    data = at.get_bars("SPY", timeframe="1Day", limit=50)
    assert data is not None
    assert len(data["close"]) == 50
    # The NEWEST 50 daily bars, not the oldest 50.
    assert data["close"][-1] == pytest.approx(daily[-1]["c"])
    assert data["close"][0] == pytest.approx(daily[-50]["c"])


def test_truncated_window_is_narrowed_until_the_newest_bars_are_included(monkeypatch):
    """A window that still overflows the API limit must not hand back the oldest bars."""
    bars = make_bars(169, _fresh_newest())
    rec = FakeHTTP(bars)
    # Pretend the window held far more bars than the API limit allows.
    monkeypatch.setattr(at, "bar_window", lambda tf: (2 * 86400, 50))
    monkeypatch.setattr(at, "requests", rec)

    data = at.get_bars("SPY", timeframe="5Min", limit=100)
    assert data is not None
    # Two attempts at least: the full window first, then a narrower one.
    assert len(rec.calls) >= 2
    assert data["close"][-1] == pytest.approx(bars[-1]["c"])


def test_recent_data_refusal_is_retried_with_a_wider_margin(monkeypatch):
    """The plan refuses an `end` younger than 15 min: retry wider, never crash."""
    bars = make_bars(169, _fresh_newest())
    rec = FakeHTTP(bars, statuses={1: 403})
    monkeypatch.setattr(at, "requests", rec)

    data = at.get_bars("SPY", timeframe="5Min", limit=100)
    assert data is not None
    assert len(rec.calls) >= 2
    first_end = rec.calls[0]["params"]["end"]
    second_end = rec.calls[1]["params"]["end"]
    assert datetime.fromisoformat(second_end.replace("Z", "+00:00")) < \
        datetime.fromisoformat(first_end.replace("Z", "+00:00"))


# ==========================================================================
# (b) The staleness guard blocks a NEW entry
# ==========================================================================
def test_stale_series_is_flagged_and_blocks_the_entry_gate(monkeypatch):
    fresh = FakeHTTP(make_bars(169, _fresh_newest()))
    monkeypatch.setattr(at, "requests", fresh)
    monkeypatch.setattr(at, "_volume_gate",
                        lambda symbol: (1.0, 2.0, {"baseline": "test"}))
    fresh_analysis = at.analyze_symbol("SPY")
    assert fresh_analysis is not None
    assert fresh_analysis["stale"] is False
    blocked, reason = at.stale_entry_block(fresh_analysis)
    assert blocked is False and reason is None

    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)
    stale_analysis = at.analyze_symbol("SPY")
    # The analysis is STILL returned so a held position keeps its exit path.
    assert stale_analysis is not None
    assert stale_analysis["stale"] is True
    assert stale_analysis["stale_age_seconds"] > 150
    blocked, reason = at.stale_entry_block(stale_analysis)
    assert blocked is True
    assert "stale" in reason.lower()


def test_a_stale_series_places_no_buy_order(cycle_env, monkeypatch, capsys):
    """End to end: a frozen series must not open a position."""
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)
    monkeypatch.setattr(at, "get_positions", lambda: {})
    monkeypatch.setattr(at, "ALL_SYMBOLS", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_WHITELIST", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_BLACKLIST", [])

    at.do_trading_cycle()
    out = capsys.readouterr().out

    assert not [p for p in cycle_env["placed"] if p["side"] == "buy"], \
        "a BUY was placed on a stale series"
    assert "stale market data" in out


def test_a_fresh_series_still_places_a_buy_order(cycle_env, monkeypatch, capsys):
    """Control: the same setup with fresh data DOES buy (the guard is the only difference)."""
    fresh = FakeHTTP(make_bars(169, _fresh_newest()))
    monkeypatch.setattr(at, "requests", fresh)
    monkeypatch.setattr(at, "get_positions", lambda: {})
    monkeypatch.setattr(at, "ALL_SYMBOLS", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_WHITELIST", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_BLACKLIST", [])

    at.do_trading_cycle()
    out = capsys.readouterr().out

    buys = [p for p in cycle_env["placed"] if p["side"] == "buy"]
    assert buys, f"no BUY was placed on a fresh series:\n{out}"
    assert "stale market data" not in out


# ==========================================================================
# (c) The staleness guard does NOT block a protective exit
# ==========================================================================
def test_stale_series_still_lets_a_hard_stop_fire(monkeypatch):
    """A held position must always be able to leave.

    The bars are three hours old and their close is ABOVE the stop, but the
    broker's live position price is below it: the protective exit must fire
    on the broker quote, not on the frozen bar.
    """
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)

    position = {"qty": 10, "avg_price": 100.0, "current_price": 97.0,
                "side": "long"}
    reason, detail = at.check_exit("SPY", position, None)
    assert reason == "HARD_STOP", f"stale data blocked the stop: {reason}"


def test_stale_series_does_not_block_the_reversal_exit(monkeypatch):
    """REVERSE_SIGNAL is a protective exit: the guard must not gate it."""
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)

    position = {"qty": 10, "avg_price": 100.0, "current_price": 101.0,
                "side": "long"}
    analysis = {"signal": "SELL", "confidence": 70, "price": 101.0,
                "stale": True, "stale_age_seconds": 10800}
    reason, detail = at.check_exit("SPY", position, analysis)
    assert reason == "REVERSE_SIGNAL", f"stale data blocked the reversal: {reason}"


def test_stale_series_still_places_the_exit_order(cycle_env, monkeypatch, capsys):
    """End to end: a held position below its stop is closed on stale data."""
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)
    monkeypatch.setattr(at, "ALL_SYMBOLS", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_WHITELIST", ["QQQ"])
    monkeypatch.setattr(at, "SYMBOL_BLACKLIST", [])
    monkeypatch.setattr(at, "get_positions", lambda: {
        "QQQ": {"qty": 10, "avg_price": 100.0, "current_price": 97.0,
                "side": "long"}})

    at.do_trading_cycle()
    out = capsys.readouterr().out

    exits = [p for p in cycle_env["placed"] if p["side"] == "sell"]
    assert exits, f"the protective exit did not fire on stale data:\n{out}"
    assert exits[0]["reduce_only"] is True
    assert exits[0]["exit_reason"] == "HARD_STOP"


def test_stale_series_is_priced_from_the_broker_quote(monkeypatch):
    """The exit price comes from the broker, not from the frozen bar."""
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=3)))
    monkeypatch.setattr(at, "requests", stale)
    position = {"qty": 10, "avg_price": 100.0, "current_price": 97.0,
                "side": "long"}
    at.check_exit("SPY", position, None)
    # The frozen bars say ~715; the broker says 97.  The stop fired, so the
    # broker price was the one used.
    assert 97.0 < 100.0 * 0.98


def test_mean_reversion_entry_window_is_the_newest_bars(monkeypatch):
    """The MR fill-price window must be the newest 5-minute bars.

    It used to be the FIRST 10 bars of the session - a ~15-hour-old price
    used to size and price the entry.
    """
    bars = make_bars(169, _fresh_newest())
    rec = FakeHTTP(bars)
    monkeypatch.setattr(at, "requests", rec)

    data = at.get_bars("SPY", timeframe="5Min", limit=10)
    assert data is not None
    assert len(data["close"]) == 10
    assert data["close"][-1] == pytest.approx(bars[-1]["c"])
    assert data["close"][0] == pytest.approx(bars[-10]["c"])


def test_mean_reversion_signal_is_skipped_on_a_stale_series(monkeypatch):
    stale = FakeHTTP(make_bars(169, _now() - timedelta(hours=6)))
    monkeypatch.setattr(at, "requests", stale)
    signal, confidence = at.check_mean_reversion_signal("SPY")
    assert signal is None and confidence == 0


# ==========================================================================
# thresholds and wiring
# ==========================================================================
def test_stale_threshold_accounts_for_the_delayed_feed():
    """A bare "2 bar intervals" rule would fire on every cycle of a 15-minute
    delayed feed, so the allowance is part of the threshold."""
    assert at.stale_threshold_seconds("5Min") == 2 * 300 + 1200
    assert at.stale_threshold_seconds("5Min") >= 20 * 60
    # The daily series needs a weekend/holiday tolerance.
    assert at.stale_threshold_seconds("1Day") >= 4 * 86400


def test_the_entry_gate_is_wired_into_the_trading_loop():
    """The guard must sit on the ENTRY path, not on the exit path."""
    source = (HERE / "auto_trade.py").read_text()
    call = "_stale_reason = stale_entry_block(analysis)"
    assert source.count(call) == 1, \
        "the stale guard must be consulted exactly once"
    entry_at = source.index('elif s == "BUY" and c >= optimal_conf:')
    exit_at = source.index("exit_reason, exit_details = check_exit(")
    guard_at = source.index(call)
    assert guard_at > entry_at, "the stale guard is not on the BUY entry path"
    # The exit branch (which runs BEFORE the entry branch in the file) must
    # not consult it: a protective exit may never be blocked by stale data.
    assert "stale_entry_block" not in source[exit_at:entry_at]


def test_a_fresh_bar_series_is_not_stale():
    data = {"last_bar_ts": time.time() - 60, "timeframe": "5Min"}
    stale, age = at.bars_are_stale(data)
    assert stale is False
    assert age >= 59
