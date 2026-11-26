#!/usr/bin/env python3
"""Exchange-calendar-aware US equity session hours.

The bot's intraday risk gates (open danger zone, close danger zone, kill
zone) used to be computed from a HARDCODED 9:30-16:00 ET session.  That is
wrong twice a year:

  * on a HALF DAY (e.g. Fri 2026-11-27, 13:00 ET close) the last hour of
    the session is exactly the hour a half-day gap hits, and the hardcoded
    16:00 close put the bot's close danger window AFTER the market had
    already shut - so the window never fired;
  * on a HOLIDAY (e.g. Thu 2026-11-26 Thanksgiving) there is no session at
    all and the windows are meaningless.

This module resolves the real session open/close for a given ET date:

    1. PRIMARY  - Alpaca's calendar API
                  GET https://paper-api.alpaca.markets/v2/calendar
                      ?start=YYYY-MM-DD&end=YYYY-MM-DD
                  (plain urllib: no new dependency; the headers are the
                  same APCA-API-KEY-ID / APCA-API-SECRET-KEY pair the rest
                  of the bot already uses).
                  NOTE: Alpaca OMITS closed days from the response, so a
                  target date that is missing from a window that DOES
                  contain later trading days is a closed day.
    2. FALLBACK - a static table of US market holidays and early closes
                  (see STATIC_HOLIDAYS / STATIC_EARLY_CLOSES below).
    3. FALLBACK - plain 09:30-16:00, i.e. today's behaviour.

The answer is cached per calendar day.  NOTHING in here raises into the
trading path: a network error, a missing credential or a garbage response
degrades to the next fallback instead of taking the bot down.

All times are minutes from midnight US/Eastern.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date as _date_cls
from datetime import datetime, timedelta, timezone

try:  # pragma: no cover - Python < 3.9 fallback
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover - dotenv is optional here
    load_dotenv = None


# --- configuration ---------------------------------------------------------

CALENDAR_URL = "https://paper-api.alpaca.markets/v2/calendar"
CALENDAR_TIMEOUT = 10          # seconds; the trading loop must not stall
CALENDAR_WINDOW_DAYS = 7       # fetch a window around the target date

DEFAULT_OPEN_MIN = 9 * 60 + 30  # 09:30 ET
DEFAULT_CLOSE_MIN = 16 * 60     # 16:00 ET
EARLY_CLOSE_MIN = 13 * 60       # 13:00 ET

# A confirmed answer (from the API or from the static table) is cached for
# the whole calendar day.  An UNCONFIRMED answer (plain 09:30-16:00) is
# retried every FALLBACK_RETRY_SECONDS so a transient network failure at
# 09:00 cannot pin the wrong session for the rest of the day.
FALLBACK_RETRY_SECONDS = 900

_HERE = os.path.dirname(os.path.abspath(__file__))
_ENV_PATH = os.path.join(_HERE, ".env")


# --- static holiday / early-close table -----------------------------------
#
# Sourced from Alpaca's own /v2/calendar (which mirrors the NYSE/Nasdaq
# schedule) on 2026-11-26, so the offline fallback agrees with the primary
# source instead of guessing.
#
# NOTE the deliberate differences from an often-repeated "early close"
# list: 2026-07-02 is a FULL day (Independence Day 2026 falls on Saturday,
# so the holiday is observed Friday 2026-07-03, which is fully CLOSED);
# 2026-09-07 (Labor Day) is fully CLOSED, not a 13:00 close; and 2026-12-31
# is a FULL day (the 1pm New Year's Eve close only applies when Dec 31
# falls on a Friday - 2026-12-31 is a Thursday).
STATIC_HOLIDAYS = frozenset({
    # 2025
    "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
    "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
    "2025-12-25",
    # 2026
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    # 2027
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    # 2028
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
    # 2029 (Alpaca publishes the 2029 calendar only through 2029-12-24;
    # later dates are unknown to the calendar, not holidays)
    "2029-01-01", "2029-01-15", "2029-02-19", "2029-03-30", "2029-05-28",
    "2029-06-19", "2029-07-04", "2029-09-03", "2029-11-22", "2029-12-25",
})

STATIC_EARLY_CLOSES = frozenset({
    "2025-07-03", "2025-11-28", "2025-12-24",
    "2026-11-27", "2026-12-24",
    "2027-11-26",
    "2028-07-03", "2028-11-24",
    "2029-07-03", "2029-11-23", "2029-12-24",
})


# --- session model ---------------------------------------------------------

@dataclass(frozen=True)
class Session:
    """One US equity trading session, in ET."""

    date: str          # 'YYYY-MM-DD'
    open_min: int      # minutes from midnight ET (meaningless if closed)
    close_min: int     # minutes from midnight ET (meaningless if closed)
    is_closed: bool    # True when the exchange does not trade that day
    source: str        # 'alpaca' | 'static' | 'fallback'


_CACHE: dict = {}      # date string -> (monotonic_ts, Session)
_CACHE_LOCK = threading.Lock()
_ENV_LOADED = False


# --- helpers ---------------------------------------------------------------

def _ensure_env() -> None:
    """Load trading_bot/.env once (never overrides the real environment)."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    if load_dotenv is not None:
        try:
            load_dotenv(_ENV_PATH, override=False)
        except Exception:
            pass


