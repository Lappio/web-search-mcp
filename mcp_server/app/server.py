"""FastMCP Streamable HTTP server with Bearer Auth and 4-layer search instructions."""

from __future__ import annotations

import hmac
import json
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.cache import TTLCache
from app.config import load_settings
from app.key_pool import KeyPool
from app.providers.direct_fetch import DirectFetchProvider
from app.providers.remote_mcp import ExaProvider, ParallelProvider
from app.providers.searxng import SearXNGProvider
from app.providers.tavily import TavilyProvider
from app.providers.tinyfish import ProviderError, TinyFishProvider
from app.router import SearchRouter, format_fetch_results, format_search_response
from app.usage_log import UsageLogger

MCP_INSTRUCTIONS = """
Four-layer hybrid web search & page fetch MCP server. Decide engine by task type BEFORE searching:

1. Default precise search (entities / errors / products / Chinese or English keywords):
   -> Call `web_search(query, engine="auto")`. Runs TinyFish first (free) with self-hosted SearXNG backup and automatic Tavily fallback if results are empty or look like irrelevant filler ("硬凑结果", e.g. unrelated YouTube links). Do NOT burn Tavily directly unless doing cross-checks or explicit fallback.
2. Page & X/Twitter tweet content extraction:
   -> Call `web_fetch(urls, engine="auto")`. Supports batch URLs (up to 5). Uses TinyFish Fetch (clean Markdown, JS & X tweet full text) -> Exa `web_fetch_exa` -> local Trafilatura fallback.
3. Fresh breaking news / official sources / multi-query synthesis:
   -> Call `web_search(query, engine="parallel", queries=[...])`.
4. Semantic search / vague recall / person or tech relationship graphs:
   -> Call `web_search(query, engine="exa")`. WARNING: Exa often returns empty on complex Chinese queries — use `engine="auto"` or `engine="tavily"` for Chinese fallback.
5. Code repo internal docs / non-default branches:
   -> Do NOT rely on search engines; inspect via GitHub API (`api.github.com`) or `raw.githubusercontent.com` with `web_fetch`.

Hard quality rules (ALWAYS follow):
- Time-stamp gate: when user asks for "latest/recent", verify every candidate's publish date against today; flag anything >3 months old as stale risk.
- Constraint checklist: break requests into constraints (time range / target scope / source type / tone). If any constraint is unmet, report as "疑似 (unmet constraint)", never "已确认".
- Source-type matrix: check official docs, changelogs, company blogs, GitHub issues/PRs/RFCs, and community posts (HN/Reddit/X) systematically.
- Confidence grading: label conclusions as 确定 (verified) / 疑似 (partially verified) / 未找到.
- Correction loop: if the user corrects you, restate the requirement and diagnose whether intent or source type was wrong before searching further.
- Multi-engine convergence: for high-stakes facts, cross-check across 2 engines (e.g. `auto` + `tavily` or `parallel`); agreement raises confidence, disagreement means rethink the query.
- Ask vs keep searching: ask the user if two independent strategies both fail or conflict with a hard constraint.
""".strip()


