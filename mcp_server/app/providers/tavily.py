"""Tavily Search API provider with multi-key rotation and cooldown."""

from __future__ import annotations

import httpx

from app.key_pool import KeyPool, KeyPoolExhaustedError
from app.providers.models import SearchResponse, SearchResult
from app.providers.tinyfish import ProviderError, _is_quota_or_auth_error
from app.usage_log import UsageLogger


class TavilyProvider:
    SEARCH_URL = "https://api.tavily.com/search"

    def __init__(self, key_pool: KeyPool, usage_log: UsageLogger, client: httpx.AsyncClient) -> None:
        self.key_pool = key_pool
        self.usage_log = usage_log
        self.client = client

    def is_configured(self) -> bool:
        return self.key_pool.has_keys()

    async def search(
        self,
        query: str,
        max_results: int = 5,
        depth: str = "basic",
        topic: str = "general",
        time_range: str | None = None,
    ) -> SearchResponse:
        tried: set[str] = set()
        last_err = "no keys available"

        body: dict = {
            "query": query,
            "search_depth": "advanced" if depth == "advanced" else "basic",
            "max_results": max(1, min(max_results, 20)),
            "include_answer": True,
        }
        if topic == "news":
            body["topic"] = "news"
        if time_range in ("day", "week", "month", "year"):
            body["time_range"] = time_range

        while True:
            try:
                entry = self.key_pool.acquire(exclude=tried)
            except KeyPoolExhaustedError as exc:
                raise ProviderError(f"Tavily unavailable: {last_err or exc}") from exc

            tried.add(entry.raw_key)
            self.usage_log.log("tavily", "search")

            try:
                resp = await self.client.post(
                    self.SEARCH_URL,
                    json=body,
                    headers={
                        "Authorization": f"Bearer {entry.raw_key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout=30.0,
                )
            except httpx.HTTPError as exc:
                last_err = f"network error: {exc}"
                continue

            if resp.status_code != 200:
                should_rotate, cooldown = _is_quota_or_auth_error(resp.status_code, resp.text)
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if should_rotate:
                    self.key_pool.mark_cooldown(entry.raw_key, seconds=cooldown, reason=last_err)
                    continue
                raise ProviderError(f"Tavily failed: {last_err}")

            try:
                payload = resp.json()
            except ValueError as exc:
                raise ProviderError(f"Tavily returned invalid JSON: {exc}") from exc

            if isinstance(payload, dict) and payload.get("error"):
                err_val = payload["error"]
                err_msg = err_val.get("message", str(err_val)) if isinstance(err_val, dict) else str(err_val)
                should_rotate, cooldown = _is_quota_or_auth_error(400, err_msg)
                last_err = err_msg
                if should_rotate:
                    self.key_pool.mark_cooldown(entry.raw_key, seconds=cooldown, reason=err_msg)
                    continue
                raise ProviderError(f"Tavily API error: {err_msg}")

            self.key_pool.mark_success(entry.raw_key)
            results: list[SearchResult] = []
            for item in payload.get("results", []):
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                results.append(
                    SearchResult(
                        title=str(item.get("title") or url).strip(),
                        url=url,
                        snippet=str(item.get("content") or "").strip()[:600],
                        published_date=str(item["published_date"]) if item.get("published_date") else None,
                        engine="tavily",
                        score=float(item["score"]) if isinstance(item.get("score"), (int, float)) else None,
                    )
                )
                if len(results) >= max_results:
                    break

            answer = payload.get("answer")
            return SearchResponse(
                query=query,
                results=results,
                answer=str(answer) if answer else None,
                route=["tavily"],
            )
