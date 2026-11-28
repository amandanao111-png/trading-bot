#!/usr/bin/env python3
"""
Nova's Trading Bot V9 - Self-Learning Edition
Based on research: RSI+MACD combined strategy (73% win rate)
V9 Features:
- Self-learning from trade history
- Adaptive confidence thresholds
- Performance analysis
- Weekly reports
"""

import requests
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta
import sys
import json
import os
from pathlib import Path
import time
import traceback
import warnings
from dotenv import load_dotenv

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9 fallback
    ZoneInfo = None

# Silence harmless numpy RuntimeWarnings on degenerate series (single-element stddev,
# division-by-zero in variance when only 1 bar in window). Doesn't affect trading logic.
warnings.filterwarnings('ignore', category=RuntimeWarning)

# Load environment variables from .env file
load_dotenv()

# Import learning module
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from learning import record_trade, analyze_performance, get_optimal_confidence, get_weekly_report, load_stats, load_journal, broker_symbol_stats

# Event guard — blocks or halves NEW entries around CPI/PPI/FOMC.
# Imports are wrapped: a guard that cannot load must degrade to "no event
# filtering", never take the trading loop down with it.
try:
    from event_guard import event_guard_state, entry_size_multiplier
except Exception:  # pragma: no cover
    event_guard_state = None
    entry_size_multiplier = None

# Exchange calendar — the real US equity session open/close for a given
# date.  The danger-zone / kill-zone windows used to be computed from a
# HARDCODED 9:30-16:00 ET, which is wrong on half days (Fri 2026-11-27
# closes at 13:00 ET) and on holidays (Thu 2026-11-26 does not trade at
# all).  market_calendar resolves the real session from Alpaca's calendar
# API with a static holiday table as the offline fallback.
# The import is wrapped: a missing/broken calendar module must degrade to
# the old hardcoded 9:30-16:00 behaviour, never take the trading loop down.
try:
    from market_calendar import (
        resolve_session as _resolve_market_session,
        minutes_to_hhmm as _minutes_to_hhmm,
    )
except Exception:  # pragma: no cover
    _resolve_market_session = None
    _minutes_to_hhmm = None

# Volume gate — same-time-of-day baseline (2026-11-17).
# Imports are wrapped: a volume gate that cannot load must degrade to a
# NEUTRAL ratio of 1.0 (never 0), never take the trading loop down.
try:
    from volume_gate import evaluate as _evaluate_volume
except Exception:  # pragma: no cover
    _evaluate_volume = None

# Broker-side protective stops (protective_stop.py, added 2026-11-23).
#
# A resting protective stop RESERVES the shares it covers: Alpaca then
# reports qty_available=0 for the position and REJECTS the bot's own
# reduce_only exit sell with 403 "insufficient qty available".  Observed
# 2026-11-23 on ABBV (order cfde8df7-..., qty=2 @ 288.14): while that stop
# rested, PARTIAL_TAKE / TAKE_PROFIT / TRAILING_STOP and the bot's own
# HARD_STOP could not execute at all.
#
# So before the bot places an exit sell it must take its OWN protective
# stop off the book first.  The HTTP lives in protective_stop.py — nothing
# is duplicated here.  The import is guarded: a missing or broken helper
# must never take the trading loop down.
try:
    from protective_stop import (
        AlpacaClient as _ProtectiveStopClient,
        cancel_protective_stops_for_symbol as _cancel_protective_stops_for_symbol,
        rearm_protective_stop as _rearm_protective_stop,
    )
except Exception:  # pragma: no cover
    _ProtectiveStopClient = None
    _cancel_protective_stops_for_symbol = None
    _rearm_protective_stop = None

# Telegram announcements for trade events.
# Defect fix (2026-11-12): the only Telegram call in this file was
# `send_telegram(alert_msg)` — a function that is defined nowhere in the
# repo and imported nowhere. Every call raised NameError, which a bare
# `except: pass` swallowed, so profit alerts have NEVER been delivered and
# entries/exits were never announced at all. Route announcements through the
# workspace `telegram_send` helper (the same one market_open_monitor.py
# uses), guarded so a missing module can never take the trading loop down.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TELEGRAM_CHAT_ID = "8250061141"
try:
    from telegram_send import send_message as _send_message
except Exception:  # pragma: no cover
    _send_message = None


def announce_trade(text):
    """Send a trade event to Telegram. Never raises, never blocks the loop."""
    if _send_message is None:
        print("   ⚠️ Telegram announce skipped: telegram_send module unavailable")
        return False
    try:
        ok = _send_message(TELEGRAM_CHAT_ID, text)
        print(f"   📣 Telegram announce {'sent' if ok else 'FAILED'}")
        return bool(ok)
    except Exception as e:
        print(f"   ⚠️ Telegram announce error: {e}")
        return False

# API Keys - MUST BE SET VIA ENVIRONMENT VARIABLES
# Set these before running: 
#   export ALPACA_API_KEY="your_key"
#   export ALPACA_API_SECRET="your_secret"
import os
API_KEY = os.environ.get("ALPACA_API_KEY", "")
SECRET_KEY = os.environ.get("ALPACA_API_SECRET", "")

# API Keys - MUST be set via environment variables or .env file
# Set in .env file or export before running:
#   export ALPACA_API_KEY="your_key"
#   export ALPACA_API_SECRET="your_secret"
API_KEY = os.environ.get("ALPACA_API_KEY", "")
SECRET_KEY = os.environ.get("ALPACA_API_SECRET", "")

if not API_KEY or not SECRET_KEY:
    print("ERROR: ALPACA_API_KEY and ALPACA_API_SECRET must be set in .env file")
    print("Please create a .env file in the trading_bot directory")
    sys.exit(1)

BASE_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": SECRET_KEY
}

# === OPTIMIZED CONFIG ===
MAX_POSITION_PCT = 0.15     # 15% max position per stock (legacy — overridden by kelly_position_pct below)
MIN_CONFIDENCE_BUY = 55     # Higher threshold for BUY signals (was 35)
MIN_CONFIDENCE = 35         # Default threshold for other signals


def kelly_position_pct(symbol):
    """Half-Kelly position sizing per symbol, from the BROKER's book.

    2026-11-23 (BLACKLIST_KELLY_HANDOFF.md): the win rate, the sample
    size, the average win and the average loss all used to come from
    `learned_stats.json` plus the RAW journal -- the STALE book (79
    trades, -$6,563 of P&L, a `null` win rate). This function sizes
    EVERY live BUY (`auto_trade.py:2663`), so a wrong win rate sizes
    every position in the account wrong.

    The broker now owns all four numbers, through
    `learning.broker_symbol_stats()` -- the single definition of broker
    truth. The journal still owns `signal` / `confidence` / `reasons`;
    this function never touches them.

    Degrades safely: when the broker view is unavailable it returns the
    conservative 0.5% probe size. A missing artifact must never size a
    position on garbage, and must never take the bot down.

    Returns fractional position size (e.g., 0.02 = 2% of portfolio).
    Negative Kelly = minimal probe size (0.5%).
    """
    try:
        stats = broker_symbol_stats()
        if not stats:
            # Broker truth unavailable -> conservative probe size, never
            # a size derived from the stale book.
            return 0.005

        data = stats.get(symbol)
        if not data:
            return 0.01  # 1% default for symbols without broker history

        n = data.get("n", 0)
        if n < 3:
            return 0.01  # 1% default for symbols without history

        p = data.get("win_rate") or 0.0
        q = 1 - p
        if q <= 0 or p <= 0:
            return 0.005

        aw = data.get("avg_win") or 0.0
        al = data.get("avg_loss") or 0.0
        if al == 0 or aw == 0:
            return 0.01

        b = aw / al
        kelly = (p * b - q) / b
        if kelly <= 0:
            return 0.005  # 0.5% — minimal probe for negative-edge symbols

        # Half-Kelly, capped at 3% (down from 15%)
        return max(0.005, min(kelly * 0.5, 0.03))
    except Exception:
        return 0.005  # Safe default on any error
STOP_LOSS_PCT = 0.02       # 2% stop
TAKE_PROFIT_PCT = 0.08     # 8% take profit (sell remaining after 5% partial)

# === NEW: RISK MANAGEMENT ===
MAX_POSITIONS = 15          # Never exceed 15 open positions
MAX_DAILY_LOSS = 0.03       # Stop if -3% today
MAX_PORTFOLIO_RISK = 0.10   # Never risk more than 10% total
CORRELATION_FILTER = 0.7    # Max 70% similar sector positions

# === NEW: SCALE-OUT STRATEGY ===
SCALE_OUT_1_PCT = 0.05      # Sell 50% at 5% profit
SCALE_OUT_2_PCT = 0.10      # Sell remaining at 10% profit
SCALE_OUT_RATIO = 0.5       # First scale: sell 50%

# === NEW: TRAILING STOP ===
TRAILING_STOP_ENABLED = True
TRAILING_START_PCT = 0.06   # Start trailing at 6% profit
TRAILING_DISTANCE_PCT = 0.03 # Keep 3% below peak

# === NEW: MEAN REVERSION (ETFs) ===
MEAN_REVERSION_ENABLED = True
ETF_LIST = ["QQQ", "SPY", "IWM", "VOO", "DIA", "XLK", "XLE", "XLF", "XLV", "GLD", "SLV"]

# === LOOP SETTINGS ===
LOOP_INTERVAL_MINUTES = 30   # Check every 30 minutes during market hours
MR_RSI_OVERSOLD = 35        # Buy when RSI < 35
MR_PRICE_VWAP_DISCOUNT = 0.02  # Buy when price is 2% below VWAP

# === IMPROVEMENT 1: Tighter PARTIAL_TAKE ===
# PARTIAL_TAKE_50% has 100% WR on 34 trades (avg $132 win).
# Move from +5% to +3% to capture more of these high-probability wins earlier.
PARTIAL_TAKE = 0.03         # Sell 50% at 3% profit (was 5%)

# === IMPROVEMENT 2: Auto-blacklist losers based on history ===
# Symbols with negative P&L AND <50% WR (with >=3 trades) get auto-blacklisted
AUTO_BLACKLIST_ENABLED = True
AUTO_BLACKLIST_MIN_TRADES = 3   # Need at least this many closed trades
AUTO_BLACKLIST_MAX_WIN_RATE = 0.50  # Below this WR = blacklist
AUTO_BLACKLIST_MAX_PNL = -100   # And below this P&L = blacklist
AUTO_BLACKLIST_FILE = "/Users/amandaai/.openclaw/workspace/trading_bot/auto_blacklist.json"

# === IMPROVEMENT 3: Required volume confirmation ===
# Volume confirmation required for entries (was a soft 10pt bonus).
#
# 2026-11-17: the threshold used to be compared against a MIXED baseline —
# one completed 5-min bar vs the mean of the previous 20 bars — so the gate
# rejected almost everything later in the session by construction. The ratio
# is now measured against the SAME time-of-day cumulative volume of the last
# N sessions (see volume_gate.py), where a normal session sits within ~10%
# of the 20-session median. A threshold of exactly 1.0 against a MEDIAN
# baseline rejects half of all normal sessions by construction and locks a
# symbol out for as long as its volume regime stays 10% below the month's
# median (exactly AAPL's situation on 2026-11-10..16). 0.90 therefore means
# "today is running at least as busy as a typical day" while still rejecting
# genuinely dead tape (the replay put the dead sessions at 0.62-0.86).
REQUIRE_VOLUME_CONFIRMATION = True
MIN_VOLUME_RATIO = 0.90     # today's cumulative volume vs the same-time-of-day median

# === IMPROVEMENT 4: Stronger trend filter ===
# Require price > EMA20 by minimum margin (was just "above")
REQUIRE_TREND_STRENGTH = True
MIN_TREND_MARGIN_PCT = 0.5  # Price must be 0.5% above EMA20 (or below for shorts)

# === IMPROVEMENT 5: Trailing stop starts at PARTIAL_TAKE threshold ===
# After taking 50% profit at PARTIAL_TAKE, trail remaining to lock gains
TRAILING_START = 0.03       # Start trailing at 3% profit (matches PARTIAL_TAKE)
TRAILING_DISTANCE = 0.025   # Keep 2.5% below peak (tighter than before)

# === IMPROVEMENT 6: Skip high-volatility entries ===
# If ATR > 4%, intraday noise makes management unreliable
MAX_ENTRY_ATR_PCT = 4.0     # Skip entries when ATR > 4% of price

# === IMPROVEMENT 7: Time-based entry quality ===
# First 60 min and last 30 min historically lose money
EXTENDED_DANGER_ZONE = True
OPEN_DANGER_MINUTES = 60    # Skip entries first 60 min (was 30)
CLOSE_DANGER_MINUTES = 30   # Skip entries last 30 min
# Kill zone = the last KILL_ZONE_MINUTES of the SESSION (not of the clock
# day).  Anchored to the session close so it still fires on a half day
# (Fri 2026-11-27 closes at 13:00 ET -> kill zone 11:00-13:00 ET).
KILL_ZONE_MINUTES = 120     # 2h -> 14:00-16:00 on a normal 9:30-16:00 day

# === NEW: SECTOR COOLDOWN ===
SECTOR_COOLDOWN_HOURS = 24     # Wait 24h after STOP_LOSS in sector
_sector_cooldown = {}          # Internal: tracks cooldown end times

# === EVENT GUARD (CPI / PPI / FOMC) ===
# The bot's other risk gates are all intraday-SHAPE gates (danger zone, kill
# zone, cooldown, daily loss). None of them knew about the CALENDAR, so the
# bot was structurally willing to open a fresh position straight into a CPI
# print -- exactly where the rate path this book trades on gets repriced.
# Governs NEW ENTRIES ONLY. Protective exits are never gated by this: a
# stop-loss that cannot fire because CPI is tomorrow would be a disaster.
EVENT_GUARD_ENABLED = True

def check_sector_cooldown(symbol):
    """Check if sector is in cooldown after STOP_LOSS"""
    global _sector_cooldown
    
    sectors = {
        "AAPL": "tech", "NVDA": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "consumer_tech",
        "META": "tech", "TSLA": "tech", "AMD": "tech", "INTC": "tech",
        "JPM": "finance", "BAC": "finance", "V": "finance", "MA": "finance",
        "JNJ": "healthcare", "UNH": "healthcare", "PFE": "healthcare", "ABBV": "healthcare",
        "WMT": "consumer", "COST": "consumer", "PG": "consumer", "KO": "consumer",
        "QQQ": "index", "SPY": "index", "IWM": "index", "VOO": "index", "DIA": "index",
        "XLK": "sector_tech", "XLE": "sector_energy", "XLF": "sector_finance", "XLV": "sector_health",
        "GLD": "commodity", "SLV": "commodity", "TLT": "bond"
    }
    
    sector = sectors.get(symbol, "other")
    
    # Check if cooldown active
    from datetime import datetime, timedelta
    cooldown_end = _sector_cooldown.get(sector)
    if cooldown_end and datetime.now() < cooldown_end:
        remaining = (cooldown_end - datetime.now()).total_seconds() / 3600
        return False, f"Sector cooldown: {remaining:.1f}h left"
    
    return True, None

def set_sector_cooldown(symbol):
    """Set sector cooldown after STOP_LOSS"""
    global _sector_cooldown
    
    sectors = {
        "AAPL": "tech", "NVDA": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "consumer_tech",
        "META": "tech", "TSLA": "tech", "AMD": "tech", "INTC": "tech",
        "JPM": "finance", "BAC": "finance", "V": "finance", "MA": "finance",
        "JNJ": "healthcare", "UNH": "healthcare", "PFE": "healthcare", "ABBV": "healthcare",
        "WMT": "consumer", "COST": "consumer", "PG": "consumer", "KO": "consumer",
        "QQQ": "index", "SPY": "index", "IWM": "index", "VOO": "index", "DIA": "index",
        "XLK": "sector_tech", "XLE": "sector_energy", "XLF": "sector_finance", "XLV": "sector_health",
        "GLD": "commodity", "SLV": "commodity", "TLT": "bond"
    }
    
    from datetime import datetime, timedelta
    sector = sectors.get(symbol, "other")
    _sector_cooldown[sector] = datetime.now() + timedelta(hours=SECTOR_COOLDOWN_HOURS)
    print(f"   ⚠️ Sector {sector} cooldown set for {SECTOR_COOLDOWN_HOURS}h")

# === PROFIT ALERTS (NEW) ===
PROFIT_ALERT_1 = 0.08      # Alert at 8%
PROFIT_ALERT_2 = 0.10      # Alert at 10%
PROFIT_ALERT_3 = 0.15      # Alert at 15%
ENABLE_PROFIT_ALERTS = True  # Enable profit alerts

# === SIGNAL-REVERSAL EXIT (NEW - 2026-11-19) ===
# A HELD LONG whose analyzer signal flips to SELL is closed: the thesis that
# opened the position is gone, so there is no reason to keep riding it down.
# ABBV sat in SELL territory for a full session with no rule that acted on it
# while it drifted 0.33pp from its -2% HARD_STOP.
#
# The signal/confidence come from the CURRENT cycle's analyze_symbol() result
# (already computed for the symbol in the main loop) - never a second API
# round trip inside check_exit().
#
# REVERSE_SIGNAL is evaluated LAST in check_exit() so it can never pre-empt
# HARD_STOP / PARTIAL_TAKE_50% / TAKE_PROFIT / TRAILING_STOP / RSI_EXIT /
# MACD_EXIT.  Set REVERSE_SIGNAL_EXIT_ENABLED = False to disable the rule
# without touching any code.
REVERSE_SIGNAL_EXIT_ENABLED = True
REVERSE_SIGNAL_MIN_CONFIDENCE = 50   # Only act on a SELL this confident

# === MOMENTUM EXTENSION (NEW) ===
TRAILING_STOP = True        # Enable trailing stop
# TRAILING_START, TRAILING_DISTANCE, and PARTIAL_TAKE are configured above
# in the IMPROVEMENT 1 and IMPROVEMENT 5 sections.
TRAILING_START = 0.03       # Start trailing at 3% profit (overrides IMPROVEMENT 5)
TRAILING_DISTANCE = 0.025   # Keep 2.5% below peak
PARTIAL_TAKE = 0.03         # Take 50% profit at 3% (overrides IMPROVEMENT 1)

# === VOLATILITY & TIME FILTERS (NEW) ===
AVOID_OPEN_30MIN = True     # Avoid first 30 min of market open
AVOID_CLOSE_30MIN = True    # Avoid last 30 min of market close
HIGH_VOLATILITY_CAP = 0.10  # Cap position at 10% in high volatility
LOW_VOLATILITY = 1.2        # Boost position by 20% in low volatility

# RSI Optimized Parameters
RSI_PERIOD = 14             # Standard period
RSI_OVERSOLD = 35          # Adjusted
RSI_OVERBOUGHT = 65        # Adjusted
RSI_MID = 50

# MACD Parameters
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

# Markets - Expanded portfolio
STOCKS = [
    # Tech (40%)
    "AAPL", "NVDA", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "INTC",
    # Consumer (20%)
    "AMZN", "WMT", "COST", "PG", "KO",
    # Healthcare (20%)
    "JNJ", "UNH", "PFE", "ABBV",
    # Finance (20%)
    "JPM", "BAC", "V", "MA"
]
ETFS = [
    # US Indices
    "QQQ", "SPY", "IWM", "VOO", "DIA",
    # Bonds/Commodities
    "GLD", "SLV", "TLT",
    # Sector
    "XLK", "XLE", "XLF", "XLV"
]
# Symbol whitelist - only trade these (sorted by performance)
SYMBOL_WHITELIST = ['SLV', 'AMD', 'NVDA', 'XLE', 'QQQ', 'XLK', 'AAPL', 'BAC', 'ABBV']

