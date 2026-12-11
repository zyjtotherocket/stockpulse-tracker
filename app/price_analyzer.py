"""Rapid real-time analysis engine bundled with ±3% price-alert notifications."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional

import httpx

from app.config import AppSettings
from app.database import Database
from app.news_fetcher import fetch_news_for_stock
from app.price_fetcher import DEFAULT_HEADERS, parse_yahoo_chart_payload

logger = logging.getLogger("stock_tracker.analyzer")

US_BENCHMARKS = [
    ("^IXIC", "纳斯达克"),
    ("^GSPC", "标普500"),
    ("^SOX", "费城半导体"),
]

JP_BENCHMARKS = [
    ("^N225", "日经225"),
    ("JPY=X", "美元/日元"),
]


async def _fetch_benchmark_one(
    client: httpx.AsyncClient,
    symbol: str,
    label: str,
) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "1d", "range": "2d"},
            headers=DEFAULT_HEADERS,
            timeout=6.0,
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


async def fetch_market_context(
    client: httpx.AsyncClient,
    market: str,
) -> List[Dict[str, Any]]:
    pairs = JP_BENCHMARKS if market.upper() == "JP" else US_BENCHMARKS
    results = await asyncio.gather(
        *(_fetch_benchmark_one(client, sym, lbl) for sym, lbl in pairs),
        return_exceptions=True,
    )
    return [r for r in results if isinstance(r, dict)]


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


def _intraday_position_note(quote: Dict[str, Any]) -> str:
    price = quote.get("price")
    hi = quote.get("day_high")
    lo = quote.get("day_low")
    if price is None or hi is None or lo is None or hi <= lo:
        return "盘前/盘后或日内区间数据有限"
    pos = (float(price) - float(lo)) / (float(hi) - float(lo))
    if pos <= 0.2:
        return "当前贴近日内最低点，抛压仍占上风"
    if pos >= 0.8:
        return "当前贴近日内最高点，买盘动能强劲"
    return f"位于今日振幅的 {int(pos * 100)}% 分位附近"


def _build_fallback_analysis(
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    benchmarks: List[Dict[str, Any]],
    headlines: List[Dict[str, Any]],
) -> Dict[str, str]:
    pct = float(quote.get("change_pct") or 0.0)
    bm_text = "、".join(f"{b['label']} {b['change_pct']:+.2f}%" for b in benchmarks) or "暂无大盘数据"
    pos_note = _intraday_position_note(quote)

    # Check if move aligns strongly with benchmark
    same_dir_bm = [b for b in benchmarks if b["change_pct"] * pct > 0 and abs(b["change_pct"]) >= 1.0]
    if stock["symbol"] == "SOXL":
        driver_tag = "板块杠杆共振"
        cause = f"SOXL 为半导体 3 倍杠杆 ETF，同期参照：{bm_text}。"
    elif headlines:
        driver_tag = "消息与大盘共振" if same_dir_bm else "个股消息驱动"
        cause = f"最新相关动态：「{headlines[0]['title'][:55]}」（{headlines[0]['source']}）；大盘参照：{bm_text}。"
    elif same_dir_bm:
        driver_tag = "大盘板块联动"
        cause = f"未见突发重大个股公告，走势主要受大盘/板块带动（{bm_text}）。"
    else:
        driver_tag = "情绪/资金波动"
        cause = f"暂未检索到突发重大公告，疑似资金面或盘前盘后流动性波动（同期 {bm_text}）。"

    nature = f"当前波动 {pct:+.2f}%，{pos_note}。"
    watch_point = "建议留意后续成交量配合及是否出现官方 8-K / 权威媒体跟进确认。"
    return {
        "driver_tag": driver_tag,
        "cause": cause,
        "nature": nature,
        "watch_point": watch_point,
        "benchmarks_summary": bm_text,
        "used_llm": "false",
    }


async def generate_rapid_price_analysis(
    db: Database,
    settings: AppSettings,
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    reason: str = "",
) -> Dict[str, str]:
    """
    Generate a fast (~3-6s) cause + nature + watch-point analysis whenever a stock moves >= ±3%.
    Always returns a clean dict (graceful fallback if LLM is disabled or times out).
    """
    sym = stock["symbol"]
    market = stock["market"]

    async with httpx.AsyncClient(follow_redirects=True) as client:
        # Fetch live benchmarks + freshest breaking headlines concurrently
        bm_task = fetch_market_context(client, market)
        news_task = fetch_news_for_stock(client, stock, max_age_hours=6)
        benchmarks, live_news = await asyncio.gather(bm_task, news_task, return_exceptions=True)

        if not isinstance(benchmarks, list):
            benchmarks = []
        if not isinstance(live_news, list):
            live_news = []

        # Merge with recent DB news (high-score items from the last few hours)
        db_news = db.list_news(limit=6, symbol=sym)
        seen_titles = set()
        headlines: List[Dict[str, Any]] = []
        for item in live_news[:6]:
            t = item["title"]
            if t not in seen_titles:
                seen_titles.add(t)
                age = f"{int(item['age_minutes'])}m前" if item.get("age_minutes") is not None else "近期"
                headlines.append({"title": t, "source": item.get("source", ""), "age": age})
        for row in db_news:
            t = row["title"]
            if t not in seen_titles and len(headlines) < 7:
                seen_titles.add(t)
                headlines.append(
                    {
                        "title": t,
                        "source": row.get("source", ""),
                        "age": f"权重{row.get('final_score', 0)}",
                    }
                )

        fallback = _build_fallback_analysis(stock, quote, benchmarks, headlines)

        provider = settings.llm_provider.lower()
        api_key = settings.llm_api_key.strip()
        if provider not in {"gemini", "openai"} or not api_key:
            return fallback

        bm_line = "、".join(f"{b['label']} {b['change_pct']:+.2f}%" for b in benchmarks) or "暂无"
        news_lines = "\n".join(
            f"- [{h['source']} · {h['age']}] {h['title']}" for h in headlines[:6]
        ) or "- 过去 6 小时内未抓到新突发个股新闻"

        pos_text = "未录入持仓"
        if stock.get("shares") and stock.get("avg_cost") and quote.get("price") is not None:
            sh = float(stock["shares"])
            cost = float(stock["avg_cost"])
            cur = float(quote["price"])
            pnl_pct = ((cur - cost) / cost) * 100.0 if cost else 0.0
            pos_text = f"{sh:g} 股，成本 {cost}，当前浮盈亏 {pnl_pct:+.2f}%"

        prompt = (
            "你是一位资深美股/日股交易台实时研究员。一只自选股刚刚触发了 ±3% 以上异动提醒，"
            "请基于以下实时行情、大盘板块对照与最新突发新闻，给出极精炼、高密度的【秒级快速分析】，"
            "帮助投资者 5 秒内看懂为什么波动以及接下来该重点观察什么。\n\n"
            f"标的：{sym} ({stock.get('name', '')}, {market}市场)\n"
            f"最新价：{quote.get('price')} {quote.get('currency', '')}（昨收 {quote.get('previous_close')}，涨跌幅 {quote.get('change_pct'):+.2f}%）\n"
            f"市场阶段：{quote.get('market_state')} | 日内位置：{_intraday_position_note(quote)}\n"
            f"触发条件：{reason or '突破 ±3% 阈值'}\n"
            f"用户持仓：{pos_text}\n"
            f"同期大盘/板块/汇率：{bm_line}\n"
            f"最新相关资讯（近 6 小时）：\n{news_lines}\n\n"
            "要求：\n"
            "1. 绝不编造未在资讯中出现的具体数字或财报数据；若无明显个股新消息，直接诚实判断为大盘/板块/汇率/杠杆或盘前流动性驱动。\n"
            "2. 每项 1 句话、直奔重点，适合手机 Telegram 一眼看完，不给盲目买卖指令，但给出客观关键观察位/风险点。\n"
            "只输出合法 JSON：\n"
            '{"driver_tag": "个股消息驱动"|"大盘板块联动"|"板块杠杆共振"|"汇率宏观驱动"|"流动性/情绪波动", '
            '"cause": "一句话说明核心波动主因（结合消息或大盘/汇率对照）", '
            '"nature": "一句话判断属于基本面实质变化还是短期情绪/技术面/杠杆放大", '
            '"watch_point": "一句话结合持仓状态与日内位置给出接下来最值得盯的观察点"}'
        )

        try:
            llm_data: Optional[Dict[str, Any]] = None
            if provider == "gemini":
                model = settings.llm_model or "gemini-3.5-flash-lite"
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = await client.post(
                    url,
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.15, "responseMimeType": "application/json"},
                    },
                    timeout=12.0,
                )
                if resp.status_code == 200:
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    llm_data = _extract_json(text)
                else:
                    logger.warning("Gemini rapid analysis HTTP %s: %s", resp.status_code, resp.text[:160])
            elif provider == "openai":
                url = f"{settings.llm_base_url}/chat/completions"
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": settings.llm_model or "gpt-4o-mini",
                        "temperature": 0.15,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": "You are a concise equity desk analyst returning valid JSON only."},
                            {"role": "user", "content": prompt},
                        ],
                    },
                    timeout=12.0,
                )
                if resp.status_code == 200:
                    text = resp.json()["choices"][0]["message"]["content"]
                    llm_data = _extract_json(text)

            if llm_data and llm_data.get("cause"):
                return {
                    "driver_tag": str(llm_data.get("driver_tag") or fallback["driver_tag"]).strip(),
                    "cause": str(llm_data.get("cause") or fallback["cause"]).strip(),
                    "nature": str(llm_data.get("nature") or fallback["nature"]).strip(),
                    "watch_point": str(llm_data.get("watch_point") or fallback["watch_point"]).strip(),
                    "benchmarks_summary": bm_line,
                    "used_llm": "true",
                }
        except Exception as exc:
            logger.warning("Rapid price analysis LLM error for %s, using fallback: %s", sym, exc)

        return fallback
