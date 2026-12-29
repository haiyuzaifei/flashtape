/* FlashTape V5 ES Module — 全模块化自由拖拽换位、四向无极缩放、三态布局、⌘K 指令面板与设置弹窗 */

import { $, escapeHtml, fmtPrice, fmtUsd, hooks, state, toast } from "./store.js?v=5.6";

const THEME_STORAGE_KEY = "ft_theme_v1";
const THEME_PRESET_META = {
  "dark-amber": { label: "暗黑工业", short: "暗黑", metaColor: "#0e1014", light: false, accent: "#f59e0b", bg: "#07080a", panel: "#0e1014" },
  "light-clean": { label: "极简亮白", short: "亮白", metaColor: "#ffffff", light: true, accent: "#d97706", bg: "#e9eef5", panel: "#ffffff" },
  "paper-warm": { label: "护眼暖白", short: "暖白", metaColor: "#fbf8f2", light: true, accent: "#b45309", bg: "#efe9de", panel: "#fbf8f2" },
  "midnight-cyan": { label: "深蓝终端", short: "深蓝", metaColor: "#0a1220", light: false, accent: "#06b6d4", bg: "#050a14", panel: "#0a1220" },
};
const THEME_DEFAULTS = {
  preset: "dark-amber",
  cnColors: false,
  fontSize: 12,
  customAccent: "",
  customBg: "",
  customPanel: "",
};
const themeState = { ...THEME_DEFAULTS };

const CUSTOM_CSS_VARS = [
  "--accent", "--accent-hi", "--accent-bg", "--accent-border", "--btn-on-accent",
  "--bg", "--panel", "--panel-2", "--panel-3", "--surface-sub", "--card-hover",
  "--topbar-bg", "--overlay-bg", "--chart-bg",
];

function hexToRgb(hex) {
  const m = String(hex || "").trim().match(/^#([0-9a-f]{6})$/i);
  if (!m) return null;
  const n = parseInt(m[1], 16);
  return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
}

function rgbToHex(r, g, b) {
  const clamp = (x) => Math.max(0, Math.min(255, Math.round(x)));
  return `#${[clamp(r), clamp(g), clamp(b)].map((x) => x.toString(16).padStart(2, "0")).join("")}`;
}

function shiftHex(hex, delta) {
  const rgb = hexToRgb(hex);
  if (!rgb) return hex;
  return rgbToHex(rgb.r + delta, rgb.g + delta, rgb.b + delta);
}

function isLightHex(hex) {
  const rgb = hexToRgb(hex);
  if (!rgb) return false;
  return (0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b) > 150;
}

function loadThemeState() {
  try {
    const raw = localStorage.getItem(THEME_STORAGE_KEY);
    if (!raw) return;
    const p = JSON.parse(raw);
    if (!p || typeof p !== "object") return;
    if (p.preset && THEME_PRESET_META[p.preset]) themeState.preset = p.preset;
    themeState.cnColors = Boolean(p.cnColors);
    if ([11, 12, 13].includes(Number(p.fontSize))) themeState.fontSize = Number(p.fontSize);
    if (hexToRgb(p.customAccent)) themeState.customAccent = p.customAccent;
    if (hexToRgb(p.customBg)) themeState.customBg = p.customBg;
    if (hexToRgb(p.customPanel)) themeState.customPanel = p.customPanel;
  } catch (_) {}
}

function saveThemeState() {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, JSON.stringify(themeState));
  } catch (_) {}
}

function syncThemeWorkshopUI() {
  const meta = THEME_PRESET_META[themeState.preset] || THEME_PRESET_META["dark-amber"];
  const effAccent = themeState.customAccent || meta.accent;
  const effBg = themeState.customBg || meta.bg;
  const effPanel = themeState.customPanel || meta.panel;

  document.querySelectorAll("#themePresetGrid .theme-card").forEach((c) => {
    c.classList.toggle("active", c.dataset.themePreset === themeState.preset);
  });
  document.querySelectorAll("#themeColorModeRow .theme-seg-btn").forEach((b) => {
    b.classList.toggle("active", (b.dataset.cnMode === "1") === Boolean(themeState.cnColors));
  });
  document.querySelectorAll("#themeDensityRow .theme-seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.fontSize) === Number(themeState.fontSize));
  });

  if ($("themeCustomAccent")) $("themeCustomAccent").value = effAccent;
  if ($("themeAccentHex")) $("themeAccentHex").textContent = effAccent;
  if ($("themeCustomBg")) $("themeCustomBg").value = effBg;
  if ($("themeBgHex")) $("themeBgHex").textContent = effBg;
  if ($("themeCustomPanel")) $("themeCustomPanel").value = effPanel;
  if ($("themePanelHex")) $("themePanelHex").textContent = effPanel;

  if ($("themeBtn")) {
    $("themeBtn").textContent = `皮肤:${meta.short}`;
  }
}

