"""Unit tests for KeyPool, anti-filler heuristic, auto-fallback router, and usage logging."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.cache import TTLCache
from app.key_pool import KeyPool, KeyPoolExhaustedError
from app.providers.models import FetchResult, SearchResponse, SearchResult
from app.providers.tinyfish import ProviderError
from app.router import SearchRouter, detect_suspicious_results
from app.usage_log import UsageLogger


def test_key_pool_rotation_and_cooldown():
    pool = KeyPool("tavily", ["test-tavily-key-one-12345", "test-tavily-key-two-67890"])
    first = pool.acquire()
    second = pool.acquire()
    assert first.raw_key != second.raw_key

    # Put first key in cooldown and ensure it is skipped
    pool.mark_cooldown(first.raw_key, seconds=60, reason="429 rate limit")
    third = pool.acquire()
    assert third.raw_key == second.raw_key

    # Exclude the only remaining key -> exhausted
    with pytest.raises(KeyPoolExhaustedError):
        pool.acquire(exclude={second.raw_key})

    st = pool.status()
    assert st["configured"] == 2
    assert st["available"] == 1


def test_key_pool_sliding_window_limit():
    pool = KeyPool("tinyfish", ["test-tiny-key-1111111111"], bucket_rpm_limits={"search": 2})
    pool.acquire(bucket="search", cost=1)
    pool.acquire(bucket="search", cost=1)
    with pytest.raises(KeyPoolExhaustedError):
        pool.acquire(bucket="search", cost=1)


def test_detect_suspicious_results():
    assert detect_suspicious_results("deepseek r1", []) == "empty_results"

    # YouTube filler anomaly when query didn't ask for video
    yt_filler = [
        SearchResult(title="Random clip", url="https://www.youtube.com/watch?v=1", snippet="hello"),
        SearchResult(title="Another clip", url="https://youtu.be/2", snippet="world"),
    ]
    assert detect_suspicious_results("nginx reverse proxy 502 error", yt_filler) == "youtube_filler_anomaly"

    # Low relevance overlap
    unrelated = [
        SearchResult(title="Banana bread recipe", url="https://example.com/bread", snippet="bake for 40 min"),
        SearchResult(title="Gardening tips", url="https://example.com/garden", snippet="water plants"),
    ]
    assert detect_suspicious_results("Kubernetes Pod CrashLoopBackOff 排查", unrelated) == "low_relevance_overlap"

    # Good Chinese + English results
    good = [
        SearchResult(
            title="Kubernetes CrashLoopBackOff 常见原因排查",
            url="https://example.com/k8s",
            snippet="排查 Kubernetes Pod 启动崩溃与日志定位",
        )
    ]
    assert detect_suspicious_results("Kubernetes Pod CrashLoopBackOff 排查", good) is None


def test_usage_logger_csv_format(tmp_path: Path):
    log_file = tmp_path / "usage.log"
    logger = UsageLogger(str(log_file))
    logger.log("tinyfish", "search")
    logger.log("tinyfish", "fetch:3")
    logger.log("tavily", "search")

    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    assert lines[0].endswith(",tinyfish,search")
    assert lines[1].endswith(",tinyfish,fetch:3")

    summary = logger.summary()
    assert summary["today"]["tinyfish:search"] == 1
    assert summary["today"]["tinyfish:fetch"] == 1
    assert summary["today"]["tavily:search"] == 1


def test_router_auto_fallback_to_tavily_on_filler():
    tinyfish = AsyncMock()
    tinyfish.is_configured = lambda: True
    tinyfish.search.return_value = SearchResponse(
        query="OpenCode Go DeepSeek",
        results=[
            SearchResult(title="Unrelated Video 1", url="https://www.youtube.com/watch?v=aaa", snippet="music"),
            SearchResult(title="Unrelated Video 2", url="https://www.youtube.com/watch?v=bbb", snippet="vlog"),
        ],
        route=["tinyfish"],
    )

    searxng = AsyncMock()
    tavily = AsyncMock()
    tavily.is_configured = lambda: True
    tavily.search.return_value = SearchResponse(
        query="OpenCode Go DeepSeek",
        results=[
            SearchResult(
                title="OpenCode Go DeepSeek Integration",
                url="https://docs.example.com/opencode-deepseek",
                snippet="Configure DeepSeek in OpenCode Go gateway.",
                engine="tavily",
            )
        ],
        answer="Use the OpenCode Go endpoint with DeepSeek.",
        route=["tavily"],
    )

    router = SearchRouter(
        tinyfish=tinyfish,
        searxng=searxng,
        tavily=tavily,
        exa=AsyncMock(),
        parallel=AsyncMock(),
        direct=AsyncMock(),
        search_cache=TTLCache(60),
        fetch_cache=TTLCache(60),
    )

    resp, cached = asyncio.run(router.search("OpenCode Go DeepSeek", engine="auto", max_results=5))
    assert not cached
    assert any("tavily(fallback:youtube_filler_anomaly)" in r for r in resp.route)
    assert resp.results[0].engine == "tavily"
    assert resp.answer is not None


def test_router_auto_fallback_to_searxng_when_tinyfish_fails():
    tinyfish = AsyncMock()
    tinyfish.is_configured = lambda: True
    tinyfish.search.side_effect = ProviderError("429 rate limited")

    searxng = AsyncMock()
    searxng.search.return_value = SearchResponse(
        query="FastMCP stateless http",
        results=[
            SearchResult(
                title="FastMCP stateless_http documentation",
                url="https://modelcontextprotocol.io/docs",
                snippet="Use stateless_http=True with Streamable HTTP.",
                engine="searxng(google)",
            )
        ],
        route=["searxng"],
    )

    tavily = AsyncMock()
    tavily.is_configured = lambda: True

    router = SearchRouter(
        tinyfish=tinyfish,
        searxng=searxng,
        tavily=tavily,
        exa=AsyncMock(),
        parallel=AsyncMock(),
        direct=AsyncMock(),
        search_cache=TTLCache(60),
        fetch_cache=TTLCache(60),
    )

    resp, _ = asyncio.run(router.search("FastMCP stateless http", engine="auto", max_results=5))
    assert resp.route == ["searxng"]
    assert not tavily.search.called


def test_router_fetch_cascade():
    tinyfish = AsyncMock()
    tinyfish.is_configured = lambda: True
    tinyfish.fetch.return_value = [
        FetchResult(url="https://example.com/a", engine="tinyfish", error="blocked"),
    ]
    exa = AsyncMock()
    exa.fetch.return_value = [
        FetchResult(url="https://example.com/a", content="A" * 120, engine="exa"),
    ]
    direct = AsyncMock()

    router = SearchRouter(
        tinyfish=tinyfish,
        searxng=AsyncMock(),
        tavily=AsyncMock(),
        exa=exa,
        parallel=AsyncMock(),
        direct=direct,
        search_cache=TTLCache(60),
        fetch_cache=TTLCache(60),
    )

    items = asyncio.run(router.fetch(["https://example.com/a"], engine="auto"))
    assert len(items) == 1
    assert items[0].engine == "exa"
    assert not direct.fetch.called
