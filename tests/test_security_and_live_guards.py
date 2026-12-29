"""安全加固、实盘执行精度/TP-SL/熔断护栏与皮肤无双联图回归测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.terminal.app import create_app
from src.terminal.execution_engine import (
    ExecutionCoordinator,
    HyperliquidLiveConnector,
    OKXLiveConnector,
    SettingsStore,
)
from src.terminal.market_adapter import MarketAdapter

ROOT = Path(__file__).resolve().parents[1]


def test_okx_fractional_contracts_never_amplifies() -> None:
    """OKX 支持小数张时，严禁把 0.4 张（$200）或 0.02 张（$10）强行凑整放大成 1 张（$490）。"""
    btc_frac_spec = {"ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.1}
    assert OKXLiveConnector.compute_okx_contracts_str(200.0, 48_986.0, btc_frac_spec) == "0.4"
    assert OKXLiveConnector.compute_okx_contracts(200.0, 48_986.0, btc_frac_spec) == 0.4
    assert OKXLiveConnector.compute_okx_contracts_str(10.0, 48_986.0, btc_frac_spec) == "0.02"

    # 低于 minSz 必须严格抛错拦截
    with pytest.raises(ValueError, match="最小合约张数门槛"):
        OKXLiveConnector.compute_okx_contracts_str(1.0, 48_986.0, btc_frac_spec)

    # 整数张合约低于 1 张同样拦截，2 张精确返回 int(2)
    int_spec = {"ctVal": 0.01, "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.1}
    with pytest.raises(ValueError, match="最小合约张数门槛"):
        OKXLiveConnector.compute_okx_contracts_str(200.0, 48_986.0, int_spec)
    assert OKXLiveConnector.compute_okx_contracts(1000.0, 48_986.0, int_spec) == 2


def test_okx_live_attaches_native_tpsl_decimal_reverse_and_rejects_scode_error(tmp_path: Path) -> None:
    """OKX 实盘：原生附带 attachAlgoOrds、小数张反手精准 2x（0.4 -> 0.8）、拒单 sCode!=0 绝不假报成交。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "48986.0"})
        market.get_okx_instrument_spec = AsyncMock(  # type: ignore[method-assign]
            return_value={"ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.1}
        )
        settings = SettingsStore(path=tmp_path / "sec.json")
        settings.update({
            "trade_mode": "okx",
            "okx_api_key": "k",
            "okx_secret_key": "s",
            "okx_passphrase": "p",
            "okx_simulated": True,
        })
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p.json")
        coord.okx._last_account_snap = {
            "mode": "okx", "equity": 10_000.0, "available_balance": 9_000.0,
            "used_margin": 1_000.0, "unrealized_pnl": 0.0,
            "positions": [{"coin": "BTC", "side": "LONG", "qty": 0.4, "leverage": 10.0}],
        }
        coord.okx._ensure_leverage = AsyncMock()  # type: ignore[method-assign]

        sent_payloads: list[dict[str, Any]] = []

        class FakeResp:
            def __init__(self, body: dict[str, Any]) -> None:
                self._body = body

            def json(self) -> dict[str, Any]:
                return self._body

        async def fake_post(url: str, headers: dict[str, str], content: str) -> FakeResp:
            sent_payloads.append(json.loads(content))
            return FakeResp({"code": "0", "msg": "", "data": [{"ordId": "123", "sCode": "0", "sMsg": ""}]})

        coord.okx._client.post = fake_post  # type: ignore[method-assign]

        # 1) 实盘带 TP/SL 下 $200 多单：必须发 0.4 张 + attachAlgoOrds
        res = await coord.place_order({
            "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 200.0, "leverage": 10.0, "tp_pct": 4.0, "sl_pct": 2.0,
        })
        assert res["ok"] is True
        assert res["sz"] == "0.4"
        assert res["tpsl_attached"] is True
        p0 = sent_payloads[0]
        assert p0["sz"] == "0.4"
        assert "attachAlgoOrds" in p0 and len(p0["attachAlgoOrds"]) == 1
        algo = p0["attachAlgoOrds"][0]
        assert float(algo["tpTriggerPx"]) > 48_986.0
        assert float(algo["slTriggerPx"]) < 48_986.0
        assert algo["tpOrdPx"] == "-1" and algo["slOrdPx"] == "-1"

        # 2) 反手 0.4 张必须发 0.8 张，绝不放大成 2 张
        coord.okx.get_account_snapshot = AsyncMock(return_value=coord.okx._last_account_snap)  # type: ignore[method-assign]
        rev = await coord.reverse_position("okx", "BTC")
        assert rev["sz"] == "0.8"
        assert sent_payloads[1]["sz"] == "0.8"

        # 3) OKX 子回执 sCode != "0" 必须抛错，绝不假报成交
        async def fake_post_reject(url: str, headers: dict[str, str], content: str) -> FakeResp:
            return FakeResp({"code": "0", "msg": "", "data": [{"ordId": "", "sCode": "51008", "sMsg": "Insufficient balance"}]})

        coord.okx._client.post = fake_post_reject  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="51008"):
            await coord.place_order({
                "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 200.0, "leverage": 10.0,
            })
        await market.close()

    asyncio.run(_run())


