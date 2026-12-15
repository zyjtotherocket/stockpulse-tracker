/* StockPulse Local Web Dashboard Controller */

const state = {
  dashboard: null,
  marketFilter: "ALL",
  newsPushedOnly: false,
  newsSymbol: "",
  activeTab: "watchlist",
  lastPrices: {},
  liveConnected: false,
  eventSource: null,
  oppHistory: [],
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function showToast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.style.borderColor = isError ? "#ef4444" : "#3b82f6";
  el.classList.remove("hidden");
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => el.classList.add("hidden"), 3800);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `HTTP ${resp.status}`);
  }
  return data;
}

function fmtTime(iso) {
  if (!iso) return "-";
  try {
    const d = new Date(iso);
    return d.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return iso;
  }
}

function fmtDateTime(iso) {
  if (!iso) return "-";
  try {
    const d = new Date(iso);
    return d.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  } catch {
    return iso;
  }
}

function fmtPrice(val, currency) {
  if (val === null || val === undefined) return "-";
  const num = Number(val);
  if (currency === "JPY") return `¥${num.toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}`;
  return `$${num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function escHtml(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// ---------------- Dashboard & Watchlist ----------------
function applyDashboardData(data) {
  state.dashboard = data;
  renderHeader(data);
  renderWatchlist(data);
  populateNewsSymbolFilter(data.watchlist);
}

async function loadDashboard() {
  try {
    const data = await api("/api/dashboard");
    applyDashboardData(data);
  } catch (err) {
    console.error(err);
  }
}

function startLiveStream() {
  if (state.eventSource) return;
  try {
    const es = new EventSource("/api/stream/prices");
    state.eventSource = es;

    es.onopen = () => {
      state.liveConnected = true;
      if (state.dashboard) renderHeader(state.dashboard);
    };

    es.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        state.liveConnected = true;
        applyDashboardData(data);
      } catch (e) {
        console.error("SSE parse error", e);
      }
    };

    es.onerror = () => {
      state.liveConnected = false;
      if (state.dashboard) renderHeader(state.dashboard);
    };
  } catch (err) {
    console.error("SSE init failed", err);
  }
}

function stopLiveStream() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  state.liveConnected = false;
  if (state.dashboard) renderHeader(state.dashboard);
}

function renderHeader(data) {
  const { markets, scheduler, summary } = data;
  const us = markets.US;
  const jp = markets.JP;

  const pillUs = $("#pill-us");
  pillUs.textContent = `🇺🇸 美股: ${us.label} (${us.local_time.slice(11)})`;
  pillUs.classList.toggle("open", !!us.is_open);

  const pillJp = $("#pill-jp");
  pillJp.textContent = `🇯🇵 日股: ${jp.label} (${jp.local_time.slice(11)})`;
  pillJp.classList.toggle("open", !!jp.is_open);

  const liveSec = scheduler.live_refresh_seconds || 3;
  $("#daemon-text").textContent = state.liveConnected
    ? `⚡ 实盘同频中 (${liveSec}s) · 后台 ${scheduler.price_refresh_seconds}s`
    : scheduler.running
    ? `后台运行中 · 每 ${scheduler.price_refresh_seconds}s 刷新`
    : "后台已暂停";

  // Card 1: Unified Total Portfolio Assets (USD + JPY equivalent)
  const assetsEl = $("#stat-total-assets");
  const assetsSub = $("#stat-assets-sub");
  const totUsd = Number(summary.total_assets_usd || 0);
  const totJpy = Number(summary.total_assets_jpy || 0);
  const fx = Number(summary.usdjpy_rate || 155);
  if (totUsd > 0) {
    assetsEl.textContent = `$${totUsd.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    assetsEl.style.color = "#f8fafc";
    assetsSub.textContent = `≈ ¥${Math.round(totJpy).toLocaleString("en-US")} · 1 USD = ${fx.toFixed(1)} JPY`;
  } else {
    assetsEl.textContent = "未录入持仓";
    assetsEl.style.color = "#8ea0bc";
    assetsSub.textContent = "录入股数与成本后实时折算总资产";
  }

  // Card 2: Combined Unrealized P&L + USD/JPY breakdown
  const pnlEl = $("#stat-pnl");
  const pnlSub = $("#stat-pnl-sub");
  const port = summary.portfolio_by_currency || {};
  const currencies = Object.keys(port);
  if (totUsd > 0 && Number(summary.total_cost_usd || 0) > 0) {
    const tPnl = Number(summary.total_pnl_usd || 0);
    const tPct = Number(summary.total_pnl_pct || 0);
    const sg = tPnl >= 0 ? "+" : "";
    pnlEl.textContent = `${sg}$${tPnl.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${sg}${tPct.toFixed(2)}%)`;
    pnlEl.style.color = tPnl >= 0 ? "#34d399" : "#f87171";

    const parts = currencies.map((c) => {
      const x = port[c];
      const s = c === "JPY" ? "¥" : "$";
      const sgn = x.pnl >= 0 ? "+" : "";
      const dec = c === "JPY" ? 0 : 0;
      return `${c} ${sgn}${s}${Number(x.pnl).toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec })} (${sgn}${Number(x.pnl_pct).toFixed(1)}%)`;
    });
    pnlSub.textContent = parts.join(" · ") || "-";
  } else {
    pnlEl.textContent = "未录入持仓";
    pnlEl.style.color = "#8ea0bc";
    pnlSub.textContent = "可为标的填写股数和成本自动算盈亏";
  }

  // Card 3: Watchlist count + Telegram status
  $("#stat-tg").textContent = summary.telegram_configured
    ? `${summary.total_stocks} 只 · ✅ TG已连`
    : `${summary.total_stocks} 只 · ⚠️ 未配TG`;
  $("#stat-tg").style.color = summary.telegram_configured ? "#34d399" : "#fbbf24";
  $("#stat-last-sync").textContent = `美股 ${summary.us_count} · 日股 ${summary.jp_count} · 同步 ${fmtTime(scheduler.last_price_refresh)}`;

  // Card 4: AI Filter + Threshold
  $("#stat-llm").textContent = summary.llm_active ? `🤖 混合 AI (${summary.llm_provider})` : "📐 高精度规则";
  $("#stat-news-sync").textContent = `阈值 ±${Number(summary.alert_threshold_pct).toFixed(1)}% · 扫讯 ${fmtTime(scheduler.last_news_refresh)}`;
}

