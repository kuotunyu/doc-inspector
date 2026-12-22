from __future__ import annotations

import pytest

from doc_inspector.errors import RequestLimitError
from doc_inspector.rate_limit import HourlyRequestLimiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_zero_limit_disables_request_guard() -> None:
    limiter = HourlyRequestLimiter(0)

    for _ in range(100):
        limiter.check_and_record()


def test_limiter_reports_retry_and_resets_after_window() -> None:
    clock = FakeClock()
    limiter = HourlyRequestLimiter(2, window_seconds=120, clock=clock)

    limiter.check_and_record()
    clock.now = 30
    limiter.check_and_record()

    with pytest.raises(RequestLimitError, match="每小時 2 次.*約 2 分鐘"):
        limiter.check_and_record()

    clock.now = 121
    limiter.check_and_record()


def test_daily_cap_applies_after_the_hourly_window_has_reset() -> None:
    clock = FakeClock()
    limiter = HourlyRequestLimiter(2, max_requests_per_day=3, clock=clock)

    limiter.check_and_record()
    limiter.check_and_record()
    clock.now = 2 * 3600
    limiter.check_and_record()

    with pytest.raises(RequestLimitError, match="每 24 小時 3 次.*約 22 小時後"):
        limiter.check_and_record()

    clock.now = 86400 - 600
    with pytest.raises(RequestLimitError, match="每 24 小時 3 次.*約 10 分鐘後"):
        limiter.check_and_record()

    clock.now = 86400
    limiter.check_and_record()


def test_refused_requests_do_not_use_up_either_window() -> None:
    clock = FakeClock()
    limiter = HourlyRequestLimiter(1, max_requests_per_day=2, clock=clock)

    limiter.check_and_record()
    for _ in range(5):
        with pytest.raises(RequestLimitError, match="每小時 1 次.*約 60 分鐘後"):
            limiter.check_and_record()

    clock.now = 3600
    limiter.check_and_record()

    # Both windows are full here; the message names the one with the longer wait.
    with pytest.raises(RequestLimitError, match="每 24 小時 2 次.*約 23 小時後"):
        limiter.check_and_record()


def test_daily_cap_works_without_an_hourly_limit() -> None:
    limiter = HourlyRequestLimiter(0, max_requests_per_day=1, clock=FakeClock())

    limiter.check_and_record()
    with pytest.raises(RequestLimitError, match="每 24 小時 1 次.*約 24 小時後"):
        limiter.check_and_record()


def test_invalid_limiter_configuration_is_rejected() -> None:
    with pytest.raises(ValueError, match="不可小於"):
        HourlyRequestLimiter(-1)
    with pytest.raises(ValueError, match="max_requests_per_day 不可小於"):
        HourlyRequestLimiter(1, max_requests_per_day=-1)
    with pytest.raises(ValueError, match="必須大於"):
        HourlyRequestLimiter(1, window_seconds=0)
