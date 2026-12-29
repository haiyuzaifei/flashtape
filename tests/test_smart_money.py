"""聪明钱雷达、HL 盈利榜、4 维透视、熬鹰×欧阳对手盘重算与原生跨所带单回归测试套件。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from src.terminal.app import create_app
from src.terminal.market_adapter import MarketAdapter
from src.terminal.smart_money import (
    SmartMoneyEngine,
    compute_fills_profile,
    diff_position_snapshots,
)


def _addr(idx: int) -> str:
    return "0x" + f"{idx:040x}"


def test_leaderboard_streaming_trim_and_mm_filter() -> None:
    """48k 级大榜单流式裁剪至 Top 150，且正确识别超高换手率低 ROI 做市号。"""
    raw_rows = []
    for i in range(1, 320):
        is_mm = i == 1
        eq = 20_000_000.0 if is_mm else float(20_000 + i * 3_000)
        vlm = eq * 400.0 if is_mm else eq * 8.0
        roi = 0.02 if is_mm else 0.35
        pnl = eq * roi
        raw_rows.append(
            {
                "ethAddress": _addr(i),
                "displayName": "HFT_MM_Bot" if is_mm else f"Whale_{i}",
                "accountValue": str(eq),
                "windowPerformances": [
                    ["day", {"pnl": str(pnl * 0.1), "roi": str(roi * 0.1), "vlm": str(vlm * 0.05)}],
                    ["week", {"pnl": str(pnl * 0.3), "roi": str(roi * 0.3), "vlm": str(vlm * 0.25)}],
                    ["month", {"pnl": str(pnl), "roi": str(roi), "vlm": str(vlm)}],
                    ["allTime", {"pnl": str(pnl * 2.5), "roi": str(roi * 2.0), "vlm": str(vlm * 5.0)}],
                ],
            }
        )

    trimmed = SmartMoneyEngine._parse_leaderboard_rows(raw_rows, max_keep=150)
    assert len(trimmed) == 150
    mm_items = [x for x in trimmed if x["display_name"] == "HFT_MM_Bot"]
    assert mm_items and mm_items[0]["is_likely_mm"] is True
    normal_top = [x for x in trimmed if x["display_name"] == "Whale_319"]
    assert normal_top and normal_top[0]["is_likely_mm"] is False


def test_fills_profile_win_rate_and_pf() -> None:
    now_ms = int(time.time() * 1000)
    fills = [
        {"time": now_ms - 1000, "coin": "BTC", "px": "90000", "sz": "1.0", "closedPnl": "2500", "dir": "Close Long", "side": "A"},
        {"time": now_ms - 2000, "coin": "ETH", "px": "3000", "sz": "10.0", "closedPnl": "-1000", "dir": "Close Long", "side": "A"},
        {"time": now_ms - 3000, "coin": "BTC", "px": "88000", "sz": "2.0", "closedPnl": "1500", "dir": "Close Short", "side": "B"},
        # 40 天前的旧单不计入 30d 统计
        {"time": now_ms - 40 * 86400 * 1000, "coin": "DOGE", "px": "0.2", "sz": "1000", "closedPnl": "-9999", "dir": "Close Long", "side": "A"},
    ]
    prof = compute_fills_profile(fills, now_ms=now_ms)
    assert prof["closed_trades_30d"] == 3
    assert prof["wins_30d"] == 2 and prof["losses_30d"] == 1
    assert abs(prof["win_rate_30d_pct"] - 66.7) < 0.2
    assert prof["profit_factor_30d"] == 4.0
    assert prof["realized_pnl_30d"] == 3000.0
    assert prof["top_coins_30d"][0]["coin"] == "BTC"


def test_diff_position_snapshots_all_five_transitions() -> None:
    prev = {
        "BTC": {"side": "LONG", "notional_usd": 100_000.0, "entry_price": 90_000.0, "leverage": 10.0},
        "ETH": {"side": "LONG", "notional_usd": 100_000.0, "entry_price": 3_000.0, "leverage": 5.0},
        "SOL": {"side": "SHORT", "notional_usd": 80_000.0, "entry_price": 150.0, "leverage": 5.0},
        "HYPE": {"side": "LONG", "notional_usd": 60_000.0, "entry_price": 20.0, "leverage": 3.0},
        "XRP": {"side": "LONG", "notional_usd": 100_000.0, "entry_price": 2.0, "leverage": 5.0},
    }
    curr = {
        "BTC": {"side": "LONG", "notional_usd": 160_000.0, "entry_price": 91_000.0, "leverage": 10.0},  # +60% ADD
        "ETH": {"side": "LONG", "notional_usd": 50_000.0, "entry_price": 3_000.0, "leverage": 5.0},   # -50% REDUCE
        "SOL": {"side": "LONG", "notional_usd": 90_000.0, "entry_price": 148.0, "leverage": 5.0},     # REVERSE
        "NVDA": {"side": "LONG", "notional_usd": 75_000.0, "entry_price": 140.0, "leverage": 4.0},    # OPEN
        "XRP": {"side": "LONG", "notional_usd": 110_000.0, "entry_price": 2.0, "leverage": 5.0},      # +10% 噪声，不触发
    }
    evs = diff_position_snapshots("WhaleA", _addr(9), "HL聪明钱", prev, curr, min_notional_usd=25_000.0)
    by_coin = {e["coin"]: e["action"] for e in evs}
    assert by_coin == {
        "BTC": "ADD",
        "ETH": "REDUCE",
        "SOL": "REVERSE",
        "HYPE": "CLOSE",
        "NVDA": "OPEN",
    }


def test_compare_live_reprice_clash_cost_and_overlay(tmp_path: Path) -> None:
    """验证熬鹰×欧阳实时内存价重算浮盈、同币种多空对手盘撞车检测、#adv-cost 成本拆解与 K 线叠加线。"""
    market = MarketAdapter()
    # 注入本终端 0ms 实时价格环：BTC=72,000, ETH=2,400
    market.price_ring.ingest_mids({"BTC": "72000", "ETH": "2400"})
    eng = SmartMoneyEngine(
        market_adapter=market,
        watch_path=tmp_path / "watch.json",
        default_compare_url="https://example.test/data",
        compare_attribution="测试署名源",
    )
    eng._compare_raw = {
        "latest.json": {
            "mode": "open",
            "asset": "BTC",
            "side": "Long",
            "qty_est": 2.0,
            "avg_entry_est": 70_000.0,
            "notional_est": 140_000.0,
            "price": 70_500.0,
            "upnl_est": 1_000.0,
            "generated_sgt": "2026-12-29 20:00:00",
        },
        "summary.json": {
            "lead": {"nickname": "熬鹰资本", "margin_balance": 200_000, "aum": 1_000_000, "sharpe": "1.8"},
            "stats": {"overall": {"win_rate": 0.56, "profit_factor": 1.6, "median_hold_h": 14.5}},
            "binance_performance": {"perf_90D": {"pnl": 400_000, "roi": 85.0, "mdd": 18.0}},
        },
        "ouyang.json": {
            "trader": "欧阳拽白",
            "okx": {
                "nickname": "欧阳拽白",
                "overview": {"equity": 300_000, "win_rate": 0.61, "max_retreat": 0.14, "onboard_days": 120},
                "open_positions": [
                    {
                        "asset": "BTC",
                        "side": "Short",
                        "qty": 3.0,
                        "entry": 71_000.0,
                        "price": 70_800.0,
                        "notional": 212_400.0,
                        "lever": 5.0,
                        "margin": 42_000.0,
                        "upnl": 600.0,
                    }
                ],
            },
            "binance": {"margin_balance": 50_000},
            "combined": {"total": 350_000},
        },
        "advanced.json": {
            "periods": {
                "all": {
                    "costs": {
                        "a_binance": {"n": 100, "gross": 500_000, "fee": -40_000, "funding": -10_000, "net": 450_000, "drag": 0.1, "fee_bps": 4.0},
                        "o_okx": {"n": 80, "gross": 300_000, "fee": -20_000, "funding": 5_000, "net": 285_000, "drag": 0.05, "fee_bps": 3.5},
                    }
                }
            },
            "overlap": {
                "detail": {
                    "by_asset": {
                        "BTC": {
                            "same_h": 120.5,
                            "opposite_h": 45.2,
                            "outcomes": {
                                "same": {"a": {"win": 0.62}, "o": {"win": 0.58}},
                                "opposite": {"a": {"pnl": 30_000}, "o": {"pnl": -22_000}},
                            },
                        }
                    }
                }
            },
        },
    }
    eng._compare_updated_ms = int(time.time() * 1000)

    view = eng._build_compare_view("https://example.test/data")
    assert view["enabled"] is True
    assert view["attribution"] == "测试署名源"
    # 熬鹰多 2 BTC @ 70000，实时价 72000 -> 重算浮盈必为 +4000（而非旧快照 +1000）
    a_btc = view["aoying"]["positions"][0]
    assert a_btc["mark_price"] == 72_000.0
    assert a_btc["unrealized_pnl"] == 4_000.0
    # 欧阳空 3 BTC @ 71000，实时价 72000 -> 重算浮盈必为 -3000
    o_btc = view["ouyang"]["positions"][0]
    assert o_btc["unrealized_pnl"] == -3_000.0
    # 同币种多空对峙检测
    assert len(view["clashes"]) == 1 and view["clashes"][0]["status"] == "OPPOSITE"
    assert len(view["cost_breakdown"]) == 2
    assert view["overlap_highlights"][0]["asset"] == "BTC"

    # 同时叠加一个聚焦 HL 地址的持仓和止损触发单 -> 检查聚光灯与 K 线叠加线
    focus_addr = _addr(77)
    eng._watch_snapshots[focus_addr.lower()] = {
        "address": focus_addr,
        "label": "FocusWhale",
        "positions": [
            {"coin": "BTC", "side": "LONG", "entry_price": 69_500.0, "notional_usd": 500_000.0, "leverage": 10.0, "liquidation_price": 63_000.0}
        ],
        "trigger_orders": [
            {"coin": "BTC", "side": "SELL", "trigger_price": 68_200.0, "is_tpsl": True}
        ],
    }
    ov = eng.get_coin_overlay("BTC", focus_address=focus_addr)
    assert ov["holders_count"] == 3
    assert ov["long_notional_usd"] > ov["short_notional_usd"]
    titles = [ln["title"] for ln in ov["lines"]]
    assert any("熬鹰多均价" in t for t in titles)
    assert any("欧阳空均价" in t for t in titles)
    assert any("SM触发:" in t for t in titles)

    asyncio.run(eng.stop())
    asyncio.run(market.close())


