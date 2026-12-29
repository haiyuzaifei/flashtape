/* FlashTape V5 ES Module — 聪明钱雷达、HL盈利榜、4维单地址透视、熬鹰×欧阳对手盘与原生带单查询 */

import {
  $,
  api,
  escapeHtml,
  fmtPrice,
  fmtRelTime,
  fmtUsd,
  hooks,
  state,
  toast,
  withPendingBtn,
} from "./store.js?v=5.6";

let activeSubTab = "watch";
let lbLoaded = false;
let compareLoaded = false;
let lastCompareData = null;
let lastProfileData = null;
let lastWatchlistData = null;
let watchSetLower = new Set();

function shortAddr(addr) {
  const s = String(addr || "").trim();
  return s.length > 12 ? `${s.slice(0, 6)}...${s.slice(-4)}` : s;
}

function resolveCoinVenue(coin) {
  const c = String(coin || "BTC").trim();
  if (c.toLowerCase().startsWith("xyz:")) return "hyperliquid";
  return state.venue === "us_stock" ? "binance_perp" : state.venue;
}

export function syncExcludeSmUI() {
  const btn = $("excludeSmBtn");
  if (!btn) return;
  btn.classList.toggle("active", Boolean(state.excludeSmartMoney));
  btn.textContent = state.excludeSmartMoney ? "已禁聪明钱" : "不含聪明钱";
}

export function renderCoinSpotlight(overlay) {
  if (overlay) state.smartMoneyOverlay = overlay;
  const ov = state.smartMoneyOverlay;
  const box = $("smCoinSpotlight");
  if (!box) return;

  if (!ov || !Number(ov.holders_count || 0)) {
    box.innerHTML = `
      <span class="sm-spot-coin mono">${escapeHtml(state.coin)}</span>
      <span class="muted">当前币种在监控池 / 对手盘中暂无公开持仓记录</span>
      <button type="button" class="row-btn" id="smSpotRefreshBtn">刷新叠加线</button>
    `;
    const btn = $("smSpotRefreshBtn");
    if (btn) btn.onclick = () => refreshCoinOverlay(state.coin, true);
    return;
  }

  const lPct = Number(ov.long_pct || 50);
  const sPct = Number(ov.short_pct || 50);
  const lAvg = ov.long_avg_entry ? `$${fmtPrice(ov.long_avg_entry)}` : "--";
  const sAvg = ov.short_avg_entry ? `$${fmtPrice(ov.short_avg_entry)}` : "--";
  const liqTxt = ov.nearest_liq_price ? `最近强平 $${fmtPrice(ov.nearest_liq_price)}` : "";
  const holderBadges = (ov.holders || []).slice(0, 4).map((h) => {
    const cls = h.side === "LONG" ? "bull" : "bear";
    const dir = h.side === "LONG" ? "多" : "空";
    return `<span class="sm-spot-pill ${cls} mono" title="${escapeHtml(h.source)} · 均价 $${fmtPrice(h.entry_price)}">${escapeHtml(h.trader)} ${dir}${fmtUsd(h.notional_usd)}</span>`;
  }).join("");

  box.innerHTML = `
    <span class="sm-spot-coin mono">${escapeHtml(ov.coin || state.coin)} 聪明钱 (${ov.holders_count})</span>
    <span class="green mono">多 ${fmtUsd(ov.long_notional_usd)} (${lPct.toFixed(0)}% · 均${lAvg})</span>
    <span class="sm-spot-bar" title="监控大户与对手盘多空名义比例">
      <span class="sm-spot-long" style="width:${Math.max(4, Math.min(96, lPct)).toFixed(1)}%"></span>
    </span>
    <span class="red mono">空 ${fmtUsd(ov.short_notional_usd)} (${sPct.toFixed(0)}% · 均${sAvg})</span>
    ${liqTxt ? `<span class="amber mono">${escapeHtml(liqTxt)}</span>` : ""}
    <span class="sm-spot-holders">${holderBadges}</span>
    <button type="button" class="row-btn" id="smSpotRefreshBtn">刷线</button>
  `;
  const btn = $("smSpotRefreshBtn");
  if (btn) btn.onclick = () => refreshCoinOverlay(state.coin, true);
}

export async function refreshCoinOverlay(coin = state.coin, notify = false) {
  try {
    const focus = state.smFocusAddress ? `&focus_address=${encodeURIComponent(state.smFocusAddress)}` : "";
    const ov = await api(`/api/smart-money/coin-overlay?coin=${encodeURIComponent(coin)}${focus}`);
    state.smartMoneyOverlay = ov;
    renderCoinSpotlight(ov);
    hooks.renderSmartMoneyLines();
    if (notify) toast(`已同步 ${coin} 聪明钱均价/强平叠加线 (${(ov.lines || []).length} 条)`, "info");
  } catch (_) {}
}

export function onSmartMoneyAlert(ev) {
  if (!ev) return;
  const badge = $("smBadge");
  if (badge) {
    const cur = parseInt(badge.textContent || "0", 10) || 0;
    badge.textContent = String(cur + 1);
  }
  if (lastWatchlistData) {
    lastWatchlistData.recent_alerts = [ev, ...(lastWatchlistData.recent_alerts || [])].slice(0, 30);
    renderWatchlistView(lastWatchlistData);
  }
  if (String(ev.coin || "").toUpperCase() === String(state.coin || "").toUpperCase()) {
    refreshCoinOverlay(state.coin, false);
  }
}

