"""Notification dispatcher supporting Telegram Bot (primary) + optional WeCom / PushPlus."""

from __future__ import annotations

import html
import logging
from typing import Any, Dict, List, Tuple

import httpx

from app.config import AppSettings
from app.news_filter import FilterResult

logger = logging.getLogger("stock_tracker.notifier")


def _fmt_price(price: Any, currency: str) -> str:
    if price is None:
        return "-"
    val = float(price)
    if currency == "JPY":
        return f"¥{val:,.1f}"
    return f"${val:,.2f}"


def format_price_alert_html(
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    reason: str,
    analysis: Dict[str, str] | None = None,
) -> Tuple[str, str]:
    """Return (plain_title, html_message) for a ±3% price alert bundled with rapid analysis."""
    sym = stock["symbol"]
    name = stock.get("name") or quote.get("name") or sym
    mkt_label = "美股" if stock["market"] == "US" else "日股"
    pct = float(quote.get("change_pct") or 0.0)
    currency = quote.get("currency") or ("JPY" if stock["market"] == "JP" else "USD")

    is_up = pct >= 0
    emoji = "🚀" if is_up else "🔻"
    verb = "大涨" if is_up else "大跌"
    sign = "+" if pct > 0 else ""

    title = f"{emoji}【{mkt_label}异动】{sym} {verb} {sign}{pct:.2f}%"

    price_str = _fmt_price(quote.get("price"), currency)
    prev_str = _fmt_price(quote.get("previous_close"), currency)
    high_str = _fmt_price(quote.get("day_high"), currency)
    low_str = _fmt_price(quote.get("day_low"), currency)

    position_line = ""
    shares = stock.get("shares")
    avg_cost = stock.get("avg_cost")
    cur_price = quote.get("price")
    if shares and avg_cost and cur_price is not None:
        shares_f = float(shares)
        cost_f = float(avg_cost)
        pnl = (float(cur_price) - cost_f) * shares_f
        pnl_pct = ((float(cur_price) - cost_f) / cost_f) * 100.0 if cost_f else 0.0
        pnl_sign = "+" if pnl >= 0 else ""
        sym_cur = "¥" if currency == "JPY" else "$"
        position_line = (
            f"\n持仓盈亏：{shares_f:g} 股 · 成本 {html.escape(_fmt_price(cost_f, currency))} · "
            f"<b>{pnl_sign}{sym_cur}{pnl:,.2f} ({pnl_sign}{pnl_pct:.2f}%)</b>"
        )

    analysis_block = ""
    if analysis:
        driver = analysis.get("driver_tag", "综合归因")
        exec_sum = analysis.get("executive_summary", "")
        fund_news = analysis.get("fundamental_news") or analysis.get("cause", "")
        tech_flow = analysis.get("technical_flow") or analysis.get("nature", "")
        macro_peer = analysis.get("macro_peer", "")
        f_base = analysis.get("forecast_base", "")
        f_bull = analysis.get("forecast_bull", "")
        f_bear = analysis.get("forecast_bear", "")
        pos_strat = analysis.get("position_strategy") or analysis.get("watch_point", "")
        tech = analysis.get("technicals") or {}
        c_sym = "¥" if currency == "JPY" else "$"

        parts = [
            "",
            f"<b>📊 综合深度分析与预测（{html.escape(str(driver))}）</b>",
        ]
        if exec_sum:
            parts.append(f"🎯 <b>核心结论</b>：{html.escape(str(exec_sum))}")
        if fund_news:
            parts.append(f"📰 <b>消息与基本面</b>：{html.escape(str(fund_news))}")
        if tech_flow:
            parts.append(f"📈 <b>量价技术诊断</b>：{html.escape(str(tech_flow))}")

        # Compact quantitative indicator strip
        q_bits: List[str] = []
        if tech.get("rsi14") is not None:
            q_bits.append(f"RSI(14)={tech['rsi14']}")
        if tech.get("ma20") is not None:
            q_bits.append(f"MA20={c_sym}{tech['ma20']}")
        if tech.get("vol_ratio") is not None:
            q_bits.append(f"量比={tech['vol_ratio']}x")
        if tech.get("sup_20d") is not None and tech.get("res_20d") is not None:
            q_bits.append(f"20日支撑/压力={c_sym}{tech['sup_20d']}~{c_sym}{tech['res_20d']}")
        if q_bits:
            parts.append(f"📐 <code>{html.escape(' | '.join(q_bits))}</code>")

        if macro_peer:
            parts.append(f"🌍 <b>宏观与同业</b>：{html.escape(str(macro_peer))}")

        if f_base or f_bull or f_bear:
            parts.append("🔮 <b>未来 1–5 日情景预测</b>：")
            if f_base:
                parts.append(f"  • {html.escape(str(f_base))}")
            if f_bull:
                parts.append(f"  • {html.escape(str(f_bull))}")
            if f_bear:
                parts.append(f"  • {html.escape(str(f_bear))}")

        if pos_strat:
            parts.append(f"🛡️ <b>持仓策略与观察位</b>：{html.escape(str(pos_strat))}")

        analysis_block = "\n".join(parts)

    body = (
        f"<b>{html.escape(title)}</b>\n"
        f"标的：<code>{html.escape(sym)}</code> ({html.escape(name)})\n"
        f"当前价格：<b>{html.escape(price_str)}</b>（昨收 {html.escape(prev_str)}）\n"
        f"今日区间：{html.escape(low_str)} ~ {html.escape(high_str)}\n"
        f"触发条件：{html.escape(reason)} · {html.escape(str(quote.get('market_state', '')))}"
        f"{position_line}"
        f"{analysis_block}"
    )
    # Guard Telegram's 4096-character limit
    if len(body) > 3950:
        body = body[:3940] + "\n…"
    return title, body


