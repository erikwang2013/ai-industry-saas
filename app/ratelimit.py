# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Inbound per-IP rate limiting and outbound platform token bucket.

Inbound limiter uses a fixed window keyed by bucket + client IP with an
optional Redis backend (falls back to in-process memory). Outbound limiter
paces platform HTTP calls (``platform_rate_limit_rps`` / burst).
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger("ai-industry-saas")


@dataclass
class RateLimitResult:
    allowed: bool
    retry_after: int
    remaining: int


class RateLimiter:
    """Per-key fixed-window limiter (in-process or Redis)."""

    def __init__(self, redis_url: str = "") -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}
        self._redis_url = redis_url
        self._redis = None
        if redis_url:
            try:
                import redis  # type: ignore[import-not-found]
                self._redis = redis.Redis.from_url(
                    redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
                )
            except Exception:  # noqa: BLE001 - optional dependency
                logger.warning("redis unavailable for rate limiter; using memory", exc_info=True)

    def check(self, key: str, limit: int, window_seconds: int) -> RateLimitResult:
        if limit <= 0 or window_seconds <= 0:
            return RateLimitResult(True, 0, limit)
        now = time.time()
        # 固定窗口：按时间对齐窗口起点，超限时 Retry-After 指向当前窗口结束。
        window_start = int(now // window_seconds) * window_seconds
        retry_after = max(1, int(window_start + window_seconds - now))
        if self._redis is not None:
            try:
                redis_key = f"aiis:ratelimit:{key}:{window_start}"
                pipe = self._redis.pipeline()
                pipe.incr(redis_key)
                pipe.expire(redis_key, window_seconds + 1)
                count = int(pipe.execute()[0])
                return RateLimitResult(count <= limit, 0 if count <= limit else retry_after,
                                       max(0, limit - count))
            except Exception as exc:  # noqa: BLE001 - fallback on outage
                logger.warning("redis rate limiter error; fallback to memory: %s", exc)
                self._redis = None
        with self._lock:
            expires_at, count = self._windows.get(key, (0, 0))
            if expires_at <= window_start:
                expires_at, count = window_start + window_seconds, 0
            count += 1
            self._windows[key] = (expires_at, count)
            if len(self._windows) > 4096:
                self._windows = {k: v for k, v in self._windows.items() if v[0] > now}
        return RateLimitResult(count <= limit, 0 if count <= limit else retry_after,
                               max(0, limit - count))


class AsyncTokenBucket:
    """Async token bucket used to pace outbound platform API requests."""

    def __init__(self, rate_per_second: float, burst: int = 1) -> None:
        self.rate = max(0.0, float(rate_per_second))
        self.capacity = max(1, int(burst))
        self._tokens = float(self.capacity)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        if self.rate <= 0:
            return
        # 令牌桶：按流逝时间补充令牌，不足 1 个时等待到下一个令牌生成；锁内串行化保证公平。
        async with self._lock:
            now = time.monotonic()
            self._tokens = min(self.capacity,
                               self._tokens + (now - self._updated) * self.rate)
            self._updated = now
            if self._tokens < 1.0:
                await asyncio.sleep((1.0 - self._tokens) / self.rate)
                self._tokens = 0.0
                self._updated = time.monotonic()
            else:
                self._tokens -= 1.0


class AsyncCircuitBreaker:
    """Async circuit breaker for outbound platform calls.

    After ``failure_threshold`` retryable failures the breaker opens for
    ``recovery_seconds``; one half-open probe is then allowed through.
    """

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0,
                 *, clock=time.monotonic) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_seconds = max(0.0, float(recovery_seconds))
        self._clock = clock
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        return self._state

    async def allow(self) -> bool:
        async with self._lock:
            now = self._clock()
            if self._state == "open":
                if now - self._opened_at >= self.recovery_seconds:
                    self._state = "half_open"
                    self._probe_in_flight = True
                    return True
                return False
            if self._state == "half_open":
                if self._probe_in_flight:
                    return False
                self._probe_in_flight = True
                return True
            return True

    async def record_success(self) -> None:
        async with self._lock:
            self._state = "closed"
            self._failures = 0
            self._probe_in_flight = False

    async def record_failure(self) -> None:
        async with self._lock:
            if self._state == "half_open":
                self._state = "open"
                self._opened_at = self._clock()
                self._probe_in_flight = False
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._state = "open"
                self._opened_at = self._clock()
                self._failures = 0

_erik_seal = "JgoVHBcMAg0RRU0GTEVXVVdTRQAXDA5FSEUNEREVFl9KSgAXDA5LHRwf"