def _read_env_file() -> dict:
    """Minimal .env reader (used only when the key is not in os.environ)."""
    out = {}
    try:
        with open(_ENV_PATH, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                out[name.strip()] = value
    except OSError:
        pass
    return out


def _env_values() -> dict:
    """Read ALPACA_API_KEY / ALPACA_API_SECRET from the environment or .env."""
    _ensure_env()
    values = {}
    file_values = None
    for key in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        value = os.environ.get(key)
        if not value:
            if file_values is None:
                file_values = _read_env_file()
            value = file_values.get(key)
        if value:
            values[key] = value
    return values


def et_now() -> datetime:
    """Current time in US/Eastern (zoneinfo, pytz or a fixed -05:00 offset)."""
    now_utc = datetime.now(timezone.utc)
    if ZoneInfo is not None:
        return now_utc.astimezone(ZoneInfo("America/New_York"))
    try:
        import pytz
        return now_utc.astimezone(pytz.timezone("US/Eastern"))
    except Exception:
        return now_utc.astimezone(timezone(timedelta(hours=-5)))


def _coerce_date(day=None, now=None) -> _date_cls:
    """Accept a date, an ISO string or None (=> today in ET)."""
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, _date_cls):
        return day
    if isinstance(day, str) and day.strip():
        return datetime.strptime(day.strip(), "%Y-%m-%d").date()
    if isinstance(now, datetime):
        return now.date()
    return et_now().date()


def _parse_hhmm(value) -> int:
    """'09:30' -> 570.  Raises ValueError on anything unusable."""
    if not isinstance(value, str):
        raise ValueError("not a time string: %r" % (value,))
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError("bad time: %r" % (value,))
    hours, minutes = int(parts[0]), int(parts[1])
    if not (0 <= hours <= 24) or not (0 <= minutes < 60):
        raise ValueError("out of range: %r" % (value,))
    if hours == 24 and minutes:
        raise ValueError("out of range: %r" % (value,))
    return hours * 60 + minutes


