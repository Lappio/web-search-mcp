"""TinyFish Search and Batch Fetch provider with multi-key rotation."""

from __future__ import annotations

from typing import Any

import httpx

from app.key_pool import KeyPool, KeyPoolExhaustedError
from app.providers.models import FetchResult, SearchResponse, SearchResult
from app.usage_log import UsageLogger


class ProviderError(RuntimeError):
    """Raised when a provider fails to return a usable response."""


def _is_quota_or_auth_error(status_code: int, text: str) -> tuple[bool, int]:
    """Return (should_rotate, cooldown_seconds)."""
    lower = text.lower()
    if status_code == 429 or "rate limit" in lower or "too many requests" in lower:
        return True, 60
    if status_code in (401, 402, 403) or "quota" in lower or "credit" in lower or "unauthorized" in lower:
        return True, 86400
    return False, 0


def _extract_search_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("results", "data", "items", "organic", "web", "entries"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for subkey in ("results", "items", "web", "organic"):
                    subval = val.get(subkey)
                    if isinstance(subval, list):
                        return [x for x in subval if isinstance(x, dict)]
    return []


def _extract_fetch_items(payload: Any, requested_urls: list[str]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("results", "data", "pages", "items", "urls"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                # Map of url -> page payload
                converted: list[dict[str, Any]] = []
                for k, v in val.items():
                    if isinstance(v, dict):
                        item = dict(v)
                        item.setdefault("url", k)
                        converted.append(item)
                    elif isinstance(v, str):
                        converted.append({"url": k, "content": v})
                if converted:
                    return converted
        # Single-page dict response
        if any(k in payload for k in ("markdown", "content", "text", "html")):
            single = dict(payload)
            if requested_urls:
                single.setdefault("url", requested_urls[0])
            return [single]
    return []


class TinyFishProvider:
    SEARCH_URL = "https://api.search.tinyfish.ai/"
    FETCH_URL = "https://api.fetch.tinyfish.ai/"

    def __init__(self, key_pool: KeyPool, usage_log: UsageLogger, client: httpx.AsyncClient) -> None:
        self.key_pool = key_pool
        self.usage_log = usage_log
        self.client = client

    def is_configured(self) -> bool:
        return self.key_pool.has_keys()

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        tried: set[str] = set()
        last_err = "no keys available"

        while True:
            try:
                entry = self.key_pool.acquire(exclude=tried, bucket="search", cost=1)
            except KeyPoolExhaustedError as exc:
                raise ProviderError(f"TinyFish search unavailable: {last_err or exc}") from exc

            tried.add(entry.raw_key)
            self.usage_log.log("tinyfish", "search")

            try:
                resp = await self.client.get(
                    self.SEARCH_URL,
                    params={"query": query},
                    headers={"X-API-Key": entry.raw_key, "Accept": "application/json"},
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
                raise ProviderError(f"TinyFish search failed: {last_err}")

            try:
                payload = resp.json()
            except ValueError as exc:
                raise ProviderError(f"TinyFish search returned invalid JSON: {exc}") from exc

            if isinstance(payload, dict) and payload.get("error"):
                err_msg = str(payload.get("error"))
                should_rotate, cooldown = _is_quota_or_auth_error(400, err_msg)
                last_err = err_msg
                if should_rotate:
                    self.key_pool.mark_cooldown(entry.raw_key, seconds=cooldown, reason=err_msg)
                    continue
                raise ProviderError(f"TinyFish search API error: {err_msg}")

            self.key_pool.mark_success(entry.raw_key)
            raw_items = _extract_search_items(payload)
            results: list[SearchResult] = []
            seen_urls: set[str] = set()

            for item in raw_items:
                url = str(item.get("url") or item.get("link") or "").strip()
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                title = str(item.get("title") or item.get("name") or url).strip()
                snippet = str(
                    item.get("snippet")
                    or item.get("description")
                    or item.get("content")
                    or item.get("text")
                    or ""
                ).strip()
                pub_date = (
                    item.get("published_date")
                    or item.get("publishedDate")
                    or item.get("date")
                    or item.get("age")
                )
                results.append(
                    SearchResult(
                        title=title,
                        url=url,
                        snippet=snippet[:600],
                        published_date=str(pub_date) if pub_date else None,
                        engine="tinyfish",
                    )
                )
                if len(results) >= max_results:
                    break

            answer = payload.get("answer") if isinstance(payload, dict) else None
            return SearchResponse(
                query=query,
                results=results,
                answer=str(answer) if answer else None,
                route=["tinyfish"],
            )

    async def fetch(self, urls: list[str]) -> list[FetchResult]:
        tried: set[str] = set()
        last_err = "no keys available"

        while True:
            try:
                entry = self.key_pool.acquire(exclude=tried, bucket="fetch", cost=len(urls))
            except KeyPoolExhaustedError as exc:
                raise ProviderError(f"TinyFish fetch unavailable: {last_err or exc}") from exc

            tried.add(entry.raw_key)
            self.usage_log.log("tinyfish", f"fetch:{len(urls)}")

            try:
                resp = await self.client.post(
                    self.FETCH_URL,
                    json={"urls": urls},
                    headers={
                        "X-API-Key": entry.raw_key,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout=60.0,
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
                raise ProviderError(f"TinyFish fetch failed: {last_err}")

            try:
                payload = resp.json()
            except ValueError as exc:
                raise ProviderError(f"TinyFish fetch returned invalid JSON: {exc}") from exc

            if isinstance(payload, dict) and payload.get("error"):
                err_msg = str(payload.get("error"))
                should_rotate, cooldown = _is_quota_or_auth_error(400, err_msg)
                last_err = err_msg
                if should_rotate:
                    self.key_pool.mark_cooldown(entry.raw_key, seconds=cooldown, reason=err_msg)
                    continue
                raise ProviderError(f"TinyFish fetch API error: {err_msg}")

            self.key_pool.mark_success(entry.raw_key)
            raw_items = _extract_fetch_items(payload, urls)
            by_url: dict[str, FetchResult] = {}

            for idx, item in enumerate(raw_items):
                url = str(
                    item.get("url")
                    or item.get("requested_url")
                    or (urls[idx] if idx < len(urls) else "")
                ).strip()
                if not url:
                    continue
                title = str(item.get("title") or "").strip()
                content = str(
                    item.get("markdown")
                    or item.get("content")
                    or item.get("text")
                    or item.get("body")
                    or ""
                ).strip()
                err = item.get("error")
                by_url[url] = FetchResult(
                    url=url,
                    title=title,
                    content=content,
                    engine="tinyfish",
                    error=str(err) if err else (None if content else "empty content"),
                )

            ordered: list[FetchResult] = []
            for u in urls:
                if u in by_url:
                    ordered.append(by_url[u])
                else:
                    # Try matching ignoring trailing slash
                    alt = by_url.get(u.rstrip("/")) or by_url.get(u + "/")
                    if alt:
                        ordered.append(alt)
                    else:
                        ordered.append(
                            FetchResult(url=u, engine="tinyfish", error="URL missing from TinyFish response")
                        )
            return ordered
