"""Company-level fundamentals, earnings history, valuation, and product/R&D/commercialization intel."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.news_fetcher import HEADERS, _clean_entity_name, _split_google_news_title
from app.price_fetcher import CNBC_QUOTE_URL, DEFAULT_HEADERS, _to_cnbc_symbol

logger = logging.getLogger("stock_tracker.fundamentals")

# Cached Yahoo Finance session cookie + crumb (refreshed every 25 minutes)
_CRUMB_LOCK = asyncio.Lock()
_CACHED_CRUMB: str = ""
_CACHED_COOKIES: Dict[str, str] = {}
_CRUMB_AT: float = 0.0
_CRUMB_BLOCKED_UNTIL: float = 0.0

SUMMARY_MODULES = (
    "assetProfile,financialData,defaultKeyStatistics,"
    "earningsTrend,earningsHistory,calendarEvents,summaryDetail"
)


async def _ensure_yahoo_crumb(client: httpx.AsyncClient) -> Tuple[str, Dict[str, str]]:
    global _CACHED_CRUMB, _CACHED_COOKIES, _CRUMB_AT, _CRUMB_BLOCKED_UNTIL
    now = time.monotonic()
    if now < _CRUMB_BLOCKED_UNTIL:
        return "", {}
    if _CACHED_CRUMB and (now - _CRUMB_AT) < 1500.0:
        return _CACHED_CRUMB, _CACHED_COOKIES

    async with _CRUMB_LOCK:
        now2 = time.monotonic()
        if now2 < _CRUMB_BLOCKED_UNTIL:
            return "", {}
        if _CACHED_CRUMB and (now2 - _CRUMB_AT) < 1500.0:
            return _CACHED_CRUMB, _CACHED_COOKIES
        try:
            async with httpx.AsyncClient(follow_redirects=True) as auth_client:
                await auth_client.get("https://fc.yahoo.com", headers=DEFAULT_HEADERS, timeout=8.0)
                cr = await auth_client.get(
                    "https://query1.finance.yahoo.com/v1/test/getcrumb",
                    headers=DEFAULT_HEADERS,
                    timeout=8.0,
                )
                if cr.status_code == 403:
                    _CRUMB_BLOCKED_UNTIL = time.monotonic() + 1800.0
                    return "", {}
                if cr.status_code == 200 and cr.text.strip():
                    _CACHED_CRUMB = cr.text.strip()
                    _CACHED_COOKIES = dict(auth_client.cookies)
                    _CRUMB_AT = time.monotonic()
        except Exception as exc:
            logger.debug("Yahoo crumb fetch failed: %s", exc)
    return _CACHED_CRUMB, _CACHED_COOKIES


def _fmt_val(node: Any) -> Optional[str]:
    if isinstance(node, dict):
        return node.get("fmt") or (str(node.get("raw")) if node.get("raw") is not None else None)
    return None


def _raw_val(node: Any) -> Optional[float]:
    if isinstance(node, dict) and node.get("raw") is not None:
        try:
            return float(node["raw"])
        except (TypeError, ValueError):
            return None
    return None


async def _fetch_cnbc_fundamentals_fallback(
    client: httpx.AsyncClient,
    symbol: str,
) -> Dict[str, Any]:
    """Lightweight CNBC valuation snapshot when Yahoo quoteSummary is geo-blocked."""
    try:
        csym = _to_cnbc_symbol(symbol)
        resp = await client.get(
            CNBC_QUOTE_URL,
            params={
                "symbols": csym,
                "requestMethod": "itv",
                "noform": "1",
                "partnerId": "2",
                "fund": "1",
                "output": "json",
            },
            headers=DEFAULT_HEADERS,
            timeout=8.0,
        )
        if resp.status_code != 200:
            return {}
        qs = (resp.json().get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
        if isinstance(qs, dict):
            qs = [qs]
        if not qs:
            return {}
        q = qs[0]
        return {
            "market_cap": q.get("mktcapView") or None,
            "trailing_pe": q.get("pe") or None,
            "dividend_yield": q.get("dividendyield") or None,
        }
    except Exception:
        return {}


async def fetch_company_fundamentals(
    client: httpx.AsyncClient,
    symbol: str,
) -> Dict[str, Any]:
    """Fetch real company business profile, financials, earnings beats, forward estimates & valuation."""
    crumb, cookies = await _ensure_yahoo_crumb(client)
    if not crumb:
        return await _fetch_cnbc_fundamentals_fallback(client, symbol)

    try:
        resp = await client.get(
            f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol.upper()}",
            params={"modules": SUMMARY_MODULES, "crumb": crumb},
            headers=DEFAULT_HEADERS,
            cookies=cookies,
            timeout=10.0,
        )
        if resp.status_code != 200:
            return {}
        results = (resp.json().get("quoteSummary") or {}).get("result") or []
        if not results:
            return {}

        d = results[0]
        ap = d.get("assetProfile") or {}
        fd = d.get("financialData") or {}
        ks = d.get("defaultKeyStatistics") or {}
        sd = d.get("summaryDetail") or {}
        eh_list = (d.get("earningsHistory") or {}).get("history") or []
        et_list = (d.get("earningsTrend") or {}).get("trend") or []
        cal = (d.get("calendarEvents") or {}).get("earnings") or {}

        # Recent EPS surprise track record (last 4 quarters)
        eps_surprises: List[str] = []
        for q in eh_list[-4:]:
            q_lbl = _fmt_val(q.get("quarter")) or ""
            sp = _fmt_val(q.get("surprisePercent"))
            act = _fmt_val(q.get("epsActual"))
            est = _fmt_val(q.get("epsEstimate"))
            if sp:
                eps_surprises.append(f"{q_lbl}: 实际{act}/预期{est} ({sp})")

        # Forward fiscal year estimates (0y current year, +1y next year)
        fwd_estimates: List[str] = []
        for tr in et_list:
            period = tr.get("period")
            if period in {"0y", "+1y"}:
                lbl = "本财年" if period == "0y" else "下财年"
                eps_g = _fmt_val((tr.get("earningsEstimate") or {}).get("growth"))
                rev_g = _fmt_val((tr.get("revenueEstimate") or {}).get("growth"))
                eps_avg = _fmt_val((tr.get("earningsEstimate") or {}).get("avg"))
                parts = []
                if rev_g:
                    parts.append(f"营收预期增速{rev_g}")
                if eps_g:
                    parts.append(f"EPS预期增速{eps_g}")
                if eps_avg:
                    parts.append(f"预期EPS={eps_avg}")
                if parts:
                    fwd_estimates.append(f"{lbl}({', '.join(parts)})")

        # Upcoming earnings date if available
        edates = cal.get("earningsDate") or []
        next_earnings = _fmt_val(edates[0]) if edates else None

        return {
            "sector": ap.get("sector") or "",
            "industry": ap.get("industry") or "",
            "business_summary": (ap.get("longBusinessSummary") or "")[:480],
            "market_cap": _fmt_val(sd.get("marketCap")),
            "total_revenue": _fmt_val(fd.get("totalRevenue")),
            "revenue_growth": _fmt_val(fd.get("revenueGrowth")),
            "earnings_growth": _fmt_val(fd.get("earningsGrowth")),
            "gross_margins": _fmt_val(fd.get("grossMargins")),
            "operating_margins": _fmt_val(fd.get("operatingMargins")),
            "profit_margins": _fmt_val(fd.get("profitMargins")),
            "roe": _fmt_val(fd.get("returnOnEquity")),
            "free_cashflow": _fmt_val(fd.get("freeCashflow")),
            "total_cash": _fmt_val(fd.get("totalCash")),
            "total_debt": _fmt_val(fd.get("totalDebt")),
            "trailing_pe": _fmt_val(sd.get("trailingPE")),
            "forward_pe": _fmt_val(ks.get("forwardPE")) or _fmt_val(sd.get("forwardPE")),
            "peg_ratio": _fmt_val(ks.get("pegRatio")),
            "ev_ebitda": _fmt_val(ks.get("enterpriseToEbitda")),
            "price_to_sales": _fmt_val(sd.get("priceToSalesTrailing12Months")),
            "dividend_yield": _fmt_val(sd.get("dividendYield")),
            "target_mean": _fmt_val(fd.get("targetMeanPrice")),
            "target_mean_raw": _raw_val(fd.get("targetMeanPrice")),
            "target_high": _fmt_val(fd.get("targetHighPrice")),
            "target_low": _fmt_val(fd.get("targetLowPrice")),
            "analyst_count": _fmt_val(fd.get("numberOfAnalystOpinions")),
            "recommendation": fd.get("recommendationKey") or "",
            "eps_surprises": eps_surprises,
            "forward_estimates": fwd_estimates,
            "next_earnings_date": next_earnings,
        }
    except Exception as exc:
        logger.debug("Fundamentals fetch failed for %s: %s", symbol, exc)
        return {}


async def fetch_company_business_news(
    client: httpx.AsyncClient,
    symbol: str,
    name: str,
    market: str = "US",
    limit: int = 6,
) -> List[Dict[str, str]]:
    """
    Fetch 14-day company-specific earnings, product, R&D pipeline, and commercialization news
    so analysis goes deep into the actual business rather than surface-level market chatter.
    """
    sym = symbol.upper()
    clean_name = _clean_entity_name(name) or sym.replace(".T", "")
    mkt = market.upper()

    if mkt == "JP":
        code = sym.replace(".T", "")
        q = f'("{clean_name}" OR "{code}") (決算 OR 業績 OR 新製品 OR 研究開発 OR 受注 OR 営業利益 OR シェア OR 商業化 OR 中期経営計画) when:14d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=ja&gl=JP&ceid=JP:ja"
    else:
        entity = f'"{clean_name}" OR "{sym}"' if clean_name.upper() != sym else f'"{sym}"'
        q = (
            f"({entity}) "
            f'(earnings OR revenue OR guidance OR pipeline OR product OR "clinical trial" OR FDA '
            f'OR commercialization OR "market share" OR backlog OR capex OR "R&D" OR margin OR launch) when:14d'
        )
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=en-US&gl=US&ceid=US:en"

    items: List[Dict[str, str]] = []
    try:
        resp = await client.get(url, headers=HEADERS, timeout=8.0)
        if resp.status_code != 200 or not resp.text:
            return items
        root = ET.fromstring(resp.text)
        seen = set()
        for node in root.findall(".//item")[: limit * 2]:
            raw_title = (node.findtext("title") or "").strip()
            src_el = node.find("source")
            src_txt = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
            title, source = _split_google_news_title(raw_title, src_txt)
            # Filter out generic listicle noise
            if not title or re.search(r"(motley fool|zacks|insider monkey|simply wall st|24/7 wall st)", source, re.I):
                continue
            key = title.lower()[:50]
            if key in seen:
                continue
            seen.add(key)
            items.append({"source": source, "title": title})
            if len(items) >= limit:
                break
    except Exception as exc:
        logger.debug("Company business news fetch failed for %s: %s", sym, exc)
    return items


def format_fundamentals_for_prompt(fund: Dict[str, Any], currency: str = "USD") -> str:
    """Format verified financial & business facts into a dense prompt block."""
    if not fund:
        return "暂无财务明细（可能是 ETF 或数据暂缺）"

    cs = "¥" if currency == "JPY" else "$"
    lines = []
    if fund.get("sector") or fund.get("industry"):
        lines.append(f"行业分类：{fund.get('sector', '')} / {fund.get('industry', '')} | 市值：{fund.get('market_cap') or '-'}")
    if fund.get("business_summary"):
        lines.append(f"主营业务与产品线：{fund['business_summary']}")

    fin_bits = [
        f"总营收={fund.get('total_revenue')}" if fund.get("total_revenue") else None,
        f"营收同比={fund.get('revenue_growth')}" if fund.get("revenue_growth") else None,
        f"盈利同比={fund.get('earnings_growth')}" if fund.get("earnings_growth") else None,
        f"毛利率={fund.get('gross_margins')}" if fund.get("gross_margins") else None,
        f"营业利润率={fund.get('operating_margins')}" if fund.get("operating_margins") else None,
        f"ROE={fund.get('roe')}" if fund.get("roe") else None,
        f"自由现金流={fund.get('free_cashflow')}" if fund.get("free_cashflow") else None,
    ]
    fin_bits = [x for x in fin_bits if x]
    if fin_bits:
        lines.append("最新业绩质量：" + " | ".join(fin_bits))

    val_bits = [
        f"Forward PE={fund.get('forward_pe')}" if fund.get("forward_pe") else None,
        f"Trailing PE={fund.get('trailing_pe')}" if fund.get("trailing_pe") else None,
        f"EV/EBITDA={fund.get('ev_ebitda')}" if fund.get("ev_ebitda") else None,
        f"PEG={fund.get('peg_ratio')}" if fund.get("peg_ratio") else None,
        f"股息率={fund.get('dividend_yield')}" if fund.get("dividend_yield") else None,
        f"华尔街一致目标价={cs}{fund.get('target_mean')}({fund.get('recommendation')}, {fund.get('analyst_count')}家覆盖)"
        if fund.get("target_mean")
        else None,
    ]
    val_bits = [x for x in val_bits if x]
    if val_bits:
        lines.append("估值与一致预期：" + " | ".join(val_bits))

    if fund.get("eps_surprises"):
        lines.append("近几季财报EPS惊喜：" + " ; ".join(fund["eps_surprises"]))
    if fund.get("forward_estimates"):
        lines.append("前瞻盈利预期：" + " ; ".join(fund["forward_estimates"]))
    if fund.get("next_earnings_date"):
        lines.append(f"下次财报窗口：{fund['next_earnings_date']}")

    return "\n".join(lines)
