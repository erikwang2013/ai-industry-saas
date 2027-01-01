# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Inbound per-IP rate limiting and outbound platform token bucket.

Inbound limiter uses a fixed window keyed by bucket + client IP with an
optional Redis backend (falls back to in-process memory). Outbound limiter
paces platform HTTP calls (``platform_rate_limit_rps`` / burst).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any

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


class _SyncTokenBucket:
    """Thread-safe token bucket that denies instead of sleeping."""

    def __init__(self, rate: float, burst: int, clock) -> None:
        self.rate = max(0.0, float(rate))
        self.capacity = max(1, int(burst))
        self._tokens = float(self.capacity)
        self._updated = float(clock())
        self._clock = clock
        self._lock = threading.Lock()

    def try_acquire(self) -> tuple[bool, int]:
        if self.rate <= 0:
            return True, 0
        with self._lock:
            now = float(self._clock())
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True, 0
            wait = math.ceil((1.0 - self._tokens) / self.rate)
            return False, max(1, int(wait))

    def refund(self) -> None:
        with self._lock:
            self._tokens = min(self.capacity, self._tokens + 1.0)


def parse_quota_overrides(raw: Any) -> dict[str, dict[str, Any]]:
    """Parse the optional JSON quota override map; invalid input is ignored."""
    if isinstance(raw, dict):
        data: Any = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("invalid platform quota overrides JSON; ignoring")
            return {}
    else:
        return {}
    if not isinstance(data, dict):
        logger.warning("platform quota overrides must be a JSON object; ignoring")
        return {}
    return {str(key): dict(value) for key, value in data.items() if isinstance(value, dict)}


def _override_number(layer: dict[str, Any], names: tuple[str, ...],
                     default: float) -> float:
    for name in names:
        if name in layer:
            try:
                return float(layer[name])
            except (TypeError, ValueError):
                logger.warning("invalid platform quota override %s=%r; using default",
                               name, layer[name])
                return default
    return default


@dataclass
class _QuotaConfig:
    tenant_rps: float
    tenant_burst: int
    global_limit: int
    window_seconds: int


class _RedisTokenBucket:
    """Token bucket stored in Redis so every worker shares the same tenant quota."""

    CONSUME_SCRIPT = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
if now < ts then ts = now end
local elapsed = now - ts
if elapsed > 0 then
  tokens = math.min(capacity, tokens + elapsed * rate)
end
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = math.ceil((1 - tokens) / rate)
end
redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', key, ttl)
return {allowed, retry}
"""

    REFUND_SCRIPT = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local tokens = tonumber(redis.call('HGET', key, 'tokens'))
if tokens ~= nil then
  tokens = math.min(capacity, tokens + 1)
  redis.call('HSET', key, 'tokens', tostring(tokens))
end
return 1
"""

    def __init__(self, client: Any, key: str, rate: float, capacity: int, clock) -> None:
        self._client = client
        self.key = key
        self.rate = rate
        self.capacity = capacity
        self._clock = clock

    def try_acquire(self) -> tuple[bool, int]:
        now = float(self._clock())
        ttl = max(60, int(math.ceil(self.capacity / max(self.rate, 1e-9))) * 2)
        result = self._client.eval(
            self.CONSUME_SCRIPT, 1, self.key,
            float(self.rate), int(self.capacity), now, ttl,
        )
        allowed = int(result[0]) == 1
        retry = 0 if allowed else max(1, int(result[1] or 0))
        return allowed, retry

    def refund(self) -> None:
        try:
            self._client.eval(self.REFUND_SCRIPT, 1, self.key, float(self.capacity))
        except Exception:  # noqa: BLE001 - refund is best effort
            logger.warning("redis token bucket refund failed", exc_info=True)


