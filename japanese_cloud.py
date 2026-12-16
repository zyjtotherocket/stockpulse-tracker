"""24x7 Cloud Daily Japanese Workplace & Legal Learner + Interactive Telegram Bot.

Features:
1. Resilient Gemini generation with cross-attempt accumulation & buffer requests (no more
   spurious failures when a couple words overlap with cooldown words).
2. Ebbinghaus Spaced Repetition System (SRS):
   - Normal words review schedule: 1 -> 3 -> 7 -> 15 -> 30 -> 60 -> 90 days (then every 90d).
   - Starred/important words schedule: 1 -> 2 -> 5 -> 10 -> 21 -> 45 -> 75 days.
   - Mastered words enter 180-day dormant check-in.
   - Daily 20 words = up to 6 due SRS review words + remaining brand-new N2/N1 words.
   - Daily 5 memorization sentences weave in both new words and due review words.
3. Interactive Telegram Reply Command Engine (`poll-commands`):
   - Strictly restricted to the owner's configured TELEGRAM_CHAT_ID.
   - Supports: 重点/收藏, 掌握/学会, 重学/忘了, 测验/抽查 (with Telegram spoiler answers),
     再来一组/加练, 主题 <xxx>, 比例 法律<N>%, 难度 <N1|N2|N2N1>, 进度/统计, 帮助,
     plus free-form Japanese/legal Q&A powered by Gemini!
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("japanese_cloud")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HISTORY_PATH = DATA_DIR / "japanese_history.json"
SEED_PATH = BASE_DIR / "japanese_seed.json"
STOCK_DB_PATH = DATA_DIR / "stock_tracker.db"
LOCAL_ENV_PATH = BASE_DIR / ".env"

JST = dt.timezone(dt.timedelta(hours=9))
TELEGRAM_MAX_CHARS = 3900

DEFAULT_MODEL_CANDIDATES = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.5-flash",
]

# Spaced repetition intervals in days (Ebbinghaus curve extending to 2-3 months)
SRS_INTERVALS_NORMAL = [1, 3, 7, 15, 30, 60, 90]
SRS_INTERVALS_STARRED = [1, 2, 5, 10, 21, 45, 75]
MASTERED_INTERVAL_DAYS = 180
MAX_DAILY_REVIEW_WORDS = 6
TARGET_DAILY_WORDS = 20
TARGET_DAILY_SENTENCES = 5

DAILY_THEMES = [
    "跨部门认知对齐与项目推进 / 合同核心条款",
    "委婉催办、进度确认与日程调整 / 违约与救济措施",
    "向上汇报、结论先行与风险提示 / 合规审查与监管应对",
    "会议讨论、异议表达与折中谈判 / 保密义务与信息管理",
    "商务邮件高频敬语与缓冲表达 / 知识产权与归属条款",
    "供应商沟通、验收交付与变更协商 / 个人信息与数据合规",
    "内部审批、事前疏通（根回し）与立项 / 赔偿责任与免责边界",
    "突发故障致歉、补救说明与复盘 / 争议解决与管辖仲裁",
    "价格条件交涉、续约与解约沟通 / 劳动法务与内部规章",
    "会议纪要整理、分工指派与跟进 / 公司治理与授权审批",
    "客户接待、提案说明与反馈吸收 / 公平交易与反垄断合规",
    "季度复盘、目标调整与预算协商 / 跨境业务与外包管理法务",
]


def _parse_env_file(path: Path) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip().strip('"').strip("'")
    return result


def load_config() -> Dict[str, str]:
    """Load credentials from GitHub Actions env vars, falling back to local .env / SQLite."""
    env_file = _parse_env_file(LOCAL_ENV_PATH)
    db_rows: Dict[str, str] = {}
    if STOCK_DB_PATH.exists():
        try:
            conn = sqlite3.connect(f"file:{STOCK_DB_PATH}?mode=ro", uri=True)
            db_rows = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM settings").fetchall()}
            conn.close()
        except Exception:
            pass

    def pick_multi(env_keys: Tuple[str, ...], db_key: str, default: str = "") -> str:
        for ek in env_keys:
            val = os.getenv(ek, "")
            if val and val.strip():
                return val.strip()
        for ek in env_keys:
            val = env_file.get(ek, "")
            if val and val.strip():
                return val.strip()
        val = db_rows.get(db_key, "")
        if val and val.strip():
            return val.strip()
        return default

    return {
        "telegram_bot_token": pick_multi(("JAPANESE_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"), "telegram_bot_token"),
        "telegram_chat_id": pick_multi(("JAPANESE_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID"), "telegram_chat_id"),
        "llm_api_key": pick_multi(("LLM_API_KEY",), "llm_api_key"),
        "llm_model": pick_multi(("JAPANESE_LLM_MODEL",), "llm_model", ""),
    }


def _today_jst() -> dt.date:
    return dt.datetime.now(JST).date()


def _parse_date(date_str: str, fallback: dt.date) -> dt.date:
    try:
        return dt.date.fromisoformat(str(date_str)[:10])
    except Exception:
        return fallback


def _next_interval_days(stage: int, starred: bool, mastered: bool) -> int:
    if mastered:
        return MASTERED_INTERVAL_DAYS
    schedule = SRS_INTERVALS_STARRED if starred else SRS_INTERVALS_NORMAL
    idx = max(0, min(stage, len(schedule) - 1))
    return schedule[idx]


def _ensure_history_schema(data: Dict[str, Any]) -> Dict[str, Any]:
    """Upgrade legacy v1 history (flat learned_words list) into v2 SRS vocab dict seamlessly."""
    today = _today_jst()
    data.setdefault("learned_words", [])
    data.setdefault("recent_sentences", [])
    data.setdefault("sent_dates", [])
    data.setdefault("vocab", {})
    data.setdefault("prefs", {})
    data.setdefault("last_update_id", 0)

    prefs = data["prefs"]
    prefs.setdefault("legal_ratio", 0.30)  # 30% legal, 70% daily workplace
    prefs.setdefault("level_focus", "N2/N1")
    prefs.setdefault("next_theme", "")
    prefs.setdefault("max_review_per_day", MAX_DAILY_REVIEW_WORDS)

    vocab: Dict[str, Dict[str, Any]] = data["vocab"]
    last_sent = _parse_date(data["sent_dates"][-1], today - dt.timedelta(days=1)) if data["sent_dates"] else today - dt.timedelta(days=1)

    # Migrate any legacy flat learned_words not yet in vocab dict
    for idx, term in enumerate(data["learned_words"]):
        t = str(term).strip()
        if not t or t in vocab:
            continue
        # Stagger migrated words across next 1..7 days so they don't all flood on day 1
        stagger = (idx % 7) + 1
        vocab[t] = {
            "term": t,
            "reading": "",
            "level": "N1/N2",
            "category": "日常职场",
            "meaning": "",
            "collocation": "",
            "note": "",
            "first_seen": last_sent.isoformat(),
            "last_seen": last_sent.isoformat(),
            "next_review": (last_sent + dt.timedelta(days=stagger)).isoformat(),
            "stage": 0,
            "times_seen": 1,
            "starred": False,
            "mastered": False,
        }

    return data


def load_history() -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if HISTORY_PATH.exists():
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _ensure_history_schema(data)
        except Exception as exc:
            logger.warning("Failed to parse history file, reinitializing: %s", exc)

    if SEED_PATH.exists():
        try:
            seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
            if isinstance(seed, dict):
                logger.info("Seeded history with %d prior words.", len(seed.get("learned_words", [])))
                return _ensure_history_schema(seed)
        except Exception as exc:
            logger.warning("Failed to parse seed file: %s", exc)

    return _ensure_history_schema({})


def save_history(history: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    vocab = history.get("vocab", {})
    # Keep learned_words mirrored for easy inspection
    seen = set()
    unique_words: List[str] = []
    for w in list(history.get("learned_words", [])) + list(vocab.keys()):
        if w and w not in seen:
            seen.add(w)
            unique_words.append(w)
    history["learned_words"] = unique_words
    history["recent_sentences"] = history.get("recent_sentences", [])[-120:]
    history["sent_dates"] = sorted(set(history.get("sent_dates", [])))[-365:]
    HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")


def _extract_json(raw_text: str) -> Dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def call_gemini(
    api_key: str,
    prompt: str,
    preferred_model: str = "",
    json_mode: bool = True,
    temperature: float = 0.7,
) -> Tuple[Any, str]:
    candidates: List[str] = []
    if preferred_model:
        candidates.append(preferred_model)
    for m in DEFAULT_MODEL_CANDIDATES:
        if m not in candidates:
            candidates.append(m)

    gen_cfg: Dict[str, Any] = {"temperature": temperature}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    last_err = "no models tried"
    for model in candidates:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
        )
        body = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": gen_cfg,
            }
        ).encode("utf-8")
        for retry in range(2):
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                logger.info("Calling Gemini model: %s (attempt %d/2)", model, retry + 1)
                req_timeout = 45 if "lite" in model else 75
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                return (_extract_json(text) if json_mode else text.strip()), model
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:240].replace(api_key, "***")
                last_err = f"{model} HTTP {exc.code}: {err_body}"
                if exc.code in {429, 500, 502, 503, 504} and retry < 1:
                    wait_s = 4
                    logger.warning("Model %s transient HTTP %s; retrying in %ds...", model, exc.code, wait_s)
                    time.sleep(wait_s)
                    continue
                logger.warning("Model %s failed (%s), trying next fallback...", model, exc.code)
                break
            except Exception as exc:
                last_err = f"{model} error: {str(exc).replace(api_key, '***')}"
                if retry < 1:
                    wait_s = 4
                    logger.warning("Model %s transient error; retrying in %ds...", model, wait_s)
                    time.sleep(wait_s)
                    continue
                logger.warning("Model %s error: %s", model, last_err)
                break

    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")


def select_due_reviews(history: Dict[str, Any], today: dt.date) -> List[Dict[str, Any]]:
    """Select up to max_review_per_day words due for spaced-repetition review."""
    vocab: Dict[str, Dict[str, Any]] = history.get("vocab", {})
    max_reviews = int(history.get("prefs", {}).get("max_review_per_day", MAX_DAILY_REVIEW_WORDS))
    if max_reviews <= 0:
        return []

    due: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for term, card in vocab.items():
        if card.get("mastered"):
            # Only revisit mastered words if >= 180 days passed
            next_rev = _parse_date(card.get("next_review", ""), today + dt.timedelta(days=1))
            if next_rev > today:
                continue
        last_seen = _parse_date(card.get("last_seen", ""), today - dt.timedelta(days=1))
        if last_seen >= today:
            continue
        next_rev = _parse_date(card.get("next_review", ""), today)
        if next_rev <= today:
            overdue_days = (today - next_rev).days
            priority_star = 0 if card.get("starred") else 1
            due.append((priority_star, -overdue_days, card.get("first_seen", ""), card))

    due.sort(key=lambda x: (x[0], x[1], x[2]))
    return [item[3] for item in due[:max_reviews]]


def enrich_review_cards(
    api_key: str,
    preferred_model: str,
    cards: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Fill in missing reading/meaning/collocation for migrated legacy cards in one quick batch."""
    missing = [c["term"] for c in cards if not c.get("meaning") or not c.get("reading")]
    if not missing:
        return cards

    prompt = (
        "请为以下日语 N2/N1 职场与法律词汇补全精准词卡信息，仅输出合法 JSON 对象 "
        '{"items": [{"term": "...", "reading": "纯平假名", "level": "N1或N2", '
        '"category": "日常职场或法律实务", "meaning": "15字以内简明中文", '
        '"collocation": "1个地道搭配短语（附中文）", "note": "20字以内极简提示"}]}。\n'
        f"词汇列表：{'、'.join(missing)}"
    )
    try:
        res, _ = call_gemini(api_key, prompt, preferred_model, json_mode=True, temperature=0.2)
        raw_items = res if isinstance(res, list) else (res.get("items") or res.get("words") or [])
        by_term = {
            str(it.get("term", "")).strip(): it
            for it in raw_items
            if isinstance(it, dict) and it.get("term")
        }
        for c in cards:
            info = by_term.get(c["term"])
            if info:
                c["reading"] = str(info.get("reading") or c.get("reading") or "").strip()
                c["level"] = str(info.get("level") or c.get("level") or "N1/N2").strip().upper()
                c["category"] = str(info.get("category") or c.get("category") or "日常职场").strip()
                c["meaning"] = str(info.get("meaning") or c.get("meaning") or "").strip()
                c["collocation"] = str(info.get("collocation") or c.get("collocation") or "").strip()
                c["note"] = str(info.get("note") or c.get("note") or "").strip()
    except Exception as exc:
        logger.warning("Failed to enrich migrated review cards: %s", exc)
    return cards


