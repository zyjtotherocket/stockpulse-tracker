"""Unit and API integration tests for StockPulse."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.alert_engine import commit_price_alert_state, compute_alert_level, evaluate_price_alert
from app.cloud_sync import build_portfolio_payload
from app.config import AppSettings
from app.database import Database
from app.health_guard import run_self_check
from app.main import create_app
from app.market_hours import get_market_status, infer_market, normalize_symbol
from app.news_filter import assign_push_tier, is_similar_title, score_with_rules
from app.notifier import format_news_digest_html, format_opportunity_report_messages, format_price_alert_html
from app.price_fetcher import parse_cnbc_quote_item, parse_yahoo_chart_payload
from cloud_tick import sync_portfolio_to_db


def test_symbol_normalization_and_market_inference():
    assert normalize_symbol("7203", "JP") == "7203.T"
    assert normalize_symbol("7203.t", "JP") == "7203.T"
    assert normalize_symbol("nvda", "US") == "NVDA"
    assert infer_market("9984.T") == "JP"
    assert infer_market("8035") == "JP"
    assert infer_market("AAPL") == "US"


def test_market_hours_detection():
    # Monday 2026-12-07 01:00 UTC -> 10:00 JST (JP open), 20:00 Sun ET (US closed)
    dt = datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)
    jp = get_market_status("JP", dt)
    us = get_market_status("US", dt)
    assert jp["is_open"] is True
    assert jp["state"] == "REGULAR"
    assert us["is_open"] is False

    # Monday 2026-12-07 15:00 UTC -> 10:00 ET (US regular open), 00:00 JST Tue (JP closed)
    dt2 = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    us2 = get_market_status("US", dt2)
    jp2 = get_market_status("JP", dt2)
    assert us2["is_open"] is True
    assert us2["state"] == "REGULAR"
    assert jp2["is_open"] is False


def test_yahoo_chart_payload_parsing():
    sample = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": "JPY",
                        "shortName": "TOYOTA MOTOR CORP",
                        "regularMarketPrice": 3120.0,
                        "chartPreviousClose": 3000.0,
                        "regularMarketDayHigh": 3150.0,
                        "regularMarketDayLow": 2990.0,
                        "regularMarketVolume": 12345600,
                    },
                    "indicators": {"quote": [{"close": [3010.0, 3120.0]}]},
                }
            ]
        }
    }
    quote = parse_yahoo_chart_payload("7203.T", "JP", sample)
    assert quote is not None
    assert quote["price"] == 3120.0
    assert quote["previous_close"] == 3000.0
    assert quote["change_pct"] == 4.0
    assert quote["currency"] == "JPY"

    # US pre-market: regularMarketTime is yesterday, last timestamp is in today's pre-market
    pre_sample = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": "USD",
                        "shortName": "Anthropic, PBC",
                        "regularMarketPrice": 126.0,
                        "regularMarketTime": 1796418001,
                        "chartPreviousClose": 121.04,
                        "currentTradingPeriod": {
                            "pre": {"start": 1796634000, "end": 1796653800},
                            "regular": {"start": 1796653800, "end": 1796677200},
                            "post": {"start": 1796677200, "end": 1796691600},
                        },
                    },
                    "timestamp": [1796647000, 1796647100],
                    "indicators": {"quote": [{"close": [122.0, 122.22]}]},
                }
            ]
        }
    }
    pre_quote = parse_yahoo_chart_payload("ANT", "US", pre_sample, include_extended_hours=True)
    assert pre_quote is not None
    assert pre_quote["price"] == 122.22
    assert pre_quote["previous_close"] == 126.0
    assert pre_quote["change_pct"] == -3.0
    assert pre_quote["market_state"] == "PRE"

    # CNBC extended-hours US & comma-formatted JP quote parsing
    cnbc_us = parse_cnbc_quote_item(
        "GOOGL",
        "US",
        {
            "symbol": "GOOGL",
            "name": "Alphabet Class A",
            "last": "289.92",
            "previous_day_closing": "290.16",
            "high": "290.17",
            "low": "286.72",
            "volume": "19,392,976",
            "curmktstatus": "POST_MKT",
            "last_time": "2026-12-22T16:00:00.000-0500",
            "currencyCode": "USD",
            "ExtendedMktQuote": {"type": "POST_MKT", "last": "292.12", "last_time": "2026-12-22T19:59:52.835-0500"},
        },
        include_extended_hours=True,
    )
    assert cnbc_us is not None
    assert cnbc_us["price"] == 292.12
    assert cnbc_us["previous_close"] == 290.16
    assert cnbc_us["market_state"] == "POST"
    assert cnbc_us["source"] == "cnbc_live"

    cnbc_jp = parse_cnbc_quote_item(
        "6902.T",
        "JP",
        {
            "symbol": "6902.T-JP",
            "name": "DENSO CORPORATION",
            "last": "2,046.50",
            "previous_day_closing": "2,034.00",
            "high": "2,054.50",
            "low": "2,034.50",
            "volume": "1,741,700",
            "curmktstatus": "REG_MKT",
            "last_time": "2026-12-23T10:00:43.000+0900",
            "currencyCode": "JPY",
        },
    )
    assert cnbc_jp is not None
    assert cnbc_jp["price"] == 2046.5
    assert cnbc_jp["currency"] == "JPY"
    assert cnbc_jp["quote_trading_date"] == "2026-12-23"


def test_stepped_alert_engine_anti_spam_and_escalation(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    settings = db.get_settings()
    stock = {"symbol": "NVDA", "market": "US", "threshold_pct": None}
    day1 = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)

    # Default threshold is now ±4.0% (step 4.0%)
    assert settings.default_alert_threshold_pct == 4.0
    assert compute_alert_level(3.5, 4.0, 4.0) == 0
    d0 = evaluate_price_alert(db, stock, {"change_pct": 3.5}, settings, now_utc=day1)
    assert d0.should_alert is False

    # Crosses +4.4% -> first alert!
    d1 = evaluate_price_alert(db, stock, {"change_pct": 4.4}, settings, now_utc=day1)
    assert d1.should_alert is True
    assert d1.level == 1

    # Before committing (e.g. if Telegram wasn't configured yet), it should still alert!
    d1_retry = evaluate_price_alert(db, stock, {"change_pct": 4.5}, settings, now_utc=day1)
    assert d1_retry.should_alert is True

    # Commit after successful delivery -> subsequent +5.9% is suppressed (anti-spam)
    commit_price_alert_state(db, d1, now_utc=day1)
    d2 = evaluate_price_alert(db, stock, {"change_pct": 5.9}, settings, now_utc=day1)
    assert d2.should_alert is False

    # Escalates to +8.2% -> alerts again!
    d3 = evaluate_price_alert(db, stock, {"change_pct": 8.2}, settings, now_utc=day1)
    assert d3.should_alert is True
    assert d3.level == 2
    commit_price_alert_state(db, d3, now_utc=day1)

    # Reverses intraday to -4.5% -> alerts on direction flip!
    d4 = evaluate_price_alert(db, stock, {"change_pct": -4.5}, settings, now_utc=day1)
    assert d4.should_alert is True
    assert d4.level == -1
    commit_price_alert_state(db, d4, now_utc=day1)

    # Stale quote from prior trading day (e.g. Friday's -6% fetched on Monday) must NOT alert!
    d_stale = evaluate_price_alert(
        db,
        stock,
        {"change_pct": -6.28, "quote_trading_date": "2026-12-06"},
        settings,
        now_utc=day1,
    )
    assert d_stale.should_alert is False

    # Next trading day at +4.1% -> resets and alerts again!
    day2 = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
    d5 = evaluate_price_alert(db, stock, {"change_pct": 4.1}, settings, now_utc=day2)
    assert d5.should_alert is True
    assert d5.level == 1


def test_news_filter_distinguishes_high_signal_from_spam():
    nvda = {"symbol": "NVDA", "market": "US", "name": "NVIDIA", "keywords": "Nvidia,英伟达"}
    toyota = {"symbol": "7203.T", "market": "JP", "name": "Toyota Motor", "keywords": "Toyota,トヨタ,トヨタ自動車"}

    # High-signal confirmed news from Reuters
    good_confirmed = score_with_rules(
        {
            "title": "Nvidia beats quarterly revenue estimates and raises full-year guidance on AI demand",
            "snippet": "Chipmaker announces $50B share buyback.",
            "source": "Reuters",
        },
        nvda,
    )
    assert good_confirmed.rule_score >= 75
    assert good_confirmed.category == "确切消息"
    assert good_confirmed.reliability == "高"
    assert good_confirmed.sentiment == "利好"

    # High-credibility rumor from Bloomberg / Nikkei for JP stock
    good_rumor = score_with_rules(
        {
            "title": "トヨタ自動車、新型EV電池メーカーの買収交渉を進めていると関係者",
            "snippet": "日経報道によると買収額は数千億円規模。",
            "source": "日本経済新聞",
        },
        toyota,
    )
    assert good_rumor.rule_score >= 72
    assert good_rumor.category in {"重大传闻", "确切消息"}
    assert good_rumor.reliability == "高"

    # Clickbait spam from Motley Fool -> heavily penalized
    spam = score_with_rules(
        {
            "title": "3 Top AI Stocks to Buy Right Now: Is NVDA Stock a Buy After Moving Today?",
            "snippet": "If you invested $1000 in Nvidia 10 years ago...",
            "source": "Motley Fool",
        },
        nvda,
    )
    assert spam.rule_score < 30
    assert spam.category == "噪音忽略"

    # Title similarity deduplication (including rephrased same-event coverage)
    assert is_similar_title(
        "Nvidia beats quarterly revenue estimates on surging AI chip demand",
        ["Nvidia beats quarterly revenue estimates on strong AI chip demand"],
    ) is True
    assert is_similar_title(
        "Bloomsbury receives £7.2 million from Anthropic settlement over copyright",
        ["Anthropic pays Bloomsbury £7.2 mln in first legal settlement over copyright"],
    ) is True

    # 3-tier adaptive push frequency based on direct stock price impact & freshness
    settings = AppSettings()
    assert assign_push_tier(92, "高", "确切消息", "高", settings, timeliness_type="前瞻预警", age_minutes=20, market="US") == "immediate"
    # Stale US article (>180m) loses lead time -> downgraded from immediate to digest
    assert assign_push_tier(92, "高", "确切消息", "高", settings, timeliness_type="前瞻预警", age_minutes=240, market="US") == "digest"
    # Lagging post-hoc recap -> suppressed completely
    assert assign_push_tier(92, "高", "确切消息", "高", settings, timeliness_type="滞后复盘", age_minutes=15, market="US") == "none"
    assert assign_push_tier(76, "中", "确切消息", "高", settings) == "digest"
    assert assign_push_tier(89, "中", "确切消息", "高", settings) == "digest"
    assert assign_push_tier(65, "低", "深度分析", "高", settings) == "none"
    assert assign_push_tier(90, "高", "噪音忽略", "低", settings) == "none"

    # Lagging recap headline penalized by rule engine
    lagging = score_with_rules(
        {
            "title": "Nvidia shares fell 4% today amid market selloff",
            "snippet": "Stock closed lower on Thursday.",
            "source": "Reuters",
            "age_minutes": 30,
        },
        nvda,
    )
    assert lagging.timeliness_type == "滞后复盘"
    assert lagging.category == "噪音忽略"

    # First-hand SEC 8-K filing boosted as leading early warning
    sec_item = score_with_rules(
        {
            "title": "[SEC 8-K] NVDA (NVIDIA) 提交 重大突发事项公告 (8-K)：签署重大实质协议",
            "snippet": "官方第一手监管披露",
            "source": "SEC EDGAR",
            "feed": "sec_edgar",
            "age_minutes": 5,
        },
        nvda,
    )
    assert sec_item.timeliness_type == "前瞻预警"
    assert sec_item.rule_score >= 90

    # Price alert bundled with comprehensive deep analysis & forecast renders cleanly
    _, p_body = format_price_alert_html(
        {"symbol": "SOXL", "market": "US", "name": "SOXL", "shares": 10, "avg_cost": 40.0},
        {"price": 34.5, "previous_close": 38.0, "change_pct": -9.21, "currency": "USD", "day_high": 36.0, "day_low": 34.0, "market_state": "REGULAR"},
        "当日首次突破 -4.0%",
        analysis={
            "driver_tag": "板块杠杆共振",
            "executive_summary": "费城半导体指数大跌带动3倍杠杆ETF放大下行，短期空头占优。",
            "fundamental_news": "费城半导体指数大跌带动3倍杠杆ETF放大下行。",
            "technical_flow": "RSI(14)=32.5 接近超卖，跌破MA20均线。",
            "macro_peer": "VIX升至21，英伟达与博通同步回调。",
            "forecast_base": "基准情景(55%)：未来1-5日在31.5~36.0美元区间震荡。",
            "forecast_bull": "乐观情景(25%)：放量站回36.5美元上方开启反弹。",
            "forecast_bear": "风险情景(20%)：跌破31.5美元支撑继续下探29美元。",
            "position_strategy": "轻仓杠杆ETF严格控制回撤，关注31.5支撑确认。",
            "technicals": {"rsi14": 32.5, "ma20": 37.2, "vol_ratio": 1.4, "sup_20d": 31.5, "res_20d": 41.0},
        },
    )
    assert "综合深度分析与预测（板块杠杆共振）" in p_body
    assert "未来 1–5 日情景预测" in p_body
    assert "持仓策略与观察位" in p_body
    assert "市场情绪与资金博弈" in p_body

    title, body = format_news_digest_html(
        [{"symbol": "ANT", "category": "确切消息", "sentiment": "利空", "final_score": 76, "ai_summary": "测试汇总摘要", "url": "https://example.com"}],
        240,
    )
    assert "4小时汇总" in title
    assert "测试汇总摘要" in body


def test_fastapi_endpoints_crud(tmp_path: Path):
    app = create_app(db_path=tmp_path / "api.db", start_scheduler=False)
    with TestClient(app) as client:
        dash = client.get("/api/dashboard")
        assert dash.status_code == 200
        body = dash.json()
        assert body["summary"]["total_stocks"] >= 6

        # Add a JP stock using 4-digit shorthand
        add_resp = client.post(
            "/api/watchlist",
            json={"symbol": "6758", "market": "JP", "name": "Sony Group", "keywords": "ソニー,Sony", "threshold_pct": 2.5},
        )
        assert add_resp.status_code == 200
        assert add_resp.json()["stock"]["symbol"] == "6758.T"

        # Update settings
        set_resp = client.put(
            "/api/settings",
            json={"price_refresh_seconds": 90, "default_alert_threshold_pct": 3.5},
        )
        assert set_resp.status_code == 200
        assert set_resp.json()["settings"]["price_refresh_seconds"] == 90

        # Guardrail: price refresh capped at <= 120 seconds
        cap_resp = client.put("/api/settings", json={"price_refresh_seconds": 300})
        assert cap_resp.json()["settings"]["price_refresh_seconds"] == 120

        # Delete stock
        del_resp = client.delete("/api/watchlist/6758.T")
        assert del_resp.status_code == 200

        # Dashboard HTML serves cleanly
        html_resp = client.get("/")
        assert html_resp.status_code == 200
        assert "StockPulse" in html_resp.text

        # Opportunity reports endpoint & Telegram multi-part formatter
        opp_resp = client.get("/api/opportunities")
        assert opp_resp.status_code == 200
        assert opp_resp.json()["items"] == []

        msgs = format_opportunity_report_messages(
            {
                "report_date_jst": "2026-12-15",
                "title": "🧭 2026-12-15 每日潜在机会与换仓研报（精选 3 只）",
                "market_regime": "科技回调、公用事业与防御板块吸金。",
                "sector_snapshot": [{"symbol": "XLU", "label": "公用事业", "change_pct": 0.81}],
                "hot_themes": [{"theme": "防御轮动", "analysis": "资金从高估值科技流向电力公用事业。"}],
                "opportunities": [
                    {
                        "symbol": "NEE",
                        "name": "NextEra Energy",
                        "market": "US",
                        "price": 82.5,
                        "change_pct": 2.4,
                        "currency": "USD",
                        "theme_tag": "AI电力/公用事业",
                        "opportunity_type": "资金轮动领涨",
                        "conviction_score": 86,
                        "why_now": "公用事业板块逆势领涨，资金避险切换。",
                        "earnings_valuation": "营收稳步增长，营业利润率超30%，Forward PE处于合理区间。",
                        "product_rd_commercial": "新能源发电与储能装机管线充足，AI数据中心长期购电协议(PPA)商业化加速兑现。",
                        "variant_view": "兼顾防御现金流与数据中心用电长期增长。",
                        "technical_setup": "资金承接稳健，站稳中期支撑区间。",
                        "entry_zone": "$80-$83",
                        "target_zone": "$90-$94",
                        "stop_loss": "$77",
                        "key_risk": "长端美债收益率大幅飙升压制估值。",
                        "portfolio_fit": "对冲当前科技高仓位。",
                        "fundamentals": {
                            "revenue_growth": "9.4%",
                            "gross_margins": "61.2%",
                            "forward_pe": "21.5",
                            "target_mean": "92.0",
                        },
                    }
                ],
                "rotation_advice": "适当分散单一科技集中度。",
            }
        )
        assert len(msgs) >= 2
        assert "NEE" in msgs[1][1]
        assert "业绩与估值" in msgs[1][1]
        assert "产品研发与商业化" in msgs[1][1]
        assert "Fwd PE 21.5" in msgs[1][1]
        assert "防御轮动" in msgs[0][1]


def test_cloud_sync_payload_and_position_clear(tmp_path: Path):
    db = Database(tmp_path / "sync.db")
    db.update_settings({"github_sync_token": "secret_pat_123", "llm_api_key": "secret_llm_456"})
    db.add_stock(symbol="SOXL", market="US", name="SOXL", shares=46.0, avg_cost=56.37)
    db.add_stock(symbol="GGLL", market="US", name="GGLL", shares=9.0, avg_cost=66.73)

    # Simulate clearing SOXL to 0 shares and updating GGLL
    db.update_stock("SOXL", {"shares": 0.0, "avg_cost": 0.0})
    db.update_stock("GGLL", {"shares": 39.0, "avg_cost": 56.77})

    payload = build_portfolio_payload(db)
    # Secrets must never leak into exported portfolio payload
    assert "github_sync_token" not in payload["settings"]
    assert "llm_api_key" not in payload["settings"]
    wl_map = {w["symbol"]: w for w in payload["watchlist"]}
    assert wl_map["SOXL"]["shares"] is None
    assert wl_map["SOXL"]["avg_cost"] is None
    assert wl_map["GGLL"]["shares"] == 39.0
    assert wl_map["GGLL"]["avg_cost"] == 56.77

    # Cloud cached DB previously had SOXL=46 shares; syncing payload must clear SOXL to None!
    cloud_db = Database(tmp_path / "cloud_cached.db")
    cloud_db.add_stock(symbol="SOXL", market="US", name="SOXL", shares=46.0, avg_cost=56.37)
    sync_portfolio_to_db(cloud_db, payload)
    cloud_wl = {w["symbol"]: w for w in cloud_db.list_watchlist(enabled_only=False)}
    assert cloud_wl["SOXL"]["shares"] is None
    assert cloud_wl["SOXL"]["avg_cost"] is None
    assert cloud_wl["GGLL"]["shares"] == 39.0


def test_brokerage_cash_trade_and_total_assets_continuity(tmp_path: Path):
    """Selling a stock must credit cash, book realized P&L, and keep Total Assets & Return % continuous."""
    app = create_app(db_path=tmp_path / "broker.db", start_scheduler=False)
    db: Database = app.state.db
    with TestClient(app) as client:
        # Clear default watchlist and set up 100 shares of TEST @ $100 (live price $120 -> +$2,000 unrealized)
        for row in db.list_watchlist(enabled_only=False):
            db.remove_stock(row["symbol"])
        db.add_stock(symbol="TEST", market="US", name="Test Corp", shares=100.0, avg_cost=100.0)
        db.upsert_quote(
            {
                "symbol": "TEST",
                "price": 120.0,
                "previous_close": 115.0,
                "change": 5.0,
                "change_pct": 4.35,
                "currency": "USD",
            }
        )

        # Before selling: Total Assets = $12,000, Total P&L = +$2,000 (+20.0%), Cash = $0
        before = client.get("/api/dashboard").json()["summary"]
        assert before["total_assets_usd"] == 12000.0
        assert before["total_cash_usd"] == 0.0
        assert before["total_pnl_usd"] == 2000.0
        assert before["total_pnl_pct"] == 20.0
        assert before["today_pnl_usd"] == 500.0

        # Sell 50 shares @ $120 -> receives $6,000 cash, books +$1,000 realized P&L, keeps 50 shares
        sell_resp = client.post(
            "/api/portfolio/trade",
            json={"tx_type": "SELL", "symbol": "TEST", "market": "US", "shares": 50.0, "price": 120.0, "fee": 0.0},
        )
        assert sell_resp.status_code == 200
        assert sell_resp.json()["transaction"]["realized_pnl"] == 1000.0

        # After selling: Total Assets STILL $12,000 ($6k stock + $6k cash), Total P&L STILL +$2,000 (+20.0%)!
        after = client.get("/api/dashboard").json()
        s = after["summary"]
        assert s["stock_value_usd"] == 6000.0
        assert s["total_cash_usd"] == 6000.0
        assert s["total_assets_usd"] == 12000.0
        assert s["unrealized_pnl_usd"] == 1000.0
        assert s["realized_pnl_usd"] == 1000.0
        assert s["total_pnl_usd"] == 2000.0
        assert s["total_pnl_pct"] == 20.0
        assert s["cash_weight_pct"] == 50.0
        assert after["watchlist"][0]["position_weight_pct"] == 50.0

        # Deposit $4,000 cash -> Total Assets = $16,000, Cash = $10,000, Total P&L STILL +$2,000 (not distorted!)
        dep_resp = client.post(
            "/api/portfolio/cashflow",
            json={"tx_type": "DEPOSIT", "currency": "USD", "amount": 4000.0, "note": "增加空仓资金"},
        )
        assert dep_resp.status_code == 200
        after_dep = client.get("/api/dashboard").json()["summary"]
        assert after_dep["total_assets_usd"] == 16000.0
        assert after_dep["total_cash_usd"] == 10000.0
        assert after_dep["total_pnl_usd"] == 2000.0

        # Add a new stock with deduct_cash=True -> deducts $2,500 from empty cash ($10,000 -> $7,500)
        buy_new = client.post(
            "/api/watchlist",
            json={"symbol": "NEWX", "market": "US", "name": "New Co", "shares": 25.0, "avg_cost": 100.0, "deduct_cash": True},
        )
        assert buy_new.status_code == 200
        acct_after_new = client.get("/api/dashboard").json()["account"]
        assert acct_after_new["cash_usd"] == 7500.0

        # Overview returns transactions & daily equity snapshot
        ov = client.get("/api/portfolio/overview").json()
        assert len(ov["transactions"]) == 3
        assert len(ov["equity_snapshots"]) >= 1


def test_health_guard_auto_heals_zero_share_ghosts(tmp_path: Path):
    import asyncio

    db = Database(tmp_path / "health.db")
    for row in db.list_watchlist(enabled_only=False):
        db.remove_stock(row["symbol"])
    db.add_stock(symbol="TEST", market="US", name="Test Corp", shares=0.0, avg_cost=0.0)
    db.upsert_quote(
        {
            "symbol": "TEST",
            "price": 100.0,
            "previous_close": 99.0,
            "change": 1.0,
            "change_pct": 1.01,
            "currency": "USD",
        }
    )
    db.upsert_sparkline("TEST", [95.0, 96.0, 97.0, 98.0, 99.0, 100.0])
    db.set_meta("usdjpy_rate", "160.0")

    report = asyncio.run(run_self_check(db, auto_heal=True, notify_on_persistent_error=False))
    assert report["status"] == "healed"
    assert any("0 股残留" in h for h in report["healed"])
    wl = db.list_watchlist(enabled_only=False)
    assert wl[0]["shares"] is None
    assert wl[0]["avg_cost"] is None
