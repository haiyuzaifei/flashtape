"""交易执行引擎 V2：
- Paper 高保真模拟实盘（手续费、限价撮合、TP/SL 自动触发、一键反手、TWAP 拆单）
- 云端 24h 自动「浮盈满 1R 推保本 + 1.8R 追踪止盈」管家
- 单日最大亏损熔断锁（Kill Switch，永不拦截 reduce_only 平仓）
- 个人新闻打板复盘统计（胜率 / 盈亏因子 / 新闻单 vs 纯盘面单 / 事件标签战绩）
- OKX V5 签名实盘/模拟盘 与 Hyperliquid 链上非托管实盘（含完整平仓/反手闭环）

安全原则：
- 所有密钥仅保存在本机 `data/terminal_secrets.json`（权限 0600），已被 .gitignore 排除，永不回传明文。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlencode

import httpx

from src.terminal.market_adapter import MarketAdapter, analyze_orderbook_toxicity

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_PAPER_STATE_PATH = ROOT_DIR / "data" / "terminal_paper_state.json"
DEFAULT_SECRETS_PATH = ROOT_DIR / "data" / "terminal_secrets.json"

TAKER_FEE_RATE = 0.00035  # 0.035%
MAKER_FEE_RATE = 0.00010  # 0.010% (Post-Only 首回调潜伏单低费率)
DEFAULT_QUICK_AMOUNTS = [200, 500, 1000, 2500]

try:
    from eth_account import Account as EthAccount  # type: ignore[import-untyped]
    from hyperliquid.exchange import Exchange as HLExchange  # type: ignore[import-untyped]
    from hyperliquid.utils import constants as hl_constants  # type: ignore[import-untyped]

    HL_SDK_AVAILABLE = True
except Exception:
    EthAccount = None
    HLExchange = None
    hl_constants = None
    HL_SDK_AVAILABLE = False


def calculate_risk_position(
    equity: float,
    risk_pct: float,
    entry_price: float,
    stop_loss_price: float,
    max_leverage: float = 10.0,
) -> dict[str, Any]:
    """以损定仓纯函数（复用本项目核心风控纪律：单笔风险默认 1% R）。"""
    eq = float(equity)
    rp = float(risk_pct)
    entry = float(entry_price)
    sl = float(stop_loss_price)
    max_lev = max(1.0, float(max_leverage))

    if eq <= 0 or rp <= 0 or entry <= 0 or sl <= 0:
        raise ValueError("权益、风险比例、入场价与止损价必须大于 0")
    sl_dist = abs(entry - sl)
    if sl_dist <= 1e-12:
        raise ValueError("止损价不能等于入场价")

    sl_pct = sl_dist / entry
    risk_usd = eq * (rp / 100.0)
    raw_notional = risk_usd / sl_pct
    max_notional = eq * max_lev
    capped = raw_notional > max_notional
    notional_usd = min(raw_notional, max_notional)
    qty = notional_usd / entry
    eff_lev = notional_usd / eq
    direction: Literal["LONG", "SHORT"] = "LONG" if sl < entry else "SHORT"

    return {
        "direction": direction,
        "equity": round(eq, 2),
        "risk_pct": round(rp, 3),
        "risk_usd": round(risk_usd, 2),
        "entry_price": entry,
        "stop_loss_price": sl,
        "sl_distance_pct": round(sl_pct * 100.0, 3),
        "notional_usd": round(notional_usd, 2),
        "qty": round(qty, 6),
        "effective_leverage": round(eff_lev, 2),
        "capped_by_max_leverage": capped,
        "max_leverage": max_lev,
    }


def round_sigfigs(val: float, sigfigs: int = 6) -> float:
    """保留指定有效数字（消除 PEPE=$0.00000842 被 round(px, 6) 截断产生 5.2% 畸变）。"""
    try:
        x = float(val)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(x) or x == 0.0:
        return 0.0
    exp = math.floor(math.log10(abs(x)))
    dec = max(0, int(sigfigs) - 1 - exp)
    return round(x, dec)


def quantize_hl_price(
    px: float,
    sz_decimals: int,
    round_mode: str = "nearest",
    is_buy: bool | None = None,
) -> float:
    """严格遵循 Hyperliquid 永续价格规则：最多 5 位有效数字且小数位 <= max(0, 6 - sz_decimals)。"""
    val = float(px)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("Hyperliquid 委托价格必须为正有限数")
    max_dec = max(0, 6 - int(sz_decimals))
    mode = round_mode.lower()
    if mode == "nearest" and is_buy is not None:
        # 买单保护默认向下规避越界；卖单默认向上
        mode = "down" if is_buy else "up"
    rm = ROUND_FLOOR if mode == "down" else (ROUND_CEILING if mode == "up" else ROUND_HALF_UP)

    d_val = Decimal(str(val))
    if d_val >= Decimal("100000"):
        q = d_val.quantize(Decimal("1"), rounding=rm)
        return float(q)
    exp = math.floor(math.log10(val))
    sig_dec = 4 - exp  # 使小数末位恰好对应第 5 位有效数字
    eff_dec = min(max_dec, sig_dec)
    if eff_dec <= 0:
        step = Decimal(10) ** (-eff_dec)
        q = (d_val / step).to_integral_value(rounding=rm) * step
        return float(q)
    quant = Decimal(1).scaleb(-eff_dec)
    q = d_val.quantize(quant, rounding=rm)
    if q <= 0:
        q = quant
    # 防止四舍五入进位导致 99.999 -> 100.00 多出 1 位有效数字或尾数
    return float(q)


def quantize_okx_price(px: float, tick_sz: float, round_mode: str = "nearest") -> str:
    """使用 Decimal 精确量化为 OKX tickSz 整数倍，并输出无科学计数法的纯十进制字符串。"""
    val = float(px)
    ts = float(tick_sz)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("OKX 委托价格必须为正有限数")
    if not math.isfinite(ts) or ts <= 0.0:
        ts = 0.01
    rm = ROUND_FLOOR if round_mode == "down" else (ROUND_CEILING if round_mode == "up" else ROUND_HALF_UP)
    d_val = Decimal(str(val))
    d_tick = Decimal(str(ts)).normalize()
    steps = (d_val / d_tick).to_integral_value(rounding=rm)
    if steps <= 0:
        steps = Decimal("1")
    out = (steps * d_tick).normalize()
    # 避免 1E+2 科学计数法
    txt = format(out, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def quantize_binance_qty(
    amount_usd: float,
    price: float,
    spec: dict[str, float],
    *,
    qty_override: float | None = None,
    enforce_min_notional: bool = True,
) -> str:
    """严格按 Binance LOT_SIZE(stepSize/minQty) 与 MIN_NOTIONAL 量化数量，严禁低于门槛时隐性放大仓位！"""
    px = float(price)
    if not math.isfinite(px) or px <= 0.0:
        raise ValueError("无效的 Binance 成交价格")
    step_sz = float(spec.get("stepSize") or 0.001)
    min_qty = float(spec.get("minQty") or step_sz)
    min_ntl = float(spec.get("minNotional") or 5.0)
    raw_qty = float(qty_override) if (qty_override is not None and qty_override > 0) else (float(amount_usd) / px)
    d_qty = Decimal(str(raw_qty))
    d_step = Decimal(str(step_sz if step_sz > 0 else 0.001)).normalize()
    steps = (d_qty / d_step).to_integral_value(rounding=ROUND_FLOOR)
    q_dec = (steps * d_step).normalize()
    q_flt = float(q_dec)
    if q_flt < min_qty - 1e-12 or q_flt <= 0.0:
        min_req_usd = max(min_ntl, min_qty * px)
        raise ValueError(
            f"下单数量过小（低于 Binance minQty={min_qty:g}，约需 >= ${min_req_usd:.2f}），已拦截防隐性超额开仓"
        )
    if enforce_min_notional and (q_flt * px < min_ntl - 1e-6):
        raise ValueError(
            f"下单名义金额 ${q_flt * px:.2f} 低于 Binance 最小门槛 ${min_ntl:.2f}，已拦截"
        )
    txt = format(q_dec, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def quantize_binance_price(px: float, tick_sz: float, round_mode: str = "nearest") -> str:
    """使用 Decimal 按 Binance PRICE_FILTER.tickSize 量化价格并输出无科学计数法字符串。"""
    return quantize_okx_price(px, tick_sz, round_mode=round_mode)


def _format_decimal_plain(d: Decimal) -> str:
    """将 Decimal 输出为无科学计数法、去尾部无效 0 的十进制字符串。"""
    txt = format(d.normalize(), "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


LIVE_SUPPORTED_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "PROTECTED_IOC", "PULLBACK_MAKER"})


def _assert_live_order_type(order_type: str) -> str:
    """严格校验实盘委托类型白名单，杜绝 SFP_FADE 等 Paper 策略条件单误落入市价立即成交。"""
    ot = str(order_type or "").upper().strip()
    if ot == "SFP_FADE":
        raise ValueError(
            "「SFP 反杀」条件触发单目前仅在 Paper 模拟盘支持，实盘已强制拦截以防误按市价立即成交；"
            "请改用 市价 / 保护IOC / 限价 / 回调Maker"
        )
    if ot not in LIVE_SUPPORTED_ORDER_TYPES:
        raise ValueError(
            f"实盘模式不支持委托类型「{ot or 'EMPTY'}」（仅支持 MARKET / LIMIT / PROTECTED_IOC / PULLBACK_MAKER）"
        )
    return ot


def _resolve_tpsl_prices(
    side: str,
    ref_price: float,
    tp_pct: float | None = None,
    sl_pct: float | None = None,
    tp_price: float | None = None,
    sl_price: float | None = None,
) -> tuple[float | None, float | None]:
    """根据方向与参考入场价计算并校验止盈/止损触发价（供实盘原生 TP/SL 下发使用）。"""
    px = float(ref_price)
    if not math.isfinite(px) or px <= 0:
        return None, None
    is_buy = str(side or "BUY").upper() == "BUY"
    eff_tp: float | None = None
    eff_sl: float | None = None
    if tp_price is not None and float(tp_price) > 0:
        eff_tp = float(tp_price)
    elif tp_pct is not None and float(tp_pct) > 0:
        eff_tp = px * (1.0 + float(tp_pct) / 100.0) if is_buy else px * (1.0 - float(tp_pct) / 100.0)

    if sl_price is not None and float(sl_price) > 0:
        eff_sl = float(sl_price)
    elif sl_pct is not None and float(sl_pct) > 0:
        eff_sl = px * (1.0 - float(sl_pct) / 100.0) if is_buy else px * (1.0 + float(sl_pct) / 100.0)

    if eff_tp is not None:
        if is_buy and eff_tp <= px:
            raise ValueError(f"多单止盈价 ({eff_tp:g}) 必须高于参考入场价 ({px:g})")
        if (not is_buy) and (eff_tp <= 0 or eff_tp >= px):
            raise ValueError(f"空单止盈价 ({eff_tp:g}) 必须低于参考入场价 ({px:g}) 且大于 0")
    if eff_sl is not None:
        if is_buy and (eff_sl <= 0 or eff_sl >= px):
            raise ValueError(f"多单止损价 ({eff_sl:g}) 必须低于参考入场价 ({px:g}) 且大于 0")
        if (not is_buy) and eff_sl <= px:
            raise ValueError(f"空单止损价 ({eff_sl:g}) 必须高于参考入场价 ({px:g})")
    return eff_tp, eff_sl


def _estimate_liq_price(side: str, entry: float, leverage: float) -> float:
    lev = max(1.0, float(leverage))
    if side == "LONG":
        return max(0.0, entry * (1.0 - 0.9 / lev))
    return entry * (1.0 + 0.9 / lev)


def _pos_key(venue: str, coin: str) -> str:
    return f"{venue.lower()}:{coin.upper()}"


def _utc_today_str(ts_ms: int | None = None) -> str:
    dt = datetime.fromtimestamp((ts_ms / 1000.0) if ts_ms is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


def _read_gemini_key_from_dotenv() -> str:
    """静默从环境变量或 ~/.env、项目 .env 读取 GEMINI_API_KEY（绝不打印明文）。"""
    env_val = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_val:
        return env_val
    for candidate in (Path.home() / ".env", ROOT_DIR / ".env"):
        if not candidate.exists():
            continue
        try:
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith("export "):
                    s = s[7:].strip()
                if s.startswith("GEMINI_API_KEY="):
                    val = s.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            continue
    return ""


class SettingsStore:
    """本机配置与密钥管理（文件权限 0600，绝不回传明文私钥/API Secret/密码）。"""

    def __init__(self, path: Path = DEFAULT_SECRETS_PATH) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "trade_mode": "paper",  # paper | okx | hyperliquid | binance_perp | binance_spot
            "quick_amounts": list(DEFAULT_QUICK_AMOUNTS),
            "quick_mode": "usd",  # usd | risk_r
            "default_leverage": 10,
            "default_tp_pct": 4.0,
            "default_sl_pct": 2.0,
            "daily_max_loss_pct": 3.0,
            "auto_breakeven_default": True,
            "poly_alert_pp": 4.0,
            "max_slippage_bps": 25.0,
            "tilt_guard_enabled": False,  # 第八条心魔冷静保护默认严格关闭，仅用户手动开启才生效
            "auth_password": "",
            "session_secret": "",
            "tg_bot_token": "",
            "tg_chat_id": "",
            "tg_min_score": 80,
            "okx_api_key": "",
            "okx_secret_key": "",
            "okx_passphrase": "",
            "okx_simulated": True,
            "hl_wallet_address": "",
            "hl_agent_private_key": "",
            "binance_api_key": "",
            "binance_secret_key": "",
            "binance_testnet": True,
            "binance_fapi_url": "https://fapi.binance.com",
            "binance_spot_url": "https://api.binance.com",
            "llm_base_url": "",
            "llm_api_key": "",
            "llm_model": "",
        }
        self._load()
        # 安全原则：默认绝不静默读取 ~/.env 中的 GEMINI_API_KEY（避免未经授权消耗用户额度）。
        # 仅当用户显式设置环境变量 FLASHTAPE_ENABLE_ENV_LLM=1 时，才允许自动从环境导入。
        if (
            not self.data.get("llm_api_key")
            and os.environ.get("FLASHTAPE_ENABLE_ENV_LLM", "").strip().lower() in ("1", "true", "yes")
        ):
            gm_key = _read_gemini_key_from_dotenv()
            if gm_key:
                self.data["llm_api_key"] = gm_key
                if not self.data.get("llm_base_url"):
                    self.data["llm_base_url"] = "https://generativelanguage.googleapis.com/v1beta/openai"
                if not self.data.get("llm_model"):
                    self.data["llm_model"] = os.environ.get("FLASHTAPE_DEFAULT_LLM_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except Exception as e:
            logger.warning("读取配置失败 %s: %s", self.path, e)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def effective_password(self) -> str:
        for env_name in ("FLASHTAPE_AUTH_PASSWORD", "TERMINAL_PASSWORD"):
            env_pw = os.environ.get(env_name, "").strip()
            if env_pw:
                return env_pw
        return str(self.data.get("auth_password") or "").strip()

    def get_session_secret(self) -> str:
        sec = str(self.data.get("session_secret") or "").strip()
        if not sec:
            sec = secrets.token_hex(32)
            self.data["session_secret"] = sec
            self.save()
        return sec

    def update(self, patch: dict[str, Any]) -> None:
        if "trade_mode" in patch and patch["trade_mode"] in ("paper", "okx", "hyperliquid", "binance_perp", "binance_spot"):
            self.data["trade_mode"] = patch["trade_mode"]
        if "quick_mode" in patch and patch["quick_mode"] in ("usd", "risk_r"):
            self.data["quick_mode"] = patch["quick_mode"]
        if "quick_amounts" in patch and isinstance(patch["quick_amounts"], list):
            cleaned = [max(10.0, float(x)) for x in patch["quick_amounts"][:4] if str(x).strip()]
            if len(cleaned) == 4:
                self.data["quick_amounts"] = [int(x) if x == int(x) else round(x, 2) for x in cleaned]
        for num_key in ("default_leverage", "default_tp_pct", "default_sl_pct", "daily_max_loss_pct", "poly_alert_pp", "max_slippage_bps"):
            if num_key in patch and patch[num_key] is not None:
                self.data[num_key] = max(0.0, float(patch[num_key]))
        if "tg_min_score" in patch and patch["tg_min_score"] is not None:
            self.data["tg_min_score"] = max(50, min(98, int(float(patch["tg_min_score"]))))
        if "okx_simulated" in patch:
            self.data["okx_simulated"] = bool(patch["okx_simulated"])
        if "binance_testnet" in patch:
            self.data["binance_testnet"] = bool(patch["binance_testnet"])
        if "auto_breakeven_default" in patch:
            self.data["auto_breakeven_default"] = bool(patch["auto_breakeven_default"])
        if "tilt_guard_enabled" in patch and patch["tilt_guard_enabled"] is not None:
            self.data["tilt_guard_enabled"] = bool(patch["tilt_guard_enabled"])

        str_fields = (
            "auth_password",
            "tg_bot_token",
            "tg_chat_id",
            "okx_api_key",
            "okx_secret_key",
            "okx_passphrase",
            "hl_wallet_address",
            "hl_agent_private_key",
            "binance_api_key",
            "binance_secret_key",
            "binance_fapi_url",
            "binance_spot_url",
            "llm_base_url",
            "llm_api_key",
            "llm_model",
        )
        for k in str_fields:
            if k in patch and patch[k] is not None:
                val = str(patch[k]).strip()
                if val == "__CLEAR__":
                    self.data[k] = ""
                elif val != "":
                    self.data[k] = val
        self.save()

    def public_view(self) -> dict[str, Any]:
        return {
            "trade_mode": self.data["trade_mode"],
            "quick_amounts": self.data["quick_amounts"],
            "quick_mode": self.data.get("quick_mode", "usd"),
            "default_leverage": self.data["default_leverage"],
            "default_tp_pct": self.data["default_tp_pct"],
            "default_sl_pct": self.data["default_sl_pct"],
            "daily_max_loss_pct": float(self.data.get("daily_max_loss_pct", 3.0)),
            "auto_breakeven_default": bool(self.data.get("auto_breakeven_default", True)),
            "poly_alert_pp": float(self.data.get("poly_alert_pp", 4.0)),
            "max_slippage_bps": float(self.data.get("max_slippage_bps", 25.0)),
            "tilt_guard_enabled": bool(self.data.get("tilt_guard_enabled", False)),
            "auth_enabled": bool(self.effective_password()),
            "tg_configured": bool(self.data.get("tg_bot_token") and self.data.get("tg_chat_id")),
            "tg_chat_id": self.data.get("tg_chat_id", ""),
            "tg_min_score": int(self.data.get("tg_min_score", 80)),
            "okx_configured": bool(self.data["okx_api_key"] and self.data["okx_secret_key"] and self.data["okx_passphrase"]),
            "okx_simulated": bool(self.data["okx_simulated"]),
            "okx_api_key_masked": _mask_secret(self.data["okx_api_key"]),
            "hl_wallet_address": self.data["hl_wallet_address"],
            "hl_agent_configured": bool(self.data["hl_agent_private_key"]),
            "hl_agent_masked": _mask_secret(self.data["hl_agent_private_key"]),
            "hl_sdk_available": HL_SDK_AVAILABLE,
            "binance_configured": bool(self.data.get("binance_api_key") and self.data.get("binance_secret_key")),
            "binance_testnet": bool(self.data.get("binance_testnet", True)),
            "binance_api_key_masked": _mask_secret(self.data.get("binance_api_key", "")),
            "binance_fapi_url": self.data.get("binance_fapi_url", "https://fapi.binance.com"),
            "binance_spot_url": self.data.get("binance_spot_url", "https://api.binance.com"),
            "llm_configured": bool(self.data["llm_base_url"] and self.data["llm_api_key"] and self.data["llm_model"]),
            "llm_base_url": self.data["llm_base_url"],
            "llm_model": self.data["llm_model"],
            "llm_api_key_masked": _mask_secret(self.data["llm_api_key"]),
        }


class PaperExecutionEngine:
    """高保真本地 Paper 撮合引擎（V2 含自动 1R 推保本/追踪止盈、单日亏损熔断锁与战绩复盘）。"""

    def __init__(self, state_path: Path = DEFAULT_PAPER_STATE_PATH, initial_equity: float = 10_000.0) -> None:
        self.state_path = state_path
        self.initial_equity = float(initial_equity)
        self.cash_balance: float = self.initial_equity
        self.realized_pnl_total: float = 0.0
        self.total_fees_paid: float = 0.0
        self.kill_switch_override_date: str = ""
        self.positions: dict[str, dict[str, Any]] = {}
        self.open_orders: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.twap_tasks: list[dict[str, Any]] = []
        self._last_async_save_ts: float = 0.0
        self._pending_save_text: str | None = None
        self._pending_timer: asyncio.TimerHandle | None = None
        self._io_lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.initial_equity = float(d.get("initial_equity", 10_000.0))
            self.cash_balance = float(d.get("cash_balance", self.initial_equity))
            self.realized_pnl_total = float(d.get("realized_pnl_total", 0.0))
            self.total_fees_paid = float(d.get("total_fees_paid", 0.0))
            self.kill_switch_override_date = str(d.get("kill_switch_override_date") or "")
            self.positions = dict(d.get("positions") or {})
            self.open_orders = list(d.get("open_orders") or [])
            self.fills = list(d.get("fills") or [])
            self.twap_tasks = list(d.get("twap_tasks") or [])
        except Exception as e:
            logger.warning("读取 Paper 状态失败: %s", e)

    def _write_atomic(self, text: str) -> None:
        with self._io_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_name(f"{self.state_path.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                tmp_path.write_text(text, encoding="utf-8")
                os.replace(tmp_path, self.state_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

    def _flush_pending_async(self) -> None:
        self._pending_timer = None
        text = self._pending_save_text
        if text is None:
            return
        self._pending_save_text = None
        self._last_async_save_ts = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, self._write_atomic, text)
        except RuntimeError:
            self._write_atomic(text)

    def _save(self, force_sync: bool = False) -> None:
        payload = {
            "initial_equity": self.initial_equity,
            "cash_balance": round(self.cash_balance, 6),
            "realized_pnl_total": round(self.realized_pnl_total, 6),
            "total_fees_paid": round(self.total_fees_paid, 6),
            "kill_switch_override_date": self.kill_switch_override_date,
            "positions": self.positions,
            "open_orders": self.open_orders,
            "fills": self.fills[:200],
            "twap_tasks": self.twap_tasks[:50],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if not force_sync:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                now = time.monotonic()
                if now - self._last_async_save_ts >= 0.2:
                    self._last_async_save_ts = now
                    self._pending_save_text = None
                    if self._pending_timer is not None:
                        self._pending_timer.cancel()
                        self._pending_timer = None
                    loop.run_in_executor(None, self._write_atomic, text)
                    return
                self._pending_save_text = text
                if self._pending_timer is None:
                    delay = max(0.02, 0.21 - (now - self._last_async_save_ts))
                    self._pending_timer = loop.call_later(delay, self._flush_pending_async)
                return
        self._pending_save_text = None
        if self._pending_timer is not None:
            self._pending_timer.cancel()
            self._pending_timer = None
        self._write_atomic(text)

    def flush_pending(self) -> None:
        if self._pending_timer is not None:
            self._pending_timer.cancel()
            self._pending_timer = None
        if self._pending_save_text is not None:
            text = self._pending_save_text
            self._pending_save_text = None
            self._write_atomic(text)

    def reset(self, initial_equity: float = 10_000.0) -> dict[str, Any]:
        self.initial_equity = max(100.0, float(initial_equity))
        self.cash_balance = self.initial_equity
        self.realized_pnl_total = 0.0
        self.total_fees_paid = 0.0
        self.kill_switch_override_date = ""
        self.positions = {}
        self.open_orders = []
        self.fills = []
        self.twap_tasks = []
        self._save()
        return self.snapshot()

    def today_realized_net_pnl(self, now_ms: int | None = None) -> float:
        today = _utc_today_str(now_ms)
        net = 0.0
        for f in self.fills:
            if _utc_today_str(int(f.get("time_ms") or 0)) == today:
                net += float(f.get("realized_pnl") or 0.0) - float(f.get("fee") or 0.0)
        return round(net, 4)

    def kill_switch_status(self, daily_max_loss_pct: float = 3.0, now_ms: int | None = None) -> dict[str, Any]:
        today = _utc_today_str(now_ms)
        today_net = self.today_realized_net_pnl(now_ms)
        pct = max(0.0, float(daily_max_loss_pct or 0.0))
        limit_usd = self.initial_equity * (pct / 100.0)
        overridden = self.kill_switch_override_date == today
        triggered = pct > 0 and (-today_net >= limit_usd) and not overridden
        return {
            "active": triggered,
            "overridden": overridden,
            "daily_max_loss_pct": pct,
            "daily_loss_limit_usd": round(limit_usd, 2),
            "today_net_pnl": round(today_net, 2),
            "utc_date": today,
        }

    def unlock_today_kill_switch(self, now_ms: int | None = None) -> dict[str, Any]:
        self.kill_switch_override_date = _utc_today_str(now_ms)
        self._save()
        return self.snapshot()

    def _used_margin(self) -> float:
        total = 0.0
        for p in self.positions.values():
            lev = max(1.0, float(p.get("leverage", 1.0)))
            total += (float(p["qty"]) * float(p["entry_price"])) / lev
        return total

    def _frozen_order_margin(self) -> float:
        total = 0.0
        for o in self.open_orders:
            if o.get("reduce_only"):
                continue
            lev = max(1.0, float(o.get("leverage", 1.0)))
            total += float(o.get("amount_usd") or 0.0) / lev
        return total

    def _unrealized_pnl(self) -> float:
        total = 0.0
        for p in self.positions.values():
            mark = float(p.get("mark_price") or p["entry_price"])
            entry = float(p["entry_price"])
            qty = float(p["qty"])
            upnl = (mark - entry) * qty if p["side"] == "LONG" else (entry - mark) * qty
            p["unrealized_pnl"] = round(upnl, 4)
            margin = (qty * entry) / max(1.0, float(p.get("leverage", 1.0)))
            p["roe_pct"] = round((upnl / margin * 100.0), 2) if margin > 0 else 0.0
            total += upnl
        return total

    def snapshot(self, daily_max_loss_pct: float = 3.0) -> dict[str, Any]:
        upnl = self._unrealized_pnl()
        used_margin = self._used_margin()
        frozen_margin = self._frozen_order_margin()
        equity = self.cash_balance + upnl
        available = max(0.0, equity - used_margin - frozen_margin)
        pos_list = list(self.positions.values())
        pos_list.sort(key=lambda x: x.get("updated_ms", 0), reverse=True)
        return {
            "mode": "paper",
            "initial_equity": round(self.initial_equity, 2),
            "cash_balance": round(self.cash_balance, 2),
            "equity": round(equity, 2),
            "available_balance": round(available, 2),
            "used_margin": round(used_margin, 2),
            "unrealized_pnl": round(upnl, 2),
            "realized_pnl_total": round(self.realized_pnl_total, 2),
            "total_fees_paid": round(self.total_fees_paid, 2),
            "kill_switch": self.kill_switch_status(daily_max_loss_pct),
            "positions": pos_list,
            "open_orders": list(self.open_orders),
            "fills": list(self.fills[:60]),
            "twap_tasks": list(self.twap_tasks[:30]),
        }

    def _record_fill(
        self,
        venue: str,
        coin: str,
        side: str,
        action: str,
        price: float,
        qty: float,
        fee: float,
        realized_pnl: float = 0.0,
        order_type: str = "MARKET",
        news_id: str | None = None,
        is_close: bool = False,
    ) -> dict[str, Any]:
        fill = {
            "id": f"f_{uuid.uuid4().hex[:10]}",
            "time_ms": int(time.time() * 1000),
            "venue": venue,
            "coin": coin,
            "side": side,
            "action": action,
            "order_type": order_type,
            "price": round_sigfigs(price, 7),
            "qty": round_sigfigs(qty, 7),
            "notional_usd": round(price * qty, 2),
            "fee": round(fee, 4),
            "realized_pnl": round(realized_pnl, 4),
            "news_id": news_id,
            "is_close": bool(is_close),
        }
        self.fills.insert(0, fill)
        if len(self.fills) > 200:
            self.fills = self.fills[:200]
        return fill

    def _resolve_tp_sl_prices(
        self,
        side: str,
        exec_price: float,
        tp_pct: float | None = None,
        sl_pct: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> tuple[float | None, float | None]:
        tp = float(tp_price) if tp_price and float(tp_price) > 0 else None
        sl = float(sl_price) if sl_price and float(sl_price) > 0 else None
        if tp is None and tp_pct and float(tp_pct) > 0:
            r = float(tp_pct) / 100.0
            tp = exec_price * (1.0 + r) if side == "LONG" else exec_price * (1.0 - r)
        if sl is None and sl_pct and float(sl_pct) > 0:
            r = float(sl_pct) / 100.0
            sl = exec_price * (1.0 - r) if side == "LONG" else exec_price * (1.0 + r)
        return (round_sigfigs(tp, 7) if tp else None, round_sigfigs(sl, 7) if sl else None)

    def check_optional_tilt_guard(self, enabled: bool = False, now_ms: int | None = None) -> None:
        """可选第八条：连损 2 笔冷静保护。默认 enabled=False 完全关闭，仅用户手动开启时生效。"""
        if not enabled:
            return
        closed = [f for f in self.fills if f.get("is_close") or float(f.get("realized_pnl") or 0.0) != 0.0]
        if len(closed) < 2:
            return
        n0 = float(closed[0].get("realized_pnl") or 0.0) - float(closed[0].get("fee") or 0.0)
        n1 = float(closed[1].get("realized_pnl") or 0.0) - float(closed[1].get("fee") or 0.0)
        if n0 < 0 and n1 < 0:
            ts_now = int(now_ms if now_ms is not None else time.time() * 1000)
            elapsed_min = (ts_now - int(closed[0].get("time_ms") or 0)) / 60000.0
            if 0 <= elapsed_min < 45.0:
                rem = int(math.ceil(45.0 - elapsed_min)) if "math" in globals() else max(1, int(45 - elapsed_min))
                raise ValueError(f"连损冷静保护已生效（你已在设置中开启该选项）：最近连续 2 笔止损，建议冷静 {rem} 分钟或关闭该开关后再开新仓。")

    def _execute_fill(
        self,
        venue: str,
        coin: str,
        side: Literal["BUY", "SELL"],
        exec_price: float,
        amount_usd: float,
        leverage: float,
        order_type: str = "MARKET",
        tp_pct: float | None = None,
        sl_pct: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
        reduce_only: bool = False,
        news_id: str | None = None,
        reason: str | None = None,
        auto_breakeven: bool = True,
        daily_max_loss_pct: float = 0.0,
        fee_rate: float = TAKER_FEE_RATE,
        tilt_guard_enabled: bool = False,
    ) -> dict[str, Any]:
        v = venue.lower()
        c = coin.upper()
        key = _pos_key(v, c)
        px = float(exec_price)
        if px <= 0:
            raise ValueError(f"{c} 当前无有效成交价")
        lev = max(1.0, min(40.0, float(leverage)))
        qty = float(amount_usd) / px
        if qty <= 0:
            raise ValueError("下单金额必须大于 0")

        # 熔断锁：仅拦截新开仓，永远放行 reduce_only 平仓
        if not reduce_only:
            self.check_optional_tilt_guard(tilt_guard_enabled)
        if not reduce_only and daily_max_loss_pct > 0:
            ks = self.kill_switch_status(daily_max_loss_pct)
            if ks["active"]:
                raise ValueError(
                    f"单日亏损熔断锁已触发（今日净盈亏 ${ks['today_net_pnl']:.2f}，"
                    f"限额 -{ks['daily_max_loss_pct']}% / -${ks['daily_loss_limit_usd']:.2f}）。"
                    f"允许平仓，禁止新开仓；如需解锁请点击顶部熔断徽章。"
                )

        target_dir: Literal["LONG", "SHORT"] = "LONG" if side == "BUY" else "SHORT"
        existing = self.positions.get(key)
        now_ms = int(time.time() * 1000)

        if not reduce_only:
            cur_eq = self.cash_balance + self._unrealized_pnl()
            avail = max(0.0, cur_eq - self._used_margin() - self._frozen_order_margin())
            extra_notional = float(amount_usd)
            released_margin = 0.0
            est_fee = float(amount_usd) * fee_rate
            if existing and existing["side"] != target_dir:
                old_qty_e = float(existing["qty"])
                old_entry_e = float(existing["entry_price"])
                old_lev_e = max(1.0, float(existing.get("leverage", 1.0)))
                close_q_est = min(old_qty_e, qty)
                # 反手/平旧仓时，把即将平掉释放的旧保证金与实时平仓价差计入可用保证金
                released_margin = (close_q_est * old_entry_e) / old_lev_e
                old_mark_e = float(existing.get("mark_price") or old_entry_e)
                delta_px_pnl = (px - old_mark_e) * close_q_est if existing["side"] == "LONG" else (old_mark_e - px) * close_q_est
                avail = max(0.0, avail + released_margin + delta_px_pnl)
                extra_notional = max(0.0, (qty - close_q_est) * px)
            req_margin = extra_notional / lev
            if req_margin > max(0.0, avail - est_fee) + 1e-6:
                raise ValueError(f"可用保证金不足（需要 ${req_margin:.2f}，可用 ${avail:.2f}）")

        fee_total = 0.0
        realized_total = 0.0

        if existing is None:
            if reduce_only:
                raise ValueError(f"当前没有 {c} 持仓可供平仓")
            fee = qty * px * fee_rate
            fee_total += fee
            self.cash_balance -= fee
            self.total_fees_paid += fee
            tp, sl = self._resolve_tp_sl_prices(target_dir, px, tp_pct, sl_pct, tp_price, sl_price)
            init_r = abs(px - sl) if sl else round_sigfigs(px * 0.02, 7)
            self.positions[key] = {
                "key": key,
                "venue": v,
                "coin": c,
                "side": target_dir,
                "qty": round_sigfigs(qty, 7),
                "entry_price": round_sigfigs(px, 7),
                "mark_price": round_sigfigs(px, 7),
                "peak_price": round_sigfigs(px, 7),
                "initial_risk_dist": round_sigfigs(init_r, 7),
                "auto_breakeven": bool(auto_breakeven),
                "breakeven_locked": False,
                "notional_usd": round(qty * px, 2),
                "leverage": lev,
                "margin_usd": round(qty * px / lev, 2),
                "liq_price": round_sigfigs(_estimate_liq_price(target_dir, px, lev), 7),
                "tp_price": tp,
                "sl_price": sl,
                "unrealized_pnl": 0.0,
                "roe_pct": 0.0,
                "source_news_id": news_id,
                "updated_ms": now_ms,
            }
            fill = self._record_fill(
                v, c, side, reason or f"开{'多' if target_dir == 'LONG' else '空'}",
                px, qty, fee, 0.0, order_type, news_id, is_close=False,
            )
        elif existing["side"] == target_dir:
            if reduce_only:
                raise ValueError(f"只减仓方向与当前 {c} 持仓相同")
            fee = qty * px * fee_rate
            fee_total += fee
            self.cash_balance -= fee
            self.total_fees_paid += fee
            old_qty = float(existing["qty"])
            old_entry = float(existing["entry_price"])
            new_qty = old_qty + qty
            new_entry = (old_qty * old_entry + qty * px) / new_qty
            tp, sl = self._resolve_tp_sl_prices(target_dir, new_entry, tp_pct, sl_pct, tp_price, sl_price)
            existing["qty"] = round_sigfigs(new_qty, 7)
            existing["entry_price"] = round_sigfigs(new_entry, 7)
            existing["mark_price"] = round_sigfigs(px, 7)
            existing["leverage"] = lev
            existing["notional_usd"] = round(new_qty * px, 2)
            existing["margin_usd"] = round(new_qty * new_entry / lev, 2)
            existing["liq_price"] = round_sigfigs(_estimate_liq_price(target_dir, new_entry, lev), 7)
            existing["auto_breakeven"] = bool(auto_breakeven)
            if tp is not None:
                existing["tp_price"] = tp
            if sl is not None:
                existing["sl_price"] = sl
                existing["initial_risk_dist"] = round_sigfigs(abs(new_entry - sl), 7)
            if news_id:
                existing["source_news_id"] = news_id
            existing["updated_ms"] = now_ms
            fill = self._record_fill(
                v, c, side, reason or "加仓", px, qty, fee, 0.0, order_type,
                existing.get("source_news_id"), is_close=False,
            )
        else:
            old_side = existing["side"]
            old_qty = float(existing["qty"])
            old_entry = float(existing["entry_price"])
            inherited_news_id = existing.get("source_news_id")
            close_qty = min(old_qty, qty)
            pnl = (px - old_entry) * close_qty if old_side == "LONG" else (old_entry - px) * close_qty
            fee_close = close_qty * px * fee_rate
            self.cash_balance += pnl - fee_close
            self.realized_pnl_total += pnl
            self.total_fees_paid += fee_close
            realized_total += pnl
            fee_total += fee_close

            rem_old = old_qty - close_qty
            rem_new = 0.0 if reduce_only else max(0.0, qty - close_qty)

            if rem_old <= 1e-9:
                self.positions.pop(key, None)
            else:
                existing["qty"] = round_sigfigs(rem_old, 7)
                existing["mark_price"] = round_sigfigs(px, 7)
                existing["notional_usd"] = round(rem_old * px, 2)
                existing["margin_usd"] = round(rem_old * old_entry / max(1.0, float(existing["leverage"])), 2)
                existing["updated_ms"] = now_ms

            action_label = reason or ("平仓" if rem_new <= 1e-9 else "反手平旧")
            fill = self._record_fill(
                v, c, side, action_label, px, close_qty, fee_close, pnl, order_type,
                inherited_news_id, is_close=True,
            )

            if rem_new > 1e-9:
                fee_open = rem_new * px * fee_rate
                self.cash_balance -= fee_open
                self.total_fees_paid += fee_open
                fee_total += fee_open
                tp, sl = self._resolve_tp_sl_prices(target_dir, px, tp_pct, sl_pct, tp_price, sl_price)
                init_r = abs(px - sl) if sl else round_sigfigs(px * 0.02, 7)
                self.positions[key] = {
                    "key": key,
                    "venue": v,
                    "coin": c,
                    "side": target_dir,
                    "qty": round_sigfigs(rem_new, 7),
                    "entry_price": round_sigfigs(px, 7),
                    "mark_price": round_sigfigs(px, 7),
                    "peak_price": round_sigfigs(px, 7),
                    "initial_risk_dist": round_sigfigs(init_r, 7),
                    "auto_breakeven": bool(auto_breakeven),
                    "breakeven_locked": False,
                    "notional_usd": round(rem_new * px, 2),
                    "leverage": lev,
                    "margin_usd": round(rem_new * px / lev, 2),
                    "liq_price": round_sigfigs(_estimate_liq_price(target_dir, px, lev), 7),
                    "tp_price": tp,
                    "sl_price": sl,
                    "unrealized_pnl": 0.0,
                    "roe_pct": 0.0,
                    "source_news_id": news_id,
                    "updated_ms": now_ms,
                }
                fill = self._record_fill(
                    v, c, side, "反手开新", px, rem_new, fee_open, 0.0, order_type, news_id, is_close=False,
                )

        self._save()
        return {
            "ok": True,
            "fill": fill,
            "realized_pnl": round(realized_total, 4),
            "fee": round(fee_total, 4),
            "account": self.snapshot(daily_max_loss_pct),
        }

    def place_order(
        self,
        venue: str,
        coin: str,
        side: Literal["BUY", "SELL"],
        order_type: str,
        amount_usd: float,
        market_price: float,
        leverage: float = 10.0,
        limit_price: float | None = None,
        tp_pct: float | None = None,
        sl_pct: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
        reduce_only: bool = False,
        news_id: str | None = None,
        auto_breakeven: bool = True,
        daily_max_loss_pct: float = 0.0,
        exec_price_override: float | None = None,
        impact_bps: float = 0.0,
        max_slippage_bps: float = 25.0,
        pullback_price: float | None = None,
        tilt_guard_enabled: bool = False,
    ) -> dict[str, Any]:
        side_up = side.upper()
        if side_up not in ("BUY", "SELL"):
            raise ValueError("side 必须为 BUY 或 SELL")
        otype = order_type.upper()

        # 1. 市价单 / PROTECTED_IOC 滑点保护极速扫单
        if otype in ("MARKET", "PROTECTED_IOC"):
            eff_px = float(exec_price_override) if (exec_price_override and float(exec_price_override) > 0) else float(market_price)
            if otype == "PROTECTED_IOC":
                cap_bps = max(2.0, float(max_slippage_bps or 25.0))
                eff_impact = max(
                    float(impact_bps or 0.0),
                    abs(eff_px - market_price) / market_price * 10000.0 if market_price > 0 else 0.0,
                )
                if not reduce_only and eff_impact > cap_bps:
                    raise ValueError(
                        f"滑点保护 IOC 已拦截：当前盘口穿透冲击 {eff_impact:.1f} bps > 保护上限 {cap_bps:.0f} bps，已阻止针尖接盘！"
                    )
            return self._execute_fill(
                venue=venue,
                coin=coin,
                side=side_up,  # type: ignore[arg-type]
                exec_price=eff_px,
                amount_usd=amount_usd,
                leverage=leverage,
                order_type=otype,
                tp_pct=tp_pct,
                sl_pct=sl_pct,
                tp_price=tp_price,
                sl_price=sl_price,
                reduce_only=reduce_only,
                news_id=news_id,
                reason="保护IOC" if otype == "PROTECTED_IOC" else None,
                auto_breakeven=auto_breakeven,
                daily_max_loss_pct=daily_max_loss_pct,
                tilt_guard_enabled=tilt_guard_enabled,
            )

        # 2. PULLBACK_MAKER：首回调 0.382 Post-Only 潜伏限价单（绝不主动吃单，享 0.01% Maker 低费率）
        if otype == "PULLBACK_MAKER":
            raw_lp = float(limit_price) if (limit_price and float(limit_price) > 0) else (float(pullback_price) if (pullback_price and float(pullback_price) > 0) else 0.0)
            if raw_lp <= 0:
                raw_lp = market_price * (0.994 if side_up == "BUY" else 1.006)
            # Post-Only 保护：若目标价已穿过现价，自动退回现价外侧 8 bps 确保只做 Maker
            if side_up == "BUY" and raw_lp >= market_price:
                lp = market_price * 0.9992
            elif side_up == "SELL" and raw_lp <= market_price:
                lp = market_price * 1.0008
            else:
                lp = raw_lp
        # 3. SFP_FADE：冲高/杀跌衰竭触发反杀单（Stop-Entry：价格回落跌破/反弹突破颈线才触发入场，不回头零亏损）
        elif otype == "SFP_FADE":
            if limit_price and float(limit_price) > 0:
                lp = float(limit_price)
            else:
                # 做空反杀：挂在现价下方 -0.35% 跌破确认入场；做多反杀：挂在现价上方 +0.35% 突破确认入场
                lp = market_price * (0.9965 if side_up == "SELL" else 1.0035)
            # 自动卡紧针尖外侧窄止损（若用户未手填绝对止损价）
            if not sl_price:
                sl_price = round_sigfigs(market_price * (1.0055 if side_up == "SELL" else 0.9945), 7)
        else:
            if not limit_price or float(limit_price) <= 0:
                raise ValueError("限价单必须填入有效的委托价格")
            lp = float(limit_price)
            if (side_up == "BUY" and lp >= market_price > 0) or (side_up == "SELL" and 0 < lp <= market_price):
                return self._execute_fill(
                    venue=venue,
                    coin=coin,
                    side=side_up,  # type: ignore[arg-type]
                    exec_price=market_price,
                    amount_usd=amount_usd,
                    leverage=leverage,
                    order_type="LIMIT_TAKER",
                    tp_pct=tp_pct,
                    sl_pct=sl_pct,
                    tp_price=tp_price,
                    sl_price=sl_price,
                    reduce_only=reduce_only,
                    news_id=news_id,
                    auto_breakeven=auto_breakeven,
                    daily_max_loss_pct=daily_max_loss_pct,
                    tilt_guard_enabled=tilt_guard_enabled,
                )

        if not reduce_only:
            self.check_optional_tilt_guard(tilt_guard_enabled)
        if not reduce_only and daily_max_loss_pct > 0:
            ks = self.kill_switch_status(daily_max_loss_pct)
            if ks["active"]:
                raise ValueError(f"单日亏损熔断锁已触发（今日净盈亏 ${ks['today_net_pnl']:.2f}），暂禁新挂开仓单。")

        eff_lev = max(1.0, min(40.0, float(leverage)))
        if not reduce_only:
            cur_eq = self.cash_balance + self._unrealized_pnl()
            avail = max(0.0, cur_eq - self._used_margin() - self._frozen_order_margin())
            req_margin = float(amount_usd) / eff_lev
            if req_margin > avail + 1e-6:
                raise ValueError(f"挂单可用保证金不足（需要冻结 ${req_margin:.2f}，当前可用 ${avail:.2f}）")

        trigger_mode = "STOP" if otype == "SFP_FADE" else "LIMIT"
        order = {
            "id": f"o_{uuid.uuid4().hex[:10]}",
            "time_ms": int(time.time() * 1000),
            "venue": venue.lower(),
            "coin": coin.upper(),
            "side": side_up,
            "order_type": otype if otype in ("PULLBACK_MAKER", "SFP_FADE") else "LIMIT",
            "trigger_mode": trigger_mode,
            "post_only": otype == "PULLBACK_MAKER",
            "limit_price": round_sigfigs(lp, 7),
            "amount_usd": round(float(amount_usd), 2),
            "qty": round_sigfigs(float(amount_usd) / lp, 7),
            "leverage": eff_lev,
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
            "tp_price": tp_price,
            "sl_price": sl_price,
            "reduce_only": bool(reduce_only),
            "news_id": news_id,
            "auto_breakeven": bool(auto_breakeven),
            "status": "OPEN",
        }
        self.open_orders.insert(0, order)
        self._save()
        return {"ok": True, "order": order, "account": self.snapshot(daily_max_loss_pct)}

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        before = len(self.open_orders)
        self.open_orders = [o for o in self.open_orders if o["id"] != order_id]
        if len(self.open_orders) == before:
            raise ValueError("未找到对应挂单")
        self._save()
        return {"ok": True, "account": self.snapshot()}

    def close_position(self, venue: str, coin: str, market_price: float, pct: float = 100.0) -> dict[str, Any]:
        key = _pos_key(venue, coin)
        pos = self.positions.get(key)
        if not pos:
            raise ValueError(f"未找到 {coin.upper()} 持仓")
        ratio = max(0.01, min(1.0, float(pct) / 100.0))
        close_side: Literal["BUY", "SELL"] = "SELL" if pos["side"] == "LONG" else "BUY"
        close_notional = float(pos["qty"]) * ratio * float(market_price)
        return self._execute_fill(
            venue=venue,
            coin=coin,
            side=close_side,
            exec_price=market_price,
            amount_usd=close_notional,
            leverage=float(pos["leverage"]),
            order_type="MARKET",
            reduce_only=True,
            reason=f"平仓 {int(ratio * 100)}%",
        )

    def reverse_position(self, venue: str, coin: str, market_price: float, daily_max_loss_pct: float = 0.0) -> dict[str, Any]:
        key = _pos_key(venue, coin)
        pos = self.positions.get(key)
        if not pos:
            raise ValueError(f"未找到 {coin.upper()} 持仓，无法反手")
        old_qty = float(pos["qty"])
        old_lev = float(pos["leverage"])
        old_side = pos["side"]
        new_side: Literal["BUY", "SELL"] = "SELL" if old_side == "LONG" else "BUY"
        double_notional = old_qty * 2.0 * float(market_price)
        return self._execute_fill(
            venue=venue,
            coin=coin,
            side=new_side,
            exec_price=market_price,
            amount_usd=double_notional,
            leverage=old_lev,
            order_type="MARKET",
            reduce_only=False,
            reason="一键反手",
            daily_max_loss_pct=daily_max_loss_pct,
        )

    def update_tpsl(
        self,
        venue: str,
        coin: str,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        key = _pos_key(venue, coin)
        pos = self.positions.get(key)
        if not pos:
            raise ValueError(f"未找到 {coin.upper()} 持仓")
        pos["tp_price"] = round_sigfigs(float(tp_price), 7) if tp_price and float(tp_price) > 0 else None
        pos["sl_price"] = round_sigfigs(float(sl_price), 7) if sl_price and float(sl_price) > 0 else None
        if pos["sl_price"]:
            pos["initial_risk_dist"] = round_sigfigs(abs(float(pos["entry_price"]) - float(pos["sl_price"])), 7)
        pos["updated_ms"] = int(time.time() * 1000)
        self._save()
        return {"ok": True, "position": pos, "account": self.snapshot()}

    def start_twap(
        self,
        venue: str,
        coin: str,
        side: Literal["BUY", "SELL"],
        total_amount_usd: float,
        duration_sec: int,
        slices: int,
        leverage: float,
        market_price: float,
        news_id: str | None = None,
        daily_max_loss_pct: float = 0.0,
    ) -> dict[str, Any]:
        slices_n = max(2, min(60, int(slices)))
        dur = max(10, int(duration_sec))
        total = max(10.0, float(total_amount_usd))
        per_slice = total / slices_n
        interval_sec = dur / slices_n
        now_ms = int(time.time() * 1000)

        task = {
            "id": f"tw_{uuid.uuid4().hex[:8]}",
            "venue": venue.lower(),
            "coin": coin.upper(),
            "side": side.upper(),
            "total_amount_usd": round(total, 2),
            "slice_amount_usd": round(per_slice, 2),
            "slices_total": slices_n,
            "slices_done": 0,
            "filled_usd": 0.0,
            "duration_sec": dur,
            "interval_sec": round(interval_sec, 2),
            "leverage": max(1.0, min(40.0, float(leverage))),
            "news_id": news_id,
            "status": "RUNNING",
            "created_ms": now_ms,
            "next_run_ms": now_ms + int(interval_sec * 1000),
            "last_error": "",
        }
        self.twap_tasks.insert(0, task)

        if market_price > 0:
            try:
                self._execute_fill(
                    venue=task["venue"],
                    coin=task["coin"],
                    side=task["side"],  # type: ignore[arg-type]
                    exec_price=market_price,
                    amount_usd=per_slice,
                    leverage=task["leverage"],
                    order_type="TWAP",
                    news_id=news_id,
                    reason=f"TWAP 1/{slices_n}",
                    daily_max_loss_pct=daily_max_loss_pct,
                )
                task["slices_done"] = 1
                task["filled_usd"] = round(per_slice, 2)
            except Exception as e:
                task["status"] = "FAILED"
                task["last_error"] = str(e)

        self._save()
        return {"ok": task["status"] != "FAILED", "task": task, "account": self.snapshot(daily_max_loss_pct)}

    def cancel_twap(self, twap_id: str) -> dict[str, Any]:
        for t in self.twap_tasks:
            if t["id"] == twap_id and t["status"] == "RUNNING":
                t["status"] = "CANCELLED"
                self._save()
                return {"ok": True, "task": t, "account": self.snapshot()}
        raise ValueError("未找到运行中的 TWAP 任务")

    def process_market_ticks(self, prices_by_venue: dict[str, dict[str, float]], now_ms: int | None = None) -> list[str]:
        """更新持仓现价、执行满 1R 自动推保本 + 1.8R 追踪止盈、撮合限价单、TP/SL 与 TWAP 切片。"""
        ts_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        events: list[str] = []
        changed = False

        for key, pos in list(self.positions.items()):
            px = prices_by_venue.get(pos["venue"], {}).get(pos["coin"], 0.0)
            if px <= 0:
                continue
            entry = float(pos["entry_price"])
            pos["mark_price"] = round_sigfigs(px, 7)
            pos["notional_usd"] = round(float(pos["qty"]) * px, 2)

            # 更新极值价 peak_price
            old_peak = float(pos.get("peak_price") or entry)
            if pos["side"] == "LONG":
                if px > old_peak:
                    pos["peak_price"] = round_sigfigs(px, 7)
                    changed = True
                favorable = float(pos["peak_price"]) - entry
            else:
                if px < old_peak:
                    pos["peak_price"] = round_sigfigs(px, 7)
                    changed = True
                favorable = entry - float(pos["peak_price"])

            # 云端 24h 自动「满 1R 推保本 + 1.8R 追踪止盈」
            init_r = float(pos.get("initial_risk_dist") or 0.0)
            if init_r <= 0:
                init_r = abs(entry - float(pos["sl_price"])) if pos.get("sl_price") else entry * 0.02
                pos["initial_risk_dist"] = round_sigfigs(init_r, 7)

            if pos.get("auto_breakeven", False) and init_r > 0:
                if favorable >= 1.0 * init_r and not pos.get("breakeven_locked", False):
                    be_px = entry * 1.0008 if pos["side"] == "LONG" else entry * 0.9992
                    cur_sl = float(pos["sl_price"]) if pos.get("sl_price") else None
                    should_move = (
                        cur_sl is None
                        or (pos["side"] == "LONG" and be_px > cur_sl)
                        or (pos["side"] == "SHORT" and be_px < cur_sl)
                    )
                    if should_move:
                        pos["sl_price"] = round_sigfigs(be_px, 7)
                    pos["breakeven_locked"] = True
                    events.append(f"{pos['coin']} 浮盈满 1R，已自动推止损至保本位 {pos['sl_price']}")
                    changed = True

                if favorable >= 1.8 * init_r:
                    peak = float(pos["peak_price"])
                    if pos["side"] == "LONG":
                        trail_sl = round_sigfigs(peak - 0.85 * init_r, 7)
                        if pos.get("sl_price") is None or trail_sl > float(pos["sl_price"]) * 1.0005:
                            pos["sl_price"] = trail_sl
                            events.append(f"{pos['coin']} 追踪止盈上移至 {trail_sl}")
                            changed = True
                    else:
                        trail_sl = round_sigfigs(peak + 0.85 * init_r, 7)
                        if pos.get("sl_price") is None or trail_sl < float(pos["sl_price"]) * 0.9995:
                            pos["sl_price"] = trail_sl
                            events.append(f"{pos['coin']} 追踪止盈下移至 {trail_sl}")
                            changed = True

            # TP / SL 触发检测
            tp = pos.get("tp_price")
            sl = pos.get("sl_price")
            triggered: str | None = None
            if pos["side"] == "LONG":
                if tp and px >= float(tp):
                    triggered = "止盈触发"
                elif sl and px <= float(sl):
                    triggered = "保本/追踪止损" if pos.get("breakeven_locked") else "止损触发"
            else:
                if tp and px <= float(tp):
                    triggered = "止盈触发"
                elif sl and px >= float(sl):
                    triggered = "保本/追踪止损" if pos.get("breakeven_locked") else "止损触发"

            if triggered:
                close_side: Literal["BUY", "SELL"] = "SELL" if pos["side"] == "LONG" else "BUY"
                close_ntl = float(pos["qty"]) * px
                res = self._execute_fill(
                    venue=pos["venue"],
                    coin=pos["coin"],
                    side=close_side,
                    exec_price=px,
                    amount_usd=close_ntl,
                    leverage=float(pos["leverage"]),
                    order_type="TP/SL",
                    reduce_only=True,
                    reason=triggered,
                )
                events.append(f"{pos['coin']} {triggered} @ {px}，盈亏 ${res['realized_pnl']:+.2f}")
                changed = True

        # 2. 检查限价挂单（含 PULLBACK_MAKER 低费率潜伏单与 SFP_FADE 冲高回落触发反杀单）
        # 注意：成交某挂单前先将其移出冻结集合，避免自身冻结保证金阻塞自身成交
        pending_orders = list(self.open_orders)
        remaining_orders: list[dict[str, Any]] = []
        for idx, order in enumerate(pending_orders):
            px = prices_by_venue.get(order["venue"], {}).get(order["coin"], 0.0)
            lp = float(order["limit_price"])
            tmode = str(order.get("trigger_mode") or "LIMIT").upper()
            hit = False
            if px > 0:
                if tmode == "STOP":
                    # SFP 反杀触发单：做空需跌破颈线触发 (px <= lp)，做多需突破颈线触发 (px >= lp)
                    if order["side"] == "SELL" and px <= lp:
                        hit = True
                    elif order["side"] == "BUY" and px >= lp:
                        hit = True
                else:
                    if order["side"] == "BUY" and px <= lp:
                        hit = True
                    elif order["side"] == "SELL" and px >= lp:
                        hit = True
            if hit:
                # 释放当前挂单自身冻结保证金再执行撮合
                self.open_orders = remaining_orders + pending_orders[idx + 1 :]
                try:
                    otype_lbl = str(order.get("order_type") or "LIMIT")
                    is_maker = bool(order.get("post_only")) or otype_lbl == "PULLBACK_MAKER"
                    exec_px = px if tmode == "STOP" else lp
                    reason_lbl = "首回调Maker成交" if is_maker else ("SFP反杀触发" if tmode == "STOP" else None)
                    self._execute_fill(
                        venue=order["venue"],
                        coin=order["coin"],
                        side=order["side"],
                        exec_price=exec_px,
                        amount_usd=float(order["amount_usd"]),
                        leverage=float(order["leverage"]),
                        order_type=otype_lbl,
                        tp_pct=order.get("tp_pct"),
                        sl_pct=order.get("sl_pct"),
                        tp_price=order.get("tp_price"),
                        sl_price=order.get("sl_price"),
                        reduce_only=bool(order.get("reduce_only", False)),
                        news_id=order.get("news_id"),
                        reason=reason_lbl,
                        auto_breakeven=bool(order.get("auto_breakeven", True)),
                        fee_rate=MAKER_FEE_RATE if is_maker else TAKER_FEE_RATE,
                    )
                    events.append(f"{reason_lbl or '限价单成交'}: {order['coin']} {order['side']} @ {exec_px}")
                    changed = True
                    continue
                except Exception as e:
                    order["status"] = "REJECTED"
                    order["error"] = str(e)
                    events.append(f"限价单失败: {order['coin']} ({e})")
                    changed = True
                    continue
            remaining_orders.append(order)
        self.open_orders = remaining_orders

        # 3. 推进到期 TWAP 切片
        for task in self.twap_tasks:
            if task["status"] != "RUNNING":
                continue
            if ts_ms < int(task["next_run_ms"]):
                continue
            px = prices_by_venue.get(task["venue"], {}).get(task["coin"], 0.0)
            if px <= 0:
                continue
            next_idx = int(task["slices_done"]) + 1
            try:
                self._execute_fill(
                    venue=task["venue"],
                    coin=task["coin"],
                    side=task["side"],
                    exec_price=px,
                    amount_usd=float(task["slice_amount_usd"]),
                    leverage=float(task["leverage"]),
                    order_type="TWAP",
                    news_id=task.get("news_id"),
                    reason=f"TWAP {next_idx}/{task['slices_total']}",
                )
                task["slices_done"] = next_idx
                task["filled_usd"] = round(float(task["filled_usd"]) + float(task["slice_amount_usd"]), 2)
                task["next_run_ms"] = ts_ms + int(float(task["interval_sec"]) * 1000)
                if next_idx >= int(task["slices_total"]):
                    task["status"] = "COMPLETED"
                    events.append(f"TWAP 完成: {task['coin']} {task['side']} 总计 ${task['filled_usd']:.2f}")
                else:
                    events.append(f"TWAP 切片 {next_idx}/{task['slices_total']}: {task['coin']} @ {px}")
                changed = True
            except Exception as e:
                task["status"] = "FAILED"
                task["last_error"] = str(e)
                events.append(f"TWAP 中断: {task['coin']} ({e})")
                changed = True

        if changed:
            self._save()
        return events

    def get_performance_review(self, news_lookup: Callable[[str], Any] | None = None) -> dict[str, Any]:
        """个人新闻打板复盘账本：统计胜率、盈亏因子、新闻单 vs 手动单、按事件标签细分。"""
        closed = [f for f in self.fills if f.get("is_close") or float(f.get("realized_pnl") or 0.0) != 0.0]
        if not closed:
            return {
                "total_trades": 0,
                "wins": 0,
                "losses": 0,
                "win_rate_pct": 0.0,
                "net_pnl": 0.0,
                "profit_factor": 0.0,
                "news_driven": {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_pnl": 0.0},
                "manual_only": {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_pnl": 0.0},
                "by_tag": [],
            }

        gross_win = 0.0
        gross_loss = 0.0
        wins = 0
        losses = 0
        net_total = 0.0
        news_bucket = {"trades": 0, "wins": 0, "net_pnl": 0.0}
        manual_bucket = {"trades": 0, "wins": 0, "net_pnl": 0.0}
        tag_map: dict[str, dict[str, Any]] = {}

        for f in closed:
            net = float(f.get("realized_pnl") or 0.0) - float(f.get("fee") or 0.0)
            net_total += net
            is_win = net > 0
            if is_win:
                wins += 1
                gross_win += net
            else:
                losses += 1
                gross_loss += abs(net)

            nid = str(f.get("news_id") or "")
            if nid:
                news_bucket["trades"] += 1
                news_bucket["wins"] += 1 if is_win else 0
                news_bucket["net_pnl"] += net
                tag = "未知快讯"
                if news_lookup:
                    item = news_lookup(nid)
                    if item is not None:
                        tag = str(getattr(item, "tag", "市场快讯"))
                tb = tag_map.setdefault(tag, {"tag": tag, "trades": 0, "wins": 0, "net_pnl": 0.0})
                tb["trades"] += 1
                tb["wins"] += 1 if is_win else 0
                tb["net_pnl"] += net
            else:
                manual_bucket["trades"] += 1
                manual_bucket["wins"] += 1 if is_win else 0
                manual_bucket["net_pnl"] += net

        total = len(closed)
        pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)
        by_tag = []
        for tb in tag_map.values():
            by_tag.append(
                {
                    "tag": tb["tag"],
                    "trades": tb["trades"],
                    "wins": tb["wins"],
                    "win_rate_pct": round(tb["wins"] / tb["trades"] * 100.0, 1),
                    "net_pnl": round(tb["net_pnl"], 2),
                }
            )
        by_tag.sort(key=lambda x: x["net_pnl"], reverse=True)

        return {
            "total_trades": total,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(wins / total * 100.0, 1),
            "net_pnl": round(net_total, 2),
            "profit_factor": round(pf, 2),
            "news_driven": {
                "trades": news_bucket["trades"],
                "wins": news_bucket["wins"],
                "win_rate_pct": round(news_bucket["wins"] / news_bucket["trades"] * 100.0, 1) if news_bucket["trades"] else 0.0,
                "net_pnl": round(news_bucket["net_pnl"], 2),
            },
            "manual_only": {
                "trades": manual_bucket["trades"],
                "wins": manual_bucket["wins"],
                "win_rate_pct": round(manual_bucket["wins"] / manual_bucket["trades"] * 100.0, 1) if manual_bucket["trades"] else 0.0,
                "net_pnl": round(manual_bucket["net_pnl"], 2),
            },
            "by_tag": by_tag,
        }


class OKXLiveConnector:
    """OKX V5 REST 签名实盘/模拟盘连接器（含开仓、市价平仓、一键反手闭环）。"""

    BASE_URL = "https://www.okx.com"

    def __init__(self, settings: SettingsStore, market_adapter: MarketAdapter) -> None:
        self.settings = settings
        self.market = market_adapter
        self._client = httpx.AsyncClient(
            timeout=10.0,
            headers={"Content-Type": "application/json"},
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._synced_leverage: dict[str, int] = {}
        self._last_account_snap: dict[str, Any] | None = None

    async def close(self) -> None:
        await self._client.aclose()

    def _sign_headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        api_key = self.settings.data["okx_api_key"]
        secret = self.settings.data["okx_secret_key"]
        passphrase = self.settings.data["okx_passphrase"]
        if not (api_key and secret and passphrase):
            raise ValueError("尚未配置 OKX API Key / Secret / Passphrase")
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        prehash = f"{ts}{method.upper()}{request_path}{body}"
        mac = hmac.new(secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
        sign = base64.b64encode(mac).decode("utf-8")
        headers = {
            "OK-ACCESS-KEY": api_key,
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": passphrase,
            "Content-Type": "application/json",
        }
        if self.settings.data.get("okx_simulated", True):
            headers["x-simulated-trading"] = "1"
        return headers

    async def get_account_snapshot(self) -> dict[str, Any]:
        bal_path = "/api/v5/account/balance?ccy=USDT"
        pos_path = "/api/v5/account/positions?instType=SWAP"
        r_bal, r_pos = await asyncio.gather(
            self._client.get(f"{self.BASE_URL}{bal_path}", headers=self._sign_headers("GET", bal_path)),
            self._client.get(f"{self.BASE_URL}{pos_path}", headers=self._sign_headers("GET", pos_path)),
        )
        bal_json = r_bal.json()
        pos_json = r_pos.json()
        if bal_json.get("code") != "0":
            raise ValueError(f"OKX 账户查询失败: {bal_json.get('msg')}")
        details = ((bal_json.get("data") or [{}])[0].get("details") or [{}])[0]
        equity = float(details.get("eq") or 0.0)
        avail = float(details.get("availBal") or 0.0)
        upnl = float(details.get("upl") or 0.0)
        positions: list[dict[str, Any]] = []
        for row in pos_json.get("data") or []:
            pos_sz = float(row.get("pos") or 0.0)
            if abs(pos_sz) <= 1e-12:
                continue
            inst_id = str(row.get("instId") or "")
            coin = inst_id.replace("-USDT-SWAP", "").upper()
            side = "LONG" if pos_sz > 0 else "SHORT"
            positions.append(
                {
                    "key": f"okx:{coin}",
                    "venue": "okx",
                    "coin": coin,
                    "side": side,
                    "qty": abs(pos_sz),
                    "entry_price": float(row.get("avgPx") or 0.0),
                    "mark_price": float(row.get("markPx") or 0.0),
                    "notional_usd": round(abs(float(row.get("notionalUsd") or 0.0)), 2),
                    "leverage": float(row.get("lever") or 1.0),
                    "liq_price": float(row.get("liqPx")) if row.get("liqPx") else None,
                    "unrealized_pnl": round(float(row.get("upl") or 0.0), 2),
                    "roe_pct": round(float(row.get("uplRatio") or 0.0) * 100.0, 2),
                    "tp_price": None,
                    "sl_price": None,
                }
            )
        snap = {
            "mode": "okx",
            "simulated": bool(self.settings.data.get("okx_simulated", True)),
            "equity": round(equity, 2),
            "available_balance": round(avail, 2),
            "used_margin": round(max(0.0, equity - avail), 2),
            "unrealized_pnl": round(upnl, 2),
            "positions": positions,
            "open_orders": [],
            "fills": [],
            "twap_tasks": [],
        }
        self._last_account_snap = snap
        return snap

    @staticmethod
    def quantize_okx_contracts(raw_contracts: float, spec: dict[str, float], enforce_min: bool = True) -> str:
        """使用 Decimal 严格按 OKX lotSz / minSz 向下量化合约张数（原生支持小数张，绝不把不足 1 张放大为 1 张）。"""
        lot_sz = float(spec.get("lotSz") or 1.0)
        min_sz = float(spec.get("minSz") or lot_sz)
        val = float(raw_contracts)
        if not math.isfinite(val) or val <= 0:
            raise ValueError("无效的 OKX 合约张数")
        d_raw = Decimal(str(val))
        d_step = Decimal(str(lot_sz if lot_sz > 0 else 1.0)).normalize()
        d_min = Decimal(str(min_sz if min_sz > 0 else lot_sz)).normalize()
        steps = (d_raw / d_step).to_integral_value(rounding=ROUND_FLOOR)
        q_dec = (steps * d_step).normalize()
        if enforce_min and (q_dec < d_min or q_dec <= 0):
            raise ValueError(
                f"合约张数 {val:g} 低于 OKX 最小下单张数 minSz={min_sz:g} (lotSz={lot_sz:g})，已拦截以防隐性超额开仓"
            )
        if q_dec <= 0:
            q_dec = d_raw
        return _format_decimal_plain(q_dec)

    @staticmethod
    def compute_okx_contracts_str(amount_usd: float, price: float, spec: dict[str, float]) -> str:
        """严格按 OKX ctVal / lotSz / minSz 计算合规十进制张数字符串（支持小数张，严禁静默放大仓位）。"""
        ct_val = float(spec.get("ctVal") or 1.0)
        lot_sz = float(spec.get("lotSz") or 1.0)
        min_sz = float(spec.get("minSz") or 1.0)
        px = float(price)
        if not math.isfinite(px) or px <= 0 or not math.isfinite(ct_val) or ct_val <= 0:
            raise ValueError("无效的合约面值或成交价格")
        d_amt = Decimal(str(float(amount_usd)))
        d_px = Decimal(str(px))
        d_ct = Decimal(str(ct_val))
        d_step = Decimal(str(lot_sz if lot_sz > 0 else 1.0)).normalize()
        d_min = Decimal(str(min_sz if min_sz > 0 else lot_sz)).normalize()
        raw_ct = (d_amt / d_px) / d_ct
        steps = (raw_ct / d_step).to_integral_value(rounding=ROUND_FLOOR)
        q_dec = (steps * d_step).normalize()
        if q_dec < d_min or q_dec <= 0:
            min_usd = float(d_min * d_ct * d_px)
            raise ValueError(
                f"下单金额 ${amount_usd:.2f} 低于 OKX 最小合约张数门槛 ${min_usd:.2f} "
                f"(minSz={min_sz:g}, ctVal={ct_val:g})，已拦截以防隐性超额开仓"
            )
        return _format_decimal_plain(q_dec)

    @staticmethod
    def compute_okx_contracts(amount_usd: float, price: float, spec: dict[str, float]) -> int | float:
        """返回精确的 OKX 合约张数（整数张返回 int，小数张返回精确 float，绝不强行凑整为 1 张）。"""
        sz_str = OKXLiveConnector.compute_okx_contracts_str(amount_usd, price, spec)
        d = Decimal(sz_str)
        return int(d) if d == d.to_integral_value() else float(d)

    async def _ensure_leverage(self, inst_id: str, leverage: float) -> None:
        target_lev = int(max(1, min(40, round(float(leverage)))))
        if self._synced_leverage.get(inst_id) == target_lev:
            return
        body = json.dumps({"instId": inst_id, "lever": str(target_lev), "mgnMode": "cross"})
        path = "/api/v5/account/set-leverage"
        resp = await self._client.post(f"{self.BASE_URL}{path}", headers=self._sign_headers("POST", path, body), content=body)
        data = resp.json()
        if data.get("code") == "0":
            self._synced_leverage[inst_id] = target_lev
        else:
            logger.warning("OKX set-leverage failed (%s -> %sx): %s", inst_id, target_lev, data.get("msg"))

    async def place_order(
        self,
        coin: str,
        side: str,
        order_type: str,
        amount_usd: float,
        market_price: float,
        leverage: float,
        limit_price: float | None = None,
        reduce_only: bool = False,
        contracts_override: float | str | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        c = coin.upper()
        inst_id = f"{c}-USDT-SWAP"
        otype = _assert_live_order_type(order_type)
        spec = await self.market.get_okx_instrument_spec(c)
        tick_sz = float(spec.get("tickSz") or 0.01)
        if contracts_override is not None:
            sz_str = self.quantize_okx_contracts(float(contracts_override), spec, enforce_min=not reduce_only)
        else:
            px = float(limit_price) if (otype == "LIMIT" and limit_price) else float(market_price)
            if px <= 0:
                raise ValueError(f"无法获取 {c} 当前价格")
            sz_str = self.compute_okx_contracts_str(amount_usd, px, spec)

        if not reduce_only:
            await self._ensure_leverage(inst_id, leverage)

        is_buy = side.upper() == "BUY"
        if otype == "PROTECTED_IOC":
            bps = float(self.settings.data.get("max_slippage_bps", 25.0)) / 10000.0
            cap_px = market_price * (1.0 + bps) if is_buy else market_price * (1.0 - bps)
            ord_type = "ioc"
            px_to_send: str | None = quantize_okx_price(cap_px, tick_sz, round_mode="down" if is_buy else "up")
        elif otype == "PULLBACK_MAKER":
            ord_type = "post_only"
            raw_m = float(limit_price) if limit_price else (market_price * (0.994 if is_buy else 1.006))
            px_to_send = quantize_okx_price(raw_m, tick_sz, round_mode="down" if is_buy else "up")
        elif otype == "LIMIT":
            if not limit_price or float(limit_price) <= 0:
                raise ValueError("限价单必须指定大于 0 的委托价格")
            ord_type = "limit"
            px_to_send = quantize_okx_price(float(limit_price), tick_sz, round_mode="nearest")
        elif otype == "MARKET":
            ord_type = "market"
            px_to_send = None
        else:
            raise ValueError(f"OKX 实盘不支持的委托类型: {otype}")

        payload: dict[str, Any] = {
            "instId": inst_id,
            "tdMode": "cross",
            "side": side.lower(),
            "ordType": ord_type,
            "sz": sz_str,
            "reduceOnly": bool(reduce_only),
        }
        if px_to_send:
            payload["px"] = px_to_send

        algo: dict[str, str] = {}
        if not reduce_only:
            if tp_price is not None and float(tp_price) > 0:
                algo["tpTriggerPx"] = quantize_okx_price(float(tp_price), tick_sz, round_mode="nearest")
                algo["tpOrdPx"] = "-1"
                algo["tpTriggerPxType"] = "mark"
            if sl_price is not None and float(sl_price) > 0:
                algo["slTriggerPx"] = quantize_okx_price(float(sl_price), tick_sz, round_mode="nearest")
                algo["slOrdPx"] = "-1"
                algo["slTriggerPxType"] = "mark"
            if algo:
                payload["attachAlgoOrds"] = [algo]

        body = json.dumps(payload)
        path = "/api/v5/trade/order"
        resp = await self._client.post(f"{self.BASE_URL}{path}", headers=self._sign_headers("POST", path, body), content=body)
        data = resp.json()
        if data.get("code") != "0":
            raise ValueError(f"OKX 下单失败: {data.get('msg')} {data.get('data')}")
        rows = data.get("data") or []
        for row in rows:
            if isinstance(row, dict) and str(row.get("sCode") or "0") != "0":
                raise ValueError(f"OKX 委托被交易所拒绝 ({row.get('sCode')}): {row.get('sMsg') or row}")
        is_resting = otype in ("LIMIT", "PULLBACK_MAKER")
        return {
            "ok": True,
            "venue": "okx",
            "sz": sz_str,
            "order_status": "RESTING" if is_resting else "SUBMITTED",
            "is_resting": is_resting,
            "tpsl_attached": bool(algo),
            "result": rows,
            "account": self._last_account_snap or await self.get_account_snapshot(),
        }

    async def close_position(self, coin: str, market_price: float, pct: float = 100.0) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = coin.upper()
        pos = next((p for p in snap["positions"] if p["coin"] == c), None)
        if not pos:
            raise ValueError(f"OKX 当前无 {c} 持仓")
        ratio = max(0.01, min(1.0, float(pct) / 100.0))
        pos_qty = Decimal(str(pos["qty"]))
        close_qty = float(pos_qty) if ratio >= 0.999 else float(pos_qty * Decimal(str(ratio)))
        close_side = "sell" if pos["side"] == "LONG" else "buy"
        return await self.place_order(c, close_side, "MARKET", 0.0, market_price, pos["leverage"], reduce_only=True, contracts_override=close_qty)

    async def reverse_position(self, coin: str, market_price: float) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = coin.upper()
        pos = next((p for p in snap["positions"] if p["coin"] == c), None)
        if not pos:
            raise ValueError(f"OKX 当前无 {c} 持仓，无法反手")
        pos_qty = Decimal(str(pos["qty"]))
        rev_side = "sell" if pos["side"] == "LONG" else "buy"
        try:
            return await self.place_order(c, rev_side, "MARKET", 0.0, market_price, pos["leverage"], reduce_only=False, contracts_override=float(pos_qty * Decimal("2")))
        except ValueError as e:
            if "posSide" not in str(e) and "51000" not in str(e):
                raise
            await self.place_order(c, rev_side, "MARKET", 0.0, market_price, pos["leverage"], reduce_only=True, contracts_override=float(pos_qty))
            return await self.place_order(c, rev_side, "MARKET", 0.0, market_price, pos["leverage"], reduce_only=False, contracts_override=float(pos_qty))


class HyperliquidLiveConnector:
    """Hyperliquid 非托管链上实盘连接器（Pre-Armed 热签名器单例 + 5位有效数字合规量化 + 2x 原子反手）。"""

    def __init__(self, settings: SettingsStore, market_adapter: MarketAdapter) -> None:
        self.settings = settings
        self.market = market_adapter
        self._cached_exchange_key: tuple[str, str] | None = None
        self._cached_exchange: Any = None
        self._synced_leverage: dict[str, int] = {}
        self._exec_lock = threading.Lock()
        self._last_account_snap: dict[str, Any] | None = None

    async def prewarm(self) -> None:
        """后台预热 HLExchange 单例（避免首单承受 2 次同步 meta HTTP 握手冷启动延迟）。"""
        if not HL_SDK_AVAILABLE:
            return
        if not self.settings.data.get("hl_agent_private_key", "").strip():
            return
        try:
            await asyncio.to_thread(self._build_exchange)
        except Exception as e:
            logger.debug("HL exchange prewarm skipped: %s", e)

    async def get_account_snapshot(self) -> dict[str, Any]:
        addr = self.settings.data.get("hl_wallet_address", "").strip()
        if not addr:
            raise ValueError("请先在设置中填写 Hyperliquid 主钱包地址（0x...）")
        state = await self.market.get_hl_wallet_state(addr)
        ring_prices = self.market.price_ring.latest_prices()
        pos_list = []
        for p in state["positions"]:
            live_mark = float(ring_prices.get(p["coin"]) or 0.0) or float(p["entry_price"])
            pos_list.append(
                {
                    "key": f"hyperliquid:{p['coin']}",
                    "venue": "hyperliquid",
                    "coin": p["coin"],
                    "side": p["side"],
                    "qty": p["size"],
                    "entry_price": p["entry_price"],
                    "mark_price": live_mark,
                    "notional_usd": p["position_value_usd"],
                    "leverage": p["leverage"],
                    "liq_price": p["liquidation_price"],
                    "unrealized_pnl": p["unrealized_pnl"],
                    "roe_pct": p["roe_pct"],
                    "tp_price": None,
                    "sl_price": None,
                }
            )
        snap = {
            "mode": "hyperliquid",
            "address": addr,
            "equity": state["account_value"],
            "available_balance": state["withdrawable"],
            "used_margin": state["total_margin_used"],
            "unrealized_pnl": round(sum(p["unrealized_pnl"] for p in pos_list), 2),
            "positions": pos_list,
            "open_orders": [],
            "fills": [],
            "twap_tasks": [],
        }
        self._last_account_snap = snap
        return snap

    def _build_exchange(self) -> Any:
        if not HL_SDK_AVAILABLE:
            raise ValueError("未安装 hyperliquid-python-sdk，请先执行 .venv/bin/pip install hyperliquid-python-sdk")
        pk = self.settings.data.get("hl_agent_private_key", "").strip()
        addr = self.settings.data.get("hl_wallet_address", "").strip()
        if not pk:
            raise ValueError("请在设置中填入 Hyperliquid Agent Wallet 私钥（仅签名下单、无提币权限）")
        cache_key = (pk, addr)
        if self._cached_exchange is not None and self._cached_exchange_key == cache_key:
            return self._cached_exchange
        wallet = EthAccount.from_key(pk)
        ex = HLExchange(wallet, hl_constants.MAINNET_API_URL, account_address=addr or None)
        self._cached_exchange_key = cache_key
        self._cached_exchange = ex
        self._synced_leverage.clear()
        return ex

    @staticmethod
    def _assert_hl_order_accepted(result: Any, action: str = "下单") -> dict[str, Any]:
        """严格校验 Hyperliquid 交易所回执，杜绝拒单/保证金不足/滑点越界却返回 ok=True。"""
        if not isinstance(result, dict):
            raise ValueError(f"Hyperliquid {action}返回异常格式: {result}")
        if result.get("status") != "ok":
            err = result.get("response") or result
            raise ValueError(f"Hyperliquid {action}失败: {err}")
        resp = result.get("response")
        if isinstance(resp, str):
            raise ValueError(f"Hyperliquid {action}被拒绝: {resp}")
        if isinstance(resp, dict):
            data = resp.get("data")
            if isinstance(data, dict) and "statuses" in data:
                statuses = data.get("statuses")
                if not isinstance(statuses, list) or len(statuses) == 0:
                    raise ValueError(f"Hyperliquid {action}无有效委托回执: {result}")
                errors = [
                    str(st["error"])
                    for st in statuses
                    if isinstance(st, dict) and st.get("error")
                ]
                if errors:
                    raise ValueError(f"Hyperliquid {action}被交易所拒绝: {'; '.join(errors)}")
        return result

    def _cancel_coin_orders_sync(self, exchange: Any, coin: str) -> tuple[int, str | None]:
        """撤销 Hyperliquid 指定标的的全部未结挂单与遗留止盈/止损触发单，防止平仓或反手后误平新仓。"""
        addr = (
            self.settings.data.get("hl_wallet_address", "").strip()
            or getattr(exchange, "account_address", "")
            or getattr(getattr(exchange, "wallet", None), "address", "")
        )
        info = getattr(exchange, "info", None)
        if not addr or info is None:
            return 0, None
        dex = coin.split(":", 1)[0] if ":" in coin else ""
        try:
            orders: Any = []
            if hasattr(info, "frontend_open_orders"):
                try:
                    orders = info.frontend_open_orders(addr, dex=dex) if dex else info.frontend_open_orders(addr)
                except TypeError:
                    orders = info.frontend_open_orders(addr)
            elif hasattr(info, "open_orders"):
                orders = info.open_orders(addr)
            cancelled = 0
            target_up = coin.upper()
            for o in (orders or []):
                if not isinstance(o, dict):
                    continue
                if str(o.get("coin") or "").upper() != target_up:
                    continue
                oid = o.get("oid")
                if oid is None:
                    continue
                exchange.cancel(coin, int(oid))
                cancelled += 1
            return cancelled, None
        except Exception as e:
            logger.warning("HL 撤销旧保护单失败 (%s): %s", coin, e)
            return 0, f"平仓/反手后撤销 Hyperliquid 旧保护单异常，请立即核对挂单：{e}"

    async def place_order(
        self,
        coin: str,
        side: str,
        order_type: str,
        amount_usd: float,
        market_price: float,
        leverage: float,
        limit_price: float | None = None,
        reduce_only: bool = False,
        qty_override: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        c_up = self.market.resolve_hl_coin(coin)
        otype = _assert_live_order_type(order_type)
        detail = await self.market.get_market_detail("hyperliquid", c_up)
        sz_dec = int(detail.get("sz_decimals") or 3)
        px = float(limit_price) if (otype == "LIMIT" and limit_price) else float(market_price)
        if px <= 0:
            raise ValueError(f"无法获取 {c_up} 当前价格")
        if otype == "LIMIT" and (not limit_price or float(limit_price) <= 0):
            raise ValueError("限价单必须指定大于 0 的委托价格")
        sz = round(float(qty_override), sz_dec) if qty_override is not None else round(float(amount_usd) / px, sz_dec)
        if sz <= 0:
            raise ValueError("换算后的下单币数量过小")
        is_buy = side.upper() == "BUY"
        target_lev = int(max(1, min(40, leverage)))

        def _sync_exec() -> tuple[Any, bool, list[dict[str, Any]], list[str]]:
            with self._exec_lock:
                exchange = self._build_exchange()
                if (not reduce_only) and self._synced_leverage.get(c_up) != target_lev:
                    try:
                        exchange.update_leverage(target_lev, c_up, is_cross=True)
                        self._synced_leverage[c_up] = target_lev
                    except Exception:
                        pass
                if otype == "LIMIT":
                    q_px = quantize_hl_price(px, sz_dec, round_mode="nearest")
                    main_res = exchange.order(c_up, is_buy, sz, q_px, {"limit": {"tif": "Gtc"}}, reduce_only=reduce_only)
                elif otype == "PULLBACK_MAKER":
                    raw_m = float(limit_price) if limit_price else (market_price * (0.994 if is_buy else 1.006))
                    q_px = quantize_hl_price(raw_m, sz_dec, round_mode="down" if is_buy else "up")
                    main_res = exchange.order(c_up, is_buy, sz, q_px, {"limit": {"tif": "Alo"}}, reduce_only=reduce_only)
                elif otype == "PROTECTED_IOC":
                    bps = float(self.settings.data.get("max_slippage_bps", 25.0)) / 10000.0
                    raw_cap = market_price * (1.0 + bps if is_buy else 1.0 - bps)
                    cap_px = quantize_hl_price(raw_cap, sz_dec, round_mode="down" if is_buy else "up")
                    main_res = exchange.order(c_up, is_buy, sz, cap_px, {"limit": {"tif": "Ioc"}}, reduce_only=reduce_only)
                elif otype == "MARKET":
                    q_mkt_px = quantize_hl_price(px, sz_dec, round_mode="nearest")
                    main_res = exchange.market_open(c_up, is_buy, sz, px=q_mkt_px, slippage=0.01) if not reduce_only else exchange.market_close(c_up, sz=sz)
                else:
                    raise ValueError(f"Hyperliquid 实盘不支持的委托类型: {otype}")

                self._assert_hl_order_accepted(main_res, action="下单")

                statuses = (((main_res.get("response") or {}).get("data") or {}).get("statuses") or [])
                first_st = statuses[0] if statuses and isinstance(statuses[0], dict) else {}
                is_filled = "filled" in first_st
                is_resting = ("resting" in first_st) or (otype in ("LIMIT", "PULLBACK_MAKER") and not is_filled)

                tpsl_results: list[dict[str, Any]] = []
                tpsl_errors: list[str] = []
                has_tpsl_req = (tp_price is not None and float(tp_price) > 0) or (sl_price is not None and float(sl_price) > 0)
                if (not reduce_only) and has_tpsl_req:
                    if is_resting:
                        tpsl_errors.append("限价/Maker 挂单尚未成交，暂不预发独立 reduce_only 止损单以防拒单；请成交后在交易所挂止损，或改用市价/保护IOC自动附带止损")
                    else:
                        for tag, raw_trig in (("sl", sl_price), ("tp", tp_price)):
                            if raw_trig is None or float(raw_trig) <= 0:
                                continue
                            try:
                                trig_px = quantize_hl_price(float(raw_trig), sz_dec, round_mode="nearest")
                                sub_res = exchange.order(
                                    c_up,
                                    not is_buy,
                                    sz,
                                    trig_px,
                                    {"trigger": {"isMarket": True, "triggerPx": trig_px, "tpsl": tag}},
                                    reduce_only=True,
                                )
                                self._assert_hl_order_accepted(sub_res, action="止损单" if tag == "sl" else "止盈单")
                                tpsl_results.append({"type": tag, "trigger_px": trig_px, "result": sub_res})
                            except Exception as sub_err:
                                logger.warning("HL 原生 %s 触发单挂单失败 (%s): %s", tag.upper(), c_up, sub_err)
                                tpsl_errors.append(f"{tag.upper()} 挂单失败: {sub_err}")
                return main_res, is_resting, tpsl_results, tpsl_errors

        result, is_resting, tpsl_results, tpsl_errors = await asyncio.to_thread(_sync_exec)
        out: dict[str, Any] = {
            "ok": True,
            "venue": "hyperliquid",
            "order_status": "RESTING" if is_resting else "FILLED",
            "is_resting": is_resting,
            "result": result,
            "tpsl_orders": tpsl_results,
            "tpsl_attached": bool(tpsl_results) and not tpsl_errors,
            "account": self._last_account_snap or await self.get_account_snapshot(),
        }
        if tpsl_errors:
            out["tpsl_warning"] = ("；".join(tpsl_errors)) if is_resting else ("主单已成交，但交易所保护单存在异常，请立即核对：" + "；".join(tpsl_errors))
        return out

    async def close_position(self, coin: str, pct: float = 100.0) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = self.market.resolve_hl_coin(coin)
        pos = next((p for p in snap["positions"] if str(p["coin"]).upper() == c.upper()), None)
        if not pos:
            raise ValueError(f"Hyperliquid 当前无 {c} 持仓")
        detail = await self.market.get_market_detail("hyperliquid", c)
        sz_dec = int(detail.get("sz_decimals") or 3)
        ratio = max(0.01, min(1.0, float(pct) / 100.0))
        is_full_close = ratio >= 0.999
        close_sz = None if is_full_close else round(float(pos["qty"]) * ratio, sz_dec)

        def _sync_close() -> tuple[Any, int, str | None]:
            with self._exec_lock:
                exchange = self._build_exchange()
                res = exchange.market_close(c, sz=close_sz) if close_sz else exchange.market_close(c)
                self._assert_hl_order_accepted(res, action="平仓")
                cancelled_cnt = 0
                cancel_warn: str | None = None
                if is_full_close:
                    cancelled_cnt, cancel_warn = self._cancel_coin_orders_sync(exchange, c)
                return res, cancelled_cnt, cancel_warn

        result, cancelled_cnt, cancel_warn = await asyncio.to_thread(_sync_close)
        out: dict[str, Any] = {
            "ok": True,
            "venue": "hyperliquid",
            "realized_pnl": 0.0,
            "cancelled_protection_orders": cancelled_cnt,
            "result": result,
            "account": snap,
        }
        if cancel_warn:
            out["tpsl_warning"] = cancel_warn
        return out

    async def reverse_position(self, coin: str, market_price: float) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = self.market.resolve_hl_coin(coin)
        pos = next((p for p in snap["positions"] if str(p["coin"]).upper() == c.upper()), None)
        if not pos:
            raise ValueError(f"Hyperliquid 当前无 {c} 持仓，无法反手")

        def _sync_cancel_before_rev() -> tuple[int, str | None]:
            with self._exec_lock:
                exchange = self._build_exchange()
                return self._cancel_coin_orders_sync(exchange, c)

        cancelled_cnt, cancel_warn = await asyncio.to_thread(_sync_cancel_before_rev)
        rev_side = "SELL" if pos["side"] == "LONG" else "BUY"
        qty_2x = float(pos["qty"]) * 2.0
        res = await self.place_order(c, rev_side, "MARKET", qty_2x * float(market_price), market_price, float(pos["leverage"]), reduce_only=False, qty_override=qty_2x)
        res["cancelled_protection_orders"] = cancelled_cnt
        if cancel_warn:
            res["tpsl_warning"] = cancel_warn
        return res


class BinanceFuturesConnector:
    """Binance U 本位永续合约（USDT-M Futures）HMAC-SHA256 签名连接器（含测试网、加密与美股永续、平仓与 2x 反手）。"""

    TESTNET_URL = "https://testnet.binancefuture.com"

    def __init__(self, settings: SettingsStore, market_adapter: MarketAdapter) -> None:
        self.settings = settings
        self.market = market_adapter
        self._client = httpx.AsyncClient(
            timeout=10.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._synced_leverage: dict[str, int] = {}
        self._last_account_snap: dict[str, Any] | None = None

    async def close(self) -> None:
        await self._client.aclose()

    def _base_url(self) -> str:
        if self.settings.data.get("binance_testnet", True):
            return self.TESTNET_URL
        return (self.settings.data.get("binance_fapi_url") or "https://fapi.binance.com").rstrip("/")

    def _signed_request(self, params: dict[str, Any]) -> tuple[str, dict[str, str]]:
        api_key = str(self.settings.data.get("binance_api_key") or "").strip()
        secret = str(self.settings.data.get("binance_secret_key") or "").strip()
        if not (api_key and secret):
            raise ValueError("尚未配置 Binance API Key / Secret Key")
        p = {k: v for k, v in params.items() if v is not None}
        p["recvWindow"] = 5000
        p["timestamp"] = int(time.time() * 1000)
        qs = urlencode(p)
        sig = hmac.new(secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{qs}&signature={sig}", {"X-MBX-APIKEY": api_key}

    async def _req(self, method: str, path: str, params: dict[str, Any]) -> Any:
        qs, headers = self._signed_request(params)
        url = f"{self._base_url()}{path}?{qs}"
        resp = await self._client.request(method.upper(), url, headers=headers)
        data = resp.json()
        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("code") is not None and int(data.get("code", 0)) < 0):
            raise ValueError(f"Binance 永续请求失败 ({resp.status_code}): {data}")
        return data

    async def get_account_snapshot(self) -> dict[str, Any]:
        acct, pos_rows = await asyncio.gather(
            self._req("GET", "/fapi/v2/account", {}),
            self._req("GET", "/fapi/v2/positionRisk", {}),
        )
        equity = float(acct.get("totalMarginBalance") or acct.get("totalWalletBalance") or 0.0)
        avail = float(acct.get("availableBalance") or 0.0)
        upnl = float(acct.get("totalUnrealizedProfit") or 0.0)
        positions: list[dict[str, Any]] = []
        for row in (pos_rows or []):
            amt = float(row.get("positionAmt") or 0.0)
            if abs(amt) <= 1e-12:
                continue
            sym = str(row.get("symbol") or "").upper()
            coin = sym[:-4] if sym.endswith("USDT") else sym
            entry = float(row.get("entryPrice") or 0.0)
            mark = float(row.get("markPrice") or entry)
            lev = max(1.0, float(row.get("leverage") or 1.0))
            ntl = abs(amt) * mark
            row_upnl = float(row.get("unRealizedProfit") or 0.0)
            margin = ntl / lev if lev > 0 else ntl
            liq = float(row.get("liquidationPrice") or 0.0)
            positions.append(
                {
                    "key": f"binance_perp:{coin}",
                    "venue": "binance_perp",
                    "coin": coin,
                    "side": "LONG" if amt > 0 else "SHORT",
                    "qty": abs(amt),
                    "entry_price": entry,
                    "mark_price": mark,
                    "notional_usd": round(ntl, 2),
                    "leverage": lev,
                    "liq_price": liq if liq > 0 else None,
                    "unrealized_pnl": round(row_upnl, 2),
                    "roe_pct": round((row_upnl / margin * 100.0), 2) if margin > 0 else 0.0,
                    "tp_price": None,
                    "sl_price": None,
                }
            )
        snap = {
            "mode": "binance_perp",
            "simulated": bool(self.settings.data.get("binance_testnet", True)),
            "equity": round(equity, 2),
            "available_balance": round(avail, 2),
            "used_margin": round(max(0.0, equity - avail), 2),
            "unrealized_pnl": round(upnl, 2),
            "positions": positions,
            "open_orders": [],
            "fills": [],
            "twap_tasks": [],
        }
        self._last_account_snap = snap
        return snap

    async def _ensure_leverage(self, symbol: str, leverage: float) -> None:
        target = int(max(1, min(50, round(float(leverage)))))
        if self._synced_leverage.get(symbol) == target:
            return
        try:
            await self._req("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": target})
            self._synced_leverage[symbol] = target
        except Exception as e:
            logger.warning("Binance set leverage failed (%s -> %sx): %s", symbol, target, e)

    async def cancel_coin_protection_orders(self, coin: str) -> str | None:
        """全平/反手时清理 Binance 永续该标的遗留的条件保护单（/fapi/v1/algoOpenOrders）与未结挂单（/fapi/v1/allOpenOrders）。"""
        sym = f"{coin.upper()}USDT"
        errs: list[str] = []
        for path in ("/fapi/v1/algoOpenOrders", "/fapi/v1/allOpenOrders"):
            try:
                await self._req("DELETE", path, {"symbol": sym})
            except Exception as e:
                msg = str(e)
                if "-2011" not in msg and "No open" not in msg:
                    logger.warning("Binance 永续清理旧保护单失败 (%s %s): %s", path, sym, e)
                    errs.append(f"{path}: {e}")
        if errs:
            return "平仓/反手后清理 Binance 旧保护单异常，请立即核对挂单：" + "；".join(errs)
        return None

    async def place_order(
        self,
        coin: str,
        side: str,
        order_type: str,
        amount_usd: float,
        market_price: float,
        leverage: float,
        limit_price: float | None = None,
        reduce_only: bool = False,
        qty_override: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        c = coin.upper()
        sym = f"{c}USDT"
        otype = _assert_live_order_type(order_type)
        spec = await self.market.get_binance_instrument_spec("binance_perp", c)
        tick_sz = float(spec.get("tickSize") or 0.01)
        if otype == "LIMIT" and (not limit_price or float(limit_price) <= 0):
            raise ValueError("限价单必须指定大于 0 的委托价格")
        px = float(limit_price) if (otype == "LIMIT" and limit_price) else float(market_price)
        qty_str = quantize_binance_qty(
            amount_usd, px, spec, qty_override=qty_override, enforce_min_notional=not reduce_only
        )
        if not reduce_only:
            await self._ensure_leverage(sym, leverage)

        is_buy = side.upper() == "BUY"
        params: dict[str, Any] = {
            "symbol": sym,
            "side": "BUY" if is_buy else "SELL",
            "quantity": qty_str,
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        if otype == "PROTECTED_IOC":
            bps = float(self.settings.data.get("max_slippage_bps", 25.0)) / 10000.0
            cap_px = market_price * (1.0 + bps) if is_buy else market_price * (1.0 - bps)
            params["type"] = "LIMIT"
            params["timeInForce"] = "IOC"
            params["price"] = quantize_binance_price(cap_px, tick_sz, round_mode="down" if is_buy else "up")
        elif otype == "PULLBACK_MAKER":
            raw_m = float(limit_price) if limit_price else (market_price * (0.994 if is_buy else 1.006))
            params["type"] = "LIMIT"
            params["timeInForce"] = "GTX"
            params["price"] = quantize_binance_price(raw_m, tick_sz, round_mode="down" if is_buy else "up")
        elif otype == "LIMIT":
            params["type"] = "LIMIT"
            params["timeInForce"] = "GTC"
            params["price"] = quantize_binance_price(float(limit_price), tick_sz, round_mode="nearest")
        elif otype == "MARKET":
            params["type"] = "MARKET"
        else:
            raise ValueError(f"Binance 永续不支持的委托类型: {otype}")

        result = await self._req("POST", "/fapi/v1/order", params)
        main_status = str(result.get("status") or "").upper() if isinstance(result, dict) else ""
        is_resting = (otype in ("LIMIT", "PULLBACK_MAKER")) and (main_status != "FILLED")

        tpsl_orders: list[dict[str, Any]] = []
        tpsl_errors: list[str] = []
        has_tpsl_req = (sl_price is not None and float(sl_price) > 0) or (tp_price is not None and float(tp_price) > 0)
        if (not reduce_only) and has_tpsl_req:
            if is_resting:
                tpsl_errors.append("限价/Maker 委托已挂出（尚未成交），暂不预发独立 reduceOnly 止损单以防拒单；请成交后在交易所设置止损，或改用市价/保护IOC自动挂止损")
            else:
                close_side = "SELL" if is_buy else "BUY"
                for tag, bn_type, raw_trig in (
                    ("sl", "STOP_MARKET", sl_price),
                    ("tp", "TAKE_PROFIT_MARKET", tp_price),
                ):
                    if raw_trig is None or float(raw_trig) <= 0:
                        continue
                    try:
                        trig_px = quantize_binance_price(float(raw_trig), tick_sz, round_mode="nearest")
                        sub_res = await self._req(
                            "POST",
                            "/fapi/v1/algoOrder",
                            {
                                "algoType": "CONDITIONAL",
                                "symbol": sym,
                                "side": close_side,
                                "type": bn_type,
                                "triggerPrice": trig_px,
                                "quantity": qty_str,
                                "reduceOnly": "true",
                                "workingType": "MARK_PRICE",
                            },
                        )
                        tpsl_orders.append({"type": tag, "triggerPrice": trig_px, "result": sub_res})
                    except Exception as sub_err:
                        logger.warning("Binance 永续原生 %s Algo单挂单失败 (%s): %s", bn_type, sym, sub_err)
                        tpsl_errors.append(f"{tag.upper()} 挂单失败: {sub_err}")

        out: dict[str, Any] = {
            "ok": True,
            "venue": "binance_perp",
            "order_status": "RESTING" if is_resting else (main_status or "SUBMITTED"),
            "is_resting": is_resting,
            "result": result,
            "tpsl_orders": tpsl_orders,
            "tpsl_attached": bool(tpsl_orders) and not tpsl_errors,
            "account": self._last_account_snap or await self.get_account_snapshot(),
        }
        if tpsl_errors:
            out["tpsl_warning"] = ("；".join(tpsl_errors)) if is_resting else ("主单已成交，但交易所保护单存在异常，请立即核对：" + "；".join(tpsl_errors))
        return out

    async def close_position(self, coin: str, market_price: float, pct: float = 100.0) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = coin.upper()
        pos = next((p for p in snap["positions"] if p["coin"] == c), None)
        if not pos:
            raise ValueError(f"Binance 永续当前无 {c} 持仓")
        ratio = max(0.01, min(1.0, float(pct) / 100.0))
        is_full_close = ratio >= 0.999
        close_qty = float(pos["qty"]) * ratio
        close_side = "SELL" if pos["side"] == "LONG" else "BUY"
        res = await self.place_order(c, close_side, "MARKET", close_qty * market_price, market_price, pos["leverage"], reduce_only=True, qty_override=close_qty)
        if is_full_close:
            cancel_warn = await self.cancel_coin_protection_orders(c)
            if cancel_warn:
                res["tpsl_warning"] = cancel_warn
        return res

    async def reverse_position(self, coin: str, market_price: float) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = coin.upper()
        pos = next((p for p in snap["positions"] if p["coin"] == c), None)
        if not pos:
            raise ValueError(f"Binance 永续当前无 {c} 持仓，无法反手")
        cancel_warn = await self.cancel_coin_protection_orders(c)
        qty = float(pos["qty"])
        rev_side = "SELL" if pos["side"] == "LONG" else "BUY"
        try:
            res = await self.place_order(c, rev_side, "MARKET", qty * 2.0 * market_price, market_price, pos["leverage"], reduce_only=False, qty_override=qty * 2.0)
        except ValueError:
            await self.place_order(c, rev_side, "MARKET", qty * market_price, market_price, pos["leverage"], reduce_only=True, qty_override=qty)
            res = await self.place_order(c, rev_side, "MARKET", qty * market_price, market_price, pos["leverage"], reduce_only=False, qty_override=qty)
        if cancel_warn:
            res["tpsl_warning"] = cancel_warn
        return res


class BinanceSpotConnector:
    """Binance 现货（Spot）HMAC-SHA256 签名连接器（含测试网、精确 quoteOrderQty 买入与现货持仓估值）。"""

    TESTNET_URL = "https://testnet.binance.vision"

    def __init__(self, settings: SettingsStore, market_adapter: MarketAdapter) -> None:
        self.settings = settings
        self.market = market_adapter
        self._client = httpx.AsyncClient(
            timeout=10.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._last_account_snap: dict[str, Any] | None = None

    async def close(self) -> None:
        await self._client.aclose()

    def _base_url(self) -> str:
        if self.settings.data.get("binance_testnet", True):
            return self.TESTNET_URL
        return (self.settings.data.get("binance_spot_url") or "https://api.binance.com").rstrip("/")

    def _signed_request(self, params: dict[str, Any]) -> tuple[str, dict[str, str]]:
        api_key = str(self.settings.data.get("binance_api_key") or "").strip()
        secret = str(self.settings.data.get("binance_secret_key") or "").strip()
        if not (api_key and secret):
            raise ValueError("尚未配置 Binance API Key / Secret Key")
        p = {k: v for k, v in params.items() if v is not None}
        p["recvWindow"] = 5000
        p["timestamp"] = int(time.time() * 1000)
        qs = urlencode(p)
        sig = hmac.new(secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{qs}&signature={sig}", {"X-MBX-APIKEY": api_key}

    async def _req(self, method: str, path: str, params: dict[str, Any]) -> Any:
        qs, headers = self._signed_request(params)
        url = f"{self._base_url()}{path}?{qs}"
        resp = await self._client.request(method.upper(), url, headers=headers)
        data = resp.json()
        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("code") is not None and int(data.get("code", 0)) < 0):
            raise ValueError(f"Binance 现货请求失败 ({resp.status_code}): {data}")
        return data

    async def get_account_snapshot(self) -> dict[str, Any]:
        acct, prices = await asyncio.gather(
            self._req("GET", "/api/v3/account", {}),
            self.market.get_prices_map("binance_spot"),
        )
        usdt_free = 0.0
        usdt_total = 0.0
        positions: list[dict[str, Any]] = []
        assets_val = 0.0
        for b in (acct.get("balances") or []):
            asset = str(b.get("asset") or "").upper()
            free = float(b.get("free") or 0.0)
            locked = float(b.get("locked") or 0.0)
            tot = free + locked
            if tot <= 1e-12:
                continue
            if asset == "USDT":
                usdt_free = free
                usdt_total = tot
                continue
            px = float(prices.get(asset) or 0.0)
            val = tot * px
            if val < 1.0:
                continue
            assets_val += val
            positions.append(
                {
                    "key": f"binance_spot:{asset}",
                    "venue": "binance_spot",
                    "coin": asset,
                    "side": "LONG",
                    "qty": tot,
                    "entry_price": px,
                    "mark_price": px,
                    "notional_usd": round(val, 2),
                    "leverage": 1.0,
                    "liq_price": None,
                    "unrealized_pnl": 0.0,
                    "roe_pct": 0.0,
                    "tp_price": None,
                    "sl_price": None,
                }
            )
        positions.sort(key=lambda x: x["notional_usd"], reverse=True)
        equity = usdt_total + assets_val
        snap = {
            "mode": "binance_spot",
            "simulated": bool(self.settings.data.get("binance_testnet", True)),
            "equity": round(equity, 2),
            "available_balance": round(usdt_free, 2),
            "used_margin": round(assets_val, 2),
            "unrealized_pnl": 0.0,
            "positions": positions,
            "open_orders": [],
            "fills": [],
            "twap_tasks": [],
        }
        self._last_account_snap = snap
        return snap

    async def place_order(
        self,
        coin: str,
        side: str,
        order_type: str,
        amount_usd: float,
        market_price: float,
        limit_price: float | None = None,
        qty_override: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        c = coin.upper()
        sym = f"{c}USDT"
        otype = _assert_live_order_type(order_type)
        spec = await self.market.get_binance_instrument_spec("binance_spot", c)
        tick_sz = float(spec.get("tickSize") or 0.01)
        min_ntl = float(spec.get("minNotional") or 5.0)
        if otype == "LIMIT" and (not limit_price or float(limit_price) <= 0):
            raise ValueError("限价单必须指定大于 0 的委托价格")
        is_buy = side.upper() == "BUY"
        params: dict[str, Any] = {
            "symbol": sym,
            "side": "BUY" if is_buy else "SELL",
        }
        if otype == "MARKET" and is_buy and qty_override is None:
            if float(amount_usd) < min_ntl - 1e-6:
                raise ValueError(f"现货买入金额 ${amount_usd:.2f} 低于 Binance 最小名义门槛 ${min_ntl:.2f}，已拦截")
            params["type"] = "MARKET"
            params["quoteOrderQty"] = f"{float(amount_usd):.2f}"
        else:
            px = float(limit_price) if (otype == "LIMIT" and limit_price) else float(market_price)
            qty_str = quantize_binance_qty(
                amount_usd, px, spec, qty_override=qty_override, enforce_min_notional=qty_override is None
            )
            params["quantity"] = qty_str
            if otype == "PROTECTED_IOC":
                bps = float(self.settings.data.get("max_slippage_bps", 25.0)) / 10000.0
                cap_px = market_price * (1.0 + bps) if is_buy else market_price * (1.0 - bps)
                params["type"] = "LIMIT"
                params["timeInForce"] = "IOC"
                params["price"] = quantize_binance_price(cap_px, tick_sz, round_mode="down" if is_buy else "up")
            elif otype == "PULLBACK_MAKER":
                raw_m = float(limit_price) if limit_price else (market_price * (0.994 if is_buy else 1.006))
                params["type"] = "LIMIT_MAKER"
                params["price"] = quantize_binance_price(raw_m, tick_sz, round_mode="down" if is_buy else "up")
            elif otype == "LIMIT":
                params["type"] = "LIMIT"
                params["timeInForce"] = "GTC"
                params["price"] = quantize_binance_price(float(limit_price), tick_sz, round_mode="nearest")
            elif otype == "MARKET":
                params["type"] = "MARKET"
            else:
                raise ValueError(f"Binance 现货不支持的委托类型: {otype}")

        result = await self._req("POST", "/api/v3/order", params)
        main_status = str(result.get("status") or "").upper() if isinstance(result, dict) else ""
        is_resting = (otype in ("LIMIT", "PULLBACK_MAKER")) and (main_status != "FILLED")
        out: dict[str, Any] = {
            "ok": True,
            "venue": "binance_spot",
            "order_status": "RESTING" if is_resting else (main_status or "SUBMITTED"),
            "is_resting": is_resting,
            "result": result,
            "tpsl_attached": False,
            "account": self._last_account_snap or await self.get_account_snapshot(),
        }
        if (tp_price is not None and float(tp_price) > 0) or (sl_price is not None and float(sl_price) > 0):
            out["tpsl_warning"] = "Binance 现货单暂不支持原子附带止盈/止损单，请成交后在交易所挂 OCO 止损保护"
        return out

    async def close_position(self, coin: str, market_price: float, pct: float = 100.0) -> dict[str, Any]:
        snap = await self.get_account_snapshot()
        c = coin.upper()
        pos = next((p for p in snap["positions"] if p["coin"] == c), None)
        if not pos:
            raise ValueError(f"Binance 现货当前无 {c} 持仓余额")
        ratio = max(0.01, min(1.0, float(pct) / 100.0))
        sell_qty = float(pos["qty"]) * ratio
        return await self.place_order(c, "SELL", "MARKET", sell_qty * market_price, market_price, qty_override=sell_qty)


class ExecutionCoordinator:
    """统一协调 Paper / OKX / Hyperliquid / Binance(永续+现货) 多模交易与后台 2 秒风控守护循环。"""

    def __init__(
        self,
        market_adapter: MarketAdapter,
        settings: SettingsStore | None = None,
        paper_state_path: Path = DEFAULT_PAPER_STATE_PATH,
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.market = market_adapter
        self.settings = settings or SettingsStore()
        self.paper = PaperExecutionEngine(state_path=paper_state_path)
        self.okx = OKXLiveConnector(self.settings, market_adapter)
        self.hl = HyperliquidLiveConnector(self.settings, market_adapter)
        self.bn_perp = BinanceFuturesConnector(self.settings, market_adapter)
        self.bn_spot = BinanceSpotConnector(self.settings, market_adapter)
        self.on_event = on_event
        self._task: asyncio.Task[Any] | None = None
        self._running = False
        self._idempotency_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._inflight_idem: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._idem_lock = asyncio.Lock()
        self._acct_lock = asyncio.Lock()
        self._live_risk_path = paper_state_path.with_name("live_risk_state.json")
        self._live_day_anchor: dict[str, tuple[str, float]] = {}
        self._live_kill_switch_unlocked_day: dict[str, str] = {}
        self._live_sync_ticks = 0
        self._load_live_risk_state()

    def _load_live_risk_state(self) -> None:
        if not self._live_risk_path.exists():
            return
        try:
            raw = json.loads(self._live_risk_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                anchors = raw.get("anchors") or {}
                for k, v in anchors.items():
                    if isinstance(v, list) and len(v) == 2 and float(v[1]) > 0:
                        self._live_day_anchor[str(k)] = (str(v[0]), float(v[1]))
                unlocked = raw.get("unlocked_day") or {}
                for k, v in unlocked.items():
                    if v:
                        self._live_kill_switch_unlocked_day[str(k)] = str(v)
        except Exception as e:
            logger.warning("读取实盘风控日内锚点失败: %s", e)

    def _save_live_risk_state(self) -> None:
        try:
            self._live_risk_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "anchors": {k: [d, eq] for k, (d, eq) in self._live_day_anchor.items()},
                "unlocked_day": dict(self._live_kill_switch_unlocked_day),
            }
            self._live_risk_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(self._live_risk_path, 0o600)
            except OSError:
                pass
        except Exception as e:
            logger.warning("持久化实盘风控日内锚点失败: %s", e)

    def _loss_pct(self) -> float:
        return float(self.settings.data.get("daily_max_loss_pct", 3.0))

    def _attach_live_risk_meta(self, mode: str, snap: dict[str, Any]) -> dict[str, Any]:
        """为实盘账户快照注入当日回撤与单日最大亏损熔断状态（磁盘持久化 UTC 日内锚点，重启不重算）。"""
        today = _utc_today_str()
        eq = float(snap.get("equity") or 0.0)
        max_loss = self._loss_pct()
        if eq > 0:
            anc = self._live_day_anchor.get(mode)
            if not anc or anc[0] != today or anc[1] <= 0:
                self._live_day_anchor[mode] = (today, eq)
                self._save_live_risk_state()
                start_eq = eq
            else:
                start_eq = anc[1]
            daily_pnl_pct = round(((eq - start_eq) / start_eq) * 100.0, 2) if start_eq > 0 else 0.0
        else:
            daily_pnl_pct = 0.0
        unlocked = self._live_kill_switch_unlocked_day.get(mode) == today
        triggered = bool(max_loss > 0 and (not unlocked) and daily_pnl_pct <= -abs(max_loss))
        snap["daily_pnl_pct"] = daily_pnl_pct
        snap["daily_max_loss_pct"] = max_loss
        snap["kill_switch_triggered"] = triggered
        snap["live_tpsl_native"] = mode in ("okx", "hyperliquid", "binance_perp")
        return snap

    async def _check_live_kill_switch(self, mode: str) -> None:
        """实盘非减仓开仓 / 反手前强制实时拉取交易所余额执行熔断检查（读不到余额严格 Fail-Closed 拦截）。"""
        max_loss = self._loss_pct()
        if max_loss <= 0:
            return
        today = _utc_today_str()
        if self._live_kill_switch_unlocked_day.get(mode) == today:
            return
        conn_map = {
            "okx": self.okx,
            "hyperliquid": self.hl,
            "binance_perp": self.bn_perp,
            "binance_spot": self.bn_spot,
        }
        conn = conn_map.get(mode)
        if conn is None:
            return
        try:
            snap = await conn.get_account_snapshot()
        except Exception as e:
            raise ValueError(
                f"实盘 ({mode}) 熔断风控校验失败：无法获取实时账户净值（{e}），已 Fail-Closed 拦截开新仓（平仓不受限）"
            ) from e
        eq = float(snap.get("equity") or 0.0)
        if eq <= 0:
            raise ValueError(
                f"实盘 ({mode}) 实时账户净值异常（{eq}），已 Fail-Closed 拦截开新仓（平仓不受限）"
            )
        self._attach_live_risk_meta(mode, snap)
        if snap.get("kill_switch_triggered"):
            dd = abs(float(snap.get("daily_pnl_pct") or 0.0))
            raise ValueError(
                f"已触发实盘 ({mode}) 单日最大亏损熔断（当日回撤 -{dd:.2f}% >= -{max_loss:.2f}%），"
                f"已禁止开新仓与反手（平仓不受限），如需强制恢复请先解锁今日熔断"
            )

    def unlock_today_kill_switch(self) -> dict[str, Any]:
        """同时临时解锁 Paper 与当前实盘模式的今日单日亏损熔断锁并持久化。"""
        today = _utc_today_str()
        mode = self.settings.data["trade_mode"]
        if mode != "paper":
            self._live_kill_switch_unlocked_day[mode] = today
            self._save_live_risk_state()
        return self.paper.unlock_today_kill_switch()

    async def _fast_market_price(self, venue: str, coin: str) -> float:
        """0ms 优先直读内存价格环，仅缓存未命中时回退 REST。"""
        v = self.market._clean_venue(venue)
        c = self.market.resolve_hl_coin(coin) if v == "hyperliquid" else self.market._clean_coin(coin)
        if hasattr(self.market, "get_instant_price"):
            px = float(self.market.get_instant_price(v, c) or 0.0)
            if px > 0:
                return px
        detail = await self.market.get_market_detail(v, c)
        return float(detail.get("price") or 0.0)

    def _schedule_live_account_sync(self, message: str) -> None:
        if self.settings.data["trade_mode"] == "paper" or self.on_event is None:
            return

        async def _bg() -> None:
            try:
                snap = await self.get_account_snapshot()
                if self.on_event is not None:
                    await self.on_event("account_update", {"message": message, "account": snap})
            except Exception:
                pass

        try:
            asyncio.create_task(_bg())
        except RuntimeError:
            pass

    async def get_account_snapshot(self) -> dict[str, Any]:
        mode = self.settings.data["trade_mode"]
        if mode == "okx":
            try:
                return self._attach_live_risk_meta("okx", await self.okx.get_account_snapshot())
            except Exception as e:
                snap = self.paper.snapshot(self._loss_pct())
                snap["mode_warning"] = f"OKX 实盘读取失败，暂显示 Paper 状态：{e}"
                return snap
        if mode == "hyperliquid":
            try:
                return self._attach_live_risk_meta("hyperliquid", await self.hl.get_account_snapshot())
            except Exception as e:
                snap = self.paper.snapshot(self._loss_pct())
                snap["mode_warning"] = f"Hyperliquid 读取失败，暂显示 Paper 状态：{e}"
                return snap
        if mode == "binance_perp":
            try:
                return self._attach_live_risk_meta("binance_perp", await self.bn_perp.get_account_snapshot())
            except Exception as e:
                snap = self.paper.snapshot(self._loss_pct())
                snap["mode_warning"] = f"Binance 永续读取失败，暂显示 Paper 状态：{e}"
                return snap
        if mode == "binance_spot":
            try:
                return self._attach_live_risk_meta("binance_spot", await self.bn_spot.get_account_snapshot())
            except Exception as e:
                snap = self.paper.snapshot(self._loss_pct())
                snap["mode_warning"] = f"Binance 现货读取失败，暂显示 Paper 状态：{e}"
                return snap
        return self.paper.snapshot(self._loss_pct())

    async def place_order(self, req: dict[str, Any]) -> dict[str, Any]:
        client_oid = str(req.get("client_oid") or "").strip()
        if not client_oid:
            return await self._place_order_inner(req)

        # 微秒级幂等去重锁：绝不持锁 await 外网下单，同时合并同一 client_oid 的并发重复提交
        fut: asyncio.Future[dict[str, Any]] | None = None
        is_owner = False
        async with self._idem_lock:
            now_m = time.monotonic()
            if len(self._idempotency_cache) > 200:
                self._idempotency_cache = {k: v for k, v in self._idempotency_cache.items() if now_m - v[0] < 15.0}
            hit = self._idempotency_cache.get(client_oid)
            if hit and (now_m - hit[0] < 5.0):
                replay = dict(hit[1])
                replay["idempotent_replay"] = True
                return replay
            if client_oid in self._inflight_idem:
                fut = self._inflight_idem[client_oid]
            else:
                fut = asyncio.get_running_loop().create_future()
                self._inflight_idem[client_oid] = fut
                is_owner = True

        if not is_owner:
            res = await fut
            replay = dict(res)
            replay["idempotent_replay"] = True
            return replay

        try:
            res = await self._place_order_inner(req)
            async with self._idem_lock:
                self._idempotency_cache[client_oid] = (time.monotonic(), res)
                self._inflight_idem.pop(client_oid, None)
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as e:
            async with self._idem_lock:
                self._inflight_idem.pop(client_oid, None)
            if not fut.done():
                fut.set_exception(e)
                # 防止无并发重复等待者时 asyncio GC 打印 "Future exception was never retrieved"
                fut.exception()
            raise

    async def _place_order_inner(self, req: dict[str, Any]) -> dict[str, Any]:
        venue = self.market._clean_venue(str(req.get("venue") or "hyperliquid"))
        coin = self.market.resolve_hl_coin(str(req.get("coin") or "BTC")) if venue == "hyperliquid" else self.market._clean_coin(str(req.get("coin") or "BTC"))
        side = str(req.get("side") or "BUY").upper()
        order_type = str(req.get("order_type") or "MARKET").upper()
        amount_usd = float(req.get("amount_usd") or 0.0)
        leverage = float(req.get("leverage") or self.settings.data["default_leverage"])
        if venue == "binance_spot":
            leverage = 1.0
        elif venue == "us_stock":
            leverage = max(1.0, min(4.0, leverage))
        limit_price = req.get("limit_price")
        tp_pct = req.get("tp_pct")
        sl_pct = req.get("sl_pct")
        tp_price = req.get("tp_price")
        sl_price = req.get("sl_price")
        reduce_only = bool(req.get("reduce_only", False))
        news_id = req.get("news_id")
        auto_be = req.get("auto_breakeven")
        if auto_be is None:
            auto_be = bool(self.settings.data.get("auto_breakeven_default", True))

        market_px = await self._fast_market_price(venue, coin)
        if market_px <= 0:
            raise ValueError(f"当前交易所 {venue} 暂未获取到 {coin} 的有效实时价格")

        max_slip_bps = float(req.get("max_slippage_bps") or self.settings.data.get("max_slippage_bps", 25.0))
        tilt_enabled = bool(self.settings.data.get("tilt_guard_enabled", False))

        # L2 盘口穿透滑点评估（供 Protected IOC 护盾拦截与高保真 Paper 撮合）
        exec_px_override: float | None = None
        impact_bps = 0.0
        if order_type in ("MARKET", "PROTECTED_IOC") and amount_usd > 0:
            book = self.market.get_cached_orderbook(venue, coin, max_age_sec=4.0)
            if book is None and order_type == "PROTECTED_IOC":
                try:
                    book = await self.market.get_orderbook(venue, coin, depth=10)
                except Exception:
                    book = None
            if book and book.get("bids") and book.get("asks"):
                tox = analyze_orderbook_toxicity(book, side=side, amount_usd=amount_usd)
                if tox.get("available") and float(tox.get("exec_price") or 0.0) > 0:
                    exec_px_override = float(tox["exec_price"])
                    impact_bps = float(tox.get("impact_bps") or 0.0)

        # 首回调 0.382 Post-Only Maker 自动提取最近 15m 脉冲波段回撤位
        pullback_px: float | None = None
        if order_type == "PULLBACK_MAKER" and not limit_price:
            try:
                ctx = await self.market.get_price_change_5m(coin)
                if isinstance(ctx, dict):
                    key_pb = "pullback_382_long" if side == "BUY" else "pullback_382_short"
                    if ctx.get(key_pb):
                        pullback_px = float(ctx[key_pb])
            except Exception:
                pullback_px = None
            if limit_price is None and pullback_px:
                limit_price = pullback_px

        mode = self.settings.data["trade_mode"]
        if mode != "paper":
            _assert_live_order_type(order_type)
            if not reduce_only:
                await self._check_live_kill_switch(mode)
            ref_px = float(limit_price) if (order_type in ("LIMIT", "PULLBACK_MAKER") and limit_price) else float(market_px)
            eff_tp, eff_sl = (None, None) if reduce_only else _resolve_tpsl_prices(side, ref_px, tp_pct, sl_pct, tp_price, sl_price)
            if mode == "okx":
                res = await self.okx.place_order(coin, side, order_type, amount_usd, market_px, leverage, limit_price, reduce_only, tp_price=eff_tp, sl_price=eff_sl)
            elif mode == "hyperliquid":
                res = await self.hl.place_order(coin, side, order_type, amount_usd, market_px, leverage, limit_price, reduce_only, tp_price=eff_tp, sl_price=eff_sl)
            elif mode == "binance_perp":
                res = await self.bn_perp.place_order(coin, side, order_type, amount_usd, market_px, leverage, limit_price, reduce_only, tp_price=eff_tp, sl_price=eff_sl)
            elif mode == "binance_spot":
                res = await self.bn_spot.place_order(coin, side, order_type, amount_usd, market_px, limit_price, tp_price=eff_tp, sl_price=eff_sl)
            else:
                raise ValueError(f"不支持的交易模式: {mode}")
        else:
            async with self._acct_lock:
                res = self.paper.place_order(
                    venue=venue,
                    coin=coin,
                    side=side,  # type: ignore[arg-type]
                    order_type=order_type,
                    amount_usd=amount_usd,
                    market_price=market_px,
                    leverage=leverage,
                    limit_price=limit_price,
                    tp_pct=tp_pct,
                    sl_pct=sl_pct,
                    tp_price=tp_price,
                    sl_price=sl_price,
                    reduce_only=reduce_only,
                    news_id=news_id,
                    auto_breakeven=bool(auto_be),
                    daily_max_loss_pct=self._loss_pct(),
                    exec_price_override=exec_px_override,
                    impact_bps=impact_bps,
                    max_slippage_bps=max_slip_bps,
                    pullback_price=pullback_px,
                    tilt_guard_enabled=tilt_enabled,
                )

        msg = f"{coin} {side} ${amount_usd:.0f} 已提交 ({mode})"
        if mode == "paper":
            if self.on_event is not None:
                await self.on_event("account_update", {"message": msg, "account": res["account"]})
        else:
            self._schedule_live_account_sync(msg)
        return res

    async def close_position(self, venue: str, coin: str, pct: float = 100.0) -> dict[str, Any]:
        px = await self._fast_market_price(venue, coin)
        if px <= 0:
            raise ValueError(f"无法获取 {coin} 现价")
        mode = self.settings.data["trade_mode"]
        if mode == "okx":
            res = await self.okx.close_position(coin, px, pct=pct)
            msg = f"OKX {coin} 已平仓 {pct:.0f}%"
        elif mode == "hyperliquid":
            res = await self.hl.close_position(coin, pct=pct)
            msg = f"Hyperliquid {coin} 已平仓 {pct:.0f}%"
        elif mode == "binance_perp":
            res = await self.bn_perp.close_position(coin, px, pct=pct)
            msg = f"Binance 永续 {coin} 已平仓 {pct:.0f}%"
        elif mode == "binance_spot":
            res = await self.bn_spot.close_position(coin, px, pct=pct)
            msg = f"Binance 现货 {coin} 已卖出 {pct:.0f}%"
        else:
            async with self._acct_lock:
                res = self.paper.close_position(venue, coin, px, pct=pct)
            msg = f"{coin} 已平仓 {pct:.0f}%，盈亏 ${res['realized_pnl']:+.2f}"

        if mode == "paper":
            if self.on_event is not None:
                await self.on_event("account_update", {"message": msg, "account": res["account"]})
        else:
            self._schedule_live_account_sync(msg)
        return res

    async def reverse_position(self, venue: str, coin: str) -> dict[str, Any]:
        px = await self._fast_market_price(venue, coin)
        if px <= 0:
            raise ValueError(f"无法获取 {coin} 现价")
        mode = self.settings.data["trade_mode"]
        if mode == "binance_spot":
            raise ValueError("Binance 现货模式不支持一键反手做空，请切换至 BN永续 或 Paper 模式")
        if mode != "paper":
            await self._check_live_kill_switch(mode)
        if mode == "okx":
            res = await self.okx.reverse_position(coin, px)
        elif mode == "hyperliquid":
            res = await self.hl.reverse_position(coin, px)
        elif mode == "binance_perp":
            res = await self.bn_perp.reverse_position(coin, px)
        else:
            async with self._acct_lock:
                res = self.paper.reverse_position(venue, coin, px, daily_max_loss_pct=self._loss_pct())
        msg = f"{coin} 已一键反手 @ {px}"
        if mode == "paper":
            if self.on_event is not None:
                await self.on_event("account_update", {"message": msg, "account": res["account"]})
        else:
            self._schedule_live_account_sync(msg)
        return res

    async def start_twap(self, req: dict[str, Any]) -> dict[str, Any]:
        mode = self.settings.data["trade_mode"]
        if mode != "paper":
            raise ValueError(
                f"当前为实盘模式 ({mode})，暂不支持本地自动 TWAP 拆单（防止误走模拟盘）；"
                f"请改用 市价/保护IOC/限价，或切回 Paper 模拟盘测试 TWAP"
            )
        venue = str(req.get("venue") or "hyperliquid").lower()
        coin = str(req.get("coin") or "BTC").upper()
        px = await self._fast_market_price(venue, coin)
        async with self._acct_lock:
            res = self.paper.start_twap(
                venue=venue,
                coin=coin,
                side=str(req.get("side") or "BUY").upper(),  # type: ignore[arg-type]
                total_amount_usd=float(req.get("total_amount_usd") or 1000.0),
                duration_sec=int(req.get("duration_sec") or 60),
                slices=int(req.get("slices") or 5),
                leverage=float(req.get("leverage") or 10.0),
                market_price=px,
                news_id=req.get("news_id"),
                daily_max_loss_pct=self._loss_pct(),
            )
        if self.on_event is not None:
            await self.on_event("account_update", {"message": f"TWAP 已启动: {coin} {req.get('side')} ${req.get('total_amount_usd')}", "account": res["account"]})
        return res

    async def _tick_loop(self) -> None:
        while self._running:
            await asyncio.sleep(2.0)
            if not self._running:
                break
            mode = self.settings.data.get("trade_mode", "paper")
            if mode != "paper":
                self._live_sync_ticks += 1
                if self._live_sync_ticks >= 8:
                    self._live_sync_ticks = 0
                    try:
                        live_snap = await self.get_account_snapshot()
                        if self.on_event is not None and not live_snap.get("mode_warning"):
                            await self.on_event("account_tick", {"account": live_snap})
                    except Exception:
                        pass
            needed_venues: set[str] = set()
            for p in self.paper.positions.values():
                needed_venues.add(p["venue"])
            for o in self.paper.open_orders:
                needed_venues.add(o["venue"])
            for t in self.paper.twap_tasks:
                if t["status"] == "RUNNING":
                    needed_venues.add(t["venue"])
            if not needed_venues:
                continue

            prices_by_venue: dict[str, dict[str, float]] = {}
            for v in needed_venues:
                try:
                    prices_by_venue[v] = await self.market.get_prices_map(v)
                except Exception:
                    prices_by_venue[v] = {}

            async with self._acct_lock:
                events = self.paper.process_market_ticks(prices_by_venue)
                snap = self.paper.snapshot(self._loss_pct()) if (events or self.paper.positions) else None
            if events and self.on_event is not None and snap is not None:
                await self.on_event("account_update", {"message": "；".join(events), "account": snap})
            elif self.on_event is not None and snap is not None:
                await self.on_event("account_tick", {"account": snap})

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._tick_loop(), name="paper_tick_loop")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.paper.flush_pending()
        for conn in (self.okx, self.bn_perp, self.bn_spot):
            try:
                await conn.close()
            except Exception:
                pass
