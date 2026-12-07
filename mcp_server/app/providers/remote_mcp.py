"""Streamable HTTP remote MCP proxy for Exa (L3) and Parallel (L4)."""

from __future__ import annotations

import asyncio
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from app.providers.models import FetchResult, SearchResponse
from app.providers.tinyfish import ProviderError
from app.usage_log import UsageLogger


def _extract_mcp_text(result: Any) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(str(text))
    return "\n\n".join(parts).strip()


class RemoteMCPBridge:
    """Calls upstream Streamable HTTP MCP servers with dynamic tool schema matching."""

    def __init__(
        self,
        name: str,
        url: str,
        usage_log: UsageLogger,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        self.name = name
        self.url = url
        self.usage_log = usage_log
        self.headers = headers or {}
        self.timeout_seconds = timeout_seconds
        self._tool_schemas: dict[str, dict[str, Any]] | None = None
        self._schema_lock = asyncio.Lock()

    async def _discover_tools(self, session: ClientSession) -> dict[str, dict[str, Any]]:
        if self._tool_schemas is not None:
            return self._tool_schemas
        async with self._schema_lock:
            if self._tool_schemas is not None:
                return self._tool_schemas
            resp = await session.list_tools()
            schemas: dict[str, dict[str, Any]] = {}
            for tool in resp.tools:
                schemas[tool.name] = getattr(tool, "inputSchema", None) or {}
            self._tool_schemas = schemas
            return schemas

    async def call_tool(
        self,
        preferred_names: list[str],
        candidate_args: dict[str, Any],
        log_action: str,
    ) -> str:
        self.usage_log.log(self.name, log_action)

        async def _run() -> str:
            async with streamablehttp_client(
                self.url,
                headers=self.headers or None,
                timeout=self.timeout_seconds,
            ) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    schemas = await self._discover_tools(session)

                    tool_name = None
                    for name in preferred_names:
                        if name in schemas:
                            tool_name = name
                            break
                    if tool_name is None:
                        available = ", ".join(sorted(schemas.keys())) or "none"
                        raise ProviderError(
                            f"{self.name} MCP missing expected tools {preferred_names}; available: {available}"
                        )

                    schema_props = (schemas.get(tool_name) or {}).get("properties", {})
                    if schema_props:
                        filtered_args = {
                            k: v for k, v in candidate_args.items() if k in schema_props and v is not None
                        }
                    else:
                        filtered_args = {k: v for k, v in candidate_args.items() if v is not None}

                    result = await session.call_tool(tool_name, arguments=filtered_args)
                    text = _extract_mcp_text(result)
                    if getattr(result, "isError", False):
                        raise ProviderError(f"{self.name} MCP tool '{tool_name}' error: {text[:300]}")
                    return text

        try:
            return await asyncio.wait_for(_run(), timeout=self.timeout_seconds + 5.0)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"{self.name} MCP call failed: {exc}") from exc

    async def ping(self) -> tuple[bool, list[str] | str]:
        async def _check() -> list[str]:
            async with streamablehttp_client(
                self.url,
                headers=self.headers or None,
                timeout=12.0,
            ) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    schemas = await self._discover_tools(session)
                    return sorted(schemas.keys())

        try:
            tools = await asyncio.wait_for(_check(), timeout=15.0)
            return True, tools
        except Exception as exc:
            return False, str(exc)[:200]


class ExaProvider:
    def __init__(self, url: str, api_key: str, usage_log: UsageLogger) -> None:
        headers = {"x-api-key": api_key} if api_key else {}
        self.bridge = RemoteMCPBridge("exa", url, usage_log, headers=headers)

    async def ping(self) -> tuple[bool, list[str] | str]:
        return await self.bridge.ping()

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        text = await self.bridge.call_tool(
            preferred_names=["web_search_exa", "web_search_advanced_exa"],
            candidate_args={
                "query": query,
                "numResults": max_results,
                "num_results": max_results,
            },
            log_action="search",
        )
        return SearchResponse(query=query, route=["exa"], raw_text=text)

    async def fetch(self, urls: list[str]) -> list[FetchResult]:
        results: list[FetchResult] = []
        for url in urls:
            try:
                text = await self.bridge.call_tool(
                    preferred_names=["web_fetch_exa", "crawling_exa"],
                    candidate_args={
                        "url": url,
                        "urls": [url],
                    },
                    log_action="fetch:1",
                )
                results.append(
                    FetchResult(
                        url=url,
                        content=text,
                        engine="exa",
                        error=None if text else "empty content",
                    )
                )
            except ProviderError as exc:
                results.append(FetchResult(url=url, engine="exa", error=str(exc)))
        return results


class ParallelProvider:
    def __init__(self, url: str, api_key: str, usage_log: UsageLogger) -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.bridge = RemoteMCPBridge("parallel", url, usage_log, headers=headers)

    async def ping(self) -> tuple[bool, list[str] | str]:
        return await self.bridge.ping()

    async def search(
        self,
        query: str,
        max_results: int = 5,
        queries: list[str] | None = None,
    ) -> SearchResponse:
        search_queries = queries if queries else [query]
        text = await self.bridge.call_tool(
            preferred_names=["web_search", "web_search_preview"],
            candidate_args={
                "objective": query,
                "query": query,
                "search_queries": search_queries,
                "queries": search_queries,
                "max_results": max_results,
                "max_chars_per_result": 1500,
            },
            log_action="search",
        )
        return SearchResponse(query=query, route=["parallel"], raw_text=text)
