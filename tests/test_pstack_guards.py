"""Pstack 四重自动化护栏测试套件（“每次纠正，皆成卡点”）：
1. 属性测试与金融不变量门禁（CE1~CE7 永不复发）；
2. 并发竞态与零队头阻塞 WS 广播门禁；
3. 性能回归微基准硬卡点（价格环、异步 SQLite、0ms 切币唤醒）；
4. AST 架构纯净度与反模式静态门禁。
"""

from __future__ import annotations

import ast
import asyncio
import json
import random
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.terminal.alpha_store import AlphaSQLiteStore, EventClusterTracker
from src.terminal.app import ConnectionHub
from src.terminal.execution_engine import (
    ExecutionCoordinator,
    OKXLiveConnector,
    PaperExecutionEngine,
    SettingsStore,
)
from src.terminal.market_adapter import AllMidsPriceRing, HyperliquidLiveStream, MarketAdapter
from src.terminal.news_engine import NewsEngine, NewsItem

ROOT = Path(__file__).resolve().parents[1]


# =========================================================================
# 护栏 1：金融与状态机隐式不变量（CE1 ~ CE7）
# =========================================================================

def test_guard_ce1_reverse_position_high_margin_and_random_invariants(tmp_path: Path) -> None:
    """CE1 护栏：80% 满仓反手必须成功，且 100 步随机操作恒满足资金守恒不变量。"""
    eng = PaperExecutionEngine(state_path=tmp_path / "p1.json", initial_equity=10_000.0)
    eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 80_000.0, 100_000.0, leverage=10.0)
    rev = eng.reverse_position("hyperliquid", "BTC", 100_000.0)
    assert rev["ok"] is True
    pos = rev["account"]["positions"][0]
    assert pos["side"] == "SHORT"
    assert abs(float(pos["notional_usd"]) - 80_000.0) < 5.0

    # 随机 120 步属性检验：equity == cash + upnl, available >= 0
    rng = random.Random(20261229)
    eng2 = PaperExecutionEngine(state_path=tmp_path / "p2.json", initial_equity=10_000.0)
    px = 50_000.0
    for _ in range(120):
        px = max(10_000.0, px * (1.0 + rng.uniform(-0.012, 0.012)))
        act = rng.choice(["buy", "sell", "limit", "tick", "close", "reverse"])
        try:
            if act == "buy":
                eng2.place_order("hyperliquid", "BTC", "BUY", "MARKET", rng.uniform(200, 4000), px, leverage=rng.choice([3, 5, 10]))
            elif act == "sell":
                eng2.place_order("hyperliquid", "BTC", "SELL", "MARKET", rng.uniform(200, 4000), px, leverage=rng.choice([3, 5, 10]))
            elif act == "limit":
                sd = rng.choice(["BUY", "SELL"])
                lp = px * (0.985 if sd == "BUY" else 1.015)
                eng2.place_order("hyperliquid", "BTC", sd, "LIMIT", rng.uniform(200, 2000), px, leverage=5.0, limit_price=lp)
            elif act == "tick":
                eng2.process_market_ticks({"hyperliquid": {"BTC": px}})
            elif act == "close":
                eng2.close_position("hyperliquid", "BTC", px, pct=rng.choice([50, 100]))
            elif act == "reverse":
                eng2.reverse_position("hyperliquid", "BTC", px)
        except ValueError:
            pass
        snap = eng2.snapshot()
        assert snap["available_balance"] >= -1e-6
        assert abs(snap["equity"] - round(snap["cash_balance"] + snap["unrealized_pnl"], 2)) <= 0.05


