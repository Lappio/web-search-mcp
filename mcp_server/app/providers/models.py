"""Normalized data models for search results and fetched pages."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str = ""
    published_date: str | None = None
    engine: str = ""
    score: float | None = None


@dataclass
class SearchResponse:
    query: str
    results: list[SearchResult] = field(default_factory=list)
    answer: str | None = None
    route: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_text: str | None = None


@dataclass
class FetchResult:
    url: str
    title: str = ""
    content: str = ""
    engine: str = ""
    error: str | None = None
    truncated: bool = False
