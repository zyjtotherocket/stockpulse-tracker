"""Notification dispatcher supporting Telegram Bot (primary) + optional WeCom / PushPlus."""

from __future__ import annotations

import asyncio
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


def _fmt_fundamental_strip(fund: Dict[str, Any] | None, currency: str) -> str:
    """Compact 1-line verified financial & valuation strip for Telegram cards."""
    if not fund:
        return ""
    cs = "¥" if currency == "JPY" else "$"
    bits: List[str] = []
    if fund.get("revenue_growth"):
        bits.append(f"营收同比 {fund['revenue_growth']}")
    if fund.get("gross_margins"):
        bits.append(f"毛利率 {fund['gross_margins']}")
    if fund.get("forward_pe"):
        bits.append(f"Fwd PE {fund['forward_pe']}")
    if fund.get("free_cashflow"):
        bits.append(f"FCF {fund['free_cashflow']}")
    if fund.get("target_mean"):
        bits.append(f"一致目标价 {cs}{fund['target_mean']}")
    elif fund.get("dividend_yield"):
        bits.append(f"股息率 {fund['dividend_yield']}")
    return " | ".join(bits[:5])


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
        sent_mood = analysis.get("sentiment_mood") or analysis.get("technical_flow") or analysis.get("nature", "")
        macro_peer = analysis.get("macro_peer", "")
        f_base = analysis.get("forecast_base", "")
        f_bull = analysis.get("forecast_bull", "")
        f_bear = analysis.get("forecast_bear", "")
        pos_strat = analysis.get("position_strategy") or analysis.get("watch_point", "")

        parts = [
            "",
            f"<b>📊 综合深度分析与预测（{html.escape(str(driver))}）</b>",
        ]
        f_strip = _fmt_fundamental_strip(analysis.get("fundamentals") if isinstance(analysis, dict) else None, currency)
        if f_strip:
            parts.append(f"<code>{html.escape(f_strip)}</code>")
        if exec_sum:
            parts.append(f"🎯 <b>核心结论</b>：{html.escape(str(exec_sum))}")
        if fund_news:
            parts.append(f"🏢 <b>业绩产品与行业归因</b>：{html.escape(str(fund_news))}")
        if sent_mood:
            parts.append(f"🌡️ <b>市场情绪与资金博弈</b>：{html.escape(str(sent_mood))}")
        if macro_peer:
            parts.append(f"🌍 <b>宏观与同业对照</b>：{html.escape(str(macro_peer))}")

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