# Symbol blacklist - skip these entirely
SYMBOL_BLACKLIST = ['INTC', 'PG', 'GOOGL', 'META', 'WMT', 'MSFT', 'AMZN', 'KO', 'JNJ', 'MA', 'PFE', 'TSLA', 'UNH', 'V']

# === TIER 1.3: Symbol tier system for position sizing ===
# Tier A: high WR (≥77%) — size up 1.3x
# Tier B: positive realized P&L — default 1.0x
# Tier C: anything else — default 1.0x
SYMBOL_TIERS = {
    "A": ["SLV", "BAC", "QQQ", "NVDA", "JPM", "AMD"],
    "B": ["XLK", "XLE", "COST", "AAPL"],
}
TIER_MULTIPLIER = {"A": 1.3, "B": 1.0, "C": 1.0}

def get_symbol_tier(symbol):
    """Return tier letter (A/B/C) for a symbol; 'C' if unlisted."""
    for tier, symbols in SYMBOL_TIERS.items():
        if symbol in symbols:
            return tier
    return "C"

# Combined universe (deduped, then whitelist + blacklist filtered)
_raw_universe = list(dict.fromkeys(STOCKS + ETFS))  # preserve order, dedupe
ALL_SYMBOLS = [s for s in _raw_universe if s not in SYMBOL_BLACKLIST]


_MARKET_CLOCK_CACHE = {"ts": 0.0, "is_open": None, "source": None}


def _us_eastern_now():
    """Return an aware US/Eastern datetime without relying on a local import."""
    now_utc = datetime.now(timezone.utc)
    if ZoneInfo is not None:
        return now_utc.astimezone(ZoneInfo("America/New_York"))
    import pytz
    return now_utc.astimezone(pytz.timezone("US/Eastern"))


def _fallback_market_state(now=None):
    """Weekday-only market state used when Alpaca's clock is unavailable.

    This is deliberately conservative for entries: callers mark the clock as
    a fallback and block new BUY orders.  It still allows protective exits to
    be evaluated on an ordinary weekday.
    """
    now = now or _us_eastern_now()
    weekday = now.weekday()  # Monday=0, Friday=4
    minutes = now.hour * 60 + now.minute
    is_weekday = weekday <= 4
    return {
        "is_open": bool(is_weekday and 9 * 60 + 30 <= minutes <= 16 * 60),
        "weekday": is_weekday,
        "minutes": minutes,
    }


def _alpaca_market_state(max_age=60.0):
    """Return (is_open, source), where source is alpaca or local_fallback."""
    import time as _time
    now = _time.time()
    cached = _MARKET_CLOCK_CACHE
    if cached.get("is_open") is not None and (now - cached.get("ts", 0)) < max_age:
        return bool(cached["is_open"]), cached.get("source") or "unknown"

    result = None
    source = "local_fallback"
    try:
        r = requests.get("https://api.alpaca.markets/v2/clock",
                         headers=HEADERS, timeout=10)
        if r.status_code == 200:
            payload = r.json()
            result = bool(payload.get("is_open"))
            source = "alpaca"
    except Exception:
        result = None

    if result is None:
        fallback = _fallback_market_state()
        result = fallback["is_open"]
        print(f"   ⚠️ Alpaca clock unavailable — local weekday fallback "
              f"says open={result} (new BUY entries remain disabled)")

    cached["ts"] = now
    cached["is_open"] = result
    cached["source"] = source
    return result, source

def _alpaca_market_is_open(max_age=60.0):
    """Authoritative market-open state from Alpaca's clock API.

    Cached briefly because get_current_time_info() is called several times per
    cycle. Falls back to a local weekday+clock-time check if the API is
    unreachable — better than the old clock-time-only check, which ignored
    weekends entirely.
    """
    result, _source = _alpaca_market_state(max_age=max_age)
    return result


def _resolve_session_bounds(now_est):
    """Resolve today's REAL US equity session, in minutes from midnight ET.

    Returns (open_min, close_min, is_closed, source).  Never raises: a
    missing/broken market_calendar module or an unexpected payload falls
    back to the historical hardcoded 09:30-16:00 ET session.
    """
    if _resolve_market_session is None:
        return 9 * 60 + 30, 16 * 60, False, "fallback"
    try:
        session = _resolve_market_session(now_est.date())
        return (int(session.open_min), int(session.close_min),
                bool(session.is_closed), str(session.source))
    except Exception:
        return 9 * 60 + 30, 16 * 60, False, "fallback"


def get_current_time_info():
    """Get current time in US Eastern for market hours"""
    try:
        now_est = _us_eastern_now()
    except Exception:
        return {
            "est_hour": 0,
            "est_minute": 0,
            "is_market_open": False,
            "is_danger_zone": True,
            "is_kill_zone": True,
            "entries_allowed": False,
            "clock_source": "unavailable",
            "session_open": "??:??",
            "session_close": "??:??",
            "session_closed": False,
            "session_source": "unavailable",
            "time_str": "unknown ET",
        }

    hour = now_est.hour
    minute = now_est.minute

    # Market hours come from the EXCHANGE CALENDAR, not from a hardcoded
    # 9:30-16:00 EST.  On a half day (Fri 2026-11-27 closes at 13:00 ET)
    # the hardcoded close put every close window AFTER the market had shut,
    # and on a holiday there is no session at all.  market_calendar.py
    # resolves the real session from Alpaca's calendar API, with a static
    # holiday table as the offline fallback.
    market_open, market_close, session_closed, session_source = \
        _resolve_session_bounds(now_est)
    current_minutes = hour * 60 + minute

    # Market open must come from Alpaca's clock, not from clock-time alone.
    # The old check (9:30 <= hh:mm <= 16:00 ET) had NO weekday or holiday
    # test, so the bot thought the market was open every Saturday and Sunday
    # and submitted orders on closed days (11 each on Oct 25 / Oct 31).
    # Alpaca's /v2/clock is authoritative: weekends AND market holidays.
    is_market_open, clock_source = _alpaca_market_state()

    # A calendar-confirmed CLOSED day (a market holiday, e.g. Thanksgiving
    # 2026-11-26) is authoritative even when the clock API is unreachable:
    # the local weekday fallback would otherwise report "open" on a holiday
    # and the bot would try to trade a market that never opened.
    if session_closed:
        is_market_open = False

    # === IMPROVEMENT 7: Extended danger zone (60 min open, 30 min close) ===
    # Both windows are anchored to the REAL session:
    #   open  window = first OPEN_DANGER_MINUTES of the session
    #   close window = last  CLOSE_DANGER_MINUTES of the session
    # so on a 13:00 ET close (2026-11-27) the close window is 12:30-13:00 ET
    # instead of a hardcoded 15:30-16:00 ET that could never fire.
    # On a CLOSED day there is no session, so there are no windows at all.
    is_danger_zone = False
    is_kill_zone = False
    if not session_closed:
        open_skip = OPEN_DANGER_MINUTES if EXTENDED_DANGER_ZONE else 30
        close_skip = CLOSE_DANGER_MINUTES if EXTENDED_DANGER_ZONE else 30
        if AVOID_OPEN_30MIN and current_minutes < market_open + open_skip:
            is_danger_zone = True
        if AVOID_CLOSE_30MIN and current_minutes >= market_close - close_skip:
            is_danger_zone = True

        # Kill zone = the last KILL_ZONE_MINUTES of the SESSION, clamped to
        # the session length so it can never be empty.  On a normal day that
        # is 14:00-16:00 ET (unchanged); on a 13:00 ET half day it is
        # 11:00-13:00 ET, so the BUY prohibition actually fires.
        session_length = max(market_close - market_open, 0)
        kill_length = min(KILL_ZONE_MINUTES, session_length)
        kill_start = market_close - kill_length
        is_kill_zone = kill_start <= current_minutes <= market_close

    return {
        "est_hour": hour,
        "est_minute": minute,
        "is_market_open": is_market_open,
        "is_danger_zone": is_danger_zone,
        "is_kill_zone": is_kill_zone,  # last KILL_ZONE_MINUTES of the session
        # If the authoritative Alpaca clock is unavailable, protective exits
        # may still be evaluated on a normal weekday, but new entries must be
        # blocked so a holiday/network problem can never trigger a BUY.
        "entries_allowed": bool(is_market_open and clock_source == "alpaca"),
        "clock_source": clock_source,
        "session_open": (_minutes_to_hhmm(market_open)
                         if _minutes_to_hhmm else "??:??"),
        "session_close": (_minutes_to_hhmm(market_close)
                          if _minutes_to_hhmm else "??:??"),
        "session_closed": session_closed,
        "session_source": session_source,
        "time_str": now_est.strftime("%H:%M ET")
    }


def get_volatility_adjustment(symbol):
    """Calculate position size based on volatility"""
    data = get_bars(symbol, timeframe="1Hour", limit=50)
    if not data:
        return 1.0  # Default no adjustment

    close = data['close']
    high = data['high']
    low = data['low']

    # Calculate ATR as % of price
    atr = Indicators.ATR(high, low, close)
    current_price = close[-1]
    atr_pct = (atr / current_price) * 100

    # High volatility = lower position
    if atr_pct > 3.0:
        return HIGH_VOLATILITY_CAP / MAX_POSITION_PCT  # Cap at 10%
    # Low volatility = boost position
    elif atr_pct < 1.0:
        return LOW_VOLATILITY
    else:
        return 1.0


def detect_market_regime():
    """Detect current market regime: BULL, BEAR, or SIDEWAYS"""
    # Use SPY to determine market direction
    spy_data = get_bars("SPY", timeframe="1Day", limit=50)
    if not spy_data:
        return "SIDEWAYS", 1.0  # Default
    
    close = np.array(spy_data['close'])
    
    # Calculate trend using SMA
    sma_20 = np.mean(close[-20:])
    sma_50 = np.mean(close[-50:]) if len(close) >= 50 else sma_20
    current_price = close[-1]
    
    # Calculate volatility
    returns = np.diff(close) / close[:-1]
    volatility = np.std(returns) * 100
    
    # Determine regime
    if sma_20 > sma_50 * 1.02:  # 2% above 50-day MA
        regime = "BULL"
        confidence_boost = 1.2  # More aggressive in bull
    elif sma_20 < sma_50 * 0.98:  # 2% below 50-day MA
        regime = "BEAR"
        confidence_boost = 0.7  # More conservative in bear
    else:
        regime = "SIDEWAYS"
        confidence_boost = 1.0
    
    return regime, confidence_boost


def check_correlation_limit(new_symbol, current_positions):
    """Check if adding new position would exceed correlation limit"""
    if not current_positions:
        return True  # No positions yet
    
    # Define sector correlations (simplified)
    sectors = {
        "AAPL": "tech", "NVDA": "tech", "MSFT": "tech", "GOOGL": "tech", "AMZN": "consumer_tech",
        "META": "tech", "TSLA": "tech", "AMD": "tech", "INTC": "tech",
        "JPM": "finance", "BAC": "finance", "V": "finance", "MA": "finance",
        "JNJ": "healthcare", "UNH": "healthcare", "PFE": "healthcare", "ABBV": "healthcare",
        "WMT": "consumer", "COST": "consumer", "PG": "consumer", "KO": "consumer",
        "QQQ": "index", "SPY": "index", "IWM": "index", "VOO": "index", "DIA": "index",
        "XLK": "sector", "XLE": "sector", "XLF": "sector", "XLV": "sector"
    }
    
    new_sector = sectors.get(new_symbol, "other")
    sector_count = 0
    
    for sym in current_positions:
        if sectors.get(sym, "other") == new_sector:
            sector_count += 1
    
    # Max 2 positions per sector
    return sector_count < 2


# === EVOLUTION: Self-improvement loading ===
EVOLUTION_DIR = "/Users/amandaai/.openclaw/workspace/trading_bot"

def _load_evolution_file(name):
    """Load an evolution JSON file (symbol_confidence, position_sizing, etc)."""
    path = Path(EVOLUTION_DIR) / name
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return None

def get_symbol_confidence_threshold(symbol):
    """Get evolution-tuned confidence threshold for a symbol.
    Returns None if no tuning exists (use default).
    """
    data = _load_evolution_file("symbol_confidence.json")
    if not data:
        return None
    entry = data.get(symbol)
    if entry and isinstance(entry, dict):
        return entry.get("threshold")
    return None

def get_symbol_position_multiplier(symbol):
    """Get evolution-tuned position size multiplier for a symbol.
    Returns 1.0 if no tuning exists.

    Blacklist always wins: a blacklisted symbol gets 0.0 regardless of what
    the evolution table says. Otherwise the two tables can disagree and a
    blacklisted name can still be sized (the Nov-2026 table had 13 symbols
    at 0.0 — including QQQ, the best symbol in the book — purely because
    the evolution sample was poisoned by $0 cleanup rows).
    """
    if symbol in SYMBOL_BLACKLIST:
        return 0.0
    try:
        if symbol in get_auto_blacklist():
            return 0.0
    except Exception:
        pass
    data = _load_evolution_file("symbol_position.json")
    if not data:
        return 1.0
    entry = data.get(symbol)
    if entry and isinstance(entry, dict):
        return entry.get("multiplier", 1.0)
    return 1.0

def is_hour_blocked(est_hour):
    """Check if a given hour is blocked by evolution learning."""
    data = _load_evolution_file("time_blocklist.json")
    if not data:
        return False
    blocked = data.get("blocked_hours", [])
    return est_hour in blocked

def is_feature_disabled(reason):
    """Check if a 'reason' (feature tag) has been disabled by evolution."""
    data = _load_evolution_file("disabled_features.json")
    if not data:
        return False
    disabled = data.get("disabled", [])
    return reason in disabled


_DISABLED_FEATURES_CACHE = {"ts": 0.0, "features": set()}


def disabled_features(max_age=60.0):
    """Return the currently disabled evolution feature names (cached briefly)."""
    now = time.time()
    cached = _DISABLED_FEATURES_CACHE
    if now - cached.get("ts", 0) < max_age:
        return set(cached.get("features", set()))
    data = _load_evolution_file("disabled_features.json") or {}
    values = data.get("disabled", data.get("disabled_features", []))
    features = {str(value) for value in values if value}
    cached["ts"] = now
    cached["features"] = features
    return features


def resolve_optimal_confidence(regime_boost=1.0):
    """Resolve the adaptive BUY threshold without ever raising.

    The old fallback referenced ``s`` before the signal loop assigned it.
    A failure in the learning module therefore crashed the entire trading
    cycle, including protective exits.  This pure wrapper fails closed to a
    conservative threshold instead.
    """
    try:
        value = get_optimal_confidence()
        value = int(value * regime_boost)
    except Exception as exc:
        print(f"   ⚠️ Adaptive confidence unavailable ({exc}); "
              f"using safe threshold {MIN_CONFIDENCE_BUY}")
        return MIN_CONFIDENCE_BUY
    return max(25, min(value, 50))


def fetch_account_state():
    """Fetch account state safely.

    Returns (account, portfolio, error).  On failure ``account`` is empty and
    ``portfolio`` is zero.  The caller must not invent equity or buying power.
    """
    try:
        response = requests.get(f"{BASE_URL}/v2/account",
                                headers=HEADERS, timeout=15)
        if response.status_code != 200:
            return {}, 0.0, f"account HTTP {response.status_code}"
        account = response.json()
        if not isinstance(account, dict):
            return {}, 0.0, "account response was not an object"
        portfolio = float(account.get("portfolio_value", 0) or 0)
        if portfolio <= 0:
            return {}, 0.0, "account returned non-positive portfolio_value"
        return account, portfolio, None
    except Exception as exc:
        return {}, 0.0, str(exc)


def execute_mean_reversion_entries(mr_signals, positions, account, portfolio,
                                   time_info, auto_blacklist, trades):
    """Evaluate mean-reversion entries once per cycle with normal risk gates."""
    if not mr_signals:
        return
    if not account:
        print("   → MR entries skipped: account state unavailable")
        return
    if not time_info.get("entries_allowed", True):
        print("   → MR entries skipped: authoritative market clock unavailable")
        return

    for symbol, _mr_conf in mr_signals.items():
        if symbol in positions:
            continue
        if len(positions) >= MAX_POSITIONS:
            print(f"   → {symbol} MR: max positions reached")
            break
        if time_info.get("is_danger_zone", False):
            print(f"   → {symbol} MR: danger zone")
            continue
        if time_info.get("is_kill_zone", False):
            print(f"   → {symbol} MR: kill zone")
            continue
        # === EVENT GUARD: CPI/PPI/FOMC + earnings ===
        _guard = time_info.get('event_guard') or {}
        if _guard.get('block_entries'):
            print(f"   → {symbol} MR: blocked by event guard ({_guard.get('reason')})")
            continue
        if symbol and str(symbol).upper() in (_guard.get('block_symbols') or set()):
            print(f"   → {symbol} MR: earnings today — blocked")
            continue
        if symbol in auto_blacklist:
            print(f"   → {symbol} MR: auto-blacklisted")
            continue
        if symbol in SYMBOL_BLACKLIST:
            print(f"   → {symbol} MR: blacklisted")
            continue
        if SYMBOL_WHITELIST and symbol not in SYMBOL_WHITELIST:
            print(f"   → {symbol} MR: not in whitelist")
            continue
        can_buy, cooldown_msg = check_sector_cooldown(symbol)
        if not can_buy:
            print(f"   → {symbol} MR: {cooldown_msg}")
            continue
        if not check_correlation_limit(symbol, positions):
            print(f"   → {symbol} MR: correlation limit")
            continue

        data = get_bars(symbol, timeframe="5Min", limit=10)
        if not data:
            continue

        # === STALE-BAR GUARD (2026-11-28) ===
        # This window is the ENTRY FILL PRICE — the price the quantity is
        # computed from and the price the order is priced against.  It must
        # be the newest 5-minute bars (it used to be the FIRST 10 bars of the
        # session, i.e. a 15-hour-old price) and it must not be stale.
        _stale, _age = bars_are_stale(data, data.get("timeframe", "5Min"))
        if _stale:
            _age_txt = f" ({_age/60:.0f} min old)" if _age is not None else ""
            print(f"   → {symbol} MR: skipped - stale fill-price window{_age_txt}")
            continue

        price = data["close"][-1]
        available_bp = float(account.get("buying_power", portfolio * 0.5))
        qty = int((available_bp * 0.03) / price)
        if qty <= 0:
            print(f"   → {symbol} MR: computed quantity is zero")
            continue

        print(f"   📉 MR Buying {symbol}: {qty} shares")
        if place_order(symbol, qty, "buy"):
            trades.append(symbol)
            positions[symbol] = {
                "qty": qty,
                "avg_price": price,
                "peak_price": price,
                "is_mr": True,
            }
            print(f"   ✅ Bought {symbol} (Mean Reversion)")
            announce_trade(
                f"🟢 *Entry - {symbol}* (mean reversion)\n"
                f"{qty} sh @ ${price:.2f}\n"
                f"Why: mean-reversion signal (RSI/Stoch)"
            )


