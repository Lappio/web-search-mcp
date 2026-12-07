"""Multi-key rotation pool with failure cooldown and sliding-window rate limiting."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


class KeyPoolExhaustedError(RuntimeError):
    """Raised when no usable key is currently available in the pool."""


def mask_key(key: str) -> str:
    if len(key) <= 10:
        return "***"
    return f"{key[:8]}...{key[-4:]}"


class SlidingWindowLimiter:
    """Thread-safe per-minute sliding window limiter."""

    def __init__(self, max_events: int, window_seconds: float = 60.0) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def count(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        self._prune(now)
        return len(self._timestamps)

    def can_consume(self, cost: int = 1, now: float | None = None) -> bool:
        if self.max_events <= 0:
            return True
        now = time.monotonic() if now is None else now
        self._prune(now)
        return len(self._timestamps) + cost <= self.max_events

    def consume(self, cost: int = 1, now: float | None = None) -> None:
        if self.max_events <= 0:
            return
        now = time.monotonic() if now is None else now
        self._prune(now)
        for _ in range(max(1, cost)):
            self._timestamps.append(now)


@dataclass
class KeyEntry:
    index: int
    raw_key: str
    label: str
    cooldown_until: float = 0.0
    last_error: str = ""
    success_count: int = 0
    error_count: int = 0
    limiters: dict[str, SlidingWindowLimiter] = field(default_factory=dict)

    def is_in_cooldown(self, now: float) -> bool:
        return self.cooldown_until > now

    def cooldown_remaining(self, now: float) -> int:
        return max(0, int(self.cooldown_until - now))


class KeyPool:
    """Round-robin API key pool with automatic cooldown and soft RPM limits."""

    def __init__(
        self,
        name: str,
        keys: list[str],
        bucket_rpm_limits: dict[str, int] | None = None,
    ) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._cursor = 0
        self._bucket_rpm_limits = bucket_rpm_limits or {}
        self._entries: list[KeyEntry] = []
        for idx, raw in enumerate(keys, start=1):
            cleaned = raw.strip()
            if not cleaned:
                continue
            limiters = {
                bucket: SlidingWindowLimiter(rpm, window_seconds=60.0)
                for bucket, rpm in self._bucket_rpm_limits.items()
            }
            self._entries.append(
                KeyEntry(
                    index=idx,
                    raw_key=cleaned,
                    label=f"k{idx}:{mask_key(cleaned)}",
                    limiters=limiters,
                )
            )

    @property
    def total_keys(self) -> int:
        return len(self._entries)

    def has_keys(self) -> bool:
        return len(self._entries) > 0

    def acquire(
        self,
        *,
        exclude: set[str] | None = None,
        bucket: str | None = None,
        cost: int = 1,
    ) -> KeyEntry:
        exclude = exclude or set()
        now = time.monotonic()
        with self._lock:
            n = len(self._entries)
            if n == 0:
                raise KeyPoolExhaustedError(f"{self.name}: no API keys configured")

            for offset in range(n):
                idx = (self._cursor + offset) % n
                entry = self._entries[idx]
                if entry.raw_key in exclude:
                    continue
                if entry.is_in_cooldown(now):
                    continue
                if bucket and bucket in entry.limiters:
                    if not entry.limiters[bucket].can_consume(cost=cost, now=now):
                        continue
                    entry.limiters[bucket].consume(cost=cost, now=now)
                self._cursor = (idx + 1) % n
                return entry

        raise KeyPoolExhaustedError(
            f"{self.name}: all {n} key(s) are in cooldown, rate-limited, or already tried"
        )

    def mark_success(self, raw_key: str) -> None:
        with self._lock:
            for entry in self._entries:
                if entry.raw_key == raw_key:
                    entry.success_count += 1
                    entry.last_error = ""
                    break

    def mark_cooldown(self, raw_key: str, *, seconds: float, reason: str) -> None:
        now = time.monotonic()
        with self._lock:
            for entry in self._entries:
                if entry.raw_key == raw_key:
                    entry.error_count += 1
                    entry.cooldown_until = max(entry.cooldown_until, now + seconds)
                    entry.last_error = reason[:200]
                    break

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            items = []
            available = 0
            for entry in self._entries:
                in_cd = entry.is_in_cooldown(now)
                if not in_cd:
                    available += 1
                rpm_usage = {
                    b: f"{lim.count(now)}/{lim.max_events}"
                    for b, lim in entry.limiters.items()
                }
                items.append(
                    {
                        "key": entry.label,
                        "status": "cooldown" if in_cd else "ready",
                        "cooldown_remaining_sec": entry.cooldown_remaining(now),
                        "success": entry.success_count,
                        "errors": entry.error_count,
                        "last_error": entry.last_error or None,
                        "rpm_usage": rpm_usage or None,
                    }
                )
            return {
                "configured": len(self._entries),
                "available": available,
                "keys": items,
            }
