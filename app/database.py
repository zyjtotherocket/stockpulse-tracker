"""SQLite persistence layer for watchlist, quotes, alerts, news items, and settings."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import AppSettings, DB_PATH
from app.market_hours import infer_market, normalize_symbol


DEFAULT_WATCHLIST = [
    {"symbol": "NVDA", "market": "US", "name": "NVIDIA", "keywords": "Nvidia,英伟达,Blackwell,Rubin", "threshold_pct": None},
    {"symbol": "AAPL", "market": "US", "name": "Apple", "keywords": "Apple,苹果,iPhone", "threshold_pct": None},
    {"symbol": "TSLA", "market": "US", "name": "Tesla", "keywords": "Tesla,特斯拉,Elon Musk", "threshold_pct": None},
    {"symbol": "7203.T", "market": "JP", "name": "Toyota Motor", "keywords": "Toyota,トヨタ,トヨタ自動車,丰田", "threshold_pct": None},
    {"symbol": "9984.T", "market": "JP", "name": "SoftBank Group", "keywords": "SoftBank,ソフトバンクグループ,软银", "threshold_pct": None},
    {"symbol": "8035.T", "market": "JP", "name": "Tokyo Electron", "keywords": "Tokyo Electron,東京エレクトロン", "threshold_pct": None},
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS watchlist (
                    symbol TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    keywords TEXT NOT NULL DEFAULT '',
                    threshold_pct REAL,
                    shares REAL,
                    avg_cost REAL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS quotes (
                    symbol TEXT PRIMARY KEY,
                    price REAL,
                    previous_close REAL,
                    change REAL,
                    change_pct REAL,
                    currency TEXT DEFAULT 'USD',
                    day_high REAL,
                    day_low REAL,
                    volume INTEGER,
                    market_state TEXT DEFAULT 'UNKNOWN',
                    source TEXT DEFAULT 'yahoo',
                    updated_at TEXT,
                    raw_json TEXT,
                    sparkline_json TEXT,
                    sparkline_updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS alert_state (
                    symbol TEXT PRIMARY KEY,
                    trading_date TEXT NOT NULL,
                    last_level INTEGER NOT NULL DEFAULT 0,
                    last_pct REAL NOT NULL DEFAULT 0.0,
                    last_alert_at TEXT
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alert_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    change_pct REAL,
                    score INTEGER,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    delivery_detail TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS news_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT UNIQUE NOT NULL,
                    symbol TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    source TEXT NOT NULL,
                    published_at TEXT,
                    fetched_at TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '新闻',
                    rule_score INTEGER NOT NULL DEFAULT 0,
                    final_score INTEGER NOT NULL DEFAULT 0,
                    reliability TEXT NOT NULL DEFAULT '中',
                    sentiment TEXT NOT NULL DEFAULT '中性',
                    ai_summary TEXT DEFAULT '',
                    filter_reason TEXT DEFAULT '',
                    price_impact TEXT NOT NULL DEFAULT '低',
                    timeliness_type TEXT NOT NULL DEFAULT '常规资讯',
                    push_mode TEXT NOT NULL DEFAULT 'none',
                    pushed INTEGER NOT NULL DEFAULT 0,
                    used_llm INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_news_fetched ON news_items(fetched_at DESC);
                CREATE INDEX IF NOT EXISTS idx_news_symbol ON news_items(symbol);
                CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at DESC);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS opportunity_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_date_jst TEXT NOT NULL,
                    title TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    delivery_detail TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_opp_created ON opportunity_reports(created_at DESC);

                CREATE TABLE IF NOT EXISTS portfolio_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cash_usd REAL NOT NULL DEFAULT 0.0,
                    cash_jpy REAL NOT NULL DEFAULT 0.0,
                    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                    realized_pnl_jpy REAL NOT NULL DEFAULT 0.0,
                    net_deposit_usd REAL,
                    net_deposit_jpy REAL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx_type TEXT NOT NULL,
                    symbol TEXT,
                    market TEXT,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    shares REAL,
                    price REAL,
                    fee REAL NOT NULL DEFAULT 0.0,
                    cash_delta REAL NOT NULL DEFAULT 0.0,
                    realized_pnl REAL,
                    note TEXT NOT NULL DEFAULT '',
                    tx_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(tx_date DESC, id DESC);

                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    snapshot_date TEXT PRIMARY KEY,
                    total_assets_usd REAL NOT NULL,
                    stock_value_usd REAL NOT NULL,
                    cash_value_usd REAL NOT NULL,
                    total_pnl_usd REAL NOT NULL,
                    total_pnl_pct REAL NOT NULL,
                    usdjpy_rate REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Ensure singleton portfolio_account row exists
            conn.execute(
                """
                INSERT OR IGNORE INTO portfolio_account (
                    id, cash_usd, cash_jpy, realized_pnl_usd, realized_pnl_jpy, updated_at
                ) VALUES (1, 0.0, 0.0, 0.0, 0.0, ?)
                """,
                (utc_now_iso(),),
            )
            # Safe schema migration for existing DBs
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(watchlist)").fetchall()}
            if "shares" not in cols:
                conn.execute("ALTER TABLE watchlist ADD COLUMN shares REAL")
            if "avg_cost" not in cols:
                conn.execute("ALTER TABLE watchlist ADD COLUMN avg_cost REAL")

            news_cols = {r["name"] for r in conn.execute("PRAGMA table_info(news_items)").fetchall()}
            if "price_impact" not in news_cols:
                conn.execute("ALTER TABLE news_items ADD COLUMN price_impact TEXT NOT NULL DEFAULT '低'")
            if "push_mode" not in news_cols:
                conn.execute("ALTER TABLE news_items ADD COLUMN push_mode TEXT NOT NULL DEFAULT 'none'")
            if "timeliness_type" not in news_cols:
                conn.execute("ALTER TABLE news_items ADD COLUMN timeliness_type TEXT NOT NULL DEFAULT '常规资讯'")

            quote_cols = {r["name"] for r in conn.execute("PRAGMA table_info(quotes)").fetchall()}
            if "sparkline_json" not in quote_cols:
                conn.execute("ALTER TABLE quotes ADD COLUMN sparkline_json TEXT")
            if "sparkline_updated_at" not in quote_cols:
                conn.execute("ALTER TABLE quotes ADD COLUMN sparkline_updated_at TEXT")

            # Seed default watchlist on first run only
            seeded = conn.execute("SELECT value FROM meta WHERE key='seeded'").fetchone()
            if not seeded:
                now = utc_now_iso()
                for item in DEFAULT_WATCHLIST:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO watchlist (symbol, market, name, keywords, threshold_pct, enabled, created_at)
                        VALUES (?, ?, ?, ?, ?, 1, ?)
                        """,
                        (item["symbol"], item["market"], item["name"], item["keywords"], item["threshold_pct"], now),
                    )
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded', '1')")
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('first_boot_at', ?)", (now,))

    # ---------------- Settings ----------------
    def get_settings(self) -> AppSettings:
        base = AppSettings.from_env()
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            overrides = {r["key"]: r["value"] for r in rows}
        return base.apply_overrides(overrides)

    def update_settings(self, updates: Dict[str, Any]) -> AppSettings:
        allowed = set(AppSettings().to_dict().keys())
        with self._lock, self._connect() as conn:
            for k, v in updates.items():
                if k in allowed and v is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (k, str(v)),
                    )
        return self.get_settings()

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # ---------------- Watchlist ----------------
    def list_watchlist(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        query = """
            SELECT w.*, q.price, q.previous_close, q.change, q.change_pct,
                   q.currency, q.day_high, q.day_low, q.volume, q.market_state,
                   q.source AS quote_source, q.updated_at AS quote_updated_at,
                   q.sparkline_json, q.sparkline_updated_at
            FROM watchlist w
            LEFT JOIN quotes q ON w.symbol = q.symbol
        """
        if enabled_only:
            query += " WHERE w.enabled = 1"
        query += " ORDER BY w.market ASC, w.symbol ASC"

        with self._lock, self._connect() as conn:
            rows = conn.execute(query).fetchall()
            return [dict(r) for r in rows]

    def add_stock(
        self,
        symbol: str,
        market: Optional[str] = None,
        name: str = "",
        keywords: str = "",
        threshold_pct: Optional[float] = None,
        shares: Optional[float] = None,
        avg_cost: Optional[float] = None,
    ) -> Dict[str, Any]:
        mkt = (market or infer_market(symbol)).upper()
        norm_sym = normalize_symbol(symbol, mkt)
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO watchlist (symbol, market, name, keywords, threshold_pct, shares, avg_cost, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    market=excluded.market,
                    name=CASE WHEN excluded.name != '' THEN excluded.name ELSE watchlist.name END,
                    keywords=CASE WHEN excluded.keywords != '' THEN excluded.keywords ELSE watchlist.keywords END,
                    threshold_pct=excluded.threshold_pct,
                    shares=CASE WHEN excluded.shares IS NOT NULL THEN excluded.shares ELSE watchlist.shares END,
                    avg_cost=CASE WHEN excluded.avg_cost IS NOT NULL THEN excluded.avg_cost ELSE watchlist.avg_cost END,
                    enabled=1
                """,
                (norm_sym, mkt, name.strip(), keywords.strip(), threshold_pct, shares, avg_cost, now),
            )
            row = conn.execute("SELECT * FROM watchlist WHERE symbol=?", (norm_sym,)).fetchone()
            return dict(row)

    def update_stock(self, symbol: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        norm = symbol.strip().upper()
        fields = []
        values: List[Any] = []
        for col in ("name", "keywords", "threshold_pct", "shares", "avg_cost", "enabled", "market"):
            if col in updates:
                fields.append(f"{col}=?")
                values.append(updates[col])
        if not fields:
            return None
        values.append(norm)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE watchlist SET {', '.join(fields)} WHERE symbol=?", values)
            row = conn.execute("SELECT * FROM watchlist WHERE symbol=?", (norm,)).fetchone()
            return dict(row) if row else None

    def remove_stock(self, symbol: str) -> bool:
        norm = symbol.strip().upper()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM watchlist WHERE symbol=?", (norm,))
            conn.execute("DELETE FROM quotes WHERE symbol=?", (norm,))
            conn.execute("DELETE FROM alert_state WHERE symbol=?", (norm,))
            return cur.rowcount > 0

    # ---------------- Quotes ----------------
    def upsert_quote(self, quote: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quotes (
                    symbol, price, previous_close, change, change_pct, currency,
                    day_high, day_low, volume, market_state, source, updated_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    price=excluded.price,
                    previous_close=excluded.previous_close,
                    change=excluded.change,
                    change_pct=excluded.change_pct,
                    currency=excluded.currency,
                    day_high=excluded.day_high,
                    day_low=excluded.day_low,
                    volume=excluded.volume,
                    market_state=excluded.market_state,
                    source=excluded.source,
                    updated_at=excluded.updated_at,
                    raw_json=excluded.raw_json
                """,
                (
                    quote["symbol"],
                    quote.get("price"),
                    quote.get("previous_close"),
                    quote.get("change"),
                    quote.get("change_pct"),
                    quote.get("currency", "USD"),
                    quote.get("day_high"),
                    quote.get("day_low"),
                    quote.get("volume"),
                    quote.get("market_state", "UNKNOWN"),
                    quote.get("source", "yahoo"),
                    quote.get("updated_at") or utc_now_iso(),
                    json.dumps(quote.get("raw", {}), ensure_ascii=False),
                ),
            )
            # Populate stock name automatically if blank
            short_name = (quote.get("name") or "").strip()
            if short_name:
                conn.execute(
                    "UPDATE watchlist SET name=? WHERE symbol=? AND (name='' OR name IS NULL)",
                    (short_name, quote["symbol"]),
                )

    def upsert_sparkline(self, symbol: str, points: List[float]) -> None:
        if not points:
            return
        now = utc_now_iso()
        payload = json.dumps(points)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quotes (symbol, sparkline_json, sparkline_updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    sparkline_json=excluded.sparkline_json,
                    sparkline_updated_at=excluded.sparkline_updated_at
                """,
                (symbol.upper(), payload, now),
            )

    # ---------------- Alert State & History ----------------
    def get_alert_state(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM alert_state WHERE symbol=?", (symbol,)).fetchone()
            return dict(row) if row else None

    def upsert_alert_state(
        self,
        symbol: str,
        trading_date: str,
        last_level: int,
        last_pct: float,
        last_alert_at: str,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO alert_state (symbol, trading_date, last_level, last_pct, last_alert_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (symbol, trading_date, last_level, last_pct, last_alert_at),
            )

    def record_alert(
        self,
        alert_type: str,
        symbol: str,
        title: str,
        message: str,
        change_pct: Optional[float] = None,
        score: Optional[int] = None,
        delivered: bool = False,
        delivery_detail: str = "",
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO alerts (
                    alert_type, symbol, title, message, change_pct, score,
                    delivered, delivery_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert_type,
                    symbol,
                    title,
                    message,
                    change_pct,
                    score,
                    1 if delivered else 0,
                    delivery_detail,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def list_alerts(self, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- News Items ----------------
    def news_exists(self, fingerprint: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM news_items WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
            return row is not None

    def get_recent_news_titles(self, symbol: str, limit: int = 40) -> List[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT title FROM news_items WHERE symbol=? ORDER BY id DESC LIMIT ?",
                (symbol, limit),
            ).fetchall()
            return [r["title"] for r in rows]

    def insert_news_item(self, item: Dict[str, Any]) -> Optional[int]:
        with self._lock, self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO news_items (
                        fingerprint, symbol, title, url, source, published_at, fetched_at,
                        category, rule_score, final_score, reliability, sentiment,
                        ai_summary, filter_reason, price_impact, timeliness_type, push_mode, pushed, used_llm
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["fingerprint"],
                        item["symbol"],
                        item["title"],
                        item["url"],
                        item["source"],
                        item.get("published_at"),
                        item.get("fetched_at") or utc_now_iso(),
                        item.get("category", "资讯"),
                        int(item.get("rule_score", 0)),
                        int(item.get("final_score", 0)),
                        item.get("reliability", "中"),
                        item.get("sentiment", "中性"),
                        item.get("ai_summary", ""),
                        item.get("filter_reason", ""),
                        item.get("price_impact", "低"),
                        item.get("timeliness_type", "常规资讯"),
                        item.get("push_mode", "none"),
                        1 if item.get("pushed") else 0,
                        1 if item.get("used_llm") else 0,
                    ),
                )
                return int(cur.lastrowid)
            except sqlite3.IntegrityError:
                return None

    def list_pending_digest_news(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM news_items
                WHERE push_mode = 'digest_pending'
                ORDER BY final_score DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_digest_sent(self, item_ids: List[int]) -> None:
        if not item_ids:
            return
        placeholders = ",".join("?" for _ in item_ids)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE news_items SET push_mode='digest_sent', pushed=1 WHERE id IN ({placeholders})",
                item_ids,
            )

    def list_news(
        self,
        limit: int = 80,
        pushed_only: bool = False,
        symbol: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if pushed_only:
            clauses.append("pushed = 1")
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM news_items {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- Daily Opportunity Reports ----------------
    def insert_opportunity_report(
        self,
        report: Dict[str, Any],
        delivered: bool = False,
        delivery_detail: str = "",
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO opportunity_reports (
                    report_date_jst, title, report_json, delivered, delivery_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(report.get("report_date_jst") or ""),
                    str(report.get("title") or "每日潜在机会研报"),
                    json.dumps(report, ensure_ascii=False),
                    1 if delivered else 0,
                    delivery_detail,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def list_opportunity_reports(self, limit: int = 14) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM opportunity_reports ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["report"] = json.loads(d.pop("report_json"))
                except Exception:
                    d["report"] = {}
                out.append(d)
            return out

    # ---------------- Brokerage Cash Account, Trade Ledger & Equity Curve ----------------
    def get_portfolio_account(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone()
            if not row:
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO portfolio_account (
                        id, cash_usd, cash_jpy, realized_pnl_usd, realized_pnl_jpy, updated_at
                    ) VALUES (1, 0.0, 0.0, 0.0, 0.0, ?)
                    """,
                    (now,),
                )
                row = conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone()
            return dict(row)

    def update_portfolio_account(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "cash_usd",
            "cash_jpy",
            "realized_pnl_usd",
            "realized_pnl_jpy",
            "net_deposit_usd",
            "net_deposit_jpy",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_portfolio_account()
        filtered["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k}=?" for k in filtered.keys())
        vals = list(filtered.values())
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE portfolio_account SET {cols} WHERE id=1", vals)
            row = conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone()
            return dict(row)

    def record_trade(
        self,
        tx_type: str,
        symbol: str,
        shares: float,
        price: float,
        fee: float = 0.0,
        market: Optional[str] = None,
        name: str = "",
        adjust_cash: bool = True,
        note: str = "",
        tx_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically execute a paper-trading BUY or SELL, updating position, cash, realized P&L & ledger."""
        side = tx_type.strip().upper()
        if side not in {"BUY", "SELL"}:
            raise ValueError("tx_type 必须为 BUY 或 SELL")
        if shares <= 0 or price < 0 or fee < 0:
            raise ValueError("股数必须大于 0，成交价和手续费不能为负数")

        mkt = (market or infer_market(symbol)).upper()
        norm_sym = normalize_symbol(symbol, mkt)
        currency = "JPY" if mkt == "JP" else "USD"
        now = utc_now_iso()
        t_date = (tx_date or now[:10]).strip()

        with self._lock, self._connect() as conn:
            acct = dict(conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone())
            row = conn.execute("SELECT * FROM watchlist WHERE symbol=?", (norm_sym,)).fetchone()
            old_shares = float(row["shares"]) if (row and row["shares"] is not None) else 0.0
            old_cost = float(row["avg_cost"]) if (row and row["avg_cost"] is not None) else 0.0

            realized_pnl: Optional[float] = None
            cash_delta = 0.0

            if side == "BUY":
                gross_cost = shares * price + fee
                new_shares = round(old_shares + shares, 6)
                total_cost_basis = (old_shares * old_cost) + gross_cost
                new_avg_cost = round(total_cost_basis / new_shares, 4) if new_shares > 0 else price
                cash_delta = -round(gross_cost, 4) if adjust_cash else 0.0

                if row:
                    conn.execute(
                        "UPDATE watchlist SET shares=?, avg_cost=?, enabled=1 WHERE symbol=?",
                        (new_shares, new_avg_cost, norm_sym),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO watchlist (symbol, market, name, keywords, threshold_pct, shares, avg_cost, enabled, created_at)
                        VALUES (?, ?, ?, '', NULL, ?, ?, 1, ?)
                        """,
                        (norm_sym, mkt, name.strip(), new_shares, new_avg_cost, now),
                    )
            else:  # SELL
                if old_shares > 0 and shares > old_shares + 1e-6:
                    raise ValueError(f"卖出股数 ({shares:g}) 不能超过当前持仓 ({old_shares:g} 股)")
                proceeds = shares * price - fee
                cash_delta = round(proceeds, 4) if adjust_cash else 0.0
                if old_shares > 0 and old_cost > 0:
                    realized_pnl = round((price - old_cost) * shares - fee, 4)
                else:
                    realized_pnl = 0.0

                rem_shares = round(old_shares - shares, 6)
                if row:
                    if rem_shares <= 1e-6:
                        conn.execute(
                            "UPDATE watchlist SET shares=NULL, avg_cost=NULL WHERE symbol=?",
                            (norm_sym,),
                        )
                    else:
                        conn.execute(
                            "UPDATE watchlist SET shares=? WHERE symbol=?",
                            (rem_shares, norm_sym),
                        )

            # Update multi-currency cash & realized P&L atomically
            cash_col = "cash_jpy" if currency == "JPY" else "cash_usd"
            rpnl_col = "realized_pnl_jpy" if currency == "JPY" else "realized_pnl_usd"
            new_cash = round(float(acct[cash_col]) + cash_delta, 4)
            new_rpnl = round(float(acct[rpnl_col]) + (realized_pnl or 0.0), 4)
            conn.execute(
                f"UPDATE portfolio_account SET {cash_col}=?, {rpnl_col}=?, updated_at=? WHERE id=1",
                (new_cash, new_rpnl, now),
            )

            cur = conn.execute(
                """
                INSERT INTO transactions (
                    tx_type, symbol, market, currency, shares, price, fee,
                    cash_delta, realized_pnl, note, tx_date, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    side,
                    norm_sym,
                    mkt,
                    currency,
                    shares,
                    price,
                    fee,
                    cash_delta,
                    realized_pnl,
                    note.strip(),
                    t_date,
                    now,
                ),
            )
            tx = dict(conn.execute("SELECT * FROM transactions WHERE id=?", (cur.lastrowid,)).fetchone())
            updated_acct = dict(conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone())
            updated_stock = conn.execute("SELECT * FROM watchlist WHERE symbol=?", (norm_sym,)).fetchone()
            return {
                "transaction": tx,
                "account": updated_acct,
                "stock": dict(updated_stock) if updated_stock else None,
            }

    def record_cashflow(
        self,
        tx_type: str,
        currency: str,
        amount: float,
        symbol: Optional[str] = None,
        note: str = "",
        tx_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record DEPOSIT, WITHDRAW, or DIVIDEND and update cash & net deposit / realized P&L."""
        kind = tx_type.strip().upper()
        if kind not in {"DEPOSIT", "WITHDRAW", "DIVIDEND"}:
            raise ValueError("tx_type 必须为 DEPOSIT / WITHDRAW / DIVIDEND")
        cur_code = currency.strip().upper()
        if cur_code not in {"USD", "JPY"}:
            raise ValueError("币种必须为 USD 或 JPY")
        if amount <= 0:
            raise ValueError("金额必须大于 0")

        now = utc_now_iso()
        t_date = (tx_date or now[:10]).strip()
        cash_delta = round(-amount if kind == "WITHDRAW" else amount, 4)
        realized_pnl = round(amount, 4) if kind == "DIVIDEND" else None
        norm_sym = normalize_symbol(symbol, "JP" if cur_code == "JPY" else "US") if symbol and symbol.strip() else None

        with self._lock, self._connect() as conn:
            acct = dict(conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone())
            cash_col = "cash_jpy" if cur_code == "JPY" else "cash_usd"
            dep_col = "net_deposit_jpy" if cur_code == "JPY" else "net_deposit_usd"
            rpnl_col = "realized_pnl_jpy" if cur_code == "JPY" else "realized_pnl_usd"

            new_cash = round(float(acct[cash_col]) + cash_delta, 4)
            new_rpnl = round(float(acct[rpnl_col]) + (realized_pnl or 0.0), 4)
            new_dep = acct[dep_col]
            if kind in {"DEPOSIT", "WITHDRAW"} and new_dep is not None:
                new_dep = round(float(new_dep) + cash_delta, 4)

            conn.execute(
                f"UPDATE portfolio_account SET {cash_col}=?, {rpnl_col}=?, {dep_col}=?, updated_at=? WHERE id=1",
                (new_cash, new_rpnl, new_dep, now),
            )
            cur = conn.execute(
                """
                INSERT INTO transactions (
                    tx_type, symbol, market, currency, shares, price, fee,
                    cash_delta, realized_pnl, note, tx_date, created_at
                ) VALUES (?, ?, ?, ?, NULL, NULL, 0.0, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    norm_sym,
                    ("JP" if cur_code == "JPY" else "US") if norm_sym else None,
                    cur_code,
                    cash_delta,
                    realized_pnl,
                    note.strip(),
                    t_date,
                    now,
                ),
            )
            tx = dict(conn.execute("SELECT * FROM transactions WHERE id=?", (cur.lastrowid,)).fetchone())
            updated_acct = dict(conn.execute("SELECT * FROM portfolio_account WHERE id=1").fetchone())
            return {"transaction": tx, "account": updated_acct}

    def list_transactions(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_transaction(self, tx_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
            return cur.rowcount > 0

    def upsert_equity_snapshot(
        self,
        snapshot_date: str,
        total_assets_usd: float,
        stock_value_usd: float,
        cash_value_usd: float,
        total_pnl_usd: float,
        total_pnl_pct: float,
        usdjpy_rate: float,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO equity_snapshots (
                    snapshot_date, total_assets_usd, stock_value_usd, cash_value_usd,
                    total_pnl_usd, total_pnl_pct, usdjpy_rate, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_date) DO UPDATE SET
                    total_assets_usd=excluded.total_assets_usd,
                    stock_value_usd=excluded.stock_value_usd,
                    cash_value_usd=excluded.cash_value_usd,
                    total_pnl_usd=excluded.total_pnl_usd,
                    total_pnl_pct=excluded.total_pnl_pct,
                    usdjpy_rate=excluded.usdjpy_rate,
                    updated_at=excluded.updated_at
                """,
                (
                    snapshot_date,
                    round(total_assets_usd, 2),
                    round(stock_value_usd, 2),
                    round(cash_value_usd, 2),
                    round(total_pnl_usd, 2),
                    round(total_pnl_pct, 2),
                    round(usdjpy_rate, 4),
                    utc_now_iso(),
                ),
            )

    def list_equity_snapshots(self, limit: int = 90) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM equity_snapshots ORDER BY snapshot_date ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
