"""Async real-time stock quote fetcher for US and Japanese (TSE) equities."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.market_hours import JP_TZ, US_TZ, get_market_status

logger = logging.getLogger("stock_tracker.price")

YAHOO_CHART_ENDPOINTS = [
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}",
]

CNBC_QUOTE_URL = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
CNBC_5D_CHART_URL = "https://ts-api.cnbc.com/harmony/app/charts/5D.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/133.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9,ja;q=0.8",
}


def _to_cnbc_symbol(symbol: str, market: str = "") -> str:
    sym = symbol.strip().upper()
    if sym.endswith(".T"):
        return f"{sym}-JP"
    if market.upper() == "JP" and sym.isdigit() and len(sym) == 4:
        return f"{sym}.T-JP"
    return sym


def _parse_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("%", "").replace("+", "")
    if not s or s.upper() in {"N/A", "UNCH", "-"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_cnbc_quote_item(
    symbol: str,
    market: str,
    item: Dict[str, Any],
    include_extended_hours: bool = True,
) -> Optional[Dict[str, Any]]:
    """Parse a single CNBC FormattedQuote JSON object into a normalized quote dict."""
    if not isinstance(item, dict):
        return None
    reg_price = _parse_num(item.get("last"))
    prev_close = _parse_num(item.get("previous_day_closing"))
    if reg_price is None:
        return None

    mkt = market.upper() if market else ("JP" if symbol.upper().endswith(".T") else "US")
    market_info = get_market_status(mkt)
    raw_status = str(item.get("curmktstatus") or "").upper()
    status_map = {"REG_MKT": "REGULAR", "PRE_MKT": "PRE", "POST_MKT": "POST"}
    session_state = status_map.get(raw_status, str(market_info["state"]))

    latest_price = reg_price
    eff_time_str = str(item.get("last_time") or "")
    ext = item.get("ExtendedMktQuote")
    if include_extended_hours and mkt == "US" and isinstance(ext, dict):
        ext_last = _parse_num(ext.get("last"))
        ext_type = str(ext.get("type") or "").upper()
        if ext_last is not None and raw_status in {"PRE_MKT", "POST_MKT"}:
            latest_price = ext_last
            eff_time_str = str(ext.get("last_time") or eff_time_str)
            if ext_type == "PRE_MKT" or raw_status == "PRE_MKT":
                session_state = "PRE"
                # In pre-market, CNBC's `last` is yesterday's regular close
                prev_close = reg_price
            else:
                session_state = "POST"

    change = (latest_price - prev_close) if (prev_close not in (None, 0)) else 0.0
    change_pct = ((change / prev_close) * 100.0) if (prev_close not in (None, 0)) else 0.0

    day_high = _parse_num(item.get("high"))
    day_low = _parse_num(item.get("low"))
    vol_f = _parse_num(item.get("volume"))

    # Derive real trading date from CNBC ISO timestamp (e.g. 2026-12-23T10:00:43.000+0900)
    quote_trading_date = str(market_info["trading_date"])
    if len(eff_time_str) >= 10 and eff_time_str[4] == "-" and eff_time_str[7] == "-":
        quote_trading_date = eff_time_str[:10]

    currency = str(item.get("currencyCode") or ("JPY" if mkt == "JP" else "USD")).upper()
    return {
        "symbol": symbol.upper(),
        "market": mkt,
        "name": str(item.get("name") or item.get("shortName") or "").strip(),
        "price": round(latest_price, 4),
        "previous_close": round(prev_close, 4) if prev_close is not None else None,
        "change": round(change, 4),
        "change_pct": round(change_pct, 2),
        "currency": currency,
        "day_high": round(day_high, 4) if day_high is not None else None,
        "day_low": round(day_low, 4) if day_low is not None else None,
        "volume": int(vol_f) if vol_f is not None else None,
        "market_state": session_state,
        "quote_trading_date": quote_trading_date,
        "source": "cnbc_live",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "raw": {
            "regularMarketPrice": reg_price,
            "curmktstatus": raw_status,
            "last_time": eff_time_str,
        },
    }


async def _fetch_cnbc_batch_quotes(
    client: httpx.AsyncClient,
    watchlist: List[Dict[str, Any]],
    include_extended_hours: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Fetch all US & JP stock quotes in one single fast CNBC batch HTTP call."""
    if not watchlist:
        return {}
    cnbc_to_stock: Dict[str, Dict[str, Any]] = {}
    cnbc_syms: List[str] = []
    for s in watchlist:
        csym = _to_cnbc_symbol(s["symbol"], s.get("market", ""))
        cnbc_to_stock[csym.upper()] = s
        cnbc_syms.append(csym)

    out: Dict[str, Dict[str, Any]] = {}
    # Chunk by 25 symbols per request to stay well within URL length limits
    for i in range(0, len(cnbc_syms), 25):
        chunk = cnbc_syms[i : i + 25]
        try:
            resp = await client.get(
                CNBC_QUOTE_URL,
                params={
                    "symbols": "|".join(chunk),
                    "requestMethod": "itv",
                    "noform": "1",
                    "partnerId": "2",
                    "fund": "1",
                    "exthrs": "1" if include_extended_hours else "0",
                    "output": "json",
                },
                headers=DEFAULT_HEADERS,
                timeout=10.0,
            )
            if resp.status_code != 200:
                continue
            raw_quotes = (resp.json().get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
            if isinstance(raw_quotes, dict):
                raw_quotes = [raw_quotes]
            for item in raw_quotes:
                csym_key = str(item.get("symbol") or "").upper()
                stock = cnbc_to_stock.get(csym_key)
                if not stock:
                    continue
                parsed = parse_cnbc_quote_item(
                    symbol=stock["symbol"],
                    market=stock["market"],
                    item=item,
                    include_extended_hours=include_extended_hours,
                )
                if parsed:
                    out[stock["symbol"]] = parsed
        except Exception as exc:
            logger.debug("CNBC batch quote fetch failed: %s", exc)
    return out


def _last_valid_float(values: Optional[List[Any]]) -> Optional[float]:
    if not values:
        return None
    for v in reversed(values):
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def parse_yahoo_chart_payload(
    symbol: str,
    market: str,
    payload: Dict[str, Any],
    include_extended_hours: bool = True,
) -> Optional[Dict[str, Any]]:
    """Parse Yahoo Finance v8 chart JSON into a normalized quote dict."""
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return None

    item = results[0]
    meta = item.get("meta") or {}
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    regular_price = meta.get("regularMarketPrice")
    reg_time = meta.get("regularMarketTime") or 0
    periods = meta.get("currentTradingPeriod") or {}
    pre_period = periods.get("pre") or {}
    reg_period = periods.get("regular") or {}
    post_period = periods.get("post") or {}

    timestamps = item.get("timestamp") or []
    last_ts = timestamps[-1] if timestamps else 0
    indicators = (item.get("indicators") or {}).get("quote") or []
    tick_close = _last_valid_float(indicators[0].get("close")) if indicators else None

    # Determine latest extended-hours price and accurate previous_close reference
    latest_price = regular_price
    market_info = get_market_status(market)
    session_state = str(market_info["state"])

    if include_extended_hours and market.upper() == "US":
        pre_start = pre_period.get("start") or 0
        reg_start = reg_period.get("start") or 0
        post_start = post_period.get("start") or 0

        # Pre-market before today's regular open:
        # regularMarketPrice is yesterday's close; tick_close is today's live pre-market price!
        if pre_start and reg_start and reg_time < reg_start and last_ts >= pre_start and tick_close is not None:
            session_state = "PRE"
            if regular_price not in (None, 0):
                prev_close = regular_price
            latest_price = tick_close
        elif post_start and last_ts >= post_start and tick_close is not None:
            session_state = "POST"
            latest_price = tick_close
        elif session_state == "PRE" and meta.get("preMarketPrice"):
            if regular_price not in (None, 0) and reg_start and reg_time < reg_start:
                prev_close = regular_price
            latest_price = meta.get("preMarketPrice")
        elif session_state == "POST" and meta.get("postMarketPrice"):
            latest_price = meta.get("postMarketPrice")

    if latest_price is None:
        latest_price = tick_close

    if latest_price is None:
        return None

    latest_price = float(latest_price)
    prev_close_f = float(prev_close) if prev_close not in (None, 0) else None
    change = (latest_price - prev_close_f) if prev_close_f is not None else 0.0
    change_pct = ((change / prev_close_f) * 100.0) if prev_close_f else 0.0

    day_high = meta.get("regularMarketDayHigh")
    day_low = meta.get("regularMarketDayLow")
    volume = meta.get("regularMarketVolume")

    # Derive actual quote trading_date from Yahoo's real market timestamp (prevents stale Friday quotes alerting on Monday!)
    eff_ts = max(int(reg_time or 0), int(last_ts or 0))
    tz = JP_TZ if market.upper() == "JP" else US_TZ
    if eff_ts > 0:
        quote_trading_date = datetime.fromtimestamp(eff_ts, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
    else:
        quote_trading_date = str(market_info["trading_date"])

    return {
        "symbol": symbol.upper(),
        "market": market.upper(),
        "name": meta.get("shortName") or meta.get("longName") or "",
        "price": round(latest_price, 4),
        "previous_close": round(prev_close_f, 4) if prev_close_f is not None else None,
        "change": round(change, 4),
        "change_pct": round(change_pct, 2),
        "currency": meta.get("currency") or ("JPY" if market.upper() == "JP" else "USD"),
        "day_high": round(float(day_high), 4) if day_high is not None else None,
        "day_low": round(float(day_low), 4) if day_low is not None else None,
        "volume": int(volume) if volume is not None else None,
        "market_state": session_state,
        "quote_trading_date": quote_trading_date,
        "source": "yahoo_v8",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "raw": {
            "regularMarketPrice": regular_price,
            "regularMarketTime": reg_time,
            "lastTickTime": last_ts,
            "exchangeName": meta.get("exchangeName"),
            "instrumentType": meta.get("instrumentType"),
        },
    }


async def fetch_quote(
    client: httpx.AsyncClient,
    symbol: str,
    market: str,
    include_extended_hours: bool = True,
) -> Optional[Dict[str, Any]]:
    """Fetch a single stock quote using CNBC primary with Yahoo Finance v8 failover."""
    cnbc_res = await _fetch_cnbc_batch_quotes(
        client,
        [{"symbol": symbol, "market": market}],
        include_extended_hours=include_extended_hours,
    )
    if symbol in cnbc_res:
        return cnbc_res[symbol]
    if symbol.upper() in cnbc_res:
        return cnbc_res[symbol.upper()]

    params = {
        "interval": "1m",
        "range": "1d",
        "includePrePost": "true" if include_extended_hours else "false",
    }
    last_err: Optional[Exception] = None
    for tmpl in YAHOO_CHART_ENDPOINTS:
        url = tmpl.format(symbol=symbol)
        try:
            resp = await client.get(url, params=params, headers=DEFAULT_HEADERS, timeout=12.0)
            if resp.status_code == 200:
                parsed = parse_yahoo_chart_payload(
                    symbol=symbol,
                    market=market,
                    payload=resp.json(),
                    include_extended_hours=include_extended_hours,
                )
                if parsed:
                    return parsed
            elif resp.status_code == 404:
                logger.warning("Symbol not found on Yahoo Finance: %s", symbol)
                return None
            else:
                logger.debug("Yahoo returned %s for %s (%s)", resp.status_code, symbol, url)
        except Exception as exc:
            last_err = exc
            logger.debug("Quote fetch error for %s via %s: %s", symbol, url, exc)

    if last_err:
        logger.warning("Failed to fetch quote for %s: %s", symbol, last_err)
    return None


async def fetch_all_quotes(
    watchlist: List[Dict[str, Any]],
    include_extended_hours: bool = True,
    max_concurrency: int = 8,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Dict[str, Any]]:
    """Fetch quotes for all stocks using fast CNBC batch primary + Yahoo v8 failover."""
    semaphore = asyncio.Semaphore(max_concurrency)
    results: Dict[str, Dict[str, Any]] = {}

    async def _run(active_client: httpx.AsyncClient) -> None:
        # Primary: single batch call to CNBC (covers US regular/pre/post + JP TSE live!)
        cnbc_quotes = await _fetch_cnbc_batch_quotes(
            active_client, watchlist, include_extended_hours=include_extended_hours
        )
        results.update(cnbc_quotes)

        # Failover: only query Yahoo v8 for any symbols missing from CNBC
        missing = [s for s in watchlist if s["symbol"] not in results]
        if not missing:
            return

        async def _worker(stock: Dict[str, Any]) -> None:
            sym = stock["symbol"]
            mkt = stock["market"]
            async with semaphore:
                params = {
                    "interval": "1m",
                    "range": "1d",
                    "includePrePost": "true" if include_extended_hours else "false",
                }
                for tmpl in YAHOO_CHART_ENDPOINTS:
                    try:
                        resp = await active_client.get(
                            tmpl.format(symbol=sym), params=params, headers=DEFAULT_HEADERS, timeout=10.0
                        )
                        if resp.status_code == 200:
                            parsed = parse_yahoo_chart_payload(sym, mkt, resp.json(), include_extended_hours)
                            if parsed:
                                results[sym] = parsed
                                return
                    except Exception:
                        continue

        await asyncio.gather(*(_worker(s) for s in missing), return_exceptions=True)

    if client is not None:
        await _run(client)
    else:
        async with httpx.AsyncClient(follow_redirects=True) as temp_client:
            await _run(temp_client)

    return results


async def fetch_5d_sparkline(
    client: httpx.AsyncClient,
    symbol: str,
    max_points: int = 42,
) -> List[float]:
    """Fetch 5-day price series for a compact sparkline chart (CNBC primary + Yahoo failover)."""
    # Primary: CNBC 5D intraday chart (works for both US and JP .T-JP)
    try:
        csym = _to_cnbc_symbol(symbol)
        resp = await client.get(
            CNBC_5D_CHART_URL,
            params={"symbol": csym},
            headers=DEFAULT_HEADERS,
            timeout=10.0,
        )
        if resp.status_code == 200:
            bars = (resp.json().get("barData") or {}).get("priceBars") or []
            cleaned = []
            for b in bars:
                v = _parse_num(b.get("close"))
                if v is not None:
                    cleaned.append(round(v, 4))
            if len(cleaned) >= 2:
                if len(cleaned) > max_points:
                    step = (len(cleaned) - 1) / (max_points - 1)
                    cleaned = [cleaned[round(i * step)] for i in range(max_points)]
                return cleaned
    except Exception:
        pass

    # Failover: Yahoo Finance v8 5D hourly
    params = {"interval": "60m", "range": "5d", "includePrePost": "false"}
    for tmpl in YAHOO_CHART_ENDPOINTS:
        url = tmpl.format(symbol=symbol)
        try:
            resp = await client.get(url, params=params, headers=DEFAULT_HEADERS, timeout=10.0)
            if resp.status_code != 200:
                continue
            results = (resp.json().get("chart") or {}).get("result") or []
            if not results:
                continue
            indicators = (results[0].get("indicators") or {}).get("quote") or []
            if not indicators:
                continue
            raw_closes = indicators[0].get("close") or []
            cleaned = [round(float(v), 4) for v in raw_closes if v is not None]
            if not cleaned:
                continue
            if len(cleaned) > max_points:
                step = (len(cleaned) - 1) / (max_points - 1)
                cleaned = [cleaned[round(i * step)] for i in range(max_points)]
            return cleaned
        except Exception:
            continue
    return []


async def fetch_all_sparklines(
    watchlist: List[Dict[str, Any]],
    max_concurrency: int = 6,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, List[float]]:
    """Fetch 5-day sparkline series for all symbols concurrently."""
    semaphore = asyncio.Semaphore(max_concurrency)
    results: Dict[str, List[float]] = {}

    async def _run(active_client: httpx.AsyncClient) -> None:
        async def _worker(stock: Dict[str, Any]) -> None:
            sym = stock["symbol"]
            async with semaphore:
                pts = await fetch_5d_sparkline(active_client, sym)
                if pts:
                    results[sym] = pts

        await asyncio.gather(*(_worker(s) for s in watchlist), return_exceptions=True)

    if client is not None:
        await _run(client)
    else:
        async with httpx.AsyncClient(follow_redirects=True) as temp_client:
            await _run(temp_client)

    return results


async def fetch_usdjpy_rate(client: Optional[httpx.AsyncClient] = None) -> Optional[float]:
    """Fetch live USD/JPY exchange rate (CNBC JPY= primary + Yahoo JPY=X failover)."""
    async def _get(c: httpx.AsyncClient) -> Optional[float]:
        # Primary: CNBC live FX
        try:
            resp = await c.get(
                CNBC_QUOTE_URL,
                params={
                    "symbols": "JPY=",
                    "requestMethod": "itv",
                    "noform": "1",
                    "partnerId": "2",
                    "output": "json",
                },
                headers=DEFAULT_HEADERS,
                timeout=8.0,
            )
            if resp.status_code == 200:
                qs = (resp.json().get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
                if isinstance(qs, dict):
                    qs = [qs]
                if qs:
                    px = _parse_num(qs[0].get("last"))
                    if px and px > 50:
                        return round(px, 3)
        except Exception:
            pass

        # Failover: Yahoo Finance JPY=X
        for tmpl in YAHOO_CHART_ENDPOINTS:
            url = tmpl.format(symbol="JPY=X")
            try:
                resp = await c.get(
                    url,
                    params={"interval": "1m", "range": "1d"},
                    headers=DEFAULT_HEADERS,
                    timeout=8.0,
                )
                if resp.status_code != 200:
                    continue
                results = (resp.json().get("chart") or {}).get("result") or []
                if results:
                    price = (results[0].get("meta") or {}).get("regularMarketPrice")
                    if price and float(price) > 50:
                        return round(float(price), 3)
            except Exception:
                continue
        return None

    if client is not None:
        return await _get(client)
    async with httpx.AsyncClient(follow_redirects=True) as temp_client:
        return await _get(temp_client)
