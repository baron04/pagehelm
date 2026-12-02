"""Installed Skill loading, write-operation catalog formatting, and write proposals."""
from __future__ import annotations

import json

from ..schemas import PageObservation
from .loop_guard import build_handoff_payload
from .model_loop_contracts import LoopToolResult
from .submit_contract import scalar_text
from .value_source import note_candidates

_SKILL_CHARS, _WRITE_CORRECTIONS = 8000, 3

PROPOSE_OPERATION_TOOL = {"type": "function", "function": {
    "name": "propose_operation",
    "description": (
        "直接调用“已安装的写入操作”清单中的操作提出写入提案（无需先调用 load_skill，程序自动加载对应 Skill、"
        "校验参数并出卡请用户批准，批准后单次执行并同账号回读核验）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "minLength": 1, "maxLength": 120,
                          "description": "“已安装的写入操作”清单中的确切操作名"},
            "inputs": {"type": "object", "description": "该操作的输入参数 JSON 对象"},
        },
        "required": ["operation", "inputs"],
        "additionalProperties": False,
    },
}}


def _operation_catalog_lines(catalog) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for skill, definitions in catalog:
        for d in definitions:
            if d.name in seen:
                continue
            seen.add(d.name)
            params = json.loads(d.input_json)
            props = params.get("properties") or {}
            req = set(params.get("required") or ())
            parts: list[str] = []
            for k, prop_schema in props.items():
                head = f"{k}*" if k in req else k
                if isinstance(prop_schema, dict) and isinstance(prop_schema.get("enum"), list):
                    choices = prop_schema["enum"]
                    if 1 <= len(choices) <= 15:
                        vals = "|".join(str(x) for x in choices)
                        if len(vals) <= 140:
                            head += f"∈[{vals}]"
                parts.append(head)
            sig = ", ".join(parts)
            lines.append(f"- {d.name}({sig})：{d.description}（Skill: {skill.name}）")
    return lines


class ModelLoopSkillsMixin:
    """Mixin supplying Skill discovery/loading and verified write proposals."""

    @staticmethod
    def _skill_id(writes, name: str) -> str:
        for skill, definitions in writes.catalog():
            if name in (skill.name, skill.skill_id):
                return skill.skill_id
            if any(getattr(d, "name", "") == name for d in definitions):
                return skill.skill_id
        return ""

    def _load_skill(self, s, writes, name: str, turn: dict) -> str:
        try:
            skill = writes.load(self._skill_id(writes, name), step=s.step)
        except ValueError:
            return "没有这个 Skill，或者它在当前部署、当前账号下没有可用的操作。名字取自“已安装的 Skill”清单。"
        turn["skills"].add(skill.skill_id)
        return self._skill_text(s, writes, skill)

    def _skill_text(self, s, writes, skill) -> str:
        """A loaded Skill as the model reads it: its instructions, the references that fit,
        and the operations it now offers."""
        told = [f"已加载 Skill：{skill.name}"]
        if self.skill_knowledge:
            body = skill.body.strip()
            told.append(body[:_SKILL_CHARS] + ("\n……（说明较长，已截断）" if len(body) > _SKILL_CHARS else ""))
            used, left = min(len(body), _SKILL_CHARS), []
            for path in skill.text_resources:
                text = skill.read_resource(path).strip()
                if used + len(text) > _SKILL_CHARS:
                    left.append(path)
                    continue
                writes.resource(skill.skill_id, path, step=s.step)
                told.append(f"参考资料 {path}：\n{text}")
                used += len(text)
            if left:
                told.append("没有随说明给出的参考资料（要用时 read_skill_resource）：" + "、".join(left))
        told.append("现在可以调用的写入操作：" + "、".join(
            d.name for d in writes.definitions() if d.name in skill.write_operations)
            + "。参数见各自的工具说明；调用它就是向用户提出写入提案。")
        return "\n\n".join(told)

    def _skill_resource(self, s, writes, args: dict) -> str:
        if not self.skill_knowledge:
            return "这份资料不可用。"
        try:
            text = writes.resource(self._skill_id(writes, str(args.get("skill", "")).strip()),
                                   str(args.get("path", "")), step=s.step)
        except ValueError:
            return "读不到：先 load_skill，路径取自加载结果里列出的参考资料。"
        return text[:_SKILL_CHARS] + ("\n……（已截断）" if len(text) > _SKILL_CHARS else "")

    def _said(self, prompt: str) -> list[str]:
        """The person's own words in this conversation, oldest first: the earlier turns
        the conversation state holds, then this turn's."""
        return [*self._earlier_words, prompt]

    def _precheck_load_skill(self, s, writes, skill_name: str, turn: dict) -> LoopToolResult | None:
        """Hook for subclasses to inspect `load_skill` before returning module-specific schemas."""
        return None

    def _precheck_propose(self, s, writes, operation: str, inputs: dict, turn: dict) -> LoopToolResult | None:
        """Hook for subclasses to inspect write proposals before schema validation."""
        return None

    def _propose(self, s, writes, operation: str, inputs: dict, turn: dict, *,
                 spec_decorator=None) -> LoopToolResult:
        """One proposed write, from its preparation to what the application read back.
        Only a refusal before the person was asked returns for another attempt; anything
        after that ends the turn, and nothing is dispatched twice."""
        s.budget.check()
        s.step += 1
        turn['skills'].update((skill.skill_id for skill in writes.context.loaded if operation in skill.write_operations))
        source_ledger = turn.get("source_ledger")
        existing_map: dict[str, list[str]] = {}
        if source_ledger is not None:
            for cand in getattr(source_ledger, "candidates", ()):
                raw_cand = getattr(cand, "value", None)
                if cand.binding and not isinstance(raw_cand, bool) and isinstance(raw_cand, (str, int, float)):
                    cand_text = scalar_text(raw_cand).strip()
                    if cand_text:
                        existing_map.setdefault(cand.binding, []).append(cand_text)
            for rec in getattr(source_ledger, "receipts", ()):
                raw_rec = getattr(rec, "value", None)
                if not isinstance(raw_rec, bool) and isinstance(raw_rec, (str, int, float)):
                    val = scalar_text(raw_rec).strip()
                    if val:
                        existing_map.setdefault("__receipt__", []).append(val)
                        if getattr(rec, "field", ""):
                            existing_map.setdefault(rec.field, []).append(val)
        existing_values = {k: tuple(dict.fromkeys(v)) for k, v in existing_map.items()} or None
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
