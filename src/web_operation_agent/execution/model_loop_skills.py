"""Unified write-operation discovery, selection, danger gating, and verified write proposals."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from ..business.operation_selector import (
    OperationSelection,
    find_operations,
    format_operation_selection,
    select_operations,
)
from ..business.write_pipeline import DEFAULT_SECRET_FIELD_PATTERN
from ..schemas import PageObservation
from .checks import ProgramCheckSpec, record_check_fired
from .loop_guard import build_handoff_payload
from .model_loop_contracts import LoopToolResult
from .native_submit import _DANGEROUS, _confirm_words
from .submit_contract import scalar_text
from .value_source import note_candidates

_WRITE_CORRECTIONS = 3
_DANGEROUS_HANDOFF_EN = re.compile(
    r"\b(?:delete|remove|purge|destroy|void|revoke|terminate|reset\s+password)\b",
    re.IGNORECASE,
)

DANGEROUS_UNCONFIRMED_SPEC = ProgramCheckSpec(
    name="dangerous_unconfirmed",
    checks_what="Irreversible or reverse-status operations require explicit user confirmation from an earlier turn.",
    retry_guidance="请先在对话里向用户说明该动作对目标记录及关联业务的具体影响，并用 finish(need_input) 请用户确认。",
    terminal_delivery="The turn stops with need_input before creating an approval card until the user confirms.",
)

def _extract_existing_values(
    source_ledger,
    *,
    include_receipt_wildcard: bool = True,
    exclude_secret_keys: bool = False,
    max_keys: int | None = None,
    max_values_per_key: int | None = None,
    max_chars: int | None = None,
) -> dict[str, tuple[str, ...]]:
    """Extract deduplicated field-keyed string values from a same-actor `source_ledger`."""
    if source_ledger is None:
        return {}
    raw_map: dict[str, list[str]] = {}

    def _add(key: str, raw_val) -> None:
        if not key or isinstance(raw_val, bool) or not isinstance(raw_val, (str, int, float)):
            return
        if exclude_secret_keys and DEFAULT_SECRET_FIELD_PATTERN.search(key):
            return
        text = scalar_text(raw_val).strip()
        if not text:
            return
        if max_chars is not None and len(text) > max_chars:
            return
        bucket = raw_map.get(key)
        if bucket is None:
            if max_keys is not None and len(raw_map) >= max_keys:
                return
            bucket = raw_map[key] = []
        if text not in bucket and (max_values_per_key is None or len(bucket) < max_values_per_key):
            bucket.append(text)

    for cand in (getattr(source_ledger, "candidates", ()) or ()):
        if getattr(cand, "binding", ""):
            _add(str(cand.binding), getattr(cand, "value", None))
    for rec in (getattr(source_ledger, "receipts", ()) or ()):
        raw_rec = getattr(rec, "value", None)
        if include_receipt_wildcard:
            _add("__receipt__", raw_rec)
        if getattr(rec, "field", ""):
            _add(str(rec.field), raw_rec)
    return {k: tuple(v) for k, v in raw_map.items() if v}


PROPOSE_OPERATION_TOOL = {"type": "function", "function": {
    "name": "propose_operation",
    "description": (
        "调用已注册的专用写入操作提出写入提案（校验参数并出卡请用户批准，批准后单次执行并同账号回读核验；"
        "当前回合未列出的操作可先调用 find_operations 检索）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "minLength": 1, "maxLength": 120,
                          "description": "已注册专用写入操作的确切操作名"},
            "inputs": {"type": "object", "description": "该操作的输入参数 JSON 对象"},
        },
        "required": ["operation", "inputs"],
        "additionalProperties": False,
    },
}}

FIND_OPERATIONS_TOOL = {"type": "function", "function": {
    "name": "find_operations",
    "description": (
        "按业务对象、实体路径或动作关键词检索当前账号已注册的写入操作与写入边界"
        "（当前回合写入候选未覆盖目标操作时调用；纯查询或只读问答无需调用）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "业务对象名称、实体路径或动作关键词",
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}}


def _extract_obs_route(obs) -> str:
    if obs is None:
        return ""
    raw_route = str(getattr(obs, "page_route", "") or "").strip()
    if raw_route and raw_route != "/":
        return raw_route
    raw_url = str(getattr(obs, "url", "") or "").strip()
    if not raw_url:
        return raw_route
    parsed = urlsplit(raw_url)
    frag = parsed.fragment or ""
    if frag.startswith("/"):
        return frag.split("?", 1)[0]
    return parsed.path or raw_route


class ModelLoopSkillsMixin:
    """Mixin supplying unified write-operation selection, lookup, danger gating, and proposals."""

    def _said(self, prompt: str) -> list[str]:
        """The person's own words in this conversation, oldest first: the earlier turns
        the conversation state holds, then this turn's."""
        return [*self._earlier_words, prompt]

    def _selector_hints(self) -> tuple[dict[str, tuple[str, ...]] | None, dict[str, tuple[str, ...]] | None]:
        profile = getattr(self, "profile", None)
        provider = getattr(profile, "operation_selector_hints", None) if profile is not None else None
        if callable(provider):
            try:
                hints = provider()
                if isinstance(hints, tuple) and len(hints) == 2:
                    return hints[0], hints[1]
            except Exception:
                return None, None
        return None, None

    def _domain_write_notes(self, selection: OperationSelection, turn: dict) -> str:
        profile = getattr(self, "profile", None)
        renderer = getattr(profile, "write_domain_contracts", None) if profile is not None else None
        if not callable(renderer):
            return ""
        domains: list[str] = []
        for spec in selection.dedicated:
            if spec.domain_id and spec.domain_id not in domains:
                domains.append(spec.domain_id)
        for _ent, specs in selection.direct_entities:
            for spec in specs:
                if spec.domain_id and spec.domain_id not in domains:
                    domains.append(spec.domain_id)
        for excl in selection.exclusions:
            if excl.domain_id and excl.domain_id not in domains:
                domains.append(excl.domain_id)
        if not domains:
            return ""
        return str(renderer(tuple(domains), turn) or "").strip()

    def _select_turn_operations(self, s, writes, prompt: str, turn: dict) -> tuple[OperationSelection | None, str]:
        if writes is None:
            return None, ""
        reg = writes.operation_registry() if hasattr(writes, "operation_registry") else None
        if reg is None:
            return None, ""
        entity_aliases, route_to_entities = self._selector_hints()
        page_route = _extract_obs_route(getattr(s, "obs", None))
        discovered = tuple(dict.fromkeys([
            *(getattr(self, "_prior_read_entities", ()) or ()),
            *(turn.get("discovered_entities") or ()),
        ]))
        prior_ops = tuple(getattr(self, "_prior_operations", ()) or ())
        selection = select_operations(
            reg,
            page_route=page_route,
            prompt=prompt,
            earlier_requests=tuple(getattr(self, "_earlier_words", ()) or ()),
            prior_operations=prior_ops,
            discovered_entities=discovered,
            entity_aliases=entity_aliases,
            route_to_entities=route_to_entities,
        )
        turn["operation_selection"] = selection
        def_map = {d.name: d for d in writes.available_definitions()}
        shown = turn.setdefault("shown_operation_keys", set())
        for spec in selection.dedicated:
            shown.add((spec.name, spec.entity))
        for _ent, specs in selection.direct_entities:
            for spec in specs:
                shown.add((spec.name, spec.entity))
        for excl in selection.exclusions:
            shown.add(("EXCLUDED", excl.entity))
        domain_notes = self._domain_write_notes(selection, turn)
        text = format_operation_selection(selection, domain_write_notes=domain_notes, definitions=def_map)
        return selection, text

    def _discovered_entity_write_note(self, s, writes, entities: tuple[str, ...], turn: dict) -> str:
        """Append newly discovered entity write contracts once per turn (deduped against initial selection)."""
        if writes is None or not entities or not self._offer_turn_write_context(s, turn):
            return ""
        reg = writes.operation_registry() if hasattr(writes, "operation_registry") else None
        if reg is None:
            return ""
        shown = turn.setdefault("shown_operation_keys", set())
        def_map = {d.name: d for d in writes.available_definitions()}
        lines: list[str] = []
        domains: list[str] = []
        for raw_ent in entities:
            ent = str(raw_ent or "").strip().strip("/")
            if not ent:
                continue
            for spec in reg.for_entity(ent):
                key = (spec.name, spec.entity)
                if key in shown:
                    continue
                shown.add(key)
                lines.append("- " + spec.format_contract_line(definition=def_map.get(spec.name)))
                if spec.domain_id and spec.domain_id not in domains:
                    domains.append(spec.domain_id)
                if len(lines) >= 6:
                    break
            for excl in reg.exclusions_for_entity(ent):
                ekey = ("EXCLUDED", excl.entity)
                if ekey in shown:
                    continue
                shown.add(ekey)
                lines.append("- " + excl.format_exclusion_line())
                if excl.domain_id and excl.domain_id not in domains:
                    domains.append(excl.domain_id)
            if len(lines) >= 6:
                break
        if not lines:
            return ""
        profile = getattr(self, "profile", None)
        renderer = getattr(profile, "write_domain_contracts", None) if profile is not None else None
        extra_note = str(renderer(tuple(domains), turn) or "").strip() if callable(renderer) and domains else ""
        if extra_note:
            lines.append(extra_note)
        return "\n【关联写入契约】\n" + "\n".join(lines)

    def _find_operations(self, s, writes, query: str, turn: dict) -> LoopToolResult:
        clean = str(query or "").strip()
        if not clean:
            return LoopToolResult("请提供要检索的业务对象、实体路径或动作关键词。", kind="metadata", state="refused", error_code="invalid_arguments")
        reg = writes.operation_registry() if hasattr(writes, "operation_registry") else None
        if reg is None:
            return LoopToolResult("当前账号没有可用的写入操作目录。", kind="metadata", state="unavailable")
        entity_aliases, route_to_entities = self._selector_hints()
        page_route = _extract_obs_route(getattr(s, "obs", None))
        selection = find_operations(
            reg,
            clean,
            page_route=page_route,
            entity_aliases=entity_aliases,
            route_to_entities=route_to_entities,
        )
        s.ledger.append(
            "operations_searched",
            step=s.step,
            query=clean[:120],
            dedicated_count=len(selection.dedicated),
            direct_entity_count=len(selection.direct_entities),
            exclusion_count=len(selection.exclusions),
            side_effect_possible=False,
        )
        if not selection.dedicated and not selection.direct_entities and not selection.exclusions:
            return LoopToolResult(
                f"未找到与「{clean}」匹配的已注册写入操作；可换更具体的业务名称/实体路径再查，"
                "若确认无对应 API 写入，可按策略打开目标页面表单预填并标出提交按钮交接。",
                kind="metadata",
                state="completed",
            )
        def_map = {d.name: d for d in writes.available_definitions()}
        shown = turn.setdefault("shown_operation_keys", set())
        for spec in selection.dedicated:
            shown.add((spec.name, spec.entity))
        for _ent, specs in selection.direct_entities:
            for spec in specs:
                shown.add((spec.name, spec.entity))
        for excl in selection.exclusions:
            shown.add(("EXCLUDED", excl.entity))
        domain_notes = self._domain_write_notes(selection, turn)
        text = format_operation_selection(
            selection,
            domain_write_notes=domain_notes,
            for_search=True,
            definitions=def_map,
        )
        return LoopToolResult(text, kind="metadata", state="completed")

    def _record_used_operation(self, writes, operation: str, turn: dict) -> None:
        """Remember dedicated operation names used/attempted in this turn for next-turn selection."""
        op = str(operation or "").strip()
        if not op or writes is None:
            return
        resident_fn = getattr(writes, "resident_definitions", None)
        resident_names = {d.name for d in (resident_fn() if callable(resident_fn) else ())}
        if op in resident_names:
            return
        used = turn.setdefault("used_operations", [])
        if op not in used:
            used.append(op)

    def _pending_confirmations_store(self) -> list[dict[str, object]]:
        store = getattr(self, "_pending_dangerous_confirmations", None)
        if not isinstance(store, list):
            store = []
            self._pending_dangerous_confirmations = store
        return store

    @staticmethod
    def _dangerous_op_key(operation: str, inputs: dict | None) -> tuple[str, str, str]:
        data = inputs if isinstance(inputs, dict) else {}
        entity = str(data.get("entity") or "").strip().strip("/")
        target = ""
        for k in ("id", "record_id", "no", "target", "name", "document_type"):
            v = data.get(k)
            if v not in (None, ""):
                target = f"{k}={str(v).strip()[:80]}"
                break
        return ("operation", f"{operation}:{entity}", target)

    @staticmethod
    def _dangerous_handoff_key(name: str, button: str, element) -> tuple[str, str, str]:
        attrs = getattr(element, "attrs", None) or {}
        row_tok = ""
        for k in ("record_id", "row_id", "row_label", "target_id"):
            v = attrs.get(k)
            if v not in (None, ""):
                row_tok = f"{k}={str(v).strip()[:80]}"
                break
        if not row_tok and element is not None:
            scope = str(attrs.get("form_scope") or "").strip()
            if scope:
                row_tok = f"scope={scope[:80]}"
        norm_btn = re.sub(r"\s+", "", str(button or "")).strip().lower()[:60]
        return ("handoff", name, f"{norm_btn}|{row_tok}")

    def _consume_pending_dangerous_confirmation(self, key: tuple[str, str, str], message_text: str) -> bool:
        earlier_len = len(getattr(self, "_earlier_words", ()) or ())
        if earlier_len <= 0 or not _confirm_words(message_text):
            return False
        store = self._pending_confirmations_store()
        # Expire confirmations older than the immediately preceding turn.
        store[:] = [
            entry for entry in store
            if isinstance(entry, dict) and int(entry.get("turn_len", -99)) >= earlier_len - 1
        ]
        for idx, entry in enumerate(store):
            if entry.get("key") == key and int(entry.get("turn_len", earlier_len)) < earlier_len:
                store.pop(idx)
                return True
        return False

    def _record_pending_dangerous_confirmation(self, key: tuple[str, str, str]) -> None:
        earlier_len = len(getattr(self, "_earlier_words", ()) or ())
        store = self._pending_confirmations_store()
        store[:] = [
            entry for entry in store
            if isinstance(entry, dict)
            and int(entry.get("turn_len", -99)) >= earlier_len - 1
            and entry.get("key") != key
        ]
        store.append({"key": key, "turn_len": earlier_len})

    def _check_dangerous_operation(self, s, writes, operation: str, inputs: dict, turn: dict) -> LoopToolResult | None:
        """Generic fail-closed pre-confirmation check driven by ``OperationSpec.dangerous_when``."""
        spec = None
        if writes is not None and hasattr(writes, "spec_for_operation"):
            spec = writes.spec_for_operation(operation, inputs if isinstance(inputs, dict) else None)
        if spec is None:
            ops_port = getattr(getattr(getattr(self, "application", None), "ports", None), "operations", None)
            resolve_reg = getattr(ops_port, "resolve_operation_registry", None)
            reg = resolve_reg() if callable(resolve_reg) else getattr(ops_port, "operation_registry", None)
            if reg is not None:
                entity = str(inputs.get("entity") or "") if isinstance(inputs, dict) else ""
                spec = reg.resolve(operation, entity=entity)
        danger_label = spec.danger_reason(inputs) if spec is not None else ""
        if not danger_label:
            return None
        confirm_key = self._dangerous_op_key(operation, inputs)
        if self._consume_pending_dangerous_confirmation(confirm_key, s.message.text):
            return None
        self._record_pending_dangerous_confirmation(confirm_key)
        self._record_used_operation(writes, operation, turn)
        s.ledger.append(
            "skill_operation_refused",
            step=s.step + 1,
            tool=operation,
            error_code="dangerous_unconfirmed",
            detail=danger_label[:300],
            side_effect_possible=False,
        )
        record_check_fired(
            s.ledger,
            s=s,
            trace=getattr(self, "_trace", None),
            check=DANGEROUS_UNCONFIRMED_SPEC.name,
            outcome="blocked",
            attempt=1,
            answer_preserved=False,
        )
        return LoopToolResult(
            f"「{danger_label}」属于不可逆或逆向状态变更。请先在对话里向用户说明该动作对目标记录及关联业务的具体影响，"
            "并用 finish(status='need_input', answer=..., options=[{'id': 'confirm', 'label': '确认执行', 'prompt': '确认执行上述操作'}, "
            "{'id': 'cancel', 'label': '取消操作', 'prompt': '暂不执行，取消'}]) 请用户明确确认；用户确认后下一轮再提出写入提案。",
            kind="write",
            state="needs_input",
            dispatch="not_dispatched",
            error_code="dangerous_unconfirmed",
        )

    def _check_dangerous_handoff(self, s, name: str, args: dict, turn: dict) -> LoopToolResult | None:
        """Fail-closed pre-confirmation check before highlighting a destructive page control."""
        if name not in {"highlight", "fill_fields"}:
            return None
        button = ""
        element = None
        if name == "highlight":
            obs = getattr(s, "obs", None)
            index = args.get("index")
            if obs is not None and isinstance(index, int):
                ref = f"e{index}"
                element = next((e for e in getattr(obs, "elements", ()) if getattr(e, "ref", "") == ref), None)
            if element is not None:
                for raw in (
                    getattr(element, "name", ""),
                    (getattr(element, "attrs", None) or {}).get("aria-label", ""),
                    (getattr(element, "attrs", None) or {}).get("title", ""),
                    (getattr(element, "attrs", None) or {}).get("action_name", ""),
                ):
                    text = str(raw or "").strip()
                    if text:
                        button = text.splitlines()[0][:60]
                        break
            if not button:
                button = str(args.get("label") or "").strip()[:60]
            port = getattr(self, "native_submit", None)
            port_dangerous = (
                element is not None
                and getattr(element, "role", "") != "switch"
                and port is not None
                and callable(getattr(port, "dangerous", None))
                and bool(port.dangerous(element))
            )
            label_dangerous = bool(button and (_DANGEROUS.search(button) or _DANGEROUS_HANDOFF_EN.search(button)))
            if not (port_dangerous or label_dangerous):
                return None
        else:
            then_hl = str(args.get("then_highlight") or "").strip()[:60]
            if not then_hl or not (_DANGEROUS.search(then_hl) or _DANGEROUS_HANDOFF_EN.search(then_hl)):
                return None
            button = then_hl

        confirm_key = self._dangerous_handoff_key(name, button, element)
        if self._consume_pending_dangerous_confirmation(confirm_key, s.message.text):
            return None
        self._record_pending_dangerous_confirmation(confirm_key)

        display_label = button or "危险操作"
        s.ledger.append(
            "dangerous_handoff_refused",
            step=s.step + 1,
            tool=name,
            control=display_label,
            error_code="dangerous_unconfirmed",
            side_effect_possible=False,
        )
        record_check_fired(
            s.ledger,
            s=s,
            trace=getattr(self, "_trace", None),
            check=DANGEROUS_UNCONFIRMED_SPEC.name,
            outcome="blocked",
            attempt=1,
            answer_preserved=False,
        )
        return LoopToolResult(
            f"「{display_label}」属于不可逆或高风险页面操作，未先取得用户明确确认前不得标出交接。"
            "请先在对话里向用户说明该动作对目标记录及关联业务的具体影响（含是否不可恢复），"
            "并用 finish(status='need_input', answer=..., options=[{'id': 'confirm', 'label': '确认执行', 'prompt': '确认执行上述操作'}, "
            "{'id': 'cancel', 'label': '取消操作', 'prompt': '暂不执行，取消'}]) 请用户明确确认；"
            "用户确认后下一轮再标出或提交。",
            kind="write",
            state="needs_input",
            dispatch="not_dispatched",
            error_code="dangerous_unconfirmed",
        )

    def _precheck_propose(self, s, writes, operation: str, inputs: dict, turn: dict) -> LoopToolResult | None:
        """Hook for subclasses to inspect write proposals before schema validation."""
        return None

    def _propose(self, s, writes, operation: str, inputs: dict, turn: dict, *,
                 spec_decorator=None) -> LoopToolResult:
        """One proposed write, from its preparation to what the application read back.
        Only a refusal before the person was asked returns for another attempt; anything
        after that ends the turn, and nothing is dispatched twice."""
        danger_block = self._check_dangerous_operation(s, writes, operation, inputs, turn)
        if danger_block is not None:
            return danger_block
        self._record_used_operation(writes, operation, turn)
        s.budget.check()
        s.step += 1
        current_existing = _extract_existing_values(turn.get("source_ledger"))
        prior_existing = getattr(self, "_prior_existing_values", None) or {}
        if prior_existing:
            merged: dict[str, tuple[str, ...]] = dict(current_existing)
            for key, vals in prior_existing.items():
                if key in merged:
                    merged[key] = tuple(dict.fromkeys((*merged[key], *vals)))
                else:
                    merged[key] = tuple(vals)
            existing_values = merged or None
        else:
            existing_values = current_existing or None
        with s.receipt.stage('business'):
            outcome = writes.propose(operation, inputs, step=s.step,
                                     texts=self._said(s.message.text),
                                     prefill_port=self.profile.mutation_prefill,
                                     prefill_observation=(PageObservation.from_json(s.obs.to_json())
                                                          if s.obs is not None else None),
                                     existing_values=existing_values,
                                     **({"spec_decorator": spec_decorator} if spec_decorator is not None else {}))
        if (outcome.state == "refused" and not outcome.asked
                and outcome.proposal is not None and outcome.proposal.effect_projection is not None):
            before_items = [
                (k, v) for k, v in json.loads(outcome.proposal.effect_projection.before_json).items()
                if isinstance(v, str) and v.strip()
            ]
            if before_items:
                note_candidates(turn, before_items)

        def result(feedback):
            state = {"completed": "completed", "repeated": "completed", "reference": "needs_input",
                     "indeterminate": "indeterminate",
                     "prefill_selected": ("completed" if s.terminal_reason == "agent_finished"
                                          else "unverified")}.get(outcome.state, "refused")
            dispatch = ("acknowledged" if outcome.state == "completed" else
                        "uncertain" if outcome.reason == "indeterminate_write" else "not_dispatched")
            return LoopToolResult(feedback, kind="write", state=state, dispatch=dispatch,
                                  terminal_reason=s.terminal_reason, write_outcome=outcome)

        if outcome.asked:
            s.write_intent = True
        if outcome.state == 'prefill_selected':
            turn['writes'] = None
            port, offer, proposal = self.profile.mutation_prefill, outcome.prefill_offer, outcome.proposal
            try:
                if port is None or offer is None or proposal is None or outcome.prefill_context is None:
                    raise ValueError('selected prefill has no reviewed offer')
                context = self._procedure_context(s, operation, page_actions=True,
                                                  operation_context=outcome.prefill_context)
                context.operation.require_live(
                    application_id=self.application.descriptor.application_id,
                    required_scope=port.required_scope)
                offer.require(proposal, context.operation)
                context.page.checkpoint()
                s.approvals.accept_prefill_choice_for_page(
                    step=s.step, proposal_digest=proposal.content_digest)
                with s.receipt.stage('ui'):
                    handoff = port.handoff(offer, proposal, context=context)
                context.page.checkpoint()
                if (not isinstance(handoff, LoopToolResult) or handoff.kind != 'page'
                        or handoff.state != 'completed' or not handoff.completion_command
                        or not handoff.marked or not self._completion_proved(
                            s, operation, inputs, handoff)):
                    raise ValueError('form handoff did not prove the selected draft')
            except Exception as exc:
                s.ledger.append('mutation_prefill_handoff_failed', step=s.step,
                                proposal_digest=proposal.content_digest if proposal else '',
                                error_type=type(exc).__name__, side_effect_possible=False,
                                page_effect_possible=True)
                s.terminal_reason, s.detail = 'agent_refused', 'selected form handoff was not verified'
                turn['final'] = ('已选择只填表单，业务写入没有派发；表单交接未通过核验。'
                                 '页面可能已有未保存的输入，请在应用里核对；本轮不会自动重试或保存。')
                return result(turn['final'])
            s.ledger.append('mutation_prefill_handoff_completed', step=s.step,
                            proposal_digest=proposal.content_digest,
                            command_id=handoff.completion_command,
                            side_effect_possible=False)
            outcomes = dict(turn.get("form_field_outcomes") or {})
            if not outcomes.get("applied_fields") and getattr(offer, "fields", None):
                outcomes["applied_fields"] = {str(k): str(v) for k, v in offer.fields if k}
            handoff_payload = build_handoff_payload(
                outcomes,
                observation=getattr(s, "obs", None),
                fallback_entered=turn.get("touched", ()),
            )
            if handoff_payload is not None and hasattr(s, "handoff_payload"):
                s.handoff_payload = handoff_payload
            s.terminal_reason = 'agent_finished'
            turn['final'] = ('已按批准卡的目标和值填入表单并核验，业务写入没有派发。'
                             f'请核对后，手动点击「{handoff.marked}」提交。')
            return result(turn['final'])
        if outcome.state == 'completed':
            proposal, content = (outcome.proposal, outcome.result.content)
            detail_list = [f'{d.label}：{d.text}'[:200] for d in proposal.details if d.kind in ('change', 'body')][:12]
            effects = content.get('effects') if isinstance(content, dict) else ()
            unverified_companions = [
                eff for eff in (effects or ())
                if isinstance(eff, dict) and eff.get('effect') == 'companion_write'
                and eff.get('verified') is not True and not eff.get('not_triggered')
            ]
            if unverified_companions:
                existing_uc = list(turn.get('unverified_companion_effects') or ())
                existing_uc.extend(unverified_companions)
                turn['unverified_companion_effects'] = existing_uc
            s.mutation_outcomes.append({
                'position': len(s.mutation_outcomes),
                'effect': proposal.effect,
                'targets': list(proposal.targets),
                'verified': True,
                **({'details': detail_list} if detail_list else {}),
                **({'unverified_companions': unverified_companions} if unverified_companions else {}),
                'receipt': content,
            })
            details = '；'.join(detail_list)[:1500]
            done = f"{proposal.effect} — {'、'.join(proposal.targets)}" + (f'（{details}）' if details else '') + (f"；记录：{content['reference']}" if content.get('reference') else '')
            turn['written'].append(done)
            turn['last_verified_mutation_call'] = turn.get('tool_calls', 0)
            warn = ''
            if unverified_companions:
                u_targets = '、'.join(
                    dict.fromkeys(str(c.get('target') or '').strip() for c in unverified_companions if str(c.get('target') or '').strip())
                )
                warn = f"\n注意：以下关联伴生写入写后未核验（{u_targets}），答复用户时须如实披露未核验，不得宣称已确认生效。"
            return result('已执行并核对（用户已批准，应用回读确认）：' + done + warn)
        if outcome.state == 'repeated':
            return result('这项写入本轮已经执行并核对过，不会重复执行。')
        error = str(outcome.error)[:300] if outcome.error is not None else ''
        if not outcome.asked and outcome.state in ('reference', 'refused'):
            turn['corrections'] += 1
            if turn['corrections'] > _WRITE_CORRECTIONS:
                s.terminal_reason, s.detail = ('agent_refused', 'write proposals kept failing preparation')
                turn['final'] = '几次提案都没有通过应用的预检，这项修改没有执行。'
                return result(turn['final'])
            choices = getattr(outcome.error, 'choices', ())
            if outcome.state == 'reference' and choices:
                return result('没有执行（还没有请求用户批准）：按这个名称找不到唯一的记录。当前候选：' + '；'.join(choices) + '。用户的话已经能确定是哪一条，就用那一条的完整显示名重新提交；否则用 need_input 列出这些候选让用户选。')
            return result('没有执行（还没有请求用户批准）：' + error + '。能按这个原因修正就修正后重新提交；缺的是用户没给的信息就用 need_input 问，办不到就用 cannot 如实说明。不要编造或改写用户的值。')
        s.terminal_reason, s.detail = (outcome.reason or 'agent_refused', error[:200])
        turn['final'] = {'approval_denied': '你没有批准这项修改，没有执行。', 'approval_expired': '批准卡片已过期，这项修改没有执行。', 'user_cancelled': '操作已停止，这项修改没有执行。', 'permission_denied': '当前账号没有执行这项操作的权限，没有执行。', 'indeterminate_write': '这项修改已经发出，但结果没有得到确认：可能已经生效，也可能没有。已停止后续操作，不会重发；请到应用里核对这条记录后再决定。', 'business_mutation_refused': '批准之后、执行之前，应用里的相关记录或选项发生了变化，这项修改没有执行。请重新发起。', 'business_mutation_blocked': '同一项修改还有一次结果未确认的记录，这次没有执行。请先核对上一次的结果。'}.get(s.terminal_reason, '这项修改没有执行。')
        return result(turn['final'])
