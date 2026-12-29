/* FlashTape V5 ES Module — 行情头、L2 盘口毒性护盾、6态战术执行、仓位账本与 Polymarket 雷达 */

import {
  $,
  BN_STOCK_PERP_SET,
  HL_XYZ_STOCK_SET,
  US_STOCK_SET,
  api,
  escapeHtml,
  fmtPrice,
  fmtShortAmt,
  fmtUsd,
  hooks,
  isPolyNewsItem,
  isSmartMoneyNewsItem,
  makeClientOid,
  normalizeCoin,
  playChime,
  safeUrl,
  state,
  toast,
  unpackBookPayload,
  withPendingBtn,
} from "./store.js?v=5.6";

export function renderHeader() {
  $("headerCoin").textContent = state.coin;
  const symLabel = state.venue === "okx"
    ? `${state.coin}-USDT-SWAP`
    : state.venue === "binance_perp"
    ? `${state.coin}USDT PERP`
    : state.venue === "binance_spot"
    ? `${state.coin}/USDT SPOT`
    : state.venue === "us_stock"
    ? `${state.coin} · US`
    : `${state.coin}-USD`;
  $("headerSymbol").textContent = symLabel;
  $("lockCoinLabel").textContent = state.coin;

  const isRiskMode = state.settings.quick_mode === "risk_r";
  $("quickModeToggle").textContent = isRiskMode ? "0.5R/1R定仓" : "固定金额";
  $("quickModeToggle").classList.toggle("active", isRiskMode);

  document.querySelectorAll("#venueSwitch .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.venue === state.venue));
  document.querySelectorAll("#intervalBar .tf-btn").forEach((b) => b.classList.toggle("active", b.dataset.iv === state.interval));

  // 现货自动锁定 1x，切回永续自动恢复先前杠杆；美股默认限制 4x 融资杠杆
  const levSlider = $("leverageSlider");
  if (levSlider) {
    if (state.venue === "binance_spot") {
      if (!levSlider.disabled && Number(levSlider.value) > 1) {
        state.lastPerpLeverage = Number(levSlider.value);
      }
      levSlider.max = "1";
      levSlider.value = "1";
      levSlider.disabled = true;
    } else if (state.venue === "us_stock") {
      const wasDisabled = levSlider.disabled;
      levSlider.disabled = false;
      levSlider.max = "4";
      if (wasDisabled) levSlider.value = String(Math.min(4, Math.max(1, state.lastPerpLeverage || 2)));
      else if (Number(levSlider.value) > 4) levSlider.value = "2";
    } else {
      const wasDisabled = levSlider.disabled;
      levSlider.disabled = false;
      levSlider.max = "40";
      if (wasDisabled) levSlider.value = String(Math.max(1, Math.min(40, state.lastPerpLeverage || 10)));
    }
  }

  const d = state.marketDetail;
  const frLabel = $("tickerFundingLabel");
  if (d && Number(d.price) > 0) {
    $("tickerPrice").textContent = `$${fmtPrice(d.price)}`;
    const chg = Number(d.change_24h_pct || 0);
    $("tickerChg").textContent = `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`;
    $("tickerChg").className = `ticker-val mono ${chg >= 0 ? "green" : "red"}`;
    if (state.venue === "us_stock") {
      if (frLabel) frLabel.textContent = "MARKET";
      $("tickerFunding").textContent = d.exchange_name || "US EQUITY";
      $("tickerFunding").className = "ticker-val mono amber";
    } else if (state.venue === "binance_spot") {
      if (frLabel) frLabel.textContent = "MODE";
      $("tickerFunding").textContent = "SPOT 1x";
      $("tickerFunding").className = "ticker-val mono";
    } else {
      if (frLabel) frLabel.textContent = "FUNDING";
      const fr = Number(d.funding_rate || 0) * 100;
      $("tickerFunding").textContent = `${fr >= 0 ? "+" : ""}${fr.toFixed(4)}%`;
      $("tickerFunding").className = `ticker-val mono ${fr >= 0 ? "green" : "red"}`;
    }
    $("tickerVol").textContent = fmtUsd(d.volume_24h_usd || 0);
    $("tickerOi").textContent = Number(d.open_interest_usd) > 0 ? fmtUsd(d.open_interest_usd) : "--";
  }

  // 美股频道展示一键直达 BN 永续 / HL xyz 7×24 镜像通道按钮
  const jumpBox = $("stockCryptoLinks");
  if (jumpBox) {
    const cv = d?.crypto_venues;
    if (state.venue === "us_stock" && cv && (cv.binance_perp || cv.hyperliquid)) {
      const btns = [];
      if (cv.binance_perp) {
        const bp = Number(cv.binance_perp.price || 0);
        btns.push(`<button type="button" class="stock-jump-btn mono" data-jvenue="binance_perp" data-jcoin="${escapeHtml(cv.binance_perp.coin)}">BN永续${bp > 0 ? ` $${fmtPrice(bp)}` : ""} ↗</button>`);
      }
      if (cv.hyperliquid) {
        const hp = Number(cv.hyperliquid.price || 0);
        btns.push(`<button type="button" class="stock-jump-btn hl mono" data-jvenue="hyperliquid" data-jcoin="${escapeHtml(cv.hyperliquid.coin)}">HL xyz${hp > 0 ? ` $${fmtPrice(hp)}` : ""} ↗</button>`);
      }
      jumpBox.innerHTML = btns.join("");
      jumpBox.classList.remove("hidden");
      jumpBox.querySelectorAll(".stock-jump-btn").forEach((b) => {
        b.onclick = () => switchMarket(b.dataset.jvenue, b.dataset.jcoin, state.interval);
      });
    } else {
      jumpBox.innerHTML = "";
      jumpBox.classList.add("hidden");
    }
  }

  const mode = state.settings.trade_mode || "paper";
  const isLive = mode !== "paper";
  $("settingsBtn").classList.toggle("live", isLive);
  const modeMap = { paper: "PAPER", okx: "OKX", hyperliquid: "HL", binance_perp: "BN永续", binance_spot: "BN现货" };
  $("modeLabel").textContent = modeMap[mode] || mode.toUpperCase();

  const liveBanner = $("liveModeBanner");
  if (liveBanner) {
    if (isLive) {
      liveBanner.textContent = mode === "binance_spot"
        ? "现货实盘：单日熔断实时生效；市价单暂不支持原子附带止损，请成交后在交易所挂 OCO 保护（TWAP / SFP反杀 仅 Paper 可用）。"
        : `实盘模式 (${modeMap[mode] || mode})：市价/保护IOC（及 OKX 限价）将原生下发交易所 TP/SL，单日亏损熔断实时校验；自动 1R 推保本、TWAP 与 SFP反杀 仅 Paper 生效。`;
      liveBanner.classList.remove("hidden");
    } else {
      liveBanner.classList.add("hidden");
    }
  }
  const twapBtn = document.querySelector('#orderTypeRow .ot-btn[data-ot="TWAP"]');
  if (twapBtn) {
    twapBtn.disabled = isLive;
    twapBtn.title = isLive ? "实盘模式暂不支持自动 TWAP（防止误走模拟盘）" : "本地自动分批拆单（Paper 模拟盘）";
  }
  const sfpBtn = document.querySelector('#orderTypeRow .ot-btn[data-ot="SFP_FADE"]');
  if (sfpBtn) {
    sfpBtn.disabled = isLive;
    sfpBtn.title = isLive ? "SFP 反杀条件触发单仅支持 Paper 模拟盘（实盘已禁用以防误按市价立即成交）" : "冲高/杀跌衰竭突破颈线才触发反杀（Paper 模拟盘）";
  }
  if (isLive && (state.orderType === "TWAP" || state.orderType === "SFP_FADE")) {
    setOrderType("MARKET");
  }
  updateOrderEstimates();
}

export function renderPresets() {
  const amts = state.settings.quick_amounts || [200, 500, 1000, 2500];
  const grid = $("quickPresetGrid");
  grid.innerHTML = amts.map((a) => `<button class="preset-btn mono" data-amt="${escapeHtml(a)}">${fmtShortAmt(a)}</button>`).join("");
  grid.querySelectorAll(".preset-btn").forEach((b) => {
    b.onclick = () => { $("amountInput").value = b.dataset.amt; updateOrderEstimates(); };
  });
}

export function renderSymbolDropdown(query = "") {
  const q = query.trim().toUpperCase();
  const list = state.markets.filter((m) => {
    if (!q) return true;
    const coinStr = String(m.coin || "").toUpperCase();
    const nameStr = String(m.name || "").toUpperCase();
    return coinStr.includes(q) || nameStr.includes(q);
  }).slice(0, 80);

  let html = list.map((m) => {
    const chg = Number(m.change_24h_pct || 0);
    const badge = m.asset_class === "stock_perp"
      ? `<span class="sym-tag">美股永续</span>`
      : m.asset_class === "stock_spot"
      ? `<span class="sym-tag">股币</span>`
      : m.has_bn_perp || m.has_hl_xyz
      ? `<span class="sym-tag">7×24</span>`
      : "";
    return `<div class="sym-row" data-coin="${escapeHtml(m.coin)}">
      <span class="s-coin mono">${escapeHtml(m.coin)}${badge}</span>
      <span class="mono" style="text-align:right">$${fmtPrice(m.price)}</span>
      <span class="mono ${chg >= 0 ? "green" : "red"}" style="text-align:right">${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%</span>
      <span class="s-vol mono">${fmtUsd(m.volume_24h_usd || 0)}</span>
    </div>`;
  }).join("");

  if (q && !list.some((m) => String(m.coin || "").toUpperCase() === q) && /^[A-Z0-9:.-]{1,16}$/.test(q)) {
    const directLabel = state.venue === "us_stock" ? `回车直查美股 ${q}` : `直接切换 ${q}`;
    html = `<div class="sym-row" data-coin="${escapeHtml(q)}">
      <span class="s-coin mono">${escapeHtml(q)} <span class="sym-tag">${escapeHtml(directLabel)}</span></span>
      <span class="mono" style="text-align:right">--</span>
      <span class="mono" style="text-align:right">实时拉取</span>
      <span class="s-vol mono">↗</span>
    </div>` + html;
  }

  $("symbolList").innerHTML = html || `<div class="empty-state">未找到匹配标的</div>`;
  $("symbolList").querySelectorAll(".sym-row").forEach((row) => {
    row.onclick = () => { $("symbolDropdown").classList.add("hidden"); switchMarket(state.venue, row.dataset.coin, state.interval); };
  });
}


const BOOK_DISPLAY_ROWS = 8;

function stepDecimals(step) {
  const s = Number(step);
  if (!Number.isFinite(s) || s <= 0) return 2;
  if (s >= 1) return 0;
  const str = s.toExponential();
  const parts = str.split("e-");
  if (parts.length === 2) return Math.min(8, Number(parts[1]));
  const dot = String(s).split(".")[1];
  return dot ? Math.min(8, dot.length) : 2;
}

function fmtFixedBookPx(px, step) {
  const n = Number(px);
  if (!Number.isFinite(n) || n <= 0) return "--";
  const dec = stepDecimals(step);
  return n.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
}

function fmtFixedBookSz(sz, mid) {
  const n = Number(sz);
  if (!Number.isFinite(n) || n <= 0) return "--";
  const m = Number(mid || 0);
  if (n >= 1000000) return `${(n / 1000000).toFixed(2)}M`;
  if (n >= 10000) return `${(n / 1000).toFixed(1)}K`;
  const dec = m >= 10000 ? 3 : m >= 100 ? 2 : m >= 1 ? 1 : 0;
  return n.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
}

function fmtBookUsdCompact(val) {
  const n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return "--";
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return n.toFixed(0);
}

function inferBaseTick(book) {
  if (book && Number(book.tick_size) > 0) return Number(book.tick_size);
  const mid = Number(book?.mid || state.marketDetail?.price || 0);
  if (mid >= 20000) return 1;
  if (mid >= 1000) return 0.1;
  if (mid >= 10) return 0.01;
  if (mid >= 1) return 0.001;
  if (mid >= 0.01) return 0.00001;
  return 0.000001;
}

function syncBookGroupOptions(book) {
  const sel = $("bookGroupSelect");
  if (!sel || !book) return;
  const coinKey = `${book.venue || state.venue}:${book.coin || state.coin}`;
  const baseTick = inferBaseTick(book);
  if (state.bookGroupCoin === coinKey && state.bookGroupStep > 0) return;
  state.bookGroupCoin = coinKey;
  const steps = [1, 5, 10, 50].map((m) => Number((baseTick * m).toPrecision(4)));
  state.bookGroupStep = steps[0];
  sel.innerHTML = steps.map((st, idx) => `<option value="${st}"${idx === 0 ? " selected" : ""}>${st}</option>`).join("");
}

function aggregateBookLevels(levels, step, isAsk, count = BOOK_DISPLAY_ROWS) {
  const st = Number(step) > 0 ? Number(step) : 0.01;
  const dec = stepDecimals(st);
  const buckets = new Map();
  for (const lv of (levels || [])) {
    const rawPx = Number(lv.price || 0);
    const sz = Number(lv.size || 0);
    if (rawPx <= 0 || sz <= 0) continue;
    // 卖盘向上归桶、买盘向下归桶，严防最佳买卖价交叉重叠
    const idx = isAsk ? Math.ceil(rawPx / st - 1e-9) : Math.floor(rawPx / st + 1e-9);
    const bucketPx = Number((idx * st).toFixed(dec));
    if (bucketPx <= 0) continue;
    const cur = buckets.get(bucketPx);
    if (cur) {
      cur.size += sz;
      cur.total_usd += rawPx * sz;
    } else {
      buckets.set(bucketPx, { price: bucketPx, size: sz, total_usd: rawPx * sz });
    }
  }
  const sorted = Array.from(buckets.values()).sort((a, b) => isAsk ? (a.price - b.price) : (b.price - a.price)).slice(0, count);
  let cum = 0;
  for (const row of sorted) {
    cum += row.total_usd;
    row.cum_usd = cum;
  }
  return sorted;
}

function ensureBookRowsDOM() {
  if (state.bookDomReady) return;
  const asksBox = $("bookAsks");
  const bidsBox = $("bookBids");
  if (!asksBox || !bidsBox) return;
  const mkRow = (side) => {
    const div = document.createElement("div");
    div.className = `book-row ${side} empty mono`;
    div.innerHTML = `<div class="depth-bg" style="width:0%"></div><span class="b-px ${side === "ask" ? "red" : "green"}">--</span><span class="num b-sz">--</span><span class="num b-total">--</span>`;
    return div;
  };
  asksBox.innerHTML = "";
  bidsBox.innerHTML = "";
  for (let i = 0; i < BOOK_DISPLAY_ROWS; i++) {
    asksBox.appendChild(mkRow("ask"));
    bidsBox.appendChild(mkRow("bid"));
  }
  // 父容器事件委托：高频每秒 4 帧刷新下点击任意价格档位也 100% 响应不丢事件
  const panel = $("bookPanel");
  if (panel && !panel.dataset.delegated) {
    panel.dataset.delegated = "1";
    panel.addEventListener("click", (e) => {
      const row = e.target.closest(".book-row");
      if (!row || !row.dataset.px) return;
      if (state.orderType !== "LIMIT" && state.orderType !== "PULLBACK_MAKER" && state.orderType !== "SFP_FADE") {
        setOrderType("LIMIT");
      }
      $("limitPriceInput").value = row.dataset.px;
      updateOrderEstimates();
    });
  }
  const sel = $("bookGroupSelect");
  if (sel && !sel.dataset.bound) {
    sel.dataset.bound = "1";
    sel.addEventListener("change", () => {
      state.bookGroupStep = Number(sel.value || 0);
      if (state.lastOrderbook) renderOrderbook(state.lastOrderbook, true);
    });
  }
  const modeBtn = $("bookDepthModeBtn");
  if (modeBtn && !modeBtn.dataset.bound) {
    modeBtn.dataset.bound = "1";
    modeBtn.addEventListener("click", () => {
      state.bookDepthCumulative = !state.bookDepthCumulative;
      modeBtn.textContent = state.bookDepthCumulative ? "累计 ($)" : "单档 ($)";
      if (state.lastOrderbook) renderOrderbook(state.lastOrderbook, true);
    });
  }
  state.bookDomReady = true;
}

function updateBookToxicityUI() {
  const bar = $("bookToxicityBar");
  const book = state.lastOrderbook;
  if (!bar || !book || !book.mid) return;
  const amt = Math.max(50, Number($("amountInput")?.value || 500));
  const mid = Number(book.mid || 0);
  const spreadBps = Number(book.spread_bps || 0);
  const calcImpact = (ladder, isBuy) => {
    let rem = amt, cost = 0, qty = 0;
    for (const lv of (ladder || [])) {
      const px = Number(lv.price || 0), sz = Number(lv.size || 0);
      const u = px * sz;
      if (px <= 0 || u <= 0) continue;
      const take = Math.min(rem, u);
      cost += take;
      qty += take / px;
      rem -= take;
      if (rem <= 0.01) break;
    }
    if (qty <= 0 || mid <= 0) return 0;
    const vwap = cost / qty;
    return Math.max(0, isBuy ? ((vwap - mid) / mid * 10000) : ((mid - vwap) / mid * 10000));
  };
  const buyBps = calcImpact(book.asks, true);
  const sellBps = calcImpact(book.bids, false);
  const worstBps = Math.max(buyBps, sellBps);
  const capBps = Number(state.settings.max_slippage_bps || 25);
  if (spreadBps >= 18 || worstBps >= capBps) {
    bar.className = "tox-bar mono danger";
    bar.textContent = `盘口真空 ($${amt} 冲击 ${buyBps.toFixed(1)}/${sellBps.toFixed(1)}bps > ${capBps}bps) 禁裸市价`;
  } else if (spreadBps >= 8 || worstBps >= 12) {
    bar.className = "tox-bar mono warn";
    bar.textContent = `滑点偏高 ($${amt} 买${buyBps.toFixed(1)} / 卖${sellBps.toFixed(1)} bps) 宜用保护IOC`;
  } else {
    bar.className = "tox-bar mono ok";
    bar.textContent = `深度健康 ($${amt} 冲击 买${buyBps.toFixed(1)} / 卖${sellBps.toFixed(1)} bps)`;
  }
}

export function renderOrderbook(book, forceRepaint = false) {
  if (!book) return;
  if (book.coin && String(book.coin).toUpperCase() !== String(state.coin).toUpperCase()) return;
  const bookTs = Number(book.ts_ms || 0);
  if (!forceRepaint && bookTs > 0 && state.lastBookTsMs > 0 && bookTs < state.lastBookTsMs) return;
  if (bookTs > 0) state.lastBookTsMs = bookTs;

  ensureBookRowsDOM();
  syncBookGroupOptions(book);
  state.lastOrderbook = book;

  const titleEl = $("bookPanelTitle");
  if (titleEl) {
    if (state.venue === "us_stock" && book.book_source === "binance_perp") titleEl.textContent = "L2 · BN永续7×24";
    else if (state.venue === "us_stock" && book.book_source === "hyperliquid_xyz") titleEl.textContent = "L2 · HL xyz7×24";
    else if (state.venue === "us_stock") titleEl.textContent = "US 参考盘口";
    else titleEl.textContent = "L2 ORDERBOOK";
  }

  const mid = Number(book.mid || 0);
  const step = state.bookGroupStep > 0 ? state.bookGroupStep : inferBaseTick(book);
  const spreadBps = Number(book.spread_bps || 0);

  if ($("bookSizeHeader")) $("bookSizeHeader").textContent = `数量 (${state.coin})`;
  $("bookSpread").textContent = `点差 ${spreadBps.toFixed(2)} bps`;

  // 多空前10档深度比例条
  let bidPct = Number(book.bid_ratio_pct);
  if (!Number.isFinite(bidPct)) {
    const bSum = (book.bids || []).slice(0, 10).reduce((s, x) => s + Number(x.total_usd || 0), 0);
    const aSum = (book.asks || []).slice(0, 10).reduce((s, x) => s + Number(x.total_usd || 0), 0);
    bidPct = (bSum + aSum) > 0 ? (bSum / (bSum + aSum) * 100) : 50;
  }
  const askPct = Math.max(0, 100 - bidPct);
  if ($("bookBidPct")) $("bookBidPct").textContent = `B ${bidPct.toFixed(0)}%`;
  if ($("bookAskPct")) $("bookAskPct").textContent = `${askPct.toFixed(0)}% A`;
  if ($("bookImbFill")) $("bookImbFill").style.width = `${Math.max(4, Math.min(96, bidPct)).toFixed(1)}%`;

  // 按当前聚合步长合并买8档与卖8档
  const aggAsksNearFirst = aggregateBookLevels(book.asks || [], step, true, BOOK_DISPLAY_ROWS);
  const aggBidsNearFirst = aggregateBookLevels(book.bids || [], step, false, BOOK_DISPLAY_ROWS);

  const valField = state.bookDepthCumulative ? "cum_usd" : "total_usd";
  const maxAskVal = aggAsksNearFirst.reduce((m, r) => Math.max(m, r[valField] || 0), 0);
  const maxBidVal = aggBidsNearFirst.reduce((m, r) => Math.max(m, r[valField] || 0), 0);
  const maxDepth = Math.max(1, maxAskVal, maxBidVal);

  // 卖盘固定 8 行：顶部第 0 行是远端卖8，底部第 7 行紧贴中间价是卖1
  const askNodes = $("bookAsks").children;
  for (let i = 0; i < BOOK_DISPLAY_ROWS; i++) {
    const askIdx = BOOK_DISPLAY_ROWS - 1 - i;
    const r = aggAsksNearFirst[askIdx];
    const node = askNodes[i];
    if (!node) continue;
    const bg = node.children[0], pxEl = node.children[1], szEl = node.children[2], totEl = node.children[3];
    if (r) {
      node.classList.remove("empty");
      node.dataset.px = String(r.price);
      const pct = Math.min(100, ((r[valField] || 0) / maxDepth) * 100);
      bg.style.width = `${pct.toFixed(1)}%`;
      pxEl.textContent = fmtFixedBookPx(r.price, step);
      szEl.textContent = fmtFixedBookSz(r.size, mid);
      totEl.textContent = fmtBookUsdCompact(r[valField]);
    } else {
      node.classList.add("empty");
      delete node.dataset.px;
      bg.style.width = "0%";
      pxEl.textContent = "--";
      szEl.textContent = "--";
      totEl.textContent = "--";
    }
  }

  // 买盘固定 8 行：顶部第 0 行紧贴中间价是买1，底部第 7 行是远端买8
  const bidNodes = $("bookBids").children;
  for (let i = 0; i < BOOK_DISPLAY_ROWS; i++) {
    const r = aggBidsNearFirst[i];
    const node = bidNodes[i];
    if (!node) continue;
    const bg = node.children[0], pxEl = node.children[1], szEl = node.children[2], totEl = node.children[3];
    if (r) {
      node.classList.remove("empty");
      node.dataset.px = String(r.price);
      const pct = Math.min(100, ((r[valField] || 0) / maxDepth) * 100);
      bg.style.width = `${pct.toFixed(1)}%`;
      pxEl.textContent = fmtFixedBookPx(r.price, step);
      szEl.textContent = fmtFixedBookSz(r.size, mid);
      totEl.textContent = fmtBookUsdCompact(r[valField]);
    } else {
      node.classList.add("empty");
      delete node.dataset.px;
      bg.style.width = "0%";
      pxEl.textContent = "--";
      szEl.textContent = "--";
      totEl.textContent = "--";
    }
  }

  // 中间价涨跌方向指示与实时价差
  const midEl = $("bookMid");
  if (mid > 0) {
    if (state.lastMidPx > 0 && mid !== state.lastMidPx) {
      state.lastMidDir = mid > state.lastMidPx ? "up" : "down";
    }
    state.lastMidPx = mid;
    const arrow = state.lastMidDir === "up" ? " ▲" : state.lastMidDir === "down" ? " ▼" : "";
    midEl.textContent = `$${fmtFixedBookPx(mid, inferBaseTick(book))}${arrow}`;
    midEl.className = `book-mid-px ${state.lastMidDir}`;
    hooks.updateLiveCandleWithMid(mid);
  } else {
    midEl.textContent = "--";
    midEl.className = "book-mid-px";
  }
  if ($("bookMidSpread")) {
    const rawSp = (aggAsksNearFirst[0] && aggBidsNearFirst[0]) ? Math.max(0, aggAsksNearFirst[0].price - aggBidsNearFirst[0].price) : Number(book.spread || 0);
    $("bookMidSpread").textContent = mid > 0 ? `价差 $${fmtFixedBookPx(rawSp || inferBaseTick(book), step)} (${spreadBps.toFixed(1)}bps)` : "--";
  }

  updateBookToxicityUI();
}

export function renderReview(rv) {
  if (!rv) return;
  state.review = rv;
  $("rvTotal").textContent = String(rv.total_trades || 0);
  $("rvWinRate").textContent = `${Number(rv.win_rate_pct || 0).toFixed(1)}%`;
  $("rvPf").textContent = Number(rv.profit_factor || 0).toFixed(2);
  const net = Number(rv.net_pnl || 0);
  $("rvNetPnl").textContent = fmtUsd(net, true);
  $("rvNetPnl").className = `mono ${net >= 0 ? "green" : "red"}`;
  const nd = rv.news_driven || { trades: 0, net_pnl: 0 };
  const mo = rv.manual_only || { trades: 0, net_pnl: 0 };
  $("rvNewsStat").textContent = `${nd.trades}笔 · ${fmtUsd(nd.net_pnl, true)}`;
  $("rvManualStat").textContent = `${mo.trades}笔 · ${fmtUsd(mo.net_pnl, true)}`;
  const tags = rv.by_tag || [];
  $("rvTagBody").innerHTML = tags.length ? tags.map((t) => `<tr>
    <td>${escapeHtml(t.tag)}</td>
    <td class="num mono">${t.trades}</td>
    <td class="num mono">${Number(t.win_rate_pct).toFixed(1)}%</td>
    <td class="num mono ${t.net_pnl >= 0 ? "green" : "red"}">${fmtUsd(t.net_pnl, true)}</td>
  </tr>`).join("") : `<tr><td colspan="4" class="empty-cell">完成平仓后自动汇总不同快讯类型的真实战绩</td></tr>`;

  const emp = rv.empirical;
  if (emp && $("empiricalBody")) {
    $("empiricalMeta").textContent = `已追踪 ${emp.total_tracked || 0} 条 · 已回填 ${emp.evaluated_samples || 0} 条`;
    const empRows = [...(emp.by_tag || []).slice(0, 8), ...(emp.by_source || []).slice(0, 5)];
    $("empiricalBody").innerHTML = empRows.length ? empRows.map((e) => {
      const wr = Number(e.win_rate_pct || 0);
      const a5 = Number(e.avg_5m_pct || 0);
      const a15 = Number(e.avg_15m_pct || 0);
      return `<tr>
        <td><strong>${escapeHtml(e.name)}</strong></td>
        <td class="num mono">${e.samples}</td>
        <td class="num mono ${wr >= 55 ? "green" : wr < 42 ? "red" : ""}">${wr.toFixed(1)}%</td>
        <td class="num mono">${a5 >= 0 ? "+" : ""}${a5.toFixed(2)}% / <span class="${a15 >= 0 ? "green" : "red"}">${a15 >= 0 ? "+" : ""}${a15.toFixed(2)}%</span></td>
        <td class="num mono"><span class="green">+${Number(e.avg_mfe_pct || 0).toFixed(2)}%</span> / <span class="red">${Number(e.avg_mae_pct || 0).toFixed(2)}%</span></td>
        <td>${escapeHtml(e.verdict || "")}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="6" class="empty-cell">SQLite WAL 已就绪：新到达的快讯将在 +5m / +15m / +1h 自动生成实证胜率榜</td></tr>`;
  }
}

export function renderPolymarket(snap) {
  if (!snap) return;
  state.polymarket = snap;
  const items = snap.items || [];
  const anom = Number(snap.anomaly_count || 0);
  $("polyBadge").textContent = String(anom > 0 ? `${anom}!` : items.length);
  const wsTag = snap.ws_connected ? `CLOB毫秒WS在线(${snap.ws_events_count || 0}帧)` : "轮询模式";
  $("polyMeta").textContent = `监控 ${snap.total_monitored || items.length} 市场 · ${wsTag} · 黄金窗 ${snap.golden_count || 0} · 阈值 ≥${Number(snap.alert_pp || 4).toFixed(1)}pp`;
  $("polyUpdated").textContent = snap.last_scan_ms ? `更新 ${fmtRelTime(snap.last_scan_ms)}` : (snap.last_error ? `错误: ${snap.last_error}` : "扫描中...");
  const body = $("polyBody");
  if (!items.length) {
    body.innerHTML = `<tr><td colspan="7" class="empty-cell">${snap.last_error ? escapeHtml(snap.last_error) : "暂无高流动性宏观/加密预测市场数据"}</td></tr>`;
    return;
  }
  const qAmt = (state.settings.quick_amounts && state.settings.quick_amounts[0]) || 200;
  body.innerHTML = items.slice(0, 30).map((it) => {
    const fpp = (v) => {
      const n = Number(v || 0);
      const cls = n > 0.2 ? "green" : n < -0.2 ? "red" : "muted";
      return `<span class="${cls}">${n >= 0 ? "+" : ""}${n.toFixed(1)}</span>`;
    };
    const perpChg = it.perp_chg_5m_pct !== null && it.perp_chg_5m_pct !== undefined
      ? `<span class="${it.perp_chg_5m_pct >= 0 ? "green" : "red"}">${it.perp_chg_5m_pct >= 0 ? "+" : ""}${Number(it.perp_chg_5m_pct).toFixed(2)}%</span>`
      : "--";
    const safeU = safeUrl(it.url);
    return `<tr>
      <td class="poly-q" title="${escapeHtml(it.question)}">${escapeHtml(it.question)}</td>
      <td class="num mono"><strong>${Number(it.yes_pct || 0).toFixed(1)}%</strong></td>
      <td class="num mono">${fpp(it.delta_5m_pp)}/${fpp(it.delta_15m_pp)}/${fpp(it.delta_1h_pp)}</td>
      <td class="num mono">${fmtUsd(it.vol24_usd || 0)}</td>
      <td class="mono"><strong>${escapeHtml(it.perp_coin || "BTC")}</strong> ${perpChg}</td>
      <td>${escapeHtml(it.lead_lag_status || "平稳")}</td>
      <td class="actions-col">
        <button class="q-btn long mono" data-pmact="buy" data-coin="${escapeHtml(it.perp_coin || "BTC")}">多</button>
        <button class="q-btn short mono" data-pmact="sell" data-coin="${escapeHtml(it.perp_coin || "BTC")}">空</button>
        <button class="row-btn" data-pmact="ai" data-coin="${escapeHtml(it.perp_coin || "BTC")}" data-q="${escapeHtml(it.question)}">AI</button>
        ${safeU ? `<a class="row-btn" style="text-decoration:none" href="${escapeHtml(safeU)}" target="_blank" rel="noopener noreferrer">↗</a>` : ""}
      </td>
    </tr>`;
  }).join("");

  body.querySelectorAll("[data-pmact]").forEach((btn) => {
    btn.onclick = () => {
      const act = btn.dataset.pmact;
      const coin = btn.dataset.coin || "BTC";
      if (act === "buy") quickOrder(coin, "BUY", qAmt, null);
      else if (act === "sell") quickOrder(coin, "SELL", qAmt, null);
      else if (act === "ai") {
        switchMarket(state.venue, coin, state.interval);
        hooks.switchRightTab("agent");
        $("agentQuestion").value = `Polymarket 预测事件「${btn.dataset.q}」发生赔率变动，结合当前盘口与资金费率是否具备先验交易机会？`;
        runAgentAnalyze();
      }
    };
  });
}

export async function refreshPolymarket(force = false) {
  try {
    const snap = await api(`/api/polymarket/radar?refresh=${force ? 1 : 0}`);
    renderPolymarket(snap);
    if (force) toast(`Polymarket 已刷新：监控 ${snap.total_monitored} 个市场`, "ok");
  } catch (e) {
    if (force) toast(`Polymarket 扫描失败：${e.message}`, "err");
  }
}

export async function refreshReview() {
  try { renderReview(await api("/api/review")); } catch (_) {}
}

export function renderAccount(acct) {
  if (!acct) return;
  state.account = acct;
  const eq = Number(acct.equity || 0);
  const upnl = Number(acct.unrealized_pnl || 0);
  const avail = Number(acct.available_balance || 0);
  $("topEquity").textContent = fmtUsd(eq);
  $("topUpnl").textContent = fmtUsd(upnl, true);
  $("topUpnl").className = `mono upnl-mini ${upnl >= 0 ? "green" : "red"}`;
  $("availText").textContent = `可用 ${fmtUsd(avail)}`;

  const ks = acct.kill_switch;
  const ksActive = Boolean((ks && ks.active) || acct.kill_switch_triggered);
  $("killBadge").classList.toggle("hidden", !ksActive);
  if (ksActive) {
    $("killBadge").textContent = ks && ks.active
      ? `熔断 ${fmtUsd(ks.today_net_pnl, true)}`
      : `实盘熔断 ${Number(acct.daily_pnl_pct || 0).toFixed(2)}%`;
  }

  const positions = acct.positions || [];
  const openOrders = acct.open_orders || [];
  const fills = acct.fills || [];
  const twaps = acct.twap_tasks || [];
  $("posBadge").textContent = String(positions.length);
  $("ordBadge").textContent = String(openOrders.length);
  $("twapBadge").textContent = String(twaps.filter((t) => t.status === "RUNNING").length);

  const posBody = $("positionsBody");
  if (!positions.length) {
    posBody.innerHTML = `<tr><td colspan="9" class="empty-cell">暂无持仓，可在快讯磁带卡片一键开单或在极速下单台开仓</td></tr>`;
  } else {
    posBody.innerHTML = positions.map((p) => {
      const isLong = p.side === "LONG";
      const pnl = Number(p.unrealized_pnl || 0);
      const roe = Number(p.roe_pct || 0);
      const shield = p.breakeven_locked ? "[保本] " : "";
      return `<tr>
        <td><strong class="mono">${escapeHtml(p.coin)}</strong> <span class="muted" style="font-size:10px">${p.venue === "hyperliquid" ? "HL" : "OKX"}</span></td>
        <td><span class="badge ${isLong ? "bull" : "bear"} mono">${shield}${isLong ? "多" : "空"}${Number(p.leverage).toFixed(0)}x</span></td>
        <td class="num mono">${Number(p.qty).toFixed(4)}</td>
        <td class="num mono">$${fmtPrice(p.entry_price)}</td>
        <td class="num mono">$${fmtPrice(p.mark_price)}</td>
        <td class="num mono amber">${p.liq_price ? "$" + fmtPrice(p.liq_price) : "--"}</td>
        <td class="num mono">${p.tp_price ? `<span class="green">${fmtPrice(p.tp_price)}</span>` : "--"}/${p.sl_price ? `<span class="red">${fmtPrice(p.sl_price)}</span>` : "--"}</td>
        <td class="num mono ${pnl >= 0 ? "green" : "red"}">${fmtUsd(pnl, true)}(${roe >= 0 ? "+" : ""}${roe.toFixed(1)}%)</td>
        <td class="actions-col">
          <button class="row-btn" data-pact="tpsl" data-venue="${escapeHtml(p.venue)}" data-coin="${escapeHtml(p.coin)}" data-tp="${escapeHtml(p.tp_price || "")}" data-sl="${escapeHtml(p.sl_price || "")}">改</button>
          <button class="row-btn warn" data-pact="rev" data-venue="${escapeHtml(p.venue)}" data-coin="${escapeHtml(p.coin)}">反手</button>
          <button class="row-btn danger" data-pact="close" data-venue="${escapeHtml(p.venue)}" data-coin="${escapeHtml(p.coin)}">平仓</button>
        </td>
      </tr>`;
    }).join("");

    posBody.querySelectorAll("[data-pact]").forEach((btn) => {
      btn.onclick = async () => {
        const { pact, venue, coin } = btn.dataset;
        if (pact === "tpsl") {
          state.tpslTarget = { venue, coin };
          $("tpslTitle").textContent = `修改 ${coin} 止盈 / 止损`;
          $("tpslTpInput").value = btn.dataset.tp || "";
          $("tpslSlInput").value = btn.dataset.sl || "";
          $("tpslModal").classList.remove("hidden");
        } else if (pact === "rev") {
          try {
            const r = await api("/api/position/reverse", { method: "POST", body: JSON.stringify({ venue, coin }) });
            renderAccount(r.account);
            refreshReview();
            toast(`${coin} 已一键反手`, "ok");
            if (r.tpsl_warning) toast(r.tpsl_warning, "warn");
          } catch (e) { toast(e.message, "err"); }
        } else if (pact === "close") {
          try {
            const r = await api("/api/position/close", { method: "POST", body: JSON.stringify({ venue, coin, pct: 100 }) });
            renderAccount(r.account);
            refreshReview();
            toast(`${coin} 已全平，盈亏 ${fmtUsd(r.realized_pnl || 0, true)}`, "ok");
            if (r.tpsl_warning) toast(r.tpsl_warning, "warn");
          } catch (e) { toast(e.message, "err"); }
        }
      };
    });
  }

  $("openOrdersBody").innerHTML = openOrders.length ? openOrders.map((o) => {
    const otBadge = o.order_type === "PULLBACK_MAKER" ? "回调Maker" : o.order_type === "SFP_FADE" ? "SFP触发" : "限价";
    return `<tr>
    <td class="mono muted">${fmtRelTime(o.time_ms)}</td>
    <td class="mono"><strong>${escapeHtml(o.coin)}</strong> <span class="muted" style="font-size:10px">${otBadge}</span></td>
    <td><span class="badge ${o.side === "BUY" ? "bull" : "bear"}">${o.side === "BUY" ? "买" : "卖"}</span></td>
    <td class="num mono">$${fmtPrice(o.limit_price)}</td>
    <td class="num mono">${fmtUsd(o.amount_usd)}</td>
    <td><button class="row-btn danger" data-cancel-oid="${escapeHtml(o.id)}">撤单</button></td>
  </tr>`;
  }).join("") : `<tr><td colspan="6" class="empty-cell">暂无挂单</td></tr>`;
  $("openOrdersBody").querySelectorAll("[data-cancel-oid]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const r = await api("/api/order/cancel", { method: "POST", body: JSON.stringify({ order_id: btn.dataset.cancelOid }) });
        renderAccount(r.account);
        toast("挂单已撤销", "ok");
      } catch (e) { toast(e.message, "err"); }
    };
  });

  $("fillsBody").innerHTML = fills.length ? fills.map((f) => {
    const rpnl = Number(f.realized_pnl || 0);
    return `<tr>
      <td class="mono muted">${fmtRelTime(f.time_ms)}</td>
      <td class="mono"><strong>${escapeHtml(f.coin)}</strong></td>
      <td><span class="${f.side === "BUY" ? "green" : "red"}">${escapeHtml(f.action)}</span></td>
      <td class="num mono">$${fmtPrice(f.price)}</td>
      <td class="num mono">${fmtUsd(f.notional_usd)}</td>
      <td class="num mono ${rpnl > 0 ? "green" : rpnl < 0 ? "red" : "muted"}">${rpnl !== 0 ? fmtUsd(rpnl, true) : "--"}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="6" class="empty-cell">暂无成交</td></tr>`;

  $("twapBody").innerHTML = twaps.length ? twaps.map((t) => {
    const pct = Math.min(100, Math.round((t.slices_done / Math.max(1, t.slices_total)) * 100));
    return `<tr>
      <td class="mono"><strong>${escapeHtml(t.coin)}</strong></td>
      <td><span class="badge ${t.side === "BUY" ? "bull" : "bear"}">${t.side === "BUY" ? "做多" : "做空"}</span></td>
      <td class="num mono">${fmtUsd(t.total_amount_usd)}</td>
      <td class="num mono">${fmtUsd(t.filled_usd)}</td>
      <td class="mono"><span class="progress-bar"><span class="progress-fill" style="width:${pct}%"></span></span>${t.slices_done}/${t.slices_total}</td>
      <td class="mono">${t.duration_sec}s / ${t.interval_sec}s</td>
      <td>${escapeHtml(t.status)}</td>
      <td>${t.status === "RUNNING" ? `<button class="row-btn danger" data-cancel-twap="${escapeHtml(t.id)}">终止</button>` : "--"}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="8" class="empty-cell">暂无 TWAP 拆单任务</td></tr>`;
  $("twapBody").querySelectorAll("[data-cancel-twap]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const r = await api("/api/twap/cancel", { method: "POST", body: JSON.stringify({ twap_id: btn.dataset.cancelTwap }) });
        renderAccount(r.account);
        toast("TWAP 已终止", "ok");
      } catch (e) { toast(e.message, "err"); }
    };
  });

  hooks.renderPositionLines();
}

// =========================================================================
// 交易与数据交互
// =========================================================================
export function setOrderType(ot) {
  state.orderType = ot;
  document.querySelectorAll("#orderTypeRow .ot-btn").forEach((b) => b.classList.toggle("active", b.dataset.ot === ot));
  const showPriceInput = ot === "LIMIT" || ot === "PULLBACK_MAKER" || ot === "SFP_FADE";
  $("limitPriceRow").classList.toggle("hidden", !showPriceInput);
  $("twapOptionsRow").classList.toggle("hidden", ot !== "TWAP");
  const hint = $("tacticHintBar");
  const lbl = $("limitPriceLabel");
  if (ot === "PROTECTED_IOC") {
    hint.textContent = `滑点保护 IOC：穿透滑点 > ${state.settings.max_slippage_bps || 25}bps 自动拒单，绝不在真空针尖当退出流动性。`;
    hint.classList.remove("hidden");
  } else if (ot === "PULLBACK_MAKER") {
    hint.textContent = "首回调 Maker：留空价格将自动挂在 15m 脉冲波段 0.382 回撤位 (Post-Only 0.01% 低手续费)。";
    hint.classList.remove("hidden");
    if (lbl) lbl.textContent = "回调挂单价 (可留空自动算 0.382)";
    $("limitPriceInput").value = "";
  } else if (ot === "SFP_FADE") {
    hint.textContent = "SFP 衰竭反杀：留空将挂在现价外侧 ±0.35% 突破颈线触发，价格一去不回头则不触发零亏损。";
    hint.classList.remove("hidden");
    if (lbl) lbl.textContent = "反杀触发颈线价 (可留空自动算)";
    $("limitPriceInput").value = "";
  } else {
    hint.classList.add("hidden");
    if (lbl) lbl.textContent = "委托价格";
    if (ot === "LIMIT" && !$("limitPriceInput").value && state.marketDetail?.price) $("limitPriceInput").value = state.marketDetail.price;
  }
  const btnMap = {
    TWAP: ["TWAP 做多", "TWAP 做空"],
    PROTECTED_IOC: ["保护IOC 做多", "保护IOC 做空"],
    PULLBACK_MAKER: ["挂0.382回调多", "挂0.382反弹空"],
    SFP_FADE: ["杀跌SFP反多", "冲高SFP反空"],
  };
  const pair = btnMap[ot] || ["买入 / 做多", "卖出 / 做空"];
  $("buyBtn").textContent = pair[0];
  $("sellBtn").textContent = pair[1];
}

export function updateOrderEstimates() {
  const amt = Number($("amountInput").value || 0);
  const lev = Number($("leverageSlider").value || 10);
  const px = (state.orderType === "LIMIT" && Number($("limitPriceInput").value) > 0) ? Number($("limitPriceInput").value) : Number(state.marketDetail?.price || 0);
  $("leverageVal").textContent = `${lev}x`;
  $("estMargin").textContent = fmtUsd(lev > 0 ? amt / lev : 0);
  $("estLiq").textContent = px > 0 ? `$${fmtPrice(px * Math.max(0, 1 - 0.9 / lev))} / $${fmtPrice(px * (1 + 0.9 / lev))}` : "-- / --";
  updateBookToxicityUI();
}

export async function quickTacticalOrder(coin, side, orderType, amountUsd, newsId = null) {
  try {
    const tp = parseFloat($("tpPctInput").value);
    const sl = parseFloat($("slPctInput").value);
    const lev = Number($("leverageSlider").value || 10);
    const res = await api("/api/order", {
      method: "POST",
      body: JSON.stringify({
        venue: state.venue,
        coin,
        side,
        order_type: orderType,
        amount_usd: amountUsd,
        leverage: lev,
        tp_pct: Number.isFinite(tp) && tp > 0 ? tp : null,
        sl_pct: Number.isFinite(sl) && sl > 0 ? sl : null,
        auto_breakeven: $("autoBeChk").checked,
        news_id: newsId,
        client_oid: makeClientOid("qo"),
      }),
    });
    renderAccount(res.account);
    refreshReview();
    playChime(side === "BUY" ? 1040 : 540, 0.14);
    const actionMsg = (res.order || res.is_resting)
      ? `战术挂单已布设（等待成交）：${coin} ${orderType}${res.order?.limit_price ? ` @ $${fmtPrice(res.order.limit_price)}` : ""}`
      : `战术委托已执行：${coin} ${orderType} ${side === "BUY" ? "做多" : "做空"} ${fmtUsd(amountUsd)}`;
    toast(actionMsg, "ok");
    if (res.tpsl_warning) toast(res.tpsl_warning, "warn");
    if (coin !== state.coin) switchMarket(state.venue, coin, state.interval);
  } catch (e) {
    toast(`${e.message}`, "err");
  }
}

export async function quickOrder(coin, side, amountUsd, newsId = null, slPctOverride = null, tpPctOverride = null) {
  try {
    const tp = tpPctOverride ?? parseFloat($("tpPctInput").value);
    const sl = slPctOverride ?? parseFloat($("slPctInput").value);
    const lev = Number($("leverageSlider").value || 10);
    const res = await api("/api/order", {
      method: "POST",
      body: JSON.stringify({
        venue: state.venue, coin, side, order_type: "MARKET", amount_usd: amountUsd, leverage: lev,
        tp_pct: Number.isFinite(tp) && tp > 0 ? tp : null,
        sl_pct: Number.isFinite(sl) && sl > 0 ? sl : null,
        auto_breakeven: $("autoBeChk").checked,
        news_id: newsId,
        client_oid: makeClientOid("qo"),
      }),
    });
    renderAccount(res.account);
    refreshReview();
    playChime(side === "BUY" ? 980 : 520, 0.14);
    toast(`已成交：${coin} ${side === "BUY" ? "做多" : "做空"} ${fmtUsd(amountUsd)} (${lev}x)`, "ok");
    if (res.tpsl_warning) toast(res.tpsl_warning, "warn");
    if (coin !== state.coin) switchMarket(state.venue, coin, state.interval);
  } catch (e) {
    toast(`下单失败：${e.message}`, "err");
  }
}

export async function quickRiskOrder(coin, side, riskPct, newsId = null) {
  try {
    const cData = await api(`/api/candles?venue=${state.venue}&coin=${coin}&interval=15m&limit=60`);
    const entry = Number(cData.market_detail?.price || 0);
    const atrPct = Math.max(0.4, Math.min(8.0, Number(cData.structure?.atr_pct || 1.0)));
    const slPct = Number((atrPct * 2.0).toFixed(2));
    const tpPct = Number((slPct * 2.2).toFixed(2));
    const slPrice = side === "BUY" ? entry * (1 - slPct / 100) : entry * (1 + slPct / 100);
    const calc = await api("/api/risk-calc", {
      method: "POST",
      body: JSON.stringify({
        equity: Number(state.account?.equity || 10000),
        risk_pct: riskPct,
        entry_price: entry,
        stop_loss_price: slPrice,
        max_leverage: Number($("leverageSlider").value || 10),
      }),
    });
    await quickOrder(coin, side, calc.notional_usd, newsId, slPct, tpPct);
  } catch (e) {
    toast(`动态 R 下单失败：${e.message}`, "err");
  }
}

export async function submitOrder(side, triggerBtn = null) {
  if (triggerBtn) return withPendingBtn(triggerBtn, () => submitOrder(side, null));
  const amt = Number($("amountInput").value || 0);
  const lev = Number($("leverageSlider").value || 10);
  const tp = parseFloat($("tpPctInput").value);
  const sl = parseFloat($("slPctInput").value);
  if (amt <= 0) return toast("请输入有效下单金额", "err");

  try {
    if (state.orderType === "TWAP") {
      const res = await api("/api/twap/start", {
        method: "POST",
        body: JSON.stringify({
          venue: state.venue, coin: state.coin, side, total_amount_usd: amt,
          duration_sec: Number($("twapDuration").value || 60),
          slices: Number($("twapSlices").value || 5),
          leverage: lev, news_id: state.selectedNewsId,
        }),
      });
      renderAccount(res.account);
      toast(`TWAP 已启动：${state.coin} ${side === "BUY" ? "做多" : "做空"} ${fmtUsd(amt)}`, "ok");
      return;
    }

    const payload = {
      venue: state.venue, coin: state.coin, side, order_type: state.orderType,
      amount_usd: amt, leverage: lev,
      tp_pct: Number.isFinite(tp) && tp > 0 ? tp : null,
      sl_pct: Number.isFinite(sl) && sl > 0 ? sl : null,
      auto_breakeven: $("autoBeChk").checked,
      news_id: state.selectedNewsId,
      client_oid: makeClientOid("sub"),
    };
    if (state.orderType === "LIMIT") payload.limit_price = Number($("limitPriceInput").value || 0);
    else if ((state.orderType === "PULLBACK_MAKER" || state.orderType === "SFP_FADE") && Number($("limitPriceInput").value) > 0) {
      payload.limit_price = Number($("limitPriceInput").value);
    }
    const res = await api("/api/order", { method: "POST", body: JSON.stringify(payload) });
    renderAccount(res.account);
    refreshReview();
    playChime(side === "BUY" ? 980 : 520, 0.14);
    const isPending = Boolean(res.order || res.is_resting);
    const limitLbl = res.order?.limit_price ? ` (@ $${fmtPrice(res.order.limit_price)})` : (payload.limit_price ? ` (@ $${fmtPrice(payload.limit_price)})` : "");
    const statusText = isPending
      ? `限价单已挂出等待成交${limitLbl}`
      : (state.settings.trade_mode === "paper" || res.order_status === "FILLED" ? "已成交" : "委托已提交");
    toast(`${statusText}：${state.coin} ${side === "BUY" ? "做多" : "做空"} ${fmtUsd(amt)}`, "ok");
    if (res.tpsl_warning) toast(res.tpsl_warning, "warn");
  } catch (e) {
    toast(`下单失败：${e.message}`, "err");
  }
}

export function updateAgentContextLabel(item) {
  const label = $("agentCtx").querySelector(".ctx-label");
  if (item) {
    label.textContent = `上下文：[${item.score}分] ${item.title.slice(0, 26)}...`;
    $("agentCtxClear").classList.remove("hidden");
  } else {
    label.textContent = `上下文：${state.coin} 实时盘口与筹码结构`;
    $("agentCtxClear").classList.add("hidden");
  }
}

export function sendNewsToAgent(item) {
  state.selectedNewsId = item.id;
  updateAgentContextLabel(item);
  hooks.switchRightTab("agent");
  $("workspaceRoot").dataset.mpane = "agent";
  hooks.syncMobileNav("agent");
  runAgentAnalyze();
}

export async function runAgentAnalyze() {
  const btn = $("agentAnalyzeBtn");
  btn.disabled = true;
  $("agentOutput").textContent = "正在分析当前筹码结构、资金费率与选中快讯...";
  try {
    const r = await api("/api/agent/analyze", {
      method: "POST",
      body: JSON.stringify({ venue: state.venue, coin: state.coin, news_id: state.selectedNewsId, question: $("agentQuestion").value.trim() }),
    });
    $("agentOutput").textContent = r.reply || "无返回内容";
  } catch (e) {
    $("agentOutput").textContent = `分析失败：${e.message}`;
  } finally {
    btn.disabled = false;
  }
}

export async function switchMarket(venue, coin, interval) {
  const reqSeq = ++state.marketSeq;
  const venueChanged = state.venue !== venue;
  let targetCoin = normalizeCoin(coin);
  const shortUp = targetCoin.replace(/^xyz:/i, "").toUpperCase();

  // 跨频道智能标的对齐：加密 <-> 美股 / BN美股永续 / HL xyz 永续 零摩擦切换
  if (venueChanged) {
    if (venue === "us_stock") {
      targetCoin = US_STOCK_SET.has(shortUp) ? shortUp : "NVDA";
    } else if (venue === "binance_perp") {
      targetCoin = shortUp;
    } else if (venue === "hyperliquid") {
      if (state.venue === "us_stock" && HL_XYZ_STOCK_SET.has(shortUp)) {
        targetCoin = `xyz:${shortUp}`;
      } else if (state.venue === "us_stock") {
        targetCoin = "BTC";
      }
    } else if (venue === "okx" || venue === "binance_spot") {
      if (state.venue === "us_stock" || targetCoin.startsWith("xyz:")) {
        targetCoin = "BTC";
      }
    }
  }

  const coinChanged = state.coin !== targetCoin || venueChanged;
  state.venue = venue;
  state.coin = targetCoin;
  state.interval = interval;
  if (coinChanged) {
    state.lastBookTsMs = 0;
    state.lastWsBookPerf = 0;
    state.lastMidPx = 0;
    state.lastMidDir = "";
    state.bookGroupCoin = "";
    state.bookGroupStep = 0;
  }
  localStorage.setItem("nl_venue", state.venue);
  localStorage.setItem("nl_coin", state.coin);
  localStorage.setItem("nl_interval", state.interval);
  $("markerPopover").classList.add("hidden");
  if (!state.selectedNewsId) updateAgentContextLabel(null);
  // 0ms 乐观渲染目标币顶栏价格（来自内存市场的快照）
  const cachedM = !venueChanged
    ? state.markets.find((m) => String(m.coin).toUpperCase() === state.coin.toUpperCase())
    : null;
  if (cachedM && cachedM.price > 0) {
    state.marketDetail = { ...cachedM };
    renderHeader();
  } else {
    renderHeader();
  }
  if (state.lockCoin) hooks.renderNewsFeed();

  // 仅跨通道切换时并行拉取目标通道市场列表，同通道高频切币保持 0 冗余开销
  if (venueChanged) {
    api(`/api/markets?venue=${encodeURIComponent(venue)}`)
      .then((res) => {
        if (state.venue === venue && Array.isArray(res?.markets)) {
          state.markets = res.markets;
        }
      })
      .catch(() => {});
  }

  // 若 WS 通道就绪，直接发送单帧极速 switch 指令（服务端内存命中 <0.3ms）
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    try {
      state.ws.send(JSON.stringify({ type: "switch", venue, coin: state.coin, interval, req_seq: reqSeq }));
      return;
    } catch (_) {}
  }

  try {
    const sw = await api(`/api/switch?venue=${encodeURIComponent(venue)}&coin=${encodeURIComponent(state.coin)}&interval=${encodeURIComponent(interval)}`);
    if (reqSeq !== state.marketSeq) return;
    if (sw.coin) state.coin = normalizeCoin(sw.coin);
    if (Array.isArray(sw.markets) && sw.markets.length) state.markets = sw.markets;
    state.marketDetail = sw.market_detail || state.marketDetail;
    state.candles = sw.candles?.candles || [];
    state.ema50 = sw.candles?.ema50 || [];
    state.ema200 = sw.candles?.ema200 || [];
    state.structure = sw.candles?.structure || {};
    state.whaleTrades = sw.whale_trades || [];
    state.smartMoneyOverlay = sw.smart_money_overlay || null;
    hooks.renderBasisPill(sw.basis);
    renderHeader();
    hooks.renderChartData(true);
    hooks.renderCoinSpotlight(state.smartMoneyOverlay);
    renderOrderbook(unpackBookPayload(sw.orderbook), true);
    if (state.orderType === "LIMIT") $("limitPriceInput").value = state.marketDetail?.price || "";
  } catch (e) {
    if (reqSeq === state.marketSeq) toast(`切换行情失败：${e.message}`, "err");
  }
}

