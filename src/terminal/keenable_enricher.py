"""轻量级 Keenable 高分突发快讯原文抽取与交叉核验器（零 pandas/numpy 依赖，适配 1C1G 云主机）。"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

KEENABLE_BASE_URL = "https://api.keenable.ai"
KEENABLE_ENV_FILE = Path.home() / ".config" / "keenable.env"
DEFAULT_DAILY_LIMIT = 350
CACHE_TTL_SEC = 7200.0
CACHE_MAX_SIZE = 256
_SKIP_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".mp4", ".mov", ".pdf", ".zip")

_CACHE: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_USAGE_STATE: dict[str, Any] = {"date": "", "count": 0}


def _read_api_key() -> str:
    env_key = os.getenv("KEENABLE_API_KEY", "").strip()
    if env_key:
        return env_key
    if KEENABLE_ENV_FILE.is_file():
        try:
            for line in KEENABLE_ENV_FILE.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k.strip() == "KEENABLE_API_KEY":
                    return v.strip().strip('"').strip("'")
        except Exception:
            return ""
    return ""


def _daily_limit() -> int:
    raw = os.getenv("KEENABLE_NEWS_DAILY_LIMIT", "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    return DEFAULT_DAILY_LIMIT


def _usage_file() -> Path | None:
    p = os.getenv("KEENABLE_NEWS_USAGE_FILE", "").strip()
    return Path(p) if p else None


def _try_consume_quota(units: int = 1) -> bool:
    today = datetime.now().strftime("%Y-%m-%d")
    limit = _daily_limit()
    uf = _usage_file()
    if _USAGE_STATE.get("date") != today:
        _USAGE_STATE["date"] = today
        _USAGE_STATE["count"] = 0
        if uf and uf.is_file():
            try:
                saved = json.loads(uf.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("date") == today:
                    _USAGE_STATE["count"] = int(saved.get("count") or 0)
            except Exception:
                pass
    cur = int(_USAGE_STATE.get("count") or 0)
    if cur + units > limit:
        logger.warning("Keenable news enricher daily cap reached (%d/%d)", cur, limit)
        return False
    _USAGE_STATE["count"] = cur + units
    if uf:
        try:
            uf.parent.mkdir(parents=True, exist_ok=True)
            uf.write_text(json.dumps(_USAGE_STATE, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return True


def _cache_get(key: str) -> str | None:
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit is None:
        return None
    ts, val = hit
    if now - ts > CACHE_TTL_SEC:
        _CACHE.pop(key, None)
        return None
    _CACHE.move_to_end(key)
    return val


def _cache_set(key: str, val: str) -> None:
    now = time.monotonic()
    _CACHE[key] = (now, val)
    _CACHE.move_to_end(key)
    while len(_CACHE) > CACHE_MAX_SIZE:
        _CACHE.popitem(last=False)


def reset_enricher_state() -> None:
    """供单元测试重置内存缓存与日计数状态。"""
    _CACHE.clear()
    _USAGE_STATE["date"] = ""
    _USAGE_STATE["count"] = 0


def _is_fetchable_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("https://", "http://")):
        return False
    base = u.split("?", 1)[0].split("#", 1)[0].lower()
    if base.endswith(_SKIP_SUFFIXES):
        return False
    return True


async def enrich_breaking_news(
    client: httpx.AsyncClient,
    title: str,
    url: str,
    coins: list[str],
    source: str,
) -> str:
    """为高分首发快讯抓取原文要点或交叉信源；无 Key / 超时 / 熔断 / 报错一律返回空串。"""
    api_key = _read_api_key()
    if not api_key:
        return ""

    clean_url = (url or "").strip()
    clean_title = (title or "").strip()
    cache_key = clean_url if _is_fetchable_url(clean_url) else f"q:{clean_title[:120].lower()}"
    if not cache_key or cache_key == "q:":
        return ""

    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    parts: list[str] = []

    if _is_fetchable_url(clean_url) and _try_consume_quota(1):
        try:
            resp = await client.post(
                f"{KEENABLE_BASE_URL}/v1/fetch",
                headers=headers,
                json={
                    "urls": [clean_url],
                    "content": {
                        "prompt": "用不超过120字中文提取核心市场事实、具体数字/时间/涉事币种及是否官方确认",
                        "max_chars": 360,
                    },
                },
                timeout=4.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                results = data.get("results") if isinstance(data, dict) else []
                if isinstance(results, list) and results:
                    first = results[0]
                    if isinstance(first, dict) and not first.get("error"):
                        txt = str(first.get("content") or "").strip().replace("\n", " ")
                        if txt:
                            parts.append(f"原文要点: {txt[:240]}")
        except Exception as exc:
            logger.debug("Keenable news fetch skipped (%s): %s", source, type(exc).__name__)

    if not parts and clean_title and _try_consume_quota(1):
        coin_hint = f" {' '.join(coins[:2])}" if coins else ""
        query = f"{clean_title[:120]}{coin_hint}".strip()
        try:
            resp = await client.post(
                f"{KEENABLE_BASE_URL}/v1/search",
                headers=headers,
                json={
                    "query": query,
                    "mode": "realtime",
                    "max_results": 3,
                    "snippet_max_length": 180,
                },
                timeout=3.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                results = data.get("results") if isinstance(data, dict) else []
                if isinstance(results, list):
                    snips = []
                    for r in results[:3]:
                        if not isinstance(r, dict):
                            continue
                        rt = str(r.get("title") or "").strip()
                        rs = str(r.get("snippet") or "").strip().replace("\n", " ")
                        if rt or rs:
                            snips.append(f"[{rt[:48]}] {rs[:90]}")
                    if snips:
                        parts.append("交叉信源: " + " | ".join(snips))
        except Exception as exc:
            logger.debug("Keenable news search skipped (%s): %s", source, type(exc).__name__)

    result = " ; ".join(parts)[:380]
    if result:
        _cache_set(cache_key, result)
    return result