export function switchSmSubTab(tabName) {
  activeSubTab = tabName;
  document.querySelectorAll("#smSubTabs .sm-sub-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.smtab === tabName);
  });
  document.querySelectorAll("#pane-wallet .sm-sub-pane").forEach((p) => {
    p.classList.toggle("active", p.id === `sm-pane-${tabName}`);
  });
  if (tabName === "watch") loadWatchlist();
  else if (tabName === "lb" && !lbLoaded) loadLeaderboard(false);
  else if (tabName === "compare" && !compareLoaded) loadCompare(false);
}

export function openSmartMoneyTab(subTab = "watch") {
  const walletBtn = document.querySelector('#bottomTabs .tab-btn[data-tab="wallet"]');
  if (walletBtn) walletBtn.click();
  switchSmSubTab(subTab);
}

export async function refreshSmartMoneyTab() {
  refreshCoinOverlay(state.coin, false);
  if (activeSubTab === "watch") await loadWatchlist();
  else if (activeSubTab === "lb") await loadLeaderboard(false);
  else if (activeSubTab === "compare") await loadCompare(false);
}

// =========================================================================
// 子页 1：自动 Top + 自选监控池 & 实时异动
// =========================================================================

function renderWatchlistView(data) {
  if (!data) return;
  lastWatchlistData = data;
  const items = data.items || [];
  watchSetLower = new Set(items.map((x) => String(x.address || "").toLowerCase()));
  const alerts = data.recent_alerts || [];

  const badge = $("smBadge");
  if (badge) badge.textContent = String(alerts.length > 0 ? alerts.length : items.length);

  if ($("smAutoTopChk")) $("smAutoTopChk").checked = data.auto_follow_top !== false;
  if ($("smAutoTopNum")) $("smAutoTopNum").value = String(data.auto_top_count ?? 5);
  if ($("smAlertMinUsd")) $("smAlertMinUsd").value = String(Math.round(Number(data.alert_min_usd || 25000)));
  if ($("smCustomCompareUrl") && !$("smCustomCompareUrl").matches(":focus")) {
    $("smCustomCompareUrl").value = data.custom_compare_url || "";
  }

  const body = $("smWatchBody");
  if (body) {
    if (!items.length) {
      body.innerHTML = `<tr><td colspan="6" class="empty-cell">暂无监控大户，请开启「自动追踪 Top」或在上方输入 0x 地址添加</td></tr>`;
    } else {
      body.innerHTML = items.map((it) => {
        const posPreview = (it.positions || []).slice(0, 3).map((p) => {
          const cls = p.side === "LONG" ? "bull" : "bear";
          return `<span class="badge ${cls} mono sm-pos-chip" data-sm-coin="${escapeHtml(p.coin)}" title="点击切图">${escapeHtml(p.coin)} ${p.side === "LONG" ? "多" : "空"}${fmtUsd(p.notional_usd || p.position_value_usd)}</span>`;
        }).join(" ");
        const typeBadge = it.auto
          ? `<span class="sm-tag auto mono">AUTO</span>`
          : `<span class="sm-tag manual mono">自选</span>`;
        return `<tr>
          <td>
            <div class="sm-trader-cell">
              ${typeBadge}
              <strong>${escapeHtml(it.label)}</strong>
              <span class="muted mono" style="font-size:10px">${escapeHtml(shortAddr(it.address))}</span>
            </div>
          </td>
          <td class="num mono">${fmtUsd(it.account_value || 0)}</td>
          <td class="num mono">${fmtUsd(it.total_notional_usd || 0)}</td>
          <td class="num mono">${it.position_count || 0} / <span class="amber">${it.trigger_order_count || 0}</span></td>
          <td>${posPreview || '<span class="muted">空仓/加载中</span>'}</td>
          <td class="actions-col">
            <button type="button" class="row-btn" data-wact="inspect" data-addr="${escapeHtml(it.address)}">透视</button>
            <button type="button" class="row-btn" data-wact="pin" data-addr="${escapeHtml(it.address)}">叠线</button>
            ${it.auto ? "" : `<button type="button" class="row-btn danger" data-wact="del" data-addr="${escapeHtml(it.address)}">移除</button>`}
          </td>
        </tr>`;
      }).join("");
    }
  }

  const alertBody = $("smAlertsBody");
  if (alertBody) {
    if (!alerts.length) {
      alertBody.innerHTML = `<tr><td colspan="5" class="empty-cell">后台每 25 秒自动差分扫描监控池与对手盘仓位，有大额开/加/反手/全平将实时推送至此处与右侧 Live Tape</td></tr>`;
    } else {
      alertBody.innerHTML = alerts.slice(0, 20).map((a) => {
        const isBull = (a.action === "CLOSE" ? a.side !== "LONG" : a.side === "LONG");
        return `<tr>
          <td class="mono muted">${fmtRelTime(a.time_ms)}</td>
          <td><span class="sm-tag mono">${escapeHtml(a.source || "SM")}</span> ${escapeHtml(a.trader)}</td>
          <td><span class="badge ${isBull ? "bull" : "bear"} mono">${escapeHtml(a.action_cn || a.action)} ${a.side === "LONG" ? "多" : "空"}</span></td>
          <td class="mono"><button type="button" class="link-btn mono" data-sm-coin="${escapeHtml(a.coin)}"><strong>${escapeHtml(a.coin)}</strong></button></td>
          <td class="num mono">${fmtUsd(Math.abs(Number(a.notional_usd || a.delta_usd || 0)))}</td>
        </tr>`;
      }).join("");
    }
  }
}

