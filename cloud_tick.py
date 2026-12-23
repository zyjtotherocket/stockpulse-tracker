"""Single-shot headless monitor entry point for GitHub Actions 24x7 cloud runs."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

from app.config import BASE_DIR
from app.database import Database
from app.scheduler import MonitorScheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Silence verbose HTTP client URL logs on cloud runners
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("stock_tracker.cloud")

SECRET_KEYS = {
    "telegram_bot_token",
    "telegram_chat_id",
    "wecom_webhook_url",
    "pushplus_token",
    "llm_api_key",
    "github_sync_token",
}


def load_portfolio_config() -> Dict[str, Any]:
    """Load portfolio & non-secret settings from PORTFOLIO_JSON env secret or portfolio.json."""
    env_json = os.getenv("PORTFOLIO_JSON", "").strip()
    if env_json:
        logger.info("Loading portfolio configuration from PORTFOLIO_JSON secret.")
        return json.loads(env_json)

    for candidate in (BASE_DIR / "portfolio.json", BASE_DIR / "portfolio.example.json"):
        if candidate.exists():
            logger.info("Loading portfolio configuration from %s", candidate.name)
            return json.loads(candidate.read_text(encoding="utf-8"))

    raise FileNotFoundError("Neither PORTFOLIO_JSON secret nor portfolio.json was found.")


def sync_portfolio_to_db(db: Database, config: Dict[str, Any]) -> int:
    """Sync watchlist & non-secret settings into SQLite while preserving alert_state & news history."""
    non_secret_settings = config.get("settings") or {}
    clean_settings = {
        k: v for k, v in non_secret_settings.items() if k not in SECRET_KEYS and v is not None
    }
    if clean_settings:
        db.update_settings(clean_settings)

    acct_cfg = config.get("account")
    if isinstance(acct_cfg, dict):
        db.update_portfolio_account(acct_cfg)

    desired = config.get("watchlist") or []
    desired_symbols = set()

    for item in desired:
        shares = item.get("shares")
        avg_cost = item.get("avg_cost")
        if shares is not None and float(shares) <= 0:
            shares = None
            avg_cost = None
        stock = db.add_stock(
            symbol=item["symbol"],
            market=item.get("market"),
            name=item.get("name", ""),
            keywords=item.get("keywords", ""),
            threshold_pct=item.get("threshold_pct"),
            shares=shares,
            avg_cost=avg_cost,
        )
        enabled = 1 if item.get("enabled", True) else 0
        # Explicitly overwrite shares/avg_cost so clearing a position in Dashboard clears it in cloud DB too
        db.update_stock(
            stock["symbol"],
            {"enabled": enabled, "shares": shares, "avg_cost": avg_cost},
        )
        desired_symbols.add(stock["symbol"])

    # Remove stocks no longer listed in portfolio config
    for existing in db.list_watchlist(enabled_only=False):
        if existing["symbol"] not in desired_symbols:
            db.remove_stock(existing["symbol"])

    return len(desired_symbols)


async def run_once(dry_run: bool = False, flush_digest: bool = False) -> None:
    db = Database()
    cfg = load_portfolio_config()
    count = sync_portfolio_to_db(db, cfg)

    settings = db.get_settings()
    logger.info(
        "Cloud tick started | stocks=%d | threshold=±%.1f%% | llm=%s (%s) | telegram=%s",
        count,
        settings.default_alert_threshold_pct,
        settings.llm_provider,
        settings.llm_model,
        "configured" if (settings.telegram_bot_token and settings.telegram_chat_id) else "missing",
    )

    if dry_run:
        logger.info("Dry-run mode enabled: skipping network fetch and notifications.")
        return

    scheduler = MonitorScheduler(db)
    price_res = await scheduler.refresh_prices(force=True)
    logger.info("Price check complete: %s", price_res)

    news_res = await scheduler.refresh_news(force=True)
    logger.info("News check complete: %s", news_res)

    if flush_digest:
        digest_res = await scheduler.flush_digest_now()
        logger.info("Manual digest flush complete: %s", digest_res)


def main() -> None:
    parser = argparse.ArgumentParser(description="StockPulse single-shot cloud runner")
    parser.add_argument("--dry-run", action="store_true", help="Validate config & DB sync without network calls")
    parser.add_argument("--flush-digest", action="store_true", help="Force flush queued moderate-impact news digest")
    args = parser.parse_args()
    asyncio.run(run_once(dry_run=args.dry_run, flush_digest=args.flush_digest))


if __name__ == "__main__":
    main()
