"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    mcp_auth_token: str = field(default_factory=lambda: os.getenv("MCP_AUTH_TOKEN", "").strip())
    mcp_host: str = field(default_factory=lambda: os.getenv("MCP_HOST", "0.0.0.0").strip())
    mcp_port: int = field(default_factory=lambda: int(os.getenv("MCP_PORT", "8765")))
    mcp_allowed_hosts: list[str] = field(
        default_factory=lambda: _split_csv(
            os.getenv("MCP_ALLOWED_HOSTS", "127.0.0.1,localhost")
        )
    )

    tinyfish_api_keys: list[str] = field(
        default_factory=lambda: _split_csv(os.getenv("TINYFISH_API_KEYS", ""))
    )
    tavily_api_keys: list[str] = field(
        default_factory=lambda: _split_csv(os.getenv("TAVILY_API_KEYS", ""))
    )

    searxng_base_url: str = field(
        default_factory=lambda: os.getenv("SEARXNG_BASE_URL", "http://searxng:8080").rstrip("/")
    )
    exa_mcp_url: str = field(
        default_factory=lambda: os.getenv("EXA_MCP_URL", "https://mcp.exa.ai/mcp").strip()
    )
    exa_api_key: str = field(default_factory=lambda: os.getenv("EXA_API_KEY", "").strip())

    parallel_mcp_url: str = field(
        default_factory=lambda: os.getenv("PARALLEL_MCP_URL", "https://search.parallel.ai/mcp").strip()
    )
    parallel_api_key: str = field(default_factory=lambda: os.getenv("PARALLEL_API_KEY", "").strip())

    usage_log_path: str = field(default_factory=lambda: os.getenv("USAGE_LOG_PATH", "/data/usage.log"))
    search_cache_ttl: int = field(default_factory=lambda: int(os.getenv("SEARCH_CACHE_TTL_SECONDS", "600")))
    fetch_cache_ttl: int = field(default_factory=lambda: int(os.getenv("FETCH_CACHE_TTL_SECONDS", "1800")))

    tinyfish_search_rpm: int = field(default_factory=lambda: int(os.getenv("TINYFISH_SEARCH_RPM_LIMIT", "28")))
    tinyfish_fetch_rpm: int = field(default_factory=lambda: int(os.getenv("TINYFISH_FETCH_RPM_LIMIT", "140")))


def load_settings() -> Settings:
    return Settings()
