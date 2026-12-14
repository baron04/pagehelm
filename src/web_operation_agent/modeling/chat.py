"""The model-independent chat port and admission decorators."""
from __future__ import annotations

from dataclasses import dataclass
import inspect
import threading
import time
from typing import Callable, Protocol, runtime_checkable

from .provider import ProviderError


@dataclass(frozen=True, slots=True)
class ChatStreamDelta:
    """One incremental provider stream fragment for answer extraction."""

    content: str = ""
    reasoning: str = ""
    tool_call_index: int | None = None
    tool_call_id: str = ""
    tool_name: str = ""
    arguments_delta: str = ""


def chat_supports_streaming(chat) -> bool:
    """Return True only when the chat port explicitly declares streaming support."""
    return bool(
        getattr(chat, "supports_streaming", False)
        and callable(getattr(chat, "complete_stream_cancellable", None))
    )


def complete_chat_cancellable(
    chat,
    messages: list[dict],
    tools: list[dict] | None,
    run_id: str,
    *,
    cancelled,
    max_tokens: int | None = None,
    options: dict | None = None,
    timeout_s: float | None = None,
    on_delta: Callable[[ChatStreamDelta], None] | None = None,
) -> dict:
    """Dispatch a cancellable completion, streaming only when declared and requested."""
    if on_delta is not None and chat_supports_streaming(chat):
        return chat.complete_stream_cancellable(
            messages,
            tools,
            run_id,
            cancelled=cancelled,
            on_delta=on_delta,
            max_tokens=max_tokens,
            options=options,
            timeout_s=timeout_s,
        )
    return chat.complete_cancellable(
        messages,
        tools,
        run_id,
        cancelled=cancelled,
        max_tokens=max_tokens,
        options=options,
        timeout_s=timeout_s,
    )


class _ConcreteChatProvider:
    """Marker for provider clients whose constructor-owned state must be present."""


#: State a concrete provider client only has once its constructor ran. A double that
#: subclasses the concrete client to satisfy a type check inherits real methods without this
#: state, so the first call fails inside the turn instead of at composition time.
_PROVIDER_STATE = ("base", "_key", "meter", "max_completion_tokens", "temperature",
                   "timeout", "runtime_guard", "egress_policy")


@runtime_checkable
class ChatPort(Protocol):
    """The one boundary a turn uses to reach a model.

    Both entry points are mandatory. Cancellation is not an optional capability discovered at
    call time: an implementation that cannot abort a dispatched request must say so by not
    satisfying this port, never by silently completing a run the user already stopped.

    Per-call options may set tool_choice to auto (the default) or required. Required
    needs a non-empty tool list and a tool-call response. Decorators must forward it
    unchanged; provider configuration cannot select it for ordinary turns.
    """

    model: str

    def complete(self, messages: list[dict], tools: list[dict] | None, run_id: str,
                 max_tokens: int | None = None, options: dict | None = None,
                 timeout_s: float | None = None) -> dict: ...

    def complete_cancellable(self, messages: list[dict], tools: list[dict] | None, run_id: str,
                             *, cancelled, max_tokens: int | None = None,
                             options: dict | None = None,
                             timeout_s: float | None = None) -> dict: ...


def _accepts_keyword(signature: inspect.Signature, name: str, *, keyword_only: bool) -> bool:
    parameter = signature.parameters.get(name)
    if parameter is not None:
        if keyword_only:
            return parameter.kind is inspect.Parameter.KEYWORD_ONLY
        return parameter.kind in (inspect.Parameter.KEYWORD_ONLY,
                                  inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if keyword_only:
        return any(p.kind is inspect.Parameter.VAR_KEYWORD
                   for p in signature.parameters.values())
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())


