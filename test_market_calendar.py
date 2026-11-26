#!/usr/bin/env python3
"""Tests for the exchange-calendar-aware session hours (2026-11-26).

Fully OFFLINE: every calendar fetch is stubbed.  No network, no orders, no
order of magnitude of live state touched.

What is covered:
  * a normal session        -> 09:30-16:00 ET
  * a half day (2026-11-27) -> 09:30-13:00 ET
  * a holiday (2026-11-26)  -> no session at all
  * the offline fallback chain (network error -> static table -> 09:30-16:00)
  * malformed API payloads must never raise
  * the wiring in auto_trade.get_current_time_info(): the kill zone must
    fire on a half day, and the close danger zone must land on the real
    session close.
"""
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import market_calendar as mc
import auto_trade as at


def _row(day, open_hhmm="09:30", close_hhmm="16:00"):
    """One Alpaca calendar row, shaped exactly like the real API."""
    return {"date": day, "open": open_hhmm, "close": close_hhmm,
            "session_open": "0400", "session_close": "2000",
            "settlement_date": day}


class _FakeResponse:
    """Minimal stand-in for an urllib response object."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestMarketCalendarResolution(unittest.TestCase):
    """The module itself: Alpaca API, static fallback, plain fallback."""

    def setUp(self):
        mc.reset_cache()

    def tearDown(self):
        mc.reset_cache()

    # --- primary source -------------------------------------------------

    def test_normal_day_is_0930_to_1600(self):
        rows = [_row("2026-11-20"), _row("2026-11-23"), _row("2026-11-24")]
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=rows):
            session = mc.resolve_session(date(2026, 11, 20))
        self.assertFalse(session.is_closed)
        self.assertEqual(session.open_min, 9 * 60 + 30)
        self.assertEqual(session.close_min, 16 * 60)
        self.assertEqual(session.source, "alpaca")

    def test_half_day_closes_at_1300(self):
        rows = [_row("2026-11-25"), _row("2026-11-27", close_hhmm="13:00")]
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=rows):
            session = mc.resolve_session(date(2026, 11, 27))
        self.assertFalse(session.is_closed)
        self.assertEqual(session.open_min, 9 * 60 + 30)
        self.assertEqual(session.close_min, 13 * 60)
        self.assertEqual(mc.minutes_to_hhmm(session.close_min), "13:00")

    def test_holiday_has_no_session(self):
        # Alpaca OMITS closed days: 2026-11-26 (Thanksgiving) has no row.
        rows = [_row("2026-11-24"), _row("2026-11-27", close_hhmm="13:00")]
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=rows):
            session = mc.resolve_session(date(2026, 11, 26))
        self.assertTrue(session.is_closed)

    def test_other_early_close_is_1300(self):
        rows = [_row("2026-12-23"), _row("2026-12-24", close_hhmm="13:00"),
                _row("2026-12-28")]
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=rows):
            session = mc.resolve_session(date(2026, 12, 24))
        self.assertFalse(session.is_closed)
        self.assertEqual(session.close_min, 13 * 60)

    # --- fallback chain --------------------------------------------------

    def test_network_error_falls_back_to_static_table(self):
        with mock.patch.object(mc, "_fetch_calendar_window",
                               side_effect=OSError("network down")):
            half_day = mc.resolve_session(date(2026, 11, 27))
            holiday = mc.resolve_session(date(2026, 11, 26))
        self.assertEqual(half_day.source, "static")
        self.assertEqual(half_day.close_min, 13 * 60)
        self.assertTrue(holiday.is_closed)
        self.assertEqual(holiday.source, "static")

    def test_unknown_date_falls_back_to_plain_session(self):
        # Neither the API nor the static table knows this date -> the
        # historical 09:30-16:00 behaviour.
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=[]):
            session = mc.resolve_session(date(2031, 5, 13))
        self.assertFalse(session.is_closed)
        self.assertEqual(session.open_min, 9 * 60 + 30)
        self.assertEqual(session.close_min, 16 * 60)
        self.assertEqual(session.source, "fallback")

    def test_malformed_payload_does_not_raise(self):
        broken = [
            "not-a-dict",
            {"date": "2026-11-27"},
            {"date": "2026-11-27", "open": "not-a-time", "close": None},
            {"date": 20261127, "open": "09:30", "close": "16:00"},
            {"open": "09:30", "close": "16:00"},
        ]
        with mock.patch.object(mc, "_fetch_calendar_window", return_value=broken):
            session = mc.resolve_session(date(2026, 11, 27))
        self.assertFalse(session.is_closed)
        self.assertEqual(session.close_min, 13 * 60)   # static table answer
        self.assertEqual(session.source, "static")

    def test_non_list_payload_does_not_raise(self):
        with mock.patch.object(mc, "_fetch_calendar_window",
                               side_effect=ValueError("payload is not a list")):
            session = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(session.source, "static")
        self.assertEqual(session.close_min, 13 * 60)

    def test_result_is_cached_per_day(self):
        rows = [_row("2026-11-27", close_hhmm="13:00")]
        with mock.patch.object(mc, "_fetch_calendar_window",
                               return_value=rows) as fetch:
            first = mc.resolve_session(date(2026, 11, 27))
            second = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(first, second)
        self.assertEqual(fetch.call_count, 1)

    def test_fetch_uses_paper_calendar_url_and_headers(self):
        """The real fetch path (still offline): url + headers are right."""
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["headers"] = dict(request.header_items())
            return _FakeResponse([_row("2026-11-27", close_hhmm="13:00")])

        with mock.patch.dict(os.environ, {"ALPACA_API_KEY": "k",
                                          "ALPACA_API_SECRET": "s"}):
            with mock.patch.object(mc.urllib.request, "urlopen", fake_urlopen):
                session = mc.resolve_session(date(2026, 11, 27))
        self.assertIn("/v2/calendar?start=", seen["url"])
        self.assertIn("end=", seen["url"])
        header_names = {name.lower() for name in seen["headers"]}
        self.assertIn("apca-api-key-id", header_names)
        self.assertIn("apca-api-secret-key", header_names)
        self.assertEqual(session.close_min, 13 * 60)

    def test_fetch_transport_error_degrades_to_static(self):
        def boom(request, timeout=None):
            raise OSError("connection reset")
        with mock.patch.dict(os.environ, {"ALPACA_API_KEY": "k",
                                          "ALPACA_API_SECRET": "s"}):
            with mock.patch.object(mc.urllib.request, "urlopen", boom):
                session = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(session.source, "static")
        self.assertEqual(session.close_min, 13 * 60)

    def test_non_json_body_degrades_to_static(self):
        class _BadBody:
            def read(self):
                return b"<html>502 Bad Gateway</html>"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.dict(os.environ, {"ALPACA_API_KEY": "k",
                                          "ALPACA_API_SECRET": "s"}):
            with mock.patch.object(mc.urllib.request, "urlopen",
                                   lambda request, timeout=None: _BadBody()):
                session = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(session.source, "static")
        self.assertEqual(session.close_min, 13 * 60)

    def test_http_error_degrades_to_static(self):
        import urllib.error

        def boom(request, timeout=None):
            raise urllib.error.HTTPError("url", 503, "unavailable", None, None)

        with mock.patch.dict(os.environ, {"ALPACA_API_KEY": "k",
                                          "ALPACA_API_SECRET": "s"}):
            with mock.patch.object(mc.urllib.request, "urlopen", boom):
                session = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(session.source, "static")
        self.assertEqual(session.close_min, 13 * 60)

    def test_missing_credentials_degrade_to_static(self):
        with mock.patch.dict(os.environ, {"ALPACA_API_KEY": "",
                                          "ALPACA_API_SECRET": ""}):
            with mock.patch.object(mc, "_read_env_file", return_value={}):
                session = mc.resolve_session(date(2026, 11, 27))
        self.assertEqual(session.source, "static")
        self.assertEqual(session.close_min, 13 * 60)

    def test_offline_and_api_paths_agree(self):
        """The offline fallback must not invent a session the API rejects."""
        for day in ("2026-11-26",  # Thanksgiving
                    "2026-11-27",  # half day
                    "2026-11-28",  # Saturday
                    "2026-11-29",  # Sunday
                    "2026-12-24",  # early close
                    "2026-12-25"):  # Christmas
            with mock.patch.object(mc, "_fetch_calendar_window",
                                   side_effect=OSError("down")):
                offline = mc.resolve_session(date.fromisoformat(day))
            mc.reset_cache()
            live = mc.resolve_session(date.fromisoformat(day))
            self.assertEqual(offline.is_closed, live.is_closed, day)
            self.assertEqual(offline.close_min, live.close_min, day)


class TestTimeInfoWiring(unittest.TestCase):
    """auto_trade.get_current_time_info() must use the real session."""

    HALF_DAY = mc.Session("2026-11-27", 9 * 60 + 30, 13 * 60, False, "alpaca")
    NORMAL = mc.Session("2026-11-20", 9 * 60 + 30, 16 * 60, False, "alpaca")
    CLOSED = mc.Session("2026-11-26", 9 * 60 + 30, 16 * 60, True, "alpaca")

    def _time_info(self, moment, session, is_open=True, source="alpaca"):
        with mock.patch.object(at, "_us_eastern_now", return_value=moment), \
             mock.patch.object(at, "_alpaca_market_state",
                               return_value=(is_open, source)), \
             mock.patch.object(at, "_resolve_market_session",
                               return_value=session):
            return at.get_current_time_info()

    # --- kill zone -------------------------------------------------------

    def test_kill_zone_fires_on_a_half_day(self):
        # 11:30 ET on Fri 2026-11-27: inside the last 2h of the 13:00 close.
        info = self._time_info(datetime(2026, 11, 27, 11, 30), self.HALF_DAY)
        self.assertTrue(info["is_kill_zone"])

    def test_kill_zone_does_not_fire_at_the_half_day_open(self):
        info = self._time_info(datetime(2026, 11, 27, 10, 0), self.HALF_DAY)
        self.assertFalse(info["is_kill_zone"])

    def test_kill_zone_normal_day_is_1400_to_1600(self):
        self.assertFalse(self._time_info(
            datetime(2026, 11, 20, 13, 59), self.NORMAL)["is_kill_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 20, 14, 0), self.NORMAL)["is_kill_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 20, 15, 59), self.NORMAL)["is_kill_zone"])

    # --- danger zone -----------------------------------------------------

    def test_close_danger_zone_lands_on_the_real_close(self):
        # 12:30-13:00 ET is the close danger window on the 13:00 half day.
        self.assertFalse(self._time_info(
            datetime(2026, 11, 27, 12, 29), self.HALF_DAY)["is_danger_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 27, 12, 30), self.HALF_DAY)["is_danger_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 27, 12, 59), self.HALF_DAY)["is_danger_zone"])

    def test_open_danger_zone_is_the_first_hour_of_the_session(self):
        self.assertTrue(self._time_info(
            datetime(2026, 11, 27, 9, 30), self.HALF_DAY)["is_danger_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 27, 10, 29), self.HALF_DAY)["is_danger_zone"])
        self.assertFalse(self._time_info(
            datetime(2026, 11, 27, 10, 30), self.HALF_DAY)["is_danger_zone"])

    def test_close_danger_zone_normal_day_is_1530_to_1600(self):
        self.assertFalse(self._time_info(
            datetime(2026, 11, 20, 15, 29), self.NORMAL)["is_danger_zone"])
        self.assertTrue(self._time_info(
            datetime(2026, 11, 20, 15, 30), self.NORMAL)["is_danger_zone"])

    # --- closed day ------------------------------------------------------

    def test_closed_day_has_no_windows_and_no_market(self):
        info = self._time_info(datetime(2026, 11, 26, 12, 0), self.CLOSED)
        self.assertTrue(info["session_closed"])
        self.assertFalse(info["is_market_open"])
        self.assertFalse(info["entries_allowed"])
        self.assertFalse(info["is_danger_zone"])
        self.assertFalse(info["is_kill_zone"])

    def test_closed_day_closes_the_market_even_when_the_clock_says_open(self):
        # The local weekday fallback would call Thanksgiving "open"; the
        # calendar must win.
        info = self._time_info(datetime(2026, 11, 26, 12, 0), self.CLOSED,
                                is_open=True)
        self.assertFalse(info["is_market_open"])

    # --- reported session ------------------------------------------------

    def test_session_is_reported(self):
        info = self._time_info(datetime(2026, 11, 27, 10, 0), self.HALF_DAY)
        self.assertEqual(info["session_open"], "09:30")
        self.assertEqual(info["session_close"], "13:00")
        self.assertFalse(info["session_closed"])
        self.assertEqual(info["session_source"], "alpaca")

    def test_broken_calendar_falls_back_to_the_hardcoded_session(self):
        with mock.patch.object(at, "_us_eastern_now",
                               return_value=datetime(2026, 11, 27, 10, 0)), \
             mock.patch.object(at, "_alpaca_market_state",
                               return_value=(True, "alpaca")), \
             mock.patch.object(at, "_resolve_market_session",
                               side_effect=RuntimeError("boom")):
            info = at.get_current_time_info()
        self.assertEqual(info["session_open"], "09:30")
        self.assertEqual(info["session_close"], "16:00")
        self.assertFalse(info["session_closed"])


if __name__ == "__main__":
    unittest.main()