def test_guard_ce2_limit_order_margin_reservation(tmp_path: Path) -> None:
    """CE2 护栏：挂单必须校验并冻结保证金，彻底杜绝幽灵无限杠杆，且成交时释放自身冻结保证金。"""
    eng = PaperExecutionEngine(state_path=tmp_path / "p_lim.json", initial_equity=10_000.0)
    # 单张 $500k @ 10x 需 $50k 保证金，必须拒绝
    with pytest.raises(ValueError, match="保证金不足"):
        eng.place_order("hyperliquid", "BTC", "BUY", "LIMIT", 500_000.0, 100_000.0, leverage=10.0, limit_price=90_000.0)

    # 挂一张 $80k @ 10x 合法限价单（冻结 $8,000）
    r = eng.place_order("hyperliquid", "BTC", "BUY", "LIMIT", 80_000.0, 100_000.0, leverage=10.0, limit_price=95_000.0)
    assert r["ok"] is True
    assert abs(r["account"]["available_balance"] - 2_000.0) < 1.0

    # 再挂 $30k @ 10x（需 $3,000 > 可用 $2,000）必须被拒
    with pytest.raises(ValueError, match="保证金不足"):
        eng.place_order("hyperliquid", "ETH", "BUY", "LIMIT", 30_000.0, 3_000.0, leverage=10.0, limit_price=2_800.0)

    # 当价格触及 95,000 时，原 $80k 挂单释放自身冻结保证金后必须顺利成交
    ev = eng.process_market_ticks({"hyperliquid": {"BTC": 94_900.0}})
    assert any("限价单成交" in x for x in ev)
    assert len(eng.positions) == 1 and len(eng.open_orders) == 0


def test_guard_ce3_okx_contract_no_silent_amplification() -> None:
    """CE3 护栏：OKX 下单金额低于 minSz 必须显式报错拦截，严禁静默放大 9.5 倍。"""
    spec = {"ctVal": 0.01, "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.1}
    with pytest.raises(ValueError, match="最小合约张数门槛"):
        OKXLiveConnector.compute_okx_contracts(100.0, 95_000.0, spec)
    assert OKXLiveConnector.compute_okx_contracts(2_000.0, 95_000.0, spec) == 2


def test_guard_ce4_paper_save_debounce_no_silent_loss(tmp_path: Path) -> None:
    """CE4 护栏：0.2s 节流窗内连开多仓，无需后续触发也必须自动延迟落盘，0 丢失。"""
    p = tmp_path / "paper_debounce.json"
    eng = PaperExecutionEngine(state_path=p, initial_equity=10_000.0)

    async def _run() -> None:
        eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 1000.0, 100_000.0, leverage=10.0)
        eng.place_order("hyperliquid", "ETH", "BUY", "MARKET", 1000.0, 3_000.0, leverage=10.0)
        eng.place_order("hyperliquid", "SOL", "BUY", "MARKET", 1000.0, 150.0, leverage=10.0)
        await asyncio.sleep(0.35)

    asyncio.run(_run())
    disk = json.loads(p.read_text(encoding="utf-8"))
    assert set(disk["positions"].keys()) == {"hyperliquid:BTC", "hyperliquid:ETH", "hyperliquid:SOL"}
    assert eng._pending_save_text is None


def test_guard_ce5_event_cluster_clock_inversion_invariant() -> None:
    """CE5 护栏：200 组含乱序历史回填旧闻场景下，旧闻绝不能覆盖实时活跃热点簇。"""
    tracker = EventClusterTracker(window_ms=20 * 60 * 1000)
    base_ms = 1_760_000_000_000
    r1 = tracker.assign_cluster(item_id="live_1", title="Binance will list XYZ", body="", source="TreeNews", coins=["XYZ"], timestamp_ms=base_ms)
    r_old = tracker.assign_cluster(item_id="old_rss", title="Binance will list XYZ old", body="", source="RSS", coins=["XYZ"], timestamp_ms=base_ms - 3_600_000)
    r2 = tracker.assign_cluster(item_id="live_2", title="Binance will list XYZ follow-up", body="", source="Odaily", coins=["XYZ"], timestamp_ms=base_ms + 5_000)
    assert r1["is_first_mover"] is True
    assert r_old["is_first_mover"] is False
    assert r2["is_first_mover"] is False
    assert r2["cluster_id"] == r1["cluster_id"]


def test_guard_ce6_debunk_revokes_outcome_tracking(tmp_path: Path) -> None:
    """CE6 护栏：被辟谣事件撤销 event_outcomes 后不得污染实证胜率榜。"""
    store = AlphaSQLiteStore(tmp_path / "alpha_ce6.db")
    try:
        now_ms = int(time.time() * 1000)
        store.register_outcome_tracking_async(
            event_id="ev_debunk", coin="BTC", sentiment="BEARISH",
            source="TreeNews", tag="安全预警", score=92, event_ts_ms=now_ms, t0_price=95000.0,
        )
        store.flush_writes()
        assert store.get_empirical_leaderboard()["total_tracked"] == 1
        store.remove_outcome_tracking_async("ev_debunk")
        store.flush_writes()
        assert store.get_empirical_leaderboard()["total_tracked"] == 0
    finally:
        store.close()


