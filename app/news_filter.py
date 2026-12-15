"""Hybrid News, Rumor & Analysis Filter: Source-tier + Catalyst Rules + Optional LLM."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import AppSettings

logger = logging.getLogger("stock_tracker.filter")

# =========================================================
# 1. Source Credibility Tiers (权重因子)
# =========================================================
TIER_S_SOURCES = {
    "reuters", "bloomberg", "wall street journal", "wsj", "financial times", "ft",
    "nikkei", "nikkei asia", "日本経済新聞", "日経", "ロイター", "ブルームバーグ",
    "the information", "associated press", "ap news", "sec", "edgar", "tdnet",
    "適時開示", "pr newswire", "business wire", "globenewswire", "nhk",
}

TIER_A_SOURCES = {
    "cnbc", "barron's", "barrons", "marketwatch", "seeking alpha", "dow jones",
    "morningstar", "kabutan", "株探", "東洋経済", "toyo keizai", "ダイヤモンド",
    "共同通信", "時事通信", "kyodo", "jiji", "investing.com", "financial post",
    "semianalysis", "the economist", "forbes", "fortune",
    "mt newswires", "axios", "the fly", "streetinsider", "semafor",
}

TIER_B_SOURCES = {
    "yahoo finance", "yahoo!ファイナンス", "techcrunch", "the verge", "digitimes",
    "tom's hardware", "investor's business daily", "ibd", "minkabu", "みんかぶ",
    "quartz", "axios", "semafor", "wired", "bloomberg law", "cnet",
}

LOW_QUALITY_SOURCES = {
    "motley fool", "zacks", "insider monkey", "simply wall st", "investorplace",
    "stocknews", "24/7 wall st", "tipranks", "gurufocus", "marketbeat",
    "defense world", "american banking news", "etf daily news", "walletinvestor",
    "coincodex", "gobankingrates", "benzinga", "barchart", "smartasset",
}

# =========================================================
# 2. Noise / Clickbait Suppression Patterns
# =========================================================
NOISE_PATTERNS = [
    re.compile(r"\b\d+\s+(top\s+)?(stocks?|etfs?)\s+to\s+(buy|sell|watch|hold)\b", re.I),
    re.compile(r"\bshould you (buy|sell|invest)\b", re.I),
    re.compile(r"\bis\s+.{1,30}\s+stock\s+a\s+(buy|sell)\b", re.I),
    re.compile(r"\bif you invested \$?\d+", re.I),
    re.compile(r"\bhere'?s why\b.*\b(stock|shares)\b", re.I),
    re.compile(r"\bwhy\s+.{1,30}\s+(stock|shares)\s+(is|are|was|were)\s+(moving|up|down|rising|falling|trending)\b", re.I),
    re.compile(r"\b(jim cramer|cathie wood|warren buffett's top)\b", re.I),
    re.compile(r"\b(price prediction|millionaire|retire rich|unstoppable stock)\b", re.I),
    re.compile(r"\bwhat happened with\b", re.I),
    re.compile(r"\bhow to buy\b.*\bstock\b", re.I),
    re.compile(r"\b(interactive stock chart|stock price, news, quote)\b", re.I),
    re.compile(r"\b(call|put)\s*\([A-Z]{1,6}\d{6}[CP]\d{8}\)", re.I),
    re.compile(r"(株価予想|買いか売りか|今から買っても|億り人|おすすめ銘柄|テンバガー)"),
]

# Post-hoc / Lagging recap headlines (explaining a move that ALREADY happened -> zero lead time!)
LAGGING_RECAP_PATTERNS = [
    re.compile(r"\b(why|here'?s why)\b.*\b(fell|dropped|plunged|tumbled|slumped|sank|surged|soared|jumped|rallied|rose|climbed|moved|is up|is down)\b", re.I),
    re.compile(r"\b(shares?|stock)\s+(fell|dropped|plunged|tumbled|slumped|sank|surged|soared|jumped|rallied|closed\s+(up|down|higher|lower)|ended\s+(up|down|higher|lower))\b", re.I),
    re.compile(r"\b(market recap|daily recap|midday movers|after-hours movers|pre-market movers|biggest movers|what moved|stocks making the biggest moves)\b", re.I),
    re.compile(r"(急伸|急落|大幅高|大幅安|反落|反発|続伸|続落|前場|後場|大引け|年初来高値|年初来安値|本日の注目株)"),
]

# Forward-looking / Early-warning leading signals (potential pricing lead-time!)
LEADING_SIGNAL_PATTERNS = [
    re.compile(r"^\[SEC\s+(8-K|SC 13D|S-3|10-Q|10-K|6-K)", re.I),
    re.compile(r"\bexclusive\b:?", re.I),
    re.compile(r"\b(market chatter|sources say|people familiar|draft|leaked|ahead of|set to|expected to|poised to|in talks to|weighing|mulling|channel check|supply chain|pre-announcement|initiates coverage|raises guidance|cuts guidance|lowers guidance|slashing forecast|faces pushback|senators|lawmakers|white house|pentagon)\b", re.I),
    re.compile(r"(独自|観測|見通し|方針を固めた|判明|適時開示|上方修正|下方修正|業績予想修正|受注増|受注減|新規カバレッジ|目標株価引き上げ|目標株価引き下げ)"),
]

# =========================================================
# 3. High-Impact Catalyst / Rumor / Analysis Signals
# =========================================================
CONFIRMED_CATALYST_PATTERNS = [
    re.compile(r"\b(beats?|misses?|tops?|surpasses?)\s+(q[1-4]|quarterly|earnings|revenue|eps|estimates|expectations)\b", re.I),
    re.compile(r"\b(raises?|cuts?|lowers?|slashes?|hikes?|revises?)\s+(guidance|outlook|forecast|full-year)\b", re.I),
    re.compile(r"\b(acquires?|acquisition|merger|buyout|takeover|tender offer|to buy|agrees to buy)\b", re.I),
    re.compile(r"\b(sec|doj|ftc|justice department|department of justice|antitrust|subpoena|investigation|probe|scrutiny|pushback|senators|lawmakers|congress|indicted|settlement|fine[sd]?)\b", re.I),
    re.compile(r"\b(export control|export ban|sanctions?|tariffs?|chip ban|trade restriction)\b", re.I),
    re.compile(r"\b(fda approves?|fda rejects?|clinical trial|phase [23])\b", re.I),
    re.compile(r"\b(stock split|share buyback|repurchase|special dividend|cuts dividend|suspends dividend)\b", re.I),
    re.compile(r"\b(ceo|cfo|chairman)\s+(resigns?|steps down|ousted|fired|retires?|departing)\b", re.I),
    re.compile(r"\b(trading halt|halted|bankruptcy|chapter 11|restructuring|layoffs?|recall)\b", re.I),
    re.compile(r"\b(major contract|multi-billion|strategic partnership|joint venture|supply deal|power deal|signs .* deal|order surge)\b", re.I),
    re.compile(r"(上方修正|下方修正|業績修正|黒字転換|赤字転落|自社株買い|自己株式取得|株式分割|TOB|公開買付|買収合意|資本業務提携|適時開示|増配|減配|無配|リコール|業務停止|行政処分|決算発表|過去最高益)"),
]

RUMOR_LEAK_PATTERNS = [
    re.compile(r"\bexclusive\b:?", re.I),
    re.compile(r"\b(market chatter|sources say|people familiar|reportedly|in talks to|weighing|mulling|considering a bid|exploring sale|rumor|leaked|eyes deal|nearing deal|poised to)\b", re.I),
    re.compile(r"(独自|関係者|観測|検討している|方針を固めた|買収交渉|売却検討|浮上|見通し|報じられた)"),
]

ANALYSIS_RATING_PATTERNS = [
    re.compile(r"\b(upgrades?|downgrades?|initiates? coverage|reiterates?|price target|pt raised|pt cut|overweight|underweight|outperform|underperform|conviction list)\b", re.I),
    re.compile(r"\b(goldman sachs|morgan stanley|jpmorgan|jp morgan|bank of america|bofa|citigroup|citi|ubs|nomura|daiwa|mizuho|bernstein|jefferies|wedbush|barclays|hsbc|evercore|bofa securities|moffettnathanson)\b", re.I),
    re.compile(r"\b(deep dive|valuation analysis|bull case|bear case|thesis|supply chain check|channel check|short report|short seller|hindenburg|muddy waters|citron)\b", re.I),
    re.compile(r"(レーティング|目標株価|投資判断|引き上げ|引き下げ|新規カバレッジ|アナリスト|空売りレポート|野村|大和証券|みずほ|ゴールドマン|モルガン)"),
]


@dataclass
class FilterResult:
    rule_score: int
    final_score: int
    should_push: bool
    category: str       # 确切消息 | 重大传闻 | 深度分析 | 噪音忽略
    reliability: str    # 高 | 中 | 低
    sentiment: str      # 利好 | 利空 | 中性
    ai_summary: str
    reason: str
    used_llm: bool
    price_impact: str = "低"        # 高 | 中 | 低
    timeliness_type: str = "常规资讯"  # 前瞻预警 | 实时突发 | 滞后复盘 | 常规资讯
    push_tier: str = "none"         # immediate | digest | none


_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "amid", "says", "said", "stock", "shares", "inc", "corp", "ltd", "news", "report",
    "market", "today", "first", "new", "more", "may", "will", "are", "was", "has", "have",
}


def _tokenize(text: str) -> set[str]:
    clean = re.sub(r"[^a-z0-9\u3040-\u30ff\u4e00-\u9fff]+", " ", text.lower())
    words = {w for w in clean.split() if len(w) >= 2 and w not in _STOPWORDS}
    # Add character bigrams for CJK titles without spaces
    cjk = "".join(re.findall(r"[\u3040-\u30ff\u4e00-\u9fff]", text))
    if len(cjk) >= 4:
        for i in range(len(cjk) - 1):
            words.add(cjk[i : i + 2])
    return words


def is_similar_title(title: str, existing_titles: List[str], threshold: float = 0.42) -> bool:
    tokens = _tokenize(title)
    if not tokens:
        return False
    for old in existing_titles:
        old_tokens = _tokenize(old)
        if not old_tokens:
            continue
        inter = tokens & old_tokens
        union = tokens | old_tokens
        if union and (len(inter) / len(union)) >= threshold:
            return True
        # Catch rephrased coverage of the exact same event (e.g. "Bloomsbury" + "7.2" + "settlement")
        if len(inter) >= 4 and (len(inter) / min(len(tokens), len(old_tokens))) >= 0.55:
            return True
    return False


def _source_tier(source: str) -> Tuple[str, int]:
    s = (source or "").strip().lower()
    for bad in LOW_QUALITY_SOURCES:
        if bad in s:
            return "NOISE", -35
    for tier_s in TIER_S_SOURCES:
        if tier_s in s:
            return "S", 36
    for tier_a in TIER_A_SOURCES:
        if tier_a in s:
            return "A", 28
    for tier_b in TIER_B_SOURCES:
        if tier_b in s:
            return "B", 18
    return "C", 10


def _title_mentions_stock(title: str, stock: Dict[str, Any]) -> bool:
    tl = title.lower()
    sym = stock["symbol"].upper()
    code = sym.replace(".T", "").lower()
    if re.search(rf"(?<![a-z0-9]){re.escape(code)}(?![a-z0-9])", tl):
        return True
    name = (stock.get("name") or "").strip().lower()
    if name:
        # Check first meaningful token of company name (e.g. 'Toyota', 'NVIDIA', 'SoftBank')
        first_word = re.split(r"[\s,.-]+", name)[0]
        if len(first_word) >= 3 and first_word in tl:
            return True
    for kw in (stock.get("keywords") or "").split(","):
        k = kw.strip().lower()
        if len(k) >= 2 and k in tl:
            return True
    return False


def _heuristic_sentiment(text: str) -> str:
    bull = re.search(
        r"\b(beats?|raises?|upgrades?|surges?|soars?|approves?|buyback|dividend hike|outperform|record high)\b|(上方修正|自社株買い|増配|引き上げ|最高益|黒字転換)",
        text,
        re.I,
    )
    bear = re.search(
        r"\b(misses?|cuts?|lowers?|downgrades?|plunges?|probe|investigation|lawsuit|recall|ban|tariff|resigns?|bankruptcy|underperform|short report)\b|(下方修正|減配|引き下げ|赤字|リコール|行政処分|不祥事)",
        text,
        re.I,
    )
    if bull and not bear:
        return "利好"
    if bear and not bull:
        return "利空"
    return "中性"


def score_with_rules(item: Dict[str, Any], stock: Dict[str, Any]) -> FilterResult:
    """Fast, deterministic Stage-1 scoring engine (0-100)."""
    title = item.get("title", "")
    snippet = item.get("snippet", "")
    source = item.get("source", "")
    full_text = f"{title} {snippet}"

    tier, source_pts = _source_tier(source)
    score = source_pts
    reasons: List[str] = [f"来源[{source}]等级{tier}({source_pts:+d})"]

    # Relevance check
    if _title_mentions_stock(title, stock):
        score += 12
        reasons.append("标题高度相关(+12)")
    else:
        score -= 18
        reasons.append("标题未直接提及标的(-18)")

    # Clickbait / noise check
    noise_hits = sum(1 for p in NOISE_PATTERNS if p.search(title))
    if noise_hits:
        score -= 32
        reasons.append("疑似软文/水文标题(-32)")

    # Catalyst / Rumor / Analysis classification
    confirmed_hits = sum(1 for p in CONFIRMED_CATALYST_PATTERNS if p.search(full_text))
    rumor_hits = sum(1 for p in RUMOR_LEAK_PATTERNS if p.search(full_text))
    analysis_hits = sum(1 for p in ANALYSIS_RATING_PATTERNS if p.search(full_text))
    leading_hits = sum(1 for p in LEADING_SIGNAL_PATTERNS if p.search(full_text))
    lagging_hits = sum(1 for p in LAGGING_RECAP_PATTERNS if p.search(title))

    is_sec = item.get("feed") == "sec_edgar" or source.upper() == "SEC EDGAR"
    if is_sec:
        score += 18
        reasons.append("SEC官方第一手公告(+18)")

    if leading_hits > 0 and not is_sec:
        score += 14
        reasons.append("前瞻/先手信号(+14)")

    # Strongly penalize post-hoc price move recaps unless they also contain a brand-new forward catalyst
    is_lagging_recap = lagging_hits > 0 and leading_hits == 0 and not is_sec
    if is_lagging_recap:
        score -= 34
        reasons.append("事后盘面复盘/滞后解释(-34)")

    # Freshness time-decay: fresh news (<60 min) has real lead time; older news (>3h US / >8h JP) is likely priced in
    age_min = item.get("age_minutes")
    market = str(stock.get("market") or "US").upper()
    stale_cutoff = 480.0 if market == "JP" else 180.0
    is_stale = False
    if age_min is not None:
        if age_min <= 60:
            score += 10
            reasons.append(f"极新鲜({int(age_min)}分钟内,+10)")
        elif age_min > stale_cutoff:
            is_stale = True
            score -= 16
            reasons.append(f"发布偏久({age_min/60:.1f}h前,恐已定价,-16)")

    category = "市场资讯"
    if confirmed_hits > 0 or is_sec:
        pts = min(38, 28 + max(0, confirmed_hits - 1) * 5)
        score += pts
        category = "确切消息"
        reasons.append(f"重大基本面/公告事件(+{pts})")

    if rumor_hits > 0:
        if tier in {"S", "A", "B"}:
            score += 24
            if category != "确切消息":
                category = "重大传闻"
            reasons.append("权威媒体传闻/独家消息(+24)")
        else:
            score -= 12
            category = "低可信传闻"
            reasons.append("非权威来源传闻降权(-12)")

    if analysis_hits > 0:
        pts = 24 if tier in {"S", "A", "B"} else 10
        score += pts
        if category == "市场资讯":
            category = "深度分析"
        reasons.append(f"机构评级/深度研报(+{pts})")

    final = max(0, min(100, score))
    if tier in {"S", "A"} and not noise_hits:
        reliability = "高"
    elif tier == "B" and not noise_hits:
        reliability = "中"
    else:
        reliability = "低"

    if final < 40 or noise_hits or is_lagging_recap:
        category = "噪音忽略"

    if is_lagging_recap:
        timeliness_type = "滞后复盘"
    elif is_sec or leading_hits > 0:
        timeliness_type = "前瞻预警"
    elif age_min is not None and age_min <= 60:
        timeliness_type = "实时突发"
    else:
        timeliness_type = "常规资讯"

    if final >= 86 and tier in {"S", "A"} and (confirmed_hits > 0 or is_sec) and not is_stale and not is_lagging_recap:
        rule_impact = "高"
    elif final >= 70 and tier in {"S", "A", "B"} and not is_lagging_recap:
        rule_impact = "中"
    else:
        rule_impact = "低"

    return FilterResult(
        rule_score=final,
        final_score=final,
        should_push=False,  # Decided by threshold or LLM stage
        category=category,
        reliability=reliability,
        sentiment=_heuristic_sentiment(full_text),
        ai_summary="",
        reason="；".join(reasons),
        used_llm=False,
        price_impact=rule_impact,
        timeliness_type=timeliness_type,
        push_tier="none",
    )


def _extract_json_block(text: str) -> Optional[Dict[str, Any]]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                return None
    return None


async def _call_llm_scorer(
    client: httpx.AsyncClient,
    settings: AppSettings,
    stock: Dict[str, Any],
    item: Dict[str, Any],
    rule_res: FilterResult,
) -> Optional[Dict[str, Any]]:
    """Call Gemini or OpenAI-compatible API to judge materiality & write Chinese summary."""
    provider = settings.llm_provider.lower()
    api_key = settings.llm_api_key.strip()
    if provider not in {"gemini", "openai"} or not api_key:
        return None

    age_min = item.get("age_minutes")
    age_text = f"约 {int(age_min)} 分钟前" if age_min is not None else "未知"

    prompt = (
        "你是一位专注美股和日股的顶级买方事件驱动研究员。我们的目标是把信息变成【有提前量的股价预警】，"
        "坚决过滤已经发生波动后的「事后盘面复盘/滞后解释」！\n\n"
        "严格评估两个维度：\n"
        "1. 【提前量 / 时效属性 timeliness_type】：\n"
        "   - \"前瞻预警\"：市场大概率尚未充分定价的新催化剂（如刚提交的 SEC 8-K/13D、日经盘前業績観測、最新曝光的独家并购/监管草案/供应链异动、刚发布的大行评级或目标价大改、业绩指引修正）。\n"
        "   - \"实时突发\"：刚刚发生且正直接冲击股价的重大确切消息。\n"
        "   - \"滞后复盘\"：事后解释股票为什么已经涨/跌了、盘中/收盘总结、或者几小时前的旧闻二次转述 → 必须给低分(<=55)且 price_impact=\"低\"！\n"
        "2. 【直接影响股价程度 price_impact & final_score】：\n"
        "   - 高影响 (82-100分，立即实时预警)：预计直接驱动股价显著波动（±2%以上）且具备提前量的一级事件（财报/指引/并购/TOB/重大监管或参议院施压/出口管制/大行重大评级或目标价变动/顶级媒体独家爆料/SEC 8-K）。\n"
        "   - 中影响 (70-81分，定时汇总推送)：真实可靠、有参考价值，但相对公司市值短期直接冲击有限（如小额和解赔款、常规合同、一般行业趋势分析、普通产品更新）。\n"
        "   - 低影响 (0-69分，仅存档不推送)：滞后复盘、软文水文、旧闻重复、未涉及标的本身。\n\n"
        f"标的：{stock['symbol']} ({stock.get('name', '')}, {stock['market']}市场)\n"
        f"来源：{item.get('source', '')} | 发布距今：{age_text}\n"
        f"标题：{item.get('title', '')}\n"
        f"摘要片段：{item.get('snippet', '')}\n"
        f"规则初筛分：{rule_res.rule_score} ({rule_res.reason})\n\n"
        "请只输出合法的 JSON 对象：\n"
        '{"final_score": 0-100整数, '
        '"timeliness_type": "前瞻预警"|"实时突发"|"滞后复盘", '
        '"price_impact": "高"|"中"|"低", '
        '"reliability": "高"|"中"|"低", '
        '"category": "确切消息"|"重大传闻"|"深度分析"|"噪音忽略", '
        '"sentiment": "利好"|"利空"|"中性", '
        '"chinese_summary": "1-2句中文预警摘要：先讲清核心事件，再直接穿透到对该公司的业绩/利润率、产品研发进展或商业化前景的具体影响逻辑与提前量价值（拒绝空泛套话）", '
        '"reason": "一句话说明打分、提前量与分级依据"}'
    )

    try:
        if provider == "gemini":
            primary_model = settings.llm_model or "gemini-3.5-flash"
            candidates = []
            for m in (primary_model, "gemini-3.1-flash-lite", "gemini-3.5-flash"):
                if m and m not in candidates:
                    candidates.append(m)
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }
            for model in candidates:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = await client.post(
                    url,
                    params={"key": api_key},
                    json=payload,
                    timeout=20.0,
                )
                if resp.status_code == 200:
                    body = resp.json()
                    text = body["candidates"][0]["content"]["parts"][0]["text"]
                    return _extract_json_block(text)
                logger.warning("Gemini news filter (%s) returned %s: %s", model, resp.status_code, resp.text[:160])
                if resp.status_code not in {429, 500, 502, 503, 504}:
                    break
            return None

        if provider == "openai":
            url = f"{settings.llm_base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": settings.llm_model or "gpt-4o-mini",
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "You are a strict financial news filter returning valid JSON only."},
                    {"role": "user", "content": prompt},
                ],
            }
            resp = await client.post(url, headers=headers, json=payload, timeout=20.0)
            if resp.status_code != 200:
                logger.warning("OpenAI-compatible API returned %s: %s", resp.status_code, resp.text[:200])
                return None
            body = resp.json()
            text = body["choices"][0]["message"]["content"]
            return _extract_json_block(text)
    except Exception as exc:
        logger.warning("LLM news scoring failed, falling back to rules: %s", exc)
    return None


def assign_push_tier(
    final_score: int,
    price_impact: str,
    category: str,
    reliability: str,
    settings: AppSettings,
    timeliness_type: str = "常规资讯",
    age_minutes: Optional[float] = None,
    market: str = "US",
) -> str:
    """
    Adaptive push frequency based on direct stock price impact AND lead-time freshness:
      - Lagging recaps ('滞后复盘') -> never pushed ('none')
      - 'immediate': high direct price impact (>= news_immediate_score & impact == '高') AND fresh
      - 'digest':    moderate impact (>= news_min_score) -> batched every N hours
      - 'none':      low impact or noise -> dashboard archive only
    """
    if category == "噪音忽略" or reliability == "低" or timeliness_type == "滞后复盘":
        return "none"

    # Stale articles (>3h US / >8h JP overnight) lose lead-time -> downgrade immediate to digest
    stale_limit = 480.0 if market.upper() == "JP" else 180.0
    is_stale = age_minutes is not None and age_minutes > stale_limit

    if final_score >= settings.news_immediate_score and price_impact == "高" and not is_stale:
        return "immediate"
    if final_score >= settings.news_min_score and price_impact in {"高", "中"}:
        return "digest"
    return "none"


async def evaluate_news_item(
    client: httpx.AsyncClient,
    settings: AppSettings,
    stock: Dict[str, Any],
    item: Dict[str, Any],
) -> FilterResult:
    """Run hybrid Stage-1 rules + optional Stage-2 LLM evaluation with adaptive tiering."""
    rule_res = score_with_rules(item, stock)
    age_min = item.get("age_minutes")
    market = str(stock.get("market") or "US").upper()

    # Below pre-filter threshold or clearly a lagging recap -> discard immediately without wasting LLM tokens
    if rule_res.rule_score < settings.news_prefilter_score or rule_res.timeliness_type == "滞后复盘":
        rule_res.should_push = False
        rule_res.push_tier = "none"
        return rule_res

    llm_enabled = settings.llm_provider in {"gemini", "openai"} and bool(settings.llm_api_key.strip())
    if llm_enabled:
        llm_data = await _call_llm_scorer(client, settings, stock, item, rule_res)
        if llm_data:
            final_score = max(0, min(100, int(llm_data.get("final_score", rule_res.rule_score))))
            price_impact = str(llm_data.get("price_impact") or "低").strip()
            if price_impact not in {"高", "中", "低"}:
                price_impact = "高" if final_score >= settings.news_immediate_score else ("中" if final_score >= settings.news_min_score else "低")
            timeliness_type = str(llm_data.get("timeliness_type") or rule_res.timeliness_type).strip()
            if timeliness_type not in {"前瞻预警", "实时突发", "滞后复盘", "常规资讯"}:
                timeliness_type = rule_res.timeliness_type
            category = str(llm_data.get("category") or rule_res.category)
            reliability = str(llm_data.get("reliability") or rule_res.reliability)
            tier = assign_push_tier(
                final_score,
                price_impact,
                category,
                reliability,
                settings,
                timeliness_type=timeliness_type,
                age_minutes=age_min,
                market=market,
            )
            return FilterResult(
                rule_score=rule_res.rule_score,
                final_score=final_score,
                should_push=(tier == "immediate"),
                category=category,
                reliability=reliability,
                sentiment=str(llm_data.get("sentiment") or rule_res.sentiment),
                ai_summary=str(llm_data.get("chinese_summary") or "").strip(),
                reason=str(llm_data.get("reason") or rule_res.reason).strip(),
                used_llm=True,
                price_impact=price_impact,
                timeliness_type=timeliness_type,
                push_tier=tier,
            )

    # Pure rules fallback
    tier = assign_push_tier(
        rule_res.rule_score,
        rule_res.price_impact,
        rule_res.category,
        rule_res.reliability,
        settings,
        timeliness_type=rule_res.timeliness_type,
        age_minutes=age_min,
        market=market,
    )
    rule_res.push_tier = tier
    rule_res.should_push = (tier == "immediate")
    return rule_res
