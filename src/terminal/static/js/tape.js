/* FlashTape V5 ES Module — 实时快讯磁带流：增量 DOM 协调、单次事件委托、悬停防误点锁定与乐观下单微态 */

import {
  US_STOCK_SET,
  $,
  api,
  escapeHtml,
  fmtRelTime,
  fmtShortAmt,
  hooks,
  isPolyNewsItem,
  isSmartMoneyNewsItem,
  makeClientOid,
  safeUrl,
  state,
  toast,
  withPendingBtn,
} from "./store.js?v=5.6";

function resolveVenueForTicker(coin) {
  const sym = String(coin || "").toUpperCase().replace(/^XYZ:/, "");
  if (US_STOCK_SET.has(sym) && (state.venue === "okx" || state.venue === "binance_spot")) {
    return "us_stock";
  }
  return state.venue;
}

export function syncExcludePolyUI() {
  const btn = $("excludePolyBtn");
  if (btn) {
    btn.classList.toggle("active", Boolean(state.excludePoly));
    btn.textContent = state.excludePoly ? "已禁Poly" : "不含Poly";
  }
  const chk = $("cfgExcludePolyChk");
  if (chk) chk.checked = Boolean(state.excludePoly);
}

export function updateTapeFreezeBar() {
  const bar = $("tapeFreezeBar");
  const cnt = $("tapePendingCount");
  if (!bar || !cnt) return;
  if (state.tapePendingCount > 0) {
    cnt.textContent = String(state.tapePendingCount);
    bar.classList.remove("hidden");
  } else {
    bar.classList.add("hidden");
  }
}

export function releaseTapeFreeze() {
  if (state.tapePendingCount > 0) {
    state.tapePendingCount = 0;
    updateTapeFreezeBar();
    renderNewsFeed(true);
  } else {
    updateTapeFreezeBar();
  }
}

export function ensureNewsFeedDelegation() {
  if (state.newsFeedDelegated) return;
  const feed = $("newsFeed");
  if (!feed) return;
  state.newsFeedDelegated = true;

  feed.addEventListener("mouseenter", () => {
    state.tapeHoverFrozen = true;
  });
  feed.addEventListener("mouseleave", () => {
    state.tapeHoverFrozen = false;
    releaseTapeFreeze();
  });

  feed.addEventListener("click", (e) => {
    const card = e.target.closest(".news-card");
    if (!card) return;
    const btn = e.target.closest("[data-act]");
    const item = state.news.find((x) => x.id === card.dataset.nid);
    if (btn) {
      e.stopPropagation();
      const act = btn.dataset.act;
      if (act === "qorder") {
        withPendingBtn(btn, () => hooks.quickOrder(btn.dataset.coin, btn.dataset.side, Number(btn.dataset.amt), btn.dataset.nid));
      } else if (act === "rorder") {
        withPendingBtn(btn, () => hooks.quickRiskOrder(btn.dataset.coin, btn.dataset.side, Number(btn.dataset.r), btn.dataset.nid));
      } else if (act === "sympathy") {
        const qAmt = (state.settings.quick_amounts && state.settings.quick_amounts[0]) || 200;
        withPendingBtn(btn, () => hooks.quickTacticalOrder(btn.dataset.coin, btn.dataset.side, "PROTECTED_IOC", qAmt, btn.dataset.nid));
      } else if (act === "tactic") {
        const qAmt = (state.settings.quick_amounts && state.settings.quick_amounts[0]) || 200;
        withPendingBtn(btn, () => hooks.quickTacticalOrder(btn.dataset.coin, btn.dataset.side, btn.dataset.ot, qAmt, btn.dataset.nid));
      } else if (act === "switch") {
        hooks.switchMarket(resolveVenueForTicker(btn.dataset.coin), btn.dataset.coin, state.interval);
      } else if (act === "ai" && item) {
        hooks.sendNewsToAgent(item);
      }
      return;
    }
    if (item) {
      const prevId = state.selectedNewsId;
      state.selectedNewsId = item.id;
      if (prevId && prevId !== item.id) {
        feed.querySelector(`.news-card[data-nid="${CSS.escape(prevId)}"]`)?.classList.remove("selected");
      }
      card.classList.add("selected");
      if (item.coins && item.coins.length > 0) {
        hooks.switchMarket(resolveVenueForTicker(item.coins[0]), item.coins[0], state.interval);
      }
      hooks.updateAgentContextLabel(item);
    }
  });
}