def format_news_alert_html(
    stock: Dict[str, Any],
    item: Dict[str, Any],
    result: FilterResult,
) -> Tuple[str, str]:
    """Return (plain_title, html_message) for a high-signal news/rumor/analysis alert."""
    sym = stock["symbol"]
    name = stock.get("name") or sym
    cat_emoji = {
        "确切消息": "⚡",
        "重大传闻": "👀",
        "深度分析": "📊",
    }.get(result.category, "📰")

    sent_badge = {
        "利好": "🟢利好",
        "利空": "🔴利空",
    }.get(result.sentiment, "⚪中性")

    lead_tag = "🔮股价预警" if result.timeliness_type == "前瞻预警" else "🚨重磅即时"
    age_min = item.get("age_minutes")
    fresh_str = f" · {int(age_min)}分钟前" if age_min is not None else ""
    title = f"{lead_tag}【{result.category} · {sent_badge}】{sym} (权重 {result.final_score})"
    lines = [
        f"<b>{html.escape(title)}</b>",
        f"标的：<code>{html.escape(sym)}</code> ({html.escape(name)})",
        f"时效：{html.escape(result.timeliness_type)}{html.escape(fresh_str)} · 股价影响：<b>{html.escape(result.price_impact)}</b> · 来源：{html.escape(item.get('source', ''))}",
        f"标题：{html.escape(item.get('title', ''))}",
    ]
    if result.ai_summary:
        lines.append(f"摘要：{html.escape(result.ai_summary)}")
    if result.reason:
        lines.append(f"筛选依据：{html.escape(result.reason)}")
    url = item.get("url") or ""
    if url:
        lines.append(f'<a href="{html.escape(url, quote=True)}">查看原文 →</a>')

    return title, "\n".join(lines)


def format_news_digest_html(items: List[Dict[str, Any]], interval_minutes: int) -> Tuple[str, str]:
    """Bundle moderate-impact news items into one clean periodic Telegram digest."""
    hours = interval_minutes / 60.0
    period_label = f"{hours:g}小时" if interval_minutes >= 60 else f"{interval_minutes}分钟"
    title = f"📬【自选股精选速报 · {period_label}汇总】共 {len(items)} 条中权重资讯"
    lines = [f"<b>{html.escape(title)}</b>", ""]

    for idx, n in enumerate(items[:10], start=1):
        sent = {"利好": "🟢利好", "利空": "🔴利空"}.get(n.get("sentiment", ""), "⚪中性")
        sym = n.get("symbol", "")
        cat = n.get("category", "资讯")
        score = n.get("final_score", 0)
        summary = (n.get("ai_summary") or n.get("title") or "").strip()
        url = n.get("url") or ""
        link_part = f' <a href="{html.escape(url, quote=True)}">[原文]</a>' if url else ""
        lines.append(
            f"{idx}. <code>{html.escape(sym)}</code> [{html.escape(cat)}·{sent}·{score}分] "
            f"{html.escape(summary)}{link_part}"
        )

    return title, "\n".join(lines)


