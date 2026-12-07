"""Unified CSV usage logger compatible with the original websearch-usage format."""

from __future__ import annotations

import os
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path


class UsageLogger:
    """Thread-safe CSV usage logger: YYYY-MM-DD HH:MM:SS,<engine>,<action>."""

    def __init__(self, log_path: str) -> None:
        self.path = Path(log_path)
        self._lock = threading.Lock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def log(self, engine: str, action: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts},{engine},{action}\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                pass

    def summary(self) -> dict:
        today_prefix = datetime.now().strftime("%Y-%m-%d")
        month_prefix = datetime.now().strftime("%Y-%m")
        today_counts: Counter[str] = Counter()
        month_counts: Counter[str] = Counter()

        with self._lock:
            if not self.path.exists():
                return {"log_path": str(self.path), "today": {}, "this_month": {}}
            try:
                with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line:
                            continue
                        parts = line.split(",")
                        if len(parts) < 3:
                            continue
                        ts, engine, action = parts[0], parts[1], parts[2]
                        key = f"{engine}:{action.split(':')[0]}"
                        if ts.startswith(month_prefix):
                            month_counts[key] += 1
                        if ts.startswith(today_prefix):
                            today_counts[key] += 1
            except OSError:
                pass

        return {
            "log_path": str(self.path),
            "today": dict(sorted(today_counts.items())),
            "this_month": dict(sorted(month_counts.items())),
        }
