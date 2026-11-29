"""Focused unit tests for Yudao safety guards and general form/picker/rich-text fixes."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import time
from types import SimpleNamespace as NS
import unittest

from web_operation_agent.business.forms import ApplicationFormDescriptor
from web_operation_agent.execution.action_admission import ActionAdmissionRefused, ActionIntent
from web_operation_agent.schemas.browser import ElementRef, PageObservation
from web_operation_agent.state.identity import OperationContext, PrincipalContext

from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge
from web_operation_agent_yudao.executor.method_fenced_actions import _write_control
from web_operation_agent_yudao.executor.model_page_policy import NativeDraftSteps
from web_operation_agent_yudao.executor.page_module_context import resolve_prompt_module_clues
from web_operation_agent_yudao.executor.page_prompts import _business_handoff_ready
from web_operation_agent_yudao.executor.procedures import _unrequested_draft_fields
from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor
from web_operation_agent_yudao.writes.live_forms import LiveFormPort, LiveRequest


def _principal():
    now_ms = int(time.time() * 1000)
    return PrincipalContext(
        schema_version=1,
        application_id="yudao",
        tenant_id="1",
        workspace_id="100",
        actor_id="1",
        delegation_id="d1",
        issued_at=now_ms - 1000,
        expires_at=now_ms + 300_000,
        scopes=("yudao.read",),
    )


def _ctx():
    now_ms = int(time.time() * 1000)
    return OperationContext(_principal(), "s1", "t1", "op1", now_ms - 1000, now_ms + 300_000)


class FormPickerAndAmbiguityGuardTests(unittest.TestCase):
    def test_fms_cues_match_financial_common_summary_requests(self):
        mods = resolve_prompt_module_clues("在财务常用摘要里新增一条差旅费借支摘要")
        self.assertIn("fms", mods)

    def test_same_module_ambiguity_precheck_blocks_ambiguous_short_name(self):
        loop = object.__new__(YudaoTurnExecutor)
        loop.turn_context = NS(
            current_request="把锦序云和智能装备的客户备注改成十月重点跟进客户",
            earlier_requests=(),
            ordinal_binding=None,
        )
        cands = [
            NS(id="81", name="锦序云和智能装备有限责任公司", display="锦序云和智能装备有限责任公司"),
            NS(id="998219", name="杭州锦序云和智能装备有限公司", display="杭州锦序云和智能装备有限公司"),
        ]
        loop.goal_port = NS(data=NS(find=lambda ent, q, limit=6: cands if "锦序云和智能装备" in q else []))
        s = NS(message=NS(text="把锦序云和智能装备的客户备注改成十月重点跟进客户"))
        turn = {}
        res = loop._check_same_module_target_ambiguity(
            s,
            "crm_customer_update",
            {"target": "锦序云和智能装备有限责任公司", "changes": {"remark": "十月重点跟进客户"}},
            turn=turn,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res.state, "needs_input")
        self.assertEqual(res.error_code, "ambiguous_same_module_target")
        self.assertEqual(len(res.input_options), 2)

        # Verbatim full name in request allows proceeding cleanly even with spacing variance.
        loop.turn_context.earlier_requests = ("把锦序云和智能装备的客户备注改成十月重点跟进客户",)
        loop.turn_context.current_request = "改CRM客户「杭州 锦序云和智能装备有限公司」这条"
        res_ok = loop._check_same_module_target_ambiguity(
            s,
            "crm_customer_update",
            {"target": "杭州锦序云和智能装备有限公司", "changes": {"remark": "十月重点跟进客户"}},
            turn={},
        )
        self.assertIsNone(res_ok)

        # Generic corporate stem alone must not trigger ambiguity search.
        loop.turn_context.earlier_requests = ()
        loop.turn_context.current_request = "把编码KH-001的有限公司备注改成已对接"
        self.assertIsNone(loop._check_same_module_target_ambiguity(
            s,
            "crm_customer_update",
            {"target": "锦序云和有限公司", "changes": {"remark": "已对接"}},
            turn={},
        ))

    def test_search_menu_surfaces_hidden_detail_route_templates(self):
        know = object.__new__(ActorKnowledge)
        know._ui = NS(records={"/mall/trade/after-sale": "/mall/trade/after-sale/detail/{id}"})
        know.menu_matches = lambda kw: [
            {"path": "/mall/trade/after-sale", "name": "商城系统 > 订单中心 > 售后退款"},
            {"path": "/mall/trade/order", "name": "商城系统 > 订单中心 > 订单列表"},
        ]
        out = know.search_menu("售后")
        self.assertIn("/mall/trade/after-sale  商城系统 > 订单中心 > 售后退款  (详情页: /mall/trade/after-sale/detail/{id})", out)

    def test_unrequested_draft_fields_matches_chinese_date_notation(self):
        fields = [
            {"label": "领用日期", "value": "2026-10-26"},
            {"label": "申请事由", "value": "耗材补充"},
        ]
        rejected = _unrequested_draft_fields(
            fields,
            "提交一份办公用品领用申请：时间2026年10月26日，申请事由写耗材补充",
            (),
        )
        self.assertEqual(rejected, [])

    def test_write_control_precedence_and_dialog_row_switch_blocking(self):
        picker_btn = ElementRef("e20", "button", "确 定", "button", 1, {"form_scope": "dialog:sel", "picker_confirm": "true"})
        self.assertFalse(_write_control(picker_btn))

        # Submit controls stay write-fenced even if decorated with picker_confirm.
        spoof_submit = ElementRef("e21", "button", "确 定", "button", 1, {"form_scope": "dialog:sel", "type": "submit", "picker_confirm": "true"})
        self.assertTrue(_write_control(spoof_submit))
        native_submit = ElementRef("e22", "button", "确 定", "button", 1, {"form_scope": "dialog:sel", "native_submit": "true", "picker_confirm": "true"})
        self.assertTrue(_write_control(native_submit))

        row_switch = ElementRef("e30", "switch", "", "div", 1, {"row_id": "7"})
        self.assertTrue(_write_control(row_switch))

        # Table-row switches inside dialogs must still count as write controls.
        dlg_row_switch = ElementRef("e31", "switch", "", "div", 1, {"form_scope": "dialog:edit", "record_id": "7", "field_label": "状态"})
        self.assertTrue(_write_control(dlg_row_switch))

        dlg_switch = ElementRef("e18", "switch", "", "div", 1, {"form_scope": "dialog:edit", "field_label": "日程提醒"})
        self.assertFalse(_write_control(dlg_switch))

    def test_live_form_port_handles_multi_submit_and_excludes_picker_confirm(self):
        port = object.__new__(LiveFormPort)
        port._evidence = NS(mark=lambda: 1, since=lambda mark: ())
        port._hints = None
        port._bound = NS(
            reference="ref1",
            scope="dialog:edit",
            instance="inst1",
            route="/mes/dv/repair",
            mark=1,
            turn=("s1", "t1"),
            request=LiveRequest("ref1", "update", "维修单", fields=(("k1", ("备注",)),), values=(), record="COV-3"),
            chosen={},
            described=None,
            prepared=False,
        )
        port.unmatched = ()
        port.matched = ()
        obs = PageObservation(
            1, 1, "http://app.test/mes/dv/repair", "Repair", [],
            [
                ElementRef("e16", "textbox", "", "textarea", 1, {"form_scope": "dialog:edit", "form_instance": "inst1", "field_label": "备注", "value": ""}),
                ElementRef("e19", "button", "保 存", "button", 1, {"form_scope": "dialog:edit", "form_instance": "inst1"}),
                ElementRef("e20", "button", "提 交", "button", 1, {"form_scope": "dialog:edit", "form_instance": "inst1"}),
                ElementRef("e99", "button", "确 定", "button", 1, {"form_scope": "dialog:edit", "form_instance": "inst1", "picker_confirm": "true"}),
            ],
            page_route="/mes/dv/repair",
            render_state="ready",
        )
        ctx = _ctx()
        self.assertIsNone(port.describe_form(obs, context=ctx, allow_unobserved_submit=False))
        form = port.describe_form(obs, context=ctx, allow_unobserved_submit=True)
        self.assertIsInstance(form, ApplicationFormDescriptor)
        self.assertEqual(form.submit_label, "")

    def test_native_draft_steps_admits_and_verifies_picker_confirm_and_dialog_switch(self):
        review = NS(
            reference="rev",
            allow_edit_prefill=False,
            permits=lambda fam, path, ctl=None: fam in {"fields", "lines", "query"},
            reviewed_control=lambda fam, path, ctl: True,
        )
        client = NS(
            read_generation=1,
            tenant="1",
            get=lambda path: {"user": {"id": 1, "deptId": 100}} if path == "system/auth/get-permission-info" else None,
            read_window=lambda _check: nullcontext(),
        )
        steps = NativeDraftSteps(
            data=NS(_client=client),
            forms=NS(_evidence=NS(mark=lambda: 1, since=lambda m: ())),
            review=review,
        )
        ctx = _ctx()
        picker_btn = ElementRef("e73", "button", "确认", "button", 1, {
            "form_scope": "dialog:picker", "form_instance": "p1",
            "form_mode": "create", "form_record_id": "", "picker_confirm": "true",
        })
        before = PageObservation(
            1, 1, "http://app.test/bpm/task/my", "My", [], [picker_btn],
            page_route="/bpm/task/my", render_state="ready",
        )
        intent = ActionIntent.create("click", {"ref": "e73"}, before, ctx)
        permit = steps.prepare_step(intent, context=ctx, checkpoint=lambda: None)
        self.assertEqual(permit.step, "picker_confirm")
        after_closed = replace(before, epoch=2, elements=[])
        self.assertTrue(steps.verify_step(permit, intent, NS(ok=True), observation=after_closed, context=ctx, checkpoint=lambda: None))

        # Spoofed type=submit on picker_confirm must still fail closed.
        bad_btn = ElementRef("e74", "button", "确认", "button", 1, {
            "form_scope": "dialog:picker", "form_instance": "p1",
            "form_mode": "create", "form_record_id": "", "type": "submit", "picker_confirm": "true",
        })
        bad_obs = replace(before, elements=[bad_btn])
        with self.assertRaises(ActionAdmissionRefused):
            steps.prepare_step(ActionIntent.create("click", {"ref": "e74"}, bad_obs, ctx), context=ctx, checkpoint=lambda: None)

        sw_before = ElementRef("e18", "switch", "", "div", 1, {
            "form_scope": "dialog:sched", "form_instance": "s1", "form_mode": "create", "form_record_id": "",
            "field_label": "日程提醒", "aria-checked": "false", "value": "false",
        })
        sched_obs = PageObservation(
            1, 1, "http://app.test/oa/schedule/list", "Schedule", [], [sw_before],
            page_route="/oa/schedule/list", render_state="ready",
        )
        sw_intent = ActionIntent.create("click", {"ref": "e18"}, sched_obs, ctx)
        sw_permit = steps.prepare_step(sw_intent, context=ctx, checkpoint=lambda: None)
        self.assertEqual(sw_permit.step, "toggle_switch")
        sw_after = replace(sw_before, epoch=2, attrs={**sw_before.attrs, "aria-checked": "true", "value": "true"})
        self.assertTrue(steps.verify_step(
            sw_permit, sw_intent, NS(ok=True), observation=replace(sched_obs, epoch=2, elements=[sw_after]),
            context=ctx, checkpoint=lambda: None,
        ))

        # Row-bound switch inside a dialog must still be rejected.
        bad_sw = replace(sw_before, ref="e19", attrs={**sw_before.attrs, "record_id": "7"})
        with self.assertRaises(ActionAdmissionRefused):
            steps.prepare_step(
                ActionIntent.create("click", {"ref": "e19"}, replace(sched_obs, elements=[bad_sw]), ctx),
                context=ctx,
                checkpoint=lambda: None,
            )

    def test_business_handoff_ready_allows_unscoped_voucher_create_without_search(self):
        voucher_btn = ElementRef("e47", "button", "保存", "button", 1, {})
        voucher_obs = PageObservation(
            1, 1, "http://app.test/fms/voucher/create", "Create Voucher", [],
            [
                ElementRef("e55", "textbox", "", "input", 1, {"value": "2026-09-25"}),
                voucher_btn,
            ],
            page_route="/fms/voucher/create", render_state="ready", page_read=None,
        )
        self.assertTrue(_business_handoff_ready(voucher_obs, voucher_btn, "录入记账凭证", list_target=False))
        list_obs = PageObservation(
            1, 1, "http://app.test/fms/voucher/list", "List", [],
            [
                ElementRef("e10", "textbox", "", "input", 1, {"value": ""}),
                ElementRef("e11", "button", "搜索", "button", 1, {}),
                voucher_btn,
            ],
            page_route="/fms/voucher/list", render_state="ready", page_read=None,
        )
        self.assertFalse(_business_handoff_ready(list_obs, voucher_btn, "保存", list_target=False))

    def test_system_notice_update_symmetry_registered_in_skill_and_contracts(self):
        from web_operation_agent_yudao.rules.skill_packages import packaged_skills
        from web_operation_agent_yudao.writes.write_definitions import BACKEND_WRITE_ATOMICITY, RECORD_OPERATIONS

        self.assertIn("system_notice_update", RECORD_OPERATIONS)
        self.assertIn("system_notice_update", BACKEND_WRITE_ATOMICITY)
        reg = packaged_skills(include_convention_mutation=False)
        notice_skill = next(s for s in reg.artifacts if s.name == "system-notice-maintenance")
        self.assertEqual(notice_skill.write_operations, ("system_notice_create", "system_notice_update"))

    def test_edit_form_ambiguity_guard_blocks_handoff_before_highlighting_submit(self):
        loop = object.__new__(YudaoTurnExecutor)
        loop.native_submit = NS()
        loop.turn_context = NS(
            current_request="把锦序云和智能装备的客户备注改成重点跟进",
            earlier_requests=(),
            ordinal_binding=None,
        )
        cands = [
            NS(id="81", name="锦序云和智能装备有限责任公司", display="锦序云和智能装备有限责任公司"),
            NS(id="998219", name="杭州锦序云和智能装备有限公司", display="杭州锦序云和智能装备有限公司"),
        ]
        loop.goal_port = NS(data=NS(find=lambda ent, q, limit=6: cands if "锦序云和智能装备" in q else []))
        btn = ElementRef("e14", "button", "确 定", "button", 1, {
            "form_scope": "dialog:edit", "form_instance": "i1", "form_lifetime": "lt1",
        })
        key = ("dialog:edit", "lt1")
        turn = {
            "form_baselines": {key: NS(mode="update")},
            "form_record_baselines": {key: {"id": 81, "name": "锦序云和智能装备有限责任公司"}},
            "submit_targets": {key: {"prefixes": ["crm/customer"]}},
        }
        s = NS(message=NS(text="把锦序云和智能装备的客户备注改成重点跟进"))
        res = loop._check_edit_form_target_ambiguity(s, turn, btn)
        self.assertIsNotNone(res)
        self.assertEqual(res.kind, "page")
        self.assertEqual(res.state, "needs_input")
        self.assertEqual(res.error_code, "ambiguous_same_module_target")
        self.assertEqual(len(res.input_options), 2)