class PlatformQuotaLimiter:
    """Per-tenant/platform token bucket plus per-platform global fixed-window quota.

    Settings provide defaults; ``platform_quota_overrides`` JSON can override
    ``tenant_rps``/``tenant_burst`` per ``"{platform}:{tenant}"`` or platform,
    and ``global_quota_per_minute``/``window_seconds`` per platform or ``"*"``.
    When Redis is configured, tenant buckets live in Redis (shared across workers);
    on Redis errors the limiter falls back to in-process buckets.
    """

    def __init__(self, settings: Any = None, *, redis_url: str | None = None,
                 global_limiter: RateLimiter | None = None, clock=None,
                 redis_client: Any = None) -> None:
        if settings is None:
            from app.config import get_settings
            settings = get_settings()
        self._settings = settings
        self._clock = clock
        self._memory_clock = clock or time.monotonic
        self._redis_clock = clock or time.time
        self._default_rps = self._num(getattr(settings, "platform_tenant_rate_limit_rps", 0.0), 0.0)
        self._default_burst = max(1, int(self._num(getattr(settings, "platform_tenant_rate_limit_burst", 10), 10)))
        self._default_global = max(0, int(self._num(
            getattr(settings, "platform_global_quota_per_minute", 0), 0)))
        self._default_window = max(1, int(self._num(
            getattr(settings, "platform_quota_window_seconds", 60), 60)))
        self._overrides = parse_quota_overrides(getattr(settings, "platform_quota_overrides", ""))
        self.redis_url = redis_url if redis_url is not None else str(getattr(settings, "redis_url", "") or "")
        self._global = global_limiter if global_limiter is not None else RateLimiter(self.redis_url)
        self._redis = redis_client
        if self._redis is None and self.redis_url:
            try:
                import redis  # type: ignore[import-not-found]
                self._redis = redis.Redis.from_url(
                    self.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
                )
            except Exception:  # noqa: BLE001 - optional dependency / bad URL
                logger.warning("redis unavailable for platform quota limiter; using memory", exc_info=True)
                self._redis = None
        self._buckets: dict[tuple[str, str], _SyncTokenBucket] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _num(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _resolve(self, platform: str, tenant_id: Any) -> _QuotaConfig:
        tenant_key = f"{platform}:{tenant_id}" if tenant_id is not None else None
        # Apply generic layers first so more specific overrides win.
        tenant_layers = [self._overrides[k] for k in ("*", platform, tenant_key)
                         if k is not None and k in self._overrides]
        global_layers = [self._overrides[k] for k in ("*", platform)
                         if k in self._overrides]
        rps, burst = self._default_rps, self._default_burst
        for layer in tenant_layers:
            rps = max(0.0, _override_number(layer, ("tenant_rps", "rps"), rps))
            burst = max(1, int(_override_number(layer, ("tenant_burst", "burst"), burst)))
        glimit, window = self._default_global, self._default_window
        for layer in global_layers:
            glimit = max(0, int(_override_number(
                layer, ("global_quota_per_minute", "global_quota", "global_limit"), glimit)))
            window = max(1, int(_override_number(layer, ("window_seconds",), window)))
        return _QuotaConfig(rps, burst, glimit, window)

    def _bucket(self, platform: str, tenant_id: Any, cfg: _QuotaConfig) -> _SyncTokenBucket:
        tenant_key = f"{tenant_id}" if tenant_id is not None else "anonymous"
        key = (platform, tenant_key)
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None or bucket.rate != cfg.tenant_rps or bucket.capacity != cfg.tenant_burst:
                bucket = _SyncTokenBucket(cfg.tenant_rps, cfg.tenant_burst, self._memory_clock)
                self._buckets[key] = bucket
                if len(self._buckets) > 4096:
                    # Evict older buckets instead of wiping every tenant's bucket state.
                    for stale_key in list(self._buckets)[:1024]:
                        if stale_key != key:
                            self._buckets.pop(stale_key, None)
            return bucket

    def _redis_bucket(self, platform: str, tenant_id: Any,
                      cfg: _QuotaConfig) -> _RedisTokenBucket:
        tenant_key = f"{tenant_id}" if tenant_id is not None else "anonymous"
        return _RedisTokenBucket(
            self._redis, f"aiis:platform_quota:{platform}:{tenant_key}",
            cfg.tenant_rps, cfg.tenant_burst, self._redis_clock,
        )

    def check(self, platform: str, tenant_id: Any = None) -> RateLimitResult:
        platform_key = str(platform or "unknown")
        cfg = self._resolve(platform_key, tenant_id)
        bucket: Any = None
        if cfg.tenant_rps > 0:
            if self._redis is not None:
                bucket = self._redis_bucket(platform_key, tenant_id, cfg)
                try:
                    allowed, retry_after = bucket.try_acquire()
                except Exception as exc:  # noqa: BLE001 - fallback to memory on outage
                    logger.warning("redis token bucket error; fallback to memory: %s", exc)
                    self._redis = None
                    bucket = self._bucket(platform_key, tenant_id, cfg)
                    allowed, retry_after = bucket.try_acquire()
            else:
                bucket = self._bucket(platform_key, tenant_id, cfg)
                allowed, retry_after = bucket.try_acquire()
            if not allowed:
                return RateLimitResult(False, retry_after, 0)
        if cfg.global_limit > 0:
            global_result = self._global.check(
                f"platform:{platform_key}", cfg.global_limit, cfg.window_seconds)
            if not global_result.allowed:
                if bucket is not None:
                    bucket.refund()
                return RateLimitResult(False, max(1, int(global_result.retry_after)), 0)
            return RateLimitResult(True, 0, global_result.remaining)
        return RateLimitResult(True, 0, 0)


def get_platform_quota_limiter(settings: Any = None, *,
                               redis_url: str | None = None) -> PlatformQuotaLimiter:
    """Return the quota limiter cached on a Settings instance (shared by gateways)."""
    if settings is None:
        from app.config import get_settings
        settings = get_settings()
    cached = getattr(settings, "_platform_quota_limiter", None)
    if isinstance(cached, PlatformQuotaLimiter) and (
            redis_url is None or cached.redis_url == redis_url):
        return cached
    limiter = PlatformQuotaLimiter(settings, redis_url=redis_url)
    try:
        setattr(settings, "_platform_quota_limiter", limiter)
    except Exception:  # noqa: BLE001 - settings may be immutable in callers/tests
        pass
    return limiter


class MemoryCircuitBreakerStore:
    """In-process shared circuit breaker state store (for tests/multi-gateway)."""

    def __init__(self) -> None:
        self._states: dict[str, tuple[dict[str, Any], float | None]] = {}
        self._lock = threading.Lock()

    async def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._states.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at is not None and time.time() >= expires_at:
                self._states.pop(key, None)
                return None
            return dict(value)

    async def set(self, key: str, value: dict[str, Any], ttl: float | None = None) -> None:
        expires_at = time.time() + float(ttl) if ttl else None
        with self._lock:
            self._states[key] = (dict(value), expires_at)

    async def delete(self, key: str) -> None:
        with self._lock:
            self._states.pop(key, None)


class RedisCircuitBreakerStore:
    """Shared circuit breaker state in Redis (get/set JSON with TTL)."""

    def __init__(self, redis_url: str = "", *, client: Any = None,
                 prefix: str = "aiis:circuit") -> None:
        self._prefix = prefix
        self._redis = client
        if self._redis is None and redis_url:
            try:
                import redis  # type: ignore[import-not-found]
                self._redis = redis.Redis.from_url(
                    redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
                )
            except Exception:  # noqa: BLE001 - optional dependency
                logger.warning("redis unavailable for circuit breaker; using memory", exc_info=True)
                self._redis = None

    @property
    def available(self) -> bool:
        return self._redis is not None

    def _key(self, key: str) -> str:
        return f"{self._prefix}:{key}"

    async def get(self, key: str) -> dict[str, Any] | None:
        if self._redis is None:
            raise RuntimeError("redis circuit breaker store unavailable")
        raw = self._redis.get(self._key(key))
        if inspect.isawaitable(raw):
            raw = await raw
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def set(self, key: str, value: dict[str, Any], ttl: float | None = None) -> None:
        if self._redis is None:
            raise RuntimeError("redis circuit breaker store unavailable")
        payload = json.dumps(value, separators=(",", ":"), default=str)
        if ttl:
            result = self._redis.setex(self._key(key), max(1, int(math.ceil(float(ttl)))), payload)
        else:
            result = self._redis.set(self._key(key), payload)
        if inspect.isawaitable(result):
            await result


class AsyncCircuitBreaker:
    """Async circuit breaker for outbound platform calls.

    After ``failure_threshold`` retryable failures the breaker opens for
    ``recovery_seconds``; one half-open probe is then allowed through.
    When ``store`` is provided (e.g. Redis-backed), state is loaded/saved per
    key so multiple gateway instances share failures, open state and recovery;
    store errors gracefully fall back to in-process state.
    """

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0,
                 *, clock=None, store: Any = None, key: str = "default",
                 store_ttl: float | None = None) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_seconds = max(0.0, float(recovery_seconds))
        self._clock = clock
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._lock = asyncio.Lock()
        self._store = store
        self._store_key = str(key)
        self._store_ttl = float(store_ttl) if store_ttl is not None else max(60.0, self.recovery_seconds * 2.0)
        self._store_enabled = store is not None
        self._wall_clock = store is not None and clock is None

    def _now(self) -> float:
        if self._clock is not None:
            return float(self._clock())
        return time.time() if self._wall_clock else time.monotonic()

    @property
    def state(self) -> str:
        return self._state

    async def _load_shared(self) -> None:
        if not self._store_enabled or self._store is None:
            return
        try:
            data = self._store.get(self._store_key)
            if inspect.isawaitable(data):
                data = await data
        except Exception as exc:  # noqa: BLE001 - fallback to memory
            logger.warning("circuit breaker store read failed; falling back to memory: %s", exc)
            self._store_enabled = False
            return
        if not isinstance(data, dict) or data.get("state") not in ("closed", "open", "half_open"):
            return
        self._state = str(data["state"])
        try:
            self._failures = int(data.get("failures", 0) or 0)
        except (TypeError, ValueError):
            self._failures = 0
        try:
            self._opened_at = float(data.get("opened_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            self._opened_at = 0.0
        self._probe_in_flight = bool(data.get("probe_in_flight", False))

    async def _save_shared(self) -> None:
        if not self._store_enabled or self._store is None:
            return
        payload = {
            "state": self._state, "failures": self._failures,
            "opened_at": self._opened_at, "probe_in_flight": self._probe_in_flight,
            "updated_at": self._now(),
        }
        try:
            try:
                result = self._store.set(self._store_key, payload, self._store_ttl)
            except TypeError:
                result = self._store.set(self._store_key, payload)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - fallback to memory
            logger.warning("circuit breaker store write failed; falling back to memory: %s", exc)
            self._store_enabled = False

    async def allow(self) -> bool:
        async with self._lock:
            await self._load_shared()
            now = self._now()
            if self._state == "open":
                if now - self._opened_at >= self.recovery_seconds:
                    self._state = "half_open"
                    self._probe_in_flight = True
                    await self._save_shared()
                    return True
                return False
            if self._state == "half_open":
                if self._probe_in_flight:
                    return False
                self._probe_in_flight = True
                await self._save_shared()
                return True
            return True

    async def record_success(self) -> None:
        async with self._lock:
            await self._load_shared()
            self._state = "closed"
            self._failures = 0
            self._opened_at = 0.0
            self._probe_in_flight = False
            await self._save_shared()

    async def record_failure(self) -> None:
        async with self._lock:
            await self._load_shared()
            if self._state == "half_open":
                self._state = "open"
                self._opened_at = self._now()
                self._probe_in_flight = False
                await self._save_shared()
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._state = "open"
                self._opened_at = self._now()
                self._failures = 0
            await self._save_shared()


def build_platform_circuit_breaker(settings: Any, platform: str, *,
                                   scope: str = "", store: Any = None,
                                   redis_client: Any = None, clock=None) -> AsyncCircuitBreaker:
    """Build a platform breaker; share state when Redis or an explicit store is available."""
    threshold = getattr(settings, "platform_circuit_breaker_threshold", 5)
    recovery = getattr(settings, "platform_circuit_breaker_recovery_seconds", 30.0)
    threshold = 5 if threshold is None else threshold
    recovery = 30.0 if recovery is None else recovery
    if store is None and redis_client is not None:
        store = RedisCircuitBreakerStore("", client=redis_client)
    if store is None:
        redis_url = str(getattr(settings, "redis_url", "") or "")
        if redis_url:
            redis_store = RedisCircuitBreakerStore(redis_url)
            store = redis_store if redis_store.available else None
    key = f"platform:{platform}" + (f":{scope}" if scope else "")
    return AsyncCircuitBreaker(threshold, recovery, clock=clock, store=store, key=key)

_erik_seal = "JgoVHBcMAg0RRU0GTEVXVVdTRQAXDA5FSEUNEREVFl9KSgAXDA5LHRwf"
