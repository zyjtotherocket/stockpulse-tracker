"""Automatic real-time sync from local Web Dashboard (SQLite) to GitHub Actions Cloud Secrets."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Any, Dict

import httpx

from app.config import BASE_DIR, DB_PATH
from app.database import Database, utc_now_iso

logger = logging.getLogger("stock_tracker.cloud_sync")

EXPORTED_SETTING_KEYS = (
    "default_alert_threshold_pct",
    "alert_step_pct",
    "include_extended_hours",
    "market_hours_only",
    "news_immediate_score",
    "news_min_score",
    "news_prefilter_score",
    "news_digest_interval_minutes",
    "news_max_age_hours",
    "llm_provider",
    "llm_model",
    "opportunity_report_enabled",
    "opportunity_report_hour_jst",
)


def build_portfolio_payload(db: Database) -> Dict[str, Any]:
    """Build a clean, zero-secret portfolio.json dictionary from current SQLite state."""
    settings = db.get_settings().to_dict()
    exported_settings = {k: settings[k] for k in EXPORTED_SETTING_KEYS if k in settings}

    watchlist = []
    for w in db.list_watchlist(enabled_only=False):
        sh = w.get("shares")
        ac = w.get("avg_cost")
        # Normalize 0 / negative shares to None so cleared positions never linger as active holdings
        if sh is not None and float(sh) <= 0:
            sh = None
            ac = None
        watchlist.append(
            {
                "symbol": w["symbol"],
                "market": w["market"],
                "name": w.get("name") or "",
                "keywords": w.get("keywords") or "",
                "threshold_pct": w.get("threshold_pct"),
                "shares": sh,
                "avg_cost": ac,
                "enabled": bool(w.get("enabled", 1)),
            }
        )

    acct = db.get_portfolio_account()
    portfolio_account = {
        "cash_usd": float(acct.get("cash_usd") or 0.0),
        "cash_jpy": float(acct.get("cash_jpy") or 0.0),
        "realized_pnl_usd": float(acct.get("realized_pnl_usd") or 0.0),
        "realized_pnl_jpy": float(acct.get("realized_pnl_jpy") or 0.0),
        "net_deposit_usd": acct.get("net_deposit_usd"),
        "net_deposit_jpy": acct.get("net_deposit_jpy"),
    }

    return {
        "settings": exported_settings,
        "account": portfolio_account,
        "watchlist": watchlist,
    }


def write_local_portfolio_file(db: Database) -> Dict[str, Any]:
    """Export current SQLite portfolio & non-secret settings to local portfolio.json (production DB only)."""
    payload = build_portfolio_payload(db)
    try:
        if db.db_path.resolve() == DB_PATH.resolve():
            out_path = BASE_DIR / "portfolio.json"
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.debug("Skipped writing local portfolio.json: %s", exc)
    return payload


def _encrypt_github_secret(public_key_b64: str, secret_value: str) -> str:
    from nacl import encoding, public

    pk = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(pk)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def _create_async_client(headers: Dict[str, str]) -> httpx.AsyncClient:
    """Create AsyncClient resilient to unsupported system proxy schemes (e.g. socks4://)."""
    try:
        return httpx.AsyncClient(headers=headers, timeout=15.0)
    except ValueError:
        return httpx.AsyncClient(headers=headers, timeout=15.0, trust_env=False)


def get_cloud_sync_status(db: Database) -> Dict[str, Any]:
    settings = db.get_settings()
    configured = bool(settings.github_sync_repo.strip() and settings.github_sync_token.strip())
    return {
        "configured": configured,
        "repo": settings.github_sync_repo.strip() or "zyjtotherocket/stockpulse-tracker",
        "status": db.get_meta("cloud_sync_status", "unconfigured" if not configured else "pending"),
        "last_sync_at": db.get_meta("cloud_sync_at", ""),
        "detail": db.get_meta("cloud_sync_detail", ""),
    }


async def sync_to_github_cloud(
    db: Database,
    sync_secrets: bool = False,
) -> Dict[str, Any]:
    """
    Immediately export local SQLite portfolio to portfolio.json and push encrypted
    PORTFOLIO_JSON (plus optional credentials on settings save) to GitHub Actions Secrets.
    Never raises — always returns a structured status dict so local UI writes stay smooth.
    """
    payload = write_local_portfolio_file(db)
    settings = db.get_settings()
    repo = settings.github_sync_repo.strip()
    token = settings.github_sync_token.strip()

    if not repo or not token:
        detail = "本地已保存；未配置 GitHub 同步 Token，云端推送器尚未同步"
        db.set_meta("cloud_sync_status", "unconfigured")
        db.set_meta("cloud_sync_detail", detail)
        return {"ok": False, "configured": False, "detail": detail}

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    secrets_to_upload: Dict[str, str] = {
        "PORTFOLIO_JSON": json.dumps(payload, ensure_ascii=False, indent=2),
    }
    if sync_secrets:
        if settings.telegram_bot_token:
            secrets_to_upload["TELEGRAM_BOT_TOKEN"] = settings.telegram_bot_token
        if settings.telegram_chat_id:
            secrets_to_upload["TELEGRAM_CHAT_ID"] = settings.telegram_chat_id
        if settings.llm_api_key:
            secrets_to_upload["LLM_API_KEY"] = settings.llm_api_key

    try:
        async with _create_async_client(headers) as client:
            pk_resp = await client.get(
                f"https://api.github.com/repos/{repo}/actions/secrets/public-key"
            )
            if pk_resp.status_code == 401:
                detail = "GitHub 同步 Token 已过期或无效（401），请在「系统设置」更新 Token"
                db.set_meta("cloud_sync_status", "error")
                db.set_meta("cloud_sync_detail", detail)
                return {"ok": False, "configured": True, "detail": detail}
            if pk_resp.status_code == 403:
                detail = "GitHub Token 缺少 Actions Secrets 写权限（403），需开启 Secrets: Read and write"
                db.set_meta("cloud_sync_status", "error")
                db.set_meta("cloud_sync_detail", detail)
                return {"ok": False, "configured": True, "detail": detail}
            if pk_resp.status_code != 200:
                detail = f"获取 GitHub 仓库公钥失败 (HTTP {pk_resp.status_code})"
                db.set_meta("cloud_sync_status", "error")
                db.set_meta("cloud_sync_detail", detail)
                return {"ok": False, "configured": True, "detail": detail}

            pk_data = pk_resp.json()
            key_id = pk_data["key_id"]
            pub_key = pk_data["key"]

            for sec_name, sec_val in secrets_to_upload.items():
                enc = _encrypt_github_secret(pub_key, sec_val)
                put_resp = await client.put(
                    f"https://api.github.com/repos/{repo}/actions/secrets/{sec_name}",
                    json={"encrypted_value": enc, "key_id": key_id},
                )
                if put_resp.status_code not in (201, 204):
                    detail = f"更新云端 {sec_name} 失败 (HTTP {put_resp.status_code})"
                    db.set_meta("cloud_sync_status", "error")
                    db.set_meta("cloud_sync_detail", detail)
                    return {"ok": False, "configured": True, "detail": detail}

        now_iso = utc_now_iso()
        active_cnt = sum(1 for w in payload["watchlist"] if w.get("shares"))
        payload_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        detail = f"已同步 {len(payload['watchlist'])} 只监控股（{active_cnt} 只持仓）至云端推送器"
        db.set_meta("cloud_sync_at", now_iso)
        db.set_meta("cloud_sync_status", "ok")
        db.set_meta("cloud_sync_detail", detail)
        db.set_meta("cloud_sync_hash", payload_hash)
        logger.info("Synced portfolio to GitHub Actions Secrets (%s): %s", repo, detail)
        return {"ok": True, "configured": True, "synced_at": now_iso, "detail": detail}
    except Exception as exc:
        detail = f"云端同步异常: {exc}"
        logger.warning("Cloud sync failed: %s", exc)
        db.set_meta("cloud_sync_status", "error")
        db.set_meta("cloud_sync_detail", detail)
        return {"ok": False, "configured": True, "detail": detail}
