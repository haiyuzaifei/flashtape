/* FlashTape V5 ES Module — Lightweight Charts K线画布、筹码结构与新闻/大单打点 */

import { $, fmtPrice, fmtRelTime, hooks, isPolyNewsItem, isSmartMoneyNewsItem, safeUrl, state } from "./store.js?v=5.6";

let chart = null;
let candleSeries = null;
let volumeSeries = null;
let ema50Series = null;
let ema200Series = null;
let activePosLines = [];
let activeVpLines = [];
let activeSmLines = [];

function readCssVar(name, fallback) {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  } catch (_) {
    return fallback;
  }
}

function hexOrColorWithAlpha(color, alpha, fallback) {
  const c = String(color || "").trim();
  const m = c.match(/^#([0-9a-f]{6})$/i);
  if (m) {
    const n = parseInt(m[1], 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
  }
  const m3 = c.match(/^#([0-9a-f]{3})$/i);
  if (m3) {
    const r = parseInt(m3[1][0] + m3[1][0], 16);
    const g = parseInt(m3[1][1] + m3[1][1], 16);
    const b = parseInt(m3[1][2] + m3[1][2], 16);
    return `rgba(${r},${g},${b},${alpha})`;
  }
  return fallback;
}

function readChartPalette() {
  const up = readCssVar("--green", "#10b981");
  const down = readCssVar("--red", "#f43f5e");
  const accent = readCssVar("--accent", "#f59e0b");
  const cyan = readCssVar("--cyan", "#22d3ee");
  return {
    bg: readCssVar("--chart-bg", readCssVar("--panel", "#0e1014")),
    text: readCssVar("--chart-text", readCssVar("--text-dim", "#949ba8")),
    grid: readCssVar("--chart-grid", "rgba(32, 37, 48, 0.55)"),
    border: readCssVar("--chart-border", readCssVar("--border", "#202530")),
    up,
    down,
    upVol: hexOrColorWithAlpha(up, 0.28, "rgba(16,185,129,0.28)"),
    downVol: hexOrColorWithAlpha(down, 0.28, "rgba(244,63,94,0.28)"),
    accent,
    cyan,
  };
}

export function applyChartTheme() {
  if (!chart || !candleSeries) return;
  const p = readChartPalette();
  chart.applyOptions({
    layout: { background: { color: p.bg }, textColor: p.text, fontSize: 11 },
    grid: { vertLines: { color: p.grid }, horzLines: { color: p.grid } },
    rightPriceScale: { borderColor: p.border },
    timeScale: { borderColor: p.border },
  });
  candleSeries.applyOptions({
    upColor: p.up,
    downColor: p.down,
    borderUpColor: p.up,
    borderDownColor: p.down,
    wickUpColor: p.up,
    wickDownColor: p.down,
  });
  if (ema50Series) ema50Series.applyOptions({ color: p.accent });
  if (ema200Series) ema200Series.applyOptions({ color: p.cyan });
  if (state.candles && state.candles.length) {
    const candles = sanitizeAscending(state.candles);
    if (volumeSeries) {
      volumeSeries.setData(candles.map((c) => ({
        time: Number(c.time),
        value: Number(c.volume || 0),
        color: Number(c.close) >= Number(c.open) ? p.upVol : p.downVol,
      })));
    }
    renderChartMarkers(candles);
    renderPositionLines();
  }
}

export function getChartInstance() {
  return chart;
}

export function resizeChart() {
  const el = $("tvChart");
  if (chart && el && el.clientWidth > 0 && el.clientHeight > 0) {
    chart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
  }
}

export function initChart() {
  const container = $("tvChart");
  if (!container || !window.LightweightCharts || chart) return;
  const p = readChartPalette();

  chart = window.LightweightCharts.createChart(container, {
    layout: { background: { color: p.bg }, textColor: p.text, fontSize: 11 },
    grid: { vertLines: { color: p.grid }, horzLines: { color: p.grid } },
    crosshair: { mode: window.LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: p.border },
    timeScale: { borderColor: p.border, timeVisible: true, secondsVisible: false, rightOffset: 5 },
  });

  candleSeries = chart.addCandlestickSeries({
    upColor: p.up,
    downColor: p.down,
    borderUpColor: p.up,
    borderDownColor: p.down,
    wickUpColor: p.up,
    wickDownColor: p.down,
  });

  volumeSeries = chart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceScaleId: "",
  });
  volumeSeries.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });

  ema50Series = chart.addLineSeries({ color: p.accent, lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
  ema200Series = chart.addLineSeries({ color: p.cyan, lineWidth: 1, priceLineVisible: false, lastValueVisible: false });

  chart.subscribeClick((param) => {
    if (!param || !param.time) return;
    const list = state.markerNewsByTime.get(Number(param.time));
    if (list && list.length > 0) {
      showMarkerPopover(list[0]);
    }
  });

  const ro = new ResizeObserver(() => resizeChart());
  ro.observe(container);
}

export function sanitizeAscending(rows) {
  const map = new Map();
  for (const r of rows || []) {
    const t = Number(r.time);
    if (Number.isFinite(t) && t > 0) map.set(t, r);
  }
  return Array.from(map.keys()).sort((a, b) => a - b).map((k) => map.get(k));
}

export function renderResonanceBar() {
  const st = state.structure || {};
  $("resRsi").textContent = st.rsi14 ? Number(st.rsi14).toFixed(1) : "--";
  $("resRsi").className = st.rsi14 >= 70 ? "red" : st.rsi14 <= 30 ? "green" : "";
  $("resAtr").textContent = st.atr14 ? `${fmtPrice(st.atr14)} (${Number(st.atr_pct || 0).toFixed(2)}%)` : "--";
  $("resVah").textContent = st.vp_vah ? `$${fmtPrice(st.vp_vah)}` : "--";
  $("resPoc").textContent = st.vp_poc ? `$${fmtPrice(st.vp_poc)}` : "--";
  $("resVal").textContent = st.vp_val ? `$${fmtPrice(st.vp_val)}` : "--";
  $("resPosLabel").textContent = st.position_label || "--";
}

export function renderVpLines() {
  if (!candleSeries) return;
  for (const pl of activeVpLines) {
    try { candleSeries.removePriceLine(pl); } catch (_) {}
  }
  activeVpLines = [];
  if (!$("toggleVpLines")?.checked || !state.structure?.vp_poc) return;
  const st = state.structure;
  const add = (price, color, title) => {
    if (!price || price <= 0) return;
    activeVpLines.push(candleSeries.createPriceLine({
      price: Number(price), color, lineWidth: 1, lineStyle: 3, axisLabelVisible: false, title,
    }));
  };
  add(st.vp_vah, "rgba(245, 158, 11, 0.75)", "VAH");
  add(st.vp_poc, "rgba(251, 191, 36, 0.85)", "POC");
  add(st.vp_val, "rgba(34, 211, 238, 0.72)", "VAL");
}

export function renderBasisPill(basisObj) {
  const el = $("basisPill");
  if (!el) return;
  const bps = Number(basisObj?.basis_bps);
  if (!Number.isFinite(bps)) {
    el.textContent = "基差 --";
    el.style.color = "";
    return;
  }
  const hint = basisObj?.lead_lag_hint ? ` ${basisObj.lead_lag_hint}` : "";
  el.textContent = `基差 ${bps >= 0 ? "+" : ""}${bps.toFixed(0)}bps${hint}`;
  el.style.color = Math.abs(bps) >= 35 ? "#f59e0b" : "";
}

export function renderChartMarkers(candlesInput) {
  if (!candleSeries) return;
  state.markerNewsByTime.clear();
  const candles = candlesInput || sanitizeAscending(state.candles);
  if (!candles.length) return candleSeries.setMarkers([]);
  const times = candles.map((c) => Number(c.time));
  const minT = times[0];
  const maxT = times[times.length - 1];
  const snap = (sec) => {
    let s = times[0];
    for (let i = 0; i < times.length; i++) {
      if (times[i] <= sec) s = times[i];
      else break;
    }
    return s;
  };

  const markers = [];
  if ($("toggleNewsMarkers")?.checked) {
    const relevant = state.news.filter((n) => {
      if (state.excludePoly && isPolyNewsItem(n)) return false;
      if (state.excludeSmartMoney && isSmartMoneyNewsItem(n)) return false;
      return (Array.isArray(n.coins) && n.coins.includes(state.coin) && n.score >= 70) || n.score >= 82;
    });
    for (const n of relevant) {
      const sec = Math.floor(Number(n.timestamp_ms || 0) / 1000);
      if (sec < minT - 3600 || sec > maxT + 86400) continue;
      const st = snap(sec);
      if (!state.markerNewsByTime.has(st)) state.markerNewsByTime.set(st, []);
      state.markerNewsByTime.get(st).push(n);
    }
    for (const st of Array.from(state.markerNewsByTime.keys()).sort((a, b) => a - b)) {
      const grp = state.markerNewsByTime.get(st);
      grp.sort((a, b) => Number(b.score || 0) - Number(a.score || 0));
      const top = grp[0];
      const isBull = top.sentiment === "BULLISH";
      const isBear = top.sentiment === "BEARISH";
      const pal = readChartPalette();
      markers.push({
        time: st,
        position: isBear ? "aboveBar" : "belowBar",
        color: isBull ? pal.up : isBear ? pal.down : pal.accent,
        shape: isBull ? "arrowUp" : isBear ? "arrowDown" : "circle",
        text: grp.length > 1 ? `${top.score}·${grp.length}` : `${top.score}`,
      });
    }
  }

  if ($("toggleWhaleMarkers")?.checked) {
    // 按 (K线时间桶, 方向) 聚合大单，避免多笔连续巨鲸大单在同一根 K 线上竖直堆叠成乱码
    const aggMap = new Map();
    const coinWhales = state.whaleTrades.filter((w) => String(w.coin || "").toUpperCase() === String(state.coin || "").toUpperCase());
    for (const w of coinWhales) {
      const sec = Number(w.time || 0);
      if (sec < minT - 3600 || sec > maxT + 86400) continue;
      const st = snap(sec);
      const side = w.side === "BUY" ? "BUY" : "SELL";
      const key = `${st}:${side}`;
      const cur = aggMap.get(key);
      const ntl = Number(w.notional_usd || 0);
      if (cur) {
        cur.totalUsd += ntl;
        cur.count += 1;
      } else {
        aggMap.set(key, { time: st, side, totalUsd: ntl, count: 1 });
      }
    }
    for (const g of aggMap.values()) {
      const isBuy = g.side === "BUY";
      const kUsd = Math.round(g.totalUsd / 1000);
      const lbl = g.totalUsd >= 1_000_000 ? `${(g.totalUsd / 1_000_000).toFixed(1)}M` : `${kUsd}k`;
      markers.push({
        time: g.time,
        position: isBuy ? "belowBar" : "aboveBar",
        color: isBuy ? "#22d3ee" : "#f59e0b",
        shape: "circle",
        text: `${isBuy ? "大买" : "大卖"}$${lbl}${g.count > 1 ? `×${g.count}` : ""}`,
      });
    }
  }

  markers.sort((a, b) => a.time - b.time);
  candleSeries.setMarkers(markers);
}

export function renderPositionLines() {
  if (!candleSeries) return;
  for (const pl of activePosLines) {
    try { candleSeries.removePriceLine(pl); } catch (_) {}
  }
  activePosLines = [];
  if (!$("togglePosLines")?.checked || !state.account?.positions) return;
  const pos = state.account.positions.find((p) => p.coin === state.coin && p.venue === state.venue);
  if (!pos) return;

  const add = (price, color, style, title) => {
    if (!price || price <= 0) return;
    activePosLines.push(candleSeries.createPriceLine({
      price: Number(price), color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title,
    }));
  };
  const pal = readChartPalette();
  add(pos.entry_price, pal.accent, 2, `开仓 ${pos.side === "LONG" ? "多" : "空"}`);
  add(pos.tp_price, pal.up, 0, "止盈 TP");
  add(pos.sl_price, pal.down, 0, pos.breakeven_locked ? "保本/追踪 SL" : "止损 SL");
}

export function renderSmartMoneyLines() {
  if (!candleSeries) return;
  for (const pl of activeSmLines) {
    try { candleSeries.removePriceLine(pl); } catch (_) {}
  }
  activeSmLines = [];
  if (!$("toggleSmLines")?.checked) return;
  const ov = state.smartMoneyOverlay;
  if (!ov || !Array.isArray(ov.lines) || !ov.lines.length) return;
  for (const ln of ov.lines) {
    const p = Number(ln.price);
    if (!Number.isFinite(p) || p <= 0) continue;
    activeSmLines.push(candleSeries.createPriceLine({
      price: p,
      color: ln.color || "#f59e0b",
      lineWidth: 1,
      lineStyle: Number.isFinite(Number(ln.style)) ? Number(ln.style) : 2,
      axisLabelVisible: true,
      title: String(ln.title || "SM"),
    }));
  }
}

export function renderChartData(fit = false) {
  renderResonanceBar();
  if (!candleSeries || !volumeSeries) return;
  const candles = sanitizeAscending(state.candles);
  if (!candles.length) {
    candleSeries.setData([]);
    volumeSeries.setData([]);
    ema50Series.setData([]);
    ema200Series.setData([]);
    candleSeries.setMarkers([]);
    return;
  }

  const pal = readChartPalette();
  candleSeries.setData(candles.map((c) => ({
    time: Number(c.time), open: Number(c.open), high: Number(c.high), low: Number(c.low), close: Number(c.close),
  })));
  volumeSeries.setData(candles.map((c) => ({
    time: Number(c.time), value: Number(c.volume || 0),
    color: Number(c.close) >= Number(c.open) ? pal.upVol : pal.downVol,
  })));
  const showEma = $("toggleEma")?.checked;
  ema50Series.setData(showEma ? sanitizeAscending(state.ema50).map((p) => ({ time: Number(p.time), value: Number(p.value) })) : []);
  ema200Series.setData(showEma ? sanitizeAscending(state.ema200).map((p) => ({ time: Number(p.time), value: Number(p.value) })) : []);

  renderChartMarkers(candles);
  renderVpLines();
  renderPositionLines();
  renderSmartMoneyLines();
  if (fit && chart) requestAnimationFrame(() => chart && chart.timeScale().fitContent());
}

export function updateLiveCandleWithMid(mid) {
  if (!candleSeries || !state.candles.length || !Number.isFinite(mid) || mid <= 0) return;
  const last = state.candles[state.candles.length - 1];
  if (!last || !last.time) return;
  const prevClose = Number(last.close || 0);
  if (prevClose > 0 && Math.abs(mid - prevClose) / prevClose > 0.25) return;
  last.close = mid;
  if (mid > Number(last.high)) last.high = mid;
  if (mid < Number(last.low)) last.low = mid;
  try {
    candleSeries.update({
      time: Number(last.time),
      open: Number(last.open),
      high: Number(last.high),
      low: Number(last.low),
      close: Number(last.close),
    });
  } catch (_) {}
}

export function showMarkerPopover(item) {
  const pop = $("markerPopover");
  const sentCls = item.sentiment === "BULLISH" ? "bull" : item.sentiment === "BEARISH" ? "bear" : "neu";
  $("popScore").className = `badge ${sentCls} mono`;
  $("popScore").textContent = `${item.score}分 · ${item.tag}`;
  $("popSource").textContent = item.source;
  $("popTime").textContent = fmtRelTime(item.timestamp_ms);
  $("popTitle").textContent = item.title;
  $("popAi").textContent = item.ai_summary || item.body || "无补充解读";
  const link = $("popLink");
  const u = safeUrl(item.url);
  if (u) { link.href = u; link.classList.remove("hidden"); } else { link.classList.add("hidden"); }
  const amt = (state.settings.quick_amounts && state.settings.quick_amounts[1]) || 500;
  $("popBuyBtn").onclick = () => { pop.classList.add("hidden"); hooks.quickOrder(state.coin, "BUY", amt, item.id); };
  $("popSellBtn").onclick = () => { pop.classList.add("hidden"); hooks.quickOrder(state.coin, "SELL", amt, item.id); };
  $("popAiBtn").onclick = () => { pop.classList.add("hidden"); hooks.sendNewsToAgent(item); };
  pop.classList.remove("hidden");
}
