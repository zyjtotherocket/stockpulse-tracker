"""Multi-source async leading-signal & news fetcher for US & JP stocks (SEC EDGAR + News Wires)."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("stock_tracker.news")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,application/xml,text/xml,*/*",
}

SEC_HEADERS = {
    "User-Agent": "StockPulseTracker/1.0 (personal-research@stockpulse.local)",
    "Accept": "application/json",
}

# High-signal SEC filing forms that frequently precede stock price moves
SEC_MATERIAL_FORMS = {
    "8-K": "重大突发事项公告 (8-K)",
    "8-K/A": "重大突发事项修订 (8-K/A)",
    "SC 13D": "激进/大股东举牌 (SC 13D)",
    "SC 13D/A": "大股东举牌变动 (SC 13D/A)",
    "S-3": "潜在增发/发债注册 (S-3)",
    "S-3ASR": "自动货架增发注册 (S-3ASR)",
    "10-Q": "季报正式披露 (10-Q)",
    "10-K": "年报正式披露 (10-K)",
    "6-K": "海外发行人重大公告 (6-K)",
}

SEC_8K_ITEM_LABELS = {
    "1.01": "签署重大实质协议",
    "1.02": "终止重大实质协议",
    "1.05": "重大网络安全事件",
    "2.01": "完成重大并购/资产处置",
    "2.02": "业绩/财务结果披露",
    "2.05": "重组/裁员成本披露",
    "2.06": "重大资产减值",
    "3.01": "退市/上市合规预警",
    "4.02": "财报不可依赖/重述预警",
    "5.02": "核心高管/董事变动",
    "7.01": "监管FD重大信息披露",
    "8.01": "其他重大事件披露",
}

# In-memory cache for SEC ticker -> 10-digit CIK mapping
_SEC_CIK_CACHE: Dict[str, str] = {}
_SEC_CIK_LOADED_AT: float = 0.0
_SEC_CIK_LOCK = asyncio.Lock()


def make_fingerprint(symbol: str, url: str, title: str) -> str:
    clean_title = re.sub(r"[^a-z0-9\u3040-\u30ff\u4e00-\u9fff]+", "", title.lower())
    key = f"{symbol.upper()}|{clean_title[:90]}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def parse_rfc2822_date(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _split_google_news_title(raw_title: str, source_tag: str = "") -> tuple[str, str]:
    """Google News RSS appends ' - Publisher Name' to titles; split cleanly."""
    title = (raw_title or "").strip()
    source = (source_tag or "").strip()
    if " - " in title:
        parts = title.rsplit(" - ", 1)
        if len(parts[1]) <= 60:
            title = parts[0].strip()
            if not source:
                source = parts[1].strip()
    return title, source or "Google News"


def _strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:400]


async def _get_sec_cik(client: httpx.AsyncClient, symbol: str) -> Optional[str]:
    global _SEC_CIK_LOADED_AT
    sym = symbol.upper()
    now = time.monotonic()
    if not _SEC_CIK_CACHE or (now - _SEC_CIK_LOADED_AT) > 86400:
        async with _SEC_CIK_LOCK:
            if not _SEC_CIK_CACHE or (time.monotonic() - _SEC_CIK_LOADED_AT) > 86400:
                try:
                    resp = await client.get(
                        "https://www.sec.gov/files/company_tickers.json",
                        headers=SEC_HEADERS,
                        timeout=12.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        _SEC_CIK_CACHE.clear()
                        for v in data.values():
                            t = str(v.get("ticker") or "").upper()
                            c = str(v.get("cik_str") or "").zfill(10)
                            if t and c:
                                _SEC_CIK_CACHE[t] = c
                        _SEC_CIK_LOADED_AT = time.monotonic()
                except Exception as exc:
                    logger.debug("SEC company_tickers load failed: %s", exc)
    return _SEC_CIK_CACHE.get(sym)


async def _fetch_sec_edgar_filings(
    client: httpx.AsyncClient,
    symbol: str,
    stock_name: str = "",
) -> List[Dict[str, Any]]:
    """Fetch first-hand material SEC EDGAR filings (8-K, SC 13D, S-3, 10-Q/K) before media recaps."""
    cik = await _get_sec_cik(client, symbol)
    if not cik:
        return []

    items: List[Dict[str, Any]] = []
    try:
        resp = await client.get(
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            headers=SEC_HEADERS,
            timeout=10.0,
        )
        if resp.status_code != 200:
            return items
        recent = (resp.json().get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        acc_times = recent.get("acceptanceDateTime") or []
        acc_nums = recent.get("accessionNumber") or []
        prim_docs = recent.get("primaryDocument") or []
        item_lists = recent.get("items") or []

        cik_num = str(int(cik))
        for idx in range(min(15, len(forms))):
            form = str(forms[idx] or "").upper()
            if form not in SEC_MATERIAL_FORMS:
                continue
            ts_raw = acc_times[idx] if idx < len(acc_times) else ""
            pub_dt = None
            if ts_raw:
                try:
                    pub_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
                except ValueError:
                    pub_dt = None

            acc = str(acc_nums[idx] if idx < len(acc_nums) else "")
            doc = str(prim_docs[idx] if idx < len(prim_docs) else "")
            acc_nodash = acc.replace("-", "")
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/{doc}"
                if acc_nodash and doc
                else f"https://www.sec.gov/edgar/browse/?CIK={cik}"
            )

            raw_items = item_lists[idx] if idx < len(item_lists) else []
            if isinstance(raw_items, list):
                item_descs = [SEC_8K_ITEM_LABELS.get(str(code), f"Item {code}") for code in raw_items]
                detail = "、".join(item_descs)
            else:
                detail = ""

            form_label = SEC_MATERIAL_FORMS[form]
            title = f"[SEC {form}] {symbol.upper()} ({stock_name or symbol}) 提交 {form_label}" + (
                f"：{detail}" if detail else ""
            )
            items.append(
                {
                    "symbol": symbol.upper(),
                    "title": title,
                    "url": url,
                    "source": "SEC EDGAR",
                    "snippet": f"官方第一手监管披露 Form {form} ({detail or form_label})，受理编号 {acc}",
                    "published_at": pub_dt,
                    "feed": "sec_edgar",
                    "is_leading_source": True,
                }
            )
    except Exception as exc:
        logger.debug("SEC EDGAR fetch failed for %s: %s", symbol, exc)
    return items


_YAHOO_SEARCH_BLOCKED_UNTIL: float = 0.0


async def _fetch_yahoo_search_news(
    client: httpx.AsyncClient,
    symbol: str,
) -> List[Dict[str, Any]]:
    global _YAHOO_SEARCH_BLOCKED_UNTIL
    if time.monotonic() < _YAHOO_SEARCH_BLOCKED_UNTIL:
        return []
    url = "https://query1.finance.yahoo.com/v1/finance/search"
    params = {"q": symbol, "newsCount": 12, "quotesCount": 0, "enableFuzzyQuery": "false"}
    items: List[Dict[str, Any]] = []
    try:
        resp = await client.get(url, params=params, headers=HEADERS, timeout=12.0)
        if resp.status_code == 403:
            _YAHOO_SEARCH_BLOCKED_UNTIL = time.monotonic() + 1800.0
            logger.info("Yahoo search geo-blocked (403); circuit-breaking for 30m (using SEC EDGAR + Google News).")
            return items
        if resp.status_code != 200:
            return items
        data = resp.json()
        for n in data.get("news") or []:
            title = (n.get("title") or "").strip()
            link = (n.get("link") or "").strip()
            publisher = (n.get("publisher") or "Yahoo Finance").strip()
            ts = n.get("providerPublishTime")
            pub_dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else None
            if title and link:
                items.append(
                    {
                        "symbol": symbol.upper(),
                        "title": title,
                        "url": link,
                        "source": publisher,
                        "snippet": "",
                        "published_at": pub_dt,
                        "feed": "yahoo_search",
                        "is_leading_source": False,
                    }
                )
    except Exception as exc:
        logger.debug("Yahoo search news failed for %s: %s", symbol, exc)
    return items


async def _fetch_rss_feed(
    client: httpx.AsyncClient,
    symbol: str,
    rss_url: str,
    feed_name: str,
    default_source: str = "RSS",
    is_google_news: bool = False,
    is_leading_source: bool = False,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    try:
        resp = await client.get(rss_url, headers=HEADERS, timeout=12.0)
        if resp.status_code != 200 or not resp.text:
            return items
        root = ET.fromstring(resp.text)
        for node in root.findall(".//item")[:15]:
            raw_title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            pub_raw = node.findtext("pubDate")
            desc = _strip_html(node.findtext("description") or "")
            source_el = node.find("source")
            source_text = (source_el.text or "").strip() if source_el is not None and source_el.text else ""

            if is_google_news:
                title, source = _split_google_news_title(raw_title, source_text)
            else:
                title = raw_title
                source = source_text or default_source

            if title and link:
                items.append(
                    {
                        "symbol": symbol.upper(),
                        "title": title,
                        "url": link,
                        "source": source,
                        "snippet": desc,
                        "published_at": parse_rfc2822_date(pub_raw),
                        "feed": feed_name,
                        "is_leading_source": is_leading_source,
                    }
                )
    except Exception as exc:
        logger.debug("RSS fetch failed (%s) for %s: %s", feed_name, symbol, exc)
    return items


def _clean_entity_name(raw_name: str) -> str:
    """Strip parenthetical aliases and legal suffixes so Google News matches real headlines."""
    s = re.sub(r"\([^)]*\)", " ", raw_name or "")
    s = re.sub(r"\b(inc|corp|corporation|ltd|limited|plc|pbc|group|holdings|co)\b\.?", " ", s, flags=re.I)
    s = re.sub(r"[,;]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _build_google_news_urls(stock: Dict[str, Any]) -> List[tuple[str, str, bool]]:
    """
    Build short-window leading-indicator Google News RSS URLs:
    returns list of (url, feed_name, is_leading_source).
    """
    symbol = stock["symbol"].upper()
    market = stock["market"].upper()
    clean_name = _clean_entity_name(stock.get("name") or "")
    keywords = [k.strip() for k in (stock.get("keywords") or "").split(",") if k.strip()]

    urls: List[tuple[str, str, bool]] = []
    if market == "JP":
        code = symbol.replace(".T", "")
        ja_terms = [k for k in keywords if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", k)]
        en_terms = [k for k in keywords if not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", k) and k != code]
        primary_ja = ja_terms[0] if ja_terms else (clean_name or code)
        # Japanese pre-market Nikkei leaks / TDnet / upward-downward revisions (when:12h covers overnight before 09:00 JST)
        ja_q = (
            f'("{primary_ja}" OR "{code}") '
            f"(独自 OR 観測 OR 見通し OR 方針 OR 判明 OR 上方修正 OR 下方修正 OR 適時開示 OR レーティング OR 目標株価 OR 受注 OR 自社株買い OR TOB) "
            f"when:12h"
        )
        urls.append(
            (
                f"https://news.google.com/rss/search?q={urllib.parse.quote(ja_q)}&hl=ja&gl=JP&ceid=JP:ja",
                "gnews_jp_leading",
                True,
            )
        )
        primary_en = clean_name or (en_terms[0] if en_terms else code)
        en_q = f'"{primary_en}" (Nikkei OR Reuters OR Bloomberg OR guidance OR forecast OR exclusive OR downgrade OR upgrade OR acquisition) when:12h'
        urls.append(
            (
                f"https://news.google.com/rss/search?q={urllib.parse.quote(en_q)}&hl=en-US&gl=US&ceid=US:en",
                "gnews_jp_en",
                False,
            )
        )
    else:
        en_terms = [k for k in keywords if not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", k)]
        alias = en_terms[0] if en_terms else clean_name
        terms = [f'"{symbol}"']
        if alias and alias.upper() != symbol:
            terms.append(f'"{alias}"')
        if clean_name and clean_name.upper() != symbol and clean_name.lower() != (alias or "").lower():
            terms.append(f'"{clean_name}"')
        entity = " OR ".join(terms[:3])

        # Leading-indicator query: exclusive leaks, pre-event drafts, guidance, channel checks, institutional upgrades/downgrades (fresh 6h!)
        lead_q = (
            f"({entity}) "
            f'(exclusive OR "sources say" OR "people familiar" OR draft OR leaked OR "ahead of" OR "set to" '
            f'OR "expected to" OR guidance OR upgrade OR downgrade OR "price target" OR "supply chain" '
            f'OR "channel check" OR "export control" OR tariff OR acquisition OR buyout OR "8-K") when:6h'
        )
        urls.append(
            (
                f"https://news.google.com/rss/search?q={urllib.parse.quote(lead_q)}&hl=en-US&gl=US&ceid=US:en",
                "gnews_us_leading",
                True,
            )
        )
        # Tier-1 authoritative wire fast check (fresh 6h)
        wire_q = (
            f"({entity}) "
            f"(site:reuters.com OR site:bloomberg.com OR site:wsj.com OR site:ft.com OR site:theinformation.com OR site:barrons.com OR site:cnbc.com) "
            f"when:6h"
        )
        urls.append(
            (
                f"https://news.google.com/rss/search?q={urllib.parse.quote(wire_q)}&hl=en-US&gl=US&ceid=US:en",
                "gnews_us_wires",
                True,
            )
        )
    return urls


async def fetch_news_for_stock(
    client: httpx.AsyncClient,
    stock: Dict[str, Any],
    max_age_hours: int = 12,
) -> List[Dict[str, Any]]:
    """Aggregate first-hand SEC filings + leading-indicator feeds + Yahoo news, tagged with exact age."""
    symbol = stock["symbol"].upper()
    market = stock["market"].upper()

    tasks = [
        _fetch_yahoo_search_news(client, symbol),
        _fetch_rss_feed(
            client,
            symbol,
            f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(symbol)}&region=US&lang=en-US",
            feed_name="yahoo_rss",
            default_source="Yahoo Finance",
        ),
    ]
    if market == "US":
        tasks.append(_fetch_sec_edgar_filings(client, symbol, stock.get("name") or ""))

    for g_url, feed_name, is_leading in _build_google_news_urls(stock):
        tasks.append(
            _fetch_rss_feed(
                client,
                symbol,
                g_url,
                feed_name=feed_name,
                default_source="Google News",
                is_google_news=True,
                is_leading_source=is_leading,
            )
        )

    batches = await asyncio.gather(*tasks, return_exceptions=True)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)

    seen_fp = set()
    merged: List[Dict[str, Any]] = []
    for batch in batches:
        if isinstance(batch, Exception) or not isinstance(batch, list):
            continue
        for item in batch:
            pub_dt = item.get("published_at")
            if pub_dt and pub_dt < cutoff:
                continue
            fp = make_fingerprint(symbol, item["url"], item["title"])
            if fp in seen_fp:
                continue
            seen_fp.add(fp)
            age_min = max(0.0, (now - pub_dt).total_seconds() / 60.0) if pub_dt else None
            item["fingerprint"] = fp
            item["published_at_iso"] = pub_dt.isoformat() if pub_dt else None
            item["age_minutes"] = round(age_min, 1) if age_min is not None else None
            merged.append(item)

    # Sort newest first (leading SEC/breaking items naturally float to the top)
    merged.sort(
        key=lambda x: x["published_at"].timestamp() if x.get("published_at") else 0.0,
        reverse=True,
    )
    return merged