def test_hyperliquid_live_rejects_error_status_and_places_native_tpsl(tmp_path: Path) -> None:
    """Hyperliquid 实盘：严格拦截 statuses[].error 拒单，并在主单通过后挂出原生 reduce_only TP/SL 触发单。"""
    # 静态校验器覆盖所有拒单形态
    with pytest.raises(ValueError, match="Insufficient margin"):
        HyperliquidLiveConnector._assert_hl_order_accepted({
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": [{"error": "Insufficient margin"}]}},
        })
    with pytest.raises(ValueError, match="失败"):
        HyperliquidLiveConnector._assert_hl_order_accepted({"status": "err", "response": "User not registered"})
    with pytest.raises(ValueError, match="无有效委托回执"):
        HyperliquidLiveConnector._assert_hl_order_accepted({"status": "ok", "response": {"data": {"statuses": []}}})

    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        market.get_market_detail = AsyncMock(return_value={"coin": "BTC", "price": 100_000.0, "sz_decimals": 4})  # type: ignore[method-assign]
        settings = SettingsStore(path=tmp_path / "sec_hl.json")
        settings.update({"trade_mode": "hyperliquid", "hl_wallet_address": "0x" + "1" * 40})
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_hl.json")
        coord.hl._last_account_snap = {"mode": "hyperliquid", "equity": 10_000.0, "positions": []}

        calls: list[tuple[str, Any]] = []

        class FakeHLExchange:
            def __init__(self, fail_main: bool = False) -> None:
                self.fail_main = fail_main

            def update_leverage(self, lev: int, coin: str, is_cross: bool = True) -> dict[str, Any]:
                return {"status": "ok"}

            def market_open(self, coin: str, is_buy: bool, sz: float, px: float | None = None, slippage: float = 0.01) -> dict[str, Any]:
                calls.append(("market_open", (coin, is_buy, sz)))
                if self.fail_main:
                    return {"status": "ok", "response": {"data": {"statuses": [{"error": "Order could not immediately match"}]}}}
                return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": str(sz)}}]}}}

            def order(self, coin: str, is_buy: bool, sz: float, limit_px: float, order_type: dict[str, Any], reduce_only: bool = False) -> dict[str, Any]:
                calls.append(("order", (coin, is_buy, sz, limit_px, order_type, reduce_only)))
                return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 99}}]}}}

        # 1) 拒单必须抛错，绝不静默返回 ok=True
        coord.hl._build_exchange = lambda: FakeHLExchange(fail_main=True)  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="Order could not immediately match"):
            await coord.place_order({
                "venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
            })
        assert len(calls) == 1  # 主单被拒后不得继续下发 TP/SL

        # 2) 主单成交后，必须原生下发 SL + TP 两条 reduce_only 触发单
        calls.clear()
        coord.hl._build_exchange = lambda: FakeHLExchange(fail_main=False)  # type: ignore[method-assign]
        res = await coord.place_order({
            "venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
        })
        assert res["ok"] is True
        assert res["tpsl_attached"] is True
        assert len(res["tpsl_orders"]) == 2
        trigger_calls = [c for c in calls if c[0] == "order"]
        assert len(trigger_calls) == 2
        assert all(c[1][5] is True for c in trigger_calls)  # reduce_only=True
        assert {c[1][4]["trigger"]["tpsl"] for c in trigger_calls} == {"sl", "tp"}
        await market.close()

    asyncio.run(_run())