def _html_to_plain(html_text: str) -> str:
    import re
    text = re.sub(r'<a href="([^"]+)">([^<]+)</a>', r"\2: \1", html_text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


async def send_telegram_message(
    client: httpx.AsyncClient,
    bot_token: str,
    chat_id: str,
    html_text: str,
) -> Tuple[bool, str]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = await client.post(url, json=payload, timeout=12.0)
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return True, "Telegram 推送成功"
        return False, f"Telegram 错误: {data.get('description', resp.text[:160])}"
    except Exception as exc:
        return False, f"Telegram 网络异常: {exc}"


async def send_wecom_message(
    client: httpx.AsyncClient,
    webhook_url: str,
    plain_text: str,
) -> Tuple[bool, str]:
    try:
        resp = await client.post(
            webhook_url,
            json={"msgtype": "text", "text": {"content": plain_text}},
            timeout=10.0,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("errcode") == 0:
            return True, "企业微信推送成功"
        return False, f"企业微信错误: {data}"
    except Exception as exc:
        return False, f"企业微信异常: {exc}"


async def send_pushplus_message(
    client: httpx.AsyncClient,
    token: str,
    title: str,
    html_text: str,
) -> Tuple[bool, str]:
    try:
        resp = await client.post(
            "https://www.pushplus.plus/send",
            json={
                "token": token,
                "title": title[:80],
                "content": html_text.replace("\n", "<br/>"),
                "template": "html",
            },
            timeout=10.0,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("code") == 200:
            return True, "PushPlus 微信推送成功"
        return False, f"PushPlus 错误: {data.get('msg', resp.text[:120])}"
    except Exception as exc:
        return False, f"PushPlus 异常: {exc}"


async def dispatch_notification(
    settings: AppSettings,
    title: str,
    html_text: str,
) -> Tuple[bool, str]:
    """Send notification to all configured channels (Telegram primary + optional WeChat)."""
    details: List[str] = []
    any_ok = False
    any_configured = False

    async with httpx.AsyncClient(follow_redirects=True) as client:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            any_configured = True
            ok, msg = await send_telegram_message(
                client,
                settings.telegram_bot_token,
                settings.telegram_chat_id,
                html_text,
            )
            any_ok = any_ok or ok
            details.append(msg)

        if settings.wecom_webhook_url:
            any_configured = True
            ok, msg = await send_wecom_message(
                client,
                settings.wecom_webhook_url,
                _html_to_plain(html_text),
            )
            any_ok = any_ok or ok
            details.append(msg)

        if settings.pushplus_token:
            any_configured = True
            ok, msg = await send_pushplus_message(
                client,
                settings.pushplus_token,
                title,
                html_text,
            )
            any_ok = any_ok or ok
            details.append(msg)

    if not any_configured:
        return False, "未配置推送通道（请在设置中填写 Telegram Bot Token 和 Chat ID）"
    return any_ok, " | ".join(details)


async def detect_telegram_chat_id(bot_token: str) -> Tuple[bool, str, str]:
    """Inspect recent Telegram bot updates to auto-discover the user's Chat ID."""
    token = bot_token.strip()
    if not token:
        return False, "", "请先填写 Telegram Bot Token"
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, timeout=10.0)
            data = resp.json()
            if not data.get("ok"):
                return False, "", f"Token 无效或 API 报错: {data.get('description', '')}"
            updates = data.get("result") or []
            for upd in reversed(updates):
                msg = upd.get("message") or upd.get("channel_post") or upd.get("edited_message")
                if msg and msg.get("chat", {}).get("id") is not None:
                    chat = msg["chat"]
                    cid = str(chat["id"])
                    who = chat.get("username") or chat.get("first_name") or chat.get("title") or cid
                    return True, cid, f"已自动识别 Chat ID: {cid} ({who})"
            return (
                False,
                "",
                "未检测到对话记录：请先在 Telegram 中打开你的机器人并发送任意一条消息（如 /start），再点一次自动获取。",
            )
    except Exception as exc:
        return False, "", f"连接 Telegram 失败（如在国内网络请检查代理）: {exc}"
