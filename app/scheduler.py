"""Background async scheduler orchestrating <=2-minute price tracking and real-time news filtering."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

import httpx

from app.alert_engine import commit_price_alert_state, evaluate_price_alert
from app.database import Database
from app.health_guard import run_self_check
from app.market_hours import JP_TZ, get_market_status
from app.news_fetcher import fetch_news_for_stock
from app.news_filter import assign_push_tier, evaluate_news_item, is_similar_title, score_with_rules
from app.notifier import (
    dispatch_notification,
    dispatch_opportunity_report,
    format_news_alert_html,
    format_news_digest_html,
    format_price_alert_html,
)
from app.opportunity_scanner import generate_daily_opportunity_report
from app.price_analyzer import generate_rapid_price_analysis
from app.price_fetcher import fetch_all_quotes, fetch_all_sparklines, fetch_usdjpy_rate

logger = logging.getLogger("stock_tracker.scheduler")


class MonitorScheduler:
    def __init__(self, db: Database):
        self.db = db
        self._stop_event = asyncio.Event()
        self._price_task: Optional[asyncio.Task] = None
        self._news_task: Optional[asyncio.Task] = None
        self._opp_task: Optional[asyncio.Task] = None
        self._health_task: Optional[asyncio.Task] = None
        self._live_task: Optional[asyncio.Task] = None
        self._live_subscribers: Set[asyncio.Queue] = set()
        self._in_flight_alerts: Set[str] = set()
        self._last_sparkline_sync: float = 0.0
        self._last_fx_sync: float = 0.0
        self._price_lock = asyncio.Lock()
        self._news_lock = asyncio.Lock()
        self._opp_lock = asyncio.Lock()

        self.last_price_refresh: Optional[str] = None
        self.last_news_refresh: Optional[str] = None
        self.last_price_error: str = ""
        self.last_news_error: str = ""
        self.price_refresh_count: int = 0
        self.news_refresh_count: int = 0
        self.started_at: Optional[str] = None

    def start(self) -> None:
        if self._price_task and not self._price_task.done():
            return
        self._stop_event.clear()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._price_task = asyncio.create_task(self._price_loop(), name="price-monitor")
        self._news_task = asyncio.create_task(self._news_loop(), name="news-monitor")
        self._opp_task = asyncio.create_task(self._opportunity_loop(), name="opportunity-daily")
        self._health_task = asyncio.create_task(self._health_loop(), name="health-self-check")
        logger.info("Background monitor scheduler started.")

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._price_task, self._news_task, self._opp_task, self._health_task, self._live_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info("Background monitor scheduler stopped.")

    def add_live_subscriber(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._live_subscribers.add(q)
        if not self._live_task or self._live_task.done():
            self._live_task = asyncio.create_task(self._live_price_loop(), name="live-price-stream")
        return q

    def remove_live_subscriber(self, q: asyncio.Queue) -> None:
        self._live_subscribers.discard(q)

    def _broadcast_live_tick(self) -> None:
        for q in list(self._live_subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait("tick")
            except asyncio.QueueFull:
                pass

    def status(self) -> Dict[str, Any]:
        settings = self.db.get_settings()
        return {
            "running": bool(self._price_task and not self._price_task.done()),
            "started_at": self.started_at,
            "price_refresh_seconds": settings.price_refresh_seconds,
            "live_refresh_seconds": settings.live_refresh_seconds,
            "live_viewers": len(self._live_subscribers),
            "news_refresh_seconds": settings.news_refresh_seconds,
            "last_price_refresh": self.last_price_refresh,
            "last_news_refresh": self.last_news_refresh,
            "last_price_error": self.last_price_error,
            "last_news_error": self.last_news_error,
            "price_refresh_count": self.price_refresh_count,
            "news_refresh_count": self.news_refresh_count,
        }

    async def _dispatch_price_alert_async(
        self,
        settings,
        stock: Dict[str, Any],
        quote: Dict[str, Any],
        decision,
    ) -> None:
        sym = stock["symbol"]
        if sym in self._in_flight_alerts:
            return
        self._in_flight_alerts.add(sym)
        try:
            analysis = await generate_rapid_price_analysis(
                self.db, settings, stock, quote, decision.reason
            )
            title, html_msg = format_price_alert_html(
                stock, quote, decision.reason, analysis=analysis
            )
            ok, detail = await dispatch_notification(settings, title, html_msg)
            if ok:
                commit_price_alert_state(self.db, decision)
            self.db.record_alert(
                alert_type="PRICE",
                symbol=sym,
                title=title,
                message=html_msg,
                change_pct=decision.change_pct,
                delivered=ok,
                delivery_detail=detail,
            )
        except Exception as exc:
            logger.warning("Async price alert dispatch failed for %s: %s", sym, exc)
        finally:
            self._in_flight_alerts.discard(sym)

    async def refresh_fx_if_needed(
        self,
        force: bool = False,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Refresh live USD/JPY exchange rate every 60s for unified US+JP total assets."""
        now_m = time.monotonic()
        if not force and (now_m - self._last_fx_sync) < 60.0 and self.db.get_meta("usdjpy_rate", ""):
            return
        try:
            rate = await fetch_usdjpy_rate(client=client)
            if rate:
                self.db.set_meta("usdjpy_rate", str(rate))
                self._last_fx_sync = now_m
        except Exception as exc:
            logger.debug("FX rate refresh error: %s", exc)

    async def refresh_sparklines_if_needed(
        self,
        watchlist: List[Dict[str, Any]],
        force: bool = False,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Refresh 5-day sparkline histories every 15 minutes (or immediately for missing symbols)."""
        now_m = time.monotonic()
        missing = [s for s in watchlist if not s.get("sparkline_json")]
        need_all = force or (now_m - self._last_sparkline_sync) >= 900.0
        targets = watchlist if need_all else missing
        if not targets:
            return
        try:
            series_map = await fetch_all_sparklines(targets, client=client)
            for sym, pts in series_map.items():
                self.db.upsert_sparkline(sym, pts)
            if need_all:
                self._last_sparkline_sync = now_m
        except Exception as exc:
            logger.debug("Sparkline refresh error: %s", exc)

    async def _live_price_loop(self) -> None:
        """High-frequency (3s) real-time quote loop active ONLY while >=1 dashboard tab is open."""
        logger.info("Live dashboard price stream activated.")
        last_closed_sync = 0.0
        limits = httpx.Limits(max_connections=12, max_keepalive_connections=12)
        try:
            async with httpx.AsyncClient(follow_redirects=True, limits=limits) as client:
                while not self._stop_event.is_set() and self._live_subscribers:
                    t0 = time.monotonic()
                    try:
                        settings = self.db.get_settings()
                        watchlist = self.db.list_watchlist(enabled_only=True)
                        if watchlist:
                            include_closed = (t0 - last_closed_sync) >= 60.0
                            targets = [
                                s for s in watchlist
                                if include_closed or get_market_status(s["market"])["is_open"]
                            ]
                            if not targets:
                                targets = watchlist
                            if include_closed:
                                last_closed_sync = t0

                            quotes = await fetch_all_quotes(
                                targets,
                                include_extended_hours=settings.include_extended_hours,
                                client=client,
                            )
                            await self.refresh_fx_if_needed(force=False, client=client)
                            await self.refresh_sparklines_if_needed(watchlist, force=False, client=client)
                            for stock in targets:
                                sym = stock["symbol"]
                                quote = quotes.get(sym)
                                if not quote:
                                    continue
                                self.db.upsert_quote(quote)
                                decision = evaluate_price_alert(self.db, stock, quote, settings)
                                if decision.should_alert and sym not in self._in_flight_alerts:
                                    asyncio.create_task(
                                        self._dispatch_price_alert_async(settings, stock, quote, decision)
                                    )

                            self.last_price_refresh = datetime.now(timezone.utc).isoformat()
                            self.last_price_error = ""
                            self.price_refresh_count += 1
                            self._broadcast_live_tick()
                    except Exception as exc:
                        self.last_price_error = str(exc)
                        logger.debug("Live tick error: %s", exc)

                    interval = self.db.get_settings().live_refresh_seconds
                    elapsed = time.monotonic() - t0
                    sleep_for = max(0.5, interval - elapsed)
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_for)
                    except asyncio.TimeoutError:
                        pass
        finally:
            logger.info("Live dashboard price stream deactivated (no active viewers).")

    async def _price_loop(self) -> None:
        # Slight delay on boot so FastAPI finishes startup cleanly
        await asyncio.sleep(1.0)
        while not self._stop_event.is_set():
            try:
                await self.refresh_prices(force=False)
            except Exception as exc:
                self.last_price_error = str(exc)
                logger.exception("Price loop error: %s", exc)

            interval = self.db.get_settings().price_refresh_seconds
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _news_loop(self) -> None:
        await asyncio.sleep(4.0)
        while not self._stop_event.is_set():
            try:
                await self.refresh_news(force=False)
            except Exception as exc:
                self.last_news_error = str(exc)
                logger.exception("News loop error: %s", exc)

            interval = self.db.get_settings().news_refresh_seconds
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _opportunity_loop(self) -> None:
        """Daily scheduler firing the 24h Opportunity & Rotation report at 20:00 JST."""
        await asyncio.sleep(8.0)
        while not self._stop_event.is_set():
            try:
                settings = self.db.get_settings()
                if settings.opportunity_report_enabled:
                    now_jst = datetime.now(JP_TZ)
                    today_jst = now_jst.strftime("%Y-%m-%d")
                    last_sent_date = self.db.get_meta("last_opportunity_report_date", "")
                    # Trigger cleanly inside the target JST hour (default 20:00-20:59 JST) once per day
                    if now_jst.hour == settings.opportunity_report_hour_jst and last_sent_date != today_jst:
                        logger.info("Triggering scheduled %02d:00 JST daily opportunity report.", settings.opportunity_report_hour_jst)
                        await self.run_opportunity_report(push_telegram=True)
            except Exception as exc:
                logger.exception("Opportunity daily loop error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                pass

    async def run_opportunity_report(self, push_telegram: bool = True) -> Dict[str, Any]:
        """Generate the 24h market opportunity & rotation report, persist it, and optionally push to Telegram."""
        async with self._opp_lock:
            settings = self.db.get_settings()
            report = await generate_daily_opportunity_report(self.db, settings)
            delivered = False
            detail = "仅生成并保存到控制台（未推送 Telegram）"

            if push_telegram:
                delivered, detail = await dispatch_opportunity_report(settings, report)
                self.db.record_alert(
                    alert_type="OPPORTUNITY",
                    symbol=",".join(p["symbol"] for p in (report.get("opportunities") or [])[:4])[:32] or "RADAR",
                    title=str(report.get("title") or "每日潜在机会研报"),
                    message=str(report.get("market_regime") or "") + "\n" + str(report.get("rotation_advice") or ""),
                    delivered=delivered,
                    delivery_detail=detail,
                )
                if delivered:
                    self.db.set_meta("last_opportunity_report_date", str(report.get("report_date_jst") or ""))

            report_id = self.db.insert_opportunity_report(
                report,
                delivered=delivered,
                delivery_detail=detail,
            )
            return {
                "ok": True,
                "report_id": report_id,
                "delivered": delivered,
                "delivery_detail": detail,
                "report": report,
            }

    async def refresh_prices(self, force: bool = True) -> Dict[str, Any]:
        """Fetch latest prices for enabled watchlist stocks and fire ±3% alerts."""
        async with self._price_lock:
            settings = self.db.get_settings()
            watchlist = self.db.list_watchlist(enabled_only=True)
            if not watchlist:
                return {"updated": 0, "alerts_sent": 0}

            # Optional market-hours filtering (bypassed on manual force refresh)
            targets: List[Dict[str, Any]] = []
            for stock in watchlist:
                if force or not settings.market_hours_only:
                    targets.append(stock)
                else:
                    if get_market_status(stock["market"])["is_open"]:
                        targets.append(stock)

            if not targets:
                self.last_price_refresh = datetime.now(timezone.utc).isoformat()
                return {"updated": 0, "alerts_sent": 0, "skipped_closed": len(watchlist)}

            quotes = await fetch_all_quotes(
                targets,
                include_extended_hours=settings.include_extended_hours,
            )
            await self.refresh_fx_if_needed(force=False)
            await self.refresh_sparklines_if_needed(watchlist, force=False)

            alerts_sent = 0
            for stock in targets:
                sym = stock["symbol"]
                quote = quotes.get(sym)
                if not quote:
                    continue
                self.db.upsert_quote(quote)

                decision = evaluate_price_alert(self.db, stock, quote, settings)
                if decision.should_alert:
                    analysis = await generate_rapid_price_analysis(
                        self.db, settings, stock, quote, decision.reason
                    )
                    title, html_msg = format_price_alert_html(
                        stock, quote, decision.reason, analysis=analysis
                    )
                    ok, detail = await dispatch_notification(settings, title, html_msg)
                    if ok:
                        commit_price_alert_state(self.db, decision)
                    self.db.record_alert(
                        alert_type="PRICE",
                        symbol=sym,
                        title=title,
                        message=html_msg,
                        change_pct=decision.change_pct,
                        delivered=ok,
                        delivery_detail=detail,
                    )
                    if ok:
                        alerts_sent += 1

            self.last_price_refresh = datetime.now(timezone.utc).isoformat()
            self.last_price_error = ""
            self.price_refresh_count += 1
            return {"updated": len(quotes), "alerts_sent": alerts_sent}

    async def refresh_news(self, force: bool = True) -> Dict[str, Any]:
        """Fetch, deduplicate, score (rules + optional LLM), and push high-signal news/rumors."""
        async with self._news_lock:
            settings = self.db.get_settings()
            watchlist = self.db.list_watchlist(enabled_only=True)
            if not watchlist:
                return {"scanned": 0, "new_items": 0, "pushed": 0}

            # First scan primes existing headlines into DB without flooding Telegram
            is_priming_run = self.db.get_meta("news_primed", "") != "1"

            scanned = 0
            new_items = 0
            pushed_count = 0

            async with httpx.AsyncClient(follow_redirects=True) as client:
                for stock in watchlist:
                    sym = stock["symbol"]
                    raw_items = await fetch_news_for_stock(
                        client, stock, max_age_hours=settings.news_max_age_hours
                    )
                    scanned += len(raw_items)
                    recent_titles = self.db.get_recent_news_titles(sym, limit=40)

                    # Pre-rank unseen candidates by fast Stage-1 rule score so spam never crowds out high-signal scoops
                    candidates: List[tuple[int, Dict[str, Any]]] = []
                    for item in raw_items:
                        if self.db.news_exists(item["fingerprint"]):
                            continue
                        if is_similar_title(item["title"], recent_titles):
                            continue
                        pre = score_with_rules(item, stock)
                        candidates.append((pre.rule_score, item))

                    candidates.sort(key=lambda pair: pair[0], reverse=True)

                    # Evaluate top highest-signal unseen items per stock (up to 12 stored, max 6 LLM calls)
                    llm_calls = 0
                    for _pre_score, item in candidates[:12]:
                        if is_similar_title(item["title"], recent_titles):
                            continue
                        if llm_calls >= 6:
                            # Past LLM budget for this cycle: still score deterministically
                            result = score_with_rules(item, stock)
                            result.push_tier = assign_push_tier(
                                result.rule_score,
                                result.price_impact,
                                result.category,
                                result.reliability,
                                settings,
                                timeliness_type=result.timeliness_type,
                                age_minutes=item.get("age_minutes"),
                                market=stock["market"],
                            )
                            result.should_push = (result.push_tier == "immediate")
                        else:
                            result = await evaluate_news_item(client, settings, stock, item)
                            if result.used_llm:
                                llm_calls += 1

                        push_mode = "none"
                        pushed_flag = False
                        if not is_priming_run:
                            if result.push_tier == "immediate":
                                title, html_msg = format_news_alert_html(stock, item, result)
                                delivered, delivery_detail = await dispatch_notification(
                                    settings, title, html_msg
                                )
                                self.db.record_alert(
                                    alert_type="NEWS",
                                    symbol=sym,
                                    title=title,
                                    message=html_msg,
                                    score=result.final_score,
                                    delivered=delivered,
                                    delivery_detail=delivery_detail,
                                )
                                if delivered:
                                    push_mode = "immediate"
                                    pushed_flag = True
                                    pushed_count += 1
                            elif result.push_tier == "digest":
                                push_mode = "digest_pending"

                        self.db.insert_news_item(
                            {
                                "fingerprint": item["fingerprint"],
                                "symbol": sym,
                                "title": item["title"],
                                "url": item["url"],
                                "source": item["source"],
                                "published_at": item.get("published_at_iso"),
                                "category": result.category,
                                "rule_score": result.rule_score,
                                "final_score": result.final_score,
                                "reliability": result.reliability,
                                "sentiment": result.sentiment,
                                "ai_summary": result.ai_summary,
                                "filter_reason": result.reason,
                                "price_impact": result.price_impact,
                                "timeliness_type": result.timeliness_type,
                                "push_mode": push_mode,
                                "pushed": pushed_flag,
                                "used_llm": result.used_llm,
                            }
                        )
                        recent_titles.append(item["title"])
                        new_items += 1

            if is_priming_run:
                self.db.set_meta("news_primed", "1")
                self.db.set_meta("last_digest_sent_at", datetime.now(timezone.utc).isoformat())

            # Check if periodic moderate-impact digest is due
            digest_sent = await self._maybe_send_digest(settings, force=False)

            self.last_news_refresh = datetime.now(timezone.utc).isoformat()
            self.last_news_error = ""
            self.news_refresh_count += 1
            return {
                "scanned": scanned,
                "new_items": new_items,
                "pushed": pushed_count,
                "digest_sent": digest_sent,
                "primed": is_priming_run,
            }

    async def flush_digest_now(self) -> Dict[str, Any]:
        """Manually push all queued moderate-impact news items as a single digest."""
        settings = self.db.get_settings()
        count = await self._maybe_send_digest(settings, force=True)
        return {"ok": True, "digest_items_sent": count}

    async def _maybe_send_digest(self, settings, force: bool = False) -> int:
        pending = self.db.list_pending_digest_news(limit=12)
        if not pending:
            return 0

        now = datetime.now(timezone.utc)
        if not force:
            last_raw = self.db.get_meta("last_digest_sent_at", "")
            if last_raw:
                try:
                    last_dt = datetime.fromisoformat(last_raw)
                    elapsed_min = (now - last_dt).total_seconds() / 60.0
                    if elapsed_min < settings.news_digest_interval_minutes:
                        return 0
                except ValueError:
                    pass
            else:
                # Initialize timer so moderate items batch cleanly from now on
                self.db.set_meta("last_digest_sent_at", now.isoformat())
                return 0

        title, html_msg = format_news_digest_html(pending, settings.news_digest_interval_minutes)
        delivered, detail = await dispatch_notification(settings, title, html_msg)
        self.db.record_alert(
            alert_type="DIGEST",
            symbol=",".join(sorted({p["symbol"] for p in pending}))[:32],
            title=title,
            message=html_msg,
            score=max(int(p.get("final_score", 0)) for p in pending),
            delivered=delivered,
            delivery_detail=detail,
        )
        if delivered:
            self.db.mark_digest_sent([int(p["id"]) for p in pending])
            self.db.set_meta("last_digest_sent_at", now.isoformat())
            return len(pending)
        return 0

    async def _health_loop(self) -> None:
        """Periodic self-check and active auto-healing watchdog (15s after boot, then every 15 min)."""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                report = await run_self_check(
                    self.db,
                    auto_heal=True,
                    notify_on_persistent_error=True,
                )
                if report.get("healed"):
                    self._broadcast_live_tick()
            except Exception as exc:
                logger.exception("Health self-check loop error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=900.0)
            except asyncio.TimeoutError:
                pass