export function applyThemeState(persist = true) {
  const docEl = document.documentElement;
  const meta = THEME_PRESET_META[themeState.preset] || THEME_PRESET_META["dark-amber"];
  docEl.dataset.theme = themeState.preset;
  if (themeState.cnColors) docEl.dataset.cnColors = "1";
  else delete docEl.dataset.cnColors;
  docEl.style.setProperty("--ui-font-size", `${themeState.fontSize}px`);

  // 先清除历史自定义覆盖变量，保证切换预设时干干净净
  for (const k of CUSTOM_CSS_VARS) docEl.style.removeProperty(k);

  if (themeState.customAccent && hexToRgb(themeState.customAccent)) {
    const ac = themeState.customAccent;
    const rgb = hexToRgb(ac);
    docEl.style.setProperty("--accent", ac);
    docEl.style.setProperty("--accent-hi", isLightHex(ac) ? shiftHex(ac, -18) : shiftHex(ac, 20));
    docEl.style.setProperty("--accent-bg", `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.14)`);
    docEl.style.setProperty("--accent-border", `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.45)`);
    docEl.style.setProperty("--btn-on-accent", isLightHex(ac) ? "#09090b" : "#ffffff");
  }

  if (themeState.customBg && hexToRgb(themeState.customBg)) {
    docEl.style.setProperty("--bg", themeState.customBg);
  }

  if (themeState.customPanel && hexToRgb(themeState.customPanel)) {
    const pn = themeState.customPanel;
    const rgb = hexToRgb(pn);
    const dir = isLightHex(pn) ? -1 : 1;
    docEl.style.setProperty("--panel", pn);
    docEl.style.setProperty("--panel-2", shiftHex(pn, dir * 8));
    docEl.style.setProperty("--panel-3", shiftHex(pn, dir * 16));
    docEl.style.setProperty("--surface-sub", shiftHex(pn, dir * 5));
    docEl.style.setProperty("--card-hover", shiftHex(pn, dir * 12));
    docEl.style.setProperty("--topbar-bg", `linear-gradient(180deg, ${shiftHex(pn, dir * 4)} 0%, ${pn} 100%)`);
    docEl.style.setProperty("--overlay-bg", `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.97)`);
    docEl.style.setProperty("--chart-bg", pn);
  }

  const metaTag = document.querySelector('meta[name="theme-color"]');
  if (metaTag) metaTag.setAttribute("content", themeState.customPanel || meta.metaColor);

  if (persist) saveThemeState();
  syncThemeWorkshopUI();
  hooks.applyChartTheme();
}

export function setThemePreset(presetName, notify = true) {
  if (!THEME_PRESET_META[presetName]) return;
  themeState.preset = presetName;
  themeState.customAccent = "";
  themeState.customBg = "";
  themeState.customPanel = "";
  applyThemeState(true);
  if (notify) toast(`已切换皮肤：${THEME_PRESET_META[presetName].label}`, "ok");
}

export function toggleCnColors(notify = true) {
  themeState.cnColors = !themeState.cnColors;
  applyThemeState(true);
  if (notify) toast(`涨跌配色已切为：${themeState.cnColors ? "亚洲习惯（红涨绿跌）" : "国际习惯（绿涨红跌）"}`, "info");
}

export function resetThemeState(notify = true) {
  Object.assign(themeState, THEME_DEFAULTS);
  applyThemeState(true);
  if (notify) toast("已恢复默认「暗黑工业」皮肤", "ok");
}

export function openThemeModal() {
  syncThemeWorkshopUI();
  $("themeModal")?.classList.remove("hidden");
}

export function bindThemeWorkshop() {
  loadThemeState();
  applyThemeState(false);

  if ($("themeBtn")) $("themeBtn").onclick = openThemeModal;
  if ($("themeClose")) $("themeClose").onclick = () => $("themeModal")?.classList.add("hidden");
  if ($("themeDoneBtn")) $("themeDoneBtn").onclick = () => $("themeModal")?.classList.add("hidden");
  if ($("themeResetBtn")) $("themeResetBtn").onclick = () => resetThemeState(true);
  $("themeModal")?.addEventListener("click", (e) => {
    if (e.target.id === "themeModal") $("themeModal").classList.add("hidden");
  });

  document.querySelectorAll("#themePresetGrid .theme-card").forEach((card) => {
    card.onclick = () => setThemePreset(card.dataset.themePreset, true);
  });

  $("themeCustomAccent")?.addEventListener("input", (e) => {
    themeState.customAccent = e.target.value;
    applyThemeState(true);
  });
  $("themeCustomBg")?.addEventListener("input", (e) => {
    themeState.customBg = e.target.value;
    applyThemeState(true);
  });
  $("themeCustomPanel")?.addEventListener("input", (e) => {
    themeState.customPanel = e.target.value;
    applyThemeState(true);
  });

  document.querySelectorAll("#themeColorModeRow .theme-seg-btn").forEach((btn) => {
    btn.onclick = () => {
      themeState.cnColors = btn.dataset.cnMode === "1";
      applyThemeState(true);
    };
  });
  document.querySelectorAll("#themeDensityRow .theme-seg-btn").forEach((btn) => {
    btn.onclick = () => {
      themeState.fontSize = Number(btn.dataset.fontSize || 12);
      applyThemeState(true);
    };
  });
}

