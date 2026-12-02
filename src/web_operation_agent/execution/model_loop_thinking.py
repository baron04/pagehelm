"""Selective recovery thinking, wire-message normalization, and transient provider retries."""
from __future__ import annotations

import os
import random
import time

from ..modeling.provider import ProviderError
from ..modeling.reasoning import ReasoningScenario, scenario_options
from .model_loop_contracts import LoopToolResult


def _selective_thinking_config() -> tuple[bool, int, str, int]:
    """Read server policy bounds for selective lightweight recovery thinking (enabled by default; opt out via false/0/off/no)."""
    raw_enabled = str(os.environ.get("WOA_SELECTIVE_THINKING") or "").strip().lower()
    if not raw_enabled:
        enabled = True
    elif raw_enabled in {"0", "false", "no", "off"}:
        enabled = False
    else:
        enabled = True
    try:
        max_calls = int(str(os.environ.get("WOA_SELECTIVE_THINKING_MAX_CALLS") or "2").strip())
    except ValueError:
        max_calls = 2
    max_calls = max(0, min(4, max_calls))
    raw_effort = str(os.environ.get("WOA_SELECTIVE_THINKING_EFFORT") or "low").strip().lower()
    effort = raw_effort if raw_effort in {"low", "medium", "high"} else "low"
    try:
        max_tokens = int(str(os.environ.get("WOA_SELECTIVE_THINKING_MAX_TOKENS") or "2048").strip())
    except ValueError:
        max_tokens = 2048
    max_tokens = max(256, min(2048, max_tokens))
    return enabled, max_calls, effort, max_tokens


_NON_RECOVERY_ST_ERROR_CODES = frozenset({
    "hub_route_deferred",
    "skill_not_loaded",
    "tool_unavailable",
    "capability_unavailable",
    "permission_denied",
    "application_unavailable",
    "read_only_question",
    "draft_only",
    "dangerous_unconfirmed",
    "unrequested_draft_field",
    "stale_binding",
})

#: Explicit transient provider codes safe to retry with jittered exponential backoff.
#: Post-dispatch unknown transport timeouts (`dispatched=True`) and deadlines are NEVER retried.
MODEL_RETRYABLE_CODES = frozenset({
    "provider_rate_limited",
    "provider_unavailable",
})
MAX_MODEL_RETRIES_PER_CALL = 2
MAX_MODEL_RETRIES_PER_TURN = 3
MODEL_RETRY_MIN_REMAINING_S = 5.0
MODEL_RETRY_BASE_RATE_LIMITED_S = 1.0
MODEL_RETRY_BASE_DEFAULT_S = 0.4
MODEL_RETRY_MAX_BACKOFF_S = 15.0


def _recovery_anchor_text(reason: str) -> str:
    """Ephemeral wire-only user-role boundary inserted before switching into thinking."""
    if reason == "pre_finish_review":
        return (
            "[系统交付核对点] 请根据上述工具退回提示，仅对照已核实的接口或 SQL 真实结果"
            "修正错误口径或数值后再调用 finish；不要改变用户原始请求，也不要无依据外推未查询的数据口径。"
        )
    if reason == "step1_plan":
        return "[系统规划检查点] 请先依据用户原始请求明确目标条件与所需核实的数据维度，再选择最合适的工具。"
    if reason == "recovery":
        return (
            "[系统工具恢复点] 上一步工具调用未成功。请直接根据工具返回的具体报错调整参数或改用其它可行工具，"
            "继续完成用户原始请求；不要降低完成标准，也不要无故改口或重复同一无效调用。"
        )
    if reason == "sibling_disambiguation":
        return (
            "[系统实体核对点] 已发现同账号关联接口返回了有数据的旁路行表（*_sib）。"
            "请先核对用户请求指向的主实体与统计口径，切勿忽略旁路行表直接按主表 0 条结论交卷。"
        )
    if reason == "read_synthesis":
        return (
            "[系统读取核对点] 本轮涉及多张数据表或复杂查询汇总。请先对照接口真实字段单位与量纲、"
            "状态过滤条件及完整分页结果仔细核验后再汇总交付，切勿漏条件或带入未核对的猜测。"
        )
    return "[系统继续检查点] 请依据上述已核实的工具回执继续完成用户原始请求。"


