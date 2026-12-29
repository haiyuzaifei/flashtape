from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from src.terminal import keenable_enricher as ke


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    async def post(self, url: str, headers=None, json=None, timeout=None):
        self.calls.append((url, json or {}))
        return await self._handler(url, headers or {}, json or {})


def test_no_key_skips_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ke.reset_enricher_state()
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setattr(ke, "KEENABLE_ENV_FILE", tmp_path / "missing.env")

    async def _fail(*args, **kwargs):
        raise AssertionError("should not call network without key")

    c = _FakeClient(_fail)
    out = asyncio.run(ke.enrich_breaking_news(c, "BTC breaks ATH", "https://example.com/news", ["BTC"], "TreeNews"))
    assert out == ""
    assert c.calls == []


def test_fetch_cache_and_daily_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    ke.reset_enricher_state()
    monkeypatch.setenv("KEENABLE_API_KEY", "keen_test_dummy")
    monkeypatch.setenv("KEENABLE_NEWS_DAILY_LIMIT", "1")
    monkeypatch.delenv("KEENABLE_NEWS_USAGE_FILE", raising=False)

    async def _ok(url: str, headers: dict, body: dict):
        assert headers["X-API-Key"] == "keen_test_dummy"
        return _FakeResp(
            200,
            {"results": [{"url": body["urls"][0], "content": "SEC 官方确认批准新规则，涉及 BTC。"}]},
        )

    c = _FakeClient(_ok)
    r1 = asyncio.run(ke.enrich_breaking_news(c, "SEC approves", "https://sec.gov/rule1", ["BTC"], "TreeNews"))
    assert "SEC 官方确认" in r1
    assert len(c.calls) == 1

    # 同 URL 命中 2h TTL 缓存，不再耗请求
    r2 = asyncio.run(ke.enrich_breaking_news(c, "SEC approves", "https://sec.gov/rule1", ["BTC"], "TreeNews"))
    assert r2 == r1
    assert len(c.calls) == 1

    # 新 URL 触达日限 1 熔断，返回空串
    r3 = asyncio.run(ke.enrich_breaking_news(c, "Another", "https://sec.gov/rule2", ["ETH"], "TreeNews"))
    assert r3 == ""
    assert len(c.calls) == 1


def test_fetch_error_falls_back_to_realtime_search(monkeypatch: pytest.MonkeyPatch) -> None:
    ke.reset_enricher_state()
    monkeypatch.setenv("KEENABLE_API_KEY", "keen_test_dummy")
    monkeypatch.setenv("KEENABLE_NEWS_DAILY_LIMIT", "10")

    async def _handler(url: str, headers: dict, body: dict):
        if url.endswith("/v1/fetch"):
            return _FakeResp(200, {"results": [{"url": body["urls"][0], "error": {"status": 422, "code": "paywalled"}}]})
        if url.endswith("/v1/search"):
            assert body.get("mode") == "realtime"
            return _FakeResp(
                200,
                {"results": [{"title": "Reuters Confirm", "snippet": "Official filing confirmed BTC ETF inflow."}]},
            )
        return _FakeResp(404, {})

    c = _FakeClient(_handler)
    res = asyncio.run(ke.enrich_breaking_news(c, "BTC ETF inflow surge", "https://paywalled.example/a", ["BTC"], "TreeNews"))
    assert "交叉信源" in res
    assert "Reuters Confirm" in res


def test_timeout_and_429_graceful_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    ke.reset_enricher_state()
    monkeypatch.setenv("KEENABLE_API_KEY", "keen_test_dummy")
    monkeypatch.setenv("KEENABLE_NEWS_DAILY_LIMIT", "10")

    async def _err(url: str, headers: dict, body: dict):
        return _FakeResp(429, {"error": "rate_limited"})

    c = _FakeClient(_err)
    res = asyncio.run(ke.enrich_breaking_news(c, "Shock", "https://example.com/shock", ["SOL"], "ODaily"))
    assert res == ""
