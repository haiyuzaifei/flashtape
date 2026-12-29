"""FlashTape 形式化不变量属性测试（10,000 组）、前端可拖拽布局门禁与核心性能微基准。"""

from __future__ import annotations

import math
import random
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from src.terminal.app import create_app
from src.terminal.execution_engine import (
    PaperExecutionEngine,
    quantize_hl_price,
    quantize_okx_price,
    round_sigfigs,
)


def _count_sigfigs(x: float) -> int:
    d = Decimal(str(x)).normalize()
    if d == 0:
        return 1
    digits = str(d).replace("-", "").replace(".", "").lstrip("0")
    if "E" in digits or "e" in digits:
        digits = digits.split("E")[0].split("e")[0]
    digits = digits.rstrip("0")
    return len(digits) if digits else 1


def _count_decimals(x: float) -> int:
    s = format(Decimal(str(x)).normalize(), "f")
    if "." not in s:
        return 0
    return len(s.split(".", 1)[1].rstrip("0"))


def test_invariant_hl_5_sigfigs_5000_cases() -> None:
    """INV-1: 随机 5,000 组 Hyperliquid 极端价格与 sz_decimals，断言 <=5 位有效数字且小数位合规。"""
    counter = quantize_hl_price(46840.5 * 1.0025, sz_decimals=5, is_buy=True)
    assert _count_sigfigs(counter) <= 5
    assert _count_decimals(counter) <= 1

    rng = random.Random(20261223)
    for _ in range(5000):
        sz_dec = rng.randint(0, 5)
        max_dec = max(0, 6 - sz_dec)
        min_exp = max(-6.0, float(-max_dec))
        exp = rng.uniform(min_exp, 5.4)
        px = max(10.0 ** (-max_dec), (10.0 ** exp) * rng.uniform(1.0, 9.99))
        mode = rng.choice(["nearest", "down", "up"])
        q = quantize_hl_price(px, sz_dec, round_mode=mode)
        assert q > 0 and math.isfinite(q)
        assert _count_decimals(q) <= max_dec, f"px={px} sz_dec={sz_dec} q={q} dec>{max_dec}"
        if q < 100_000:
            assert _count_sigfigs(q) <= 5, f"px={px} sz_dec={sz_dec} q={q} sig>5"


def test_invariant_okx_ticksz_5000_cases() -> None:
    """INV-2: 随机 5,000 组 OKX 价格与 tickSz，断言量化后严格为 tickSz 整数倍且无科学计数法。"""
    counter_str = quantize_okx_price(46944.8695, 0.1, round_mode="down")
    assert counter_str == "46944.8"
    assert Decimal(counter_str) % Decimal("0.1") == Decimal("0")

    ticks = [1.0, 0.5, 0.1, 0.05, 0.01, 0.001, 0.0001, 0.00001, 0.0000001]
    rng = random.Random(42)
    for _ in range(5000):
        tick = rng.choice(ticks)
        px = tick * rng.uniform(10.0, 999999.0)
        mode = rng.choice(["nearest", "down", "up"])
        out_str = quantize_okx_price(px, tick, round_mode=mode)
        assert "e" not in out_str and "E" not in out_str
        d_out = Decimal(out_str)
        d_tick = Decimal(str(tick))
        assert d_out > 0
        assert d_out % d_tick == Decimal("0"), f"px={px} tick={tick} out={out_str}"


def test_invariant_meme_micro_price_precision_and_no_false_stop(tmp_path: Path) -> None:
    """INV-3: 微价 Meme 币 ($0.00000842) 保留相对精度，2% 止损在 0.3% 波动下绝不误平仓。"""
    assert round_sigfigs(0.00000842, 7) == 0.00000842
    eng = PaperExecutionEngine(state_path=tmp_path / "meme.json", initial_equity=10_000.0)
    res = eng.place_order(
        "hyperliquid", "PEPE", "BUY", "MARKET", 500.0, 0.00000842,
        leverage=5.0, sl_pct=2.0, tp_pct=5.0,
    )
    pos = res["account"]["positions"][0]
    expected_sl = 0.00000842 * 0.98
    rel_err = abs(pos["sl_price"] - expected_sl) / expected_sl
    assert rel_err < 0.0001, f"微价币止损相对误差过高: {rel_err}"

    evs = eng.process_market_ticks({"hyperliquid": {"PEPE": 0.00000842 * 0.997}})
    assert not evs and "hyperliquid:PEPE" in eng.positions


def test_invariant_client_oid_idempotency(tmp_path: Path) -> None:
    """INV-4: 并发/连击 20 次相同 client_oid 仅成交 1 笔，绝不重复双倍开仓。"""
    app = create_app(
        start_background_tasks=False,
        settings_path=tmp_path / "sec.json",
        paper_state_path=tmp_path / "paper.json",
        alpha_db_path=tmp_path / "alpha.db",
    )
    app.state.market.get_market_detail = AsyncMock(return_value={"venue": "hyperliquid", "coin": "BTC", "price": 50000.0, "sz_decimals": 5})  # type: ignore[method-assign]
    app.state.market.get_cached_orderbook = lambda *a, **k: None  # type: ignore[method-assign]

    with TestClient(app) as client:
        for i in range(20):
            r = client.post(
                "/api/order",
                json={"venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET", "amount_usd": 500.0, "leverage": 10, "client_oid": "idem_test_001"},
            )
            assert r.status_code == 200
            if i > 0:
                assert r.json().get("idempotent_replay") is True

        acct = app.state.executor.paper.snapshot()
        assert len(acct["positions"]) == 1
        assert abs(acct["positions"][0]["notional_usd"] - 500.0) < 1.0