const DOCK_STORAGE_KEY = "ft_dock_layout_v1";
const DOCK_DEFAULTS = {
  tapeSide: "right",    // "left" | "right"
  sidePos: "right",     // "left" | "right"  (盘口+下单列相对 K线 的左右位置)
  bookPos: "top",       // "top" | "bottom"  (L2 盘口相对下单区的上下位置)
  bottomPos: "bottom",  // "top" | "bottom"  (持仓/信号抽屉相对上主区的上下位置)
  tapeW: 396,
  sideW: 304,
  bottomH: 230,
  bookH: 286,
};

const dockState = { ...DOCK_DEFAULTS };
let chartResizeRaf = 0;

function scheduleChartResize() {
  if (chartResizeRaf) return;
  chartResizeRaf = requestAnimationFrame(() => {
    chartResizeRaf = 0;
    hooks.resizeChart();
  });
}

function loadDockState() {
  try {
    const raw = localStorage.getItem(DOCK_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") {
        if (parsed.tapeSide === "left" || parsed.tapeSide === "right") dockState.tapeSide = parsed.tapeSide;
        if (parsed.sidePos === "left" || parsed.sidePos === "right") dockState.sidePos = parsed.sidePos;
        if (parsed.bookPos === "top" || parsed.bookPos === "bottom") dockState.bookPos = parsed.bookPos;
        if (parsed.bottomPos === "top" || parsed.bottomPos === "bottom") dockState.bottomPos = parsed.bottomPos;
        if (Number(parsed.tapeW) >= 250) dockState.tapeW = Math.round(Number(parsed.tapeW));
        if (Number(parsed.sideW) >= 230) dockState.sideW = Math.round(Number(parsed.sideW));
        if (Number(parsed.bottomH) >= 120) dockState.bottomH = Math.round(Number(parsed.bottomH));
        if (Number(parsed.bookH) >= 150) dockState.bookH = Math.round(Number(parsed.bookH));
        return;
      }
    }
    // 兼容旧版单键 ft_tape_width
    const legacyW = Number(localStorage.getItem("ft_tape_width") || 0);
    if (legacyW >= 250 && legacyW <= 720) dockState.tapeW = Math.round(legacyW);
  } catch (_) {}
}

function saveDockState() {
  try {
    localStorage.setItem(DOCK_STORAGE_KEY, JSON.stringify(dockState));
    localStorage.setItem("ft_tape_width", String(dockState.tapeW));
  } catch (_) {}
}

export function applyDockState(persist = true) {
  const root = $("workspaceRoot");
  const docEl = document.documentElement;
  const maxTape = Math.max(320, Math.min(720, Math.round(window.innerWidth * 0.56)));
  dockState.tapeW = Math.max(250, Math.min(maxTape, dockState.tapeW));
  dockState.sideW = Math.max(230, Math.min(520, dockState.sideW));
  dockState.bottomH = Math.max(120, Math.min(560, dockState.bottomH));
  dockState.bookH = Math.max(150, Math.min(480, dockState.bookH));

  docEl.style.setProperty("--tape-width", `${dockState.tapeW}px`);
  docEl.style.setProperty("--side-width", `${dockState.sideW}px`);
  docEl.style.setProperty("--bottom-height", `${dockState.bottomH}px`);
  docEl.style.setProperty("--book-height", `${dockState.bookH}px`);

  if (root) {
    root.dataset.tapeSide = dockState.tapeSide;
    root.dataset.sidePos = dockState.sidePos;
    root.dataset.bookPos = dockState.bookPos;
    root.dataset.bottomPos = dockState.bottomPos;
  }

  const swapTitle = dockState.tapeSide === "right" ? "快讯当前在右侧，点击切至左侧" : "快讯当前在左侧，点击切至右侧";
  if ($("swapTapeBtn")) $("swapTapeBtn").title = swapTitle;
  if ($("tapeSideBtn")) {
    $("tapeSideBtn").title = swapTitle;
    $("tapeSideBtn").textContent = dockState.tapeSide === "right" ? "←左" : "右→";
  }

  if (persist) saveDockState();
  scheduleChartResize();
}