class BearerAuthMiddleware:
    """Enforces Authorization: Bearer <token> on all routes except /health."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == "/mcp/":
            scope = dict(scope)
            scope["path"] = "/mcp"
            path = "/mcp"
        if path == "/health":
            await self.app(scope, receive, send)
            return

        if not self.token:
            resp = JSONResponse({"error": "server auth token not configured"}, status_code=503)
            await resp(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth_val = headers.get(b"authorization", b"").decode("latin-1").strip()
        prefix = "Bearer "
        provided = auth_val[len(prefix) :].strip() if auth_val.startswith(prefix) else ""

        if not provided or not hmac.compare_digest(provided, self.token):
            resp = JSONResponse(
                {"error": "unauthorized", "detail": "Valid Authorization: Bearer <token> header required."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _build_transport_security(allowed_hosts: list[str]):
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        expanded_hosts: list[str] = []
        for h in allowed_hosts:
            expanded_hosts.append(h)
            expanded_hosts.append(f"{h}:*")
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=expanded_hosts,
            allowed_origins=["*"],
        )
    except Exception:
        return None


def create_app() -> Starlette:
    settings = load_settings()
    usage_log = UsageLogger(settings.usage_log_path)
    search_cache = TTLCache(ttl_seconds=settings.search_cache_ttl, max_items=512)
    fetch_cache = TTLCache(ttl_seconds=settings.fetch_cache_ttl, max_items=256)

    http_client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        http2=False,
    )

    tinyfish_pool = KeyPool(
        "tinyfish",
        settings.tinyfish_api_keys,
        bucket_rpm_limits={
            "search": settings.tinyfish_search_rpm,
            "fetch": settings.tinyfish_fetch_rpm,
        },
    )
    tavily_pool = KeyPool("tavily", settings.tavily_api_keys)

    tinyfish = TinyFishProvider(tinyfish_pool, usage_log, http_client)
    searxng = SearXNGProvider(settings.searxng_base_url, usage_log, http_client)
    tavily = TavilyProvider(tavily_pool, usage_log, http_client)
    exa = ExaProvider(settings.exa_mcp_url, settings.exa_api_key, usage_log)
    parallel = ParallelProvider(settings.parallel_mcp_url, settings.parallel_api_key, usage_log)
    direct = DirectFetchProvider(usage_log, http_client)

    router = SearchRouter(
        tinyfish=tinyfish,
        searxng=searxng,
        tavily=tavily,
        exa=exa,
        parallel=parallel,
        direct=direct,
        search_cache=search_cache,
        fetch_cache=fetch_cache,
    )

    transport_security = _build_transport_security(settings.mcp_allowed_hosts)
    mcp_kwargs = {
        "name": "vps-search",
        "instructions": MCP_INSTRUCTIONS,
        "stateless_http": True,
        "streamable_http_path": "/mcp",
    }
    if transport_security is not None:
        mcp_kwargs["transport_security"] = transport_security

    mcp = FastMCP(**mcp_kwargs)

    @mcp.tool()
    async def web_search(
        query: str,
        engine: Literal["auto", "tinyfish", "searxng", "tavily", "exa", "parallel"] = "auto",
        max_results: int = 5,
        depth: Literal["basic", "advanced"] = "basic",
        topic: Literal["general", "news"] = "general",
        time_range: Literal["day", "week", "month", "year"] | None = None,
        queries: list[str] | None = None,
    ) -> str:
        """Search the live web using the 4-layer hybrid search router.

        Args:
            query: Search query (or overall research objective when engine='parallel').
            engine:
                - 'auto' (default): TinyFish first (free) + SearXNG backup + automatic Tavily fallback if empty/suspicious.
                - 'tinyfish': Force TinyFish Search (precise keywords, Chinese & English).
                - 'searxng': Force local self-hosted SearXNG (unlimited multi-engine aggregation).
                - 'tavily': Force Tavily Search (multi-key rotated exact fallback / cross-check).
                - 'exa': Semantic search, vague recall, person/entity/tech graphs (avoid complex Chinese queries).
                - 'parallel': Breaking news, official sources, multi-query aggregation (accepts optional `queries` list).
            max_results: Maximum number of results to return (1-20, default 5).
            depth: Search depth for Tavily ('basic' or 'advanced').
            topic: 'general' or 'news' (used by SearXNG and Tavily).
            time_range: Optional recency filter: 'day', 'week', 'month', or 'year'.
            queries: Optional list of sub-queries for multi-query aggregation when engine='parallel'.
        """
        try:
            resp, cached = await router.search(
                query,
                engine=engine,
                max_results=max_results,
                depth=depth,
                topic=topic,
                time_range=time_range,
                queries=queries,
            )
            return format_search_response(resp, cached=cached)
        except (ProviderError, ValueError) as exc:
            return f"[Error] {exc}"

    @mcp.tool()
    async def web_fetch(
        urls: list[str] | str,
        engine: Literal["auto", "tinyfish", "exa", "direct"] = "auto",
        max_chars_per_url: int = 12000,
    ) -> str:
        """Fetch one or multiple webpages (up to 5 URLs) and return clean Markdown text.

        Handles JavaScript-rendered pages and X/Twitter full tweets via TinyFish Fetch,
        automatically falling back to Exa `web_fetch_exa` and local Trafilatura extraction.

        Args:
            urls: A single URL string or a list of up to 5 HTTP/HTTPS URLs.
            engine: 'auto' (TinyFish -> Exa -> direct), 'tinyfish', 'exa', or 'direct'.
            max_chars_per_url: Character budget per URL (default 12000) to protect context length.
        """
        url_list = [urls] if isinstance(urls, str) else list(urls)
        try:
            items = await router.fetch(url_list, engine=engine)
            return format_fetch_results(items, max_chars_per_url=max(1000, min(max_chars_per_url, 60000)))
        except (ProviderError, ValueError) as exc:
            return f"[Error] {exc}"

    @mcp.tool()
    async def search_status() -> str:
        """Inspect health, key pool availability, remote MCP connectivity, cache hit rate, and usage counters."""
        searx_ok, searx_detail = await searxng.ping()
        exa_ok, exa_detail = await exa.ping()
        parallel_ok, parallel_detail = await parallel.ping()

        report = {
            "layers": {
                "L1_tinyfish": tinyfish_pool.status(),
                "L1_searxng": {"ok": searx_ok, "detail": searx_detail, "url": settings.searxng_base_url},
                "L2_tavily": tavily_pool.status(),
                "L3_exa_mcp": {"ok": exa_ok, "tools_or_error": exa_detail, "url": settings.exa_mcp_url},
                "L4_parallel_mcp": {
                    "ok": parallel_ok,
                    "tools_or_error": parallel_detail,
                    "url": settings.parallel_mcp_url,
                },
            },
            "cache": {
                "search": search_cache.stats(),
                "fetch": fetch_cache.stats(),
            },
            "usage": usage_log.summary(),
        }
        return json.dumps(report, indent=2, ensure_ascii=False)

    mcp_http_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp.session_manager.run():
            try:
                yield
            finally:
                await http_client.aclose()

    async def health(_request):
        return JSONResponse({"status": "ok"})

    starlette_app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Mount("/", app=mcp_http_app),
        ],
        lifespan=lifespan,
    )
    starlette_app.add_middleware(BearerAuthMiddleware, token=settings.mcp_auth_token)
    return starlette_app


app = create_app()
