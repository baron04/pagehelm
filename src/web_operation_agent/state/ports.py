"""Runtime-checkable storage and event-bus SPIs plus lightweight pluggable adapters.

SQLite WAL implementations (`SQLiteSessionStore`, `SQLiteMutationJournal`,
`SQLiteSpendCap`, `SQLiteWriteRateLimit`) are the zero-dependency single-node defaults
and satisfy these protocols directly. Deployments scaling horizontally behind ASGI
(`transport/asgi_gateway.py`) can plug in `InProcessEventBus` (single-node non-blocking
SSE) or Redis-backed `RedisWriteRateLimit` / `RedisEventBus` without adding mandatory
dependencies to the core package.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import threading
import time
from typing import Protocol, runtime_checkable
import uuid

from ..business.write_admission import WriteRateLimit, WriteRateLimited, _key


@runtime_checkable
class SessionStorePort(Protocol):
    """Durable session ownership, message idempotency, and outbox storage contract."""

    def acquire(self, sid: str, scope: str): ...

    def renew(self, owner) -> None: ...

    def release(self, owner) -> None: ...

    def message(self, owner, mid: str, digest: str) -> str: ...

    def transition(self, owner, mid: str, state: str) -> None: ...

    def append(self, owner, event: dict) -> int: ...

    def history(self, owner, *, before: int | None = None, limit: int = 100) -> list[dict]: ...

    def prune(self, *, older_than_ms: int) -> int: ...


@runtime_checkable
class MutationJournalPort(Protocol):
    """Atomic single-consumption write journal supporting INDETERMINATE reconciliation."""

    def register(self, proposal_digest: str, operation_context_digest: str, *,
                 expires_at: int, now_ms: int | None = None,
                 business_key: str = "", reconciliation: dict | None = None): ...

    def claim(self, proposal_digest: str, operation_context_digest: str, *,
              now_ms: int | None = None, dispatch_lease_ms: int = 30_000,
              dispatch_lease_expires_at: int | None = None): ...

    def finish(self, proposal_digest: str, state: str, *,
               result_digest: str = "", reconciliation: dict | None = None,
               now_ms: int | None = None): ...

    def get(self, proposal_digest: str): ...

    def unresolved(self) -> list: ...


@runtime_checkable
class SpendCapPort(Protocol):
    """Atomic reserve-and-settle spend guard contract."""

    def reserve(self, reservation_id: str, *, amount_cny: float | None = None,
                now: float | None = None): ...

    def release(self, reservation_id: str) -> None: ...

    def record_spend(self, cost_cny: float, *, now: float | None = None) -> None: ...

    def allows(self, *, now: float | None = None) -> bool: ...

    def usage(self, *, now: float | None = None) -> dict: ...


@runtime_checkable
class SessionEventBus(Protocol):
    """Async notification bus waking idle ASGI SSE waiters without holding worker threads."""

    def notify(self, session_id: str, event_id: str = "") -> None: ...

    async def wait_for_event(self, session_id: str, cursor: str, timeout_s: float) -> bool: ...


def _event_id_is_newer(latest: str, cursor: str) -> bool:
    """Return True when ``latest`` is strictly ahead of ``cursor``."""
    if not latest:
        return False
    if not cursor:
        return True
    if latest == cursor:
        return False
    if (len(latest) >= 2 and latest[0] == "e" and latest[1:].isdigit()
            and len(cursor) >= 2 and cursor[0] == "e" and cursor[1:].isdigit()):
        return int(latest[1:]) > int(cursor[1:])
    return True


class InProcessEventBus:
    """Thread-safe to asyncio event notifier bridging sync turn workers to ASGI SSE.

    Synchronous workers call ``notify(session_id, event_id)`` from any thread; idle ASGI SSE
    coroutines await ``wait_for_event(session_id, cursor, timeout_s)`` on the event loop
    with zero blocked threads. Tracking the latest notified ``event_id`` per session closes
    the lost-wakeup window between checking ``events_after(..., wait_s=0.0)`` and registering
    the waiter.
    """

    def __init__(self, *, max_tracked_sessions: int = 10_000) -> None:
        if type(max_tracked_sessions) is not int or max_tracked_sessions < 1:
            raise ValueError("max_tracked_sessions must be a positive integer")
        self._lock = threading.Lock()
        self._max_tracked_sessions = max_tracked_sessions
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._latest_event_id: dict[str, str] = {}

    def forget(self, session_id: str) -> None:
        """Drop tracked cursor state when a session is retired."""
        with self._lock:
            self._latest_event_id.pop(session_id, None)

    def notify(self, session_id: str, event_id: str = "") -> None:
        with self._lock:
            if event_id:
                prev = self._latest_event_id.get(session_id, "")
                if _event_id_is_newer(event_id, prev):
                    self._latest_event_id.pop(session_id, None)
                    self._latest_event_id[session_id] = event_id
                    while len(self._latest_event_id) > self._max_tracked_sessions:
                        self._latest_event_id.pop(next(iter(self._latest_event_id)))
            targets = list(self._waiters.get(session_id, ()))
        for loop, event in targets:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

    async def wait_for_event(self, session_id: str, cursor: str, timeout_s: float) -> bool:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            latest = self._latest_event_id.get(session_id, "")
            if latest and _event_id_is_newer(latest, cursor):
                return True
            self._waiters.setdefault(session_id, set()).add(entry)
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.0, float(timeout_s)))
            return True
        except TimeoutError:
            return False
        finally:
            with self._lock:
                bucket = self._waiters.get(session_id)
                if bucket is not None:
                    bucket.discard(entry)
                    if not bucket:
                        self._waiters.pop(session_id, None)


class RedisWriteRateLimit(WriteRateLimit):
    """Distributed rolling-window write rate limiter backed by any Redis sorted-set client.

    Accepts any client exposing ``zremrangebyscore``, ``zcard``, ``zadd``, and ``expire``
    (such as ``redis.Redis``), avoiding a hard package dependency on ``redis``.
    """

    def __init__(self, redis_client, max_writes: int, *, window_s: int = 3600,
                 key_prefix: str = "woa:write_rate",
                 clock: Callable[[], float] = time.time) -> None:
        super().__init__(max_writes, window_s=window_s, clock=clock)
        for method in ("zremrangebyscore", "zcard", "zadd", "expire"):
            if not callable(getattr(redis_client, method, None)):
                raise TypeError(f"redis_client must implement {method}")
        self._redis = redis_client
        self._prefix = str(key_prefix).strip(":") or "woa:write_rate"

    def _redis_key(self, key: tuple[str, str, str]) -> str:
        tenant, workspace, actor = key
        return f"{self._prefix}:{tenant}:{workspace}:{actor}"

    def admit(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        rkey = self._redis_key(key)
        cutoff = self._clock() - self.window_s
        self._redis.zremrangebyscore(rkey, "-inf", cutoff)
        count = int(self._redis.zcard(rkey))
        if count >= self.max_writes:
            raise WriteRateLimited(
                f"this account reached its limit of {self.max_writes} writes per "
                f"{self.window_s // 60} minutes; nothing was submitted, try again later"
            )

    def record(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        rkey = self._redis_key(key)
        now = self._clock()
        cutoff = now - self.window_s
        member = f"{now:.6f}:{uuid.uuid4().hex[:12]}"
        self._redis.zremrangebyscore(rkey, "-inf", cutoff)
        self._redis.zadd(rkey, {member: now})
        self._redis.expire(rkey, self.window_s + 60)


class RedisEventBus:
    """Cross-replica SSE wakeup bus backed by any async Redis Pub/Sub client.

    Expects an async client exposing ``await publish(channel, message)`` and
    ``pubsub()`` returning an async pubsub object with ``subscribe``, ``unsubscribe``,
    ``get_message(ignore_subscribe_messages=True, timeout=...)``, and ``close``.
    """

    def __init__(self, async_redis_client, *, channel_prefix: str = "woa:sse") -> None:
        for method in ("publish", "pubsub"):
            if not callable(getattr(async_redis_client, method, None)):
                raise TypeError(f"async_redis_client must implement {method}")
        self._redis = async_redis_client
        self._prefix = str(channel_prefix).strip(":") or "woa:sse"

    def _channel(self, session_id: str) -> str:
        return f"{self._prefix}:{session_id}"

    async def publish(self, session_id: str, event_id: str = "") -> None:
        await self._redis.publish(self._channel(session_id), event_id or "1")

    def notify(self, session_id: str, event_id: str = "") -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.publish(session_id, event_id))
        except RuntimeError:
            pass

    async def wait_for_event(self, session_id: str, cursor: str, timeout_s: float) -> bool:
        del cursor
        channel = self._channel(session_id)
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(channel)
        try:
            msg = await asyncio.wait_for(
                pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout_s),
                timeout=max(0.01, float(timeout_s) + 0.5),
            )
            return msg is not None
        except TimeoutError:
            return False
        finally:
            try:
                await pubsub.unsubscribe(channel)
            finally:
                close = getattr(pubsub, "close", None)
                if callable(close):
                    await close()


__all__ = [
    "InProcessEventBus",
    "MutationJournalPort",
    "RedisEventBus",
    "RedisWriteRateLimit",
    "SessionEventBus",
    "SessionStorePort",
    "SpendCapPort",
]