def test_binance_perp_native_tpsl_and_spot_explicit_warning(tmp_path: Path) -> None:
    """Binance 永续实盘原生挂 STOP_MARKET/TAKE_PROFIT_MARKET；现货显式回传 OCO 提示不静默吞掉。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        market.get_binance_instrument_spec = AsyncMock(  # type: ignore[method-assign]
            return_value={"stepSize": 0.001, "minQty": 0.001, "tickSize": 0.1, "minNotional": 5.0}
        )
        settings = SettingsStore(path=tmp_path / "sec_bn.json")
        settings.update({"trade_mode": "binance_perp", "binance_api_key": "k", "binance_secret_key": "s"})
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_bn.json")
        coord.bn_perp._last_account_snap = {"mode": "binance_perp", "equity": 10_000.0, "positions": []}
        coord.bn_perp._ensure_leverage = AsyncMock()  # type: ignore[method-assign]

        bn_reqs: list[tuple[str, dict[str, Any]]] = []

        async def fake_bn_req(method: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
            bn_reqs.append((path, dict(params)))
            return {"orderId": len(bn_reqs), "status": "NEW"}

        coord.bn_perp._req = fake_bn_req  # type: ignore[method-assign]
        res = await coord.place_order({
            "venue": "binance_perp", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
        })
        assert res["ok"] is True and res["tpsl_attached"] is True
        types_sent = [p["type"] for _, p in bn_reqs]
        assert types_sent == ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"]
        assert bn_reqs[1][1]["reduceOnly"] == "true" and bn_reqs[2][1]["reduceOnly"] == "true"

        # 现货模式传入止损时，显式返回 tpsl_warning 提醒挂 OCO
        settings.update({"trade_mode": "binance_spot"})
        coord.bn_spot._last_account_snap = {"mode": "binance_spot", "equity": 10_000.0, "positions": []}
        coord.bn_spot._req = AsyncMock(return_value={"orderId": 77, "status": "FILLED"})  # type: ignore[method-assign]
        res_spot = await coord.place_order({
            "venue": "binance_spot", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 200.0, "sl_pct": 2.0,
        })
        assert res_spot["ok"] is True
        assert res_spot["tpsl_attached"] is False
        assert "OCO" in res_spot.get("tpsl_warning", "")
        await market.close()

    asyncio.run(_run())


def test_live_mode_blocks_paper_twap_and_enforces_daily_kill_switch(tmp_path: Path) -> None:
    """实盘模式严禁 TWAP 静默走模拟盘；实盘单日亏损触达阈值时必须拦截开新仓、放行减仓。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        market.get_okx_instrument_spec = AsyncMock(  # type: ignore[method-assign]
            return_value={"ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.1}
        )
        settings = SettingsStore(path=tmp_path / "sec_ks.json")
        settings.update({
            "trade_mode": "okx",
            "daily_max_loss_pct": 3.0,
            "okx_api_key": "k",
            "okx_secret_key": "s",
            "okx_passphrase": "p",
        })
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_ks.json")

        # 1) 实盘模式下 TWAP 必须立即报错拒绝，且不污染 paper.twap_tasks
        with pytest.raises(ValueError, match="暂不支持本地自动 TWAP"):
            await coord.start_twap({"venue": "okx", "coin": "BTC", "side": "BUY", "total_amount_usd": 1000.0})
        assert len(coord.paper.twap_tasks) == 0

        # 2) 实盘单日亏损熔断：日初 $10,000 跌到 $9,600 (-4% >= 3%)
        coord.okx._last_account_snap = {"mode": "okx", "equity": 10_000.0, "positions": []}
        coord._attach_live_risk_meta("okx", coord.okx._last_account_snap)
        coord.okx._last_account_snap = {"mode": "okx", "equity": 9_600.0, "positions": []}

        with pytest.raises(ValueError, match="单日最大亏损熔断"):
            await coord.place_order({
                "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
            })

        # 平仓 (reduce_only=True) 永不被熔断锁阻拦
        coord.okx.place_order = AsyncMock(return_value={"ok": True, "venue": "okx", "account": coord.okx._last_account_snap})  # type: ignore[method-assign]
        res_close = await coord.place_order({
            "venue": "okx", "coin": "BTC", "side": "SELL", "order_type": "MARKET",
            "amount_usd": 200.0, "leverage": 5.0, "reduce_only": True,
        })
        assert res_close["ok"] is True

        # 解锁今日熔断后恢复允许开仓
        coord.unlock_today_kill_switch()
        res_open = await coord.place_order({
            "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
        })
        assert res_open["ok"] is True
        await market.close()

    asyncio.run(_run())


def test_settings_store_does_not_silently_read_env_gemini_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认绝不静默读取环境变量或 ~/.env 中的 GEMINI_API_KEY，防未经授权消耗用户额度。"""
    monkeypatch.setenv("GEMINI_API_KEY", "sk-never-auto-consume")
    monkeypatch.delenv("FLASHTAPE_ENABLE_ENV_LLM", raising=False)

    store = SettingsStore(path=tmp_path / "clean_sec.json")
    assert store.data["llm_api_key"] == ""

    # 仅在用户显式启用 opt-in 开关时才允许导入
    monkeypatch.setenv("FLASHTAPE_ENABLE_ENV_LLM", "1")
    store_opt_in = SettingsStore(path=tmp_path / "optin_sec.json")
    assert store_opt_in.data["llm_api_key"] == "sk-never-auto-consume"


def test_same_origin_csrf_cswsh_and_login_bruteforce_lockout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """防恶意网页跨站访问本机服务（CSRF / CSWSH）+ 登录 IP 滑动窗口防爆破限流 + Cookie 安全属性。"""
    monkeypatch.delenv("FLASHTAPE_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("NEWSLIQUID_AUTH_PASSWORD", raising=False)

    sec_path = tmp_path / "sec_auth.json"
    app = create_app(
        start_background_tasks=False,
        settings_path=sec_path,
        paper_state_path=tmp_path / "paper_auth.json",
        alpha_db_path=tmp_path / "alpha_auth.db",
    )

    with TestClient(app) as client:
        # 1) 无密码状态下，恶意跨站网页 Origin / Sec-Fetch-Site 也必须被 403 拦截
        r_evil_get = client.get("/api/settings", headers={"Origin": "https://evil.example"})
        assert r_evil_get.status_code == 403

        r_evil_post = client.post(
            "/api/risk/unlock-today",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert r_evil_post.status_code == 403

        r_sec_fetch = client.get("/api/settings", headers={"Sec-Fetch-Site": "cross-site"})
        assert r_sec_fetch.status_code == 403

        # 同源 Origin 正常放行
        r_same = client.get("/api/settings", headers={"Origin": "http://testserver"})
        assert r_same.status_code == 200
        assert r_same.headers.get("x-frame-options") == "DENY"

        # WebSocket 跨站 Origin 必须被拒绝
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/stream", headers={"Origin": "https://evil.example"}):
                pass

        # 2) 开启密码锁后测试防爆破限流与 Cookie 安全属性
        app.state.settings.update({"auth_password": "StrongPassword!2026"})

        for i in range(4):
            r_bad = client.post(
                "/api/auth/login",
                json={"password": f"wrong-{i}"},
                headers={"CF-Connecting-IP": "203.0.113.9"},
            )
            assert r_bad.status_code == 401

        # 第 5 次错误触发锁定返回 429 + Retry-After
        r_lock = client.post(
            "/api/auth/login",
            json={"password": "wrong-4"},
            headers={"CF-Connecting-IP": "203.0.113.9"},
        )
        assert r_lock.status_code == 429
        assert int(r_lock.headers.get("retry-after", "0")) > 0

        # 锁定期间即使换正确密码也保持 429
        r_blocked = client.post(
            "/api/auth/login",
            json={"password": "StrongPassword!2026"},
            headers={"CF-Connecting-IP": "203.0.113.9"},
        )
        assert r_blocked.status_code == 429

        # 另一正常 IP 正确登录成功，并下发 HttpOnly + SameSite=strict + HTTPS Secure Cookie
        r_ok = client.post(
            "/api/auth/login",
            json={"password": "StrongPassword!2026"},
            headers={"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-Proto": "https"},
        )
        assert r_ok.status_code == 200
        set_cookie = r_ok.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=strict" in set_cookie
        assert "secure" in set_cookie


def test_frontend_theme_workshop_and_no_dual_chart_guard() -> None:
    """静态源码门禁：4 套皮肤（含亮白）与皮肤自定义工坊完整就位，废弃双联图彻底清除。"""
    html = (ROOT / "src" / "terminal" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "src" / "terminal" / "static" / "styles.css").read_text(encoding="utf-8")
    layout_js = (ROOT / "src" / "terminal" / "static" / "js" / "layout.js").read_text(encoding="utf-8")
    chart_js = (ROOT / "src" / "terminal" / "static" / "js" / "chart.js").read_text(encoding="utf-8")

    # 双联图彻底清除
    for forbidden in ("openV4DualImgBtn", "v4ImgModal", "双联图"):
        assert forbidden not in html

    # 亮白模式 + 4 套主题 + 自定义色盘 + 亚洲红涨绿跌 + K线同步换肤
    for token in ("themeBtn", "themeModal", "light-clean", "paper-warm", "midnight-cyan", "themeCustomAccent", "themeCustomBg", "themeCustomPanel", "liveModeBanner"):
        assert token in html
    for token in ('data-theme="light-clean"', 'data-theme="paper-warm"', 'data-theme="midnight-cyan"', 'data-cn-colors="1"'):
        assert token in css
    assert "bindThemeWorkshop" in layout_js
    assert "applyChartTheme" in chart_js