def check_mean_reversion_signal(symbol):
    """Check for mean reversion opportunity (for ETFs)"""
    if not MEAN_REVERSION_ENABLED or symbol not in ETF_LIST:
        return None, 0
    
    data = get_bars(symbol, timeframe="1Hour", limit=100)
    if not data:
        return None, 0

    # === STALE-BAR GUARD (2026-11-28) ===
    # A mean-reversion signal computed on a frozen hourly series is not a
    # signal.  The series is now anchored (the newest 100 hourly bars), but
    # it can still go stale if the feed dies — then no signal is produced.
    _stale, _age = bars_are_stale(data, data.get("timeframe", "1Hour"))
    if _stale:
        _age_txt = f" ({_age/60:.0f} min old)" if _age is not None else ""
        print(f"   📉 {symbol}: MR signal skipped - stale 1-hour series{_age_txt}")
        return None, 0

    close = np.array(data['close'])
    high = np.array(data['high'])
    low = np.array(data['low'])
    volume = np.array(data['volume'])
    
    current_price = close[-1]
    
    # Calculate indicators
    rsi = Indicators.RSI(close, RSI_PERIOD)
    vwap = Indicators.VWAP(high, low, close, volume)
    
    # Mean reversion conditions
    # vwap is a scalar (last value), so use it directly
    price_vs_vwap = (current_price - vwap) / vwap if vwap != 0 else 0
    
    # Buy signal: price below VWAP + RSI oversold
    # rsi is a scalar (float), so use it directly
    if rsi < MR_RSI_OVERSOLD and price_vs_vwap < -MR_PRICE_VWAP_DISCOUNT:
        confidence = 40 + (MR_RSI_OVERSOLD - rsi)  # More oversold = higher confidence
        return "BUY", min(confidence, 60)
    
    return None, 0


# ============================================================================
# BAR WINDOW ANCHORING + STALE-BAR GUARD (2026-11-28)
# ============================================================================
#
# DEFECT (proven against the Alpaca API on 2026-11-28): get_bars() asked
#   GET /v2/stocks/{symbol}/bars?timeframe=5Min&limit=100
# with NO start/end.  Alpaca applies `limit` from the START of the range, so
# once a session held more than 100 five-minute bars the response was capped
# at the FIRST 100 bars of the day and the newest bars were never returned:
# SPY's price froze on the 12:15 bar from ~12:20 ET to the close (709.33 vs a
# 716.70 close = 1.0% wrong), and every indicator derived from that series
# froze with it (RSI/Stoch identical for 7 consecutive cycles).  Both ENTRIES
# and EXITS consume that price, so a protective stop could not trigger on a
# position that had already moved through it.
#
# The same defect starved the other timeframes: the unanchored range is the
# CURRENT trading day, so the 1-hour series never held 30 bars (mean
# reversion was dead) and the daily series never held 30 bars (the market
# regime was permanently SIDEWAYS).
#
# THE FIX
#   1. Every bar request is anchored in time — an explicit start/end window
#      that ends just before "now" — and the NEWEST `limit` bars are taken
#      from that window locally.  `limit` is never relied on alone again.
#   2. A series whose newest bar is older than the stale threshold is marked
#      stale.  Stale data may never open a NEW position.  It may never block
#      a protective exit either: a held position must always be able to
#      leave, and the price-based exits fall back to the broker's live
#      position quote when the series is stale.
#
# The free SIP plan refuses any `end` timestamp younger than 15 minutes
# ("subscription does not permit querying recent SIP data"), so the window
# ends at now - 15 min and the feed is 15 minutes delayed.  The newest bar is
# therefore normally 15-20 minutes old, which is why the stale threshold
# carries the same allowance: a bare "2 bar intervals" rule would fire on
# EVERY cycle of a delayed feed and silently disable the bot.

# Bar length per timeframe (seconds).
BAR_SECONDS = {"1Min": 60, "5Min": 300, "15Min": 900, "1Hour": 3600, "1Day": 86400}

# Calendar window that comfortably holds the newest `limit` bars of each
# timeframe, plus the API `limit` that can never truncate the newest bar out
# of that window.  The API truncates from the START of the range, so the API
# limit must be at least the number of bars the window can hold; the newest
# `limit` bars are then taken from the response locally.
BAR_WINDOW = {
    "1Min":   (259200, 10000),    # 3 days
    "5Min":   (172800, 1000),     # 2 days
    "15Min":  (259200, 1000),     # 3 days
    "1Hour":  (691200, 500),      # 8 days
    "1Day":   (7776000, 200),     # 90 days
}
BAR_WINDOW_DEFAULT = (172800, 1000)

# How far before "now" an anchored window may end.  15 min is the free SIP
# plan's data delay; a refusal is retried with a wider margin.
BAR_FETCH_END_MARGIN_SECONDS = 900

# Stale threshold: the newest bar must be younger than
#   STALE_BAR_INTERVALS * bar_length + STALE_BAR_DELAY_ALLOWANCE_SECONDS
# The allowance covers the delayed feed (15-20 min).  The daily series gets
# a weekend/holiday tolerance instead.
STALE_BAR_INTERVALS = 2.0
STALE_BAR_DELAY_ALLOWANCE_SECONDS = 1200
STALE_BAR_DAILY_ALLOWANCE_SECONDS = 259200


def _env_number(name, default, cast=float):
    """Read a numeric override from the environment, failing closed to `default`.

    The overrides are read at CALL time (not at import time) so the pure-code
    test loader can still evaluate this module's constants.
    """
    try:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            return default
        return cast(raw)
    except Exception:
        return default


def _fetch_margins():
    """The `end` margins to try, widest last (the plan refuses a recent one)."""
    try:
        base = int(_env_number("BAR_FETCH_END_MARGIN_SECONDS",
                               BAR_FETCH_END_MARGIN_SECONDS))
    except Exception:
        base = BAR_FETCH_END_MARGIN_SECONDS
    return tuple(sorted({base, 900, 1800, 3600}))


def bar_window(timeframe):
    """(window_seconds, api_limit) for an anchored request of ``timeframe``."""
    return BAR_WINDOW.get(timeframe, BAR_WINDOW_DEFAULT)


def stale_threshold_seconds(timeframe):
    """Maximum age (seconds) of the newest bar before the series is stale."""
    intervals = _env_number("STALE_BAR_INTERVALS", STALE_BAR_INTERVALS)
    allowance = _env_number("STALE_BAR_DELAY_ALLOWANCE_SECONDS",
                             STALE_BAR_DELAY_ALLOWANCE_SECONDS)
    if timeframe == "1Day":
        return int(intervals * BAR_SECONDS["1Day"]) + STALE_BAR_DAILY_ALLOWANCE_SECONDS
    return int(intervals * BAR_SECONDS.get(timeframe, 300)) + int(allowance)


def bars_age_seconds(data):
    """Age in seconds of the newest bar of a get_bars() result (None if unknown)."""
    ts = (data or {}).get("last_bar_ts")
    if ts is None:
        return None
    try:
        return max(0.0, time.time() - float(ts))
    except (TypeError, ValueError):
        return None


def bars_are_stale(data, timeframe=None):
    """(stale, age_seconds) for a get_bars() result.

    A series with no timestamp cannot be trusted: it is treated as stale.
    """
    age = bars_age_seconds(data)
    if age is None:
        return True, None
    tf = timeframe or (data or {}).get("timeframe") or "5Min"
    return age > stale_threshold_seconds(tf), age


def stale_entry_block(analysis):
    """(blocked, reason) for the stale-bar ENTRY guard.

    A stale series may never open a NEW position.  It must never block a
    protective exit, so this guard is only ever consulted on the entry path.
    """
    if not analysis or not analysis.get("stale"):
        return False, None
    age = analysis.get("stale_age_seconds")
    age_txt = f"{age/60:.0f} min" if age is not None else "?"
    return True, (f"stale market data (newest bar "
                  f"{analysis.get('last_bar_utc', '?')}, {age_txt} old)")


def _iso_utc(dt):
    """ISO-8601 UTC timestamp string for the Alpaca bars API."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_bars_once(symbol, timeframe, window_seconds, api_limit, margin):
    """One anchored GET. Returns (bars, http_status)."""
    end = datetime.now(timezone.utc) - timedelta(seconds=margin)
    start = end - timedelta(seconds=window_seconds)
    url = f"{DATA_URL}/v2/stocks/{symbol}/bars"
    params = {
        "timeframe": timeframe,
        "start": _iso_utc(start),
        "end": _iso_utc(end),
        "limit": api_limit,
    }
    r = requests.get(url, headers=HEADERS, params=params, timeout=15)
    if r.status_code != 200:
        return [], r.status_code
    payload = r.json()
    # Alpaca returns {"bars": null} for symbols with no recent data (e.g. delisted,
    # halted, or no trades today). Guard against len(None) crash.
    bars = payload.get("bars") if isinstance(payload, dict) else None
    return list(bars or []), r.status_code


def _fetch_bars_anchored(symbol, timeframe, window_seconds, api_limit):
    """Anchored GET, retrying a "recent SIP data" refusal with a wider margin."""
    last_status = None
    for margin in _fetch_margins():
        try:
            bars, status = _fetch_bars_once(symbol, timeframe, window_seconds,
                                            api_limit, margin)
        except Exception as e:
            print(f"   ⚠️ get_bars({symbol}) error: {e}")
            return [], None
        if status == 200:
            return bars, status
        last_status = status
        if status != 403:
            break
    return [], last_status


def get_bars(symbol, timeframe="5Min", limit=100):
    """Get stock bars — ANCHORED in time, with data quality validation.

    2026-11-28: the request used to be ``?timeframe=5Min&limit=100`` with no
    start/end.  Alpaca applies ``limit`` from the START of the range, so the
    response held the OLDEST bars of the range and never the newest: from
    ~12:20 ET every session the bot decided on a FROZEN price (SPY 709.33
    against a 716.70 close).  The request is now anchored — the window ends
    just before "now" (the free SIP plan refuses an ``end`` younger than 15
    min) — and the newest ``limit`` bars are taken from that window locally.

    Returns None when there is no usable series.  Otherwise the dict also
    carries ``timestamps``, ``last_bar_ts`` (epoch seconds of the NEWEST bar)
    and ``timeframe``, so a caller can tell a fresh series from a stale one.
    """
    window_seconds, api_limit = bar_window(timeframe)
    window_scale = 1.0
    bars = []
    status = None
    for _attempt in range(3):
        bars, status = _fetch_bars_anchored(symbol, timeframe,
                                             window_seconds * window_scale,
                                             api_limit)
        if status != 200:
            if status:
                print(f"   ⚠️ get_bars({symbol}) HTTP {status}")
            return None
        if len(bars) < api_limit:
            break
        # The window held more bars than the API limit: Alpaca truncates from
        # the START of the range, so the newest bars were cut off.  Narrow the
        # window and try again rather than hand back a frozen series.
        window_scale *= 0.5
    else:
        print(f"   ⚠️ get_bars({symbol}) window still truncated - "
              f"the newest bars may be missing")

    if not bars:
        return None

    close, high, low, volume, stamps, epochs = [], [], [], [], [], []
    # The NEWEST `limit` bars — this is the slice the API's own `limit` used
    # to get wrong.
    wanted = bars[-limit:] if (limit and limit > 0) else bars
    for b in wanted:
        c, h, l, v = b.get("c"), b.get("h"), b.get("l"), b.get("v")
        if c is None or h is None or l is None or v is None:
            continue
        if c <= 0 or h <= 0 or l <= 0 or v < 0:
            continue
        close.append(float(c))
        high.append(float(h))
        low.append(float(l))
        volume.append(float(v))
        stamp = b.get("t")
        epoch = None
        if stamp:
            try:
                epoch = datetime.fromisoformat(
                    str(stamp).replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                epoch = None
        stamps.append(stamp)
        epochs.append(epoch)
    # The minimum usable series is 30 bars for the indicator maths — unless
    # the caller explicitly asked for fewer (the mean-reversion fill price
    # asks for 10), in which case the caller's own limit is the floor.
    min_bars = min(30, limit) if (limit and limit > 0) else 30
    if len(close) < min_bars:
        return None
    return {
        'close': close,
        'high': high,
        'low': low,
        'volume': volume,
        'timestamps': stamps,
        'last_bar_ts': epochs[-1] if epochs else None,
        'last_bar_utc': stamps[-1] if stamps else None,
        'timeframe': timeframe,
        'bars_returned': len(close),
    }


def get_positions():
    """Get current positions"""
    url = f"{BASE_URL}/v2/positions"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        if r.status_code == 200:
            data = r.json()
            if not isinstance(data, list):
                return {}
            positions = {}
            for p in data:
                if not isinstance(p, dict):
                    continue
                symbol = p.get("symbol")
                if not symbol:
                    continue
                try:
                    positions[symbol] = {
                        "qty": int(p.get("qty", 0)),
                        "avg_price": float(p.get("avg_entry_price", 0)),
                        "current_price": float(p.get("current_price", 0)),
                        # Preserve side so P&L math can be direction-aware
                        "side": str(p.get("side", "long")).lower(),
                    }
                except (ValueError, TypeError):
                    continue
            return positions
    except Exception as e:
        print(f"Position error: {e}")
    return {}


class Indicators:
    """Optimized Technical Indicators"""

    @staticmethod
    def RSI(prices, period=10):
        if len(prices) < period:
            return 50.0
        # Tier 1.1: Validate inputs — drop NaN, reject flat lines
        prices = np.asarray(prices, dtype=float)
        prices = prices[~np.isnan(prices)]
        if len(prices) < period:
            return 50.0
        if np.std(prices) == 0:
            return 50.0
        deltas = np.diff(prices)
        gains = np.where(deltas > 0, deltas, 0)
        losses = np.where(deltas < 0, -deltas, 0)
        avg_gain = np.mean(gains[-period:])
        avg_loss = np.mean(losses[-period:])
        if avg_loss == 0:
            return 100
        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))

    @staticmethod
    def EMA(prices, period):
        if len(prices) < period:
            return prices[-1]
        df = pd.Series(prices)
        return df.ewm(span=period, adjust=False).mean().iloc[-1]

    @staticmethod
    def MACD(prices, fast=12, slow=26, signal=9):
        if len(prices) < slow:
            return {"macd": 0, "signal": 0, "histogram": 0, "crossover": None}

        ema_fast = Indicators.EMA(prices, fast)
        ema_slow = Indicators.EMA(prices, slow)
        macd = ema_fast - ema_slow

        # Signal line
        macd_vals = [macd] * signal
        sig = Indicators.EMA(macd_vals, signal)

        # Previous values for crossover detection
        prev_macd = macd
        prev_sig = sig

        histogram = macd - sig

        # Detect crossover
        crossover = None
        if prev_macd <= prev_sig and macd > sig:
            crossover = "BULLISH"
        elif prev_macd >= prev_sig and macd < sig:
            crossover = "BEARISH"

        return {"macd": macd, "signal": sig, "histogram": histogram, "crossover": crossover}

    @staticmethod
    def ATR(high, low, close, period=14):
        """Average True Range - volatility measure"""
        if len(high) < period + 1:
            return 0

        tr = []
        for i in range(1, len(close)):
            h_l = high[i] - low[i]
            h_c = abs(high[i] - close[i-1])
            l_c = abs(low[i] - close[i-1])
            tr.append(max(h_l, h_c, l_c))

        return np.mean(tr[-period:])

    @staticmethod
    def StochasticRSI(prices, rsi_period=10, stoch_period=14):
        """Stochastic RSI - more sensitive"""
        rsi = Indicators.RSI(prices, rsi_period)

        if len(prices) < stoch_period:
            return 50, "NEUTRAL"

        # Get RSI values over stoch_period
        rsi_values = []
        for i in range(len(prices) - stoch_period + 1):
            subset = prices[i:i+stoch_period]
            rsi_values.append(Indicators.RSI(subset, rsi_period))

        if len(rsi_values) < 2:
            return 50, "NEUTRAL"

        stoch_rsi = 100 * (rsi - min(rsi_values)) / (max(rsi_values) - min(rsi_values) + 0.001)

        zone = "NEUTRAL"
        if stoch_rsi < 20:
            zone = "OVERSOLD"
        elif stoch_rsi > 80:
            zone = "OVERBOUGHT"

        return stoch_rsi, zone

    @staticmethod
    def VWAP(high, low, close, volume):
        """Volume Weighted Average Price - good for intraday"""
        if len(high) < 1:
            return close[-1]

        typical_price = [(h + l + c) / 3 for h, l, c in zip(high, low, close)]
        vwap = np.cumsum([tp * v for tp, v in zip(typical_price, volume)]) / np.cumsum(volume)
        return vwap[-1] if len(vwap) > 0 else typical_price[-1]

    @staticmethod
    def BollingerBands(prices, period=20, std_dev=2):
        """Bollinger Bands - volatility bands"""
        if len(prices) < period:
            return prices[-1], prices[-1], prices[-1]

        sma = np.mean(prices[-period:])
        std = np.std(prices[-period:])

        upper = sma + (std_dev * std)
        lower = sma - (std_dev * std)

        return upper, sma, lower

    @staticmethod
    def VolumeConfirmation(volume, period=20):
        """Check if volume is above average, using COMPLETED bars only.

        Fix (2026-11-02): Alpaca's last 5-min bar is still forming, so its
        volume is a fraction of a real bar and always fails a ratio>=1.0
        gate — which silently killed every single signal (analyze_symbol
        returned None for all 33 symbols, 0 scan lines per cycle).

        Compare the last COMPLETED bar (volume[-2]) against the average of
        the 20 completed bars before it.
        """
        if len(volume) < period + 2:
            return 1.0

        completed = volume[-(period + 2):-2]   # 20 completed bars
        current_volume = volume[-2]              # last completed bar

        avg_volume = np.mean(completed)
        if avg_volume <= 0:
            return 1.0
        return current_volume / avg_volume


def get_auto_blacklist():
    """Compute the dynamic blacklist from the BROKER's book.

    2026-11-23 (BLACKLIST_KELLY_HANDOFF.md): this used to read
    `learned_stats.json` -- a running tally of the RAW journal (79
    trades, -$6,563 of P&L, a `null` win rate) -- plus the RAW journal's
    own P&L for the loss-outlier rule. The stale book blacklisted the
    account's single biggest winner (SLV: 25 broker trades, +$44,921)
    while letting through names the broker says are losers.

    The broker now owns every number in this function:
      * the STANDARD rule (win rate < 50% AND P&L < -$100, n >= 3) uses
        the broker's per-symbol total / wins / P&L;
      * the LOSS-OUTLIER rule (a single loss > 3x the symbol's average
        win = dangerous tail risk) uses the broker's avg win vs max
        loss, not the raw journal's.
    The journal still owns `signal` / `confidence` / `reasons`; this
    function never touches them.

    Degrades safely: when the broker view is unavailable the blacklist
    is EMPTY. An empty blacklist blocks nothing -- a missing artifact
    must never silently block a trade, and must never take the bot down.

    Returns a set of symbols to skip.
    """
    if not AUTO_BLACKLIST_ENABLED:
        return set()

    blacklist = set()
    source = "unavailable"
    try:
        stats = broker_symbol_stats()
    except Exception:
        stats = {}

    if stats:
        source = "broker"
        for symbol, data in stats.items():
            if not isinstance(data, dict):
                continue
            total = data.get("n", 0)
            if total < AUTO_BLACKLIST_MIN_TRADES:
                continue
            win_rate = data.get("win_rate") or 0.0
            pnl = data.get("pnl") or 0.0

            # Standard rule: WR <50% AND P&L < -$100
            standard_blacklist = (win_rate < AUTO_BLACKLIST_MAX_WIN_RATE
                                  and pnl < AUTO_BLACKLIST_MAX_PNL)

            # Loss-outlier rule (Tier 1.2 enhancement): if any single loss > 3x avg win,
            # the symbol has dangerous tail risk even with high WR. Blacklist regardless of WR.
            # Catches PFE-type patterns (80% WR but one $437 loss wipes all $28 wins).
            # Now measured on the BROKER's P&L (avg win vs max loss per symbol),
            # not on the raw journal's.
            avg_win = data.get("avg_win") or 0.0
            max_loss = data.get("max_loss") or 0.0
            outlier_blacklist = bool(avg_win > 0 and max_loss > 3 * avg_win)

            if standard_blacklist or outlier_blacklist:
                blacklist.add(symbol)

    # Persist for inspection
    try:
        with open(AUTO_BLACKLIST_FILE, "w") as f:
            json.dump({"blacklist": sorted(list(blacklist)),
                       "generated": datetime.now().isoformat(),
                       "source": source},
                      f, indent=2)
    except Exception:
        pass

    return blacklist


def _volume_gate(symbol):
    """Return (ratio, recent_ratio, info) for the volume gate.

    Wrapper around volume_gate.evaluate(). It never raises: a volume gate
    that cannot measure the market must degrade to a NEUTRAL 1.0 (never 0) —
    it must never block an entry on a measurement failure and must never take
    the trading loop down.
    """
    empty = {"baseline": "unavailable", "sessions": 0, "today_volume": 0.0,
             "baseline_volume": 0.0, "cutoff_et": "??:??",
             "reason": "volume gate unavailable"}
    if _evaluate_volume is None:
        return 1.0, 1.0, empty
    try:
        ratio, recent, info = _evaluate_volume(symbol)
        return ratio, recent, info
    except Exception as e:
        print(f"   ⚠️ volume gate error for {symbol}: {e}")
        info = dict(empty)
        info["baseline"] = "error"
        return 1.0, 1.0, info


def analyze_symbol(symbol):
    """Advanced analysis with optimized strategy"""
    data = get_bars(symbol)
    if not data or len(data['close']) < 30:
        return None

    close = data['close']
    high = data['high']
    low = data['low']
    volume = data['volume']

    # Calculate all indicators
    rsi = Indicators.RSI(close[-20:], RSI_PERIOD)
    rsi_stoch, stoch_zone = Indicators.StochasticRSI(close[-20:])
    macd = Indicators.MACD(close, MACD_FAST, MACD_SLOW, MACD_SIGNAL)
    ema20 = Indicators.EMA(close, 20)
    ema50 = Indicators.EMA(close, 50)
    atr = Indicators.ATR(high, low, close)
    vwap = Indicators.VWAP(high, low, close, volume)
    bb_upper, bb_middle, bb_lower = Indicators.BollingerBands(close)

    # Volume baseline (2026-11-17) — compare like with like.
    # The legacy ratio compared ONE completed 5-min bar against the mean of
    # the previous 20 bars (a mixed window), so the gate rejected almost
    # everything later in the session by construction. The ratio is now the
    # session-cumulative volume up to this clock against the SAME clock-time
    # cumulative volume of the last N sessions (median baseline).
    # The fallback is always a NEUTRAL 1.0 — never 0 — and the baseline that
    # was actually used travels with the result so the log can show it.
    volume_ratio, volume_ratio_recent, volume_baseline = _volume_gate(symbol)

    current_price = close[-1]

    # === STALE-BAR GUARD (2026-11-28) ===
    # The newest bar is too old to act on (the series is frozen or the feed
    # is dead).  The analysis is STILL returned: a held position must keep
    # its exit path, and the entry decision is gated on this flag instead.
    # The price-based exits fall back to the broker's live position quote
    # when the series is stale, so a protective stop can never be blocked by
    # a frozen price.
    stale, stale_age = bars_are_stale(data, data.get("timeframe", "5Min"))

    # ATR-based stop loss (adaptive)
    atr_pct = (atr / current_price) * 100

    # === IMPROVEMENT 6: Skip high-volatility entries ===
    # ATR > 4% = too noisy for reliable management
    if atr_pct > MAX_ENTRY_ATR_PCT:
        return None

    # === IMPROVEMENT 3: Required volume confirmation ===
    # No entries on low-volume days (price action unreliable).
    #
    # 2026-11-10: this used to `return None` here, which silently killed the
    # whole scan. The ratio compares ONE completed 5-min bar against a 20-bar
    # mean, so it flips on noise: the same code analysed 8 symbols in one
    # cycle, 3 in the next, and 0 in the one after that, and the log showed a
    # blank "No signals" - indistinguishable from "the market had no signal".
    # The gate's intent is to filter ENTRIES, not analysis, so it now travels
    # with the result as "volume_ok" and is enforced at the entry decision.
    #
    # 2026-11-17: the ratio itself was rebuilt on a same-time-of-day baseline
    # (see volume_gate.py). The enforcement point did not move.
    volume_ok = (not REQUIRE_VOLUME_CONFIRMATION) or volume_ratio >= MIN_VOLUME_RATIO

    # Trend
    trend = "SIDEWAYS"
    if current_price > ema20 > ema50:
        trend = "BULL"
    elif current_price < ema20 < ema50:
        trend = "BEAR"
    elif current_price > ema20:
        trend = "UP"
    elif current_price < ema20:
        trend = "DOWN"

    # === IMPROVEMENT 4: Trend strength filter ===
    # Require meaningful distance from EMA20, not just "above"
    if REQUIRE_TREND_STRENGTH:
        ema_distance_pct = abs((current_price - ema20) / ema20 * 100)
        if ema_distance_pct < MIN_TREND_MARGIN_PCT:
            # Price too close to EMA = weak trend, skip
            if trend in ["UP", "DOWN"]:
                trend = "SIDEWAYS"

    # === SIGNAL GENERATION ===
    buy_score = 0
    sell_score = 0
    reasons = []

    # === TREND FILTER: Only buy in uptrend or sideways ===
    if trend in ["BULL", "UP"]:
        reasons.append(f"Trend: {trend}")
    elif trend in ["BEAR", "DOWN"]:
        # In downtrend, only sell signals
        sell_score += 20
        reasons.append(f"Trend filter: {trend}")

    # RSI - primary signal
    if rsi < RSI_OVERSOLD:
        buy_score += 30
        reasons.append(f"RSI oversold")
    elif rsi < 40:
        buy_score += 15
        reasons.append(f"RSI low")

    if rsi > RSI_OVERBOUGHT:
        sell_score += 30
        reasons.append(f"RSI overbought")
    elif rsi > 60:
        sell_score += 15

    # MACD - momentum confirmation
    if macd["crossover"] == "BULLISH":
        buy_score += 25
        reasons.append("MACD cross")
    elif macd["crossover"] == "BEARISH":
        sell_score += 25
        reasons.append("MACD cross")
    elif macd["histogram"] > 0:
        buy_score += 10
    elif macd["histogram"] < 0:
        sell_score += 10

    # Stochastic RSI
    if stoch_zone == "OVERSOLD":
        buy_score += 15
    elif stoch_zone == "OVERBOUGHT":
        sell_score += 15

    # Trend boost — SIDEWAYS gets baseline (was: 0 points)
    if trend in ["BULL", "UP"]:
        buy_score += 10
    elif trend == "SIDEWAYS":
        buy_score += 5  # Phase 1 fix: support for range-bound entries
        reasons.append("Trend: SIDEWAYS (mean-reversion baseline)")
    elif trend in ["BEAR", "DOWN"]:
        sell_score += 10

    # RSI crossing 50
    if rsi > 50 and close[-1] > ema20:
        buy_score += 10
    elif rsi < 50 and close[-1] < ema20:
        sell_score += 10

    # Volume confirmation — count regardless of trend (price action, not trend).
    # "High volume" now means the LAST 30 COMPLETED MINUTES are running hot
    # against the same 30 minutes on the last N sessions. The old metric (one
    # bar vs a 20-bar mean) fired on noise; the session-cumulative ratio that
    # the entry gate uses measures the whole session, not the current tape.
    if volume_ratio_recent > 1.5:
        if current_price > ema20:
            buy_score += 10
        elif current_price < ema20:
            sell_score += 10
        reasons.append(f"High volume: {volume_ratio_recent:.1f}x")

    # VWAP confirmation — count regardless of trend (price action)
    if current_price > vwap:
        buy_score += 10
        reasons.append("Above VWAP")
    elif current_price < vwap:
        sell_score += 10
        reasons.append("Below VWAP")

    # Bollinger Bands - mean reversion
    if current_price < bb_lower:
        buy_score += 15
        reasons.append("At lower BB")
    elif current_price > bb_upper:
        sell_score += 15
        reasons.append("At upper BB")

    # Final signal - require trend alignment
    signal = "HOLD"
    confidence = 0

    # === EVOLUTION: Apply per-symbol confidence threshold ===
    symbol_threshold = get_symbol_confidence_threshold(symbol)
    if symbol_threshold is None:
        symbol_threshold = 35  # default

    # For BUY: require uptrend or sideways
    if buy_score >= symbol_threshold and trend in ["BULL", "UP", "SIDEWAYS"]:
        signal = "BUY"
        confidence = buy_score
    # For SELL: require downtrend or sideways
    elif sell_score >= 35:
        signal = "SELL"
        confidence = sell_score

    return {
        "symbol": symbol,
        "price": current_price,
        "rsi": rsi,
        "stoch_rsi": rsi_stoch,
        "macd": macd,
        "trend": trend,
        "atr": atr,
        "atr_pct": atr_pct,
        "vwap": vwap,
        "volume_ratio": volume_ratio,
        "volume_ratio_recent": volume_ratio_recent,
        "volume_baseline": volume_baseline,
        "volume_ok": volume_ok,
        "signal": signal,
        "confidence": confidence,
        "reasons": reasons,
        "buy_score": buy_score,
        "sell_score": sell_score,
        # Stale-bar guard (2026-11-28): a stale series may not open a new
        # position.  It never blocks a protective exit.
        "stale": bool(stale),
        "stale_age_seconds": stale_age,
        "last_bar_ts": data.get("last_bar_ts"),
        "last_bar_utc": data.get("last_bar_utc"),
    }


# === Per-position state persistence (Fix 8 — 2026-10-23) ===
# positions = get_positions() rebuilds the dict from the API every cycle, so
# in-memory flags (partial_taken, peak_price) were lost between cycles.
# That let a partial-take fire repeatedly (liquidating the position in
# ~10 cycles instead of taking half then trailing the rest).
POSITION_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "position_state.json")

def load_position_state(positions):
    """Merge persisted per-position flags into this cycle's positions dict."""
    try:
        with open(POSITION_STATE_FILE) as f:
            saved = json.load(f)
    except Exception:
        saved = {}
    if isinstance(saved, dict):
        for sym, pos in positions.items():
            st = saved.get(sym)
            if isinstance(st, dict):
                for k in ("partial_taken", "peak_price"):
                    if k in st and st[k] is not None:
                        pos[k] = st[k]
    return positions

