"""FlashTape Local V2 `/trade` 新闻驱动打板终端 FastAPI 服务（含签名 Cookie 登录锁、WS 盘口/大单流与复盘接口）。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.terminal.alpha_store import AlphaSQLiteStore, SympathySectorGraph
from src.terminal.execution_engine import ExecutionCoordinator, SettingsStore, calculate_risk_position
from src.terminal.market_adapter import HyperliquidLiveStream, MarketAdapter, analyze_orderbook_toxicity
from src.terminal.news_engine import NewsEngine
from src.terminal.polymarket_radar import PolymarketRadar
from src.terminal.smart_money import DEFAULT_WATCH_PATH, SmartMoneyEngine

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE_NAME = "nl_session"


class ConnectionHub:
    """零队头阻塞（Zero-HOL）WebSocket 广播总线：单次序列化 + 每连接有界队列 + 慢客户端隔离。"""

    _DROPPABLE_EVENTS = frozenset({"book_tick", "account_tick"})

    def __init__(self, max_queue_size: int = 64, send_timeout_sec: float = 2.5) -> None:
        self._clients: dict[WebSocket, tuple[asyncio.Queue[str], asyncio.Task[Any]]] = {}
        self._lock = asyncio.Lock()
        self._max_queue_size = max(8, int(max_queue_size))
        self._send_timeout_sec = float(send_timeout_sec)

    async def _writer_loop(self, ws: WebSocket, q: asyncio.Queue[str]) -> None:
        try:
            while True:
                raw_text = await q.get()
                if hasattr(ws, "send_text"):
                    await asyncio.wait_for(ws.send_text(raw_text), timeout=self._send_timeout_sec)
                else:
                    await asyncio.wait_for(ws.send_json(json.loads(raw_text)), timeout=self._send_timeout_sec)
        except asyncio.CancelledError:
            pass
        except Exception:
            await self.disconnect(ws)

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=self._max_queue_size)
        task = asyncio.create_task(self._writer_loop(ws, q), name="ws_client_writer")
        async with self._lock:
            self._clients[ws] = (q, task)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            entry = self._clients.pop(ws, None)
        if entry is not None:
            _, task = entry
            if not task.done() and task is not asyncio.current_task():
                task.cancel()

    @staticmethod
    def _compact_payload(event_type: str, payload: Any) -> Any:
        """对高频 book_tick 构造紧凑数组载荷（体积减少 ~65%），前端向后兼容解包。"""
        if event_type == "book_tick" and isinstance(payload, dict) and "bids" in payload and "asks" in payload:
            return {
                "_c": 1,
                "v": payload.get("venue"),
                "c": payload.get("coin"),
                "b": [[r["price"], r["size"]] for r in (payload.get("bids") or [])[:20]],
                "a": [[r["price"], r["size"]] for r in (payload.get("asks") or [])[:20]],
                "bb": payload.get("best_bid", 0.0),
                "ba": payload.get("best_ask", 0.0),
                "m": payload.get("mid", 0.0),
                "s": payload.get("spread", 0.0),
                "sb": payload.get("spread_bps", 0.0),
                "tk": payload.get("tick_size", 0.01),
                "br": payload.get("bid_ratio_pct", 50.0),
                "t": payload.get("ts_ms", 0),
            }
        return payload

    async def broadcast(self, event_type: str, payload: Any) -> None:
        async with self._lock:
            if not self._clients:
                return
            entries = list(self._clients.items())
        # 全总线仅序列化一次 JSON，消除 N 客户端重复 json.dumps CPU 浪费
        encoded = json.dumps(
            {"type": event_type, "data": self._compact_payload(event_type, payload), "ts_ms": int(time.time() * 1000)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        droppable = event_type in self._DROPPABLE_EVENTS
        dead: list[WebSocket] = []
        for ws, (q, _) in entries:
            if q.full():
                if droppable:
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    try:
                        q.put_nowait(encoded)
                    except asyncio.QueueFull:
                        pass
                else:
                    dead.append(ws)
            else:
                try:
                    q.put_nowait(encoded)
                except asyncio.QueueFull:
                    dead.append(ws)
        for ws in dead:
            await self.disconnect(ws)


class LoginReq(BaseModel):
    password: str


class OrderReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str = "BTC"
    side: str = "BUY"
    order_type: str = "MARKET"
    amount_usd: float
    leverage: float | None = None
    limit_price: float | None = None
    tp_pct: float | None = None
    sl_pct: float | None = None
    tp_price: float | None = None
    sl_price: float | None = None
    reduce_only: bool = False
    news_id: str | None = None
    auto_breakeven: bool | None = None
    max_slippage_bps: float | None = None
    client_oid: str | None = None


class CloseReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str
    pct: float = 100.0


class ReverseReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str


class TpSlReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str
    tp_price: float | None = None
    sl_price: float | None = None


class CancelOrderReq(BaseModel):
    order_id: str


class TwapStartReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str
    side: str
    total_amount_usd: float
    duration_sec: int = 60
    slices: int = 5
    leverage: float = 10.0
    news_id: str | None = None


class TwapCancelReq(BaseModel):
    twap_id: str


class RiskCalcReq(BaseModel):
    equity: float
    risk_pct: float = 1.0
    entry_price: float
    stop_loss_price: float
    max_leverage: float = 10.0


class AgentAnalyzeReq(BaseModel):
    venue: str = "hyperliquid"
    coin: str = "BTC"
    news_id: str | None = None
    question: str = ""


class WatchAddReq(BaseModel):
    address: str
    label: str = ""


class SmartMoneyConfigReq(BaseModel):
    auto_follow_top: bool | None = None
    auto_top_count: int | None = None
    alert_min_usd: float | None = None
    custom_compare_url: str | None = None


class LlmTestReq(BaseModel):
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None


class SettingsUpdateReq(BaseModel):
    trade_mode: str | None = None
    quick_amounts: list[float] | None = None
    quick_mode: str | None = None
    default_leverage: float | None = None
    default_tp_pct: float | None = None
    default_sl_pct: float | None = None
    daily_max_loss_pct: float | None = None
    auto_breakeven_default: bool | None = None
    poly_alert_pp: float | None = None
    max_slippage_bps: float | None = None
    tilt_guard_enabled: bool | None = None
    auth_password: str | None = None
    tg_bot_token: str | None = None
    tg_chat_id: str | None = None
    tg_min_score: int | None = None
    okx_api_key: str | None = None
    okx_secret_key: str | None = None
    okx_passphrase: str | None = None
    okx_simulated: bool | None = None
    hl_wallet_address: str | None = None
    hl_agent_private_key: str | None = None
    binance_api_key: str | None = None
    binance_secret_key: str | None = None
    binance_testnet: bool | None = None
    binance_fapi_url: str | None = None
    binance_spot_url: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    reset_paper_equity: float | None = None


def _make_session_token(settings: SettingsStore) -> str:
    pw = settings.effective_password()
    secret = settings.get_session_secret()
    msg = f"nl_authed:{hashlib.sha256(pw.encode('utf-8')).hexdigest()[:16]}"
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_authenticated(settings: SettingsStore, cookie_val: str | None, header_pw: str | None = None) -> bool:
    expected_pw = settings.effective_password()
    if not expected_pw:
        return True
    if header_pw and hmac.compare_digest(header_pw.strip(), expected_pw):
        return True
    if cookie_val and hmac.compare_digest(cookie_val.strip(), _make_session_token(settings)):
        return True
    return False


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return xfp == "https"


def _extract_client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return (request.client.host if request.client else "") or "local"


_LOCAL_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


def _extract_hostname(host_header: str) -> str:
    raw = str(host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end > 1 else ""
    return raw.split(":", 1)[0].strip()


def _is_single_host_allowed(hostname: str, auth_enabled: bool) -> bool:
    if not hostname:
        return False
    if hostname in _LOCAL_ALLOWED_HOSTS:
        return True
    extra_raw = os.environ.get("FLASHTAPE_ALLOWED_HOSTS", "").strip()
    if extra_raw:
        for item in extra_raw.split(","):
            rule = item.strip().lower()
            if not rule:
                continue
            if rule.startswith(".") and (hostname.endswith(rule) or hostname == rule[1:]):
                return True
            if hostname == rule:
                return True
    if auth_enabled and hostname.endswith(".trycloudflare.com") and len(hostname) > len(".trycloudflare.com"):
        return True
    return False


def _is_allowed_host_headers(headers: Any, auth_enabled: bool) -> bool:
    """Host 白名单防御 DNS Rebinding：恶意域名解析到 127.0.0.1 即使 Origin==Host 也会被立刻拦截。"""
    host_name = _extract_hostname(str(headers.get("host") or ""))
    if not _is_single_host_allowed(host_name, auth_enabled=auth_enabled):
        return False
    xf_raw = str(headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if xf_raw:
        xf_name = _extract_hostname(xf_raw)
        if not _is_single_host_allowed(xf_name, auth_enabled=auth_enabled):
            return False
    return True


def _is_same_origin_headers(headers: Any) -> bool:
    """严格同源校验（防恶意网页跨站访问本机 127.0.0.1 API / WebSocket 导致 CSRF / CSWSH）。"""
    sec_fetch = str(headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch == "cross-site":
        return False
    origin = str(headers.get("origin") or "").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False
    parsed = urlparse(origin)
    origin_host = (parsed.netloc or "").strip().lower()
    if not origin_host:
        return False
    allowed_hosts: set[str] = set()
    host_hdr = str(headers.get("host") or "").strip().lower()
    if host_hdr:
        allowed_hosts.add(host_hdr)
    xf_host = str(headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
    if xf_host:
        allowed_hosts.add(xf_host)
    if not allowed_hosts:
        return False
    return origin_host in allowed_hosts


def _authenticate_request(
    settings: SettingsStore,
    login_limiter: "_LoginRateLimiter",
    client_ip: str,
    cookie_val: str | None,
    header_pw: str | None = None,
) -> tuple[bool, int, str, int]:
    """统一鉴权与防爆破校验：Cookie 签名与 X-Terminal-Password 请求头共享同一套 IP 限流锁，彻底封堵请求头猜密码。"""
    expected_pw = settings.effective_password()
    if not expected_pw:
        return True, 200, "", 0
    if cookie_val and hmac.compare_digest(cookie_val.strip(), _make_session_token(settings)):
        return True, 200, "", 0
    if header_pw is not None and header_pw.strip():
        retry_after = login_limiter.check_blocked(client_ip)
        if retry_after > 0:
            return False, 429, f"密码连续错误次数过多，已触发防爆破锁定，请 {retry_after} 秒后再试", retry_after
        if hmac.compare_digest(header_pw.strip(), expected_pw):
            login_limiter.reset(client_ip)
            return True, 200, "", 0
        locked_sec = login_limiter.record_failure(client_ip)
        if locked_sec > 0:
            return False, 429, f"密码错误且已达尝试上限，已锁定 {locked_sec} 秒", locked_sec
        return False, 401, "密码错误", 0
    return False, 401, "请输入访问密码解锁终端", 0


class _LoginRateLimiter:
    """基于源 IP 的滑动窗口登录防爆破限流器（默认 5 分钟内连错 5 次锁定 300 秒）。"""

    def __init__(self, max_attempts: int = 5, window_sec: float = 300.0, lockout_sec: float = 300.0) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_sec = float(window_sec)
        self.lockout_sec = float(lockout_sec)
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune(self, now: float) -> None:
        if len(self._failures) > 2048:
            expired = [k for k, dq in self._failures.items() if not dq or (now - dq[-1]) > self.window_sec]
            for k in expired:
                self._failures.pop(k, None)
        if len(self._locked_until) > 2048:
            expired_l = [k for k, until in self._locked_until.items() if until <= now]
            for k in expired_l:
                self._locked_until.pop(k, None)

    def check_blocked(self, ip: str, now: float | None = None) -> int:
        t = time.monotonic() if now is None else now
        until = self._locked_until.get(ip, 0.0)
        if until > t:
            return max(1, int(until - t + 0.999))
        if ip in self._locked_until:
            self._locked_until.pop(ip, None)
        return 0

    def record_failure(self, ip: str, now: float | None = None) -> int:
        t = time.monotonic() if now is None else now
        self._prune(t)
        dq = self._failures.setdefault(ip, deque())
        while dq and (t - dq[0]) > self.window_sec:
            dq.popleft()
        dq.append(t)
        if len(dq) >= self.max_attempts:
            self._locked_until[ip] = t + self.lockout_sec
            dq.clear()
            return int(self.lockout_sec)
        return 0

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)
        self._locked_until.pop(ip, None)


def _sync_news_runtime_cfg(news: NewsEngine, settings: SettingsStore) -> None:
    news.set_llm_config(
        settings.data.get("llm_base_url", ""),
        settings.data.get("llm_api_key", ""),
        settings.data.get("llm_model", ""),
    )
    news.set_telegram_config(
        settings.data.get("tg_bot_token", ""),
        settings.data.get("tg_chat_id", ""),
        int(settings.data.get("tg_min_score", 80)),
    )


def create_app(
    start_background_tasks: bool = True,
    settings_path: Path | None = None,
    paper_state_path: Path | None = None,
    alpha_db_path: Path | None = None,
    watch_path: Path | None = None,
    default_compare_url: str = "",
    compare_attribution: str = "",
) -> FastAPI:
    hub = ConnectionHub()
    settings = SettingsStore(path=settings_path) if settings_path else SettingsStore()
    eff_alpha_db = alpha_db_path or ((settings_path.parent / "alpha.db") if settings_path else None)
    alpha_store = AlphaSQLiteStore(db_path=eff_alpha_db) if eff_alpha_db else AlphaSQLiteStore()
    market = MarketAdapter()
    hl_stream = HyperliquidLiveStream(
        on_event=hub.broadcast,
        whale_threshold_usd=50_000.0,
        market_adapter=market,
        outcome_stepper=alpha_store.step_outcome_tracker_async,
    )
    llm_http = httpx.AsyncClient(
        timeout=40.0,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    )
    news = NewsEngine(
        on_event=hub.broadcast,
        price_context_fetcher=market.get_price_change_5m,
        alpha_store=alpha_store,
        ring_snapshot_getter=market.get_instant_ring_snapshot,
    )
    market.on_new_listing = news.ingest_exchange_listing
    _sync_news_runtime_cfg(news, settings)
    poly_radar = PolymarketRadar(
        news_engine=news,
        perp_change_fetcher=market.get_price_change_5m,
        on_event=hub.broadcast,
        alert_pp_getter=lambda: float(settings.data.get("poly_alert_pp", 4.0)),
        poll_interval_sec=35,
        alpha_store=alpha_store,
        gemini_key_getter=lambda: str(settings.data.get("llm_api_key") or "")
        if "generativelanguage.googleapis.com" in str(settings.data.get("llm_base_url") or "").lower()
        else "",
    )
    exec_kwargs: dict[str, Any] = {
        "market_adapter": market,
        "settings": settings,
        "on_event": hub.broadcast,
    }
    if paper_state_path:
        exec_kwargs["paper_state_path"] = paper_state_path
    executor = ExecutionCoordinator(**exec_kwargs)
    eff_watch_path = watch_path or ((settings_path.parent / "smart_money_watch.json") if settings_path else DEFAULT_WATCH_PATH)
    smart_money = SmartMoneyEngine(
        market_adapter=market,
        watch_path=eff_watch_path,
        default_compare_url=default_compare_url,
        compare_attribution=compare_attribution,
        on_event=hub.broadcast,
        on_news_item=news.ingest_external_item,
    )

    prewarm_task: asyncio.Task[Any] | None = None

    async def _startup_prewarm() -> None:
        await asyncio.gather(
            market.prewarm_hot_coins(),
            executor.hl.prewarm(),
            return_exceptions=True,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal prewarm_task
        if start_background_tasks:
            await news.start()
            await executor.start()
            await hl_stream.start()
            await poly_radar.start()
            await smart_money.start()
            prewarm_task = asyncio.create_task(_startup_prewarm(), name="hot_prewarm")
        yield
        if start_background_tasks:
            if prewarm_task and not prewarm_task.done():
                prewarm_task.cancel()
            await poly_radar.stop()
            await hl_stream.stop()
            await executor.stop()
            await news.stop()
        await smart_money.stop()
        await llm_http.aclose()
        await market.close()
        alpha_store.close()

    app = FastAPI(title="FlashTape News & Multi-Venue Trade Terminal", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=500)
    login_limiter = _LoginRateLimiter(max_attempts=5, window_sec=300.0, lockout_sec=300.0)
    app.state.hub = hub
    app.state.settings = settings
    app.state.alpha_store = alpha_store
    app.state.market = market
    app.state.hl_stream = hl_stream
    app.state.news = news
    app.state.poly_radar = poly_radar
    app.state.executor = executor
    app.state.smart_money = smart_money
    app.state.login_limiter = login_limiter

    # 全局防 DNS Rebinding (Host 白名单) + 同源防 CSRF + 统一防爆破密码锁中间件 + 智能强缓存头
    @app.middleware("http")
    async def auth_and_cache_middleware(request: Request, call_next: Any) -> Response:
        auth_enabled = bool(settings.effective_password())
        if not _is_allowed_host_headers(request.headers, auth_enabled=auth_enabled):
            return JSONResponse(status_code=403, content={"detail": "已拦截非白名单 Host 请求（防 DNS Rebinding）"})
        path = request.url.path
        if path.startswith("/api/"):
            if not _is_same_origin_headers(request.headers):
                return JSONResponse(status_code=403, content={"detail": "已拦截跨站请求（Origin / Sec-Fetch-Site 同源校验未通过）"})
            if not path.startswith("/api/auth/"):
                ok, status_code, detail, retry_after = _authenticate_request(
                    settings,
                    login_limiter,
                    _extract_client_ip(request),
                    request.cookies.get(SESSION_COOKIE_NAME),
                    request.headers.get("X-Terminal-Password"),
                )
                if not ok:
                    hdrs = {"Retry-After": str(retry_after)} if retry_after > 0 else None
                    return JSONResponse(status_code=status_code, content={"detail": detail}, headers=hdrs)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if path.startswith("/static/"):
            if "v" in request.query_params or path.startswith("/static/vendor/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"
        elif path in ("/trade", "/sw.js"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/trade")

    @app.get("/sw.js")
    async def service_worker() -> FileResponse:
        return FileResponse(str(STATIC_DIR / "sw.js"), media_type="application/javascript")

    @app.get("/trade")
    async def trade_page() -> FileResponse:
        return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/api/auth/status")
    async def api_auth_status(request: Request) -> dict[str, Any]:
        required = bool(settings.effective_password())
        ok, status_code, detail, retry_after = _authenticate_request(
            settings,
            login_limiter,
            _extract_client_ip(request),
            request.cookies.get(SESSION_COOKIE_NAME),
            request.headers.get("X-Terminal-Password"),
        )
        if status_code == 429:
            raise HTTPException(status_code=429, detail=detail, headers={"Retry-After": str(retry_after)})
        return {"auth_required": required, "authenticated": ok}

    @app.post("/api/auth/login")
    async def api_auth_login(req: LoginReq, request: Request, response: Response) -> dict[str, Any]:
        expected = settings.effective_password()
        if not expected:
            return {"ok": True, "auth_required": False}
        client_ip = _extract_client_ip(request)
        retry_after = login_limiter.check_blocked(client_ip)
        if retry_after > 0:
            raise HTTPException(
                status_code=429,
                detail=f"密码连续错误次数过多，已触发防爆破锁定，请 {retry_after} 秒后再试",
                headers={"Retry-After": str(retry_after)},
            )
        if not hmac.compare_digest(req.password.strip(), expected):
            locked_sec = login_limiter.record_failure(client_ip)
            if locked_sec > 0:
                raise HTTPException(
                    status_code=429,
                    detail=f"密码错误且已达尝试上限，已锁定 {locked_sec} 秒",
                    headers={"Retry-After": str(locked_sec)},
                )
            raise HTTPException(status_code=401, detail="密码错误")
        login_limiter.reset(client_ip)
        token = _make_session_token(settings)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="strict",
            secure=_is_https_request(request),
            max_age=7 * 24 * 3600,
        )
        return {"ok": True, "authenticated": True}

    @app.post("/api/auth/logout")
    async def api_auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    async def _build_switch_payload(venue: str, coin: str, interval: str) -> dict[str, Any]:
        v_clean = market._clean_venue(venue)
        c_norm = market.resolve_hl_coin(coin) if v_clean == "hyperliquid" else market._clean_coin(coin)
        if v_clean == "hyperliquid":
            hl_stream.set_coin(c_norm)
        candles_res, book_res, detail_res = await asyncio.gather(
            market.get_candles(venue=v_clean, coin=c_norm, interval=interval, limit=200),
            market.get_orderbook(venue=v_clean, coin=c_norm, depth=20),
            market.get_market_detail(venue=v_clean, coin=c_norm),
            return_exceptions=True,
        )
        return {
            "venue": v_clean,
            "coin": c_norm,
            "interval": interval,
            "market_detail": detail_res if isinstance(detail_res, dict) else {"coin": c_norm, "price": 0.0},
            "candles": candles_res if isinstance(candles_res, dict) else {"candles": [], "ema50": [], "ema200": [], "structure": {}},
            "orderbook": book_res if isinstance(book_res, dict) else {"bids": [], "asks": [], "mid": 0.0, "spread_bps": 0.0},
            "whale_trades": hl_stream.get_whale_trades(c_norm),
            "basis": market.get_cross_venue_basis(c_norm),
            "smart_money_overlay": smart_money.get_coin_overlay(c_norm),
        }

    @app.get("/api/switch")
    async def api_switch(
        venue: str = Query("hyperliquid"),
        coin: str = Query("BTC"),
        interval: str = Query("15m"),
    ) -> dict[str, Any]:
        return await _build_switch_payload(venue=venue, coin=coin, interval=interval)

    @app.get("/api/bootstrap")
    async def api_bootstrap(
        venue: str = Query("hyperliquid"),
        coin: str = Query("BTC"),
        interval: str = Query("15m"),
    ) -> dict[str, Any]:
        v_clean = market._clean_venue(venue)
        c_norm = market.resolve_hl_coin(coin) if v_clean == "hyperliquid" else market._clean_coin(coin)
        if v_clean == "hyperliquid":
            hl_stream.set_coin(c_norm)
        markets_res, candles_res, book_res, detail_res, acct_res = await asyncio.gather(
            market.get_markets_overview(venue=v_clean, max_items=200),
            market.get_candles(venue=v_clean, coin=c_norm, interval=interval, limit=240),
            market.get_orderbook(venue=v_clean, coin=c_norm, depth=20),
            market.get_market_detail(venue=v_clean, coin=c_norm),
            executor.get_account_snapshot(),
            return_exceptions=True,
        )
        return {
            "venue": v_clean,
            "coin": c_norm,
            "interval": interval,
            "markets": markets_res if isinstance(markets_res, list) else [],
            "market_detail": detail_res if isinstance(detail_res, dict) else {"coin": c_norm, "price": 0.0},
            "candles": candles_res if isinstance(candles_res, dict) else {"candles": [], "ema50": [], "ema200": [], "structure": {}},
            "orderbook": book_res if isinstance(book_res, dict) else {"bids": [], "asks": [], "mid": 0.0, "spread_bps": 0.0},
            "whale_trades": hl_stream.get_whale_trades(c_norm),
            "news": news.get_news(limit=100),
            "news_status": news.get_status(),
            "polymarket": poly_radar.get_snapshot(),
            "account": acct_res if isinstance(acct_res, dict) else executor.paper.snapshot(),
            "review": {
                **executor.paper.get_performance_review(news_lookup=news.get_item_by_id),
                "empirical": alpha_store.get_empirical_leaderboard(),
            },
            "basis": market.get_cross_venue_basis(c_norm),
            "smart_money_overlay": smart_money.get_coin_overlay(c_norm),
            "settings": settings.public_view(),
        }

    @app.get("/api/markets")
    async def api_markets(venue: str = Query("hyperliquid")) -> dict[str, Any]:
        try:
            v_clean = market._clean_venue(venue)
            items = await market.get_markets_overview(venue=v_clean, max_items=200)
            return {"venue": v_clean, "markets": items}
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/candles")
    async def api_candles(
        venue: str = Query("hyperliquid"),
        coin: str = Query("BTC"),
        interval: str = Query("15m"),
        limit: int = Query(240, ge=20, le=300),
    ) -> dict[str, Any]:
        try:
            v_clean = market._clean_venue(venue)
            c_norm = market.resolve_hl_coin(coin) if v_clean == "hyperliquid" else market._clean_coin(coin)
            if v_clean == "hyperliquid":
                hl_stream.set_coin(c_norm)
            data = await market.get_candles(venue=v_clean, coin=c_norm, interval=interval, limit=limit)
            detail = await market.get_market_detail(venue=v_clean, coin=c_norm)
            data["market_detail"] = detail
            data["whale_trades"] = hl_stream.get_whale_trades(c_norm)
            return data
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/orderbook")
    async def api_orderbook(
        venue: str = Query("hyperliquid"),
        coin: str = Query("BTC"),
        depth: int = Query(20, ge=4, le=50),
    ) -> dict[str, Any]:
        try:
            v_clean = market._clean_venue(venue)
            c_norm = market.resolve_hl_coin(coin) if v_clean == "hyperliquid" else market._clean_coin(coin)
            if v_clean == "hyperliquid":
                hl_stream.set_coin(c_norm)
            return await market.get_orderbook(venue=v_clean, coin=c_norm, depth=depth)
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/news")
    async def api_news(
        coin: str | None = Query(None),
        min_score: int = Query(0, ge=0, le=100),
        group: str | None = Query(None),
        q: str | None = Query(None),
        limit: int = Query(100, ge=1, le=300),
        exclude_poly: bool = Query(False),
    ) -> dict[str, Any]:
        return {
            "news": news.get_news(coin=coin, min_score=min_score, group=group, q=q, limit=limit, exclude_poly=exclude_poly),
            "status": news.get_status(),
        }

    @app.get("/api/polymarket/radar")
    async def api_polymarket_radar(refresh: int = Query(0)) -> dict[str, Any]:
        if refresh:
            return await poly_radar.scan_once()
        return poly_radar.get_snapshot()

    @app.post("/api/llm/test")
    async def api_llm_test(req: LlmTestReq) -> dict[str, Any]:
        base_url = (req.llm_base_url or settings.data.get("llm_base_url") or "").strip().rstrip("/")
        model = (req.llm_model or settings.data.get("llm_model") or "").strip()
        api_key = (req.llm_api_key or settings.data.get("llm_api_key") or "").strip()
        if not (base_url and model and api_key):
            raise HTTPException(status_code=400, detail="请先完整填写 Base URL、模型名与 API Key")
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        t0 = time.monotonic()
        try:
            payload: dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": '请仅返回 {"ok":true,"msg":"连接成功"}'}],
                "temperature": 0.0,
            }
            if model.lower().startswith("gemini-4"):
                payload["reasoning_effort"] = "low"
            else:
                payload["max_tokens"] = 256
            resp = await llm_http.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=25.0,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"HTTP {resp.status_code}: {resp.text[:160]}")
            content = str(resp.json()["choices"][0]["message"]["content"]).strip()
            return {"ok": True, "latency_ms": latency_ms, "model": model, "reply_preview": content[:80]}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"连接测试失败: {str(e)[:160]}")

    @app.get("/api/review")
    async def api_review() -> dict[str, Any]:
        rv = executor.paper.get_performance_review(news_lookup=news.get_item_by_id)
        rv["empirical"] = alpha_store.get_empirical_leaderboard()
        return rv

    @app.get("/api/alpha/empirical")
    async def api_alpha_empirical() -> dict[str, Any]:
        return alpha_store.get_empirical_leaderboard()

    @app.get("/api/market/tactics")
    async def api_market_tactics(
        venue: str = Query("hyperliquid"),
        coin: str = Query("BTC"),
        side: str = Query("BUY"),
        amount_usd: float = Query(500.0, ge=10.0),
    ) -> dict[str, Any]:
        c_up = coin.upper()
        book = market.get_cached_orderbook(venue, c_up, max_age_sec=4.0)
        if book is None:
            try:
                book = await market.get_orderbook(venue=venue, coin=c_up, depth=10)
            except Exception:
                book = None
        tox = analyze_orderbook_toxicity(book, side=side, amount_usd=amount_usd)
        ctx = await market.get_price_change_5m(c_up)
        chg5 = float(ctx["change_5m_pct"]) if isinstance(ctx, dict) and ctx.get("change_5m_pct") is not None else 0.0
        sent = "BULLISH" if side.upper() == "BUY" else "BEARISH"
        laggards = SympathySectorGraph.find_sympathy_laggards(
            leader_coin=c_up,
            sentiment=sent,
            leader_chg_5m_pct=chg5,
            price_ring_getter=market.get_instant_ring_snapshot,
            max_picks=3,
        )
        return {
            "venue": venue,
            "coin": c_up,
            "side": side.upper(),
            "amount_usd": amount_usd,
            "toxicity": tox,
            "price_context": ctx or {},
            "sympathy_laggards": laggards,
            "basis": market.get_cross_venue_basis(c_up),
        }

    @app.post("/api/risk/unlock-today")
    async def api_risk_unlock_today() -> dict[str, Any]:
        executor.unlock_today_kill_switch()
        acct = await executor.get_account_snapshot()
        await hub.broadcast("account_update", {"message": "已手动临时解锁今日熔断锁（请谨慎控仓）", "account": acct})
        return {"ok": True, "account": acct}

    @app.post("/api/order")
    async def api_order(req: OrderReq) -> dict[str, Any]:
        try:
            return await executor.place_order(req.model_dump())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.post("/api/position/close")
    async def api_position_close(req: CloseReq) -> dict[str, Any]:
        try:
            return await executor.close_position(req.venue, req.coin, req.pct)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.post("/api/position/reverse")
    async def api_position_reverse(req: ReverseReq) -> dict[str, Any]:
        try:
            return await executor.reverse_position(req.venue, req.coin)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.post("/api/position/tpsl")
    async def api_position_tpsl(req: TpSlReq) -> dict[str, Any]:
        if settings.data.get("trade_mode", "paper") != "paper":
            raise HTTPException(
                status_code=400,
                detail="实盘模式开新仓会自动原生下发 TP/SL；修改已有持仓的交易所止盈止损单请前往交易所原端操作",
            )
        try:
            res = executor.paper.update_tpsl(req.venue, req.coin, req.tp_price, req.sl_price)
            await hub.broadcast("account_update", {"message": f"{req.coin.upper()} TP/SL 已更新", "account": res["account"]})
            return res
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/order/cancel")
    async def api_order_cancel(req: CancelOrderReq) -> dict[str, Any]:
        try:
            res = executor.paper.cancel_order(req.order_id)
            await hub.broadcast("account_update", {"message": "限价挂单已撤销", "account": res["account"]})
            return res
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/twap/start")
    async def api_twap_start(req: TwapStartReq) -> dict[str, Any]:
        try:
            return await executor.start_twap(req.model_dump())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/twap/cancel")
    async def api_twap_cancel(req: TwapCancelReq) -> dict[str, Any]:
        try:
            res = executor.paper.cancel_twap(req.twap_id)
            await hub.broadcast("account_update", {"message": "TWAP 拆单任务已终止", "account": res["account"]})
            return res
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/risk-calc")
    async def api_risk_calc(req: RiskCalcReq) -> dict[str, Any]:
        try:
            return calculate_risk_position(
                equity=req.equity,
                risk_pct=req.risk_pct,
                entry_price=req.entry_price,
                stop_loss_price=req.stop_loss_price,
                max_leverage=req.max_leverage,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/wallet/hl")
    async def api_wallet_hl(address: str = Query(...)) -> dict[str, Any]:
        try:
            return await market.get_hl_wallet_state(address)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/smart-money/leaderboard")
    async def api_sm_leaderboard(
        window: str = Query("month"),
        sort_by: str = Query("pnl"),
        min_equity: float = Query(50_000.0, ge=0.0),
        exclude_mm: bool = Query(True),
        q: str = Query(""),
        limit: int = Query(50, ge=5, le=120),
        refresh: int = Query(0),
    ) -> dict[str, Any]:
        return await smart_money.get_leaderboard(
            window=window,
            sort_by=sort_by,
            min_equity=min_equity,
            exclude_mm=exclude_mm,
            search=q,
            limit=limit,
            force=bool(refresh),
        )

    @app.get("/api/smart-money/watchlist")
    async def api_sm_watchlist() -> dict[str, Any]:
        return smart_money.get_watchlist_view()

    async def _warm_watch_profile(addr: str) -> None:
        try:
            await smart_money.get_wallet_deep_profile(addr, include_fills=False, force=True)
        except Exception:
            pass

    @app.post("/api/smart-money/watchlist")
    async def api_sm_watchlist_add(req: WatchAddReq) -> dict[str, Any]:
        try:
            view = smart_money.add_watch_address(req.address, req.label)
            if start_background_tasks:
                asyncio.create_task(_warm_watch_profile(req.address), name="sm_warm_watch")
            return view
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.delete("/api/smart-money/watchlist")
    async def api_sm_watchlist_del(address: str = Query(...)) -> dict[str, Any]:
        return smart_money.remove_watch_address(address)

    @app.post("/api/smart-money/config")
    async def api_sm_config(req: SmartMoneyConfigReq) -> dict[str, Any]:
        try:
            return smart_money.update_config(req.model_dump(exclude_none=True))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/smart-money/profile")
    async def api_sm_profile(address: str = Query(...), refresh: int = Query(0)) -> dict[str, Any]:
        try:
            return await smart_money.get_wallet_deep_profile(address, include_fills=True, force=bool(refresh))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/smart-money/coin-overlay")
    async def api_sm_coin_overlay(coin: str = Query("BTC"), focus_address: str = Query("")) -> dict[str, Any]:
        return smart_money.get_coin_overlay(coin, focus_address=focus_address)

    @app.get("/api/smart-money/compare")
    async def api_sm_compare(refresh: int = Query(0)) -> dict[str, Any]:
        return await smart_money.refresh_compare_data(force=bool(refresh))

    @app.get("/api/smart-money/exchange-trader")
    async def api_sm_exchange_trader(venue: str = Query(...), trader_id: str = Query(...)) -> dict[str, Any]:
        try:
            return await smart_money.query_exchange_trader(venue, trader_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.post("/api/agent/analyze")
    async def api_agent_analyze(req: AgentAnalyzeReq) -> dict[str, Any]:
        detail, candles_res = await asyncio.gather(
            market.get_market_detail(req.venue, req.coin),
            market.get_candles(req.venue, req.coin, interval="15m", limit=100),
            return_exceptions=True,
        )
        detail = detail if isinstance(detail, dict) else {"coin": req.coin.upper(), "venue": req.venue, "price": 0.0, "change_24h_pct": 0.0, "funding_rate": 0.0, "open_interest_usd": 0.0}
        struct = candles_res.get("structure", {}) if isinstance(candles_res, dict) else {}
        try:
            book = await market.get_orderbook(req.venue, req.coin, depth=8)
        except Exception:
            book = {"bids": [], "asks": [], "spread_bps": 0.0}

        bid_sum = sum(x["total_usd"] for x in book.get("bids", []))
        ask_sum = sum(x["total_usd"] for x in book.get("asks", []))
        imbalance = ((bid_sum - ask_sum) / (bid_sum + ask_sum) * 100.0) if (bid_sum + ask_sum) > 0 else 0.0

        news_item = news.get_item_by_id(req.news_id) if req.news_id else None
        news_ctx = (
            f"选中快讯：[{news_item.source} | {news_item.score}分 {news_item.sentiment} | {news_item.tag}] {news_item.title}\n"
            f"抢跑检测：{news_item.priced_in_badge or '无'}\nAI初评：{news_item.ai_summary}"
            if news_item
            else "未指定单条快讯，按当前盘口结构研判。"
        )
        struct_ctx = (
            f"15m结构：ATR={struct.get('atr_pct', 0)}% | RSI={struct.get('rsi14', 50)} | "
            f"VAH=${struct.get('vp_vah', 0)} / POC=${struct.get('vp_poc', 0)} / VAL=${struct.get('vp_val', 0)}（{struct.get('position_label', '')}）"
        )

        base_url = settings.data.get("llm_base_url", "").strip().rstrip("/")
        api_key = settings.data.get("llm_api_key", "").strip()
        model = settings.data.get("llm_model", "").strip()
        if base_url and api_key and model:
            url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            sys_prompt = (
                "你是专业加密货币新闻驱动交易员与风控顾问。请用简洁清晰的简体中文给出：\n"
                "1) 核心催化判定（利多/利空/辟谣/已计价风险）\n"
                "2) 盘面筹码结构（VAH/POC/VAL、RSI、资金费率）是否共振\n"
                "3) 操作与 1% R 以损定仓风控建议（含失效条件）。"
            )
            user_prompt = (
                f"标的：{detail['coin']}（{detail['venue']}）现价 ${detail['price']} | "
                f"24h {detail['change_24h_pct']:+.2f}% | 资金费率 {detail['funding_rate']*100:+.4f}% | "
                f"OI ${detail['open_interest_usd']:,.0f} | 8档盘口买卖失衡 {imbalance:+.1f}%\n"
                f"{struct_ctx}\n{news_ctx}\n用户提问：{req.question or '请给出短线交易研判与风控计划。'}"
            )
            try:
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.25,
                }
                if model.lower().startswith("gemini-4"):
                    payload["reasoning_effort"] = "medium"
                else:
                    payload["max_tokens"] = 900
                resp = await llm_http.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=40.0,
                )
                resp.raise_for_status()
                content = str(resp.json()["choices"][0]["message"]["content"]).strip()
                return {"source": "llm", "model": model, "reply": content}
            except Exception as e:
                logger.warning("LLM 研判失败，回退本地量化规则诊断: %s", e)

        fr_pct = detail.get("funding_rate", 0.0) * 100.0
        crowd_tip = (
            "资金费率偏高（多头拥挤，追多需警惕回踩踩踏）"
            if fr_pct > 0.02
            else ("资金费率为负（空头占优，利多催化易引发轧空）" if fr_pct < -0.01 else "资金费率中性，杠杆情绪温和")
        )
        book_tip = (
            f"买盘占优 ({imbalance:+.1f}%)"
            if imbalance > 15
            else (f"卖压较重 ({imbalance:+.1f}%)" if imbalance < -15 else f"买卖盘口均衡 ({imbalance:+.1f}%)")
        )
        reply = (
            f"【本地量化即时研判 · {detail['coin']}】\n"
            f"• 行情快照：现价 ${detail['price']:,.4f} | 24h {detail['change_24h_pct']:+.2f}% | 资金费率 {fr_pct:+.4f}%\n"
            f"• {struct_ctx}\n"
            f"• 拥挤度与盘口：{crowd_tip}；{book_tip}（点差 {book.get('spread_bps', 0):.2f} bps）\n"
            f"• 事件催化：{news_ctx}\n"
            f"• 风控纪律：建议使用「0.5R / 1R 动态以损定仓」并开启「满 1R 自动推保本 + 追踪止盈」；"
            f"如需深度语义推理，可在「设置」填入 DeepSeek / Gemini / 百炼 API。"
        )
        return {"source": "local_quant", "model": "本地规则引擎", "reply": reply}

    @app.get("/api/settings")
    async def api_get_settings() -> dict[str, Any]:
        return settings.public_view()

    @app.post("/api/settings")
    async def api_update_settings(req: SettingsUpdateReq, request: Request, response: Response) -> dict[str, Any]:
        patch = req.model_dump(exclude_none=True)
        reset_eq = patch.pop("reset_paper_equity", None)
        settings.update(patch)
        _sync_news_runtime_cfg(news, settings)
        if "auth_password" in patch and settings.effective_password():
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=_make_session_token(settings),
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
                max_age=7 * 24 * 3600,
            )
        acct = executor.paper.reset(reset_eq) if reset_eq is not None else await executor.get_account_snapshot()
        await hub.broadcast("account_update", {"message": "设置已更新", "account": acct})
        return {"ok": True, "settings": settings.public_view(), "account": acct}

    @app.websocket("/ws/stream")
    async def ws_stream(ws: WebSocket) -> None:
        auth_enabled = bool(settings.effective_password())
        if not _is_allowed_host_headers(ws.headers, auth_enabled=auth_enabled):
            await ws.close(code=4403)
            return
        if not _is_same_origin_headers(ws.headers):
            await ws.close(code=4403)
            return
        ws_ip = (
            (ws.headers.get("cf-connecting-ip") or "").strip()
            or (ws.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or (ws.client.host if ws.client else "")
            or "local"
        )
        ok, status_code, _, _ = _authenticate_request(
            settings,
            login_limiter,
            ws_ip,
            ws.cookies.get(SESSION_COOKIE_NAME),
            ws.headers.get("X-Terminal-Password"),
        )
        if not ok:
            await ws.close(code=4429 if status_code == 429 else 4401)
            return
        await hub.connect(ws)
        try:
            await ws.send_json({"type": "hello", "data": {"status": "connected", "ts_ms": int(time.time() * 1000)}})
            while True:
                msg = await ws.receive_text()
                if msg == "ping":
                    await ws.send_json({"type": "pong", "ts_ms": int(time.time() * 1000)})
                elif msg.startswith("{"):
                    try:
                        import json as _json

                        cmd = _json.loads(msg)
                        if isinstance(cmd, dict) and cmd.get("type") == "switch":
                            payload = await _build_switch_payload(
                                venue=str(cmd.get("venue") or "hyperliquid"),
                                coin=str(cmd.get("coin") or "BTC"),
                                interval=str(cmd.get("interval") or "15m"),
                            )
                            payload["req_seq"] = cmd.get("req_seq")
                            await ws.send_json({"type": "switch_ack", "data": payload, "ts_ms": int(time.time() * 1000)})
                    except Exception:
                        pass
        except WebSocketDisconnect:
            await hub.disconnect(ws)
        except Exception:
            await hub.disconnect(ws)

    return app


app = create_app(start_background_tasks=True)