function renderSparklineSvg(symbol, points, change5dPct, currency) {
  if (!Array.isArray(points) || points.length < 2) {
    return `<span style="color:#64748b;font-size:12px">加载走势...</span>`;
  }
  const w = 114;
  const h = 32;
  const padY = 3;
  const minVal = Math.min(...points);
  const maxVal = Math.max(...points);
  const span = maxVal - minVal || 1;

  const coords = points.map((v, idx) => {
    const x = (idx / (points.length - 1)) * w;
    const y = padY + ((maxVal - v) / span) * (h - padY * 2);
    return [x, y];
  });

  const linePoints = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPoints = `0,${h} ${linePoints} ${w},${h}`;
  const startY = coords[0][1].toFixed(1);
  const [endX, endY] = coords[coords.length - 1];

  const isUp = (change5dPct ?? (points[points.length - 1] - points[0])) >= 0;
  const stroke = isUp ? "#10b981" : "#ef4444";
  const gradId = `sg-${symbol.replace(/[^a-zA-Z0-9]/g, "")}`;
  const pctText =
    change5dPct != null ? `5日 ${change5dPct > 0 ? "+" : ""}${Number(change5dPct).toFixed(2)}%` : "5日";
  const tip = `5日区间: ${fmtPrice(minVal, currency)} ~ ${fmtPrice(maxVal, currency)} (${pctText})`;

  return `
    <div class="spark-wrap" title="${escHtml(tip)}">
      <svg class="spark-svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">
        <defs>
          <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${stroke}" stop-opacity="0.28" />
            <stop offset="100%" stop-color="${stroke}" stop-opacity="0.0" />
          </linearGradient>
        </defs>
        <line x1="0" y1="${startY}" x2="${w}" y2="${startY}" stroke="#475569" stroke-width="0.8" stroke-dasharray="2,2" opacity="0.55" />
        <polygon points="${areaPoints}" fill="url(#${gradId})" />
        <polyline fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${linePoints}" />
        <circle cx="${endX.toFixed(1)}" cy="${endY.toFixed(1)}" r="2.6" fill="${stroke}" />
      </svg>
      <div class="spark-meta" style="color:${stroke}">${pctText}</div>
    </div>
  `;
}

