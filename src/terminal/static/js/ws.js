/* FlashTape V5 ES Module — WebSocket 实时流、rAF 合帧调度与紧凑盘口帧解包 */

import { $, fmtPrice, fmtUsd, hooks, normalizeCoin, showAuthOverlay, state, toast, unpackBookPayload } from "./store.js?v=5.6";

export function connectWS() {
  if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/stream`);
  state.ws = ws;

  ws.onopen = () => {
    $("wsDot").className = "status-dot online";
    $("wsText").textContent = "实时";
    state.wsPingStart = performance.now();
    ws.send("ping");
  };

  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "pong") {
        $("wsLatency").textContent = `${Math.max(1, Math.round(performance.now() - state.wsPingStart))}ms`;
      } else if (msg.type === "news_new") {
        const item = msg.data;
        if (!state.news.some((x) => x.id === item.id)) {
          state.news.unshift(item);
          state.news.sort((a, b) => Number(b.timestamp_ms) - Number(a.timestamp_ms));
          if (state.news.length > 300) state.news.length = 300;
          if (state.tapeHoverFrozen) {
            state.tapePendingCount += 1;
            hooks.updateTapeFreezeBar();
          } else {
            hooks.renderNewsFeed();
          }
          hooks.renderChartMarkers();
          hooks.checkAlertRule(item);
        }
      } else if (msg.type === "news_updated") {
        const item = msg.data;
        const idx = state.news.findIndex((x) => x.id === item.id);
        if (idx >= 0) {
          state.news[idx] = item;
          if (!state.tapeHoverFrozen) hooks.renderNewsFeed();
          hooks.renderChartMarkers();
        }
      } else if (msg.type === "book_tick") {
        const book = unpackBookPayload(msg.data);
        if (state.venue === "hyperliquid" && book && String(book.coin || "").toUpperCase() === String(state.coin || "").toUpperCase()) {
          state.lastWsBookPerf = performance.now();
          state.pendingBookTick = book;
          if (!state.bookRafId) {
            state.bookRafId = requestAnimationFrame(() => {
              state.bookRafId = 0;
              const d = state.pendingBookTick;
              state.pendingBookTick = null;
              if (!d || String(d.coin || "").toUpperCase() !== String(state.coin || "").toUpperCase()) return;
              hooks.renderOrderbook(d);
              if (d.mid > 0) {
                $("tickerPrice").textContent = `$${fmtPrice(d.mid)}`;
                if (state.marketDetail) state.marketDetail.price = d.mid;
              }
            });
          }
        }
      } else if (msg.type === "whale_trade") {
        state.whaleTrades.push(msg.data);
        if (state.whaleTrades.length > 80) state.whaleTrades.shift();
        if (msg.data.coin === state.coin) {
          hooks.renderChartMarkers();
          toast(`[巨鲸大单] ${msg.data.coin} ${msg.data.side === "BUY" ? "大单买入" : "大单卖出"} ${fmtUsd(msg.data.notional_usd)}`, "alert");
        }
      } else if (msg.type === "poly_update") {
        if (msg.data) hooks.renderPolymarket(msg.data);
      } else if (msg.type === "smart_money_alert") {
        if (msg.data) hooks.onSmartMoneyAlert(msg.data);
      } else if (msg.type === "account_update") {
        if (msg.data.account) hooks.renderAccount(msg.data.account);
        hooks.refreshReview();
        if (msg.data.message) toast(msg.data.message, "ok");
      } else if (msg.type === "account_tick") {
        if (msg.data.account) {
          state.pendingAccountTick = msg.data.account;
          if (!state.accountRafId) {
            state.accountRafId = requestAnimationFrame(() => {
              state.accountRafId = 0;
              const acc = state.pendingAccountTick;
              state.pendingAccountTick = null;
              if (acc) hooks.renderAccount(acc);
            });
          }
        }
      } else if (msg.type === "switch_ack") {
        const sw = msg.data || {};
        if (Number(sw.req_seq) === state.marketSeq) {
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
          hooks.renderHeader();
          hooks.renderChartData(true);
          hooks.renderCoinSpotlight(state.smartMoneyOverlay);
          hooks.renderOrderbook(unpackBookPayload(sw.orderbook), true);
          if (state.orderType === "LIMIT") $("limitPriceInput").value = state.marketDetail?.price || "";
        }
      }
    } catch (_) {}
  };

  ws.onclose = (ev) => {
    $("wsDot").className = "status-dot offline";
    $("wsText").textContent = "重连中";
    if (ev.code === 4401) {
      showAuthOverlay("WebSocket 鉴权失败，请重新登录");
      return;
    }
    setTimeout(connectWS, 3000);
  };
}