export function toggleTapeSide(notify = true) {
  dockState.tapeSide = dockState.tapeSide === "right" ? "left" : "right";
  applyDockState(true);
  if (notify) toast(`快讯磁带流已切至工作台${dockState.tapeSide === "left" ? "左侧" : "右侧"}`, "info");
}

export function toggleSidePos(notify = true) {
  dockState.sidePos = dockState.sidePos === "right" ? "left" : "right";
  applyDockState(true);
  if (notify) toast(`K线与盘口/下单栏已左右互换`, "info");
}

export function toggleBookPos(notify = true) {
  dockState.bookPos = dockState.bookPos === "top" ? "bottom" : "top";
  applyDockState(true);
  if (notify) toast(`L2 盘口与极速下单区已上下互换`, "info");
}

export function toggleBottomPos(notify = true) {
  dockState.bottomPos = dockState.bottomPos === "bottom" ? "top" : "bottom";
  applyDockState(true);
  if (notify) toast(`持仓/信号抽屉已移至${dockState.bottomPos === "top" ? "顶部" : "底部"}`, "info");
}

export function resetFullLayout(notify = true) {
  Object.assign(dockState, DOCK_DEFAULTS);
  applyLayoutMode("tape", true, false);
  applyDockState(true);
  if (notify) toast("已重置全部模块位置与宽高", "ok");
}

export function applyLayoutMode(mode, persist = true, applyPresetWidths = false) {
  const m = ["tape", "chart", "focus"].includes(mode) ? mode : "tape";
  state.layoutMode = m;
  const root = $("workspaceRoot");
  if (root) root.dataset.layout = m;
  document.querySelectorAll("#layoutSwitch .lay-btn[data-layout]").forEach((b) => {
    b.classList.toggle("active", b.dataset.layout === m);
  });
  // 点击“打板/图表”预设按钮时给一个舒适初始宽度，但绝不锁死，随时可继续自由拖动
  if (applyPresetWidths) {
    if (m === "chart") dockState.tapeW = 310;
    else if (m === "tape") dockState.tapeW = 408;
    applyDockState(persist);
  }
  if (persist) localStorage.setItem("ft_layout", m);
  scheduleChartResize();
}

