"""Configuration loader merging .env defaults with persistent SQLite overrides."""

from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "stock_tracker.db"

load_dotenv(BASE_DIR / ".env")


def _sanitize_httpx_proxies() -> None:
    """Rewrite unsupported Windows Registry socks4:// proxy URLs to http:// so VPN works cleanly."""
    try:
        import httpx._client as _hc
        import httpx._utils as _hu

        if getattr(_hu, "_sp_proxy_patched", False):
            return
        _orig_get_env_proxies = _hu.get_environment_proxies

        def _safe_get_env_proxies() -> Dict[str, Any]:
            raw = _orig_get_env_proxies()
            cleaned: Dict[str, Any] = {}
            for k, v in raw.items():
                if isinstance(v, str):
                    low = v.lower()
                    if low.startswith(("socks4://", "socks4a://", "socks://")):
                        # Local Windows VPN proxies (e.g. 127.0.0.1:1080) generally accept HTTP CONNECT on the same port
                        host_port = v.split("://", 1)[1]
                        if k.startswith("all") or k.startswith("http"):
                            cleaned[k] = f"http://{host_port}"
                        continue
                cleaned[k] = v
            return cleaned

        _hu.get_environment_proxies = _safe_get_env_proxies
        _hc.get_environment_proxies = _safe_get_env_proxies
        _hu._sp_proxy_patched = True
    except Exception:
        pass


_sanitize_httpx_proxies()


def _env_bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)))
    except ValueError:
        return default


@dataclass
class AppSettings:
    host: str = "127.0.0.1"
    port: int = 8765

    price_refresh_seconds: int = 120
    live_refresh_seconds: int = 3
    news_refresh_seconds: int = 180

    default_alert_threshold_pct: float = 4.0
    alert_step_pct: float = 4.0
    alert_cooldown_minutes: int = 30
    market_hours_only: bool = False
    include_extended_hours: bool = True

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    wecom_webhook_url: str = ""
    pushplus_token: str = ""

    news_min_score: int = 70
    news_immediate_score: int = 82
    news_prefilter_score: int = 30
    news_max_age_hours: int = 12
    news_digest_interval_minutes: int = 120

    llm_provider: str = "none"  # none | gemini | openai
    llm_api_key: str = ""
    llm_model: str = "gemini-3.1-flash-lite"
    llm_base_url: str = "https://api.openai.com/v1"

    opportunity_report_enabled: bool = True
    opportunity_report_hour_jst: int = 20

    github_sync_repo: str = "zyjtotherocket/stockpulse-tracker"
    github_sync_token: str = ""

    @classmethod
    def from_env(cls) -> "AppSettings":
        return cls(
            host=os.getenv("HOST", "127.0.0.1"),
            port=_env_int("PORT", 8765),
            price_refresh_seconds=max(15, min(120, _env_int("PRICE_REFRESH_SECONDS", 120))),
            live_refresh_seconds=max(2, min(15, _env_int("LIVE_REFRESH_SECONDS", 3))),
            news_refresh_seconds=max(60, _env_int("NEWS_REFRESH_SECONDS", 180)),
            default_alert_threshold_pct=max(0.5, _env_float("DEFAULT_ALERT_THRESHOLD_PCT", 4.0)),
            alert_step_pct=max(0.5, _env_float("ALERT_STEP_PCT", 4.0)),
            alert_cooldown_minutes=max(1, _env_int("ALERT_COOLDOWN_MINUTES", 30)),
            market_hours_only=_env_bool("MARKET_HOURS_ONLY", False),
            include_extended_hours=_env_bool("INCLUDE_EXTENDED_HOURS", True),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            wecom_webhook_url=os.getenv("WECOM_WEBHOOK_URL", "").strip(),
            pushplus_token=os.getenv("PUSHPLUS_TOKEN", "").strip(),
            news_min_score=max(30, min(95, _env_int("NEWS_MIN_SCORE", 70))),
            news_immediate_score=max(60, min(98, _env_int("NEWS_IMMEDIATE_SCORE", 82))),
            news_prefilter_score=max(20, min(85, _env_int("NEWS_PREFILTER_SCORE", 30))),
            news_max_age_hours=max(1, min(72, _env_int("NEWS_MAX_AGE_HOURS", 12))),
            news_digest_interval_minutes=max(15, min(1440, _env_int("NEWS_DIGEST_INTERVAL_MINUTES", 120))),
            llm_provider=os.getenv("LLM_PROVIDER", "none").strip().lower() or "none",
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=os.getenv("LLM_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite",
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            opportunity_report_enabled=_env_bool("OPPORTUNITY_REPORT_ENABLED", True),
            opportunity_report_hour_jst=max(0, min(23, _env_int("OPPORTUNITY_REPORT_HOUR_JST", 20))),
            github_sync_repo=os.getenv("GITHUB_SYNC_REPO", "zyjtotherocket/stockpulse-tracker").strip(),
            github_sync_token=os.getenv("GITHUB_SYNC_TOKEN", "").strip(),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def apply_overrides(self, overrides: Dict[str, str]) -> "AppSettings":
        data = self.to_dict()
        bool_fields = {"market_hours_only", "include_extended_hours", "opportunity_report_enabled"}
        int_fields = {
            "port",
            "price_refresh_seconds",
            "live_refresh_seconds",
            "news_refresh_seconds",
            "alert_cooldown_minutes",
            "news_min_score",
            "news_immediate_score",
            "news_prefilter_score",
            "news_max_age_hours",
            "news_digest_interval_minutes",
            "opportunity_report_hour_jst",
        }
        float_fields = {"default_alert_threshold_pct", "alert_step_pct"}

        for k, raw in overrides.items():
            if k not in data:
                continue
            if k in bool_fields:
                data[k] = str(raw).strip().lower() in {"1", "true", "yes", "on"}
            elif k in int_fields:
                try:
                    data[k] = int(float(raw))
                except (ValueError, TypeError):
                    pass
            elif k in float_fields:
                try:
                    data[k] = float(raw)
                except (ValueError, TypeError):
                    pass
            else:
                data[k] = str(raw).strip()

        # Enforce guardrails (refresh <= 120s per user requirement)
        data["price_refresh_seconds"] = max(15, min(120, int(data["price_refresh_seconds"])))
        data["live_refresh_seconds"] = max(2, min(15, int(data["live_refresh_seconds"])))
        data["news_refresh_seconds"] = max(60, int(data["news_refresh_seconds"]))
        data["default_alert_threshold_pct"] = max(0.5, float(data["default_alert_threshold_pct"]))
        data["alert_step_pct"] = max(0.5, float(data["alert_step_pct"]))
        data["news_min_score"] = max(30, min(95, int(data["news_min_score"])))
        data["news_immediate_score"] = max(data["news_min_score"], min(98, int(data["news_immediate_score"])))
        data["news_prefilter_score"] = max(20, min(85, int(data["news_prefilter_score"])))
        data["news_digest_interval_minutes"] = max(15, min(1440, int(data["news_digest_interval_minutes"])))
        data["opportunity_report_hour_jst"] = max(0, min(23, int(data["opportunity_report_hour_jst"])))
        data["llm_base_url"] = str(data["llm_base_url"]).rstrip("/")
        return AppSettings(**data)
