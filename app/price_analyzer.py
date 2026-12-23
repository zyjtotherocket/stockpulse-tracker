"""Comprehensive buy-side price fluctuation analysis & multi-scenario forecasting engine."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import AppSettings
from app.database import Database
from app.fundamentals import (
    fetch_company_business_news,
    fetch_company_fundamentals,
    format_fundamentals_for_prompt,
)
from app.news_fetcher import HEADERS, _split_google_news_title, fetch_news_for_stock
from app.price_fetcher import (
    CNBC_QUOTE_URL,
    DEFAULT_HEADERS,
    _parse_num,
    _to_cnbc_symbol,
    parse_yahoo_chart_payload,
)

CNBC_MACRO_MAP = {
    "^IXIC": ".IXIC",
    "^GSPC": ".SPX",
    "^SOX": ".SOX",
    "^VIX": ".VIX",
    "^TNX": "US10Y",
    "^N225": ".N225",
    "JPY=X": "JPY=",
}
CNBC_3M_CHART_URL = "https://ts-api.cnbc.com/harmony/app/charts/3M.json"

logger = logging.getLogger("stock_tracker.analyzer")

US_MACRO_BENCHMARKS = [
    ("^IXIC", "纳斯达克"),
    ("^GSPC", "标普500"),
    ("^SOX", "费城半导体"),
    ("^VIX", "VIX恐慌指数"),
    ("^TNX", "10年美债收益率"),
]

JP_MACRO_BENCHMARKS = [
    ("^N225", "日经225"),
    ("JPY=X", "美元/日元"),
    ("^GSPC", "标普500"),
    ("^TNX", "10年美债收益率"),
]

# Stock-specific peer baskets for relative-strength (Alpha vs Beta) attribution
PEER_MAP: Dict[str, List[Tuple[str, str]]] = {
    "ANT": [("NVDA", "英伟达"), ("GOOGL", "谷歌"), ("MSFT", "微软")],
    "GOOGL": [("MSFT", "微软"), ("META", "Meta"), ("NVDA", "英伟达")],
    "GOOG": [("MSFT", "微软"), ("META", "Meta"), ("NVDA", "英伟达")],
    "GGLL": [("GOOGL", "谷歌正股"), ("MSFT", "微软"), ("META", "Meta")],
    "SOXL": [("NVDA", "英伟达"), ("AVGO", "博通"), ("TSM", "台积电")],
    "CSCO": [("ANET", "Arista"), ("AVGO", "博通"), ("HPE", "惠普企业")],
    "6902.T": [("7203.T", "丰田汽车"), ("7267.T", "本田")],
    "4188.T": [("4063.T", "信越化学"), ("4005.T", "住友化学")],
    "5332.T": [("5938.T", "LIXIL"), ("1925.T", "大和房屋")],
}

# Industry & sentiment real-time news queries (24h) tailored to each stock's sector
INDUSTRY_NEWS_QUERIES: Dict[str, Tuple[str, str]] = {
    "ANT": ('(AI OR "artificial intelligence" OR OpenAI OR Anthropic OR cloud OR regulation) (stocks OR sentiment OR valuation OR competition) when:1d', "en"),
    "GOOGL": ('(AI OR search OR "Big Tech" OR cloud OR antitrust OR "digital ads") (stocks OR sentiment OR rotation) when:1d', "en"),
    "GOOG": ('(AI OR search OR "Big Tech" OR cloud OR antitrust OR "digital ads") (stocks OR sentiment OR rotation) when:1d', "en"),
    "GGLL": ('(AI OR Google OR "Big Tech" OR cloud OR antitrust) (stocks OR sentiment OR rotation) when:1d', "en"),
    "SOXL": ('(semiconductor OR "AI chips" OR Nvidia OR TSMC OR Broadcom OR ASML OR tariff OR "export control") stocks when:1d', "en"),
    "CSCO": ('(networking OR cybersecurity OR "AI infrastructure" OR "enterprise IT" OR cloud) stocks when:1d', "en"),
    "6902.T": ("(自動車 OR トヨタ OR EV OR 関税 OR 部品 OR 円安) 株 when:1d", "ja"),
    "4188.T": ("(化学 OR 素材 OR 半導体材料 OR 石油化学 OR 円安) 日本株 when:1d", "ja"),
    "5332.T": ("(住宅設備 OR 建設 OR 中国経済 OR 米国住宅 OR 消費) 日本株 when:1d", "ja"),
}


async def fetch_industry_sentiment_news(
    client: httpx.AsyncClient,
    symbol: str,
    market: str,
) -> List[Dict[str, str]]:
    """Fetch 24h sector/industry news and market sentiment headlines for broader context."""
    sym = symbol.upper()
    if sym in INDUSTRY_NEWS_QUERIES:
        query, lang = INDUSTRY_NEWS_QUERIES[sym]
    elif market.upper() == "JP":
        query, lang = ("(日経平均 OR 東証 OR 市場心理 OR 外国人投資家 OR 円安) 株 when:1d", "ja")
    else:
        query, lang = ('("stock market" OR "sector rotation" OR "wall street sentiment" OR Fed) stocks when:1d', "en")

    if lang == "ja":
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ja&gl=JP&ceid=JP:ja"
    else:
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"

    items: List[Dict[str, str]] = []
    try:
        resp = await client.get(url, headers=HEADERS, timeout=8.0)
        if resp.status_code != 200 or not resp.text:
            return items
        root = ET.fromstring(resp.text)
        for node in root.findall(".//item")[:8]:
            raw_title = (node.findtext("title") or "").strip()
            src_el = node.find("source")
            src_txt = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
            title, source = _split_google_news_title(raw_title, src_txt)
            if title:
                items.append({"source": source, "title": title})
    except Exception as exc:
        logger.debug("Industry news fetch failed for %s: %s", sym, exc)
    return items


async def _fetch_benchmark_one(
    client: httpx.AsyncClient,
    symbol: str,
    label: str,
) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "1d", "range": "1d"},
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


async def _fetch_cnbc_benchmarks(
    client: httpx.AsyncClient,
    pairs: List[Tuple[str, str]],
) -> Dict[str, Dict[str, Any]]:
    if not pairs:
        return {}
    cnbc_to_orig: Dict[str, Tuple[str, str]] = {}
    cnbc_syms: List[str] = []
    for sym, label in pairs:
        csym = CNBC_MACRO_MAP.get(sym, _to_cnbc_symbol(sym))
        cnbc_to_orig[csym.upper()] = (sym, label)
        cnbc_syms.append(csym)

    out: Dict[str, Dict[str, Any]] = {}
    try:
        resp = await client.get(
            CNBC_QUOTE_URL,
            params={
                "symbols": "|".join(cnbc_syms),
                "requestMethod": "itv",
                "noform": "1",
                "partnerId": "2",
                "output": "json",
            },
            headers=DEFAULT_HEADERS,
            timeout=8.0,
        )
        if resp.status_code != 200:
            return out
        raw = (resp.json().get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
        if isinstance(raw, dict):
            raw = [raw]
        for q in raw:
            csym = str(q.get("symbol") or "").upper()
            orig = cnbc_to_orig.get(csym)
            if not orig:
                continue
            px = _parse_num(q.get("last"))
            chg_pct = _parse_num(q.get("change_pct"))
            if px is not None:
                out[orig[0]] = {
                    "symbol": orig[0],
                    "label": orig[1],
                    "price": round(px, 4),
                    "change_pct": round(chg_pct or 0.0, 2),
                }
    except Exception:
        pass
    return out


async def fetch_market_and_peer_context(
    client: httpx.AsyncClient,
    symbol: str,
    market: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    macro_pairs = JP_MACRO_BENCHMARKS if market.upper() == "JP" else US_MACRO_BENCHMARKS
    peer_pairs = PEER_MAP.get(symbol.upper(), [])

    # Primary: single fast CNBC batch call for all macro indices & peers
    cnbc_map = await _fetch_cnbc_benchmarks(client, macro_pairs + peer_pairs)
    macros = [cnbc_map[s] for s, _ in macro_pairs if s in cnbc_map]
    peers = [cnbc_map[s] for s, _ in peer_pairs if s in cnbc_map]
    if macros:
        return macros, peers

    # Failover: Yahoo v8
    macro_tasks = [_fetch_benchmark_one(client, s, l) for s, l in macro_pairs]
    peer_tasks = [_fetch_benchmark_one(client, s, l) for s, l in peer_pairs]
    all_res = await asyncio.gather(*(macro_tasks + peer_tasks), return_exceptions=True)

    n_macro = len(macro_tasks)
    macros = [r for r in all_res[:n_macro] if isinstance(r, dict)]
    peers = [r for r in all_res[n_macro:] if isinstance(r, dict)]
    return macros, peers


async def fetch_technical_profile(
    client: httpx.AsyncClient,
    symbol: str,
    current_price: Optional[float] = None,
    current_volume: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch 3-month daily OHLCV bars (CNBC primary + Yahoo failover) and compute indicators."""
    profile: Dict[str, Any] = {}
    bars: List[Tuple[float, float, float, int]] = []
    meta: Dict[str, Any] = {}
    try:
        # Primary: CNBC 3M daily bars
        try:
            csym = _to_cnbc_symbol(symbol)
            r_cnbc = await client.get(
                CNBC_3M_CHART_URL,
                params={"symbol": csym},
                headers=DEFAULT_HEADERS,
                timeout=8.0,
            )
            if r_cnbc.status_code == 200:
                p_bars = (r_cnbc.json().get("barData") or {}).get("priceBars") or []
                for b in p_bars[-90:]:
                    cf = _parse_num(b.get("close"))
                    if cf is None:
                        continue
                    hf = _parse_num(b.get("high")) or cf
                    lf = _parse_num(b.get("low")) or cf
                    vf = int(_parse_num(b.get("volume")) or 0)
                    bars.append((cf, hf, lf, vf))
        except Exception:
            bars = []

        # Failover: Yahoo Finance v8 3mo daily bars
        if len(bars) < 5:
            resp = await client.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"interval": "1d", "range": "3mo", "includePrePost": "false"},
                headers=DEFAULT_HEADERS,
                timeout=8.0,
            )
            if resp.status_code == 200:
                results = (resp.json().get("chart") or {}).get("result") or []
                if results:
                    item = results[0]
                    meta = item.get("meta") or {}
                    q0 = ((item.get("indicators") or {}).get("quote") or [{}])[0]
                    raw_c = q0.get("close") or []
                    raw_h = q0.get("high") or []
                    raw_l = q0.get("low") or []
                    raw_v = q0.get("volume") or []
                    for c, h, l, v in zip(raw_c, raw_h, raw_l, raw_v):
                        if c is None:
                            continue
                        cf = float(c)
                        hf = float(h) if h is not None else cf
                        lf = float(l) if l is not None else cf
                        vf = int(v) if v is not None else 0
                        bars.append((cf, hf, lf, vf))

        if len(bars) < 5:
            return profile

        closes = [b[0] for b in bars]
        highs = [b[1] for b in bars]
        lows = [b[2] for b in bars]
        vols = [b[3] for b in bars]

        px = float(current_price) if current_price is not None else closes[-1]
        # Append live price if meaningfully different from last daily close
        eff_closes = closes + ([px] if abs(px - closes[-1]) > 1e-4 else [])

        def _sma(arr: List[float], n: int) -> Optional[float]:
            if len(arr) < n:
                return None
            return round(sum(arr[-n:]) / n, 2)

        ma5 = _sma(eff_closes, 5)
        ma20 = _sma(eff_closes, 20)
        ma60 = _sma(eff_closes, 60)

        # RSI(14)
        rsi14 = None
        if len(eff_closes) >= 15:
            diffs = [eff_closes[i] - eff_closes[i - 1] for i in range(1, len(eff_closes))]
            recent14 = diffs[-14:]
            gains = sum(d for d in recent14 if d > 0) / 14.0
            losses = sum(-d for d in recent14 if d < 0) / 14.0
            if losses == 0:
                rsi14 = 100.0
            else:
                rs = gains / losses
                rsi14 = round(100.0 - (100.0 / (1.0 + rs)), 1)

        # ATR(14) — Average True Range for realistic 1-5 day expected move bounds
        atr14 = None
        atr_pct = None
        if len(bars) >= 15:
            trs = []
            for i in range(1, len(bars)):
                prev_c = bars[i - 1][0]
                _, hi, lo, _ = bars[i]
                tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
                trs.append(tr)
            atr_val = sum(trs[-14:]) / min(14, len(trs))
            atr14 = round(atr_val, 2)
            atr_pct = round((atr_val / px) * 100.0, 2) if px else None

        # Multi-horizon returns
        def _ret(days: int) -> Optional[float]:
            if len(closes) <= days or closes[-1 - days] == 0:
                return None
            return round(((px - closes[-1 - days]) / closes[-1 - days]) * 100.0, 2)

        ret_5d = _ret(5)
        ret_20d = _ret(20)
        ret_60d = _ret(min(60, len(closes) - 1))

        # Volume ratio vs 20-day average
        valid_vols = [v for v in vols[:-1][-20:] if v > 0]
        avg_vol_20 = (sum(valid_vols) / len(valid_vols)) if valid_vols else None
        cur_vol = current_volume if current_volume else (vols[-1] if vols else None)
        vol_ratio = round(cur_vol / avg_vol_20, 2) if (cur_vol and avg_vol_20) else None

        # Swing Support & Resistance levels (5d & 20d & 60d)
        sup_5d = round(min(lows[-5:]), 2)
        res_5d = round(max(highs[-5:]), 2)
        sup_20d = round(min(lows[-20:]), 2) if len(lows) >= 10 else sup_5d
        res_20d = round(max(highs[-20:]), 2) if len(highs) >= 10 else res_5d
        high_52w = meta.get("fiftyTwoWeekHigh")
        low_52w = meta.get("fiftyTwoWeekLow")

        # Trend structure classification
        if ma5 and ma20 and px > ma5 > ma20:
            trend_label = "短中期多头排列"
        elif ma5 and ma20 and px < ma5 < ma20:
            trend_label = "短中期空头压制"
        elif ma20 and px < ma20:
            trend_label = "位于20日均线下方（偏弱震荡）"
        elif ma20 and px >= ma20:
            trend_label = "站上20日均线（偏强震荡）"
        else:
            trend_label = "数据不足"

        # Expected 5-day 1-sigma range using ATR * sqrt(5)
        exp_5d_move = round(atr14 * math.sqrt(5) * 0.75, 2) if atr14 else None

        profile = {
            "bars_count": len(bars),
            "ma5": ma5,
            "ma20": ma20,
            "ma60": ma60,
            "rsi14": rsi14,
            "atr14": atr14,
            "atr_pct": atr_pct,
            "ret_5d": ret_5d,
            "ret_20d": ret_20d,
            "ret_60d": ret_60d,
            "vol_ratio": vol_ratio,
            "sup_5d": sup_5d,
            "res_5d": res_5d,
            "sup_20d": sup_20d,
            "res_20d": res_20d,
            "high_52w": round(float(high_52w), 2) if high_52w else None,
            "low_52w": round(float(low_52w), 2) if low_52w else None,
            "trend_label": trend_label,
            "exp_5d_low": round(max(0.01, px - exp_5d_move), 2) if exp_5d_move else sup_20d,
            "exp_5d_high": round(px + exp_5d_move, 2) if exp_5d_move else res_20d,
        }
    except Exception as exc:
        logger.debug("Technical profile fetch failed for %s: %s", symbol, exc)
    return profile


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
    if pos > 1.0:
        return "已突破今日盘中高点，多头延伸强劲"
    if pos < 0.0:
        return "已跌破今日盘中低点，抛压仍在延续"
    if pos <= 0.2:
        return f"贴近日内低点（{int(pos * 100)}%分位），空头抛压占优"
    if pos >= 0.8:
        return f"贴近日内高点（{int(pos * 100)}%分位），多头动能强劲"
    return f"处于今日振幅 {int(pos * 100)}% 分位"


