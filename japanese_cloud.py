"""24x7 Cloud Daily Japanese Workplace & Legal Learner for GitHub Actions.

Generates 20 non-repeating JLPT N2/N1 words (14 daily Japanese business + 6 legal/compliance)
and 5 memorization sentences via Google Gemini API, formats clean mobile-friendly Telegram
messages, and persists learned history in data/japanese_history.json.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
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


def load_history() -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if HISTORY_PATH.exists():
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("learned_words", [])
                data.setdefault("recent_sentences", [])
                data.setdefault("sent_dates", [])
                return data
        except Exception as exc:
            logger.warning("Failed to parse history file, reinitializing: %s", exc)

    if SEED_PATH.exists():
        try:
            seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
            if isinstance(seed, dict):
                seed.setdefault("learned_words", [])
                seed.setdefault("recent_sentences", [])
                seed.setdefault("sent_dates", [])
                logger.info("Seeded history with %d prior words.", len(seed["learned_words"]))
                return seed
        except Exception as exc:
            logger.warning("Failed to parse seed file: %s", exc)

    return {"learned_words": [], "recent_sentences": [], "sent_dates": []}


def save_history(history: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Keep learned_words complete (deduplicated) and last 120 sentences
    seen = set()
    unique_words: List[str] = []
    for w in history.get("learned_words", []):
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


def build_prompt(study_date: str, theme_hint: str, excluded_words: List[str], recent_sentences: List[str]) -> str:
    exclude_block = "、".join(excluded_words[-500:]) if excluded_words else "（暂无）"
    sent_block = "\n".join(f"- {s}" for s in recent_sentences[-15:]) if recent_sentences else "（暂无）"
    return f"""你是精通日本企业职场实务与企业法务（法律/合规/合同）的高级日语教练。
请为一名从事法律工作、在日企日常环境中工作的学习者，生成今日（{study_date}）的每日学习资料。

今日建议主题方向：{theme_hint}

严格要求：
1. **words 数组必须严格包含 20 个真实、高频、地道的 JLPT N2/N1 级日语词汇**：
   - 前 **14 个** 的 `category` 必须为 `"日常职场"`（约 70%，覆盖会议讨论、邮件沟通、向上汇报、跨部门协调、进度管理、商务谈判等真实日企高频 N2/N1 词）。
   - 后 **6 个** 的 `category` 必须为 `"法律实务"`（约 30%，覆盖合同审查、合规、隐私/数据保护、违约救济、公司法务、争议解决等实用法律/法务高频词）。
   - **绝对不能重复**以下已学过的词汇：
     {exclude_block}
   - 20 个词之间也不能重复。
   - 每个词包含字段：
     - `term`: 日语常用写法（汉字+假名）
     - `reading`: 准确无误的纯平假名读音
     - `level`: `"N2"` 或 `"N1"`
     - `category`: `"日常职场"` 或 `"法律实务"`
     - `meaning`: 简明精准的中文释义（15字以内）
     - `collocation`: 1 个地道日企/法务高频搭配短语（附简短中文意，如 `認識のすり合わせ（对齐认知）`）
     - `note`: 极简用法提示/语气差异/易混辨析（25字以内）

2. **sentences 数组必须严格包含 5 句值得晨间通勤反复背诵的精品日语例句**：
   - 其中 **3 句**为日常日企高频商务金句（邮件/会议/汇报/协商），**2 句**为实用法律/法务沟通金句（审合同/风险提示/合规建议/权利保留）。
   - 尽量自然融入今日 20 个词汇中的若干词汇，方便联想记忆。
   - 长度适中（25～55 字左右），地道自然、符合日本职场真实敬语规范，避免生硬机翻。
   - 不要与近期背诵句子雷同：
     {sent_block}
   - 每句包含字段：
     - `scene`: 使用场景标签（如 `邮件沟通 · 委婉催办`、`法务审合同 · 风险提示`）
     - `japanese`: 地道日文原句
     - `reading`: 整句准确对应的平假名读音（保留标点符号，方便跟读）
     - `chinese`: 精准流畅的中文翻译
     - `key_point`: 1 句背诵要点/核心句型或敬语亮点（35字以内）

