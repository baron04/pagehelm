"""Reusable host production controls shared by declarative and reference hosts.

Centralizes the process-wide production safeguards so every host—declarative or
custom—enforces the same boundaries with identical configuration validation:

- Model spend accounting (`SpendMeter`, `DailyAllowance`, `SQLiteSpendCap`)
- Provider concurrency, connection pooling, and outbound egress policy
  (`ProviderRuntimeGuard`, `ProviderConnectionPool`, `ProviderEgressPolicy`)
- Write roll-out and rolling-hour rate limiting (`WriteAdmission`, `SQLiteWriteRateLimit`)
- Durable per-session conversation history and retention pruning
  (`SQLiteConversationState`, `prune_sqlite_conversations`)
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import time
from types import SimpleNamespace
import uuid
from typing import Any

from ..business.write_admission import (
    SQLiteWriteRateLimit,
    WriteAdmission,
    parse_write_actors,
)
from ..modeling.chat import require_chat_port
from ..modeling.client import (
    ChatModel,
    ProviderConnectionPool,
    ProviderError,
    SpendMeter,
    _parse_optional_float_env,
    _parse_optional_int_env,
)
from ..modeling.egress import ProviderEgressPolicy
from ..modeling.provider import ProviderRuntimeGuard
from ..modeling.spend import DailyAllowance, SQLiteSpendCap
from ..state.conversation import SQLiteConversationState, prune_sqlite_conversations

_DAILY_CAP_REFUSAL = "今日平台参考费用已达上限，暂不接受新任务，请明日再试。"
_MONTHLY_CAP_REFUSAL = "本月平台参考费用已达上限，暂不接受新任务。"
_DRAINING_REFUSAL = "服务正在优雅停机，暂不接受新回合。"


def resolve_production_controls_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Parse shared `WOA_*` production control environment variables fail-closed."""
    source = os.environ if env is None else env
    resolved: dict[str, Any] = {}
    for key, env_name in (
        ("daily_allowance_cny", "WOA_DAILY_ALLOWANCE_CNY"),
        ("daily_total_cap_cny", "WOA_DAILY_TOTAL_CAP_CNY"),
        ("monthly_total_cap_cny", "WOA_MONTHLY_TOTAL_CAP_CNY"),
    ):
        value = _parse_optional_float_env(str(source.get(env_name) or ""), env_name)
        if value is not None:
            resolved[key] = value
    write_limit = _parse_optional_int_env(
        str(source.get("WOA_WRITE_LIMIT_PER_HOUR") or ""),
        "WOA_WRITE_LIMIT_PER_HOUR",
        1,
        10_000,
    )
    if write_limit is not None:
        resolved["write_limit_per_hour"] = write_limit
    raw_actors = str(source.get("WOA_WRITE_ACTORS") or "").strip()
    if raw_actors:
        resolved["write_actors"] = parse_write_actors(raw_actors)
    return resolved


@dataclass(frozen=True, slots=True)
class ProductionControlsConfig:
    """Validated process-wide production controls configuration."""

    state_dir: Path
    max_concurrent_model_requests: int = 4
    daily_allowance_cny: float | None = None
    daily_total_cap_cny: float | None = None
    monthly_total_cap_cny: float | None = None
    write_limit_per_hour: int | None = None
    write_actors: frozenset[str] | None = None
    allowance_utc_offset_minutes: int = 8 * 60
    session_retention_days: int = 30

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser())
        if (
            isinstance(self.max_concurrent_model_requests, bool)
            or not isinstance(self.max_concurrent_model_requests, int)
            or not 1 <= self.max_concurrent_model_requests <= 1000
        ):
            raise ValueError("max_concurrent_model_requests must be an integer from 1 to 1000")
        for cap_name in ("daily_allowance_cny", "daily_total_cap_cny", "monthly_total_cap_cny"):
            cap = getattr(self, cap_name)
            if cap is not None and (
                isinstance(cap, bool)
                or not isinstance(cap, (int, float))
                or not math.isfinite(cap)
                or float(cap) <= 0
            ):
                raise ValueError(f"{cap_name} must be a positive finite number or None")
            if cap is not None:
                object.__setattr__(self, cap_name, float(cap))
        if self.write_limit_per_hour is not None and (
            type(self.write_limit_per_hour) is not int
            or not 1 <= self.write_limit_per_hour <= 10_000
        ):
            raise ValueError("write_limit_per_hour must be a whole number from 1 to 10000")
        if self.write_actors is not None:
            WriteAdmission(actors=self.write_actors)
        if (
            isinstance(self.allowance_utc_offset_minutes, bool)
            or not isinstance(self.allowance_utc_offset_minutes, int)
            or not -720 <= self.allowance_utc_offset_minutes <= 840
        ):
            raise ValueError("allowance_utc_offset_minutes must be an integer from -720 to 840")
        if (
            isinstance(self.session_retention_days, bool)
            or not isinstance(self.session_retention_days, int)
            or not 1 <= self.session_retention_days <= 365
        ):
            raise ValueError("session_retention_days must be an integer from 1 to 365")


