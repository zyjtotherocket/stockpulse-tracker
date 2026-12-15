"""Single-shot daily 20:00 JST Opportunity Discovery & Rotation Report runner for GitHub Actions."""

from __future__ import annotations

import asyncio
import logging

from app.database import Database
from app.scheduler import MonitorScheduler
from cloud_tick import load_portfolio_config, sync_portfolio_to_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("stock_tracker.cloud_opp")


async def run_daily_opportunity() -> None:
    db = Database()
    cfg = load_portfolio_config()
    sync_portfolio_to_db(db, cfg)

    scheduler = MonitorScheduler(db)
    # Refresh current portfolio quotes + FX first so portfolio weights are accurate for rotation advice
    await scheduler.refresh_prices(force=True)
    res = await scheduler.run_opportunity_report(push_telegram=True)
    report = res.get("report") or {}
    picks = [p.get("symbol") for p in (report.get("opportunities") or [])]
    logger.info(
        "Daily opportunity report done | picks=%s | used_llm=%s | delivered=%s (%s)",
        picks,
        report.get("used_llm"),
        res.get("delivered"),
        res.get("delivery_detail"),
    )


if __name__ == "__main__":
    asyncio.run(run_daily_opportunity())
