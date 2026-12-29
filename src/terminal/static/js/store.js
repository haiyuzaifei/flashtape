/* FlashTape V5 ES Module — 全局状态、格式化工具、紧凑盘口解包与网络原语 */

export const US_STOCK_SET = new Set([
  "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
  "PLTR", "COIN", "MSTR", "HOOD", "CRCL", "SPY", "QQQ", "INTC",
  "ORCL", "NFLX", "AVGO", "ARM", "MU", "SMCI", "BABA", "IBIT", "GLD",
]);

export const BN_STOCK_PERP_SET = new Set([
  "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
  "PLTR", "COIN", "MSTR", "HOOD", "CRCL", "INTC", "SPY", "QQQ", "XAU", "XAG",
]);

export const HL_XYZ_STOCK_SET = new Set([
  "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
  "PLTR", "COIN", "MSTR", "HOOD", "INTC", "ORCL", "TQQQ", "GOLD", "XYZ100",
]);

export function normalizeCoin(coin) {
  const raw = String(coin || "BTC").trim();
  if (raw.includes(":")) {
    const [dex, sym] = raw.split(":", 2);
    return `${dex.toLowerCase()}:${sym.toUpperCase()}`;
  }
  return raw.toUpperCase();
}

export function venueDisplayName(v) {
  if (v === "okx") return "OKX";
  if (v === "binance_perp") return "BN永续";
  if (v === "binance_spot") return "BN现货";
  if (v === "us_stock") return "美股";
  return "HL";
}

export const state = {
  venue: localStorage.getItem("nl_venue") || "hyperliquid",
  coin: localStorage.getItem("nl_coin") || "BTC",
  interval: localStorage.getItem("nl_interval") || "15m",
  orderType: "MARKET",
  lockCoin: false,
  excludePoly: localStorage.getItem("nl_exclude_poly") === "1",
  excludeSmartMoney: localStorage.getItem("nl_exclude_sm") === "1",
  minScore: 0,
  sourceGroup: "all",
  searchQuery: "",
  soundEnabled: localStorage.getItem("nl_sound") !== "0",
  markets: [],
  marketDetail: null,
  candles: [],
  ema50: [],
  ema200: [],
  structure: {},
  whaleTrades: [],
  news: [],
  markerNewsByTime: new Map(),
  selectedNewsId: null,
  account: null,
  review: null,
  polymarket: { items: [], total_monitored: 0, anomaly_count: 0, golden_count: 0, alert_pp: 4.0, ws_connected: false, last_scan_ms: 0 },
  settings: {
    quick_amounts: [200, 500, 1000, 2500],
    quick_mode: "usd",
    trade_mode: "paper",
    auto_breakeven_default: true,
    poly_alert_pp: 4.0,
    max_slippage_bps: 25.0,
    tilt_guard_enabled: false,
  },
  lastOrderbook: null,
  bookDepthCumulative: true,
  bookGroupStep: 0,
  bookGroupCoin: "",
  lastMidPx: 0,
  lastMidDir: "",
  lastBookTsMs: 0,
  lastWsBookPerf: 0,
  marketSeq: 0,
  bookDomReady: false,
  ws: null,
  wsPingStart: 0,
  tpslTarget: null,
  started: false,
  timersReady: false,
  layoutMode: localStorage.getItem("ft_layout") || "tape",
  lastPerpLeverage: 10,
  tapeHoverFrozen: false,
  tapePendingCount: 0,
  newsFeedDelegated: false,
  newsCardSigMap: new Map(),
  pendingBookTick: null,
  bookRafId: 0,
  pendingAccountTick: null,
  accountRafId: 0,
  cmdActiveIdx: 0,
  cmdResults: [],
  smartMoneyOverlay: null,
  smFocusAddress: "",
};

