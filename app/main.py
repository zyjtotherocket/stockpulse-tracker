"""FastAPI application serving the local Web Dashboard and REST API."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.cloud_sync import get_cloud_sync_status, sync_to_github_cloud
from app.database import Database
from app.health_guard import get_cached_health_report, run_self_check
from app.market_hours import JP_TZ, get_all_market_statuses
from app.notifier import detect_telegram_chat_id, dispatch_notification, format_price_alert_html
from app.price_analyzer import generate_rapid_price_analysis
from app.price_fetcher import fetch_all_quotes, fetch_all_sparklines
from app.scheduler import MonitorScheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class AddStockRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=16)
    market: Optional[str] = Field(default=None, description="US or JP")
    name: str = Field(default="", max_length=80)
    keywords: str = Field(default="", max_length=200)
    threshold_pct: Optional[float] = Field(default=None, ge=0.5, le=50.0)
    shares: Optional[float] = Field(default=None, ge=0.0)
    avg_cost: Optional[float] = Field(default=None, ge=0.0)
    deduct_cash: bool = Field(default=False, description="Deduct shares*avg_cost from available cash on add")


class UpdateStockRequest(BaseModel):
    name: Optional[str] = None
    keywords: Optional[str] = None
    threshold_pct: Optional[float] = None
    shares: Optional[float] = None
    avg_cost: Optional[float] = None
    enabled: Optional[int] = None
    clear_threshold: bool = False
    clear_position: bool = False


class UpdateSettingsRequest(BaseModel):
    price_refresh_seconds: Optional[int] = None
    live_refresh_seconds: Optional[int] = None
    news_refresh_seconds: Optional[int] = None
    default_alert_threshold_pct: Optional[float] = None
    alert_step_pct: Optional[float] = None
    alert_cooldown_minutes: Optional[int] = None
    market_hours_only: Optional[bool] = None
    include_extended_hours: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    wecom_webhook_url: Optional[str] = None
    pushplus_token: Optional[str] = None
    news_min_score: Optional[int] = None
    news_immediate_score: Optional[int] = None
    news_prefilter_score: Optional[int] = None
    news_max_age_hours: Optional[int] = None
    news_digest_interval_minutes: Optional[int] = None
    llm_provider: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    llm_base_url: Optional[str] = None
    opportunity_report_enabled: Optional[bool] = None
    opportunity_report_hour_jst: Optional[int] = None
    github_sync_repo: Optional[str] = None
    github_sync_token: Optional[str] = None


class DetectTelegramRequest(BaseModel):
    bot_token: Optional[str] = None


class UpdateAccountRequest(BaseModel):
    cash_usd: Optional[float] = None
    cash_jpy: Optional[float] = None
    realized_pnl_usd: Optional[float] = None
    realized_pnl_jpy: Optional[float] = None
    net_deposit_usd: Optional[float] = None
    net_deposit_jpy: Optional[float] = None
    clear_net_deposit: bool = False


class RecordTradeRequest(BaseModel):
    tx_type: str = Field(..., description="BUY or SELL")
    symbol: str = Field(..., min_length=1, max_length=16)
    market: Optional[str] = None
    name: str = Field(default="", max_length=80)
    shares: float = Field(..., gt=0.0)
    price: float = Field(..., ge=0.0)
    fee: float = Field(default=0.0, ge=0.0)
    adjust_cash: bool = True
    note: str = Field(default="", max_length=200)
    tx_date: Optional[str] = None


class RecordCashflowRequest(BaseModel):
    tx_type: str = Field(..., description="DEPOSIT, WITHDRAW, or DIVIDEND")
    currency: str = Field(default="USD", description="USD or JPY")
    amount: float = Field(..., gt=0.0)
    symbol: Optional[str] = None
    note: str = Field(default="", max_length=200)
    tx_date: Optional[str] = None


def create_app(db_path: Optional[Path] = None, start_scheduler: bool = True) -> FastAPI:
    db = Database(db_path) if db_path else Database()
    scheduler = MonitorScheduler(db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler:
            scheduler.start()
        try:
            yield
        finally:
            if start_scheduler:
                await scheduler.stop()

    app = FastAPI(title="StockPulse 美股/日股实时追踪器", version="1.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.scheduler = scheduler

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    last_snapshot_ts = [0.0]

    def _build_dashboard_payload(force_snapshot: bool = False) -> Dict[str, Any]:
        settings = db.get_settings()
        watchlist = db.list_watchlist(enabled_only=False)
        alerts = db.list_alerts(limit=15)
        news_pushed = db.list_news(limit=10, pushed_only=True)
        acct = db.get_portfolio_account()

        # Live USD/JPY FX rate for unified multi-currency total assets & position weights
        try:
            usdjpy = float(db.get_meta("usdjpy_rate", "155.0") or 155.0)
            if usdjpy <= 50:
                usdjpy = 155.0
        except ValueError:
            usdjpy = 155.0

        # Compute per-stock and currency-grouped portfolio P&L + 5D sparkline points + allocation %
        pnl_by_currency: Dict[str, Dict[str, float]] = {}
        stock_value_usd = 0.0
        us_value_usd = 0.0
        jp_value_usd = 0.0
        total_cost_usd = 0.0
        unrealized_pnl_usd = 0.0
        today_pnl_usd = 0.0
        today_pnl_by_currency: Dict[str, float] = {"USD": 0.0, "JPY": 0.0}

        for w in watchlist:
            # Parse cached 5D sparkline and append live current price so the rightmost tip ticks live
            pts: list[float] = []
            raw_sp = w.pop("sparkline_json", None)
            if raw_sp:
                try:
                    pts = [float(x) for x in json.loads(raw_sp) if x is not None]
                except Exception:
                    pts = []
            price = w.get("price")
            if price is not None and pts:
                if abs(float(price) - pts[-1]) > 1e-6:
                    pts.append(round(float(price), 4))
            w["sparkline_5d"] = pts
            if len(pts) >= 2 and pts[0]:
                w["change_5d_pct"] = round(((pts[-1] - pts[0]) / pts[0]) * 100.0, 2)
            else:
                w["change_5d_pct"] = None

            shares = w.get("shares")
            avg_cost = w.get("avg_cost")
            cur = w.get("currency") or ("JPY" if w["market"] == "JP" else "USD")
            if shares and float(shares) > 0 and price is not None:
                sh_f = float(shares)
                px_f = float(price)
                mkt_val = sh_f * px_f
                mkt_val_usd = (mkt_val / usdjpy) if cur == "JPY" else mkt_val
                w["market_value"] = round(mkt_val, 2)
                w["market_value_usd"] = round(mkt_val_usd, 2)
                stock_value_usd += mkt_val_usd
                if cur == "JPY":
                    jp_value_usd += mkt_val_usd
                else:
                    us_value_usd += mkt_val_usd

                prev_c = w.get("previous_close")
                if prev_c is not None:
                    day_delta = (px_f - float(prev_c)) * sh_f
                    w["today_pnl"] = round(day_delta, 2)
                    today_pnl_by_currency[cur] = round(today_pnl_by_currency.get(cur, 0.0) + day_delta, 2)
                    today_pnl_usd += (day_delta / usdjpy) if cur == "JPY" else day_delta
                else:
                    w["today_pnl"] = None

                if avg_cost:
                    cost_val = sh_f * float(avg_cost)
                    cost_val_usd = (cost_val / usdjpy) if cur == "JPY" else cost_val
                    total_cost_usd += cost_val_usd
                    pnl_val = mkt_val - cost_val
                    pnl_val_usd = (pnl_val / usdjpy) if cur == "JPY" else pnl_val
                    unrealized_pnl_usd += pnl_val_usd
                    pnl_pct = (pnl_val / cost_val) * 100.0 if cost_val else 0.0
                    w["cost_value"] = round(cost_val, 2)
                    w["unrealized_pnl"] = round(pnl_val, 2)
                    w["unrealized_pnl_pct"] = round(pnl_pct, 2)
                    bucket = pnl_by_currency.setdefault(cur, {"cost": 0.0, "value": 0.0, "pnl": 0.0})
                    bucket["cost"] = round(bucket["cost"] + cost_val, 2)
                    bucket["value"] = round(bucket["value"] + mkt_val, 2)
                    bucket["pnl"] = round(bucket["pnl"] + pnl_val, 2)
                else:
                    w["cost_value"] = None
                    w["unrealized_pnl"] = None
                    w["unrealized_pnl_pct"] = None
            else:
                w["market_value"] = None
                w["market_value_usd"] = None
                w["cost_value"] = None
                w["unrealized_pnl"] = None
                w["unrealized_pnl_pct"] = None
                w["today_pnl"] = None

        # Multi-currency cash + total assets (Securities + Cash) like a real brokerage account
        cash_usd = float(acct.get("cash_usd") or 0.0)
        cash_jpy = float(acct.get("cash_jpy") or 0.0)
        total_cash_usd = cash_usd + (cash_jpy / usdjpy)
        total_assets_usd = stock_value_usd + total_cash_usd

        # Assign unified portfolio allocation % to each holding (denominator = Total Assets incl. cash)
        for w in watchlist:
            mv_usd = w.get("market_value_usd")
            if mv_usd is not None and total_assets_usd > 0:
                w["position_weight_pct"] = round((mv_usd / total_assets_usd) * 100.0, 2)
            else:
                w["position_weight_pct"] = None

        for bucket in pnl_by_currency.values():
            bucket["pnl_pct"] = round((bucket["pnl"] / bucket["cost"]) * 100.0, 2) if bucket["cost"] else 0.0

        realized_pnl_usd = float(acct.get("realized_pnl_usd") or 0.0)
        realized_pnl_jpy = float(acct.get("realized_pnl_jpy") or 0.0)
        realized_pnl_total_usd = realized_pnl_usd + (realized_pnl_jpy / usdjpy)

        net_dep_usd = acct.get("net_deposit_usd")
        net_dep_jpy = acct.get("net_deposit_jpy")
        has_explicit_deposit = (net_dep_usd is not None) or (net_dep_jpy is not None)
        if has_explicit_deposit:
            net_invested_usd = float(net_dep_usd or 0.0) + (float(net_dep_jpy or 0.0) / usdjpy)
            total_pnl_usd = total_assets_usd - net_invested_usd
        else:
            total_pnl_usd = unrealized_pnl_usd + realized_pnl_total_usd
            net_invested_usd = max(0.0, total_assets_usd - total_pnl_usd)

        total_pnl_pct = (total_pnl_usd / net_invested_usd) * 100.0 if net_invested_usd > 0 else 0.0
        prev_assets_usd = total_assets_usd - today_pnl_usd
        today_pnl_pct = (today_pnl_usd / prev_assets_usd) * 100.0 if prev_assets_usd > 0 else 0.0

        cash_weight_pct = round((total_cash_usd / total_assets_usd) * 100.0, 2) if total_assets_usd > 0 else 0.0
        us_weight_pct = round((us_value_usd / total_assets_usd) * 100.0, 2) if total_assets_usd > 0 else 0.0
        jp_weight_pct = round((jp_value_usd / total_assets_usd) * 100.0, 2) if total_assets_usd > 0 else 0.0
        stock_weight_pct = round((stock_value_usd / total_assets_usd) * 100.0, 2) if total_assets_usd > 0 else 0.0

        # Persist daily equity snapshot (throttled to <=1 write/60s during live SSE)
        now_mono = time.monotonic()
        if total_assets_usd > 0 and (force_snapshot or (now_mono - last_snapshot_ts[0]) >= 60.0):
            try:
                snap_date = datetime.now(JP_TZ).strftime("%Y-%m-%d")
                db.upsert_equity_snapshot(
                    snapshot_date=snap_date,
                    total_assets_usd=total_assets_usd,
                    stock_value_usd=stock_value_usd,
                    cash_value_usd=total_cash_usd,
                    total_pnl_usd=total_pnl_usd,
                    total_pnl_pct=total_pnl_pct,
                    usdjpy_rate=usdjpy,
                )
                last_snapshot_ts[0] = now_mono
            except Exception:
                pass

        return {
            "watchlist": watchlist,
            "markets": get_all_market_statuses(),
            "scheduler": scheduler.status(),
            "account": {
                "cash_usd": round(cash_usd, 2),
                "cash_jpy": round(cash_jpy, 0),
                "total_cash_usd": round(total_cash_usd, 2),
                "realized_pnl_usd": round(realized_pnl_usd, 2),
                "realized_pnl_jpy": round(realized_pnl_jpy, 0),
                "realized_pnl_total_usd": round(realized_pnl_total_usd, 2),
                "net_deposit_usd": net_dep_usd,
                "net_deposit_jpy": net_dep_jpy,
                "has_explicit_deposit": has_explicit_deposit,
                "net_invested_usd": round(net_invested_usd, 2),
            },
            "summary": {
                "total_stocks": len(watchlist),
                "us_count": sum(1 for w in watchlist if w["market"] == "US"),
                "jp_count": sum(1 for w in watchlist if w["market"] == "JP"),
                "alert_threshold_pct": settings.default_alert_threshold_pct,
                "telegram_configured": bool(settings.telegram_bot_token and settings.telegram_chat_id),
                "llm_active": settings.llm_provider in {"gemini", "openai"} and bool(settings.llm_api_key),
                "llm_provider": settings.llm_provider,
                "recent_alerts_count": len(alerts),
                "recent_pushed_news_count": len(news_pushed),
                "portfolio_by_currency": pnl_by_currency,
                "today_pnl_by_currency": today_pnl_by_currency,
                "usdjpy_rate": usdjpy,
                "stock_value_usd": round(stock_value_usd, 2),
                "us_value_usd": round(us_value_usd, 2),
                "jp_value_usd": round(jp_value_usd, 2),
                "total_cash_usd": round(total_cash_usd, 2),
                "total_assets_usd": round(total_assets_usd, 2),
                "total_assets_jpy": round(total_assets_usd * usdjpy, 0),
                "total_cost_usd": round(total_cost_usd, 2),
                "net_invested_usd": round(net_invested_usd, 2),
                "unrealized_pnl_usd": round(unrealized_pnl_usd, 2),
                "realized_pnl_usd": round(realized_pnl_total_usd, 2),
                "total_pnl_usd": round(total_pnl_usd, 2),
                "total_pnl_pct": round(total_pnl_pct, 2),
                "today_pnl_usd": round(today_pnl_usd, 2),
                "today_pnl_pct": round(today_pnl_pct, 2),
                "stock_weight_pct": stock_weight_pct,
                "us_weight_pct": us_weight_pct,
                "jp_weight_pct": jp_weight_pct,
                "cash_weight_pct": cash_weight_pct,
                "cloud_sync": get_cloud_sync_status(db),
                "health": get_cached_health_report(db),
            },
        }

    @app.get("/api/dashboard")
    async def get_dashboard() -> Dict[str, Any]:
        return _build_dashboard_payload()

    @app.get("/api/stream/prices")
    async def stream_live_prices(request: Request):
        """Real-time SSE stream pushing live price & P&L updates every ~3s while dashboard is open."""
        queue = scheduler.add_live_subscriber()

        async def event_generator():
            try:
                # Push immediate snapshot right on connect
                initial = json.dumps(_build_dashboard_payload(), ensure_ascii=False)
                yield f"data: {initial}\n\n"

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        await asyncio.wait_for(queue.get(), timeout=15.0)
                        payload = json.dumps(_build_dashboard_payload(), ensure_ascii=False)
                        yield f"data: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                scheduler.remove_live_subscriber(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/watchlist")
    async def list_watchlist():
        return {"items": db.list_watchlist(enabled_only=False)}

    @app.post("/api/watchlist")
    async def add_stock(req: AddStockRequest):
        shares = req.shares
        avg_cost = req.avg_cost
        if shares is not None and shares <= 0:
            shares = None
            avg_cost = None

        if req.deduct_cash and shares and avg_cost is not None:
            # First ensure metadata (name/keywords/threshold) is saved, then execute atomic BUY to deduct cash
            base_stock = db.add_stock(
                symbol=req.symbol,
                market=req.market,
                name=req.name,
                keywords=req.keywords,
                threshold_pct=req.threshold_pct,
                shares=None,
                avg_cost=None,
            )
            trade_res = db.record_trade(
                tx_type="BUY",
                symbol=base_stock["symbol"],
                market=base_stock["market"],
                name=req.name,
                shares=shares,
                price=avg_cost,
                fee=0.0,
                adjust_cash=True,
                note="添加新标的并扣减空仓资金",
            )
            stock = trade_res["stock"] or base_stock
        else:
            stock = db.add_stock(
                symbol=req.symbol,
                market=req.market,
                name=req.name,
                keywords=req.keywords,
                threshold_pct=req.threshold_pct,
                shares=shares,
                avg_cost=avg_cost,
            )
        # Try fetching an immediate initial quote + 5D sparkline (non-fatal if offline)
        try:
            settings = db.get_settings()
            quotes = await fetch_all_quotes(
                [stock], include_extended_hours=settings.include_extended_hours
            )
            if stock["symbol"] in quotes:
                db.upsert_quote(quotes[stock["symbol"]])
            sp = await fetch_all_sparklines([stock])
            if stock["symbol"] in sp:
                db.upsert_sparkline(stock["symbol"], sp[stock["symbol"]])
        except Exception:
            pass
        _build_dashboard_payload(force_snapshot=True)
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, "stock": stock, "cloud_sync": cloud_sync}

    @app.patch("/api/watchlist/{symbol}")
    async def update_stock(symbol: str, req: UpdateStockRequest):
        updates: Dict[str, Any] = {}
        if req.name is not None:
            updates["name"] = req.name.strip()
        if req.keywords is not None:
            updates["keywords"] = req.keywords.strip()
        if req.enabled is not None:
            updates["enabled"] = 1 if req.enabled else 0
        if req.clear_threshold:
            updates["threshold_pct"] = None
        elif req.threshold_pct is not None:
            updates["threshold_pct"] = req.threshold_pct
        if req.clear_position or (req.shares is not None and req.shares <= 0):
            updates["shares"] = None
            updates["avg_cost"] = None
        else:
            if req.shares is not None:
                updates["shares"] = req.shares
            if req.avg_cost is not None:
                updates["avg_cost"] = req.avg_cost

        updated = db.update_stock(symbol, updates)
        if not updated:
            raise HTTPException(status_code=404, detail=f"未找到股票 {symbol}")
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, "stock": updated, "cloud_sync": cloud_sync}

    @app.delete("/api/watchlist/{symbol}")
    async def remove_stock(symbol: str):
        deleted = db.remove_stock(symbol)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"未找到股票 {symbol}")
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, "symbol": symbol.upper(), "cloud_sync": cloud_sync}

    @app.post("/api/watchlist/{symbol}/analyze")
    async def analyze_stock_now(symbol: str, push_telegram: bool = Query(default=False)):
        norm = symbol.strip().upper()
        matches = [w for w in db.list_watchlist(enabled_only=False) if w["symbol"] == norm]
        if not matches:
            raise HTTPException(status_code=404, detail=f"未找到股票 {symbol}")
        stock = matches[0]
        settings = db.get_settings()

        quotes = await fetch_all_quotes([stock], include_extended_hours=settings.include_extended_hours)
        quote = quotes.get(norm)
        if quote:
            db.upsert_quote(quote)
        else:
            quote = {
                "symbol": norm,
                "price": stock.get("price"),
                "previous_close": stock.get("previous_close"),
                "change_pct": stock.get("change_pct") or 0.0,
                "currency": stock.get("currency") or ("JPY" if stock["market"] == "JP" else "USD"),
                "day_high": stock.get("day_high"),
                "day_low": stock.get("day_low"),
                "market_state": stock.get("market_state") or "UNKNOWN",
            }

        analysis = await generate_rapid_price_analysis(
            db, settings, stock, quote, reason="手动触发即时快速分析"
        )
        delivery = None
        if push_telegram:
            title, html_msg = format_price_alert_html(
                stock, quote, "手动触发即时快速分析", analysis=analysis
            )
            ok, detail = await dispatch_notification(settings, title, html_msg)
            db.record_alert(
                alert_type="PRICE",
                symbol=norm,
                title=title,
                message=html_msg,
                change_pct=quote.get("change_pct"),
                delivered=ok,
                delivery_detail=detail,
            )
            delivery = {"ok": ok, "detail": detail}

        return {"ok": True, "symbol": norm, "quote": quote, "analysis": analysis, "delivery": delivery}

    @app.post("/api/refresh/prices")
    async def trigger_price_refresh():
        res = await scheduler.refresh_prices(force=True)
        return {"ok": True, **res}

    @app.post("/api/refresh/news")
    async def trigger_news_refresh():
        res = await scheduler.refresh_news(force=True)
        return {"ok": True, **res}

    @app.post("/api/news/flush-digest")
    async def flush_news_digest():
        return await scheduler.flush_digest_now()

    @app.get("/api/opportunities")
    async def list_opportunities(limit: int = Query(default=14, ge=1, le=50)):
        items = db.list_opportunity_reports(limit=limit)
        return {"items": items, "latest": items[0] if items else None}

    @app.post("/api/opportunities/generate")
    async def generate_opportunity_now(push_telegram: bool = Query(default=False)):
        return await scheduler.run_opportunity_report(push_telegram=push_telegram)

    @app.get("/api/news")
    async def list_news(
        pushed_only: bool = Query(default=False),
        symbol: Optional[str] = Query(default=None),
        limit: int = Query(default=80, ge=1, le=200),
    ):
        return {"items": db.list_news(limit=limit, pushed_only=pushed_only, symbol=symbol)}

    @app.get("/api/alerts")
    async def list_alerts(limit: int = Query(default=80, ge=1, le=200)):
        return {"items": db.list_alerts(limit=limit)}

    @app.get("/api/settings")
    async def get_settings():
        return db.get_settings().to_dict()

    @app.put("/api/settings")
    async def put_settings(req: UpdateSettingsRequest):
        payload = {k: v for k, v in req.model_dump().items() if v is not None}
        updated = db.update_settings(payload)
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=True)
        return {"ok": True, "settings": updated.to_dict(), "cloud_sync": cloud_sync}

    @app.post("/api/cloud/sync")
    async def trigger_cloud_sync():
        return await sync_to_github_cloud(db, sync_secrets=True)

    @app.get("/api/health/self-check")
    async def get_health_status():
        return get_cached_health_report(db)

    @app.post("/api/health/self-check")
    async def trigger_health_self_check(auto_heal: bool = Query(default=True)):
        return await run_self_check(db, auto_heal=auto_heal, notify_on_persistent_error=False)

    # ---------------- Brokerage Asset Center & Paper-Trading Ledger ----------------
    @app.get("/api/portfolio/overview")
    async def get_portfolio_overview(limit: int = Query(default=100, ge=1, le=300)):
        dash = _build_dashboard_payload(force_snapshot=True)
        return {
            "account": dash["account"],
            "summary": dash["summary"],
            "watchlist": dash["watchlist"],
            "transactions": db.list_transactions(limit=limit),
            "equity_snapshots": db.list_equity_snapshots(limit=90),
        }

    @app.put("/api/portfolio/account")
    async def put_portfolio_account(req: UpdateAccountRequest):
        updates: Dict[str, Any] = {}
        if req.cash_usd is not None:
            updates["cash_usd"] = round(req.cash_usd, 2)
        if req.cash_jpy is not None:
            updates["cash_jpy"] = round(req.cash_jpy, 0)
        if req.realized_pnl_usd is not None:
            updates["realized_pnl_usd"] = round(req.realized_pnl_usd, 2)
        if req.realized_pnl_jpy is not None:
            updates["realized_pnl_jpy"] = round(req.realized_pnl_jpy, 0)
        if req.clear_net_deposit:
            updates["net_deposit_usd"] = None
            updates["net_deposit_jpy"] = None
        else:
            if req.net_deposit_usd is not None:
                updates["net_deposit_usd"] = round(req.net_deposit_usd, 2)
            if req.net_deposit_jpy is not None:
                updates["net_deposit_jpy"] = round(req.net_deposit_jpy, 0)

        acct = db.update_portfolio_account(updates)
        _build_dashboard_payload(force_snapshot=True)
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, "account": acct, "cloud_sync": cloud_sync}

    @app.post("/api/portfolio/trade")
    async def post_portfolio_trade(req: RecordTradeRequest):
        try:
            res = db.record_trade(
                tx_type=req.tx_type,
                symbol=req.symbol,
                shares=req.shares,
                price=req.price,
                fee=req.fee,
                market=req.market,
                name=req.name,
                adjust_cash=req.adjust_cash,
                note=req.note,
                tx_date=req.tx_date,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        # Fetch quote/sparkline if newly added stock via BUY
        stock = res.get("stock")
        if stock and req.tx_type.upper() == "BUY":
            try:
                settings = db.get_settings()
                quotes = await fetch_all_quotes(
                    [stock], include_extended_hours=settings.include_extended_hours
                )
                if stock["symbol"] in quotes:
                    db.upsert_quote(quotes[stock["symbol"]])
                sp = await fetch_all_sparklines([stock])
                if stock["symbol"] in sp:
                    db.upsert_sparkline(stock["symbol"], sp[stock["symbol"]])
            except Exception:
                pass

        _build_dashboard_payload(force_snapshot=True)
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, **res, "cloud_sync": cloud_sync}

    @app.post("/api/portfolio/cashflow")
    async def post_portfolio_cashflow(req: RecordCashflowRequest):
        try:
            res = db.record_cashflow(
                tx_type=req.tx_type,
                currency=req.currency,
                amount=req.amount,
                symbol=req.symbol,
                note=req.note,
                tx_date=req.tx_date,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        _build_dashboard_payload(force_snapshot=True)
        cloud_sync = await sync_to_github_cloud(db, sync_secrets=False)
        return {"ok": True, **res, "cloud_sync": cloud_sync}

    @app.delete("/api/portfolio/transactions/{tx_id}")
    async def remove_transaction(tx_id: int):
        ok = db.delete_transaction(tx_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到该笔流水记录")
        return {"ok": True, "id": tx_id}

    @app.post("/api/notify/test")
    async def send_test_notification():
        settings = db.get_settings()
        title = "✅ StockPulse 推送测试成功"
        html_msg = (
            "<b>✅ StockPulse 实时追踪器推送测试成功</b>\n"
            f"当前刷新频率：每 <b>{settings.price_refresh_seconds}</b> 秒\n"
            f"默认异动阈值：<b>±{settings.default_alert_threshold_pct:.1f}%</b>\n"
            f"新闻精筛模式：<b>{'混合 AI (' + settings.llm_provider + ')' if settings.llm_provider != 'none' and settings.llm_api_key else '高质量本地规则'}</b>"
        )
        ok, detail = await dispatch_notification(settings, title, html_msg)
        db.record_alert(
            alert_type="TEST",
            symbol="SYSTEM",
            title=title,
            message=html_msg,
            delivered=ok,
            delivery_detail=detail,
        )
        return {"ok": ok, "detail": detail}

    @app.post("/api/telegram/detect-chat")
    async def detect_chat(req: DetectTelegramRequest):
        token = (req.bot_token or db.get_settings().telegram_bot_token).strip()
        ok, chat_id, msg = await detect_telegram_chat_id(token)
        if ok and chat_id:
            db.update_settings({"telegram_bot_token": token, "telegram_chat_id": chat_id})
        return {"ok": ok, "chat_id": chat_id, "detail": msg}

    return app


app = create_app()
