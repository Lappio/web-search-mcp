"""Self-hosted SearXNG JSON API provider."""

from __future__ import annotations

import httpx

from app.providers.models import SearchResponse, SearchResult
from app.providers.tinyfish import ProviderError
from app.usage_log import UsageLogger


class SearXNGProvider:
    def __init__(self, base_url: str, usage_log: UsageLogger, client: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.usage_log = usage_log
        self.client = client

    async def ping(self) -> tuple[bool, str]:
        try:
            resp = await self.client.get(f"{self.base_url}/healthz", timeout=5.0)
            if resp.status_code == 200:
                return True, "ok"
            # Some SearXNG versions don't expose /healthz; test root
            resp2 = await self.client.get(f"{self.base_url}/", timeout=5.0)
            return (resp2.status_code == 200, f"HTTP {resp2.status_code}")
        except httpx.HTTPError as exc:
            return False, str(exc)

    async def search(
        self,
        query: str,
        max_results: int = 5,
        topic: str = "general",
        time_range: str | None = None,
    ) -> SearchResponse:
        params: dict[str, str] = {
            "q": query,
            "format": "json",
        }
        if topic == "news":
            params["categories"] = "news"
        if time_range in ("day", "week", "month", "year"):
            params["time_range"] = time_range

        self.usage_log.log("searxng", "search")

        try:
            resp = await self.client.get(
                f"{self.base_url}/search",
                params=params,
                headers={"Accept": "application/json"},
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"SearXNG network error: {exc}") from exc

        if resp.status_code != 200:
            raise ProviderError(f"SearXNG HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ProviderError(f"SearXNG returned invalid JSON: {exc}") from exc

        raw_results = payload.get("results", []) if isinstance(payload, dict) else []
        results: list[SearchResult] = []
        seen_urls: set[str] = set()

        for item in raw_results:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = str(item.get("title") or url).strip()
            snippet = str(item.get("content") or "").strip()
            pub_date = item.get("publishedDate") or item.get("pubdate")
            engines = item.get("engines")
            sub_engine = ",".join(engines) if isinstance(engines, list) else str(item.get("engine") or "searxng")
            score = item.get("score")
            results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=snippet[:600],
                    published_date=str(pub_date) if pub_date else None,
                    engine=f"searxng({sub_engine})",
                    score=float(score) if isinstance(score, (int, float)) else None,
                )
            )
            if len(results) >= max_results:
                break

        return SearchResponse(
            query=query,
            results=results,
            route=["searxng"],
        )