export function switchRightTab(name) {
  document.querySelectorAll("#rightTabs .tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.rtab === name));
  document.querySelectorAll(".rtab-pane").forEach((p) => p.classList.toggle("active", p.id === `rp-${name}`));
}

export function syncMobileNav(mpane) {
  document.querySelectorAll("#mobileNav .mnav-btn").forEach((b) => b.classList.toggle("active", b.dataset.mpane === mpane));
}

export function openSettingsModal() {
  const s = state.settings;
  $("cfgTradeMode").value = s.trade_mode || "paper";
  $("cfgMaxLossPct").value = s.daily_max_loss_pct ?? 3.0;
  const qa = s.quick_amounts || [200, 500, 1000, 2500];
  ["cfgQa0", "cfgQa1", "cfgQa2", "cfgQa3"].forEach((id, i) => { $(id).value = qa[i] ?? ""; });
  $("cfgAuthPw").value = "";
  $("cfgTgToken").value = "";
  $("cfgTgChatId").value = s.tg_chat_id || "";
  $("cfgTgMinScore").value = s.tg_min_score ?? 80;
  $("cfgSecStatus").textContent = `密码锁: ${s.auth_enabled ? "已开启" : "未开启"} | TG推送: ${s.tg_configured ? "已配置" : "未配置"}`;
  $("cfgOkxKey").value = "";
  $("cfgOkxSecret").value = "";
  $("cfgOkxPass").value = "";
  $("cfgOkxSim").checked = s.okx_simulated !== false;
  $("cfgOkxStatus").textContent = s.okx_configured ? `状态：已配置 (${s.okx_api_key_masked})` : "状态：未配置";
  if ($("cfgBnKey")) $("cfgBnKey").value = "";
  if ($("cfgBnSecret")) $("cfgBnSecret").value = "";
  if ($("cfgBnTestnet")) $("cfgBnTestnet").checked = s.binance_testnet !== false;
  if ($("cfgBnFapiUrl")) $("cfgBnFapiUrl").value = s.binance_fapi_url || "https://fapi.binance.com";
  if ($("cfgBnStatus")) {
    $("cfgBnStatus").textContent = s.binance_configured
      ? `状态：已配置 (${s.binance_api_key_masked}) · ${s.binance_testnet !== false ? "测试网" : "主网"}`
      : "状态：未配置（仅开读取+交易权限，关闭提币并绑定 IP）";
  }
  $("cfgHlAddr").value = s.hl_wallet_address || "";
  $("cfgHlAgentPk").value = "";
  $("cfgHlStatus").textContent = `SDK: ${s.hl_sdk_available ? "已就绪" : "未安装"} | Agent Key: ${s.hl_agent_configured ? s.hl_agent_masked : "未配置"}`;
  $("cfgLlmUrl").value = s.llm_base_url || "";
  $("cfgLlmModel").value = s.llm_model || "";
  $("cfgLlmKey").value = "";
  $("cfgPolyAlertPp").value = s.poly_alert_pp ?? 4.0;
  if ($("cfgExcludePolyChk")) $("cfgExcludePolyChk").checked = Boolean(state.excludePoly);
  if ($("cfgMaxSlipBps")) $("cfgMaxSlipBps").value = s.max_slippage_bps ?? 25.0;
  if ($("cfgTiltGuardChk")) $("cfgTiltGuardChk").checked = Boolean(state.tilt_guard_enabled);
  $("cfgLlmStatus").textContent = s.llm_configured ? `已配置：${s.llm_model} (${s.llm_api_key_masked})` : "未配置时默认使用毫秒级辟谣感知本地规则引擎（$0）";
  $("llmTestMsg").classList.add("hidden");
  $("settingsModal").classList.remove("hidden");
}

function buildCommandItems(query) {
  const q = (query || "").trim().toLowerCase();
  const cmds = [
    { kind: "THEME", title: "皮肤 -> 极简亮白模式", sub: "白天高对比纯白清爽主题 + 亮白 K 线", kw: "theme light white 亮白 浅色 日间 皮肤", run: () => setThemePreset("light-clean", true) },
    { kind: "THEME", title: "皮肤 -> 护眼暖白模式", sub: "柔和暖白低蓝光，长时复盘护眼", kw: "theme warm paper 暖白 护眼 浅色 皮肤", run: () => setThemePreset("paper-warm", true) },
    { kind: "THEME", title: "皮肤 -> 暗黑工业模式", sub: "深石墨黑 + 琥珀金（默认）", kw: "theme dark black 暗黑 夜间 皮肤", run: () => setThemePreset("dark-amber", true) },
    { kind: "THEME", title: "皮肤 -> 深蓝终端模式", sub: "极客深海蓝 + 电光青", kw: "theme midnight blue cyan 深蓝 皮肤", run: () => setThemePreset("midnight-cyan", true) },
    { kind: "THEME", title: `切换涨跌色 -> ${themeState.cnColors ? "国际绿涨红跌" : "亚洲红涨绿跌"}`, sub: "同步切换 K 线蜡烛、盘口与下单按钮配色", kw: "color 红涨绿跌 绿涨红跌 涨跌 皮肤", run: () => toggleCnColors(true) },
    { kind: "THEME", title: "打开自定义皮肤工坊", sub: "自由调色盘、亮白/暗黑与字号密度", kw: "theme custom color 自定义 皮肤 配色", run: () => openThemeModal() },
    { kind: "LAYOUT", title: `快讯磁带流移至${dockState.tapeSide === "right" ? "左侧" : "右侧"}`, sub: "左右互换快讯流与主交易区", kw: "tape left right 左 右 换位 新闻 快讯 布局", run: () => toggleTapeSide(true) },
    { kind: "LAYOUT", title: "K线与盘口/下单栏左右互换", sub: "自定义盘口与执行台左右方位", kw: "side chart book left right 盘口 下单 左 右 换位", run: () => toggleSidePos(true) },
    { kind: "LAYOUT", title: "L2 盘口与极速下单上下互换", sub: "下单台置顶或盘口置顶", kw: "book trade top bottom 上 下 盘口 下单 换位", run: () => toggleBookPos(true) },
    { kind: "LAYOUT", title: "持仓/信号抽屉上下互换", sub: "底部抽屉置顶或置底", kw: "bottom positions top 上 下 持仓 抽屉 换位", run: () => toggleBottomPos(true) },
    { kind: "LAYOUT", title: "重置全部模块位置与宽高", sub: "恢复默认黄金比例布局", kw: "reset 布局 重置 恢复 默认", run: () => resetFullLayout(true) },
    { kind: "LAYOUT", title: "切换到「打板模式」", sub: "宽磁带流 + K线与执行台紧邻", kw: "tape 打板 布局", run: () => applyLayoutMode("tape", true, true) },
    { kind: "LAYOUT", title: "切换到「图表深度模式」", sub: "宽 K 线画布 + 紧凑磁带栏（仍可自由拖动）", kw: "chart 图表 布局", run: () => applyLayoutMode("chart", true, true) },
    { kind: "LAYOUT", title: "切换到「专注模式」", sub: "隐藏底部抽屉，释放全屏纵深", kw: "focus 专注 全屏 布局", run: () => applyLayoutMode("focus", true, false) },
    { kind: "VENUE", title: "切换频道 -> Hyperliquid (含 xyz 美股永续)", sub: "链上永续高频盘口 + HIP-3 美股", kw: "hl hyperliquid xyz 交易所", run: () => hooks.switchMarket("hyperliquid", state.coin, state.interval) },
    { kind: "VENUE", title: "切换频道 -> OKX 永续", sub: "OKX V5 永续合约", kw: "okx 交易所", run: () => hooks.switchMarket("okx", state.coin, state.interval) },
    { kind: "VENUE", title: "切换频道 -> Binance U本位永续 (BN永续)", sub: "全量加密 + NVDA/TSLA/SPY 美股永续", kw: "bn binance perp futures 币安 永续", run: () => hooks.switchMarket("binance_perp", state.coin, state.interval) },
    { kind: "VENUE", title: "切换频道 -> Binance 现货 (BN现货)", sub: "1x 现货 + 股票代币", kw: "bn binance spot 币安 现货", run: () => hooks.switchMarket("binance_spot", state.coin, state.interval) },
    { kind: "VENUE", title: "切换频道 -> 美股 (US Equities)", sub: "免 Key 盘前/盘中/盘后 + 一键调取 BN/HL 永续", kw: "us stock equities 美股 nvda tsla spy qqq", run: () => hooks.switchMarket("us_stock", state.coin, state.interval) },
    { kind: "ACTION", title: "打开聪明钱雷达 -> 监控池 & 异动", sub: "HL 自动 Top 5 + 自选大户异动流", kw: "smart money whale hl 聪明钱 大户 监控", run: () => hooks.openSmartMoneyTab("watch") },
    { kind: "ACTION", title: "打开聪明钱雷达 -> HL 全网盈利榜", sub: "过滤做市商，一键透视与关注", kw: "smart money leaderboard 盈利榜 榜单 hl", run: () => hooks.openSmartMoneyTab("lb") },
    { kind: "ACTION", title: "打开跨所实盘 -> 带单查询 / 自定义对手盘", sub: "原生 Binance/OKX 公开带单直连与可选兼容聚合源", kw: "compare copy trade leader 跨所 带单 对手盘", run: () => hooks.openSmartMoneyTab("compare") },
    { kind: "ACTION", title: "打开终端设置", sub: "风控 / API Key / AI 模型 / 推送", kw: "settings 设置 配置 ai key", run: () => openSettingsModal() },
    { kind: "ACTION", title: `${state.soundEnabled ? "静音" : "开启"} 声音提醒`, sub: "高分快讯与成交通知音效", kw: "sound 声音 静音", run: () => $("soundToggle")?.click() },
    { kind: "ACTION", title: `一键全平当前币种 (${state.coin})`, sub: "市价 100% 平仓", kw: "close 平仓 全平", run: () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "x" })) },
    { kind: "ACTION", title: `一键推保本 (${state.coin})`, sub: "止损移至开仓成本价", kw: "be breakeven 保本", run: () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "b" })) },
  ];
  for (const iv of ["1m", "5m", "15m", "1h", "4h", "1d"]) {
    cmds.push({ kind: "TF", title: `切换 K 线周期 -> ${iv}`, sub: `${state.coin} ${iv}`, kw: `tf 周期 ${iv}`, run: () => hooks.switchMarket(state.venue, state.coin, iv) });
  }
  const coinMatches = (state.markets || [])
    .filter((m) => !q || String(m.coin || "").toLowerCase().includes(q))
    .slice(0, q ? 12 : 6)
    .map((m) => ({
      kind: "COIN",
      title: `${m.coin}  $${fmtPrice(m.price)}`,
      sub: `24h ${Number(m.change_24h_pct || 0) >= 0 ? "+" : ""}${Number(m.change_24h_pct || 0).toFixed(2)}% · 额 ${fmtUsd(m.volume_24h_usd || m.volume_24h || 0)}`,
      kw: String(m.coin || "").toLowerCase(),
      run: () => hooks.switchMarket(state.venue, m.coin, state.interval),
    }));
  const filteredCmds = q
    ? cmds.filter((c) => `${c.title} ${c.sub} ${c.kw}`.toLowerCase().includes(q))
    : cmds.slice(0, 8);
  return [...coinMatches, ...filteredCmds];
}