def _make_synthetic_1h_candles(n: int = 240) -> list[dict[str, float]]:
    base_t = 1_797_000_000
    rows: list[dict[str, float]] = []
    for i in range(n):
        wave = math.sin(i / 6.0) * 3.0
        px = 100.0 + wave + (i * 0.01)
        rows.append({
            "time": base_t + i * 3600,
            "open": px - 0.3,
            "high": px + 0.9,
            "low": px - 0.9,
            "close": px + 0.2,
            "volume": 1000.0 + (i % 7) * 150.0,
        })
    return rows


def test_terminal_switch_sw_dockable_layout_and_quantize_bench(tmp_path: Path) -> None:
    """验证 /trade 静态资源与模块化自由拖拽门禁、/api/switch 轻量化及价格量化微基准。"""
    sample_candles = _make_synthetic_1h_candles(240)
    fake_candles_resp = {
        "venue": "hyperliquid", "coin": "BTC", "interval": "15m",
        "candles": sample_candles[-200:], "ema50": [], "ema200": [], "structure": {"vp_poc": 100.0},
    }
    fake_book = {
        "venue": "hyperliquid", "coin": "BTC", "bids": [{"price": 99.9, "size": 10.0, "total_usd": 999.0}],
        "asks": [{"price": 100.1, "size": 10.0, "total_usd": 1001.0}],
        "best_bid": 99.9, "best_ask": 100.1, "mid": 100.0, "spread": 0.2, "spread_bps": 20.0,
        "tick_size": 0.1, "bid_ratio_pct": 50.0, "ts_ms": int(time.time() * 1000),
    }

    app = create_app(
        start_background_tasks=False,
        settings_path=tmp_path / "sec.json",
        paper_state_path=tmp_path / "paper.json",
        alpha_db_path=tmp_path / "alpha.db",
    )
    app.state.market.get_candles = AsyncMock(return_value=fake_candles_resp)  # type: ignore[method-assign]
    app.state.market.get_orderbook = AsyncMock(return_value=fake_book)  # type: ignore[method-assign]
    app.state.market.get_market_detail = AsyncMock(return_value={"venue": "hyperliquid", "coin": "BTC", "price": 100.0})  # type: ignore[method-assign]
    app.state.market.get_markets_overview = AsyncMock(return_value=[{"venue": "hyperliquid", "coin": "BTC", "price": 100.0, "funding_rate": 0.00001, "open_interest_usd": 1e9}])  # type: ignore[method-assign]

    with TestClient(app) as client:
        r_sw_js = client.get("/sw.js")
        assert r_sw_js.status_code == 200
        assert "flashtape-v5-static-5.6" in r_sw_js.text

        r_trade = client.get("/trade")
        assert r_trade.status_code == 200
        assert "excludePolyBtn" in r_trade.text and "excludeSmBtn" in r_trade.text and "?v=5.6" in r_trade.text
        assert "toggleSmLines" in r_trade.text and "smSubTabs" in r_trade.text and "smCoinSpotlight" in r_trade.text
        assert "openV4DualImgBtn" not in r_trade.text and "v4ImgModal" not in r_trade.text
        assert "themeBtn" in r_trade.text and "themeModal" in r_trade.text and "light-clean" in r_trade.text
        for token in (
            "tapeResizer", "sideResizer", "bottomResizer", "bookResizer",
            'data-dock="tape"', 'data-dock="chart"', 'data-dock="book"', 'data-dock="trade"', 'data-dock="bottom"',
        ):
            assert token in r_trade.text

        r_css = client.get("/static/styles.css?v=5.6")
        assert r_css.status_code == 200
        assert 'data-layout="chart"]' not in r_css.text
        assert 'data-tape-side="left"' in r_css.text
        assert 'data-theme="light-clean"' in r_css.text

        r_static = client.get("/static/js/main.js?v=5.6")
        assert r_static.status_code == 200
        assert "immutable" in r_static.headers.get("cache-control", "")

        r_sm_js = client.get("/static/js/smart_money.js?v=5.6")
        assert r_sm_js.status_code == 200

        r_news_ex = client.get("/api/news?exclude_poly=true")
        assert r_news_ex.status_code == 200 and "news" in r_news_ex.json()

        r_switch = client.get("/api/switch?venue=hyperliquid&coin=BTC&interval=15m")
        assert r_switch.status_code == 200
        assert "markets" not in r_switch.json()

    t1 = time.perf_counter()
    for _ in range(1000):
        quantize_hl_price(46840.5 * 1.0025, 5, is_buy=True)
    q_avg_ms = (time.perf_counter() - t1) * 1000.0 / 1000.0
    assert q_avg_ms < 0.5, f"quantize_hl_price 耗时超标: {q_avg_ms:.4f}ms"