def test_smart_money_api_endpoints_and_watch_persistence(tmp_path: Path) -> None:
    """端到端测试：监控池 CRUD 持久化、开源零预设模式、原生带单查询与密码锁拦截。"""
    app = create_app(
        start_background_tasks=False,
        settings_path=tmp_path / "sec.json",
        paper_state_path=tmp_path / "paper.json",
        alpha_db_path=tmp_path / "alpha.db",
        default_compare_url="",
        compare_attribution="",
    )
    sm: SmartMoneyEngine = app.state.smart_money

    # Mock 原生 Binance 带单查询响应
    async def _fake_get(url: str, **kwargs):
        req = httpx.Request("GET", url)
        if "lead-portfolio/detail" in url:
            return httpx.Response(200, request=req, json={"data": {"nickname": "TestLead", "marginBalance": "120000", "aumAmount": "500000", "currentCopyCount": 42}})
        if "lead-data/positions" in url:
            return httpx.Response(200, request=req, json={"data": [{"symbol": "ETHUSDT", "positionAmount": "50", "entryPrice": "3000", "markPrice": "3100", "leverage": "5", "unrealizedProfit": "5000"}]})
        return httpx.Response(404, request=req)

    sm._http.get = AsyncMock(side_effect=_fake_get)  # type: ignore[method-assign]
    sm._lb_rows = [
        {"address": _addr(1), "display_name": "TopDir", "has_name": True, "account_value": 800_000.0, "day_pnl": 10000.0, "day_roi_pct": 1.2, "week_pnl": 50000.0, "week_roi_pct": 6.0, "month_pnl": 200000.0, "month_roi_pct": 25.0, "month_vlm": 2e6, "all_pnl": 900000.0, "all_roi_pct": 110.0, "turnover_30d_x": 2.5, "is_likely_mm": False}
    ]
    sm._lb_updated_ms = int(time.time() * 1000)
    sm._lb_total_accounts = 48_000

    with TestClient(app) as client:
        # 1. 开源零硬编码模式：compare 返回 enabled=False
        r_cmp = client.get("/api/smart-money/compare")
        assert r_cmp.status_code == 200 and r_cmp.json()["enabled"] is False

        # 2. 榜单接口返回精简结果
        r_lb = client.get("/api/smart-money/leaderboard?window=month")
        assert r_lb.status_code == 200 and r_lb.json()["rows"][0]["display_name"] == "TopDir"

        # 3. 监控池新增、查询、非法地址拦截、删除
        r_bad = client.post("/api/smart-money/watchlist", json={"address": "not_an_addr", "label": "bad"})
        assert r_bad.status_code == 400

        target_addr = _addr(88)
        r_add = client.post("/api/smart-money/watchlist", json={"address": target_addr, "label": "MyWhale"})
        assert r_add.status_code == 200
        items = r_add.json()["items"]
        assert any(it["address"].lower() == target_addr.lower() and it["label"] == "MyWhale" for it in items)
        assert (tmp_path / "smart_money_watch.json").exists()

        # 4. 配置更新（含禁用自定义非法 URL）
        r_cfg_bad = client.post("/api/smart-money/config", json={"custom_compare_url": "javascript:alert(1)"})
        assert r_cfg_bad.status_code == 400
        r_cfg_ok = client.post("/api/smart-money/config", json={"auto_follow_top": False, "alert_min_usd": 50000})
        assert r_cfg_ok.status_code == 200 and r_cfg_ok.json()["auto_follow_top"] is False

        # 5. 原生 Binance 公开带单直连查询
        r_ex = client.get("/api/smart-money/exchange-trader?venue=binance_lead&trader_id=5075281354358777856")
        assert r_ex.status_code == 200
        ex_j = r_ex.json()
        assert ex_j["nickname"] == "TestLead" and ex_j["positions"][0]["coin"] == "ETH"

        # 6. 删除自选地址
        r_del = client.delete(f"/api/smart-money/watchlist?address={target_addr}")
        assert r_del.status_code == 200
        assert not any(it["address"].lower() == target_addr.lower() for it in r_del.json()["items"])

        # 7. 开启密码锁后所有 /api/smart-money/* 同样受 401 保护
        app.state.settings.update({"auth_password": "secret_pass_99"})
        assert client.get("/api/smart-money/watchlist").status_code == 401
        assert client.get("/api/smart-money/watchlist", headers={"X-Terminal-Password": "secret_pass_99"}).status_code == 200


def test_oss_default_compare_url_is_empty(tmp_path: Path) -> None:
    """开源合规模门禁：默认 create_app 不硬编码任何无 License 第三方聚合源 URL。"""
    app = create_app(
        start_background_tasks=False,
        settings_path=tmp_path / "sec.json",
        paper_state_path=tmp_path / "paper.json",
        alpha_db_path=tmp_path / "alpha.db",
    )
    assert app.state.smart_money.default_compare_url == ""
    asyncio.run(app.state.smart_money.stop())
    asyncio.run(app.state.market.close())
    app.state.alpha_store.close()