function buildNewsCardHtml(n, isRiskMode, qAmts) {
  const sentCls = n.sentiment === "BULLISH" ? "bull" : n.sentiment === "BEARISH" ? "bear" : "neu";
  const sentTxt = n.sentiment === "BULLISH" ? "利多" : n.sentiment === "BEARISH" ? "利空" : "中性";
  const srcCls = n.source_group === "cn_flash" ? "cn" : n.source_group === "twitter" ? "tw" : n.source_group === "poly" ? "poly" : n.source_group === "macro" ? "macro" : n.source_group === "smart_money" ? "sm" : "";
  const polyCardCls = n.source_group === "poly" ? "poly-card" : "";
  const cardHi = n.score >= 82 ? "high-impact" : "";
  const coins = Array.isArray(n.coins) ? n.coins.slice(0, 2) : [];
  const linkUrl = safeUrl(n.url);

  let metaPills = "";
  if (n.source_group !== "poly") {
    if (n.is_first_mover === false) {
      metaPills += `<span class="meta-pill repeat mono" title="20分钟内跨源跟进报道">印证#${Number(n.confirm_count || 2)}</span>`;
    } else if (Number(n.confirm_count || 1) > 1) {
      metaPills += `<span class="meta-pill first mono" title="T+0首发信源，已被${n.confirm_count}家信源交叉印证">首发×${n.confirm_count}</span>`;
    } else if (n.score >= 76) {
      metaPills += `<span class="meta-pill first mono">首发</span>`;
    }
  }
  if (n.calibrated_prob !== null && n.calibrated_prob !== undefined) {
    const cp = Math.round(Number(n.calibrated_prob) * 100);
    metaPills += `<span class="meta-pill calib mono" title="AI 统计校准概率">校准 ${cp}%</span>`;
  }
  if (n.vision_extracted) {
    metaPills += `<span class="meta-pill vision mono" title="多模态视觉OCR提取附图信息">视觉读图</span>`;
  }

  let pricedHtml = "";
  if (n.priced_in_badge || metaPills) {
    const pCls = (n.priced_in_badge || "").includes("抢跑") ? "warn" : (n.priced_in_badge || "").includes("未计价") || (n.priced_in_badge || "").includes("黄金") ? "early" : "";
    pricedHtml = `<div class="nc-meta-strip">${metaPills}${n.priced_in_badge ? `<span class="priced-badge mono ${pCls}">${escapeHtml(n.priced_in_badge)}</span>` : ""}</div>`;
  }

  let sympathyHtml = "";
  if (Array.isArray(n.sympathy_laggards) && n.sympathy_laggards.length > 0) {
    const laggBtns = n.sympathy_laggards.slice(0, 2).map((lg) => {
      const lChg = Number(lg.laggard_5m_pct || 0);
      const sideTxt = lg.direction === "SELL" ? "补跌空" : "补涨多";
      const btnCls = lg.direction === "SELL" ? "short" : "long";
      return `<button class="symp-btn ${btnCls} mono" data-act="sympathy" data-coin="${escapeHtml(lg.coin)}" data-side="${escapeHtml(lg.direction)}" data-nid="${escapeHtml(n.id)}" title="${escapeHtml(lg.sector)} · 相关性 ${lg.corr} · 龙头5m ${lg.leader_5m_pct}% vs ${lg.coin} ${lChg}%">${escapeHtml(lg.coin)} (${lChg >= 0 ? "+" : ""}${lChg.toFixed(1)}%) ${sideTxt}</button>`;
    }).join("");
    sympathyHtml = `<div class="sympathy-row"><span class="symp-lbl">未动龙二:</span>${laggBtns}</div>`;
  }

  let tacticBtnHtml = "";
  if (n.recommended_tactic && coins.length > 0 && n.sentiment !== "NEUTRAL") {
    const tc = coins[0];
    if (n.recommended_tactic === "PROTECTED_IOC") {
      const sd = n.sentiment === "BULLISH" ? "BUY" : "SELL";
      tacticBtnHtml = `<button class="tactic-chip ioc mono" data-act="tactic" data-ot="PROTECTED_IOC" data-coin="${escapeHtml(tc)}" data-side="${sd}" data-nid="${escapeHtml(n.id)}">保护IOC${sd === "BUY" ? "扫多" : "扫空"}</button>`;
    } else if (n.recommended_tactic === "PULLBACK_MAKER") {
      const sd = n.sentiment === "BULLISH" ? "BUY" : "SELL";
      tacticBtnHtml = `<button class="tactic-chip maker mono" data-act="tactic" data-ot="PULLBACK_MAKER" data-coin="${escapeHtml(tc)}" data-side="${sd}" data-nid="${escapeHtml(n.id)}">挂0.382回调Maker</button>`;
    } else if (n.recommended_tactic === "SFP_FADE") {
      const fadeSide = n.sentiment === "BULLISH" ? "SELL" : "BUY";
      tacticBtnHtml = `<button class="tactic-chip fade mono" data-act="tactic" data-ot="SFP_FADE" data-coin="${escapeHtml(tc)}" data-side="${fadeSide}" data-nid="${escapeHtml(n.id)}">SFP反杀${fadeSide === "SELL" ? "空" : "多"}</button>`;
    }
  }

  const coinRows = coins.map((c) => {
    if (isRiskMode) {
      return `<div class="coin-trade-row">
        <button class="coin-pill mono" data-act="switch" data-coin="${escapeHtml(c)}">${escapeHtml(c)}</button>
        <button class="q-btn long mono" data-act="rorder" data-coin="${escapeHtml(c)}" data-side="BUY" data-r="0.5" data-nid="${escapeHtml(n.id)}" title="按 2×ATR 止损反推 0.5R 仓位">多0.5R</button>
        <button class="q-btn long mono" data-act="rorder" data-coin="${escapeHtml(c)}" data-side="BUY" data-r="1.0" data-nid="${escapeHtml(n.id)}" title="按 2×ATR 止损反推 1R 仓位">多1R</button>
        <button class="q-btn short mono" data-act="rorder" data-coin="${escapeHtml(c)}" data-side="SELL" data-r="0.5" data-nid="${escapeHtml(n.id)}">空0.5R</button>
        <button class="q-btn short mono" data-act="rorder" data-coin="${escapeHtml(c)}" data-side="SELL" data-r="1.0" data-nid="${escapeHtml(n.id)}">空1R</button>
      </div>`;
    }
    const longBtns = qAmts.map((a) =>
      `<button class="q-btn long mono" data-act="qorder" data-coin="${escapeHtml(c)}" data-side="BUY" data-amt="${escapeHtml(a)}" data-nid="${escapeHtml(n.id)}">多 ${fmtShortAmt(a)}</button>`
    ).join("");
    const shortBtns = qAmts.map((a) =>
      `<button class="q-btn short mono" data-act="qorder" data-coin="${escapeHtml(c)}" data-side="SELL" data-amt="${escapeHtml(a)}" data-nid="${escapeHtml(n.id)}">空 ${fmtShortAmt(a)}</button>`
    ).join("");
    return `<div class="coin-trade-row">
      <button class="coin-pill mono" data-act="switch" data-coin="${escapeHtml(c)}">${escapeHtml(c)}</button>${longBtns}${shortBtns}
    </div>`;
  }).join("");

  return `<article class="news-card ${sentCls} ${cardHi} ${polyCardCls} ${state.selectedNewsId === n.id ? "selected" : ""}" data-nid="${escapeHtml(n.id)}">
    <div class="nc-top">
      <span class="nc-source ${srcCls}">${escapeHtml(n.source)}</span>
      <span class="badge ${sentCls} mono">${n.score} ${sentTxt}</span>
      <span class="nc-tag">${escapeHtml(n.tag || "快讯")}</span>
      <span class="nc-time mono">${fmtRelTime(n.timestamp_ms)}</span>
    </div>
    <div class="nc-title">${escapeHtml(n.title)}</div>
    ${pricedHtml}
    ${sympathyHtml}
    ${n.ai_summary ? `<div class="nc-ai ${n.ai_enhanced ? "enhanced" : ""}">${n.ai_enhanced ? "[AI] " : ""}${escapeHtml(n.ai_summary)}</div>` : ""}
    ${coinRows ? `<div class="nc-actions">${coinRows}</div>` : ""}
    <div class="nc-foot-links">
      ${tacticBtnHtml}
      <button data-act="ai" data-nid="${escapeHtml(n.id)}">AI 研判</button>
      ${linkUrl ? `<a href="${escapeHtml(linkUrl)}" target="_blank" rel="noopener noreferrer">原文 ↗</a>` : ""}
    </div>
  </article>`;
}

