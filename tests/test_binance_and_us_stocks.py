"""Tests & invariant guards for Binance (Futures + Spot), Hyperliquid HIP-3 xyz stock perps, and US Stocks."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.terminal.execution_engine import (
    BinanceFuturesConnector,
    BinanceSpotConnector,
    ExecutionCoordinator,
    SettingsStore,
    quantize_binance_price,
    quantize_binance_qty,
)
from src.terminal.market_adapter import MarketAdapter
from src.terminal.news_engine import NewsEngine, extract_coins, score_news_item


def test_binance_qty_and_price_quantization_no_silent_amplification() -> None:
    spec = {"tickSize": 0.05, "stepSize": 0.001, "minQty": 0.005, "minNotional": 10.0}
    # 正常合规数量向下按步长截断
    assert quantize_binance_qty(1000.0, 95000.0, spec) == "0.01"
    # 低于 minQty 必须显式拦截，绝不隐性向上放大
    with pytest.raises(ValueError, match="minQty"):
        quantize_binance_qty(100.0, 95000.0, spec)
    # 低于 minNotional 必须显式拦截
    with pytest.raises(ValueError, match="最小门槛"):
        quantize_binance_qty(6.0, 100.0, {"tickSize": 0.01, "stepSize": 0.01, "minQty": 0.01, "minNotional": 10.0})
    # 价格精度严格对齐 tickSize 且无科学计数法
    assert quantize_binance_price(142.487, 0.05, round_mode="down") == "142.45"
    assert quantize_binance_price(142.487, 0.05, round_mode="up") == "142.5"
    assert quantize_binance_price(0.00001234, 0.0000001, round_mode="down") == "0.0000123"


def test_hl_xyz_coin_resolution_and_venue_normalization() -> None:
    ma = MarketAdapter()
    assert ma._clean_venue("binance") == "binance_perp"
    assert ma._clean_venue("bn_spot") == "binance_spot"
    assert ma._clean_venue("stocks") == "us_stock"
    assert ma._clean_coin("XYZ:nvda") == "xyz:NVDA"
    assert ma.resolve_hl_coin("NVDA") == "xyz:NVDA"
    assert ma.resolve_hl_coin("xyz:TSLA") == "xyz:TSLA"
    assert ma.resolve_hl_coin("BTC") == "BTC"
    # 回归卡点：即便 _market_detail_index 已缓存短名 NVDA，也必须解析为原生 xyz:NVDA（防 HL 500）
    ma._market_detail_index["hyperliquid"] = (
        9_999_999_999.0,
        {
            "BTC": {"coin": "BTC", "price": 95000.0},
            "xyz:NVDA": {"coin": "xyz:NVDA", "price": 142.0},
            "NVDA": {"coin": "xyz:NVDA", "price": 142.0},
        },
    )
    assert ma.resolve_hl_coin("NVDA") == "xyz:NVDA"
    assert ma.resolve_hl_coin("BTC") == "BTC"


def test_yahoo_meta_and_4h_aggregation_and_us_stock_news_extraction() -> None:
    res0 = {
        "meta": {
            "symbol": "NVDA",
            "regularMarketPrice": 141.85,
            "chartPreviousClose": 140.00,
            "regularMarketVolume": 50_000_000,
            "exchangeName": "NMS",
        },
        "indicators": {"quote": [{"close": [140.5, 142.1]}]},
    }
    m = MarketAdapter._parse_yahoo_meta_to_market("NVDA", res0)
    assert m is not None
    assert m["venue"] == "us_stock"
    assert m["price"] == 142.1
    assert m["has_bn_perp"] is True
    assert m["has_hl_xyz"] is True

    # 4H 聚合不丢高/低/量且时间严格升序
    bars_1h = [
        {"time": 1700006400 + i * 3600, "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i, "volume": 10.0}
        for i in range(8)
    ]
    bars_4h = MarketAdapter._aggregate_4h_bars(bars_1h)
    assert len(bars_4h) == 2
    assert bars_4h[0]["time"] < bars_4h[1]["time"]
    assert bars_4h[0]["volume"] == 40.0

    # 美股新闻别名与财报打分
    coins = extract_coins("NVIDIA earnings beat estimates, raises guidance; Tesla TSLA rallies")
    assert "NVDA" in coins and "TSLA" in coins
    score, sentiment, tag, _ = score_news_item(
        "NVIDIA beats estimates and raises guidance on strong AI GPU demand",
        "",
        source="CNBC",
        coins=coins,
    )
    assert sentiment == "BULLISH" and score >= 75 and "财报" in tag


def test_binance_settings_masking_and_spot_paper_1x_cap(tmp_path: Path) -> None:
    st = SettingsStore(path=tmp_path / "sec.json")
    st.update({
        "trade_mode": "binance_perp",
        "binance_api_key": "BNKEY1234567890ABCD",
        "binance_secret_key": "BNSECRET9876543210XYZ",
        "binance_testnet": True,
    })
    pub = st.public_view()
    assert pub["trade_mode"] == "binance_perp"
    assert pub["binance_configured"] is True
    assert "BNSECRET" not in str(pub)
    assert pub["binance_api_key_masked"].startswith("BNKE")

    async def _run_paper_checks() -> None:
        ma = MarketAdapter()
        ma._market_detail_index["binance_spot"] = (9_999_999_999.0, {"BTC": {"coin": "BTC", "price": 90000.0, "venue": "binance_spot"}})
        ma._market_detail_index["us_stock"] = (9_999_999_999.0, {"NVDA": {"coin": "NVDA", "price": 142.0, "venue": "us_stock"}})
        st.update({"trade_mode": "paper"})
        coord = ExecutionCoordinator(ma, st, paper_state_path=tmp_path / "paper.json")
        # 现货 Paper 强制 1x 杠杆
        r_spot = await coord.place_order({
            "venue": "binance_spot", "coin": "BTC", "side": "BUY",
            "order_type": "MARKET", "amount_usd": 1000.0, "leverage": 20.0,
        })
        pos_spot = next(p for p in r_spot["account"]["positions"] if p["venue"] == "binance_spot")
        assert pos_spot["leverage"] == 1.0

        # 美股 Paper 杠杆上限 4x
        r_us = await coord.place_order({
            "venue": "us_stock", "coin": "NVDA", "side": "BUY",
            "order_type": "MARKET", "amount_usd": 1000.0, "leverage": 20.0,
        })
        pos_us = next(p for p in r_us["account"]["positions"] if p["venue"] == "us_stock")
        assert pos_us["leverage"] == 4.0
        await ma.close()

    asyncio.run(_run_paper_checks())


def test_binance_futures_and_spot_connector_signatures_and_order_payloads(tmp_path: Path) -> None:
    st = SettingsStore(path=tmp_path / "sec.json")
    st.update({
        "binance_api_key": "test_key",
        "binance_secret_key": "test_secret",
        "binance_testnet": True,
    })

    async def _run() -> None:
        ma = MarketAdapter()
        ma._bn_perp_spec_cache["NVDAUSDT"] = {"tickSize": 0.01, "stepSize": 0.01, "minQty": 0.01, "minNotional": 5.0}
        ma._bn_spot_spec_cache["BTCUSDT"] = {"tickSize": 0.01, "stepSize": 0.00001, "minQty": 0.00001, "minNotional": 10.0}
        ma._bn_spec_loaded_at["binance_perp"] = 9_999_999_999.0
        ma._bn_spec_loaded_at["binance_spot"] = 9_999_999_999.0

        bf = BinanceFuturesConnector(st, ma)
        bs = BinanceSpotConnector(st, ma)
        bf._last_account_snap = {"mode": "binance_perp", "equity": 5000.0, "positions": []}
        bs._last_account_snap = {"mode": "binance_spot", "equity": 5000.0, "positions": []}

        calls_f: list[tuple[str, str, dict]] = []
        async def fake_req_f(method: str, path: str, params: dict):
            calls_f.append((method, path, dict(params)))
            return {"orderId": 1001, "status": "FILLED"}

        calls_s: list[tuple[str, str, dict]] = []
        async def fake_req_s(method: str, path: str, params: dict):
            calls_s.append((method, path, dict(params)))
            return {"orderId": 2002, "status": "FILLED"}

        with patch.object(bf, "_req", side_effect=fake_req_f), patch.object(bs, "_req", side_effect=fake_req_s):
            res_f = await bf.place_order("NVDA", "BUY", "PROTECTED_IOC", 500.0, 142.0, 5.0)
            assert res_f["ok"] is True and res_f["venue"] == "binance_perp"
            ord_call = next(p for _, path, p in calls_f if path == "/fapi/v1/order")
            assert ord_call["symbol"] == "NVDAUSDT" and ord_call["timeInForce"] == "IOC"

            res_s = await bs.place_order("BTC", "BUY", "MARKET", 250.0, 95000.0)
            assert res_s["ok"] is True and res_s["venue"] == "binance_spot"
            assert calls_s[0][2]["quoteOrderQty"] == "250.00"

            # 现货低于 minNotional 必须拒绝
            with pytest.raises(ValueError, match="最小名义门槛"):
                await bs.place_order("BTC", "BUY", "MARKET", 2.0, 95000.0)

        await bf.close()
        await bs.close()
        await ma.close()

    asyncio.run(_run())


def test_macro_rss_parser_sets_macro_group() -> None:
    eng = NewsEngine()
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>NVIDIA beats Q4 earnings estimates and raises guidance</title>
        <description>Data center revenue surges past consensus.</description>
        <link>https://www.cnbc.com/nvda-q4</link>
        <guid>cnbc-nvda-1</guid>
        <pubDate>Tue, 29 Dec 2026 03:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    items = eng._parse_rss(xml, "CNBC财报", "cnbce", source_group="macro")
    assert len(items) == 1
    assert items[0].source_group == "macro"
    assert "NVDA" in items[0].coins
    assert items[0].sentiment == "BULLISH"
