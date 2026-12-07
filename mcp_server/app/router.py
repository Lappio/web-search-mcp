"""Four-layer search & fetch router with relevance checks and automatic fallback."""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlparse

from app.cache import TTLCache
from app.providers.direct_fetch import DirectFetchProvider, validate_public_url
from app.providers.models import FetchResult, SearchResponse, SearchResult
from app.providers.remote_mcp import ExaProvider, ParallelProvider
from app.providers.searxng import SearXNGProvider
from app.providers.tavily import TavilyProvider
from app.providers.tinyfish import ProviderError, TinyFishProvider

_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "when", "where", "how",
    "why", "who", "are", "was", "were", "have", "has", "had", "not", "but", "can", "will",
    "about", "into", "over", "after", "before", "between", "under", "new", "latest", "best",
    "教程", "什么", "怎么", "如何", "为什么", "最新", "近期", "以及", "还是", "或者", "关于", "一下",
}


def extract_query_tokens(query: str) -> list[str]:
    """Extract normalized English words and CJK 2-grams for bilingual relevance checks."""
    q = query.lower().strip()
    tokens: list[str] = []

    for word in re.findall(r"[a-z0-9][a-z0-9._+-]{1,}", q):
        if word not in _STOPWORDS:
            tokens.append(word)

    for cjk_run in re.findall(r"[\u4e00-\u9fff]+", q):
        if len(cjk_run) <= 2:
            if cjk_run not in _STOPWORDS:
                tokens.append(cjk_run)
        else:
            for i in range(len(cjk_run) - 1):
                gram = cjk_run[i : i + 2]
                if gram not in _STOPWORDS:
                    tokens.append(gram)

    # Deduplicate preserving order
    return list(dict.fromkeys(tokens))


def detect_suspicious_results(query: str, results: list[SearchResult]) -> str | None:
    """Return a reason string if results look empty or like filler ('硬凑结果'), else None."""
    if not results:
        return "empty_results"

    q_lower = query.lower()
    wants_video = any(k in q_lower for k in ("youtube", "youtu.be", "video", "视频", "b站", "bilibili", "vlog"))

    if not wants_video:
        yt_count = sum(
            1
            for r in results
            if "youtube.com" in r.url.lower() or "youtu.be" in r.url.lower()
        )
        if len(results) >= 2 and yt_count / len(results) >= 0.6:
            return "youtube_filler_anomaly"

    tokens = extract_query_tokens(query)
    if not tokens:
        return None

    matched_results = 0
    for r in results:
        haystack = f"{r.title} {r.snippet} {r.url}".lower()
        hits = sum(1 for tok in tokens if tok in haystack)
        # Require at least 1 token match (or 25% of tokens for longer queries)
        threshold = 1 if len(tokens) <= 3 else max(2, int(len(tokens) * 0.25))
        if hits >= threshold:
            matched_results += 1

    if matched_results == 0:
        return "low_relevance_overlap"

    return None


def _merge_results(primary: list[SearchResult], secondary: list[SearchResult], limit: int) -> list[SearchResult]:
    merged: list[SearchResult] = []
    seen: set[str] = set()
    for item in (*primary, *secondary):
        norm = item.url.rstrip("/").lower()
        if norm in seen:
            continue
        seen.add(norm)
        merged.append(item)
        if len(merged) >= limit:
            break
    return merged


def format_search_response(resp: SearchResponse, *, cached: bool = False) -> str:
    route_str = " -> ".join(resp.route) if resp.route else "unknown"
    cache_tag = " | cached" if cached else ""
    lines = [f"[Route: {route_str}{cache_tag}]"]

    if resp.warnings:
        for w in resp.warnings:
            lines.append(f"[Note: {w}]")

    if resp.raw_text:
        lines.append("")
        lines.append(resp.raw_text)
        return "\n".join(lines).strip()

    if resp.answer:
        lines.append("")
        lines.append(f"Summary Answer: {resp.answer}")

    if not resp.results:
        lines.append("")
        lines.append("No results found.")
        return "\n".join(lines).strip()

    lines.append("")
    for idx, r in enumerate(resp.results, start=1):
        meta_parts = []
        if r.published_date:
            meta_parts.append(f"Date: {r.published_date}")
        if r.engine:
            meta_parts.append(f"Engine: {r.engine}")
        meta = f" ({' | '.join(meta_parts)})" if meta_parts else ""
        lines.append(f"{idx}. **{r.title}**{meta}")
        lines.append(f"   URL: {r.url}")
        if r.snippet:
            lines.append(f"   {r.snippet}")
        lines.append("")

    return "\n".join(lines).strip()