export async function loadWatchlist() {
  try {
    const data = await api("/api/smart-money/watchlist");
    renderWatchlistView(data);
  } catch (e) {
    toast(`加载监控池失败：${e.message}`, "err");
  }
}

async function saveWatchConfig() {
  try {
    const payload = {
      auto_follow_top: Boolean($("smAutoTopChk")?.checked),
      auto_top_count: Number($("smAutoTopNum")?.value || 5),
      alert_min_usd: Number($("smAlertMinUsd")?.value || 25000),
    };
    const data = await api("/api/smart-money/config", { method: "POST", body: JSON.stringify(payload) });
    renderWatchlistView(data);
    refreshCoinOverlay(state.coin, false);
    toast("聪明钱自动追踪配置已保存", "ok");
  } catch (e) {
    toast(`保存失败：${e.message}`, "err");
  }
}

async function addWatch(address, label = "") {
  try {
    const data = await api("/api/smart-money/watchlist", {
      method: "POST",
      body: JSON.stringify({ address, label }),
    });
    renderWatchlistView(data);
    toast(`已加入聪明钱监控池：${label || shortAddr(address)}`, "ok");
    if (lbLoaded) loadLeaderboard(false);
    setTimeout(() => refreshCoinOverlay(state.coin, false), 1500);
  } catch (e) {
    toast(e.message, "err");
  }
}

async function removeWatch(address) {
  try {
    const data = await api(`/api/smart-money/watchlist?address=${encodeURIComponent(address)}`, { method: "DELETE" });
    renderWatchlistView(data);
    refreshCoinOverlay(state.coin, false);
    toast("已从自选监控池移除", "info");
    if (lbLoaded) loadLeaderboard(false);
  } catch (e) {
    toast(e.message, "err");
  }
}

// =========================================================================
// 子页 2：HL 全网盈利榜（Top 150 精简裁剪 + 做市过滤）
// =========================================================================

