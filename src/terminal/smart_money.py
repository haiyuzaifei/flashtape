"""聪明钱雷达内核（纯异步、零 pandas/numpy、1C1G 内存友好）：
1. Hyperliquid 全网主网 Leaderboard 流式裁剪 Top 150（过滤超高频做市号，自动筛选方向性大户）；
2. 单地址 4 维深度透视：主网 + HIP-3(xyz) 实盘持仓、盘口挂单与止损触发单、近 2000 笔成交画像、净值曲线；
3. 自动 Top + 用户自选持久化监控池，后台差分检测开仓/加仓/反手/平仓并实时推入 Live Tape 与 WS；
4. 当前币种聪明钱多空聚光灯 + K 线成本/止损/强平叠加线；
5. 跨所公开实盘追踪（原生 Binance 带单 / OKX 跟单通用直连 + 可选外部对手盘聚合源实时重算浮盈与成本拆解）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from src.terminal.market_adapter import EVM_ADDR_RE, HL_INFO_URL, MarketAdapter
from src.terminal.news_engine import NewsItem

logger = logging.getLogger(__name__)

HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
BN_LEAD_DETAIL_URL = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail"
BN_LEAD_POS_URL = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-data/positions"
OKX_COPY_POS_URL = "https://www.okx.com/api/v5/copytrading/public-current-subpositions"

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_WATCH_PATH = ROOT_DIR / "data" / "smart_money_watch.json"

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "application/json",
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        x = float(val)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def _short_addr(addr: str) -> str:
    s = (addr or "").strip()
    if len(s) <= 12:
        return s
    return f"{s[:6]}...{s[-4:]}"


def _clean_coin_short(sym: str) -> str:
    s = str(sym or "").strip().upper()
    if s.startswith("XYZ:"):
        return s
    for suf in ("-USDT-SWAP", "-USD-SWAP", "USDT", "USDC", "USD"):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s


def compute_fills_profile(fills: list[dict[str, Any]], now_ms: int | None = None) -> dict[str, Any]:
    """纯 Python 统计 Hyperliquid 最近成交画像（30d 胜率、盈亏因子、已实现盈亏、偏好币种与近期成交）。"""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    cutoff_30d = now - 30 * 86400 * 1000
    wins = 0
    losses = 0
    gross_win = 0.0
    gross_loss = 0.0
    total_pnl = 0.0
    long_cnt = 0
    short_cnt = 0
    coin_vol: dict[str, float] = {}
    recent: list[dict[str, Any]] = []

    sorted_fills = sorted(fills or [], key=lambda x: int(x.get("time") or 0), reverse=True)
    for f in sorted_fills:
        ts = int(f.get("time") or 0)
        coin = str(f.get("coin") or "").upper()
        px = _safe_float(f.get("px"))
        sz = abs(_safe_float(f.get("sz")))
        ntl = px * sz
        cpnl = _safe_float(f.get("closedPnl"))
        direction = str(f.get("dir") or "")
        side_raw = str(f.get("side") or "")

        if len(recent) < 20:
            recent.append(
                {
                    "time_ms": ts,
                    "coin": coin,
                    "dir": direction or ("BUY" if side_raw == "B" else "SELL"),
                    "side": "BUY" if side_raw == "B" else "SELL",
                    "price": px,
                    "size": round(sz, 6),
                    "notional_usd": round(ntl, 2),
                    "closed_pnl": round(cpnl, 2),
                }
            )
        if ts < cutoff_30d:
            continue
        if coin:
            coin_vol[coin] = coin_vol.get(coin, 0.0) + ntl
        if "Long" in direction or side_raw == "B":
            long_cnt += 1
        else:
            short_cnt += 1
        if abs(cpnl) > 1e-6:
            total_pnl += cpnl
            if cpnl > 0:
                wins += 1
                gross_win += cpnl
            else:
                losses += 1
                gross_loss += abs(cpnl)

    closed_n = wins + losses
    win_rate = round(wins / closed_n * 100.0, 1) if closed_n > 0 else 0.0
    pf = round(gross_win / gross_loss, 2) if gross_loss > 1e-6 else (9.99 if gross_win > 0 else 0.0)
    top_coins = [
        {"coin": c, "volume_usd": round(v, 0)}
        for c, v in sorted(coin_vol.items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]
    bias = "偏多" if long_cnt > short_cnt * 1.25 else ("偏空" if short_cnt > long_cnt * 1.25 else "均衡")
    return {
        "closed_trades_30d": closed_n,
        "wins_30d": wins,
        "losses_30d": losses,
        "win_rate_30d_pct": win_rate,
        "profit_factor_30d": pf,
        "realized_pnl_30d": round(total_pnl, 2),
        "long_fills_30d": long_cnt,
        "short_fills_30d": short_cnt,
        "bias_30d": bias,
        "top_coins_30d": top_coins,
        "recent_fills": recent,
    }


def diff_position_snapshots(
    trader_label: str,
    trader_id: str,
    source_name: str,
    prev_positions: dict[str, dict[str, Any]],
    curr_positions: dict[str, dict[str, Any]],
    min_notional_usd: float = 25_000.0,
) -> list[dict[str, Any]]:
    """对比前后两次持仓快照，识别新开仓、大幅加仓、大幅减仓、反手与全平异动。"""
    events: list[dict[str, Any]] = []
    all_coins = sorted(set(prev_positions.keys()) | set(curr_positions.keys()))
    for coin in all_coins:
        p0 = prev_positions.get(coin)
        p1 = curr_positions.get(coin)
        if p0 is None and p1 is not None:
            ntl = _safe_float(p1.get("notional_usd"))
            if ntl >= min_notional_usd:
                events.append(
                    {
                        "action": "OPEN",
                        "action_cn": "新开",
                        "trader": trader_label,
                        "trader_id": trader_id,
                        "source": source_name,
                        "coin": coin,
                        "side": str(p1.get("side") or "LONG").upper(),
                        "notional_usd": round(ntl, 2),
                        "delta_usd": round(ntl, 2),
                        "entry_price": _safe_float(p1.get("entry_price")),
                        "leverage": _safe_float(p1.get("leverage"), 1.0),
                        "liq_price": p1.get("liq_price"),
                    }
                )
        elif p0 is not None and p1 is None:
            old_ntl = _safe_float(p0.get("notional_usd"))
            if old_ntl >= min_notional_usd:
                events.append(
                    {
                        "action": "CLOSE",
                        "action_cn": "全平",
                        "trader": trader_label,
                        "trader_id": trader_id,
                        "source": source_name,
                        "coin": coin,
                        "side": str(p0.get("side") or "LONG").upper(),
                        "notional_usd": 0.0,
                        "delta_usd": round(-old_ntl, 2),
                        "entry_price": _safe_float(p0.get("entry_price")),
                        "leverage": _safe_float(p0.get("leverage"), 1.0),
                        "liq_price": None,
                    }
                )
        elif p0 is not None and p1 is not None:
            s0 = str(p0.get("side") or "LONG").upper()
            s1 = str(p1.get("side") or "LONG").upper()
            n0 = _safe_float(p0.get("notional_usd"))
            n1 = _safe_float(p1.get("notional_usd"))
            if s0 != s1 and max(n0, n1) >= min_notional_usd:
                events.append(
                    {
                        "action": "REVERSE",
                        "action_cn": "反手",
                        "trader": trader_label,
                        "trader_id": trader_id,
                        "source": source_name,
                        "coin": coin,
                        "side": s1,
                        "notional_usd": round(n1, 2),
                        "delta_usd": round(n1, 2),
                        "entry_price": _safe_float(p1.get("entry_price")),
                        "leverage": _safe_float(p1.get("leverage"), 1.0),
                        "liq_price": p1.get("liq_price"),
                    }
                )
            elif n0 > 0:
                delta = n1 - n0
                ratio = abs(delta) / n0
                if ratio >= 0.35 and abs(delta) >= min_notional_usd:
                    is_add = delta > 0
                    events.append(
                        {
                            "action": "ADD" if is_add else "REDUCE",
                            "action_cn": "加仓" if is_add else "减仓",
                            "trader": trader_label,
                            "trader_id": trader_id,
                            "source": source_name,
                            "coin": coin,
                            "side": s1,
                            "notional_usd": round(n1, 2),
                            "delta_usd": round(delta, 2),
                            "entry_price": _safe_float(p1.get("entry_price")),
                            "leverage": _safe_float(p1.get("leverage"), 1.0),
                            "liq_price": p1.get("liq_price"),
                        }
                    )
    return events


class SmartMoneyEngine:
    """Hyperliquid 链上聪明钱 + 跨所大V/对手盘实时雷达引擎。"""

    def __init__(
        self,
        market_adapter: MarketAdapter,
        watch_path: Path = DEFAULT_WATCH_PATH,
        default_compare_url: str = "",
        compare_attribution: str = "",
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        on_news_item: Callable[[NewsItem, bool], Awaitable[bool]] | None = None,
    ) -> None:
        self.market = market_adapter
        self.watch_path = watch_path
        self.default_compare_url = (default_compare_url or "").strip().rstrip("/")
        self.compare_attribution = (compare_attribution or "").strip()
        self.on_event = on_event
        self.on_news_item = on_news_item

        self._http = httpx.AsyncClient(
            timeout=15.0,
            headers=HTTP_HEADERS,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._running = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._inflight: dict[str, asyncio.Future[Any]] = {}

        # 持久化监控配置
        self._watch_cfg: dict[str, Any] = {
            "auto_follow_top": True,
            "auto_top_count": 5,
            "alert_min_usd": 25_000.0,
            "watchlist": [],  # [{"address": "0x...", "label": "...", "added_ms": ...}]
            "exchange_watchlist": [],  # [{"venue": "binance_lead"|"okx_lead", "id": "...", "label": "..."}]
            "custom_compare_url": "",
        }
        self._load_watch_cfg()

        # 内存有界缓存
        self._lb_rows: list[dict[str, Any]] = []
        self._lb_updated_ms: int = 0
        self._lb_total_accounts: int = 0
        self._lb_error: str = ""

        self._profile_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._watch_snapshots: dict[str, dict[str, Any]] = {}  # addr_lower -> latest hl state
        self._prev_pos_map: dict[str, dict[str, dict[str, Any]]] = {}  # key -> {coin: pos}
        self._seeded_keys: set[str] = set()
        self._recent_alerts: list[dict[str, Any]] = []

        # 外部对手盘聚合源（熬鹰 × 欧阳）缓存（支持 ETag 304）
        self._compare_raw: dict[str, Any] = {}
        self._compare_etags: dict[str, str] = {}
        self._compare_updated_ms: int = 0
        self._compare_error: str = ""

    def _load_watch_cfg(self) -> None:
        if not self.watch_path.exists():
            return
        try:
            loaded = json.loads(self.watch_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self._watch_cfg.update(loaded)
        except Exception as e:
            logger.warning("读取聪明钱监控配置失败: %s", e)

    def _save_watch_cfg(self) -> None:
        try:
            self.watch_path.parent.mkdir(parents=True, exist_ok=True)
            self.watch_path.write_text(json.dumps(self._watch_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(self.watch_path, 0o600)
            except OSError:
                pass
        except Exception as e:
            logger.warning("保存聪明钱监控配置失败: %s", e)

    def effective_compare_url(self) -> str:
        custom = str(self._watch_cfg.get("custom_compare_url") or "").strip().rstrip("/")
        if custom.startswith(("https://", "http://")):
            return custom
        env_url = os.environ.get("FLASHTAPE_COMPARE_FEED_URL", "").strip().rstrip("/")
        if env_url.startswith(("https://", "http://")):
            return env_url
        return self.default_compare_url

    async def _single_flight(self, key: str, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
        existing = self._inflight.get(key)
        if existing is not None and not existing.done():
            return await existing
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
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

    # =========================================================================
    # 1. Hyperliquid 全网主网 Leaderboard（低内存 Top 150 精简裁剪）
    # =========================================================================

    @staticmethod
    def _parse_leaderboard_rows(raw_rows: list[dict[str, Any]], max_keep: int = 150) -> list[dict[str, Any]]:
        """流式提取并裁剪 Top 150 精简榜单，彻底避免把 48,883 条原始 JSON 常驻 1C1G 内存。"""
        parsed: list[dict[str, Any]] = []
        for row in raw_rows or []:
            if not isinstance(row, dict):
                continue
            addr = str(row.get("ethAddress") or "").strip()
            if not EVM_ADDR_RE.match(addr):
                continue
            eq = _safe_float(row.get("accountValue"))
            if eq < 10_000.0:
                continue
            win_map: dict[str, dict[str, float]] = {}
            for pair in (row.get("windowPerformances") or []):
                if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], dict):
                    wname = str(pair[0])
                    wobj = pair[1]
                    win_map[wname] = {
                        "pnl": round(_safe_float(wobj.get("pnl")), 2),
                        "roi_pct": round(_safe_float(wobj.get("roi")) * 100.0, 2),
                        "vlm": round(_safe_float(wobj.get("vlm")), 0),
                    }
            m_perf = win_map.get("month") or {}
            w_perf = win_map.get("week") or {}
            d_perf = win_map.get("day") or {}
            a_perf = win_map.get("allTime") or {}
            m_vlm = m_perf.get("vlm", 0.0)
            m_roi = m_perf.get("roi_pct", 0.0)
            turnover_x = (m_vlm / eq) if eq > 0 else 0.0
            # 高频做市/刷量特征：月换手率 > 180 倍且月收益率绝对值 < 12%
            is_likely_mm = bool(turnover_x > 180.0 and abs(m_roi) < 12.0)
            parsed.append(
                {
                    "address": addr,
                    "display_name": str(row.get("displayName") or "").strip() or _short_addr(addr),
                    "has_name": bool(str(row.get("displayName") or "").strip()),
                    "account_value": round(eq, 2),
                    "day_pnl": d_perf.get("pnl", 0.0),
                    "day_roi_pct": d_perf.get("roi_pct", 0.0),
                    "week_pnl": w_perf.get("pnl", 0.0),
                    "week_roi_pct": w_perf.get("roi_pct", 0.0),
                    "month_pnl": m_perf.get("pnl", 0.0),
                    "month_roi_pct": m_roi,
                    "month_vlm": m_vlm,
                    "all_pnl": a_perf.get("pnl", 0.0),
                    "all_roi_pct": a_perf.get("roi_pct", 0.0),
                    "turnover_30d_x": round(turnover_x, 1),
                    "is_likely_mm": is_likely_mm,
                }
            )

        # 合并四路精英子集（月盈利前 80 + 周盈利前 50 + 总盈利前 50 + 具名高盈利前 40），不足 max_keep 时按月盈利补齐
        picked: dict[str, dict[str, Any]] = {}
        for sort_fn, take in (
            (lambda x: x["month_pnl"], 80),
            (lambda x: x["week_pnl"], 50),
            (lambda x: x["all_pnl"], 50),
            (lambda x: (1 if x["has_name"] else 0, x["month_pnl"]), 40),
            (lambda x: x["month_pnl"], max_keep),
        ):
            for item in sorted(parsed, key=sort_fn, reverse=True)[:take]:
                picked[item["address"].lower()] = item
                if len(picked) >= max_keep:
                    break
            if len(picked) >= max_keep:
                break
        out = sorted(picked.values(), key=lambda x: x["month_pnl"], reverse=True)
        return out[:max_keep]

    async def refresh_leaderboard(self, force: bool = False) -> list[dict[str, Any]]:
        now_ms = int(time.time() * 1000)
        if not force and self._lb_rows and (now_ms - self._lb_updated_ms < 15 * 60 * 1000):
            return self._lb_rows

        async def _fetch() -> list[dict[str, Any]]:
            try:
                resp = await self._http.get(HL_LEADERBOARD_URL, timeout=22.0)
                resp.raise_for_status()
                raw = resp.json()
                rows = raw.get("leaderboardRows") or []
                self._lb_total_accounts = len(rows)
                self._lb_rows = self._parse_leaderboard_rows(rows, max_keep=150)
                self._lb_updated_ms = int(time.time() * 1000)
                self._lb_error = ""
            except Exception as e:
                self._lb_error = str(e)[:140]
                logger.warning("刷新 Hyperliquid Leaderboard 失败: %s", e)
            return self._lb_rows

        return await self._single_flight("hl_leaderboard", _fetch)

    async def get_leaderboard(
        self,
        window: str = "month",
        sort_by: str = "pnl",
        min_equity: float = 50_000.0,
        exclude_mm: bool = True,
        search: str = "",
        limit: int = 50,
        force: bool = False,
    ) -> dict[str, Any]:
        rows = await self.refresh_leaderboard(force=force)
        w = window if window in ("day", "week", "month", "all") else "month"
        watched_set = {str(x["address"]).lower() for x in self._effective_watchlist()}
        q = (search or "").strip().lower()

        filtered: list[dict[str, Any]] = []
        for r in rows:
            if exclude_mm and r.get("is_likely_mm"):
                continue
            if float(r.get("account_value") or 0.0) < float(min_equity):
                continue
            if q and (q not in r["display_name"].lower() and q not in r["address"].lower()):
                continue
            item = dict(r)
            item["watched"] = r["address"].lower() in watched_set
            filtered.append(item)

        if sort_by == "roi":
            key_name = f"{w}_roi_pct"
        elif sort_by == "equity":
            key_name = "account_value"
        else:
            key_name = f"{w}_pnl"
        filtered.sort(key=lambda x: float(x.get(key_name) or 0.0), reverse=True)
        lim = max(5, min(120, int(limit)))
        return {
            "rows": filtered[:lim],
            "total_ranked": self._lb_total_accounts,
            "cached_top": len(self._lb_rows),
            "updated_ms": self._lb_updated_ms,
            "error": self._lb_error,
            "window": w,
            "sort_by": sort_by,
        }

    # =========================================================================
    # 2. 单地址 4 维深度透视（主网+xyz 持仓 / 盘口挂单&止损 / 30d成交画像 / 曲线）
    # =========================================================================

    async def _post_hl_info(self, payload: dict[str, Any]) -> Any:
        resp = await self._http.post(HL_INFO_URL, json=payload, timeout=12.0)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _parse_hl_positions(raw_state: dict[str, Any], dex_prefix: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in (raw_state.get("assetPositions") or []):
            pos = entry.get("position") or {}
            szi = _safe_float(pos.get("szi"))
            if abs(szi) <= 1e-12:
                continue
            raw_coin = str(pos.get("coin") or "").strip()
            coin = raw_coin if ":" in raw_coin else (f"{dex_prefix}:{raw_coin.upper()}" if dex_prefix else raw_coin.upper())
            lev_obj = pos.get("leverage") or {}
            entry_px = _safe_float(pos.get("entryPx"))
            pos_val = abs(_safe_float(pos.get("positionValue")))
            liq_raw = pos.get("liquidationPx")
            liq_px = _safe_float(liq_raw, 0.0) if liq_raw not in (None, "") else None
            if liq_px is not None and liq_px <= 0:
                liq_px = None
            upnl = _safe_float(pos.get("unrealizedPnl"))
            roe = _safe_float(pos.get("returnOnEquity")) * 100.0
            out.append(
                {
                    "coin": coin,
                    "side": "LONG" if szi > 0 else "SHORT",
                    "size": abs(szi),
                    "entry_price": entry_px,
                    "position_value_usd": round(pos_val, 2),
                    "notional_usd": round(pos_val, 2),
                    "unrealized_pnl": round(upnl, 2),
                    "roe_pct": round(roe, 2),
                    "leverage": _safe_float(lev_obj.get("value"), 1.0),
                    "margin_type": str(lev_obj.get("type") or "cross"),
                    "liquidation_price": liq_px,
                    "liq_price": liq_px,
                    "dex": dex_prefix or "main",
                }
            )
        return out

    @staticmethod
    def _parse_hl_open_orders(raw_orders: list[dict[str, Any]], dex_prefix: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        resting: list[dict[str, Any]] = []
        triggers: list[dict[str, Any]] = []
        for o in raw_orders or []:
            if not isinstance(o, dict):
                continue
            raw_coin = str(o.get("coin") or "").strip()
            coin = raw_coin if ":" in raw_coin else (f"{dex_prefix}:{raw_coin.upper()}" if dex_prefix else raw_coin.upper())
            side = "BUY" if str(o.get("side") or "").upper() in ("B", "BUY") else "SELL"
            sz = abs(_safe_float(o.get("sz")))
            px = _safe_float(o.get("limitPx"))
            trig_px = _safe_float(o.get("triggerPx"))
            is_trig = bool(o.get("isTrigger") or trig_px > 0)
            rec = {
                "oid": o.get("oid"),
                "coin": coin,
                "side": side,
                "size": round(sz, 6),
                "limit_price": px,
                "trigger_price": trig_px if trig_px > 0 else None,
                "notional_usd": round(sz * (trig_px if trig_px > 0 else px), 2),
                "reduce_only": bool(o.get("reduceOnly")),
                "is_tpsl": bool(o.get("isPositionTpsl")),
                "order_type": str(o.get("orderType") or ("Trigger" if is_trig else "Limit")),
                "trigger_cond": str(o.get("triggerCondition") or ""),
                "time_ms": int(o.get("timestamp") or 0),
            }
            if is_trig:
                triggers.append(rec)
            else:
                resting.append(rec)
        return resting, triggers

    async def get_wallet_deep_profile(self, address: str, include_fills: bool = True, force: bool = False) -> dict[str, Any]:
        addr = (address or "").strip()
        if not EVM_ADDR_RE.match(addr):
            raise ValueError("请输入合法的 Hyperliquid 0x EVM 钱包地址（42 位）")
        cache_key = f"{addr.lower()}:{1 if include_fills else 0}"
        hit = self._profile_cache.get(cache_key)
        if not force and hit and (time.time() - hit[0] < 12.0):
            return hit[1]

        async def _load() -> dict[str, Any]:
            coros: list[Awaitable[Any]] = [
                self._post_hl_info({"type": "clearinghouseState", "user": addr}),
                self._post_hl_info({"type": "clearinghouseState", "user": addr, "dex": "xyz"}),
                self._post_hl_info({"type": "frontendOpenOrders", "user": addr}),
                self._post_hl_info({"type": "frontendOpenOrders", "user": addr, "dex": "xyz"}),
            ]
            if include_fills:
                coros.append(self._post_hl_info({"type": "userFills", "user": addr}))
                coros.append(self._post_hl_info({"type": "portfolio", "user": addr}))
            results = await asyncio.gather(*coros, return_exceptions=True)

            main_st = results[0] if isinstance(results[0], dict) else {}
            xyz_st = results[1] if isinstance(results[1], dict) else {}
            main_ords = results[2] if isinstance(results[2], list) else []
            xyz_ords = results[3] if isinstance(results[3], list) else []
            raw_fills = results[4] if (include_fills and len(results) > 4 and isinstance(results[4], list)) else []
            raw_port = results[5] if (include_fills and len(results) > 5 and isinstance(results[5], list)) else []

            ms = main_st.get("marginSummary") or {}
            xyz_ms = xyz_st.get("marginSummary") or {}
            equity = _safe_float(ms.get("accountValue")) + _safe_float(xyz_ms.get("accountValue"))
            total_ntl = _safe_float(ms.get("totalNtlPos")) + _safe_float(xyz_ms.get("totalNtlPos"))
            margin_used = _safe_float(ms.get("totalMarginUsed")) + _safe_float(xyz_ms.get("totalMarginUsed"))
            withdrawable = _safe_float(main_st.get("withdrawable"))

            positions = self._parse_hl_positions(main_st) + self._parse_hl_positions(xyz_st, dex_prefix="xyz")
            positions.sort(key=lambda x: x["position_value_usd"], reverse=True)

            r1, t1 = self._parse_hl_open_orders(main_ords)
            r2, t2 = self._parse_hl_open_orders(xyz_ords, dex_prefix="xyz")
            resting_orders = sorted(r1 + r2, key=lambda x: x["notional_usd"], reverse=True)[:40]
            trigger_orders = sorted(t1 + t2, key=lambda x: x["notional_usd"], reverse=True)[:40]

            perf_windows: dict[str, dict[str, float]] = {}
            for pair in raw_port:
                if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], dict):
                    wname = str(pair[0])
                    if wname in ("day", "week", "month", "allTime"):
                        pnl_hist = pair[1].get("pnlHistory") or []
                        last_pnl = _safe_float(pnl_hist[-1][1]) if (pnl_hist and isinstance(pnl_hist[-1], list) and len(pnl_hist[-1]) >= 2) else 0.0
                        perf_windows[wname] = {
                            "pnl": round(last_pnl, 2),
                            "vlm": round(_safe_float(pair[1].get("vlm")), 0),
                        }

            fills_stats = compute_fills_profile(raw_fills) if include_fills else {}

            # 尝试匹配榜单名称或自选备注名
            label = ""
            for w in self._watch_cfg.get("watchlist") or []:
                if str(w.get("address") or "").lower() == addr.lower():
                    label = str(w.get("label") or "")
                    break
            if not label:
                for lb in self._lb_rows:
                    if lb["address"].lower() == addr.lower():
                        label = lb["display_name"]
                        break

            out = {
                "address": addr,
                "label": label or _short_addr(addr),
                "account_value": round(equity, 2),
                "total_notional_usd": round(total_ntl, 2),
                "total_margin_used": round(margin_used, 2),
                "withdrawable": round(withdrawable, 2),
                "margin_usage_pct": round((margin_used / equity * 100.0), 1) if equity > 0 else 0.0,
                "positions": positions,
                "resting_orders": resting_orders,
                "trigger_orders": trigger_orders,
                "perf_windows": perf_windows,
                "fills_profile": fills_stats,
                "updated_ms": int(time.time() * 1000),
            }
            self._profile_cache[cache_key] = (time.time(), out)
            self._watch_snapshots[addr.lower()] = out
            if len(self._profile_cache) > 80:
                oldest = sorted(self._profile_cache.items(), key=lambda kv: kv[1][0])[:20]
                for k, _ in oldest:
                    self._profile_cache.pop(k, None)
            return out

        return await self._single_flight(f"hl_prof:{cache_key}", _load)

    # =========================================================================
    # 3. 自动 Top + 自选监控池 & 实时异动推送
    # =========================================================================

    def _effective_watchlist(self) -> list[dict[str, Any]]:
        manual: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in (self._watch_cfg.get("watchlist") or []):
            addr = str(item.get("address") or "").strip()
            if not EVM_ADDR_RE.match(addr):
                continue
            low = addr.lower()
            if low in seen:
                continue
            seen.add(low)
            manual.append(
                {
                    "address": addr,
                    "label": str(item.get("label") or "").strip() or _short_addr(addr),
                    "auto": False,
                    "added_ms": int(item.get("added_ms") or 0),
                }
            )
        if self._watch_cfg.get("auto_follow_top", True):
            target_auto = max(0, min(8, int(self._watch_cfg.get("auto_top_count") or 5)))
            auto_added = 0
            for lb in self._lb_rows:
                if auto_added >= target_auto:
                    break
                if lb.get("is_likely_mm") or float(lb.get("account_value") or 0.0) < 100_000.0:
                    continue
                low = lb["address"].lower()
                if low in seen:
                    continue
                seen.add(low)
                manual.append(
                    {
                        "address": lb["address"],
                        "label": f"[TOP] {lb['display_name']}",
                        "auto": True,
                        "month_pnl": lb.get("month_pnl", 0.0),
                        "account_value": lb.get("account_value", 0.0),
                    }
                )
                auto_added += 1
        return manual[:12]

    def get_watchlist_view(self) -> dict[str, Any]:
        eff = self._effective_watchlist()
        items: list[dict[str, Any]] = []
        for entry in eff:
            snap = self._watch_snapshots.get(entry["address"].lower()) or {}
            positions = snap.get("positions") or []
            top_pos = positions[:3]
            items.append(
                {
                    "address": entry["address"],
                    "label": entry["label"],
                    "auto": bool(entry.get("auto")),
                    "account_value": snap.get("account_value", entry.get("account_value", 0.0)),
                    "total_notional_usd": snap.get("total_notional_usd", 0.0),
                    "position_count": len(positions),
                    "trigger_order_count": len(snap.get("trigger_orders") or []),
                    "positions": top_pos,
                    "updated_ms": snap.get("updated_ms", 0),
                }
            )
        return {
            "auto_follow_top": bool(self._watch_cfg.get("auto_follow_top", True)),
            "auto_top_count": int(self._watch_cfg.get("auto_top_count") or 5),
            "alert_min_usd": float(self._watch_cfg.get("alert_min_usd") or 25_000.0),
            "custom_compare_url": str(self._watch_cfg.get("custom_compare_url") or ""),
            "compare_enabled": bool(self.effective_compare_url()),
            "items": items,
            "exchange_watchlist": list(self._watch_cfg.get("exchange_watchlist") or []),
            "recent_alerts": self._recent_alerts[:30],
        }

    def add_watch_address(self, address: str, label: str = "") -> dict[str, Any]:
        addr = (address or "").strip()
        if not EVM_ADDR_RE.match(addr):
            raise ValueError("请输入合法的 42 位 0x Hyperliquid 钱包地址")
        wl = list(self._watch_cfg.get("watchlist") or [])
        low = addr.lower()
        lbl = (label or "").strip()[:28]
        for row in wl:
            if str(row.get("address") or "").lower() == low:
                if lbl:
                    row["label"] = lbl
                self._watch_cfg["watchlist"] = wl
                self._save_watch_cfg()
                return self.get_watchlist_view()
        if len(wl) >= 20:
            raise ValueError("自定义监控池最多保留 20 个地址，请先移除部分地址")
        wl.insert(0, {"address": addr, "label": lbl or _short_addr(addr), "added_ms": int(time.time() * 1000)})
        self._watch_cfg["watchlist"] = wl
        self._save_watch_cfg()
        return self.get_watchlist_view()

    def remove_watch_address(self, address: str) -> dict[str, Any]:
        low = (address or "").strip().lower()
        wl = [r for r in (self._watch_cfg.get("watchlist") or []) if str(r.get("address") or "").lower() != low]
        self._watch_cfg["watchlist"] = wl
        self._save_watch_cfg()
        return self.get_watchlist_view()

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "auto_follow_top" in patch and patch["auto_follow_top"] is not None:
            self._watch_cfg["auto_follow_top"] = bool(patch["auto_follow_top"])
        if "auto_top_count" in patch and patch["auto_top_count"] is not None:
            self._watch_cfg["auto_top_count"] = max(0, min(8, int(patch["auto_top_count"])))
        if "alert_min_usd" in patch and patch["alert_min_usd"] is not None:
            self._watch_cfg["alert_min_usd"] = max(1_000.0, float(patch["alert_min_usd"]))
        if "custom_compare_url" in patch and patch["custom_compare_url"] is not None:
            u = str(patch["custom_compare_url"]).strip().rstrip("/")
            if u and not u.startswith(("https://", "http://")):
                raise ValueError("外部对手盘数据源 URL 必须以 https:// 或 http:// 开头")
            self._watch_cfg["custom_compare_url"] = u
            self._compare_updated_ms = 0
        self._save_watch_cfg()
        return self.get_watchlist_view()

    async def _emit_smart_money_alert(self, ev: dict[str, Any]) -> None:
        now_ms = int(time.time() * 1000)
        ev_full = dict(ev, time_ms=now_ms, id=f"sm_{ev['trader_id'][:8]}_{ev['coin']}_{now_ms}")
        self._recent_alerts.insert(0, ev_full)
        if len(self._recent_alerts) > 60:
            self._recent_alerts = self._recent_alerts[:60]

        side = ev["side"]
        action = ev["action"]
        coin = ev["coin"]
        ntl = _safe_float(ev.get("notional_usd"))
        delta = abs(_safe_float(ev.get("delta_usd")))
        entry_px = _safe_float(ev.get("entry_price"))
        lev = _safe_float(ev.get("leverage"), 1.0)

        if action == "CLOSE":
            sent = "BEARISH" if side == "LONG" else "BULLISH"
            title = f"[{ev['source']}] {ev['trader']} 全平 {coin} {'多单' if side == 'LONG' else '空单'}（原仓 ${delta:,.0f}）"
        else:
            sent = "BULLISH" if side == "LONG" else "BEARISH"
            dir_cn = "做多" if side == "LONG" else "做空"
            px_txt = f" @ ${entry_px:,.4g}" if entry_px > 0 else ""
            title = f"[{ev['source']}] {ev['trader']} {ev['action_cn']} {coin} {dir_cn} ${ntl:,.0f}（{lev:.0f}x{px_txt}）"

        score = 84 if max(ntl, delta) >= 500_000 else (78 if max(ntl, delta) >= 100_000 else 72)
        if self.on_news_item is not None:
            item = NewsItem(
                id=ev_full["id"],
                source=ev["source"],
                source_group="smart_money",
                title=title,
                body=f"追踪对象：{ev['trader']} ({ev['trader_id']}) | 变动：${ev['delta_usd']:+,.0f}",
                url="",
                timestamp_ms=now_ms,
                coins=[_clean_coin_short(coin)],
                score=score,
                sentiment=sent,  # type: ignore[arg-type]
                tag="聪明钱异动",
                ai_summary=f"聪明钱链上/实盘持仓差分命中（{ev['action_cn']}），可点币种查看 K 线成本线与强平位。",
                recommended_tactic="PROTECTED_IOC",
            )
            try:
                await self.on_news_item(item, True)
            except Exception as e:
                logger.debug("注入聪明钱异动到快讯流失败: %s", e)

        if self.on_event is not None:
            try:
                await self.on_event("smart_money_alert", ev_full)
            except Exception:
                pass

    async def poll_watchlist_once(self) -> int:
        """轻量并发轮询监控池（限流保护，每次最多 8 个活跃地址），差分生成实时异动。"""
        eff = self._effective_watchlist()[:8]
        if not eff:
            return 0
        min_usd = float(self._watch_cfg.get("alert_min_usd") or 25_000.0)
        sem = asyncio.Semaphore(4)
        alerts_cnt = 0

        async def _check_one(entry: dict[str, Any]) -> int:
            addr = entry["address"]
            low = addr.lower()
            async with sem:
                try:
                    prof = await self.get_wallet_deep_profile(addr, include_fills=False, force=True)
                except Exception:
                    return 0
            curr_map = {str(p["coin"]).upper(): p for p in (prof.get("positions") or [])}
            key = f"hl:{low}"
            if key not in self._seeded_keys:
                self._prev_pos_map[key] = curr_map
                self._seeded_keys.add(key)
                return 0
            diffs = diff_position_snapshots(
                trader_label=entry["label"],
                trader_id=addr,
                source_name="HL聪明钱",
                prev_positions=self._prev_pos_map.get(key) or {},
                curr_positions=curr_map,
                min_notional_usd=min_usd,
            )
            self._prev_pos_map[key] = curr_map
            for ev in diffs:
                await self._emit_smart_money_alert(ev)
            return len(diffs)

        counts = await asyncio.gather(*[_check_one(e) for e in eff], return_exceptions=True)
        for c in counts:
            if isinstance(c, int):
                alerts_cnt += c
        return alerts_cnt

    # =========================================================================
    # 4. 跨所大V/对手盘实时聚合（熬鹰 × 欧阳）+ 原生交易所公开带单直连
    # =========================================================================

    def _instant_coin_price(self, asset: str, fallback: float = 0.0) -> float:
        c = _clean_coin_short(asset)
        for v in ("binance_perp", "hyperliquid", "okx"):
            px = _safe_float(self.market.get_instant_price(v, c))
            if px > 0:
                return px
        return fallback

    async def _fetch_compare_json(self, base_url: str, filename: str) -> Any:
        url = f"{base_url}/{filename}"
        hdrs = dict(HTTP_HEADERS)
        if url in self._compare_etags:
            hdrs["If-None-Match"] = self._compare_etags[url]
        resp = await self._http.get(url, headers=hdrs, timeout=14.0)
        if resp.status_code == 304 and filename in self._compare_raw:
            return self._compare_raw[filename]
        resp.raise_for_status()
        if resp.headers.get("etag"):
            self._compare_etags[url] = resp.headers["etag"]
        data = resp.json()
        self._compare_raw[filename] = data
        return data

    async def refresh_compare_data(self, force: bool = False) -> dict[str, Any]:
        base = self.effective_compare_url()
        if not base:
            return {"enabled": False, "reason": "未配置外部对手盘聚合源；可在下方填写兼容 JSON URL，或直接使用原生 Binance/OKX 公开带单 ID 查询。"}
        now_ms = int(time.time() * 1000)
        if not force and self._compare_raw and (now_ms - self._compare_updated_ms < 90_000):
            return self._build_compare_view(base)

        async def _load() -> dict[str, Any]:
            try:
                files = ("latest.json", "summary.json", "ouyang.json", "okx.json", "advanced.json")
                res = await asyncio.gather(*[self._fetch_compare_json(base, fn) for fn in files], return_exceptions=True)
                ok_any = any(isinstance(x, dict) for x in res)
                if ok_any:
                    self._compare_updated_ms = int(time.time() * 1000)
                    self._compare_error = ""
                    await self._diff_compare_positions()
                else:
                    self._compare_error = str(res[0])[:140]
            except Exception as e:
                self._compare_error = str(e)[:140]
            return self._build_compare_view(base)

        return await self._single_flight("compare_feed", _load)

    def _extract_aoying_positions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        lat = self._compare_raw.get("latest.json") or {}
        if lat.get("mode") == "open" and lat.get("asset") and _safe_float(lat.get("qty_est")) > 0:
            asset = _clean_coin_short(str(lat.get("asset")))
            side = "LONG" if str(lat.get("side") or "").lower().startswith("l") else "SHORT"
            qty = abs(_safe_float(lat.get("qty_est")))
            entry = _safe_float(lat.get("avg_entry_est"))
            live_px = self._instant_coin_price(asset, fallback=_safe_float(lat.get("price"), entry))
            ntl = qty * live_px if live_px > 0 else _safe_float(lat.get("notional_est"))
            upnl = ((live_px - entry) * qty if side == "LONG" else (entry - live_px) * qty) if (entry > 0 and live_px > 0) else _safe_float(lat.get("upnl_est"))
            move_pct = ((live_px - entry) / entry * 100.0 * (1 if side == "LONG" else -1)) if (entry > 0 and live_px > 0) else _safe_float(lat.get("move_pct"))
            out.append(
                {
                    "exchange": "Binance带单(推断)",
                    "asset": asset,
                    "coin": asset,
                    "side": side,
                    "qty": round(qty, 4),
                    "entry_price": round(entry, 4),
                    "mark_price": round(live_px, 4),
                    "notional_usd": round(ntl, 2),
                    "unrealized_pnl": round(upnl, 2),
                    "move_pct": round(move_pct, 2),
                    "leverage": 10.0,
                    "opened_sgt": str(lat.get("first_order_sgt") or ""),
                    "inferred": True,
                }
            )
        okx_d = self._compare_raw.get("okx.json") or {}
        for p in (okx_d.get("open_positions") or []):
            if not isinstance(p, dict):
                continue
            asset = _clean_coin_short(str(p.get("asset") or p.get("inst") or ""))
            if not asset:
                continue
            side = "LONG" if str(p.get("side") or "").lower().startswith("l") else "SHORT"
            qty = abs(_safe_float(p.get("qty")))
            entry = _safe_float(p.get("entry"))
            live_px = self._instant_coin_price(asset, fallback=_safe_float(p.get("price"), entry))
            ntl = qty * live_px if live_px > 0 else _safe_float(p.get("notional"))
            upnl = ((live_px - entry) * qty if side == "LONG" else (entry - live_px) * qty) if (entry > 0 and live_px > 0 and qty > 0) else _safe_float(p.get("upnl"))
            out.append(
                {
                    "exchange": "OKX跟单",
                    "asset": asset,
                    "coin": asset,
                    "side": side,
                    "qty": round(qty, 4),
                    "entry_price": round(entry, 4),
                    "mark_price": round(live_px, 4),
                    "notional_usd": round(ntl, 2),
                    "unrealized_pnl": round(upnl, 2),
                    "move_pct": round(((live_px - entry) / entry * 100.0 * (1 if side == "LONG" else -1)), 2) if (entry > 0 and live_px > 0) else 0.0,
                    "leverage": _safe_float(p.get("lever"), 1.0),
                    "opened_sgt": str(p.get("opened_sgt") or ""),
                    "inferred": False,
                }
            )
        return out

    def _extract_ouyang_positions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        oy = self._compare_raw.get("ouyang.json") or {}
        okx_block = oy.get("okx") or {}
        for p in (okx_block.get("open_positions") or []):
            if not isinstance(p, dict):
                continue
            asset = _clean_coin_short(str(p.get("asset") or p.get("inst") or ""))
            if not asset:
                continue
            side = "LONG" if str(p.get("side") or "").lower().startswith("l") else "SHORT"
            qty = abs(_safe_float(p.get("qty")))
            entry = _safe_float(p.get("entry"))
            live_px = self._instant_coin_price(asset, fallback=_safe_float(p.get("price"), entry))
            ntl = qty * live_px if (live_px > 0 and qty > 0) else _safe_float(p.get("notional"))
            upnl = ((live_px - entry) * qty if side == "LONG" else (entry - live_px) * qty) if (entry > 0 and live_px > 0 and qty > 0) else _safe_float(p.get("upnl"))
            margin = _safe_float(p.get("margin"))
            roe_pct = (upnl / margin * 100.0) if margin > 0 else (_safe_float(p.get("upnl_ratio")) * 100.0)
            out.append(
                {
                    "exchange": "OKX实盘",
                    "asset": asset,
                    "coin": asset,
                    "side": side,
                    "qty": round(qty, 4),
                    "entry_price": round(entry, 4),
                    "mark_price": round(live_px, 4),
                    "notional_usd": round(ntl, 2),
                    "unrealized_pnl": round(upnl, 2),
                    "move_pct": round(((live_px - entry) / entry * 100.0 * (1 if side == "LONG" else -1)), 2) if (entry > 0 and live_px > 0) else 0.0,
                    "roe_pct": round(roe_pct, 2),
                    "leverage": _safe_float(p.get("lever"), 1.0),
                    "opened_sgt": str(p.get("opened_sgt") or ""),
                    "inferred": False,
                }
            )
        return out

    async def _diff_compare_positions(self) -> None:
        a_pos = {p["asset"]: p for p in self._extract_aoying_positions()}
        o_pos = {p["asset"]: p for p in self._extract_ouyang_positions()}
        for key, label, src, cmap in (
            ("cmp:aoying", "熬鹰资本", "熬鹰实盘", a_pos),
            ("cmp:ouyang", "欧阳拽白", "欧阳实盘", o_pos),
        ):
            if key not in self._seeded_keys:
                self._prev_pos_map[key] = cmap
                self._seeded_keys.add(key)
                continue
            diffs = diff_position_snapshots(label, key, src, self._prev_pos_map.get(key) or {}, cmap, min_notional_usd=50_000.0)
            self._prev_pos_map[key] = cmap
            for ev in diffs:
                await self._emit_smart_money_alert(ev)

    def _build_compare_view(self, base_url: str) -> dict[str, Any]:
        summ = self._compare_raw.get("summary.json") or {}
        lat = self._compare_raw.get("latest.json") or {}
        oy = self._compare_raw.get("ouyang.json") or {}
        adv = self._compare_raw.get("advanced.json") or {}

        a_pos = self._extract_aoying_positions()
        o_pos = self._extract_ouyang_positions()
        lead = summ.get("lead") or {}
        a_stats = (summ.get("stats") or {}).get("overall") or {}
        a_perf = summ.get("binance_performance") or {}
        o_okx = oy.get("okx") or {}
        o_ov = o_okx.get("overview") or {}
        o_bn = oy.get("binance") or {}
        o_comb = oy.get("combined") or {}

        # 检测实时多空撞车 / 共振
        a_by_asset = {p["asset"]: p for p in a_pos}
        o_by_asset = {p["asset"]: p for p in o_pos}
        clashes: list[dict[str, Any]] = []
        for asset in sorted(set(a_by_asset.keys()) & set(o_by_asset.keys())):
            ap = a_by_asset[asset]
            op = o_by_asset[asset]
            status = "RESONANCE" if ap["side"] == op["side"] else "OPPOSITE"
            clashes.append(
                {
                    "asset": asset,
                    "status": status,
                    "status_cn": "同向共振" if status == "RESONANCE" else "多空对手盘打架",
                    "aoying_side": ap["side"],
                    "aoying_entry": ap["entry_price"],
                    "aoying_notional": ap["notional_usd"],
                    "ouyang_side": op["side"],
                    "ouyang_entry": op["entry_price"],
                    "ouyang_notional": op["notional_usd"],
                }
            )

        # 提取 #adv-cost 成本摩擦拆解 & 历史重合胜率
        costs_raw = ((adv.get("periods") or {}).get("all") or {}).get("costs") or {}
        def _pack_cost(key: str, label: str) -> dict[str, Any] | None:
            c = costs_raw.get(key)
            if not isinstance(c, dict) or not c.get("n"):
                return None
            return {
                "label": label,
                "trades": int(c.get("n") or 0),
                "gross_pnl": c.get("gross"),
                "fee": c.get("fee"),
                "funding": c.get("funding"),
                "net_pnl": c.get("net"),
                "drag_pct": round(_safe_float(c.get("drag")) * 100.0, 2) if c.get("drag") is not None else None,
                "fee_bps": c.get("fee_bps"),
            }

        cost_breakdown = [
            x
            for x in (
                _pack_cost("a_binance", "熬鹰 · 币安带单"),
                _pack_cost("a_binance_covered", "熬鹰 · 币安有成交明细子集"),
                _pack_cost("a_okx", "熬鹰 · OKX 跟单"),
                _pack_cost("o_okx", "欧阳拽白 · OKX 实盘"),
            )
            if x is not None
        ]

        ov_detail = (adv.get("overlap") or {}).get("detail") or {}
        ov_by_asset = ov_detail.get("by_asset") or {}
        overlap_highlights: list[dict[str, Any]] = []
        for sym in ("BTC", "ETH", "SOL", "NVDA", "XAU"):
            row = ov_by_asset.get(sym)
            if not isinstance(row, dict):
                continue
            same_h = _safe_float(row.get("same_h"))
            opp_h = _safe_float(row.get("opposite_h"))
            if same_h + opp_h <= 0.1:
                continue
            oc = row.get("outcomes") or {}
            overlap_highlights.append(
                {
                    "asset": sym,
                    "same_h": round(same_h, 1),
                    "opposite_h": round(opp_h, 1),
                    "same_a_win": round(_safe_float(((oc.get("same") or {}).get("a") or {}).get("win")) * 100.0, 1),
                    "same_o_win": round(_safe_float(((oc.get("same") or {}).get("o") or {}).get("win")) * 100.0, 1),
                    "opp_a_pnl": round(_safe_float(((oc.get("opposite") or {}).get("a") or {}).get("pnl")), 0),
                    "opp_o_pnl": round(_safe_float(((oc.get("opposite") or {}).get("o") or {}).get("pnl")), 0),
                }
            )

        site_url = base_url[:-5] if base_url.endswith("/data") else base_url
        custom_set = bool(str(self._watch_cfg.get("custom_compare_url") or "").strip())
        attribution = (
            "自定义外部兼容 JSON 聚合源（本终端使用实时内存行情重算浮盈）"
            if custom_set
            else (self.compare_attribution or "外部兼容 JSON 聚合源（本终端使用实时内存行情重算浮盈）")
        )
        return {
            "enabled": True,
            "attribution": attribution,
            "source_site_url": site_url,
            "updated_ms": self._compare_updated_ms,
            "generated_sgt": str(lat.get("generated_sgt") or oy.get("fetched_sgt") or ""),
            "error": self._compare_error,
            "clashes": clashes,
            "aoying": {
                "name": str(lead.get("nickname") or "熬鹰资本"),
                "x": str(lead.get("x") or "@thankUcrypto"),
                "portfolio_id": str(lead.get("portfolio_id") or ""),
                "margin_balance": round(_safe_float(lead.get("margin_balance")), 2),
                "aum": round(_safe_float(lead.get("aum")), 2),
                "sharpe": str(lead.get("sharpe") or "--"),
                "win_rate_pct": round(_safe_float(a_stats.get("win_rate")) * 100.0, 1),
                "profit_factor": round(_safe_float(a_stats.get("profit_factor")), 2),
                "median_hold_h": round(_safe_float(a_stats.get("median_hold_h")), 1),
                "pnl_90d": round(_safe_float((a_perf.get("perf_90D") or {}).get("pnl")), 2),
                "roi_90d_pct": round(_safe_float((a_perf.get("perf_90D") or {}).get("roi")), 2),
                "mdd_90d_pct": round(_safe_float((a_perf.get("perf_90D") or {}).get("mdd")), 2),
                "positions": a_pos,
            },
            "ouyang": {
                "name": str(oy.get("trader") or "欧阳拽白"),
                "nickname": str(o_okx.get("nickname") or ""),
                "x": str(oy.get("x") or "@OuYangZhuaiBai"),
                "combined_equity": round(_safe_float(o_comb.get("total")), 2),
                "okx_equity": round(_safe_float(o_ov.get("equity")), 2),
                "binance_margin": round(_safe_float(o_bn.get("margin_balance")), 2),
                "win_rate_pct": round(_safe_float(o_ov.get("win_rate")) * 100.0, 1),
                "max_retreat_pct": round(_safe_float(o_ov.get("max_retreat")) * 100.0, 1),
                "onboard_days": int(_safe_float(o_ov.get("onboard_days"))),
                "positions": o_pos,
            },
            "cost_breakdown": cost_breakdown,
            "overlap_highlights": overlap_highlights,
        }

    async def query_exchange_trader(self, venue: str, trader_id: str) -> dict[str, Any]:
        """原生免 Key 通用交易所公开带单/跟单查询器（开源仓与私用版均可用，零第三方依赖）。"""
        v = (venue or "").strip().lower()
        tid = (trader_id or "").strip()
        if not _SAFE_ID_RE.match(tid):
            raise ValueError("请输入合法的交易所带单员 ID / uniqueCode（4-64 位字母数字）")

        if v == "binance_lead":
            r_det, r_pos = await asyncio.gather(
                self._http.get(BN_LEAD_DETAIL_URL, params={"portfolioId": tid}, timeout=10.0),
                self._http.get(BN_LEAD_POS_URL, params={"portfolioId": tid}, timeout=10.0),
                return_exceptions=True,
            )
            det_data = r_det.json().get("data") if (not isinstance(r_det, Exception) and r_det.status_code == 200) else {}
            pos_rows = r_pos.json().get("data") if (not isinstance(r_pos, Exception) and r_pos.status_code == 200) else []
            if not isinstance(det_data, dict) or not det_data:
                raise ValueError(f"未查到 Binance 带单账户 {tid}（或该账户已关闭公开展示）")
            positions: list[dict[str, Any]] = []
            for p in (pos_rows or []):
                if not isinstance(p, dict):
                    continue
                amt = _safe_float(p.get("positionAmount"))
                if abs(amt) <= 1e-12:
                    continue
                coin = _clean_coin_short(str(p.get("symbol") or ""))
                entry = _safe_float(p.get("entryPrice"))
                mark = self._instant_coin_price(coin, fallback=_safe_float(p.get("markPrice"), entry))
                positions.append(
                    {
                        "coin": coin,
                        "side": "LONG" if amt > 0 else "SHORT",
                        "size": abs(amt),
                        "entry_price": entry,
                        "mark_price": mark,
                        "notional_usd": round(abs(amt) * mark, 2),
                        "leverage": _safe_float(p.get("leverage"), 1.0),
                        "unrealized_pnl": round(_safe_float(p.get("unrealizedProfit")), 2),
                    }
                )
            return {
                "venue": "binance_lead",
                "trader_id": tid,
                "nickname": str(det_data.get("nickname") or tid),
                "margin_balance": round(_safe_float(det_data.get("marginBalance")), 2),
                "aum": round(_safe_float(det_data.get("aumAmount")), 2),
                "sharpe": det_data.get("sharpRatio"),
                "copier_count": int(_safe_float(det_data.get("currentCopyCount"))),
                "positions_hidden": bool(det_data.get("positionShow") is False or (not positions)),
                "positions": positions,
                "profile_url": f"https://www.binance.com/zh-CN/copy-trading/lead-details/{tid}",
            }

        if v == "okx_lead":
            resp = await self._http.get(
                OKX_COPY_POS_URL,
                params={"uniqueCode": tid, "instType": "SWAP"},
                timeout=10.0,
            )
            data = resp.json()
            if str(data.get("code") or "") != "0":
                raise ValueError(f"OKX 带单查询返回 ({data.get('code')}): {data.get('msg') or '未开启公开带单'}")
            positions = []
            for row in (data.get("data") or []):
                coin = _clean_coin_short(str(row.get("instId") or ""))
                sz = abs(_safe_float(row.get("subPos")))
                entry = _safe_float(row.get("openAvgPx"))
                mark = self._instant_coin_price(coin, fallback=_safe_float(row.get("markPx"), entry))
                side = "LONG" if str(row.get("posSide") or "").lower() == "long" else "SHORT"
                positions.append(
                    {
                        "coin": coin,
                        "side": side,
                        "size": sz,
                        "entry_price": entry,
                        "mark_price": mark,
                        "notional_usd": round(_safe_float(row.get("notionalUsd"), sz * mark), 2),
                        "leverage": _safe_float(row.get("lever"), 1.0),
                        "unrealized_pnl": round(_safe_float(row.get("upl")), 2),
                    }
                )
            return {
                "venue": "okx_lead",
                "trader_id": tid,
                "nickname": tid,
                "positions": positions,
                "profile_url": f"https://www.okx.com/zh-hans/copy-trading/account/{tid}",
            }

        raise ValueError("仅支持 venue=binance_lead 或 okx_lead")

    # =========================================================================
    # 5. 当前币种多空情绪聚光灯 & K 线叠加聪明钱成本/止损/强平线
    # =========================================================================

    def get_coin_overlay(self, coin: str, focus_address: str = "") -> dict[str, Any]:
        """汇总当前币种在监控池与对手盘大V中的多空总名义、加权均价，并生成 K 线叠加水平线。"""
        target = _clean_coin_short(coin)
        target_raw_up = str(coin or "").strip().upper()
        long_ntl = 0.0
        short_ntl = 0.0
        long_w_sum = 0.0
        short_w_sum = 0.0
        nearest_liq: float | None = None
        holders: list[dict[str, Any]] = []
        lines: list[dict[str, Any]] = []

        # 1) 外部对手盘大V（熬鹰 / 欧阳）优先画线（最具辩识度）
        if self.effective_compare_url() and self._compare_raw:
            for name, pos_list, line_color in (
                ("熬鹰", self._extract_aoying_positions(), "#f59e0b"),
                ("欧阳", self._extract_ouyang_positions(), "#22d3ee"),
            ):
                for p in pos_list:
                    if _clean_coin_short(p["asset"]) != target:
                        continue
                    ntl = _safe_float(p.get("notional_usd"))
                    ep = _safe_float(p.get("entry_price"))
                    side = p["side"]
                    if side == "LONG":
                        long_ntl += ntl
                        long_w_sum += ep * ntl
                    else:
                        short_ntl += ntl
                        short_w_sum += ep * ntl
                    holders.append(
                        {
                            "trader": name,
                            "source": p["exchange"],
                            "side": side,
                            "entry_price": ep,
                            "notional_usd": ntl,
                            "leverage": p.get("leverage", 1.0),
                            "liq_price": None,
                        }
                    )
                    if ep > 0:
                        lines.append(
                            {
                                "price": ep,
                                "color": line_color,
                                "style": 2,
                                "title": f"{name}{'多' if side == 'LONG' else '空'}均价",
                                "category": "compare",
                            }
                        )

        # 2) HL 监控池 + 当前聚焦地址持仓 & 止损触发单
        seen_addrs: set[str] = set()
        candidates: list[tuple[str, str]] = []
        if focus_address and EVM_ADDR_RE.match(focus_address.strip()):
            candidates.append((focus_address.strip(), ""))
        for w in self._effective_watchlist():
            candidates.append((w["address"], w["label"]))

        hl_lines_added = 0
        for addr, label in candidates:
            low = addr.lower()
            if low in seen_addrs:
                continue
            seen_addrs.add(low)
            snap = self._watch_snapshots.get(low)
            if not snap:
                continue
            disp = label or str(snap.get("label") or _short_addr(addr))
            short_disp = disp.replace("[TOP] ", "")[:10]
            for p in (snap.get("positions") or []):
                p_coin_up = str(p.get("coin") or "").upper()
                if p_coin_up != target_raw_up and _clean_coin_short(p_coin_up) != target:
                    continue
                ntl = _safe_float(p.get("notional_usd") or p.get("position_value_usd"))
                ep = _safe_float(p.get("entry_price"))
                liq = p.get("liquidation_price")
                side = str(p.get("side") or "LONG").upper()
                if side == "LONG":
                    long_ntl += ntl
                    long_w_sum += ep * ntl
                else:
                    short_ntl += ntl
                    short_w_sum += ep * ntl
                if liq and float(liq) > 0:
                    if nearest_liq is None:
                        nearest_liq = float(liq)
                holders.append(
                    {
                        "trader": disp,
                        "address": addr,
                        "source": "Hyperliquid",
                        "side": side,
                        "entry_price": ep,
                        "notional_usd": round(ntl, 2),
                        "leverage": p.get("leverage", 1.0),
                        "liq_price": liq,
                    }
                )
                if hl_lines_added < 4 and ep > 0:
                    lines.append(
                        {
                            "price": ep,
                            "color": "rgba(16, 185, 129, 0.85)" if side == "LONG" else "rgba(244, 63, 94, 0.85)",
                            "style": 2,
                            "title": f"SM:{short_disp}{'多' if side == 'LONG' else '空'}",
                            "category": "hl_entry",
                        }
                    )
                    hl_lines_added += 1
                    if liq and float(liq) > 0 and hl_lines_added < 5:
                        lines.append(
                            {
                                "price": float(liq),
                                "color": "rgba(245, 158, 11, 0.65)",
                                "style": 3,
                                "title": f"SM强平:{short_disp}",
                                "category": "hl_liq",
                            }
                        )
            # 若聚焦了特定地址，额外叠加其盘口止损触发线
            if focus_address and low == focus_address.strip().lower():
                for trig in (snap.get("trigger_orders") or [])[:3]:
                    t_coin = str(trig.get("coin") or "").upper()
                    t_px = _safe_float(trig.get("trigger_price"))
                    if (t_coin == target_raw_up or _clean_coin_short(t_coin) == target) and t_px > 0:
                        lines.append(
                            {
                                "price": t_px,
                                "color": "rgba(168, 85, 247, 0.85)",
                                "style": 1,
                                "title": f"SM触发:{short_disp}",
                                "category": "hl_trigger",
                            }
                        )

        tot = long_ntl + short_ntl
        long_pct = round(long_ntl / tot * 100.0, 1) if tot > 0 else 50.0
        holders.sort(key=lambda x: float(x.get("notional_usd") or 0.0), reverse=True)
        return {
            "coin": target_raw_up or target,
            "long_notional_usd": round(long_ntl, 2),
            "short_notional_usd": round(short_ntl, 2),
            "long_pct": long_pct,
            "short_pct": round(100.0 - long_pct, 1) if tot > 0 else 50.0,
            "long_avg_entry": round(long_w_sum / long_ntl, 4) if long_ntl > 0 else None,
            "short_avg_entry": round(short_w_sum / short_ntl, 4) if short_ntl > 0 else None,
            "nearest_liq_price": nearest_liq,
            "holders_count": len(holders),
            "holders": holders[:12],
            "lines": lines[:8],
        }

    # =========================================================================
    # 6. 后台非阻塞循环生命周期
    # =========================================================================

    async def _initial_seed(self) -> None:
        await asyncio.gather(
            self.refresh_leaderboard(force=False),
            self.refresh_compare_data(force=False),
            return_exceptions=True,
        )
        await self.poll_watchlist_once()

    async def _poll_loop(self) -> None:
        tick = 0
        while self._running:
            await asyncio.sleep(25.0)
            if not self._running:
                break
            tick += 1
            try:
                await self.poll_watchlist_once()
            except Exception as e:
                logger.debug("HL 监控池轮询异常: %s", e)
            # 每 5 轮 (~125s) 刷新一次对手盘聚合源（ETag 304 几乎零开销）
            if tick % 5 == 0 and self.effective_compare_url():
                try:
                    await self.refresh_compare_data(force=True)
                except Exception as e:
                    logger.debug("对手盘聚合刷新异常: %s", e)
            # 每 36 轮 (~15min) 刷新一次 HL Leaderboard
            if tick % 36 == 0:
                try:
                    await self.refresh_leaderboard(force=True)
                except Exception as e:
                    logger.debug("HL 榜单刷新异常: %s", e)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._initial_seed(), name="sm_initial_seed"),
            asyncio.create_task(self._poll_loop(), name="sm_poll_loop"),
        ]

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._http.aclose()