def save_position_state(positions):
    """Persist the per-position flags we need to survive a cycle boundary."""
    try:
        out = {}
        for sym, pos in positions.items():
            if not isinstance(pos, dict):
                continue
            st = {}
            if pos.get("partial_taken"):
                st["partial_taken"] = True
            if pos.get("peak_price") is not None:
                st["peak_price"] = pos["peak_price"]
            if st:
                out[sym] = st
        with open(POSITION_STATE_FILE, "w") as f:
            json.dump(out, f, indent=2)
    except Exception as e:
        print(f"   ⚠️ position state save failed: {e}")

# The per-cycle journal the bot appends to.  It is a module constant so a
# test can point it at a temp file instead of rewriting the LIVE artifact.
V7_JOURNAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v7_journal.json")

# === Pending exit orders — late-fill reconcile (2026-11-19) ===
# An exit order can be left ALIVE at the exchange. place_order() polls
# GET /v2/orders/{id} and, when the status is a working one
# (new / accepted / pending_new / partially_filled), deliberately leaves the
# order live instead of cancelling it (cancelling a protective exit
# guarantees it never executes — 2026-11-02, 2026-11-12).
#
# The bug: a left-live order makes place_order() return False, so the caller
# never runs the exit bookkeeping (journal row + Telegram announcement +
# position cleanup). The order may still fill a minute later, and then the
# exit happens at Alpaca with NO journal row and NO announcement.
#
# 2026-11-19 live example: the AAPL REVERSE_SIGNAL sell (5 sh, Alpaca order
# 77f266bd-1ad7-4188-ae5e-f2db118ec487) sat "new" at the end of its cycle
# and filled at 352.858 about a minute later. The trade vanished.
#
# Fix: persist the live order here and reconcile it on the next cycle
# (BEFORE any new exit is evaluated) so the bookkeeping is completed exactly
# once, whenever the fill actually happens.
TRADE_JOURNAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trade_journal.json")
PENDING_EXIT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pending_exit_orders.json")

# Statuses that mean "still alive at the exchange".
PENDING_WORKING_STATUSES = {"new", "accepted", "pending_new", "partially_filled",
                             "pending_replace", "calculated"}
# Statuses that mean "dead — it will never fill".
PENDING_DEAD_STATUSES = {"canceled", "expired", "rejected", "pending_cancel",
                         "pending_expire"}
# Done records are kept this long purely so a repeated reconcile stays
# idempotent; after that they are pruned.
PENDING_DONE_RETENTION_DAYS = 7


def load_pending_exits():
    """Load the pending exit order table (order_id -> record)."""
    try:
        with open(PENDING_EXIT_FILE) as f:
            data = json.load(f)
    except Exception:
        return {}
    if isinstance(data, dict):
        orders = data.get("orders")
        if isinstance(orders, dict):
            return orders
        if data and all(isinstance(v, dict) for v in data.values()):
            return data
    return {}


def save_pending_exits(orders):
    """Persist the pending exit order table (atomic replace)."""
    try:
        tmp = PENDING_EXIT_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(orders, f, indent=2)
        os.replace(tmp, PENDING_EXIT_FILE)
    except Exception as e:
        print(f"   ⚠️ pending exit state save failed: {e}")


def pending_exit_symbols(orders=None):
    """Symbols that already have a live (unresolved) exit order.

    A symbol with a live exit order must NOT get a second exit order in the
    same cycle — reduce_only stops the position flipping, but two live
    orders would still over-close once both fill.
    """
    orders = load_pending_exits() if orders is None else orders
    out = set()
    for rec in orders.values():
        if not isinstance(rec, dict):
            continue
        if rec.get("status", "pending") != "pending":
            continue
        sym = rec.get("symbol")
        if sym:
            out.add(sym)
    return out


def record_pending_exit(order_id, symbol, side, requested_qty, exit_reason,
                        exit_detail="", entry_price=0.0, confidence=0,
                        is_short=False, is_partial=False, filled_qty=0.0,
                        filled_avg_price=None):
    """Persist one live exit order so a later cycle can reconcile its fill."""
    if not order_id:
        return False
    orders = load_pending_exits()
    orders[order_id] = {
        "order_id": order_id,
        "symbol": symbol,
        "side": side,
        "requested_qty": int(requested_qty or 0),
        "filled_qty": float(filled_qty or 0),
        "filled_avg_price": filled_avg_price,
        "exit_reason": exit_reason,
        "exit_detail": exit_detail,
        "entry_price": float(entry_price or 0),
        "confidence": confidence,
        "is_short": bool(is_short),
        "is_partial": bool(is_partial),
        "status": "pending",
        "created_at": datetime.now().isoformat(),
    }
    save_pending_exits(orders)
    return True


def get_order_by_id(order_id):
    """GET /v2/orders/{id} -> order dict, or None when it cannot be read."""
    try:
        r = requests.get(f"{BASE_URL}/v2/orders/{order_id}", headers=HEADERS, timeout=10)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _journal_rows():
    """Read trade_journal.json as a list of rows (never raises)."""
    try:
        with open(TRADE_JOURNAL_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_journal_rows(rows):
    """Write trade_journal.json atomically (never raises)."""
    try:
        tmp = TRADE_JOURNAL_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f, indent=2)
        os.replace(tmp, TRADE_JOURNAL_FILE)
    except Exception as e:
        print(f"   ⚠️ journal write failed: {e}")


def journal_has_order(order_id):
    """True when a journal row already exists for this order id.

    This is the idempotency guard: reconciling the same order twice must
    never write a second journal row.
    """
    return journal_order_row(order_id) is not None


def journal_order_row(order_id):
    """The journal row for this order id, or None when there is none."""
    for row in _journal_rows():
        if isinstance(row, dict) and row.get("order_id") == order_id:
            return row
    return None


def mark_journal_announced(order_id):
    """Stamp the journal row as announced.

    The announcement idempotency lives in the JOURNAL, not only in the
    pending file: a stale copy of pending_exit_orders.json must never
    produce a second announcement for an order that was already announced.
    """
    rows = _journal_rows()
    changed = False
    for row in rows:
        if isinstance(row, dict) and row.get("order_id") == order_id:
            row["announced"] = True
            changed = True
    if changed:
        _write_journal_rows(rows)
    return changed


def resolve_buy_fill_price(signal_price, fill_info):
    """Resolve the price a BUY journal row must carry.

    Returns (price, filled_avg_price, fill_price).

    The journal is the source of truth for open-position cost/P&L
    (bot_status_digest.py, reconcile_fills.py), so `price` must be the
    REAL fill price Alpaca charged — not the signal price the decision was
    made on. 2026-11-20: the ABBV entry was journalled at the signal price
    288.405 while Alpaca actually filled 2 sh @ 288.14, so every journal
    derived P&L drifted (0.09% on a 2-share lot).

    When no fill information is available (the order response carried no
    filled_avg_price) the SIGNAL price is used as the fallback, so the row
    is never written with a null/0 price.
    """
    fill = None
    if isinstance(fill_info, dict):
        for key in ("filled_avg_price", "fill_price"):
            raw = fill_info.get(key)
            try:
                val = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                val = None
            if val is not None and val > 0:
                fill = val
                break
    if fill is None:
        try:
            sig = float(signal_price) if signal_price is not None else None
        except (TypeError, ValueError):
            sig = None
        return sig, None, None
    return fill, fill, fill


def build_buy_journal_row(symbol, qty, signal_price, signal, confidence, reasons,
                           fill_info=None, order_id=None, timestamp=None,
                           announced=True, stop=None, is_short=False):
    """Build the trade_journal.json BUY row for a filled entry.

    Mirrors the SELL row shape (filled_avg_price / fill_price / announced)
    and keeps the original decision price in `signal_price` so nothing is
    lost when the fill price differs.

    2026-11-22: the row now also carries the two risk facts a journal needs
    to be a usable risk record and not just a trade log:

      * ``entry_price`` — the REAL fill price (what Alpaca charged). Same
        number as ``price``, but named explicitly so every consumer reads
        it the same way and nobody has to guess whether ``price`` is the
        decision price or the fill.
      * ``stop`` — the stop the bot is ACTUALLY carrying on this position.
        The exit path (check_exit) enforces a hard stop at
        ``-STOP_LOSS_PCT`` from the position's average price, so the live
        stop is ``fill * (1 - STOP_LOSS_PCT)`` for a long
        (``* (1 + STOP_LOSS_PCT)`` for a short). A caller may pass an
        explicit ``stop`` to override.

    Neither field changes order or execution behaviour — they only make the
    journal row describe the position the bot actually holds.
    """
    price, filled_avg_price, fill_price = resolve_buy_fill_price(signal_price, fill_info)
    entry_price = price
    if stop is None:
        try:
            base = float(price)
        except (TypeError, ValueError):
            base = None
        if base:
            stop = base * ((1 + STOP_LOSS_PCT) if is_short else (1 - STOP_LOSS_PCT))
        else:
            stop = None
    row = {
        "timestamp": timestamp or datetime.now().isoformat(),
        "type": "BUY",
        "symbol": symbol,
        "qty": qty,
        "price": price,
        "entry_price": entry_price,
        "stop": stop,
        "signal_price": signal_price,
        "filled_avg_price": filled_avg_price,
        "fill_price": fill_price,
        "announced": bool(announced),
        "signal": signal,
        "confidence": confidence,
        "reasons": list(reasons or []),
        "pnl": 0,
        "closed": False,
    }
    if order_id:
        row["order_id"] = order_id
    return row


