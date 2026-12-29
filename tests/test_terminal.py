"""本地 FlashTape V2 `/trade` 终端核心模块、风控护栏与鉴权 API 单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from src.terminal.app import create_app
from src.terminal.execution_engine import PaperExecutionEngine, calculate_risk_position
from src.terminal.market_adapter import compute_market_structure, normalize_candles
from src.terminal.news_engine import NewsEngine, NewsItem, extract_coins, score_news_item
from src.terminal.polymarket_radar import (
    compute_history_deltas,
    evaluate_lead_lag,
    is_relevant_market,
    map_poly_to_perp,
)


def test_extract_coins_and_stopwords() -> None:
    text = "SEC and ETF CEO FOR NOW announce $SOL and Bitcoin (BTC) listing on Hyperliquid, ETHUSDT surging!"
    coins = extract_coins(text, suggestions=[{"coin": "HYPE"}])
    assert "HYPE" in coins
    assert "SOL" in coins
    assert "BTC" in coins
    assert "ETH" in coins
    for bad in ("SEC", "ETF", "CEO", "FOR", "NOW"):
        assert bad not in coins


def test_score_news_item_events_and_debunk() -> None:
    # 安全黑客攻击 -> 高分 BEARISH
    sc_hack, sent_hack, tag_hack, sum_hack = score_news_item(
        title="Protocol X hacked and drained for $50M in exploit",
        source="Twitter",
        importance=4,
        kind="hack",
        coins=["SOL"],
    )
    assert sc_hack >= 82
    assert sent_hack == "BEARISH"
    assert "安全" in tag_hack
    assert "SOL" in sum_hack

    # 辟谣 / 否认反转识别 -> 不得误判为高分 BEARISH
    sc_debunk, sent_debunk, tag_debunk, sum_debunk = score_news_item(
        title="Protocol X denies rumor, confirms it was NOT hacked and funds are safe",
        source="Twitter",
        importance=4,
        kind="hack",
        coins=["SOL"],
    )
    assert sent_debunk != "BEARISH"
    assert tag_debunk == "辟谣/澄清"
    assert "辟谣" in sum_debunk
    assert sc_debunk < sc_hack

    # 头部所上币 -> 高分 BULLISH
    sc_list, sent_list, tag_list, _ = score_news_item(
        title="Binance will list HYPEUSDT perpetual futures",
        source="Binance",
        importance=4,
        kind="listing",
        coins=["HYPE"],
    )
    assert sc_list >= 82
    assert sent_list == "BULLISH"
    assert tag_list == "上币"

    # 普通资讯 -> 中性且分值低于重大事件
    sc_neu, sent_neu, _, _ = score_news_item(
        title="Developer shares weekly roadmap recap on forum",
        source="Odaily",
        coins=["BTC"],
    )
    assert sent_neu == "NEUTRAL"
    assert sc_neu < sc_hack
    assert sc_neu < sc_list


def test_normalize_candles_and_market_structure() -> None:
    raw = [
        {"time": 1700000900, "open": 100, "high": 105, "low": 99, "close": 103, "volume": 10},
        {"time": 1700000000, "open": 95, "high": 98, "low": 94, "close": 97, "volume": 8},
        {"time": 1700000900, "open": 100, "high": 106, "low": 99, "close": 104, "volume": 12},
        {"time": 1700001800000, "open": 104, "high": 108, "low": 102, "close": 107, "volume": 15},
    ]
    candles, ema50, ema200 = normalize_candles(raw)
    assert [c["time"] for c in candles] == [1700000000, 1700000900, 1700001800]
    assert candles[1]["close"] == 104.0
    assert len(ema50) == 3 and len(ema200) == 3

    # 验证纯 Python 筹码结构数学不变量：VAH >= POC >= VAL, 0 <= RSI <= 100, ATR > 0
    seq = [
        {"time": 1700000000 + i * 900, "open": 100 + i * 0.5, "high": 102 + i * 0.5, "low": 99 + i * 0.5, "close": 101 + i * 0.5, "volume": 100 + (i % 5) * 30}
        for i in range(40)
    ]
    st = compute_market_structure(seq)
    assert st["atr14"] > 0
    assert st["atr_pct"] > 0
    assert 0.0 <= st["rsi14"] <= 100.0
    assert st["vp_vah"] >= st["vp_poc"] >= st["vp_val"]


def test_calculate_risk_position_math() -> None:
    res = calculate_risk_position(equity=10_000, risk_pct=1.0, entry_price=50_000, stop_loss_price=49_000, max_leverage=10.0)
    assert res["direction"] == "LONG"
    assert res["risk_usd"] == 100.0
    assert res["notional_usd"] == 5000.0
    assert res["qty"] == 0.1
    assert res["effective_leverage"] == 0.5
    assert not res["capped_by_max_leverage"]

    capped = calculate_risk_position(equity=10_000, risk_pct=1.0, entry_price=50_000, stop_loss_price=49_990, max_leverage=3.0)
    assert capped["capped_by_max_leverage"]
    assert capped["notional_usd"] == 30_000.0


def test_paper_breakeven_trailing_kill_switch_and_review(tmp_path: Path) -> None:
    eng = PaperExecutionEngine(state_path=tmp_path / "paper.json", initial_equity=10_000.0)

    # 1. 开多 $2000 @ 50,000，SL=49,000 (1R = 1,000)，开启自动保本追踪
    eng.place_order(
        "hyperliquid", "BTC", "BUY", "MARKET", 2000.0, 50_000.0,
        leverage=10.0, sl_price=49_000.0, tp_price=55_000.0, news_id="n_list_1", auto_breakeven=True,
    )
    # 涨至 51,100 (>= 1R = 51,000) -> 自动推止损至保本位
    ev1 = eng.process_market_ticks({"hyperliquid": {"BTC": 51_100.0}})
    assert any("保本位" in e for e in ev1)
    pos = eng.positions["hyperliquid:BTC"]
    assert pos["breakeven_locked"] is True
    assert pos["sl_price"] > 50_000.0

    # 涨至 52,000 (>= 1.8R = 51,800) -> 启动 0.85R 追踪止盈 (52,000 - 850 = 51,150)
    ev2 = eng.process_market_ticks({"hyperliquid": {"BTC": 52_000.0}})
    assert any("追踪止盈" in e for e in ev2)
    assert eng.positions["hyperliquid:BTC"]["sl_price"] >= 51_100.0

    # 回落至 51,000 -> 触发追踪止盈平仓，且继承 news_id="n_list_1"
    ev3 = eng.process_market_ticks({"hyperliquid": {"BTC": 51_000.0}})
    assert any("保本/追踪止损" in e for e in ev3)
    assert "hyperliquid:BTC" not in eng.positions

    # 验证打板复盘统计
    class _FakeNews:
        tag = "上币"

    rev = eng.get_performance_review(news_lookup=lambda _id: _FakeNews())
    assert rev["total_trades"] == 1
    assert rev["wins"] == 1
    assert rev["news_driven"]["trades"] == 1
    assert rev["by_tag"][0]["tag"] == "上币"

    # 2. 验证单日亏损熔断锁：开大仓并止损亏损 > 3% ($300)
    eng.place_order("hyperliquid", "ETH", "BUY", "MARKET", 8000.0, 2000.0, leverage=10.0, sl_price=1900.0)
    eng.close_position("hyperliquid", "ETH", market_price=1900.0, pct=100.0)  # 亏损约 $400 (> 3%)
    ks = eng.kill_switch_status(daily_max_loss_pct=3.0)
    assert ks["active"] is True

    # 熔断状态下拒绝新开仓
    try:
        eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 500.0, 50_000.0, leverage=10.0, daily_max_loss_pct=3.0)
        raise AssertionError("熔断状态下应拒绝新开仓")
    except ValueError as e:
        assert "熔断" in str(e)

    # 手动解锁今日后允许开仓
    eng.unlock_today_kill_switch()
    r_ok = eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 500.0, 50_000.0, leverage=10.0, daily_max_loss_pct=3.0)
    assert r_ok["ok"] is True


def test_paper_engine_reverse_and_twap(tmp_path: Path) -> None:
    eng = PaperExecutionEngine(state_path=tmp_path / "paper2.json", initial_equity=10_000.0)
    eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 1000.0, 50_000.0, leverage=10.0)
    eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 1000.0, 52_000.0, leverage=10.0)
    r_rev = eng.reverse_position("hyperliquid", "BTC", 52_000.0)
    assert r_rev["account"]["positions"][0]["side"] == "SHORT"

    tw = eng.start_twap("hyperliquid", "ETH", "BUY", 1000.0, duration_sec=40, slices=4, leverage=5.0, market_price=2000.0)
    assert tw["ok"] and tw["task"]["slices_done"] == 1
    ev2 = eng.process_market_ticks({"hyperliquid": {"ETH": 2000.0}}, now_ms=int(tw["task"]["next_run_ms"]) + 500)
    assert any("TWAP 切片 2/4" in e for e in ev2)
    assert eng.cancel_twap(tw["task"]["id"])["task"]["status"] == "CANCELLED"


def test_fastapi_auth_and_endpoints(tmp_path: Path) -> None:
    app = create_app(
        start_background_tasks=False,
        settings_path=tmp_path / "secrets.json",
        paper_state_path=tmp_path / "paper.json",
    )
    app.state.settings.update({"auth_password": "secret-test-pw"})
    app.state.market.get_markets_overview = AsyncMock(
        return_value=[{"venue": "hyperliquid", "coin": "BTC", "price": 47000.0, "change_24h_pct": 1.2, "funding_rate": 0.0001, "volume_24h_usd": 1e9, "open_interest_usd": 5e8}]
    )
    app.state.market.get_market_detail = AsyncMock(
        return_value={"venue": "hyperliquid", "coin": "BTC", "price": 47000.0, "change_24h_pct": 1.2, "funding_rate": 0.0001, "volume_24h_usd": 1e9, "open_interest_usd": 5e8}
    )
    app.state.market.get_candles = AsyncMock(
        return_value={
            "venue": "hyperliquid", "coin": "BTC", "interval": "15m",
            "candles": [{"time": 1700000000, "open": 46900, "high": 47100, "low": 46800, "close": 47000, "volume": 12}],
            "ema50": [], "ema200": [], "structure": {"atr14": 150, "atr_pct": 0.32, "rsi14": 54.0, "vp_vah": 47100, "vp_poc": 47000, "vp_val": 46850, "position_label": "POC筹码中枢"},
        }
    )
    app.state.market.get_orderbook = AsyncMock(
        return_value={"venue": "hyperliquid", "coin": "BTC", "bids": [{"price": 46999, "size": 1, "total_usd": 46999}], "asks": [{"price": 47001, "size": 1, "total_usd": 47001}], "mid": 47000, "spread": 2, "spread_bps": 0.43}
    )

    with TestClient(app) as client:
        # 1. 未登录应拦截 /api/bootstrap 为 401
        r_st = client.get("/api/auth/status")
        assert r_st.status_code == 200
        assert r_st.json() == {"auth_required": True, "authenticated": False}
        assert client.get("/api/bootstrap").status_code == 401

        # 2. 错密码 -> 401
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401

        # 3. 正确密码登录 -> 获取 Cookie 后畅通无阻
        r_login = client.post("/api/auth/login", json={"password": "secret-test-pw"})
        assert r_login.status_code == 200
        r_boot = client.get("/api/bootstrap?venue=hyperliquid&coin=BTC&interval=15m")
        assert r_boot.status_code == 200
        assert r_boot.json()["candles"]["structure"]["vp_poc"] == 47000

        r_ord = client.post(
            "/api/order",
            json={"venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET", "amount_usd": 500, "leverage": 10},
        )
        assert r_ord.status_code == 200
        assert len(r_ord.json()["account"]["positions"]) == 1

        r_rev = client.post("/api/position/reverse", json={"venue": "hyperliquid", "coin": "BTC"})
        assert r_rev.status_code == 200
        assert r_rev.json()["account"]["positions"][0]["side"] == "SHORT"

        r_rev_api = client.get("/api/review")
        assert r_rev_api.status_code == 200
        assert r_rev_api.json()["total_trades"] >= 1

        r_poly = client.get("/api/polymarket/radar")
        assert r_poly.status_code == 200
        assert "items" in r_poly.json()

        r_page = client.get("/trade")
        assert r_page.status_code == 200
        assert "FlashTape" in r_page.text


def test_polymarket_radar_filters_mapping_and_deltas() -> None:
    import asyncio

    # 1. 过滤体育与娱乐推文盘
    sports_ev = {"title": "Lakers vs. Celtics", "sport": "nba"}
    sports_mkt = {"active": True, "closed": False, "volume24hr": 500000, "clobTokenIds": '["1","2"]', "outcomePrices": '["0.55","0.45"]'}
    assert is_relevant_market(sports_ev, sports_mkt) is False

    tweet_ev = {"title": "Elon Musk # tweets December 21 - December 23, 2026?"}
    tweet_mkt = {"question": "Will Elon Musk post <40 tweets?", "active": True, "closed": False, "volume24hr": 200000, "clobTokenIds": '["1","2"]', "outcomePrices": '["0.3","0.7"]'}
    assert is_relevant_market(tweet_ev, tweet_mkt) is False

    good_ev = {"title": "Fed rate decision"}
    good_mkt = {"question": "Will the Fed cut rates by 25 bps?", "active": True, "closed": False, "volume24hr": 80000, "clobTokenIds": '["111","222"]', "outcomePrices": '["0.62","0.38"]'}
    assert is_relevant_market(good_ev, good_mkt) is True

    # 2. 正反极性映射
    coins_bull, pol_bull = map_poly_to_perp("Will the Fed rate cut happen in January?")
    assert "BTC" in coins_bull and pol_bull == 1
    coins_bear, pol_bear = map_poly_to_perp("Will Bitcoin dip to $35,000 by December 31?")
    assert coins_bear[0] == "BTC" and pol_bear == -1

    # 3. 分钟级跳变计算
    now = 1_798_000_000
    bars = [
        {"timestamp": now - 3600, "price": 0.40},
        {"timestamp": now - 900, "price": 0.45},
        {"timestamp": now - 300, "price": 0.49},
        {"timestamp": now - 60, "price": 0.51},
    ]
    d = compute_history_deltas(bars, current_yes_prob=0.52, now_sec=now)
    assert abs(d["delta_5m_pp"] - 3.0) < 0.01
    assert abs(d["delta_15m_pp"] - 7.0) < 0.01
    assert abs(d["delta_1h_pp"] - 12.0) < 0.01

    # 4. 先验未传导黄金窗口判定
    sent, status, is_golden, score = evaluate_lead_lag(
        delta_15m_pp=7.0, delta_1h_pp=12.0, polarity=1, perp_chg_pct=0.2, alert_pp=4.0
    )
    assert sent == "BULLISH"
    assert is_golden is True
    assert "黄金窗口" in status
    assert score >= 85

    # 5. 注入 NewsEngine 成为 poly 组快讯
    eng = NewsEngine()
    item = NewsItem(
        id="pm_test_1", source="Polymarket", source_group="poly",
        title="[赔率异动 YES=52%] Will the Fed cut rates?", body="15m +7.0pp",
        url="https://polymarket.com", timestamp_ms=now * 1000,
        coins=["BTC", "ETH"], score=score, sentiment=sent, tag="先验赔率",
        priced_in_badge=status,
    )
    assert asyncio.run(eng.ingest_external_item(item, broadcast=False)) is True
    got = eng.get_news(group="poly")
    assert len(got) == 1 and got[0]["source"] == "Polymarket"

    # 6. 验证 exclude_poly=True 过滤契约：从全部流排除 Poly，但保留普通快讯与显式 poly 标签查看
    normal_item = NewsItem(
        id="tn_normal_1", source="TreeNews", source_group="en_flash",
        title="BTC ETF inflow surges", body="", url="https://example.com",
        timestamp_ms=(now + 10) * 1000, coins=["BTC"], score=85, sentiment="BULLISH", tag="ETF资金",
    )
    assert asyncio.run(eng.ingest_external_item(normal_item, broadcast=False)) is True
    all_with_poly = eng.get_news(group="all", exclude_poly=False)
    all_without_poly = eng.get_news(group="all", exclude_poly=True)
    explicit_poly = eng.get_news(group="poly", exclude_poly=True)
    assert len(all_with_poly) == 2
    assert len(all_without_poly) == 1 and all_without_poly[0]["source"] == "TreeNews"
    assert len(explicit_poly) == 1 and explicit_poly[0]["source"] == "Polymarket"


def test_v3_sqlite_store_clustering_and_empirical_flywheel(tmp_path: Path) -> None:
    from src.terminal.alpha_store import AlphaSQLiteStore, EventClusterTracker

    # 1. 跨语种/跨源事件聚类：T+0 首发 vs 二手复读
    tracker = EventClusterTracker()
    c1 = tracker.assign_cluster(
        item_id="n1",
        title="Binance will list HYPE perpetual futures today",
        body="",
        source="Binance",
        coins=["HYPE"],
        timestamp_ms=1_798_000_000_000,
    )
    c2 = tracker.assign_cluster(
        item_id="n2",
        title="币安即将上线 HYPE 永续合约",
        body="",
        source="Odaily",
        coins=["HYPE"],
        timestamp_ms=1_798_000_120_000,
    )
    assert c1["is_first_mover"] is True and c1["confirm_count"] == 1
    assert c2["is_first_mover"] is False and c2["confirm_count"] == 2
    assert c2["cluster_id"] == c1["cluster_id"] and c2["lag_sec"] == 120

    # 2. SQLite WAL 持久化恢复与事件事后收益率 (+1m/+5m/+15m/+60m & MFE/MAE) 自进化统计
    import time as _time

    store = AlphaSQLiteStore(db_path=tmp_path / "alpha_v3.db")
    now_ms = int(_time.time() * 1000)
    sample = NewsItem(
        id="ev_1",
        source="TreeNews",
        source_group="en_flash",
        title="SEC approves ETH ETF staking",
        body="",
        url="https://example.com",
        timestamp_ms=now_ms,
        coins=["ETH"],
        score=90,
        sentiment="BULLISH",
        tag="监管利好",
        calibrated_prob=0.88,
        vision_extracted=True,
    )
    store.upsert_news_item(sample.to_dict())
    loaded = store.load_recent_news(limit=10)
    assert len(loaded) == 1
    assert loaded[0]["calibrated_prob"] == 0.88 and loaded[0]["vision_extracted"] is True

    store.register_outcome_tracking(
        event_id="ev_1",
        coin="ETH",
        sentiment="BULLISH",
        source="TreeNews",
        tag="监管利好",
        score=90,
        event_ts_ms=now_ms,
        t0_price=2000.0,
    )
    store.step_outcome_tracker({"ETH": 2060.0}, now_ms=now_ms + 310_000)   # +5m: +3.0%
    store.step_outcome_tracker({"ETH": 2040.0}, now_ms=now_ms + 920_000)   # +15m: +2.0%, MFE=+3.0%
    store.step_outcome_tracker({"ETH": 2050.0}, now_ms=now_ms + 3_650_000) # +60m 完成
    board = store.get_empirical_leaderboard()
    assert board["total_tracked"] == 1 and board["evaluated_samples"] == 1
    assert board["by_tag"][0]["name"] == "监管利好"
    assert board["by_tag"][0]["win_rate_pct"] == 100.0
    assert board["by_tag"][0]["avg_mfe_pct"] == 3.0
    store.close()


def test_v3_allmids_ring_sympathy_laggards_and_poly_ws() -> None:
    import asyncio
    from src.terminal.alpha_store import SympathySectorGraph
    from src.terminal.market_adapter import AllMidsPriceRing
    from src.terminal.polymarket_radar import PolymarketRadar

    # 1. 双重否定预测命题反转保护
    _, pol_neg = map_poly_to_perp("Will the Fed NOT cut rates in March?")
    assert pol_neg == -1

    # 2. AllMids 0ms 内存价格环 + 龙头冲高筛选同板块未动龙二补涨
    ring = AllMidsPriceRing()
    t0 = 1_798_000_000
    for i in range(36):
        ts = t0 + i * 10
        # ETH 从 2000 冲高 +3.5% 到 2070；同板块 AAVE 仅微涨 +0.2%（滞后未动龙二）
        eth_px = 2000.0 + (70.0 * i / 35.0)
        aave_px = 150.0 + (0.3 * i / 35.0)
        uni_px = 10.0 + (0.34 * i / 35.0)  # UNI 也已涨 +3.4%，不应作为未动龙二
        ring.ingest_mids({"ETH": eth_px, "AAVE": aave_px, "UNI": uni_px, "@105": 1.23}, now_sec=ts)

    assert "@105" not in ring.latest_prices()
    eth_snap = ring.get_snapshot("ETH", now_sec=t0 + 350)
    assert eth_snap is not None and eth_snap["change_5m_pct"] > 2.5
    assert 2000.0 < eth_snap["pullback_382_long"] < 2070.0

    picks = SympathySectorGraph.find_sympathy_laggards(
        leader_coin="ETH",
        sentiment="BULLISH",
        leader_chg_5m_pct=eth_snap["change_5m_pct"],
        price_ring_getter=lambda sym: ring.get_snapshot(sym, now_sec=t0 + 350),
    )
    assert len(picks) >= 1
    assert picks[0]["coin"] == "AAVE"
    assert picks[0]["lag_gap_pct"] > 2.0

    # 3. Polymarket CLOB 毫秒级 WS 巨鲸扫盘帧驱动黄金窗口
    radar = PolymarketRadar(whale_sweep_usd=5000.0)
    radar._items_by_token["tok_fed"] = {
        "market_id": "m_fed",
        "question": "Will the Fed cut rates by 50 bps?",
        "url": "https://polymarket.com",
        "yes_token_id": "tok_fed",
        "yes_prob": 0.40,
        "yes_pct": 40.0,
        "vol24_usd": 250000.0,
        "coins": ["BTC"],
        "perp_coin": "BTC",
        "perp_chg_5m_pct": 0.1,
        "polarity": 1,
        "delta_5m_pp": 0.0,
        "delta_15m_pp": 0.5,
        "delta_1h_pp": 1.0,
    }
    asyncio.run(radar._handle_ws_frame({"asset_id": "tok_fed", "price": "0.40", "size": "100"}))
    asyncio.run(radar._handle_ws_frame({"asset_id": "tok_fed", "price": "0.48", "size": "20000"}))  # $9,600 巨鲸扫盘 +8pp
    updated_row = radar._items_by_token["tok_fed"]
    assert updated_row["is_golden_lead"] is True
    assert updated_row["ws_whale_usd"] >= 9000.0
    assert updated_row["triggered"] is True


def test_v3_tactical_orders_toxicity_and_tilt_guard_off_by_default(tmp_path: Path) -> None:
    from src.terminal.execution_engine import MAKER_FEE_RATE, SettingsStore
    from src.terminal.market_adapter import analyze_orderbook_toxicity

    # 0. 验证第八条心魔熔断器默认严格保持关闭 (False)
    st = SettingsStore(path=tmp_path / "sec.json")
    assert st.data["tilt_guard_enabled"] is False

    # 1. L2 盘口毒性与穿透滑点计算
    thin_book = {
        "mid": 100.0,
        "spread_bps": 4.0,
        "bids": [{"price": 99.98, "size": 10, "total_usd": 999.8}],
        "asks": [
            {"price": 100.02, "size": 1.0, "total_usd": 100.02},
            {"price": 100.80, "size": 20.0, "total_usd": 2016.0},
        ],
    }
    tox = analyze_orderbook_toxicity(thin_book, side="BUY", amount_usd=1000.0)
    assert tox["available"] is True
    assert tox["impact_bps"] > 50.0
    assert tox["toxicity_level"] == "VACUUM_DANGER"

    eng = PaperExecutionEngine(state_path=tmp_path / "paper_v3.json", initial_equity=10_000.0)

    # 2. PROTECTED_IOC：真空盘口超滑点上限自动拦截
    try:
        eng.place_order(
            "hyperliquid", "SOL", "BUY", "PROTECTED_IOC", 1000.0, 100.0,
            exec_price_override=tox["exec_price"], impact_bps=tox["impact_bps"], max_slippage_bps=25.0,
        )
        raise AssertionError("超滑点上限应被 PROTECTED_IOC 拦截")
    except ValueError as e:
        assert "滑点保护" in str(e)

    # 深度健康时 PROTECTED_IOC 顺利成交
    r_ioc = eng.place_order(
        "hyperliquid", "SOL", "BUY", "PROTECTED_IOC", 500.0, 100.0,
        exec_price_override=100.08, impact_bps=8.0, max_slippage_bps=25.0,
    )
    assert r_ioc["ok"] is True and r_ioc["fill"]["order_type"] == "PROTECTED_IOC"
    eng.close_position("hyperliquid", "SOL", 99.0, pct=100.0)  # 亏损第 1 笔

    # 3. PULLBACK_MAKER：挂 0.382 首回调 Post-Only 限价单，回踩成交享受 0.01% Maker 低费率
    r_mk = eng.place_order(
        "hyperliquid", "ETH", "BUY", "PULLBACK_MAKER", 1000.0, 2050.0, pullback_price=2000.0,
    )
    assert r_mk["order"]["order_type"] == "PULLBACK_MAKER" and r_mk["order"]["post_only"] is True
    fees_before = eng.total_fees_paid
    eng.process_market_ticks({"hyperliquid": {"ETH": 1998.0}})
    fee_charged = eng.total_fees_paid - fees_before
    assert abs(fee_charged - 1000.0 * MAKER_FEE_RATE) < 1e-4
    eng.close_position("hyperliquid", "ETH", 1980.0, pct=100.0)  # 亏损第 2 笔

    # 验证默认 tilt_guard_enabled=False 时，连续 2 笔止损后依然 100% 自由开仓（不拦截！）
    # 4. SFP_FADE：冲高衰竭触发反杀空单（继续涨不触发，跌破颈线才触发！）
    r_sfp = eng.place_order(
        "hyperliquid", "BTC", "SELL", "SFP_FADE", 1000.0, 50_000.0, tilt_guard_enabled=False,
    )
    trig_px = r_sfp["order"]["limit_price"]
    assert trig_px < 50_000.0
    # 价格继续大涨到 51,000 -> 绝不触发做空（零亏损！）
    ev_up = eng.process_market_ticks({"hyperliquid": {"BTC": 51_000.0}})
    assert not ev_up and "hyperliquid:BTC" not in eng.positions
    # 价格冲高衰竭跌破触发颈线 -> 自动触发反杀空单！
    ev_fade = eng.process_market_ticks({"hyperliquid": {"BTC": trig_px - 10.0}})
    assert any("SFP反杀触发" in e for e in ev_fade)
    assert eng.positions["hyperliquid:BTC"]["side"] == "SHORT"

    # 验证当用户自己手动开启 tilt_guard_enabled=True 时，连损 2 笔保护可正常按需工作
    eng.close_position("hyperliquid", "BTC", trig_px + 200.0, pct=100.0)  # 制造连损
    try:
        eng.place_order("hyperliquid", "BTC", "BUY", "MARKET", 500.0, 50_000.0, tilt_guard_enabled=True)
        raise AssertionError("用户手动开启 tilt_guard_enabled=True 后连损应触发保护")
    except ValueError as e:
        assert "冷静保护" in str(e)


def test_cloud_modules_zero_heavy_dependencies() -> None:
    """轻量部署红线断言：部署到 1C1G 云主机的核心模块严禁 import pandas / numpy / torch / mlx。"""
    import ast

    forbidden = {"pandas", "numpy", "torch", "scipy", "mlx"}
    term_dir = Path(__file__).resolve().parents[1] / "src" / "terminal"
    for py_file in term_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert root_mod not in forbidden, f"{py_file.name} 违规引入了重型依赖 {root_mod}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".")[0]
                assert root_mod not in forbidden, f"{py_file.name} 违规引入了重型依赖 {root_mod}"


def test_l2_orderbook_enrichment_okx_ctval_and_zero_emoji_contract() -> None:
    """验证 L2 盘口排序/防交叉/标准步长/多空比计算、OKX 合约面值 ctVal 换算与终端零 Emoji 契约。"""
    import asyncio
    import re
    from unittest.mock import AsyncMock, MagicMock

    from src.terminal.market_adapter import MarketAdapter, _enrich_orderbook_metrics

    # 1. 乱序与交叉脏帧自动过滤 + tick_size 与多空力量比计算
    raw_bids = [
        {"price": 95000.0, "size": 1.0, "total_usd": 95000.0},
        {"price": 95000.5, "size": 2.0, "total_usd": 190001.0},
    ]
    raw_asks = [
        {"price": 95000.4, "size": 0.5, "total_usd": 47500.2},  # 异常交叉脏档，应被剔除
        {"price": 95001.5, "size": 1.0, "total_usd": 95001.5},
        {"price": 95001.0, "size": 1.0, "total_usd": 95001.0},
    ]
    book = _enrich_orderbook_metrics("hyperliquid", "BTC", raw_bids, raw_asks)
    assert book["best_bid"] == 95000.5
    assert book["best_ask"] == 95001.0
    assert book["asks"][0]["price"] == 95001.0 and len(book["asks"]) == 2
    assert book["tick_size"] == 0.5
    assert book["bid_ratio_pct"] > 50.0
    assert book["ts_ms"] > 0

    # 2. OKX L2 盘口张数 * ctVal (BTC-USDT-SWAP 1张 = 0.01 BTC) 真实币数换算验证
    adapter = MarketAdapter()
    asyncio.run(adapter.close())
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "code": "0",
        "data": [{
            "bids": [["95000.0", "100", "0", "4"]],  # 100 张 * 0.01 = 1.0 BTC ($95,000)
            "asks": [["95001.0", "200", "0", "5"]],  # 200 张 * 0.01 = 2.0 BTC ($190,002)
        }],
    }
    adapter._client = MagicMock()
    adapter._client.get = AsyncMock(return_value=fake_resp)
    adapter.get_okx_instrument_ctval = AsyncMock(return_value=0.01)  # type: ignore[method-assign]

    okx_book = asyncio.run(adapter.get_orderbook("okx", "BTC", depth=20))
    assert abs(okx_book["bids"][0]["size"] - 1.0) < 1e-9
    assert abs(okx_book["bids"][0]["total_usd"] - 95000.0) < 1e-6
    assert abs(okx_book["asks"][0]["size"] - 2.0) < 1e-9

    # 3. 终端前后端与启动脚本 100% 零 Emoji 字符硬性断言
    emoji_re = re.compile(
        "["
        "\U0001F300-\U0001FAFF"
        "\U00002600-\U000026FF"
        "\U00002700-\U000027BF"
        "\U0001F1E6-\U0001F1FF"
        "\U0000FE0F"
        "]"
    )
    root_dir = Path(__file__).resolve().parents[1]
    check_files = list((root_dir / "src" / "terminal").rglob("*")) + [root_dir / "run_terminal.py"]
    for p in check_files:
        if p.is_file() and p.suffix in {".py", ".js", ".html", ".css"}:
            content = p.read_text(encoding="utf-8")
            offenders = emoji_re.findall(content)
            assert not offenders, f"{p.relative_to(root_dir)} 仍残留 Emoji 字符: {offenders}"