def format_fetch_results(items: list[FetchResult], max_chars_per_url: int) -> str:
    sections: list[str] = []
    for idx, item in enumerate(items, start=1):
        header = f"### [{idx}] {item.title or item.url}\nURL: {item.url} | Engine: {item.engine}"
        if item.error and not item.content:
            sections.append(f"{header}\nError: {item.error}")
            continue

        content = item.content
        truncated = item.truncated
        if max_chars_per_url > 0 and len(content) > max_chars_per_url:
            content = content[:max_chars_per_url].rstrip() + "\n\n...[truncated]"
            truncated = True

        trunc_note = " (truncated)" if truncated else ""
        sections.append(f"{header}{trunc_note}\n\n{content}")

    return "\n\n---\n\n".join(sections).strip()


class SearchRouter:
    def __init__(
        self,
        *,
        tinyfish: TinyFishProvider,
        searxng: SearXNGProvider,
        tavily: TavilyProvider,
        exa: ExaProvider,
        parallel: ParallelProvider,
        direct: DirectFetchProvider,
        search_cache: TTLCache,
        fetch_cache: TTLCache,
    ) -> None:
        self.tinyfish = tinyfish
        self.searxng = searxng
        self.tavily = tavily
        self.exa = exa
        self.parallel = parallel
        self.direct = direct
        self.search_cache = search_cache
        self.fetch_cache = fetch_cache

    @staticmethod
    def _cache_key(prefix: str, payload: dict) -> str:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return f"{prefix}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"

    async def search(
        self,
        query: str,
        *,
        engine: str = "auto",
        max_results: int = 5,
        depth: str = "basic",
        topic: str = "general",
        time_range: str | None = None,
        queries: list[str] | None = None,
    ) -> tuple[SearchResponse, bool]:
        query = query.strip()
        max_results = max(1, min(int(max_results), 20))
        engine = (engine or "auto").strip().lower()

        ckey = self._cache_key(
            "search",
            {
                "q": query,
                "engine": engine,
                "max": max_results,
                "depth": depth,
                "topic": topic,
                "time_range": time_range,
                "queries": queries,
            },
        )
        cached = self.search_cache.get(ckey)
        if cached is not None:
            return cached, True

        if engine == "tinyfish":
            resp = await self.tinyfish.search(query, max_results=max_results)
        elif engine == "searxng":
            resp = await self.searxng.search(query, max_results=max_results, topic=topic, time_range=time_range)
        elif engine == "tavily":
            resp = await self.tavily.search(
                query, max_results=max_results, depth=depth, topic=topic, time_range=time_range
            )
        elif engine == "exa":
            resp = await self.exa.search(query, max_results=max_results)
        elif engine == "parallel":
            resp = await self.parallel.search(query, max_results=max_results, queries=queries)
        elif engine == "auto":
            resp = await self._search_auto(
                query,
                max_results=max_results,
                depth=depth,
                topic=topic,
                time_range=time_range,
            )
        else:
            raise ValueError(
                f"Unsupported engine '{engine}'. Choose from: auto, tinyfish, searxng, tavily, exa, parallel."
            )

        if resp.results or resp.raw_text:
            self.search_cache.set(ckey, resp)
        return resp, False

    async def _search_auto(
        self,
        query: str,
        *,
        max_results: int,
        depth: str,
        topic: str,
        time_range: str | None,
    ) -> SearchResponse:
        route: list[str] = []
        warnings: list[str] = []
        primary_resp: SearchResponse | None = None
        tried_searxng = False

        # Layer 1A: TinyFish (free default primary)
        if self.tinyfish.is_configured():
            try:
                primary_resp = await self.tinyfish.search(query, max_results=max_results)
                route.append("tinyfish")
            except ProviderError as exc:
                warnings.append(f"TinyFish skipped ({exc})")

        # Layer 1B: Self-hosted SearXNG if TinyFish was skipped/failed or returned too few
        if primary_resp is None:
            tried_searxng = True
            try:
                primary_resp = await self.searxng.search(
                    query, max_results=max_results, topic=topic, time_range=time_range
                )
                route.append("searxng")
            except ProviderError as exc:
                warnings.append(f"SearXNG skipped ({exc})")

        # Check quality / anti-filler ("硬凑结果")
        suspicious_reason = (
            "l1_failed"
            if primary_resp is None
            else detect_suspicious_results(query, primary_resp.results)
        )

        # Layer 2: Tavily exact fallback when L1 failed, empty, or suspicious
        if suspicious_reason is not None:
            warnings.append(f"L1 triggered fallback ({suspicious_reason})")
            if self.tavily.is_configured():
                try:
                    tavily_resp = await self.tavily.search(
                        query,
                        max_results=max_results,
                        depth=depth,
                        topic=topic,
                        time_range=time_range,
                    )
                    route.append(f"tavily(fallback:{suspicious_reason})")
                    if tavily_resp.results:
                        # Prefer Tavily results first when L1 looked suspicious
                        base_results = primary_resp.results if primary_resp else []
                        merged = _merge_results(tavily_resp.results, base_results, max_results)
                        return SearchResponse(
                            query=query,
                            results=merged,
                            answer=tavily_resp.answer or (primary_resp.answer if primary_resp else None),
                            route=route,
                            warnings=warnings,
                        )
                except ProviderError as exc:
                    warnings.append(f"Tavily fallback failed ({exc})")

            # Secondary free fallback to local SearXNG if not yet tried
            if not tried_searxng:
                try:
                    searx_resp = await self.searxng.search(
                        query, max_results=max_results, topic=topic, time_range=time_range
                    )
                    route.append("searxng(fallback)")
                    base_results = primary_resp.results if primary_resp else []
                    merged = _merge_results(searx_resp.results, base_results, max_results)
                    return SearchResponse(
                        query=query,
                        results=merged,
                        answer=primary_resp.answer if primary_resp else None,
                        route=route,
                        warnings=warnings,
                    )
                except ProviderError as exc:
                    warnings.append(f"SearXNG fallback failed ({exc})")

        if primary_resp is not None:
            primary_resp.route = route
            primary_resp.warnings.extend(warnings)
            return primary_resp

        return SearchResponse(query=query, results=[], route=route or ["none"], warnings=warnings)

    async def fetch(
        self,
        urls: list[str],
        *,
        engine: str = "auto",
    ) -> list[FetchResult]:
        cleaned_urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
        if not cleaned_urls:
            raise ValueError("At least one URL is required.")
        if len(cleaned_urls) > 5:
            cleaned_urls = cleaned_urls[:5]

        engine = (engine or "auto").strip().lower()
        if engine not in ("auto", "tinyfish", "exa", "direct"):
            raise ValueError("Unsupported fetch engine. Choose from: auto, tinyfish, exa, direct.")

        results_map: dict[str, FetchResult] = {}
        to_fetch: list[str] = []

        for u in cleaned_urls:
            parsed = urlparse(u)
            if parsed.scheme not in ("http", "https"):
                results_map[u] = FetchResult(url=u, engine=engine, error=f"invalid URL scheme: {parsed.scheme}")
                continue
            # SSRF check on host before hitting any provider
            ssrf_err = validate_public_url(u)
            if ssrf_err and "DNS resolution failed" not in ssrf_err:
                results_map[u] = FetchResult(url=u, engine=engine, error=ssrf_err)
                continue

            ckey = self._cache_key("fetch", {"url": u, "engine": engine})
            cached = self.fetch_cache.get(ckey)
            if cached is not None:
                results_map[u] = cached
            else:
                to_fetch.append(u)

        if to_fetch:
            fetched = await self._fetch_uncached(to_fetch, engine=engine)
            for item in fetched:
                results_map[item.url] = item
                if item.content and not item.error:
                    ckey = self._cache_key("fetch", {"url": item.url, "engine": engine})
                    self.fetch_cache.set(ckey, item)

        return [
            results_map.get(u, FetchResult(url=u, engine=engine, error="fetch failed"))
            for u in cleaned_urls
        ]

    async def _fetch_uncached(self, urls: list[str], *, engine: str) -> list[FetchResult]:
        if engine == "tinyfish":
            return await self.tinyfish.fetch(urls)
        if engine == "exa":
            return await self.exa.fetch(urls)
        if engine == "direct":
            return await self.direct.fetch(urls)

        # engine == "auto": TinyFish -> Exa web_fetch_exa -> Direct Trafilatura
        resolved: dict[str, FetchResult] = {}
        pending = list(urls)

        if pending and self.tinyfish.is_configured():
            try:
                tf_items = await self.tinyfish.fetch(pending)
                next_pending: list[str] = []
                for item in tf_items:
                    if item.content and len(item.content.strip()) >= 80 and not item.error:
                        resolved[item.url] = item
                    else:
                        next_pending.append(item.url)
                        resolved[item.url] = item
                pending = next_pending
            except ProviderError:
                pass

        if pending:
            exa_items = await self.exa.fetch(pending)
            next_pending = []
            for item in exa_items:
                if item.content and len(item.content.strip()) >= 80 and not item.error:
                    resolved[item.url] = item
                else:
                    next_pending.append(item.url)
                    resolved.setdefault(item.url, item)
            pending = next_pending

        if pending:
            direct_items = await self.direct.fetch(pending)
            for item in direct_items:
                if item.content and not item.error:
                    resolved[item.url] = item
                else:
                    resolved.setdefault(item.url, item)

        return [resolved.get(u, FetchResult(url=u, engine="auto", error="all fetch engines failed")) for u in urls]