def record_buy_journal_row(symbol, qty, signal_price, signal, confidence, reasons,
                           fill_info=None, order_id=None, announced=True,
                           stop=None, is_short=False):
    """Append the BUY journal row for a filled entry and return the row.

    `price` is the ACTUAL fill price (see resolve_buy_fill_price); the
    signal price is kept in `signal_price`. Falls back to the signal price
    when the fill price is unknown, so the row is never null/0.

    `entry_price` (the real fill) and `stop` (the live stop) are recorded
    too — see build_buy_journal_row.
    """
    row = build_buy_journal_row(symbol, qty, signal_price, signal, confidence,
                                reasons, fill_info=fill_info, order_id=order_id,
                                announced=announced, stop=stop, is_short=is_short)
    before = len(_journal_rows())
    try:
        record_trade("BUY", symbol, qty, row["price"], signal, confidence,
                     list(reasons or []))
    except Exception as e:
        print(f"   ⚠️ Learning record failed: {e}")
        return None
    rows = _journal_rows()
    if len(rows) > before:
        # record_trade() appended the row; enrich it with the fill fields.
        new = rows[before]
        new["price"] = row["price"]
        new["entry_price"] = row["entry_price"]
        new["stop"] = row["stop"]
        new["signal_price"] = row["signal_price"]
        new["filled_avg_price"] = row["filled_avg_price"]
        new["fill_price"] = row["fill_price"]
        new["announced"] = row["announced"]
        if order_id:
            new["order_id"] = order_id
        _write_journal_rows(rows)
        return new
    return None


