"""FlashTape V3 核心数据与截面先验底座（纯 Python 标准库 sqlite3 WAL，零 pandas/numpy 依赖）：
1. AlphaSQLiteStore：
   - 持久化所有快讯事件、校准概率、视觉读图结果与 Polymarket 命题语义极性缓存（重启零丢失）；
   - 自动追踪每条高价值事件发生后 +1m / +5m / +15m / +60m 的真实顺向收益率与 MFE/MAE；
   - 聚合生成《信源与事件标签真实胜率实证榜》，并输出历史先验胜率摘要反哺 AI 打分。
2. EventClusterTracker：
   - 20 分钟滚动窗口跨语种/跨媒体事件聚类，精准区分「T+0 首发信源」与「二手复读跟进」。
3. SympathySectorGraph：
   - 加密叙事板块图谱 + 实时内存价格环滚动皮尔逊相关性计算，龙头冲高抢跑时自动筛选「同板块未动龙二补涨标的」。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import queue
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ALPHA_DB_PATH = ROOT_DIR / "data" / "terminal_alpha.db"

# 八大核心加密叙事板块图谱（用于龙头爆发后 15s~3m 滞后龙二补涨扫描）
SECTOR_CLUSTERS: dict[str, list[str]] = {
    "ETH & DeFi 蓝筹": ["ETH", "AAVE", "UNI", "LDO", "ENA", "PENDLE", "LINK", "MKR", "CRV", "ARB", "OP"],
    "SOL 生态高弹性": ["SOL", "JUP", "WIF", "RAY", "BONK", "PYTH", "JTO", "PUMP"],
    "AI & 算力 Agent": ["TAO", "RENDER", "WLD", "FET", "NEAR", "VIRTUAL", "ARKM", "IO"],
    "Hyperliquid 生态": ["HYPE", "PURR"],
    "主流宏观 Beta": ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH"],
    "新一代高性能 L1": ["SUI", "APT", "SEI", "AVAX", "INJ", "TIA", "TON", "Monad"],
    "RWA & 机构合规": ["ONDO", "LINK", "AAVE", "XRP", "ENA", "MKR"],
    "Meme 情绪龙头": ["DOGE", "PEPE", "WIF", "SHIB", "TRUMP", "BONK", "PUMP"],
}

# 核心事件主题词归一化映射（支持跨中英文把同一事件聚类到同一个 Event Cluster）
TOPIC_CANONICAL_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("LISTING", re.compile(r"(?:will\s+list|listing|listed\s+on|roadmap|launchpool|上币|上线\s*[A-Za-z0-9$/\s-]{0,18}(?:现货|永续|合约)|即将上线)", re.IGNORECASE)),
    ("DELIST", re.compile(r"(?:delist|delisting|下架|停止交易)", re.IGNORECASE)),
    ("HACK_SECURITY", re.compile(r"(?:hack|hacked|exploit|drained|stolen|vulnerability|黑客|被盗|攻击|漏洞)", re.IGNORECASE)),
    ("ETF_SEC", re.compile(r"(?:\betf\b|\bsec\b|staking\s+amendment|获批|批准|监管)", re.IGNORECASE)),
    ("MACRO_FED", re.compile(r"(?:\bfed\b|\bfomc\b|rate\s+cut|rate\s+hike|\bcpi\b|nonfarm|降息|加息|通胀|美联储|关税|tariff)", re.IGNORECASE)),
    ("BUYBACK_BURN", re.compile(r"(?:buyback|\bburn\b|回购|销毁)", re.IGNORECASE)),
    ("UNLOCK", re.compile(r"(?:unlock|解锁)", re.IGNORECASE)),
    ("PARTNERSHIP_UPGRADE", re.compile(r"(?:partnership|integrate|mainnet|upgrade|合作|主网|升级)", re.IGNORECASE)),
    ("WHALE_FLOW", re.compile(r"(?:inflow|outflow|accumulate|treasury|strategic\s+reserve|增持|净流入|净流出|战略储备)", re.IGNORECASE)),
]


def _extract_canonical_topic(text: str) -> str:
    for code, pat in TOPIC_CANONICAL_RULES:
        if pat.search(text):
            return code
    cleaned = re.sub(r"https?://\S+", "", text.lower())
    words = re.findall(r"[a-z]{4,}|[\u4e00-\u9fff]{2,4}", cleaned)
    sig = "_".join(sorted(set(words[:5])))
    return f"GEN_{hashlib.sha1(sig.encode('utf-8')).hexdigest()[:8]}" if sig else "GEN_MISC"


def _pearson_corr(xs: list[float], ys: list[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 6:
        return 0.0
    x = xs[-n:]
    y = ys[-n:]
    mx = sum(x) / n
    my = sum(y) / n
    num = sum((a - mx) * (b - my) for a, b in zip(x, y))
    den_x = sum((a - mx) ** 2 for a in x)
    den_y = sum((b - my) ** 2 for b in y)
    den = math.sqrt(den_x * den_y)
    if den <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, num / den))


class EventClusterTracker:
    """跨语种/跨信源滚动事件聚类器（区分 T+0 一手首发 vs T+N 二手媒体复读）。"""

    def __init__(self, window_ms: int = 20 * 60 * 1000) -> None:
        self.window_ms = window_ms
        self._clusters: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def assign_cluster(
        self,
        *,
        item_id: str,
        title: str,
        body: str,
        source: str,
        coins: list[str],
        timestamp_ms: int,
    ) -> dict[str, Any]:
        """返回 {'cluster_id', 'is_first_mover', 'confirm_count', 'first_item_id', 'first_source', 'lag_sec'}。"""
        topic = _extract_canonical_topic(f"{title} {body[:160]}")
        primary_coin = coins[0].upper() if coins else "MACRO"
        # 通用杂项如果既无明确主题词又无相同币种，则按标题指纹单独成簇，避免误合并无关新闻
        if topic.startswith("GEN_") and primary_coin == "MACRO":
            key = f"{primary_coin}:{topic}:{hashlib.sha1(title[:60].lower().encode('utf-8')).hexdigest()[:8]}"
        else:
            key = f"{primary_coin}:{topic}"

        now_ms = int(timestamp_ms or time.time() * 1000)
        with self._lock:
            # 清理过期事件簇
            if len(self._clusters) > 300:
                cutoff = now_ms - self.window_ms * 2
                self._clusters = {k: v for k, v in self._clusters.items() if v["last_ms"] >= cutoff}

            existing = self._clusters.get(key)
            if existing is not None:
                delta_ms = now_ms - existing["first_ms"]
                # 历史旧闻（时钟倒挂/延迟回填）绝不覆盖当前实时活跃簇
                if delta_ms < 0:
                    if -delta_ms <= self.window_ms:
                        existing["count"] += 1
                        existing["sources"].add(source.lower())
                        return {
                            "cluster_id": existing["cluster_id"],
                            "is_first_mover": False,
                            "confirm_count": existing["count"],
                            "unique_sources": len(existing["sources"]),
                            "first_item_id": existing["first_item_id"],
                            "first_source": existing["first_source"],
                            "lag_sec": 0,
                        }
                    arch_cid = f"arch_{hashlib.sha1(f'{key}:{now_ms}'.encode('utf-8')).hexdigest()[:10]}"
                    return {
                        "cluster_id": arch_cid,
                        "is_first_mover": False,
                        "confirm_count": 1,
                        "unique_sources": 1,
                        "first_item_id": item_id,
                        "first_source": source,
                        "lag_sec": max(0, int((-delta_ms) / 1000)),
                    }

            if existing is None or (now_ms - existing["first_ms"]) > self.window_ms:
                cid = f"cl_{hashlib.sha1(f'{key}:{now_ms}'.encode('utf-8')).hexdigest()[:10]}"
                entry = {
                    "cluster_id": cid,
                    "first_item_id": item_id,
                    "first_source": source,
                    "first_ms": now_ms,
                    "last_ms": now_ms,
                    "sources": {source.lower()},
                    "count": 1,
                }
                self._clusters[key] = entry
                return {
                    "cluster_id": cid,
                    "is_first_mover": True,
                    "confirm_count": 1,
                    "first_item_id": item_id,
                    "first_source": source,
                    "lag_sec": 0,
                }

            existing["count"] += 1
            existing["last_ms"] = max(existing["last_ms"], now_ms)
            existing["sources"].add(source.lower())
            lag_sec = max(0, int((now_ms - existing["first_ms"]) / 1000))
            return {
                "cluster_id": existing["cluster_id"],
                "is_first_mover": False,
                "confirm_count": existing["count"],
                "unique_sources": len(existing["sources"]),
                "first_item_id": existing["first_item_id"],
                "first_source": existing["first_source"],
                "lag_sec": lag_sec,
            }


class SympathySectorGraph:
    """同板块未动龙二补涨推荐器（结合叙事图谱 + 实时价格环滚动收益率相关性）。"""

    @staticmethod
    def get_peer_candidates(leader_coin: str) -> list[tuple[str, str]]:
        c = (leader_coin or "").strip().upper()
        peers: list[tuple[str, str]] = []
        seen: set[str] = {c}
        for sector_name, members in SECTOR_CLUSTERS.items():
            up_members = [m.upper() for m in members]
            if c in up_members:
                for m in up_members:
                    if m not in seen:
                        seen.add(m)
                        peers.append((m, sector_name))
        return peers

    @classmethod
    def find_sympathy_laggards(
        cls,
        *,
        leader_coin: str,
        sentiment: str,
        leader_chg_5m_pct: float | None,
        price_ring_getter: Callable[[str], dict[str, Any] | None] | None,
        max_picks: int = 2,
    ) -> list[dict[str, Any]]:
        """当龙头发生强催化或已抢跑时，筛选同板块高相关但 5m 尚未大幅计价的补涨/补跌龙二。"""
        if sentiment not in ("BULLISH", "BEARISH") or price_ring_getter is None:
            return []
        leader = (leader_coin or "").strip().upper()
        if not leader:
            return []

        leader_snap = price_ring_getter(leader)
        leader_5m = float(leader_chg_5m_pct) if leader_chg_5m_pct is not None else float((leader_snap or {}).get("change_5m_pct") or 0.0)
        leader_rets = (leader_snap or {}).get("step_returns") or []

        candidates = cls.get_peer_candidates(leader)
        if not candidates:
            return []

        scored: list[dict[str, Any]] = []
        for peer_coin, sector_name in candidates:
            psnap = price_ring_getter(peer_coin)
            if not psnap or float(psnap.get("price") or 0.0) <= 0:
                continue
            peer_5m = float(psnap.get("change_5m_pct") or 0.0)
            peer_1m = float(psnap.get("change_1m_pct") or 0.0)
            peer_rets = psnap.get("step_returns") or []

            # 计算实时收益率序列相关性（采样点不足时给予同叙事板块先验相关性 0.72）
            corr = _pearson_corr(leader_rets, peer_rets) if (len(leader_rets) >= 6 and len(peer_rets) >= 6) else 0.72
            if corr < 0.25:
                continue

            # 必须确实比龙头“滞后未动”：
            # 利多时：peer_5m < 1.1% 且落后龙头至少 0.6%（或龙头刚启动、龙二几乎 0 波动）
            if sentiment == "BULLISH":
                if peer_5m >= 1.25:
                    continue
                lag_gap = leader_5m - peer_5m
                if leader_5m >= 1.2 and lag_gap < 0.7:
                    continue
            else:
                if peer_5m <= -1.25:
                    continue
                lag_gap = peer_5m - leader_5m
                if leader_5m <= -1.2 and lag_gap < 0.7:
                    continue

            rank_score = corr * 100.0 + max(0.0, lag_gap) * 12.0 - abs(peer_1m) * 8.0
            scored.append(
                {
                    "coin": peer_coin,
                    "sector": sector_name,
                    "leader": leader,
                    "direction": "BUY" if sentiment == "BULLISH" else "SELL",
                    "price": round(float(psnap["price"]), 6),
                    "leader_5m_pct": round(leader_5m, 2),
                    "laggard_5m_pct": round(peer_5m, 2),
                    "lag_gap_pct": round(lag_gap, 2),
                    "corr": round(corr, 2),
                    "_rank": rank_score,
                }
            )

        scored.sort(key=lambda x: x["_rank"], reverse=True)
        out: list[dict[str, Any]] = []
        for row in scored[:max_picks]:
            row.pop("_rank", None)
            out.append(row)
        return out


class AlphaSQLiteStore:
    """轻量级 SQLite WAL 持久化与事件事后收益率（+1m/+5m/+15m/+60m & MFE/MAE）自进化引擎。

    内置单写者后台批量提交线程（35ms / 64条合并单事务 COMMIT），彻底消除主事件循环同步磁盘阻塞。
    """

    _UPSERT_NEWS_SQL = """
        INSERT INTO news_events (
            id, cluster_id, is_first_mover, confirm_count, source, source_group,
            title, body, url, image_url, timestamp_ms, coins_json, score, sentiment,
            tag, ai_summary, ai_enhanced, calibrated_prob, calibrated_conf,
            vision_extracted, kind, priced_in_pct, priced_in_badge,
            recommended_tactic, sympathy_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            cluster_id=excluded.cluster_id,
            is_first_mover=excluded.is_first_mover,
            confirm_count=excluded.confirm_count,
            coins_json=excluded.coins_json,
            score=excluded.score,
            sentiment=excluded.sentiment,
            tag=excluded.tag,
            ai_summary=excluded.ai_summary,
            ai_enhanced=excluded.ai_enhanced,
            calibrated_prob=excluded.calibrated_prob,
            calibrated_conf=excluded.calibrated_conf,
            vision_extracted=excluded.vision_extracted,
            priced_in_pct=excluded.priced_in_pct,
            priced_in_badge=excluded.priced_in_badge,
            recommended_tactic=excluded.recommended_tactic,
            sympathy_json=excluded.sympathy_json
    """

    def __init__(self, db_path: Path = DEFAULT_ALPHA_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._init_schema()
        self._write_q: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=4096)
        self._writer_stop = threading.Event()
        self._writer_thread = threading.Thread(target=self._writer_loop, name="alpha_sqlite_writer", daemon=True)
        self._writer_thread.start()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA temp_store=MEMORY;")
            cur.execute("PRAGMA busy_timeout=15000;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS news_events (
                    id TEXT PRIMARY KEY,
                    cluster_id TEXT DEFAULT '',
                    is_first_mover INTEGER DEFAULT 1,
                    confirm_count INTEGER DEFAULT 1,
                    source TEXT NOT NULL,
                    source_group TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT DEFAULT '',
                    url TEXT DEFAULT '',
                    image_url TEXT DEFAULT '',
                    timestamp_ms INTEGER NOT NULL,
                    coins_json TEXT DEFAULT '[]',
                    score INTEGER DEFAULT 50,
                    sentiment TEXT DEFAULT 'NEUTRAL',
                    tag TEXT DEFAULT '市场快讯',
                    ai_summary TEXT DEFAULT '',
                    ai_enhanced INTEGER DEFAULT 0,
                    calibrated_prob REAL,
                    calibrated_conf REAL,
                    vision_extracted INTEGER DEFAULT 0,
                    kind TEXT,
                    priced_in_pct REAL,
                    priced_in_badge TEXT DEFAULT '',
                    recommended_tactic TEXT DEFAULT '',
                    sympathy_json TEXT DEFAULT '[]'
                );
                CREATE INDEX IF NOT EXISTS idx_news_ts ON news_events(timestamp_ms DESC);

                CREATE TABLE IF NOT EXISTS event_outcomes (
                    event_id TEXT PRIMARY KEY,
                    coin TEXT NOT NULL,
                    sentiment TEXT NOT NULL,
                    source TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    score INTEGER DEFAULT 50,
                    event_ts_ms INTEGER NOT NULL,
                    t0_price REAL NOT NULL,
                    max_price_seen REAL NOT NULL,
                    min_price_seen REAL NOT NULL,
                    ret_1m_pct REAL,
                    ret_5m_pct REAL,
                    ret_15m_pct REAL,
                    ret_60m_pct REAL,
                    mfe_60m_pct REAL DEFAULT 0.0,
                    mae_60m_pct REAL DEFAULT 0.0,
                    done INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_outcomes_done ON event_outcomes(done, event_ts_ms DESC);

                CREATE TABLE IF NOT EXISTS poly_semantics (
                    market_id TEXT PRIMARY KEY,
                    question TEXT NOT NULL,
                    coins_json TEXT NOT NULL,
                    polarity INTEGER NOT NULL,
                    calibrated_conf REAL DEFAULT 0.0,
                    updated_ms INTEGER NOT NULL
                );
                """
            )
            self._conn.commit()

    @staticmethod
    def _news_params(item_dict: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(item_dict["id"]),
            str(item_dict.get("cluster_id") or ""),
            1 if item_dict.get("is_first_mover", True) else 0,
            int(item_dict.get("confirm_count") or 1),
            str(item_dict.get("source") or ""),
            str(item_dict.get("source_group") or "en_flash"),
            str(item_dict.get("title") or ""),
            str(item_dict.get("body") or ""),
            str(item_dict.get("url") or ""),
            str(item_dict.get("image_url") or ""),
            int(item_dict.get("timestamp_ms") or int(time.time() * 1000)),
            json.dumps(item_dict.get("coins") or [], ensure_ascii=False),
            int(item_dict.get("score") or 50),
            str(item_dict.get("sentiment") or "NEUTRAL"),
            str(item_dict.get("tag") or "市场快讯"),
            str(item_dict.get("ai_summary") or ""),
            1 if item_dict.get("ai_enhanced") else 0,
            item_dict.get("calibrated_prob"),
            item_dict.get("calibrated_conf"),
            1 if item_dict.get("vision_extracted") else 0,
            item_dict.get("kind"),
            item_dict.get("priced_in_pct"),
            str(item_dict.get("priced_in_badge") or ""),
            str(item_dict.get("recommended_tactic") or ""),
            json.dumps(item_dict.get("sympathy_laggards") or [], ensure_ascii=False),
        )

    def _apply_batch(self, ops: list[tuple[str, Any]]) -> None:
        if not ops or self._closed:
            return
        with self._lock:
            if self._closed:
                return
            news_batch: list[tuple[Any, ...]] = []
            for kind, payload in ops:
                if kind == "upsert_news":
                    news_batch.append(payload if isinstance(payload, tuple) else self._news_params(payload))
                elif kind == "reg_outcome":
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO event_outcomes (
                            event_id, coin, sentiment, source, tag, score, event_ts_ms,
                            t0_price, max_price_seen, min_price_seen
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        payload,
                    )
                elif kind == "del_outcome":
                    self._conn.execute("DELETE FROM event_outcomes WHERE event_id = ?", (payload,))
                elif kind == "save_poly":
                    self._conn.execute(
                        """
                        INSERT INTO poly_semantics (market_id, question, coins_json, polarity, calibrated_conf, updated_ms)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(market_id) DO UPDATE SET
                            question=excluded.question,
                            coins_json=excluded.coins_json,
                            polarity=excluded.polarity,
                            calibrated_conf=excluded.calibrated_conf,
                            updated_ms=excluded.updated_ms
                        """,
                        payload,
                    )
                elif kind == "step_outcomes":
                    prices_map, ts_now = payload
                    self._step_outcomes_locked(prices_map, ts_now)
            if news_batch:
                self._conn.executemany(self._UPSERT_NEWS_SQL, news_batch)
            self._conn.commit()

    def _writer_loop(self) -> None:
        while not self._writer_stop.is_set() or not self._write_q.empty():
            batch: list[tuple[str, Any]] = []
            flush_events: list[threading.Event] = []
            try:
                item = self._write_q.get(timeout=0.05)
                if item[0] == "__flush__":
                    flush_events.append(item[1])
                else:
                    batch.append(item)
            except queue.Empty:
                continue

            deadline = time.monotonic() + 0.035
            while len(batch) < 64:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    nxt = self._write_q.get(timeout=min(0.01, rem))
                    if nxt[0] == "__flush__":
                        flush_events.append(nxt[1])
                        break
                    batch.append(nxt)
                except queue.Empty:
                    break
            try:
                if batch:
                    self._apply_batch(batch)
            except Exception as e:
                logger.debug("AlphaSQLiteStore batch write error: %s", e)
            finally:
                for ev in flush_events:
                    ev.set()

    def flush_writes(self, timeout: float = 2.0) -> None:
        if self._closed or not self._writer_thread.is_alive():
            return
        ev = threading.Event()
        try:
            self._write_q.put(("__flush__", ev), timeout=timeout)
            ev.wait(timeout=timeout)
        except queue.Full:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self.flush_writes(timeout=2.0)
        self._writer_stop.set()
        if self._writer_thread.is_alive():
            self._writer_thread.join(timeout=2.0)
        with self._lock:
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass

    def _enqueue_write(self, kind: str, payload: Any) -> None:
        if self._closed:
            return
        try:
            self._write_q.put_nowait((kind, payload))
        except queue.Full:
            self._apply_batch([(kind, payload)])

    def upsert_news_item_async(self, item_dict: dict[str, Any]) -> None:
        # 仅做极轻量浅快照入队，将 JSON 序列化与 SQLite 写盘全部卸载至后台单写者线程
        snap = dict(item_dict)
        if "coins" in snap and isinstance(snap["coins"], list):
            snap["coins"] = list(snap["coins"])
        if "sympathy_laggards" in snap and isinstance(snap["sympathy_laggards"], list):
            snap["sympathy_laggards"] = list(snap["sympathy_laggards"])
        self._enqueue_write("upsert_news", snap)

    def upsert_news_item(self, item_dict: dict[str, Any]) -> None:
        self._apply_batch([("upsert_news", self._news_params(item_dict))])

    def remove_outcome_tracking_async(self, event_id: str) -> None:
        if event_id:
            self._enqueue_write("del_outcome", str(event_id))

    def remove_outcome_tracking(self, event_id: str) -> None:
        if event_id:
            self._apply_batch([("del_outcome", str(event_id))])

    def register_outcome_tracking_async(
        self,
        *,
        event_id: str,
        coin: str,
        sentiment: str,
        source: str,
        tag: str,
        score: int,
        event_ts_ms: int,
        t0_price: float,
    ) -> None:
        if sentiment not in ("BULLISH", "BEARISH") or t0_price <= 0:
            return
        if abs(int(time.time() * 1000) - int(event_ts_ms)) > 15 * 60 * 1000:
            return
        self._enqueue_write(
            "reg_outcome",
            (
                event_id, coin.upper(), sentiment, source, tag or "市场快讯",
                int(score), int(event_ts_ms), float(t0_price), float(t0_price), float(t0_price),
            ),
        )

    def step_outcome_tracker_async(self, prices_map: dict[str, float], now_ms: int | None = None) -> None:
        if not prices_map:
            return
        ts_now = int(now_ms if now_ms is not None else time.time() * 1000)
        self._enqueue_write("step_outcomes", (dict(prices_map), ts_now))

    def save_poly_semantics_async(self, market_id: str, question: str, coins: list[str], polarity: int, conf: float = 0.0) -> None:
        self._enqueue_write(
            "save_poly",
            (market_id, question, json.dumps(coins), int(polarity), float(conf), int(time.time() * 1000)),
        )

    def load_recent_news(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM news_events ORDER BY timestamp_ms DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        emoji_clean_re = re.compile(
            "["
            "\U0001F300-\U0001FAFF"
            "\U00002600-\U000026FF"
            "\U00002700-\U000027BF"
            "\U0001F1E6-\U0001F1FF"
            "\U0000FE0F"
            "]+"
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            raw_title = d["title"] or ""
            raw_body = d["body"] or ""
            if d["source"] == "Polymarket":
                raw_title = emoji_clean_re.sub("", raw_title).strip()
                raw_body = emoji_clean_re.sub("", raw_body).strip()
            clean_badge = emoji_clean_re.sub("", d["priced_in_badge"] or "").strip()
            clean_tag = emoji_clean_re.sub("", d["tag"] or "市场快讯").strip() or "市场快讯"
            clean_summary = emoji_clean_re.sub("", d["ai_summary"] or "").strip()
            out.append(
                {
                    "id": d["id"],
                    "cluster_id": d["cluster_id"] or "",
                    "is_first_mover": bool(d["is_first_mover"]),
                    "confirm_count": int(d["confirm_count"] or 1),
                    "source": d["source"],
                    "source_group": d["source_group"],
                    "title": raw_title,
                    "body": raw_body,
                    "url": d["url"] or "",
                    "image_url": d["image_url"] or "",
                    "timestamp_ms": int(d["timestamp_ms"]),
                    "coins": json.loads(d["coins_json"] or "[]"),
                    "score": int(d["score"] or 50),
                    "sentiment": d["sentiment"] or "NEUTRAL",
                    "tag": clean_tag,
                    "ai_summary": clean_summary,
                    "ai_enhanced": bool(d["ai_enhanced"]),
                    "calibrated_prob": d["calibrated_prob"],
                    "calibrated_conf": d["calibrated_conf"],
                    "vision_extracted": bool(d["vision_extracted"]),
                    "kind": d["kind"],
                    "priced_in_pct": d["priced_in_pct"],
                    "priced_in_badge": clean_badge,
                    "recommended_tactic": d["recommended_tactic"] or "",
                    "sympathy_laggards": json.loads(d["sympathy_json"] or "[]"),
                }
            )
        return out

    def get_news_row(self, news_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT tag, source, score, sentiment FROM news_events WHERE id = ?", (news_id,)).fetchone()
        return dict(row) if row else None

    def register_outcome_tracking(
        self,
        *,
        event_id: str,
        coin: str,
        sentiment: str,
        source: str,
        tag: str,
        score: int,
        event_ts_ms: int,
        t0_price: float,
    ) -> None:
        if sentiment not in ("BULLISH", "BEARISH") or t0_price <= 0:
            return
        # 仅追踪近 15 分钟内实时到达的事件，避免把数小时前的历史种子旧闻误用当前价格当 t0
        if abs(int(time.time() * 1000) - int(event_ts_ms)) > 15 * 60 * 1000:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO event_outcomes (
                    event_id, coin, sentiment, source, tag, score, event_ts_ms,
                    t0_price, max_price_seen, min_price_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    coin.upper(),
                    sentiment,
                    source,
                    tag or "市场快讯",
                    int(score),
                    int(event_ts_ms),
                    float(t0_price),
                    float(t0_price),
                    float(t0_price),
                ),
            )
            self._conn.commit()

    def _step_outcomes_locked(self, prices_map: dict[str, float], ts_now: int) -> int:
        updated = 0
        rows = self._conn.execute(
            "SELECT * FROM event_outcomes WHERE done = 0 ORDER BY event_ts_ms ASC LIMIT 200"
        ).fetchall()
        updates: list[tuple[Any, ...]] = []
        done_ids: list[tuple[str]] = []
        for r in rows:
            coin = str(r["coin"]).upper()
            px = float(prices_map.get(coin) or 0.0)
            t0 = float(r["t0_price"] or 0.0)
            elapsed_sec = (ts_now - int(r["event_ts_ms"])) / 1000.0
            if elapsed_sec > 7200 and px <= 0:
                done_ids.append((r["event_id"],))
                continue
            if px <= 0 or t0 <= 0 or elapsed_sec < 0:
                continue

            dir_mult = 1.0 if r["sentiment"] == "BULLISH" else -1.0
            max_px = max(float(r["max_price_seen"]), px)
            min_px = min(float(r["min_price_seen"]), px)
            signed_ret = round(((px - t0) / t0) * 100.0 * dir_mult, 3)

            if dir_mult > 0:
                mfe = round(((max_px - t0) / t0) * 100.0, 3)
                mae = round(((min_px - t0) / t0) * 100.0, 3)
            else:
                mfe = round(((t0 - min_px) / t0) * 100.0, 3)
                mae = round(((t0 - max_px) / t0) * 100.0, 3)

            ret_1m = r["ret_1m_pct"] if r["ret_1m_pct"] is not None else (signed_ret if elapsed_sec >= 60 else None)
            ret_5m = r["ret_5m_pct"] if r["ret_5m_pct"] is not None else (signed_ret if elapsed_sec >= 300 else None)
            ret_15m = r["ret_15m_pct"] if r["ret_15m_pct"] is not None else (signed_ret if elapsed_sec >= 900 else None)
            ret_60m = r["ret_60m_pct"] if r["ret_60m_pct"] is not None else (signed_ret if elapsed_sec >= 3600 else None)
            done = 1 if elapsed_sec >= 3600 else 0
            updates.append((max_px, min_px, ret_1m, ret_5m, ret_15m, ret_60m, mfe, mae, done, r["event_id"]))
            updated += 1
        if done_ids:
            self._conn.executemany("UPDATE event_outcomes SET done = 1 WHERE event_id = ?", done_ids)
        if updates:
            self._conn.executemany(
                """
                UPDATE event_outcomes
                SET max_price_seen = ?, min_price_seen = ?,
                    ret_1m_pct = ?, ret_5m_pct = ?, ret_15m_pct = ?, ret_60m_pct = ?,
                    mfe_60m_pct = ?, mae_60m_pct = ?, done = ?
                WHERE event_id = ?
                """,
                updates,
            )
        return updated

    def step_outcome_tracker(self, prices_map: dict[str, float], now_ms: int | None = None) -> int:
        """用当前全市场价格字典推进未完成的事件收益追踪（+1m/+5m/+15m/+60m 及顺向 MFE/逆向 MAE）。"""
        if not prices_map:
            return 0
        ts_now = int(now_ms if now_ms is not None else time.time() * 1000)
        with self._lock:
            updated = self._step_outcomes_locked(prices_map, ts_now)
            if updated:
                self._conn.commit()
        return updated

    def get_empirical_leaderboard(self) -> dict[str, Any]:
        """汇总事件事后真实顺向胜率、平均 5m/15m/60m 顺向期望收益与 MFE/MAE。"""
        with self._lock:
            total_tracked = self._conn.execute("SELECT COUNT(*) FROM event_outcomes").fetchone()[0]
            rows = self._conn.execute(
                """
                SELECT source, tag, ret_5m_pct, ret_15m_pct, ret_60m_pct, mfe_60m_pct, mae_60m_pct
                FROM event_outcomes
                WHERE ret_5m_pct IS NOT NULL OR ret_15m_pct IS NOT NULL
                ORDER BY event_ts_ms DESC LIMIT 1000
                """
            ).fetchall()

        def _agg(group_key: str) -> list[dict[str, Any]]:
            buckets: dict[str, dict[str, Any]] = {}
            for r in rows:
                k = str(r[group_key] or "其他")
                b = buckets.setdefault(k, {"name": k, "samples": 0, "wins_15m": 0, "cnt_15m": 0, "sum_5m": 0.0, "cnt_5m": 0, "sum_15m": 0.0, "sum_mfe": 0.0, "sum_mae": 0.0})
                b["samples"] += 1
                b["sum_mfe"] += float(r["mfe_60m_pct"] or 0.0)
                b["sum_mae"] += float(r["mae_60m_pct"] or 0.0)
                if r["ret_5m_pct"] is not None:
                    b["cnt_5m"] += 1
                    b["sum_5m"] += float(r["ret_5m_pct"])
                ref_ret = r["ret_15m_pct"] if r["ret_15m_pct"] is not None else r["ret_5m_pct"]
                if ref_ret is not None:
                    b["cnt_15m"] += 1
                    val = float(ref_ret)
                    b["sum_15m"] += val
                    if val > 0.05:
                        b["wins_15m"] += 1

            result = []
            for b in buckets.values():
                c15 = max(1, b["cnt_15m"])
                c5 = max(1, b["cnt_5m"])
                n = max(1, b["samples"])
                avg15 = round(b["sum_15m"] / c15, 2)
                win_rate = round(b["wins_15m"] / c15 * 100.0, 1)
                verdict = "顺势正期望" if (win_rate >= 55 and avg15 > 0.15) else ("易冲高回落(宜SFP反杀)" if win_rate < 42 else "中性观察")
                result.append(
                    {
                        "name": b["name"],
                        "samples": b["samples"],
                        "win_rate_pct": win_rate,
                        "avg_5m_pct": round(b["sum_5m"] / c5, 2) if b["cnt_5m"] else 0.0,
                        "avg_15m_pct": avg15,
                        "avg_mfe_pct": round(b["sum_mfe"] / n, 2),
                        "avg_mae_pct": round(b["sum_mae"] / n, 2),
                        "verdict": verdict,
                    }
                )
            result.sort(key=lambda x: (x["samples"] >= 3, x["avg_15m_pct"]), reverse=True)
            return result

        return {
            "total_tracked": int(total_tracked),
            "evaluated_samples": len(rows),
            "by_tag": _agg("tag")[:15],
            "by_source": _agg("source")[:15],
        }

    def get_prior_hint(self, source: str, tag: str) -> str:
        """提取该信源/标签的历史真实胜率作为 AI 二阶打分的贝叶斯实证先验提示。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ret_15m_pct, ret_5m_pct, mfe_60m_pct
                FROM event_outcomes
                WHERE (tag = ? OR source = ?) AND (ret_15m_pct IS NOT NULL OR ret_5m_pct IS NOT NULL)
                ORDER BY event_ts_ms DESC LIMIT 30
                """,
                (tag, source),
            ).fetchall()
        if len(rows) < 3:
            return ""
        vals = [float(r["ret_15m_pct"] if r["ret_15m_pct"] is not None else r["ret_5m_pct"]) for r in rows]
        wins = sum(1 for v in vals if v > 0.05)
        avg_ret = sum(vals) / len(vals)
        return f"实证先验(近{len(vals)}次同类事件): 顺向胜率 {wins/len(vals)*100:.0f}%, 平均15m顺向波动 {avg_ret:+.2f}%"

    def get_cached_poly_semantics(self, market_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM poly_semantics WHERE market_id = ?", (market_id,)).fetchone()
        if not row:
            return None
        return {
            "market_id": row["market_id"],
            "coins": json.loads(row["coins_json"] or '["BTC"]'),
            "polarity": int(row["polarity"]),
            "calibrated_conf": float(row["calibrated_conf"] or 0.0),
        }

    def save_poly_semantics(self, market_id: str, question: str, coins: list[str], polarity: int, conf: float = 0.0) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO poly_semantics (market_id, question, coins_json, polarity, calibrated_conf, updated_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_id) DO UPDATE SET
                    question=excluded.question,
                    coins_json=excluded.coins_json,
                    polarity=excluded.polarity,
                    calibrated_conf=excluded.calibrated_conf,
                    updated_ms=excluded.updated_ms
                """,
                (market_id, question, json.dumps(coins), int(polarity), float(conf), int(time.time() * 1000)),
            )
            self._conn.commit()
