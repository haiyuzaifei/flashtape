/* FlashTape V5 ES Module — 终端入口编排、事件绑定、全键盘反射热键与启动 */

import {
  $,
  api,
  escapeHtml,
  fmtPrice,
  fmtUsd,
  hooks,
  hydrateFromHotCache,
  playChime,
  saveHotCache,
  showAuthOverlay,
  state,
  toast,
  unpackBookPayload,
  updateMacroClock,
} from "./store.js?v=5.6";
import {
  applyChartTheme,
  getChartInstance,
  initChart,
  renderBasisPill,
  renderChartData,
  renderChartMarkers,
  renderPositionLines,
  renderSmartMoneyLines,
  renderVpLines,
  resizeChart,
  updateLiveCandleWithMid,
} from "./chart.js?v=5.6";
import {
  releaseTapeFreeze,
  renderNewsFeed,
  syncExcludePolyUI,
  updateTapeFreezeBar,
} from "./tape.js?v=5.6";
import {
  checkAlertRule,
  pollCandlesLight,
  pollOrderbook,
  quickOrder,
  quickRiskOrder,
  quickTacticalOrder,
  refreshPolymarket,
  refreshReview,
  renderAccount,
  renderHeader,
  renderOrderbook,
  renderPolymarket,
  renderPresets,
  renderReview,
  renderSymbolDropdown,
  runAgentAnalyze,
  sendNewsToAgent,
  setOrderType,
  submitOrder,
  switchMarket,
  updateAgentContextLabel,
  updateOrderEstimates,
} from "./order.js?v=5.6";
import {
  bindLayoutAndPalette,
  bindThemeWorkshop,
  openCmdPalette,
  openSettingsModal,
  switchRightTab,
  syncMobileNav,
} from "./layout.js?v=5.6";
import {
  initSmartMoneyUI,
  onSmartMoneyAlert,
  openSmartMoneyTab,
  refreshSmartMoneyTab,
  renderCoinSpotlight,
  syncExcludeSmUI,
} from "./smart_money.js?v=5.6";
import { connectWS } from "./ws.js?v=5.6";

Object.assign(hooks, {
  renderNewsFeed,
  updateTapeFreezeBar,
  renderChartData,
  renderChartMarkers,
  renderPositionLines,
  renderSmartMoneyLines,
  renderCoinSpotlight,
  onSmartMoneyAlert,
  openSmartMoneyTab,
  renderBasisPill,
  updateLiveCandleWithMid,
  resizeChart,
  applyChartTheme,
  renderHeader,
  renderPresets,
  renderOrderbook,
  renderAccount,
  renderReview,
  renderPolymarket,
  refreshReview,
  switchMarket,
  quickOrder,
  quickRiskOrder,
  quickTacticalOrder,
  submitOrder,
  updateAgentContextLabel,
  sendNewsToAgent,
  checkAlertRule,
  openSettingsModal,
  switchRightTab,
  syncMobileNav,
});