/* 跨模块解耦回调注册表（零循环依赖） */
export const hooks = {
  renderNewsFeed: () => {},
  updateTapeFreezeBar: () => {},
  renderChartData: () => {},
  renderChartMarkers: () => {},
  renderPositionLines: () => {},
  renderSmartMoneyLines: () => {},
  renderCoinSpotlight: () => {},
  onSmartMoneyAlert: () => {},
  openSmartMoneyTab: () => {},
  renderBasisPill: () => {},
  updateLiveCandleWithMid: () => {},
  resizeChart: () => {},
  applyChartTheme: () => {},
  renderHeader: () => {},
  renderPresets: () => {},
  renderOrderbook: () => {},
  renderAccount: () => {},
  renderReview: () => {},
  renderPolymarket: () => {},
  refreshReview: () => {},
  switchMarket: async () => {},
  quickOrder: async () => {},
  quickRiskOrder: async () => {},
  quickTacticalOrder: async () => {},
  submitOrder: async () => {},
  updateAgentContextLabel: () => {},
  sendNewsToAgent: () => {},
  checkAlertRule: () => {},
  openSettingsModal: () => {},
  switchRightTab: () => {},
  syncMobileNav: () => {},
};

export const $ = (id) => document.getElementById(id);

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function safeUrl(url) {
  const s = String(url || "").trim();
  return s.startsWith("https://") || s.startsWith("http://") ? s : "";
}

export function fmtPrice(px) {
  const n = Number(px);
  if (!Number.isFinite(n) || n <= 0) return "--";
  if (n >= 1000) return n.toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 2 });
  if (n >= 1) return n.toFixed(4).replace(/\.?0+$/, "");
  return n.toFixed(6).replace(/\.?0+$/, "");
}

export function fmtUsd(val, signed = false) {
  const n = Number(val);
  if (!Number.isFinite(n)) return "--";
  const abs = Math.abs(n);
  const body = abs >= 1e9 ? `${(abs / 1e9).toFixed(2)}B`
    : abs >= 1e6 ? `${(abs / 1e6).toFixed(2)}M`
    : abs >= 1e3 ? abs.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : abs.toFixed(2);
  if (signed) return `${n >= 0 ? "+" : "-"}$${body}`;
  return `${n < 0 ? "-" : ""}$${body}`;
}

export function fmtShortAmt(val) {
  const n = Number(val);
  return n >= 1000 && n % 1000 === 0 ? `$${n / 1000}k` : `$${n}`;
}

