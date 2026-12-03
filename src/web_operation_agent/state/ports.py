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


_REDIS_ADMIT_LUA = """
local key = KEYS[1]
local cutoff = tonumber(ARGV[1])
local max_writes = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= max_writes then
    return 0
end
return 1
"""

_REDIS_RECORD_LUA = """
local key = KEYS[1]
local cutoff = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local member = ARGV[3]
local ttl = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, ttl)
return redis.call('ZCARD', key)
"""

_REDIS_ADMIT_AND_RECORD_LUA = """
local key = KEYS[1]
local cutoff = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local max_writes = tonumber(ARGV[3])
local member = ARGV[4]
local ttl = tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= max_writes then
    return 0
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, ttl)
return 1
"""


class RedisWriteRateLimit(WriteRateLimit):
    """Distributed rolling-window write rate limiter backed by any Redis sorted-set client.

    Uses atomic Lua ``eval`` when the client provides it (standard ``redis.Redis``) to eliminate
    multi-RTT TOCTOU races, and falls back to sorted-set commands for minimal test doubles
    exposing ``zremrangebyscore``, ``zcard``, ``zadd``, and ``expire``.
    """

    def __init__(self, redis_client, max_writes: int, *, window_s: int = 3600,
                 key_prefix: str = "woa:write_rate",
                 clock: Callable[[], float] = time.time) -> None:
        super().__init__(max_writes, window_s=window_s, clock=clock)
        has_eval = callable(getattr(redis_client, "eval", None))
        if not has_eval:
            for method in ("zremrangebyscore", "zcard", "zadd", "expire"):
                if not callable(getattr(redis_client, method, None)):
                    raise TypeError(f"redis_client must implement eval or {method}")
        self._redis = redis_client
        self._has_eval = has_eval
        self._prefix = str(key_prefix).strip(":") or "woa:write_rate"

    def _redis_key(self, key: tuple[str, str, str]) -> str:
        tenant, workspace, actor = key
        return f"{self._prefix}:{tenant}:{workspace}:{actor}"

    def _limit_error(self) -> WriteRateLimited:
        return WriteRateLimited(
            f"this account reached its limit of {self.max_writes} writes per "
            f"{self.window_s // 60} minutes; nothing was submitted, try again later"
        )

    def admit(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        rkey = self._redis_key(key)
        cutoff = self._clock() - self.window_s
        if self._has_eval:
            allowed = int(self._redis.eval(_REDIS_ADMIT_LUA, 1, rkey, cutoff, self.max_writes))
            if not allowed:
                raise self._limit_error()
            return
        self._redis.zremrangebyscore(rkey, "-inf", cutoff)
        count = int(self._redis.zcard(rkey))
        if count >= self.max_writes:
            raise self._limit_error()

    def record(self, context) -> None:
        key = _key(context)
        if key is None:
            return
        rkey = self._redis_key(key)
        now = self._clock()
        cutoff = now - self.window_s
        member = f"{now:.6f}:{uuid.uuid4().hex[:12]}"
        ttl = self.window_s + 60
        if self._has_eval:
            self._redis.eval(_REDIS_RECORD_LUA, 1, rkey, cutoff, now, member, ttl)
            return
        self._redis.zremrangebyscore(rkey, "-inf", cutoff)
        self._redis.zadd(rkey, {member: now})
        self._redis.expire(rkey, ttl)

    def admit_and_record(self, context) -> None:
        """Atomically check and record a write in a single Redis Lua execution when supported."""
        key = _key(context)
        if key is None:
            return
        rkey = self._redis_key(key)
        now = self._clock()
        cutoff = now - self.window_s
        member = f"{now:.6f}:{uuid.uuid4().hex[:12]}"
        ttl = self.window_s + 60
        if self._has_eval:
            allowed = int(
                self._redis.eval(
                    _REDIS_ADMIT_AND_RECORD_LUA, 1, rkey, cutoff, now, self.max_writes, member, ttl
                )
            )
            if not allowed:
                raise self._limit_error()
            return
        self.admit(context)
        self.record(context)


class RedisEventBus:
    """Cross-replica SSE wakeup bus backed by a multiplexed async Redis Pub/Sub client.

    Maintains one shared pubsub connection and background pump task per running event loop,
    multiplexing channel subscriptions across concurrent SSE waiters instead of opening a new
    connection per wait. Safe to call ``notify()`` from synchronous worker threads: notifications
    are dispatched onto the bound event loop via ``run_coroutine_threadsafe`` (or an optional
    ``sync_redis_client``), and local latest ``event_id`` tracking closes lost-wakeup races.
    """

    def __init__(
        self,
        async_redis_client,
        *,
        channel_prefix: str = "woa:sse",
        sync_redis_client=None,
        loop: asyncio.AbstractEventLoop | None = None,
        max_tracked_sessions: int = 10_000,
    ) -> None:
        for method in ("publish", "pubsub"):
            if not callable(getattr(async_redis_client, method, None)):
                raise TypeError(f"async_redis_client must implement {method}")
        if sync_redis_client is not None and not callable(getattr(sync_redis_client, "publish", None)):
            raise TypeError("sync_redis_client must implement publish")
        if type(max_tracked_sessions) is not int or max_tracked_sessions < 1:
            raise ValueError("max_tracked_sessions must be a positive integer")
        self._redis = async_redis_client
        self._sync_redis = sync_redis_client
        self._prefix = str(channel_prefix).strip(":") or "woa:sse"
        self._max_tracked_sessions = max_tracked_sessions
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = loop
        self._latest_event_id: dict[str, str] = {}
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._pubsub = None
        self._pubsub_loop: asyncio.AbstractEventLoop | None = None
        self._sub_lock: asyncio.Lock | None = None
        self._pump_task: asyncio.Task | None = None
        self._subscribed_channels: dict[str, int] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    def _consume_bg_task(self, task: asyncio.Task) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

    @staticmethod
    def _consume_future(fut) -> None:
        if not fut.cancelled():
            try:
                fut.exception()
            except Exception:
                pass

    def _loop_lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        if self._sub_lock is None or self._pubsub_loop is not loop:
            self._sub_lock = asyncio.Lock()
        return self._sub_lock

    def _channel(self, session_id: str) -> str:
        return f"{self._prefix}:{session_id}"

    def _session_from_channel(self, channel: str | bytes) -> str:
        text = channel.decode("utf-8", errors="ignore") if isinstance(channel, bytes) else str(channel)
        prefix = f"{self._prefix}:"
        return text[len(prefix):] if text.startswith(prefix) else ""

    def _record_and_wake_local(self, session_id: str, event_id: str) -> None:
        with self._lock:
            if event_id:
                prev = self._latest_event_id.get(session_id, "")
                if _event_id_is_newer(event_id, prev):
                    self._latest_event_id.pop(session_id, None)
                    self._latest_event_id[session_id] = event_id
                    while len(self._latest_event_id) > self._max_tracked_sessions:
                        self._latest_event_id.pop(next(iter(self._latest_event_id)))
            targets = list(self._waiters.get(session_id, ()))
        for target_loop, ev in targets:
            if not target_loop.is_closed():
                try:
                    target_loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass

    def forget(self, session_id: str) -> None:
        with self._lock:
            self._latest_event_id.pop(session_id, None)

    async def publish(self, session_id: str, event_id: str = "") -> None:
        self._record_and_wake_local(session_id, event_id)
        await self._redis.publish(self._channel(session_id), event_id or "1")

    def notify(self, session_id: str, event_id: str = "") -> None:
        self._record_and_wake_local(session_id, event_id)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and not running.is_closed():
            task = running.create_task(self._redis.publish(self._channel(session_id), event_id or "1"))
            self._bg_tasks.add(task)
            task.add_done_callback(self._consume_bg_task)
            return
        target_loop = self._loop
        if target_loop is not None and not target_loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._redis.publish(self._channel(session_id), event_id or "1"),
                    target_loop,
                )
                fut.add_done_callback(self._consume_future)
                return
            except RuntimeError:
                pass
        if self._sync_redis is not None:
            try:
                self._sync_redis.publish(self._channel(session_id), event_id or "1")
            except Exception:
                pass

    async def _ensure_pump(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._pubsub is not None and self._pubsub_loop is loop and self._pump_task is not None and not self._pump_task.done():
            return
        if self._pubsub is not None and self._pubsub_loop is not loop:
            await self.aclose()
        self._loop = loop
        self._pubsub_loop = loop
        self._pubsub = self._redis.pubsub()
        self._subscribed_channels.clear()
        self._pump_task = loop.create_task(self._pump_messages())

    async def _pump_messages(self) -> None:
        pubsub = self._pubsub
        if pubsub is None:
            return
        while True:
            try:
                if not self._subscribed_channels:
                    await asyncio.sleep(0.01)
                    continue
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
                if not isinstance(msg, dict):
                    continue
                raw_channel = msg.get("channel")
                if raw_channel is None:
                    continue
                sid = self._session_from_channel(raw_channel)
                if not sid:
                    continue
                raw_data = msg.get("data", "")
                eid = raw_data.decode("utf-8", errors="ignore") if isinstance(raw_data, bytes) else str(raw_data or "")
                self._record_and_wake_local(sid, "" if eid == "1" else eid)
            except asyncio.CancelledError:
                return
            except Exception:
                await asyncio.sleep(0.05)

    async def aclose(self) -> None:
        task = self._pump_task
        self._pump_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        pubsub = self._pubsub
        self._pubsub = None
        self._pubsub_loop = None
        self._subscribed_channels.clear()
        if pubsub is not None:
            close = getattr(pubsub, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass

    async def wait_for_event(self, session_id: str, cursor: str, timeout_s: float) -> bool:
        loop = asyncio.get_running_loop()
        self._loop = loop
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            latest = self._latest_event_id.get(session_id, "")
            if latest and _event_id_is_newer(latest, cursor):
                return True
            self._waiters.setdefault(session_id, set()).add(entry)
        channel = self._channel(session_id)
        subscribed_here = False
        sub_lock = self._loop_lock(loop)
        try:
            async with sub_lock:
                await self._ensure_pump(loop)
                count = self._subscribed_channels.get(channel, 0)
                if count == 0 and self._pubsub is not None:
                    await self._pubsub.subscribe(channel)
                self._subscribed_channels[channel] = count + 1
                subscribed_here = True
            with self._lock:
                latest = self._latest_event_id.get(session_id, "")
                if latest and _event_id_is_newer(latest, cursor):
                    return True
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
            if subscribed_here:
                async with sub_lock:
                    remaining = self._subscribed_channels.get(channel, 1) - 1
                    if remaining <= 0:
                        self._subscribed_channels.pop(channel, None)
                        if self._pubsub is not None:
                            try:
                                await self._pubsub.unsubscribe(channel)
                            except Exception:
                                pass
                    else:
                        self._subscribed_channels[channel] = remaining


__all__ = [
    "InProcessEventBus",
    "MutationJournalPort",
    "RedisEventBus",
    "RedisWriteRateLimit",
    "SessionEventBus",
    "SessionStorePort",
    "SpendCapPort",
]
