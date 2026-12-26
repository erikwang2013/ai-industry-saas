# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""JSON cache with cache-stampede protections and an optional Redis backend.

Protections:
- 击穿 (breakdown): per-key single-flight (local asyncio lock + Redis NX lock).
- 穿透 (penetration): optional negative caching for ``None``/missing results.
- 雪崩 (avalanche): randomized TTL jitter per entry.

When ``redis_url`` is empty or the redis package/server is unavailable, the
cache falls back to an in-process bounded store (process-local shortcut).
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import threading
import time
from collections import OrderedDict
from typing import Any

logger = logging.getLogger("ai-industry-saas")

_NEGATIVE = object()
_NEGATIVE_JSON = "\x00aiis:negative\x00"


def _redis_from_url(url: str):
    if not url:
        return None
    try:
        import redis  # type: ignore[import-not-found]
        return redis.Redis.from_url(
            url, socket_timeout=0.5, socket_connect_timeout=0.5, decode_responses=True,
        )
    except Exception:  # noqa: BLE001 - optional dependency / bad URL
        logger.warning("redis unavailable; using in-memory cache", exc_info=True)
        return None


class JsonCache:
    def __init__(self, namespace: str = "aiis:cache", *, max_entries: int = 1024,
                 redis_url: str = "", ttl_jitter: float = 0.2) -> None:
        self.namespace = namespace
        self.max_entries = max(1, int(max_entries))
        self.ttl_jitter = max(0.0, min(float(ttl_jitter), 0.9))
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self._counters = {"hits": 0, "misses": 0}
        self._redis = _redis_from_url(redis_url)
        self._redis_url = redis_url
        self._local_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- configuration ----------------------------------------------------
    def configure(self, *, redis_url: str | None = None, ttl_jitter: float | None = None,
                  max_entries: int | None = None) -> None:
        if ttl_jitter is not None:
            self.ttl_jitter = max(0.0, min(float(ttl_jitter), 0.9))
        if max_entries is not None:
            self.max_entries = max(1, int(max_entries))
        if redis_url is not None and redis_url != self._redis_url:
            self._redis_url = redis_url
            self._redis = _redis_from_url(redis_url)

    def set_max_entries(self, n: int) -> None:
        self.max_entries = max(1, int(n))

    # -- key helpers ------------------------------------------------------
    def _rkey(self, key: str) -> str:
        return f"{self.namespace}:{key}"

    def _jittered(self, ttl: float) -> float:
        # 雪崩防护：同一批写入的 key 过期时间在 ±jitter 区间随机化，避免同时失效回源。
        if ttl <= 0 or self.ttl_jitter <= 0:
            return ttl
        j = self.ttl_jitter
        return ttl * (1.0 - j + random.random() * 2.0 * j)

    def _redis_active(self) -> bool:
        return self._redis is not None

    def _redis_disable(self, exc: Exception | None = None) -> None:
        if self._redis is not None:
            logger.warning("redis cache error; falling back to memory: %s", exc)
        self._redis = None

    # -- memory backend ---------------------------------------------------
    def _mem_put(self, key: str, value: Any, ttl: float) -> None:
        now = time.monotonic()
        with self._lock:
            if key not in self._entries and len(self._entries) >= self.max_entries:
                stale = [k for k, (exp, _) in self._entries.items() if exp <= now]
                for k in stale:
                    self._entries.pop(k, None)
                while len(self._entries) >= self.max_entries:
                    self._entries.pop(next(iter(self._entries)), None)
            self._entries.pop(key, None)
            self._entries[key] = (now + ttl, value)

    def _mem_lookup(self, key: str) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                return False, None
            return True, value

    # -- redis backend ----------------------------------------------------
    def _redis_lookup(self, key: str) -> tuple[bool, Any]:
        try:
            raw = self._redis.get(self._rkey(key))
        except Exception as exc:  # noqa: BLE001 - fallback on outage
            self._redis_disable(exc)
            return False, None
        if raw is None:
            return False, None
        if raw == _NEGATIVE_JSON:
            return True, _NEGATIVE
        try:
            return True, json.loads(raw)
        except ValueError:
            return True, _NEGATIVE

    def _redis_put(self, key: str, value: Any, ttl: float) -> bool:
        if not self._redis_active() or ttl <= 0:
            return False
        payload = _NEGATIVE_JSON if value is _NEGATIVE else json.dumps(value, ensure_ascii=False)
        try:
            self._redis.setex(self._rkey(key), max(1, int(round(ttl))), payload)
            return True
        except Exception as exc:  # noqa: BLE001 - fallback on outage
            self._redis_disable(exc)
            return False

    # -- public sync API --------------------------------------------------
    def get(self, key: str) -> tuple[bool, Any]:
        if self._redis_active():
            found, value = self._redis_lookup(key)
            if self._redis_active():
                self._count(found)
                return found, (None if value is _NEGATIVE else copy.deepcopy(value))
        found, value = self._mem_lookup(key)
        self._count(found)
        if not found:
            return False, None
        return True, (None if value is _NEGATIVE else copy.deepcopy(value))

    def peek(self, key: str) -> tuple[bool, Any]:
        """Like :meth:`get` without touching hit/miss counters."""
        if self._redis_active():
            found, value = self._redis_lookup(key)
            if self._redis_active():
                return found, (None if value is _NEGATIVE else copy.deepcopy(value))
        found, value = self._mem_lookup(key)
        if not found:
            return False, None
        return True, (None if value is _NEGATIVE else copy.deepcopy(value))

    def _count(self, hit: bool) -> None:
        with self._lock:
            self._counters["hits" if hit else "misses"] += 1

    def set(self, key: str, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        # 写入时即时抖动，并深拷贝避免调用方后续修改污染缓存副本。
        ttl_eff = self._jittered(ttl)
        stored = _NEGATIVE if value is None else copy.deepcopy(value)
        if self._redis_active():
            if not self._redis_put(key, stored, ttl_eff):
                self._mem_put(key, stored, ttl_eff)
            else:
                # Mirror for local entry stats/fallback; reads use redis while active.
                self._mem_put(key, stored, ttl_eff)
            return
        self._mem_put(key, stored, ttl_eff)

    def delete_prefix(self, prefix: str = "") -> None:
        with self._lock:
            for key in [k for k in self._entries if k.startswith(prefix)]:
                self._entries.pop(key, None)
        if self._redis_active():
            try:
                pattern = self._rkey(prefix) + "*"
                for key in self._redis.scan_iter(match=pattern, count=200):
                    self._redis.delete(key)
            except Exception as exc:  # noqa: BLE001 - fallback on outage
                self._redis_disable(exc)

    def clear(self) -> None:
        self.delete_prefix("")

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._counters["hits"],
                "misses": self._counters["misses"],
                "entries": len(self._entries),
            }

    # -- async single-flight loader --------------------------------------
    def _local_lock(self, key: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        with self._locks_guard:
            if len(self._local_locks) > 2048:
                self._local_locks.clear()
            lock = self._local_locks.get((loop_id, key))
            if lock is None:
                lock = asyncio.Lock()
                self._local_locks[(loop_id, key)] = lock
            return lock

    def key_lock(self, key: str) -> asyncio.Lock:
        """Per-key local asyncio lock for single-flight loaders."""
        return self._local_lock(key)

    def _acquire_redis_lock(self, key: str, token: str, ttl_ms: int = 5000) -> bool:
        if not self._redis_active():
            return True
        try:
            return bool(self._redis.set(self._rkey(f"lock:{key}"), token, nx=True, px=ttl_ms))
        except Exception as exc:  # noqa: BLE001 - fallback to local-only lock
            self._redis_disable(exc)
            return True

    def _release_redis_lock(self, key: str, token: str) -> None:
        if not self._redis_active():
            return
        try:
            if self._redis.get(self._rkey(f"lock:{key}")) == token:
                self._redis.delete(self._rkey(f"lock:{key}"))
        except Exception as exc:  # noqa: BLE001
            self._redis_disable(exc)

    async def get_or_load(self, key: str, loader, ttl: float, *,
                          use_cache: bool = True, negative_ttl: float = 0.0,
                          wait_timeout: float = 2.0) -> Any:
        """Load ``key`` with cache-aside, single-flight and negative caching."""
        if not use_cache or ttl <= 0:
            return await loader()
        found, value = self.get(key)
        if found:
            return copy.deepcopy(value)
        # 以下为单飞（single-flight）流程：同一 key 并发未命中时只允许一个回源。
        # Distributed single-flight (Redis) before taking the local lock.
        token = f"{time.time_ns()}-{random.random()}"
        have_redis_lock = self._acquire_redis_lock(key, token)
        if not have_redis_lock:
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                found, value = self.peek(key)
                if found:
                    return copy.deepcopy(value)
                if self._acquire_redis_lock(key, token):
                    have_redis_lock = True
                    break
        try:
            # 进程内二次检查：拿到本地锁后先看是否已被前一个并发请求填好。
            async with self._local_lock(key):
                found, value = self.peek(key)
                if found:
                    return copy.deepcopy(value)
                value = await loader()
                # 穿透防护：loader 返回 None 时写入短 TTL 负缓存，避免重复打到底层存储。
                if value is None and negative_ttl > 0:
                    self._put_raw(key, _NEGATIVE, negative_ttl)
                else:
                    self._put_raw(key, value, ttl)
                return copy.deepcopy(value)
        finally:
            if have_redis_lock:
                self._release_redis_lock(key, token)

    def _put_raw(self, key: str, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        ttl_eff = self._jittered(ttl)
        if self._redis_active():
            self._redis_put(key, value, ttl_eff)
        self._mem_put(key, value if value is _NEGATIVE else copy.deepcopy(value), ttl_eff)
_erik_seal = "NhoFDAccEh0BVV0WXFVHRUdDVRAHHB5VWFUdAQEFBk9aWhAHHB5bDQwP"