class ProductionGuardedChat:
    """ChatPort decorator enforcing egress policy and spend allowance before dispatch."""

    def __init__(
        self,
        delegate,
        *,
        egress_policy: ProviderEgressPolicy,
        meter: SpendMeter | None = None,
    ):
        self._delegate = require_chat_port(delegate, role="production chat delegate")
        if not isinstance(egress_policy, ProviderEgressPolicy):
            raise TypeError("egress_policy must be a ProviderEgressPolicy")
        self.egress_policy = egress_policy
        self.meter = meter if meter is not None else getattr(delegate, "meter", None)
        self.model = delegate.model
        self.options = getattr(delegate, "options", None)
        from ..modeling.chat import chat_supports_streaming
        self.supports_streaming = chat_supports_streaming(delegate)

    def _preflight(self, messages: list[dict], tools: list[dict] | None) -> None:
        self.egress_policy.inspect(messages, tools)
        within_allowance = getattr(self.meter, "within_allowance", None)
        if within_allowance is not None and not within_allowance():
            raise ProviderError(
                "the daily model allowance is spent",
                code="provider_allowance_spent",
                retryable=False,
                dispatched=False,
            )

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        run_id: str,
        max_tokens: int | None = None,
        options: dict | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        self._preflight(messages, tools)
        return self._delegate.complete(
            messages,
            tools,
            run_id,
            max_tokens=max_tokens,
            options=options,
            timeout_s=timeout_s,
        )

    def complete_cancellable(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        run_id: str,
        *,
        cancelled,
        max_tokens: int | None = None,
        options: dict | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        self._preflight(messages, tools)
        return self._delegate.complete_cancellable(
            messages,
            tools,
            run_id,
            cancelled=cancelled,
            max_tokens=max_tokens,
            options=options,
            timeout_s=timeout_s,
        )

    def complete_stream_cancellable(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        run_id: str,
        *,
        cancelled,
        on_delta=None,
        max_tokens: int | None = None,
        options: dict | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        from ..modeling.chat import complete_chat_cancellable
        self._preflight(messages, tools)
        return complete_chat_cancellable(
            self._delegate,
            messages,
            tools,
            run_id,
            cancelled=cancelled,
            on_delta=on_delta,
            max_tokens=max_tokens,
            options=options,
            timeout_s=timeout_s,
        )


class ProductionAssembly:
    """Process-wide production controls shared across host implementations."""

    def __init__(self, config: ProductionControlsConfig):
        self.config = config
        config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.runtime_guard = ProviderRuntimeGuard(
            max_concurrent_requests=config.max_concurrent_model_requests
        )
        self.connection_pool = ProviderConnectionPool(
            max_idle=max(4, config.max_concurrent_model_requests)
        )
        self.ledger = config.state_dir / "model-spend.jsonl"
        self.allowance: DailyAllowance | None = None
        if config.daily_allowance_cny is not None:
            self.allowance = DailyAllowance(
                config.daily_allowance_cny,
                utc_offset_minutes=config.allowance_utc_offset_minutes,
            )
            self.allowance.load(self.ledger)
        self.write_rate_limit: SQLiteWriteRateLimit | None = (
            SQLiteWriteRateLimit(
                config.write_limit_per_hour,
                path=config.state_dir / "write-rate-limit.sqlite3",
            )
            if config.write_limit_per_hour is not None
            else None
        )
        self.write_admission: WriteAdmission | None = (
            WriteAdmission(actors=config.write_actors, rate=self.write_rate_limit)
            if self.write_rate_limit is not None or config.write_actors is not None
            else None
        )
        self.spend_cap: SQLiteSpendCap | None = None
        if config.daily_total_cap_cny is not None or config.monthly_total_cap_cny is not None:
            self.spend_cap = SQLiteSpendCap(
                config.state_dir / "spend-caps.sqlite3",
                daily_cap_cny=config.daily_total_cap_cny,
                monthly_cap_cny=config.monthly_total_cap_cny,
                utc_offset_minutes=config.allowance_utc_offset_minutes,
            )
            self.spend_cap.sync_from_ledger(self.ledger)
        self.conversation_state_path = config.state_dir / "conversation-state.sqlite3"

    @staticmethod
    def actor_allowance_key(*parts: str) -> str:
        """Derive a stable opaque lowercase hex key for per-actor allowance tracking."""
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]

    def create_spend_meter(
        self,
        *,
        batch_id: str,
        allowance_key: str = "",
        run_input_token_abort: int = 16_000_000,
    ) -> SpendMeter:
        return SpendMeter(
            ledger=self.ledger,
            batch_id=batch_id,
            allowance=self.allowance,
            allowance_key=allowance_key if self.allowance is not None else "",
            global_cap=self.spend_cap,
            run_input_token_abort=run_input_token_abort,
        )

    @staticmethod
    def egress_policy_for(session_handoff_keys=frozenset()) -> ProviderEgressPolicy:
        return ProviderEgressPolicy(session_handoff_keys=session_handoff_keys)

    def create_chat(
        self,
        meter: SpendMeter,
        *,
        env: dict[str, str] | None = None,
        model: str | None = None,
        max_completion_tokens: int = 8192,
        timeout: int = 120,
        session_handoff_keys=frozenset(),
        chat_cls: Any = None,
    ):
        factory = ChatModel if chat_cls is None else chat_cls
        return factory(
            meter,
            env=env,
            model=model,
            max_completion_tokens=max_completion_tokens,
            timeout=timeout,
            runtime_guard=self.runtime_guard,
            connection_pool=self.connection_pool,
            egress_policy=self.egress_policy_for(session_handoff_keys),
        )

    def _bind_delegate_meter(self, chat, host_meter: SpendMeter) -> bool:
        """Bind concrete ChatModel provider(s) (and their decorator chain) to ``host_meter``.

        Returns True when every leaf provider is a concrete ChatModel rebound so its
        post-call ``meter.record(...)`` updates ``self.allowance`` and ``self.spend_cap``.
        """
        seen: set[int] = set()
        rebound_any = False
        has_non_concrete_leaf = False

        def _walk(node: Any) -> bool:
            nonlocal rebound_any, has_non_concrete_leaf
            if node is None or id(node) in seen:
                return False
            seen.add(id(node))
            if isinstance(node, ChatModel):
                inner_meter = getattr(node, "meter", None)
                if (
                    host_meter.price is None
                    and inner_meter is not None
                    and getattr(inner_meter, "price", None) is not None
                ):
                    host_meter.price = inner_meter.price
                node.meter = host_meter
                if getattr(node, "runtime_guard", None) is None:
                    node.runtime_guard = self.runtime_guard
                if node.__dict__.get("_connections") is None:
                    node._connections = self.connection_pool
                    node._owns_connections = False
                rebound_any = True
                return True
            providers = getattr(node, "_providers", None)
            if isinstance(providers, tuple) and providers:
                child_hit = False
                for provider in providers:
                    if _walk(provider):
                        child_hit = True
                if child_hit and hasattr(node, "meter"):
                    node.meter = host_meter
                return child_hit
            delegate = getattr(node, "_delegate", None)
            if delegate is not None:
                child_hit = _walk(delegate)
                if child_hit and hasattr(node, "meter"):
                    node.meter = host_meter
                return child_hit
            has_non_concrete_leaf = True
            return False

        _walk(chat)
        return rebound_any and not has_non_concrete_leaf

    def wrap_chat(
        self,
        chat,
        *,
        meter: SpendMeter | None = None,
        session_handoff_keys=frozenset(),
    ):
        """Ensure any ChatPort enforces egress policy and configured spend allowance."""
        policy = self.egress_policy_for(session_handoff_keys)
        existing_policy = getattr(chat, "egress_policy", None)
        existing_keys = frozenset(
            str(k).casefold()
            for k in getattr(getattr(existing_policy, "handoffs", None), "query_keys", ())
        )
        required_keys = frozenset(str(k).casefold() for k in session_handoff_keys)
        needs_egress = (not isinstance(existing_policy, ProviderEgressPolicy)) or not (required_keys <= existing_keys)
        rebound_concrete = False
        if meter is not None:
            rebound_concrete = self._bind_delegate_meter(chat, meter)
        effective_meter = meter if meter is not None else getattr(chat, "meter", None)
        needs_allowance = (
            (self.allowance is not None or self.spend_cap is not None)
            and not rebound_concrete
            and (
                not isinstance(chat, ChatModel)
                or (meter is not None and getattr(chat, "meter", None) is not meter)
            )
        )
        if needs_egress or needs_allowance:
            return ProductionGuardedChat(
                chat,
                egress_policy=policy if needs_egress else existing_policy,
                meter=effective_meter,
            )
        return chat

    def conversation_state(self, session_id: str) -> SQLiteConversationState:
        return SQLiteConversationState(self.conversation_state_path, session_id)

    def prune_conversations(self, *, older_than_ms: int, now_ms: int | None = None) -> int:
        return prune_sqlite_conversations(
            self.conversation_state_path,
            older_than_ms=older_than_ms,
            now_ms=now_ms,
        )

    def guard_turn_execute(
        self,
        execute_fn: Callable[[Any], Any],
        *,
        channel,
        session_id: str,
        is_draining: Callable[[], bool] | None = None,
    ) -> Callable[[Any], Any]:
        """Wrap an executor's `execute` with optional drain check and atomic spend-cap reservation."""
        from ..execution.product import (
            AgentTurnError,
            AgentTurnErrorCode,
            AgentTurnExecution,
            AgentTurnMessage,
            AgentTurnStatus,
        )
        from ..execution.runstate import RunResult

        def guarded_execute(message):
            if is_draining is not None and is_draining():
                raise AgentTurnError(
                    AgentTurnErrorCode.RUNTIME_UNAVAILABLE,
                    _DRAINING_REFUSAL,
                    retryable=True,
                )
            if self.spend_cap is None or not isinstance(message, Mapping):
                return execute_fn(message)
            turn_id = str(message.get("message_id") or "")
            res_id = f"{session_id}:{turn_id or uuid.uuid4().hex}"
            reservation = self.spend_cap.reserve(res_id)
            if not reservation.allowed:
                notice = (
                    _DAILY_CAP_REFUSAL
                    if reservation.reason == "daily_cap_exceeded"
                    else _MONTHLY_CAP_REFUSAL
                )
                channel.publish(
                    "progress",
                    {
                        "state": "task_failed",
                        "message": notice,
                        "error_code": reservation.reason,
                        "retryable": False,
                    },
                    turn_id=turn_id,
                )
                now = time.time()
                run_id = f"cap-{uuid.uuid4().hex[:12]}"
                try:
                    turn_message = AgentTurnMessage.from_wire(dict(message))
                except AgentTurnError:
                    return SimpleNamespace(
                        terminal_reason=reservation.reason,
                        user_answer=notice,
                        status=AgentTurnStatus.REFUSED,
                        message=SimpleNamespace(message_id=turn_id),
                    )
                return AgentTurnExecution(
                    schema_version=1,
                    run_id=run_id,
                    session_id=session_id,
                    message=turn_message,
                    entry_observation_id=None,
                    entry_observation_digest=None,
                    status=AgentTurnStatus.REFUSED,
                    terminal_reason=reservation.reason,
                    user_answer=notice,
                    agent=RunResult(
                        run_id=run_id,
                        task_ref=run_id,
                        arm="production",
                        terminal_reason=reservation.reason,
                        agent_said=notice,
                    ),
                    business_result=None,
                    answer_fallback_used=False,
                    started_at=now,
                    finished_at=now,
                    reason_category="budget",
                )
            try:
                return execute_fn(message)
            finally:
                self.spend_cap.release(res_id)

        return guarded_execute

    def close(self) -> None:
        self.connection_pool.close_all()


__all__ = [
    "ProductionAssembly",
    "ProductionControlsConfig",
    "ProductionGuardedChat",
    "resolve_production_controls_env",
]
