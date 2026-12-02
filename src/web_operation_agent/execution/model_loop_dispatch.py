"""Tool dispatch, concurrent read batching, and result reduction extracted verbatim from `model_loop.py`."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
import time
from urllib.parse import urlsplit

from ..business.convention_writes import (
    normalize_changes_argument,
    normalize_create_arguments,
    resolve_compiled_write_fallback,
    resolve_write_route_capability,
)
from ..business.draft_steps import DraftStepAdmission
from ..business.errors import (
    BusinessToolAuthenticationError,
    BusinessToolPermissionError,
    BusinessToolRequestError,
    BusinessToolUnavailableError,
)
from ..business.tools.registry import validate_input
from ..goal.data import DataRefused
from ..goal.ports import capabilities_of
from ..schemas import PageObservation
from ..state.identity import PrincipalError
from ..transport.browser import TurnCancelled
from . import answer_check, loop_guard
from .action_admission import (
    ADMITTED_ACTIONS,
    ActionAdmission,
    ActionAdmissionRefused,
    ActionIntent,
    ActionPermit,
    ActionResultPending,
)
from .loop_guard import (
    _ACTION_WORDS,
    _NOT_EXECUTED,
    _TRANSIENT_FAILURES,
    build_handoff_payload,
    format_observation_summary,
    format_receipt_field_details,
    merge_receipt_form_outcomes,
)
from .model_loop_contracts import AnswerTarget, DeliveryFeedback, LoopToolResult, PageActionOutcome
from .model_sources import SOURCE_NAMES
from dataclasses import dataclass
from .product import page_observation_failure


def _normalize_compiled_inputs(op_name: str, raw: object) -> object:
    if op_name == "update_record":
        return normalize_changes_argument(raw)
    if op_name == "create_record":
        return normalize_create_arguments(raw)
    return raw


WRITE_TOOLS = [{"type": "function", "function": {"name": name, "description": description,
    "parameters": {"type": "object", "properties": properties, "required": list(properties),
                   "additionalProperties": False}}} for name, description, properties in (
    ("load_skill", "加载当前 actor 可用的已安装 Skill 及其操作。", {"skill": {"type": "string", "maxLength": 200}}),
    ("read_skill_resource", "读取已加载 Skill 的有界参考资料。", {"skill": {"type": "string", "maxLength": 200},
                                                           "path": {"type": "string", "maxLength": 300}}))]


def _safe_identity_error_reason(exc: BaseException) -> str:
    """Map typed identity/permission exceptions to bounded static telemetry codes."""
    msg = str(exc)
    if isinstance(exc, BusinessToolAuthenticationError) or "sign-in expired" in msg:
        return "auth_expired"
    if isinstance(exc, BusinessToolPermissionError):
        return "permission_denied"
    if "operation context has expired" in msg:
        return "operation_expired"
    if "principal context has expired" in msg:
        return "principal_expired"
    if "not active yet" in msg:
        return "principal_not_active"
    if "lacks the required operation scope" in msg:
        return "scope_missing"
    if "another application" in msg:
        return "application_mismatch"
    if "contained by its principal" in msg:
        return "operation_bounds"
    return "other"


class ModelLoopDispatchMixin:
    """Mixin supplying tool dispatch, concurrent read batching, and tool result application."""

    def _tool(self, s, name, args, turn):
        if name == "request_submit" and self._submit_offered(turn):
            self._note(s, stage="tool", tool="request_submit", mutation=True)
            return self._request_submit(s, args, turn)
        writes = turn.get("writes")
        if writes is not None:
            if name == "load_skill":
                skill_arg = str(args.get("skill") or "")
                self._note(s, stage="tool", tool="load_skill", arguments={"skill": skill_arg})
                precheck = self._precheck_load_skill(s, writes, skill_arg, turn)
                if precheck is not None:
                    return precheck
                text = self._load_skill(s, writes, skill_arg, turn)
                loaded = self._skill_id(writes, skill_arg) in turn["skills"]
                if not loaded:
                    resolver = getattr(getattr(self, "profile", None), "resolve_unknown_skill", None)
                    if callable(resolver):
                        resolved = resolver(skill_arg, s, turn)
                        if resolved:
                            return LoopToolResult(resolved, kind="metadata", state="completed")
                return LoopToolResult(text, kind="metadata", state="completed" if loaded else "unavailable")
            if name == "read_skill_resource":
                self._note(s, stage="tool", tool="load_skill", arguments={"skill": args["skill"]})
                return LoopToolResult(self._skill_resource(s, writes, args), kind="read")
            if name == "propose_operation" and self.direct_skill_operations:
                op_name = str(args.get("operation") or "").strip()
                raw_inputs = args.get("inputs")
                op_inputs = _normalize_compiled_inputs(op_name, raw_inputs)
                self._note(s, stage="tool", tool=op_name, mutation=True)
                return self._propose(s, writes, op_name, op_inputs, turn)
            if any(d.name == name for d in writes.definitions()):
                op_inputs = _normalize_compiled_inputs(name, args)
                self._note(s, stage="tool", tool=name, mutation=True)
                return self._propose(s, writes, name, op_inputs, turn)
        procedure = next((p for p in self.profile.procedures if p.schema["function"]["name"] == name), None)
        if procedure is None:
            return LoopToolResult("当前应用没有提供这个工具。", state="unavailable", error_code="tool_unavailable")
        context = self._procedure_context(s, name, page_actions=procedure.kind == "page",
                                          turn=turn)
        context.operation.require_live(application_id=self.application.descriptor.application_id,
                                       required_scope=procedure.scope)
        required = procedure.required_capabilities | (procedure.requirements(args, context.obs)
                                                       if procedure.requirements else frozenset())
        if not required <= capabilities_of(self.goal_port):
            return LoopToolResult("当前应用没有提供这个能力：" + ", ".join(sorted(required - capabilities_of(self.goal_port))),
                                  state="unavailable", error_code="capability_unavailable")
        context.page.checkpoint()
        before = s.obs
        if self.native_submit is not None and before is not None:
            business = next((e for e in before.elements
                             if e.attrs.get("form_scope")
                             and e.attrs.get("page_control") != "query"), None)
            if business is not None:
                self.capture_form_baseline(s, turn, business)
        with s.receipt.stage("business" if procedure.kind == "read" else "ui"):
            result = procedure.handler.execute(args, context=context)
        context.page.checkpoint()
        if (self.native_submit is not None and before is not None
                and isinstance(result, LoopToolResult) and result.entered):
            self.note_entries(s, turn, result.entered, before,
                              receipts=tuple(getattr(self, "_tool_receipts", ())))
        if isinstance(result, LoopToolResult):
            turn["touched"].extend(result.entered)
            turn["trace"].extend(result.trace)
            if result.read_summary:
                turn["reads"].append(result.read_summary)
            if result.marked:
                turn["marked"] = result.marked
        return result

    @staticmethod
    def _element(s, index):
        if s.obs is None:
            return None
        return next((e for e in s.obs.elements if e.ref == "e" + str(index)), None)

    def _completion_conflict(self, observation, answer):
        return self.profile.completion_conflict(observation, answer)

    @staticmethod
    def _query_line(s):
        return urlsplit(s.obs.url).path if s.obs is not None else ""

    def _verify(self, s, prompt, answer, turn):
        return answer_check.verify_completion(self, s, prompt, answer, turn)

    @staticmethod
    def _action_target(observation, arguments):
        return loop_guard.action_target(observation, arguments)

    def _dispatch(self, s, action, args, **kwargs):
        if kwargs.pop("admitted", False):
            raise ValueError("model procedures cannot grant their own action admission")
        def finish(receipt=None, *, state="refused", code="", observations=()):
            dispatch = ("acknowledged" if receipt is not None else
                        "uncertain" if state == "unverified" else "not_dispatched")
            self._page_action_outcome = PageActionOutcome(state, dispatch, code,
                json.dumps(receipt.to_json(include_diagnostics=False), ensure_ascii=False) if receipt is not None else "",
                tuple(json.dumps(obs.to_json(), ensure_ascii=False) for obs in observations))
            return receipt
        if s.terminal_reason:
            return finish(code=s.terminal_reason)
        kept = self._kept_handoff(s, action, args)
        if kept is not None:
            # The handoff is on the page and the page has not changed: asking for it again
            # touches nothing, so a retry or a re-check cannot take it down.
            s.ledger.append("handoff_kept", tool=action, command_id=kept.command_id)
            return finish(kept, state="completed", observations=(s.obs,))
        admitted = None
        if action in ADMITTED_ACTIONS:
            target = self._action_target(s.obs, args)
            policy = self.config.action_policy
            draft_steps = self.profile.draft_steps
            if policy is None and draft_steps is None:
                s.ledger.append("model_action_refused", tool=action, error_code="unreviewed", target=target)
                return finish(code="unreviewed")
            if getattr(self, "_admission_turn", None) != s.run_id:
                self._admission_turn = s.run_id
                self._admission = (ActionAdmission(policy, self.application.descriptor.application_id)
                                   if policy is not None else None)
                self._draft_admission = (DraftStepAdmission(draft_steps, self.application.descriptor.application_id)
                                         if draft_steps is not None else None)
                self._verified_action_commands = {}
            def checkpoint():
                if s.cancelled():
                    from ..transport.browser import TurnCancelled
                    raise TurnCancelled("the person stopped this page action")
                s.budget.check()
            checkpoint()
            before = s.obs
            with s.receipt.stage("action_approval"):
                reason, detail = s.approvals.confirm_operation(s.step + 1, before, action=action,
                                                              url=str(args.get("url") or ""))
            if reason:
                s.terminal_reason, s.detail = reason, detail
                return finish(code=reason)
            checkpoint()
            latest = self.channel.latest_observation_envelope
            if latest is not None and latest.observation.content_digest != before.content_digest:
                s.obs = latest.observation
                s.ledger.append("model_action_refused", tool=action, error_code="stale_binding", target=target)
                return finish(code="stale_binding")
            context = s.approvals.context(s.step + 1, action,
                                         hold_ms=s.approvals.operation_hold_ms)
            try:
                with s.receipt.stage("action_admission"):
                    offered = ActionIntent.create(action, args, s.obs, context)
                    admission = (self._draft_admission if draft_steps is not None and draft_steps.handles(offered)
                                 else self._admission)
                    if admission is None:
                        raise ActionAdmissionRefused("unreviewed")
                    intent, permit = admission.prepare(action, args, s.obs,
                        context=context, checkpoint=checkpoint)
                    admission.consume(intent, permit, s.obs, context=context, checkpoint=checkpoint)
                admitted = (admission, intent, permit, context, checkpoint)
                admitted_policy = admission.policy if isinstance(admission, ActionAdmission) else admission.port
                s.ledger.append("action_effect_consumed", tool=action,
                    binding_digest=intent.binding_digest,
                    effect=permit.effect.value if isinstance(permit, ActionPermit) else "transient_draft",
                    review_digest=hashlib.sha256(permit.review.encode()).hexdigest(), dispatched=False,
                    policy_module=type(admitted_policy).__module__, policy_type=type(admitted_policy).__qualname__,
                    target=target)
            except ActionAdmissionRefused as exc:
                s.ledger.append("model_action_refused", tool=action, error_code=exc.code, target=target,
                                source_route=s.obs.page_route or "", source_state=s.obs.render_state)
                return finish(code=exc.code)
        command = dict(args)
        if admitted is not None and "ref" in command:
            command["epoch"] = admitted[1].observation.epoch
        with s.receipt.stage("action_dispatch"):
            receipt = self._ensure_harness().dispatch_browser(
                s,
                action,
                command,
                admitted=admitted is not None and action == "click",
                **kwargs,
            )
        state, code, observations = "unavailable", s.terminal_reason or "action_unavailable", []
        if receipt is not None:
            if not hasattr(self, "_tool_receipts"):
                self._tool_receipts = []
            self._tool_receipts.append(receipt)
            if receipt.observation is not None and (
                getattr(s, "obs", None) is None or receipt.observation.epoch > s.obs.epoch
            ):
                s.obs = receipt.observation
            state, code = ("completed", "") if receipt.ok else ("unverified", receipt.error_code or "runtime_error")
            observations.append(s.obs)
        elif s.terminal_reason == "transport_error":
            state = "unverified"
            self._uncertain_page_dispatch = True
        if admitted is not None and receipt is not None:
            admission, intent, permit, context, checkpoint = admitted
            settlement = None
            try:
                if receipt.error_code == "stale_observation":
                    # The Runtime refused this command before dispatch. A page may
                    # have changed while its dialog loaded; verification of an
                    # effect that never ran must not end the whole draft turn.
                    s.ledger.append("action_effect_no_effect", tool=action,
                        command_id=receipt.command_id, binding_digest=intent.binding_digest,
                        observation_epoch=s.obs.epoch, submitted=False, persisted=False)
                    return finish(receipt, state="unverified", code="stale_observation",
                                  observations=observations)
                if isinstance(admission, DraftStepAdmission) and receipt.error_code == "option_unavailable":
                    with s.receipt.stage("action_verification"):
                        admission.verify_no_effect(intent, permit, receipt, context=context, checkpoint=checkpoint)
                    state, code = "refused", "option_unavailable"
                    s.ledger.append("action_effect_no_effect", tool=action,
                        command_id=receipt.command_id, binding_digest=intent.binding_digest,
                        observation_epoch=s.obs.epoch, submitted=False, persisted=False)
                    return finish(receipt, state=state, code=code, observations=observations)
                for attempt in range(4):
                    try:
                        with s.receipt.stage("action_verification"):
                            admission.verify(intent, permit, receipt, context=context,
                                checkpoint=checkpoint, settlement=settlement)
                        s.ledger.append("action_effect_verified", tool=action,
                            command_id=receipt.command_id, binding_digest=intent.binding_digest,
                            observation_epoch=s.obs.epoch, submitted=False, persisted=False,
                            effect=permit.effect.value if isinstance(permit, ActionPermit) else "transient_draft")
                        # The effect may settle after its dispatch receipt. Keep the
                        # snapshot actually accepted by the application, by value.
                        self._verified_action_commands[receipt.command_id] = json.dumps(s.obs.to_json())
                        break
                    except ActionResultPending:
                        if attempt == 3:
                            raise ActionAdmissionRefused("unverified")
                        for refresh in range(2):
                            checkpoint()
                            settlement = self._dispatch(s, "wait_for", {"ms": 150})
                            if settlement is None:
                                raise ActionAdmissionRefused("unverified")
                            observations.append(s.obs)
                            if settlement.error_code != "stale_observation":
                                break
                            # This wait was refused before dispatch and delivered a
                            # fresh page. Rebase only the next wait; the original
                            # effect is never replayed or proved by this refusal.
                        else:
                            raise ActionAdmissionRefused("unverified")
            except ActionAdmissionRefused as exc:
                state, code = "unverified", exc.code
                s.ledger.append("model_action_unverified", tool=action, error_code=exc.code,
                                command_id=receipt.command_id, repeated=False, target=target)
                continue_draft = (isinstance(admission, DraftStepAdmission)
                    and admission.may_continue_unverified(intent, permit, receipt,
                        context=context, checkpoint=checkpoint, settlement=settlement))
                if continue_draft:
                    s.ledger.append("model_draft_unverified_continuing", tool=action,
                                    command_id=receipt.command_id, target=target)
                elif isinstance(admission, DraftStepAdmission):
                    s.terminal_reason, s.detail = "agent_refused", "acknowledged draft step could not be verified"
        self._hold_handoff(s, action, args, receipt)
        return finish(receipt, state=state, code=code, observations=observations)

    def _hold_handoff(self, s, action, args, receipt):
        loop_guard.hold_handoff(self, s, action, args, receipt)

    def _kept_handoff(self, s, action, args):
        return loop_guard.kept_handoff(self, s, action, args)

    def _invoke_tool(self, s, name, args, turn):
        prepared_read = turn.pop("_prepared_concurrent_read", None) if hasattr(turn, "pop") else None
        if prepared_read is not None:
            ok, payload = prepared_read
            if not ok:
                raise payload
            return self._concurrent_read_commit(s, name, args, payload, turn)
        profile = getattr(self, "profile", None)
        deferred = getattr(profile, "deferred_dom_tools", frozenset()) if profile is not None else frozenset()
        if (
            deferred
            and name in deferred
            and self._defer_dom_tools(turn, getattr(s, "obs", None))
        ):
            return LoopToolResult(
                "当前在门户导航页，暂未启用页内低层控件操作；请先通过导航打开目标页面，或直接使用业务读写工具。",
                kind="read",
                state="refused",
                error_code="hub_route_deferred",
            )
        writes = turn.get("writes")
        if name == "propose_operation" and self.direct_skill_operations and writes is not None:
            op_name = args.get("operation")
            op_inputs = args.get("inputs")
            if not isinstance(op_name, str) or not op_name.strip() or not isinstance(op_inputs, dict) or set(args) - {"operation", "inputs"}:
                return LoopToolResult("工具参数有误：propose_operation 需要字符串 operation 与对象 inputs。",
                                      kind="write", state="refused", error_code="invalid_arguments")
            op_name = op_name.strip()
            owned = writes.owner_for_operation(op_name)
            if owned is None:
                cap = resolve_write_route_capability(self.goal_port)
                entity, compiled_tools = resolve_compiled_write_fallback(
                    op_name,
                    op_inputs,
                    writes.available_definitions(),
                    goal_port=self.goal_port,
                )
                return LoopToolResult(
                    cap.unavailable_operation_message(
                        op_name,
                        entity=entity,
                        compiled_tools=compiled_tools,
                    ),
                    kind="write", state="unavailable", error_code="tool_unavailable")
            skill, definition = owned
            if skill.skill_id not in writes.loaded_ids:
                writes.load(skill.skill_id, step=s.step)
                turn["skills"].add(skill.skill_id)
            op_inputs = _normalize_compiled_inputs(op_name, op_inputs)
            precheck = self._precheck_propose(s, writes, op_name, op_inputs, turn)
            if precheck is not None:
                return precheck
            op_schema = definition.schema["function"]["parameters"]
            try:
                validate_input(op_schema, op_inputs)
            except BusinessToolRequestError as exc:
                return LoopToolResult(
                    f"操作 {op_name} 参数有误：{exc}\n该操作完整参数定义：{json.dumps(op_schema, ensure_ascii=False)}",
                    kind="write", state="refused", error_code="invalid_arguments")
            args = {"operation": op_name, "inputs": op_inputs}
        else:
            schema = next((item["function"]["parameters"] for item in self._tools(turn)
                           if item["function"]["name"] == name), None)
            if schema is None and writes is not None and self.direct_skill_operations:
                schema = next((item["function"]["parameters"] for item in WRITE_TOOLS
                               if item["function"]["name"] == name), None)
            if schema is None:
                owned = writes.owner_for_operation(name) if writes is not None else None
                if owned is not None and self.direct_skill_operations:
                    skill, definition = owned
                    if skill.skill_id not in writes.loaded_ids:
                        writes.load(skill.skill_id, step=s.step)
                        turn["skills"].add(skill.skill_id)
                    schema = definition.schema["function"]["parameters"]
                elif owned is not None:
                    owner = owned[0].name
                    return LoopToolResult(f'这个操作所属的 Skill 本轮还没有加载：先 load_skill("{owner}")，再调用它。',
                                          kind="write", state="refused", error_code="skill_not_loaded")
                else:
                    return LoopToolResult("当前应用没有提供这个工具。", state="unavailable",
                                          error_code="tool_unavailable")
            args = _normalize_compiled_inputs(name, args)
            if writes is not None and writes.owner_for_operation(name) is not None:
                precheck = self._precheck_propose(s, writes, name, args, turn)
                if precheck is not None:
                    return precheck
            try:
                validate_input(schema, args)
            except BusinessToolRequestError as exc:
                # This validator reports installed schema paths and bounds, never supplied
                # values or unexpected keys. Give the Agent the exact structural correction.
                return LoopToolResult("工具参数有误：" + str(exc), state="refused", error_code="invalid_arguments")
        if name in SOURCE_NAMES and turn.get("sources") is not None:
            context = s.approvals.context(s.step, name)
            context.require_live(application_id=self.application.descriptor.application_id)
            s.budget.check()
            with s.receipt.stage("source"):
                result = turn["sources"].execute(name, args)
            s.budget.check()
            context.require_live(application_id=self.application.descriptor.application_id)
            return result
        offline = s.obs is None
        unavailable = self._bind_page(s, turn)
        if unavailable is not None:
            return unavailable
        if offline and (name in {"click", "input", "select", "highlight"}
                        or name == "scroll" and args.get("index") is not None):
            return LoopToolResult("已绑定真实页面；请先读取返回的观察，再选择控件编号。", state="refused",
                                  error_code="stale_binding")
        turn["runtime_used"] = True
        result = self._tool(s, name, args, turn)
        found = turn.pop("prepared_knowledge", "")
        return replace(result, feedback=found + "\n" + result.feedback) if found else result

    def _completion_proved(self, s, name, args, result=None, *, target=None):
        return loop_guard.completion_proved(self, s, name, args, result, target=target)

    @staticmethod
    def _page_fingerprint(observation):
        return loop_guard.page_fingerprint(observation)

    @staticmethod
    def _target_name(element):
        return loop_guard.target_name(element)

    @staticmethod
    def _failure_base(name, arguments, target):
        return loop_guard.failure_base(name, arguments, target)

    def _forget_old_observations(self) -> None:
        loop_guard.forget_old_observations(self._messages, api_history_chars=self.api_history_chars)

    @staticmethod
    def _program_summary(content):
        return loop_guard.program_summary(content)

    def _route_kind_for(self, name: str, result: LoopToolResult | None = None) -> str:
        """Application-neutral route category for ARC-08 telemetry."""
        if name == "finish":
            return "finish"
        if name in SOURCE_NAMES:
            return "source"
        if result is not None and result.kind:
            return result.kind
        return self._procedure_kind(name) or "tool"

    def _supports_concurrent_read(self, name: str, turn) -> bool:
        """Return True when `name` can prepare pure reads across worker threads."""
        if (name in SOURCE_NAMES
                or name in {"finish", "request_submit", "load_skill", "read_skill_resource", "propose_operation"}):
            return False
        writes = turn.get("writes")
        if writes is not None and any(d.name == name for d in writes.definitions()):
            return False
        procedures = getattr(getattr(self, "profile", None), "procedures", ())
        procedure = next((p for p in procedures if p.schema["function"]["name"] == name), None)
        if procedure is None or procedure.kind not in {"read", "metadata"}:
            return False
        return (
            callable(getattr(procedure.handler, "prepare_read", None))
            and callable(getattr(procedure.handler, "commit_read", None))
        )

    def _concurrent_read_prepare(self, s, name: str, args: dict, turn):
        """Return a thread-safe pure-read prepare callable, or None to run sequentially."""
        procedures = getattr(getattr(self, "profile", None), "procedures", ())
        procedure = next((p for p in procedures if p.schema["function"]["name"] == name), None)
        if procedure is None or procedure.kind not in {"read", "metadata"}:
            return None
        prepare_fn = getattr(procedure.handler, "prepare_read", None)
        commit_fn = getattr(procedure.handler, "commit_read", None)
        if not callable(prepare_fn) or not callable(commit_fn):
            return None
        schema = procedure.schema["function"]["parameters"]
        try:
            validate_input(schema, args)
        except BusinessToolRequestError:
            return None
        context = self._procedure_context(s, name, page_actions=False, turn=turn)
        required = procedure.required_capabilities | (
            procedure.requirements(args, context.obs) if procedure.requirements else frozenset()
        )
        if not required <= capabilities_of(self.goal_port):
            return None
        context.page.checkpoint()
        obs_snapshot = PageObservation.from_json(s.obs.to_json()) if s.obs is not None else None
        op_context = context.operation
        args_copy = json.loads(json.dumps(args, ensure_ascii=False))
        return lambda: prepare_fn(args_copy, observation=obs_snapshot, operation=op_context)

    def _concurrent_read_commit(self, s, name: str, args: dict, prepared, turn) -> LoopToolResult:
        """Commit one prepared pure-read result sequentially on the main thread."""
        procedures = getattr(getattr(self, "profile", None), "procedures", ())
        procedure = next((p for p in procedures if p.schema["function"]["name"] == name), None)
        if procedure is None:
            return LoopToolResult("当前应用没有提供这个工具。", state="unavailable", error_code="tool_unavailable")
        context = self._procedure_context(s, name, page_actions=False, turn=turn)
        context.operation.require_live(
            application_id=self.application.descriptor.application_id,
            required_scope=procedure.scope,
        )
        context.page.checkpoint()
        receipt_obj = getattr(s, "receipt", None)
        stage_name = "business" if procedure.kind == "read" else "ui"
        stage_ctx = receipt_obj.stage(stage_name) if receipt_obj is not None else nullcontext()
        with stage_ctx:
            result = procedure.handler.commit_read(prepared, args, context=context)
        context.page.checkpoint()
        found = turn.pop("prepared_knowledge", "")
        if isinstance(result, LoopToolResult):
            turn["touched"].extend(result.entered)
            turn["trace"].extend(result.trace)
            if result.read_summary:
                turn["reads"].append(result.read_summary)
            if result.marked:
                turn["marked"] = result.marked
            if found:
                result = replace(result, feedback=found + "\n" + result.feedback)
        return result

    def _run_tool_safely(self, s, runner) -> LoopToolResult:
        try:
            result = runner()
        except (PrincipalError, BusinessToolPermissionError, BusinessToolAuthenticationError) as exc:
            s.ledger.append(
                "tool_identity_error",
                error_type=type(exc).__name__,
                reason=_safe_identity_error_reason(exc),
            )
            s.terminal_reason = "permission_denied"
            result = LoopToolResult("当前账号的身份或权限已失效。", state="refused",
                                    error_code="permission_denied", terminal_reason="permission_denied")
        except DataRefused as exc:
            if exc.permission_denied:
                result = LoopToolResult("当前账号没有读取这项数据的权限。", kind="read", state="refused",
                                        error_code="permission_denied", terminal_reason="permission_denied")
            else:
                result = LoopToolResult("应用读取未能完成。", kind="read", state="unavailable",
                                        error_code="application_unavailable")
        except BusinessToolUnavailableError:
            result = LoopToolResult("应用读取未能完成。", kind="read", state="unavailable",
                                    error_code="application_unavailable")
        except (ValueError, TypeError, BusinessToolRequestError):
            result = LoopToolResult("工具参数有误，请核对工具的参数说明。", state="refused",
                                    error_code="invalid_arguments")
        if not isinstance(result, LoopToolResult):
            raise TypeError("model loop tools must return LoopToolResult")
        return result

    def _apply_tool_result(
        self,
        s,
        prompt: str,
        turn,
        call: dict,
        name: str,
        args: dict,
        target,
        failure_base,
        call_key,
        taken: int,
        calls: list,
        position: int,
        result: LoopToolResult,
        elapsed_s: float,
        *,
        before: str,
        before_epoch,
        finish,
        changed_page: bool,
        unwritten: bool,
        unseen: str,
        observation_delivered: bool,
        read_observation_available: bool,
        observe_suppressed: bool = False,
    ):
        harness = self._ensure_harness()
        trace = getattr(self, "_trace", None)
        receipts = tuple(self._tool_receipts)
        if result.kind in {"read", "metadata"} and result.state == "completed":
            turn["read_sequence"] = turn.get("read_sequence", 0) + 1
            ref = f"read#{turn['read_sequence']}"
            if result.answer_targets:
                turn.setdefault("issued_targets", []).extend(
                    BoundAnswerTarget(ref, item) for item in result.answer_targets)
        if result.kind == "page":
            # Dispatch is a transport fact, including earlier steps of a
            # partially completed procedure; application prose cannot reset it.
            dispatched = any(r.action not in {"observe", "wait_for", "form_model"}
                             for r in self._tool_receipts)
            result = replace(result, dispatch="acknowledged" if dispatched else
                             "uncertain" if self._uncertain_page_dispatch else "not_dispatched")
            if result.state != "completed" and result.error_code:
                failures = turn.setdefault("page_failures", 0) + 1
                turn["page_failures"] = failures
                if failures >= 6 and "forced_summary_at" not in turn:
                    turn["forced_summary_at"] = taken
                    turn["forced_summary_kind"] = "page"
                if failure_base is not None:
                    counts = turn.setdefault("failure_counts", {})
                    failure = failure_base, result.error_code
                    counts[failure] = counts.get(failure, 0) + 1
                    if counts[failure] >= 2:
                        turn.setdefault("blocked_failures", set()).add(failure_base)
        text = result.feedback
        if (call_key is not None and result.state != "completed" and result.error_code
                and result.error_code not in _TRANSIENT_FAILURES):
            turn["failed_reads"][call_key] = result.error_code
        if (turn.get("read_only") and result.kind == "page" and result.state != "completed"
                and result.dispatch == "not_dispatched" and result.error_code in _NOT_EXECUTED):
            item = (_ACTION_WORDS.get(name, name), self._action_label(name, args, target), result.error_code)
            if item not in turn.setdefault("not_executed", []):
                turn["not_executed"].append(item)
        if result.query_answer is not None:
            sequence = turn["query_answer_sequence"] = turn.get("query_answer_sequence", 0) + 1
            reference = f"read-{sequence}"
            answers = turn.setdefault("query_answers", {})
            answers[reference] = result.query_answer
            sources = turn.setdefault("query_answer_sources", {})
            sources[reference] = result.read_key
            while len(answers) > 4:
                expired = next(iter(answers))
                del answers[expired]
                sources.pop(expired, None)
            text += (f"\n本轮读取交付引用 read_answer={reference}，"
                     f"记录 {len(result.query_answer.records)} 条，完整={result.query_answer.complete}。"
                     "用finish(status=done, answer=空字符串, read_answer=此引用)交付程序结果，"
                     "无需重新抄写；未完整读取或预算不足时不能报完成。"
                     "此引用只覆盖这份结果；用户另要页面或其它内容时仍须完成，不能漏项称完成。")
        if getattr(result, "structured_table", None) is not None:
            table_ref = result.read_key or f"table-{len(turn.get('finish_tables', {})) + 1}"
            turn.setdefault("finish_tables", {})[table_ref] = result.structured_table
            text += f"\n本轮表格交付引用 table_ref={table_ref}（总行数 {result.structured_table['total_rows']}），可在 finish(status=done, table_ref={table_ref}) 中直出完整表格。"
        if getattr(result, "input_options", ()):
            turn["pending_tool_input_options"] = [dict(opt) for opt in result.input_options]
        if result.state == "completed" and result.read_count is not None:
            empty = turn.setdefault("empty_reads", {})
            if result.read_count:
                empty.pop(result.read_key, None)
            else:
                attempts = empty[result.read_key] = empty.get(result.read_key, 0) + 1
                if attempts == 2:
                    text += ("\n同一数据来源已连续两次返回空列表。检查筛选条件；此前若有较宽查询"
                             "读到记录，应根据那些记录判断，或用较宽查询和 fields 一次读全所需列。")
                if attempts >= 4 and "forced_summary_at" not in turn:
                    turn["forced_summary_at"] = taken
                    turn["forced_summary_kind"] = "read"
                    text += "\n连续四次空读，停止尝试这个数据来源；下一步只汇总已核实的事实。"
        if result.error_code:
            turn.setdefault("tool_error_codes", []).append(str(result.error_code))
            text += f"\nstate={result.state}; dispatch={result.dispatch}; error_code={result.error_code}"
        if self._is_recoverable_st_failure(name, result):
            turn["_st_step_failed"] = True
        outcomes_bucket = turn.setdefault("form_field_outcomes", {})
        for r in receipts:
            merge_receipt_form_outcomes(outcomes_bucket, r)
            field_details = format_receipt_field_details(r)
            if field_details:
                text += "\n" + field_details
        settled_receipts = [
            r for r in receipts
            if r.action in {"click", "select", "goto"} and r.ok and r.observation is not None
        ]
        if settled_receipts:
            latest_settled = settled_receipts[-1]
            if getattr(s, "obs", None) is None or latest_settled.observation.epoch > s.obs.epoch:
                s.obs = latest_settled.observation
            turn["settled_action_observation"] = {
                "action": latest_settled.action,
                "epoch": s.obs.epoch,
                "fingerprint": self._page_fingerprint(s.obs),
                "summary": getattr(latest_settled, "observation_summary", None),
            }
            summary_text = format_observation_summary(getattr(latest_settled, "observation_summary", None))
            if summary_text:
                text += f"\n页面变化摘要：{summary_text}"
        elif result.kind == "page" and not observe_suppressed:
            turn.pop("settled_action_observation", None)
        confirmed = result.state == "completed" and self._completion_proved(s, name, args, result, target=target)
        if result.review_completion:
            turn["review_completion"] = True
        if result.terminal_reason:
            s.terminal_reason = s.terminal_reason or result.terminal_reason
        has_observation = observe_suppressed or any(r.observation is not None for r in receipts)
        has_page_action = any(r.action not in {"observe", "wait_for", "form_model"} for r in receipts)
        if has_page_action:
            turn.pop("handoff", None)
        handoff = next((r for r in receipts if r.action == "handoff_form"
                        and r.command_id == result.completion_command), None)
        if confirmed and handoff is not None and result.marked:
            turn["handoff"] = (self._page_fingerprint(s.obs), result.marked)
            handoff_payload = build_handoff_payload(
                turn.get("form_field_outcomes"),
                observation=s.obs,
                fallback_entered=turn.get("touched", ()),
            )
            if handoff_payload is not None and hasattr(s, "handoff_payload"):
                s.handoff_payload = handoff_payload
        written_count = len(turn.get("written") or ())
        if (confirmed and handoff is not None and result.marked) or written_count > turn.get("_goto_written_count", 0):
            turn["_goto_written_count"] = written_count
            turn.pop("goto_route_counts", None)
        if has_observation:
            read_observation_available = True
            if has_page_action:
                observation_delivered = (self._page_fingerprint(s.obs) == before)
        if not has_observation and not s.terminal_reason and s.obs is not None:
            can_reuse = (result.kind in {"metadata", "read"}
                         and read_observation_available and not has_page_action)
            if not can_reuse:
                fresh = self._dispatch(s, "observe", {})
                if fresh is None or not fresh.ok or fresh.observation is None:
                    code = (fresh.error_code or "observation_missing") if fresh is not None else "receipt_missing"
                    s.ledger.append("page_observation_failed", error_code=code)
                    if not s.terminal_reason:
                        s.terminal_reason = "page_observation_failed"
                        s.detail = code
                else:
                    read_observation_available = True
        changed = before_epoch != (s.obs.epoch if s.obs is not None else None)
        if s.obs is not None:
            turn["obs"] = s.obs
        s.ledger.append("model_loop_result", tool=name, kind=result.kind,
                        state=result.state, dispatch=result.dispatch,
                        error_code=result.error_code, terminal_reason=result.terminal_reason)
        s.ledger.append("slim_tool", step=s.step, tool=name, changed=changed,
                        ok=result.state == "completed")
        harness.note_first_route(s, self._route_kind_for(name, result), trace=trace)
        harness.record_tool_timing(
            s,
            step=s.step,
            tool=name,
            seconds=elapsed_s,
            ok=result.state == "completed",
            error_code=result.error_code,
            trace=trace,
        )
        turn["trace"].append(f"{name}{'[' + self._target_name(target) + ']' if target is not None else ''}"
                             f"({json.dumps(args, ensure_ascii=False)[:120]})"
                             + (f" 页面随后: {self._query_line(s)}" if changed and name != "observe" else ""))
        changed_page = changed_page or (changed and name != "observe")
        unwritten = unwritten or (result.kind == "write" and result.state != "completed")
        text = self._tool_feedback(s, turn, name, result, text)
        answer = str(args.get("answer") or "").strip() if (name in ("goto", "highlight", "click")
                    or result.completion_command) else ""
        if answer:
            rest = {(c.get("function") or {}).get("name") for c in calls[position + 1:]}
            hidden = self._completion_conflict(s.obs, answer)
            if not self.program_read_delivery and turn.get("read_tables_used"):
                has_items = "items" in self._finish_tool(turn)["function"]["parameters"].get("properties", ())
                text += (
                    " 此处的 answer 未交付；请先看本次回执，再用 finish 逐项交付。"
                    if has_items else " 此处的 answer 未交付；请先看本次结果，再用 finish 交付。"
                )
            elif turn.get("query_answers"):
                text += (" 这一步带的answer没有用上：本轮已有服务端读取交付。页面操作回执返回后，"
                         "用finish选择完整read_answer；不能通过页面答复省略或改抄这份结果。")
            elif confirmed and not (unseen or unwritten) and rest <= {"finish"} and not hidden:
                proposed = {"status": "done", "answer": answer}
                feedback = self._finish_feedback(s, turn, proposed)
                if feedback:
                    finish = self._delivery_correction(s, turn, proposed, feedback)
                    message = feedback.message if isinstance(feedback, DeliveryFeedback) else feedback
                    text += " 这一步带的 answer 未交付：" + message
                else:
                    turn.pop("pending_delivery", None)
                    finish = self._closing(s, turn, proposed)
            elif hidden:
                unseen = unseen or name
                text += (f" 这一步带的 answer 没有用上：“{hidden[0]}”页签现在没有选中，"
                         "先切到它，再结束。")
            else:
                text += " 这一步带的 answer 没有用上，本轮还没有结束。"
        if not confirmed:
            unseen = unseen or name
        entry = {"role": "tool", "tool_call_id": call.get("id"), "content": text,
                 "_tool_feedback": text}
        if result.kind == "read":
            entry["_api"] = True
        if not s.terminal_reason:
            if observation_delivered and result.kind in {"metadata", "read"}:
                entry["content"] = text + "\n" + self._page_reference(s)
            else:
                entry["content"] = text + "\n" + self._page(s, turn)
                entry["_observation"] = True
                observation_delivered = True
        self._messages.append(entry)
        turn.setdefault("tool_texts", []).append(entry["content"])
        self._remember_observation(s, turn, entry)
        terminal_exit = None
        if s.terminal_reason:
            harness.set_stop_reason(s, result.error_code or s.terminal_reason, trace=trace)
            if s.terminal_reason == "page_observation_failed":
                terminal_exit = page_observation_failure(chinese=s.chinese)
            elif s.terminal_reason == "agent_refused" and result.terminal_answer:
                terminal_exit = result.terminal_answer
            else:
                terminal_exit = turn.get("final") or (
                    text + "本次没有完成。"
                    if s.terminal_reason == "permission_denied"
                    else "操作没有完成。"
                )
        return (
            terminal_exit,
            finish,
            changed_page,
            unwritten,
            unseen,
            observation_delivered,
            read_observation_available,
        )

    def _try_concurrent_read_batch(
        self,
        s,
        prompt: str,
        turn,
        calls: list,
        position: int,
        taken: int,
        *,
        finish,
        changed_page: bool,
        unwritten: bool,
        unseen: str,
        observation_delivered: bool,
        read_observation_available: bool,
    ):
        """Prepare contiguous pure-read calls across threads and commit sequentially."""
        if finish is not None or changed_page or len(calls) - position < 2:
            return None
        if turn.get("forced_summary_at") and turn.get("forced_summary_kind") in {"read", "tools"} and taken >= turn["forced_summary_at"]:
            return None
        candidates = []
        used_budget = turn.get("tool_calls", 0)
        for offset, call in enumerate(calls[position:]):
            if used_budget + len(candidates) >= self.model_steps:
                break
            name = (call.get("function") or {}).get("name") or ""
            try:
                args = json.loads((call.get("function") or {}).get("arguments") or "{}")
            except ValueError:
                break
            if not isinstance(args, dict) or not self._supports_concurrent_read(name, turn):
                break
            call_key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if call_key in turn.get("failed_reads", {}):
                break
            candidates.append((position + offset, call, name, args, call_key))
        if len(candidates) < 2:
            return None
        if s.obs is None or not turn.get("prepared", True):
            unavailable = self._bind_page(s, turn)
            if unavailable is not None:
                return None
        pre_batch_before = self._page_fingerprint(s.obs)
        pre_batch_epoch = s.obs.epoch if s.obs is not None else None
        did_pre_observe = False
        if not read_observation_available and not s.terminal_reason and s.obs is not None:
            self._tool_receipts = []
            self._uncertain_page_dispatch = False
            fresh = self._dispatch(s, "observe", {})
            if fresh is None or not fresh.ok or fresh.observation is None:
                code = (fresh.error_code or "observation_missing") if fresh is not None else "receipt_missing"
                s.ledger.append("page_observation_failed", error_code=code)
                if not s.terminal_reason:
                    s.terminal_reason = "page_observation_failed"
                    s.detail = code
                self._ensure_harness().set_stop_reason(s, "page_observation_failed", trace=getattr(self, "_trace", None))
                return (
                    len(candidates),
                    page_observation_failure(chinese=s.chinese),
                    finish,
                    changed_page,
                    unwritten,
                    unseen,
                    observation_delivered,
                    read_observation_available,
                )
            self._tool_receipts = []
            self._uncertain_page_dispatch = False
            read_observation_available = True
            did_pre_observe = True
        prepared_specs = []
        for pos, call, name, args, call_key in candidates:
            try:
                prep_fn = self._concurrent_read_prepare(s, name, args, turn)
            except (PrincipalError, BusinessToolPermissionError, BusinessToolAuthenticationError,
                    DataRefused, BusinessToolUnavailableError, ValueError, TypeError,
                    BusinessToolRequestError) as exc:
                prep_fn = lambda e=exc: (_ for _ in ()).throw(e)
            if prep_fn is None:
                break
            prepared_specs.append((pos, call, name, args, call_key, prep_fn))
        if len(prepared_specs) < 2:
            return None

        def _exec_prepare(fn):
            t0 = time.monotonic()
            try:
                return True, fn(), time.monotonic() - t0
            except BaseException as exc:
                return False, exc, time.monotonic() - t0

        receipt_obj = getattr(s, "receipt", None)
        stage_ctx = receipt_obj.stage("business") if receipt_obj is not None else nullcontext()
        with stage_ctx, ThreadPoolExecutor(max_workers=min(len(prepared_specs), 4)) as pool:
            futures = [pool.submit(_exec_prepare, item[5]) for item in prepared_specs]
            worker_outcomes = [f.result() for f in futures]

        committed = 0
        for (pos, call, name, args, call_key, _fn), (ok, payload, prep_s) in zip(prepared_specs, worker_outcomes):
            if (turn.get("forced_summary_at") and turn.get("forced_summary_kind") in {"read", "tools"}
                    and taken >= turn["forced_summary_at"]):
                break
            if turn.get("tool_calls", 0) >= self.model_steps:
                break
            failed_before = turn.setdefault("failed_reads", {}).get(call_key)
            if failed_before is not None:
                break
            self._tool_receipts = []
            self._uncertain_page_dispatch = False
            if committed == 0 and did_pre_observe:
                before, before_epoch = pre_batch_before, pre_batch_epoch
            else:
                before = self._page_fingerprint(s.obs)
                before_epoch = s.obs.epoch if s.obs is not None else None
            t_commit = time.monotonic()
            turn["tool_calls"] = turn.get("tool_calls", 0) + 1
            if turn["tool_calls"] >= self.model_steps and "forced_summary_at" not in turn:
                turn["forced_summary_at"] = taken
                turn["forced_summary_kind"] = "tools"
            turn["runtime_used"] = True
            turn["_prepared_concurrent_read"] = (ok, payload)
            try:
                result = self._run_tool_safely(
                    s, lambda n=name, a=args: self._invoke_tool(s, n, a, turn)
                )
            finally:
                turn.pop("_prepared_concurrent_read", None)
            commit_s = time.monotonic() - t_commit
            committed += 1
            (
                terminal_exit,
                finish,
                changed_page,
                unwritten,
                unseen,
                observation_delivered,
                read_observation_available,
            ) = self._apply_tool_result(
                s, prompt, turn, call, name, args, None, None, call_key, taken, calls, pos,
                result, prep_s + commit_s,
                before=before, before_epoch=before_epoch, finish=finish,
                changed_page=changed_page, unwritten=unwritten, unseen=unseen,
                observation_delivered=observation_delivered,
                read_observation_available=read_observation_available,
            )
            if terminal_exit is not None:
                return (
                    committed,
                    terminal_exit,
                    finish,
                    changed_page,
                    unwritten,
                    unseen,
                    observation_delivered,
                    read_observation_available,
                )
        if not committed:
            return None
        return (
            committed,
            None,
            finish,
            changed_page,
            unwritten,
            unseen,
            observation_delivered,
            read_observation_available,
        )


@dataclass(frozen=True, slots=True)
class BoundAnswerTarget:
    read_ref: str
    target: AnswerTarget

    def __post_init__(self):
        if (not isinstance(self.read_ref, str) or not self.read_ref.startswith("read#")
                or not self.read_ref[5:].isdigit() or len(self.read_ref) > 20
                or not isinstance(self.target, AnswerTarget)):
            raise ValueError("invalid bound answer target")

    def to_json(self) -> dict:
        return {"kind": self.target.kind, "address": self.target.address,
                "label": self.target.label, "identity": self.target.identity,
                "read_ref": self.read_ref}


def answer_targets_for(issued: tuple[BoundAnswerTarget, ...], answer: str, *,
                       finished: bool) -> tuple[BoundAnswerTarget, ...]:
    """Only surface a target named in a completed answer and one exact read identity.

    The answer's words only narrow already-issued targets; they never create an address.
    Same-label targets remain inert because a label alone cannot choose between them.
    """
    if not finished or not isinstance(answer, str):
        return ()
    labels: dict[str, set[str]] = {}
    for entry in issued:
        labels.setdefault(entry.target.label, set()).add(entry.target.identity)
    selected, seen = [], set()
    for entry in issued:
        target = entry.target
        if (target.label not in answer or len(labels[target.label]) != 1
                or target.identity in seen):
            continue
        selected.append(entry)
        seen.add(target.identity)
        if len(selected) >= 4:
            break
    return tuple(selected)
