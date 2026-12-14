"""Stepped intraday ±3% price alert engine with anti-spam and daily reset."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.config import AppSettings
from app.database import Database
from app.market_hours import get_market_status


@dataclass
class PriceAlertDecision:
    should_alert: bool
    symbol: str
    direction: str  # "UP" | "DOWN" | "NONE"
    level: int
    threshold_pct: float
    change_pct: float
    trading_date: str
    reason: str


def compute_alert_level(change_pct: float, threshold_pct: float, step_pct: float) -> int:
    """
    Map intraday % change to a signed stepped level:
      - |pct| < threshold          -> 0
      - +3.0% .. +5.99% (thr=3,s=3)-> +1
      - +6.0% .. +8.99%            -> +2
      - -3.0% .. -5.99%            -> -1
      - -6.0% .. -8.99%            -> -2
    """
    abs_pct = abs(change_pct)
    if abs_pct < threshold_pct:
        return 0
    step = max(0.5, step_pct)
    magnitude = 1 + int(math.floor((abs_pct - threshold_pct) / step))
    return magnitude if change_pct > 0 else -magnitude


def evaluate_price_alert(
    db: Database,
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    settings: AppSettings,
    now_utc: Optional[datetime] = None,
) -> PriceAlertDecision:
    """Decide whether a stock's price move warrants sending an alert."""
    now_utc = now_utc or datetime.now(timezone.utc)
    symbol = stock["symbol"]
    market = stock["market"]
    change_pct = float(quote.get("change_pct") or 0.0)

    threshold_pct = (
        float(stock["threshold_pct"])
        if stock.get("threshold_pct") is not None
        else settings.default_alert_threshold_pct
    )
    level = compute_alert_level(change_pct, threshold_pct, settings.alert_step_pct)
    direction = "UP" if level > 0 else ("DOWN" if level < 0 else "NONE")

    market_status = get_market_status(market, now_utc)
    today_date = str(market_status["trading_date"])
    trading_date = str(quote.get("quote_trading_date") or today_date)

    # Guard: never alert on a stale quote from a prior trading day (e.g. Friday's close fetched on Monday wake-up)
    if trading_date < today_date:
        return PriceAlertDecision(
            should_alert=False,
            symbol=symbol,
            direction="NONE",
            level=0,
            threshold_pct=threshold_pct,
            change_pct=change_pct,
            trading_date=trading_date,
            reason=f"行情数据仍为旧交易日({trading_date})，跳过防误报",
        )

    if level == 0:
        return PriceAlertDecision(
            should_alert=False,
            symbol=symbol,
            direction="NONE",
            level=0,
            threshold_pct=threshold_pct,
            change_pct=change_pct,
            trading_date=trading_date,
            reason="未达到涨跌幅阈值",
        )

    prev_state = db.get_alert_state(symbol)

    # New trading day -> eligible for first alert
    if not prev_state or prev_state["trading_date"] != trading_date:
        return PriceAlertDecision(
            should_alert=True,
            symbol=symbol,
            direction=direction,
            level=level,
            threshold_pct=threshold_pct,
            change_pct=change_pct,
            trading_date=trading_date,
            reason=f"当日首次突破 {'+' if level > 0 else '-'}{threshold_pct:.1f}%",
        )

    last_level = int(prev_state["last_level"])

    # Direction reversal (e.g., surged +3% earlier, now dropped -3%)
    if level * last_level < 0:
        return PriceAlertDecision(
            should_alert=True,
            symbol=symbol,
            direction=direction,
            level=level,
            threshold_pct=threshold_pct,
            change_pct=change_pct,
            trading_date=trading_date,
            reason="日内方向反转并突破阈值",
        )

    # Escalation to a higher magnitude step (e.g. +3% -> +6%)
    if abs(level) > abs(last_level):
        milestone = threshold_pct + (abs(level) - 1) * settings.alert_step_pct
        return PriceAlertDecision(
            should_alert=True,
            symbol=symbol,
            direction=direction,
            level=level,
            threshold_pct=threshold_pct,
            change_pct=change_pct,
            trading_date=trading_date,
            reason=f"波动继续扩大，突破 {'+' if level > 0 else '-'}{milestone:.1f}%",
        )

    return PriceAlertDecision(
        should_alert=False,
        symbol=symbol,
        direction=direction,
        level=level,
        threshold_pct=threshold_pct,
        change_pct=change_pct,
        trading_date=trading_date,
        reason="已提醒过当前涨跌幅阶梯，防刷屏静默中",
    )


def commit_price_alert_state(
    db: Database,
    decision: PriceAlertDecision,
    now_utc: Optional[datetime] = None,
) -> None:
    """Persist alert state ONLY after notification delivery succeeds."""
    now_utc = now_utc or datetime.now(timezone.utc)
    db.upsert_alert_state(
        decision.symbol,
        decision.trading_date,
        decision.level,
        decision.change_pct,
        now_utc.isoformat(),
    )