def _compute_position_context(
    db: Database,
    stock: Dict[str, Any],
    quote: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute exact position P&L and unified USD portfolio weight for tailored risk guidance."""
    shares = stock.get("shares")
    avg_cost = stock.get("avg_cost")
    price = quote.get("price")
    cur = quote.get("currency") or ("JPY" if stock["market"] == "JP" else "USD")
    if not shares or price is None:
        return {"has_position": False, "summary": "未录入持仓（仅观察标的）"}

    try:
        usdjpy = float(db.get_meta("usdjpy_rate", "155.0") or 155.0)
    except ValueError:
        usdjpy = 155.0

    # Calculate total USD portfolio assets (Securities + Multi-currency Cash)
    acct = db.get_portfolio_account()
    total_cash_usd = float(acct.get("cash_usd") or 0.0) + (float(acct.get("cash_jpy") or 0.0) / usdjpy)
    total_usd = total_cash_usd
    for w in db.list_watchlist(enabled_only=False):
        sh = w.get("shares")
        p = w.get("price")
        if w["symbol"] == stock["symbol"]:
            p = price
        if sh and float(sh) > 0 and p is not None:
            mv = float(sh) * float(p)
            w_cur = w.get("currency") or ("JPY" if w["market"] == "JP" else "USD")
            total_usd += (mv / usdjpy) if w_cur == "JPY" else mv

    sh_f = float(shares)
    px_f = float(price)
    mv = sh_f * px_f
    mv_usd = (mv / usdjpy) if cur == "JPY" else mv
    weight_pct = round((mv_usd / total_usd) * 100.0, 1) if total_usd > 0 else 0.0
    cash_wt = round((total_cash_usd / total_usd) * 100.0, 1) if total_usd > 0 else 0.0

    pnl_text = ""
    pnl_pct = None
    if avg_cost:
        cost_f = float(avg_cost)
        pnl = (px_f - cost_f) * sh_f
        pnl_pct = round(((px_f - cost_f) / cost_f) * 100.0, 2) if cost_f else 0.0
        sym_c = "¥" if cur == "JPY" else "$"
        pnl_text = f"成本 {sym_c}{cost_f:g}，当前浮盈亏 {pnl:+,.0f} ({pnl_pct:+.2f}%)"

    weight_tier = "核心重仓" if weight_pct >= 25 else ("中等仓位" if weight_pct >= 10 else "轻仓/卫星仓")
    cash_note = f"，账户可用现金约 ${total_cash_usd:,.0f}（占总资产 {cash_wt:.1f}%）" if total_cash_usd > 0 else ""
    return {
        "has_position": True,
        "shares": sh_f,
        "avg_cost": float(avg_cost) if avg_cost else None,
        "pnl_pct": pnl_pct,
        "weight_pct": weight_pct,
        "weight_tier": weight_tier,
        "market_value_usd": round(mv_usd, 2),
        "summary": f"{sh_f:g} 股（占总资产 {weight_pct:.1f}%，属于{weight_tier}），{pnl_text}{cash_note}",
    }


def _build_fallback_analysis(
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    macros: List[Dict[str, Any]],
    peers: List[Dict[str, Any]],
    tech: Dict[str, Any],
    headlines: List[Dict[str, Any]],
    pos_ctx: Dict[str, Any],
) -> Dict[str, Any]:
    pct = float(quote.get("change_pct") or 0.0)
    cur = quote.get("currency") or ("JPY" if stock["market"] == "JP" else "USD")
    c_sym = "¥" if cur == "JPY" else "$"
    bm_text = "、".join(f"{b['label']} {b['change_pct']:+.2f}%" for b in macros) or "暂无"
    peer_text = "、".join(f"{p['label']} {p['change_pct']:+.2f}%" for p in peers) or "暂无"

    same_dir = [b for b in macros[:3] if b["change_pct"] * pct > 0 and abs(b["change_pct"]) >= 1.0]
    if stock["symbol"] in {"SOXL", "GGLL"}:
        driver_tag = "板块杠杆共振"
        cause = f"{stock['symbol']} 为杠杆 ETF，受正股/板块联动放大影响。同期宏观：{bm_text}；关联标的：{peer_text}。"
    elif headlines:
        driver_tag = "消息与大盘共振" if same_dir else "个股事件驱动"
        cause = f"最新高关联动态：「{headlines[0]['title'][:60]}」（{headlines[0]['source']}）；同期大盘：{bm_text}。"
    elif same_dir:
        driver_tag = "大盘板块联动"
        cause = f"未见突发个股公告，走势主要跟随大盘/板块及宏观情绪波动（{bm_text}）。"
    else:
        driver_tag = "流动性/技术面波动"
        cause = f"暂未发现新个股突发公告，疑似资金换手或盘前盘后流动性偏薄所致（同期 {bm_text}）。"

    rsi = tech.get("rsi14")
    ma20 = tech.get("ma20")
    vol_r = tech.get("vol_ratio")
    tech_summary = (
        f"形态：{tech.get('trend_label', '震荡')}；{_intraday_position_note(quote)}。"
        + (f" RSI(14)={rsi}，" if rsi is not None else "")
        + (f"MA20={c_sym}{ma20}，" if ma20 is not None else "")
        + (f"量比={vol_r}x。" if vol_r is not None else "")
    )
    sup = tech.get("sup_20d") or tech.get("sup_5d")
    res = tech.get("res_20d") or tech.get("res_5d")
    lo5 = tech.get("exp_5d_low")
    hi5 = tech.get("exp_5d_high")

    forecast_text = (
        f"基准情景(55%)：未来1-5日大概率在 {c_sym}{lo5} ~ {c_sym}{hi5} 区间震荡消化；"
        f"乐观情景(25%)：若放量突破 {c_sym}{res} 压力位有望修复上行；"
        f"风险情景(20%)：若跌破 {c_sym}{sup} 关键支撑需防进一步下探。"
    )
    strategy = (
        f"持仓视角（{pos_ctx['summary']}）：重点盯紧 {c_sym}{sup} 支撑与 {c_sym}{res} 压力位的量能确认，避免在情绪极端时盲目追涨杀跌。"
    )

    return {
        "driver_tag": driver_tag,
        "executive_summary": f"{stock['symbol']} 波动 {pct:+.2f}%，核心属性偏「{driver_tag}」，需结合行业消息延续性与市场情绪变化判断。",
        "cause": cause,
        "fundamental_news": cause,
        "sentiment_mood": f"当前同业表现（{peer_text}）与宏观情绪（{bm_text}）分化明显，{_intraday_position_note(quote)}，资金博弈情绪仍偏敏感。",
        "nature": tech_summary,
        "technical_flow": tech_summary,
        "macro_peer": f"宏观基准：{bm_text}；同业对照：{peer_text}。",
        "forecast_base": f"55% 概率在 {c_sym}{lo5} ~ {c_sym}{hi5} 区间震荡消化",
        "forecast_bull": f"25% 概率在情绪修复后向上测试 {c_sym}{res} 一线",
        "forecast_bear": f"20% 概率情绪继续恶化并考验 {c_sym}{sup} 支撑位",
        "forecast_summary": forecast_text,
        "watch_point": strategy,
        "position_strategy": strategy,
        "benchmarks_summary": bm_text,
        "peers_summary": peer_text,
        "technicals": tech,
        "position": pos_ctx,
        "used_llm": "false",
    }


async def generate_rapid_price_analysis(
    db: Database,
    settings: AppSettings,
    stock: Dict[str, Any],
    quote: Dict[str, Any],
    reason: str = "",
) -> Dict[str, Any]:
    """
    Generate a comprehensive multi-dimensional analysis & 1-5 day scenario forecast
    combining technicals (MA/RSI/ATR/Volume/Support-Resistance), macro/peers, news,
    and user position weight/cost basis.
    """
    sym = stock["symbol"]
    market = stock["market"]
    cur = quote.get("currency") or ("JPY" if market == "JP" else "USD")
    c_sym = "¥" if cur == "JPY" else "$"

    async with httpx.AsyncClient(follow_redirects=True) as client:
        ctx_task = fetch_market_and_peer_context(client, sym, market)
        tech_task = fetch_technical_profile(
            client, sym, current_price=quote.get("price"), current_volume=quote.get("volume")
        )
        news_task = fetch_news_for_stock(client, stock, max_age_hours=24)
        ind_news_task = fetch_industry_sentiment_news(client, sym, market)
        fund_task = fetch_company_fundamentals(client, sym)
        biz_news_task = fetch_company_business_news(client, sym, stock.get("name") or sym, market, limit=5)

        ctx_res, tech_res, live_news, ind_news, fund_res, biz_news = await asyncio.gather(
            ctx_task, tech_task, news_task, ind_news_task, fund_task, biz_news_task, return_exceptions=True
        )

        macros, peers = ctx_res if isinstance(ctx_res, tuple) else ([], [])
        tech = tech_res if isinstance(tech_res, dict) else {}
        if not isinstance(live_news, list):
            live_news = []
        if not isinstance(ind_news, list):
            ind_news = []
        fund = fund_res if isinstance(fund_res, dict) else {}
        if not isinstance(biz_news, list):
            biz_news = []

        # Combine freshest 24h headlines + recent high-score DB news for multi-day narrative
        db_news = db.list_news(limit=8, symbol=sym)
        seen_titles = set()
        headlines: List[Dict[str, Any]] = []
        for item in live_news[:8]:
            t = item["title"]
            if t not in seen_titles:
                seen_titles.add(t)
                age = f"{int(item['age_minutes'])}m前" if item.get("age_minutes") is not None else "近期"
                headlines.append({"title": t, "source": item.get("source", ""), "age": age})
        for row in db_news:
            t = row["title"]
            if t not in seen_titles and len(headlines) < 10:
                seen_titles.add(t)
                summary_part = f"（摘要:{row['ai_summary']}）" if row.get("ai_summary") else ""
                headlines.append(
                    {
                        "title": f"{t}{summary_part}",
                        "source": row.get("source", ""),
                        "age": f"权重{row.get('final_score', 0)}",
                    }
                )

        pos_ctx = _compute_position_context(db, stock, quote)
        fallback = _build_fallback_analysis(stock, quote, macros, peers, tech, headlines, pos_ctx)

        provider = settings.llm_provider.lower()
        api_key = settings.llm_api_key.strip()
        if provider not in {"gemini", "openai"} or not api_key:
            return fallback

        macro_line = "、".join(f"{b['label']} {b['price']} ({b['change_pct']:+.2f}%)" for b in macros) or "暂无"
        peer_line = "、".join(f"{p['label']}({p['symbol']}) {p['change_pct']:+.2f}%" for p in peers) or "暂无"
        news_block = "\n".join(
            f"- [{h['source']} · {h['age']}] {h['title']}" for h in headlines[:8]
        ) or "- 过去 24 小时内未检索到显著突发个股公告"

        ind_news_block = "\n".join(
            f"- [{h['source']}] {h['title']}" for h in ind_news[:6]
        ) or "- 暂无额外行业新闻"
        fund_block = format_fundamentals_for_prompt(fund, cur)
        biz_news_block = "\n".join(
            f"- [{b['source']}] {b['title']}" for b in biz_news[:5]
        ) or "- 暂无额外产品/业绩动态"

        # Compute alpha vs primary benchmark
        stock_pct = float(quote.get("change_pct") or 0.0)
        primary_bm = macros[0] if macros else None
        alpha_str = (
            f"相对 {primary_bm['label']} 超额收益 {stock_pct - float(primary_bm['change_pct']):+.2f}%"
            if primary_bm
            else "暂无超额收益对照"
        )

        # Keep technical context concise as reference anchors, NOT the main focus
        tech_lines = (
            f"近期走势：5日 {tech.get('ret_5d')}% / 20日 {tech.get('ret_20d')}%（{tech.get('trend_label', '震荡')}，{_intraday_position_note(quote)}）\n"
            f"关键锚点价位：近20日支撑 {c_sym}{tech.get('sup_20d')} / 压力 {c_sym}{tech.get('res_20d')} | 未来5日统计波幅区间 {c_sym}{tech.get('exp_5d_low')}~{c_sym}{tech.get('exp_5d_high')}"
        )

        prompt = (
            "你是一位顶级买方股票研究总监。投资者明确要求：**不要堆砌枯燥的技术指标数字，也不要泛泛只谈大盘**，"
            "请把核心篇幅放在【该公司自身业绩/估值/产品研发与商业化逻辑】、【所在行业消息传导】以及【市场情绪与资金博弈】上，"
            "给出真正个性化、有深度的公司研究视角与后续情景推演！\n\n"
            f"【标的概况】{sym} ({stock.get('name', '')}, {market}市场, 币种 {cur})\n"
            f"【实时行情】当前 {c_sym}{quote.get('price')}（昨收 {c_sym}{quote.get('previous_close')}，当日涨跌 {stock_pct:+.2f}%，阶段 {quote.get('market_state')}，触发原因：{reason or '主动深度诊断'}）\n"
            f"【公司真实业绩、估值与主营档案】\n{fund_block}\n"
            f"【近 14 天公司产品/研发/业绩与商业化新闻】\n{biz_news_block}\n"
            f"【所在行业/赛道 24h 最新动态】\n{ind_news_block}\n"
            f"【个股近 24h 突发快讯】\n{news_block}\n"
            f"【相对强弱与外部环境】{alpha_str} | 宏观：{macro_line} | 同业：{peer_line}\n"
            f"【极简价位参考】\n{tech_lines}\n"
            f"【用户持仓与仓位权重】{pos_ctx['summary']}\n\n"
            "写作要求（极其重要）：\n"
            "1. **深度绑定公司业绩与产品商业化**：结合真实营收/盈利增速、毛利/自由现金流、Forward PE 与华尔街预期、以及具体产品/研发/商业化进展，解释这波涨跌背后是在重估公司哪块基本面预期。\n"
            "2. **拒绝纯技术指标罗列**：严禁把篇幅浪费在报 MA/RSI/ATR 数值上；重点解读「公司与行业发生了什么」「市场情绪是在恐慌错杀还是逻辑证伪」。\n"
            "3. **绝不编造未给出的假财务数据或假新闻**。\n"
            "4. **三情景预测**（基准/乐观/风险，概率之和=100%）：以**业绩/产品商业化催化与情绪拐点**为核心驱动逻辑，顺带标明关键价格锚点即可。\n"
            "请只输出合法 JSON 对象：\n"
            '{"driver_tag": "业绩估值重估"|"产品/研发催化"|"行业叙事切换"|"市场情绪宣泄"|"板块资金轮动"|"汇率宏观驱动", '
            '"executive_summary": "2句核心结论：结合公司基本面与当前市场情绪，一针见血定性本次波动本质", '
            '"fundamental_news": "3-4句公司业绩、产品商业化与行业深度归因：引用真实业绩质量（增速/利润率/现金流/估值）+ 产品研发或商业化进展 + 行业消息传导，判断是短期情绪噪音还是中期商业逻辑变化", '
            '"sentiment_mood": "2-3句市场情绪与资金博弈分析：结合VIX、同业分化与盘面承接，判断市场情绪是否过度悲观/亢奋，筹码在向哪切换", '
            '"macro_peer": "1-2句同业与宏观环境对照：说明外部环境与竞争对手表现对该股商业前景是顺风还是逆风", '
            '"forecast_base": "基准情景(XX%概率)：未来1-5日情绪与基本面消化路径及预期震荡区间", '
            '"forecast_bull": "乐观情景(XX%概率)：什么产品/业绩催化或情绪拐点能触发估值修复，上方看哪一线", '
            '"forecast_bear": "风险情景(XX%概率)：什么业务利空发酵或情绪踩踏会打破平衡，下方防线在哪", '
            '"position_strategy": "2-3句针对用户当前仓位占比与浮盈亏的务实建议（盯什么公司业绩/产品验证节点与关键价位纪律）"}'
        )

        try:
            llm_data: Optional[Dict[str, Any]] = None
            if provider == "gemini":
                primary_model = settings.llm_model or "gemini-3.5-flash"
                candidate_models = []
                for m in (primary_model, "gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"):
                    if m and m not in candidate_models:
                        candidate_models.append(m)

                for idx, model in enumerate(candidate_models):
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                    try:
                        resp = await client.post(
                            url,
                            params={"key": api_key},
                            json={
                                "contents": [{"parts": [{"text": prompt}]}],
                                "generationConfig": {
                                    "temperature": 0.2,
                                    "responseMimeType": "application/json",
                                },
                            },
                            timeout=35.0,
                        )
                        if resp.status_code == 200:
                            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                            llm_data = _extract_json(text)
                            break
                        logger.warning(
                            "Gemini deep analysis (%s) HTTP %s: %s",
                            model,
                            resp.status_code,
                            resp.text[:160],
                        )
                    except Exception as exc:
                        logger.warning("Gemini deep analysis (%s) error: %s", model, exc)
                    if idx + 1 < len(candidate_models):
                        await asyncio.sleep(1.0)
                        continue
                    break
            elif provider == "openai":
                url = f"{settings.llm_base_url}/chat/completions"
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": settings.llm_model or "gpt-4o-mini",
                        "temperature": 0.2,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": "You are a senior buy-side equity strategist returning valid JSON only."},
                            {"role": "user", "content": prompt},
                        ],
                    },
                    timeout=24.0,
                )
                if resp.status_code == 200:
                    text = resp.json()["choices"][0]["message"]["content"]
                    llm_data = _extract_json(text)

            if llm_data and llm_data.get("executive_summary"):
                f_base = str(llm_data.get("forecast_base") or fallback["forecast_base"]).strip()
                f_bull = str(llm_data.get("forecast_bull") or fallback["forecast_bull"]).strip()
                f_bear = str(llm_data.get("forecast_bear") or fallback["forecast_bear"]).strip()
                pos_strat = str(llm_data.get("position_strategy") or fallback["position_strategy"]).strip()
                fund_news = str(llm_data.get("fundamental_news") or fallback["fundamental_news"]).strip()
                sent_mood = str(llm_data.get("sentiment_mood") or fallback["sentiment_mood"]).strip()

                return {
                    "driver_tag": str(llm_data.get("driver_tag") or fallback["driver_tag"]).strip(),
                    "executive_summary": str(llm_data.get("executive_summary")).strip(),
                    "fundamental_news": fund_news,
                    "sentiment_mood": sent_mood,
                    "technical_flow": sent_mood,
                    "macro_peer": str(llm_data.get("macro_peer") or fallback["macro_peer"]).strip(),
                    "forecast_base": f_base,
                    "forecast_bull": f_bull,
                    "forecast_bear": f_bear,
                    "forecast_summary": f"• {f_base}\n• {f_bull}\n• {f_bear}",
                    "position_strategy": pos_strat,
                    # Backward-compatible summary fields
                    "cause": fund_news,
                    "nature": sent_mood,
                    "watch_point": pos_strat,
                    "benchmarks_summary": macro_line,
                    "peers_summary": peer_line,
                    "industry_headlines": ind_news[:5],
                    "fundamentals": fund,
                    "technicals": tech,
                    "position": pos_ctx,
                    "used_llm": "true",
                }
        except Exception as exc:
            logger.warning("Deep price analysis LLM error for %s, using fallback: %s", sym, exc)

        return fallback
