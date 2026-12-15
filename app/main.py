"""FastAPI application serving the local Web Dashboard and REST API."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.database import Database
from app.market_hours import get_all_market_statuses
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


class DetectTelegramRequest(BaseModel):
    bot_token: Optional[str] = None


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

    def _build_dashboard_payload() -> Dict[str, Any]:
        settings = db.get_settings()
        watchlist = db.list_watchlist(enabled_only=False)
        alerts = db.list_alerts(limit=15)
        news_pushed = db.list_news(limit=10, pushed_only=True)

        # Live USD/JPY FX rate for unified multi-currency total assets & position weights
        try:
            usdjpy = float(db.get_meta("usdjpy_rate", "155.0") or 155.0)
            if usdjpy <= 50:
                usdjpy = 155.0
        except ValueError:
            usdjpy = 155.0

        # Compute per-stock and currency-grouped portfolio P&L + 5D sparkline points + allocation %
        pnl_by_currency: Dict[str, Dict[str, float]] = {}
        total_assets_usd = 0.0
        total_cost_usd = 0.0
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
            if shares and price is not None:
                mkt_val = float(shares) * float(price)
                mkt_val_usd = (mkt_val / usdjpy) if cur == "JPY" else mkt_val
                w["market_value"] = round(mkt_val, 2)
                w["market_value_usd"] = round(mkt_val_usd, 2)
                total_assets_usd += mkt_val_usd

                if avg_cost:
                    cost_val = float(shares) * float(avg_cost)
                    cost_val_usd = (cost_val / usdjpy) if cur == "JPY" else cost_val
                    total_cost_usd += cost_val_usd
                    pnl_val = mkt_val - cost_val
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

        # Assign unified portfolio allocation % to each holding
        for w in watchlist:
            mv_usd = w.get("market_value_usd")
            if mv_usd is not None and total_assets_usd > 0:
                w["position_weight_pct"] = round((mv_usd / total_assets_usd) * 100.0, 2)
            else:
                w["position_weight_pct"] = None

        for bucket in pnl_by_currency.values():
            bucket["pnl_pct"] = round((bucket["pnl"] / bucket["cost"]) * 100.0, 2) if bucket["cost"] else 0.0

        total_pnl_usd = total_assets_usd - total_cost_usd
        total_pnl_pct = (total_pnl_usd / total_cost_usd) * 100.0 if total_cost_usd > 0 else 0.0

        return {
            "watchlist": watchlist,
            "markets": get_all_market_statuses(),
            "scheduler": scheduler.status(),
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
                "usdjpy_rate": usdjpy,
                "total_assets_usd": round(total_assets_usd, 2),
                "total_assets_jpy": round(total_assets_usd * usdjpy, 0),
                "total_cost_usd": round(total_cost_usd, 2),
                "total_pnl_usd": round(total_pnl_usd, 2),
                "total_pnl_pct": round(total_pnl_pct, 2),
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
        stock = db.add_stock(
            symbol=req.symbol,
            market=req.market,
            name=req.name,
            keywords=req.keywords,
            threshold_pct=req.threshold_pct,
            shares=req.shares,
            avg_cost=req.avg_cost,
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
        return {"ok": True, "stock": stock}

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
        if req.clear_position:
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
        return {"ok": True, "stock": updated}

    @app.delete("/api/watchlist/{symbol}")
    async def remove_stock(symbol: str):
        deleted = db.remove_stock(symbol)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"未找到股票 {symbol}")
        return {"ok": True, "symbol": symbol.upper()}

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
        return {"ok": True, "settings": updated.to_dict()}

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