def exit_row_confidence(exit_reason, analysis=None, position=None):
    """The confidence a SELL journal row must carry.

    A journal row's `confidence` is the confidence of the SIGNAL that
    produced the row.  For an exit that signal is the exit signal:

      * REVERSE_SIGNAL is caused by the cycle's analysis, so the analysis
        confidence IS the exit confidence - the bot logs the very same
        number ("EXIT: REVERSE_SIGNAL SELL signal @ 65% confidence").  The
        old code read `confidence` off the POSITION dict, which never has
        that key, so every exit row recorded a hard-coded 50 while the log
        said 65 (2026-11-23 ABBV).
      * Rule-driven exits (HARD_STOP, TAKE_PROFIT, PARTIAL_TAKE, ...) are
        not caused by a signal, so they keep the position's stored
        confidence (50 when there is none).
    """
    if analysis and str(exit_reason or "").upper() == "REVERSE_SIGNAL":
        try:
            conf = float(analysis.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0
        if conf > 0:
            return int(conf)
    try:
        conf = (position or {}).get("confidence")
        if conf is not None:
            return int(conf)
    except (TypeError, ValueError):
        pass
    return 50


def resolve_sell_fill_price(signal_price, fill_info):
    """Resolve the price a SELL journal row must carry.

    Returns (price, filled_avg_price, fill_price).

    The journal is the source of truth for realised P&L
    (journal_matcher.reconciled_view, bot_status_digest.derive_open_positions),
    so a SELL row's `price` must be the REAL fill price Alpaca charged -
    not the quote the exit decision was made on.  2026-11-23: the ABBV exit
    was journalled at the quote 288.0818 while Alpaca actually filled 2 sh
    @ 288.02, so the row's P&L was -0.1164 instead of the true -0.24.

    `fill_info` carries the broker's fill facts (LAST_ORDER_INFO or an
    order dict): "filled_avg_price" (single order) or
    "filled_avg_price_total" (the weighted average of a chunked exit),
    with "fill_price" accepted as an alias.

    When there is NO order object at all (no fill facts), the decision
    quote is used as an EXPLICIT fallback: `price` = the quote while
    `filled_avg_price` / `fill_price` stay None, and the row is marked
    `fill_source="quote_fallback"` so a reader can never mistake the
    quote for a fill.
    """
    fill = None
    if isinstance(fill_info, dict):
        for key in ("filled_avg_price_total", "filled_avg_price", "fill_price"):
            raw = fill_info.get(key)
            try:
                val = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                val = None
            if val is not None and val > 0:
                fill = val
                break
    if fill is None:
        try:
            sig = float(signal_price) if signal_price is not None else None
        except (TypeError, ValueError):
            sig = None
        return sig, None, None
    return fill, fill, fill


def exit_realised_pnl(fill_price, entry_price, qty, is_short=False):
    """Realised P&L of an exit, computed from the broker's FILL price.

    2026-11-23: the exit P&L was computed from the decision QUOTE, so the
    journal row carried -0.1164 for a trade that really lost -0.24
    ((288.02 - 288.14) * 2).  The fill price is the only price the broker
    actually charged.
    """
    try:
        px = float(fill_price)
        entry = float(entry_price)
        q = float(qty)
    except (TypeError, ValueError):
        return 0
    if is_short:
        return (entry - px) * q
    return (px - entry) * q


def build_sell_journal_row(symbol, qty, signal_price, signal, confidence, reasons,
                           fill_info=None, order_id=None, exit_reason=None,
                           pnl=None, timestamp=None, announced=True,
                           analysis_price=None, late_fill=False, closed=False):
    """Build the trade_journal.json SELL row for a filled exit.

    Mirrors build_buy_journal_row():

      * `price` / `filled_avg_price` / `fill_price` are the broker's FILL
        price (see resolve_sell_fill_price);
      * `signal_price` keeps the quote the exit was priced/decided against
        (the code path's ref_price) so nothing is lost;
      * `analysis_price` keeps the analysis close the exit SIGNAL was
        computed from (the price printed on the ticker line).  The two
        quotes are different numbers and must never be confused - on
        2026-11-23 ABBV they were 287.43 (analysis) and 288.0818 (quote)
        against a 288.02 fill;
      * `order_id`, `exit_reason`, `announced` and `fill_source` describe
        the exit the way the older SELL rows do.

    `closed` stays False on purpose: learning.record_trade() marks the
    ENTRY row closed when a SELL closes it, and
    journal_matcher.reconciled_view() forces every exit leg closed=True in
    the reconciled view.  Setting it here would double-count the trade in
    the raw-journal readers (metrics.normalize_trades, evolution's journal
    fallback), which treat every closed row as a trade.
    """
    price, filled_avg_price, fill_price = resolve_sell_fill_price(signal_price, fill_info)
    row = {
        "timestamp": timestamp or datetime.now().isoformat(),
        "type": "SELL",
        "symbol": symbol,
        "qty": qty,
        "price": price,
        "signal_price": signal_price,
        "filled_avg_price": filled_avg_price,
        "fill_price": fill_price,
        "fill_source": "broker_fill" if filled_avg_price is not None else "quote_fallback",
        "announced": bool(announced),
        "signal": signal,
        "confidence": confidence,
        "reasons": list(reasons or []),
        "pnl": pnl,
        "closed": bool(closed),
    }
    if analysis_price is not None:
        row["analysis_price"] = analysis_price
    if order_id:
        row["order_id"] = order_id
    if exit_reason:
        row["exit_reason"] = exit_reason
    if late_fill:
        row["late_fill"] = True
    return row


def record_sell_journal_row(symbol, qty, signal_price, signal, confidence, reasons,
                            fill_info=None, order_id=None, exit_reason=None,
                            pnl=None, announced=True, analysis_price=None,
                            late_fill=False, closed=False, timestamp=None):
    """Append the SELL journal row for a filled exit and return the row.

    `price` is the ACTUAL fill price (see resolve_sell_fill_price); the
    decision quote is kept in `signal_price`.  Mirrors
    record_buy_journal_row().
    """
    row = build_sell_journal_row(
        symbol, qty, signal_price, signal, confidence, reasons,
        fill_info=fill_info, order_id=order_id, exit_reason=exit_reason,
        pnl=pnl, timestamp=timestamp, announced=announced,
        analysis_price=analysis_price, late_fill=late_fill, closed=closed,
    )
    before = len(_journal_rows())
    try:
        record_trade("SELL", symbol, qty, row["price"], signal, confidence,
                     list(reasons or []), row["pnl"])
    except Exception as e:
        print(f"   ⚠️ Learning record failed: {e}")
        return None
    rows = _journal_rows()
    if len(rows) > before:
        # record_trade() appended the row; enrich it with the fill fields.
        new = rows[before]
        new["price"] = row["price"]
        new["signal_price"] = row["signal_price"]
        new["filled_avg_price"] = row["filled_avg_price"]
        new["fill_price"] = row["fill_price"]
        new["fill_source"] = row["fill_source"]
        new["announced"] = row["announced"]
        new["pnl"] = row["pnl"]
        if "analysis_price" in row:
            new["analysis_price"] = row["analysis_price"]
        if order_id:
            new["order_id"] = order_id
        if exit_reason:
            new["exit_reason"] = exit_reason
        if late_fill:
            new["late_fill"] = True
        _write_journal_rows(rows)
        return new
    return None


def reconcile_pending_exits(positions=None):
    """Reconcile exit orders that an earlier cycle left live.

    Called at the START of every trading cycle, before any new exit is
    evaluated, so a late fill is never missed:

      * filled (or partially filled, filled_qty > 0)
          -> complete the bookkeeping the exit cycle skipped: write the
             trade_journal.json SELL row, send the Telegram announcement,
             update the position state, print "Reconciled late fill".
      * canceled / expired / rejected
          -> log it, drop the pending entry, NO announcement.
      * still working
          -> keep it pending. No announcement, no journal row, no spam.

    Idempotent: the journal row is guarded on order_id and the announcement
    is guarded on the per-record "announced_at" stamp, so reconciling the
    same order twice writes exactly one row and sends exactly one message.
    """
    orders = load_pending_exits()
    result = {"filled": [], "still_working": [], "dead": [], "symbols": set()}
    if not orders:
        return result

    live = [oid for oid, rec in orders.items()
            if isinstance(rec, dict) and rec.get("status", "pending") == "pending"]
    if not live:
        return result

    print(f"\n🔎 Reconciling {len(live)} pending exit order(s)...")

    for order_id in list(live):
        rec = orders.get(order_id)
        if not isinstance(rec, dict):
            orders.pop(order_id, None)
            continue

        symbol = rec.get("symbol")
        order = get_order_by_id(order_id)
        if not order:
            print(f"   ⏳ Pending exit {symbol} {order_id[:8]}: status unavailable - keeping pending")
            result["still_working"].append(order_id)
            continue

        status = str(order.get("status", "") or "").lower()
        try:
            filled_qty = float(order.get("filled_qty", 0) or 0)
        except (TypeError, ValueError):
            filled_qty = 0.0
        avg_price = order.get("filled_avg_price")
        try:
            avg_price = float(avg_price) if avg_price is not None else None
        except (TypeError, ValueError):
            avg_price = None

        # --- dead order: it will never fill -> drop it, say nothing ---
        if filled_qty <= 0 and status in PENDING_DEAD_STATUSES:
            print(f"   ❌ Pending exit {symbol} {order_id[:8]} dead (status={status}) - dropped, no fill")
            rec["status"] = "dead"
            rec["final_status"] = status
            rec["resolved_at"] = datetime.now().isoformat()
            orders[order_id] = rec
            result["dead"].append(order_id)
            continue

        # --- still working: keep pending, no announce, no journal ---
        if filled_qty <= 0:
            print(f"   ⏳ Pending exit {symbol} {order_id[:8]} still working "
                  f"(status={status}) - keeping pending, no announce")
            result["still_working"].append(order_id)
            continue

        # === LATE FILL -> complete the skipped exit bookkeeping ===
        reason = rec.get("exit_reason") or "LATE_FILL"
        entry_price = float(rec.get("entry_price") or 0)
        is_short = bool(rec.get("is_short"))
        qty = int(filled_qty)
        price = avg_price if avg_price is not None else entry_price
        pnl = ((entry_price - price) * qty) if is_short else ((price - entry_price) * qty)

        print(f"   ✅ Reconciled late fill: {symbol} {qty} sh @ {price} ({reason})")

        # --- trade_journal.json SELL row (idempotent on order_id) ---
        if not journal_has_order(order_id):
            before = len(_journal_rows())
            try:
                record_trade("SELL", symbol, qty, price, reason,
                             rec.get("confidence") or 0, [reason], pnl)
            except Exception as e:
                print(f"   ⚠️ Learning record failed: {e}")
            rows = _journal_rows()
            if len(rows) > before:
                rows[before]["order_id"] = order_id
                rows[before]["filled_avg_price"] = avg_price
                rows[before]["exit_reason"] = reason
                rows[before]["late_fill"] = True
                _write_journal_rows(rows)
            rec["journaled_at"] = datetime.now().isoformat()
        else:
            print(f"   📚 Journal row already exists for {order_id[:8]} - not writing again")

        # --- Telegram announcement (exactly once) ---
        # The guard is the journal row itself (durable) plus the pending
        # record stamp, so neither a repeated reconcile nor a stale copy of
        # the pending file can announce the same exit twice.
        _row = journal_order_row(order_id)
        _already_announced = bool(rec.get("announced_at")) or bool(
            _row and _row.get("announced"))
        if _already_announced:
            print(f"   📣 Telegram announce already sent for {order_id[:8]} - not repeating")
        else:
            _ok = announce_trade(
                f"🔴 *Exit - {symbol}*\n"
                f"{reason} · {qty} sh @ ${price:.2f}\n"
                f"P&L: ${pnl:+.2f}"
            )
            if _ok is False:
                print(f"   ⚠️ Telegram announce failed - will retry next cycle")
            else:
                rec["announced_at"] = datetime.now().isoformat()
                mark_journal_announced(order_id)

        # --- position / peak state ---
        if positions is not None and symbol in positions:
            if rec.get("is_partial"):
                pos = positions[symbol]
                cur = pos.get("qty", 0) or 0
                pos["qty"] = (cur + qty) if is_short else (cur - qty)
                pos["partial_taken"] = True
                print(f"   ✅ Sold {qty} shares of {symbol}, keeping {pos['qty']}")
            else:
                positions.pop(symbol, None)
                print(f"   ✅ Position {symbol} closed by late fill")

        # --- stop-out cooldown parity with the normal exit path ---
        if "HARD_STOP" in str(reason) or "STOP_LOSS" in str(reason):
            try:
                set_sector_cooldown(symbol)
                print(f"   ⚠️ Sector cooldown set for {symbol} (24h)")
            except Exception as e:
                print(f"   ⚠️ Sector cooldown failed: {e}")

        rec["status"] = "done"
        rec["filled_qty"] = qty
        rec["filled_avg_price"] = avg_price
        rec["final_status"] = status
        rec["resolved_at"] = datetime.now().isoformat()
        orders[order_id] = rec
        result["filled"].append(order_id)
        result["symbols"].add(symbol)

    # Prune resolved records older than the retention window.
    try:
        cutoff = datetime.now() - timedelta(days=PENDING_DONE_RETENTION_DAYS)
        for oid in list(orders.keys()):
            rec = orders.get(oid)
            if not isinstance(rec, dict) or rec.get("status") == "pending":
                continue
            stamp = rec.get("resolved_at") or rec.get("created_at")
            try:
                if stamp and datetime.fromisoformat(stamp) < cutoff:
                    orders.pop(oid, None)
            except Exception:
                continue
    except Exception:
        pass

    save_pending_exits(orders)
    return result


def check_exit(symbol, position, analysis=None):
    """Smart exit with ATR-based stops + trailing stop + profit alerts

    ``analysis`` is the CURRENT cycle's analyze_symbol() result for this
    symbol (passed in from the main loop so the signal-reversal exit costs
    no extra API call).  When it is None the REVERSE_SIGNAL rule is skipped.
    """
    data = get_bars(symbol)
    close = None
    if data:
        # === STALE-BAR GUARD (2026-11-28) ===
        # A stale series must never price a protective exit: the whole point
        # of the fix is that a frozen price can no longer stand between a
        # position and its stop.  The broker's position price (a live quote)
        # is used instead, and the indicator exits are skipped because they
        # need a fresh series.  The exit itself is NEVER blocked.
        _stale, _age = bars_are_stale(data, data.get("timeframe", "5Min"))
        if _stale:
            current_price = position.get("current_price")
            if not current_price:
                # Last resort: the stale close.  Still better than no exit.
                current_price = data['close'][-1]
            print(f"   ⚠️ {symbol}: bar series is stale"
                  f"{f' ({_age/60:.0f} min old)' if _age is not None else ''}"
                  f" - exit priced from the broker quote"
                  f"{'' if position.get('current_price') else ' (broker quote missing)'}")
        else:
            close = data['close']
            current_price = close[-1]
    else:
        # Bars unavailable (transient API failure, thin volume, or a closed
        # session). Previously this returned (None, None) and the position's
        # stop was silently skipped — the same class of bug as the
        # analyze_symbol gate. The positions endpoint already carries a
        # current_price for held positions, so use it: price-based exits
        # (partial take / hard stop / take profit / profit alert / trailing)
        # still work. Indicator-based exits (RSI/MACD) need a close series
        # and are skipped when there is none.
        current_price = position.get("current_price")
        if not current_price:
            return None, None
    entry_price = position["avg_price"]

    # Direction-aware P&L: a SHORT gains when price falls.
    # Previously long-formula only, which inverted every short position's P&L.
    _qty = position.get("qty", 0) or 0
    _side = str(position.get("side", "long")).lower()
    is_short = (_side == "short") or (_qty < 0)
    if is_short:
        pl_pct = (entry_price - current_price) / entry_price * 100
    else:
        pl_pct = (current_price - entry_price) / entry_price * 100

    # === PARTIAL TAKE PROFIT at 5% ===
    # First: Sell 50% to lock in partial profit
    if PARTIAL_TAKE > 0 and pl_pct >= PARTIAL_TAKE * 100:
        if position.get("partial_taken", False) == False:
            position["partial_taken"] = True
            return "PARTIAL_TAKE_50%", f"+{pl_pct:.1f}% - Selling 50%"

    # Tier 1.2: RE-ENABLED hard stop at -2% (was disabled 2026-04-29 because
    # 0% WR on its own, but unlimited losses are worse than tight stops.
    # RSI_EXIT can fire deep in the red — we need a hard ceiling to cap damage.)
    if pl_pct <= -(STOP_LOSS_PCT * 100):
        _stop_detail = (f"{pl_pct:.1f}% (hard cut @ -{STOP_LOSS_PCT*100:.0f}%)"
                        if is_short else
                        f"-{abs(pl_pct):.1f}% (hard cut @ -{STOP_LOSS_PCT*100:.0f}%)")
        return "HARD_STOP", _stop_detail

    # === TAKE PROFIT at 8% (remaining 50%) ===
    # After partial take at 5%, sell remaining at 8%
    if pl_pct >= TAKE_PROFIT_PCT * 100:
        return "TAKE_PROFIT", f"+{pl_pct:.1f}% - Selling remaining"

    # === PROFIT ALERTS (8%, 10%, 15%) ===
    # Only alert if we still have position after partial take
    if ENABLE_PROFIT_ALERTS and position.get("partial_taken", False):
        if pl_pct >= PROFIT_ALERT_3 * 100 and not position.get("alert_15", False):
            position["alert_15"] = True
            return "PROFIT_ALERT_15", f"+{pl_pct:.1f}%"
        elif pl_pct >= PROFIT_ALERT_2 * 100 and not position.get("alert_10", False):
            position["alert_10"] = True
            return "PROFIT_ALERT_10", f"+{pl_pct:.1f}%"
        elif pl_pct >= PROFIT_ALERT_1 * 100 and not position.get("alert_8", False):
            position["alert_8"] = True
            return "PROFIT_ALERT_8", f"+{pl_pct:.1f}%"

    # === TRAILING STOP after 8% ===
    if TRAILING_STOP and pl_pct >= TRAILING_START * 100:
        if is_short:
            # For a short the best price is the LOWEST seen; trail up from there.
            peak_price = position.get("peak_price", entry_price)
            if current_price < peak_price:
                position["peak_price"] = current_price
                peak_price = current_price
            trail_price = peak_price * (1 + TRAILING_DISTANCE)
            if current_price >= trail_price:
                return "TRAILING_STOP", f"+{pl_pct:.1f}%"
        else:
            peak_price = position.get("peak_price", entry_price)
            if current_price > peak_price:
                position["peak_price"] = current_price
                peak_price = current_price
            trail_price = peak_price * (1 - TRAILING_DISTANCE)
            if current_price <= trail_price:
                return "TRAILING_STOP", f"+{pl_pct:.1f}%"

    # === RSI EXIT === (needs a close series — skipped when bars unavailable)
    if close:
        rsi = Indicators.RSI(close[-20:])
        if rsi > 85:  # Changed from 75 to 85 (less aggressive exit)
            return "RSI_EXIT", f"RSI={rsi:.0f}"

        # === MACD EXIT ===
        macd = Indicators.MACD(close)
        if macd["crossover"] == "BEARISH":
            return "MACD_EXIT", "Bearish cross"

    # === SIGNAL-REVERSAL EXIT (lowest priority) ===
    # Deliberately LAST: a hard stop / take profit / trailing stop / RSI or
    # MACD exit always wins, so this can never pre-empt a protective exit.
    # Only HELD LONGS are affected - a short that stays in SELL territory is
    # working as intended and must not be closed by this rule.
    if REVERSE_SIGNAL_EXIT_ENABLED and not is_short and analysis:
        try:
            _rev_signal = str(analysis.get("signal", "") or "").strip().upper()
            _rev_conf = float(analysis.get("confidence", 0) or 0)
        except (TypeError, ValueError):
            _rev_signal, _rev_conf = "", 0.0
        if _rev_signal == "SELL" and _rev_conf >= REVERSE_SIGNAL_MIN_CONFIDENCE:
            return "REVERSE_SIGNAL", f"SELL signal @ {_rev_conf:.0f}% confidence"

    return None, None


# Details of the most recent order attempt.
#
# place_order() keeps its boolean return value (True = the order filled) but
# records what actually happened here, so the caller can tell "filled" apart
# from "left live at the exchange" and persist a pending-exit record for the
# latter (see reconcile_pending_exits).
#
#   outcome: "filled" | "working" | "dead" | "error"
LAST_ORDER_INFO = {}

# The protective stop that was taken off the book for a symbol, so that a
# failed or partial exit can put the protection back at the SAME stop price
# (symbol -> {symbol, order_id, stop_price, qty}).  Written by
# cancel_protective_stops_before_exit(); read by the re-arm path.
_CANCELLED_PROTECTIVE_STOPS = {}


# Aggregated fill facts of the most recent chunked EXIT order.
#
# place_order() keeps LAST_ORDER_INFO for the LAST chunk it placed, but an
# exit can be split over several chunks (buying-power limited) and every
# chunk can fill at its own price.  The journal row must describe the WHOLE
# exit, so the chunk fills are aggregated here:
#   filled_qty      - shares the broker actually filled
#   filled_avg_price- the volume-weighted average fill price
#   order_id        - the first chunk's order id (the exit's anchor)
#   order_ids       - every chunk's order id
LAST_EXIT_FILL_INFO = {}


def place_order_chunked(symbol, qty, side, price, reduce_only=False, max_attempts=8,
                        exit_reason=None, exit_detail="", entry_price=0.0,
                        confidence=0, is_short=False, is_partial=False):
    """Place an exit order in chunks sized to available buying power.

    Fix (2026-11-02): covering the SLV short needed $278,922 but buying
    power was only $224,403 — a single order is rejected with 403
    "insufficient buying_power" no matter how the fill is verified. Split
    the close into affordable chunks and keep going until covered.

    Fix (2026-11-19): a chunk whose order is left LIVE at the exchange is
    NOT a failure. The old code printed "Chunk of N failed — 0/N covered"
    and the caller then skipped the whole exit bookkeeping, so an order that
    filled a minute later produced no journal row and no announcement. Now
    the chunk is recorded as a pending exit and the misleading message is
    replaced by a distinct "still working" line.
    """
    remaining = int(qty)
    if remaining <= 0:
        return False

    covered = 0
    # Aggregate the broker's fill facts across the chunks of THIS exit.
    # The journal row must carry the weighted-average fill price of the
    # whole exit, not just the last chunk's.
    _fill_qty = 0.0
    _fill_notional = 0.0
    _order_ids = []
    LAST_EXIT_FILL_INFO.clear()
    for _ in range(max_attempts):
        if remaining <= 0:
            break

        chunk = remaining
        try:
            r = requests.get(f"{BASE_URL}/v2/account", headers=HEADERS, timeout=10)
            if r.status_code == 200:
                bp = float(r.json().get("buying_power", 0))
                if bp > 0 and price > 0:
                    affordable = int((bp * 0.95) / price)
                    if affordable < 1:
                        print(f"   ⚠️ Insufficient buying power (${bp:,.2f}) for even 1 {symbol} — skipping")
                        break
                    chunk = min(remaining, affordable)
        except Exception:
            pass

        if chunk < remaining:
            print(f"   ℹ️ Splitting close: {remaining} → {chunk} sh (buying-power limited)")

        # Only the LAST chunk re-arms the protective stop after a successful
        # exit: an intermediate chunk must not, because a resting stop
        # reserves the shares the next chunk still has to sell.
        is_last_chunk = chunk >= remaining

        if place_order(symbol, chunk, side, reduce_only=reduce_only,
                       rearm_on_fill=is_last_chunk):
            covered += chunk
            remaining -= chunk
            # place_order() records what the broker filled for THIS chunk.
            _ci = LAST_ORDER_INFO or {}
            try:
                _cq = float(_ci.get("filled_qty") or 0)
            except (TypeError, ValueError):
                _cq = 0.0
            try:
                _cp = float(_ci.get("filled_avg_price") or 0)
            except (TypeError, ValueError):
                _cp = 0.0
            if _cq > 0 and _cp > 0:
                _fill_qty += _cq
                _fill_notional += _cq * _cp
            if _ci.get("order_id"):
                _order_ids.append(_ci["order_id"])
            time.sleep(0.5)
        else:
            _info = LAST_ORDER_INFO or {}
            if _info.get("outcome") == "working" and _info.get("order_id"):
                # The order is ALIVE at the exchange - this is NOT a failure.
                print(f"   ℹ️ Order still working (status={_info.get('status')}) - "
                      f"left live, will reconcile next cycle (not a failure)")
                if exit_reason:
                    record_pending_exit(
                        _info["order_id"], symbol, side,
                        _info.get("requested_qty", chunk), exit_reason,
                        exit_detail, entry_price, confidence, is_short, is_partial,
                        filled_qty=_info.get("filled_qty", 0.0),
                        filled_avg_price=_info.get("filled_avg_price"),
                    )
                    print(f"   📌 Pending exit recorded: {symbol} "
                          f"{str(_info['order_id'])[:8]} ({exit_reason}) — "
                          f"will reconcile next cycle")
            else:
                print(f"   ⚠️ Chunk of {chunk} failed — {covered}/{qty} covered")
            break

    if covered:
        print(f"   ✅ Covered {covered}/{qty} shares")

    # Publish the aggregated fill facts for the journal row.
    LAST_EXIT_FILL_INFO.clear()
    if _fill_qty > 0 and _fill_notional > 0:
        LAST_EXIT_FILL_INFO["filled_qty"] = _fill_qty
        LAST_EXIT_FILL_INFO["filled_avg_price"] = _fill_notional / _fill_qty
    if _order_ids:
        LAST_EXIT_FILL_INFO["order_id"] = _order_ids[0]
        LAST_EXIT_FILL_INFO["order_ids"] = list(_order_ids)
    return covered > 0


def protective_stop_client():
    """Return an Alpaca client for the broker-side protective stop helper.

    Uses the bot's own credentials and its PAPER base URL.  Returns None
    when the helper module is unavailable or the client cannot be built -
    the caller then simply skips the protective-stop cancel (and the exit
    is attempted anyway).
    """
    client_cls = globals().get("_ProtectiveStopClient")
    if client_cls is None:
        return None
    try:
        return client_cls(base_url=BASE_URL, key=API_KEY, secret=SECRET_KEY)
    except Exception as e:
        print(f"   ⚠️ Protective-stop client unavailable: {e}")
        return None


def cancel_protective_stops_before_exit(symbol, client=None):
    """Cancel this symbol's resting protective stop(s) before an exit sell.

    Why this is needed (2026-11-23): a resting broker-side protective stop
    RESERVES the shares it covers.  Alpaca then reports ``qty_available=0``
    for the position and REJECTS the bot's own ``reduce_only`` exit sell
    with 403 "insufficient qty available" — so while the stop rested,
    PARTIAL_TAKE / TAKE_PROFIT / TRAILING_STOP and the bot's own HARD_STOP
    could not execute at all (observed on ABBV, order cfde8df7-...).

    What is cancelled: ONLY protective stops for THIS symbol - open orders
    with side=sell, type in {stop, stop_limit}, position_intent=sell_to_close.
    A buy, another symbol's order, or a non-protective order is never
    touched.

    A failed cancel is logged and swallowed: the exit is still attempted
    (the broker will reject it if the shares are still reserved).  This
    path must never take the bot down.

    What was cancelled is SURFACED (and remembered in
    ``_CANCELLED_PROTECTIVE_STOPS``): the re-arm that follows a failed or
    partial exit needs the SAME stop price that was in force - it must not
    recompute a price from a threshold (that would change trading policy).
    """
    # Looked up through globals() so the function degrades to "no cancel"
    # (rather than a NameError) when the helper was never imported.
    cancel_helper = globals().get("_cancel_protective_stops_for_symbol")
    if cancel_helper is None:
        print("   ⚠️ protective_stop helper unavailable - "
              "protective stop NOT cancelled before exit")
        return []

    if client is None:
        client = protective_stop_client()
    if client is None:
        return []

    try:
        results = cancel_helper(symbol, client=client, live=True)
    except Exception as e:
        print(f"   ⚠️ Could not cancel protective stop for {symbol}: {e} "
              f"- attempting exit anyway")
        return []

    for rec in results or []:
        status = rec.get("status")
        if status == "failed":
            print(f"   ⚠️ Protective stop cancel FAILED for {symbol} "
                  f"(order {rec.get('order_id')}, stop {rec.get('stop_price')}): "
                  f"{rec.get('error')} - attempting exit anyway")
        else:
            print(f"   🛡️ Cancelled protective stop for {symbol}: "
                  f"order={rec.get('order_id')} stop_price={rec.get('stop_price')} "
                  f"qty={rec.get('qty')} status={status}")
        # Remember the stop price that was in force so a failed / partial
        # exit can put the protection back at the SAME price.
        _remember_cancelled_stop(symbol, rec)
    if not results:
        print(f"   ℹ️ No protective stop resting for {symbol} - exit proceeds")
    return results


def cancel_stale_protective_stop_before_buy(symbol, client=None):
    """Clear a STALE protective stop before the bot BUYS ``symbol`` again.

    Why this is needed (2026-11-23): the bot only cancels a symbol's
    protective stop before a reduce_only SELL.  If that stop is still
    resting when the bot later BUYS the same symbol again (a position
    closed by another route, a stop left over from an earlier session, a
    partially filled exit), the OLD stop - sized for a different entry - is
    still on the book and could fire against the FRESH position.

    The guard
    ----------
    * **NO position for the symbol** -> the resting stop protects nothing:
      it is STALE and is cancelled before the entry;
    * **a position EXISTS** -> the stop still protects that position, so it
      is KEPT.  One line notes that the stop qty may under-cover the
      combined position (it was sized for the old qty).

    Only THIS symbol is ever touched - a BUY of another symbol changes
    nothing, and a BUY, another symbol's order or a non-protective order is
    never cancelled.

    This path must never raise: every failure is logged and swallowed, and
    the entry proceeds.
    """
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        return []

    try:
        cancel_helper = globals().get("_cancel_protective_stops_for_symbol")
        if cancel_helper is None:
            print("   ⚠️ protective_stop helper unavailable - stale stop for "
                  f"{symbol} NOT cleared before entry")
            return []

        if client is None:
            client = protective_stop_client()
        if client is None:
            return []

        # 1. Is there a position for this symbol right now?
        try:
            position = client.get_position(symbol)
        except Exception as e:
            print(f"   ⚠️ Could not read position for {symbol}: {e} - "
                  "stale-stop check skipped")
            return []

        pos_qty = 0
        if position:
            try:
                pos_qty = int(float(position.get("qty", 0) or 0))
            except (TypeError, ValueError):
                pos_qty = 0

        if pos_qty > 0:
            # The resting stop still protects that position -> keep it.
            print(f"   ℹ️ {symbol} already has a position ({pos_qty} sh) - "
                  "its protective stop is kept; its qty may under-cover the "
                  "combined position")
            return []

        # 2. Flat -> any resting stop for this symbol is STALE.
        results = cancel_helper(symbol, client=client, live=True)
    except Exception as e:
        print(f"   ⚠️ Stale-stop guard failed for {symbol}: {e} - "
              "entry proceeds anyway")
        return []

    for rec in results or []:
        if rec.get("status") == "failed":
            print(f"   ⚠️ Stale protective stop cancel FAILED for {symbol} "
                  f"(order {rec.get('order_id')}): {rec.get('error')}")
        else:
            print(f"   🛡️ Cancelled STALE protective stop for {symbol}: "
                  f"order={rec.get('order_id')} "
                  f"stop_price={rec.get('stop_price')} qty={rec.get('qty')} "
                  "(no position - it would have fired against the new entry)")
    if not results:
        print(f"   ℹ️ No stale protective stop resting for {symbol} - "
              "entry proceeds")
    return results or []


def _remember_cancelled_stop(symbol, record):
    """Remember the protective stop that was taken off the book.

    ``record`` is one entry of the list returned by
    ``cancel_protective_stops_before_exit`` (``symbol``, ``order_id``,
    ``stop_price``, ``qty``, ``time_in_force``).  The stop price is the value
    the re-arm has to reuse - it is never recomputed.  The TIME IN FORCE is
    remembered too, so a ``gtc`` stop comes back as ``gtc`` (it is the only
    kind that survives overnight) and a ``day`` stop comes back as ``day``.
    """
    try:
        stop_price = float(record.get("stop_price"))
    except (TypeError, ValueError):
        return None
    if stop_price <= 0:
        return None
    tif = str(record.get("time_in_force") or "day").strip().lower()
    if tif not in ("day", "gtc"):
        tif = "day"
    entry = {
        "symbol": str(symbol or "").strip().upper(),
        "order_id": record.get("order_id"),
        "stop_price": stop_price,
        "qty": record.get("qty"),
        "time_in_force": tif,
    }
    _CANCELLED_PROTECTIVE_STOPS[entry["symbol"]] = entry
    return entry


def cancelled_protective_stop(symbol):
    """Return the protective stop that was last cancelled for ``symbol``."""
    return _CANCELLED_PROTECTIVE_STOPS.get(str(symbol or "").strip().upper())


def current_position_qty(symbol, client=None):
    """Return the broker's CURRENT position qty for ``symbol``.

    0 when the symbol is flat, ``None`` when the broker cannot be reached
    (unknown - the caller must then not place a stop).
    """
    if client is None:
        client = protective_stop_client()
    if client is None:
        return None
    try:
        position = client.get_position(str(symbol or "").strip().upper())
    except Exception:
        return None
    if not position:
        return 0
    try:
        return int(float(position.get("qty", 0) or 0))
    except (TypeError, ValueError):
        return None


def rearm_protective_stop_after_exit(symbol, reason, cancelled=None,
                                      client=None, require_residual=True):
    """Put the broker-side protective stop back after an exit disturbed it.

    The bot cancels its own protective stop before every exit sell (the
    resting stop reserves the shares).  Two holes follow from that:

    * **GAP 1** - the exit POST fails -> the position is left with NO
      broker-side protection at all.  ``require_residual=False`` re-arms for
      the position's current qty (nothing is re-armed when the position is
      flat).
    * **GAP 2** - the exit only PARTIALLY filled -> the residual qty is left
      with NO protection.  ``require_residual=True`` re-arms for the
      residual qty only.

    The stop price is the one that was in force before the exit (taken from
    the cancelled stop) - it is never recomputed from a threshold.  The TIME
    IN FORCE is preserved as well: a cancelled ``gtc`` stop is re-armed as
    ``gtc`` (otherwise the overnight protection hole would reopen after the
    first exit), a cancelled ``day`` stop is re-armed as ``day``.

    This path must never raise: every failure is logged and swallowed.
    """
    symbol = str(symbol or "").strip().upper()

    record = None
    for rec in (cancelled or []):
        if rec and rec.get("stop_price") not in (None, ""):
            record = rec
            break
    if record is None:
        record = cancelled_protective_stop(symbol)
    if not record or not record.get("stop_price"):
        print(f"   ℹ️ No protective stop was in force for {symbol} - "
              f"nothing to re-arm ({reason})")
        return {"status": "skipped", "reason": "no stop in force"}

    helper = globals().get("_rearm_protective_stop")
    if helper is None:
        print(f"   ⚠️ protective_stop helper unavailable - {symbol} "
              f"left without a protective stop ({reason})")
        return {"status": "failed", "error": "helper unavailable"}

    if client is None:
        client = protective_stop_client()
    if client is None:
        print(f"   ⚠️ No broker client - {symbol} left without a "
              f"protective stop ({reason})")
        return {"status": "failed", "error": "no client"}

    stop_qty = None
    if require_residual:
        residual = current_position_qty(symbol, client)
        if not residual:
            print(f"   ℹ️ No residual position for {symbol} - "
                  f"nothing to re-arm ({reason})")
            return {"status": "skipped", "reason": "no residual position"}
        stop_qty = residual

    # Preserve the lifetime of the stop that was cancelled.
    time_in_force = str(record.get("time_in_force") or "day").strip().lower()
    if time_in_force not in ("day", "gtc"):
        time_in_force = "day"

    try:
        result = helper(symbol, float(record["stop_price"]), client=client,
                        live=True, qty=stop_qty,
                        time_in_force=time_in_force)
    except Exception as e:
        print(f"   ⚠️ Re-arm FAILED for {symbol} at stop "
              f"{record.get('stop_price')}: {e} ({reason})")
        return {"status": "failed", "error": str(e)}

    status = (result or {}).get("status")
    if status == "placed":
        print(f"   🛡️ Re-armed protective stop for {symbol}: "
              f"qty={result.get('qty')} stop_price={result.get('stop_price')} "
              f"time_in_force={time_in_force} "
              f"order={result.get('order_id')} ({reason})")
    elif status == "skipped":
        print(f"   ℹ️ No re-arm for {symbol}: {result.get('reason')} ({reason})")
    else:
        print(f"   ⚠️ Re-arm FAILED for {symbol}: {result.get('error')} ({reason})")
    return result


def place_order(symbol, qty, side, reduce_only=False, rearm_on_fill=True):
    """Place order — waits for a terminal fill status.

    Fix (2026-11-02): Alpaca returns 200 for BOTH "filled" and "accepted"
    orders, and a market order for a large position is usually "accepted"
    (not instantly filled). Reading filled_qty from the immediate POST
    response therefore reported a false failure and CANCELLED the order —
    which is why the SLV short (6,094 sh) could never be closed: 11
    consecutive "accepted but not filled" cancellations in one session.

    Now we poll GET /v2/orders/{id} until the order reaches a terminal
    status before deciding. Partial fills count as fills.

    Protective-stop re-arm (2026-11-23): an exit sell first takes this
    symbol's resting protective stop off the book (it reserves the shares).
    That opens two holes, both closed here:

    * **the exit POST fails** -> the position would be left with NO
      broker-side protection -> the stop is re-armed at the SAME stop price;
    * **the exit only partially fills** -> the residual qty would be left
      with NO protection -> the stop is re-armed for the residual qty.

    ``rearm_on_fill=False`` suppresses the success re-arm for the
    intermediate chunks of a chunked exit (the last chunk re-arms, so a
    resting stop never blocks the next chunk of the same exit).
    """
    if not symbol or not qty or qty <= 0:
        return False

    LAST_ORDER_INFO.clear()

    url = f"{BASE_URL}/v2/orders"
    data = {
        "symbol": symbol,
        "qty": str(int(qty)),
        "side": str(side).lower(),
        "type": "market",
        "time_in_force": "day"
    }
    if reduce_only:
        # Close-only semantics: Alpaca rejects the order rather than letting
        # it flip the position past zero. Safety net for exit orders.
        data["reduce_only"] = True

    cancelled_stops = []
    is_exit_sell = bool(reduce_only) and str(side).lower() == "sell"
    if is_exit_sell:
        # An exit SELL must clear this symbol's resting protective stop
        # FIRST.  The stop reserves the shares, so the broker reports
        # qty_available=0 and rejects this sell with 403 "insufficient qty
        # available" - which is why every exit (PARTIAL_TAKE, TAKE_PROFIT,
        # TRAILING_STOP, HARD_STOP) was blocked while cfde8df7-... rested.
        # Only this symbol's protective stops are cancelled; a buy, another
        # symbol's order or a non-protective order is never touched.
        cancelled_stops = cancel_protective_stops_before_exit(symbol) or []

    is_entry_buy = (not reduce_only) and str(side).lower() == "buy"
    if is_entry_buy:
        # A resting protective stop for a symbol the bot is about to BUY
        # again is STALE - it was sized for an older position and could fire
        # against the fresh entry.  Clear it first, unless a position already
        # exists (then the stop still protects it and is kept).
        cancel_stale_protective_stop_before_buy(symbol)

    def _rearm(reason, require_residual):
        """Put the protective stop back - never raise, never crash the bot."""
        if not is_exit_sell:
            return None
        try:
            return rearm_protective_stop_after_exit(
                symbol, reason, cancelled=cancelled_stops,
                require_residual=require_residual)
        except Exception as e:
            print(f"   ⚠️ Re-arm error for {symbol}: {e}")
            return None

    TERMINAL_FILLED = {"filled"}
    TERMINAL_DEAD = {"canceled", "expired", "rejected", "pending_cancel"}

    try:
        r = requests.post(url, headers=HEADERS, json=data, timeout=30)
        if r.status_code not in [200, 201]:
            print(f"   Order failed: {r.status_code} - {r.text[:100]}")
            LAST_ORDER_INFO.update({"outcome": "error", "symbol": symbol, "side": side,
                                    "requested_qty": int(qty), "status": "rejected"})
            # The exit did NOT happen - the position is still open and the
            # protective stop that was cancelled for it MUST come back.
            _rearm("exit POST failed", False)
            return False

        order = r.json()
        order_id = order.get("id")
        status = order.get("status", "unknown")
        filled_qty = float(order.get("filled_qty", 0))

        LAST_ORDER_INFO.update({
            "order_id": order_id, "symbol": symbol, "side": str(side).lower(),
            "requested_qty": int(qty), "status": status, "filled_qty": filled_qty,
            "filled_avg_price": order.get("filled_avg_price"),
        })

        # Not instantly filled -> poll until terminal status.
        if order_id and status not in TERMINAL_FILLED and status not in TERMINAL_DEAD:
            print(f"   ⏳ Order {status} — polling for fill...")
            deadline = time.time() + 60
            while time.time() < deadline:
                time.sleep(2)
                try:
                    chk = requests.get(f"{BASE_URL}/v2/orders/{order_id}", headers=HEADERS, timeout=10)
                    if chk.status_code != 200:
                        continue
                    order = chk.json()
                    status = order.get("status", "unknown")
                    filled_qty = float(order.get("filled_qty", 0))
                    LAST_ORDER_INFO.update({"status": status, "filled_qty": filled_qty,
                                            "filled_avg_price": order.get("filled_avg_price")})
                    if status in TERMINAL_FILLED or status in TERMINAL_DEAD:
                        break
                except Exception:
                    continue

        if filled_qty > 0 and status == "filled":
            print(f"   ✅ Filled: {int(filled_qty)} sh @ {order.get('filled_avg_price', '?')}")
            LAST_ORDER_INFO["outcome"] = "filled"
            # A partial exit leaves a residual position behind: it must keep
            # its broker-side protection (a full exit has no residual -> the
            # re-arm is skipped).
            if rearm_on_fill:
                _rearm("exit filled", True)
            return True

        if filled_qty > 0:
            # Partial fill — some qty executed, so the exit did happen.
            print(f"   ⚠️ Partial fill: {int(filled_qty)}/{int(qty)} sh @ {order.get('filled_avg_price', '?')}")
            LAST_ORDER_INFO["outcome"] = "filled"
            if rearm_on_fill:
                _rearm("exit partially filled", True)
            return True

        # A non-terminal status here means the order is still WORKING at the
        # exchange (new / accepted / pending_new), not dead. Cancelling it at
        # this point guarantees a protective exit never executes:
        #   2026-11-02: the SLV close was cancelled unfilled, 11 times.
        #   2026-11-12: the NVDA HARD_STOP sell (5 sh) sat "new" for 48s at
        #   the open and was cancelled unfilled — the -2% stop never fired and
        #   the position stayed open at -10%.
        # Leave a working order live: a market order fills as soon as the
        # market is liquid, and reduce_only stops it from flipping the
        # position if a later cycle places a second one.
        if status in ("new", "accepted", "pending_new", "partially_filled"):
            print(f"   ⚠️ Order still working (status={status}) — leaving it live "
                  f"(not cancelling); it may fill shortly. Will reconcile next cycle.")
            LAST_ORDER_INFO["outcome"] = "working"
            # No re-arm here: the exit order is still live at the exchange.
            # A protective stop would reserve the shares it covers and could
            # stop the pending exit from filling.
            return False

        print(f"   ⚠️ Order not filled (status={status}). Cancelling.")
        if order_id:
            try:
                requests.delete(f"{BASE_URL}/v2/orders/{order_id}", headers=HEADERS, timeout=10)
            except Exception:
                pass
        LAST_ORDER_INFO["outcome"] = "dead"
        # The exit did NOT happen - the protection must come back.
        _rearm("exit did not fill", False)
        return False
    except Exception as e:
        print(f"   Order error: {e}")
        LAST_ORDER_INFO["outcome"] = "error"
        _rearm("exit errored", False)
    return False


def run_trading():
    """Main trading loop - runs continuously every LOOP_INTERVAL_MINUTES"""
    print("🚀 Starting V9 Trading Loop")
    print(f"   Checking every {LOOP_INTERVAL_MINUTES} minutes during market hours")
    # Restart marker (2026-11-28 stale-bar fix).  Only the anchored-bar code
    # can print this line, so it identifies a process running the new code.
    print(f"🧭 BARS ANCHORED: newest bars only (window ends now-"
          f"{BAR_FETCH_END_MARGIN_SECONDS//60}m); entries blocked when the "
          f"newest bar is >{stale_threshold_seconds('5Min')//60}m old")
    # Startup marker for the late-fill reconcile (2026-11-19). An exit order
    # that is left live at the exchange fills AFTER its cycle, so the exit
    # bookkeeping is completed on the NEXT cycle by reconcile_pending_exits().
    print("🔎 Pending-exit reconcile enabled - late exit fills are reconciled on the next cycle")
    
    while True:
        time_info = get_current_time_info()
        
        if time_info['is_market_open']:
            print(f"\n{'='*60}")
            print(f"🔄 Cycle at {time_info['time_str']} - Market OPEN")
            print(f"   Session: {time_info.get('session_open', '??')}-"
                  f"{time_info.get('session_close', '??')} ET "
                  f"(source: {time_info.get('session_source', '?')})")
            print(f"{'='*60}")
            try:
                do_trading_cycle()
            except Exception:
                # A transient API/data error must not kill the long-running
                # process and leave open positions unmanaged until the next
                # scheduled launch.
                print("⚠️ Trading cycle failed; process will continue:")
                traceback.print_exc()
        else:
            print(f"\n⏰ {time_info['time_str']} - Market CLOSED")
            if time_info.get('session_closed'):
                print("   Session: CLOSED (market holiday - no session today)")
            else:
                print(f"   Session: {time_info.get('session_open', '??')}-"
                      f"{time_info.get('session_close', '??')} ET "
                      f"(source: {time_info.get('session_source', '?')})")
            print("   Sleeping until next market open check...")

            # === EVOLUTION: Daily self-improvement pass ===
            # Run once per day at first market-closed check after market close
            _last_evo_key = "/tmp/nova_evolution_last_run.txt"
            from pathlib import Path as _P
            _today = datetime.now().strftime("%Y-%m-%d")
            try:
                _last_run = _P(_last_evo_key).read_text().strip() if _P(_last_evo_key).exists() else ""
            except Exception:
                _last_run = ""
            if _last_run != _today:
                # Only run if market just closed (within 2h of close)
                if time_info['est_hour'] >= 16 and time_info['est_hour'] <= 20:
                    print("\n🧬 Running daily evolution pass...")
                    try:
                        import evolution as _evo
                        _evo.run_evolution(verbose=True)
                    except Exception as _e:
                        print(f"   ⚠️ Evolution pass failed: {_e}")
                    try:
                        _P(_last_evo_key).write_text(_today)
                    except Exception:
                        pass

        print(f"\n💤 Sleeping {LOOP_INTERVAL_MINUTES} minutes until next check...")

        # === Equity curve snapshot (Fix 2 — 2026-09-06) ===
        # Persist portfolio + open-position count per cycle. Fixes stale equity_curve_v6.json
        # (was last updated 2026-06-19; current code never wrote to it).
        try:
            _eq_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "equity_curve_v6.json")
            _eq_hist = []
            if os.path.exists(_eq_path):
                try:
                    with open(_eq_path) as _eqf:
                        _eq_hist = json.load(_eqf)
                except Exception:
                    _eq_hist = []
            # Use live account equity if available, else fall back to portfolio var
            _eq_portfolio = portfolio if 'portfolio' in dir() else 0
            _eq_today_pl_pct = 0.0
            try:
                _acct_r = requests.get(f"{BASE_URL}/v2/account", headers=HEADERS, timeout=10)
                if _acct_r.status_code == 200:
                    _a = _acct_r.json()
                    _eq_portfolio = float(_a.get("portfolio_value", _eq_portfolio))
                    _eq_today_pl = float(_a.get("equity", 0)) - float(_a.get("last_equity", 0))
                    _eq_today_pl_pct = (_eq_today_pl / _eq_portfolio * 100) if _eq_portfolio > 0 else 0.0
            except Exception:
                pass
            _eq_hist.append({
                "timestamp": datetime.now().isoformat(),
                "portfolio": _eq_portfolio,
                "open_positions": len(get_positions()),
                "daily_pl_pct": round(_eq_today_pl_pct, 4),
            })
            _eq_hist = _eq_hist[-1000:]  # keep last 1000 entries
            with open(_eq_path, "w") as _eqf:
                json.dump(_eq_hist, _eqf, indent=2)
        except Exception as _eq_e:
            print(f"   ⚠️ Equity curve write failed: {_eq_e}")

        time.sleep(LOOP_INTERVAL_MINUTES * 60)