export async function pollOrderbook() {
  if (!state.started) return;
  // Hyperliquid WS 正常高频推流时跳过 HTTP 轮询，杜绝慢 HTTP 旧快照覆盖新 WS 盘口造成回跳闪烁
  if (state.venue === "hyperliquid" && (performance.now() - state.lastWsBookPerf < 2600)) {
    return;
  }
  const reqSeq = state.marketSeq;
  try {
    const b = await api(`/api/orderbook?venue=${state.venue}&coin=${state.coin}&depth=20`);
    if (reqSeq !== state.marketSeq) return;
    renderOrderbook(unpackBookPayload(b));
    if (b.mid > 0) {
      $("tickerPrice").textContent = `$${fmtPrice(b.mid)}`;
      if (state.marketDetail) state.marketDetail.price = b.mid;
    }
  } catch (_) {}
}

export async function pollCandlesLight() {
  if (!state.started) return;
  try {
    const c = await api(`/api/candles?venue=${state.venue}&coin=${state.coin}&interval=${state.interval}&limit=120`);
    if (c.candles && c.candles.length) {
      state.candles = c.candles;
      state.ema50 = c.ema50 || [];
      state.ema200 = c.ema200 || [];
      state.structure = c.structure || state.structure;
      if (c.whale_trades) state.whaleTrades = c.whale_trades;
      if (c.market_detail) state.marketDetail = c.market_detail;
      renderHeader();
      hooks.renderChartData(false);
    }
  } catch (_) {}
}

export function checkAlertRule(item) {
  if (state.excludePoly && isPolyNewsItem(item)) return;
  if (state.excludeSmartMoney && isSmartMoneyNewsItem(item)) return;
  if (!$("alertEnabled").checked) return;
  const minScore = Number($("alertMinScore").value || 80);
  const kws = $("alertKeywords").value.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
  const text = `${item.title} ${item.tag} ${(item.coins || []).join(" ")}`.toLowerCase();
  const hitKw = kws.length > 0 && kws.some((k) => text.includes(k));
  if (Number(item.score || 0) >= minScore || hitKw) {
    playChime(1046, 0.22);
    toast(`策略报警 [${item.score}分] ${item.title.slice(0, 54)}`, "alert");
  }
}

