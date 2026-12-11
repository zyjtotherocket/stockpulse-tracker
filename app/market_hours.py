"""Market session and trading hours helpers for US (NYSE/NASDAQ) and Japan (TSE)."""

from __future__ import annotations

from datetime import datetime, time, timezone, timedelta
from typing import Dict

try:
    from zoneinfo import ZoneInfo

    US_TZ = ZoneInfo("America/New_York")
    JP_TZ = ZoneInfo("Asia/Tokyo")
except Exception:  # Fallback if tzdata missing
    US_TZ = timezone(timedelta(hours=-5))
    JP_TZ = timezone(timedelta(hours=9))


def normalize_symbol(symbol: str, market: str) -> str:
    """Normalize US or JP stock symbol (e.g. '7203' + 'JP' -> '7203.T')."""
    s = symbol.strip().upper()
    m = market.strip().upper()
    if m == "JP":
        if not s.endswith(".T") and s.replace(".", "").isalnum() and len(s) == 4:
            return f"{s}.T"
    return s


def infer_market(symbol: str) -> str:
    s = symbol.strip().upper()
    if s.endswith(".T") or (len(s) == 4 and s.isdigit()):
        return "JP"
    return "US"


def get_market_status(market: str, now_utc: datetime | None = None) -> Dict[str, object]:
    """Return session state for US or JP stock markets."""
    now_utc = now_utc or datetime.now(timezone.utc)
    m = market.upper()

    if m == "JP":
        local = now_utc.astimezone(JP_TZ)
        wd = local.weekday()
        t = local.time()
        # TSE trading hours: 09:00-11:30 (morning), 12:30-15:30 (afternoon, extended since Nov 2024)
        is_weekday = wd < 5
        in_morning = time(9, 0) <= t <= time(11, 30)
        in_afternoon = time(12, 30) <= t <= time(15, 30)
        in_lunch = time(11, 30) < t < time(12, 30)

        if is_weekday and (in_morning or in_afternoon):
            state = "REGULAR"
            label = "交易中"
            is_open = True
        elif is_weekday and in_lunch:
            state = "LUNCH"
            label = "午间休市"
            is_open = True  # Keep monitoring gently across lunch break
        else:
            state = "CLOSED"
            label = "已休市"
            is_open = False

        return {
            "market": "JP",
            "state": state,
            "label": label,
            "is_open": is_open,
            "local_time": local.strftime("%Y-%m-%d %H:%M JST"),
            "trading_date": local.strftime("%Y-%m-%d"),
        }

    # US Market (America/New_York)
    local = now_utc.astimezone(US_TZ)
    wd = local.weekday()
    t = local.time()
    is_weekday = wd < 5

    if is_weekday and time(9, 30) <= t <= time(16, 0):
        state = "REGULAR"
        label = "盘中交易"
        is_open = True
    elif is_weekday and time(4, 0) <= t < time(9, 30):
        state = "PRE"
        label = "盘前交易"
        is_open = True
    elif is_weekday and time(16, 0) < t <= time(20, 0):
        state = "POST"
        label = "盘后交易"
        is_open = True
    else:
        state = "CLOSED"
        label = "已休市"
        is_open = False

    return {
        "market": "US",
        "state": state,
        "label": label,
        "is_open": is_open,
        "local_time": local.strftime("%Y-%m-%d %H:%M ET"),
        "trading_date": local.strftime("%Y-%m-%d"),
    }


def get_all_market_statuses(now_utc: datetime | None = None) -> Dict[str, Dict[str, object]]:
    return {
        "US": get_market_status("US", now_utc),
        "JP": get_market_status("JP", now_utc),
    }