export function renderCmdPalette(query = "") {
  const list = $("cmdPaletteList");
  if (!list) return;
  state.cmdResults = buildCommandItems(query);
  state.cmdActiveIdx = 0;
  if (!state.cmdResults.length) {
    list.innerHTML = `<div class="empty-state">无匹配币种或指令</div>`;
    return;
  }
  list.innerHTML = state.cmdResults.map((it, idx) => `
    <div class="cmd-item ${idx === 0 ? "active" : ""}" data-cidx="${idx}">
      <div class="cmd-item-left">
        <span class="cmd-kind mono">${escapeHtml(it.kind)}</span>
        <span class="cmd-title mono">${escapeHtml(it.title)}</span>
      </div>
      <span class="cmd-sub mono">${escapeHtml(it.sub)}</span>
    </div>
  `).join("");
  list.querySelectorAll(".cmd-item").forEach((el) => {
    el.onclick = () => {
      const item = state.cmdResults[Number(el.dataset.cidx)];
      $("cmdPaletteModal")?.classList.add("hidden");
      if (item) item.run();
    };
  });
}

export function openCmdPalette() {
  const modal = $("cmdPaletteModal");
  const input = $("cmdPaletteInput");
  if (!modal || !input) return;
  modal.classList.remove("hidden");
  input.value = "";
  renderCmdPalette("");
  setTimeout(() => input.focus(), 20);
}