def _accepts_positional(signature: inspect.Signature, count: int) -> bool:
    positional = [p for p in signature.parameters.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(positional) >= count:
        return True
    return any(p.kind is inspect.Parameter.VAR_POSITIONAL
               for p in signature.parameters.values())


def require_chat_port(candidate, *, role: str = "chat"):
    """Return ``candidate`` if it satisfies :class:`ChatPort`, else raise ``TypeError``.

    Composition calls this so a wrong shape fails where it is wired, not on the first model
    call several layers down. The checks are deliberately structural: presence of both entry
    points, a keyword-only cancellation hook, a usable model label, and no half-built
    concrete provider standing in for an implementation.
    """
    for name in ("complete", "complete_cancellable"):
        method = getattr(candidate, name, None)
        if not callable(method):
            raise TypeError(
                f"{role} must implement ChatPort.{name}; cancellation is not optional")
    if isinstance(candidate, _ConcreteChatProvider):
        missing = [name for name in _PROVIDER_STATE if not hasattr(candidate, name)]
        if missing:
            raise TypeError(
                f"{role} subclasses ChatModel but its __init__ never ran (missing "
                f"{missing[0]!r}); implement ChatPort instead of borrowing the concrete "
                "provider to satisfy a type check")
    try:
        plain = inspect.signature(candidate.complete)
        cancellable = inspect.signature(candidate.complete_cancellable)
    except (TypeError, ValueError) as exc:  # pragma: no cover - exotic callables
        raise TypeError(f"{role} exposes an uninspectable ChatPort signature") from exc
    for name, signature in (("complete", plain), ("complete_cancellable", cancellable)):
        if not _accepts_positional(signature, 3):
            raise TypeError(
                f"{role}.{name} must accept (messages, tools, run_id)")
        if not _accepts_keyword(signature, "timeout_s", keyword_only=False):
            raise TypeError(f"{role}.{name} must accept a timeout_s deadline")
    if not _accepts_keyword(cancellable, "cancelled", keyword_only=True):
        raise TypeError(
            f"{role}.complete_cancellable must take a keyword-only 'cancelled' hook so a "
            "caller cannot pass it by accident or omit it silently")
    label = getattr(candidate, "model", None)
    if not isinstance(label, str) or not label.strip() or label.strip() != label:
        raise TypeError(f"{role}.model must be a non-empty label without surrounding space")
    return candidate


class KeyedProviderAdmission:
    """Bound concurrent provider work for one trusted principal or tenant key."""

    def __init__(self, maximum: int):
        if (isinstance(maximum, bool) or not isinstance(maximum, int)
                or not 1 <= maximum <= 10_000):
            raise ValueError("keyed provider maximum must be an integer from 1 to 10000")
        self.maximum = maximum
        self._condition = threading.Condition()
        self._active: dict[str, int] = {}

    def acquire(self, key: str, timeout_s: float, *, cancelled=None) -> float:
        if not isinstance(key, str) or not key:
            raise ValueError("provider admission key must be a non-empty string")
        started = time.monotonic()
        deadline = started + max(0.001, float(timeout_s))
        with self._condition:
            while self._active.get(key, 0) >= self.maximum:
                if cancelled is not None and cancelled():
                    raise ProviderError(
                        "provider call cancelled while waiting for principal capacity",
                        code="provider_cancelled", retryable=False, dispatched=False)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProviderError(
                        "principal provider capacity was unavailable before the deadline",
                        code="provider_capacity", retryable=True, dispatched=False)
                self._condition.wait(min(.05, remaining))
            self._active[key] = self._active.get(key, 0) + 1
            return time.monotonic() - started

    def release(self, key: str) -> None:
        with self._condition:
            count = self._active.get(key, 0)
            if count <= 0:
                raise RuntimeError("principal provider slot released without acquisition")
            if count == 1:
                self._active.pop(key, None)
            else:
                self._active[key] = count - 1
            self._condition.notify_all()

    def active(self, key: str) -> int:
        with self._condition:
            return self._active.get(key, 0)


class KeyedLimitedChat:
    """ChatPort decorator that applies keyed admission before the provider guard."""

    def __init__(self, delegate, admission: KeyedProviderAdmission, key: str,
                 *, wait_observer=None):
        self._delegate = require_chat_port(delegate, role="keyed chat delegate")
        if not isinstance(admission, KeyedProviderAdmission):
            raise TypeError("admission must be a KeyedProviderAdmission")
        if not isinstance(key, str) or not key:
            raise ValueError("provider admission key must be a non-empty string")
        self._admission = admission
        self._key = key
        if wait_observer is not None and not callable(wait_observer):
            raise TypeError("wait_observer must be callable or None")
        self._wait_observer = wait_observer
        self.model = delegate.model
        self.meter = getattr(delegate, "meter", None)
        self.options = getattr(delegate, "options", None)
        self.egress_policy = getattr(delegate, "egress_policy", None)
        self.supports_streaming = chat_supports_streaming(delegate)

    def complete(self, messages, tools, run_id, max_tokens=None, options=None,
                 timeout_s=None):
        timeout = float(timeout_s if timeout_s is not None else 180)
        waited = self._admission.acquire(self._key, timeout)
        if self._wait_observer is not None:
            try:
                self._wait_observer(run_id, waited)
            except Exception:
                pass
        try:
            return self._delegate.complete(
                messages, tools, run_id, max_tokens=max_tokens, options=options,
                timeout_s=timeout_s)
        finally:
            self._admission.release(self._key)

    def complete_cancellable(self, messages, tools, run_id, *, cancelled,
                             max_tokens=None, options=None, timeout_s=None):
        timeout = float(timeout_s if timeout_s is not None else 180)
        waited = self._admission.acquire(self._key, timeout, cancelled=cancelled)
        if self._wait_observer is not None:
            try:
                self._wait_observer(run_id, waited)
            except Exception:
                pass
        try:
            return self._delegate.complete_cancellable(
                messages, tools, run_id, cancelled=cancelled,
                max_tokens=max_tokens, options=options, timeout_s=timeout_s)
        finally:
            self._admission.release(self._key)

    def complete_stream_cancellable(self, messages, tools, run_id, *, cancelled,
                                    on_delta=None, max_tokens=None, options=None,
                                    timeout_s=None):
        timeout = float(timeout_s if timeout_s is not None else 180)
        waited = self._admission.acquire(self._key, timeout, cancelled=cancelled)
        if self._wait_observer is not None:
            try:
                self._wait_observer(run_id, waited)
            except Exception:
                pass
        try:
            return complete_chat_cancellable(
                self._delegate, messages, tools, run_id, cancelled=cancelled,
                on_delta=on_delta, max_tokens=max_tokens, options=options,
                timeout_s=timeout_s)
        finally:
            self._admission.release(self._key)


#: Provider error codes that justify failing over to a configured secondary endpoint.
#: Never fail over on auth, cancellation, deadline, allowance exhaustion, or bad request.
FAILOVER_PROVIDER_CODES = frozenset({
    "provider_circuit_open",
    "provider_unavailable",
    "provider_rate_limited",
    "provider_capacity",
})


class FallbackChat:
    """ChatPort decorator that fails over across ordered providers on transient outages.

    Failover is strictly bounded to non-billing / explicit transient rejections
    (circuit open, 429, 5xx unavailable, capacity exhaustion, or pre-dispatch transport
    failures where ``dispatched is False``). Uncertain post-dispatch timeouts,
    cancellations, auth failures, and budget exhaustion are never masked by failover.
    """

    def __init__(self, primary, *fallbacks, on_failover=None):
        if not fallbacks:
            raise ValueError("FallbackChat requires at least one fallback provider")
        providers = [require_chat_port(primary, role="primary chat provider")]
        for idx, fb in enumerate(fallbacks, 1):
            providers.append(require_chat_port(fb, role=f"fallback chat provider #{idx}"))
        if on_failover is not None and not callable(on_failover):
            raise TypeError("on_failover must be callable or None")
        self._providers = tuple(providers)
        self._on_failover = on_failover
        self.model = primary.model
        self.meter = getattr(primary, "meter", None)
        self.options = getattr(primary, "options", None)
        self.egress_policy = getattr(primary, "egress_policy", None)
        self.supports_streaming = any(chat_supports_streaming(p) for p in self._providers)

    @staticmethod
    def _should_failover(exc: ProviderError) -> bool:
        code = getattr(exc, "code", "")
        if code in FAILOVER_PROVIDER_CODES:
            return True
        if code == "provider_transport" and getattr(exc, "dispatched", None) is False:
            return True
        return False

    def _call(self, *, cancellable: bool, messages, tools, run_id,
              cancelled=None, on_delta=None, max_tokens=None, options=None, timeout_s=None):
        last_exc: ProviderError | None = None
        for idx, provider in enumerate(self._providers):
            delta_emitted = False
            attempt_delta = None
            if on_delta is not None:
                def _tracked_delta(delta, _cb=on_delta) -> None:
                    nonlocal delta_emitted
                    delta_emitted = True
                    _cb(delta)
                attempt_delta = _tracked_delta
            try:
                if cancellable:
                    return complete_chat_cancellable(
                        provider, messages, tools, run_id, cancelled=cancelled,
                        on_delta=attempt_delta, max_tokens=max_tokens, options=options,
                        timeout_s=timeout_s,
                    )
                return provider.complete(
                    messages, tools, run_id,
                    max_tokens=max_tokens, options=options, timeout_s=timeout_s,
                )
            except ProviderError as exc:
                last_exc = exc
                is_last = idx + 1 >= len(self._providers)
                if delta_emitted or is_last or not self._should_failover(exc):
                    raise
                if cancelled is not None and cancelled():
                    raise
                nxt = self._providers[idx + 1]
                if self._on_failover is not None:
                    try:
                        self._on_failover(
                            run_id=run_id,
                            from_model=provider.model,
                            to_model=nxt.model,
                            error_code=getattr(exc, "code", "provider_error"),
                        )
                    except Exception:
                        pass
        assert last_exc is not None
        raise last_exc

    def complete(self, messages, tools, run_id, max_tokens=None, options=None,
                 timeout_s=None):
        return self._call(
            cancellable=False, messages=messages, tools=tools, run_id=run_id,
            max_tokens=max_tokens, options=options, timeout_s=timeout_s,
        )

    def complete_cancellable(self, messages, tools, run_id, *, cancelled,
                             max_tokens=None, options=None, timeout_s=None):
        return self._call(
            cancellable=True, messages=messages, tools=tools, run_id=run_id,
            cancelled=cancelled, max_tokens=max_tokens, options=options,
            timeout_s=timeout_s,
        )

    def complete_stream_cancellable(self, messages, tools, run_id, *, cancelled,
                                    on_delta=None, max_tokens=None, options=None,
                                    timeout_s=None):
        return self._call(
            cancellable=True, messages=messages, tools=tools, run_id=run_id,
            cancelled=cancelled, on_delta=on_delta, max_tokens=max_tokens,
            options=options, timeout_s=timeout_s,
        )
