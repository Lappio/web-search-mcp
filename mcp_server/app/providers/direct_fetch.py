"""Direct HTTP + Trafilatura markdown extraction fallback with SSRF protection."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
from urllib.parse import urlparse

import httpx
import trafilatura

from app.providers.models import FetchResult
from app.usage_log import UsageLogger

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MAX_RESPONSE_BYTES = 3 * 1024 * 1024


def validate_public_url(url: str) -> str | None:
    """Return error reason if URL is unsafe/private, else None."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "invalid URL"

    if parsed.scheme not in ("http", "https"):
        return f"unsupported scheme: {parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "missing hostname"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return f"blocked private host: {host}"

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        return f"DNS resolution failed: {exc}"

    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return f"blocked non-public IP: {ip_str}"
    return None


def _strip_html_fallback(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript).*?</\1>", " ", raw_html, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_markdown(raw_html: str, url: str) -> tuple[str, str]:
    title = ""
    title_match = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.I | re.S)
    if title_match:
        title = html.unescape(re.sub(r"\s+", " ", title_match.group(1))).strip()

    extracted = trafilatura.extract(
        raw_html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_formatting=True,
    )
    if extracted and extracted.strip():
        return title, extracted.strip()
    return title, _strip_html_fallback(raw_html)


class DirectFetchProvider:
    def __init__(self, usage_log: UsageLogger, client: httpx.AsyncClient) -> None:
        self.usage_log = usage_log
        self.client = client

    async def fetch_one(self, url: str) -> FetchResult:
        err = await asyncio.to_thread(validate_public_url, url)
        if err:
            return FetchResult(url=url, engine="direct", error=err)

        self.usage_log.log("direct", "fetch:1")
        try:
            async with self.client.stream(
                "GET",
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain,*/*"},
                follow_redirects=True,
                timeout=25.0,
            ) as resp:
                if resp.status_code >= 400:
                    return FetchResult(url=url, engine="direct", error=f"HTTP {resp.status_code}")

                final_err = await asyncio.to_thread(validate_public_url, str(resp.url))
                if final_err:
                    return FetchResult(url=url, engine="direct", error=f"redirect blocked: {final_err}")

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        chunks.append(chunk[: max(0, MAX_RESPONSE_BYTES - (total - len(chunk)))])
                        break
                    chunks.append(chunk)

                content_type = resp.headers.get("content-type", "").lower()
                raw_text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")

            if "text/plain" in content_type or "application/json" in content_type or "text/markdown" in content_type:
                return FetchResult(url=url, content=raw_text.strip(), engine="direct")

            title, markdown = await asyncio.to_thread(_extract_markdown, raw_text, url)
            return FetchResult(
                url=url,
                title=title,
                content=markdown,
                engine="direct",
                error=None if markdown else "empty extracted content",
            )
        except httpx.HTTPError as exc:
            return FetchResult(url=url, engine="direct", error=f"network error: {exc}")

    async def fetch(self, urls: list[str]) -> list[FetchResult]:
        return list(await asyncio.gather(*(self.fetch_one(u) for u in urls)))