/** 统一 Pointer Capture 抗失焦拖拽器（滑过 canvas / 移出元素永不中断，60fps 跟手缩放）。 */
function bindPaneResizer(el, { axis, onDrag, onReset }) {
  if (!el) return;
  let activePointerId = null;

  el.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    activePointerId = e.pointerId;
    try { el.setPointerCapture(e.pointerId); } catch (_) {}
    el.classList.add("dragging");
    document.body.classList.add("is-resizing-layout");
    document.body.style.cursor = axis === "x" ? "col-resize" : "row-resize";
  });

  el.addEventListener("pointermove", (e) => {
    if (activePointerId !== e.pointerId) return;
    onDrag(e);
    scheduleChartResize();
  });

  const endDrag = (e) => {
    if (activePointerId !== e.pointerId) return;
    activePointerId = null;
    try { el.releasePointerCapture(e.pointerId); } catch (_) {}
    el.classList.remove("dragging");
    document.body.classList.remove("is-resizing-layout");
    document.body.style.cursor = "";
    saveDockState();
    scheduleChartResize();
  };

  el.addEventListener("pointerup", endDrag);
  el.addEventListener("pointercancel", endDrag);
  el.addEventListener("dblclick", () => {
    onReset();
    applyDockState(true);
  });
}

/** 原生 HTML5 跨模块拖拽换位引擎（按住任意模块 ⋮⋮ 握把拖至目标模块释放即互换位置）。 */
function bindDockDragAndDrop() {
  let dragSource = "";

  const clearHighlights = () => {
    document.querySelectorAll("[data-dock]").forEach((el) => {
      el.classList.remove("dock-dragging", "dock-drop-target");
    });
  };

  document.querySelectorAll("[data-drag-dock]").forEach((grip) => {
    grip.addEventListener("dragstart", (e) => {
      dragSource = grip.dataset.dragDock || "";
      if (!dragSource) return;
      const srcPanel = document.querySelector(`[data-dock="${dragSource}"]`);
      if (srcPanel) srcPanel.classList.add("dock-dragging");
      try {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", dragSource);
      } catch (_) {}
    });

    grip.addEventListener("dragend", () => {
      dragSource = "";
      clearHighlights();
    });
  });

  document.querySelectorAll("[data-dock]").forEach((targetEl) => {
    const targetName = targetEl.dataset.dock || "";
    targetEl.addEventListener("dragover", (e) => {
      if (!dragSource || dragSource === targetName) return;
      e.preventDefault();
      try { e.dataTransfer.dropEffect = "move"; } catch (_) {}
      targetEl.classList.add("dock-drop-target");
    });

    targetEl.addEventListener("dragleave", (e) => {
      if (!targetEl.contains(e.relatedTarget)) {
        targetEl.classList.remove("dock-drop-target");
      }
    });

    targetEl.addEventListener("drop", (e) => {
      if (!dragSource || dragSource === targetName) return;
      e.preventDefault();
      const src = dragSource;
      const dst = targetName;
      dragSource = "";
      clearHighlights();

      // 直观跨模块换位映射：
      if (src === "tape" || dst === "tape") {
        toggleTapeSide(true);
      } else if ((src === "book" && dst === "trade") || (src === "trade" && dst === "book")) {
        toggleBookPos(true);
      } else if (src === "bottom" || dst === "bottom") {
        toggleBottomPos(true);
      } else if (src === "chart" || dst === "chart") {
        toggleSidePos(true);
      }
    });
  });
}