def do_trading_cycle():
    """Single trading cycle - analyze and trade once"""
    print("\n" + "="*60)
    print("🤖 Nova's Trading Bot V9 - Self-Learning")
    print("="*60)

    # Check time first
    time_info = get_current_time_info()
    print(f"⏰ Time: {time_info['time_str']}")

    # === EVENT GUARD: compute ONCE per cycle ===
    # The guard governs NEW ENTRIES only. Protective exits are never gated by
    # it: a stop-loss that cannot fire because CPI is tomorrow would be far
    # worse than a missed trade.
    if EVENT_GUARD_ENABLED and event_guard_state is not None:
        try:
            time_info['event_guard'] = event_guard_state()
            _g = time_info['event_guard']
            if _g.get('block_entries'):
                print(f"🗓️  Event guard: BLOCKING new entries — {_g.get('reason')}")
            elif _g.get('soft_events'):
                _names = ", ".join(e.get('name', '?') for e in _g['soft_events'])
                print(f"🗓️  Event guard: half size — {_names} approaching")
            for _note in (_g.get('notes') or []):
                print(f"⚠️  Event guard: {_note}")
        except Exception as _ge:
            print(f"⚠️ Event guard unavailable ({_ge}) — entries unaffected")
            time_info['event_guard'] = {}
    else:
        time_info['event_guard'] = {}

    if not time_info['is_market_open']:
        print("⚠️ Market closed - skipping")
        return

    if time_info['is_danger_zone'] and (AVOID_OPEN_30MIN or AVOID_CLOSE_30MIN):
        print("⚠️ Danger zone (first/last 30 min) - skipping entries")

    # === EVOLUTION: Check if this hour is blocked by learning ===
    if is_hour_blocked(time_info['est_hour']):
        print(f"⛔ Hour {time_info['est_hour']} blocked by evolution learning (historical losses)")
        return

    # === NEW: MARKET REGIME DETECTION ===
    try:
        regime, regime_boost = detect_market_regime()
        print(f"📈 Market regime: {regime} (boost: {regime_boost}x)")
    except:
        regime = "SIDEWAYS"
        regime_boost = 1.0

    # Get adaptive confidence from learning.  This helper never raises.
    optimal_conf = resolve_optimal_confidence(regime_boost)
    print(f"🧠 Adaptive confidence: {optimal_conf} (regime-adjusted)")

    # Get account.  Never fabricate equity: a failed account request blocks
    # new entries and leaves the daily-loss circuit breaker in an explicit
    # unknown state.  Protective exits are still evaluated below.
    account, portfolio, account_error = fetch_account_state()
    account_ok = account_error is None
    if not account_ok:
        print(f"🛑 Account state unavailable ({account_error}) — "
              f"new BUY entries blocked; protective exits will still be evaluated")
    positions = get_positions()
    # Restore persisted per-position flags (partial_taken / peak_price)
    load_position_state(positions)

    # === RECONCILE PENDING EXITS (late fills) ===
    # An exit order left live by an earlier cycle may have filled since. The
    # bookkeeping for it was skipped when the order was placed, so it is
    # completed HERE - before any new exit is evaluated - otherwise the exit
    # disappears with no journal row and no announcement (2026-11-19 AAPL
    # REVERSE_SIGNAL, Alpaca order 77f266bd-1ad7-4188-ae5e-f2db118ec487).
    reconcile_result = reconcile_pending_exits(positions)
    reconciled_symbols = set(reconcile_result.get("symbols") or set())
    if reconciled_symbols:
        save_position_state(positions)
    # Symbols with a still-live exit order must not get a second exit order.
    live_exit_symbols = pending_exit_symbols()

    # === NEW: DAILY LOSS CHECK ===
    # Get today's P&L from account
    if account_ok:
        try:
            today_pl = float(account.get("profit_loss", 0))
            today_pl_pct = today_pl / portfolio if portfolio > 0 else 0
            print(f"📊 Today's P&L: ${today_pl:,.2f} ({today_pl_pct*100:.2f}%)")

            if today_pl_pct <= -MAX_DAILY_LOSS:
                print(f"🛑 DAILY LOSS LIMIT REACHED ({today_pl_pct*100:.1f}%) - Stopping trading")
                return
        except Exception:
            # An account payload without a usable P&L cannot prove the loss
            # limit is safe.  Block entries, but continue protective exits.
            print("🛑 Account P&L unavailable — new BUY entries blocked")
            account_ok = False

    if not account_ok:
        print("Portfolio: unavailable")
    else:
        print(f"Portfolio: ${portfolio:,.2f}")
    print(f"Positions: {list(positions.keys())} ({len(positions)}/{MAX_POSITIONS})")

    # === NEW: CHECK MAX POSITIONS ===
    if len(positions) >= MAX_POSITIONS:
        print(f"⚠️ Max positions ({MAX_POSITIONS}) reached - skipping new entries")
    
    trades = []
    exits = []

    print("\n📊 Analyzing...")

    # === NEW: ANALYZE MEAN REVERSION SIGNALS FIRST ===
    mr_signals = {}
    if MEAN_REVERSION_ENABLED and regime != "BEAR":
        print("\n📊 Checking mean reversion (ETFs)...")
        for symbol in ETF_LIST:
            mr_signal, mr_conf = check_mean_reversion_signal(symbol)
            if mr_signal == "BUY":
                mr_signals[symbol] = mr_conf
                print(f"  📉 {symbol}: Mean Reversion BUY ({mr_conf}%)")

    # === IMPROVEMENT 2: Compute auto-blacklist from history ===
    auto_blacklist = get_auto_blacklist()
    if auto_blacklist:
        print(f"\n🚫 Auto-blacklisted (poor history): {sorted(auto_blacklist)}")

    scanned_count = 0
    volume_rejected_count = 0
    volume_baselines = {}
    for symbol in ALL_SYMBOLS:
        # Skip auto-blacklisted symbols
        if symbol in auto_blacklist:
            continue
        analysis = analyze_symbol(symbol)
        if analysis:
            scanned_count += 1
            if not analysis.get("volume_ok", True):
                volume_rejected_count += 1
            _bl = analysis.get("volume_baseline") or {}
            if _bl:
                _bl_key = _bl.get("baseline", "unknown")
                volume_baselines[_bl_key] = volume_baselines.get(_bl_key, 0) + 1
        # Defect fix: exits were gated behind ENTRY analysis succeeding, so a
        # held position whose entry analysis failed (e.g. volume-confirmation
        # gate) was never stop-checked. Exit logic must run for held positions
        # regardless of entry-analysis outcome.
        if not analysis and symbol not in positions:
            continue

        # Bind s/c up front. A held symbol whose ENTRY analysis failed still
        # needs its exit evaluated, but there is no entry signal for it.
        s = None
        c = None

        # Display
        if analysis:
            s = analysis['signal']
            c = analysis['confidence']
            emoji = "🟢" if s == "BUY" else "🔴" if s == "SELL" else "⚪"

            # The bar timestamp travels with the line: the newest bar is the
            # proof that the series is advancing (2026-11-28 stale-bar fix).
            _bar_raw = str(analysis.get('last_bar_utc') or '?')
            _bar = (_bar_raw[11:16] + "Z") if (len(_bar_raw) >= 16 and _bar_raw[4] == '-') else _bar_raw
            _stale_tag = " | ⚠️ STALE BAR" if analysis.get("stale") else ""
            print(f"{emoji} {symbol}: ${analysis['price']:.2f} | RSI:{analysis['rsi']:.0f} Stoch:{analysis['stoch_rsi']:.0f} | {analysis['trend'][:4]} | {s}({c}%) | vol {analysis.get('volume_ratio', 1.0):.2f} | bar {_bar}{_stale_tag}")

        # Check exits.  ``analysis`` is this cycle's analyze_symbol() result
        # for THIS symbol - reused here so the signal-reversal exit needs no
        # second API round trip.
        if symbol in positions:
            # A live exit order for this symbol is already in flight (or was
            # just reconciled this cycle). Placing a second exit order would
            # over-close the position once both fill.
            if symbol in live_exit_symbols or symbol in reconciled_symbols:
                print(f"   ⏸️ {symbol}: exit order already live/in flight - "
                      f"skipping new exit evaluation this cycle")
                continue
            exit_reason, exit_details = check_exit(symbol, positions[symbol], analysis)
            if exit_reason:
                # Handle profit alerts (notify only, don't sell)
                if "PROFIT_ALERT" in exit_reason:
                    print(f"   📢 {exit_reason}: {exit_details}")
                    try:
                        alert_msg = f"📢 *Profit Alert - {symbol}*\n\nProfit: {exit_details}\nAction: Review and decide whether to sell!"
                        announce_trade(alert_msg)
                    except:
                        pass
                else:
                    # Actual exit - sell
                    print(f"   → EXIT: {exit_reason} {exit_details}")
                    
                    # Calculate P&L (direction-aware: a SHORT gains as price falls)
                    pos = positions[symbol]
                    entry_price = pos.get("avg_price") or pos.get("entry_price") or 0
                    pos_qty = pos.get("qty", 0) or 0
                    is_short_pos = (str(pos.get("side", "long")).lower() == "short") or (pos_qty < 0)
                    abs_qty = abs(pos_qty)
                    ref_price = pos.get("current_price") or (analysis['price'] if analysis else entry_price)
                    
                    # For partial take: close half
                    close_qty = abs_qty
                    if "PARTIAL_TAKE" in exit_reason:
                        close_qty = max(1, abs_qty // 2)
                    
                    if is_short_pos:
                        pnl = (entry_price - ref_price) * close_qty
                    else:
                        pnl = (ref_price - entry_price) * close_qty

                    # Capture the exit facts before a full close removes the
                    # position from ``positions``.  The old code looked up the
                    # already-deleted row and then fell back to an unrelated
                    # BUY quantity, which could be unbound on an exit-first
                    # cycle and silently dropped realized P&L from learning.
                    rec_qty = close_qty
                    rec_price = ref_price
                    rec_conf = exit_row_confidence(exit_reason, analysis,
                                                   positions.get(symbol, {}))
                    # The quote the exit was PRICED against (the live position
                    # price).  It is NOT the fill price - the broker charged
                    # 288.02 on 2026-11-23 while the quote was 288.0818 - so
                    # it is kept under `signal_price` and the fill goes into
                    # `price`.  The analysis price (the ticker-line price the
                    # exit signal was computed from) is kept separately.
                    rec_signal_price = ref_price
                    rec_analysis_price = (analysis or {}).get("price")
                    
                    # Order qty must be positive; place_order rejects qty<=0.
                    #
                    # CRITICAL (2026-10-31): the side must match the
                    # position direction. Selling to close a SHORT ADDS to the
                    # short — which is exactly what happened: repeated "sell
                    # SLV" exits grew the position from -1,022 to -6,094 shares
                    # (market value -$271,792 on a $147,579 portfolio).
                    # Closing a short requires BUYING.
                    exit_side = "buy" if is_short_pos else "sell"
                    if place_order_chunked(symbol, close_qty, exit_side, ref_price, reduce_only=True,
                                           exit_reason=exit_reason, exit_detail=exit_details,
                                           entry_price=entry_price, confidence=rec_conf,
                                           is_short=is_short_pos,
                                           is_partial=("PARTIAL_TAKE" in exit_reason)):
                        if "PARTIAL_TAKE" in exit_reason:
                            # Keep remaining position (qty must move TOWARD zero)
                            if is_short_pos:
                                positions[symbol]["qty"] = pos_qty + close_qty
                            else:
                                positions[symbol]["qty"] = pos_qty - close_qty
                            positions[symbol]["partial_taken"] = True
                            print(f"   ✅ Sold {close_qty} shares, keeping {positions[symbol]['qty']}")
                        else:
                            # Trigger sector cooldown on a stop-out.
                            # Defect fix: this checked for "STOP_LOSS", but
                            # check_exit() returns "HARD_STOP" — so the
                            # cooldown never fired on a real stop.
                            if "STOP_LOSS" in exit_reason or "HARD_STOP" in exit_reason:
                                set_sector_cooldown(symbol)
                            
                            exits.append(symbol)
                            del positions[symbol]
                            print(f"   ✅ Sold {symbol}")
                        
                        # Record trade for learning with P&L.
                        # The journal row must carry the REAL fill price
                        # (what Alpaca charged), not the quote the exit was
                        # priced against: the journal is the source of truth
                        # for realised P&L.  On 2026-11-23 the ABBV exit was
                        # journalled at the 288.0818 quote while the broker
                        # filled 2 sh @ 288.02, so the row's P&L was -0.1164
                        # instead of the true -0.24.
                        # Resolve the exit's REAL price BEFORE the journal write
                        # so the announcement below reports the same numbers
                        # the journal records: what Alpaca charged, and the
                        # P&L that actually happened.
                        _fill = LAST_EXIT_FILL_INFO or {}
                        _row_price, _filled_avg, _fill_p = resolve_sell_fill_price(
                            rec_price, _fill)
                        _row_pnl = exit_realised_pnl(_row_price, entry_price,
                                                     rec_qty, is_short_pos)
                        try:
                            record_sell_journal_row(
                                symbol, rec_qty, rec_signal_price,
                                exit_reason, rec_conf, [exit_reason],
                                fill_info=_fill,
                                order_id=_fill.get("order_id"),
                                exit_reason=exit_reason,
                                pnl=_row_pnl,
                                analysis_price=rec_analysis_price,
                                announced=True,
                            )
                            print(f"   📚 Learning recorded")
                        except Exception as e:
                            print(f"   ⚠️ Learning record failed: {e}")

                        # An exit is a reportable event. The heartbeat runs
                        # with target=none (internal only), so this bot path is
                        # the only one that reliably reaches the user.
                        # The price/P&L reported are the FILL price and the
                        # fill-based P&L - the same values the journal row
                        # carries - not the decision quote.
                        announce_trade(
                            f"🔴 *Exit - {symbol}*\n"
                            f"{exit_reason} · {rec_qty} sh @ ${_row_price:.2f}\n"
                            f"P&L: ${_row_pnl:+.2f}"
                        )

        # Entry signals — log rejected BUY signals for debugging
        elif s == "BUY" and c >= optimal_conf:
            if symbol in positions:
                print(f"   → Already owned")
                continue

            # === STALE-BAR GUARD (2026-11-28) ===
            # A stale series (the newest bar is older than the threshold)
            # can never open a NEW position: the price, the indicators and
            # the VWAP it feeds are all computed from bars that are hours
            # old.  Protective exits are NOT gated by this — they run above,
            # in the exit branch, and are priced from the broker's live
            # quote when the series is stale.
            _stale_blocked, _stale_reason = stale_entry_block(analysis)
            if _stale_blocked:
                print(f"   → Skipped: {_stale_reason}")
                continue

            # Account state and an authoritative market clock are mandatory
            # for new exposure.  Protective exits above remain available.
            if not account_ok:
                print(f"   → Skipped: account state unavailable")
                continue
            if not time_info.get("entries_allowed", True):
                print(f"   → Skipped: authoritative market clock unavailable")
                continue

            # No entry analysis for this symbol (e.g. data unavailable). The exit
            # check above already ran; there is no entry signal to evaluate.
            if not analysis:
                continue

            # Volume confirmation gate. Moved out of analyze_symbol() on
            # 2026-11-10 so a quiet bar can never blank the whole scan. Same
            # behaviour as before: a below-average-volume bar never enters.
            if not analysis.get("volume_ok", True):
                _bl = analysis.get("volume_baseline") or {}
                print(f"   → Skipped: volume {analysis['volume_ratio']:.2f} < {MIN_VOLUME_RATIO} "
                      f"(below same-time-of-day average, {_bl.get('sessions', 0)} sessions, "
                      f"cutoff {_bl.get('cutoff_et', '??:??')} ET)")
                continue

            # Skip if max positions reached
            if len(positions) >= MAX_POSITIONS:
                print(f"   → Skipped: max positions ({MAX_POSITIONS})")
                continue
            
            # Skip if in danger zone (first/last 30 min)
            if time_info.get('is_danger_zone', False):
                print(f"   → Skipped: danger zone")
                continue
            
            # NEW: Check correlation limit
            if not check_correlation_limit(symbol, positions):
                print(f"   → Skipped: correlation limit (sector)")
                continue

            # Evolution may disable a signal reason (for example
            # "Trend: UP").  Enforce that trail for BUY entries; exits are
            # deliberately unaffected.
            disabled_reasons = [reason for reason in analysis.get("reasons", [])
                                if reason in disabled_features()]
            if disabled_reasons:
                print(f"   → Skipped: disabled by evolution "
                      f"({', '.join(disabled_reasons)})")
                continue
            
            # NEW: RSI Entry Filter - Don't buy if RSI so high it will
            # immediately trigger RSI_EXIT. RSI_EXIT fires at RSI > 85
            # (see check_exit), so this threshold was rejecting good entries
            # at RSI 50-85 for no reason — it killed SLV (RSI 62) and
            # QQQ (RSI 57) on Nov 9, both of which had positive edge.
            if analysis['rsi'] > 85:
                print(f"   → Skipped: RSI too high ({analysis['rsi']:.0f} > 85)")
                continue
            
            # NEW: Sector cooldown check (after STOP_LOSS)
            can_buy, cooldown_msg = check_sector_cooldown(symbol)
            if not can_buy:
                print(f"   → Skipped: {cooldown_msg}")
                continue
            
            # NEW: Symbol blacklist check
            if symbol in SYMBOL_BLACKLIST:
                print(f"   → Skipped: {symbol} in blacklist")
                continue
            
            # NEW: Kill zone check (last 2h of the session - high volatility,
            # bad BUY entries).  Session-relative, so it fires on a half day
            # (2026-11-27 -> 11:00-13:00 ET) as well as a normal day.
            if time_info.get('is_kill_zone', False):
                print(f"   → Skipped: kill zone (last {time_info.get('session_close', '?')} ET of session)")
                continue

            # === EVENT GUARD (CPI/PPI/FOMC) ===
            # Blocks or halves NEW entries around high-impact macro
            # releases. Exits are NOT gated here — protective exits must
            # always be able to fire.
            _guard = time_info.get('event_guard') or {}
            if _guard.get('block_entries'):
                print(f"   → Skipped: event guard — {_guard.get('reason')}")
                continue
            if symbol and str(symbol).upper() in (_guard.get('block_symbols') or set()):
                print(f"   → Skipped: {symbol} reports earnings today")
                continue
            event_mult = 1.0
            if entry_size_multiplier is not None:
                try:
                    event_mult = entry_size_multiplier(symbol, state=_guard)
                except Exception:
                    event_mult = 1.0
            if event_mult < 1.0:
                _sn = ", ".join(e.get('name', '?') for e in (_guard.get('soft_events') or []))
                print(f"   → Event guard: half size ({_sn} approaching)")
            
            # NEW: Whitelist check (if whitelist not empty, symbol must be in it)
            if SYMBOL_WHITELIST and symbol not in SYMBOL_WHITELIST:
                print(f"   → Skipped: {symbol} not in whitelist")
                continue
            
            # Signal-based position sizing: double good signals, halve BUY
            signal_mult = 1.0
            if analysis.get('signal') in ['RSI_EXIT', 'PARTIAL_TAKE_50%']:
                signal_mult = 2.0  # Double up on proven signals
            elif analysis.get('signal') == 'BUY':
                signal_mult = 0.5  # Halve BUY size (weak signal)
            
            # Volatility-based position sizing - use buying power conservatively
            # Cap overall position at 5% to avoid margin issues
            vol_adj = get_volatility_adjustment(symbol)

            # === EVOLUTION: Apply symbol-specific position multiplier ===
            # Bot has learned this symbol performs X% of average
            symbol_mult = get_symbol_position_multiplier(symbol)
            if symbol_mult == 0.0:
                print(f"   ⛔ {symbol}: blocked by evolution (multiplier=0)")
                continue

            # === TIER 2.1: Apply static tier multiplier (SLV/BAC/QQQ get1.3x, etc.) ===
            tier_mult = TIER_MULTIPLIER.get(get_symbol_tier(symbol), 1.0)
            tier_letter = get_symbol_tier(symbol)
            print(f"   📐 {symbol}: tier={tier_letter}  tier_mult={tier_mult}x  vol={vol_adj:.2f}  sym={symbol_mult:.2f}  sig={signal_mult:.2f}")

            actual_position = min(kelly_position_pct(symbol) * vol_adj * signal_mult * symbol_mult * tier_mult * event_mult, 0.05)  # Cap at 5%
            
            # Calculate qty on EQUITY, not buying power. On a paper account
            # buying_power is 4x equity, so a "5% cap" was silently a
            # 20%-of-equity position, and 15 positions could reach 300% gross.
            available_bp = float(account.get('portfolio_value', portfolio))

            # Enforce MAX_PORTFOLIO_RISK as a gross-exposure ceiling.
            # It was referenced exactly once in the whole repo (its own
            # definition) — the guardrail did not exist.
            gross_exposure = sum(
                abs(float(p.get('qty', 0) or 0)) * float(p.get('current_price', 0) or 0)
                for p in positions.values()
            )
            new_position_value = available_bp * actual_position
            if gross_exposure + new_position_value > portfolio * MAX_PORTFOLIO_RISK:
                print(f"   → Skipped: gross exposure would be "
                      f"{(gross_exposure + new_position_value) / max(portfolio, 1) * 100:.1f}% "
                      f"> MAX_PORTFOLIO_RISK {MAX_PORTFOLIO_RISK * 100:.0f}%")
                continue

            qty = int((available_bp * actual_position) / analysis['price'])
            if qty <= 0:
                print(f"   → Skipped: computed quantity is zero")
                continue
            if qty > 0:
                vol_note = f" (vol adj: {vol_adj:.1f}x)" if vol_adj != 1.0 else ""
                print(f"   → Buying {qty} shares...{vol_note}")
                if place_order(symbol, qty, "buy"):
                    trades.append(symbol)
                    positions[symbol] = {"qty": qty, "avg_price": analysis['price'], "peak_price": analysis['price']}
                    print(f"   ✅ Bought {symbol}")

                    # Report the entry (symbol, qty, fill, and why it passed
                    # the gates) — see HEARTBEAT.md trade-reporting rule.
                    _tier = analysis.get('tier', '')
                    _reasons = ", ".join(analysis.get('reasons', []) or ['n/a'])
                    _announced = announce_trade(
                        f"🟢 *Entry - {symbol}*\n"
                        f"{qty} sh @ ${analysis['price']:.2f} · {s} ({c}%)"
                        f"{' · tier ' + str(_tier) if _tier else ''}\n"
                        f"Why: {_reasons}"
                    )
                    
                    # Record trade for learning. The journal row must carry
                    # the REAL fill price (what Alpaca charged), not the
                    # signal price the decision was made on — the journal
                    # is the source of truth for open-position P&L.
                    try:
                        _info = LAST_ORDER_INFO or {}
                        record_buy_journal_row(
                            symbol, qty, analysis['price'], s, c,
                            analysis.get('reasons', []),
                            fill_info=_info,
                            order_id=_info.get("order_id"),
                            announced=(_announced is not False),
                        )
                        print(f"   📚 Learning recorded")
                    except Exception as e:
                        print(f"   ⚠️ Learning record failed: {e}")

        elif s == "BUY" and c < optimal_conf:
            # Log filtered BUY signals (was previously silent — could not see why signals weren't firing)
            print(f"   🔇 {symbol} BUY filtered: conf={c} < threshold={optimal_conf} (regime={regime})")
            continue

    # Mean-reversion entries are evaluated once per cycle, after the normal
    # symbol scan.  The old block lived inside that scan and was therefore
    # re-evaluated for every symbol, bypassing several risk gates.
    execute_mean_reversion_entries(mr_signals, positions, account, portfolio,
                                   time_info, auto_blacklist, trades)
    # Persist per-position flags at the end of the symbol loop, while
    # `positions` is still in scope, so partial_taken / peak_price
    # survive the cycle boundary.
    save_position_state(positions)

    # Scan visibility: a silent blank scan is indistinguishable from "the
    # market had no signal", so always report how many symbols were analysed
    # and how many the volume gate held back.
    print(f"📊 Scanned {scanned_count}/{len(ALL_SYMBOLS)} symbols | volume gate: "
          f"{scanned_count - volume_rejected_count} pass, {volume_rejected_count} rejected")
    # Which baseline the gate actually used (a neutral fallback must be visible,
    # never silently hidden behind a pass).
    if volume_baselines:
        _bl_txt = ", ".join(f"{k}={v}" for k, v in sorted(volume_baselines.items()))
        print(f"📈 Volume baseline: same-time-of-day cumulative vs prior-session median ({_bl_txt})")

    # Summary
    print("\n" + "="*30)
    if trades:
        print(f"🎉 BOUGHT: {', '.join(trades)}")
    if exits:
        print(f"👋 SOLD: {', '.join(exits)}")
    if not trades and not exits:
        print("💤 No signals")
    
    # Show learning insights
    try:
        performance = analyze_performance()
        if performance.get("status") == "analyzed":
            print("\n🧠 Learning Insights:")
            print(f"   Win Rate: {performance.get('win_rate', 0):.1f}%")
            print(f"   Total P&L: ${performance.get('total_pnl', 0):.2f}")
            if performance.get("suggestions"):
                for suggestion in performance["suggestions"][:2]:
                    print(f"   💡 {suggestion['message']}")
    except Exception as e:
        pass

    print("✅ Done!")

    # Log
    try:
        with open(V7_JOURNAL_FILE, "a") as f:
            f.write(json.dumps({
                "time": datetime.now().isoformat(),
                "trades": trades,
                "exits": exits
            }) + "\n")
    except:
        pass


# === Single-instance guard (Fix 9 — 2026-10-23) ===
# ai.nova.trading-bot and ai.nova.realtime-trading BOTH exec this file.
# Two concurrent instances corrupt trades.log (duplicate/interleaved cycle
# stamps) and can double-place orders. An advisory lock makes a second
# instance exit cleanly instead of racing the first.
#
# NOTE: the guard must only run when this file is executed as a script.
# At module level it would kill any `import auto_trade` (walk_forward.py
# imports it) with SystemExit(0) whenever the bot is running.
def _acquire_single_instance_lock():
    """Return True if we may proceed (we are the only instance)."""
    try:
        import fcntl as _fcntl
    except ImportError:
        return True  # non-POSIX: skip guard rather than fail
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_trade.lock")
    fh = open(lock_path, "w")
    try:
        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except (OSError, IOError):
        fh.close()
        print("🔴 Another auto_trade.py instance is already running (lock held). Exiting cleanly — "
              "two instances must not trade the same account.")
        raise SystemExit(0)
    fh.write(str(os.getpid()))
    fh.flush()
    globals()['_LOCK_FH'] = fh  # keep alive for process lifetime
    return True


if __name__ == "__main__":
    _acquire_single_instance_lock()
    run_trading()
