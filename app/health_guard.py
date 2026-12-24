"""Automated self-verification and self-healing watchdog for StockPulse.

Detects and auto-repairs:
  1. Stale or missing stock quotes / FX rate / 5D sparklines (triggers live failover refresh)
  2. Data integrity issues (e.g. lingering 0-share holdings, invalid FX rate)
  3. Local Dashboard vs GitHub Cloud portfolio drift (auto re-syncs PORTFOLIO_JSON)
  4. Persistent unhealable errors (surfaces clear warning on Dashboard + rate-limited Telegram alert)
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.cloud_sync import build_portfolio_payload, get_cloud_sync_status, sync_to_github_cloud
from app.database import Database, utc_now_iso
from app.market_hours import get_market_status
from app.notifier import dispatch_notification
from app.price_fetcher import fetch_all_quotes, fetch_all_sparklines, fetch_usdjpy_rate

logger = logging.getLogger("stock_tracker.health")


def compute_portfolio_hash(db: Database) -> str:
    payload = build_portfolio_payload(db)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _quote_age_seconds(updated_at: Optional[str]) -> Optional[float]:
    if not updated_at:
        return None
    try:
        dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return None


def get_cached_health_report(db: Database) -> Dict[str, Any]:
    raw = db.get_meta("last_health_report", "")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {
        "status": "unknown",
        "checked_at": "",
        "issues": [],
        "healed": [],
        "summary": "尚未执行自检",
    }


async def run_self_check(
    db: Database,
    auto_heal: bool = True,
    notify_on_persistent_error: bool = False,
) -> Dict[str, Any]:
    """
    Execute a comprehensive health check and actively self-heal any detected anomalies.
    Returns structured status: status ('healthy' | 'healed' | 'degraded'), issues, healed, checks.
    """
    issues: List[str] = []
    healed: List[str] = []
    checks: Dict[str, Any] = {}
    settings = db.get_settings()
    watchlist = db.list_watchlist(enabled_only=True)

    # -------- Check 1: Data integrity (zero-share ghosts & FX sanity) --------
    zero_ghosts = [w["symbol"] for w in watchlist if w.get("shares") is not None and float(w["shares"]) <= 0]
    if zero_ghosts:
        issues.append(f"发现 {len(zero_ghosts)} 只 0 股残留持仓 ({', '.join(zero_ghosts)})")
        if auto_heal:
            for sym in zero_ghosts:
                db.update_stock(sym, {"shares": None, "avg_cost": None})
            healed.append(f"已自动清理 0 股残留：{', '.join(zero_ghosts)}")
    checks["data_integrity"] = "ok" if not zero_ghosts else ("healed" if auto_heal else "warn")

    # -------- Check 2: Live quote freshness & missing quotes/sparklines --------
    stale_syms: List[str] = []
    missing_syms: List[str] = []
    missing_sp: List[str] = []
    # Tighter freshness threshold during open market sessions (8 min), relaxed when closed (45 min)
    us_open = bool(get_market_status("US")["is_open"])
    jp_open = bool(get_market_status("JP")["is_open"])

    for w in watchlist:
        sym = w["symbol"]
        px = w.get("price")
        if px is None or float(px) <= 0:
            missing_syms.append(sym)
        else:
            age = _quote_age_seconds(w.get("quote_updated_at"))
            max_age = 480.0 if ((w["market"] == "US" and us_open) or (w["market"] == "JP" and jp_open)) else 2700.0
            if age is None or age > max_age:
                stale_syms.append(sym)
        sp_raw = w.get("sparkline_json")
        if not sp_raw or len(str(sp_raw)) < 10:
            missing_sp.append(sym)

    quote_problems = sorted(set(missing_syms + stale_syms))
    if quote_problems:
        issues.append(f"行情缺失或陈旧 ({len(quote_problems)}只: {', '.join(quote_problems[:5])})")
        if auto_heal:
            target_stocks = [w for w in watchlist if w["symbol"] in quote_problems]
            refreshed = await fetch_all_quotes(
                target_stocks,
                include_extended_hours=settings.include_extended_hours,
            )
            for sym, q in refreshed.items():
                db.upsert_quote(q)
            if refreshed:
                healed.append(f"已通过多源行情接口自动刷新 {len(refreshed)}/{len(target_stocks)} 只标的")
                quote_problems = [s for s in quote_problems if s not in refreshed]

    if missing_sp and auto_heal:
        sp_targets = [w for w in watchlist if w["symbol"] in missing_sp]
        sp_map = await fetch_all_sparklines(sp_targets)
        for sym, pts in sp_map.items():
            db.upsert_sparkline(sym, pts)
        if sp_map:
            healed.append(f"已自动补齐 {len(sp_map)} 只标的 5 日走势图")
            missing_sp = [s for s in missing_sp if s not in sp_map]

    checks["quotes"] = {
        "total": len(watchlist),
        "remaining_stale_or_missing": quote_problems,
        "missing_sparklines": missing_sp,
        "ok": len(quote_problems) == 0,
    }

    # -------- Check 3: Live USD/JPY FX sanity --------
    try:
        fx_val = float(db.get_meta("usdjpy_rate", "0") or 0.0)
    except ValueError:
        fx_val = 0.0
    fx_age = _quote_age_seconds(db.get_meta("usdjpy_updated_at", ""))
    fx_bad = (fx_val < 80.0 or fx_val > 250.0) or (fx_age is not None and fx_age > 3600.0)
    if fx_bad:
        issues.append(f"USD/JPY 汇率异常或过期 ({fx_val})")
        if auto_heal:
            new_fx = await fetch_usdjpy_rate()
            if new_fx and 80.0 <= new_fx <= 250.0:
                db.set_meta("usdjpy_rate", str(new_fx))
                db.set_meta("usdjpy_updated_at", utc_now_iso())
                fx_val = new_fx
                fx_bad = False
                healed.append(f"已自动修复 USD/JPY 实时汇率 → {new_fx}")
    checks["fx_usdjpy"] = {"rate": fx_val, "ok": not fx_bad}

    # -------- Check 4: Local Dashboard vs GitHub Cloud portfolio drift --------
    cs = get_cloud_sync_status(db)
    cur_hash = compute_portfolio_hash(db)
    synced_hash = db.get_meta("cloud_sync_hash", "")
    cloud_drift = cs["configured"] and (cs["status"] != "ok" or synced_hash != cur_hash)
    if cloud_drift:
        issues.append("检测到本地看板持仓/现金与 GitHub 云端存在同步偏差")
        if auto_heal:
            sync_res = await sync_to_github_cloud(db, sync_secrets=False)
            if sync_res.get("ok"):
                healed.append("已自动重新将最新持仓与空仓资金同步至 GitHub 云端")
                cloud_drift = False
            else:
                issues.append(f"云端自动重同步失败: {sync_res.get('detail', '未知错误')}")
    checks["cloud_sync"] = {
        "configured": cs["configured"],
        "in_sync": not cloud_drift,
        "status": get_cloud_sync_status(db)["status"],
    }

    # -------- Check 5: Telegram push channel live reachability --------
    tg_ok = True
    tg_detail = "未配置"
    if settings.telegram_bot_token and settings.telegram_chat_id:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=8.0) as tg_client:
                tg_resp = await tg_client.get(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/getMe"
                )
                if tg_resp.status_code == 200 and tg_resp.json().get("ok"):
                    tg_ok = True
                    tg_detail = "Telegram Bot 连通正常"
                else:
                    tg_ok = False
                    tg_detail = f"Telegram Token 异常 (HTTP {tg_resp.status_code})"
                    issues.append(tg_detail)
        except Exception as exc:
            tg_ok = False
            tg_detail = f"Telegram 网络不可达 ({type(exc).__name__})"
            issues.append(tg_detail)
    checks["telegram"] = {
        "configured": bool(settings.telegram_bot_token and settings.telegram_chat_id),
        "ok": tg_ok,
        "detail": tg_detail,
    }

    # -------- Overall Verdict --------
    unresolved: List[str] = []
    if quote_problems:
        unresolved.append(f"仍有 {len(quote_problems)} 只标的行情无法拉取: {', '.join(quote_problems)}")
    if fx_bad:
        unresolved.append("USD/JPY 实时汇率拉取失败")
    if cloud_drift:
        unresolved.append(f"云端同步未恢复 ({get_cloud_sync_status(db).get('detail', '')})")
    if not tg_ok:
        unresolved.append(tg_detail)

    if unresolved:
        status = "degraded"
        summary = f"异常待处理：{'；'.join(unresolved)}"
    elif healed:
        status = "healed"
        summary = f"已自动修复 {len(healed)} 项：{'；'.join(healed)}"
    else:
        status = "healthy"
        summary = f"全部 {len(watchlist)} 只标的实时行情、汇率与云端同步状态健康"

    report = {
        "status": status,
        "checked_at": utc_now_iso(),
        "issues": issues,
        "healed": healed,
        "unresolved": unresolved,
        "checks": checks,
        "summary": summary,
    }
    db.set_meta("last_health_report", json.dumps(report, ensure_ascii=False))

    # Optional rate-limited Telegram self-diagnostic alert (at most once every 6 hours)
    if notify_on_persistent_error and status == "degraded":
        last_alert_age = _quote_age_seconds(db.get_meta("last_health_alert_at", ""))
        if last_alert_age is None or last_alert_age >= 21600.0:
            title = "⚠️ StockPulse 自检告警（自动修复未完全恢复）"
            body = (
                f"<b>{title}</b>\n"
                f"• 未恢复项：{'；'.join(unresolved)}\n"
                f"• 已尝试自动修复：{'；'.join(healed) if healed else '已重试多源接口与云端重同步'}"
            )
            ok, _ = await dispatch_notification(settings, title, body)
            if ok:
                db.set_meta("last_health_alert_at", utc_now_iso())

    if healed:
        logger.info("Self-check auto-healed: %s", "; ".join(healed))
    elif unresolved:
        logger.warning("Self-check degraded: %s", "; ".join(unresolved))
    else:
        logger.info("Self-check healthy (%d stocks verified).", len(watchlist))

    return report