async function bindEvents() {
  $("authForm").onsubmit = async (e) => {
    e.preventDefault();
    const pw = $("authPasswordInput").value;
    try {
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ password: pw }) });
      $("authOverlay").classList.add("hidden");
      $("authPasswordInput").value = "";
      await startApp();
    } catch (err) {
      showAuthOverlay(err.message || "密码错误");
    }
  };

  document.querySelectorAll("#venueSwitch .seg-btn").forEach((btn) => {
    btn.onclick = () => switchMarket(btn.dataset.venue, state.coin, state.interval);
  });

  $("symbolTrigger").onclick = (e) => {
    e.stopPropagation();
    const dd = $("symbolDropdown");
    dd.classList.toggle("hidden");
    if (!dd.classList.contains("hidden")) {
      renderSymbolDropdown("");
      $("symbolSearch").value = "";
      $("symbolSearch").focus();
    }
  };
  $("symbolSearch").oninput = (e) => renderSymbolDropdown(e.target.value);
  $("symbolSearch").onkeydown = (e) => {
    if (e.key === "Enter") {
      const q = $("symbolSearch").value.trim();
      if (q) {
        $("symbolDropdown").classList.add("hidden");
        switchMarket(state.venue, q, state.interval);
      }
    }
  };
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".symbol-picker-wrap")) $("symbolDropdown").classList.add("hidden");
  });

  const updateSoundBtn = () => {
    $("soundToggle").textContent = state.soundEnabled ? "声音:开" : "声音:关";
    $("soundToggle").classList.toggle("active", state.soundEnabled);
  };
  updateSoundBtn();
  $("soundToggle").onclick = () => {
    state.soundEnabled = !state.soundEnabled;
    localStorage.setItem("nl_sound", state.soundEnabled ? "1" : "0");
    updateSoundBtn();
    if (state.soundEnabled) playChime(880, 0.1);
  };

  $("killBadge").onclick = async () => {
    if (!confirm("确认手动解除今日单日亏损熔断锁吗？请务必冷静控制仓位！")) return;
    try {
      const r = await api("/api/risk/unlock-today", { method: "POST" });
      renderAccount(r.account);
      toast("已解锁今日熔断锁", "ok");
    } catch (e) { toast(e.message, "err"); }
  };

  $("quickModeToggle").onclick = async () => {
    const next = state.settings.quick_mode === "risk_r" ? "usd" : "risk_r";
    state.settings.quick_mode = next;
    renderHeader();
    renderNewsFeed();
    try { await api("/api/settings", { method: "POST", body: JSON.stringify({ quick_mode: next }) }); } catch (_) {}
  };

  $("lockCoinBtn").onclick = () => {
    state.lockCoin = !state.lockCoin;
    $("lockCoinBtn").classList.toggle("active", state.lockCoin);
    renderNewsFeed();
  };
  const applyExcludePoly = (enabled, notify = true) => {
    state.excludePoly = Boolean(enabled);
    localStorage.setItem("nl_exclude_poly", state.excludePoly ? "1" : "0");
    if (state.excludePoly && state.sourceGroup === "poly") {
      state.sourceGroup = "all";
      document.querySelectorAll("#groupFilter .chip").forEach((x) => x.classList.toggle("active", x.dataset.group === "all"));
    }
    syncExcludePolyUI();
    renderNewsFeed();
    renderChartMarkers();
    if (notify) {
      toast(
        state.excludePoly
          ? "已从全部快讯中隐藏 Polymarket（仅当前浏览器生效）"
          : "已恢复在全部快讯中显示 Polymarket",
        "info"
      );
    }
  };
  syncExcludePolyUI();
  if ($("excludePolyBtn")) {
    $("excludePolyBtn").onclick = () => applyExcludePoly(!state.excludePoly, true);
  }
  if ($("cfgExcludePolyChk")) {
    $("cfgExcludePolyChk").onchange = (e) => applyExcludePoly(Boolean(e.target.checked), true);
  }
  const applyExcludeSm = (enabled, notify = true) => {
    state.excludeSmartMoney = Boolean(enabled);
    localStorage.setItem("nl_exclude_sm", state.excludeSmartMoney ? "1" : "0");
    if (state.excludeSmartMoney && state.sourceGroup === "smart_money") {
      state.sourceGroup = "all";
      document.querySelectorAll("#groupFilter .chip").forEach((x) => x.classList.toggle("active", x.dataset.group === "all"));
    }
    syncExcludeSmUI();
    renderNewsFeed();
    renderChartMarkers();
    if (notify) {
      toast(
        state.excludeSmartMoney
          ? "已从全部快讯中隐藏聪明钱异动（仅当前浏览器生效）"
          : "已恢复在全部快讯中显示聪明钱异动",
        "info"
      );
    }
  };
  syncExcludeSmUI();
  if ($("excludeSmBtn")) {
    $("excludeSmBtn").onclick = () => applyExcludeSm(!state.excludeSmartMoney, true);
  }
  $("newsSearch").oninput = (e) => { state.searchQuery = e.target.value; renderNewsFeed(); };
  document.querySelectorAll("#scoreFilter .chip").forEach((c) => {
    c.onclick = () => {
      document.querySelectorAll("#scoreFilter .chip").forEach((x) => x.classList.remove("active"));
      c.classList.add("active");
      state.minScore = Number(c.dataset.score || 0);
      renderNewsFeed();
    };
  });
  document.querySelectorAll("#groupFilter .chip").forEach((c) => {
    c.onclick = () => {
      document.querySelectorAll("#groupFilter .chip").forEach((x) => x.classList.remove("active"));
      c.classList.add("active");
      state.sourceGroup = c.dataset.group;
      renderNewsFeed();
    };
  });

  document.querySelectorAll("#intervalBar .tf-btn").forEach((b) => {
    b.onclick = () => switchMarket(state.venue, state.coin, b.dataset.iv);
  });
  $("toggleNewsMarkers").onchange = () => renderChartMarkers();
  $("toggleWhaleMarkers").onchange = () => renderChartMarkers();
  $("toggleVpLines").onchange = () => renderVpLines();
  window.NL_SWITCH_COIN = (coin) => switchMarket(state.venue, coin, state.interval);
  $("togglePosLines").onchange = () => renderPositionLines();
  if ($("toggleSmLines")) $("toggleSmLines").onchange = () => renderSmartMoneyLines();
  $("toggleEma").onchange = () => renderChartData(false);
  $("popClose").onclick = () => $("markerPopover").classList.add("hidden");

  document.querySelectorAll("#bottomTabs .tab-btn").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll("#bottomTabs .tab-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${b.dataset.tab}`));
      if (b.dataset.tab === "review") refreshReview();
      if (b.dataset.tab === "poly") refreshPolymarket(false);
      if (b.dataset.tab === "wallet") refreshSmartMoneyTab();
    };
  });
  document.querySelectorAll("#rightTabs .tab-btn").forEach((b) => {
    b.onclick = () => switchRightTab(b.dataset.rtab);
  });
  document.querySelectorAll("#mobileNav .mnav-btn").forEach((b) => {
    b.onclick = () => {
      const mp = b.dataset.mpane;
      $("workspaceRoot").dataset.mpane = mp;
      syncMobileNav(mp);
      if (mp === "order") switchRightTab("order");
      if (mp === "agent") switchRightTab("agent");
      if (mp === "chart" && getChartInstance()) requestAnimationFrame(() => getChartInstance()?.timeScale().fitContent());
    };
  });

  document.querySelectorAll("#orderTypeRow .ot-btn").forEach((b) => { b.onclick = () => setOrderType(b.dataset.ot); });
  $("fillMidBtn").onclick = () => { if (state.marketDetail?.price) $("limitPriceInput").value = state.marketDetail.price; updateOrderEstimates(); };
  $("amountInput").oninput = updateOrderEstimates;
  $("limitPriceInput").oninput = updateOrderEstimates;
  $("leverageSlider").oninput = updateOrderEstimates;

  const savedTp = localStorage.getItem("nl_tp_pct");
  const savedSl = localStorage.getItem("nl_sl_pct");
  if (savedTp !== null) $("tpPctInput").value = savedTp;
  if (savedSl !== null) $("slPctInput").value = savedSl;
  $("tpPctInput").onchange = (e) => localStorage.setItem("nl_tp_pct", e.target.value);
  $("slPctInput").onchange = (e) => localStorage.setItem("nl_sl_pct", e.target.value);

  $("riskToggleBtn").onclick = () => {
    const body = $("riskBody");
    body.classList.toggle("hidden");
    $("riskToggleBtn").textContent = body.classList.contains("hidden") ? "展开计算" : "收起";
    if (!body.classList.contains("hidden") && !$("riskSlPriceInput").value && state.marketDetail?.price) {
      $("riskSlPriceInput").value = (state.marketDetail.price * 0.98).toFixed(2);
    }
  };
  $("riskCalcBtn").onclick = async () => {
    try {
      const entry = state.orderType === "LIMIT" && Number($("limitPriceInput").value) > 0 ? Number($("limitPriceInput").value) : Number(state.marketDetail?.price || 0);
      const r = await api("/api/risk-calc", {
        method: "POST",
        body: JSON.stringify({
          equity: Number(state.account?.equity || 10000),
          risk_pct: Number($("riskPctInput").value || 1.0),
          entry_price: entry,
          stop_loss_price: Number($("riskSlPriceInput").value || 0),
          max_leverage: Number($("leverageSlider").value || 10),
        }),
      });
      $("amountInput").value = r.notional_usd;
      $("slPctInput").value = r.sl_distance_pct;
      updateOrderEstimates();
      $("riskResult").textContent = `建议 ${r.direction === "LONG" ? "做多" : "做空"} $${r.notional_usd} (${r.qty} ${state.coin}，实际 ${r.effective_leverage}x，风险 $${r.risk_usd})`;
    } catch (e) { toast(e.message, "err"); }
  };

  $("buyBtn").onclick = () => submitOrder("BUY", $("buyBtn"));
  $("sellBtn").onclick = () => submitOrder("SELL", $("sellBtn"));
  $("agentCtxClear").onclick = () => { state.selectedNewsId = null; updateAgentContextLabel(null); renderNewsFeed(); };
  $("agentAnalyzeBtn").onclick = runAgentAnalyze;

  initSmartMoneyUI();

  $("polyRefreshBtn").onclick = () => refreshPolymarket(true);
  $("presetGeminiBtn").onclick = () => {
    $("cfgLlmUrl").value = "https://generativelanguage.googleapis.com/v1beta/openai";
    $("cfgLlmModel").value = "gemini-2.5-flash";
    $("cfgLlmKey").focus();
    toast("已填入 Gemini 2.5 Flash 预设，请粘贴 API Key 后点测试", "ok");
  };
  if ($("presetOpenaiBtn")) {
    $("presetOpenaiBtn").onclick = () => {
      $("cfgLlmUrl").value = "https://api.openai.com/v1";
      $("cfgLlmModel").value = "gpt-4o-mini";
      $("cfgLlmKey").focus();
      toast("已填入 OpenAI GPT-4o-mini 预设，请粘贴 API Key 后点测试", "ok");
    };
  }
  $("presetBailianBtn").onclick = () => {
    $("cfgLlmUrl").value = "https://dashscope.aliyuncs.com/compatible-mode/v1";
    $("cfgLlmModel").value = "qwen-plus";
    $("cfgLlmKey").focus();
    toast("已填入阿里云百炼预设", "ok");
  };
  $("testLlmBtn").onclick = async () => {
    const box = $("llmTestMsg");
    box.className = "llm-test-msg";
    box.textContent = "正在测试 AI 连通性...";
    try {
      const body = {
        llm_base_url: $("cfgLlmUrl").value.trim() || null,
        llm_model: $("cfgLlmModel").value.trim() || null,
        llm_api_key: $("cfgLlmKey").value.trim() || null,
      };
      const r = await api("/api/llm/test", { method: "POST", body: JSON.stringify(body) });
      box.className = "llm-test-msg ok";
      box.textContent = `连接成功：模型 ${r.model} · 延迟 ${r.latency_ms}ms · 回复: ${r.reply_preview}`;
    } catch (e) {
      box.className = "llm-test-msg err";
      box.textContent = `测试失败：${e.message}`;
    }
  };

  $("settingsBtn").onclick = openSettingsModal;
  $("settingsClose").onclick = () => $("settingsModal").classList.add("hidden");
  $("settingsCancel").onclick = () => $("settingsModal").classList.add("hidden");
  $("settingsSave").onclick = async () => {
    try {
      const qa = ["cfgQa0", "cfgQa1", "cfgQa2", "cfgQa3"].map((id) => Number($(id).value)).filter((n) => n > 0);
      const payload = {
        trade_mode: $("cfgTradeMode").value,
        daily_max_loss_pct: Number($("cfgMaxLossPct").value || 0),
        okx_simulated: $("cfgOkxSim").checked,
        binance_testnet: Boolean($("cfgBnTestnet")?.checked ?? true),
        hl_wallet_address: $("cfgHlAddr").value.trim(),
        llm_base_url: $("cfgLlmUrl").value.trim(),
        llm_model: $("cfgLlmModel").value.trim(),
        poly_alert_pp: Number($("cfgPolyAlertPp").value || 4.0),
        max_slippage_bps: Number($("cfgMaxSlipBps")?.value || 25.0),
        tilt_guard_enabled: Boolean($("cfgTiltGuardChk")?.checked),
        tg_chat_id: $("cfgTgChatId").value.trim(),
        tg_min_score: Number($("cfgTgMinScore").value || 80),
      };
      if (qa.length === 4) payload.quick_amounts = qa;
      if ($("cfgAuthPw").value.trim()) payload.auth_password = $("cfgAuthPw").value.trim();
      if ($("cfgTgToken").value.trim()) payload.tg_bot_token = $("cfgTgToken").value.trim();
      if ($("cfgOkxKey").value.trim()) payload.okx_api_key = $("cfgOkxKey").value.trim();
      if ($("cfgOkxSecret").value.trim()) payload.okx_secret_key = $("cfgOkxSecret").value.trim();
      if ($("cfgOkxPass").value.trim()) payload.okx_passphrase = $("cfgOkxPass").value.trim();
      if ($("cfgBnKey")?.value.trim()) payload.binance_api_key = $("cfgBnKey").value.trim();
      if ($("cfgBnSecret")?.value.trim()) payload.binance_secret_key = $("cfgBnSecret").value.trim();
      if ($("cfgBnFapiUrl")?.value.trim()) payload.binance_fapi_url = $("cfgBnFapiUrl").value.trim();
      if ($("cfgHlAgentPk").value.trim()) payload.hl_agent_private_key = $("cfgHlAgentPk").value.trim();
      if ($("cfgLlmKey").value.trim()) payload.llm_api_key = $("cfgLlmKey").value.trim();

      const r = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      state.settings = r.settings;
      if ($("cfgExcludePolyChk")) {
        const nextEx = Boolean($("cfgExcludePolyChk").checked);
        state.excludePoly = nextEx;
        localStorage.setItem("nl_exclude_poly", nextEx ? "1" : "0");
        if (nextEx && state.sourceGroup === "poly") {
          state.sourceGroup = "all";
          document.querySelectorAll("#groupFilter .chip").forEach((x) => x.classList.toggle("active", x.dataset.group === "all"));
        }
        syncExcludePolyUI();
      }
      renderPresets();
      renderNewsFeed();
      renderChartMarkers();
      renderHeader();
      renderAccount(r.account);
      $("settingsModal").classList.add("hidden");
      toast("设置已保存并生效", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  $("resetPaperBtn").onclick = async () => {
    try {
      const r = await api("/api/settings", { method: "POST", body: JSON.stringify({ reset_paper_equity: 10000 }) });
      renderAccount(r.account);
      refreshReview();
      toast("模拟盘已重置为 $10,000", "ok");
    } catch (e) { toast(e.message, "err"); }
  };

  $("tpslClose").onclick = () => $("tpslModal").classList.add("hidden");
  $("tpslCancel").onclick = () => $("tpslModal").classList.add("hidden");
  $("tpslSave").onclick = async () => {
    if (!state.tpslTarget) return;
    try {
      const tpVal = $("tpslTpInput").value.trim();
      const slVal = $("tpslSlInput").value.trim();
      const r = await api("/api/position/tpsl", {
        method: "POST",
        body: JSON.stringify({
          venue: state.tpslTarget.venue, coin: state.tpslTarget.coin,
          tp_price: tpVal ? Number(tpVal) : null, sl_price: slVal ? Number(slVal) : null,
        }),
      });
      renderAccount(r.account);
      $("tpslModal").classList.add("hidden");
      toast(`${state.tpslTarget.coin} TP/SL 已更新`, "ok");
    } catch (e) { toast(e.message, "err"); }
  };

  bindThemeWorkshop();
  bindLayoutAndPalette();
  if ($("tapeFreezeBar")) {
    $("tapeFreezeBar").onclick = () => {
      state.tapeHoverFrozen = false;
      releaseTapeFreeze();
      $("newsFeed")?.scrollTo({ top: 0, behavior: "smooth" });
    };
  }

  if ($("hotkeyHelpBtn")) $("hotkeyHelpBtn").onclick = () => $("hotkeyModal")?.classList.remove("hidden");
  if ($("hotkeyClose")) $("hotkeyClose").onclick = () => $("hotkeyModal")?.classList.add("hidden");
  $("hotkeyModal")?.addEventListener("click", (e) => { if (e.target.id === "hotkeyModal") $("hotkeyModal").classList.add("hidden"); });

  // 全键盘反射级战舱热键 (Cmd/Ctrl+K, /, [/]/j/k, 1-4, Shift+B/S, b, r, x)
  document.addEventListener("keydown", async (e) => {
    const key = e.key;
    if ((e.metaKey || e.ctrlKey) && key.toLowerCase() === "k") {
      e.preventDefault();
      openCmdPalette();
      return;
    }
    if (key === "Escape") {
      $("cmdPaletteModal")?.classList.add("hidden");
      $("themeModal")?.classList.add("hidden");
      $("symbolDropdown")?.classList.add("hidden");
      $("hotkeyModal")?.classList.add("hidden");
      $("markerPopover")?.classList.add("hidden");
      return;
    }
    const tag = (document.activeElement?.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (!$("authOverlay")?.classList.contains("hidden") || !$("settingsModal")?.classList.contains("hidden")) return;

    if (key === "/") {
      e.preventDefault();
      $("symbolDropdown").classList.remove("hidden");
      renderSymbolDropdown("");
      $("symbolSearch").value = "";
      $("symbolSearch").focus();
    } else if (key === "[" || key === "k" || key === "]" || key === "j") {
      const cards = Array.from(document.querySelectorAll("#newsFeed .news-card"));
      if (!cards.length) return;
      const curIdx = cards.findIndex((c) => c.dataset.nid === state.selectedNewsId);
      const dir = (key === "]" || key === "j") ? 1 : -1;
      const nextIdx = curIdx < 0 ? 0 : Math.max(0, Math.min(cards.length - 1, curIdx + dir));
      const nid = cards[nextIdx].dataset.nid;
      const item = state.news.find((x) => x.id === nid);
      if (item) {
        state.selectedNewsId = item.id;
        if (item.coins && item.coins.length > 0) switchMarket(state.venue, item.coins[0], state.interval);
        updateAgentContextLabel(item);
        renderNewsFeed();
        cards[nextIdx]?.scrollIntoView({ block: "nearest" });
      }
    } else if (["1", "2", "3", "4"].includes(key)) {
      const amts = state.settings.quick_amounts || [200, 500, 1000, 2500];
      const v = amts[Number(key) - 1];
      if (v) { $("amountInput").value = v; updateOrderEstimates(); toast(`预设金额档位 ${key}: $${v}`, "info"); }
    } else if (e.shiftKey && key.toUpperCase() === "B") {
      e.preventDefault();
      submitOrder("BUY");
    } else if (e.shiftKey && key.toUpperCase() === "S") {
      e.preventDefault();
      submitOrder("SELL");
    } else if (key === "b") {
      const pos = (state.account?.positions || []).find((p) => p.coin === state.coin && p.venue === state.venue);
      if (!pos) return toast(`当前无 ${state.coin} 持仓`, "warn");
      const bePx = Number(pos.entry_price) * (pos.side === "LONG" ? 1.0008 : 0.9992);
      try {
        const r = await api("/api/position/tpsl", { method: "POST", body: JSON.stringify({ venue: pos.venue, coin: pos.coin, tp_price: pos.tp_price, sl_price: bePx }) });
        renderAccount(r.account);
        toast(`${pos.coin} 止损已一键推至保本位 $${fmtPrice(bePx)}`, "ok");
      } catch (err) { toast(err.message, "err"); }
    } else if (key === "r") {
      const pos = (state.account?.positions || []).find((p) => p.coin === state.coin && p.venue === state.venue);
      if (!pos) return toast(`当前无 ${state.coin} 持仓`, "warn");
      if (state.settings.trade_mode !== "paper" && !confirm(`确认实盘原子反手 ${pos.coin} 吗？`)) return;
      try {
        const r = await api("/api/position/reverse", { method: "POST", body: JSON.stringify({ venue: pos.venue, coin: pos.coin }) });
        renderAccount(r.account);
        refreshReview();
        toast(`${pos.coin} 已一键原子反手`, "ok");
      } catch (err) { toast(err.message, "err"); }
    } else if (key === "x") {
      const pos = (state.account?.positions || []).find((p) => p.coin === state.coin && p.venue === state.venue);
      if (!pos) return toast(`当前无 ${state.coin} 持仓`, "warn");
      try {
        const r = await api("/api/position/close", { method: "POST", body: JSON.stringify({ venue: pos.venue, coin: pos.coin, pct: 100 }) });
        renderAccount(r.account);
        refreshReview();
        toast(`${pos.coin} 已一键全平`, "ok");
      } catch (err) { toast(err.message, "err"); }
    }
  });
}


async function startApp() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  initChart();
  state.started = true;
  hydrateFromHotCache();
  try {
    const data = await api(`/api/bootstrap?venue=${state.venue}&coin=${state.coin}&interval=${state.interval}`);
    state.markets = data.markets || [];
    state.marketDetail = data.market_detail || null;
    state.candles = data.candles?.candles || [];
    state.ema50 = data.candles?.ema50 || [];
    state.ema200 = data.candles?.ema200 || [];
    state.structure = data.candles?.structure || {};
    state.whaleTrades = data.whale_trades || [];
    state.news = data.news || [];
    state.smartMoneyOverlay = data.smart_money_overlay || null;
    state.settings = data.settings || state.settings;
    $("autoBeChk").checked = state.settings.auto_breakeven_default !== false;
    renderPresets();
    renderHeader();
    renderBasisPill(data.basis);
    renderChartData(true);
    renderCoinSpotlight(state.smartMoneyOverlay);
    renderOrderbook(unpackBookPayload(data.orderbook));
    renderNewsFeed();
    renderAccount(data.account);
    renderReview(data.review);
    renderPolymarket(data.polymarket);
    updateAgentContextLabel(null);
    saveHotCache(data);
  } catch (e) {
    toast(`初始化失败：${e.message}`, "err");
  }

  connectWS();
  if (!state.timersReady) {
    state.timersReady = true;
    setInterval(pollOrderbook, 1200);
    setInterval(pollCandlesLight, 15000);
    setInterval(updateMacroClock, 30000);
    setInterval(() => {
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.wsPingStart = performance.now();
        state.ws.send("ping");
      }
    }, 10000);
  }
}

async function init() {
  await bindEvents();
  updateMacroClock();
  try {
    const auth = await api("/api/auth/status");
    if (auth.auth_required && !auth.authenticated) {
      showAuthOverlay();
      return;
    }
  } catch (_) {}
  await startApp();
}

window.addEventListener("DOMContentLoaded", init);