function renderWatchlist(data) {
  const tbody = $("#watchlist-body");
  const defaultThr = Number(data.summary.alert_threshold_pct || 4.0);
  const items = data.watchlist.filter(
    (s) => state.marketFilter === "ALL" || s.market === state.marketFilter
  );

  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty-row">当前市场下暂无自选股，点击右上角「+ 添加股票」开始监控。</td></tr>`;
    return;
  }

  tbody.innerHTML = items
    .map((s) => {
      const currency = s.currency || (s.market === "JP" ? "JPY" : "USD");
      const pct = s.change_pct !== null && s.change_pct !== undefined ? Number(s.change_pct) : null;
      const thr = s.threshold_pct !== null && s.threshold_pct !== undefined ? Number(s.threshold_pct) : defaultThr;

      let pctClass = "pct-flat";
      let pctText = "-";
      if (pct !== null) {
        pctClass = pct > 0 ? "pct-up" : pct < 0 ? "pct-down" : "pct-flat";
        pctText = `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`;
      }

      const ratio = pct !== null ? Math.min(100, (Math.abs(pct) / thr) * 100) : 0;
      const breached = pct !== null && Math.abs(pct) >= thr;
      const barColor = breached
        ? pct > 0 ? "#10b981" : "#ef4444"
        : "#3b82f6";

      const hasPos = s.shares != null && s.avg_cost != null;
      const posCell = hasPos
        ? `<div><strong>${Number(s.shares).toLocaleString("en-US")} 股</strong></div><div class="sym-name">成本 ${fmtPrice(s.avg_cost, currency)}</div>`
        : `<span style="color:#8ea0bc;font-size:12px">仅观察</span>`;

      let pnlCell = `<span style="color:#8ea0bc">-</span>`;
      if (s.unrealized_pnl != null && s.unrealized_pnl_pct != null) {
        const pVal = Number(s.unrealized_pnl);
        const pPct = Number(s.unrealized_pnl_pct);
        const pSign = pVal >= 0 ? "+" : "";
        const pColor = pVal >= 0 ? "#34d399" : "#f87171";
        const curSym = currency === "JPY" ? "¥" : "$";
        pnlCell = `
          <div style="color:${pColor};font-weight:700">${pSign}${curSym}${pVal.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</div>
          <div class="sym-name" style="color:${pColor}">${pSign}${pPct.toFixed(2)}%</div>
        `;
      }

      const prevPrice = state.lastPrices[s.symbol];
      let flashClass = "";
      if (s.price != null && prevPrice != null && Number(s.price) !== Number(prevPrice)) {
        flashClass = Number(s.price) > Number(prevPrice) ? "flash-up" : "flash-down";
      }
      if (s.price != null) {
        state.lastPrices[s.symbol] = Number(s.price);
      }

      let weightCell = `<span style="color:#64748b">-</span>`;
      if (s.position_weight_pct != null && s.market_value_usd != null) {
        const wPct = Number(s.position_weight_pct);
        const mvUsdStr = `$${Number(s.market_value_usd).toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
        const origTip =
          currency === "JPY" && s.market_value != null
            ? `折合美元 ${mvUsdStr}（原币种 ¥${Math.round(Number(s.market_value)).toLocaleString("en-US")}）`
            : `当前市值 ${mvUsdStr}`;
        weightCell = `
          <div class="weight-wrap" title="${escHtml(origTip)}">
            <div class="weight-top">
              <span class="weight-pct">${wPct.toFixed(1)}%</span>
              <span class="weight-val">${mvUsdStr}</span>
            </div>
            <div class="weight-bar">
              <div class="weight-fill" style="width:${Math.min(100, wPct).toFixed(1)}%"></div>
            </div>
          </div>
        `;
      }

      return `
        <tr>
          <td>
            <div class="sym-main">${escHtml(s.symbol)}</div>
            <div class="sym-name">${escHtml(s.name || "待同步名称")}</div>
          </td>
          <td>
            <span class="badge ${s.market === "US" ? "badge-us" : "badge-jp"}">
              ${s.market === "US" ? "🇺🇸 美股" : "🇯🇵 日股"}
            </span>
          </td>
          <td class="num">
            <strong class="price-cell ${flashClass}">${fmtPrice(s.price, currency)}</strong>
            <div class="sym-name">${fmtTime(s.quote_updated_at)}</div>
          </td>
          <td>${renderSparklineSvg(s.symbol, s.sparkline_5d, s.change_5d_pct, currency)}</td>
          <td class="num"><span class="pct-pill ${pctClass}">${pctText}</span></td>
          <td class="num">${posCell}</td>
          <td>${weightCell}</td>
          <td class="num">${pnlCell}</td>
          <td>
            <div class="meter-wrap">
              <div class="meter-bar">
                <div class="meter-fill" style="width:${ratio.toFixed(0)}%;background:${barColor}"></div>
              </div>
              <div class="meter-label">
                ${breached ? "🔔 已突破" : "阈值"} ±${thr.toFixed(1)}%
              </div>
            </div>
          </td>
          <td class="num">
            <button class="btn btn-secondary btn-sm" onclick="quickAnalyze('${escHtml(s.symbol)}')">深析</button>
            <button class="btn btn-secondary btn-sm" onclick="editPosition('${escHtml(s.symbol)}', ${s.shares ?? "''"}, ${s.avg_cost ?? "''"})">持仓</button>
            <button class="btn btn-secondary btn-sm" onclick="editThreshold('${escHtml(s.symbol)}', ${thr})">阈值</button>
            <button class="btn btn-danger btn-sm" onclick="removeStock('${escHtml(s.symbol)}')">删除</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function populateNewsSymbolFilter(watchlist) {
  const sel = $("#news-symbol-select");
  const cur = sel.value;
  sel.innerHTML =
    `<option value="">全部标的</option>` +
    watchlist.map((w) => `<option value="${escHtml(w.symbol)}">${escHtml(w.symbol)} (${escHtml(w.name || w.market)})</option>`).join("");
  sel.value = cur;
}

let currentAnalysisSymbol = null;

function fmtFundamentalStrip(f, cur) {
  if (!f || typeof f !== "object") return "";
  const cs = cur === "JPY" ? "¥" : "$";
  const parts = [
    f.market_cap ? `市值 ${f.market_cap}` : null,
    f.revenue_growth ? `营收同比 ${f.revenue_growth}` : null,
    f.gross_margins ? `毛利率 ${f.gross_margins}` : null,
    f.operating_margins ? `营业利润率 ${f.operating_margins}` : null,
    f.forward_pe ? `Fwd PE ${f.forward_pe}` : null,
    f.free_cashflow ? `FCF ${f.free_cashflow}` : null,
    f.target_mean ? `华尔街目标价 ${cs}${f.target_mean}` : null,
  ].filter(Boolean);
  return parts.join(" · ");
}

window.quickAnalyze = async function (symbol) {
  currentAnalysisSymbol = symbol;
  const modal = $("#analysis-modal");
  const titleEl = $("#am-title");
  const bodyEl = $("#am-body");
  titleEl.textContent = `📊 ${symbol} 综合深度分析与未来 1–5 日预测`;
  bodyEl.innerHTML = `<div class="empty-card">⏳ 正在拉取 ${escHtml(symbol)} 真实财报与估值档案、产品/研发/商业化动态、所在行业新闻与市场情绪并生成深度分析...</div>`;
  modal.classList.remove("hidden");

  try {
    const res = await api(`/api/watchlist/${encodeURIComponent(symbol)}/analyze?push_telegram=false`, {
      method: "POST",
    });
    const q = res.quote || {};
    const a = res.analysis || {};
    const t = a.technicals || {};
    const f = a.fundamentals || {};
    const cur = q.currency || "USD";
    const cs = cur === "JPY" ? "¥" : "$";
    const pct = q.change_pct != null ? `${Number(q.change_pct) > 0 ? "+" : ""}${Number(q.change_pct).toFixed(2)}%` : "-";
    const fmtRet = (v) => (v != null ? `${Number(v) > 0 ? "+" : ""}${Number(v).toFixed(1)}%` : "-");
    const hasFund = !!(f.revenue_growth || f.gross_margins || f.forward_pe || f.target_mean);
    const fundMetricsHtml = hasFund
      ? `<div class="am-metrics">
          <div class="am-metric"><span>营收 / 盈利同比</span><strong>${escHtml(f.revenue_growth || "-")} / ${escHtml(f.earnings_growth || "-")}</strong></div>
          <div class="am-metric"><span>毛利率 / 营业利润率</span><strong>${escHtml(f.gross_margins || "-")} / ${escHtml(f.operating_margins || "-")}</strong></div>
          <div class="am-metric"><span>Fwd PE / 自由现金流</span><strong>${escHtml(f.forward_pe || "-")} / ${escHtml(f.free_cashflow || "-")}</strong></div>
          <div class="am-metric"><span>华尔街一致目标价</span><strong>${f.target_mean ? `${cs}${escHtml(f.target_mean)}` : "-"}</strong></div>
        </div>`
      : "";

    titleEl.textContent = `📊 ${symbol} 深度分析 · ${a.driver_tag || "综合归因"} (${fmtPrice(q.price, cur)} ${pct})`;
    bodyEl.innerHTML = `
      <div class="am-section am-highlight">
        <h4>🎯 核心定性结论</h4>
        <div>${escHtml(a.executive_summary || "-")}</div>
      </div>

      ${fundMetricsHtml}

      <div class="am-section">
        <h4>🏢 公司业绩、产品商业化与行业深度归因</h4>
        <div>${escHtml(a.fundamental_news || a.cause || "-")}</div>
      </div>

      <div class="am-section">
        <h4>🌡️ 市场情绪与资金博弈</h4>
        <div>${escHtml(a.sentiment_mood || a.technical_flow || a.nature || "-")}</div>
      </div>

      <div class="am-section">
        <h4>🌍 宏观环境与同业相对强弱</h4>
        <div>${escHtml(a.macro_peer || "-")}</div>
        <div style="margin-top:6px;font-size:11.5px;color:#8ea0bc">宏观：${escHtml(a.benchmarks_summary || "-")} ｜ 同业：${escHtml(a.peers_summary || "-")}</div>
      </div>

      <div>
        <div style="font-size:13px;font-weight:700;color:#c4b5fd;margin-bottom:8px">🔮 未来 1–5 个交易日情景预测</div>
        <div class="am-scenarios">
          <div class="am-scen am-scen-base">
            <div class="am-scen-title" style="color:#93c5fd">⚖️ 基准情景</div>
            <div>${escHtml(a.forecast_base || "-")}</div>
          </div>
          <div class="am-scen am-scen-bull">
            <div class="am-scen-title" style="color:#34d399">🚀 乐观情景</div>
            <div>${escHtml(a.forecast_bull || "-")}</div>
          </div>
          <div class="am-scen am-scen-bear">
            <div class="am-scen-title" style="color:#f87171">⚠️ 风险情景</div>
            <div>${escHtml(a.forecast_bear || "-")}</div>
          </div>
        </div>
      </div>

      <div class="am-section">
        <h4>🛡️ 持仓策略与关键风控位</h4>
        <div>${escHtml(a.position_strategy || a.watch_point || "-")}</div>
      </div>

      <div class="am-metrics">
        <div class="am-metric"><span>近期趋势</span><strong>${escHtml(t.trend_label || "-")}</strong></div>
        <div class="am-metric"><span>5日 / 20日涨跌</span><strong>${fmtRet(t.ret_5d)} / ${fmtRet(t.ret_20d)}</strong></div>
        <div class="am-metric"><span>20日支撑 / 压力</span><strong>${fmtPrice(t.sup_20d, cur)} ~ ${fmtPrice(t.res_20d, cur)}</strong></div>
        <div class="am-metric"><span>你的仓位状态</span><strong>${escHtml(a.position?.has_position ? `${a.position.weight_pct}% (${a.position.weight_tier})` : "仅观察")}</strong></div>
      </div>
    `;
  } catch (err) {
    bodyEl.innerHTML = `<div class="empty-card">分析失败：${escHtml(err.message)}</div>`;
  }
};

window.editPosition = async function (symbol, curShares, curCost) {
  const sRaw = prompt(`设置 ${symbol} 的持仓股数（留空清除持仓记录）：`, curShares === "" ? "" : String(curShares));
  if (sRaw === null) return;
  try {
    if (sRaw.trim() === "") {
      await api(`/api/watchlist/${encodeURIComponent(symbol)}`, {
        method: "PATCH",
        body: JSON.stringify({ clear_position: true }),
      });
      showToast(`已清除 ${symbol} 的持仓信息`);
      loadDashboard();
      return;
    }
    const cRaw = prompt(`设置 ${symbol} 的持仓成本价：`, curCost === "" ? "" : String(curCost));
    if (cRaw === null) return;
    const shares = parseFloat(sRaw);
    const avg_cost = parseFloat(cRaw);
    if (isNaN(shares) || isNaN(avg_cost) || shares < 0 || avg_cost < 0) {
      showToast("请输入有效的非负数字", true);
      return;
    }
    await api(`/api/watchlist/${encodeURIComponent(symbol)}`, {
      method: "PATCH",
      body: JSON.stringify({ shares, avg_cost }),
    });
    showToast(`已更新 ${symbol} 持仓：${shares} 股 @ ${avg_cost}`);
    loadDashboard();
  } catch (err) {
    showToast(err.message, true);
  }
};

window.editThreshold = async function (symbol, currentThr) {
  const input = prompt(`设置 ${symbol} 的涨跌幅异动提醒阈值 (%)，留空则恢复全局默认：`, String(currentThr));
  if (input === null) return;
  try {
    if (input.trim() === "") {
      await api(`/api/watchlist/${encodeURIComponent(symbol)}`, {
        method: "PATCH",
        body: JSON.stringify({ clear_threshold: true }),
      });
    } else {
      const val = parseFloat(input);
      if (isNaN(val) || val < 0.5 || val > 50) {
        showToast("阈值需在 0.5 ~ 50 之间", true);
        return;
      }
      await api(`/api/watchlist/${encodeURIComponent(symbol)}`, {
        method: "PATCH",
        body: JSON.stringify({ threshold_pct: val }),
      });
    }
    showToast(`已更新 ${symbol} 的异动阈值`);
    loadDashboard();
  } catch (err) {
    showToast(err.message, true);
  }
};

window.removeStock = async function (symbol) {
  if (!confirm(`确认从监控列表移除 ${symbol} 吗？`)) return;
  try {
    await api(`/api/watchlist/${encodeURIComponent(symbol)}`, { method: "DELETE" });
    showToast(`已移除 ${symbol}`);
    loadDashboard();
  } catch (err) {
    showToast(err.message, true);
  }
};

// ---------------- Daily Opportunity Discovery ----------------
async function loadOpportunities() {
  try {
    const data = await api("/api/opportunities?limit=14");
    state.oppHistory = data.items || [];
    const sel = $("#opp-history-select");
    if (state.oppHistory.length > 1) {
      sel.style.display = "inline-block";
      sel.innerHTML = state.oppHistory
        .map(
          (item, i) =>
            `<option value="${i}">${escHtml(item.report_date_jst)} (${fmtTime(item.created_at)})${item.delivered ? " ✓已推" : ""}</option>`
        )
        .join("");
    } else {
      sel.style.display = "none";
    }

    if (state.oppHistory.length) {
      renderOpportunityReport(state.oppHistory[0]);
    } else {
      $("#opp-container").innerHTML = `<div class="empty-card">暂无历史机会研报。点击右上角「✨ 立即生成今日报告」即可马上扫描过去 24 小时全市场热点与轮动机会。</div>`;
    }
  } catch (err) {
    showToast(`加载机会研报失败: ${err.message}`, true);
  }
}

function renderOpportunityReport(record) {
  const r = record.report || {};
  const sectors = r.sector_snapshot || [];
  const themes = r.hot_themes || [];
  const picks = r.opportunities || [];

  const sectorHtml = sectors.length
    ? `<div class="sector-strip">${sectors
        .map(
          (s) =>
            `<span class="sector-pill ${s.change_pct >= 0 ? "up" : "down"}">${escHtml(s.label)} ${escHtml(s.symbol)} ${s.change_pct > 0 ? "+" : ""}${Number(s.change_pct).toFixed(2)}%</span>`
        )
        .join("")}</div>`
    : "";

  const themesHtml = themes.length
    ? `<div class="am-section"><h4>🔥 近 24 小时核心交易热点与题材持续性</h4>${themes
        .map(
          (t) =>
            `<div style="margin-bottom:6px"><strong>• ${escHtml(t.theme)}</strong>：${escHtml(t.analysis)}</div>`
        )
        .join("")}</div>`
    : "";

  const picksHtml = picks
    .map((p) => {
      const cur = p.currency || (p.market === "JP" ? "JPY" : "USD");
      const chg = Number(p.change_pct || 0);
      const chgBadge = chg >= 0 ? "badge-up" : "badge-down";
      const t = p.technicals || {};
      const f = p.fundamentals || {};
      const fundStrip =
        fmtFundamentalStrip(f, cur) ||
        [
          t.ret_5d != null ? `5日=${t.ret_5d > 0 ? "+" : ""}${t.ret_5d}%` : null,
          t.ret_20d != null ? `20日=${t.ret_20d > 0 ? "+" : ""}${t.ret_20d}%` : null,
        ]
          .filter(Boolean)
          .join(" · ");

      return `
        <article class="opp-card">
          <div class="opp-card-head">
            <div>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <strong style="font-size:17px">${escHtml(p.symbol)}</strong>
                <span class="badge ${p.market === "JP" ? "badge-jp" : "badge-us"}">${p.market === "JP" ? "🇯🇵 日股" : "🇺🇸 美股"}</span>
                <span class="badge badge-purple">${escHtml(p.opportunity_type || "机会")}</span>
                <span class="badge badge-warn">胜率分 ${p.conviction_score ?? 80}</span>
              </div>
              <div class="sym-name" style="margin-top:4px">${escHtml(p.name || "")} · 题材：${escHtml(p.theme_tag || "-")}</div>
            </div>
            <div style="text-align:right">
              <div style="font-size:16px;font-weight:700">${fmtPrice(p.price, cur)}</div>
              <span class="badge ${chgBadge}">${chg > 0 ? "+" : ""}${chg.toFixed(2)}%</span>
            </div>
          </div>

          ${fundStrip ? `<div style="font-size:11.5px;color:#93c5fd;font-family:ui-monospace,monospace">${escHtml(fundStrip)}</div>` : ""}

          <div class="opp-levels">
            <div class="opp-lvl"><span>观察介入区</span><strong style="color:#93c5fd">${escHtml(p.entry_zone || "-")}</strong></div>
            <div class="opp-lvl"><span>中期目标位</span><strong style="color:#34d399">${escHtml(p.target_zone || "-")}</strong></div>
            <div class="opp-lvl"><span>逻辑证伪/止损</span><strong style="color:#f87171">${escHtml(p.stop_loss || "-")}</strong></div>
          </div>

          <div class="opp-block"><strong>📌 为何是今天（24h催化）：</strong>${escHtml(p.why_now || "-")}</div>
          ${p.earnings_valuation ? `<div class="opp-block"><strong>📊 业绩与估值透视：</strong>${escHtml(p.earnings_valuation)}</div>` : ""}
          ${p.product_rd_commercial ? `<div class="opp-block"><strong>🔬 产品前景、研发与商业化预测：</strong>${escHtml(p.product_rd_commercial)}</div>` : ""}
          <div class="opp-block"><strong>💡 核心预期差：</strong>${escHtml(p.variant_view || "-")}</div>
          <div class="opp-block"><strong>📍 情绪与价位参考：</strong>${escHtml(p.technical_setup || "-")}</div>
          <div class="opp-block"><strong>🔄 组合互补/换仓价值：</strong>${escHtml(p.portfolio_fit || "-")}</div>
          <div class="opp-risk"><strong>⚠️ 最大反方风险：</strong>${escHtml(p.key_risk || "-")}</div>

          <div style="display:flex;justify-content:flex-end;margin-top:auto">
            <button class="btn btn-secondary btn-sm" onclick="addOpportunityToWatchlist('${escHtml(p.symbol)}','${escHtml(p.market)}','${escHtml(p.name || "")}')">+ 加入自选监控</button>
          </div>
        </article>
      `;
    })
    .join("");

  $("#opp-container").innerHTML = `
    <div class="opp-stack">
      <div class="am-section am-highlight">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px">
          <h4 style="margin:0;font-size:15px">${escHtml(r.title || record.title)}</h4>
          <span class="feed-meta">生成于 ${fmtDateTime(record.created_at)} · ${record.delivered ? "✅ 已推送 Telegram" : "📋 仅保存于面板"}</span>
        </div>
        <div>${escHtml(r.market_regime || "-")}</div>
        ${sectorHtml}
      </div>

      ${themesHtml}

      <div class="opp-cards-grid">${picksHtml}</div>

      <div class="am-section">
        <h4>🔄 针对你当前持仓结构的换仓与再平衡建议</h4>
        <div>${escHtml(r.rotation_advice || "-")}</div>
      </div>
    </div>
  `;
}

window.addOpportunityToWatchlist = async function (symbol, market, name) {
  try {
    await api("/api/watchlist", {
      method: "POST",
      body: JSON.stringify({ symbol, market, name }),
    });
    showToast(`✅ 已将 ${symbol} 加入你的自选监控列表`);
    loadDashboard();
  } catch (err) {
    showToast(`添加失败: ${err.message}`, true);
  }
};

async function triggerOpportunityReport(pushTelegram) {
  const btn1 = $("#btn-gen-opp");
  const btn2 = $("#btn-gen-opp-push");
  btn1.disabled = true;
  btn2.disabled = true;
  $("#opp-container").innerHTML = `<div class="empty-card">⏳ 正在扫描全市场 24 小时行业资金流与突发催化，并对每只候选股逐只拉取真实财报估值、产品研发与商业化动态生成深度个股研报（约需 20–35 秒）...</div>`;
  try {
    const res = await api(`/api/opportunities/generate?push_telegram=${pushTelegram}`, { method: "POST" });
    showToast(
      pushTelegram
        ? (res.delivered ? "✅ 每日机会研报已生成并推送到 Telegram！" : `已生成但推送异常: ${res.delivery_detail}`)
        : "✅ 24h 全市场机会研报已生成！",
      pushTelegram && !res.delivered
    );
    await loadOpportunities();
  } catch (err) {
    showToast(`生成失败: ${err.message}`, true);
    loadOpportunities();
  } finally {
    btn1.disabled = false;
    btn2.disabled = false;
  }
}

// ---------------- News & Rumors ----------------
async function loadNews() {
  const params = new URLSearchParams({
    pushed_only: String(state.newsPushedOnly),
    limit: "80",
  });
  if (state.newsSymbol) params.set("symbol", state.newsSymbol);

  try {
    const { items } = await api(`/api/news?${params.toString()}`);
    const container = $("#news-list");
    if (!items.length) {
      container.innerHTML = `<div class="empty-card">暂无匹配资讯，点击右上角「📰 扫描资讯」立即抓取最新美股/日股消息与传闻。</div>`;
      return;
    }

    container.innerHTML = items
      .map((n) => {
        const sentBadge =
          n.sentiment === "利好" ? "badge-up" : n.sentiment === "利空" ? "badge-down" : "badge-flat";
        const catBadge =
          n.category === "确切消息"
            ? "badge-warn"
            : n.category === "重大传闻"
            ? "badge-purple"
            : n.category === "深度分析"
            ? "badge-us"
            : "badge-flat";
        const scoreColor = n.final_score >= 82 ? "#34d399" : n.final_score >= 70 ? "#fbbf24" : "#8ea0bc";
        const impactLabel = n.price_impact ? `股价影响:${n.price_impact}` : "";
        let timeBadge = "";
        if (n.timeliness_type === "前瞻预警") {
          timeBadge = `<span class="badge badge-purple">🔮 前瞻预警</span>`;
        } else if (n.timeliness_type === "实时突发") {
          timeBadge = `<span class="badge badge-warn">⚡ 实时突发</span>`;
        } else if (n.timeliness_type === "滞后复盘") {
          timeBadge = `<span class="badge badge-down">⏪ 滞后复盘</span>`;
        }
        let pushBadge = `<span class="badge badge-flat">仅留档未推</span>`;
        if (n.push_mode === "immediate" || (n.pushed && n.push_mode !== "digest_sent")) {
          pushBadge = `<span class="badge badge-up">🚨 预警即时已推</span>`;
        } else if (n.push_mode === "digest_pending") {
          pushBadge = `<span class="badge badge-warn">📦 已入汇总队列</span>`;
        } else if (n.push_mode === "digest_sent") {
          pushBadge = `<span class="badge badge-up">📬 汇总已推送</span>`;
        }

        return `
          <article class="feed-card ${n.pushed || n.push_mode === "digest_pending" ? "pushed" : "muted"}">
            <div class="feed-head">
              <div class="feed-tags">
                <span class="badge badge-us">${escHtml(n.symbol)}</span>
                ${timeBadge}
                <span class="badge ${catBadge}">${escHtml(n.category)}</span>
                <span class="badge ${sentBadge}">${escHtml(n.sentiment)}</span>
                <span class="badge badge-flat" style="color:${scoreColor}">权重 ${n.final_score}${impactLabel ? " · " + escHtml(impactLabel) : ""}</span>
                ${n.used_llm ? `<span class="badge badge-purple">🤖 AI精筛</span>` : ""}
                ${pushBadge}
              </div>
              <div class="feed-meta">${escHtml(n.source)} · ${fmtDateTime(n.published_at || n.fetched_at)}</div>
            </div>
            <h4 class="feed-title">
              <a href="${escHtml(n.url)}" target="_blank" rel="noopener noreferrer">${escHtml(n.title)} ↗</a>
            </h4>
            ${n.ai_summary ? `<div class="feed-summary"><strong>AI 摘要：</strong>${escHtml(n.ai_summary)}</div>` : ""}
            <div class="feed-reason">筛选依据：${escHtml(n.filter_reason || "规则评估")}</div>
          </article>
        `;
      })
      .join("");
  } catch (err) {
    showToast(`加载资讯失败: ${err.message}`, true);
  }
}

// ---------------- Alerts History ----------------
async function loadAlerts() {
  try {
    const { items } = await api("/api/alerts?limit=80");
    const container = $("#alerts-list");
    if (!items.length) {
      container.innerHTML = `<div class="empty-card">暂无推送记录。当股价突破 ±3% 或捕获到高权重消息时将自动记录并推送。</div>`;
      return;
    }

    container.innerHTML = items
      .map((a) => {
        const typeLabel =
          a.alert_type === "PRICE"
            ? "股价异动"
            : a.alert_type === "NEWS"
            ? "重磅即时资讯"
            : a.alert_type === "DIGEST"
            ? "定时精选速报"
            : a.alert_type === "OPPORTUNITY"
            ? "每日机会研报"
            : "系统测试";
        const plainBody = String(a.message || "")
          .replace(/<[^>]+>/g, "")
          .split("\n")
          .slice(1)
          .join("\n")
          .trim();
        return `
          <article class="feed-card ${a.delivered ? "pushed" : ""}">
            <div class="feed-head">
              <div class="feed-tags">
                <span class="badge badge-us">${escHtml(a.symbol)}</span>
                <span class="badge badge-warn">${typeLabel}</span>
                <span class="badge ${a.delivered ? "badge-up" : "badge-down"}">
                  ${a.delivered ? "✓ 推送成功" : "✗ 未送达"}
                </span>
              </div>
              <div class="feed-meta">${fmtDateTime(a.created_at)}</div>
            </div>
            <h4 class="feed-title">${escHtml(a.title)}</h4>
            ${plainBody ? `<div class="feed-summary" style="white-space:pre-line">${escHtml(plainBody)}</div>` : ""}
            <div class="feed-reason">送达回执：${escHtml(a.delivery_detail || "-")}</div>
          </article>
        `;
      })
      .join("");
  } catch (err) {
    showToast(`加载推送记录失败: ${err.message}`, true);
  }
}

// ---------------- Settings ----------------
async function loadSettings() {
  try {
    const s = await api("/api/settings");
    $("#set-tg-token").value = s.telegram_bot_token || "";
    $("#set-tg-chat").value = s.telegram_chat_id || "";
    $("#set-wecom").value = s.wecom_webhook_url || "";
    $("#set-pushplus").value = s.pushplus_token || "";

    $("#set-live-sec").value = s.live_refresh_seconds ?? 3;
    $("#set-price-sec").value = s.price_refresh_seconds;
    $("#set-news-sec").value = s.news_refresh_seconds;
    $("#set-threshold").value = s.default_alert_threshold_pct;
    $("#set-step").value = s.alert_step_pct;
    $("#set-ext-hours").checked = !!s.include_extended_hours;
    $("#set-market-only").checked = !!s.market_hours_only;
    $("#set-opp-enabled").checked = s.opportunity_report_enabled !== false;
    $("#set-opp-hour").value = s.opportunity_report_hour_jst ?? 20;

    $("#set-llm-provider").value = s.llm_provider || "none";
    $("#set-llm-model").value = s.llm_model || "gemini-3.5-flash-lite";
    $("#set-llm-key").value = s.llm_api_key || "";
    $("#set-llm-url").value = s.llm_base_url || "https://api.openai.com/v1";
    $("#set-news-imm").value = s.news_immediate_score ?? 82;
    $("#set-news-min").value = s.news_min_score;
    $("#set-news-digest").value = s.news_digest_interval_minutes ?? 120;
    $("#set-news-pre").value = s.news_prefilter_score;
    $("#set-news-age").value = s.news_max_age_hours;
  } catch (err) {
    showToast(`加载设置失败: ${err.message}`, true);
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const payload = {
    telegram_bot_token: $("#set-tg-token").value.trim(),
    telegram_chat_id: $("#set-tg-chat").value.trim(),
    wecom_webhook_url: $("#set-wecom").value.trim(),
    pushplus_token: $("#set-pushplus").value.trim(),
    live_refresh_seconds: parseInt($("#set-live-sec").value, 10) || 3,
    price_refresh_seconds: parseInt($("#set-price-sec").value, 10) || 120,
    news_refresh_seconds: parseInt($("#set-news-sec").value, 10) || 180,
    default_alert_threshold_pct: parseFloat($("#set-threshold").value) || 4.0,
    alert_step_pct: parseFloat($("#set-step").value) || 4.0,
    include_extended_hours: $("#set-ext-hours").checked,
    market_hours_only: $("#set-market-only").checked,
    opportunity_report_enabled: $("#set-opp-enabled").checked,
    opportunity_report_hour_jst: parseInt($("#set-opp-hour").value, 10) ?? 20,
    llm_provider: $("#set-llm-provider").value,
    llm_model: $("#set-llm-model").value.trim(),
    llm_api_key: $("#set-llm-key").value.trim(),
    llm_base_url: $("#set-llm-url").value.trim(),
    news_immediate_score: parseInt($("#set-news-imm").value, 10) || 88,
    news_min_score: parseInt($("#set-news-min").value, 10) || 72,
    news_digest_interval_minutes: parseInt($("#set-news-digest").value, 10) || 240,
    news_prefilter_score: parseInt($("#set-news-pre").value, 10) || 45,
    news_max_age_hours: parseInt($("#set-news-age").value, 10) || 12,
  };

  try {
    await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
    showToast("✅ 设置已保存，后台监控已实时生效！");
    loadDashboard();
  } catch (err) {
    showToast(`保存失败: ${err.message}`, true);
  }
}

async function sendTestPush() {
  showToast("正在发送测试推送...");
  try {
    const res = await api("/api/notify/test", { method: "POST" });
    showToast(res.detail, !res.ok);
    if (state.activeTab === "alerts") loadAlerts();
  } catch (err) {
    showToast(err.message, true);
  }
}

// ---------------- Wire Up Events ----------------
function initEvents() {
  // Tabs
  $$(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".tab").forEach((b) => b.classList.remove("active"));
      $$(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      state.activeTab = tab;
      $(`#panel-${tab}`).classList.add("active");
      if (tab === "opportunities") loadOpportunities();
      if (tab === "news") loadNews();
      if (tab === "alerts") loadAlerts();
      if (tab === "settings") loadSettings();
    });
  });

  $("#btn-gen-opp").addEventListener("click", () => triggerOpportunityReport(false));
  $("#btn-gen-opp-push").addEventListener("click", () => triggerOpportunityReport(true));
  $("#opp-history-select").addEventListener("change", (e) => {
    const rec = state.oppHistory[Number(e.target.value)];
    if (rec) renderOpportunityReport(rec);
  });

  // Market filter chips
  $$("#market-filter .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      $$("#market-filter .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.marketFilter = chip.dataset.mkt;
      if (state.dashboard) renderWatchlist(state.dashboard);
    });
  });

  // News filters
  $$("#news-filter .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      $$("#news-filter .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.newsPushedOnly = chip.dataset.pushed === "true";
      loadNews();
    });
  });

  $("#news-symbol-select").addEventListener("change", (e) => {
    state.newsSymbol = e.target.value;
    loadNews();
  });

  $("#btn-flush-digest").addEventListener("click", async () => {
    try {
      const res = await api("/api/news/flush-digest", { method: "POST" });
      if (res.digest_items_sent > 0) {
        showToast(`📬 已打包推送 ${res.digest_items_sent} 条中权重资讯到 Telegram`);
        loadNews();
      } else {
        showToast("当前汇总队列为空，暂无待推送的中权重资讯");
      }
    } catch (err) {
      showToast(`发送汇总失败: ${err.message}`, true);
    }
  });

  // Manual refreshes
  $("#btn-refresh-prices").addEventListener("click", async () => {
    const btn = $("#btn-refresh-prices");
    btn.disabled = true;
    btn.textContent = "↻ 刷新中...";
    try {
      const res = await api("/api/refresh/prices", { method: "POST" });
      showToast(`已更新 ${res.updated} 只股票行情，触发 ${res.alerts_sent} 条异动提醒`);
      await loadDashboard();
    } catch (err) {
      showToast(`刷新失败: ${err.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "↻ 刷新行情";
    }
  });

  $("#btn-refresh-news").addEventListener("click", async () => {
    const btn = $("#btn-refresh-news");
    btn.disabled = true;
    btn.textContent = "📰 扫描中...";
    try {
      const res = await api("/api/refresh/news", { method: "POST" });
      showToast(`扫描 ${res.scanned} 条资讯，新增 ${res.new_items} 条，高权重推送 ${res.pushed} 条`);
      await loadDashboard();
      if (state.activeTab === "news") await loadNews();
    } catch (err) {
      showToast(`扫描失败: ${err.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "📰 扫描资讯";
    }
  });

  // Modal
  const modal = $("#add-modal");
  const closeModal = () => modal.classList.add("hidden");
  $("#btn-open-add").addEventListener("click", () => modal.classList.remove("hidden"));
  $("#btn-close-modal").addEventListener("click", closeModal);
  $("#btn-cancel-modal").addEventListener("click", closeModal);

  const analysisModal = $("#analysis-modal");
  const closeAnalysis = () => analysisModal.classList.add("hidden");
  $("#btn-close-analysis").addEventListener("click", closeAnalysis);
  $("#btn-done-analysis").addEventListener("click", closeAnalysis);
  $("#btn-push-analysis").addEventListener("click", async () => {
    if (!currentAnalysisSymbol) return;
    const btn = $("#btn-push-analysis");
    btn.disabled = true;
    btn.textContent = "📨 正在推送...";
    try {
      const res = await api(
        `/api/watchlist/${encodeURIComponent(currentAnalysisSymbol)}/analyze?push_telegram=true`,
        { method: "POST" }
      );
      showToast(res.delivery?.ok ? `✅ ${currentAnalysisSymbol} 综合分析已推送到 Telegram` : (res.delivery?.detail || "推送未成功"), !res.delivery?.ok);
      if (state.activeTab === "alerts") loadAlerts();
    } catch (err) {
      showToast(`推送失败: ${err.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "📨 推送此分析到 Telegram";
    }
  });

  $("#add-stock-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const thrRaw = $("#add-threshold").value.trim();
    const sharesRaw = $("#add-shares").value.trim();
    const costRaw = $("#add-cost").value.trim();
    const payload = {
      market: $("#add-market").value,
      symbol: $("#add-symbol").value.trim(),
      name: $("#add-name").value.trim(),
      keywords: $("#add-keywords").value.trim(),
      threshold_pct: thrRaw ? parseFloat(thrRaw) : null,
      shares: sharesRaw ? parseFloat(sharesRaw) : null,
      avg_cost: costRaw ? parseFloat(costRaw) : null,
    };
    try {
      const res = await api("/api/watchlist", { method: "POST", body: JSON.stringify(payload) });
      showToast(`已添加 ${res.stock.symbol} 到监控列表`);
      $("#add-stock-form").reset();
      closeModal();
      loadDashboard();
    } catch (err) {
      showToast(`添加失败: ${err.message}`, true);
    }
  });

  // Settings form & Telegram helper
  $("#settings-form").addEventListener("submit", saveSettings);
  $("#btn-test-notify").addEventListener("click", sendTestPush);
  $("#btn-test-push-quick").addEventListener("click", sendTestPush);

  $("#btn-detect-chat").addEventListener("click", async () => {
    const token = $("#set-tg-token").value.trim();
    showToast("正在读取机器人最近消息...");
    try {
      const res = await api("/api/telegram/detect-chat", {
        method: "POST",
        body: JSON.stringify({ bot_token: token }),
      });
      if (res.ok && res.chat_id) {
        $("#set-tg-chat").value = res.chat_id;
        showToast(res.detail);
        loadDashboard();
      } else {
        showToast(res.detail, true);
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });
}

// ---------------- Boot ----------------
initEvents();
loadDashboard();
startLiveStream();

// Automatically pause high-frequency live stream when tab is hidden; resume immediately on focus
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    startLiveStream();
  } else {
    stopLiveStream();
  }
});
window.addEventListener("beforeunload", stopLiveStream);

// Keep news & alerts tabs refreshed every 15 seconds (prices stream live via SSE every 3s)
setInterval(() => {
  if (!state.liveConnected) loadDashboard();
  if (state.activeTab === "news") loadNews();
  if (state.activeTab === "alerts") loadAlerts();
}, 15000);