class ModelLoopThinkingMixin:
    """Mixin supplying selective recovery thinking and audited transient provider retries."""

    def _selective_thinking_step1_reason(self, s, prompt: str, turn: dict) -> str:
        """Optional adapter hook returning a step-1 lightweight thinking reason, or ''."""
        return ""

    def _selective_thinking_step_reason(self, s, prompt: str, turn: dict, *, taken: int) -> str:
        """Optional adapter hook returning a post-step-1 lightweight thinking reason, or ''."""
        return ""

    def _is_recoverable_st_failure(self, name: str, result: LoopToolResult) -> bool:
        """Return True only for genuine read/page execution failures worth thinking recovery."""
        code = str(getattr(result, "error_code", "") or "")
        if code in _NON_RECOVERY_ST_ERROR_CODES:
            return False
        if result.kind == "page" and result.state in {"refused", "unverified"}:
            return True
        if result.kind == "read" and result.state == "refused":
            return True
        return False

    def _prepare_thinking_call_options(
        self, s, prompt: str, turn: dict, call_kwargs: dict[str, object],
        *, taken: int, forced_at, stalled_summary: bool,
        step_failed: bool, pre_finish_review: bool,
    ) -> tuple[bool, str, ReasoningScenario]:
        scenario = getattr(self, "reasoning_scenario", None) or (
            ReasoningScenario.COMPLEX_PLAN
            if str(os.environ.get("WOA_REASONING_SCENARIO") or "").strip().lower()
            == ReasoningScenario.COMPLEX_PLAN.value
            else ReasoningScenario.ROUTINE
        )
        st_reason = ""
        effective_thinking = scenario != ReasoningScenario.ROUTINE
        if effective_thinking:
            call_kwargs["options"] = scenario_options(scenario)
            return effective_thinking, st_reason, scenario
        st_enabled, st_max_calls, st_effort, st_max_tokens = _selective_thinking_config()
        since_last = taken - turn.get("_st_last_taken", -99)
        if (
            st_enabled
            and turn.get("_st_used", 0) < st_max_calls
            and since_last >= 1
            and not stalled_summary
            and not (forced_at and taken > forced_at)
        ):
            if taken == 1 and since_last >= 2:
                st_reason = str(self._selective_thinking_step1_reason(s, prompt, turn) or "")
            elif pre_finish_review:
                st_reason = "pre_finish_review"
            elif step_failed:
                if since_last >= 2:
                    st_reason = "recovery"
            else:
                cand_reason = str(self._selective_thinking_step_reason(s, prompt, turn, taken=taken) or "")
                if cand_reason == "sibling_disambiguation" or since_last >= 2:
                    st_reason = cand_reason
            if st_reason:
                effective_thinking = True
                call_kwargs["options"] = scenario_options(
                    ReasoningScenario.SELECTIVE_RECOVERY, effort=st_effort
                )
                call_kwargs["max_tokens"] = st_max_tokens
                turn["_st_used"] = turn.get("_st_used", 0) + 1
                turn["_st_last_taken"] = taken
                s.ledger.append(
                    "selective_thinking_enabled",
                    step=taken,
                    reason=st_reason,
                    effort=st_effort,
                    max_tokens=st_max_tokens,
                    used=turn["_st_used"],
                )
        return effective_thinking, st_reason, scenario

    def _build_wire_messages(
        self, s, *, effective_thinking: bool, st_reason: str, scenario: ReasoningScenario, taken: int
    ) -> list[dict]:
        last_user_idx = max(
            (idx for idx, m in enumerate(self._messages) if m.get("role") == "user"),
            default=-1,
        )
        append_wire_anchor = False
        if effective_thinking:
            needs_anchor = any(
                m.get("role") == "assistant"
                and (not isinstance(m.get("reasoning_content"), str) or not m.get("reasoning_content").strip())
                for m in self._messages[last_user_idx + 1:]
            )
            if needs_anchor:
                append_wire_anchor = True
                s.ledger.append(
                    "selective_thinking_anchor_inserted",
                    step=taken,
                    reason=st_reason or scenario.value,
                )
        wire = [
            {
                k: v
                for k, v in m.items()
                if not k.startswith("_")
                and (effective_thinking or k != "reasoning_content")
                and not (k == "reasoning_content" and (append_wire_anchor or idx < last_user_idx))
            }
            for idx, m in enumerate(self._messages)
        ]
        if append_wire_anchor:
            wire.append({
                "role": "user",
                "content": _recovery_anchor_text(st_reason),
            })
        return wire

    @staticmethod
    def _is_safe_model_retry(exc: ProviderError) -> bool:
        if not getattr(exc, "retryable", False):
            return False
        code = getattr(exc, "code", "")
        if code in MODEL_RETRYABLE_CODES:
            return True
        if code == "provider_transport" and getattr(exc, "dispatched", None) is False:
            return True
        return False

    def _complete_with_transient_retry(
        self, s, wire: list[dict], tools: list[dict], call_kwargs: dict[str, object],
        turn: dict, *, taken: int,
    ) -> dict:
        """Dispatch a model call with audited jittered exponential backoff for safe transient codes."""
        attempt = 0
        while True:
            attempt += 1
            kwargs = dict(call_kwargs)
            kwargs["timeout_s"] = max(1.0, s.budget.remaining())
            try:
                return s.chat.complete_cancellable(wire, tools, s.run_id, **kwargs)
            except ProviderError as exc:
                used = int(turn.get("_provider_retries", 0))
                if (
                    attempt > MAX_MODEL_RETRIES_PER_CALL
                    or used >= MAX_MODEL_RETRIES_PER_TURN
                    or not self._is_safe_model_retry(exc)
                    or (callable(getattr(s, "cancelled", None)) and s.cancelled())
                ):
                    raise
                code = getattr(exc, "code", "provider_error")
                retry_after = getattr(exc, "retry_after_s", None)
                if retry_after is not None:
                    base = float(retry_after)
                else:
                    base_unit = (
                        MODEL_RETRY_BASE_RATE_LIMITED_S
                        if code == "provider_rate_limited"
                        else MODEL_RETRY_BASE_DEFAULT_S
                    )
                    base = base_unit * (2 ** (attempt - 1))
                jitter = random.uniform(0.0, base * 0.25) if base > 0 else 0.0
                backoff_s = min(MODEL_RETRY_MAX_BACKOFF_S, max(0.0, base + jitter))
                remaining = s.budget.remaining()
                if remaining - backoff_s < MODEL_RETRY_MIN_REMAINING_S:
                    raise
                turn["_provider_retries"] = used + 1
                dispatched = bool(getattr(exc, "dispatched", None))
                s.ledger.append(
                    "provider_retry",
                    step=taken,
                    attempt=attempt,
                    provider_error_code=code,
                    provider_request_id=getattr(exc, "request_id", "") or "",
                    dispatched=dispatched,
                    backoff_s=round(backoff_s, 3),
                    accounting_status="usage_unavailable" if dispatched else "not_dispatched",
                )
                if backoff_s > 0:
                    until = time.monotonic() + backoff_s
                    while time.monotonic() < until:
                        if callable(getattr(s, "cancelled", None)) and s.cancelled():
                            raise
                        time.sleep(min(0.05, max(0.0, until - time.monotonic())))
