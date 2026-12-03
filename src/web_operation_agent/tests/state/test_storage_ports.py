"""Contract tests for storage SPIs, InProcessEventBus <-> ASGI SSE, and Redis adapters."""
from __future__ import annotations

import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from web_operation_agent.business.mutation import SQLiteMutationJournal
from web_operation_agent.business.write_admission import (
    SQLiteWriteRateLimit,
    WriteAdmission,
    WriteRateLimited,
    WriteRateLimiter,
)
from web_operation_agent.modeling.spend import SQLiteSpendCap
from web_operation_agent.state.ports import (
    InProcessEventBus,
    MutationJournalPort,
    RedisEventBus,
    RedisWriteRateLimit,
    SessionEventBus,
    SessionStorePort,
    SpendCapPort,
)
from web_operation_agent.state.store import SQLiteSessionStore


class _FakeRedisZSet:
    """Minimal in-memory Redis sorted-set double for contract testing."""

    def __init__(self):
        self.sets: dict[str, dict[str, float]] = {}
        self.ttls: dict[str, int] = {}

    def zremrangebyscore(self, key: str, _min_s, max_s: float):
        bucket = self.sets.get(key)
        if not bucket:
            return 0
        removed = [m for m, score in bucket.items() if score <= float(max_s)]
        for m in removed:
            del bucket[m]
        return len(removed)

    def zcard(self, key: str) -> int:
        return len(self.sets.get(key, {}))

    def zadd(self, key: str, mapping: dict[str, float]):
        self.sets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def expire(self, key: str, seconds: int):
        self.ttls[key] = int(seconds)
        return True


class _FakeAsyncRedisPubSub:
    def __init__(self):
        self._queues: dict[str, list[asyncio.Queue]] = {}
        self.pubsub_creations = 0
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, message: str):
        self.published.append((channel, message))
        for q in list(self._queues.get(channel, ())):
            await q.put({"type": "message", "channel": channel, "data": message})

    def pubsub(self):
        outer = self
        outer.pubsub_creations += 1

        class _Sub:
            def __init__(self):
                self._q: asyncio.Queue = asyncio.Queue()
                self._channels: list[str] = []

            async def subscribe(self, channel: str):
                self._channels.append(channel)
                outer._queues.setdefault(channel, []).append(self._q)

            async def unsubscribe(self, channel: str):
                bucket = outer._queues.get(channel, [])
                if self._q in bucket:
                    bucket.remove(self._q)

            async def get_message(self, *, ignore_subscribe_messages=True, timeout=1.0):
                del ignore_subscribe_messages
                try:
                    return await asyncio.wait_for(self._q.get(), timeout=timeout)
                except TimeoutError:
                    return None

            async def close(self):
                return None

        return _Sub()


