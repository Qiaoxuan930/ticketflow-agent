"""
Redis 异步客户端与内存兼容降级层（app/infra/redis_client.py）

核心职责：
1. 多轮对话上下文热缓存（chat:ctx:{ticket_id}，滑窗保留最近 10 条，TTL 24h）
2. 高风险写操作分布式幂等锁（SETNX idem:ticket:... EX 3600，防重复退款/重复改址）

工程韧性：
- 优先连接真实 Redis（docker-compose 一键启动）；
- 若本地暂未启动 Redis 或在单元测试中，自动优雅降级为同语义 InMemoryRedis，保证系统与测试 100% 可运行。
"""

from functools import lru_cache
import json
import time
from typing import Any

from loguru import logger
import redis.asyncio as aioredis

from app.infra.config import get_settings


class InMemoryRedisFallback:
    """同语义内存兜底实现（支持 SET NX EX 原子语义与过期清理，供本地无 Redis 或 pytest 使用）"""

    def __init__(self) -> None:
        self._store: dict[str, tuple[str, float | None]] = {}

    def _purge_if_expired(self, key: str) -> None:
        item = self._store.get(key)
        if item and item[1] is not None and time.monotonic() > item[1]:
            del self._store[key]

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        self._purge_if_expired(key)
        if nx and key in self._store:
            return False
        expire_at = (time.monotonic() + ex) if ex else None
        self._store[key] = (value, expire_at)
        return True

    async def get(self, key: str) -> str | None:
        self._purge_if_expired(key)
        item = self._store.get(key)
        return item[0] if item else None

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)


class CacheAndLockStore:
    """封装对话上下文缓存与分布式幂等锁，对上层屏蔽底层是真实 Redis 还是内存兜底"""

    def __init__(self, redis_url: str, force_memory: bool = False) -> None:
        self._redis_url = redis_url
        self._force_memory = force_memory
        self._redis: aioredis.Redis | None = None
        self._fallback = InMemoryRedisFallback()
        self._using_fallback = force_memory

    async def _backend(self) -> Any:
        if self._using_fallback:
            return self._fallback
        if self._redis is None:
            try:
                client = aioredis.from_url(
                    self._redis_url,
                    decode_responses=True,
                    socket_connect_timeout=1.5,
                )
                await client.ping()
                self._redis = client
                logger.info("Connected to real Redis at {}", self._redis_url)
            except Exception as exc:
                logger.warning("Redis unavailable ({}), falling back to InMemoryRedisFallback", exc)
                self._using_fallback = True
                return self._fallback
        return self._redis

    # ---------- 1. 分布式幂等锁（护栏 8：防重复退款核心） ----------
    async def acquire_idempotency_lock(self, key: str, ttl_seconds: int = 3600) -> bool:
        """原子 SETNX：首次抢锁返回 True，重复请求返回 False"""
        backend = await self._backend()
        result = await backend.set(key, "LOCKED", nx=True, ex=ttl_seconds)
        return bool(result)

    async def save_idempotency_result(self, key: str, payload: dict[str, Any], ttl_seconds: int = 3600) -> None:
        backend = await self._backend()
        await backend.set(f"{key}:result", json.dumps(payload, ensure_ascii=False), ex=ttl_seconds)

    async def get_idempotency_result(self, key: str) -> dict[str, Any] | None:
        backend = await self._backend()
        raw = await backend.get(f"{key}:result")
        return json.loads(raw) if raw else None

    async def release_idempotency_lock(self, key: str) -> None:
        backend = await self._backend()
        await backend.delete(key)

    # ---------- 2. 多轮对话上下文热缓存（滑窗保留最近 10 条） ----------
    async def get_chat_history(self, ticket_id: str) -> list[dict[str, str]]:
        backend = await self._backend()
        raw = await backend.get(f"chat:ctx:{ticket_id}")
        return json.loads(raw) if raw else []

    async def append_chat_messages(
        self,
        ticket_id: str,
        new_messages: list[dict[str, str]],
        max_window: int = 10,
        ttl_seconds: int = 86400,
    ) -> list[dict[str, str]]:
        history = await self.get_chat_history(ticket_id)
        history.extend(new_messages)
        trimmed = history[-max_window:]
        backend = await self._backend()
        await backend.set(f"chat:ctx:{ticket_id}", json.dumps(trimmed, ensure_ascii=False), ex=ttl_seconds)
        return trimmed


@lru_cache
def get_cache_store() -> CacheAndLockStore:
    settings = get_settings()
    return CacheAndLockStore(redis_url=settings.redis_url)
