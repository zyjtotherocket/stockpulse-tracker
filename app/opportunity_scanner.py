"""Daily 24h Market Opportunity Discovery & Portfolio Rotation Engine (US & Japan)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from app.config import AppSettings
from app.database import Database
from app.fundamentals import (
    fetch_company_business_news,
    fetch_company_fundamentals,
    format_fundamentals_for_prompt,
)
from app.market_hours import JP_TZ
from app.news_fetcher import HEADERS, _split_google_news_title, fetch_news_for_stock
from app.price_analyzer import _extract_json, fetch_technical_profile
from app.price_fetcher import DEFAULT_HEADERS, fetch_quote, parse_yahoo_chart_payload

logger = logging.getLogger("stock_tracker.opportunity")

SECTOR_ETFS: List[Tuple[str, str]] = [
    ("XLK", "科技"),
    ("SMH", "半导体"),
    ("XLF", "金融"),
    ("XLE", "能源"),
    ("XLV", "医疗保健"),
    ("XBI", "生物科技"),
    ("XLI", "工业"),
    ("XLY", "可选消费"),
    ("XLU", "公用事业"),
    ("ITA", "国防军工"),
]

MACRO_RADAR: List[Tuple[str, str]] = [
    ("^GSPC", "标普500"),
    ("^IXIC", "纳斯达克"),
    ("^RUT", "罗素2000小盘"),
    ("^SOX", "费城半导体"),
    ("^VIX", "VIX恐慌"),
    ("^TNX", "10年美债"),
    ("GC=F", "黄金"),
    ("CL=F", "WTI原油"),
    ("^N225", "日经225"),
    ("JPY=X", "美元/日元"),
]

DISCOVERY_RSS_FEEDS: List[Tuple[str, str]] = [
    (
        "us_catalysts",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(
            '(stock OR shares) (upgrade OR "price target" OR "raises guidance" OR "beats estimates" OR breakout OR contract OR FDA OR acquisition OR buyback) '
            "(site:reuters.com OR site:bloomberg.com OR site:cnbc.com OR site:barrons.com OR site:wsj.com OR site:marketwatch.com) when:1d"
        )
        + "&hl=en-US&gl=US&ceid=US:en",
    ),
    (
        "us_themes",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(
            '("sector rotation" OR "wall street" OR "top pick" OR "outperform" OR "catalyst" OR "rally" OR "momentum") stocks when:1d'
        )
        + "&hl=en-US&gl=US&ceid=US:en",
    ),
    (
        "jp_catalysts",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(
            "(日本株 OR 東証 OR 株探) (上方修正 OR 自社株買い OR レーティング引き上げ OR 目標株価 OR 最高益 OR 急騰 OR 受注 OR 増配) when:1d"
        )
        + "&hl=ja&gl=JP&ceid=JP:ja",
    ),
]


async def _fetch_1d_snapshot(
    client: httpx.AsyncClient,
    symbol: str,
    label: str,
) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "1d", "range": "1d"},
            headers=DEFAULT_HEADERS,
            timeout=7.0,
        )
        if resp.status_code != 200:
            return None
        parsed = parse_yahoo_chart_payload(symbol, "US", resp.json(), include_extended_hours=False)
        if not parsed:
            return None
        return {
            "symbol": symbol,
            "label": label,
            "price": parsed["price"],
            "change_pct": parsed["change_pct"],
        }
    except Exception:
        return None


async def _fetch_screener(
    client: httpx.AsyncClient,
    scr_id: str,
    min_price: float = 5.0,
    min_mcap: float = 1_000_000_000.0,
    count: int = 18,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    try:
        resp = await client.get(
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved",
            params={"scrIds": scr_id, "count": count},
            headers=DEFAULT_HEADERS,
            timeout=10.0,
        )
        if resp.status_code != 200:
            return items
        quotes = ((resp.json().get("finance") or {}).get("result") or [{}])[0].get("quotes") or []
        for q in quotes:
            sym = str(q.get("symbol") or "").upper()
            if not sym or "-" in sym or "=" in sym or "^" in sym or "." in sym:
                continue
            px = q.get("regularMarketPrice")
            mcap = q.get("marketCap") or 0
            vol = q.get("regularMarketVolume") or 0
            if px is None or float(px) < min_price:
                continue
            if mcap and float(mcap) < min_mcap:
                continue
            if vol and int(vol) < 250_000:
                continue
            items.append(
                {
                    "symbol": sym,
                    "market": "US",
                    "name": q.get("shortName") or q.get("longName") or sym,
                    "price": round(float(px), 2),
                    "change_pct": round(float(q.get("regularMarketChangePercent") or 0.0), 2),
                    "volume": int(vol),
                    "market_cap_b": round(float(mcap) / 1e9, 1) if mcap else None,
                    "bucket": scr_id,
                }
            )
    except Exception as exc:
        logger.debug("Screener %s failed: %s", scr_id, exc)
    return items


async def _fetch_trending(client: httpx.AsyncClient, region: str = "US") -> List[str]:
    try:
        resp = await client.get(
            f"https://query1.finance.yahoo.com/v1/finance/trending/{region}?count=15",
            headers=DEFAULT_HEADERS,
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        quotes = ((resp.json().get("finance") or {}).get("result") or [{}])[0].get("quotes") or []
        out = []
        for q in quotes:
            s = str(q.get("symbol") or "").upper()
            if not s or "-USD" in s or "=" in s or "^" in s:
                continue
            out.append(s)
        return out
    except Exception:
        return []


async def _fetch_discovery_rss(
    client: httpx.AsyncClient,
    feed_name: str,
    url: str,
    limit: int = 16,
) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    try:
        resp = await client.get(url, headers=HEADERS, timeout=10.0)
        if resp.status_code != 200 or not resp.text:
            return items
        root = ET.fromstring(resp.text)
        for node in root.findall(".//item")[:limit]:
            raw_title = (node.findtext("title") or "").strip()
            source_el = node.find("source")
            src_txt = (source_el.text or "").strip() if source_el is not None and source_el.text else ""
            title, source = _split_google_news_title(raw_title, src_txt)
            if title:
                items.append({"feed": feed_name, "source": source, "title": title})
    except Exception as exc:
        logger.debug("Discovery RSS %s failed: %s", feed_name, exc)
    return items


def _extract_jp_codes_from_headlines(headlines: List[Dict[str, str]]) -> List[str]:
    """Pull mentioned 4-digit TSE stock codes (e.g. <6857> or 7011) from Japanese market news."""
    found: List[str] = []
    seen: Set[str] = set()
    for h in headlines:
        if h.get("feed") != "jp_catalysts":
            continue
        for m in re.findall(r"[<＜(（\s]([1-9]\d{3})[>＞)）\s]", h["title"]):
            code = f"{m}.T"
            if code not in seen and not (2020 <= int(m) <= 2035):
                seen.add(code)
                found.append(code)
    return found[:8]


async def _call_gemini_or_openai_json(
    client: httpx.AsyncClient,
    settings: AppSettings,
    prompt: str,
    system_role: str,
    timeout: float = 35.0,
) -> Optional[Dict[str, Any]]:
    provider = settings.llm_provider.lower()
    api_key = settings.llm_api_key.strip()
    if provider not in {"gemini", "openai"} or not api_key:
        return None

    if provider == "gemini":
        primary_model = settings.llm_model or "gemini-3.5-flash"
        candidates = []
        for m in (primary_model, "gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"):
            if m and m not in candidates:
                candidates.append(m)

        for idx, model in enumerate(candidates):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = await client.post(
                    url,
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": 0.25,
                            "responseMimeType": "application/json",
                        },
                    },
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = _extract_json(text)
                    if parsed:
                        return parsed
                else:
                    logger.warning("Opportunity LLM (%s) HTTP %s: %s", model, resp.status_code, resp.text[:160])
                    if resp.status_code in {429, 500, 502, 503, 504} and idx + 1 < len(candidates):
                        await asyncio.sleep(1.0)
                        continue
            except Exception as exc:
                logger.warning("Opportunity LLM (%s) exception: %s", model, exc)
                if idx + 1 < len(candidates):
                    await asyncio.sleep(1.0)
                    continue
        return None

    if provider == "openai":
        try:
            url = f"{settings.llm_base_url}/chat/completions"
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": settings.llm_model or "gpt-4o-mini",
                    "temperature": 0.25,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_role},
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=timeout,
            )
            if resp.status_code == 200:
                return _extract_json(resp.json()["choices"][0]["message"]["content"])
        except Exception as exc:
            logger.warning("Opportunity OpenAI exception: %s", exc)
    return None


def _summarize_user_portfolio(db: Database) -> Tuple[Set[str], str]:
    """Return (excluded_symbols_set, human_readable_portfolio_exposure_summary)."""
    wl = db.list_watchlist(enabled_only=False)
    excluded = {w["symbol"].upper() for w in wl}
    try:
        usdjpy = float(db.get_meta("usdjpy_rate", "155.0") or 155.0)
    except ValueError:
        usdjpy = 155.0

    acct = db.get_portfolio_account()
    cash_usd = float(acct.get("cash_usd") or 0.0)
    cash_jpy = float(acct.get("cash_jpy") or 0.0)
    total_cash_usd = cash_usd + (cash_jpy / usdjpy)

    holdings = []
    stock_usd = 0.0
    for w in wl:
        sh = w.get("shares")
        px = w.get("price")
        if sh and float(sh) > 0 and px is not None:
            mv = float(sh) * float(px)
            cur = w.get("currency") or ("JPY" if w["market"] == "JP" else "USD")
            mv_usd = (mv / usdjpy) if cur == "JPY" else mv
            stock_usd += mv_usd
            pnl_pct = None
            if w.get("avg_cost"):
                pnl_pct = round(((float(px) - float(w["avg_cost"])) / float(w["avg_cost"])) * 100.0, 1)
            holdings.append((w["symbol"], w["market"], w.get("name", ""), mv_usd, pnl_pct))

    tot_usd = stock_usd + total_cash_usd
    if not holdings and tot_usd <= 0:
        return excluded, f"当前观察列表（需排除不重复推荐）：{', '.join(sorted(excluded)) or '无'}"

    holdings.sort(key=lambda x: x[3], reverse=True)
    cash_wt = (total_cash_usd / tot_usd * 100.0) if tot_usd > 0 else 0.0
    lines = [
        f"当前总资产约 ${tot_usd:,.0f}（其中证券市值 ${stock_usd:,.0f}，可用现金 ${total_cash_usd:,.0f} / 占比 {cash_wt:.1f}%，含 USD ${cash_usd:,.0f} + JPY ¥{cash_jpy:,.0f}；需排除以下已有标的，寻找全新机会）："
    ]
    for sym, mkt, name, mv_usd, pnl_pct in holdings:
        wt = (mv_usd / tot_usd) * 100.0 if tot_usd > 0 else 0.0
        pnl_s = f"，浮盈亏 {pnl_pct:+.1f}%" if pnl_pct is not None else ""
        lines.append(f"- {sym} ({mkt}, {name}): 占总资产 {wt:.1f}% (${mv_usd:,.0f}{pnl_s})")
    return excluded, "\n".join(lines)


async def _enrich_candidate(
    client: httpx.AsyncClient,
    symbol: str,
    market: str,
    hint_reason: str = "",
) -> Optional[Dict[str, Any]]:
    """Fetch REAL live price, 3-month technical profile, and fresh 24h news for a candidate stock."""
    sym = symbol.strip().upper()
    mkt = "JP" if (market.upper() == "JP" or sym.endswith(".T")) else "US"
    if mkt == "JP" and not sym.endswith(".T") and sym.isdigit() and len(sym) == 4:
        sym = f"{sym}.T"

    quote = await fetch_quote(client, sym, mkt, include_extended_hours=True)
    if not quote or quote.get("price") is None:
        return None

    stock_stub = {"symbol": sym, "market": mkt, "name": quote.get("name") or sym, "keywords": ""}
    tech_task = fetch_technical_profile(
        client, sym, current_price=quote.get("price"), current_volume=quote.get("volume")
    )
    news_task = fetch_news_for_stock(client, stock_stub, max_age_hours=36)
    fund_task = fetch_company_fundamentals(client, sym)
    biz_news_task = fetch_company_business_news(client, sym, stock_stub["name"], mkt, limit=6)
    tech, news, fund, biz_news = await asyncio.gather(
        tech_task, news_task, fund_task, biz_news_task, return_exceptions=True
    )
    if not isinstance(tech, dict):
        tech = {}
    if not isinstance(news, list):
        news = []
    if not isinstance(fund, dict):
        fund = {}
    if not isinstance(biz_news, list):
        biz_news = []

    return {
        "symbol": sym,
        "market": mkt,
        "name": quote.get("name") or sym,
        "price": quote["price"],
        "previous_close": quote.get("previous_close"),
        "change_pct": quote.get("change_pct"),
        "currency": quote.get("currency") or ("JPY" if mkt == "JP" else "USD"),
        "volume": quote.get("volume"),
        "market_state": quote.get("market_state"),
        "technicals": tech,
        "fundamentals": fund,
        "business_news": biz_news,
        "headlines": [
            {"source": n.get("source", ""), "title": n.get("title", ""), "age_min": n.get("age_minutes")}
            for n in news[:5]
        ],
        "hint_reason": hint_reason,
    }


def _build_fallback_report(
    report_date_jst: str,
    macros: List[Dict[str, Any]],
    sectors: List[Dict[str, Any]],
    enriched: List[Dict[str, Any]],
    portfolio_summary: str,
) -> Dict[str, Any]:
    sectors_sorted = sorted(sectors, key=lambda x: x["change_pct"], reverse=True)
    top_sec = "、".join(f"{s['label']}({s['symbol']} {s['change_pct']:+.2f}%)" for s in sectors_sorted[:3])
    bot_sec = "、".join(f"{s['label']}({s['symbol']} {s['change_pct']:+.2f}%)" for s in sectors_sorted[-3:])
    macro_txt = "、".join(f"{m['label']} {m['change_pct']:+.2f}%" for m in macros[:6])

    picks = []
    for c in enriched[:4]:
        t = c.get("technicals") or {}
        cur_sym = "¥" if c["currency"] == "JPY" else "$"
        hl = c["headlines"][0]["title"] if c["headlines"] else "进入当日资金活跃/异动榜单"
        picks.append(
            {
                "symbol": c["symbol"],
                "name": c["name"],
                "market": c["market"],
                "price": c["price"],
                "change_pct": c["change_pct"],
                "currency": c["currency"],
                "theme_tag": c.get("hint_reason") or "资金异动/活跃主线",
                "opportunity_type": "量价异动跟踪",
                "conviction_score": 76,
                "why_now": f"过去 24 小时录得 {c['change_pct']:+.2f}% 异动，关联动态：{hl[:80]}。",
                "earnings_valuation": format_fundamentals_for_prompt(c.get("fundamentals") or {}, c["currency"])[:220],
                "product_rd_commercial": (
                    "近期业务与产品动态："
                    + "；".join(b["title"] for b in (c.get("business_news") or [])[:2])
                    if c.get("business_news")
                    else (c.get("fundamentals") or {}).get("business_summary", "详见公司主营业务进展")[:180]
                ),
                "variant_view": f"当前 5 日涨跌 {t.get('ret_5d')}%、20 日涨跌 {t.get('ret_20d')}%，趋势呈「{t.get('trend_label', '震荡')}」，具备短期资金博弈与轮动关注价值。",
                "technical_setup": (
                    f"现价 {cur_sym}{c['price']}，20 日关键支撑 {cur_sym}{t.get('sup_20d')}，上方压力 {cur_sym}{t.get('res_20d')}。"
                ),
                "entry_zone": f"{cur_sym}{t.get('sup_5d') or c['price']} ~ {cur_sym}{c['price']}",
                "target_zone": f"{cur_sym}{t.get('res_20d') or t.get('exp_5d_high')}",
                "stop_loss": f"跌破 {cur_sym}{t.get('sup_20d')} 逻辑证伪",
                "key_risk": "若放量冲高回落或大盘风险偏好急转直下，短期动量可能快速衰减。",
                "portfolio_fit": "可作为现有持仓之外的跨板块分散观察候选。",
                "technicals": t,
                "fundamentals": c.get("fundamentals") or {},
            }
        )

    return {
        "report_date_jst": report_date_jst,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "title": f"🧭 {report_date_jst} 每日潜在机会与换仓雷达（精选 {len(picks)} 只）",
        "market_regime": f"宏观基准：{macro_txt}。板块资金领涨：{top_sec}；领跌：{bot_sec}。",
        "hot_themes": [
            {"theme": f"资金领涨方向：{sectors_sorted[0]['label']}", "analysis": f"{sectors_sorted[0]['symbol']} 录得 {sectors_sorted[0]['change_pct']:+.2f}% 相对抗跌/领涨，显示短线资金向该板块轮动。"}
        ]
        if sectors_sorted
        else [],
        "opportunities": picks,
        "rotation_advice": f"结合当前组合结构（{portfolio_summary.splitlines()[0]}），建议控制单一行业过度集中，优先用低相关性的领涨板块或高盈亏比事件标的做渐进式分散。",
        "macro_snapshot": macros,
        "sector_snapshot": sectors_sorted,
        "used_llm": False,
    }


async def generate_daily_opportunity_report(
    db: Database,
    settings: AppSettings,
) -> Dict[str, Any]:
    """
    Two-stage full-market discovery engine:
      Stage 1: Harvest 24h macro, 10 sector ETFs, Yahoo live screeners/trending, and EN/JA breaking catalyst feeds
               -> Shortlist 6 non-held investable candidates across diverse themes/markets.
      Stage 2: Quantitatively verify live prices, MA/RSI/ATR/Volume/Support-Resistance & fresh ticker news
               for every candidate -> Produce constructive, non-formulaic buy-side report (>=3 picks) + rotation plan.
    """
    now_jst = datetime.now(JP_TZ)
    report_date_jst = now_jst.strftime("%Y-%m-%d")
    excluded_symbols, portfolio_summary = _summarize_user_portfolio(db)

    async with httpx.AsyncClient(follow_redirects=True) as client:
        # -------- Stage 1A: Concurrent full-market radar harvest --------
        macro_tasks = [_fetch_1d_snapshot(client, s, l) for s, l in MACRO_RADAR]
        sector_tasks = [_fetch_1d_snapshot(client, s, l) for s, l in SECTOR_ETFS]
        scr_gainers_t = _fetch_screener(client, "day_gainers", min_price=8.0, min_mcap=1_500_000_000)
        scr_actives_t = _fetch_screener(client, "most_actives", min_price=8.0, min_mcap=2_000_000_000)
        scr_losers_t = _fetch_screener(client, "day_losers", min_price=10.0, min_mcap=3_000_000_000)
        trend_us_t = _fetch_trending(client, "US")
        rss_tasks = [_fetch_discovery_rss(client, name, url, limit=16) for name, url in DISCOVERY_RSS_FEEDS]

        raw_results = await asyncio.gather(
            *macro_tasks,
            *sector_tasks,
            scr_gainers_t,
            scr_actives_t,
            scr_losers_t,
            trend_us_t,
            *rss_tasks,
            return_exceptions=True,
        )

        idx = 0
        macros = [r for r in raw_results[idx : idx + len(macro_tasks)] if isinstance(r, dict)]
        idx += len(macro_tasks)
        sectors = [r for r in raw_results[idx : idx + len(sector_tasks)] if isinstance(r, dict)]
        idx += len(sector_tasks)

        gainers = raw_results[idx] if isinstance(raw_results[idx], list) else []
        actives = raw_results[idx + 1] if isinstance(raw_results[idx + 1], list) else []
        losers = raw_results[idx + 2] if isinstance(raw_results[idx + 2], list) else []
        trending_us = raw_results[idx + 3] if isinstance(raw_results[idx + 3], list) else []
        idx += 4

        headlines: List[Dict[str, str]] = []
        for batch in raw_results[idx:]:
            if isinstance(batch, list):
                headlines.extend(batch)

        sectors_sorted = sorted(sectors, key=lambda x: x["change_pct"], reverse=True)
        jp_codes = [c for c in _extract_jp_codes_from_headlines(headlines) if c not in excluded_symbols]

        # Filter screeners against existing watchlist
        gainers = [g for g in gainers if g["symbol"] not in excluded_symbols][:10]
        actives = [a for a in actives if a["symbol"] not in excluded_symbols][:10]
        losers = [l for l in losers if l["symbol"] not in excluded_symbols][:8]
        trending_us = [s for s in trending_us if s not in excluded_symbols][:10]

        # -------- Stage 1B: LLM Shortlist of 6 high-potential candidates --------
        macro_str = "、".join(f"{m['label']} {m['price']} ({m['change_pct']:+.2f}%)" for m in macros)
        sector_str = "、".join(f"{s['label']}({s['symbol']}) {s['change_pct']:+.2f}%" for s in sectors_sorted)
        gainers_str = ", ".join(f"{g['symbol']}({g['name'][:18]}, ${g['price']}, {g['change_pct']:+.1f}%, 市值{g['market_cap_b']}B)" for g in gainers[:8])
        actives_str = ", ".join(f"{a['symbol']}({a['name'][:18]}, ${a['price']}, {a['change_pct']:+.1f}%)" for a in actives[:8])
        losers_str = ", ".join(f"{l['symbol']}({l['name'][:18]}, ${l['price']}, {l['change_pct']:+.1f}%, 市值{l['market_cap_b']}B)" for l in losers[:6])
        news_str = "\n".join(f"- [{h['feed']}|{h['source']}] {h['title']}" for h in headlines[:32])

        stage1_prompt = (
            "你是顶级多策略对冲基金的每日机会雷达筛选官。请基于过去 24 小时的真实全市场资金流、行业轮动、领涨/活跃/超跌榜单与突发催化新闻，"
            "挑选 **6 只最值得进入深度量化核验的潜在投资/换仓候选标的**。\n\n"
            f"【必须排除的已有持仓/观察股（严禁入选）】：{', '.join(sorted(excluded_symbols))}\n"
            f"【宏观快照】：{macro_str}\n"
            f"【美股行业 ETF 强弱排序（领涨→领跌）】：{sector_str}\n"
            f"【Yahoo 实时领涨榜（大中盘流动性股）】：{gainers_str or '无'}\n"
            f"【Yahoo 成交活跃榜】：{actives_str or '无'}\n"
            f"【Yahoo 大中盘超跌榜（逆向候选）】：{losers_str or '无'}\n"
            f"【Yahoo 美股热搜趋势】：{', '.join(trending_us) or '无'}\n"
            f"【日股催化新闻提及代码】：{', '.join(jp_codes) or '无'}\n"
            f"【近 24 小时美日市场热点与催化新闻】：\n{news_str}\n\n"
            "挑选原则：\n"
            "1. 不局限任何行业与题材（可以是 AI/电力/公用事业/金融/医药/消费/工业/军工/能源/日股龙头等任意方向），优先选择具备【过去 24 小时明确资金流向或消息催化】的真实大中盘流动股或主题 ETF；\n"
            "2. 6 只候选应尽量覆盖不同逻辑（例如：强势催化突破 + 板块轮动受益 + 优质大盘错杀逆向 + 如新闻有催化可含 1-2 只东证日股 `XXXX.T`）；\n"
            "3. 严禁挑选已在排除列表里的股票，严禁编造不存在的代码。\n"
            '只输出合法 JSON：{"candidates": [{"symbol": "代码如 ORCL 或 7011.T", "market": "US"|"JP", "hint_reason": "一句话入选初筛原因"}]}'
        )

        stage1_res = await _call_gemini_or_openai_json(
            client,
            settings,
            stage1_prompt,
            system_role="You are an institutional equity opportunity screener returning valid JSON only.",
            timeout=25.0,
        )

        shortlist: List[Tuple[str, str, str]] = []
        seen_c: Set[str] = set(excluded_symbols)
        if stage1_res and isinstance(stage1_res.get("candidates"), list):
            for c in stage1_res["candidates"]:
                sym = str(c.get("symbol") or "").strip().upper()
                mkt = str(c.get("market") or ("JP" if sym.endswith(".T") else "US")).strip().upper()
                if mkt == "JP" and sym.isdigit() and len(sym) == 4:
                    sym = f"{sym}.T"
                if sym and sym not in seen_c:
                    seen_c.add(sym)
                    shortlist.append((sym, mkt, str(c.get("hint_reason") or "").strip()))

        # Ensure we always have enough verified candidates even if Stage 1 returned fewer
        for g in gainers[:3] + actives[:3] + losers[:2]:
            if len(shortlist) >= 7:
                break
            if g["symbol"] not in seen_c:
                seen_c.add(g["symbol"])
                shortlist.append((g["symbol"], "US", f"实时{g['bucket']}榜 ({g['change_pct']:+.1f}%)"))
        for sym in trending_us[:3]:
            if len(shortlist) >= 7:
                break
            if sym not in seen_c:
                seen_c.add(sym)
                shortlist.append((sym, "US", "Yahoo 美股实时热搜"))
        for code in jp_codes[:2]:
            if len(shortlist) >= 8:
                break
            if code not in seen_c:
                seen_c.add(code)
                shortlist.append((code, "JP", "日股 24h 催化新闻提及"))

        # -------- Stage 2A: Real quantitative & news verification for every candidate --------
        enrich_res = await asyncio.gather(
            *(_enrich_candidate(client, sym, mkt, hint) for sym, mkt, hint in shortlist[:7]),
            return_exceptions=True,
        )
        enriched = [e for e in enrich_res if isinstance(e, dict)]

        if not enriched:
            return _build_fallback_report(report_date_jst, macros, sectors_sorted, [], portfolio_summary)

        # -------- Stage 2B: Deep Personalized Company Research & Rotation Report --------
        cand_blocks: List[str] = []
        for c in enriched:
            t = c.get("technicals") or {}
            f_txt = format_fundamentals_for_prompt(c.get("fundamentals") or {}, c["currency"])
            cs = "¥" if c["currency"] == "JPY" else "$"
            hl_txt = " | ".join(f"[{h['source']}] {h['title']}" for h in c["headlines"][:4]) or "暂无24h个股快讯"
            biz_txt = " | ".join(f"[{b['source']}] {b['title']}" for b in (c.get("business_news") or [])[:5]) or "暂无额外产品/研发动态"
            cand_blocks.append(
                f"=== 候选标的：{c['symbol']} ({c['name']}, {c['market']}市场, 币种 {c['currency']}) ===\n"
                f"实时价: {cs}{c['price']} (当日 {c['change_pct']:+.2f}%) | 5日={t.get('ret_5d')}% / 20日={t.get('ret_20d')}% / 60日={t.get('ret_60d')}% | 20日支撑~压力: {cs}{t.get('sup_20d')}~{cs}{t.get('res_20d')} | 初筛线索: {c['hint_reason']}\n"
                f"【公司真实业绩与估值档案】\n{f_txt}\n"
                f"【近 14 天产品/研发/业绩与商业化动态】{biz_txt}\n"
                f"【近 36 小时突发快讯】{hl_txt}"
            )

        stage2_prompt = (
            f"你是一位掌管美日跨市场基本面+事件驱动基金的首席投资官（CIO），今天是日本时间 {now_jst.strftime('%Y-%m-%d %H:%M JST')}。"
            "投资者明确要求：**不要只看大盘和堆砌技术指标，每只推荐的股票必须做深入、个性化的公司基本面剖析**——"
            "必须结合该公司真实的【业绩与财报质量】、【核心产品前景与研发管线】以及【商业化变现预测与估值定价】来讲透为什么值得投！\n\n"
            f"【宏观与行业资金背景】：{macro_str}\n"
            f"【10 大行业 ETF 强弱】：{sector_str}\n"
            f"【用户当前持仓暴露（严禁推荐这些已有股，用于给出换仓/互补建议）】：\n{portfolio_summary}\n\n"
            f"【已完成真实财报、产品动态与价位核验的候选池】：\n" + "\n\n".join(cand_blocks) + "\n\n"
            "硬性写作纪律（必须逐条遵守）：\n"
            "1. **拒绝空泛套话与纯大盘论**：严禁写“基本面稳健、长期前景广阔、具备成长潜力、顺应板块轮动、RSI超卖”这类公式句！所有论点必须扎根于**这家公司独有的商业模式、具体财务数字、具体产品/管线进展和商业化变现路径**。\n"
            "2. **全行业普遍适用的个性化公司深挖标准**（精选 3–4 只，严格出自候选池、绝不编造未给出的假财务数据；无论未来任何一天挑出任何行业的公司，都必须按其自身商业模式逐只拆解）：\n"
            "   - **医药/生物科技类**：拆解核心在研管线/临床与审批节点、老药专利周期 vs 新药商业化峰值收入潜力、毛利率与自由现金流对研发/分红的支撑，以及估值隐含的预期差；\n"
            "   - **科技/AI/软件/半导体类**：拆解核心产品增速与技术迭代壁垒、资本开支与自由现金流剪刀差、客户粘性/订单能见度与商业化 ROI 兑现拐点；\n"
            "   - **制造/汽车/工业/能源/公用事业类**：拆解核心产品周期与产能/订单可见度、市占率与成本/汇率敏感度、利润率弹性及资本回报（回购/分红）；\n"
            "   - **金融/消费/零售及其他行业**：拆解核心营收驱动因子（客单价/同店/净息差/资管规模等）、品牌或渠道护城河、新品类商业化扩张空间及资产质量与现金流回报。\n"
            "3. **严禁堆砌技术面数字**：`technical_setup` 只需 1–2 句用人话讲清当前市场情绪位置和关键支撑/压力锚点即可，把 80% 篇幅留给**业绩质量 + 产品研发与商业化预测 + 预期差 + 反方证伪风险**！\n"
            "4. 每只标的给出明确数字价位（`entry_zone` / `target_zone` / `stop_loss`）与针对用户真实仓位的 `portfolio_fit` 换仓建议。\n\n"
            "请只输出合法 JSON：\n"
            '{"market_regime": "2-3句精炼交代过去24小时市场情绪主线与跨行业资金流向（作为背景，不要喧宾夺主）", '
            '"hot_themes": [{"theme": "核心产业/交易主线", "analysis": "2句拆解背后的商业化驱动力、产业景气度与持续性判断"}], '
            '"opportunities": [{'
            '"symbol": "必须来自候选池的精确代码", '
            '"theme_tag": "具体细分行业与核心产品线", '
            '"opportunity_type": "业绩反转突破"|"研发管线催化"|"估值错杀修复"|"商业化加速"|"防御现金流配置", '
            '"conviction_score": 70-96整数, '
            '"why_now": "2句：过去24小时具体发生了什么边际变化，为什么此刻是介入/观察窗口", '
            '"earnings_valuation": "3句：深度拆解该公司真实营收/盈利增速、毛利/营业利润率、自由现金流、近几季EPS超/不及预期表现以及当前Forward PE/EV-EBITDA估值隐含的市场预期", '
            '"product_rd_commercial": "3-4句：个性化深度剖析该公司的核心产品竞争力、研发管线/技术迭代进展、未来1-3年商业化变现空间与盈利兑现路径（禁止泛泛而谈）", '
            '"variant_view": "2句：市场当前的认知盲区或预期差究竟在哪里", '
            '"technical_setup": "1-2句：当前筹码情绪位置与关键支撑/压力位参考（少报指标数字，直给结论）", '
            '"entry_zone": "具体介入观察价格区间", '
            '"target_zone": "结合估值与华尔街目标价给出的中期目标区间", '
            '"stop_loss": "具体止损/基本面或价位证伪线", '
            '"key_risk": "2句：针对该公司业务的锋利反方风险（例如临床失败、专利悬崖恶化、资本开支吞噬现金流、竞争格局恶化等具体证伪信号）", '
            '"portfolio_fit": "1-2句：与用户当前持仓的互补或具体换仓建议"'
            '}], '
            '"rotation_advice": "3句：结合用户当前真实仓位结构（重仓集中度、杠杆损耗、行业暴露），给出务实的换仓与组合升级路径"}'
        )

        stage2_res = await _call_gemini_or_openai_json(
            client,
            settings,
            stage2_prompt,
            system_role="You are a sharp buy-side CIO writing concrete, data-backed equity opportunity reports in Chinese JSON.",
            timeout=65.0,
        )

        if not stage2_res or not isinstance(stage2_res.get("opportunities"), list):
            return _build_fallback_report(report_date_jst, macros, sectors_sorted, enriched, portfolio_summary)

        enriched_map = {c["symbol"]: c for c in enriched}
        final_picks: List[Dict[str, Any]] = []
        used_syms: Set[str] = set()
        for opp in stage2_res["opportunities"]:
            sym = str(opp.get("symbol") or "").strip().upper()
            if sym not in enriched_map or sym in used_syms or sym in excluded_symbols:
                continue
            used_syms.add(sym)
            c = enriched_map[sym]
            final_picks.append(
                {
                    "symbol": sym,
                    "name": c["name"],
                    "market": c["market"],
                    "price": c["price"],
                    "change_pct": c["change_pct"],
                    "currency": c["currency"],
                    "theme_tag": str(opp.get("theme_tag") or "市场热点").strip(),
                    "opportunity_type": str(opp.get("opportunity_type") or "机会挖掘").strip(),
                    "conviction_score": max(60, min(98, int(opp.get("conviction_score") or 80))),
                    "why_now": str(opp.get("why_now") or "").strip(),
                    "earnings_valuation": str(opp.get("earnings_valuation") or "").strip(),
                    "product_rd_commercial": str(opp.get("product_rd_commercial") or "").strip(),
                    "variant_view": str(opp.get("variant_view") or "").strip(),
                    "technical_setup": str(opp.get("technical_setup") or "").strip(),
                    "entry_zone": str(opp.get("entry_zone") or "").strip(),
                    "target_zone": str(opp.get("target_zone") or "").strip(),
                    "stop_loss": str(opp.get("stop_loss") or "").strip(),
                    "key_risk": str(opp.get("key_risk") or "").strip(),
                    "portfolio_fit": str(opp.get("portfolio_fit") or "").strip(),
                    "technicals": c.get("technicals") or {},
                    "fundamentals": c.get("fundamentals") or {},
                    "headlines": c.get("headlines") or [],
                }
            )

        # Guarantee at least 3 verified picks if LLM filtered down too aggressively
        if len(final_picks) < 3:
            fb = _build_fallback_report(report_date_jst, macros, sectors_sorted, enriched, portfolio_summary)
            for p in fb["opportunities"]:
                if p["symbol"] not in used_syms and len(final_picks) < 3:
                    used_syms.add(p["symbol"])
                    final_picks.append(p)

        return {
            "report_date_jst": report_date_jst,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "title": f"🧭 {report_date_jst} 每日潜在机会与换仓研报（精选 {len(final_picks)} 只）",
            "market_regime": str(stage2_res.get("market_regime") or "").strip(),
            "hot_themes": stage2_res.get("hot_themes") or [],
            "opportunities": final_picks,
            "rotation_advice": str(stage2_res.get("rotation_advice") or "").strip(),
            "macro_snapshot": macros,
            "sector_snapshot": sectors_sorted,
            "used_llm": True,
        }