def build_new_words_prompt(
    study_date: str,
    theme_hint: str,
    need_biz: int,
    need_law: int,
    level_focus: str,
    excluded_words: List[str],
    review_terms: List[str],
    recent_sentences: List[str],
    need_sentences: bool,
) -> str:
    # Request a small buffer so even if 1-2 words overlap, we still hit exact target in 1 shot
    req_biz = need_biz + (2 if need_biz > 0 else 0)
    req_law = need_law + (2 if need_law > 0 else 0)
    req_total = req_biz + req_law

    exclude_block = "、".join(excluded_words[-600:]) if excluded_words else "（暂无）"
    review_block = "、".join(review_terms) if review_terms else "（今日无旧词复习）"
    sent_block = "\n".join(f"- {s}" for s in recent_sentences[-15:]) if recent_sentences else "（暂无）"

    sent_section = ""
    if need_sentences:
        sent_section = f"""
2. **sentences 数组必须严格包含 {TARGET_DAILY_SENTENCES} 句值得晨间通勤反复背诵的精品日语例句**：
   - 其中 **3 句**为日常日企高频商务金句（邮件/会议/汇报/协商），**2 句**为实用法律/法务沟通金句（审合同/风险提示/合规建议/权利保留）。
   - 请尽量自然融入今日新词，并**尽量把 1～2 个今日记忆曲线复习词（{review_block}）融入新语境的例句中**，达到在真实工作场景中二次巩固的效果！
   - 长度适中（25～55 字左右），地道自然、符合日本职场真实敬语规范。
   - 不要与近期背诵句子雷同：
     {sent_block}
   - 每句包含字段：
     - `scene`: 使用场景标签（如 `邮件沟通 · 委婉催办`、`法务审合同 · 风险提示`）
     - `japanese`: 地道日文原句
     - `reading`: 整句准确对应的平假名读音（保留标点符号，方便跟读）
     - `chinese`: 精准流畅的中文翻译
     - `key_point`: 1 句背诵要点/核心句型或敬语亮点（35字以内）
"""

    return f"""你是精通日本企业职场实务与企业法务（法律/合规/合同）的高级日语教练。
请为一名从事法律工作、在日企日常环境中工作的学习者，生成今日（{study_date}）的全新学习资料。

今日主题方向：{theme_hint}
级别偏好：{level_focus}

严格要求：
1. **words 数组请提供 {req_total} 个真实、高频、地道的 {level_focus} 级日语新词**（多给几个作为去重余量）：
   - 前 **{req_biz} 个** 的 `category` 必须为 `"日常职场"`（覆盖会议、邮件、向上汇报、跨部门协调、进度管理、商务谈判等真实日企高频词）。
   - 后 **{req_law} 个** 的 `category` 必须为 `"法律实务"`（覆盖合同审查、合规、隐私/数据保护、违约救济、公司法务、争议解决等实用法律高频词）。
   - **不要重复**以下冷却期内的词：
     {exclude_block}
   - 词表内部也不能重复。
   - 每个词包含字段：
     - `term`: 日语常用写法（汉字+假名）
     - `reading`: 准确无误的纯平假名读音
     - `level`: `"N2"` 或 `"N1"`
     - `category`: `"日常职场"` 或 `"法律实务"`
     - `meaning`: 简明精准的中文释义（15字以内）
     - `collocation`: 1 个地道日企/法务高频搭配短语（附简短中文意，如 `認識のすり合わせ（对齐认知）`）
     - `note`: 极简用法提示/语气差异/易混辨析（25字以内）
{sent_section}
请仅输出严格合法的 JSON 对象：
{{
  "date": "{study_date}",
  "theme": "今日中文主题（18字以内）",
  "words": [ ... ],
  "sentences": [ ... ]
}}
"""


