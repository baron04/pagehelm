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
from web_operation_agent_yudao.executor.model_page_policy import NativeDraftSteps, _entry_button
from web_operation_agent_yudao.executor.page_module_context import resolve_prompt_module_clues
from web_operation_agent_yudao.executor.page_prompts import _business_handoff_ready, _control_kind, _fields
from web_operation_agent_yudao.executor.procedures import YudaoProceduresBase, _unrequested_draft_fields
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
    p = _principal()
    return OperationContext(p, "s1", "t1", "op1", p.issued_at, p.expires_at)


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

    def test_unrequested_draft_fields_allows_relative_time_range_and_blocks_extra_dates(self):
        # Relative time range ("时间从下周一到下周五") on anchor 2026-10-25 (Sun) resolves strictly to 10-26..10-30.
        fields = [
            {"label": "计划名称", "value": "2026Q4研发绩效考核"},
            {"label": "开始时间", "value": "2026-10-26 00:00:00"},
            {"label": "结束时间", "value": "2026-10-30 23:59:59"},
        ]
        rejected = _unrequested_draft_fields(
            fields,
            "建一个绩效计划，计划名称写2026Q4研发绩效考核，时间从下周一到下周五，千万别点提交",
            (),
            other_labels=["计划名称", "开始时间", "结束时间", "备注"],
            today="2026-10-25",
        )
        self.assertEqual(rejected, [])

        # Wrong resolved dates for the same relative time range must be rejected.
        wrong_range = _unrequested_draft_fields(
            [
                {"label": "计划名称", "value": "2026Q4研发绩效考核"},
                {"label": "开始时间", "value": "2026-11-02"},
                {"label": "结束时间", "value": "2026-11-06"},
            ],
            "建一个绩效计划，计划名称写2026Q4研发绩效考核，时间从下周一到下周五，千万别点提交",
            (),
            other_labels=["计划名称", "开始时间", "结束时间"],
            today="2026-10-25",
        )
        self.assertEqual(wrong_range, ["开始时间", "结束时间"])

        # Counterexample 1: one relative date cannot be duplicated into two unnamed date fields.
        dup_dates = _unrequested_draft_fields(
            [
                {"label": "下次联系时间", "value": "2026-10-26"},
                {"label": "到期日期", "value": "2026-10-26"},
            ],
            "新增跟进记录，跟进内容写明天上午开会",
            (),
            other_labels=["跟进内容", "下次联系时间", "到期日期"],
            today="2026-10-25",
        )
        self.assertEqual(dup_dates, ["到期日期"])

        # Counterexample 2: relative date must match exact resolved ISO date (2027-03-01 != 2026-10-30).
        wrong_single = _unrequested_draft_fields(
            [{"label": "下次联系时间", "value": "2027-03-01"}],
            "新建客户甲，下周五再联系",
            (),
            other_labels=["客户名称", "下次联系时间"],
            today="2026-10-25",
        )
        self.assertEqual(wrong_single, ["下次联系时间"])

        # Counterexample 3: "到期日期改到下周五" is NOT a time range; extra 开始时间 must be blocked.
        false_range = _unrequested_draft_fields(
            [
                {"label": "到期日期", "value": "2026-10-30"},
                {"label": "开始时间", "value": "2026-10-01"},
            ],
            "把合同到期日期改到下周五",
            (),
            other_labels=["到期日期", "开始时间"],
            today="2026-10-25",
        )
        self.assertEqual(false_range, ["开始时间"])

        # Counterexample 4: bare "结束" inside task name "结束前检查" must NOT unlock 结束时间.
        name_end = _unrequested_draft_fields(
            [
                {"label": "任务名称", "value": "结束前检查"},
                {"label": "结束时间", "value": "2026-12-31"},
            ],
            "新建任务，任务名称叫结束前检查",
            (),
            other_labels=["任务名称", "结束时间"],
            today="2026-10-25",
        )
        self.assertEqual(name_end, ["结束时间"])

        # Counterexample 5: bare month word "本月" inside "本月大促" must NOT unlock 预计成交日期.
        bare_month = _unrequested_draft_fields(
            [
                {"label": "商机名称", "value": "本月大促"},
                {"label": "预计成交日期", "value": "2026-10-31"},
            ],
            "新建商机，商机名称叫本月大促",
            (),
            other_labels=["商机名称", "预计成交日期"],
            today="2026-10-25",
        )
        self.assertEqual(bare_month, ["预计成交日期"])

        # When only 开始时间 is named with a relative date, an unrequested 结束时间 stays blocked.
        extra_end = _unrequested_draft_fields(
            [
                {"label": "开始时间", "value": "2026-10-26"},
                {"label": "结束时间", "value": "2026-10-30"},
            ],
            "把开始时间改成下周一，别点提交",
            (),
            other_labels=["开始时间", "结束时间"],
            today="2026-10-25",
        )
        self.assertEqual(extra_end, ["结束时间"])

        # Without any date/time mention in the request, date fields remain blocked.
        no_date = _unrequested_draft_fields(
            [
                {"label": "计划名称", "value": "测试计划"},
                {"label": "开始时间", "value": "2026-10-26"},
            ],
            "把计划名称改成测试计划，别点提交",
            (),
            other_labels=["计划名称", "开始时间"],
            today="2026-10-25",
        )
        self.assertEqual(no_date, ["开始时间"])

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

        # Disabled menuitem must be rejected by NativeDraftSteps.prepare_step.
        disabled_menu = ElementRef("e115", "menuitem", "编辑", "li", 1, {"aria-disabled": "true"})
        disabled_obs = PageObservation(
            1, 1, "http://app.test/oa/schedule/list", "Schedule", [], [disabled_menu],
            page_route="/oa/schedule/list", render_state="ready",
        )
        with self.assertRaises(ActionAdmissionRefused):
            steps.prepare_step(ActionIntent.create("click", {"ref": "e115"}, disabled_obs, ctx), context=ctx, checkpoint=lambda: None)

        # Picker row radio/checkbox selection inside a picker dialog is admitted and verified as picker_select.
        row_radio = ElementRef("e31", "radio", "选择行：会议室A | 二楼", "label", 1, {
            "form_scope": "dialog:picker", "form_instance": "p1",
            "form_mode": "create", "form_record_id": "", "picker_row": "true", "aria-checked": "false",
        })
        picker_row_obs = PageObservation(
            1, 1, "http://app.test/oa/meeting-room-booking", "Booking", [], [row_radio, picker_btn],
            page_route="/oa/meeting-room-booking", render_state="ready",
        )
        sel_intent = ActionIntent.create("click", {"ref": "e31"}, picker_row_obs, ctx)
        sel_permit = steps.prepare_step(sel_intent, context=ctx, checkpoint=lambda: None)
        self.assertEqual(sel_permit.step, "picker_select")
        row_radio_checked = replace(row_radio, epoch=2, attrs={**row_radio.attrs, "aria-checked": "true"})
        self.assertTrue(steps.verify_step(
            sel_permit, sel_intent, NS(ok=True),
            observation=replace(picker_row_obs, epoch=2, elements=[row_radio_checked, replace(picker_btn, epoch=2)]),
            context=ctx, checkpoint=lambda: None,
        ))
        # Multi-select tags show in _fields() via selected_options when selected_option is absent.
        multi_el = ElementRef("e40", "combobox", "", "input", 1, {
            "form_scope": "dialog:edit", "field_label": "用户标签", "selected_options": "VIP、高潜",
        })
        self.assertEqual(
            _fields(PageObservation(1, 1, "http://app.test/member/user", "User", [], [multi_el], render_state="ready")),
            {"用户标签": "VIP、高潜"},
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
        from web_operation_agent_yudao.writes.convention_catalog import build_yudao_operation_specs
        from web_operation_agent_yudao.writes.write_definitions import BACKEND_WRITE_ATOMICITY, RECORD_OPERATIONS

        self.assertIn("system_notice_update", RECORD_OPERATIONS)
        self.assertIn("system_notice_update", BACKEND_WRITE_ATOMICITY)
        reg = build_yudao_operation_specs()
        self.assertEqual(
            {s.name for s in reg.for_entity("system/notice")},
            {"system_notice_create", "system_notice_update"},
        )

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

    def test_menuitem_entry_button_and_switch_prompt_formatting(self):
        menu_edit = ElementRef("e113", "menuitem", "编辑", "li", 1, {})
        menu_delete = ElementRef("e114", "menuitem", "删除", "li", 1, {})
        nav_edit = ElementRef("e116", "menuitem", "编辑配置", "li", 1, {"navigation_kind": "page"})
        self.assertTrue(_entry_button(menu_edit))
        self.assertFalse(_entry_button(menu_delete))
        self.assertFalse(_entry_button(nav_edit))

        query_confirm = ElementRef("e91", "button", "确认", "button", 1, {"page_control": "query"})
        query_export = ElementRef("e93", "button", "导出", "button", 1, {"page_control": "query"})
        submit_confirm = ElementRef("e92", "button", "确认", "button", 1, {})
        self.assertFalse(_write_control(query_confirm))
        self.assertTrue(_write_control(query_export))
        self.assertTrue(_write_control(submit_confirm))

        sw_off = ElementRef("e19", "switch", "日程提醒", "div", 1, {"field_label": "日程提醒", "aria-checked": "false"})
        sw_on = replace(sw_off, attrs={"field_label": "日程提醒", "aria-checked": "true"})
        self.assertEqual(_control_kind(sw_off), "〔开关：关闭〕")
        self.assertEqual(_control_kind(sw_on), "〔开关：开启〕")
        obs = PageObservation(1, 1, "http://app.test/oa/schedule/list", "Sched", [], [sw_off], page_route="/oa/schedule/list", render_state="ready")
        self.assertEqual(_fields(obs), {"日程提醒": "关闭"})

    def test_highlight_returns_marked_and_unscoped_voucher_passes_delivery_disclaimer(self):
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        submit_btn = ElementRef("e109", "button", "保存", "button", 1, {})
        obs = PageObservation(
            1, 1, "http://app.test/fms/voucher/create", "Create Voucher", [],
            [ElementRef("e55", "textbox", "", "input", 1, {"value": "2026-09-25"}), submit_btn],
            page_route="/fms/voucher/create", render_state="ready", page_read=None,
        )
        procs = object.__new__(YudaoProceduresBase)
        procs.knowledge = NS()
        procs.goal_port = NS()
        procs._ctx = lambda: NS(current_request="录入一张收字凭证", executor_turn={}, turn_tables=None, explicit_sort=False)
        procs._element = lambda st, idx: next((e for e in st.obs.elements if e.ref == f"e{idx}"), None)
        procs._pre_handoff_refusal = lambda st, pt, el, request_text="": None
        procs._list_handoff_target = lambda st, el, req, **_k: False
        procs._detail_handoff_target = lambda st, req, **_k: False
        procs._act = lambda st, action, args: None
        s = NS(obs=obs, audit=lambda *a, **k: None)
        turn = {}
        res = procs._tool(s, "highlight", {"index": 109}, turn)
        self.assertEqual(res.marked, "保存")
        self.assertEqual(turn.get("marked"), "保存")
        self.assertEqual(turn.get("marked_form_scope"), "")

        loop = object.__new__(YudaoTurnExecutor)
        loop.turn_context = NS(
            turn_tables=None,
            explicit_sort=False,
            prefix_limit=None,
            ordinal_binding=None,
            current_request="新增一张收字凭证",
            write_intent=WriteIntent("save", "submit"),
        )
        loop.knowledge = NS(handoffs=None)
        loop.procedures = NS(form_fill=None)
        loop.config = NS(disabled_actions=frozenset())
        ledger = NS(append=lambda *a, **k: None)
        msg_state = NS(obs=obs, message=NS(text="新增一张收字凭证"), ledger=ledger)
        args = {"status": "done", "answer": "已填入并标出「保存」按钮（尚未提交），请确认后提交。"}
        self.assertEqual(loop._finish_feedback(msg_state, turn, args), "")

        # Scoped save dialog highlighted directly via bare highlight must be rejected by delivery_write_unverified.
        scoped_btn = ElementRef("e20", "button", "确定", "button", 1, {"form_scope": "dialog:save", "form_instance": "i1"})
        scoped_obs = PageObservation(
            1, 1, "http://app.test/system/notice", "Notice", [], [scoped_btn],
            page_route="/system/notice", render_state="ready", page_read=None,
        )
        scoped_fb = loop._finish_feedback(
            NS(obs=scoped_obs, message=NS(text="修改公告内容"), ledger=ledger),
            {"marked": "确定", "marked_form_scope": "dialog:save"},
            {"status": "done", "answer": "已修改并标出「确定」按钮（尚未提交）。"},
        )
        self.assertIsNotNone(scoped_fb)
        self.assertEqual(scoped_fb.code, "delivery_write_unverified")

        # Verified switch-only dialog handoff with verified_switch_handoff must pass.
        self.assertEqual(loop._finish_feedback(
            NS(obs=scoped_obs, message=NS(text="修改日程提醒开关"), ledger=ledger),
            {"marked": "确定", "verified_switch_handoff": "确定"},
            {"status": "done", "answer": "已切换开关并标出「确定」按钮（尚未提交）。"},
        ), "")

    def test_highlight_upgrades_scoped_form_fill_to_handoff_draft(self):
        from unittest.mock import patch
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult

        submit_btn = ElementRef("e20", "button", "保存", "button", 1, {
            "form_scope": "dialog:edit", "form_instance": "i1", "form_lifetime": "lt1",
        })
        obs = PageObservation(
            1, 1, "http://app.test/hrm/recruit/post", "Post", [],
            [
                ElementRef("e10", "textbox", "", "input", 1, {
                    "form_scope": "dialog:edit", "form_instance": "i1", "field_label": "职位名称", "value": "计划专员",
                }),
                submit_btn,
            ],
            page_route="/hrm/recruit/post", render_state="ready", page_read=None,
        )
        procs = object.__new__(YudaoProceduresBase)
        procs.knowledge = NS()
        procs.goal_port = NS(data=NS())
        procs._ctx = lambda: NS(current_request="发布职位", executor_turn={}, turn_tables=None, explicit_sort=False)
        procs._element = lambda st, idx: next((e for e in st.obs.elements if e.ref == f"e{idx}"), None)
        procs._pre_handoff_refusal = lambda st, pt, el, request_text="": None
        procs.form_fill = {
            "before": obs,
            "expected": [(("dialog:edit", "i1", "label", "职位名称"), "计划专员")],
        }
        s = NS(obs=obs, audit=lambda *a, **k: None)
        turn = {}
        with patch("web_operation_agent_yudao.writes.draft_readback.product_price_readback", return_value=procs.form_fill["expected"]) as mock_readback, \
             patch("web_operation_agent_yudao.executor.procedures.handoff_draft") as mock_handoff:
            mock_handoff.return_value = LoopToolResult("ok", kind="page", state="completed", marked="保存")
            res = procs._tool(s, "highlight", {"index": 20}, turn)
            self.assertTrue(mock_readback.called)
            self.assertTrue(mock_handoff.called)
            self.assertEqual(res.marked, "保存")
            self.assertEqual(turn.get("marked"), "保存")

    def test_fill_fields_disambiguates_master_vs_detail_and_query_remark_and_route_prefixes(self):
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult
        from web_operation_agent_yudao.writes.native_submit import YudaoSubmitPort
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        # 1. Master 备注 vs detail-row 明细第1行·备注 vs background query 备注 resolves uniquely to master.
        query_remark = ElementRef("e3", "textbox", "", "input", 1, {
            "form_scope": "form:query", "form_instance": "q1", "field_label": "备注", "page_control": "query",
        })
        master_remark = ElementRef("e15", "textbox", "", "textarea", 1, {
            "form_scope": "dialog:order", "form_instance": "d1", "field_label": "备注", "value": "",
        })
        detail_remark = ElementRef("e59", "textbox", "", "input", 1, {
            "form_scope": "dialog:order", "form_instance": "d1", "field_label": "备注",
            "title": "明细第1行·备注", "value": "",
        })
        obs = PageObservation(
            1, 1, "http://app.test/erp/purchase/order", "Order",
            [],
            [query_remark, master_remark, detail_remark],
            content="[3]<input />\n[15]<textarea />\n[59]<input />",
            page_route="/erp/purchase/order", render_state="ready",
        )
        procs = object.__new__(YudaoProceduresBase)
        procs.knowledge = NS(rule_hint=lambda *a, **k: "")
        procs.goal_port = NS(data=NS())
        procs._ctx = lambda: NS(
            current_request="新增采购订单",
            earlier_requests=(),
            write_intent=WriteIntent("save", "submit"),
            executor_turn={},
            turn_tables=None,
            explicit_sort=False,
        )
        procs._draft_mode = lambda s: "dialog:order"
        procs._ensure_page_ready = lambda s: None
        seen_inputs = []

        def fake_act(st, action, arguments, **kw):
            seen_inputs.append((action, arguments))
            if action == "fill" and arguments.get("ref"):
                st.obs = replace(
                    st.obs,
                    elements=[
                        replace(el, attrs={**el.attrs, "value": arguments["value"]})
                        if el.ref == arguments["ref"] else el
                        for el in st.obs.elements
                    ],
                )
            return None

        procs._act = fake_act
        procs._settled = lambda st, waits=0: st.obs
        procs._element = lambda st, idx: next((e for e in st.obs.elements if e.ref == f"e{idx}"), None)
        s = NS(obs=obs, terminal_reason="", audit=lambda *a, **k: None)
        res = procs._fill_fields(s, [{"label": "备注", "value": "常规补货"}], "", {"touched": [], "trace": []})
        self.assertEqual(res.state, "completed")
        self.assertTrue(any(act == "fill" and arg.get("ref") == "e15" for act, arg in seen_inputs))

        # Two non-detail master controls with the same label in the same dialog must still refuse as ambiguous.
        master_remark_2 = ElementRef("e16", "textbox", "", "input", 1, {
            "form_scope": "dialog:order", "form_instance": "d1", "field_label": "备注", "value": "",
        })
        amb_obs = replace(
            obs,
            content="[3]<input />\n[15]<textarea />\n[16]<input />\n[59]<input />",
            elements=[query_remark, master_remark, master_remark_2, detail_remark],
        )
        seen_inputs.clear()
        amb_res = procs._fill_fields(
            NS(obs=amb_obs, terminal_reason="", audit=lambda *a, **k: None),
            [{"label": "备注", "value": "常规补货"}],
            "",
            {"touched": [], "trace": []},
        )
        self.assertIn("屏幕上有多个同名字段", amb_res.feedback)
        self.assertEqual(seen_inputs, [])

        # 2. YudaoSubmitPort.route_prefixes resolves documented create/update routes and ignores undocumented ones.
        port = object.__new__(YudaoSubmitPort)
        port._api_docs = lambda: {
            "paths": {
                "/admin-api/fms/voucher/create": {"post": {}},
                "/admin-api/mes/dv/repair/update": {"put": {}},
            }
        }
        self.assertEqual(port.route_prefixes("/fms/voucher/create", mode="create"), ("/admin-api/fms/voucher/",))
        self.assertEqual(port.route_prefixes("/mes/dv/repair/edit/4", mode="update"), ("/admin-api/mes/dv/repair/",))
        self.assertEqual(port.route_prefixes("/unknown/page/create", mode="create"), ())

    def test_verified_highlight_handoff_arms_native_submit_watch_on_full_page(self):
        from web_operation_agent_yudao.writes.native_submit import YudaoSubmitPort
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        submit_btn = ElementRef("e109", "button", "保存凭证", "button", 1, {})
        obs = PageObservation(
            1, 1, "http://app.test/fms/voucher/create", "Create Voucher", [],
            [ElementRef("e55", "textbox", "", "input", 1, {"value": "2026-09-25"}), submit_btn],
            page_route="/fms/voucher/create", render_state="ready", page_read=None,
        )
        port = object.__new__(YudaoSubmitPort)
        port._api_docs = lambda: {"paths": {"/admin-api/fms/voucher/create": {"post": {}}}}
        port.user_write_mark = lambda: 3
        port.user_write_event = lambda *a, **kw: {
            "method": "POST", "path": "/admin-api/fms/voucher/create", "status": 200, "record_id": "88",
        }
        port.read_record = lambda prefixes, record_id, **_kw: {"id": 88, "voucherDate": "2026-09-25"}
        port.contract = lambda: NS(epoch_zone=None, volatile_keys=())

        loop = object.__new__(YudaoTurnExecutor)
        loop.native_submit = port
        loop.turn_context = NS(
            turn_tables=None,
            explicit_sort=False,
            prefix_limit=None,
            ordinal_binding=None,
            current_request="新增一张收字凭证",
            write_intent=WriteIntent("save", "submit"),
        )
        loop.knowledge = NS(handoffs=None)
        loop.procedures = NS(form_fill=None)
        loop.config = NS(disabled_actions=frozenset())
        ledger = NS(append=lambda *a, **k: None)
        s = NS(
            obs=obs, step=2, message=NS(text="新增一张收字凭证"), ledger=ledger,
            approvals=NS(approval_hold_ms=500, awaiting_person=nullcontext, handoff_wait_deadline=None),
            cancelled=lambda: False,
        )
        turn = {"marked": "保存凭证", "marked_form_scope": ""}
        args = {"status": "done", "answer": "已填入并标出「保存凭证」按钮（尚未提交），请确认后提交。"}
        self.assertEqual(loop._finish_feedback(s, turn, args), "")
        self.assertEqual(turn.get("verified_highlight_handoff"), "保存凭证")
        closed = loop._close_with_notes(s, turn, args)
        self.assertEqual(turn.get("handoff_button"), "保存凭证")
        self.assertEqual(turn.get("handoff_mark"), 3)
        watch_ctx = loop._build_post_handoff_watch_context(s, turn)
        self.assertIsNotNone(watch_ctx)
        self.assertEqual(watch_ctx["prefixes"], ("/admin-api/fms/voucher/",))
        after = loop._after_verified_finish(s, turn, closed)
        self.assertEqual(turn.get("handoff_wait_outcome"), "verified")
        self.assertIn("编号 88", after["answer"])

        # Highlighting non-submit controls ("取消", "搜索") or non-button inputs ("确认密码")
        # must NOT pass verified_highlight_handoff or arm handoff_button.
        obs_non_submit = replace(obs, elements=[
            ElementRef("e1", "textbox", "确认密码", "input", 1, {}),
            ElementRef("e2", "button", "取消", "button", 1, {}),
            ElementRef("e3", "button", "确认筛选", "button", 1, {"page_control": "query"}),
        ])
        for bad_label in ("确认密码", "取消", "确认筛选"):
            bad_turn = {"marked": bad_label, "marked_form_scope": ""}
            fb = loop._finish_feedback(
                NS(obs=obs_non_submit, step=2, message=NS(text="新增一张收字凭证"), ledger=ledger),
                bad_turn,
                {"status": "done", "answer": f"已标出「{bad_label}」按钮（尚未提交）。"},
            )
            self.assertNotEqual(fb, "")
            self.assertEqual(fb.code, "delivery_write_unverified")
            self.assertIsNone(bad_turn.get("verified_highlight_handoff"))

    def test_same_module_ambiguity_allows_punctuation_normalized_and_unique_qualifier_match(self):
        loop = object.__new__(YudaoTurnExecutor)
        cands = [
            NS(id="998517", name="总部仓储优化通知（东区）", display="总部仓储优化通知（东区）"),
            NS(id="998445", name="总部仓储优化通知（西区）", display="总部仓储优化通知（西区）"),
        ]
        loop.goal_port = NS(data=NS(find=lambda ent, q, limit=6: cands if "总部仓储" in q else []))

        for req in ("关闭总部仓储优化通知东区这条通知", "关闭东区的总部仓储优化通知"):
            loop.turn_context = NS(current_request=req, earlier_requests=(), ordinal_binding=None)
            s = NS(message=NS(text=req))
            self.assertIsNone(
                loop._check_same_module_target_ambiguity(
                    s,
                    "toggle_record_status",
                    {"entity": "system/notice", "target": "总部仓储优化通知（东区）", "changes": {"status": 1}},
                    turn={},
                ),
                msg=f"should not block unique qualifier request: {req}",
            )

        # Without distinguishing qualifier ("东区"/"西区"), must still block with needs_input.
        amb_req = "关闭总部仓储优化通知"
        loop.turn_context = NS(current_request=amb_req, earlier_requests=(), ordinal_binding=None)
        res_amb = loop._check_same_module_target_ambiguity(
            NS(message=NS(text=amb_req)),
            "toggle_record_status",
            {"entity": "system/notice", "target": "总部仓储优化通知（东区）", "changes": {"status": 1}},
            turn={},
        )
        self.assertIsNotNone(res_amb)
        self.assertEqual(res_amb.state, "needs_input")
        self.assertEqual(res_amb.error_code, "ambiguous_same_module_target")

        # Wrong-target, prefix-sibling, nested-remainder, single-char, and action-verb remainders must stay blocked.
        for req, target, sibs in [
            ("关闭总部仓储优化通知（西区）", "总部仓储优化通知（东区）", cands),
            ("关闭总部仓储优化通知", "总部仓储优化通知（东区）", [
                NS(id="1", name="总部仓储优化通知", display="总部仓储优化通知"),
                NS(id="2", name="总部仓储优化通知（东区）", display="总部仓储优化通知（东区）"),
            ]),
            ("关闭东区的华东通知", "华东通知（东区）", [
                NS(id="11", name="华东通知（东区）", display="华东通知（东区）"),
                NS(id="12", name="华东通知（东区二期）", display="华东通知（东区二期）"),
            ]),
            ("把测试项目的状态设为1", "测试项目1", [
                NS(id="21", name="测试项目1", display="测试项目1"),
                NS(id="22", name="测试项目2", display="测试项目2"),
            ]),
            ("停用业务通知", "业务通知-停用", [
                NS(id="31", name="业务通知-启用", display="业务通知-启用"),
                NS(id="32", name="业务通知-停用", display="业务通知-停用"),
            ]),
        ]:
            loop.turn_context = NS(current_request=req, earlier_requests=(), ordinal_binding=None)
            loop.goal_port = NS(data=NS(find=lambda ent, q, limit=6, _s=sibs: _s))
            blocked = loop._check_same_module_target_ambiguity(
                NS(message=NS(text=req)),
                "toggle_record_status",
                {"entity": "system/notice", "target": target, "changes": {"status": 1}},
                turn={},
            )
            self.assertIsNotNone(blocked, msg=f"must remain blocked: req={req!r} target={target!r}")
            self.assertEqual(blocked.error_code, "ambiguous_same_module_target")

    def test_picker_select_hardening_offscreen_confirm_duplicate_label_and_instance_rotation(self):
        client = NS(
            read_generation=1,
            tenant="1",
            get=lambda path: {"user": {"id": 1, "deptId": 100}} if path == "system/auth/get-permission-info" else None,
            read_window=lambda _check: nullcontext(),
        )
        review = NS(
            reference="yudao:review",
            allow_edit_prefill=False,
            permits=lambda fam, route, ctrl=None: fam in {"fields", "query"},
            reviewed_control=lambda fam, route, ctrl: True,
        )
        steps = NativeDraftSteps(
            data=NS(_client=client),
            forms=NS(_evidence=NS(mark=lambda: 1, since=lambda m: ())),
            review=review,
        )
        ctx = _ctx()
        # 1. Off-screen confirm button absent from before.elements still allows picker_select
        row_radio = ElementRef("e31", "radio", "选择行：会议室A | 二楼", "label", 1, {
            "form_scope": "dialog:picker", "form_instance": "p1",
            "picker_row": "true", "aria-checked": "false",
        })
        obs_no_btn = PageObservation(
            1, 1, "http://app.test/oa/meeting-room-booking", "Booking", [], [row_radio],
            page_route="/oa/meeting-room-booking", render_state="ready",
        )
        sel_intent = ActionIntent.create("click", {"ref": "e31"}, obs_no_btn, ctx)
        sel_permit = steps.prepare_step(sel_intent, context=ctx, checkpoint=lambda: None)
        self.assertEqual(sel_permit.step, "picker_select")
        # 2. form_instance rotation while dialog remains open MUST NOT blindly return True without aria-checked=true
        other_btn = ElementRef("e32", "button", "清空", "button", 2, {
            "form_scope": "dialog:picker", "form_instance": "p2",
        })
        rotated_obs = replace(
            obs_no_btn, epoch=2, elements=[replace(row_radio, epoch=2, attrs={**row_radio.attrs, "form_instance": "p2"}), other_btn],
        )
        self.assertFalse(steps.verify_step(sel_permit, sel_intent, NS(ok=True), observation=rotated_obs, context=ctx, checkpoint=lambda: None))
        # 3. Duplicate row label inside same dialog is rejected at prepare_step
        dup_row = replace(row_radio, ref="e33")
        with self.assertRaises(ActionAdmissionRefused):
            steps.prepare_step(
                ActionIntent.create("click", {"ref": "e31"}, replace(obs_no_btn, elements=[row_radio, dup_row]), ctx),
                context=ctx, checkpoint=lambda: None,
            )

    def test_fields_and_lines_split_and_prefixed_field_label_fill_match(self):
        from web_operation_agent_yudao.executor.page_prompts import _lines

        line_el = ElementRef("e50", "textbox", "", "input", 1, {
            "form_scope": "dialog:v", "field_label": "明细第1行·备注", "title": "明细第1行·备注", "value": "line1",
        })
        master_el = ElementRef("e51", "combobox", "", "input", 1, {
            "form_scope": "dialog:v", "field_label": "请输入单据状态", "selected_options": "草稿",
        })
        obs = PageObservation(
            1, 1, "http://app.test/fms/voucher", "Voucher", [], [line_el, master_el], render_state="ready",
        )
        self.assertEqual(_fields(obs), {"请输入单据状态": "草稿"})
        self.assertEqual(_lines(obs), {1: {"备注": "line1"}})

    def test_hub_write_ambiguity_avoids_full_schema_skips_unknown_aliases_and_caches_per_turn(self):
        from web_operation_agent.goal.data import DataRefused
        from web_operation_agent.transport.browser import TurnCancelled

        loop = object.__new__(YudaoTurnExecutor)
        loop.turn_context = NS(
            current_request="把客户北辰景源电气设备有限责任公司的手机号改成13800138990",
            earlier_requests=[],  # list (not tuple) must hash cleanly in cache_key
            ordinal_binding=None,
        )
        loop.knowledge = NS(turn_targets={})
        loop._earlier_words = ()

        find_calls: list[tuple[str, str]] = []
        outline_calls = 0
        fail_mode: dict[str, object] = {"error": None}
        client_stub = NS(read_generation=1)

        class _OutlineOnlyData:
            def __init__(self):
                self._client = client_stub
                self._entities: dict[str, object] = {}

            def outline(self):
                nonlocal outline_calls
                outline_calls += 1
                return NS(entities=(
                    NS(key="crm/customer", label="CRM 客户"),
                    NS(key="erp/customer", label="ERP 客户"),
                    NS(key="mes/md/client", label="MES 客户"),
                    NS(key="hrm/employee", label="HRM 员工"),
                    NS(key="system/user", label="用户"),
                ))

            def schema(self):
                raise AssertionError("hub write ambiguity check must not trigger full schema()")

            def find(self, entity: str, text: str, *, limit: int = 6):
                find_calls.append((entity, text))
                err = fail_mode["error"]
                if err is not None:
                    raise err
                if entity in ("erp/customer", "system/user"):
                    return (NS(id="9", name=text, display=text),)
                return ()

        class _OutlineOnlyGoalPort:
            def __init__(self):
                self.data = _OutlineOnlyData()

            def index(self, *, context=None):
                raise AssertionError("hub write ambiguity check must not call full gp.index()")

        loop.goal_port = _OutlineOnlyGoalPort()
        obs = PageObservation(
            1, 1, "http://app.test/index", "Home", [], [], page_route="/index", render_state="ready",
        )
        s = NS(
            obs=obs,
            message=NS(text="把客户北辰景源电气设备有限责任公司的手机号改成13800138990"),
        )
        turn: dict = {}
        inputs = {"target": "北辰景源电气设备有限责任公司", "changes": {"mobile": "13800138990"}}

        first = loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=turn)
        second = loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=turn)

        self.assertIsNotNone(first)
        self.assertEqual(first.state, "needs_input")
        self.assertEqual(first.error_code, "cross_module_ambiguous")
        self.assertIs(first, second)
        self.assertGreaterEqual(outline_calls, 1)
        # Unknown homonym aliases (mes/md-client, wms/merchant) must be skipped before find(),
        # and the second call (precheck -> _propose) must hit turn cache with zero extra find() calls.
        self.assertEqual(sorted(ent for ent, _ in find_calls), ["erp/customer", "mes/md/client"])

        # Same-turn verified write or credential renewal must invalidate cached ambiguity result.
        find_calls.clear()
        turn["written"] = [("crm_customer_update", "id=45")]
        third = loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=turn)
        self.assertIsNotNone(third)
        self.assertEqual(sorted(ent for ent, _ in find_calls), ["erp/customer", "mes/md/client"])

        find_calls.clear()
        client_stub.read_generation = 2
        fourth = loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=turn)
        self.assertIsNotNone(fourth)
        self.assertEqual(sorted(ent for ent, _ in find_calls), ["erp/customer", "mes/md/client"])

        # Transient read errors must NOT cache a fail-open None result.
        find_calls.clear()
        transient_turn: dict = {}
        fail_mode["error"] = DataRefused("transient timeout")
        self.assertIsNone(loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=transient_turn))
        self.assertEqual(transient_turn.get("_hub_amb_cache"), {})
        fail_mode["error"] = None
        recovered = loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn=transient_turn)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.error_code, "cross_module_ambiguous")

        # Fatal errors (TurnCancelled) must propagate immediately rather than being swallowed.
        fail_mode["error"] = TurnCancelled("stopped")
        with self.assertRaises(TurnCancelled):
            loop._check_hub_write_ambiguity(s, "crm_customer_update", inputs, turn={})
        fail_mode["error"] = None

        # Built-in `system/user` sibling must still be checked for the `person` family
        # even when absent from private `data._entities`.
        find_calls.clear()
        loop.turn_context = NS(
            current_request="把张三的手机号改成13800138990",
            earlier_requests=(),
            ordinal_binding=None,
        )
        person_s = NS(obs=obs, message=NS(text="把张三的手机号改成13800138990"))
        person_res = loop._check_hub_write_ambiguity(
            person_s,
            "update_record",
            {"entity": "hrm/employee", "target": "张三", "changes": [{"field": "mobile", "value": "13800138990"}]},
            turn={},
        )
        self.assertIsNotNone(person_res)
        self.assertEqual(person_res.error_code, "cross_module_ambiguous")
        self.assertIn("system/user", [ent for ent, _ in find_calls])

    def test_fill_fields_blocks_occluded_background_query_control_when_dialog_form_open(self):
        from web_operation_agent.execution.model_loop_delivery import ModelLoopDeliveryMixin
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        # Dialog has 客户名称 + 客户行业; background list query bar has 所属行业 (page_control=query).
        obs = PageObservation(
            1,
            1,
            "https://example.test/crm/customer",
            "客户管理",
            [],
            [
                ElementRef(
                    "e1", "combobox", "所属行业", "input", 1,
                    {"field_label": "所属行业", "page_control": "query", "value": ""},
                ),
                ElementRef(
                    "e2", "textbox", "客户名称", "input", 1,
                    {"field_label": "客户名称", "form_scope": "dialog:add", "form_instance": "d1", "value": ""},
                ),
                ElementRef(
                    "e3", "combobox", "客户行业", "input", 1,
                    {"field_label": "客户行业", "form_scope": "dialog:add", "form_instance": "d1", "value": ""},
                ),
                ElementRef(
                    "e4", "button", "确 定", "button", 1,
                    {"form_scope": "dialog:add", "form_instance": "d1"},
                ),
            ],
            content="[1]<input 所属行业 />\n[2]<input 客户名称 />\n[3]<input 客户行业 />\n[4]<button 确 定 />",
            render_state="ready",
            page_route="/crm/customer",
        )
        proc = object.__new__(YudaoProceduresBase)
        proc.turn_context = NS(
            current_request="新增客户清岚精密，所属行业选生产，先填好别提交",
            earlier_requests=(),
            write_intent=WriteIntent("draft"),
            executor_turn={},
            today="2026-10-25",
            turn_tables=None,
        )
        proc.goal_port = NS(data=None)
        proc.knowledge = None
        dispatched: list[tuple[str, dict]] = []

        def _fake_act(_s, action, cmd, **_kw):
            dispatched.append((action, cmd))
            return None

        proc._act = _fake_act
        proc._settled = lambda *_a, **_kw: None
        s = NS(obs=obs, terminal_reason="", audit=lambda *_a, **_kw: None)
        res = proc._fill_fields(
            s,
            [{"label": "所属行业", "value": "生产"}],
            "",
            {},
            then_highlight="确 定",
        )
        # Must NOT touch background query control e1, and must report open dialog fields (客户行业).
        self.assertEqual(dispatched, [])
        self.assertEqual(res.state, "unverified")
        self.assertIn("不能穿透弹窗", res.feedback)
        self.assertIn("客户行业", res.feedback)

        # Unverified handoff disclosure appends a fixed note when done without verified handoff.
        disclosed = ModelLoopDeliveryMixin._ensure_unverified_handoff_disclosure(
            {"handoff_unverified_feedback": "表单最终回读未通过，尚未交接"},
            False,
            "已在新增表单填好以下内容。",
        )
        self.assertIn("未通过最终回读核验", disclosed)
        # When handoff succeeded, no disclosure is appended.
        clean = ModelLoopDeliveryMixin._ensure_unverified_handoff_disclosure(
            {"handoff_unverified_feedback": "old"},
            True,
            "已标出提交按钮。",
        )
        self.assertEqual(clean, "已标出提交按钮。")

    def test_single_step_select_and_input_block_occluded_background_query_when_dialog_open(self):
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        obs_with_dialog = PageObservation(
            1,
            1,
            "https://example.test/crm/customer",
            "客户管理",
            [],
            [
                ElementRef(
                    "e1", "combobox", "客户级别", "input", 1,
                    {"field_label": "客户级别", "page_control": "query", "value": ""},
                ),
                ElementRef(
                    "e2", "textbox", "客户名称", "input", 1,
                    {"field_label": "客户名称", "page_control": "query", "value": ""},
                ),
                ElementRef(
                    "e3", "combobox", "客户级别", "input", 1,
                    {"field_label": "客户级别", "form_scope": "dialog:edit", "form_instance": "d1", "value": ""},
                ),
                ElementRef(
                    "e4", "textbox", "备注", "input", 1,
                    {"field_label": "备注", "form_scope": "dialog:edit", "form_instance": "d1", "value": ""},
                ),
            ],
            content=(
                "[1]<input 客户级别 />\n"
                "[2]<input 客户名称 />\n"
                "[3]<input 客户级别 />\n"
                "[4]<input 备注 />"
            ),
            render_state="ready",
            page_route="/crm/customer",
        )
        proc = object.__new__(YudaoProceduresBase)
        proc.turn_context = NS(
            current_request="把客户级别改成A（重点客户）",
            earlier_requests=(),
            write_intent=WriteIntent("draft"),
            executor_turn={},
            today="2026-10-25",
            turn_tables=None,
        )
        proc.goal_port = NS(data=None)
        proc.knowledge = None
        dispatched: list[tuple[str, object]] = []
        proc._act = lambda _s, action, cmd, **_kw: dispatched.append((action, cmd)) or None
        proc._select = lambda _s, el, val: dispatched.append(("select", (el.ref, val))) or None
        proc._choice_label = lambda _s, _el, val: val
        proc._settled = lambda *_a, **_kw: None
        s = NS(obs=obs_with_dialog, terminal_reason="", audit=lambda *_a, **_kw: None)

        # Single-step select on occluded background query bar e1 MUST be refused.
        res_sel = proc._tool(s, "select", {"index": 1, "option": "A（重点客户）"}, {"touched": []})
        self.assertEqual(res_sel.state, "refused")
        self.assertEqual(res_sel.error_code, "occluded_query_control")
        self.assertIn("客户级别", res_sel.feedback)
        self.assertIn("备注", res_sel.feedback)
        self.assertEqual(dispatched, [])

        # Single-step input on occluded background query bar e2 MUST also be refused.
        res_inp = proc._tool(s, "input", {"index": 2, "text": "某客户"}, {"touched": []})
        self.assertEqual(res_inp.state, "refused")
        self.assertEqual(res_inp.error_code, "occluded_query_control")
        self.assertEqual(dispatched, [])

        # Selecting the dialog control e3 itself succeeds cleanly.
        res_dlg = proc._tool(s, "select", {"index": 3, "option": "A（重点客户）"}, {"touched": []})
        self.assertEqual(res_dlg.state, "completed")
        self.assertEqual(dispatched, [("select", ("e3", "A（重点客户）"))])

        # Without any open dialog, querying the list query bar e1 works normally.
        dispatched.clear()
        obs_no_dialog = PageObservation(
            1,
            1,
            "https://example.test/crm/customer",
            "客户管理",
            [],
            obs_with_dialog.elements[:2],
            content="[1]<input 客户级别 />\n[2]<input 客户名称 />",
            render_state="ready",
            page_route="/crm/customer",
        )
        s_list = NS(obs=obs_no_dialog, terminal_reason="", audit=lambda *_a, **_kw: None)
        res_list = proc._tool(s_list, "select", {"index": 1, "option": "A（重点客户）"}, {"touched": []})
        self.assertEqual(res_list.state, "completed")
        self.assertEqual(dispatched, [("select", ("e1", "A（重点客户）"))])

    def test_hub_toggle_status_filters_siblings_lacking_status_capability_and_recognizes_login_account_cues(self):
        from web_operation_agent_yudao.executor.page_module_context import resolve_prompt_module_clues

        # Unambiguous login-account cues resolve directly to `system`.
        self.assertEqual(resolve_prompt_module_clues("把邵逸言的登录账号停用", {"system", "hrm", "mall"}), {"system"})
        self.assertEqual(resolve_prompt_module_clues("停用张三的系统账号", {"system", "hrm", "mall"}), {"system"})
        # Bare "商城会员" is not hijacked to `system`.
        self.assertEqual(resolve_prompt_module_clues("把商城会员张三的积分改一下", {"system", "hrm", "mall"}), {"mall"})

        # Minimal OpenAPI document where system/user, product/spu, and mes/md/item support two-state
        # update-status, while hrm/employee has NO update-status endpoint.
        bool_resp = {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}
        obj_resp = {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultObject"}}}}}
        status_req = {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}, "status": {"type": "integer"}},
                        "required": ["id", "status"],
                    }
                }
            }
        }
        docs = {
            "paths": {
                "/admin-api/system/user/get": {"get": {"responses": obj_resp}},
                "/admin-api/system/user/update-status": {"put": {"tags": ["管理后台 - 用户"], "requestBody": status_req, "responses": bool_resp}},
                "/admin-api/hrm/employee/get": {"get": {"responses": obj_resp}},
                "/admin-api/product/spu/get-detail": {"get": {"responses": obj_resp}},
                "/admin-api/product/spu/update-status": {"put": {"tags": ["管理后台 - 商品 SPU"], "requestBody": status_req, "responses": bool_resp}},
                "/admin-api/mes/md/item/get": {"get": {"responses": obj_resp}},
                "/admin-api/mes/md/item/update-status": {"put": {"tags": ["管理后台 - 物料产品"], "requestBody": status_req, "responses": bool_resp}},
            },
            "components": {"schemas": {}},
        }
        loop = object.__new__(YudaoTurnExecutor)
        loop.knowledge = NS(turn_targets={}, _loaded_docs=docs)
        loop._earlier_words = ()
        find_calls: list[str] = []

        class _StubData:
            def __init__(self):
                self._client = NS(read_generation=1)
                self._entities = {}
                self._source = None
                self._ui = None

            def outline(self):
                return NS(entities=(
                    NS(key="system/user", label="用户"),
                    NS(key="hrm/employee", label="员工档案"),
                    NS(key="product/spu", label="商品 SPU"),
                    NS(key="mes/md/item", label="MES 物料产品"),
                ))

            def find(self, entity: str, text: str, *, limit: int = 6):
                find_calls.append(entity)
                return (NS(id="100", name=text, display=text),)

        loop.goal_port = NS(data=_StubData())
        obs = PageObservation(
            1, 1, "http://app.test/index", "Home", [], [], page_route="/index", render_state="ready",
        )

        # 1. toggle_record_status on system/user: hrm/employee has NO status toggle -> skipped, no false ambiguity.
        loop.turn_context = NS(
            current_request="帮我把她的账号停用吧",
            earlier_requests=("查一下邵逸言现在属于哪个部门、账号是不是开启状态",),
            ordinal_binding=None,
        )
        res_user = loop._check_hub_write_ambiguity(
            NS(obs=obs, message=NS(text="帮我把她的账号停用吧")),
            "toggle_record_status",
            {"entity": "system/user", "target": "邵逸言（ID=998524）", "status": "关闭"},
            turn={},
        )
        self.assertIsNone(res_user)
        self.assertNotIn("hrm/employee", find_calls)

        # 2. toggle_record_status on product/spu: mes/md/item ALSO supports toggle_record_status -> STILL ambiguous!
        find_calls.clear()
        loop.turn_context = NS(
            current_request="把标准件A停用",
            earlier_requests=(),
            ordinal_binding=None,
        )
        res_prod = loop._check_hub_write_ambiguity(
            NS(obs=obs, message=NS(text="把标准件A停用")),
            "toggle_record_status",
            {"entity": "product/spu", "target": "标准件A", "status": "下架"},
            turn={},
        )
        self.assertIsNotNone(res_prod)
        self.assertEqual(res_prod.error_code, "cross_module_ambiguous")
        self.assertIn("mes/md/item", find_calls)

        # 3. update_record on hrm/employee still checks system/user sibling -> STILL ambiguous!
        find_calls.clear()
        loop.turn_context = NS(
            current_request="把邵逸言的手机号改成13800138990",
            earlier_requests=(),
            ordinal_binding=None,
        )
        res_upd = loop._check_hub_write_ambiguity(
            NS(obs=obs, message=NS(text="把邵逸言的手机号改成13800138990")),
            "update_record",
            {"entity": "hrm/employee", "target": "邵逸言", "changes": [{"field": "mobile", "value": "13800138990"}]},
            turn={},
        )
        self.assertIsNotNone(res_upd)
        self.assertEqual(res_upd.error_code, "cross_module_ambiguous")
        self.assertIn("system/user", find_calls)