function newsCardSignature(n, isRiskMode, qKey) {
  return `${n.score}|${n.sentiment}|${n.confirm_count || 1}|${n.ai_enhanced ? 1 : 0}|${n.ai_summary || ""}|${n.priced_in_badge || ""}|${n.recommended_tactic || ""}|${(n.sympathy_laggards || []).length}|${state.selectedNewsId === n.id ? 1 : 0}|${isRiskMode ? 1 : 0}|${qKey}`;
}

export function renderNewsFeed(forceFull = false) {
  ensureNewsFeedDelegation();
  const q = state.searchQuery.trim().toLowerCase();
  const filtered = state.news.filter((n) => {
    if (state.minScore > 0 && Number(n.score || 0) < state.minScore) return false;
    if (state.sourceGroup !== "all" && n.source_group !== state.sourceGroup) return false;
    if (state.excludePoly && state.sourceGroup !== "poly" && isPolyNewsItem(n)) return false;
    if (state.excludeSmartMoney && state.sourceGroup !== "smart_money" && isSmartMoneyNewsItem(n)) return false;
    if (state.lockCoin && !(Array.isArray(n.coins) && n.coins.includes(state.coin))) return false;
    if (q) {
      const hay = `${n.title} ${n.body} ${n.source} ${(n.coins || []).join(" ")} ${n.tag}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  $("newsCount").textContent = String(filtered.length);
  const feed = $("newsFeed");
  const visible = filtered.slice(0, 100);
  if (!visible.length) {
    state.newsCardSigMap.clear();
    feed.innerHTML = `<div class="empty-state">当前筛选条件下暂无快讯</div>`;
    return;
  }

  const isRiskMode = state.settings.quick_mode === "risk_r";
  const qAmts = (state.settings.quick_amounts || [200, 500, 1000, 2500]).slice(0, 2);
  const qKey = qAmts.join(",");

  const existingCards = Array.from(feed.querySelectorAll(":scope > .news-card"));
  if (forceFull || existingCards.length === 0) {
    state.newsCardSigMap.clear();
    feed.innerHTML = visible.map((n) => {
      state.newsCardSigMap.set(n.id, newsCardSignature(n, isRiskMode, qKey));
      return buildNewsCardHtml(n, isRiskMode, qAmts);
    }).join("");
    return;
  }

  const byId = new Map();
  for (const el of existingCards) byId.set(el.dataset.nid, el);
  const keepIds = new Set(visible.map((n) => n.id));
  for (const [id, el] of byId.entries()) {
    if (!keepIds.has(id)) {
      el.remove();
      state.newsCardSigMap.delete(id);
    }
  }

  const tmpl = document.createElement("template");
  let cursor = feed.firstElementChild;
  for (const n of visible) {
    const sig = newsCardSignature(n, isRiskMode, qKey);
    let el = byId.get(n.id);
    if (!el || state.newsCardSigMap.get(n.id) !== sig) {
      tmpl.innerHTML = buildNewsCardHtml(n, isRiskMode, qAmts);
      const fresh = tmpl.content.firstElementChild;
      if (el) {
        el.replaceWith(fresh);
        if (cursor === el) cursor = fresh;
      }
      el = fresh;
      state.newsCardSigMap.set(n.id, sig);
    } else {
      const timeEl = el.querySelector(".nc-time");
      if (timeEl) timeEl.textContent = fmtRelTime(n.timestamp_ms);
    }
    if (el !== cursor) {
      feed.insertBefore(el, cursor);
    } else {
      cursor = cursor.nextElementSibling;
    }
  }
}
