"""Provider-call failures and the in-process runtime guard.

This module owns the provider health state that is shared by model clients.  It is
deliberately content-free: it bounds concurrent calls and records only coarse outcomes,
never prompts, responses, credentials, or retryable request bodies.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import math
import threading
import time
from enum import Enum


_DEFERRED_TRANSIENT_FAILURES: ContextVar[dict[int, ProviderRuntimeGuard] | None] = ContextVar(
    "woa_deferred_transient_failures", default=None
)


@contextmanager
def logical_provider_call():
    """Coalesce transient failure counts across retries of one logical model call.

    While active, a CLOSED guard defers TRANSIENT_PROVIDER_FAILURE recordings until the
    logical call exits. If any retry succeeds (or hits a permanent failure) on that guard,
    its pending transient failure is cleared. Otherwise each guard that observed one or
    more deferred transient failures records exactly ONE TRANSIENT_PROVIDER_FAILURE on exit.
    HALF_OPEN probes are never deferred so a failed probe reopens the circuit immediately.
    """
    if _DEFERRED_TRANSIENT_FAILURES.get() is not None:
        yield
        return
    pending: dict[int, ProviderRuntimeGuard] = {}
    token = _DEFERRED_TRANSIENT_FAILURES.set(pending)
    try:
        yield
    finally:
        _DEFERRED_TRANSIENT_FAILURES.reset(token)
        for guard in list(pending.values()):
            guard.record_outcome(ProviderOutcome.TRANSIENT_PROVIDER_FAILURE)


class ProviderError(Exception):
    """Callers map this to terminal reason ``provider_error``."""

    def __init__(self, message: str, *, code: str = "provider_error", retryable: bool = True,
                 request_id: str = "", dispatched: bool | None = None,
                 retry_after_s: float | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.request_id = request_id
        if dispatched is not None and not isinstance(dispatched, bool):
            raise TypeError("provider dispatched state must be a boolean or None")
        self.dispatched = dispatched
        if retry_after_s is not None:
            if (isinstance(retry_after_s, bool) or not isinstance(retry_after_s, (int, float))
                    or not math.isfinite(retry_after_s) or retry_after_s < 0):
                raise ValueError("retry_after_s must be a non-negative finite number or None")
            retry_after_s = float(retry_after_s)
        self.retry_after_s = retry_after_s


class ProviderOutcome(str, Enum):
    SUCCESS = "success"
    TRANSIENT_PROVIDER_FAILURE = "transient_provider_failure"
    PERMANENT_PROVIDER_FAILURE = "permanent_provider_failure"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProviderRuntimeGuard:
    """Bound concurrent provider calls, enforce optional RPM, and guard with a 3-state breaker.

    The guard is intentionally in-process and content-free. A deployment can share one
    instance across multiple model clients that use the same endpoint. It never hides
    retries inside the transport; callers decide whether to retry on the record.
    """

    def __init__(self, *, max_concurrent_requests: int = 4,
                 failure_threshold: int = 3, cooldown_s: float = 30,
                 max_requests_per_minute: int | None = None,
                 clock=None):
        integer_limits = {
            "max_concurrent_requests": (max_concurrent_requests, 1, 1_000),
            "failure_threshold": (failure_threshold, 1, 100),
        }
        for name, (value, minimum, maximum) in integer_limits.items():
            if (isinstance(value, bool) or not isinstance(value, int)
                    or not minimum <= value <= maximum):
                raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
        if max_requests_per_minute is not None:
            if (isinstance(max_requests_per_minute, bool)
                    or not isinstance(max_requests_per_minute, int)
                    or not 1 <= max_requests_per_minute <= 100_000):
                raise ValueError("max_requests_per_minute must be an integer from 1 to 100000")
        if (isinstance(cooldown_s, bool) or not isinstance(cooldown_s, (int, float))
                or not math.isfinite(cooldown_s) or not 0 < cooldown_s <= 3_600):
            raise ValueError("cooldown_s must be a finite number from 0 to 3600")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable or None")
        self.max_concurrent_requests = max_concurrent_requests
        self.failure_threshold = failure_threshold
        self.cooldown_s = float(cooldown_s)
        self.max_requests_per_minute = max_requests_per_minute
        self._clock = clock or time.monotonic
        self._slots = threading.BoundedSemaphore(max_concurrent_requests)
        self._lock = threading.Lock()
        self._in_flight = 0
        self._consecutive_transient_failures = 0
        self._circuit_state = CircuitState.CLOSED
        self._open_until = 0.0
        self._half_open_probe_in_flight = False
        self._request_timestamps: deque[float] = deque()

    def _prune_rpm_window(self, now: float) -> None:
        cutoff = now - 60.0
        while self._request_timestamps and self._request_timestamps[0] <= cutoff:
            self._request_timestamps.popleft()

    def _check_circuit_for_admission(self, *, claim_probe: bool) -> bool:
        """Check circuit state under ``self._lock``.

        Returns True when this caller claimed the single half-open probe slot.
        """
        now = self._clock()
        if self._circuit_state is CircuitState.OPEN:
            if now < self._open_until:
                raise ProviderError(
                    "provider circuit is temporarily open after repeated transient failures",
                    code="provider_circuit_open",
                    retryable=False,
                    dispatched=False,
                    retry_after_s=max(0.0, self._open_until - now),
                )
            # Cooldown expired: transition to HALF_OPEN and permit only one probe call.
            self._circuit_state = CircuitState.HALF_OPEN
            self._half_open_probe_in_flight = False
        if self._circuit_state is CircuitState.HALF_OPEN:
            if self._half_open_probe_in_flight:
                raise ProviderError(
                    "provider circuit is half-open with a probe already in flight",
                    code="provider_circuit_open",
                    retryable=False,
                    dispatched=False,
                )
            if claim_probe:
                self._half_open_probe_in_flight = True
                return True
        return False

    def _wait_for_rpm_slot(self, deadline: float, *, cancelled=None) -> None:
        if self.max_requests_per_minute is None:
            return
        while True:
            if cancelled is not None and cancelled():
                raise ProviderError(
                    "provider call cancelled while waiting for RPM capacity",
                    code="provider_cancelled", retryable=False, dispatched=False)
            with self._lock:
                now = self._clock()
                self._prune_rpm_window(now)
                if len(self._request_timestamps) < self.max_requests_per_minute:
                    self._request_timestamps.append(now)
                    return
                wait_s = max(0.0, (self._request_timestamps[0] + 60.0) - now)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ProviderError(
                    "provider RPM limit was not available before the request deadline",
                    code="provider_rate_limited",
                    retryable=True,
                    dispatched=False,
                    retry_after_s=min(wait_s, 60.0),
                )
            sleep_s = min(0.05, remaining, max(0.005, wait_s))
            time.sleep(sleep_s)

    def acquire(self, timeout_s: float, *, cancelled=None) -> float:
        """Acquire one request slot and return seconds spent waiting for it."""
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("provider guard timeout must be a positive finite number")
        if cancelled is not None and not callable(cancelled):
            raise TypeError("provider guard cancelled hook must be callable or None")
        started = self._clock()
        deadline = started + float(timeout_s)
        with self._lock:
            self._check_circuit_for_admission(claim_probe=False)
        if cancelled is not None and cancelled():
            raise ProviderError(
                "provider call cancelled before dispatch", code="provider_cancelled",
                retryable=False, dispatched=False)
        if cancelled is None:
            acquired = self._slots.acquire(timeout=float(timeout_s))
        else:
            mono_deadline = time.monotonic() + float(timeout_s)
            acquired = False
            while not acquired:
                if cancelled():
                    raise ProviderError(
                        "provider call cancelled while waiting for capacity",
                        code="provider_cancelled", retryable=False, dispatched=False)
                remaining = mono_deadline - time.monotonic()
                if remaining <= 0:
                    break
                acquired = self._slots.acquire(timeout=min(.05, remaining))
        if not acquired:
            raise ProviderError(
                "provider concurrency limit was not available before the request deadline",
                code="provider_capacity", dispatched=False,
            )
        claimed_probe = False
        try:
            self._wait_for_rpm_slot(deadline, cancelled=cancelled)
            with self._lock:
                claimed_probe = self._check_circuit_for_admission(claim_probe=True)
                self._in_flight += 1
        except BaseException:
            if claimed_probe:
                with self._lock:
                    self._half_open_probe_in_flight = False
            self._slots.release()
            raise
        return max(0.0, self._clock() - started)

    def release(self) -> None:
        with self._lock:
            if self._in_flight <= 0:
                raise RuntimeError("provider request slot was released without an acquisition")
            self._in_flight -= 1
            if self._circuit_state is CircuitState.HALF_OPEN and self._in_flight == 0:
                self._half_open_probe_in_flight = False
        self._slots.release()

    def record_outcome(self, outcome: ProviderOutcome) -> None:
        """Update provider health only from provider health evidence.

        Cancellation and a caller-owned deadline say nothing about provider health, so they
        neither add to nor erase an existing transient-failure sequence.
        """
        if not isinstance(outcome, ProviderOutcome):
            raise TypeError("provider outcome must be a ProviderOutcome")
        with self._lock:
            if outcome in {ProviderOutcome.CANCELLED, ProviderOutcome.DEADLINE}:
                if self._circuit_state is CircuitState.HALF_OPEN:
                    self._half_open_probe_in_flight = False
                return
            if outcome in {ProviderOutcome.SUCCESS,
                           ProviderOutcome.PERMANENT_PROVIDER_FAILURE}:
                self._consecutive_transient_failures = 0
                self._open_until = 0.0
                self._circuit_state = CircuitState.CLOSED
                self._half_open_probe_in_flight = False
                pending = _DEFERRED_TRANSIENT_FAILURES.get()
                if pending is not None:
                    pending.pop(id(self), None)
                return
            # TRANSIENT_PROVIDER_FAILURE
            if self._circuit_state is CircuitState.HALF_OPEN:
                self._half_open_probe_in_flight = False
                self._circuit_state = CircuitState.OPEN
                self._open_until = self._clock() + self.cooldown_s
                self._consecutive_transient_failures = max(
                    self._consecutive_transient_failures + 1, self.failure_threshold
                )
                return
            pending = _DEFERRED_TRANSIENT_FAILURES.get()
            if pending is not None:
                pending[id(self)] = self
                return
            self._consecutive_transient_failures += 1
            if self._consecutive_transient_failures >= self.failure_threshold:
                self._circuit_state = CircuitState.OPEN
                self._open_until = self._clock() + self.cooldown_s

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            self._prune_rpm_window(now)
            state = self._circuit_state
            if state is CircuitState.OPEN and now >= self._open_until:
                state = CircuitState.HALF_OPEN
            return {
                "max_concurrent_requests": self.max_concurrent_requests,
                "in_flight": self._in_flight,
                "consecutive_transient_failures": self._consecutive_transient_failures,
                "circuit_state": state.value,
                "circuit_open": state is CircuitState.OPEN,
                "half_open_probe_in_flight": self._half_open_probe_in_flight,
                "retry_after_s": round(max(0.0, self._open_until - now), 3) if state is CircuitState.OPEN else 0.0,
                "max_requests_per_minute": self.max_requests_per_minute,
                "recent_requests_in_window": len(self._request_timestamps),
            }
