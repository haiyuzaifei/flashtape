"""Hyperliquid（含 HIP-3 xyz 美股永续）、OKX、Binance（U本位永续 + 现货）与美股（Yahoo Finance 免Key）统一行情、K线、纯 Python 筹码结构、L2 盘口、WS 大单流与钱包适配器。

核心特性：
- 零 pandas/numpy 依赖（纯 Python 计算 EMA/ATR14/RSI14/Volume Profile），适配 1C1G 轻量云主机；
- Binance 现货自动在 451 时降级至 data-api.binance.vision；
- Hyperliquid 无缝合并 HIP-3 `xyz` 美股/贵金属永续（如 xyz:NVDA / xyz:TSLA / xyz:GOLD）；
- 美股通道支持免 Key 盘前/盘中/盘后 K 线与报价，并自动联动 BN 永续 / HL xyz 7×24 镜像盘口；
- 所有 K 线按整数秒 `time` 严格升序去重，确保 TradingView Lightweight Charts 零报错。
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import re
import time
from array import array
from collections import deque
from typing import Any, Awaitable, Callable

import httpx

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
OKX_BASE_URL = "https://www.okx.com"
BN_FAPI_URL = "https://fapi.binance.com"
BN_SPOT_URL = "https://api.binance.com"
BN_VISION_URL = "https://data-api.binance.vision"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart"

VALID_VENUES = ("hyperliquid", "okx", "binance_perp", "binance_spot", "us_stock")

US_STOCK_WATCHLIST: tuple[str, ...] = (
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
    "PLTR", "COIN", "MSTR", "HOOD", "CRCL", "SPY", "QQQ", "INTC",
    "ORCL", "NFLX", "AVGO", "ARM", "MU", "SMCI", "BABA", "IBIT", "GLD",
)

US_STOCK_NAMES: dict[str, str] = {
    "NVDA": "NVIDIA 英伟达", "TSLA": "Tesla 特斯拉", "AAPL": "Apple 苹果",
    "MSFT": "Microsoft 微软", "AMZN": "Amazon 亚马逊", "META": "Meta 脸书",
    "GOOGL": "Alphabet 谷歌", "AMD": "AMD 超威", "PLTR": "Palantir",
    "COIN": "Coinbase", "MSTR": "Strategy 微策略", "HOOD": "Robinhood",
    "CRCL": "Circle", "SPY": "标普500 ETF", "QQQ": "纳指100 ETF",
    "INTC": "Intel 英特尔", "ORCL": "Oracle 甲骨文", "NFLX": "Netflix 奈飞",
    "AVGO": "Broadcom 博通", "ARM": "ARM Holdings", "MU": "Micron 美光",
    "SMCI": "Super Micro", "BABA": "阿里巴巴", "IBIT": "贝莱德比特币ETF",
    "GLD": "SPDR 黄金ETF",
}

# Binance U本位合约中已上线的美股/TradFi 标的集合（用于标签识别与美股通道跨所联动）
BN_TRADFI_PERP_TICKERS: frozenset[str] = frozenset({
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
    "PLTR", "COIN", "MSTR", "HOOD", "CRCL", "INTC", "SPY", "QQQ", "XAU", "XAG",
})

# Hyperliquid HIP-3 xyz 美股/贵金属默认映射（启动后由 metaAndAssetCtxs(dex="xyz") 动态补全）
DEFAULT_HL_XYZ_MAP: dict[str, str] = {
    "NVDA": "xyz:NVDA", "TSLA": "xyz:TSLA", "AAPL": "xyz:AAPL", "MSFT": "xyz:MSFT",
    "AMZN": "xyz:AMZN", "META": "xyz:META", "GOOGL": "xyz:GOOGL", "AMD": "xyz:AMD",
    "PLTR": "xyz:PLTR", "COIN": "xyz:COIN", "MSTR": "xyz:MSTR", "HOOD": "xyz:HOOD",
    "INTC": "xyz:INTC", "ORCL": "xyz:ORCL", "TQQQ": "xyz:TQQQ", "GOLD": "xyz:GOLD",
    "XYZ100": "xyz:XYZ100",
}

YAHOO_INTERVAL_MAP: dict[str, tuple[str, str]] = {
    "1m": ("1m", "1d"),
    "5m": ("5m", "5d"),
    "15m": ("15m", "5d"),
    "1h": ("60m", "1mo"),
    "4h": ("60m", "3mo"),
    "1d": ("1d", "1y"),
}

INTERVAL_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

OKX_BAR_MAP: dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1Dutc",
}

EVM_ADDR_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
VALID_COIN_RE = re.compile(r"^[A-Z0-9]{1,12}$")


class AllMidsPriceRing:
    """全市场永续合约 0ms 内存价格环形缓冲区（平行 array('q')/array('d') + O(log N) 二分/O(1) 尾部定位，零正则热路径）。"""

    BUCKET_SEC = 10
    MAX_BUCKETS = 390  # 65 分钟

    def __init__(self) -> None:
        self._latest: dict[str, float] = {}
        self._last_update_sec: float = 0.0
        self._ts_rings: dict[str, list[int]] = {}
        self._px_rings: dict[str, list[float]] = {}
        self._valid_sym_cache: dict[str, bool] = {}

    @property
    def last_update_sec(self) -> float:
        return self._last_update_sec

    def latest_prices(self) -> dict[str, float]:
        return dict(self._latest)

    def get_latest_price(self, coin: str) -> float:
        return float(self._latest.get((coin or "").strip().upper()) or 0.0)

    def _is_valid_sym(self, sym: str) -> bool:
        hit = self._valid_sym_cache.get(sym)
        if hit is not None:
            return hit
        clean = sym.replace(":", "")
        ok = bool(sym and len(sym) <= 18 and sym[0] != "@" and "/" not in sym and clean.isalnum() and clean.isascii())
        if len(self._valid_sym_cache) < 4096:
            self._valid_sym_cache[sym] = ok
        return ok

    def ingest_mids(self, raw_mids: dict[str, Any], now_sec: float | None = None) -> int:
        if not isinstance(raw_mids, dict):
            return 0
        ts = float(now_sec if now_sec is not None else time.time())
        b_ts = int(ts // self.BUCKET_SEC) * self.BUCKET_SEC
        updated = 0
        latest = self._latest
        ts_rings = self._ts_rings
        px_rings = self._px_rings
        max_b = self.MAX_BUCKETS
        is_valid = self._is_valid_sym
        isfinite = math.isfinite

        for raw_sym, raw_px in raw_mids.items():
            if not raw_sym:
                continue
            sym = raw_sym.upper() if isinstance(raw_sym, str) else str(raw_sym).strip().upper()
            if not is_valid(sym):
                continue
            try:
                px = float(raw_px)
            except (TypeError, ValueError):
                continue
            if px <= 0.0 or not isfinite(px):
                continue
            latest[sym] = px
            t_arr = ts_rings.get(sym)
            if t_arr is None:
                ts_rings[sym] = [b_ts]
                px_rings[sym] = [px]
            else:
                p_arr = px_rings[sym]
                if t_arr[-1] == b_ts:
                    p_arr[-1] = px
                else:
                    t_arr.append(b_ts)
                    p_arr.append(px)
                    if len(t_arr) > max_b + 64:
                        del t_arr[:-max_b]
                        del p_arr[:-max_b]
            updated += 1
        if updated:
            self._last_update_sec = ts
        return updated

    def get_snapshot(self, coin: str, now_sec: float | None = None) -> dict[str, Any] | None:
        sym = (coin or "").strip().upper()
        cur_px = self._latest.get(sym)
        t_arr = self._ts_rings.get(sym)
        if not cur_px or not t_arr:
            return None
        p_arr = self._px_rings[sym]
        ts = int(now_sec if now_sec is not None else max(time.time(), t_arr[-1]))
        first_t = t_arr[0]

        def _px_ago(sec_ago: int) -> tuple[float | None, int]:
            target = ts - sec_ago
            idx = bisect.bisect_right(t_arr, target) - 1
            if idx >= 0:
                return p_arr[idx], ts - t_arr[idx]
            span = ts - first_t
            return (p_arr[0], span) if span >= 20 else (None, span)

        p1m, _ = _px_ago(60)
        p5m, span5m = _px_ago(300)
        p15m, _ = _px_ago(900)

        chg_1m = ((cur_px - p1m) / p1m * 100.0) if (p1m and p1m > 0) else 0.0
        chg_5m = ((cur_px - p5m) / p5m * 100.0) if (p5m and p5m > 0) else 0.0
        chg_15m = ((cur_px - p15m) / p15m * 100.0) if (p15m and p15m > 0) else 0.0

        # O(log N) 切出近 15 分钟窗口高低点
        idx_15m = bisect.bisect_left(t_arr, ts - 900)
        if idx_15m < len(p_arr):
            seg = p_arr[idx_15m:]
            high_15m = max(max(seg), cur_px)
            low_15m = min(min(seg), cur_px)
        else:
            high_15m = low_15m = cur_px
        rng = max(0.0, high_15m - low_15m)
        pb_long = high_15m - 0.382 * rng if rng > 0 else cur_px * 0.996
        pb_short = low_15m + 0.382 * rng if rng > 0 else cur_px * 1.004

        # 最近 30 个分桶收益率序列（切片零全量拷贝）
        n_pts = len(p_arr)
        start_r = max(0, n_pts - 31)
        step_rets = [
            (p_arr[i] - p_arr[i - 1]) / p_arr[i - 1] * 100.0
            for i in range(start_r + 1, n_pts)
            if p_arr[i - 1] > 0
        ]

        return {
            "coin": sym,
            "price": cur_px,
            "span_sec": ts - first_t,
            "has_full_5m": span5m >= 120,
            "change_1m_pct": round(chg_1m, 3),
            "change_5m_pct": round(chg_5m, 3),
            "change_15m_pct": round(chg_15m, 3),
            "high_15m": round(high_15m, 6),
            "low_15m": round(low_15m, 6),
            "pullback_382_long": round(pb_long, 6),
            "pullback_382_short": round(pb_short, 6),
            "step_returns": step_rets,
        }


def _normalize_nice_tick(raw_diff: float, mid: float) -> float:
    """将相邻档位最小差值规范化为标准金融步长 (1 / 2 / 5 * 10^k)。"""
    base = raw_diff if (raw_diff > 0 and math.isfinite(raw_diff)) else (mid * 0.0001 if mid > 0 else 0.01)
    if base <= 0:
        return 0.01
    exp = math.floor(math.log10(base))
    frac = base / (10.0 ** exp)
    if frac < 1.5:
        nice = 1.0
    elif frac < 3.5:
        nice = 2.0
    elif frac < 7.5:
        nice = 5.0
    else:
        nice = 10.0
    return float(f"{nice * (10.0 ** exp):.10g}")


def _enrich_orderbook_metrics(
    venue: str,
    coin: str,
    bids: list[dict[str, float]],
    asks: list[dict[str, float]],
) -> dict[str, Any]:
    """统一排序校验 L2 盘口档位，过滤异常交叉帧，并计算点差、推断 Tick 步长与前10档多空深度比。"""
    clean_bids = sorted([b for b in bids if b["price"] > 0 and b["size"] > 0], key=lambda x: x["price"], reverse=True)
    clean_asks = sorted([a for a in asks if a["price"] > 0 and a["size"] > 0], key=lambda x: x["price"])

    if clean_bids and clean_asks and clean_asks[0]["price"] <= clean_bids[0]["price"]:
        bb0 = clean_bids[0]["price"]
        clean_asks = [a for a in clean_asks if a["price"] > bb0]

    best_bid = clean_bids[0]["price"] if clean_bids else 0.0
    best_ask = clean_asks[0]["price"] if clean_asks else 0.0
    mid = (best_bid + best_ask) / 2.0 if (best_bid > 0 and best_ask > 0) else (best_bid or best_ask)
    spread = (best_ask - best_bid) if (best_bid > 0 and best_ask > 0) else 0.0
    spread_bps = (spread / mid * 10000.0) if mid > 0 else 0.0

    diffs: list[float] = []
    for side_rows in (clean_bids[:12], clean_asks[:12]):
        for i in range(1, len(side_rows)):
            d = abs(side_rows[i]["price"] - side_rows[i - 1]["price"])
            if d > 1e-12:
                diffs.append(d)
    if spread > 1e-12:
        diffs.append(spread)
    min_diff = min(diffs) if diffs else (mid * 0.0001 if mid > 0 else 0.01)
    tick_size = _normalize_nice_tick(min_diff, mid)

    bid_sum10 = sum(x["total_usd"] for x in clean_bids[:10])
    ask_sum10 = sum(x["total_usd"] for x in clean_asks[:10])
    tot10 = bid_sum10 + ask_sum10
    bid_ratio_pct = round((bid_sum10 / tot10 * 100.0), 1) if tot10 > 0 else 50.0

    return {
        "venue": venue,
        "coin": coin,
        "bids": clean_bids,
        "asks": clean_asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread": round(spread, 10),
        "spread_bps": round(spread_bps, 2),
        "tick_size": tick_size,
        "bid_ratio_pct": bid_ratio_pct,
        "ts_ms": int(time.time() * 1000),
    }


def analyze_orderbook_toxicity(
    book: dict[str, Any] | None,
    side: str = "BUY",
    amount_usd: float = 1000.0,
) -> dict[str, Any]:
    """L2 盘口毒性护盾与 10 档穿透真实成交均价计算器（供 Protected IOC 与高保真 Paper 撮合使用）。"""
    if not book:
        return {
            "available": False,
            "exec_price": 0.0,
            "impact_bps": 0.0,
            "spread_bps": 0.0,
            "imbalance_pct": 0.0,
            "filled_ratio": 0.0,
            "toxicity_level": "UNKNOWN",
            "warning": "",
        }
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    mid = float(book.get("mid") or 0.0)
    spread_bps = float(book.get("spread_bps") or 0.0)
    if mid <= 0 or (not bids and not asks):
        return {
            "available": False,
            "exec_price": mid,
            "impact_bps": 0.0,
            "spread_bps": spread_bps,
            "imbalance_pct": 0.0,
            "filled_ratio": 0.0,
            "toxicity_level": "UNKNOWN",
            "warning": "",
        }

    bid_depth5 = sum(float(x.get("total_usd") or 0.0) for x in bids[:5])
    ask_depth5 = sum(float(x.get("total_usd") or 0.0) for x in asks[:5])
    imbalance = ((bid_depth5 - ask_depth5) / (bid_depth5 + ask_depth5) * 100.0) if (bid_depth5 + ask_depth5) > 0 else 0.0

    is_buy = str(side).upper() == "BUY"
    ladder = asks if is_buy else bids
    target_usd = max(10.0, float(amount_usd or 500.0))
    rem_usd = target_usd
    acc_qty = 0.0
    acc_cost = 0.0

    for lv in ladder:
        px = float(lv.get("price") or 0.0)
        sz = float(lv.get("size") or 0.0)
        lv_usd = px * sz
        if px <= 0 or lv_usd <= 0:
            continue
        take_usd = min(rem_usd, lv_usd)
        acc_cost += take_usd
        acc_qty += take_usd / px
        rem_usd -= take_usd
        if rem_usd <= 1e-6:
            break

    filled_ratio = min(1.0, acc_cost / target_usd)
    if acc_qty > 0:
        vwap_px = acc_cost / acc_qty
        # 若 10 档深度都不够吃满，对未成交残余部分施加额外惩罚滑点预估
        if rem_usd > 1.0 and ladder:
            worst_px = float(ladder[-1]["price"])
            penalty_px = worst_px * (1.003 if is_buy else 0.997)
            tot_q = acc_qty + rem_usd / penalty_px
            vwap_px = (acc_cost + rem_usd) / tot_q
    else:
        vwap_px = mid * (1.0015 if is_buy else 0.9985)

    impact_bps = ((vwap_px - mid) / mid * 10000.0) if is_buy else ((mid - vwap_px) / mid * 10000.0)
    impact_bps = max(0.0, impact_bps)

    if spread_bps >= 18.0 or impact_bps >= 25.0 or filled_ratio < 0.75:
        level = "VACUUM_DANGER"
        warn = f"盘口流动性真空（冲击 {impact_bps:.1f}bps / 点差 {spread_bps:.1f}bps），严禁裸市价追针"
    elif spread_bps >= 8.0 or impact_bps >= 12.0:
        level = "ELEVATED"
        warn = f"盘口滑点偏高（预估冲击 {impact_bps:.1f}bps），建议用保护IOC或回调Maker"
    else:
        level = "HEALTHY"
        warn = f"盘口深度健康（预估冲击 {impact_bps:.1f}bps）"

    return {
        "available": True,
        "exec_price": round(vwap_px, 6),
        "mid_price": round(mid, 6),
        "impact_bps": round(impact_bps, 2),
        "spread_bps": round(spread_bps, 2),
        "imbalance_pct": round(imbalance, 1),
        "filled_ratio": round(filled_ratio, 3),
        "bid_depth5_usd": round(bid_depth5, 2),
        "ask_depth5_usd": round(ask_depth5, 2),
        "toxicity_level": level,
        "warning": warn,
    }


def _compute_ema_series(candles: list[dict[str, Any]], period: int) -> list[dict[str, float]]:
    if len(candles) < 2:
        return []
    k = 2.0 / (period + 1)
    out: list[dict[str, float]] = []
    ema_val = float(candles[0]["close"])
    for c in candles:
        ema_val = float(c["close"]) * k + ema_val * (1.0 - k)
        out.append({"time": int(c["time"]), "value": round(ema_val, 6)})
    return out


def compute_market_structure(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """纯 Python 计算 Wilder ATR14、RSI14、筹码价值区 VAH/POC/VAL 与短线涨跌幅（零 numpy/pandas）。"""
    if len(candles) < 2:
        px = float(candles[-1]["close"]) if candles else 0.0
        return {
            "atr14": 0.0,
            "atr_pct": 0.0,
            "rsi14": 50.0,
            "vp_vah": px,
            "vp_poc": px,
            "vp_val": px,
            "change_5m_pct": 0.0,
            "position_label": "数据不足",
        }

    # 1. Wilder ATR(14)
    trs: list[float] = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l_val = float(candles[i]["low"])
        pc = float(candles[i - 1]["close"])
        trs.append(max(h - l_val, abs(h - pc), abs(l_val - pc)))

    period = min(14, len(trs))
    atr_val = sum(trs[:period]) / period
    alpha = 1.0 / 14.0
    for tr in trs[period:]:
        atr_val = atr_val * (1.0 - alpha) + tr * alpha

    last_close = float(candles[-1]["close"])
    atr_pct = (atr_val / last_close * 100.0) if last_close > 0 else 0.0

    # 2. Wilder RSI(14)
    avg_gain = 0.0
    avg_loss = 0.0
    diffs = [float(candles[i]["close"]) - float(candles[i - 1]["close"]) for i in range(1, len(candles))]
    p_rsi = min(14, len(diffs))
    for d in diffs[:p_rsi]:
        if d > 0:
            avg_gain += d
        else:
            avg_loss -= d
    avg_gain /= max(1, p_rsi)
    avg_loss /= max(1, p_rsi)
    for d in diffs[p_rsi:]:
        g = d if d > 0 else 0.0
        lo = -d if d < 0 else 0.0
        avg_gain = avg_gain * (1.0 - alpha) + g * alpha
        avg_loss = avg_loss * (1.0 - alpha) + lo * alpha
    if avg_loss <= 1e-12:
        rsi_val = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        rsi_val = 100.0 - (100.0 / (1.0 + rs))

    # 3. 滚动筹码分布 Volume Profile（最近 min(96, len) 根，24 桶，70% 价值区）
    win = candles[-min(96, len(candles)) :]
    w_low = min(float(c["low"]) for c in win)
    w_high = max(float(c["high"]) for c in win)
    if w_high <= w_low or not math.isfinite(w_high - w_low):
        vp_poc = vp_vah = vp_val = last_close
    else:
        bins = 24
        step = (w_high - w_low) / bins
        hist = [0.0] * bins
        for c in win:
            typ = (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
            idx = int((typ - w_low) / step)
            idx = max(0, min(bins - 1, idx))
            hist[idx] += max(0.0, float(c.get("volume", 0.0)))
        total_vol = sum(hist)
        poc_idx = max(range(bins), key=lambda i: hist[i])
        if total_vol <= 0:
            vp_poc = vp_vah = vp_val = last_close
        else:
            acc = hist[poc_idx]
            lo_i = poc_idx
            hi_i = poc_idx
            target = total_vol * 0.70
            while acc < target and (lo_i > 0 or hi_i < bins - 1):
                left_v = hist[lo_i - 1] if lo_i > 0 else -1.0
                right_v = hist[hi_i + 1] if hi_i < bins - 1 else -1.0
                if right_v >= left_v:
                    hi_i += 1
                    acc += hist[hi_i]
                else:
                    lo_i -= 1
                    acc += hist[lo_i]
            vp_poc = w_low + (poc_idx + 0.5) * step
            vp_val = w_low + lo_i * step
            vp_vah = w_low + (hi_i + 1) * step

    # 4. 最近 5 分钟涨跌幅估算
    ref_close = float(candles[max(0, len(candles) - 2)]["open"])
    chg_5m = ((last_close - ref_close) / ref_close * 100.0) if ref_close > 0 else 0.0

    # 相对筹码位置判断（供新闻共振提示）
    if last_close >= vp_vah * 0.998:
        pos_label = "VAH上沿阻力区"
    elif last_close <= vp_val * 1.002:
        pos_label = "VAL下沿支撑区"
    elif abs(last_close - vp_poc) / max(1e-9, last_close) <= 0.004:
        pos_label = "POC筹码中枢"
    elif last_close > vp_poc:
        pos_label = "价值区偏强"
    else:
        pos_label = "价值区偏弱"

    return {
        "atr14": round(atr_val, 6),
        "atr_pct": round(atr_pct, 3),
        "rsi14": round(rsi_val, 2),
        "vp_vah": round(vp_vah, 6),
        "vp_poc": round(vp_poc, 6),
        "vp_val": round(vp_val, 6),
        "change_5m_pct": round(chg_5m, 2),
        "position_label": pos_label,
    }


def normalize_candles(
    raw_candles: list[dict[str, Any]],
    limit: int = 240,
) -> tuple[list[dict[str, Any]], list[dict[str, float]], list[dict[str, float]]]:
    """将 K 线规范化为按 UNIX 秒 `time` 严格升序且无重复的列表，并计算 EMA50 / EMA200。"""
    dedup: dict[int, dict[str, Any]] = {}
    for row in raw_candles:
        try:
            t_raw = int(float(row["time"]))
            t_sec = t_raw // 1000 if t_raw > 10_000_000_000 else t_raw
            o = float(row["open"])
            h = float(row["high"])
            l_val = float(row["low"])
            c = float(row["close"])
            v = float(row.get("volume", 0.0))
        except (KeyError, TypeError, ValueError):
            continue
        if o <= 0 or h <= 0 or l_val <= 0 or c <= 0:
            continue
        dedup[t_sec] = {
            "time": t_sec,
            "open": o,
            "high": max(h, o, c),
            "low": min(l_val, o, c),
            "close": c,
            "volume": max(0.0, v),
        }

    ordered = [dedup[k] for k in sorted(dedup.keys())]
    if limit and len(ordered) > limit:
        ordered = ordered[-limit:]
    ema50 = _compute_ema_series(ordered, 50)
    ema200 = _compute_ema_series(ordered, 200)
    return ordered, ema50, ema200


class MarketAdapter:
    """统一封装 Hyperliquid（含 HIP-3 xyz）、OKX、Binance（永续+现货）与美股（Yahoo）行情、K线、筹码与盘口。"""

    def __init__(self, price_ring: AllMidsPriceRing | None = None) -> None:
        self.price_ring = price_ring or AllMidsPriceRing()
        self._markets_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._market_detail_index: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._candles_cache: dict[tuple[str, str, str, int], tuple[float, dict[str, Any]]] = {}
        self._funding_cache: dict[str, tuple[float, float]] = {}
        self._okx_ctval_cache: dict[str, float] = {}
        self._okx_spec_cache: dict[str, dict[str, float]] = {}
        self._bn_perp_spec_cache: dict[str, dict[str, float]] = {}
        self._bn_spot_spec_cache: dict[str, dict[str, float]] = {}
        self._bn_spec_loaded_at: dict[str, float] = {}
        self._hl_xyz_alias_map: dict[str, str] = dict(DEFAULT_HL_XYZ_MAP)
        self._chg5m_cache: dict[str, tuple[float, float]] = {}
        self._last_book_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._known_hl_universe: set[str] = set()
        self._known_okx_universe: set[str] = set()
        self._inflight: dict[Any, asyncio.Future[Any]] = {}
        self.on_new_listing: Callable[[str, str], Awaitable[None]] | None = None
        self._client = httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) FlashTapeTerminal/5.2"},
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
        )

    async def _singleflight(self, key: Any, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
        """并发去重（Single-Flight）：同一缓存键并发未命中时仅发起 1 次上游网络请求，杜绝缓存惊群。"""
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._inflight[key] = fut
        try:
            res = await coro_factory()
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
                fut.exception()
            raise
        finally:
            self._inflight.pop(key, None)

    def resolve_hl_coin(self, coin: str) -> str:
        """解析 Hyperliquid 标的：保留 xyz:NVDA 大小写，同时将纯美股 Ticker(如 NVDA) 自动映射至 xyz:NVDA。"""
        c = self._clean_coin(coin)
        if ":" in c:
            dex, sym = c.split(":", 1)
            return f"{dex.lower()}:{sym.upper()}"
        up = c.upper()
        # 若索引命中，直接返回其真实原生合约名（主永续 BTC -> BTC，HIP-3 映射 NVDA -> xyz:NVDA）
        hl_idx = self._market_detail_index.get("hyperliquid")
        if hl_idx and up in hl_idx[1]:
            return str(hl_idx[1][up]["coin"])
        if up in self._hl_xyz_alias_map and up not in self._known_hl_universe:
            return self._hl_xyz_alias_map[up]
        return up

    def get_instant_price(self, venue: str, coin: str) -> float:
        """0ms 内存查价：优先读取 WS 实时价格环，次选 30s 市场快照索引。"""
        v = self._clean_venue(venue)
        c = self.resolve_hl_coin(coin) if v == "hyperliquid" else self._clean_coin(coin)
        now = time.time()
        if v == "hyperliquid" and (now - self.price_ring.last_update_sec < 6.0):
            px = self.price_ring.get_latest_price(c.upper()) or self.price_ring.get_latest_price(c.split(":")[-1].upper())
            if px > 0:
                return px
        idx_entry = self._market_detail_index.get(v)
        if idx_entry and (now - idx_entry[0] < 20.0):
            row = idx_entry[1].get(c) or idx_entry[1].get(c.upper())
            if row and float(row.get("price") or 0.0) > 0:
                return float(row["price"])
        book_hit = self._last_book_cache.get(f"{v}:{c}")
        if book_hit and (now - book_hit[0] < 6.0):
            mid = float(book_hit[1].get("mid") or 0.0)
            if mid > 0:
                return mid
        return 0.0

    async def fetch_all_mids(self) -> dict[str, float]:
        """一次性并行拉取 Hyperliquid 主永续 + HIP-3 xyz 美股永续中间价并灌入 0ms 内存价格环。"""
        r_main, r_xyz = await asyncio.gather(
            self._client.post(HL_INFO_URL, json={"type": "allMids"}),
            self._client.post(HL_INFO_URL, json={"type": "allMids", "dex": "xyz"}),
            return_exceptions=True,
        )
        merged: dict[str, Any] = {}
        if not isinstance(r_main, Exception) and r_main.status_code == 200:
            d = r_main.json()
            if isinstance(d, dict):
                merged.update(d)
        if not isinstance(r_xyz, Exception) and r_xyz.status_code == 200:
            dx = r_xyz.json()
            if isinstance(dx, dict):
                for k, val in dx.items():
                    merged[k] = val
                    if ":" in str(k):
                        short = str(k).split(":", 1)[1].upper()
                        if short and short not in merged:
                            merged[short] = val
        if merged:
            self.price_ring.ingest_mids(merged)
        return self.price_ring.latest_prices()

    def get_instant_ring_snapshot(self, coin: str) -> dict[str, Any] | None:
        c = self._clean_coin(coin)
        return self.price_ring.get_snapshot(c.upper()) or self.price_ring.get_snapshot(c.split(":")[-1].upper())

    def get_cross_venue_basis(self, coin: str) -> dict[str, Any] | None:
        """纯行情内存跨所基差（Hyperliquid vs OKX 实时价差 bps，零网络阻塞）。"""
        c = self._clean_coin(coin).split(":")[-1].upper()
        hl_px = self.get_instant_price("hyperliquid", c)
        okx_px = self.get_instant_price("okx", c)
        if hl_px <= 0 or okx_px <= 0:
            return None
        bps = (hl_px - okx_px) / okx_px * 10000.0
        hint = "HL溢价" if bps >= 25 else ("HL折价" if bps <= -25 else "")
        return {"coin": c, "hl_price": hl_px, "okx_price": okx_px, "basis_bps": round(bps, 1), "lead_lag_hint": hint}

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _clean_venue(venue: str) -> str:
        v = (venue or "hyperliquid").strip().lower()
        if v in ("okx",):
            return "okx"
        if v in ("binance_perp", "binance", "bn", "bn_perp", "binance_futures"):
            return "binance_perp"
        if v in ("binance_spot", "bn_spot", "spot"):
            return "binance_spot"
        if v in ("us_stock", "stock", "stocks", "us", "equities"):
            return "us_stock"
        return "hyperliquid"

    @staticmethod
    def _clean_coin(coin: str) -> str:
        raw = (coin or "BTC").strip()
        if ":" in raw:
            dex, sym = raw.split(":", 1)
            return f"{dex.strip().lower()}:{sym.strip().upper()}"
        c = raw.upper()
        for suf in ("-USDT-SWAP", "-USDT", "USDT", "-USD"):
            if c.endswith(suf) and len(c) > len(suf):
                c = c[: -len(suf)]
        return c or "BTC"

    async def _fetch_yahoo_chart_raw(self, sym: str, interval: str = "1d", range_str: str = "5d") -> dict[str, Any] | None:
        url = f"{YAHOO_CHART_URL}/{sym.upper()}"
        resp = await self._client.get(
            url,
            params={"interval": interval, "range": range_str, "includePrePost": "true"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return None
        results = (resp.json().get("chart") or {}).get("result") or []
        return results[0] if results else None

    @staticmethod
    def _parse_yahoo_meta_to_market(sym: str, res0: dict[str, Any]) -> dict[str, Any] | None:
        meta = res0.get("meta") or {}
        # 优先使用最近一根含盘前/盘后的有效收盘价，其次 regularMarketPrice
        reg_px = float(meta.get("regularMarketPrice") or 0.0)
        prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
        closes = (((res0.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        last_bar_px = 0.0
        for v in reversed(closes):
            if v is not None and float(v) > 0:
                last_bar_px = float(v)
                break
        price = last_bar_px if last_bar_px > 0 else reg_px
        if price <= 0:
            return None
        chg_pct = ((price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
        vol_sh = float(meta.get("regularMarketVolume") or 0.0)
        sym_up = sym.upper()
        # 判断当前是否为盘前/盘中/盘后（依据美东时间）
        market_state = str(meta.get("marketState") or "").upper()
        return {
            "venue": "us_stock",
            "coin": sym_up,
            "symbol": f"{sym_up} · US",
            "name": US_STOCK_NAMES.get(sym_up, str(meta.get("shortName") or sym_up)),
            "asset_class": "us_stock",
            "price": round(price, 4),
            "mark_price": round(reg_px or price, 4),
            "change_24h_pct": round(chg_pct, 2),
            "funding_rate": 0.0,
            "open_interest_usd": 0.0,
            "volume_24h_usd": round(vol_sh * price, 2),
            "max_leverage": 4,
            "sz_decimals": 4,
            "exchange_name": str(meta.get("exchangeName") or "NASDAQ/NYSE"),
            "market_state": market_state,
            "has_bn_perp": sym_up in BN_TRADFI_PERP_TICKERS,
            "has_hl_xyz": sym_up in DEFAULT_HL_XYZ_MAP,
        }

    async def _bn_spot_get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        """Binance 现货公开行情请求：优先 api.binance.com，遇 451/403 自动降级至 data-api.binance.vision。"""
        resp = await self._client.get(f"{BN_SPOT_URL}{path}", params=params)
        if resp.status_code in (451, 403):
            resp = await self._client.get(f"{BN_VISION_URL}{path}", params=params)
        resp.raise_for_status()
        return resp

    async def get_markets_overview(self, venue: str = "hyperliquid", max_items: int = 80) -> list[dict[str, Any]]:
        v = self._clean_venue(venue)
        now = time.time()
        ttl = 15.0 if v == "us_stock" else 3.0
        cached = self._markets_cache.get(v)
        if cached and (now - cached[0] < ttl):
            return cached[1][:max_items]
        markets = await self._singleflight(("markets", v), lambda: self._fetch_markets_overview_uncached(v))
        return markets[:max_items]

    async def _fetch_markets_overview_uncached(self, v: str) -> list[dict[str, Any]]:
        now = time.time()
        markets: list[dict[str, Any]] = []

        if v == "hyperliquid":
            r_main, r_xyz = await asyncio.gather(
                self._client.post(HL_INFO_URL, json={"type": "metaAndAssetCtxs"}),
                self._client.post(HL_INFO_URL, json={"type": "metaAndAssetCtxs", "dex": "xyz"}),
                return_exceptions=True,
            )
            if isinstance(r_main, Exception):
                raise r_main
            r_main.raise_for_status()
            payload = r_main.json()
            universe = payload[0].get("universe", [])
            ctxs = payload[1] if len(payload) > 1 else []
            main_coins: set[str] = set()
            for meta, ctx in zip(universe, ctxs):
                coin = str(meta.get("name", "")).upper()
                if not coin:
                    continue
                mark_px = float(ctx.get("markPx") or 0.0)
                mid_px = float(ctx.get("midPx") or mark_px or 0.0)
                price = mid_px if mid_px > 0 else mark_px
                prev_px = float(ctx.get("prevDayPx") or 0.0)
                if price <= 0:
                    continue
                main_coins.add(coin)
                chg_pct = ((price - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0
                oi_base = float(ctx.get("openInterest") or 0.0)
                markets.append(
                    {
                        "venue": "hyperliquid",
                        "coin": coin,
                        "symbol": f"{coin}-USD",
                        "asset_class": "crypto_perp",
                        "price": price,
                        "mark_price": mark_px,
                        "change_24h_pct": round(chg_pct, 2),
                        "funding_rate": float(ctx.get("funding") or 0.0),
                        "open_interest_usd": round(oi_base * (mark_px or price), 2),
                        "volume_24h_usd": round(float(ctx.get("dayNtlVlm") or 0.0), 2),
                        "max_leverage": int(meta.get("maxLeverage") or 20),
                        "sz_decimals": int(meta.get("szDecimals") or 3),
                    }
                )
            # 无缝合并 Hyperliquid HIP-3 xyz 美股 / 贵金属永续（如 xyz:NVDA / xyz:TSLA / xyz:GOLD）
            if not isinstance(r_xyz, Exception) and r_xyz.status_code == 200:
                try:
                    x_payload = r_xyz.json()
                    x_uni = x_payload[0].get("universe", [])
                    x_ctxs = x_payload[1] if len(x_payload) > 1 else []
                    for meta, ctx in zip(x_uni, x_ctxs):
                        raw_name = str(meta.get("name") or "").strip()
                        if not raw_name or ":" not in raw_name:
                            continue
                        dex_p, sym_p = raw_name.split(":", 1)
                        hl_coin = f"{dex_p.lower()}:{sym_p.upper()}"
                        mark_px = float(ctx.get("markPx") or 0.0)
                        mid_px = float(ctx.get("midPx") or mark_px or 0.0)
                        price = mid_px if mid_px > 0 else mark_px
                        prev_px = float(ctx.get("prevDayPx") or 0.0)
                        if price <= 0:
                            continue
                        if sym_p.upper() not in main_coins:
                            self._hl_xyz_alias_map[sym_p.upper()] = hl_coin
                        chg_pct = ((price - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0
                        oi_base = float(ctx.get("openInterest") or 0.0)
                        markets.append(
                            {
                                "venue": "hyperliquid",
                                "coin": hl_coin,
                                "symbol": f"{hl_coin}-USD",
                                "asset_class": "stock_perp",
                                "price": price,
                                "mark_price": mark_px,
                                "change_24h_pct": round(chg_pct, 2),
                                "funding_rate": float(ctx.get("funding") or 0.0),
                                "open_interest_usd": round(oi_base * (mark_px or price), 2),
                                "volume_24h_usd": round(float(ctx.get("dayNtlVlm") or 0.0), 2),
                                "max_leverage": int(meta.get("maxLeverage") or 10),
                                "sz_decimals": int(meta.get("szDecimals") or 3),
                            }
                        )
                except Exception as e:
                    logger.debug("HL xyz merge skipped: %s", e)
            markets.sort(key=lambda x: x["volume_24h_usd"], reverse=True)

        elif v == "okx":
            resp = await self._client.get(f"{OKX_BASE_URL}/api/v5/market/tickers?instType=SWAP")
            resp.raise_for_status()
            data = resp.json().get("data") or []
            for row in data:
                inst_id = str(row.get("instId") or "")
                if not inst_id.endswith("-USDT-SWAP"):
                    continue
                coin = inst_id[: -len("-USDT-SWAP")].upper()
                price = float(row.get("last") or 0.0)
                open_24h = float(row.get("open24h") or 0.0)
                if price <= 0:
                    continue
                chg_pct = ((price - open_24h) / open_24h * 100.0) if open_24h > 0 else 0.0
                vol_ccy = float(row.get("volCcy24h") or 0.0)
                vol_usd = vol_ccy * price
                markets.append(
                    {
                        "venue": "okx",
                        "coin": coin,
                        "symbol": inst_id,
                        "asset_class": "crypto_perp",
                        "price": price,
                        "mark_price": price,
                        "change_24h_pct": round(chg_pct, 2),
                        "funding_rate": self._funding_cache.get(coin, (0.0, 0.0))[1],
                        "open_interest_usd": 0.0,
                        "volume_24h_usd": round(vol_usd, 2),
                        "max_leverage": 40,
                        "sz_decimals": 4,
                    }
                )
            markets.sort(key=lambda x: x["volume_24h_usd"], reverse=True)

        elif v == "binance_perp":
            r_tk, r_pm = await asyncio.gather(
                self._client.get(f"{BN_FAPI_URL}/fapi/v1/ticker/24hr"),
                self._client.get(f"{BN_FAPI_URL}/fapi/v1/premiumIndex"),
                return_exceptions=True,
            )
            if isinstance(r_tk, Exception):
                raise r_tk
            r_tk.raise_for_status()
            pm_map: dict[str, dict[str, Any]] = {}
            if not isinstance(r_pm, Exception) and r_pm.status_code == 200:
                for p in (r_pm.json() or []):
                    sym_k = str(p.get("symbol") or "").upper()
                    if sym_k:
                        pm_map[sym_k] = p
            for row in (r_tk.json() or []):
                sym = str(row.get("symbol") or "").upper()
                if not sym.endswith("USDT") or "_" in sym:
                    continue
                coin = sym[:-4]
                if not coin:
                    continue
                price = float(row.get("lastPrice") or 0.0)
                if price <= 0:
                    continue
                pm = pm_map.get(sym) or {}
                mark_px = float(pm.get("markPrice") or price)
                fr = float(pm.get("lastFundingRate") or 0.0)
                vol_usd = float(row.get("quoteVolume") or 0.0)
                chg_pct = float(row.get("priceChangePercent") or 0.0)
                markets.append(
                    {
                        "venue": "binance_perp",
                        "coin": coin,
                        "symbol": sym,
                        "asset_class": "stock_perp" if coin in BN_TRADFI_PERP_TICKERS else "crypto_perp",
                        "price": price,
                        "mark_price": mark_px,
                        "change_24h_pct": round(chg_pct, 2),
                        "funding_rate": fr,
                        "open_interest_usd": 0.0,
                        "volume_24h_usd": round(vol_usd, 2),
                        "max_leverage": 20 if coin in BN_TRADFI_PERP_TICKERS else 50,
                        "sz_decimals": 3,
                    }
                )
            markets.sort(key=lambda x: x["volume_24h_usd"], reverse=True)

        elif v == "binance_spot":
            resp = await self._bn_spot_get("/api/v3/ticker/24hr")
            for row in (resp.json() or []):
                sym = str(row.get("symbol") or "").upper()
                if not sym.endswith("USDT"):
                    continue
                coin = sym[:-4]
                if not coin:
                    continue
                price = float(row.get("lastPrice") or 0.0)
                vol_usd = float(row.get("quoteVolume") or 0.0)
                if price <= 0 or vol_usd < 10_000:
                    continue
                chg_pct = float(row.get("priceChangePercent") or 0.0)
                is_stock_tok = coin.endswith("B") and coin[:-1] in BN_TRADFI_PERP_TICKERS
                markets.append(
                    {
                        "venue": "binance_spot",
                        "coin": coin,
                        "symbol": f"{coin}/USDT",
                        "asset_class": "stock_spot" if is_stock_tok else "crypto_spot",
                        "price": price,
                        "mark_price": price,
                        "change_24h_pct": round(chg_pct, 2),
                        "funding_rate": 0.0,
                        "open_interest_usd": 0.0,
                        "volume_24h_usd": round(vol_usd, 2),
                        "max_leverage": 1,
                        "sz_decimals": 4,
                    }
                )
            markets.sort(key=lambda x: x["volume_24h_usd"], reverse=True)

        elif v == "us_stock":
            sem = asyncio.Semaphore(8)

            async def _one_stock(sym: str) -> dict[str, Any] | None:
                async with sem:
                    try:
                        res0 = await self._fetch_yahoo_chart_raw(sym, interval="1d", range_str="5d")
                        if res0:
                            return self._parse_yahoo_meta_to_market(sym, res0)
                    except Exception as e:
                        logger.debug("Yahoo stock quote failed for %s: %s", sym, e)
                    return None

            rows = await asyncio.gather(*[_one_stock(s) for s in US_STOCK_WATCHLIST])
            markets = [r for r in rows if r is not None]
            markets.sort(key=lambda x: x["volume_24h_usd"], reverse=True)

        self._markets_cache[v] = (now, markets)
        idx_map: dict[str, dict[str, Any]] = {}
        for m in markets:
            idx_map[m["coin"]] = m
            idx_map[str(m["coin"]).upper()] = m
            if ":" in str(m["coin"]):
                short = str(m["coin"]).split(":", 1)[1].upper()
                idx_map.setdefault(short, m)
        self._market_detail_index[v] = (now, idx_map)

        cur_syms = {m["coin"] for m in markets}
        if v == "hyperliquid":
            if self._known_hl_universe:
                new_syms = sorted(cur_syms - self._known_hl_universe)
                if new_syms and self.on_new_listing is not None:
                    for ns in new_syms[:3]:
                        try:
                            asyncio.create_task(self.on_new_listing("hyperliquid", ns))
                        except RuntimeError:
                            pass
            self._known_hl_universe.update(cur_syms)
        elif v == "okx":
            if self._known_okx_universe:
                new_syms = sorted(cur_syms - self._known_okx_universe)
                if new_syms and self.on_new_listing is not None:
                    for ns in new_syms[:3]:
                        try:
                            asyncio.create_task(self.on_new_listing("okx", ns))
                        except RuntimeError:
                            pass
            self._known_okx_universe.update(cur_syms)
        return markets

    async def get_binance_instrument_spec(self, venue: str, coin: str) -> dict[str, float]:
        """缓存并返回 Binance U本位永续 / 现货的精确过滤器（tickSize, stepSize, minQty, minNotional）。"""
        v = self._clean_venue(venue)
        is_spot = v == "binance_spot"
        cache = self._bn_spot_spec_cache if is_spot else self._bn_perp_spec_cache
        sym = f"{self._clean_coin(coin).upper()}USDT"
        now = time.time()
        if sym in cache and (now - self._bn_spec_loaded_at.get(v, 0.0) < 3600.0):
            return cache[sym]

        async def _load_all() -> dict[str, dict[str, float]]:
            if is_spot:
                resp = await self._bn_spot_get("/api/v3/exchangeInfo", params={"permissions": "SPOT"})
            else:
                resp = await self._client.get(f"{BN_FAPI_URL}/fapi/v1/exchangeInfo")
                resp.raise_for_status()
            out: dict[str, dict[str, float]] = {}
            for s in (resp.json().get("symbols") or []):
                sname = str(s.get("symbol") or "").upper()
                if not sname.endswith("USDT"):
                    continue
                tick_sz = 0.01
                step_sz = 0.001
                min_qty = 0.001
                min_notional = 5.0
                for flt in (s.get("filters") or []):
                    ft = flt.get("filterType")
                    if ft == "PRICE_FILTER":
                        tick_sz = float(flt.get("tickSize") or tick_sz)
                    elif ft == "LOT_SIZE":
                        step_sz = float(flt.get("stepSize") or step_sz)
                        min_qty = float(flt.get("minQty") or min_qty)
                    elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
                        mn = flt.get("notional") or flt.get("minNotional")
                        if mn is not None:
                            min_notional = float(mn)
                out[sname] = {
                    "tickSize": tick_sz,
                    "stepSize": step_sz,
                    "minQty": min_qty,
                    "minNotional": min_notional,
                }
            cache.clear()
            cache.update(out)
            self._bn_spec_loaded_at[v] = time.time()
            return cache

        if not cache or (now - self._bn_spec_loaded_at.get(v, 0.0) >= 3600.0):
            await self._singleflight(("bn_spec", v), _load_all)
        return cache.get(sym, {"tickSize": 0.01, "stepSize": 0.001, "minQty": 0.001, "minNotional": 5.0})

    async def get_okx_funding_rate(self, coin: str) -> float:
        c = self._clean_coin(coin)
        now = time.time()
        cached = self._funding_cache.get(c)
        if cached and (now - cached[0] < 15.0):
            return cached[1]
        try:
            resp = await self._client.get(
                f"{OKX_BASE_URL}/api/v5/public/funding-rate",
                params={"instId": f"{c}-USDT-SWAP"},
            )
            resp.raise_for_status()
            rows = resp.json().get("data") or []
            fr = float(rows[0].get("fundingRate") or 0.0) if rows else 0.0
            self._funding_cache[c] = (now, fr)
            return fr
        except Exception as e:
            logger.debug("OKX funding fetch failed for %s: %s", c, e)
            return cached[1] if cached else 0.0

    async def get_okx_instrument_spec(self, coin: str) -> dict[str, float]:
        c = self._clean_coin(coin)
        if c in self._okx_spec_cache:
            return self._okx_spec_cache[c]
        resp = await self._client.get(
            f"{OKX_BASE_URL}/api/v5/public/instruments",
            params={"instType": "SWAP", "instId": f"{c}-USDT-SWAP"},
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if rows:
            r0 = rows[0]
            spec = {
                "ctVal": float(r0.get("ctVal") or 1.0),
                "tickSz": float(r0.get("tickSz") or 0.01),
                "lotSz": float(r0.get("lotSz") or 1.0),
                "minSz": float(r0.get("minSz") or 1.0),
            }
        else:
            spec = {"ctVal": 1.0, "tickSz": 0.01, "lotSz": 1.0, "minSz": 1.0}
        self._okx_spec_cache[c] = spec
        self._okx_ctval_cache[c] = spec["ctVal"]
        return spec

    async def get_okx_instrument_ctval(self, coin: str) -> float:
        c = self._clean_coin(coin)
        if c in self._okx_ctval_cache:
            return self._okx_ctval_cache[c]
        spec = await self.get_okx_instrument_spec(c)
        return spec["ctVal"]

    async def get_prices_map(self, venue: str = "hyperliquid") -> dict[str, float]:
        v = self._clean_venue(venue)
        if v == "hyperliquid" and (time.time() - self.price_ring.last_update_sec < 4.0):
            ring_prices = self.price_ring.latest_prices()
            if ring_prices:
                return ring_prices
        markets = await self.get_markets_overview(venue=v, max_items=300)
        out = {m["coin"]: float(m["price"]) for m in markets if m.get("price", 0) > 0}
        if v == "hyperliquid" and out:
            self.price_ring.ingest_mids(out)
        return out

    async def get_market_detail(self, venue: str, coin: str) -> dict[str, Any]:
        v = self._clean_venue(venue)
        c = self.resolve_hl_coin(coin) if v == "hyperliquid" else self._clean_coin(coin)
        now = time.time()
        idx_entry = self._market_detail_index.get(v)
        target: dict[str, Any] | None = None
        if idx_entry and (now - idx_entry[0] < 30.0):
            target = idx_entry[1].get(c) or idx_entry[1].get(c.upper())
        if target is None:
            try:
                markets = await self.get_markets_overview(venue=v, max_items=600)
                target = next((m for m in markets if m["coin"] == c or str(m["coin"]).upper() == c.upper()), None)
                if target is None and v == "hyperliquid" and ":" not in c:
                    hl_alt = self.resolve_hl_coin(c)
                    target = next((m for m in markets if m["coin"] == hl_alt), None)
            except Exception:
                target = None

        # 美股通道支持任意自定义 Ticker 实时按需直查 Yahoo Finance（不限于默认25只列表）
        if target is None and v == "us_stock":
            try:
                res0 = await self._fetch_yahoo_chart_raw(c.upper(), interval="1d", range_str="5d")
                if res0:
                    target = self._parse_yahoo_meta_to_market(c.upper(), res0)
            except Exception:
                target = None

        if target is None and v == "hyperliquid":
            okx_idx = self._market_detail_index.get("okx")
            if okx_idx and (now - okx_idx[0] < 30.0):
                target = okx_idx[1].get(c.upper())
            if target is None:
                try:
                    okx_markets = await self.get_markets_overview(venue="okx", max_items=300)
                    target = next((m for m in okx_markets if m["coin"] == c.upper()), None)
                except Exception:
                    target = None

        if target is None:
            sym_map = {
                "hyperliquid": f"{c}-USD",
                "okx": f"{c}-USDT-SWAP",
                "binance_perp": f"{c}USDT",
                "binance_spot": f"{c}/USDT",
                "us_stock": f"{c} · US",
            }
            return {
                "venue": v,
                "coin": c,
                "symbol": sym_map.get(v, f"{c}-USD"),
                "price": 0.0,
                "mark_price": 0.0,
                "change_24h_pct": 0.0,
                "funding_rate": 0.0,
                "open_interest_usd": 0.0,
                "volume_24h_usd": 0.0,
                "max_leverage": 1 if v == "binance_spot" else (4 if v == "us_stock" else 20),
                "sz_decimals": 3,
            }

        detail = dict(target)
        # 若 0ms 价格环存在更鲜活中间价，就地刷新现价（仅对 HL 权威价覆盖）
        if detail["venue"] == "hyperliquid" and (now - self.price_ring.last_update_sec < 6.0):
            ring_snap = self.price_ring.get_snapshot(str(detail["coin"]).upper())
            if ring_snap and float(ring_snap.get("price") or 0.0) > 0:
                detail["price"] = float(ring_snap["price"])
        if detail["venue"] == "okx":
            detail["funding_rate"] = await self.get_okx_funding_rate(c)
        if detail["venue"] == "us_stock":
            # 附带该美股在 Binance 永续 / Hyperliquid HIP-3 xyz 的 7x24 实时联动报价，供一键切盘
            sym_up = str(detail["coin"]).upper()
            crypto_venues: dict[str, dict[str, Any]] = {}
            bn_idx = self._market_detail_index.get("binance_perp")
            if bn_idx and sym_up in bn_idx[1]:
                bm = bn_idx[1][sym_up]
                crypto_venues["binance_perp"] = {
                    "coin": sym_up,
                    "symbol": bm.get("symbol", f"{sym_up}USDT"),
                    "price": bm.get("price", 0.0),
                    "funding_rate": bm.get("funding_rate", 0.0),
                }
            elif sym_up in BN_TRADFI_PERP_TICKERS:
                crypto_venues["binance_perp"] = {"coin": sym_up, "symbol": f"{sym_up}USDT", "price": 0.0}
            hl_xyz_sym = self._hl_xyz_alias_map.get(sym_up)
            hl_idx = self._market_detail_index.get("hyperliquid")
            if hl_xyz_sym and hl_idx and hl_xyz_sym in hl_idx[1]:
                hm = hl_idx[1][hl_xyz_sym]
                crypto_venues["hyperliquid"] = {
                    "coin": hl_xyz_sym,
                    "symbol": hm.get("symbol", f"{hl_xyz_sym}-USD"),
                    "price": hm.get("price", 0.0),
                    "funding_rate": hm.get("funding_rate", 0.0),
                }
            elif hl_xyz_sym:
                crypto_venues["hyperliquid"] = {"coin": hl_xyz_sym, "symbol": f"{hl_xyz_sym}-USD", "price": 0.0}
            detail["crypto_venues"] = crypto_venues
        return detail

    async def get_price_change_5m(self, coin: str, _ts_ms: int = 0) -> dict[str, Any] | None:
        """供 NewsEngine 与 Polymarket 雷达回调：优先 0ms 直读 AllMidsPriceRing 内存环，未满窗口时回退 1m K 线。"""
        c = self._clean_coin(coin)
        ring_snap = self.price_ring.get_snapshot(c)
        if ring_snap and ring_snap.get("has_full_5m"):
            return ring_snap

        now = time.time()
        cached = self._chg5m_cache.get(c)
        if cached and (now - cached[0] < 20.0):
            base = dict(ring_snap) if ring_snap else {"coin": c}
            base["change_5m_pct"] = cached[1]
            return base
        try:
            now_ms = int(now * 1000)
            resp = await self._client.post(
                HL_INFO_URL,
                json={
                    "type": "candleSnapshot",
                    "req": {"coin": c, "interval": "1m", "startTime": now_ms - 15 * 60 * 1000, "endTime": now_ms},
                },
            )
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list) or len(rows) < 2:
                return ring_snap
            ref = rows[-min(6, len(rows))]
            last = rows[-1]
            p0 = float(ref["o"])
            p1 = float(last["c"])
            if p0 <= 0 or p1 <= 0:
                return ring_snap
            chg = round((p1 - p0) / p0 * 100.0, 3)
            self._chg5m_cache[c] = (now, chg)
            hi15 = max(float(r["h"]) for r in rows)
            lo15 = min(float(r["l"]) for r in rows)
            rng = max(0.0, hi15 - lo15)
            return {
                "coin": c,
                "price": p1,
                "change_5m_pct": chg,
                "high_15m": hi15,
                "low_15m": lo15,
                "pullback_382_long": round(hi15 - 0.382 * rng, 6) if rng > 0 else round(p1 * 0.996, 6),
                "pullback_382_short": round(lo15 + 0.382 * rng, 6) if rng > 0 else round(p1 * 1.004, 6),
            }
        except Exception:
            return ring_snap

    async def get_candles(
        self,
        venue: str = "hyperliquid",
        coin: str = "BTC",
        interval: str = "15m",
        limit: int = 240,
    ) -> dict[str, Any]:
        v = self._clean_venue(venue)
        c = self.resolve_hl_coin(coin) if v == "hyperliquid" else self._clean_coin(coin)
        iv = interval if interval in INTERVAL_SECONDS else "15m"
        sec = INTERVAL_SECONDS[iv]
        ckey = (v, c, iv, int(limit))
        now = time.time()
        ttl = 12.0 if v == "us_stock" else 4.0
        hit = self._candles_cache.get(ckey)
        if hit and (now - hit[0] < ttl):
            return self._patch_live_candle_tail(hit[1], v, c, now)
        res_out = await self._singleflight(("candles", ckey), lambda: self._fetch_candles_uncached(v, c, iv, sec, limit, ckey))
        return self._patch_live_candle_tail(res_out, v, c, time.time())

    def _patch_live_candle_tail(self, base_res: dict[str, Any], v: str, c: str, now: float) -> dict[str, Any]:
        base = dict(base_res)
        c_rows = list(base.get("candles") or [])
        if c_rows and v == "hyperliquid" and (now - self.price_ring.last_update_sec < 6.0):
            live_px = self.price_ring.get_latest_price(c.upper())
            if live_px > 0:
                tail = dict(c_rows[-1])
                if tail["close"] > 0 and abs(live_px - tail["close"]) / tail["close"] < 0.25:
                    tail["close"] = live_px
                    if live_px > tail["high"]:
                        tail["high"] = live_px
                    if live_px < tail["low"]:
                        tail["low"] = live_px
                    c_rows[-1] = tail
                    base["candles"] = c_rows
        return base

    @staticmethod
    def _aggregate_4h_bars(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        buckets: dict[int, dict[str, Any]] = {}
        for r in rows:
            t = int(r["time"])
            b = (t // 14400) * 14400
            o, h, l_val, c_val, v = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"])
            cur = buckets.get(b)
            if cur is None:
                buckets[b] = {"time": b, "open": o, "high": h, "low": l_val, "close": c_val, "volume": v}
            else:
                if h > cur["high"]:
                    cur["high"] = h
                if l_val < cur["low"]:
                    cur["low"] = l_val
                cur["close"] = c_val
                cur["volume"] += v
        return [buckets[k] for k in sorted(buckets.keys())]

    async def _fetch_candles_uncached(
        self, v: str, c: str, iv: str, sec: int, limit: int, ckey: tuple[str, str, str, int]
    ) -> dict[str, Any]:
        raw_rows: list[dict[str, Any]] = []

        if v == "hyperliquid":
            now_ms = int(time.time() * 1000)
            start_ms = now_ms - sec * 1000 * (limit + 20)
            resp = await self._client.post(
                HL_INFO_URL,
                json={
                    "type": "candleSnapshot",
                    "req": {"coin": c, "interval": iv, "startTime": start_ms, "endTime": now_ms},
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                for row in data:
                    raw_rows.append(
                        {
                            "time": int(row["t"]) // 1000,
                            "open": row["o"],
                            "high": row["h"],
                            "low": row["l"],
                            "close": row["c"],
                            "volume": row["v"],
                        }
                    )
        elif v == "okx":
            bar = OKX_BAR_MAP[iv]
            resp = await self._client.get(
                f"{OKX_BASE_URL}/api/v5/market/candles",
                params={"instId": f"{c}-USDT-SWAP", "bar": bar, "limit": min(limit, 300)},
            )
            resp.raise_for_status()
            data = resp.json().get("data") or []
            for row in data:
                if len(row) >= 6:
                    raw_rows.append(
                        {
                            "time": int(row[0]) // 1000,
                            "open": row[1],
                            "high": row[2],
                            "low": row[3],
                            "close": row[4],
                            "volume": row[5],
                        }
                    )
        elif v == "binance_perp":
            resp = await self._client.get(
                f"{BN_FAPI_URL}/fapi/v1/klines",
                params={"symbol": f"{c.upper()}USDT", "interval": iv, "limit": min(limit, 500)},
            )
            resp.raise_for_status()
            for row in (resp.json() or []):
                if len(row) >= 6:
                    raw_rows.append(
                        {
                            "time": int(row[0]) // 1000,
                            "open": row[1],
                            "high": row[2],
                            "low": row[3],
                            "close": row[4],
                            "volume": row[5],
                        }
                    )
        elif v == "binance_spot":
            resp = await self._bn_spot_get(
                "/api/v3/klines",
                params={"symbol": f"{c.upper()}USDT", "interval": iv, "limit": min(limit, 500)},
            )
            for row in (resp.json() or []):
                if len(row) >= 6:
                    raw_rows.append(
                        {
                            "time": int(row[0]) // 1000,
                            "open": row[1],
                            "high": row[2],
                            "low": row[3],
                            "close": row[4],
                            "volume": row[5],
                        }
                    )
        elif v == "us_stock":
            y_iv, y_rng = YAHOO_INTERVAL_MAP.get(iv, ("15m", "5d"))
            res0 = await self._fetch_yahoo_chart_raw(c.upper(), interval=y_iv, range_str=y_rng)
            if res0:
                ts_arr = res0.get("timestamp") or []
                q = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
                opens, highs, lows, closes, vols = (
                    q.get("open") or [],
                    q.get("high") or [],
                    q.get("low") or [],
                    q.get("close") or [],
                    q.get("volume") or [],
                )
                for idx_i, ts_val in enumerate(ts_arr):
                    if idx_i >= len(closes) or closes[idx_i] is None or opens[idx_i] is None:
                        continue
                    raw_rows.append(
                        {
                            "time": int(ts_val),
                            "open": opens[idx_i],
                            "high": highs[idx_i] if highs[idx_i] is not None else opens[idx_i],
                            "low": lows[idx_i] if lows[idx_i] is not None else opens[idx_i],
                            "close": closes[idx_i],
                            "volume": vols[idx_i] if (idx_i < len(vols) and vols[idx_i] is not None) else 0.0,
                        }
                    )
                if iv == "4h" and raw_rows:
                    raw_rows = self._aggregate_4h_bars(raw_rows)

        candles, ema50, ema200 = normalize_candles(raw_rows, limit=limit)
        res_out = {
            "venue": v,
            "coin": c,
            "interval": iv,
            "candles": candles,
            "ema50": ema50,
            "ema200": ema200,
            "structure": compute_market_structure(candles),
        }
        self._candles_cache[ckey] = (time.time(), res_out)
        if len(self._candles_cache) > 160:
            cutoff = time.time() - 60.0
            self._candles_cache = {k: val for k, val in self._candles_cache.items() if val[0] >= cutoff}
        return res_out

    async def prewarm_hot_coins(self, coins: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE")) -> None:
        """后台预热主流币市场列表与 15m/1h K 线热缓存，使首次切币 < 0.3ms。"""
        try:
            await asyncio.gather(
                self.get_markets_overview(venue="hyperliquid", max_items=160),
                self.get_markets_overview(venue="okx", max_items=160),
                return_exceptions=True,
            )
            sem = asyncio.Semaphore(3)

            async def _warm(sym: str) -> None:
                async with sem:
                    await asyncio.gather(
                        self.get_candles(venue="hyperliquid", coin=sym, interval="15m", limit=200),
                        self.get_candles(venue="hyperliquid", coin=sym, interval="1h", limit=180),
                        return_exceptions=True,
                    )

            await asyncio.gather(*[_warm(c) for c in coins], return_exceptions=True)
        except Exception as e:
            logger.debug("prewarm_hot_coins skipped: %s", e)

    async def get_orderbook(self, venue: str = "hyperliquid", coin: str = "BTC", depth: int = 20) -> dict[str, Any]:
        v = self._clean_venue(venue)
        c = self.resolve_hl_coin(coin) if v == "hyperliquid" else self._clean_coin(coin)
        bids: list[dict[str, float]] = []
        asks: list[dict[str, float]] = []
        book_source = v

        if v == "hyperliquid":
            resp = await self._client.post(HL_INFO_URL, json={"type": "l2Book", "coin": c})
            resp.raise_for_status()
            payload = resp.json()
            levels = payload.get("levels") or [[], []]
            raw_bids = levels[0][:depth] if len(levels) > 0 else []
            raw_asks = levels[1][:depth] if len(levels) > 1 else []
            for lv in raw_bids:
                px = float(lv["px"])
                sz = float(lv["sz"])
                bids.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
            for lv in raw_asks:
                px = float(lv["px"])
                sz = float(lv["sz"])
                asks.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
        elif v == "okx":
            # OKX V5 books 返回的 lv[1] 是合约张数，必须乘以 ctVal 换算为真实标的币数量！
            ct_val, resp = await asyncio.gather(
                self.get_okx_instrument_ctval(c),
                self._client.get(
                    f"{OKX_BASE_URL}/api/v5/market/books",
                    params={"instId": f"{c}-USDT-SWAP", "sz": str(max(depth, 20))},
                ),
            )
            resp.raise_for_status()
            rows = resp.json().get("data") or []
            if rows:
                book = rows[0]
                mult = float(ct_val) if (ct_val and float(ct_val) > 0) else 1.0
                for lv in (book.get("bids") or [])[:depth]:
                    px = float(lv[0])
                    sz = round(float(lv[1]) * mult, 8)
                    bids.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
                for lv in (book.get("asks") or [])[:depth]:
                    px = float(lv[0])
                    sz = round(float(lv[1]) * mult, 8)
                    asks.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
        elif v == "binance_perp":
            bn_lim = 20 if depth <= 20 else 50
            resp = await self._client.get(
                f"{BN_FAPI_URL}/fapi/v1/depth",
                params={"symbol": f"{c.upper()}USDT", "limit": bn_lim},
            )
            resp.raise_for_status()
            data = resp.json() or {}
            for lv in (data.get("bids") or [])[:depth]:
                px, sz = float(lv[0]), float(lv[1])
                bids.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
            for lv in (data.get("asks") or [])[:depth]:
                px, sz = float(lv[0]), float(lv[1])
                asks.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
        elif v == "binance_spot":
            bn_lim = 20 if depth <= 20 else 50
            resp = await self._bn_spot_get(
                "/api/v3/depth",
                params={"symbol": f"{c.upper()}USDT", "limit": bn_lim},
            )
            data = resp.json() or {}
            for lv in (data.get("bids") or [])[:depth]:
                px, sz = float(lv[0]), float(lv[1])
                bids.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
            for lv in (data.get("asks") or [])[:depth]:
                px, sz = float(lv[0]), float(lv[1])
                asks.append({"price": px, "size": sz, "total_usd": round(px * sz, 2)})
        elif v == "us_stock":
            # 美股免 Key 频道：优先直接镜像 BN 永续或 HL xyz 7×24 真实 L2 盘口，无镜像时按官价构造参考盘口
            sym_up = c.upper()
            if sym_up in BN_TRADFI_PERP_TICKERS:
                try:
                    mir = await self.get_orderbook("binance_perp", sym_up, depth=depth)
                    if mir.get("bids") and mir.get("asks"):
                        mir["venue"] = "us_stock"
                        mir["coin"] = sym_up
                        mir["book_source"] = "binance_perp"
                        self._last_book_cache[f"{v}:{sym_up}"] = (time.time(), mir)
                        return mir
                except Exception:
                    pass
            hl_xyz = self._hl_xyz_alias_map.get(sym_up)
            if hl_xyz:
                try:
                    mir = await self.get_orderbook("hyperliquid", hl_xyz, depth=depth)
                    if mir.get("bids") and mir.get("asks"):
                        mir["venue"] = "us_stock"
                        mir["coin"] = sym_up
                        mir["book_source"] = "hyperliquid_xyz"
                        self._last_book_cache[f"{v}:{sym_up}"] = (time.time(), mir)
                        return mir
                except Exception:
                    pass
            det = await self.get_market_detail("us_stock", sym_up)
            ref_px = float(det.get("price") or 0.0)
            book_source = "yahoo_synthetic"
            if ref_px > 0:
                step = round(max(0.01, ref_px * 0.0002), 4)
                for i in range(1, 9):
                    b_px = round(ref_px - step * i, 4)
                    a_px = round(ref_px + step * i, 4)
                    sz = round(max(10.0, 25000.0 / ref_px) * (1.0 + i * 0.25), 2)
                    bids.append({"price": b_px, "size": sz, "total_usd": round(b_px * sz, 2)})
                    asks.append({"price": a_px, "size": sz, "total_usd": round(a_px * sz, 2)})

        book_out = _enrich_orderbook_metrics(v, c, bids, asks)
        book_out["book_source"] = book_source
        self._last_book_cache[f"{v}:{c}"] = (time.time(), book_out)
        return book_out

    def get_cached_orderbook(self, venue: str, coin: str, max_age_sec: float = 5.0) -> dict[str, Any] | None:
        v = self._clean_venue(venue)
        c = self.resolve_hl_coin(coin) if v == "hyperliquid" else self._clean_coin(coin)
        hit = self._last_book_cache.get(f"{v}:{c}")
        if hit and (time.time() - hit[0] <= max_age_sec):
            return hit[1]
        return None

    async def get_hl_wallet_state(self, address: str) -> dict[str, Any]:
        addr = (address or "").strip()
        if not EVM_ADDR_RE.match(addr):
            raise ValueError("请输入合法的 Hyperliquid 0x EVM 钱包地址（42 位）")
        resp = await self._client.post(HL_INFO_URL, json={"type": "clearinghouseState", "user": addr})
        resp.raise_for_status()
        data = resp.json()
        ms = data.get("marginSummary") or {}
        equity = float(ms.get("accountValue") or 0.0)
        total_ntl = float(ms.get("totalNtlPos") or 0.0)
        margin_used = float(ms.get("totalMarginUsed") or 0.0)
        withdrawable = float(data.get("withdrawable") or 0.0)

        positions: list[dict[str, Any]] = []
        for entry in data.get("assetPositions") or []:
            pos = entry.get("position") or {}
            szi = float(pos.get("szi") or 0.0)
            if abs(szi) <= 1e-12:
                continue
            lev_obj = pos.get("leverage") or {}
            lev_val = float(lev_obj.get("value") or 1.0)
            entry_px = float(pos.get("entryPx") or 0.0)
            pos_val = abs(float(pos.get("positionValue") or 0.0))
            liq_px_raw = pos.get("liquidationPx")
            liq_px = float(liq_px_raw) if liq_px_raw not in (None, "") else None
            upnl = float(pos.get("unrealizedPnl") or 0.0)
            roe = float(pos.get("returnOnEquity") or 0.0) * 100.0
            positions.append(
                {
                    "coin": str(pos.get("coin") or "").upper(),
                    "side": "LONG" if szi > 0 else "SHORT",
                    "size": abs(szi),
                    "entry_price": entry_px,
                    "position_value_usd": round(pos_val, 2),
                    "unrealized_pnl": round(upnl, 2),
                    "roe_pct": round(roe, 2),
                    "leverage": lev_val,
                    "margin_type": str(lev_obj.get("type") or "cross"),
                    "liquidation_price": liq_px,
                }
            )
        positions.sort(key=lambda x: x["position_value_usd"], reverse=True)
        return {
            "address": addr,
            "account_value": round(equity, 2),
            "total_notional_usd": round(total_ntl, 2),
            "total_margin_used": round(margin_used, 2),
            "withdrawable": round(withdrawable, 2),
            "positions": positions,
            "updated_ms": int(time.time() * 1000),
        }


class HyperliquidLiveStream:
    """Hyperliquid 官方 WS 实时 L2 盘口 + 全市场 allMids 0ms 价格环 + $50k+ 巨鲸大单气泡流。"""

    def __init__(
        self,
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        whale_threshold_usd: float = 50_000.0,
        market_adapter: MarketAdapter | None = None,
        outcome_stepper: Callable[[dict[str, float]], Any] | None = None,
    ) -> None:
        self.on_event = on_event
        self.whale_threshold_usd = whale_threshold_usd
        self.market_adapter = market_adapter
        self.outcome_stepper = outcome_stepper
        self._coin: str = "BTC"
        self._switch_event = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None
        self._poll_task: asyncio.Task[Any] | None = None
        self._running = False
        self._last_book_push = 0.0
        self._last_outcome_step = 0.0
        self.connected = False
        self.whale_trades: deque[dict[str, Any]] = deque(maxlen=80)
        self._trade_bucket: dict[tuple[str, int, str], dict[str, Any]] = {}

    def get_coin(self) -> str:
        return self._coin

    def set_coin(self, coin: str) -> None:
        c = self.market_adapter.resolve_hl_coin(coin) if self.market_adapter is not None else MarketAdapter._clean_coin(coin)
        if c != self._coin:
            self._coin = c
            self._switch_event.set()

    def get_whale_trades(self, coin: str | None = None) -> list[dict[str, Any]]:
        if not coin:
            return list(self.whale_trades)
        c = MarketAdapter._clean_coin(coin).upper()
        return [t for t in self.whale_trades if str(t["coin"]).upper() == c]

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.market_adapter is not None:
            try:
                await self.market_adapter.fetch_all_mids()
            except Exception as e:
                logger.debug("Initial allMids seed failed: %s", e)
            self._poll_task = asyncio.create_task(self._allmids_guard_loop(), name="hl_allmids_guard")
        if websockets is not None:
            self._task = asyncio.create_task(self._run_loop(), name="hl_live_ws")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._poll_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._poll_task = None
        self.connected = False

    async def _allmids_guard_loop(self) -> None:
        """每 5 秒确保全市场 allMids 价格环持续采样，并每 20 秒推进一次 SQLite 事件事后收益回填。"""
        while self._running:
            await asyncio.sleep(5.0)
            if not self._running or self.market_adapter is None:
                break
            now = time.time()
            if now - self.market_adapter.price_ring.last_update_sec >= 4.5:
                try:
                    await self.market_adapter.fetch_all_mids()
                except Exception as e:
                    logger.debug("allMids poll fallback failed: %s", e)
            if self.outcome_stepper is not None and (now - self._last_outcome_step >= 20.0):
                self._last_outcome_step = now
                prices = self.market_adapter.price_ring.latest_prices()
                if prices:
                    try:
                        self.outcome_stepper(prices)
                    except Exception as e:
                        logger.debug("outcome_stepper error: %s", e)

    async def _send_sub(self, ws: Any, coin: str, unsubscribe: bool = False, include_all_mids: bool = False) -> None:
        method = "unsubscribe" if unsubscribe else "subscribe"
        for sub_type in ("l2Book", "trades"):
            await ws.send(json.dumps({"method": method, "subscription": {"type": sub_type, "coin": coin}}))
        if include_all_mids and not unsubscribe:
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "allMids"}}))

    async def _run_loop(self) -> None:
        while self._running:
            active_coin = self._coin
            self._switch_event.clear()
            try:
                async with websockets.connect(HL_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                    self.connected = True
                    # allMids 仅在建立 WS 时订阅一次，切币绝不重复订阅
                    await self._send_sub(ws, active_coin, unsubscribe=False, include_all_mids=True)
                    recv_task: asyncio.Task[Any] | None = None
                    switch_task: asyncio.Task[Any] | None = None
                    try:
                        while self._running:
                            if recv_task is None:
                                recv_task = asyncio.create_task(ws.recv())
                            if switch_task is None:
                                switch_task = asyncio.create_task(self._switch_event.wait())
                            done, _ = await asyncio.wait(
                                (recv_task, switch_task),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if switch_task in done:
                                switch_task = None
                                new_coin = self._coin
                                self._switch_event.clear()
                                if new_coin != active_coin:
                                    await self._send_sub(ws, active_coin, unsubscribe=True, include_all_mids=False)
                                    active_coin = new_coin
                                    self._last_book_push = 0.0
                                    await self._send_sub(ws, active_coin, unsubscribe=False, include_all_mids=False)
                            if recv_task in done:
                                raw = recv_task.result()
                                recv_task = None
                                try:
                                    msg = json.loads(raw)
                                except json.JSONDecodeError:
                                    continue
                                await self._handle_msg(msg)
                    finally:
                        for t in (recv_task, switch_task):
                            if t and not t.done():
                                t.cancel()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.connected = False
                logger.debug("HL WS disconnected: %s", e)
                await asyncio.sleep(3.0)
        self.connected = False

    async def _handle_msg(self, msg: dict[str, Any]) -> None:
        ch = msg.get("channel")
        data = msg.get("data")
        if ch == "allMids" and isinstance(data, dict) and self.market_adapter is not None:
            mids = data.get("mids")
            if isinstance(mids, dict):
                self.market_adapter.price_ring.ingest_mids(mids)
            return
        if ch == "l2Book" and isinstance(data, dict):
            raw_coin = str(data.get("coin") or self._coin).strip()
            coin = MarketAdapter._clean_coin(raw_coin)
            # 严禁切币瞬间旧币残留 l2Book 帧污染当前盘口（兼容 xyz:NVDA 大小写）
            if coin.upper() != self._coin.upper():
                return
            now = time.monotonic()
            if now - self._last_book_push < 0.20:
                return
            self._last_book_push = now
            levels = data.get("levels") or [[], []]
            bids = [{"price": float(x["px"]), "size": float(x["sz"]), "total_usd": round(float(x["px"]) * float(x["sz"]), 2)} for x in (levels[0] or [])[:20]]
            asks = [{"price": float(x["px"]), "size": float(x["sz"]), "total_usd": round(float(x["px"]) * float(x["sz"]), 2)} for x in (levels[1] or [])[:20]]
            book_payload = _enrich_orderbook_metrics("hyperliquid", coin, bids, asks)
            if self.market_adapter is not None:
                self.market_adapter._last_book_cache[f"hyperliquid:{coin}"] = (time.time(), book_payload)
            if self.on_event is not None:
                await self.on_event("book_tick", book_payload)
        elif ch == "trades" and isinstance(data, list):
            for tr in data:
                try:
                    coin = str(tr.get("coin") or self._coin).upper()
                    px = float(tr.get("px") or 0.0)
                    sz = float(tr.get("sz") or 0.0)
                    ts_sec = int(tr.get("time") or time.time() * 1000) // 1000
                    side = "BUY" if str(tr.get("side") or "").upper() == "B" else "SELL"
                    ntl = px * sz
                except (TypeError, ValueError):
                    continue
                if ntl <= 0:
                    continue
                bkey = (coin, ts_sec, side)
                b = self._trade_bucket.get(bkey)
                if b is None:
                    b = {"coin": coin, "time": ts_sec, "side": side, "price": px, "notional_usd": ntl, "emitted": False}
                    self._trade_bucket[bkey] = b
                else:
                    b["notional_usd"] += ntl
                    b["price"] = px
                if b["notional_usd"] >= self.whale_threshold_usd and not b["emitted"]:
                    b["emitted"] = True
                    event = {
                        "coin": coin,
                        "time": ts_sec,
                        "side": side,
                        "price": px,
                        "notional_usd": round(b["notional_usd"], 2),
                    }
                    self.whale_trades.append(event)
                    if self.on_event is not None:
                        await self.on_event("whale_trade", event)
            # 清理超过 10 秒的旧聚合桶
            if len(self._trade_bucket) > 120:
                cutoff = int(time.time()) - 10
                self._trade_bucket = {k: v for k, v in self._trade_bucket.items() if k[1] >= cutoff}