export function bindLayoutAndPalette() {
  loadDockState();
  applyLayoutMode(state.layoutMode, false, false);
  applyDockState(false);

  document.querySelectorAll("#layoutSwitch .lay-btn[data-layout]").forEach((btn) => {
    btn.onclick = () => applyLayoutMode(btn.dataset.layout, true, true);
  });

  if ($("swapTapeBtn")) $("swapTapeBtn").onclick = () => toggleTapeSide(true);
  if ($("tapeSideBtn")) $("tapeSideBtn").onclick = () => toggleTapeSide(true);
  if ($("resetLayoutBtn")) $("resetLayoutBtn").onclick = () => resetFullLayout(true);

  // 1) 快讯磁带流 ↔ 主交易区（左右无极缩放，自动适配快讯在左或在右）
  bindPaneResizer($("tapeResizer"), {
    axis: "x",
    onDrag: (e) => {
      const wsRect = $("workspaceRoot")?.getBoundingClientRect();
      if (!wsRect) return;
      const rawW = dockState.tapeSide === "right" ? (wsRect.right - e.clientX) : (e.clientX - wsRect.left);
      const maxW = Math.max(320, Math.min(720, Math.round(wsRect.width * 0.56)));
      dockState.tapeW = Math.max(250, Math.min(maxW, Math.round(rawW)));
      document.documentElement.style.setProperty("--tape-width", `${dockState.tapeW}px`);
    },
    onReset: () => { dockState.tapeW = DOCK_DEFAULTS.tapeW; },
  });

  // 2) K线画布 ↔ L2 盘口/下单列（左右无极缩放，自动适配盘口在左或在右）
  bindPaneResizer($("sideResizer"), {
    axis: "x",
    onDrag: (e) => {
      const topRect = $("deckTop")?.getBoundingClientRect();
      if (!topRect) return;
      const rawW = dockState.sidePos === "right" ? (topRect.right - e.clientX) : (e.clientX - topRect.left);
      const maxW = Math.max(260, Math.min(520, Math.round(topRect.width * 0.56)));
      dockState.sideW = Math.max(230, Math.min(maxW, Math.round(rawW)));
      document.documentElement.style.setProperty("--side-width", `${dockState.sideW}px`);
    },
    onReset: () => { dockState.sideW = DOCK_DEFAULTS.sideW; },
  });

  // 3) 上主区 ↔ 底部持仓/复盘/信号抽屉（上下无极缩放，自动适配抽屉在顶或在底）
  bindPaneResizer($("bottomResizer"), {
    axis: "y",
    onDrag: (e) => {
      const deckRect = $("executionDeck")?.getBoundingClientRect();
      if (!deckRect) return;
      const rawH = dockState.bottomPos === "bottom" ? (deckRect.bottom - e.clientY) : (e.clientY - deckRect.top);
      const maxH = Math.max(180, Math.min(560, Math.round(deckRect.height * 0.65)));
      dockState.bottomH = Math.max(120, Math.min(maxH, Math.round(rawH)));
      document.documentElement.style.setProperty("--bottom-height", `${dockState.bottomH}px`);
    },
    onReset: () => { dockState.bottomH = DOCK_DEFAULTS.bottomH; },
  });

  // 4) L2 盘口 ↔ 极速下单/AI 面板（上下无极缩放，自动适配盘口在顶或在底）
  bindPaneResizer($("bookResizer"), {
    axis: "y",
    onDrag: (e) => {
      const sideRect = $("execSide")?.getBoundingClientRect();
      if (!sideRect) return;
      const rawH = dockState.bookPos === "top" ? (e.clientY - sideRect.top) : (sideRect.bottom - e.clientY);
      const maxH = Math.max(180, Math.min(480, Math.round(sideRect.height - 160)));
      dockState.bookH = Math.max(150, Math.min(maxH, Math.round(rawH)));
      document.documentElement.style.setProperty("--book-height", `${dockState.bookH}px`);
    },
    onReset: () => { dockState.bookH = DOCK_DEFAULTS.bookH; },
  });

  // 绑定跨模块自由拖拽换位
  bindDockDragAndDrop();

  // 监听 K线舞台尺寸变化，任意拖拽缩放过程 60fps 实时自适应重绘
  const stage = $("chartStage");
  if (stage && typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => scheduleChartResize());
    ro.observe(stage);
  }
  window.addEventListener("resize", () => applyDockState(false));

  if ($("cmdPaletteBtn")) $("cmdPaletteBtn").onclick = openCmdPalette;
  $("cmdPaletteModal")?.addEventListener("click", (e) => {
    if (e.target.id === "cmdPaletteModal") $("cmdPaletteModal").classList.add("hidden");
  });
  $("cmdPaletteInput")?.addEventListener("input", (e) => renderCmdPalette(e.target.value));
  $("cmdPaletteInput")?.addEventListener("keydown", (e) => {
    if (!state.cmdResults.length) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const dir = e.key === "ArrowDown" ? 1 : -1;
      state.cmdActiveIdx = (state.cmdActiveIdx + dir + state.cmdResults.length) % state.cmdResults.length;
      $("cmdPaletteList")?.querySelectorAll(".cmd-item").forEach((el, i) => el.classList.toggle("active", i === state.cmdActiveIdx));
      $("cmdPaletteList")?.querySelector(".cmd-item.active")?.scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter") {
      e.preventDefault();
      const chosen = state.cmdResults[state.cmdActiveIdx];
      $("cmdPaletteModal")?.classList.add("hidden");
      if (chosen) chosen.run();
    }
  });
}