def format_opportunity_report_messages(report: Dict[str, Any]) -> List[Tuple[str, str]]:
    """
    Format the daily 20:00 JST Opportunity & Rotation report into clean, non-truncated
    Telegram HTML messages (Part 1: Market Regime + Hot Themes + Rotation; Part 2+: Stock Picks).
    """
    title = str(report.get("title") or "🧭 每日潜在机会与换仓研报")
    messages: List[Tuple[str, str]] = []

    # Part 1: Macro, Sector Flows, Hot Themes & Portfolio Rotation
    p1_lines = [f"<b>{html.escape(title)}</b>", ""]
    if report.get("market_regime"):
        p1_lines.append(f"🌍 <b>24h 市场主线与资金流向</b>\n{html.escape(str(report['market_regime']))}")
        p1_lines.append("")

    sectors = report.get("sector_snapshot") or []
    if sectors:
        top3 = " / ".join(f"{s['label']} {s['change_pct']:+.1f}%" for s in sectors[:3])
        bot3 = " / ".join(f"{s['label']} {s['change_pct']:+.1f}%" for s in sectors[-3:])
        p1_lines.append(f"📊 <b>板块领涨</b>：<code>{html.escape(top3)}</code>")
        p1_lines.append(f"📉 <b>板块承压</b>：<code>{html.escape(bot3)}</code>")
        p1_lines.append("")

    themes = report.get("hot_themes") or []
    if themes:
        p1_lines.append("🔥 <b>核心交易题材拆解</b>")
        for th in themes[:4]:
            t_name = th.get("theme", "")
            t_ana = th.get("analysis", "")
            p1_lines.append(f"• <b>{html.escape(str(t_name))}</b>：{html.escape(str(t_ana))}")
        p1_lines.append("")

    if report.get("rotation_advice"):
        p1_lines.append(f"🔄 <b>针对你当前持仓的换仓与风控建议</b>\n{html.escape(str(report['rotation_advice']))}")

    p1_body = "\n".join(p1_lines).strip()
    if len(p1_body) > 3950:
        p1_body = p1_body[:3940] + "\n…"
    messages.append((title, p1_body))

    # Part 2+: Detailed Opportunity Picks (pack up to ~3600 chars per Telegram message)
    picks = report.get("opportunities") or []
    if picks:
        chunk_lines: List[str] = [f"<b>🎯 精选潜在机会标的（共 {len(picks)} 只，均排除你现有持仓）</b>", ""]
        for i, p in enumerate(picks, start=1):
            sym = p.get("symbol", "")
            name = p.get("name", "")
            mkt = "🇯🇵日股" if p.get("market") == "JP" else "🇺🇸美股"
            cur = p.get("currency", "USD")
            px_str = _fmt_price(p.get("price"), cur)
            chg = float(p.get("change_pct") or 0.0)
            chg_s = f"{'+' if chg > 0 else ''}{chg:.2f}%"
            score = p.get("conviction_score", 80)
            f_strip = _fmt_fundamental_strip(p.get("fundamentals"), cur)
            if not f_strip:
                t = p.get("technicals") or {}
                if t.get("ret_5d") is not None:
                    f_strip = f"5日={t['ret_5d']:+.1f}%"
            q_line = f"<code>{html.escape(f_strip)}</code>\n" if f_strip else ""

            ev_txt = str(p.get("earnings_valuation") or "").strip()
            prd_txt = str(p.get("product_rd_commercial") or "").strip()
            ev_line = f"• <b>📊 业绩与估值</b>：{html.escape(ev_txt)}\n" if ev_txt else ""
            prd_line = f"• <b>🔬 产品研发与商业化</b>：{html.escape(prd_txt)}\n" if prd_txt else ""

            card = (
                f"<b>{i}. {html.escape(sym)}</b> ({html.escape(name)}) · {mkt} · <b>{html.escape(px_str)} ({chg_s})</b>\n"
                f"🏷️ {html.escape(str(p.get('theme_tag', '')))} ｜ {html.escape(str(p.get('opportunity_type', '')))} ｜ 胜率分 <b>{score}</b>\n"
                f"{q_line}"
                f"• <b>📌 为何是今天</b>：{html.escape(str(p.get('why_now', '')))}\n"
                f"{ev_line}"
                f"{prd_line}"
                f"• <b>💡 核心预期差</b>：{html.escape(str(p.get('variant_view', '')))}\n"
                f"• <b>📍 情绪与价位</b>：{html.escape(str(p.get('technical_setup', '')))} "
                f"（观察区 <code>{html.escape(str(p.get('entry_zone', '-')))}</code> / 目标 <code>{html.escape(str(p.get('target_zone', '-')))}</code> / 证伪止损 <code>{html.escape(str(p.get('stop_loss', '-')))}</code>）\n"
                f"• <b>⚠️ 反方风险</b>：{html.escape(str(p.get('key_risk', '')))}\n"
                f"• <b>🔄 组合互补</b>：{html.escape(str(p.get('portfolio_fit', '')))}\n"
            )

            candidate_body = "\n".join(chunk_lines + [card])
            if len(candidate_body) > 3800 and len(chunk_lines) > 2:
                messages.append((f"{title}（标的详情）", "\n".join(chunk_lines).strip()))
                chunk_lines = [f"<b>🎯 精选潜在机会标的（续）</b>", "", card]
            else:
                chunk_lines.append(card)

        if chunk_lines:
            final_body = "\n".join(chunk_lines).strip()
            if len(final_body) > 3950:
                final_body = final_body[:3940] + "\n…"
            messages.append((f"{title}（标的详情）", final_body))

    return messages


async def dispatch_opportunity_report(
    settings: AppSettings,
    report: Dict[str, Any],
) -> Tuple[bool, str]:
    """Send multi-part daily opportunity report cleanly to all configured channels."""
    parts = format_opportunity_report_messages(report)
    all_ok = True
    details: List[str] = []
    for idx, (part_title, part_html) in enumerate(parts, start=1):
        ok, detail = await dispatch_notification(settings, part_title, part_html)
        all_ok = all_ok and ok
        details.append(f"第{idx}段:{detail}")
        if idx < len(parts):
            await asyncio.sleep(0.5)
    return all_ok, " | ".join(details)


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
        return False, f"Telegram 网络异常 ({type(exc).__name__}): {exc or '连接超时或代理不可达'}"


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