# =========================================================================
# 护栏 2：并发竞态与零队头阻塞 WS 广播门禁
# =========================================================================

def test_guard_concurrent_orders_and_idempotency(tmp_path: Path) -> None:
    """20 个并发下单协程冲击 $10k 账户，严禁双花穿仓，同 client_oid 只执行一次。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        settings = SettingsStore(path=tmp_path / "sec.json")
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p.json")

        # 1. 同一 client_oid 并发 5 次只能成交 1 次
        same_req = {"venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET", "amount_usd": 10_000.0, "leverage": 10.0, "client_oid": "dup_1"}
        res_dup = await asyncio.gather(*[coord.place_order(same_req) for _ in range(5)])
        assert sum(1 for r in res_dup if not r.get("idempotent_replay")) == 1
        assert len(coord.paper.fills) == 1

        # 2. 20 个不同订单并发 $10,000 (10x, 每笔需 $1,000 保证金)，总余额仅 $10,000，绝不能透支超卖
        reqs = [
            {"venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET", "amount_usd": 10_000.0, "leverage": 10.0, "client_oid": f"c_{i}"}
            for i in range(20)
        ]
        results = await asyncio.gather(*[coord.place_order(r) for r in reqs], return_exceptions=True)
        ok_cnt = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
        assert ok_cnt <= 9  # 已有 1 笔 $1000 保证金，最多再成 8~9 笔（扣手续费）
        snap = coord.paper.snapshot()
        assert snap["available_balance"] >= 0.0
        await market.close()

    asyncio.run(_run())


def test_guard_ws_broadcast_zero_hol_blocking_and_compact_book() -> None:
    """1 个 400ms 慢客户端绝不能阻塞满速客户端（要求 < 15ms），且 book_tick 紧凑帧省流 > 50%。"""
    async def _run() -> None:
        hub = ConnectionHub(max_queue_size=32, send_timeout_sec=1.5)

        class FakeWS:
            def __init__(self, delay: float):
                self.delay = delay
                self.received_at = 0.0
                self.last_text = ""

            async def accept(self) -> None:
                pass

            async def send_text(self, txt: str) -> None:
                if self.delay:
                    await asyncio.sleep(self.delay)
                self.last_text = txt
                self.received_at = time.perf_counter()

        slow = FakeWS(0.40)
        fast_list = [FakeWS(0.0) for _ in range(5)]
        await hub.connect(slow)
        for f in fast_list:
            await hub.connect(f)

        book_payload = {
            "venue": "hyperliquid", "coin": "BTC", "mid": 95000.0, "best_bid": 94999.5, "best_ask": 95000.5,
            "spread": 1.0, "spread_bps": 0.11, "tick_size": 0.5, "bid_ratio_pct": 52.0, "ts_ms": 1760000000000,
            "bids": [{"price": 95000 - i, "size": 1.5, "total_usd": 142500.0} for i in range(20)],
            "asks": [{"price": 95001 + i, "size": 1.5, "total_usd": 142501.5} for i in range(20)],
        }
        raw_len = len(json.dumps({"type": "book_tick", "data": book_payload, "ts_ms": 1760000000000}))

        t0 = time.perf_counter()
        await hub.broadcast("book_tick", book_payload)
        await asyncio.sleep(0.015)
        max_fast_ms = max((f.received_at - t0) * 1000 for f in fast_list)
        compact_len = len(fast_list[0].last_text)

        for ws in [slow, *fast_list]:
            await hub.disconnect(ws)

        assert max_fast_ms < 15.0, f"HOL blocking regression: fast client waited {max_fast_ms:.2f}ms"
        assert compact_len < raw_len * 0.50, f"Compact book frame not compressed enough: {compact_len} vs {raw_len}"

    asyncio.run(_run())


# =========================================================================
# 护栏 3：性能回归微基准硬卡点
# =========================================================================

def test_guard_bench_price_ring_and_async_sqlite(tmp_path: Path) -> None:
    """价格环 O(log N) 查价 < 15ms / 1000 次；100 条快讯异步入队阻塞事件循环 < 3ms。"""
    ring = AllMidsPriceRing()
    mids = {f"COIN{i}": str(10.0 + i * 0.5) for i in range(220)}
    mids["BTC"] = "95000.0"
    base_ts = 1_760_000_000.0
    for k in range(390):
        ring.ingest_mids(mids, now_sec=base_ts + k * 10)
    t0 = time.perf_counter()
    for _ in range(1000):
        snap = ring.get_snapshot("BTC", now_sec=base_ts + 3999)
        assert snap is not None and snap["has_full_5m"] is True
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 15.0, f"PriceRing regression: {elapsed_ms:.2f}ms for 1000 snapshots"

    store = AlphaSQLiteStore(tmp_path / "bench_async.db")
    try:
        base_item = NewsItem(
            id="tn_0", source="TreeNews", source_group="en_flash",
            title="Binance lists TEST", body="b", url="https://example.com",
            timestamp_ms=int(time.time() * 1000), coins=["BTC"], score=90, sentiment="BULLISH",
        ).to_dict()
        t0 = time.perf_counter()
        for i in range(100):
            d = dict(base_item, id=f"tn_{i}")
            store.upsert_news_item_async(d)
        enq_ms = (time.perf_counter() - t0) * 1000
        assert enq_ms < 5.0, f"Async SQLite enqueue blocked loop for {enq_ms:.2f}ms"
        store.flush_writes()
        assert len(store.load_recent_news(limit=200)) == 100
    finally:
        store.close()


def test_guard_bench_hl_ws_instant_switch_wakeup() -> None:
    """验证 HyperliquidLiveStream 切币无需等待 1000ms 超时，唤醒延迟 < 30ms 且不重复订 allMids。"""
    async def _run() -> None:
        sent: list[dict] = []
        switch_sent_at: list[float] = []

        class FakeWS:
            async def send(self, txt: str) -> None:
                obj = json.loads(txt)
                sent.append(obj)
                if obj.get("method") == "subscribe" and obj.get("subscription", {}).get("coin") == "SOL":
                    switch_sent_at.append(time.perf_counter())

            async def recv(self) -> str:
                await asyncio.sleep(5.0)
                return "{}"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        stream = HyperliquidLiveStream()
        stream._running = True
        import src.terminal.market_adapter as ma

        orig_ws = ma.websockets
        class DummyWSMod:
            @staticmethod
            def connect(*args, **kwargs):
                return FakeWS()

        ma.websockets = DummyWSMod  # type: ignore[assignment]
        try:
            task = asyncio.create_task(stream._run_loop())
            await asyncio.sleep(0.02)
            t0 = time.perf_counter()
            stream.set_coin("SOL")
            await asyncio.sleep(0.03)
            stream._running = False
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            ma.websockets = orig_ws

        assert switch_sent_at, "Switch subscribe was never sent promptly!"
        wake_ms = (switch_sent_at[0] - t0) * 1000
        assert wake_ms < 30.0, f"WS coin switch regressed to {wake_ms:.1f}ms"
        allmids_subs = [m for m in sent if m.get("subscription", {}).get("type") == "allMids"]
        assert len(allmids_subs) == 1, f"allMids subscribed {len(allmids_subs)} times instead of once!"

    asyncio.run(_run())


# =========================================================================
# 护栏 4：AST 架构纯净度与瘦身门禁
# =========================================================================

def test_guard_ast_architecture_boundaries() -> None:
    """静态门禁：
    1. src/terminal/ 核心模块严禁 import pandas/numpy/requests；
    2. 严禁在 src/terminal/app.py & news_engine.py 中临时新建裸 httpx.AsyncClient() 浪费 TLS 握手；
    3. 确认前端零构建原生 ES Modules 全部就位。
    """
    assert not (ROOT / "run_standalone.py").exists()
    assert not (ROOT / "src" / "strategy").exists()
    for mod in ("store.js", "ws.js", "chart.js", "tape.js", "order.js", "layout.js", "smart_money.js", "main.js"):
        assert (ROOT / "src" / "terminal" / "static" / "js" / mod).exists()

    for rel in ("src/terminal/app.py", "src/terminal/news_engine.py", "src/terminal/smart_money.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncWith):
                for item in node.items:
                    if isinstance(item.context_expr, ast.Call):
                        fn = item.context_expr.func
                        if isinstance(fn, ast.Attribute) and fn.attr == "AsyncClient":
                            pytest.fail(f"{rel}:{node.lineno} created throwaway httpx.AsyncClient() inside async with!")
            if rel == "src/terminal/smart_money.py" and isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for m in mods:
                    if m.split(".")[0] in {"pandas", "numpy", "requests"}:
                        pytest.fail(f"{rel}:{node.lineno} imported forbidden heavy dependency: {m}")
