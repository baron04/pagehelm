"""Tests for 3-state circuit breaker, sliding-window RPM limiter, FallbackChat, Retry-After, and ModelDrivenTurnExecutor transient retries."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from web_operation_agent.execution import model_loop, model_loop_thinking
from web_operation_agent.execution.budget import TurnBudget
from web_operation_agent.modeling import client as M
from web_operation_agent.modeling.chat import FallbackChat, require_chat_port
from web_operation_agent.modeling.provider import (
    CircuitState,
    ProviderError,
    ProviderOutcome,
    ProviderRuntimeGuard,
)
from web_operation_agent.modeling.spend import SpendMeter


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class _StubChat:
    def __init__(self, model: str, outcomes: list[object]):
        self.model = model
        self._outcomes = list(outcomes)
        self.calls = 0

    def _next(self):
        self.calls += 1
        item = self._outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def complete(self, messages, tools, run_id, max_tokens=None, options=None, timeout_s=None):
        return self._next()

    def complete_cancellable(self, messages, tools, run_id, *, cancelled, max_tokens=None,
                             options=None, timeout_s=None):
        return self._next()


class _FakeLedger:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def append(self, event: str, **fields):
        self.events.append((event, fields))


class ThreeStateCircuitBreakerTests(unittest.TestCase):
    def test_half_open_allows_single_probe_and_recovers_on_success(self):
        clock = _FakeClock()
        guard = ProviderRuntimeGuard(
            max_concurrent_requests=4, failure_threshold=2, cooldown_s=10.0, clock=clock
        )
        # Trip the breaker
        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
        self.assertEqual(guard.status()["circuit_state"], CircuitState.CLOSED.value)
        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
        self.assertEqual(guard.status()["circuit_state"], CircuitState.OPEN.value)
        self.assertTrue(guard.status()["circuit_open"])

        # Blocked while OPEN
        with self.assertRaises(ProviderError) as ctx:
            guard.acquire(1.0)
        self.assertEqual(ctx.exception.code, "provider_circuit_open")
        self.assertGreater(ctx.exception.retry_after_s, 0.0)

        # Advance past cooldown -> HALF_OPEN allows exactly 1 probe
        clock.advance(10.5)
        self.assertEqual(guard.status()["circuit_state"], CircuitState.HALF_OPEN.value)
        guard.acquire(1.0)
        self.assertTrue(guard.status()["half_open_probe_in_flight"])

        # Concurrent second caller must fail fast while probe is in flight
        with self.assertRaises(ProviderError) as ctx2:
            guard.acquire(1.0)
        self.assertEqual(ctx2.exception.code, "provider_circuit_open")

        # Probe succeeds -> transitions cleanly back to CLOSED
        guard.record_outcome(ProviderOutcome.SUCCESS)
        guard.release()
        st = guard.status()
        self.assertEqual(st["circuit_state"], CircuitState.CLOSED.value)
        self.assertFalse(st["circuit_open"])
        self.assertFalse(st["half_open_probe_in_flight"])
        self.assertEqual(st["consecutive_transient_failures"], 0)

    def test_half_open_probe_failure_reopens_circuit_immediately(self):
        clock = _FakeClock()
        guard = ProviderRuntimeGuard(
            max_concurrent_requests=2, failure_threshold=2, cooldown_s=15.0, clock=clock
        )
        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
        clock.advance(16.0)

        guard.acquire(1.0)
        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
        guard.release()

        st = guard.status()
        self.assertEqual(st["circuit_state"], CircuitState.OPEN.value)
        self.assertTrue(st["circuit_open"])
        self.assertAlmostEqual(st["retry_after_s"], 15.0, places=2)

    def test_rpm_sliding_window_blocks_until_window_clears_or_times_out(self):
        clock = _FakeClock()
        guard = ProviderRuntimeGuard(
            max_concurrent_requests=4, max_requests_per_minute=2, clock=clock
        )
        guard.acquire(1.0)
        guard.release()
        guard.acquire(1.0)
        guard.release()
        self.assertEqual(guard.status()["recent_requests_in_window"], 2)

        # Third request within 60s fails with provider_rate_limited when deadline expires
        # Advance clock on timeout check using a tiny timeout with real wall clock or fake clock
        calls = {"n": 0}
        def stepping_clock():
            calls["n"] += 1
            if calls["n"] > 3:
                clock.advance(0.5)
            return clock()

        guard._clock = stepping_clock
        with self.assertRaises(ProviderError) as ctx:
            guard.acquire(0.2)
        self.assertEqual(ctx.exception.code, "provider_rate_limited")
        self.assertFalse(ctx.exception.dispatched)

        # Advance past 60s -> slot becomes available again
        clock.advance(61.0)
        guard._clock = clock
        guard.acquire(1.0)
        guard.release()
        self.assertEqual(guard.status()["recent_requests_in_window"], 1)


class FallbackChatTests(unittest.TestCase):
    def test_satisfies_chat_port_and_fails_over_on_transient_errors(self):
        events = []
        primary = _StubChat("primary-model", [
            ProviderError("circuit open", code="provider_circuit_open", retryable=False, dispatched=False),
            ProviderError("429", code="provider_rate_limited", retryable=True, dispatched=True),
            ProviderError("conn refused", code="provider_transport", retryable=True, dispatched=False),
        ])
        backup = _StubChat("backup-model", [
            {"role": "assistant", "content": "ok-1"},
            {"role": "assistant", "content": "ok-2"},
            {"role": "assistant", "content": "ok-3"},
        ])
        chat = FallbackChat(primary, backup, on_failover=lambda **kw: events.append(kw))
        require_chat_port(chat, role="fallback")

        for i in range(1, 4):
            reply = chat.complete_cancellable([], None, f"run-{i}", cancelled=lambda: False)
            self.assertEqual(reply["content"], f"ok-{i}")

        self.assertEqual(len(events), 3)
        self.assertEqual([e["error_code"] for e in events], [
            "provider_circuit_open", "provider_rate_limited", "provider_transport"
        ])
        self.assertEqual(events[0]["to_model"], "backup-model")

    def test_does_not_fail_over_on_auth_budget_cancel_or_post_dispatch_transport(self):
        for exc in (
            ProviderError("401", code="provider_authentication", retryable=False, dispatched=True),
            ProviderError("spent", code="provider_allowance_spent", retryable=False, dispatched=False),
            ProviderError("cancel", code="provider_cancelled", retryable=False, dispatched=False),
            ProviderError("timeout", code="provider_deadline", retryable=False, dispatched=True),
            ProviderError("drop", code="provider_transport", retryable=True, dispatched=True),
        ):
            with self.subTest(code=exc.code, dispatched=exc.dispatched):
                primary = _StubChat("p", [exc])
                backup = _StubChat("b", [{"role": "assistant", "content": "should-not-run"}])
                chat = FallbackChat(primary, backup)
                with self.assertRaises(ProviderError) as ctx:
                    chat.complete_cancellable([], None, "run-x", cancelled=lambda: False)
                self.assertEqual(ctx.exception.code, exc.code)
                self.assertEqual(backup.calls, 0)


class RetryAfterHeaderParsingTests(unittest.TestCase):
    def test_retry_after_header_propagates_to_provider_error(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("content-length", "0")))
                body = b'{"error": "rate limited"}'
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After", "7")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                meter = SpendMeter(ledger=Path(tmp) / "spend.jsonl")
                env = {
                    "AGENT_PROVIDER": "openai-compatible",
                    "AGENT_OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                    "AGENT_OPENAI_MODEL": "local-test-model",
                    "AGENT_MODEL_SELF_HOSTED": "true",
                }
                cm = M.ChatModel(meter, env=env)
                # Both urllib (complete) and http.client (complete_cancellable) paths
                with self.assertRaises(ProviderError) as ctx1:
                    cm.complete([{"role": "user", "content": "hi"}], None, "r1")
                self.assertEqual(ctx1.exception.code, "provider_rate_limited")
                self.assertEqual(ctx1.exception.retry_after_s, 7.0)

                with self.assertRaises(ProviderError) as ctx2:
                    cm.complete_cancellable(
                        [{"role": "user", "content": "hi"}], None, "r2", cancelled=lambda: False
                    )
                self.assertEqual(ctx2.exception.code, "provider_rate_limited")
                self.assertEqual(ctx2.exception.retry_after_s, 7.0)
                cm.close_connections()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class ModelLoopTransientRetryTests(unittest.TestCase):
    def setUp(self):
        self._saved = (
            model_loop_thinking.MODEL_RETRY_BASE_RATE_LIMITED_S,
            model_loop_thinking.MODEL_RETRY_BASE_DEFAULT_S,
            model_loop_thinking.MODEL_RETRY_MIN_REMAINING_S,
        )
        model_loop_thinking.MODEL_RETRY_BASE_RATE_LIMITED_S = 0.0
        model_loop_thinking.MODEL_RETRY_BASE_DEFAULT_S = 0.0
        model_loop_thinking.MODEL_RETRY_MIN_REMAINING_S = 1.0

    def tearDown(self):
        (
            model_loop_thinking.MODEL_RETRY_BASE_RATE_LIMITED_S,
            model_loop_thinking.MODEL_RETRY_BASE_DEFAULT_S,
            model_loop_thinking.MODEL_RETRY_MIN_REMAINING_S,
        ) = self._saved

    def _make_state(self, chat, *, wall_s: float = 60.0):
        return SimpleNamespace(
            chat=chat,
            run_id="run-1",
            budget=TurnBudget(steps=10, seconds=wall_s),
            cancelled=lambda: False,
            ledger=_FakeLedger(),
        )

    def test_retries_429_503_and_pre_dispatch_transport_and_logs_audit(self):
        executor = object.__new__(model_loop.ModelDrivenTurnExecutor)
        chat = _StubChat("m", [
            ProviderError("429", code="provider_rate_limited", retryable=True, dispatched=True, retry_after_s=0.0),
            ProviderError("503", code="provider_unavailable", retryable=True, dispatched=True),
            {"role": "assistant", "content": "recovered"},
        ])
        s = self._make_state(chat)
        turn: dict = {}
        reply = executor._complete_with_transient_retry(
            s, [{"role": "user", "content": "hi"}], [], {"cancelled": s.cancelled}, turn, taken=1
        )
        self.assertEqual(reply["content"], "recovered")
        self.assertEqual(chat.calls, 3)
        self.assertEqual(turn["_provider_retries"], 2)
        retry_events = [f for e, f in s.ledger.events if e == "provider_retry"]
        self.assertEqual(len(retry_events), 2)
        self.assertEqual(retry_events[0]["provider_error_code"], "provider_rate_limited")
        self.assertEqual(retry_events[1]["provider_error_code"], "provider_unavailable")

    def test_never_retries_post_dispatch_transport_auth_or_deadline(self):
        executor = object.__new__(model_loop.ModelDrivenTurnExecutor)
        for exc in (
            ProviderError("lost reply", code="provider_transport", retryable=True, dispatched=True),
            ProviderError("401", code="provider_authentication", retryable=False, dispatched=True),
            ProviderError("deadline", code="provider_deadline", retryable=False, dispatched=True),
            ProviderError("circuit", code="provider_circuit_open", retryable=False, dispatched=False),
        ):
            with self.subTest(code=exc.code, dispatched=exc.dispatched):
                chat = _StubChat("m", [exc, {"role": "assistant", "content": "nope"}])
                s = self._make_state(chat)
                with self.assertRaises(ProviderError):
                    executor._complete_with_transient_retry(
                        s, [], [], {"cancelled": s.cancelled}, {}, taken=1
                    )
                self.assertEqual(chat.calls, 1)

    def test_respects_per_turn_retry_cap(self):
        executor = object.__new__(model_loop.ModelDrivenTurnExecutor)
        chat = _StubChat("m", [
            ProviderError("503", code="provider_unavailable", retryable=True, dispatched=True),
        ])
        s = self._make_state(chat)
        turn = {"_provider_retries": model_loop.MAX_MODEL_RETRIES_PER_TURN}
        with self.assertRaises(ProviderError):
            executor._complete_with_transient_retry(
                s, [], [], {"cancelled": s.cancelled}, turn, taken=2
            )
        self.assertEqual(chat.calls, 1)

    def test_exhausted_retries_count_as_one_circuit_breaker_failure(self):
        clock = _FakeClock()
        guard = ProviderRuntimeGuard(
            max_concurrent_requests=4, failure_threshold=3, cooldown_s=30.0, clock=clock
        )

        class _GuardedStubChat:
            model = "m"

            def __init__(self, outcomes):
                self._outcomes = list(outcomes)
                self.calls = 0

            def complete_cancellable(self, messages, tools, run_id, *, cancelled, **kwargs):
                self.calls += 1
                guard.acquire(1.0, cancelled=cancelled)
                try:
                    item = self._outcomes.pop(0)
                    if isinstance(item, BaseException):
                        guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)
                        raise item
                    guard.record_outcome(ProviderOutcome.SUCCESS)
                    return item
                finally:
                    guard.release()

        executor = object.__new__(model_loop.ModelDrivenTurnExecutor)
        err = ProviderError("503", code="provider_unavailable", retryable=True, dispatched=True)

        # Logical call 1 exhausts all 3 attempts (1 + 2 retries) -> must count as 1 failure, NOT 3.
        chat1 = _GuardedStubChat([err, err, err])
        with self.assertRaises(ProviderError):
            executor._complete_with_transient_retry(
                self._make_state(chat1), [], [], {"cancelled": lambda: False}, {}, taken=1
            )
        self.assertEqual(chat1.calls, 3)
        st = guard.status()
        self.assertEqual(st["consecutive_transient_failures"], 1)
        self.assertEqual(st["circuit_state"], CircuitState.CLOSED.value)
        self.assertFalse(st["circuit_open"])

        # Logical call 2 hits 503 twice then recovers on attempt 3 -> resets count to 0.
        chat2 = _GuardedStubChat([err, err, {"role": "assistant", "content": "ok"}])
        reply = executor._complete_with_transient_retry(
            self._make_state(chat2), [], [], {"cancelled": lambda: False}, {}, taken=2
        )
        self.assertEqual(reply["content"], "ok")
        self.assertEqual(guard.status()["consecutive_transient_failures"], 0)
        self.assertEqual(guard.status()["circuit_state"], CircuitState.CLOSED.value)

        # Three distinct failing logical calls open the circuit cleanly on the 3rd logical call.
        for call_idx in range(1, 4):
            chat = _GuardedStubChat([err, err, err])
            with self.assertRaises(ProviderError):
                executor._complete_with_transient_retry(
                    self._make_state(chat), [], [], {"cancelled": lambda: False}, {}, taken=call_idx
                )
            st = guard.status()
            self.assertEqual(st["consecutive_transient_failures"], call_idx)
            self.assertEqual(st["circuit_open"], call_idx == 3)

        # HALF_OPEN probe failure must still reopen immediately (never deferred).
        clock.advance(31.0)
        self.assertEqual(guard.status()["circuit_state"], CircuitState.HALF_OPEN.value)
        chat_probe = _GuardedStubChat([err, {"role": "assistant", "content": "never"}])
        with self.assertRaises(ProviderError):
            executor._complete_with_transient_retry(
                self._make_state(chat_probe), [], [], {"cancelled": lambda: False}, {}, taken=4
            )
        # Attempt 1 failed the half-open probe and reopened immediately; attempt 2 hit circuit_open.
        self.assertEqual(guard.status()["circuit_state"], CircuitState.OPEN.value)
        self.assertTrue(guard.status()["circuit_open"])


if __name__ == "__main__":
    unittest.main()