def minutes_to_hhmm(minutes) -> str:
    """570 -> '09:30'."""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return "??:??"
    return "%02d:%02d" % (minutes // 60, minutes % 60)


# --- primary source: Alpaca calendar ---------------------------------------

def _fetch_calendar_window(start: str, end: str) -> list:
    """GET /v2/calendar for [start, end].  Raises on any failure."""
    creds = _env_values()
    key = creds.get("ALPACA_API_KEY")
    secret = creds.get("ALPACA_API_SECRET")
    if not key or not secret:
        raise RuntimeError("missing ALPACA_API_KEY / ALPACA_API_SECRET")
    url = "%s?start=%s&end=%s" % (CALENDAR_URL, start, end)
    request = urllib.request.Request(url, headers={
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
    })
    with urllib.request.urlopen(request, timeout=CALENDAR_TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, list):
        raise ValueError("calendar payload is not a list: %r" % (type(payload),))
    return payload


def _session_from_rows(rows, target: _date_cls):
    """Build a Session from an Alpaca calendar payload, or return None.

    None means "the calendar could not tell us about this date" (empty
    payload, or the published range does not reach the target date).
    """
    target_str = target.isoformat()
    parsed = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = row.get("date")
        if not isinstance(day, str):
            continue
        try:
            open_min = _parse_hhmm(row.get("open"))
            close_min = _parse_hhmm(row.get("close"))
        except (TypeError, ValueError):
            continue
        parsed[day] = (open_min, close_min)

    if target_str in parsed:
        open_min, close_min = parsed[target_str]
        return Session(target_str, open_min, close_min, False, "alpaca")

    # Alpaca omits closed days.  We may only conclude "closed" when the
    # calendar demonstrably covers dates AFTER the target - otherwise the
    # date is simply outside the published range and we know nothing.
    if parsed and max(parsed) > target_str:
        return Session(target_str, DEFAULT_OPEN_MIN, DEFAULT_CLOSE_MIN, True,
                       "alpaca")
    return None


def _static_session(target: _date_cls):
    """Offline answer from the static holiday table (None when unknown).

    Weekends are closed too: the primary source (Alpaca's calendar) omits
    Saturdays and Sundays, so the offline fallback must agree with it
    instead of inventing a phantom 09:30-16:00 session.
    """
    target_str = target.isoformat()
    if target.weekday() >= 5:          # Saturday / Sunday
        return Session(target_str, DEFAULT_OPEN_MIN, DEFAULT_CLOSE_MIN, True,
                       "static")
    if target_str in STATIC_HOLIDAYS:
        return Session(target_str, DEFAULT_OPEN_MIN, DEFAULT_CLOSE_MIN, True,
                       "static")
    if target_str in STATIC_EARLY_CLOSES:
        return Session(target_str, DEFAULT_OPEN_MIN, EARLY_CLOSE_MIN, False,
                       "static")
    return None


# --- public API ------------------------------------------------------------

def resolve_session(day=None, now=None) -> Session:
    """Resolve the real US equity session for `day` (default: today in ET).

    Never raises: any failure degrades to the static table and then to a
    plain 09:30-16:00 session.
    """
    target = _coerce_date(day, now)
    key = target.isoformat()
    now_ts = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        cached_ts, cached_session = cached
        if cached_session.source != "fallback" or (now_ts - cached_ts) < FALLBACK_RETRY_SECONDS:
            return cached_session

    session = None
    try:
        start = (target - timedelta(days=CALENDAR_WINDOW_DAYS)).isoformat()
        end = (target + timedelta(days=CALENDAR_WINDOW_DAYS)).isoformat()
        rows = _fetch_calendar_window(start, end)
        session = _session_from_rows(rows, target)
    except Exception:
        session = None

    if session is None:
        try:
            session = _static_session(target)
        except Exception:
            session = None

    if session is None:
        session = Session(key, DEFAULT_OPEN_MIN, DEFAULT_CLOSE_MIN, False,
                          "fallback")

    with _CACHE_LOCK:
        _CACHE[key] = (now_ts, session)
    return session


def reset_cache() -> None:
    """Drop the per-day cache (used by the test suite)."""
    global _ENV_LOADED
    with _CACHE_LOCK:
        _CACHE.clear()
    _ENV_LOADED = False


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    sess = resolve_session()
    print("date=%s open=%s close=%s closed=%s source=%s" % (
        sess.date, minutes_to_hhmm(sess.open_min),
        minutes_to_hhmm(sess.close_min), sess.is_closed, sess.source))