export function fmtRelTime(tsMs) {
  const diff = Math.max(0, Math.floor((Date.now() - Number(tsMs || 0)) / 1000));
  if (diff < 15) return "刚刚";
  if (diff < 60) return `${diff}秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
  return `${Math.floor(diff / 86400)}天前`;
}

export function makeClientOid(prefix = "ord") {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
}

export function isPolyNewsItem(n) {
  return Boolean(n && (n.source_group === "poly" || n.source === "Polymarket"));
}

export function isSmartMoneyNewsItem(n) {
  return Boolean(n && n.source_group === "smart_money");
}

/**
 * 兼容解包后端紧凑 WS book_tick（_c: 1，体积缩减 ~70%）与常规 REST book 快照。
 */
export function unpackBookPayload(raw) {
  if (!raw || typeof raw !== "object") return raw;
  if (raw._c !== 1) return raw;
  const mapLvl = (arr) => (arr || []).map(([price, size]) => ({
    price: Number(price),
    size: Number(size),
    total_usd: Math.round(Number(price) * Number(size) * 100) / 100,
  }));
  return {
    venue: raw.v,
    coin: raw.c,
    bids: mapLvl(raw.b),
    asks: mapLvl(raw.a),
    best_bid: Number(raw.bb || 0),
    best_ask: Number(raw.ba || 0),
    mid: Number(raw.m || 0),
    spread: Number(raw.s || 0),
    spread_bps: Number(raw.sb || 0),
    tick_size: Number(raw.tk || 0.01),
    bid_ratio_pct: Number(raw.br ?? 50),
    ts_ms: Number(raw.t || 0),
  };
}

/** 乐观 UI 微态包装器：点击下单按钮 <16ms 立即视觉锁定与脉冲反馈，防止重复双击发单。 */
export async function withPendingBtn(btn, fn) {
  if (!btn) return fn();
  if (btn.classList.contains("is-pending")) return;
  btn.classList.add("is-pending");
  btn.disabled = true;
  try {
    return await fn();
  } finally {
    btn.classList.remove("is-pending");
    btn.disabled = false;
  }
}

export function toast(msg, kind = "info") {
  const box = $("toastContainer");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s";
    setTimeout(() => el.remove(), 260);
  }, 3600);
}

export function playChime(freq = 880, dur = 0.14) {
  if (!state.soundEnabled) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "triangle";
    osc.frequency.setValueAtTime(freq, ctx.currentTime);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + dur);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + dur);
  } catch (_) {}
}

export function showAuthOverlay(errMsg = "") {
  $("authOverlay")?.classList.remove("hidden");
  const err = $("authError");
  if (err) {
    if (errMsg) {
      err.textContent = errMsg;
      err.classList.remove("hidden");
    } else {
      err.classList.add("hidden");
    }
  }
  setTimeout(() => $("authPasswordInput")?.focus(), 80);
}

export async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...opts,
  });
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { detail: text }; }
  if (res.status === 401 && !path.startsWith("/api/auth/")) {
    showAuthOverlay("会话已过期，请重新输入访问密码");
    throw new Error(data.detail || "未授权");
  }
  if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
  return data;
}

export function updateMacroClock() {
  try {
    const now = new Date();
    const etStr = new Intl.DateTimeFormat("en-US", {
      timeZone: "America/New_York",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
      weekday: "short",
    }).format(now);
    const hm = new Intl.DateTimeFormat("en-US", {
      timeZone: "America/New_York",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(now).split(":");
    const mins = Number(hm[0]) * 60 + Number(hm[1]);
    const wk = etStr.slice(0, 3);
    const isWeekend = wk === "Sat" || wk === "Sun";
    let session = "盘后";
    if (isWeekend) session = "周末流动性偏薄";
    else if (mins >= 570 && mins < 960) session = "美股盘中";
    else if (mins >= 240 && mins < 570) session = "美股盘前";
    const pill = $("macroPill");
    if (pill) pill.textContent = `ET ${etStr.slice(4)} · ${session}`;
  } catch (_) {}
}

export function hydrateFromHotCache() {
  try {
    const raw = localStorage.getItem("nl_hot_boot_v4");
    if (!raw) return false;
    const snap = JSON.parse(raw);
    if (!snap || typeof snap !== "object") return false;
    state.markets = snap.markets || [];
    state.marketDetail = snap.market_detail || null;
    state.candles = snap.candles?.candles || [];
    state.ema50 = snap.candles?.ema50 || [];
    state.ema200 = snap.candles?.ema200 || [];
    state.structure = snap.candles?.structure || {};
    state.news = snap.news || [];
    if (snap.settings) state.settings = snap.settings;
    hooks.renderPresets();
    hooks.renderHeader();
    hooks.renderBasisPill(snap.basis);
    hooks.renderChartData(true);
    hooks.renderOrderbook(snap.orderbook, true);
    hooks.renderNewsFeed();
    if ($("wsText")) $("wsText").textContent = "同步中";
    return true;
  } catch (_) {
    return false;
  }
}

export function saveHotCache(data) {
  try {
    const slim = {
      markets: (data.markets || []).slice(0, 60),
      market_detail: data.market_detail || null,
      candles: {
        candles: (data.candles?.candles || []).slice(-120),
        ema50: (data.candles?.ema50 || []).slice(-120),
        ema200: (data.candles?.ema200 || []).slice(-120),
        structure: data.candles?.structure || {},
      },
      orderbook: data.orderbook || null,
      news: (data.news || []).slice(0, 40),
      basis: data.basis || null,
      settings: data.settings || null,
    };
    localStorage.setItem("nl_hot_boot_v4", JSON.stringify(slim));
  } catch (_) {}
}