def _is_legal_category(cat: str) -> bool:
    lowered = cat.strip().lower()
    return any(k in lowered for k in ("法律", "法务", "法務", "合同", "合规", "legal", "law"))


def generate_daily_pack(
    cfg: Dict[str, str],
    history: Dict[str, Any],
    study_date: str,
    today: dt.date,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    """Generate exact 20 words (SRS reviews + new words) + 5 sentences with resilient accumulation."""
    prefs = history.get("prefs", {})
    legal_ratio = float(prefs.get("legal_ratio", 0.30))
    legal_ratio = max(0.10, min(0.90, legal_ratio))
    level_focus = str(prefs.get("level_focus") or "N2/N1")

    due_reviews = select_due_reviews(history, today)
    due_reviews = enrich_review_cards(cfg["llm_api_key"], cfg["llm_model"], due_reviews)
    # Keep only review cards that have valid meaning & reading
    valid_reviews = [c for c in due_reviews if c.get("term") and c.get("meaning")]

    need_new_total = max(10, TARGET_DAILY_WORDS - len(valid_reviews))
    need_law = max(1, round(need_new_total * legal_ratio))
    need_biz = max(1, need_new_total - need_law)

    # Custom next_theme from user Telegram command takes priority once
    custom_theme = str(prefs.get("next_theme") or "").strip()
    if custom_theme:
        theme_hint = custom_theme
    else:
        theme_idx = (today.toordinal() + len(history.get("sent_dates", []))) % len(DAILY_THEMES)
        theme_hint = DAILY_THEMES[theme_idx]

    # Exclude all words currently in vocab (either in cooldown or already chosen as review today)
    excluded_set = set(history.get("vocab", {}).keys()) | {c["term"] for c in valid_reviews}
    review_readings = {c.get("reading", "").strip() for c in valid_reviews if c.get("reading")}
    review_terms = [c["term"] for c in valid_reviews]
    recent_sentences: List[str] = history.get("recent_sentences", [])

    collected_biz: List[Dict[str, str]] = []
    collected_law: List[Dict[str, str]] = []
    collected_sentences: List[Dict[str, str]] = []
    theme_final = custom_theme or theme_hint
    used_model = ""

    for attempt in range(1, 5):
        rem_biz = max(0, need_biz - len(collected_biz))
        rem_law = max(0, need_law - len(collected_law))
        need_sents = len(collected_sentences) < TARGET_DAILY_SENTENCES
        if rem_biz == 0 and rem_law == 0 and not need_sents:
            break

        prompt = build_new_words_prompt(
            study_date=study_date,
            theme_hint=theme_hint,
            need_biz=rem_biz,
            need_law=rem_law,
            level_focus=level_focus,
            excluded_words=sorted(excluded_set),
            review_terms=review_terms,
            recent_sentences=recent_sentences,
            need_sentences=need_sents,
        )
        raw, model = call_gemini(cfg["llm_api_key"], prompt, cfg["llm_model"], json_mode=True)
        if isinstance(raw, list) and raw and isinstance(raw[0], dict):
            raw = raw[0]
        if not isinstance(raw, dict):
            continue
        used_model = model
        if attempt == 1 and raw.get("theme"):
            theme_final = str(raw["theme"]).strip()

        for w in raw.get("words") or []:
            if not isinstance(w, dict):
                continue
            term = str(w.get("term", "")).strip()
            reading = str(w.get("reading", "")).strip()
            meaning = str(w.get("meaning", "")).strip()
            if not term or not reading or not meaning or term in excluded_set or reading in review_readings:
                continue
            cat = str(w.get("category", "日常职场")).strip() or "日常职场"
            item = {
                "term": term,
                "reading": reading,
                "level": str(w.get("level", "N1/N2")).strip().upper() or "N1/N2",
                "category": "法律实务" if _is_legal_category(cat) else "日常职场",
                "meaning": meaning,
                "collocation": str(w.get("collocation", "")).strip(),
                "note": str(w.get("note", "")).strip(),
                "is_review": False,
            }
            if item["category"] == "法律实务":
                if len(collected_law) < need_law:
                    collected_law.append(item)
                    excluded_set.add(term)
            else:
                if len(collected_biz) < need_biz:
                    collected_biz.append(item)
                    excluded_set.add(term)

        if need_sents:
            seen_jp = {s["japanese"] for s in collected_sentences}
            for s in raw.get("sentences") or []:
                if not isinstance(s, dict):
                    continue
                jp = str(s.get("japanese", "")).strip()
                zh = str(s.get("chinese", "")).strip()
                if not jp or not zh or jp in seen_jp:
                    continue
                seen_jp.add(jp)
                collected_sentences.append(
                    {
                        "scene": str(s.get("scene", "职场表达")).strip() or "职场表达",
                        "japanese": jp,
                        "reading": str(s.get("reading", "")).strip(),
                        "chinese": zh,
                        "key_point": str(s.get("key_point", "")).strip(),
                    }
                )
                if len(collected_sentences) >= TARGET_DAILY_SENTENCES:
                    break

        logger.info(
            "Generation attempt %d via %s -> biz=%d/%d, law=%d/%d, sentences=%d/%d",
            attempt,
            model,
            len(collected_biz),
            need_biz,
            len(collected_law),
            need_law,
            len(collected_sentences),
            TARGET_DAILY_SENTENCES,
        )

    new_words = collected_biz + collected_law
    if len(new_words) + len(valid_reviews) < 12 or len(collected_sentences) < 3:
        raise RuntimeError(
            f"Insufficient content generated after 4 attempts: new={len(new_words)}, "
            f"review={len(valid_reviews)}, sentences={len(collected_sentences)}"
        )

    # Decorate review cards for display
    review_display: List[Dict[str, Any]] = []
    for c in valid_reviews:
        last_d = _parse_date(c.get("last_seen", ""), today - dt.timedelta(days=1))
        gap_days = max(1, (today - last_d).days)
        stage_num = int(c.get("stage", 0)) + 1
        star_tag = "⭐重点·" if c.get("starred") else ""
        review_display.append(
            {
                "term": c["term"],
                "reading": c.get("reading", ""),
                "level": c.get("level", "N1/N2"),
                "category": c.get("category", "日常职场"),
                "meaning": c.get("meaning", ""),
                "collocation": c.get("collocation", ""),
                "note": c.get("note", ""),
                "is_review": True,
                "review_badge": f"{star_tag}第{stage_num}轮复习·隔{gap_days}天",
            }
        )

    payload = {
        "date": study_date,
        "theme": theme_final,
        "review_words": review_display,
        "new_words": new_words,
        "sentences": collected_sentences[:TARGET_DAILY_SENTENCES],
    }
    return payload, valid_reviews, used_model


def _chunk_blocks(header: str, blocks: List[str], max_chars: int = TELEGRAM_MAX_CHARS) -> List[str]:
    messages: List[str] = []
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                messages.append(current)
            current = block
    if current:
        messages.append(current)
    return messages


def build_telegram_messages(payload: Dict[str, Any]) -> List[str]:
    study_date = str(payload.get("date") or "")
    theme = str(payload.get("theme") or "日企职场 & 法律实务").strip()
    review_words: List[Dict[str, Any]] = payload.get("review_words") or []
    new_words: List[Dict[str, Any]] = payload.get("new_words") or []
    sentences: List[Dict[str, Any]] = payload.get("sentences") or []

    biz_words = [w for w in new_words if not _is_legal_category(str(w.get("category", "")))]
    law_words = [w for w in new_words if _is_legal_category(str(w.get("category", "")))]
    total_words = len(review_words) + len(biz_words) + len(law_words)

    review_sub = f"（含 {len(review_words)} 词记忆曲线复习）" if review_words else ""
    vocab_header = (
        f"🇯🇵 <b>每日日语职场学习｜词汇篇（共 {total_words} 词）</b>{review_sub}\n"
        f"📅 {html.escape(study_date)} · 主题：{html.escape(theme)}"
    )

    vocab_blocks: List[str] = []
    idx = 1

    def add_group(section_title: str, group: List[Dict[str, Any]]) -> None:
        nonlocal idx
        if not group:
            return
        lines = [f"<b>{html.escape(section_title)}</b>"]
        for w in group:
            term = html.escape(w["term"])
            reading = html.escape(w.get("reading", ""))
            level = html.escape(w.get("level", "N1/N2"))
            meaning = html.escape(w.get("meaning", ""))
            collocation = html.escape(w.get("collocation", ""))
            note = html.escape(w.get("note", ""))
            badge = f" <code>[{html.escape(w['review_badge'])}]</code>" if w.get("review_badge") else ""

            head = f"{idx}. <b>{term}</b>（{reading}）<code>[{level}]</code>{badge} — {meaning}"
            extras = []
            if collocation:
                extras.append(f"搭配：{collocation}")
            if note:
                extras.append(note)
            if extras:
                lines.append(f"{head}\n   <i>{' ｜ '.join(extras)}</i>")
            else:
                lines.append(head)
            idx += 1

        header_line = lines[0]
        item_lines = lines[1:]
        for start in range(0, len(item_lines), 7):
            part = item_lines[start : start + 7]
            vocab_blocks.append("\n".join(([header_line] + part) if start == 0 else part))

    if review_words:
        add_group(f"🔁 艾宾浩斯记忆复习（{len(review_words)} 词）", review_words)
    add_group(f"💼 今日新词 · 日常日企职场（{len(biz_words)} 词）", biz_words)
    add_group(f"⚖️ 今日新词 · 法律与法务实务（{len(law_words)} 词）", law_words)
    messages = _chunk_blocks(vocab_header, vocab_blocks)

    sent_header = (
        f"✍️ <b>每日日语背诵金句（共 {len(sentences)} 句）</b>\n"
        f"📅 {html.escape(study_date)} · 建议通勤跟读背诵"
    )
    sent_blocks: List[str] = []
    for s_idx, s in enumerate(sentences, start=1):
        lines = [
            f"<b>{s_idx}. [{html.escape(s['scene'])}]</b>",
            f"🇯🇵 <b>{html.escape(s['japanese'])}</b>",
        ]
        if s.get("reading"):
            lines.append(f"🔤 <code>{html.escape(s['reading'])}</code>")
        lines.append(f"🇨🇳 {html.escape(s['chinese'])}")
        if s.get("key_point"):
            lines.append(f"💡 <i>{html.escape(s['key_point'])}</i>")
        sent_blocks.append("\n".join(lines))

    sent_blocks.append(
        "💬 <i>可直接回复本窗口：<code>重点 词</code>｜<code>掌握 词</code>｜<code>测验</code>｜"
        "<code>再来一组</code>｜<code>主题 xxx</code>｜或直接问任何日语问题（回复 <code>帮助</code> 看全部指令）</i>"
    )

    messages.extend(_chunk_blocks(sent_header, sent_blocks))
    return messages


def send_telegram_html(bot_token: str, chat_id: str, html_text: str) -> Tuple[bool, str]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if resp.status == 200 and data.get("ok"):
                return True, f"ok(message_id={data.get('result', {}).get('message_id', '')})"
            return False, f"api_error: {data.get('description', 'unknown')}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200].replace(bot_token, "***")
        return False, f"http_{exc.code}: {body}"
    except Exception as exc:
        return False, f"network_error: {str(exc).replace(bot_token, '***')}"


def fetch_telegram_updates(bot_token: str, offset: int) -> List[Dict[str, Any]]:
    params = urllib.parse.urlencode({"offset": offset, "timeout": 0, "limit": 50})
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates?{params}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if data.get("ok"):
                return data.get("result") or []
            logger.warning("getUpdates returned not ok: %s", data.get("description"))
    except Exception as exc:
        logger.warning("getUpdates failed: %s", str(exc).replace(bot_token, "***"))
    return []


def record_sent_pack(
    history: Dict[str, Any],
    payload: Dict[str, Any],
    today: dt.date,
    mark_daily_sent: bool = True,
) -> None:
    vocab = history["vocab"]
    today_iso = today.isoformat()

    # Advance SRS stage for reviewed words
    for rw in payload.get("review_words") or []:
        term = rw["term"]
        card = vocab.get(term)
        if not card:
            continue
        card["stage"] = int(card.get("stage", 0)) + 1
        card["times_seen"] = int(card.get("times_seen", 1)) + 1
        card["last_seen"] = today_iso
        # Persist any newly enriched fields
        for k in ("reading", "level", "category", "meaning", "collocation", "note"):
            if rw.get(k):
                card[k] = rw[k]
        interval = _next_interval_days(card["stage"], bool(card.get("starred")), bool(card.get("mastered")))
        card["next_review"] = (today + dt.timedelta(days=interval)).isoformat()

    # Add newly learned words at stage 0 (next review = tomorrow, Day +1)
    for nw in payload.get("new_words") or []:
        term = nw["term"]
        interval = _next_interval_days(0, False, False)
        vocab[term] = {
            "term": term,
            "reading": nw.get("reading", ""),
            "level": nw.get("level", "N1/N2"),
            "category": nw.get("category", "日常职场"),
            "meaning": nw.get("meaning", ""),
            "collocation": nw.get("collocation", ""),
            "note": nw.get("note", ""),
            "first_seen": today_iso,
            "last_seen": today_iso,
            "next_review": (today + dt.timedelta(days=interval)).isoformat(),
            "stage": 0,
            "times_seen": 1,
            "starred": False,
            "mastered": False,
        }

    history["recent_sentences"].extend(s["japanese"] for s in (payload.get("sentences") or []))
    if mark_daily_sent:
        history["sent_dates"].append(today_iso)
    # Consume one-time next_theme if set
    if history.get("prefs", {}).get("next_theme"):
        history["prefs"]["next_theme"] = ""


def run_daily_send(
    cfg: Dict[str, str],
    history: Dict[str, Any],
    force: bool = False,
    dry_run: bool = False,
    mark_daily_sent: bool = True,
) -> bool:
    today = _today_jst()
    study_date = today.isoformat()

    if not dry_run and not force and study_date in history.get("sent_dates", []):
        logger.info("Already sent for JST date %s; skipping.", study_date)
        return False

    payload, _, used_model = generate_daily_pack(cfg, history, study_date, today)
    messages = build_telegram_messages(payload)
    logger.info(
        "Generated %d review + %d new words + %d sentences via %s | theme=%s | parts=%d",
        len(payload["review_words"]),
        len(payload["new_words"]),
        len(payload["sentences"]),
        used_model,
        payload["theme"],
        len(messages),
    )

    if dry_run:
        preview = {
            "model": used_model,
            "date": payload["date"],
            "theme": payload["theme"],
            "review_count": len(payload["review_words"]),
            "new_count": len(payload["new_words"]),
            "sentence_count": len(payload["sentences"]),
            "sample_reviews": [f"{w['term']} ({w['review_badge']})" for w in payload["review_words"][:3]],
            "sample_new": [f"{w['term']}({w['reading']}) [{w['category']}]" for w in payload["new_words"][:4]],
            "sample_sentence": payload["sentences"][0]["japanese"],
            "message_char_lengths": [len(m) for m in messages],
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return False

    all_ok = True
    for idx, msg in enumerate(messages, start=1):
        ok, detail = send_telegram_html(cfg["telegram_bot_token"], cfg["telegram_chat_id"], msg)
        logger.info("Telegram part %d/%d: %s", idx, len(messages), detail)
        if not ok:
            all_ok = False

    if not all_ok:
        raise RuntimeError("Telegram delivery failed; history not updated.")

    record_sent_pack(history, payload, today, mark_daily_sent=mark_daily_sent)
    return True


# =========================================================
# Interactive Telegram Command Handlers
# =========================================================

def _split_terms(raw: str) -> List[str]:
    parts = re.split(r"[\s,，、;；/]+", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def _find_matching_term(vocab: Dict[str, Any], query: str) -> Optional[str]:
    q = query.strip()
    if q in vocab:
        return q
    for term, card in vocab.items():
        if card.get("reading") == q or q in term:
            return term
    return None


def _build_help_html() -> str:
    return (
        "🤖 <b>日语职场学习助手 · 聊天指令指南</b>\n\n"
        "📌 <b>词库与记忆曲线控制</b>\n"
        "• <code>重点 瑕疵 抵触</code> — 标星高频重点词，加快复习周期（1→2→5→10→21→45→75天；词库里没有的词也会自动收录）\n"
        "• <code>掌握 すり合わせ</code> — 标记已完全掌握，移出常规复习（半年后才偶尔抽查）\n"
        "• <code>重学 準拠</code> — 重置记忆曲线，明天立即重新复习\n\n"
        "🎯 <b>即时练习与自定义偏好</b>\n"
        "• <code>测验</code> 或 <code>抽查</code> — 随机抽 5 个已学词出题（含可点击揭晓的隐藏答案）\n"
        "• <code>再来一组</code> — 立即额外推送一组新词 + 5 句背诵金句\n"
        "• <code>主题 隐私合规与跨境数据</code> — 指定下一次每日推送的学习主题\n"
        "• <code>比例 法律50%</code> — 永久调整每日法律实务词占比（如 20%～80%）\n"
        "• <code>统计</code> — 查看已学词数、重点词、近期复习计划与当前偏好\n\n"
        "💬 <b>日语教练问答（直接发任何文字即可！）</b>\n"
        "• 直接提问词义辨析、合同翻译、日企邮件敬语润色，例如：\n"
        "  <i>「踏まえる」和「基づく」在法务意见书里有什么区别？</i>\n"
        "  <i>帮我把「这个条款风险太高我们不能接受」改写成地道日企委婉表达</i>"
    )


def _handle_quiz(cfg: Dict[str, str], history: Dict[str, Any]) -> str:
    vocab = history.get("vocab", {})
    candidates = [c for c in vocab.values() if not c.get("mastered")]
    if not candidates:
        return "词库里还没有可抽查的词汇哦，回复 <code>再来一组</code> 先学第一批吧！"

    random.shuffle(candidates)
    # Prioritize starred & higher-priority cards
    candidates.sort(key=lambda c: (0 if c.get("starred") else 1))
    picked = candidates[:5]
    picked = enrich_review_cards(cfg["llm_api_key"], cfg["llm_model"], picked)
    for c in picked:
        if c["term"] in vocab:
            vocab[c["term"]].update(c)

    lines = [
        "📝 <b>随堂词汇抽查（共 5 题）</b>",
        "<i>先在心里默念读音与意思，再点击黑色遮罩核对答案 👇</i>",
        "",
    ]
    for i, c in enumerate(picked, start=1):
        star = "⭐ " if c.get("starred") else ""
        term = html.escape(c["term"])
        ans = f"{c.get('reading', '')}｜{c.get('meaning', '')}"
        if c.get("collocation"):
            ans += f"（{c['collocation']}）"
        lines.append(f"{i}. {star}<b>{term}</b> <code>[{html.escape(c.get('level', 'N1/N2'))}]</code>")
        lines.append(f"   答案：<tg-spoiler>{html.escape(ans)}</tg-spoiler>")

    lines.append("")
    lines.append("💡 <i>忘掉的词直接回复 <code>重学 词</code>，特别重要的回复 <code>重点 词</code>！</i>")
    return "\n".join(lines)


def _handle_stats(history: Dict[str, Any]) -> str:
    today = _today_jst()
    vocab = history.get("vocab", {})
    prefs = history.get("prefs", {})
    total = len(vocab)
    starred = [t for t, c in vocab.items() if c.get("starred") and not c.get("mastered")]
    mastered = sum(1 for c in vocab.values() if c.get("mastered"))
    due_today = sum(
        1
        for c in vocab.values()
        if not c.get("mastered") and _parse_date(c.get("next_review", ""), today + dt.timedelta(days=1)) <= today
    )
    due_7d = sum(
        1
        for c in vocab.values()
        if not c.get("mastered")
        and today < _parse_date(c.get("next_review", ""), today + dt.timedelta(days=30)) <= today + dt.timedelta(days=7)
    )
    legal_pct = round(float(prefs.get("legal_ratio", 0.30)) * 100)
    next_theme = prefs.get("next_theme") or "自动轮换"
    star_preview = "、".join(starred[:12]) + ("…" if len(starred) > 12 else "") if starred else "暂无"

    return (
        "📊 <b>日语学习进度与记忆曲线统计</b>\n\n"
        f"• 累计学习天数：<b>{len(history.get('sent_dates', []))}</b> 天\n"
        f"• 词库总词汇量：<b>{total}</b> 词（已掌握 {mastered} 词｜标星重点 {len(starred)} 词）\n"
        f"• 待复习队列：今日到期 <b>{due_today}</b> 词｜未来 7 天到期 <b>{due_7d}</b> 词\n"
        f"• 记忆复习节奏：普通词 1→3→7→15→30→60→90天｜重点词 1→2→5→10→21→45→75天\n"
        f"• 当前内容偏好：日常职场 <b>{100 - legal_pct}%</b> / 法律实务 <b>{legal_pct}%</b>｜级别 <code>{html.escape(str(prefs.get('level_focus', 'N2/N1')))}</code>\n"
        f"• 下次指定主题：{html.escape(next_theme)}\n"
        f"• ⭐ 标星重点词：{html.escape(star_preview)}"
    )


def _handle_freeform_qa(cfg: Dict[str, str], user_text: str) -> str:
    prompt = (
        "你是用户的专属日企职场与法律实务日语私教（用户从事法律工作，日常在日企使用 N2/N1 级日语）。\n"
        "请直接回答用户的消息（可能是词义辨析、合同/邮件翻译润色、敬语建议或例句请求）。\n"
        "要求：\n"
        "1. 用简洁清晰的中文回答，日文例句或词条附上平假名读音；\n"
        "2. 给出 1~2 个可直接用于日企邮件/会议/法务沟通的地道版本；\n"
        "3. 输出纯文本（不要使用 Markdown 星号或代码块），总长度控制在 600 字以内，方便手机 Telegram 阅读。\n\n"
        f"用户消息：{user_text}"
    )
    answer, _ = call_gemini(cfg["llm_api_key"], prompt, cfg["llm_model"], json_mode=False, temperature=0.4)
    return f"🎓 <b>日语教练回复</b>\n\n{html.escape(str(answer))}"


def process_single_command(cfg: Dict[str, str], history: Dict[str, Any], text: str) -> bool:
    """Handle one owner message from Telegram; returns True if history changed."""
    raw = text.strip()
    if not raw:
        return False

    today = _today_jst()
    vocab = history["vocab"]
    prefs = history["prefs"]
    bot_token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]

    lower = raw.lower()

    # 1. Help / Start
    if lower in {"/start", "/help", "help", "帮助", "指令", "菜单"}:
        send_telegram_html(bot_token, chat_id, _build_help_html())
        return False

    # 2. Stats
    if lower in {"/stats", "stats", "统计", "进度", "词库"}:
        send_telegram_html(bot_token, chat_id, _handle_stats(history))
        return False

    # 3. Quiz
    if lower in {"/quiz", "quiz", "测验", "抽查", "测试", "复习测验"}:
        quiz_html = _handle_quiz(cfg, history)
        send_telegram_html(bot_token, chat_id, quiz_html)
        return True

    # 4. More study pack right now
    if lower in {"/more", "more", "再来一组", "加练", "发一组", "再发一组"}:
        send_telegram_html(bot_token, chat_id, "⏳ 收到！正在为您即时生成一组全新词汇与 5 句背诵金句，请稍候几秒…")
        run_daily_send(cfg, history, force=True, dry_run=False, mark_daily_sent=False)
        return True

    # 5. Star / Important words: 重点 xxx / 收藏 xxx
    m_star = re.match(r"^(?:/star|重点|收藏|标星|高频|⭐)\s+(.+)$", raw, re.I)
    if m_star:
        terms = _split_terms(m_star.group(1))
        added_or_updated: List[str] = []
        new_cards: List[Dict[str, Any]] = []
        for t in terms[:10]:
            matched = _find_matching_term(vocab, t)
            if matched:
                card = vocab[matched]
                card["starred"] = True
                card["mastered"] = False
                card["stage"] = min(int(card.get("stage", 0)), 1)
                card["next_review"] = (today + dt.timedelta(days=1)).isoformat()
                added_or_updated.append(matched)
            else:
                card = {
                    "term": t,
                    "reading": "",
                    "level": "N1/N2",
                    "category": "日常职场",
                    "meaning": "",
                    "collocation": "",
                    "note": "",
                    "first_seen": today.isoformat(),
                    "last_seen": today.isoformat(),
                    "next_review": (today + dt.timedelta(days=1)).isoformat(),
                    "stage": 0,
                    "times_seen": 1,
                    "starred": True,
                    "mastered": False,
                }
                vocab[t] = card
                new_cards.append(card)
                added_or_updated.append(t)
        if new_cards:
            enrich_review_cards(cfg["llm_api_key"], cfg["llm_model"], new_cards)
        send_telegram_html(
            bot_token,
            chat_id,
            f"⭐ 已将 <b>{html.escape('、'.join(added_or_updated))}</b> 设为重点高频词！\n"
            f"明天将优先安排复习，并按加密艾宾浩斯周期（1→2→5→10→21→45→75天）定期巩固。",
        )
        return True

    # 6. Mastered words: 掌握 xxx / 学会 xxx / 跳过 xxx
    m_master = re.match(r"^(?:/master|掌握|学会|太简单|跳过|不再复习)\s+(.+)$", raw, re.I)
    if m_master:
        terms = _split_terms(m_master.group(1))
        done_terms: List[str] = []
        not_found: List[str] = []
        for t in terms[:15]:
            matched = _find_matching_term(vocab, t)
            if matched:
                card = vocab[matched]
                card["mastered"] = True
                card["starred"] = False
                card["next_review"] = (today + dt.timedelta(days=MASTERED_INTERVAL_DAYS)).isoformat()
                done_terms.append(matched)
            else:
                not_found.append(t)
        parts = []
        if done_terms:
            parts.append(f"✅ 已标记掌握：<b>{html.escape('、'.join(done_terms))}</b>（已移出常规复习队列，半年后才偶尔抽查）。")
        if not_found:
            parts.append(f"ℹ️ 词库中暂未找到：{html.escape('、'.join(not_found))}")
        send_telegram_html(bot_token, chat_id, "\n".join(parts) or "请指定要标记掌握的词汇。")
        return bool(done_terms)

    # 7. Reset / Relearn words: 重学 xxx / 忘了 xxx
    m_reset = re.match(r"^(?:/reset|重学|忘了|不熟|再记)\s+(.+)$", raw, re.I)
    if m_reset:
        terms = _split_terms(m_reset.group(1))
        reset_terms: List[str] = []
        for t in terms[:10]:
            matched = _find_matching_term(vocab, t)
            if matched:
                card = vocab[matched]
                card["mastered"] = False
                card["stage"] = 0
                card["next_review"] = (today + dt.timedelta(days=1)).isoformat()
                reset_terms.append(matched)
        if reset_terms:
            send_telegram_html(
                bot_token,
                chat_id,
                f"🔁 已重置记忆曲线：<b>{html.escape('、'.join(reset_terms))}</b>，明天早 8 点会立刻安排复习！",
            )
            return True
        send_telegram_html(bot_token, chat_id, "词库中未找到该词；如需直接新增并重点复习，请回复 <code>重点 词汇</code>。")
        return False

    # 8. Set next theme: 主题 xxx
    m_theme = re.match(r"^(?:/theme|主题|明天主题|想学)\s+(.+)$", raw, re.I)
    if m_theme:
        theme = m_theme.group(1).strip()[:50]
        prefs["next_theme"] = theme
        send_telegram_html(
            bot_token,
            chat_id,
            f"🎯 已设定下一次推送主题：<b>{html.escape(theme)}</b>\n（如果想现在就学，回复 <code>再来一组</code> 即可立刻触发！）",
        )
        return True

    # 9. Adjust legal ratio: 比例 法律50% / 法律 50%
    m_ratio = re.match(r"^(?:/ratio|比例|调整比例|法律比例|法律)\s*(?:法律)?\s*(\d{1,2})\s*%?$", raw, re.I)
    if m_ratio:
        pct = max(10, min(90, int(m_ratio.group(1))))
        prefs["legal_ratio"] = round(pct / 100.0, 2)
        send_telegram_html(
            bot_token,
            chat_id,
            f"⚖️ 已更新每日词汇配比：日常日企职场 <b>{100 - pct}%</b> + 法律实务 <b>{pct}%</b>，从下一次推送起生效。",
        )
        return True

    # 10. Adjust JLPT level focus: 难度 N1 / 难度 N2 / 难度 N2N1
    m_lvl = re.match(r"^(?:/level|难度|级别)\s*(N1|N2|N2/?N1|N1/?N2)$", raw, re.I)
    if m_lvl:
        val = m_lvl.group(1).upper().replace("N2N1", "N2/N1").replace("N1N2", "N2/N1")
        prefs["level_focus"] = val
        send_telegram_html(bot_token, chat_id, f"📚 已调整词汇难度偏好为：<b>{html.escape(val)}</b>，从下一次推送起生效。")
        return True

    # 11. Free-form Japanese coach Q&A
    reply_html = _handle_freeform_qa(cfg, raw)
    send_telegram_html(bot_token, chat_id, reply_html)
    return False


def poll_and_handle_commands(cfg: Dict[str, str], history: Dict[str, Any]) -> bool:
    """Fetch new Telegram messages from the owner and process them. Returns True if history changed."""
    bot_token = cfg["telegram_bot_token"]
    owner_chat_id = str(cfg["telegram_chat_id"]).strip()
    if not bot_token or not owner_chat_id:
        return False

    last_uid = int(history.get("last_update_id", 0))
    updates = fetch_telegram_updates(bot_token, offset=last_uid + 1 if last_uid > 0 else 0)
    if not updates:
        logger.info("No new Telegram updates.")
        return False

    state_changed = False
    max_uid = last_uid
    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid > max_uid:
            max_uid = uid
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            continue
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if chat_id != owner_chat_id:
            logger.info("Ignoring message from unauthorized chat_id ending %s", chat_id[-4:])
            continue
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        logger.info("Processing owner Telegram command (update_id=%d, len=%d)", uid, len(text))
        try:
            changed = process_single_command(cfg, history, text)
            state_changed = state_changed or changed
        except Exception as exc:
            logger.error("Failed handling command update_id=%d: %s", uid, exc)
            send_telegram_html(bot_token, owner_chat_id, f"⚠️ 处理您的指令时遇到临时异常，请稍后再试一次。")

    if max_uid > last_uid:
        history["last_update_id"] = max_uid
        state_changed = True
    return state_changed


def _write_github_output(changed: bool) -> None:
    gh_out = os.getenv("GITHUB_OUTPUT", "").strip()
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Cloud Daily Japanese Learner & Telegram Bot")
    parser.add_argument(
        "mode",
        nargs="?",
        default="daily",
        choices=["daily", "poll-commands"],
        help="'daily' sends morning pack (after processing pending replies); 'poll-commands' checks Telegram replies.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Generate and validate without sending Telegram")
    parser.add_argument("--force", action="store_true", help="Send even if today (JST) was already sent")
    args = parser.parse_args()

    cfg = load_config()
    if not cfg["llm_api_key"]:
        logger.error("Missing LLM_API_KEY (Gemini API key).")
        return 1
    if not args.dry_run and (not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]):
        logger.error("Missing Telegram bot token or chat ID.")
        return 1

    history = load_history()

    if args.mode == "poll-commands":
        changed = poll_and_handle_commands(cfg, history)
        if changed:
            save_history(history)
            logger.info("Saved updated history after command poll (last_update_id=%d).", history["last_update_id"])
        _write_github_output(changed)
        return 0

    # Daily mode: first drain any pending user preference/star commands so they apply today!
    changed = False
    if not args.dry_run:
        changed = poll_and_handle_commands(cfg, history) or changed

    sent = run_daily_send(cfg, history, force=args.force, dry_run=args.dry_run, mark_daily_sent=True)
    changed = changed or sent
    if changed and not args.dry_run:
        save_history(history)
        logger.info("Saved updated history: total vocab=%d", len(history["vocab"]))
    _write_github_output(changed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