export async function loadLeaderboard(force = false) {
  const body = $("smLbBody");
  if (body && !lbLoaded) {
    body.innerHTML = `<tr><td colspan="8" class="empty-cell">正在拉取 Hyperliquid 全网主网盈利榜并过滤高频做市商...</td></tr>`;
  }
  try {
    const win = $("smLbWindow")?.value || "month";
    const sortBy = $("smLbSort")?.value || "pnl";
    const minEq = Number($("smLbMinEq")?.value || 50000);
    const noMm = $("smLbNoMm")?.checked !== false;
    const q = $("smLbSearch")?.value.trim() || "";
    const data = await api(
      `/api/smart-money/leaderboard?window=${encodeURIComponent(win)}&sort_by=${encodeURIComponent(sortBy)}&min_equity=${minEq}&exclude_mm=${noMm ? 1 : 0}&q=${encodeURIComponent(q)}&limit=60&refresh=${force ? 1 : 0}`
    );
    lbLoaded = true;
    const meta = $("smLbMeta");
    if (meta) {
      const upd = data.updated_ms ? fmtRelTime(data.updated_ms) : "拉取中";
      meta.textContent = `全网 ${Number(data.total_ranked || 0).toLocaleString()} 账户 → 精选 Top ${data.cached_top || 0} · 更新 ${upd}`;
    }
    const rows = data.rows || [];
    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="8" class="empty-cell">${data.error ? escapeHtml(data.error) : "当前筛选条件下暂无符合大户"}</td></tr>`;
      return;
    }
    body.innerHTML = rows.map((r, idx) => {
      const pnlKey = `${win}_pnl`;
      const roiKey = `${win}_roi_pct`;
      const mainPnl = Number(r[pnlKey] ?? r.month_pnl ?? 0);
      const mainRoi = Number(r[roiKey] ?? r.month_roi_pct ?? 0);
      const allPnl = Number(r.all_pnl || 0);
      const isWatched = Boolean(r.watched) || watchSetLower.has(String(r.address || "").toLowerCase());
      const mmTag = r.is_likely_mm ? `<span class="sm-tag warn mono">做市</span>` : "";
      return `<tr>
        <td class="mono muted">#${idx + 1}</td>
        <td>
          <div class="sm-trader-cell">
            <strong>${escapeHtml(r.display_name)}</strong> ${mmTag}
            <span class="muted mono" style="font-size:10px">${escapeHtml(shortAddr(r.address))}</span>
          </div>
        </td>
        <td class="num mono">${fmtUsd(r.account_value)}</td>
        <td class="num mono ${mainPnl >= 0 ? "green" : "red"}">${fmtUsd(mainPnl, true)}</td>
        <td class="num mono ${mainRoi >= 0 ? "green" : "red"}">${mainRoi >= 0 ? "+" : ""}${mainRoi.toFixed(1)}%</td>
        <td class="num mono ${allPnl >= 0 ? "green" : "red"}">${fmtUsd(allPnl, true)}</td>
        <td class="num mono muted">${Number(r.turnover_30d_x || 0).toFixed(0)}x</td>
        <td class="actions-col">
          <button type="button" class="row-btn" data-lbact="inspect" data-addr="${escapeHtml(r.address)}">透视</button>
          <button type="button" class="row-btn ${isWatched ? "warn" : ""}" data-lbact="watch" data-addr="${escapeHtml(r.address)}" data-name="${escapeHtml(r.display_name)}">${isWatched ? "已关注" : "+关注"}</button>
        </td>
      </tr>`;
    }).join("");
  } catch (e) {
    if (body) body.innerHTML = `<tr><td colspan="8" class="empty-cell">拉取失败：${escapeHtml(e.message)}</td></tr>`;
  }
}

// =========================================================================
// 子页 3：单地址 4 维深度透视（持仓 + 挂单/止损触发单 + 30d成交画像）
// =========================================================================

export async function inspectWalletAddress(address, force = false) {
  const addr = String(address || "").trim();
  if (!addr) return toast("请输入 42 位 0x Hyperliquid 钱包地址", "err");
  if ($("walletAddrInput")) $("walletAddrInput").value = addr;
  switchSmSubTab("profile");
  const body = $("walletBody");
  if (body) body.innerHTML = `<tr><td colspan="8" class="empty-cell">正在透视主网 + HIP-3(xyz) 持仓、止损触发单与近 30d 成交画像...</td></tr>`;
  try {
    const prof = await api(`/api/smart-money/profile?address=${encodeURIComponent(addr)}&refresh=${force ? 1 : 0}`);
    lastProfileData = prof;
    state.smFocusAddress = prof.address;
    renderWalletProfile(prof);
    refreshCoinOverlay(state.coin, false);
  } catch (e) {
    if (body) body.innerHTML = `<tr><td colspan="8" class="empty-cell">透视失败：${escapeHtml(e.message)}</td></tr>`;
    toast(`查询失败：${e.message}`, "err");
  }
}

function renderWalletProfile(w) {
  if (!w) return;
  const fp = w.fills_profile || {};
  const summ = $("walletSummary");
  if (summ) {
    summ.textContent = `${w.label} · 权益 ${fmtUsd(w.account_value)} · 持仓 ${fmtUsd(w.total_notional_usd)} · 保证金 ${w.margin_usage_pct}%`;
  }

  const statsEl = $("smProfStats");
  if (statsEl) {
    const rpnl = Number(fp.realized_pnl_30d || 0);
    const favs = (fp.top_coins_30d || []).slice(0, 4).map((c) => c.coin).join(" / ") || "--";
    statsEl.innerHTML = `
      <div class="sm-kpi"><span>账户净值</span><strong class="mono">${fmtUsd(w.account_value)}</strong></div>
      <div class="sm-kpi"><span>总名义持仓</span><strong class="mono">${fmtUsd(w.total_notional_usd)}</strong></div>
      <div class="sm-kpi"><span>30d 胜率 / PF</span><strong class="mono">${Number(fp.win_rate_30d_pct || 0).toFixed(1)}% · ${Number(fp.profit_factor_30d || 0).toFixed(2)}</strong></div>
      <div class="sm-kpi"><span>30d 已实现盈亏</span><strong class="mono ${rpnl >= 0 ? "green" : "red"}">${fmtUsd(rpnl, true)}</strong></div>
      <div class="sm-kpi"><span>风格 / 偏爱币种</span><strong class="mono">${escapeHtml(fp.bias_30d || "--")} · ${escapeHtml(favs)}</strong></div>
    `;
  }

  const qAmt = (state.settings.quick_amounts && state.settings.quick_amounts[0]) || 200;
  const posList = w.positions || [];
  $("walletBody").innerHTML = posList.length ? posList.map((p) => {
    const pnl = Number(p.unrealized_pnl || 0);
    const isLong = p.side === "LONG";
    const dexBadge = p.dex === "xyz" ? `<span class="sm-tag mono">xyz</span>` : "";
    return `<tr>
      <td class="mono"><strong>${escapeHtml(p.coin)}</strong> ${dexBadge}</td>
      <td><span class="badge ${isLong ? "bull" : "bear"} mono">${isLong ? "多" : "空"} ${Number(p.leverage).toFixed(0)}x</span></td>
      <td class="num mono">${Number(p.size).toFixed(4)}</td>
      <td class="num mono">${fmtUsd(p.position_value_usd)}</td>
      <td class="num mono">$${fmtPrice(p.entry_price)}</td>
      <td class="num mono amber">${p.liquidation_price ? "$" + fmtPrice(p.liquidation_price) : "--"}</td>
      <td class="num mono ${pnl >= 0 ? "green" : "red"}">${fmtUsd(pnl, true)} (${Number(p.roe_pct).toFixed(1)}%)</td>
      <td class="actions-col">
        <button type="button" class="row-btn" data-sm-coin="${escapeHtml(p.coin)}">看图</button>
        <button type="button" class="q-btn long mono" data-sm-copy="BUY" data-coin="${escapeHtml(p.coin)}" data-amt="${qAmt}">多</button>
        <button type="button" class="q-btn short mono" data-sm-copy="SELL" data-coin="${escapeHtml(p.coin)}" data-amt="${qAmt}">空</button>
      </td>
    </tr>`;
  }).join("") : `<tr><td colspan="8" class="empty-cell">该地址当前无主网或 HIP-3(xyz) 永续持仓</td></tr>`;

  const allOrders = [
    ...(w.trigger_orders || []).map((o) => ({ ...o, _isTrig: true })),
    ...(w.resting_orders || []).map((o) => ({ ...o, _isTrig: false })),
  ];
  const ordBody = $("smProfOrdersBody");
  if (ordBody) {
    ordBody.innerHTML = allOrders.length ? allOrders.slice(0, 25).map((o) => {
      const kind = o._isTrig
        ? `<span class="sm-tag warn mono">${o.is_tpsl ? "TP/SL触发" : "条件触发"}</span>`
        : `<span class="sm-tag mono">盘口限价</span>`;
      const px = o.trigger_price || o.limit_price;
      return `<tr>
        <td class="mono"><strong>${escapeHtml(o.coin)}</strong></td>
        <td>${kind}</td>
        <td><span class="badge ${o.side === "BUY" ? "bull" : "bear"} mono">${o.side === "BUY" ? "买" : "卖"}${o.reduce_only ? " 减仓" : ""}</span></td>
        <td class="num mono">$${fmtPrice(px)}</td>
        <td class="num mono">${fmtUsd(o.notional_usd)}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="5" class="empty-cell">当前无活跃限价挂单或止损触发单</td></tr>`;
  }

  const fillsBody = $("smProfFillsBody");
  if (fillsBody) {
    const rec = fp.recent_fills || [];
    fillsBody.innerHTML = rec.length ? rec.slice(0, 20).map((f) => {
      const cp = Number(f.closed_pnl || 0);
      return `<tr>
        <td class="mono muted">${fmtRelTime(f.time_ms)}</td>
        <td class="mono"><strong>${escapeHtml(f.coin)}</strong></td>
        <td class="${f.side === "BUY" ? "green" : "red"}">${escapeHtml(f.dir)}</td>
        <td class="num mono">$${fmtPrice(f.price)}</td>
        <td class="num mono">${fmtUsd(f.notional_usd)}</td>
        <td class="num mono ${cp > 0 ? "green" : cp < 0 ? "red" : "muted"}">${cp !== 0 ? fmtUsd(cp, true) : "--"}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="6" class="empty-cell">近 30d 无成交记录</td></tr>`;
  }
}

// =========================================================================
// 子页 4：熬鹰 × 欧阳 对手盘实时重算 + #adv-cost 成本拆解 + 原生带单直连
// =========================================================================

function buildComparePosRows(positions, qAmt) {
  if (!positions || !positions.length) {
    return `<tr><td colspan="6" class="empty-cell">当前空仓 / 无公开持仓</td></tr>`;
  }
  return positions.map((p) => {
    const isLong = p.side === "LONG";
    const upnl = Number(p.unrealized_pnl || 0);
    const mv = Number(p.move_pct || 0);
    const infTag = p.inferred ? `<span class="sm-tag mono" title="基于成交明细推断">推断</span>` : "";
    return `<tr>
      <td class="mono"><button type="button" class="link-btn mono" data-sm-coin="${escapeHtml(p.asset)}"><strong>${escapeHtml(p.asset)}</strong></button> ${infTag}</td>
      <td><span class="badge ${isLong ? "bull" : "bear"} mono">${isLong ? "多" : "空"} ${Number(p.leverage || 1).toFixed(0)}x</span></td>
      <td class="num mono">${fmtUsd(p.notional_usd)}</td>
      <td class="num mono">$${fmtPrice(p.entry_price)}</td>
      <td class="num mono ${upnl >= 0 ? "green" : "red"}">${fmtUsd(upnl, true)} (${mv >= 0 ? "+" : ""}${mv.toFixed(1)}%)</td>
      <td class="actions-col">
        <button type="button" class="q-btn long mono" data-sm-copy="BUY" data-coin="${escapeHtml(p.asset)}" data-amt="${qAmt}">多</button>
        <button type="button" class="q-btn short mono" data-sm-copy="SELL" data-coin="${escapeHtml(p.asset)}" data-amt="${qAmt}">空</button>
      </td>
    </tr>`;
  }).join("");
}

function renderCompareView(data) {
  lastCompareData = data;
  const metaEl = $("smCompareMeta");
  const clashEl = $("smCompareClashes");
  const gridEl = $("smCompareGrid");
  const analyticsEl = $("smCompareAnalytics");
  const qAmt = (state.settings.quick_amounts && state.settings.quick_amounts[0]) || 200;

  if (!data || !data.enabled) {
    if (metaEl) metaEl.textContent = data?.reason || "未配置外部对手盘聚合源，可直接在下方使用免 Key Binance/OKX 公开带单 ID 查询，或填入自定义兼容 JSON 源 URL。";
    if (clashEl) clashEl.innerHTML = "";
    if (gridEl) gridEl.innerHTML = `<div class="empty-cell" style="grid-column:1/-1">当前开源默认模式未预设第三方对手盘源。请在下方「原生交易所公开带单查询」输入任意 Binance 带单 ID / OKX 跟单码，或在右侧配置兼容 JSON URL。</div>`;
    if (analyticsEl) analyticsEl.innerHTML = "";
    return;
  }

  if (metaEl) {
    const siteLink = data.source_site_url
      ? ` <a href="${escapeHtml(data.source_site_url)}" target="_blank" rel="noopener noreferrer" class="link-btn">访问原站 ↗</a>`
      : "";
    const updTxt = data.generated_sgt ? ` · 快照 ${escapeHtml(data.generated_sgt)}` : "";
    metaEl.innerHTML = `${escapeHtml(data.attribution || "")}${updTxt}${siteLink}`;
  }

  const clashes = data.clashes || [];
  if (clashEl) {
    if (!clashes.length) {
      clashEl.innerHTML = "";
    } else {
      clashEl.innerHTML = clashes.map((c) => {
        const isOpp = c.status === "OPPOSITE";
        return `<div class="sm-clash-banner ${isOpp ? "opp" : "res"} mono">
          <strong>${isOpp ? "[对手盘打架]" : "[同向共振]"} · ${escapeHtml(c.asset)}</strong>
          <span>熬鹰 ${c.aoying_side === "LONG" ? "做多" : "做空"} ${fmtUsd(c.aoying_notional)} @ $${fmtPrice(c.aoying_entry)}</span>
          <span>VS</span>
          <span>欧阳 ${c.ouyang_side === "LONG" ? "做多" : "做空"} ${fmtUsd(c.ouyang_notional)} @ $${fmtPrice(c.ouyang_entry)}</span>
          <button type="button" class="row-btn" data-sm-coin="${escapeHtml(c.asset)}">切图看双均价线</button>
        </div>`;
      }).join("");
    }
  }

  const a = data.aoying || {};
  const o = data.ouyang || {};
  if (gridEl) {
    gridEl.innerHTML = `
      <div class="sm-cmp-card">
        <div class="sm-cmp-head">
          <div><strong>${escapeHtml(a.name || "熬鹰资本")}</strong> <span class="muted mono">${escapeHtml(a.x || "")}</span></div>
          <span class="mono">保证金 ${fmtUsd(a.margin_balance)} · AUM ${fmtUsd(a.aum)}</span>
        </div>
        <div class="sm-cmp-metrics mono">
          <span>90D <strong class="${Number(a.pnl_90d) >= 0 ? "green" : "red"}">${fmtUsd(a.pnl_90d, true)} (${Number(a.roi_90d_pct || 0).toFixed(1)}%)</strong></span>
          <span>回撤 <strong class="amber">${Number(a.mdd_90d_pct || 0).toFixed(1)}%</strong></span>
          <span>胜率 <strong>${Number(a.win_rate_pct || 0).toFixed(1)}%</strong></span>
          <span>PF <strong>${Number(a.profit_factor || 0).toFixed(2)}</strong></span>
          <span>中位持仓 <strong>${Number(a.median_hold_h || 0).toFixed(1)}h</strong></span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>币种</th><th>方向</th><th class="num">名义价值</th><th class="num">均价</th><th class="num">实时重算浮盈</th><th class="actions-col">跟单</th></tr></thead>
            <tbody>${buildComparePosRows(a.positions, qAmt)}</tbody>
          </table>
        </div>
      </div>

      <div class="sm-cmp-card">
        <div class="sm-cmp-head">
          <div><strong>${escapeHtml(o.name || "欧阳拽白")}</strong> <span class="muted mono">${escapeHtml(o.x || "")}</span></div>
          <span class="mono">双所权益 ${fmtUsd(o.combined_equity)} (OKX ${fmtUsd(o.okx_equity)} / BN ${fmtUsd(o.binance_margin)})</span>
        </div>
        <div class="sm-cmp-metrics mono">
          <span>胜率 <strong>${Number(o.win_rate_pct || 0).toFixed(1)}%</strong></span>
          <span>最大回撤 <strong class="amber">${Number(o.max_retreat_pct || 0).toFixed(1)}%</strong></span>
          <span>实盘天数 <strong>${Number(o.onboard_days || 0)}d</strong></span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>币种</th><th>方向</th><th class="num">名义价值</th><th class="num">均价</th><th class="num">实时重算浮盈</th><th class="actions-col">跟单</th></tr></thead>
            <tbody>${buildComparePosRows(o.positions, qAmt)}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  if (analyticsEl) {
    const costs = data.cost_breakdown || [];
    const ovs = data.overlap_highlights || [];
    const costRows = costs.length ? costs.map((c) => `<tr>
      <td>${escapeHtml(c.label)}</td>
      <td class="num mono">${c.trades}</td>
      <td class="num mono">${c.gross_pnl !== null && c.gross_pnl !== undefined ? fmtUsd(c.gross_pnl, true) : "--"}</td>
      <td class="num mono red">${c.fee !== null && c.fee !== undefined ? fmtUsd(c.fee, true) : "--"}</td>
      <td class="num mono ${Number(c.funding || 0) >= 0 ? "green" : "red"}">${c.funding !== null && c.funding !== undefined ? fmtUsd(c.funding, true) : "--"}</td>
      <td class="num mono ${Number(c.net_pnl || 0) >= 0 ? "green" : "red"}">${c.net_pnl !== null && c.net_pnl !== undefined ? fmtUsd(c.net_pnl, true) : "--"}</td>
      <td class="num mono amber">${c.drag_pct !== null && c.drag_pct !== undefined ? `${c.drag_pct.toFixed(1)}%` : "--"}</td>
    </tr>`).join("") : `<tr><td colspan="7" class="empty-cell">暂无成本拆解数据</td></tr>`;

    const ovRows = ovs.length ? ovs.map((r) => `<tr>
      <td class="mono"><button type="button" class="link-btn mono" data-sm-coin="${escapeHtml(r.asset)}"><strong>${escapeHtml(r.asset)}</strong></button></td>
      <td class="num mono">${r.same_h}h / ${r.opposite_h}h</td>
      <td class="num mono">${r.same_a_win}% / ${r.same_o_win}%</td>
      <td class="num mono ${r.opp_a_pnl >= 0 ? "green" : "red"}">${fmtUsd(r.opp_a_pnl, true)}</td>
      <td class="num mono ${r.opp_o_pnl >= 0 ? "green" : "red"}">${fmtUsd(r.opp_o_pnl, true)}</td>
    </tr>`).join("") : `<tr><td colspan="5" class="empty-cell">暂无历史同向/对手盘统计</td></tr>`;

    analyticsEl.innerHTML = `
      <div class="sm-ana-box">
        <div class="sub-head">成本摩擦拆解 (#adv-cost：手续费 + 资金费率净拖累)</div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>账户</th><th class="num">笔数</th><th class="num">毛利</th><th class="num">手续费</th><th class="num">资金费</th><th class="num">净盈亏</th><th class="num">成本拖累</th></tr></thead>
            <tbody>${costRows}</tbody>
          </table>
        </div>
      </div>
      <div class="sm-ana-box">
        <div class="sub-head">历史同向共振 vs 对手盘对峙战绩</div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>币种</th><th class="num">同向/对手时长</th><th class="num">同向胜率(熬/欧)</th><th class="num">对手盘·熬鹰PnL</th><th class="num">对手盘·欧阳PnL</th></tr></thead>
            <tbody>${ovRows}</tbody>
          </table>
        </div>
      </div>
    `;
  }
}

export async function loadCompare(force = false) {
  try {
    const data = await api(`/api/smart-money/compare?refresh=${force ? 1 : 0}`);
    compareLoaded = true;
    renderCompareView(data);
    refreshCoinOverlay(state.coin, false);
  } catch (e) {
    toast(`拉取对手盘数据失败：${e.message}`, "err");
  }
}

async function queryExchangeTrader() {
  const venue = $("smExVenue")?.value || "binance_lead";
  const tid = $("smExTraderId")?.value.trim() || "";
  const out = $("smExResult");
  if (!tid) return toast("请输入 Binance 带单 portfolioId 或 OKX uniqueCode", "err");
  if (out) out.innerHTML = `<span class="muted">正在直连交易所公开接口查询 ${escapeHtml(tid)}...</span>`;
  try {
    const r = await api(`/api/smart-money/exchange-trader?venue=${encodeURIComponent(venue)}&trader_id=${encodeURIComponent(tid)}`);
    const pos = r.positions || [];
    const posHtml = pos.length
      ? pos.map((p) => `<span class="badge ${p.side === "LONG" ? "bull" : "bear"} mono sm-pos-chip" data-sm-coin="${escapeHtml(p.coin)}">${escapeHtml(p.coin)} ${p.side === "LONG" ? "多" : "空"}${Number(p.leverage || 1).toFixed(0)}x ${fmtUsd(p.notional_usd)} (${fmtUsd(p.unrealized_pnl, true)})</span>`).join(" ")
      : `<span class="muted">${r.positions_hidden ? "该带单员隐藏了实时持仓或当前空仓" : "当前空仓"}</span>`;
    const meta = r.venue === "binance_lead"
      ? `保证金 ${fmtUsd(r.margin_balance)} · AUM ${fmtUsd(r.aum)} · 跟单人数 ${r.copier_count || 0}`
      : `OKX 公开带单实盘`;
    if (out) {
      out.innerHTML = `
        <div class="sm-ex-summary mono">
          <strong>${escapeHtml(r.nickname || tid)}</strong> · ${meta}
          ${r.profile_url ? `<a href="${escapeHtml(r.profile_url)}" target="_blank" rel="noopener noreferrer" class="link-btn">官方主页 ↗</a>` : ""}
        </div>
        <div class="sm-ex-pos-list">${posHtml}</div>
      `;
    }
  } catch (e) {
    if (out) out.innerHTML = `<span class="red">查询失败：${escapeHtml(e.message)}</span>`;
  }
}

// =========================================================================
// 初始化绑定（单次事件委托，安全零泄漏）
// =========================================================================

export function initSmartMoneyUI() {
  const pane = $("pane-wallet");
  if (!pane || pane.dataset.smInit === "1") return;
  pane.dataset.smInit = "1";

  document.querySelectorAll("#smSubTabs .sm-sub-btn").forEach((b) => {
    b.onclick = () => switchSmSubTab(b.dataset.smtab);
  });

  if ($("smAutoTopChk")) $("smAutoTopChk").onchange = saveWatchConfig;
  if ($("smAutoTopNum")) $("smAutoTopNum").onchange = saveWatchConfig;
  if ($("smAlertMinUsd")) $("smAlertMinUsd").onchange = saveWatchConfig;
  if ($("smRefreshWatchBtn")) $("smRefreshWatchBtn").onclick = () => loadWatchlist();
  if ($("smAddWatchBtn")) {
    $("smAddWatchBtn").onclick = () => {
      const addr = $("smAddAddrInput")?.value.trim() || "";
      const lbl = $("smAddLabelInput")?.value.trim() || "";
      if (!addr) return toast("请输入 42 位 0x 地址", "err");
      addWatch(addr, lbl).then(() => {
        if ($("smAddAddrInput")) $("smAddAddrInput").value = "";
        if ($("smAddLabelInput")) $("smAddLabelInput").value = "";
      });
    };
  }

  ["smLbWindow", "smLbSort", "smLbMinEq", "smLbNoMm"].forEach((id) => {
    if ($(id)) $(id).onchange = () => loadLeaderboard(false);
  });
  let lbSearchTimer = 0;
  if ($("smLbSearch")) {
    $("smLbSearch").oninput = () => {
      clearTimeout(lbSearchTimer);
      lbSearchTimer = setTimeout(() => loadLeaderboard(false), 180);
    };
  }
  if ($("smLbRefreshBtn")) $("smLbRefreshBtn").onclick = () => loadLeaderboard(true);

  if ($("walletQueryBtn")) {
    $("walletQueryBtn").onclick = () => inspectWalletAddress($("walletAddrInput")?.value || "", true);
  }
  if ($("smProfWatchBtn")) {
    $("smProfWatchBtn").onclick = () => {
      const addr = lastProfileData?.address || $("walletAddrInput")?.value.trim() || "";
      if (!addr) return toast("请先查询一个 0x 地址", "err");
      addWatch(addr, lastProfileData?.label || "");
    };
  }
  if ($("smProfPinBtn")) {
    $("smProfPinBtn").onclick = () => {
      const addr = lastProfileData?.address || $("walletAddrInput")?.value.trim() || "";
      if (!addr) return toast("请先查询一个 0x 地址", "err");
      state.smFocusAddress = addr;
      refreshCoinOverlay(state.coin, true);
    };
  }

  if ($("smCompareRefreshBtn")) $("smCompareRefreshBtn").onclick = () => loadCompare(true);
  if ($("smExQueryBtn")) $("smExQueryBtn").onclick = queryExchangeTrader;
  if ($("smSaveCompareUrlBtn")) {
    $("smSaveCompareUrlBtn").onclick = async () => {
      const url = $("smCustomCompareUrl")?.value.trim() || "";
      try {
        await api("/api/smart-money/config", { method: "POST", body: JSON.stringify({ custom_compare_url: url }) });
        compareLoaded = false;
        await loadCompare(true);
        toast(url ? "已切换自定义对手盘聚合源" : "已恢复默认数据源设置", "ok");
      } catch (e) {
        toast(e.message, "err");
      }
    };
  }

  // 整个聪明钱工作区统一事件委托：切币、跟单、透视、关注、删自选
  pane.addEventListener("click", (e) => {
    const coinEl = e.target.closest("[data-sm-coin]");
    if (coinEl) {
      const c = coinEl.dataset.smCoin;
      if (c) hooks.switchMarket(resolveCoinVenue(c), c, state.interval);
      return;
    }
    const copyEl = e.target.closest("[data-sm-copy]");
    if (copyEl) {
      withPendingBtn(copyEl, () => hooks.quickOrder(copyEl.dataset.coin, copyEl.dataset.smCopy, Number(copyEl.dataset.amt || 200), null));
      return;
    }
    const wEl = e.target.closest("[data-wact]");
    if (wEl) {
      const act = wEl.dataset.wact;
      const addr = wEl.dataset.addr;
      if (act === "inspect") inspectWalletAddress(addr, false);
      else if (act === "pin") {
        state.smFocusAddress = addr;
        refreshCoinOverlay(state.coin, true);
      } else if (act === "del") {
        removeWatch(addr);
      }
      return;
    }
    const lbEl = e.target.closest("[data-lbact]");
    if (lbEl) {
      const act = lbEl.dataset.lbact;
      const addr = lbEl.dataset.addr;
      if (act === "inspect") inspectWalletAddress(addr, false);
      else if (act === "watch") addWatch(addr, lbEl.dataset.name || "");
    }
  });

  syncExcludeSmUI();
  renderCoinSpotlight(state.smartMoneyOverlay);
}
