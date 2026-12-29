"""安全加固、实盘执行精度/TP-SL/熔断/撤单/SFP拦截与皮肤无双联图全套回归测试。"""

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

    with pytest.raises(ValueError, match="最小合约张数门槛"):
        OKXLiveConnector.compute_okx_contracts_str(1.0, 48_986.0, btc_frac_spec)

    int_spec = {"ctVal": 0.01, "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.1}
    with pytest.raises(ValueError, match="最小合约张数门槛"):
        OKXLiveConnector.compute_okx_contracts_str(200.0, 48_986.0, int_spec)
    assert OKXLiveConnector.compute_okx_contracts(1000.0, 48_986.0, int_spec) == 2


def test_okx_live_attaches_native_tpsl_decimal_reverse_resting_and_rejects_scode_error(tmp_path: Path) -> None:
    """OKX 实盘：原生附带 attachAlgoOrds、小数张反手精准 2x（0.4 -> 0.8）、限价标记 is_resting、拒单 sCode!=0 绝不假报成交。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "48986.0"})
        market.get_market_detail = AsyncMock(return_value={"venue": "okx", "coin": "BTC", "price": 48986.0})  # type: ignore[method-assign]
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
        live_snap = {
            "mode": "okx", "equity": 10_000.0, "available_balance": 9_000.0,
            "used_margin": 1_000.0, "unrealized_pnl": 0.0,
            "positions": [{"coin": "BTC", "side": "LONG", "qty": 0.4, "leverage": 10.0}],
        }
        coord.okx._last_account_snap = live_snap
        coord.okx.get_account_snapshot = AsyncMock(return_value=live_snap)  # type: ignore[method-assign]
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
        assert res["ok"] is True and res["is_resting"] is False
        assert res["sz"] == "0.4" and res["tpsl_attached"] is True
        p0 = sent_payloads[0]
        assert p0["sz"] == "0.4"
        assert "attachAlgoOrds" in p0 and len(p0["attachAlgoOrds"]) == 1
        algo = p0["attachAlgoOrds"][0]
        assert float(algo["tpTriggerPx"]) > 48_986.0
        assert float(algo["slTriggerPx"]) < 48_986.0

        # 2) OKX 限价单明确标 is_resting=True（前端不误报“成交”）
        res_lim = await coord.place_order({
            "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "LIMIT",
            "limit_price": 47_000.0, "amount_usd": 200.0, "leverage": 10.0, "sl_pct": 2.0,
        })
        assert res_lim["is_resting"] is True and res_lim["order_status"] == "RESTING"
        assert res_lim["tpsl_attached"] is True

        # 3) 反手 0.4 张必须发 0.8 张，绝不放大成 2 张
        rev = await coord.reverse_position("okx", "BTC")
        assert rev["sz"] == "0.8"
        assert sent_payloads[2]["sz"] == "0.8"

        # 4) OKX 子回执 sCode != "0" 必须抛错，绝不假报成交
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


def test_hyperliquid_live_rejects_error_limit_resting_no_premature_sl_and_cancels_on_close(tmp_path: Path) -> None:
    """Hyperliquid 实盘：拒单报错、市价挂原生 TP/SL、限价挂单标 is_resting 且不预发 reduce_only 止损、全平/反手自动撤旧保护单。"""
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
        hl_snap = {"mode": "hyperliquid", "equity": 10_000.0, "positions": [{"coin": "BTC", "side": "LONG", "qty": 0.005, "leverage": 5.0}]}
        coord.hl._last_account_snap = hl_snap
        coord.hl.get_account_snapshot = AsyncMock(return_value=hl_snap)  # type: ignore[method-assign]

        calls: list[tuple[str, Any]] = []

        class FakeHLInfo:
            def frontend_open_orders(self, addr: str, dex: str = "") -> list[dict[str, Any]]:
                return [
                    {"coin": "BTC", "oid": 701, "reduceOnly": True, "isTrigger": True},
                    {"coin": "BTC", "oid": 702, "reduceOnly": True, "isTrigger": True},
                    {"coin": "ETH", "oid": 999, "reduceOnly": True, "isTrigger": True},
                ]

        class FakeHLExchange:
            def __init__(self, fail_main: bool = False) -> None:
                self.fail_main = fail_main
                self.info = FakeHLInfo()

            def update_leverage(self, lev: int, coin: str, is_cross: bool = True) -> dict[str, Any]:
                return {"status": "ok"}

            def market_open(self, coin: str, is_buy: bool, sz: float, px: float | None = None, slippage: float = 0.01) -> dict[str, Any]:
                calls.append(("market_open", (coin, is_buy, sz)))
                if self.fail_main:
                    return {"status": "ok", "response": {"data": {"statuses": [{"error": "Order could not immediately match"}]}}}
                return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": str(sz)}}]}}}

            def market_close(self, coin: str, sz: float | None = None) -> dict[str, Any]:
                calls.append(("market_close", (coin, sz)))
                return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.005"}}]}}}

            def order(self, coin: str, is_buy: bool, sz: float, limit_px: float, order_type: dict[str, Any], reduce_only: bool = False) -> dict[str, Any]:
                calls.append(("order", (coin, is_buy, sz, limit_px, order_type, reduce_only)))
                return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 99}}]}}}

            def cancel(self, coin: str, oid: int) -> dict[str, Any]:
                calls.append(("cancel", (coin, oid)))
                return {"status": "ok"}

        # 1) 拒单抛错且不发 TP/SL
        coord.hl._build_exchange = lambda: FakeHLExchange(fail_main=True)  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="Order could not immediately match"):
            await coord.place_order({
                "venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
            })
        assert len(calls) == 1

        # 2) 市价成交后，原生下发 SL + TP 两条 reduce_only 触发单
        calls.clear()
        coord.hl._build_exchange = lambda: FakeHLExchange(fail_main=False)  # type: ignore[method-assign]
        res = await coord.place_order({
            "venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
        })
        assert res["ok"] is True and res["is_resting"] is False and res["tpsl_attached"] is True
        trigger_calls = [c for c in calls if c[0] == "order"]
        assert len(trigger_calls) == 2
        assert {c[1][4]["trigger"]["tpsl"] for c in trigger_calls} == {"sl", "tp"}

        # 3) 限价单 resting 未成交：标 is_resting=True，且绝不提前发必然被拒的独立 reduce_only 止损单
        calls.clear()
        res_lim = await coord.place_order({
            "venue": "hyperliquid", "coin": "BTC", "side": "BUY", "order_type": "LIMIT",
            "limit_price": 95_000.0, "amount_usd": 500.0, "leverage": 5.0, "sl_pct": 2.0,
        })
        assert res_lim["is_resting"] is True and res_lim["order_status"] == "RESTING"
        assert res_lim["tpsl_attached"] is False and "尚未成交" in res_lim.get("tpsl_warning", "")
        assert len([c for c in calls if c[0] == "order"]) == 1  # 只有限价主单，没预发止损单

        # 4) 全平后自动撤掉 BTC 的旧保护单 701/702（不误撤 ETH 的 999）
        calls.clear()
        res_close = await coord.close_position("hyperliquid", "BTC", pct=100.0)
        assert res_close["cancelled_protection_orders"] == 2
        cancelled_oids = [c[1] for c in calls if c[0] == "cancel"]
        assert cancelled_oids == [("BTC", 701), ("BTC", 702)]
        await market.close()

    asyncio.run(_run())


def test_binance_perp_uses_algo_order_cancels_on_close_and_skips_sl_when_limit_resting(tmp_path: Path) -> None:
    """Binance 永续：TP/SL 必须走新接口 /fapi/v1/algoOrder (algoType=CONDITIONAL + triggerPrice)；限价挂单不预发止损；全平自动撤 algoOpenOrders。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        market.get_binance_instrument_spec = AsyncMock(  # type: ignore[method-assign]
            return_value={"stepSize": 0.001, "minQty": 0.001, "tickSize": 0.1, "minNotional": 5.0}
        )
        settings = SettingsStore(path=tmp_path / "sec_bn.json")
        settings.update({"trade_mode": "binance_perp", "binance_api_key": "k", "binance_secret_key": "s"})
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_bn.json")
        bn_snap = {"mode": "binance_perp", "equity": 10_000.0, "positions": [{"coin": "BTC", "side": "LONG", "qty": 0.005, "leverage": 5.0}]}
        coord.bn_perp._last_account_snap = bn_snap
        coord.bn_perp.get_account_snapshot = AsyncMock(return_value=bn_snap)  # type: ignore[method-assign]
        coord.bn_perp._ensure_leverage = AsyncMock()  # type: ignore[method-assign]

        bn_reqs: list[tuple[str, str, dict[str, Any]]] = []

        async def fake_bn_req(method: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
            bn_reqs.append((method, path, dict(params)))
            return {"orderId": len(bn_reqs), "status": "NEW"}

        coord.bn_perp._req = fake_bn_req  # type: ignore[method-assign]

        # 1) 市价单 + TP/SL：止损/止盈必须走 POST /fapi/v1/algoOrder 且传 algoType=CONDITIONAL + triggerPrice
        res = await coord.place_order({
            "venue": "binance_perp", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 500.0, "leverage": 5.0, "tp_pct": 4.0, "sl_pct": 2.0,
        })
        assert res["ok"] is True and res["tpsl_attached"] is True and res["is_resting"] is False
        assert [(m, p) for m, p, _ in bn_reqs] == [
            ("POST", "/fapi/v1/order"),
            ("POST", "/fapi/v1/algoOrder"),
            ("POST", "/fapi/v1/algoOrder"),
        ]
        for _, _, params in bn_reqs[1:]:
            assert params["algoType"] == "CONDITIONAL"
            assert "triggerPrice" in params and "stopPrice" not in params
            assert params["reduceOnly"] == "true"

        # 2) 限价挂单（status=NEW 未成交）：标 is_resting=True 且绝不提前发独立 reduceOnly 止损单
        bn_reqs.clear()
        res_lim = await coord.place_order({
            "venue": "binance_perp", "coin": "BTC", "side": "BUY", "order_type": "LIMIT",
            "limit_price": 95_000.0, "amount_usd": 500.0, "leverage": 5.0, "sl_pct": 2.0,
        })
        assert res_lim["is_resting"] is True and res_lim["tpsl_attached"] is False
        assert "尚未成交" in res_lim.get("tpsl_warning", "")
        assert len(bn_reqs) == 1 and bn_reqs[0][1] == "/fapi/v1/order"

        # 3) 全平后自动调 DELETE /fapi/v1/algoOpenOrders 与 DELETE /fapi/v1/allOpenOrders 清理旧保护单
        bn_reqs.clear()
        await coord.close_position("binance_perp", "BTC", pct=100.0)
        assert ("DELETE", "/fapi/v1/algoOpenOrders") in [(m, p) for m, p, _ in bn_reqs]
        assert ("DELETE", "/fapi/v1/allOpenOrders") in [(m, p) for m, p, _ in bn_reqs]

        # 4) 现货传入止损显式提示 OCO
        settings.update({"trade_mode": "binance_spot"})
        spot_snap = {"mode": "binance_spot", "equity": 10_000.0, "positions": []}
        coord.bn_spot._last_account_snap = spot_snap
        coord.bn_spot.get_account_snapshot = AsyncMock(return_value=spot_snap)  # type: ignore[method-assign]
        coord.bn_spot._req = AsyncMock(return_value={"orderId": 77, "status": "FILLED"})  # type: ignore[method-assign]
        res_spot = await coord.place_order({
            "venue": "binance_spot", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 200.0, "sl_pct": 2.0,
        })
        assert res_spot["ok"] is True and res_spot["tpsl_attached"] is False
        assert "OCO" in res_spot.get("tpsl_warning", "")
        await market.close()

    asyncio.run(_run())


def test_live_mode_blocks_sfp_fade_and_paper_twap(tmp_path: Path) -> None:
    """实盘模式严禁 SFP_FADE 误按市价立即成交，严禁 TWAP 走模拟盘。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        settings = SettingsStore(path=tmp_path / "sec_sfp.json")
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_sfp.json")

        for mode in ("okx", "hyperliquid", "binance_perp", "binance_spot"):
            settings.update({"trade_mode": mode})
            with pytest.raises(ValueError, match="SFP 反杀"):
                await coord.place_order({
                    "venue": mode, "coin": "BTC", "side": "BUY", "order_type": "SFP_FADE",
                    "amount_usd": 200.0, "leverage": 5.0,
                })
            with pytest.raises(ValueError, match="不支持委托类型"):
                await coord.place_order({
                    "venue": mode, "coin": "BTC", "side": "BUY", "order_type": "UNKNOWN_ORDER_TYPE",
                    "amount_usd": 200.0, "leverage": 5.0,
                })
            with pytest.raises(ValueError, match="暂不支持本地自动 TWAP"):
                await coord.start_twap({"venue": mode, "coin": "BTC", "side": "BUY", "total_amount_usd": 1000.0})
        assert len(coord.paper.twap_tasks) == 0
        await market.close()

    asyncio.run(_run())


def test_live_kill_switch_realtime_refresh_restart_persistence_reverse_and_fail_closed(tmp_path: Path) -> None:
    """实盘单日熔断四大漏洞回归：实时拉余额防缓存漏拦 + 一键反手必拦 + 重启持久化日初锚点 + 读不到余额 Fail-Closed。"""
    async def _run() -> None:
        market = MarketAdapter()
        market.price_ring.ingest_mids({"BTC": "100000.0"})
        settings = SettingsStore(path=tmp_path / "sec_ks.json")
        settings.update({
            "trade_mode": "okx",
            "daily_max_loss_pct": 3.0,
            "okx_api_key": "k", "okx_secret_key": "s", "okx_passphrase": "p",
        })
        paper_path = tmp_path / "p_ks.json"
        coord = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=paper_path)

        # 1) 初始锚点 $10,000 落盘持久化
        coord.okx.get_account_snapshot = AsyncMock(return_value={"mode": "okx", "equity": 10_000.0, "positions": []})  # type: ignore[method-assign]
        await coord.get_account_snapshot()

        # 2) 即使缓存 _last_account_snap 还停留在旧的 $10,000，但交易所实时净值已止损跌至 $9,600 (-4%) -> 必须立刻拦截开仓与反手！
        coord.okx._last_account_snap = {"mode": "okx", "equity": 10_000.0, "positions": []}
        coord.okx.get_account_snapshot = AsyncMock(return_value={"mode": "okx", "equity": 9_600.0, "positions": [{"coin": "BTC", "side": "LONG", "qty": 0.4, "leverage": 5.0}]})  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="单日最大亏损熔断"):
            await coord.place_order({
                "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
            })

        with pytest.raises(ValueError, match="单日最大亏损熔断"):
            await coord.reverse_position("okx", "BTC")

        # 3) 模拟进程重启（新建全新 ExecutionCoordinator 实例）：余额仍为 $9,600，绝不能以 $9,600 重新起算！
        coord_restarted = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=paper_path)
        coord_restarted.okx.get_account_snapshot = AsyncMock(return_value={"mode": "okx", "equity": 9_600.0, "positions": []})  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="单日最大亏损熔断"):
            await coord_restarted.place_order({
                "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
            })

        # 4) 读不到交易所余额时必须 Fail-Closed 拦截开新仓（绝不放行），但 reduce_only 平仓仍放行
        coord_fail = ExecutionCoordinator(market_adapter=market, settings=settings, paper_state_path=tmp_path / "p_fc.json")
        coord_fail.okx.get_account_snapshot = AsyncMock(side_effect=RuntimeError("exchange timeout"))  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="Fail-Closed"):
            await coord_fail.place_order({
                "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
                "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
            })

        coord_fail.okx.place_order = AsyncMock(return_value={"ok": True, "venue": "okx", "account": {"equity": 9600.0}})  # type: ignore[method-assign]
        res_close = await coord_fail.place_order({
            "venue": "okx", "coin": "BTC", "side": "SELL", "order_type": "MARKET",
            "amount_usd": 200.0, "leverage": 5.0, "reduce_only": True,
        })
        assert res_close["ok"] is True

        # 5) 解锁今日熔断并持久化，重启后仍保持已解锁
        coord_restarted.unlock_today_kill_switch()
        coord_restarted.okx.place_order = AsyncMock(return_value={"ok": True, "venue": "okx", "account": {"equity": 9600.0}})  # type: ignore[method-assign]
        res_open = await coord_restarted.place_order({
            "venue": "okx", "coin": "BTC", "side": "BUY", "order_type": "MARKET",
            "amount_usd": 200.0, "leverage": 5.0, "reduce_only": False,
        })
        assert res_open["ok"] is True
        await market.close()

    asyncio.run(_run())


def test_settings_store_env_password_names_and_no_silent_gemini_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """密码环境变量 FLASHTAPE_AUTH_PASSWORD 与 TERMINAL_PASSWORD 均生效；默认绝不静默读 GEMINI_API_KEY。"""
    monkeypatch.setenv("GEMINI_API_KEY", "sk-never-auto-consume")
    monkeypatch.delenv("FLASHTAPE_ENABLE_ENV_LLM", raising=False)
    monkeypatch.delenv("FLASHTAPE_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("TERMINAL_PASSWORD", raising=False)

    store = SettingsStore(path=tmp_path / "clean_sec.json")
    assert store.data["llm_api_key"] == ""
    assert store.effective_password() == ""

    # FLASHTAPE_AUTH_PASSWORD 必须真实生效（与启动告警文案完全一致）
    monkeypatch.setenv("FLASHTAPE_AUTH_PASSWORD", "EnvPass#1")
    assert store.effective_password() == "EnvPass#1"

    # 回退兼容 TERMINAL_PASSWORD
    monkeypatch.delenv("FLASHTAPE_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("TERMINAL_PASSWORD", "LegacyPass#2")
    assert store.effective_password() == "LegacyPass#2"

    # 仅显式 opt-in 才读 GEMINI_API_KEY
    monkeypatch.setenv("FLASHTAPE_ENABLE_ENV_LLM", "1")
    store_opt_in = SettingsStore(path=tmp_path / "optin_sec.json")
    assert store_opt_in.data["llm_api_key"] == "sk-never-auto-consume"


def test_dns_rebinding_host_allowlist_csrf_and_header_password_bruteforce_lockout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Host 白名单防 DNS Rebinding + 同源防 CSRF/CSWSH + 登录与 X-Terminal-Password 请求头统一限流锁。"""
    monkeypatch.delenv("FLASHTAPE_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("TERMINAL_PASSWORD", raising=False)
    monkeypatch.delenv("FLASHTAPE_ALLOWED_HOSTS", raising=False)

    sec_path = tmp_path / "sec_auth.json"
    app = create_app(
        start_background_tasks=False,
        settings_path=sec_path,
        paper_state_path=tmp_path / "paper_auth.json",
        alpha_db_path=tmp_path / "alpha_auth.db",
    )

    with TestClient(app) as client:
        # 1) DNS Rebinding 攻击：攻击者域名解析到 127.0.0.1，即便 Origin == Host，无密码状态下必须被 Host 白名单 403 拦截
        r_rebind = client.get(
            "/api/settings",
            headers={"Host": "evil-rebind.example:8787", "Origin": "http://evil-rebind.example:8787"},
        )
        assert r_rebind.status_code == 403

        r_rebind_page = client.get("/trade", headers={"Host": "evil-rebind.example:8787"})
        assert r_rebind_page.status_code == 403

        # 无密码状态下连 trycloudflare.com 也拦截，必须开密码或显式配置白名单
        r_cf_no_pw = client.get("/api/settings", headers={"Host": "demo.trycloudflare.com"})
        assert r_cf_no_pw.status_code == 403

        # 常规跨站 Origin / Sec-Fetch-Site 拦截
        assert client.get("/api/settings", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post("/api/risk/unlock-today", headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get("/api/settings", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403

        # 本机合法 Host + 同源 Origin 正常放行
        r_same = client.get("/api/settings", headers={"Host": "127.0.0.1:8787", "Origin": "http://127.0.0.1:8787"})
        assert r_same.status_code == 200
        assert r_same.headers.get("x-frame-options") == "DENY"

        # 显式 FLASHTAPE_ALLOWED_HOSTS 白名单生效
        monkeypatch.setenv("FLASHTAPE_ALLOWED_HOSTS", "trade.custom.local")
        assert client.get("/api/settings", headers={"Host": "trade.custom.local", "Origin": "https://trade.custom.local"}).status_code == 200
        monkeypatch.delenv("FLASHTAPE_ALLOWED_HOSTS", raising=False)

        # WebSocket 跨站 / DNS Rebinding 拒绝
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/stream", headers={"Host": "evil-rebind.example", "Origin": "http://evil-rebind.example"}):
                pass

        # 2) 开启密码锁后：允许 trycloudflare.com 进入鉴权，且 X-Terminal-Password 请求头与 /api/auth/login 共享防爆破锁
        app.state.settings.update({"auth_password": "StrongPassword!2026"})

        # 开启密码后，trycloudflare.com 不带密码返回 401（不再是 403 Host 拒，但受密码锁保护）
        assert client.get("/api/settings", headers={"Host": "demo.trycloudflare.com"}).status_code == 401
        # 陌生域名仍 403 拒
        assert client.get("/api/settings", headers={"Host": "evil.example"}).status_code == 403

        # 用 X-Terminal-Password 请求头暴力猜密码 5 次 -> 第 5 次必须触发 429 锁定！
        for i in range(4):
            r_hdr_bad = client.get(
                "/api/settings",
                headers={"X-Terminal-Password": f"guess-{i}", "CF-Connecting-IP": "198.51.100.44"},
            )
            assert r_hdr_bad.status_code == 401

        r_hdr_lock = client.get(
            "/api/settings",
            headers={"X-Terminal-Password": "guess-4", "CF-Connecting-IP": "198.51.100.44"},
        )
        assert r_hdr_lock.status_code == 429
        assert int(r_hdr_lock.headers.get("retry-after", "0")) > 0

        # 锁定期间即使换正确密码头（或切到 /api/auth/login 或 /api/auth/status）也全部 429 拒绝！
        assert client.get(
            "/api/settings",
            headers={"X-Terminal-Password": "StrongPassword!2026", "CF-Connecting-IP": "198.51.100.44"},
        ).status_code == 429
        assert client.post(
            "/api/auth/login",
            json={"password": "StrongPassword!2026"},
            headers={"CF-Connecting-IP": "198.51.100.44"},
        ).status_code == 429

        # 另一正常 IP 正确登录成功并获得 HttpOnly + SameSite=strict + HTTPS Secure Cookie
        r_ok = client.post(
            "/api/auth/login",
            json={"password": "StrongPassword!2026"},
            headers={"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-Proto": "https"},
        )
        assert r_ok.status_code == 200
        set_cookie = r_ok.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie and "samesite=strict" in set_cookie and "secure" in set_cookie


def test_frontend_theme_workshop_live_sfp_guard_and_no_dual_chart_guard() -> None:
    """静态源码门禁：4 套皮肤、实盘禁 SFP/TWAP、限价单 is_resting 文案、全量传递依赖锁、无双联图。"""
    html = (ROOT / "src" / "terminal" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "src" / "terminal" / "static" / "styles.css").read_text(encoding="utf-8")
    order_js = (ROOT / "src" / "terminal" / "static" / "js" / "order.js").read_text(encoding="utf-8")
    layout_js = (ROOT / "src" / "terminal" / "static" / "js" / "layout.js").read_text(encoding="utf-8")
    chart_js = (ROOT / "src" / "terminal" / "static" / "js" / "chart.js").read_text(encoding="utf-8")

    for forbidden in ("openV4DualImgBtn", "v4ImgModal", "双联图"):
        assert forbidden not in html

    for token in ("themeBtn", "themeModal", "light-clean", "paper-warm", "midnight-cyan", "themeCustomAccent", "liveModeBanner"):
        assert token in html
    for token in ('data-theme="light-clean"', 'data-theme="paper-warm"', 'data-theme="midnight-cyan"', 'data-cn-colors="1"'):
        assert token in css
    assert "SFP_FADE" in order_js and "is_resting" in order_js and "限价单已挂出等待成交" in order_js
    assert "bindThemeWorkshop" in layout_js and "applyChartTheme" in chart_js
    assert (ROOT / "requirements-terminal.lock").exists()
