"""Small in-process request budget for public demo deployments."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from math import ceil
from threading import Lock
from time import monotonic

from doc_inspector.errors import RequestLimitError

_DAY_SECONDS = 86400


class HourlyRequestLimiter:
    """Limit expensive requests in one app process over rolling windows.

    The hourly window can be paired with a 24-hour one. A limit of zero disables
    that window. A refused request uses up neither window. This is intentionally
    a deployment safety net, not a per-user identity system or a substitute for
    provider billing limits.
    """

    def __init__(
        self,
        max_requests: int,
        *,
        max_requests_per_day: int = 0,
        window_seconds: float = 3600,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_requests < 0:
            raise ValueError("max_requests 不可小於 0。")
        if max_requests_per_day < 0:
            raise ValueError("max_requests_per_day 不可小於 0。")
        if window_seconds <= 0:
            raise ValueError("window_seconds 必須大於 0。")
        self.max_requests = max_requests
        self.max_requests_per_day = max_requests_per_day
        self.window_seconds = window_seconds
        self._clock = clock
        self._windows: tuple[tuple[str, int, float, deque[float]], ...] = (
            ("每小時", max_requests, window_seconds, deque()),
            ("每 24 小時", max_requests_per_day, _DAY_SECONDS, deque()),
        )
        self._lock = Lock()

    def check_and_record(self) -> None:
        """Record one request or raise a user-facing limit error."""

        now = self._clock()
        with self._lock:
            exhausted: list[tuple[float, str, int]] = []
            for label, limit, window_seconds, timestamps in self._windows:
                while timestamps and timestamps[0] <= now - window_seconds:
                    timestamps.popleft()
                if limit and len(timestamps) >= limit:
                    retry_seconds = timestamps[0] + window_seconds - now
                    exhausted.append((retry_seconds, label, limit))
            if exhausted:
                retry_seconds, label, limit = max(exhausted)
                retry_minutes = max(1, ceil(retry_seconds / 60))
                wait = (
                    f"{retry_minutes} 分鐘"
                    if retry_minutes <= 60
                    else f"{ceil(retry_seconds / 3600)} 小時"
                )
                raise RequestLimitError(
                    "公開測試版目前已達"
                    f"{label} {limit} 次的共用上限；"
                    f"請約 {wait}後再試。"
                )
            for _, limit, _, timestamps in self._windows:
                if limit:
                    timestamps.append(now)