请仅输出严格合法的 JSON 对象，结构如下：
{{
  "date": "{study_date}",
  "theme": "今日中文主题（18字以内）",
  "words": [ ... 20 items ... ],
  "sentences": [ ... 5 items ... ]
}}
"""


def call_gemini(api_key: str, prompt: str, preferred_model: str = "") -> Tuple[Dict[str, Any], str]:
    candidates: List[str] = []
    if preferred_model:
        candidates.append(preferred_model)
    for m in DEFAULT_MODEL_CANDIDATES:
        if m not in candidates:
            candidates.append(m)

    last_err = "no models tried"
    for model in candidates:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
        )
        body = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.7,
                    "responseMimeType": "application/json",
                },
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
                parsed = _extract_json(text)
                return parsed, model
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


def validate_and_clean(
    payload: Dict[str, Any],
    excluded_words: set[str],
    study_date: str,
) -> Tuple[Optional[Dict[str, Any]], str]:
    words_raw = payload.get("words") or []
    sentences_raw = payload.get("sentences") or []
    if not isinstance(words_raw, list) or not isinstance(sentences_raw, list):
        return None, "words or sentences is not a list"

    seen_today: set[str] = set()
    clean_words: List[Dict[str, str]] = []
    for w in words_raw:
        if not isinstance(w, dict):
            continue
        term = str(w.get("term", "")).strip()
        reading = str(w.get("reading", "")).strip()
        meaning = str(w.get("meaning", "")).strip()
        if not term or not reading or not meaning:
            continue
        if term in excluded_words or term in seen_today:
            continue
        seen_today.add(term)
        clean_words.append(
            {
                "term": term,
                "reading": reading,
                "level": str(w.get("level", "N1/N2")).strip().upper() or "N1/N2",
                "category": str(w.get("category", "日常职场")).strip() or "日常职场",
                "meaning": meaning,
                "collocation": str(w.get("collocation", "")).strip(),
                "note": str(w.get("note", "")).strip(),
            }
        )

    clean_sentences: List[Dict[str, str]] = []
    for s in sentences_raw:
        if not isinstance(s, dict):
            continue
        jp = str(s.get("japanese", "")).strip()
        zh = str(s.get("chinese", "")).strip()
        if not jp or not zh:
            continue
        clean_sentences.append(
            {
                "scene": str(s.get("scene", "职场表达")).strip() or "职场表达",
                "japanese": jp,
                "reading": str(s.get("reading", "")).strip(),
                "chinese": zh,
                "key_point": str(s.get("key_point", "")).strip(),
            }
        )

    if len(clean_words) < 18:
        return None, f"too few unique words ({len(clean_words)})"
    if len(clean_sentences) < 5:
        return None, f"too few sentences ({len(clean_sentences)})"

    return (
        {
            "date": study_date,
            "theme": str(payload.get("theme") or "日企职场 & 法律实务").strip(),
            "words": clean_words[:20],
            "sentences": clean_sentences[:5],
        },
        "ok",
    )


def _is_legal_category(cat: str) -> bool:
    lowered = cat.strip().lower()
    return any(k in lowered for k in ("法律", "法务", "法務", "合同", "合规", "legal", "law"))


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
    words: List[Dict[str, Any]] = payload.get("words") or []
    sentences: List[Dict[str, Any]] = payload.get("sentences") or []

    biz_words = [w for w in words if not _is_legal_category(str(w.get("category", "")))]
    law_words = [w for w in words if _is_legal_category(str(w.get("category", "")))]
    ordered_words = biz_words + law_words

    vocab_header = (
        f"🇯🇵 <b>每日日语职场学习｜词汇篇（共 {len(ordered_words)} 词）</b>\n"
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
            reading = html.escape(w["reading"])
            level = html.escape(w["level"])
            meaning = html.escape(w["meaning"])
            collocation = html.escape(w.get("collocation", ""))
            note = html.escape(w.get("note", ""))

            head = f"{idx}. <b>{term}</b>（{reading}）<code>[{level}]</code> — {meaning}"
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

    add_group(f"💼 日常日企职场（{len(biz_words)} 词）", biz_words)
    add_group(f"⚖️ 法律与法务实务（{len(law_words)} 词）", law_words)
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Cloud Daily Japanese Workplace & Legal Learner")
    parser.add_argument("--dry-run", action="store_true", help="Generate and validate without sending Telegram")
    parser.add_argument("--force", action="store_true", help="Send even if today (JST) was already sent")
    args = parser.parse_args()

    cfg = load_config()
    if not cfg["llm_api_key"]:
        logger.error("Missing LLM_API_KEY (Gemini API key).")
        return 1
    if not args.dry_run and (not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]):
        logger.error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
        return 1

    now_jst = dt.datetime.now(JST)
    study_date = now_jst.date().isoformat()
    history = load_history()

    if not args.dry_run and not args.force and study_date in history.get("sent_dates", []):
        logger.info("Already sent for JST date %s; skipping (pass --force to override).", study_date)
        return 0

    theme_idx = (now_jst.toordinal() + len(history.get("sent_dates", []))) % len(DAILY_THEMES)
    theme_hint = DAILY_THEMES[theme_idx]
    excluded_list: List[str] = history.get("learned_words", [])
    excluded_set = set(excluded_list)
    recent_sentences: List[str] = history.get("recent_sentences", [])

    cleaned: Optional[Dict[str, Any]] = None
    used_model = ""
    last_reason = ""
    for attempt in range(1, 3):
        prompt = build_prompt(study_date, theme_hint, excluded_list, recent_sentences)
        raw_payload, used_model = call_gemini(cfg["llm_api_key"], prompt, cfg["llm_model"])
        cleaned, last_reason = validate_and_clean(raw_payload, excluded_set, study_date)
        if cleaned is not None:
            break
        logger.warning("Attempt %d validation failed (%s); retrying...", attempt, last_reason)

    if cleaned is None:
        logger.error("Failed to generate valid study pack: %s", last_reason)
        return 1

    messages = build_telegram_messages(cleaned)
    logger.info(
        "Generated %d words + %d sentences via %s | theme=%s | telegram_parts=%d",
        len(cleaned["words"]),
        len(cleaned["sentences"]),
        used_model,
        cleaned["theme"],
        len(messages),
    )

    if args.dry_run:
        preview = {
            "model": used_model,
            "date": cleaned["date"],
            "theme": cleaned["theme"],
            "word_count": len(cleaned["words"]),
            "sentence_count": len(cleaned["sentences"]),
            "sample_words": [f"{w['term']}({w['reading']}) [{w['category']}]" for w in cleaned["words"][:4]]
            + [f"{w['term']}({w['reading']}) [{w['category']}]" for w in cleaned["words"][-2:]],
            "sample_sentence": cleaned["sentences"][0]["japanese"],
            "message_char_lengths": [len(m) for m in messages],
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    all_ok = True
    for idx, msg in enumerate(messages, start=1):
        ok, detail = send_telegram_html(cfg["telegram_bot_token"], cfg["telegram_chat_id"], msg)
        logger.info("Telegram part %d/%d: %s", idx, len(messages), detail)
        if not ok:
            all_ok = False

    if not all_ok:
        logger.error("Telegram delivery failed; history NOT updated.")
        return 1

    history["learned_words"].extend(w["term"] for w in cleaned["words"])
    history["recent_sentences"].extend(s["japanese"] for s in cleaned["sentences"])
    history["sent_dates"].append(study_date)
    save_history(history)
    logger.info("Saved updated history: total learned words = %d", len(history["learned_words"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