class StoragePortContractTests(unittest.TestCase):
    def test_sqlite_implementations_satisfy_storage_protocols(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteSessionStore(root / "sessions.sqlite3")
            journal = SQLiteMutationJournal(root / "mutations.sqlite3")
            cap = SQLiteSpendCap(root / "spend.sqlite3", daily_cap_cny=10.0)
            rate = SQLiteWriteRateLimit(5, path=root / "rate.sqlite3")

            self.assertIsInstance(store, SessionStorePort)
            self.assertIsInstance(journal, MutationJournalPort)
            self.assertIsInstance(cap, SpendCapPort)
            self.assertIsInstance(rate, WriteRateLimiter)

    def test_in_process_event_bus_wakes_async_waiter_from_worker_thread(self):
        bus = InProcessEventBus()
        self.assertIsInstance(bus, SessionEventBus)

        async def run():
            # Idle timeout returns False cleanly
            idle = await bus.wait_for_event("s-idle", "", 0.03)
            self.assertFalse(idle)

            # Worker thread notifies asyncio waiter
            def worker():
                time.sleep(0.02)
                bus.notify("s-1", "e1")

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            woke = await bus.wait_for_event("s-1", "", 1.0)
            t.join(2)
            self.assertTrue(woke)

            # Pre-wait notify with newer cursor closes the lost-wakeup race immediately
            bus.notify("s-race", "e00000002")
            t0 = time.perf_counter()
            woke_fast = await bus.wait_for_event("s-race", "e00000001", 2.0)
            self.assertTrue(woke_fast)
            self.assertLess(time.perf_counter() - t0, 0.2)

            # Same or older event_id does not spuriously wake waiter
            stale = await bus.wait_for_event("s-race", "e00000002", 0.03)
            self.assertFalse(stale)

            # forget() clears tracked session cursor
            bus.forget("s-race")
            after_forget = await bus.wait_for_event("s-race", "e00000001", 0.03)
            self.assertFalse(after_forget)

        asyncio.run(run())

    def test_redis_write_rate_limit_enforces_rolling_window_and_isolation(self):
        now = [1_700_000_000.0]
        fake_redis = _FakeRedisZSet()
        limiter = RedisWriteRateLimit(fake_redis, 2, window_s=60, clock=lambda: now[0])
        admission = WriteAdmission(rate=limiter)

        alice = SimpleNamespace(principal=SimpleNamespace(tenant_id="t1", workspace_id="w1", actor_id="alice"))
        bob = SimpleNamespace(principal=SimpleNamespace(tenant_id="t1", workspace_id="w1", actor_id="bob"))

        admission.admit(alice)
        admission.record(alice)
        now[0] += 5.0
        admission.admit(alice)
        admission.record(alice)

        with self.assertRaises(WriteRateLimited):
            admission.admit(alice)

        # Other actor unaffected
        admission.admit(bob)
        admission.record(bob)

        # Window rolls forward past first write
        now[0] += 56.0
        admission.admit(alice)
        admission.record(alice)

    def test_redis_event_bus_cross_replica_wakeup(self):
        fake_redis = _FakeAsyncRedisPubSub()
        bus_a = RedisEventBus(fake_redis)
        bus_b = RedisEventBus(fake_redis)

        async def run():
            try:
                waiter = asyncio.create_task(bus_a.wait_for_event("sess-dist-1", "", 1.0))
                await asyncio.sleep(0.02)
                await bus_b.publish("sess-dist-1", "e42")
                woke = await waiter
                self.assertTrue(woke)
            finally:
                await bus_a.aclose()
                await bus_b.aclose()

        asyncio.run(run())

    def test_redis_write_rate_limit_atomic_lua_eval_and_concurrency(self):
        class _FakeLuaRedis:
            def __init__(self):
                self._lock = threading.Lock()
                self.sets: dict[str, dict[str, float]] = {}
                self.eval_calls = 0

            def eval(self, script: str, numkeys: int, key: str, *args):
                del numkeys
                with self._lock:
                    self.eval_calls += 1
                    bucket = self.sets.setdefault(key, {})
                    cutoff = float(args[0])
                    for m in [k for k, v in bucket.items() if v <= cutoff]:
                        del bucket[m]
                    if "ZADD" in script and "ZCARD" in script and len(args) == 5:
                        now, max_writes, member = float(args[1]), int(args[2]), str(args[3])
                        if len(bucket) >= max_writes:
                            return 0
                        bucket[member] = now
                        return 1
                    if "ZADD" in script:
                        now, member = float(args[1]), str(args[2])
                        bucket[member] = now
                        return len(bucket)
                    max_writes = int(args[1])
                    return 0 if len(bucket) >= max_writes else 1

        fake = _FakeLuaRedis()
        limiter = RedisWriteRateLimit(fake, 5, window_s=60, clock=lambda: 1_700_000_000.0)
        actor = SimpleNamespace(principal=SimpleNamespace(tenant_id="t1", workspace_id="w1", actor_id="alice"))
        admitted = []
        denied = []
        barrier = threading.Barrier(12)

        def worker():
            barrier.wait()
            try:
                limiter.admit_and_record(actor)
                admitted.append(1)
            except WriteRateLimited:
                denied.append(1)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(len(admitted), 5)
        self.assertEqual(len(denied), 7)
        self.assertEqual(fake.eval_calls, 12)

    def test_redis_event_bus_multiplexed_pubsub_and_cross_thread_notify(self):
        fake_redis = _FakeAsyncRedisPubSub()
        bus = RedisEventBus(fake_redis)

        async def run():
            try:
                w1 = asyncio.create_task(bus.wait_for_event("s-m1", "", 1.0))
                w2 = asyncio.create_task(bus.wait_for_event("s-m2", "", 1.0))
                await asyncio.sleep(0.03)
                # Multiple concurrent sessions must multiplex onto ONE pubsub connection
                self.assertEqual(fake_redis.pubsub_creations, 1)

                # Notify from synchronous worker thread (no running asyncio loop)
                def worker():
                    bus.notify("s-m1", "e00000001")
                    bus.notify("s-m2", "e00000002")

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                t.join(2)
                self.assertTrue(await w1)
                self.assertTrue(await w2)
                await asyncio.sleep(0.02)
                published_channels = {ch for ch, _ in fake_redis.published}
                self.assertIn("woa:sse:s-m1", published_channels)
                self.assertIn("woa:sse:s-m2", published_channels)
            finally:
                await bus.aclose()

        asyncio.run(run())

    def test_redis_event_bus_concurrent_waiters_same_session_preserve_refcount(self):
        fake_redis = _FakeAsyncRedisPubSub()
        bus = RedisEventBus(fake_redis)

        async def run():
            try:
                # Two concurrent waiters on the SAME session_id (e.g. /events + /timeline?wait=1)
                w_short = asyncio.create_task(bus.wait_for_event("s-same", "", 0.03))
                w_long = asyncio.create_task(bus.wait_for_event("s-same", "", 1.0))
                self.assertFalse(await w_short)  # first waiter times out and leaves
                # Second waiter must STILL stay subscribed and wake on publish
                await asyncio.sleep(0.02)
                await fake_redis.publish("woa:sse:s-same", "e00000009")
                self.assertTrue(await w_long)
                self.assertEqual(fake_redis.pubsub_creations, 1)
            finally:
                await bus.aclose()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
