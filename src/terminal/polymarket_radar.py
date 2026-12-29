"""Polymarket 赔率先验异动雷达 V3（纯 Python + httpx + websockets，零 pandas/numpy 依赖）：
- 事件发现：https://gamma-api.polymarket.com/events
- 分钟级概率曲线：https://data-api.polymarket.com/v2/prices-history?token_id={id}&interval=1d
  （严禁调用已下线返回 410 Gone 的 clob.polymarket.com/prices-history）
- 毫秒级订单簿与巨鲸扫单流：wss://ws-subscriptions-clob.polymarket.com/ws/market
- AI 命题极性校准缓存：通过 gemini-decision-2（0 输出 token）识别复杂否定命题并持久化至 SQLite。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections import deque
from typing import Any, Awaitable, Callable

import httpx

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore[assignment]

from src.terminal.alpha_store import AlphaSQLiteStore
from src.terminal.news_engine import NewsEngine, NewsItem

logger = logging.getLogger(__name__)

GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"
DATA_API_HISTORY_URL = "https://data-api.polymarket.com/v2/prices-history"
POLY_CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
DECISIONS_API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) FlashTapeLocal/3.0",
    "Accept": "application/json",
}

TAG_SLUGS = ("crypto", "finance", "economics", "politics")

NOISE_PATTERNS = re.compile(
    r"(?:\bvs\.?\b|\bnba\b|\bnfl\b|\bmlb\b|\bnhl\b|\bncaa\b|\bufc\b|\bpremier\s+league\b|"
    r"\bchampions\s+league\b|\bworld\s+cup\b|\btweets?\s+from\b|#\s*tweets\b|"
    r"\bpost\s+<\d+\s+tweets\b|\bpost\s+\d+[-–]\d+\s+tweets\b|\boscars?\b|\bgrammy\b|\bmovie\b|\bnetflix\b)",
    re.IGNORECASE,
)

POLY_COIN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("BTC", re.compile(r"(?:\bBTC\b|\bbitcoin\b)", re.IGNORECASE)),
    ("ETH", re.compile(r"(?:\bETH\b|\bethereum\b)", re.IGNORECASE)),
    ("SOL", re.compile(r"(?:\bSOL\b|\bsolana\b)", re.IGNORECASE)),
    ("HYPE", re.compile(r"(?:\bHYPE\b|\bhyperliquid\b)", re.IGNORECASE)),
    ("XRP", re.compile(r"(?:\bXRP\b|\bripple\b)", re.IGNORECASE)),
    ("DOGE", re.compile(r"(?:\bDOGE\b|\bdogecoin\b)", re.IGNORECASE)),
    ("BNB", re.compile(r"(?:\bBNB\b|\bbinance\b)", re.IGNORECASE)),
    ("SUI", re.compile(r"(?:\bSUI\b)", re.IGNORECASE)),
    ("LINK", re.compile(r"(?:\bLINK\b|\bchainlink\b)", re.IGNORECASE)),
    ("AVAX", re.compile(r"(?:\bAVAX\b|\bavalanche\b)", re.IGNORECASE)),
    ("AAVE", re.compile(r"(?:\bAAVE\b)", re.IGNORECASE)),
    ("TRUMP", re.compile(r"(?:\$TRUMP\b|\bTRUMP\s+coin\b|\btrump\s+token\b)", re.IGNORECASE)),
]

MACRO_KEYWORDS = re.compile(
    r"(?:\bfed\b|\bfomc\b|\brate\s+cut\b|\brate\s+hike\b|\binterest\s+rate\b|\bcpi\b|\binflation\b|"
    r"\brecession\b|\btariff\b|\bshutdown\b|\btreasury\b|\bsec\b|\betf\b|\bdefault\b|"
    r"\bceasefire\b|\bwar\b|\bstrike\s+on\b|\binvasion\b|\biran\b|\bchina\b|\bpresident\b|"
    r"\bstrategic\s+reserve\b|\bcrypto\b|\bstablecoin\b|\bopenai\b|\bnvidia\b|\ba[i]\b)",
    re.IGNORECASE,
)

NEGATION_PREFIX_RE = re.compile(r"\b(?:not|no|never|fail\s+to|delay|reject|block|deny)\b", re.IGNORECASE)

BEARISH_PROPOSITION_PATTERNS = re.compile(
    r"(?:\bdip\s+to\b|\bdrop\s+to\b|\bfall\s+below\b|\bunder\s+\$|\bbelow\s+\$|\bcrash\b|"
    r"\brecession\b|\brate\s+hikes?\b|\bhikes?\s+(?:interest\s+)?rates?\b|\braise\s+rates?\b|\bdefault\b|\bban\b|\btariffs?\b|\bwar\b|\bstrike\s+on\b|"
    r"\binvasion\b|\bhack\b|\bbankrupt\b|\blawsuit\b|\bshutdown\b|\bdelist\b|\bnegative\b)",
    re.IGNORECASE,
)

BULLISH_PROPOSITION_PATTERNS = re.compile(
    r"(?:\breach\b|\bhit\s+\$|\babove\s+\$|\bover\s+\$|\betf\b|\bapprov|\brate\s+cuts?\b|\bcuts?\s+(?:interest\s+)?rates?\b|\blower\s+rates?\b|"
    r"\bceasefire\b|\bpeace\b|\breserve\b|\bupgrade\b|\blisting\b|\blist\b)",
    re.IGNORECASE,
)


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            out = json.loads(val)
            return out if isinstance(out, list) else []
        except Exception:
            return []
    return []


def is_relevant_market(event: dict[str, Any], market: dict[str, Any], min_vol24: float = 3000.0) -> bool:
    """剔除体育、发推数娱乐盘、已结算盘与僵尸低流动盘。"""
    if event.get("sport") or market.get("sportsMarketType"):
        return False
    if market.get("active") is False or market.get("closed") is True:
        return False
    title = str(event.get("title") or "")
    question = str(market.get("question") or "")
    if NOISE_PATTERNS.search(f"{title} {question}"):
        return False
    vol24 = float(market.get("volume24hr") or market.get("volume24hrClob") or 0.0)
    if vol24 < min_vol24:
        return False
    tids = _parse_json_list(market.get("clobTokenIds"))
    prices = _parse_json_list(market.get("outcomePrices"))
    if not tids or not prices:
        return False
    try:
        yes_prob = float(prices[0])
    except (TypeError, ValueError):
        return False
    if not (0.01 <= yes_prob <= 0.99):
        return False
    return True


def map_poly_to_perp(text: str) -> tuple[list[str], int]:
    """将 Polymarket 命题映射为永续合约标的与多空极性 (+1: YES涨=利多; -1: YES涨=利空)，含否定词反转保护。"""
    coins: list[str] = []
    for sym, pat in POLY_COIN_PATTERNS:
        if pat.search(text) and sym not in coins:
            coins.append(sym)
    if not coins and MACRO_KEYWORDS.search(text):
        coins = ["BTC", "ETH"]
    elif not coins:
        coins = ["BTC"]

    has_bear = bool(BEARISH_PROPOSITION_PATTERNS.search(text))
    has_bull = bool(BULLISH_PROPOSITION_PATTERNS.search(text))
    has_neg = bool(NEGATION_PREFIX_RE.search(text))

    if has_bear and not has_bull:
        polarity = -1
    elif has_bull and not has_bear:
        polarity = 1
    elif has_bear and has_bull:
        polarity = -1
    else:
        polarity = 1

    # 如 "Will the Fed NOT cut rates?" 或 "Will SEC reject/delay Solana ETF?" -> 反转极性
    if has_neg and has_bull and not has_bear:
        polarity = -1
    elif has_neg and has_bear and not has_bull:
        polarity = 1

    return coins[:3], polarity


def compute_history_deltas(
    bars: list[dict[str, Any]],
    current_yes_prob: float,
    now_sec: float | None = None,
) -> dict[str, float]:
    """从 /v2/prices-history 分钟级序列中计算 5m / 15m / 1h 概率跳变（单位：百分点 pp）。"""
    if not bars:
        return {"delta_5m_pp": 0.0, "delta_15m_pp": 0.0, "delta_1h_pp": 0.0}

    cleaned: list[tuple[int, float]] = []
    for b in bars:
        try:
            ts = int(float(b.get("timestamp") or b.get("t") or 0))
            if ts > 10_000_000_000:
                ts //= 1000
            px = float(b.get("price") if b.get("price") is not None else b.get("p"))
            if ts > 0 and 0.0 <= px <= 1.0:
                cleaned.append((ts, px))
        except (TypeError, ValueError):
            continue
    if not cleaned:
        return {"delta_5m_pp": 0.0, "delta_15m_pp": 0.0, "delta_1h_pp": 0.0}

    cleaned.sort(key=lambda x: x[0])
    ref_now = int(now_sec if now_sec is not None else max(time.time(), cleaned[-1][0]))

    def _delta(lookback_sec: int) -> float:
        target_ts = ref_now - lookback_sec
        chosen: tuple[int, float] | None = None
        for ts, px in cleaned:
            if ts <= target_ts:
                chosen = (ts, px)
            else:
                break
        if chosen is None:
            earliest_ts, earliest_px = cleaned[0]
            if ref_now - earliest_ts >= lookback_sec * 0.5:
                chosen = (earliest_ts, earliest_px)
            else:
                return 0.0
        return round((current_yes_prob - chosen[1]) * 100.0, 2)

    return {
        "delta_5m_pp": _delta(300),
        "delta_15m_pp": _delta(900),
        "delta_1h_pp": _delta(3600),
    }


def evaluate_lead_lag(
    *,
    delta_15m_pp: float,
    delta_1h_pp: float,
    polarity: int,
    perp_chg_pct: float | None,
    alert_pp: float = 4.0,
    delta_5m_pp: float = 0.0,
    whale_sweep_usd: float = 0.0,
) -> tuple[str, str, bool, int]:
    """评估隐含多空方向、先验传导状态、是否处于黄金窗口与建议评分（支持毫秒级 WS 大单扫盘加成）。"""
    active_delta = delta_15m_pp if abs(delta_15m_pp) >= abs(delta_5m_pp) else delta_5m_pp
    eff_pp = (active_delta if abs(active_delta) >= 0.5 else delta_1h_pp * 0.6) * polarity
    if eff_pp >= 1.5:
        sentiment = "BULLISH"
    elif eff_pp <= -1.5:
        sentiment = "BEARISH"
    else:
        sentiment = "NEUTRAL"

    ws_fast_trigger = abs(delta_5m_pp) >= max(2.5, alert_pp * 0.72) or (whale_sweep_usd >= 8000.0 and abs(delta_5m_pp) >= 1.8)
    triggered = ws_fast_trigger or abs(delta_15m_pp) >= alert_pp or abs(delta_1h_pp) >= alert_pp * 1.6
    is_golden = False
    perp_val = float(perp_chg_pct) if perp_chg_pct is not None else 0.0

    if triggered and sentiment != "NEUTRAL":
        if (sentiment == "BULLISH" and perp_val < 0.8) or (sentiment == "BEARISH" and perp_val > -0.8):
            status = "WS毫秒黄金窗口" if ws_fast_trigger and whale_sweep_usd >= 5000 else "先验未传导 (黄金窗口)"
            is_golden = True
        elif (sentiment == "BULLISH" and perp_val < 2.2) or (sentiment == "BEARISH" and perp_val > -2.2):
            status = "正在传导计价"
        else:
            status = "合约已大幅计价"
    else:
        status = "平稳监控中"

    whale_bonus = 4 if whale_sweep_usd >= 10_000 else 0
    base_d = max(abs(delta_15m_pp), abs(delta_5m_pp) * 1.25)
    score = min(97, int(74 + base_d * 2.2 + (8 if is_golden else 0) + whale_bonus)) if triggered else 45
    return sentiment, status, is_golden, score


class PolymarketRadar:
    """Polymarket 赔率先验异动雷达 V3（35s Gamma 发现 + CLOB 实时 WebSocket 大单扫盘 + Decision-2 极性校准）。"""

    def __init__(
        self,
        news_engine: NewsEngine | None = None,
        perp_change_fetcher: Callable[[str, int], Awaitable[dict[str, Any] | None]] | None = None,
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        alert_pp_getter: Callable[[], float] | None = None,
        poll_interval_sec: int = 35,
        alpha_store: AlphaSQLiteStore | None = None,
        gemini_key_getter: Callable[[], str] | None = None,
        whale_sweep_usd: float = 5000.0,
    ) -> None:
        self.news_engine = news_engine
        self.perp_change_fetcher = perp_change_fetcher
        self.on_event = on_event
        self.alert_pp_getter = alert_pp_getter
        self.poll_interval_sec = poll_interval_sec
        self.alpha_store = alpha_store
        self.gemini_key_getter = gemini_key_getter
        self.whale_sweep_usd = whale_sweep_usd

        self._items: list[dict[str, Any]] = []
        self._items_by_token: dict[str, dict[str, Any]] = {}
        self._ws_ticks: dict[str, deque[tuple[float, float]]] = {}
        self._ws_whale_usd: dict[str, tuple[float, float]] = {}
        self._ws_resub_event = asyncio.Event()
        self._ws_connected: bool = False
        self._ws_events_count: int = 0
        self._last_ws_broadcast: float = 0.0
        self._calibrating_ids: set[str] = set()

        self._last_scan_ms: int = 0
        self._last_error: str = ""
        self._history_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._alert_cooldown: dict[str, float] = {}
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        self._ws_task: asyncio.Task[Any] | None = None
        self._scan_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(timeout=10.0, headers=HEADERS)

    def _alert_pp(self) -> float:
        try:
            val = float(self.alert_pp_getter()) if self.alert_pp_getter else 4.0
            return max(1.0, min(30.0, val))
        except Exception:
            return 4.0

    def get_snapshot(self) -> dict[str, Any]:
        alert_pp = self._alert_pp()
        anomalies = sum(1 for x in self._items if x.get("triggered"))
        golden_count = sum(1 for x in self._items if x.get("is_golden_lead"))
        return {
            "items": list(self._items[:40]),
            "total_monitored": len(self._items),
            "anomaly_count": anomalies,
            "golden_count": golden_count,
            "alert_pp": alert_pp,
            "ws_connected": self._ws_connected,
            "ws_events_count": self._ws_events_count,
            "last_scan_ms": self._last_scan_ms,
            "last_error": self._last_error,
        }

    async def _calibrate_market_polarity(self, market_id: str, text: str, default_coins: list[str]) -> None:
        """可选预测市场命题极性校准：仅当显式设置 FLASHTAPE_CALIBRATION_MODEL 时启用并写入 SQLite 缓存。"""
        calib_model = os.getenv("FLASHTAPE_CALIBRATION_MODEL", "").strip()
        if not calib_model or not self.alpha_store or not self.gemini_key_getter:
            return
        gm_key = (self.gemini_key_getter() or "").strip()
        if not gm_key or market_id in self._calibrating_ids:
            return
        self._calibrating_ids.add(market_id)
        try:
            resp = await self._client.post(
                DECISIONS_API_URL,
                headers={"x-goog-api-key": gm_key, "Content-Type": "application/json"},
                json={
                    "model": calib_model,
                    "input": f"Prediction Market Proposition: {text}\nPrimary Crypto Asset: {default_coins[0] if default_coins else 'BTC'}",
                    "questions": {
                        "yes_rising_effect": {
                            "type": "choice",
                            "instructions": "If the YES probability of this prediction market jumps sharply higher, is that bullish or bearish for the primary crypto asset?",
                            "criteria": {
                                "BULLISH": "YES happening is positive/supportive for crypto prices (e.g. rate cut, ETF approval, ceasefire, price reaching higher target).",
                                "BEARISH": "YES happening is negative/harmful for crypto prices (e.g. rate hike, recession, tariff, ban, delay/rejection, price dropping below target).",
                            },
                        }
                    },
                },
                timeout=12.0,
            )
            if resp.status_code == 200:
                ans = (resp.json().get("answers") or {}).get("yes_rising_effect") or {}
                choice = str(ans.get("choice") or "").upper()
                conf = float(ans.get("confidence") or 0.0)
                if choice in ("BULLISH", "BEARISH"):
                    pol = 1 if choice == "BULLISH" else -1
                    save_fn = getattr(self.alpha_store, "save_poly_semantics_async", self.alpha_store.save_poly_semantics)
                    save_fn(market_id, text, default_coins, pol, conf)
        except Exception as e:
            logger.debug("Poly polarity calibration skipped (%s): %s", market_id, e)
        finally:
            self._calibrating_ids.discard(market_id)

    async def _fetch_tag_events(self, tag: str) -> list[dict[str, Any]]:
        resp = await self._client.get(
            GAMMA_EVENTS_URL,
            params={
                "active": "true",
                "closed": "false",
                "tag_slug": tag,
                "order": "volume24hr",
                "ascending": "false",
                "limit": 15,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    async def _fetch_history(self, token_id: str, sem: asyncio.Semaphore) -> list[dict[str, Any]]:
        now = time.time()
        cached = self._history_cache.get(token_id)
        if cached and (now - cached[0] < 45.0):
            return cached[1]
        async with sem:
            try:
                resp = await self._client.get(
                    DATA_API_HISTORY_URL,
                    params={"token_id": token_id, "interval": "1d"},
                )
                resp.raise_for_status()
                payload = resp.json()
                bars = payload.get("data") if isinstance(payload, dict) else []
                if isinstance(bars, list):
                    self._history_cache[token_id] = (now, bars)
                    return bars
            except Exception as e:
                logger.debug("Polymarket history fetch failed (%s): %s", token_id[:12], e)
        return cached[1] if cached else []

    async def _emit_news_alert_if_needed(self, row: dict[str, Any], is_ws_instant: bool = False) -> None:
        if not (row.get("triggered") and row.get("implied_sentiment") in ("BULLISH", "BEARISH")):
            return
        now_sec = time.time()
        cd_key = f"{row['market_id']}:{row['implied_sentiment']}"
        if now_sec - self._alert_cooldown.get(cd_key, 0.0) < 1800:
            return
        self._alert_cooldown[cd_key] = now_sec
        if self.news_engine is None:
            return
        bucket = int(now_sec // 1800)
        dir_txt = "偏利多" if row["implied_sentiment"] == "BULLISH" else "偏利空"
        perp_tip = f"{row['perp_coin']} 近5m {row['perp_chg_5m_pct']:+.2f}%" if row.get("perp_chg_5m_pct") is not None else ""
        whale_usd = float(row.get("ws_whale_usd") or 0.0)
        whale_prefix = f"WS扫单 ${whale_usd:,.0f} · " if (is_ws_instant and whale_usd >= self.whale_sweep_usd) else ""
        item = NewsItem(
            id=f"pm_{row['market_id']}_{bucket}",
            source="Polymarket",
            source_group="poly",
            title=f"[{whale_prefix}赔率异动 YES={row['yes_pct']}%] {row['question']}",
            body=f"24h成交额 ${row['vol24_usd']:,.0f} | 5m {row['delta_5m_pp']:+.1f}pp / 15m {row['delta_15m_pp']:+.1f}pp / 1h {row['delta_1h_pp']:+.1f}pp",
            url=row["url"],
            timestamp_ms=int(now_sec * 1000),
            coins=list(row["coins"]),
            score=int(row["score"]),
            sentiment=row["implied_sentiment"],
            tag="先验赔率WS" if is_ws_instant else "先验赔率",
            ai_summary=f"{whale_prefix}Polymarket 赔率 5m {row['delta_5m_pp']:+.1f}pp / 15m {row['delta_15m_pp']:+.1f}pp，对 {row['perp_coin']} {dir_txt}；{perp_tip}",
            priced_in_pct=row.get("perp_chg_5m_pct"),
            priced_in_badge=row["lead_lag_status"],
        )
        await self.news_engine.ingest_external_item(item, broadcast=True)

    async def scan_once(self) -> dict[str, Any]:
        async with self._scan_lock:
            alert_pp = self._alert_pp()
            try:
                tag_results = await asyncio.gather(
                    *(self._fetch_tag_events(t) for t in TAG_SLUGS),
                    return_exceptions=True,
                )
                seen_markets: set[str] = set()
                candidates: list[dict[str, Any]] = []
                for tag, res in zip(TAG_SLUGS, tag_results):
                    if not isinstance(res, list):
                        continue
                    for ev in res:
                        slug = str(ev.get("slug") or "")
                        ev_title = str(ev.get("title") or "")
                        for m in (ev.get("markets") or [])[:6]:
                            mid = str(m.get("id") or "")
                            if not mid or mid in seen_markets:
                                continue
                            if not is_relevant_market(ev, m):
                                continue
                            seen_markets.add(mid)
                            tids = _parse_json_list(m.get("clobTokenIds"))
                            prices = _parse_json_list(m.get("outcomePrices"))
                            yes_tid = str(tids[0])
                            yes_prob = float(prices[0])
                            question = str(m.get("question") or ev_title)
                            vol24 = float(m.get("volume24hr") or m.get("volume24hrClob") or 0.0)
                            full_q = f"{ev_title} {question}"

                            cached_sem = self.alpha_store.get_cached_poly_semantics(mid) if self.alpha_store else None
                            if cached_sem:
                                coins = cached_sem["coins"]
                                polarity = cached_sem["polarity"]
                            else:
                                coins, polarity = map_poly_to_perp(full_q)
                                if self.alpha_store and self.gemini_key_getter and len(candidates) < 24:
                                    asyncio.create_task(self._calibrate_market_polarity(mid, full_q, coins))

                            candidates.append(
                                {
                                    "market_id": mid,
                                    "tag": tag,
                                    "event_title": ev_title,
                                    "question": question,
                                    "slug": slug,
                                    "url": f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com",
                                    "yes_token_id": yes_tid,
                                    "yes_prob": yes_prob,
                                    "yes_pct": round(yes_prob * 100.0, 1),
                                    "vol24_usd": round(vol24, 2),
                                    "delta_24h_pp": round(float(m.get("oneDayPriceChange") or 0.0) * 100.0, 2),
                                    "coins": coins,
                                    "polarity": polarity,
                                }
                            )

                candidates.sort(key=lambda x: x["vol24_usd"], reverse=True)
                top = candidates[:24]

                sem = asyncio.Semaphore(5)
                histories = await asyncio.gather(*(self._fetch_history(c["yes_token_id"], sem) for c in top))

                unique_coins = list(dict.fromkeys(c["coins"][0] for c in top if c["coins"]))
                perp_map: dict[str, float] = {}
                if self.perp_change_fetcher and unique_coins:
                    p_res = await asyncio.gather(
                        *(self.perp_change_fetcher(sym, 0) for sym in unique_coins),
                        return_exceptions=True,
                    )
                    for sym, r in zip(unique_coins, p_res):
                        if isinstance(r, dict) and r.get("change_5m_pct") is not None:
                            perp_map[sym] = float(r["change_5m_pct"])

                now_sec = time.time()
                now_ms = int(now_sec * 1000)
                old_tokens = set(self._items_by_token.keys())
                enriched: list[dict[str, Any]] = []
                new_token_map: dict[str, dict[str, Any]] = {}

                for cand, bars in zip(top, histories):
                    tid = cand["yes_token_id"]
                    ws_dq = self._ws_ticks.get(tid)
                    live_prob = ws_dq[-1][1] if (ws_dq and (now_sec - ws_dq[-1][0] < 25.0)) else cand["yes_prob"]
                    deltas = compute_history_deltas(bars, live_prob)
                    d5 = deltas["delta_5m_pp"]
                    if ws_dq and len(ws_dq) >= 2:
                        ref_ws = ws_dq[0][1]
                        for t_s, p_s in ws_dq:
                            if t_s <= now_sec - 300:
                                ref_ws = p_s
                            else:
                                break
                        ws_d5 = round((live_prob - ref_ws) * 100.0, 2)
                        if abs(ws_d5) > abs(d5):
                            d5 = ws_d5

                    d15 = deltas["delta_15m_pp"]
                    d1h = deltas["delta_1h_pp"]
                    whale_rec = self._ws_whale_usd.get(tid)
                    whale_usd = whale_rec[1] if (whale_rec and now_sec - whale_rec[0] < 300) else 0.0

                    main_coin = cand["coins"][0]
                    perp_chg = perp_map.get(main_coin)
                    sentiment, status, is_golden, score = evaluate_lead_lag(
                        delta_15m_pp=d15,
                        delta_1h_pp=d1h,
                        polarity=cand["polarity"],
                        perp_chg_pct=perp_chg,
                        alert_pp=alert_pp,
                        delta_5m_pp=d5,
                        whale_sweep_usd=whale_usd,
                    )
                    triggered = score > 50 and status != "平稳监控中"
                    row = {
                        **cand,
                        "yes_prob": live_prob,
                        "yes_pct": round(live_prob * 100.0, 1),
                        "delta_5m_pp": d5,
                        "delta_15m_pp": d15,
                        "delta_1h_pp": d1h,
                        "ws_whale_usd": round(whale_usd, 2),
                        "perp_coin": main_coin,
                        "perp_chg_5m_pct": round(perp_chg, 2) if perp_chg is not None else None,
                        "implied_sentiment": sentiment,
                        "lead_lag_status": status,
                        "is_golden_lead": is_golden,
                        "triggered": triggered,
                        "score": score,
                        "updated_ms": now_ms,
                    }
                    enriched.append(row)
                    new_token_map[tid] = row

                enriched.sort(
                    key=lambda x: (
                        1 if x["is_golden_lead"] else 0,
                        1 if x["triggered"] else 0,
                        max(abs(x["delta_15m_pp"]), abs(x["delta_5m_pp"])) * 2.5
                        + abs(x["delta_1h_pp"]) * 0.8
                        + math.log10(max(10.0, x["vol24_usd"])),
                    ),
                    reverse=True,
                )

                self._items = enriched
                self._items_by_token = new_token_map
                self._last_scan_ms = now_ms
                self._last_error = ""

                if set(new_token_map.keys()) != old_tokens:
                    self._ws_resub_event.set()

                for row in enriched:
                    await self._emit_news_alert_if_needed(row, is_ws_instant=False)

                snap = self.get_snapshot()
                if self.on_event is not None:
                    await self.on_event("poly_update", snap)
                return snap
            except Exception as e:
                self._last_error = str(e)[:160]
                logger.debug("Polymarket scan error: %s", e)
                return self.get_snapshot()

    async def _handle_ws_frame(self, frame: dict[str, Any]) -> None:
        tid = str(frame.get("asset_id") or "")
        if not tid or tid not in self._items_by_token:
            return
        self._ws_events_count += 1
        now_sec = time.time()
        ev_type = str(frame.get("event_type") or "")

        new_prob: float | None = None
        sweep_usd = 0.0

        if frame.get("price") is not None:
            try:
                p = float(frame["price"])
                sz = float(frame.get("size") or 0.0)
                if 0.001 <= p <= 0.999:
                    new_prob = p
                    sweep_usd = p * sz
            except (TypeError, ValueError):
                pass
        elif frame.get("last_trade_price") is not None:
            try:
                p = float(frame["last_trade_price"])
                if 0.001 <= p <= 0.999:
                    new_prob = p
            except (TypeError, ValueError):
                pass

        if new_prob is None and ("bids" in frame or "asks" in frame or ev_type == "book"):
            bids = frame.get("bids") or []
            asks = frame.get("asks") or []
            try:
                bb = max((float(x["price"]) for x in bids), default=0.0) if bids else 0.0
                ba = min((float(x["price"]) for x in asks), default=0.0) if asks else 0.0
                if bb > 0 and ba > 0 and ba >= bb:
                    new_prob = (bb + ba) / 2.0
            except (KeyError, TypeError, ValueError):
                pass

        if isinstance(frame.get("changes"), list):
            for ch in frame["changes"]:
                if isinstance(ch, dict):
                    try:
                        p = float(ch.get("price") or 0.0)
                        sz = float(ch.get("size") or 0.0)
                        sweep_usd = max(sweep_usd, p * sz)
                    except (TypeError, ValueError):
                        pass

        if new_prob is None:
            return

        dq = self._ws_ticks.get(tid)
        if dq is None:
            dq = deque(maxlen=180)
            self._ws_ticks[tid] = dq
        dq.append((now_sec, new_prob))

        if sweep_usd >= self.whale_sweep_usd:
            prev_w = self._ws_whale_usd.get(tid, (0.0, 0.0))
            best_w = max(sweep_usd, prev_w[1] if now_sec - prev_w[0] < 120 else 0.0)
            self._ws_whale_usd[tid] = (now_sec, best_w)

        row = self._items_by_token[tid]
        old_prob = float(row.get("yes_prob") or new_prob)
        ref_5m = dq[0][1]
        for t_s, p_s in dq:
            if t_s <= now_sec - 300:
                ref_5m = p_s
            else:
                break
        ws_d5 = round((new_prob - ref_5m) * 100.0, 2)
        instant_jump_pp = abs(new_prob - old_prob) * 100.0

        row["yes_prob"] = new_prob
        row["yes_pct"] = round(new_prob * 100.0, 1)
        if abs(ws_d5) > abs(float(row.get("delta_5m_pct") or row.get("delta_5m_pp") or 0.0)):
            row["delta_5m_pp"] = ws_d5
        whale_rec = self._ws_whale_usd.get(tid)
        whale_now = whale_rec[1] if (whale_rec and now_sec - whale_rec[0] < 300) else 0.0
        row["ws_whale_usd"] = round(whale_now, 2)

        # 当检测到瞬时跳变 >= 1.5pp 或巨鲸扫单 >= $5k 时，毫秒级重算先验黄金窗口！
        if instant_jump_pp >= 1.5 or sweep_usd >= self.whale_sweep_usd:
            perp_chg = row.get("perp_chg_5m_pct")
            if self.perp_change_fetcher and row.get("perp_coin"):
                try:
                    ctx = await self.perp_change_fetcher(row["perp_coin"], 0)
                    if isinstance(ctx, dict) and ctx.get("change_5m_pct") is not None:
                        perp_chg = round(float(ctx["change_5m_pct"]), 2)
                        row["perp_chg_5m_pct"] = perp_chg
                except Exception:
                    pass
            alert_pp = self._alert_pp()
            sentiment, status, is_golden, score = evaluate_lead_lag(
                delta_15m_pp=float(row.get("delta_15m_pp") or 0.0),
                delta_1h_pp=float(row.get("delta_1h_pp") or 0.0),
                polarity=int(row.get("polarity") or 1),
                perp_chg_pct=perp_chg,
                alert_pp=alert_pp,
                delta_5m_pp=float(row.get("delta_5m_pp") or 0.0),
                whale_sweep_usd=whale_now,
            )
            row["implied_sentiment"] = sentiment
            row["lead_lag_status"] = status
            row["is_golden_lead"] = is_golden
            row["triggered"] = score > 50 and status != "平稳监控中"
            row["score"] = score
            row["updated_ms"] = int(now_sec * 1000)

            await self._emit_news_alert_if_needed(row, is_ws_instant=True)
            if self.on_event is not None and (now_sec - self._last_ws_broadcast >= 1.2):
                self._last_ws_broadcast = now_sec
                await self.on_event("poly_update", self.get_snapshot())

    async def _clob_ws_loop(self) -> None:
        if websockets is None:
            return
        while self._running:
            tids = list(self._items_by_token.keys())[:30]
            if not tids:
                await asyncio.sleep(2.0)
                continue
            self._ws_resub_event.clear()
            try:
                async with websockets.connect(POLY_CLOB_WS_URL, ping_interval=20, ping_timeout=15, open_timeout=10) as ws:
                    self._ws_connected = True
                    await ws.send(json.dumps({"assets_ids": tids, "type": "market"}))
                    while self._running and not self._ws_resub_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        if not raw or raw in ("PONG", "PING"):
                            continue
                        try:
                            parsed = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        frames = parsed if isinstance(parsed, list) else [parsed]
                        for fr in frames:
                            if isinstance(fr, dict):
                                await self._handle_ws_frame(fr)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._ws_connected = False
                logger.debug("Polymarket CLOB WS reconnect: %s", e)
                await asyncio.sleep(4.0)
        self._ws_connected = False

    async def _loop(self) -> None:
        while self._running:
            await self.scan_once()
            await asyncio.sleep(self.poll_interval_sec)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="polymarket_radar")
        if websockets is not None:
            self._ws_task = asyncio.create_task(self._clob_ws_loop(), name="polymarket_clob_ws")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._ws_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._ws_task = None
        self._ws_connected = False
        await self._client.aclose()
